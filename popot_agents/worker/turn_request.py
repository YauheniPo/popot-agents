"""Build model context and the tool catalog for a Pi request."""

import json
import shutil
import time
from copy import deepcopy
from datetime import datetime, timezone
from urllib import request

from popot_agents import progress
from popot_agents.artifacts import MAX_ARTIFACTS
from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import MEMORY, RUNTIME
from popot_agents.tools import command_env, read_repository_context, save_tool_output

from . import child_tasks, model_transport, operator_progress
from .context import (
    HISTORY_BUDGET_CHARS,
    compact_history,
    compact_tool_results,
    model_tool_output,
    recent_observations,
    upsert_context,
)
from .delegation_plan import plan_schema
from .delegation_policy import INTEGRATION_OWNER, available_roles, delegation_instructions
from .final_result import RESULT_SCHEMA, evidence_transcript
from .model_transport import _ModelRequestError
from .pi_harness import ModelRequest

_REPEAT_WARNING_THRESHOLD = 3
_DEEPSEEK_HISTORY_CEILING = 512_000
_DEEPSEEK_INPUT_TARGET = 96_000


def _replace_status(session, header, content, *, index=None):
    """Keep only the current server status across checkpoint restores."""
    session.messages[:] = [item for item in session.messages if item.get('role') != 'system'
                           or not item.get('content', '').startswith(header)]
    session.messages.insert(len(session.messages) if index is None else index, {'role': 'system', 'content': content})


def initialize(session):  # NOSONAR (S3776)
    session.history_budget_chars = HISTORY_BUDGET_CHARS
    _sanitize_saved_delegations(session)
    standalone = session.role_config.get('_disable_delegation')
    delegation_prompt = ''
    if not standalone and (session.run_context or {}).get('can_delegate') is not False:
        delegation_prompt = delegation_instructions(session.role_config, session.extra_tools)
    instructions = session.role_config.get("instructions", "")
    if standalone:
        disabled = render_prompt('delegation/disabled')
        if disabled not in instructions:
            instructions += '\n\n' + disabled
    if 'bash' in session.allowed and not session.temporary_shell:
        tool_env = command_env()
        tool_path = tool_env['PATH']
        instructions += '\nRuntime command availability (not authorization): ' + json.dumps({
            name: shutil.which(name, path=tool_path) is not None for name in (
                'git', 'gh', 'node', 'npm', 'go', 'postgres', 'pytest', 'coverage', 'ggshield', 'sonar-scanner')})
        instructions += '\nRuntime credential availability (names only, not permission): ' + json.dumps({
            name:bool(tool_env.get(name)) for name in session.role_config.get('env_names', [])})
    if session.memory_warnings:
        instructions += '\n' + ' '.join(session.memory_warnings) + ' ' + render_prompt('memory/limitations')
    if instructions and not session.resuming:
        session.messages.insert(0, {"role": "system", "content": instructions})
    if session.run_context and session.run_context.get('budget'):
        budget = session.run_context['budget']
        budget_prompt = render_prompt('workflow/budget', budget=json.dumps(budget, ensure_ascii=False))
        budget_header = budget_prompt.split('\n', 1)[0]
        _replace_status(session, budget_header, budget_prompt)
    if not standalone and session.run_context and 'publication_owner' in session.run_context:
        owner = session.run_context['publication_owner']
        owner_prompt = render_prompt('workflow/publication_owner', owner=owner or 'not assigned yet',
                                     session_id=session.run_context.get('session_id'))
        _replace_status(session, 'Server-designated branch integration/publication owner:', owner_prompt)
    if session.run_context and session.run_context.get('dependency_results') and not session.resuming:
        session.messages.append({'role': 'user', 'content': render_prompt(
            'workflow/dependency_results', results=json.dumps(session.run_context['dependency_results'], ensure_ascii=False))})
    session.verification_owner = (session.run_context or {}).get('verification_owner')
    session.owns_verification = not session.verification_owner or session.verification_owner == (session.run_context or {}).get('session_id')
    if session.verification_owner and not standalone:
        template = 'workflow/verification_owner' if session.owns_verification else 'workflow/verification_contributor'
        _replace_status(session, 'Server-designated verification owner:',
                        render_prompt(template, owner=session.verification_owner))
    session.result_contract = render_prompt('reporting/result_contract', artifact_count_limit=MAX_ARTIFACTS,
                                   artifact_byte_limit=RUNTIME['limits']['tool_output_chars'],
                                   artifact_total_byte_limit=RUNTIME['limits']['artifact_bytes'])
    if session.state is not None:
        upsert_context(session.messages, {'role': 'system', 'content': session.result_contract})
    if delegation_prompt:
        upsert_context(session.messages, {'role': 'system', 'content': delegation_prompt})
    if 'cognee' in session.mcp_servers:
        lifecycle = render_prompt('memory/lifecycle')
        project = session.memory.dataset or render_prompt('memory/unknown_project')
        _replace_status(session, lifecycle.split('\n', 1)[0], lifecycle + project, index=0)
    if session.reviewer and session.resuming:
        # Legacy checkpoints stored the old mandatory review policy in history.
        prefixes = ('Use review_checkpoint to keep covered files,',
                    'Verify the assigned revision. If the PR head moves,')
        session.messages[:] = [message for message in session.messages if not (
            message.get('role') == 'system' and isinstance(message.get('content'), str)
            and message['content'].startswith(prefixes))]


def _schemas(session, final, plan_roles, plan_limit):  # NOSONAR (S3776)
    if final:
        return []
    child_artifact_tools = {'read_child_artifact', 'copy_child_artifact'}
    selected_schemas = []
    for schema in session.schemas:
        name = schema['function']['name']
        if name == 'utc_time' and session.run_context is not None and 'bash' in session.allowed:
            # The request-local scope supplies a fresh clock on every tool round.
            continue
        if name in child_artifact_tools:
            catalog = session.child_results.artifact_catalog(include_dependencies=name == 'read_child_artifact')
            if not catalog:
                continue
        selected = session.mcp_tools.get(name, {})
        if name in child_artifact_tools or name == 'delegate_task' or selected.get('server') == 'cognee':
            schema = deepcopy(schema)
        selected_schemas.append(schema)
        if name in child_artifact_tools:
            properties = schema['function']['parameters']['properties']
            properties['name']['enum'] = sorted({item['name'] for item in catalog})
            properties['session_id']['enum'] = sorted({item['session_id'] for item in catalog})
        if selected.get('server') == 'cognee' and session.memory.enabled:
            dataset = schema['function'].get('parameters', {}).get('properties', {}).get('dataset_name')
            if isinstance(dataset, dict):
                names = session.memory.datasets_for(selected['native_name'])
                dataset.update(enum=names, default=session.memory.dataset,
                               description='Select one project dataset. The first is primary.' if len(names) > 1
                               else 'Use the primary project dataset.')
        if name == 'delegate_task':
            parameters = schema['function']['parameters']
            properties = parameters['properties']
            roles = set(available_roles(session.extra_tools))
            if session.owns_verification and {'backend_engineer', 'frontend_engineer'} & roles:
                properties['integration_owner'] = INTEGRATION_OWNER
            active_keys = [(key[0], key[2], child['session_id']) for key, child in session.child_results.failed.items()
                           if len(key) == 4 and child.get('pending')]
            if active_keys:
                properties['work_key']['description'] += (
                    ' Running assignments [role, work_key, sessionId]: ' + json.dumps(active_keys))
            candidates_by_field = {'session_id': child_tasks.delegation_sessions(session),
                                   'replaces_session_id': child_tasks.replacement_sessions(session)}
            for field in ('session_id', 'replaces_session_id'):
                candidates = candidates_by_field.get(field, {})
                sessions = {sid: role for sid, role in candidates.items() if role in roles}
                if sessions and field in properties:
                    properties[field]['enum'] = sorted(sessions)
                    properties[field]['description'] = (
                        properties[field].get('description', '') +
                        ' Use an ID for the matching role. Session ID to role: ' +
                        json.dumps(sessions, sort_keys=True))
                else:
                    properties.pop(field, None)
            dependencies = sorted(sid for sid, child in session.child_results.completed.items()
                if (child.get('outcome') or {}).get('status') == 'completed')
            dependencies.extend(child['session_id'] for child in session.child_results.failed.values()
                                if child.get('pending') and child.get('session_id'))
            if dependencies and 'depends_on' in properties:
                properties['depends_on']['items']['enum'] = dependencies
            else:
                properties.pop('depends_on', None)
    if plan_roles:
        selected_schemas.append(plan_schema(plan_roles, plan_limit, can_assign=session.owns_verification,
                                            can_assess=session.can_assess_pr))
    return selected_schemas


def _sanitize_saved_delegations(session):
    # New results are already sanitized when the tool returns.
    tool_names = {c.get('id'): c.get('function', {}).get('name')
                  for m in session.messages for c in m.get('tool_calls', [])}
    for message in session.messages:
        if message.get('role') == 'tool' and tool_names.get(message.get('tool_call_id')) in {'delegate_task', 'await_tasks'}:
            message['content'] = model_tool_output(message.get('content', ''), save_tool_output)


def recall(session):
    if session.assessment_stage or session.repairing_checkpoint:
        return ''
    budget = session.deadline - time.monotonic() - (session.final_reserve if session.schemas else 0)
    if budget <= 0:
        return ''
    return session.memory.context(min(MEMORY["timeouts"]["memory_recall_seconds"], budget),
                                  requirements=session.requirements,
                                  directory=(session.checkout or {}).get('directory'),
                                  revision=((session.run_context or {}).get('target_revision')
                                            or (session.checkout or {}).get('pr_head_at_setup')))


def _final_history(session):
    """Omit only generated blocks from the transcript copy, preserving the checkpoint."""
    catalog = session.role_config.get('_skill_catalog')
    history = []
    for message in session.messages:
        if message.get('role') == 'system':
            content = message['content']
            if session.state is not None and content == session.result_contract:
                continue
            if catalog:
                content = content.replace(catalog, '', 1)
            if content != message['content']:
                message = {**message, 'content': content}
        history.append(message)
    return history


def _next_history_budget(history_chars, usage):
    # Provider usage includes schemas and request-local guidance. Using only
    # history in the numerator leaves less room as that overhead grows.
    tokens = usage.get('prompt_tokens') if isinstance(usage, dict) else None
    if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0:
        return HISTORY_BUDGET_CHARS
    estimate = history_chars * _DEEPSEEK_INPUT_TARGET // tokens
    return max(HISTORY_BUDGET_CHARS, min(estimate, _DEEPSEEK_HISTORY_CEILING))


def completion(session, round_number, final, plan_roles, plan_limit):  # NOSONAR (S3776)
    before_chars = len(json.dumps(session.messages, ensure_ascii=False))
    # Managed workflows can recover older exchanges from the workspace. Keep
    # the larger DeepSeek window for standalone chats and roles without archive access.
    direct_ollama = session.upstream_host == 'ollama.com'
    deepseek = direct_ollama and session.model.partition(':')[0] == 'deepseek-v4.1-flash'
    wide_context = deepseek and (session.run_context is None or 'read_tool_output' not in session.allowed)
    history_budget = _DEEPSEEK_HISTORY_CEILING if wide_context else session.history_budget_chars
    tool_budget = RUNTIME['model']['context_tool_budget_chars']
    changed = 0
    if not wide_context:
        tool_budget = tool_budget * history_budget // HISTORY_BUDGET_CHARS
        changed = compact_tool_results(session.messages, save_tool_output,
            budget_chars=tool_budget, history_overflow=before_chars - history_budget,
            recent_results=RUNTIME['model']['context_recent_tool_results'], receipts=session.tool_evidence)
    archived = 0
    if before_chars > history_budget:
        archived = compact_history(session.messages, save_tool_output,
            budget_chars=history_budget, receipts=session.tool_evidence)
    history_chars = before_chars
    if changed or archived:
        history_chars = len(json.dumps(session.messages, ensure_ascii=False))
        progress.trace_event('context_compacted', tool_results=changed, archived_messages=archived, before_chars=before_chars,
               after_chars=history_chars, budget_chars=history_budget if wide_context else tool_budget,
               history_budget_chars=history_budget)
    if not final:
        # Keep per-request guidance out of the saved conversation.
        request_messages = []
        if round_number == 1 and session.resuming and session.tool_evidence and not archived:
            observations = recent_observations(session.tool_evidence)
            if observations:
                request_messages.append({'role': 'user', 'content':
                    render_prompt('workflow/saved_results') + '\n'
                    + json.dumps(observations, ensure_ascii=False)})
        if session.checkout:
            request_messages.append({'role': 'system', 'content':
                render_prompt('tools/pr_checkout', checkout=json.dumps(session.checkout))})
        if session.review_progress and session.review_progress.snapshot:
            snapshot = json.dumps(session.review_progress.snapshot)
            # Restore notes only when the latest tool result is missing or compacted.
            if not any(m.get('role') == 'tool' and snapshot in m['content'] for m in session.messages):
                request_messages.append({'role': 'user', 'content':
                    json.dumps({'unverified_review_checkpoint': session.review_progress.snapshot})})
    else:
        # End the tool conversation. Some providers keep emitting calls from
        # its history even with tool_choice=none; retain that history as data.
        final_instructions = render_prompt('reporting/final',
            result_contract=session.result_contract if session.state is not None else "")
        if session.output_read_loop:
            final_instructions += '\n' + render_prompt('reporting/output_read_failure')
        if session.invalid_results or session.repairing_checkpoint:
            final_instructions = render_prompt('reporting/repair', reason=session.format_error,
                result_contract='') + '\n\n' + final_instructions
            final_instructions += '\n' + render_prompt('reporting/short_result')
        request_messages = [{'role': 'system', 'content': final_instructions},
            {'role': 'user', 'content': json.dumps(
                evidence_transcript(_final_history(session), context=session.user_context,
                                    observations=recent_observations(session.tool_evidence),
                                    previously_offered_tools=session.previously_offered_tools,
                                    budget_chars=tool_budget // 3),
                ensure_ascii=False)}]
    if session.publication_guidance:
        request_messages.append({'role': 'system', 'content': session.publication_guidance})
    if session.checkout_error:
        request_messages.append({'role': 'system', 'content':
            render_prompt('tools/checkout_unavailable', error=json.dumps(session.checkout_error))})
    if session.eval_summary or session.operator_progress:
        request_messages.append({'role': 'user', 'content':
            render_prompt('reporting/runtime_evals', observations=operator_progress.brief(session))})
    if not session.temporary_shell and {'read_file', 'bash'} & set(session.allowed):
        if not session.repository_context and (guidance_timeout := session.guidance_seconds()) > 0:
            session.repository_context = read_repository_context(timeout_seconds=guidance_timeout,
                graph=session.graph if guidance_timeout >= 2 else None)
        if session.repository_context:
            request_messages.append({'role': 'system', 'content':
                render_prompt('tools/repository_context', context=session.repository_context)})
    scope = {}
    if session.run_context is not None:
        scope = {key: session.run_context.get(key, []) for key in ('authorization', 'assignments')}
        if session.run_context.get('stage'):
            scope['stage'] = session.run_context['stage']
        scope['user_updates'] = list(session.user_updates.values())
        if not final and 'bash' in session.allowed:
            scope['utc_now'] = datetime.now(timezone.utc).isoformat()
            scope['tool_seconds_remaining'] = int(session.tool_seconds())
        if session.run_context.get('user_answers'):
            scope['user_answers'] = session.run_context['user_answers']
        if session.run_context.get('publication_journal') and session.run_context.get('session_id') in (
                session.run_context.get('root_session_id'), session.run_context.get('publication_owner')):
            scope['push_policy'] = render_prompt('workflow/push_policy')
            if session.run_context.get('last_confirmed_push'):
                scope['last_confirmed_push'] = session.run_context['last_confirmed_push']
        if round_number == 1 and session.run_context.get('approved_publications'):
            scope['approved_publications'] = session.run_context['approved_publications']
            scope['next_publication_step'] = render_prompt('workflow/approved_publication')
        if session.requirements:
            scope['pr_requirements'] = session.requirements
            assessment = session.scoped_assessment([*session.tool_evidence, *session.child_results.observations()], session.current_revision())
            if assessment:
                scope['latest_pr_assessment'] = {k: assessment[k] for k in
                    ('revision', 'status', 'ciState', 'summary', 'pullRequestState', 'sourceSessionId') if k in assessment}
        guidance = render_prompt('workflow/scope', scope=json.dumps(scope, ensure_ascii=False))
        request_messages.append({'role': 'system', 'content': guidance})
    if not final and (session.requirements or session.published_pr or session.publication_guidance
                      or scope.get('last_confirmed_push')
                      or any(item.get('action') == 'push' for item in scope.get('approved_publications', []))
                      or any(r.get('kind') == 'publication' and r.get('status') == 'observed'
                             for r in session.tool_evidence)):
        request_messages.append({'role': 'system', 'content': render_prompt('workflow/ci')})
    checks = session.child_checks()
    if checks:
        brief = [{k: v for k, v in receipt.items() if k not in {'skippedTests', 'outputArtifact'}}
                 for receipt in checks[-8:]]
        request_messages.append({'role': 'user', 'content':
            render_prompt('workflow/child_checks', checks=json.dumps(brief, ensure_ascii=False))})
    if not final and session.repeated_results >= _REPEAT_WARNING_THRESHOLD:
        session.repeated_results = 0
        request_messages.append({'role': 'system', 'content': render_prompt('tools/inspection_progress')})
    body = {"model": session.model, **session.model_parameters}
    effort = body.get('reasoning_effort')
    if session.sophea_qwen and ((final and effort in {'high', 'xhigh', 'max'})
                               or (session.role_config.get('_ax_role') == 'planner' and effort == 'high')):
        body['reasoning_effort'] = 'low'
    selected_schemas = _schemas(session, final, plan_roles, plan_limit)
    if not final:
        session.previously_offered_tools = [schema['function']['name'] for schema in selected_schemas]
    if selected_schemas:
        body['tools'] = selected_schemas
    # Pi owns the live transcript. Only rebase after an archive, an
    # intervention, or an AX policy update to the checkpoint.
    # Hidden artifact tools still return a diagnostic for a missing handoff.
    executable = [] if final else session.schemas
    wire_messages = yield ModelRequest(session.model, executable, session.messages, request_messages,
                                       final, session.sophea_qwen, bool(changed or archived or session.ci_updated))
    session.ci_updated = False
    # Historical hints are request-local. Never replay them from the Pi transcript.
    if session.recall_context and not final:
        wire_messages = list(wire_messages)
        first_user = next((i for i, item in enumerate(wire_messages) if item['role'] != 'system'), len(wire_messages))
        wire_messages.insert(first_user, {'role': 'user', 'content': session.recall_context})
        session.recall_context = ''
    body['messages'] = wire_messages
    fallback_formats = []
    if final:
        body['tool_choice'] = 'none'
        if direct_ollama:
            # As with memory extraction, use content budget for the JSON deliverable.
            body.pop('reasoning', None)
            body.pop('response_format', None)
            body.update(reasoning_effort='none', temperature=0)
    if final and session.state is not None and not direct_ollama and 'json_object' not in session.rejected_final_formats:
        if (session.child_results.failed or session.invalid_results or session.repairing_checkpoint) and 'json_schema' not in session.rejected_final_formats:
            body['response_format'] = {'type': 'json_schema', 'json_schema': {
                'name': 'agent_result', 'strict': True, 'schema': RESULT_SCHEMA}}
            fallback_formats = [{'type': 'json_object'}, None]
        else:
            body['response_format'] = {'type': 'json_object'}
            fallback_formats = [None]
    while True:
        call = request.Request(f"{session.base_url}/chat/completions",
            data=json.dumps(body).encode('utf-8'), headers=session.headers, method='POST')
        try:
            response = model_transport._model_request(call, round_number=round_number, messages=wire_messages,
                schemas=selected_schemas, remaining_seconds=session.remaining_or_none if final else session.work_seconds,
                final=final, model=body['model'], memory=session.memory)
            break
        except _ModelRequestError as exc:
            if not fallback_formats or str(exc) not in {
                    'model endpoint returned HTTP 400', 'model endpoint returned HTTP 422'}:
                raise
            fallback = fallback_formats.pop(0)
            progress.trace_event('model_json_mode_fallback', reason=str(exc),
                   response_format=fallback['type'] if fallback else None)
            session.rejected_final_formats.add(body.pop('response_format')['type'])
            if fallback:
                body['response_format'] = fallback
    if deepseek and not wide_context and not final:
        session.history_budget_chars = _next_history_budget(history_chars, response.get('usage'))
    session.delivered_intervention_ids.update(session.included_intervention_ids)
    return response
