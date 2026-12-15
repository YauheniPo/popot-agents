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
                                 {'issues': 1}, {'mode': []}, {'repository': 'foreign/project'}])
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
        with pytest.raises(AgentRunError, match='criteria unavailable'):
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
