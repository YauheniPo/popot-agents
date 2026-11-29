"""Unprivileged check runner; each PostgreSQL check owns a temporary cluster."""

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


def run_checks(arguments, root, timeout):
    # ``root`` is handed in by the caller, but for path-safety decisions it must
    # be a trusted, caller-independent base. Re-derive it from this file's
    # location so an attacker-supplied root cannot be used to escape the
    # workspace (SonarCloud S2083 / S6549).
    root = Path(__file__).resolve().parents[2]
    started = time.monotonic()
    deadline = started + timeout
    directory_arg = Path(arguments['directory'])
    if directory_arg.is_absolute() or '..' in directory_arg.parts:
        raise ValueError('check directory must not escape the workspace')
    directory = (root / directory_arg).resolve()
    # Check again after crossing the process boundary.
    if not directory.is_relative_to(root.resolve()) or not directory.is_dir():
        raise ValueError('check directory must be inside workspace')
    env = {key:value for key,value in os.environ.items() if key in {
        'PATH', 'LANG', 'LC_ALL', 'HOME', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'PLAYWRIGHT_BROWSERS_PATH'}}
    revision, dirty = git_state(directory, env)
    result = {'revision':revision, 'dirty':dirty, 'exit_code':None, 'timed_out':False}
    output_dir = root / '.tool-results'
    output_dir.mkdir(mode=0o700, exist_ok=True)
    if output_dir.is_symlink():
        raise ValueError('check output directory must not be a symlink')
    output_path = output_dir / (uuid.uuid4().hex + '.txt')
    result['output_path'] = str(output_path.relative_to(root))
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
                initdb = shutil.which('initdb')
                if not initdb:
                    raise RuntimeError('PostgreSQL binaries unavailable; rebuild the worker image')
                cluster = str(Path(temp) / 'data')
                subprocess.run([initdb, '-D', cluster, '-U', 'popot_checks', '-A', 'trust',
                                '--no-locale', '--encoding=UTF8'],
                               env=env, stdout=output, stderr=subprocess.STDOUT,
                               check=True, timeout=remaining())
                server = subprocess.Popen(['postgres', '-D', cluster, '-k', temp, '-h', '',
                                           '-c', 'fsync=off'], env=env, stdout=output,
                                          stderr=subprocess.STDOUT, start_new_session=True)
                env.update(PGHOST=temp, PGPORT='5432', PGUSER='popot_checks',
                           PGDATABASE='postgres', AGENT_TEST_POSTGRES='1')
                while True:
                    if server.poll() is not None:
                        raise RuntimeError('Temporary PostgreSQL failed to start; inspect the check log')
                    probe = subprocess.run(['pg_isready', '-q'], env=env, timeout=remaining())
                    if probe.returncode == 0:
                        break
                    time.sleep(min(.05, remaining()))
                output.write('\n--- checks ---\n')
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
    result['revision_after'], result['dirty_after'] = git_state(directory, env)
    result['elapsed_seconds'] = round(time.monotonic() - started, 3)
    with output_path.open(encoding='utf-8', errors='replace') as output:
        tail = ''
        for chunk in iter(lambda: output.read(8192), ''):
            tail = (tail + chunk)[-12000:]
    result['output_tail'] = tail
    summaries = re.findall(r'[^\n]*\b\d+ (?:passed|failed|skipped|error)[^\n]*', tail)
    result['summary'] = summaries[-1].strip('= ') if summaries else None
    return result


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise KeyboardInterrupt('Check runner interrupted')
    signal.signal(signal.SIGTERM, interrupted)
    payload = json.load(sys.stdin)
    print(json.dumps(run_checks(payload['arguments'], Path(payload['root']), payload['timeout'])))
