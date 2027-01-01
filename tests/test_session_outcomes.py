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
        cache.execute('create table cache_kv(key text primary key, value text, expires_at)')
        db.execute("insert into session_records values ('non-ax',?,datetime('now'),datetime('now'),'completed')",
                   (user.hex,))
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
        assert len(request['at']) == 10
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


@pytest.mark.parametrize('reason, source', [('network_wait_expired', 'infrastructure'),
                                          ('non_retryable_tool_input', 'tools'), ('model_rate_limited', 'model')])
def test_issue_sources_use_recorded_codes_without_reading_error_text(reason, source):
    from memory.turn_status import _issues
    assert _issues({'reason': reason, 'errors': ['memory unavailable']}) == [source]


def test_tool_error_and_tool_failure_reason_count_as_one_issue():
    from memory.turn_status import _issues
    assert _issues({'tool_error': True, 'reason': 'non_retryable_tool_input'}) == ['tools']


def test_task_groups_survive_trace_expiry_without_inventing_turn_results(tmp_path):
    import json
    import sqlite3
    from uuid import uuid4

    from memory.turn_status import summary

    user = uuid4()
    ids = [f'popot-{worker*16}-{i:016x}' for i, worker in enumerate('abbca')]
    with sqlite3.connect(tmp_path / 'cognee_db') as db, sqlite3.connect(tmp_path / 'cache.db') as cache:
        db.execute('create table session_records(session_id, user_id, started_at, last_activity_at, status)')
        cache.execute('create table cache_trace_entries(seq integer primary key, user_id, session_id, payload, expires_at)')
        cache.execute('create table cache_kv(key text primary key, value text, expires_at)')
        for i, sid in enumerate(ids):
            db.execute("insert into session_records values (?,?,datetime('now',?),datetime('now',?),?)",
                       (sid, user.hex, f'-{8+i} days', f'-{8+i} days', 'completed' if i < 2 else 'failed'))
            record = {'outcome': 'completed' if i < 2 else 'failed', 'reason': 'model_http_error' if i == 2 else '',
                      'role': 'planner', 'memory_error': i == 1, 'tool_error': i == 2}
            cache.execute("insert into cache_kv values (?,?,datetime('now',?))",
                          (f'popot-result:{user}:{sid}', json.dumps(record), '-1 day' if i == 3 else '+1 day'))
        cache.execute("insert into cache_kv values (?,?,null)",
                      (f'popot-result:{uuid4()}:{ids[3]}', json.dumps(record)))

    def workflow(request):
        return 200, [dict(scope='first', task='completed') for _ in range(3)] + [
            dict(scope='second', task='blocked'), None]

    result = summary(tmp_path, user, '30d', workflow)
    assert [g['status'] for g in result['tasks']] == ['completed', 'blocked']
    assert [t['id'] for t in result['tasks'][0]['turns']] == ids[:3]
    assert result['tasks'][1]['turns'][0]['id'] == ids[3]
    assert ids[3] not in result['turns']
    assert result['turns'][ids[2]]['status'] == 'recovered'
    assert set(result['turns'][ids[2]]['issues']) == {'model', 'tools'}
    assert result['turns'][ids[1]]['issues'] == ['memory']
    assert result['turns'][ids[4]]['status'] == 'failed'
    assert result['unlinked'] == 1
    assert not summary(tmp_path, user, '7d', workflow)['tasks']
    assert not summary(tmp_path, uuid4(), 'all', workflow)['turns']
    assert not summary(tmp_path, user, 'all', Mock(side_effect=TimeoutError))['tasks']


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
