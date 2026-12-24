"""Unprivileged check runner; each PostgreSQL check owns a temporary cluster."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid


def stop(process):
    if process is not None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def git_state(directory, env):
    def read(*args):
        result = subprocess.run(['git', '-C', str(directory), *args], env=env,
                                capture_output=True, text=True, timeout=3)
        return result.stdout.strip() if result.returncode == 0 else None
    revision = read('rev-parse', 'HEAD')
    status = read('status', '--porcelain', '--untracked-files=normal')
    return revision, None if status is None else len(status.splitlines())


def _start_postgres(env, output, remaining, temp_dir):
    """Start a temporary PostgreSQL instance for the check."""
    initdb = shutil.which('initdb')
    if not initdb:
        raise RuntimeError('PostgreSQL binaries unavailable; rebuild the worker image')
    cluster = str(Path(temp_dir) / 'data')
    subprocess.run([initdb, '-D', cluster, '-U', 'popot_checks', '-A', 'trust',
                    '--no-locale', '--encoding=UTF8'],
                   env=env, stdout=output, stderr=subprocess.STDOUT,
                   check=True, timeout=remaining())
    server = subprocess.Popen(['postgres', '-D', cluster, '-k', str(temp_dir), '-h', '',
                               '-c', 'fsync=off'], env=env, stdout=output,
                              stderr=subprocess.STDOUT, start_new_session=True)
    env.update(PGHOST=str(temp_dir), PGPORT='5432', PGUSER='popot_checks',
               PGDATABASE='postgres', AGENT_TEST_POSTGRES='1')
    return server


def _wait_for_postgres(server, env, remaining):
    while True:
        if server.poll() is not None:
            raise RuntimeError('Temporary PostgreSQL failed to start; inspect the check log')
        probe = subprocess.run(['pg_isready', '-q'], env=env, timeout=remaining())
        if probe.returncode == 0:
            break
        time.sleep(min(.05, remaining()))


def _check_directory(root, directory):
    directory_arg = Path(directory)
    if '..' in directory_arg.parts:
        raise ValueError('check directory must not escape the workspace')
    directory = (root / directory_arg).resolve()
    if not directory.is_relative_to(root) or not directory.is_dir():
        raise ValueError('check directory must be inside workspace')
    return directory


def full_pytest(command):
    """Recognize full pytest runs without guessing the behavior of shell scripts."""
    if not isinstance(command, (list, tuple)) or not command or not all(isinstance(part, str) for part in command):
        return False
    program, *args = command
    program = Path(program).name
    if re.fullmatch(r'python(?:3(?:\.\d+)?)?', program) and args[:1] == ['-m'] and len(args) > 1:
        program, *args = args[1:]
    if program == 'coverage' and args[:1] == ['run'] and '-m' in args:
        module = args.index('-m') + 1
        if module >= len(args) or any(not re.fullmatch(r'--branch|--(?:source|omit|include)=[^\s]+', arg)
                                      for arg in args[1:module - 1]):
            return False
        program, *args = args[module:]
    return program == 'pytest' and all(
        re.fullmatch(r'-[qvsx]+|-r[A-Za-z]+|--(?:disable-warnings|strict-markers|strict-config)|'
                     r'--(?:tb|maxfail|junitxml|cov|cov-report|durations|color)=[^\s]+', arg) for arg in args)


def _check_key(directory, revision, argv, env):
    executable = shutil.which(argv[0], path=env.get('PATH'))
    if not executable:
        return None
    try:
        info = Path(executable).stat()
    except OSError:
        return None
    material = [str(directory), revision, argv, env, executable, info.st_ino, info.st_mtime_ns, info.st_size]
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def _suite_key(directory, revision, argv, env):
    """Only share plain full-suite runs. Coverage and JUnit need local output files."""
    if not (directory / '.git').exists() or argv[0] not in {'python', 'python3', 'pytest'}:
        return None
    flags = argv[1:] if argv[0] == 'pytest' else argv[3:]
    if argv[0] != 'pytest' and argv[1:3] != ['-m', 'pytest']:
        return None
    if any(not re.fullmatch(r'-[qvsx]+|-r[A-Za-z]+', flag) for flag in flags):
        return None
    return hashlib.sha256(json.dumps([revision, argv, env, sys.version], sort_keys=True).encode()).hexdigest()


def _cached_full_check(cached, key, root, suite_key, revision):
    for report in cached:
        if (suite_key and report.get('suiteKey') == suite_key and report.get('sourceSessionId')
                and report.get('revision') == revision and report.get('source') == 'tool_result'
                and report.get('tool') == 'run_checks' and report.get('kind') == 'checks'
                and report.get('workingTreeClean') is True and report.get('status') == 'passed'
                and report.get('exitCode') == 0):
            return {'executed': False, 'reused': True, 'sourceSessionId': report['sourceSessionId'],
                    'revision': report['revision'], 'observedAt': report['observedAt'],
                    'summary': report['summary'], 'exit_code': 0, 'elapsed_seconds': 0,
                    'notice': 'Verified dependency result. Use fresh=true for independent execution.'}
        path = report.get('output_path')
        if (report.get('cache_key') == key and isinstance(path, str)
                and re.fullmatch(r'\.tool-results/[a-f0-9]{32}\.txt', path) and (root / path).is_file()):
            return {**report, 'reused': True, 'elapsed_seconds': 0}
    return None


def run_checks(arguments, root, timeout, *, cached=()):
    root = Path(root).resolve()
    started = time.monotonic()
    deadline = started + timeout
    directory = _check_directory(root, arguments['directory'])
    env = {key:value for key,value in os.environ.items() if key in {
        'PATH', 'LANG', 'LC_ALL', 'HOME', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'PLAYWRIGHT_BROWSERS_PATH'}}
    revision, dirty = git_state(directory, env)
    result = {'revision':revision, 'dirty':dirty, 'exit_code':None, 'timed_out':False}
    key = None
    if revision and dirty == 0 and not arguments.get('postgres') and full_pytest(arguments['command']):
        key = _check_key(directory, revision, arguments['command'], env)
        suite = _suite_key(directory, revision, arguments['command'], env)
        if key and not arguments.get('fresh') and (previous := _cached_full_check(cached, key, root, suite, revision)):
            return previous
    output_dir = root / '.tool-results'
    output_dir.mkdir(mode=0o700, exist_ok=True)
    if output_dir.is_symlink():
        raise ValueError('check output directory must not be a symlink')
    output_path = output_dir / (uuid.uuid4().hex + '.txt')
    result['output_path'] = str(output_path.relative_to(root))
    _run_command(arguments, result, directory=directory, env=env, output_path=output_path,
                 deadline=deadline, timeout=timeout)
    result['revision_after'], result['dirty_after'] = git_state(directory, env)
    result['elapsed_seconds'] = round(time.monotonic() - started, 3)
    with output_path.open(encoding='utf-8', errors='replace') as output:
        tail = ''
        for chunk in iter(lambda: output.read(8192), ''):
            tail = (tail + chunk)[-12000:]
    result['output_tail'] = tail
    summary_pattern = r'(?:\b\d+ (?:passed|failed|skipped|errors?)\b|^[#ℹ] pass \d+|^OK(?:\s|$))'
    summaries = [line for line in tail.splitlines() if re.search(summary_pattern, line)]
    result['summary'] = summaries[-1].strip('= ') if summaries else None
    if (key and result['revision_after'] == revision and result['dirty_after'] == 0
            and result['exit_code'] in (0, 1) and result['summary'] and 'error' not in result):
        result['cache_key'] = key
        if suite:
            result['suite_key'] = suite
    return result


def _run_command(arguments, result, *, directory, env, output_path, deadline, timeout):
    """Execute one check command, recording its exit code, timeout and failure text."""
    server = None
    process = None

    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise subprocess.TimeoutExpired(arguments['command'], timeout)
        return value

    with output_path.open('x', encoding='utf-8') as output, tempfile.TemporaryDirectory(prefix='pc-') as temp:
        try:
            if arguments.get('postgres', False):
                server = _start_postgres(env, output, remaining, temp)
                _wait_for_postgres(server, env, remaining)
                output.write("\n--- checks ---\n")
                output.flush()
            process = subprocess.Popen(arguments['command'], cwd=directory, env=env,
                                       stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
            result['exit_code'] = process.wait(timeout=remaining())
        except subprocess.TimeoutExpired:
            result['timed_out'] = True
        except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            result['error'] = str(exc)
        finally:
            # Also kill descendants left behind by a command which already exited.
            stop(process)
            if server is not None and server.poll() is None:
                server.send_signal(signal.SIGINT)
                try:
                    server.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    stop(server)


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise KeyboardInterrupt('Check runner interrupted')
    signal.signal(signal.SIGTERM, interrupted)
    payload = json.load(sys.stdin)
    print(json.dumps(run_checks(payload['arguments'], os.environ['TOOL_WORKSPACE_ROOT'], payload['timeout'],
                                cached=payload.get('cached', ()))))
