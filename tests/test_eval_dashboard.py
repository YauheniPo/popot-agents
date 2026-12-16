import unittest


class EvalDashboardTests(unittest.TestCase):
    def test_provisioned_configmaps_fit_the_kubernetes_apply_annotation_limit(self):
        import json
        from unittest.mock import Mock
        from ax_local.cluster.resource_monitoring import configure_grafana, ROOT
        from ax_local.resource_config import load_monitoring
        cluster = Mock()
        configure_grafana(cluster, load_monitoring(ROOT))
        for row in cluster.apply.call_args.args[0]:
            if row['kind'] == 'ConfigMap':
                # kubectl serializes the last-applied configuration as compact UTF-8 JSON.
                serialized = json.dumps(row, ensure_ascii=False, separators=(',', ':'))
                self.assertLess(len(serialized.encode()), 262144, row['metadata']['name'])

    def test_request_diagnostics_reach_prometheus_and_both_dashboards(self):
        from unittest.mock import patch
        from evals.metrics import DIAGNOSTIC_METRICS, publish_report
        from ax_local.cluster.eval_dashboard import dashboard
        from ax_local.cluster.trace_eval_dashboard import dashboard as trace_dashboard

        metrics = dict.fromkeys(DIAGNOSTIC_METRICS, 1)
        with patch('evals.metrics.emit', return_value={'ok': True}) as emit:
            publish_report({'finished_at': 'done', 'planned_runs': 2, 'results': [
                {'metrics': metrics}, {'metrics': {**metrics, 'truncated_responses': None}}]}, {})
        values = emit.call_args_list[1].args[1]
        self.assertEqual(values['model_timeouts'], 1)
        self.assertIsNone(values['truncated_responses'])

        evals = next(panel for panel in dashboard()['panels'] if panel['title'] == 'Причины сбоев и ожиданий')
        traces = next(panel for panel in trace_dashboard()['panels'] if panel['title'].startswith('Ошибки ·'))
        for name in DIAGNOSTIC_METRICS:
            for panel in (evals, traces):
                self.assertIn(name, panel['targets'][0]['expr'])

    def test_completed_capture_persists_trial_identity_and_verification_for_any_baseline(self):
        from copy import deepcopy
        from unittest.mock import patch
        from evals.metrics import publish_report
        from tests.test_eval_rating import capture
        saved = capture()

        def identity(data):
            with patch('evals.metrics.emit', return_value={'ok': True}) as emit:
                publish_report(data['report'], data['config'])
            return next(call.args for call in emit.call_args_list if call.kwargs.get('kind') == 'capture')

        labels, values = identity(saved)
        self.assertEqual(values['verified'], 1)
        self.assertEqual(labels['memory_mode'], 'disabled')
        self.assertEqual(labels['suite_sha256'], saved['config']['suite_sha256'])
        reversed_rows = deepcopy(saved)
        reversed_rows['report']['results'].reverse()
        self.assertEqual(identity(reversed_rows)[0]['trial_set'], labels['trial_set'])
        shorter = capture(repetitions=1)
        self.assertNotEqual(identity(shorter)[0]['trial_set'], labels['trial_set'])
        saved['report']['results'][0]['model_pin_verified'] = False
        self.assertEqual(identity(saved)[1]['verified'], 0)

    def test_eval_publication_is_acknowledged_by_prometheus_before_the_next_scrape(self):
        from unittest.mock import MagicMock, patch
        from evals.metrics import _post, payload
        from ax_local.config import AX_CONFIG
        child = MagicMock()
        child.stdout.readline.return_value = 'Starting to serve on 127.0.0.1:12345\n'
        child.poll.return_value = 0
        client = MagicMock()
        client.open.return_value.__enter__.return_value.read.return_value = b'{}'
        with patch.dict(AX_CONFIG, context='kind-test'), \
                patch('evals.metrics.subprocess.Popen', return_value=child) as process, \
                patch('evals.metrics.select.select', return_value=([child.stdout], [], [])), \
                patch('evals.metrics.request.build_opener', return_value=client):
            _post(payload({'experiment': 'test'}, {'objective_score': 1}))
            client.open.return_value.__enter__.return_value.read.return_value = b''
            _post(payload({'experiment': 'test'}, {'objective_score': 1}))
            client.open.return_value.__enter__.return_value.read.return_value = b'{"partialSuccess":{"rejectedDataPoints":1}}'
            with self.assertRaisesRegex(RuntimeError, 'Prometheus rejected'):
                _post(payload({'experiment': 'test'}, {'objective_score': 1}))
        url = client.open.call_args.args[0].full_url
        self.assertIn('/services/http:prometheus:9090/proxy/api/v1/otlp/v1/metrics', url)
        self.assertNotIn('opentelemetry-collector', url)
        self.assertIn('--accept-paths=^' + url.removeprefix('http://127.0.0.1:12345') + '$',
                      process.call_args.args[0])

    def test_incomplete_subjective_scores_show_coverage_and_explain_missing_values(self):
        from unittest.mock import patch
        from evals.metrics import publish_report, aggregate
        from ax_local.cluster.eval_dashboard import dashboard
        rows = [{'metrics': {'judge_score': 0.8, 'self_score': None}},
                {'metrics': {'judge_score': None, 'self_score': 1}}]
        with patch('evals.metrics.emit', return_value={'ok': True}) as emit:
            publish_report({'finished_at': 'done', 'planned_runs': 2, 'results': rows}, {})
        progress = emit.call_args_list[0].args[1]
        self.assertEqual(progress['judge_scored_runs'], 1)
        self.assertEqual(progress['self_scored_runs'], 1)
        self.assertIsNone(aggregate(rows)['judge_score'])
        self.assertIsNone(aggregate(rows)['self_score'])
        panels = {p['title']: p for p in dashboard()['panels']}
        judge = panels['Оценка LLM judge (вес 0%): больше — лучше ↑']
        self.assertEqual(judge['fieldConfig']['defaults']['noValue'], 'Нет полной серии оценок')
        comparison = panels['Итог сравнения']
        self.assertEqual(comparison['fieldConfig']['defaults']['noValue'], 'Нет сведений о сопоставимости с baseline')
        serialized = str(panels)
        self.assertIn('judge_scored_runs', serialized)
        self.assertIn('self_scored_runs', serialized)

    def test_methodology_describes_the_supplied_policy_instead_of_fixed_default_weights(self):
        from copy import deepcopy
        from unittest.mock import patch
        from tests.test_eval_rating import TEST_POLICY
        from ax_local.cluster.eval_dashboard import dashboard
        rules = deepcopy(TEST_POLICY)
        rules['groups'] = {'quality': .5, 'reliability': .4, 'efficiency': .1}
        rules['minimum_samples'] = 9
        rules['efficiency'] = {'latency_seconds': .7, 'total_tokens': .3}
        with patch('evals.rating.policy', return_value=rules):
            panels = dashboard()['panels']
        text = next(p for p in panels if p['title'] == 'Формула и границы рейтинга')['options']['content']
        for value in ('50%', '40%', '10%', '9', '70%', '30%'):
            self.assertIn(value, text)

    def test_versioned_rating_shows_bounds_contributions_risks_and_autonomy_separately(self):
        from ax_local.cluster.eval_dashboard import dashboard
        result = dashboard()
        titles = [p['title'] for p in result['panels']]
        self.assertIn('Итоговый рейтинг · 0–100', titles)
        self.assertIn('Почему такой балл', titles)
        self.assertIn('Допуск к автономной работе', titles)
        expressions = ' '.join(t['expr'] for p in result['panels'] for t in p.get('targets', []))
        for metric in ('lower', 'upper', 'improvement', 'quality_points', 'reliability_points', 'efficiency_points', 'provisional'):
            self.assertIn('metric="' + metric + '"', expressions)
        self.assertIn('popot_eval_rating_info', expressions)

    def test_unpublished_experiment_name_is_an_identity_not_the_planned_count(self):
        from ax_local.cluster.eval_dashboard import dashboard
        result = dashboard()
        queries = [v['query'] for v in result['templating']['list'] if v['name'] != 'series']
        queries += [t['expr'] for p in result['panels'] for t in p.get('targets', [])]
        for query in queries:
            if 'label_replace(' in query and 'popot_eval_progress' in query:
                # group returns 1 even for a zero count: attaching the name
                # must never multiply progress or other observed values.
                self.assertIn('label_replace(group by(series,experiment) '
                              '(last_over_time(popot_eval_progress', query)
                self.assertNotIn('label_replace(max by(series,experiment)', query)

    def test_model_names_use_prometheus_escaping_and_an_exact_single_baseline(self):
        from ax_local.cluster.eval_dashboard import dashboard
        result = dashboard()
        expressions = [t['expr'] for p in result['panels'] for t in p.get('targets', [])]
        expressions += [v['query'] for v in result['templating']['list']]
        # :regex bypasses the datasource's extra escaping for PromQL strings;
        # a model such as deepseek-v4.1 otherwise produces the invalid escape \.
        self.assertTrue(any('experiment=~"${experiment}"' in q for q in expressions))
        self.assertFalse(any('${experiment:regex}' in q for q in expressions))
        comparisons = [t['expr'] for p in result['panels'] if p['title'].startswith('Δ') or p['title'] == 'Итог сравнения'
                       for t in p.get('targets', [])]
        self.assertTrue(comparisons)
        for query in comparisons:
            with self.subTest(query=query):
                self.assertIn('experiment=${baseline:doublequote}', query)
                self.assertNotIn('baseline=~', query)

    def test_renamed_experiments_select_latest_alias_before_joining_panels(self):
        from ax_local.cluster.eval_dashboard import dashboard
        variable = next(v for v in dashboard()['templating']['list'] if v['name'] == 'experiment')
        self.assertIn('display_name_updated_at_seconds', variable['query'])
        self.assertIn('topk by(series,experiment)', variable['query'])
        self.assertIn('clamp_max(', variable['query'])

    def test_experiment_picker_includes_progress_before_phoenix_publication(self):
        from ax_local.cluster.eval_dashboard import dashboard
        variable = next(v for v in dashboard()['templating']['list'] if v['name'] == 'experiment')
        self.assertIn('popot_eval_progress', variable['query'])
        self.assertIn('on(series,experiment)', variable['query'])

    def test_metrics_are_categorized_with_raw_and_delta_side_by_side(self):
        from ax_local.cluster.eval_dashboard import dashboard
        from evals.metrics import METRICS
        expected = {
            'Итоговый рейтинг · 0–100': [],
            'Обзор запуска': [],
            'Качество результата': ['objective_score', 'functional_success', 'false_completion'],
            'Оценки judge и агента': ['judge_score', 'self_score'],
            'Токены': ['total_tokens', 'prompt_tokens', 'completion_tokens', 'judge_tokens'],
            'Время выполнения': ['latency_seconds'],
            'Действия harness': ['steps', 'llm_requests', 'tool_calls', 'coordination_turns'],
            'Ошибки и повторы': ['request_errors', 'tool_errors', 'format_errors', 'model_retries'],
            'Параметры и ссылки': [],
        }
        panels = dashboard()['panels']
        rows = [p for p in panels if p['type'] == 'row']
        self.assertEqual([p['title'] for p in rows], list(expected))
        self.assertEqual(len({p['id'] for p in panels}), len(panels))
        self.assertTrue(all(p['collapsed'] is False for p in rows))
        seen, category = set(), None
        for panel in panels:
            if panel['type'] == 'row':
                category = panel['title']
            if not any(panel['title'].startswith(label + ':') or panel['title'] == label + ' (самоотчёт)'
                       for _, label, _ in METRICS.values()):
                continue
            name = next(n for n in METRICS if f'metric="{n}"' in str(panel))
            self.assertIn(name, expected[category])
            self.assertNotIn(name, seen)
            seen.add(name)
            if METRICS[name][0] != 'NONE':
                delta = next(p for p in panels if p['title'].startswith('Δ улучшения · ' + METRICS[name][1] + ':'))
                self.assertEqual(panel['gridPos']['y'], delta['gridPos']['y'])
                self.assertEqual(panel['gridPos']['x'], 0)
                self.assertEqual(delta['gridPos']['x'], 12)
                self.assertEqual(panel['gridPos']['w'], 12)
                self.assertEqual(delta['gridPos']['w'], 12)
        self.assertEqual(seen, set(METRICS))

    def test_suite_choice_displays_dataset_name_and_date_without_changing_the_series_key(self):
        from ax_local.cluster.eval_dashboard import dashboard
        series = next(v for v in dashboard()['templating']['list'] if v['name'] == 'series')
        self.assertIn('series_display_name', series['query'])
        self.assertIn('popot_eval_info', series['query'])
        self.assertIn('popot_eval_progress', series['query'])
        self.assertIn('(?<text>', series['regex'])
        self.assertIn('(?<value>', series['regex'])

    def test_info_publisher_keeps_native_dataset_label_with_historical_metric_identity(self):
        from unittest.mock import patch
        from evals.metrics import publish_info
        label = 'popot-harness-local-782a0561684e · 2026-11-12 23:39:00 UTC'
        with patch('evals.metrics.emit', return_value={'ok': True}) as emit:
            publish_info({'suite_sha256': '782a0561684e6c21', 'experiment_name': 'stored-key',
                          'evals': {'parallel_models': 3}},
                         phoenix_url='http://localhost/compare', display_name='model-max-evals-16',
                         series_display_name=label)
        self.assertGreater(emit.call_args.args[1]['display_name_updated_at_seconds'], 0)
        self.assertEqual(emit.call_args.args[1]['configuration'], 1)
        labels = emit.call_args.args[0]
        self.assertEqual(labels['parallel_models'], '3')
        self.assertEqual(labels['series_display_name'], label)
        self.assertEqual(labels['series'], '782a0561684e6c21')
        self.assertEqual(labels['experiment'], 'stored-key')

    def test_dashboard_has_explicit_baseline_and_direction_aware_comparison(self):
        from ax_local.cluster.eval_dashboard import dashboard
        result = dashboard()
        variables = {v['name'] for v in result['templating']['list']}
        self.assertLessEqual({'series', 'experiment', 'baseline'}, variables)
        serialized = str(result)
        for text in ('popot_eval', 'popot-prometheus', 'baseline', 'objective_score', 'judge_score', 'tool_calls'):
            self.assertIn(text, serialized)
        deltas = [p for p in result['panels'] if 'Δ' in p['title']]
        self.assertTrue(deltas)
        for panel in deltas:
            self.assertIn('больше — лучше', panel['title'])
            self.assertNotIn('or vector(0)', str(panel))
        raw = next(p for p in result['panels'] if p['title'] == 'Токены всего: меньше — лучше ↓')
        self.assertEqual(raw['fieldConfig']['defaults']['thresholds']['steps'], [{'color': 'blue', 'value': None}])

    def test_friendly_names_keep_original_metric_keys_for_historical_queries(self):
        from ax_local.cluster.eval_dashboard import dashboard
        result = dashboard()
        variables = {v['name']: v for v in result['templating']['list']}
        for name in ('experiment', 'baseline'):
            self.assertIn('(?<text>', variables[name]['regex'])
            self.assertIn('(?<value>', variables[name]['regex'])
            self.assertIn('popot_eval_info', variables[name]['query'])
        for panel in result['panels']:
            if panel['type'] == 'stat':
                self.assertEqual(panel['targets'][0]['legendFormat'], '{{display_name}}')
                self.assertIn('group_left(display_name)', panel['targets'][0]['expr'])

    def test_every_metric_explains_raw_direction_and_normalized_delta(self):
        from ax_local.cluster.eval_dashboard import dashboard
        from evals.metrics import METRICS
        panels = dashboard()['panels']
        for name, (direction, label, _) in METRICS.items():
            with self.subTest(metric=name):
                raw = next(p for p in panels if p['title'].startswith(label + ':') or
                           p['title'] == label + ' (самоотчёт)')
                if direction == 'NONE':
                    self.assertIn('самоотчёт', raw['title'])
                    continue
                self.assertIn('меньше — лучше' if direction == 'MINIMIZE' else 'больше — лучше', raw['title'])
                delta = next(p for p in panels if p['title'].startswith('Δ улучшения · ' + label + ':'))
                self.assertIn('Δ улучшения', delta['title'])
                self.assertIn('baseline − эксперимент' if direction == 'MINIMIZE' else
                              'эксперимент − baseline', delta['description'])
                if name == 'total_tokens':
                    self.assertIn('1000', delta['description'])

    def test_otlp_payload_omits_unknowns_and_carries_no_task_content(self):
        from evals.metrics import payload
        body = payload({'experiment': 'run-a', 'model': 'model', 'series': 'suite'},
                       {'total_tokens': None, 'objective_score': 1})
        points = body['resourceMetrics'][0]['scopeMetrics'][0]['metrics'][0]['gauge']['dataPoints']
        self.assertEqual(len(points), 1)
        attrs = {a['key']: a['value']['stringValue'] for a in points[0]['attributes']}
        self.assertEqual(attrs['metric'], 'objective_score')
        self.assertEqual(points[0]['asDouble'], 1)


if __name__ == '__main__':
    unittest.main()
