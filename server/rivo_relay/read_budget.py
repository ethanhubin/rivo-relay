"""Cooperative limits for HTTP reads; never cancel submitted mutations."""
from contextlib import contextmanager
from contextvars import ContextVar
import queue
import select
import socket
import ssl
import threading
import time

from .observability import event

_prediction_cancel = ContextVar("prediction_cancel", default=None)

@contextmanager
def prediction_cancellation(cancelled):
    token = _prediction_cancel.set(cancelled)
    try:
        yield
    finally:
        _prediction_cancel.reset(token)


_current = ContextVar('read_budget', default=None)


class ReadStopped(RuntimeError):
    http_status = 504
    code = 'read_deadline'

    def __init__(self, message, *, reason='deadline'):
        super().__init__(message)
        self.reason = reason if reason in ('deadline', 'client_disconnected', 'connection_closed') else 'unknown'


@contextmanager
def read_budget(connection=None, seconds=30):
    token = _current.set((time.monotonic() + seconds, connection))
    try:
        checkpoint()
        yield
        checkpoint()
    finally:
        _current.reset(token)


def checkpoint():
    cancelled = _prediction_cancel.get()
    if cancelled is not None and cancelled():
        raise ReadStopped("Prediction invalidated")
    budget = _current.get()
    if budget is None:
        return
    deadline, connection = budget
    if time.monotonic() >= deadline:
        raise ReadStopped('Read deadline exceeded')
    # TLS sockets cannot MSG_PEEK. They still receive the deadline protection.
    if connection is not None and not isinstance(connection, ssl.SSLSocket):
        try:
            if select.select([connection], [], [], 0)[0] and not connection.recv(1, socket.MSG_PEEK):
                raise ReadStopped('Read client disconnected', reason='client_disconnected')
        except OSError as error:
            raise ReadStopped('Read connection closed', reason='connection_closed') from error


def read_timeout(maximum):
    """Limit a blocking read to the time left in this request."""
    checkpoint()
    budget = _current.get()
    if budget is None:
        return maximum
    remaining = budget[0] - time.monotonic()
    if remaining < .001:
        raise ReadStopped('Read deadline exceeded')
    return min(maximum, remaining)


@contextmanager
def read_lock(lock):
    started = time.monotonic()
    acquired = False
    waited = None
    try:
        if _current.get() is None:
            lock.acquire()
            acquired = True
        else:
            while not acquired:
                checkpoint()
                acquired = lock.acquire(timeout=.1)
            checkpoint()
        waited = time.monotonic() - started
        yield
    finally:
        if acquired:
            lock.release()
        waited = time.monotonic() - started if waited is None else waited
        if waited >= 1:
            event('read_lock_wait', duration_ms=round(waited * 1000, 2), acquired=acquired)


@contextmanager
def read_flight(lock, flights, key):
    """Serialize matching reads. Keep the lock while any reader holds or awaits it,
    even if the corresponding cache entry is evicted during the read.
    """
    with lock:
        entry = flights.get(key)
        if entry is None:
            entry = flights[key] = [threading.Lock(), 0]
        entry[1] += 1
    try:
        with read_lock(entry[0]):
            yield
    finally:
        with lock:
            entry[1] -= 1
            if not entry[1]:
                flights.pop(key)


def read_reply(reply, timeout):
    if _current.get() is None and _prediction_cancel.get() is None:
        return reply.get(timeout=timeout)
    deadline = time.monotonic() + timeout
    while True:
        checkpoint()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise queue.Empty
        try:
            return reply.get(timeout=min(.1, remaining))
        except queue.Empty:
            pass
