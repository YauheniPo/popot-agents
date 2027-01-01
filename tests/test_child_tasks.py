"""Child assignment, handoff and result ownership."""
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from popot_agents.tools import ToolInputError
from popot_agents.worker import child_tasks
from popot_agents.worker.tool_calls import ToolCall


def test_pr_assignment_requires_a_valid_stage_role_and_revision():
    call = ToolCall(arguments={'role': 'backend_engineer', 'task': 'work'})
    session = SimpleNamespace(requirements={'repository': 'o/r', 'pullRequest': 1,
                                            'coverage_scope': 'patch', 'minimum_coverage': 100,
                                            'issues': True})
    with pytest.raises(ToolInputError, match='Select stage=pr_readiness'):
        child_tasks._assignment(session, call)

    no_requirements = SimpleNamespace(requirements=None, extra_tools={})
    bad_stage = ToolCall(arguments={'stage': 'bad'})
    with pytest.raises(ToolInputError, match='Unknown delegation stage'):
        child_tasks._assignment(no_requirements, bad_stage)
    missing_scope = ToolCall(arguments={'stage': 'pr_readiness', 'role': 'x'})
    with pytest.raises(ToolInputError, match='requires a scoped merge request'):
        child_tasks._assignment(no_requirements, missing_scope)
    session = SimpleNamespace(requirements={'repository': 'o/r', 'pullRequest': 1,
                                            'coverage_scope': 'patch', 'minimum_coverage': 100,
                                            'issues': True},
                              extra_tools={}, current_revision=lambda: '')
    with patch.object(child_tasks, 'available_roles', return_value=['code_reviewer']):
        checkout = ToolCall(arguments={'stage': 'pr_readiness', 'role': 'code_reviewer',
                                       'repository_path': '/workspace/repo'})
        with pytest.raises(ToolInputError, match='stage=subtask'):
            child_tasks._assignment(session, checkout)
        bad_revision = ToolCall(arguments={
            'stage': 'pr_readiness', 'role': 'code_reviewer', 'revision': 'bad'})
        with pytest.raises(ToolInputError, match='full commit SHA'):
            child_tasks._assignment(session, bad_revision)


def test_explicit_assessment_session_does_not_join_a_different_pending_child():
    key = ('pr_readiness', 'o/r', 1, 'a' * 40, 'patch', 100, True)
    pending = {'session_id': 'b' * 16, 'pending': True}
    session = SimpleNamespace(requirements={'repository': 'o/r', 'pullRequest': 1, 'coverage_scope': 'patch',
                                           'minimum_coverage': 100, 'issues': True},
                              extra_tools={}, child_results=SimpleNamespace(failed={('code_reviewer', *key): pending}))
    args = {'stage': 'pr_readiness', 'role': 'code_reviewer', 'revision': 'a' * 40}
    with patch.object(child_tasks, 'available_roles', return_value=['code_reviewer']):
        assert child_tasks._assignment(session, ToolCall(arguments=args.copy())) == (key, pending)
        explicit = ToolCall(arguments={**args, 'session_id': 'c' * 16})
        assert child_tasks._assignment(session, explicit) == (key, None)


def test_await_tasks_rejects_duplicate_waits_and_unknown_children():
    waiting_session = SimpleNamespace(requested_wait={'x': 1})
    await_call = SimpleNamespace(name='await_tasks', arguments={})
    with pytest.raises(ToolInputError, match='one await_tasks'):
        child_tasks._await_tasks(waiting_session, await_call)
    output = json.dumps({'await_tasks': {'session_ids': ['unknown'], 'wait_for': 'all'}})
    session = SimpleNamespace(requested_wait=None, extra_tools={'await_tasks': {'call': Mock(return_value=output)}},
                              tool_seconds=lambda: 10,
                              child_results=SimpleNamespace(completed={}, failed={}))
    with pytest.raises(ToolInputError, match='known direct child'):
        child_tasks._await_tasks(session, await_call)


def test_await_tasks_returns_completed_results_without_waiting():
    completed = {'sid': {'role': 'backend_engineer'}}
    output = json.dumps({'await_tasks': {'session_ids': ['sid'], 'wait_for': 'all'}})
    session = SimpleNamespace(requested_wait=None, extra_tools={'await_tasks': {'call': Mock(return_value=output)}},
                              tool_seconds=lambda: 10,
                              child_results=SimpleNamespace(completed=completed, failed={}))
    result = json.loads(child_tasks._await_tasks(session, SimpleNamespace(name='await_tasks', arguments={})))
    assert result == {'results': [completed['sid']], 'pending': []}
    assert session.requested_wait is None


def test_child_selection_rejects_bad_scope_unavailable_role_and_blank_task():
    base = SimpleNamespace(owns_verification=True, run_context={}, extra_tools={})
    bad_scope_call = SimpleNamespace(arguments={
        'role': 'backend_engineer', 'task': 'work', 'scope': 'bad'})
    with pytest.raises(ToolInputError, match='scope must be'):
        child_tasks._select_child(base, bad_scope_call)
    other_role_call = SimpleNamespace(arguments={'role': 'other', 'task': 'work'})
    blank_task_call = SimpleNamespace(arguments={'role': 'backend_engineer', 'task': '   '})
    with patch.object(child_tasks, 'available_roles', return_value=['backend_engineer']):
        with pytest.raises(ToolInputError, match='available specialist role'):
            child_tasks._select_child(base, other_role_call)
        with pytest.raises(ToolInputError, match='nonempty task'):
            child_tasks._select_child(base, blank_task_call)


def test_pending_work_cannot_be_replaced():
    key = ('backend_engineer', 'work')
    session = SimpleNamespace(child_results=SimpleNamespace(
        failed={key: {'pending': True, 'session_id': 'sid'}}))
    call = SimpleNamespace(delegation_key=key, completed_child=None)
    with pytest.raises(ToolInputError, match='already running'):
        child_tasks._check_replacement(session, call, None, None)
    assert call.delegation_key is None


def test_assessment_handoff_normalizes_the_scoped_revision():
    assessment_key = ('pr_readiness', 'o/r', 1, 'A' * 40, 'patch', 100, True)
    call = SimpleNamespace(arguments={'task': 'assess', 'role': 'backend_engineer'},
                           revision=None, delegation_key=('pr_readiness',))
    session = SimpleNamespace(role_config={}, user_updates={}, tool_evidence=[], user_context=[],
                              requirements={},
                              child_results=SimpleNamespace(failed={}, handoff_checks=lambda: []))
    with patch.object(child_tasks, 'needs_checkpoint', return_value=False), \
         patch.object(child_tasks, 'reusable_checks', return_value=[]):
        child_tasks._handoff(session, call, assessment_key, {})
    assert 'pr_readiness' in call.arguments['task']
    assert 'pr_readiness' in call.arguments['_scope_assignment']
    assert 'stage=subtask' in call.arguments['_scope_assignment']
    assert call.revision == 'A' * 40
    assert call.arguments['_scope_revision'] == 'a' * 40


def test_status_receipt_cannot_replace_independent_review():
    call = ToolCall(arguments={'role': 'code_reviewer', 'stage': 'subtask', 'session_id': 'a' * 16,
                               'task': 'Review the patch', 'revision': 'b' * 40})
    session = SimpleNamespace(requirements={'repair': True}, owns_verification=True, run_context={},
        extra_tools={}, child_results=SimpleNamespace(failed={}, completed={'a' * 16: {
            'role': 'code_reviewer', 'stage': 'pr_readiness', 'outcome': {'revision': 'b' * 40}}}))
    with patch.object(child_tasks, 'available_roles', return_value=['code_reviewer']), \
            pytest.raises(ToolInputError, match='Omit session_id'):
        child_tasks._delegate(session, call)


def test_child_delegate_clears_mismatched_completed_role():
    call = SimpleNamespace(arguments={'role': 'backend_engineer', 'task': 'fix'},
                           revision=None, completed_child=None, identity=None, delegation_key=None)
    session = SimpleNamespace(
        child_results=SimpleNamespace(failed={}, completed={'sid': {'role': 'qa_engineer'}}),
        child_recoveries={}, handoff_recoveries=set(), extra_tools={},
        tool_seconds=lambda: 10, submission_budget=1, turn_id='turn')
    with patch.object(child_tasks, '_assignment', return_value=(None, None)), \
         patch.object(child_tasks, '_select_child', return_value=('assignment', 'sid')), \
         patch.object(child_tasks, 'enforce_child_recovery', return_value=False), \
         patch.object(child_tasks, '_check_replacement'), \
         patch.object(child_tasks, '_handoff'), \
         patch.object(child_tasks, '_submit', return_value='submitted'):
        result = child_tasks._delegate(session, call)
    assert result == 'submitted'
    assert call.completed_child is None
