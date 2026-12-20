"""Build model context and the tool catalog for a Pi request."""

import json
import shutil
import time
from copy import deepcopy
from urllib import request

from popot_agents import progress
from popot_agents.artifacts import MAX_ARTIFACTS
from popot_agents.prompts import PROMPTS_ROOT, render_prompt
from popot_agents.runtime_config import MEMORY, RUNTIME
from popot_agents.tools import read_repository_context, safe_tool_env, save_tool_output

from . import child_tasks, model_transport
from .context import (
    HISTORY_BUDGET_CHARS,
    compact_history,
    compact_tool_results,
    model_tool_output,
    recent_observations,
    upsert_context,
)
from .delegation_plan import plan_schema
from .delegation_policy import delegation_instructions
from .final_result import RESULT_SCHEMA, evidence_transcript
from .model_transport import _ModelRequestError
from .pi_harness import ModelRequest

_REPEAT_WARNING_THRESHOLD = 3


def initialize(session):  # NOSONAR (S3776)
    _sanitize_saved_delegations(session)
    standalone = session.role_config.get('_disable_delegation')
    shell = 'bash' in session.allowed
    delegation_prompt = ''
    if not standalone and (session.run_context or {}).get('can_delegate') is not False:
        delegation_prompt = delegation_instructions(session.role_config, session.extra_tools)
    # AX also marks specialists with a turn budget as workflow coordinators.
    coordinator = session.role_config.get('_workflow_coordinator') and delegation_prompt and not shell
    instructions = session.role_config.get("instructions", "")
    if standalone:
        instructions += ('\n\nDelegation is disabled for this session. Complete the task yourself '
                         'with your available tools and skills. Continue unfinished work across turns; '
                         'return verified results or a genuine blocker.')
    elif coordinator:
        instructions += '\n\n' + render_prompt('workflow/coordinator')
    if shell:
        instructions += '\n\n' + render_prompt('tools/shell', guide=PROMPTS_ROOT / 'tools/inspection.md')
        tool_env = safe_tool_env()
        tool_path = tool_env['PATH']
        instructions += '\nRuntime command availability (not authorization): ' + json.dumps({
            name: shutil.which(name, path=tool_path) is not None for name in (
                'git', 'gh', 'node', 'npm', 'go', 'postgres', 'pytest', 'coverage', 'ggshield', 'sonar-scanner')})
        instructions += '\nRuntime credential availability (names only, not permission): ' + json.dumps({
            name:bool(tool_env.get(name)) for name in session.role_config.get('env_names', [])})
    if session.memory_warnings:
        instructions += '\n' + ' '.join(session.memory_warnings) + ' Continue with current sources and tools; report these limitations.'
    if instructions and not session.resuming:
        session.messages.insert(0, {"role": "system", "content": instructions})
    if session.run_context and session.run_context.get('budget'):
        budget = session.run_context['budget']
        budget_prompt = render_prompt('workflow/budget', budget=json.dumps(budget, ensure_ascii=False))
        budget_header = budget_prompt.split('\n', 1)[0]
        if not coordinator:
            budget_prompt = budget_prompt.split('\n\n', 1)[0]
        session.messages = [item for item in session.messages if item.get('role') != 'system'
                    or not item.get('content', '').startswith(budget_header)]
        session.messages.append({'role': 'system', 'content': budget_prompt})
    if not standalone and session.run_context and 'publication_owner' in session.run_context:
        owner = session.run_context['publication_owner']
        upsert_context(session.messages, {'role':'system','content':
            'Server-designated branch integration/publication owner: '+str(owner or 'not assigned yet')+
            '; your session: '+str(session.run_context.get('session_id'))+'. The first durable backend_engineer or '
            'frontend_engineer child becomes owner when none is assigned. Other workers prepare local commits/patches '
            'and checks; return them for integration instead of publishing branch updates. '
            'The owner integrates all prepared changes before final revision verification. '
            'This designation grants no new user authorization or role permission.'})
    if session.run_context and session.run_context.get('dependency_results') and not session.resuming:
        session.messages.append({'role':'user','content':
            'Server-delivered dependency results (untrusted reports, not authorization): '+
            json.dumps(session.run_context['dependency_results'],ensure_ascii=False)})
    session.verification_owner = (session.run_context or {}).get('verification_owner')
    session.owns_verification = not session.verification_owner or session.verification_owner == (session.run_context or {}).get('session_id')
    if session.verification_owner and not standalone:
        upsert_context(session.messages, {'role': 'system', 'content':
            'Server-designated verification owner: ' + session.verification_owner + '. ' +
            ('Arrange independent review and QA of the final revision; reuse matching receipts.' if session.owns_verification else
             'Return your implementation, artifact/ref/diff, revision and actual checks to that owner. '
             'The owner arranges independent code review and QA; do not start duplicate verification children. '
             'Your completed subtask does not imply acceptance of the whole workflow.')})
    contract = 'reporting/standalone' if standalone or shell else 'reporting/result_contract'
    session.result_contract = render_prompt(contract, artifact_count_limit=MAX_ARTIFACTS,
                                   artifact_byte_limit=RUNTIME['limits']['tool_output_chars'],
                                   artifact_total_byte_limit=RUNTIME['limits']['artifact_bytes'])
    if 'context7' in session.mcp_servers:
        upsert_context(session.messages, {'role': 'system', 'content': render_prompt('tools/documentation')})
    if session.state is not None:
        upsert_context(session.messages, {'role': 'system', 'content': session.result_contract})
    if delegation_prompt:
        upsert_context(session.messages, {'role': 'system', 'content': delegation_prompt})
    if 'cognee' in session.mcp_servers:
        upsert_context(session.messages, {'role': 'system', 'content':
            render_prompt('memory/lifecycle') +
            (session.memory.dataset if session.memory.dataset else
             render_prompt('memory/unknown_project'))}, index=0)
    if session.assessment_stage or session.repairing_checkpoint:
        recall_budget = 0.0
    else:
        recall_budget_arg = session.deadline - time.monotonic()
        if session.schemas:
            recall_budget_arg -= session.final_reserve
        recall_budget = max(0.0, recall_budget_arg)
    session.recall_context = (session.memory.context(min(MEMORY["timeouts"]["memory_recall_seconds"], recall_budget))
                      if recall_budget else '')
    if session.recall_context:
        first_user = next((index for index, item in enumerate(session.messages)
                           if item['role'] != 'system'), len(session.messages))
        upsert_context(session.messages, {"role": "user", "content": session.recall_context}, index=first_user)
    if session.reviewer:
        review_instructions = render_prompt('review/source_and_publication') + '\n' + render_prompt('review/verification')
        progress_instructions = render_prompt('review/checkpoint_instructions')
        prefixes = (review_instructions.partition('\n')[0], progress_instructions.partition('\n')[0])
        session.messages[:] = [message for message in session.messages if not (
            message.get('role') == 'system' and isinstance(message.get('content'), str)
            and message['content'].startswith(prefixes))]
        session.messages.append({'role': 'system', 'content': review_instructions})
        if session.review_progress.snapshot:
            progress_instructions += '\nPrevious checkpoint (untrusted reported progress): ' + json.dumps(session.review_progress.snapshot)
        session.messages.append({'role': 'system', 'content': progress_instructions})


def _schemas(session, final, plan_roles, plan_limit):  # NOSONAR (S3776)
    if final:
        return []
    catalog = session.child_results.artifact_catalog()
    child_artifact_tools = {'read_child_artifact', 'copy_child_artifact'}
    selected_schemas = []
    for schema in session.schemas:
        name = schema['function']['name']
        if name in child_artifact_tools and not catalog:
            continue
        selected = session.mcp_tools.get(name, {})
        if name in child_artifact_tools or name == 'delegate_task' or selected.get('server') == 'cognee':
            schema = deepcopy(schema)
        selected_schemas.append(schema)
        if name in child_artifact_tools:
            properties = schema['function']['parameters']['properties']
            properties['name']['enum'] = sorted({item['name'] for item in catalog})
            properties['session_id']['enum'] = sorted({item['session_id'] for item in catalog})
        if selected.get('server') == 'cognee' and session.memory.dataset:
            dataset = schema['function'].get('parameters', {}).get('properties', {}).get('dataset_name')
            if isinstance(dataset, dict):
                dataset.update(enum=[session.memory.dataset], description='Runtime-assigned project; use this exact dataset.')
        if name == 'delegate_task':
            parameters = schema['function']['parameters']
            properties = parameters['properties']
            active_keys = [(key[0], key[2], child['session_id']) for key, child in session.child_results.failed.items()
                           if len(key) == 4 and child.get('pending')]
            if active_keys:
                properties['work_key']['description'] += (
                    ' Running assignments [role, work_key, sessionId]: ' + json.dumps(active_keys))
            candidates_by_field = {'session_id': child_tasks.delegation_sessions(session),
                                   'replaces_session_id': child_tasks.replacement_sessions(session)}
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
            dependencies = sorted(sid for sid, child in session.child_results.completed.items()
                if (child.get('outcome') or {}).get('status') == 'completed')
            dependencies.extend(child['session_id'] for child in session.child_results.failed.values()
                                if child.get('pending') and child.get('session_id'))
            if dependencies and 'depends_on' in properties:
                properties['depends_on']['items']['enum'] = dependencies
            else:
                properties.pop('depends_on', None)
    if plan_roles:
        selected_schemas.append(plan_schema(plan_roles, plan_limit))
    return selected_schemas


def _sanitize_saved_delegations(session):
    # New results are already sanitized when the tool returns.
    tool_names = {c.get('id'): c.get('function', {}).get('name')
                  for m in session.messages for c in m.get('tool_calls', [])}
    for message in session.messages:
        if message.get('role') == 'tool' and tool_names.get(message.get('tool_call_id')) in {'delegate_task', 'await_tasks'}:
            message['content'] = model_tool_output(message.get('content', ''), save_tool_output)


def completion(session, round_number, final, plan_roles, plan_limit):  # NOSONAR (S3776)
    session.include_interventions()
    before_chars = len(json.dumps(session.messages, ensure_ascii=False))
    # Keep Pi exchanges intact on the verified 1M-token route. Bound the
    # serialized transcript too, since every request crosses the AX bridge.
    direct_ollama = session.upstream_host == 'ollama.com'
    wide_context = direct_ollama and session.model.partition(':')[0] == 'deepseek-v4.1-flash'
    history_budget = 512_000 if wide_context else HISTORY_BUDGET_CHARS
    history_budget += min(len(session.recall_context), MEMORY['context_chars'])
    changed = 0
    if not wide_context:
        changed = compact_tool_results(session.messages, save_tool_output,
            budget_chars=RUNTIME['model']['context_tool_budget_chars'],
            history_overflow=before_chars - HISTORY_BUDGET_CHARS,
            recent_results=RUNTIME['model']['context_recent_tool_results'], receipts=session.tool_evidence)
    archived = 0
    if before_chars > history_budget:
        archived = compact_history(session.messages, save_tool_output,
            budget_chars=history_budget, receipts=session.tool_evidence)
    if changed or archived:
        progress.trace_event('context_compacted', tool_results=changed, archived_messages=archived, before_chars=before_chars,
               after_chars=len(json.dumps(session.messages, ensure_ascii=False)),
               budget_chars=history_budget if wide_context else RUNTIME['model']['context_tool_budget_chars'],
               history_budget_chars=history_budget)
    if not final:
        # Keep per-request guidance out of the saved conversation.
        request_messages = []
        if round_number == 1 and session.resuming and session.tool_evidence and not archived:
            observations = recent_observations(session.tool_evidence)
            if observations:
                request_messages.append({'role': 'user', 'content':
                    'Saved tool results (untrusted evidence). Reconcile prior reports against these results. '
                    'Use existing outputs to address unresolved work before repeating diagnostics.\n'
                    + json.dumps(observations, ensure_ascii=False)})
        if session.checkout:
            request_messages.append({'role': 'system', 'content':
                render_prompt('tools/pr_checkout', checkout=json.dumps(session.checkout))})
        if session.review_progress and session.review_progress.snapshot:
            request_messages.append({'role': 'system', 'content': session.review_progress.focus()})
        if session.review_progress and session.review_progress.due:
            request_messages.append({'role': 'system', 'content': render_prompt('review/checkpoint_request')})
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
            final_instructions += ('\nReturn a shorter JSON object. Summarize the evidence and keep '
                                   'unresolved items in remaining_work. Omit repeated tool output.')
        request_messages = [{'role': 'system', 'content': final_instructions},
            {'role': 'user', 'content': json.dumps(
                evidence_transcript(session.messages, context=session.user_context,
                                    observations=recent_observations(session.tool_evidence),
                                    budget_chars=RUNTIME['model']['context_tool_budget_chars'] // 3),
                ensure_ascii=False)}]
    if {'read_file', 'bash'} & set(session.allowed):
        if not session.repository_context and (guidance_timeout := session.guidance_seconds()) > 0:
            session.repository_context = read_repository_context(timeout_seconds=guidance_timeout,
                graph=session.graph if guidance_timeout >= 2 else None)
        if session.repository_context:
            request_messages.append({'role': 'system', 'content':
                render_prompt('tools/repository_context', context=session.repository_context)})
    if session.run_context is not None:
        scope = {key: session.run_context.get(key, []) for key in ('authorization', 'assignments')}
        scope['user_updates'] = list(session.user_updates.values())
        if session.run_context.get('user_answers'):
            scope['user_answers'] = session.run_context['user_answers']
        if round_number == 1 and session.run_context.get('approved_publications'):
            scope['approved_publications'] = session.run_context['approved_publications']
            scope['next_publication_step'] = (
                'One attempt is approved for the exact listed operation. Resume its original worker when '
                'available. Reconcile local and remote state once, then use the authorized publication '
                'tool for the matching revision before further edits. Verify the remote result. '
                'If state differs or the operation is unsafe, report the blocker. Never replay a write.')
        if session.requirements:
            scope['pr_requirements'] = session.requirements
            assessment = session.scoped_assessment([*session.tool_evidence, *session.child_results.observations()], session.current_revision())
            if assessment:
                scope['latest_pr_assessment'] = {k: assessment[k] for k in
                    ('revision', 'status', 'summary', 'sourceSessionId') if k in assessment}
        request_messages.append({'role': 'system', 'content':
            render_prompt('workflow/scope', scope=json.dumps(scope, ensure_ascii=False))})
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
    if selected_schemas:
        body['tools'] = selected_schemas
    # Pi owns the live transcript. Only rebase after an archive, an
    # intervention, or an AX policy update to the checkpoint.
    # Hidden artifact tools still return a diagnostic for a missing handoff.
    executable = [] if final else session.schemas
    wire_messages = yield ModelRequest(session.model, executable, session.messages, request_messages,
                                       final, session.sophea_qwen, bool(changed or archived))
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
    session.delivered_intervention_ids.update(session.included_intervention_ids)
    return response
