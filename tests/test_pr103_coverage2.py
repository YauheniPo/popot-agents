"""Coverage for PR-103 validation, planner, readiness and evidence branches."""
import json
import sys
from unittest.mock import patch

import pytest


def test_delegation_plan_validation_and_record_failures():
    from popot_agents.worker.delegation_plan import DelegationPlan
    from popot_agents.tools import ToolInputError

    roles = {'backend_engineer'}
    with pytest.raises(ToolInputError, match='JSON object'):
        DelegationPlan({'id': 'p', 'function': {'arguments': '{'}}, roles, 5)
    payload = json.dumps({'steps': []})
    with pytest.raises(ToolInputError, match='2 to 5 steps'):
        DelegationPlan({'id': 'p', 'function': {'arguments': payload}}, roles, 5)
    step = {'role': 'backend_engineer', 'task': 'work', 'work_key': 'one'}
    payload = json.dumps({'steps': [{**step, 'extra': True}, {**step, 'work_key': 'two'}]})
    with pytest.raises(ToolInputError, match='Use only role'):
        DelegationPlan({'id': 'p', 'function': {'arguments': payload}}, roles, 5)
    payload = json.dumps({'steps': [{**step, 'revision': 'abc'}, {**step, 'work_key': 'two'}]})
    with pytest.raises(ToolInputError, match='full commit SHA'):
        DelegationPlan({'id': 'p', 'function': {'arguments': payload}}, roles, 5)

    call = {'id': 'p', 'function': {'arguments': json.dumps({'steps': [
        step, {**step, 'work_key': 'two'}]})}}
    plan = DelegationPlan(call, roles, 5)
    assert plan.record('one', 'not-json') is None
    assert plan.record('one', json.dumps({'sessionId': 'short'})) is None
    assert plan.sessions == {}


def test_task_contract_validation_errors():
    from popot_agents.worker import task_contract

    empty = set()
    with pytest.raises(task_contract.ContractError, match='Invalid artifact criteria'):
        task_contract._artifacts(None, empty, [])
    with pytest.raises(task_contract.ContractError, match='Invalid artifact criteria'):
        task_contract._artifacts(['bad'], empty, [])
    with pytest.raises(task_contract.ContractError, match='Missing artifact requirement'):
        task_contract._artifacts([{'name': 'a'}], {'a'}, [])
    bad_contract = lambda messages: json.dumps({'bad': 1})
    with pytest.raises(task_contract.ContractError, match='Invalid task criteria'):
        task_contract.interpret(['artifacts/a.txt'], bad_contract)
    with pytest.raises(task_contract.ContractError, match='Task criteria unavailable'):
        task_contract.model_contract(['artifacts/a.txt'], base_url='http://fixture/v1',
                                     model='m', headers={}, timeout=0, parameters={})


def test_pr_readiness_network_wait_and_validation_errors(monkeypatch):
    from popot_agents import pr_readiness as pr

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            raise OSError('down')

        def close(self):
            pass

    monkeypatch.delenv('AX_NETWORK_WAIT', raising=False)
    with patch.object(pr, 'HTTPSConnection', Connection):
        with pytest.raises(OSError, match='down'):
            pr.api('api.github.com', '/x')
    monkeypatch.setenv('AX_NETWORK_WAIT', '1')
    with patch.object(pr, 'HTTPSConnection', Connection), \
         patch.object(pr, 'reachable', return_value=True):
        with pytest.raises(OSError, match='down'):
            pr.api('api.github.com', '/x')

    values = {'new_lines_to_cover': '1', 'new_conditions_to_cover': '0',
              'new_uncovered_lines': '0', 'new_uncovered_conditions': '0',
              'new_coverage': 5}
    assert pr.sonar_coverage(values) is None
    with pytest.raises(ValueError, match='Unexpected Sonar PR'):
        pr._sonar_measures(lambda *args, **kwargs: {'component': {
            'key': 'other', 'pullRequest': '1', 'measures': []}}, 'project', 1)
    with patch.object(pr, 'api', side_effect=RuntimeError('broken')):
        result = pr._sonar_criteria('project', 1, 'a' * 40, 100)
    assert all(value['state'] == 'unknown' for value in result.values())


def test_pr_readiness_main_returns_offline_exit_code(monkeypatch, capsys):
    from popot_agents import pr_readiness as pr

    monkeypatch.setattr(sys, 'argv', ['pr_readiness', 'team/repo', '1',
                                      '--coverage-scope', 'patch'])
    with patch.object(pr, 'readiness', side_effect=pr.OfflineRead('github_api')):
        assert pr.main() == 3
    assert json.loads(capsys.readouterr().out) == {'offline': 'github_api'}
