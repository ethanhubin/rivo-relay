"""Sanitized update diagnostics and live connector readiness."""
import json
import time
from pathlib import Path
from .config import save_private

AGENT_REVISION = 2


def write_ready(path, token, connected):
    save_private(Path(path), {'token': token, 'connected': bool(connected), 'updatedAt': time.time()})


class ReadinessPublisher:
    """Refresh well within the 15s lease; publish transitions immediately."""
    def __init__(self, path, token):
        self.path, self.token = path, token
        self._connected = None
        self._written_at = None
        self._write_failed = False

    def publish(self, connected):
        connected = bool(connected)
        now = time.monotonic()
        if (not self._write_failed and connected == self._connected and self._written_at is not None
                and now - self._written_at < 5):
            return
        # Losing the readiness lease must not take down the connector or
        # skip child cleanup. Retry on the next tick, logging once per outage.
        try:
            write_ready(self.path, self.token, connected)
        except OSError as error:
            if not self._write_failed:
                from ..observability import event
                event('gateway_readiness_write_failed', error=type(error).__name__, errno=error.errno)
            self._write_failed = True
            return
        self._write_failed = False
        self._connected, self._written_at = connected, now


def is_ready(path, token):
    try:
        value = json.loads(Path(path).read_text())
        return (value.get('token') == token and value.get('connected') is True
                and 0 <= time.time() - value.get('updatedAt', 0) < 15)
    except (OSError, ValueError, TypeError):
        return False


def public_status(workspace):
    try:
        value = json.loads((Path(workspace) / 'auto-update/status.json').read_text())
        allowed = ('agentRevision', 'phase', 'activeCode', 'latestCode', 'reason',
                   'attempts', 'retryAt', 'updatedAt')
        result = {k: value[k] for k in allowed if k in value}
        result['stale'] = time.time() - value.get('updatedAt', 0) > 180
        return result
    except (OSError, ValueError, TypeError):
        return {'phase': 'unknown', 'reason': 'agent_status_unavailable', 'stale': True}
