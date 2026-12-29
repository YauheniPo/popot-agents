"""Read-only projection of Cognee lifecycle evidence and AX task continuations."""
from contextlib import closing
from datetime import datetime, timezone
import re
import sqlite3

WAITING = {'publication_approval_required': 'waiting approval', 'user_input_required': 'waiting user'}
WINDOW = {'24h': '-1 day', '7d': '-7 days', '30d': '-30 days', 'all': None}


def _records(directory, user, window):
    # The pinned local Cognee storage uses UUID hex in SQLAlchemy and dashed UUIDs in cache.
    with closing(sqlite3.connect((directory / 'cognee_db').as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('ATTACH DATABASE ? AS traces', ((directory / 'cache.db').as_uri() + '?mode=ro',))
        rows = db.execute("""
            SELECT s.session_id, s.started_at,
                   json_extract(t.payload, '$.method_return_value.outcome'),
                   json_extract(t.payload, '$.method_return_value.reason')
            FROM session_records s JOIN traces.cache_trace_entries t ON t.seq = (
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
        """, (str(user), user.hex, window, window))
        return [(sid, datetime.fromisoformat(start).replace(tzinfo=timezone.utc).timestamp(), outcome, reason)
                for sid, start, outcome, reason in rows
                if start and re.fullmatch('popot-[a-f0-9]{16}-[a-f0-9]{16}', sid)
                and outcome in ('completed', 'failed', 'blocked', 'partial', 'running') and isinstance(reason, str)]


def _tasks(records, request):
    for offset in range(0, len(records), 500):
        batch = records[offset:offset + 500]
        turns = [[sid.split('-')[1], at, reason == 'publication_approval_required']
                 for sid, at, _, reason in batch]
        try:
            code, rows = request({'worker': 'turns', 'at': turns})
        except (OSError, ValueError, KeyError):
            return
        if code != 200 or not isinstance(rows, list) or len(rows) != len(batch):
            return
        yield from rows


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


def summary(directory, user, period, request):
    records = _records(directory, user, WINDOW[period])
    tasks = _tasks(records, request)
    turns = {}
    successes = {}
    for sid, at, outcome, reason in records:
        task = next(tasks, None) or {}
        key = (sid.split('-')[1], task.get('scope'))
        if outcome == 'running' and task.get('task') != 'running':
            # Let Cognee retain its effective status (including abandoned) for stale records.
            continue
        status = _resolve_status(outcome, reason, task, key, at, successes)
        turns[sid] = {'status': status}
        if task.get('task'):
            turns[sid]['task'] = task['task']
    return {'turns': turns, 'completed': sum(t['status'] == 'completed' for t in turns.values()),
            'failed': sum(t['status'] == 'failed' for t in turns.values())}
