"""Bash input compatibility must preserve the worker's execution bounds."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from popot_agents import tools
from popot_agents.runtime_config import RUNTIME


class BashToolTests(unittest.TestCase):
    def test_requested_timeout_cannot_extend_runtime_or_caller_deadline(self):
        hard_limit = RUNTIME['timeouts']['tool_command_seconds']
        for requested, caller, expected in ((50, 20, .05), ('120000', 900, min(120, hard_limit)),
                ('300000', 900, min(300, hard_limit)), (10**9, 500, min(500, hard_limit)),
                (50, .01, .01), (250, None, min(.25, hard_limit)), (None, 20, min(20, hard_limit))):
            with self.subTest(requested=requested, caller=caller), \
                    patch.object(tools, '_run_command', return_value='exit_code=0\nverified') as run:
                args = {'command': 'printf verified'}
                if requested is not None:
                    args['timeout_ms'] = requested
                result = tools.execute_tool('bash', args, ['bash'], timeout_seconds=caller)
                self.assertEqual(result, 'exit_code=0\nverified')
                self.assertAlmostEqual(run.call_args.kwargs['timeout'], expected)
                self.assertTrue(run.call_args.kwargs['save_output'])

    def test_invalid_timeout_never_starts_a_command(self):
        for value in (None, True, False, 0, -1, .5, '0', '-1', '1.5', 'nan', '9' * 13, [], {}):
            with self.subTest(value=value), patch.object(tools, '_run_command') as run:
                with self.assertRaisesRegex(tools.ToolInputError, 'timeout_ms.*positive integer'):
                    tools.execute_tool('bash', {'command': 'pwd', 'timeout_ms': value}, ['bash'])
                run.assert_not_called()

    def test_invalid_arguments_report_the_actual_correction(self):
        for args, diagnostic in (({}, 'command.*string'), ({'command': []}, 'command.*string'),
                ({'command': 'pwd', 'timeout': 30}, 'unexpected.*timeout'),
                ({'command': 'x' * 4001}, '4001.*4000')):
            with self.subTest(args_keys=list(args)), patch.object(tools, '_run_command') as run:
                with self.assertRaisesRegex(tools.ToolInputError, diagnostic):
                    tools.execute_tool('bash', args, ['bash'])
                run.assert_not_called()

    def test_optional_timeout_is_declared_without_expanding_other_arguments(self):
        schema = tools.TOOL_SCHEMAS['bash']['function']['parameters']
        self.assertEqual(schema['required'], ['command'])
        self.assertFalse(schema['additionalProperties'])
        self.assertEqual(schema['properties']['timeout_ms']['type'], 'integer')
        self.assertEqual(schema['properties']['timeout_ms']['minimum'], 1)

    def test_bash_executes_in_the_requested_workspace_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            checkout = root / 'checkout with spaces'
            checkout.mkdir()
            if os.geteuid() == 0:
                os.chown(root, 10001, 10001)
                os.chown(checkout, 10001, 10001)
            with patch.object(tools, 'WORKSPACE_ROOT', root):
                for key in ('directory', 'workdir'):
                    output = tools.execute_tool('bash', {'command': 'pwd -P', key: checkout.name}, ['bash'])
                    self.assertEqual(output.splitlines()[1], str(checkout))

    def test_bad_working_directory_never_starts_a_command(self):
        with patch.object(tools, '_run_command') as run:
            for args in ({'workdir': '..'}, {'directory': 'missing-checkout'},
                         {'directory': '.', 'workdir': 'elsewhere'}):
                with self.assertRaisesRegex(tools.ToolInputError, 'workspace|directory'):
                    tools.execute_tool('bash', {'command': 'pwd', **args}, ['bash'])
            run.assert_not_called()

    def test_check_receipt_keeps_the_request_directory(self):
        from popot_agents.work_evidence import observe_tool_result
        sha = 'a' * 40
        command = 'git rev-parse HEAD && python -m pytest -q'
        output = f'exit_code=0\n{sha}\n12 passed\n'
        root = observe_tool_result('bash', {'command': command}, output, 'root')
        scoped = observe_tool_result('bash', {'command': command, 'directory': 'other checkout'}, output, 'scoped')
        self.assertEqual(root['revision'], scoped['revision'])
        self.assertNotEqual(root['commandSha256'], scoped['commandSha256'])
        self.assertTrue(scoped['command'].startswith("cd -- 'other checkout' && "))

    def test_short_timeout_kills_the_process_and_retains_partial_output(self):
        hard_limit = RUNTIME['timeouts']['tool_command_seconds']
        for requested, caller, hard in ((50, 20, hard_limit), ('300000', .05, hard_limit),
                                        ('300000', 20, .05)):
            with self.subTest(requested=requested, caller=caller, hard=hard), \
                    tempfile.TemporaryDirectory() as directory, \
                    patch.object(tools, 'WORKSPACE_ROOT', Path(directory)), \
                    patch.dict(RUNTIME['timeouts'], {'tool_command_seconds': hard}), \
                    patch.object(tools.os, 'killpg', wraps=os.killpg) as kill:
                if os.geteuid() == 0:
                    os.chown(directory, 10001, 10001)
                started = time.monotonic()
                with self.assertRaisesRegex(tools.ToolExecutionError, 'command timed out') as caught:
                    tools.execute_tool('bash', {'command': 'printf started; exec sleep 10',
                        'timeout_ms': requested}, ['bash'], timeout_seconds=caller)
                self.assertLess(time.monotonic() - started, 2)
                kill.assert_called_once()
                self.assertIn('started', str(caught.exception))
                self.assertIn('Full output: .tool-results/', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
