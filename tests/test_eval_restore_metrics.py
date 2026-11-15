"""Deployments recover saved results without rerunning or rewriting measurements."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from evals import save
from tests.test_eval_rating import capture, TEST_POLICY


class EvalRestoreMetricsTests(unittest.TestCase):
    def test_prometheus_history_restores_without_reports_and_deduplicates_scrape_routes(self):
        from evals.restore_metrics import restore_prometheus
        common = {'__name__': 'popot_eval_rating', 'series': 'suite', 'experiment': 'deleted',
                  'reference': 'fixed', 'metric': 'lower', 'otel_scope_name': 'popot.evals'}
        samples = [{'metric': {**common, 'job': 'old', 'instance': 'old:8889'}, 'value': [100, '90.5']},
                   {'metric': {**common, 'job': 'popot-evals', 'instance': 'collector:8890'}, 'value': [100, '90.5']},
                   {'metric': {**common, 'metric': 'upper', 'job': 'popot-evals'}, 'value': [100, '95']}]
        bodies = []
        with patch('evals.metrics._post', side_effect=bodies.append):
            result = restore_prometheus(samples)
        self.assertEqual(result, {'series': 2})
        metrics = bodies[0]['resourceMetrics'][0]['scopeMetrics'][0]['metrics']
        self.assertEqual(metrics[0]['name'], 'popot.eval.rating')
        points = metrics[0]['gauge']['dataPoints']
        self.assertEqual([p['asDouble'] for p in points], [90.5, 95])
        attrs = {a['key']: a['value']['stringValue'] for a in points[0]['attributes']}
        self.assertEqual(attrs, {'series': 'suite', 'experiment': 'deleted', 'reference': 'fixed', 'metric': 'lower'})
        self.assertTrue(all(int(p['timeUnixNano']) > 0 for p in points))
        with patch('evals.metrics._post') as post:
            self.assertEqual(restore_prometheus([]), {'series': 0})
        post.assert_not_called()

    def test_prometheus_replay_is_bounded_and_failure_stops_the_rollout(self):
        from evals.restore_metrics import restore_prometheus
        samples = [{'metric': {'__name__': 'popot_eval_progress', 'experiment': str(index),
                               'metric': 'planned_runs'}, 'value': [100, '24']} for index in range(70)]
        bodies = []
        with patch('evals.metrics._post', side_effect=bodies.append):
            restore_prometheus(samples)
        self.assertEqual([len(body['resourceMetrics']) for body in bodies], [64, 6])
        with patch('evals.metrics._post', side_effect=TimeoutError('collector unavailable')):
            with self.assertRaisesRegex(RuntimeError, 'Prometheus'):
                restore_prometheus(samples)

    def test_different_trial_sets_report_incompatibility_without_inventing_deltas(self):
        from evals.restore_metrics import restore
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, repetitions in [('short', 1), ('long', 2)]:
                for key, value in capture(name, repetitions).items():
                    save(root / name / (key + '.json'), value)
            bodies = []
            with patch('evals.metrics._post', side_effect=bodies.append):
                restore(root)
            points = [(metric['name'], {a['key']: a['value']['stringValue'] for a in point['attributes']}, point['asDouble'])
                      for body in bodies for resource in body['resourceMetrics']
                      for scope in resource['scopeMetrics'] for metric in scope['metrics']
                      for point in metric['gauge']['dataPoints']]
            pair = [(name, labels, value) for name, labels, value in points
                    if labels.get('experiment') == 'short' and labels.get('baseline') == 'long']
            self.assertTrue(any(name == 'popot.eval.comparison' and labels['metric'] == 'comparable' and value == 0
                                for name, labels, value in pair))
            self.assertFalse(any(name == 'popot.eval.improvement' for name, _, _ in pair))

    def test_every_completed_experiment_can_be_a_baseline_across_matrices(self):
        from evals.restore_metrics import restore
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for matrix, name in [('older', 'previous'), ('latest', 'current'), ('other', 'different-suite')]:
                data = capture(name)
                if matrix == 'other':
                    data['config']['suite_sha256'] = 'another-suite'
                for key, value in data.items():
                    save(root / matrix / 'model/baseline' / (key + '.json'), value)
            bodies = []
            with patch('evals.metrics._post', side_effect=bodies.append):
                result = restore(root)
            self.assertEqual(result['comparisons'], 5)
            points = [(metric['name'], {a['key']: a['value']['stringValue'] for a in point['attributes']}, point['asDouble'])
                      for body in bodies for resource in body['resourceMetrics']
                      for scope in resource['scopeMetrics'] for metric in scope['metrics']
                      for point in metric['gauge']['dataPoints']]
            comparable = {(labels['experiment'], labels['baseline']): value
                          for name, labels, value in points
                          if name == 'popot.eval.comparison' and labels['metric'] == 'comparable'}
            self.assertEqual(comparable[('previous', 'current')], 1)
            self.assertEqual(comparable[('current', 'current')], 1)
            self.assertNotIn(('different-suite', 'current'), comparable)

    def test_replays_completed_experiments_comparisons_ratings_and_published_traces(self):
        from evals.restore_metrics import restore
        from evals.compare import compare
        from evals.rating import freeze_reference, rate
        from evals.trace_analysis import analyze
        from tests.test_trace_analysis import RULES, execution

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            captures = {name: capture(name) for name in ('baseline', 'candidate', 'running')}
            captures['running']['report']['finished_at'] = None
            for name, data in captures.items():
                directory = root / 'matrix' / name / 'baseline'
                for key, value in data.items():
                    save(directory / (key + '.json'), value)
                save(directory / 'phoenix.json', {'url': 'http://phoenix/' + name,
                    'display_name': name + '-42', 'series_display_name': 'dataset · date'})
            baseline, candidate = captures['baseline'], captures['candidate']
            rating = rate(candidate, freeze_reference(baseline), rules=TEST_POLICY)
            save(root / 'matrix/candidate/baseline/rating.json', rating)
            save(root / 'matrix/matrix.json', {'configuration': {'baseline': 'baseline'},
                # Absolute paths belong to the old checkout and must not be followed.
                'runs': {'baseline': '/old/baseline', 'candidate': '/old/candidate'},
                'comparisons': {'candidate': compare(baseline, candidate)}})
            analysis = analyze(execution(), {'project': 'project'}, rules=RULES)
            trace = {**analysis, 'provenance': {'project': 'project'},
                     'trace_analysis': analysis}
            save(root / 'traces/report.json', trace)
            save(root / 'traces/monitoring.json', {'ok': True})
            save(root / 'unpublished/report.json', trace)
            before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
            bodies = []
            with patch('evals.metrics._post', side_effect=bodies.append), \
                    patch('evals.trace_metrics._post', side_effect=bodies.append):
                first = restore(root)
                second = restore(root)
            self.assertEqual(first, {'experiments': 2, 'comparisons': 4, 'ratings': 1, 'traces': 1})
            self.assertEqual(first, second)
            self.assertEqual(before, {p: p.read_bytes() for p in root.rglob('*') if p.is_file()})
            points = [(metric['name'], {a['key']: a['value']['stringValue'] for a in point['attributes']}, point['asDouble'])
                      for body in bodies for resource in body['resourceMetrics']
                      for scope in resource['scopeMetrics'] for metric in scope['metrics']
                      for point in metric['gauge']['dataPoints']]
            self.assertTrue(any(name == 'popot.eval.trace_info' for name, _, _ in points))
            self.assertTrue(any(name == 'popot.eval.rating' for name, _, _ in points))
            self.assertTrue(any(name == 'popot.eval.comparison' and labels['baseline'] == 'baseline'
                                for name, labels, _ in points))
            self.assertTrue(any(name == 'popot.eval.info' and labels['display_name'] == 'candidate-42'
                                and labels['series_display_name'] == 'dataset · date' for name, labels, _ in points))
            self.assertFalse(any(labels.get('experiment') == 'running' for _, labels, _ in points))

    def test_empty_fresh_checkout_needs_no_collector_or_model_access(self):
        from evals.restore_metrics import restore
        with tempfile.TemporaryDirectory() as tmp, patch('evals.metrics._post') as post:
            result = restore(Path(tmp) / 'missing-reports')
        self.assertEqual(sum(result.values()), 0)
        post.assert_not_called()

    def test_publication_failure_stops_deployment_with_the_report_path(self):
        from evals.restore_metrics import restore
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for key, value in capture().items():
                save(root / 'saved' / (key + '.json'), value)
            with patch('evals.metrics._post', side_effect=TimeoutError('collector unavailable')):
                with self.assertRaisesRegex(RuntimeError, 'saved/report.json'):
                    restore(root)


if __name__ == '__main__':
    unittest.main()
