"""Reconcile recognized publishing tools with the AX operation journal."""
import hashlib
import json
import os
import re
import shlex
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

from pydantic import TypeAdapter

from popot_agents import tools
from popot_agents.progress import redact_text
from popot_agents.work_evidence import executed_commands

from .contracts import PublicationReceipt
from .delegation_policy import _publication_command
from .mcp_client import MCPToolError

SUCCESS_STATUS = 'exit_code=0'


REFS_HEADS = 'refs/heads/'
_RECEIPT = TypeAdapter(PublicationReceipt)


class PublicationBlocked(tools.ToolInputError):
    def __init__(self, message, reason='publication_uncertain'):
        self.reason = reason
        super().__init__(message)


def journal(operation, method='claim', *, preview=None, base=None, patch=None):
    url = urlsplit(os.getenv('AX_DELEGATION_URL', ''))
    token = os.getenv('AX_DELEGATION_TOKEN')
    if not url.hostname or url.scheme != 'http' or not token:
        raise PublicationBlocked('AX publication journal unavailable. Verify previous effects before continuing.')
    conn = HTTPConnection(url.hostname, url.port, timeout=5)
    try:
        body = {'operation': operation, 'method': method}
        if base is not None:
            body['base'] = base
        if patch:
            body['patch'] = patch
        if preview:
            body['preview'] = preview
        conn.request('POST', '/publications', json.dumps(body),
                     {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token})
        response = conn.getresponse()
        state = None
        if response.status == 200:
            state = _RECEIPT.validate_json(response.read(4096), strict=True)['state']
    except (HTTPException, OSError, ValueError):
        raise PublicationBlocked('Publication journal unavailable. Reconcile remote state before retrying.') from None
    finally:
        conn.close()
    if state == 'pending_approval':
        if method == 'reject':
            raise PublicationBlocked('Git refused the push. Review the failure and approve a new attempt only '
                                     'after fixing the cause.', 'publication_approval_required')
        raise PublicationBlocked('Approve this exact publication in the AX terminal. '
                                 'No write attempted.', 'publication_approval_required')
    if state not in {'execute', 'unknown', 'confirmed'} or (method == 'confirm' and state != 'confirmed'):
        raise PublicationBlocked('Publication journal rejected the operation. Check scope and permissions.')
    return state


def _git(cwd, *args):
    try:
        output = tools._run_command(['git', *args], timeout=10, cwd=cwd)
    except (tools.ToolExecutionError, OSError) as exc:
        raise PublicationBlocked('Git check unavailable. Verify the remote revision before continuing.') from exc
    status, _, text = output.partition('\n')
    if status != SUCCESS_STATUS:
        if 'ls-remote' in args:
            detail = _git_failure(output) or 'Remote revision unavailable.'
            raise PublicationBlocked(f'Git remote check failed. {detail} Verify the branch before continuing.')
        raise PublicationBlocked('Could not establish Git publication state. Inspect the repository and remote.')
    return text.strip()


def _repository(url):
    match = re.fullmatch(r'(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+)', url, re.ASCII)
    if match:
        return match[1].removesuffix('.git').lower()
    if os.path.isabs(url) and os.path.isdir(url):
        return 'local/' + hashlib.sha256(url.encode()).hexdigest()[:24]
    raise tools.ToolInputError('Use a single GitHub remote without credentials in its URL.')


def _push_directory(arguments, checkout):
    cwd = tools.workspace_path(arguments.get('directory', arguments.get('workdir', '.')), allow_root=True)
    if 'workdir' in arguments and tools.workspace_path(arguments['workdir'], allow_root=True) != cwd:
        raise tools.ToolInputError('bash directory and workdir refer to different workspace directories.')
    if not checkout:
        return cwd
    target = tools.workspace_path(str(cwd / checkout), allow_root=True)
    if checkout.startswith('-') or (target != cwd and ('directory' in arguments or 'workdir' in arguments)):
        raise tools.ToolInputError('Use one checkout directory for git push. Omit cd and set directory.')
    return target


def _push_plan(arguments):
    command = arguments['command'].strip()
    # Accept a literal checkout and display-only tail, but never execute the wrapper.
    match = re.fullmatch(r'(?:cd +([\w./-]+) +&& +)?git +push +(?:(-u|--set-upstream) +)?([\w.-]+) +'
                         r'([\w./-]+)(?::(?:refs/heads/)?([\w./-]+))?'
                         r'(?: +2>&1)?(?: *\| *tail(?: +-(?:n *)?\d+)?)?', command, re.ASCII)
    if not match:
        raise tools.ToolInputError('Nothing ran. Send only git push origin HEAD:branch as command. '
                                   'Set directory to the checkout path. Omit shell operators and other commands.')
    checkout, upstream, remote, source, branch = match.groups()
    if remote.startswith('-') or source.startswith('-'):
        raise tools.ToolInputError('Use an explicit remote and source revision.')
    cwd = _push_directory(arguments, checkout)
    if not branch:
        branch = _git(cwd, 'branch', '--show-current') if source == 'HEAD' else source.removeprefix(REFS_HEADS)
    _git(cwd, 'check-ref-format', REFS_HEADS + branch)
    sha = _git(cwd, 'rev-parse', '--verify', source + '^{commit}')
    url = _git(cwd, 'remote', 'get-url', '--push', '--all', remote)
    repo = _repository(url)
    op = {'action': 'push', 'repo': repo, 'target': branch, 'sha': sha}
    ref = REFS_HEADS + branch
    # Bind the actual push to the approved commit even if HEAD moves while awaiting approval.
    options = _git_options(url)
    pinned = shlex.join(['git', *options, 'push', '--porcelain', *([upstream] if upstream else []),
                         remote, sha + ':' + ref])
    return op, cwd, url, ref, pinned, options


def _git_options(url):
    # Only the role-selected environment reaches Git. Never interpolate a credential into argv.
    if not url.startswith('https://github.com/') or not tools.safe_tool_env().get('GITHUB_PERSONAL_ACCESS_TOKEN'):
        return []
    helper = ('!f() { if [ "$1" = get ] && [ -n "$GITHUB_PERSONAL_ACCESS_TOKEN" ]; then '
              'printf "username=x-access-token\\npassword=%s\\n" "$GITHUB_PERSONAL_ACCESS_TOKEN"; fi; }; f')
    return ['-c', 'credential.helper=', '-c', f'credential.{url}.helper={helper}',
            '-c', 'http.followRedirects=false']


def _remote_head(cwd, options, url, ref):
    current = _git(cwd, *options, 'ls-remote', '--refs', url, ref)
    if not current:
        return ''
    sha, _, name = current.partition('\t')
    if not re.fullmatch('[a-f0-9]{40}', sha) or name != ref:
        raise PublicationBlocked('Unexpected Git remote response. Verify the branch before continuing.')
    return sha


def _push_preview(cwd, base, op):
    """Report only tracked paths and line counts, never patch contents."""
    flags = ['--no-ext-diff', '--no-textconv', '--no-color', '--stat=100,72,24']
    heading = f'Remote HEAD {base}' if base else 'New remote branch. Latest commit only'
    try:
        if base:
            diff = _git(cwd, 'diff', *flags, base, op['sha'], '--')
        else:
            diff = _git(cwd, 'show', '--format=', *flags, op['sha'], '--')
    except PublicationBlocked:
        diff = 'Git summary unavailable. Inspect the commits before approving.'
    return f'{heading}\n{diff}'[:3000]


def _push_patch(cwd, base, sha):
    """Send only a complete text diff to the private approval socket."""
    if base == sha:
        return None
    limit = 512 * 1024
    flags = ['--no-ext-diff', '--no-textconv', '--no-color', '--no-renames']
    try:
        if not base:
            try:
                base = _git(cwd, 'rev-parse', '--verify', tools.CLONE_BASE_REF + '^{commit}')
            except PublicationBlocked:
                base = _git(cwd, 'merge-base', 'refs/remotes/origin/HEAD', sha)
        result = tools._run_command(['git', 'diff', *flags, base, sha, '--'], cwd=cwd,
                                    timeout=10, output_limit=limit)
    except (OSError, tools.ToolExecutionError, PublicationBlocked):
        return None
    status, _, text = result.partition('\n')
    if status != SUCCESS_STATUS or len(text.encode()) > limit:
        return None
    return redact_text(f'{base}..{sha}\n{text}')


def _git_line_failure(line, ref, status):
    if line.startswith(('fatal: Authentication failed for ', 'fatal: could not read Username for ',
                        'fatal: could not read Password for ')):
        return f'Git authentication failed ({status})'
    if line.startswith('fatal: unable to access ') and line.endswith('The requested URL returned error: 403'):
        return f'Git access denied (HTTP 403, {status})'
    flag, _, fields = line.partition('\t')
    refs, _, summary = fields.partition('\t')
    if ref and flag == '!' and refs.endswith(':' + ref):
        for reason in ('remote rejected', 'rejected'):
            if summary.startswith(f'[{reason}]'):
                return f'Git {reason} ({status})'
    return None


def _git_failure(result, ref=None):  # NOSONAR (S3776)
    """Only recognize explicit single-ref rejections. Never forward arbitrary Git output."""
    status, _, text = result.partition('\n')
    if not re.fullmatch(r'exit_code=[1-9]\d{0,2}', status):
        return None
    for line in text.splitlines():
        failure = _git_line_failure(line, ref, status)
        if failure:
            return failure
    return None


def shell_publication(arguments, execute, *, before_push=None):
    if not any(_publication_command(words) == 'push' for words in executed_commands(arguments.get('command'))):
        return execute(arguments)
    if arguments['command'].strip().startswith('gh '):
        return _merge(arguments, execute)
    op, cwd, url, ref, pinned, options = _push_plan(arguments)
    base = _remote_head(cwd, options, url, ref)
    if before_push and base != op['sha']:
        before_push(cwd, op['sha'])
    preview = _push_preview(cwd, base, op)
    patch = _push_patch(cwd, base, op['sha'])
    state = journal(op, preview=preview, base=base, patch=patch)
    if base == op['sha']:
        if state != 'confirmed':
            journal(op, 'confirm')
        return 'exit_code=0\nRemote already at ' + op['sha'] + '. No push executed.'
    if state != 'execute':
        raise PublicationBlocked('Previously claimed push differs from remote HEAD. Reconcile before publishing.')
    try:
        result = execute({**arguments, 'directory': str(cwd), 'command': pinned})
    except (tools.ToolExecutionError, OSError) as exc:
        raise PublicationBlocked('Push reply lost. Verify the remote revision on Continue.') from exc
    current = _remote_head(cwd, options, url, ref)
    if current != op['sha']:
        failure = _git_failure(result, ref)
        if failure and current == base:
            journal(op, 'reject', base=base, patch=patch, preview=f'{failure}. Remote unchanged.\n{preview}')
        raise PublicationBlocked(f"Expected {op['sha']}, observed {current or 'no branch'}. Do not replay the push.")
    journal(op, 'confirm')
    return result


def _merge(arguments, execute):
    match = re.fullmatch(r'gh pr merge ([1-9]\d*) --repo ([\w.-]+/[\w.-]+) '
                         r'--match-head-commit ([0-9a-f]{40}) --(merge|squash|rebase)', arguments['command'], re.ASCII)
    if not match:
        raise tools.ToolInputError('Use GitHub MCP for PR creation. Merge requires gh pr merge NUMBER '
                                   '--repo OWNER/REPO --match-head-commit SHA --merge (or --squash or --rebase).')
    number, repo, sha, mode = match.groups()
    op = {'action': 'merge', 'repo': repo.lower(), 'target': number + ':' + mode, 'sha': sha}
    state = journal(op)
    if state == 'confirmed':
        return 'exit_code=0\nMerge previously verified. No merge executed.'
    try:
        if state == 'execute':
            execute(arguments)
        view = execute({**arguments, 'command': f'gh pr view {number} --repo {repo} --json state,headRefOid'})
        status, _, text = view.partition('\n')
        data = json.loads(text)
        if status != SUCCESS_STATUS or data['state'] != 'MERGED' or data['headRefOid'] != sha:
            raise PublicationBlocked('PR not confirmed merged at the approved revision. Check merge status.')
    except (tools.ToolExecutionError, OSError, KeyError, TypeError, ValueError) as exc:
        raise PublicationBlocked('Merge result unverified. Read back the PR state.') from exc
    journal(op, 'confirm')
    return view


GITHUB_WRITES = {'create_pull_request', 'create_branch', 'create_or_update_file',
                 'pull_request_review_write', 'add_comment_to_pending_review'}


def _revision(call, name, args):
    try:
        data = json.loads(call(name, args))
        sha = data['head']['sha'] if name == 'pull_request_read' else data['sha']
        if isinstance(sha, str) and re.fullmatch('[a-f0-9]{40}', sha):
            return sha
    except (ValueError, KeyError, TypeError, MCPToolError) as exc:
        raise PublicationBlocked('Cannot verify current GitHub revision. No publication attempted.') from exc
    raise PublicationBlocked('Invalid GitHub revision. No publication attempted.')


REVIEW_WRITES = {'add_comment_to_pending_review', 'pull_request_review_write'}
DIGEST_WRITES = REVIEW_WRITES | {'create_or_update_file'}


def _github_repository(args):
    repo = {field: args.get(field) for field in ('owner', 'repo')}
    if not all(isinstance(value, str) and value for value in repo.values()):
        raise tools.ToolInputError('Repository owner and name are required.')
    return repo


def _review_operation(op, repo, args, call, allowed):
    if type(args.get('pullNumber')) is not int or not isinstance(args.get('method', ''), str):
        raise tools.ToolInputError('A numeric pullNumber and valid review method are required.')
    if 'pull_request_read' not in allowed:
        raise tools.ToolInputError('PR read permission is required for review publication.')
    sha = _revision(call, 'pull_request_read', {**repo, 'pullNumber': args.get('pullNumber'), 'method': 'get'})
    if args.get('commitID', sha) != sha:
        raise PublicationBlocked('Review revision differs from current PR head. Review the current revision.')
    op.update(target=str(args['pullNumber']) + ':' + args.get('method', 'comment'), sha=sha)


def _branch_operation(op, repo, name, args, call, allowed):
    if 'get_commit' not in allowed:
        raise tools.ToolInputError('Read the source commit before publication.')
    field = {'create_branch': 'from_branch', 'create_pull_request': 'head', 'create_or_update_file': 'branch'}[name]
    source = args.get(field)
    if not isinstance(source, str) or not source:
        raise tools.ToolInputError(f'Provide {field} to verify the source revision.')
    target_field = 'base' if name == 'create_pull_request' else 'branch'
    if not isinstance(args.get(target_field), str) or not args[target_field]:
        raise tools.ToolInputError(f'Provide {target_field} for publication.')
    if name == 'create_pull_request' and ':' in source:
        repo['owner'], source = source.split(':', 1)
    sha = _revision(call, 'get_commit', {**repo, 'sha': source})
    target = args['head'] + ':' + args['base'] if name == 'create_pull_request' else args.get('branch')
    op.update(target=target, sha=sha)


def _github_operation(name, args, call, allowed):  # NOSONAR (S3776)
    repo = _github_repository(args)
    op = {'action': name, 'repo': (repo['owner'] + '/' + repo['repo']).lower()}
    if name in REVIEW_WRITES:
        _review_operation(op, repo, args, call, allowed)
    else:
        _branch_operation(op, repo, name, args, call, allowed)
    if name in DIGEST_WRITES:
        op['digest'] = hashlib.sha256(json.dumps(args, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return op


def _github_send(name, native, params, call, allowed, op, state):
    if native != name:
        return call(native, params)
    preview = 'File: ' + str(params.get('path', ''))[:350] if name == 'create_or_update_file' else None
    result = journal(op, preview=preview) if preview is not None else journal(op)
    if result == 'unknown':
        raise PublicationBlocked('Earlier GitHub write has an unknown outcome. Inspect remote state before retrying.')
    if result == 'confirmed':
        if name == 'create_pull_request':
            raise PublicationBlocked('Previously created PR no longer appears open. Check its state.')
        return json.dumps({'publication': 'confirmed', 'reused': True, 'revision': op['sha']})
    if _github_operation(name, params, call, allowed) != op:
        raise PublicationBlocked('GitHub revision changed after approval. Recheck the new revision.')
    state['attempted'] = True
    return call(native, params)


def github_publication(name, args, call, allowed):  # NOSONAR (S3776)
    """Reuse an existing PR and never replay an uncertain write on an empty lookup."""
    from .pr_publication import create_or_find

    op = _github_operation(name, args, call, allowed)
    state = {'attempted': False}

    def send(native, params):
        return _github_send(name, native, params, call, allowed, op, state)

    try:
        result = create_or_find(args, send) if name == 'create_pull_request' else send(name, args)
    except MCPToolError as exc:
        if not state['attempted']:
            raise
        raise PublicationBlocked('GitHub write result uncertain. Reconcile remote state before retrying.') from exc
    if state['attempted']:
        journal(op, 'confirm')
    elif name == 'create_pull_request':
        journal(op, 'observed')
    return result
