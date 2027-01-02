"""Pi session setup, publication state, PR assessment and turn budgets."""
import os
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from popot_agents import tools
from popot_agents.worker import pi_session
from popot_agents.worker.task_contract import ContractError


def test_turn_request_initialize_coordinator_budget_and_dependency_results(monkeypatch):
    from popot_agents.worker import turn_request

    session = SimpleNamespace(
        role_config={'_disable_delegation': False, '_workflow_coordinator': True,
                     'instructions': 'Base'},
        allowed=set(), extra_tools={},
        run_context={'can_delegate': True, 'budget': {'limit': 10},
                     'dependency_results': {'child': 'result'},
                     'verification_owner': None, 'session_id': 'session'},
        memory_warnings=[], resuming=False, messages=[], state={},
        mcp_servers=set(), reviewer=False, review_progress=None,
        assessment_stage=False, repairing_checkpoint=False,
        deadline=time.monotonic() + 100, schemas=[], final_reserve=0,
        memory=SimpleNamespace(context=lambda seconds: '', dataset=None),
    )
    monkeypatch.setattr(turn_request, 'delegation_instructions', lambda config, tools: 'Delegation.')
    turn_request.initialize(session)
    contents = [message.get('content', '') for message in session.messages]
    assert any('Delegation.' == content for content in contents)
    assert any('Server-delivered dependency results' in content for content in contents)
    assert session.result_contract


def _turn_value(generator):
    with pytest.raises(StopIteration) as stopped:
        next(generator)
    return stopped.value.value


def test_nonfinite_turn_budget_is_rejected():
    with patch.dict(os.environ, {'HARNESS_TURN_TIMEOUT_SECONDS': 'nan'}, clear=False):
        with pytest.raises(ValueError, match='positive and finite'):
            pi_session._turn_budget(None)


def test_session_propagates_a_contract_error():
    memory = Mock()
    with patch.object(pi_session, 'TurnMemory', return_value=memory), \
         patch.object(pi_session, 'PiSession', side_effect=ContractError('bad')):
        with pytest.raises(ContractError):
            pi_session.run_session('task', {'tools': []})


def test_pi_session_initialization_validation(monkeypatch):
    with patch.dict(os.environ, {'HARNESS_BASE_URL': 'ftp://bad', 'HARNESS_MODEL': 'model'}, clear=False):
        memory = Mock()
        deadline = time.monotonic() + 30
        with pytest.raises(ValueError, match='HARNESS_BASE_URL and HARNESS_MODEL are required'):
            pi_session.PiSession('task', {'tools': []}, memory=memory,
                                 deadline=deadline, turn_timeout=10)
    monkeypatch.delenv('MISSING_PROVIDER_KEY', raising=False)
    with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'model',
                                'HARNESS_API_KEY_ENV': 'MISSING_PROVIDER_KEY'}, clear=False), \
         patch.object(pi_session, 'role_policy', return_value={'max_child_recoveries': 3}):
        memory = Mock()
        deadline = time.monotonic() + 30
        with pytest.raises(ValueError, match='required environment variable is missing: MISSING_PROVIDER_KEY'):
            pi_session.PiSession('task', {'tools': []}, memory=memory,
                                 deadline=deadline, turn_timeout=10)


def test_pi_session_artifact_and_local_guards():
    session = pi_session.PiSession.__new__(pi_session.PiSession)
    session.child_results = SimpleNamespace(artifact=Mock(side_effect=ValueError('missing')))
    with pytest.raises(tools.ToolInputError, match='Use an exported artifact name'):
        session.copy_child_artifact({}, timeout_seconds=1)
    with pytest.raises(tools.ToolInputError, match='missing'):
        session.copy_child_artifact({'name': 'x'}, timeout_seconds=1)
    session.deadline = time.monotonic() - 1
    session.final_reserve = 0
    with pytest.raises(tools.ToolInputError, match='time reserved for the final answer'):
        session.read_local({'path': 'x'})
    session.requirements = None
    assert session.scoped_assessment([], None) is None


def _publication_session(seconds, run_context=None):
    session = pi_session.PiSession.__new__(pi_session.PiSession)
    session.requirements = None
    session.user_context = []
    session.needs_readback = False
    session.recovery_target = None
    session.refresh_attempted = set()
    session.tool_seconds = lambda: seconds
    name = 'mcp__github__pull_request_read'
    session.mcp_tools = {name: {'server': 'github', 'native_name': 'get'}}
    session.mcp_servers = {'github': {}}
    session.messages = []
    session.record_receipt = Mock()
    session.run_context = run_context or {}
    session.publication_state = Mock(return_value=({'observedAt': 't', 'callId': 'c'}, None, None))
    return session


def test_publication_guidance_is_retained_and_offline_reads_pause():
    target = {'repository': 'o/r', 'pullRequest': 103}
    session = _publication_session(0)
    with patch.object(pi_session, 'requested_pull_request', return_value=target), \
         patch.object(pi_session, 'render_prompt', return_value='prompt'):
        session.refresh_publication()
    assert session.publication_guidance == 'prompt'

    session = _publication_session(5, {'network_recovery': True})
    error = pi_session.mcp_client.MCPToolError('offline')
    with patch.object(pi_session, 'requested_pull_request', return_value=target), \
         patch.object(pi_session.mcp_client, 'call_tool', side_effect=error), \
         patch.object(pi_session.mcp_client, 'offline_service', return_value='offline-service') as offline:
        assert session.refresh_publication() == 'offline-service'
    offline.assert_called_once_with('github', {'github': {}}, error)


@pytest.mark.parametrize('feedback', [None, {'cycle': 'original', 'revision': 'a' * 40}])
def test_partial_trial_is_preserved_and_only_verified_feedback_survives_resume(feedback):
    from tests.test_agent_reliability import AgentReliabilityTests

    helper = AgentReliabilityTests()
    trial = {'cycle': 'original'}
    role = {'tools': [], '_harness2_trial': trial}
    with patch('popot_agents.worker.harness2.verified_trial', return_value=feedback) as verify:
        _, state, _ = helper.run_sequence([helper.result('partial', remaining=['Check output'])], role=role)
        assert state['harness2_trial'] == trial
        verify.assert_not_called()
        helper.run_sequence([helper.result()], role={'tools': []}, state=state)
    verify.assert_called_once()
    assert verify.call_args.args[1] == trial
    assert 'harness2_trial' not in state
    assert state.get('harness2_feedback') == feedback


def test_assigned_checkout_requires_repair_authority():
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_async_delegation import call

    helper = AgentReliabilityTests()
    role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash'],
            'permissions': {'shell': True, 'workspace': 'persistent', 'internet': True}}
    with patch.object(pi_session, 'prepare_pr_checkout') as checkout:
        _, _, bodies = helper.run_sequence([call('git_clone', {'assigned_pr': True}), helper.result()], role=role)
    checkout.assert_not_called()
    assert 'No authorized PR checkout' in str(bodies[1]['messages'])


@pytest.fixture
def resumed_repair():
    role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash'],
            'permissions': {'shell': True, 'workspace': 'persistent', 'internet': True}}
    context = {'pr_requirements': {'repository': 'example/repo', 'pullRequest': 1, 'repair': True,
                                   'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': False}}
    state = {'messages': [{'role': 'user', 'content': 'Fix PR'}], 'auto_pr_checkout': True,
             'outcome': {'status': 'partial'}}
    return {'state': state, 'role': role, 'run_context': context}


def test_repair_withdrawn_before_resume_does_not_checkout(resumed_repair):
    from tests.test_agent_reliability import AgentReliabilityTests

    helper = AgentReliabilityTests()
    update = {'id': 'c' * 32, 'message': 'Only explain the previous results.'}
    with patch.object(pi_session, '_pending_interventions', return_value=[update]), \
            patch.object(pi_session.PiSession, 'infer_contract', return_value=(None, {})), \
            patch.object(pi_session, 'prepare_pr_checkout') as checkout:
        _, _, requests = helper.run_sequence([helper.result()], **resumed_repair)
    checkout.assert_not_called()
    assert update['message'] in str(requests[0]['messages'])


def test_failed_checkout_on_resume_retains_only_diagnostic_tools(resumed_repair):
    from tests.test_agent_reliability import AgentReliabilityTests

    helper = AgentReliabilityTests()
    resumed_repair['role']['tools'].append('read_file')
    with patch.object(pi_session, 'prepare_pr_checkout', side_effect=tools.ToolExecutionError('Fetch failed')):
        _, _, requests = helper.run_sequence([helper.result('partial', remaining=['Inspect logs'])], **resumed_repair)
    offered = {schema['function']['name'] for schema in requests[0]['tools']}
    assert 'read_file' in offered
    assert not {'bash', 'git_clone', 'write_file'} & offered


def test_failed_checkout_on_resume_blocks_before_model_without_read_tools(resumed_repair):
    from tests.test_agent_reliability import AgentReliabilityTests

    with patch.object(pi_session, 'prepare_pr_checkout', side_effect=tools.ToolExecutionError('Fetch failed')):
        _, state, requests = AgentReliabilityTests().run_sequence([], **resumed_repair)
    assert not requests
    assert state['outcome']['status'] == 'blocked'
    assert state['outcome']['reason'] == 'pr_checkout_unavailable'
    assert state['outcome']['errors'] == ['Fetch failed']


def test_pi_session_run_resume_read_waiting():
    session = pi_session.PiSession.__new__(pi_session.PiSession)
    session.network_pause = {'retry_read': 'c1', 'round': 2}
    with patch.object(pi_session.tool_calls, 'resume_read', return_value='waiting'):
        assert session.run() == 'waiting'


def test_assessment_is_read_only_and_cannot_complete_without_receipts():
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_async_delegation import call

    helper = AgentReliabilityTests()
    requirements = {'repository': 'o/r', 'pullRequest': 12, 'coverage_scope': 'patch',
                    'minimum_coverage': 100, 'issues': True, 'repair': False}
    context = {'run_id': 'run', 'session_id': 'worker', 'root_session_id': 'root',
               'stage': 'pr_readiness', 'target_revision': 'a' * 40, 'pr_requirements': requirements}
    role = {'_ax_role': 'code_reviewer', 'tools': ['pr_readiness', 'write_file', 'bash']}
    for args in ({'number': 55}, {'minimum_coverage': 0}, {'repository': 'elsewhere/repo'}):
        with patch.object(pi_session.tools, 'execute_tool') as execute:
            _, state, bodies = helper.run_sequence([call('pr_readiness', args), helper.result()],
                                                   run_context=context, role=role, delegate=Mock())
        execute.assert_not_called()
        assert {s['function']['name'] for s in bodies[0]['tools']} == {'pr_readiness'}
        assert state['outcome']['status'] == 'partial'
        assert state['outcome']['reason'] == 'pr_assessment_unavailable'
        assert 'stage=subtask' in ' '.join(state['outcome']['remaining_work'])


def test_assessment_tool_errors_return_to_model_or_network_wait():
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_async_delegation import call

    helper = AgentReliabilityTests()
    context = {'network_recovery': True, 'run_id': 'run', 'stage': 'pr_readiness',
               'session_id': 'worker', 'root_session_id': 'owner', 'pr_requirements': {
                   'repository': 'o/r', 'pullRequest': 12, 'coverage_scope': 'patch',
                   'minimum_coverage': 100, 'issues': True, 'repair': False}}
    role = {'tools': ['pr_readiness']}
    with patch.object(pi_session.tools, 'execute_tool', side_effect=tools.ToolInputError('bad input')):
        _, state, bodies = helper.run_sequence([call('pr_readiness', {}), helper.result()],
                                               run_context=context, role=role)
    assert 'bad input' in str(bodies[1]['messages'])
    assert state['outcome']['status'] == 'partial'
    with patch.object(pi_session.tools, 'execute_tool', side_effect=tools.ReadinessOffline('github')):
        _, state, _ = helper.run_sequence([call('pr_readiness', {})], run_context=context, role=role)
    assert state['network_pause']['retry_read'] == 'call'


def test_pi_session_turn_early_exits_and_forced_final_fallback():
    session = pi_session.PiSession.__new__(pi_session.PiSession)
    session.network_pause = None
    session.max_tool_rounds = 0
    with patch.object(pi_session.turn_result, 'partial_answer', return_value='partial'):
        assert _turn_value(session.turn(3)) == 'partial'

    session = pi_session.PiSession.__new__(pi_session.PiSession)
    session.network_pause = None
    session.max_tool_rounds = 100
    session.ci_watch = None
    session.refresh_publication = Mock(return_value='offline')
    with patch.object(pi_session.turn_result, 'wait_for_network', return_value='waiting') as wait:
        assert _turn_value(session.turn(2)) == 'waiting'
    wait.assert_called_once_with(session, 2, 'offline')

    session = pi_session.PiSession.__new__(pi_session.PiSession)
    session.network_pause = None
    session.max_tool_rounds = 100
    session.ci_watch = None
    session.refresh_publication = Mock(return_value=None)
    session.run_context = None
    session.checkout_error = None
    session.requirements = None
    session.remaining_or_none = lambda: 100
    session.recall_context = ''
    session.final_reserve = 0
    session.turn_timeout = 100
    session.repository_handoff = False
    session.repairing_checkpoint = False
    session.role_config = {}
    session.extra_tools = {}
    session.forced_final = False
    session.invalid_results = 0
    session.output_read_loop = None
    session.review_progress = None

    def completion(*args):
        if not args[2]:
            def first():
                raise pi_session._FinalAnswerRequired()
                yield
            return first()

        def second():
            raise pi_session._NetworkOffline()
            yield
        return second()

    with patch.object(pi_session.turn_request, 'completion', side_effect=completion) as complete, \
         patch.object(pi_session.turn_result, 'wait_for_network', return_value='waiting'):
        assert _turn_value(session.turn(1)) == 'waiting'
    assert complete.call_count == 2


def test_publication_refresh_handles_unclassified_transport_failure():
    target = {'repository': 'o/r', 'pullRequest': 103}
    session = _publication_session(5, {'network_recovery': True})
    error = pi_session.mcp_client.MCPToolError('offline')
    with patch.object(pi_session, 'requested_pull_request', return_value=target), \
         patch.object(pi_session, 'render_prompt', return_value='prompt'), \
         patch.object(pi_session, 'upsert_context'), \
         patch.object(pi_session.mcp_client, 'call_tool', side_effect=error), \
         patch.object(pi_session.mcp_client, 'offline_service', return_value=None), \
         patch.object(pi_session.progress, 'trace_event') as trace:
        assert session.refresh_publication() is None
    trace.assert_called_with('pr_readback_failed', error='offline')


def test_unverified_assessment_result_is_not_a_verdict():
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_async_delegation import call

    helper = AgentReliabilityTests()
    context = {'stage': 'pr_readiness', 'target_revision': 'a' * 40, 'pr_requirements': {
        'repository': 'o/r', 'pullRequest': 12, 'coverage_scope': 'patch',
        'minimum_coverage': 100, 'issues': True, 'repair': False}}
    with patch.object(pi_session.tools, 'execute_tool', return_value='no evidence'):
        _, state, _ = helper.run_sequence([call('pr_readiness', {}), helper.result()],
                                          role={'tools': ['pr_readiness']}, run_context=context)
    assert state['outcome']['reason'] == 'pr_assessment_unavailable'
    assert 'verification_status' not in state['outcome']


@pytest.mark.parametrize('state, context', [
    (None, None),
    ({'messages': [{'role': 'user', 'content': 'task'}]}, {'network_recovery': False}),
])
def test_run_session_propagates_contract_error_without_recovery(state, context):
    memory = Mock()
    session = Mock()
    session.run.side_effect = ContractError('bad')
    with patch.object(pi_session, 'TurnMemory', return_value=memory), \
         patch.object(pi_session, 'PiSession', return_value=session):
        with pytest.raises(ContractError):
            pi_session.run_session('task', {'tools': []}, state=state, run_context=context)
    memory.finish_session.assert_called_once_with(False)
    assert memory.outcome['reason'] == 'execution_error'
