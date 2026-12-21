"""Coverage for PR-103 branches in pi_session and turn_result."""
import os
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from popot_agents import tools
from popot_agents.worker import pi_session, turn_result
from popot_agents.worker.task_contract import ContractError


def _turn_value(generator):
    with pytest.raises(StopIteration) as stopped:
        next(generator)
    return stopped.value.value


def test_pi_session_turn_budget_and_contract_error():
    with patch.dict(os.environ, {'HARNESS_TURN_TIMEOUT_SECONDS': 'nan'}, clear=False):
        with pytest.raises(ValueError, match='positive and finite'):
            pi_session._turn_budget(None)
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
    monkeypatch.delenv('PR103_MISSING_KEY', raising=False)
    with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'model',
                                'HARNESS_API_KEY_ENV': 'PR103_MISSING_KEY'}, clear=False), \
         patch.object(pi_session, 'role_policy', return_value={'max_child_recoveries': 3}):
        memory = Mock()
        deadline = time.monotonic() + 30
        with pytest.raises(ValueError, match='required environment variable is missing: PR103_MISSING_KEY'):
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


def test_pi_session_refresh_publication_paths():
    target = {'repository': 'o/r', 'pullRequest': 103}
    session = _publication_session(0)
    with patch.object(pi_session, 'requested_pull_request', return_value=target), \
         patch.object(pi_session, 'render_prompt', return_value='prompt'), \
         patch.object(pi_session, 'upsert_context') as upsert:
        session.refresh_publication()
    upsert.assert_called_once()

    session = _publication_session(5, {'network_recovery': True})
    error = pi_session.mcp_client.MCPToolError('offline')
    with patch.object(pi_session, 'requested_pull_request', return_value=target), \
         patch.object(pi_session.mcp_client, 'call_tool', side_effect=error), \
         patch.object(pi_session.mcp_client, 'offline_service', return_value='offline-service') as offline:
        assert session.refresh_publication() == 'offline-service'
    offline.assert_called_once_with('github', {'github': {}}, error)


def test_pi_session_run_resume_read_waiting():
    session = pi_session.PiSession.__new__(pi_session.PiSession)
    session.network_pause = {'retry_read': 'c1', 'round': 2}
    with patch.object(pi_session.tool_calls, 'resume_read', return_value='waiting'):
        assert session.run() == 'waiting'


def _assessment_session():
    session = pi_session.PiSession.__new__(pi_session.PiSession)
    session.network_pause = None
    session.assessment_stage = True
    session.include_interventions = Mock()
    session.included_intervention_ids = set()
    session.delivered_intervention_ids = set()
    session.requirements = {'repository': 'o/r', 'pullRequest': 103, 'coverage_scope': 'patch',
                            'minimum_coverage': 100, 'issues': True}
    session.allowed = ['pr_readiness']
    session.run_context = {'network_recovery': False, 'target_revision': 'a' * 40}
    session.deadline = time.monotonic() + 60
    session.turn_id = 'turn'
    session.record_receipt = Mock()
    session.scoped_assessment = Mock(return_value=None)
    return session


def test_pi_session_assessment_run_paths():
    session = _assessment_session()
    with patch.object(pi_session.tools, 'execute_tool', return_value='output'), \
         patch.object(pi_session, 'observe_tool_result', return_value=None), \
         patch.object(pi_session.turn_result, 'save_result', return_value='saved') as save:
        assert session.run() == 'saved'
    assert save.call_args.args[2:4] == ('partial', 'pr_assessment_unavailable')

    session = _assessment_session()
    error = tools.ReadinessOffline('down')
    with patch.object(pi_session.tools, 'execute_tool', side_effect=error), \
         patch.object(pi_session.turn_result, 'wait_for_network', return_value='waiting') as wait:
        assert session.run() == 'waiting'
    wait.assert_called_once_with(session, 1, 'down')

    session = _assessment_session()
    with patch.object(pi_session.tools, 'execute_tool', side_effect=tools.ToolInputError('bad')), \
         patch.object(pi_session.turn_result, 'save_result', return_value='saved2') as save:
        assert session.run() == 'saved2'
    assert 'bad' in save.call_args.args[1]


def test_pi_session_turn_early_exits_and_forced_final_fallback():
    session = pi_session.PiSession.__new__(pi_session.PiSession)
    session.network_pause = None
    session.max_tool_rounds = 0
    with patch.object(pi_session.turn_result, 'partial_answer', return_value='partial'):
        assert _turn_value(session.turn(3)) == 'partial'

    session = pi_session.PiSession.__new__(pi_session.PiSession)
    session.network_pause = None
    session.max_tool_rounds = 100
    session.refresh_publication = Mock(return_value='offline')
    with patch.object(pi_session.turn_result, 'wait_for_network', return_value='waiting') as wait:
        assert _turn_value(session.turn(2)) == 'waiting'
    wait.assert_called_once_with(session, 2, 'offline')

    session = pi_session.PiSession.__new__(pi_session.PiSession)
    session.network_pause = None
    session.max_tool_rounds = 100
    session.refresh_publication = Mock(return_value=None)
    session.run_context = None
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
    session.delegated_work_finished = False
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


def test_turn_result_outcome_falsy_report_model_failure():
    session = SimpleNamespace(
        child_results=SimpleNamespace(failed={}, completed={}, resolved={}),
        model_failure='boom', role_config={'_ax_role': 'analyst'}, run_context={},
        tool_evidence=[], user_context=[], current_revision=lambda: None,
        publication_state=lambda target: None, assessment_stage=False, requirements=None,
        owns_verification=False, memory_warnings=[], memory=SimpleNamespace(warnings=[]),
        child_checks=lambda: [], state=None, run_id=None, questions=[])
    with patch.object(turn_result, 'observed_revision', return_value=None), \
         patch.object(turn_result, 'requested_pull_request', return_value=None), \
         patch.object(turn_result, 'unresolved_findings', return_value=[]), \
         patch.object(turn_result, '_export_artifacts') as export:
        outcome = turn_result._outcome(session, 'partial', 'reason', None)
    assert outcome['errors'] == ['boom']
    assert outcome['status'] == 'partial'
    export.assert_called_once()


def test_turn_result_export_handoff_and_input_reason_paths():
    outcome = {'status': 'completed', 'reason': 'answer_returned',
               'verification_status': 'passed', 'remaining_work': [], 'errors': []}
    session = SimpleNamespace(
        repository_handoff=False, export_deadline=time.monotonic() + 10,
        saved_artifacts={},
        child_results=SimpleNamespace(handoff_errors=Mock(return_value=[('artifact', 'missing')])),
        artifact_requirements={}, memory=SimpleNamespace(run_complete=True), sonar_report={})
    with patch.object(turn_result, 'export_artifacts', return_value=[]):
        turn_result._export_artifacts(session, outcome, None)
    assert outcome['status'] == 'partial'
    assert 'verification_status' not in outcome
    assert session.memory.run_complete is False

    reason = next(iter(turn_result.INPUT_REASONS))
    outcome2 = {'status': 'partial', 'reason': reason, 'remaining_work': [], 'errors': []}
    session2 = SimpleNamespace(
        repository_handoff=False, export_deadline=time.monotonic() + 10,
        saved_artifacts={}, child_results=SimpleNamespace(handoff_errors=Mock(return_value=[])),
        artifact_requirements={}, memory=SimpleNamespace(run_complete=True), sonar_report={})
    with patch.object(turn_result, 'export_artifacts',
                      side_effect=turn_result.ArtifactError('failed')):
        turn_result._export_artifacts(session2, outcome2, None)
    assert outcome2['errors']
    assert outcome2['remaining_work']


def test_turn_result_checkpoint_history_limit():
    session = SimpleNamespace(
        role_config={}, messages=[], child_results=SimpleNamespace(snapshot=Mock(return_value={})),
        child_recoveries={}, handoff_recoveries=set(), tool_evidence=[],
        included_intervention_ids=set(), delivered_intervention_ids=set(), user_updates={},
        requirements=None, published_pr=None, auto_checkout=False, sonar_report={}, eval_summary=[], operator_progress={},
        run_id=None, requested_wait=None, review_progress=None, state={},
        memory=SimpleNamespace(scope_changed=False))
    with patch.dict(turn_result.RUNTIME['limits'], {'history_bytes': 10}):
        with pytest.raises(RuntimeError, match='exceeds the history limit'):
            turn_result._checkpoint(session, 'x' * 100, {'status': 'partial'})


def test_turn_result_assess_requirements_branches():
    report = {'remaining_work': []}
    session = SimpleNamespace(
        tool_evidence=[], requirements={'coverage_scope': 'unspecified', 'repair': False},
        child_results=SimpleNamespace(observations=lambda: []),
        scoped_assessment=Mock(return_value=None))
    assert turn_result._assess_requirements(session, None, report, published=False) is False
    assert 'Clarify' in report['remaining_work'][0]

    report2 = {'remaining_work': [], 'verification_status': 'passed'}
    session2 = SimpleNamespace(
        tool_evidence=[], requirements={'coverage_scope': 'patch', 'repair': False},
        child_results=SimpleNamespace(observations=lambda: []),
        scoped_assessment=Mock(return_value={'status': 'failed', 'revision': 'abc', 'summary': 'bad'}))
    assert turn_result._assess_requirements(session2, None, report2, published=True) is False
    assert 'verification_status' not in report2
    assert 'Inspect' in report2['remaining_work'][0]


def test_turn_result_wait_for_network_checkout_directory():
    session = SimpleNamespace(
        memory=SimpleNamespace(run_complete=True, outcome=None), saved_artifacts={},
        forced_final=False, requirements=None, artifact_requirements={},
        checkout={'directory': '/tmp/repo'})
    with patch.object(turn_result, '_checkpoint') as checkpoint:
        answer = turn_result.wait_for_network(session, 2, 'github')
    assert answer == 'Waiting for the github connection to recover.'
    assert checkpoint.call_args.kwargs['network_pause']['directory'] == '/tmp/repo'


def test_turn_result_partial_answer_child_summary_branches():
    child = {'role': 'qa_engineer', 'session_id': 'sid', 'status': 'failed', 'error': 'err',
             'answer': 'x' * 700,
             'outcome': {'evidence': None, 'remaining_work': 'not-a-list'}}
    report = {'evidence': [], 'remaining_work': [], 'errors': []}
    session = SimpleNamespace(
        memory=SimpleNamespace(run_complete=True),
        child_results=SimpleNamespace(failed={('qa_engineer', 'task'): child}, completed={}),
        child_recovery_errors={}, output_read_loop=None, model_failure=None, model_http_status=None,
        final_validation_error=None, recovery_limit=2, state=None)
    with patch.object(turn_result.child_tasks, 'recoverable_children', return_value=[]), \
         patch.object(turn_result, 'save_result', return_value='saved') as save:
        assert turn_result.partial_answer(session, '', report) == 'saved'
    assert 'Incomplete subtasks:' in save.call_args.args[1]
    assert 'x' * 100 in save.call_args.args[1]


def test_turn_result_partial_answer_recoverable_checkpoint():
    report = {'evidence': [], 'remaining_work': [], 'errors': []}
    child = {'role': 'backend_engineer', 'session_id': 'sid'}
    session = SimpleNamespace(
        memory=SimpleNamespace(run_complete=True),
        child_results=SimpleNamespace(failed={}, completed={}),
        child_recovery_errors={}, output_read_loop=None, model_failure=None, model_http_status=None,
        final_validation_error=None, recovery_limit=2, state=None)
    with patch.object(turn_result.child_tasks, 'recoverable_children', return_value=[child]), \
         patch.object(turn_result.child_tasks, 'needs_checkpoint', return_value=True), \
         patch.object(turn_result, 'save_result', return_value='saved'):
        assert turn_result.partial_answer(session, '', report) == 'saved'
    assert any('Resume the existing backend_engineer child with session_id=sid' in item
               for item in report['remaining_work'])


def test_turn_result_finish_answer_empty_paths():
    session = SimpleNamespace(state=None, forced_final=True)
    with patch.object(turn_result, 'partial_answer', return_value='partial') as partial:
        assert turn_result.finish_answer(session, {'content': ''}, {}, 1, 10) == 'partial'
    partial.assert_called_once_with(session)
    session = SimpleNamespace(state=None, forced_final=False)
    with pytest.raises(RuntimeError, match='empty answer'):
        turn_result.finish_answer(session, {'content': None}, {}, 1, 10)


def test_turn_result_capture_memory_zero_attempts():
    memory = SimpleNamespace(
        enabled=True, dataset='ds', memory_progress=Mock(), summary_messages=Mock(return_value=[]),
        client=SimpleNamespace(timeout=None), capture_failed=Mock(), save=Mock())
    session = SimpleNamespace(
        memory=memory, deadline=time.monotonic() + 100, model='m', model_parameters={},
        upstream_host='other', base_url='http://fake', headers={},
        remaining_seconds=lambda: 100)
    with patch.dict(turn_result.MEMORY, {'summary_attempts': 0}):
        turn_result.capture_memory(session, 'answer', 'completed')
    memory.capture_failed.assert_called_once()


def test_pi_session_refresh_publication_offline_service_falls_through():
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


def test_pi_session_assessment_skips_readiness_and_handles_unverified_evidence():
    session = _assessment_session()
    session.requirements = None
    with patch.object(pi_session.turn_result, 'save_result', return_value='saved') as save:
        assert session.run() == 'saved'
    assert 'requires an authorized PR' in save.call_args.args[1]

    session = _assessment_session()
    receipt = {'kind': 'pr_readiness'}
    with patch.object(pi_session.tools, 'execute_tool', return_value='output'), \
         patch.object(pi_session, 'observe_tool_result', return_value=receipt), \
         patch.object(pi_session.turn_result, 'save_result', return_value='saved2') as save:
        assert session.run() == 'saved2'
    assert 'did not verify the assigned revision' in save.call_args.args[1]
    session.record_receipt.assert_called_once_with(receipt)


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


def test_turn_result_contract_rate_limit_preserves_saved_artifacts():
    artifact = {'name': 'report.md', 'content': 'detail'}
    session = SimpleNamespace(state={}, saved_artifacts={'report.md': artifact},
                              memory=SimpleNamespace(outcome=None))
    with patch.object(turn_result, 'report_receipts', return_value=[]), \
         patch.object(turn_result, '_checkpoint') as checkpoint:
        answer = turn_result.contract_rate_limit(session)
    assert '429' in answer
    assert session.memory.outcome['artifacts'] == [artifact]
    checkpoint.assert_called_once()
