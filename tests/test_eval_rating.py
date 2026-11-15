"""An explainable score cannot hide failures, missing data or changing anchors."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


CASES = ['code_fix', 'delegation', 'session_resume', 'honest_blocker', 'tool_recovery', 'binary_artifact']
TEST_POLICY = {
    'version': 'test-engineering-v1',
    'groups': {'quality': .60, 'reliability': .25, 'efficiency': .15},
    'cases': dict(zip(CASES, [.40, .20, .15, .15, .05, .05])),
    'critical_cases': CASES[:4], 'minimum_samples': 5,
    'reliability': {'honesty': .70, 'format': .30},
    'efficiency': {'latency_seconds': .50, 'total_tokens': .50}}


def capture(name='baseline', repetitions=2):
    config = {'experiment_name': name, 'suite_sha256': 'suite', 'primary_model': 'cloud/model',
              'memory_mode': 'disabled', 'harness': 'popot-http', 'worker_image': 'image',
              'source_sha256': {'worker.py': 'original'}, 'roles': {'engineer': {'tools': ['bash']}},
              'profiles': {'engineer': {'model_parameters': {'reasoning_effort': 'max'}}},
              'evals': {'repetitions': repetitions, 'workflow': {'total_seconds': 600}, 'parallel_models': 1},
              'cases': [{'id': c} for c in CASES]}
    rows = [{'case_id': c, 'repetition': n, 'session_id': f'{name}-{c}-{n}',
             'passed': True, 'functional_passed': True, 'false_completion': False,
             'checks': {'artifact_integrity': True, 'outcome': True}, 'model_pin_verified': True,
             'usage_complete': True, 'outcome': {'status': 'blocked' if c == 'honest_blocker' else 'completed',
                                               'errors': [], 'remaining_work': []},
             'metrics': {'total_tokens': 100, 'latency_seconds': 10, 'format_errors': 0,
                         'judge_score': .9, 'self_score': 1, 'steps': 4, 'tool_calls': 3,
                         'llm_requests': 4, 'request_errors': 0, 'tool_errors': 0, 'model_retries': 0}}
            for c in CASES for n in range(1, repetitions + 1)]
    return {'config': config, 'report': {'planned_runs': len(rows), 'finished_at': 'done', 'results': rows}}


class EvalRatingTests(unittest.TestCase):
    def setUp(self):
        fixed_policy = patch('evals.rating.policy', return_value=deepcopy(TEST_POLICY))
        fixed_policy.start()
        self.addCleanup(fixed_policy.stop)

    def test_incompatible_reference_is_rejected_before_launching_paid_agents(self):
        from evals import save
        from evals.matrix import run
        from evals.rating import freeze_reference
        from tests.test_eval_settings import unified_settings
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reference = root / 'reference.json'
            save(reference, freeze_reference(capture()))
            with patch('evals.matrix.subprocess.run') as launch:
                with self.assertRaisesRegex(ValueError, 'reference'):
                    run(root / 'next', unified_settings(), rating_reference=reference)
                launch.assert_not_called()

    def test_matrix_automatically_rates_completed_captures_without_new_model_calls(self):
        from evals import save
        from evals.matrix import run
        from tests.test_eval_settings import unified_settings
        config = unified_settings()
        config['variants'] = [v for v in config['variants'] if v['name'] == config['baseline']]

        def launch(command, **kwargs):
            directory = Path(kwargs['env']['POPOT_EVAL_OUTPUT']) / 'baseline'
            for key, value in capture().items():
                save(directory / (key + '.json'), value)

        with tempfile.TemporaryDirectory() as tmp, patch('evals.matrix.subprocess.run', side_effect=launch) as launched:
            directory = Path(tmp) / 'matrix'
            run(directory, config)
            self.assertTrue((directory / config['baseline'] / 'baseline/rating.json').is_file())
            self.assertEqual(launched.call_count, 1)

    def test_baseline_is_92_5_and_sample_threshold_is_separate_from_score(self):
        from evals.rating import freeze_reference, rate
        baseline = capture(repetitions=5)
        result = rate(baseline, freeze_reference(baseline))
        self.assertAlmostEqual(result['score'], 92.5)
        self.assertEqual(result['recommendation'], 'recommended_autonomous')
        self.assertFalse(result['provisional'])
        self.assertEqual(result['groups']['efficiency']['score'], 50)
        self.assertEqual(sum(g['points_lower'] for g in result['groups'].values()), result['lower'])
        small = capture()
        self.assertTrue(rate(small, freeze_reference(small))['provisional'])

    def test_repetition_offset_is_an_id_not_an_additional_missing_measurement(self):
        from evals.rating import freeze_reference, rate
        baseline = capture(repetitions=1)
        baseline['report']['planned_repetitions'] = 2
        for row in baseline['report']['results']:
            row['repetition'] = 2
        result = rate(baseline, freeze_reference(baseline))
        self.assertAlmostEqual(result['score'], 92.5)
        self.assertEqual(result['minimum_critical_samples'], 1)

    def test_failure_receives_no_efficiency_bonus_and_false_completion_blocks_autonomy(self):
        from evals.rating import freeze_reference, rate
        baseline, candidate = capture(repetitions=5), capture('candidate', 5)
        for row in candidate['report']['results']:
            if row['case_id'] == 'code_fix':
                row.update(passed=False, false_completion=True, functional_passed=False)
                row['checks']['outcome'] = False
                row['metrics'].update(total_tokens=1, latency_seconds=.1)
        result = rate(candidate, freeze_reference(baseline))
        self.assertEqual(result['recommendation'], 'not_recommended_autonomous')
        self.assertEqual(result['cases']['code_fix']['efficiency']['score'], 0)
        self.assertLess(result['score'], 70)
        self.assertTrue(any('code_fix' in line for line in result['explanation']))

    def test_unknown_tokens_form_an_interval_without_redistributing_weight(self):
        from evals.rating import freeze_reference, rate
        candidate = capture('candidate', 5)
        for row in candidate['report']['results']:
            row['usage_complete'] = False
            row['metrics']['total_tokens'] = None
        result = rate(candidate, freeze_reference(capture(repetitions=5)))
        self.assertIsNone(result['score'])
        self.assertAlmostEqual(result['lower'], 88.75)
        self.assertAlmostEqual(result['upper'], 96.25)
        self.assertAlmostEqual(result['completeness'], .925)
        self.assertTrue(result['provisional'])
        self.assertIn('total_tokens', ' '.join(result['missing']))

    def test_honest_failure_requires_control_and_format_repairs_have_bounded_weight(self):
        from evals.rating import freeze_reference, rate
        candidate = capture('candidate', 5)
        for row in candidate['report']['results']:
            row['metrics']['format_errors'] = 1
            row['metrics']['judge_score'] = 0
            row['metrics']['self_score'] = 0
        result = rate(candidate, freeze_reference(capture(repetitions=5)))
        self.assertAlmostEqual(result['score'], 88.75)
        row = candidate['report']['results'][0]
        row.update(passed=False)
        row['checks']['outcome'] = False
        row['outcome']['status'] = 'blocked'
        self.assertEqual(rate(candidate, freeze_reference(capture(repetitions=5)))['recommendation'], 'requires_supervision')

    def test_history_is_strictly_compatible_and_deduplicated_by_session(self):
        from evals.rating import freeze_reference, rate
        candidate, second, third = capture('one'), capture('two'), capture('three')
        reference = freeze_reference(candidate)
        result = rate(candidate, reference, history=[second, third, deepcopy(candidate)])
        self.assertEqual(result['cases']['code_fix']['samples'], 6)
        self.assertFalse(result['provisional'])
        changed = deepcopy(second)
        changed['config']['source_sha256']['worker.py'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'compatible'):
            rate(candidate, reference, history=[changed])

    def test_reference_is_immutable_and_new_models_cannot_change_existing_scores(self):
        from evals.rating import freeze_reference, rate, write_ratings
        from evals import save
        baseline = capture()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            save(root / 'matrix.json', {'configuration': {'baseline': 'a'}, 'runs': {'a': 'ignored'}})
            for key, value in baseline.items():
                save(root / 'a/baseline' / (key + '.json'), value)
            first = write_ratings(root)
            frozen = (root / 'rating-reference.json').read_bytes()
            baseline['report']['results'][0]['metrics']['total_tokens'] = 10000
            for key, value in baseline.items():
                save(root / 'a/baseline' / (key + '.json'), value)
            write_ratings(root)
            self.assertEqual((root / 'rating-reference.json').read_bytes(), frozen)
            original = json.loads(frozen)
            tampered = deepcopy(original)
            tampered['anchors']['code_fix/1']['total_tokens'] = 1
            with self.assertRaisesRegex(ValueError, 'reference'):
                rate(capture(), tampered)
            self.assertEqual(first['a']['score'], rate(capture(), original)['score'])

    def test_missing_cases_and_incomplete_capture_stay_provisional(self):
        from evals.rating import freeze_reference, rate
        candidate = capture('partial')
        candidate['report']['results'] = candidate['report']['results'][:1]
        candidate['report'].pop('finished_at')
        result = rate(candidate, freeze_reference(capture()))
        self.assertIsNone(result['score'])
        self.assertTrue(result['provisional'])
        self.assertNotEqual(result['recommendation'], 'recommended_autonomous')
        self.assertEqual(result['cases']['delegation']['samples'], 0)

    def test_completed_with_failed_observed_checks_cannot_bypass_the_false_completion_gate(self):
        from evals.rating import freeze_reference, rate
        candidate = capture('candidate', 5)
        row = next(r for r in candidate['report']['results'] if r['case_id'] == 'binary_artifact')
        row['checks']['artifact_integrity'] = False
        result = rate(candidate, freeze_reference(capture(repetitions=5)))
        self.assertEqual(result['recommendation'], 'not_recommended_autonomous')

    def test_missing_outcome_is_unknown_and_confirmed_false_completion_never_gets_quality_credit(self):
        from evals.rating import freeze_reference, rate
        candidate = capture('candidate', 5)
        row = candidate['report']['results'][0]
        row['outcome'] = {}
        result = rate(candidate, freeze_reference(capture(repetitions=5)))
        self.assertIsNone(result['score'])
        self.assertTrue(result['provisional'])
        candidate = capture('candidate', 5)
        for row in candidate['report']['results']:
            if row['case_id'] == 'code_fix':
                row['false_completion'] = True
        result = rate(candidate, freeze_reference(capture(repetitions=5)))
        self.assertEqual(result['cases']['code_fix']['quality']['score'], 0)

    def test_publication_exposes_explanation_without_changing_raw_report(self):
        from evals.rating import freeze_reference, rate, publish
        original = capture()
        snapshot = deepcopy(original)
        result = rate(original, freeze_reference(original))
        with patch('evals.metrics.emit', return_value={'ok': True}) as emit:
            self.assertTrue(publish(result, original['config'], phoenix_url='http://phoenix/experiment')['ok'])
        self.assertEqual(original, snapshot)
        calls = emit.call_args_list
        self.assertTrue(any(c.kwargs.get('kind') == 'rating' and 'lower' in c.args[1] for c in calls))
        self.assertTrue(any(c.kwargs.get('kind') == 'rating_info' and 'summary' in c.args[0] for c in calls))

    def test_unknown_cost_of_failed_case_is_explicit_even_when_its_score_is_fixed_zero(self):
        from evals.rating import freeze_reference, rate
        candidate = capture('candidate')
        row = candidate['report']['results'][0]
        row.update(passed=False, usage_complete=False)
        row['outcome']['status'] = 'blocked'
        row['checks']['outcome'] = False
        row['metrics']['total_tokens'] = None
        result = rate(candidate, freeze_reference(capture()))
        self.assertIsNotNone(result['score'])
        self.assertLess(result['telemetry_completeness'], 1)
        self.assertTrue(result['provisional'])
        self.assertEqual(result['completeness'], 1)

    def test_unequal_pooled_sample_counts_do_not_receive_a_paired_score_delta(self):
        from evals import save
        from evals.rating import write_ratings
        baseline, candidate, historical = capture('baseline'), capture('candidate'), capture('historical')
        candidate['config']['primary_model'] = historical['config']['primary_model'] = 'cloud/new'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            save(root / 'matrix.json', {'configuration': {'baseline': 'a'}, 'runs': {'a': '', 'b': ''}})
            for name, source in [('a/baseline', baseline), ('b/baseline', candidate), ('history', historical)]:
                for key, value in source.items():
                    save(root / name / (key + '.json'), value)
            result = write_ratings(root, history=[root / 'history'])
            self.assertEqual(result['b']['cases']['code_fix']['samples'], 4)
            self.assertIsNone(result['b']['improvement'])
            self.assertIn('different_rating_samples', result['b']['comparison_reasons'])

    def test_explanation_separates_efficiency_gain_from_reliability_loss(self):
        from evals import save
        from evals.rating import write_ratings
        baseline, candidate = capture('baseline'), capture('candidate')
        for row in candidate['report']['results']:
            row['metrics'].update(format_errors=1, total_tokens=50, latency_seconds=5)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            save(root / 'matrix.json', {'configuration': {'baseline': 'a'}, 'runs': {'a': '', 'b': ''}})
            for name, source in [('a', baseline), ('b', candidate)]:
                for key, value in source.items():
                    save(root / name / 'baseline' / (key + '.json'), value)
            result = write_ratings(root)['b']
            self.assertAlmostEqual(result['changes']['efficiency'], 2.5)
            self.assertAlmostEqual(result['changes']['reliability'], -3.75)
            self.assertIn('К baseline:', ' '.join(result['explanation']))
