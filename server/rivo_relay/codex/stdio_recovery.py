"""Rotate only Relay-owned stdio children after an executable replacement."""
import threading

from ..observability import event
from ..read_budget import read_budget
from .native_history_host import verify_runtime
from .native_journal import NativeJournal
from .owned_writer import SessionWriters, StdioMetadata


class StdioRecovery:
    def __init__(self, app):
        self.app = app
        self.service = app.codex
        self.runtime = self.service.connection
        self.executable = app.config.codex_executable
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self._run, name='rivo-stdio-recovery', daemon=True)

    def issue(self):
        return self.runtime.native.stdio_issue(self.executable)

    def _run(self):
        last = None
        while not self.stop.wait(10):
            try:
                state = self.check()
            except Exception as error:
                state = type(error).__name__
            if state != last:
                event('stdio_recovery', outcome=state or 'healthy')
                last = state

    def close(self):
        self.stop.set()
        self.worker.join()

    def check(self):
        previous = self.runtime.native
        issue = previous.stdio_issue(self.executable)
        if issue != 'native_executable_changed':
            return issue
        # Avoid repeatedly starting candidates during a long turn. Recheck
        # after admission closes, including work not visible in the event cache.
        with self.service._lock:
            if self.service._active or self.service._created:
                return 'waiting_idle'
        reason = self.app.update_gate.maintenance_blocker(self.app)
        if reason:
            return reason
        candidate = SessionWriters(StdioMetadata(self.executable, self.runtime.codex_home))
        try:
            candidate.start()
            verify_runtime(candidate.native_host_info())
            journal = NativeJournal(candidate, self.service.history_adapter)
            with self.service._lock:
                epoch = self.service._control_epoch

            def blocker():
                with read_budget(seconds=4):
                    reason = previous.loaded_child_blocker()
                    if reason:
                        return reason
                return self.service.update_blocker(recovery_journal=journal)

            def rotate():
                if (self.stop.is_set() or candidate.stdio_issue(self.executable)
                        or previous.stdio_issue(self.executable) != 'native_executable_changed'):
                    return False
                with self.service._lock:
                    if (self.service._control_epoch != epoch or self.service._active
                            or self.service._created or not self.runtime.replace_stdio(previous, candidate)):
                        return False
                try:
                    self.service._event({'method': 'relay/nativeDisconnected', 'params': {},
                                         'connectionId': self.runtime.generation})
                    self.service.start()
                finally:
                    previous.close()
                return True

            if self.app.update_gate.run_when_idle(self.app, blocker, rotate):
                return 'recovered'
            return 'waiting_idle'
        finally:
            if self.runtime.native is not candidate:
                candidate.close()
