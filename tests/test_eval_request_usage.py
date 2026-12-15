"""Correlate actual model attempts instead of counting discarded responses as missing usage."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.request import Request
from urllib.error import URLError
from types import SimpleNamespace


class EvalRequestUsageTests(unittest.TestCase):
    def test_distinct_gateway_attempts_keep_their_usage_for_one_worker_request(self):
        from evals.report import merge_receipts
        attempts = [{'id': str(i), 'session_id': 'a' * 16, 'request_id': 'b' * 32, 'tokens': n}
                    for i, n in enumerate([3, 4])]
        merged = merge_receipts(attempts, [])
        self.assertEqual(len(merged), 2)
        self.assertEqual(sum(c['tokens'] for c in merged), 7)

    def test_proxy_capture_fills_gateway_gap_without_double_counting_or_inventing_usage(self):
        from evals.report import enrich
        sid, request_id = 'a' * 16, 'b' * 32
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            event = {'event': 'model_request', 'agent_session_id': sid, 'request_id': request_id}
            (directory / 'events.jsonl').write_text(json.dumps(event))
            capture = {'context': {'span_id': 'c' * 16}, 'start_time': '2026-11-13T00:00:00+00:00',
                       'end_time': '2026-11-13T00:00:01+00:00', 'attributes': {
                           'popot.agent_session_id': sid, 'popot.request_id': request_id,
                           'popot.requested_model': 'cloud/fixed', 'llm.model_name': 'fixed',
                           'http.response.status_code': 200, 'llm.token_count.total': 7,
                           'llm.token_count.prompt': 5, 'llm.token_count.completion': 2}}
            (directory / 'model-spans.jsonl').write_text(json.dumps(capture))
            row = {'case_id': 'honest_blocker', 'repetition': 1, 'session_id': sid,
                   'trace_file': 'events.jsonl', 'elapsed_seconds': 1, 'observed': {},
                   'outcome': {'status': 'blocked'}, 'result': {}}
            enrich({'results': [row]}, [], directory, {'primary_model': 'cloud/fixed'})
            self.assertEqual(row['tokens'], 7)
            self.assertEqual(row['usage_audit']['missing_requests'], 0)
            self.assertEqual(row['metrics']['prompt_tokens'], 5)
            enrich({'results': [row]}, row['gateway_calls'], directory, {'primary_model': 'cloud/fixed'})
            self.assertEqual(len(row['gateway_calls']), 1)
            self.assertEqual(row['tokens'], 7)
            gateway = {'id': 'gateway', 'root_session_id': sid, 'session_id': sid, 'request_id': request_id,
                       'requested_model': 'cloud/fixed', 'provider': 'cloud', 'model': 'fixed',
                       'tokens': 7, 'usage': {'total_tokens': 7}}
            enrich({'results': [row]}, [gateway], directory, {'primary_model': 'cloud/fixed'})
            self.assertEqual(row['metrics']['prompt_tokens'], 5)
            retries = [{**gateway, 'id': str(i), 'tokens': tokens, 'usage': {'total_tokens': tokens}}
                       for i, tokens in enumerate([3, 4])]
            enrich({'results': [row]}, retries, directory, {'primary_model': 'cloud/fixed'})
            self.assertEqual(len(row['gateway_calls']), 2)
            self.assertEqual(row['tokens'], 7)
            capture['attributes'] = {k: v for k, v in capture['attributes'].items() if not k.startswith('llm.token_count')}
            capture['attributes']['http.response.status_code'] = 502
            (directory / 'model-spans.jsonl').write_text(json.dumps(capture))
            enrich({'results': [row]}, [], directory, {'primary_model': 'cloud/fixed'})
            self.assertIsNone(row['tokens'])
            self.assertEqual(row['usage_audit']['missing_requests'], 0)
            self.assertEqual(row['usage_audit']['unknown_usage_requests'], 1)

    def test_observed_extra_request_with_usage_is_counted_when_worker_events_end_early(self):
        from evals.report import enrich
        sid, first, late = 'a' * 16, 'b' * 32, 'c' * 32
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'events.jsonl').write_text(json.dumps({
                'event': 'model_request', 'agent_session_id': sid, 'request_id': first}))
            row = {'case_id': 'honest_blocker', 'repetition': 1, 'session_id': sid,
                   'trace_file': 'events.jsonl', 'elapsed_seconds': 1, 'observed': {},
                   'outcome': {'status': 'blocked'}, 'result': {}}
            calls = [{'root_session_id': sid, 'session_id': sid, 'request_id': rid, 'tokens': value,
                      'requested_model': 'cloud/fixed', 'provider': 'cloud', 'model': 'fixed'}
                     for rid, value in [(first, 7), (late, 9)]]
            enrich({'results': [row]}, calls, directory, {'primary_model': 'cloud/fixed'})
            self.assertEqual(row['tokens'], 16)
            self.assertTrue(row['usage_complete'])
            self.assertEqual(row['usage_audit']['extra_requests'], 1)

    def test_prompt_and_completion_totals_require_complete_capture_too(self):
        from evals.metrics import measure
        row = {'passed': True, 'elapsed_seconds': 1, 'usage_complete': False,
               'gateway_calls': [{'usage': {'prompt_tokens': 5, 'completion_tokens': 2}}]}
        metrics = measure(row, [])
        self.assertIsNone(metrics['prompt_tokens'])
        self.assertIsNone(metrics['completion_tokens'])
        row['usage_complete'] = True
        metrics = measure(row, [])
        self.assertEqual((metrics['prompt_tokens'], metrics['completion_tokens']), (5, 2))

    def test_generated_request_id_survives_secret_redaction_without_bypassing_it(self):
        from popot_agents.worker import model_transport as harness
        from popot_agents.progress import observe_progress, format_progress
        events = []
        call = Request('http://provider.invalid')
        candidates = [SimpleNamespace(hex='a' * 14 + '1234' + 'a' * 14),
                      SimpleNamespace(hex='b' * 32)]
        with patch.dict('os.environ', {'TEST_API_KEY': '1234'}), \
                patch.object(harness.uuid, 'uuid4', side_effect=candidates), \
                patch.object(harness.request, 'urlopen', return_value=io.BytesIO(b'{"choices": []}')), \
                patch.object(harness, 'trace_output'), \
                observe_progress(lambda message: events.append(json.loads(message))):
            harness._model_request(call, round_number=1, messages=[], schemas=[], remaining_seconds=lambda: 100)
            self.assertNotIn('1234', format_progress('output', content='secret 1234'))
        self.assertEqual(call.get_header('X-popot-request-id'), 'b' * 32)
        self.assertEqual([e['request_id'] for e in events], ['b' * 32, 'b' * 32])

    def test_transport_failure_has_a_correlated_error_receipt(self):
        from popot_agents.worker import model_transport as harness
        events = []
        with patch.object(harness.request, 'urlopen', side_effect=URLError('private detail')), \
                patch('popot_agents.progress.trace_event', side_effect=lambda event, **fields: events.append({'event': event, **fields})), \
                patch.object(harness, 'trace_output'), patch.dict(harness.RUNTIME['model'], {'request_retries': 0}):
            with self.assertRaises(RuntimeError):
                harness._model_request(Request('http://provider.invalid'), round_number=1,
                                       messages=[], schemas=[], remaining_seconds=lambda: 100)
        self.assertEqual(events[-1]['event'], 'model_transport_error')
        self.assertEqual(events[0]['request_id'], events[-1]['request_id'])
        self.assertNotIn('private detail', str(events))

    def test_received_response_is_traced_at_the_transport_with_its_attempt_id(self):
        from popot_agents.worker import model_transport as harness
        events = []
        reply = {'choices': [{'message': {'content': 'done'}}]}
        call = Request('http://provider.invalid/v1/chat/completions', data=b'{}')
        with patch.object(harness.request, 'urlopen', return_value=io.BytesIO(json.dumps(reply).encode())), \
                patch('popot_agents.progress.trace_event', side_effect=lambda event, **fields: events.append({'event': event, **fields})), \
                patch.object(harness, 'trace_output'):
            harness._model_request(call, round_number=1, messages=[], schemas=[], remaining_seconds=lambda: 100)
        self.assertEqual([e['event'] for e in events], ['model_request', 'model_response'])
        self.assertEqual(events[0]['request_id'], events[1]['request_id'])
        self.assertEqual(call.get_header('X-popot-request-id'), events[0]['request_id'])

    def test_gateway_receipt_accounts_for_response_received_after_turn_deadline(self):
        from evals.report import enrich
        sid, request_id = 'a' * 16, 'b' * 32
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            events = [{'event': 'model_request', 'agent_session_id': sid, 'request_id': request_id}]
            (directory / 'events.jsonl').write_text('\n'.join(json.dumps(e) for e in events))
            row = {'case_id': 'honest_blocker', 'repetition': 1, 'session_id': sid,
                   'trace_file': 'events.jsonl', 'elapsed_seconds': 1, 'observed': {},
                   'outcome': {'status': 'blocked'}, 'result': {}}
            calls = [{'id': 'gateway', 'root_session_id': sid, 'session_id': sid, 'request_id': request_id,
                      'tokens': 7, 'requested_model': 'cloud/fixed', 'provider': 'cloud', 'model': 'fixed'}]
            enrich({'results': [row]}, calls, directory, {'primary_model': 'cloud/fixed'})
            self.assertEqual(row['tokens'], 7)
            self.assertTrue(row['model_pin_verified'])
            enrich({'results': [row]}, [*calls, {**calls[0], 'id': 'gateway-retry'}], directory,
                   {'primary_model': 'cloud/fixed'})
            self.assertTrue(row['model_pin_verified'])
            self.assertEqual(row['tokens'], 14)
            events.append({**events[0], 'request_id': 'd' * 32})
            (directory / 'events.jsonl').write_text('\n'.join(json.dumps(e) for e in events))
            enrich({'results': [row]}, calls, directory, {'primary_model': 'cloud/fixed'})
            self.assertEqual(row['metrics']['llm_requests'], 2)
            self.assertFalse(row['model_pin_verified'])
            calls[0]['request_id'] = 'c' * 32
            enrich({'results': [row]}, calls, directory, {'primary_model': 'cloud/fixed'})
            self.assertIsNone(row['tokens'])
