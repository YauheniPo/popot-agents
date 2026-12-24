"""Coordinate AX child assignments, handoffs and recovery."""

import json
import re

from popot_agents import progress
from popot_agents.child_results import child_recovery_allowed, model_outage_recovery
from popot_agents.prompts import render_prompt
from popot_agents.tools import ToolInputError
from popot_agents.work_evidence import last_clean_checkout, reusable_checks

from .delegation_policy import (
    available_roles,
    handoff_task,
    pending_assignment,
    publication_policy,
    take_work_identity,
    verification_allows_role,
)
from .review_progress import NAME as REVIEW_CHECKPOINT
from .verification import COMMIT_SHA, requested_pull_request, reusable_assessment

_LOOP_REASONS = {'inspection_loop', 'repeated_read_loop', 'tool_loop_detected', 'output_read_loop', 'workflow_no_progress'}


class _ChildRecoveryDenied(ToolInputError):
    code = 'child_recovery_denied'
    retryable = False

    def __init__(self, session_id, used, limit, detail):
        self.session_id = session_id
        self.used = used
        self.limit = limit
        super().__init__(f'Cannot continue child {session_id}: {detail} ({used} of {limit} recoveries used).')


def child_sessions(session):
    return {**{sid: child.get('role') for sid, child in session.child_results.completed.items()},
            **{child['session_id']: child.get('role') for child in session.child_results.failed.values()
               if isinstance(child.get('session_id'), str)}}


def delegation_sessions(session):
    return {**{sid: child['role'] for sid, child in session.child_results.completed.items()
               if child.get('stage') != 'pr_readiness' and can_delegate_child(session, child)},
            **{child['session_id']: child['role'] for child in session.child_results.failed.values()
               if isinstance(child.get('session_id'), str) and child.get('resumable')
               and not child.get('pending') and not child.get('continuation_unavailable')
               and can_delegate_child(session, child)}}


def replacement_sessions(session):
    return {child['session_id']: child['role'] for child in session.child_results.failed.values()
            if isinstance(child.get('session_id'), str) and not child.get('resumable')
            and not child.get('pending') and can_delegate_child(session, child)}


def needs_checkpoint(session, child):
    outcome = child.get('outcome') or {}
    sid = child.get('session_id')
    return (sid and child.get('resumable') and not child.get('pending')
            and outcome.get('reason') == 'inspection_loop'
            and outcome.get('handoff_error') == 'repository_dirty'
            and sid not in session.handoff_recoveries and session.child_recoveries.get(sid, 0) < session.recovery_limit)


def recoverable_children(session):
    return [value for value in session.child_results.failed.values()
        if needs_checkpoint(session, value) or child_recovery_allowed(
            value, session.child_recoveries.get(value.get('session_id'), 0), session.recovery_limit)]


def can_delegate_child(session, child):
    role = child.get('role')
    return ('delegate_task' in session.extra_tools and (session.run_context or {}).get('can_delegate') is not False
            and role in available_roles(session.extra_tools)
            and verification_allows_role(role, session.owns_verification))


def request_child_reconciliation(session):
    session.messages.append({'role': 'system', 'content':
        render_prompt('delegation/incomplete_result') + '\n' +
        json.dumps(list(session.child_results.failed.values()), ensure_ascii=False)})


def enforce_child_recovery(session, child, revision, *, assignment=None):  # NOSONAR (S3776)
    """Apply the same checks before dispatching or recommending a continuation."""
    if not child:
        return False
    outcome = child.get('outcome') or {}
    reason = outcome.get('reason')
    outage = model_outage_recovery(child)
    session_id = child.get('session_id')
    used = session.child_recoveries.get(session_id, 0)
    if outage or reason == 'workflow_turn_limit':
        if child_recovery_allowed(child, used, session.recovery_limit):
            return True
        if used >= session.recovery_limit:
            detail = 'recovery limit reached'
        elif not child.get('resumable'):
            detail = 'saved workspace is unavailable'
        else:
            detail = 'no new tool output' if outage else 'no new tool-observed checks'
        raise _ChildRecoveryDenied(session_id, used, session.recovery_limit, detail)

    if reason not in _LOOP_REASONS:
        return False
    if used >= session.recovery_limit:
        raise _ChildRecoveryDenied(session_id, used, session.recovery_limit, 'recovery limit reached')
    observed = session.current_revision()
    if _select_correction(session, child.get('role'), assignment, revision or observed, child) is child:
        return True

    prior = child.get('target_revision') or outcome.get('revision')
    revision_changed = prior and observed and prior != observed
    new_input = len(session.user_updates) > session.updates_sent_to_child.get(session_id, session.initial_updates)
    first_resume = not used and (session.run_context or {}).get('resumed_from')
    if revision_changed or new_input or first_resume or needs_checkpoint(session, child):
        return True
    raise _ChildRecoveryDenied(session_id, used, session.recovery_limit,
                               'no progress; wait for new user input or a changed revision')


def _select_correction(session, role, assignment, revision, requested=None):
    # An explicit ID identifies the workspace. Hints and automatic selection
    # require a unique candidate so they never guess between parallel children.
    candidates = [(key, child) for key, child in session.child_results.failed.items()
                  if key[0] == role and key[1] != 'pr_readiness'
                  and (assignment is None or requested is None or child is requested)]
    if len(candidates) != 1 or (not revision and requested is None):
        return None
    key, child = candidates[0]
    return child if _can_correct_assignment(session, key, child, assignment, revision) else None


def _can_correct_assignment(session, key, child, assignment, revision):
    """Allow one changed instruction in the same stalled workspace."""
    outcome = child.get('outcome') or {}
    session_id = child.get('session_id')
    if (not session_id or not child.get('resumable') or child.get('pending')
            or child.get('continuation_unavailable') or session.child_recoveries.get(session_id)
            or outcome.get('reason') != 'workflow_no_progress'):
        return False
    # A saved target can scope a correction, but a self-reported SHA alone cannot.
    revision = revision or child.get('target_revision')
    if key[0] not in {'qa_engineer', 'code_reviewer'} and not COMMIT_SHA.fullmatch(revision or ''):
        return False
    expected = child.get('target_revision') or outcome.get('revision')
    previous = re.sub(r'\nTarget revision: [a-fA-F0-9]{40}\s*$', '', key[1])
    # Only a hint may omit the assignment. Dispatch always checks for a change.
    return (expected == revision and outcome.get('revision') in (None, revision)
            and (assignment is None or assignment.split() != previous.split()))


def _assignment(session, call):  # NOSONAR (S3776)
    assessment_key = pending_child = None
    call.arguments.pop('_pr_assessment', None)
    call.identity = take_work_identity(call.arguments)
    if session.requirements and 'stage' not in call.arguments and not call.arguments.get('session_id'):
        raise ToolInputError('Select stage=pr_readiness for PR status, CI, issues and coverage, '
                             'or stage=subtask for implementation and independent review.')
    stage = call.arguments.pop('stage', 'subtask')
    if stage not in ('pr_readiness', 'subtask'):
        raise ToolInputError('Unknown delegation stage')
    if stage == 'pr_readiness':
        if not session.requirements or call.arguments.get('role') not in available_roles(session.extra_tools):
            raise ToolInputError('PR assessment requires a scoped merge request and an available role')
        call.revision = call.arguments.get('revision') or session.current_revision()
        if call.revision and (not isinstance(call.revision, str) or not re.fullmatch(r'[a-fA-F0-9]{40}', call.revision)):
            raise ToolInputError('PR assessment requires a full commit SHA')
        assessment_key = ('pr_readiness', session.requirements['repository'], session.requirements['pullRequest'],
                          (call.revision or '').lower(), session.requirements['coverage_scope'],
                          session.requirements['minimum_coverage'], session.requirements['issues'])
        if not any(call.arguments.get(k) for k in ('session_id', 'replaces_session_id', 'depends_on', 'repository_path')):
            pending_child = next((child for key, child in session.child_results.failed.items()
                if key[1:] == assessment_key and child.get('pending')), None)
    elif call.arguments.get('role') in available_roles(session.extra_tools):
        pending_child = pending_assignment(call.arguments, call.identity, session.child_results.failed, session.requirements)
    return assessment_key, pending_child


def _await_tasks(session, call):
    if session.requested_wait:
        raise ToolInputError('Use one await_tasks selection per tool batch')
    output = session.extra_tools[call.name]['call'](
        call.arguments, timeout_seconds=session.tool_seconds())
    selection = json.loads(output)['await_tasks']
    known = set(session.child_results.completed) | {v.get('session_id') for v in session.child_results.failed.values()}
    if not set(selection['session_ids']) <= known:
        raise ToolInputError('await_tasks can wait only for known direct child sessions')
    pending_ids = {v.get('session_id') for v in session.child_results.failed.values() if v.get('pending')}
    ready = set(selection['session_ids']) - pending_ids
    if not pending_ids.intersection(selection['session_ids']) or selection['wait_for']=='any' and ready:
        output = json.dumps({'results':[session.child_results.completed.get(sid) or next(
            v for v in session.child_results.failed.values() if v.get('session_id')==sid)
            for sid in selection['session_ids'] if sid in ready], 'pending':sorted(pending_ids.intersection(selection['session_ids']))})
    else:
        session.requested_wait = selection
    return output


def _select_child(session, call, assessment_key):  # NOSONAR (S3776)
    if not verification_allows_role(call.arguments.get('role'), session.owns_verification):
        raise ToolInputError('Review and QA belong to verification owner ' + session.verification_owner)
    if (session.run_context or {}).get('can_delegate') is False:
        raise ToolInputError('Delegation is unavailable in this workflow context; no child started')
    call.delegation_scope = call.arguments.pop('scope', 'subtask')
    if call.delegation_scope not in ('subtask', 'whole_task'):
        raise ToolInputError('delegate_task scope must be subtask or whole_task')
    if call.arguments.get('role') not in available_roles(session.extra_tools):
        raise ToolInputError('delegate_task requires an available specialist role')
    if not isinstance(call.arguments.get('task'), str) or not call.arguments['task'].strip():
        raise ToolInputError('delegate_task requires a nonempty task')
    dependency_recovery = [child for child in session.child_results.failed.values()
        if child.get('role') == call.arguments['role'] and child.get('resumable')
        and not child.get('pending') and isinstance(child.get('session_id'), str)
        and child.get('outcome', {}).get('reason') == 'workflow_turn_limit'
        and call.arguments.get('depends_on') == [child['session_id']]]
    if (len(dependency_recovery) == 1 and 'session_id' not in call.arguments
            and 'replaces_session_id' not in call.arguments and 'repository_path' not in call.arguments):
        call.arguments['session_id'] = dependency_recovery[0]['session_id']
        call.arguments.pop('depends_on')
        progress.trace_event('child_continuation_selected', source='depends_on',
               session_id=call.arguments['session_id'])
    assignment = call.arguments['task'].strip()
    call.revision = call.arguments.get('revision')
    if call.revision is not None:
        if not isinstance(call.revision, str) or not re.fullmatch(r'[a-fA-F0-9]{40}', call.revision):
            raise ToolInputError('revision must be a full commit SHA (40 hexadecimal characters). '
                                 'Copy the exact value from git rev-parse HEAD or PR metadata head.sha.')
        call.revision = call.revision.lower()
        call.arguments['task'] += '\nTarget revision: ' + call.revision
    call.arguments.pop('revision', None)
    if (not assessment_key and call.delegation_scope == 'subtask'
            and call.arguments['role'] in {'qa_engineer', 'code_reviewer'}
            and not {'session_id', 'depends_on', 'replaces_session_id', 'repository_path'} & call.arguments.keys()):
        target = call.revision or session.current_revision()
        auto_continuation = _select_correction(session, call.arguments['role'], assignment, target)
        if auto_continuation:
            call.revision = target
            call.arguments['session_id'] = auto_continuation['session_id']
            progress.trace_event('child_continuation_selected', source='verification_no_progress',
                   session_id=call.arguments['session_id'])
    session_id = call.arguments.get('session_id')
    if 'session_id' in call.arguments and (not isinstance(session_id, str)
            or child_sessions(session).get(session_id) != call.arguments['role']):
        call.invalid_child_session = True
        eligible_replacements = replacement_sessions(session)
        call.replacements = [{'role': child['role'], 'replaces_session_id': child['session_id']}
            for child in session.child_results.failed.values()
            if child.get('role') == call.arguments['role']
            and child.get('continuation_unavailable')
            and child.get('session_id') in eligible_replacements]
        raise ToolInputError('session_id must identify a known direct child of the selected role. '
            'Copy its returned sessionId. Omit session_id entirely for a new task.')
    return assignment, session_id


def _check_replacement(session, call, session_id, assessment_key):  # NOSONAR (S3776)
    running = session.child_results.failed.get(call.delegation_key)
    if running and running.get('pending'):
        call.delegation_key = None
        raise ToolInputError('This subtask is already running; use await_tasks for '+
                             str(running['session_id'])+' instead of submitting it again')
    # Durable children outlive this activation. Require
    # enough work budget to submit before waiting on them.
    if not call.completed_child and session.tool_seconds() < session.submission_budget:
        if call.delegation_key in session.child_results.failed or any(
                value.get('session_id') == session_id
                for value in session.child_results.failed.values() if value.get('session_id')):
            call.delegation_key = None  # No attempt; preserve the existing checkpoint.
        raise ToolInputError(f'Child not started: delegation needs at least {session.submission_budget} seconds '
                             'of work budget. Return evidence and remaining work.')
    replacement = call.arguments.pop('replaces_session_id', None)
    if replacement is not None:
        replaced = next((key for key, value in session.child_results.failed.items()
            if key[0] == call.arguments['role'] and value.get('session_id') == replacement), None)
        if (not isinstance(replacement, str) or replaced is None
                or (call.arguments.get('session_id') and not call.completed_child)
                or session.child_results.failed[replaced].get('resumable')
                or session.child_results.failed[replaced].get('pending')):
            call.delegation_key = None
            if replaced is not None and session.child_results.failed[replaced].get('resumable'):
                enforce_child_recovery(session, session.child_results.failed[replaced], call.revision)
            raise ToolInputError('Replacement requires a known non-resumable failed child '
                                 'of the same role. Continue resumable work with session_id.')
        call.delegation_key = replaced
    lost = [value['session_id'] for key, value in session.child_results.failed.items()
            if key[0] == call.arguments['role'] and value.get('continuation_unavailable')
            and (session_id is None or value['session_id'] == session_id)]
    previous = next((value for key, value in session.child_results.failed.items()
        if key[0] == call.arguments['role'] and value.get('resumable')
        and (key[1] != 'pr_readiness' or key == call.delegation_key)), {})
    if lost and replacement is None and (session_id or not previous):
        call.delegation_key = None
        if running and running.get('session_id') in lost:
            lost = [running['session_id']]
        call.replacements = [{'role': call.arguments['role'], 'replaces_session_id': sid}
                        for sid in dict.fromkeys(lost)]
        raise ToolInputError('Saved child sandbox unavailable: ' + ', '.join(lost) +
                             '. Reconcile saved evidence and prior effects before '
                             'submitting an explicit replacement.')
    # A retained outcome must be reconciled explicitly. Legacy tool
    # errors without a child report can retry the identical assignment.
    if (running and running.get('status') and running.get('session_id')
            and not running.get('resumable') and not assessment_key
            and not session_id and replacement is None):
        call.delegation_key = None
        raise ToolInputError('Use replaces_session_id=' + running['session_id'] +
                             ' to reconcile the previous attempt at this assignment.')
    if previous.get('resumable') and not call.arguments.get('session_id') and replacement is None:
        call.delegation_key = None
        enforce_child_recovery(session, previous, call.revision)
        call.continuation_args = {'role': call.arguments['role'], 'session_id': previous['session_id']}
        if previous.get('outcome', {}).get('reason') == 'workflow_no_progress':
            raise ToolInputError('Child made no progress. Reconcile external effects and '
                                 'local work in the saved session_id=' + previous['session_id'] +
                                 '; give that session a concrete new instruction for remaining '
                                 'work or report the blocker. Do not create a replacement sandbox')
        raise ToolInputError('Continue the unfinished child using role and session_id=' +
                             previous['session_id'] + '; do not create a replacement sandbox')


def _handoff(session, call, assessment_key, continued_child):
    task_text = call.arguments['task']
    if needs_checkpoint(session, continued_child):
        task_text = render_prompt('delegation/checkpoint_recovery') + '\n' + task_text
    if call.revision is None and call.arguments.get('role') in {'code_reviewer', 'qa_engineer'}:
        if requested_pull_request(session.user_context) is None:
            call.revision = last_clean_checkout(session.messages, session.tool_evidence)
        call.revision = call.revision or session.current_revision()
    if assessment_key:
        task_text += ('\nRead the current PR head with pr_readiness using these acceptance criteria: '
                      + json.dumps(session.requirements, ensure_ascii=False)
                      + '. For an issues check, use the repository’s configured Sonar project key. '
                        'Return failed checks and missing measurements for the implementation owner.')
        call.arguments['_pr_assessment'] = True
        if assessment_key[3]:
            call.revision = assessment_key[3]
    scope_assignment = task_text + '\n' + publication_policy(session.role_config)
    if session.user_updates:
        scope_assignment += '\nAdditional user requirements:\n' + '\n'.join(session.user_updates.values())
    checks = reusable_checks([*session.tool_evidence, *session.child_results.handoff_checks()], call.revision)
    if not assessment_key and (assessment := reusable_assessment(session, call.revision)):
        checks.append(assessment)
    call.arguments = {**call.arguments, 'task': handoff_task(
        task_text, session.user_context, session.role_config,
        previous_attempt=session.child_results.failed.get(call.delegation_key), checks=checks)}
    call.arguments['_scope_assignment'] = scope_assignment
    if call.revision is not None:
        call.arguments['_scope_revision'] = call.revision.lower()


def _delegate(session, call):  # NOSONAR (S3776)
    assessment_key, pending_child = _assignment(session, call)
    if pending_child:
        return json.dumps({'sessionId': pending_child['session_id'], 'role': pending_child['role'],
                             'pending': True, 'state': 'TASK_STATE_WORKING', 'executed': False,
                             'next_step': 'Use await_tasks with this sessionId. No new instructions '
                                          'were sent. Reconcile any remaining work after the result.'})
    assignment, session_id = _select_child(session, call, assessment_key)
    if (assessment_key and not session_id and call.delegation_scope == 'subtask'
            and not {'depends_on', 'replaces_session_id', 'repository_path'} & call.arguments.keys()
            and (prior := reusable_assessment(session, call.revision))
            and (source := prior.get('sourceSessionId')) in session.child_results.completed):
        child = session.child_results.completed[source]
        if child.get('stage') == 'pr_readiness' and child['outcome'].get('revision') == call.revision:
            progress.trace_event('pr_assessment_reused', session_id=source, revision=call.revision)
            return json.dumps({'sessionId': source, 'role': child['role'], 'executed': False,
                'stage': 'pr_readiness', 'state': 'TASK_STATE_COMPLETED', 'revision': call.revision,
                'observedAt': prior['observedAt'], 'answer': prior['summary'],
                'notice': 'Reused prior observation. Omit revision to refresh the live PR.'})
    continued_key = next((key for key, value in session.child_results.failed.items()
        if value.get('session_id') == session_id and key[0] == call.arguments['role']),
        None) if session_id else None
    continued_child = session.child_results.failed.get(continued_key, {})
    recovering_child = enforce_child_recovery(session, continued_child, call.revision, assignment=assignment)
    call.completed_child = (session.child_results.completed.get(session_id)
                       if isinstance(session_id, str) else None)
    if call.completed_child and call.completed_child['role'] != call.arguments['role']:
        call.completed_child = None
    if call.completed_child and call.revision and call.completed_child.get('outcome',{}).get('revision') != call.revision.lower():
        raise ToolInputError('Completed child verified a different revision; start fresh verification without session_id')
    # An explicit continuation owns that child's checkpoint even when
    # the corrective instructions differ from the original assignment.
    call.delegation_key = continued_key or ((call.arguments['role'], *assessment_key) if assessment_key
                                     else (call.arguments['role'], assignment, *(call.identity or ())))
    legacy_key = (call.arguments['role'], call.arguments['task'].strip())
    if not assessment_key and not call.identity and call.delegation_key not in session.child_results.failed and legacy_key in session.child_results.failed:
        call.delegation_key = legacy_key
    _check_replacement(session, call, session_id, assessment_key)
    _handoff(session, call, assessment_key, continued_child)
    if call.completed_child:
        prior = session.child_results.failed.get(call.delegation_key)
        if prior and prior.get('resumable') and prior.get('session_id') != session_id:
            call.delegation_key = None
            raise ToolInputError('Continue the resumable child with its existing session_id; '
                                 'another completed session cannot replace it.')
        if prior is None:
            call.delegation_key = None
        output = json.dumps({**call.completed_child, 'continuation_skipped': True,
            'notice': 'This session already completed; no new work was executed. '
                      'This is its previous verified result. For a new requirement or '
                      'fresh verification, start a new task without session_id.'}, ensure_ascii=False)
        progress.trace_event('delegation_result_reused', session_id=call.completed_child['sessionId'])
        call.delegation_succeeded = True
        return output
    if recovering_child:
        if needs_checkpoint(session, continued_child):
            session.handoff_recoveries.add(session_id)
        session.child_recoveries[session_id] = session.child_recoveries.get(session_id, 0) + 1
    return _submit(session, call)


def _submit(session, call):
    return session.extra_tools[call.name]["call"](
        call.arguments, timeout_seconds=session.tool_seconds(),
        call_id=session.turn_id + ":" + call.call_id)


def invoke(session, call):
    if call.name == 'await_tasks':
        return _await_tasks(session, call)
    if call.name == 'delegate_task':
        return _delegate(session, call)
    output = _submit(session, call)
    if call.name == REVIEW_CHECKPOINT and session.review_progress:
        progress.trace_event('review_checkpoint',
               covered_files=len(session.review_progress.snapshot['covered_files']),
               decisions=len(session.review_progress.snapshot['decisions']),
               remaining_work=len(session.review_progress.snapshot['remaining_work']),
               tool_work_finished=session.review_progress.finished)
    return output
