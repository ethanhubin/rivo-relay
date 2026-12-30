"""Choose a writer for new subscriptions without moving an existing writer."""
from __future__ import annotations

import threading
from contextlib import contextmanager
import time
import uuid

from .connection import CodexError, NativeConnection
from .desktop import DesktopConnection


class RuntimeConnection:
    def __init__(self, socket_path=None, on_event=None, codex_home=None, *, mode='auto',
                 bridge_directory=None, codex_executable=None, native=None, desktop=None, clock=time.monotonic):
        if mode not in {'auto', 'desktop', 'app_server', 'stdio'}:
            raise ValueError('invalid Codex runtime mode')
        self.mode, self.on_event, self._clock = mode, on_event or (lambda _: None), clock
        if native is None:
            from .owned_writer import SessionWriters, StdioMetadata
            if mode == 'stdio':
                if socket_path:
                    raise ValueError('stdio mode cannot use --native-socket')
                metadata = StdioMetadata(codex_executable, codex_home)
            else:
                metadata = NativeConnection(socket_path, codex_home=codex_home)
            native = SessionWriters(metadata)
        self.native = native
        self.desktop = desktop or DesktopConnection(bridge_directory, codex_home=codex_home)
        self.codex_home, self.socket_path = self.native.codex_home, self.native.socket_path
        self.generation = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._probe_lock = threading.Lock()
        self._start_close_locks = {name: threading.RLock() for name in ('app_server', 'desktop')}
        self._pins, self._requests = {}, {}
        # History probes pin routing too, but only real subscriptions own work
        # that must be checked before an update stops this Relay.
        self._subscriptions = set()
        self._backend_generations = {'app_server': self.native.generation, 'desktop': self.desktop.generation}
        self._preferred = 'desktop' if mode == 'desktop' else 'app_server'
        self._candidate_since, self._last_probe = None, float('-inf')
        self._identity_pair = None
        self._identity_error = None
        self._closed = False
        self.native.on_event = lambda event: self._event('app_server', event)
        self.desktop.on_event = lambda event: self._event('desktop', event)

    def _backend(self, name):
        return self.desktop if name == 'desktop' else self.native

    def _start_backend(self, name):
        # Socket construction may publish its transport after close was called.
        # Serialize only this backend's lifetime, never the routing lock or the
        # other backend's live requests. close marks the fence before waiting.
        with self._start_close_locks[name]:
            if self._closed:
                raise CodexError('Codex 连接已关闭')
            backend = self._backend(name)
            try:
                return backend.start()
            finally:
                if self._closed:
                    backend.close()

    def _observe_backend_generation(self, name):
        """Retire one writer even if its old disconnect notification arrived late."""
        with self._lock:
            backend = self._backend(name)
            if self._backend_generations.get(name) == backend.generation:
                return
            self._backend_generations[name] = backend.generation
            affected = name in self._pins.values() or any(value[0] == name for value in self._requests.values())
        if affected:
            self._event(name, {'method': 'relay/nativeDisconnected', 'params': {},
                               'connectionId': backend.generation})

    def start(self):
        with self._lock:
            if self._closed:
                raise CodexError('Codex 连接已关闭')
        # Connection establishment never holds the routing lock. Live owned
        # writers can keep responding while the metadata connection reconnects.
        if self.mode == 'desktop':
            self._start_backend('desktop')
            self._observe_backend_generation('desktop')
        else:
            try:
                self._start_backend('app_server')
            except CodexError:
                if self.mode in {'app_server', 'stdio'}: raise
            self._observe_backend_generation('app_server')
            self._refresh()
        with self._lock:
            if self._closed or not self._backend(self._preferred).status().get('connected'):
                raise CodexError('所选 Codex 运行时尚未连接')
        return self.status()

    def _refresh(self):
        if not self._probe_lock.acquire(blocking=False): return
        try:
            if not self._closed: self._refresh_locked()
        finally:
            self._probe_lock.release()

    def _refresh_locked(self):
        self._observe_backend_generation('app_server')
        self._observe_backend_generation('desktop')
        if self.mode != 'auto' or self._clock() - self._last_probe < 1:
            return
        self._last_probe = self._clock()
        if self.native.status().get('sessionIsolation'):
            self._preferred = 'app_server'
            return
        try:
            self._start_backend('desktop')
        except CodexError:
            pass
        if self._closed:
            return
        self._observe_backend_generation('desktop')
        # With per-session ownership, auto discovery must not silently route an
        # App-created/resumed thread back into Desktop's shared writer. Explicit
        # desktop mode remains available for intentional Desktop sharing.
        if self.native.status().get('sessionIsolation'):
            self._preferred = 'app_server'
            return
        ready = self.desktop.status().get('connected', False)
        native_ready = self.native.status().get('connected', False)
        if ready and native_ready:
            pair = (self.native.generation, self.desktop.generation)
            if pair != self._identity_pair:
                try:
                    daemon, desktop = self.native.native_host_info(), self.desktop.native_host_info()
                    if any(daemon.get(key) != desktop.get(key) for key in ('hostName', 'codexHome', 'platform')):
                        raise CodexError('Desktop 与所选原生主机不一致', code='desktop_host_mismatch')
                    self._identity_pair, self._identity_error = pair, None
                except CodexError as error:
                    self._identity_error = str(error)
            ready = self._identity_pair == pair and not self._identity_error
        if ready and not native_ready and (self._identity_pair is None or
                                          self._identity_pair[1] != self.desktop.generation):
            # A forwarded socket may point at an entirely different host. Auto
            # cannot replace an unavailable target with the local Desktop home.
            ready = False
            self._identity_error = '所选原生主机尚未核对；不会自动切换到 Desktop'
        if ready:
            if self._candidate_since is None:
                self._candidate_since = self._clock()
            if not native_ready or self._clock() - self._candidate_since >= 2:
                self._preferred = 'desktop'
        else:
            self._candidate_since = None
            self._preferred = 'app_server'

    def update_threads(self):
        with self._lock:
            result = set(self._subscriptions)
        result.update(getattr(self.native, 'update_threads', lambda: [])())
        return result

    def replace_stdio(self, previous, candidate):
        """Publish an already verified pool only inside the idle admission gate."""
        with self._start_close_locks['app_server'], self._lock:
            if (self.mode != 'stdio' or self._closed or self.native is not previous
                    or self._requests or not candidate.status().get('metadataConnected')):
                return False
            previous.on_event = lambda _: None
            self.native = candidate
            candidate.on_event = lambda event: self._event('app_server', event)
            self._backend_generations['app_server'] = candidate.generation
            self._pins.clear()
            self._subscriptions.clear()
            self.generation = uuid.uuid4().hex
            return True

    def status(self):
        with self._lock:
            result = dict(self._backend(self._preferred).status())
            bridge = dict(self.desktop.status().get('bridge', {}))
            bridge['error'] = self._identity_error or self.desktop.status().get('error')
            # Keep per-thread routes private and the Android identity probe bounded.
            result.update(runtimeMode=self.mode, preferredWriter=self._preferred, bridge=bridge,
                          generation=self.generation, pinnedWriterCount=len(self._pins),
                          writerGenerations=dict(self._backend_generations))
            return result

    def request(self, method, params=None, *, timeout=None):
        params = params or {}
        thread_id = params.get('threadId') or params.get('conversationId')
        with self._lock:
            pinned = thread_id in self._pins
        if not pinned: self._refresh()
        with self._lock:
            if self._closed: raise CodexError('Codex 连接已关闭')
            name = self._pins.get(thread_id, self._preferred)
            backend = self._backend(name)
            if not backend.status().get('connected'):
                # A created/unmaterialized or active thread must never be retried
                # through a different connection just because its writer vanished.
                raise CodexError('会话所属原生连接不可用，请等待该连接恢复',
                                 code='writer_unavailable')
            generation = backend.generation
        result = backend.request(method, params, timeout=timeout)
        with self._lock:
            if method in {'thread/start', 'thread/fork', 'thread/resume'}:
                selected = result.get('thread', {}).get('id') or thread_id
                if selected:
                    self._pins[selected] = name
                    self._subscriptions.add(selected)
            elif method == 'thread/unsubscribe' and thread_id:
                self._pins.pop(thread_id, None)
                self._subscriptions.discard(thread_id)
            if backend.generation != generation:
                raise CodexError('原生连接已变化，请核对结果', request_sent=True)
        return result

    def sample_prediction(self, params):
        with self._lock:
            if self._closed: return {}
            backend = self._backend(self._pins.get(params['threadId'], self._preferred))
        sample = getattr(backend, 'sample_prediction', None)
        if sample: return sample(params)
        if params['threadId'] not in backend.request('thread/loaded/list', {}).get('data', []): return {}
        return backend.request('thread/sample', params, timeout=30)

    def can_answer_questions(self, thread_id):
        with self._lock:
            if self._closed: return False
            backend = self._backend(self._pins.get(thread_id, self._preferred))
        check = getattr(backend, 'can_answer_questions', None)
        if check:
            return check(thread_id)
        return thread_id in backend.request('thread/loaded/list', {}).get('data', [])

    def answer_questions(self, params, *, start_turn=False):
        with self._lock:
            if self._closed: raise CodexError('Codex 连接已关闭')
            backend = self._backend(self._pins.get(params['threadId'], self._preferred))
            generation = backend.generation
        answer = getattr(backend, 'answer_questions', None)
        result = answer(params, start_turn=start_turn) if answer else backend.request('turn/start' if start_turn else 'turn/steer', params)
        if backend.generation != generation:
            raise CodexError('回答连接已变化，请核对结果', request_sent=True)
        return result

    def respond(self, request_id, result, *, expected_generation=None):
        with self._lock:
            if expected_generation is not None and expected_generation != self.generation:
                raise CodexError('原生交互连接已变化', code='interaction_expired', http_status=409)
            selected = self._requests.get(request_id)
            if selected is None:
                raise CodexError('原生交互已失效', code='interaction_expired', http_status=409)
            name, generation, native_id = selected
            backend = self._backend(name)
            if generation != backend.generation:
                raise CodexError('原生交互连接已变化', code='interaction_expired', http_status=409)
        answer = backend.respond(native_id, result, expected_generation=generation)
        with self._lock:
            self._requests.pop(request_id, None)
        return answer

    def notify(self, method, params=None):
        return self._backend(self._preferred).notify(method, params)

    def native_host_info(self):
        descriptor = self._backend(self._preferred).native_host_info()
        return {**descriptor, 'generation': self.generation}

    def history_host_connection(self, thread_id):
        """Bind the probe, repair, and following subscription to one native host.

        The backend generation, rather than the multiplexer's event generation,
        fences helpers when only one of the two transports reconnects.
        """
        with self._lock:
            pinned = thread_id in self._pins
        if not pinned: self._refresh()
        with self._lock:
            self._pins.setdefault(thread_id, self._preferred)
            return self._thread_host(thread_id)

    def activity_host_connection(self, thread_id):
        # A catalog scan only needs the host for this read. It must respect
        # existing routes without claiming a writer for every cold thread.
        with self._lock:
            return self._thread_host(thread_id)

    def _thread_host(self, thread_id):
        backend = self._backend(self._pins.get(thread_id, self._preferred))
        bind = getattr(backend, 'history_host_connection', None)
        return bind(thread_id) if bind else backend

    @contextmanager
    def auxiliary_connection(self):
        self.start()
        with self._lock:
            backend = self._backend(self._preferred)
            generation = backend.generation
        lease = getattr(backend, 'auxiliary_connection', None)
        if lease:
            with lease() as helper: yield helper
        else:
            yield backend
        if backend.generation != generation:
            raise CodexError('原生连接已变化，请核对上传结果', request_sent=True)

    def owns_writer(self, thread_id):
        return self._pins.get(thread_id, self._preferred) == 'app_server' and getattr(self.native, 'owns', lambda _: False)(thread_id)

    def writer_owner(self, thread_id):
        if self._pins.get(thread_id, self._preferred) == 'app_server':
            inspect = getattr(self.native, 'writer_owner', None)
            return inspect(thread_id) if inspect else None
        return None

    @contextmanager
    def prepare_takeover(self, thread_id):
        if self._pins.get(thread_id, self._preferred) != 'app_server':
            raise CodexError('所选运行时不支持独立接管', code='handoff_desktop_shared', http_status=409)
        with self.native.prepare_takeover(thread_id) as acquire:
            def resume(params):
                result = acquire(params)
                with self._lock:
                    self._pins[thread_id] = 'app_server'
                    self._subscriptions.add(thread_id)
                return result
            yield resume

    def release_writer(self, thread_id, expected):
        return self.native.release(thread_id, expected)

    def verify_release_history(self, thread_id):
        metadata = getattr(self.native, 'metadata', None)
        if metadata is not None:
            metadata.request('thread/read', {'threadId': thread_id, 'includeTurns': False})
            metadata.request('thread/turns/list', {'threadId': thread_id, 'limit': 1,
                                                 'sortDirection': 'desc', 'itemsView': 'full'})

    def _event(self, name, event):
        backend = self._backend(name)
        if event.get('connectionId', backend.generation) != backend.generation:
            return
        self._observe_backend_generation(name)
        forwarded = {**event, 'connectionId': self.generation, 'writerKind': name}
        with self._lock:
            if backend is not self._backend(name) or forwarded['connectionId'] != self.generation:
                return
            thread_id = event.get('params', {}).get('threadId')
            if thread_id in self._pins and self._pins[thread_id] != name:
                return
            if 'id' in event:
                key = f'{name}:{backend.generation}:{type(event["id"]).__name__}:{event["id"]}'
                self._requests[key] = (name, backend.generation, event['id'])
                forwarded['id'] = key
            if event.get('method') in {'serverRequest/resolved', 'serverRequest/completed'}:
                native_id = event.get('params', {}).get('requestId')
                key = f'{name}:{backend.generation}:{type(native_id).__name__}:{native_id}'
                self._requests.pop(key, None)
                forwarded['params'] = {**event.get('params', {}), 'requestId': key}
            if event.get('method') == 'relay/writerDisconnected':
                expired = []
                native_expired = set(event.get('params', {}).get('requestIds', []))
                for key, value in list(self._requests.items()):
                    if value[0] == name and value[2] in native_expired:
                        expired.append(key)
                        self._requests.pop(key, None)
                forwarded['params'] = {**event.get('params', {}), 'requestIds': expired}
            if event.get('method') == 'relay/nativeDisconnected':
                expired = [key for key, value in self._requests.items() if value[0] == name]
                self._requests = {key: value for key, value in self._requests.items() if value[0] != name}
                # Idle fallback discovery must not clear the live Desktop view.
                if name != self._preferred and name not in self._pins.values() and not expired:
                    return
                forwarded['method'] = 'relay/writerDisconnected'
                forwarded['params'] = {'writerKind': name, 'requestIds': expired,
                                       'threadIds': [key for key, value in self._pins.items() if value == name]}
            elif event.get('method') == 'qiguang/desktopConnectionState':
                forwarded['method'] = 'relay/desktopConnectionState'
        self.on_event(forwarded)

    def close(self):
        with self._lock:
            self._closed = True
        try:
            with self._start_close_locks['desktop']:
                self.desktop.close()
        finally:
            with self._start_close_locks['app_server']:
                self.native.close()
