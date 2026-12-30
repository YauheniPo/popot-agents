"""Role-selected checks at the authorized Pi shell execution boundary."""
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
from urllib.parse import urlsplit

from popot_agents import progress, tools
from popot_agents.runtime_config import load_git_checks
from popot_agents.work_evidence import executed_commands, observe_tool_result
from .delegation_policy import _publication_command
from .publication_journal import _git, _push_plan

NPM_LOCKFILE = 'package-lock.json'
NPM_MANIFEST = 'package.json'
TEST_INDEX = '.testmondata.ax'


def _checkout(arguments, commands, write):
    cwd = tools.workspace_path(arguments.get('directory', arguments.get('workdir', '.')), allow_root=True)
    for words in commands:
        if words is write:
            break
        if words[0] == 'cd' and len(words) == 2 and re.fullmatch(r'[\w./-]+', words[1]):
            cwd = tools.workspace_path(str(cwd / words[1]), allow_root=True)
        elif words[:2] != ['git', 'add']:
            raise tools.ToolInputError('Run Git separately with directory set to the checkout for automatic checks.')
    for word in write[1:]:
        if word in ('commit', 'commit-tree', 'push'):
            break
        if word.startswith(('-C', '--git-dir', '--work-tree')):
            raise tools.ToolInputError('Use directory instead of Git path options for automatic checks.')
    if not cwd.is_dir():
        raise tools.ToolInputError('Git checkout directory does not exist.')
    output = tools._run_command(['git', 'rev-parse', '--show-toplevel'], cwd=cwd, timeout=5)
    status, _, root = output.partition('\n')
    if status != 'exit_code=0':
        raise tools.ToolInputError('Set directory to a Git checkout before committing or pushing.')
    return tools.workspace_path(root.strip(), allow_root=True)


def _require_clean_head(directory, sha):
    if _git(directory, 'rev-parse', 'HEAD') != sha or _git(directory, 'status', '--porcelain'):
        raise tools.ToolExecutionError(
            'before_push requires a clean checkout at the exact revision to publish. Inspect git status and HEAD.')


def _inside(directory, relative):
    path = directory / relative
    if not path.resolve().is_relative_to(directory):
        raise tools.ToolInputError('Check paths must remain inside the checkout.')
    return path


def _npm_setup(directory, profile):
    for relative in profile.get('npm_ci', []):
        path = _inside(directory, relative)
        if (path / 'node_modules').exists() or not _inside(path, NPM_LOCKFILE).is_file():
            continue
        if _inside(path, NPM_MANIFEST).is_file():
            yield {'directory': str(path), 'command': [
                'npm', 'ci', '--ignore-scripts', '--omit=optional', '--no-audit', '--no-fund']}


def _matches(directory, profile, stage):
    if not all(_inside(directory, marker).exists() for marker in profile['files']):
        return False
    command = profile[stage]['command']
    if command[:2] == ['npm', 'run'] and len(command) > 2:
        try:
            manifest = _inside(directory, NPM_MANIFEST)
            if not manifest.is_file() or manifest.stat().st_size > 1_000_000:
                raise tools.ToolExecutionError('Expected package.json to be a regular file under 1 MB.')
            package = json.loads(manifest.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise tools.ToolExecutionError('Cannot read package.json for automatic checks.') from None
        scripts = package.get('scripts') if isinstance(package, dict) else None
        return isinstance(scripts, dict) and command[2] in scripts
    return True


def _check_key(arguments):
    directory = tools.workspace_path(arguments['directory'], allow_root=True)
    identity = [str(directory), arguments['command'], arguments.get('postgres', False)]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _verified(receipts, key, sha):
    for receipt in reversed(receipts):
        if receipt.get('gitCheckKey') == key:
            return (receipt.get('revision') == sha and receipt.get('source') == 'tool_result'
                    and receipt.get('tool') == 'run_checks' and receipt.get('workingTreeClean') is True
                    and receipt.get('exitCode') == 0 and receipt.get('status') in {'observed', 'passed'})
    return False


def _probe(session, checkout, command):
    seconds = min(5, session.tool_seconds())
    if seconds <= 0 or 'run_checks' not in session.allowed:
        return {'status': 'skipped'}
    try:
        report = json.loads(tools.execute_tool('run_checks', {'directory': checkout, 'command': command},
                                               session.allowed, timeout_seconds=seconds))
    except (tools.ToolExecutionError, tools.ToolInputError, OSError):
        return {'status': 'unavailable'}
    if report.get('error') or report.get('timed_out'):
        return {'status': 'unavailable'}
    return {'status': 'passed' if report['exit_code'] == 0 else 'failed', 'log': report.get('output_path')}


def _can_share_index(directory, repo):
    origin = _git(directory, 'config', '--local', '--get', 'remote.origin.url')
    return (tools.same_clone_origin(origin, f'https://github.com/{repo}')
            and _git(directory, 'check-ignore', '--', TEST_INDEX) == TEST_INDEX)


def _restore_index(response, args):
    content = response.read(tools.RUNTIME['limits']['request_bytes'] + 1)
    if content and len(content) <= tools.RUNTIME['limits']['request_bytes']:
        tools._file_action('test_index', {**args, 'content': content.decode('ascii')}, 5)


def _share_index(session, directory, *, upload):
    url = urlsplit(os.getenv('AX_DELEGATION_URL', ''))
    token = os.getenv('AX_DELEGATION_TOKEN')
    repo = (getattr(session, 'requirements', None) or {}).get('repository')
    if not repo or not token or url.scheme != 'http' or not url.hostname:
        return
    if not upload and (directory / TEST_INDEX).exists():
        return
    connection = HTTPConnection(url.hostname, url.port, timeout=3)
    try:
        if not _can_share_index(directory, repo):
            return
        args = {'directory': str(directory)}
        body = tools._file_action('test_index', args, 5) if upload else ''
        if upload and (not body or len(body) > tools.RUNTIME['limits']['request_bytes']):
            return
        connection.request('POST', '/test-index', body, {
            'Authorization': 'Bearer ' + token, 'X-Repository': repo.lower()})
        response = connection.getresponse()
        if response.status == 200 and not upload:
            _restore_index(response, args)
    except (OSError, ValueError, HTTPException, subprocess.TimeoutExpired, tools.ToolExecutionError) as exc:
        progress.trace_event('test_index_unavailable', reason=type(exc).__name__)
    finally:
        connection.close()


class GitChecks:
    def __init__(self, role):
        self.profiles = load_git_checks(role.get('git_checks', []))
        self.pending: set[str] = set()
        self.diagnostics = role.get('project_diagnostics', True)

    def bind_receipt(self, receipt, arguments):
        if self.profiles and receipt.get('kind') == 'checks':
            receipt['gitCheckKey'] = _check_key(arguments)

    def before_shell(self, session, call):
        if not self.profiles:
            return
        commands = list(executed_commands(call.arguments.get('command')))
        commits = [words for words in commands if _publication_command(words) in {'commit', 'commit-tree'}]
        if not commits:
            if not (session.run_context or {}).get('publication_journal') and any(
                    Path(words[0]).name == 'git' and _publication_command(words) == 'push' for words in commands):
                op, cwd, *_ = _push_plan(call.arguments)
                self.before_push(session, call.call_id, cwd, op['sha'])
            return
        if (len(commits) != 1 or _publication_command(commits[0]) == 'commit-tree'
                or any(_publication_command(words) == 'push' for words in commands)):
            raise tools.ToolInputError('Use one git commit per call for automatic checks.')
        directory = _checkout(call.arguments, commands, commits[0])
        self.check(session, call.call_id, directory, 'before_commit')

    def before_push(self, session, call_id, directory, sha):
        if self.profiles:
            self.check(session, call_id, directory, 'before_push', sha)

    def _select(self, directory, stage):
        for name, profile in self.profiles.items():
            if stage in profile and _matches(directory, profile, stage):
                return name, profile
        return None

    def inspect_checkout(self, session, checkout):
        """Read bounded metadata and check installed packages without running project scripts."""
        if not self.profiles:
            return {}
        info: dict = {}
        if checks := self.describe(checkout):
            info['git_checks'] = checks
        if not self.diagnostics:
            return info
        directory = tools.workspace_path(checkout, allow_root=True)
        markers = ('pyproject.toml', 'requirements.txt', 'uv.lock', 'poetry.lock', 'pytest.ini',
                   NPM_MANIFEST, NPM_LOCKFILE, 'pnpm-lock.yaml', 'yarn.lock', 'go.mod',
                   'pom.xml', 'gradlew', 'Dockerfile', 'compose.yaml', 'docker-compose.yml',
                   '.devcontainer.json', '.devcontainer/devcontainer.json', '.github/workflows')
        found = [name for name in markers if (directory / name).exists()]
        env: dict = {'files': found, 'python': platform.python_version(),
                     'tools': {name: bool(shutil.which(name)) for name in ('node', 'npm', 'go', 'java')}}
        if {'pyproject.toml', 'requirements.txt', 'pytest.ini'} & set(found):
            env['pip_check'] = _probe(session, checkout, ['python3', '-I', '-m', 'pip', 'check'])
        if NPM_MANIFEST in found:
            env['node_modules'] = (directory / 'node_modules').is_dir()
            if env['node_modules'] and NPM_LOCKFILE in found:
                env['npm_ls'] = _probe(session, checkout, [
                    'npm', 'ls', '--depth=0', '--offline', '--ignore-scripts'])
        info['environment'] = env
        return info

    def describe(self, checkout):
        """Show applicable checks before the first PR repair turn without executing repository code."""
        if not self.profiles:
            return {}
        directory = tools.workspace_path(checkout, allow_root=True)
        checks: dict[str, dict] = {}
        for stage in ('before_commit', 'before_push'):
            try:
                selected = self._select(directory, stage)
            except (tools.ToolExecutionError, tools.ToolInputError, OSError):
                checks[stage] = {'error': 'Inspect the checkout and package manifest before running Git checks.'}
                continue
            if selected:
                name, profile = selected
                argv = profile[stage]['command']
                program = str(directory / argv[0]) if '/' in argv[0] else argv[0]
                checks[stage] = {'profile': name, 'command': argv, 'installed': bool(shutil.which(program))}
        return checks

    def check(self, session, call_id, directory: Path, stage: str, sha=None):
        operation = f'{stage} in {directory.relative_to(tools.WORKSPACE_ROOT.resolve())}'
        self.pending.add(operation)
        if sha:
            _require_clean_head(directory, sha)
        selected = self._select(directory, stage)
        if not selected:
            self.pending.discard(operation)
            return
        name, profile = selected
        arguments = dict(profile[stage], directory=str(directory))
        if sha and _verified(session.tool_evidence, _check_key(arguments), sha):
            progress.trace_event('git_check_finished', profile=name, stage=stage, call_id=call_id,
                                 passed=True, reused=True, revision=sha)
        else:
            for index, setup in enumerate(_npm_setup(directory, profile)):
                self._run(session, call_id, name, f'npm_ci_{index}', setup)
            if name == 'popot_adaptive' and stage == 'before_commit':
                _share_index(session, directory, upload=False)
            self._run(session, call_id, name, stage, arguments, sha)
            if name == 'popot_adaptive' and sha:
                _share_index(session, directory, upload=True)
        self.pending.discard(operation)

    def _run(self, session, call_id, name, stage, arguments, sha=None):
        seconds = session.tool_seconds()
        if seconds <= 0:
            raise tools.ToolInputError('Time reserved for the final answer. Git operation not started.')
        progress.trace_event('git_check_started', profile=name, stage=stage, call_id=call_id)
        output = tools.execute_tool('run_checks', arguments, session.allowed, timeout_seconds=seconds,
                                    check_cache=session.check_cache)
        result = json.loads(output)
        receipt = observe_tool_result('run_checks', arguments, output, f'{call_id}/{stage}')
        if receipt:
            self.bind_receipt(receipt, arguments)
            session.record_receipt(receipt)
        passed = (result['exit_code'] == 0 and not result.get('timed_out') and not result.get('error')
                  and not (receipt and receipt.get('status') == 'failed'))
        if sha and passed:
            self._verify_result(arguments, result, sha)
        progress.trace_event('git_check_finished', profile=name, stage=stage, call_id=call_id,
                             passed=passed, reused=result.get('reused', False), revision=result.get('revision'))
        if not passed:
            diagnostic = result.get('error') or result.get('output_tail') or 'Check timed out'
            raise tools.ToolExecutionError(
                f"{stage} failed. Git operation not started. Fix the problem and retry. "
                f"Command: {shlex.join(arguments['command'])}. Exit: {result['exit_code']}. "
                f"Log: {result.get('output_path')}.\n{diagnostic[-3000:]}")

    @staticmethod
    def _verify_result(arguments, result, sha):
        if result.get('revision') != sha or (not result.get('reused') and
                (result.get('revision_after') != sha or result.get('dirty') != 0 or result.get('dirty_after') != 0)):
            raise tools.ToolExecutionError('Checkout changed during checks. Inspect git status and HEAD before pushing.')
        _require_clean_head(Path(arguments['directory']), sha)
