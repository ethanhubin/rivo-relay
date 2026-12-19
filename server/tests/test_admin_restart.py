"""Local TLS gateway and real loopback Relay, with an isolated native stub."""
import asyncio
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from relay_test_support.gateway import GatewayFixture
from relay_test_support.http import RelayHTTPFixture
from rivo_relay.gateway.config import decode_key, issue_key, save_private
from rivo_relay.gateway.connector import Connector


class ManagedRelay(RelayHTTPFixture):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, RIVO_MANAGED_NODE='1', RIVO_UPDATE_TOKEN='agent-token',
                         RIVO_RELEASE_CODE='165')
        env.start()
        self.addCleanup(env.stop)
        self.native.update_blocker = Mock(return_value=None)
        self.agent_status()
        self.command = {'nodeId': self.config.node_id, 'instance': self.app.restart_instance,
                        'expires': int(time.time()) + 9, 'restart': 'a' * 32}

    def agent_status(self, **changes):
        save_private(self.config.workspace / 'auto-update/status.json',
                     dict({'updatedAt': time.time(), 'phase': 'idle', 'activeCode': 165, 'latestCode': 165},
                          **changes))

    def restart(self, **changes):
        return self.request('POST', '/internal/restart', dict(self.command, **changes), token='agent-token')[:2]


class RestartGateTests(ManagedRelay, unittest.TestCase):
    def test_wrong_target_expiry_and_update_never_stop(self):
        self.assertEqual(403, self.request('POST', '/internal/restart', self.command, token=self.token)[0])
        for change in ({'instance': 'b'*32}, {'nodeId': 'other'}, {'expires': 0}, {'expires': time.time()+100}):
            self.assertEqual((409, {'result': 'stale_command'}), self.restart(**change))
        with patch.dict(os.environ, RIVO_MANAGED_NODE='0'):
            self.assertNotIn('restartInstance', self.request('GET', '/internal/monitor')[1])
            self.assertEqual(409, self.restart()[0])
        for change in ({'phase': 'trial'}, {'updatedAt': 1}, {'latestCode': 166}):
            self.agent_status(**change)
            self.assertEqual((409, {'result': 'update_in_progress'}), self.restart())
        self.native.update_blocker.assert_not_called()
        self.assertTrue(self.thread.is_alive())

    def test_busy_or_unverifiable_never_stops_and_does_not_queue(self):
        for reason in ('native_running', 'native_waiting_user', 'native_state_unknown', 'native_check_timeout'):
            self.native.update_blocker.return_value = reason
            self.assertEqual((409, {'result': reason}), self.restart())
        self.native.update_blocker.side_effect = TimeoutError()
        self.assertEqual((409, {'result': 'native_state_unknown'}), self.restart())
        self.native.update_blocker.side_effect = None
        self.native.update_blocker.return_value = None
        self.assertTrue(self.app.update_gate.enter())
        try:
            self.assertEqual((409, {'result': 'active_requests'}), self.restart())
        finally:
            self.app.update_gate.leave()
        with self.app.db.transaction() as db:
            db.execute("""INSERT INTO queued_tasks(id,connection_id,thread_id,payload_json,status,position,created_at)
                       SELECT 'q',id,'t','{}','waiting',1,1 FROM connections""")
        self.assertEqual((409, {'result': 'queue_pending_or_unknown'}), self.restart())
        with self.app.db.transaction() as db:
            db.execute("UPDATE queued_tasks SET status='done'")
            db.execute("""INSERT INTO submissions(id,connection_id,operation,target_json,payload_hash,status,created_at,updated_at)
                       SELECT 's',id,'op','{}','hash','unknown',1,1 FROM connections""")
        self.assertEqual((409, {'result': 'submission_pending_or_unknown'}), self.restart())
        self.assertEqual(200, self.request('GET', '/v1/node', token=self.token)[0])

    def test_existing_lease_is_not_reused(self):
        gate = self.app.update_gate
        self.assertTrue(gate.acquire(self.app))
        lease = gate.lease
        self.assertEqual((409, {'result': 'node_busy'}), self.restart())
        self.assertEqual(lease, gate.lease)
        self.assertTrue(self.thread.is_alive())

    def test_admission_frozen_during_native_check_and_update_rechecked(self):
        entered, release = threading.Event(), threading.Event()
        def checking():
            entered.set()
            release.wait(3)
        self.native.update_blocker.side_effect = checking
        results = []
        worker = threading.Thread(target=lambda: results.append(self.restart()))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(503, self.request('GET', '/v1/node', token=self.token)[0])
            self.assertEqual(409, self.restart()[0])
            self.agent_status(phase='checking')
        finally:
            release.set()
            worker.join(3)
        self.assertEqual([(409, {'result': 'update_in_progress'})], results)
        self.assertEqual(200, self.request('GET', '/v1/node', token=self.token)[0])


class RestartIntegrationTests(ManagedRelay, GatewayFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.slot_key = decode_key(issue_key(self.directory, self.key['pin'], self.base))
        self.slot = self.slot_key['slot']
        self.endpoint = self.base + '/admin/restart/' + self.slot
        self.headers = {'Authorization': 'Bearer ' + 'r'*64, 'If-Match': '"' + self.app.restart_instance + '"'}
        (self.directory / 'monitor-token').write_text('m'*64)
        (self.directory / 'restart-token').write_text('r'*64)
        await self.connect_target()

    async def connect_target(self):
        self.target = Connector(self.base, self.slot_key, self.port)
        self.target_task = asyncio.create_task(self.target.run())
        async with asyncio.timeout(5):
            while self.gateway.reports.get(self.slot, ({},))[0].get('restartInstance') != self.app.restart_instance:
                await asyncio.sleep(.02)

    async def disconnect_target(self):
        self.target_task.cancel()
        await asyncio.gather(self.target_task, return_exceptions=True)
        async with asyncio.timeout(3):
            while self.slot in self.gateway.nodes:
                await asyncio.sleep(.01)

    async def asyncTearDown(self):
        await self.disconnect_target()
        await super().asyncTearDown()

    async def test_admin_only_single_slot_and_busy_rejection(self):
        for token in ('', self.token, self.slot_key['secret'], 'm'*64):
            async with self.client.post(self.endpoint, headers={'Authorization': 'Bearer ' + token}) as response:
                self.assertEqual(403, response.status)
        async with self.client.post(self.endpoint, headers={**self.headers, 'If-Match': '"old"'}) as response:
            self.assertEqual(412, response.status)
        async with self.client.post(self.base + '/relay/' + self.slot + '/internal/restart') as response:
            self.assertEqual(404, response.status)
        self.native.update_blocker.assert_not_called()
        self.native.update_blocker.return_value = 'native_running'
        async with self.client.post(self.endpoint, headers=self.headers) as response:
            self.assertEqual(409, response.status)
            self.assertEqual({'result': 'native_running'}, await response.json())
        self.native.update_blocker.assert_called_once()
        self.assertTrue(self.thread.is_alive())
        await self.disconnect_target()
        async with self.client.post(self.endpoint, headers=self.headers) as response:
            self.assertEqual({'result': 'offline_or_stale'}, await response.json())

    async def test_stale_reports_old_nodes_and_concurrent_restarts_are_rejected(self):
        report, at = self.gateway.reports[self.slot]
        for candidate, stamp, expected in (
                (report, at-60, 'offline_or_stale'),
                ({k: v for k, v in report.items() if k != 'restartInstance'}, at, 'unsupported'),
                ({**report, 'nativeConnected': False}, at, 'native_state_unknown')):
            self.gateway.reports[self.slot] = (candidate, stamp)
            async with self.client.post(self.endpoint, headers=self.headers) as response:
                self.assertEqual({'result': expected}, await response.json())
        self.gateway.reports[self.slot] = (report, at)
        entered, release = threading.Event(), threading.Event()
        def busy():
            entered.set()
            release.wait(3)
            return 'native_running'

        self.native.update_blocker.side_effect = busy
        first = asyncio.create_task(self.client.post(self.endpoint, headers=self.headers))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            async with self.client.post(self.endpoint, headers=self.headers) as response:
                self.assertEqual({'result': 'already_pending'}, await response.json())
        finally:
            release.set()
        async with await first as response:
            self.assertEqual({'result': 'native_running'}, await response.json())
        self.native.update_blocker.assert_called_once()
        self.assertFalse(self.gateway.restarts)

    async def test_blockers_cli_is_passive_and_uses_only_monitor_token(self):
        await self.disconnect_target()
        with self.app.db.transaction() as db:
            db.execute("""INSERT INTO queued_tasks(id,connection_id,thread_id,payload_json,status,position,created_at)
                       SELECT 'q',id,'held-thread','{"text":"private-message"}','running',1,1 FROM connections""")
        self.assertFalse(self.app.update_gate.acquire(self.app))
        await self.connect_target()
        script = Path(__file__).resolve().parents[2] / 'scripts/fleet-status.py'
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(script), '--url', self.base, '--token-file', str(self.directory / 'monitor-token'),
            '--ca-file', str(self.directory / 'server.pem'), '--blockers', self.slot,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        stdout, stderr = await asyncio.wait_for(process.communicate(), 8)
        self.assertEqual(0, process.returncode, stderr.decode())
        self.assertIn('held-thread', stdout.decode())
        self.assertIn('queue_running', stdout.decode())
        self.assertNotIn('private-message', stdout.decode())
        self.assertFalse(self.gateway.restarts)
        self.native.update_blocker.assert_not_called()
        self.assertTrue(self.thread.is_alive())

    async def test_cli_waits_for_new_healthy_instance_and_old_command_cannot_replay(self):
        script = Path(__file__).resolve().parents[2] / 'scripts/fleet-status.py'
        other = self.gateway.nodes[self.key['slot']]
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(script), '--url', self.base, '--token-file', str(self.directory / 'monitor-token'),
            '--restart-token-file', str(self.directory / 'restart-token'), '--ca-file', str(self.directory / 'server.pem'),
            '--restart', self.slot, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            line = await asyncio.wait_for(process.stdout.readline(), 8)
            self.assertIn('已接受', line.decode())
            await asyncio.to_thread(self.thread.join, 2)
            self.assertFalse(self.thread.is_alive())
            self.assertFalse(self.app.update_gate.enter())
            self.assertIsNone(process.returncode)
            # Simulate the existing supervisor bringing up the same workspace.
            await self.disconnect_target()
            self._stop()
            self._start()
            await self.connect_target()
            stdout, stderr = await asyncio.wait_for(process.communicate(), 8)
            self.assertEqual(0, process.returncode, stderr.decode())
            self.assertIn('已确认新实例', stdout.decode())
            self.assertNotIn('r'*64, str(stdout + stderr))
            self.assertIs(other, self.gateway.nodes[self.key['slot']])
            self.assertEqual(200, self.request('GET', '/v1/node', token=self.token)[0])
            async with self.client.post(self.endpoint, headers=self.headers) as response:
                self.assertEqual(412, response.status)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
