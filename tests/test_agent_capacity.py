import asyncio
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.request import Request

from popot_agents import tools
from popot_agents.orchestrator.main import load_agents, load_roles
from popot_agents.runtime_config import RUNTIME
from popot_agents.worker import mcp_client
from popot_agents.worker.model_transport import _model_request
from popot_agents.worker.session_worker import Conversation
from ax_local.config import AX_CONFIG
from ax_local.api.ax_runner import AxChat
from ax_local.api.delegation import DelegationService

ROOT = Path(__file__).resolve().parents[1]


class AgentCapacityTests(unittest.TestCase):
    def test_saved_output_reader_explains_child_scope_without_opening_files(self):
        path = '.tool-results/' + 'a' * 32 + '.txt'
        with patch('popot_agents.tools._file_action') as action:
            with self.assertRaises(tools.ToolInputError) as caught:
                tools.execute_tool('read_tool_output', {'path': path, 'session_id': 'b' * 16},
                                   ['read_tool_output'])
        action.assert_not_called()
        self.assertIn('current worker', str(caught.exception))
        self.assertIn('read_child_artifact', str(caught.exception))

    def test_disabled_model_retries_do_not_repeat_the_gateway_fallback_chain(self):
        cap = RUNTIME['timeouts']['model_request_seconds']
        for remaining, expected in ((500, 500), (cap + 100, cap)):
            with self.subTest(remaining=remaining):
                timeouts = []
                def respond(call, timeout):
                    timeouts.append(timeout)
                    if len(timeouts) == 1:
                        raise TimeoutError()
                    return io.BytesIO(b'{"choices": []}')
                with patch.dict(RUNTIME['model'], {'request_retries': 0}), \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
                    with self.assertRaisesRegex(RuntimeError, 'model request timed out'):
                        _model_request(Request('http://model.invalid'), round_number=1, messages=[], schemas=[],
                                       remaining_seconds=lambda: remaining)
                self.assertEqual(timeouts, [expected])

    def test_large_mcp_output_is_preserved_and_can_be_read_past_preview(self):
        prefix = 'начало\n' + 'x' * tools.MAX_TOOL_OUTPUT
        content = prefix + '\nimportant finding at the end; continue with read_file '
        class Client:
            def __init__(self, *_): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *_): pass
            async def call_tool(self, *args, **kwargs):
                return SimpleNamespace(content=[SimpleNamespace(type='text', text=content)], is_error=False)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(tools, 'WORKSPACE_ROOT', Path(directory)), \
             patch.dict(sys.modules, {'mcp': SimpleNamespace(Client=Client)}):
            preview = asyncio.run(mcp_client._call_one({}, 'get_diff', {}))
            match = re.search(r'Full output: (\.tool-results/[a-f0-9]+\.txt)', preview)
            self.assertIsNotNone(match, preview[-200:])
            path = match.group(1)
            self.assertEqual((Path(directory) / path).read_text(), content)
            page = tools.execute_tool('read_tool_output',
                                      {'path': path, 'offset': len(prefix), 'limit': 100}, ['read_tool_output'])
            self.assertEqual(page, content[len(prefix):])
            self.assertLess(len(preview), tools.MAX_TOOL_OUTPUT + 500)

    def test_saved_output_paths_are_checked_as_workspace_user(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(tools, 'WORKSPACE_ROOT', Path(directory)):
            preview = tools.preserve_tool_output('x' * tools.MAX_TOOL_OUTPUT + 'TAIL')
            path = re.search(r'Full output: (.+)', preview).group(1)
            # AX root cannot inspect UID 10001's private artifact directory.
            # Validation must run inside the file worker under that same UID.
            with patch.object(tools, 'workspace_path', side_effect=PermissionError()), \
                 patch.object(Path, 'is_symlink', side_effect=PermissionError()):
                self.assertEqual(tools.execute_tool('read_tool_output',
                    {'path': path, 'offset': tools.MAX_TOOL_OUTPUT}, ['read_tool_output']), 'TAIL')

    def test_missing_saved_output_explains_workspace_scope(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(tools, 'WORKSPACE_ROOT', Path(directory)):
            path = '.tool-results/' + 'a' * 32 + '.txt'
            with self.assertRaises(tools.ToolExecutionError) as caught:
                tools.execute_tool('read_tool_output', {'path': path}, ['read_tool_output'])
        self.assertIn('unavailable in this workspace', str(caught.exception))
        self.assertNotIn(directory, str(caught.exception))

    def test_saved_output_reader_rejects_symlinked_file_or_directory(self):
        for directory_link in (False, True):
            with self.subTest(directory_link=directory_link), tempfile.TemporaryDirectory() as directory, \
                 patch.object(tools, 'WORKSPACE_ROOT', Path(directory)):
                root = Path(directory)
                artifacts = root / '.tool-results'
                if directory_link:
                    (root / 'other').mkdir()
                    artifacts.symlink_to(root / 'other', target_is_directory=True)
                    (root / 'other' / ('a' * 32 + '.txt')).write_text('private')
                else:
                    artifacts.mkdir()
                    (root / 'other.txt').write_text('private')
                    (artifacts / ('a' * 32 + '.txt')).symlink_to(root / 'other.txt')
                with self.assertRaises((tools.ToolInputError, tools.ToolExecutionError)):
                    tools.execute_tool('read_tool_output',
                        {'path': '.tool-results/' + 'a' * 32 + '.txt'}, ['read_tool_output'])

    def test_file_paging_does_not_split_unicode_or_lose_tail(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(tools, 'WORKSPACE_ROOT', Path(directory)):
            (Path(directory) / 'text.txt').write_text('абвгдежз')
            first = tools.execute_tool('read_file', {'path': 'text.txt', 'offset': 2, 'limit': 3}, ['read_file'])
            self.assertTrue(first.startswith('вгд'))
            self.assertIn('offset=5', first)
            self.assertEqual(tools.execute_tool('read_file', {'path': 'text.txt', 'offset': 5, 'limit': 3}, ['read_file']), 'ежз')
            for args in ({'offset': -1}, {'offset': True}, {'limit': 0}, {'limit': tools.MAX_TOOL_OUTPUT + 1}):
                with self.subTest(args=args), self.assertRaises(tools.ToolInputError):
                    tools.execute_tool('read_file', {'path': 'text.txt', **args}, ['read_file'])

    def test_history_within_configured_budgets_survives_restore_and_next_turn(self):
        conversation = Conversation(lambda messages: 'done')
        limits = RUNTIME['limits']
        proxy_limit = AX_CONFIG['proxy']['max_request_bytes']
        text_size = min(limits['history_bytes'], limits['socket_message_bytes'], proxy_limit, 1_800_000) // 3
        history = [{'role': 'user', 'content': 'review'}, {'role': 'assistant', 'content': 'x' * text_size}]
        conversation.restore(history)
        self.assertEqual(conversation.ask('continue'), 'done')
        payload = json.dumps({'messages': conversation.messages, 'checkpoint': {'messages': history}}).encode()
        self.assertLess(len(payload), limits['socket_message_bytes'])
        model_request = json.dumps({'messages': conversation.messages}).encode()
        self.assertLess(len(model_request), proxy_limit)

    def test_reviewer_can_run_checks_and_delegate_qa(self):
        role = load_roles(ROOT / 'config/roles', load_agents(ROOT / 'config/agents.json'))['code_reviewer']
        self.assertTrue(role['permissions']['shell'])
        self.assertTrue({'bash', 'read_file', 'write_file', 'git_clone'} <= set(role['tools']))
        self.assertTrue({'qa_engineer', 'analyst'} <= set(role['allowed_roles']))

    def test_suspended_sandbox_survives_two_hours_but_expires_after_one_day(self):
        worker = AxChat(runner=None, container_name='test', timeout_seconds=900, suspended=True)
        service = DelegationService({}, {}, {}, None, 'http://local')
        service.retained['test'] = (worker, 0)
        with patch('ax_local.api.delegation.time.monotonic', return_value=3 * 3600), \
             patch.object(worker, 'close') as close:
            service.maintenance()
            close.assert_not_called()
        self.assertIn('test', service.retained)
        with patch('ax_local.api.delegation.time.monotonic', return_value=24 * 3600 + 1), \
             patch.object(worker, 'close') as close:
            service.maintenance()
            close.assert_called_once()
        self.assertNotIn('test', service.retained)

    def test_live_retained_worker_expires_on_normal_idle_timeout(self):
        worker = AxChat(runner=None, container_name='test', timeout_seconds=900)
        service = DelegationService({}, {}, {}, None, 'http://local')
        service.retained['test'] = (worker, 0)
        with patch('ax_local.api.delegation.time.monotonic',
                   return_value=RUNTIME['sessions']['default_idle_seconds'] + 1), \
             patch.object(worker, 'close') as close:
            service.maintenance()
            close.assert_called_once()
        self.assertNotIn('test', service.retained)

    def test_saved_output_reader_cannot_read_arbitrary_workspace_files(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(tools, 'WORKSPACE_ROOT', Path(directory)):
            (Path(directory) / 'private.txt').write_text('not a tool artifact')
            for path in ('private.txt', '.tool-results/../private.txt'):
                with self.subTest(path=path), self.assertRaises(tools.ToolInputError):
                    tools.execute_tool('read_tool_output', {'path': path}, ['read_tool_output'])
