"""Validate Pi tool callbacks and record tool results for AX."""

import hashlib
import json
import posixpath
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from popot_agents import progress, tools
from popot_agents.progress import redact_text
from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import RUNTIME
from popot_agents.telemetry import payload_attributes, safe_value, sensitive_values
from popot_agents.tools import (
    SavedToolOutputUnavailable,
    ToolExecutionError,
    ToolInputError,
    same_clone_origin,
    save_tool_output,
    workspace_path,
)
from popot_agents.work_evidence import (
    comparable_tool_output,
    file_read_command,
    observe_tool_result,
)

from . import child_tasks, mcp_client, operator_progress, turn_result
from .child_tasks import _LOOP_REASONS, _ChildRecoveryDenied
from .context import model_tool_output
from .delegation_policy import check_publication_owner
from .final_result import retained_receipts
from .pr_publication import create_or_find
from .publication_journal import (
    GITHUB_WRITES,
    PublicationBlocked,
    github_publication,
    shell_publication,
)
from .review_progress import NAME as REVIEW_CHECKPOINT
from .sonar_report import capture_page
from .verification import requested_pull_request

# Only known reads are exempt. Shell and check commands can change a checkout.
_READ_ONLY_TOOLS = {
    'read_skill', 'web_search', 'web_fetch',
    'calculate', 'utc_time', 'read_file', 'read_tool_output', 'read_child_artifact', 'pr_readiness',
    'mcp__git__git_status', 'mcp__git__git_diff_unstaged', 'delegate_task', 'await_tasks',
}

_INSPECTION_TOOLS = {
    'read_skill', 'web_search', 'web_fetch',
    'read_file', 'read_tool_output', 'read_child_artifact', 'pr_readiness',
    'mcp__git__git_status', 'mcp__git__git_diff_unstaged',
    'mcp__github__get_commit', 'mcp__github__get_file_contents',
    'mcp__github__get_code_scanning_alert', 'mcp__github__list_code_scanning_alerts',
    'mcp__github__list_dependabot_alerts', 'mcp__github__list_secret_scanning_alerts',
    'mcp__sonarqube__search_security_hotspots', 'mcp__sonarqube__search_sonar_issues_in_projects',
    'mcp__sonarqube__get_project_quality_gate_status',
}


def _system_file_read(arguments):
    if not (reader := file_read_command(arguments)):
        return False
    path = tools.command_env()['PATH']
    return all(shutil.which(name, path=path) in {'/bin/' + name, '/usr/bin/' + name}
               for name in ('bash', reader))


def _observation_digest(name, arguments, output):
    """Compare visible output for guidance only. Never infer shell effects or skip calls."""
    if name not in _INSPECTION_TOOLS and name != 'bash' and not (
            name == 'mcp__github__pull_request_read' and arguments.get('method') in (
                'get', 'get_check_runs', 'get_comments', 'get_review_comments', 'get_reviews')):
        return None
    content = comparable_tool_output(name, output)
    if name != 'bash' or content.strip() in {'', 'exit_code=0'}:
        # Keep distinct paths and silent commands separate even when their output matches.
        content = json.dumps([arguments, content], sort_keys=True)
    return hashlib.sha256((name + '\0' + content).encode()).digest()


def _local_read_batch(calls):
    if len(calls) < 2:
        return {}
    reads = {}
    for call in calls:
        try:
            call_id = call['id']
            function = call['function']
            if function['name'] != 'read_file' or not isinstance(call_id, str) or not call_id or call_id in reads:
                return {}
            arguments = json.loads(function['arguments'])
        except (KeyError, TypeError, ValueError):
            return {}
        if not isinstance(arguments, dict) or not isinstance(arguments.get('path'), str):
            return {}
        reads[call_id] = arguments
    return reads


def _trace_payload(side, value, extra_secrets=()):
    attrs = payload_attributes(side, value, extra_secrets=extra_secrets)
    return {side: json.loads(attrs[side + '.value']),
            **{key.removeprefix('popot.').replace('.', '_'): value
               for key, value in attrs.items() if key.startswith('popot.' + side + '.')}}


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


@dataclass
class ToolCall:
    name: str | None = None
    call_id: str | None = None
    arguments: dict = field(default_factory=dict)
    identity: tuple = ()
    delegation_key: tuple | None = None
    completed_child: dict | None = None
    delegation_succeeded: bool = False
    delegation_scope: str = 'subtask'
    continuation_args: dict | None = None
    replacements: list = field(default_factory=list)
    invalid_child_session: bool = False
    review_action: str | None = None
    unavailable_tool: bool = False
    directory_corrected: bool = False
    revision: str | None = None
    names: list = field(default_factory=list)


def resume_read(session, pause):
    """Retry only the interrupted read in the last exchange, preserving tool order."""
    call_id = pause['retry_read']
    start = next((i for i in reversed(range(len(session.messages)))
                  if session.messages[i]['role'] == 'assistant'), None)
    if start is None:
        return
    calls = [c for c in session.messages[start].get('tool_calls', []) if c.get('id') == call_id]
    replies = [i for i in range(start + 1, len(session.messages))
               if session.messages[i].get('tool_call_id') == call_id]
    if len(calls) != 1 or len(replies) != 1:
        return
    name = calls[0]['function']['name']
    if name in session.extra_tools:
        return
    if name != 'pr_readiness' and not mcp_client.resumable_read(session.mcp_tools.get(name)):
        return
    batch = ToolBatch(session, pause['round'] - 1, None, None, {})
    batch.invoke(calls[0], False)
    session.messages[replies[0]] = session.messages.pop()
    if batch.offline:
        return turn_result.wait_for_network(session, pause['round'], *batch.offline)


class ToolBatch:
    def __init__(self, session, round_number, plan, plan_error, reads):
        self.session = session
        self.round_number = round_number
        self.plan = plan
        self.plan_error = plan_error
        self.reads = reads
        self.round_input_errors = set()
        self.round_mcp_errors = {}
        self.offline = None
        self.publication_stop = None
        self.prior_recovery_denials = set(session.child_recovery_errors)
        self.denied_recovery_calls = 0
        self.repeated_recovery_denial = False
        self.exhausted_inputs = []

    def execute(self, reply, calls):  # NOSONAR (S3776)
        session = self.session
        dispatch = yield reply
        if self.reads:
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.futures = {cid: pool.submit(session.read_local, args) for cid, args in self.reads.items()}
        while dispatch is not None:
            tool_call, rejected = dispatch
            if session.remaining_or_none() is None:
                progress.trace_event('turn_partial', reason='turn_deadline_exhausted',
                       round=self.round_number)
                session.complete_tool_exchange()
                return turn_result.partial_answer(session)
            if isinstance(tool_call, dict) and isinstance(tool_call.get('id'), str):
                skip_reason = skip_detail = None
                if reply.finish_reason == 'length':
                    skip_reason = 'truncated_arguments'
                    skip_detail = 'The response hit the token limit. Reissue the tool call with complete arguments.'
                elif session.questions and (tool_call.get('function') or {}).get('name') != 'ask_user':
                    skip_reason = 'user_input_required'
                    skip_detail = 'Paused for user input. This action was not executed.'
                elif self.offline:
                    skip_reason = 'waiting_for_network'
                    skip_detail = 'Skipped during network outage. Reissue if still needed.'
                elif self.publication_stop:
                    skip_reason = self.publication_stop.reason
                    skip_detail = str(self.publication_stop)
                elif session.output_read_loop:
                    skip_reason = 'output_read_loop'
                    skip_detail = 'Tools stopped after repeated output-read errors; return the final report.'
                if skip_reason:
                    skipped = json.dumps({'isError': True, 'executed': False, 'error': skip_detail})
                    session.messages.append({'role': 'tool', 'tool_call_id': tool_call['id'], 'content': skipped})
                    progress.trace_event('tool_skipped', round=self.round_number, call_id=tool_call['id'], reason=skip_reason)
                    dispatch = yield skipped
                    continue
            dispatch = yield self.invoke(tool_call, rejected)
        return self.finish(calls)

    def invoke(self, tool_call, rejected):  # NOSONAR (S3776)
        session = self.session
        call = ToolCall()
        may_write = system_reader = False
        tool_started_at = time.monotonic()
        try:
            function = tool_call["function"]
            call.name = function["name"]
            call.call_id = tool_call["id"]
            if not isinstance(call.name, str) or not isinstance(call.call_id, str) or not call.call_id:
                raise ValueError("tool name and call ID must be nonempty strings")
            if self.plan_error:
                raise self.plan_error
            if call.name not in session.extra_tools and call.name not in session.mcp_tools and call.name not in session.allowed:
                call.unavailable_tool = True
                call.names = sorted(set(session.extra_tools) | set(session.mcp_tools) | set(session.allowed))
                raise ToolInputError(f"tool is not allowed: {call.name}. Available tools: {', '.join(call.names)}")
            try:
                call.arguments = json.loads(function.get("arguments"))
            except (json.JSONDecodeError, TypeError) as exc:
                raise ToolInputError("tool arguments must be valid JSON encoding an object") from exc
            if not isinstance(call.arguments, dict):
                raise ToolInputError("tool arguments must be an object")
            if rejected:
                raise ToolInputError('Pi rejected the tool call before execution.')
            if call.name == 'project_inspect' and session.role_config.get('_ax_role') == 'project_operator':
                call.arguments = operator_progress.holmes_request(session, call.arguments)
            if self.plan:
                self.plan.resolve(call.arguments)
                function['arguments'] = json.dumps(call.arguments, ensure_ascii=False)
            if session.checkout and call.name == 'bash' and not {'directory', 'workdir'} & call.arguments.keys():
                call.arguments['directory'] = session.checkout['directory']
            if session.checkout and call.name == 'run_checks' and call.arguments.get('directory', '.') in ('.', './'):
                call.arguments['directory'] = session.checkout['directory']
                session.memory.correction_attempts += 1
                call.directory_corrected = True
                progress.trace_event('check_directory_corrected', call_id=call.call_id)
            if (session.checkout and call.name == 'git_clone' and 'commit_sha' not in call.arguments
                    and call.arguments.get('directory') != session.checkout['directory']
                    and isinstance(call.arguments.get('url'), str)
                    and same_clone_origin(call.arguments['url'], 'https://github.com/' + session.checkout['repository'])):
                call.arguments['commit_sha'] = session.checkout['pr_head_at_setup']
            check_publication_owner(call.name, call.arguments, session.run_context, needs_readback=session.needs_readback)
            if session.tool_seconds() <= 0:
                raise ToolInputError('Tool not executed: time reserved for the final answer.')
            progress.trace_event("tool_call", round=self.round_number, name=call.name,
                   call_id=tool_call["id"],
                   arguments=_trace_arguments(call.name, call.arguments),
                   **_trace_payload('input', call.arguments))
            # Resolve the executable before a workspace command can change its own path.
            system_reader = call.name == 'bash' and _system_file_read(call.arguments)
            may_write = call.name not in _READ_ONLY_TOOLS and not mcp_client.resumable_read(session.mcp_tools.get(call.name))
            if (may_write and not session.checkout and (session.run_context or {}).get('target_revision')
                    and call.name != 'ask_user' and not (call.name == 'git_clone' and 'assigned_pr' in call.arguments)
                    and session._can_checkout_pr()):
                raise ToolInputError('Verify the assigned SHA with git_clone(assigned_pr=true) before changes or shell access.')
            if call.name in session.extra_tools:
                output = child_tasks.invoke(session, call)
                if call.name == 'project_inspect' and session.role_config.get('_ax_role') == 'project_operator':
                    operator_progress.record_holmes(session, call.arguments, output)
            elif call.name in session.mcp_tools:
                output = self.call_mcp(call)
            else:
                output = self.call_local(call)
        except (ToolInputError, ToolExecutionError, mcp_client.MCPToolError) as exc:
            selected = session.mcp_tools.get(call.name)
            service = exc.args[0] if isinstance(exc, tools.ReadinessOffline) else None
            if (isinstance(exc, mcp_client.MCPToolError) and (session.run_context or {}).get('network_recovery')
                    and mcp_client.resumable_read(selected)):
                service = mcp_client.offline_service(selected['server'], session.mcp_servers, exc)
            if service:
                self.offline = (service, call.call_id)
                output = json.dumps({'isError': True, 'error': 'Read interrupted by network outage.'})
                session.messages.append({'role': 'tool', 'tool_call_id': call.call_id, 'content': output})
                return output
            output = self.failure(call, exc)
        except (KeyError, TypeError, ValueError) as exc:
            progress.trace_event("tool_error", round=self.round_number, name=call.name,
                   call_id=call.call_id,
                   error_type=type(exc).__name__)
            raise RuntimeError(f"invalid tool call: {exc}") from exc
        except Exception as exc:
            progress.trace_event("tool_error", round=self.round_number, name=call.name,
                   call_id=call.call_id,
                   error_type=type(exc).__name__)
            raise
        if may_write and not (system_reader and output.startswith('exit_code=0\n')):
            if call.name != 'run_checks':
                session.check_cache.clear()
            session.implementation_possible = True
        if self.plan and call.identity:
            self.plan.record(call.identity[0], output)
        if call.delegation_key is not None:
            expected_revision = call.revision or (session.run_context or {}).get('target_revision') or session.current_revision()
            call.completed_child, resolution = session.child_results.record_response(
                call.delegation_key, output, session_id=call.arguments.get('session_id'),
                revision=expected_revision, require_evidence=session.state is not None)
            call.delegation_succeeded = call.completed_child is not None
            if not call.delegation_succeeded:
                failed_id = session.child_results.failed[call.delegation_key].get('session_id')
                if isinstance(failed_id, str):
                    session.updates_sent_to_child[failed_id] = len(session.user_updates)
            if resolution:
                progress.trace_event('child_reconciled', session_id=resolution['session_id'], revision=resolution['revision'])
        if call.delegation_succeeded:
            session.reconciliation_requested = False
        result_fields = {**_trace_payload('output', output, sensitive_values(call.arguments)),
                         'output_chars': len(output)}
        progress.trace_event("tool_result", round=self.round_number, name=call.name, call_id=call.call_id,
               elapsed_seconds=round(time.monotonic() - tool_started_at, 1),
               **result_fields)
        model_output = (model_tool_output(output, save_tool_output)
                        if call.name in {'delegate_task', 'await_tasks'} else output)
        session.messages.append({"role": "tool", "tool_call_id": call.call_id, "content": model_output})
        receipt = observe_tool_result(call.name, call.arguments, output, call.call_id)
        if receipt:
            if call.name == 'run_checks':
                session.git_checks.bind_receipt(receipt, call.arguments)
            session.record_receipt(receipt)
        session.memory.checkout_directory = (getattr(session, 'checkout', None) or {}).get('directory')
        session.memory.observe(call.call_id, call.name, call.arguments, model_output)
        if call.name == 'utc_time':
            # Reading the clock neither advances nor repeats an inspection.
            return model_output
        digest = _observation_digest(call.name, call.arguments, output)
        if digest is None:
            session.read_results.clear()
            session.repeated_results = 0
        elif digest in session.read_results:
            session.repeated_results += 1
        else:
            session.read_results.add(digest)
        return model_output

    def call_mcp(self, call):  # NOSONAR (S3776)
        session = self.session
        selected = session.mcp_tools[call.name]
        if session.reviewer and selected['server'] == 'github' \
                and selected['native_name'] == 'pull_request_review_write':
            call.review_action = call.arguments.get('method')
        if session.reviewer and selected['server'] == 'github' \
                and selected['native_name'] == 'add_comment_to_pending_review':
            call.review_action = 'comment'
        if call.review_action is not None:
            owner, repo, number = (call.arguments.get(key) for key in ('owner', 'repo', 'pullNumber'))
            if not isinstance(owner, str) or not owner.strip() \
                    or not isinstance(repo, str) or not repo.strip() \
                    or type(number) is not int or number <= 0:
                raise ToolInputError('Review operations require owner, repo and a positive pullNumber.')
            if call.review_action == 'comment' and (call.arguments.get('subjectType') != 'LINE'
                    or type(call.arguments.get('line')) is not int or call.arguments['line'] <= 0
                    or call.arguments.get('side') not in ('LEFT', 'RIGHT')):
                raise ToolInputError('Inline findings require subjectType=LINE, a positive diff line '
                                     'and side=LEFT or RIGHT. Verify the position against the actual diff.')
        if selected['server'] == 'cognee':
            if not session.memory.enabled:
                raise mcp_client.MCPToolError(
                    'Project memory is unavailable; continue using current sources and tools.'
                    if session.memory.dataset else
                    'Project memory is skipped without an unambiguous project; '
                    'continue using current sources and tools.')
            dataset = call.arguments.setdefault('dataset_name', session.memory.dataset)
            if dataset not in session.memory.datasets_for(selected['native_name']):
                raise ToolInputError('Memory is scoped to this task project: ' + session.memory.dataset)
            if selected['native_name'] == 'recall':
                session.memory.memory_progress(tool_read='requesting')
        mcp_request = (call.name, json.dumps(call.arguments, sort_keys=True))
        digest = hashlib.sha256(mcp_request[1].encode()).hexdigest()
        failure, count = session.input_errors.get((call.name, 'MCPToolError', digest), (None, 0))
        if count >= RUNTIME['workflow']['max_no_progress']:
            # Another decision is allowed, but do not resend a rejected external operation.
            progress.trace_event('tool_skipped', round=self.round_number, call_id=call.call_id,
                                 reason='repeated_mcp_error')
            raise mcp_client.MCPToolError(failure)
        if mcp_request in self.round_mcp_errors:
            raise mcp_client.MCPToolError(
                'Identical MCP call already failed in this batch; not executed again: '
                + self.round_mcp_errors[mcp_request])
        try:
            def call_native(native, params):
                if (session.role_config.get('_ax_role') == 'project_operator'
                        and call.name in {'mcp__evals__run_runtime_evals', 'mcp__evals__read_eval_report'}):
                    return operator_progress.call(session, native, params)
                if call.name == 'mcp__sonarqube__search_sonar_issues_in_projects':
                    return mcp_client.call_tool(session.mcp_servers[selected['server']], native, params,
                        timeout_seconds=session.tool_seconds(),
                        on_result=lambda args, raw: capture_page(session.sonar_report, args, raw))
                if (selected['server'] == 'github' and selected['native_name'] in GITHUB_WRITES
                        and native in {'get_commit', 'pull_request_read', 'list_pull_requests'}
                        and (session.run_context or {}).get('publication_journal')):
                    # Internal lookups must parse the complete JSON before tool output clipping.
                    captured = ""
                    def capture_result(_, raw):
                        nonlocal captured
                        captured = raw
                    mcp_client.call_tool(session.mcp_servers['github'], native, params,
                        timeout_seconds=session.tool_seconds(), on_result=capture_result)
                    return captured
                return mcp_client.call_tool(session.mcp_servers[selected['server']], native, params,
                                            timeout_seconds=session.tool_seconds())

            if (call.name == 'mcp__github__create_pull_request'
                    and 'mcp__github__list_pull_requests' not in session.mcp_tools):
                raise ToolInputError('PR creation needs list_pull_requests to verify its remote result')
            if (selected['server'] == 'github' and selected['native_name'] in GITHUB_WRITES
                    and (session.run_context or {}).get('publication_journal')):
                github_tools = {v['native_name'] for v in session.mcp_tools.values() if v['server'] == 'github'}
                output = github_publication(selected['native_name'], call.arguments, call_native, github_tools)
            elif call.name == 'mcp__github__create_pull_request':
                output = create_or_find(call.arguments, call_native)
            else:
                output = call_native(selected['native_name'], call.arguments)
        except RuntimeError as exc:
            if isinstance(exc, mcp_client.MCPToolError) and not isinstance(exc, mcp_client.MCPTransportError):
                self.round_mcp_errors[mcp_request] = str(exc)
            else:
                session.discovery_cache.invalidate(selected['server'])
            if selected['server'] != 'cognee':
                raise
            raise mcp_client.MCPToolError(
                'Project memory is unavailable; continue using current sources.') from None
        for key in session.input_errors.copy():
            if key[0] == call.name:
                del session.input_errors[key]
                self.round_input_errors.discard(key)
        return output

    def read_workspace(self, call):
        session = self.session
        try:
            if self.reads:
                return self.futures[call.call_id].result()
            return tools.execute_tool(call.name, call.arguments, session.allowed, timeout_seconds=session.tool_seconds())
        except tools.MissingWorkspaceFile as missing:
            path = call.arguments['path']
            directory = (session.checkout or {}).get('directory')
            parts = path.split('/')
            if (not directory or parts[0] in {'', directory, 'artifacts', '.tool-results'}
                    or '..' in parts or posixpath.normpath(path) != path):
                raise
            candidate = posixpath.join(directory, path)
            corrected = {**call.arguments, 'path': candidate}
            session.memory.correction_attempts += 1
            try:
                output = tools.execute_tool('read_file', corrected, session.allowed, timeout_seconds=session.tool_seconds())
            except (ToolInputError, ToolExecutionError):
                raise missing from None
            call.arguments = corrected
            session.memory.corrections += 1
            progress.trace_event('checkout_read_recovered', call_id=call.call_id, path=redact_text(candidate))
            return f'[Read from PR checkout: {json.dumps(candidate)}]\n{output}'

    def call_local(self, call):  # NOSONAR (S3776)
        session = self.session
        if call.name == 'bash':
            session.git_checks.before_shell(session, call)
        exported = (re.fullmatch(r'(?:/workspace/)?artifacts/([A-Za-z0-9][A-Za-z0-9._-]{0,199})',
                                call.arguments['path'])
                    if call.name == 'read_tool_output' and isinstance(call.arguments.get('path'), str) else None)
        if exported:
            if set(call.arguments) - {'path', 'offset', 'limit', 'session_id'}:
                raise ToolInputError('Unexpected exported-artifact read arguments.')
            output = session.read_child_artifact({**{k: v for k, v in call.arguments.items() if k != 'path'},
                                          'name': exported[1]})
        elif call.name == 'read_file':
            return self.read_workspace(call)
        elif call.name == 'bash':
            def execute_shell(params):
                return tools.execute_tool('bash', params, session.allowed, timeout_seconds=session.tool_seconds(),
                                          temporary_shell=session.temporary_shell)
            if (session.run_context or {}).get('publication_journal'):
                output = shell_publication(call.arguments, execute_shell,
                    before_push=lambda cwd, sha: session.git_checks.before_push(session, call.call_id, cwd, sha))
            else:
                output = execute_shell(call.arguments)
        elif call.name == 'git_clone' and 'assigned_pr' in call.arguments:
            if len(call.arguments) != 1 or call.arguments['assigned_pr'] is not True:
                raise ToolInputError('Use assigned_pr=true alone or supply url and directory.')
            return session.checkout_pr(call.call_id)
        elif call.name == 'pr_readiness':
            if session.assessment_stage:
                if set(call.arguments) - {'wait_for_ci', 'include_gaps'} or not session.can_assess_pr:
                    raise ToolInputError('The assignment fixes the PR and scope. Only wait_for_ci and include_gaps are optional.')
                requirements = session.requirements
                call.arguments.update(repository=requirements['repository'], number=requirements['pullRequest'],
                                      coverage_scope=requirements['coverage_scope'],
                                      minimum_coverage=requirements['minimum_coverage'],
                                      sonar_project='', discover_sonar_project=requirements['issues'])
            if (session.requirements or {}).get('require_gitguardian'):
                call.arguments['require_gitguardian'] = True
            recovery = bool((session.run_context or {}).get('network_recovery'))
            watch = getattr(session, 'ci_watch', None)
            if call.arguments.get('background') is True:
                if watch and not watch.matches(call.arguments):
                    raise ToolInputError('Join the active CI watch before starting a different one')
                if not watch:
                    session.ci_watch = tools.ReadinessWatch(call.call_id, call.arguments, session.allowed,
                                                            session.tool_seconds(), recovery)
                return session.ci_watch.pending
            if watch and call.arguments.get('wait_for_ci') is True and watch.matches(call.arguments):
                try:
                    return watch.collect(session.tool_seconds())
                finally:
                    session.release_ci()
            output = tools.execute_tool(call.name, call.arguments, session.allowed, timeout_seconds=session.tool_seconds(),
                                        network_recovery=recovery)
        elif call.name == 'run_checks':
            output = tools.execute_tool(call.name, call.arguments, session.allowed, timeout_seconds=session.tool_seconds(),
                                        check_cache=session.check_cache)
            if call.directory_corrected:
                session.memory.corrections += 1
        else:
            output = tools.execute_tool(call.name, call.arguments, session.allowed, timeout_seconds=session.tool_seconds())
            if call.name == 'git_clone' and session.git_checks.profiles:
                if info := session.git_checks.inspect_checkout(session, call.arguments['directory']):
                    output += '\n' + json.dumps(info)
            if call.name in {'git_clone', 'write_file'}:
                session.repository_context = ''
            if session.checkout and call.name == 'write_file':
                relative = posixpath.relpath(workspace_path(call.arguments['path']),
                                            workspace_path(session.checkout['directory']))
                if relative.startswith('../'):
                    output += ('\nOutside the checkout. Path from the default Bash directory: '
                               + json.dumps(relative) + '. Saving a script does not execute it. '
                               'Apply intended edits separately from checks.')
            if call.name == 'read_tool_output':
                for key in session.input_errors.copy():
                    if key[:2] == (call.name, 'ToolInputError'):
                        del session.input_errors[key]
                        self.round_input_errors.discard(key)
        return output

    def failure(self, call, exc):  # NOSONAR (S3776)
        session = self.session
        if isinstance(exc, PublicationBlocked):
            self.publication_stop = exc
        missing_output = isinstance(exc, SavedToolOutputUnavailable)
        recovery_denied = isinstance(exc, _ChildRecoveryDenied)
        pending_review_missing = (
            call.review_action in {'comment', 'submit_pending'}
            and isinstance(exc, mcp_client.MCPToolError)
            and not isinstance(exc, mcp_client.MCPTransportError)
            and 'no pending review found' in str(exc).casefold())
        progress.trace_event("tool_error", round=self.round_number, name=call.name, call_id=call.call_id,
               error_type=type(exc).__name__,
               **_trace_payload('input', call.arguments),
               arguments=(_trace_arguments(call.name, call.arguments) if isinstance(call.arguments, dict)
                          else {'argument_type': type(call.arguments).__name__}),
               error=('bash execution failed; details retained in tool result'
                      if call.name == 'bash' and isinstance(exc, ToolExecutionError)
                      else safe_value(str(exc), sensitive_values(call.arguments))),
               recoverable=not recovery_denied)
        copy_options = []
        if 'copy_child_artifact' in session.extra_tools:
            if call.name == 'bash' and call.unavailable_tool:
                copy_options = session.child_results.artifact_catalog()
            elif call.name == 'read_file' and isinstance(exc, ToolExecutionError):
                path = call.arguments.get('path')
                copy_options = [item for item in session.child_results.artifact_catalog()
                                if path in {f"artifacts/{item['name']}", f"/workspace/artifacts/{item['name']}"}]
        invalid_review_checkpoint = bool(session.review_progress and call.name == REVIEW_CHECKPOINT
                                         and isinstance(exc, ToolInputError))
        failed_file_read = (call.name == 'read_file' and isinstance(exc, ToolExecutionError)
                            and isinstance(call.arguments.get('path'), str) and not copy_options)
        if invalid_review_checkpoint:
            next_step = 'Continue the review using the retained evidence. A progress checkpoint is optional.'
        elif copy_options:
            next_step = ('To deliver a received text file unchanged, call copy_child_artifact using '
                         'the matching name and session_id from copyable_child_artifacts.')
        elif call.unavailable_tool:
            next_step = render_prompt('tools/unavailable')
        elif missing_output:
            next_step = ('Use the saved report or read_child_artifact for an exported child artifact. '
                         'Verify any missing details at their source without repeating writes.')
        elif failed_file_read:
            path = posixpath.normpath(call.arguments['path'])
            next_step = (f'Check {redact_text(path)!r} or list its parent directory. '
                         'Continue independent work if the file is unavailable.')
            if session.checkout and path.split('/')[0] not in {'', '.', '..', session.checkout['directory']}:
                candidate = posixpath.join(session.checkout['directory'], path)
                next_step += (' For a file created in the default Bash directory, '
                              f'use read_file path={redact_text(candidate)!r}.')
        elif recovery_denied:
            next_step = ('Use the retained child report and any exported artifacts. Continue independent work '
                         'within your capabilities, then report remaining work and the blocked child.')
        elif call.continuation_args:
            next_step = ('Use delegate_task with required_arguments and a task describing the concrete '
                         'remaining work. Reconcile prior effects before repeating writes. If that work '
                         'cannot proceed, return the saved evidence and blocker.')
        elif call.replacements:
            next_step = ('Read saved child evidence and check prior external effects. If replacement is needed, '
                         'select the matching role and replaces_session_id and delegate only the remaining work. '
                         'Omit session_id when creating the replacement.')
        elif call.invalid_child_session:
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
        selected = session.mcp_tools.get(call.name)
        if (isinstance(exc, mcp_client.MCPToolError) and selected and selected['server'] == 'github'
                and mcp_client.resumable_read(selected)):
            target = requested_pull_request(session.user_context, https_only=True, selected=session.requirements)
            if isinstance(target, dict):
                error_payload['requested_pull_request'] = target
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
        if call.continuation_args:
            error_payload["code"] = "child_continuation_required"
            error_payload["executed"] = False
            error_payload["required_arguments"] = call.continuation_args
        if call.invalid_child_session:
            error_payload["code"] = "invalid_child_session"
            error_payload["executed"] = False
        if call.replacements:
            error_payload["code"] = "child_replacement_required"
            error_payload["executed"] = False
            if len(call.replacements) == 1:
                error_payload["required_arguments"] = call.replacements[0]
            else:
                error_payload["replacement_candidates"] = call.replacements
        if pending_review_missing:
            error_payload["code"] = "pending_review_missing"
        if isinstance(exc, mcp_client.MCPTransportError):
            error_payload["outcome_unknown"] = True
        if call.unavailable_tool:
            error_payload["code"] = "tool_not_available"
            error_payload["executed"] = False
            error_payload["available_tools"] = call.names
            error_payload["unfinished_children"] = [
                {"role": child["role"], "session_id": child["session_id"],
                 "pending": bool(child.get("pending")),
                 "resumable": bool(child.get("resumable"))}
                for child in session.child_results.failed.values() if child.get("session_id")
            ]
        if copy_options:
            error_payload["copyable_child_artifacts"] = copy_options
        error_payload["next_step"] = next_step
        optional_mcp = call.name in session.mcp_tools and (session.mcp_tools[call.name]['server'] == 'cognee'
            or session.mcp_servers[session.mcp_tools[call.name]['server']].get('optional', False))
        if recovery_denied:
            self.denied_recovery_calls += 1
            self.repeated_recovery_denial |= exc.session_id in self.prior_recovery_denials
            session.child_recovery_errors[exc.session_id] = str(exc)
        elif not invalid_review_checkpoint and (
                missing_output or isinstance(exc, ToolInputError)
                or isinstance(exc, mcp_client.MCPToolError)
                and not isinstance(exc, mcp_client.MCPTransportError) and not optional_mcp):
            detail = str(exc)[:400]
            if missing_output:
                detail = call.arguments['path']
            # Different arguments can share the same diagnostic. Count each operation once per round.
            digest = None if missing_output else hashlib.sha256(
                json.dumps(call.arguments, sort_keys=True).encode()).hexdigest()
            fingerprint = (call.name, type(exc).__name__, detail if missing_output else digest)
            previous, count = session.input_errors.get(fingerprint, (None, 0))
            if fingerprint not in self.round_input_errors:
                count = count + 1 if previous == detail else 1
                session.input_errors[fingerprint] = detail, count
                self.round_input_errors.add(fingerprint)
            limit = RUNTIME['workflow']['max_no_progress']
            if getattr(exc, 'retryable', None) is False:
                session.structural_blocker = str(exc)
            elif count >= limit:
                if call.name in {'read_tool_output', 'read_child_artifact'} and (
                        count > limit or not (session.mcp_tools or 'delegate_task' in session.extra_tools
                                             or set(session.allowed) - {'read_tool_output', 'write_file'})):
                    session.output_read_loop = str(exc)
                    progress.trace_event('tool_loop_detected', reason='output_read_errors', name=call.name)
                elif count > limit or self.round_number >= session.max_tool_rounds:
                    self.exhausted_inputs.append(str(exc))
                else:
                    error_payload['next_step'] = ('Repeated failure. Change the arguments or use a different '
                                                  'permitted action. ' + next_step)
        return json.dumps(error_payload, ensure_ascii=False)

    def finish(self, calls):  # NOSONAR (S3776)
        session = self.session
        if session.questions:
            prompts = [item['question'] for item in session.questions]
            progress.trace_event('waiting_for_user', count=len(session.questions))
            return turn_result.save_result(session, '\n'.join(prompts), 'blocked', 'user_input_required', {
                'evidence': retained_receipts(session.messages, session.child_results.completed, session.tool_evidence),
                'errors': [], 'remaining_work': prompts})
        if self.publication_stop:
            return turn_result.save_result(session, str(self.publication_stop), 'blocked', self.publication_stop.reason, {
                'evidence': retained_receipts(session.messages, session.child_results.completed, session.tool_evidence),
                'errors': [str(self.publication_stop)], 'remaining_work': [str(self.publication_stop)]})
        if self.offline:
            return turn_result.wait_for_network(session, self.round_number + 1, *self.offline)
        blocker = session.structural_blocker
        if self.exhausted_inputs and len(self.exhausted_inputs) == len(calls):
            blocker = self.exhausted_inputs[0]
        if self.plan and self.plan.wait_for != 'none':
            pending = {v['session_id'] for v in session.child_results.failed.values() if v.get('pending')}
            selected = list(dict.fromkeys(sid for sid in self.plan.sessions.values() if sid in pending))
            if selected and (self.plan.wait_for == 'all' or len(selected) == len(self.plan.steps)):
                session.requested_wait = {'session_ids': selected, 'wait_for': self.plan.wait_for}
        if session.requested_wait:
            return turn_result.wait_for_children(session, report={'errors': [blocker]} if blocker else None)
        if session.output_read_loop and any(value.get('pending') for value in session.child_results.failed.values()):
            return turn_result.wait_for_children(session, report={'errors': [session.output_read_loop]})
        if self.denied_recovery_calls == len(calls):
            stalled_children = session.child_results.failed and all(
                child.get('session_id') in session.child_recovery_errors
                and child.get('status') == 'blocked'
                and (child.get('outcome') or {}).get('reason') in _LOOP_REASONS
                for child in session.child_results.failed.values())
            if self.repeated_recovery_denial or stalled_children:
                return turn_result.partial_answer(session)
        if blocker:
            if any(value.get('pending') for value in session.child_results.failed.values()):
                return turn_result.wait_for_children(session, report={'errors': [blocker]})
            return turn_result.blocked_tool_input(session, blocker)
        return None
