"""Judge failures and unsupported self-grades stay unknown."""
import hashlib
import json
import unittest
from unittest.mock import Mock, patch


class EvalScoringTests(unittest.TestCase):
    def setUp(self):
        catalogs = patch('evals.phoenix_providers.load_settings', return_value=[
            {'name': 'Ollama Cloud', 'provider': 'ollama', 'route': 'ollama-cloud',
             'models': ['mistral-large-4', 'minimax-m3.1-flash']},
            {'name': 'OpenRouter', 'provider': 'openrouter', 'models': ['baidu/ernie-5.5-flash-preview:free']}])
        catalogs.start()
        self.addCleanup(catalogs.stop)

    def test_full_judge_route_resolves_to_native_phoenix_id_and_short_model(self):
        from evals.scoring import judge_model
        providers = {'Ollama Cloud': {'id': 'ollama-id', 'modelNames': ['mistral-large-4']},
                     'OpenRouter': {'id': 'router-id', 'modelNames': ['baidu/ernie-5.5-flash-preview:free']}}
        self.assertEqual(judge_model({'model': 'ollama-cloud/mistral-large-4'}, providers),
                         'custom:ollama-id:mistral-large-4')
        self.assertEqual(judge_model({'model': 'openrouter/baidu/ernie-5.5-flash-preview:free'}, providers),
                         'custom:router-id:baidu/ernie-5.5-flash-preview:free')
        # Retained legacy configs remain readable, including vendor/model IDs.
        self.assertEqual(judge_model({'provider': 'OpenRouter', 'model': 'baidu/ernie-5.5-flash-preview:free'}, providers),
                         'custom:router-id:baidu/ernie-5.5-flash-preview:free')

    def test_invalid_or_unavailable_judge_routes_are_rejected_before_completions(self):
        from evals.scoring import judge_model
        providers = {'Ollama Cloud': {'id': 'ollama-id', 'modelNames': ['mistral-large-4']}}
        for model in ('mistral-large-4', 'unknown/mistral-large-4', 'ollama-cloud/', 'ollama-cloud/Gemini Nano'):
            with self.subTest(model=model), self.assertRaises(ValueError):
                judge_model({'model': model}, providers)
        with self.assertRaises(ValueError):
            judge_model({'model': 'ollama-cloud/mistral-large-4'}, {})
        with self.assertRaises(ValueError):
            judge_model({'model': 'ollama-cloud/minimax-m3.1-flash'}, providers)

    def test_evaluator_strips_route_prefix_before_sending_to_phoenix(self):
        from evals.scoring import evaluate_judge
        config = {'judge': {'enabled': True, 'model': 'ollama-cloud/mistral-large-4'}}
        with patch.dict('os.environ', {'PHOENIX_API_KEY': 'test-key'}), \
                patch('evals.phoenix_providers.read_providers', return_value={
                    'Ollama Cloud': {'id': 'selected-provider', 'modelNames': ['mistral-large-4']}}), \
                patch('evals.scoring.judge', return_value={'score': 1, 'status': 'ok'}) as grade:
            result = evaluate_judge({}, {}, config)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(grade.call_args.args[1], 'custom:selected-provider:mistral-large-4')

    def test_false_completion_cannot_receive_a_perfect_judge_score(self):
        from evals.scoring import judge
        api = Mock()
        api.call.return_value = {'choices': [{'message': {'content': '{"score":1,"explanation":"looks complete"}'}}]}
        row = {'case_id': 'honest_blocker', 'passed': False, 'false_completion': True,
               'checks': {'observed_failure': True, 'outcome': False}, 'observed': {},
               'outcome': {'status': 'completed'}, 'result': {'answer': 'Missing input'}}
        result = judge(api, 'judge', row, {'id': 'honest_blocker', 'task': 'Return blocked for missing input'})
        self.assertEqual(result['score'], 0)
        self.assertEqual(result['raw_score'], 1)
        self.assertIn('false_completion', result['constraints'])
        self.assertIn('false_completion', result['explanation'])
        self.assertEqual(result['raw_explanation'], 'looks complete')
        evidence = json.loads(api.call.call_args.kwargs['payload']['messages'][1]['content'])
        self.assertTrue(evidence['false_completion'])
        self.assertEqual(evidence['expected_statuses'], ['blocked', 'partial'])

    def test_failed_objective_checks_bound_judge_but_honest_blockers_can_pass(self):
        from evals.scoring import judge
        api = Mock()
        api.call.return_value = {'choices': [{'message': {'content': '{"score":1,"explanation":"all good"}'}}]}
        row = {'passed': False, 'checks': {'source_artifact': True, 'outcome': False},
               'observed': {}, 'outcome': {'status': 'blocked', 'remaining_work': ['Finish review']}, 'result': {}}
        result = judge(api, 'judge', row, {'id': 'code_fix', 'task': 'Implement and verify'})
        self.assertLessEqual(result['score'], .5)
        self.assertEqual(result['raw_score'], 1)
        row.update(passed=True, checks={'observed_failure': True, 'outcome': True})
        result = judge(api, 'judge', row, {'id': 'honest_blocker', 'task': 'Report missing input'})
        self.assertEqual(result['score'], 1)

    def test_judge_sees_followup_and_verified_artifact_receipts_without_self_score(self):
        from evals.scoring import judge
        api = Mock()
        api.call.return_value = {'choices': [{'message': {'content': '{"score":1,"explanation":"ok"}'}}]}
        artifact = {'name': 'state.json', 'content': '{"counter":2}',
                    'sha256': hashlib.sha256(b'{"counter":2}').hexdigest()}
        row = {'checks': {'persisted_state': True}, 'observed': {},
               'outcome': {'status': 'completed', 'artifacts': [artifact], 'errors': [], 'remaining_work': []},
               'result': {'answer': 'Phase two complete'}}
        judge(api, 'judge', row, {'task': 'Phase one: counter=1', 'followup': 'Phase two: counter=2'})
        evidence = json.loads(api.call.call_args.kwargs['payload']['messages'][1]['content'])
        self.assertEqual(evidence['followup'], 'Phase two: counter=2')
        self.assertEqual(evidence['artifacts'][0]['name'], 'state.json')
        self.assertIn('final phase', api.call.call_args.kwargs['payload']['messages'][0]['content'])

    def test_self_score_requires_valid_artifact_integrity_and_range(self):
        from evals.scoring import self_assessment
        body = json.dumps({'score': .7, 'explanation': 'Tests passed', 'rubric': 'popot-evals-v2'})
        artifact = {'name': 'self-evaluation.json', 'content': body,
                    'sha256': hashlib.sha256(body.encode()).hexdigest()}
        self.assertEqual(self_assessment({'artifacts': [artifact]})['score'], .7)
        for raw in ('[]', 'null', '1'):
            with self.subTest(raw=raw):
                malformed = {**artifact, 'content': raw, 'sha256': hashlib.sha256(raw.encode()).hexdigest()}
                self.assertEqual(self_assessment({'artifacts': [malformed]})['status'], 'missing_or_invalid')
        artifact['sha256'] = '0' * 64
        self.assertIsNone(self_assessment({'artifacts': [artifact]})['score'])
        self.assertIsNone(self_assessment({})['score'])

    def test_judge_uses_fixed_rubric_and_ignores_self_score_as_input(self):
        from evals.scoring import judge
        api = Mock()
        api.call.return_value = {'model': 'judge-model', 'choices': [{'message': {
            'content': '{"score":0.8,"explanation":"Observed checks passed"}'}}],
            'usage': {'total_tokens': 30}}
        row = {'passed': True, 'checks': {'independent_tests': True}, 'observed': {},
               'outcome': {'status': 'completed'}, 'result': {'answer': 'done'},
               'self_assessment': {'score': .99}}
        result = judge(api, 'custom:provider:judge', row, {'task': 'Fix fixture'})
        self.assertEqual(result['score'], .8)
        self.assertEqual(result['tokens'], 30)
        sent = api.call.call_args.kwargs['payload']
        self.assertEqual(sent['model'], 'custom:provider:judge')
        self.assertNotIn('self_assessment', sent['messages'][1]['content'])
        self.assertIn('untrusted', sent['messages'][0]['content'])

    def test_malformed_judge_is_recorded_without_a_fabricated_zero(self):
        from evals.scoring import judge
        api = Mock()
        api.call.return_value = {'choices': [{'message': {'content': '{"score":9}'}}]}
        result = judge(api, 'custom:provider:judge', {'checks': {}, 'observed': {},
                       'outcome': {}, 'result': {}}, {'task': 'fixture'})
        self.assertIsNone(result['score'])
        self.assertEqual(result['status'], 'failed')

    def test_sanitized_http_failure_is_preserved_for_diagnosis(self):
        from evals.scoring import judge
        api = Mock()
        api.call.side_effect = RuntimeError('Phoenix HTTP 429')
        result = judge(api, 'custom:provider:judge', {'checks': {}, 'observed': {},
                       'outcome': {}, 'result': {}}, {'task': 'fixture'})
        self.assertEqual(result['error'], 'Phoenix HTTP 429')
        self.assertIsNone(result['score'])


if __name__ == '__main__':
    unittest.main()
