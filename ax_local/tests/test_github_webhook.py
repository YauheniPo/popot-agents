import hmac
import json
import os
from pathlib import Path
import secrets
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ax_local.api import github_webhook as webhook
from popot_agents.orchestrator.postgres_session_store import PostgresSessionStore
from popot_agents.orchestrator.recovery import continue_run
from popot_agents.orchestrator.workflow import public_workflow
from popot_agents.workflow_config import POLICY
from tests.test_automatic_recovery import resume

REPO = 'owner/project'
SHA = 'a' * 40


def event_data():
    return {'sender': {'login': 'Owner', 'type': 'User'}, 'repository': {'full_name': REPO, 'id': 42},
            'action': 'created', 'comment': {'body': '/ax run', 'id': 87},
            'issue': {'number': 12, 'state': 'open', 'body': 'UNTRUSTED', 'pull_request': {}}}


@pytest.fixture
def listener(monkeypatch, request):
    secret = secrets.token_hex(32)
    monkeypatch.setenv('AX_GITHUB_WEBHOOK_SECRET', secret)
    monkeypatch.setenv('AX_GITHUB_WEBHOOK_USERS', 'owner')
    monkeypatch.setenv('AX_GITHUB_WEBHOOK_REPOSITORY', REPO)
    monkeypatch.delenv('AX_GITHUB_WEBHOOK_AUTOMATIC', raising=False)
    ax = SimpleNamespace(server_address=('127.0.0.1', 0), store=Mock(), roles={'planner': {'agent': 'fixture'}})
    ax.store.enqueue_github.return_value = ('b' * 16, True)
    if getattr(request, 'param', None) == 'automatic':
        monkeypatch.setenv('AX_GITHUB_WEBHOOK_AUTOMATIC', '1')
        ax.roles['qa_engineer'] = json.loads(
            (Path(__file__).resolve().parents[2] / 'config/roles/qa_engineer.json').read_text())
    server = webhook.start(ax, port=0)

    def send(data, delivery=None, event='issue_comment', key=secret, path='/github/webhook', content_type='application/json'):
        raw = json.dumps(data).encode()
        headers = {'Content-Type': content_type, 'X-GitHub-Delivery': delivery or str(uuid.uuid4()),
                   'X-GitHub-Event': event,
                   'X-Hub-Signature-256': 'sha256=' + hmac.digest(key.encode(), raw, 'sha256').hex()}
        connection = HTTPConnection(*server.server_address, timeout=4)
        try:
            connection.request('POST', path, body=raw, headers=headers)
            response = connection.getresponse()
            return response.status, json.load(response)
        finally:
            connection.close()

    try:
        yield ax, send
    finally:
        server.shutdown()
        server.server_close()


def test_listener_is_disabled_unless_explicitly_configured(monkeypatch):
    monkeypatch.delenv('AX_GITHUB_WEBHOOK_SECRET', raising=False)
    assert webhook.start(None) is None
    monkeypatch.setenv('AX_GITHUB_WEBHOOK_SECRET', secrets.token_hex(32))
    monkeypatch.delenv('AX_GITHUB_WEBHOOK_USERS', raising=False)
    with pytest.raises(ValueError):
        webhook.start(None)
    monkeypatch.setenv('AX_GITHUB_WEBHOOK_USERS', 'owner')
    monkeypatch.setenv('AX_GITHUB_WEBHOOK_REPOSITORY', REPO)
    with pytest.raises(ValueError, match='Missing AX role'):
        webhook.start(SimpleNamespace(store=Mock(), roles={}))


def test_failed_signature_unauthorized_sender_and_arbitrary_text_never_queue(listener):
    ax, send = listener
    data = event_data()
    assert send(data, key='invalid')[0] == 403
    assert send(data, content_type='text/plain')[0] == 400
    assert send({}, event='issue_comment')[0] == 400
    assert send(data, path='/messages')[0] == 404
    assert send(data, delivery='bad')[0] == 400
    assert send(data, event='ping') == (200, {'status': 'pong'})
    for changes in [{'sender': {'login': 'other', 'type': 'User'}}, {'sender': {'login': 'owner', 'type': 'Bot'}},
                    {'repository': {'full_name': 'another/project'}}, {'action': 'edited'},
                    {'comment': {'body': '/ax run publish to main'}}, {'issue': {'number': True}}]:
        assert send({**data, **changes}) == (200, {'status': 'ignored'})
    ax.store.enqueue_github.assert_not_called()


def test_enqueues_fixed_task_without_untrusted_content_and_signals_storage_failure(listener):
    ax, send = listener
    data = event_data()
    assert send(data)[0] == 202
    _, _, role, config = ax.store.enqueue_github.call_args.args
    assert role == 'planner'
    meta = config['_workflow']
    assert meta['github']['url'] == 'https://github.com/owner/project/pull/12'
    assert 'UNTRUSTED' not in str(config)
    assert meta['phase'] == 'queued'
    assert meta['turns'] == 0
    resumed = continue_run(POLICY, {**meta, 'checkpoint': {}, 'outcome': {'reason': 'workflow_no_progress'}}, set())
    assert resumed.meta['github'] == meta['github']
    assert ax._workflow_recover_at == 0
    ax.store.enqueue_github.side_effect = OSError('database not available')
    assert send(data)[0] == 503


def test_label_on_issue_and_optional_same_repo_ci_and_reviews():
    data = event_data()
    data['issue'].pop('pull_request')
    labeled = {**data, 'action': 'labeled', 'label': {'name': 'agent:run'}}
    role, request, url = webhook.task('issues', labeled, REPO, {'owner'}, False)
    assert role == 'planner'
    assert url.endswith('/issues/12')
    assert url in request
    assert 'publication approval' in request
    assert 'backend' not in request
    assert 'Delegate' not in request
    assert 'fork PRs' in request
    assert 'Do not merge or deploy' in request
    pr = {'number': 12, 'head': {'sha': SHA, 'repo': {'id': 42}}}
    run = {'id': 123, 'conclusion': 'failure', 'event': 'pull_request', 'head_repository': {'id': 42},
           'pull_requests': [pr], 'head_sha': SHA}
    assert webhook.task('pull_request', {**labeled, 'pull_request': pr}, REPO, {'owner'}, False)[0] == 'planner'
    fork = {**pr, 'head': {'sha': SHA, 'repo': {'id': 12}}}
    assert webhook.task('pull_request', {**labeled, 'pull_request': fork}, REPO, {'owner'}, True) is None
    review = {**data, 'pull_request': pr}
    failed = {**data, 'action': 'completed', 'workflow_run': run}
    for event, body in [('workflow_run', failed), ('pull_request_review_comment', review)]:
        assert webhook.task(event, body, REPO, {'owner'}, False) is None
        role, message, _ = webhook.task(event, body, REPO, {'owner'}, True)
        assert role == 'qa_engineer'
        assert SHA in message
        assert ('123' if event == 'workflow_run' else '87') in message
    for changes in [{'head_repository': {'id': 5}}, {'conclusion': 'success'}, {'head_sha': 'b' * 40},
                    {'pull_requests': []}, {'event': 'push'}]:
        assert webhook.task('workflow_run', {**failed, 'workflow_run': {**run, **changes}}, REPO, {'owner'}, True) is None


@pytest.mark.parametrize('listener', ['automatic'], indirect=True)
def test_automatic_assessment_cannot_start_writers_or_shell(listener):
    ax, send = listener
    data = event_data()

    def comment(sha=SHA, repo=42, source=87):
        pr = {'number': 12, 'head': {'sha': sha, 'repo': {'id': repo}}}
        return send({**data, 'pull_request': pr, 'comment': {'id': source}}, event='pull_request_review_comment')

    for response in (comment(sha=None), comment(repo=77), comment(source=-1)):
        assert response == (200, {'status': 'ignored'})
    ax.store.enqueue_github.assert_not_called()
    assert comment()[0] == 202
    _, _, role, restricted = ax.store.enqueue_github.call_args.args
    assert role == 'qa_engineer'
    config = ax.roles[role]
    assert restricted['_disable_delegation']
    assert not restricted['allowed_roles']
    assert not restricted['permissions']['shell']
    assert restricted['tools'] == ['pr_readiness']
    assert restricted['mcpServers']['github']['url'].endswith('/readonly')
    assert set(restricted['mcpServers']) <= {'github', 'sonarqube'}
    assert 'bash' in config['tools']


@pytest.mark.skipif(not os.getenv('AGENT_TEST_POSTGRES'), reason='requires a PostgreSQL test database')
def test_parallel_redeliveries_create_one_durable_task_across_restart(listener):
    ax, send = listener
    delivery = str(uuid.uuid4())
    data = {**event_data(), 'test_id': uuid.uuid4().hex}
    ax.store = PostgresSessionStore()
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: send(data, delivery), range(4)))
    assert sorted(status for status, _ in responses) == [200, 200, 200, 202]
    sid, = {body['sessionId'] for _, body in responses}
    try:
        ax.store = PostgresSessionStore()
        meta, _ = resume(ax.store, sid)
        assert meta['github']['delivery'] == delivery
        assert meta['turns'] == 1
        summary = next(row for row in ax.store.chat_summaries() if row['sessionId'] == sid)
        assert public_workflow(summary)['github'] == meta['github']
        assert send(data) == (200, {'status': 'duplicate', 'sessionId': sid})
    finally:
        ax.store.delete(sid)
        with ax.store._connect() as conn:
            conn.execute('DELETE FROM agent_github_deliveries WHERE delivery = %s', (delivery,))
