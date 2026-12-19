"""Bounded, read-only diagnostics from the last admission check, never a stop permit."""
from contextvars import ContextVar
import hmac
import re
import time


MAX_SESSIONS = 8
# Capture only the current check. A timed-out worker must not overwrite a newer report.
session_blocks = ContextVar('session_blocks', default=None)

REASONS = frozenset({
    'native_waiting_user', 'native_running', 'native_check_timeout', 'native_state_unknown',
    'active_requests', 'queue_check_busy', 'database_busy', 'queue_pending_or_unknown',
    'submission_pending_or_unknown', 'update_in_progress', 'stale_command',
    'waiting_user', 'running_turn', 'active_goal', 'goal_unverified', 'thread_read_failed',
    'status_unknown', 'ownership_unknown', 'journal_unverified', 'history_unavailable',
    'turn_unverified', 'live_turn_conflict', 'state_changed', 'queue_waiting',
    'queue_dispatching', 'queue_running', 'queue_unknown', 'submission_pending', 'submission_unknown',
})


def monitor_auth(token):
    # A loopback report reader never needs the supervisor's stop credential.
    return 'Bearer ' + hmac.digest(token.encode(), b'rivo-monitor-blockers-v1', 'sha256').hex()


def clean_check(value):
    if not isinstance(value, dict):
        return None
    reason = value.get('reason')
    at = value.get('checkedAt')
    rows = value.get('sessions')
    if (not isinstance(reason, str) or reason not in REASONS or type(at) is not int
            or not 0 < at < 10**11 or not isinstance(rows, list)):
        return None
    sessions = []
    for row in rows[:MAX_SESSIONS]:
        if not isinstance(row, dict):
            continue
        tid, detail = row.get('threadId'), row.get('reason')
        if (isinstance(tid, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', tid)
                and isinstance(detail, str) and detail in REASONS):
            sessions.append({'threadId': tid, 'reason': detail})
    return {'reason': reason, 'checkedAt': at, 'sessions': sessions,
            'truncated': value.get('truncated') is True or len(sessions) < len(rows)}


def report(reason, rows):
    return clean_check({'reason': reason, 'checkedAt': int(time.time()),
                        'truncated': len(rows) > MAX_SESSIONS,
                        'sessions': [{'threadId': tid, 'reason': detail}
                                     for tid, detail in rows[:MAX_SESSIONS]]})
