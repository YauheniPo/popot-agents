"""Validate answers, preserve evidence and checkpoint resumable AX sessions."""

import json
import time
from urllib import error, request
from urllib.parse import urlsplit

from popot_agents import progress
from popot_agents.artifacts import (
    MAX_ARTIFACTS,
    ArtifactError,
    artifact_error_message,
    validate_artifacts,
)
from popot_agents.child_results import model_outage_recovery
from popot_agents.prompts import render_prompt
from popot_agents.repository_handoff import bundle_from_artifacts
from popot_agents.runtime_config import MEMORY, RUNTIME
from popot_agents.tools import ToolExecutionError, export_artifacts, pr_tree_digest
from popot_agents.work_evidence import (
    last_clean_checkout,
    latest_checkout_head,
    pr_progress_keys,
)
from popot_agents.workflow_config import INPUT_REASONS

from . import child_tasks, model_transport
from .delegation_policy import STATUS_ONLY
from .context import upsert_context
from .final_result import parse_result, retained_receipts
from .contracts import AgentOutcome, WorkflowCheckpoint
from .sonar_report import report_artifact
from .turn_memory import parse_summary
from .verification import (
    acceptance_revision,
    implementation_verification_gap,
    latest_verification,
    observed_revision,
    recent_assessment,
    requires_implementation_checks,
    unresolved_findings,
    verification_failed,
)

_GITHUB_HOSTS = {'github.com', 'www.github.com'}
# The guard trusts TLS links only, matching the previous https-only predicate.
_URL_TRAILING = '>)]}*`,;!.\'"}<>'


def _mentions_github_url(messages) -> bool:  # NOSONAR (S3776)
    """Report whether a user message links a URL served by github.com itself."""
    for message in messages or ():
        if not isinstance(message, dict) or message.get('role') not in {'user', 'assigning_agent'}:
            continue
        for token in str(message.get('content') or '').split():
            start = token.find('https://')
            if start < 0:
                continue
            try:
                host = urlsplit(token[start:].rstrip(_URL_TRAILING)).hostname
            except ValueError:
                continue
            if host in _GITHUB_HOSTS:
                return True
    return False


def capture_memory(session, answer, status):  # NOSONAR (S3776)
    if session.memory.enabled and status in {'completed', 'partial', 'blocked'}:
        phase = 'summary'
        try:
            session.memory.memory_progress(write='summarizing')
            summary_messages = session.memory.summary_messages(answer.strip(), task_status=status)
            for attempt in range(MEMORY["summary_attempts"]):
                budget = session.deadline - time.monotonic()
                if budget < MEMORY["timeouts"]["memory_capture_min_seconds"]:
                    session.memory.memory_progress(write='insufficient_time')
                    progress.trace_event('memory_skipped', dataset=session.memory.dataset, reason='insufficient_time')
                    return
                summary_body = {"model": session.model, "messages": summary_messages, **session.model_parameters,
                                "tool_choice": "none",
                                "response_format": {"type": "json_object"},
                                "max_tokens": MEMORY["summary_max_tokens"] if attempt == 0
                                    else MEMORY["summary_retry_max_tokens"]}
                if 'reasoning_effort' in session.model_parameters:
                    # Native thinking models (including gateway routes) may need
                    # reasoning tokens before emitting the small extraction JSON.
                    summary_body['reasoning_effort'] = 'low'
                    summary_body['max_tokens'] = max(summary_body['max_tokens'],
                        session.model_parameters.get('max_tokens', summary_body['max_tokens']))
                    summary_body.pop('response_format', None)
                if session.upstream_host == 'ollama.com':
                    # Cloud has no structured-output guarantee. Its default thinking
                    # can consume the extraction token budget before emitting JSON.
                    summary_body.pop('response_format', None)
                    summary_body.pop('reasoning', None)
                    summary_body.update(reasoning_effort='none', temperature=0)
                summary_call = request.Request(f"{session.base_url}/chat/completions",
                    data=json.dumps(summary_body).encode(), headers=session.headers, method="POST")
                summary_deadline = session.deadline - MEMORY['timeouts']['memory_capture_margin_seconds']
                extraction = model_transport._request_memory_summary(summary_call, session.model, session.memory.dataset, attempt + 1,
                                                     summary_deadline)
                session.memory.record_usage(extraction)
                retry_reason = 'invalid_summary_shape'
                try:
                    choice = extraction['choices'][0]
                    content = choice['message'].get('content')
                    reasoning = choice['message'].get('reasoning') or choice['message'].get('reasoning_content')
                    finish_reason = choice.get('finish_reason')
                    progress.trace_event('memory_summary_response', dataset=session.memory.dataset, attempt=attempt + 1,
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
                    progress.trace_event('memory_summary_retry', dataset=session.memory.dataset,
                           reason=retry_reason)
                    summary_messages.append({'role': 'system', 'content':
                        render_prompt('memory/retry')})
            phase = 'save'
            session.memory.client.timeout = min(MEMORY["timeouts"]["memory_request_seconds"], session.remaining_seconds() / 2)
            session.memory.save(summary, task_status=status)
        except Exception as exc:
            # Optional memory capture must never invalidate a completed task.
            session.memory.capture_failed(exc, phase=phase)
            progress.trace_event('memory_capture_failed', dataset=session.memory.dataset, phase=phase, error_type=type(exc).__name__,
                   **({'http_status': exc.code} if isinstance(exc, error.HTTPError) else {}))


def _export_artifacts(session, outcome, pull_request):  # NOSONAR (S3776)
    status = outcome['status']
    reason = outcome['reason']
    exported = []
    try:
        checkout_head = export_revision = None
        if session.repository_handoff and reason != 'child_pending':
            if status != 'completed':
                # An unfinished implementation can be ahead of the published PR.
                checkout_head = latest_checkout_head(session.tool_evidence)
            export_revision = checkout_head or outcome.get('revision')
        repository_export = {'repository_revision': export_revision} if export_revision else {}
        if export_revision and isinstance(pull_request, dict):
            # A push from a shallow clone may leave no remote-tracking branch for the PR.
            pr_reads = [r for r in session.tool_evidence if r.get('tool') == 'mcp__github__pull_request_read'
                        or r.get('kind') == 'publication']
            if acceptance_revision([], pr_reads, pull_request) == export_revision:
                repository_export['repository_published'] = True
        try:
            exported = export_artifacts(timeout_seconds=max(0, session.export_deadline - time.monotonic()), **repository_export)
        except (ArtifactError, ToolExecutionError) as exc:
            code = (getattr(exc, 'code', '') or '').removeprefix('artifact_')
            if (code != 'repository_io' or not repository_export.get('repository_published')
                    or last_clean_checkout(session.messages, session.tool_evidence) != export_revision):
                raise
            outcome.setdefault('warnings', []).append(str(exc))
            exported = export_artifacts(timeout_seconds=max(0, session.export_deadline - time.monotonic()))
        if checkout_head and checkout_head != outcome.get('revision'):
            try:
                if bundle_from_artifacts(exported, checkout_head):
                    outcome['revision'] = checkout_head
            except (ValueError, TypeError, KeyError) as exc:
                raise ArtifactError('repository_handoff') from exc
        current = {a['name']: a for a in validate_artifacts(exported)}
        artifacts = current or {a['name']: a for a in validate_artifacts(list(session.saved_artifacts.values()))}
        if status == 'completed':
            for name, detail in session.child_results.handoff_errors(session.artifact_requirements, current):
                status = 'partial'
                outcome.update(status=status, reason='child_artifact_handoff_unverified')
                outcome['remaining_work'].append(detail)
                if outcome.get('verification_status') == 'passed':
                    outcome.pop('verification_status')
                if name not in current:
                    artifacts.pop(name, None)
                session.memory.run_complete = False
        session.saved_artifacts.clear()
        session.saved_artifacts.update(artifacts)
    except (ArtifactError, ToolExecutionError) as exc:
        if reason not in INPUT_REASONS:
            status = 'partial'
            outcome.update(status=status, reason='artifact_export_failed')
        outcome['errors'].append(str(exc))
        code = (getattr(exc, 'code', '') or '').removeprefix('artifact_')
        if code == 'repository_dirty':
            outcome['handoff_error'] = code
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
    if session.sonar_report:
        artifact = report_artifact(session.sonar_report)
        # Never overwrite an explicit file or violate the existing export contract.
        if any(a['name'] == artifact['name'] for a in exported):
            outcome.setdefault('warnings', []).append(f"Sonar report name conflicts with {artifact['name']}.")
        else:
            combined = {**session.saved_artifacts, artifact['name']: artifact}
            try:
                validate_artifacts(list(combined.values()))
            except ArtifactError as exc:
                outcome.setdefault('warnings', []).append(f'Sonar report exceeds the available export budget: {exc}')
            else:
                session.saved_artifacts.update(combined)
                detail = json.loads(artifact['content'])
                outcome['evidence'].append(f"Sonar report {artifact['name']}: {detail['received']} of "
                                           f"{detail['total']} issues retained; nextQuery is in the report.")
    if session.saved_artifacts:
        outcome['artifacts'] = list(session.saved_artifacts.values())


def _checkpoint(session, answer: str, outcome: AgentOutcome, *, network_pause=None):  # NOSONAR (S3776)
    status = outcome['status']
    checkpoint: WorkflowCheckpoint = {
        'messages': [] if status == 'completed' else [*session.messages, {'role': 'assistant', 'content': answer}],
        **session.child_results.snapshot(),
        'child_recoveries': session.child_recoveries,
        'handoff_recoveries': sorted(session.handoff_recoveries),
        'tool_evidence': session.tool_evidence,
        'implementation_possible': session.implementation_possible,
        'included_intervention_ids': sorted(session.included_intervention_ids),
        'intervention_ids': sorted(session.delivered_intervention_ids),
        'user_updates': session.user_updates,
        'outcome': outcome,
    }
    if session.role_config.get('git_checks') and session.git_checks.pending:
        checkpoint['pending_git_checks'] = sorted(session.git_checks.pending)
    if session.memory.scope_changed:
        checkpoint['memory_scope_changed'] = True
    if network_pause:
        checkpoint['messages'] = list(session.messages)
        checkpoint['network_pause'] = network_pause
        # A retried read can go offline again before the checkout is reattached.
        prior = session.network_pause or {}
        if not session.checkout and prior.get('directory'):
            network_pause['directory'] = prior['directory']
            checkpoint['pr_tree'] = session.state['pr_tree']
    if status == 'completed':
        checkpoint['completed_delegations'] = {}
    if session.requirements and session.requirements.get('repair'):
        checkpoint['pr_repair'] = True
        checkpoint['pr_observations'] = sorted(session.pr_observations |
                                               pr_progress_keys(session.child_results.observations()))
        if session.checkout and status == 'partial':
            digest = pr_tree_digest(session.checkout['directory'], session.remaining_or_none())
            if digest:
                checkpoint['pr_tree'] = digest
            elif not network_pause and session.resuming and session.state.get('pr_tree'):
                checkpoint['pr_tree'] = session.state['pr_tree']
    if session.published_pr and status != 'completed':
        checkpoint['published_pr'] = session.published_pr
    if session.auto_checkout:
        checkpoint['auto_pr_checkout'] = True
    if session.sonar_report and status != 'completed':
        checkpoint['sonar_report'] = session.sonar_report
    if session.eval_summary and status != 'completed':
        checkpoint['eval_summary'] = session.eval_summary
    if session.operator_progress and status != 'completed':
        checkpoint['operator_progress'] = session.operator_progress
    if session.run_id:
        checkpoint['run_id'] = session.run_id
        if status != 'completed':
            for report in session.check_cache.values():
                if report.get('suite_key') and report.get('exit_code') == 0:
                    checkpoint['last_passed_suite'] = report['suite_key']
                elif (report.get('suiteKey') and report.get('status') == 'passed'
                      and report.get('sourceSessionId') == session.run_context.get('session_id')):
                    checkpoint['last_passed_suite'] = report['suiteKey']
    if session.requested_wait:
        checkpoint['await_tasks'] = session.requested_wait
    if session.review_progress and session.review_progress.snapshot is not None:
        checkpoint['review_progress'] = session.review_progress.snapshot
    if len(json.dumps(checkpoint, ensure_ascii=False).encode()) > RUNTIME['limits']['history_bytes']:
        raise RuntimeError('Harness checkpoint exceeds the history limit; sandbox must not restart with empty context')
    session.state.clear()
    session.state.update(checkpoint)


def _closed_pr_evidence(session):
    context = session.run_context or {}
    if not session.requirements or not session.requirements.get('repair'):
        return None
    if context.get('root_session_id') and context['root_session_id'] != context.get('session_id'):
        return None
    receipts = [*session.tool_evidence, *session.child_results.observations()]
    if not any(r.get('pullRequestState') for r in receipts):
        return None
    evidence = session.scoped_assessment(receipts, context.get('target_revision') or session.current_revision())
    if not evidence or evidence.get('revisionSource') != 'pr_assessment' or evidence.get('runId') != session.run_id:
        return None
    state = evidence.get('pullRequestState')
    if state not in ('merged', 'closed'):
        return None
    return evidence


def closed_pr_repair(session):
    """A closed PR cannot be repaired by assigning another worker to its head."""
    evidence = _closed_pr_evidence(session)
    if not evidence:
        return None
    state = evidence['pullRequestState']
    detail = f"{evidence['repository']}#{evidence['pullRequest']} at {evidence['revision']}: {evidence['summary']}"
    only_readiness = (session.requirements.get('readiness_only') and not session.user_updates
                      and not session.artifact_requirements and not session.child_results.failed
                      and all(c.get('stage') == 'pr_readiness' for c in session.child_results.completed.values()))
    verified = state == 'merged' and evidence.get('mergedChecksPassed') is True and not session.published_pr
    if session.run_id and not only_readiness:
        guidance = (render_prompt('workflow/merged_pr', revision=evidence['revision']) if verified else
                    render_prompt('workflow/closed_pr', state=state, revision=evidence['revision']))
        upsert_context(session.messages, {'role': 'system', 'content': guidance})
        return None
    if verified and only_readiness:
        return save_result(session, detail, 'completed', 'pull_request_merged_verified', {
            'revision': evidence['revision'], 'evidence': [detail], 'verification_status': 'passed',
            'errors': [], 'remaining_work': []})
    action = ('Use a separate PR for follow-up changes.' if state == 'merged'
              else 'Reopen the PR or specify an open PR before requesting repairs.')
    return save_result(session, detail + '\n' + action, 'blocked', 'pull_request_' + state, {
        'revision': evidence['revision'], 'evidence': [detail], 'errors': [], 'remaining_work': [action]})


def _assessment_action(requirements, evidence):
    if requirements['coverage_scope'] == 'unspecified':
        return 'Clarify the requested percentage and coverage scope before reporting readiness.'
    if not evidence:
        return ('Read or delegate pr_readiness for the current head and requested scope: '
                + json.dumps(requirements, ensure_ascii=False))
    action = 'Inspect the reported criteria on ' + evidence['revision'] + ': ' + evidence['summary']
    if requirements['repair']:
        action += '. Assign observed failures for repair and reassess the resulting head. Resolve missing evidence at its source.'
    return action


def _assess_requirements(session, target, report, *, published):
    receipts = [*session.tool_evidence, *session.child_results.observations()]
    evidence = session.scoped_assessment(receipts, target)
    if (session.requirements.get('readiness_only') and session.run_id
            and recent_assessment(evidence, session.run_id, session.requirements)):
        report.setdefault('verification_status', 'passed')
        report['evidence'] = [evidence['summary'], *report.get('evidence', [])]
    if (evidence and evidence.get('revisionSource') == 'pr_assessment'
            and evidence.get('pullRequestState') == 'merged' and evidence.get('mergedChecksPassed') is True
            and evidence.get('runId') == session.run_id and not published):
        return True
    # A failed verdict can finish a read-only assessment, never a published change.
    negative_assessment = (not published and not session.requirements['repair']
                           and report.get('verification_status') == 'failed'
                           and evidence and evidence.get('revisionSource') == 'pr_assessment'
                           and evidence['status'] == 'failed')
    if not evidence or (evidence['status'] != 'passed' and not negative_assessment):
        report['remaining_work'].append(_assessment_action(session.requirements, evidence))
        if report.get('verification_status') == 'passed':
            report.pop('verification_status')
        return False
    return True


def _outcome(session, status, reason, report):  # NOSONAR (S3776)
    if not report:
        errors = [value['error'] for value in session.child_results.failed.values()]
        if session.model_failure:
            errors.append(session.model_failure)
        report = {'errors': errors}
    else:
        report = dict(report)
    report['remaining_work'] = list(report.get('remaining_work', []))
    if status == 'completed' and getattr(session, 'checkout_error', None):
        status, reason = 'partial', 'pr_checkout_unavailable'
        report['remaining_work'].append(session.checkout_error)
        report.pop('verification_status', None)
    claimed_completed = status == 'completed'
    role_name = session.role_config.get('name', session.role_config.get('_ax_role'))
    children = [child for child in session.child_results.completed.values()
                if child.get('stage') not in ('pr_readiness', 'consultation')]
    engineer = (role_name in {'backend_engineer', 'frontend_engineer'}
                and (session.run_context or {}).get('stage') != 'consultation')
    delegated_implementation = any(requires_implementation_checks(child) for child in children)
    implementation = (engineer and session.implementation_possible) or delegated_implementation
    pinned_revision = ((session.run_context or {}).get('target_revision')
        if role_name in {'code_reviewer', 'qa_engineer'} and not implementation else None)
    revision = observed_revision(report, session.tool_evidence, pinned_revision)
    pull_request = session.pull_request()
    # A scoped assessment stays bound to its assignment when the PR moves.
    # Each assigned check must cover the current head.
    target = pinned_revision or session.current_revision()
    publication = session.publication_state(pull_request)
    if session.assessment_stage and status == 'completed':
        evidence = session.scoped_assessment(session.tool_evidence, session.run_context.get('target_revision'))
        if (not evidence or evidence.get('revisionSource') != 'pr_assessment'
                or evidence.get('runId') != session.run_id or report.get('revision') not in (None, evidence['revision'])):
            status, reason = 'partial', 'pr_assessment_unavailable'
            report.pop('verification_status', None)
            report['remaining_work'].append('Verify the assigned PR head and scope with pr_readiness.')
        else:
            revision = target = evidence['revision']
            reason = 'pr_assessed'
            report['verification_status'] = evidence['status']
            report['evidence'] = [evidence['summary'], *report.get('evidence', [])]
    published_checks = None
    if publication and not pinned_revision:
        _, published_head, checks = publication
        if not published_head:
            revision = None
        if checks and checks['revision'] == target:
            published_checks = checks
    if publication and not pinned_revision and reason != 'child_pending':
        if not published_checks or published_checks['status'] not in {'passed', 'failed'}:
            if status == 'completed':
                status, reason = 'partial', 'publication_readback_missing'
            report['remaining_work'].append(
                'Read back the PR head and check runs after the latest push. '
                'Use an authorized read-only specialist if needed.')
            if report.get('verification_status') == 'passed':
                report.pop('verification_status')
        elif published_checks['status'] == 'failed':
            if status == 'completed':
                status, reason = 'partial', 'publication_checks_failed'
            report['verification_status'] = 'failed'
            report['remaining_work'].append(published_checks['summary'])
    owner = (session.run_context or {}).get('root_session_id')
    root_assessment = not owner or owner == (session.run_context or {}).get('session_id')
    published = bool(pull_request and session.published_pr == pull_request)
    if (session.requirements and root_assessment and not session.assessment_stage and claimed_completed
            and not _assess_requirements(session, target, report, published=published)):
        status, reason = 'partial', 'publication_checks_unverified'
    findings = list(report.get('findings', []))
    if session.owns_verification:
        for child in latest_verification(children, target):
            for finding in unresolved_findings(child.get('outcome', {})):
                if finding not in findings:
                    findings.append(finding)
    if findings or 'findings' in report:
        report['findings'] = findings
    open_findings = unresolved_findings(report)
    if open_findings:
        report['verification_status'] = 'failed'
        if status == 'completed' and implementation:
            status, reason = 'partial', 'unresolved_in_scope_findings'
            report['remaining_work'].append('Resolve in-scope findings before acceptance: ' + '; '.join(
                finding['description'] for finding in open_findings))
    if (status == 'completed' and session.run_id and not session.assessment_stage and role_name in {'code_reviewer', 'qa_engineer'}
            and report.get('verification_status') != 'failed' and 'findings' not in report):
        status, reason = 'partial', 'verification_findings_missing'
        report['remaining_work'].append(
                'Return findings with description, scope and status (an empty list when none). '
                'Justify out-of-scope exclusions; minor or non-blocking does not mean out of scope. '
                'Classify the findings already collected; do not rerun completed checks.')
    if (status == 'completed' and session.state is not None and session.run_context is not None
            and engineer
            and isinstance(pull_request, dict) and not (revision or target)):
        status, reason = 'partial', 'implementation_revision_missing'
        report['remaining_work'].append(
            'Read back the current PR head or Git HEAD through a permitted tool and return its full '
            '40-character SHA in revision. Preserve the actual structured tool result; a requested SHA '
            'or a prose summary is not a read-back. Use a native GitHub PR metadata read, git rev-parse HEAD, '
            'or get_file_contents with a loaded repo:// resource at the full commit SHA. '
            'Printing REV from Python does not preserve structured PR metadata. '
            'Do not repeat completed writes.')
    if status == 'completed' and not pinned_revision and target and report.get('revision') not in (None,target):
        status, reason = 'partial','acceptance_revision_mismatch'
        report['remaining_work'].append('Final acceptance must match revision ' + target)
    coordinator = session.role_config.get('_workflow_coordinator')
    if coordinator and status == 'completed' and not report.get('evidence'):
        status, reason = 'partial', 'workflow_verification_missing'
        report['remaining_work'].append('Verify requested deliverables and provide matching evidence')
    if coordinator and status == 'completed' and session.owns_verification:
        rejected = sorted(child['role'] for child in latest_verification(children, target)
                          if verification_failed(child.get('outcome', {})))
        if rejected and report.get('verification_status') != 'failed':
            status, reason = 'partial', 'negative_verification_unacknowledged'
            report['verification_status'] = 'failed'
            report['remaining_work'].append(
                          'Acknowledge the negative verification from ' + ', '.join(rejected) +
                          '; resolve its findings if implementation is in the assigned scope')
        if delegated_implementation:
            verdict = report.get('verification_status')
            if rejected or verdict == 'failed':
                status, reason = 'partial', 'workflow_validation_failed'
                source = ' from ' + ', '.join(rejected) if rejected else ''
                report['remaining_work'].append(
                    'Resolve findings' + source + ' and verify the corrected revision')
            elif gap := implementation_verification_gap(children, target, session.run_id, verdict,
                                                        [*session.tool_evidence, *session.child_checks()]):
                status, reason = 'partial', 'workflow_validation_missing'
                report.pop('verification_status', None)
                report['remaining_work'].append(gap)
            if not target and _mentions_github_url(session.user_context):
                status, reason = 'partial','verification_revision_missing'
                report['remaining_work'].append(
                    'Read back the implementation revision before accepting verification: use a permitted '
                     'read-only tool or delegate one read-only PR-head check to a specialist. Return the '
                     'observed full SHA with the actual structured tool result, not another summary. '
                     'Reuse matching review and QA; do not repeat completed PR writes.')
    if status == 'completed' and pinned_revision and revision != pinned_revision:
        status, reason = 'partial', 'verification_revision_missing'
        report['remaining_work'].append('Observe and verify the requested revision ' + pinned_revision)
    if status == 'completed' and session.role_config.get('git_checks') and session.git_checks.pending:
        status, reason = 'partial', 'git_check_failed'
        report['remaining_work'].extend('Fix the check failure and retry ' + item
                                        for item in sorted(session.git_checks.pending))
    outcome = {'status': status, 'reason': reason}
    if engineer:
        outcome['implementation_possible'] = implementation
    for key in ('evidence', 'remaining_work', 'errors'):
        outcome[key] = list(dict.fromkeys(item.strip() for item in report.get(key, [])
                                          if isinstance(item, str) and item.strip()))
    if reason == 'user_input_required':
        outcome['questions'] = session.questions
    warnings = list(dict.fromkeys([*session.memory_warnings, *session.memory.warnings]))
    if warnings:
        outcome['warnings'] = warnings
    if revision or target:
        outcome['revision'] = target or revision
    if published_checks:
        outcome['evidence'].insert(0, f"Post-push PR head {published_checks['revision']}, "
                                   f"check runs {published_checks.get('ciState', published_checks['status'])}. "
                                   + published_checks['summary'])
    if report.get('verification_status') in {'passed', 'failed'}:
        outcome['verification_status'] = report['verification_status']
    if 'findings' in report:
        outcome['findings'] = report['findings']
    checks = [receipt for receipt in session.tool_evidence if receipt['kind'] == 'checks'] + session.child_checks()
    if checks:
        outcome['checks'] = checks[-8:]
    if session.child_results.resolved:
        outcome['resolved_delegations'] = session.child_results.resolved
    _export_artifacts(session, outcome, pull_request)
    return outcome


def _check_eval_summary(lines, answer):
    source, *measurements = lines
    reported = set(answer.splitlines())
    missing = [line for line in measurements if line not in reported]
    progress.trace_event('eval_summary_checked', measurements=len(measurements), supplied=len(missing))
    if not missing:
        return answer
    return '\n'.join([f'### Сверка AX · {source}', '',
                      'При расхождениях с анализом ниже используйте эти значения. '
                      'Показано до трёх workflow на показатель.', '', *missing, '',
                      '### Анализ оператора', '', answer])


def save_result(session, answer, status, reason, report=None):
    claimed_completed = status == 'completed'
    outcome = _outcome(session, status, reason, report)
    status = outcome['status']
    if session.assessment_stage and status in {'blocked', 'partial'} and reason not in {
            'user_input_required', 'publication_approval_required', 'child_pending'}:
        outcome['remaining_work'].append(STATUS_ONLY)
    if status != 'completed' and not outcome['remaining_work']:
        outcome['remaining_work'] = ['Task completeness is unverified']
    if claimed_completed and status != 'completed':
        answer = ('Completion is not verified (' + outcome['reason'] + ').\n' +
                  '\n'.join(outcome['remaining_work']))
    if (status != 'completed' and session.role_config.get('_ax_role') == 'project_operator'
            and report and report.get('answer')):
        session.operator_progress['draft'] = report['answer'][:3200]
    if session.eval_summary and reason not in {'child_pending', 'user_input_required'}:
        answer = _check_eval_summary(session.eval_summary, answer)
    if session.state is not None:
        _checkpoint(session, answer, outcome)
    if not session.assessment_stage and reason not in {'child_pending', 'user_input_required'}:
        capture_memory(session, answer, status)
    session.memory.outcome = outcome
    if session.memory.warnings:
        outcome['warnings'] = list(dict.fromkeys([*outcome.get('warnings', []), *session.memory.warnings]))
    return answer


def contract_rate_limit(session):
    from .task_contract import rate_limit_result
    result = rate_limit_result(session.state)
    outcome = result['outcome']
    outcome['evidence'] = report_receipts(session)
    if session.saved_artifacts:
        outcome['artifacts'] = list(session.saved_artifacts.values())
    session.memory.outcome = outcome
    _checkpoint(session, result['answer'], outcome)
    return result['answer']


def wait_for_network(session, round_number, service=None, retry_read=None):
    """Keep the last completed tool exchange, without generating a fallback answer."""
    session.memory.run_complete = False
    outcome: AgentOutcome = {'status': 'partial', 'reason': 'waiting_for_network', 'evidence': [],
               'errors': [], 'remaining_work': ['Resume generation from the saved tool results']}
    if session.saved_artifacts:
        outcome['artifacts'] = list(session.saved_artifacts.values())
    session.memory.outcome = outcome
    pause = {'round': round_number, 'forced_final': session.forced_final, 'requirements': session.requirements,
             'artifact_requirements': session.artifact_requirements}
    if session.checkout:
        pause['directory'] = session.checkout['directory']
    if service:
        pause['service'] = service
    if retry_read:
        pause['retry_read'] = retry_read
    answer = f"Waiting for the {service or 'model'} connection to recover."
    _checkpoint(session, answer, outcome, network_pause=pause)
    return answer


def wait_for_children(session, answer='', report=None):
    session.memory.run_complete = False
    if session.requested_wait is None:
        session.requested_wait = {'session_ids':list(dict.fromkeys(v['session_id']
            for v in session.child_results.failed.values() if v.get('pending'))),'wait_for':'all'}
    return save_result(session, answer or 'Waiting for durable child tasks', 'partial', 'child_pending',
        {'evidence':(report or {}).get('evidence',retained_receipts(session.messages,session.child_results.completed,session.tool_evidence)),
         'errors':(report or {}).get('errors',[]),
         'remaining_work':['Await selected child results; independent work is checkpointed']})


def report_receipts(session):
    return retained_receipts(session.messages, session.child_results.completed, [*session.tool_evidence, *session.child_checks()],
                             target_revision=session.current_revision())


def blocked_tool_input(session, detail):
    return save_result(session, 'Tool input requires reconciliation: ' + detail, 'blocked',
                       'non_retryable_tool_input',
                       {'evidence': retained_receipts(session.messages, session.child_results.completed, session.tool_evidence),
                        'errors': [detail], 'remaining_work': [
                            'Correct the structural input before repeating this operation: ' + detail]})


def partial_answer(session, answer='', report=None):  # NOSONAR (S3776)
    session.memory.run_complete = False
    if any(v.get('pending') for v in session.child_results.failed.values()):
        return wait_for_children(session, answer, report)
    if report is None:
        receipts = report_receipts(session) if session.state is not None else []
        report = {'evidence': receipts, 'remaining_work': [],
                  'errors': [e for e in (session.model_failure, session.final_validation_error) if e]}
    denials = [session.child_recovery_errors[v['session_id']] for v in session.child_results.failed.values()
               if v.get('session_id') in session.child_recovery_errors]
    if denials:
        report = {**report, 'errors': list(dict.fromkeys([*report.get('errors', []), *denials]))}
    if session.output_read_loop:
        report = {**report, 'errors': list(dict.fromkeys([*report.get('errors', []), session.output_read_loop])),
            'remaining_work': report.get('remaining_work') or [
                ('Verify the path against the checkout, this worker\'s saved results, or the child\'s exported '
                'artifacts. Preserve completed work and do not repeat writes.')]}
    if not answer.strip() and report['evidence']:
        answer = 'Retained evidence (not a completion claim):\n' + '\n'.join(
            item[:400] for item in report['evidence'][:4])
    recoverable = child_tasks.recoverable_children(session)
    rate_limited = session.model_http_status == 429
    if rate_limited:
        report['remaining_work'] = [*report['remaining_work'],
            'Restore model access and resume the existing session from its saved checkpoint; do not repeat writes.']
    blocked_child = any(value not in recoverable and (value.get('status') == 'blocked' or
                        value.get('status') == 'failed' and not value.get('resumable')
                        ) for value in session.child_results.failed.values())
    blocked_child = blocked_child and not any(child_tasks.can_delegate_child(session, child) for child in recoverable)
    incomplete_child = bool(session.child_results.failed)
    if session.child_results.failed:
        # Full child answers stay in the checkpoint/tool history. Do not recursively
        # copy nested transcripts into the user-facing answer at every parent level.
        summaries = []
        for value in session.child_results.failed.values():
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
        for value in session.child_results.failed.values():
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
        if child_tasks.needs_checkpoint(session, value):
            report['remaining_work'].append('Resume the existing ' + value['role'] +
                ' child with session_id=' + value['session_id'] + ' to preserve its uncommitted changes.')
            continue
        recovery_limit_detail = ('Recovery after a model outage is limited to ' + str(session.recovery_limit)
            + ' continuations per child. New tool output is required after the first continuation, '
            'with one exception when both activations failed solely with the same provider error.'
            if model_outage_recovery(value) else
            'Further budget recovery requires new tool-observed checks and is limited to '
            + str(session.recovery_limit) + ' per child.')
        report['remaining_work'].append('Resume the existing ' + value['role'] +
            ' child with session_id=' + value['session_id'] +
            ': verify existing effects and finish its concrete remaining deliverables; do not repeat writes. '
            + recovery_limit_detail)
    if blocked_child:
        status = 'Partial result: a delegated task is blocked; resolve its reported precondition.'
    elif session.output_read_loop:
        status = 'Partial result: repeated output-read errors stopped tool use. Collected reports are retained.'
    elif rate_limited:
        status = 'Partial result: model endpoint returned HTTP 429; rate limit or quota exhausted. Saved work is retained.'
    elif session.final_validation_error:
        status = 'Partial result: the model returned an invalid final result; inspect the saved evidence.'
    elif session.model_failure:
        status = 'Partial result: the model request failed; task completeness is unverified.'
    elif incomplete_child:
        status = 'Partial result: a delegated task is incomplete. Inspect its evidence before retrying.'
    else:
        status = ('Partial result: work budget exhausted. Task completeness is unverified. '
                  'External actions may have persisted; inspect their results before retrying.')
    reason = 'work_budget_exhausted'
    for flag, candidate in (
                            (blocked_child, 'delegated_task_blocked'),
                            (session.output_read_loop, 'output_read_loop'),
                            (recoverable, 'child_recovery_required'),
                            (session.final_validation_error, 'invalid_final_result'),
                            (rate_limited, 'model_rate_limited'),
                            (session.model_failure, 'model_request_failed'),
                            (incomplete_child, 'delegated_task_incomplete')):
        if flag:
            reason = candidate
            break
    return save_result(session, status + ('\n\n' + answer.strip() if answer else ''),
                       'blocked' if blocked_child or rate_limited or session.output_read_loop else 'partial', reason, report)


def finish_answer(session, message, result, round_number, remaining):  # NOSONAR (S3776)
    answer = message.get("content")
    report = None
    if session.state is not None:
        finish_reason = result['choices'][0].get('finish_reason')
        try:
            repair_evidence = (lambda: report_receipts(session)) if session.invalid_results or session.repairing_checkpoint else None
            report = parse_result(answer, finish_reason, repair_evidence=repair_evidence)
            answer = report['answer']
        except ValueError as exc:
            session.invalid_results += 1
            reason = getattr(exc, 'code', str(exc))
            session.format_error = str(exc)
            progress.trace_event('final_result_invalid', round=round_number, attempt=session.invalid_results,
                   reason=reason, **({'detail': exc.detail} if hasattr(exc, 'detail') else {}),
                   content_chars=len(answer) if isinstance(answer, str) else 0,
                   finish_reason=finish_reason if finish_reason in
                       ('stop', 'length', 'tool_calls', 'content_filter') else 'unknown')
            # Preserve even the failed correction in the resumable checkpoint.
            session.messages.append({'role': 'assistant', **message})
            # A malformed working reply is not a finalization boundary.
            # Give a no-progress child one opportunity for reconciliation
            # under the same delegation permissions and remaining budget.
            if (not session.forced_final and not session.reconciliation_requested and round_number < session.max_tool_rounds
                    and session.tool_seconds() >= session.submission_budget
                    and any(child.get('resumable') and not child.get('pending')
                            and child.get('outcome', {}).get('reason') == 'workflow_no_progress'
                            and not model_outage_recovery(child)
                            and child.get('session_id') not in session.child_recovery_errors
                            and child_tasks.can_delegate_child(session, child) for child in session.child_results.failed.values())):
                session.reconciliation_requested = True
                session.invalid_results = 0
                child_tasks.request_child_reconciliation(session)
                return None
            session.final_validation_error = 'model returned an invalid final result: ' + reason
            if session.forced_final and reason == 'truncated_result' and not answer:
                return partial_answer(session)
            time_left = session.deadline - time.monotonic()
            round_duration = remaining - time_left
            # A child already supplies the incomplete outcome and its receipts.
            # Keep them when a format retry has less time than the reply it must repair.
            if (session.invalid_results >= 2 or time_left <= 0
                    or (session.forced_final and session.child_results.failed and time_left < round_duration)):
                return partial_answer(session)
            return None
        if session.invalid_results or session.repairing_checkpoint:
            session.final_validation_error = None
            progress.trace_event('final_result_recovered', round=round_number)
    elif not isinstance(answer, str) or not answer.strip():
        if session.forced_final:
            return partial_answer(session)
        raise RuntimeError("model endpoint returned an empty answer")
    if session.output_read_loop:
        return partial_answer(session, answer, report)
    if report and report['status'] in {'blocked', 'failed'}:
        session.memory.run_complete = False
        return save_result(session, answer, report['status'], 'agent_reported', report)
    if session.child_results.failed:
        if report and report['status'] == 'partial':
            can_resume = (not session.forced_final and session.tool_seconds() > min(30, session.turn_timeout / 2)
                and any(child_tasks.can_delegate_child(session, child) for child in child_tasks.recoverable_children(session)))
            if not can_resume:
                return partial_answer(session, answer, report)
        if session.forced_final:
            return partial_answer(session, report=report)
        if not any(value.get('resumable') for value in session.child_results.failed.values()):
            return partial_answer(session, report=report)
        if session.reconciliation_requested:
            return partial_answer(session, report=report)
        session.messages.append({'role': 'assistant', **message})
        session.reconciliation_requested = True
        child_tasks.request_child_reconciliation(session)
        return None
    progress.trace_event("assistant_answer", round=round_number, content=answer.strip())
    if session.remaining_or_none() is None:
        progress.trace_event('turn_partial', reason='turn_deadline_exhausted',
               round=round_number)
        return partial_answer(session, answer, report)
    if (session.repairing_checkpoint or session.invalid_results) and report and report['status'] == 'partial':
        session.memory.run_complete = False
        return save_result(session, answer, 'partial', 'agent_reported', report)
    if session.forced_final and not (report and report['status'] == 'completed'
                             and report['evidence'] and not session.model_failure):
        progress.trace_event('turn_partial', reason='work_budget_exhausted',
               round=round_number)
        return partial_answer(session, answer, report)
    if report and report['status'] == 'partial':
        session.memory.run_complete = False
        return save_result(session, answer, 'partial', 'agent_reported', report)
    return save_result(session, answer.strip(), 'completed', 'answer_returned', report)
