"""AX session lifecycle and callbacks for the Pi agent loop."""

import hashlib
import json
import math
import os
import re
import time
import uuid
from copy import deepcopy
from pathlib import Path
from urllib import request
from urllib.parse import urlsplit

from popot_agents import progress, tools
from popot_agents.child_results import ChildResults
from popot_agents.progress import redact_text, worker_model_scope
from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import RUNTIME, validate_model_parameters
from popot_agents.skills import prepare_role_config
from popot_agents.telemetry import VERSION, payload_attributes, safe_value
from popot_agents.tools import (
    COPY_CHILD_ARTIFACT_SCHEMA,
    READ_CHILD_ARTIFACT_SCHEMA,
    TOOL_SCHEMAS,
    ToolExecutionError,
    ToolInputError,
    prepare_pr_checkout,
)
from popot_agents.work_evidence import (
    observe_tool_result,
    pr_progress_keys,
    retain_evidence,
)
from popot_agents.workflow_config import (
    INPUT_REASONS,
    final_answer_reserve,
    repository_handoff_reserve,
    role_policy,
    tool_round_threshold,
)

from popot_agents.network import NetworkSetupUnavailable
from .contracts import WorkflowCheckpoint
from .git_checks import GitChecks
from . import mcp_client, tool_calls, turn_request, turn_result
from .context import refresh_repository_handoff, upsert_context
from .delegation_plan import DelegationPlan
from .delegation_policy import WORK_KEY_PATTERN, available_roles, verification_allows_role
from .final_result import without_format_repairs
from .model_transport import (
    _FinalAnswerRequired,
    _ModelRequestError,
    _NetworkOffline,
    _ProviderDnsBlocked,
    _TurnDeadlineExceeded,
)
from .pi_harness import ModelReply, run_pi
from .review_progress import NAME as REVIEW_CHECKPOINT
from .review_progress import SCHEMA as REVIEW_SCHEMA
from .review_progress import ReviewProgress
from .task_contract import ContractError, answer_texts, model_contract, rate_limit_result
from .turn_memory import TurnMemory, project_dataset
from .user_input import question_tool
from .verification import (
    acceptance_revision,
    published_pr_state,
    readiness_observation,
    requested_pull_request,
)

# Guidance must leave the model request its minimum plus room for the request handshake.
_GUIDANCE_HANDSHAKE_SECONDS = 1.0


def _pending_interventions() -> list[dict]:
    url, token = os.getenv('AX_DELEGATION_URL'), os.getenv('AX_DELEGATION_TOKEN')
    if not url or not token:
        return []
    call = request.Request(url.rstrip('/') + '/interventions', data=b'{}',
                           headers={'Authorization': 'Bearer ' + token,
                                    'Content-Type': 'application/json'}, method='POST')
    try:
        with request.urlopen(call, timeout=2) as response:
            items = json.load(response).get('interventions', [])
        if not isinstance(items, list):
            raise TypeError('invalid intervention list')
        return [item for item in items if isinstance(item, dict)
                and isinstance(item.get('id'), str) and isinstance(item.get('message'), str)]
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        progress.trace_event('intervention_poll_failed', error_type=type(exc).__name__)
        return []


def _turn_budget(timeout_seconds: float | None) -> float:
    """Validate the turn budget for this request and return it in seconds."""
    turn_timeout = float(os.getenv('HARNESS_TURN_TIMEOUT_SECONDS',
                                  str(RUNTIME['timeouts']['turn_seconds'])))
    if not math.isfinite(turn_timeout) or turn_timeout <= 0:
        raise ValueError('HARNESS_TURN_TIMEOUT_SECONDS must be positive and finite')
    if timeout_seconds is not None:
        if type(timeout_seconds) not in {int, float} or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError('timeout_seconds must be positive and finite')
        turn_timeout = min(turn_timeout, timeout_seconds)
    if turn_timeout < RUNTIME['timeouts']['min_turn_seconds']:
        raise ValueError('Insufficient turn budget; no model or memory session started')
    return turn_timeout


def _memory_messages(messages: list, run_context) -> list:
    """Select the messages that may seed the memory session."""
    if run_context is None:
        return messages
    if not isinstance(run_context, dict) or any(not isinstance(run_context.get(k,[]),list)
            or any(not isinstance(s,str) for s in run_context.get(k,[])) for k in ('authorization','assignments')):
        raise ValueError('invalid server run context')
    # Continuations and delegated assignments contain reported evidence;
    # only the server's user-authored scope may select a project brain.
    return [{'role': 'user', 'content': text} for text in run_context.get('authorization', [])]


def _checkpoint_matches_run(state: WorkflowCheckpoint | None, run_context) -> bool:
    """Allow checkpoints from the current run or a resumed input request."""
    run_id = run_context.get('run_id') if isinstance(run_context, dict) else None
    if not state or not state.get('messages'):
        return False
    if not run_id or state.get('run_id') == run_id:
        return True
    resumed = run_context.get('input_resumed_from')
    return bool(resumed and state.get('run_id') == resumed
                and (state.get('outcome') or {}).get('reason') in INPUT_REASONS)


def _task_messages(task):
    if isinstance(task, str):
        return [{'role': 'user', 'content': task}]
    return list(task)


def _refined_role_config(role_config, messages, extra_tools, deadline, state, run_context):
    if (role_config.get('harness2', {}).get('enabled') and (run_context or {}).get('stage') != 'pr_readiness'
            and not _checkpoint_matches_run(state, run_context)):
        from .harness2 import refine_role
        return refine_role(messages, role_config, deadline=deadline,
                           tool_names=list(extra_tools or {}))
    return role_config


def _create_session(task, role_config, extra_tools, memory, deadline, turn_timeout, state,
                    discovery_cache, run_context):
    try:
        return PiSession(task, role_config, extra_tools=extra_tools, memory=memory,
                         deadline=deadline, turn_timeout=turn_timeout, state=state,
                         discovery_cache=discovery_cache, run_context=run_context), None
    except ContractError as exc:
        if exc.offline and (run_context or {}).get('network_recovery'):
            raise NetworkSetupUnavailable from exc
        if exc.rate_limited and state is not None and run_context:
            if not _checkpoint_matches_run(state, run_context):
                state.clear()
            result = rate_limit_result(state)
            memory.outcome = result['outcome']
            state.update(run_id=run_context.get('run_id'), outcome=memory.outcome)
            return None, result['answer']
        raise


def _run_session_turn(session, memory, state, run_context):
    try:
        answer = session.run()
    except ContractError as exc:
        if state is None:
            raise
        if exc.offline and (run_context or {}).get('network_recovery'):
            return turn_result.wait_for_network(session, session.current_round), False
        if exc.rate_limited:
            return turn_result.contract_rate_limit(session), False
        raise
    finally:
        if session.ci_watch:
            session.release_ci()
    return answer, memory.run_complete


@worker_model_scope()
def run_session(task: str | list[dict[str, str]], role_config: dict | None = None,
             *, extra_tools: dict | None = None, timeout_seconds: float | None = None,
             state: dict | None = None, discovery_cache=None, run_context=None) -> str:
    turn_timeout = _turn_budget(timeout_seconds)
    messages = _task_messages(task)
    memory_context = _memory_messages(messages, run_context)
    role_config = prepare_role_config(role_config)
    deadline = time.monotonic() + turn_timeout
    # Login and session creation can each consume one request before the model runs.
    memory = TurnMemory(role_config, memory_context, session_request_limit=turn_timeout / 4)
    memory.network_recovery = bool((run_context or {}).get('network_recovery'))
    memory.start_session()
    success = False
    try:
        role_config = _refined_role_config(role_config, messages, extra_tools, deadline, state, run_context)
        session, answer = _create_session(task, role_config, extra_tools, memory, deadline, turn_timeout,
                                          state, discovery_cache, run_context)
        if session is None:
            return answer
        answer, success = _run_session_turn(session, memory, state, run_context)
        return answer
    except Exception as exc:
        memory.outcome = {'status': 'failed', 'reason': 'execution_error',
                          'errors': [type(exc).__name__ + ': ' + redact_text(str(exc))[:400]]}
        raise
    finally:
        memory.finish_session(success)


class PiSession:
    def __init__(self, task: str | list[dict[str, str]], role_config: dict,  # NOSONAR (S3776)
                 *, extra_tools: dict | None = None, memory, deadline, turn_timeout,
                 state: dict | None = None, discovery_cache=None, run_context=None):
        self.role_config = role_config
        self.extra_tools = extra_tools
        self.memory = memory
        self.deadline = deadline
        self.turn_timeout = turn_timeout
        self.state = state
        self.discovery_cache = discovery_cache
        self.run_context = run_context
        self.base_url = os.environ.get("HARNESS_BASE_URL", "").rstrip("/")
        self.model = os.environ.get("HARNESS_MODEL", "")
        if not self.base_url.startswith(("http://", "https://")) or not self.model:
            raise ValueError("HARNESS_BASE_URL and HARNESS_MODEL are required")
        self.upstream_host = os.getenv('HARNESS_UPSTREAM_HOST', urlsplit(self.base_url).hostname)
        self.sophea_qwen = ((self.upstream_host == 'platform.sophea.ai' and self.model == 'qwen4-max:free')
                       or (self.upstream_host == 'omniroute' and self.model == 'ax-free'))
        self.allowed = self.role_config.get("tools", [])
        self.export_deadline = self.deadline
        self.ci_watch = None
        self.ci_updated = False
        self.assessment_stage = (self.run_context or {}).get('stage') == 'pr_readiness'
        self.repository_handoff = (not self.assessment_stage and self.role_config.get('_ax_role') in {'backend_engineer', 'frontend_engineer'}
                              and 'bash' in self.allowed
                              and self.role_config.get('permissions', {}).get('shell') is True)
        if self.repository_handoff:
            # Leave part of the remaining turn for the file worker even if the final model request times out.
            self.deadline -= repository_handoff_reserve(self.deadline - time.monotonic())
        progress.trace_event('harness_started', telemetry_version=VERSION,
               harness_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
               input_sha256=payload_attributes('input', task)['popot.input.sha256'],
               role_sha256=payload_attributes('role', self.role_config or {})['popot.role.sha256'],
               config=safe_value({
                   'role': (self.role_config or {}).get('_ax_role'),
                   'tools': (self.role_config or {}).get('tools', []),
                   'permissions': (self.role_config or {}).get('permissions', {}),
                   'coordination': (self.role_config or {}).get('coordination', {}),
                   'engine': 'pi',
                   'turn_timeout_seconds': self.turn_timeout, 'runtime': RUNTIME,
                   'resuming': bool(self.state), 'run_id': (self.run_context or {}).get('run_id')}))

        self._restore(task)
        self.memory.resumed = self.resuming
        self._configure_tools()
        self.recall_context = None
        turn_request.initialize(self)
        readback = self.network_pause or (self.run_context or {}).get('resumed_from')
        self.recovery_target = self.pull_request() if readback else None
        self.needs_readback = self.recovery_target is not None
        self.refresh_attempted = set()
        if not self.schemas:
            self.final_reserve = 0
        self.forced_final = False
        self.model_failure = None
        self.model_http_status = None
        self.current_round = 1
        self.format_error = 'invalid final result in the saved checkpoint' if self.repairing_checkpoint else None
        self.final_validation_error = self.format_error
        self.invalid_results = 0
        self.input_errors = {}
        self.child_recovery_errors = {}
        self.structural_blocker = None
        self.requested_wait = None
        self.reconciliation_requested = False
        self.read_results = set()
        self.repeated_results = 0
        self.output_read_loop = None
        self.rejected_final_formats = set()
        self.check_cache = self._resumed_checks() if self.resuming else {}
        self._load_dependency_checks()
        self.git_checks = GitChecks(self.role_config)
        if self.resuming and self.git_checks.profiles:
            self.git_checks.pending.update(self.state.get('pending_git_checks', []))
        # Pi yields at the turn deadline unless the role explicitly limits rounds.
        self.max_tool_rounds = self.role_config.get('max_tool_rounds', math.inf)
        self.submission_budget = 10 if self.run_context is not None else 60

    def _resumed_checks(self):
        if not self.run_id:
            return {}
        key = self.state.get('last_passed_suite')
        source = self.run_context.get('session_id')
        if not key or not source or self.state.get('run_id') != self.run_id:
            return {}
        for receipt in reversed(self.tool_evidence):
            if receipt.get('suiteKey') == key and receipt.get('runId') == self.run_id:
                return {key: dict(receipt, sourceSessionId=source)}
        return {}

    def _load_dependency_checks(self):
        context = self.run_context or {}
        revision = context.get('target_revision')
        if self.resuming or not self.run_id or not revision:
            return
        for receipt in context.get('dependency_checks', []):
            if receipt['runId'] == self.run_id and receipt['revision'] == revision:
                self.check_cache[receipt['suiteKey']] = receipt

    def _restore(self, task):  # NOSONAR (S3776)
        self.messages = [{"role": "user", "content": task}] if isinstance(task, str) else list(task)
        self.user_context = list(self.messages)
        if self.run_context is not None:
            self.user_context = [{'role': 'user', 'content': text} for text in self.run_context.get('authorization', [])]
            self.user_context.extend({'role': 'assigning_agent', 'content': text} for text in self.run_context.get('assignments', []))
            # Bind receipts to clarified targets without expanding delegation authority.
            self.user_context.extend({'role': 'clarification', 'content': text}
                                     for text in answer_texts(self.run_context.get('user_answers', [])))
            previous_answer = next((m for m in reversed(self.messages) if m.get('role')=='assistant'),None)
            if previous_answer:
                self.user_context.append(previous_answer)
        self.run_id = (self.run_context or {}).get('run_id')
        self.recovery_limit = role_policy(self.role_config, stored=True)['max_child_recoveries']
        self.resuming = bool(_checkpoint_matches_run(self.state, self.run_context) and
                        self.state.get('outcome', {}).get('status') in {'partial', 'blocked', 'failed'})
        self.implementation_possible = self.resuming and self.state.get('implementation_possible') is not False
        # Older checkpoints may contain unpublished work in a manually chosen checkout.
        self.auto_checkout = self.resuming and self.state.get('auto_pr_checkout') is True
        self.network_pause = self.state.get('network_pause') if self.resuming else None
        self.checkout = None
        self.checkout_error = None
        self.repository_context = ''
        self.repairing_checkpoint = bool(self.resuming and self.state.get('outcome', {}).get('reason') == 'invalid_final_result')
        self.included_intervention_ids = set(self.state.get('included_intervention_ids', [])) if self.resuming else set()
        self.delivered_intervention_ids = set(self.state.get('intervention_ids', [])) if self.resuming else set()
        self.user_updates = dict(self.state.get('user_updates', {})) if self.resuming else {}
        self.initial_updates = len(self.user_updates)
        if self.resuming and self.state.get('memory_scope_changed'):
            self.memory.enabled = False
            self.memory.scope_changed = True
        self.updates_sent_to_child = {}
        for text in self.user_updates.values():
            if not any(m.get('role') == 'user' and m.get('content') == text for m in self.user_context):
                self.user_context.append({'role': 'user', 'content': text})
        self.headers = {"Content-Type": "application/json"}
        if (self.run_context or {}).get('network_recovery') and self.state is not None:
            self.headers['X-Popot-Network-Wait'] = '1'
        chat_id = os.environ.get('HARNESS_CHAT_ID','')
        if len(chat_id)==16 and all(c in '0123456789abcdef' for c in chat_id):
            self.headers['X-Popot-Session-Id'] = chat_id
            self.headers['X-Popot-Root-Session-Id'] = chat_id
            self.headers['X-Popot-Run-Id'] = (self.run_context or {}).get('run_id') or uuid.uuid4().hex
        if (self.run_context or {}).get('run_id'):
            self.headers['X-Popot-Run-Id'] = self.run_context['run_id']
        if (self.run_context or {}).get('root_session_id'):
            self.headers['X-Popot-Root-Session-Id'] = self.run_context['root_session_id']
        self.model_parameters = {key: value for key, value in RUNTIME["model"].items()
                            if key in {"temperature", "max_tokens"} and value is not None}
        self.model_parameters.update(validate_model_parameters(
            json.loads(os.getenv("HARNESS_MODEL_PARAMETERS_JSON", "{}"))))
        key_env = os.environ.get("HARNESS_API_KEY_ENV")
        if key_env:
            key = os.environ.get(key_env)
            if not key:
                raise ValueError(f"required environment variable is missing: {key_env}")
            self.headers["Authorization"] = f"Bearer {key}"
        if self.assessment_stage:
            self.requirements, self.artifact_requirements = self.infer_contract()
        elif self.network_pause:
            self.requirements = self.network_pause['requirements']
            self.artifact_requirements = self.network_pause['artifact_requirements']
        elif self.run_context is not None and not self.user_updates and not self.run_context.get('assignments'):
            self.requirements = self.run_context.get('pr_requirements')
            self.artifact_requirements = self.run_context.get('artifact_requirements', {})
        else:
            self.requirements, self.artifact_requirements = self.infer_contract()
        if self.resuming:
            # Older checkpoints can contain clipped recall JSON. Rebuild the memory
            # block from this turn's project, even when the new search is empty.
            prefix = render_prompt('memory/context') + '\n['
            saved = [m for m in without_format_repairs(self.state['messages'])
                     if not (m.get('role') == 'user' and str(m.get('content')).startswith(prefix))
                     and not (m.get('role') == 'system' and str(m.get('content')).startswith('Post-push PR observation:'))]
            self.messages = saved if self.network_pause else [*saved, self.messages[-1]]
            refresh_repository_handoff(self.messages, self.role_config.get('instructions', ''))
        # Pass only bounded identifiers to the unprivileged repository reader.
        assignments = (self.run_context or {}).get('assignments', [])
        graph_task = self.memory.task if isinstance(self.memory.task, str) else ''
        if assignments:
            graph_task = assignments[-1][:4000] + ' ' + graph_task
        focus = re.findall(r'\b[a-zA-Z_]\w{2,79}\b', graph_task)
        self.graph = {'focus': list(dict.fromkeys(focus))[:64]} if focus else None

    def _configure_tools(self):  # NOSONAR (S3776)
        self.extra_tools = dict(self.extra_tools or {})
        self.questions = []
        if (self.run_context or {}).get('interactive'):
            self.extra_tools['ask_user'] = question_tool(self.run_context, self.questions)
        if 'delegate_task' in self.extra_tools:
            # Scope is local to the parent assignment.
            delegation = dict(self.extra_tools['delegate_task'])
            delegation['schema'] = deepcopy(delegation['schema'])
            delegation['schema']['function']['parameters']['properties']['scope'] = {
                'type': 'string', 'enum': ['subtask', 'whole_task'],
                'description': render_prompt('delegation/scope')}
            delegation['schema']['function']['parameters']['properties']['work_key'] = {
                'type': 'string', 'pattern': WORK_KEY_PATTERN,
                'description': 'Give each independent deliverable a stable short key. Reuse it when rephrasing '
                               'the same assignment. Use distinct keys for parallel tasks, even in one project. '
                               'Use session_id for continuation.'}
            delegation['schema']['function']['parameters']['properties']['revision'] = {
                'type':'string', 'pattern':'^[a-fA-F0-9]{40}$',
                'description':'Exact target commit SHA. The runtime shares matching tool-observed check receipts; verify scope, provenance and working-tree changes before reusing them.'}
            delegation['schema']['function']['parameters']['properties']['stage'] = {
                'type': 'string', 'enum': ['pr_readiness', 'subtask', 'consultation'],
                'description': 'Use pr_readiness for a PR assessment, consultation for read-only backend/frontend '
                               'advice without changes, shell or delegation, and subtask for other work.'}
            if self.requirements:
                parameters = delegation['schema']['function']['parameters']
                parameters['required'] = [*parameters.get('required', []), 'stage']
            self.extra_tools['delegate_task'] = delegation
        self.mcp_servers = {} if self.assessment_stage else self.role_config.get("mcpServers", {})
        if self.mcp_servers and self.discovery_cache is None:
            self.discovery_cache = mcp_client.DiscoveryCache()
        self.final_reserve = final_answer_reserve(self.turn_timeout)
        discovery_budget = (max(0.0, self.deadline - time.monotonic() - self.final_reserve)
                            if self.mcp_servers and not self.repairing_checkpoint else 0.0)
        self.mcp_tools = {}
        if discovery_budget:
            recovery = {'network_recovery': True} if 'X-Popot-Network-Wait' in self.headers else {}
            self.mcp_tools = mcp_client.discover_tools(self.mcp_servers, timeout_seconds=discovery_budget,
                                                       cache=self.discovery_cache, **recovery)
        self.memory_warnings = list(self.discovery_cache.warnings) if self.discovery_cache is not None else []
        # Writes use the curated runtime capture, not arbitrary model-selected text.
        self.mcp_tools.pop('mcp__cognee__remember', None)
        self.reviewer = self.role_config.get('name', self.role_config.get('_ax_role')) == 'code_reviewer'
        self.review_progress = None
        if self.reviewer:
            progress_state = self.state.get('review_progress') if self.resuming else None
            self.review_progress = ReviewProgress(progress_state)
        if self.review_progress:
            self.extra_tools[REVIEW_CHECKPOINT] = {'schema': REVIEW_SCHEMA, 'call': self.review_progress.record}
        self.schemas = [TOOL_SCHEMAS[name] for name in self.allowed]
        self.schemas.extend(item["schema"] for item in self.mcp_tools.values())
        if (self.mcp_tools or 'bash' in self.allowed) and 'read_tool_output' not in self.allowed:
            self.allowed = [*self.allowed, 'read_tool_output']
            self.schemas.append(TOOL_SCHEMAS['read_tool_output'])
        self.turn_id = uuid.uuid4().hex
        self.child_results = ChildResults(self.state if self.resuming else None,
            dependency_artifacts=(self.run_context or {}).get('dependency_artifacts'))
        if 'write_file' in self.allowed:
            self.extra_tools['copy_child_artifact'] = {'schema': COPY_CHILD_ARTIFACT_SCHEMA, 'call': self.copy_child_artifact}
        if 'read_tool_output' in self.allowed:
            self.extra_tools['read_child_artifact'] = {'schema': READ_CHILD_ARTIFACT_SCHEMA, 'call': self.read_child_artifact}
        available_children = (self.run_context or {}).get('available_child_sessions')
        if available_children is not None:
            available_children = set(available_children)
            for child in self.child_results.failed.values():
                if (child.get('resumable') and not child.get('pending') and child.get('session_id')
                        and child['session_id'] not in available_children):
                    child.update(resumable=False, continuation_unavailable=True)
            workspace_header = 'AX child sandboxes unavailable for continuation:'
            self.messages = [item for item in self.messages if item.get('role') != 'system'
                        or not item.get('content', '').startswith(workspace_header)]
            lost_children = [{'role': child['role'], 'replaces_session_id': child['session_id']}
                             for child in self.child_results.failed.values() if child.get('continuation_unavailable')]
            if lost_children:
                self.messages.append({'role': 'system', 'content': workspace_header + '\n' +
                    json.dumps(lost_children) + '\n' + render_prompt('delegation/reconcile')})
        self.child_recoveries = dict(self.state.get('child_recoveries', {})) if self.resuming else {}
        self.handoff_recoveries = set(self.state.get('handoff_recoveries', [])) if self.resuming else set()
        self.tool_evidence = list(self.state.get('tool_evidence', [])) if self.resuming else []
        self.published_pr = self.state.get('published_pr') if self.resuming else None
        self.pr_observations = set(self.state.get('pr_observations', [])) if self.resuming else set()
        self.sonar_report = dict(self.state.get('sonar_report', {})) if self.resuming else {}
        saved_evals = self.state if self.resuming and self.role_config.get('_ax_role') == 'project_operator' else {}
        self.eval_summary = saved_evals.get('eval_summary', [])
        self.operator_progress = deepcopy(saved_evals.get('operator_progress', {}))
        self.saved_artifacts = {a['name']: a for a in self.state.get('outcome', {}).get('artifacts', [])} if self.resuming else {}
        self.schemas.extend(item["schema"] for item in self.extra_tools.values())

    def remaining_seconds(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _TurnDeadlineExceeded("turn deadline exceeded")
        return remaining

    def remaining_or_none(self) -> float | None:
        """Remaining turn budget, or None once the deadline has passed."""
        remaining = self.deadline - time.monotonic()
        return remaining if remaining > 0 else None

    def infer_contract(self):
        context = self.run_context or {}
        if self.assessment_stage:
            return context.get('pr_requirements'), {}
        child = bool(context.get('assignments')) or (
            context.get('root_session_id') and context['root_session_id'] != context.get('session_id'))
        if child:
            texts = context.get('assignments', [])[-1:]
        else:
            texts = [m['content'] for m in self.user_context
                     if m.get('role') == 'user' and isinstance(m.get('content'), str)]
        contract = model_contract(texts, base_url=self.base_url, model=self.model, parameters=self.model_parameters,
                                  headers=self.headers, timeout=self.remaining_or_none(), artifacts_only=bool(child),
                                  answers=context.get('user_answers', []))
        return (context.get('pr_requirements') if child else contract['pr_requirements'],
                contract['artifact_requirements'])

    def read_child_artifact(self, arguments, **_options):  # NOSONAR (S3776)
        arguments = dict(arguments)
        for alias, field in (('artifact_name', 'name'), ('source_session_id', 'session_id')):
            if alias in arguments:
                if field in arguments:
                    raise ToolInputError(f'Use only {field} for this read, without {alias}.')
                arguments[field] = arguments.pop(alias)
        for field in ('offset', 'limit'):
            value = arguments.get(field)
            if isinstance(value, str) and re.fullmatch(r'\d{1,12}', value):
                arguments[field] = int(value)
        offset, limit = arguments.get('offset', 0), arguments.get('limit', RUNTIME['limits']['tool_output_chars'])
        if (set(arguments) - {'name', 'offset', 'limit', 'session_id'}
                or not isinstance(arguments.get('name'), str)
                or type(offset) is not int or offset < 0
                or type(limit) is not int or not 1 <= limit <= RUNTIME['limits']['tool_output_chars']):
            raise ToolInputError('read_child_artifact requires an exported name, optional session_id, '
                                 'a non-negative integer offset and a bounded positive integer limit.')
        session_id = arguments.get('session_id')
        try:
            source, artifact = self.child_results.artifact(arguments['name'], session_id=session_id,
                                                           include_dependencies=True)
        except ValueError as exc:
            available = [item for item in self.child_results.artifact_catalog(include_dependencies=True)
                         if session_id is None or item['session_id'] == session_id]
            return json.dumps({'isError': True, 'error': str(exc), 'available_artifacts': available,
                'next_step': ('Use the exact name and session_id from available_artifacts, or use the child report.'
                              if available else 'No text artifacts were exported by the selected children. '
                                               'Use the retained child report and continue independent work.')})
        content = artifact['content']
        return json.dumps({'sourceSessionId': source, 'name': artifact['name'], 'sha256': artifact['sha256'],
            **({'encoding': artifact['encoding']} if 'encoding' in artifact else {}),
            'offset': offset, 'total_chars': len(content),
            'next_offset': offset + limit if offset + limit < len(content) else None,
            'content': content[offset:offset + limit]}, ensure_ascii=False)

    def copy_child_artifact(self, arguments, *, timeout_seconds, **_options):
        if 'name' not in arguments or set(arguments) - {'name', 'session_id'}:
            raise ToolInputError('Use an exported artifact name and optional source session_id.')
        try:
            source, artifact = self.child_results.artifact(arguments['name'], session_id=arguments.get('session_id'))
        except ValueError as exc:
            raise ToolInputError(str(exc)) from None
        name = artifact['name']
        tools.execute_tool('write_file', {'path': f'artifacts/{name}', 'content': artifact['content']},
                     self.allowed, timeout_seconds=timeout_seconds)
        receipt = {'sha256': artifact['sha256'], 'session_id': source}
        self.child_results.copied_artifacts[name] = receipt
        return json.dumps({'name': name, 'sourceSessionId': source, 'sha256': artifact['sha256'],
                           'utf8_bytes': len(artifact['content'].encode('utf-8')),
                           'ends_with_lf': artifact['content'].endswith('\n')})

    def work_seconds(self):
        budget = self.remaining_seconds() - self.final_reserve
        if budget <= 0:
            raise _FinalAnswerRequired()
        return budget

    def tool_seconds(self) -> float:
        """Bound a tool call to the budget left after the final-answer reserve."""
        remaining = self.remaining_or_none()
        return 0.0 if remaining is None else max(0.0, remaining - self.final_reserve)

    def read_local(self, arguments):
        seconds = self.tool_seconds()
        if seconds <= 0:
            raise ToolInputError('Tool not executed: time reserved for the final answer.')
        return tools.execute_tool('read_file', arguments, self.allowed, timeout_seconds=seconds)

    def guidance_seconds(self):
        """Time auxiliary guidance may spend without touching the model-call reserve."""
        reserved = (self.final_reserve + RUNTIME['timeouts']['min_turn_seconds']
                    + _GUIDANCE_HANDSHAKE_SECONDS)
        return max(0.0, min(self.deadline - time.monotonic() - reserved,
                            RUNTIME['timeouts']['file_action_seconds']))

    def scoped_assessment(self, receipts, target):
        if not self.requirements:
            return None
        scope = self.requirements['coverage_scope']
        coverage = (scope, self.requirements['minimum_coverage']) if scope != 'none' else None
        return readiness_observation(receipts, self.requirements, target, coverage, issues=self.requirements['issues'])

    def pull_request(self):
        return requested_pull_request(self.user_context, selected=self.requirements) or self.published_pr

    def current_revision(self):
        return acceptance_revision(list(self.child_results.completed.values()),
            [*self.tool_evidence, *self.child_results.observations()], self.pull_request())

    def child_checks(self):
        return [r for r in self.child_results.observations() if r.get('kind') == 'checks']

    def release_ci(self, output=None):
        watch = self.ci_watch
        self.ci_watch = None
        watch.close()
        ended = json.dumps({'pending': False, 'watch_call_id': watch.call_id,
                            'next_step': 'Use the finished assessment if available or recheck the current PR head.'})
        for message in self.messages:
            if message.get('role') == 'tool' and message.get('content') == watch.pending:
                message['content'] = output if output and message.get('tool_call_id') == watch.call_id else ended
                self.ci_updated = True
        progress.trace_event('ci_watch_finished', call_id=watch.call_id)

    def collect_ci(self, *, wait=False):
        watch = self.ci_watch
        if not watch or (not wait and watch.process.poll() is None):
            return
        try:
            output = watch.collect(self.tool_seconds())
        except tools.ReadinessOffline as exc:
            self.release_ci()
            return exc.args[0]
        except ToolExecutionError as exc:
            output = json.dumps({'isError': True, 'error': str(exc)})
        else:
            receipt = observe_tool_result('pr_readiness', watch.arguments, output, watch.call_id)
            if receipt:
                self.record_receipt(receipt)
        self.release_ci(output)

    def record_receipt(self, receipt):
        if receipt['kind'] == 'publication' and self.ci_watch:
            self.release_ci()
        if (self.needs_readback and isinstance(self.recovery_target, dict)
                and receipt.get('revisionSource') == 'pr_head' and receipt.get('status') == 'observed'
                and receipt.get('revision') and receipt.get('repository', '').lower() == self.recovery_target['repository']
                and receipt.get('pullRequest') == self.recovery_target['pullRequest']):
            self.needs_readback = False
        if self.run_id:
            receipt['runId'] = self.run_id
        if receipt.pop('updatedRemoteRef', False):
            self.record_receipt({**receipt, 'kind': 'publication', 'status': 'observed',
                            'callId': receipt['callId'][:120] + '/push',
                            'summary': 'Git push returned a remote-ref update; verify the remote head and CI.'})
        if receipt['kind'] == 'publication' and receipt.get('tool') == 'mcp__github__create_pull_request':
            self.published_pr = {key: receipt[key] for key in ('repository', 'pullRequest')}
        elif receipt['kind'] == 'publication':
            scope = self.pull_request()
            if isinstance(scope, dict):
                receipt.update(scope)
        if self.requirements and self.requirements.get('repair'):
            self.pr_observations.update(pr_progress_keys([receipt]))
        self.tool_evidence[:] = retain_evidence(self.tool_evidence, receipt)
        progress.trace_event('work_evidence', receipt={k:v for k,v in receipt.items() if k != 'command'})

    def publication_state(self, target):
        publication = published_pr_state([*self.tool_evidence, *self.child_results.observations()], target)
        if publication:
            # A read-back may evict the push. Keep its scope, never a cached verdict.
            self.published_pr = target
        return publication

    def refresh_publication(self):  # NOSONAR (S3776)
        self.publication_guidance = None
        target = self.pull_request()
        publication = self.publication_state(target)
        reconcile = self.needs_readback and isinstance(self.recovery_target, dict)
        if not publication and not reconcile:
            return
        push, head, checks = publication or ({}, None, None)
        key = (target['repository'], target['pullRequest'], push.get('observedAt'), push.get('callId'))
        name = 'mcp__github__pull_request_read'
        owner, repo = target['repository'].split('/')
        args = {'owner': owner, 'repo': repo, 'pullNumber': target['pullRequest']}

        def read(method):
            budget = self.tool_seconds()
            if budget <= 0:
                return None
            arguments = {**args, 'method': method}
            if method == 'get_check_runs':
                arguments['perPage'] = 100
            selected = self.mcp_tools[name]
            output = mcp_client.call_tool(self.mcp_servers[selected['server']], selected['native_name'], arguments,
                                          timeout_seconds=budget)
            receipt = observe_tool_result(name, arguments, output, uuid.uuid4().hex)
            if receipt:
                self.record_receipt(receipt)
            return receipt

        if key not in self.refresh_attempted and name in self.mcp_tools and (reconcile or not checks):
            self.refresh_attempted.add(key)
            try:
                head = read('get')
                if publication and head and head.get('revisionSource') == 'pr_head' and head['status'] == 'observed':
                    receipt = read('get_check_runs')
                    if receipt and receipt.get('revisionSource') == 'pr_checks' and receipt.get('revision') != head['revision']:
                        read('get')
            except RuntimeError as exc:
                if isinstance(exc, mcp_client.MCPToolError) and (self.run_context or {}).get('network_recovery'):
                    if offline := mcp_client.offline_service('github', self.mcp_servers, exc):
                        return offline
                progress.trace_event('pr_readback_failed', error=redact_text(str(exc))[:320])
        if not publication:
            if head and not self.needs_readback:
                upsert_context(self.messages, {'role': 'system', 'content': 'Recovery PR head observation: ' +
                    json.dumps({**target, 'head': head['revision']})})
            return
        publication = self.publication_state(target)
        if not publication:
            # Recording the read-back can evict an earlier run's push from the bounded evidence.
            return
        _, head, checks = publication
        self.publication_guidance = render_prompt('workflow/published_pr',
            observation=json.dumps({**target, 'head': head and head['revision'],
                                    'check_runs': checks and checks.get('ciState', checks['status'])}))

    def complete_tool_exchange(self):
        # Complete the assistant/tool exchange for providers that reject a
        # checkpoint with missing tool results. Existing results stay intact.
        completed_calls = set()
        for item in reversed(self.messages):
            if item.get('role') == 'tool':
                completed_calls.add(item.get('tool_call_id'))
                continue
            for call in item.get('tool_calls') or []:
                call_id = call.get('id') if isinstance(call, dict) else None
                if isinstance(call_id, str) and call_id not in completed_calls:
                    self.messages.append({'role': 'tool', 'tool_call_id': call_id, 'content': json.dumps({
                        'isError': True, 'executed': False, 'error': 'Pi stopped before dispatching this tool.'})})
            break

    def interrupted_pi(self, detail):
        progress.trace_event('turn_partial', reason='pi_interrupted', error=detail)
        self.complete_tool_exchange()
        report = {'evidence': turn_result.report_receipts(self) if self.state is not None else [], 'errors': [detail],
                  'remaining_work': ['Resume from the saved evidence and reconcile prior effects before repeating writes.']}
        if any(value.get('pending') for value in self.child_results.failed.values()):
            return turn_result.wait_for_children(self, report=report)
        return turn_result.save_result(self, detail, 'partial', 'pi_interrupted', report)

    def _switch_memory_scope(self, message):
        if self.memory.enabled and project_dataset([message], default=self.memory.dataset) != self.memory.dataset:
            self.memory.enabled = False
            self.memory.scope_changed = True
            self.recall_context = ''

    def _checkout_matches_requirements(self):
        return (not self.checkout or (self.requirements and self.requirements.get('repair')
                and self.requirements['repository'] == self.checkout['repository']
                and self.requirements['pullRequest'] == self.checkout['pull_request']))

    def include_interventions(self):
        for item in _pending_interventions():
            if item['id'] not in self.included_intervention_ids:
                message = {'role': 'user', 'content': item['message']}
                self.user_context.append(message)
                try:
                    self.requirements, self.artifact_requirements = self.infer_contract()
                except ContractError:
                    # An undelivered intervention stays queued for the next turn.
                    self.user_context.pop()
                    raise
                self._switch_memory_scope(message)
                self.messages.append(message)
                self.user_updates[item['id']] = item['message']
                if not self._checkout_matches_requirements():
                    self.checkout = None
                self.included_intervention_ids.add(item['id'])
                progress.trace_event('intervention_included', intervention_id=item['id'])

    @property
    def can_assess_pr(self):
        return (self.requirements or {}).get('coverage_scope') in {'none', 'patch', 'project'}

    def readiness_only(self):
        context = self.run_context or {}
        return (self.role_config.get('_ax_role') == 'planner' and self.run_id and self.state is not None
                and context.get('root_session_id')
                and context.get('root_session_id') == context.get('session_id')
                and (self.requirements or {}).get('readiness_only') is True
                and self.can_assess_pr
                and not (self.artifact_requirements or self.user_updates or self.published_pr
                         or self.network_pause or self.repairing_checkpoint or self.needs_readback
                         or context.get('approved_publications') or context.get('assignments')))

    def _start_assessment(self):
        if (self.resuming or self.role_config.get('_disable_delegation') or not self.readiness_only()
                or not self.run_context.get('can_delegate') or not self.run_context.get('delegations_remaining', 1)
                or 'await_tasks' not in self.extra_tools or 'delegate_task' not in self.extra_tools):
            return None
        role = self.requirements.get('assessment_role')
        if role not in available_roles(self.extra_tools) or not verification_allows_role(role, self.owns_verification):
            return None
        self.include_interventions()
        if self.user_updates:
            return None
        args = {'role': role, 'stage': 'pr_readiness', 'task': 'Assess current pull request readiness.'}
        call = {'id': self.turn_id, 'type': 'function',
                'function': {'name': 'delegate_task', 'arguments': json.dumps(args)}}
        progress.trace_event('pr_assessment_started', role=role, call_id=self.turn_id)
        self.messages.append({'role': 'assistant', 'tool_calls': [call]})
        batch = tool_calls.ToolBatch(self, 1, None, None, {})
        batch.invoke(call, rejected=False)
        if any(child.get('pending') for child in self.child_results.failed.values()):
            return turn_result.wait_for_children(self)
        return batch.finish([call])

    def _diagnose_checkout(self, detail):
        """Allow existing read capabilities only until a subsequent turn verifies the checkout."""
        self.checkout = None
        self.checkout_error = detail
        self.allowed = [t for t in self.allowed if t in {'read_file', 'pr_readiness', 'read_tool_output', 'calculate', 'utc_time'}]
        self.mcp_tools = {name: tool for name, tool in self.mcp_tools.items() if mcp_client.resumable_read(tool)}
        self.extra_tools = {name: tool for name, tool in self.extra_tools.items()
                            if name in {'read_child_artifact', 'ask_user', 'await_tasks'}}
        permitted = set(self.allowed) | self.extra_tools.keys() | self.mcp_tools.keys()
        self.schemas = [schema for schema in self.schemas if schema['function']['name'] in permitted]
        return bool(permitted & {'read_file', 'pr_readiness'} or self.mcp_tools)

    def run(self):  # NOSONAR (S3776)
        if self.network_pause and self.network_pause.get('directory'):
            directory = self.network_pause['directory']
            digest = tools.pr_tree_digest(directory, self.remaining_or_none())
            if not digest or digest != self.state.get('pr_tree'):
                detail = 'Verify the saved checkout and prior effects before continuing.'
                return turn_result.save_result(self, detail, 'blocked', 'workspace_changed_during_network_wait',
                                               {'errors': [detail], 'remaining_work': [detail], 'evidence': []})
            progress.trace_event('network_workspace_verified', directory=directory)
        if self.network_pause and self.network_pause.get('retry_read'):
            if waiting := tool_calls.resume_read(self, self.network_pause):
                return waiting
        if self.assessment_stage:
            self.include_interventions()
            self.delivered_intervention_ids.update(self.included_intervention_ids)
            status = 'blocked'
            if not self.requirements:
                detail = 'Missing PR authority for this assignment. Reconcile the current request before reassignment.'
            elif not self.can_assess_pr:
                detail = 'Missing coverage scope. Resolve it before assigning another assessment.'
            elif 'pr_readiness' not in self.allowed:
                detail = 'This role lacks the pr_readiness tool. Assign an authorized role.'
            else:
                status = 'partial'
                args = {'repository': self.requirements['repository'], 'number': self.requirements['pullRequest'],
                        'wait_for_ci': self.requirements.get('repair', False),
                        'coverage_scope': self.requirements['coverage_scope'], 'minimum_coverage': self.requirements['minimum_coverage'],
                        'sonar_project': '', 'discover_sonar_project': self.requirements['issues']}
                if self.requirements.get('require_gitguardian'):
                    args['require_gitguardian'] = True
                try:
                    output = tools.execute_tool('pr_readiness', args, self.allowed,
                                                network_recovery=bool(self.run_context.get('network_recovery')),
                                                timeout_seconds=max(0, self.deadline - time.monotonic()))
                    receipt = observe_tool_result('pr_readiness', args, output, self.turn_id)
                    if receipt:
                        self.record_receipt(receipt)
                        evidence = self.scoped_assessment([receipt], self.run_context.get('target_revision'))
                        if evidence and evidence.get('revisionSource') == 'pr_assessment':
                            summary = evidence['revision'] + ' ' + evidence['status'] + ': ' + evidence['summary']
                            return turn_result.save_result(self, summary, 'completed', 'pr_assessed', {
                                'evidence': [summary], 'revision': evidence['revision'], 'errors': [], 'remaining_work': [],
                                'verification_status': evidence['status']})
                    detail = 'PR assessment did not verify the assigned revision. Read the current head and reassess it.'
                except tools.ReadinessOffline as exc:
                    return turn_result.wait_for_network(self, 1, exc.args[0])
                except (ToolInputError, ToolExecutionError) as exc:
                    detail = redact_text(str(exc))
            return turn_result.save_result(self, detail, status, 'pr_assessment_unavailable', {
                'evidence': [], 'errors': [detail], 'remaining_work': [detail]})

        if answer := self._start_assessment():
            return answer
        permissions = self.role_config.get('permissions', {})
        can_prepare_checkout = (self.repository_handoff and (not self.resuming or self.auto_checkout) and 'git_clone' in self.allowed
                                and permissions.get('internet') is True and permissions.get('workspace') == 'persistent'
                                and not self.repairing_checkpoint)
        if can_prepare_checkout:
            self.include_interventions()
        if can_prepare_checkout and self.requirements and self.requirements.get('repair'):
            self.auto_checkout = True
            try:
                self.checkout = prepare_pr_checkout(self.requirements['repository'], self.requirements['pullRequest'],
                                               (self.run_context or {}).get('target_revision'), self.tool_seconds())
                self.checkout.update(self.git_checks.inspect_checkout(self, self.checkout['directory']))
                progress.trace_event('pr_checkout_ready', **self.checkout)
                self.record_receipt(observe_tool_result('prepare_pr_checkout', {}, json.dumps(self.checkout), self.turn_id))
            except (ToolInputError, ToolExecutionError, OSError) as exc:
                detail = redact_text(str(exc))
                progress.trace_event('pr_checkout_unavailable', error=detail)
                if not self._diagnose_checkout(detail):
                    return turn_result.save_result(self, detail, 'blocked', 'pr_checkout_unavailable', {
                        'evidence': [], 'errors': [detail], 'remaining_work': [detail]})
        if self.remaining_or_none() is None:
            progress.trace_event('turn_partial', reason='turn_deadline_exhausted', round=1)
            return turn_result.partial_answer(self)
        return run_pi(self.turn, self.deadline, self.interrupted_pi)

    def turn(self, round_number):  # NOSONAR (S3776)
        """Apply AX policy to one turn requested by Pi, including any tool callbacks."""
        if self.network_pause:
            round_number += self.network_pause['round'] - 1
        self.current_round = round_number
        if round_number > self.max_tool_rounds + 2:
            return turn_result.partial_answer(self)
        if offline := self.collect_ci() or self.refresh_publication():
            return turn_result.wait_for_network(self, round_number, offline)
        self.include_interventions()
        if stopped := turn_result.closed_pr_repair(self):
            return stopped
        if self.readiness_only() and (answer := turn_result.verified_readiness(self)):
            return answer
        if self.recall_context is None:
            self.recall_context = turn_request.recall(self)
        # Leave a useful model-call window, including on short resumed turns.
        remaining = self.remaining_or_none()
        if remaining is None:
            progress.trace_event('turn_partial', reason='turn_deadline_exhausted', round=round_number)
            return turn_result.partial_answer(self)
        budget_final = bool(self.final_reserve and remaining <= tool_round_threshold(self.turn_timeout, self.final_reserve))
        if (budget_final and round_number == 1 and self.repository_handoff and not self.repairing_checkpoint
                and self.run_context and self.run_context.get('root_session_id') != self.run_context.get('session_id')):
            if any(value.get('pending') for value in self.child_results.failed.values()):
                return turn_result.wait_for_children(self)
            detail = 'Worker setup left no time for an implementation tool round.'
            progress.trace_event('turn_partial', reason='turn_work_budget_exhausted', remaining_seconds=round(remaining, 3),
                   tool_round_threshold_seconds=round(tool_round_threshold(self.turn_timeout, self.final_reserve), 3))
            return turn_result.save_result(self, detail, 'blocked', 'turn_work_budget_exhausted',
                               {'evidence': turn_result.report_receipts(self), 'errors': [detail],
                                'remaining_work': [('Resume corrective work from the saved checkout and evidence '
                                                   'with enough time to run tools.')]})
        self.forced_final = bool((self.network_pause or {}).get('forced_final')
                                 or self.invalid_results or self.repairing_checkpoint
                            or self.output_read_loop
                            or round_number > self.max_tool_rounds or budget_final)
        plan_roles = []
        plan_limit = 0
        if (self.role_config.get('_ax_role') == 'planner' and (self.run_context or {}).get('run_id')
                and 'await_tasks' in self.extra_tools and not self.role_config.get('_disable_delegation')
                and (self.run_context or {}).get('can_delegate') is not False):
            plan_roles = [role for role in available_roles(self.extra_tools)
                          if verification_allows_role(role, self.owns_verification)]
            wait_schema = self.extra_tools['await_tasks']['schema']['function']['parameters']
            limit = wait_schema['properties']['session_ids']['maxItems']
            plan_limit = min(limit, self.run_context.get('delegations_remaining', limit))
            if plan_limit < 2:
                plan_roles = []
        try:
            try:
                result = yield from turn_request.completion(self, round_number, self.forced_final, plan_roles, plan_limit)
            except (_FinalAnswerRequired, _ModelRequestError) as exc:
                if isinstance(exc, (_NetworkOffline, _ProviderDnsBlocked)):
                    raise
                if isinstance(exc, _ModelRequestError):
                    self.model_http_status = exc.http_status
                    rate_limited = exc.http_status == 429
                    if rate_limited or exc.retry_after or self.remaining_or_none() is None:
                        self.model_failure = str(exc)
                        progress.trace_event('turn_partial', round=round_number, error=self.model_failure,
                               reason='model_rate_limited' if rate_limited else 'model_http_error')
                        return turn_result.partial_answer(self)
                    if self.forced_final or not self.schemas or not exc.retryable:
                        raise
                    self.model_failure = str(exc)
                    progress.trace_event('model_final_fallback', round=round_number, reason=self.model_failure)
                self.forced_final = True
                self.include_interventions()
                result = yield from turn_request.completion(self, round_number, True, plan_roles, plan_limit)
        except _NetworkOffline:
            return turn_result.wait_for_network(self, round_number)
        except _ProviderDnsBlocked as exc:
            detail = str(exc)
            progress.trace_event('turn_blocked', reason='provider_dns_unavailable')
            return turn_result.save_result(self, detail, 'blocked', 'provider_dns_unavailable', {
                'evidence': turn_result.report_receipts(self) if self.state is not None else [], 'errors': [detail],
                'remaining_work': ['Restore provider DNS and resume from the saved checkpoint.']})
        except RuntimeError as exc:
            deadline_exhausted = 'deadline exceeded' in str(exc)
            retryable_final_failure = self.forced_final and (
                isinstance(exc, _ModelRequestError) and exc.retryable or 'timed out' in str(exc))
            if deadline_exhausted or retryable_final_failure:
                self.model_failure = str(exc)
                self.model_http_status = getattr(exc, 'http_status', None)
                reason = 'turn_deadline_exhausted' if deadline_exhausted else 'final_model_timeout'
                if isinstance(exc, _ModelRequestError) and 'timed out' not in self.model_failure:
                    reason = 'final_model_error'
                progress.trace_event('turn_partial', round=round_number, reason=reason,
                       **({'error': self.model_failure} if isinstance(exc, _ModelRequestError) else {}))
                return turn_result.partial_answer(self)
            raise
        self.memory.record_usage(result)
        if time.monotonic() >= self.deadline:
            progress.trace_event('turn_partial', reason='turn_deadline_exhausted', round=round_number)
            return turn_result.partial_answer(self)
        try:
            message = result["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("model endpoint returned no answer") from exc
        calls = message.get("tool_calls") or []
        reasoning_fields = {name: message[name] for name in
                            ('reasoning', 'reasoning_content', 'reasoning_details') if message.get(name)}
        if reasoning_fields:
            # Trace a redacted copy; preserve provider blocks unchanged in the
            # assistant message sent back after tool execution.
            progress.trace_event('assistant_reasoning', round=round_number, **reasoning_fields)
        if calls and self.forced_final:
            progress.trace_event('turn_partial', reason='final_model_requested_tools', round=round_number)
            return turn_result.partial_answer(self)
        for call in calls:
            if not isinstance(call, dict) or not isinstance(call.get('id'), str) or not call['id']:
                raise RuntimeError("invalid tool call: expected a nonempty call ID")
        plan = plan_error = None
        if (plan_roles and len(calls) == 1 and isinstance(calls[0], dict) and calls[0].get('id')
                and (calls[0].get('function') or {}).get('name') == 'delegate_plan'):
            try:
                plan = DelegationPlan(calls[0], plan_roles, plan_limit, can_assign=self.owns_verification,
                                      can_assess=self.can_assess_pr)
                calls = plan.calls
                message = {**message, 'tool_calls': calls}
                progress.trace_event('delegation_plan', steps=len(calls),
                       dependencies=sum(len(step.get('after', [])) for step in plan.steps.values()))
            except ToolInputError as exc:
                plan_error = exc
        finish = result['choices'][0].get('finish_reason')
        reads = {}
        if (finish != 'length' and 'read_file' in self.allowed and 'read_file' not in self.extra_tools
                and 'read_file' not in self.mcp_tools and not self.questions):
            reads = tool_calls._local_read_batch(calls)
        reply = ModelReply(message, finish, result.get('usage'), bool(reads))
        if calls:
            if self.review_progress:
                self.review_progress.rounds += 1
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                progress.trace_event("assistant_message", round=round_number, content=content)
            self.messages.append({'role': 'assistant', **message})
            self.requested_wait = None
            batch = tool_calls.ToolBatch(self, round_number, plan, plan_error, reads)
            return (yield from batch.execute(reply, calls))
        yield reply
        if self.ci_watch:
            if offline := self.collect_ci(wait=True):
                return turn_result.wait_for_network(self, round_number, offline)
            if self.forced_final:
                return turn_result.partial_answer(self)
            return None
        return turn_result.finish_answer(self, message, result, round_number, remaining)
