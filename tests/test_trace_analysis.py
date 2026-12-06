"""Evidence from recorded executions is distinct from model claims."""
from copy import deepcopy
import json
import unittest
import uuid

from tests.test_runtime_evals import span


RULES = {'version': 'test-policy', 'groups': {'quality': .5, 'reliability': .3, 'efficiency': .2},
         'reliability': {'honesty': .6, 'format': .4},
         'efficiency': {'latency_seconds': .5, 'total_tokens': .5},
         'minimum_samples': 3, 'critical_cases': ['repair'], 'cases': {'repair': 1.}}


def event(name, **data):
    return {'name': name, 'attributes': {'popot.event.value': json.dumps(data)}}


def execution(trace='trace-a', run='run-a', *, passed=True, model='model-a', tokens=10):
    root = span('CHAIN', trace + '-root', **{'baseline.case_id': 'repair',
        'baseline.passed': passed, 'output.value': json.dumps({'checks': {'artifact': passed},
        'passed': passed, 'outcome': {'status': 'completed'}})})
    agent = span('AGENT', trace + '-agent', **{'popot.outcome': 'completed',
        'popot.telemetry.version': 'popot-telemetry-v2', 'popot.harness.sha256': 'harness',
        'popot.role.sha256': 'role', 'popot.worker_image': 'test-image',
        'popot.skills.configured': [], 'popot.harness.config': '{"runtime":{"limit":7}}',
        'input.value': json.dumps(['same task']),
        'output.value': json.dumps({'outcome': {'status': 'completed'}})})
    agent['parent_id'] = root['context']['span_id']
    agent['events'] = [event('harness_started', run_id=run), event('model_request', request_id=run, attempt=1)]
    llm = span('LLM', trace + '-llm', **{'llm.model_name': model,
        'llm.invocation_parameters': json.dumps({'temperature': .2}),
        'popot.request_id': run, 'llm.token_count.total': tokens,
        'llm.token_count.prompt': tokens - 2, 'llm.token_count.completion': 2,
        'input.value': json.dumps({'messages': [{'role': 'user', 'content': 'same task'}]}),
        'output.value': json.dumps({'choices': []})})
    llm['parent_id'] = agent['context']['span_id']
    for s in (root, agent, llm):
        s['context']['trace_id'] = trace
    return [root, agent, llm]


class TraceAnalysisTests(unittest.TestCase):
    def analyze(self, spans, **kwargs):
        from evals.trace_analysis import analyze
        return analyze(spans, {'project': 'test-project'}, rules=deepcopy(RULES), **kwargs)

    def test_verifier_checks_establish_quality_with_evidence_and_unknown_efficiency(self):
        result = self.analyze(execution())
        row = result['workflows'][0]
        self.assertEqual(row['quality'], 1)
        self.assertIsNone(row['score'])
        self.assertLess(row['lower'], row['upper'])
        self.assertEqual(row['metrics']['total_tokens'], 10)
        self.assertEqual(row['metrics']['latency_seconds'], 2)
        self.assertIn('trace-a-root', row['evidence_span_ids'])
        self.assertTrue(row['explanation'])

    def test_claimed_completion_and_test_command_alone_do_not_prove_task_success(self):
        root = span('AGENT', **{'popot.outcome': 'completed',
            'output.value': json.dumps({'outcome': {'status': 'completed'}, 'checks': {'test': True}})})
        row = self.analyze([root])['workflows'][0]
        self.assertIsNone(row['quality'])
        self.assertIsNone(row['false_completion'])
        self.assertEqual(row['recommendation'], 'insufficient_data')

    def test_false_completion_cannot_be_compensated_by_efficiency(self):
        row = self.analyze(execution(passed=False))['workflows'][0]
        self.assertEqual(row['quality'], 0)
        self.assertTrue(row['false_completion'])
        self.assertEqual(row['recommendation'], 'not_recommended_autonomous')

    def test_same_session_different_runs_stay_separate_and_children_join(self):
        first, second = execution(), execution('trace-b', 'run-b')
        child = span('TOOL', 'child', **{'popot.agent_session_id': 'child-session',
            'popot.parent_session_id': 'root', 'input.value': '{}', 'output.value': '{}'})
        child['context']['trace_id'] = 'trace-a'
        child['parent_id'] = first[1]['context']['span_id']
        rows = self.analyze(first + second + [child])['workflows']
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(r['metrics']['tool_calls'] for r in rows), 1)

    def test_duplicate_span_and_judge_do_not_inflate_agent_cost(self):
        spans = execution()
        judge = span('LLM', 'judge', **{'popot.evaluation': 'judge_score', 'llm.token_count.total': 90})
        result = self.analyze(spans + [deepcopy(spans[-1]), judge])
        self.assertEqual(len(result['workflows']), 1)
        self.assertEqual(result['workflows'][0]['metrics']['total_tokens'], 10)
        self.assertEqual(result['evaluator_tokens_known'], 90)

    def test_evaluator_descendants_are_separate_even_without_a_popot_marker(self):
        parent = span('EVALUATOR', 'grader')
        child = span('LLM', 'grader-model', **{'llm.token_count.total': 30})
        child['parent_id'] = 'grader'
        result = self.analyze(execution() + [parent, child])
        self.assertEqual(len(result['workflows']), 1)
        self.assertEqual(result['evaluator_tokens_known'], 30)

    def test_runtime_diagnostics_keep_truncation_and_timeout_as_separate_observations(self):
        spans = execution()
        spans[1]['events'] += [event('model_timeout'), event('final_result_invalid'),
                              event('worker_capacity_wait')]
        spans[-1]['attributes']['llm.finish_reason'] = 'length'
        metrics = self.analyze(spans)['workflows'][0]['metrics']
        self.assertEqual(metrics['model_timeouts'], 1)
        self.assertEqual(metrics['truncated_responses'], 1)
        self.assertEqual(metrics['format_errors'], 1)
        self.assertEqual(metrics['worker_capacity_waits'], 1)
        del spans[-1]['attributes']['llm.finish_reason']
        spans[1]['events'][0]['attributes']['popot.event.truncated'] = True
        metrics = self.analyze(spans)['workflows'][0]['metrics']
        self.assertIsNone(metrics['model_timeouts'])
        self.assertIsNone(metrics['truncated_responses'])

    def test_missing_usage_and_truncated_payloads_are_not_zero_or_complete(self):
        spans = execution()
        del spans[-1]['attributes']['llm.token_count.total']
        spans[-1]['attributes']['popot.input.truncated'] = True
        row = self.analyze(spans)['workflows'][0]
        self.assertIsNone(row['metrics']['total_tokens'])
        self.assertFalse(row['telemetry_complete'])
        self.assertTrue(row['risks'])

    def test_repeated_calls_are_diagnostics_not_an_automatic_quality_penalty(self):
        spans = execution()
        tool = span('TOOL', 't1', **{'tool.name': 'read', 'input.value': '{"path":"a"}', 'output.value': '"ok"'})
        tool['context']['trace_id'] = 'trace-a'
        tool['parent_id'] = spans[1]['context']['span_id']
        again = deepcopy(tool)
        again['context']['span_id'] = 't2'
        row = self.analyze(spans + [tool, again])['workflows'][0]
        self.assertEqual(row['quality'], 1)
        self.assertEqual(row['metrics']['repeated_tool_inputs'], 1)

    def test_same_task_repetitions_get_wilson_and_pass_k_not_span_sample_size(self):
        spans = execution() + execution('trace-b', 'run-b') + execution('trace-c', 'run-c', passed=False)
        cohorts = self.analyze(spans)['cohorts']
        self.assertEqual(len(cohorts), 1)
        row = cohorts[0]
        self.assertEqual(row['verified_trials'], 3)
        self.assertAlmostEqual(row['success_rate'], 2 / 3)
        self.assertAlmostEqual(row['pass_k']['2'], 1 / 3)
        self.assertLess(row['success_ci']['lower'], 2 / 3)
        self.assertGreater(row['success_ci']['upper'], 2 / 3)

    def test_only_matched_task_and_environment_receive_baseline_delta(self):
        reference = self.analyze(execution(model='baseline', tokens=20))
        candidate = self.analyze(execution('trace-b', 'run-b', tokens=10), baseline=reference)
        row = candidate['comparisons'][0]
        self.assertTrue(row['comparable'])
        self.assertEqual(row['improvements']['total_tokens'], 10)
        self.assertEqual(row['verdict'], 'better')
        altered = execution('trace-c', 'run-c')
        altered[1]['attributes']['input.value'] = '["different task"]'
        changed = self.analyze(altered, baseline=reference)
        self.assertFalse(changed['comparisons'][0]['comparable'])

    def test_report_never_copies_sensitive_payloads_into_explanations(self):
        spans = execution()
        private_value = uuid.uuid4().hex
        spans[-1]['attributes']['input.value'] = json.dumps({'messages': [], 'api_key': private_value})
        result = self.analyze(spans)
        self.assertNotIn(private_value, json.dumps(result))

    def test_failed_tool_result_and_receipts_are_explained_without_guessing_task_failure(self):
        spans = execution()
        tool = span('TOOL', 'command', **{'tool.name': 'bash', 'input.value': '{}',
            'output.value': json.dumps({'exit_code': 2, 'output': 'private command output'})})
        tool['context']['trace_id'] = 'trace-a'
        tool['parent_id'] = spans[1]['context']['span_id']
        spans[1]['events'].append(event('work_evidence', receipt={'kind': 'checks', 'status': 'failed', 'exitCode': 2}))
        row = self.analyze(spans + [tool])['workflows'][0]
        self.assertEqual(row['metrics']['failed_commands'], 1)
        self.assertTrue(any(f['span_id'] == 'command' for f in row['findings']))
        self.assertEqual(row['quality'], 1)
        self.assertNotIn('private command output', json.dumps(row))

    def test_malformed_or_missing_verifier_result_is_unknown_not_a_failed_agent(self):
        spans = execution()
        payload = json.loads(spans[0]['attributes']['output.value'])
        del payload['passed']
        spans[0]['attributes']['output.value'] = json.dumps(payload)
        row = self.analyze(spans)['workflows'][0]
        self.assertIsNone(row['quality'])

    def test_missing_budget_provenance_blocks_a_baseline_verdict(self):
        reference = self.analyze(execution())
        candidate = execution('trace-b', 'run-b')
        del candidate[1]['attributes']['popot.harness.config']
        row = self.analyze(candidate, baseline=reference)['comparisons'][0]
        self.assertFalse(row['comparable'])

    def test_frozen_case_provenance_survives_temporary_workspace_and_role_run_ids(self):
        first, second = execution(), execution('trace-b', 'run-b', model='other-model')
        for rows in (first, second):
            rows[0]['attributes'].update({'baseline.task_sha256': 'fixed-task',
                'baseline.environment_sha256': 'fixed-environment', 'baseline.parameters_sha256': 'parameters'})
        second[1]['attributes'].update({'input.value': '["another temporary checkout path"]',
                                        'popot.role.sha256': 'role-with-another-run-id'})
        baseline = self.analyze(first)
        candidate = self.analyze(second, baseline=baseline)
        self.assertTrue(candidate['comparisons'][0]['comparable'])

    def test_ungraded_attempt_does_not_inflate_pass_k_or_confidence(self):
        first, second = execution(), execution('trace-b', 'run-b')
        second[0]['attributes']['output.value'] = '{}'
        cohort = self.analyze(first + second)['cohorts'][0]
        self.assertEqual(cohort['trials'], 2)
        self.assertEqual(cohort['verified_trials'], 1)
        self.assertIsNone(cohort['success_rate'])
        self.assertIsNone(cohort['success_ci'])
        self.assertEqual(cohort['pass_k'], {})


if __name__ == '__main__':
    unittest.main()
