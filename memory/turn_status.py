"""Read-only projection of Cognee lifecycle evidence and AX task continuations."""
from contextlib import closing
from datetime import datetime, timezone
import json
import re
import sqlite3

WAITING = {'publication_approval_required': 'waiting approval', 'user_input_required': 'waiting user'}
WINDOW = {'24h': '-1 day', '7d': '-7 days', '30d': '-30 days', 'all': None}


def _records(directory, user, window):
    # The pinned local Cognee storage uses UUID hex in SQLAlchemy and dashed UUIDs in cache.
    with closing(sqlite3.connect((directory / 'cognee_db').as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('ATTACH DATABASE ? AS traces', ((directory / 'cache.db').as_uri() + '?mode=ro',))
        rows = db.execute("""
            SELECT s.session_id, s.started_at, k.value,
                   json_extract(t.payload, '$.origin_function'),
                   json_extract(t.payload, '$.method_return_value.outcome'),
                   json_extract(t.payload, '$.method_return_value.reason'),
                   json_extract(t.payload, '$.method_return_value.memory_status')
            FROM session_records s LEFT JOIN traces.cache_kv k
              ON k.key = 'popot-result:' || ? || ':' || s.session_id
              AND (k.expires_at IS NULL OR k.expires_at > datetime('now')) AND json_valid(k.value)
            LEFT JOIN traces.cache_trace_entries t ON t.seq = (
                SELECT seq FROM traces.cache_trace_entries
                WHERE user_id = ? AND session_id = s.session_id
                  AND (expires_at IS NULL OR expires_at > datetime('now'))
                  AND json_valid(payload)
                  AND (json_extract(payload, '$.origin_function') GLOB 'popot.*.completed'
                    OR (s.status = 'running' AND json_extract(payload, '$.origin_function') GLOB 'popot.*.running')
                    OR json_extract(payload, '$.origin_function') GLOB 'popot.*.failed')
                ORDER BY seq DESC LIMIT 1)
            WHERE s.user_id = ? AND s.status IN ('completed','failed','running')
              AND (? IS NULL OR s.last_activity_at >= datetime('now', ?))
            ORDER BY s.started_at DESC
        """, (str(user), str(user), user.hex, window, window))
        records = []
        for sid, start, cached, origin, outcome, reason, memory in rows:
            if not start or not re.fullmatch('popot-[a-f0-9]{16}-[a-f0-9]{16}', sid):
                continue
            data = json.loads(cached) if cached else {}
            if origin:
                data.update(role=origin.split('.')[1], outcome=outcome, reason=reason,
                            memory_error=memory == 'degraded')
            at = datetime.fromisoformat(start).replace(tzinfo=timezone.utc).timestamp()
            records.append((sid, at, data))
        return records


def _tasks(records, request):
    for offset in range(0, len(records), 500):
        batch = records[offset:offset + 500]
        turns = [[sid.split('-')[1], at, data.get('reason') == 'publication_approval_required']
                 for sid, at, data in batch]
        try:
            code, rows = request({'worker': 'turns', 'at': turns})
        except (OSError, ValueError, KeyError):
            return
        if code != 200 or not isinstance(rows, list) or len(rows) != len(batch):
            return
        yield from rows


def _issues(data):
    issues = []
    if data.get('memory_error'):
        issues.append('memory')
    if data.get('tool_error'):
        issues.append('tools')
    reason = data.get('reason') or ''
    if reason.startswith(('model_', 'provider_')):
        issues.append('model')
    elif reason.startswith(('network_', 'worker_', 'sandbox_')):
        issues.append('infrastructure')
    elif reason in ('non_retryable_tool_input', 'output_read_loop', 'artifact_export_failed'):
        if 'tools' not in issues:
            issues.append('tools')
    return issues


def _resolve_status(outcome, reason, task, key, at, successes):
    status = WAITING.get(reason, outcome) if outcome in ('blocked', 'partial') else outcome
    if status == 'completed' and key[1]:
        successes.setdefault(key, at)
    elif status == 'waiting approval':
        if task.get('confirmed'):
            status = 'recovered'
    elif (outcome != 'running' and reason not in ('child_pending', 'work_budget_exhausted')
          and successes.get(key, 0) > at):
        status = 'recovered'
    return status


def _has_turn_status(outcome, reason, task):
    if not isinstance(reason, str):
        return False
    if outcome == 'running':
        # Let Cognee retain its effective status (including abandoned) for stale records.
        return task.get('task') == 'running'
    return outcome in ('completed', 'failed', 'blocked', 'partial')


def summary(directory, user, period, request):
    records = _records(directory, user, WINDOW[period])
    tasks = _tasks(records, request)
    turns = {}
    successes = {}
    groups = {}
    unlinked = 0
    for sid, at, data in records:
        task = next(tasks, None) or {}
        outcome, reason = data.get('outcome'), data.get('reason')
        key = (sid.split('-')[1], task.get('scope'))
        if key[1] and task.get('task'):
            group = groups.setdefault(key[1], {'id': key[1], 'status': task['task'], 'turns': []})
            group['turns'].append({'id': sid, 'at': at, 'role': data.get('role')})
        else:
            unlinked += 1
        # A run can still be resolved by time after its per-turn evidence expired.
        if not _has_turn_status(outcome, reason, task):
            continue
        status = _resolve_status(outcome, reason, task, key, at, successes)
        turns[sid] = {'status': status}
        if issues := _issues(data):
            turns[sid]['issues'] = issues
        if task.get('task'):
            turns[sid]['task'] = task['task']
    return {'turns': turns, 'tasks': list(groups.values()), 'unlinked': unlinked,
            'completed': sum(t['status'] == 'completed' for t in turns.values()),
            'failed': sum(t['status'] == 'failed' for t in turns.values())}
