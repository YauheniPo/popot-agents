"""AX Sessions bridge contract, tested with local stores and a disposable socket."""
import hashlib
import io
import json
import os
import socket
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ax_local.api.ax_runner import AxChat
from ax_local.api.delegation import DelegationService
from ax_local.api.workflow_cards import WorkflowCards, lookup
from popot_agents.orchestrator.recovery import can_continue, continue_run
from popot_agents.orchestrator.session_store import SessionStore
from popot_agents.orchestrator.workflow import WorkflowRun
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
    assert 'canContinue' not in card
    assert [r['id'] for r in card['rows']] == [ROOT, CHILD]
    assert card['rows'][1]['action'] == 'resume'
    assert 'private' not in str(card)
    assert 'content' not in str(card)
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
    assert 'canContinue' not in historical
    assert not historical['current']
    assert historical['run'] == RUN


@pytest.fixture
def planner(api):
    runner = SimpleNamespace(model='fixture', model_parameters={}, proxy_token=None,
                             base_url='https://model.invalid', remote=Mock(return_value={'answer': 'worker started'}))
    roles = {'planner': {'agent': 'fixture', '_ax_role': 'planner', 'tools': []}}
    service = DelegationService(roles, {'max_depth': 2, 'max_calls_per_turn': 3},
                                {'fixture': runner}, api.store, 'http://127.0.0.1:1')
    runner.delegation = service
    service.worker_environment(ROOT, roles['planner'])
    try:
        yield AxChat(runner, 'popot-chat-' + ROOT, 90)
    finally:
        service.close()


@pytest.mark.parametrize('task,question,options,answer,criteria', [
    ('Prepare artifacts/report.md', 'Which columns should it include?', [], 'Size and date', None),
    ('https://github.com/app/engine/pull/42 подготовь к merge, coverage 100 и без issues',
     'Где нужно покрытие 100%?', ['Изменения', 'Весь проект'], 'Изменения',
     {'mode': 'repair', 'coverage_scope': 'patch', 'minimum_coverage': 100, 'issues': True}),
])
def test_model_clarifies_before_work_and_interprets_the_answer(api, planner, task, question, options, answer, criteria):
    workflow = WorkflowRun(POLICY, task)
    runner = planner.runner
    requests = []

    def respond(request, **kwargs):
        payload = json.loads(request.data)
        assert payload['tool_choice'] == 'none'
        data = json.loads(payload['messages'][1]['content'])
        assert data['can_clarify']
        assert data['instructions'] == [task]
        requests.append(data)
        if not data['answers']:
            decision = {'status': 'clarification_required', 'questions': [{'question': question, 'options': options}]}
        else:
            assert data['answers'] == [{'requester': ROOT, 'role': 'planner', 'question': question, 'answer': answer}]
            decision = {'pr': criteria, 'artifacts': []}
        reply = {'choices': [{'message': {'content': json.dumps(decision)}}]}
        return io.BytesIO(json.dumps(reply).encode())

    with patch('urllib.request.urlopen', side_effect=respond):
        with runner.delegation.workflow(ROOT, workflow.deadline, max_turns=4, metadata=workflow.meta):
            result = planner.send(task)
        runner.remote.assert_not_called()
        assert result['outcome']['reason'] == 'user_input_required'
        workflow.record(result, planner.get_checkpoint())
        api.store.save(ROOT, 'fixture', [], 'planner', {'_workflow': workflow.meta})
        card = lookup(api, ROOT, None)
        assert card['canContinue']
        item, = card['questions']
        assert item['question'] == question
        assert item['options'] == options
        saved = api.store.get(ROOT)['roleConfig']['_workflow']
        resumed = continue_run(POLICY, saved, set(), {item['id']: answer})
        with runner.delegation.workflow(ROOT, resumed.deadline, max_turns=4, metadata=resumed.meta):
            planner.send(resumed.continuation(compact=True))
            planner.send('Continue')
    assert len(requests) == 2
    context = runner.remote.call_args.args[1]['run_context']
    assert context['authorization'] == [task]
    assert not context.get('approved_publications')
    assert context['pr_requirements'] == (None if criteria is None else {
        'repository': 'app/engine', 'pullRequest': 42, 'repair': True,
        'coverage_scope': 'patch', 'minimum_coverage': 100, 'issues': True})


def test_first_worker_action_can_ask_without_a_separate_model_round(planner):
    from popot_agents.worker.pi_session import run_session

    task = 'Prepare a report'
    flow = WorkflowRun(POLICY, task)
    question = 'Which columns should it include?'
    call = {'id': 'ask', 'type': 'function', 'function': {
        'name': 'ask_user', 'arguments': json.dumps({'question': question})}}
    reply = {'choices': [{'message': {'tool_calls': [call]}}]}

    def worker(_name, payload, **kwargs):
        context = payload['run_context']
        assert context['interactive']
        assert context['authorization'] == [task]
        assert context['pr_requirements'] is None
        assert not context['artifact_requirements']
        state = {}
        answer = run_session(payload['message'], {'_ax_role': 'planner', 'tools': ['calculate']},
                             state=state, run_context=context)
        return {'answer': answer, 'outcome': state['outcome'], 'checkpoint': state}

    planner.runner.remote.side_effect = worker
    with planner.runner.delegation.workflow(ROOT, flow.deadline, max_turns=4, metadata=flow.meta), \
            patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fixture'}, clear=True), \
            patch('urllib.request.urlopen', return_value=io.BytesIO(json.dumps(reply).encode())) as endpoint:
        result = planner.send(task)
    endpoint.assert_called_once()
    request = json.loads(endpoint.call_args.args[0].data)
    assert {'calculate', 'ask_user'} <= {t['function']['name'] for t in request['tools']}
    assert result['outcome']['reason'] == 'user_input_required'
    assert result['outcome']['questions'][0]['question'] == question


def test_repeated_interpretation_question_stops_before_work_instead_of_prompting_again(planner):
    question = 'Which branch?'
    flow = WorkflowRun(POLICY, 'Review artifacts/report.md')
    flow.meta['user_answers'] = [{'question': question, 'answer': 'main', 'requester': ROOT, 'role': 'planner'}]
    decision = {'status': 'clarification_required', 'questions': [{'question': question}]}
    reply = {'choices': [{'message': {'content': json.dumps(decision)}}]}
    with planner.runner.delegation.workflow(ROOT, flow.deadline, max_turns=4, metadata=flow.meta), \
            patch('urllib.request.urlopen', side_effect=[io.BytesIO(json.dumps(reply).encode()) for _ in range(2)]) as endpoint:
        result = planner.send('Continue')
    assert endpoint.call_count == 2
    assert result['outcome']['reason'] == 'task_interpretation_failed'
    assert 'questions' not in result['outcome']
    planner.runner.remote.assert_not_called()


def test_unresolved_coverage_alone_does_not_invent_a_question(planner):
    task = 'https://github.com/app/engine/pull/42 coverage 100'
    flow = WorkflowRun(POLICY, task)
    criteria = {'mode': 'assess', 'coverage_scope': 'unspecified', 'minimum_coverage': 100, 'issues': True}
    decision = {'pr': criteria, 'artifacts': []}
    reply = {'choices': [{'message': {'content': json.dumps(decision)}}]}
    with planner.runner.delegation.workflow(ROOT, flow.deadline, max_turns=4, metadata=flow.meta), \
            patch('urllib.request.urlopen', return_value=io.BytesIO(json.dumps(reply).encode())):
        planner.send(task)
    req = planner.runner.remote.call_args.args[1]['run_context']['pr_requirements']
    assert req['coverage_scope'] == 'unspecified'
    assert req['minimum_coverage'] == 100
    assert not req['repair']


def test_unattended_task_does_not_add_an_interactive_model_request(planner):
    flow = WorkflowRun(POLICY, 'Check the fixtures')
    flow.meta['github'] = {'event': 'workflow_run'}
    with planner.runner.delegation.workflow(ROOT, flow.deadline, max_turns=4, metadata=flow.meta), \
            patch('urllib.request.urlopen', side_effect=AssertionError('unexpected model request')):
        planner.send(flow.meta['original_task'])
    planner.runner.remote.assert_called_once()


def test_unchanged_rejected_child_revision_stops_offering_paid_continuations(api):
    api.delegation.retained_children.return_value = set()
    previous = api.store.get(ROOT)['roleConfig']['_workflow']
    previous['outcome'].update(reason='delegated_task_blocked', remaining_work=['Verify the revision'],
                               evidence=['PR checked'], errors=['Revision mismatch'])
    child = previous['checkpoint']['failed_delegations'][0][1]
    child.update(resumable=False, target_revision='1' * 40,
                 outcome={'status': 'failed', 'reason': 'child_reconciliation_invalid', 'revision': '2' * 40})
    assert can_continue(previous)
    resumed = continue_run(POLICY, previous, set())
    checkpoint = resumed.meta['checkpoint']
    resumed.record({'answer': 'Still blocked', 'outcome': previous['outcome']}, checkpoint)
    assert resumed.meta['outcome']['reason'] == 'delegated_task_blocked'

    def card():
        api.store.save(ROOT, 'fixture', [], 'planner', {'_workflow': resumed.meta})
        return lookup(api, ROOT, None)

    assert not card()['canContinue']
    assert not can_continue(resumed.meta)
    checkpoint['pr_observations'] = ['a' * 64]
    assert card()['canContinue']
    checkpoint['pr_observations'] = []
    checkpoint['failed_delegations'][0][1]['target_revision'] = '3' * 40
    assert card()['canContinue']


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
            client.sendall(json.dumps({'worker': ROOT, **fields}).encode() + b'\n')
            with client.makefile('rb') as reply:
                return json.load(reply)

    try:
        assert call()[0] == 200
        assert Path(path).stat().st_mode & 0o777 == 0o600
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
            card = call()[1]
            assert card['requestFailed']
            assert card['requestStatus'] == 409
            args = connect.return_value.request.call_args.args
            assert args[:2] == ('POST', '/messages')
            assert json.loads(args[2]) == {'sessionId': ROOT, 'resumeRunId': RUN}
            cards.pending.add(ROOT)
            assert call(resume=RUN)[0] == 409
            assert connect.call_count == 1
    finally:
        cards.shutdown()
        cards.server_close()


def test_lost_continuation_response_is_unknown_and_never_replayed(api, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    api.delegation.retained_children.return_value = set()
    with WorkflowCards('ax.sock', api) as cards, patch('ax_local.api.workflow_cards.HTTPConnection') as connect:
        connection = connect.return_value
        connection.getresponse.return_value.read.side_effect = ConnectionResetError('private detail')
        cards._continue(ROOT, RUN)
        card = cards.dispatch(ROOT)[1]
        assert card['requestFailed']
        assert card['requestStatus'] is None
        assert 'private detail' not in str(card)
        connection.request.assert_called_once()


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
    meta['outcome']['reason'] = 'publication_approval_required'
    api.store.save(ROOT, 'fixture', [], 'planner', {'_workflow': meta})
    grant = SimpleNamespace(session_id=CHILD, root_id=ROOT, role='backend_engineer',
                            config={'tools':['bash']}, run=SimpleNamespace(metadata=meta))
    op = {'action': 'push', 'repo': 'example/project', 'target': 'feature', 'sha': '1' * 40}
    request = {'method': 'claim', 'operation': op}
    meta['authorization'] = [f"/approve push example/project feature {op['sha']}", "New task"]
    pending = publication_request(api.store, grant, request)
    assert pending['state'] == 'pending_approval'
    monkeypatch.chdir(tmp_path)
    with WorkflowCards('workflow-test.sock', api) as bridge:
        assert bridge.dispatch(ROOT, approve=pending['id'], run='old')[0] == 409
        assert bridge.dispatch(ROOT, approve=pending['id'], run=RUN)[0] == 200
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


def test_terminal_card_is_current_root_only_with_checked_revision_and_safe_summary(api, tmp_path, monkeypatch):
    api.delegation.retained_children.return_value = {CHILD}
    sha = '4' * 40
    root = api.store.get(ROOT)['roleConfig']
    root['_workflow']['outcome']['reason'] = 'publication_approval_required'
    root['_workflow']['resumed_from'] = 'a' * 32
    root['_workflow']['original_task'] = '\n  Проверить сборку token=sensitive\nprivate task details'
    api.store.save(ROOT, 'fixture', [], 'planner', root)
    child = api.store.get(CHILD)['roleConfig']
    child['_work_evidence'] = [{'kind': 'checks', 'revision': sha, 'summary': '5 passed', 'status': 'passed'},
                               {'kind': 'checks', 'revision': 'stale', 'summary': '7 passed'}]
    api.store.save(CHILD, 'fixture', [], 'backend_engineer', child)
    item = {'action': 'push', 'repo': 'test/project', 'sha': sha, 'target': 'branch',
            'id': DIGEST, 'state': 'pending_approval', 'requestedRun': RUN, 'requester': CHILD}
    api.store.run_details(ROOT, RUN, lambda d: d.update(publications={DIGEST: item}))
    monkeypatch.chdir(tmp_path)
    with WorkflowCards('terminal.sock', api) as cards:
        status, card = cards.dispatch(ROOT)
        assert status == 200
        assert card['resumedFrom'] == 'a' * 32
        assert card['taskTitle'].startswith('Проверить сборку')
        assert 'sensitive' not in str(card)
        assert 'taskTitle' not in lookup(api, ROOT, AT)
        assert '5 passed' in str(card['checks'])
        assert '7 passed' not in str(card)
        assert 'private' not in str(card)
        assert cards.dispatch(CHILD)[0] == 404
        assert cards.dispatch(ROOT, run='bad', approve=DIGEST)[0] == 409


def test_terminal_title_is_bounded_for_recoverable_stops(api):
    api.delegation.retained_children.return_value = set()
    config = api.store.get(ROOT)['roleConfig']
    assert lookup(api, ROOT, None)['taskTitle'] == 'private task'
    config['_workflow']['outcome']['reason'] = 'publication_approval_required'
    config['_workflow']['original_task'] = 'д' * 141
    api.store.save(ROOT, 'fixture', [], 'planner', config)
    assert lookup(api, ROOT, None)['taskTitle'] == 'д' * 139 + '…'


def test_push_approval_binds_remote_base_and_rejection_to_claiming_run(api):
    from ax_local.api.publications import approve_publication, publication_request

    meta = api.store.get(ROOT)['roleConfig']['_workflow']
    meta.update(publication_owner=CHILD, publication_scope=RUN)
    grant = SimpleNamespace(session_id=CHILD, root_id=ROOT, config={'tools': ['bash']},
                            run=SimpleNamespace(metadata=meta))
    op = {'action': 'push', 'repo': 'example/project', 'target': 'topic', 'sha': '1' * 40}

    def send(base, method='claim'):
        return publication_request(api.store, grant, {'method': method, 'operation': op, 'base': base})

    with pytest.raises(ValueError):
        send('not a revision')
    first = send('2' * 40)
    assert approve_publication(api.store, ROOT, RUN, first['id'])
    assert send('3' * 40)['state'] == 'pending_approval'
    assert approve_publication(api.store, ROOT, RUN, first['id'])
    assert send('3' * 40)['state'] == 'execute'
    with pytest.raises(ValueError):
        send('2' * 40, 'reject')
    meta['run_id'] = 'c' * 32
    with pytest.raises(ValueError):
        send('3' * 40, 'reject')
    assert send('3' * 40)['state'] == 'unknown'


def test_follow_up_push_onto_the_approved_revision_needs_no_second_approval(api):
    from ax_local.api.publications import approve_publication, publication_request

    meta = api.store.get(ROOT)['roleConfig']['_workflow']
    meta.update(publication_owner=CHILD, publication_scope=RUN)
    grant = SimpleNamespace(session_id=CHILD, root_id=ROOT, config={'tools': ['bash']},
                            run=SimpleNamespace(metadata=meta))

    def send(sha, base, method='claim', target='topic', action='push'):
        op = {'action': action, 'repo': 'example/project', 'target': target, 'sha': sha}
        return publication_request(api.store, grant, {'method': method, 'operation': op,
                                                      **({'base': base} if action == 'push' else {})})

    first = send('1' * 40, '0' * 40)
    assert first['state'] == 'pending_approval'
    assert approve_publication(api.store, ROOT, RUN, first['id'])
    assert send('1' * 40, '0' * 40)['state'] == 'execute'
    # An approved but unconfirmed push does not vouch for the next one.
    assert send('2' * 40, '1' * 40)['state'] == 'pending_approval'
    assert send('1' * 40, '0' * 40, 'confirm')['state'] == 'confirmed'

    assert send('3' * 40, '1' * 40)['state'] == 'execute'
    assert send('3' * 40, '1' * 40, 'confirm')['state'] == 'confirmed'
    # Replaying an old acknowledgement must not make a rollback look like the latest push.
    assert send('1' * 40, '0' * 40, 'confirm')['state'] == 'confirmed'
    assert send('7' * 40, '1' * 40)['state'] == 'pending_approval'
    assert send('4' * 40, '3' * 40)['state'] == 'execute'
    # The remote moved, the branch differs, or the action is not a push: ask again.
    assert send('5' * 40, '9' * 40)['state'] == 'pending_approval'
    assert send('6' * 40, '3' * 40, target='other')['state'] == 'pending_approval'
    assert send('3' * 40, None, target='7:squash', action='merge')['state'] == 'pending_approval'


def test_dashboard_socket_is_read_only_even_without_timestamp(api, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    api.delegation.retained_children.return_value = set()
    with WorkflowCards('dashboard.sock', api, dashboard=True) as cards:
        status, card = cards.dispatch(CHILD, AT)
        assert status == 200
        assert not {'pending', 'canContinue', 'requestFailed', 'questions'} & card.keys()
        assert cards.dispatch(CHILD, AT, artifact=[CHILD, DIGEST])[1]['content'] == 'patch'
        assert cards.dispatch(ROOT)[0] == 403
        assert cards.dispatch('pending')[0] == 403
        for at in (None, AT):
            assert cards.dispatch(ROOT, at, resume=RUN)[0] == 403
            assert cards.dispatch(ROOT, at, run=RUN, approve=DIGEST)[0] == 403


def test_expired_network_wait_visible_for_manual_recovery(api, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = api.store.get(ROOT)['roleConfig']
    meta = config['_workflow']
    meta['outcome']['reason'] = 'network_wait_expired'
    meta['networkWaitSeconds'] = 86400
    api.store.save(ROOT, 'fixture', [], 'planner', config)
    with WorkflowCards('terminal.sock', api) as cards:
        rows = cards.dispatch('pending')[1]
        assert [row['root'] for row in rows] == [ROOT]
        assert can_continue(meta)
        assert not continue_run(POLICY, meta, set()).meta.get('networkWaitSeconds')


def test_dashboard_links_old_approval_after_worker_moved_to_resumed_run(api, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    old = api.store.get(ROOT)['roleConfig']['_workflow']
    current = {'run_id': 'new', 'publication_scope': RUN, 'state': 'completed',
               'started_at': '2025-12-02T00:00:00+00:00'}
    api.store.save(ROOT, 'fixture', [], 'planner', {'_workflow': current, '_workflow_runs': [old]})
    api.store.save(CHILD, 'fixture', [], 'qa_engineer', {'_ax_delegation': {
        'root_session_id': ROOT, 'run_id': 'new'}})
    op = dict(requestedRun=RUN, requester=CHILD, state='confirmed')
    api.store.run_details(ROOT, RUN, lambda details: details.update(publications={'a': op}))
    with WorkflowCards('dashboard.sock', api, dashboard=True) as server:
        args = dict(worker='turns', at=[[CHILD, AT, True], [OTHER, AT, False], [ROOT, 1, False]])
        code, rows = server.dispatch(**args)
        assert code == 200
        assert rows == [{'scope': RUN, 'task': 'completed', 'confirmed': True}, None, None]
        current.update(state='blocked', outcome={'reason': 'user_input_required'})
        api.store.save(ROOT, 'fixture', [], 'planner', {'_workflow': current, '_workflow_runs': [old]})
        assert server.dispatch(**args)[1][0]['task'] == 'waiting user'
        assert server.dispatch(**args, resume=True)[0] == 403
        assert server.dispatch(worker='turns', at=[[ROOT, AT]] * 501)[0] == 400
        assert server.dispatch(worker='turns', at=[['bad', 1]])[0] == 400
        op['state'] = 'approved'
        api.store.run_details(ROOT, RUN, lambda details: details.update(publications={'a': op}))
        assert not server.dispatch(**args)[1][0]['confirmed']


def test_invalid_contract_is_corrected_before_any_worker_action(planner):
    task = 'Prepare artifacts/report.md'
    flow = WorkflowRun(POLICY, task)
    requests = []

    def respond(request, **kwargs):
        planner.runner.remote.assert_not_called()
        payload = json.loads(request.data)
        assert payload['tool_choice'] == 'none'
        requests.append(payload['messages'])
        content = 'not JSON' if len(requests) == 1 else '{"pr":null,"artifacts":[]}'
        return io.BytesIO(json.dumps({'choices': [{'message': {'content': content}}]}).encode())

    with planner.runner.delegation.workflow(ROOT, flow.deadline, max_turns=4, metadata=flow.meta), \
            patch('urllib.request.urlopen', side_effect=respond):
        planner.send(task)
    assert len(requests) == 2
    assert requests[1][:2] == requests[0]
    assert 'JSON' in requests[1][-1]['content']
    planner.runner.remote.assert_called_once()


def test_workflow_cards_rejects_approval_without_publication_reason():
    from ax_local.api import workflow_cards

    cards = workflow_cards.WorkflowCards.__new__(workflow_cards.WorkflowCards)
    cards.dashboard = False
    cards.api = SimpleNamespace()
    card = {'root': 'a' * 16, 'run': 'b' * 16,
            'rows': [{'reason': 'user_input_required'}], 'publications': []}
    with patch.object(workflow_cards, 'lookup', return_value=card):
        assert cards.dispatch('a' * 16, approve='b' * 16) == (409, {})


def test_agent_reported_block_shows_the_report_and_resumes_only_by_explicit_choice(api, tmp_path, monkeypatch, capsys):
    from ax_local.terminal_input import follow

    api.delegation.retained_children.return_value = set()
    config = api.store.get(ROOT)['roleConfig']
    meta = config['_workflow']
    decision = {'role': 'planner', 'question': 'Which coverage?', 'answer': 'Patch', 'requester': ROOT}
    report = 'Dependency unavailable. token=sensitive'
    outcome = {'status': 'blocked', 'reason': 'agent_reported', 'remaining_work': ['Confirm recovery'], 'errors': []}
    history = [{'role': 'user', 'content': 'private task'}, {'role': 'assistant', 'content': report}]
    meta.update(user_answers=[decision], authorization=['Inspect only'], publication_scope='earlier',
                pr_requirements={'coverage_scope': 'patch'}, artifact_requirements={},
                checkpoint={'run_id': RUN, 'messages': history, 'outcome': outcome}, outcome=outcome)
    api.store.save(ROOT, 'fixture', history, 'planner', config)
    monkeypatch.chdir(tmp_path)
    with WorkflowCards('terminal.sock', api) as cards:
        status, card = cards.dispatch(ROOT)
        assert status == 200
        assert 'Dependency unavailable' in card['answer']
        assert 'sensitive' not in card['answer']
        assert 'answer' not in lookup(api, ROOT, AT)
        assert card['canContinue']
        assert cards.dispatch('pending')[1][0]['root'] == ROOT
        assert cards.dispatch(ROOT, resume='stale')[0] == 409
        assert cards.dispatch(ROOT, resume=RUN, answers={'q': 'Changed'})[0] == 409
        send = Mock(return_value=card)
        assert follow(ROOT, RUN, io.StringIO('\n'), send) == 2
        send.assert_called_once_with(ROOT)
        assert 'Confirm recovery' in capsys.readouterr().err
        finished = dict(card, run='new', resumedFrom=RUN, rows=[{'status': 'completed', 'role': 'planner'}],
                        canContinue=False, answer='Verified.')
        send = Mock(side_effect=[card, {'status': 'accepted'}, finished])
        assert follow(ROOT, RUN, io.StringIO('1\n'), send) == 0
        assert [c.kwargs for c in send.call_args_list] == [{}, {'resume': RUN}, {}]
    resumed = continue_run(POLICY, meta, set())
    assert resumed.meta['run_id'] != RUN
    assert resumed.meta['user_answers'] == [decision]
    assert resumed.meta['authorization'] == ['Inspect only']
    assert resumed.meta['publication_scope'] == 'earlier'
    assert resumed.meta['pr_requirements'] == meta['pr_requirements']
    assert 'Confirm recovery' in resumed.continuation(compact=True)
    assert 'private task' not in resumed.continuation(compact=True)


def test_agent_reported_recovery_needs_a_blocked_run_and_its_own_checkpoint(api):
    meta = api.store.get(ROOT)['roleConfig']['_workflow']
    meta['outcome'] = {'status': 'blocked', 'reason': 'agent_reported', 'remaining_work': ['Verify status']}
    meta['checkpoint']['run_id'] = RUN
    assert can_continue(meta)
    assert not can_continue({**meta, 'state': 'failed', 'outcome': {**meta['outcome'], 'status': 'failed'}})
    assert not can_continue({**meta, 'checkpoint': {**meta['checkpoint'], 'run_id': 'other'}})
    assert not can_continue({**meta, 'checkpoint': {'run_id': RUN}})
    assert not can_continue({**meta, 'state': 'running'})
