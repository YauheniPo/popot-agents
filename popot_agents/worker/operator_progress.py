"""Keep immutable reports and unfinished diagnostic work scoped to an operator workflow."""
import hashlib
import json
import re

from popot_agents import progress, tools
from . import mcp_client


def brief(session):
    """Keep the request-local index small even when a report spans many tool pages."""
    snapshot = session.operator_progress
    index = {run_id: {name: saved['outputArtifact'] if isinstance(saved, dict) else 'available'
                      for name, saved in sections.items()}
             for run_id, sections in snapshot.get('sections', {}).items()}
    context = {'saved_sections': index, 'holmes_jobs': list(snapshot.get('holmes', {}).values())}
    if session.resuming:
        outcome = session.state.get('outcome') or {}
        context['previous_report'] = {
            'draft_excerpt': snapshot.get('draft', ''),
            **{name: [item[:400] for item in outcome.get(name, [])[:6]]
               for name in ('evidence', 'remaining_work', 'errors')},
        }
    return '\n'.join([*session.eval_summary, json.dumps(context, ensure_ascii=False)])


def _question_key(question):
    return hashlib.sha256(question.strip().encode()).hexdigest()


def holmes_request(session, arguments):
    """Follow unfinished investigations and allow a fresh start after a terminal result."""
    params = arguments.get('parameters')
    if (arguments.get('kind') != 'holmes' or not isinstance(params, dict)
            or set(params) - {'question', 'wait_seconds'} or not isinstance(params.get('question'), str)):
        return arguments
    job = session.operator_progress.get('holmes', {}).get(_question_key(params['question']))
    if not job or job['state'] not in {'pending', 'active'}:
        return arguments
    progress.trace_event('holmes_job_reused', job=job['job'])
    poll = {key: value for key, value in params.items() if key != 'question'}
    return {**arguments, 'parameters': {**poll, 'job': job['job']}}


def record_holmes(session, arguments, output):
    if arguments.get('kind') != 'holmes':
        return
    try:
        result = json.loads(output)
    except ValueError:
        return
    if (not isinstance(result, dict) or result.get('isError') or not isinstance(result.get('status'), dict)
            or not re.fullmatch('holmes-ax-[a-z0-9-]{1,50}', str(result.get('job')))):
        return
    jobs = session.operator_progress.setdefault('holmes', {})
    job, status = result['job'], result['status']
    question = arguments.get('parameters', {}).get('question')
    if isinstance(question, str) and 'job' not in arguments['parameters']:
        jobs[_question_key(question)] = {'job': job, 'question_excerpt': progress.redact_text(question)[:180]}
    for entry in jobs.values():
        if entry['job'] == job:
            entry['state'] = next((key for key in ('succeeded', 'failed', 'active') if status.get(key)), 'pending')


def _remember(session, run_id, section, result):
    reports = session.operator_progress.setdefault('sections', {})
    # Keep one current report and one comparison baseline.
    if run_id not in reports and len(reports) >= 2:
        del reports[next(iter(reports))]
    if len(result) > 4096:
        # MCP already saved the entire response if it clipped the preview.
        saved = re.match(r'\n\[preview truncated; total_chars=\d+\]\nFull output: (\.tool-results/[a-f0-9]{32}\.txt)\n',
                         result[tools.MAX_TOOL_OUTPUT:])
        result = {'outputArtifact': saved[1] if saved else tools.save_tool_output(result)}
        if section == 'summary':
            result['rankings'] = session.eval_summary
    reports.setdefault(run_id, {})[section] = result


def _reuse(session, params, section, saved):
    if isinstance(saved, dict):
        path = saved['outputArtifact']
        if session.resuming:
            # Only the tool UID can check private files after a workspace restore.
            try:
                tools.execute_tool('read_tool_output', {'path': path, 'limit': 1},
                                   session.allowed, timeout_seconds=session.tool_seconds())
            except tools.SavedToolOutputUnavailable:
                return None
        if section == 'summary':
            session.eval_summary = saved['rankings']
        output = json.dumps({'reused': True, 'section': section, 'outputArtifact': path})
    else:
        output = saved
        if section == 'summary':
            _capture_summary(session, params, output)
    progress.trace_event('eval_section_reused', run_id=params['run_id'], section=section)
    return output


def _capture_summary(session, arguments, raw):
    from evals.runtime import ranking_lines

    try:
        data = json.loads(raw)
        run_id = arguments.get('run_id') or data['run_id']
        if not re.fullmatch('[a-f0-9]{32}', run_id):
            raise ValueError('Invalid eval run ID')
        lines = ranking_lines(data.get('summary', data))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        session.eval_summary = []
        session.operator_progress.pop('sections', None)
        session.memory_warnings.append('Runtime eval ranking unavailable for the latest report.')
        progress.trace_event('eval_summary_unavailable')
        return
    session.eval_summary = [f'Runtime evals `{run_id}`', *lines]
    if 'summary' in data:
        for section in ('summary', 'audit', 'provenance'):
            if section in data:
                _remember(session, run_id, section, json.dumps(data[section], ensure_ascii=False))


def call(session, native, params):
    server = session.mcp_servers['evals']
    timeout = session.tool_seconds()
    run_id, section = params.get('run_id'), params.get('section', 'summary')
    if native == 'run_runtime_evals':
        return mcp_client.call_tool(server, native, params, timeout_seconds=timeout,
                                    on_result=lambda args, raw: _capture_summary(session, args, raw))
    if (set(params) - {'run_id', 'section'} or not isinstance(run_id, str)
            or not re.fullmatch('[a-f0-9]{32}', run_id) or not isinstance(section, str)
            or section == 'publication'):
        return mcp_client.call_tool(server, native, params, timeout_seconds=timeout)
    sections = session.operator_progress.get('sections', {}).get(run_id, {})
    if section in sections:
        reused = _reuse(session, params, section, sections[section])
        if reused is not None:
            return reused
        del sections[section]
    if section == 'summary':
        output = mcp_client.call_tool(server, native, params, timeout_seconds=session.tool_seconds(),
                                      on_result=lambda args, raw: _capture_summary(session, args, raw))
        if not session.eval_summary:
            return output
    else:
        output = mcp_client.call_tool(server, native, params, timeout_seconds=session.tool_seconds())
    _remember(session, run_id, section, output)
    return output
