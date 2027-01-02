"""Read-only, bounded runtime trace summaries for the local Phoenix dashboard."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path

from evals.runtime import distribution
from evals.trace_analysis import command_exit_code, decoded, digest, events, number

PROJECT = json.loads(Path(__file__).with_name('config.json').read_text())['x-tracing']['project']
DAY = 86400
QUALITY = ('task_completion', 'false_completion', 'recovery', 'completeness')
JUDGE = ('judge_duration', 'judge_tokens', 'judge_cost')
BUDGET = {'bash': 120, 'delegate_task': 300, 'await_tasks': 300}
BUCKETS = 24


def _seconds(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()


def _usage(calls, key, complete):
    values = [call[key] for call in calls]
    return sum(values) if complete and values and all(map(number, values)) else None


def _waiting(intervals):
    total = last = 0
    for start, end in sorted(intervals):
        total += max(0, end - max(start, last))
        last = max(end, last)
    return total


def _trace(db, rowid, trace_id, runtime=True):
    root = None
    agent_roles = {}
    models, tools, waits = [], [], []
    agents = errors = timeouts = commands = failed = expected = 0
    attempts = []
    timeout_events = 0
    harness = truncated = False
    for sid, parent, kind, name, start, end, status, raw, recorded in db.execute("""
        SELECT span_id,parent_id,span_kind,name,start_time,end_time,status_code,attributes,events
        FROM spans WHERE trace_rowid=?""", (rowid,)):
        attrs = json.loads(raw)
        popot = attrs.get('popot', {})
        start, end = _seconds(start), _seconds(end)
        if popot.get('evaluation'):
            continue
        if parent is None:
            origin = popot.get('worker_origin')
            if kind == 'AGENT' and origin in ('direct', 'schedule', 'github_mcp_probe'):
                role = str(popot.get('role') or name)
            elif not runtime and origin != 'delegation' and not popot.get('parent_session_id'):
                origin = 'eval' if attrs.get('baseline', {}).get('case_id') else 'other'
                role = str(popot.get('role') or 'unknown')
            else:
                continue
            root = dict(id=trace_id, span=sid, role=role, origin=origin, end=end, duration=end-start,
                        failed=status == 'ERROR', outcome=popot.get('outcome', 'unknown'))
        if kind in ('AGENT', 'CHAIN'):
            for _, event, data, fields in events([{'events': json.loads(recorded or '[]') or []}]):
                harness |= event == 'harness_started'
                truncated |= event == 'model_request' and bool(fields.get('popot.event.truncated'))
                if event == 'model_request':
                    attempts.append(data.get('attempt', 1))
                timeout_events += event == 'model_timeout'
            if kind == 'AGENT':
                agents += 1
                expected += popot.get('model_requests', 0)
                if parent:
                    agent_roles[parent] = (sid, str(popot.get('role') or name))
            continue
        if kind not in ('LLM', 'TOOL') or popot.get('phase') == 'mcp_discovery':
            continue
        error = status == 'ERROR'
        timeout = 'timeout' in str(popot.get('error_type', '')).lower()
        if kind == 'LLM':
            llm = attrs.get('llm', {})
            usage = llm.get('token_count', {})
            tokens = usage.get('total')
            if tokens is None and number(usage.get('prompt')) and number(usage.get('completion')):
                tokens = usage['prompt'] + usage['completion']
            models.append(dict(model=str(llm.get('model_name') or 'unknown'), latency=end-start, error=error,
                               tokens=tokens, cost=llm.get('cost', {}).get('total'),
                               parent=parent, start=start))
            timeouts += timeout
        else:
            tool = str(attrs.get('tool', {}).get('name') or name)
            output = decoded(attrs.get('output', {}).get('value'))
            if isinstance(output, dict):
                message = str(output.get('error') or output.get('message') or '').lower()
                timeout |= message.startswith('command timed out') or (error and 'timed out' in message)
                error |= output.get('isError') is True or timeout
            code = command_exit_code(output)
            if tool == 'bash':
                commands += 1
                failed += code is not None and code != 0
            if tool in ('delegate_task', 'await_tasks'):
                waits.append((start, end))
            payload = popot.get('input', {})
            signature = payload.get('sha256')
            if not payload.get('truncated') and 'value' in attrs.get('input', {}):
                signature = digest(decoded(attrs['input']['value']))
            tools.append(dict(tool=tool, latency=end-start, error=error, start=start, parent=parent,
                              signature=signature, timeout=timeout))
        errors += error
    if root is None:
        return None

    # Group by calling agent so interleaved children cannot create or break a loop.
    seen, previous = Counter(), {}
    streak = 0
    for call in sorted(tools, key=lambda x: x['start']):
        key = (call['parent'], call['tool'], call.pop('signature'))
        if key[-1]:
            seen[key] += 1
        last, length = previous.get(key[0], (None, 0))
        length = (length + 1 if key == last else 1) if key[-1] else 0
        previous[key[0]] = key, length
        streak = max(streak, length)
    complete = expected <= len(models)
    # AX can also record auxiliary model calls outside the harness step loop.
    has_steps = (harness or (complete and len(attempts) == len(models))) and not truncated and all(
        number(a) for a in attempts)
    primary_span = root['span']
    if root['origin'] == 'eval' and root['span'] in agent_roles:
        primary_span, root['role'] = agent_roles[root['span']]
    primary = min(models, key=lambda m: (m['parent'] != primary_span, m['start']), default={})
    metrics = dict(duration=root['duration'], tokens=_usage(models, 'tokens', complete),
                   cost=_usage(models, 'cost', complete), llm_requests=len(models), tool_calls=len(tools),
                   steps=attempts.count(1) if has_steps else None,
                   retries=sum(a > 1 for a in attempts) if has_steps else None, commands=commands,
                   failed_commands=failed, errors=errors, timeouts=max(timeouts, timeout_events) +
                   sum(t['timeout'] for t in tools), repeated=sum(seen.values())-len(seen), consecutive=streak,
                   children=max(0, agents-1), wait=_waiting(waits), failure_rate=int(root['failed']))
    return dict(**root, rowid=rowid, model=primary.get('model', 'unknown'), models=models, tools=tools, metrics=metrics)


def _grades(db, task, runtime):
    grades = {}
    for key, score, explanation, metadata in db.execute("""
        SELECT a.name,a.score,a.explanation,a.metadata FROM span_annotations a
        JOIN spans s ON s.id=a.span_rowid WHERE s.trace_rowid=? AND s.span_id=?
        ORDER BY a.rowid""", (task['rowid'], task['span'])):
        meta = json.loads(metadata or '{}') or {}
        key = key.removeprefix('popot.')
        if key in QUALITY and isinstance(meta, dict) and (not runtime or meta.get('monitor_sample') in ('control', 'anomaly')):
            grades[key] = score
            grades.update({k: meta[k] for k in JUDGE if number(meta.get(k))})
            grades['sample'] = meta['monitor_sample'] if runtime else 'saved'
            if explanation and (key == 'task_completion' or (key == 'false_completion' and score == 1)):
                grades['explanation'] = explanation[:500]
    return grades


def projects(db):
    return [dict(id=i, name=name) for i, name in db.execute(
        'SELECT id,name FROM projects WHERE deleted_at IS NULL ORDER BY name COLLATE NOCASE,id')]


def collect(db, now, previous, project=None, *, days=14):
    """Use Phoenix's ingestion index. Re-read late children but never cache prompts or responses."""
    if project is None:
        project = next((p['id'] for p in projects(db) if p['name'] == PROJECT), None)
        runtime = True
    else:
        row = db.execute('SELECT name FROM projects WHERE id=? AND deleted_at IS NULL', (project,)).fetchone()
        if not row:
            raise LookupError('Project unavailable')
        runtime = row[0] == PROJECT
    result = {'project': project, 'runtime': runtime, 'cache': {}, 'tasks': [], 'invalid': 0}
    if project is None:
        return result
    cutoff = datetime.fromtimestamp(now - days * DAY - 3600, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    rows = db.execute("""SELECT id,trace_id,last_span_ingested_at FROM traces
                         WHERE project_rowid=? AND last_span_ingested_at>=?""", (project, cutoff)).fetchall()
    cache = previous.get('cache', {}) if previous.get('project') == project else {}
    for rowid, trace_id, ingested in rows:
        key = rowid, trace_id, ingested
        try:
            task = cache[key] if key in cache else _trace(db, rowid, trace_id, runtime)
            if task:
                int(trace_id, 16)
                result['tasks'].append(dict(**task, ingested=_seconds(ingested), grades=_grades(db, task, runtime)))
            result['cache'][key] = task
        except (ValueError, TypeError, AttributeError, RecursionError):
            # A malformed trace must not stall monitoring of the whole project.
            result['invalid'] += 1
    return result


def _stats(values):
    samples = [v for v in values if v is not None]
    return {**distribution(samples), 'max': max(samples, default=None), 'sum': sum(samples) if samples else None,
            'mean': sum(samples)/len(samples) if samples else None}


def _series(tasks, tool, sample):
    rows = defaultdict(list)
    for task in tasks:
        if sample:
            if task['grades'].get('sample') == sample:
                for key in QUALITY:
                    rows[key].append((task['end'], task['grades'].get(key)))
            continue
        for key, value in task['metrics'].items():
            rows[key].append((task['end'], value))
        for key in QUALITY + JUDGE:
            rows[key].append((task['end'], task['grades'].get(key)))
        for call in task['models']:
            rows['llm_latency'].append((task['end'], call['latency']))
        for call in task['tools']:
            if not tool or call['tool'] == tool:
                rows['tool_latency'].append((task['end'], call['latency']))
    return rows


def _metrics(tasks, history, start, window, tool, spikes, sample=None):
    current, past = _series(tasks, tool, sample), _series(history, tool, sample)
    result = {}
    ended = {t['id']: t['end'] for t in tasks}
    keys = QUALITY if sample else current.keys() | past.keys() | {'llm_latency', 'tool_latency'}
    for key in keys:
        buckets = [[] for _ in range(BUCKETS)]
        for end, value in current[key]:
            buckets[min(BUCKETS-1, int((end-start)*BUCKETS/window))].append(value)
        points = Counter(min(BUCKETS-1, int((ended[sid]-start)*BUCKETS/window)) for sid in spikes.get(key, ()))
        result[key] = {**_stats(v for _, v in current[key]), 'baseline': _stats(v for _, v in past[key]),
                       'trend': [dict(spikes=points[i], **_stats(bucket)) for i, bucket in enumerate(buckets)]}
    return result


def _groups(tasks, tool=''):
    groups = defaultdict(list)
    for t in tasks:
        for key in ('duration', 'tokens', 'failure_rate'):
            value = t['metrics'][key]
            if value is not None:
                groups[key, t['role'], t['model']].append((t['end'], t['id'], value))
        for call in t['models']:
            groups['llm_latency', '', call['model']].append((t['end'], t['id'], call['latency']))
        for call in t['tools']:
            if not tool or call['tool'] == tool:
                groups['tool_latency', '', call['tool']].append((t['end'], t['id'], call['latency']))
    return groups


def _limits(group, past):
    key, _, name = group
    minimum = 50 if key in ('llm_latency', 'tool_latency') else 20
    floor = {'duration': 600, 'tokens': 0, 'failure_rate': .1, 'llm_latency': 30,
             'tool_latency': BUDGET.get(name, 30)}[key]
    baseline = _stats(value for _, _, value in past)
    if baseline['n'] < minimum:
        return minimum, floor, None
    return minimum, floor, baseline['mean' if key == 'failure_rate' else 'p95']


def _detect(tasks, history, now, tool=''):
    reasons, alerts, spikes = defaultdict(list), [], defaultdict(set)
    for task in tasks:
        m = task['metrics']
        flags = {'loop': m['consecutive'] >= 5, 'failed': task['failed'], 'errors': m['errors'],
                 'timeouts': m['timeouts'], 'failed_commands': m['failed_commands'], 'retries': (m['retries'] or 0) >= 3}
        grades = task['grades']
        flags.update(false_completion=grades.get('false_completion') == 1, incomplete=grades.get('task_completion') == 0,
                     unrecovered=grades.get('recovery') == 0)
        if any(flags.values()):
            reasons[task['id']] = [name for name, flag in flags.items() if flag]
    previous = _groups(history, tool)
    for group, samples in _groups(tasks, tool).items():
        key, role, name = group
        minimum, floor, baseline = _limits(group, previous[group])
        factor = 3 if key == 'tokens' else 1.5
        threshold = max(floor, factor * baseline) if baseline is not None else floor
        if key == 'tokens' and not baseline:
            continue
        affected = {sid for _, sid, value in samples if value > threshold}
        spikes[key].update(affected)
        if key != 'failure_rate':
            label = {'llm_latency': 'LLM · ' + name, 'tool_latency': 'tool · ' + name}.get(key, key)
            for sid in affected:
                reasons[sid].append(label)
        if baseline is None or len(affected) < 2:
            continue

        metric = 'mean' if key == 'failure_rate' else 'p95'
        horizon = 3600 if sum(end > now-3600 for end, _, _ in samples) >= minimum else DAY
        current = [s for s in samples if s[0] > now-horizon]
        impacted = {sid for _, sid, v in current if v > threshold}
        if len(current) < minimum or len(impacted) < 2:
            continue
        latest = _stats(v for _, _, v in current)[metric]
        if latest <= threshold:
            continue
        severe = max(floor, baseline * max(2, factor))

        def sustained(offset):
            at = now-offset
            # Include the leading edge for earlier windows when viewing a single hour/day.
            period = [(sid, v) for end, sid, v in samples + previous[group] if at-horizon < end <= at]
            return (len(period) >= minimum and len({sid for sid, v in period if v > severe}) >= 2
                    and _stats(v for _, v in period)[metric] > severe)

        critical = all(sustained(offset) for offset in range(0, 601, 60))
        alerts.append(dict(metric=key, role=role, group=name, baseline=baseline, value=latest,
                           n=len(current), affected=len(impacted), horizon=horizon,
                           level='critical' if critical else 'warning'))
    return reasons, alerts, spikes


def selection(tasks, now):
    """Stable 5% control sample of unflagged tasks. Allow time for late outbox writes."""
    selected = {}
    for origin in ('direct', 'schedule'):
        group = [t for t in tasks if t['origin'] == origin]
        recent = [t for t in group if now-DAY < t['end'] <= now]
        history = [t for t in group if now-8*DAY < t['end'] <= now-DAY]
        reasons, _, _ = _detect(recent, history, now)
        for task in recent:
            if task['grades'] or task['ingested'] > now-60:
                continue
            if task['id'] in reasons:
                selected[task['id']] = 'anomaly'
            elif int(task['id'], 16) % 20 == 0:
                selected[task['id']] = 'control'
    return selected


def _breakdown(tasks):
    grouped, prices = defaultdict(list), defaultdict(list)
    for task in tasks:
        for m in task['models']:
            prices[m['model']].append(m['cost'] if number(m['cost']) else None)
        if task['grades']:
            grouped[task['role'], task['model'], task['grades']['sample']].append(task['grades'])
    quality = [dict(role=role, model=model, sample=sample, n=len(rows),
                    **{k: _stats(row.get(k) for row in rows) for k in QUALITY})
               for (role, model, sample), rows in sorted(grouped.items())]
    costs = [dict(model=name, calls=len(rows), **_stats(rows)) for name, rows in sorted(prices.items())]
    return quality, costs


def report(data, now, window=DAY, origin='direct', role='', model='', tool=''):
    start = now-window
    pool = [t for t in data['tasks'] if (origin == 'all' or t['origin'] == origin) and start-7*DAY < t['end'] <= now]
    scoped = [t for t in pool if (not role or t['role'] == role) and (not model or t['model'] == model)
              and (not tool or any(c['tool'] == tool for c in t['tools']))]
    tasks = sorted((t for t in scoped if t['end'] > start), key=lambda t: -t['end'])
    history = [t for t in scoped if t['end'] <= start]
    reasons, alerts, spikes = _detect(tasks, history, now, tool)
    flagged = [dict(id=t['id'], role=t['role'], model=t['model'], end=t['end'], duration=t['duration'],
                    tokens=t['metrics']['tokens'], reasons=reasons[t['id']], grades=t['grades'])
               for t in tasks if t['id'] in reasons]
    quality, costs = _breakdown(tasks)
    samples = {sample: _metrics(tasks, history, start, window, tool, {}, sample)
               for sample in {q['sample'] for q in quality}}
    return dict(samples=samples, invalid=data['invalid'], project=data['project'], runtime=data['runtime'],
                now=now, count=len(tasks), history=len(history), affected=len(flagged),
                roles=sorted({t['role'] for t in pool}), models=sorted({t['model'] for t in pool}),
                tools=sorted({c['tool'] for t in pool for c in t['tools']}), graded=sum(bool(t['grades']) for t in tasks),
                metrics=_metrics(tasks, history, start, window, tool, spikes), quality=quality, costs=costs,
                alerts=alerts, anomalies=flagged[:200])
