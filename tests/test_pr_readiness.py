"""Acceptance depends on fresh independent observations of the same PR head."""
import base64
import json
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from popot_agents import pr_readiness as pr
from popot_agents.work_evidence import evidence_event, observe_tool_result
from popot_agents.worker.task_contract import interpret
from popot_agents.worker.verification import readiness_observation


SHA = 'a' * 40
GG = {'name': 'GitGuardian Security Checks', 'app': {'slug': 'gitguardian'}, 'head_sha': SHA}


@pytest.fixture
def remote(monkeypatch):
    current = {'head': {'sha': SHA}, 'state': 'open', 'mergeable_state': 'clean', 'mergeable': True, 'draft': False}
    states = {'pr': current, 'next': current, 'combined': {'total_count': 0}, 'threads': 0, 'issues': 0,
              'runs': [dict(GG, conclusion='success'), {'name': 'CI', 'head_sha': SHA, 'conclusion': 'success'}]}
    states['measures'] = {'new_coverage': 100, 'new_lines_to_cover': 10, 'new_uncovered_lines': 0,
                          'new_conditions_to_cover': 2, 'new_uncovered_conditions': 0,
                          'new_vulnerabilities': 0}
    reads = []
    def github(endpoint, body=None):
        if endpoint.endswith('/pulls/74'):
            reads.append(endpoint)
            return states['pr'] if len(reads) % 2 else states['next']
        if '/rules/branches/' in endpoint:
            assert '/rules/branches/release%2Fstable?' in endpoint
            if states.get('rules_unavailable'):
                raise OSError('rules unavailable')
            return states.get('rules', [])
        if 'check-runs' in endpoint:
            if 'b' * 40 in endpoint and 'base_runs' in states:
                return {'check_runs': states['base_runs']}
            return {'check_runs': states['runs']}
        if 'status?' in endpoint:
            return states['combined']
        if 'code-scanning/analyses' in endpoint:
            if '%2Fhead' in endpoint:
                return states.get('head_analyses', [])
            return states.get('analyses', [{'commit_sha': SHA}])
        if 'code-scanning' in endpoint:
            return states.get('head_alerts' if '%2Fhead' in endpoint else 'merge_alerts', [])
        assert endpoint == 'graphql'
        return {'data': {'repository': {'pullRequest': {'reviewThreads': {'nodes': [{'isResolved': False}]
               * states['threads'], 'pageInfo': {'hasNextPage': False}}}}}}
    def api(host, path):
        if 'codecov' in host:
            return {'commitid': SHA, 'head_commit': SHA,
                    'totals': {'hits': 87, 'lines': 100, 'patch': {'hits': 10, 'lines': 10}}}
        if 'project_pull_requests/list' in path:
            return {'pullRequests': [{'key': '74', 'commit': {'sha': SHA}}]}
        assert 'pullRequest=74' in path
        if '/qualitygates/' in path:
            return {'projectStatus': {'status': states.get('gate', 'OK')}}
        if '/hotspots/' in path:
            return {'paging': {'total': states.get('hotspots', 0)}}
        if '/measures/' in path:
            return {'component': {'key': 'team_repo', 'pullRequest': '74',
                                  'measures': [{'metric': k, 'periods': [{'value': str(v)}]}
                                               for k, v in states['measures'].items()]}}
        return {'total': states['issues']}
    monkeypatch.setattr(pr, 'github', github)
    monkeypatch.setattr(pr, 'api', api)
    return states


def check(scope='patch'):
    return pr.readiness('team/repo', 74, 'team_repo', scope, 100)


@pytest.mark.parametrize('change', ['stable', 'rescan', 'stale_codecov', 'moved', 'unavailable', 'incomplete', 'invalid'])
def test_combined_patch_gaps_are_scoped_and_never_substitute_for_criteria(remote, monkeypatch, change):
    from urllib.parse import parse_qs, urlsplit
    remote['runs'].append({'app': {'slug': 'codecov'}, 'head_sha': SHA, 'name': 'patch', 'conclusion': 'success'})
    remote['measures'].update(new_uncovered_conditions=1, new_uncovered_lines=1, new_coverage=83.3)
    if change == 'moved':
        remote['next'] = {**remote['pr'], 'head': {'sha': 'b' * 40}}
    original = pr.api
    reads = []

    def api(host, path):
        if '/compare/' in path:
            reads.append(path)
            return {'head_commit': 'b' * 40 if change == 'stale_codecov' else SHA,
                    'totals': {'patch': {'hits': 1, 'lines': 3, 'misses': 1, 'partials': 1}},
                    'files': [{'name': {'head': 'app.py'}, 'lines': [
                        {'added': added, 'number': {'head': line}, 'value': 'private code',
                         'coverage': {'head': status}} for added, line, status in (
                            (False, 1, 1), (True, 0 if change == 'invalid' else 4, 1), (True, 5, 2), (True, 6, 0), (True, 7, None))]}]}
        if '/project_pull_requests/' in path and change == 'rescan' and 'lines' in reads:
            return {'pullRequests': [{'key': '74', 'commit': {'sha': SHA}, 'analysisDate': 'later'}]}
        if '/component_tree?' in path:
            if change == 'unavailable':
                raise RuntimeError('private error')
            if change == 'invalid':
                return {'baseComponent': {'key': 'other', 'pullRequest': '74'}}
            query = parse_qs(urlsplit(path).query)
            assert query['pullRequest'] == ['74']
            assert query['qualifiers'] == ['FIL']
            page = int(query['p'][0])
            return {'paging': {'total': 2, 'pageSize': 1, 'pageIndex': page},
                    'baseComponent': {'key': 'team_repo', 'pullRequest': '74'},
                    'components': [{'key': 'key:1', 'path': 'app.py', 'measures': [
                        {'metric': 'new_uncovered_lines', 'periods': [{'value': str(page - 1)}]}]}]}
        if '/sources/lines?' in path:
            assert 'pullRequest=74' in path
            assert 'key=key%3A1' in path
            reads.append('lines')
            return {'sources': [{'line': 1, 'lineHits': 0, 'isNew': False},
                                {'line': 4, 'lineHits': 0, 'isNew': True, 'code': 'private code'},
                                {'line': 5, 'conditions': 2, 'coveredConditions': 1,
                                 'isNew': change != 'incomplete'}]}
        return original(host, path)

    monkeypatch.setattr(pr, 'api', api)
    report = pr.readiness('team/repo', 74, 'team_repo', 'patch', 100, include_gaps=True)
    assert not report['ready']
    assert 'private' not in json.dumps(report)
    assert len([r for r in reads if '/compare/' in r]) == 1
    gaps = report['gaps']
    if change == 'moved':
        assert not gaps
        return
    if change in ('stale_codecov', 'invalid'):
        assert gaps['codecov_patch'] == {'state': 'unknown'}
        assert report['criteria']['coverage_patch']['state'] == ('unknown' if change == 'stale_codecov' else 'failed')
    else:
        assert gaps['codecov_patch'] == {'state': 'complete', 'files': [
            {'path': 'app.py', 'missing_lines': [4], 'partial_lines': [5]}]}
    if change in ('rescan', 'unavailable', 'invalid'):
        assert gaps['sonar_new_code'] == {'state': 'unknown'}
    else:
        sonar = gaps['sonar_new_code']
        assert sonar['state'] == ('partial' if change == 'incomplete' else 'complete')
        assert sonar['files'] == [{'path': 'app.py', 'missing_lines': [4],
                                  'uncovered_conditions': {} if change == 'incomplete' else {'5': 1}}]
    if change == 'unavailable':
        assert report['criteria']['sonar_new_coverage']['state'] == 'failed'


def test_sonar_and_codecov_fetch_gaps_concurrently_and_cap_large_reports(remote, monkeypatch):
    from popot_agents import coverage_gaps
    remote['runs'].append({'app': {'slug': 'codecov'}, 'head_sha': SHA, 'name': 'patch', 'conclusion': 'success'})
    remote['measures'].update(new_uncovered_conditions=1, new_uncovered_lines=2, new_coverage=75)
    original = pr.api
    barrier = threading.Barrier(2, timeout=1)
    monkeypatch.setattr(coverage_gaps, 'MAX_FILES', 2)
    monkeypatch.setattr(coverage_gaps, 'MAX_LOCATIONS', 2)

    def api(host, path):
        if '/compare/' in path:
            barrier.wait()
            return {'head_commit': SHA, 'totals': {'patch': {'hits': 0, 'lines': 3, 'misses': 3, 'partials': 0}},
                    'files': [{'name': {'head': 'app.py'}, 'lines': [
                        {'added': True, 'number': {'head': n}, 'coverage': {'head': 1}} for n in range(1, 4)]}]}
        if 'component_tree?' in path:
            barrier.wait()
            return {'baseComponent': {'key': 'team_repo', 'pullRequest': '74'},
                    'components': [{'key': name, 'path': name, 'measures': [{'periods': [{'value': '1'}]}]}
                                   for name in ('app.py', 'lib.py', 'more.py')]}
        if 'sources/lines?' in path:
            assert 'more.py' not in path
            return {'sources': [{'line': n, 'lineHits': 0, 'isNew': True} for n in range(1, 4)]}
        return original(host, path)

    monkeypatch.setattr(pr, 'api', api)
    report = pr.readiness('team/repo', 74, 'team_repo', 'patch', 100, include_gaps=True)
    for name in ('sonar_new_code', 'codecov_patch'):
        gaps = report['gaps'][name]
        assert gaps['state'] == 'partial'
        assert len(gaps['files']) == 1
        assert gaps['files'][0]['missing_lines'] == [1, 2]


def test_clean_patch_and_truncated_sonar_tree_are_distinguishable(remote, monkeypatch):
    original = pr.api
    pages = []

    def api(host, path):
        if '/compare/' in path:
            return {'head_commit': SHA, 'totals': {'patch': {'hits': 1, 'lines': 1, 'misses': 0, 'partials': 0}},
                    'files': [{'name': {'head': 'app.py'}, 'lines': [
                        {'added': True, 'number': {'head': 4}, 'coverage': {'head': 0}}]}]}
        if '/component_tree?' in path:
            pages.append(path)
            return {'baseComponent': {'key': 'team_repo', 'pullRequest': '74'}, 'components': [],
                    'paging': {'total': 5001, 'pageSize': 500}}
        return original(host, path)

    monkeypatch.setattr(pr, 'api', api)
    report = pr.readiness('team/repo', 74, 'team_repo', 'patch', 100, include_gaps=True)
    assert report['ready']
    assert not pages
    assert report['gaps']['sonar_new_code'] == report['gaps']['codecov_patch'] == {'state': 'complete', 'files': []}
    remote['measures'].update(new_uncovered_lines=1, new_coverage=91.7)
    report = pr.readiness('team/repo', 74, 'team_repo', 'patch', 100, include_gaps=True)
    assert len(pages) == 10
    assert not report['ready']
    assert report['gaps']['sonar_new_code'] == {'state': 'partial', 'files': []}


def test_sonar_project_key_discovery_requires_one_base64_file(monkeypatch):
    monkeypatch.setattr(pr, 'github', lambda url: {'encoding': 'none', 'type': 'file', 'content': 'x'})
    assert pr.sonar_project_at('repos/team/repo', SHA) is None

    payload = base64.b64encode(b'sonar.projectKey=team_repo\n').decode()
    monkeypatch.setattr(pr, 'github',
                        lambda url: {'encoding': 'base64', 'type': 'file', 'content': payload})
    assert pr.sonar_project_at('repos/team/repo', SHA) == 'team_repo'

    duplicate = base64.b64encode(b'sonar.projectKey=one\nsonar.projectKey=two\n').decode()
    monkeypatch.setattr(pr, 'github',
                        lambda url: {'encoding': 'base64', 'type': 'file', 'content': duplicate})
    assert pr.sonar_project_at('repos/team/repo', SHA) is None


def test_independent_checks_overlap_and_both_affect_readiness(remote, monkeypatch):
    rendezvous = threading.Barrier(2, timeout=3)

    def observe(*args):
        rendezvous.wait()
        return 1

    monkeypatch.setattr(pr, 'remaining_threads', observe)
    monkeypatch.setattr(pr, 'scan_alerts', observe)
    report = check()
    assert not report['ready']
    for name in ('open_review_threads', 'code_scanning_alerts'):
        assert report['criteria'][name]['value'] == 1


def test_scope_state_and_head_are_independent(remote):
    report = check()
    assert report['ready']
    assert report['criteria']['coverage_patch']['value']['lines'] == 10
    assert check('project')['criteria']['coverage_project']['state'] == 'failed'
    remote['threads'] = remote['issues'] = 1
    remote['combined'] = {'total_count': 1, 'state': 'failure'}
    report = check()
    assert {k for k, v in report['criteria'].items() if v['state'] == 'failed'} == {
        'open_review_threads', 'sonar_open_issues', 'ci'}
    remote['next'] = {**remote['pr'], 'head': {'sha': 'b' * 40}}
    assert not check()['current']


@pytest.mark.parametrize('fields', [{'state': 'closed'}, {'draft': True}, {'mergeable_state': 'blocked'},
                                     {'mergeable': False}, {'mergeable_state': 'unknown'}])
def test_cannot_merge_closed_draft_blocked_or_unconfirmed(remote, fields):
    remote['pr'].update(fields)
    assert not check()['ready']


def test_incident_requires_exact_provider_disposition(monkeypatch):
    run = dict(GG, conclusion='neutral', output={'title': '1 secret uncovered!',
               'text': 'https://dashboard.gitguardian.com/workspace/10/incidents/42?occurrence=9'})
    monkeypatch.delenv('GITGUARDIAN_API_KEY', raising=False)
    assert pr.security_result([run]) is False
    monkeypatch.setenv('GITGUARDIAN_API_KEY', 'test')
    with patch.object(pr, 'api', return_value={'id': 42, 'status': 'IGNORED', 'ignore_reason': 'false_positive'}):
        assert pr.security_result([run]) is True
    with patch.object(pr, 'api', return_value={'id': 42, 'status': 'TRIGGERED'}):
        assert pr.security_result([run]) is False
    assert pr.security_result([]) is None


def test_coordinator_receipt_survives_worker_boundary(remote):
    scope = ('patch', 100)
    result = check()
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch'}
    receipt = observe_tool_result('pr_readiness', args, json.dumps(result), 'call')
    saved = evidence_event(json.dumps({'event': 'work_evidence', 'receipt': receipt}))
    target = {'repository': 'team/repo', 'pullRequest': 74}
    assert readiness_observation([saved], target, SHA, scope)['status'] == 'passed'
    assert readiness_observation([saved], target, 'b' * 40, scope) is None
    assert readiness_observation([saved], target, SHA, ('project', 100)) is None


def test_latest_push_invalidates_unscoped_readiness_and_child_result(remote):
    from ax_local.api.delegation import _revision_observations
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch'}
    receipt = observe_tool_result('pr_readiness', args, json.dumps(check()), 'read')
    push = observe_tool_result('bash', {'command': 'git push origin HEAD:topic'},
                               'exit_code=0\n   aaaaaa..bbbbbb  HEAD -> topic', 'push')
    record = {'sessionId': 'child', 'roleConfig': {'_ax_delegation': {'run_id': 'run'},
              '_work_evidence': [{**r, 'runId': 'run'} for r in (receipt, push)]}}
    observations = _revision_observations(record)
    assert [r['kind'] for r in observations] == ['pr_readiness', 'publication']
    assert readiness_observation(observations, {'repository': 'team/repo', 'pullRequest': 74}, None, None) is None


@pytest.mark.parametrize('question', ['Can I merge this PR?', 'Is it safe to merge this?', 'Можно нажимать merge?',
                                      'Подготовь PR к ревью и к merge'])
def test_merge_assessment_language(question):
    assert criteria(['https://github.com/team/repo/pull/74 ' + question])['pr_requirements']['repair'] is False


def test_unverified_positive_merge_claim_is_rejected_by_real_harness():
    from tests.test_agent_reliability import AgentReliabilityTests
    helper = AgentReliabilityTests()
    _, state, _ = helper.run_sequence([helper.result()], run_context={**criteria([INCIDENT]), 'authorization': [
        'Can I merge https://github.com/team/repo/pull/74? Coverage must be 100%.']})
    assert state['outcome']['status'] == 'partial'
    assert state['outcome']['reason'] == 'publication_checks_unverified'


def test_basic_assessment_uses_only_available_github_checks(remote):
    remote['runs'] = [remote['runs'][1]]
    result = pr.readiness('team/repo', 74, '', 'none', 0)
    assert result['ready']
    assert set(result['criteria']) == {'ci', 'mergeable', 'open_review_threads'}


def test_stale_provider_or_unavailable_coverage_cannot_pass(remote, monkeypatch):
    monkeypatch.setattr(pr, 'api', lambda *args: {'commitid': 'old', 'pullRequests': [], 'head_commit': 'old'})
    result = check('project')
    assert result['criteria']['coverage_project']['state'] == 'unknown'
    assert result['criteria']['sonar_open_issues']['state'] == 'unknown'
    assert pr.coverage('team/repo', 74, SHA, 'patch') is None
    remote['runs'][0]['head_sha'] = 'old'
    with pytest.raises(RuntimeError, match='revision'):
        check()


def test_sonar_fallback_has_own_denominator(monkeypatch):
    def unavailable(*args):
        raise RuntimeError('rate limit')
    monkeypatch.setattr(pr, 'api', unavailable)
    def measures(lines, missing):
        return pr.sonar_coverage({'new_lines_to_cover': lines, 'new_uncovered_lines': missing,
                                  'new_conditions_to_cover': 2, 'new_uncovered_conditions': 1,
                                  'new_coverage': '75'})
    for metrics, expected in [(None, None), (measures(2, 6), None), (measures(2, 0), 75)]:
        data = pr.coverage('team/repo', 74, SHA, 'patch', metrics)
        assert (data and data['percent']) == expected


def test_github_pagination_and_review_cursor(monkeypatch):
    monkeypatch.setattr(pr, 'github', lambda url: list(range(100)) if url.endswith('page=1') else ['last'])
    assert len(pr.pages('repos/a/b/pulls?per_page=100')) == 101
    with patch.object(pr, 'github', return_value={}):
        with pytest.raises(ValueError):
            pr.pages('x?y')
    with patch.object(pr, 'github', return_value=[0] * 100):
        with pytest.raises(RuntimeError):
            pr.pages('x?y')
    def result(again):
        return {'data': {'repository': {'pullRequest': {'reviewThreads': {'nodes': [{'isResolved': False}],
                'pageInfo': {'hasNextPage': again, 'endCursor': 'p'}}}}}}
    with patch.object(pr, 'github', side_effect=[result(True), result(False)]):
        assert pr.remaining_threads('team/repo', 74) == 2
    with patch.object(pr, 'github', return_value=result(True)):
        with pytest.raises(ValueError):
            pr.remaining_threads('team/repo', 74)


def test_live_connection_closes_after_success_or_error(monkeypatch):
    from unittest.mock import Mock
    conn = Mock()
    monkeypatch.setattr(pr, 'HTTPSConnection', lambda host, timeout: conn)
    monkeypatch.setenv('GH_TOKEN', 'testing')
    response = conn.getresponse.return_value
    response.status = 200
    response.read.return_value = b'{"ok":true}'
    assert pr.github('graphql', {'query': 'query{}'}) == {'ok': True}
    assert conn.request.call_args.args[:2] == ('POST', '/graphql')
    response.status = 403
    with pytest.raises(RuntimeError, match='403'):
        pr.github('repos/team/repo')
    assert conn.close.call_count == 2


@pytest.mark.parametrize('arguments', [
    ['../a', '3', '--coverage-scope', 'none'], ['a/b', '0', '--coverage-scope', 'none'],
    ['a/b', '3', '--coverage-scope', 'invalid'], ['a/b', '3', '--coverage-scope', 'none', '--minimum-coverage', '101']])
def test_cli_rejects_invalid_targets_before_network(monkeypatch, arguments):
    monkeypatch.setattr('sys.argv', ['check', *arguments])
    with pytest.raises(SystemExit):
        pr.main()


def test_cli_returns_negative_assessment_as_json(remote, monkeypatch, capsys):
    from types import SimpleNamespace
    monkeypatch.delenv('GH_TOKEN', raising=False)
    monkeypatch.setattr(pr.subprocess, 'run', lambda *args, **kw: SimpleNamespace(stdout='test'))
    monkeypatch.setattr('sys.argv', ['pr_readiness', 'team/repo', '74', '--coverage-scope', 'project',
                                     '--sonar-project', 'team_repo'])
    assert pr.main() == 1
    assert json.loads(capsys.readouterr().out)['criteria']['coverage_project']['value']['percent'] == 87


@pytest.mark.parametrize('number,response', [(1, {'id': 812}), (2, {'id':42,'status':'RESOLVED'})])
def test_security_requires_all_linked_incidents(monkeypatch, number, response):
    monkeypatch.setenv('GITGUARDIAN_API_KEY','testing')
    run = dict(GG, conclusion='neutral', output={'title': f'{number} secrets uncovered',
               'text':'https://dashboard.gitguardian.com/workspace/12/incidents/42'})
    with patch.object(pr, 'api', return_value=response):
        assert pr.security_result([run]) is not True


def test_ci_watch_enforces_permissions_arguments_and_deadline(monkeypatch):
    from popot_agents import tools

    args = {'repository': 'team/repo', 'number': 74, 'sonar_project': 'team_repo',
            'coverage_scope': 'patch', 'minimum_coverage': 100, 'background': True}
    allowed = ['pr_readiness']
    monkeypatch.setattr(tools, 'safe_tool_env', lambda: {'GITHUB_PERSONAL_ACCESS_TOKEN': 'test'})
    with pytest.raises(tools.ToolInputError, match='not allowed'):
        tools.ReadinessWatch('watch', args, [], 90, False)
    for invalid in ({'background': True}, dict(args, background=1), dict(args, include_gaps='yes')):
        with pytest.raises(tools.ToolInputError):
            tools.ReadinessWatch('watch', invalid, allowed, 90, False)
    with patch.object(tools.subprocess, 'run', side_effect=OSError('private')):
        with pytest.raises(tools.ToolExecutionError, match='unavailable: OSError'):
            tools.execute_tool('pr_readiness', dict(args, background=False), allowed, timeout_seconds=90)
    with patch.object(tools.subprocess, 'Popen', side_effect=OSError('private')):
        with pytest.raises(tools.ToolExecutionError, match='cannot start|Cannot start') as error:
            tools.ReadinessWatch('watch', args, allowed, 90, False)
        assert 'private' not in str(error.value)
    with patch.object(tools.subprocess, 'Popen') as launch:
        process = launch.return_value
        process.poll.return_value = None
        process.wait.side_effect = [tools.subprocess.TimeoutExpired('watch', 2), 1]
        watch = tools.ReadinessWatch('watch', args, allowed, 90, True)
        with pytest.raises(tools.ToolExecutionError, match='timed out'):
            watch.collect(2)
        watch.close()
        process.kill.assert_called_once()
        assert process.wait.call_count == 2
        assert watch.output.closed


def test_native_tool_uses_role_context_and_bounded_timeout(monkeypatch):
    from types import SimpleNamespace
    from popot_agents import tools
    args = {'repository': 'team/repo', 'number': 74, 'sonar_project': 'team_repo', 'coverage_scope': 'patch',
            'minimum_coverage': 100}
    monkeypatch.setattr(tools, 'safe_tool_env', lambda: {})
    with pytest.raises(tools.ToolInputError):
        tools.execute_tool('pr_readiness', args, ['pr_readiness'], timeout_seconds=5)
    monkeypatch.setattr(tools, 'safe_tool_env', lambda: {'GITHUB_PERSONAL_ACCESS_TOKEN': 'test', 'UNRELATED': 'x'})
    def execute(command, **options):
        assert 'UNRELATED' not in options['env']
        assert options['timeout'] == 5
        assert command[1:3] == ['-m','popot_agents.pr_readiness']
        return SimpleNamespace(returncode=0, stdout='{"ready":true}')
    monkeypatch.setattr(tools.subprocess, 'run', execute)
    assert json.loads(tools.execute_tool('pr_readiness', args, ['pr_readiness'], timeout_seconds=5))['ready']
    for body in ['not json', '{}']:
        monkeypatch.setattr(tools.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=2, stdout=body))
        with pytest.raises(tools.ToolExecutionError):
            tools.execute_tool('pr_readiness', args, ['pr_readiness'])


@pytest.mark.parametrize('scan,expected', [
    ({'commit_sha': SHA}, 'passed'),
    ({'commit_sha': SHA, 'error': 'analysis failed'}, 'unknown'),
    ({'commit_sha': 'b' * 40}, 'unknown'),
])
def test_missing_merge_ref_requires_successful_scan_of_exact_head(remote, scan, expected):
    remote['pr'].update(state='closed', merged=True, merge_commit_sha='b' * 40)
    remote.update(analyses=[], head_analyses=[scan])
    assert check()['criteria']['code_scanning_alerts']['state'] == expected


def test_only_confirmed_scans_can_establish_zero_alerts(remote, monkeypatch):
    remote['analyses'] = [{'commit_sha':'old'}]
    assert check()['criteria']['code_scanning_alerts']['state'] == 'unknown'
    remote['combined'] = {'total_count': 1, 'state': 'pending'}
    assert check()['criteria']['ci']['state'] == 'unknown'
    remote['runs'] = []
    remote['combined'] = {'total_count': 1, 'state': 'success'}
    assert check()['criteria']['ci']['state'] == 'passed'
    monkeypatch.setattr(pr, 'remaining_threads', lambda *args: (_ for _ in ()).throw(RuntimeError('unavailable')))
    assert check()['criteria']['open_review_threads']['state'] == 'unknown'


@pytest.mark.parametrize('content', ['покрыти' * 20000, 'coverage ' + '9' * 20000, 'prepare' + ' ' * 40000 + 'x'],
                         ids=['repeated', 'digits', 'whitespace'])
def test_long_input_is_passed_without_intent_regex(content):
    started = time.monotonic()
    assert criteria([content])['pr_requirements'] is None
    assert time.monotonic() - started < 5


def test_assessment_only_accepts_valid_scoped_receipts(remote):
    assert readiness_observation([], None, None, None) is None
    report = pr.readiness('team/repo', 74, '', 'none', 0)
    args = {'repository':'team/repo', 'number':74, 'coverage_scope':'none'}
    receipt = observe_tool_result('pr_readiness', args, json.dumps(report), 'call')
    target = {'repository':'team/repo', 'pullRequest':74}
    assert readiness_observation([receipt], target, SHA, None, issues=True) is None
    assert observe_tool_result('pr_readiness', {**args, 'repository':'other/repo'}, json.dumps(report), 'call') is None
    bad = {**receipt, 'coverageScope': 'invalid'}
    restored = evidence_event(json.dumps({'event':'work_evidence','receipt':bad}))
    assert 'coverageScope' not in restored


def test_current_passed_readiness_can_finish_in_harness_without_push(remote):
    from tests.test_agent_reliability import AgentReliabilityTests
    helper = AgentReliabilityTests()
    args = {'repository':'team/repo', 'number':74, 'coverage_scope':'patch'}
    call = {'tool_calls': [{'id':'assessment', 'function': {'name':'pr_readiness', 'arguments':json.dumps(args)}}]}
    with patch('popot_agents.tools.execute_tool', return_value=json.dumps(check())):
        _, state, _ = helper.run_sequence([call, helper.result()], role={'tools':['pr_readiness']}, run_context={
            'pr_requirements': dict(INCIDENT_CONTEXT['pr_requirements'], repair=False, issues=False, coverage_scope='patch'),
            'authorization':['Can I merge https://github.com/team/repo/pull/74 with 100% coverage on changed lines?']})
    assert state['outcome']['status'] == 'completed'


@pytest.mark.parametrize('publication,repair,expected', [
    (None, False, 'completed'),
    (None, True, 'partial'),
    ('receipt', False, 'partial'),
    (74, False, 'partial'),
    (75, False, 'completed'),
])
def test_failed_readiness_only_completes_a_read_only_assessment(remote, publication, repair, expected):
    from tests.test_agent_reliability import AgentReliabilityTests

    remote['issues'] = 1
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch'}
    assessment = observe_tool_result('pr_readiness', args, json.dumps(check()), 'read')
    assert assessment['status'] == 'failed'
    checks = {**assessment, 'callId': 'ci', 'revisionSource': 'pr_checks', 'kind': 'ci',
              'tool': 'mcp__github__pull_request_read', 'status': 'passed',
              'observedAt': '2099-01-01T00:00:00Z', 'summary': 'CI passed'}
    evidence = [assessment, checks]
    if publication == 'receipt':
        push = observe_tool_result('bash', {'command': 'git push origin HEAD:topic'},
                                   'exit_code=0\n   aaaaaa..bbbbbb  HEAD -> topic', 'push')
        evidence.insert(0, {**push, 'observedAt': '2020-01-01T00:00:00Z'})
    state = {'messages': [{'role': 'user', 'content': INCIDENT}], 'tool_evidence': evidence,
             'outcome': {'status': 'partial'}}
    if isinstance(publication, int):
        state['published_pr'] = {'repository': 'team/repo', 'pullRequest': publication}
    context = {'authorization': [INCIDENT], **criteria([INCIDENT], 'repair' if repair else 'assess', 'patch')}
    helper = AgentReliabilityTests()
    report = dict(json.loads(helper.result()['content']), verification_status='failed', revision=SHA)
    _, saved, _ = helper.run_sequence([{'content': json.dumps(report)}], state=state, run_context=context)
    assert saved['outcome']['status'] == expected
    if expected == 'partial':
        assert saved['outcome']['reason'] == 'publication_checks_unverified'


def test_cli_entry_point_with_existing_credentials(remote, monkeypatch, capsys):
    import runpy
    monkeypatch.setenv('GH_TOKEN', 'test')
    monkeypatch.setattr('sys.argv', ['pr_readiness', 'team/repo','74','--coverage-scope','none'])
    with patch('http.client.HTTPSConnection') as https:
        def request(method, path, **kwargs):
            if path == '/graphql':
                data = {'data': {'repository': {'pullRequest': {'reviewThreads': {'nodes': [], 'pageInfo': {'hasNextPage':False}}}}}}
            elif '/check-runs' in path:
                data = {'check_runs':remote['runs']}
            elif '/status?' in path:
                data = remote['combined']
            else:
                data = remote['pr']
            https.return_value.getresponse.return_value.read.return_value = json.dumps(data).encode()
        https.return_value.getresponse.return_value.status = 200
        https.return_value.request.side_effect = request
        with pytest.warns(RuntimeWarning, match='found in sys.modules'), pytest.raises(SystemExit) as exit_code:
            runpy.run_module('popot_agents.pr_readiness', run_name='__main__')
        assert exit_code.value.code == 0
    assert json.loads(capsys.readouterr().out)['ready']


def test_failed_and_partial_check_pages_do_not_prove_readiness():
    from popot_agents.pr_checks import ci_result
    assert ci_result([])[0] == 'observed'
    report = {'check_runs': [{'conclusion':'success'}], 'total_count': 2}
    receipt = observe_tool_result('bash', {'command':'gh pr checks 74'}, 'exit_code=0\n' + json.dumps(report), 'ci')
    assert receipt['status'] == 'observed'


def test_local_cli_authentication_does_not_export_secrets_to_other_tasks(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.delenv('GH_TOKEN', raising=False)
    monkeypatch.setattr(pr.subprocess, 'run', lambda *a, **kw: SimpleNamespace(stdout='local-session'))
    with patch.object(pr,'api',return_value={}) as http:
        pr.github('repos/team/repo')
        assert http.call_args.args[2] == {'Authorization':'Bearer local-session'}
    assert 'GH_TOKEN' not in pr.os.environ


def test_github_only_repository_can_merge_without_configured_ci(remote):
    remote['runs'] = []
    report = pr.readiness('team/repo', 74, '', 'none', 0)
    assert report['ready']
    assert report['criteria']['ci']['state'] == 'not_configured'
    assert not check()['ready']


def test_explicit_coverage_only_works_with_codecov(remote):
    remote['runs'] = [remote['runs'][1]]
    result = pr.readiness('team/repo', 74, '', 'patch', 100)
    assert result['ready']
    assert set(result['criteria']) == {'ci', 'mergeable', 'open_review_threads', 'coverage_patch'}
    with patch.object(pr, 'api', side_effect=RuntimeError('rate limit')):
        assert pr.coverage('team/repo', 74, SHA, 'patch') is None


def test_old_or_malformed_observations_cannot_unlock_readiness():
    from ax_local.api.delegation import _revision_observations
    event = {'event': 'work_evidence', 'receipt': {'kind':'pr_readiness','status':'passed','source':'tool_result',
        'callId':'c','tool':'pr_readiness','observedAt':'now','summary':'criteria','coverageScope':'none',
        'minimumCoverage':0, 'repository':'bad scope','pullRequest':0}}
    assert 'repository' not in evidence_event(json.dumps(event))
    event['receipt'].update(kind='ci', tool='bash')
    assert 'revisionSource' not in evidence_event(json.dumps(event))
    event['receipt']['kind'] = 'invalid'
    assert evidence_event(json.dumps(event)) is None
    event['receipt'].update(kind='pr_readiness', runId='run', observedAt=None)
    assert _revision_observations({'sessionId':'child','roleConfig':{
        '_ax_delegation':{'run_id':'run'}, '_work_evidence':[event['receipt']]}}) == []


@pytest.mark.parametrize('case', ['unconfigured', 'required', 'unknown', 'incomplete', 'base', 'legacy', 'untrusted', 'requested'])
def test_sonar_does_not_determine_secret_scan_applicability(remote, case):
    remote['pr']['base'] = {'ref': 'release/stable', 'sha': 'b' * 40}
    remote['runs'] = [remote['runs'][1]]
    remote['base_runs'] = []
    if case == 'unconfigured':
        remote['rules'] = [{'type': 'required_status_checks', 'parameters': {'required_status_checks': [
            {'context': 'Run unit tests'}]}}]
    if case == 'required':
        remote['rules'] = [{'type': 'required_status_checks', 'parameters': {'required_status_checks': [
            {'context': 'GitGuardian Security Checks'}]}}]
    if case == 'unknown':
        remote['rules_unavailable'] = True
    if case == 'incomplete':
        remote['rules'] = [{'type': 'required_status_checks'}]
    if case == 'base':
        remote['base_runs'] = [dict(GG, head_sha='b' * 40, conclusion='success')]
    if case == 'legacy':
        remote['combined'] = {'total_count': 1, 'state': 'success', 'statuses': [{'context': 'GitGuardian'}]}
    if case == 'untrusted':
        remote['runs'].append(dict(GG, app={'slug': 'other'}, conclusion='success'))
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch', 'sonar_project': 'team_repo'}
    if case == 'requested':
        args['require_gitguardian'] = True
    result = pr.readiness('team/repo', 74, 'team_repo', 'patch', 100,
                          **({'require_gitguardian': True} if case == 'requested' else {}))
    optional = case == 'unconfigured'
    assert result['criteria']['gitguardian']['state'] == ('not_configured' if optional else 'unknown')
    assert result['ready'] is optional
    receipt = observe_tool_result('pr_readiness', args, json.dumps(result), 'read')
    saved = evidence_event(json.dumps({'event': 'work_evidence', 'receipt': receipt}))
    assert saved['status'] == ('passed' if optional else 'failed')
    target = {'repository': 'team/repo', 'pullRequest': 74, 'require_gitguardian': True}
    if optional:
        assert 'gitguardian=not_configured' in saved['summary']
        assert readiness_observation([saved], target, SHA, ('patch', 100), issues=True) is None
        assert observe_tool_result('pr_readiness', {**args, 'require_gitguardian': True},
                                   json.dumps(result), 'required')['status'] == 'failed'


def test_disappearing_secret_scan_does_not_count_as_unconfigured(remote):
    remote['pr']['base'] = {'ref': 'release/stable', 'sha': 'b' * 40}
    remote['base_runs'] = []
    remote['runs'][0]['conclusion'] = None
    with patch.object(pr.time, 'sleep', side_effect=lambda _: remote.update(runs=remote['runs'][1:])):
        report = pr.readiness('team/repo', 74, 'team_repo', 'patch', 100, wait_ci_seconds=60)
    assert report['criteria']['gitguardian']['state'] == 'unknown'
    assert not report['ready']


def test_required_scanner_is_enforced_for_a_local_tool_call(remote, monkeypatch):
    from popot_agents import tools
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_async_delegation import call

    helper = AgentReliabilityTests()
    remote['runs'] = [remote['runs'][1]]
    ctx = {'run_id': 'example', 'pr_requirements': {'repository': 'team/repo', 'pullRequest': 74,
           'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': False, 'repair': True, 'require_gitguardian': True}}
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'none', 'minimum_coverage': 0,
            'sonar_project': '', 'require_gitguardian': False}
    monkeypatch.setattr(tools, 'safe_tool_env', lambda: {'GITHUB_PERSONAL_ACCESS_TOKEN': 'test'})
    original = tools.subprocess.run

    def execute(command, **options):
        if 'popot_agents.pr_readiness' not in command:
            return original(command, **options)
        assert '--require-gitguardian' in command
        report = pr.readiness('team/repo', 74, '', 'none', 0, require_gitguardian=True)
        return SimpleNamespace(returncode=1, stdout=json.dumps(report))

    with patch.object(tools.subprocess, 'run', side_effect=execute):
        _, state, _ = helper.run_sequence([call('pr_readiness', args), helper.result('partial', remaining=['Inspect scan'])],
                                          role={'tools': ['pr_readiness']}, run_context=ctx)
    assert state['tool_evidence'][-1]['status'] == 'failed'
    assert state['tool_evidence'][-1]['gitGuardianState'] == 'unknown'


def test_explicit_secret_scan_requirement_survives_the_contract_and_delegation(remote):
    from ax_local.api.delegation import _revision_observations
    from popot_agents.worker.task_contract import ContractError
    criteria = {'mode': 'repair', 'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': False,
                'require_gitguardian': True}
    def contract():
        return interpret(['https://github.com/team/repo/pull/74 Check the requested scanner'],
                         lambda _: json.dumps({'pr': criteria, 'artifacts': []}))['pr_requirements']
    target = contract()
    assert target['require_gitguardian'] is True
    criteria['require_gitguardian'] = 'true'
    with pytest.raises(ContractError):
        contract()
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'none', 'require_gitguardian': True}
    result = pr.readiness('team/repo', 74, '', 'none', 0, require_gitguardian=True)
    receipt = observe_tool_result('pr_readiness', args, json.dumps(result), 'read')
    saved = evidence_event(json.dumps({'event': 'work_evidence', 'receipt': receipt}))
    observations = _revision_observations({'sessionId': 'child', 'roleConfig': {
        '_ax_delegation': {'run_id': 'example'}, '_work_evidence': [{**saved, 'runId': 'example'}]}})
    assert readiness_observation(observations, target, SHA, None)['status'] == 'passed'
    remote['runs'] = [remote['runs'][1]]
    assert not pr.readiness('team/repo', 74, '', 'none', 0, require_gitguardian=True)['ready']


def test_receipt_requires_all_requested_security_criteria(remote):
    result = check()
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch', 'sonar_project': 'project'}
    receipt = observe_tool_result('pr_readiness', args, json.dumps(result), 'read')
    assert receipt['status'] == 'passed'
    del result['criteria']['gitguardian']
    receipt = observe_tool_result('pr_readiness', args, json.dumps(result), 'read')
    assert receipt['status'] == 'failed'


def test_current_assessment_satisfies_branch_post_push_readback(remote):
    from popot_agents.worker.verification import acceptance_revision, published_pr_state
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch'}
    target = {'repository': 'team/repo', 'pullRequest': 74}
    push = observe_tool_result('bash', {'command': 'git push origin HEAD:topic'},
                               'exit_code=0\n   aaaaaa..bbbbbb  HEAD -> topic', 'push')
    assessed = observe_tool_result('pr_readiness', args, json.dumps(check()), 'read')
    assert acceptance_revision([], [assessed], target) == SHA
    assert published_pr_state([push, assessed], target) == (push, assessed, assessed)
    failed = {**assessed, 'status': 'failed', 'revision': 'b' * 40, 'observedAt': '2099-01-01T00:00:00Z'}
    assert acceptance_revision([], [assessed, failed], target) == failed['revision']
    assert published_pr_state([push, assessed, failed], target) == (push, failed, None)


INCIDENT = ('https://github.com/team/repo/pull/74 подготовь в merge чтобы не было никаких '
            'паденияй и issues и covarage 100%')


def criteria(texts, mode='assess', scope='project'):
    result = {'mode': mode, 'coverage_scope': scope, 'minimum_coverage': 100, 'issues': True}
    return interpret(texts, lambda _: json.dumps({'pr': result, 'artifacts': []}))


INCIDENT_CONTEXT = {'authorization': [INCIDENT], **criteria([INCIDENT], 'repair')}


def test_readiness_only_planner_selects_assessment_and_interprets_verified_results(remote):
    from unittest.mock import Mock
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_async_delegation import pending
    helper = AgentReliabilityTests()
    remote['pr']['base'] = {'sha': 'b' * 40}
    requirements = {'mode':'repair', 'coverage_scope':'patch', 'minimum_coverage':100,
                    'issues':True, 'readiness_only':True}
    context = {'authorization':[INCIDENT], 'run_id':'run', 'root_session_id':'root', 'session_id':'root',
               'can_delegate':True, **interpret([INCIDENT], lambda _:json.dumps({'pr':requirements,'artifacts':[]}))}
    role = {'_ax_role':'planner', 'tools':['calculate']}
    delegate = Mock(return_value=pending())
    from tests.test_async_delegation import call
    request = call('delegate_task', {'role': 'qa_engineer', 'stage': 'pr_readiness',
                                     'task': 'Check current readiness'}, 'delegate')
    join = call('await_tasks', {'session_ids': ['a' * 16]}, 'join')
    _, checkpoint, bodies = helper.run_sequence([request, join], role=role, run_context=context, delegate=delegate,
        delegation_roles=('code_reviewer', 'qa_engineer'))
    assert bodies
    assert checkpoint['outcome']['reason'] == 'child_pending'
    assert delegate.call_count == 1
    assert delegate.call_args.args[0]['_pr_assessment']
    assert delegate.call_args.args[0]['role'] == 'qa_engineer'
    receipt = observe_tool_result('pr_readiness', {'repository':'team/repo','number':74,'coverage_scope':'patch','minimum_coverage':100},
                                  json.dumps(check()), 'original')
    sid = 'a' * 16
    receipt.update(sourceSessionId=sid, runId='run')
    checkpoint['failed_delegations'] = []
    checkpoint['completed_delegations'] = {sid: {'sessionId':sid, 'role':'qa_engineer', 'stage':'pr_readiness',
        'observations':[receipt], 'outcome':{'status':'completed', 'revision':SHA}}}
    answer, state, bodies = helper.run_sequence([helper.result(answer='Ready after inspection')], role=role,
                                                 state=checkpoint, run_context=context, delegate=delegate)
    assert bodies
    assert delegate.call_count == 1
    assert 'Ready after inspection' in answer
    assert state['outcome']['status'] == 'completed'
    assert state['outcome']['revision'] == SHA
    assert state['outcome']['verification_status'] == 'passed'
    assert 'sonar_open_issues=0' in state['outcome']['evidence'][0]
    assert 'sonar_open_issues=0' in str(bodies[0]['messages'])
    # An old routing hint in a saved assignment never triggers an extra delegation.
    for role_choice in (None, 'code_reviewer'):
        context['pr_requirements']['assessment_role'] = role_choice
        _, _, bodies = helper.run_sequence([helper.result('partial', remaining=['Choose next step'])],
            role=role, run_context=context, delegate=delegate)
        assert bodies
        assert delegate.call_count == 1
    context['pr_requirements']['readiness_only'] = False
    _, _, bodies = helper.run_sequence([helper.result('partial', remaining=['Independent review'])],
        role=role, run_context=context, delegate=delegate)
    assert bodies
    assert delegate.call_count == 1


@pytest.mark.parametrize('merged,changes,expected', [
    (True, {}, 'merged_verified'),
    (True, {'analyses': []}, 'merged'),
    (True, {'threads': 1}, 'merged'),
    (True, {'issues': 1}, 'merged'),
    (True, {'combined': {'total_count': 1, 'state': 'failure'}}, 'merged'),
    (True, {'hotspots': 1}, 'merged'),
    (False, {}, 'closed'),
])
def test_closed_pr_stops_repair_after_delegated_assessment(remote, merged, changes, expected):
    from ax_local.api.delegation import _revision_observations
    from tests.test_agent_reliability import AgentReliabilityTests

    remote['pr'].update(state='closed', merged=merged)
    remote.update(changes)
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch'}
    report = check()
    assert not report['ready']
    receipt = observe_tool_result('pr_readiness', args, json.dumps(report), 'read')
    receipt['runId'] = 'run'
    saved = evidence_event(json.dumps({'event': 'work_evidence', 'receipt': receipt}))
    observations = _revision_observations({'sessionId': 'review', 'roleConfig': {
        '_ax_delegation': {'run_id': 'run'}, '_work_evidence': [saved]}})
    child = {'role': 'code_reviewer', 'stage': 'pr_readiness', 'observations': observations,
             'outcome': {'status': 'completed', 'revision': SHA}}
    state = {'messages': [{'role': 'user', 'content': INCIDENT}], 'run_id': 'run',
             'completed_delegations': {'review': child}, 'outcome': {'status': 'partial'}}
    context = {'authorization': [INCIDENT], 'run_id': 'run', **criteria([INCIDENT], 'repair', 'patch')}
    context['pr_requirements']['readiness_only'] = True
    helper = AgentReliabilityTests()
    answer, result, requests = helper.run_sequence([helper.result()], state=state, run_context=context,
                                                    role={'_ax_role': 'planner', 'tools': ['calculate']})
    assert result['outcome']['reason'] == 'pull_request_' + expected
    if expected == 'merged_verified':
        assert result['outcome']['status'] == 'completed'
        assert result['outcome']['verification_status'] == 'passed'
        assert not result['outcome']['remaining_work']
        assert 'separate PR' not in answer
    else:
        assert result['outcome']['status'] == 'blocked'
    assert result['outcome']['revision'] == SHA
    assert ('PR merged' if merged else 'PR closed') in answer
    assert 'mergeable=failed' not in answer
    if 'analyses' in changes:
        assert 'code_scanning_alerts=unknown' in answer
    assert not requests


def test_merged_pr_does_not_replace_missing_coverage_or_another_deliverable(remote):
    from tests.test_agent_reliability import AgentReliabilityTests

    remote['pr'].update(state='closed', merged=True)
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch'}
    report = check()
    receipt = observe_tool_result('pr_readiness', args, json.dumps(report), 'read')
    assert receipt['mergedChecksPassed']
    del report['criteria']['coverage_patch']
    incomplete = observe_tool_result('pr_readiness', args, json.dumps(report), 'partial')
    assert not incomplete.get('mergedChecksPassed')

    state = {'messages': [{'role': 'user', 'content': INCIDENT}], 'tool_evidence': [receipt],
             'outcome': {'status': 'partial'}}
    context = {'authorization': [INCIDENT], **criteria([INCIDENT], 'repair', 'patch'),
               'artifact_requirements': {'report.txt': {'copy': True}}}
    _, result, requests = AgentReliabilityTests().run_sequence([], state=state, run_context=context)
    assert not requests
    assert result['outcome']['status'] == 'blocked'


@pytest.mark.parametrize('case', ['reopened', 'previous_run', 'changed_head', 'assessment_only'])
def test_closed_receipt_does_not_block_unrelated_turn(remote, case):
    from tests.test_agent_reliability import AgentReliabilityTests

    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch'}
    remote['pr'].update(state='closed', merged=case != 'reopened')
    closed = observe_tool_result('pr_readiness', args, json.dumps(check()), 'closed')
    closed.update(runId='old' if case == 'previous_run' else 'run', observedAt='2020-01-01T00:00:00Z')
    receipts = [closed]
    if case == 'reopened':
        remote['pr'].update(state='open')
        receipts.append(dict(observe_tool_result('pr_readiness', args, json.dumps(check()), 'open'), runId='run'))
    mode = 'assess' if case == 'assessment_only' else 'repair'
    context = {'authorization': [INCIDENT], 'run_id': 'run', **criteria([INCIDENT], mode, 'patch')}
    if case == 'changed_head':
        context['target_revision'] = 'b' * 40
    state = {'messages': [{'role': 'user', 'content': INCIDENT}], 'run_id': 'run',
             'tool_evidence': receipts, 'outcome': {'status': 'partial'}}
    helper = AgentReliabilityTests()
    _, result, requests = helper.run_sequence([helper.result()], state=state, run_context=context)
    assert len(requests) == 1
    assert result['outcome']['reason'] not in ('pull_request_closed', 'pull_request_merged_verified')


def test_run_preserves_merge_requirements_from_original_request():
    from popot_agents.orchestrator.workflow import WorkflowRun
    policy = {'total_seconds': 60}
    run = WorkflowRun(policy, INCIDENT)
    run.meta.update(INCIDENT_CONTEXT)
    expected = {'repository': 'team/repo', 'pullRequest': 74, 'coverage_scope': 'project',
                'minimum_coverage': 100, 'issues': True, 'repair': True}
    assert run.meta['pr_requirements'] == expected
    assert WorkflowRun(policy, 'Continue', previous=run.meta).meta['pr_requirements'] == expected


@pytest.mark.parametrize('repository,number', [('Example/Payments', 3), ('AnotherOrg/service.api', 12345)])
def test_read_only_follow_up_revokes_repair_intent(repository, number):
    from popot_agents.orchestrator.workflow import WorkflowRun
    task = f'https://github.com/{repository}/pull/{number} 変更分 100% ✓'
    run = WorkflowRun({'total_seconds': 60}, task)
    run.meta.update(criteria([task], 'repair', 'patch'))
    assert run.meta['pr_requirements'] == {
        'repository': repository.lower(), 'pullRequest': number, 'coverage_scope': 'patch',
        'minimum_coverage': 100, 'issues': True, 'repair': True}
    run.set_authorization([task, 'Только проверь, ничего не исправляй'])
    assert 'pr_requirements' not in run.meta
    assert 'artifact_requirements' not in run.meta
    run.meta.update(criteria(run.meta['authorization'], 'assess', 'patch'))
    assert not run.meta['pr_requirements']['repair']
    assert run.meta['pr_requirements']['minimum_coverage'] == 100


@pytest.mark.parametrize('second_role,number,expected_calls', [
    ('backend_engineer', 74, 1),
    ('backend_engineer', 75, 2),
    ('frontend_engineer', 74, 2),
])
def test_parallel_pr_repairs_wait_for_the_same_implementer(second_role, number, expected_calls):
    from unittest.mock import Mock
    from tests.test_agent_reliability import AgentReliabilityTests

    sid = 'a' * 16
    delegate = Mock(side_effect=[
        json.dumps({'sessionId': session, 'role': role, 'pending': True, 'state': 'TASK_STATE_WORKING'})
        for session, role in [(sid, 'backend_engineer'), ('b' * 16, second_role)]])

    def repair(call, role, task, key):
        return {'tool_calls': [{'id': call, 'function': {'name': 'delegate_task',
            'arguments': json.dumps({'role': role, 'stage': 'subtask', 'scope': 'subtask', 'task': task, 'work_key': key})}}]}

    wait = {'tool_calls': [{'id': 'wait', 'function': {'name': 'await_tasks',
        'arguments': json.dumps({'session_ids': [sid]})}}]}
    _, state, bodies = AgentReliabilityTests().run_sequence([
        repair('first', 'backend_engineer', 'Fix CI and coverage https://github.com/team/repo/pull/74', 'ci-74'),
        repair('second', second_role, f'https://github.com/Team/Repo/pull/{number} исправь проверки CI', f'ci-{number}'),
        wait], delegate=delegate, delegation_roles=('backend_engineer', 'frontend_engineer'),
        run_context={'run_id': 'run', **INCIDENT_CONTEXT})
    assert delegate.call_count == expected_calls
    assert state['await_tasks']['session_ids'] == [sid]
    if expected_calls == 1:
        receipt = next(json.loads(m['content']) for m in bodies[-1]['messages'] if m.get('tool_call_id') == 'second')
        assert receipt['sessionId'] == sid
        assert receipt['pending'] is True
        assert receipt['executed'] is False
        assert 'await_tasks' in receipt['next_step']


@pytest.mark.parametrize('change', ['same', 'head', 'base', 'failed', 'stale', 'scope', 'run', 'unscoped'])
def test_delegation_reuses_only_current_scoped_success_across_roles(remote, change):
    from unittest.mock import Mock
    from tests.test_agent_reliability import AgentReliabilityTests
    helper = AgentReliabilityTests()
    sid = 'a' * 16
    remote['pr']['base'] = {'sha': 'b' * 40}
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch', 'minimum_coverage': 100}
    receipt = observe_tool_result('pr_readiness', args, json.dumps(check()), 'original')
    receipt.update(sourceSessionId=sid, runId='run')
    if change == 'failed':
        receipt['status'] = 'failed'
    if change == 'stale':
        receipt['observedAt'] = '2020-01-01T00:00:00+00:00'
    if change == 'run':
        receipt['runId'] = 'old'
    reports = [receipt]
    if change == 'base':
        reports.append({**receipt, 'revisionSource': 'pr_head', 'kind': 'revision',
                        'status': 'observed', 'baseRevision': 'c' * 40})
    state = {'run_id': 'run', 'messages': [{'role': 'user', 'content': INCIDENT}],
             'outcome': {'status': 'partial'}, 'completed_delegations': {sid: {
                 'sessionId': sid, 'role': 'code_reviewer', 'stage': 'pr_readiness',
                 'observations': reports, 'answer': 'Ready', 'outcome': {'status': 'completed', 'revision': SHA}}}}
    params = {'role':'qa_engineer', 'stage':'pr_readiness', 'task':'Read status'}
    if change != 'unscoped':
        params['revision'] = 'd' * 40 if change == 'head' else SHA
    call = {'tool_calls':[{'id':'again','function':{'name':'delegate_task','arguments':json.dumps(params)}}]}
    delegate = Mock(return_value=json.dumps({'sessionId': 'f'*16, 'role': 'qa_engineer', 'pending': True}))
    context = {**INCIDENT_CONTEXT, 'run_id':'run', 'pr_requirements':dict(
        INCIDENT_CONTEXT['pr_requirements'], coverage_scope='project' if change == 'scope' else 'patch')}
    _, _, bodies = helper.run_sequence([call, helper.result()], state=state, delegate=delegate, run_context=context)
    assert delegate.call_count == int(change != 'same')
    if change == 'same':
        result = next(json.loads(m['content']) for m in bodies[-1]['messages'] if m.get('tool_call_id') == 'again')
        assert result['executed'] is False
        assert result['sessionId'] == sid
        assert result['observedAt'] == receipt['observedAt']


@pytest.mark.parametrize('required', [False, True])
def test_rephrased_assessment_uses_pending_session_after_checkpoint(required):
    from unittest.mock import Mock
    from tests.test_agent_reliability import AgentReliabilityTests
    helper = AgentReliabilityTests()
    sid = 'a' * 16
    delegate = Mock(return_value=json.dumps({'sessionId': sid, 'role': 'qa_engineer',
        'pending': True, 'state': 'TASK_STATE_WORKING'}))
    def assess(text):
        return {'tool_calls': [{'id': 'assess', 'function': {'name': 'delegate_task',
            'arguments': json.dumps({'role': 'qa_engineer', 'stage': 'pr_readiness', 'task': text})}}]}
    wait = {'tool_calls': [{'id': 'wait', 'function': {'name': 'await_tasks',
        'arguments': json.dumps({'session_ids': [sid]})}}]}
    ctx = {'run_id': 'run', **INCIDENT_CONTEXT}
    if required:
        ctx['pr_requirements'] = {**ctx['pr_requirements'], 'require_gitguardian': True}
    _, state, _ = helper.run_sequence([assess('Check coverage and CI'), wait], delegate=delegate, run_context=ctx)
    _, state, bodies = helper.run_sequence([assess('Read the PR head and verify all checks'), wait],
                                            delegate=delegate, state=state, run_context=ctx)
    assert delegate.call_count == 1
    assert 'pr_readiness' in delegate.call_args.args[0]['task']
    assert state['await_tasks']['session_ids'] == [sid]
    result = next(json.loads(m['content']) for m in reversed(bodies[-1]['messages'])
                  if m.get('tool_call_id') == 'assess')
    assert result['pending']
    assert result['sessionId'] == sid


def test_original_request_cannot_finish_with_basic_assessment(remote):
    from tests.test_agent_reliability import AgentReliabilityTests
    helper = AgentReliabilityTests()
    args = {'repository': 'team/repo', 'number': 74, 'sonar_project': '',
            'coverage_scope': 'none', 'minimum_coverage': 0}
    call = {'tool_calls': [{'id': 'read', 'function': {'name': 'pr_readiness', 'arguments': json.dumps(args)}}]}
    basic = pr.readiness('team/repo', 74, '', 'none', 0)
    with patch('popot_agents.tools.execute_tool', return_value=json.dumps(basic)):
        _, state, _ = helper.run_sequence([call, helper.result()], role={'tools': ['pr_readiness']},
                                          run_context={**INCIDENT_CONTEXT})
    assert state['outcome']['status'] == 'partial'


@pytest.mark.parametrize('measured,expected', [(99.99, 'failed'), (None, 'unknown'), (100, 'passed')])
def test_scoped_assessment_uses_model_and_binds_final_verdict_to_receipt(remote, measured, expected):
    from ax_local.api.delegation import _revision_observations
    from popot_agents.worker.verification import verified_roles
    from tests.test_agent_reliability import AgentReliabilityTests
    helper = AgentReliabilityTests()
    ctx = {'run_id': 'run', **INCIDENT_CONTEXT, 'session_id': 'child',
           'root_session_id': 'parent', 'stage': 'pr_readiness', 'target_revision': SHA,
           'assignments': ['Check this head without reinterpreting the task']}
    measurement = {'percent': measured} if measured is not None else None
    with patch.object(pr, 'coverage', return_value=measurement):
        report = check('project')
    with patch('popot_agents.tools.execute_tool', return_value=json.dumps(report)):
        from tests.test_async_delegation import call
        _, child, bodies = helper.run_sequence([call('pr_readiness', {}, 'inspect'), helper.result()],
            role={'name': 'qa_engineer', 'tools': ['pr_readiness', 'bash', 'write_file']}, run_context=ctx)
    assert len(bodies) == 2
    assert {t['function']['name'] for t in bodies[0]['tools']} == {'pr_readiness'}
    assert child['outcome']['reason'] == 'pr_assessed'
    receipts = _revision_observations({'sessionId': 'child', 'roleConfig': {
        '_ax_delegation': {'run_id': 'run'}, '_work_evidence': child['tool_evidence']}})
    assert len(receipts) == 1
    assert receipts[0]['sourceSessionId'] == 'child'
    assert f'coverage_project={expected}' in receipts[0]['summary']
    completed = {'sessionId': 'child', 'role': 'qa_engineer', 'stage': 'pr_readiness',
                 'observations': receipts, 'outcome': child['outcome']}
    assert not verified_roles([completed], SHA)
    _, parent, _ = helper.run_sequence([helper.result()], state={'run_id': 'run', 'messages': [{'role': 'user', 'content': INCIDENT}],
                           'outcome': {'status': 'partial'}, 'completed_delegations': {'child': completed}},
                    run_context={'run_id': 'run', **INCIDENT_CONTEXT, 'session_id': 'parent', 'root_session_id': 'parent'})
    assert parent['outcome']['status'] == ('completed' if expected == 'passed' else 'partial')
    if expected != 'passed':
        assert f'coverage_project={expected}' in ' '.join(parent['outcome']['remaining_work'])


@pytest.mark.parametrize('content,expected', [('sonar.projectKey=team_repo', 'passed'), ('# unset', 'unknown')])
def test_discovers_issue_project_at_verified_pr_head(remote, monkeypatch, content, expected):
    import base64
    read = pr.github
    def github(endpoint, body=None):
        if '/contents/' in endpoint:
            assert endpoint == f'repos/team/repo/contents/sonar-project.properties?ref={SHA}'
            return {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(content.encode()).decode()}
        return read(endpoint, body)
    monkeypatch.setattr(pr, 'github', github)
    result = pr.readiness('team/repo', 74, '', 'patch', 100, discover_sonar_project=True)
    assert result['criteria']['sonar_open_issues']['state'] == expected
    assert result['ready'] == (expected == 'passed')


@pytest.mark.parametrize('field,value,key,verdict', [
    ('gate', 'ERROR', 'sonar_quality_gate', 'failed'),
    ('gate', 'NONE', 'sonar_quality_gate', 'unknown'),
    ('hotspots', 1, 'sonar_security_hotspots', 'failed'),
    ('hotspots', False, 'sonar_security_hotspots', 'unknown'),
    ('new_vulnerabilities', 1, 'sonar_new_vulnerabilities', 'failed'),
    ('new_vulnerabilities', -1, 'sonar_new_vulnerabilities', 'unknown'),
    ('new_coverage', 99.99, 'sonar_new_coverage', 'failed'),
    ('new_uncovered_conditions', 1, 'sonar_new_coverage', 'failed'),
    ('new_uncovered_lines', 1, 'sonar_new_coverage', 'failed'),
    ('new_coverage', 'nan', 'sonar_new_coverage', 'unknown'),
])
def test_full_assessment_requires_independent_sonar_evidence(remote, field, value, key, verdict):
    target = remote['measures'] if field.startswith('new_') else remote
    target[field] = value
    result = check()
    assert result['criteria']['coverage_patch']['state'] == 'passed'
    assert not result['ready']
    assert result['criteria'][key]['state'] == verdict


def test_sonar_app_enables_full_assessment_without_a_model_supplied_key(remote, monkeypatch):
    remote['runs'].append({'app': {'slug': 'sonarqubecloud'}, 'head_sha': SHA, 'conclusion': 'success'})
    remote['hotspots'] = 1
    monkeypatch.setattr(pr, 'sonar_project_at', lambda root, sha: 'team_repo')
    result = pr.readiness('team/repo', 74, '', 'none', 0)
    assert not result['ready']
    assert result['criteria']['sonar_security_hotspots']['value'] == 1


def test_assessment_checks_both_scanning_refs_without_double_counting(remote):
    remote['head_alerts'] = [{'number': 7}]
    assert not check()['ready']
    remote['merge_alerts'] = [{'number': 7}, {'number': 8}]
    assert check()['criteria']['code_scanning_alerts']['value'] == 2


def test_missing_sonar_result_prevents_positive_receipt(remote):
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch', 'sonar_project': 'team_repo'}
    report = check()
    receipt = observe_tool_result('pr_readiness', args, json.dumps(report), 'read')
    assert receipt['status'] == 'passed'
    for fact in ('sonar_quality_gate=OK', 'sonar_security_hotspots=0', 'sonar_new_vulnerabilities=0',
                 'sonar_new_coverage=100.0%', 'code_scanning_alerts=0', 'open_review_threads=0'):
        assert fact in receipt['summary']
    del report['criteria']['sonar_quality_gate']
    assert observe_tool_result('pr_readiness', args, json.dumps(report), 'read')['status'] == 'failed'


def test_sonar_reports_no_coverable_code_and_preserves_requested_scope(remote):
    values = remote['measures']
    values.update(new_lines_to_cover=0, new_conditions_to_cover=0)
    del values['new_coverage']
    report = check('none')
    assert report['ready']
    assert report['criteria']['sonar_new_coverage']['value']['percent'] is None
    values['new_lines_to_cover'] = 1
    assert check()['criteria']['sonar_new_coverage']['state'] == 'unknown'
    values.update(new_lines_to_cover=10, new_coverage=90, new_uncovered_lines=1)
    assert pr.readiness('team/repo', 74, 'team_repo', 'patch', 90)['ready']
    assert check('project')['criteria']['sonar_new_coverage']['state'] == 'passed'
    assert not check()['ready']


def test_stale_analysis_or_mismatched_component_cannot_pass(remote):
    with patch.object(pr, '_sonar_revision', side_effect=[(SHA, 'first'), (SHA, 'second')]):
        result = check()
    assert not result['ready']
    assert all(result['criteria'][key]['state'] == 'unknown' for key in pr.SONAR_CRITERIA)
    with patch.object(pr, '_sonar_revision', return_value=None):
        assert not check()['ready']
    with patch.object(pr, '_sonar_measures', side_effect=ValueError('Unexpected Sonar PR')):
        assert check()['criteria']['sonar_new_vulnerabilities']['state'] == 'unknown'


@pytest.mark.parametrize('status,delay,calls', [(403,'2',2), (429,'1',2), (403,None,1), (403,'60',1), (401,'1',1)])
def test_codecov_recovers_only_a_short_explicit_throttle(status, delay, calls):
    from unittest.mock import Mock
    throttled = Mock(status=status)
    throttled.getheader.return_value = delay
    good = Mock(status=200)
    good.read.return_value = json.dumps({'head_commit': SHA, 'totals': {'patch': {'hits':5, 'lines':5}}})
    with patch.object(pr, 'HTTPSConnection') as connect, patch('time.sleep') as sleep:
        connect.return_value.getresponse.side_effect = [throttled, good]
        result = pr.coverage('team/repo', 74, SHA, 'patch')
    assert connect.call_count == calls
    if calls == 2:
        sleep.assert_called_once_with(int(delay))
        assert result['percent'] == 100
    else:
        sleep.assert_not_called()
        assert result is None


@pytest.mark.parametrize('scope', ['patch', 'project'])
def test_pending_codecov_totals_do_not_hide_the_ci_status(remote, monkeypatch, scope):
    remote['runs'][1] = _action(started_at='2025-01-01T00:00:00Z')
    response = {'head_commit': SHA, 'commitid': SHA, 'totals': {'patch': None} if scope == 'patch' else None}
    monkeypatch.setattr(pr, 'api', lambda host, path: response)
    report = pr.readiness('team/repo', 74, '', scope, 100, include_gaps=True)
    assert 'CI start delayed' in report['criteria']['ci']['value']
    assert report['criteria']['coverage_' + scope]['state'] == 'unknown'
    assert not report['ready']


def test_full_assessment_does_not_replace_missing_codecov_with_sonar(remote, monkeypatch):
    remote['runs'].append({'app': {'slug': 'codecov'}, 'head_sha': SHA, 'conclusion': 'success'})
    read = pr.api

    def unavailable(host, path):
        if host == 'api.codecov.io':
            raise RuntimeError('rate limit')
        return read(host, path)

    monkeypatch.setattr(pr, 'api', unavailable)
    for scope in ('none', 'patch'):
        report = check(scope)
        assert not report['ready']
        assert report['criteria']['sonar_new_coverage']['state'] == 'passed'
        assert report['criteria']['coverage_patch']['state'] == 'unknown'


def test_unavailable_hotspot_search_blocks_even_with_zero_issues(remote, monkeypatch):
    read = pr.api

    def unavailable(host, path):
        if 'hotspots/search' in path:
            assert 'status=TO_REVIEW' in path
            raise RuntimeError('unavailable')
        return read(host, path)

    monkeypatch.setattr(pr, 'api', unavailable)
    report = check()
    assert report['criteria']['sonar_open_issues']['value'] == 0
    assert report['criteria']['sonar_security_hotspots']['state'] == 'unknown'
    assert not report['ready']


def test_partial_review_or_ci_response_is_not_clean(monkeypatch):
    monkeypatch.setattr(pr, 'github', lambda *args: {'errors': [{'message': 'partial'}]})
    with pytest.raises(ValueError, match='review thread'):
        pr.remaining_threads('team/repo', 74)
    monkeypatch.setattr(pr, 'github', lambda *args: {'total_count': 2, 'check_runs': [{}]})
    with pytest.raises(ValueError, match='Incomplete GitHub check'):
        pr.pages('checks?per_page=100', 'check_runs')


def test_rounded_percentage_keeps_uncovered_counts_in_planner_summary(remote):
    remote['measures'].update(new_lines_to_cover=5000, new_uncovered_lines=1)
    report = check()
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch'}
    receipt = observe_tool_result('pr_readiness', args, json.dumps(report), 'read')
    assert receipt['status'] == 'failed'
    assert 'uncovered lines=1, conditions=0' in receipt['summary']
    assert 'Codecov patch coverage 100.0%' in receipt['summary']


def test_missing_security_evidence_cannot_be_substituted_by_a_green_gate(remote):
    del remote['measures']['new_vulnerabilities']
    report = check()
    assert report['criteria']['sonar_quality_gate']['state'] == 'passed'
    assert report['criteria']['sonar_new_vulnerabilities']['state'] == 'unknown'
    assert not report['ready']


def test_codecov_commit_status_requires_its_own_measurement(remote, monkeypatch):
    remote['combined'] = {'total_count': 1, 'state': 'success', 'statuses': [
        {'context': 'codecov/patch', 'state': 'success', 'description': '98%'}]}
    original = pr.api

    def read(host, path):
        if host == 'api.codecov.io':
            raise RuntimeError('HTTP 429')
        return original(host, path)

    monkeypatch.setattr(pr, 'api', read)
    report = check()
    assert report['criteria']['sonar_new_coverage']['state'] == 'passed'
    assert report['criteria']['coverage_patch']['state'] == 'unknown'
    assert not report['ready']


def test_codecov_status_on_later_page_also_requires_patch_coverage(remote, monkeypatch):
    first = {'state': 'success', 'total_count': 101, 'statuses': [{'context': 'build'}] * 100}
    remote['combined'] = first
    github = pr.github

    def read(endpoint, body=None):
        if 'status?' in endpoint and endpoint.endswith('&page=2'):
            return {**first, 'statuses': [{'context': 'Codecov/patch'}]}
        return github(endpoint, body)

    monkeypatch.setattr(pr, 'github', read)
    report = check('none')
    assert report['criteria']['coverage_patch']['value']['source'] == 'codecov'


def test_planner_receipt_identifies_sonar_fallback(remote, monkeypatch):
    api = pr.api

    def read(host, path):
        if host == 'api.codecov.io':
            raise RuntimeError('unavailable')
        return api(host, path)

    monkeypatch.setattr(pr, 'api', read)
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch'}
    receipt = observe_tool_result('pr_readiness', args, json.dumps(check()), 'read')
    assert 'Sonar fallback' in receipt['summary']


@pytest.mark.parametrize('conclusion', ['failure', None])
def test_newer_ci_invalidates_passed_assessment(remote, conclusion):
    target = {'repository': 'team/repo', 'pullRequest': 74}
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch'}
    assessment = observe_tool_result('pr_readiness', args, json.dumps(check()), 'ready')
    ci = observe_tool_result('mcp__github__pull_request_read',
        {'method': 'get_check_runs', 'owner': 'team', 'repo': 'repo', 'pullNumber': 74},
        json.dumps({'check_runs': [{'head_sha': SHA, 'conclusion': conclusion}]}), 'ci')
    assessment['observedAt'] = '2025-01-01T00:00:00Z'
    assert readiness_observation([assessment, ci], target, SHA, None) is None
    other = dict(ci, pullRequest=75)
    assert readiness_observation([assessment, other], target, SHA, None) == assessment


def test_native_readiness_rejects_non_boolean_verdict_without_leaking_input(monkeypatch):
    from subprocess import CompletedProcess
    from popot_agents import tools

    monkeypatch.setattr(tools, 'safe_tool_env', lambda: {'GITHUB_PERSONAL_ACCESS_TOKEN': 'test'})
    result = CompletedProcess([], 0, '{"ready":"private-value"}', '')
    monkeypatch.setattr(tools.subprocess, 'run', lambda *args, **kwargs: result)
    args = dict(repository='team/repo', number=1, sonar_project='', coverage_scope='patch', minimum_coverage=100)
    with pytest.raises(tools.ToolInputError, match='wait_for_ci must be boolean'):
        tools.execute_tool('pr_readiness', dict(args, wait_for_ci='false'), ['pr_readiness'])
    with pytest.raises(tools.ToolExecutionError, match='ready') as error:
        tools.execute_tool('pr_readiness', args, ['pr_readiness'])
    assert 'private-value' not in str(error.value)


@pytest.mark.parametrize('merged', [False, True])
def test_closed_pr_still_allows_the_requested_report_without_claiming_repair(remote, merged):
    from tests.test_agent_reliability import AgentReliabilityTests

    remote['pr'].update(state='closed', merged=merged)
    remote['issues'] = 1
    task = INCIDENT + ' Also report unresolved issues even if the PR is closed.'
    receipt = observe_tool_result('pr_readiness', {'repository': 'team/repo', 'number': 74,
                                  'coverage_scope': 'patch'}, json.dumps(check()), 'read')
    receipt['runId'] = 'run'
    state = {'messages': [{'role': 'user', 'content': task}], 'run_id': 'run',
             'tool_evidence': [receipt], 'outcome': {'status': 'partial'}}
    context = {'authorization': [task], 'run_id': 'run', **criteria([task], 'repair', 'patch')}
    helper = AgentReliabilityTests()
    answer, result, requests = helper.run_sequence(
        [helper.result('blocked', answer='Report: one unresolved issue', remaining=['Need an open PR'])],
        state=state, run_context=context, role={'_ax_role': 'planner', 'tools': ['calculate']})
    assert requests
    assert 'one unresolved issue' in answer
    assert ('merged' if merged else 'closed') in str(requests[0]['messages'])
    assert result['outcome']['status'] == 'blocked'


def test_merged_pr_does_not_finish_a_detailed_report_before_the_agent(remote):
    from tests.test_agent_reliability import AgentReliabilityTests
    remote['pr'].update(state='closed', merged=True)
    task = INCIDENT + ' Also provide a detailed risk report in chat, even if merged.'
    receipt = observe_tool_result('pr_readiness', {'repository': 'team/repo', 'number': 74,
                                  'coverage_scope': 'patch'}, json.dumps(check()), 'read')
    receipt['runId'] = 'run'
    state = {'messages': [{'role': 'user', 'content': task}], 'run_id': 'run',
             'tool_evidence': [receipt], 'outcome': {'status': 'partial'}}
    requirements = {'mode': 'repair', 'coverage_scope': 'patch', 'minimum_coverage': 100,
                    'issues': True, 'readiness_only': False}
    context = {'authorization': [task], 'run_id': 'run', **interpret([task], lambda _: json.dumps(
        {'pr': requirements, 'artifacts': []}))}
    helper = AgentReliabilityTests()
    answer, result, requests = helper.run_sequence([helper.result(answer='Detailed risk report')],
        state=state, run_context=context, role={'_ax_role': 'planner', 'tools': ['calculate']})
    assert requests
    assert 'Detailed risk report' in answer
    assert result['outcome']['status'] == 'completed'


def test_distinct_unkeyed_assignments_on_same_pr_are_not_dropped():
    from unittest.mock import Mock
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_async_delegation import call
    delegate = Mock(side_effect=[json.dumps({'sessionId': c * 16, 'role': 'backend_engineer',
                   'pending': True, 'state': 'TASK_STATE_WORKING'}) for c in 'ab'])
    actions = [call('delegate_task', {'role': 'backend_engineer', 'stage': 'subtask',
                'task': 'https://github.com/team/repo/pull/74 ' + text}, str(i))
               for i, text in enumerate(['Investigate CI', 'Inspect database compatibility'])]
    actions.append(call('await_tasks', {'session_ids': ['a' * 16]}, 'wait'))
    _, state, _ = AgentReliabilityTests().run_sequence(actions, delegate=delegate,
        delegation_roles=('backend_engineer',), run_context={'run_id': 'run', **INCIDENT_CONTEXT})
    assert len(state['failed_delegations']) == 2


@pytest.mark.parametrize('finish', ['success', 'failure', 'new_head', 'new_base', 'timeout', 'legacy', 'absent'])
def test_ci_watch_stops_on_a_verdict_or_revision_change(remote, finish):
    remote['pr']['base'] = {'sha': 'd' * 40}
    if finish == 'legacy':
        remote.update(runs=[], combined={'state': 'pending', 'total_count': 1})
    elif finish == 'absent':
        remote.update(runs=[])
    else:
        remote['runs'][1].update(status='in_progress', conclusion=None)

    def advance(seconds):
        assert 0 < seconds <= 30
        if finish == 'new_head':
            remote['pr']['head'] = {'sha': 'b' * 40}
        elif finish == 'new_base':
            remote['pr']['base'] = {'sha': 'c' * 40}
        elif finish == 'legacy':
            remote['combined']['state'] = 'success'
        elif finish != 'absent':
            remote['runs'][1].update(status='completed', conclusion=finish)

    with patch.object(pr.time, 'sleep', side_effect=advance) as pause:
        result = pr.readiness('team/repo', 74, '', 'none', 0, wait_ci_seconds=1 if finish == 'timeout' else 60)
    assert pause.call_count == (0 if finish == 'timeout' else 1)
    assert result['revision'] == SHA
    assert result['current'] == (finish not in ('new_head', 'new_base'))
    assert result['ready'] == (finish in ('success', 'legacy', 'absent'))
    if finish in ('failure', 'timeout', 'absent'):
        assert result['criteria']['ci']['state'] == {'failure': 'failed', 'timeout': 'unknown',
                                                     'absent': 'not_configured'}[finish]


def _action(status='queued', started_at=None):
    return {'name': 'Tests', 'app': {'slug': 'github-actions'}, 'head_sha': SHA,
            'conclusion': None, 'status': status, 'started_at': started_at}


def test_delayed_actions_return_immediately_and_reach_the_coordinator(remote):
    remote['runs'][1] = _action(started_at='2025-01-01T00:00:00Z')
    remote['combined'] = {'total_count': 1, 'state': 'pending', 'statuses': [{'context': 'deploy'}]}
    with patch.object(pr.time, 'sleep', side_effect=AssertionError('already delayed')):
        report = pr.readiness('team/repo', 74, 'team_repo', 'patch', 100, wait_ci_seconds=900)
    ci = report['criteria']['ci']
    assert ci['state'] == 'unknown'
    assert ci['queue_seconds'] >= 60
    assert 'CI start delayed' in ci['value']
    assert ci['value'].split()[-1] == 'https://www.githubstatus.com/'
    assert not report['ready']
    receipt = observe_tool_result('pr_readiness', {
        'repository': 'team/repo', 'number': 74, 'coverage_scope': 'patch',
        'sonar_project': 'team_repo', 'minimum_coverage': 100}, json.dumps(report), 'call')
    assert 'CI start delayed' in receipt['summary']
    assert receipt['ciState'] == 'unknown'


@pytest.mark.parametrize('stamp', [None, 'invalid', '2999-01-01T00:00:00Z'])
@pytest.mark.parametrize('budget', [60, 600])
def test_queue_watch_has_a_bound_without_a_reliable_timestamp(remote, stamp, budget):
    remote['runs'][1] = _action(started_at=stamp)
    now = [1000]

    def advance(seconds):
        now[0] += seconds
        assert now[0] <= 1060

    with patch.object(pr.time, 'time', side_effect=lambda: now[0]), \
            patch.object(pr.time, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(pr.time, 'sleep', side_effect=advance):
        result = pr.readiness('team/repo', 74, '', 'none', 0, wait_ci_seconds=budget)
    assert result['criteria']['ci']['queue_seconds'] == 60
    assert 'CI start delayed' in result['criteria']['ci']['value']
    assert not result['ready']


def test_fresh_queue_is_identified_without_declaring_a_failure(remote):
    remote['runs'][1] = _action()
    report = pr.readiness('team/repo', 74, '', 'none', 0)
    ci = report['criteria']['ci']
    assert ci['state'] == 'unknown'
    assert 'queued' in ci['value']
    assert 'delayed' not in ci['value']
    assert not report['ready']


def test_replacement_job_does_not_inherit_the_previous_queue_time(remote):
    remote['runs'][1] = dict(_action(started_at='1970-01-01T00:00:00Z'), id=1)
    now = [55]

    def advance(seconds):
        now[0] += seconds
        if remote['runs'][1]['id'] == 1:
            remote['runs'][1] = dict(_action(), id=2)
        else:
            remote['runs'][1].update(status='completed', conclusion='success')

    with patch.object(pr.time, 'time', side_effect=lambda: now[0]), \
            patch.object(pr.time, 'sleep', side_effect=advance):
        report = pr.readiness('team/repo', 74, '', 'none', 0, wait_ci_seconds=600)
    assert report['ready']
    assert 'queue_seconds' not in report['criteria']['ci']


@pytest.mark.parametrize('budget', [59, 60])
def test_queue_watch_uses_the_final_result_at_the_deadline(remote, budget):
    remote['runs'][1] = _action()
    now = [0]

    def advance(seconds):
        now[0] += seconds
        assert now[0] <= budget
        if now[0] == budget:
            remote['runs'][1].update(status='completed', conclusion='success')

    with patch.object(pr.time, 'time', side_effect=lambda: now[0]), \
            patch.object(pr.time, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(pr.time, 'sleep', side_effect=advance):
        report = pr.readiness('team/repo', 74, '', 'none', 0, wait_ci_seconds=budget)
    assert report['ready']
    assert 'queue_seconds' not in report['criteria']['ci']


@pytest.mark.parametrize('other', ['in_progress', 'failure', 'success'])
def test_queue_does_not_hide_running_or_failed_actions(remote, other):
    remote['runs'][1] = _action(started_at='2025-01-01T00:00:00Z')
    if other == 'in_progress':
        remote['runs'].append(_action(other))
    elif other == 'failure':
        remote['runs'].append(dict(_action('completed'), conclusion='failure'))
    else:
        remote['runs'][1] = _action()

    def finish(seconds):
        for run in remote['runs'][1:]:
            run.update(status='completed', conclusion='success')

    with patch.object(pr.time, 'sleep', side_effect=finish) as pause:
        result = pr.readiness('team/repo', 74, '', 'none', 0, wait_ci_seconds=600)
    assert pause.call_count == (0 if other == 'failure' else 1)
    assert result['ready'] == (other != 'failure')
    assert 'queue_seconds' not in result['criteria']['ci']


def test_ci_watch_handles_delayed_registration_and_missing_results(remote):
    remote['runs'] = []

    def advance(seconds):
        if seconds == 5:
            remote['runs'] = [{'name': 'CI', 'head_sha': SHA, 'conclusion': None}]
        else:
            remote['runs'] = []

    with patch.object(pr.time, 'sleep', side_effect=advance) as pause:
        result = pr.readiness('team/repo', 74, '', 'none', 0, wait_ci_seconds=60)
    assert pause.call_count == 2
    assert result['criteria']['ci']['state'] == 'unknown'
    assert not result['ready']


def test_assigned_assessment_rejects_another_head_even_with_successful_checks(remote):
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_async_delegation import call

    helper = AgentReliabilityTests()
    ctx = {'run_id': 'verify', **INCIDENT_CONTEXT, 'session_id': 'child',
           'root_session_id': 'parent', 'stage': 'pr_readiness', 'target_revision': 'f' * 40}
    with patch.object(pr, 'coverage', return_value={'percent': 100}):
        report = check('project')
    assert report['ready']
    with patch('popot_agents.tools.execute_tool', return_value=json.dumps(report)):
        _, state, _ = helper.run_sequence([call('pr_readiness', {}), helper.result()],
            role={'name': 'qa_engineer', 'tools': ['pr_readiness']}, run_context=ctx)
    assert state['outcome']['status'] == 'partial'
    assert state['outcome']['reason'] == 'pr_assessment_unavailable'
    assert 'verification_status' not in state['outcome']


@pytest.mark.parametrize('missing', ['authority', 'scope', 'tool'])
def test_unavailable_assessment_returns_actionable_blocker_in_one_turn(missing):
    from tests.test_agent_reliability import AgentReliabilityTests

    context = {**INCIDENT_CONTEXT, 'run_id': 'run', 'session_id': 'worker', 'root_session_id': 'owner',
               'stage': 'pr_readiness', 'target_revision': SHA, 'assignments': ['Inspect artifacts/result.txt']}
    if missing == 'authority':
        context.pop('pr_requirements')
    if missing == 'scope':
        context['pr_requirements'] = {**context['pr_requirements'], 'coverage_scope': 'unspecified'}
    role = {'name': 'code_reviewer', 'tools': [] if missing == 'tool' else ['pr_readiness']}
    _, state, bodies = AgentReliabilityTests().run_sequence([], role=role, run_context=context)
    outcome = state['outcome']
    assert not bodies
    assert (outcome['status'], outcome['reason']) == ('blocked', 'pr_assessment_unavailable')
    assert missing in outcome['errors'][0]


def test_repair_assessment_watches_ci_without_blocking_a_planner_turn(remote, monkeypatch):
    from types import SimpleNamespace
    from tests.test_agent_reliability import AgentReliabilityTests
    from popot_agents import tools

    remote['runs'][1]['conclusion'] = None
    ctx = {'run_id': 'run', **INCIDENT_CONTEXT, 'session_id': 'child',
           'root_session_id': 'parent', 'stage': 'pr_readiness', 'target_revision': SHA,
           'assignments': ['Check this head without reinterpreting the task']}
    monkeypatch.setattr(tools, 'safe_tool_env', lambda: {'GITHUB_PERSONAL_ACCESS_TOKEN': 'test'})
    original = tools.subprocess.run

    ctx['pr_requirements'] = {**ctx['pr_requirements'], 'require_gitguardian': True}

    def execute(command, **options):
        if 'popot_agents.pr_readiness' not in command:
            return original(command, **options)
        assert '--require-gitguardian' in command
        seconds = float(command[command.index('--wait-ci-seconds') + 1])
        assert 0 < seconds < options['timeout']
        report = pr.readiness('team/repo', 74, 'team_repo', 'project', 100, wait_ci_seconds=seconds)
        return SimpleNamespace(returncode=1, stdout=json.dumps(report))

    with patch.object(tools.subprocess, 'run', side_effect=execute), \
            patch.object(pr.time, 'sleep', side_effect=lambda _: remote['runs'][1].update(conclusion='failure')):
        from tests.test_async_delegation import call
        helper = AgentReliabilityTests()
        _, child, _ = helper.run_sequence([call('pr_readiness', {'wait_for_ci': True}, 'watch'), helper.result()],
                                         role={'name': 'qa_engineer', 'tools': ['pr_readiness']}, run_context=ctx)
    assert child['outcome']['reason'] == 'pr_assessed'
    assert child['outcome']['verification_status'] == 'failed'
    assert 'CI failures' in child['outcome']['evidence'][0]


@pytest.mark.parametrize('finish', ['join', 'notify', 'final', 'failure', 'interrupt', 'pause', 'offline', 'offline_at_final', 'budget', 'foreign'])
def test_background_ci_overlaps_work_and_reports_only_finished_checks(remote, monkeypatch, tmp_path, finish):
    from popot_agents import tools
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_async_delegation import call

    helper = AgentReliabilityTests()
    args = {'repository': 'team/repo', 'number': 74, 'sonar_project': 'team_repo',
            'coverage_scope': 'patch', 'minimum_coverage': 100, 'include_gaps': True}
    result = check()
    if finish == 'foreign':
        result['pull_request'] = 75
    report = json.dumps(result)
    processes = []
    clock = [0]
    offline = finish in ('offline', 'offline_at_final')
    original = tools.subprocess.Popen
    monkeypatch.setattr(tools, 'safe_tool_env', lambda: {'GITHUB_PERSONAL_ACCESS_TOKEN': 'test'})
    release = tmp_path / 'done'

    def launch(command, **options):
        if 'popot_agents.pr_readiness' not in command:
            return original(command, **options)
        assert '--wait-ci-seconds' in command
        assert '--include-gaps' in command
        program = ('import os, time, sys\nwhile not os.path.exists(sys.argv[1]): time.sleep(.01)\n'
                   'print(sys.argv[2])\nraise SystemExit(int(sys.argv[3]))')
        output = json.dumps({'offline': 'github'}) if offline else report
        process = original([sys.executable, '-c', program, str(release),
                            'invalid' if finish == 'failure' else output, '3' if offline else '0'], **options)
        processes.append(process)
        return process

    def work():
        assert len(processes) == 1
        assert processes[0].poll() is None
        if finish == 'budget':
            clock[0] = 100
        if finish == 'interrupt':
            raise RuntimeError('interrupted during other work')
        return call('calculate', {'expression': '2+2'}, 'other')

    def complete():
        assert processes[0].poll() is None
        release.touch()
        if finish in ('notify', 'failure', 'offline', 'foreign'):
            processes[0].wait(timeout=3)
            return call('calculate', {'expression': '3+3'}, 'other2')
        if finish in ('final', 'offline_at_final', 'budget'):
            return helper.result()
        return call('pr_readiness', dict(args, wait_for_ci=True), 'join')

    replies = [call('pr_readiness', dict(args, background=True), 'watch'), work, complete, helper.result()]
    delegate = None
    if finish == 'pause':
        from tests.test_async_delegation import pending as child_pending
        def delegate(*args, **kwargs):
            return child_pending('b' * 16)
        replies = [replies[0], call('pr_readiness', dict(args, background=True), 'again'),
                   call('pr_readiness', dict(args, number=75, background=True), 'different'), work,
                   call('delegate_task', {'role': 'qa_engineer', 'task': 'Review code'}, 'delegate'),
                   call('await_tasks', {'session_ids': ['b' * 16]}, 'wait')]
    with patch.object(tools.subprocess, 'Popen', side_effect=launch):
        try:
            _, state, bodies = helper.run_sequence(replies, role={'tools': ['calculate', 'pr_readiness']},
                                                    run_context={'run_id': 'run', 'network_recovery': True},
                                                    delegate=delegate, timeout=180, clock=clock)
        except RuntimeError as exc:
            assert finish == 'interrupt'
            assert 'interrupted during other work' in str(exc)
            assert processes[0].poll() is not None
            return
        finally:
            release.touch()
    assert len(processes) == 1
    assert processes[0].poll() is not None
    pending = next(m for m in bodies[1]['messages'] if m.get('tool_call_id') == 'watch')
    assert json.loads(pending['content'])['pending'] is True
    if finish == 'budget':
        assert state['outcome']['status'] == 'partial'
        assert any(r.get('revision') == SHA for r in state['tool_evidence'])
        return
    if finish == 'pause' or offline:
        reason = 'child_pending' if finish == 'pause' else 'waiting_for_network'
        assert state['outcome']['reason'] == reason
        statuses = [json.loads(m['content']) for m in state['messages'] if m.get('tool_call_id') in ('watch', 'again')]
        assert statuses
        assert all(status.get('pending') is False for status in statuses)
        return
    assert any(m.get('tool_call_id') == 'other' and '4' in m['content'] for m in bodies[2]['messages'])
    results = [r for r in state['tool_evidence'] if r['kind'] == 'pr_readiness']
    if finish == 'foreign':
        assert not results
    elif finish == 'failure':
        assert not results
        assert 'invalid JSON' in str(bodies[-1]['messages'])
    else:
        assert len(results) == 1
        assert results[0]['revision'] == SHA
        assert report in [m.get('content') for m in bodies[-1]['messages']]


def test_new_publication_retires_watch_before_the_next_model_round():
    from popot_agents import tools
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_async_delegation import call

    helper = AgentReliabilityTests()
    start = call('pr_readiness', {'repository': 'team/repo', 'number': 74, 'sonar_project': '',
                                  'coverage_scope': 'patch', 'minimum_coverage': 100, 'background': True})
    push = call('bash', {'command': 'git push origin HEAD:feature'}, 'publish')
    with patch.object(tools, 'ReadinessWatch') as watch, \
            patch.object(tools, '_run_command', return_value='exit_code=0\n   aaaaaaa..bbbbbbb  HEAD -> feature'):
        watch.return_value.pending = json.dumps({'pending': True, 'watch_call_id': 'call'})
        watch.return_value.call_id = 'call'
        watch.return_value.process.poll.return_value = None

        def after_push():
            watch.return_value.close.assert_called_once()
            return helper.result('blocked', remaining=['Check the updated head'])

        _, state, bodies = helper.run_sequence([start, push, after_push], role={'tools': ['bash', 'pr_readiness']})
    status = next(m for m in bodies[-1]['messages'] if m.get('tool_call_id') == 'call')
    assert json.loads(status['content'])['pending'] is False
    assert not any(item['kind'] == 'pr_readiness' for item in state['tool_evidence'])


def test_post_push_without_ci_is_never_described_as_a_passing_build(remote):
    from tests.test_agent_reliability import AgentReliabilityTests
    remote['runs'] = []
    push = observe_tool_result('bash', {'command': 'git push origin HEAD:feature'},
                               'exit_code=0\n   aaaaaaa..bbbbbbb  HEAD -> feature', 'push')
    args = {'repository': 'team/repo', 'number': 74, 'coverage_scope': 'none'}
    report = pr.readiness('team/repo', 74, '', 'none', 0)
    assessed = observe_tool_result('pr_readiness', args, json.dumps(report), 'read')
    state = {'messages': [{'role': 'user', 'content': INCIDENT}], 'outcome': {'status': 'partial'},
             'tool_evidence': [push, assessed]}
    helper = AgentReliabilityTests()
    _, state, _ = helper.run_sequence([helper.result()], role={'tools': []}, state=state,
                                       run_context={'authorization': [INCIDENT]})
    assert state['outcome']['status'] == 'completed'
    summary = ' '.join(state['outcome']['evidence'])
    assert 'not_configured' in summary
    assert 'check runs passed' not in summary


def test_tools_network_recovery_readiness_offline(monkeypatch):
    from popot_agents import tools

    args = {'repository': 'owner/repo', 'number': 1, 'sonar_project': 'proj',
            'coverage_scope': 'patch', 'minimum_coverage': 100}
    monkeypatch.setattr(tools, 'safe_tool_env', lambda: {'GITHUB_PERSONAL_ACCESS_TOKEN': 'token'})
    completed = SimpleNamespace(returncode=3, stdout=json.dumps({'offline': {'service': 'github'}}))
    with patch.object(tools.subprocess, 'run', return_value=completed):
        with pytest.raises(tools.ReadinessOffline) as caught:
            tools.execute_tool('pr_readiness', args, ['pr_readiness'], network_recovery=True)
    assert caught.value.args[0] == {'service': 'github'}


def test_api_propagates_connection_failure_without_an_offline_signal(monkeypatch):
    from popot_agents import pr_readiness as pr

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            raise OSError('down')

        def close(self):
            pass

    monkeypatch.delenv('AX_NETWORK_WAIT', raising=False)
    with patch.object(pr, 'HTTPSConnection', Connection):
        with pytest.raises(OSError, match='down'):
            pr.api('api.github.com', '/x')
    monkeypatch.setenv('AX_NETWORK_WAIT', '1')
    with patch.object(pr, 'HTTPSConnection', Connection), \
         patch.object(pr, 'reachable', return_value=True):
        with pytest.raises(OSError, match='down'):
            pr.api('api.github.com', '/x')


def test_sonar_rejects_invalid_coverage_and_foreign_components():
    values = {'new_lines_to_cover': '1', 'new_conditions_to_cover': '0',
              'new_uncovered_lines': '0', 'new_uncovered_conditions': '0',
              'new_coverage': 5}
    assert pr.sonar_coverage(values) is None
    with pytest.raises(ValueError, match='Unexpected Sonar PR'):
        pr._sonar_measures(lambda *args, **kwargs: {'component': {
            'key': 'other', 'pullRequest': '1', 'measures': []}}, 'project', 1)
    with patch.object(pr, 'api', side_effect=RuntimeError('broken')):
        result = pr._sonar_criteria('project', 1, 'a' * 40, 100)
    assert result
    assert all(value['state'] == 'unknown' for value in result.values())


def test_pr_readiness_main_returns_offline_exit_code(monkeypatch, capsys):
    from popot_agents import pr_readiness as pr

    monkeypatch.setattr(sys, 'argv', ['pr_readiness', 'team/repo', '1',
                                      '--coverage-scope', 'patch'])
    with patch.object(pr, 'readiness', side_effect=pr.OfflineRead('github_api')):
        assert pr.main() == 3
    assert json.loads(capsys.readouterr().out) == {'offline': 'github_api'}
