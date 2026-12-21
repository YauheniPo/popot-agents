import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_trace_analysis import RULES, execution


class TraceMetricsTests(unittest.TestCase):
    def test_displayed_scenario_names_match_case_ids(self):
        from evals.trace_analysis import analyze
        from evals.trace_metrics import publish
        cases = json.loads((Path(__file__).resolve().parents[1] / 'evals/cases.json').read_text())
        result = analyze(execution(), {'project': 'project'}, rules=RULES)
        for case in cases:
            with self.subTest(case=case['id']):
                result['workflows'][0]['case_ids'] = [case['id']]
                report = {**result, 'provenance': {'project': 'project'}, 'trace_analysis': result}
                with patch('evals.trace_metrics._post') as post:
                    publish(report)
                metrics = post.call_args.args[0]['resourceMetrics'][0]['scopeMetrics'][0]['metrics']
                info = next(m for m in metrics if m['name'] == 'popot.eval.trace_info')
                attrs = {a['key']: a['value']['stringValue'] for a in info['gauge']['dataPoints'][0]['attributes']}
                self.assertEqual(attrs['task_label'], case['id'] + ' · запуск 1 из 1')

    def test_capture_cli_uses_its_own_process_without_publishing_from_the_sdk_container(self):
        from contextlib import redirect_stdout
        import io
        import uuid
        from evals.trace_metrics import main
        with patch('sys.argv', ['trace_metrics', '--capture-experiment', '/fixture',
                               '--endpoint', 'http://phoenix:6006', '--api-key-env', 'FIXTURE_KEY']), \
                patch.dict('os.environ', FIXTURE_KEY=uuid.uuid4().hex), \
                patch('evals.trace_metrics.capture_experiment', return_value=Path('/fixture/trace-analysis/report.json')) as capture, \
                patch('evals.trace_metrics.publish') as publish, redirect_stdout(io.StringIO()):
            main()
        self.assertEqual(capture.call_args.args[:2], (Path('/fixture'), 'http://phoenix:6006'))
        publish.assert_not_called()

    def test_completed_experiment_capture_is_private_reusable_and_does_not_run_models(self):
        from evals.trace_metrics import capture_experiment
        from evals.phoenix import identifier
        spans = execution()
        trace = spans[0]['context']['trace_id']
        judge_trace = identifier('experiment/repair/1/judge', 32)
        judge = {**spans[-1], 'context': {'span_id': 'judge-span', 'trace_id': judge_trace},
                 'parent_id': None, 'attributes': {'popot.evaluation': 'judge_score'}}
        spans.append(judge)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'report.json').write_text(json.dumps({'started_at': '2030-01-01T00:00:00+00:00',
                'finished_at': '2030-01-01T01:00:00+00:00', 'planned_runs': 1, 'results': [
                    {'case_id': 'repair', 'repetition': 1, 'judge': {'started_at_ns': 1, 'finished_at_ns': 2}}]}))
            (directory / 'phoenix.json').write_text(json.dumps({'experiment_id': 'experiment',
                'project_name': 'project', 'display_name': 'model-effort-evals-run-9',
                'runs': {'repair/1': {'trace_id': trace, 'spans': len(spans),
                    'trace_spans': {trace: len(spans) - 1, judge_trace: 1}, 'evaluations_complete': True}}}))
            with patch('evals.runtime.API') as api, patch('evals.runtime.project_id', return_value='project-id'), \
                    patch('evals.runtime.fetch_spans', return_value=spans) as fetch:
                report = capture_experiment(directory, 'http://phoenix:6006', 'key')
                first = json.loads(report.read_text())
                again = capture_experiment(directory, 'http://phoenix:6006', 'key')
                legacy = json.loads((directory / 'phoenix.json').read_text())
                del legacy['runs']['repair/1']['trace_spans']
                (directory / 'phoenix.json').write_text(json.dumps(legacy))
                capture_experiment(directory, 'http://phoenix:6006', 'key')
            self.assertEqual(report, again)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(first['provenance']['experiment_name'], 'model-effort-evals-run-9')
            self.assertEqual(len(first['workflows']), 1)
            self.assertEqual((report.parent / 'snapshot.json').stat().st_mode & 0o777, 0o600)
            self.assertEqual(report.parent.stat().st_mode & 0o777, 0o700)

    def test_incomplete_ingestion_never_becomes_a_published_analysis(self):
        from evals.trace_metrics import capture_experiment
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'report.json').write_text(json.dumps({'started_at': '2030-01-01T00:00:00+00:00',
                'finished_at': '2030-01-01T01:00:00+00:00', 'planned_runs': 1,
                'results': [{'case_id': 'repair', 'repetition': 1}]}))
            (directory / 'phoenix.json').write_text(json.dumps({'experiment_id': 'experiment', 'project_name': 'project',
                'runs': {'repair/1': {'trace_id': 'missing', 'spans': 3, 'evaluations_complete': True}}}))
            with patch('evals.runtime.API'), patch('evals.runtime.project_id', return_value='project-id'), \
                    patch('evals.runtime.fetch_spans', return_value=[]), \
                    self.assertRaisesRegex(RuntimeError, 'fully readable'):
                capture_experiment(directory, 'http://phoenix:6006', 'key')
            self.assertFalse((directory / 'trace-analysis/report.json').exists())

    def test_publication_contains_explanations_and_skips_unknown_quality(self):
        from evals.trace_analysis import analyze
        from evals.trace_metrics import publish
        result = analyze(execution(), {'project': 'project'}, rules=RULES)
        report = {**result, 'provenance': {'project': 'project', 'snapshot_sha256': 'snapshot'},
                  'trace_analysis': {k: v for k, v in result.items() if k not in {'workflows', 'cohorts', 'comparisons'}}}
        report['workflows'][0]['quality'] = None
        with patch('evals.trace_metrics._post') as post:
            receipt = publish(report)
        self.assertTrue(receipt['ok'])
        body = post.call_args.args[0]
        self.assertIn(report['workflows'][0]['phoenix_url'], json.dumps(body))
        metrics = body['resourceMetrics'][0]['scopeMetrics'][0]['metrics']
        workflow = next(m for m in metrics if m['name'] == 'popot.eval.trace_workflow')
        names = [{a['key']: a['value']['stringValue'] for a in p['attributes']}['metric']
                 for p in workflow['gauge']['dataPoints']]
        self.assertIn('score_lower', names)
        self.assertNotIn('quality', names)
        info = next(m for m in metrics if m['name'] == 'popot.eval.trace_info')
        labels = {a['key']: a['value']['stringValue'] for a in info['gauge']['dataPoints'][0]['attributes']}
        self.assertEqual(labels['result'], 'unknown')

    def test_task_labels_are_safe_and_link_to_the_actual_repeat_cohort(self):
        from evals.trace_analysis import analyze
        from evals.trace_metrics import publish
        result = analyze(execution(), {'project': 'project'}, rules=RULES)
        row = result['workflows'][0]
        # Historical workflows can use their ID as the cohort fallback.
        row['comparison_key'] = None
        result['cohorts'][0]['id'] = row['id']
        report = {**result, 'provenance': {'project': 'project', 'captured_at': '2030-01-02T03:04:05+00:00'},
                  'trace_analysis': {k: v for k, v in result.items() if k not in {'workflows', 'cohorts', 'comparisons'}}}
        with patch('evals.trace_metrics._post') as post:
            publish(report)
        metrics = post.call_args.args[0]['resourceMetrics'][0]['scopeMetrics'][0]['metrics']
        info = next(m for m in metrics if m['name'] == 'popot.eval.trace_info')
        labels = {a['key']: a['value']['stringValue'] for a in info['gauge']['dataPoints'][0]['attributes']}
        self.assertEqual(labels['case'], row['case_ids'][0])
        self.assertIn(row['case_ids'][0], labels['task_label'])
        self.assertIn('запуск 1 из 1', labels['task_label'])
        self.assertNotIn(row['id'][:6], labels['task_label'])
        self.assertEqual(labels['cohort'], result['cohorts'][0]['id'])
        self.assertEqual(labels['result'], 'passed')
        self.assertIn('2030-01-02', labels['analysis_label'])
        self.assertNotIn('same task', json.dumps(post.call_args.args[0]))

    def test_repeated_scenarios_have_readable_numbers_instead_of_hashes(self):
        from copy import deepcopy
        from evals.trace_analysis import analyze
        from evals.trace_metrics import publish
        result = analyze(execution(), {'project': 'project'}, rules=RULES)
        other = deepcopy(result['workflows'][0])
        other['id'] = 'another-workflow'
        result['workflows'].append(other)
        result['cohorts'][0]['workflow_ids'].append(other['id'])
        report = {**result, 'provenance': {'project': 'project'}, 'trace_analysis': result}
        with patch('evals.trace_metrics._post') as post:
            publish(report)
        metrics = post.call_args.args[0]['resourceMetrics'][0]['scopeMetrics'][0]['metrics']
        labels = [{a['key']: a['value']['stringValue'] for a in m['gauge']['dataPoints'][0]['attributes']}
                  for m in metrics if m['name'] == 'popot.eval.trace_info']
        self.assertEqual({item['task_label'] for item in labels},
                         {'repair · запуск 1 из 2', 'repair · запуск 2 из 2'})
        self.assertEqual({item['workflow'] for item in labels}, {other['id'], result['workflows'][0]['id']})

    def test_dashboard_separates_bounds_evidence_cost_and_uncertainty(self):
        from ax_local.cluster.trace_eval_dashboard import dashboard
        result = dashboard()
        panels = result['panels'] + [p for row in result['panels'] for p in row.get('panels', [])]
        self.assertEqual(len({p['id'] for p in panels}), len(panels))
        self.assertTrue(any(p['type'] == 'table' and 'Почему' in p['title'] for p in panels))
        self.assertIn('popot_eval_trace_cohort', json.dumps(result))
        self.assertNotIn('or vector(0)', json.dumps(result))
        self.assertIn('доверительный', json.dumps(result, ensure_ascii=False).lower())

    def test_dashboard_has_an_overview_task_navigation_and_scoped_details(self):
        from ax_local.cluster.trace_eval_dashboard import dashboard
        result = dashboard()
        variables = {v['name']: v for v in result['templating']['list']}
        self.assertIn('workflow', variables)
        self.assertEqual(variables['workflow']['label'], 'Сценарий · отдельный запуск')
        self.assertFalse(variables['workflow']['multi'])
        self.assertFalse(variables['workflow']['includeAll'])
        self.assertIn('task_label', variables['workflow']['query'])
        self.assertIn('${model}', variables['workflow']['query'])
        self.assertIn('analysis_label', variables['analysis']['query'])
        panels = result['panels']
        overview = next(p for p in panels if p['title'] == 'Прогонов')
        self.assertIn('count(', overview['targets'][0]['expr'])
        tasks = next(p for p in panels if p['type'] == 'table' and 'Все прогоны' in p['title'])
        self.assertNotIn('${workflow}', json.dumps(tasks['targets']))
        self.assertIn('var-workflow=', json.dumps(tasks))
        self.assertIn('task_label', json.dumps(tasks['transformations']))
        self.assertIn('topk by(analysis,workflow)', tasks['targets'][0]['expr'])
        details = [p for p in panels if p['type'] == 'stat' and '${workflow}' in json.dumps(p.get('targets', []))]
        self.assertTrue(details)
        self.assertFalse(any('{{workflow}}' in json.dumps(p.get('targets', [])) for p in panels if p['type'] == 'stat'))

    def test_trace_dashboard_uses_a_separate_configmap_to_bound_apply_annotations(self):
        from unittest.mock import Mock
        from ax_local.cluster.resource_monitoring import configure_grafana
        from ax_local.resource_config import load_monitoring
        from pathlib import Path
        cluster = Mock()
        configure_grafana(cluster, load_monitoring(Path(__file__).resolve().parents[1]))
        resources = cluster.apply.call_args.args[0]
        configs = [r for r in resources if r['kind'] == 'ConfigMap']
        self.assertEqual(sum('trace-evals.json' in r['data'] for r in configs), 1)
        self.assertTrue(all(not ('evals.json' in r['data'] and 'trace-evals.json' in r['data']) for r in configs))


if __name__ == '__main__':
    unittest.main()


def test_usage_dashboard_uses_reported_cost_and_flags_incomplete_usage():
    from evals.trace_analysis import analyze
    from evals.trace_metrics import publish
    from ax_local.cluster.trace_eval_dashboard import dashboard

    traces = execution()
    traces[-1]['attributes'].update({'popot.role': 'backend_engineer', 'llm.cost.total': 0.125,
                                     'baseline.gateway_attempts': 2})
    for priced in (True, False):
        if not priced:
            del traces[-1]['attributes']['llm.cost.total']
        result = analyze(traces, {'project': 'project'}, rules=RULES)
        with patch('evals.trace_metrics._post') as post:
            publish({**result, 'provenance': {'project': 'project'}, 'trace_analysis': result})
        metrics = post.call_args.args[0]['resourceMetrics'][0]['scopeMetrics'][0]['metrics']
        def values(name):
            series = next(m for m in metrics if m['name'] == name)
            return {next(a['value']['stringValue'] for a in p['attributes'] if a['key'] == 'metric'): p['asDouble']
                    for p in series['gauge']['dataPoints']}
        totals = values('popot.eval.trace_workflow')
        assert totals.get('cost_usd_known') == (0.125 if priced else None)
        assert totals['unpriced_requests'] == (1 if priced else 2)
        assert totals['unknown_token_requests'] == 1
        assert values('popot.eval.trace_usage')['tokens_known'] == 10
        assert 'backend_engineer' in json.dumps(metrics)
    panels = dashboard({'tokens': 25000, 'usd': 0.1})['panels']
    assert 'popot_eval_trace_usage' in json.dumps(panels)
    assert '"value": 0.1' in json.dumps(panels)
