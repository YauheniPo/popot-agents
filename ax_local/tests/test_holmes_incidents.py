"""Automatic investigations use local AX observations and the existing job API."""
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock, patch

import pytest

from ax_local.api.cron import CronScheduler
from ax_local.api.holmes_incidents import IncidentMonitor
from ax_local.api.project_operator import ProjectOperations
from ax_local.cluster.resource_dashboard import dashboard

NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)


def idle_pool():
    return Mock(status=lambda: {'active': 0, 'pending': 0, 'ready': 0, 'error': None})


@pytest.fixture
def cluster(monkeypatch):
    monkeypatch.setenv('HOLMES_MODEL', 'ax-free')
    monkeypatch.setenv('OMNIROUTE_API_KEY', 'example')
    monkeypatch.setattr('ax_local.cluster.holmes.omniroute_ca_bundle', lambda: 'public')
    ops = ProjectOperations({}, None)
    jobs = []

    def kube(*args, payload=None):
        if 'jobs' in args:
            key, _, value = args[args.index('-l') + 1].partition('=')
            items = [job for job in jobs if key in job['metadata']['labels']
                     and (not value or job['metadata']['labels'][key] == value)]
            return json.dumps({'items': items})
        if 'create' in args:
            payload['metadata'].update(name='holmes-ax-example', creationTimestamp=NOW.isoformat())
            jobs.append(payload)
            return json.dumps(payload)
        if 'get' in args and '--raw' in args:
            return json.dumps({'status': 'success', 'data': {'resultType': 'vector', 'result': []}})
        return '{}'

    monkeypatch.setattr(ops, '_kube', kube)
    return ops, jobs


def test_http_outage_is_coalesced_across_restarts_and_history_never_returns_job_spec(cluster):
    ops, jobs = cluster
    for _ in range(2):
        monitor = IncidentMonitor(ops, idle_pool())
        monitor.http_503.set()
        monitor.poll(NOW)
    assert len(jobs) == 1
    container = jobs[0]['spec']['template']['spec']['containers'][0]
    assert '503' in container['command'][-1]
    result = ops.inspect('holmes', {'history': True})
    assert result['incidents'][0]['trigger'] == 'http-503'
    assert result['incidents'][0]['job'] == 'holmes-ax-example'
    assert 'containers' not in json.dumps(result)


def test_worker_capacity_wait_requires_two_consecutive_observations(cluster):
    ops, jobs = cluster
    state = {'active': 0, 'pending': 0, 'ready': 0, 'error': None}
    monitor = IncidentMonitor(ops, Mock(status=lambda: state))
    monitor.poll(NOW)
    monitor.poll(NOW)
    state['pending'] = 1
    monitor.poll(NOW)
    assert not jobs
    monitor.poll(NOW)
    assert ops.incident_history()[0]['trigger'] == 'worker-unavailable'


@pytest.mark.parametrize('model', ['ax-paid', '', 'other'])
def test_automatic_investigations_do_not_follow_non_free_routes(cluster, monkeypatch, model):
    ops, jobs = cluster
    monkeypatch.setenv('HOLMES_MODEL', model)
    monitor = IncidentMonitor(ops)
    monitor.http_503.set()
    monitor.poll(NOW)
    assert not jobs


def oom_sample(age=20, reason='OOMKilled', namespace='ate-workers'):
    return {'metric': {'namespace': namespace, 'pod': 'ax-worker-a1', 'container': 'worker',
                       'reason': reason, 'untrusted': 'private log data'},
            'value': [NOW.timestamp(), str(NOW.timestamp() - age)]}


def test_only_fresh_observed_oom_is_saved_and_analyzed_once(cluster):
    ops, jobs = cluster
    metrics = {'status': 'success', 'data': {'resultType': 'vector', 'result': [
        oom_sample(900), oom_sample(reason='Error'), oom_sample(namespace='ax-diagnostics'),
        {'metric': {'reason': 'OOMKilled', 'namespace': 'ax-system', 'pod': 'bad input'}},
        oom_sample(), oom_sample()]}}
    with patch.object(ops, '_proxy', return_value=metrics), patch.object(ops, '_memory') as client:
        monitor = IncidentMonitor(ops, idle_pool())
        monitor.poll(NOW)
        monitor.poll(NOW)
        client.return_value.remember.assert_called_once()
        data = client.return_value.remember.call_args.args[0]
    assert len(jobs) == 1
    assert ops.incident_history()[0]['trigger'] == 'oom'
    assert 'ax-worker-a1' in jobs[0]['spec']['template']['spec']['containers'][0]['command'][-1]
    memory = json.loads(data)
    assert memory['project'] == 'popot-agents'
    assert memory['memories'][0]['kind'] == 'failure'
    assert 'OOMKilled' in data
    assert '2026-12-21T11:59:40' in data
    assert 'private log data' not in data
    assert 'kube_pod_container_status_last_terminated' in data


def test_grafana_reports_observed_phases_duration_and_cost_of_holmes_jobs():
    panels = dashboard()['panels']
    charts = [item for item in panels if item['title'].startswith('Holmes ')]
    assert len(charts) == 4
    expressions = []
    for item in charts:
        expr = item['targets'][0]['expr']
        assert 'namespace="ax-diagnostics"' in expr
        assert 'pod=~"holmes-ax-.+"' in expr
        assert item['gridPos']['y'] >= 104
        expressions.append(expr)
    assert 'kube_pod_status_phase' in expressions[0]
    assert 'phase' in expressions[0]
    assert 'kube_pod_completion_time' in expressions[1]
    assert 'kube_pod_start_time' in expressions[1]
    assert 'container_memory_working_set_bytes' in expressions[2]
    assert 'container_cpu_usage_seconds_total' in expressions[3]


def test_recent_or_over_budget_investigations_never_launch_another_job(cluster):
    ops, jobs = cluster
    monitor = IncidentMonitor(ops, idle_pool())
    for ages in ([5], [1000, 2000, 4000, 8000]):
        history = [{'created': (NOW - timedelta(seconds=seconds)).isoformat(), 'state': 'failed'}
                   for seconds in ages]
        with patch.object(ops, 'incident_history', return_value=history):
            monitor.http_503.set()
            monitor.poll(NOW)
    assert not jobs


def test_probe_failure_survives_prometheus_outage(cluster):
    ops, jobs = cluster
    monitor = IncidentMonitor(ops, idle_pool())
    cron = CronScheduler({}, {}, None)
    cron.worker_unavailable = monitor.worker_unavailable
    cron._record_probe({}, {'ok': False, 'reason': 'dns_timeout'})
    monitor.poll(NOW)
    assert not jobs
    cron._record_probe({}, {'ok': False, 'reason': 'worker_unavailable'})
    with patch.object(ops, '_proxy', side_effect=RuntimeError('offline')):
        monitor.poll(NOW)
    assert ops.incident_history()[0]['trigger'] == 'worker-unavailable'


@pytest.mark.parametrize('reply', [RuntimeError('offline'), {'status': 'failed'}])
def test_memory_outage_does_not_prevent_diagnosis(cluster, reply):
    ops, jobs = cluster
    metrics = {'status': 'success', 'data': {'resultType': 'vector', 'result': [oom_sample()]}}
    with patch.object(ops, '_proxy', return_value=metrics), patch.object(ops, '_memory') as client:
        client.return_value.remember.side_effect = [reply]
        monitor = IncidentMonitor(ops, idle_pool())
        monitor.poll(NOW)
    assert len(jobs) == 1


def test_finished_jobs_expire_from_the_automatic_quota(cluster):
    ops, jobs = cluster
    monitor = IncidentMonitor(ops, idle_pool())
    for age in (1000, 2000, 3000, 86401):
        jobs.append({'metadata': {'name': f'holmes-ax-previous-{age}', 'labels': {'popot.dev/incident': 'oom'},
                                  'creationTimestamp': (NOW - timedelta(seconds=age)).isoformat()},
                     'status': {'succeeded': 1}})
    monitor.http_503.set()
    monitor.poll(NOW)
    assert len(jobs) == 5
    assert ops.incident_history()[0]['trigger'] == 'http-503'


def test_disabled_and_stopped_monitor_do_not_query_the_cluster(cluster):
    ops, jobs = cluster
    monitor = IncidentMonitor(ops)
    pool = Mock()
    monitor.policy['enabled'] = False
    monitor.start(pool)
    monitor.close()
    assert not monitor.thread.is_alive()
    monitor = IncidentMonitor(ops)
    monitor.start(pool)
    try:
        assert monitor.thread.is_alive()
    finally:
        monitor.close()
    assert not monitor.thread.is_alive()
    monitor.http_503.set()
    monitor.poll(NOW)
    pool.status.assert_not_called()
    assert not jobs


def test_monitor_recovers_on_the_next_poll_without_leaking_error_details(cluster, capsys):
    ops, jobs = cluster
    pool = Mock()
    pool.status.side_effect = [RuntimeError('private detail'), idle_pool().status()]
    monitor = IncidentMonitor(ops)
    monitor.http_503.set()
    with patch.object(monitor.stopped, 'wait', side_effect=[False, False, True]):
        monitor.start(pool)
        monitor.thread.join(2)
    monitor.close()
    assert len(jobs) == 1
    events = capsys.readouterr().err
    assert 'holmes_monitor_error' in events
    assert 'private detail' not in events
