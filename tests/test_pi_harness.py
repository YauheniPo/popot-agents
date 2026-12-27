import io
import json
import os
import threading
import time
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

import pytest

from popot_agents.worker import pi_harness
from popot_agents.worker.pi_session import run_session
from tests.test_harness_loops import tool_call


def report(answer):
    return {'content': json.dumps({'status': 'completed', 'answer': answer,
        'evidence': ['calculation returned 4'], 'remaining_work': [], 'errors': []})}


class PiHarnessTests(unittest.TestCase):
    def test_independent_local_reads_overlap_and_keep_call_order(self):
        state = {}
        started = threading.Barrier(2, timeout=3)

        def read(name, arguments, allowed, **kwargs):
            started.wait()
            return arguments['path']

        calls = [tool_call(p, 'read_file', {'path': p}) for p in ('left', 'right')]
        replies = [{'message': {'tool_calls': calls}}, {'message': report('Verified')}]
        with patch('popot_agents.tools.execute_tool', side_effect=read):
            requests = self.run_turns(replies, lambda: run_session('Compare', {'tools': ['read_file']}, state=state))
        self.assertEqual([(m['tool_call_id'], m['content']) for m in requests[1]['messages'] if m['role'] == 'tool'],
                         [('left', 'left'), ('right', 'right')])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_mismatched_parallel_callback_rejects_the_whole_batch(self):
        state = {}
        read = pi_harness._read

        def mismatch(stream):
            command = read(stream)
            if command.get('id') == 'right':
                command['id'] = 'another-call'
            return command

        calls = [tool_call(p, 'read_file', {'path': p}) for p in ('left', 'right')]
        with patch.object(pi_harness, '_read', side_effect=mismatch), \
             patch('popot_agents.tools.execute_tool') as execute:
            self.run_turns([{'message': {'tool_calls': calls}}],
                           lambda: run_session('Compare', {'tools': ['read_file']}, state=state))
        execute.assert_not_called()
        self.assertEqual(state['outcome']['reason'], 'pi_interrupted')

    def test_parallel_read_error_keeps_successful_sibling_and_ordered_receipts(self):
        from popot_agents.tools import ToolExecutionError

        def read(name, arguments, allowed, **kwargs):
            if arguments['path'] == 'missing':
                raise ToolExecutionError('No such file')
            return 'available'

        calls = [tool_call(p, 'read_file', {'path': p}) for p in ('missing', 'found')]
        replies = [{'message': {'tool_calls': calls}}, {'message': report('Verified')}]
        with patch('popot_agents.tools.execute_tool', side_effect=read):
            requests = self.run_turns(replies, lambda: run_session('Compare', {'tools': ['read_file']}, state={}))
        results = [m for m in requests[1]['messages'] if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in results], ['missing', 'found'])
        self.assertTrue(json.loads(results[0]['content'])['isError'])
        self.assertEqual(results[1]['content'], 'available')

    def test_mixed_batch_keeps_writes_ordered(self):
        calls = [tool_call('before', 'read_file', {'path': 'x'}),
                 tool_call('update', 'write_file', {'path': 'x', 'content': 'edited'}),
                 tool_call('after', 'read_file', {'path': 'x'})]
        threads = []

        def local(name, *args, **kwargs):
            threads.append((threading.get_ident(), name))
            return 'ok'

        with patch('popot_agents.tools.execute_tool', side_effect=local):
            self.run_turns([{'message': {'tool_calls': calls}}, {'message': report('Verified')}],
                lambda: run_session('Update', {'tools': ['read_file', 'write_file']}, state={}))
        self.assertEqual(threads, [(threading.get_ident(), name) for name in ['read_file', 'write_file', 'read_file']])

    def test_repeated_reads_leave_tools_available_to_change_strategy(self):
        calls = [tool_call(str(i), 'read_file', {'path': 'sample'}) for i in range(17)]
        calls.append(tool_call('fix', 'write_file', {'path': 'sample', 'content': 'corrected'}))
        replies = [{'message': {'tool_calls': [call]}} for call in calls] + [{'message': report('Verified')}]
        with patch('popot_agents.tools.execute_tool', return_value='unchanged') as execute:
            requests = self.run_turns(replies, lambda: run_session('Update', {'tools': ['read_file', 'write_file']},
                                                               state={}, run_context={'run_id': 'managed'}))
        self.assertEqual(execute.call_count, 18)
        self.assertEqual(execute.call_args.args[0], 'write_file')
        self.assertIn('Recent inspections', requests[4]['messages'][-1]['content'])
        self.assertTrue(all('tools' in body for body in requests))

    def run_turns(self, replies, operation):
        requests = []
        replies = iter(replies)

        def respond(call, **kwargs):
            requests.append(json.loads(call.data))
            choice = next(replies)
            return io.BytesIO(json.dumps({'choices': [choice]}).encode())

        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fixture/v1', 'HARNESS_MODEL': 'fixture',
                                    'PATH': os.environ['PATH']}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             redirect_stderr(io.StringIO()):
            operation()
        return requests

    def test_pi_receives_real_transcript_and_schedules_named_calls(self):
        state = {}
        frames = []
        send = pi_harness._send

        def capture(connection, payload):
            frames.append(json.loads(json.dumps(payload)))
            send(connection, payload)

        call = tool_call('sum', 'calculate', {'expression': '2+2'})
        replies = [{'message': {'content': 'Adding', 'tool_calls': [call]}},
                   {'message': report('Verified')}]
        with patch.object(pi_harness, '_send', side_effect=capture):
            requests = self.run_turns(replies, lambda: run_session('Calculate', {'tools': ['calculate']},
                                                                state=state))
        self.assertIn({'role': 'user', 'content': 'Calculate'}, frames[0]['history'])
        self.assertEqual(frames[0]['tools'][0]['name'], 'calculate')
        self.assertNotIn('parameters', frames[0]['tools'][0])
        self.assertIn('expression', requests[0]['tools'][0]['function']['parameters']['properties'])
        self.assertEqual(frames[1]['message']['tool_calls'], [call])
        continuation = next(frame for frame in frames if 'append' in frame)
        self.assertEqual(continuation['append'], [])
        self.assertNotIn('history', continuation)
        self.assertEqual(requests[1]['messages'][-1]['tool_call_id'], 'sum')
        self.assertEqual(requests[1]['messages'][-2]['content'], 'Adding')
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_compaction_replaces_the_live_transcript_before_the_next_request(self):
        state = {}
        tool = tool_call('sum', 'calculate', {'expression': '2+2'})

        def compact(messages, *args, **kwargs):
            if messages[-1]['role'] != 'tool':
                return 0
            messages[-1]['content'] = 'Archived result'
            return 1

        with patch('popot_agents.worker.turn_request.compact_tool_results', side_effect=compact):
            requests = self.run_turns([{'message': {'tool_calls': [tool]}}, {'message': report('Verified')}],
                lambda: run_session('Calculate', {'tools': ['calculate']}, state=state))
        results = [m for m in requests[1]['messages'] if m['role'] == 'tool']
        self.assertEqual(results, [{'role': 'tool', 'tool_call_id': 'sum', 'content': 'Archived result'}])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_unexpected_tool_id_stops_before_execution(self):
        state = {}
        read = pi_harness._read

        def mismatch(stream):
            command = read(stream)
            if command['action'] == 'tool':
                command['id'] = 'another-call'
            return command

        call = tool_call('sum', 'calculate', {'expression': '2+2'})
        with patch.object(pi_harness, '_read', side_effect=mismatch), \
             patch('popot_agents.tools.execute_tool') as execute:
            self.run_turns([{'message': {'tool_calls': [call]}}],
                           lambda: run_session('Calculate', {'tools': ['calculate']}, state=state))
        execute.assert_not_called()
        self.assertEqual(state['outcome']['reason'], 'pi_interrupted')

    def test_orders_tool_results_and_repairs_final_answer(self):
        state = {}
        role = {'tools': ['calculate'], 'max_tool_rounds': 5}
        replies = [{'message': {'tool_calls': [
            tool_call('bad', 'calculate', '{'),
            tool_call('unauthorized', 'write_file', {'path': 'unexpected.txt', 'content': 'no'}),
            tool_call('ok', 'calculate', {'expression': '2+2'}),
        ]}}, {'message': {'content': 'unstructured'}}, {'message': report('Verified')}]

        def execute():
            answer = run_session('Calculate 2+2', role, state=state)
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
        with patch('popot_agents.tools.execute_tool', return_value='4') as execute:
            requests = self.run_turns(replies, lambda: run_session('Calculate 2+2', role, state=state))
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
                run_session('Calculate 2+2', role, state=state)
            self.assertEqual(state['outcome']['reason'], 'pi_interrupted')
            saved = json.loads(json.dumps(state))
            self.assertEqual(run_session('Resume from the checkpoint', role, state=saved), 'Resumed')
            self.assertEqual(saved['outcome']['status'], 'completed')

        with patch('popot_agents.tools.execute_tool', return_value='4') as local_tool:
            requests = self.run_turns(replies, execute)
        local_tool.assert_called_once()
        results = [item for item in requests[1]['messages'] if item['role'] == 'tool']
        self.assertEqual([item['tool_call_id'] for item in results], ['first', 'second'])
        self.assertEqual(results[0]['content'], '4')
        self.assertFalse(json.loads(results[1]['content'])['executed'])


def test_pi_harness_rejects_invalid_command_and_missing_messages():
    from popot_agents.worker import pi_harness

    stream = io.BytesIO(b'[]\n')
    with pytest.raises(pi_harness._BridgeError, match='Invalid Pi command'):
        pi_harness._read(stream)

    class Connection:
        def __init__(self):
            self.sent = []

        def makefile(self, mode):
            return io.BytesIO(b'{"action":"prepare"}\n{"action":"model"}\n')

        def settimeout(self, timeout):
            pass

        def sendall(self, data):
            self.sent.append(data)

    def turn(number):
        yield pi_harness.ModelRequest('model', [], [], [], False, False, False)

    connection = Connection()
    deadline = time.monotonic() + 10
    with pytest.raises(pi_harness._BridgeError, match='model context'):
        pi_harness._drive(turn, connection, deadline)
