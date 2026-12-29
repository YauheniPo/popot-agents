"""Execute coordination turns with the root and child persistence contracts."""

import re
import subprocess
import time
from contextlib import ExitStack

from popot_agents.progress import emit_progress, trace_event, redact_text, observe_progress, progress_observer
from popot_agents.runtime_config import RUNTIME
from popot_agents.workflow_config import INPUT_REASONS
from .errors import AgentRunError
from .workflow import include_interventions, _pending_child_reports


def _at_implementation_boundary(remaining):
    return remaining is not None and remaining <= (
        RUNTIME['timeouts']['turn_response_margin_seconds'] + RUNTIME['timeouts']['min_turn_seconds'])


def _execute_turn(execution):
    execution.stage = 'begin_turn'
    terminal = execution.begin()
    if terminal is not None:
        return terminal
    emit_progress('turn_started')
    execution.stage = 'worker_send'
    result = _send_with_recovery(execution)
    terminal = execution.record_result(result)
    if terminal is not None:
        return terminal
    return execution.advance(result)


def _pause_for_network(execution, spent, dependency):
    """Persist the parked turn so a replacement worker resumes the same budget."""
    checkpoint = execution.worker.get_checkpoint()
    execution.workflow.meta.update(phase='waiting_for_network', waiting_for='network', checkpoint=checkpoint,
        networkResume={'message': execution.message, 'spent': spent, 'pausedAt': time.time(),
                       'dependency': dependency, 'setup': not checkpoint.get('network_pause')})
    execution.save_pause()
    execution.stage = 'waiting_for_network'


def _send_or_pause(execution, spent):
    started = time.monotonic()
    result = execution.send(spent)
    if not result.get('network_pause'):
        return result, spent, None
    spent += time.monotonic() - started
    dependency = result['network_pause']
    _pause_for_network(execution, spent, dependency)
    return None, spent, dependency


def _network_blocked(workflow, ready, spent):
    """Explain the parked turn that cannot resume within its remaining budget."""
    if ready and spent < workflow.policy['turn_seconds'] - RUNTIME['timeouts']['min_turn_seconds']:
        return None
    reason = 'network_wait_expired' if not ready else 'turn_deadline_exhausted'
    detail = 'Resume from the saved checkpoint and reconcile prior effects before continuing.'
    return {'answer': detail, 'outcome': {'status': 'blocked', 'reason': reason,
            'remaining_work': [detail], 'errors': [], 'evidence': []}}


def _send_with_recovery(execution):
    """Keep the original turn and tool budget while AX parks the sandbox."""
    workflow = execution.workflow
    pause = workflow.meta.get('networkResume') if workflow and workflow.meta.get('phase') == 'waiting_for_network' else None
    spent = pause['spent'] if pause else 0
    while True:
        if pause:
            dependency = pause['dependency']
            pause = None
        else:
            result, spent, dependency = _send_or_pause(execution, spent)
            if result is not None:
                return result
        execution.stage = 'waiting_for_network'
        ready = execution.delegation.wait_for_network(
            execution.session_id, execution.worker, dependency)
        workflow.meta.pop('networkResume', None)
        workflow.meta.update(phase='executing', waiting_for=None)
        execution.save_pause()
        blocked = _network_blocked(workflow, ready, spent)
        if blocked is not None:
            return blocked
        execution.stage = 'worker_send'


def _run_turns(execution):
    while True:
        terminal = _execute_turn(execution)
        if terminal is not None:
            return terminal


def _interruption_code(stage, exc, model_http):
    if model_http:
        code = 'model_http_' + model_http[1]
    elif isinstance(exc, AgentRunError):
        code = 'agent_run_error'
    elif isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        code = 'child_wait_interrupted' if stage == 'waiting_for_children' else 'worker_timeout'
    else:
        code = 'os_error'
    return code


class _RootExecution:
    def __init__(self, server, session_id, record, message, workflow, role_config, delegation):
        self.server, self.session_id, self.record = server, session_id, record
        self.message, self.workflow, self.delegation = message, workflow, delegation
        self.worker = record.worker
        self.config = record.role_config if role_config is None else role_config
        self.stage = 'delegation_setup'

    def save(self, history):
        self.server.store.save(self.session_id, self.record.agent, history, self.record.role, self.config)

    def discard_worker(self):
        self.record.worker.close()
        with self.server.live_lock:
            self.server.live.pop(self.session_id, None)

    def park_worker(self):
        if self.stage != 'after_turn' and hasattr(self.record.worker, 'after_turn'):
            try:
                self.record.worker.after_turn()
            except (AgentRunError, subprocess.TimeoutExpired, OSError) as exc:
                trace_event('worker_park_failed', session_id=self.session_id, error_type=type(exc).__name__)

    def begin(self):
        workflow = self.workflow
        if workflow is None:
            return None
        if result := workflow.dependency_stop():
            self.config = {**(self.config or {}), '_workflow': workflow.meta}
            self.save(self.record.messages)
            return result
        if workflow.meta.get('phase') == 'waiting_for_network' and workflow.meta.get('networkResume'):
            self.config = {**(self.config or {}), '_workflow': workflow.meta}
            return None
        if workflow.remaining() < RUNTIME['timeouts']['min_turn_seconds'] or (
                workflow.meta['turns'] >= workflow.policy['max_turns'] and not workflow.meta.get('awaiting_children')):
            result = workflow.stop({'answer': 'Autonomous workflow time budget exhausted',
                                    'outcome': workflow.meta.get('outcome')},
                'workflow_deadline_exhausted' if workflow.remaining() < RUNTIME['timeouts']['min_turn_seconds']
                else 'workflow_turn_limit')
            self.config = {**(self.config or {}), '_workflow': workflow.meta}
            self.save(self.record.messages)
            return result
        workflow.begin()
        self.config = {**(self.config or {}), '_workflow': workflow.meta}
        self.save(self.record.messages)

    def implementation_remaining(self):
        if (self.workflow and not self.workflow.meta.get('verificationPhaseStarted')
                and hasattr(self.delegation, 'implementation_remaining')):
            return self.delegation.implementation_remaining(self.session_id)
        return None

    def save_pause(self):
        self.save(self.record.messages)

    def send(self, spent=0):
        if not self.workflow:
            return self.record.worker.send(self.message.strip())
        timeout = min(self.workflow.policy['turn_seconds'] - spent, self.workflow.remaining())
        implementation = self.implementation_remaining()
        if implementation is not None and implementation > 0:
            timeout = min(timeout, implementation)
        return self.record.worker.send(self.message.strip(), timeout_seconds=timeout)

    def _await_child_questions(self, result, record, checkpoint):
        workflow = self.workflow
        asking = workflow.meta.get('childQuestions') or (result.get('outcome') or {}).get('questions')
        if not asking or not self.delegation or not _pending_child_reports(checkpoint or {}):
            return checkpoint
        self.stage = 'waiting_for_children'
        self.delegation.await_children(self.session_id, record.worker, record.messages, workflow.deadline)
        self.stage = 'record_result'
        return record.worker.get_checkpoint()

    @staticmethod
    def _waiting_reason(terminal, reason):
        if reason in INPUT_REASONS:
            return 'user'
        if terminal is None and reason == 'child_pending':
            return 'children'
        return None

    def _record_workflow_result(self, result, record, intervention_ids):
        workflow = self.workflow
        workflow.set_authorization(include_interventions(workflow.meta['authorization'],
            self.server.store.recent_interventions(self.session_id), intervention_ids))
        self.stage = 'record_result'
        checkpoint = record.worker.get_checkpoint() if hasattr(record.worker, 'get_checkpoint') else None
        checkpoint = self._await_child_questions(result, record, checkpoint)
        yield_for_verification = _at_implementation_boundary(self.implementation_remaining())
        terminal = workflow.record(result, checkpoint, yield_for_verification=yield_for_verification)
        if terminal is not None:
            result = terminal
        if (yield_for_verification and terminal is not None
                and terminal.get('outcome', {}).get('status') == 'partial'):
            workflow.meta.update(state='running', awaiting_children=True, verificationPhaseStarted=True)
            terminal = None
        reason = result.get('outcome', {}).get('reason')
        workflow.meta['waiting_for'] = self._waiting_reason(terminal, reason)
        return result, terminal

    def record_result(self, result):  # NOSONAR (S3776)
        workflow, record = self.workflow, self.record
        intervention_ids = result.get('interventionIds', [])
        terminal = result
        if workflow:
            result, terminal = self._record_workflow_result(result, record, intervention_ids)
        history = record.messages + [{'role': 'user', 'content': self.message.strip()},
                                     {'role': 'assistant', 'content': result['answer']}]
        emit_progress('saving')
        self.stage = 'save_result'
        self.save(history)
        self.server.store.acknowledge_interventions(self.session_id, intervention_ids)
        record.messages, record.role_config = history, self.config
        record.last_used = time.monotonic()
        return result if terminal is not None else None

    def advance(self, result):
        workflow, record = self.workflow, self.record
        emit_progress('workflow_checkpoint', turn=workflow.meta['turns'])
        if self.delegation:
            self.stage = 'waiting_for_children'
            self.delegation.await_children(self.session_id, record.worker, record.messages, workflow.deadline)
            workflow.meta['waiting_for'] = None
            workflow.meta['checkpoint'] = record.worker.get_checkpoint()
            self.save(record.messages)
        try:
            self.stage = 'prepare_continuation'
            self.message = workflow.continuation(compact=bool(getattr(record.worker, 'supports_run_context', False)))
        except ValueError:
            result = workflow.stop(result, 'workflow_context_limit')
            self.save(record.messages)
            return result

    def saved_child_failures(self, ids):
        """Recover only terminal receipts belonging to this wait, without replaying a turn."""
        failures = []
        for sid in ids:
            try:
                saved = self.server.store.get(sid) or {}
            except OSError:
                continue
            meta = (saved.get('roleConfig') or {}).get('_ax_delegation', {})
            if meta.get('parent_session_id') != self.session_id or meta.get('state') not in {
                    'TASK_STATE_FAILED', 'TASK_STATE_CANCELED', 'TASK_STATE_COMPLETED'}:
                continue
            outcome = meta.get('outcome') or {}
            diag = meta.get('failure') or {}
            if not diag and outcome.get('status') not in {'blocked', 'failed'}:
                continue
            failures.append({'sessionId': sid, 'code': diag.get('code') or outcome.get('reason') or 'child_failed',
                             'stage': diag.get('stage'), 'resumable': bool(meta.get('resumable'))})
        return failures

    @staticmethod
    def _add_failure_diagnostics(failure, exc):
        diagnostic = getattr(exc, 'diagnostic', None)
        if isinstance(diagnostic, dict):
            failure['diagnostic'] = {key: diagnostic[key] for key in
                ('task', 'phase', 'reason', 'operation', 'command', 'exit_code', 'probe') if key in diagnostic}
            if isinstance(diagnostic.get('stderr'), str):
                failure['diagnostic']['stderr'] = redact_text(diagnostic['stderr'])[-2000:]
        if isinstance(exc, OSError) and type(exc.errno) is int:
            failure['errno'] = exc.errno

    def _add_child_failures(self, failure, checkpoint):
        if self.stage != 'waiting_for_children':
            return []
        children = []
        selection = checkpoint.get('await_tasks')
        selected = selection.get('session_ids') if isinstance(selection, dict) else None
        if selected is None:
            selected = failure['childSessionIds']
        if isinstance(selected, list):
            ids = [sid for sid in selected if isinstance(sid, str) and re.fullmatch(r'[0-9a-f]{16}', sid)]
            failure['childSessionIds'] = list(dict.fromkeys(ids))[:16]
            children = self.saved_child_failures(failure['childSessionIds'])
        if children:
            failure['children'] = children
        return children

    def interrupted(self, exc):
        workflow = self.workflow
        checkpoint = workflow.meta.get('checkpoint')
        checkpoint = checkpoint if isinstance(checkpoint, dict) else {}
        pending = [value.get('session_id') for _, value in checkpoint.get('failed_delegations', [])
                   if isinstance(value, dict) and value.get('pending')]
        model_http = (re.fullmatch(r'model endpoint returned HTTP (4\d{2})', str(exc), re.ASCII)
                      if self.stage == 'worker_send' and isinstance(exc, AgentRunError) else None)
        code = _interruption_code(self.stage, exc, model_http)
        failure = {'code': code, 'stage': self.stage, 'error_type': type(exc).__name__,
                   'childSessionIds': list(dict.fromkeys(sid for sid in pending if isinstance(sid, str))),
                   'deadlineExpired': workflow.remaining() <= 0}
        self._add_failure_diagnostics(failure, exc)
        children = self._add_child_failures(failure, checkpoint)
        trace_event('workflow_interrupted', session_id=self.session_id, **failure)
        prior = workflow.meta.get('outcome')
        prior = prior if isinstance(prior, dict) else {}
        errors = prior.get('errors') if isinstance(prior.get('errors'), list) else []
        remaining = prior.get('remaining_work') if isinstance(prior.get('remaining_work'), list) else []
        reason = 'workflow_execution_uncertain'
        answer = 'Worker execution interrupted; reconcile effects before retrying'
        next_step = 'Reconcile interrupted execution and external effects before continuing'
        detail = f'{failure["error_type"]} at {self.stage}'
        diagnostic = failure.get('diagnostic', {})
        if diagnostic.get('operation') == 'worker_message' and diagnostic.get('reason') in ('TypeError', 'KeyError'):
            failure['message'] = redact_text(str(exc))[:320]
            detail += ': ' + failure['message']
        if children:
            reason = 'delegated_task_blocked'
            detail = ', '.join(child['sessionId'] + ' ' + child['code'] +
                               (' at ' + child['stage'] if child['stage'] else '') for child in children)
            answer = 'Saved child failure: ' + detail
            next_step = 'Inspect the saved child result and reconcile its effects before retrying work'
        if model_http:
            reason = 'model_http_error'
            detail = model_http[0]
            answer = f'Model endpoint returned HTTP {model_http[1]}.'
            next_step = 'Check the provider settings and request parameters before resuming the existing session.'
            if model_http[1] == '429':
                reason = 'model_rate_limited'
                answer = 'Model endpoint returned HTTP 429; rate limit or quota exhausted. Saved results are retained.'
                next_step = 'Restore model access and resume the existing session; verify existing effects before continuing'
        return workflow.stop({'answer': answer,
            'outcome': {**prior, 'failure': failure,
                        'errors': list(dict.fromkeys([*errors, detail])),
                        'remaining_work': list(dict.fromkeys([next_step, *remaining]))}}, reason)


def run_root(server, session_id, record, message, workflow=None, *, role_config=None, delegation=None):
    """Run an admitted, locked root session; persist before continuing or suspending.

    The caller owns admission, worker startup/restore and the HTTP reply. An
    uncertain execution is saved as blocked and is never automatically replayed.
    """
    execution = _RootExecution(server, session_id, record, message, workflow, role_config, delegation)
    scope = ExitStack()
    traced = None
    try:
        traced = _enter_trace(scope, server, session_id, record, execution)
        result = _run_root_turns(scope, execution, workflow, delegation)
    except (AgentRunError, subprocess.TimeoutExpired, OSError) as exc:
        result = _root_failure(execution, workflow, record, exc)
    finally:
        # Root cleanup must finish before closing the delegation scope.
        if traced and 'result' in locals():
            traced.result(result)
        scope.close()
    return result


def _enter_trace(scope, server, session_id, record, execution):
    tracer = getattr(server, 'tracer', None)
    if not tracer:
        return None
    traced = scope.enter_context(tracer.session(session_id, record.role, execution.config or {}))
    previous = progress_observer()

    def trace_progress(message):
        traced.event(message)
        if previous:
            previous(message)

    scope.enter_context(observe_progress(trace_progress))
    return traced


def _run_root_turns(scope, execution, workflow, delegation):
    session_id = execution.session_id
    if workflow and delegation:
        run = scope.enter_context(delegation.workflow(session_id, workflow.deadline,
            max_turns=workflow.policy['max_turns'], metadata=workflow.meta))
        if run is not None:
            run.workflow = workflow
        execution.stage = 'waiting_for_children'
        delegation.await_children(session_id, execution.record.worker, execution.record.messages,
                                  workflow.deadline)
    result = _run_turns(execution)
    execution.stage = 'after_turn'
    if hasattr(execution.record.worker, 'awaiting_user_input'):
        execution.record.worker.awaiting_user_input = (
            (result.get('outcome') or {}).get('reason') in INPUT_REASONS)
    if hasattr(execution.record.worker, 'after_turn'):
        execution.record.worker.after_turn()
    return result


def _root_failure(execution, workflow, record, exc):
    if (execution.stage == 'waiting_for_network' and isinstance(exc, TimeoutError)
            and getattr(execution.delegation, 'closed', False) is True):
        # Shutdown cancels probes. Leave the persisted pause for the next API process.
        execution.discard_worker()
        raise exc
    result = None
    if workflow:
        workflow.meta.pop('networkResume', None)
        result = execution.interrupted(exc)
    if workflow or isinstance(exc, AgentRunError):
        execution.save(record.messages)
    child_failure = workflow and result['outcome']['reason'] == 'delegated_task_blocked'
    if child_failure or (isinstance(exc, AgentRunError) and record.worker.is_alive()):
        execution.park_worker()
    else:
        execution.discard_worker()
    if not workflow:
        raise exc
    return result


class _ChildExecution:
    def __init__(self, service, job, workflow, intervention_ids):
        self.service, self.job, self.workflow = service, job, workflow
        self.session_id, self.worker, self.delegation = job.session_id, job.chat, service
        self.intervention_ids = intervention_ids
        self.message = job.task

    def begin(self):
        workflow, job = self.workflow, self.job
        if workflow is None:
            return None
        self.service._remaining(job)
        if workflow.remaining() < RUNTIME['timeouts']['min_turn_seconds']:
            return workflow.stop({'answer': 'No budget remains for another worker turn',
                                  'outcome': workflow.meta.get('outcome')}, 'workflow_deadline_exhausted')
        previous = job.config['_ax_delegation'].get('workflow', {})
        if isinstance(previous.get('checkpoint'), dict):
            workflow.meta.setdefault('checkpoint', previous['checkpoint'])
        while _at_implementation_boundary(self.service.implementation_remaining(job.session_id)):
            outcome = workflow.meta.get('outcome') or job.chat.get_checkpoint().get('outcome') or {}
            result = {'answer': 'Initial implementation window ended; checkpoint retained for verification.',
                'outcome': {**outcome, 'status': 'partial', 'evidence': outcome.get('evidence', []),
                    'errors': outcome.get('errors', []), 'remaining_work': outcome.get('remaining_work') or
                    ['Arrange independent review and QA before resuming corrective work']}}
            terminal = self.record_result(result)
            if terminal is not None:
                return terminal
            self.advance(result)
            self.service._remaining(job)
        workflow.begin()
        self._snapshot_workflow()
        self.service._save(job, 'TASK_STATE_WORKING')

    def _snapshot_workflow(self, *, pause=False):
        fields = ('state', 'turns', 'checkpoint')
        if pause:
            fields += ('phase', 'waiting_for')
        meta = self.workflow.meta
        self.job.config['_ax_delegation']['workflow'] = {key: meta[key] for key in fields if key in meta}

    def save_pause(self):
        self._snapshot_workflow(pause=True)
        self.service._save(self.job, 'TASK_STATE_WORKING')

    def send(self, spent=0):
        timeout = self.service._remaining(self.job)
        if self.workflow:
            timeout = min(timeout, self.workflow.policy['turn_seconds'] - spent)
            implementation = self.service.implementation_remaining(self.job.session_id)
            if implementation is not None:
                timeout = min(timeout, implementation)
        return self.job.chat.send(self.message, timeout_seconds=timeout)

    def record_result(self, result):  # NOSONAR (S3776)
        workflow, job = self.workflow, self.job
        self.intervention_ids[:] = list(dict.fromkeys([*self.intervention_ids, *result.get('interventionIds', [])]))
        meta = job.config['_ax_delegation']
        meta['scope_assignments'] = include_interventions(meta.get('scope_assignments', []),
            self.service.store.recent_interventions(job.session_id), self.intervention_ids)
        if workflow is None:
            return result
        terminal = workflow.record(result, job.chat.get_checkpoint(), yield_for_verification=
            _at_implementation_boundary(self.service.implementation_remaining(job.session_id)))
        meta['outcome'] = workflow.meta['outcome']
        meta['outcomeRecordedAt'] = workflow.meta['outcomeRecordedAt']
        self._snapshot_workflow()
        if terminal is not None:
            return terminal
        servers = job.config.get('mcpServers', {})
        setup_budget = self.service.setup_estimate(job.config) + RUNTIME['model']['final_answer_reserve_seconds']
        if not job.run.persistent and servers and workflow.remaining() <= setup_budget:
            meta['workflow']['state'] = 'checkpoint'
            return {**result, 'outcome': {**result['outcome'], 'reason': 'parent_budget_checkpoint',
                'remaining_work': [*result['outcome']['remaining_work'],
                    'Resume this session on a fresh parent turn; budget cannot cover MCP rediscovery']}}
        job.messages += [{'role': 'user', 'content': self.message},
                         {'role': 'assistant', 'content': result['answer']}]
        self.service._save(job, 'TASK_STATE_WORKING')

    def advance(self, result):
        """Prepare the next child turn; the shared turn driver passes the turn result."""
        self.last_result = result
        workflow, job = self.workflow, self.job
        if job.run.persistent:
            self.service.await_children(job.session_id, job.chat, job.messages, job.deadline)
            workflow.meta['checkpoint'] = job.chat.get_checkpoint()
        self.message = workflow.continuation(compact=bool(getattr(job.chat, 'supports_run_context', False)))
        emit_progress('workflow_checkpoint', turn=workflow.meta['turns'])


def run_child(service, job, workflow, intervention_ids):
    """Run an admitted child; the caller retains terminal persistence and cleanup.

    Keep the workflow created before startup and mutate consumed IDs in place,
    so the caller can preserve partial evidence and acknowledge IDs on failure.
    """
    return _run_turns(_ChildExecution(service, job, workflow, intervention_ids))
