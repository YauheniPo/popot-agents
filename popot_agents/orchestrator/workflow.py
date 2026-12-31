"""Bounded autonomous coordinator turns, persisted with the existing session."""
import hashlib
import json
import time
import uuid
from datetime import datetime, timezone

from popot_agents.prompts import render_prompt
from .recovery import can_continue
from popot_agents.runtime_config import RUNTIME
from popot_agents.progress import redact_text
from popot_agents.work_evidence import pr_progress_keys, tool_progress_receipt


from popot_agents.workflow_config import INPUT_REASONS, POLICY as POLICY, validate_policy as validate_policy, role_policy


def public_outcome_reason(outcome):
    reason = outcome.get('reason') if isinstance(outcome, dict) else None
    return redact_text(reason)[:240] if isinstance(reason, str) and reason.strip() else None


def include_interventions(authority, interventions, ids):
    """Retain only user comments whose server IDs the worker actually included."""
    return list(dict.fromkeys([*authority, *[item['message'] for item in interventions
                                            if item['id'] in ids]]))


def continuation_fields(meta, outcome):
    if (outcome or {}).get('reason') in INPUT_REASONS or can_continue(meta):
        return {'inputRunId': meta['run_id']}
    return {}


def public_workflow(saved, *, include_result=False):
    meta = (saved.get('roleConfig') or {}).get('_workflow')
    if not meta:
        return None
    result = {key: meta.get(key) for key in ('state', 'phase', 'turns', 'deadlineAt')}
    result.update(runId=meta.get('run_id'), startedAt=meta.get('started_at'),
                  finishedAt=meta.get('finished_at'), waitingFor=meta.get('waiting_for'))
    result['deadlineAt'] = datetime.fromtimestamp(meta['deadlineAt'], timezone.utc).isoformat()
    if meta.get('github'):
        result['github'] = meta['github']
    if meta['state'] in {'blocked', 'failed'}:
        result['reason'] = public_outcome_reason(meta.get('outcome'))
    if include_result and meta['state'] in {'completed', 'blocked', 'failed'}:
        messages = saved.get('messages', [])
        answer = messages[-1]['content'] if messages and messages[-1]['role'] == 'assistant' else ''
        result['result'] = {'answer': meta.get('blocked_message', answer), 'outcome': meta.get('outcome')}
        result['result'].update(continuation_fields(meta, meta.get('outcome')))
    return result


class WorkflowRun:
    def __init__(self, policy, message, previous=None):
        self.policy = policy
        self.meta = dict(previous) if previous else {
            'state': 'running', 'phase': 'checkpoint', 'turns': 0,
            'deadlineAt': time.time() + policy['total_seconds'], 'original_task': message,
            'no_progress': 0,
        }
        self.meta.setdefault('run_id', uuid.uuid4().hex)
        self.meta.setdefault('started_at', datetime.now(timezone.utc).isoformat())
        self.set_authorization(self.meta.get('authorization', [self.meta.get('original_task', message)]))
        if not previous and policy.get('verification_reserve_seconds'):
            # Advisory only. Honor explicit cutoffs already saved in older checkpoints.
            self.meta['verificationReserveSeconds'] = min(policy['verification_reserve_seconds'],
                                                          policy['total_seconds'])
        if (self.meta.get('state') == 'running' and self.meta.get('phase') == 'waiting_for_network'
                and _network_resume(self.meta)):
            self._credit_network_downtime()
        self.deadline = time.monotonic() + max(0, self.meta['deadlineAt'] - time.time())

    def _credit_network_downtime(self):
        now = time.time()
        pause = self.meta['networkResume']
        used = self.meta.get('networkWaitSeconds', 0)
        remaining = max(0, RUNTIME['timeouts']['network_wait_seconds'] - used)
        elapsed = min(remaining, max(0, now - pause['pausedAt']))
        self.meta['networkWaitSeconds'] = used + elapsed
        self.meta['networkResume'] = {**pause, 'pausedAt': now}
        for field in ('deadlineAt', 'implementationDeadlineAt'):
            if self.meta.get(field) is not None:
                self.meta[field] += elapsed

    def set_authorization(self, messages):
        if messages != self.meta.get('authorization'):
            self.meta.pop('pr_requirements', None)
            self.meta.pop('artifact_requirements', None)
        self.meta['authorization'] = messages

    def remaining(self):
        return max(0, self.deadline - time.monotonic())

    def begin(self):
        increment = 0 if self.meta.pop('awaiting_children',False) else 1
        self.meta.update(state='running', phase='executing', turns=self.meta['turns'] + increment)

    def record(self, result, checkpoint, *, yield_for_verification=False):
        if self.meta.get('childQuestions') and (result.get('outcome') or {}).get('questions'):
            self.meta['rootQuestions'] = result['outcome']['questions']
        if stopped := self.dependency_stop():
            if isinstance(checkpoint, dict):
                self.meta['checkpoint'] = checkpoint
            return stopped
        outcome = result.get('outcome')
        invalid = _outcome_rejection(outcome)
        if invalid:
            return self.stop(result, invalid)
        status = outcome['status']
        self.meta['outcome'] = outcome
        self.meta['outcomeRecordedAt'] = datetime.now(timezone.utc).isoformat()
        if status != 'partial':
            return self._finish(result, status, checkpoint)
        if not isinstance(checkpoint, dict):
            return self.stop(result, 'workflow_checkpoint_unavailable')
        self.meta['checkpoint'] = checkpoint
        if outcome.get('reason') == 'child_pending' and _pending_child_reports(checkpoint):
            return self._await_children(result)
        if yield_for_verification:
            return self._yield_for_verification(result, outcome)
        return self._advance_or_stop(result, checkpoint, outcome)

    def _finish(self, result, status, checkpoint):
        """Record a terminal state, keeping a checkpoint only for a failure."""
        self.meta.update(state=status, phase='finished',
                         finished_at=datetime.now(timezone.utc).isoformat())
        if status == 'completed':
            self.meta.pop('checkpoint', None)
        elif isinstance(checkpoint, dict):
            self.meta['checkpoint'] = checkpoint
        return result

    def _await_children(self, result):
        """Keep running while a pending child can still report."""
        if self.remaining() < 1:
            return self.stop(result, 'workflow_deadline_exhausted')
        self.meta.update(state='running', phase='checkpoint', awaiting_children=True)
        return None

    def _yield_for_verification(self, result, outcome):
        """Hand the turn to verification without changing the recorded outcome."""
        outcome = {**outcome, 'reason': 'verification_reserve'}
        self.meta.update(state='partial', phase='checkpoint', outcome=outcome)
        return {**result, 'outcome': outcome}

    def _advance_or_stop(self, result, checkpoint, outcome):
        """Continue the run unless progress, time or the turn budget ran out."""
        repair = checkpoint.get('pr_repair') or (self.meta.get('pr_requirements') or {}).get('repair')
        material = _progress_material(checkpoint, outcome, self.meta['authorization'],
                                      self.meta.get('observed_tools'), repair=repair)
        # Compaction can remove entire tool exchanges between coordinator turns.
        self.meta['observed_tools'] = {key: material[key] for key in ('tool_receipts', 'failed_observations')}
        fingerprint = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
        self.meta['no_progress'] = self.meta['no_progress'] + 1 if fingerprint == self.meta.get('fingerprint') else 0
        self.meta['fingerprint'] = fingerprint
        if self.meta['no_progress'] >= self.policy['max_no_progress']:
            return self.stop(result, 'workflow_no_progress')
        if self.remaining() < RUNTIME['timeouts']['min_turn_seconds']:
            return self.stop(result, 'workflow_deadline_exhausted')
        if self.meta['turns'] >= self.policy['max_turns']:
            return self.stop(result, 'workflow_turn_limit')
        self.meta.update(state='running', phase='checkpoint')
        return None

    def dependency_stop(self):
        if groups := self.meta.get('childQuestions'):
            self.meta.update(awaiting_children=False, waiting_for='user')
            questions = [*self.meta.get('rootQuestions', []),
                         *(item for group in groups.values() for item in group)]
            prompts = [item['question'] for item in questions]
            prior = self.meta.get('outcome') or {}
            return self.stop({'answer': '\n'.join(prompts), 'outcome': {
                **prior, 'questions': questions, 'remaining_work': prompts}}, 'user_input_required')
        if block := self.meta.get('publicationBlock'):
            self.meta.update(awaiting_children=False, waiting_for=None)
            instruction = ('Approve the exact revision in the AX terminal.'
                           if block['reason'] == 'publication_approval_required'
                           else 'Verify the remote effect before continuing. Do not replay the write.')
            detail = f"Child session {block['session']}. {instruction}"
            prior = self.meta.get('outcome') or {}
            return self.stop({'answer': detail, 'outcome': {**prior, 'remaining_work': [detail]}}, block['reason'])
        if child := self.meta.get('providerDnsBlock'):
            self.meta.update(awaiting_children=False, waiting_for=None)
            detail = f'Provider DNS recovery failed in child session {child}'
            prior = self.meta.get('outcome') or {}
            return self.stop({'answer': detail, 'outcome': {**prior, 'errors': [*prior.get('errors', []), detail],
                'remaining_work': ['Restore provider DNS and resume from the saved checkpoint.']}},
                'provider_dns_unavailable')
        if block := self.meta.get('discoveryBlock'):
            return self.stop_discovery(block)
        return None

    def stop_discovery(self, block):
        detail = f"{block['role']} failed discovery on {block['server']} in sessions " + ', '.join(block['sessions'])
        prior = self.meta.get('outcome') or {}
        self.meta.update(awaiting_children=False, waiting_for=None)
        return self.stop({'answer': detail, 'outcome': {**prior, 'errors': [*prior.get('errors', []), detail],
            'remaining_work': ['Restore the MCP connection and reconcile saved child work before resuming.']}},
            'repeated_mcp_discovery_failure')

    def stop(self, result, reason):
        self.meta.pop('networkResume', None)
        prior = result.get('outcome')
        outcome = {**(prior if isinstance(prior, dict) else {}), 'status': 'blocked', 'reason': reason}
        for key in ('evidence', 'errors', 'remaining_work'):
            items = outcome.get(key)
            outcome[key] = [item for item in items if isinstance(item, str) and item.strip()] if isinstance(items, list) else []
        outcome['remaining_work'] = outcome['remaining_work'] or ['Workflow needs reconciliation before continuing']
        if reason == 'workflow_no_progress':
            recovery = ('Reconcile external effects and local work in the same session; give a concrete new '
                        'instruction for the remaining work or report the blocker without repeating the unchanged task')
            if recovery not in outcome['remaining_work']:
                outcome['remaining_work'].append(recovery)
        self.meta.update(state='blocked', phase='finished', outcome=outcome,
                         finished_at=datetime.now(timezone.utc).isoformat(),
                         outcomeRecordedAt=datetime.now(timezone.utc).isoformat())
        if reason in INPUT_REASONS:
            self.meta['waiting_for'] = 'user'
        self.meta['blocked_message'] = 'Autonomous workflow blocked (' + reason + ').\n' + result.get('answer', '')
        return {**result, 'answer': self.meta['blocked_message'],
                'outcome': outcome}

    def continuation(self, *, compact=False):
        outcome = self.meta['outcome']
        checkpoint = self.meta.get('checkpoint') or {}
        repair = checkpoint.get('pr_repair') and outcome.get('reason') == 'work_budget_exhausted'
        prefix = (_turn_prefix(self) +
                  f'{max(0, self.policy["max_turns"] - self.meta["turns"])} coordinator turns remain; '
                  f'{int(self.remaining())} seconds remain before the workflow deadline.\n' +
                  render_prompt('workflow/continuation') + '\n' +
                  (render_prompt('workflow/stalled') + '\n' if self.meta.get('no_progress') else '') +
                  (render_prompt('workflow/repair_turn') + '\n' if repair else '') +
                  ('Original authorization remains in the server-provided scope and saved checkpoint.\n'
                   if compact else 'Original task and authorization (unchanged):\n' + self.meta['original_task']) +
                  '\nSaved reported evidence and remaining work (verify before relying on it):\n')
        space = RUNTIME['limits']['message_chars'] - len(prefix)
        if space < 200:
            raise ValueError('workflow continuation context exceeds the message limit')
        if compact:
            # The worker has the full checkpoint and tool history on resume.
            outcome = {key: outcome[key] for key in ('status', 'reason', 'revision', 'remaining_work',
                       'errors', 'verification_status', 'findings') if key in outcome}
        report = json.dumps(outcome, ensure_ascii=False)
        if len(report) > space:
            # A tool log or encoded artifact must not displace the next assigned action.
            fields = ('status', 'reason', 'revision', 'remaining_work', 'errors',
                      'verification_status', 'findings', 'evidence')
            report = 'Checkpoint excerpt (full report retained):\n' + '\n'.join(
                f'{key}: {json.dumps(outcome[key], ensure_ascii=False)}' for key in fields if key in outcome)
        return prefix + report[:space]


def run_history(saved, current):
    config = (saved or {}).get('roleConfig') or {}
    history = list(config.get('_workflow_runs', []))
    previous = config.get('_workflow')
    if previous and previous.get('run_id') != current.meta['run_id']:
        entry = {k:previous.get(k) for k in ('run_id','started_at','finished_at','deadlineAt','state','turns','publication_scope')}
        entry['run_id'] = entry['run_id'] or 'legacy-' + (saved or {})['sessionId']
        entry['reason'] = previous.get('outcome', {}).get('reason')
        history = [item for item in history if item.get('run_id') != entry['run_id']] + [entry]
    return history[-20:]


def _network_resume(meta):
    pause = meta.get('networkResume')
    return (isinstance(pause, dict) and isinstance(pause.get('message'), str) and bool(pause['message'].strip())
            and (pause.get('dependency') is True or isinstance(pause.get('dependency'), str) and bool(pause['dependency']))
            and type(pause.get('spent')) in (int, float) and pause['spent'] >= 0
            and type(pause.get('pausedAt')) in (int, float) and pause['pausedAt'] > 0)


def recoverable_phase(meta):
    """Only resume at a server-recorded boundary outside a worker send."""
    phase = meta.get('phase')
    if phase == 'queued':
        return meta.get('turns') == 0 and bool(meta.get('original_task'))
    checkpoint = meta.get('checkpoint')
    if not isinstance(checkpoint, dict) or checkpoint.get('run_id', meta['run_id']) != meta['run_id']:
        return False
    if phase == 'waiting_for_network':
        return _network_resume(meta) and bool(
            not checkpoint or checkpoint.get('network_pause') or meta['networkResume'].get('setup'))
    return phase == 'checkpoint'


def recovery_message(workflow):
    meta = workflow.meta
    if meta['phase'] == 'queued':
        return meta['original_task']
    if meta['phase'] == 'waiting_for_network':
        return meta['networkResume']['message']
    return workflow.continuation()


def recover_workflows(server, policy, token):
    """Resume queued, checkpointed or parked work, never an uncertain send."""
    from threading import Thread, current_thread
    from http.client import HTTPConnection, HTTPException
    import sys
    if getattr(server, '_workflow_closing', False):
        return
    if time.monotonic() < getattr(server, '_workflow_recover_at', 0):
        return
    server._workflow_recover_at = time.monotonic() + RUNTIME['sessions']['prune_interval_seconds']
    try:
        candidates = server.store.running_workflows()
    except OSError:
        return

    def report_error(sid, exc):
        print(json.dumps({'event': 'workflow_recovery_error', 'session_id': sid,
                          'error_type': type(exc).__name__}), file=sys.stderr, flush=True)

    def resume(saved):
        sid = saved['sessionId']
        try:
            workflow = WorkflowRun(role_policy(saved['roleConfig'], policy, stored=True), '', saved['roleConfig']['_workflow'])
            host, port = server.server_address[:2]
            host = '127.0.0.1' if host == '0.0.0.0' else host
            meta = workflow.meta
            body = json.dumps({'sessionId': sid, 'message': recovery_message(workflow),
                               'recoveryPoint': [meta['run_id'], meta['phase'], meta['turns']]}).encode()
            # Recovery re-enters this process' own API over loopback: dial the socket
            # directly so no clear-text URL is encoded and no ambient proxy applies.
            connection = HTTPConnection(host, port, timeout=max(1, workflow.remaining()) + 30)
            try:
                connection.request('POST', '/messages', body=body,
                    headers={'Content-Type':'application/json', 'X-Popot-Workflow-Recovery':token})
                response = connection.getresponse()
                response.read()
                if response.status >= 400:
                    raise OSError(f'recovery request rejected with status {response.status}')
            finally:
                connection.close()
        except (OSError, ValueError, HTTPException) as exc:
            # The executing request owns its failure state. Never replay an uncertain send.
            report_error(sid, exc)
        finally:
            with server.live_lock:
                server._workflow_recovering.discard(sid)
                server._workflow_threads.discard(current_thread())

    for sid, run_id in candidates:
        lock = server.session_lock(sid)
        if not lock.acquire(blocking=False):
            continue
        try:
            with server.live_lock:
                if sid in server._workflow_recovering:
                    continue
            saved = server.store.get(sid)
            config = (saved or {}).get('roleConfig') or {}
            meta = config.get('_workflow') or {}
            if meta.get('state') != 'running' or meta.get('run_id') != run_id:
                continue
            selected_policy = role_policy(config, policy, stored=True)
            if selected_policy is None:
                continue
            workflow = WorkflowRun(selected_policy, '', meta)
            if not recoverable_phase(meta):
                checkpoint = meta.get('checkpoint')
                checkpoint = checkpoint if isinstance(checkpoint, dict) else {}
                pending = [value.get('session_id') for _, value in checkpoint.get('failed_delegations', [])
                           if isinstance(value, dict) and value.get('pending')]
                prior = meta.get('outcome')
                prior = prior if isinstance(prior, dict) else {}
                errors = prior.get('errors') if isinstance(prior.get('errors'), list) else []
                workflow.stop({'answer':'API restarted during execution; reconcile external effects before continuing.',
                               'outcome':{**prior,
                                   'failure':{'code':'api_restart_during_execution', 'stage':'unknown',
                                              'error_type':'ProcessRestart',
                                              'childSessionIds':list(dict.fromkeys(
                                                  sid for sid in pending if isinstance(sid,str)))},
                                   'errors':[*errors, 'API restarted during execution; external effects require reconciliation']}},
                              'workflow_interrupted_execution')
                server.store.save(sid, saved['agent'], saved['messages'], saved['role'],
                                  {**saved['roleConfig'], '_workflow': workflow.meta})
            elif workflow.remaining() < RUNTIME['timeouts']['min_turn_seconds'] or (
                    meta['turns'] >= selected_policy['max_turns'] and not meta.get('awaiting_children')
                    and meta['phase'] != 'waiting_for_network'):
                workflow.stop({'answer':''}, 'workflow_budget_exhausted')
                server.store.save(sid, saved['agent'], saved['messages'], saved['role'],
                                  {**saved['roleConfig'], '_workflow': workflow.meta})
            else:
                with server.live_lock:
                    if len(server._workflow_recovering) >= policy['max_concurrent']:
                        continue
                    server._workflow_recovering.add(sid)
                    thread = Thread(target=resume, args=(saved,), name='workflow-recovery-' + sid, daemon=True)
                    server._workflow_threads.add(thread)
                    thread.start()
        except OSError as exc:
            report_error(sid, exc)
        finally:
            lock.release()

def _outcome_rejection(outcome):
    """The stop reason for an unusable outcome, or None when it can be recorded."""
    if not isinstance(outcome, dict) or outcome.get('status') not in {'completed', 'partial', 'blocked', 'failed'}:
        return 'workflow_missing_outcome'
    for key in ('evidence', 'remaining_work', 'errors'):
        if not isinstance(outcome.get(key), list) or any(not isinstance(item, str) for item in outcome[key]):
            return 'workflow_invalid_outcome'
    if outcome['status'] != 'completed':
        return None
    evidence = any(item.strip() for item in outcome['evidence'])
    unfinished = any(item.strip() for key in ('remaining_work', 'errors') for item in outcome[key])
    return 'workflow_unverified_completion' if not evidence or unfinished else None


def _pending_child_reports(checkpoint):
    """Whether the checkpoint still carries a pending child report."""
    return any(value.get('pending') for _, value in checkpoint.get('failed_delegations', []))


def _child_progress(children):
    # A new sandbox for the same work does not constitute a new result.
    keys = set()
    for child in children.values():
        outcome = child.get('outcome') or {}
        result = [child.get('role'), child.get('work_key'), child.get('stage'),
                  outcome.get('revision'), outcome.get('verification_status'), outcome.get('findings'),
                  [a.get('sha256') for a in outcome.get('artifacts', [])],
                  sorted(pr_progress_keys(child.get('observations', [])))]
        if not any(result[3:]):
            result.append(outcome.get('evidence'))
        keys.add(hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest())
    return sorted(keys)


def _tool_messages(messages):
    calls = {call.get('id'): call.get('function', {}) for item in messages
             if isinstance(item, dict) and item.get('role') == 'assistant'
             for call in item.get('tool_calls') or [] if isinstance(call, dict)}
    for item in messages:
        if not isinstance(item, dict) or item.get('role') != 'tool':
            continue
        operation = calls.get(item.get('tool_call_id')) or {}
        yield item, operation


def _progress_receipt(item, operation, repair):
    name = operation.get('name')
    if name in {'delegate_task', 'delegate_plan', 'await_tasks', 'utc_time'}:
        return None
    receipt = _tool_message_receipt(item, operation or None)
    if repair and receipt and receipt[0] != 'inspection' and name not in {
            'read_file', 'read_child_artifact', 'read_tool_output', 'project_inspect'}:
        # Other commands and CI polls have normalized, revision-bound receipts below.
        return None
    return receipt


def _progress_material(checkpoint, outcome, authorization, observed=None, *, repair=False):
    """Material that decides whether this checkpoint made new progress."""
    material = {key: sorted(outcome[key]) for key in ('evidence', 'remaining_work', 'errors')}
    observed = observed or {}
    receipts = set(observed.get('tool_receipts', ()))
    failures = set(observed.get('failed_observations', ()))
    used_tools = bool(receipts or failures)
    messages = checkpoint.get('messages', [])
    for item, operation in _tool_messages(messages):
        used_tools = True
        receipt = _progress_receipt(item, operation, repair)
        if receipt is None:
            continue
        kind, value = receipt
        if kind == 'failure':
            failures.add(value)
        else:
            receipts.add(value)
    children = checkpoint.get('completed_delegations', {})
    # A rewritten summary cannot substitute for new observations or child work.
    # Text-only assignments can still advance without invoking tools.
    if used_tools or children or repair:
        material = {'completed_delegations': _child_progress(children)}
    if repair:
        material['tree'] = checkpoint.get('pr_tree')
        receipts.update(pr_progress_keys(checkpoint.get('tool_evidence', [])))
        receipts.update(checkpoint.get('pr_observations', []))
    material['tool_receipts'] = sorted(receipts)
    material['failed_observations'] = sorted(failures)
    material['authorization'] = authorization
    return material


def _tool_message_receipt(item, operation=None):
    """`(kind, digest)` for a tool message, or None when it proves no work."""
    if '_ax_progress_receipt' in item:
        saved = item['_ax_progress_receipt']
        return tuple(saved) if saved is not None else None
    return tool_progress_receipt(item.get('content', ''), operation)


def _turn_prefix(workflow):
    """The opening line that says which coordination turn this prompt resumes."""
    turns = workflow.meta['turns']
    if not workflow.meta.get('awaiting_children'):
        return f'Coordinator turn {turns} finished; begin turn {turns + 1}.\n'
    if workflow.meta.get('verificationPhaseStarted'):
        return f'Resume coordinator turn {turns} for verification.\n'
    return f'Child wait finished; resume coordinator turn {turns}.\n'
