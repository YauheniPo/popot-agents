"""Role-selected Git checks run through the real Pi bridge and workspace."""
import json
import os
from pathlib import Path
import subprocess

import pytest

from popot_agents import runtime_config, tools
from popot_agents.orchestrator.main import load_agents, load_roles

ROOT = Path(__file__).resolve().parents[1]


def test_engineers_opt_in_and_roles_cannot_grant_tools_by_selecting_checks(tmp_path):
    agents = load_agents(str(ROOT / 'config/agents.json'))
    roles = load_roles(ROOT / 'config/roles', agents)
    for name in ('backend_engineer', 'frontend_engineer'):
        assert roles[name]['git_checks'][0] == 'popot'
    assert not roles['planner'].get('git_checks')
    path = tmp_path / 'roles.json'
    role = {'agent': 'ollama_cloud', 'instructions': 'Check', 'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'},
            'tools': ['bash'], 'git_checks': ['popot']}
    path.write_text(json.dumps({'tester': role}))
    with pytest.raises(ValueError, match='run_checks'):
        load_roles(path, agents)
    role['tools'].append('run_checks')
    for invalid in ('popot', ['unknown'], ['popot', 'popot'], [False]):
        path.write_text(json.dumps({'tester': {**role, 'git_checks': invalid}}))
        with pytest.raises(ValueError, match='git_checks'):
            load_roles(path, agents)
    path.write_text(json.dumps({'tester': {**role, 'git_checks': []}}))
    assert not load_roles(path, agents)['tester']['git_checks']


def git(repo, *args):
    return subprocess.check_output(['git', *args], cwd=repo, text=True).strip()


@pytest.fixture
def repo():
    directory = tools.WORKSPACE_ROOT / 'repo'
    directory.mkdir()
    git(directory, 'init', '-q')
    git(directory, 'config', 'user.name', 'Test')
    git(directory, 'config', 'user.email', 'test@example.invalid')
    (directory / 'scripts').mkdir()
    (directory / 'popot_agents').mkdir()
    (directory / 'popot_agents/__init__.py').touch()
    (directory / 'scripts/check.sh').write_text(
        'echo "$1" >> ../checks.log\n'
        'if test -f ../bad; then echo "fix this failure"; exit 2; fi\n'
        'echo "2 passed"\n')
    git(directory, 'add', '.')
    git(directory, 'commit', '-qm', 'base')
    return directory


def run_pi(*commands, profiles=('popot',), journal=False, state=None):
    from tests.test_agent_reliability import AgentReliabilityTests

    helper = AgentReliabilityTests()
    replies = [{'tool_calls': [{'id': f'git{i}', 'type': 'function', 'function': {
        'name': 'bash' if isinstance(command, str) else 'run_checks',
        'arguments': json.dumps({'directory': 'repo', 'command': command})}}]}
        for i, command in enumerate(commands)]
    role = {'tools': ['bash', 'run_checks'], 'git_checks': list(profiles),
            'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
    _, state, bodies = helper.run_sequence([*replies, helper.result()], role=role, state=state,
        env={'PATH': os.environ['PATH']}, run_context={'publication_journal': journal})
    return state, [m['content'] for m in bodies[-1]['messages'] if m['role'] == 'tool']


def test_pi_reports_pre_commit_failure_then_allows_a_fixed_commit(repo):
    (repo.parent / 'bad').touch()
    (repo / 'feature').write_text('change')
    git(repo, 'add', 'feature')
    _, results = run_pi('git commit -m wrong', 'rm ../bad', 'git commit -m fixed')
    assert 'fix this failure' in results[0] and 'before_commit' in results[0]
    assert git(repo, 'log', '--format=%s') == 'fixed\nbase'
    assert (repo.parent / 'checks.log').read_text().splitlines() == ['--fast', '--fast']


@pytest.fixture
def local_checks(repo, monkeypatch):
    # Exercise the same commands without requiring an installed PostgreSQL server.
    path = repo.parent / 'git_checks.json'
    profiles = json.loads(runtime_config.GIT_CHECKS_PATH.read_text())
    del profiles['popot']['before_push']['postgres']
    path.write_text(json.dumps(profiles))
    monkeypatch.setattr(runtime_config, 'GIT_CHECKS_PATH', path)
    return path


def test_failed_full_check_never_claims_publication(repo, monkeypatch, local_checks):
    from popot_agents.worker import publication_journal as journal

    (repo.parent / 'bad').touch()
    git(repo, 'remote', 'add', 'origin', 'https://github.com/example/project.git')
    monkeypatch.setattr(journal, '_remote_head', lambda *args: None)
    monkeypatch.setattr(journal, 'journal', lambda *args, **kwargs: pytest.fail('unexpected claim'))
    _, results = run_pi('git push origin HEAD:feature', journal=True)
    assert 'before_push' in results[0] and 'fix this failure' in results[0]
    assert (repo.parent / 'checks.log').read_text() == '--full\n'


def test_push_reuses_same_clean_check_but_rechecks_new_revision(repo, local_checks, monkeypatch):
    from popot_agents.worker import publication_journal as journal

    remote = repo.parent / 'remote.git'
    git(repo, 'init', '--bare', '-q', str(remote))
    git(repo, 'remote', 'add', 'origin', str(remote))
    claims = []

    def authorize(operation, method='claim', **kwargs):
        claims.append((method, operation['sha']))
        return 'execute' if method == 'claim' else 'confirmed'

    monkeypatch.setattr(journal, 'journal', authorize)
    prior = git(repo, 'rev-parse', 'HEAD')
    push = 'git push origin HEAD:feature'
    run_pi(['bash', 'scripts/check.sh', '--full'], push, 'git commit --allow-empty -m next', push, journal=True)
    head = git(repo, 'rev-parse', 'HEAD')
    assert head != prior and git(remote, 'rev-parse', 'refs/heads/feature') == head
    assert claims == [('claim', prior), ('confirm', prior), ('claim', head), ('confirm', head)]
    assert (repo.parent / 'checks.log').read_text().splitlines() == ['--full', '--fast', '--full']


def test_unresolved_failure_is_not_reported_as_completed(repo):
    (repo.parent / 'bad').touch()
    state, _ = run_pi('git commit --allow-empty -m invalid')
    assert state['outcome']['status'] == 'partial'
    assert state['outcome']['reason'] == 'git_check_failed'
    assert 'before_commit' in state['outcome']['remaining_work'][0]
    assert git(repo, 'log', '--format=%s') == 'base'


def test_disabled_and_read_only_commands_do_not_start_checks(repo):
    run_pi('git status', 'echo "git commit"')
    run_pi('git commit --allow-empty -m allowed', profiles=())
    assert git(repo, 'log', '-1', '--format=%s') == 'allowed'
    assert not (repo.parent / 'checks.log').exists()


def test_locked_npm_setup_runs_without_lifecycle_scripts_only_when_missing(repo):
    (repo / 'local-dep').mkdir()
    (repo / 'local-dep/package.json').write_text('{"name":"local-dep","version":"1.0.0"}')
    (repo / 'package.json').write_text(json.dumps({
        'dependencies': {'local-dep': 'file:local-dep'},
        'name': 'demo', 'version': '1.0.0', 'scripts': {
            'postinstall': 'touch unsafe', 'lint': 'test -f node_modules/.package-lock.json'}}))
    (repo / 'package-lock.json').write_text(json.dumps({
        'name': 'demo', 'version': '1.0.0', 'lockfileVersion': 3,
        'packages': {'': {'name': 'demo', 'version': '1.0.0', 'dependencies': {'local-dep': 'file:local-dep'}},
                     'local-dep': {'version': '1.0.0'},
                     'node_modules/local-dep': {'resolved': 'local-dep', 'link': True}}}))
    (repo / '.gitignore').write_text('node_modules/\n')
    git(repo, 'add', '.')
    run_pi('git commit -m checked', profiles=('npm',))
    assert git(repo, 'log', '-1', '--format=%s') == 'checked'
    assert not (repo / 'unsafe').exists()
    assert (repo / 'node_modules/.package-lock.json').exists()


def test_repair_sees_configured_checks_before_first_model_request(repo, monkeypatch):
    from popot_agents.worker import pi_session
    from tests.test_agent_reliability import AgentReliabilityTests

    sha = git(repo, 'rev-parse', 'HEAD')
    checkout = {'directory': 'repo', 'repository': 'example/project', 'pull_request': 9,
                'pr_head_at_setup': sha, 'local_head_at_setup': sha}
    monkeypatch.setattr(pi_session, 'prepare_pr_checkout', lambda *args: checkout.copy())
    role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash', 'run_checks'],
            'git_checks': ['popot'], 'permissions': {'shell': True, 'workspace': 'persistent', 'internet': True}}
    context = {'authorization': ['Fix checks on https://github.com/example/project/pull/9'],
               'pr_requirements': {'repository': 'example/project', 'pullRequest': 9, 'repair': True,
                                   'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': True}}
    helper = AgentReliabilityTests()
    _, _, bodies = helper.run_sequence([helper.result()], role=role, run_context=context)
    messages = str(bodies[0]['messages'])
    assert 'before_commit' in messages and 'before_push' in messages
    assert not (repo.parent / 'checks.log').exists()


def test_dirty_checkout_never_reuses_previous_check(repo, local_checks, monkeypatch):
    from popot_agents.worker import publication_journal as journal

    git(repo, 'remote', 'add', 'origin', 'https://github.com/example/project.git')
    monkeypatch.setattr(journal, '_remote_head', lambda *args: None)
    monkeypatch.setattr(journal, 'journal', lambda *args, **kwargs: pytest.fail('unexpected claim'))
    state, outputs = run_pi(['bash', 'scripts/check.sh', '--full'], 'touch untracked',
                            'git push origin HEAD:feature', journal=True)
    assert 'clean checkout' in outputs[-1]
    assert state['outcome']['reason'] == 'git_check_failed'


def test_custom_profile_with_literal_argv_and_staged_files(repo, local_checks):
    profiles = {'custom': {'files': ['feature'], 'before_commit': {
        'command': ['python3', '-c', 'import sys; print(sys.argv[1]); sys.exit(1)', 'literal ; no shell']}}}
    local_checks.write_text(json.dumps(profiles))
    (repo / 'feature').touch()
    git(repo, 'add', 'feature')
    _, outputs = run_pi('git commit -m forbidden', profiles=('custom',))
    assert 'literal ; no shell' in outputs[-1]
    assert git(repo, 'log', '-1', '--format=%s') == 'base'


@pytest.mark.parametrize('bad_options', [
    {'command': 'make check'}, {'command': []}, {'command': ['make'], 'postgres': 'false'},
    {'command': ['make'], 'env': {}},
])
def test_bad_commands_rejected_at_config_load(local_checks, bad_options):
    local_checks.write_text(json.dumps({'demo': {'files': ['Makefile'], 'before_commit': bad_options}}))
    with pytest.raises(ValueError, match='git_checks command'):
        runtime_config.load_git_checks(['demo'])


@pytest.mark.parametrize('marker', ['../outside', '/tmp/project', ''])
def test_profile_paths_must_stay_inside_repo(local_checks, marker):
    local_checks.write_text(json.dumps({'demo': {'files': [marker], 'before_push': {'command': ['make']}}}))
    with pytest.raises(ValueError, match='git_checks files'):
        runtime_config.load_git_checks(['demo'])


def test_selects_first_matching_profile_for_each_event(repo, local_checks):
    from popot_agents.worker.git_checks import GitChecks

    (repo / 'package.json').write_text('{"scripts":{"lint":"eslint ."}}')
    checks = GitChecks({'git_checks': ['npm', 'popot']})
    plan = checks.describe('repo')
    assert plan['before_commit']['profile'] == 'npm'
    assert plan['before_push']['profile'] == 'popot'
    assert GitChecks({'git_checks': ['go']}).describe('repo') == {}


def test_pending_failure_survives_resume_until_corrected(repo):
    (repo.parent / 'bad').touch()
    state, _ = run_pi('git commit --allow-empty -m invalid')
    resumed, _ = run_pi(state=state)
    assert resumed['outcome']['reason'] == 'git_check_failed'
    fixed, _ = run_pi('rm ../bad', 'git commit --allow-empty -m fixed', state=resumed)
    assert fixed['outcome']['status'] == 'completed'
    assert git(repo, 'log', '-1', '--format=%s') == 'fixed'


def test_push_stops_if_check_changes_clean_checkout_without_journal(repo, local_checks):
    remote = repo.parent / 'remote.git'
    git(repo, 'init', '--bare', '-q', str(remote))
    git(repo, 'remote', 'add', 'origin', str(remote))
    local_checks.write_text(json.dumps({'build': {'files': ['scripts/check.sh'],
                                                 'before_push': {'command': ['touch', 'generated']}}}))
    state, results = run_pi('git push origin HEAD:feature', profiles=('build',))
    assert 'Checkout changed during checks' in results[-1]
    assert state['outcome']['reason'] == 'git_check_failed'
    assert (repo / 'generated').exists()
    assert not git(remote, 'branch', '--list')


def test_only_literal_checkout_and_one_commit_are_checked(repo):
    (repo.parent / 'bad').touch()
    _, results = run_pi('git -C . commit --allow-empty -m path',
                        'echo prepare && git commit --allow-empty -m wrapper',
                        'git commit --allow-empty -m one && git commit --allow-empty -m two',
                        'cd scripts && git add check.sh && git -c user.name=Tester commit --allow-empty -m verified')
    assert 'Use directory' in results[0]
    assert 'Run Git separately' in results[1]
    assert 'one git commit' in results[2]
    assert 'fix this failure' in results[3]
    assert git(repo, 'log', '--format=%s') == 'base'
    assert (repo.parent / 'checks.log').read_text() == '--fast\n'


def test_invalid_manifest_is_reported_at_checkout_and_prevents_commit(repo):
    from popot_agents.worker.git_checks import GitChecks

    manifest = repo / 'package.json'
    checks = GitChecks({'git_checks': ['npm']})
    assert not GitChecks({}).describe('repo')
    for contents in ('invalid json', ' ' * 1_000_001):
        manifest.write_text(contents)
        assert 'error' in checks.describe('repo')['before_commit']
    manifest.unlink()
    outside = repo.parent / 'other.json'
    outside.write_text('{}')
    manifest.symlink_to(outside)
    _, results = run_pi('git commit --allow-empty -m rejected', profiles=('npm',))
    assert 'inside the checkout' in results[0]
    assert git(repo, 'log', '--format=%s') == 'base'


def test_unmatched_project_does_not_run_an_unrelated_check(repo):
    state, _ = run_pi('git commit --allow-empty -m ok', profiles=('go',))
    assert state['outcome']['status'] == 'completed'
    assert git(repo, 'log', '-1', '--format=%s') == 'ok'
    assert not (repo.parent / 'checks.log').exists()


def test_bad_directory_or_exhausted_budget_never_starts_git_checks(repo):
    from types import SimpleNamespace
    from popot_agents.worker.git_checks import GitChecks

    checks = GitChecks({'git_checks': ['popot']})
    session = SimpleNamespace(tool_seconds=lambda: 0)
    for path, error in [('missing', 'does not exist'), ('.', 'Git checkout'), ('repo', 'Time reserved')]:
        call = SimpleNamespace(call_id='operation', arguments={'command': 'git commit -m test', 'directory': path})
        with pytest.raises(tools.ToolInputError, match=error):
            checks.before_shell(session, call)
    assert not (repo.parent / 'checks.log').exists()
