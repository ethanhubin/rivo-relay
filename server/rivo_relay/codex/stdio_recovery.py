"""Rotate only Relay-owned stdio children after an executable replacement."""
import threading

from ..observability import event
from ..read_budget import read_budget
from ..update_gate import NATIVE_UPDATE_BLOCKERS
from .native_history_host import verify_runtime
from .native_journal import NativeJournal
from .owned_writer import SessionWriters, StdioMetadata, executable_identity


class StdioRecovery:
    def __init__(self, app):
        self.app = app
        self.service = app.codex
        self.runtime = self.service.connection
        self.executable = app.config.codex_executable
        self.blocker = None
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
            if (state, self.blocker) != last:
                event('stdio_recovery', outcome=state or 'healthy', reason=self.blocker)
                last = state, self.blocker

    def close(self):
        self.stop.set()
        self.worker.join()

    def check(self):
        self.blocker = None
        previous = self.runtime.native
        issue = previous.stdio_issue(self.executable)
        if issue != 'native_executable_changed':
            return issue
        # A long turn must keep its writer, but need not strand new sessions
        # and downloads on a query process whose image has been replaced.
        with self.service._lock:
            if self.service._active:
                self.blocker = 'native_running'
            elif self.service._created:
                self.blocker = 'unstarted_thread'
        metadata = previous.metadata
        expected = metadata.generation
        stale = metadata._writer.image not in (None, executable_identity(self.executable))
        if self.blocker and not stale:
            return 'waiting_idle'
        gate = self.app.update_gate
        reason = gate.maintenance_blocker(self.app)
        if stale and reason == 'queue_pending_or_unknown':
            # A queued turn may need a healthy query process to confirm its
            # receipt. Never grant a pool rotation on this narrower check.
            self.blocker = reason
            reason = gate.maintenance_blocker(self.app, metadata_only=True)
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

            if not self.blocker and gate.run_when_idle(self.app, blocker, rotate):
                return 'recovered'
            if not self.blocker:
                self.blocker = gate.reason
            if stale and (self.blocker in NATIVE_UPDATE_BLOCKERS
                          or self.blocker in ('unstarted_thread', 'queue_pending_or_unknown')):
                def metadata_blocker():
                    # Metadata reads must never acquire a thread. Require an
                    # explicit empty page even when a session writer is busy.
                    if not metadata.has_no_loaded_threads():
                        return 'native_state_unknown'
                    return None

                def refresh():
                    return (not self.stop.is_set() and self.runtime.native is previous
                            and previous.replace_idle_metadata(candidate, expected, self.executable))

                if gate.run_when_idle(self.app, metadata_blocker, refresh, metadata_only=True):
                    return 'metadata_recovered'
            return 'waiting_idle'
        finally:
            if self.runtime.native is not candidate:
                candidate.close()
