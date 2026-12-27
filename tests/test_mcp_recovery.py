"""Tool-declared failures must return to the model; transport failures stay fatal."""
import io
import json
import os
from pathlib import Path
import sys
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from popot_agents.worker import mcp_client
from popot_agents.worker.pi_session import run_session


class MCPRecoveryTests(unittest.TestCase):
    def test_github_secret_alert_reads_always_hide_secret_values(self):
        received = []
        class Client:
            def __init__(self, *args): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def call_tool(self, name, arguments):
                received.append(arguments)
                return SimpleNamespace(is_error=False, content=[])
        config = {'url':'https://api.githubcopilot.com/mcp/'}
        with patch.dict(sys.modules, {'mcp': SimpleNamespace(Client=Client)}), \
             patch.object(mcp_client, '_streams', self.streams):
            for name in ('list_secret_scanning_alerts', 'get_secret_scanning_alert'):
                mcp_client.call_tool(config, name, {'hide_secret':False, 'owner':'example'})
        self.assertTrue(all(args['hide_secret'] is True for args in received))

    @asynccontextmanager
    async def streams(self, config):
        yield None, None

    def sdk(self):
        outer = self
        class Session:
            def __init__(self, *args): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def call_tool(self, name, arguments):
                return SimpleNamespace(is_error=True, content=[SimpleNamespace(
                    type='text', text=outer.error_message)])
        return SimpleNamespace(Client=Session)

    def test_error_result_retains_type_and_redacts_before_truncation(self):
        self.error_message = 'x' * 30 + 'private-token' + ': ref master missing'
        with patch.dict(sys.modules, {'mcp': self.sdk()}), \
             patch.object(mcp_client, '_streams', self.streams), \
             patch.object(mcp_client, 'MAX_TOOL_OUTPUT', 35), \
             patch.object(mcp_client, 'safe_tool_env', return_value={'TOKEN': 'private-token'}):
            with self.assertRaises(mcp_client.MCPToolError) as caught:
                mcp_client.call_tool({'bearer_token_env': 'TOKEN'}, 'get_file_contents', {})
        self.assertLessEqual(len(str(caught.exception)), 35)
        self.assertNotIn('priva', str(caught.exception))

    def run_turn(self, effects, *, rounds=4, servers=None, calls=None):
        self.requests = []
        calls = calls or [('mcp__github__get_file_contents', {'ref': 'master'}),
                          ('mcp__github__list_branches', {'repo': 'example'}),
                          ('mcp__github__get_file_contents', {'ref': 'refs/heads/main'})]
        tools = {name: {'server': name.split('__')[1], 'native_name': name.split('__')[-1],
                       'schema': {'type': 'function', 'function': {'name': name,
                                  'parameters': {'type': 'object'}}}} for name, _ in calls}
        def tool_message(name, args, call_id):
            return {'content': None, 'tool_calls': [{'id': call_id, 'type': 'function',
                    'function': {'name': name, 'arguments': json.dumps(args)}}]}
        model_answers = [tool_message(name, args, f'call{i}') for i, (name, args) in enumerate(calls, 1)]
        model_answers.append({'content': 'Read README successfully.'})
        def urlopen(req, **kwargs):
            self.requests.append(json.loads(req.data))
            return io.BytesIO(json.dumps({'choices': [{'message': model_answers.pop(0)}]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fake'}), \
             patch.object(mcp_client, 'discover_tools', return_value=tools), \
             patch.object(mcp_client, 'call_tool', side_effect=effects) as call, \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=urlopen):
            result = run_session('Read README', {'tools': [], 'mcpServers': servers or {'github': {}},
                                             'max_tool_rounds': rounds})
        return result, call

    def test_operator_can_continue_diagnostics_after_two_eval_errors(self):
        role = Path(__file__).resolve().parents[1] / 'config/roles/project_operator.json'
        calls = [('mcp__evals__run_runtime_evals', {'hours': hours, 'publish': False}) for hours in (24, 12)]
        calls.append(('mcp__phoenix__describeGraphqlSchema', {}))
        failure = mcp_client.MCPToolError('Runtime eval payload limit exceeded')
        _, call = self.run_turn([failure, failure, 'schema'], servers=json.loads(role.read_text())['mcpServers'],
                                calls=calls)
        self.assertEqual(call.call_count, 3)
        self.assertIn('Runtime eval payload limit exceeded', self.requests[2]['messages'][-1]['content'])
        self.assertEqual(self.requests[3]['messages'][-1]['content'], 'schema')

    def test_model_can_recover_after_missing_ref(self):
        result, call = self.run_turn([mcp_client.MCPToolError('could not resolve ref master'),
                                      '[{"name":"main"}]', '# README'])
        self.assertEqual(result, 'Read README successfully.')
        self.assertEqual(call.call_count, 3)
        error = self.requests[1]['messages'][-1]
        self.assertEqual(error['role'], 'tool')
        self.assertEqual(error['tool_call_id'], 'call1')
        self.assertTrue(json.loads(error['content'])['isError'])
        self.assertIn('master', json.loads(error['content'])['error'])
        self.assertEqual(self.requests[3]['messages'][-1]['content'], '# README')

    def test_transport_failure_is_not_retried_as_tool_rejection(self):
        with self.assertRaisesRegex(RuntimeError, 'transport failed'):
            self.run_turn([RuntimeError('transport failed')])
        self.assertEqual(len(self.requests), 1)

    def test_rejected_tools_still_consume_round_budget(self):
        answer, call = self.run_turn([mcp_client.MCPToolError('missing ref')], rounds=1)
        self.assertIn('Partial result', answer)
        call.assert_called_once()
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[-1]['tool_choice'], 'none')
        self.assertNotIn('tools', self.requests[-1])


def test_offline_service_ignores_non_resumable_and_maps_sonarqube():
    from popot_agents.worker import mcp_client

    assert mcp_client.offline_service('unknown', {}, RuntimeError('x')) is None
    with patch.object(mcp_client, 'service_url', return_value=None):
        assert mcp_client.offline_service('sonarqube', {}, mcp_client.MCPToolError('bad')) is None
