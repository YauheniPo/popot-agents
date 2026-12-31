"""Worker outcomes, handoff, checkpoints and incomplete results."""
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from popot_agents.worker import turn_result


def test_missing_report_preserves_the_model_failure():
    session = SimpleNamespace(
        child_results=SimpleNamespace(failed={}, completed={}, resolved={}),
        model_failure='boom', role_config={'_ax_role': 'analyst'}, run_context={},
        tool_evidence=[], user_context=[], current_revision=lambda: None,
        publication_state=lambda target: None, pull_request=lambda: None, assessment_stage=False, requirements=None,
        owns_verification=False, memory_warnings=[], memory=SimpleNamespace(warnings=[]),
        child_checks=lambda: [], state=None, run_id=None, questions=[])
    with patch.object(turn_result, 'observed_revision', return_value=None), \
         patch.object(turn_result, 'unresolved_findings', return_value=[]), \
         patch.object(turn_result, '_export_artifacts') as export:
        outcome = turn_result._outcome(session, 'partial', 'reason', None)
    assert outcome['errors'] == ['boom']
    assert outcome['status'] == 'partial'
    export.assert_called_once()


def test_missing_child_artifact_revokes_completion_and_verification():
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


@pytest.mark.parametrize('reason', ['user_input_required', 'publication_approval_required'])
def test_artifact_export_failure_preserves_pending_user_decision(reason):
    outcome = {'status': 'partial', 'reason': reason, 'remaining_work': [], 'errors': []}
    session = SimpleNamespace(
        repository_handoff=False, export_deadline=time.monotonic() + 10,
        saved_artifacts={}, child_results=SimpleNamespace(handoff_errors=Mock(return_value=[])),
        artifact_requirements={}, memory=SimpleNamespace(run_complete=True), sonar_report={})
    with patch.object(turn_result, 'export_artifacts',
                      side_effect=turn_result.ArtifactError('checksum')):
        turn_result._export_artifacts(session, outcome, None)
    assert outcome['reason'] == reason
    assert outcome['errors'] == ['Artifact checksum mismatch.']
    assert outcome['remaining_work']


def test_turn_result_checkpoint_history_limit():
    session = SimpleNamespace(
        role_config={}, messages=[], child_results=SimpleNamespace(snapshot=Mock(return_value={})),
        child_recoveries={}, handoff_recoveries=set(), tool_evidence=[], implementation_possible=False,
        included_intervention_ids=set(), delivered_intervention_ids=set(), user_updates={},
        requirements=None, published_pr=None, auto_checkout=False, sonar_report={}, eval_summary=[], operator_progress={},
        run_id=None, requested_wait=None, review_progress=None, state={},
        memory=SimpleNamespace(scope_changed=False))
    with patch.dict(turn_result.RUNTIME['limits'], {'history_bytes': 10}):
        with pytest.raises(RuntimeError, match='exceeds the history limit'):
            turn_result._checkpoint(session, 'x' * 100, {'status': 'partial'})


def test_unverified_pr_criteria_keep_the_assessment_open():
    report = {'remaining_work': []}
    session = SimpleNamespace(
        tool_evidence=[], requirements={'coverage_scope': 'unspecified', 'repair': False},
        child_results=SimpleNamespace(observations=lambda: []),
        scoped_assessment=Mock(return_value=None))
    assert turn_result._assess_requirements(session, None, report, published=False) is False
    assert 'Clarify' in report['remaining_work'][0]

    report2 = {'remaining_work': [], 'verification_status': 'passed'}
    session = SimpleNamespace(
        tool_evidence=[], requirements={'coverage_scope': 'patch', 'repair': False},
        child_results=SimpleNamespace(observations=lambda: []),
        scoped_assessment=Mock(return_value={'status': 'failed', 'revision': 'abc', 'summary': 'bad'}))
    assert turn_result._assess_requirements(session, None, report2, published=True) is False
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


def test_partial_answer_summarizes_unfinished_children():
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


def test_empty_answer_is_partial_only_during_forced_finalization():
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
