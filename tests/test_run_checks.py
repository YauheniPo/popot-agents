"""Check receipts must describe failures, preserve logs and isolate test databases."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from popot_agents import tools

def run(command, **options):
    return json.loads(tools.execute_tool('run_checks', {
        'directory': 'repo', 'command': command, **options}, ['run_checks'], timeout_seconds=15))


@pytest.fixture(autouse=True)
def repo(tool_workspace):
    (tools.WORKSPACE_ROOT / 'repo').mkdir()


def test_absolute_checkout_matches_relative_directory():
    checkout = tools.WORKSPACE_ROOT / 'repo'
    command = [sys.executable, '-c', 'from pathlib import Path; print(Path.cwd())']
    result = run(command, directory=str(checkout))
    assert result['exit_code'] == 0
    assert str(checkout.resolve()) in (tools.WORKSPACE_ROOT / result['output_path']).read_text()


def test_failed_check_keeps_exit_code_and_log_without_role_credentials(monkeypatch):
    monkeypatch.setenv('SONAR_TOKEN', 'must-not-reach-tests')
    monkeypatch.setenv('HARNESS_TOOL_ENV_NAMES_JSON', '["SONAR_TOKEN"]')
    subprocess.run(['git', 'init', '-q', str(tools.WORKSPACE_ROOT / 'repo')], check=True)
    result = run([sys.executable, '-c',
        'import os,sys; print(os.getenv("SONAR_TOKEN", "clean")); print("2 passed, 1 skipped"); sys.exit(3)'])
    assert result['exit_code'] == 3
    assert result['timed_out'] is False
    assert result['summary'] == '2 passed, 1 skipped'
    assert result['revision'] is None
    log = (tools.WORKSPACE_ROOT / result['output_path']).read_text()
    assert 'clean' in log
    assert 'must-not-reach-tests' not in log


def test_timeout_stops_descendants_before_returning():
    marker = tools.WORKSPACE_ROOT / 'repo' / 'late'
    child = "import time; from pathlib import Path; time.sleep(1); Path('late').touch()"
    script = f'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c",{child!r}]); time.sleep(10)'
    result = json.loads(tools.execute_tool('run_checks', {
        'directory': 'repo', 'command': [sys.executable, '-c', script]}, ['run_checks'], timeout_seconds=.3))
    assert result['timed_out'] is True
    time.sleep(1.1)
    assert not marker.exists()


def test_check_timeout_is_capped_by_the_remaining_turn():
    schema = tools.TOOL_SCHEMAS['run_checks']['function']['parameters']['properties']
    assert schema['timeout_ms']['minimum'] == 1
    result = json.loads(tools.execute_tool('run_checks', {
        'directory': 'repo', 'command': [sys.executable, '-c', 'import time; time.sleep(2)'],
        'timeout_ms': 900000}, ['run_checks'], timeout_seconds=.3))
    assert result['timed_out'] is True


def test_check_can_request_a_shorter_timeout():
    result = run([sys.executable, '-c', 'import time; time.sleep(2)'], timeout_ms=300)
    assert result['timed_out'] is True


@pytest.mark.parametrize('arguments', [
    {'directory': '../escape', 'command': ['true']},
    {'directory': 'repo', 'command': 'true'},
    {'directory': 'repo', 'command': ['true'], 'postgres': 'yes'},
    {'directory': 'repo', 'command': ['true'], 'timeout_ms': False},
    {'directory': 'repo', 'command': ['true'], 'timeout_ms': -1},
])
def test_invalid_checks_do_not_execute(arguments):
    with pytest.raises(tools.ToolInputError):
        tools.execute_tool('run_checks', arguments, ['run_checks'])


def test_run_checks_still_requires_role_permission():
    with pytest.raises(ValueError, match='not allowed'):
        tools.execute_tool('run_checks', {'directory':'repo', 'command':['true']}, [])


def test_success_receipt_is_bound_to_clean_git_head():
    import subprocess
    directory = tools.WORKSPACE_ROOT / 'repo'
    subprocess.run(['git','init','-q',str(directory)],check=True)
    subprocess.run(['git','-C',str(directory),'-c','user.name=Test','-c','user.email=test@example.com',
                    'commit','-q','--allow-empty','-m','Initial'],check=True)
    result = run([sys.executable,'-c','print("1 passed")'])
    assert len(result['revision']) == 40
    assert result['revision_after'] == result['revision']
    assert result['dirty'] == result['dirty_after'] == 0


def test_full_suite_runs_before_commit_and_reuses_only_clean_results(tmp_path):
    from popot_agents.worker import checks

    directory = tools.WORKSPACE_ROOT / 'repo'
    subprocess.run(['git', 'init', '-q', str(directory)], check=True)
    test_file = directory / 'test_example.py'
    test_file.write_text('fixture')
    subprocess.run(['git', '-C', str(directory), 'add', '.'], check=True)
    commit = ['git', '-C', str(directory), '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
              'commit', '-qm', 'Checkpoint']
    subprocess.run(commit, check=True)
    script = tmp_path / 'pytest'
    script.write_text('#!/bin/sh\nprintf x >> ' + str(tmp_path / 'calls') + '\necho "1 passed"\n')
    script.chmod(0o700)
    arguments = {'directory': 'repo', 'command': [str(script), '-q']}
    test_file.write_text('uncommitted edit')
    edited = run(arguments['command'])
    assert edited['exit_code'] == 0
    assert edited['dirty'] == edited['dirty_after'] == 1
    assert 'cache_key' not in edited
    assert (tmp_path / 'calls').read_text() == 'x'
    subprocess.run(commit[:8] + ['-a'] + commit[8:], check=True)
    first = checks.run_checks(arguments, tools.WORKSPACE_ROOT, 5, cached=[edited])
    second = checks.run_checks(arguments, tools.WORKSPACE_ROOT, 5, cached=[first])
    assert first['exit_code'] == second['exit_code'] == 0
    assert second['reused'] is True
    assert second['output_path'] == first['output_path']
    assert (tmp_path / 'calls').read_text() == 'xx'
    fresh = checks.run_checks({**arguments, 'fresh': True}, tools.WORKSPACE_ROOT, 5, cached=[second])
    assert not fresh.get('reused')
    assert (tmp_path / 'calls').read_text() == 'xxx'
    test_file.write_text('next revision')
    subprocess.run(commit[:8] + ['-a'] + commit[8:], check=True)
    changed = checks.run_checks(arguments, tools.WORKSPACE_ROOT, 5, cached=[fresh])
    assert changed['revision'] != first['revision']
    assert not changed.get('reused')
    assert (tmp_path / 'calls').read_text() == 'xxxx'


def test_dependency_suite_reused_only_for_an_identical_clean_checkout(tmp_path, monkeypatch):
    from popot_agents.worker import checks
    from popot_agents.work_evidence import observe_tool_result
    from ax_local.api.delegation import _revision_observations
    directory = tools.WORKSPACE_ROOT / 'repo'
    subprocess.run(['git', 'init', '-q', str(directory)], check=True)
    (directory / 'test_example.py').write_text('fixture')
    subprocess.run(['git', '-C', str(directory), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(directory), '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                    'commit', '-qm', 'Fixture'], check=True)
    clone = tools.WORKSPACE_ROOT / 'copy'
    subprocess.run(['git','clone','-q',str(directory),str(clone)], check=True)
    script = tmp_path / 'pytest'
    script.write_text('#!/bin/sh\nprintf x >> ' + str(tmp_path / 'count') + '\necho "1 passed"\n')
    script.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path) + ':' + os.environ['PATH'])
    args = {'directory':'repo', 'command':['pytest','-q']}
    first = checks.run_checks(args, tools.WORKSPACE_ROOT, 10)
    receipt = observe_tool_result('run_checks', args, json.dumps(first), 'suite')
    saved = {'sessionId':'a'*16, 'roleConfig':{'_ax_delegation':{'run_id':'r'},
             '_work_evidence':[{**receipt,'runId':'r'}]}}
    cached = _revision_observations(saved)
    def repeat(**options):
        return checks.run_checks({**args, 'directory':'copy', **options}, tools.WORKSPACE_ROOT, 10, cached=cached)
    result = repeat()
    assert result['reused']
    assert result['sourceSessionId'] == 'a'*16
    assert 'output_path' not in result
    assert result['executed'] is False
    assert observe_tool_result('run_checks', args, json.dumps(result), 'copy') is None
    assert not repeat(fresh=True).get('reused')
    assert not repeat(command=['pytest','-v']).get('reused')
    (clone / 'test_example.py').write_text('changed')
    assert not repeat().get('reused')
    assert (tmp_path / 'count').read_text() == 'xxxx'


def test_partial_turn_reuses_only_its_last_uninvalidated_suite(tmp_path, monkeypatch):
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_harness_loops import tool_call

    repo = tools.WORKSPACE_ROOT / 'repo'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                    'commit', '--allow-empty', '-qm', 'Fixture'], check=True)
    script = tmp_path / 'pytest'
    script.write_text('#!/bin/sh\necho "1 passed"\n')
    script.chmod(0o700)
    helper = AgentReliabilityTests()
    state = {}
    monkeypatch.setattr(tools, '_readiness_request', lambda *_: (
        [sys.executable, '-c', """print('{"ready":true,"current":true}')"""], {}))

    def step(tag, after=None):
        call = tool_call(tag, 'run_checks', {'directory': 'repo', 'command': ['pytest', '-q']})
        calls = [call, after] if after else [call]
        _, _, bodies = helper.run_sequence([{'tool_calls': calls}, helper.result('partial', remaining=['Review'])],
            role={'tools': ['run_checks', 'bash', 'utc_time', 'pr_readiness'], 'permissions': {'shell': True, 'workspace': 'persistent'}},
            state=state, env={'PATH': str(tmp_path) + ':' + os.environ['PATH']},
            run_context={'run_id': 'r', 'session_id': 'a'*16})
        outputs = {m['tool_call_id']: m['content'] for m in bodies[-1]['messages'] if m.get('role') == 'tool'}
        if tag == 'second':
            assert json.loads(outputs['read'])['ready']
        return json.loads(outputs[tag])

    assert not step('first', tool_call('clock', 'utc_time', {})).get('reused')
    assert step('second', tool_call('read', 'pr_readiness', {
        'repository': 'team/repo', 'number': 7, 'sonar_project': '', 'minimum_coverage': 0,
        'coverage_scope': 'none'}))['reused']
    assert step('third', tool_call('shell', 'bash', {'command': 'pwd'}))['reused']
    assert not step('fourth').get('reused')


def test_reused_check_does_not_create_new_evidence():
    from popot_agents.work_evidence import observe_tool_result
    assert observe_tool_result('run_checks', {}, '{"reused":true}', 'same-check') is None
    assert observe_tool_result('run_checks', {}, '{"executed":false}', 'skipped-check') is None


@pytest.mark.parametrize('exit_code,timed_out,clean,dirty,expected', [
    (0,False,True,0,'passed'), (1,False,True,0,'failed'),
    (None,True,True,0,'unknown'), (0,False,False,0,'observed'),
    (0,False,True,1,'observed'),
])
def test_check_evidence_requires_unchanged_revision_and_success(exit_code,timed_out,clean,dirty,expected):
    from popot_agents.work_evidence import observe_tool_result
    sha = 'a' * 40
    data = {'revision':sha,'revision_after':sha if clean else 'b'*40,
            'dirty':dirty,'dirty_after':dirty,'exit_code':exit_code,'timed_out':timed_out,
            'summary':'2 passed, 1 skipped','output_path':'.tool-results/'+'c'*32+'.txt'}
    receipt = observe_tool_result('run_checks', {'command':['python','-m','pytest']},json.dumps(data),'check')
    assert receipt['status'] == expected
    assert receipt['kind'] == 'checks'
    if clean and not dirty:
        assert receipt['revision'] == sha
    else:
        assert 'revision' not in receipt



@pytest.mark.skipif(not all(shutil.which(name) for name in ('initdb', 'postgres', 'pg_isready')),
                    reason='requires worker PostgreSQL server binaries')
def test_parallel_postgres_checks_use_distinct_clusters_and_clean_up():
    script = ('import json,os,psycopg; '
              'c=psycopg.connect(); c.execute("CREATE TABLE independent (id int)"); '
              'print(json.dumps({"socket":os.environ["PGHOST"],"enabled":os.environ["AGENT_TEST_POSTGRES"]}))')
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _:run([sys.executable, '-c', script], postgres=True), range(2)))
    sockets = []
    for result in results:
        assert result['exit_code'] == 0, result
        log = (tools.WORKSPACE_ROOT / result['output_path']).read_text()
        receipt = json.loads(next(line for line in log.splitlines() if line.startswith('{"socket":')))
        assert receipt['enabled'] == '1'
        sockets.append(receipt['socket'])
        assert not Path(receipt['socket']).exists()
    assert sockets[0] != sockets[1]


@pytest.mark.skipif(not all(shutil.which(name) for name in ('initdb', 'postgres', 'pg_isready')),
                    reason='requires worker PostgreSQL server binaries')
@pytest.mark.parametrize('timeout', [False, True])
def test_postgres_cluster_is_removed_on_failure_or_timeout(timeout):
    command = [sys.executable, '-u', '-c',
               'import os,time,sys; print(os.environ["PGHOST"],flush=True); '
               + ('time.sleep(10)' if timeout else 'sys.exit(4)')]
    result = json.loads(tools.execute_tool('run_checks', {
        'directory':'repo','command':command,'postgres':True}, ['run_checks'], timeout_seconds=3))
    assert result['timed_out'] is timeout, result
    if not timeout:
        assert result['exit_code'] == 4
    socket = next(line for line in result['output_tail'].splitlines() if Path(line).name.startswith('pc-') and Path(line).is_absolute())
    assert not Path(socket).exists()


@pytest.mark.parametrize(('text', 'expected'), [
    ('# pass 3\n# fail 0', '# pass 3'), ('Ran 2 tests in 0.2s\n\nOK', 'OK'),
    ('2 errors', '2 errors'), ('ordinary output', None),
])
def test_runner_preserves_test_framework_summary(text, expected):
    from popot_agents.worker.checks import run_checks
    result = run_checks({'directory': 'repo', 'command': [sys.executable, '-c', 'print(' + repr(text) + ')']},
                        tools.WORKSPACE_ROOT, 5)
    assert result['summary'] == expected


def test_runner_validates_resolved_directory_before_running(monkeypatch, tmp_path):
    from popot_agents.worker import checks
    from unittest.mock import Mock
    resolve = Path.resolve
    outside = tmp_path / 'outside'
    outside.mkdir()
    checkout = tools.WORKSPACE_ROOT / 'repo'
    monkeypatch.setattr(Path, 'resolve', lambda path: outside if path == checkout else resolve(path))
    process = Mock()
    monkeypatch.setattr(checks.subprocess, 'Popen', process)
    with pytest.raises(ValueError, match='inside workspace'):
        checks.run_checks({'directory': 'repo', 'command': ['true']}, tools.WORKSPACE_ROOT, 5)
    process.assert_not_called()


@pytest.mark.parametrize('failure', [RuntimeError('database unavailable'), subprocess.TimeoutExpired('pg_isready', 1)])
def test_postgres_startup_failure_closes_owned_process(monkeypatch, failure):
    from popot_agents.worker import checks
    from unittest.mock import Mock
    server = Mock()
    server.poll.return_value = None
    monkeypatch.setattr(checks, '_start_postgres', Mock(return_value=server))
    monkeypatch.setattr(checks, '_wait_for_postgres', Mock(side_effect=failure))
    result = checks.run_checks({'directory': 'repo', 'command': ['true'], 'postgres': True},
                               tools.WORKSPACE_ROOT, 5)
    server.send_signal.assert_called_once_with(checks.signal.SIGINT)
    server.wait.assert_called_once()
    assert result['exit_code'] is None
    assert result['timed_out'] is isinstance(failure, subprocess.TimeoutExpired)


def test_runner_setup_and_shutdown_on_deadline(monkeypatch, tmp_path):
    from popot_agents.worker import checks
    from unittest.mock import Mock, patch
    command = ['true']
    server = Mock()
    server.poll.return_value = None
    server.wait.side_effect = [subprocess.TimeoutExpired('postgres', 3), 0]
    server.pid = 42
    check = Mock()
    check.pid = 43
    check.wait.side_effect = [subprocess.TimeoutExpired(command, 1), 0]
    with patch.object(checks, 'git_state', return_value=(None, None)), \
            patch.object(checks.shutil, 'which', return_value='initdb'), \
            patch.object(checks.subprocess, 'run', side_effect=[Mock(returncode=0), Mock(returncode=1),
                                                              Mock(returncode=0)]) as runs, \
            patch.object(checks.subprocess, 'Popen', side_effect=[server, check]), \
            patch.object(checks.os, 'killpg') as kill:
        result = checks.run_checks({'directory': 'repo', 'command': command, 'postgres': True},
                                   tools.WORKSPACE_ROOT, 5)
    assert result['timed_out']
    assert runs.call_count == 3
    assert {call.args[0] for call in kill.call_args_list} == {42, 43}
    missing = Mock()
    missing.poll.return_value = 2
    with pytest.raises(RuntimeError, match='failed to start'):
        checks._wait_for_postgres(missing, {}, lambda: 1)
    monkeypatch.setattr(checks.shutil, 'which', lambda _: None)
    result = checks.run_checks({'directory': 'repo', 'command': command, 'postgres': True}, tools.WORKSPACE_ROOT, 5)
    assert 'binaries unavailable' in result['error']
    result = checks.run_checks({'directory': 'repo', 'command': command}, tools.WORKSPACE_ROOT, -1)
    assert result['timed_out']


def test_runner_rejects_invalid_locations(tmp_path):
    from popot_agents.worker import checks
    for directory in ('../other', str(tmp_path), 'missing'):
        with pytest.raises(ValueError, match='workspace'):
            checks.run_checks({'directory': directory, 'command': []}, tools.WORKSPACE_ROOT, 5)
    (tools.WORKSPACE_ROOT / '.tool-results').symlink_to(tmp_path)
    with pytest.raises(ValueError, match='symlink'):
        checks.run_checks({'directory': 'repo', 'command': []}, tools.WORKSPACE_ROOT, 5)
    with pytest.raises(tools.ToolInputError, match='directory'):
        tools.execute_tool('run_checks', {'directory': 'missing', 'command': ['true']}, ['run_checks'])


def test_isolated_runner_entrypoint_reads_payload_and_interrupts(capsys, monkeypatch):
    import io
    import runpy
    import signal
    from unittest.mock import patch
    module = Path(tools.__file__).parent / 'worker/checks.py'
    monkeypatch.setenv('TOOL_WORKSPACE_ROOT', str(tools.WORKSPACE_ROOT))
    payload = {'timeout': 5,
               'arguments': {'directory': 'repo', 'command': [sys.executable, '-c', 'print("2 passed")']}}
    with patch('sys.stdin', io.StringIO(json.dumps(payload))), patch('signal.signal') as handler:
        runpy.run_path(str(module), run_name='__main__')
    report = json.loads(capsys.readouterr().out)
    assert report['summary'] == '2 passed'
    with pytest.raises(KeyboardInterrupt, match='interrupted'):
        handler.call_args.args[1](signal.SIGTERM, None)


@pytest.mark.parametrize('stuck', [False, True])
def test_launcher_stops_check_runner_after_transport_timeout(stuck):
    from unittest.mock import patch
    args = {'directory': 'repo', 'command': ['true']}
    with patch.object(tools.os, 'geteuid', return_value=0), patch.object(tools.subprocess, 'Popen') as launch:
        process = launch.return_value.__enter__.return_value
        process.communicate.side_effect = subprocess.TimeoutExpired('check', 5)
        if stuck:
            process.wait.side_effect = subprocess.TimeoutExpired('shutdown', 5)
        with pytest.raises(subprocess.TimeoutExpired):
            tools.execute_tool('run_checks', args, ['run_checks'])
        process.terminate.assert_called_once()
        assert process.kill.called == stuck
        assert launch.call_args.kwargs['user'] == 10001
        process.communicate.side_effect = None
        process.communicate.return_value = ('', 'runner exited')
        process.returncode = 1
        with pytest.raises(tools.ToolExecutionError, match='runner exited'):
            tools.execute_tool('run_checks', args, ['run_checks'])


def test_invalid_optional_receipt_fields_do_not_grant_check_evidence():
    from popot_agents.work_evidence import observe_tool_result
    receipt = observe_tool_result('run_checks', {}, '{"output_path":"invalid"}', 'call')
    assert receipt['status'] == 'observed'
    assert 'outputArtifact' not in receipt
    with pytest.raises(tools.ToolInputError, match='requires path'):
        tools.execute_tool('read_tool_output', {'path': '.tool-results/' + 'a' * 32 + '.txt', 'extra': True},
                           ['read_tool_output'])


def test_file_reader_offsets_past_a_character_and_end_of_file(monkeypatch, capsys):
    import io
    from popot_agents.worker import file_worker
    monkeypatch.setattr(file_worker, 'WORKSPACE_ROOT', tools.WORKSPACE_ROOT)
    (tools.WORKSPACE_ROOT / 'text').write_text('λabc')
    for offset, expected in ((1, 'ab'), (9, '')):
        monkeypatch.setattr(sys, 'argv', ['file_worker', 'read'])
        monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps({'path': 'text', 'offset': offset, 'limit': 2})))
        file_worker.main()
        assert capsys.readouterr().out.split('\n')[0] == expected


def test_run_checks_replaces_shared_cache_only_with_fresh_reports(monkeypatch):
    class Process:
        returncode = 0

        def __init__(self, report):
            self.stdout = json.dumps(report)
            self.payload = None

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def communicate(self, payload, timeout=None):
            self.payload = payload
            return self.stdout, ''

    cache = {'stale': {'cache_key': 'stale'}}
    fresh = {'cache_key': 'fresh', 'reused': False, 'exit_code': 0}
    cases = [
        (fresh, {'fresh': fresh}),
        ({'cache_key': 'ignored', 'reused': True, 'exit_code': 0}, {'fresh': fresh}),
        ({'reused': False, 'exit_code': 0}, {}),
    ]
    for report, expected in cases:
        process = Process(report)
        monkeypatch.setattr(tools.subprocess, 'Popen', lambda *args, _process=process, **kwargs: _process)
        result = json.loads(tools.execute_tool(
            'run_checks', {'directory': 'repo', 'command': ['true']}, ['run_checks'],
            timeout_seconds=5, check_cache=cache))
        assert result == report
        assert cache == expected

    cache['previous'] = {'cache_key': 'previous'}
    for stdout, message in [('{"exit_code":"0"}', 'exit_code'), ('{truncated', 'Invalid check runner JSON')]:
        process = Process({})
        process.stdout = stdout
        monkeypatch.setattr(tools.subprocess, 'Popen', lambda *args, _process=process, **kwargs: _process)
        with pytest.raises(tools.ToolExecutionError, match=message):
            tools.execute_tool('run_checks', {'directory': 'repo', 'command': ['true']},
                               ['run_checks'], check_cache=cache)
        assert 'previous' in cache


@pytest.mark.parametrize('command', [
    ['coverage', 'run', '-m'],
    ['coverage', 'run', '--bogus', '-m', 'pytest'],
])
def test_malformed_coverage_run_is_not_a_full_pytest_run(command):
    from popot_agents.worker.checks import full_pytest

    assert full_pytest(command) is False


def test_check_cache_key_needs_an_executable_that_still_exists(monkeypatch, tmp_path):
    from popot_agents.worker import checks

    assert checks._check_key(tmp_path, 'revision', ['definitely-not-a-real-binary'], {'PATH': ''}) is None
    monkeypatch.setattr(checks.shutil, 'which', lambda *args, **kwargs: str(tmp_path / 'vanished'))
    assert checks._check_key(tmp_path, 'revision', ['pytest'], {'PATH': str(tmp_path)}) is None
