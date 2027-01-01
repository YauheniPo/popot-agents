"""AX HTTP, A2A, persistent workflow and real local Git. Synthetic model and GitHub replies."""
import io
import json
import os
import shlex
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch
from urllib import request

import pytest

from ax_local.api.delegation import DelegationService, start_a2a_server
from ax_local.api.workflow_cards import WorkflowCards
from popot_agents import tools
from popot_agents.orchestrator.main import create_server
from popot_agents.orchestrator.session_store import SessionStore
from popot_agents.worker.pi_session import run_session
from tests.test_harness_loops import tool_call


@contextmanager
def local_api(directory, requests=None, model=None):
    class Worker:
        container_name = 'local-git'
        supports_run_context = True

        def __init__(self, sid, config):
            self.sid, self.config, self.state = sid, config, {}
            self.env = service.worker_environment(sid, config)

        def restore(self, history, *, checkpoint):
            self.state = checkpoint

        def get_checkpoint(self):
            return self.state

        def send(self, message, timeout_seconds):
            turns = iter([{'tool_calls': [tool_call('send', 'bash', {'command': 'git push origin HEAD:feature'})]},
                          {'content': json.dumps({'status': 'blocked', 'answer': 'Verify the new head',
                              'evidence': ['remote inspected'], 'remaining_work': ['QA'], 'errors': []})}])
            original = request.urlopen

            def respond(req, **kwargs):
                if not req.full_url.startswith('http://model.test/'):
                    return original(req, **kwargs)
                if requests is not None:
                    requests.append(json.loads(req.data)['messages'])
                reply = model(json.loads(req.data)) if model else next(turns)
                return io.BytesIO(json.dumps({'choices': [{'message': reply}]}).encode())

            with service.turn(self.sid, timeout_seconds), patch.dict(os.environ, {
                    **self.env, 'HARNESS_BASE_URL': 'http://model.test/v1', 'HARNESS_MODEL': 'fixture'}), \
                    patch.object(request, 'urlopen', side_effect=respond):
                answer = run_session(message, self.config, state=self.state, timeout_seconds=timeout_seconds,
                                  run_context=service.turn_context(self.sid))
                return {'answer': answer, 'outcome': self.state['outcome']}

        def close(self):
            service.revoke(self.sid)

        def is_alive(self):
            return True

    class Runner:
        def start_chat(self, sid, config, **kwargs):
            return Worker(sid, config)

    store = SessionStore(directory)
    runners = {'test': Runner()}
    roles = {'backend_engineer': {'agent': 'test', '_ax_role': 'backend_engineer',
             'instructions': 'fixture', 'mcpServers': {'github': {}}, 'tools': ['bash'], 'permissions': {'shell': True}}}
    service = DelegationService(roles, {'max_depth': 2, 'max_calls_per_turn': 3}, runners, store, '')
    runners['test'].delegation = service
    a2a = start_a2a_server(service, '127.0.0.1', 0)
    api = create_server(runners, roles=roles, store=store, host='127.0.0.1', port=0, session_dir=directory)
    api.delegation = service
    thread = Thread(target=api.serve_forever, daemon=True)
    thread.start()
    try:
        yield api
    finally:
        api.shutdown()
        thread.join()
        api.server_close()
        a2a.server_close()
        service.close()


def post(api, path, body):
    call = request.Request(f'http://127.0.0.1:{api.server_port}/{path}', data=json.dumps(body).encode(),
                           headers={'Content-Type': 'application/json'})
    with request.urlopen(call, timeout=15) as response:
        return json.load(response)


def test_wrapped_push_uses_approved_commit_and_real_git_status(tmp_path):
    from popot_agents.worker import publication_journal as api

    root = tools.WORKSPACE_ROOT / 'repo'
    remote = tmp_path / 'remote.git'
    root.mkdir()

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=root, text=True).strip()

    git('init', '--bare', str(remote))
    git('init', '-b', 'topic')
    git('remote', 'add', 'origin', str(remote))
    git('-c', 'user.email=test@example.test', '-c', 'user.name=Fixture', 'commit', '--allow-empty', '-m', 'test')
    sha = git('rev-parse', 'HEAD')
    args = {'directory': str(root), 'command': f'cd {root} && git push origin HEAD:fix/topic 2>&1 | tail -3'}
    calls = []

    def execute(params):
        calls.append(params)
        return tools.execute_tool('bash', params, ['bash'])

    with patch.object(api, 'journal', side_effect=api.PublicationBlocked('pending approval')), \
            pytest.raises(api.PublicationBlocked, match='pending approval'):
        api.shell_publication(args, execute)
    assert not calls
    with patch.object(api, 'journal', side_effect=['execute', 'confirmed', 'confirmed']) as journal:
        relative = {'command': 'cd repo && git push origin HEAD:fix/topic 2>&1 | tail -n 3'}
        assert api.shell_publication(relative, execute).startswith('exit_code=0')
        assert journal.call_args_list[0].args[0]['sha'] == sha
        assert 'No push executed' in api.shell_publication(args, execute)
    push, = calls
    assert push['directory'] == str(root.resolve())
    assert push['command'] == f'git push --porcelain origin {sha}:refs/heads/fix/topic'
    assert git('--git-dir', str(remote), 'rev-parse', 'fix/topic') == sha


@pytest.mark.parametrize('command', [
    'cd ../other && git push origin HEAD:topic',
    'git push origin HEAD:topic | tail -3; echo done',
    'git push origin HEAD:topic | tail -3 another-file',
    'git push --force origin HEAD:topic',
    'git commit -am changes && git push origin HEAD:topic',
])
def test_ambiguous_push_never_claims_or_executes(command):
    from popot_agents.worker import publication_journal as api

    with patch.object(api, 'journal') as journal, pytest.raises(tools.ToolInputError):
        api.shell_publication({'command': command}, lambda _: pytest.fail('unexpected execution'))
    journal.assert_not_called()


@pytest.mark.parametrize('args', [
    {'command': 'cd other && git push origin HEAD:topic', 'directory': 'repo'},
    {'command': 'git push origin HEAD:topic', 'directory': 'repo', 'workdir': 'other'},
])
def test_push_rejects_conflicting_directories_before_git(args):
    from popot_agents.worker import publication_journal as api

    with patch.object(api, '_git') as git, pytest.raises(tools.ToolInputError, match='directory'):
        api.shell_publication(args, lambda _: pytest.fail('unexpected execution'))
    git.assert_not_called()


def test_lost_push_ack_then_restart_and_continue_does_not_repeat_write(tmp_path, monkeypatch, request):
    monkeypatch.chdir(tmp_path)
    root = tools.WORKSPACE_ROOT
    remote = tmp_path / 'remote.git'

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=root, text=True).strip()

    git('init', '--bare', str(remote))
    git('init', '-b', 'feature')
    git('remote', 'add', 'origin', str(remote))
    git('-c', 'user.email=fixture@example.test', '-c', 'user.name=Fixture', 'commit', '--allow-empty', '-m', 'fixture')
    old = git('rev-parse', 'HEAD')
    git('push', 'origin', 'HEAD:feature')
    (root / 'change.txt').write_text('private file content')
    git('add', 'change.txt')
    git('-c', 'user.email=fixture@example.test', '-c', 'user.name=Fixture', 'commit', '-m', 'update')
    sha = git('rev-parse', 'HEAD')
    reads = []
    name = 'mcp__github__pull_request_read'

    def read(config, native, args, **kwargs):
        assert native == 'pull_request_read'
        assert args['pullNumber'] == 90
        if args['method'] == 'get_check_runs':
            return '[]'
        head = git('--git-dir', str(remote), 'rev-parse', 'feature')
        reads.append(head)
        return json.dumps({'head': {'sha': head}, 'number': 90})

    schema = {'server': 'github', 'native_name': 'pull_request_read', 'schema': {
        'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
    monkeypatch.setattr('popot_agents.worker.mcp_client.discover_tools', lambda *a, **k: {name: schema})
    monkeypatch.setattr('popot_agents.worker.mcp_client.call_tool', read)
    hook = root / '.git/hooks/pre-push'
    hook.write_text('#!/bin/sh\necho write >> ../attempts\n')
    hook.chmod(0o755)
    directory = tmp_path / 'sessions'
    with local_api(directory) as api, WorkflowCards('workflow.sock', api) as cards:
        start = time.monotonic()
        first = post(api, 'tasks', {'task': 'Publish the feature branch for https://github.com/example/repo/pull/90', 'role': 'backend_engineer'})
        blocked = time.monotonic() - start
        assert first['outcome']['reason'] == 'publication_approval_required'
        assert not (tmp_path / 'attempts').exists()
        sid = first['sessionId']
        workflow = api.store.get(sid)['roleConfig']['_workflow']
        at = datetime.fromisoformat(workflow['started_at']).timestamp()
        item, = cards.dispatch(sid, at)[1]['publications']
        assert item['sha'] == sha
        assert first['inputRunId'] == workflow['run_id']
        assert 'change.txt' in item['preview']
        assert 'private file content' not in item['preview']
        assert cards.dispatch(sid, at, approve=item['id'], run=workflow['run_id'])[0] == 403
        assert cards.dispatch(sid, approve=item['id'], run=workflow['run_id'])[0] == 200

        execute_tool = tools.execute_tool

        def lose_reply(*args, **kwargs):
            execute_tool(*args, **kwargs)
            raise tools.ToolExecutionError('connection lost after push')

        with patch('popot_agents.tools.execute_tool', side_effect=lose_reply):
            second = post(api, 'messages', {'sessionId': sid, 'resumeRunId': workflow['run_id']})
        assert second['outcome']['reason'] == 'publication_uncertain'
        assert git('--git-dir', str(remote), 'rev-parse', 'feature') == sha
        assert cards.dispatch(sid, at)[1]['publications'][0]['state'] == 'unknown'
    root.rename(tmp_path / 'expired-sandbox')
    subprocess.run(['git', 'clone', '-b', 'feature', str(remote), str(root)], check=True)
    (tmp_path / 'expired-sandbox/.git/hooks/pre-push').replace(hook)
    with local_api(directory) as api, WorkflowCards('workflow.sock', api) as cards:
        run = api.store.get(sid)['roleConfig']['_workflow']['run_id']
        post(api, 'messages', {'sessionId': sid, 'resumeRunId': run})
        assert cards.dispatch(sid, at)[1]['publications'][0]['state'] == 'confirmed'
        assert reads[0] == old
        assert reads[-1] == sha
        from popot_agents.worker.verification import acceptance_revision, verified_roles

        receipts = api.store.get(sid)['roleConfig']['_workflow']['checkpoint']['tool_evidence']
        qa = [{'role': 'qa_engineer', 'reportedAt': '2020-01-01T00:00:00Z',
               'outcome': {'status': 'completed', 'revision': old, 'findings': [], 'evidence': ['tests passed']}}]
        target = {'repository': 'example/repo', 'pullRequest': 90}
        revision = acceptance_revision(qa, receipts, target)
        assert revision == sha
        assert 'qa_engineer' in verified_roles(qa, old, require_findings=True)
        assert 'qa_engineer' not in verified_roles(qa, revision, require_findings=True)
        attempts = (tmp_path / 'attempts').read_text().splitlines()
        assert attempts == ['write']
        request.node.user_properties.append(('publication_metrics', {
            'push_attempts': len(attempts), 'duplicate_writes': len(attempts) - 1,
            'seconds_to_block': round(blocked, 3), 'recovered': True}))


def test_review_comment_and_lost_pr_reply_are_not_repeated(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ax_local.api.publications import publication_request
    from popot_agents.worker import publication_journal as journal_api
    from popot_agents.worker.mcp_client import MCPTransportError

    store = SessionStore(tmp_path)
    root = 'b' * 16
    store.save(root, 'test', [], 'backend_engineer', {})
    sha = 'a' * 40
    run = {'run_id': 'c' * 32, 'publication_owner': root,
           'authorization': [f'/approve create_pull_request example/repo feature:main {sha}']}
    allowed = {'pull_request_read', 'add_comment_to_pending_review', 'create_pull_request',
               'list_pull_requests', 'get_commit'}
    grant = SimpleNamespace(session_id=root, root_id=root, run=SimpleNamespace(metadata=run),
                            config={'mcpServers': {'github': {'tools': allowed}}})

    def ledger(op, method='claim'):
        return publication_request(store, grant, {'method': method, 'operation': op})['state']

    monkeypatch.setattr(journal_api, 'journal', ledger)
    writes = []

    def github(name, args):
        if name == 'pull_request_read':
            return json.dumps({'head': {'sha': sha}})
        if name == 'get_commit':
            return json.dumps({'sha': sha})
        if name == 'list_pull_requests':
            return '[{"number": 90}]' if 'create_pull_request' in writes else '[]'
        writes.append(name)
        if name == 'create_pull_request':
            raise MCPTransportError('reply lost')
        return '{"id":12}'

    repo = {'owner': 'example', 'repo': 'repo'}
    for _ in range(2):
        journal_api.github_publication('add_comment_to_pending_review',
            {**repo, 'pullNumber': 90, 'line': 1, 'body': 'private draft', 'path': 'app.py'}, github, allowed)
        result = journal_api.github_publication('create_pull_request',
            {**repo, 'head': 'feature', 'base': 'main', 'title': 'feature'}, github, allowed)
        assert json.loads(result)['number'] == 90
    assert writes == ['add_comment_to_pending_review', 'create_pull_request']
    history = store.run_details(root, run['run_id'])['publications']
    assert 'private draft' not in str(history)
    assert [item['state'] for item in history.values()] == ['confirmed', 'confirmed']


def test_merge_confirmation_requires_readback_and_is_not_replayed(monkeypatch):

    from popot_agents.worker import publication_journal as api

    sha = 'a' * 40
    args = {'command': f'gh pr merge 90 --repo example/repo --match-head-commit {sha} --squash'}
    calls = []
    states = iter(['execute', 'unknown', 'confirmed', 'confirmed'])

    def execute(params):
        calls.append(params['command'])
        if 'pr view' in params['command']:
            return 'exit_code=0\n' + json.dumps({'headRefOid': sha, 'state': 'MERGED'})
        raise tools.ToolExecutionError('reply lost')

    monkeypatch.setattr(api, 'journal', lambda *args: next(states))
    with pytest.raises(api.PublicationBlocked):
        api.shell_publication(args, execute)
    for _ in range(2):
        assert api.shell_publication(args, execute).startswith('exit_code=0')
    assert calls == [args['command'], 'gh pr view 90 --repo example/repo --json state,headRefOid']


def test_terminal_wait_then_continue_against_private_socket_and_local_git(tmp_path, monkeypatch, capsys):
    import socket

    from ax_local.terminal_input import follow

    monkeypatch.chdir(tmp_path)
    root = tools.WORKSPACE_ROOT
    remote = tmp_path / 'fixture.git'

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=root, text=True).strip()

    git('init', '--bare', str(remote))
    git('init', '-b', 'feature')
    git('remote', 'add', 'origin', str(remote))
    (root / 'example.txt').write_text('fixture')
    git('add', 'example.txt')
    git('-c', 'user.email=fixture@example.test', '-c', 'user.name=Fixture', 'commit', '-m', 'fixture')
    sha = git('rev-parse', 'HEAD')
    monkeypatch.setattr('popot_agents.worker.mcp_client.discover_tools', lambda *args, **kw: {})
    requests = []
    with local_api(tmp_path / 'sessions', requests) as api, WorkflowCards('workflow.sock', api) as cards:
        cards.start()

        def send(sid, **fields):
            with socket.socket(socket.AF_UNIX) as sock:
                sock.connect('workflow.sock')
                sock.sendall(json.dumps({'worker': sid, **fields}).encode() + b'\n')
                with sock.makefile('rb') as stream:
                    status, data = json.load(stream)
            assert status in (200, 202)
            return data

        try:
            result = post(api, 'tasks', {'task': 'Publish the feature branch', 'role': 'backend_engineer'})
            sid = result['sessionId']
            assert follow(sid, result['inputRunId'], io.StringIO('0\n'), send) == 2
            assert not git('--git-dir', str(remote), 'branch', '--list', 'feature')
            requests.clear()
            assert follow(sid, None, io.StringIO('1\n0\n'), send) == 2  # approve push, pause before QA
            assert git('--git-dir', str(remote), 'rev-parse', 'feature') == sha
            card = send(sid)
            assert card['canContinue']
            assert card['remaining'] == ['QA']
            item, = card['publications']
            assert item['state'] == 'confirmed'
            assert any('approved_publications' in msg.get('content', '') and sha in msg['content']
                       for msg in requests[0] if msg['role'] == 'system')
            assert 'example.txt' in capsys.readouterr().err
        finally:
            cards.shutdown()


def test_general_question_waits_across_restart_and_only_accepts_current_answer(tmp_path, monkeypatch):
    from urllib.error import HTTPError

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr('popot_agents.worker.mcp_client.discover_tools', lambda *a, **k: {})
    question = 'Which output format?'
    asked = []

    def model(payload):
        assert 'ask_user' in {tool['function']['name'] for tool in payload['tools']}
        asked.append(payload)
        if len(asked) == 1:
            return {'tool_calls': [tool_call('format', 'ask_user', {'question': question, 'options': ['CSV', 'PDF']})]}
        assert 'plain text' in str(payload['messages'])
        return {'content': json.dumps({'status': 'completed', 'answer': 'plain text',
                                      'evidence': ['format selected'], 'remaining_work': [], 'errors': []})}

    directory = tmp_path / 'sessions'
    with local_api(directory, model=model) as api:
        first = post(api, 'tasks', {'task': 'Summarize a story', 'role': 'backend_engineer'})
        assert first['outcome']['reason'] == 'user_input_required'
        assert len(asked) == 1
        sid = first['sessionId']
        item, = first['outcome']['questions']
        assert item['question'] == question
        assert item['requester'] == sid
        assert item['options'] == ['CSV', 'PDF']
        run = first['inputRunId']
    with local_api(directory, model=model) as api, WorkflowCards('workflow.sock', api) as cards:
        card = cards.dispatch(sid)[1]
        assert card['questions'] == [item]
        assert cards.dispatch('pending')[1] == [{'root': sid, 'role': 'backend_engineer',
                   'reason': 'user_input_required', 'taskTitle': 'Summarize a story'}]
        with pytest.raises(HTTPError) as error:
            post(api, 'messages', {'sessionId': sid, 'message': 'unbound reply'})
        assert error.value.code == 409
        assert card['taskTitle'] == 'Summarize a story'
        assert cards.dispatch(sid, resume=run)[0] == 409
        request_body = {'sessionId': sid, 'resumeRunId': run}
        for extra in ({}, {'answers': {'wrong': 'test'}}, {'answers': {item['id']: '  '}}):
            with pytest.raises(HTTPError) as error:
                post(api, 'messages', {**request_body, **extra})
            assert error.value.code in (400, 409)
        assert len(asked) == 1
        reply = {**request_body, 'answers': {item['id']: 'plain text'}}
        result = post(api, 'messages', reply)
        assert result['outcome']['status'] == 'completed'
        with pytest.raises(HTTPError) as error:
            post(api, 'messages', reply)
        assert error.value.code == 409
        assert len(asked) == 2


def test_terminal_collects_a_batch_and_continues_after_another_question(tmp_path, monkeypatch):
    from ax_local.terminal_input import follow

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr('popot_agents.worker.mcp_client.discover_tools', lambda *a, **k: {})
    replies = iter([
        {'tool_calls': [tool_call('q1', 'ask_user', {'question': 'Language?', 'options': ['DE', 'PL']}),
                        tool_call('same', 'ask_user', {'question': 'Language?'}),
                        tool_call('q2', 'ask_user', {'question': 'Topic?'})]},
        {'tool_calls': [tool_call('q3', 'ask_user', {'question': 'Length?'})]},
        {'content': json.dumps({'status': 'completed', 'answer': 'Ready', 'evidence': ['text produced'],
                                'remaining_work': [], 'errors': []})},
    ])
    history = []

    def model(payload):
        history.append(str(payload['messages']))
        return next(replies)

    with local_api(tmp_path / 'sessions', model=model) as api, WorkflowCards('workflow.sock', api) as cards:
        first = post(api, 'tasks', {'task': 'Write a story', 'role': 'backend_engineer', 'disableDelegation': True})
        assert len(first['outcome']['questions']) == 2

        def send(sid, **kwargs):
            status, card = cards.dispatch(sid, **kwargs)
            assert status in (200, 202)
            if status == 202:
                timeout = time.monotonic() + 10
                while cards.pending and time.monotonic() < timeout:
                    time.sleep(.01)
                assert not cards.pending
            return card

        assert follow(first['sessionId'], first['inputRunId'], io.StringIO('2\nmountains\n=100\n'), send) == 0
        assert 'mountains' in history[1]
        assert 'PL' in history[1]
        assert 'mountains' in history[2]
        assert '"answer": "100"' in history[2]
        assert not cards.dispatch('pending')[1]


def test_push_preview_and_rejection_without_tracking_ref(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tools.WORKSPACE_ROOT
    remote = tmp_path / 'remote.git'

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=root, text=True).strip()

    git('init', '--bare', str(remote))
    git('init', '-b', 'feature')
    git('config', 'user.name', 'Fixture')
    git('config', 'user.email', 'fixture@example.test')
    git('commit', '--allow-empty', '-m', 'base')
    base = git('rev-parse', 'HEAD')
    git('push', str(remote), 'HEAD:feature')
    git('remote', 'add', 'origin', str(remote))
    for filename in ('early.txt', 'late.txt'):
        (root / filename).write_text('private content\ntoken=sensitive-fixture\n')
        git('add', filename)
        git('commit', '-m', filename)
    head = git('rev-parse', 'HEAD')
    hook = remote / 'hooks/pre-receive'
    hook.write_text('#!/bin/sh\necho attempt >> attempts\necho private-diagnostic >&2\nexit 1\n')
    hook.chmod(0o755)
    monkeypatch.setattr('popot_agents.worker.mcp_client.discover_tools', lambda *args, **kw: {})
    with local_api(tmp_path / 'sessions') as api, WorkflowCards('workflow.sock', api) as cards:
        first = post(api, 'tasks', {'task': 'Publish the feature branch', 'role': 'backend_engineer'})
        sid = first['sessionId']
        item, = cards.dispatch(sid)[1]['publications']
        assert base in item['preview']
        assert 'early.txt' in item['preview']
        assert 'late.txt' in item['preview']
        from ax_local.terminal_input import choose

        assert 'private content' not in str(item)
        run_id = first['inputRunId']
        assert cards.dispatch(sid, diff=item['id'], run='stale')[0] == 409
        assert cards.dispatch(sid, approve=item['id'], run=run_id, base='f' * 40)[0] == 409
        assert cards.dispatch(sid, diff=item['id'], run=run_id, approve=item['id'])[0] == 409
        assert cards.dispatch(sid, diff=item['id'], run=run_id, at=time.time())[0] == 403
        with patch('ax_local.terminal_input.show') as display:
            assert choose(cards.dispatch(sid)[1], io.StringIO('d1\n0\n'),
                          lambda root, **kw: cards.dispatch(root, **kw)[1]) is None
            output = ' '.join(call.args[0] for call in display.call_args_list)
            assert output.count('+private content') == 2
            assert 'sensitive-fixture' not in output
        assert cards.dispatch(sid)[1]['publications'][0]['state'] == 'pending_approval'
        assert not (remote / 'attempts').exists()

        def approve_and_continue(run):
            assert cards.dispatch(sid, approve=item['id'], run=run)[0] == 200
            return post(api, 'messages', {'sessionId': sid, 'resumeRunId': run})

        second = approve_and_continue(first['inputRunId'])
        assert second['outcome']['reason'] == 'publication_approval_required'
        pending, = cards.dispatch(sid)[1]['publications']
        assert pending['state'] == 'pending_approval'
        assert 'remote rejected' in pending['preview']
        assert 'exit_code=1' in pending['preview']
        assert 'private-diagnostic' not in str(pending)
        assert git('--git-dir', str(remote), 'rev-parse', 'feature') == base
        assert (remote / 'attempts').read_text().splitlines() == ['attempt']
        assert cards.dispatch(sid, resume=second['inputRunId'])[0] == 409
        hook.rename(remote / 'hooks/pre-receive.disabled')
        approve_and_continue(second['inputRunId'])
        assert git('--git-dir', str(remote), 'rev-parse', 'feature') == head
        assert cards.dispatch(sid)[1]['publications'][0]['state'] == 'confirmed'


def test_push_credential_is_scoped_to_github_https_and_role(tmp_path, monkeypatch):
    from popot_agents.worker import publication_journal as api

    monkeypatch.chdir(tmp_path)
    root = tools.WORKSPACE_ROOT
    subprocess.run(['git', 'init', '-b', 'topic'], cwd=root, check=True)
    subprocess.run(['git', 'remote', 'add', 'origin', 'https://github.com/sample/app.git'], cwd=root, check=True)
    subprocess.run(['git', '-c', 'user.email=test@example.test', '-c', 'user.name=test',
                    'commit', '--allow-empty', '-m', 'init'], cwd=root, check=True)
    monkeypatch.setenv('GITHUB_PERSONAL_ACCESS_TOKEN', 'fixture-only')
    monkeypatch.setenv('HARNESS_TOOL_ENV_NAMES_JSON', '["GITHUB_PERSONAL_ACCESS_TOKEN"]')
    monkeypatch.setattr(api, 'journal', lambda *a, **k: 'execute')
    git_commands = []
    original = tools._run_command

    def inspect(command, **kwargs):
        if 'ls-remote' in command:
            git_commands.append(command[:command.index('ls-remote')])
            return 'exit_code=0\n'
        return original(command, **kwargs)

    def push(params):
        command = shlex.split(params['command'])
        git_commands.append(command[:command.index('push')])
        raise tools.ToolExecutionError('reply lost')

    monkeypatch.setattr(tools, '_run_command', inspect)
    with pytest.raises(api.PublicationBlocked, match='reply lost'):
        api.shell_publication({'command': 'git push origin HEAD:topic'}, push)
    assert len(git_commands) == 2
    assert 'fixture-only' not in str(git_commands)

    def fill(prefix, url):
        result = subprocess.run([*prefix, 'credential', 'fill'], cwd=root, env=tools.safe_tool_env(),
                                input=f'url={url}\n\n', capture_output=True, text=True)
        return result.stdout

    for prefix in git_commands:
        assert not fill(prefix, 'https://github.com/sample/other.git')
        assert 'password=fixture-only' in fill(prefix, 'https://github.com/sample/app.git')
        assert not fill(prefix, 'https://github.com.example.org/sample/app.git')
        assert not fill(prefix, 'http://github.com/sample/app.git')
    monkeypatch.setenv('HARNESS_TOOL_ENV_NAMES_JSON', '[]')
    assert not fill(git_commands[-1], 'https://github.com/sample/app.git')


@pytest.mark.parametrize('reply, expected', [
    ("fatal: could not read Username for 'https://github.com': terminal prompts disabled", 'authentication failed'),
    ("fatal: Authentication failed for 'private-diagnostic'", 'authentication failed'),
    ("fatal: unable to access 'private-diagnostic': The requested URL returned error: 403", 'access denied'),
    ('!\tHEAD:refs/heads/topic\t[rejected] (non-fast-forward)', 'rejected'),
    ('!\tHEAD:refs/heads/another\t[remote rejected] (failure)', None),
    ('remote: fatal: Authentication failed for private-diagnostic', None),
    ('fatal: the remote end hung up unexpectedly', None),
])
def test_push_rejection_requires_explicit_refusal_and_redacts_details(reply, expected):
    from popot_agents.worker.publication_journal import _git_failure

    result = _git_failure('exit_code=1\n' + reply, 'refs/heads/topic')
    if expected is None:
        assert result is None
    else:
        assert expected in result
        assert 'private-diagnostic' not in result
        assert 'exit_code=1' in result


def test_terminal_resume_after_initial_network_outage(tmp_path, monkeypatch):
    from popot_agents.orchestrator.workflow import WorkflowRun
    from popot_agents.workflow_config import POLICY

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr('popot_agents.worker.mcp_client.discover_tools', lambda *a, **k: {})
    sid = 'a' * 16
    task = 'Describe the midnight sun'
    meta = WorkflowRun(POLICY, task).meta
    meta.update(state='blocked', checkpoint={}, networkWaitSeconds=86400,
                outcome={'status': 'blocked', 'reason': 'network_wait_expired', 'remaining_work': []})
    requests = []

    def model(payload):
        return {'content': json.dumps({'status': 'completed', 'answer': 'Polar daylight',
                                      'evidence': ['polar daylight described'], 'remaining_work': [], 'errors': []})}

    with local_api(tmp_path / 'sessions', requests, model) as api, WorkflowCards('terminal.sock', api) as cards:
        api.store.save(sid, 'test', [], 'backend_engineer',
                       {'agent': 'test', '_ax_role': 'backend_engineer', 'instructions': 'fixture',
                        '_workflow': meta})
        assert cards.dispatch(sid, resume=meta['run_id'])[0] == 202
        timeout = time.monotonic() + 10
        while cards.pending and time.monotonic() < timeout:
            time.sleep(.01)
        card = cards.dispatch(sid)[1]
        assert card['rows'][0]['status'] == 'completed'
        assert card['resumedFrom'] == meta['run_id']
        assert task in requests[0][-1]['content']
        assert 'Pending CI is unfinished work' not in json.dumps(requests[0])
        assert cards.dispatch(sid, resume=meta['run_id'])[0] == 409


@pytest.mark.parametrize('operation,expected', [('wait_for_chat', 200), ('restore_history', 503)])
def test_manual_resume_retries_only_a_transient_probe(tmp_path, monkeypatch, operation, expected):
    from unittest.mock import Mock

    from popot_agents.orchestrator.main import AgentResumeError, ChatRecord
    from popot_agents.orchestrator.workflow import WorkflowRun
    from popot_agents.workflow_config import POLICY

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr('popot_agents.worker.mcp_client.discover_tools', lambda *a, **k: {})
    sid = 'a' * 16
    meta = WorkflowRun(POLICY, 'Describe the midnight sun').meta
    meta.update(state='blocked', checkpoint={'messages': [{'role': 'user', 'content': meta['original_task']}]},
                outcome={'status': 'blocked', 'reason': 'delegated_task_blocked', 'remaining_work': []})
    config = {'agent': 'test', '_ax_role': 'backend_engineer', 'instructions': 'fixture', '_workflow': meta}
    failure = AgentResumeError('private diagnostic')
    failure.diagnostic = {'operation': operation, 'phase': 'Running', 'probe': 'AX ssh timed out'}
    requests = []

    def model(payload):
        return {'content': json.dumps({'status': 'completed', 'answer': 'Polar daylight',
                                      'evidence': ['polar daylight described'], 'remaining_work': [], 'errors': []})}

    with local_api(tmp_path / 'sessions', requests, model) as api, WorkflowCards('terminal.sock', api) as cards:
        api.store.save(sid, 'test', [], 'backend_engineer', config)
        worker = api.delegation.runners['test'].start_chat(sid, config)
        worker.resume = Mock(side_effect=[failure, None])
        api.live[sid] = ChatRecord('test', worker, [], 'backend_engineer', config)
        cards._continue(sid, meta['run_id'])
        card = cards.dispatch(sid)[1]
        if expected == 200:
            assert card['rows'][0]['status'] == 'completed'
            assert worker.resume.call_count == 2
            assert len(requests) == 1
        else:
            assert card['requestFailed']
            assert card['requestStatus'] == expected
            assert 'private diagnostic' not in str(card)
            assert worker.resume.call_count == 1
            assert not requests


def test_publications_chain_and_repair_skip_paths():
    from ax_local.api import publications

    assert publications._confirmed_chain({}, 'actor', 'run', 'owner/repo', 'base', 'head', approval_revision='head') is False
    records = {'push': {'action': 'push', 'actor': 'actor', 'claimedRun': 'run', 'repo': 'owner/repo',
                        'updated': '2026-01-01', 'target': 'topic', 'state': 'confirmed',
                        'sha': 'head', 'base': 'other'}}
    assert publications._confirmed_chain(records, 'actor', 'run', 'owner/repo', 'base', 'head', approval_revision='head') is False

    receipt = {'sessionId': 'worker', 'role': 'backend_engineer',
               'outcome': {'status': 'completed'}, 'observations': []}
    run = SimpleNamespace(metadata={'publication_owner': 'worker', 'run_id': 'run-1',
                                    'pr_requirements': {'repair': True}}, root_id='root')
    checkpoint = {'failed_delegations': [('key', {'session_id': 'other'})]}
    assert publications.reconcile_repair(SimpleNamespace(), run, checkpoint, receipt,
                                         {'run_id': 'run-1'}) is None
