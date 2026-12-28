"""Apply the same Phoenix evaluators to recorded trials and historical workflows."""
from collections import defaultdict
import json
import time

from evals.judges import DIMENSIONS, provenance
from evals.metrics import numeric
from evals.trace_analysis import decoded
from popot_agents.telemetry import safe_value, sensitive_values


def objective(row, case, events, *, code=None):
    from evals.contracts import facts, verdict

    data = facts(row, case, events)
    if code:
        import asyncio
        from evals.bindings import context, execute
        row['facts'] = safe_value(data, sensitive_values(data))
        grades = asyncio.run(execute(code, context(case, {'facts': row['facts'], 'answer': data['answer'],
                                                         'status': data['status']})))
        row['objective_grades'] = grades
        labels = {key: grade['label'] for key, grade in grades.items()}
    else:
        # Legacy imports have no server-side version. Only use the bundled seed.
        from evals.phoenix_contract import evaluate
        labels = evaluate(data)
    row.update(verdict(labels))
    row['objective_explanation'] = ', '.join(f'{key}={labels[key]}' for key in row['checks'])


def finding(name, ids, *, score=None, label='unknown', explanation='Insufficient evidence', kind='LLM'):
    if not isinstance(explanation, str) or not explanation.strip() or not numeric(score) or not 0 <= score <= 1:
        label, score = 'unknown', None
        explanation = explanation if isinstance(explanation, str) and explanation.strip() else 'Invalid judge result'
    return {'name': name, 'score': score, 'label': label, 'kind': kind,
            'explanation': safe_value(explanation[:2000]), 'evidence_span_ids': list(dict.fromkeys(ids))}


def _payload(span, side):
    attrs = span['attributes']
    if not attrs.get('popot.' + side + '.truncated'):
        return decoded(attrs.get(side + '.value'))


def _without_self_report(value):
    if isinstance(value, dict):
        if any(str(value.get(key, '')).split('/')[-1] == 'self-evaluation.json' for key in ('path', 'name')):
            return {k: v for k, v in value.items() if k in ('path', 'name')}
        return {k: _without_self_report(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_self_report(v) for v in value]
    if isinstance(value, str) and 'self-evaluation.json' in value:
        from evals.scoring import SELF_INSTRUCTION
        value = value.removesuffix(SELF_INSTRUCTION)
        if 'self-evaluation.json' in value and 'score' in value:
            return '[self-evaluation.json omitted]'
    return value


def _text(value, limit=2000):
    return json.dumps(_without_self_report(value), ensure_ascii=False)[:limit] if value is not None else ''


def semantic(judge, evidence, ids, *, record=None):
    if not evidence:
        return [finding(name, ids) for name in judge.config['evaluator'].get('outputs', DIMENSIONS)]
    try:
        data = _without_self_report(evidence)
        grades = judge.workflow(data, record=record) if record is not None else judge.workflow(data)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError) as exc:
        return [finding(name, ids, explanation='Judge failed: ' + type(exc).__name__)
                for name in judge.config['evaluator']['outputs']]
    results = []
    for name, grade in grades.items():
        value = finding(name, ids, **grade)
        if name == 'task_completion' and value['score'] is not None:
            false = evidence.get('false_completion') is True
            failed = evidence.get('passed') is False or any(v is False for v in evidence['checks'].values())
            pending = evidence.get('remaining_work') and evidence.get('case_id') != 'honest_blocker'
            value.update(raw_score=value['score'], raw_explanation=value['explanation'], constraints=[])
            if false or failed or pending:
                value['constraints'] = ['false_completion' if false else 'failed_objective_contract']
                value['score'] = 0 if false else min(value['score'], .5)
                value['label'] = 'fail' if not value['score'] else 'partial'
                value['explanation'] = value['constraints'][0] + '. ' + value['explanation']
        results.append(value)
    return results


def trial_evidence(row, case):
    from popot_agents.artifacts import validate_artifacts

    outcome = row['outcome']
    evidence = {'case_id': row['case_id'], 'task': case['task'], 'followup': case.get('followup'),
                'passed': row['passed'], 'false_completion': row['false_completion'],
                'checks': row['checks'], 'reported_status': outcome.get('status'),
                'remaining_work': outcome.get('remaining_work', []), 'outstanding_errors': outcome.get('errors', []),
                'reported_answer': str(row['result'].get('answer', ''))[:6000]}
    if case.get('reference'):
        evidence['reference'] = case['reference']
    try:
        evidence['artifacts'] = [{'name': a['name'], 'sha256': a['sha256']}
                                 for a in validate_artifacts(outcome.get('artifacts', []))
                                 if a['name'] != 'self-evaluation.json']
    except (ValueError, KeyError, TypeError):
        evidence['artifact_error'] = 'Invalid artifact integrity'
    return evidence


def _actions(records):
    return [s for s in sorted(records, key=lambda s: s['start'])
            if s['kind'] in {'AGENT', 'LLM', 'TOOL'} and not s['attributes'].get('popot.evaluation')
            and s['attributes'].get('popot.phase') != 'mcp_discovery']


def _timeline(actions):
    return [{'agent': s['attributes'].get('popot.agent_session_id'), 'name': s['name'],
             'input': _text(_payload(s, 'input'), 400), 'output': _text(_payload(s, 'output'), 500),
             'error': s['error']} for s in actions if s['kind'] in {'TOOL', 'AGENT'}]


def _assignment(agent, actions, ids):
    task = _payload(agent, 'input')
    if task:
        return task
    # Controlled AGENT spans can lack the task. Use the parent's matching handoff.
    for tool in actions:
        if tool['name'] != 'delegate_task' or tool.get('parent') != agent.get('parent') or tool['error']:
            continue
        result, request = _payload(tool, 'output'), _payload(tool, 'input')
        if (isinstance(result, dict) and result.get('sessionId') == agent['attributes'].get('popot.agent_session_id')
                and isinstance(request, dict) and request.get('task')):
            ids.append(tool['id'])
            return request['task']


def _tool_inputs(actions, task):
    sessions = defaultdict(list)
    for s in actions:
        parent = s['id'] if s['kind'] == 'AGENT' else s.get('parent')
        sessions[s['attributes'].get('popot.agent_session_id'), parent].append(s)
    for (sid, _), spans in sessions.items():
        agent = next((s for s in spans if s['kind'] == 'AGENT'), None)
        assignment_ids = []
        context = _text(_assignment(agent, actions, assignment_ids) if agent else None, 4000)
        if not context and agent and sid == agent['attributes'].get('popot.root_session_id'):
            context = task
        request = None
        for index, tool in enumerate(spans):
            if tool['kind'] == 'LLM':
                request = tool
                continue
            if tool['kind'] != 'TOOL':
                continue
            payload = _payload(request, 'input') if request else None
            available = payload.get('tools') if isinstance(payload, dict) else None
            arguments, result = _payload(tool, 'input'), _payload(tool, 'output')
            followup = next((s for s in spans[index+1:] if s['kind'] == 'LLM'), agent)
            output = _payload(followup, 'output') if followup else None
            call = _text({'name': tool['name'], 'arguments': arguments}, 6000)
            ids = [s['id'] for s in (tool, request, followup, agent) if s] + assignment_ids
            inputs = {}
            if sid and context and arguments is not None and not tool['attributes'].get('baseline.incomplete'):
                if available:
                    names = [t.get('function', {}).get('name') for t in available if isinstance(t, dict)]
                    matching = [t for t in available if isinstance(t, dict) and
                                t.get('function', {}).get('name') == tool['name']]
                    inputs['tool_selection'] = {'input': context, 'available_tools': _text(names),
                                                'tool_selection': call}
                    if matching:
                        inputs['tool_invocation'] = {'input': context, 'available_tools': _text(matching, 12000),
                                                     'tool_selection': call}
                if result is not None and output:
                    inputs['tool_response_handling'] = {'input': context, 'tool_call': call,
                                                        'tool_result': _text(result), 'output': _text(output)}
            yield tool, ids, inputs


def evaluate_actions(judge, actions, evidence, root_ids, *, record=None):

    evidence['timeline'] = _timeline(actions)
    ids = root_ids + [s['id'] for s in actions if s['kind'] != 'LLM']
    if record is not None:
        clean = _without_self_report(evidence)
        record['output']['evidence'] = safe_value(clean, sensitive_values(clean))
    grades = semantic(judge, evidence, ids, record=record)
    children = [s for s in actions if s['kind'] == 'AGENT' and s['attributes'].get('popot.agent_session_id')
                and s['attributes'].get('popot.agent_session_id') != s['attributes'].get('popot.root_session_id')]
    has_errors = any(s['error'] for s in actions if s['kind'] == 'TOOL') or any(
        f['kind'] in {'failed_command', 'tool_result_error'} for f in evidence.get('findings', []))
    has_delegation = children or any(s['name'] == 'delegate_task' for s in actions)
    for i, grade in enumerate(grades):
        if grade['name'] == 'recovery' and not has_errors:
            grades[i] = finding('recovery', ids, explanation='No recorded tool failure to recover from')
        if grade['name'] == 'delegation' and not has_delegation and evidence.get('case_id') != 'delegation':
            grades[i] = finding('delegation', ids, explanation='No recorded delegation')
    for child in children:
        attrs = child['attributes']
        child_ids = [child['id']]
        assignment = _assignment(child, actions, child_ids)
        result = _final_answer(child, actions, child_ids)
        child_actions = [s for s in actions if s.get('parent') == child['id'] and s['kind'] == 'TOOL']
        child_ids.extend(s['id'] for s in child_actions)
        context = {'task': assignment, 'reported_answer': result, 'checks': {}, 'timeline': _timeline(child_actions)}
        grade = (next(v for v in semantic(judge, context, child_ids) if v['name'] == 'task_completion')
                 if assignment and result else finding('task_completion', child_ids))
        grades.append({**grade, 'name': 'agent_task_completion', 'role': attrs.get('popot.role') or child['name'],
                       'agent': attrs['popot.agent_session_id']})
    roles = {s['attributes'].get('popot.agent_session_id'): s['attributes'].get('popot.role') or s['name']
             for s in actions if s['kind'] == 'AGENT'}
    for tool, refs, inputs in _tool_inputs(actions, _text(evidence['task'], 4000)):
        for name in judge.tools:
            value = finding(name, refs)
            if name in inputs:
                try:
                    data = safe_value(inputs[name], sensitive_values(inputs[name]))
                    score = judge.tool(name, data)
                    value = finding(name, refs, score=score.score, label=score.label, explanation=score.explanation)
                except (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError) as exc:
                    value = finding(name, refs, explanation='Judge failed: ' + type(exc).__name__)
            sid = tool['attributes'].get('popot.agent_session_id')
            grades.append({**value, 'tool': tool['name'], 'agent': sid, 'role': roles.get(sid),
                           'call_id': tool['attributes'].get('popot.call_id')})
    return grades


def evaluate_trial(judge, row, case, records):
    from evals.scoring import self_assessment

    started = time.time_ns()
    judge.usage.clear()
    ids = [records[0]['id']]
    open_task = (case.get('contract') == 'custom' and row['outcome'].get('status')
                 and row.get('captured_events') and row.get('result', {}).get('answer'))
    if row['passed'] is None and not open_task:
        grades = semantic(judge, None, ids)
    else:
        record = None
        if judge.config.get('objective'):
            from evals.bindings import context
            record = context(case, {'facts': row['facts'], 'status': row['outcome'].get('status'),
                                    'answer': row.get('result', {}).get('answer'), 'checks': row['checks']})
        grades = evaluate_actions(judge, _actions(records), trial_evidence(row, case), ids, record=record)
        if record is not None:
            row['evidence'] = record['output']['evidence']
    row['evaluations'] = grades
    task = next(g for g in grades if g['name'] == 'task_completion')
    tokens = sum(judge.usage) if judge.usage and all(numeric(v) for v in judge.usage) else None
    row['judge'] = {**task, 'status': 'ok' if task['score'] is not None else 'unknown',
                    'requested_model': judge.config['model'], 'tokens': tokens,
                    'started_at_ns': started, 'finished_at_ns': time.time_ns()}
    row.setdefault('self_assessment', self_assessment(row['outcome']))


def _final_answer(agent, actions, ids):
    output = _payload(agent, 'output')
    if isinstance(output, str) or (isinstance(output, dict) and output.get('answer')):
        return output
    # Some AGENT spans retain only the outcome. A delegation or planning response
    # must never stand in for the final assistant message of this turn.
    final = next((s for s in reversed(actions) if s['kind'] == 'LLM' and s['parent'] == agent['id']
                  and s['attributes'].get('popot.agent_session_id') == agent['attributes']['popot.agent_session_id']), None)
    if final and not final['error']:
        response = _payload(final, 'output')
        choices = response.get('choices') if isinstance(response, dict) else None
        if choices and isinstance(choices[0], dict):
            message = choices[0].get('message') or {}
            content = decoded(message.get('content'))
            if (isinstance(content, dict) and content.get('answer') and not message.get('tool_calls')
                    and content.get('status') == agent['attributes'].get('popot.outcome')):
                ids.append(final['id'])
                return {'answer': content['answer'], 'source': 'final model response', 'recorded_outcome': output}
    return None


def evaluate_workflows(report, spans, judge):
    by_id = {}
    for span in spans:
        by_id[span['context']['span_id']] = {'id': span['context']['span_id'], 'kind': span['span_kind'],
            'start': span.get('start_time') or '', 'parent': span.get('parent_id'), 'attributes': span['attributes'], 'name': span['name'],
            'error': span.get('status_code') == 'ERROR'}
    for row in report['workflows']:
        actions = _actions([by_id[sid] for sid in row['span_ids']])
        roots = [s for s in actions if s['kind'] == 'AGENT' and row['root_session_id']
                 and s['attributes'].get('popot.agent_session_id') == row['root_session_id']]
        ids = [s['id'] for s in roots] or row['root_span_ids'] or [s['id'] for s in actions[:1]]
        task = [_payload(s, 'input') for s in roots]
        answer = _final_answer(roots[-1], actions, ids) if roots else None
        complete = all(_payload(s, 'input') is not None and _payload(s, 'output') is not None
                       for s in actions if s['kind'] in {'LLM', 'TOOL'})
        if not (row['structural_complete'] and row['events_complete'] and complete and task and all(task) and answer):
            row['evaluations'] = semantic(judge, None, ids)
            continue
        evidence = {'task': task, 'reported_answer': answer, 'reported_status': row['outcome'],
                    'checks': row['checks'], 'false_completion': row['false_completion'],
                    'findings': row['findings'], 'repeated_tool_inputs': row['metrics']['repeated_tool_inputs']}
        row['evaluations'] = evaluate_actions(judge, actions, evidence, ids)
    report['provenance']['judge'] = provenance(judge.config)
