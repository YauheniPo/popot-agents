import json
from unittest.mock import Mock, patch

import pytest

from popot_agents.worker.task_contract import interpret, ContractError
from popot_agents.orchestrator.workflow import WorkflowRun

URL = 'https://github.com/app/engine/pull/42'
REPAIR = {'mode': 'repair', 'coverage_scope': 'patch', 'minimum_coverage': 95, 'issues': True}


def interpret_text(text, pr=None, files=None):
    complete = Mock(return_value=json.dumps({'pr': pr, 'artifacts': files or []}))
    return interpret([text], complete)


@pytest.mark.parametrize('text', ['Отчёт, без правок', 'Faites le nécessaire', '直してください', '🌍'])
def test_model_selects_mode_without_language_routing(text):
    for mode in ('assess', 'repair'):
        req = interpret_text(URL + ' ' + text, dict(REPAIR, mode=mode))['pr_requirements']
        assert req == {'repository': 'app/engine', 'pullRequest': 42, 'repair': mode == 'repair',
                       'coverage_scope': 'patch', 'minimum_coverage': 95, 'issues': True}
    assert interpret_text(URL + ' ' + text)['pr_requirements'] is None


def test_no_identifiable_target_needs_no_model_call():
    model = Mock()
    for task in ('Analyze sales', URL + ' ' + URL + '1', 'prepare PR for merge 98%'):
        assert interpret([task], model)['pr_requirements'] is None
    model.assert_not_called()


@pytest.mark.parametrize('bad', [{'mode': 'publish'}, {'minimum_coverage': 101}, {'minimum_coverage': True},
                                 {'issues': 1}, {'mode': []}, {'repository': 'foreign/project'},
                                 {'readiness_only': 'true'}])
def test_bad_model_output_cannot_change_target_or_claim_authority(bad):
    with pytest.raises(ContractError):
        interpret_text(URL, {**REPAIR, **bad})


def test_invalid_or_unrelated_artifact_fails_closed():
    for item in ({'name': 'other.txt', 'copy': True}, {'name': '../x', 'copy': True},
                 {'name': 'a.txt', 'literal': 'invented'}, {'name': 'a.txt', 'copy': 1}):
        with pytest.raises(ContractError):
            interpret_text('artifacts/a.txt', files=[item])
    with pytest.raises(ContractError):
        interpret([URL], lambda _: 'not JSON')


def test_ax_interprets_once_per_authorization_and_reuses_current_route():
    import io
    from contextlib import nullcontext
    from types import SimpleNamespace
    from ax_local.api.ax_runner import AxChat, AgentRunError

    sid = 'a' * 16
    workflow = WorkflowRun({'total_seconds': 90}, URL)
    run = SimpleNamespace(metadata=workflow.meta, persistent=True, root_id=sid)
    runner = Mock(model='selected', base_url='https://route.invalid/v1', proxy_token=None,
                  model_parameters={'temperature': 0.1}, snapshot_mode='data')
    runner.delegation.turn.side_effect = lambda *a, **k: nullcontext(run)
    runner.delegation.turn_context.side_effect = lambda _: dict(run.metadata)
    runner.remote.return_value = {'answer': 'ok'}
    chat = AxChat(runner, 'popot-chat-' + sid, 90)
    content = json.dumps({'pr': REPAIR, 'artifacts': []})
    response = io.BytesIO(json.dumps({'choices': [{'message': {'content': content}}]}).encode())
    with patch.object(chat, 'resume'), patch('urllib.request.urlopen', return_value=response) as endpoint:
        chat.send(URL)
        chat.send('Continue')
        endpoint.assert_called_once()
        req = endpoint.call_args.args[0]
        assert req.full_url == 'https://route.invalid/v1/chat/completions'
        payload = json.loads(req.data)
        assert payload['model'] == runner.model
        assert payload['temperature'] == 0.1
        assert 'tools' not in payload
        assert json.loads(payload['messages'][1]['content'])['instructions'] == [URL]
        assert runner.remote.call_args.args[1]['run_context']['pr_requirements']['repair']
        workflow.set_authorization([URL, '別の指示'])
        endpoint.side_effect = OSError('private transport error')
        with patch('time.sleep'), pytest.raises(AgentRunError, match='criteria unavailable'):
            chat.send('Continue')
        assert 'pr_requirements' not in workflow.meta
        assert runner.remote.call_count == 2


def test_child_cannot_create_pr_criteria_from_assignment():
    complete = Mock(return_value=json.dumps({'pr': REPAIR, 'artifacts': []}))
    with pytest.raises(ContractError):
        interpret([URL + ' artifacts/output.txt'], complete, artifacts_only=True)


def test_continuation_reuses_contract_until_a_question_is_answered():
    from popot_agents.orchestrator.recovery import continue_run

    policy = {'total_seconds': 90}
    task = URL + ' artifacts/output.txt'
    contract = interpret_text(task, REPAIR, [{'name': 'output.txt', 'copy': True}])
    previous = WorkflowRun(policy, task).meta
    previous.update(contract, checkpoint={}, outcome={'status': 'blocked', 'reason': 'user_input_required',
                    'questions': [{'id': 'q', 'role': 'planner', 'requester': 'root', 'question': 'Scope?'}]})
    resumed = continue_run(policy, previous, set())
    assert resumed.meta['pr_requirements'] == contract['pr_requirements']
    assert resumed.meta['artifact_requirements'] == contract['artifact_requirements']
    clarified = continue_run(policy, previous, set(), {'q': 'Read only'})
    assert 'pr_requirements' not in clarified.meta
    assert 'artifact_requirements' not in clarified.meta
    assert clarified.meta['user_answers'][0]['answer'] == 'Read only'


def test_worker_binds_a_literal_without_a_newline_to_the_assigned_name():
    import hashlib
    from popot_agents.child_results import ChildResults

    contract = interpret_text('artifacts/out.txt 🌍', files=[{'name': 'out.txt', 'literal': '🌍'}])
    children = ChildResults()
    rules = contract['artifact_requirements']
    assert 'final LF' not in dict(children.handoff_errors(rules, {}))['out.txt']
    current = {'out.txt': {'sha256': hashlib.sha256('🌍'.encode()).hexdigest()}}
    assert not list(children.handoff_errors(rules, current))


def test_clarifications_bind_identifiers_and_literal_without_using_agent_questions():
    answers = [{'question': 'Use https://github.com/x/y/pull/9?', 'answer': URL},
               {'question': 'Which artifact?', 'answer': 'artifacts/a.txt'},
               {'question': 'Exact content?', 'answer': '42'}]
    complete = Mock(return_value=json.dumps({'pr': REPAIR, 'artifacts': [{'name': 'a.txt', 'literal': '42'}]}))
    result = interpret(['Prepare my PR and save the result'], complete, answers=answers)
    assert result['pr_requirements']['pullRequest'] == 42
    assert result['artifact_requirements']['a.txt']['literal'] == '42'
    assert interpret(['Review'], complete, answers=[{'question': URL, 'answer': 'Yes'}])['pr_requirements'] is None
    complete.assert_called_once()


def test_contract_retries_rate_limit_and_preserves_offline_signal():
    import io
    from urllib.error import HTTPError
    from popot_agents.worker.task_contract import model_contract

    def request():
        return model_contract([URL], base_url='https://route.invalid/v1', model='selected',
                              headers={'X-Popot-Network-Wait': '1'}, timeout=90, parameters={})

    limited = HTTPError(URL, 429, 'limit', {'Retry-After': '4'}, io.BytesIO())
    content = json.dumps({'pr': REPAIR, 'artifacts': []})
    response = io.BytesIO(json.dumps({'choices': [{'message': {'content': content}}]}).encode())
    with patch('urllib.request.urlopen', side_effect=[limited, response]), patch('time.sleep') as sleep:
        assert request()['pr_requirements']['repair']
        sleep.assert_called_once_with(4)
    offline = HTTPError(URL, 502, 'offline', {'X-Popot-Network': 'offline'}, io.BytesIO())
    with patch('urllib.request.urlopen', side_effect=offline), pytest.raises(ContractError) as caught:
        request()
    assert caught.value.offline


def test_rate_limit_before_pi_can_resume_without_replaying_tools():
    import io
    from contextlib import nullcontext
    from types import SimpleNamespace
    from urllib.error import HTTPError
    from ax_local.api.ax_runner import AxChat
    from popot_agents.orchestrator.recovery import can_continue

    sid = 'a' * 16
    workflow = WorkflowRun({'total_seconds': 90}, URL)
    run = SimpleNamespace(metadata=workflow.meta, persistent=True, root_id=sid)
    runner = Mock(model='selected', base_url='https://route.invalid/v1', proxy_token=None, model_parameters={})
    runner.delegation.turn.side_effect = lambda *a, **k: nullcontext(run)
    chat = AxChat(runner, 'popot-chat-' + sid, 90)
    limited = HTTPError(URL, 429, 'limit', {'Retry-After': '3600'}, io.BytesIO())
    with patch.object(chat, 'resume'), patch('urllib.request.urlopen', side_effect=limited) as endpoint:
        result = chat.send(URL)
    assert result['outcome']['reason'] == 'model_rate_limited'
    workflow.record(result, chat.get_checkpoint())
    assert can_continue(workflow.meta)
    endpoint.assert_called_once()
    runner.remote.assert_not_called()


def test_clarified_pr_scopes_publication_evidence_without_extending_authorization(monkeypatch):
    from popot_agents.worker.pi_session import PiSession, run_session
    monkeypatch.setenv('HARNESS_BASE_URL', 'https://route.invalid/v1')
    monkeypatch.setenv('HARNESS_MODEL', 'selected')
    context = {'authorization': ['Prepare the specified PR'], 'pr_requirements': interpret_text(URL, REPAIR)['pr_requirements'],
               'user_answers': [{'question': 'Use https://github.com/x/y/pull/9?', 'answer': URL}]}
    with patch.object(PiSession, 'run', autospec=True, return_value='ok') as run:
        run_session('Continue', {'tools': []}, state={}, run_context=context)
    session = run.call_args.args[0]
    receipt = {'kind': 'publication', 'callId': 'push', 'observedAt': '2026-01-01T00:00:00Z', 'status': 'observed'}
    session.record_receipt(receipt)
    assert receipt['repository'] == 'app/engine'
    assert receipt['pullRequest'] == 42
    assert [m['content'] for m in session.user_context if m['role'] == 'user'] == context['authorization']


@pytest.mark.parametrize('previous', ['old', 'current'])
def test_worker_contract_cooldown_only_retains_artifacts_from_same_run(monkeypatch, previous):
    import io
    from urllib.error import HTTPError
    from popot_agents.worker.pi_session import PiSession, run_session
    monkeypatch.setenv('HARNESS_BASE_URL', 'https://route.invalid/v1')
    monkeypatch.setenv('HARNESS_MODEL', 'selected')
    context = {'run_id': 'current', 'assignments': ['Prepare artifacts/output.txt']}
    artifacts = [{'name': 'work.txt', 'content': 'saved'}]
    state = {'run_id': previous, 'messages': [{'role': 'user', 'content': 'Old work'}],
             'outcome': {'status': 'partial', 'artifacts': artifacts}}
    limited = HTTPError(URL, 429, 'limit', {'Retry-After': '3600'}, io.BytesIO())
    with patch('urllib.request.urlopen', side_effect=limited), patch.object(PiSession, 'run') as run:
        answer = run_session('Continue', {'tools': []}, state=state, run_context=context, timeout_seconds=90)
    run.assert_not_called()
    assert '429' in answer
    assert state['outcome']['reason'] == 'model_rate_limited'
    assert state['run_id'] == 'current'
    if previous == 'current':
        assert state['outcome']['artifacts'] == artifacts
        assert state['messages']
    else:
        assert 'artifacts' not in state['outcome']
        assert 'messages' not in state


@pytest.mark.parametrize('body', [[], {'choices': [None]}, {'choices': [{'message': 'invalid'}]}])
def test_malformed_provider_envelope_cannot_start_work(body):
    import io
    from popot_agents.worker.task_contract import model_contract
    response = io.BytesIO(json.dumps(body).encode())
    with patch('urllib.request.urlopen', return_value=response) as endpoint, pytest.raises(ContractError):
        model_contract([URL], base_url='https://route.invalid/v1', model='selected',
                       headers={}, timeout=90, parameters={})
    endpoint.assert_called_once()
