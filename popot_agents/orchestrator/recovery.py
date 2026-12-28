"""Explicit continuation of one interrupted AX run with its original authority."""
from copy import deepcopy

from popot_agents.work_evidence import pr_progress_keys
from popot_agents.workflow_config import INPUT_REASONS

RECOVERABLE = {
    'workflow_execution_uncertain', 'workflow_interrupted_execution', 'workflow_budget_exhausted',
    'network_wait_expired', 'turn_deadline_exhausted',
    'workflow_no_progress', 'workflow_turn_limit', 'pi_interrupted',
    'workflow_deadline_exhausted', 'provider_dns_unavailable', 'repeated_mcp_discovery_failure',
    *INPUT_REASONS, 'publication_uncertain', 'model_request_failed', 'delegated_task_blocked', 'model_rate_limited',
}


def _rejected_revisions(checkpoint):
    """Identify unchanged reconciliation failures across explicit continuations."""
    failures = {}
    for _, child in checkpoint.get('failed_delegations', []):
        outcome = child.get('outcome') or {}
        if (child.get('pending') or child.get('resumable') or not child.get('session_id')
                or outcome.get('reason') != 'child_reconciliation_invalid'
                or not child.get('target_revision') or child['target_revision'] == outcome.get('revision')):
            return None
        failures[child['session_id']] = [child.get('target_revision'), outcome.get('revision')]
    if not failures:
        return None
    observations = pr_progress_keys(checkpoint.get('tool_evidence', []))
    observations.update(checkpoint.get('pr_observations', []))
    return {'revisions': failures, 'completed': sorted(checkpoint.get('completed_delegations', {})),
            'observations': sorted(observations)}


def can_continue(meta):
    checkpoint = meta.get('checkpoint')
    outcome = meta.get('outcome') or {}
    reason = outcome.get('reason')
    if (reason == 'delegated_task_blocked' and meta.get('resumed_rejections') and isinstance(checkpoint, dict)
            and meta['resumed_rejections'] == _rejected_revisions(checkpoint)):
        return False
    # A provider outage or clarification can precede the first Pi exchange.
    # An explicit continuation adds only bookkeeping until Pi records its first exchange.
    clarification = (reason == 'user_input_required' and outcome.get('stage') == 'task_interpretation'
                     and outcome.get('questions'))
    reported_block = (reason == 'agent_reported' and meta.get('state') == 'blocked'
                      and outcome.get('status') == 'blocked')
    setup_pause = ((reason in {'network_wait_expired', 'model_rate_limited'} or clarification)
                   and isinstance(checkpoint, dict) and checkpoint.keys() <= {'run_id', 'outcome'})
    return bool(meta.get('state') in {'blocked', 'failed'} and meta.get('run_id')
                and meta.get('original_task') and (reported_block or reason in RECOVERABLE)
                and isinstance(checkpoint, dict)
                and (checkpoint.get('messages') or setup_pause)
                and checkpoint.get('run_id', meta['run_id']) == meta['run_id'])


def child_action(child, available):
    if child.get('pending'):
        return 'collect'
    if child.get('resumable') and child.get('session_id') in available:
        return 'resume'
    return 'replace'


def valid_answers(questions, answers):
    return (bool(questions) and isinstance(answers, dict)
            and set(answers) == {item['id'] for item in questions}
            and all(isinstance(value, str) and value.strip() and len(value) <= 4000
                    and '\x00' not in value for value in answers.values())
            and sum(map(len, answers.values())) <= 24000)


def continue_run(policy, previous, available, answers=None):
    from .workflow import WorkflowRun
    workflow = WorkflowRun(policy, previous['original_task'])
    workflow.set_authorization(previous.get('authorization') or [previous['original_task']])
    if 'github' in previous:
        workflow.meta['github'] = deepcopy(previous['github'])
    if not answers and 'artifact_requirements' in previous:
        for key in ('pr_requirements', 'artifact_requirements'):
            workflow.meta[key] = deepcopy(previous[key])
    checkpoint = deepcopy(previous['checkpoint'])
    checkpoint['run_id'] = workflow.meta['run_id']
    outcome = recovery_outcome(previous, available, answering=bool(answers))
    if outcome.get('reason') == 'delegated_task_blocked' and (rejected := _rejected_revisions(checkpoint)):
        workflow.meta['resumed_rejections'] = rejected
    for _, child in checkpoint.get('failed_delegations', []):
        if child.get('session_id') and child_action(child, available) == 'replace':
            child.update(resumable=False, continuation_unavailable=True)
    if outcome.get('reason') in INPUT_REASONS:
        workflow.meta['input_resumed_from'] = previous['run_id']
    decisions = list(previous.get('user_answers', []))
    if answers:
        questions = outcome.pop('questions')
        decisions.extend({key: item[key] for key in ('requester', 'role', 'question')} |
                         {'answer': answers[item['id']].strip()} for item in questions)
        outcome['reason'] = 'user_input_received'
        outcome['remaining_work'].insert(0, 'Use user_answers in the task scope. Resume the requesting '
                                         'session for unfinished work. Answers do not approve publication.')
    if decisions:
        workflow.meta['user_answers'] = decisions
    checkpoint['outcome'] = outcome
    workflow.meta['publication_scope'] = previous.get('publication_scope', previous['run_id'])
    workflow.meta.update(checkpoint=checkpoint, outcome=outcome, resumed_from=previous['run_id'])
    return workflow


def recovery_outcome(previous, available, *, answering=False):
    """Refresh operator guidance without changing the historical messages."""
    outcome = previous['outcome']
    remaining = [] if answering else [text for text in outcome.get('remaining_work', [])
                 if not text.startswith('Resume the existing ')]
    actions = ['Check prior work and verify uncertain effects before repeating any action.']
    for _, child in previous['checkpoint'].get('failed_delegations', []):
        sid = child.get('session_id')
        if not sid:
            continue
        action = child_action(child, available)
        if action == 'collect':
            actions.append(f'Use the server-delivered report for {sid} before deciding on further work.')
        elif action == 'resume':
            actions.append(f'Continue only unfinished work in session_id={sid}.')
        else:
            actions.append(f'Sandbox {sid} unavailable. After reconciliation, delegate only missing work '
                           f'with replaces_session_id={sid} and the same role.')
    return {**outcome, 'remaining_work': actions + remaining}
