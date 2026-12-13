"""AX Sessions bridge contract, tested with local stores and a disposable socket."""
import hashlib
import json
import socket
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ax_local.api.workflow_cards import WorkflowCards, lookup
from popot_agents.orchestrator.recovery import can_continue, continue_run
from popot_agents.orchestrator.session_store import SessionStore
from popot_agents.workflow_config import POLICY

ROOT, CHILD, OTHER = 'a' * 16, 'b' * 16, 'c' * 16
RUN = '1' * 32
AT = 1750000000
DIGEST = hashlib.sha256(b'patch').hexdigest()


@pytest.fixture
def api(tmp_path):
    store = SessionStore(tmp_path)
    workflow = {'original_task': 'private task', 'state': 'blocked', 'run_id': RUN,
                'started_at': '2025-01-01T10:00:00+00:00', 'finished_at': '2025-12-01T10:00:00+00:00',
                'outcome': {'status': 'blocked', 'reason': 'workflow_no_progress'},
                'checkpoint': {'messages': [{'role': 'tool', 'content': 'private receipt'}],
                               'failed_delegations': [[['qa_engineer', 'check'],
                                   {'session_id': CHILD, 'resumable': True}]]}}
    store.save(ROOT, 'fixture', [], 'planner', {'_workflow': workflow})
    child = {'root_session_id': ROOT, 'parent_session_id': ROOT, 'run_id': RUN,
             'state': 'TASK_STATE_COMPLETED', 'outcome': {'status': 'blocked',
             'artifacts': [{'name': 'patch.txt', 'content': 'patch', 'sha256': DIGEST}]}}
    store.save(CHILD, 'fixture', [], 'qa_engineer', {'_ax_delegation': child})
    store.save(OTHER, 'fixture', [], 'qa_engineer', {'_ax_delegation': {**child, 'run_id': 'other'}})
    return SimpleNamespace(store=store, delegation=Mock(), server_address=('127.0.0.1', 12345))


def test_turn_selection_export_and_retention(api):
    api.delegation.retained_children.return_value = {CHILD}
    card = lookup(api, CHILD, AT)
    assert card['canContinue'] and [r['id'] for r in card['rows']] == [ROOT, CHILD]
    assert card['rows'][1]['action'] == 'resume'
    assert 'private' not in str(card) and 'content' not in str(card)
    assert lookup(api, OTHER, AT) is None
    assert lookup(api, ROOT, 1) is None
    assert lookup(api, ROOT, AT, [OTHER, DIGEST]) is None
    assert lookup(api, ROOT, AT, [CHILD, DIGEST])['content'] == 'patch'
    api.delegation.retained_children.return_value = set()
    assert lookup(api, ROOT, AT)['rows'][1]['action'] == 'replace'
    saved = api.store.get(ROOT)['roleConfig']['_workflow']
    assert continue_run(POLICY, saved, {CHILD}).meta['checkpoint']['failed_delegations'][0][1]['resumable']
    assert not can_continue({**saved, 'checkpoint': {}})
    assert not can_continue({**saved, 'state': 'running'})
    assert not can_continue({**saved, 'outcome': {'reason': 'needs_user_approval'}})
    api.store.save(ROOT, 'fixture', [], 'planner', {'_workflow_runs': [saved],
                   '_workflow': {**saved, 'run_id': '2' * 32, 'started_at': '2026-01-01T00:00:00Z'}})
    historical = lookup(api, ROOT, AT)
    assert not historical['canContinue'] and not historical['current']
    assert historical['run'] == RUN


def test_socket_cannot_send_arbitrary_messages_or_replay_pending_run(api, tmp_path, monkeypatch):
    api.delegation.retained_children.return_value = set()
    monkeypatch.chdir(tmp_path)
    path = 'ax.sock'
    cards = WorkflowCards(path, api)
    cards.start()

    def call(**fields):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(3)
            client.connect(path)
            client.sendall(json.dumps({'worker': ROOT, 'at': AT, **fields}).encode() + b'\n')
            with client.makefile('rb') as reply:
                return json.load(reply)

    try:
        assert call()[0] == 200
        assert call(resume='stale')[0] == 409
        assert call(resume=RUN, message='unexpected')[0] != 202
        with patch('ax_local.api.workflow_cards.HTTPConnection') as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 409
            assert call(resume=RUN)[0] == 202
            for _ in range(100):
                if not cards.pending:
                    break
                time.sleep(.01)
            assert call()[1]['requestFailed']
            args = connect.return_value.request.call_args.args
            assert args[:2] == ('POST', '/messages')
            assert json.loads(args[2]) == {'sessionId': ROOT, 'resumeRunId': RUN}
            cards.pending.add(ROOT)
            assert call(resume=RUN)[0] == 409
            assert connect.call_count == 1
    finally:
        cards.shutdown()
        cards.server_close()


def test_ax_counts_survive_phoenix_outage_and_api_recreation(api, tmp_path):
    from ax_local.api.phoenix import PhoenixTracer
    from tests.test_phoenix_runtime import PhoenixRuntimeTests

    settings = PhoenixRuntimeTests().settings(tmp_path / 'outbox', 'http://127.0.0.1:9')
    tracer = PhoenixTracer(settings, api_key='fixture', store=api.store)
    api.tracer = tracer
    api.delegation.retained_children.return_value = set()
    try:
        with tracer.session(ROOT, 'planner', api.store.get(ROOT)['roleConfig']) as parent:
            tracer.model_span(ROOT, 'fixture').finish()
            with tracer.session(CHILD, 'qa_engineer', api.store.get(CHILD)['roleConfig'], parent_session_id=ROOT):
                tracer.model_span(CHILD, 'fixture').finish()
                tracer.model_span(CHILD, 'fixture').finish()
        api.store = SessionStore(tmp_path)
        card = lookup(api, ROOT, AT)
        assert card['traces'][parent.data['context']['trace_id']] == {ROOT: 1, CHILD: 2}
        assert card['export']['backlog'] == 5
        assert card['export']['lastSuccess'] is None
    finally:
        tracer.close()


def test_publication_requires_exact_revision_and_survives_continue(api, tmp_path, monkeypatch):
    from contextlib import nullcontext

    from ax_local.api.publications import publication_request

    api.delegation.retained_children.return_value = set()
    api.session_lock = lambda sid: nullcontext()
    meta = api.store.get(ROOT)['roleConfig']['_workflow']
    meta['publication_owner'] = CHILD
    grant = SimpleNamespace(session_id=CHILD, root_id=ROOT, role='backend_engineer',
                            config={'tools':['bash']}, run=SimpleNamespace(metadata=meta))
    op = {'action': 'push', 'repo': 'example/project', 'target': 'feature', 'sha': '1' * 40}
    request = {'method': 'claim', 'operation': op}
    meta['authorization'] = [f"/approve push example/project feature {op['sha']}", "New task"]
    pending = publication_request(api.store, grant, request)
    assert pending['state'] == 'pending_approval'
    monkeypatch.chdir(tmp_path)
    with WorkflowCards('workflow-test.sock', api) as bridge:
        assert bridge.dispatch(ROOT, AT, approve=pending['id'], run='old')[0] == 409
        assert bridge.dispatch(ROOT, AT, approve=pending['id'], run=RUN)[0] == 200
    updated = {**request, 'operation': {**op, 'sha': '2' * 40}}
    assert publication_request(api.store, grant, updated)['state'] == 'pending_approval'
    grant.run.metadata = continue_run(POLICY, meta, set()).meta
    grant.run.metadata['publication_owner'] = CHILD
    reopened = SessionStore(tmp_path)
    grant.session_id = OTHER
    with pytest.raises(ValueError, match='outside worker scope'):
        publication_request(reopened, grant, request)
    grant.session_id = CHILD
    with pytest.raises(ValueError, match='unexpected change digest'):
        publication_request(reopened, grant, {**request, 'operation': {**op, 'digest': DIGEST}})
    assert publication_request(reopened, grant, request)['state'] == 'execute'
    assert publication_request(reopened, grant, request)['state'] == 'unknown'
    assert publication_request(reopened, grant, {**request, 'method': 'confirm'})['state'] == 'confirmed'
    assert publication_request(reopened, grant, request)['state'] == 'confirmed'
    with pytest.raises(ValueError):
        publication_request(reopened, grant, {**request, 'method': 'approve'})
