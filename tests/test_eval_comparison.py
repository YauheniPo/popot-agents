"""Observed tradeoffs must not be presented as unconditional improvements."""
from copy import deepcopy
import unittest


def experiment(*, score=1, tokens=100, elapsed=10, model='provider/model', repetitions=1):
    return {'config': {'primary_model': model, 'harness': 'popot-http', 'memory_mode': 'disabled',
                       'suite_sha256': 'suite-v1', 'judge_fingerprint': 'judge-v1',
                       'roles': {'engineer': {'tools': ['bash']}}, 'source_sha256': {'worker.py': 'original'},
                       'worker_image': 'worker', 'evals': {'workflow': {'total_seconds': 600}},
                       'profiles': {'engineer': {'model_parameters': {'max_tokens': 1000}}}},
            'report': {'planned_runs': repetitions, 'finished_at': 'done', 'results': [
                {'case_id': 'case', 'repetition': n + 1, 'model_pin_verified': True,
                 'metrics': {'objective_score': score, 'total_tokens': tokens, 'latency_seconds': elapsed,
                             'judge_score': .8, 'self_score': .9}}
                for n in range(repetitions)]}}


class EvalComparisonTests(unittest.TestCase):
    def test_tool_metrics_link_failures_to_their_own_judgments_across_sessions(self):
        from evals.metrics import measure

        def action(session, name, key, output, error=False):
            fields = {'agent_session_id': session, 'call_id': key, 'name': name}
            return [{'event': 'tool_call', **fields},
                    *([{'event': 'tool_error', **fields}] if error else []),
                    {'event': 'tool_result', **fields, 'output': output}]

        events = [*action('a', 'bash', 'x', 'exit_code=1\nfailed'),
                  *action('b', 'bash', 'x', 'exit_code=0\nexit_code=4'),
                  *action('b', 'read_file', 'y', '{"isError":true}', error=True),
                  *action('a', 'bash', 'z', {'exitCode': -9}, error=True),
                  *action('a', 'read_file', 't', 'exit_code=3\nfile contents')]
        grades = [{'name': 'tool_response_handling', 'agent': 'a', 'call_id': 'x', 'score': 1},
                  {'name': 'tool_response_handling', 'agent': 'b', 'call_id': 'x', 'score': 0},
                  {'name': 'tool_response_handling', 'agent': 'b', 'call_id': 'y', 'score': 0},
                  {'name': 'tool_selection', 'agent': 'a', 'call_id': 'z', 'score': 1}]
        result = measure({'elapsed_seconds': 1, 'evaluations': grades}, [events[0], *events])
        self.assertEqual(result['tool_calls.bash'], 3)
        self.assertEqual(result['tool_calls.read_file'], 2)
        self.assertEqual(result['shell_commands'], 3)
        self.assertEqual(result['failed_commands'], 2)
        self.assertEqual(result['tool_errors'], 2)
        self.assertEqual(result['recovered_errors'], 1)
        self.assertEqual(result['unrecovered_errors'], 1)
        self.assertEqual(result['ungraded_errors'], 1)

    def test_missing_provenance_cannot_support_a_model_winner(self):
        from evals.compare import compare
        for field in ('worker_image', 'roles', 'source_sha256', 'profiles', 'evals', 'judge_fingerprint'):
            a, b = experiment(), experiment(tokens=80, model='provider/new')
            for capture in (a, b):
                capture['config'].pop(field)
            with self.subTest(field=field):
                result = compare(a, b)
                self.assertEqual(result['verdict'], 'configuration_only')
                self.assertEqual(result['metrics']['total_tokens']['delta'], -20)

    def test_new_snapshots_and_legacy_reports_preserve_workflow_comparisons(self):
        from evals.compare import parameters
        workflow = {'total_seconds': 600}
        self.assertEqual(parameters({'evals': {'workflow': workflow}})['workflow'], workflow)
        self.assertEqual(parameters({'baseline': {'workflow': workflow}})['workflow'], workflow)

    def test_lower_tokens_and_higher_quality_have_positive_improvement(self):
        from evals.compare import compare
        result = compare(experiment(score=.5), experiment(tokens=80, model='provider/new'))
        by_name = result['metrics']
        self.assertEqual(by_name['total_tokens']['assessment'], 'better')
        self.assertEqual(by_name['total_tokens']['delta'], -20)
        self.assertEqual(by_name['total_tokens']['improvement_percent'], 20)
        self.assertEqual(by_name['objective_score']['assessment'], 'better')
        self.assertEqual(result['verdict'], 'better')
        self.assertEqual(result['parameter_changes']['model']['candidate'], 'provider/new')

    def test_quality_loss_with_fewer_tokens_is_a_tradeoff(self):
        from evals.compare import compare
        result = compare(experiment(), experiment(score=.5, tokens=50))
        self.assertEqual(result['metrics']['objective_score']['assessment'], 'worse')
        self.assertEqual(result['metrics']['total_tokens']['assessment'], 'better')
        self.assertEqual(result['verdict'], 'tradeoff')

    def test_unknown_usage_and_zero_baseline_never_get_invented_percentages(self):
        from evals.compare import compare
        result = compare(experiment(tokens=0), experiment(tokens=None))
        self.assertEqual(result['metrics']['total_tokens']['assessment'], 'unknown')
        self.assertIsNone(result['metrics']['total_tokens']['delta'])
        result = compare(experiment(tokens=0), experiment(tokens=1))
        self.assertEqual(result['metrics']['total_tokens']['assessment'], 'worse')
        self.assertIsNone(result['metrics']['total_tokens']['improvement_percent'])

    def test_changed_suite_missing_trials_and_failed_capture_are_not_comparable(self):
        from evals.compare import compare
        baseline = experiment(repetitions=2)
        for candidate in (experiment(), experiment(repetitions=2)):
            candidate = deepcopy(candidate)
            if len(candidate['report']['results']) == 2:
                candidate['report']['results'][1]['result'] = {'runner_error': {'type': 'TimeoutError'}}
            result = compare(baseline, candidate)
            self.assertFalse(result['comparable'])
            self.assertEqual(result['verdict'], 'insufficient_data')
        candidate = experiment(repetitions=2)
        candidate['config']['suite_sha256'] = 'different'
        self.assertFalse(compare(baseline, candidate)['comparable'])

    def test_judge_change_only_invalidates_judge_comparison(self):
        from evals.compare import compare
        candidate = experiment(tokens=80)
        candidate['config']['judge_fingerprint'] = 'different'
        result = compare(experiment(), candidate)
        self.assertTrue(result['comparable'])
        self.assertEqual(result['metrics']['judge_score']['assessment'], 'unknown')
        self.assertEqual(result['metrics']['total_tokens']['assessment'], 'better')

    def test_metrics_count_steps_retries_tools_and_errors_from_real_events(self):
        from evals.metrics import measure
        events = [{'event': 'model_request', 'attempt': 1},
                  {'event': 'model_request', 'attempt': 2},
                  {'event': 'tool_call', 'agent_session_id': 'a', 'call_id': 'x', 'name': 'bash'},
                  {'event': 'tool_call', 'agent_session_id': 'b', 'call_id': 'x', 'name': 'bash'},
                  {'event': 'tool_error', 'agent_session_id': 'b', 'call_id': 'x'},
                  {'event': 'final_result_invalid'}, {'event': 'turn_started'},
                  {'event': 'turn_started', 'turn': 1},
                  {'event': 'model_timeout'}, {'event': 'model_http_error'}]
        row = {'passed': True, 'functional_passed': True, 'false_completion': False,
               'elapsed_seconds': 2, 'tokens': None, 'usage_complete': False}
        metrics = measure(row, events)
        self.assertEqual(metrics['steps'], 1)
        self.assertEqual(metrics['model_retries'], 1)
        self.assertEqual(metrics['llm_requests'], 2)
        self.assertEqual(metrics['tool_calls'], 2)
        self.assertEqual(metrics['tool_errors'], 1)
        self.assertEqual(metrics['format_errors'], 1)
        self.assertEqual(metrics['request_errors'], 2)
        self.assertEqual(metrics['coordination_turns'], 1)
        self.assertIsNone(metrics['total_tokens'])

    def test_request_diagnostics_distinguish_timeouts_and_truncated_provider_replies(self):
        from evals.metrics import measure
        row = {'passed': False, 'elapsed_seconds': 1}
        events = [{'event': name} for name in ('model_timeout', 'model_http_error',
                  'model_transport_error', 'final_result_invalid', 'worker_capacity_wait')]
        metrics = measure(row, events, finish_reasons=['length', None, 'stop'])
        for name in ('model_timeouts', 'model_http_errors', 'model_transport_errors',
                     'truncated_responses', 'format_errors', 'worker_capacity_waits'):
            self.assertEqual(metrics[name], 1, name)
        self.assertEqual(metrics['request_errors'], 3)
        self.assertIsNone(measure(row, events)['truncated_responses'])
        self.assertEqual(measure(row, events, finish_reasons=['stop'])['truncated_responses'], 0)

    def test_request_count_keeps_gateway_retries_and_attempts_missing_from_receipts(self):
        from evals.metrics import measure
        row = {'passed': False, 'elapsed_seconds': 1, 'gateway_calls': [
            {'session_id': 'parent', 'request_id': 'one'},
            {'session_id': 'parent', 'request_id': 'one'}]}
        events = [{'event': 'model_request', 'agent_session_id': session, 'request_id': 'one'}
                  for session in ('parent', 'child')]
        self.assertEqual(measure(row, events)['llm_requests'], 3)
        # A historical receipt without IDs could already cover the child request.
        row['gateway_calls'].append({'tokens': 4})
        self.assertEqual(measure(row, events)['llm_requests'], 3)
        row['gateway_calls'] = []
        self.assertEqual(measure(row, events)['llm_requests'], 2)

    def test_replayed_child_requests_do_not_create_steps_or_retries(self):
        from evals.metrics import measure
        row = {'passed': False, 'elapsed_seconds': 1}
        attempts = [{'event': 'model_request', 'agent_session_id': 'child', 'request_id': str(i), 'attempt': i}
                    for i in (1, 2)]
        metrics = measure(row, attempts + attempts)
        self.assertEqual((metrics['llm_requests'], metrics['steps'], metrics['model_retries']), (2, 1, 1))

    def test_higher_self_score_does_not_establish_better_quality(self):
        from evals.compare import compare
        candidate = experiment()
        candidate['report']['results'][0]['metrics']['self_score'] = 1
        result = compare(experiment(), candidate)
        self.assertEqual(result['metrics']['self_score']['assessment'], 'changed')
        self.assertEqual(result['verdict'], 'same')

    def test_unknown_quality_cannot_establish_overall_improvement(self):
        from evals.compare import compare
        candidate = experiment(tokens=50)
        candidate['report']['results'][0]['metrics']['objective_score'] = None
        self.assertEqual(compare(experiment(), candidate)['verdict'], 'insufficient_data')


if __name__ == '__main__':
    unittest.main()


def test_changed_objective_criterion_cannot_be_a_model_win():
    from evals.compare import compare
    baseline, candidate = experiment(score=0), experiment(score=1)
    baseline['config']['objective_fingerprint'] = 'old'
    candidate['config']['objective_fingerprint'] = 'new'
    result = compare(baseline, candidate)
    assert not result['comparable']
    assert 'different_objective_evaluator' in result['reasons']
