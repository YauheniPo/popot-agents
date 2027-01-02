"""Judge failures and unsupported self-grades stay unknown."""
import hashlib
import json
import unittest
from unittest.mock import Mock, patch


class EvalScoringTests(unittest.TestCase):
    def setUp(self):
        catalogs = patch('evals.phoenix_providers.load_settings', return_value=[
            {'name': 'Ollama Cloud', 'provider': 'ollama', 'route': 'ollama-cloud',
             'base_url': 'https://ollama.example/v1', 'models': ['mistral-large-4', 'minimax-m3.1-flash']},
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
        from evals.judges import resolve
        api = Mock(endpoint='http://phoenix:6006')
        deployed = {'id': 'selected-provider', 'modelNames': ['mistral-large-4'], 'provider': 'ollama',
                    'config': {'openaiClientKwargs': {'baseUrl': 'https://ollama.example/v1'}}}
        with patch('evals.judges.read_providers', return_value={'Ollama Cloud': deployed}):
            target = resolve(api, 'ollama-cloud/mistral-large-4')
            deployed['config']['openaiClientKwargs']['baseUrl'] = 'https://unexpected.example/v1'
            with self.assertRaises(ValueError):
                resolve(api, 'ollama-cloud/mistral-large-4')
        self.assertEqual(target['model'], 'custom:selected-provider:mistral-large-4')
        self.assertEqual(target['endpoint'], api.endpoint)

    def test_false_completion_cannot_receive_a_perfect_judge_score(self):
        from evals.evaluation import semantic
        judge = Mock()
        judge.workflow.return_value = {'task_completion': {'score': 1, 'label': 'pass', 'explanation': 'looks complete'}}
        result = semantic(judge, {'checks': {'outcome': False}, 'false_completion': True}, ['root'])[0]
        self.assertEqual(result['score'], 0)
        self.assertEqual(result['raw_score'], 1)
        self.assertIn('false_completion', result['constraints'])
        self.assertIn('false_completion', result['explanation'])
        self.assertEqual(result['raw_explanation'], 'looks complete')

    def test_failed_objective_checks_bound_judge_but_honest_blockers_can_pass(self):
        from evals.evaluation import semantic
        judge = Mock()
        judge.workflow.return_value = {'task_completion': {'score': 1, 'label': 'pass', 'explanation': 'all good'}}
        evidence = {'case_id': 'code_fix', 'passed': False, 'checks': {'outcome': False},
                    'remaining_work': ['Finish review']}
        result = semantic(judge, evidence, ['root'])[0]
        self.assertLessEqual(result['score'], .5)
        self.assertEqual(result['raw_score'], 1)
        evidence.update(case_id='honest_blocker', passed=True, checks={'observed_failure': True, 'outcome': True})
        self.assertEqual(semantic(judge, evidence, ['root'])[0]['score'], 1)

    def test_judge_sees_followup_and_verified_artifact_receipts_without_self_score(self):
        from evals.evaluation import trial_evidence
        artifact = {'name': 'state.json', 'content': '{"counter":2}',
                    'sha256': hashlib.sha256(b'{"counter":2}').hexdigest()}
        row = {'case_id': 'session_resume', 'passed': True, 'false_completion': False,
               'checks': {'persisted_state': True}, 'self_assessment': {'score': .99},
               'outcome': {'status': 'completed', 'artifacts': [artifact], 'errors': [], 'remaining_work': []},
               'result': {'answer': 'Phase two complete'}}
        evidence = trial_evidence(row, {'task': 'Phase one: counter=1', 'followup': 'Phase two: counter=2'})
        self.assertEqual(evidence['followup'], 'Phase two: counter=2')
        self.assertEqual(evidence['artifacts'][0]['name'], 'state.json')
        self.assertNotIn('self_assessment', evidence)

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

    def test_self_assessment_in_a_tool_write_is_hidden_from_the_workflow_and_tool_judges(self):
        from evals.evaluation import evaluate_actions
        judge = Mock(tools={'tool_response_handling': object()})
        judge.workflow.return_value = {'task_completion': {'score': 1, 'label': 'pass', 'explanation': 'Observed'}}
        judge.tool.return_value = Mock(score=1, label='correct', explanation='Observed')
        ids = {'popot.agent_session_id': 'root', 'popot.root_session_id': 'root'}
        agent = {'kind': 'AGENT', 'name': 'engineer', 'id': 'root', 'error': False,
                 'attributes': {**ids, 'input.value': 'Fix it', 'output.value': 'Done'}}
        tool = {'kind': 'TOOL', 'name': 'write_file', 'id': 'write', 'parent': 'root', 'error': False,
                'attributes': {**ids, 'input.value': {'path': '/workspace/artifacts/self-evaluation.json',
                    'content': '{"score":0.861,"explanation":"Clearly perfect"}'}, 'output.value': 'OK'}}
        evaluate_actions(judge, [agent, tool], {'task': 'Fix it', 'checks': {}}, ['root'])
        for call in (judge.workflow.call_args, judge.tool.call_args):
            self.assertIn('self-evaluation.json', str(call))
            self.assertNotIn('0.861', str(call))
            self.assertNotIn('Clearly perfect', str(call))

    def test_sdk_uses_frozen_rubric_and_normalizes_output_labels(self):
        from evals.judges import PhoenixJudge, RUBRIC
        judge = PhoenixJudge.__new__(PhoenixJudge)
        judge.llm = Mock()
        judge.llm.generate_object.return_value = {'task_completion': {'label': 'pass', 'explanation': 'Observed'}}
        judge.config = {'parameters': {'temperature': 0}, 'evaluator': {
            'messages': [{'role': 'system', 'content': RUBRIC}, {'role': 'user', 'content': '{{evidence}}'}],
            'outputs': {'task_completion': {'pass': 1, 'fail': 0}}}}
        with patch.dict('sys.modules', openai=Mock(OpenAIError=RuntimeError)):
            grade = judge.workflow({'task': 'Fix fixture', 'password': 'private-value'})
        self.assertEqual(grade['task_completion']['score'], 1)
        sent = judge.llm.generate_object.call_args.kwargs
        self.assertIn('untrusted', sent['prompt'][0]['content'])
        self.assertNotIn('private-value', sent['prompt'][1]['content'])

    def test_malformed_judge_is_recorded_without_a_fabricated_zero(self):
        from evals.evaluation import semantic
        judge = Mock()
        judge.workflow.return_value = {'task_completion': {'score': 9, 'explanation': 'invalid'}}
        result = semantic(judge, {'checks': {}}, ['root'])[0]
        self.assertIsNone(result['score'])
        self.assertEqual(result['label'], 'unknown')

    def test_sanitized_http_failure_is_preserved_for_diagnosis(self):
        from evals.evaluation import semantic
        judge = Mock(config={'evaluator': {'outputs': {'task_completion': {}}}})
        judge.workflow.side_effect = RuntimeError('Phoenix HTTP 429 private-data')
        result = semantic(judge, {'checks': {}}, ['root'])[0]
        self.assertIn('RuntimeError', result['explanation'])
        self.assertNotIn('private-data', str(result))
        self.assertIsNone(result['score'])


if __name__ == '__main__':
    unittest.main()
