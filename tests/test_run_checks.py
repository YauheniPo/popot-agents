"""Check receipts must describe failures, preserve logs and isolate test databases."""

import json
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


@pytest.mark.parametrize('arguments', [
    {'directory': '../escape', 'command': ['true']},
    {'directory': 'repo', 'command': 'true'},
    {'directory': 'repo', 'command': ['true'], 'postgres': 'yes'},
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
