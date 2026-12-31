import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ax_local.cluster import resource_monitoring as monitoring
from ax_local.cluster.resource_dashboard import dashboard
from ax_local.cluster.resource_monitoring import (
    extend_prometheus_config,
    local_context,
    migrate_prometheus_storage,
)


class ResourceMonitoringTests(unittest.TestCase):
    def test_rollout_recovers_history_from_prometheus_without_host_reports(self):
        from urllib.parse import parse_qs, urlparse
        sample = {'metric': {'__name__': 'popot_eval_value', 'experiment': 'saved', 'metric': 'objective_score'},
                  'value': [100, '1']}
        cluster = MagicMock()
        cluster.run.return_value = json.dumps({'status': 'success', 'data': {'result': [sample]}})
        with patch.object(monitoring, 'Cluster', return_value=cluster), \
                patch('evals.restore_metrics.restore_prometheus', return_value={'series': 1}, create=True) as restore:
            monitoring.restore_evals()
        restore.assert_called_once_with([sample])
        args = cluster.run.call_args.args
        self.assertEqual(args[:2], ('get', '--raw'))
        self.assertIn('/namespaces/otel-system/services/prometheus:9090/proxy/', args[-1])
        query = parse_qs(urlparse(args[-1]).query)['query'][0]
        self.assertIn('popot_eval_', query)
        self.assertIn('[14d]', query)
        cluster.run.return_value = json.dumps({'status': 'error', 'errorType': 'timeout'})
        with patch.object(monitoring, 'Cluster', return_value=cluster), \
                self.assertRaisesRegex(RuntimeError, 'Prometheus'):
            monitoring.restore_evals()

    def test_local_history_is_bounded_by_age_and_size(self):
        from ax_local.resource_config import load_monitoring
        settings = load_monitoring(monitoring.ROOT)['prometheus']
        self.assertEqual(settings['retention_time'], '14d')
        self.assertEqual(settings['retention_size'], '5GB')

    def test_jaeger_limits_only_the_all_in_one_container(self):
        cluster = MagicMock()
        original = {'name': 'jaeger', 'args': ['--log-level=info', '--memory.max-traces=0'],
                    'resources': {'requests': {'cpu': '50m'}}}
        containers = [{'name': 'sidecar'}, original]
        cluster.get.return_value = {'spec': {'template': {'spec': {'containers': containers}}}}
        monitoring.configure_jaeger(cluster)
        self.assertEqual(original['args'], [
            '--log-level=info', '--set=extensions.jaeger_storage.backends.some_storage.memory.max_traces=10000'])
        self.assertEqual(original['resources'], {'requests': {'cpu': '50m'}, 'limits': {'memory': '512Mi'}})
        self.assertEqual(containers[0], {'name': 'sidecar'})
        cluster.patch.assert_called_once()
        monitoring.configure_jaeger(cluster)
        cluster.patch.assert_called_once()

    def test_eval_retention_is_separate_from_short_lived_process_metrics(self):
        original = ('receivers:\n  otlp: {}\nprocessors:\n  batch: {}\n'
                    'exporters:\n  prometheus:\n    endpoint: 0.0.0.0:8889\n'
                    '  otlp/jaeger: {}\nservice:\n  pipelines:\n'
                    '    metrics:\n      receivers: [otlp]\n      processors: [batch]\n'
                    '      exporters: [prometheus]\n    traces:\n      receivers: [otlp]\n'
                    '      exporters: [otlp/jaeger]\n')
        updated = monitoring.with_eval_retention(original)
        self.assertEqual(updated, monitoring.with_eval_retention(updated))
        self.assertIn('metric_expiration: 168h', updated)
        self.assertIn('processors: [filter/popot-runtime, batch]', updated)
        self.assertIn('processors: [filter/popot-evals]', updated)
        self.assertIn('exporters: [prometheus/evals]', updated)
        self.assertIn('exporters: [otlp/jaeger]', updated)
        self.assertIn('prometheus:\n    endpoint: 0.0.0.0:8889\n', updated)
        self.assertIn('not IsMatch(metric.name, "^popot[.]eval[.]")', updated)
        self.assertIn('- IsMatch(metric.name, "^popot[.]eval[.]")', updated)
        config = extend_prometheus_config('scrape_configs:\n', 'node', '127.0.0.1')
        self.assertIn('opentelemetry-collector.otel-system.svc:8890', config)

    def test_collector_applies_eval_retention_and_exposes_the_scrape_port(self):
        cluster = MagicMock()
        cluster.get.side_effect = [
            {'spec': {'template': {'spec': {'containers': [{'resources': {'limits': {'memory': '512Mi'}}}]}}}},
            {'data': {'otel-collector-config.yaml': 'upstream'}},
            {'spec': {'ports': [{'name': 'otlp', 'port': 4317}]}},
        ]
        with patch.object(monitoring, 'with_eval_retention', return_value='retained'):
            monitoring.configure_collector(cluster, None)
        self.assertEqual(cluster.run.call_args.kwargs['input'], 'retained')
        patches = {(c.args[0], c.args[1]): c.args[2] for c in cluster.patch.call_args_list}
        self.assertEqual(patches[('configmap', 'opentelemetry-collector-config')]['data']['otel-collector-config.yaml'], 'retained')
        ports = patches[('service', 'opentelemetry-collector')]['spec']['ports']
        self.assertIn({'name': 'otlp', 'port': 4317}, ports)
        self.assertTrue(any(p['port'] == 8890 for p in ports))
        self.assertEqual(patches[('deployment', 'opentelemetry-collector')]['spec']['template']['spec']
                         ['containers'][0]['resources'], {'limits': {'memory': '512Mi'}})

    def test_both_install_paths_restore_evals_after_services_are_ready(self):
        from ax_local.resource_config import load_monitoring
        settings = load_monitoring(monitoring.ROOT)
        for install in (monitoring.install, monitoring.install_evals):
            with self.subTest(install=install.__name__):
                cluster = MagicMock(context='kind-test')
                cluster.get.side_effect = lambda kind, name: (
                    {'spec': {'template': {'spec': {'containers': [{'name': 'jaeger'}]}}}} if name == 'jaeger' else
                    {'data': {'prometheus.yml': 'scrape_configs:\n'}} if kind == 'configmap' else
                    {'spec': {'template': {'spec': {
                        'containers': [{'args': [], 'volumeMounts': [], 'resources': settings['prometheus']['resources']}],
                        'volumes': []}}}})
                cluster.run.return_value = json.dumps({'items': [{'metadata': {'name': 'test-control-plane'},
                    'status': {'addresses': [{'type': 'InternalIP', 'address': '127.0.0.1'}]}}]})

                def after_rollout():
                    ready = [c.args for c in cluster.run.call_args_list if 'rollout' in c.args]
                    self.assertTrue(any('deployment/grafana' in c for c in ready))
                    if install is monitoring.install:
                        self.assertTrue(any('deployment/opentelemetry-collector' in c for c in ready))

                def fail_rollout(*args, **kwargs):
                    if 'rollout' in args and 'deployment/grafana' in args:
                        raise subprocess.CalledProcessError(1, 'kubectl')
                    return cluster.run.return_value

                with patch.object(monitoring, 'Cluster', return_value=cluster), \
                        patch.object(monitoring, 'configure_grafana'), \
                        patch.object(monitoring, 'configure_collector'), \
                        patch.object(monitoring, 'migrate_prometheus_storage'), \
                        patch.object(monitoring, 'ensure_forward', side_effect=after_rollout) as forward, \
                        patch.object(monitoring.subprocess, 'run', return_value=MagicMock(stdout='certificate')), \
                        patch.object(monitoring, 'restore_evals', side_effect=after_rollout) as replay:
                    install()
                    forward.assert_called_once_with()
                    replay.assert_called_once_with()
                    prom = next(c.args[2] for c in cluster.patch.call_args_list
                                if c.args[:2] == ('deployment', 'prometheus'))
                    spec = prom['spec']['template']['spec']
                    args = spec['containers'][0]['args']
                    self.assertEqual(args.count('--web.enable-otlp-receiver'), 1)
                    self.assertIn('--storage.tsdb.retention.time=14d', args)
                    self.assertIn('--storage.tsdb.retention.size=5GB', args)
                    forward.reset_mock()
                    replay.reset_mock()
                    cluster.run.side_effect = fail_rollout
                    with self.assertRaises(subprocess.CalledProcessError):
                        install()
                    forward.assert_not_called()
                    replay.assert_not_called()


    def test_install_recovers_memory_before_using_promtool_in_a_crashed_container(self):
        from ax_local.resource_config import load_monitoring
        settings = load_monitoring(monitoring.ROOT)
        resources = {'requests': {'cpu': '200m', 'memory': '256Mi'},
                     'limits': {'cpu': '1', 'memory': '1Gi'}}
        settings['prometheus']['resources'] = resources
        cluster = MagicMock(context='kind-test')
        old_container = {'name': 'prometheus', 'image': 'fixture-prometheus', 'args': ['--web.listen-address=:9090'],
                         'resources': {'limits': {'memory': '512Mi'}}}
        deployment = {'spec': {'template': {'spec': {'containers': [old_container]}}}}
        cluster.get.side_effect = lambda kind, name: ({'data': {'prometheus.yml': 'scrape_configs:\n'}}
            if kind == 'configmap' else deployment)

        def run(*args, **kwargs):
            if args[:2] == ('get', 'nodes'):
                return json.dumps({'items': [{'metadata': {'name': 'test-control-plane'},
                    'status': {'addresses': [{'type': 'InternalIP', 'address': '127.0.0.1'}]}}]})
            if 'promtool' in args:
                patches = [c.args[2] for c in cluster.patch.call_args_list if c.args[:2] == ('deployment', 'prometheus')]
                self.assertTrue(patches, 'OOM resource override must precede exec into Prometheus')
                containers = patches[0]['spec']['template']['spec']['containers']
                self.assertEqual(containers[0]['resources'], resources)
                self.assertEqual(containers[0]['image'], 'fixture-prometheus')
                self.assertEqual(containers[0]['args'], ['--web.listen-address=:9090'])
                self.assertTrue(any('rollout' in c.args for c in cluster.run.call_args_list))
                raise RuntimeError('stop_after_validation')
            return ''

        cluster.run.side_effect = run
        with patch.object(monitoring, 'Cluster', return_value=cluster), \
                patch.object(monitoring, 'load_monitoring', return_value=settings), \
                patch.object(monitoring.subprocess, 'run', return_value=MagicMock(stdout='fixture-certificate')), \
                self.assertRaisesRegex(RuntimeError, 'stop_after_validation'):
            monitoring.install()

    def test_full_install_provisions_grafana_and_checks_prometheus(self):
        for manage_collector in (True, False):
            with self.subTest(manage_collector=manage_collector):
                self.check_full_install(manage_collector)

    def check_full_install(self, manage_collector):
        cluster = MagicMock(context='kind-test')
        node = {'metadata': {'name': 'test-control-plane'}, 'status': {'addresses': [{'type': 'InternalIP', 'address': '10.0.0.2'}]}}
        cluster.run.side_effect = lambda *args, **kwargs: json.dumps({'items': [node]}) if args[0] == 'get' else 'ok'
        spec = {'containers': [{'args': [], 'volumeMounts': []}], 'volumes': []}
        cluster.get.side_effect = lambda kind, name: (
            {'spec': {'template': {'spec': {'containers': [{'name': 'jaeger'}]}}}} if name == 'jaeger' else
            {'data': {'prometheus.yml': 'scrape_configs: []'}} if kind == 'configmap' else
            {'spec': {'template': {'spec': spec}}})
        settings = monitoring.load_monitoring(monitoring.ROOT)
        if not manage_collector:
            settings['opentelemetry-collector'].pop('resources')
        with patch.object(monitoring, 'load_monitoring', return_value=settings), \
                patch.object(monitoring, 'Cluster', return_value=cluster), \
                patch.object(monitoring.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'certificate')), \
                patch.object(monitoring, 'configure_collector') as collector, patch.object(monitoring, 'restore_evals'), \
                patch.object(monitoring, 'ensure_forward') as forward:
            monitoring.install()
        manifests = [obj for call in cluster.apply.call_args_list for obj in call.args[0]]
        grafana = next(obj for obj in manifests if obj['metadata']['name'] == 'popot-eval-dashboard')
        self.assertEqual(json.loads(grafana['data']['evals.json'])['uid'], 'popot-evals')
        collector.assert_called_once_with(cluster, settings['opentelemetry-collector'].get('resources'))
        forward.assert_called_once_with()
        cluster.run.assert_any_call('-n', monitoring.NS, 'exec', 'deployment/prometheus', '--', 'promtool',
                                    'check', 'config', '/etc/prometheus/prometheus.yml')

    def test_cli_install_evals_returns_failure_if_kubectl_cannot_apply(self):
        import runpy
        import sys
        script = Path(monitoring.__file__)
        script_name = str(script)
        failed = subprocess.CalledProcessError(1, 'kubectl', stderr='fixture apply failed')
        node_name = monitoring.Cluster().context.removeprefix('kind-') + '-control-plane'
        nodes = {'items': [{'metadata': {'name': node_name},
                            'status': {'addresses': [{'type': 'InternalIP', 'address': '127.0.0.1'}]}}]}
        responses = [subprocess.CompletedProcess([], 0, json.dumps(nodes)),
                     subprocess.CompletedProcess([], 0, 'fixture-certificate'), failed]
        with patch.object(sys, 'argv', [str(script), 'install-evals']), \
                patch.object(sys, 'path', [str(script.parent), *sys.path]), \
                patch('subprocess.run', side_effect=responses) as run, self.assertRaises(SystemExit) as caught:
            runpy.run_path(script_name, run_name='__main__')
        self.assertEqual(caught.exception.code, 1)
        self.assertIn('apply', run.call_args.args[0])

    def test_prometheus_deploy_has_headroom_above_observed_512_mib_oom(self):
        from ax_local.resource_config import load_monitoring, memory_mib
        resources = load_monitoring(monitoring.ROOT)['prometheus']['resources']
        self.assertGreaterEqual(memory_mib(resources['requests']['memory']), 512)
        self.assertGreaterEqual(memory_mib(resources['limits']['memory']), 2048)

    def test_grafana_provisions_both_dashboards_without_replacing_storage(self):
        from ax_local.resource_config import load_monitoring
        cluster = MagicMock()
        monitoring.configure_grafana(cluster, load_monitoring(monitoring.ROOT))
        objects = cluster.apply.call_args.args[0]
        config = next(o for o in objects if o['kind'] == 'ConfigMap' and 'resources.json' in o['data'])
        evals = next(o for o in objects if o['kind'] == 'ConfigMap' and 'evals.json' in o['data'])
        self.assertEqual(json.loads(evals['data']['evals.json'])['uid'], 'popot-evals')
        self.assertNotIn('resources.json', evals['data'])
        self.assertIn('resources.json', config['data'])
        grafana = next(o for o in objects if o['kind'] == 'Deployment')
        spec = grafana['spec']['template']['spec']
        self.assertIn({'name': 'data', 'persistentVolumeClaim': {'claimName': 'grafana-resource-data'}}, spec['volumes'])
        self.assertTrue(any(m.get('subPath') == 'evals.json' for m in spec['containers'][0]['volumeMounts']))

    def test_collector_debug_removal_preserves_metrics_traces_and_is_idempotent(self):
        original = ('receivers:\n  otlp: {}\nexporters:\n  debug:\n    verbosity: detailed\n'
                    '  prometheus:\n    endpoint: 0.0.0.0:8889\n  otlp/jaeger: {}\n'
                    'service:\n  pipelines:\n    metrics:\n      receivers: [otlp]\n'
                    '      exporters: [prometheus, debug]\n    traces:\n      receivers: [otlp]\n'
                    '      exporters: [otlp/jaeger, debug]\n')
        result = monitoring.without_collector_debug(original)
        self.assertNotIn('debug', result)
        self.assertNotIn('verbosity', result)
        self.assertIn('exporters: [prometheus]', result)
        self.assertIn('exporters: [otlp/jaeger]', result)
        self.assertIn('receivers: [otlp]', result)
        self.assertEqual(result, monitoring.without_collector_debug(result))

    def test_ax_collector_keeps_the_only_log_exporter_without_detailed_output(self):
        original = ('processors:\n  batch: {}\nexporters:\n  debug:\n    verbosity: detailed\n'
                    '  prometheus: {}\nservice:\n  pipelines:\n'
                    '    metrics:\n      receivers: [otlp]\n      processors: [batch]\n'
                    '      exporters: [prometheus, debug]\n'
                    '    logs:\n      receivers: [otlp]\n      processors: [batch]\n'
                    '      exporters: [debug]\n'
                    '    logs/count:\n      receivers: [otlp]\n      exporters: [count]\n')
        result = monitoring.with_eval_retention(monitoring.without_collector_debug(original))
        self.assertIn('      exporters: [debug]\n    logs/count:', result)
        self.assertIn('  debug:\n    verbosity: basic\n', result)
        self.assertNotIn('detailed', result)
        self.assertIn('exporters: [count]', result)
        self.assertIn('exporters: [prometheus]', result)
        self.assertEqual(result, monitoring.with_eval_retention(monitoring.without_collector_debug(result)))

    def test_collector_handles_block_exporter_lists(self):
        original = ('exporters:\n  debug:\n    verbosity: detailed\n  otlp/jaeger: {}\n'
                    'service:\n  pipelines:\n    traces:\n      exporters:\n'
                    '        - debug\n        - otlp/jaeger\n    logs:\n      exporters:\n        - debug\n')
        result = monitoring.without_collector_debug(original)
        self.assertIn('    traces:\n      exporters: [otlp/jaeger]\n', result)
        self.assertIn('    logs:\n      exporters: [debug]\n', result)
        self.assertIn('verbosity: basic', result)

    def test_invalid_collector_config_is_not_applied(self):
        cluster = MagicMock()
        cluster.get.side_effect = [
            {'spec': {'template': {'spec': {'containers': [{'resources': {}}]}}}},
            {'data': {'otel-collector-config.yaml': 'processors:\n  batch: {}\nexporters:\n'
                      '  prometheus: {}\nservice:\n  pipelines:\n    metrics:\n'
                      '      receivers: [otlp]\n      processors: [batch]\n      exporters: [prometheus]\n'}},
        ]
        cluster.run.side_effect = subprocess.CalledProcessError(1, 'validate')
        with self.assertRaises(subprocess.CalledProcessError):
            monitoring.configure_collector(cluster, {})
        cluster.patch.assert_not_called()

    def test_forward_check_preserves_a_healthy_tunnel(self):
        with patch.object(monitoring, 'grafana_healthy', return_value=True), \
             patch.object(monitoring.subprocess, 'Popen') as start, \
             patch.object(monitoring.subprocess, 'run') as processes:
            monitoring.ensure_forward()
        start.assert_not_called()
        processes.assert_not_called()

    def test_forward_check_restarts_only_this_projects_stuck_tunnel(self):
        cluster = MagicMock(command=['kubectl', '--kubeconfig=/project/kubeconfig',
                                      '--context=kind-test', '--request-timeout=30s'])
        command = ' '.join(cluster.command + ['-n', 'otel-system', 'port-forward',
                                              '--address=127.0.0.1', 'service/grafana', '3002:3000'])
        listing = f'123 {command}\n456 kubectl --context=other port-forward service/grafana 3002:3000\n'
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(monitoring, 'LOCAL', Path(directory)), \
             patch.object(monitoring, 'Cluster', return_value=cluster), \
             patch.object(monitoring, 'grafana_healthy', side_effect=[False, False, True]), \
             patch.object(monitoring.subprocess, 'run', return_value=MagicMock(stdout=listing)), \
             patch.object(monitoring.subprocess, 'Popen') as start, \
             patch('os.kill') as kill, patch.object(monitoring.time, 'sleep'):
            monitoring.ensure_forward()
        kill.assert_called_once_with(123, monitoring.signal.SIGTERM)
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0][-1], 'forward')
        self.assertTrue(start.call_args.kwargs['start_new_session'])

    def test_forward_check_reports_failed_recovery(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(monitoring, 'LOCAL', Path(directory)), \
             patch.object(monitoring, 'Cluster', return_value=MagicMock(command=['kubectl'])), \
             patch.object(monitoring, 'grafana_healthy', return_value=False), \
             patch.object(monitoring.subprocess, 'run', return_value=MagicMock(stdout='')), \
             patch.object(monitoring.subprocess, 'Popen'), \
             patch.object(monitoring.time, 'monotonic', side_effect=[0, 31]):
            with self.assertRaisesRegex(RuntimeError, 'Grafana.*3002'):
                monitoring.ensure_forward()

    def test_forward_check_skips_monitoring_that_is_not_installed(self):
        cluster = MagicMock()
        cluster.run.return_value = ''
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(monitoring, 'LOCAL', Path(directory)), \
             patch.object(monitoring, 'Cluster', return_value=cluster), \
             patch.object(monitoring, 'grafana_healthy', return_value=False), \
             patch.object(monitoring.subprocess, 'Popen') as start:
            monitoring.ensure_forward()
        start.assert_not_called()

    def test_health_probe_rejects_timeout_invalid_response_and_unhealthy_database(self):
        for value in (TimeoutError(), b'not json', b'[]', b'{"database":"failing"}'):
            with self.subTest(value=value):
                client = MagicMock()
                if isinstance(value, Exception):
                    client.open.side_effect = value
                else:
                    response = client.open.return_value.__enter__.return_value
                    response.status = 200
                    response.read.return_value = value
                with patch.object(monitoring.request, 'build_opener', return_value=client):
                    self.assertFalse(monitoring.grafana_healthy())
                self.assertEqual(client.open.call_args.kwargs['timeout'], 3)

    def test_resources_are_loaded_from_service_sections_in_monitoring_config(self):
        from ax_local.resource_config import load_monitoring
        resources={'requests':{'cpu':'100m','memory':'128Mi'},'limits':{'cpu':'1','memory':'512Mi'}}
        prometheus={'requests':{'cpu':'100m','memory':'128Mi'},'limits':{'memory':'512Mi'}}
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'config').mkdir()
            (root/'config/monitoring.json').write_text(json.dumps({
                'grafana':{'environment':{'GF_USERS_ALLOW_SIGN_UP':'false'},'resources':resources},
                'prometheus':{'retention_time':'7d','resources':prometheus},
                'opentelemetry-collector':{'resources':{}}}))
            self.assertEqual(load_monitoring(root),{
                'grafana':{'environment':{'GF_USERS_ALLOW_SIGN_UP':'false'},'resources':resources},
                'prometheus':{'retention_time':'7d','resources':prometheus},
                'opentelemetry-collector':{'resources':{}}})

    def test_partial_resource_settings_still_reject_invalid_values(self):
        from ax_local.resource_config import load_monitoring
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'config').mkdir()
            for resources in ({'limits':{'memory':'8Gi'}},{'requests':{'cpu':'0m'}},
                              {'requests':{'cpu':'2'},'limits':{'cpu':'1'}},
                              {'limits':{'gpu':'1'}}):
                with self.subTest(resources=resources):
                    (root/'config/monitoring.json').write_text(json.dumps({'prometheus':{'resources':resources}}))
                    with self.assertRaises(ValueError):load_monitoring(root)

    def test_custom_scrape_interval_is_applied_without_changing_other_jobs(self):
        original='scrape_configs:\n  - job_name: existing\n    scrape_interval: 5s\n'
        updated=extend_prometheus_config(original,'local-control-plane','node.internal',scrape_interval='30s')
        self.assertTrue(updated.startswith(original))
        self.assertIn('job_name: popot-cadvisor\n    scrape_interval: 30s',updated)

    def test_cluster_totals_include_all_namespaces_and_ignore_display_filters(self):
        result = dashboard()
        for title, metric, unit in [('Cluster CPU (cores)', 'container_cpu_usage_seconds_total', 'cores'),
                                    ('Cluster memory (working set)', 'container_memory_working_set_bytes', 'bytes')]:
            chart = next(p for p in result['panels'] if p['title'] == title)
            expression = chart['targets'][0]['expr']
            self.assertIn(metric, expression)
            self.assertIn('sum(', expression)
            self.assertIn('namespace!=""', expression)
            self.assertIn('container!="POD"', expression)
            for name in ('namespace', 'pod', 'role', 'task', 'process'):
                self.assertNotIn('$' + name, expression)
            self.assertEqual(chart['fieldConfig']['defaults']['unit'], unit)
            nodes = chart['targets'][1]['expr']
            self.assertIn(metric, nodes)
            self.assertIn('sum(', nodes)
            self.assertIn('id="/"', nodes)
            self.assertIn('job="popot-cadvisor"', nodes)
            for name in ('namespace', 'pod', 'role', 'task', 'process'):
                self.assertNotIn('$' + name, nodes)

    def test_role_filters_include_history_and_scope_tasks_and_processes(self):
        result = dashboard()
        variables = {v['name']: v for v in result['templating']['list']}
        self.assertIn('role', variables)
        self.assertIn('sampled_at_seconds', variables['role']['query'])
        self.assertEqual(variables['role']['refresh'], 2)  # Time-range changes.
        self.assertNotIn('< 20', variables['role']['query'])  # Include finished work.
        for name in ('task', 'process'):
            self.assertIn('role=~"$role"', variables[name]['query'])
        for chart in result['panels']:
            expression = chart['targets'][0]['expr']
            if 'popot_sandbox_process_' in expression:
                self.assertIn('role=~"$role"', expression)
        history = next(p for p in result['panels'] if p['title'] == 'Tasks by role in selected period')
        self.assertIn('max_over_time(', history['targets'][0]['expr'])
        self.assertIn('[$__range]', history['targets'][0]['expr'])
        self.assertNotIn('< 20', history['targets'][0]['expr'])

    def test_agent_panels_group_by_root_call_and_session(self):
        result=dashboard()
        variables={item['name']:item for item in result['templating']['list']}
        for name in ('root_session_id','call_id','session_id'):
            self.assertIn(name,variables)
        for title in ('Agent activity by task','Agent CPU by task and role',
                      'Agent RSS by task and role','Agents involved in selected period'):
            chart=next(p for p in result['panels'] if p['title']==title)
            expression=chart['targets'][0]['expr']
            for label in ('root_session_id','call_id','session_id','role'):
                self.assertIn(label,expression)
            self.assertIn('root_session_id!=""',expression)
            self.assertIn('sampled_at_seconds',expression)
            self.assertIn('{{root_session_id}}',chart['targets'][0]['legendFormat'])

    def test_prometheus_extension_preserves_existing_jobs_and_is_idempotent(self):
        original = 'global:\n  scrape_interval: 15s\nscrape_configs:\n  - job_name: existing\n'
        updated = extend_prometheus_config(original, 'local-control-plane', 'node.internal')
        self.assertTrue(updated.startswith(original))
        self.assertIn('metrics/cadvisor', updated)
        self.assertIn('kube-state-metrics', updated)
        self.assertEqual(updated, extend_prometheus_config(updated, 'local-control-plane', 'node.internal'))

    def test_context_guard_rejects_remote_clusters(self):
        self.assertEqual(local_context({'context': 'kind-popot-ax'}), 'kind-popot-ax')
        with self.assertRaises(ValueError):
            local_context({'context': 'production'})

    def test_failed_history_copy_resumes_writer_and_removes_helper(self):
        cluster = MagicMock(command=['kubectl'])
        prom = {'metadata': {'creationTimestamp': '2026-12-19T10:00:00Z'},
                'spec': {'template': {'spec': {'securityContext': {},
                'volumes': [{'name': 'storage', 'emptyDir': {}}],
                'containers': [{'image': 'prometheus'}]}}}}
        with patch.object(monitoring.prometheus_history, 'restore', return_value=0) as restore, \
             patch('ax_local.cluster.resource_monitoring.subprocess.Popen') as source, \
             patch('ax_local.cluster.resource_monitoring.subprocess.run',
                   side_effect=subprocess.TimeoutExpired('tar', 30)):
            source.return_value.poll.return_value = None
            with self.assertRaises(subprocess.TimeoutExpired):
                migrate_prometheus_storage(cluster, prom)
        source.return_value.kill.assert_called_once_with()
        source.return_value.communicate.assert_called_once_with()
        restore.assert_called_once_with(cluster, 'popot-prometheus-migrate', '2026-12-19T10:00:00Z')
        calls = [c.args for c in cluster.run.call_args_list]
        self.assertIn(('-n', 'otel-system', 'exec', 'deployment/prometheus', '--', 'kill', '-CONT', '1'), calls)
        self.assertEqual(calls[-1], ('-n', 'otel-system', 'delete', 'pod', 'popot-prometheus-migrate', '--wait=false'))

    def test_process_charts_hide_cached_samples_after_exit(self):
        charts = [p for p in dashboard()['panels'] if p['title'].startswith('Sandbox')]
        self.assertEqual(len(charts), 3)
        self.assertTrue(all('sampled_at_seconds' in p['targets'][0]['expr'] for p in charts))
        self.assertTrue(all('< 20' in p['targets'][0]['expr'] for p in charts))


def test_resource_forward_runs_loop_once_and_stops(monkeypatch, tmp_path):
    from ax_local.cluster import resource_monitoring

    class Child:
        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(resource_monitoring, 'LOCAL', tmp_path)
    monkeypatch.setattr(resource_monitoring, 'Cluster', lambda: SimpleNamespace(command=['kubectl']))
    monkeypatch.setattr(resource_monitoring.fcntl, 'flock', lambda *args: None)
    with patch.object(resource_monitoring.signal, 'signal'), \
         patch.object(resource_monitoring.subprocess, 'Popen', return_value=Child()) as launch, \
         patch.object(resource_monitoring.time, 'sleep', side_effect=SystemExit(0)):
        with pytest.raises(SystemExit) as stopped:
            resource_monitoring.forward()
    assert stopped.value.code == 0
    launch.assert_called_once_with(['kubectl', *resource_monitoring.FORWARD_ARGS], stdout=subprocess.DEVNULL)


if __name__ == '__main__':
    unittest.main()
