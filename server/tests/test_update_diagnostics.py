"""Passive Codex checks with temporary Relay state and synthetic RPC responses."""
import json
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from relay_test_support.http import RelayHTTPFixture
from rivo_relay.codex.connection import CodexError
from rivo_relay.codex.sessions import CodexService
from rivo_relay.gateway.monitor import clean_report
from rivo_relay.update_diagnostics import MAX_SESSIONS, monitor_auth


class IdleEvidenceTests(RelayHTTPFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.gate = self.app.update_gate
        service = self.service = CodexService.__new__(CodexService)
        service._lock = threading.RLock()
        service._control_epoch = 0
        service._session_epochs = {}
        service._active = {}
        service._created = {}
        service._unmaterialized = set()
        service._joined = {'failed-thread'}
        service._live = {('failed-thread', 'last'): {'status': 'failed'}}
        service.interactions = SimpleNamespace(list=Mock(return_value=[]))
        service.connection = SimpleNamespace(generation='original', status=lambda: {'connected': True},
                                             request=Mock(side_effect=self.read))
        self.app.codex.update_blocker = service.update_blocker
        self.states = {'failed-thread': 'systemError'}
        self.turn = {'id': 'last', 'status': 'failed'}
        self.goal = {'goal': None}
        self.after_history = lambda: None

    def read(self, method, params, **kwargs):
        tid = params['threadId']
        if method == 'thread/read':
            self.assertIs(params['includeTurns'], False)
            return {'thread': {'id': tid, 'status': {'type': self.states[tid]}}}
        if method == 'thread/turns/list':
            self.assertEqual({'threadId': tid, 'limit': 1, 'sortDirection': 'desc', 'itemsView': 'notLoaded'}, params)
            self.after_history()
            return {'data': [self.turn] if self.turn is not None else []}
        if method == 'thread/goal/get':
            return self.goal
        raise AssertionError(method)

    def blocked(self, detail, category='native_state_unknown'):
        self.assertFalse(self.gate.acquire(self.app))
        self.assertEqual(category, self.gate.reason)
        self.assertIn({'threadId': 'failed-thread', 'reason': detail}, self.gate.last_block['sessions'])
        self.assertTrue(self.gate.enter())
        self.gate.leave()

    def test_terminal_error_allows_passive_recheck_and_restart(self):
        self.turn = None
        self.blocked('turn_unverified')
        self.turn = {'id': 'last', 'status': 'failed'}
        self.assertTrue(self.gate.reserve_restart(self.app, lambda: None))
        self.assertIsNone(self.gate.last_block)
        self.assertFalse(self.gate.enter())
        calls = [call.args[0] for call in self.service.connection.request.call_args_list]
        self.assertEqual(['thread/read', 'thread/turns/list', 'thread/read', 'thread/turns/list',
                          'thread/goal/get', 'thread/read'], calls)

    def test_uncertain_or_active_turn_never_authorizes_stop(self):
        for self.turn in (None, {}, {'id': '', 'status': 'failed'}, {'id': 'last', 'status': 'newState'},
                          {'id': 'last', 'status': 'completed', 'threadId': 'other'}):
            self.blocked('turn_unverified')
        self.turn = {'id': 'last', 'status': 'inProgress'}
        self.blocked('running_turn', 'native_running')
        for self.turn in ({'id': 'old', 'status': 'failed'}, {'id': 'last', 'status': 'completed'}):
            self.blocked('live_turn_conflict')
        self.service._active['failed-thread'] = 'new'
        self.blocked('running_turn', 'native_running')

    def test_approval_goal_or_unknown_status_is_not_idle(self):
        self.service.interactions.list.return_value = [{'id': 'ask'}]
        self.blocked('waiting_user', 'native_waiting_user')
        self.service.interactions.list.return_value = []
        self.goal = {'goal': {'status': 'active'}}
        self.blocked('active_goal', 'native_running')
        for self.goal in ({}, {'goal': {}}, {'goal': {'status': 'paused'}}):
            self.blocked('goal_unverified')
        self.states['failed-thread'] = 'unrecognized'
        self.blocked('status_unknown')

    def test_unjoined_approval_also_blocks_without_touching_its_writer(self):
        from rivo_relay.codex.interactions import Interactions
        prompts = self.service.interactions = Interactions(self.service.connection)
        prompts.receive({'method': 'item/commandExecution/requestApproval', 'id': 'x',
                         'params': {'threadId': 'another', 'turnId': 'outside'}})
        self.assertFalse(self.gate.acquire(self.app))
        self.assertEqual('native_waiting_user', self.gate.reason)
        self.assertEqual([{'threadId': 'another', 'reason': 'waiting_user'}], self.gate.last_block['sessions'])
        self.assertTrue(prompts.list('another'))

    def test_transition_during_probe_never_authorizes_stop(self):
        self.after_history = lambda: self.states.update({'failed-thread': 'active'})
        self.blocked('state_changed')
        self.states['failed-thread'] = 'systemError'
        self.after_history = lambda: setattr(self.service, '_control_epoch', 1)
        self.assertFalse(self.gate.acquire(self.app))
        self.after_history = lambda: setattr(self.service.connection, 'generation', 'changed')
        self.assertFalse(self.gate.acquire(self.app))

    def test_permit_cannot_stop_new_work_or_be_reused(self):
        self.assertTrue(self.gate.acquire(self.app))
        lease = self.gate.lease
        self.states['failed-thread'] = 'active'
        self.assertFalse(self.gate.consume(lease))
        self.assertEqual('native_running', self.gate.reason)
        self.states['failed-thread'] = 'systemError'
        self.assertFalse(self.gate.consume(lease))
        self.assertTrue(self.gate.acquire(self.app))
        self.assertTrue(self.gate.consume(self.gate.lease))
        self.assertFalse(self.gate.enter())

    def test_http_stop_rechecks_pending_approval_before_shutdown(self):
        with patch.dict(os.environ, RIVO_UPDATE_TOKEN='agent'), patch.object(self.server, 'shutdown') as shutdown:
            status, permit, _ = self.request('POST', '/internal/update-lease', {}, token='agent')
            self.assertEqual(200, status)
            self.service.interactions.list.return_value = [{'id': 'late'}]
            status, body, _ = self.request('POST', '/internal/update-stop',
                                            {'lease': permit['lease']}, token='agent')
            self.assertEqual(409, status)
            self.assertEqual('native_waiting_user', body['reason'])
            self.assertEqual(200, self.request('GET', '/v1/node', token=self.token)[0])
            shutdown.assert_not_called()

    def test_pending_submission_or_queue_identifies_only_session_target(self):
        with self.app.db.transaction() as db:
            db.execute("""INSERT INTO queued_tasks(id,connection_id,thread_id,payload_json,status,position,created_at)
                       SELECT 'q',id,'failed-thread','{}','dispatching',1,1 FROM connections""")
        self.blocked('queue_dispatching', 'queue_pending_or_unknown')
        with self.app.db.transaction() as db:
            db.execute("UPDATE queued_tasks SET status='done'")
            for op, target in [('thread.send', 'failed-thread'), ('thread.create', 'private-project'),
                               ('usage.reset', 'private-account')]:
                db.execute("""INSERT INTO submissions(id,connection_id,operation,target_json,payload_hash,status,created_at,updated_at)
                    SELECT ?,id,?,?,'hash','pending',1,1 FROM connections""", (op, op, json.dumps(target)))
        self.blocked('submission_pending', 'submission_pending_or_unknown')
        self.assertNotIn('private', json.dumps(self.gate.last_block))
        self.service.connection.request.assert_not_called()

    def test_multiple_reasons_and_private_monitor_only(self):
        self.states['running'] = 'active'
        self.service._joined.add('running')
        def unavailable():
            raise CodexError('secret prompt /Users/private')
        self.after_history = unavailable
        self.blocked('history_unavailable', 'native_running')
        with patch.dict(os.environ, RIVO_MANAGED_NODE='1', RIVO_UPDATE_TOKEN='agent'):
            for token in (None, self.token):
                self.assertNotIn('lastBlock', self.request('GET', '/internal/monitor', token=token)[1])
            auth = {'Authorization': monitor_auth('agent')}
            result = self.request('GET', '/internal/monitor', extra_headers=auth)[1]
            self.assertEqual([{'threadId': 'failed-thread', 'reason': 'history_unavailable'},
                              {'threadId': 'running', 'reason': 'running_turn'}], result['lastBlock']['sessions'])
            self.assertNotIn('secret', json.dumps(result))
            self.assertEqual(403, self.request('POST', '/internal/update-lease', {}, extra_headers=auth)[0])
            self.assertNotIn('lastBlock', self.request('GET', '/health')[1])
            self.gate.last_block['checkedAt'] -= 181
            self.assertNotIn('lastBlock', self.request('GET', '/internal/monitor', extra_headers=auth)[1])

    def test_timeout_and_approval_arriving_after_history(self):
        self.service.interactions.list.side_effect = [[], [{'id': 'new'}]]
        self.blocked('waiting_user', 'native_waiting_user')
        self.service.interactions.list.side_effect = None
        self.service.connection.request.side_effect = TimeoutError()
        self.blocked('native_check_timeout', 'native_check_timeout')


class MonitorAllowlistTests(unittest.TestCase):
    def test_only_known_bounded_reasons_and_ids_cross_control_channel(self):
        check = {'reason': 'native_running', 'checkedAt': int(time.time()), 'text': 'secret',
                 'sessions': [{'threadId': '../secret', 'reason': 'waiting_user'},
                              {'threadId': 'tid', 'reason': 'secret'}] +
                             [{'threadId': str(i), 'reason': 'running_turn', 'message': 'secret'} for i in range(50)]}
        report = clean_report({'kind': 'relay', 'lastBlock': check})
        self.assertTrue(report['lastBlock']['truncated'])
        self.assertLessEqual(len(report['lastBlock']['sessions']), MAX_SESSIONS)
        self.assertNotIn('secret', json.dumps(report))
        self.assertNotIn('lastBlock', clean_report({'kind': 'service', 'lastBlock': check}))
        self.assertNotIn('lastBlock', clean_report({'kind': 'relay', 'lastBlock': {**check, 'reason': 'secret'}}))
