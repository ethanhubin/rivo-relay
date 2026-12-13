from contextlib import contextmanager
import copy
import os
import unittest
import socket
import sys
from pathlib import Path
from unittest.mock import patch, Mock
from relay_test_support.native import FakeNative
from rivo_relay.codex.sessions import CodexService
from rivo_relay.codex.connection import CodexError
from rivo_relay.codex.writers import WriterProcesses
from rivo_relay.codex.native_convergence import NativeConvergenceResult

TID = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
OTHER = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'

class HandoffTests(unittest.TestCase):
    def service(self, restart=False):
        native = FakeNative()
        native.socket_path = '/fixture/native.sock'
        native.status = lambda: {'connected': True, 'runtimeId': 20}
        descriptor = {'generation': native.generation, 'pid': 20, 'hostName': 'fixture',
                      'codexHome': '/fixture', 'processStart': 'fixture'}
        native.native_host_info = lambda: copy.deepcopy(descriptor)
        service = CodexService(connection=native)
        service.start()
        writers = Mock()
        writers.preview_scope.return_value = [TID, OTHER]
        service.writers = writers
        service.native_journal.ensure = Mock(return_value=NativeConvergenceResult('ready', 0, 1))
        service._handoff_hosts['ticket'] = copy.deepcopy(descriptor)
        snapshot = {'threadId': TID, 'holders': [{'pid': 10, 'threads': [TID, OTHER]}]}
        writers.consume.return_value = snapshot
        writers.restart_command.return_value = ['fixture'] if restart else None
        writers.snapshot.return_value = {'threadId': TID, 'holders': [{'pid': 20}]}
        writers.busy.return_value = False
        return service, native, writers

    def test_takeover_failure_records_stage_and_keeps_queues_paused(self):
        for stage in ('terminate', 'verify'):
            with self.subTest(stage=stage):
                service, native, writers = self.service()
                if stage == 'terminate':
                    writers.terminate.side_effect = CodexError('writer changed', code='handoff_changed')
                else:
                    writers.snapshot.return_value = {'holders': []}
                with self.assertRaises(CodexError):
                    service.handoff(TID, 'takeover', owner='phone', ticket='ticket', confirmed=True)
                for target in (TID, OTHER):
                    state = service.observations_for(target)[('ownership', '')]
                    self.assertTrue(state['released'])
                    self.assertEqual('takeover_failed', state['releaseState'])
                    self.assertEqual(stage, state['takeoverStage'])
                    self.assertTrue(state['releaseError'])
                    self.assertTrue(state['errorCode'])
                self.assertNotIn('turn/start', [method for method, _ in native.calls])

    def test_takeover_error_survives_owner_projection(self):
        for owner in ('none', 'external', 'unknown'):
            with self.subTest(owner=owner):
                service, native, writers = self.service()
                native.writer_owner = Mock(return_value=owner)
                service._observe(TID, 'ownership', '', {
                    'released': True, 'releaseState': 'takeover_failed',
                    'releaseError': 'acquisition failed', 'takeoverStage': 'verify'})
                control = service.get_session(TID)['control']
                self.assertEqual('acquisition failed', control['handoffError'])
                self.assertEqual('verify', control['handoffStage'])
                self.assertFalse(control['canOperate'])
                self.assertEqual({'none': 'resume', 'external': 'takeover', 'unknown': None}[owner], control['action'])

    def test_failure_notification_does_not_mask_original_error(self):
        service, native, writers = self.service()
        error = CodexError('original failure', code='handoff_changed')
        writers.terminate.side_effect = error
        service.on_event = Mock(side_effect=RuntimeError('subscriber failed'))
        with self.assertRaises(CodexError) as caught:
            service.handoff(TID, 'takeover', owner='phone', ticket='ticket', confirmed=True)
        self.assertIs(error, caught.exception)
        for target in (TID, OTHER):
            self.assertEqual('takeover_failed', service.observations_for(target)[('ownership', '')]['releaseState'])

    def test_handoff_logs_correlate_failure_without_sensitive_text(self):
        service, native, writers = self.service()
        writers.terminate.side_effect = CodexError('secret-native-text', code='handoff_changed')
        with patch('rivo_relay.codex.session_handoff.event') as log:
            with self.assertRaises(CodexError):
                service.handoff(TID, 'takeover', owner='secret-owner', ticket='ticket',
                                confirmed=True, request_id='a' * 32)
        records = log.call_args_list
        self.assertEqual('handoff_finished', records[-1].args[0])
        self.assertEqual('terminate', records[-1].kwargs['stage'])
        self.assertEqual('handoff_changed', records[-1].kwargs['error_code'])
        self.assertEqual('failed', records[-1].kwargs['outcome'])
        self.assertTrue(all(call.kwargs['request_id'] == 'a' * 32 for call in records))
        self.assertNotIn('secret-native-text', str(records))
        self.assertNotIn('secret-owner', str(records))
        self.assertNotIn('ticket', str(records))

    def test_takeover_acquires_before_restarting_shared_daemon(self):
        service, native, writers = self.service(restart=True)
        steps = []
        @contextmanager
        def prepare(thread_id):
            steps.append('prepare')
            def acquire(params):
                steps.append('acquire')
                return {'thread': {'id': thread_id}}
            yield acquire
        native.prepare_takeover = prepare
        writers.terminate.side_effect = lambda _: steps.append('terminate')
        original_start = native.start
        def start():
            steps.append('start')
            return original_start()
        native.start = start
        service.handoff(TID, 'takeover', owner='phone', ticket='ticket', confirmed=True)
        self.assertLess(steps.index('prepare'), steps.index('terminate'))
        self.assertLess(steps.index('terminate'), steps.index('acquire'))
        self.assertIn('start', steps[steps.index('acquire') + 1:])
        self.assertNotIn('thread/resume', [method for method, _ in native.calls])
        self.assertNotIn(('ownership', ''), service.observations_for(TID))

    def test_takeover_retires_old_state_before_new_requests_even_if_acquire_fails(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                service, native, writers = self.service(restart=True)
                unaffected = 'unaffected'
                for tid in (TID, OTHER, unaffected):
                    service.interactions.receive({'id': tid, 'method': 'item/tool/requestUserInput',
                                                  'params': {'threadId': tid, 'turnId': 'old'}})
                    service._active[tid] = 'old'
                    service._live[(tid, 'old')] = {'id': 'old', 'status': 'inProgress'}
                    service._settings[tid] = {'cwd': 'old'}
                    service._pending_terminal.add((tid, 'old'))
                @contextmanager
                def prepare(thread_id):
                    def acquire(params):
                        for tid in (TID, OTHER):
                            self.assertEqual([], service.interactions.list(tid))
                            self.assertNotIn(tid, service._active)
                            self.assertNotIn((tid, 'old'), service._live)
                            self.assertNotIn((tid, 'old'), service._pending_terminal)
                            self.assertNotIn(tid, service._settings)
                        if fail:
                            raise CodexError('acquisition failed')
                        service.interactions.receive({'id': 'new', 'method': 'item/tool/requestUserInput',
                                                      'params': {'threadId': TID, 'turnId': 'new'}})
                        return {'thread': {'id': thread_id}}
                    yield acquire
                native.prepare_takeover = prepare
                if fail:
                    with self.assertRaises(CodexError):
                        service.handoff(TID, 'takeover', owner='phone', ticket='ticket', confirmed=True)
                else:
                    service.handoff(TID, 'takeover', owner='phone', ticket='ticket', confirmed=True)
                    self.assertEqual(['new'], [r['id'] for r in service.interactions.list(TID)])
                self.assertEqual('old', service._active[unaffected])
                self.assertEqual(1, len(service.interactions.list(unaffected)))

    def test_failed_termination_does_not_discard_still_live_question(self):
        service, native, writers = self.service()
        service.interactions.receive({'id': 1, 'method': 'item/tool/requestUserInput',
                                      'params': {'threadId': TID}})
        writers.terminate.side_effect = CodexError('not terminated')
        with self.assertRaises(CodexError):
            service.handoff(TID, 'takeover', owner='phone', ticket='ticket', confirmed=True)
        self.assertEqual([1], [r['id'] for r in service.interactions.list(TID)])

    def test_missing_history_host_cache_can_request_live_handoff_preview(self):
        service, native, writers = self.service()
        service.native_journal.cached_host = Mock(return_value=None)
        runtime = service._thread_runtime(TID)
        self.assertFalse(runtime['handoffAvailable'])
        self.assertTrue(runtime['handoffCheckAvailable'])
        writers.verify_native_host.assert_not_called()
        connection, descriptor = service._handoff_connection(TID)
        self.assertIs(connection, native)
        writers.verify_native_host.assert_called_once()

    def test_failed_handoff_verification_expires_and_can_recover(self):
        service, native, writers = self.service()
        service.native_journal.cached_host = Mock(return_value=native.native_host_info())
        writers.verify_native_host.side_effect = [CodexError('temporarily unavailable'), None]
        with patch('rivo_relay.codex.sessions.time.monotonic', return_value=100):
            self.assertFalse(service._thread_runtime(TID)['handoffAvailable'])
        with patch('rivo_relay.codex.sessions.time.monotonic', return_value=106):
            self.assertTrue(service._thread_runtime(TID)['handoffAvailable'])
        self.assertEqual(2, writers.verify_native_host.call_count)

    def test_resume_released_shared_desktop_without_killing_or_starting_turn(self):
        service, native, writers = self.service()
        native.status = lambda: {'connected': True, 'runtime': 'desktop', 'desktopShared': True}
        service._observe(TID, 'ownership', '', {'released': True})
        preview = service.preview_handoff(TID, 'resume', 'phone')
        service.handoff(TID, 'resume', owner='phone', ticket=preview['ticket'])
        self.assertNotIn(('ownership', ''), service.observations_for(TID))
        self.assertIn(TID, service._joined)
        writers.terminate.assert_not_called()
        self.assertNotIn('turn/start', [m for m, _ in native.calls])
        with self.assertRaises(CodexError):
            service.handoff(TID, 'resume', owner='phone', ticket=preview['ticket'])

    def test_resume_failure_keeps_release_intent(self):
        service, native, writers = self.service()
        service._observe(TID, 'ownership', '', {'released': True})
        preview = service.preview_handoff(TID, 'resume', 'phone')
        original = native.request
        def request(method, params, **kwargs):
            if method == 'thread/resume':
                raise CodexError('already has an active writer', code='native_rejected')
            return original(method, params, **kwargs)
        native.request = request
        with self.assertRaises(CodexError):
            service.handoff(TID, 'resume', owner='phone', ticket=preview['ticket'])
        self.assertTrue(service.observations_for(TID)[('ownership', '')]['released'])
        self.assertTrue(service.observations_for(TID)[('ownership', '')]['externalWriter'])
        snapshot = service.get_session(TID)
        self.assertEqual('takeover', snapshot['control']['action'])
        self.assertFalse(snapshot['control']['canOperate'])
        writers.terminate.assert_not_called()

    def test_open_released_session_checks_owner_without_acquiring(self):
        for owner, expected in [('none', 'released'), ('external', 'external'), ('unknown', 'ownership_unverified')]:
            with self.subTest(owner=owner):
                service, native, writers = self.service()
                native.writer_owner = Mock(return_value=owner)
                service._observe(TID, 'ownership', '', {'released': True, 'releaseState': 'verified'})
                native.calls.clear()
                snapshot = service.get_session(TID)
                self.assertEqual(expected, snapshot['control']['state'])
                native.writer_owner.assert_called_once_with(TID)
                self.assertNotIn('thread/resume', [m for m, _ in native.calls])
                self.assertNotIn('turn/start', [m for m, _ in native.calls])
                writers.terminate.assert_not_called()

    def test_explicit_send_acquires_released_writer_then_starts_once(self):
        service, native, writers = self.service()
        service._observe(TID, 'ownership', '', {'released': True, 'releaseState': 'verified'})
        receipt = service.send(TID, 'hello', acquire_released=True)
        methods = [m for m, _ in native.calls]
        self.assertEqual('turn', receipt['turnId'])
        self.assertLess(methods.index('thread/resume'), methods.index('turn/start'))
        self.assertEqual(1, methods.count('turn/start'))
        self.assertNotIn(('ownership', ''), service.observations_for(TID))
        writers.terminate.assert_not_called()

    def test_send_conflict_preserves_release_and_never_starts_or_kills(self):
        service, native, writers = self.service()
        service._observe(TID, 'ownership', '', {'released': True, 'releaseState': 'verified'})
        original = native.request
        def request(method, params, **kwargs):
            if method == 'thread/resume':
                raise CodexError('already has an active writer', code='native_rejected')
            return original(method, params, **kwargs)
        native.request = request
        with self.assertRaises(CodexError):
            service.send(TID, 'hello', acquire_released=True)
        self.assertTrue(service.observations_for(TID)[('ownership', '')]['released'])
        self.assertEqual('external', service.get_session(TID)['control']['state'])
        self.assertNotIn('turn/start', [m for m, _ in native.calls])
        writers.terminate.assert_not_called()

    def test_background_send_cannot_reacquire_released_session(self):
        service, native, writers = self.service()
        service._observe(TID, 'ownership', '', {'released': True, 'releaseState': 'verified'})
        with self.assertRaises(CodexError) as caught:
            service.send(TID, 'hello')
        self.assertEqual('writer_released', caught.exception.code)
        self.assertIsNone(service.send_queued(TID, input_items=[{'type': 'text', 'text': 'queued'}]))
        self.assertNotIn('thread/resume', [m for m, _ in native.calls])
        self.assertNotIn('turn/start', [m for m, _ in native.calls])

    def test_resume_ticket_cannot_release_or_cross_owners(self):
        for action, owner in [('release', 'phone'), ('resume', 'other')]:
            service, native, writers = self.service()
            preview = service.preview_handoff(TID, 'resume', 'phone')
            with self.assertRaises(CodexError):
                service.handoff(TID, action, owner=owner, ticket=preview['ticket'])
            self.assertNotIn('thread/resume', [m for m, _ in native.calls])
            self.assertNotIn('thread/unsubscribe', [m for m, _ in native.calls])

    def test_kill_then_acquire_and_preserve_other_queue_pause(self):
        service, native, writers = self.service()
        steps = []
        original = native.request
        def request(method, params, **kwargs):
            steps.append(method)
            return original(method, params, **kwargs)
        native.request = request
        writers.terminate.side_effect = lambda snapshot: steps.append('kill')
        self.assertEqual({'threadId': TID}, service.handoff(TID, 'takeover', owner='phone', ticket='ticket', confirmed=True))
        self.assertLess(steps.index('kill'), steps.index('thread/resume'))
        self.assertNotIn(('ownership', ''), service.observations_for(TID))
        self.assertTrue(service.observations_for(OTHER)[('ownership', '')]['released'])
        self.assertEqual('takeover', service.observations_for(OTHER)[('ownership', '')]['releaseState'])
        self.assertEqual(TID, service.observations_for(OTHER)[('ownership', '')]['takeoverThreadId'])
        self.assertNotIn('turn/start', steps)

    def test_release_does_not_resume(self):
        service, native, writers = self.service()
        service._unmaterialized.update({TID, OTHER})
        service.handoff(TID, 'release', owner='phone', ticket='ticket', confirmed=True)
        self.assertFalse(service._unmaterialized)
        self.assertTrue(service.observations_for(TID)[('ownership', '')]['released'])
        self.assertNotIn('thread/resume', [m for m, _ in native.calls])

    def test_stale_confirmation_never_kills(self):
        service, native, writers = self.service()
        writers.consume.side_effect = CodexError('changed')
        with self.assertRaises(CodexError): service.handoff(TID, 'takeover', owner='phone', ticket='ticket')
        writers.terminate.assert_not_called()
        self.assertFalse(service.observations_for(TID))

    def test_kill_failure_never_resumes(self):
        service, native, writers = self.service()
        writers.terminate.side_effect = CodexError('still held')
        with self.assertRaises(CodexError): service.handoff(TID, 'takeover', owner='phone', ticket='ticket')
        self.assertNotIn('thread/resume', [m for m, _ in native.calls])

    def test_success_requires_verified_new_writer_pid(self):
        service, native, writers = self.service()
        writers.snapshot.return_value = {'holders': [{'pid': 999}]}
        with self.assertRaises(CodexError) as caught: service.handoff(TID, 'takeover', owner='phone', ticket='ticket')
        self.assertEqual('handoff_acquire_failed', caught.exception.code)
        self.assertTrue(service.observations_for(TID)[('ownership', '')]['released'])

    def test_shared_desktop_never_previews_or_kills_local_process(self):
        service, native, writers = self.service()
        native.status = lambda: {'connected': True, 'runtime': 'desktop', 'desktopShared': True}
        for call in (lambda: service.preview_handoff(TID, 'takeover', 'phone'),
                     lambda: service.handoff(TID, 'release', owner='phone', ticket='ticket')):
            with self.assertRaises(CodexError) as raised:
                call()
            self.assertEqual('handoff_desktop_shared', raised.exception.code)
        writers.preview.assert_not_called()
        writers.consume.assert_not_called()
        writers.terminate.assert_not_called()

    def test_changed_host_since_preview_cannot_consume_ticket_or_kill(self):
        service, native, writers = self.service()
        original = native.native_host_info
        native.native_host_info = lambda: {**original(), 'hostName': 'changed-native-host'}
        with self.assertRaises(CodexError) as raised:
            service.handoff(TID, 'takeover', owner='phone', ticket='ticket')
        self.assertEqual('handoff_host_changed', raised.exception.code)
        writers.consume.assert_not_called()
        writers.terminate.assert_not_called()

    def test_host_change_after_preflight_cannot_pause_queue_or_kill(self):
        service, native, writers = self.service()
        original = native.native_host_info()
        native.native_host_info = Mock(side_effect=[original, {**original, 'processStart': 'reused'}])
        with self.assertRaises(CodexError):
            service.handoff(TID, 'release', owner='phone', ticket='ticket', confirmed=True)
        writers.terminate.assert_not_called()
        self.assertFalse(service.observations_for(TID))

    def test_takeover_reconciles_history_after_kill_before_acquiring_new_writer(self):
        service, native, writers = self.service()
        def reconcile(*args, **kwargs):
            writers.terminate.assert_called_once()
            self.assertNotIn('thread/resume', [method for method, _ in native.calls])
            return NativeConvergenceResult('unavailable', 0, 1, error='repair failed without mutation')
        service.native_journal.ensure = reconcile
        with self.assertRaises(CodexError) as raised:
            service.handoff(TID, 'takeover', owner='phone', ticket='ticket')
        self.assertEqual('native_history_unavailable', raised.exception.code)
        self.assertTrue(service.observations_for(TID)[('ownership', '')]['released'])
        self.assertNotIn('thread/resume', [method for method, _ in native.calls])

    def test_joined_daemon_release_uses_process_preview_and_checks_writer_lock(self):
        service, native, writers = self.service()
        service._joined.add(TID)
        writers.preview.return_value = {'ticket': 'ticket', 'affectedThreadIds': [TID, OTHER],
            'processIds': [10], 'requiresConfirmation': False}
        preview = service.preview_handoff(TID, 'release', 'phone')
        self.assertEqual('writer-process', preview['releaseScope'])
        self.assertTrue(preview['requiresConfirmation'])
        self.assertEqual([TID, OTHER], preview['affectedThreadIds'])
        service.handoff(TID, 'release', owner='phone', ticket=preview['ticket'], confirmed=True)
        writers.terminate.assert_called_once()
        writers.busy.assert_any_call(TID)
        self.assertNotIn('thread/unsubscribe', [method for method, _ in native.calls])
        self.assertNotIn('thread/resume', [method for method, _ in native.calls])

    def test_release_interrupts_owned_turn_and_does_not_require_restart(self):
        service, native, writers = self.service(restart=True)
        service._joined.add(TID)
        service._active[TID] = 'active-turn'
        service.interactions.receive({'id': 7, 'method': 'item/tool/requestUserInput', 'params': {'threadId': TID}})
        service.interactions.receive({'id': 8, 'method': 'item/tool/requestUserInput', 'params': {'threadId': 'unrelated'}})
        writers.restart_command.side_effect = AssertionError('release must not require daemon restartability')
        def stop(snapshot):
            self.assertIn(('turn/interrupt', {'threadId': TID, 'turnId': 'active-turn'}), native.calls)
            with self.assertRaises(CodexError): service._resume(TID)
        writers.terminate.side_effect = stop
        result = service.handoff(TID, 'release', owner='phone', ticket='ticket', confirmed=True)
        self.assertTrue(result['released'])
        self.assertEqual('verified', service.observations_for(TID)[('ownership', '')]['releaseState'])
        self.assertEqual('verified', service.observations_for(OTHER)[('ownership', '')]['releaseState'])
        self.assertNotIn(TID, service._joined)
        self.assertFalse(service.interactions.list(TID))
        self.assertEqual(1, len(service.interactions.list('unrelated')))
        writers.restart.assert_not_called()

    def test_process_permission_denial_is_definitive_without_unpausing_queues(self):
        service, native, writers = self.service()
        writers.terminate.side_effect = PermissionError(1, 'denied')
        with self.assertRaises(CodexError) as caught:
            service.handoff(TID, 'release', owner='phone', ticket='ticket', confirmed=True)
        self.assertTrue(caught.exception.definite)
        self.assertEqual('handoff_release_failed', caught.exception.code)
        for target in (TID, OTHER):
            state = service.observations_for(target)[('ownership', '')]
            self.assertEqual('failed', state['releaseState'])
            self.assertTrue(state['released'])

    def test_release_failure_keeps_queue_fence_but_never_marks_verified(self):
        service, native, writers = self.service()
        writers.terminate.side_effect = CodexError('still held', code='writer_still_held')
        with self.assertRaises(CodexError):
            service.handoff(TID, 'release', owner='phone', ticket='ticket', confirmed=True)
        for target in (TID, OTHER):
            ownership = service.observations_for(target)[('ownership', '')]
            self.assertTrue(ownership['released'])
            self.assertEqual('failed', ownership['releaseState'])
            with self.assertRaises(CodexError): service._resume(target)

    def test_interrupt_failure_does_not_block_confirmed_release(self):
        service, native, writers = self.service()
        service._joined.add(TID)
        service._active[TID] = 'active-turn'
        original = native.request
        def request(method, params, **kwargs):
            if method == 'turn/interrupt': raise CodexError('timeout', request_sent=True)
            return original(method, params, **kwargs)
        native.request = request
        self.assertTrue(service.handoff(TID, 'release', owner='phone', ticket='ticket', confirmed=True)['released'])
        writers.terminate.assert_called_once()

    def test_process_release_requires_explicit_confirmation(self):
        service, native, writers = self.service()
        with self.assertRaises(CodexError) as caught:
            service.handoff(TID, 'release', owner='phone', ticket='ticket')
        self.assertEqual('handoff_confirmation_required', caught.exception.code)
        writers.terminate.assert_not_called()

    def test_release_cannot_succeed_when_writer_lock_remains(self):
        service, native, writers = self.service()
        service._unmaterialized.add(TID)
        writers.busy.return_value = True
        with self.assertRaises(CodexError) as caught:
            service.handoff(TID, 'release', owner='phone', ticket='ticket', confirmed=True)
        self.assertEqual('writer_still_held', caught.exception.code)
        self.assertIn(TID, service._unmaterialized)

    def test_shared_desktop_releases_owned_subscription_without_process_signals(self):
        service, native, writers = self.service()
        native.status = lambda: {'connected': True, 'runtime': 'desktop', 'desktopShared': True}
        service._joined.add(TID)
        preview = service.preview_handoff(TID, 'release', 'phone')
        self.assertEqual('relay-subscription', preview['releaseScope'])
        result = service.handoff(TID, 'release', owner='phone', ticket=preview['ticket'])
        self.assertEqual('relay-subscription', result['releaseScope'])
        self.assertIn(('thread/unsubscribe', {'threadId': TID}), native.calls)
        self.assertNotIn(TID, service._joined)
        self.assertTrue(service.observations_for(TID)[('ownership', '')]['released'])
        writers.terminate.assert_not_called()
        writers.preview.assert_not_called()

    def test_subscription_release_retires_update_blockers_without_stopping_external_work(self):
        service, native, writers = self.service()
        native.status = lambda: {'connected': True, 'runtime': 'desktop', 'desktopShared': True}
        service._joined.add(TID)
        service._unmaterialized.add(TID)
        service._active[TID] = 'old-turn'
        service._live[(TID, 'old-turn')] = {'id': 'old-turn', 'status': 'inProgress'}
        service._pending_terminal.add((TID, 'old-turn'))
        service.read_goal = Mock(return_value={'goal': None})
        preview = service.preview_handoff(TID, 'release', 'phone')
        service.handoff(TID, 'release', owner='phone', ticket=preview['ticket'])
        self.assertTrue(service.idle_for_update())
        self.assertNotIn(TID, service._unmaterialized)
        self.assertNotIn(TID, service._active)
        self.assertFalse(any(key[0] == TID for key in service._live))
        self.assertNotIn((TID, 'old-turn'), service._pending_terminal)
        self.assertFalse(any(method in {'turn/interrupt', 'thread/resume', 'thread/read'} for method, _ in native.calls))
        writers.terminate.assert_not_called()

    def test_uncertain_unsubscribe_keeps_update_fence(self):
        service, native, writers = self.service()
        native.status = lambda: {'connected': True, 'runtime': 'desktop', 'desktopShared': True}
        service._joined.add(TID)
        service._unmaterialized.add(TID)
        preview = service.preview_handoff(TID, 'release', 'phone')
        original = native.request
        def request(method, params, **kwargs):
            if method == 'thread/unsubscribe':
                raise CodexError('timeout', request_sent=True)
            return original(method, params, **kwargs)
        native.request = request
        with self.assertRaises(CodexError):
            service.handoff(TID, 'release', owner='phone', ticket=preview['ticket'])
        self.assertIn(TID, service._unmaterialized)
        self.assertIn(TID, service._joined)
        self.assertFalse(service.idle_for_update())
        writers.terminate.assert_not_called()

    def test_subscription_release_ticket_is_bound_to_writer_generation(self):
        service, native, writers = self.service()
        native.status = lambda: {'connected': True, 'runtime': 'desktop', 'desktopShared': True}
        service._joined.add(TID)
        preview = service.preview_handoff(TID, 'release', 'phone')
        native.generation = 'different-writer'
        with self.assertRaises(CodexError):
            service.handoff(TID, 'release', owner='phone', ticket=preview['ticket'])
        self.assertNotIn('thread/unsubscribe', [method for method, _ in native.calls])
        writers.terminate.assert_not_called()

    def test_uncertain_unsubscribe_keeps_release_intent_and_never_replays(self):
        service, native, writers = self.service()
        native.status = lambda: {'connected': True, 'runtime': 'desktop', 'desktopShared': True}
        service._joined.add(TID)
        preview = service.preview_handoff(TID, 'release', 'phone')
        native.request = Mock(side_effect=CodexError('disconnected after dispatch', request_sent=True))
        with self.assertRaises(CodexError):
            service.handoff(TID, 'release', owner='phone', ticket=preview['ticket'])
        self.assertTrue(service.observations_for(TID)[('ownership', '')]['released'])
        self.assertEqual(1, native.request.call_count)
        writers.terminate.assert_not_called()

class StdioHandoffTests(unittest.TestCase):
    def setUp(self):
        self.service, self.native, _ = HandoffTests().service()
        self.native.socket_path = None
        self.native.status = lambda: {'connected': True, 'runtimeId': 20,
                                     'runtime': 'relay-stdio-metadata', 'transport': 'stdio'}
        self.descriptor = {'generation': self.native.generation, 'pid': 20,
            'hostName': socket.gethostname(), 'platform': sys.platform, 'codexHome': '/fixture',
            'processStart': 'start', 'processStartMethod': 'ps-lstart',
            'executable': '/bin/codex', 'identityMethod': 'relay-owned-child'}
        self.native.native_host_info = lambda: copy.deepcopy(self.descriptor)
        self.manager = self.service.writers = WriterProcesses('/fixture')
        self.identity = {'pid': 20, 'start': 'start', 'command': 'codex app-server --stdio',
                         'executable': '/bin/codex'}
        self.manager.identity = Mock(return_value=self.identity)
        self.manager.run = Mock(return_value=str(os.getpid()))
        self.snapshot = {'threadId': TID, 'holders': [{**self.identity, 'pid': 10,
                         'threads': [TID, OTHER], 'children': []}]}
        self.manager.snapshot = Mock(side_effect=lambda _: copy.deepcopy(self.snapshot))
        self.manager.terminate = Mock()
        self.manager.restart = Mock()
        self.service.native_journal.cached_host = Mock(return_value=self.descriptor)

    def preview(self):
        return self.service.preview_handoff(TID, 'takeover', 'phone')

    def execute(self, preview, confirmed=True):
        return self.service.handoff(TID, 'takeover', owner='phone',
                                    ticket=preview['ticket'], confirmed=confirmed)

    def test_stdio_preview_and_confirmed_takeover_preserve_impact(self):
        self.assertTrue(self.service._thread_runtime(TID)['handoffAvailable'])
        preview = self.preview()
        self.assertEqual([10], preview['processIds'])
        self.assertEqual(sorted([TID, OTHER]), preview['affectedThreadIds'])
        self.assertTrue(preview['requiresConfirmation'])
        self.manager.terminate.assert_not_called()
        def terminate(snapshot):
            self.assertEqual(self.snapshot, snapshot)
            self.snapshot = {'threadId': TID, 'holders': [{**self.identity, 'threads': [TID], 'children': []}]}
        self.manager.terminate.side_effect = terminate
        self.assertEqual({'threadId': TID}, self.execute(preview))
        self.manager.terminate.assert_called_once()
        self.manager.restart.assert_not_called()
        self.assertNotIn(('ownership', ''), self.service.observations_for(TID))
        self.assertEqual('takeover', self.service.observations_for(OTHER)[('ownership', '')]['releaseState'])
        self.assertIn('thread/resume', [m for m, _ in self.native.calls])

    def test_stdio_shared_holder_still_requires_confirmation(self):
        with self.assertRaises(CodexError) as caught:
            self.execute(self.preview(), confirmed=False)
        self.assertEqual('handoff_confirmation_required', caught.exception.code)
        self.manager.terminate.assert_not_called()

    def test_stdio_holder_changes_reject_before_termination(self):
        for field, value in (('pid', 11), ('start', 'reused'), ('executable', '/bin/other'),
                             ('threads', [TID, OTHER, 'extra'])):
            with self.subTest(field=field):
                preview = self.preview()
                old = self.snapshot['holders'][0][field]
                self.snapshot['holders'][0][field] = value
                with self.assertRaises(CodexError):
                    self.execute(preview)
                self.snapshot['holders'][0][field] = old
        self.manager.terminate.assert_not_called()

    def test_stdio_parent_is_rechecked_at_execution(self):
        preview = self.preview()
        self.manager.run.return_value = '1'
        with self.assertRaises(CodexError) as caught:
            self.execute(preview)
        self.assertEqual('handoff_host_unverified', caught.exception.code)
        self.manager.terminate.assert_not_called()

    def test_stdio_rejects_unverified_or_changed_host(self):
        original = self.descriptor.copy()
        for changed in ({'identityMethod': 'remote'}, {'hostName': 'remote'},
                        {'codexHome': '/other'}, {'pid': 999}, {'processStart': 'reused'},
                        {'executable': '/bin/other'}):
            with self.subTest(changed=changed):
                self.descriptor = {**original, **changed}
                with self.assertRaises(CodexError):
                    self.preview()
        self.manager.terminate.assert_not_called()

    def test_stdio_rejects_pid_reuse_during_parent_check(self):
        self.manager.identity.side_effect = [self.identity, {**self.identity, 'start': 'reused'}]
        with self.assertRaises(CodexError):
            self.preview()
        self.manager.terminate.assert_not_called()

    def test_stdio_cannot_skip_codex_executable_validation(self):
        self.descriptor['executable'] = '/bin/other'
        self.manager.identity.return_value = {**self.identity, 'executable': '/bin/other'}
        with self.assertRaises(CodexError):
            self.preview()
        self.manager.terminate.assert_not_called()

    def test_missing_socket_without_child_proof_is_controlled_error(self):
        with self.assertRaises(CodexError) as caught:
            self.manager.verify_local_runtime(20, None)
        self.assertEqual('handoff_host_unverified', caught.exception.code)


class PreviewTests(unittest.TestCase):
    def test_verified_host_requires_local_home_identity_and_socket_before_inspection(self):
        manager = WriterProcesses('/fixture')
        descriptor = {'hostName': socket.gethostname(), 'platform': sys.platform, 'codexHome': '/fixture',
                      'pid': 123, 'processStart': 'start', 'processStartMethod': 'ps-lstart', 'executable': '/bin/codex'}
        manager.identity = Mock(return_value={'pid': 123, 'start': 'start', 'command': 'codex app-server', 'executable': '/bin/codex'})
        manager.verify_local_runtime = Mock()
        for changed in ({'hostName': 'remote-host'}, {'codexHome': '/another/home'}, {'processStart': 'reused-pid'}):
            with self.assertRaises(CodexError):
                manager.verify_native_host({**descriptor, **changed}, 123, '/fixture/socket')
        manager.verify_local_runtime.assert_not_called()
        manager.verify_native_host(descriptor, 123, '/fixture/socket')
        manager.verify_local_runtime.assert_called_once_with(123, '/fixture/socket')

    def manager(self):
        manager = WriterProcesses('/fixture')
        snapshot = {'threadId': TID, 'holders': [{'pid': 123, 'start': 'start', 'command': '/bin/codex app-server', 'executable': '/bin/codex', 'threads': [TID, OTHER], 'children': []}]}
        manager.snapshot = Mock(return_value=copy.deepcopy(snapshot))
        return manager, snapshot

    def test_multiple_codex_candidates_are_previewed_and_require_confirmation(self):
        manager = WriterProcesses('/fixture')
        manager.busy = Mock(return_value=True)
        manager.run = Mock(return_value='123\n456\n')
        manager.identity = lambda pid: {
            'pid': pid, 'start': 'start', 'command': 'codex app-server', 'executable': '/bin/codex'}
        manager.open_threads = Mock(return_value=[TID])
        manager.descendants = Mock(return_value=[])
        preview = manager.preview(TID, 'phone', 'takeover')
        self.assertEqual([123, 456], preview['processIds'])
        self.assertTrue(preview['requiresConfirmation'])
        with self.assertRaises(CodexError):
            manager.consume(TID, 'phone', 'takeover', preview['ticket'], False)
        preview = manager.preview(TID, 'phone', 'takeover')
        snapshot = manager.consume(TID, 'phone', 'takeover', preview['ticket'], True)
        self.assertEqual([123, 456], [h['pid'] for h in snapshot['holders']])

    def test_multiple_candidates_are_terminated_and_rechecked_individually(self):
        import signal
        for replaced in (False, True):
            manager, snapshot = self.manager()
            second = {**copy.deepcopy(snapshot['holders'][0]), 'pid': 456}
            snapshot['holders'].append(second)
            manager.snapshot.return_value = copy.deepcopy(snapshot)
            first_identity = {k: snapshot['holders'][0][k] for k in ('pid', 'start', 'command', 'executable')}
            second_identity = {k: second[k] for k in ('pid', 'start', 'command', 'executable')}
            if replaced:
                second_identity['start'] = 'reused'
            manager.identity = Mock(side_effect=[first_identity, None, None, second_identity, None, None])
            manager.busy = Mock(return_value=False)
            with patch('rivo_relay.codex.writers.os.kill') as kill:
                if replaced:
                    with self.assertRaises(CodexError):
                        manager.terminate(snapshot)
                else:
                    manager.terminate(snapshot)
            self.assertEqual([(123, signal.SIGTERM)] + ([] if replaced else [(456, signal.SIGTERM)]),
                             [call.args for call in kill.call_args_list])

    def test_non_codex_candidate_still_blocks_entire_preview(self):
        manager = WriterProcesses('/fixture')
        manager.busy = Mock(return_value=True)
        manager.run = Mock(return_value='123\n456\n')
        manager.identity = lambda pid: {
            'pid': pid, 'start': 'start', 'command': 'process',
            'executable': '/bin/codex' if pid == 123 else '/bin/other'}
        manager.open_threads = Mock(return_value=[TID])
        manager.descendants = Mock(return_value=[])
        with self.assertRaises(CodexError):
            manager.preview(TID, 'phone', 'takeover')
        self.assertFalse(manager._tickets)

    def test_takeover_allows_naturally_shrinking_scope(self):
        for exited in (False, True):
            manager, snapshot = self.manager()
            preview = manager.preview(TID, 'phone', 'takeover')
            current = copy.deepcopy(snapshot)
            if exited:
                current['holders'] = []
            else:
                current['holders'][0]['threads'] = [TID]
            manager.snapshot.return_value = current
            self.assertEqual(snapshot, manager.consume(
                TID, 'phone', 'takeover', preview['ticket'], True))

    def test_preview_has_impact_but_no_command_or_credentials(self):
        manager, snapshot = self.manager()
        preview = manager.preview(TID, 'phone', 'takeover')
        self.assertTrue(preview['requiresConfirmation'])
        self.assertEqual(sorted([TID, OTHER]), preview['affectedThreadIds'])
        self.assertNotIn('command', str(preview))
        self.assertEqual(snapshot, manager.consume(TID, 'phone', 'takeover', preview['ticket'], True))
        with self.assertRaises(CodexError): manager.consume(TID, 'phone', 'takeover', preview['ticket'], True)

    def test_confirmation_required_and_bound_to_owner_action_and_thread(self):
        for owner, action, thread, confirm in [('other', 'takeover', TID, True), ('phone', 'release', TID, True), ('phone', 'takeover', OTHER, True), ('phone', 'takeover', TID, False)]:
            manager, _ = self.manager()
            ticket = manager.preview(TID, 'phone', 'takeover')['ticket']
            with self.assertRaises(CodexError): manager.consume(thread, owner, action, ticket, confirm)

    def test_expired_or_changed_pid_or_added_thread_rejected(self):
        for changed in ['pid', 'threads', 'start']:
            manager, snapshot = self.manager()
            ticket = manager.preview(TID, 'phone', 'takeover')['ticket']
            snapshot['holders'][0][changed] = 999 if changed == 'pid' else ['extra'] if changed == 'threads' else 'new'
            manager.snapshot.return_value = snapshot
            with self.assertRaises(CodexError): manager.consume(TID, 'phone', 'takeover', ticket, True)
        manager, _ = self.manager()
        manager.clock = lambda: 0
        ticket = manager.preview(TID, 'phone', 'takeover')['ticket']
        manager.clock = lambda: 121
        with self.assertRaises(CodexError): manager.consume(TID, 'phone', 'takeover', ticket, True)

    def test_exited_children_do_not_invalidate_preview_but_new_children_do(self):
        for added in (False, True):
            manager, snapshot = self.manager()
            child = {'pid': 456, 'start': 'start', 'command': 'tool', 'executable': '/tool'}
            snapshot['holders'][0]['children'] = [child]
            manager.snapshot.return_value = copy.deepcopy(snapshot)
            ticket = manager.preview(TID, 'phone', 'release')['ticket']
            snapshot['holders'][0]['children'] = [{**child, 'pid': 789}] if added else []
            manager.snapshot.return_value = snapshot
            if added:
                with self.assertRaises(CodexError): manager.consume(TID, 'phone', 'release', ticket, True)
            else:
                self.assertEqual(123, manager.consume(TID, 'phone', 'release', ticket, True)['holders'][0]['pid'])

    def test_surviving_previewed_child_is_stopped_after_parent_exits(self):
        manager, snapshot = self.manager()
        child = {'pid': 456, 'start': 'start', 'command': 'tool', 'executable': '/tool'}
        snapshot['holders'][0]['children'] = [child]
        manager.snapshot.return_value = {'threadId': TID, 'holders': []}
        manager.identity = Mock(return_value=child)
        manager.busy = Mock(return_value=False)
        with patch('rivo_relay.codex.writers.os.kill') as kill:
            manager.terminate(snapshot)
        import signal
        kill.assert_called_once_with(456, signal.SIGKILL)

    def test_already_released_lock_completes_without_signals(self):
        manager, snapshot = self.manager()
        ticket = manager.preview(TID, 'phone', 'release')['ticket']
        manager.snapshot.return_value = {'threadId': TID, 'holders': []}
        current = manager.consume(TID, 'phone', 'release', ticket, True)
        manager.busy = Mock(return_value=False)
        with patch('rivo_relay.codex.writers.os.kill') as kill:
            manager.terminate(current)
        kill.assert_not_called()

    def test_restart_rejects_arbitrary_command_or_different_socket(self):
        manager, snapshot = self.manager()
        self.assertIsNone(manager.restart_command(snapshot, 999, '/fixture/native.sock'))
        with self.assertRaises(CodexError): manager.restart_command(snapshot, 123, '/fixture/native.sock')
        snapshot['holders'][0]['command'] += ' --listen unix:///wrong.sock'
        with self.assertRaises(CodexError): manager.restart_command(snapshot, 123, '/fixture/native.sock')

    def test_restart_resolves_bare_argv_from_verified_executable(self):
        manager, snapshot = self.manager()
        snapshot['holders'][0]['command'] = 'codex -c features.code_mode_host=true app-server --listen unix://'
        args = manager.restart_command(snapshot, 123, '/fixture/app-server-control/app-server-control.sock')
        self.assertEqual(['/bin/codex', '-c', 'features.code_mode_host=true', 'app-server', '--listen', 'unix://'], args)
        for command in ('other app-server --listen unix://', './codex app-server --listen unix://'):
            snapshot['holders'][0]['command'] = command
            with self.assertRaises(CodexError):
                manager.restart_command(snapshot, 123, '/fixture/app-server-control/app-server-control.sock')

    def test_reused_pid_never_escalated_to_sigkill(self):
        manager, snapshot = self.manager()
        manager.identity = Mock(return_value=None)
        manager.busy = Mock(return_value=False)
        with patch('rivo_relay.codex.writers.os.kill') as kill:
            manager.terminate(snapshot)
        kill.assert_not_called()

class RealProcessTests(unittest.TestCase):
    def test_real_file_lock_and_child_process_are_released(self):
        import os
        import signal
        import subprocess
        import sys
        import tempfile
        import time
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)/'thread-writer-locks'
            directory.mkdir()
            lock = directory/(TID+'.lock')
            child_code = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
            script = "import fcntl,subprocess,sys,time; f=open(sys.argv[1],'w'); fcntl.flock(f,fcntl.LOCK_EX); c=subprocess.Popen([sys.executable,'-c',sys.argv[2]]); print(c.pid,flush=True); time.sleep(60)"
            process = subprocess.Popen([sys.executable,'-c',script,str(lock),child_code],stdout=subprocess.PIPE,text=True,start_new_session=True)
            child = int(process.stdout.readline())
            manager = WriterProcesses(root)
            # Only the known fixture executable is accepted in this test.
            manager.validate_executable = lambda identity: self.assertEqual(process.pid, identity['pid'])
            try:
                self.assertTrue(manager.busy(TID))
                preview = manager.preview(TID, 'test', 'release')
                self.assertEqual([process.pid], preview['processIds'])
                self.assertEqual(1, preview['childProcessCount'])
                snapshot = manager.consume(TID, 'test', 'release', preview['ticket'], False)
                manager.terminate(snapshot)
                process.wait(timeout=3)
                self.assertFalse(manager.busy(TID))
                deadline = time.monotonic()+3
                while time.monotonic()<deadline:
                    state=subprocess.run(['ps','-p',str(child),'-o','stat='],text=True,capture_output=True).stdout.strip()
                    if not state or state.startswith('Z'): break
                    time.sleep(.05)
                self.assertTrue(not state or state.startswith('Z'), state)
            finally:
                for pid in (child, process.pid):
                    try: os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError: pass
                process.wait(timeout=3)
                process.stdout.close()
