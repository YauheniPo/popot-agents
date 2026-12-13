"""Reconcile recognized publishing tools with the AX operation journal."""
import hashlib
import json
import os
import re
import shlex
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

from popot_agents import tools
from popot_agents.work_evidence import executed_commands

from .delegation_policy import _publication_command
from .mcp_client import MCPToolError


class PublicationBlocked(tools.ToolInputError):
    def __init__(self, message, reason='publication_uncertain'):
        self.reason = reason
        super().__init__(message)


def journal(operation, method='claim'):
    url = urlsplit(os.getenv('AX_DELEGATION_URL', ''))
    token = os.getenv('AX_DELEGATION_TOKEN')
    if not url.hostname or url.scheme != 'http' or not token:
        raise PublicationBlocked('AX publication journal unavailable. Verify previous effects before continuing.')
    conn = HTTPConnection(url.hostname, url.port, timeout=5)
    try:
        conn.request('POST', '/publications', json.dumps({'operation': operation, 'method': method}),
                     {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token})
        response = conn.getresponse()
        state = json.loads(response.read(4096)).get('state') if response.status == 200 else None
    except (HTTPException, OSError, ValueError, AttributeError) as exc:
        raise PublicationBlocked('Publication journal unavailable. Reconcile remote state before retrying.') from exc
    finally:
        conn.close()
    if state == 'pending_approval':
        raise PublicationBlocked('Approve this exact publication in Sessions, then Continue. '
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
    if status != 'exit_code=0':
        raise PublicationBlocked('Could not establish Git publication state. Inspect the repository and remote.')
    return text.strip()


def _repository(url):
    match = re.fullmatch(r'(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?', url, re.ASCII)
    if match:
        return match[1].lower()
    if os.path.isabs(url) and os.path.isdir(url):
        return 'local/' + hashlib.sha256(url.encode()).hexdigest()[:24]
    raise tools.ToolInputError('Use a single GitHub remote without credentials in its URL.')


def _push_plan(arguments):
    command = arguments['command'].strip()
    match = re.fullmatch(r'git +push +(?:(-u|--set-upstream) +)?([\w.-]+) +'
                         r'([\w./-]+)(?::(?:refs/heads/)?([\w./-]+))?', command, re.ASCII)
    if not match:
        raise tools.ToolInputError('Publish separately with git push origin HEAD:branch and the directory argument.')
    upstream, remote, source, branch = match.groups()
    if remote.startswith('-') or source.startswith('-'):
        raise tools.ToolInputError('Use an explicit remote and source revision.')
    cwd = tools.workspace_path(arguments.get('directory', arguments.get('workdir', '.')), allow_root=True)
    if not branch:
        branch = _git(cwd, 'branch', '--show-current') if source == 'HEAD' else source.removeprefix('refs/heads/')
    _git(cwd, 'check-ref-format', 'refs/heads/' + branch)
    sha = _git(cwd, 'rev-parse', '--verify', source + '^{commit}')
    url = _git(cwd, 'remote', 'get-url', '--push', '--all', remote)
    repo = _repository(url)
    op = {'action': 'push', 'repo': repo, 'target': branch, 'sha': sha}
    ref = 'refs/heads/' + branch
    # Bind the actual push to the approved commit even if HEAD moves while awaiting approval.
    pinned = shlex.join(['git', 'push', *([upstream] if upstream else []), remote, sha + ':' + ref])
    return op, cwd, url, ref, pinned


def shell_publication(arguments, execute):
    if not any(_publication_command(words) == 'push' for words in executed_commands(arguments.get('command'))):
        return execute(arguments)
    if arguments['command'].strip().startswith('gh '):
        return _merge(arguments, execute)
    op, cwd, url, ref, pinned = _push_plan(arguments)
    state = journal(op)
    current = _git(cwd, 'ls-remote', '--refs', url, ref)
    if current.split() == [op['sha'], ref]:
        if state != 'confirmed':
            journal(op, 'confirm')
        return 'exit_code=0\nRemote already at ' + op['sha'] + '. No push executed.'
    if state != 'execute':
        raise PublicationBlocked('Previously claimed push differs from remote HEAD. Reconcile before publishing.')
    try:
        result = execute({**arguments, 'command': pinned})
    except (tools.ToolExecutionError, OSError) as exc:
        raise PublicationBlocked('Push reply lost. Verify the remote revision on Continue.') from exc
    if _git(cwd, 'ls-remote', '--refs', url, ref).split() != [op['sha'], ref]:
        raise PublicationBlocked('Git did not confirm the requested remote revision. Inspect the branch.')
    journal(op, 'confirm')
    return result


def _merge(arguments, execute):
    match = re.fullmatch(r'gh pr merge ([1-9][0-9]*) --repo ([\w.-]+/[\w.-]+) '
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
        if status != 'exit_code=0' or data['state'] != 'MERGED' or data['headRefOid'] != sha:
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


def _github_operation(name, args, call, allowed):
    repo = {field: args.get(field) for field in ('owner', 'repo')}
    if not all(isinstance(value, str) and value for value in repo.values()):
        raise tools.ToolInputError('Repository owner and name are required.')
    op = {'action': name, 'repo': (repo['owner'] + '/' + repo['repo']).lower()}
    if name in {'add_comment_to_pending_review', 'pull_request_review_write'}:
        if type(args.get('pullNumber')) is not int or not isinstance(args.get('method', ''), str):
            raise tools.ToolInputError('A numeric pullNumber and valid review method are required.')
        if 'pull_request_read' not in allowed:
            raise tools.ToolInputError('PR read permission is required for review publication.')
        sha = _revision(call, 'pull_request_read', {**repo, 'pullNumber': args.get('pullNumber'), 'method': 'get'})
        if args.get('commitID', sha) != sha:
            raise PublicationBlocked('Review revision differs from current PR head. Review the current revision.')
        op.update(target=str(args['pullNumber']) + ':' + args.get('method', 'comment'), sha=sha)
    else:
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
    if name in {'add_comment_to_pending_review', 'pull_request_review_write', 'create_or_update_file'}:
        op['digest'] = hashlib.sha256(json.dumps(args, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return op


def github_publication(name, args, call, allowed):
    """Reuse an existing PR and never replay an uncertain write on an empty lookup."""
    from .pr_publication import create_or_find

    op = _github_operation(name, args, call, allowed)
    attempted = False

    def send(native, params):
        nonlocal attempted
        if native != name:
            return call(native, params)
        state = journal(op)
        if state == 'unknown':
            raise PublicationBlocked('Earlier GitHub write has an unknown outcome. Inspect remote state before retrying.')
        if state == 'confirmed':
            if name == 'create_pull_request':
                raise PublicationBlocked('Previously created PR no longer appears open. Check its state.')
            return json.dumps({'publication': 'confirmed', 'reused': True, 'revision': op['sha']})
        if _github_operation(name, params, call, allowed) != op:
            raise PublicationBlocked('GitHub revision changed after approval. Recheck the new revision.')
        attempted = True
        return call(native, params)

    try:
        result = create_or_find(args, send) if name == 'create_pull_request' else send(name, args)
    except MCPToolError as exc:
        if not attempted:
            raise
        raise PublicationBlocked('GitHub write result uncertain. Reconcile remote state before retrying.') from exc
    if attempted:
        journal(op, 'confirm')
    elif name == 'create_pull_request':
        journal(op, 'observed')
    return result
