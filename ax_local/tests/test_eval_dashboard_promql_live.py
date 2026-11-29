"""Run the generated panel queries in Prometheus against overlapping scrape histories."""
import json
import os
import subprocess
import unittest


@unittest.skipUnless(os.getenv('AX_TEST_LIVE'), 'requires the local Prometheus promtool binary')
class EvalDashboardPromqlTests(unittest.TestCase):
    def test_selected_baseline_works_without_cached_pairs_and_preserves_comparability(self):
        from ax_local.cluster.eval_dashboard import dashboard
        from ax_local.cluster.resource_monitoring import Cluster
        from evals.rating import digest, policy
        panels = {p['title']: p for p in dashboard()['panels']}
        rules = policy()
        inputs = []

        def series(name, labels, value):
            text = ','.join(k + '=' + json.dumps(v) for k, v in labels.items())
            inputs.append({'series': name + '{' + text + '}', 'values': f'{value} {value}'})

        rows = [('first', .75, 100, 10, .4), ('second', 1, 50, 20, .8),
                ('better', 1, 50, 5, .9), ('worse', .5, 200, 20, .3),
                ('few', 1, 20, 2, 1), ('unverified', 1, 20, 2, 1),
                ('memory', 1, 20, 2, 1), ('judge', .75, 100, 10, 1), ('missing', None, 80, 8, .6),
                ('matrix', .75, 100, 10, .4)]
        for name, quality, tokens, latency, judge in rows:
            for transport in ({'job': 'old', 'instance': 'old:8889', 'otel_scope_name': 'popot.evals'},
                              {'job': 'popot-evals'}):
                identity = {'series': 'suite', 'experiment': name, 'model': 'model-' + name,
                            'harness': 'harness', **transport}
                capture = {**identity, 'suite_sha256': 'full-suite', 'trial_set': 'few' if name == 'few' else 'same',
                           'matrix': 'other' if name == 'matrix' else 'matrix',
                           'memory_mode': 'enabled' if name == 'memory' else 'disabled',
                           'judge_fingerprint': 'other' if name == 'judge' else 'judge'}
                series('popot_eval_capture', {**capture, 'metric': 'verified'}, int(name != 'unverified'))
                for metric, value in [('objective_score', quality), ('total_tokens', tokens),
                                      ('latency_seconds', latency), ('judge_score', judge)]:
                    if value is not None:
                        series('popot_eval_value', {**identity, 'metric': metric}, value)
                series('popot_eval_progress', {**identity, 'metric': 'planned_runs'}, 24)
                series('popot_eval_info', {**identity, 'metric': 'display_name_updated_at_seconds',
                                         'display_name': name}, 1)
                if name in {'first', 'second', 'better', 'unverified', 'worse', 'matrix'}:
                    for metric in ('lower', 'score', 'minimum_critical_samples'):
                        series('popot_eval_rating', {**identity, 'metric': metric,
                            'policy': rules['version'], 'policy_hash': digest(rules)[:12],
                            'reference': 'other' if name == 'better' else 'shared', 'baseline': 'first'},
                            4 if metric == 'minimum_critical_samples' else
                            {'first': 80, 'second': 90, 'better': 95, 'unverified': 100, 'worse': 70, 'matrix': 95}[name])
                    if name != 'worse':  # A full score alone does not prove equal pooled rating samples.
                        series('popot_eval_rating', {**identity, 'metric': 'improvement',
                            'policy': rules['version'], 'policy_hash': digest(rules)[:12],
                            'reference': 'other' if name == 'better' else 'shared', 'baseline': 'first'},
                            {'first': 0, 'second': 10, 'better': 15, 'unverified': 20, 'matrix': 15}[name])

        checks = []
        def check(title, baseline, expected):
            expression = panels[title]['targets'][0]['expr'].replace('$__range', '12h')
            for key, value in [('${series}', 'suite'), ('${experiment}', '.*'),
                               ('${baseline:doublequote}', json.dumps(baseline))]:
                expression = expression.replace(key, value)
            checks.append({'expr': 'sum by(experiment) (' + expression + ')', 'eval_time': '1m',
                'exp_samples': [{'labels': '{experiment=' + json.dumps(name) + '}', 'value': value}
                                for name, value in expected.items()]})
        objective = 'Δ улучшения · Проверенный успех: больше — лучше'
        check(objective, 'first', {'first': 0, 'second': .25, 'better': .25, 'worse': -.25, 'judge': 0, 'matrix': 0})
        check(objective, 'second', {'first': -.25, 'second': 0, 'better': 0, 'worse': -.5, 'judge': -.25, 'matrix': -.25})
        check('Δ улучшения · Токены всего: больше — лучше', 'first',
              {'first': 0, 'second': 50, 'better': 50, 'worse': -100, 'judge': 0, 'missing': 20, 'matrix': 0})
        check('Δ улучшения · Оценка LLM judge (вес 0%): больше — лучше', 'first',
              {'first': 0, 'second': .8 - .4, 'better': .9 - .4, 'worse': .3 - .4, 'missing': .6 - .4, 'matrix': 0})
        check('Сопоставимость: 1 = да, 0 = нет', 'first',
              {name: int(name not in {'few', 'unverified', 'memory'}) for name, *_ in rows})
        check('Итог сравнения', 'first', {'first': 0, 'second': 3, 'better': 1, 'worse': 2,
                                         'few': 4, 'unverified': 4, 'memory': 4, 'judge': 0, 'missing': 4, 'matrix': 0})
        rating = next(title for title in panels if title.startswith('Δ рейтинга'))
        check(rating, 'first', {'first': 0, 'second': 10})
        check(rating, 'second', {'first': -10, 'second': 0})
        check(rating, 'better', {'better': 0})
        command = Cluster().command + ['-n', 'otel-system', 'exec', '-i', 'deployment/prometheus', '--',
                                      'promtool', 'test', 'rules', '/dev/stdin']
        result = subprocess.run(command, input=json.dumps({'tests': [{'interval': '1m', 'input_series': inputs,
            'promql_expr_test': checks}]}), text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_explanations_and_cards_have_one_result_per_experiment_across_scrape_sources(self):
        from ax_local.cluster.eval_dashboard import dashboard
        from ax_local.cluster.resource_monitoring import Cluster
        from evals.rating import digest, policy

        panels = {p['title']: p for p in dashboard()['panels']}
        rules = policy()
        tests = []
        for sources in (('configuration',), ('empty-name',), ('old-a', 'old-b'), ('retained',), ('native',),
                        ('old-a', 'old-b', 'retained', 'native')):
            inputs = []

            def series(name, labels, value):
                text = ','.join(k + '=' + json.dumps(v) for k, v in labels.items())
                inputs.append({'series': name + '{' + text + '}', 'values': f'{value} {value}'})

            for experiment, score in [('first', 90), ('second', 80)]:
                for source in sources:
                    transport = ({'job': 'popot-evals'} if source == 'native' else
                                 {'job': 'popot-evals', 'instance': 'collector:8890'} if source == 'retained'
                                 else {'job': 'otel-collector-self', 'instance': source + ':8889',
                                       'namespace': 'otel-system', 'pod': source})
                    if source != 'native':
                        transport['otel_scope_name'] = 'popot.evals'
                    identity = {'series': 'suite', 'experiment': experiment, **transport}
                    rating = {**identity, 'policy': rules['version'], 'policy_hash': digest(rules)[:12],
                              'reference': 'reference', 'baseline': 'first'}
                    series('popot_eval_rating', {**rating, 'metric': 'lower'}, score)
                    series('popot_eval_rating_info', {**rating, 'metric': 'updated_at_seconds',
                           'summary': experiment + ' explanation'}, 2 if source == 'retained' else 1)
                    series('popot_eval_info', {**identity, 'metric': 'configuration' if source in {'configuration', 'empty-name'} else 'display_name_updated_at_seconds',
                           'display_name': '' if source == 'empty-name' else experiment + '-42'}, 2 if source == 'retained' else 1)
                    series('popot_eval_progress', {**identity, 'metric': 'completed_runs'}, 24)
                    series('popot_eval_progress', {**identity, 'metric': 'planned_runs'}, 24)
                    series('popot_eval_progress', {**identity, 'metric': 'judge_scored_runs'}, 12)
                    series('popot_eval_progress', {**identity, 'metric': 'self_scored_runs'}, 24)
                    trace = {'analysis': 'snapshot', 'workflow': experiment, 'model': 'model',
                             'cohort': experiment, **transport}
                    series('popot_eval_trace_info', {**trace, 'metric': 'updated_at_seconds'}, 1)
                    series('popot_eval_trace_workflow', {**trace, 'metric': 'steps'}, 10)
                    series('popot_eval_trace_cohort', {**trace, 'metric': 'trials'}, 4)

            checks = []
            for title, expected in [('Почему такой балл', 170), ('Балл · нижняя граница', 170),
                                    ('Завершено кейсов', 48), ('Полнота оценок judge', 1),
                                    ('Полнота самооценки', 2)]:
                expression = panels[title]['targets'][0]['expr'].replace('$__range', '12h')
                expression = expression.replace('${series}', 'suite').replace('${experiment}', 'first|second')
                for operation, value in [('count', 2), ('sum', expected)]:
                    checks.append({'expr': operation + '(' + expression + ')', 'eval_time': '1m',
                                   'exp_samples': [{'labels': '{}', 'value': value}]})
                if title == 'Почему такой балл':
                    checks.append({'expr': 'count(count by(summary,display_name) (' + expression + '))',
                                   'eval_time': '1m', 'exp_samples': [{'labels': '{}', 'value': 2}]})
            from ax_local.cluster.trace_eval_dashboard import dashboard as trace_dashboard
            trace = trace_dashboard()
            trace_panels = trace['panels'] + [p for row in trace['panels'] for p in row.get('panels', [])]
            for title, expected in [('Действия · объём работы', 20), ('Совместимых измерений', 8)]:
                panel = next(p for p in trace_panels if p['title'] == title)
                expression = panel['targets'][0]['expr'].replace('$__range', '12h')
                for name, value in [('analysis', 'snapshot'), ('workflow', 'first|second'), ('model', 'model')]:
                    expression = expression.replace('${' + name + '}', value)
                for operation, value in [('count', 2), ('sum', expected)]:
                    checks.append({'expr': operation + '(' + expression + ')', 'eval_time': '1m',
                                   'exp_samples': [{'labels': '{}', 'value': value}]})
            tests.append({'name': '+'.join(sources), 'interval': '1m', 'input_series': inputs,
                          'promql_expr_test': checks})
        command = Cluster().command + ['-n', 'otel-system', 'exec', '-i', 'deployment/prometheus', '--',
                                      'promtool', 'test', 'rules', '/dev/stdin']
        result = subprocess.run(command, input=json.dumps({'tests': tests}), text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
