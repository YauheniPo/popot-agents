import subprocess
from unittest.mock import Mock, patch

import pytest

from popot_agents import tools


@pytest.mark.parametrize('stdout', ['', '{bad'])
def test_readiness_diagnoses_invalid_output_without_exposing_credentials(stdout):
    args = dict(repository='owner/repo', number=1, sonar_project='', coverage_scope='patch', minimum_coverage=100)
    result = subprocess.CompletedProcess([], 1, stdout, 'Authorization: private-value\nRuntimeError: api.github.com: HTTP 403\n')
    with patch.object(tools, 'safe_tool_env', return_value={'GITHUB_PERSONAL_ACCESS_TOKEN': 'fixture'}), \
            patch.object(subprocess, 'run', return_value=result), pytest.raises(tools.ToolExecutionError) as error:
        tools.execute_tool('pr_readiness', args, ['pr_readiness'])
    assert 'exit_code=1' in str(error.value)
    assert 'HTTP 403' in str(error.value)
    assert 'private-value' not in str(error.value)


@pytest.mark.parametrize('stderr, expected', [
    ('TimeoutError: private-value', ', TimeoutError'),
    ('RuntimeError: private-value', ''),
    ('RuntimeError: api.github.com: HTTP 403 private-value', ''),
])
def test_readiness_only_reports_known_error_categories(stderr, expected):
    result = subprocess.CompletedProcess([], -9, '', stderr)
    assert tools._readiness_error(result) == 'PR readiness unavailable: exit_code=-9, empty stdout' + expected


def test_turn_history_preserves_checkpoints_and_isolates_users_and_tasks(tmp_path):
    import json
    import sqlite3
    from uuid import uuid4

    from memory.turn_status import _tasks, summary

    user = uuid4()
    assert list(_tasks([], Mock())) == []
    with sqlite3.connect(tmp_path / 'cognee_db') as db, sqlite3.connect(tmp_path / 'cache.db') as cache:
        db.execute('create table session_records(session_id, user_id, started_at, last_activity_at, status)')
        cache.execute('create table cache_trace_entries(seq integer primary key, user_id, session_id, payload, expires_at)')
        for i, (outcome, reason) in enumerate([
            ('completed', ''), ('blocked', 'publication_approval_required'),
            ('blocked', 'user_input_required'), ('failed', 'execution_error'),
            ('partial', 'child_pending'), ('partial', 'pr_assessment_unavailable'),
            ('blocked', 'agent_reported'), ('completed', ''), ('failed', 'expired'), ('running', ''),
        ]):
            sid = f'popot-{"a"*16}-{i:016x}'
            db.execute("insert into session_records values (?,?,datetime('now',?),datetime('now'),?)",
                       (sid, user.hex, f'-{i+1} minutes', outcome if outcome in ('completed', 'running') else 'failed'))
            trace = {'origin_function': 'popot.planner.' + (outcome if outcome in ('completed', 'running') else 'failed'),
                     'method_return_value': dict(outcome=outcome, reason=reason, errors=['private'])}
            cache.execute("insert into cache_trace_entries values (null,?,?,?,datetime('now',?))",
                          (str(user), sid, json.dumps(trace), '-1 day' if i == 8 else '+1 day'))
            cache.execute("insert into cache_trace_entries values (null,?,?,?,null)",
                          (str(uuid4()), sid, json.dumps({**trace, 'method_return_value': {'outcome': 'failed'}})))

    def workflow(request):
        assert request['worker'] == 'turns'
        return 200, [dict(scope='a' if i in (0, 4, 5) else str(i), task='running', confirmed=approval)
                     for i, (_, _, approval) in enumerate(request['at'])]

    report = summary(tmp_path, user, '24h', workflow)
    assert [row['status'] for row in report['turns'].values()] == [
        'completed', 'recovered', 'waiting user', 'failed', 'partial', 'recovered', 'blocked', 'completed', 'running']
    assert (report['completed'], report['failed']) == (2, 1)
    assert 'private' not in str(report)
    assert not summary(tmp_path, uuid4(), 'all', workflow)['turns']
    offline = summary(tmp_path, user, 'all', Mock(side_effect=TimeoutError))
    assert list(offline['turns'].values())[1] == {'status': 'waiting approval'}
    degraded = summary(tmp_path, user, 'all', Mock(return_value=(500, [])))
    assert [row['status'] for row in degraded['turns'].values()] == [
        'completed', 'waiting approval', 'waiting user', 'failed', 'partial', 'partial', 'blocked', 'completed']


@pytest.mark.parametrize('reason, status', [('publication_approval_required', 'OK'),
                                           ('user_input_required', 'OK'), ('workflow_no_progress', 'ERROR')])
def test_phoenix_keeps_wait_reason_without_failing_the_span(reason, status):
    from ax_local.api.phoenix import AgentSpan

    span = AgentSpan(Mock(), 'a' * 16, 'planner', {}, None)
    span.result({'outcome': {'status': 'blocked', 'reason': reason}})
    span.finish()
    assert span.data['status_code'] == status
    assert span.data['attributes']['popot.outcome_reason'] == reason


def test_wait_not_counted_as_success_or_failure_but_cost_preserved():
    from types import SimpleNamespace
    from memory.quality_metrics import MemoryMetrics

    metrics = MemoryMetrics()
    payload = SimpleNamespace(outcome='blocked', reason='user_input_required', resumed=True, reused_checks=1,
                              correction_attempts=1, corrections=1, cost_reported=True, cost_usd=0.1,
                              memories_saved=0, errors=[], tokens_in=1, tokens_out=2)
    metrics.agent(payload)
    metrics.turn(payload, {'read': 'retrieved', 'write': 'skipped', 'inspection': {
        'mode': 'HYBRID', 'results': [], 'with_memory': 1, 'context_chars': 100, 'attempts': 1}})
    assert metrics.counts['mode_turns_total{mode="HYBRID"}'] == 1
    assert metrics.counts['mode_eligible_total{mode="HYBRID"}'] == 0
    assert metrics.counts['resumes_total'] == metrics.counts['resumes_completed_total'] == 0
    assert metrics.counts['turns_total{status="other"}'] == metrics.counts['turns_total{status="completed"}'] == 0
    assert metrics.counts['cost_usd_total'] == 0.1
