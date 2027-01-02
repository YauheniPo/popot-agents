"""AX delegation policy and execution with per-actor authority.

Child sessions use the existing session store and AX runner. No provider keys
or delegation capabilities are persisted in transcripts or role configuration.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from collections import deque
from dataclasses import dataclass, field

from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import RUNTIME
from popot_agents.artifacts import validate_artifacts
from popot_agents.repository_handoff import (
    REVIEW_REPOSITORY_BUNDLE, REVIEW_REPOSITORY_JSON, validate_bundle, bundle_from_artifacts,
)
from popot_agents.child_results import ChildResults
from popot_agents.worker.verification import readiness_observation, recent_assessment
from popot_agents.work_evidence import evidence_event, MAX_RECEIPTS, pr_progress_keys
from ax_local.config import AX_CONFIG
from .agent_graph import AgentGraph
from .publications import reconcile_repair
from . import network_wait
from popot_agents.orchestrator.workflow import WorkflowRun
from popot_agents.orchestrator.workflow_execution import run_child
from popot_agents.workflow_config import (
    INPUT_REASONS,
    final_answer_reserve, repository_handoff_reserve, role_policy, tool_round_threshold, worker_turn_seconds,
)
from popot_agents.orchestrator.main import AgentConfigurationError, AgentRunError, AgentResumeError, WorkerCapacityTimeout
from popot_agents.progress import emit_progress, observe_progress, scoped_progress, forward_progress, ProgressModel

ACTIVE = {"TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"}
TRANSIENT_RESUME_PROBES = {'AX ssh failed', 'AX ssh timed out',
                          'AX ssh connection failed', 'AX ssh OS error'}
SESSION_ID_RE = r'[0-9a-f]{16}'
DELEGATION_CANCELED_ERROR = 'delegation canceled'


COMMIT_SHA = re.compile(r'[a-f0-9]{40}')


def _publication_observation_fields(r, fields):
    push = (r.get('kind') == 'publication' and r.get('tool') == 'bash'
            and r.get('status') == 'observed' and r.get('exitCode') == 0)
    revision = r.get('revision')
    has_sha = isinstance(revision, str) and COMMIT_SHA.fullmatch(revision)
    head = (r.get('kind') == 'revision' and r.get('revisionSource') == 'pr_head'
            and r.get('status') == 'observed' and has_sha)
    checks = (r.get('kind') == 'ci' and r.get('revisionSource') == 'pr_checks'
              and r.get('tool') == 'mcp__github__pull_request_read' and r.get('status') in {'observed', 'passed', 'failed'}
              and ('revision' not in r or has_sha))
    readiness = (r.get('kind') == 'pr_readiness' and r.get('tool') == 'pr_readiness'
                 and r.get('status') in {'passed', 'failed'} and has_sha)
    scoped = (isinstance(r.get('repository'), str)
              and re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', r.get('repository', ''))
              and type(r.get('pullRequest')) is int and r['pullRequest'] > 0)
    if push or scoped and (checks or r.get('kind') == 'publication' and
                           r.get('tool') == 'mcp__github__create_pull_request' and r.get('status') == 'observed'):
        return fields | {'exitCode', 'summary'}
    if scoped and (head or readiness):
        return fields
    return None


def _revision_observations(saved):
    config = saved.get('roleConfig') or {}
    run_id = config.get('_ax_delegation', {}).get('run_id')
    fields = {'kind', 'source', 'status', 'revision', 'baseRevision', 'revisionSource', 'repository',
              'pullRequest', 'observedAt', 'runId', 'callId', 'outputSha256', 'tool', 'coverageScope',
              'minimumCoverage', 'issuesChecked', 'gitGuardianState', 'pullRequestState', 'mergedChecksPassed', 'summary', 'ciState'}
    observations = []
    for r in config.get('_work_evidence', []):
        if not run_id or r.get('runId') != run_id or r.get('source') != 'tool_result' or not isinstance(r.get('observedAt'), str):
            continue
        if (r.get('kind') == 'checks' and r.get('tool') in {'bash', 'run_checks'}
                and isinstance(r.get('revision'), str) and COMMIT_SHA.fullmatch(r['revision'])):
            check_fields = {'kind', 'source', 'status', 'revision', 'runId', 'callId', 'observedAt', 'tool',
                            'command', 'commandSha256', 'commandTruncated', 'outputSha256', 'exitCode', 'summary',
                            'workingTreeClean', 'skipCount', 'skippedTests', 'skipsTruncated',
                            'unknownSkipReasons', 'outcomeUnknown', 'suiteKey', 'checkScope'}
            observations.append({**{key: r[key] for key in check_fields if key in r}, 'sourceSessionId': saved['sessionId']})
            continue
        selected = _publication_observation_fields(r, fields)
        if selected is None:
            continue
        observations.append({**{key: r[key] for key in selected if key in r}, 'sourceSessionId': saved['sessionId']})
    return observations[-MAX_RECEIPTS:]


def _json_bytes(value) -> int:
    # ASCII escaping is a conservative bound for the SDK's UTF-8 JSON, including
    # the second layer of escaping around native events stored as strings.
    return len(json.dumps(value, ensure_ascii=True).encode('ascii'))


def _activity_budget() -> int:
    return min(65536, RUNTIME['limits']['history_bytes'] // 4)


def _bounded_progress(entry: dict, limit: int) -> dict | None:
    original_bytes = _json_bytes(entry)
    if original_bytes <= limit:
        return entry
    message = entry['message']
    native = json.loads(message)
    # Keep native event attribution and a raw preview; never synthesize a summary
    # that could be mistaken for harness output. Truncation is explicit.
    preview = {'event': native['event'][:128], 'truncated': True,
               'model': native['model'][:300] if isinstance(native.get('model'), str) else None,
               'original_bytes': original_bytes, 'preview': ''}
    for key in ('requested_model', 'provider', 'model_id', 'route_state', 'fallback_reason', 'request_id'):
        if isinstance(native.get(key), str):
            preview[key] = native[key][:300]
    if type(native.get('route_index')) is int:
        preview['route_index'] = native['route_index']
    if isinstance(native.get('agent_role'), str):
        preview['agent_role'] = native['agent_role'][:128]
    for key in ('agent_session_id', 'root_session_id', 'parent_session_id'):
        preview[key] = native[key][:128] if isinstance(native.get(key), str) else None

    def truncated(length):
        preview['preview'] = message[:length]
        return {'seq': entry['seq'], 'message': json.dumps(preview, ensure_ascii=False)}

    if _json_bytes(truncated(0)) > limit:
        return None
    low, high = 0, min(len(message), limit)
    while low < high:
        middle = (low + high + 1) // 2
        if _json_bytes(truncated(middle)) <= limit:
            low = middle
        else:
            high = middle - 1
    return truncated(low)


def _bounded_activity(activity, budget: int) -> list[dict]:
    retained, size = [], 2  # JSON list brackets.
    for entry in reversed(list(activity)[-64:]):
        entry = _bounded_progress(entry, min(16384, max(0, budget - 2)))
        if entry is None:
            continue
        entry_size = _json_bytes(entry) + (2 if retained else 0)
        if size + entry_size > budget:
            break
        retained.append(entry)
        size += entry_size
    return list(reversed(retained))


def _worker_failure(exc: Exception, stage: str) -> tuple[str, dict]:
    """Expose known diagnostics without forwarding arbitrary exception text."""
    code, reason = _failure_classification(exc)
    failure = {"stage": stage, "code": code, "error_type": type(exc).__name__}
    diagnostic = getattr(exc, 'diagnostic', None)
    if isinstance(diagnostic, dict):
        failure['diagnostic'] = _failure_diagnostic(diagnostic, failure)
    return reason, failure


_DIAGNOSTIC_FIELDS = ('command', 'exit_code', 'stderr', 'task', 'phase', 'reason', 'probe')


def _failure_diagnostic(diagnostic, failure):
    """Bounded diagnostic fields, promoting a command exit to its own code."""
    bounded = {key: diagnostic[key] for key in _DIAGNOSTIC_FIELDS if key in diagnostic}
    if diagnostic.get('exit_code') and failure['code'] == 'worker_failed':
        failure['code'] = 'ax_command_failed'
    return bounded


def _failure_classification(exc):
    """Publication-safe code and reason for one worker failure."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return "ax_command_timeout", "AX command timed out"
    if isinstance(exc, WorkerCapacityTimeout):
        return 'worker_capacity_unavailable', (
            'AX worker capacity is unavailable; wait for capacity or release a retained session before retrying')
    if isinstance(exc, ConnectionResetError):
        return "worker_transport_interrupted", (
            "AX worker connection reset; reconcile external effects before retrying")
    if isinstance(exc, AgentConfigurationError):
        return "worker_configuration_failed", "AX worker configuration failed"
    if isinstance(exc, AgentRunError):
        known = _run_error_detail(str(exc))
        if known:
            return known
    return "worker_failed", "delegated AX worker failed; inspect local worker logs"


def _run_error_detail(detail):
    """Known AgentRunError texts as publication-safe codes."""
    catalog = re.fullmatch(r'MCP server ([A-Za-z0-9_-]{1,64}) failed during discovery: '
        r'RuntimeError: MCP server \1 does not expose: '
        r'([A-Za-z_][A-Za-z0-9_-]{0,127}(?:, [A-Za-z_][A-Za-z0-9_-]{0,127}){0,63})', detail)
    if catalog:
        return 'mcp_catalog_mismatch', (f'MCP server {catalog[1]} does not expose configured tools: '
            + catalog[2] + '; fix its endpoint or allowlist before retrying')
    model_http = re.fullmatch(r"model endpoint returned HTTP (\d{3})", detail)
    if model_http:
        return "model_http_error", model_http[0]
    if re.fullmatch(r"(?:\[Errno (?:54|104)\] )?Connection reset by peer", detail):
        return "worker_transport_interrupted", (
            "AX worker connection reset; reconcile external effects before retrying")
    mcp = re.match(r"MCP server ([a-zA-Z0-9_-]{1,64}) "
                   r"(failed|timed out) during discovery(?:$|:)", detail)
    if mcp:
        return "mcp_discovery_failed", f"MCP server {mcp[1]} {mcp[2]} during discovery"
    if 'ActorResumeFailed' in detail:
        return 'actor_resume_failed', 'AX actor could not start; inspect physical worker capacity and controller events'
    if detail == 'AX task lookup failed':
        return 'ax_task_lookup_failed', 'AX task lookup failed; inspect AX API and Kubernetes control plane'
    if detail in {"model endpoint is unreachable", "model endpoint returned no answer",
                  "model endpoint returned an empty answer"}:
        return "model_response_failed", detail
    return None


class A2AError(ValueError):
    def __init__(self, message: str, code: int = -32602):
        super().__init__(message)
        self.code = code


class DependencyBlocked(AgentRunError):
    pass


class VerificationBudgetExhausted(AgentRunError):
    pass


@dataclass
class Run:
    deadline: float
    canceled: threading.Event = field(default_factory=threading.Event)
    calls: int = 0
    persistent: bool = False
    call_limit: int = 0
    turn_calls: int = 0
    metadata: dict = field(default_factory=dict, repr=False)
    max_turns: int = 0
    root_id: str = ''
    clarification_context: dict | None = None
    pool: object = field(default=None, repr=False)
    reservation: str | None = None
    reserved_slots: int = 0
    admitted: dict = field(default_factory=dict, repr=False)
    lane_condition: threading.Condition = field(default_factory=threading.Condition, repr=False)
    workflow: WorkflowRun | None = field(default=None, repr=False)
    network_waiters: set = field(default_factory=set)
    network_tick: float = 0
    resuming_network_turn: bool = False
    suites: dict = field(default_factory=dict, repr=False)

    pr_observations: deque = field(default_factory=lambda: deque(maxlen=MAX_RECEIPTS), repr=False)

    def shared_ci(self, job):
        target = self.metadata.get('pr_requirements')
        if not job or not target or 'pr_readiness' not in job.config.get('tools', []):
            return []
        meta = job.config['_ax_delegation']
        head = meta.get('revision')
        if (not head or meta.get('pr_assessment') or not meta.get('run_id')
                or meta['run_id'] != self.metadata.get('run_id')):
            return []
        receipts = [item for parent, item in self.pr_observations if parent == meta.get('parent_session_id')]
        item = readiness_observation(receipts, target, head, None, issues=target.get('issues'))
        if (not recent_assessment(item, meta['run_id'], target) or item['sourceSessionId'] == job.session_id
                or item.get('tool') != 'pr_readiness'):
            return []
        # Context only. Never count another worker's result as a new independent verification.
        return [item]

    def remember_suites(self, job):
        meta = job.config['_ax_delegation']
        outcome = meta.get('outcome', {})
        if not meta.get('parent_session_id') or not meta.get('run_id') or self.metadata.get('run_id') != meta['run_id']:
            return
        saved = {'sessionId': job.session_id, 'roleConfig': job.config}
        for item in _revision_observations(saved):
            if item.get('kind') != 'checks':
                if item.get('kind') == 'pr_readiness' and (outcome.get('status') != 'completed'
                        or outcome.get('revision') != item['revision']):
                    item['status'] = 'failed'
                self.pr_observations.append((meta['parent_session_id'], item))
                continue
            self._remember_check(meta['parent_session_id'], outcome, item)

    def _remember_check(self, parent, outcome, item):
        if not isinstance(item.get('suiteKey'), str) or not item['suiteKey'] or item.get('tool') != 'run_checks':
            return
        key = parent, item['revision'], item['suiteKey']
        if self.suites.get(key, {}).get('observedAt', '') > item['observedAt']:
            return
        self.suites.pop(key, None)
        if (outcome.get('status') == 'completed' and outcome.get('revision') == item['revision']
                and item.get('status') == 'passed' and item.get('workingTreeClean') is True
                and item.get('exitCode') == 0 and item.get('summary')):
            fields = ('revision', 'suiteKey', 'runId', 'observedAt', 'sourceSessionId', 'tool',
                      'kind', 'status', 'source', 'workingTreeClean', 'exitCode')
            self.suites[key] = {k: item[k] for k in fields}
            self.suites[key]['summary'] = 'Full pytest passed on the same clean revision.'
        if len(self.suites) > MAX_RECEIPTS:
            self.suites.pop(next(iter(self.suites)))

    def checks_for(self, job):
        if not job or 'run_checks' not in job.config.get('tools', []):
            return []
        meta = job.config['_ax_delegation']
        matching = [r for (parent, sha, _), r in self.suites.items()
                    if sha == meta.get('revision') and parent == meta.get('parent_session_id')
                    and r['sourceSessionId'] != job.session_id]
        checks = sorted([*matching, *job.dependency_checks], key=lambda r: r['observedAt'])
        return list({r['suiteKey']: r for r in checks}.values())[-4:]


@dataclass
class Grant:
    session_id: str
    role: str
    root_id: str
    lineage: tuple[str, ...]
    token: str = field(repr=False)
    probe_token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    probes: int = 0
    probe_width: int = 1
    config: dict = field(default_factory=dict, repr=False)
    approved_change: str = ''
    run: Run | None = None
    active: bool = False
    deadline: float = 0


@dataclass
class Job:
    session_id: str
    config: dict
    task: str
    run: Run
    deadline: float
    canceled: threading.Event = field(default_factory=threading.Event)
    chat: object = None
    thread: threading.Thread | None = None
    lock: object = field(default_factory=threading.RLock)
    activity: deque = field(default_factory=lambda: deque(maxlen=64))
    activity_seq: int = 0
    messages: list = field(default_factory=list)
    waiting_for: str | None = None
    progress_model: ProgressModel = field(default_factory=ProgressModel)
    workflow: WorkflowRun | None = field(default=None, repr=False)
    dependency_artifacts: dict = field(default_factory=dict, repr=False)
    dependency_checks: list = field(default_factory=list, repr=False)


class DelegationService:
    def wait_for_network(self, session_id, worker, dependency=True):
        return network_wait.wait_for_network(self, session_id, worker, dependency)

    @staticmethod
    def _catalog_key(role, config):
        policy = {key:config.get(key) for key in ('mcpServers', 'env_names')}
        return hashlib.sha256((role + json.dumps(policy,sort_keys=True)).encode()).hexdigest()

    def __init__(self, roles: dict, policy: dict, runners: dict, store, base_url: str):
        self.roles, self.policy = roles, policy
        self.runners, self.store = runners, store
        self.base_url = base_url.rstrip("/")
        self.lock = threading.RLock()
        self.closed = False
        self.graph = AgentGraph()
        self.discovery_samples = {}
        self.test_indexes: dict[str, bytes] = {}
        self._reset_state_maps()

    def _reset_state_maps(self):
        self.grants: dict[str, Grant] = {}
        self.tokens: dict[str, Grant] = {}
        self.jobs: dict[str, Job] = {}
        self.retained: dict[str, tuple[object, float]] = {}

    def _interactive(self, grant):
        return not self.grants[grant.root_id].config.get('_ax_cron') and not grant.config.get('_ax_harness2_probe')

    @contextmanager
    def workflow(self, session_id, deadline, *, max_turns, metadata=None):
        with self.lock:
            grant = self.grants.get(session_id)
            if grant is None:
                yield_run = None
            else:
                if grant.run is not None:
                    raise RuntimeError('workflow is already active')
                metadata = metadata if metadata is not None else {}
                metadata.setdefault('publication_owner',session_id if grant.role in {'backend_engineer','frontend_engineer'} else None)
                metadata.setdefault('verification_owner', session_id)
                yield_run = Run(deadline, persistent=True, calls=metadata.get('delegationCalls', 0),
                                metadata=metadata, max_turns=max_turns, root_id=session_id,
                                call_limit=self.policy['max_calls_per_turn'] * max_turns)
                if self._interactive(grant) and not metadata.get('github'):
                    yield_run.clarification_context = {'session_id': session_id, 'role': grant.role}
                if metadata.get('turns') and metadata.get('run_id') and not metadata.get('discoveryBlock'):
                    self._restore_discovery_streaks(yield_run)
                pool = getattr(self.runners[grant.config['agent']], 'worker_queue', None)
                if pool is not None:
                    yield_run.pool = pool
                    yield_run.reservation = metadata.get('run_id') or secrets.token_hex(16)
                grant.run = yield_run
                self.graph.start(yield_run, session_id, grant.role)
        try:
            if yield_run and yield_run.pool is not None and not grant.config.get('_disable_delegation'):
                yield_run.reserved_slots = yield_run.pool.reserve_full(
                    yield_run.reservation, self.policy['max_depth'], deadline=deadline)
            yield yield_run
        finally:
            if yield_run:
                self._cancel_run(yield_run)
                self.graph.finish(yield_run)
                if yield_run.pool is not None:
                    yield_run.pool.release_reservation(yield_run.reservation)
                with self.lock:
                    if grant.run is yield_run:
                        grant.run = None

    def retained_children(self, parent_id):
        """Check ownership and expiry without starting or waking any worker."""
        with self.lock:
            now = time.monotonic()
            return {sid for sid, (chat, touched) in self.retained.items()
                    if not chat.closed and sid in self.grants
                    and self.grants[sid].config.get('_ax_delegation', {}).get('parent_session_id') == parent_id
                    and now - touched < getattr(chat, 'idle_timeout_seconds', RUNTIME['sessions']['default_idle_seconds'])}

    @staticmethod
    def _assessment_authority(metadata):
        authority = [metadata.get('authorization', [metadata.get('original_task', '')]),
                     metadata.get('user_answers', [])]
        return hashlib.sha256(json.dumps(authority, sort_keys=True).encode()).hexdigest()

    def _pr_context(self, metadata, child):
        assigned = child.get('pr_assessment')
        if not assigned:
            return {'pr_requirements': metadata['pr_requirements']} if 'pr_requirements' in metadata else {}
        requirements = {key: value for key, value in assigned.items() if key != 'revision'}
        # A saved assessment is read-only and bound to this assignment, even during recovery.
        if (not child.get('run_id') or child['run_id'] != metadata.get('run_id')
                or assigned.get('revision') != child.get('revision')
                or metadata.get('pr_requirements', requirements) != requirements
                or ('pr_requirements' not in metadata
                    and child.get('assessment_authority') != self._assessment_authority(metadata))):
            return {'pr_requirements': None}
        return {'pr_requirements': requirements}

    def turn_context(self, session_id):  # NOSONAR (S3776)
        with self.lock:
            grant = self.grants.get(session_id)
            if not grant or not grant.run or not grant.run.persistent:
                return None
            run = grant.run
            job = self.jobs.get(session_id)
            meta = job.config['_ax_delegation'] if job else {}
            owner_id = run.metadata.get('publication_owner')
            owner = self.jobs.get(owner_id) or self.grants.get(owner_id)
            owner_deadline = owner.config.get('_ax_delegation', {}).get('deadlineAt') if owner else None
            turns = meta.get('workflow', {}).get('turns', 0) if job else run.metadata.get('turns', 0)
            limit = role_policy(job.config)['max_turns'] if job else run.max_turns
            verification_started = self.verification_completed(run)
            cutoff = meta.get('implementationDeadlineAt')
            if (not job and not verification_started and not grant.config.get('_disable_delegation')
                    and (grant.role in {'backend_engineer', 'frontend_engineer'}
                         or set(grant.config.get('allowed_roles', [])) & {'backend_engineer', 'frontend_engineer'})):
                # The coordinator can keep working, but its implementation
                # delegations still inherit this cutoff in _submit.
                cutoff = run.metadata.get('implementationDeadlineAt')
            child_sessions = {sid for sid, child in self.jobs.items()
                              if child.config['_ax_delegation']['parent_session_id'] == session_id}
            child_sessions.update(self.retained_children(session_id))
            approvals = []
            last_push = None
            scope = run.metadata.get('publication_scope')
            if scope and session_id in {run.root_id, owner_id}:
                ledger = self.store.run_details(run.root_id, scope)
                for item in ledger.get('publications', {}).values():
                    if item['state'] == 'approved':
                        approvals.append({k: item[k] for k in ('action', 'repo', 'target', 'sha', 'digest', 'requester')
                                          if k in item})
                    elif (item['state'] == 'confirmed' and item['action'] == 'push'
                          and (last_push is None or item['updated'] > last_push['updated'])):
                        last_push = item
            return {'run_id':run.metadata.get('run_id'), 'root_session_id':run.root_id,
                'network_recovery': (job or run).workflow is not None,
                'session_id':session_id,'role':grant.role,
                'delegations_remaining': max(0, min(self.policy['max_calls_per_turn'] - run.turn_calls,
                                                    run.call_limit - run.calls)),
                'interactive': self._interactive(grant),
                'input_resumed_from': run.metadata.get('input_resumed_from'),
                'user_answers': [item for item in run.metadata.get('user_answers', [])
                                 if session_id in (run.root_id, item['requester'])],
                'available_child_sessions':sorted(child_sessions), 'publication_journal': True,
                **({'resumed_from': run.metadata['resumed_from']} if run.metadata.get('resumed_from') else {}),
                **({'approved_publications': approvals} if approvals else {}),
                **({'last_confirmed_push': {k: last_push[k] for k in ('repo', 'target', 'sha')}} if last_push else {}),
                'publication_owner':owner_id,
                'verification_owner':run.metadata.get('verification_owner'),
                'authorization':run.metadata.get('authorization', [run.metadata.get('original_task','')]),
                **self._pr_context(run.metadata, meta),
                **({'artifact_requirements': run.metadata.get('artifact_requirements', {})}
                   if session_id == run.root_id else {}),
                **({'stage': 'pr_readiness'} if meta.get('pr_assessment') else {}),
                **({'stage': 'consultation'} if meta.get('consultation') else {}),
                'assignments':meta.get('scope_assignments', []),
                'target_revision':meta.get('revision'),
                'can_delegate':not grant.config.get('_disable_delegation') and turns <= limit,
                'budget':{'workflow_seconds_remaining':max(0, run.deadline-time.monotonic()),
                    'publication_owner_seconds_remaining':(
                        max(0, owner_deadline - time.time()) if owner_deadline is not None else None),
                    'implementation_seconds_remaining':self._implementation_seconds(run, cutoff),
                    'verification_reserve_seconds':run.metadata.get('verificationReserveSeconds', 0),
                    'implementation_limited':cutoff is not None,
                    'verification_started':verification_started},
                **({'dependency_artifacts': job.dependency_artifacts} if job and job.dependency_artifacts else {}),
                **({'dependency_checks': shared} if (shared := run.checks_for(job)) else {}),
                'dependency_results': [*meta.get('dependency_results', []), *run.shared_ci(job)]}

    def verification_completed(self, run):
        run_id = run.metadata.get('run_id')
        owner = run.metadata.get('verification_owner') or run.root_id
        if not run_id or not owner:
            return False
        for saved in self.store.list_chats():
            meta = (saved.get('roleConfig') or {}).get('_ax_delegation', {})
            outcome = meta.get('outcome', {})
            if (saved.get('role') in {'code_reviewer', 'qa_engineer'}
                    and not meta.get('pr_assessment') and meta.get('run_id') == run_id and meta.get('parent_session_id') == owner
                    and meta.get('state') == 'TASK_STATE_COMPLETED' and outcome.get('status') == 'completed'
                    and any(isinstance(item, str) and item.strip() for item in outcome.get('evidence', []))):
                return True
        return False

    @staticmethod
    def _implementation_seconds(run, cutoff):
        if cutoff is None:
            return None
        root_deadline = run.metadata.get('deadlineAt')
        remaining = (run.deadline-(root_deadline-cutoff)-time.monotonic()
                     if root_deadline is not None else cutoff-time.time())
        return max(0, remaining)

    def implementation_remaining(self, session_id):
        with self.lock:
            grant = self.grants.get(session_id)
            if not grant or not grant.run or not grant.run.persistent:
                return None
            job = self.jobs.get(session_id)
            if job:
                cutoff = job.config['_ax_delegation'].get('implementationDeadlineAt')
            elif (grant.role in {'backend_engineer', 'frontend_engineer'}
                    and not grant.config.get('_disable_delegation') and not self.verification_completed(grant.run)):
                cutoff = grant.run.metadata.get('implementationDeadlineAt')
            else:
                cutoff = None
            return self._implementation_seconds(grant.run, cutoff)

    def wait_state(self, session_id):
        with self.lock:
            job = self.jobs.get(session_id)
            return job.waiting_for if job else None

    def setup_estimate(self, config, *, measured_only=False):
        role = config.get('_ax_role')
        total = 0
        with self.lock:
            for alias, server in config.get('mcpServers', {}).items():
                if alias == 'cognee' or server.get('optional', False):
                    continue
                samples = self.discovery_samples.get((role, alias))
                if samples:
                    total += max(samples) * 1.5 + 1
                elif not measured_only:
                    total += RUNTIME['timeouts']['mcp_discovery_seconds'] * 1.5 + 1
        return total

    @staticmethod
    def _is_transient_resume_probe(attempt, diagnostic):
        """Only a failed readiness probe may be retried; never a real send."""
        return (not attempt
                and diagnostic.get('operation') == 'wait_for_chat'
                and diagnostic.get('phase') == 'Running'
                and diagnostic.get('probe') in TRANSIENT_RESUME_PROBES)

    def resume_parent(self, parent_id, worker, deadline):
        self._resume_parent_attempt(parent_id, worker, deadline, attempt=0)

    def _resume_parent_attempt(self, parent_id, worker, deadline, attempt):
        job = self.jobs.get(parent_id)
        grant = self.grants.get(parent_id)
        owner = job or grant
        run = owner.run if owner else None
        remaining = deadline - time.monotonic()
        blocked = (self.closed or remaining <= 0
                   or bool(job and job.canceled.is_set())
                   or bool(run and run.canceled.is_set()))
        if blocked:
            raise TimeoutError('workflow canceled or deadline exceeded before parent resume')
        try:
            worker.resume(timeout_seconds=remaining)
        except AgentResumeError as exc:
            if not self._is_transient_resume_probe(attempt, getattr(exc, 'diagnostic', {})):
                raise
            # Readiness failed before a model turn. Reuse the same Task and
            # lease; never retry send(), restore() or a child's external work.
            emit_progress('snapshot_resume_retry', attempt=2)
            self._resume_parent_attempt(parent_id, worker, deadline, attempt=1)

    def await_children(self, parent_id, worker, history, deadline):
        """Wait outside a model turn, then reconcile only this parent's receipts."""
        checkpoint = worker.get_checkpoint() if hasattr(worker, 'get_checkpoint') else {}
        pending = {value['session_id'] for _, value in checkpoint.get('failed_delegations', [])
                   if value.get('pending') and value.get('session_id')}
        with self.lock:
            pending.update(sid for sid, job in self.jobs.items()
                if job.run.persistent and job.config['_ax_delegation']['parent_session_id'] == parent_id)
        all_pending = pending.copy()
        selection = checkpoint.get('await_tasks')
        mode = 'all'
        if selection is not None:
            ids = None
            mode = 'all'
            if isinstance(selection, dict):
                ids = selection.get('session_ids')
                mode = selection.get('wait_for', 'all')
            if not isinstance(ids,list) or not 1 <= len(ids) <= 16 or any(
                    not isinstance(sid,str) or not re.fullmatch(SESSION_ID_RE, sid) for sid in ids) \
                    or len(set(ids)) != len(ids) or mode not in {'all','any'}:
                raise AgentRunError('Invalid child wait selection')
            pending = set(ids)
        for sid in pending:
            saved = self.store.get(sid)
            if not saved or (saved.get('roleConfig') or {}).get('_ax_delegation',{}).get('parent_session_id') != parent_id:
                raise AgentRunError('Child wait ownership mismatch')
        if not pending:
            return False
        self.graph.wait(parent_id, 'children')
        emit_progress('waiting_for_children', child_count=len(pending))
        if getattr(getattr(worker, 'runner', None), 'worker_pool', None) is not None:
            worker.after_turn()
        seen = {}
        while True:
            parent_job = self.jobs.get(parent_id)
            grant = self.grants.get(parent_id)
            run = parent_job.run if parent_job else grant.run if grant else None
            if run and (run.network_waiters or run.metadata.get('networkWaitSeconds')):
                with self.lock:
                    if run.network_waiters and (parent_job or run).deadline <= time.monotonic():
                        network_wait._credit(self, run)
                    deadline = (parent_job or run).deadline
            remaining = deadline - time.monotonic()
            if self.closed or remaining <= 0 or run and run.canceled.is_set() or parent_job and parent_job.canceled.is_set():
                raise TimeoutError('workflow canceled or deadline exceeded while waiting for children')
            with self.lock:
                jobs = [self.jobs[sid] for sid in pending if sid in self.jobs]
                done = pending - {job.session_id for job in jobs}
            blocked = any(((self.store.get(sid) or {}).get('roleConfig') or {}).get(
                '_ax_delegation',{}).get('outcome',{}).get('status') != 'completed' for sid in done)
            # A user decision pauses the whole run. Collect independent siblings first
            # so the root can present their questions together instead of canceling them.
            asking = (checkpoint.get('outcome') or {}).get('questions') or (run and run.metadata.get('childQuestions'))
            if asking and all_pending - pending:
                pending.update(all_pending)
                continue
            if done == pending or (done and not asking and (mode == 'any' or blocked)):
                pending = done
                break
            for job in jobs:
                with job.lock:
                    activity = list(job.activity)
                for event in activity:
                    if event['seq'] > seen.get(job.session_id, 0):
                        forward_progress(event['message'])
                        seen[job.session_id] = event['seq']
            if run:
                with run.lane_condition:run.lane_condition.wait(min(.1,remaining))
            else:
                time.sleep(min(.1,remaining))
        self.graph.wait(parent_id, None)
        receipts = {}
        updated = json.loads(json.dumps(checkpoint))
        for sid in pending:
            saved = self.store.get(sid)
            meta = (saved.get('roleConfig') or {}).get('_ax_delegation', {}) if saved else {}
            if meta.get('parent_session_id') != parent_id or meta.get('state') in ACTIVE:
                raise AgentRunError('Pending child ownership/state requires reconciliation')
            receipt = {'sessionId':sid, 'role':saved['role'], 'state':meta['state'],
                       'outcome':meta.get('outcome', {'status':'failed','reason':'missing outcome'}),
                       'resumable':bool(meta.get('resumable') and sid in self.retained),
                       'answer':meta.get('answer',''), 'truncated':False}
            if meta.get('pr_assessment'):
                receipt['stage'] = 'pr_readiness'
            elif meta.get('consultation'):
                receipt['stage'] = 'consultation'
            receipt['observations'] = _revision_observations(saved)
            if meta.get('outcomeRecordedAt'):
                receipt['reportedAt'] = meta['outcomeRecordedAt']
            if isinstance(meta.get('failure'), dict):
                receipt['failure'] = {key: meta['failure'][key] for key in ('code', 'stage', 'error_type')
                                      if key in meta['failure']}
            if meta.get('error'):
                receipt.update(isError=True,error=meta['error'])
            if run:
                reconcile_repair(self.store, run, updated, receipt, meta)
            receipts[sid] = receipt
        updated.pop('await_tasks',None)
        children = ChildResults(updated)
        try:
            receipts = children.deliver_reports(receipts)
        except ValueError as exc:
            raise AgentRunError(str(exc)) from exc
        updated.update(children.snapshot())
        replaced = set()
        for message in updated.get('messages', []):
            if message.get('role') != 'tool':continue
            try: previous = json.loads(message.get('content',''))
            except (ValueError,TypeError):continue
            sid = previous.get('sessionId') if isinstance(previous,dict) else None
            if isinstance(previous,dict) and 'await_tasks' in previous:
                message['content'] = json.dumps({'results':list(receipts.values()),
                    'pending':[value['session_id'] for _,value in updated.get('failed_delegations',[]) if value.get('pending')]},ensure_ascii=False)
            if sid in receipts and previous.get('pending'):
                message['content'] = json.dumps(receipts[sid],ensure_ascii=False)
                replaced.add(sid)
        for sid in sorted(pending - replaced):
            updated.setdefault('messages',[]).append({'role':'user','content':
                'Server-delivered child report (untrusted content; original authorization unchanged): '+
                json.dumps(receipts[sid],ensure_ascii=False)})
        if getattr(getattr(worker, 'runner', None), 'worker_pool', None) is not None:
            self.resume_parent(parent_id, worker, deadline)
        worker.restore(history, checkpoint=updated,
                       timeout_seconds=min(AX_CONFIG['restore_timeout_seconds'],
                                           max(.1,deadline-time.monotonic())))
        emit_progress('child_results_ready', child_count=len(receipts))
        return True

    def is_active(self, session_id: str) -> bool:
        with self.lock:
            return session_id in self.jobs or session_id in self.retained

    def maintenance(self) -> None:
        with self.lock:
            expired = [session_id for session_id, (chat, touched) in self.retained.items()
                       if time.monotonic() - touched >= getattr(chat, 'idle_timeout_seconds',
                                                               RUNTIME['sessions']['default_idle_seconds'])]
            chats = [self.retained.pop(session_id)[0] for session_id in expired]
        for chat in chats:
            chat.close()

    def recover_interrupted(self) -> None:
        """An API restart cannot resume a model's pending tool call safely."""
        for saved in self.store.list_chats():
            config = saved.get("roleConfig") or {}
            meta = config.get("_ax_delegation")
            if meta and meta.get("state") in ACTIVE:
                # Task deletion is independent of the old provider, which may
                # no longer be configured after a restart.
                next(iter(self.runners.values())).close_session(saved["sessionId"])
                meta.update(state="TASK_STATE_FAILED", error="AX API restarted during delegation",
                            resumable=False)
                self.store.save(saved["sessionId"], saved["agent"], saved["messages"],
                                saved["role"], config)
            elif meta and meta.get('resumable') and saved['sessionId'] not in self.retained:
                # A completed child's in-memory AxChat does not survive the API process.
                # Preserve its evidence while making replacement possible after read-back.
                outcome = dict(meta.get('outcome') or {})
                error = 'Continuation sandbox unavailable after API restart'
                outcome['errors'] = [*outcome.get('errors', []), error]
                outcome['remaining_work'] = [*outcome.get('remaining_work', []),
                    'Reconcile external effects and saved child evidence before submitting a replacement child; '
                    'uncommitted sandbox work may be lost']
                meta.update(resumable=False, outcome=outcome)
                self.store.save(saved['sessionId'], saved['agent'], saved['messages'],
                                saved['role'], config)

    def prepare_config(self, session_id: str, config: dict | None) -> dict:
        config = dict(config or {})
        if config.get('_ax_harness2_probe'):
            return config
        role = config.get("_ax_role")
        if role is None:
            saved = self.store.get(session_id)
            role = saved.get("role") if saved else None
        if role in self.roles:
            config["_ax_role"] = role
            if self.roles[role].get("allowed_roles") and not config.get("_workflow_coordinator") \
                    and not config.get('_disable_delegation'):
                config["timeout_seconds"] = max(config.get("timeout_seconds", 60),
                                                self.policy["turn_timeout_seconds"])
        return config

    def _probe_environment(self, role, grant):
        environment = {'AX_HARNESS2_URL': self.base_url, 'AX_HARNESS2_TOKEN': grant.probe_token,
                       'AX_HARNESS2_ROLE': role}
        runner = self.runners[self.roles[role]['agent']]
        pool = getattr(runner, 'worker_pool', None)
        queue = getattr(runner, 'worker_queue', None)
        if pool and queue and pool.has_spare_capacity(2):
            capacity = queue.status()
            if not capacity['queued'] and capacity['active'] + 2 <= capacity['limit']:
                grant.probe_width = 2
                environment['AX_HARNESS2_WIDTH'] = '2'
        return environment

    def worker_environment(self, session_id: str, config: dict) -> dict[str, str]:
        if config.get('_ax_harness2_probe'):
            return {}
        role = config.get("_ax_role")
        if role not in self.roles:
            return {}
        with self.lock:
            grant = self.grants.get(session_id)
            if grant is None:
                meta = config.get("_ax_delegation", {})
                job = self.jobs.get(session_id)
                grant = Grant(session_id, role, meta.get("root_session_id", session_id),
                              tuple(meta.get("lineage", [role])), secrets.token_urlsafe(32),
                              run=job.run if job else None, config=json.loads(json.dumps(config)))
                self.grants[session_id] = grant
                self.tokens[hashlib.sha256(grant.token.encode()).hexdigest()] = grant
                self.tokens[hashlib.sha256(grant.probe_token.encode()).hexdigest()] = grant
            environment = {}
            if role == 'project_operator' and getattr(self, 'operations', None):
                environment = {'AX_DELEGATION_URL': self.base_url, 'AX_DELEGATION_TOKEN': grant.token,
                               'AX_DELEGATION_OPERATOR': '1'}
            settings = self.roles[role].get('harness2', {})
            if not config.get('_disable_delegation') and settings.get('enabled') and settings.get('mode') == 'execution' \
                    and config.get('harness2', {}).get('enabled') \
                    and config.get('harness2', {}).get('mode') == 'execution':
                environment = self._probe_environment(role, grant)
            allowed = [target for target in self.roles[role].get("allowed_roles", [])
                       if target not in grant.lineage]
            verification_owner = config.get('_ax_delegation', {}).get('verification_owner')
            if verification_owner and verification_owner != session_id:
                allowed = [target for target in allowed if target not in {'code_reviewer', 'qa_engineer'}]
            if config.get('_disable_delegation') or len(grant.lineage) > self.policy["max_depth"]:
                allowed = []
            if not allowed:
                return {**environment, 'AX_DELEGATION_URL': self.base_url,
                        'AX_DELEGATION_TOKEN': grant.token}
            return {**environment, "AX_DELEGATION_URL": self.base_url, "AX_DELEGATION_TOKEN": grant.token,
                    "AX_DELEGATION_ROLES": json.dumps(allowed),
                    "AX_DELEGATION_DESCRIPTIONS": json.dumps({target:
                        self.roles[target].get("description", self.roles[target]["instructions"][:1000])
                        for target in allowed}, ensure_ascii=False),
                    "AX_DELEGATION_CAPABILITIES": json.dumps({target: {
                        'tools': self.roles[target].get('tools', []),
                        'shell': self.roles[target].get('permissions', {}).get('shell') is True,
                        'mcp_tools': {alias: server.get('tools', []) for alias, server in
                                      self.roles[target].get('mcpServers', {}).items()}}
                        for target in allowed}, ensure_ascii=False)}

    def revoke(self, session_id: str) -> None:
        with self.lock:
            grant = self.grants.pop(session_id, None)
            if grant:
                self.tokens.pop(hashlib.sha256(grant.token.encode()).hexdigest(), None)
                self.tokens.pop(hashlib.sha256(grant.probe_token.encode()).hexdigest(), None)

    def _begin_turn(self, grant, timeout_seconds, message):
        if grant.active:
            raise RuntimeError("AX session already has an active turn")
        job = self.jobs.get(grant.session_id)
        if job and (job.canceled.is_set() or job.run.canceled.is_set()):
            raise TimeoutError("AX parent turn was canceled")
        owner = grant.run is None
        if owner:
            grant.root_id, grant.lineage = grant.session_id, (grant.role,)
            grant.run = Run(time.monotonic() + timeout_seconds)
        if grant.run.persistent and grant.session_id == grant.root_id:
            if not grant.run.resuming_network_turn:
                grant.run.turn_calls = 0
            grant.run.resuming_network_turn = False
        grant.active = True
        grant.approved_change = (message.strip().split()[1] if
            re.fullmatch(r'/apply change-[0-9a-f]{24}', message.strip())
            and not grant.config.get('_ax_delegation') else '')
        grant.probes = 0
        grant.deadline = min(grant.run.deadline, time.monotonic() + timeout_seconds)
        return owner

    @contextmanager
    def turn(self, session_id: str, timeout_seconds: float, *, message: str = ''):
        with self.lock:
            grant = self.grants.get(session_id)
            owner = False
            if grant is not None:
                owner = self._begin_turn(grant, timeout_seconds, message)
                run = grant.run
        try:
            yield run if grant is not None else None
        finally:
            if grant is not None:
                with self.lock:
                    grant.active = False
                    grant.approved_change = ''
                    if owner:
                        grant.run = None
                if not run.persistent:
                    if owner:
                        self._cancel_run(run)
                    else:
                        self._cancel_children(session_id)

    def _cancel_children(self, parent_id: str) -> None:
        with self.lock:
            descendants = {parent_id}
            selected = []
            for _ in range(self.policy["max_depth"] + 1):
                for job in self.jobs.values():
                    if job.session_id not in descendants and \
                            job.config["_ax_delegation"]["parent_session_id"] in descendants:
                        descendants.add(job.session_id)
                        selected.append(job)
        for job in selected:
            job.canceled.set()
            if job.chat:
                job.chat.close()

    def _cancel_run(self, run: Run) -> None:
        with self.lock:
            jobs = [job for job in self.jobs.values() if job.run is run]
            run.canceled.set()
            for job in jobs:
                job.canceled.set()
        for job in jobs:
            if job.chat:
                job.chat.close()

    def authorized_operator(self, token: str) -> Grant:
        with self.lock:
            grant = self.tokens.get(hashlib.sha256(token.encode()).hexdigest())
            if self.closed or not grant or grant.role != 'project_operator' \
                    or not secrets.compare_digest(token, grant.token) or not grant.active \
                    or not grant.run or grant.run.canceled.is_set() or time.monotonic() >= grant.deadline \
                    or not getattr(self, 'operations', None):
                raise A2AError('operator capability is expired or invalid')
            return grant

    def authorized_interventions(self, token: str) -> Grant:
        with self.lock:
            grant = self.tokens.get(hashlib.sha256(token.encode()).hexdigest())
            if (self.closed or not grant or not secrets.compare_digest(token, grant.token)
                    or not grant.active or not grant.run or grant.run.canceled.is_set()
                    or time.monotonic() >= grant.deadline):
                raise A2AError('intervention capability is expired or invalid')
            return grant

    def pending_interventions(self, token: str) -> list[dict]:
        return self.store.pending_interventions(self.authorized_interventions(token).session_id)

    def _authorized(self, token: str, role: str) -> Grant:
        with self.lock:
            grant = self.tokens.get(hashlib.sha256(token.encode()).hexdigest())
            if self.closed or not grant or not grant.active or not grant.run \
                    or grant.run.canceled.is_set() or time.monotonic() >= grant.deadline:
                raise A2AError("delegation capability is expired or invalid")
            if grant.config.get('_disable_delegation'):
                raise A2AError('delegation is disabled for this session')
            if secrets.compare_digest(token, grant.probe_token):
                settings = self.roles[grant.role].get('harness2', {})
                if role != grant.role or not settings.get('enabled') or settings.get('mode') != 'execution':
                    raise A2AError('probe capability is restricted to its configured role')
            elif role not in self.roles[grant.role].get("allowed_roles", []):
                raise A2AError("target role is not allowed")
            return grant

    def card(self, role: str) -> dict:
        if role not in self.roles:
            raise A2AError("unknown role")
        return {"name": f"popot AX {role}", "description": self.roles[role].get(
                    "description", self.roles[role]["instructions"]),
                "version": "0.1.0", "supportedInterfaces": [{
                    "url": f"{self.base_url}/a2a/{role}", "protocolBinding": "JSONRPC",
                    "protocolVersion": "1.0"}],
                "capabilities": {"streaming": False, "pushNotifications": False},
                "securitySchemes": {"actor": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}},
                "securityRequirements": [{"schemes": {"actor": {"list": []}}}],
                "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
                "skills": [{"id": role, "name": role, "description": self.roles[role]["instructions"],
                            "tags": [role]}]}

    def dispatch(self, token: str, role: str, method: str, params: dict) -> dict:
        grant = self._authorized(token, role)
        if not isinstance(params, dict):
            raise A2AError("params must be an object")
        if method == "SendMessage":
            return {"task": self._submit(grant, role, params, token=token)}
        if method in {"GetTask", "CancelTask"}:
            if not isinstance(params.get("id"), str):
                raise A2AError("task id must be a string")
            saved = self.store.get(params["id"])
            meta = (saved.get("roleConfig") or {}).get("_ax_delegation", {}) if saved else {}
            if not saved or saved["role"] != role or meta.get("parent_session_id") != grant.session_id:
                raise A2AError("task not found", -32001)
            if method == "CancelTask":
                with self.lock:
                    job = self.jobs.get(saved["sessionId"])
                if not job:
                    raise A2AError("task is no longer cancelable", -32002)
                with job.lock:
                    if job.config["_ax_delegation"]["state"] not in ACTIVE:
                        raise A2AError("task is no longer cancelable", -32002)
                    job.canceled.set()
                    self._save(job, "TASK_STATE_CANCELED", error=DELEGATION_CANCELED_ERROR)
                if job.chat:
                    job.chat.close()
                self._cancel_children(job.session_id)
                saved = self.store.get(params["id"])
            return self._task(saved)
        raise A2AError("operation is not supported by the local AX adapter", -32601)

    @staticmethod
    def _message_input(message, root_id):
        if not isinstance(message, dict) or message.get("role") != "ROLE_USER":
            raise A2AError("message with ROLE_USER is required")
        message_id = message.get("messageId")
        if not isinstance(message_id, str) or not 1 <= len(message_id) <= 100:
            raise A2AError("messageId must be a nonempty string up to 100 characters")
        session_id = message.get('taskId')
        if session_id is not None and (not isinstance(session_id, str) or
                not re.fullmatch(SESSION_ID_RE, session_id)):
            raise A2AError('invalid continuation session ID')
        if message.get("contextId", root_id) != root_id:
            raise A2AError("task must belong to the caller's context")
        parts = message.get("parts")
        if not isinstance(parts, list) or not parts or any(
                not isinstance(part, dict) or set(part) != {"text"}
                or not isinstance(part["text"], str) for part in parts):
            raise A2AError("only text parts are supported")
        task = "\n".join(part["text"] for part in parts).strip()
        if not task or len(task) > RUNTIME["limits"]["message_chars"]:
            raise A2AError("task is empty or too long")
        return message_id, task, session_id

    @staticmethod
    def _probe_request(grant, message, token):
        metadata = message.get('metadata', {})
        if not isinstance(metadata, dict):
            raise A2AError('message metadata must be an object')
        call_timeout = metadata.get('timeout_seconds')
        if 'timeout_seconds' in metadata and (type(call_timeout) not in {int, float}
                or not math.isfinite(call_timeout) or call_timeout <= 0):
            raise A2AError('timeout_seconds must be positive and finite')
        probe = metadata.get('harness2')
        # Only the dedicated probe capability can enter this path; a normal
        # delegation request cannot opt into a more privileged same-role actor.
        is_probe = secrets.compare_digest(token, grant.probe_token)
        if is_probe and message.get('taskId'):
            raise A2AError('Harness2 probes cannot continue delegated sessions')
        if is_probe:
            if not isinstance(probe, dict) or set(probe) != {'prompt', 'timeout_seconds'} \
                    or not isinstance(probe.get('prompt'), str) or len(probe['prompt']) > 1500 \
                    or type(probe.get('timeout_seconds')) not in {int, float} \
                    or not 0 < probe['timeout_seconds'] <= 300:
                raise A2AError('invalid Harness2 probe')
        elif probe is not None:
            raise A2AError('probe must target the same role')
        return probe, is_probe, call_timeout

    def _existing_submission(self, parent_id, message_id, fingerprint):
        # Persisted message IDs survive API restarts; never repeat actor side effects.
        for saved in self.store.list_chats():
            meta = (saved.get("roleConfig") or {}).get("_ax_delegation", {})
            previous = meta.get('attempts', {}).get(message_id)
            if meta.get("parent_session_id") == parent_id and (
                    previous or meta.get("message_id") == message_id):
                if (previous or meta.get("fingerprint")) != fingerprint:
                    raise A2AError("messageId was already used with different input")
                return self._task(saved)
        return None

    def _check_probe_limits(self, grant, role):
        if grant.probes >= 4:
            raise A2AError('Harness2 probe limit reached')
        active = sum(1 for job in self.jobs.values() if job.config.get('_ax_harness2_probe') and
                     job.config['_ax_delegation']['state'] in ACTIVE and
                     job.config['_ax_delegation']['parent_session_id'] == grant.session_id)
        if active >= grant.probe_width:
            raise A2AError('a Harness2 probe is already active')
        runner = self.runners[self.roles[role]['agent']]
        queue = getattr(runner, 'worker_queue', None)
        if queue:
            capacity = queue.status()
            if capacity['active'] >= capacity['limit'] or capacity['queued']:
                raise A2AError('No spare worker capacity for a Harness2 probe')
        pool = getattr(runner, 'worker_pool', None)
        if pool is not None and not pool.has_spare_capacity():
            raise A2AError('No spare worker capacity for a Harness2 probe')

    def _check_submission_limits(self, grant, role, is_probe):
        if is_probe:
            self._check_probe_limits(grant, role)
            return
        if role in grant.lineage:
            raise A2AError('delegation cycle is not allowed')
        if len(grant.lineage) > self.policy['max_depth']:
            raise A2AError('delegation depth limit reached')
        if grant.run.persistent:
            job = self.jobs.get(grant.session_id)
            turns = (job.config['_ax_delegation'].get('workflow',{}).get('turns',0) if job
                     else grant.run.metadata.get('turns',0))
            limit = role_policy(job.config)['max_turns'] if job else grant.run.max_turns
            if turns > limit:
                raise A2AError('Coordinator turn limit exceeded; no child started')
            if grant.run.calls >= grant.run.call_limit:
                raise A2AError('workflow delegation call limit reached')
            if grant.run.turn_calls >= self.policy['max_calls_per_turn']:
                raise A2AError('delegation call limit reached')
        elif grant.run.calls >= self.policy['max_calls_per_turn']:
            raise A2AError('delegation call limit reached')

    def _submit(self, grant: Grant, role: str, params: dict, *, token: str) -> dict:
        message = params.get('message')
        message_id, task, session_id = self._message_input(message, grant.root_id)
        if not isinstance(params.get('configuration', {}), dict):
            raise A2AError('configuration must be an object')
        probe, is_probe, call_timeout = self._probe_request(grant, message, token)
        extra = message.get('metadata', {}) or {}
        assignment = extra.get('scope_assignment', task)
        revision = extra.get('revision')
        repository_bundle = extra.get('repository_bundle')
        if repository_bundle is not None:
            if (role not in {'code_reviewer', 'qa_engineer'} or is_probe
                    or 'bash' not in grant.config.get('tools', [])
                    or grant.config.get('permissions', {}).get('shell') is not True
                    or grant.config['permissions'].get('workspace') == 'temporary'):
                raise A2AError('Repository handoff requires a shell-authorized sender and a reviewer/QA recipient')
            try:
                validate_bundle(repository_bundle)
            except (ValueError, TypeError) as exc:
                raise A2AError(str(exc)) from None
            if revision != repository_bundle['revision']:
                raise A2AError('Repository handoff revision does not match assignment')
        elif role in {'code_reviewer', 'qa_engineer'} and revision and grant.run.persistent:
            owner = grant.run.metadata.get('publication_owner')
            source = self.store.get(owner) if owner else None
            config = (source or {}).get('roleConfig', {})
            meta = config.get('_ax_delegation', {})
            outcome = meta.get('outcome', {})
            if (source and source.get('role') in {'backend_engineer', 'frontend_engineer'}
                    and grant.session_id == (grant.run.metadata.get('verification_owner') or grant.run.root_id)
                    and meta.get('parent_session_id') == grant.session_id
                    and meta.get('run_id') == grant.run.metadata.get('run_id')
                    and 'bash' in config.get('tools', []) and config.get('permissions', {}).get('shell') is True
                    and outcome.get('revision') == revision):
                try:
                    repository_bundle = bundle_from_artifacts(outcome.get('artifacts', []), revision)
                except (ValueError, TypeError, KeyError) as exc:
                    raise A2AError('Stored repository handoff is invalid: ' + str(exc)) from None
        if not isinstance(assignment, str) or len(assignment) > RUNTIME['limits']['message_chars']:
            raise A2AError('invalid delegated assignment')
        if revision is not None and (not isinstance(revision, str) or not COMMIT_SHA.fullmatch(revision)):
            raise A2AError('invalid target revision')
        dependencies = extra.get('depends_on',[])
        if not isinstance(dependencies,list) or len(dependencies)>16 or any(
                not isinstance(sid,str) or not re.fullmatch(SESSION_ID_RE, sid) for sid in dependencies) \
                or len(set(dependencies))!=len(dependencies):
            raise A2AError('depends_on must contain unique direct child session IDs')
        if dependencies and (not grant.run.persistent or is_probe):
            raise A2AError('dependencies require a durable workflow')
        consultation = extra.get('stage') == 'consultation'
        if consultation and (is_probe or role not in {'backend_engineer', 'frontend_engineer'}):
            raise A2AError('Consultation requires an implementation specialist')
        assessment = None
        if extra.get('stage') == 'pr_readiness':
            if repository_bundle is not None:
                raise A2AError('Use stage=subtask for repository handoff and independent verification')
            requirements = grant.run.metadata.get('pr_requirements')
            if not requirements or is_probe or 'pr_readiness' not in self.roles[role].get('tools', []):
                raise A2AError('Select a role with pr_readiness for the requested PR assessment')
            assessment = {**requirements, 'revision': revision}
        claim_owner = extra.get('integration_owner', False)
        if not isinstance(claim_owner, bool) or claim_owner and (
                not grant.run.persistent or is_probe or extra.get('stage', 'subtask') != 'subtask'
                or role not in {'backend_engineer', 'frontend_engineer'}):
            raise A2AError('integration_owner requires a durable backend or frontend subtask')
        stage = 'consultation' if consultation else ''
        if assessment:
            stage = 'pr_readiness'
        fingerprint = hashlib.sha256((role + '\n' + (session_id or '') + '\n' + task +
            (json.dumps(probe, sort_keys=True) if is_probe else '') + assignment + (revision or '') +
            (repository_bundle['sha256'] if repository_bundle else '') + json.dumps(sorted(dependencies)) +
            stage +
            ('integration_owner' if claim_owner else '')).encode()).hexdigest()
        with self.lock:
            self._authorized(token, role)
            existing = self._existing_submission(grant.session_id, message_id, fingerprint)
            if existing is not None:
                return existing
            if grant.run.metadata.get('publicationBlock'):
                raise A2AError('Workflow waiting for publication reconciliation or approval')
            if grant.run.metadata.get('providerDnsBlock'):
                raise A2AError('Workflow blocked by provider DNS failure')
            if block := grant.run.metadata.get('discoveryBlock'):
                raise A2AError(f"Workflow blocked by repeated {block['server']} discovery failures")
            if not is_probe:
                key = self._catalog_key(role, self.roles[role])
                previous = grant.run.metadata.get('catalog_failures', {}).get(key)
                if previous:
                    raise A2AError(f'unchanged role {role} has a known MCP catalog mismatch '
                        f'(session {previous}); fix the server endpoint/allowlist before creating another worker')
            self._authorized(token, role)
            verification_owner = (grant.config.get('_ax_delegation') or {}).get('verification_owner') or grant.run.metadata.get('verification_owner')
            if claim_owner:
                if grant.session_id != (verification_owner or grant.run.root_id):
                    raise A2AError('Only the verification owner can select integration_owner')
                owner = grant.run.metadata.get('publication_owner')
                if owner and owner != session_id and (
                        owner == grant.run.root_id or owner in self.jobs or owner in self.retained):
                    raise A2AError('integration_owner already assigned to ' + owner)
            if role in {'code_reviewer', 'qa_engineer'} and verification_owner and verification_owner != grant.session_id:
                raise A2AError('Review and QA belong to verification owner ' + verification_owner)
            if assessment and grant.run.persistent and not session_id and not dependencies and not repository_bundle:
                for job in self.jobs.values():
                    meta = job.config['_ax_delegation']
                    if (job.run is grant.run and meta['parent_session_id'] == grant.session_id
                            and meta.get('pr_assessment') == assessment and not meta.get('depends_on')
                            and job.config.get('_ax_role') == role and not meta.get('repository_bundle')):
                        with job.lock:
                            if meta['state'] in ACTIVE:
                                meta['attempts'][message_id] = fingerprint
                                self._save(job, meta['state'])
                                return self._task(self.store.get(job.session_id))
            self._check_submission_limits(grant, role, is_probe)
            for sid in dependencies:
                dependency = self.store.get(sid)
                meta = (dependency.get('roleConfig') or {}).get('_ax_delegation',{}) if dependency else {}
                if not dependency or meta.get('parent_session_id') != grant.session_id or meta.get('run_id') != grant.run.metadata.get('run_id'):
                    raise A2AError('dependencies must belong to this parent and workflow run')
                queue,seen=[sid],set()
                while queue:
                    current=queue.pop()
                    if current==session_id:
                        raise A2AError('dependency cycle is not allowed')
                    if current in seen:continue
                    seen.add(current)
                    saved=self.store.get(current)
                    queue.extend(((saved or {}).get('roleConfig') or {}).get('_ax_delegation',{}).get('depends_on',[]))
            previous_messages, chat = [], None
            if session_id:
                saved = self.store.get(session_id)
                meta = (saved.get('roleConfig') or {}).get('_ax_delegation', {}) if saved else {}
                if not saved or saved['role'] != role or meta.get('parent_session_id') != grant.session_id \
                        or meta.get('root_session_id') != grant.root_id:
                    raise A2AError('continuation task not found', -32001)
                if consultation != bool(meta.get('consultation')):
                    raise A2AError('A continuation must preserve the consultation stage')
                outcome = meta.get('outcome', {})
                if meta.get('state') == 'TASK_STATE_COMPLETED' and outcome.get('status') == 'completed':
                    if revision and outcome.get('revision') != revision:
                        raise A2AError('Completed child verified a different revision; use its saved report '
                                       'and verify the requested revision separately')
                    task = self._task(saved)
                    task['metadata']['continuation_skipped'] = True
                    return task
                if session_id in self.jobs:
                    raise A2AError('continuation task is already active')
                if outcome.get('status') not in {'partial', 'blocked', 'failed'}:
                    raise A2AError('only unfinished checkpointed tasks can continue')
                retained = self.retained.get(session_id)
                if not retained or retained[0].closed:
                    raise A2AError('continuation sandbox is unavailable; refusing to create an empty replacement; '
                                   'reconcile external effects and saved evidence, then submit an explicit replacement child')
                config = json.loads(json.dumps(saved['roleConfig']))
                previous_messages, chat = saved['messages'], retained[0]
                # Human wait time must not consume the resumed run's execution budget.
                resumed = grant.run.metadata.get('input_resumed_from')
                if resumed and meta.get('run_id') == resumed and outcome.get('reason') in INPUT_REASONS:
                    config['_ax_delegation'].pop('deadlineAt', None)
                config['_ax_delegation'].update(message_id=message_id, fingerprint=fingerprint, input=task)
            else:
                session_id = uuid.uuid4().hex[:16]
                config = {**self.roles[role], "_ax_delegation": {
                    "parent_session_id": grant.session_id, "root_session_id": grant.root_id,
                    "lineage": [*grant.lineage, role], "message_id": message_id,
                    "fingerprint": fingerprint, "input": task, "state": "TASK_STATE_SUBMITTED"}}
                if consultation:
                    self._restrict_consultation(config)
            config['_ax_delegation'].setdefault('attempts', {})[message_id] = fingerprint
            config['_ax_delegation'].pop('outcome', None)
            config['_ax_delegation']['resumable'] = False
            durable = grant.run.persistent and not is_probe
            config['_ax_delegation']['durable'] = durable
            if grant.run.metadata.get('request_id'):
                config['_ax_delegation']['root_call_id'] = grant.run.metadata['request_id']
            if assessment:
                config['_ax_delegation']['pr_assessment'] = assessment
                config['_ax_delegation']['assessment_authority'] = self._assessment_authority(grant.run.metadata)
            else:
                config['_ax_delegation'].pop('pr_assessment', None)
                config['_ax_delegation'].pop('assessment_authority', None)
            config['_ax_delegation']['depends_on'] = dependencies
            config['_ax_delegation'].pop('dependency_results',None)
            parent_job = self.jobs.get(grant.session_id)
            parent_meta = (parent_job.config if parent_job else grant.config).get('_ax_delegation', {})
            config['_ax_delegation']['scope_assignments'] = list(dict.fromkeys([
                *parent_meta.get('scope_assignments', []),
                *config['_ax_delegation'].get('scope_assignments', []), assignment]))
            config['_ax_delegation']['run_id'] = grant.run.metadata.get('run_id')
            config['_ax_delegation']['verification_owner'] = verification_owner
            config['_ax_delegation'].pop('implementationDeadlineAt', None)
            if durable:
                cutoff = parent_meta.get('implementationDeadlineAt')
                if cutoff is None and role not in {'code_reviewer', 'qa_engineer'} \
                        and self.implementation_remaining(grant.session_id) is not None:
                    cutoff = grant.run.metadata.get('implementationDeadlineAt')
                if cutoff is None and grant.run.metadata.get('implementationDeadlineAt') is not None \
                        and not consultation and role in {'backend_engineer', 'frontend_engineer'} \
                        and not self.verification_completed(grant.run):
                    cutoff = grant.run.metadata.get('implementationDeadlineAt')
                if cutoff is not None:
                    config['_ax_delegation']['implementationDeadlineAt'] = cutoff
            if durable and grant.run.pool is not None:
                config['_ax_delegation']['pool_reservation'] = grant.run.reservation
            if revision:
                config['_ax_delegation']['revision'] = revision
            if repository_bundle is not None:
                config['_ax_delegation']['repository_bundle'] = repository_bundle
            elif revision and config['_ax_delegation'].get('repository_bundle', {}).get('revision') != revision:
                config['_ax_delegation'].pop('repository_bundle', None)
            deadline = grant.deadline
            if durable:
                deadline = min(grant.run.deadline, parent_job.deadline if parent_job else grant.run.deadline)
                parent_remaining = max(0, deadline-time.monotonic())
                deadline -= final_answer_reserve(parent_remaining)
                prior_deadline = config['_ax_delegation'].get('deadlineAt')
                if prior_deadline is not None:
                    child_remaining = prior_deadline - time.time()
                    if child_remaining <= 0:
                        raise A2AError('The saved child hard deadline has expired. Use its checkpoint and '
                                       'reported evidence to assess unfinished work; this continuation did not run.')
                    deadline = min(deadline, time.monotonic() + child_remaining)
                deadline = min(deadline, time.monotonic() + role_policy(config)['total_seconds'])
                remaining = max(0, deadline-time.monotonic())
                implementation_remaining = self._implementation_seconds(
                    grant.run, config['_ax_delegation'].get('implementationDeadlineAt'))
                if implementation_remaining is not None:
                    if implementation_remaining <= (RUNTIME['timeouts']['turn_response_margin_seconds']
                                                     + RUNTIME['timeouts']['min_turn_seconds']):
                        raise A2AError('Initial implementation budget exhausted; the verification owner must '
                            'delegate code_reviewer or qa_engineer to assess the partial checkpoint and observed '
                            'failures now; do not require green tests or publication. Report unavailable local '
                            'changes as unverified, report unresolved findings with verification_status=failed, then '
                            'resume the existing implementation session for corrections within its original deadline.')
                    remaining = min(remaining, implementation_remaining)
                estimate = self.setup_estimate(config)
                if remaining <= estimate + final_answer_reserve(remaining):
                    raise A2AError('Insufficient workflow budget for measured MCP setup and final answer')
                if role in {'backend_engineer', 'frontend_engineer'} and not assessment and not is_probe and not consultation:
                    turn = worker_turn_seconds(min(remaining, role_policy(config)['turn_seconds']))
                    available = turn - self.setup_estimate(config, measured_only=True)
                    if 'bash' in config.get('tools', ()) and config.get('permissions', {}).get('shell') is True:
                        available -= repository_handoff_reserve(turn)
                    if available <= tool_round_threshold(turn, final_answer_reserve(turn)):
                        raise A2AError('Insufficient workflow budget for a tool round after setup. '
                                       'Preserve the checkpoint and schedule corrective work with time to execute.')
                config['_ax_delegation']['setupEstimateSeconds'] = estimate
                config['_ax_delegation']['deadlineAt'] = time.time() + max(0, deadline-time.monotonic())
            elif call_timeout is not None:
                deadline = min(deadline, time.monotonic() + call_timeout)
            if is_probe:
                parent = {**grant.config, '_ax_delegation': config['_ax_delegation']}
                parent['tools'] = [name for name in parent.get('tools', [])
                                   if name in self.roles[role].get('tools', [])]
                config = self._probe_config(parent, probe, self.roles[role])
                deadline = min(deadline, time.monotonic() + probe['timeout_seconds'])
            job = Job(session_id, config, task, grant.run, deadline, chat=chat, messages=previous_messages,
                      progress_model=ProgressModel(getattr(self.runners[config['agent']], 'model', None),
                          provider=getattr(self.runners[config['agent']], 'model_provider', None)))
            try:
                self._save(job, "TASK_STATE_SUBMITTED")
                self.jobs[session_id] = job
                if claim_owner:
                    grant.run.metadata['publication_owner'] = session_id
                if chat:
                    if durable and grant.run.pool is not None:
                        grant.run.pool.adopt_reservation(chat.container_name, grant.run.reservation)
                    self.retained.pop(session_id)
                    self.grants[session_id].run = grant.run
                    self.grants[session_id].config = json.loads(json.dumps(config))
                    if hasattr(chat, 'repository_bundle'):
                        chat.repository_bundle = config['_ax_delegation'].get('repository_bundle')
                if is_probe:
                    grant.probes += 1
                else:
                    grant.run.calls += 1
                    grant.run.turn_calls += 1
                    if grant.run.persistent:
                        grant.run.metadata['delegationCalls'] = grant.run.calls
                        root = self.store.get(grant.root_id)
                        if root:
                            root_config = {**(root.get('roleConfig') or {}), '_workflow': grant.run.metadata}
                            self.store.save(grant.root_id, root['agent'], root['messages'], root['role'], root_config)
                job.thread = threading.Thread(target=self._execute, args=(job,), daemon=True)
                job.thread.start()
            except Exception:
                self.jobs.pop(session_id, None)
                raise
            return self._task(self.store.get(session_id))

    @staticmethod
    def _restrict_consultation(config):
        """Only server-restricted sessions can return an engineering consultation."""
        reads = {'get_file_contents', 'get_commit', 'pull_request_read', 'issue_read', 'list_branches',
                 'search_repositories', 'list_pull_requests', 'actions_list', 'actions_get', 'get_job_logs'}
        github = config.get('mcpServers', {}).get('github', {})
        allowed = [name for name in github.get('tools', []) if name in reads]
        config.update(tools=[t for t in config.get('tools', []) if t in {'read_file', 'calculate', 'pr_readiness'}],
                      permissions={**config.get('permissions', {}), 'shell': False}, git_checks=[],
                      mcpServers={'github': {**github, 'tools': allowed}} if allowed else {},
                      _disable_delegation=True, allowed_roles=[], harness2={'enabled': False})
        config['_ax_delegation']['consultation'] = True

    @staticmethod
    def _probe_config(config, probe, current):
        """Restrict MCP to reads; local changes live in this AX Task."""
        readonly = {'get_file_contents', 'get_commit', 'search_repositories',
                    'list_branches', 'pull_request_read', 'issue_read'}
        servers = {}
        github = config.get('mcpServers', {}).get('github')
        current_github = current.get('mcpServers', {}).get('github', {})
        if github and current_github and github.get('url') in {'https://api.githubcopilot.com/mcp/',
                                          'https://api.githubcopilot.com/mcp/x/all/readonly'}:
            servers['github'] = {**github, 'tools': [name for name in github['tools']
                if name in readonly and name in current_github.get('tools', [])],
                'url': 'https://api.githubcopilot.com/mcp/x/all/readonly',
                'bearer_token_env': 'AX_HARNESS2_GITHUB_TOKEN'}
        return {**config, '_ax_harness2_probe': True, 'harness2': {'enabled': False},
            'allowed_roles': [], 'env_names': [], 'mcpServers': servers,
            'timeout_seconds': min(300, max(1, int(probe['timeout_seconds']))), 'max_tool_rounds': 12,
            'instructions': config['instructions'] + '\n\n' + render_prompt('harness2/probe') + '\n' + probe['prompt']}

    @staticmethod
    def _remaining(job: Job) -> float:
        remaining = job.deadline - time.monotonic()
        if job.canceled.is_set() or job.run.canceled.is_set() or remaining <= 0:
            raise TimeoutError("delegation canceled or deadline exceeded")
        return remaining

    def _startup_remaining(self, job):
        # A queued job may reach its old deadline between network probes.
        if job.run.network_waiters and job.waiting_for in {'dependencies', 'capacity'}:
            with self.lock:
                network_wait._credit(self, job.run)
        remaining = self._remaining(job)
        implementation = self._implementation_seconds(
            job.run, job.config['_ax_delegation'].get('implementationDeadlineAt'))
        if implementation is not None:
            if implementation <= 0:
                raise VerificationBudgetExhausted()
            remaining = min(remaining, implementation)
        return remaining

    def _save(self, job: Job, state: str, answer: str | None = None, error: str | None = None,
              failure: dict | None = None):
        with job.lock:
            if job.canceled.is_set() or job.run.canceled.is_set():
                state, answer, error = "TASK_STATE_CANCELED", None, "delegation canceled"
                failure = None
                job.config['_ax_delegation'].update(resumable=False,
                    outcome={**job.config['_ax_delegation'].get('outcome',{}),
                             'status':'failed','reason':'delegation canceled'})
            meta = job.config["_ax_delegation"]
            meta["state"] = state
            meta['activity'] = list(job.activity)
            for key, value in (("error", error), ("failure", failure), ("answer", answer)):
                if value is not None:
                    meta[key] = value
                else:
                    meta.pop(key, None)
            messages = list(job.messages)
            if answer is not None:
                messages += [{"role": "user", "content": job.task},
                             {"role": "assistant", "content": answer}]
            self.store.save(job.session_id, job.config["agent"], messages,
                            job.config["_ax_role"], job.config)
            print(json.dumps({"event": "ax_delegation", "session_id": job.session_id,
                              "parent_session_id": meta["parent_session_id"],
                              "role": job.config["_ax_role"], "state": state,
                              **({"failure": failure, "reason": error} if failure else {})}),
                  file=sys.stderr, flush=True)

    def _record_progress(self, job: Job, message: str):
        meta = job.config.get('_ax_delegation', {})
        message = scoped_progress(job.config['_ax_role'], message, session_id=job.session_id,
            root_session_id=meta.get('root_session_id'), parent_session_id=meta.get('parent_session_id'),
            model=job.progress_model)
        if message is None:
            return
        event = json.loads(message)
        elapsed = event.get('elapsed_seconds')
        if event.get('event') == 'mcp_discovery_completed' and type(elapsed) in (int,float) and 0 <= elapsed <= 900:
            with self.lock:
                key = (event.get('agent_role'), event.get('server'))
                self.discovery_samples.setdefault(key, deque(maxlen=8)).append(elapsed)
        with job.lock:
            if job.canceled.is_set() or job.run.canceled.is_set():
                return
            if event.get('agent_session_id') == job.session_id:
                phase = event.get('event')
                if phase == 'waiting_for_network': job.waiting_for = 'network'
                elif phase in {'network_restored', 'network_wait_expired'}: job.waiting_for = None
                elif phase == 'model_request': job.waiting_for = 'model'
                elif phase == 'tool_call': job.waiting_for = 'tool'
                elif phase == 'waiting_for_children': job.waiting_for = 'children'
                elif phase == 'child_results_ready': job.waiting_for = None
                elif phase == 'work_evidence' and event.get('receipt',{}).get('kind') == 'ci':
                    job.waiting_for = 'ci' if event['receipt'].get('status') == 'observed' else None
            job.activity_seq += 1
            job.activity = deque(_bounded_activity(
                [*job.activity, {'seq': job.activity_seq, 'message': message}],
                _activity_budget()), maxlen=64)
            if event.get('agent_session_id') == job.session_id and (receipt := evidence_event(message)):
                self.store.record_evidence(job.session_id, receipt)

    def _execute(self, job: Job):
        # Each child owns its observer; parent clients read only their authorized
        # Task's bounded activity through the existing A2A polling transport.
        tracer = getattr(self, 'tracer', None)
        meta = job.config.get('_ax_delegation', {})
        with (tracer.session(job.session_id, job.config['_ax_role'], job.config,
                parent_session_id=meta.get('parent_session_id')) if tracer else nullcontext()) as span:
            def record(message):
                if span:
                    span.event(message)
                self._record_progress(job, message)
            if meta.get('durable'):
                self.graph.start(job.run, job.session_id, job.config['_ax_role'],
                                 meta['parent_session_id'], meta.get('depends_on', ()))
            try:
                with observe_progress(record):
                    self._execute_observed(job)
            finally:
                self.graph.wait(job.session_id, None)
            if span:
                span.result({'outcome': meta.get('outcome', {'status': 'failed'})})

    def _execute_observed(self, job: Job):
        answer, issue, failure = None, None, None
        workflow = None
        state = "TASK_STATE_FAILED"
        intervention_ids = []
        artifacts_saved = True
        stage = "worker_startup"
        try:
            if job.run.persistent and not job.config.get('_ax_harness2_probe'):
                self._wait_dependencies(job)
                self._wait_for_capacity(job)
            self._startup_remaining(job)
            self._save(job, "TASK_STATE_WORKING")
            runner = self.runners[job.config['agent']]
            policy = None if job.config.get('_ax_harness2_probe') else role_policy(job.config)
            workflow = WorkflowRun(policy, job.task) if policy else None
            if workflow:
                workflow.deadline = min(workflow.deadline, job.deadline)
                job.deadline = workflow.deadline
                job.config['_workflow_coordinator'] = True
                job.config['timeout_seconds'] = policy['turn_seconds']
            if job.chat is None:
                try:
                    job.chat = runner.start_chat(job.session_id, job.config,
                        deadline=time.monotonic()+self._startup_remaining(job), cancel_event=job.canceled)
                except (TimeoutError, subprocess.TimeoutExpired, AgentRunError):
                    self._startup_remaining(job)
                    raise
            stage = "worker_message"
            # Adapters without checkpoint support retain their one-turn contract.
            if not hasattr(job.chat, 'get_checkpoint'):
                workflow = None
            job.workflow = workflow
            result = run_child(self, job, workflow, intervention_ids)
            answer = result['answer']
            outcome = result.get('outcome', {'status': 'completed', 'reason': 'answer_returned'})
            if not isinstance(outcome, dict) or outcome.get('status') not in {'completed', 'partial', 'blocked', 'failed'}:
                raise AgentRunError('worker returned an invalid task outcome')
            job.config['_ax_delegation']['outcome'] = outcome
            job.config['_ax_delegation']['outcomeRecordedAt'] = datetime.now(timezone.utc).isoformat()
            if outcome.get('artifacts'):
                artifacts_saved = False
                try:
                    validate_artifacts(outcome['artifacts'])
                except ValueError:
                    outcome.pop('artifacts')
                    raise
                self._save(job, 'TASK_STATE_WORKING')
                artifacts_saved = True
            self._remaining(job)
            state = "TASK_STATE_COMPLETED"
        except DependencyBlocked as exc:
            state, answer = 'TASK_STATE_COMPLETED',str(exc)
            job.config['_ax_delegation']['outcome'] = {'status':'blocked','reason':'dependency_not_completed',
                'evidence':[],'errors':[str(exc)],'remaining_work':['Resolve the dependency before submitting replacement work']}
            job.config['_ax_delegation']['outcomeRecordedAt'] = datetime.now(timezone.utc).isoformat()
        except VerificationBudgetExhausted:
            state = 'TASK_STATE_COMPLETED'
            answer = 'Initial implementation window ended before worker execution; verification time remains reserved.'
            prior = job.config['_ax_delegation'].get('outcome') or (
                job.chat.get_checkpoint().get('outcome', {})
                if job.chat and hasattr(job.chat, 'get_checkpoint') else {})
            next_step = 'Obtain a review or QA assessment of available artifacts before requesting corrective implementation'
            remaining = list(prior.get('remaining_work', []))
            if next_step not in remaining:
                remaining.append(next_step)
            job.config['_ax_delegation']['outcome'] = {**prior, 'status': 'partial', 'reason': 'verification_reserve',
                'evidence': prior.get('evidence', []), 'errors': prior.get('errors', []), 'remaining_work': remaining}
            job.config['_ax_delegation']['outcomeRecordedAt'] = datetime.now(timezone.utc).isoformat()
        except WorkerCapacityTimeout as exc:
            issue, failure = _worker_failure(exc, stage)
            state, answer = 'TASK_STATE_COMPLETED', issue
            job.config['_ax_delegation']['outcome'] = {'status': 'blocked',
                'reason': failure['code'], 'evidence': [], 'errors': [issue],
                'remaining_work': ['Wait for worker capacity or release a retained session before retrying']}
            job.config['_ax_delegation']['outcomeRecordedAt'] = datetime.now(timezone.utc).isoformat()
        except TimeoutError:
            state, issue = "TASK_STATE_CANCELED", "delegation canceled or deadline exceeded"
        except Exception as exc:
            issue, failure = _worker_failure(exc, stage)
            if failure['code'] == 'mcp_catalog_mismatch' and not job.config.get('_ax_harness2_probe'):
                with self.lock:
                    key = self._catalog_key(job.config['_ax_role'], job.config)
                    job.run.metadata.setdefault('catalog_failures', {})[key] = job.session_id
            if not artifacts_saved:
                state = 'TASK_STATE_COMPLETED'
                outcome = job.config['_ax_delegation']['outcome']
                outcome.update(status='partial', reason='artifact_persistence_failed')
                outcome['errors'] = [*outcome.get('errors', []), 'Artifact persistence failed; sandbox retained']
                outcome['remaining_work'] = [*outcome.get('remaining_work', []), 'Persist and verify the artifacts before completing']
        finally:
            try:
                resumable = (job.chat is not None and not self.closed and state == 'TASK_STATE_COMPLETED' and
                    not job.config.get('_ax_harness2_probe') and
                    job.config['_ax_delegation'].get('outcome', {}).get('status') in {'partial', 'blocked', 'failed'}
                    and not job.canceled.is_set() and not job.run.canceled.is_set())
                if job.chat:
                    if resumable:
                        if hasattr(job.chat, 'awaiting_user_input'):
                            job.chat.awaiting_user_input = (
                                job.config['_ax_delegation']['outcome'].get('reason') in INPUT_REASONS)
                        job.chat.after_turn()
                    else:
                        job.chat.close()
                if job.canceled.is_set() or job.run.canceled.is_set():
                    state, answer, issue = "TASK_STATE_CANCELED", None, "delegation canceled"
                    resumable = False
                    if job.chat:
                        job.chat.close()
                emit_progress('completed' if state == 'TASK_STATE_COMPLETED' else 'failed')
                job.config['_ax_delegation']['resumable'] = resumable
                if state != 'TASK_STATE_COMPLETED':
                    prior = job.config['_ax_delegation'].get('outcome') or (
                        (workflow.meta.get('outcome') or {}) if workflow else {})
                    outcome = {**prior, 'status': 'failed', 'reason': issue}
                    if prior:
                        outcome['errors'] = [*prior.get('errors', []), issue]
                        outcome['remaining_work'] = [*prior.get('remaining_work', []),
                            'Partial work may have persisted; reconcile it before repeating external actions']
                        last_answer = next((item['content'] for item in reversed(job.messages)
                                            if item['role'] == 'assistant'), '')
                        limit = RUNTIME['limits']['tool_output_chars'] // 2
                        outcome['last_partial_answer'] = last_answer[:limit]
                        outcome['last_partial_answer_truncated'] = len(last_answer) > limit
                    job.config['_ax_delegation']['outcome'] = outcome
                    job.config['_ax_delegation']['outcomeRecordedAt'] = datetime.now(timezone.utc).isoformat()
                self._cancel_children(job.session_id)
                self._release_admission(job)
                with self.lock:
                    if resumable and not job.chat.closed and not job.canceled.is_set() and not job.run.canceled.is_set():
                        self.retained[job.session_id] = (job.chat, time.monotonic())
                    else:
                        self.revoke(job.session_id)
                    self._save(job, state, answer if state == "TASK_STATE_COMPLETED" else None,
                               issue, failure)
                    if job.run.persistent and not job.config.get('_ax_harness2_probe'):
                        job.run.remember_suites(job)
                        self._record_child_block(job.run.metadata, job.session_id, job.config)
                        if (failure or {}).get('code') == 'mcp_discovery_failed':
                            saved = self.store.get(job.session_id)
                            self._record_discovery_outcome(job.run.metadata, saved)
                        else:
                            key = self._catalog_key(job.config['_ax_role'], job.config)
                            job.run.metadata.get('discoveryStreaks', {}).pop(key, None)
                    if job.config['_ax_delegation']['state'] == 'TASK_STATE_COMPLETED':
                        self.store.acknowledge_interventions(job.session_id,
                            intervention_ids)
                    self.jobs.pop(job.session_id, None)
            finally:
                self._release_admission(job)
                with self.lock:
                    if self.jobs.get(job.session_id) is job:
                        self.jobs.pop(job.session_id)

    @staticmethod
    def _record_child_block(metadata, session_id, config):
        outcome = config['_ax_delegation'].get('outcome') or {}
        reason = outcome.get('reason')
        if reason == 'user_input_required' and outcome.get('questions'):
            metadata.setdefault('childQuestions', {})[session_id] = [
                {**item, 'requester': session_id, 'role': config['_ax_role']} for item in outcome['questions']]
        if reason == 'provider_dns_unavailable':
            metadata['providerDnsBlock'] = session_id
        if reason in {'publication_approval_required', 'publication_uncertain'}:
            metadata['publicationBlock'] = {'session': session_id, 'reason': reason}

    def _restore_discovery_streaks(self, run):
        """Include children that finished after the root's last durable checkpoint."""
        children = []
        for saved in self.store.list_chats():
            config = saved.get('roleConfig') or {}
            meta = config.get('_ax_delegation', {})
            if (not config.get('_ax_harness2_probe') and meta.get('root_session_id') == run.root_id
                    and meta.get('run_id') == run.metadata['run_id'] and meta.get('state') not in ACTIVE):
                children.append(saved)
        # Replay in order, even if the root already saved the first failure.
        if children:
            run.metadata.pop('discoveryStreaks', None)
        for saved in sorted(children, key=lambda row:
                row['roleConfig']['_ax_delegation'].get('outcomeRecordedAt') or row['updatedAt']):
            self._record_child_block(run.metadata, saved['sessionId'], saved['roleConfig'])
            self._record_discovery_outcome(run.metadata, saved)

    def _record_discovery_outcome(self, metadata, saved):
        if not saved or 'discoveryBlock' in metadata:
            return
        config = saved['roleConfig']
        meta = config['_ax_delegation']
        role, session = saved['role'], saved['sessionId']
        key = self._catalog_key(role, config)
        streaks = metadata.setdefault('discoveryStreaks', {})
        match = re.fullmatch(r'MCP server ([A-Za-z0-9_-]+) (?:failed|timed out) during discovery',
                             meta.get('error') or '')
        if (meta.get('failure') or {}).get('code') != 'mcp_discovery_failed' or not match:
            streaks.pop(key, None)
            return
        server = match[1]
        evidence = pr_progress_keys(config.get('_work_evidence', []))
        checkpoint = (meta.get('workflow') or {}).get('checkpoint') or {}
        evidence.update(checkpoint.get('pr_observations', []))
        if checkpoint.get('pr_tree'):
            evidence.add(checkpoint['pr_tree'])
        prior = streaks.get(key, {})
        if (prior.get('server') == server and prior['session'] != session
                and not evidence.difference(prior['evidence'])):
            metadata['discoveryBlock'] = {'server': server, 'role': role, 'sessions': [prior['session'], session]}
        streaks[key] = {'session': session, 'server': server, 'evidence': sorted(evidence)}

    def _wait_for_capacity(self, job):
        # Never acquire the delegation lock while holding the lane condition.
        self.graph.wait(job.session_id, None)
        while True:
            try:
                remaining = self._startup_remaining(job)
            except TimeoutError:
                if job.waiting_for != 'capacity' or job.canceled.is_set() or job.run.canceled.is_set():
                    raise
                raise WorkerCapacityTimeout('Reserved worker capacity deadline exceeded') from None
            with job.run.lane_condition:
                if self._can_start(job):
                    job.run.admitted[job.session_id] = job
                    job.waiting_for = None
                    self.graph.wait(job.session_id, None)
                    return
                if job.waiting_for != 'capacity':
                    job.waiting_for = 'capacity'
                    self.graph.wait(job.session_id, 'capacity')
                job.run.lane_condition.wait(min(.1, remaining))

    def _can_start(self, job):
        if job.run.pool is None:
            return True
        depth=len(job.config['_ax_delegation']['lineage'])
        depth_limit=min(self.policy['max_depth']+1,job.run.reserved_slots+1)
        if depth>depth_limit:
            raise WorkerCapacityTimeout('Reserved capacity cannot support this nesting depth; no worker started')
        return self._resize_reservation(job.run,[*job.run.admitted.values(),job])

    def _resize_reservation(self, run, jobs):
        names={getattr(item.chat,'container_name',f'popot-chat-{item.session_id}') for item in jobs}
        retained=run.pool.reserved_workers(run.reservation)-names
        depth_limit=min(self.policy['max_depth']+1,run.reserved_slots+1)
        deepest=max((len(item.config['_ax_delegation']['lineage']) for item in jobs),default=1)
        # Keep a complete path to a leaf available, even while ancestors wait.
        future=max(0,depth_limit-deepest) if any(item.config.get('allowed_roles')
            for item in jobs if len(item.config['_ax_delegation']['lineage']) == deepest) else 0
        required=max(run.reserved_slots,len(jobs)+future)+len(retained)
        return run.pool.resize_reservation(run.reservation,required)

    def _release_admission(self, job):
        run=job.run
        with run.lane_condition:
            if run.admitted.get(job.session_id) is job:
                run.admitted.pop(job.session_id)
                if run.pool is not None:
                    try:
                        self._resize_reservation(run,list(run.admitted.values()))
                    except AgentRunError:
                        if not run.pool.closed:
                            raise
            run.lane_condition.notify_all()

    @staticmethod
    def _dependency_exports(job, reports, exports):
        # Keep payloads out of persisted assignments and model prompts.
        target = job.config['_ax_delegation'].get('revision')
        for report, artifacts in zip(reports, exports):
            if not artifacts:
                continue
            if target and target != report['outcome'].get('revision'):
                report['artifacts_unavailable'] = 'Dependency revision does not match assignment'
                continue
            files = [a for a in validate_artifacts(artifacts)
                     if a['name'] not in {REVIEW_REPOSITORY_BUNDLE, REVIEW_REPOSITORY_JSON}]
            if files:
                job.dependency_artifacts[report['sessionId']] = files
                report['artifacts'] = [{k:v for k,v in a.items() if k != 'content'} for a in files]
        # Apply the normal combined budget even when producers use the same filename.
        validate_artifacts([{**item, 'name': str(i)} for i, item in enumerate(
            item for files in job.dependency_artifacts.values() for item in files)])

    def _wait_dependencies(self, job):
        ids=job.config['_ax_delegation'].get('depends_on',[])
        if not ids:return
        job.waiting_for='dependencies'
        self.graph.wait(job.session_id, 'dependencies')
        while True:
            self._startup_remaining(job)
            reports=[]
            exports=[]
            suites=[]
            with self.lock:
                for sid in ids:
                    saved=self.store.get(sid)
                    meta=(saved.get('roleConfig') or {}).get('_ax_delegation',{}) if saved else {}
                    if meta.get('state') in ACTIVE:
                        if sid not in self.jobs:
                            raise DependencyBlocked('Dependency execution is uncertain after restart: '+sid)
                        continue
                    if meta.get('outcome',{}).get('status')!='completed':
                        raise DependencyBlocked('Dependency did not complete successfully: '+sid)
                    outcome=meta.get('outcome',{})
                    exports.append(outcome.get('artifacts', []))
                    suites.extend(r for r in _revision_observations(saved)
                                  if r.get('suiteKey') and r.get('tool') == 'run_checks'
                                  and r.get('revision') == outcome.get('revision'))
                    reports.append({'sessionId':sid,'role':saved['role'],
                        'answer':meta.get('answer','')[:2000],
                        'outcome':{**{k:v for k,v in outcome.items() if k in {'status','reason','revision'}},
                            'evidence':[text[:400] for text in outcome.get('evidence',[])[:4] if isinstance(text,str)],
                            'checks':outcome.get('checks',[])[:4]}})
            if len(reports)==len(ids):
                try:
                    self._dependency_exports(job, reports, exports)
                except ValueError as exc:
                    raise DependencyBlocked('Dependency export failed: ' + str(exc)) from exc
                job.dependency_checks = sorted(suites, key=lambda r:r['observedAt'])[-4:]
                job.config['_ax_delegation']['dependency_results']=reports
                job.waiting_for=None
                return
            remaining = self._startup_remaining(job)
            with job.run.lane_condition:
                job.run.lane_condition.wait(min(.1, remaining))

    def _task(self, saved: dict) -> dict:
        meta = saved["roleConfig"]["_ax_delegation"]
        task = {"id": saved["sessionId"], "contextId": meta["root_session_id"],
                "status": {"state": meta["state"], "timestamp": saved["updatedAt"]},
                "metadata": {"sessionId": saved["sessionId"], "role": saved["role"],
                             "parentSessionId": meta["parent_session_id"]}}
        task['metadata']['durable'] = meta.get('durable', False)
        if meta.get('pr_assessment'):
            task['metadata']['stage'] = 'pr_readiness'
        elif meta.get('consultation'):
            task['metadata']['stage'] = 'consultation'
        task['metadata']['observations'] = _revision_observations(saved)
        if meta.get('outcomeRecordedAt'):
            task['metadata']['reportedAt'] = meta['outcomeRecordedAt']
        if meta.get('outcome'):
            task['metadata']['outcome'] = meta['outcome']
        activity = meta.get('activity', [])
        with self.lock:
            job = self.jobs.get(saved['sessionId'])
            retained = self.retained.get(saved['sessionId'])
            task['metadata']['resumable'] = bool(meta.get('resumable') and retained and not retained[0].closed)
        if job:
            with job.lock:
                activity = list(job.activity)
        if meta.get("error"):
            task["status"]["message"] = {"messageId": saved["sessionId"] + "-error",
                "role": "ROLE_AGENT", "parts": [{"text": meta["error"]}]}
        if meta.get("failure"):
            task["metadata"]["failure"] = meta["failure"]
        if meta["state"] == "TASK_STATE_COMPLETED":
            task["artifacts"] = [{"artifactId": saved["sessionId"] + "-answer", "name": "answer",
                                  "parts": [{"text": meta["answer"]}]}]
        # Result/status takes precedence, including for old persisted Tasks whose
        # progress predates these limits. The transport's extra 4096 bytes remain
        # reserved for the SDK envelope and protobuf metadata number formatting.
        budget = min(_activity_budget(), max(0,
            RUNTIME['limits']['history_bytes'] - _json_bytes(task) - 64))
        activity = _bounded_activity(activity, budget)
        if activity:
            task['metadata']['activity'] = activity
        return task

    def close(self):
        with self.lock:
            self.closed = True
            jobs = list(self.jobs.values())
            retained = list(self.retained.values())
            self.retained.clear()
        for chat, _ in retained:
            chat.close()
        for job in jobs:
            self._cancel_run(job.run)
        for job in jobs:
            if job.thread:
                job.thread.join(timeout=5)
        with self.lock:
            self.grants.clear()
            self.tokens.clear()
        self.graph.close()


def start_a2a_server(service: DelegationService, host: str, port: int):
    from .a2a_sdk import A2AServer
    return A2AServer(service, host, port)
