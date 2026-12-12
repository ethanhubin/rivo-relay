"""Focused regression tests for native identity, settings and delivery semantics."""
from relay_test_support.native import FakeNative
import copy
import io
import base64
import json
import tempfile
import threading
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch
from pathlib import Path

from rivo_relay.codex.connection import CodexError, NativeConnection
from rivo_relay.codex.interactions import Interactions
from rivo_relay.codex.sessions import CodexService
from rivo_relay.codex.history import NativeHistoryAdapter
from rivo_relay.codex.files import read_file, read_directory, upload_attachment_stream, stream_download


class NativeSemanticsTests(unittest.TestCase):
    def test_steer_does_not_acquire_an_unowned_writer(self):
        for owner in ('none', 'external', 'unknown'):
            with self.subTest(owner=owner):
                native = FakeNative()
                native.writer_owner = Mock(return_value=owner)
                service = CodexService(connection=native)
                with self.assertRaises(CodexError) as caught:
                    service.steer('thread', 'follow up', 'turn')
                self.assertEqual('writer_unavailable', caught.exception.code)
                self.assertFalse(any(method in ('thread/resume', 'turn/steer', 'thread/turns/list')
                                     for method, _ in native.calls))

    def test_continue_uses_empty_input_and_native_trigger(self):
        native = FakeNative()
        service = CodexService(connection=native)
        snapshot = {'thread': {'turns': [{'id': 'old', 'status': 'interrupted'}]},
                    'status': 'idle', 'activeTurnId': None}
        with patch.object(service, 'get_session', return_value=snapshot):
            service.send('thread', '', input_items=[], resume_turn_id='old', client_message_id='resume-1')
        params = next(p for m, p in native.calls if m == 'turn/start')
        self.assertEqual([], params['input'])
        self.assertEqual('resume_interrupted_task', params['turnTrigger'])
        self.assertEqual('resume-1', params['clientUserMessageId'])

    def test_continue_rejects_active_changed_and_completed_turns(self):
        for status, active, turn_id, turn_status in (
                ('running', 'old', 'old', 'interrupted'),
                ('idle', None, 'new', 'interrupted'),
                ('idle', None, 'old', 'completed'),
                ('unknown', None, 'old', 'interrupted')):
            with self.subTest(status=status, turn_id=turn_id, turn_status=turn_status):
                native = FakeNative()
                service = CodexService(connection=native)
                snapshot = {'thread': {'turns': [{'id': turn_id, 'status': turn_status}]},
                            'status': status, 'activeTurnId': active}
                with patch.object(service, 'get_session', return_value=snapshot), self.assertRaises(CodexError):
                    service.send('thread', '', input_items=[], resume_turn_id='old')
                self.assertFalse(any(m == 'turn/start' for m, _ in native.calls))

    def test_permission_presets_and_project_inheritance(self):
        self.assertEqual({}, CodexService._permission_options(None, None))
        for name, sandbox, policy, reviewer in (
            ('request', 'workspace-write', 'on-request', 'user'),
            ('auto', 'workspace-write', 'on-request', 'auto_review'),
            ('full', 'danger-full-access', 'never', 'user'),
        ):
            self.assertEqual({'sandbox': sandbox, 'approvalPolicy': policy, 'approvalsReviewer': reviewer},
                CodexService._permission_options('read-only', 'preset-' + name))

    def test_permission_preset_reaches_native_update_as_one_change(self):
        native = FakeNative()
        service = CodexService(connection=native)
        service.update_settings('thread', approval_policy='preset-auto')
        params = next(params for method, params in native.calls if method == 'thread/settings/update')
        self.assertEqual('on-request', params['approvalPolicy'])
        self.assertEqual('auto_review', params['approvalsReviewer'])
        self.assertEqual({'type': 'workspaceWrite', 'networkAccess': False}, params['sandboxPolicy'])

    def test_project_permissions_are_not_overridden_on_creation(self):
        native = FakeNative()
        service = CodexService(connection=native)
        with patch.object(service.projects, 'get', return_value={'roots': [{'path': '/project'}]}):
            service.create_session('project')
        params = next(params for method, params in native.calls if method == 'thread/start')
        self.assertEqual('/project', params['cwd'])
        self.assertFalse({'sandbox', 'approvalPolicy', 'approvalsReviewer', 'config'} & params.keys())

    def test_goal_snapshot_reads_native_state_and_clear_without_resume_loop(self):
        native = FakeNative()
        original = native.request
        goal = {"objective": "Finish refactoring", "status": "active", "tokensUsed": 123,
                "timeUsedSeconds": 60, "tokenBudget": 10000}
        def request(method, params, **kwargs):
            if method == "thread/goal/get":
                return {"goal": goal}
            return original(method, params, **kwargs)
        native.request = request
        events = []
        service = CodexService(connection=native, on_event=events.append)
        snapshot = service.get_session("thread")
        self.assertEqual(goal, snapshot["goal"])
        self.assertEqual("running", snapshot["status"])
        self.assertIsNone(snapshot["activeTurnId"])
        for status in ("paused", "blocked", "complete", "budgetLimited", "usageLimited"):
            goal["status"] = status
            self.assertEqual("idle", service.get_session("thread")["status"])
        goal["status"] = "active"
        service._event({"method": "thread/goal/updated", "params": {"threadId": "thread", "turnId": "old-turn", "goal": goal}})
        self.assertFalse(service._live)
        goal = None
        service._event({"method": "thread/goal/cleared", "params": {"threadId": "thread"}})
        result = service.get_session("thread")
        self.assertIsNone(result["goal"])
        self.assertTrue(result["goalSupported"])
        self.assertEqual(1, sum(method == "thread/resume" for method, _ in native.calls))
        self.assertEqual(2, sum(e['method'] not in ('relay/activityChanged', 'session/invalidated') for e in events))
        # Active goal -> idle produces two semantic activity notices; changing
        # among idle goal states does not publish another notice per read.
        self.assertEqual(2, sum(e['method'] == 'relay/activityChanged' for e in events))

    def test_session_list_keeps_active_goal_running_between_turns(self):
        native = FakeNative()
        service = CodexService(connection=native)
        with patch.object(service.projects, "get", return_value={"id": "project", "roots": []}), \
             patch("rivo_relay.codex.sessions.thread_pages", return_value=[native.thread]), \
             patch.object(service, "read_goal", return_value={"goal": {"status": "active"}}):
            session = service.list_sessions("project")[0]
            self.assertEqual("running", session["status"])
            self.assertEqual("running", session["nativeExecution"])

    def test_interrupted_unloaded_goal_does_not_report_running(self):
        native = FakeNative()
        native.thread['status'] = {'type': 'notLoaded'}
        service = CodexService(connection=native)
        goal = {'status': 'active'}
        with patch.object(service.projects, 'get', return_value={'id': 'project', 'roots': []}), \
             patch('rivo_relay.codex.sessions.thread_pages', return_value=[native.thread]), \
             patch.object(service, 'read_goal', return_value={'goal': goal}), \
             patch.object(service.native_journal, 'execution_states', return_value={'thread': 'idle'}):
            session = service.list_sessions('project')[0]
            self.assertEqual('idle', session['nativeExecution'])
            snapshot = service.get_session('thread')
            self.assertEqual('idle', snapshot['status'])
            self.assertIsNone(snapshot['activeTurnId'])
            self.assertEqual(goal, snapshot['goal'])

    def test_verified_detail_updates_the_global_activity_snapshot(self):
        native = FakeNative()
        native.thread['projectId'] = 'project'
        service = CodexService(connection=native)
        service.activity.receive({'method': 'turn/started', 'params': {
            'threadId': 'thread', 'projectId': 'project', 'turn': {'id': 'old'}}})
        result = service.get_session('thread')
        self.assertEqual(result['status'], 'idle')
        self.assertEqual(result['activity']['tasks'], [])
        self.assertIn('thread', result['activity']['knownThreadIds'])
        self.assertNotIn('thread', service.activity.snapshot()['unknownThreadIds'])

    def test_fresh_running_metadata_updates_activity_after_slow_history(self):
        native = FakeNative()
        native.thread.update(projectId='project', status={'type': 'active'})
        service = CodexService(connection=native)
        original = service.history

        def history(*args, **kwargs):
            result = original(*args, **kwargs)
            # A background scan finishes while the expensive history read runs.
            service.activity.load = lambda _token: {
                'tasks': [], 'knownThreadIds': ['thread'], 'unknownThreadIds': []}
            service.activity.reconcile()
            return result

        with patch.object(service, 'history', side_effect=history):
            result = service.get_session('thread')
        self.assertEqual('running', result['status'])
        self.assertEqual('running', result['activity']['tasks'][0]['status'])
        self.assertEqual('project', result['activity']['tasks'][0]['projectId'])
        with patch.object(service.projects, 'get', return_value={'id': 'project', 'roots': []}), \
             patch('rivo_relay.codex.sessions.thread_pages', return_value=[native.thread]):
            self.assertEqual('running', service.list_sessions('project')[0]['status'])

    def test_fresh_running_metadata_updates_activity_while_history_converges(self):
        for status in ({'type': 'active'}, {'type': 'active', 'activeFlags': ['waitingOnUserInput']}):
            with self.subTest(status=status):
                native = FakeNative()
                native.thread['status'] = status
                service = CodexService(connection=native)
                original = service.history

                def history(*args, **kwargs):
                    result = original(*args, **kwargs)
                    result['nativeSync'] = {'state': 'syncing', 'historyReady': False}
                    return result

                with patch.object(service, 'history', side_effect=history):
                    result = service.get_session('thread')
                self.assertEqual(result['status'], result['activity']['tasks'][0]['status'])

    def test_goal_detail_updates_activity_while_history_converges(self):
        native = FakeNative()
        service = CodexService(connection=native)
        original = service.history

        def history(*args, **kwargs):
            result = original(*args, **kwargs)
            result['nativeSync'] = {'state': 'syncing', 'historyReady': False}
            return result

        with patch.object(service, 'history', side_effect=history), \
             patch.object(service, 'read_goal', return_value={'goal': {'status': 'active'}}):
            result = service.get_session('thread')
        self.assertIsNone(result['activeTurnId'])
        self.assertTrue(result['activity']['tasks'][0]['goalActive'])
        self.assertEqual('running', result['activity']['tasks'][0]['status'])

    def test_detail_does_not_publish_idle_from_unready_history(self):
        native = FakeNative()
        service = CodexService(connection=native)
        service.activity.receive({'method': 'turn/started', 'params': {
            'threadId': 'thread', 'turn': {'id': 'new'}}})
        original = service.history

        def history(*args, **kwargs):
            result = original(*args, **kwargs)
            result['nativeSync'] = {'state': 'syncing', 'historyReady': False}
            return result

        with patch.object(service, 'history', side_effect=history):
            result = service.get_session('thread')
        self.assertEqual('idle', result['status'])
        self.assertEqual('new', result['activity']['tasks'][0]['turnId'])

    def test_fresh_detail_still_respects_terminal_event_during_metadata_read(self):
        native = FakeNative()
        native.thread['status'] = {'type': 'active'}
        service = CodexService(connection=native)
        service.activity.receive({'method': 'turn/started', 'params': {
            'threadId': 'thread', 'turn': {'id': 'turn'}}})
        original = native.request

        def request(method, params, **kwargs):
            result = original(method, params, **kwargs)
            if method in ('thread/read', 'thread/resume'):
                service.activity.receive({'method': 'turn/completed', 'params': {
                    'threadId': 'thread', 'turn': {'id': 'turn'}}})
            return result

        native.request = request
        result = service.get_session('thread')
        self.assertEqual('running', result['status'])
        self.assertEqual([], result['activity']['tasks'])

    def test_fresh_execution_does_not_restore_turn_identity_from_old_history(self):
        native = FakeNative()
        native.thread['status'] = {'type': 'active'}
        service = CodexService(connection=native)
        original = service.history

        def history(*args, **kwargs):
            result = original(*args, **kwargs)
            result['turns'] = [{'id': 'old', 'status': 'inProgress', 'items': []}]
            service.activity.receive({'method': 'turn/started', 'params': {
                'threadId': 'thread', 'turn': {'id': 'new'}}})
            return result

        with patch.object(service, 'history', side_effect=history):
            result = service.get_session('thread')
        row = result['activity']['tasks'][0]
        self.assertEqual('running', row['status'])
        self.assertIsNone(row['turnId'])
        service.activity.receive({'method': 'turn/completed', 'params': {
            'threadId': 'thread', 'turn': {'id': 'old'}}})
        # A late old terminal must reconcile identity, never finish newer work.
        self.assertEqual('running', service.activity.snapshot()['tasks'][0]['status'])

    def test_external_execution_overrides_unloaded_metadata_in_list_and_detail(self):
        native = FakeNative()
        native.thread['status'] = {'type': 'notLoaded'}
        service = CodexService(connection=native)
        with patch.object(service.projects, 'get', return_value={'id': 'project', 'roots': []}), \
             patch('rivo_relay.codex.sessions.thread_pages', return_value=[native.thread]), \
             patch.object(service.native_journal, 'execution_states') as states:
            for state in ('running', 'idle', 'unknown'):
                states.return_value = {'thread': state} if state != 'unknown' else {}
                self.assertEqual(state, service.list_sessions('project')[0]['nativeExecution'])
                snapshot = service.get_session('thread')
                self.assertEqual(state, snapshot['status'])
                self.assertEqual(state, snapshot['nativeExecution'])
                self.assertIsNone(snapshot['activeTurnId'])

    def test_native_waiting_flags_survive_missing_interaction_notification(self):
        for flags, expected in [(['waitingOnApproval'], 'waiting'),
                                (['waitingOnUserInput'], 'waiting'), ([], 'running')]:
            with self.subTest(flags=flags):
                native = FakeNative()
                native.thread['status'] = {'type': 'active', 'activeFlags': flags}
                service = CodexService(connection=native)
                with patch.object(service.projects, 'get', return_value={'id': 'project', 'roots': []}), \
                     patch('rivo_relay.codex.sessions.thread_pages', return_value=[native.thread]), \
                     patch.object(service, 'read_goal', return_value={'goal': {'status': 'active'}}):
                    listed = service.list_sessions('project')[0]
                    detail = service.get_session('thread')
                self.assertEqual([], detail['requests'])
                for result in (listed, detail):
                    self.assertEqual(expected, result['status'])
                    self.assertEqual('waiting' if flags else 'executing', result['displayState'])
                    self.assertEqual('running', result['nativeExecution'])

    def test_pin_delegates_to_native_and_preserves_rejection(self):
        native = FakeNative()
        service = CodexService(connection=native)
        with patch('rivo_relay.codex.sessions.pages', return_value=[{'id': 'pins', 'name': 'Pinned'}]):
            service.pin_session('thread', True)
        service.pin_session('thread', False)
        moves = [params for method, params in native.calls if method == 'thread/section/move']
        self.assertEqual(['pins', None], [params['sectionId'] for params in moves])
        error = CodexError('native rejection')
        with patch.object(native, 'request', side_effect=error):
            with self.assertRaises(CodexError) as caught:
                service.pin_session('thread', False)
        self.assertIs(error, caught.exception)

    def test_delete_delegates_and_invalidates_only_after_success(self):
        native = FakeNative()
        service = CodexService(connection=native)
        service.start()
        service._joined.add('thread')
        with patch.object(service.projects, 'invalidate') as invalidate:
            self.assertEqual({'threadId': 'thread'}, service.delete_session('thread'))
            invalidate.assert_called_once()
        self.assertIn(('thread/delete', {'threadId': 'thread'}), native.calls)
        self.assertNotIn('thread', service._joined)

    def test_delete_native_rejection_preserves_local_state(self):
        service = CodexService(connection=FakeNative())
        service.start()
        service._joined.add('thread')
        with patch.object(service.connection, 'request', side_effect=CodexError('Unknown method', native_code=-32601)), \
             patch.object(service.projects, 'invalidate') as invalidate:
            with self.assertRaises(CodexError):
                service.delete_session('thread')
            invalidate.assert_not_called()
        self.assertIn('thread', service._joined)

    def test_delete_rejects_pending_queue_and_interactions(self):
        for queued in (True, False):
            service = CodexService(connection=FakeNative())
            service.execution_queue = Mock()
            service.execution_queue.list.return_value = [{'id': 'q'}] if queued else []
            with patch.object(service.interactions, 'list', return_value=[] if queued else [{'id': 'request'}]):
                with self.assertRaises(CodexError) as caught:
                    service.delete_session('thread')
            self.assertEqual('thread_busy', caught.exception.code)
            self.assertFalse(any(m == 'thread/delete' for m, _ in service.connection.calls))

    def test_archive_delegates_without_execution_or_goal_checks(self):
        native = FakeNative()
        service = CodexService(connection=native)
        with patch.object(service, '_external_execution', side_effect=AssertionError('unneeded read')), \
             patch.object(service, 'read_goal', side_effect=AssertionError('unneeded read')):
            service.archive_session('thread', True)
        self.assertIn(('thread/archive', {'threadId': 'thread'}), native.calls)

    def test_goal_unsupported_is_distinct_from_native_failure(self):
        native = FakeNative()
        service = CodexService(connection=native)
        with patch.object(native, "request", side_effect=CodexError("Unknown method", native_code=-32601)):
            self.assertEqual({"goal": None, "goalSupported": False}, service.read_goal("thread"))
        with patch.object(native, "request", side_effect=CodexError("Unknown variant", code="native_method_unsupported", native_code=-32600)):
            self.assertEqual({"goal": None, "goalSupported": False}, service.read_goal("thread"))
        with patch.object(native, "request", side_effect=CodexError("Connection lost")):
            with self.assertRaises(CodexError):
                service.read_goal("thread")

    def test_goal_capability_probe_is_read_only_and_does_not_mask_errors(self):
        native = FakeNative()
        service = CodexService(connection=native)
        sentinel = '00000000-0000-0000-0000-000000000000'
        for error, expected in [
            (CodexError('thread not found: ' + sentinel, native_code=-32600), True),
            (CodexError('Unknown method', native_code=-32601), False),
            (CodexError('Unknown variant', code='native_method_unsupported'), False),
        ]:
            with patch.object(native, 'request', side_effect=error) as request:
                self.assertEqual({'goalSupported': expected}, service.goal_capabilities())
                request.assert_called_once_with('thread/goal/get', {'threadId': sentinel})
        for error in [CodexError('Disconnected'), CodexError('Unauthorized', native_code=-32600)]:
            with patch.object(native, 'request', side_effect=error):
                with self.assertRaises(CodexError): service.goal_capabilities()

    def test_goal_required_first_turn_refuses_unsupported_node_before_sending(self):
        native = FakeNative()
        service = CodexService(connection=native)
        with patch.object(service, 'goal_capabilities', return_value={'goalSupported': False}):
            with self.assertRaises(CodexError) as failure:
                service.send('thread', 'First task', require_goal_support=True)
        self.assertEqual('goal_unsupported', failure.exception.code)
        self.assertFalse(any(method in ('turn/start', 'thread/resume') for method, _ in native.calls))

    def test_goal_controls_preserve_native_budget_and_do_not_send_prompt(self):
        native = FakeNative()
        service = CodexService(connection=native)
        service.update_goal("thread", "set", objective="Finish", token_budget=1000)
        self.assertEqual(("thread/goal/set", {"threadId": "thread", "origin": "user", "objective": "Finish", "status": "active", "tokenBudget": 1000}), native.calls[-1])
        for operation, status in (("pause", "paused"), ("resume", "active")):
            service.update_goal("thread", operation)
            self.assertEqual(("thread/goal/set", {"threadId": "thread", "origin": "user", "status": status}), native.calls[-1])
        service.update_goal("thread", "clear")
        self.assertEqual(("thread/goal/clear", {"threadId": "thread", "origin": "user"}), native.calls[-1])
        self.assertFalse(any(method in {"turn/start", "turn/interrupt"} for method, _ in native.calls))
        for budget in (True, 0, -1, 1.5, 2**63):
            with self.assertRaises(CodexError):
                service.update_goal("thread", "set", objective="Finish", token_budget=budget)

    def test_goal_write_refuses_external_writer(self):
        native = FakeNative()
        service = CodexService(connection=native)
        with patch.object(native, "request", side_effect=CodexError("already has an active writer", code="native_rejected")) as request:
            with self.assertRaises(CodexError):
                service.update_goal("thread", "pause")
        self.assertFalse(any(call.args[0] == "thread/goal/set" for call in request.call_args_list))

    def test_external_writer_can_read_history_without_takeover_or_write(self):
        native = FakeNative()
        original = native.request
        attempted = []
        def request(method, params, **kwargs):
            attempted.append(method)
            if method == "thread/resume":
                raise CodexError("thread thread already has an active writer", code="native_rejected", http_status=409)
            if method == "thread/turns/list":
                return {"data": [{"id": "turn", "status": "completed", "items": [{"id": "answer", "type": "agentMessage", "text": "Existing answer"}]}], "nextCursor": None}
            return original(method, params, **kwargs)
        native.request = request
        service = CodexService(connection=native)
        result = service.get_session("thread")
        self.assertTrue(result["readOnly"])
        self.assertEqual("Existing answer", result["thread"]["turns"][0]["items"][0]["text"])
        with self.assertRaises(CodexError):
            service.send("thread", "Must not dispatch")
        self.assertNotIn("turn/start", attempted)
        def other_error(method, params, **kwargs):
            if method == "thread/resume":
                raise CodexError("different native failure", code="native_rejected", http_status=409)
            return original(method, params, **kwargs)
        native.request = other_error
        with self.assertRaises(CodexError):
            service.get_session("thread")


    def test_shared_cwd_does_not_override_native_project_assignment(self):
        native = FakeNative()
        original_request = native.request
        threads = [
            {"id": "assigned", "cwd": "/workspace", "projectId": "project"},
            {"id": "legacy", "cwd": "/workspace", "projectId": None},
            {"id": "other-project", "cwd": "/workspace", "projectId": "other"},
            {"id": "worktree", "cwd": "/worktree", "projectId": "project"},
        ]

        def request(method, params, **kwargs):
            if method == "project/list":
                return {"data": [{"id": "project", "name": "Project",
                                  "roots": [{"path": "/workspace"}]}], "nextCursor": None}
            if method == "thread/list":
                data = threads
                if "cwd" in params:
                    data = [t for t in data if t["cwd"] in params["cwd"]]
                if "projectId" in params:
                    data = [t for t in data if t["projectId"] == params["projectId"]]
                return {"data": copy.deepcopy(data), "nextCursor": None}
            return original_request(method, params, **kwargs)

        native.request = request
        service = CodexService(connection=native)
        sessions = service.list_sessions("project")
        self.assertEqual({"assigned", "legacy", "worktree"}, {t["id"] for t in sessions})
        self.assertEqual(3, len(sessions))

    def test_recent_lists_only_threads_without_a_visible_project(self):
        native = FakeNative()
        threads = [
            {"id": "assigned", "projectId": "project", "cwd": "/workspace"},
            {"id": "root", "projectId": None, "cwd": "/workspace"},
            {"id": "worktree", "projectId": None, "cwd": "/worktree"},
            {"id": "unlisted", "projectId": None, "cwd": "/other"},
            {"id": "orphan", "projectId": "deleted", "cwd": "/old"},
        ]
        def request(method, params, **kwargs):
            if method == "project/list":
                return {"data": [{"id": "project", "roots": [{"path": "/workspace"}]}], "nextCursor": None}
            if method == "thread/list":
                return {"data": copy.deepcopy(threads), "nextCursor": None}
            return {"goal": None} if method == "thread/goal/get" else {}
        native.request = request
        service = CodexService(connection=native)
        with patch.object(service.projects.external_worktrees, "associations", return_value={"worktree": {"projectId": "project"}}):
            recent = service.list_projects()[-1]
            listed = service.list_sessions(recent["id"])
        self.assertEqual("最近", recent["name"])
        self.assertEqual({"unlisted", "orphan"}, {t["id"] for t in listed})
        with self.assertRaises(CodexError):
            service.create_session(recent["id"])

    def test_captured_native_history_preserves_ids_and_chronological_order(self):
        fixture = json.loads((Path(__file__).parent / "fixtures/native-0.159.0.json").read_text())
        native = FakeNative()
        native.request = lambda *args, **kwargs: copy.deepcopy(fixture["historyResponse"])
        page = NativeHistoryAdapter().read_page(native, fixture["threadId"], limit=100)
        self.assertEqual(list(reversed([t["id"] for t in fixture["historyResponse"]["data"]])),
                         [t["id"] for t in page.turns])
        self.assertEqual("PASS", page.turns[-1]["items"][-1]["text"])

    @patch('rivo_relay.codex.attachment_context.download_file', return_value=b'preview')
    def test_structured_inputs_use_native_array_without_text_wrappers(self, _read):
        fixture = json.loads((Path(__file__).parent / "fixtures/native-structured-input-0.159.0.json").read_text())
        native = FakeNative()
        native.thread['cwd'] = '/remote/native/project'
        helper = copy.copy(native)
        helper.native_host_info = lambda: {'codexHome': '/remote/native/.codex'}
        native.auxiliary_connection = lambda: nullcontext(helper)
        service = CodexService(connection=native)
        original_input = copy.deepcopy(fixture['input'])
        service.send("thread", "", input_items=fixture["input"], client_message_id="image-submission")
        params = next(params for method, params in native.calls if method == "turn/start")
        self.assertEqual(original_input, fixture['input'])
        for original, staged in zip(original_input, params['input']):
            if original.get('type') == 'image' and original.get('url', '').startswith('data:'):
                self.assertEqual('localImage', staged['type'])
                self.assertTrue(staged['path'].startswith('/remote/native/.codex/rivo-relay-attachments/'))
                write = next(value for method, value in native.calls if method == 'fs/writeFile' and value['path'] == staged['path'])
                self.assertEqual(original['url'].split(',', 1)[1], write['dataBase64'])
            else:
                self.assertEqual(original, staged)
        self.assertEqual("image-submission", params["clientUserMessageId"])
        self.assertFalse({"sandboxPolicy", "permissions", "approvalPolicy"} & params.keys())

    def test_start_and_first_send_preserve_native_settings_and_connection(self):
        native = FakeNative()
        service = CodexService(connection=native)
        self.assertEqual({"threadId": "thread"}, service.create_session("project"))
        self.assertEqual([], service.get_session("thread")["thread"]["turns"])
        receipt = service.send("thread", "hello", client_message_id="stable-client-id")
        self.assertEqual({'kind': 'execution-started', 'submissionId': 'stable-client-id', 'executionId': 'turn',
                          "threadId": "thread", "turnId": "turn"}, receipt)
        self.assertNotIn("thread/resume", [method for method, _ in native.calls])
        for _, params in native.calls:
            self.assertFalse({"permissions", "approvalPolicy", "sandbox", "sandboxPolicy"} & params.keys())
        sent = next(params for method, params in native.calls if method == "turn/start")
        self.assertEqual("stable-client-id", sent["clientUserMessageId"])
        service.get_session("thread")
        self.assertNotIn("thread/resume", [method for method, _ in native.calls])
        read = next(params for method, params in native.calls if method == "thread/read")
        self.assertEqual({"threadId": "thread", "includeTurns": False}, read)

    def test_repeated_snapshots_join_once_and_do_not_emit_resume_refresh_loop(self):
        native = FakeNative()
        original_request = native.request
        events = []
        service = CodexService(connection=native, on_event=events.append)

        def request(method, params, **kwargs):
            response = original_request(method, params, **kwargs)
            if method == "thread/resume":
                service._event({"method": "thread/goal/cleared", "params": {"threadId": "thread"}})
            return response

        native.request = request
        service.get_session('thread')
        # Joining can change control once; its fenced snapshot retries. Later
        # reads must neither resume again nor trigger another refresh loop.
        reads_after_join = sum(method == 'thread/read' for method, _ in native.calls)
        history_after_join = sum(method == 'thread/turns/list' for method, _ in native.calls)
        for _ in range(2):
            service.get_session("thread")
        methods = [method for method, _ in native.calls]
        self.assertEqual(1, methods.count("thread/resume"))
        self.assertEqual(2, methods.count("thread/read") - reads_after_join)
        self.assertEqual(2, methods.count("thread/turns/list") - history_after_join)
        self.assertEqual(1, len([e for e in events if e['method'] not in ('relay/activityChanged', 'session/invalidated')]))

    def test_native_settings_event_refreshes_snapshot_without_rejoining(self):
        native = FakeNative()
        service = CodexService(connection=native)
        service.get_session("thread")
        service._event({"method": "thread/settings/updated", "params": {
            "threadId": "thread", "threadSettings": {
                "model": "changed-native-model", "effort": "low",
                "approvalPolicy": "untrusted", "sandboxPolicy": {"type": "readOnly"},
                "cwd": "/native-worktree", "serviceTier": None,
            }}})
        settings = service.get_session("thread")["settings"]
        self.assertEqual("changed-native-model", settings["model"])
        self.assertEqual("low", settings["reasoningEffort"])
        self.assertEqual("untrusted", settings["approvalPolicy"])
        self.assertEqual({"type": "readOnly"}, settings["sandbox"])
        self.assertEqual("/native-worktree", settings["cwd"])
        self.assertEqual(1, [m for m, _ in native.calls].count("thread/resume"))

    def test_reconnect_and_unload_each_require_a_new_subscription(self):
        native = FakeNative()
        service = CodexService(connection=native)
        service.get_session("thread")
        service._event({"method": "thread/closed", "params": {"threadId": "thread"}})
        service.get_session("thread")
        native.generation = "new-connection"
        service.get_session("thread")
        service.get_session("thread")
        self.assertEqual(3, [m for m, _ in native.calls].count("thread/resume"))
        self.assertEqual(1, [m for m, _ in native.calls].count("thread/read"))

    def test_first_send_history_failure_is_not_replaced_with_empty_history(self):
        native = FakeNative()
        original_request = native.request
        service = CodexService(connection=native)
        service.create_session("project")
        service.send("thread", "hello", client_message_id="stable")

        def request(method, params, **kwargs):
            if method == "thread/turns/list":
                raise CodexError("history not yet materialized", code="native_rejected", http_status=409)
            return original_request(method, params, **kwargs)

        native.request = request
        with self.assertRaises(CodexError) as failed:
            service.get_session("thread")
        self.assertEqual(409, failed.exception.http_status)
        self.assertNotIn("thread", service._created)
        self.assertNotIn("thread/resume", [m for m, _ in native.calls])

    def test_request_ids_are_connection_bound_and_only_answered_once(self):
        native = FakeNative()
        pending = Interactions(native)
        event = {"id": 7, "method": "item/commandExecution/requestApproval",
                 "params": {"threadId": "thread", "turnId": "turn"}, "connectionId": native.generation}
        pending.receive(event)
        key = pending.list("thread")[0]["key"]
        pending.respond(key, {"decision": "decline"})
        with self.assertRaises(CodexError):
            pending.respond(key, {"decision": "accept"})
        self.assertEqual([(7, {"decision": "decline"})], native.replies)
        pending.receive(event)
        native.generation = "connection-two"
        with self.assertRaises(CodexError):
            pending.respond(key, {"decision": "accept"})

    def test_unknown_first_send_does_not_keep_claiming_thread_is_empty(self):
        native = FakeNative()
        original_request = native.request

        def request(method, params, **kwargs):
            if method == "turn/start":
                raise CodexError("lost receipt", request_sent=True)
            return original_request(method, params, **kwargs)

        native.request = request
        service = CodexService(connection=native)
        service.create_session("project")
        with self.assertRaises(CodexError):
            service.send("thread", "hello", client_message_id="stable")
        self.assertNotIn("thread", service._created)

    def test_local_answer_invalidates_activity_without_native_resolution_event(self):
        service = CodexService(connection=FakeNative())
        service._event({'id': 'r', 'method': 'item/commandExecution/requestApproval',
                        'params': {'threadId': 'thread', 'turnId': 'turn'}})
        key = service.interactions.list('thread')[0]['key']
        self.assertEqual(['approval'], service.activity.tasks['thread']['responseKinds'])
        service.respond(key, {'decision': 'decline'})
        self.assertEqual([], service.interactions.list('thread'))
        self.assertIn('thread', service.activity.snapshot()['unknownThreadIds'])

    def test_terminal_events_expire_only_matching_turn_requests(self):
        for method in ('turn/completed', 'turn/failed', 'turn/interrupted'):
            pending = Interactions(FakeNative())
            for turn in ('older', 'newer'):
                pending.receive({'id': turn, 'method': 'item/tool/requestUserInput',
                                 'params': {'threadId': 'thread', 'turnId': turn}})
            pending.receive({'method': method, 'params': {'threadId': 'thread', 'turnId': 'older'}})
            self.assertEqual(['newer'], [r['id'] for r in pending.list('thread')])
            pending.receive({'method': method, 'params': {'threadId': 'thread', 'turn': {'id': 'newer'}}})
            self.assertEqual([], pending.list('thread'))

    def test_other_client_resolution_invalidates_pending_request(self):
        native = FakeNative()
        pending = Interactions(native)
        pending.receive({"id": "r", "method": "item/tool/requestUserInput",
                         "params": {"threadId": "thread"}})
        pending.receive({"method": "serverRequest/resolved", "params": {"threadId": "thread", "requestId": "r"}})
        self.assertEqual([], pending.list("thread"))

    def test_desktop_tool_call_does_not_require_user_response(self):
        native = FakeNative()
        service = CodexService(connection=native)
        service.start()
        service._event({"method": "turn/started", "params": {
            "threadId": "thread", "turn": {"id": "turn", "status": "inProgress", "items": []}}})
        service._event({"id": "tool-rpc", "method": "item/tool/call", "params": {
            "threadId": "thread", "turnId": "turn", "callId": "call", "tool": "exec"}})
        snapshot = service.get_session("thread")
        self.assertEqual([], snapshot["requests"])
        self.assertEqual("running", snapshot["status"])
        self.assertEqual([], native.replies)

    def test_tool_calls_preserve_real_questions_and_unknown_requests(self):
        native = FakeNative()
        pending = Interactions(native)
        for request_id, method in [("question", "item/tool/requestUserInput"),
                                   ("extension", "extension/request"),
                                   ("tool", "item/tool/call")]:
            pending.receive({"id": request_id, "method": method,
                             "params": {"threadId": "thread", "turnId": "turn"}})
        self.assertEqual(["question", "extension"], [r["id"] for r in pending.list("thread")])
        pending.receive({"method": "serverRequest/resolved", "params": {"requestId": "tool"}})
        self.assertEqual(2, len(pending.list("thread")))
        self.assertEqual([], native.replies)

    def test_late_turn_completion_does_not_clear_new_active_turn(self):
        service = CodexService(connection=FakeNative())
        for tid in ["older", "newer"]:
            service._event({"method": "turn/started", "params": {"threadId": "thread", "turn": {"id": tid, "status": "inProgress", "items": []}}})
        service._event({"method": "turn/completed", "params": {"threadId": "thread", "turn": {"id": "older", "status": "completed", "items": []}}})
        self.assertEqual("newer", service._active["thread"])


class NativeTransportTests(unittest.TestCase):
    def test_rpc_rejection_is_definite_but_timeout_is_not(self):
        from websockets.sync.server import unix_serve

        def handle(socket):
            for raw in socket:
                message = json.loads(raw)
                if "id" not in message:
                    continue
                method = message["method"]
                if method == "timeout":
                    continue
                if method == "reject":
                    response = {"error": {"code": -32602, "message": "invalid native params"}}
                elif method == "unsupported":
                    response = {"error": {"code": -32600, "message": "Invalid request: unknown variant `unsupported`, expected one of initialize"}}
                else:
                    response = {"result": {"process": {"id": 123}} if method == "server/diagnostics" else {}}
                socket.send(json.dumps({"id": message["id"], **response}))

        with tempfile.TemporaryDirectory() as directory:
            socket_path = str(Path(directory) / "native.sock")
            with unix_serve(handle, socket_path) as server:
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                connection = NativeConnection(socket_path)
                try:
                    connection.start()
                    self.assertEqual(123, connection.status()["runtimeId"])
                    self.assertIsNone(connection.status()["desktopShared"])
                    with self.assertRaises(CodexError) as rejected:
                        connection.request("reject", {})
                    self.assertTrue(rejected.exception.definite)
                    with self.assertRaises(CodexError) as unsupported:
                        connection.request("unsupported", {})
                    self.assertEqual("native_method_unsupported", unsupported.exception.code)
                    self.assertEqual(501, unsupported.exception.http_status)
                    with self.assertRaises(CodexError) as uncertain:
                        connection.request("timeout", {}, timeout=.02)
                    self.assertFalse(uncertain.exception.definite)
                finally:
                    connection.close()
                    server.shutdown()
                    worker.join(timeout=2)
                self.assertFalse(connection._dispatcher.is_alive())
                self.assertEqual(set(), connection._readers)
                self.assertFalse(connection.status()["connected"])
                self.assertFalse(worker.is_alive())


class NativeFileTests(unittest.TestCase):
    def setUp(self):
        host = patch.object(FakeNative, 'native_host_info',
                            return_value={'codexHome': '/remote/native/.codex'}, create=True)
        self.host_info = host.start()
        self.addCleanup(host.stop)

    def test_phone_attachment_uses_native_storage_and_keeps_bytes(self):
        native = FakeNative()
        payload = base64.b64encode(b"%PDF-1.7\x00binary").decode()
        first = upload_attachment_stream(native, "/remote/worktree", "报告.pdf", io.BytesIO(base64.b64decode(payload)), len(base64.b64decode(payload)))
        second = upload_attachment_stream(native, "/remote/worktree", "报告.pdf", io.BytesIO(base64.b64decode(payload)), len(base64.b64decode(payload)))
        self.assertEqual("mention", first["type"])
        self.assertTrue(first["path"].startswith("/remote/native/.codex/rivo-relay-attachments/"))
        self.assertNotEqual(first["path"], second["path"])
        self.assertEqual(("fs/writeFile", {"path": first["path"], "dataBase64": payload}), native.calls[1])
        other = upload_attachment_stream(native, "/remote/other-project", "报告.pdf", io.BytesIO(b"x"), 1)
        self.assertEqual(Path(first['path']).parents[1], Path(second['path']).parents[1])
        self.assertNotEqual(Path(first['path']).parents[1], Path(other['path']).parents[1])
        self.assertTrue(all(params['path'].startswith('/remote/native/.codex/rivo-relay-attachments/')
                            for method, params in native.calls if method.startswith('fs/')))
        self.host_info.return_value = {'codexHome': r'C:\Users\native\.codex'}
        windows = upload_attachment_stream(native, "C:\\work", "a.txt", io.BytesIO(base64.b64decode(payload)), len(base64.b64decode(payload)))
        self.assertTrue(windows["path"].startswith("C:\\Users\\native\\.codex\\rivo-relay-attachments\\"))

    def test_session_upload_keeps_all_writes_outside_project(self):
        native = FakeNative()
        native.thread['cwd'] = '/remote/worktree'
        service = CodexService(connection=native)
        result = service.upload_attachment_stream('thread', 'report.txt', io.BytesIO(b'report'), 6)
        self.assertTrue(result['path'].startswith('/remote/native/.codex/rivo-relay-attachments/'))
        self.assertTrue(all(params['path'].startswith('/remote/native/.codex/rivo-relay-attachments/')
                            for method, params in native.calls if method.startswith('fs/')))
        self.assertFalse(any(method in ('thread/start', 'thread/resume', 'turn/start') for method, _ in native.calls))

    def test_upload_uses_same_helper_for_host_discovery_and_writes(self):
        native, helper = FakeNative(), FakeNative()
        native.native_host_info = Mock(side_effect=AssertionError('metadata host must not be used'))
        helper.native_host_info = Mock(return_value={'codexHome': '/actual-host/.codex'})
        native.auxiliary_connection = lambda: nullcontext(helper)
        result = upload_attachment_stream(native, '/project', 'a.txt', io.BytesIO(b'a'), 1)
        self.assertTrue(result['path'].startswith('/actual-host/.codex/rivo-relay-attachments/'))
        self.assertEqual([], native.calls)
        self.assertEqual(['fs/createDirectory', 'fs/writeFile'], [method for method, _ in helper.calls])

    def test_unverified_or_invalid_native_home_never_writes_to_project(self):
        native = FakeNative()
        for home in (None, '', 'relative/home'):
            with self.subTest(home=home):
                self.host_info.return_value = {'codexHome': home}
                with self.assertRaises(CodexError):
                    upload_attachment_stream(native, '/project', 'a.txt', io.BytesIO(b'a'), 1)
        self.host_info.side_effect = CodexError('unverified', code='native_host_unverified')
        with self.assertRaises(CodexError) as failure:
            upload_attachment_stream(native, '/project', 'a.txt', io.BytesIO(b'a'), 1)
        self.assertEqual('native_host_unverified', failure.exception.code)
        self.assertEqual([], native.calls)

    def test_transfer_above_preview_limit_preserves_binary(self):
        native = FakeNative()
        data = b"\x00\xff" * (3 * 1024 * 1024)
        result = upload_attachment_stream(native, "/remote", "large.zip", io.BytesIO(data), len(data))
        self.assertEqual(len(data), result["size"])
        def request(method, params, **kwargs):
            if method == "fs/getMetadata": return {"isFile": True}
            if params['command'][2].startswith('wc'): return {"exitCode": 0, "stdout": str(len(data))}
            offset = int(params['command'][-1]) * 4 * 1024 * 1024
            return {"exitCode": 0, "stdout": base64.b64encode(data[offset:offset + 4 * 1024 * 1024]).decode()}
        native.request = request
        size, chunks = stream_download(native, "/remote/large.zip")
        self.assertEqual(len(data), size)
        self.assertEqual(data, b''.join(chunks))
        with self.assertRaises(CodexError):
            read_file(native, "/remote/large.zip")

    def test_large_upload_uses_bounded_parts_and_default_native_permissions(self):
        native = FakeNative()
        calls = []
        def request(method, params, **kwargs):
            calls.append((method, params))
            return {"exitCode": 0} if method == "command/exec" else {}
        native.request = request
        result = upload_attachment_stream(native, "/remote", "a; echo injected.zip", io.BytesIO(b"x" * (12 * 1024 * 1024)), 12 * 1024 * 1024)
        writes = [p for m, p in calls if m == "fs/writeFile"]
        self.assertEqual(3, len(writes))
        self.assertTrue(all(len(p["dataBase64"]) < 6 * 1024 * 1024 for p in writes))
        command = next(p for m, p in calls if m == "command/exec")
        self.assertNotIn("sandboxPolicy", command)
        self.assertNotIn("permissionProfile", command)
        self.assertEqual('/remote/native/.codex', command['cwd'])
        self.assertTrue(all(p['path'].startswith('/remote/native/.codex/rivo-relay-attachments/')
                            for m, p in calls if m.startswith('fs/')))
        self.assertEqual(result["path"], command["command"][4])
        self.assertNotIn("injected", command["command"][2])
        self.assertEqual("fs/remove", calls[-1][0])
        self.assertTrue(calls[-1][1]["path"].endswith("/.parts"))

    def test_gib_upload_never_reads_more_than_one_block(self):
        sizes = []
        class Input:
            def read(self, size):
                sizes.append(size)
                return b'x' * size
        native = FakeNative()
        writes = []
        def request(method, params, **kwargs):
            if method == 'fs/writeFile': writes.append(len(params['dataBase64']))
            return {'exitCode': 0} if method == 'command/exec' else {}
        native.request = request
        result = upload_attachment_stream(native, '/remote', 'large.bin', Input(), 1024**3)
        self.assertEqual(1024**3, result['size'])
        self.assertEqual(256, len(sizes))
        self.assertEqual(4 * 1024**2, max(sizes))
        self.assertLess(max(writes), 6 * 1024**2)
        with self.assertRaises(CodexError):
            upload_attachment_stream(native, '/remote', 'too-big.bin', Input(), 1024**3 + 1)

    def test_invalid_attachments_never_write(self):
        native = FakeNative()
        for name in ["../escape", "", "bad\\path"]:
            with self.subTest(name=name):
                with self.assertRaises(CodexError):
                    upload_attachment_stream(native, "/remote/worktree", name, io.BytesIO(b"a"), 1)
        self.assertEqual([], native.calls)

    def test_remote_file_is_read_only_via_native_rpc(self):
        native = FakeNative()
        calls = []

        def request(method, params, **kwargs):
            calls.append((method, params))
            if method == "fs/getMetadata": return {"isFile": True}
            return {"exitCode": 0, "stdout": str(len("远端内容".encode())) if params['command'][2].startswith('wc') else base64.b64encode("远端内容".encode()).decode()}

        native.request = request
        result = read_file(native, "/remote-only/preview.txt")
        self.assertEqual("远端内容", result["text"])
        self.assertEqual(["fs/getMetadata", "command/exec", "command/exec"], [m for m, _ in calls])
        self.assertTrue(all('sandboxPolicy' not in p for _, p in calls))

    def test_large_file_and_unsupported_native_api_are_explicit(self):
        native = FakeNative()
        native.request = lambda method, params, **kwargs: ({"isFile": True} if method == "fs/getMetadata"
                                                else {"exitCode": 0, "stdout": "8"})
        with self.assertRaises(CodexError) as limit:
            read_file(native, "/remote-only/file", max_bytes=4)
        self.assertEqual("file_too_large", limit.exception.code)
        self.assertEqual(413, limit.exception.http_status)

        def unsupported(*args):
            raise CodexError("Method not found", native_code=-32601)

        native.request = unsupported
        with self.assertRaises(CodexError) as missing:
            read_directory(native, "/remote-only")
        self.assertEqual("native_fs_unsupported", missing.exception.code)
        self.assertEqual(501, missing.exception.http_status)


if __name__ == "__main__":
    unittest.main()
