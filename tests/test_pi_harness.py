import io
import json
import os
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from popot_agents.worker import pi_harness
from popot_agents.worker.http_harness import run_http
from tests.test_harness_loops import tool_call


def report(answer):
    return {'content': json.dumps({'status': 'completed', 'answer': answer,
        'evidence': ['calculation returned 4'], 'remaining_work': [], 'errors': []})}


class PiHarnessTests(unittest.TestCase):
    def run_turns(self, replies, operation):
        requests = []
        replies = iter(replies)

        def respond(call, **kwargs):
            requests.append(json.loads(call.data))
            choice = next(replies)
            return io.BytesIO(json.dumps({'choices': [choice]}).encode())

        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fixture/v1', 'HARNESS_MODEL': 'fixture',
                                    'PATH': os.environ['PATH']}, clear=True), \
             patch('popot_agents.worker.http_harness.request.urlopen', side_effect=respond), \
             redirect_stderr(io.StringIO()):
            operation()
        return requests

    def test_orders_tool_results_and_repairs_final_answer(self):
        state = {}
        role = {'tools': ['calculate'], 'max_tool_rounds': 5}
        replies = [{'message': {'tool_calls': [
            tool_call('bad', 'calculate', '{'),
            tool_call('unauthorized', 'write_file', {'path': 'unexpected.txt', 'content': 'no'}),
            tool_call('ok', 'calculate', {'expression': '2+2'}),
        ]}}, {'message': {'content': 'unstructured'}}, {'message': report('Verified')}]

        def execute():
            answer = run_http('Calculate 2+2', role, state=state, use_pi=True)
            self.assertEqual(answer, 'Verified')

        requests = self.run_turns(replies, execute)
        self.assertEqual(state['outcome']['status'], 'completed')
        results = [item for item in requests[1]['messages'] if item['role'] == 'tool']
        self.assertEqual([item['tool_call_id'] for item in results], ['bad', 'unauthorized', 'ok'])
        self.assertIn('valid JSON', results[0]['content'])
        self.assertIn('tool is not allowed', results[1]['content'])
        self.assertIn('4', results[2]['content'])
        self.assertEqual(requests[2]['tool_choice'], 'none')

    def test_truncated_tool_call_has_no_side_effect_and_can_be_reissued(self):
        state = {}
        role = {'tools': ['calculate']}
        replies = [
            {'finish_reason': 'length', 'message': {'tool_calls': [
                tool_call('truncated', 'calculate', {'expression': '9+9'})]}},
            {'finish_reason': 'tool_calls', 'message': {'tool_calls': [
                tool_call('complete', 'calculate', {'expression': '2+2'})]}},
            {'message': report('Verified')},
        ]
        with patch('popot_agents.worker.http_harness.execute_tool', return_value='4') as execute:
            requests = self.run_turns(replies, lambda: run_http('Calculate 2+2', role, state=state, use_pi=True))
        execute.assert_called_once()
        self.assertEqual(execute.call_args.args[1], {'expression': '2+2'})
        rejected = requests[1]['messages'][-1]
        self.assertEqual(rejected['tool_call_id'], 'truncated')
        self.assertFalse(json.loads(rejected['content'])['executed'])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_interruption_preserves_completed_tool_and_resumes_without_replay(self):
        state = {}
        role = {'tools': ['calculate']}
        replies = [{'message': {'tool_calls': [
            tool_call('first', 'calculate', {'expression': '2+2'}),
            tool_call('second', 'calculate', {'expression': '10+10'}),
        ]}}, {'message': report('Resumed')}]
        send = pi_harness._send

        def lose_tool_reply(connection, payload):
            if 'output' in payload:
                raise pi_harness._BridgeError('fixture connection lost')
            send(connection, payload)

        def execute():
            with patch.object(pi_harness, '_send', side_effect=lose_tool_reply):
                run_http('Calculate 2+2', role, state=state, use_pi=True)
            self.assertEqual(state['outcome']['reason'], 'pi_interrupted')
            saved = json.loads(json.dumps(state))
            self.assertEqual(run_http('Resume from the checkpoint', role, state=saved, use_pi=True), 'Resumed')
            self.assertEqual(saved['outcome']['status'], 'completed')

        with patch('popot_agents.worker.http_harness.execute_tool', return_value='4') as local_tool:
            requests = self.run_turns(replies, execute)
        local_tool.assert_called_once()
        results = [item for item in requests[1]['messages'] if item['role'] == 'tool']
        self.assertEqual([item['tool_call_id'] for item in results], ['first', 'second'])
        self.assertEqual(results[0]['content'], '4')
        self.assertFalse(json.loads(results[1]['content'])['executed'])
