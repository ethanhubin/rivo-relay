"""One Relay-owned stdio app-server per thread, following QiGuang's writer lifecycle.

The selected daemon proves the executable and CODEX_HOME; it is not used to
resume/start threads. Never infer a local home from a forwarded socket.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import os
import json
import tempfile
import re
from pathlib import Path
import signal
import select
import socket
import subprocess
import sys
import threading
import time
import uuid
import weakref

from .connection import AUTH_READS, CodexError, NativeConnection, NativeMessageTooLarge
from .native_history_host import verify_runtime
from .writers import WriterProcesses
from ..observability import event
from ..read_budget import read_lock


MAX_STDIO_MESSAGE_CHARS = 128 * 1024 * 1024
AUTH_RETRY_SECONDS = 15


def executable_identity(path):
    # An app bundle can be replaced atomically while its old pipes stay open.
    # This is only a change detector. It never substitutes for host verification.
    try:
        info = os.stat(path)
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    except OSError:
        return None


class _ProcessSocket:
    def __init__(self, process):
        self.process = process
        self._close_lock = threading.Lock()
        self._finished = False
        if os.name != 'nt':
            os.set_blocking(process.stdin.fileno(), False)

    def send(self, raw):
        if os.name == 'nt':
            return self._send_windows(raw)
        data = memoryview((raw + '\n').encode('utf-8'))
        deadline = time.monotonic() + 30
        fd = self.process.stdin.fileno()
        try:
            while data:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                    raise TimeoutError('writer input stalled')
                try:
                    written = os.write(fd, data)
                except BlockingIOError:
                    continue
                if not written:
                    raise BrokenPipeError('writer input closed')
                data = data[written:]
        except Exception:
            # A partial JSON line cannot be reused for the next request.
            self.close()
            raise

    def _send_windows(self, raw):
        # select() accepts sockets only on Windows. A bounded writer thread is
        # cancelled by closing its owned job when a pipe stops consuming input.
        done = threading.Event()
        errors = []
        def write():
            try:
                data = memoryview((raw + '\n').encode('utf-8'))
                while data:
                    size = os.write(self.process.stdin.fileno(), data)
                    if not size:
                        raise BrokenPipeError('writer input closed')
                    data = data[size:]
            except Exception as error:
                errors.append(error)
            finally:
                done.set()
        worker = threading.Thread(target=write, daemon=True, name='rivo-windows-pipe-write')
        worker.start()
        if not done.wait(30):
            self.close()
            worker.join(timeout=3)
            raise TimeoutError('writer input stalled')
        if errors:
            self.close()
            raise errors[0]

    def __iter__(self):
        try:
            while True:
                line = self.process.stdout.readline(MAX_STDIO_MESSAGE_CHARS + 1)
                if not line:
                    return
                if len(line) > MAX_STDIO_MESSAGE_CHARS:
                    raise NativeMessageTooLarge('native message exceeds limit')
                yield line
        finally:
            self.process.stdout.close()

    def close(self):
        with self._close_lock:
            if self._finished:
                return
            p = self.process
            if os.name == 'nt':
                job = getattr(p, '_rivo_job', None)
                if job is None:
                    raise CodexError('Windows writer 缺少进程组身份，拒绝按 PID 清理')
                job.terminate()
                p.wait(timeout=5)
                p.stdin.close()
                job.close()
                self._finished = True
                return
            try:
                p.stdin.close()
            except (OSError, ValueError):
                pass
            if p.poll() is None:
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            # A parent may exit before its command children. Its private process
            # group remains the cleanup boundary even after the parent exits.
            try:
                self._stop_group()
            except PermissionError:
                # A group can disappear between signalling and collecting
                # the child. Only ESRCH *and* confirmed parent exit suffice.
                if p.poll() is None:
                    raise
                try:
                    os.killpg(p.pid, 0)
                except ProcessLookupError:
                    pass
                else:
                    raise
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired as error:
                raise CodexError('会话 writer 尚未退出', code='writer_still_held', http_status=409) from error
            self._finished = True

    def _stop_group(self):
        p = self.process
        try:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                os.killpg(p.pid, sig)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    p.poll()
                    os.killpg(p.pid, 0)
                    time.sleep(.05)
        except ProcessLookupError:
            return


class OwnedWriter(NativeConnection):
    def __init__(self, descriptor, on_event):
        super().__init__(codex_home=descriptor['codexHome'], on_event=on_event)
        self.descriptor = descriptor
        self.socket_path = None
        self.process = None
        self._identity = None
        self.image = None
        self.identity_failed = False
        self._history_request = None
        from .host_commands import NativeProcessCommands
        self._commands = NativeProcessCommands(self)

    def start(self):
        with self._start_lock:
            if self.process is not None:
                if not self.status()['connected']:
                    raise CodexError('此会话 writer 已退出，请重新核对后恢复', code='writer_unavailable')
                return self.status()
            if self._closed:
                raise CodexError('会话 writer 已关闭', code='writer_unavailable')
            allowed = ('HOME', 'USER', 'LOGNAME', 'PATH', 'TMPDIR', 'LANG', 'LC_ALL',
                       'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
                       'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy')
            env = {key: os.environ[key] for key in allowed if key in os.environ}
            if os.name == 'nt':
                allowed_windows = {'systemroot', 'windir', 'comspec', 'pathext', 'userprofile',
                                   'appdata', 'localappdata', 'temp', 'tmp', 'programdata',
                                   'programfiles', 'programfiles(x86)', 'systemdrive', 'path'}
                env.update({key: value for key, value in os.environ.items() if key.lower() in allowed_windows})
            env['CODEX_HOME'] = str(self.codex_home)
            if os.name == 'nt' and self.descriptor.get('windowsSandboxPackageFamily'):
                env['CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY'] = self.descriptor['windowsSandboxPackageFamily']
            transport = None
            try:
                spawn = subprocess.Popen
                options = {'start_new_session': True}
                if os.name == 'nt':
                    from .windows_process import spawn_owned
                    spawn, options = spawn_owned, {}
                command = [self.descriptor['executable'], 'app-server', '--stdio']
                if os.name == 'nt' and self.descriptor.get('windowsSandboxPackageFamily'):
                    # Match Desktop's Windows sandbox feature configuration.
                    # This does not guarantee Session 0 runner compatibility.
                    command += ['--enable', 'windows_sandbox_service']
                self.image = executable_identity(command[0])
                self.process = spawn(command,
                    cwd=str(self.codex_home), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True, encoding='utf-8', errors='replace', **options)
                self._identity = WriterProcesses(self.codex_home).identity(self.process.pid)
                transport = self._socket = _ProcessSocket(self.process)
                self.generation = uuid.uuid4().hex
                reader = threading.Thread(target=self._read, args=(self._socket, self.generation), daemon=True,
                                          name='rivo-owned-writer-reader')
                self._readers.add(reader)
                reader.start()
                self._info = self.request('initialize', {
                    'clientInfo': {'name': 'Codex Desktop', 'title': 'Codex Desktop', 'version': '1'},
                    'capabilities': {'experimentalApi': True}}, timeout=15)
                self.notify('initialized')
                if os.name == 'nt' and self.descriptor.get('windowsSandboxPackageFamily'):
                    self.request('experimentalFeature/enablement/set', {'enablement': {'windows_sandbox_service': True}}, timeout=10)
                self._process = self.request('server/diagnostics', {}, timeout=5).get('process', {})
                if (int(self._process.get('id', 0)) != self.process.pid or not self._identity
                        or Path(self._identity['executable']).resolve() != Path(self.descriptor['executable']).resolve()):
                    raise CodexError('会话 writer 身份无法核对', code='native_host_unverified')
                self._ready = True
                return self.status()
            except Exception:
                # EOF clears _socket before closing stdin. Once the transport
                # exists, never wrap those pipes again during startup cleanup.
                if self.process is not None and transport is None and self.process.poll() is None:
                    _ProcessSocket(self.process).close()
                super().close()
                raise

    def _receive_event(self, event):
        if not self._commands.event(event):
            super()._receive_event(event)

    def host_command(self, params, *, timeout=None):
        if os.name != 'nt' and sys.platform != 'darwin':
            raise CodexError('此节点未启用本机进程接口')
        command = params.get('command', [])
        if os.name == 'nt' and command[:1] == ['python3']:
            interpreter = Path(sys.executable).with_name('python.exe')
            params = {**params, 'command': [str(interpreter), *command[1:]]}
        return self._commands.run(params, timeout)

    def request(self, method, params=None, *, timeout=None):
        if method == 'thread/turns/list' and self._history_request is not None:
            # History callers can pin this writer for identity and live state.
            # The full page is still read on the separate metadata transport.
            return self._history_request(params, timeout=timeout)
        if os.name == 'nt' and method == 'command/exec' and (params or {}).get('command', [])[:1] == ['python3']:
            # Internal helpers use the interpreter that hosts this local Relay,
            # never a Windows Store alias or a different machine's Python path.
            params = {**params, 'command': [sys.executable, *params['command'][1:]]}
        return super().request(method, params, timeout=timeout)

    def status(self):
        result = super().status()
        result.update(runtime='relay-session-writer', desktopShared=False, desktopVerification='not_shared',
                      transport='stdio', ownedWriter=True)
        if os.name == 'nt':
            result['hostCommands'] = 'native-process'
        return result

    def native_host_info(self):
        if (not self.process or self.process.poll() is not None or not self._identity
                or WriterProcesses(self.codex_home).identity(self.process.pid) != self._identity):
            self.identity_failed = True
            raise CodexError('会话 writer 身份已变化', code='native_host_unverified', http_status=409)
        self.identity_failed = False
        return {**self.descriptor, 'pid': self.process.pid, 'processStart': self._identity['start'],
                'generation': self.generation, 'identityMethod': 'relay-owned-child', 'processStartMethod': 'windows-filetime' if os.name == 'nt' else 'ps-lstart',
                'platform': sys.platform, 'hostName': socket.gethostname()}


class StdioMetadata:
    """Explicit local metadata process; no fallback from an existing daemon.

    A fresh metadata child may reconnect; session writers keep their own pins.
    """
    def __init__(self, executable, codex_home):
        if not executable or not Path(executable).is_absolute() or not Path(executable).is_file():
            raise ValueError('stdio mode requires an absolute Codex executable')
        if os.name == 'nt' and not re.fullmatch(r'codex(?:-x86_64-pc-windows-msvc)?\.exe', Path(executable).name, re.IGNORECASE):
            raise ValueError('Windows stdio mode requires codex.exe, not a shell wrapper')
        self.codex_home = Path(codex_home or os.environ.get('CODEX_HOME', '~/.codex')).expanduser().resolve()
        if not self.codex_home.is_dir():
            raise ValueError('CODEX_HOME must already exist; log in to Codex first')
        self.socket_path = None
        self.on_event = lambda _: None
        self._descriptor = {'executable': str(Path(executable).resolve()), 'codexHome': str(self.codex_home)}
        if os.name == 'nt':
            from .windows_process import desktop_package_family
            family = desktop_package_family(executable)
            if family:
                self._descriptor['windowsSandboxPackageFamily'] = family
        self._writer = self._create()
        self._closed = False
        self._usage_lock = threading.Lock()
        self._inflight = 0
        self.auth_retry_after = 0

    def _create(self):
        return OwnedWriter(self._descriptor, lambda event: self.on_event(event))

    @property
    def generation(self):
        return self._writer.generation

    def start(self):
        if self._closed:
            raise CodexError('原生连接已关闭')
        if self._writer.process is not None and not self._writer.status().get('connected'):
            self._writer.close()
            self._writer = self._create()
            self.auth_retry_after = 0
        return self._writer.start()

    def status(self):
        result = self._writer.status()
        return {**result, 'runtime': 'relay-stdio-metadata', 'ownedWriter': False}

    def native_host_info(self):
        return self._writer.native_host_info()

    def request(self, *args, **kwargs):
        with self._usage_lock:
            if self._closed:
                raise CodexError('原生查询连接已更换，请重试', code='history_changed', http_status=409)
            self._inflight += 1
        try:
            return self._writer.request(*args, **kwargs)
        finally:
            with self._usage_lock:
                self._inflight -= 1

    def retire_if_idle(self):
        # Background reads may outlive their HTTP request.
        with self._usage_lock:
            if self._closed or self._inflight:
                return False
            self._closed = True
            return True

    def has_no_loaded_threads(self):
        result = self.request('thread/loaded/list', {'limit': 1}, timeout=2)
        return result.get('data') == [] and result.get('nextCursor') is None

    def respond(self, *args, **kwargs):
        return self._writer.respond(*args, **kwargs)

    def close(self):
        self._closed = True
        self._writer.close()


class SessionWriters:
    """Public RPC facade with thread-affine writers and non-writing metadata reads."""
    def __init__(self, metadata, on_event=None, factory=OwnedWriter):
        self.metadata, self.on_event, self.factory = metadata, on_event or (lambda _: None), factory
        self.codex_home, self.socket_path = metadata.codex_home, metadata.socket_path
        self.generation = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._thread_locks = {}
        self._writers, self._requests = {}, {}
        self._children = set()
        self._retired = weakref.WeakKeyDictionary()
        self._closed = False
        self._metadata_start_lock = threading.Lock()
        self._auth_read_lock = threading.Lock()
        self._reconnect_thread = None
        metadata.on_event = lambda event: self._event(metadata, event)

    def start(self):
        if self._closed:
            raise CodexError('会话连接池已关闭')
        if not self.metadata.status().get('connected'):
            with self._lock:
                live = any(writer.status().get('connected') for writer in self._writers.values())
                if live and (self._reconnect_thread is None or not self._reconnect_thread.is_alive()):
                    self._reconnect_thread = threading.Thread(target=self._reconnect_metadata, daemon=True,
                                                              name='rivo-metadata-reconnect')
                    self._reconnect_thread.start()
            if not live:
                self._ensure_metadata()
        return self.status()

    def _ensure_metadata(self):
        with self._metadata_start_lock:
            if self._closed:
                raise CodexError('会话连接池已关闭')
            if not self.metadata.status().get('connected'):
                self.metadata.start()

    def _reconnect_metadata(self):
        try:
            self._ensure_metadata()
        except Exception:
            # An existing session keeps its own transport. Never move/replay it.
            pass

    def update_threads(self):
        with self._lock:
            return set(self._writers)

    def stdio_issue(self, executable):
        current = executable_identity(executable)
        if current is None:
            return 'native_executable_unavailable'
        with self._lock:
            writers = [self.metadata._writer, *self._writers.values()]
            if any(w.image is not None and w.image != current for w in writers):
                return 'native_executable_changed'
            if any(w.identity_failed for w in writers):
                return 'native_host_unverified'
        return None

    def replace_idle_metadata(self, candidate, expected, executable, *, auth_reconnect=False):
        """Exchange only the query transports. The caller closes the spare pool."""
        with self._metadata_start_lock, self._lock, candidate._lock:
            old, new = self.metadata, candidate.metadata
            # Auth reconnects must use the same binary. Upgrade recovery
            # must still prove that the executable actually changed.
            same_image = old._writer.image == new._writer.image
            if (self._closed or candidate._closed or old.generation != expected
                    or old.codex_home != new.codex_home or candidate._requests
                    or any(source is old for source, *_ in self._requests.values())
                    or not new.status().get('connected') or new._writer.image is None
                    or candidate.stdio_issue(executable)
                    or old._writer.image is None or same_image != auth_reconnect):
                return False
            if not old.retire_if_idle():
                return False
            # A late EOF must never be attributed to the new transport. Session
            # writers and their pending interactions retain their generations.
            self._retired[old] = old.generation
            old.on_event = lambda _: None
            new.on_event = lambda event: self._event(new, event)
            self.metadata, candidate.metadata = new, old
            return True

    def _auth_read(self, method, params, timeout):
        # Serialize only account-dependent reads. Never hold a session lock or
        # the pool lock while the new process starts or contacts the provider.
        with read_lock(self._auth_read_lock):
            self._ensure_metadata()
            old = self.metadata
            expected = old.generation
            try:
                return old.request(method, params, timeout=timeout)
            except CodexError as error:
                if (error.code != 'native_auth_required' or self._closed
                        or time.monotonic() < old.auth_retry_after):
                    raise
                executable = old._descriptor['executable']
                # Executable upgrades have their own verification and rotation path.
                if (self.metadata is not old or old.generation != expected
                        or old._writer.image != executable_identity(executable)):
                    raise

            # A fresh app-server reads the native credential store itself.
            # Only publish it after the original read has actually succeeded.
            candidate = SessionWriters(StdioMetadata(executable, self.codex_home))
            try:
                candidate.start()
                verify_runtime(candidate.native_host_info())
                result = candidate.metadata.request(method, params, timeout=timeout)
                if (not self._closed and self.metadata is old and old.generation == expected
                        and old.has_no_loaded_threads()
                        and self.replace_idle_metadata(candidate, expected, executable, auth_reconnect=True)):
                    event('stdio_auth_recovery', outcome='reconnected')
                else:
                    # An unrelated read or interaction can still own the old
                    # transport. Keep it alive and retry adoption on a later read.
                    event('stdio_auth_recovery', outcome='deferred')
                    if (method == 'account/read' or self._closed or self.metadata is not old
                            or old.generation != expected):
                        raise CodexError('查询连接已变化，请重新核对账户', code='history_changed', http_status=409)
                return result
            except Exception:
                old.auth_retry_after = time.monotonic() + AUTH_RETRY_SECONDS
                raise
            finally:
                # After a swap the spare pool owns only the retired metadata.
                candidate.close()

    def loaded_child_blocker(self):
        # A session process can also own subagents without a separate entry
        # in _writers. Check them on their actual transport before retirement.
        from .projects import pages
        with self._lock:
            if self._requests:
                return 'native_waiting_user'
            assigned = dict(self._writers)
            if self._children != set(assigned.values()):
                return 'native_state_unknown'
        for writer in set(assigned.values()):
            for tid in pages(writer, 'thread/loaded/list'):
                if not isinstance(tid, str) or not tid:
                    return 'native_state_unknown'
                if assigned.get(tid) is writer:
                    continue  # checked by CodexService.update_blocker
                thread = writer.request('thread/read', {'threadId': tid, 'includeTurns': False})['thread']
                if thread.get('id') != tid or thread.get('status', {}).get('type') != 'idle':
                    return 'native_state_unknown'
                goal = writer.request('thread/goal/get', {'threadId': tid})['goal']
                if goal and goal.get('status') == 'active':
                    return 'native_running'
        return None

    def status(self):
        result = self.metadata.status()
        with self._lock:
            live = any(writer.status().get('connected') for writer in self._writers.values())
        if sys.platform == 'darwin':
            # command/exec cannot write protected Git metadata on macOS.
            # Only fixed workspace mutations use the isolated host helper.
            result = {**result, 'workspaceWrites': 'native-process'}
        return {**result, 'connected': bool(result.get('connected') or live),
                'metadataConnected': bool(result.get('connected')), 'generation': self.generation, 'sessionIsolation': True}

    def native_host_info(self):
        return {**self.metadata.native_host_info(), 'generation': self.generation}

    def history_host_connection(self, thread_id):
        with self._lock:
            return self._writers.get(thread_id, self.metadata)

    @contextmanager
    def upgraded_metadata(self, thread_id):
        """Pin a verified, newer query process for read-only receipt checks."""
        with self._lock:
            writer, query = self._writers.get(thread_id), self.metadata
        if writer is None or not isinstance(query, StdioMetadata):
            yield None
            return
        executable = query._descriptor['executable']
        image = executable_identity(executable)
        if not image or query._writer.image != image or writer.image in (None, image):
            yield None
            return
        host = query.native_host_info()
        if verify_runtime(host) != self.codex_home:
            yield None
            return
        yield query
        if (self.metadata is not query or self.history_host_connection(thread_id) is not writer
                or query.native_host_info() != host or executable_identity(executable) != image):
            raise CodexError('核对任务期间原生连接已变化', code='history_changed', http_status=409)

    def _request_history(self, params, *, timeout=None):
        self._ensure_metadata()
        generation = self.metadata.generation
        result = self.metadata.request('thread/turns/list', params, timeout=timeout)
        if generation != self.metadata.generation:
            raise CodexError('原生运行时已更换，请重新读取历史', code='history_changed', http_status=409)
        return result

    def owns(self, thread_id):
        with self._lock:
            return thread_id in self._writers

    def writer_owner(self, thread_id):
        with self._thread_lock(thread_id):
            if self.owns(thread_id):
                return 'relay'
            from .host_probe import local_native_host_info
            try:
                descriptor = (self.metadata.native_host_info() if isinstance(self.metadata, StdioMetadata)
                              else local_native_host_info(self.metadata))
                return 'external' if WriterProcesses(descriptor['codexHome']).busy(thread_id) else 'none'
            except (CodexError, OSError, subprocess.SubprocessError):
                # Forwarded/temporarily unverifiable hosts remain readable.
                # Unknown ownership cannot authorize local writer creation.
                return 'unknown'

    @contextmanager
    def _thread_lock(self, thread_id):
        with self._lock:
            entry = self._thread_locks.setdefault(thread_id, [threading.RLock(), 0])
            entry[1] += 1
        try:
            with read_lock(entry[0]):
                yield
        finally:
            with self._lock:
                entry[1] -= 1
                if not entry[1]:
                    self._thread_locks.pop(thread_id, None)

    def _new_writer(self):
        if self._closed:
            raise CodexError('会话连接池已关闭')
        self._ensure_metadata()
        # The local socket proof is mandatory even if a remote probe succeeded.
        from .host_probe import local_native_host_info
        descriptor = (self.metadata.native_host_info() if isinstance(self.metadata, StdioMetadata)
                              else local_native_host_info(self.metadata))
        if Path(descriptor['codexHome']).resolve() != self.codex_home.resolve():
            raise CodexError('所选运行时的 CODEX_HOME 不一致', code='native_host_unverified')
        writer = self.factory(descriptor, lambda event: None)
        writer.on_event = lambda event: self._event(writer, event)
        writer._history_request = self._request_history
        with self._lock:
            closed = self._closed
            if not closed:
                self._children.add(writer)
        if closed:
            writer.close()
            raise CodexError('会话连接池已关闭')
        try:
            writer.start()
            if self._closed:
                raise CodexError('会话连接池已关闭')
            return writer
        except Exception:
            self._close_writer(writer)
            raise

    def sample_prediction(self, params):
        tid = params['threadId']
        with self._thread_lock(tid):
            if not self.can_answer_questions(tid): return {}
            backend = self._writers.get(tid, self.metadata)
        return backend.request('thread/sample', params, timeout=30)

    def can_answer_questions(self, thread_id):
        if self._closed:
            return False
        with self._thread_lock(thread_id):
            if self.owns(thread_id):
                return self._writers[thread_id].status().get('connected', False)
            self._ensure_metadata()
            # Loaded IDs prove that the selected daemon already owns this thread.
            # Never resume, spawn, or steal an external writer to answer a question.
            return thread_id in self.metadata.request('thread/loaded/list', {}).get('data', [])

    def answer_questions(self, params, *, start_turn=False):
        tid = params['threadId']
        with self._thread_lock(tid):
            if not self.can_answer_questions(tid):
                raise CodexError('问题所属桌面连接不可达，请在桌面回答；不会接管会话',
                                 code='question_writer_unavailable', http_status=409)
            backend = self._writers.get(tid, self.metadata)
            generation = backend.generation
            result = backend.request('turn/start' if start_turn else 'turn/steer', params)
            if backend.generation != generation:
                raise CodexError('回答连接已变化，请核对结果', request_sent=True)
            return result

    def request(self, method, params=None, *, timeout=None):
        if self._closed:
            raise CodexError('会话连接池已关闭')
        params = params or {}
        if method == 'thread/turns/list':
            return self._request_history(params, timeout=timeout)
        tid = params.get('threadId') or params.get('conversationId')
        if (not tid and isinstance(self.metadata, StdioMetadata) and method in AUTH_READS
                and not params.get('refreshToken')):
            return self._auth_read(method, params, timeout)
        with self._thread_lock(tid) if tid else nullcontext():
            with self._lock:
                if self._closed:
                    raise CodexError('会话连接池已关闭')
                writer = self._writers.get(tid)
            creating = method in {'thread/start', 'thread/fork', 'thread/resume'} and (writer is None or method != 'thread/resume')
            if creating:
                writer = self._new_writer()
            backend = writer
            metadata_reads = {'server/diagnostics', 'thread/list', 'thread/read',
                'thread/goal/get', 'thread/loaded/list', 'project/list', 'project/read', *AUTH_READS,
                'config/read', 'fs/readDirectory', 'fs/readFile', 'fs/getMetadata'}
            # A concurrent auth reconnect may replace self.metadata. The
            # routing decision must remain tied to the originally selected role.
            auxiliary = writer is None and method not in metadata_reads
            if method == 'thread/read' and params.get('includeTurns') is not False:
                auxiliary = writer is None
            # A query connection may inspect persisted metadata, never acquire a
            # writer implicitly. Unknown thread mutations fail rather than leak.
            if writer is None and (method.startswith('turn/') or method in {
                    'review/start', 'thread/settings/update', 'thread/goal/set', 'thread/goal/clear', 'thread/unsubscribe'}):
                raise CodexError('会话没有独立 writer，请先恢复操作', code='writer_unavailable', http_status=409)
            if auxiliary:
                backend = self._new_writer()
            elif writer is None:
                self._ensure_metadata()
                backend = self.metadata
            try:
                if method == 'thread/fork' and params.get('lastTurnId'):
                    # Unknown fields can be silently ignored by older native versions.
                    # Inspect the actual writer binary before any fork mutation.
                    executable = backend.native_host_info().get('executable')
                    try:
                        with tempfile.TemporaryDirectory(prefix='rivo-fork-schema-') as directory:
                            subprocess.run([executable, 'app-server', 'generate-json-schema', '--out', directory],
                                check=True, capture_output=True, timeout=30)
                            schema = json.loads((Path(directory) / 'v2' / 'ThreadForkParams.json').read_text())
                            if not {'lastTurnId', 'cwd', 'excludeTurns'} <= schema.get('properties', {}).keys():
                                raise ValueError('unsupported fork schema')
                    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
                        raise CodexError('此节点不支持按轮次分叉，请升级 Codex', code='fork_unsupported', http_status=409) from error
                result = backend.request(method, params, timeout=timeout)
            except Exception:
                if creating:
                    # Failed/uncertain acquisition must not leave an untracked writer.
                    self._close_writer(writer)
                raise
            finally:
                if auxiliary:
                    self._close_writer(backend)
            if creating:
                selected = result.get('thread', {}).get('id') or (tid if method == 'thread/resume' else None)
                with self._lock:
                    invalid = (self._closed or not writer.status().get('connected')
                               or self._retired.get(writer) == writer.generation
                               or not selected or selected in self._writers
                               or (method == 'thread/resume' and selected != tid)
                               or (method == 'thread/fork' and selected == tid))
                    if not invalid:
                        self._writers[selected] = writer
                        self._children.add(writer)
                if invalid:
                    self._close_writer(writer)
                    raise CodexError('会话 writer 身份或连接已变化，请核对结果', code='handoff_changed',
                                     http_status=409, request_sent=True)
            return result

    @contextmanager
    def prepare_takeover(self, thread_id):
        # Validate the local host and start the isolated transport while the
        # previewed daemon is still alive. Do not acquire the thread yet.
        with self._thread_lock(thread_id):
            writer = self._new_writer()
            adopted = False
            def acquire(params):
                nonlocal adopted
                result = writer.request('thread/resume', params)
                with self._lock:
                    if (self._closed or not writer.status().get('connected')
                            or self._retired.get(writer) == writer.generation
                            or thread_id in self._writers
                            or result.get('thread', {}).get('id') != thread_id):
                        raise CodexError('接管 writer 已变化，请重新核验', code='handoff_changed', http_status=409)
                    self._writers[thread_id] = writer
                    adopted = True
                return result
            try:
                yield acquire
            finally:
                if not adopted:
                    self._close_writer(writer)

    @contextmanager
    def auxiliary_connection(self):
        """One operation, one isolated helper; never borrow a session writer."""
        writer = self._new_writer()
        try:
            yield writer
        finally:
            self._close_writer(writer)

    def release(self, thread_id, expected):
        with self._thread_lock(thread_id):
            with self._lock:
                writer = self._writers.get(thread_id)
            if writer is not expected:
                raise CodexError('会话 writer 已变化，请重新预览', code='handoff_changed', http_status=409)
            self._close_writer(writer)
            if WriterProcesses(writer.codex_home).busy(thread_id):
                raise CodexError('会话写锁仍被占用，释放尚未确认', code='writer_still_held', http_status=409)
            with self._lock:
                self._writers.pop(thread_id, None)

    def respond(self, request_id, result, *, expected_generation=None):
        with self._lock:
            if expected_generation is not None and expected_generation != self.generation:
                raise CodexError('原生交互连接已变化', code='interaction_expired', http_status=409)
            entry = self._requests.get(request_id)
            tid = next((tid for tid, writer in self._writers.items()
                        if entry and writer is entry[0]), None)
        if entry is None:
            raise CodexError('原生交互已失效', code='interaction_expired', http_status=409)
        with self._thread_lock(tid or entry[1]):
            with self._lock:
                selected = self._requests.pop(request_id, None)
                if (selected != entry or self._closed or entry[0].generation != entry[1]
                        or self._retired.get(entry[0]) == entry[1]
                        or not entry[0].status().get('connected')):
                    raise CodexError('原生交互已失效', code='interaction_expired', http_status=409)
            try:
                return entry[0].respond(entry[2], result, expected_generation=entry[1])
            except CodexError as error:
                with self._lock:
                    if (error.definite and not self._closed and entry[0].generation == entry[1]
                            and self._retired.get(entry[0]) != entry[1]
                            and entry[0].status().get('connected')):
                        self._requests[request_id] = entry
                raise

    def notify(self, method, params=None):
        # Initialization is handled by each transport itself. No unclassified
        # fire-and-forget operation may bypass thread-affine request routing.
        raise CodexError('会话通知必须绑定独立 writer', code='writer_unavailable', http_status=409)

    def _event(self, writer, event):
        if event.get('connectionId', writer.generation) != writer.generation:
            return
        forwarded = {**event, 'connectionId': self.generation}
        with self._lock:
            if self._closed and event.get('method') != 'relay/nativeDisconnected':
                return
            if self._retired.get(writer) == writer.generation:
                return
            tids = [tid for tid, value in self._writers.items() if value is writer]
            tid = event.get('params', {}).get('threadId')
            selected = self._writers.get(tid)
            if selected is not None and selected is not writer:
                return
            if writer is not self.metadata and getattr(writer, '_closed', False):
                if event.get('method') != 'relay/nativeDisconnected':
                    return
            if 'id' in event:
                key = f'{writer.generation}:{type(event["id"]).__name__}:{event["id"]}'
                self._requests[key] = (writer, writer.generation, event['id'])
                forwarded['id'] = key
            if event.get('method') in {'serverRequest/resolved', 'serverRequest/completed'}:
                native_id = event.get('params', {}).get('requestId')
                key = f'{writer.generation}:{type(native_id).__name__}:{native_id}'
                self._requests.pop(key, None)
                forwarded['params'] = {**event.get('params', {}), 'requestId': key}
            if event.get('method') == 'relay/nativeDisconnected':
                self._retired[writer] = writer.generation
                self._children.discard(writer)
                expired = [key for key, value in self._requests.items() if value[0] is writer]
                for key in expired:
                    self._requests.pop(key, None)
                for tid in tids:
                    self._writers.pop(tid, None)
                forwarded.update(method='relay/writerDisconnected', params={'threadIds': tids, 'requestIds': expired, 'ownedWriter': writer is not self.metadata})
        self.on_event(forwarded)

    def _close_writer(self, writer):
        try:
            writer.close()
        except PermissionError:
            # EOF may race a denied process-group cleanup. Retire only a
            # proven dead child, never discard a live writer or imply unlock.
            process = getattr(writer, 'process', None)
            if process is not None and process.poll() is not None:
                self._retire_writer(writer)
            raise
        self._retire_writer(writer)

    def _retire_writer(self, writer):
        # Explicit retirement also covers failed acquisition, auxiliary RPCs,
        # and close() stopping the dispatcher before its EOF is delivered.
        self._event(writer, {'method': 'relay/nativeDisconnected', 'params': {},
                             'connectionId': writer.generation})

    def close(self):
        with self._lock:
            self._closed = True
            writers = set(self._writers.values()) | self._children
        errors = []
        for writer in writers:
            try:
                self._close_writer(writer)
            except Exception as error:
                errors.append(error)
        try:
            with self._metadata_start_lock:
                self.metadata.close()
        except Exception as error:
            errors.append(error)
        if errors:
            raise errors[0]
