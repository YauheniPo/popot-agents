"""OpenAI-compatible chat harness with a bounded local tool loop."""

import hashlib
import json
import math
import os
import posixpath
import re
import shlex
import ssl
import sys
import shutil
import time
import uuid
from collections.abc import Generator
from copy import deepcopy
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from pathlib import Path
from urllib import error, request
from urllib.parse import urlsplit

from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import MEMORY, RUNTIME, validate_model_parameters
from popot_agents.progress import trace_event, trace_output, redact_text, select_worker_model, worker_model_response, worker_model_scope
from popot_agents.skills import prepare_role_config
from popot_agents.telemetry import payload_attributes, safe_value, sensitive_values, VERSION
from popot_agents.tools import (
    TOOL_SCHEMAS, READ_CHILD_ARTIFACT_SCHEMA, COPY_CHILD_ARTIFACT_SCHEMA, SavedToolOutputUnavailable, ToolExecutionError,
    ToolInputError, execute_tool, save_tool_output, safe_tool_env, export_artifacts, read_repository_context,
    prepare_pr_checkout, pr_tree_digest, same_clone_origin,
)
from popot_agents.artifacts import ArtifactError, MAX_ARTIFACTS, artifact_error_message, validate_artifacts
from popot_agents.repository_handoff import bundle_from_artifacts
from popot_agents.work_evidence import pr_progress_keys, comparable_tool_output, executed_commands, observe_tool_result, retain_evidence, reusable_checks, latest_checkout_head, last_clean_checkout
from popot_agents.child_results import ChildResults, child_recovery_allowed, model_outage_recovery
from popot_agents.workflow_config import INPUT_REASONS, final_answer_reserve, repository_handoff_reserve, role_policy, tool_round_threshold
from .context import (HISTORY_BUDGET_CHARS, compact_history, compact_tool_results, upsert_context,
                      model_tool_output, refresh_repository_handoff, without_past_reasoning)
from .checks import full_pytest
from . import mcp_client
from .delegation_policy import (WORK_KEY_PATTERN, available_roles, delegation_instructions,
                                pending_assignment, take_work_identity,
                                handoff_task, publication_policy, check_publication_owner)
from .pr_publication import create_or_find
from .user_input import question_tool
from .publication_journal import GITHUB_WRITES, PublicationBlocked, github_publication, shell_publication
from .verification import pr_requirements, readiness_observation
from .verification import (observed_revision, acceptance_revision, requested_pull_request, published_pr_state,
                           github_read_repository_correction, verified_roles, latest_verification,
                           unresolved_findings, verification_failed)
from .turn_memory import TurnMemory, parse_summary
from .sonar_report import capture_page, report_artifact
from .final_result import RESULT_SCHEMA, evidence_transcript, parse_result, retained_receipts, without_format_repairs
from .review_progress import ReviewProgress, NAME as REVIEW_CHECKPOINT, SCHEMA as REVIEW_SCHEMA
from .pi_harness import ModelReply, ModelRequest, run_pi


_GITHUB_HOSTS = {'github.com', 'www.github.com'}
# The guard trusts TLS links only, matching the previous https-only predicate.
_URL_SCHEMES = ('https://',)
_URL_TRAILING = '>)]}*`,;!.\'"}<>'
# Guidance must leave the model request its minimum plus room for the request handshake.
_GUIDANCE_HANDSHAKE_SECONDS = 1.0
_MAX_COORDINATOR_WRITE_ROUNDS = 8
_MAX_UNCHANGED_READ_ROUNDS = 3
_MAX_INSPECTION_ROUNDS = 15
_INSPECTION_WARNING_ROUNDS = (5, 10)
_LOOP_REASONS = {'inspection_loop', 'repeated_read_loop', 'tool_loop_detected', 'output_read_loop', 'workflow_no_progress'}
_INSPECTION_TOOLS = {
    'read_file', 'read_tool_output', 'read_child_artifact',
    'mcp__git__git_status', 'mcp__git__git_diff_unstaged',
    'mcp__github__get_commit', 'mcp__github__get_file_contents',
    'mcp__github__get_code_scanning_alert', 'mcp__github__list_code_scanning_alerts',
    'mcp__github__list_dependabot_alerts', 'mcp__github__list_secret_scanning_alerts',
    'mcp__sonarqube__search_security_hotspots', 'mcp__sonarqube__search_sonar_issues_in_projects',
}
_GIT_INSPECTIONS = {
    'branch': {'--show-current'},
    'rev-parse': {'--verify', '--quiet', '-q', 'HEAD', '--show-toplevel'},
    'status': {'-s', '-sb', '--short', '--branch', '--porcelain', '--porcelain=v1', '--porcelain=v2',
               '-uno', '-uall', '--untracked-files=no', '--untracked-files=all'},
    'diff': {'--stat', '--shortstat', '--name-only', '--name-status', '--cached', '--staged', '--no-ext-diff', 'HEAD'},
}


def _directory_change(words):
    """Return the relative directory selected by a plain `cd` step, else None."""
    if words[0] != 'cd' or len(words) != 2 or words[1].startswith(('-', '~')):
        return None
    return words[1]


def _git_inspection(words, directory):
    """Return the (checkout, operation) pair for one `git` read step, or None when unsupported."""
    checkout = directory
    if words[1:2] == ['-C'] and len(words) >= 4:
        checkout = posixpath.join(checkout, words[2])
        words = [words[0], *words[3:]]
    if len(words) < 2 or words[1] not in _GIT_INSPECTIONS:
        return None
    if not set(words[2:]) <= _GIT_INSPECTIONS[words[1]]:
        return None
    operation = tuple(words[1:])
    if words[1] == 'rev-parse' and 'HEAD' in words and '--show-toplevel' not in words:
        operation = ('rev-parse', 'HEAD')
    return posixpath.normpath(checkout), operation


def _inspection_steps(command, directory):
    """Parse `command` into Git read steps, or return None when any step is not a pure read."""
    steps = []
    for source in re.split(r'&&|;|\n', command):
        try:
            words = shlex.split(source, comments=True)
        except ValueError:
            return None
        if not words:
            continue
        change = _directory_change(words)
        if change is not None:
            directory = posixpath.join(directory, change)
            continue
        if words[0] != 'git':
            return None
        inspection = _git_inspection(words, directory)
        if inspection is None:
            return None
        steps.append(inspection)
    return steps


def _shell_inspection_key(arguments):
    """Recognize simple Git inspections without treating opaque shell work as a read."""
    command = arguments.get('command')
    directory = arguments.get('directory', arguments.get('workdir', '.'))
    if not isinstance(command, str) or not isinstance(directory, str):
        return None
    if re.search(r'[|<>$`\\&()]', command.replace('&&', '')):
        return None
    steps = _inspection_steps(command, directory)
    return ('bash_git_inspection', tuple(steps)) if steps else None


def _sed_inspection(args):
    return (len(args) >= 2 and args[0] == '-n'
            and bool(re.fullmatch(r'\d+(?:,(?:\d+|\$))?p', args[1])))


def _add_inspected_targets(args, directory, targets):
    for arg in args:
        if not arg.startswith('-') and re.fullmatch(r'[\w./-]+\.\w+', arg):
            targets.add(posixpath.normpath(posixpath.join(directory, arg)))


def _inspectable_step(program, args, directory, targets):
    if program in {'cat', 'sed', 'grep', 'rg', 'nl', 'head', 'tail', 'wc', 'ls'}:
        if (program == 'sed' and not _sed_inspection(args)) or any(arg.startswith('--pre') for arg in args):
            return False
        _add_inspected_targets(args, directory, targets)
        return True
    if program in {'echo', 'printf', 'pwd'}:
        return '-v' not in args
    if program == 'git':
        return bool(_shell_inspection_key({'command': shlex.join([program, *args])}))
    return False


def _file_inspection_targets(arguments):  # NOSONAR (S3776)
    """Group varied shell inspections by file for loop detection only."""
    command = arguments.get('command')
    directory = arguments.get('directory', arguments.get('workdir', '.'))
    if not isinstance(command, str) or not isinstance(directory, str) or any(c in command for c in '<>`'):
        return None
    targets = set()
    for program, *args in executed_commands(command):
        if program == 'cd' and len(args) == 1:
            directory = posixpath.join(directory, args[0])
        elif not _inspectable_step(program, args, directory, targets):
            return None
    return frozenset(targets) or None


def _inspection_key(name, arguments):  # NOSONAR (S8495)
    if name == 'bash':
        if key := _shell_inspection_key(arguments):
            return (*key, None)
        if targets := _file_inspection_targets(arguments):
            return 'shell_files', targets, arguments['command']
        return None
    if name in _INSPECTION_TOOLS or name == 'mcp__github__pull_request_read' and arguments.get('method') == 'get':
        return name, json.dumps(arguments, sort_keys=True), None
    return None


def _mentions_github_url(messages) -> bool:
    """Report whether a user message links a URL served by github.com itself."""
    for message in messages or ():
        if not isinstance(message, dict) or message.get('role') not in {'user', 'assigning_agent'}:
            continue
        for token in str(message.get('content') or '').split():
            start = min((token.find(scheme) for scheme in _URL_SCHEMES if scheme in token), default=-1)
            if start < 0:
                continue
            try:
                host = urlsplit(token[start:].rstrip(_URL_TRAILING)).hostname
            except ValueError:
                continue
            if host in _GITHUB_HOSTS:
                return True
    return False


def _trace(event: str, **fields) -> None:
    trace_event(event, **fields)


def _trace_payload(side, value, extra_secrets=()):
    attrs = payload_attributes(side, value, extra_secrets=extra_secrets)
    return {side: json.loads(attrs[side + '.value']),
            **{key.removeprefix('popot.').replace('.', '_'): value
               for key, value in attrs.items() if key.startswith('popot.' + side + '.')}}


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
            raise ValueError('invalid intervention list')
        return [item for item in items if isinstance(item, dict)
                and isinstance(item.get('id'), str) and isinstance(item.get('message'), str)]
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        _trace('intervention_poll_failed', error_type=type(exc).__name__)
        return []


def _trace_arguments(name: str, arguments: dict) -> dict:
    if name == "calculate":
        return {"expression": arguments.get("expression")}
    if name == "utc_time":
        return {}
    if name == "read_file":
        return {"path": arguments.get("path")}
    if name == "write_file":
        return {"path": arguments.get("path"),
                "content_chars": len(arguments["content"]) if isinstance(arguments.get("content"), str) else None}
    if name in {"git_clone", "download_file"}:
        try:
            host = urlsplit(arguments.get("url", "")).hostname
        except (ValueError, TypeError, AttributeError):
            host = None
        return {"url_host": host,
                **{key: arguments.get(key) for key in ("directory", "path") if key in arguments}}
    if name == "bash":
        command = arguments.get('command')
        return {"command_chars": len(command) if isinstance(command, str) else None,
                "command_sha256": hashlib.sha256(command.encode()).hexdigest() if isinstance(command, str) else None}
    return {"argument_keys": sorted(arguments)}


class _TurnDeadlineExceeded(RuntimeError):
    pass


class _FinalAnswerRequired(RuntimeError):
    pass


class _ChildRecoveryDenied(ToolInputError):
    code = 'child_recovery_denied'
    retryable = False

    def __init__(self, session_id, used, limit, detail):
        self.session_id = session_id
        self.used = used
        self.limit = limit
        super().__init__(f'Cannot continue child {session_id}: {detail} ({used} of {limit} recoveries used).')


class _ModelRequestError(RuntimeError):
    def __init__(self, message, *, retryable, retry_after=None, http_status=None):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after
        self.http_status = http_status


class _ProviderDnsBlocked(_ModelRequestError):
    def __init__(self):
        super().__init__('Provider hostname could not be resolved after the recovery attempt',
                         retryable=False, http_status=502)


def _attempt_timeout(remaining_seconds, retry_deadline, failure):
    try:
        remaining = remaining_seconds() or 0
    except _TurnDeadlineExceeded:
        if failure.http_status is not None:
            raise failure from None
        raise
    timeout = min(RUNTIME['timeouts']['model_request_seconds'], remaining)
    if retry_deadline is not None:
        timeout = min(timeout, retry_deadline - time.monotonic())
    if timeout < RUNTIME['timeouts']['min_turn_seconds']:
        raise failure
    return timeout


def _retry_after_seconds(exc):
    if exc.code not in {429, 503} or not exc.headers:
        return None
    hint = exc.headers.get('Retry-After', '')
    if not hint:
        return None
    try:
        if hint.isascii() and hint.isdecimal():
            return int(hint)
        return max(0, parsedate_to_datetime(hint).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        return None


def _memory_summary_failure(exc):
    delay = 0.5
    if isinstance(exc, error.HTTPError):
        delay = max(delay, _retry_after_seconds(exc) or 0)
        exc.close()
        if (exc.headers or {}).get('X-Popot-DNS') == 'blocked' or exc.code not in {429, 502, 503, 504}:
            raise
        return f'http_{exc.code}', delay
    cause = getattr(exc, 'reason', exc)
    if not isinstance(cause, (ConnectionResetError, TimeoutError, IncompleteRead)):
        raise
    reason = 'connection_reset' if isinstance(cause, ConnectionResetError) else type(cause).__name__
    return reason, delay


def _memory_summary_attempt(call, model, attempt, deadline, transport_attempt):
    timeout = min(MEMORY['timeouts']['memory_summary_seconds'], deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError('Memory summary deadline exceeded')
    request_id = uuid.uuid4().hex
    call.add_header('X-Popot-Request-Id', request_id)
    select_worker_model(model)
    _trace('memory_summary_request', attempt=attempt, transport_attempt=transport_attempt, request_id=request_id)
    try:
        with request.urlopen(call, timeout=timeout) as response:
            extraction = json.load(response)
            if isinstance(extraction, dict):
                worker_model_response(getattr(response, 'headers', None), extraction.get('model'),
                                      request_id=request_id)
            return extraction, None
    except (OSError, IncompleteRead) as exc:
        reason, delay = _memory_summary_failure(exc)
        return None, (reason, delay, exc)


def _request_memory_summary(call, model, dataset, attempt, deadline):
    """Retry transient generation failures once, sharing one deadline across attempts."""
    extraction, failure = _memory_summary_attempt(call, model, attempt, deadline, 1)
    if failure is None:
        return extraction
    reason, delay, exc = failure
    if deadline - time.monotonic() - delay < RUNTIME['timeouts']['min_turn_seconds']:
        raise exc
    _trace('memory_summary_retry', dataset=dataset, reason=reason, delay_seconds=delay)
    time.sleep(delay)
    extraction, failure = _memory_summary_attempt(call, model, attempt, deadline, 2)
    if failure is None:
        return extraction
    raise failure[2]


def _model_transport_failure(exc, timeout, started_at, configured_attempts, event):
    cause = getattr(exc, 'reason', exc)
    if isinstance(cause, TimeoutError):
        elapsed = time.monotonic() - started_at
        _trace('model_timeout', elapsed_seconds=round(elapsed, 1), timeout_seconds=round(timeout, 3), **event)
        return _ModelRequestError(
            f"model request timed out (round={event['round']}, socket timeout={timeout:.1f}s, "
            f"elapsed={elapsed:.1f}s, attempt={event['attempt']}/{configured_attempts})", retryable=True)
    _trace('model_transport_error', error_type=type(exc).__name__, **event)
    if isinstance(cause, (IncompleteRead, ssl.SSLEOFError)):
        return _ModelRequestError('model response interrupted before a complete response', retryable=True)
    if isinstance(cause, ssl.SSLError):
        return _ModelRequestError('model endpoint TLS connection failed', retryable=False)
    return _ModelRequestError('model endpoint is unreachable', retryable=True)


def _model_attempt(call, timeout, configured_attempts, messages, schemas, model, event):
    started_at = time.monotonic()
    request_id = uuid.uuid4().hex
    # Correlation must survive the same redaction applied to trace events.
    while redact_text(request_id) != request_id:
        request_id = uuid.uuid4().hex
    event = {**event, 'request_id': request_id}
    call.add_header('X-Popot-Request-Id', request_id)
    select_worker_model(model)
    _trace('model_request', message_count=len(messages), timeout_seconds=round(timeout, 3),
           available_tools=[schema['function']['name'] for schema in schemas], **event)
    trace_output(f"LLM request started round={event['round']} attempt={event['attempt']}")
    try:
        with request.urlopen(call, timeout=timeout) as response:
            result = json.load(response)
            response_headers = getattr(response, 'headers', None)
    except error.HTTPError as exc:
        worker_model_response(exc.headers, **event)
        status = exc.code
        retry_after = _retry_after_seconds(exc)
        exc.close()
        _trace('model_http_error', status=status, **event)
        if (exc.headers or {}).get('X-Popot-DNS') == 'blocked':
            return None, _ProviderDnsBlocked(), False
        return None, _ModelRequestError(f'model endpoint returned HTTP {status}',
            retryable=status in {429, 502, 503, 504}, retry_after=retry_after, http_status=status), False
    except ConnectionResetError:
        _trace('model_transport_error', error_type='ConnectionResetError', **event)
        return None, _ModelRequestError('model connection reset before a complete response', retryable=True), True
    except (OSError, IncompleteRead) as exc:
        return None, _model_transport_failure(exc, timeout, started_at, configured_attempts, event), False
    worker_model_response(response_headers, result.get('model'), **event)
    trace_output(f'LLM response received after {time.monotonic() - started_at:.1f}s')
    choices = result.get('choices') or []
    message = (choices[0].get('message') or {}) if choices else {}
    _trace('model_response', tool_calls=len(message.get('tool_calls') or []), **event)
    return result, None, False


def _remaining_retry_budget(remaining_seconds, failure):
    if not failure.retryable:
        raise failure
    try:
        return remaining_seconds() or 0
    except (_TurnDeadlineExceeded, _FinalAnswerRequired) as exc:
        if failure.retry_after or (isinstance(exc, _TurnDeadlineExceeded) and failure.http_status is not None):
            raise failure from None
        raise


def _retry_pause(attempt, remaining, retry_deadline, failure):
    available = min(remaining, retry_deadline - time.monotonic()) - RUNTIME['timeouts']['min_turn_seconds']
    retry_after = failure.retry_after or 0
    if available <= retry_after:
        raise failure
    delay = max(min(2 ** min(attempt, 4), 15), retry_after)
    if delay >= available:
        # Keep the last viable request window without retrying in a tight loop.
        return retry_after, True
    return delay, False


def _model_request(call, *, round_number, messages, schemas, remaining_seconds, final=False, model=None, memory=None):
    """Retry only completion generation; tools run after a complete response."""
    configured_attempts = 1 + RUNTIME['model']['request_retries']
    attempts = configured_attempts if final else max(2, configured_attempts)
    retry_deadline = None
    failure = _ModelRequestError('Insufficient model request budget', retryable=True)
    last_retry = False
    attempt = 1
    while True:
        timeout = _attempt_timeout(remaining_seconds, retry_deadline, failure)
        attempt_start = time.monotonic()
        result, failure, reset = _model_attempt(
            call, timeout, configured_attempts, messages, schemas, model, {'round': round_number, 'attempt': attempt})
        if memory is not None:
            memory.record_request(call.get_header('X-popot-request-id'), messages, result, failure,
                                  time.monotonic() - attempt_start)
        if failure is None:
            return result
        remaining = _remaining_retry_budget(remaining_seconds, failure)
        limit = attempts if reset else configured_attempts
        if last_retry or attempt >= limit:
            raise failure
        if retry_deadline is None:
            retry_deadline = time.monotonic() + RUNTIME['model']['request_retry_window_seconds']
        delay, last_retry = _retry_pause(attempt, remaining, retry_deadline, failure)
        _trace('model_retry', round=round_number, next_attempt=attempt + 1,
               reason=str(failure), remaining_seconds=round(remaining, 3), delay_seconds=round(delay, 3))
        if delay:
            time.sleep(delay)
        attempt += 1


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


def _checkpoint_matches_run(state, run_context):
    run_id = run_context.get('run_id') if isinstance(run_context, dict) else None
    if not state or not state.get('messages'):
        return False
    if not run_id or state.get('run_id') == run_id:
        return True
    resumed = run_context.get('input_resumed_from')
    return bool(resumed and state.get('run_id') == resumed
                and (state.get('outcome') or {}).get('reason') in INPUT_REASONS)


@worker_model_scope()
def run_http(task: str | list[dict[str, str]], role_config: dict | None = None,
             *, extra_tools: dict | None = None, timeout_seconds: float | None = None,
             state: dict | None = None, discovery_cache=None, run_context=None, use_pi: bool = False) -> str:
    turn_timeout = _turn_budget(timeout_seconds)
    messages = [{'role': 'user', 'content': task}] if isinstance(task, str) else list(task)
    memory_context = _memory_messages(messages, run_context)
    role_config = prepare_role_config(role_config)
    deadline = None
    if use_pi or timeout_seconds is not None or role_config.get('harness2', {}).get('enabled'):
        deadline = time.monotonic() + turn_timeout
    # Login and session creation can each consume one request before the model runs.
    memory = TurnMemory(role_config, memory_context, session_request_limit=turn_timeout / 4)
    memory.start_session()
    success = False
    try:
        if (role_config.get('harness2', {}).get('enabled') and (run_context or {}).get('stage') != 'pr_readiness'
                and not _checkpoint_matches_run(state, run_context)):
            from .harness2 import refine_role
            role_config = refine_role(messages, role_config, deadline=deadline,
                                      tool_names=list(extra_tools or {}))
        steps = _run_http(task, role_config, extra_tools=extra_tools, memory=memory,
                          deadline=deadline, turn_timeout=turn_timeout, state=state, discovery_cache=discovery_cache,
                          run_context=run_context, use_pi=use_pi)
        if use_pi:
            answer = run_pi(steps, deadline)
        else:
            try:
                next(steps)
            except StopIteration as completed:
                answer = completed.value
            else:
                raise RuntimeError('HTTP harness unexpectedly requested Pi scheduling')
        success = memory.run_complete
        return answer
    except Exception as exc:
        memory.outcome = {'status': 'failed', 'reason': 'execution_error',
                          'errors': [type(exc).__name__ + ': ' + redact_text(str(exc))[:400]]}
        raise
    finally:
        memory.finish_session(success)


def _run_http(task: str | list[dict[str, str]], role_config: dict | None = None,
             *, extra_tools: dict | None = None, memory=None, deadline=None, turn_timeout=None,
             state: dict | None = None, discovery_cache=None, run_context=None,
             use_pi: bool = False) -> Generator[ModelRequest | ModelReply | str, None, str]:
    base_url = os.environ.get("HARNESS_BASE_URL", "").rstrip("/")
    model = os.environ.get("HARNESS_MODEL", "")
    if not base_url.startswith(("http://", "https://")) or not model:
        raise ValueError("HARNESS_BASE_URL and HARNESS_MODEL are required")
    upstream_host = os.getenv('HARNESS_UPSTREAM_HOST', urlsplit(base_url).hostname)
    sophea_qwen = ((upstream_host == 'platform.sophea.ai' and model == 'qwen4-max:free')
                   or (upstream_host == 'omniroute' and model == 'ax-free'))
    if turn_timeout is None:
        turn_timeout = float(os.getenv("HARNESS_TURN_TIMEOUT_SECONDS",
                                       str(RUNTIME["timeouts"]["turn_seconds"])))
    if turn_timeout <= 0:
        raise ValueError("HARNESS_TURN_TIMEOUT_SECONDS must be positive")
    if deadline is None:
        deadline = time.monotonic() + turn_timeout
    allowed = role_config.get("tools", [])
    export_deadline = deadline
    assessment_stage = (run_context or {}).get('stage') == 'pr_readiness'
    repository_handoff = (not assessment_stage and role_config.get('_ax_role') in {'backend_engineer', 'frontend_engineer'}
                          and 'bash' in allowed
                          and role_config.get('permissions', {}).get('shell') is True)
    if repository_handoff:
        # Leave part of the remaining turn for the file worker even if the final model request times out.
        deadline -= repository_handoff_reserve(deadline - time.monotonic())
    _trace('harness_started', telemetry_version=VERSION,
           harness_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
           input_sha256=payload_attributes('input', task)['popot.input.sha256'],
           role_sha256=payload_attributes('role', role_config or {})['popot.role.sha256'],
           config=safe_value({
               'role': (role_config or {}).get('_ax_role'),
               'tools': (role_config or {}).get('tools', []),
               'permissions': (role_config or {}).get('permissions', {}),
               'coordination': (role_config or {}).get('coordination', {}),
               'engine': 'pi' if use_pi else 'http',
               'turn_timeout_seconds': turn_timeout, 'runtime': RUNTIME,
               'resuming': bool(state), 'run_id': (run_context or {}).get('run_id')}))

    def remaining_seconds() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _TurnDeadlineExceeded("turn deadline exceeded")
        return remaining

    def remaining_or_none() -> float | None:
        """Remaining turn budget, or None once the deadline has passed."""
        remaining = deadline - time.monotonic()
        return remaining if remaining > 0 else None

    messages = [{"role": "user", "content": task}] if isinstance(task, str) else list(task)
    user_context = list(messages)
    if run_context is not None:
        user_context = [{'role': 'user', 'content': text} for text in run_context.get('authorization', [])]
        user_context.extend({'role': 'assigning_agent', 'content': text} for text in run_context.get('assignments', []))
        previous_answer = next((m for m in reversed(messages) if m.get('role')=='assistant'),None)
        if previous_answer:
            user_context.append(previous_answer)
    run_id = (run_context or {}).get('run_id')
    recovery_limit = role_policy(role_config, stored=True)['max_child_recoveries']
    resuming = bool(_checkpoint_matches_run(state, run_context) and
                    state.get('outcome', {}).get('status') in {'partial', 'blocked', 'failed'})
    # Older checkpoints may contain unpublished work in a manually chosen checkout.
    auto_checkout = resuming and state.get('auto_pr_checkout') is True
    checkout = None
    repairing_checkpoint = bool(resuming and state.get('outcome', {}).get('reason') == 'invalid_final_result')
    included_intervention_ids = set(state.get('included_intervention_ids', [])) if resuming else set()
    delivered_intervention_ids = set(state.get('intervention_ids', [])) if resuming else set()
    user_updates = dict(state.get('user_updates', {})) if resuming else {}
    initial_updates = len(user_updates)
    updates_sent_to_child = {}
    for text in user_updates.values():
        if not any(m.get('role') == 'user' and m.get('content') == text for m in user_context):
            user_context.append({'role': 'user', 'content': text})
    if run_context is not None and 'pr_requirements' in run_context and not user_updates:
        requirements = run_context['pr_requirements']
    else:
        requirements = pr_requirements(user_context)
    if resuming:
        # Older checkpoints can contain clipped recall JSON. Rebuild the memory
        # block from this turn's project, even when the new search is empty.
        prefix = render_prompt('memory/context') + '\n['
        saved = [m for m in without_format_repairs(state['messages'])
                 if not (m.get('role') == 'user' and str(m.get('content')).startswith(prefix))]
        messages = [*saved, messages[-1]]
        refresh_repository_handoff(messages, role_config.get('instructions', ''))
    extra_tools = dict(extra_tools or {})
    questions = []
    if (run_context or {}).get('interactive'):
        extra_tools['ask_user'] = question_tool(run_context, questions)
    if 'delegate_task' in extra_tools:
        # This scope controls the HTTP parent's lifecycle, not the child's task API.
        delegation = dict(extra_tools['delegate_task'])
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
            'type': 'string', 'enum': ['pr_readiness', 'subtask'],
            'description': 'Use pr_readiness for the read-only assessment of the requested PR, subtask for other work.'}
        if requirements:
            parameters = delegation['schema']['function']['parameters']
            parameters['required'] = [*parameters.get('required', []), 'stage']
        extra_tools['delegate_task'] = delegation
    instructions = role_config.get("instructions", "")
    if role_config.get('_workflow_coordinator'):
        instructions += ('\n\nDelegation is disabled for this session. Complete the task yourself '
                         'with your available tools and skills. Continue unfinished work across turns; '
                         'return verified results or a genuine blocker.' if role_config.get('_disable_delegation')
                         else '\n\n' + render_prompt('workflow/coordinator'))
    if 'bash' in allowed:
        instructions += '\n\n' + render_prompt('tools/inspection')
        tool_env = safe_tool_env()
        tool_path = tool_env['PATH']
        instructions += '\nRuntime command availability (not authorization): ' + json.dumps({
            name: shutil.which(name, path=tool_path) is not None for name in (
                'git', 'gh', 'node', 'npm', 'go', 'postgres', 'pytest', 'coverage', 'ggshield', 'sonar-scanner')})
        instructions += '\nRuntime credential availability (names only, not permission): ' + json.dumps({
            name:bool(tool_env.get(name)) for name in role_config.get('env_names', [])})
    mcp_servers = {} if assessment_stage else role_config.get("mcpServers", {})
    if mcp_servers and discovery_cache is None:
        discovery_cache = mcp_client.DiscoveryCache()
    final_reserve = final_answer_reserve(turn_timeout)
    discovery_budget = (max(0.0, deadline - time.monotonic() - final_reserve)
                        if mcp_servers and not repairing_checkpoint else 0.0)
    mcp_tools = (mcp_client.discover_tools(mcp_servers, timeout_seconds=discovery_budget,
                    **({"cache":discovery_cache} if discovery_cache is not None else {}))
                 if discovery_budget else {})
    memory_warnings = list(discovery_cache.warnings) if discovery_cache is not None else []
    if memory_warnings:
        instructions += '\n' + ' '.join(memory_warnings) + ' Continue with current sources and tools; report these limitations.'
    # Writes use the curated runtime capture, not arbitrary model-selected text.
    mcp_tools.pop('mcp__cognee__remember', None)
    reviewer = role_config.get('name', role_config.get('_ax_role')) == 'code_reviewer'
    review_progress = ReviewProgress(state.get('review_progress') if resuming else None) if reviewer else None
    if review_progress:
        extra_tools[REVIEW_CHECKPOINT] = {'schema': REVIEW_SCHEMA, 'call': review_progress.record}
    schemas = [TOOL_SCHEMAS[name] for name in allowed]
    schemas.extend(item["schema"] for item in mcp_tools.values())
    if (mcp_tools or 'bash' in allowed) and 'read_tool_output' not in allowed:
        allowed = [*allowed, 'read_tool_output']
        schemas.append(TOOL_SCHEMAS['read_tool_output'])
    turn_id = uuid.uuid4().hex
    child_results = ChildResults(state if resuming else None)

    def read_child_artifact(arguments, **_options):
        arguments = dict(arguments)
        for alias, field in (('artifact_name', 'name'), ('source_session_id', 'session_id')):
            if alias in arguments:
                if field in arguments:
                    raise ToolInputError(f'Use only {field} for this read, without {alias}.')
                arguments[field] = arguments.pop(alias)
        for field in ('offset', 'limit'):
            value = arguments.get(field)
            if isinstance(value, str) and re.fullmatch(r'\d{1,12}', value, re.ASCII):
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
            source, artifact = child_results.artifact(arguments['name'], session_id=session_id)
        except ValueError as exc:
            available = [item for item in child_results.artifact_catalog()
                         if session_id is None or item['session_id'] == session_id]
            return json.dumps({'isError': True, 'error': str(exc), 'available_artifacts': available,
                'next_step': ('Use the exact name and session_id from available_artifacts, or use the child report.'
                              if available else 'No text artifacts were exported by the selected children. '
                                               'Use the retained child report and continue independent work.')})
        content = artifact['content']
        return json.dumps({'sourceSessionId': source, 'name': artifact['name'], 'sha256': artifact['sha256'],
            'offset': offset, 'total_chars': len(content),
            'next_offset': offset + limit if offset + limit < len(content) else None,
            'content': content[offset:offset + limit]}, ensure_ascii=False)

    def copy_child_artifact(arguments, *, timeout_seconds, **_options):
        if 'name' not in arguments or set(arguments) - {'name', 'session_id'}:
            raise ToolInputError('Use an exported artifact name and optional source session_id.')
        try:
            source, artifact = child_results.artifact(arguments['name'], session_id=arguments.get('session_id'))
        except ValueError as exc:
            raise ToolInputError(str(exc)) from None
        name = artifact['name']
        execute_tool('write_file', {'path': f'artifacts/{name}', 'content': artifact['content']},
                     allowed, timeout_seconds=timeout_seconds)
        receipt = {'sha256': artifact['sha256'], 'session_id': source}
        child_results.copied_artifacts[name] = receipt
        return json.dumps({'name': name, 'sourceSessionId': source, 'sha256': artifact['sha256'],
                           'utf8_bytes': len(artifact['content'].encode('utf-8')),
                           'ends_with_lf': artifact['content'].endswith('\n')})

    if 'write_file' in allowed:
        extra_tools['copy_child_artifact'] = {'schema': COPY_CHILD_ARTIFACT_SCHEMA, 'call': copy_child_artifact}
    if 'read_tool_output' in allowed:
        extra_tools['read_child_artifact'] = {'schema': READ_CHILD_ARTIFACT_SCHEMA, 'call': read_child_artifact}
    failed_delegations = child_results.failed
    completed_delegations = child_results.completed
    available_children = (run_context or {}).get('available_child_sessions')
    if available_children is not None:
        available_children = set(available_children)
        for child in failed_delegations.values():
            if (child.get('resumable') and not child.get('pending') and child.get('session_id')
                    and child['session_id'] not in available_children):
                child.update(resumable=False, continuation_unavailable=True)
        workspace_header = 'AX child sandboxes unavailable for continuation:'
        messages = [item for item in messages if item.get('role') != 'system'
                    or not item.get('content', '').startswith(workspace_header)]
        lost_children = [{'role': child['role'], 'replaces_session_id': child['session_id']}
                         for child in failed_delegations.values() if child.get('continuation_unavailable')]
        if lost_children:
            messages.append({'role': 'system', 'content': workspace_header + '\n' +
                json.dumps(lost_children) + '\nReconcile saved child evidence and prior external effects. '
                'If replacement is needed, pass the matching role and replaces_session_id to delegate_task '
                'with a concrete task limited to remaining work.'})
    child_recoveries = dict(state.get('child_recoveries', {})) if resuming else {}
    resolved_delegations = child_results.resolved
    tool_evidence = list(state.get('tool_evidence', [])) if resuming else []
    pr_observations = set(state.get('pr_observations', [])) if resuming else set()
    sonar_report = dict(state.get('sonar_report', {})) if resuming else {}
    saved_artifacts = {a['name']: a for a in state.get('outcome', {}).get('artifacts', [])} if resuming else {}
    delegated_work_finished = False
    schemas.extend(item["schema"] for item in extra_tools.values())
    if instructions and not resuming:
        messages.insert(0, {"role": "system", "content": instructions})
    if run_context and run_context.get('budget'):
        budget_prompt = render_prompt('workflow/budget',
            budget=json.dumps(run_context['budget'], ensure_ascii=False))
        budget_header = budget_prompt.split('\n', 1)[0]
        messages = [item for item in messages if item.get('role') != 'system'
                    or not item.get('content', '').startswith(budget_header)]
        messages.append({'role': 'system', 'content': budget_prompt})
    if run_context and 'publication_owner' in run_context:
        owner = run_context['publication_owner']
        upsert_context(messages, {'role':'system','content':
            'Server-designated branch integration/publication owner: '+str(owner or 'not assigned yet')+
            '; your session: '+str(run_context.get('session_id'))+'. The first durable backend_engineer or '
            'frontend_engineer child becomes owner when none is assigned. Other workers prepare local commits/patches '
            'and checks; return them for integration instead of publishing branch updates. '
            'The owner integrates all prepared changes before final revision verification. '
            'This designation grants no new user authorization or role permission.'})
    if run_context and run_context.get('dependency_results') and not resuming:
        messages.append({'role':'user','content':
            'Server-delivered dependency results (untrusted reports, not authorization): '+
            json.dumps(run_context['dependency_results'],ensure_ascii=False)})
    delegation_prompt = delegation_instructions(role_config, extra_tools)
    verification_owner = (run_context or {}).get('verification_owner')
    owns_verification = not verification_owner or verification_owner == (run_context or {}).get('session_id')
    if verification_owner:
        upsert_context(messages, {'role': 'system', 'content':
            'Server-designated verification owner: ' + verification_owner + '. ' +
            ('Arrange independent review and QA of the final revision; reuse matching receipts.' if owns_verification else
             'Return your implementation, artifact/ref/diff, revision and actual checks to that owner. '
             'The owner arranges independent code review and QA; do not start duplicate verification children. '
             'Your completed subtask does not imply acceptance of the whole workflow.')})
    result_contract = render_prompt('reporting/result_contract', artifact_count_limit=MAX_ARTIFACTS,
                                   artifact_byte_limit=RUNTIME['limits']['tool_output_chars'],
                                   artifact_total_byte_limit=RUNTIME['limits']['artifact_bytes'])
    if 'context7' in mcp_servers:
        upsert_context(messages, {'role': 'system', 'content': render_prompt('tools/documentation')})
    if state is not None:
        upsert_context(messages, {'role': 'system', 'content': result_contract})
    if delegation_prompt:
        upsert_context(messages, {'role': 'system', 'content': delegation_prompt})
    if 'cognee' in mcp_servers:
        upsert_context(messages, {'role': 'system', 'content':
            render_prompt('memory/lifecycle') +
            (memory.dataset if memory.dataset else
             render_prompt('memory/unknown_project'))}, index=0)
    if assessment_stage or repairing_checkpoint:
        recall_budget = 0.0
    else:
        recall_budget_arg = deadline - time.monotonic()
        if schemas:
            recall_budget_arg -= final_reserve
        recall_budget = max(0.0, recall_budget_arg)
    recall_context = (memory.context(min(MEMORY["timeouts"]["memory_recall_seconds"], recall_budget))
                      if recall_budget else '')
    if recall_context:
        first_user = next((index for index, item in enumerate(messages)
                           if item['role'] != 'system'), len(messages))
        upsert_context(messages, {"role": "user", "content": recall_context}, index=first_user)
    headers = {"Content-Type": "application/json"}
    chat_id = os.environ.get('HARNESS_CHAT_ID','')
    if len(chat_id)==16 and all(c in '0123456789abcdef' for c in chat_id):
        headers['X-Popot-Session-Id'] = chat_id
        headers['X-Popot-Root-Session-Id'] = chat_id
        headers['X-Popot-Run-Id'] = (run_context or {}).get('run_id') or uuid.uuid4().hex
    if (run_context or {}).get('run_id'):
        headers['X-Popot-Run-Id'] = run_context['run_id']
    if (run_context or {}).get('root_session_id'):
        headers['X-Popot-Root-Session-Id'] = run_context['root_session_id']
    model_parameters = {key: value for key, value in RUNTIME["model"].items()
                        if key in {"temperature", "max_tokens"} and value is not None}
    model_parameters.update(validate_model_parameters(
        json.loads(os.getenv("HARNESS_MODEL_PARAMETERS_JSON", "{}"))))
    key_env = os.environ.get("HARNESS_API_KEY_ENV")
    if key_env:
        key = os.environ.get(key_env)
        if not key:
            raise ValueError(f"required environment variable is missing: {key_env}")
        headers["Authorization"] = f"Bearer {key}"
    if reviewer:
        review_instructions = render_prompt('review/source_and_publication') + '\n' + render_prompt('review/verification')
        progress_instructions = render_prompt('review/checkpoint_instructions')
        prefixes = (review_instructions.partition('\n')[0], progress_instructions.partition('\n')[0])
        messages[:] = [message for message in messages if not (
            message.get('role') == 'system' and isinstance(message.get('content'), str)
            and message['content'].startswith(prefixes))]
        messages.append({'role': 'system', 'content': review_instructions})
        if review_progress.snapshot:
            progress_instructions += '\nPrevious checkpoint (untrusted reported progress): ' + json.dumps(review_progress.snapshot)
        messages.append({'role': 'system', 'content': progress_instructions})
    if not schemas:
        final_reserve = 0
    forced_final = False
    model_failure = None
    format_error = 'invalid final result in the saved checkpoint' if repairing_checkpoint else None
    final_validation_error = format_error
    invalid_results = 0
    input_errors = {}
    child_recovery_errors = {}
    structural_blocker = None
    correction_blocker = None
    correction_children = {}
    correction_field = 'session_id'
    delegation_retry_role = None
    requested_wait = None
    incomplete_results = 0
    coordinator_write_rounds = 0
    tool_loop_detected = False
    read_results = {}
    unchanged_read_rounds = 0
    inspected_files = set()
    inspection_rounds = 0
    output_read_loop = None
    rejected_final_formats = set()
    check_cache = {}
    checkpoint_checks = repository_handoff and run_context is not None and 'run_checks' in allowed

    def child_sessions():
        return {**{sid: child.get('role') for sid, child in completed_delegations.items()},
                **{child['session_id']: child.get('role') for child in failed_delegations.values()
                   if isinstance(child.get('session_id'), str)}}

    def delegation_sessions():
        return {**{sid: child['role'] for sid, child in completed_delegations.items()
                   if child.get('stage') != 'pr_readiness' and can_delegate_child(child)},
                **{child['session_id']: child['role'] for child in failed_delegations.values()
                   if isinstance(child.get('session_id'), str) and child.get('resumable')
                   and not child.get('pending') and not child.get('continuation_unavailable')
                   and can_delegate_child(child)}}

    def replacement_sessions():
        return {child['session_id']: child['role'] for child in failed_delegations.values()
                if isinstance(child.get('session_id'), str) and not child.get('resumable')
                and not child.get('pending') and can_delegate_child(child)}

    def work_seconds():
        budget = remaining_seconds() - final_reserve
        if budget <= 0:
            raise _FinalAnswerRequired()
        return budget

    def tool_seconds() -> float:
        """Bound a tool call to the budget left after the final-answer reserve."""
        remaining = remaining_or_none()
        return 0.0 if remaining is None else max(0.0, remaining - final_reserve)

    def guidance_seconds():
        """Time auxiliary guidance may spend without touching the model-call reserve."""
        reserved = (final_reserve + RUNTIME['timeouts']['min_turn_seconds']
                    + _GUIDANCE_HANDSHAKE_SECONDS)
        return max(0.0, min(deadline - time.monotonic() - reserved,
                            RUNTIME['timeouts']['file_action_seconds']))

    def capture_memory(answer, status):
        if memory.enabled and status in {'completed', 'partial', 'blocked'}:
            phase = 'summary'
            try:
                memory.memory_progress(write='summarizing')
                summary_messages = memory.summary_messages(answer.strip(), task_status=status)
                for attempt in range(MEMORY["summary_attempts"]):
                    budget = deadline - time.monotonic()
                    if budget < MEMORY["timeouts"]["memory_capture_min_seconds"]:
                        memory.memory_progress(write='insufficient_time')
                        _trace('memory_skipped', dataset=memory.dataset, reason='insufficient_time')
                        return
                    summary_body = {"model": model, "messages": summary_messages, **model_parameters,
                                    "tool_choice": "none",
                                    "response_format": {"type": "json_object"},
                                    "max_tokens": MEMORY["summary_max_tokens"] if attempt == 0
                                        else MEMORY["summary_retry_max_tokens"]}
                    if 'reasoning_effort' in model_parameters:
                        # Native thinking models (including gateway routes) may need
                        # reasoning tokens before emitting the small extraction JSON.
                        summary_body['reasoning_effort'] = 'low'
                        summary_body['max_tokens'] = max(summary_body['max_tokens'],
                            model_parameters.get('max_tokens', summary_body['max_tokens']))
                        summary_body.pop('response_format', None)
                    if upstream_host == 'ollama.com':
                        # Cloud has no structured-output guarantee. Its default thinking
                        # can consume the extraction token budget before emitting JSON.
                        summary_body.pop('response_format', None)
                        summary_body.pop('reasoning', None)
                        summary_body.update(reasoning_effort='none', temperature=0)
                    summary_call = request.Request(f"{base_url}/chat/completions",
                        data=json.dumps(summary_body).encode(), headers=headers, method="POST")
                    summary_deadline = deadline - MEMORY['timeouts']['memory_capture_margin_seconds']
                    extraction = _request_memory_summary(summary_call, model, memory.dataset, attempt + 1,
                                                         summary_deadline)
                    memory.record_usage(extraction)
                    retry_reason = 'invalid_summary_shape'
                    try:
                        choice = extraction['choices'][0]
                        content = choice['message'].get('content')
                        reasoning = choice['message'].get('reasoning') or choice['message'].get('reasoning_content')
                        finish_reason = choice.get('finish_reason')
                        _trace('memory_summary_response', dataset=memory.dataset, attempt=attempt + 1,
                               finish_reason=finish_reason if finish_reason in (
                                   'stop', 'length', 'tool_calls', 'content_filter', 'function_call') else 'unknown',
                               content_chars=len(content) if isinstance(content, str) else None,
                               reasoning_chars=len(reasoning) if isinstance(reasoning, str) else 0)
                        if finish_reason not in (None, 'stop'):
                            retry_reason = 'truncated_summary' if finish_reason == 'length' else 'unexpected_finish_reason'
                            raise ValueError('Memory summary generation did not finish normally')
                        summary = parse_summary(content)
                        break
                    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                        if attempt + 1 == MEMORY["summary_attempts"]:
                            raise
                        _trace('memory_summary_retry', dataset=memory.dataset,
                               reason=retry_reason)
                        summary_messages.append({'role': 'system', 'content':
                            render_prompt('memory/retry')})
                phase = 'save'
                memory.client.timeout = min(MEMORY["timeouts"]["memory_request_seconds"], remaining_seconds() / 2)
                memory.save(summary, task_status=status)
            except Exception as exc:
                memory.capture_failed(exc, phase=phase)
                _trace('memory_capture_failed', dataset=memory.dataset, phase=phase, error_type=type(exc).__name__,
                       **({'http_status': exc.code} if isinstance(exc, error.HTTPError) else {}))

    def scoped_assessment(receipts, target):
        if not requirements:
            return None
        scope = requirements['coverage_scope']
        coverage = (scope, requirements['minimum_coverage']) if scope != 'none' else None
        return readiness_observation(receipts, requirements, target, coverage, issues=requirements['issues'])

    def current_revision():
        return acceptance_revision(list(completed_delegations.values()),
            [*tool_evidence, *child_results.observations()], requested_pull_request(user_context))

    def child_checks():
        return [r for r in child_results.observations() if r.get('kind') == 'checks']

    recovery_target = requested_pull_request(user_context) if (run_context or {}).get('resumed_from') else None
    needs_readback = recovery_target is not None

    def record_receipt(receipt):
        nonlocal needs_readback
        if (needs_readback and isinstance(recovery_target, dict)
                and receipt.get('revisionSource') == 'pr_head' and receipt.get('status') == 'observed'
                and receipt.get('revision') and receipt.get('repository', '').lower() == recovery_target['repository']
                and receipt.get('pullRequest') == recovery_target['pullRequest']):
            needs_readback = False
        if run_id:
            receipt['runId'] = run_id
        if receipt.pop('updatedRemoteRef', False):
            record_receipt({**receipt, 'kind': 'publication', 'status': 'observed',
                            'callId': receipt['callId'][:120] + '/push',
                            'summary': 'Git push returned a remote-ref update; verify the remote head and CI.'})
        if receipt['kind'] == 'publication':
            scope = requested_pull_request(user_context)
            if isinstance(scope, dict):
                receipt.update(scope)
        if requirements and requirements.get('repair'):
            pr_observations.update(pr_progress_keys([receipt]))
        tool_evidence[:] = retain_evidence(tool_evidence, receipt)
        _trace('work_evidence', receipt={k:v for k,v in receipt.items() if k != 'command'})

    refresh_attempted = set()

    def refresh_publication():
        target = requested_pull_request(user_context)
        publication = published_pr_state([*tool_evidence, *child_results.observations()], target)
        reconcile = needs_readback and isinstance(recovery_target, dict)
        if not publication and not reconcile:
            return
        push, head, checks = publication or ({}, None, None)
        key = (target['repository'], target['pullRequest'], push.get('observedAt'), push.get('callId'))
        if key in refresh_attempted:
            return
        refresh_attempted.add(key)
        name = 'mcp__github__pull_request_read'
        owner, repo = target['repository'].split('/')
        args = {'owner': owner, 'repo': repo, 'pullNumber': target['pullRequest']}

        def read(method):
            budget = tool_seconds()
            if budget <= 0:
                return None
            arguments = {**args, 'method': method}
            if method == 'get_check_runs':
                arguments['perPage'] = 100
            selected = mcp_tools[name]
            output = mcp_client.call_tool(mcp_servers[selected['server']], selected['native_name'], arguments,
                                          timeout_seconds=budget)
            receipt = observe_tool_result(name, arguments, output, uuid.uuid4().hex)
            if receipt:
                record_receipt(receipt)
            return receipt

        if name in mcp_tools and (reconcile or not checks):
            try:
                head = read('get')
                if publication and head and head.get('revisionSource') == 'pr_head' and head['status'] == 'observed':
                    receipt = read('get_check_runs')
                    if receipt and receipt.get('revisionSource') == 'pr_checks' and receipt.get('revision') != head['revision']:
                        read('get')
            except RuntimeError as exc:
                _trace('pr_readback_failed', error=redact_text(str(exc))[:320])
        if not publication:
            if head and not needs_readback:
                upsert_context(messages, {'role': 'system', 'content': 'Recovery PR head observation: ' +
                    json.dumps({**target, 'head': head['revision']})})
            return
        _, head, checks = published_pr_state([*tool_evidence, *child_results.observations()], target)
        upsert_context(messages, {'role': 'system', 'content': render_prompt('workflow/published_pr',
            observation=json.dumps({**target, 'head': head and head['revision'],
                                    'check_runs': checks and checks['status']}))})

    def save_result(answer, status, reason, report=None):
        claimed_completed = status == 'completed'
        role_name = role_config.get('name', role_config.get('_ax_role'))
        children = [child for child in completed_delegations.values() if child.get('stage') != 'pr_readiness']
        implementation = role_name in {'backend_engineer', 'frontend_engineer'} or any(
            child.get('role') in {'backend_engineer', 'frontend_engineer'} for child in children)
        pinned_revision = ((run_context or {}).get('target_revision')
            if role_name in {'code_reviewer', 'qa_engineer'} and not implementation else None)
        revision = observed_revision(report, tool_evidence, pinned_revision)
        pull_request = requested_pull_request(user_context)
        # A scoped assessment stays bound to its assignment when the PR moves.
        # The verification owner still requires review and QA of the current head.
        target = pinned_revision or current_revision()
        publication = published_pr_state([*tool_evidence, *child_results.observations()], pull_request)
        if assessment_stage and status == 'completed':
            revision = target = report['revision']
        published_checks = None
        if publication and not pinned_revision:
            _, published_head, checks = publication
            if not published_head:
                revision = None
            if checks and checks['revision'] == target:
                published_checks = checks
        if publication and not pinned_revision and not published_checks and reason != 'child_pending':
            if status == 'completed':
                status, reason = 'partial', 'publication_readback_missing'
            report = {**(report or {}), 'evidence': (report or {}).get('evidence', []),
                      'errors': (report or {}).get('errors', []),
                      'remaining_work': (report or {}).get('remaining_work', []) + [
                          'Read back the PR head and check runs after the latest push. '
                          'Use an authorized read-only specialist if needed.']}
            if report.get('verification_status') == 'passed':
                report.pop('verification_status')
        if published_checks and published_checks['status'] == 'failed' and reason != 'child_pending':
            if status == 'completed':
                status, reason = 'partial', 'publication_checks_failed'
            report = {**(report or {}), 'verification_status': 'failed',
                      'evidence': (report or {}).get('evidence', []),
                      'errors': (report or {}).get('errors', []),
                      'remaining_work': (report or {}).get('remaining_work', []) + [
                          published_checks['summary']]}
        owner = (run_context or {}).get('root_session_id')
        root_assessment = not owner or owner == (run_context or {}).get('session_id')
        if requirements and root_assessment and not assessment_stage and claimed_completed:
            receipts = [*tool_evidence, *child_results.observations()]
            scope = requirements['coverage_scope']
            evidence = scoped_assessment(receipts, target)
            negative_assessment = (not requirements['repair'] and (report or {}).get('verification_status') == 'failed'
                                   and evidence and evidence.get('revisionSource') == 'pr_assessment'
                                   and evidence['status'] == 'failed')
            if not evidence or (evidence['status'] != 'passed' and not negative_assessment):
                status, reason = 'partial', 'publication_checks_unverified'
                if scope == 'unspecified':
                    action = 'Clarify the requested percentage and coverage scope before reporting readiness.'
                elif evidence:
                    action = 'Inspect the reported criteria on ' + evidence['revision'] + ': ' + evidence['summary']
                    if requirements['repair']:
                        action += '. Assign observed failures for repair and reassess the resulting head. Resolve missing evidence at its source.'
                else:
                    action = ('Read or delegate pr_readiness for the current head and requested scope: '
                              + json.dumps(requirements, ensure_ascii=False))
                report = {**(report or {}), 'remaining_work': [*(report or {}).get('remaining_work', []), action]}
                if report.get('verification_status') == 'passed':
                    report.pop('verification_status')
        findings = list((report or {}).get('findings', []))
        if owns_verification:
            for child in latest_verification(children, target):
                for finding in unresolved_findings(child.get('outcome', {})):
                    if finding not in findings:
                        findings.append(finding)
        if findings or 'findings' in (report or {}):
            report = {**(report or {}), 'evidence': (report or {}).get('evidence', []),
                'errors': (report or {}).get('errors', []),
                'remaining_work': (report or {}).get('remaining_work', []), 'findings': findings}
        open_findings = unresolved_findings(report or {})
        if open_findings:
            report = {**report, 'verification_status': 'failed'}
            if status == 'completed' and implementation:
                status, reason = 'partial', 'unresolved_in_scope_findings'
                report.update(evidence=report.get('evidence', []), errors=report.get('errors', []),
                    remaining_work=report.get('remaining_work', []) + [
                        'Resolve in-scope findings before acceptance: ' + '; '.join(
                            finding['description'] for finding in open_findings)])
        if (status == 'completed' and run_id and not assessment_stage and role_name in {'code_reviewer', 'qa_engineer'}
                and (report or {}).get('verification_status') != 'failed' and 'findings' not in (report or {})):
            status, reason = 'partial', 'verification_findings_missing'
            report = {**(report or {}), 'evidence': (report or {}).get('evidence', []),
                'errors': (report or {}).get('errors', []),
                'remaining_work': (report or {}).get('remaining_work', []) + [
                    'Return findings with description, scope and status (an empty list when none). '
                    'Justify out-of-scope exclusions; minor or non-blocking does not mean out of scope. '
                    'Classify the findings already collected; do not rerun completed checks.']}
        if (status == 'completed' and state is not None and run_context is not None
                and role_config.get('name', role_config.get('_ax_role'))
                in {'backend_engineer', 'frontend_engineer'}
                and isinstance(pull_request, dict) and not (revision or target)):
            status, reason = 'partial', 'implementation_revision_missing'
            report = {**(report or {}), 'evidence': (report or {}).get('evidence', []),
                'errors': (report or {}).get('errors', []),
                'remaining_work': (report or {}).get('remaining_work', []) + [
                'Read back the current PR head or Git HEAD through a permitted tool and return its full '
                '40-character SHA in revision. Preserve the actual structured tool result; a requested SHA '
                'or a prose summary is not a read-back. Use a native GitHub PR metadata read, git rev-parse HEAD, '
                'or get_file_contents with a loaded repo:// resource at the full commit SHA. '
                'Printing REV from Python does not preserve structured PR metadata. '
                'Do not repeat completed writes.']}
        if status == 'completed' and not pinned_revision and target and (report or {}).get('revision') not in (None,target):
            status, reason = 'partial','acceptance_revision_mismatch'
            report = {**(report or {}),'remaining_work':(report or {}).get('remaining_work',[]) +
                      ['Final acceptance must match revision '+target]}
        if role_config.get('_workflow_coordinator') and status == 'completed' and not (report or {}).get('evidence'):
            status, reason = 'partial', 'workflow_verification_missing'
            report = {**(report or {}), 'evidence': [], 'errors': (report or {}).get('errors', []),
                      'remaining_work': (report or {}).get('remaining_work', []) +
                          ['Verify requested deliverables and provide matching evidence']}
        if role_config.get('_workflow_coordinator') and status == 'completed' and owns_verification:
            rejected = sorted(child['role'] for child in latest_verification(children, target)
                              if verification_failed(child.get('outcome', {})))
            if rejected and (report or {}).get('verification_status') != 'failed':
                status, reason = 'partial', 'negative_verification_unacknowledged'
                report = {**(report or {}), 'verification_status': 'failed',
                          'remaining_work': (report or {}).get('remaining_work', []) + [
                              'Acknowledge the negative verification from ' + ', '.join(rejected) +
                              '; resolve its findings if implementation is in the assigned scope']}
            if any(child.get('role') in {'backend_engineer', 'frontend_engineer'} for child in children):
                verified = verified_roles(children, target, require_findings=bool(run_id))
                if (role_config.get('name', role_config.get('_ax_role')) == 'code_reviewer'
                        and target and revision == target and (report or {}).get('evidence')
                        and (report or {}).get('verification_status') != 'failed'):
                    verified.add('code_reviewer')
                missing = sorted({'code_reviewer', 'qa_engineer'} - verified)
                if missing:
                    status, reason = 'partial', ('workflow_validation_failed' if rejected else 'workflow_validation_missing')
                    remaining = ('Resolve findings from ' + ', '.join(rejected) +
                                 ' and obtain passing verification of the corrected revision' if rejected else
                                 'Obtain independent verification receipts for the current revision from ' + ', '.join(missing))
                    report = {**(report or {}), 'evidence': (report or {}).get('evidence', []),
                              'errors': (report or {}).get('errors', []),
                              'remaining_work': (report or {}).get('remaining_work', []) + [remaining]}
                if not target and _mentions_github_url(user_context):
                    status, reason = 'partial','verification_revision_missing'
                    report = {**(report or {}),'remaining_work':(report or {}).get('remaining_work',[]) +
                        ['Read back the implementation revision before accepting verification: use a permitted '
                         'read-only tool or delegate one read-only PR-head check to a specialist. Return the '
                         'observed full SHA with the actual structured tool result, not another summary. '
                         'Reuse matching review and QA; do not repeat completed PR writes.']}
        if status == 'completed' and pinned_revision:
            if revision != pinned_revision:
                status, reason = 'partial','verification_revision_missing'
                report = {**(report or {}),'remaining_work':(report or {}).get('remaining_work',[]) +
                    ['Observe and verify the requested revision ' + pinned_revision]}
        outcome = {'status': status, 'reason': reason,
            **({key: list(dict.fromkeys(item.strip() for item in report[key]
                    if isinstance(item, str) and item.strip()))
                for key in ('evidence', 'remaining_work', 'errors')}
               if report else {'evidence': [], 'remaining_work': [],
                               'errors': [value['error'] for value in failed_delegations.values()]
                                   + ([model_failure] if model_failure else [])})}
        if reason == 'user_input_required':
            outcome['questions'] = questions
        warnings = list(dict.fromkeys([*memory_warnings, *memory.warnings]))
        if warnings:
            outcome['warnings'] = warnings
        if revision or target:
            outcome['revision'] = target or revision
        if published_checks:
            outcome['evidence'].insert(0, f"Post-push PR head {published_checks['revision']}, "
                                       f"check runs {published_checks['status']}. " + published_checks['summary'])
        if (report or {}).get('verification_status') in {'passed', 'failed'}:
            outcome['verification_status'] = report['verification_status']
        if 'findings' in (report or {}):
            outcome['findings'] = report['findings']
        checks = [receipt for receipt in tool_evidence if receipt['kind'] == 'checks'] + child_checks()
        if checks:
            outcome['checks'] = checks[-8:]
        if resolved_delegations:
            outcome['resolved_delegations'] = resolved_delegations
        exported = []
        try:
            checkout_head = export_revision = None
            if repository_handoff and reason != 'child_pending':
                if status != 'completed':
                    # An unfinished implementation can be ahead of the published PR.
                    checkout_head = latest_checkout_head(tool_evidence)
                export_revision = checkout_head or outcome.get('revision')
            repository_export = {'repository_revision': export_revision} if export_revision else {}
            if export_revision and isinstance(pull_request, dict):
                # A push from a shallow clone may leave no remote-tracking branch for the PR.
                pr_reads = [r for r in tool_evidence if r.get('tool') == 'mcp__github__pull_request_read'
                            or r.get('kind') == 'publication']
                if acceptance_revision([], pr_reads, pull_request) == export_revision:
                    repository_export['repository_published'] = True
            try:
                exported = export_artifacts(timeout_seconds=max(0, export_deadline - time.monotonic()), **repository_export)
            except (ArtifactError, ToolExecutionError) as exc:
                code = (getattr(exc, 'code', '') or '').removeprefix('artifact_')
                if (code != 'repository_io' or not repository_export.get('repository_published')
                        or last_clean_checkout(messages, tool_evidence) != export_revision):
                    raise
                outcome.setdefault('warnings', []).append(str(exc))
                exported = export_artifacts(timeout_seconds=max(0, export_deadline - time.monotonic()))
            if checkout_head and checkout_head != outcome.get('revision'):
                try:
                    if bundle_from_artifacts(exported, checkout_head):
                        outcome['revision'] = checkout_head
                except (ValueError, TypeError, KeyError) as exc:
                    raise ArtifactError('repository_handoff') from exc
            current = {a['name']: a for a in validate_artifacts(exported)}
            artifacts = current or {a['name']: a for a in validate_artifacts(list(saved_artifacts.values()))}
            if status == 'completed':
                context = user_context if root_assessment else [
                    item for item in user_context if item.get('role') == 'assigning_agent'][-1:]
                for name, detail in child_results.handoff_errors(context, current):
                    status = 'partial'
                    outcome.update(status=status, reason='child_artifact_handoff_unverified')
                    outcome['remaining_work'].append(detail)
                    if outcome.get('verification_status') == 'passed':
                        outcome.pop('verification_status')
                    if name not in current:
                        artifacts.pop(name, None)
                    memory.run_complete = False
            saved_artifacts.clear()
            saved_artifacts.update(artifacts)
        except (ArtifactError, ToolExecutionError) as exc:
            # A failed export must not turn a loop stop into an automatic continuation.
            if reason != 'inspection_loop' and reason not in INPUT_REASONS:
                status = 'partial'
                outcome.update(status=status, reason='artifact_export_failed')
            outcome['errors'].append(str(exc))
            code = (getattr(exc, 'code', '') or '').removeprefix('artifact_')
            if code == 'repository_dirty':
                recovery = ('Preserve a local commit of the partial checkpoint and its failing tests before '
                    'repository handoff; final acceptance is not required. If the implementation window has '
                    'ended, the verification owner must first assess the available checkpoint and failures, '
                    'mark unavailable changes unverified, then resume this implementation session for corrections.')
            elif code == 'repository_handoff':
                recovery = ('Verify the committed local repository, assigned revision, clean tracked files and bundle size. '
                    'Use an accessible repository/ref if no unpublished local revision needs transfer.')
            elif code.startswith('repository_') and (hint := artifact_error_message(code)):
                recovery = hint
            elif code in {'count_limit', 'byte_limit', 'total_byte_limit'}:
                recovery = (f'Fix the artifact export error before completing: keep at most {MAX_ARTIFACTS} regular '
                    f'files, {RUNTIME["limits"]["tool_output_chars"]} bytes of UTF-8 text and '
                    f'{RUNTIME["limits"]["artifact_bytes"]} bytes in total before encoding in /workspace/artifacts. '
                    'Move research inputs, raw logs and duplicate outputs to /workspace/research; '
                    'preserve the complete final deliverables.')
            else:
                recovery = ('Use the reported export error to inspect the saved workspace. '
                            'Preserve the deliverables and retry the handoff in the same session.')
            outcome['remaining_work'].append(recovery)
        if sonar_report:
            artifact = report_artifact(sonar_report)
            # Never overwrite an explicit file or violate the existing export contract.
            if any(a['name'] == artifact['name'] for a in exported):
                outcome.setdefault('warnings', []).append(f"Sonar report name conflicts with {artifact['name']}.")
            else:
                combined = {**saved_artifacts, artifact['name']: artifact}
                try:
                    validate_artifacts(list(combined.values()))
                except ArtifactError as exc:
                    outcome.setdefault('warnings', []).append(f'Sonar report exceeds the available export budget: {exc}')
                else:
                    saved_artifacts.update(combined)
                    detail = json.loads(artifact['content'])
                    outcome['evidence'].append(f"Sonar report {artifact['name']}: {detail['received']} of "
                                               f"{detail['total']} issues retained; nextQuery is in the report.")
        if saved_artifacts:
            outcome['artifacts'] = list(saved_artifacts.values())
        if status != 'completed' and not outcome['remaining_work']:
            outcome['remaining_work'] = ['Task completeness is unverified']
        if claimed_completed and status != 'completed':
            answer = ('Completion is not verified (' + outcome['reason'] + ').\n' +
                      '\n'.join(outcome['remaining_work']))
        if state is not None:
            checkpoint = {'messages': [*messages, {'role': 'assistant', 'content': answer}],
                          **child_results.snapshot(),
                          'child_recoveries': child_recoveries,
                          'tool_evidence': tool_evidence,
                          'included_intervention_ids': sorted(included_intervention_ids),
                          'intervention_ids': sorted(delivered_intervention_ids),
                          'user_updates': user_updates,
                          'outcome': outcome}
            if status == 'completed':
                checkpoint['completed_delegations'] = {}
            if requirements and requirements.get('repair'):
                checkpoint.update(pr_repair=True, pr_observations=sorted(pr_observations |
                    pr_progress_keys(child_results.observations())))
                if checkout and status == 'partial':
                    digest = pr_tree_digest(checkout['directory'], remaining_or_none())
                    if digest:
                        checkpoint['pr_tree'] = digest
                    elif resuming and state.get('pr_tree'):
                        checkpoint['pr_tree'] = state['pr_tree']
            if auto_checkout:
                checkpoint['auto_pr_checkout'] = True
            if sonar_report and status != 'completed':
                checkpoint['sonar_report'] = sonar_report
            if run_id:
                checkpoint['run_id'] = run_id
            if requested_wait:
                checkpoint['await_tasks'] = requested_wait
            if review_progress and review_progress.snapshot is not None:
                checkpoint['review_progress'] = review_progress.snapshot
            if status == 'completed':
                checkpoint['messages'] = []
            if len(json.dumps(checkpoint, ensure_ascii=False).encode()) > RUNTIME['limits']['history_bytes']:
                raise RuntimeError('Harness checkpoint exceeds the history limit; sandbox must not restart with empty context')
            state.clear()
            state.update(checkpoint)
        if not assessment_stage and reason not in {'child_pending', 'user_input_required'}:
            capture_memory(answer, status)
        memory.outcome = outcome
        if memory.warnings:
            outcome['warnings'] = list(dict.fromkeys([*outcome.get('warnings', []), *memory.warnings]))
        return answer

    def wait_for_children(answer='', report=None):
        nonlocal requested_wait
        memory.run_complete = False
        if requested_wait is None:
            requested_wait = {'session_ids':list(dict.fromkeys(v['session_id']
                for v in failed_delegations.values() if v.get('pending'))),'wait_for':'all'}
        return save_result(answer or 'Waiting for durable child tasks', 'partial', 'child_pending',
            {'evidence':(report or {}).get('evidence',retained_receipts(messages,completed_delegations,tool_evidence)),
             'errors':(report or {}).get('errors',[]),
             'remaining_work':['Await selected child results; independent work is checkpointed']})

    def recoverable_children():
        return [value for value in failed_delegations.values()
            if child_recovery_allowed(value, child_recoveries.get(value.get('session_id'), 0), recovery_limit)]

    def can_delegate_child(child):
        role = child.get('role')
        return ('delegate_task' in extra_tools and (run_context or {}).get('can_delegate') is not False
                and role in available_roles(extra_tools)
                and (owns_verification or role not in {'code_reviewer', 'qa_engineer'}))

    def request_child_reconciliation():
        messages.append({'role': 'system', 'content':
            render_prompt('delegation/incomplete_result') + '\n' +
            json.dumps(list(failed_delegations.values()), ensure_ascii=False)})

    def enforce_child_recovery(child, revision, *, assignment=None):
        """Apply the same checks before dispatching or recommending a continuation."""
        if not child:
            return False
        outcome = child.get('outcome') or {}
        reason = outcome.get('reason')
        outage = model_outage_recovery(child)
        session_id = child.get('session_id')
        used = child_recoveries.get(session_id, 0)
        if outage or reason == 'workflow_turn_limit':
            if child_recovery_allowed(child, used, recovery_limit):
                return True
            if used >= recovery_limit:
                detail = 'recovery limit reached'
            elif not child.get('resumable'):
                detail = 'saved workspace is unavailable'
            else:
                detail = 'no new tool output' if outage else 'no new tool-observed checks'
            raise _ChildRecoveryDenied(session_id, used, recovery_limit, detail)

        if reason not in _LOOP_REASONS:
            return False
        observed = current_revision()
        if child.get('role') in {'qa_engineer', 'code_reviewer'}:
            candidate = select_verification_continuation(child['role'], assignment, revision or observed,
                                                         explicit=True)
            if candidate is child:
                return True

        prior = child.get('target_revision') or outcome.get('revision')
        revision_changed = prior and observed and prior != observed
        new_input = len(user_updates) > updates_sent_to_child.get(session_id, initial_updates)
        first_resume = not used and (run_context or {}).get('resumed_from')
        if used >= recovery_limit:
            raise _ChildRecoveryDenied(session_id, used, recovery_limit, 'recovery limit reached')
        if revision_changed or new_input or first_resume:
            return True
        raise _ChildRecoveryDenied(session_id, used, recovery_limit,
                                   'no progress; wait for new user input or a changed revision')

    def select_verification_continuation(role, assignment, revision, *, explicit=False):
        candidates = [(key, child) for key, child in failed_delegations.items()
                      if key[0] == role and key[1] != 'pr_readiness']
        if len(candidates) != 1 or (not revision and not explicit):
            return None
        key, child = candidates[0]
        outcome = child.get('outcome') or {}
        session_id = child.get('session_id')
        if (not session_id or not child.get('resumable') or child.get('pending')
                or child.get('continuation_unavailable') or child_recoveries.get(session_id)
                or outcome.get('reason') != 'workflow_no_progress'):
            return None
        expected = child.get('target_revision') or outcome.get('revision')
        previous = re.sub(r'\nTarget revision: [a-fA-F0-9]{40}\s*$', '', key[1])
        # A hint can ask for a new verification assignment. Actual dispatch
        # always supplies the task and must reject an unchanged assignment.
        if (expected != revision or outcome.get('revision') not in (None, revision)
                or (assignment is not None and assignment.split() == previous.split())):
            return None
        return child

    def report_receipts():
        return retained_receipts(messages, completed_delegations, [*tool_evidence, *child_checks()],
                                 target_revision=current_revision())

    def blocked_tool_input(detail):
        return save_result('Tool input requires reconciliation: ' + detail, 'blocked',
                           'non_retryable_tool_input',
                           {'evidence': retained_receipts(messages, completed_delegations, tool_evidence),
                            'errors': [detail], 'remaining_work': [
                                'Correct the structural input before repeating this operation: ' + detail]})

    def partial_answer(answer='', report=None):
        memory.run_complete = False
        if any(v.get('pending') for v in failed_delegations.values()):
            return wait_for_children(answer, report)
        if report is None:
            receipts = report_receipts() if state is not None else []
            report = {'evidence': receipts, 'remaining_work': [],
                      'errors': [e for e in (model_failure, final_validation_error) if e]}
        denials = [child_recovery_errors[v['session_id']] for v in failed_delegations.values()
                   if v.get('session_id') in child_recovery_errors]
        if denials:
            report = {**report, 'errors': list(dict.fromkeys([*report.get('errors', []), *denials]))}
        if output_read_loop:
            report = {**report, 'errors': list(dict.fromkeys([*report.get('errors', []), output_read_loop])),
                'remaining_work': report.get('remaining_work') or [
                    'Verify the path against the checkout, this worker\'s saved results, or the child\'s exported '
                    'artifacts. Preserve completed work and do not repeat writes.']}
        if not answer.strip() and report['evidence']:
            answer = 'Retained evidence (not a completion claim):\n' + '\n'.join(
                item[:400] for item in report['evidence'][:4])
        recoverable = recoverable_children()
        rate_limited = model_failure == 'model endpoint returned HTTP 429'
        if rate_limited:
            report['remaining_work'] = [*report['remaining_work'],
                'Restore model access and resume the existing session from its saved checkpoint; do not repeat writes.']
        blocked_child = any(value not in recoverable and (value.get('status') == 'blocked' or
                            value.get('status') == 'failed' and not value.get('resumable')
                            ) for value in failed_delegations.values())
        blocked_child = blocked_child and not any(can_delegate_child(child) for child in recoverable)
        incomplete_child = bool(failed_delegations)
        if failed_delegations:
            # Full child answers stay in the checkpoint/tool history. Do not recursively
            # copy nested transcripts into the user-facing answer at every parent level.
            summaries = []
            for value in failed_delegations.values():
                summary = f"{value['role']} · sessionId: {value.get('session_id')} · {value.get('status') or 'incomplete'}"
                summary += '\n' + value['error'][:400]
                for key in ('evidence', 'remaining_work'):
                    items = value.get('outcome', {}).get(key, [])
                    if isinstance(items, list):
                        detail = '; '.join(
                            item.strip()[:400] for item in items[:4] if isinstance(item, str) and item.strip())
                        if detail:
                            summary += '\n' + key + ': ' + detail
                if (value.get('answer') and len(value['answer']) <= 600
                        and '\nIncomplete subtasks:' not in value['answer']):
                    summary += '\n' + value['answer']
                elif not value.get('outcome', {}).get('evidence') and value.get('answer'):
                    summary += '\n' + value['answer'].split('\nIncomplete subtasks:', 1)[0][:600]
                summaries.append(summary)
            # A blocked turn has ended. Keep its concrete child reports instead
            # of appending model promises to resume a child without a tool call.
            answer = 'Incomplete subtasks:\n' + '\n'.join(summaries) + (
                '\n\n' + answer.strip() if answer and not blocked_child else '')
            if blocked_child and report['evidence']:
                answer += '\n\nRetained report evidence (not a completion claim):\n' + '\n'.join(
                    item[:400] for item in report['evidence'][:4])
            report = {**report, **{key: list(report[key])
                                  for key in ('evidence', 'remaining_work', 'errors')}}
            for value in failed_delegations.values():
                if value['error'] not in report['errors']:
                    report['errors'].append(value['error'])
                for key in ('evidence', 'remaining_work', 'errors'):
                    items = value.get('outcome', {}).get(key, [])
                    if isinstance(items, list):
                        report[key].extend(item for item in items if isinstance(item, str) and item.strip()
                                           and item not in report[key])
            if not report['remaining_work']:
                report['remaining_work'] = ['Task completeness is unverified']
        for value in recoverable:
            recovery_limit_detail = ('Recovery after a model outage is limited to ' + str(recovery_limit)
                + ' continuations per child. New tool output is required after the first continuation, '
                'with one exception when both activations failed solely with the same provider error.'
                if model_outage_recovery(value) else
                'Further budget recovery requires new tool-observed checks and is limited to '
                + str(recovery_limit) + ' per child.')
            report['remaining_work'].append('Resume the existing ' + value['role'] +
                ' child with session_id=' + value['session_id'] +
                ': verify existing effects and finish its concrete remaining deliverables; do not repeat writes. '
                + recovery_limit_detail)
        if tool_loop_detected:
            status = ('Partial result: coordinator repeated file writes without inspecting or delegating work. '
                      'Saved files are retained; writing a script does not execute it.')
        elif unchanged_read_rounds >= _MAX_UNCHANGED_READ_ROUNDS:
            status = 'Partial result: repeated reads returned the same results. Continue from the saved evidence.'
        elif blocked_child:
            status = 'Partial result: a delegated task is blocked; resolve its reported precondition.'
        elif output_read_loop:
            status = 'Partial result: repeated output-read errors stopped tool use. Collected reports are retained.'
        elif rate_limited:
            status = 'Partial result: model endpoint returned HTTP 429; rate limit or quota exhausted. Saved work is retained.'
        elif final_validation_error:
            status = 'Partial result: the model returned an invalid final result; inspect the saved evidence.'
        elif model_failure:
            status = 'Partial result: the model request failed; task completeness is unverified.'
        elif incomplete_child:
            status = 'Partial result: a delegated task is incomplete. Inspect its evidence before retrying.'
        else:
            status = ('Partial result: work budget exhausted. Task completeness is unverified. '
                      'External actions may have persisted; inspect their results before retrying.')
        reason = 'work_budget_exhausted'
        for flag, candidate in ((tool_loop_detected, 'tool_loop_detected'),
                                (unchanged_read_rounds >= _MAX_UNCHANGED_READ_ROUNDS, 'repeated_read_loop'),
                                (blocked_child, 'delegated_task_blocked'),
                                (output_read_loop, 'output_read_loop'),
                                (recoverable, 'child_recovery_required'),
                                (final_validation_error, 'invalid_final_result'),
                                (rate_limited, 'model_rate_limited'),
                                (model_failure, 'model_request_failed'),
                                (incomplete_child, 'delegated_task_incomplete')):
            if flag:
                reason = candidate
                break
        return save_result(status + ('\n\n' + answer.strip() if answer else ''),
                           'blocked' if blocked_child or rate_limited or tool_loop_detected or output_read_loop else 'partial', reason, report)

    def interrupted_pi(detail):
        _trace('turn_partial', reason='pi_interrupted', error=detail)
        # Complete the assistant/tool exchange for providers that reject a
        # checkpoint with missing tool results. Existing results stay intact.
        completed_calls = set()
        for item in reversed(messages):
            if item.get('role') == 'tool':
                completed_calls.add(item.get('tool_call_id'))
                continue
            for call in item.get('tool_calls') or []:
                call_id = call.get('id') if isinstance(call, dict) else None
                if isinstance(call_id, str) and call_id not in completed_calls:
                    messages.append({'role': 'tool', 'tool_call_id': call_id, 'content': json.dumps({
                        'isError': True, 'executed': False, 'error': 'Pi stopped before dispatching this tool.'})})
            break
        report = {'evidence': report_receipts() if state is not None else [], 'errors': [detail],
                  'remaining_work': ['Resume from the saved evidence and reconcile prior effects before repeating writes.']}
        if any(value.get('pending') for value in failed_delegations.values()):
            return wait_for_children(report=report)
        return save_result(detail, 'partial', 'pi_interrupted', report)

    def include_interventions():
        nonlocal requirements, checkout
        for item in _pending_interventions():
            if item['id'] not in included_intervention_ids:
                messages.append({'role': 'user', 'content': item['message']})
                user_context.append({'role': 'user', 'content': item['message']})
                user_updates[item['id']] = item['message']
                requirements = pr_requirements(user_context)
                if checkout and (not requirements or not requirements.get('repair')
                                 or requirements['repository'] != checkout['repository']
                                 or requirements['pullRequest'] != checkout['pull_request']):
                    checkout = None
                included_intervention_ids.add(item['id'])
                _trace('intervention_included', intervention_id=item['id'])
    # Pass only bounded identifiers to the unprivileged repository reader.
    assignments = (run_context or {}).get('assignments', [])
    graph_task = memory.task if isinstance(memory.task, str) else ''
    if assignments:
        graph_task = assignments[-1][:4000] + ' ' + graph_task
    focus = re.findall(r'\b[a-zA-Z_]\w{2,79}\b', graph_task)
    graph = {'focus': list(dict.fromkeys(focus))[:64]} if focus else None

    def completion(round_number, final):
        include_interventions()
        tool_names = {c.get('id'): c.get('function', {}).get('name')
                      for m in messages for c in m.get('tool_calls', [])}
        for message in messages:
            if message.get('role') == 'tool' and tool_names.get(message.get('tool_call_id')) in {'delegate_task', 'await_tasks'}:
                message['content'] = model_tool_output(message.get('content', ''), save_tool_output)
        before_chars = len(json.dumps(messages, ensure_ascii=False))
        # Compact older tool results first. Only the current recall block gets
        # a separate allowance before whole exchanges are archived.
        history_budget = HISTORY_BUDGET_CHARS + min(len(recall_context), MEMORY['context_chars'])
        changed = compact_tool_results(messages, save_tool_output,
            budget_chars=RUNTIME['model']['context_tool_budget_chars'],
            history_overflow=before_chars - HISTORY_BUDGET_CHARS,
            recent_results=RUNTIME['model']['context_recent_tool_results'], receipts=tool_evidence)
        archived = compact_history(messages, save_tool_output,
            budget_chars=history_budget, receipts=tool_evidence)
        if changed or archived:
            _trace('context_compacted', tool_results=changed, archived_messages=archived, before_chars=before_chars,
                   after_chars=len(json.dumps(messages, ensure_ascii=False)),
                   budget_chars=RUNTIME['model']['context_tool_budget_chars'],
                   history_budget_chars=history_budget)
        if not final:
            # Keep per-request guidance out of the saved conversation.
            request_messages = without_past_reasoning(messages) if sophea_qwen else list(messages)
            if checkout:
                request_messages.append({'role': 'system', 'content':
                    render_prompt('tools/pr_checkout', checkout=json.dumps(checkout))})
            if review_progress and review_progress.snapshot:
                request_messages.append({'role': 'system', 'content': review_progress.focus()})
            if review_progress and review_progress.due:
                request_messages.append({'role': 'system', 'content': render_prompt('review/checkpoint_request')})
        else:
            # End the tool conversation. Some providers keep emitting calls from
            # its history even with tool_choice=none; retain that history as data.
            final_instructions = render_prompt('reporting/final',
                result_contract=result_contract if state is not None else "")
            if tool_loop_detected:
                final_instructions += ('\nThe coordinator repeated file writes without inspecting or delegating work. '
                    'Writing a script does not execute it; saving an answer does not send it. '
                    'Return the result directly, preserving unverified work and child blockers.')
            if unchanged_read_rounds >= _MAX_UNCHANGED_READ_ROUNDS:
                final_instructions += ('\nRepeated inspections returned no new evidence. Report verified findings '
                                       'and the concrete remaining action, if any.')
            if output_read_loop:
                final_instructions += '\n' + render_prompt('reporting/output_read_failure')
            if invalid_results or repairing_checkpoint:
                final_instructions = render_prompt('reporting/repair', reason=format_error,
                    result_contract='') + '\n\n' + final_instructions
                final_instructions += ('\nReturn a shorter JSON object. Summarize the evidence and keep '
                                       'unresolved items in remaining_work. Omit repeated tool output.')
            request_messages = [{'role': 'system', 'content': final_instructions},
                {'role': 'user', 'content': json.dumps(
                    evidence_transcript(messages, context=user_context,
                                        budget_chars=RUNTIME['model']['context_tool_budget_chars'] // 3),
                    ensure_ascii=False)}]
        if {'read_file', 'bash'} & set(allowed):
            guidance_timeout = guidance_seconds()
            if guidance_timeout > 0:
                context = read_repository_context(timeout_seconds=guidance_timeout,
                                                  graph=graph if guidance_timeout >= 2 else None)
                if context:
                    request_messages.append({'role': 'system', 'content':
                        render_prompt('tools/repository_context', context=context)})
        if run_context is not None:
            scope = {key: run_context.get(key, []) for key in ('authorization', 'assignments')}
            scope['user_updates'] = list(user_updates.values())
            if run_context.get('user_answers'):
                scope['user_answers'] = run_context['user_answers']
            if round_number == 1 and run_context.get('approved_publications'):
                scope['approved_publications'] = run_context['approved_publications']
                scope['next_publication_step'] = (
                    'One attempt is approved for the exact listed operation. Resume its original worker when '
                    'available. Reconcile local and remote state once, then use the authorized publication '
                    'tool for the matching revision before further edits. Verify the remote result. '
                    'If state differs or the operation is unsafe, report the blocker. Never replay a write.')
            if requirements:
                scope['pr_requirements'] = requirements
                assessment = scoped_assessment([*tool_evidence, *child_results.observations()], current_revision())
                if assessment:
                    scope['latest_pr_assessment'] = {k: assessment[k] for k in
                        ('revision', 'status', 'summary', 'sourceSessionId') if k in assessment}
            request_messages.append({'role': 'system', 'content':
                render_prompt('workflow/scope', scope=json.dumps(scope, ensure_ascii=False))})
        checks = child_checks()
        if checks:
            brief = [{k: v for k, v in receipt.items() if k not in {'skippedTests', 'outputArtifact'}}
                     for receipt in checks[-8:]]
            request_messages.append({'role': 'user', 'content':
                render_prompt('workflow/child_checks', checks=json.dumps(brief, ensure_ascii=False))})
        if correction_children and not final:
            action = ('Resume an existing child with concrete instructions for the remaining work.'
                      if correction_field == 'session_id' else
                      'Explicitly replace one non-resumable child. Use the retained evidence and require the '
                      'replacement to verify previous effects before performing only the remaining work.')
            request_messages.append({'role': 'system', 'content':
                action + f' Call delegate_task with the matching role and {correction_field}. '
                'Preserve user authorization and reconcile any previous external effects. Available ID to role mapping: '
                + json.dumps(correction_children)})
        tracking_checkout = checkout and repair_tree
        inspected = repair_rounds if tracking_checkout else inspection_rounds
        if not final and inspected in _INSPECTION_WARNING_ROUNDS:
            prompt = 'tools/pr_repair_progress' if tracking_checkout else 'tools/inspection_progress'
            request_messages.append({'role': 'system', 'content': render_prompt(
                prompt, rounds=inspected, limit=_MAX_INSPECTION_ROUNDS)})
        elif not final and unchanged_read_rounds == _MAX_UNCHANGED_READ_ROUNDS - 1:
            request_messages.append({'role': 'system', 'content':
                'Recent inspections repeated earlier results. Use the existing evidence for the next '
                'implementation or verification step, inspect a distinct missing fact, or return your findings.'})
        wire_messages = [{k: v for k, v in msg.items() if k != '_ax_progress_receipt'}
                         if '_ax_progress_receipt' in msg else msg for msg in request_messages]
        body = {"model": model, "messages": wire_messages, **model_parameters}
        if sophea_qwen and body.get('reasoning_effort') in {'high', 'xhigh', 'max'}:
            if final or (role_config.get('_ax_role') == 'planner' and body['reasoning_effort'] == 'high'):
                body['reasoning_effort'] = 'low'
        catalog = child_results.artifact_catalog()
        child_artifact_tools = {'read_child_artifact', 'copy_child_artifact'}
        selected_schemas = [] if final else [deepcopy(schema) for schema in schemas
            if (not correction_children or schema['function']['name'] == 'delegate_task')
            and (schema['function']['name'] not in child_artifact_tools or catalog)]
        for schema in selected_schemas:
            if schema['function']['name'] in child_artifact_tools:
                properties = schema['function']['parameters']['properties']
                properties['name']['enum'] = sorted({item['name'] for item in catalog})
                properties['session_id']['enum'] = sorted({item['session_id'] for item in catalog})
            selected = mcp_tools.get(schema['function']['name'], {})
            if selected.get('server') == 'cognee' and memory.dataset:
                dataset = schema['function'].get('parameters', {}).get('properties', {}).get('dataset_name')
                if isinstance(dataset, dict):
                    dataset.update(enum=[memory.dataset], description='Runtime-assigned project; use this exact dataset.')
            if schema['function']['name'] == 'delegate_task':
                parameters = schema['function']['parameters']
                properties = parameters['properties']
                active_keys = [(key[0], key[2], child['session_id']) for key, child in failed_delegations.items()
                               if len(key) == 4 and child.get('pending')]
                if active_keys:
                    properties['work_key']['description'] += (
                        ' Running assignments [role, work_key, sessionId]: ' + json.dumps(active_keys))
                if correction_children:
                    properties['role']['enum'] = sorted(set(correction_children.values()))
                    parameters['required'].append(correction_field)
                    candidates_by_field = {correction_field: correction_children}
                else:
                    if delegation_retry_role:
                        properties['role']['enum'] = [delegation_retry_role]
                    candidates_by_field = {'session_id': delegation_sessions(),
                                           'replaces_session_id': replacement_sessions()}
                for field in ('session_id', 'replaces_session_id'):
                    candidates = candidates_by_field.get(field, {})
                    sessions = {sid: role for sid, role in candidates.items() if role in properties['role']['enum']}
                    if sessions and field in properties:
                        properties[field]['enum'] = sorted(sessions)
                        properties[field]['description'] = (
                            properties[field].get('description', '') +
                            ' Use an ID for the matching role. Session ID to role: ' +
                            json.dumps(sessions, sort_keys=True))
                    else:
                        properties.pop(field, None)
                dependencies = sorted(sid for sid, child in completed_delegations.items()
                    if (child.get('outcome') or {}).get('status') == 'completed')
                if dependencies and 'depends_on' in properties:
                    properties['depends_on']['items']['enum'] = dependencies
                else:
                    properties.pop('depends_on', None)
        if selected_schemas:
            body['tools'] = selected_schemas
        fallback_formats = []
        direct_ollama = upstream_host == 'ollama.com'
        if final:
            body['tool_choice'] = 'none'
            if direct_ollama:
                # As with memory extraction, use content budget for the JSON deliverable.
                body.pop('reasoning', None)
                body.pop('response_format', None)
                body.update(reasoning_effort='none', temperature=0)
        if final and state is not None and not direct_ollama and 'json_object' not in rejected_final_formats:
            if (failed_delegations or invalid_results or repairing_checkpoint) and 'json_schema' not in rejected_final_formats:
                body['response_format'] = {'type': 'json_schema', 'json_schema': {
                    'name': 'agent_result', 'strict': True, 'schema': RESULT_SCHEMA}}
                fallback_formats = [{'type': 'json_object'}, None]
            else:
                body['response_format'] = {'type': 'json_object'}
                fallback_formats = [None]
        while True:
            call = request.Request(f"{base_url}/chat/completions",
                data=json.dumps(body).encode('utf-8'), headers=headers, method='POST')
            try:
                response = _model_request(call, round_number=round_number, messages=request_messages,
                    schemas=selected_schemas, remaining_seconds=remaining_or_none if final else work_seconds,
                    final=final, model=body['model'], memory=memory)
                break
            except _ModelRequestError as exc:
                if not fallback_formats or str(exc) not in {
                        'model endpoint returned HTTP 400', 'model endpoint returned HTTP 422'}:
                    raise
                fallback = fallback_formats.pop(0)
                _trace('model_json_mode_fallback', reason=str(exc),
                       response_format=fallback['type'] if fallback else None)
                rejected_final_formats.add(body.pop('response_format')['type'])
                if fallback:
                    body['response_format'] = fallback
        delivered_intervention_ids.update(included_intervention_ids)
        return response

    if assessment_stage:
        include_interventions()
        delivered_intervention_ids.update(included_intervention_ids)
        detail = 'PR assessment requires an authorized PR and a known coverage scope.'
        if requirements and requirements['coverage_scope'] != 'unspecified' and 'pr_readiness' in allowed:
            args = {'repository': requirements['repository'], 'number': requirements['pullRequest'],
                    'coverage_scope': requirements['coverage_scope'], 'minimum_coverage': requirements['minimum_coverage'],
                    'sonar_project': '', 'discover_sonar_project': requirements['issues']}
            try:
                output = execute_tool('pr_readiness', args, allowed, timeout_seconds=max(0, deadline - time.monotonic()))
                receipt = observe_tool_result('pr_readiness', args, output, turn_id)
                if receipt:
                    record_receipt(receipt)
                    evidence = scoped_assessment([receipt], run_context.get('target_revision'))
                    if evidence and evidence.get('revisionSource') == 'pr_assessment':
                        summary = evidence['revision'] + ' ' + evidence['status'] + ': ' + evidence['summary']
                        return save_result(summary, 'completed', 'pr_assessed', {
                            'evidence': [summary], 'revision': evidence['revision'], 'errors': [], 'remaining_work': [],
                            'verification_status': evidence['status']})
                detail = 'PR assessment did not verify the assigned revision. Read the current head and reassess it.'
            except (ToolInputError, ToolExecutionError) as exc:
                detail = redact_text(str(exc))
        return save_result(detail, 'partial', 'pr_assessment_unavailable', {
            'evidence': [], 'errors': [detail], 'remaining_work': [detail]})

    permissions = role_config.get('permissions', {})
    can_prepare_checkout = (repository_handoff and (not resuming or auto_checkout) and 'git_clone' in allowed
                            and permissions.get('internet') is True and permissions.get('workspace') == 'persistent'
                            and not repairing_checkpoint)
    if can_prepare_checkout:
        include_interventions()
    if can_prepare_checkout and requirements and requirements.get('repair'):
        auto_checkout = True
        try:
            checkout = prepare_pr_checkout(requirements['repository'], requirements['pullRequest'],
                                           (run_context or {}).get('target_revision'), tool_seconds())
            _trace('pr_checkout_ready', **checkout)
            record_receipt(observe_tool_result('prepare_pr_checkout', {}, json.dumps(checkout), turn_id))
        except (ToolInputError, ToolExecutionError, OSError) as exc:
            detail = redact_text(str(exc))
            _trace('pr_checkout_unavailable', error=detail)
            return save_result(detail, 'blocked', 'pr_checkout_unavailable', {
                'evidence': [], 'errors': [detail], 'remaining_work': [detail]})

    repair_tree = pr_tree_digest(checkout['directory'], remaining_or_none()) if checkout else None
    repair_check_count = len(pr_observations)
    repair_rounds = 0
    max_tool_rounds = role_config.get('max_tool_rounds', RUNTIME['model']['default_max_tool_rounds'])
    submission_budget = 10 if run_context is not None else 60
    for round_number in range(1, max_tool_rounds + 3):
        refresh_publication()
        # Leave a useful model-call window, including on short resumed turns.
        remaining = remaining_or_none()
        if remaining is None:
            _trace('turn_partial', reason='turn_deadline_exhausted', round=round_number)
            return partial_answer()
        budget_final = bool(final_reserve and remaining <= tool_round_threshold(turn_timeout, final_reserve))
        if (budget_final and round_number == 1 and repository_handoff and not repairing_checkpoint
                and run_context and run_context.get('root_session_id') != run_context.get('session_id')):
            if any(value.get('pending') for value in failed_delegations.values()):
                return wait_for_children()
            detail = 'Worker setup left no time for an implementation tool round.'
            _trace('turn_partial', reason='turn_work_budget_exhausted', remaining_seconds=round(remaining, 3),
                   tool_round_threshold_seconds=round(tool_round_threshold(turn_timeout, final_reserve), 3))
            return save_result(detail, 'blocked', 'turn_work_budget_exhausted',
                               {'evidence': report_receipts(), 'errors': [detail],
                                'remaining_work': ['Resume corrective work from the saved checkout and evidence '
                                                   'with enough time to run tools.']})
        forced_final = bool(invalid_results or repairing_checkpoint or delegated_work_finished or tool_loop_detected
                            or output_read_loop or review_progress and review_progress.finished
                            or unchanged_read_rounds >= _MAX_UNCHANGED_READ_ROUNDS
                            or round_number > max_tool_rounds or budget_final)
        if use_pi:
            yield ModelRequest(interrupted_pi)
        try:
            try:
                result = completion(round_number, forced_final)
            except (_FinalAnswerRequired, _ModelRequestError) as exc:
                if isinstance(exc, _ProviderDnsBlocked):
                    raise
                if isinstance(exc, _ModelRequestError):
                    rate_limited = str(exc) == 'model endpoint returned HTTP 429'
                    if rate_limited or exc.retry_after or remaining_or_none() is None:
                        model_failure = str(exc)
                        _trace('turn_partial', round=round_number, error=model_failure,
                               reason='model_rate_limited' if rate_limited else 'model_http_error')
                        return partial_answer()
                    if forced_final or not schemas or not exc.retryable:
                        raise
                    model_failure = str(exc)
                    _trace('model_final_fallback', round=round_number, reason=model_failure)
                forced_final = True
                result = completion(round_number, True)
        except _ProviderDnsBlocked as exc:
            detail = str(exc)
            _trace('turn_blocked', reason='provider_dns_unavailable')
            return save_result(detail, 'blocked', 'provider_dns_unavailable', {
                'evidence': report_receipts() if state is not None else [], 'errors': [detail],
                'remaining_work': ['Restore provider DNS and resume from the saved checkpoint.']})
        except RuntimeError as exc:
            deadline_exhausted = 'deadline exceeded' in str(exc)
            retryable_final_failure = forced_final and (
                isinstance(exc, _ModelRequestError) and exc.retryable or 'timed out' in str(exc))
            if deadline_exhausted or retryable_final_failure:
                model_failure = str(exc)
                reason = 'turn_deadline_exhausted' if deadline_exhausted else 'final_model_timeout'
                if isinstance(exc, _ModelRequestError) and 'timed out' not in model_failure:
                    reason = 'final_model_error'
                _trace('turn_partial', round=round_number, reason=reason,
                       **({'error': model_failure} if isinstance(exc, _ModelRequestError) else {}))
                return partial_answer()
            raise
        delegation_retry_role = None
        memory.record_usage(result)
        if time.monotonic() >= deadline:
            _trace('turn_partial', reason='turn_deadline_exhausted', round=round_number)
            return partial_answer()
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
            _trace('assistant_reasoning', round=round_number, **reasoning_fields)
        if correction_children and (not calls or forced_final):
            return blocked_tool_input(correction_blocker)
        if calls and forced_final:
            _trace('turn_partial', reason='final_model_requested_tools', round=round_number)
            return partial_answer()
        if use_pi:
            yield ModelReply(len(calls))
        if calls:
            if review_progress:
                review_progress.rounds += 1
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                _trace("assistant_message", round=round_number, content=content)
            messages.append({'role': 'assistant', **message})
            requested_wait = None
            round_input_errors = set()
            round_mcp_errors = {}
            publication_stop = None
            prior_recovery_denials = set(child_recovery_errors)
            denied_recovery_calls = 0
            repeated_recovery_denial = False
            unavailable_blocker = None
            correction_dispatched = False
            round_reads = []
            for tool_call in calls:
                if remaining_or_none() is None:
                    _trace('turn_partial', reason='turn_deadline_exhausted',
                           round=round_number)
                    return partial_answer()
                if isinstance(tool_call, dict) and isinstance(tool_call.get('id'), str):
                    skip_reason = skip_detail = None
                    if use_pi and result['choices'][0].get('finish_reason') == 'length':
                        skip_reason = 'truncated_arguments'
                        skip_detail = 'The response hit the token limit. Reissue the tool call with complete arguments.'
                    elif questions and (tool_call.get('function') or {}).get('name') != 'ask_user':
                        skip_reason = 'user_input_required'
                        skip_detail = 'Paused for user input. This action was not executed.'
                    elif publication_stop:
                        skip_reason = publication_stop.reason
                        skip_detail = str(publication_stop)
                    elif output_read_loop:
                        skip_reason = 'output_read_loop'
                        skip_detail = 'Tools stopped after repeated output-read errors; return the final report.'
                    elif correction_dispatched:
                        skip_reason = 'child_continuation_submitted'
                        skip_detail = 'This correction round already submitted one child continuation.'
                    if skip_reason:
                        skipped = json.dumps({'isError': True, 'executed': False, 'error': skip_detail})
                        messages.append({'role': 'tool', 'tool_call_id': tool_call['id'], 'content': skipped})
                        _trace('tool_skipped', round=round_number, call_id=tool_call['id'], reason=skip_reason)
                        if use_pi:
                            yield skipped
                        continue
                name = None
                call_id = tool_call.get("id") if isinstance(tool_call, dict) else None
                arguments = {}
                delegation_key = None
                completed_child = None
                delegation_succeeded = False
                delegation_scope = 'subtask'
                continuation_args = None
                replacements = []
                invalid_child_session = False
                review_action = None
                unavailable_tool = False
                tool_started_at = time.monotonic()
                try:
                    function = tool_call["function"]
                    name = function["name"]
                    if not isinstance(name, str) or not isinstance(call_id, str) or not call_id:
                        raise ValueError("tool name and call ID must be nonempty strings")
                    if review_progress and review_progress.finished:
                        raise ToolInputError('Review work ended at its checkpoint. Return the final answer.')
                    if delegated_work_finished:
                        raise ToolInputError('The whole delegated task completed. Return the final answer.')
                    if name not in extra_tools and name not in mcp_tools and name not in allowed:
                        unavailable_tool = True
                        names = sorted(set(extra_tools) | set(mcp_tools) | set(allowed))
                        raise ToolInputError(f"tool is not allowed: {name}. Available tools: {', '.join(names)}")
                    try:
                        arguments = json.loads(function["arguments"])
                    except (json.JSONDecodeError, TypeError) as exc:
                        raise ToolInputError("tool arguments must be valid JSON encoding an object") from exc
                    if not isinstance(arguments, dict):
                        raise ToolInputError("tool arguments must be an object")
                    if checkout and name == 'bash' and not {'directory', 'workdir'} & arguments.keys():
                        arguments['directory'] = checkout['directory']
                    if (checkout and name == 'git_clone' and 'commit_sha' not in arguments
                            and arguments.get('directory') != checkout['directory']
                            and isinstance(arguments.get('url'), str)
                            and same_clone_origin(arguments['url'], 'https://github.com/' + checkout['repository'])):
                        arguments['commit_sha'] = checkout['pr_head_at_setup']
                    if correction_children:
                        session = arguments.get(correction_field)
                        if (name != 'delegate_task' or correction_dispatched or not isinstance(session, str)
                                or session not in correction_children or arguments.get('role') != correction_children[session]
                                or any(field in arguments and field != correction_field
                                       for field in ('session_id', 'replaces_session_id'))
                                or arguments.get('stage', 'subtask') != 'subtask'):
                            raise ToolInputError(f'Use this correction round to delegate once with a listed {correction_field}.')
                    check_publication_owner(name, arguments, run_context, needs_readback=needs_readback)
                    if checkpoint_checks and name == 'bash' and any(
                            full_pytest(command) for command in executed_commands(arguments.get('command'))):
                        raise ToolInputError('Use run_checks for full pytest runs after committing intended changes '
                                             'locally. Run focused tests while repairing a failure.')
                    if tool_seconds() <= 0:
                        raise ToolInputError('Tool not executed: time reserved for the final answer.')
                    _trace("tool_call", round=round_number, name=name,
                           call_id=tool_call["id"],
                           arguments=_trace_arguments(name, arguments),
                           **_trace_payload('input', arguments))
                    if name not in {'run_checks', 'read_file', 'read_tool_output', 'read_child_artifact', 'calculate'}:
                        check_cache.clear()
                    assessment_key = pending_child = None
                    identity = ()
                    if name == 'delegate_task' and name in extra_tools:
                        arguments.pop('_pr_assessment', None)
                        identity = take_work_identity(arguments)
                        if requirements and 'stage' not in arguments and not arguments.get('session_id'):
                            raise ToolInputError('Select stage=pr_readiness for PR status, CI, issues and coverage, '
                                                 'or stage=subtask for implementation and independent review.')
                        stage = arguments.pop('stage', 'subtask')
                        if stage not in ('pr_readiness', 'subtask'):
                            raise ToolInputError('Unknown delegation stage')
                        if stage == 'pr_readiness':
                            if not requirements or arguments.get('role') not in available_roles(extra_tools):
                                raise ToolInputError('PR assessment requires a scoped merge request and an available role')
                            revision = arguments.get('revision') or current_revision()
                            if revision and (not isinstance(revision, str) or not re.fullmatch(r'[a-fA-F0-9]{40}', revision)):
                                raise ToolInputError('PR assessment requires a full commit SHA')
                            assessment_key = ('pr_readiness', requirements['repository'], requirements['pullRequest'],
                                              (revision or '').lower(), requirements['coverage_scope'],
                                              requirements['minimum_coverage'], requirements['issues'])
                            if not any(arguments.get(k) for k in ('session_id', 'replaces_session_id', 'depends_on', 'repository_path')):
                                pending_child = next((child for key, child in failed_delegations.items()
                                    if key[1:] == assessment_key and child.get('pending')), None)
                        elif arguments.get('role') in available_roles(extra_tools):
                            pending_child = pending_assignment(arguments, identity, failed_delegations, requirements)
                    if pending_child:
                        output = json.dumps({'sessionId': pending_child['session_id'], 'role': pending_child['role'],
                                             'pending': True, 'state': 'TASK_STATE_WORKING', 'executed': False,
                                             'next_step': 'Use await_tasks with this sessionId. No new instructions '
                                                          'were sent. Reconcile any remaining work after the result.'})
                    elif name in extra_tools:
                        if name == 'await_tasks':
                            if requested_wait:
                                raise ToolInputError('Use one await_tasks selection per tool batch')
                            output = extra_tools[name]['call'](
                                arguments, timeout_seconds=tool_seconds())
                            selection = json.loads(output)['await_tasks']
                            known = set(completed_delegations) | {v.get('session_id') for v in failed_delegations.values()}
                            if not set(selection['session_ids']) <= known:
                                raise ToolInputError('await_tasks can wait only for known direct child sessions')
                            pending_ids = {v.get('session_id') for v in failed_delegations.values() if v.get('pending')}
                            ready = set(selection['session_ids']) - pending_ids
                            if not pending_ids.intersection(selection['session_ids']) or selection['wait_for']=='any' and ready:
                                output = json.dumps({'results':[completed_delegations.get(sid) or next(
                                    v for v in failed_delegations.values() if v.get('session_id')==sid)
                                    for sid in selection['session_ids'] if sid in ready], 'pending':sorted(pending_ids.intersection(selection['session_ids']))})
                            else:
                                requested_wait = selection
                        if name == 'delegate_task':
                            if not owns_verification and arguments.get('role') in {'code_reviewer', 'qa_engineer'}:
                                raise ToolInputError('Review and QA belong to verification owner ' + verification_owner)
                            if (run_context or {}).get('can_delegate') is False:
                                raise ToolInputError('Delegation is unavailable in this workflow context; no child started')
                            delegation_scope = arguments.pop('scope', 'subtask')
                            if delegation_scope not in ('subtask', 'whole_task'):
                                raise ToolInputError('delegate_task scope must be subtask or whole_task')
                            if arguments.get('role') not in available_roles(extra_tools):
                                raise ToolInputError('delegate_task requires an available specialist role')
                            if not isinstance(arguments.get('task'), str) or not arguments['task'].strip():
                                raise ToolInputError('delegate_task requires a nonempty task')
                            dependency_recovery = [child for child in failed_delegations.values()
                                if child.get('role') == arguments['role'] and child.get('resumable')
                                and not child.get('pending') and isinstance(child.get('session_id'), str)
                                and child.get('outcome', {}).get('reason') == 'workflow_turn_limit'
                                and arguments.get('depends_on') == [child['session_id']]]
                            if (len(dependency_recovery) == 1 and 'session_id' not in arguments
                                    and 'replaces_session_id' not in arguments and 'repository_path' not in arguments):
                                arguments['session_id'] = dependency_recovery[0]['session_id']
                                arguments.pop('depends_on')
                                _trace('child_continuation_selected', source='depends_on',
                                       session_id=arguments['session_id'])
                            assignment = arguments['task'].strip()
                            revision = arguments.get('revision')
                            if revision is not None:
                                if not isinstance(revision, str) or len(revision) != 40 or any(c not in '0123456789abcdefABCDEF' for c in revision):
                                    raise ToolInputError('revision must be a full commit SHA (40 hexadecimal characters). '
                                                         'Copy the exact value from git rev-parse HEAD or PR metadata head.sha.')
                                revision = revision.lower()
                                arguments['task'] += '\nTarget revision: ' + revision
                            arguments.pop('revision', None)
                            if (not assessment_key and delegation_scope == 'subtask'
                                    and arguments['role'] in {'qa_engineer', 'code_reviewer'}
                                    and not {'session_id', 'depends_on', 'replaces_session_id', 'repository_path'} & arguments.keys()):
                                target = revision or current_revision()
                                auto_continuation = select_verification_continuation(arguments['role'], assignment, target)
                                if auto_continuation:
                                    revision = target
                                    arguments['session_id'] = auto_continuation['session_id']
                                    _trace('child_continuation_selected', source='verification_no_progress',
                                           session_id=arguments['session_id'])
                            session_id = arguments.get('session_id')
                            if 'session_id' in arguments and (not isinstance(session_id, str)
                                    or child_sessions().get(session_id) != arguments['role']):
                                invalid_child_session = True
                                delegation_retry_role = arguments['role']
                                eligible_replacements = replacement_sessions()
                                replacements = [{'role': child['role'], 'replaces_session_id': child['session_id']}
                                    for child in failed_delegations.values()
                                    if child.get('role') == delegation_retry_role
                                    and child.get('continuation_unavailable')
                                    and child.get('session_id') in eligible_replacements]
                                raise ToolInputError('session_id must identify a known direct child of the selected role. '
                                    'Copy its returned sessionId. Omit session_id entirely for a new task.')
                            continued_key = next((key for key, value in failed_delegations.items()
                                if value.get('session_id') == session_id and key[0] == arguments['role']),
                                None) if session_id else None
                            continued_child = failed_delegations.get(continued_key, {})
                            recovering_child = enforce_child_recovery(continued_child, revision, assignment=assignment)
                            completed_child = (completed_delegations.get(session_id)
                                               if isinstance(session_id, str) else None)
                            if completed_child and completed_child['role'] != arguments['role']:
                                completed_child = None
                            if completed_child and revision and completed_child.get('outcome',{}).get('revision') != revision.lower():
                                raise ToolInputError('Completed child verified a different revision; start fresh verification without session_id')
                            # An explicit continuation owns that child's checkpoint even when
                            # the corrective instructions differ from the original assignment.
                            delegation_key = continued_key or ((arguments['role'], *assessment_key) if assessment_key
                                                             else (arguments['role'], assignment, *(identity or ())))
                            legacy_key = (arguments['role'], arguments['task'].strip())
                            if not assessment_key and not identity and delegation_key not in failed_delegations and legacy_key in failed_delegations:
                                delegation_key = legacy_key
                            running = failed_delegations.get(delegation_key)
                            if running and running.get('pending'):
                                delegation_key = None
                                raise ToolInputError('This subtask is already running; use await_tasks for '+
                                                     str(running['session_id'])+' instead of submitting it again')
                            # Durable children outlive this activation. Require
                            # enough work budget to submit before waiting on them.
                            if not completed_child and tool_seconds() < submission_budget:
                                if delegation_key in failed_delegations or any(
                                        value.get('session_id') == session_id
                                        for value in failed_delegations.values() if value.get('session_id')):
                                    delegation_key = None  # No attempt; preserve the existing checkpoint.
                                raise ToolInputError(f'Child not started: delegation needs at least {submission_budget} seconds '
                                                     'of work budget. Return evidence and remaining work.')
                            replacement = arguments.pop('replaces_session_id', None)
                            if replacement is not None:
                                replaced = next((key for key, value in failed_delegations.items()
                                    if key[0] == arguments['role'] and value.get('session_id') == replacement), None)
                                if (not isinstance(replacement, str) or replaced is None
                                        or (arguments.get('session_id') and not completed_child)
                                        or failed_delegations[replaced].get('resumable')
                                        or failed_delegations[replaced].get('pending')):
                                    delegation_key = None
                                    if replaced is not None and failed_delegations[replaced].get('resumable'):
                                        enforce_child_recovery(failed_delegations[replaced], revision)
                                    raise ToolInputError('Replacement requires a known non-resumable failed child '
                                                         'of the same role. Continue resumable work with session_id.')
                                delegation_key = replaced
                            lost = [value['session_id'] for key, value in failed_delegations.items()
                                    if key[0] == arguments['role'] and value.get('continuation_unavailable')
                                    and (session_id is None or value['session_id'] == session_id)]
                            previous = next((value for key, value in failed_delegations.items()
                                if key[0] == arguments['role'] and value.get('resumable')
                                and (key[1] != 'pr_readiness' or key == delegation_key)), {})
                            if lost and replacement is None and (session_id or not previous):
                                delegation_key = None
                                if running and running.get('session_id') in lost:
                                    lost = [running['session_id']]
                                replacements = [{'role': arguments['role'], 'replaces_session_id': sid}
                                                for sid in dict.fromkeys(lost)]
                                raise ToolInputError('Saved child sandbox unavailable: ' + ', '.join(lost) +
                                                     '. Reconcile saved evidence and prior effects before '
                                                     'submitting an explicit replacement.')
                            if previous.get('resumable') and not arguments.get('session_id') and replacement is None:
                                delegation_key = None
                                enforce_child_recovery(previous, revision)
                                continuation_args = {'role': arguments['role'], 'session_id': previous['session_id']}
                                if previous.get('outcome', {}).get('reason') == 'workflow_no_progress':
                                    raise ToolInputError('Child made no progress. Reconcile external effects and '
                                                         'local work in the saved session_id=' + previous['session_id'] +
                                                         '; give that session a concrete new instruction for remaining '
                                                         'work or report the blocker. Do not create a replacement sandbox')
                                raise ToolInputError('Continue the unfinished child using role and session_id=' +
                                                     previous['session_id'] + '; do not create a replacement sandbox')
                            task_text = arguments['task']
                            if revision is None and arguments.get('role') in {'code_reviewer', 'qa_engineer'}:
                                if requested_pull_request(user_context) is None:
                                    revision = last_clean_checkout(messages, tool_evidence)
                                revision = revision or current_revision()
                            if assessment_key:
                                task_text += ('\nRead the current PR head with pr_readiness using these acceptance criteria: '
                                              + json.dumps(requirements, ensure_ascii=False)
                                              + '. For an issues check, use the repository’s configured Sonar project key. '
                                                'Return failed checks and missing measurements for the implementation owner.')
                                arguments['_pr_assessment'] = True
                                if assessment_key[3]:
                                    revision = assessment_key[3]
                            scope_assignment = task_text + '\n' + publication_policy(role_config)
                            if user_updates:
                                scope_assignment += '\nAdditional user requirements:\n' + '\n'.join(user_updates.values())
                            checks = reusable_checks([*tool_evidence, *child_results.handoff_checks()], revision)
                            arguments = {**arguments, 'task': handoff_task(
                                task_text, user_context, role_config,
                                previous_attempt=failed_delegations.get(delegation_key), checks=checks)}
                            arguments['_scope_assignment'] = scope_assignment
                            if revision is not None:
                                arguments['_scope_revision'] = revision.lower()
                        if completed_child:
                            prior = failed_delegations.get(delegation_key)
                            if prior and prior.get('resumable') and prior.get('session_id') != session_id:
                                delegation_key = None
                                raise ToolInputError('Continue the resumable child with its existing session_id; '
                                                     'another completed session cannot replace it.')
                            if prior is None:
                                delegation_key = None
                            output = json.dumps({**completed_child, 'continuation_skipped': True,
                                'notice': 'This session already completed; no new work was executed. '
                                          'This is its previous verified result. For a new requirement or '
                                          'fresh verification, start a new task without session_id.'}, ensure_ascii=False)
                            _trace('delegation_result_reused', session_id=completed_child['sessionId'])
                            delegation_succeeded = True
                        elif name != 'await_tasks':
                            if name == 'delegate_task' and recovering_child:
                                child_recoveries[session_id] = child_recoveries.get(session_id, 0) + 1
                            correction_dispatched = bool(correction_children)
                            output = extra_tools[name]["call"](
                                arguments, timeout_seconds=tool_seconds(),
                                call_id=turn_id + ":" + tool_call["id"])
                            if name == REVIEW_CHECKPOINT and review_progress:
                                _trace('review_checkpoint',
                                       covered_files=len(review_progress.snapshot['covered_files']),
                                       decisions=len(review_progress.snapshot['decisions']),
                                       remaining_work=len(review_progress.snapshot['remaining_work']),
                                       tool_work_finished=review_progress.finished)
                    elif name in mcp_tools:
                        selected = mcp_tools[name]
                        if reviewer and selected['server'] == 'github' \
                                and selected['native_name'] == 'pull_request_review_write':
                            review_action = arguments.get('method')
                        if reviewer and selected['server'] == 'github' \
                                and selected['native_name'] == 'add_comment_to_pending_review':
                            review_action = 'comment'
                        if review_action is not None:
                            owner, repo, number = (arguments.get(key) for key in ('owner', 'repo', 'pullNumber'))
                            if not isinstance(owner, str) or not owner.strip() \
                                    or not isinstance(repo, str) or not repo.strip() \
                                    or type(number) is not int or number <= 0:
                                raise ToolInputError('Review operations require owner, repo and a positive pullNumber.')
                            if review_action == 'comment' and (arguments.get('subjectType') != 'LINE'
                                    or type(arguments.get('line')) is not int or arguments['line'] <= 0
                                    or arguments.get('side') not in ('LEFT', 'RIGHT')):
                                raise ToolInputError('Inline findings require subjectType=LINE, a positive diff line '
                                                     'and side=LEFT or RIGHT. Verify the position against the actual diff.')
                        if selected['server'] == 'cognee':
                            if not memory.enabled:
                                raise mcp_client.MCPToolError(
                                    'Project memory is unavailable; continue using current sources and tools.'
                                    if memory.dataset else
                                    'Project memory is skipped without an unambiguous project; '
                                    'continue using current sources and tools.')
                            if arguments.get('dataset_name', memory.dataset) != memory.dataset:
                                raise ToolInputError('Memory is scoped to this task project: ' + memory.dataset)
                            arguments['dataset_name'] = memory.dataset
                            if selected['native_name'] == 'recall':
                                memory.memory_progress(tool_read='requesting')
                        if selected['server'] == 'github' and (repo := github_read_repository_correction(
                                selected['native_name'], arguments, user_context, receipts=tool_evidence)):
                            _trace('github_pr_read_repository_reused', call_id=call_id,
                                   owner=arguments['owner'], repo=repo, tool=name)
                            arguments = {**arguments, 'repo': repo}
                        while True:
                            mcp_request = (name, json.dumps(arguments, sort_keys=True))
                            if mcp_request in round_mcp_errors:
                                raise mcp_client.MCPToolError(
                                    'Identical MCP call already failed in this batch; not executed again: '
                                    + round_mcp_errors[mcp_request])
                            try:
                                def call_native(native, params):
                                    if name == 'mcp__sonarqube__search_sonar_issues_in_projects':
                                        return mcp_client.call_tool(mcp_servers[selected['server']], native, params,
                                            timeout_seconds=tool_seconds(),
                                            on_result=lambda args, raw: capture_page(sonar_report, args, raw))
                                    if (selected['server'] == 'github' and selected['native_name'] in GITHUB_WRITES
                                            and native in {'get_commit', 'pull_request_read', 'list_pull_requests'}
                                            and (run_context or {}).get('publication_journal')):
                                        # Internal lookups must parse the complete JSON before tool output clipping.
                                        captured = []
                                        preview = mcp_client.call_tool(mcp_servers['github'], native, params,
                                            timeout_seconds=tool_seconds(), on_result=lambda _, raw: captured.append(raw))
                                        return captured[0] if captured else preview
                                    return mcp_client.call_tool(mcp_servers[selected['server']], native, params,
                                                                timeout_seconds=tool_seconds())

                                if name == 'mcp__github__create_pull_request':
                                    if 'mcp__github__list_pull_requests' not in mcp_tools:
                                        raise ToolInputError('PR creation needs list_pull_requests to verify its remote result')
                                if (selected['server'] == 'github' and selected['native_name'] in GITHUB_WRITES
                                        and (run_context or {}).get('publication_journal')):
                                    github_tools = {v['native_name'] for v in mcp_tools.values() if v['server'] == 'github'}
                                    output = github_publication(selected['native_name'], arguments, call_native, github_tools)
                                elif name == 'mcp__github__create_pull_request':
                                    output = create_or_find(arguments, call_native)
                                else:
                                    output = call_native(selected['native_name'], arguments)
                                break
                            except RuntimeError as exc:
                                if isinstance(exc, mcp_client.MCPToolError) and not isinstance(exc, mcp_client.MCPTransportError):
                                    round_mcp_errors[mcp_request] = str(exc)
                                    if (selected['server'] == 'github'
                                            and re.search(r'\b404\s+not found\b', str(exc), re.IGNORECASE)
                                            and tool_seconds() > 0
                                            and (repo := github_read_repository_correction(
                                                selected['native_name'], arguments, user_context))):
                                        _trace('github_pr_read_retry', call_id=call_id,
                                               owner=arguments['owner'], repo=repo, tool=name)
                                        arguments = {**arguments, 'repo': repo}
                                        continue
                                else:
                                    discovery_cache.invalidate(selected['server'])
                                if selected['server'] != 'cognee':
                                    raise
                                raise mcp_client.MCPToolError(
                                    'Project memory is unavailable; continue using current sources.') from None
                    else:
                        exported = (re.fullmatch(r'(?:/workspace/)?artifacts/([A-Za-z0-9][A-Za-z0-9._-]{0,199})',
                                                arguments['path'])
                                    if name == 'read_tool_output' and isinstance(arguments.get('path'), str) else None)
                        if exported:
                            if set(arguments) - {'path', 'offset', 'limit', 'session_id'}:
                                raise ToolInputError('Unexpected exported-artifact read arguments.')
                            output = read_child_artifact({**{k: v for k, v in arguments.items() if k != 'path'},
                                                          'name': exported[1]})
                        elif name == 'bash' and (run_context or {}).get('publication_journal'):
                            output = shell_publication(arguments, lambda params: execute_tool(
                                'bash', params, allowed, timeout_seconds=tool_seconds()))
                        elif name == 'run_checks':
                            output = execute_tool(name, arguments, allowed, timeout_seconds=tool_seconds(),
                                                  check_cache=check_cache, checkpoint_required=checkpoint_checks)
                        else:
                            output = execute_tool(name, arguments, allowed, timeout_seconds=tool_seconds())
                            if name in {'read_file', 'read_tool_output'}:
                                read_path = posixpath.normpath(arguments['path']).removeprefix('/workspace/')
                                for key in input_errors.copy():
                                    fixed_output = name == 'read_tool_output' and key[:2] == (name, 'ToolInputError')
                                    fixed_file = (name == 'read_file' and key[0] == name
                                                  and isinstance(key[2], tuple) and key[2][0] == read_path)
                                    if fixed_output or fixed_file:
                                        del input_errors[key]
                                        round_input_errors.discard(key)
                except (ToolInputError, ToolExecutionError, mcp_client.MCPToolError) as exc:
                    if isinstance(exc, PublicationBlocked):
                        publication_stop = exc
                    missing_output = isinstance(exc, SavedToolOutputUnavailable)
                    recovery_denied = isinstance(exc, _ChildRecoveryDenied)
                    pending_review_missing = (
                        review_action in {'comment', 'submit_pending'}
                        and isinstance(exc, mcp_client.MCPToolError)
                        and not isinstance(exc, mcp_client.MCPTransportError)
                        and 'no pending review found' in str(exc).casefold())
                    _trace("tool_error", round=round_number, name=name, call_id=call_id,
                           error_type=type(exc).__name__,
                           **_trace_payload('input', arguments),
                           arguments=(_trace_arguments(name, arguments) if isinstance(arguments, dict)
                                      else {'argument_type': type(arguments).__name__}),
                           error=('bash execution failed; details retained in tool result'
                                  if name == 'bash' and isinstance(exc, ToolExecutionError)
                                  else safe_value(str(exc), sensitive_values(arguments))),
                           recoverable=not recovery_denied)
                    copy_options = []
                    if 'copy_child_artifact' in extra_tools:
                        if name == 'bash' and unavailable_tool:
                            copy_options = child_results.artifact_catalog()
                        elif name == 'read_file' and isinstance(exc, ToolExecutionError):
                            path = arguments.get('path')
                            copy_options = [item for item in child_results.artifact_catalog()
                                            if path in {f"artifacts/{item['name']}", f"/workspace/artifacts/{item['name']}"}]
                    invalid_review_checkpoint = bool(review_progress and name == REVIEW_CHECKPOINT
                                                     and isinstance(exc, ToolInputError))
                    failed_file_read = (name == 'read_file' and isinstance(exc, ToolExecutionError)
                                        and isinstance(arguments.get('path'), str) and not copy_options)
                    if invalid_review_checkpoint:
                        next_step = 'Continue the review using the retained evidence. A progress checkpoint is optional.'
                    elif copy_options:
                        next_step = ('To deliver a received text file unchanged, call copy_child_artifact using '
                                     'the matching name and session_id from copyable_child_artifacts.')
                    elif unavailable_tool:
                        next_step = render_prompt('tools/unavailable')
                    elif missing_output:
                        next_step = ('Use the saved report or read_child_artifact for an exported child artifact. '
                                     'Verify any missing details at their source without repeating writes.')
                    elif failed_file_read:
                        next_step = ('Verify the path ' + repr(redact_text(arguments['path'])) +
                                     ' against the checkout or list its parent directory. '
                                     'Changing only the offset will not fix a missing file.')
                    elif recovery_denied:
                        next_step = ('Use the retained child report and any exported artifacts. Continue independent work '
                                     'within your capabilities, then report remaining work and the blocked child.')
                    elif continuation_args:
                        next_step = ('Use delegate_task with required_arguments and a task describing the concrete '
                                     'remaining work. Reconcile prior effects before repeating writes. If that work '
                                     'cannot proceed, return the saved evidence and blocker.')
                    elif replacements:
                        next_step = ('Read saved child evidence and check prior external effects. If replacement is needed, '
                                     'select the matching role and replaces_session_id and delegate only the remaining work. '
                                     'Omit session_id when creating the replacement.')
                    elif invalid_child_session:
                        next_step = ('Use only a session_id listed for the chosen role. For a new task, omit session_id. '
                                     'For a failed child whose sandbox is unavailable, choose a listed replaces_session_id.')
                    elif pending_review_missing:
                        next_step = ('Read get_reviews and get_review_comments for this PR before writing again. '
                                     'For a new finding, create or verify a pending draft on the current PR head '
                                     'before adding an inline comment. For an existing thread, use only the '
                                     'authorized thread operation after verifying that thread.')
                    else:
                        next_step = ('Correct the arguments or choose another permitted step. '
                                     'Inspect any partial effects before repeating a write. '
                                     'Do not claim success without verification.')
                    error_payload: dict[str, object] = {
                        "isError": True, "error": str(exc),
                    }
                    if invalid_review_checkpoint:
                        error_payload["code"] = "invalid_review_checkpoint"
                        error_payload["executed"] = False
                    if missing_output:
                        error_payload["code"] = exc.code
                    if getattr(exc, "retryable", None) is False:
                        error_payload["code"] = exc.code
                        error_payload["retryable"] = False
                    if recovery_denied:
                        error_payload["code"] = exc.code
                        error_payload["retryable"] = False
                        error_payload["session_id"] = exc.session_id
                        error_payload["executed"] = False
                        error_payload["recoveries_used"] = exc.used
                        error_payload["recovery_limit"] = exc.limit
                    if continuation_args:
                        error_payload["code"] = "child_continuation_required"
                        error_payload["executed"] = False
                        error_payload["required_arguments"] = continuation_args
                    if invalid_child_session:
                        error_payload["code"] = "invalid_child_session"
                        error_payload["executed"] = False
                    if replacements:
                        error_payload["code"] = "child_replacement_required"
                        error_payload["executed"] = False
                        if len(replacements) == 1:
                            error_payload["required_arguments"] = replacements[0]
                        else:
                            error_payload["replacement_candidates"] = replacements
                    if pending_review_missing:
                        error_payload["code"] = "pending_review_missing"
                    if isinstance(exc, mcp_client.MCPTransportError):
                        error_payload["outcome_unknown"] = True
                    if unavailable_tool:
                        error_payload["code"] = "tool_not_available"
                        error_payload["executed"] = False
                        error_payload["available_tools"] = names
                        error_payload["unfinished_children"] = [
                            {"role": child["role"], "session_id": child["session_id"],
                             "pending": bool(child.get("pending")),
                             "resumable": bool(child.get("resumable"))}
                            for child in failed_delegations.values() if child.get("session_id")
                        ]
                    if copy_options:
                        error_payload["copyable_child_artifacts"] = copy_options
                    error_payload["next_step"] = next_step
                    output = json.dumps(error_payload, ensure_ascii=False)
                    optional_mcp = name in mcp_tools and (mcp_tools[name]['server'] == 'cognee'
                        or mcp_servers[mcp_tools[name]['server']].get('optional', False))
                    if recovery_denied:
                        denied_recovery_calls += 1
                        repeated_recovery_denial |= exc.session_id in prior_recovery_denials
                        child_recovery_errors[exc.session_id] = str(exc)
                    elif not correction_children and not invalid_review_checkpoint and (
                            missing_output or failed_file_read or isinstance(exc, ToolInputError)
                            or isinstance(exc, mcp_client.MCPToolError)
                            and not isinstance(exc, mcp_client.MCPTransportError) and not optional_mcp):
                        detail = str(exc)[:400]
                        if failed_file_read:
                            path = posixpath.normpath(arguments['path']).removeprefix('/workspace/')
                            detail = (path, detail)
                        elif missing_output:
                            detail = arguments['path']
                        fingerprint = (name, type(exc).__name__, detail)
                        if fingerprint not in round_input_errors:
                            input_errors[fingerprint] = input_errors.get(fingerprint,0)+1
                            round_input_errors.add(fingerprint)
                        if (getattr(exc, 'retryable', None) is not False
                                and (failed_file_read or name in {'read_tool_output', 'read_child_artifact'})
                                and input_errors[fingerprint] >= RUNTIME['workflow']['max_no_progress']):
                            output_read_loop = ('Repeated read_file failure for ' + repr(redact_text(arguments['path']))
                                                if failed_file_read else str(exc))
                            _trace('tool_loop_detected', reason='output_read_errors', name=name)
                        elif getattr(exc,'retryable',None) is False or input_errors[fingerprint] >= RUNTIME['workflow']['max_no_progress']:
                            if unavailable_tool:
                                unavailable_blocker = str(exc)
                            else:
                                structural_blocker = str(exc)
                except (KeyError, TypeError, json.JSONDecodeError, ValueError) as exc:
                    _trace("tool_error", round=round_number, name=name,
                           call_id=call_id,
                           error_type=type(exc).__name__)
                    raise RuntimeError(f"invalid tool call: {exc}") from exc
                except Exception as exc:
                    _trace("tool_error", round=round_number, name=name,
                           call_id=call_id,
                           error_type=type(exc).__name__)
                    raise
                if delegation_key is not None:
                    expected_revision = revision or (run_context or {}).get('target_revision') or current_revision()
                    completed_child, resolution = child_results.record_response(
                        delegation_key, output, session_id=arguments.get('session_id'),
                        revision=expected_revision, require_evidence=state is not None)
                    delegation_succeeded = completed_child is not None
                    if not delegation_succeeded:
                        failed_id = failed_delegations[delegation_key].get('session_id')
                        if isinstance(failed_id, str):
                            updates_sent_to_child[failed_id] = len(user_updates)
                    if resolution:
                        _trace('child_reconciled', session_id=resolution['session_id'], revision=resolution['revision'])
                if (name == 'delegate_task' and delegation_scope == 'whole_task' and delegation_succeeded
                        and not failed_delegations
                        and isinstance(completed_child.get('outcome'), dict)
                        and completed_child['outcome'].get('status') == 'completed'
                        and isinstance(completed_child['outcome'].get('evidence'), list)
                        and any(isinstance(item, str) and item.strip()
                                for item in completed_child['outcome']['evidence'])):
                    delegated_work_finished = True
                    _trace('delegated_work_completed', session_id=completed_child['sessionId'])
                result_fields = {**_trace_payload('output', output, sensitive_values(arguments)),
                                 'output_chars': len(output)}
                _trace("tool_result", round=round_number, name=name, call_id=call_id,
                       elapsed_seconds=round(time.monotonic() - tool_started_at, 1),
                       **result_fields)
                model_output = (model_tool_output(output, save_tool_output)
                                if name in {'delegate_task', 'await_tasks'} else output)
                messages.append({"role": "tool", "tool_call_id": call_id, "content": model_output})
                receipt = observe_tool_result(name, arguments, output, call_id)
                if receipt:
                    record_receipt(receipt)
                memory.observe(call_id, name, arguments, model_output)
                if key := _inspection_key(name, arguments):
                    round_reads.append((key, hashlib.sha256(comparable_tool_output(name, output).encode()).digest()))
                if use_pi:
                    yield model_output
            if questions:
                prompts = [item['question'] for item in questions]
                _trace('waiting_for_user', count=len(questions))
                return save_result('\n'.join(prompts), 'blocked', 'user_input_required', {
                    'evidence': retained_receipts(messages, completed_delegations, tool_evidence),
                    'errors': [], 'remaining_work': prompts})
            if publication_stop:
                return save_result(str(publication_stop), 'blocked', publication_stop.reason, {
                    'evidence': retained_receipts(messages, completed_delegations, tool_evidence),
                    'errors': [str(publication_stop)], 'remaining_work': [str(publication_stop)]})
            if len(round_reads) == len(calls):
                unchanged = all(read_results.get(key) == digest for key, digest in round_reads)
                unchanged_read_rounds = unchanged_read_rounds + 1 if unchanged else 0
                files = {path for key, _ in round_reads if key[0] == 'shell_files' for path in key[1]}
                changed = any(key in read_results and read_results[key] != digest for key, digest in round_reads)
                if files - inspected_files or changed:
                    inspection_rounds = 0
                inspected_files.update(files)
                if files:
                    inspection_rounds += 1
                read_results.update(round_reads)
            else:
                unchanged_read_rounds = 0
                read_results.clear()
                inspection_rounds = 0
                inspected_files.clear()
            # Shell syntax varies. For PR repairs compare the actual checkout and
            # stable check results even when a command cannot be classified.
            if checkout:
                repair_rounds += 1
                new_checks = repair_check_count != len(pr_observations)
                if new_checks or repair_rounds in _INSPECTION_WARNING_ROUNDS or repair_rounds >= _MAX_INSPECTION_ROUNDS:
                    tree = pr_tree_digest(checkout['directory'], remaining_or_none())
                    if new_checks or not tree or tree != repair_tree:
                        repair_rounds = 0
                    repair_tree = tree
                    repair_check_count = len(pr_observations)
            tracking_checkout = checkout and repair_tree
            stalled = repair_rounds if tracking_checkout else inspection_rounds
            if stalled >= _MAX_INSPECTION_ROUNDS:
                _trace('tool_loop_detected', reason='inspection_loop', rounds=stalled)
                if any(value.get('pending') for value in failed_delegations.values()):
                    return wait_for_children()
                cause = 'no checkout changes or new PR checks' if tracking_checkout else 'repeated file inspections'
                detail = f'Loop detected after {stalled} rounds with {cause}.'
                return save_result(detail, 'blocked', 'inspection_loop', {
                    'evidence': report_receipts(), 'errors': [detail],
                    'remaining_work': ['Review the retained findings and supply a new action before continuing.']})
            if unchanged_read_rounds >= _MAX_UNCHANGED_READ_ROUNDS:
                _trace('tool_loop_detected', reason='unchanged_reads', rounds=unchanged_read_rounds)
                if any(value.get('pending') for value in failed_delegations.values()):
                    return wait_for_children()
            if role_config.get('_workflow_coordinator') and 'bash' not in allowed and all(
                    call.get('function', {}).get('name') == 'write_file' for call in calls):
                coordinator_write_rounds += 1
            else:
                coordinator_write_rounds = 0
            if coordinator_write_rounds >= _MAX_COORDINATOR_WRITE_ROUNDS:
                tool_loop_detected = True
                _trace('tool_loop_detected', reason='coordinator_file_writes', rounds=coordinator_write_rounds)
            blocker = structural_blocker or unavailable_blocker
            if requested_wait:
                return wait_for_children(report={'errors': [blocker]} if blocker else None)
            if output_read_loop and any(value.get('pending') for value in failed_delegations.values()):
                return wait_for_children(report={'errors': [output_read_loop]})
            if denied_recovery_calls == len(calls):
                stalled_children = failed_delegations and all(
                    child.get('session_id') in child_recovery_errors
                    and child.get('status') == 'blocked'
                    and (child.get('outcome') or {}).get('reason') in _LOOP_REASONS
                    for child in failed_delegations.values())
                if repeated_recovery_denial or stalled_children:
                    return partial_answer()
            if correction_children:
                if not correction_dispatched:
                    return blocked_tool_input(blocker or correction_blocker)
                correction_children = {}
            if blocker:
                if any(value.get('pending') for value in failed_delegations.values()):
                    return wait_for_children(report={'errors': [blocker]})
                if (unavailable_blocker and not structural_blocker and correction_blocker is None
                        and round_number < max_tool_rounds and tool_seconds() > min(30, turn_timeout / 2)):
                    correction_children = {child['session_id']: child['role'] for child in failed_delegations.values()
                        if child.get('session_id') and child.get('resumable') and not child.get('continuation_unavailable')
                        and can_delegate_child(child)}
                    if not correction_children:
                        correction_children = replacement_sessions()
                        correction_field = 'replaces_session_id'
                    if correction_children:
                        correction_blocker = unavailable_blocker
                        _trace('tool_permission_recovery', round=round_number, child_sessions=sorted(correction_children),
                               session_field=correction_field)
                        continue
                return blocked_tool_input(blocker)
            continue
        answer = message.get("content")
        report = None
        if state is not None:
            finish_reason = result['choices'][0].get('finish_reason')
            try:
                repair_evidence = report_receipts if invalid_results or repairing_checkpoint else None
                report = parse_result(answer, finish_reason, repair_evidence=repair_evidence)
                answer = report['answer']
            except ValueError as exc:
                invalid_results += 1
                reason = getattr(exc, 'code', str(exc))
                format_error = str(exc)
                _trace('final_result_invalid', round=round_number, attempt=invalid_results,
                       reason=reason, **({'detail': exc.detail} if hasattr(exc, 'detail') else {}),
                       content_chars=len(answer) if isinstance(answer, str) else 0,
                       finish_reason=finish_reason if finish_reason in
                           ('stop', 'length', 'tool_calls', 'content_filter') else 'unknown')
                # Preserve even the failed correction in the resumable checkpoint.
                messages.append({'role': 'assistant', **message})
                # A malformed working reply is not a finalization boundary.
                # Give a no-progress child one opportunity for reconciliation
                # under the same delegation permissions and remaining budget.
                if (not forced_final and not incomplete_results and round_number < max_tool_rounds
                        and tool_seconds() >= submission_budget
                        and any(child.get('resumable') and not child.get('pending')
                                and child.get('outcome', {}).get('reason') == 'workflow_no_progress'
                                and not model_outage_recovery(child)
                                and child.get('session_id') not in child_recovery_errors
                                and can_delegate_child(child) for child in failed_delegations.values())):
                    incomplete_results += 1
                    invalid_results = 0
                    request_child_reconciliation()
                    continue
                final_validation_error = 'model returned an invalid final result: ' + reason
                if forced_final and reason == 'truncated_result' and not answer:
                    return partial_answer()
                time_left = deadline - time.monotonic()
                round_duration = remaining - time_left
                # A child already supplies the incomplete outcome and its receipts.
                # Keep them when a format retry has less time than the reply it must repair.
                if (invalid_results >= 2 or time_left <= 0
                        or (forced_final and failed_delegations and time_left < round_duration)):
                    return partial_answer()
                continue
            if invalid_results or repairing_checkpoint:
                final_validation_error = None
                _trace('final_result_recovered', round=round_number)
        elif not isinstance(answer, str) or not answer.strip():
            if forced_final:
                return partial_answer()
            raise RuntimeError("model endpoint returned an empty answer")
        if output_read_loop:
            return partial_answer(answer, report)
        if report and report['status'] in {'blocked', 'failed'}:
            memory.run_complete = False
            return save_result(answer, report['status'], 'agent_reported', report)
        if failed_delegations:
            if report and report['status'] == 'partial':
                can_resume = (not forced_final and tool_seconds() > min(30, turn_timeout / 2)
                    and any(can_delegate_child(child) for child in recoverable_children()))
                if not can_resume:
                    return partial_answer(answer, report)
            if forced_final:
                return partial_answer(report=report)
            if not any(value.get('resumable') for value in failed_delegations.values()):
                return partial_answer(report=report)
            incomplete_results += 1
            if incomplete_results >= 2:
                return partial_answer(report=report)
            request_child_reconciliation()
            continue
        _trace("assistant_answer", round=round_number, content=answer.strip())
        if remaining_or_none() is None:
            _trace('turn_partial', reason='turn_deadline_exhausted',
                   round=round_number)
            return partial_answer(answer, report)
        if (repairing_checkpoint or delegated_work_finished or review_progress and review_progress.finished) and report and report['status'] == 'partial':
            memory.run_complete = False
            return save_result(answer, 'partial', 'agent_reported', report)
        if forced_final and not (report and report['status'] == 'completed'
                                 and report['evidence'] and not model_failure):
            _trace('turn_partial', reason='work_budget_exhausted',
                   round=round_number)
            return partial_answer(answer, report)
        if report and report['status'] == 'partial':
            memory.run_complete = False
            return save_result(answer, 'partial', 'agent_reported', report)
        return save_result(answer.strip(), 'completed', 'answer_returned', report)
    return partial_answer()


def main() -> None:
    try:
        role_config = json.loads(os.getenv("HARNESS_ROLE_JSON", "{}"))
        print(run_http(sys.stdin.read(), role_config), flush=True)
    except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as exc:
        print(f"HTTP harness failed: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
