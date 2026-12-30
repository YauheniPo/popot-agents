"""Edge-case coverage for the publication journal and GitHub tool bindings."""
import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from popot_agents import tools
from popot_agents.worker import publication_journal as pj


SHA = 'a' * 40
DIGEST = 'b' * 64


def _http(monkeypatch, status=200, payload=None, error=None):
    conn = SimpleNamespace(
        request=Mock(side_effect=error) if error else Mock(),
        getresponse=lambda: SimpleNamespace(status=status, read=lambda n: json.dumps(payload or {}).encode()),
        close=Mock(),
    )
    monkeypatch.setattr(pj, 'HTTPConnection', lambda *a, **k: conn)
    monkeypatch.setenv('AX_DELEGATION_URL', 'http://journal.test')
    monkeypatch.setenv('AX_DELEGATION_TOKEN', 'token')
    return conn


def test_journal_states_and_errors(monkeypatch):
    monkeypatch.delenv('AX_DELEGATION_URL', raising=False)
    with pytest.raises(pj.PublicationBlocked, match='journal unavailable'):
        pj.journal({'action': 'push'})

    for state, method, message in [
        ('pending_approval', 'claim', 'Approve this exact publication'),
        ('pending_approval', 'reject', 'Git refused the push'),
        ('rejected', 'claim', 'rejected the operation'),
        ('execute', 'confirm', 'rejected the operation'),
    ]:
        _http(monkeypatch, status=200, payload={'state': state})
        with pytest.raises(pj.PublicationBlocked, match=message):
            pj.journal({'action': 'push'}, method)

    _http(monkeypatch, status=200, payload={'state': 'execute'})
    assert pj.journal({'action': 'push'}, preview='p', base='base') == 'execute'
    _http(monkeypatch, status=200, payload={'state': 'confirmed'})
    assert pj.journal({'action': 'push'}, 'confirm') == 'confirmed'
    _http(monkeypatch, status=200, payload={'state': 'unknown'})
    assert pj.journal({'action': 'push'}, 'observe') == 'unknown'
    _http(monkeypatch, status=200, payload={'state': 'execute'})
    assert pj.journal({'action': 'push'}, 'reject') == 'execute'

    _http(monkeypatch, error=OSError('down'))
    with pytest.raises(pj.PublicationBlocked, match='Reconcile remote state'):
        pj.journal({'action': 'push'})


def test_git_helpers_and_repository(monkeypatch):
    monkeypatch.setattr(tools, '_run_command', Mock(side_effect=tools.ToolExecutionError('x')))
    with pytest.raises(pj.PublicationBlocked, match='Git check unavailable'):
        pj._git('/tmp', 'status')

    monkeypatch.setattr(tools, '_run_command',
                        Mock(return_value='exit_code=1\nfatal: Authentication failed for https://x'))
    with pytest.raises(pj.PublicationBlocked, match='Git authentication failed'):
        pj._git('/tmp', 'ls-remote', 'url', 'ref')
    monkeypatch.setattr(tools, '_run_command', Mock(return_value='exit_code=1\nfatal: unable to access x'))
    with pytest.raises(pj.PublicationBlocked, match='Remote revision unavailable'):
        pj._git('/tmp', 'ls-remote', 'url', 'ref')
    with pytest.raises(pj.PublicationBlocked, match='Could not establish Git publication state'):
        pj._git('/tmp', 'status')

    monkeypatch.setattr(tools, '_run_command', Mock(return_value='exit_code=0\n  abc  \n'))
    assert pj._git('/tmp', 'status') == 'abc'

    assert pj._repository('https://github.com/Owner/Repo.git') == 'owner/repo'
    assert pj._repository('/tmp').startswith('local/')
    with pytest.raises(tools.ToolInputError):
        pj._repository('https://token@github.com/owner/repo')


def test_push_plan_validation_and_branch_resolution(monkeypatch, tmp_path):
    monkeypatch.setattr(tools, 'workspace_path', lambda path, allow_root=True: str(tmp_path))
    with pytest.raises(tools.ToolInputError, match='Send only git push origin HEAD:branch'):
        pj._push_plan({'command': 'ls'})
    with pytest.raises(tools.ToolInputError, match='explicit remote'):
        pj._push_plan({'command': 'git push -origin main'})

    calls = []

    def fake_git(_cwd, *args):
        calls.append(args)
        if args[:2] == ('branch', '--show-current'):
            return 'main'
        if args[0] == 'check-ref-format':
            return ''
        if args[0] == 'rev-parse':
            return SHA
        if args[:2] == ('remote', 'get-url'):
            return str(tmp_path)
        raise AssertionError(args)

    monkeypatch.setattr(pj, '_git', fake_git)
    op, cwd, url, ref, pinned, options = pj._push_plan({'command': 'git push origin HEAD'})
    assert op == {'action': 'push', 'repo': pj._repository(str(tmp_path)),
                  'target': 'main', 'sha': SHA}
    assert ref == 'refs/heads/main'
    assert ('branch', '--show-current') in calls
    assert 'git push --porcelain origin ' + SHA + ':refs/heads/main' == pinned

    op2, _, _, _, _, _ = pj._push_plan({'command': 'git push origin feature'})
    assert op2['target'] == 'feature'
    op3, _, _, _, _, _ = pj._push_plan({'command': 'git push origin HEAD:refs/heads/topic'})
    assert op3['target'] == 'topic'


def test_remote_head_preview_and_git_failure(monkeypatch):
    monkeypatch.setattr(pj, '_git', lambda *a: '')
    assert pj._remote_head('/tmp', [], 'url', 'refs/heads/main') == ''
    monkeypatch.setattr(pj, '_git', lambda *a: 'not-a-sha\trefs/heads/main')
    with pytest.raises(pj.PublicationBlocked, match='Unexpected Git remote response'):
        pj._remote_head('/tmp', [], 'url', 'refs/heads/main')
    monkeypatch.setattr(pj, '_git', lambda *a: SHA + '\trefs/heads/main')
    assert pj._remote_head('/tmp', [], 'url', 'refs/heads/main') == SHA

    monkeypatch.setattr(pj, '_git', lambda *a: (_ for _ in ()).throw(pj.PublicationBlocked('x')))
    assert 'Git summary unavailable' in pj._push_preview('/tmp', 'base', {'sha': SHA})
    assert 'Git summary unavailable' in pj._push_preview('/tmp', '', {'sha': SHA})
    monkeypatch.setattr(pj, '_git', lambda *a: 'stats')
    assert pj._push_preview('/tmp', 'base', {'sha': SHA}) == 'Remote HEAD base\nstats'
    assert pj._push_preview('/tmp', '', {'sha': SHA}).startswith('New remote branch')

    assert pj._git_failure('exit_code=0\ntext') is None
    assert pj._git_failure('exit_code=1\n') is None
    assert pj._git_failure('exit_code=1\nfatal: Authentication failed for x') == 'Git authentication failed (exit_code=1)'
    assert pj._git_failure('exit_code=1\nfatal: unable to access x The requested URL returned error: 403') == 'Git access denied (HTTP 403, exit_code=1)'
    assert pj._git_failure('exit_code=1\n!\trefs/heads/main:refs/heads/main\t[remote rejected] x', 'refs/heads/main') == 'Git remote rejected (exit_code=1)'
    assert pj._git_failure('exit_code=1\n!\trefs/heads/main:refs/heads/main\t[rejected] x', 'refs/heads/main') == 'Git rejected (exit_code=1)'
    assert pj._git_failure('exit_code=1\n?\trefs/heads/main:refs/heads/main\t[rejected] x', 'refs/heads/main') is None


def test_shell_publication_flow_branches(monkeypatch):
    monkeypatch.setattr(pj, 'executed_commands', lambda command: [['git', 'push']])
    monkeypatch.setattr(pj, '_publication_command', lambda words: 'push')
    monkeypatch.setattr(pj, '_push_plan', lambda args: (
        {'action': 'push', 'repo': 'o/r', 'target': 'main', 'sha': SHA},
        '/tmp', 'url', 'refs/heads/main', 'pinned', []))
    monkeypatch.setattr(pj, '_remote_head', lambda *a: 'base')
    monkeypatch.setattr(pj, '_push_preview', lambda *a: 'preview')

    calls = []
    monkeypatch.setattr(pj, 'journal', lambda op, method='claim', **kw: calls.append((method, kw)) or 'confirmed')
    with pytest.raises(pj.PublicationBlocked, match='differs from remote HEAD'):
        pj.shell_publication({'command': 'git push'}, Mock())

    # Remote already at the approved commit.
    calls.clear()
    monkeypatch.setattr(pj, '_remote_head', lambda *a: SHA)
    monkeypatch.setattr(pj, 'journal', lambda op, method='claim', **kw: calls.append((method, kw)) or ('confirmed' if method == 'confirm' else 'execute'))
    result = pj.shell_publication({'command': 'git push'}, Mock())
    assert result == 'exit_code=0\nRemote already at ' + SHA + '. No push executed.'
    assert [call[0] for call in calls] == ['claim', 'confirm']

    calls.clear()
    monkeypatch.setattr(pj, 'journal', lambda op, method='claim', **kw: calls.append(method) or 'confirmed')
    pj.shell_publication({'command': 'git push'}, Mock())
    assert calls == ['claim']

    # Push reply is lost.
    monkeypatch.setattr(pj, '_remote_head', lambda *a: 'base')
    monkeypatch.setattr(pj, 'journal', lambda op, method='claim', **kw: 'execute')
    with pytest.raises(pj.PublicationBlocked, match='Push reply lost'):
        pj.shell_publication({'command': 'git push'},
                             Mock(side_effect=tools.ToolExecutionError('lost')))

    # Push did not move the remote to the approved commit; record explicit rejection.
    journals = []
    monkeypatch.setattr(pj, 'journal', lambda op, method='claim', **kw: journals.append((method, kw)) or 'execute')
    monkeypatch.setattr(pj, '_remote_head', lambda *a, **k: 'base')
    with pytest.raises(pj.PublicationBlocked, match='Expected ' + SHA):
        pj.shell_publication({'command': 'git push'}, Mock(
            return_value='exit_code=1\n!\trefs/heads/main:refs/heads/main\t[rejected] x'))
    assert journals[1][0] == 'reject'
    assert journals[1][1]['base'] == 'base'

    # Successful push confirms the journal.
    journals.clear()
    monkeypatch.setattr(pj, '_remote_head', Mock(side_effect=['base', SHA]))
    assert pj.shell_publication({'command': 'git push'}, Mock(return_value='done')) == 'done'
    assert journals[-1][0] == 'confirm'


def test_merge_and_revision_helpers(monkeypatch):
    with pytest.raises(tools.ToolInputError, match='Use GitHub MCP'):
        pj._merge({'command': 'gh pr merge 1'}, Mock())

    op_seen = []
    monkeypatch.setattr(pj, 'journal', lambda op, method='claim', **kw: op_seen.append((op, method)) or 'confirmed')
    assert pj._merge({'command': f'gh pr merge 12 --repo Owner/Repo --match-head-commit {SHA} --merge'},
                     Mock()) == 'exit_code=0\nMerge previously verified. No merge executed.'
    assert op_seen[0][0] == {'action': 'merge', 'repo': 'owner/repo', 'target': '12:merge', 'sha': SHA}

    monkeypatch.setattr(pj, 'journal', lambda op, method='claim', **kw: op_seen.append((op, method)) or 'execute')
    view = 'exit_code=0\n' + json.dumps({'state': 'MERGED', 'headRefOid': SHA})
    execute = Mock(side_effect=['', view])
    assert pj._merge({'command': f'gh pr merge 12 --repo Owner/Repo --match-head-commit {SHA} --merge'},
                     execute) == view
    assert op_seen[-1][1] == 'confirm'

    bad_view = 'exit_code=0\n' + json.dumps({'state': 'OPEN', 'headRefOid': SHA})
    with pytest.raises(pj.PublicationBlocked, match='Merge result unverified'):
        pj._merge({'command': f'gh pr merge 12 --repo Owner/Repo --match-head-commit {SHA} --merge'},
                  Mock(side_effect=['', bad_view]))
    execute = Mock(side_effect=[OSError('down')])
    with pytest.raises(pj.PublicationBlocked, match='Merge result unverified'):
        pj._merge({'command': f'gh pr merge 12 --repo Owner/Repo --match-head-commit {SHA} --merge'},
                  execute)

    call = Mock(return_value='not json')
    with pytest.raises(pj.PublicationBlocked, match='Cannot verify current GitHub revision'):
        pj._revision(call, 'get_commit', {})
    err = Mock(side_effect=pj.MCPToolError('down'))
    with pytest.raises(pj.PublicationBlocked, match='Cannot verify current GitHub revision'):
        pj._revision(err, 'get_commit', {})
    with pytest.raises(pj.PublicationBlocked, match='Invalid GitHub revision'):
        pj._revision(Mock(return_value=json.dumps({'sha': 'short'})), 'get_commit', {})
    assert pj._revision(Mock(return_value=json.dumps({'head': {'sha': SHA}})), 'pull_request_read', {}) == SHA
    assert pj._revision(Mock(return_value=json.dumps({'sha': SHA})), 'get_commit', {}) == SHA


def test_github_operation_validation(monkeypatch):
    with pytest.raises(tools.ToolInputError, match='Repository owner'):
        pj._github_repository({'owner': '', 'repo': 'r'})

    with pytest.raises(tools.ToolInputError, match='numeric pullNumber'):
        pj._review_operation({}, {'owner': 'o'}, {'pullNumber': '1'}, Mock(), {'pull_request_read'})
    with pytest.raises(tools.ToolInputError, match='PR read permission'):
        pj._review_operation({}, {'owner': 'o'}, {'pullNumber': 1}, Mock(), set())
    call = Mock(return_value=json.dumps({'head': {'sha': SHA}}))
    with pytest.raises(pj.PublicationBlocked, match='Review revision differs'):
        pj._review_operation({}, {'owner': 'o'}, {'pullNumber': 1, 'commitID': 'c' * 40}, call,
                             {'pull_request_read'})
    op = {}
    pj._review_operation(op, {'owner': 'o'}, {'pullNumber': 7}, call, {'pull_request_read'})
    assert op == {'target': '7:comment', 'sha': SHA}

    with pytest.raises(tools.ToolInputError, match='Read the source commit'):
        pj._branch_operation({}, {'owner': 'o'}, 'create_branch', {}, Mock(), set())
    with pytest.raises(tools.ToolInputError, match='Provide from_branch'):
        pj._branch_operation({}, {'owner': 'o'}, 'create_branch', {}, Mock(), {'get_commit'})
    with pytest.raises(tools.ToolInputError, match='Provide branch'):
        pj._branch_operation({}, {'owner': 'o'}, 'create_branch', {'from_branch': 'main'},
                             Mock(), {'get_commit'})
    branch_call = Mock(return_value=json.dumps({'sha': SHA}))
    repo = {'owner': 'o', 'repo': 'r'}
    op = {}
    pj._branch_operation(op, repo, 'create_branch', {'from_branch': 'main', 'branch': 'feature'},
                         branch_call, {'get_commit'})
    assert op == {'target': 'feature', 'sha': SHA}

    repo = {'owner': 'o', 'repo': 'r'}
    op = {}
    pj._branch_operation(op, repo, 'create_pull_request',
                         {'head': 'fork:feature', 'base': 'main'}, branch_call, {'get_commit'})
    assert op == {'target': 'fork:feature:main', 'sha': SHA}
    assert repo == {'owner': 'fork', 'repo': 'r'}

    repo = {'owner': 'o', 'repo': 'r'}
    op = {}
    pj._branch_operation(op, repo, 'create_or_update_file',
                         {'branch': 'feature'}, branch_call, {'get_commit'})
    assert op == {'target': 'feature', 'sha': SHA}

    op = pj._github_operation('create_or_update_file',
                              {'owner': 'o', 'repo': 'r', 'branch': 'feature', 'path': 'a'}, branch_call,
                              {'get_commit'})
    assert op['action'] == 'create_or_update_file'
    assert op['digest']
    assert pj._github_operation('add_comment_to_pending_review',
                                {'owner': 'o', 'repo': 'r', 'pullNumber': 2, 'method': 'comment'},
                                call, {'pull_request_read'})['digest']


def test_github_send_branches(monkeypatch):
    op = {'action': 'create_branch', 'repo': 'o/r', 'target': 'b', 'sha': SHA}
    call = Mock(return_value='ok')
    assert pj._github_send('create_branch', 'other', {}, call, set(), op, {}) == 'ok'
    call.assert_called_with('other', {})

    monkeypatch.setattr(pj, 'journal', lambda *a, **k: 'unknown')
    with pytest.raises(pj.PublicationBlocked, match='unknown outcome'):
        pj._github_send('create_branch', 'create_branch', {}, call, set(), op, {})
    monkeypatch.setattr(pj, 'journal', lambda *a, **k: 'confirmed')
    with pytest.raises(pj.PublicationBlocked, match='no longer appears open'):
        pj._github_send('create_pull_request', 'create_pull_request', {}, call, set(), op, {})
    confirmed = pj._github_send('create_branch', 'create_branch', {}, call, set(), op, {})
    assert json.loads(confirmed) == {'publication': 'confirmed', 'reused': True, 'revision': SHA}

    previews = []
    monkeypatch.setattr(pj, 'journal', lambda op_arg, preview=None: previews.append(preview) or 'execute')
    monkeypatch.setattr(pj, '_github_operation', lambda *a: op)
    call = Mock(return_value='done')
    state = {'attempted': False}
    assert pj._github_send('create_or_update_file', 'create_or_update_file',
                           {'path': 'x' * 500}, call, set(), op, state) == 'done'
    assert state['attempted'] is True
    assert previews[0].startswith('File: ')
    assert len(previews[0]) == len('File: ') + 350

    monkeypatch.setattr(pj, '_github_operation', lambda *a: {**op, 'sha': 'b' * 40})
    with pytest.raises(pj.PublicationBlocked, match='revision changed after approval'):
        pj._github_send('create_branch', 'create_branch', {}, call, set(), op, {'attempted': False})


def test_github_publication_errors_and_observed(monkeypatch):
    op = {'action': 'create_pull_request', 'repo': 'o/r', 'target': 'f:b', 'sha': SHA}
    module = ModuleType('popot_agents.worker.pr_publication')
    module.create_or_find = Mock(return_value='pr')
    monkeypatch.setitem(sys.modules, 'popot_agents.worker.pr_publication', module)
    monkeypatch.setattr(pj, '_github_operation', lambda *a: op)
    monkeypatch.setattr(pj, 'journal', Mock())
    assert pj.github_publication('create_pull_request', {}, Mock(), set()) == 'pr'
    pj.journal.assert_called_with(op, 'observed')

    monkeypatch.setattr(pj, '_github_send', lambda *a: (_ for _ in ()).throw(pj.MCPToolError('x')))
    with pytest.raises(pj.MCPToolError):
        pj.github_publication('create_branch', {}, Mock(), set())


def test_github_publication_uncertain_and_attempted(monkeypatch):
    op = {'action': 'create_pull_request', 'repo': 'o/r', 'target': 'f:b', 'sha': SHA}
    module = ModuleType('popot_agents.worker.pr_publication')
    monkeypatch.setitem(sys.modules, 'popot_agents.worker.pr_publication', module)
    monkeypatch.setattr(pj, '_github_operation', lambda *a: op)
    journals = []
    monkeypatch.setattr(pj, 'journal', lambda op_arg, method='claim', **kw: journals.append(method) or 'execute')
    call = Mock(side_effect=pj.MCPToolError('lost'))
    module.create_or_find = lambda args, send: send('create_pull_request', args)
    with pytest.raises(pj.PublicationBlocked, match='write result uncertain'):
        pj.github_publication('create_pull_request', {}, call, set())
    assert journals == ['claim']

    journals.clear()
    call = Mock(return_value='created')
    module.create_or_find = lambda args, send: send('create_pull_request', args)
    assert pj.github_publication('create_pull_request', {}, call, set()) == 'created'
    assert journals == ['claim', 'confirm']


def test_malformed_publication_state_blocks_without_exposing_response(monkeypatch):
    _http(monkeypatch, status=200, payload={'state': ['private-value']})
    with pytest.raises(pj.PublicationBlocked, match='Reconcile remote state') as error:
        pj.journal({'action': 'push'})
    assert 'private-value' not in str(error.value)


def test_new_branch_diff_uses_clone_base_and_never_returns_a_truncated_patch(monkeypatch):
    base = 'b' * 40
    monkeypatch.setattr(pj, '_git', lambda *args: base)
    command = Mock(return_value='exit_code=0\n+new line\n')
    monkeypatch.setattr(pj.tools, '_run_command', command)
    assert pj._push_patch('/tmp', '', SHA) == f'{base}..{SHA}\n+new line\n'
    assert command.call_args.args[0][-3:] == [base, SHA, '--']
    command.return_value = 'exit_code=0\n' + 'э' * (300 * 1024)
    assert pj._push_patch('/tmp', base, SHA) is None
    command.return_value = 'exit_code=1\nprivate diagnostic'
    assert pj._push_patch('/tmp', base, SHA) is None


def test_publication_journal_does_not_trust_a_non_success_response(monkeypatch):
    conn = _http(monkeypatch, status=403, payload={'state': 'execute'})
    with pytest.raises(pj.PublicationBlocked, match='rejected the operation'):
        pj.journal({'action': 'push'})
    conn.close.assert_called_once()
