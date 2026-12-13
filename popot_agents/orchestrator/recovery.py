"""Explicit continuation of one interrupted AX run with its original authority."""
from copy import deepcopy

from popot_agents.orchestrator.workflow import WorkflowRun

RECOVERABLE = {
    'workflow_execution_uncertain', 'workflow_interrupted_execution', 'workflow_budget_exhausted',
    'workflow_no_progress', 'workflow_turn_limit', 'pi_interrupted',
    'workflow_deadline_exhausted', 'provider_dns_unavailable', 'repeated_mcp_discovery_failure',
    'publication_approval_required', 'publication_uncertain', 'model_request_failed', 'delegated_task_blocked', 'model_rate_limited',
}


def can_continue(meta):
    checkpoint = meta.get('checkpoint') or {}
    return bool(meta.get('state') in {'blocked', 'failed'} and meta.get('run_id')
                and meta.get('original_task') and (meta.get('outcome') or {}).get('reason') in RECOVERABLE
                and checkpoint.get('messages') and checkpoint.get('run_id', meta['run_id']) == meta['run_id'])


def child_action(child, available):
    if child.get('pending'):
        return 'collect'
    if child.get('resumable') and child.get('session_id') in available:
        return 'resume'
    return 'replace'


def continue_run(policy, previous, available):
    workflow = WorkflowRun(policy, previous['original_task'])
    workflow.set_authorization(previous.get('authorization') or [previous['original_task']])
    checkpoint = deepcopy(previous['checkpoint'])
    checkpoint['run_id'] = workflow.meta['run_id']
    outcome = recovery_outcome(previous, available)
    for _, child in checkpoint.get('failed_delegations', []):
        if child.get('session_id') and child_action(child, available) == 'replace':
            child.update(resumable=False, continuation_unavailable=True)
    checkpoint['outcome'] = outcome
    workflow.meta['publication_scope'] = previous.get('publication_scope', previous['run_id'])
    workflow.meta.update(checkpoint=checkpoint, outcome=outcome, resumed_from=previous['run_id'])
    return workflow


def recovery_outcome(previous, available):
    """Refresh operator guidance without changing the historical messages."""
    outcome = previous['outcome']
    remaining = [text for text in outcome.get('remaining_work', [])
                 if not text.startswith('Resume the existing ')]
    actions = [('Check the working tree, existing commits, remote PR head and prior tool receipts '
                'before any changes. Verify uncertain effects by reading their destination. '
                'If verification is unavailable, report the blocker without replaying the write.')]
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
