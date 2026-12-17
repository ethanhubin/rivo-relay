"""Connect to an existing Codex daemon. Process handoff is handled separately.

The request/notification separation follows QiGuang's app-server transport.
The Unix WebSocket protocol is verified against Codex 0.159.x. A connection
alone does not prove that Desktop uses the same runtime.
"""
from __future__ import annotations

import json
import os
import queue
import threading
import uuid
from pathlib import Path
from typing import Callable, Optional

from .notifications import NotificationQueue
from ..read_budget import checkpoint, read_reply

# A single native image-generation turn can contain many inline images.
# Keep a finite ceiling while allowing it to reach the media projection layer.
MAX_NATIVE_MESSAGE_BYTES = 128 * 1024 * 1024
AUTH_READS = frozenset({'account/rateLimits/read', 'account/read', 'model/list'})


class NativeMessageTooLarge(ValueError):
    """The native transport rejected an oversized message."""


class CodexError(RuntimeError):
    def __init__(self, message, *, code="native_unavailable", http_status=503,
                 request_sent=False, native_code=None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.request_sent = request_sent
        self.definite = not request_sent
        self.native_code = native_code


class NativeConnection:
    def __init__(self, socket_path=None, on_event: Optional[Callable] = None,
                 codex_home=None, timeout=30):
        self.codex_home = Path(codex_home or os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
        self.socket_path = str(socket_path or self.codex_home / "app-server-control/app-server-control.sock")
        self.on_event = on_event or (lambda event: None)
        self.timeout = timeout
        self.generation = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._pending = {}
        self._counter = 0
        self._socket = None
        self._ready = False
        self._events = NotificationQueue(maxsize=1024)
        self._dispatch_stop = threading.Event()
        self._readers = set()
        self._closed = False
        self._info = {}
        self._process = {}
        self._last_error = None
        self._dispatcher = threading.Thread(target=self._dispatch, daemon=True,
                                            name="rivo-native-events")
        self._dispatcher.start()

    def start(self):
        with self._start_lock:
            with self._lock:
                if self._closed:
                    raise CodexError("原生连接已关闭")
                if self._socket is not None:
                    return self.status()
            try:
                from websockets.sync.client import unix_connect
                sock = unix_connect(self.socket_path, uri="ws://codex-app-server/rpc",
                                    open_timeout=5, close_timeout=2,
                                    max_size=MAX_NATIVE_MESSAGE_BYTES, max_queue=4)
            except Exception as error:
                self._last_error = "无法连接已有 Codex 运行时"
                raise CodexError(self._last_error) from error
            with self._lock:
                self.generation = uuid.uuid4().hex
                self._socket = sock
                self._ready = False
                generation = self.generation
            reader = threading.Thread(target=self._read, args=(sock, generation), daemon=True,
                                      name="rivo-native-reader")
            with self._lock:
                self._readers.add(reader)
            reader.start()
            try:
                self._info = self.request("initialize", {
                    "clientInfo": {"name": "rivo_relay", "title": "Rivo Relay", "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True},
                }, timeout=10)
                self.notify("initialized", {})
                self._process = self.request("server/diagnostics", {}, timeout=5).get("process", {})
                self._last_error = None
                self._ready = True
                return self.status()
            except Exception:
                sock.close()
                raise

    def status(self):
        with self._lock:
            return {"connected": self._socket is not None and self._ready, "transport": "unix-websocket",
                    "runtime": "existing-codex-daemon", "desktopShared": None,
                    "desktopVerification": "requires_desktop_confirmation",
                    "runtimeId": self._process.get("id"), "generation": self.generation,
                    "platform": self._info.get("platformOs"),
                    "version": self._info.get("userAgent"), "error": self._last_error}

    def native_host_info(self):
        from .host_probe import native_host_info, local_native_host_info
        try:
            return native_host_info(self)
        except CodexError as error:
            if error.code != 'native_host_unverified':
                raise
            return local_native_host_info(self)

    def request(self, method, params=None, *, timeout=None, expected_generation=None):
        interruptible = method in {'prediction', 'thread/sample', 'thread/read', 'thread/turns/list',
            'thread/list', 'thread/loaded/list', 'thread/goal/get', 'project/list',
            'project/read', *AUTH_READS,
            'config/read', 'fs/readDirectory', 'fs/readFile', 'fs/getMetadata',
            'server/diagnostics'}
        if interruptible:
            checkpoint()
        reply = queue.Queue(maxsize=1)
        with self._lock:
            if expected_generation is not None and expected_generation != self.generation:
                raise CodexError('原生交互连接已变化', code='interaction_expired', http_status=409)
            sock = self._socket
            if sock is None:
                raise CodexError("Codex 运行时未连接")
            self._counter += 1
            request_id = self._counter
            self._pending[request_id] = reply
            try:
                sock.send(json.dumps({"id": request_id, "method": method, "params": params or {}}))
            except CodexError:
                self._pending.pop(request_id, None)
                raise
            except Exception as error:
                self._pending.pop(request_id, None)
                raise CodexError("Codex 请求发送中断，需核对结果", request_sent=True) from error
        try:
            # Metadata reads and optional predictions are interruptible. Resume,
            # repair and mutations must retain their result/reconciliation semantics.
            reader = read_reply if interruptible else lambda q, timeout: q.get(timeout=timeout)
            response = reader(reply, self.timeout if timeout is None else timeout)
        except Exception as error:
            if method in {'thread/sample', 'prediction'}:
                # Cancel the exact native request; do not wait for cancellation acknowledgement.
                with self._lock:
                    if self._socket is sock:
                        self._counter += 1
                        try:
                            sock.send(json.dumps({'id': self._counter, 'method': 'prediction/cancel' if method == 'prediction' else 'thread/sample/cancel',
                                                  'params': {'requestId': request_id}}))
                        except Exception:
                            pass
            if not isinstance(error, queue.Empty):
                raise
            raise CodexError("Codex 请求超时，需核对结果", code="native_timeout", request_sent=True) from error
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
        if isinstance(response, Exception):
            raise response
        error = response.get("error")
        if error:
            message = str(error.get("message") or "Codex 拒绝请求")
            unsupported = error.get("code") == -32601 or (
                error.get("code") == -32600 and
                message.startswith(f"Invalid request: unknown variant `{method}`"))
            detail = message.lower()
            auth_failed = any(marker in detail for marker in (
                "token_revoked", "invalidated oauth token", "access token could not be refreshed",
                "refresh_token_reused", "refresh_token_expired", "refresh_token_revoked"))
            if not auth_failed and method in AUTH_READS:
                auth_failed = error.get("code") == 401 or any(marker in detail for marker in (
                    "401 unauthorized", "token_expired", "expired oauth token", "invalid_token"))
            if auth_failed:
                message = "Codex 登录已失效，请在节点上重新登录后刷新，无需重新配对手机。"
            missing = "thread not found" in message.lower() or "thread does not exist" in message.lower()
            request_sent = error.get('requestSent', getattr(self, '_error_request_sent', False))
            raise CodexError(message, code="native_auth_required" if auth_failed else "native_method_unsupported" if unsupported else "native_rejected",
                             http_status=501 if unsupported else (404 if missing else 409),
                             request_sent=request_sent is not False, native_code=error.get("code"))
        return response.get("result") or {}

    def notify(self, method, params=None):
        self._send({"method": method, "params": params or {}})

    def respond(self, request_id, result, *, expected_generation=None):
        self._send({"id": request_id, "result": result}, expected_generation=expected_generation)

    def _send(self, message, *, expected_generation=None):
        with self._lock:
            if expected_generation is not None and expected_generation != self.generation:
                raise CodexError('原生交互连接已变化', code='interaction_expired', http_status=409)
            if self._socket is None:
                raise CodexError("Codex 运行时未连接")
            try:
                self._socket.send(json.dumps(message))
            except Exception as error:
                raise CodexError("Codex 响应发送中断，需刷新状态", request_sent=True) from error

    def _read(self, sock, generation):
        oversized = False
        try:
            for raw in sock:
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ValueError("invalid native envelope")
                if "method" not in message and "id" in message:
                    with self._lock:
                        target = self._pending.get(message["id"])
                    if target:
                        target.put_nowait(message)
                elif "method" in message:
                    self._receive_event({**message, "connectionId": generation})
        except Exception as error:
            oversized = isinstance(error, NativeMessageTooLarge) or any(
                getattr(getattr(error, field, None), 'code', None) == 1009 for field in ('sent', 'rcvd'))
        finally:
            with self._lock:
                self._readers.discard(threading.current_thread())
                if self._socket is not sock:
                    return
                self._socket = None
                self._ready = False
                self._last_error = None if self._closed else "Codex 连接已断开，请重新读取会话"
                for target in self._pending.values():
                    try:
                        target.put_nowait(CodexError(
                            "原生单条响应超过大小上限" if oversized else "Codex 连接断开，需核对结果",
                            code='native_response_too_large' if oversized else 'native_unavailable',
                            request_sent=True))
                    except queue.Full:
                        pass
            try:
                sock.close()
            finally:
                self._events.put_disconnect({"method": "relay/nativeDisconnected", "params": {},
                                             "connectionId": generation})

    def _receive_event(self, event):
        self._events.put_nowait(event)

    def _dispatch(self):
        while not self._dispatch_stop.is_set():
            try:
                event = self._events.get(timeout=.2)
            except queue.Empty:
                continue
            if event is None:
                return
            try:
                self.on_event(event)
            except Exception:
                # A consumer must not terminate the native response reader.
                continue

    def close(self):
        with self._lock:
            self._closed = True
            sock = self._socket
            readers = list(self._readers)
        try:
            if sock:
                sock.close()
        finally:
            self._stop_dispatch(readers)

    def _stop_dispatch(self, readers):
        self._dispatch_stop.set()
        try:
            self._events.put_nowait(None)
        except queue.Full:
            pass
        for reader in readers:
            if reader is not threading.current_thread():
                reader.join(timeout=3)
        if self._dispatcher is not threading.current_thread():
            self._dispatcher.join(timeout=3)
