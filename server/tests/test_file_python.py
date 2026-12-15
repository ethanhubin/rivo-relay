import unittest
from types import SimpleNamespace
from unittest.mock import patch
from rivo_relay.codex.files import _command
from rivo_relay.codex.connection import CodexError
from rivo_relay.read_budget import read_budget, ReadStopped

class PythonSelectionTests(unittest.TestCase):
    def test_fallback_cache_and_reconnect(self):
        c = SimpleNamespace(generation='a')
        calls = []
        def run(connection, params, **kwargs):
            command = params['command']; calls.append(command)
            if command[-1] == 'print("rivo-python-ok")':
                return {'exitCode': 0, 'stdout': 'rivo-python-ok\n'} if command[0] == '/opt/homebrew/bin/python3' else {'exitCode': 69, 'stderr': 'Xcode license'}
            return {'exitCode': 0, 'stdout': 'image bytes'}
        with patch('rivo_relay.codex.files.node_command', side_effect=run):
            self.assertEqual(_command(c, ['python3', '-c', 'read'], '/tmp'), 'image bytes')
            count = len(calls)
            _command(c, ['python3', '-c', 'read'], '/tmp')
            self.assertEqual(len(calls), count + 1)
            self.assertEqual(calls[-1][0], '/opt/homebrew/bin/python3')
            c.generation = 'b'
            _command(c, ['python3', '-c', 'read'], '/tmp')
            self.assertGreater(len(calls), count + 2)

    def test_real_failure_survives(self):
        with patch('rivo_relay.codex.files.node_command', return_value={'exitCode': 7, 'stderr': 'actual read failure'}):
            with self.assertRaisesRegex(CodexError, 'exit=7.*actual read failure'):
                _command(SimpleNamespace(), ['/bin/sh', '-c', 'exit 7'], '/tmp')

    def test_no_interpreter_reports_probe_error(self):
        with patch('rivo_relay.codex.files.node_command', return_value={'exitCode': 69, 'stderr': 'Xcode license'}):
            with self.assertRaisesRegex(CodexError, 'Xcode license') as failure:
                _command(SimpleNamespace(), ['python3', '-c', 'read'], '/tmp')
            self.assertEqual('file_reader_unavailable', failure.exception.code)

    def test_transport_error_does_not_trigger_more_probes(self):
        error = CodexError('timeout', code='native_timeout')
        with patch('rivo_relay.codex.files.node_command', side_effect=error) as run:
            with self.assertRaises(CodexError) as failure:
                _command(SimpleNamespace(), ['python3', '-c', 'read'], '/tmp')
            self.assertIs(error, failure.exception)
            self.assertEqual(1, run.call_count)

    def test_probe_and_command_share_remaining_time(self):
        now = [0.]
        def run(connection, params, timeout):
            self.assertEqual(timeout, 8 - now[0])
            self.assertEqual(params['timeoutMs'], timeout * 1000)
            now[0] += 3
            return {'exitCode': 0, 'stdout': 'rivo-python-ok'}
        with patch('rivo_relay.read_budget.time.monotonic', side_effect=lambda: now[0]), \
                patch('rivo_relay.codex.files.node_command', side_effect=run) as command:
            with self.assertRaises(ReadStopped), read_budget(seconds=8):
                _command(SimpleNamespace(), ['python3', '-c', 'read'], '/tmp')
                now[0] = 9.
                _command(SimpleNamespace(), ['python3', '-c', 'read'], '/tmp')
            self.assertEqual(2, command.call_count)
