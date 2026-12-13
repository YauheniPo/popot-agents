"""AX HTTP, A2A, persistent workflow and real local Git. Synthetic model and GitHub replies."""
import io
import json
import os
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime
from threading import Thread
from unittest.mock import patch
from urllib import request

from ax_local.api.delegation import DelegationService, start_a2a_server
from ax_local.api.workflow_cards import WorkflowCards
from popot_agents import tools
from popot_agents.orchestrator.main import create_server
from popot_agents.orchestrator.session_store import SessionStore
from popot_agents.worker.http_harness import run_http
from tests.test_harness_loops import tool_call


@contextmanager
def local_api(directory):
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
                return io.BytesIO(json.dumps({'choices': [{'message': next(turns)}]}).encode())

            with service.turn(self.sid, timeout_seconds), patch.dict(os.environ, {
                    **self.env, 'HARNESS_BASE_URL': 'http://model.test/v1', 'HARNESS_MODEL': 'fixture'}), \
                    patch.object(request, 'urlopen', side_effect=respond):
                answer = run_http(message, self.config, state=self.state, timeout_seconds=timeout_seconds,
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
    git('-c', 'user.email=fixture@example.test', '-c', 'user.name=Fixture', 'commit', '--allow-empty', '-m', 'update')
    sha = git('rev-parse', 'HEAD')
    reads = []
    name = 'mcp__github__pull_request_read'

    def read(config, native, args, **kwargs):
        assert native == 'pull_request_read' and args['pullNumber'] == 90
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
        assert cards.dispatch(sid, at, approve=item['id'], run=workflow['run_id'])[0] == 200

        def lose_reply(*args, **kwargs):
            tools.execute_tool(*args, **kwargs)
            raise tools.ToolExecutionError('connection lost after push')

        with patch('popot_agents.worker.http_harness.execute_tool', side_effect=lose_reply):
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
        assert reads[0] == old and reads[-1] == sha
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
    import pytest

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
