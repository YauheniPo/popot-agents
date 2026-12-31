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
        assert roles[name]['git_checks'][:2] == ['popot_adaptive', 'popot']
    assert not roles['planner'].get('git_checks')
    path = tmp_path / 'roles.json'
    role = {'agent': 'ollama_cloud', 'instructions': 'Check', 'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'},
            'tools': ['bash'], 'git_checks': ['popot']}
    path.write_text(json.dumps({'tester': role}))
    with pytest.raises(ValueError, match='run_checks'):
        load_roles(path, agents)
    role['tools'].append('run_checks')
    path.write_text(json.dumps({'tester': {**role, 'project_diagnostics': 'yes'}}))
    with pytest.raises(ValueError, match='project_diagnostics'):
        load_roles(path, agents)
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
    assert 'fix this failure' in results[0]
    assert 'before_commit' in results[0]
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
    assert 'before_push' in results[0]
    assert 'fix this failure' in results[0]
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
    assert head != prior
    assert git(remote, 'rev-parse', 'refs/heads/feature') == head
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


def test_repair_sees_configured_checks_after_requesting_assigned_checkout(repo, monkeypatch):
    from popot_agents.worker import pi_session
    from tests.test_agent_reliability import AgentReliabilityTests

    (repo / 'pyproject.toml').touch()
    (repo / 'pip.py').write_text('open("executed", "w").close()')
    (repo / 'package.json').write_text('{"scripts":{"postinstall":"touch executed"}}')
    (repo / 'package-lock.json').write_text('{}')
    (repo / 'node_modules').mkdir(exist_ok=True)
    (repo / '.devcontainer.json').write_text('{"postCreateCommand":"touch executed"}')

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
    from tests.test_async_delegation import call
    clone = call('git_clone', {'assigned_pr': True}, 'checkout')
    _, _, bodies = helper.run_sequence([clone, helper.result()], role=role, run_context=context)
    assert 'git_checks' not in {tool['function']['name'] for tool in bodies[0]['tools']}
    assert 'before_push' not in str(bodies[0]['messages'])
    messages = str(bodies[1]['messages'])
    assert 'before_commit' in messages
    assert 'before_push' in messages
    assert 'pip_check' in messages
    assert 'package-lock.json' in messages
    assert '.devcontainer.json' in messages
    assert 'node_modules' in messages
    assert 'npm_ls' in messages
    role['project_diagnostics'] = False
    _, _, disabled = helper.run_sequence([clone, helper.result()], role=role, run_context=context)
    assert 'pip_check' not in str(disabled[1]['messages'])
    assert 'before_push' in str(disabled[1]['messages'])
    assert 'postCreateCommand' not in messages
    assert not (repo / 'executed').exists()
    assert not (repo.parent / 'checks.log').exists()


def test_pi_clone_reports_environment_without_running_project_commands(repo):
    from tests.test_agent_reliability import AgentReliabilityTests

    url = 'https://github.com/example/project.git'
    git(repo, 'remote', 'add', 'origin', url)
    (repo / 'go.mod').touch()
    role = {'tools': ['git_clone', 'bash', 'run_checks'], 'git_checks': ['popot'],
            'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
    clone = {'tool_calls': [{'id': 'clone', 'type': 'function', 'function': {
        'name': 'git_clone', 'arguments': json.dumps({'directory': 'repo', 'url': url})}}]}
    helper = AgentReliabilityTests()
    _, _, bodies = helper.run_sequence([clone, helper.result()], role=role)
    output, = [m['content'] for m in bodies[-1]['messages'] if m['role'] == 'tool']
    assert 'reused checkout' in output
    assert 'go.mod' in output
    assert 'before_commit' in output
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


def test_opt_in_testmon_only_reruns_affected_python_tests(repo):
    pytest.importorskip('testmon')
    (repo / 'pytest.ini').write_text('[pytest]\n')
    (repo / '.gitignore').write_text('.testmondata*\n')
    for module in ('alpha', 'beta'):
        (repo / f'{module}.py').write_text('def value(): return 1\n')
        (repo / f'test_{module}.py').write_text(
            f'from {module} import value\n'
            'def test_value():\n'
            '    with open("../ran", "a") as out:\n'
            f'        out.write("{module}\\n")\n'
            '    assert value() > 0\n')
    git(repo, 'add', '.')
    run_pi('git commit -m initial', profiles=('pytest_affected',))
    log = repo.parent / 'ran'
    assert sorted(log.read_text().splitlines()) == ['alpha', 'beta']
    log.write_text('')
    (repo / 'alpha.py').write_text('def value(): return -42\n')
    state, _ = run_pi('git commit -am broken', profiles=('pytest_affected',))
    assert state['outcome']['reason'] == 'git_check_failed'
    assert log.read_text().splitlines() == ['alpha']
    assert git(repo, 'log', '-1', '--format=%s') == 'initial'


def test_adaptive_checks_use_one_full_run_to_select_tests_and_fall_back_on_incompatible_cache(repo):
    pytest.importorskip('testmon')
    import shutil

    shutil.copy(ROOT / 'scripts/testmon_cache.py', repo / 'scripts/testmon_cache.py')
    (repo / 'scripts/__init__.py').touch()
    (repo / 'scripts/check.sh').write_text(
        'set -eu\n'
        'mode=$1\n'
        'if [[ $mode == --adaptive ]]; then mode=$(python3 -m scripts.testmon_cache); fi\n'
        'echo "$mode" >> ../checks.log\n'
        'if [[ $mode == --affected ]]; then TESTMON_DATAFILE=.testmondata.ax python3 -m pytest -q --testmon; fi\n')
    (repo / '.gitignore').write_text('.testmondata*\n.coverage\n__pycache__/\n')
    for name in ('alpha', 'beta'):
        (repo / f'{name}.py').write_text('def value(x):\n    if x:\n        return 2\n    return 0\n')
        (repo / f'test_{name}.py').write_text(
            f'import {name}\n'
            'def test_value():\n'
            f'    with open("../ran", "a") as out: out.write("{name}\\n")\n'
            f'    assert {name}.value(True) > 0\n')
    git(repo, 'add', '.')
    run_pi('git commit -m initial', profiles=('popot_adaptive',))
    checks = repo.parent / 'checks.log'
    assert checks.read_text().splitlines() == ['--fast']
    subprocess.run(['python3', '-m', 'coverage', 'run', '--branch', '-m', 'pytest', '-q',
                    '-p', 'scripts.testmon_cache'], cwd=repo, check=True)
    import coverage
    data = coverage.CoverageData(basename=str(repo / '.coverage'))
    data.read()
    assert data.has_arcs()
    assert (2, 3) in data.arcs(str(repo / 'alpha.py'))
    log = repo.parent / 'ran'
    assert sorted(log.read_text().splitlines()) == ['alpha', 'beta']
    log.write_text('')
    (repo / 'alpha.py').write_text('def value(x): return -1\n')
    state, _ = run_pi('git commit -am broken', profiles=('popot_adaptive',))
    assert checks.read_text().splitlines() == ['--fast', '--affected']
    assert state['outcome']['reason'] == 'git_check_failed'
    assert log.read_text().splitlines() == ['alpha']
    (repo / 'pyproject.toml').write_text('[tool.pytest.ini_options]\n')
    run_pi('git commit --allow-empty -m changed', profiles=('popot_adaptive',))
    assert checks.read_text().splitlines()[-1] == '--fast'
    (repo / '.testmondata.ax').write_bytes(b'bad cache')
    run_pi('git commit --allow-empty -m corrupt', profiles=('popot_adaptive',))
    assert checks.read_text().splitlines()[-1] == '--fast'


def test_optional_index_creation_failure_does_not_fail_the_suite(monkeypatch, capsys):
    from unittest.mock import Mock
    from scripts import testmon_cache

    monkeypatch.delenv('TESTMON_DATAFILE', raising=False)
    monkeypatch.setitem(testmon_cache._reports, 'test_example', {})
    monkeypatch.setattr(testmon_cache.tempfile, 'TemporaryDirectory', Mock(side_effect=OSError('no space')))
    testmon_cache.pytest_sessionfinish(None, 0)
    assert 'testmon cache unavailable: OSError: no space' in capsys.readouterr().err
    assert 'TESTMON_DATAFILE' not in os.environ


def test_ax_restores_a_successful_full_index_only_for_the_same_repository(repo, monkeypatch, tmp_path, request):
    from contextlib import closing
    import shutil
    import time
    from types import SimpleNamespace
    from unittest.mock import patch

    from ax_local.api.delegation import DelegationService, start_a2a_server
    from popot_agents.worker.git_checks import GitChecks

    pytest.importorskip('testmon')
    profiles = json.loads(runtime_config.GIT_CHECKS_PATH.read_text())
    del profiles['popot_adaptive']['before_push']['postgres']
    settings = tmp_path / 'profiles.json'
    settings.write_text(json.dumps(profiles))
    monkeypatch.setattr(runtime_config, 'GIT_CHECKS_PATH', settings)
    role = {'_ax_role': 'backend_engineer', 'agent': 'test', 'instructions': 'Check',
            'tools': ['bash', 'run_checks'], 'git_checks': ['popot_adaptive']}
    service = DelegationService({'backend_engineer': role}, {'max_depth': 1, 'max_calls_per_turn': 2},
                                {'test': object()}, None, 'http://127.0.0.1')
    shutil.copy(ROOT / 'scripts/testmon_cache.py', repo / 'scripts/testmon_cache.py')
    (repo / 'scripts/__init__.py').touch()
    (repo / '.gitignore').write_text('.testmondata*\n.coverage\n__pycache__/\n')
    (repo / 'test_example.py').write_text('def test_example(): assert True\n')
    (repo / 'scripts/check.sh').write_text(
        'set -eu\nif [[ $1 == --full ]]; then\n'
        '  python3 -m coverage run --branch -m pytest -p scripts.testmon_cache -q\n'
        'else python3 -m scripts.testmon_cache >> ../checks.log; fi\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'sample')
    git(repo, 'remote', 'add', 'origin', 'https://github.com/example/project.git')

    def check(sid, repository, directory, push=False):
        env = service.worker_environment(sid, role)
        session = SimpleNamespace(allowed=role['tools'], tool_seconds=lambda: 30, check_cache={},
                                  tool_evidence=[], requirements={'repository': repository})
        session.record_receipt = session.tool_evidence.append
        meta = {'run_id': sid * 2, 'pr_requirements': session.requirements}
        with service.workflow(sid, time.monotonic()+30, max_turns=2, metadata=meta), \
                service.turn(sid, 30), patch.dict(os.environ, env):
            if push:
                GitChecks(role).before_push(session, 'push', directory, git(directory, 'rev-parse', 'HEAD'))
            else:
                GitChecks(role).before_shell(session, SimpleNamespace(call_id='commit',
                    arguments={'directory': directory.name, 'command': 'git commit -m check'}))

    with closing(service):
        server = start_a2a_server(service, '127.0.0.1', 0)
        request.addfinalizer(server.server_close)
        check('a' * 16, 'example/project', repo, push=True)
        other = repo.parent / 'other'
        git(repo, 'clone', '-q', str(repo), str(other))
        git(other, 'remote', 'set-url', 'origin', 'https://github.com/example/other.git')
        check('b' * 16, 'example/other', other)
        git(other, 'remote', 'set-url', 'origin', 'https://github.com/example/project.git')
        check('c' * 16, 'example/project', other)
        assert (repo.parent / 'checks.log').read_text().splitlines() == ['--fast', '--affected']
        assert git(other, 'status', '--porcelain') == ''
