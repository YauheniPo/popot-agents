import importlib.util
import io
import json
import tempfile
import threading
import unittest
from unittest.mock import patch

from popot_agents.worker.harness2 import optimize


def answer(message):
    return io.BytesIO(json.dumps({'choices': [{'message': message, 'finish_reason': 'stop'}]}).encode())


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.payload = dict(directory=work, instructions='Check changes.', messages=[{'role': 'user', 'content': 'Task'}],
                            model='solver', key=None, parameters={}, improver_model='ax-free', improver_key='test',
                            improver_parameters={}, budget_seconds=30, role='engineer', tools=['read_file'],
                            base_url='http://test/v1', probe={'AX_HARNESS2_ROLE': 'engineer'}, parallel=True)

    def test_direct_and_light_are_one_request_and_never_execute_a_probe(self):
        for depth, prompt in [('direct', ''), ('light', 'Check the source first.')]:
            route = json.dumps({'depth': depth, 'guidance': prompt})
            with self.subTest(depth=depth), patch('urllib.request.urlopen', return_value=answer({'content': route})) as send:
                result = optimize(self.payload)
                send.assert_called_once()
                self.assertNotIn('tools', json.loads(send.call_args.args[0].data))
                self.assertEqual(result['prompt'], prompt)
                self.assertEqual(result['report']['depth'], depth)
                self.assertFalse(result['report']['probes'])

    @unittest.skipUnless(importlib.util.find_spec('harness2'), 'Requires worker SDK')
    def test_two_keep_base_votes_stop_after_one_real_probe(self):
        def send(req, **kwargs):
            if 'tools' not in json.loads(req.data):
                return answer({'content': '{"depth":"full"}'})
            return answer({'tool_calls': [{'function': {'name': 'propose_prompt',
                           'arguments': '{"prompt":"KEEP_BASE","notes":"sufficient"}'}}]})
        with patch('urllib.request.urlopen', side_effect=send), patch('ax_local.worker.delegation.run_probe',
                return_value={'sessionId': 'one', 'answer': 'OK'}) as probe:
            result = optimize(self.payload)
        self.assertEqual(result['requests'], 3)
        self.assertEqual(result['prompt'], '')
        self.assertEqual(result['report']['chosen'], 'base1')
        probe.assert_called_once()

    @unittest.skipUnless(importlib.util.find_spec('harness2'), 'Requires worker SDK')
    def test_distinct_safe_trials_overlap_but_identical_composition_is_reused(self):
        barrier = threading.Barrier(2)
        def probe(task, prompt, **kwargs):
            if prompt in ('A', 'B'):
                barrier.wait(timeout=3)
            return {'sessionId': prompt, 'answer': 'OK ' + prompt}
        proposals = iter(['A', 'B', 'A\n'])
        def send(req, **kwargs):
            body = json.loads(req.data)
            if 'tools' in body:
                return answer({'tool_calls': [{'function': {'name': 'propose_prompt',
                    'arguments': json.dumps({'prompt': next(proposals)})}}]})
            if 'Choose using only' in body['messages'][0]['content']:
                return answer({'content': '```choice\nA\n```\n<why>Verified</why>'})
            return answer({'content': '{"depth":"full","parallel":true}'})
        with patch('urllib.request.urlopen', side_effect=send), \
                patch('ax_local.worker.delegation.run_probe', side_effect=probe) as calls:
            result = optimize(self.payload)
        self.assertEqual(calls.call_count, 3)
        self.assertEqual(result['report']['reused'], 1)
        self.assertEqual(result['requests'], 5)

    def test_ollama_flash_selects_depth_without_reasoning_or_sampling(self):
        self.payload.update(improver_provider='ollama_cloud', improver_model='deepseek-v4.1-flash:1017',
                            improver_parameters={'reasoning_effort': 'max', 'temperature': 1})
        with patch('urllib.request.urlopen', return_value=answer({'content': '{"depth":"direct"}'})) as send:
            optimize(self.payload)
        body = json.loads(send.call_args.args[0].data)
        self.assertEqual(body['reasoning_effort'], 'none')
        self.assertEqual(body['temperature'], 0)
        self.assertEqual(self.payload['improver_parameters'], {'reasoning_effort': 'max', 'temperature': 1})

    def test_invalid_depth_never_authorizes_a_trial_or_addendum(self):
        for message in ({'content': '{"depth":"light","guidance":"propose_prompt"}'},
                        {'content': '{"depth":"light","guidance":"  "}'},
                        {'content': '{"depth":"invented"}'}, {'content': '{"depth":"full"}', 'tool_calls': [{}]}):
            with self.subTest(message=message), patch('urllib.request.urlopen', return_value=answer(message)) as send:
                with self.assertRaises(ValueError):
                    optimize(self.payload)
                send.assert_called_once()
