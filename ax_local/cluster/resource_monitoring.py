"""Extend the existing local Prometheus with pod and sandbox resource metrics.

Usage: python3 ax_local/cluster/resource_monitoring.py install
       python3 ax_local/cluster/resource_monitoring.py ensure-forward
       python3 ax_local/cluster/resource_monitoring.py forward
The forward command supervises a loopback-only Grafana port-forward; it exits
when another copy already holds the lock. No host PID namespace is required.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import signal
import subprocess
import sys
import time
from urllib import request
from urllib.parse import urlencode

if __package__:
    from .resource_dashboard import dashboard
else:
    from resource_dashboard import dashboard

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))
from ax_local.resource_config import load_monitoring
from ax_local.cluster.build_versions import BUILD_VERSIONS
from ax_local.cluster import prometheus_history

LOCAL = ROOT / 'ax_local/.local'
NS = 'otel-system'
FORWARD_ARGS = ['-n', NS, 'port-forward', '--address=127.0.0.1',
                'service/grafana', '3002:3000']
BEGIN, END = '  # popot-resources begin', '  # popot-resources end'
PROMETHEUS_CONFIG = 'prometheus.yml'


def local_context(config: dict) -> str:
    context = config['context']
    if not context.startswith('kind-'):
        raise ValueError('resource monitoring only supports the local kind cluster')
    return context


def extend_prometheus_config(original: str, node: str, address: str, *, scrape_interval: str = '15s') -> str:
    if BEGIN in original:
        start, end = original.index(BEGIN), original.index(END) + len(END)
        original = original[:start] + original[end:].lstrip('\n')
    # Keep the upstream metrics allow-list, adding only our sandbox metrics.
    original = original.replace('(substrate|otelcol)_.*', '(substrate|otelcol|popot)_.*')
    return original.rstrip('\n') + '\n' + f'''{BEGIN}
  - job_name: popot-cadvisor
    scrape_interval: {scrape_interval}
    metrics_path: /metrics/cadvisor
    scheme: https
    authorization:
      credentials_file: /var/run/secrets/kubernetes.io/serviceaccount/token
    tls_config:
      ca_file: /etc/kubelet-tls/ca.pem
      server_name: {node}
    static_configs:
      - targets: ['{address}:10250']
        labels:
          node: {node}
    metric_relabel_configs:
      - source_labels: [__name__]
        action: keep
        regex: 'container_(cpu_usage_seconds_total|cpu_cfs_.*|memory_working_set_bytes|memory_rss|memory_usage_bytes|spec_memory_limit_bytes)|machine_(cpu_cores|memory_bytes)'
  - job_name: popot-kube-state-metrics
    static_configs:
      - targets: ['kube-state-metrics.otel-system.svc:8080']
  - job_name: popot-memory
    metrics_path: /internal/popot-memory-metrics
    static_configs:
      - targets: ['popot-memory-cognee-1:8000']
  - job_name: popot-evals
    static_configs:
      - targets: ['opentelemetry-collector.otel-system.svc:8890']
{END}
'''


def without_collector_debug(original: str) -> str:
    """Keep summary logging only where debug is the sole destination."""
    def remove_duplicate_debug(match):
        if match['inline'] is not None:
            names = [name.strip() for name in match['inline'].split(',')]
        else:
            names = [line.partition('-')[2].strip() for line in match['block'].splitlines()[1:]]
        if 'debug' not in names:
            return match[0]
        sinks = [name for name in names if name != 'debug'] or ['debug']
        return match['key'] + ' [' + ', '.join(sinks) + ']'

    updated = re.sub(r'(?m)^(?P<key> +exporters:) *(?:\[(?P<inline>[^\]\n]*)\]|'
                     r'(?P<block>(?:\n +- +\S+)+))', remove_duplicate_debug, original)
    debug = '  debug:\n    verbosity: basic\n' if 'exporters: [debug]' in updated else ''
    return re.sub(r'(?m)^ {2}debug: *\n(?: {4}[^\n]*\n|[ \t]*\n)*', debug, updated)


def with_eval_retention(original):
    """Keep saved eval gauges scrapeable for seven days; leave runtime expiry alone."""
    config = re.sub(r'(?ms)^( +)# popot-evals begin\n.*?^\1# popot-evals end\n', '', original)
    for section, block in {
        'processors': '''  filter/popot-runtime:
    error_mode: propagate
    metric_conditions:
      - IsMatch(metric.name, "^popot[.]eval[.]")
  filter/popot-evals:
    error_mode: propagate
    metric_conditions:
      - not IsMatch(metric.name, "^popot[.]eval[.]")
''',
        'exporters': '''  prometheus/evals:
    endpoint: 0.0.0.0:8890
    metric_expiration: 168h
''',
    }.items():
        config, count = re.subn('(?m)^' + section + ':\n', section + ':\n  # popot-evals begin\n' +
                                block + '  # popot-evals end\n', config, count=1)
        if count != 1:
            raise RuntimeError(f'Collector config is missing {section}')

    def runtime_processors(match):
        names = [name.strip() for name in match[2].split(',')
                 if name.strip() and name.strip() != 'filter/popot-runtime']
        return match[1] + ' [filter/popot-runtime' + ''.join(', ' + name for name in names) + ']'

    config, count = re.subn(r'(?m)^(    metrics:\n(?:      [^\n]*\n)*?      processors:) *\[([^\]\n]*)\]',
                            runtime_processors, config, count=1)
    if count != 1:
        raise RuntimeError('Unexpected Collector metrics pipeline; cannot configure eval retention')
    return config.replace('  pipelines:\n', '''  pipelines:
    # popot-evals begin
    metrics/evals:
      receivers: [otlp]
      processors: [filter/popot-evals]
      exporters: [prometheus/evals]
    # popot-evals end
''', 1)


def configure_collector(cluster, resources):
    collector = cluster.get('deployment', 'opentelemetry-collector')['spec']['template']['spec']
    name, key = 'opentelemetry-collector-config', 'otel-collector-config.yaml'
    original = cluster.get('configmap', name)['data'][key]
    config = with_eval_retention(without_collector_debug(original))
    # Validate with the installed Collector before changing its running config.
    cluster.run('-n', NS, 'exec', '-i', 'deployment/opentelemetry-collector', '--',
                '/otelcol-contrib', 'validate', '--config=/dev/stdin', input=config)
    if config != original:
        cluster.patch('configmap', name, {'data': {key: config}})
    ports = cluster.get('service', 'opentelemetry-collector')['spec']['ports']
    if not any(port['port'] == 8890 for port in ports):
        cluster.patch('service', 'opentelemetry-collector', {'spec': {'ports': [*ports,
            {'name': 'eval-metrics', 'port': 8890, 'targetPort': 8890}]}})
    if resources is not None:
        collector['containers'][0]['resources'] = resources
    cluster.patch('deployment', 'opentelemetry-collector', {'spec': {'template': {
        'metadata': {'annotations': {'popot.dev/collector-config': hashlib.sha256(config.encode()).hexdigest()}},
        'spec': collector}}})


class Cluster:
    def __init__(self):
        config = json.loads((ROOT / 'ax_local/config.json').read_text())
        self.context = local_context(config)
        self.command = ['kubectl', f'--kubeconfig={LOCAL / "ax04/kubeconfig"}',
                        f'--context={self.context}', '--request-timeout=30s']

    def run(self, *args, input=None):
        return subprocess.run(self.command + list(args), input=input, text=True,
                              check=True, capture_output=True, timeout=660).stdout

    def get(self, kind, name):
        return json.loads(self.run('-n', NS, 'get', kind, name, '-o', 'json'))

    def apply(self, objects):
        print(self.run('apply', '-f', '-', input=json.dumps(
            {'apiVersion': 'v1', 'kind': 'List', 'items': objects})).strip())

    def patch(self, kind, name, value):
        self.run('-n', NS, 'patch', kind, name, '--type=merge', '-p', json.dumps(value))


def obj(kind, name, **fields):
    return {'apiVersion': 'v1', 'kind': kind,
            'metadata': {'name': name, 'namespace': NS}, **fields}


def pvc(name, size):
    return obj('PersistentVolumeClaim', name, spec={
        'accessModes': ['ReadWriteOnce'], 'resources': {'requests': {'storage': size}}})


def deployment(name, image, *, args=None, ports=None, env=None, volumes=None, mounts=None,
               service_account=None, uid=65534, resources):
    container = {'name': name, 'image': image, 'ports': ports or [],
                 'resources': resources,
                 'securityContext': {'allowPrivilegeEscalation': False,
                                     'capabilities': {'drop': ['ALL']}}}
    for key, value in [('args', args), ('env', env), ('volumeMounts', mounts)]:
        if value:
            container[key] = value
    spec = {'automountServiceAccountToken': bool(service_account),
            'securityContext': {'runAsNonRoot': True, 'runAsUser': uid, 'fsGroup': uid,
                                'seccompProfile': {'type': 'RuntimeDefault'}},
            'containers': [container], 'volumes': volumes or []}
    if service_account:
        spec['serviceAccountName'] = service_account
    result = obj('Deployment', name, spec={'replicas': 1, 'strategy': {'type': 'Recreate'},
        'selector': {'matchLabels': {'app': name}},
        'template': {'metadata': {'labels': {'app': name}}, 'spec': spec}})
    result['apiVersion'] = 'apps/v1'
    return result


def migrate_prometheus_storage(cluster, prom):
    """Copy the existing TSDB while its writer is briefly stopped, then resume.

    The 30-second copy deadline is shorter than the existing liveness failure
    window. Both writer resumption and pipe cleanup happen even on failure.
    """
    spec = prom['spec']['template']['spec']
    if not any(v['name'] == 'storage' and 'emptyDir' in v for v in spec['volumes']):
        return
    name = 'popot-prometheus-migrate'
    helper = obj('Pod', name, spec={
        'restartPolicy': 'Never', 'automountServiceAccountToken': False,
        'securityContext': spec['securityContext'],
        'containers': [{'name': 'copy', 'image': spec['containers'][0]['image'],
                        'command': ['sh', '-c', 'sleep 1800'],
                        'volumeMounts': [{'name': 'data', 'mountPath': '/data'}]}],
        'volumes': [{'name': 'data', 'persistentVolumeClaim': {'claimName': 'prometheus-resource-data'}}]})
    cluster.apply([helper])
    try:
        cluster.run('-n', NS, 'wait', '--for=condition=Ready', f'pod/{name}', '--timeout=60s')
        # Restore only into the detached PVC. The running writer stays available throughout.
        restored = prometheus_history.restore(cluster, name, prom['metadata']['creationTimestamp'])
        if restored:
            print(f'Restored {restored} archived Prometheus blocks', flush=True)
        cluster.run('-n', NS, 'exec', 'deployment/prometheus', '--', 'kill', '-STOP', '1')
        try:
            source = subprocess.Popen(cluster.command + ['-n', NS, 'exec', 'deployment/prometheus',
                '--', 'tar', '-C', '/prometheus', '-cf', '-', '.'], stdout=subprocess.PIPE,
                stderr=subprocess.PIPE)
            try:
                subprocess.run(cluster.command + ['-n', NS, 'exec', '-i', name, '--',
                    'tar', '-C', '/data', '-xf', '-'], stdin=source.stdout,
                    capture_output=True, check=True, timeout=30)
                source.stdout.close()
                _, errors = source.communicate(timeout=3)
                if source.returncode:
                    raise RuntimeError('Prometheus history copy failed: ' + errors.decode())
            finally:
                if source.poll() is None:
                    source.kill()
                source.communicate()
        finally:
            cluster.run('-n', NS, 'exec', 'deployment/prometheus', '--', 'kill', '-CONT', '1')
    finally:
        cluster.run('-n', NS, 'delete', 'pod', name, '--wait=false')


def configure_jaeger(cluster):
    containers = cluster.get('deployment', 'jaeger')['spec']['template']['spec']['containers']
    jaeger, = (c for c in containers if c['name'] == 'jaeger')
    # Jaeger 2 embeds the all-in-one config. Replace stale v1 flags on interrupted upgrades.
    setting = '--set=extensions.jaeger_storage.backends.some_storage.memory.max_traces='
    args = [arg for arg in jaeger.get('args', []) if not arg.startswith(('--memory.max-traces=', setting))]
    args.append(setting + '10000')
    limits = jaeger.setdefault('resources', {}).setdefault('limits', {})
    if jaeger.get('args') == args and limits.get('memory') == '512Mi':
        return
    jaeger['args'] = args
    limits['memory'] = '512Mi'
    cluster.patch('deployment', 'jaeger', {'spec': {'template': {'spec': {'containers': containers}}}})


def install():
    cluster = Cluster()
    settings = load_monitoring(ROOT)
    overrides = {name: service['resources'] for name, service in settings.items() if 'resources' in service}
    node = json.loads(cluster.run('get', 'nodes', '-o', 'json'))['items']
    expected = cluster.context.removeprefix('kind-') + '-control-plane'
    if len(node) != 1 or node[0]['metadata']['name'] != expected:
        raise ValueError('expected the single-node local AX kind cluster')
    address = next(a['address'] for a in node[0]['status']['addresses'] if a['type'] == 'InternalIP')
    # Pin the public serving certificate, keeping kubelet TLS verification on.
    cert = subprocess.run(['docker', 'exec', expected, 'openssl', 'x509', '-in',
                           '/var/lib/kubelet/pki/kubelet.crt', '-outform', 'PEM'],
                          text=True, capture_output=True, check=True, timeout=15).stdout
    role = {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'ClusterRole',
            'metadata': {'name': 'popot-resource-metrics'}, 'rules': [
                {'apiGroups': [''], 'resources': ['nodes/metrics'], 'resourceNames': [expected], 'verbs': ['get']}]}
    state_role = {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'ClusterRole',
                  'metadata': {'name': 'popot-resource-state'}, 'rules': [
                      {'apiGroups': [''], 'resources': ['nodes', 'pods'], 'verbs': ['get', 'list', 'watch']}]}
    def binding(name, account, role_name):
        return {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'ClusterRoleBinding',
                'metadata': {'name': name},
                'roleRef': {'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'ClusterRole',
                            'name': role_name},
                'subjects': [{'kind': 'ServiceAccount', 'name': account, 'namespace': NS}]}
    ksm = deployment('kube-state-metrics', 'registry.k8s.io/kube-state-metrics/kube-state-metrics:' + BUILD_VERSIONS['KUBE_STATE_METRICS_VERSION'],
                     resources=overrides['kube-state-metrics'],
                     args=['--resources=pods,nodes', '--port=8080'],
                     ports=[{'containerPort': 8080}], service_account='kube-state-metrics')
    ksm['spec']['template']['spec']['containers'][0]['readinessProbe'] = {
        'httpGet': {'path': '/healthz', 'port': 8080}, 'initialDelaySeconds': 5}
    cluster.apply([pvc('prometheus-resource-data', '2Gi'), pvc('grafana-resource-data', '1Gi'),
                   obj('ConfigMap', 'popot-kubelet-tls', data={'ca.pem': cert}), role, state_role,
                   binding('popot-resource-prometheus', 'prometheus', 'popot-resource-metrics'),
                   obj('ServiceAccount', 'kube-state-metrics'),
                   binding('popot-resource-state', 'kube-state-metrics', 'popot-resource-state'), ksm,
                   obj('Service', 'kube-state-metrics', spec={'selector': {'app': 'kube-state-metrics'},
                       'ports': [{'port': 8080, 'targetPort': 8080}]})])

    # Recover an OOM-crashed pod before running config validation inside it.
    prom = cluster.get('deployment', 'prometheus')
    containers = prom['spec']['template']['spec']['containers']
    if 'prometheus' in overrides and containers[0].get('resources') != overrides['prometheus']:
        containers[0]['resources'] = overrides['prometheus']
        cluster.patch('deployment', 'prometheus', {'spec': {'template': {'spec': {'containers': containers}}}})
        print(cluster.run('-n', NS, 'rollout', 'status', 'deployment/prometheus', '--timeout=120s').strip())

    config = cluster.get('configmap', 'prometheus-config')['data']
    config[PROMETHEUS_CONFIG] = extend_prometheus_config(config[PROMETHEUS_CONFIG], expected, address,
        scrape_interval=settings['prometheus']['scrape_interval'])
    cluster.run('-n', NS, 'exec', '-i', 'deployment/prometheus', '--', 'promtool', 'check',
                'config', '--syntax-only', '/dev/stdin', input=config[PROMETHEUS_CONFIG])
    cluster.patch('configmap', 'prometheus-config', {'data': config})
    prom = cluster.get('deployment', 'prometheus')
    migrate_prometheus_storage(cluster, prom)
    spec = prom['spec']['template']['spec']
    containers = spec['containers']
    if 'prometheus' in overrides:
        containers[0]['resources'] = overrides['prometheus']
    args = [a for a in containers[0]['args'] if not a.startswith(
        ('--storage.tsdb.retention.', '--web.enable-otlp-receiver', '--no-web.enable-otlp-receiver'))]
    containers[0]['args'] = args + ['--storage.tsdb.retention.time=' + settings['prometheus']['retention_time'],
                                     '--storage.tsdb.retention.size=' + settings['prometheus']['retention_size'],
                                     '--web.enable-otlp-receiver']
    if not any(v['name'] == 'kubelet-tls' for v in spec['volumes']):
        spec['volumes'].append({'name': 'kubelet-tls', 'configMap': {'name': 'popot-kubelet-tls'}})
        containers[0]['volumeMounts'].append({'name': 'kubelet-tls', 'mountPath': '/etc/kubelet-tls', 'readOnly': True})
    for volume in spec['volumes']:
        if volume['name'] == 'storage':
            volume.clear()
            volume.update({'name': 'storage', 'persistentVolumeClaim': {'claimName': 'prometheus-resource-data'}})
    digest = hashlib.sha256(json.dumps(config, sort_keys=True).encode() + cert.encode()).hexdigest()
    cluster.patch('deployment', 'prometheus', {'spec': {'strategy': {'type': 'Recreate', 'rollingUpdate': None},
        'template': {'metadata': {'annotations': {'popot.dev/resource-config': digest}}, 'spec': spec}}})

    configure_grafana(cluster, settings)
    configure_jaeger(cluster)
    configure_collector(cluster, overrides.get('opentelemetry-collector'))
    for name in ['prometheus', 'jaeger', 'kube-state-metrics', 'grafana', 'opentelemetry-collector']:
        print(cluster.run('-n', NS, 'rollout', 'status', f'deployment/{name}', '--timeout=600s').strip())
    cluster.run('-n', NS, 'exec', 'deployment/prometheus', '--', 'promtool', 'check', 'config',
                '/etc/prometheus/prometheus.yml')
    ensure_forward()
    restore_evals()
    print('Resource dashboard: http://127.0.0.1:3002/d/popot-resources')


def configure_grafana(cluster, settings):
    from ax_local.cluster.memory_dashboard import dashboard as memory_dashboard
    from ax_local.cluster.eval_dashboard import dashboard as eval_dashboard
    from ax_local.cluster.trace_eval_dashboard import dashboard as trace_dashboard

    provision = settings['grafana']['datasources']
    providers = settings['grafana']['dashboard_providers']
    data = {'datasources.yaml': json.dumps(provision), 'dashboards.yaml': json.dumps(providers),
            'resources.json': json.dumps(dashboard())}
    eval_data = {'evals.json': json.dumps(eval_dashboard(), ensure_ascii=False, separators=(',', ':'))}
    trace_data = {'trace-evals.json': json.dumps(trace_dashboard(settings['grafana'].get('usage_warnings'))),
                  'memory.json': json.dumps(memory_dashboard())}
    grafana = deployment('grafana', 'grafana/grafana:' + BUILD_VERSIONS['GRAFANA_VERSION'], uid=472,
        resources=settings['grafana']['resources'],
        ports=[{'name': 'web', 'containerPort': 3000}],
        env=[{'name': k, 'value': v} for k, v in settings['grafana']['environment'].items()],
        volumes=[{'name': 'data', 'persistentVolumeClaim': {'claimName': 'grafana-resource-data'}},
                 {'name': 'config', 'configMap': {'name': 'popot-grafana-config'}},
                 {'name': 'eval-config', 'configMap': {'name': 'popot-eval-dashboard'}},
                 {'name': 'trace-config', 'configMap': {'name': 'popot-trace-dashboard'}}],
        mounts=[{'name': 'data', 'mountPath': '/var/lib/grafana'},
                *[{'name': 'config', 'mountPath': path, 'subPath': key, 'readOnly': True} for key, path in [
                  ('datasources.yaml', '/etc/grafana/provisioning/datasources/prometheus.yaml'),
                  ('dashboards.yaml', '/etc/grafana/provisioning/dashboards/popot.yaml'),
                  ('resources.json', '/var/lib/grafana/dashboards/resources.json')]],
                {'name': 'eval-config', 'mountPath': '/var/lib/grafana/dashboards/evals.json',
                 'subPath': 'evals.json', 'readOnly': True},
                {'name': 'trace-config', 'mountPath': '/var/lib/grafana/dashboards/traces',
                 'readOnly': True}])
    grafana['spec']['template']['metadata']['annotations'] = {
        'popot.dev/resource-config': hashlib.sha256(json.dumps([data, eval_data, trace_data], sort_keys=True).encode()).hexdigest()}
    grafana['spec']['template']['spec']['containers'][0]['readinessProbe'] = {
        'httpGet': {'path': '/api/health', 'port': 3000}, 'initialDelaySeconds': 10}
    cluster.apply([obj('ConfigMap', 'popot-grafana-config', data=data),
                   obj('ConfigMap', 'popot-eval-dashboard', data=eval_data),
                   obj('ConfigMap', 'popot-trace-dashboard', data=trace_data), grafana,
                   obj('Service', 'grafana', spec={'selector': {'app': 'grafana'},
                       'ports': [{'port': 3000, 'targetPort': 3000}]})])


def install_evals():
    install()
    print('Eval dashboard: http://127.0.0.1:3002/d/popot-evals')


def restore_evals():
    from evals.restore_metrics import restore_prometheus

    lookback = load_monitoring(ROOT)['prometheus']['retention_time']
    query = 'last_over_time({__name__=~"popot_eval_.*"}[' + lookback + '])'
    url = '/api/v1/namespaces/' + NS + '/services/prometheus:9090/proxy/api/v1/query?' + urlencode({'query': query})
    data = json.loads(Cluster().run('get', '--raw', url))
    if data.get('status') != 'success':
        raise RuntimeError('Cannot restore eval history from Prometheus: ' + data.get('errorType', 'unknown'))
    print('Restored eval metrics from Prometheus: ' + json.dumps(restore_prometheus(data['data']['result'])), flush=True)


def grafana_healthy():
    try:
        client = request.build_opener(request.ProxyHandler({}))
        with client.open('http://127.0.0.1:3002/api/health', timeout=3) as response:
            health = json.loads(response.read(8192))
            return response.status == 200 and isinstance(health, dict) and health.get('database') == 'ok'
    except (OSError, ValueError):
        return False


def ensure_forward():
    if grafana_healthy():
        return
    LOCAL.mkdir(parents=True, exist_ok=True)
    # Serialize recovery without competing for the long-lived supervisor's lock.
    with (LOCAL / 'resource-monitoring-recovery.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if grafana_healthy():
            return
        cluster = Cluster()
        if not cluster.run('-n', NS, 'get', 'service', 'grafana', '--ignore-not-found', '-o', 'name').strip():
            print('Grafana is not installed; run resource_monitoring.py install')
            return
        expected = ' '.join(cluster.command + FORWARD_ARGS)
        processes = subprocess.run(['ps', '-axo', 'pid=,command='], check=True,
                                   capture_output=True, text=True, timeout=5).stdout
        for line in processes.splitlines():
            pid, command = line.strip().split(maxsplit=1)
            # Match the exact project kubeconfig, context, service and port.
            # Never kill an unrelated listener on 3002 or the supervisor.
            if command == expected:
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
        print('Recovering Grafana connection on 127.0.0.1:3002', flush=True)
        with (LOCAL / 'resource-monitoring-forward.log').open('ab') as log:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'forward'],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if grafana_healthy():
                print('Grafana connection restored', flush=True)
                return
            time.sleep(1)
        raise RuntimeError('Grafana on 127.0.0.1:3002 did not recover; see '
                           + str(LOCAL / 'resource-monitoring-forward.log'))


def forward():
    cluster = Cluster()
    LOCAL.mkdir(parents=True, exist_ok=True)
    with (LOCAL / 'resource-monitoring-forward.lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        def stop_forward(*_):
            raise SystemExit(0)
        signal.signal(signal.SIGTERM, stop_forward)
        while True:
            command = cluster.command + FORWARD_ARGS
            # kubectl prints a line per Grafana connection. Keep errors only.
            child = subprocess.Popen(command, stdout=subprocess.DEVNULL)
            try:
                child.wait()
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
            time.sleep(5)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['install', 'install-evals', 'forward', 'ensure-forward'])
    command = parser.parse_args().command
    try:
        {'install': install, 'install-evals': install_evals, 'forward': forward, 'ensure-forward': ensure_forward}[command]()
    except (subprocess.CalledProcessError, RuntimeError) as error:
        print(getattr(error, 'stderr', None) or str(error), file=sys.stderr)
        raise SystemExit(1)
