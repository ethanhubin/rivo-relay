"""Replacement of the configured Codex binary while its stdio pipes are live."""
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from relay_test_support.http import RelayHTTPFixture
from relay_test_support.native import Backend
from rivo_relay.app import RelayApp
from rivo_relay.codex import CodexService
from rivo_relay.codex.owned_writer import StdioMetadata, executable_identity
from rivo_relay.codex.stdio_recovery import StdioRecovery
from rivo_relay.config import Config


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.exe = root / 'codex.exe'
        self.exe.write_bytes(b'first')
        self.children = []

        def child(metadata):
            writer = Backend()
            writer.on_event = lambda e: metadata.on_event(e)
            writer.process = None
            writer.image = executable_identity(self.exe)
            writer.identity_failed = False
            writer.native_host_info = Mock(return_value={'generation': writer.generation})
            self.children.append(writer)
            return writer

        factory = patch.object(StdioMetadata, '_create', child)
        factory.start()
        self.addCleanup(factory.stop)
        verification = patch('rivo_relay.codex.stdio_recovery.verify_runtime')
        verification.start()
        self.addCleanup(verification.stop)
        config = Config(workspace=root, codex_home=root, codex_executable=self.exe, codex_runtime='stdio')
        self.service = CodexService(runtime_mode='stdio', codex_home=root, codex_executable=self.exe)
        self.app = RelayApp(config, self.service)
        self.addCleanup(self.app.close)
        self.service.start()
        self.recovery = StdioRecovery(self.app)
        self.runtime = self.service.connection
        self.old = self.runtime.native
        self.gate = self.app.update_gate

    def replace(self, content=b'other'):
        new = self.exe.with_suffix('.new')
        new.write_bytes(content)
        new.replace(self.exe)

    def bind(self):
        writer = Backend()
        writer.image = self.children[0].image
        writer.identity_failed = False
        writer.request = Mock(side_effect=lambda method, params, **kwargs: {
            'thread/loaded/list': {'data': ['t']},
            'thread/read': {'thread': {'id': 't', 'status': {'type': 'idle'}}},
            'thread/goal/get': {'goal': None},
        }[method])
        self.old._writers['t'] = writer
        self.old._children.add(writer)
        self.runtime._pins['t'] = 'app_server'
        self.runtime._subscriptions.add('t')
        self.service._joined.add('t')
        return writer

    def test_same_size_replacement_retires_idle_pool_without_replaying_work(self):
        writer = self.bind()
        generation = self.runtime.generation
        self.assertIsNone(self.recovery.check())
        self.replace()
        self.assertEqual('native_executable_changed', self.recovery.issue())
        self.assertEqual('recovered', self.recovery.check())
        self.assertTrue(self.children[0].closed and writer.closed)
        self.assertFalse(self.children[1].closed)
        self.assertNotEqual(generation, self.runtime.generation)
        self.assertFalse(self.runtime.update_threads())
        self.assertFalse(self.service._joined)
        self.assertFalse(self.children[1].calls)
        self.assertIsNone(self.recovery.check())
        self.assertEqual(2, len(self.children))
        self.assertTrue(self.gate.enter())
        self.gate.leave()

    def test_missing_file_or_identity_failure_alone_never_rotates(self):
        self.children[0].identity_failed = True
        self.assertEqual('native_host_unverified', self.recovery.check())
        self.exe.unlink()
        self.assertEqual('native_executable_unavailable', self.recovery.check())
        self.assertIs(self.runtime.native, self.old)
        self.assertFalse(self.old._closed)

    def test_metadata_reconnection_does_not_hide_old_session_and_late_events_are_ignored(self):
        writer = self.bind()
        self.replace()
        self.children[0].image = executable_identity(self.exe)
        old_callback = self.old.on_event
        self.assertEqual('native_executable_changed', self.recovery.issue())
        self.assertEqual('recovered', self.recovery.check())
        old_callback({'connectionId': self.old.generation, 'method': 'turn/started',
                      'params': {'threadId': 't', 'turn': {'id': 'stale'}}})
        self.assertFalse(self.service._active)
        self.assertTrue(writer.closed)

    def test_new_work_during_idle_check_cancels_switch(self):
        self.replace()
        def started(**kwargs):
            self.service._event({'method': 'turn/started',
                                 'params': {'threadId': 't', 'turn': {'id': 'new'}}})
        with patch.object(self.service, 'update_blocker', side_effect=started):
            self.assertEqual('waiting_idle', self.recovery.check())
        self.assertIs(self.runtime.native, self.old)
        self.assertTrue(self.children[-1].closed)
        self.assertTrue(self.gate.enter())
        self.gate.leave()

    def test_unloaded_history_requires_idle_evidence_from_new_host(self):
        writer = self.bind()
        self.replace()
        writer.request.side_effect = lambda method, params, **kw: (
            {'data': ['t']} if method == 'thread/loaded/list'
            else {'thread': {'id': 't', 'status': {'type': 'notLoaded'}}})
        with patch('rivo_relay.codex.stdio_recovery.NativeJournal') as journal:
            journal.return_value.execution_states.side_effect = [{}, {'t': 'running'}, {'t': 'idle'}]
            self.assertEqual('waiting_idle', self.recovery.check())
            self.assertEqual('waiting_idle', self.recovery.check())
            self.assertEqual('recovered', self.recovery.check())
        self.assertTrue(writer.closed)

    def test_live_empty_pending_and_active_goal_preserve_writers(self):
        writer = self.bind()
        self.replace()
        # A healthy query process must not be restarted on every busy check.
        self.children[0].image = executable_identity(self.exe)
        self.service._active['t'] = 'turn'
        self.assertEqual('waiting_idle', self.recovery.check())
        self.service._active.clear()
        self.service._created['t'] = {}
        self.assertEqual('waiting_idle', self.recovery.check())
        self.service._created.clear()
        self.assertEqual(1, len(self.children))
        self.old._requests['q'] = (writer, writer.generation, 1)
        self.assertEqual('waiting_idle', self.recovery.check())
        self.old._requests.clear()
        with patch.object(self.service, 'read_goal', return_value={'goal': {'status': 'active'}}):
            self.assertEqual('waiting_idle', self.recovery.check())
        self.assertTrue(all(child.closed for child in self.children[1:]))
        self.assertFalse(writer.closed)
        self.assertEqual('recovered', self.recovery.check())

    def test_busy_writer_keeps_turn_and_approval_while_new_work_uses_verified_metadata(self):
        writer = self.bind()
        self.service._active['t'] = 'running'
        self.old._requests['q'] = (writer, writer.generation, 1)
        old = self.old.metadata
        old_callback = old.on_event
        old.request = Mock(return_value={'data': []})
        generation = self.runtime.generation
        self.replace()
        self.assertEqual('metadata_recovered', self.recovery.check())
        self.assertTrue(self.children[0].closed)
        self.assertFalse(self.children[1].closed or writer.closed)
        self.assertEqual(generation, self.runtime.generation)
        self.assertIs(writer, self.old.history_host_connection('t'))
        self.assertIs(writer, self.old._requests['q'][0])
        old_callback({'method': 'turn/started', 'params': {'threadId': 'late', 'turn': {'id': 'x'}}})
        self.assertEqual({'t': 'running'}, self.service._active)
        self.assertEqual('native_executable_changed', self.recovery.issue())
        self.assertEqual('waiting_idle', self.recovery.check())
        self.assertEqual(2, len(self.children))
        self.children[1].native_host_info.return_value = {'codexHome': str(self.runtime.codex_home)}
        self.old.factory = Backend
        with self.old.auxiliary_connection() as helper:
            self.assertFalse(helper.closed)
        self.assertTrue(helper.closed)
        created = self.runtime.request('thread/start', {})['thread']['id']
        self.assertTrue(self.old.owns(created))
        self.assertFalse(writer.request.called)
        self.assertEqual({'t': 'running'}, self.service._active)

    def test_uncertain_session_only_delays_full_rotation(self):
        writer = self.bind()
        self.replace()
        self.old.metadata.request = Mock(return_value={'data': []})
        with patch.object(self.service, 'update_blocker', return_value='native_state_unknown'):
            self.assertEqual('metadata_recovered', self.recovery.check())
        self.assertEqual('native_state_unknown', self.recovery.blocker)
        self.assertFalse(writer.closed)
        self.assertEqual('recovered', self.recovery.check())
        self.assertTrue(writer.closed)
        self.assertIsNone(self.recovery.issue())

    def test_query_transport_requires_empty_page_and_no_pending_interaction(self):
        writer = self.bind()
        self.replace()
        self.service._created['t'] = {}
        metadata = self.old.metadata
        metadata.request = Mock(side_effect=[{}, {'data': ['sub']}, {'data': [], 'nextCursor': 'more'},
                                             {'data': []}, {'data': []}])
        for _ in range(3):
            self.assertEqual('waiting_idle', self.recovery.check())
        self.old._requests['q'] = (metadata, metadata.generation, 1)
        self.assertEqual('waiting_idle', self.recovery.check())
        self.assertFalse(self.children[0].closed)
        self.old._requests.clear()
        self.assertEqual('metadata_recovered', self.recovery.check())
        self.assertIn('t', self.service._created)
        self.assertFalse(writer.closed)

    def test_metadata_replacement_rechecks_executable_at_publication(self):
        self.bind()
        self.replace()
        self.service._active['t'] = 'busy'
        def changed(*args, **kwargs):
            self.replace(b'third')
            return {'data': []}
        self.old.metadata.request = changed
        self.assertEqual('waiting_idle', self.recovery.check())
        self.assertFalse(self.children[0].closed)
        self.assertTrue(self.children[1].closed)

    def test_background_metadata_read_finishes_before_replacement(self):
        self.bind()
        self.replace()
        self.service._active['t'] = 'busy'
        started, finish = threading.Event(), threading.Event()
        def request(method, params, **kwargs):
            if method == 'thread/list':
                started.set()
                finish.wait(5)
            return {'data': []}
        self.children[0].request = request
        reader = threading.Thread(target=self.old.metadata.request, args=('thread/list', {}))
        reader.start()
        try:
            self.assertTrue(started.wait(2))
            self.assertEqual('waiting_idle', self.recovery.check())
            self.assertFalse(self.children[0].closed)
        finally:
            finish.set()
            reader.join()
        self.assertEqual('metadata_recovered', self.recovery.check())

    def test_running_subagent_and_unknown_state_block_rotation(self):
        writer = self.bind()
        self.replace()
        writer.request.side_effect = [
            {'data': ['t', 'sub']}, {'thread': {'id': 'sub', 'status': {'type': 'active'}}},
            TimeoutError(),
        ]
        for _ in range(2):
            self.assertEqual('waiting_idle', self.recovery.check())
            self.assertFalse(writer.closed)
            self.assertIs(self.runtime.native, self.old)

    def test_failed_candidate_or_concurrent_change_keeps_old_pool(self):
        self.replace()
        with patch.object(StdioMetadata, 'native_host_info', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.recovery.check()
        with patch.object(self.service, 'update_blocker', side_effect=lambda **kw: self.replace(b'third')):
            self.assertEqual('waiting_idle', self.recovery.check())
        self.assertTrue(all(child.closed for child in self.children[1:]))
        self.assertFalse(self.children[0].closed)
        self.assertIs(self.runtime.native, self.old)

    def test_admission_excludes_requests_updates_and_overlapping_maintenance(self):
        self.replace()
        self.assertTrue(self.gate.enter())
        self.assertEqual('active_requests', self.recovery.check())
        self.gate.leave()
        self.assertTrue(self.gate.acquire(self.app))
        lease = self.gate.lease
        self.assertEqual('waiting_idle', self.recovery.check())
        self.assertEqual(lease, self.gate.lease)
        self.gate.until = 0
        def during_rotation():
            self.assertFalse(self.gate.enter())
            self.assertFalse(self.gate.acquire(self.app))
            self.assertFalse(self.gate.run_when_idle(self.app, lambda: None, self.fail))
            raise RuntimeError()
        with self.assertRaises(RuntimeError):
            self.gate.run_when_idle(self.app, lambda: None, during_rotation)
        self.assertTrue(self.gate.enter())
        self.gate.leave()


class HealthTests(RelayHTTPFixture, unittest.TestCase):
    def test_connected_pipe_is_not_ready_while_image_is_stale(self):
        self.app.stdio_recovery = Mock()
        self.app.stdio_recovery.issue.return_value = 'native_executable_changed'
        for path in ('/health', '/internal/monitor'):
            status, body, _ = self.request('GET', path)
            self.assertEqual(200, status)
            self.assertFalse(body['nativeConnected'])
            self.assertEqual('native_executable_changed', body['nativeIssue'])
        from rivo_relay.gateway.monitor import clean_report
        self.assertEqual('native_executable_changed', clean_report(body)['nativeIssue'])
        self.assertNotIn('nativeIssue', clean_report({**body, 'nativeIssue': '/private/path'}))
        self.app.stdio_recovery.issue.return_value = None
        _, body, _ = self.request('GET', '/health')
        self.assertTrue(body['nativeConnected'])
        self.assertNotIn('nativeIssue', body)
