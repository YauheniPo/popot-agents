import io
from unittest.mock import patch
from urllib.error import HTTPError

from popot_agents.runtime_config import RUNTIME
from tests import test_agent_reliability


def offline():
    raise HTTPError('http://model', 502, 'offline', {'X-Popot-Network': 'offline'}, io.BytesIO())


def test_offline_generation_checkpoints_completed_tools_and_resumes_once():
    harness = test_agent_reliability.AgentReliabilityTests()
    state = {}
    context = {'session_id': 'a' * 16, 'root_session_id': 'a' * 16,
               'run_id': 'b' * 32, 'network_recovery': True}
    tool = {'tool_calls': [{'id': 'first', 'function': {
        'name': 'calculate', 'arguments': '{"expression":"6*7"}'}}]}

    with patch.dict(RUNTIME['model'], request_retries=0):
        harness.run_sequence([tool, offline, harness.result('partial', remaining=['continue'])],
                             state=state, run_context=context)
    assert state['outcome']['reason'] == 'waiting_for_network'
    assert state['network_pause']['round'] == 2
    assert [m['tool_call_id'] for m in state['messages'] if m['role'] == 'tool'] == ['first']
    _, state, bodies = harness.run_sequence([harness.result()], state=state, run_context=context)
    assert state['outcome']['status'] == 'completed'
    assert [m['tool_call_id'] for m in bodies[0]['messages'] if m['role'] == 'tool'] == ['first']
    assert 'network_pause' not in state


def test_new_run_does_not_inherit_checkout_from_an_unrelated_network_pause():
    harness = test_agent_reliability.AgentReliabilityTests()
    state = {'run_id': 'old', 'messages': [{'role': 'user', 'content': 'Old task'}],
             'outcome': {'status': 'partial', 'reason': 'waiting_for_network'},
             'pr_tree': 'original', 'network_pause': {'directory': 'checkout', 'round': 1,
             'requirements': None, 'artifact_requirements': {}}}

    _, state, _ = harness.run_sequence([offline], state=state,
        run_context={'run_id': 'new', 'network_recovery': True})
    assert state['run_id'] == 'new'
    assert state['outcome']['reason'] == 'waiting_for_network'
    assert 'directory' not in state['network_pause']
    assert 'pr_tree' not in state


def test_workspace_change_or_missing_checkout_stops_before_generation():
    harness = test_agent_reliability.AgentReliabilityTests()
    for current in ('changed', None):
        state = {'messages': [{'role': 'user', 'content': 'Continue the task'}],
                 'outcome': {'status': 'partial', 'reason': 'waiting_for_network'},
                 'pr_tree': 'original', 'network_pause': {'directory': 'checkout', 'round': 1,
                 'requirements': None, 'artifact_requirements': {}}}
        with patch('popot_agents.tools.pr_tree_digest', return_value=current) as digest:
            _, state, bodies = harness.run_sequence([], state=state, run_context={'network_recovery': True})
        assert digest.call_args.args[0] == 'checkout'
        assert state['outcome']['reason'] == 'workspace_changed_during_network_wait'
        assert not bodies


def test_unchanged_checkout_reuses_contract_and_tool_result():
    harness = test_agent_reliability.AgentReliabilityTests()
    state = {'messages': [{'role': 'user', 'content': 'Continue the task'}],
             'outcome': {'status': 'partial', 'reason': 'waiting_for_network'},
             'pr_tree': 'original', 'network_pause': {'directory': 'checkout', 'round': 3,
             'requirements': None, 'artifact_requirements': {}}}
    with patch('popot_agents.tools.pr_tree_digest', return_value='original'), \
         patch('popot_agents.worker.pi_session.model_contract') as interpret:
        _, state, bodies = harness.run_sequence([harness.result()], state=state,
            run_context={'network_recovery': True, 'assignments': ['Prepare artifacts/output.txt']})
    interpret.assert_not_called()
    assert len(bodies) == 1
    assert state['outcome']['status'] == 'completed'


def test_child_initial_contract_can_pause_before_pi_callbacks():
    from popot_agents.worker.pi_session import NetworkSetupUnavailable

    harness = test_agent_reliability.AgentReliabilityTests()
    state = {}

    with harness.assertRaises(NetworkSetupUnavailable):
        harness.run_sequence([offline], state=state,
            run_context={'network_recovery': True, 'assignments': ['Prepare artifacts/output.txt']})
    assert state == {}


def test_repeated_outage_keeps_prior_artifacts_and_round():
    import hashlib

    harness = test_agent_reliability.AgentReliabilityTests()
    artifact = {'name': 'report.txt', 'content': 'saved', 'sha256': hashlib.sha256(b'saved').hexdigest()}
    state = {'messages': [{'role': 'user', 'content': 'Continue the task'}],
             'outcome': {'status': 'partial', 'reason': 'waiting_for_network', 'artifacts': [artifact]},
             'network_pause': {'round': 4, 'requirements': None, 'artifact_requirements': {}}}

    _, state, bodies = harness.run_sequence([offline], state=state, run_context={'network_recovery': True})
    assert len(bodies) == 1
    assert state['network_pause']['round'] == 4
    assert state['outcome']['artifacts'] == [artifact]
