import io
import itertools
import json
import os
import time
import unittest
from contextlib import redirect_stderr
from urllib.error import HTTPError, URLError
from http.client import IncompleteRead
from urllib.request import Request
from unittest.mock import Mock, patch

from popot_agents.worker.model_transport import _model_request
from popot_agents.worker.pi_session import run_session
from popot_agents.runtime_config import RUNTIME


class ModelTimeoutTests(unittest.TestCase):
    def test_repository_handoff_has_time_after_the_final_model_request(self):
        now = [0.0]
        state = {}
        def consume_budget(req, timeout):
            now[0] += timeout
            raise TimeoutError()

        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
                'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '60'}, clear=True), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=consume_budget), \
             patch('popot_agents.worker.turn_result.export_artifacts', return_value=[]) as export, \
             redirect_stderr(io.StringIO()):
            run_session('Implement and hand off the changes', {'_ax_role': 'backend_engineer',
                'tools': ['bash'], 'permissions': {'shell': True}, 'max_tool_rounds': 0}, state=state)

        self.assertEqual(state['outcome']['status'], 'partial')
        remaining = export.call_args.kwargs['timeout_seconds']
        self.assertGreater(remaining, 0.1)
        self.assertLessEqual(now[0] + remaining, 60)

    def test_mcp_discovery_leaves_the_final_answer_reserve(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        clock = [0.0]

        def discover(servers, *, timeout_seconds, cache):
            clock[0] += timeout_seconds
            return {}

        harness = AgentReliabilityTests()
        with patch('popot_agents.worker.mcp_client.discover_tools', side_effect=discover):
            _, state, bodies = harness.run_sequence([
                harness.result('partial', remaining=['Check the unavailable service'])],
                clock=clock, timeout=60, role={'tools': ['calculate'],
                                              'mcpServers': {'slow': {'optional': True}}})
        self.assertEqual(clock[0], 40)
        self.assertEqual(bodies[0]['tool_choice'], 'none')
        self.assertEqual(state['outcome']['remaining_work'], ['Check the unavailable service'])

    def test_exhausted_rate_limit_saves_checkpoint_without_an_immediate_final_model_request(self):
        state = {}
        first = {'choices': [{'message': {'tool_calls': [
            {'id': 'write-proof', 'function': {'name': 'write_file',
             'arguments': '{"path":"proof.txt","content":"saved"}'}}]}}]}
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1', 'HARNESS_MODEL': 'example'}, clear=True), \
             patch.dict(RUNTIME['model'], {'request_retries': 0}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=[
                 io.BytesIO(json.dumps(first).encode()),
                 HTTPError('http://model', 429, 'limited', {'Retry-After': '3600'}, io.BytesIO())]) as model, \
             patch('popot_agents.tools.execute_tool', return_value='saved') as tool, \
             redirect_stderr(io.StringIO()):
            answer = run_session('Write then verify', {'tools': ['write_file']}, state=state)
        self.assertIn('429', answer)
        self.assertEqual(state['outcome']['status'], 'blocked')
        self.assertEqual(state['outcome']['reason'], 'model_rate_limited')
        self.assertTrue(state['outcome']['remaining_work'])
        self.assertTrue(any(item.get('tool_call_id') == 'write-proof' for item in state['messages']))
        self.assertEqual(model.call_count, 2)
        tool.assert_called_once()

    def test_transient_work_and_final_failures_keep_tool_results_and_checkpoint(self):
        for failure in (TimeoutError(), HTTPError('http://model', 503, 'unavailable', {}, io.BytesIO())):
            with self.subTest(failure=type(failure).__name__):
                state = {}
                first = {'choices': [{'message': {'tool_calls': [
                    {'id': 'write-proof', 'function': {'name': 'write_file',
                     'arguments': '{"path":"proof.txt","content":"saved"}'}}]}}]}
                with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1', 'HARNESS_MODEL': 'example'}, clear=True), \
                     patch.dict(RUNTIME['model'], {'request_retries': 0}), \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=[
                         io.BytesIO(json.dumps(first).encode()), failure, failure]) as model, \
                     patch('popot_agents.tools.execute_tool', return_value='saved') as tool, \
                     patch('popot_agents.progress.trace_event') as trace, redirect_stderr(io.StringIO()):
                    answer = run_session('Write then verify', {'tools': ['write_file']}, state=state)
                partial = next(c.kwargs for c in trace.call_args_list if c.args == ('turn_partial',))
                if isinstance(failure, HTTPError):
                    self.assertEqual(partial['reason'], 'final_model_error')
                    self.assertEqual(partial['error'], 'model endpoint returned HTTP 503')
                else:
                    self.assertEqual(partial['reason'], 'final_model_timeout')
                self.assertIn('model request failed', answer)
                self.assertEqual(state['outcome']['status'], 'partial')
                self.assertEqual(state['outcome']['reason'], 'model_request_failed')
                self.assertTrue(state['outcome']['errors'])
                self.assertTrue(any(item.get('tool_call_id') == 'write-proof' for item in state['messages']))
                self.assertEqual(model.call_count, 3)
                self.assertEqual(json.loads(model.call_args.args[0].data)['tool_choice'], 'none')
                tool.assert_called_once()

    def test_exhausted_work_request_timeout_still_saves_a_partial_checkpoint(self):
        now, bodies, state = [0.0], [], {}
        def respond(call, timeout):
            body = json.loads(call.data)
            bodies.append(body)
            if len(bodies) == 1:
                return io.BytesIO(json.dumps({'choices': [{'message': {'tool_calls': [
                    {'id': 'write-proof', 'function': {'name': 'write_file',
                     'arguments': '{"path":"proof.txt","content":"saved"}'}}]}}]}).encode())
            if len(bodies) == 2:
                # Socket timeouts can return just before the work deadline.
                now[0] = 39.999
                raise TimeoutError()
            self.assertEqual(body['tool_choice'], 'none')
            return io.BytesIO(json.dumps({'choices': [{'message': {'content': json.dumps({
                'status': 'partial', 'answer': 'File saved; verification remains.',
                'evidence': ['write-proof saved proof.txt'], 'remaining_work': ['verify file'],
                'errors': ['model request timed out']})}}]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1', 'HARNESS_MODEL': 'example',
                                     'HARNESS_TURN_TIMEOUT_SECONDS': '60'}, clear=True), \
             patch.dict(RUNTIME['model'], {'request_retries': 0}), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             patch('popot_agents.tools.execute_tool', return_value='saved') as tool, \
             redirect_stderr(io.StringIO()):
            answer = run_session('Write then verify', {'tools': ['write_file']}, state=state)
        self.assertIn('File saved', answer)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['evidence'], ['write-proof saved proof.txt'])
        self.assertTrue(any(item.get('tool_call_id') == 'write-proof' for item in state['messages']))
        self.assertEqual(len(bodies), 3)
        tool.assert_called_once()

    def test_per_message_budget_reserves_final_answer_inside_parent_deadline(self):
        now = [0.0]
        requests, timeouts = [], []

        def respond(call, timeout):
            requests.append(json.loads(call.data))
            timeouts.append(timeout)
            if len(requests) == 1:
                now[0] = 21.0
                return io.BytesIO(json.dumps({'choices': [{'message': {'tool_calls': [
                    {'id': 'read', 'function': {'name': 'utc_time', 'arguments': '{}'}}]}}]}).encode())
            return io.BytesIO(b'{"choices":[{"message":{"content":"Verified partial result"}}]}')

        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1', 'HARNESS_MODEL': 'example',
                                     'HARNESS_TURN_TIMEOUT_SECONDS': '900'}, clear=True), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             patch('popot_agents.tools.execute_tool') as tool, \
             redirect_stderr(io.StringIO()):
            answer = run_session('review', {'tools': ['utc_time']}, timeout_seconds=30)
        self.assertIn('Verified partial result', answer)
        self.assertEqual(timeouts[0], 20)
        self.assertAlmostEqual(timeouts[-1], 9)
        self.assertNotIn('tools', requests[-1])
        tool.assert_not_called()

    def test_per_message_budget_cannot_extend_configured_timeout(self):
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1', 'HARNESS_MODEL': 'example',
                                     'HARNESS_TURN_TIMEOUT_SECONDS': '3'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen',
                   return_value=io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')) as call, \
             redirect_stderr(io.StringIO()):
            self.assertEqual(run_session('review', timeout_seconds=900), 'ok')
        self.assertLessEqual(call.call_args.kwargs['timeout'], 3)

    def test_invalid_per_message_budget_is_rejected_before_model_request(self):
        with patch('popot_agents.worker.model_transport.request.urlopen') as call:
            for timeout in (0, -1, float('nan'), float('inf'), True, '3'):
                with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, 'timeout_seconds'):
                    run_session('review', timeout_seconds=timeout)
        call.assert_not_called()

    def setUp(self):
        # Explicit test budgets, independent of the operator's runtime.json values.
        for settings, overrides in ((RUNTIME['model'], {'request_retries': 1, 'final_answer_reserve_seconds': 120,
                                                       'final_answer_reserve_divisor': 3}),
                                    (RUNTIME['timeouts'], {'model_request_seconds': 45})):
            patcher = patch.dict(settings, overrides)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_reserves_final_answer_and_does_not_run_tools_after_work_budget(self):
        now = [0.0]
        bodies = []
        def respond(call, timeout):
            bodies.append(json.loads(call.data))
            if len(bodies) == 1:
                now[0] = 42.0
                return io.BytesIO(json.dumps({'choices': [{'message': {'tool_calls': [
                    {'id': 'read', 'function': {'name': 'utc_time', 'arguments': '{}'}}]}}]}).encode())
            return io.BytesIO(b'{"choices":[{"message":{"content":"Verified partial result"}}]}')
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
             'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '60'}, clear=True), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             patch('popot_agents.tools.execute_tool', return_value='ok') as tool, \
             redirect_stderr(io.StringIO()):
            answer = run_session('task', {'tools': ['utc_time']})
        tool.assert_not_called()
        self.assertNotIn('tools', bodies[-1])
        self.assertIn('Verified partial result', answer)
        self.assertIn('partial result', answer.lower())

    def test_rate_limit_survives_final_reserve_without_retry_header(self):
        from popot_agents.worker.model_transport import _FinalAnswerRequired, _ModelRequestError, _remaining_retry_budget
        error = _ModelRequestError('limited', retryable=True, http_status=429)
        with self.assertRaises(_ModelRequestError) as raised:
            _remaining_retry_budget(Mock(side_effect=_FinalAnswerRequired), error)
        self.assertIs(raised.exception, error)

    def test_batched_tool_call_after_deadline_returns_partial_answer(self):
        now, state = [0.0], {}
        def respond(call, timeout):
            return io.BytesIO(json.dumps({'choices': [{'message': {'tool_calls': [
                {'id': 'first', 'function': {'name': 'utc_time', 'arguments': '{}'}},
                {'id': 'second', 'function': {'name': 'utc_time', 'arguments': '{}'}}]}}]}).encode())
        def spend_budget(*args, **kwargs):
            now[0] = 60.0
            return 'ok'
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
             'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '60'}, clear=True), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             patch('popot_agents.tools.execute_tool', side_effect=spend_budget) as tool, \
             redirect_stderr(io.StringIO()):
            answer = run_session('task', {'tools': ['utc_time']}, state=state)
        self.assertEqual(tool.call_count, 1)
        self.assertTrue(answer.startswith('Partial result:'))
        self.assertEqual(state['outcome']['status'], 'partial')
        replies = [m for m in state['messages'] if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in replies], ['first', 'second'])
        self.assertIs(json.loads(replies[1]['content'])['executed'], False)

    def test_real_tool_timeout_in_a_batch_keeps_a_partial_checkpoint(self):
        """A tool that really spends the turn must not abort the coordination turn."""
        state = {}
        def respond(call, timeout):
            return io.BytesIO(json.dumps({'choices': [{'message': {'tool_calls': [
                {'id': 'first', 'function': {'name': 'utc_time', 'arguments': '{}'}},
                {'id': 'second', 'function': {'name': 'utc_time', 'arguments': '{}'}}]}}]}).encode())
        def spend_the_rest_of_the_turn(*args, **kwargs):
            time.sleep(4.1)  # real wall-clock time, not a mocked clock
            return 'ok'
        started = time.monotonic()
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
             'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '4'}, clear=True), \
             patch.dict(RUNTIME['model'], {'final_answer_reserve_seconds': 0.5}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             patch('popot_agents.tools.execute_tool', side_effect=spend_the_rest_of_the_turn) as tool, \
             redirect_stderr(io.StringIO()):
            answer = run_session('task', {'tools': ['utc_time']}, state=state)
        self.assertGreaterEqual(time.monotonic() - started, 4.1)
        self.assertEqual(tool.call_count, 1)
        self.assertTrue(answer.startswith('Partial result:'))
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertTrue(state['messages'])

    def test_deadline_spent_before_tool_discovery_returns_partial_answer(self):
        """Expired startup work must checkpoint instead of raising out of the turn."""
        clock, state = itertools.count(0, 100), {}
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
             'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '3'}, clear=True), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: next(clock)), \
             patch('popot_agents.worker.mcp_client.discover_tools') as discover, \
             patch('popot_agents.worker.pi_session.run_pi') as engine, \
             patch('popot_agents.worker.model_transport.request.urlopen') as model, \
             redirect_stderr(io.StringIO()):
            answer = run_session('task', {'tools': ['utc_time'], 'mcpServers': {'example': {}}}, state=state)
        self.assertFalse(discover.called)
        engine.assert_not_called()
        self.assertFalse(model.called)
        self.assertTrue(answer.startswith('Partial result:'))
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertTrue(state['messages'])

    def test_tool_racing_the_deadline_gets_no_time_and_turn_still_checkpoints(self):
        now, state = [0.0], {}
        def respond(call, timeout):
            return io.BytesIO(json.dumps({'choices': [{'message': {'tool_calls': [
                {'id': 'read', 'function': {'name': 'utc_time', 'arguments': '{}'}}]}}]}).encode())
        def hold_deadline(*args, **kwargs):
            now[0] = 60.0
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
             'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '60'}, clear=True), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             patch('popot_agents.worker.tool_calls.check_publication_owner',
                   side_effect=hold_deadline), \
             patch('popot_agents.tools.execute_tool') as tool, \
             redirect_stderr(io.StringIO()):
            answer = run_session('task', {'tools': ['utc_time']}, state=state)
        self.assertFalse(tool.called)
        self.assertTrue(answer.startswith('Partial result:'))
        self.assertEqual(state['outcome']['status'], 'partial')

    def test_answer_received_after_deadline_returns_partial_checkpoint(self):
        now, state = [0.0], {}
        def respond(call, timeout):
            report = {'status': 'partial', 'answer': 'Late but complete',
                      'evidence': [], 'remaining_work': [], 'errors': []}
            return io.BytesIO(json.dumps({'choices': [
                {'message': {'content': json.dumps(report)}}]}).encode())
        def trace(event, **fields):
            if event == 'assistant_answer':
                now[0] = 60.0
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
             'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '60'}, clear=True), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             patch('popot_agents.progress.trace_event', side_effect=trace), \
             redirect_stderr(io.StringIO()):
            answer = run_session('task', {}, state=state)
        self.assertTrue(answer.startswith('Partial result:'))
        self.assertIn('Late but complete', answer)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertTrue(state['messages'])

    def test_final_model_timeout_returns_partial_result_without_repeating_write(self):
        now = [0.0]
        memory_client = Mock()
        memory_client.recall.return_value = []
        calls = []
        def respond(call, timeout):
            calls.append(json.loads(call.data))
            if len(calls) == 1:
                return io.BytesIO(json.dumps({'choices': [{'message': {'tool_calls': [
                    {'id': 'write', 'function': {'name': 'write_file',
                     'arguments': '{"path":"a.txt","content":"done"}'}}]}}]}).encode())
            now[0] = 60.0
            raise TimeoutError()
        def write(*a, **kw):
            now[0] = 42.0
            return 'saved'
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
             'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '60',
             'COGNEE_PASSWORD': 'private-password',
             'HARNESS_TOOL_ENV_NAMES_JSON': '["COGNEE_PASSWORD"]'}, clear=True), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             patch('popot_agents.tools.execute_tool', side_effect=write) as tool, \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=memory_client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             redirect_stderr(io.StringIO()):
            answer = run_session('[project: popot-agents] task', {'tools': ['write_file'],
                'mcpServers': {'cognee': {'command': ['python', 'memory.py'], 'tools': ['recall']}}})
        tool.assert_called_once()
        self.assertEqual(len(calls), 2)
        self.assertIn('partial result', answer.lower())

        self.assertEqual(memory_client.session_event.call_args.args[0]['status'], 'failed')
        memory_client.remember.assert_not_called()

    def test_model_timeouts_identify_stage_when_retries_disabled(self):
        for failure in (TimeoutError('private-detail'), URLError(TimeoutError('private-detail'))):
            with self.subTest(failure=type(failure).__name__), \
                 patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
                                         'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '300'},
                            clear=True), \
                 patch('popot_agents.worker.model_transport.request.urlopen', side_effect=failure) as call, \
                 patch.dict(RUNTIME['model'], {'request_retries': 0}), \
                 redirect_stderr(io.StringIO()) as logs:
                with self.assertRaisesRegex(RuntimeError, r'model request timed out.*round=1') as caught:
                    run_session('task')
                self.assertNotIn('private-detail', str(caught.exception))
                self.assertNotIn('private-detail', logs.getvalue())
                self.assertIn('model_timeout', logs.getvalue())
                call.assert_called_once()

    def test_retry_keeps_tool_results_without_reexecuting_tools(self):
        first = {'choices': [{'message': {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'write-1', 'function': {'name': 'write_file',
                                         'arguments': '{"path":"a.txt","content":"done"}'}}]}}]}
        final = b'{"choices":[{"message":{"content":"done"}}]}'
        for failure in (TimeoutError(), URLError(TimeoutError()), ConnectionResetError(), IncompleteRead(b'{'),
                        HTTPError('http://model', 504, 'timeout', {}, io.BytesIO())):
            with self.subTest(failure=type(failure).__name__), \
                 patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
                                         'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '300'}, clear=True), \
                 patch.dict(RUNTIME['model'], {'request_retries': 1}), \
                 patch('popot_agents.worker.model_transport.request.urlopen', side_effect=[
                     io.BytesIO(json.dumps(first).encode()), failure, io.BytesIO(final)]) as call, \
                 patch('popot_agents.tools.execute_tool', return_value='saved') as tool, \
                 redirect_stderr(io.StringIO()) as logs:
                self.assertEqual(run_session('task', {'tools': ['write_file'], 'max_tool_rounds': 2}), 'done')
                tool.assert_called_once()
                self.assertEqual(call.call_count, 3)
                self.assertEqual(call.call_args_list[1].args[0].data, call.call_args_list[2].args[0].data)
                self.assertIn('model_retry', logs.getvalue())

    def test_connection_reset_gets_one_retry_when_general_retries_are_disabled(self):
        with patch.dict(RUNTIME['model'], {'request_retries': 0}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=[
                 ConnectionResetError(), io.BytesIO(b'{"choices": []}')]) as call, \
             redirect_stderr(io.StringIO()):
            self.assertEqual(_model_request(Request('http://model'), round_number=1, messages=[], schemas=[],
                                            remaining_seconds=lambda: 300), {'choices': []})
        self.assertEqual(call.call_count, 2)

    def test_short_final_budget_allows_only_one_immediate_retry(self):
        def unavailable(*args, **kwargs):
            raise HTTPError('http://model', 503, 'unavailable', {}, io.BytesIO())

        with patch.dict(RUNTIME['model'], request_retries=8), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=unavailable) as model, \
             patch('popot_agents.worker.model_transport.time.sleep') as sleep, redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'HTTP 503'):
                _model_request(Request('http://model'), round_number=1, messages=[], schemas=[],
                               remaining_seconds=lambda: 3.749, final=True)
        self.assertEqual(model.call_count, 2)
        sleep.assert_not_called()

    def test_retry_budget_lost_after_backoff_preserves_http_error(self):
        remaining = iter([8.0, 7.0, 1.999])
        with patch.dict(RUNTIME['model'], request_retries=1), \
             patch('popot_agents.worker.model_transport.request.urlopen',
                   side_effect=HTTPError('http://model', 503, 'unavailable', {}, io.BytesIO())) as model, \
             patch('popot_agents.worker.model_transport.time.sleep'), redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'HTTP 503'):
                _model_request(Request('http://model'), round_number=1, messages=[], schemas=[],
                               remaining_seconds=remaining.__next__, final=True)
        model.assert_called_once()

    def test_short_budget_respects_provider_retry_after(self):
        for code in (429, 503):
            with self.subTest(code=code), patch.dict(RUNTIME['model'], request_retries=2), \
                 patch('popot_agents.worker.model_transport.request.urlopen',
                       side_effect=HTTPError('http://model', code, '', {'Retry-After': '2'}, io.BytesIO())) as model, \
                 patch('popot_agents.worker.model_transport.time.sleep') as sleep, redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, f'HTTP {code}'):
                    _model_request(Request('http://model'), round_number=1, messages=[], schemas=[],
                                   remaining_seconds=lambda: 3.749, final=True)
                model.assert_called_once()
                sleep.assert_not_called()

    def test_final_503_at_deadline_reaches_saved_outcome(self):
        state = {}
        now = [0.0]

        def unavailable(call, timeout):
            now[0] += timeout
            raise HTTPError('http://model', 503, 'unavailable', {}, io.BytesIO())

        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1', 'HARNESS_MODEL': 'example',
                                     'HARNESS_TURN_TIMEOUT_SECONDS': '6'}, clear=True), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=unavailable) as model, \
             patch('popot_agents.progress.trace_event') as trace, redirect_stderr(io.StringIO()):
            run_session('task', {'max_tool_rounds': 0}, state=state)
        model.assert_called_once()
        self.assertIn('model endpoint returned HTTP 503', state['outcome']['errors'])
        partial = next(c.kwargs for c in trace.call_args_list if c.args == ('turn_partial',))
        self.assertEqual(partial['error'], 'model endpoint returned HTTP 503')

    def test_nonfinal_503_at_deadline_reaches_saved_outcome(self):
        state, now = {}, [0.0]

        def unavailable(call, timeout):
            now[0] = 60.0
            raise HTTPError('http://model', 503, 'unavailable', {}, io.BytesIO())

        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
                'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '60'}, clear=True), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=unavailable) as model, \
             redirect_stderr(io.StringIO()):
            run_session('task', {'tools': ['calculate']}, state=state)
        model.assert_called_once()
        self.assertIn('model endpoint returned HTTP 503', state['outcome']['errors'])

    def test_service_retry_after_cannot_be_bypassed_by_final_fallback(self):
        for elapsed in (0, 41):
            state, now = {}, [0.0]

            def unavailable(call, timeout):
                now[0] += elapsed
                raise HTTPError('http://model', 503, '', {'Retry-After': '120'}, io.BytesIO())

            with self.subTest(elapsed=elapsed), patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
                    'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '60'}, clear=True), \
                 patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
                 patch('popot_agents.worker.model_transport.request.urlopen', side_effect=unavailable) as model, \
                 redirect_stderr(io.StringIO()):
                run_session('task', {'tools': ['calculate']}, state=state)
                model.assert_called_once()
                self.assertIn('model endpoint returned HTTP 503', state['outcome']['errors'])

    def test_retries_are_bounded_and_permanent_errors_are_not_retried(self):
        for code, expected in ((401, 1), (403, 1), (400, 1), (504, 2), (503, 2)):
            with self.subTest(code=code), \
                 patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
                                         'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '300'}, clear=True), \
                 patch.dict(RUNTIME['model'], {'request_retries': 1}), \
                 patch('popot_agents.worker.model_transport.request.urlopen', side_effect=lambda *a, **kw:
                       (_ for _ in ()).throw(HTTPError('http://model', code, 'private', {}, io.BytesIO()))) as call, \
                 redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, f'HTTP {code}'):
                    run_session('task')
                self.assertEqual(call.call_count, expected)

    def test_no_retry_after_turn_deadline_keeps_a_partial_answer(self):
        now = [0.0]
        def timeout(*args, **kwargs):
            now[0] = 300.0
            raise TimeoutError()
        state = {}
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
                                     'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '300'}, clear=True), \
             patch.dict(RUNTIME['model'], {'request_retries': 1}), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=timeout) as call, \
             redirect_stderr(io.StringIO()):
            answer = run_session('task', state=state)
            # The retry is not attempted, and the spent coordination turn becomes a saved partial answer.
            call.assert_called_once()
        self.assertTrue(answer.startswith('Partial result:'), answer)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'model_request_failed')
        self.assertIn('turn deadline exceeded', state['outcome']['errors'])
        self.assertTrue(state['messages'])

    def test_timeout_reading_response_is_also_identified(self):
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1', 'HARNESS_MODEL': 'example'},
                        clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=lambda *a, **kw: io.BytesIO()), \
             patch('popot_agents.worker.model_transport.json.load', side_effect=TimeoutError('timed out')):
            with self.assertRaisesRegex(RuntimeError, 'model request timed out'):
                run_session('task')

    def test_retry_timeout_is_capped_by_remaining_turn_budget(self):
        now = [0.0]
        timeouts = []
        def respond(call, timeout):
            timeouts.append(timeout)
            if len(timeouts) == 1:
                now[0] = 45.0
                raise TimeoutError()
            return io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1',
                                     'HARNESS_MODEL': 'example', 'HARNESS_TURN_TIMEOUT_SECONDS': '60'}, clear=True), \
             patch.dict(RUNTIME['model'], {'request_retries': 1}), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             redirect_stderr(io.StringIO()):
            self.assertEqual(run_session('task'), 'ok')
        self.assertEqual(timeouts, [45, 15])


def test_expiring_before_the_next_request_preserves_only_a_known_http_failure():
    from popot_agents.worker.model_transport import _ModelRequestError, _TurnDeadlineExceeded, _attempt_timeout
    import pytest

    def exhausted():
        raise _TurnDeadlineExceeded('turn deadline exceeded')

    for code, expected, message in (
        (503, _ModelRequestError, 'model endpoint returned HTTP 503'),
        (None, _TurnDeadlineExceeded, 'turn deadline exceeded'),
    ):
        failure = _ModelRequestError('model endpoint returned HTTP 503', retryable=True, http_status=code)
        with pytest.raises(expected, match=message):
            _attempt_timeout(exhausted, None, failure)


def test_retryable_response_with_other_headers_has_no_retry_hint():
    from popot_agents.worker.model_transport import _retry_after_seconds

    failure = HTTPError('http://model', 503, 'unavailable', {'Content-Type': 'application/json'}, io.BytesIO())
    assert _retry_after_seconds(failure) is None
