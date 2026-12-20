"""Short, explicit update leases. Busy/uncertain work is never discarded."""
import json
import os
import secrets
import threading
import time

from .update_diagnostics import MAX_SESSIONS, report, session_blocks


NATIVE_UPDATE_BLOCKERS = frozenset({
    'native_waiting_user', 'native_running', 'native_state_unknown', 'native_check_timeout',
})


class UpdateGate:
    def __init__(self):
        self.lock = threading.RLock()
        self.requests = 0
        self.until = float('inf') if os.environ.get('RIVO_UPDATE_TRIAL') == '1' else 0.0
        self.lease = None
        self.reason = 'not_checked'
        self.last_block = None
        self._lease_app = None

    def enter(self):
        with self.lock:
            if self.until > time.monotonic():
                return False
            self.requests += 1
            return True

    def leave(self):
        with self.lock:
            self.requests -= 1

    def _local_idle(self, app, details=None, *, metadata_only=False):
        self.reason = 'active_requests'
        if self.requests:
            return False
        self.reason = 'queue_check_busy'
        if not app.queue._tick_lock.acquire(blocking=False):
            return False
        database_lock = getattr(app.db, '_lock', None)
        database_locked = False
        try:
            self.reason = 'database_busy'
            if database_lock is not None:
                database_locked = database_lock.acquire(blocking=False)
                if not database_locked:
                    return False
            with app.db.read() as db:
                self.reason = 'queue_pending_or_unknown'
                queued = db.execute("""SELECT DISTINCT thread_id, status FROM queued_tasks
                    WHERE status IN ('waiting','dispatching','running','unknown')
                    AND (NOT ? OR status IN ('dispatching','unknown')) LIMIT ?""",
                    (metadata_only, MAX_SESSIONS + 1)).fetchall()
                if queued:
                    if details is not None:
                        details.extend((tid, 'queue_' + status) for tid, status in queued)
                    return False
                self.reason = 'submission_pending_or_unknown'
                pending = db.execute("""SELECT operation, target_json, status FROM submissions
                    WHERE status IN ('pending','unknown') LIMIT ?""", (MAX_SESSIONS + 1,)).fetchall()
                if pending:
                    if details is not None:
                        for op, raw, status in pending:
                            # Project IDs, account scopes and arbitrary submission payloads stay local.
                            if op.startswith('thread.') and op != 'thread.create':
                                try:
                                    tid = json.loads(raw)
                                except ValueError:
                                    continue
                                if isinstance(tid, str):
                                    details.append((tid, 'submission_' + status))
                    return False
            return True
        finally:
            if database_locked:
                database_lock.release()
            app.queue._tick_lock.release()

    def acquire(self, app):
        return self._reserve(app, lambda: app.codex.update_blocker(), maintenance=False)

    def reserve_restart(self, app, check_target):
        # Never borrow a supervisor lease. Keep admission frozen through shutdown.
        def blocker():
            reason = app.codex.update_blocker()
            if reason is not None:
                return reason if reason in NATIVE_UPDATE_BLOCKERS else 'native_state_unknown'
            return check_target()

        return self._reserve(app, blocker, maintenance=True)

    def maintenance_blocker(self, app, *, metadata_only=False):
        # Preflight only. Never take over an update trial or an issued lease.
        with self.lock:
            if self.until > time.monotonic():
                return 'waiting_idle'
            previous = self.reason
            try:
                return None if self._local_idle(app, metadata_only=metadata_only) else self.reason
            finally:
                self.reason = previous

    def run_when_idle(self, app, blocker, action, *, metadata_only=False):
        """Use the same admission checks without issuing or borrowing a stop lease."""
        if not self._reserve(app, blocker, maintenance=True, metadata_only=metadata_only):
            return False
        try:
            if not metadata_only:
                return action()
            # Waiting/running rows can wake the queue between the last check
            # and publication. Exclude a tick only for the short pointer swap.
            if not app.queue._tick_lock.acquire(blocking=False):
                return False
            try:
                return action()
            finally:
                app.queue._tick_lock.release()
        finally:
            with self.lock:
                self.until = 0
                self.reason = 'not_checked'

    def _reserve(self, app, blocker, *, maintenance, stop_lease=None, metadata_only=False):
        details = []
        if not self.lock.acquire(blocking=False):
            return False
        try:
            now = time.monotonic()
            deadline = now + 5
            if stop_lease is not None:
                if self.reason != 'ready' or stop_lease != self.lease:
                    return False
                if self.until <= now:
                    self.reason = 'lease_expired'
                    self.lease = None
                    return False
                deadline = min(deadline, self.until)
                self.until = 0
                self.lease = None
            elif self.until > now:
                return not maintenance and self.reason == 'ready'
            if not self._local_idle(app, details, metadata_only=metadata_only):
                self.last_block = report(self.reason, details)
                return False
            reservation = secrets.token_hex(16)
            self.lease = reservation
            self.until = deadline
            self.reason = 'native_checking'
        finally:
            self.lock.release()
        # Never hold admission/queue locks during native RPC. An overrun opens
        # admission automatically and cannot later authorize a delayed shutdown.
        token = session_blocks.set(details)
        try:
            reason = blocker()
        except Exception:
            reason = 'native_state_unknown'
        finally:
            session_blocks.reset(token)
        with self.lock:
            if self.lease != reservation or self.until != deadline:
                return False
            try:
                self.reason = 'native_check_timeout'
                if time.monotonic() >= deadline:
                    return False
                if reason is not None:
                    self.reason = reason
                    return False
                if not self._local_idle(app, details, metadata_only=metadata_only):
                    return False
                if time.monotonic() >= deadline:
                    self.reason = 'native_check_timeout'
                    return False
                self.last_block = None
                if maintenance:
                    self.lease = None
                    self.until = float('inf')
                    self.reason = 'stopping' if stop_lease is not None else 'maintenance'
                    return True
                self._lease_app = app
                self.until = time.monotonic() + 10
                self.reason = 'ready'
                return True
            finally:
                if self.reason not in ('ready', 'maintenance', 'stopping'):
                    self.last_block = report(self.reason, details)
                    self.until = 0
                    self.lease = None

    def consume(self, lease):
        # Native work may have started after the supervisor obtained a permit.
        # Exchange the live permit for a fresh check without reopening admission.
        app = self._lease_app
        if not lease or app is None:
            return False
        return self._reserve(app, app.codex.update_blocker, maintenance=True, stop_lease=lease)
