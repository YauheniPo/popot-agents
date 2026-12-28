"""Capture Phoenix traces and explain recorded workflow evidence without replay.

A local judge grades historical workflows. Unknown quality, cost and incomplete usage
stay unknown. Functional checks require runner-owned evidence in the trace.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
from http.client import IncompleteRead
import json
import math
import os
from pathlib import Path
import re
import time
from urllib import error, parse, request

from evals import save
from popot_agents.workflow_config import INPUT_REASONS


VERSION = 'harness-traces-v2'
ATTRIBUTES = {
    'session.id', 'popot.root_session_id', 'popot.parent_session_id',
    'popot.agent_session_id', 'popot.role', 'popot.agent_profile',
    'popot.requested_model', 'popot.outcome', 'popot.incomplete',
    'popot.attribution_missing', 'popot.error_type', 'tool.name',
    'popot.skills.configured', 'popot.skills.loaded',
    'llm.model_name', 'http.response.status_code',
    'llm.token_count.prompt', 'llm.token_count.completion', 'llm.token_count.total',
    'popot.telemetry.version', 'popot.harness.events_chunk', 'popot.worker_image',
    'popot.harness.sha256', 'popot.skills.prompt_sha256',
    'popot.input.available', 'popot.output.available',
    'popot.input.truncated', 'popot.output.truncated',
    'popot.input.bytes', 'popot.output.bytes',
    'input.value', 'output.value', 'input.mime_type', 'output.mime_type',
    'llm.invocation_parameters', 'llm.finish_reason', 'popot.request_id',
    'popot.role.sha256', 'popot.harness.config', 'popot.evaluation',
    'baseline.case_id', 'baseline.passed', 'baseline.incomplete',
    'baseline.gateway_call_id', 'baseline.gateway_call_ids', 'baseline.gateway_attempts',
}
LIMITATIONS = [
    'completed — заявление агента; качество устанавливают только сохранённые объективные проверки, а не текст ответа.',
    'В снимке оператора входные сообщения LLM заменены хешем запроса. В локальном CLI сохраняются исходные payload. Отчёт не копирует содержимое запросов.',
    'V2 фиксирует параметры запроса, хеш harness и загруженных skills; полный source/role provenance заморожен в controlled eval config, а не во всех рабочих traces.',
    'Стоимость доступна только для запросов с ценой в ответе провайдера. TTFT и причины fallback могут отсутствовать.',
    'Legacy AGENT хранит последние 64 события; v2 выносит предыдущие блоки в CHAIN Harness events. Окно и потерянные при аварии события всё ещё ограничивают счётчики.',
    'Окно выбирает исходные spans; дополнительно загружается доступная история их root sessions/trace. Активные и потерянные при аварии spans могут отсутствовать.',
    'Отсутствующий parent/root в окне не доказывает потерю: он мог начаться вне окна или ещё выполняться.',
    'Разные рабочие задачи не образуют контролируемый A/B тест. Для сравнения качества нужен cases.json на одинаковой модели и бюджетах.',
]


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


MAX_RESPONSE_BYTES = 32 * 1024 * 1024


class RuntimeEvalError(ValueError):
    """Fixed diagnostics safe to report to the operator."""


class PhoenixPageTooLarge(RuntimeEvalError):
    """Retry a read with fewer records, keeping the same selection."""


class PhoenixConnectionError(RuntimeError):
    """The Phoenix connection failed before a full response arrived."""


class API:
    def __init__(self, endpoint, api_key, *, timeout_seconds=30):
        url = parse.urlsplit(endpoint)
        if (url.scheme not in {'http', 'https'} or not url.hostname or url.username
                or url.password or url.query or url.fragment or url.path not in {'', '/'}):
            raise ValueError('Phoenix endpoint must be an HTTP(S) origin without credentials')
        self.endpoint, self.api_key = endpoint.rstrip('/'), api_key
        self.timeout_seconds = timeout_seconds
        self.opener = request.build_opener(NoRedirect())

    def call(self, path, *, params=None, payload=None):
        url = self.endpoint + path + ('?' + parse.urlencode(params, doseq=True) if params else '')
        req = request.Request(url, data=json.dumps(payload).encode() if payload is not None else None,
                              headers={'Authorization': 'Bearer ' + self.api_key,
                                       'Content-Type': 'application/json'})
        try:
            with self.opener.open(req, timeout=self.timeout_seconds) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise PhoenixPageTooLarge('Phoenix response exceeds the runtime evaluation size limit')
                return json.loads(body)
        except error.HTTPError as exc:
            # Error bodies can echo request attributes or credentials.
            status = exc.code
            exc.close()
            raise RuntimeError(f'Phoenix HTTP {status}') from None
        except (error.URLError, ConnectionError, IncompleteRead):
            raise PhoenixConnectionError('Phoenix connection failed') from None


def sanitize_span(span):
    attributes = {k: v for k, v in span.get('attributes', {}).items()
                  if k in ATTRIBUTES or k.startswith(('popot.', 'baseline.', 'llm.'))}
    for side in ('input', 'output'):
        if side + '.value' in span.get('attributes', {}):
            attributes.setdefault('popot.' + side + '.available', True)
    metadata = span.get('attributes', {}).get('metadata', {})
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = {}
    if isinstance(metadata, dict):
        attributes['metadata'] = {k: v for k, v in metadata.items()
                                  if k in {'session_id', 'root_session_id', 'role'}}
    return {**{k: span.get(k) for k in ('context', 'name', 'span_kind', 'parent_id',
                                       'start_time', 'end_time', 'status_code')},
            'attributes': attributes,
            'events': [{'name': e['name'], **({'timestamp': e['timestamp']} if 'timestamp' in e else {}),
                        **({'attributes': {k: v for k, v in e.get('attributes', {}).items()
                            if k in {'popot.event.value', 'popot.event.truncated'}}}
                           if e.get('attributes') else {})} for e in span.get('events', [])]}


def evaluator_fingerprint():
    return hashlib.sha256(b'\0'.join(Path(__file__).with_name(name).read_bytes()
        for name in ('runtime.py', 'metrics.py', 'trace_analysis.py', 'rating_policy.py', 'rating-policy.json'))).hexdigest()


def project_id(api, project):
    value = api.call('/v1/projects/' + parse.quote(project, safe=''))['data']
    return value.get('id') if isinstance(value, dict) else None


def _pages(api, path, params, limit=32):
    cursors = set()
    while True:
        try:
            page = api.call(path, params={**params, 'limit': limit})
        except PhoenixPageTooLarge:
            if limit == 1:
                raise
            limit //= 2
            continue
        yield from page['data']
        cursor = page['next_cursor']
        if not cursor:
            return
        if cursor in cursors:
            raise RuntimeEvalError('Phoenix repeated pagination cursor')
        cursors.add(cursor)
        params = {**params, 'cursor': cursor}


def _session_span_ids(api, path, spans):
    # Phoenix indexes session identifiers. A JSON attribute filter scans the entire project.
    roots = sorted({s['attributes'].get('session.id') or s['attributes']['popot.root_session_id'] for s in spans.values()
                    if s['attributes'].get('popot.root_session_id')})
    for offset in range(0, len(roots), 50):
        params = {'session_identifier': roots[offset:offset + 50], 'include_spans': 'true'}
        for trace in _pages(api, path + '/traces', params):
            yield trace['trace_id'], {row['span_id'] for row in trace['spans']}


def fetch_spans(api, project, start=None, end=None, *, complete=False, selected_runs_only=False, trace_ids=None):
    path = '/v1/projects/' + parse.quote(project, safe='')
    if trace_ids is not None:
        return [sanitize_span(s) for offset in range(0, len(trace_ids), 100)
                for s in _pages(api, path + '/spans', {'trace_id': trace_ids[offset:offset + 100],
                                                       'sort': 'id', 'order': 'asc'})]
    params = {'start_time': start, 'end_time': end, 'sort': 'id', 'order': 'asc'}
    spans = {s['context']['span_id']: sanitize_span(s) for s in _pages(api, path + '/spans', params)}
    if complete:
        selected = set(spans)
        _complete_sessions(api, path, spans, start, end)
        if selected_runs_only:
            from evals.trace_analysis import workflow_groups
            return [s for rows in workflow_groups(spans.values()).values()
                    if any(s['context']['span_id'] in selected for s in rows) for s in rows]
    return list(spans.values())


def _complete_sessions(api, path, spans, start, end):
    traces = {s['context']['trace_id'] for s in spans.values()}
    missing = set()
    for trace_id, ids in _session_span_ids(api, path, spans):
        traces.discard(trace_id)
        missing.update(ids.difference(spans))
    ids = sorted(missing)
    for offset in range(0, len(ids), 100):
        batch = ids[offset:offset + 100]
        for row in _pages(api, path + '/spans', {'span_id': batch}):
            spans[row['context']['span_id']] = sanitize_span(row)
        if set(batch).difference(spans):
            raise RuntimeEvalError('Phoenix session changed during capture. Refresh the snapshot.')
    # Legacy traces may have no indexed session. Fetch only outside the original window.
    unindexed = sorted(traces)
    for offset in range(0, len(unindexed), 100):
        for bounds in ({'end_time': start}, {'start_time': end}):
            params = {'trace_id': unindexed[offset:offset + 100], **bounds}
            for row in _pages(api, path + '/spans', params):
                spans[row['context']['span_id']] = sanitize_span(row)


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Timezone required')
    return parsed.astimezone(timezone.utc)


def duration(span):
    try:
        seconds = (timestamp(span['end_time']) - timestamp(span['start_time'])).total_seconds()
        return seconds if seconds >= 0 else None
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def agent_id(span):
    attrs = span.get('attributes', {})
    metadata = attrs.get('metadata', {})
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = {}
    return attrs.get('popot.agent_session_id') or (metadata.get('session_id') if isinstance(metadata, dict) else None)


def valid_tokens(value):
    return type(value) is int and value >= 0


def _runtime_status(span):
    attrs = span.get('attributes', {})
    if (span['span_kind'] == 'AGENT' and attrs.get('popot.outcome') in ('partial', 'blocked')
            and attrs.get('popot.outcome_reason') in INPUT_REASONS
            and attrs.get('popot.execution_state') not in ('TASK_STATE_FAILED', 'failed')):
        return 'WAITING'
    return span['status_code']


def evaluate_span(span):
    attrs, kind = span.get('attributes', {}), span['span_kind']
    root = attrs.get('popot.root_session_id')
    scores = {'harness.session_link_ok': int(bool(root) and attrs.get('session.id') in (root, f'runtime:{root}')),
              'harness.agent_identity_present': int(bool(agent_id(span)))}
    status = _runtime_status(span)
    if status in {'OK', 'ERROR'}:
        scores['harness.runtime_ok'] = int(status == 'OK')
    elapsed = duration(span)
    if elapsed is not None:
        scores['harness.duration_seconds'] = elapsed
    if kind == 'LLM':
        usage = {k: attrs.get('llm.token_count.' + k) for k in ('prompt', 'completion', 'total')}
        scores['harness.usage_complete'] = int(all(valid_tokens(v) for v in usage.values()))
        scores['harness.model_identified'] = int(bool(attrs.get('llm.model_name')))
        for key, value in usage.items():
            if valid_tokens(value):
                scores['harness.tokens_' + key] = value
    elif kind == 'TOOL':
        scores['harness.tool_finished'] = int(attrs.get('popot.incomplete') is not True)
    elif kind == 'AGENT' and status != 'WAITING' and attrs.get('popot.outcome') in {'completed', 'failed', 'blocked', 'partial', 'interrupted'}:
        scores['harness.declared_completed'] = int(attrs['popot.outcome'] == 'completed')
    if kind in {'LLM', 'TOOL'} and attrs.get('popot.telemetry.version') == 'popot-telemetry-v2':
        for side in ('input', 'output'):
            scores['harness.' + side + '_captured'] = int(attrs.get('popot.' + side + '.available') is True)
            scores['harness.' + side + '_truncated'] = int(attrs.get('popot.' + side + '.truncated') is True)
    return scores


def distribution(values):
    values = sorted(v for v in values if v is not None)
    # Nearest-rank percentiles; sample count accompanies small-sample tails.
    return {'n': len(values), **{name: values[max(0, math.ceil(len(values) * p) - 1)] if values else None
                                for name, p in [('p50', .5), ('p95', .95), ('p99', .99)]}}


def metrics(spans):
    llm = [s for s in spans if s['span_kind'] == 'LLM']
    known = [s['attributes']['llm.token_count.total'] for s in llm
             if valid_tokens(s['attributes'].get('llm.token_count.total'))]
    statuses = Counter(_runtime_status(s) for s in spans)
    terminal = statuses['OK'] + statuses['ERROR']
    return {'spans': len(spans), 'statuses': dict(statuses),
            'runtime_error_rate': statuses['ERROR'] / terminal if terminal else None,
            'latency_seconds': distribution(duration(s) for s in spans),
            'llm_calls': len(llm), 'tokens_known': sum(known),
            'tokens': sum(known) if llm and len(known) == len(llm) else None,
            'llm_usage_coverage': sum(evaluate_span(s)['harness.usage_complete'] for s in llm) / len(llm) if llm else None}


def grouped(spans, key):
    groups = defaultdict(list)
    for span in spans:
        groups[key(span) or 'unknown'].append(span)
    return {name: metrics(rows) for name, rows in sorted(groups.items())}


_WORKFLOW_METRICS = {
    'tool_errors': 'Ошибки инструментов', 'request_errors': 'Ошибки запросов модели',
    'failed_commands': 'Команды с ненулевым кодом', 'format_errors': 'Ошибки формата',
    'repeated_tool_inputs': 'Повторные вызовы с теми же аргументами', 'model_retries': 'Повторы запросов модели',
    'model_timeouts': 'Таймауты модели', 'model_http_errors': 'HTTP-ошибки модели',
    'model_transport_errors': 'Сетевые ошибки модели', 'truncated_responses': 'Обрезанные ответы',
    'worker_capacity_waits': 'Ожидания свободного worker',
}
_RANKED_USAGE = {'tokens': 'Токены', 'cost_usd': 'Стоимость, USD', 'latency_seconds': 'Длительность, с'}
_WORKFLOW_FLAGS = {
    'false_completion': 'Ложное завершение', 'failed_checks': 'Проверка результата не пройдена',
    'failed': 'Сбой', 'blocked': 'Заблокированы', 'partial': 'Частичный результат',
    'incomplete': 'Неполная телеметрия',
}


def workflow_rankings(workflows):
    """Rank observed workflows across the full snapshot, including session history."""
    values = defaultdict(list)
    for row in workflows:
        usage = row['usage']
        if usage['requests']:
            if not usage['unknown_token_requests']:
                values['tokens'].append((row['id'], usage['tokens_known']))
            if not usage['unpriced_requests']:
                values['cost_usd'].append((row['id'], usage['cost_usd_known']))
        seconds = row['metrics']['latency_seconds']
        if seconds is not None:
            values['latency_seconds'].append((row['id'], seconds))
        signals = {key: row['metrics'].get(key) for key in _WORKFLOW_METRICS}
        signals.update(
            tool_result_error=sum(f['kind'] == 'tool_result_error' for f in row['findings']),
            failed_receipts=sum(f.get('status') == 'failed' for f in row['findings']),
            false_completion=int(row['false_completion'] is True),
            failed_checks=int(row['quality'] == 0),
            incomplete=int(not row['telemetry_complete']),
        )
        if row['outcome'] in ('blocked', 'failed', 'partial'):
            signals[row['outcome']] = 1
        for key, count in signals.items():
            if count:
                values[key].append((row['id'], count))
    rankings = {name: {'count': len(entries),
                       'top': [{'id': key, 'value': value} for key, value in
                               sorted(entries, key=lambda pair: (-pair[1], pair[0]))[:3]]}
                for name, entries in values.items()}
    failures = {row['id']: row['metrics'].get('tool_errors_by_name', {}) for row in workflows}
    for item in rankings.get('tool_errors', {}).get('top', []):
        counts = failures[item['id']]
        item['by_tool'] = dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:5])
    return rankings


def ranking_lines(summary):
    """Render bounded numbers and identifiers only. Never copy tool arguments or output."""
    rankings = summary['workflow_rankings']
    total, verified = int(summary['workflows']), int(summary['verified_workflows'])
    lines = [f'- С учётом истории сессий объективные проверки есть у {verified} из {total} workflow.']
    if window := summary.get('window'):
        lines.append(f"- В выбранном окне {int(window['llm_calls'])} вызовов модели, "
                     f"учтено {int(window['tokens_known'])} токенов.")
    labels = {**_RANKED_USAGE, **_WORKFLOW_FLAGS, **_WORKFLOW_METRICS,
              'tool_result_error': 'Ответы с isError', 'failed_receipts': 'Действия со статусом failed'}
    for key, label in labels.items():
        if key not in rankings:
            if key in _RANKED_USAGE:
                lines.append(f'- {label} — нет полных данных.')
            continue
        group = rankings[key]
        entries = []
        for item in group['top'][:3]:
            if not re.fullmatch('[a-f0-9]{16}', item['id']) or type(item['value']) not in (int, float):
                raise ValueError('Invalid workflow ranking entry')
            entry = f"`{item['id']}`"
            if key not in _WORKFLOW_FLAGS:
                entry += f" — {item['value']}"
            if key == 'tool_errors':
                tools = [f'`{name}` × {count}' for name, count in item.get('by_tool', {}).items()
                         if re.fullmatch('[a-zA-Z0-9_.-]{1,100}', name) and type(count) is int and count > 0]
                if tools:
                    entry += ' (' + ', '.join(tools[:5]) + ')'
            entries.append(entry)
        lines.append(f"- {label} ({int(group['count'])}/{total}) " + ', '.join(entries))
    return lines


def build_report(spans, provenance, *, baseline=None):
    from evals.trace_analysis import analyze

    analysis = analyze(spans, provenance, baseline=baseline)
    agents = [s for s in spans if s['span_kind'] == 'AGENT']
    ids = {s['context']['span_id'] for s in spans}
    sessions = defaultdict(list)
    for span in spans:
        sessions[span['attributes'].get('popot.root_session_id') or 'unknown'].append(span)
    session_rows = []
    for root, rows in sorted(sessions.items()):
        times = [s for s in rows if duration(s) is not None]
        session_rows.append({'root_session_id': root,
            'agent_sessions': sorted({agent_id(s) for s in rows if agent_id(s)}),
            'phoenix_sessions': sorted({s['attributes']['session.id'] for s in rows if s['attributes'].get('session.id')}),
            'root_agent_observed': any(s['span_kind'] == 'AGENT' and agent_id(s) == root for s in rows),
            'observed_wall_seconds': (max(timestamp(s['end_time']) for s in times) -
                                      min(timestamp(s['start_time']) for s in times)).total_seconds() if times else None,
            **metrics(rows)})
    audit = {'missing_agent_session_id': sum(not s['attributes'].get('popot.agent_session_id') for s in spans),
             'legacy_agent_identity': sum(not s['attributes'].get('popot.agent_session_id') and bool(agent_id(s)) for s in spans),
             'session_link_mismatch': sum(not evaluate_span(s)['harness.session_link_ok'] for s in spans),
             'parent_outside_snapshot': sum(bool(s.get('parent_id')) and s['parent_id'] not in ids for s in spans),
             'invalid_duration': sum(duration(s) is None for s in spans),
             'event_tail_at_limit': sum(len(s.get('events', [])) >= 64 and
                 s['attributes'].get('popot.telemetry.version') != 'popot-telemetry-v2' for s in agents),
             'harness_event_chunks': sum(s['attributes'].get('popot.harness.events_chunk') is True for s in spans),
             **{kind.lower() + '_' + side + '_missing': sum(
                 s['attributes'].get('popot.' + side + '.available') is not True
                 for s in spans if s['span_kind'] == kind) for kind in ('LLM', 'TOOL') for side in ('input', 'output')},
             'truncated_payloads': sum(s['attributes'].get('popot.' + side + '.truncated') is True
                 for s in spans for side in ('input', 'output')),
             'incomplete_tools': sum(s['attributes'].get('popot.incomplete') is True for s in spans if s['span_kind'] == 'TOOL')}
    known_quality = [r['quality'] for r in analysis['workflows'] if r['quality'] is not None]
    known_false = [r['false_completion'] for r in analysis['workflows'] if r['false_completion'] is not None]
    return {'evaluator_version': VERSION, 'provenance': provenance,
            'summary': {**metrics(spans), 'root_sessions': len(sessions),
                        'workflow_rankings': workflow_rankings(analysis['workflows']),
                        'declared_outcomes': dict(Counter(s['attributes'].get('popot.outcome', 'unknown') for s in agents)),
                        'retained_event_counts': dict(Counter(e['name'] for s in spans
                            if s['span_kind'] == 'AGENT' or s['attributes'].get('popot.harness.events_chunk') is True
                            for e in s.get('events', []))),
                        'functional_success_rate': sum(known_quality) / len(known_quality) if known_quality else None,
                        'false_completion_rate': sum(known_false) / len(known_false) if known_false else None,
                        'verified_workflows': len(known_quality), 'workflows': len(analysis['workflows']), 'cost': None},
            'trace_analysis': {k: v for k, v in analysis.items() if k not in {'workflows', 'cohorts', 'comparisons'}},
            **{k: analysis[k] for k in ('workflows', 'cohorts', 'comparisons')},
            'audit': audit, 'sessions': session_rows,
            'by_kind': grouped(spans, lambda s: s['span_kind']),
            'by_role': grouped(spans, lambda s: s['attributes'].get('popot.role')),
            'by_model': grouped([s for s in spans if s['span_kind'] == 'LLM'], lambda s: s['attributes'].get('llm.model_name')),
            'by_tool': grouped([s for s in spans if s['span_kind'] == 'TOOL'], lambda s: s['attributes'].get('tool.name') or s['name']),
            'limitations': LIMITATIONS}


def annotate(api, spans, report=None):
    annotations = [{'span_id': s['context']['span_id'], 'name': name, 'annotator_kind': 'CODE',
                    'identifier': VERSION, 'result': {'score': value, 'explanation': f'{name} = {value} on the recorded span.'},
                    'metadata': {'evaluator_version': VERSION, 'evidence_span_ids': [s['context']['span_id']], 'scope': 'runtime observation; not task correctness'}}
                   for s in spans for name, value in evaluate_span(s).items()]
    report = build_report(spans, {}) if report is None else report
    analysis = report['trace_analysis']
    for row in report['workflows']:
        usage = row['usage']
        complete = row['structural_complete'] and row['events_complete']
        costs_known = usage['requests'] and not usage['unpriced_requests'] and not usage['unknown_token_requests']
        observations = {k: row['metrics'][k] for k in ('latency_seconds', 'llm_requests', 'tool_calls', 'tool_errors')}
        observations['total_tokens'] = usage['tokens_known'] if usage['requests'] and not usage['unknown_token_requests'] else None
        observations['cost_usd'] = usage['cost_usd_known'] if costs_known else None
        values = {'quality': row['quality'], 'false_completion': row['false_completion'],
                  'score': row['score'], 'score_lower': row['lower'], 'score_upper': row['upper'],
                  'telemetry_complete': int(row['telemetry_complete'])}
        for span_id in row['root_span_ids']:
            for name, value in observations.items():
                result = ({'score': value, 'explanation': f'{name} = {value} across the recorded workflow and its children'}
                          if complete and value is not None else
                          {'label': 'unknown', 'explanation': f'Incomplete workflow or missing receipts for {name}'})
                annotations.append({'span_id': span_id, 'name': 'workflow.' + name, 'annotator_kind': 'CODE',
                    'identifier': VERSION, 'result': result, 'metadata': {'workflow_id': row['id'],
                    'evaluator_version': VERSION, 'evidence_span_ids': row['span_ids']}})
            for name, value in values.items():
                if value is None:
                    continue
                annotations.append({'span_id': span_id, 'name': 'workflow.' + name, 'annotator_kind': 'CODE',
                    'identifier': analysis['version'] + ':' + analysis['policy_sha256'][:12] + ':' +
                                  (analysis['reference_sha256'] or 'unanchored')[:12],
                    'result': {'score': float(value), 'explanation': ' '.join(row['explanation'])},
                    'metadata': {'policy': analysis['policy'], 'policy_sha256': analysis['policy_sha256'],
                                 'workflow_id': row['id'], 'evidence_span_ids': row['evidence_span_ids'] or [span_id],
                                 'reference_sha256': analysis['reference_sha256'],
                                 'scope': 'Recorded evidence; score range is not a statistical confidence interval'}})
        if row.get('evaluations'):
            annotations.extend(grade_annotations(row['evaluations'], report['provenance']['judge'], row['id']))
    return write_annotations(api, annotations)


def grade_annotations(grades, judge, workflow_id):
    for grade in grades:
        ids = grade['evidence_span_ids']
        if ids:
            yield {'span_id': ids[0], 'name': 'popot.' + grade['name'],
                   'annotator_kind': grade['kind'], 'identifier': judge['judge_fingerprint'],
                   'result': {k: grade[k] for k in ('label', 'score', 'explanation') if grade[k] is not None},
                   'metadata': {**judge, 'workflow_id': workflow_id, 'evidence_span_ids': ids,
                                **{k: grade[k] for k in ('role', 'agent', 'tool') if grade.get(k)}}}


def write_annotations(api, annotations, *, newly_exported=False):
    for offset in range(0, len(annotations), 200):
        batch = annotations[offset:offset + 200]
        # Phoenix accepts OTLP before the corresponding spans are visible to REST.
        for attempt in range(6):
            try:
                result = api.call('/v1/span_annotations', params={'sync': 'true'}, payload={'data': batch})
                break
            except RuntimeError as exc:
                if not newly_exported or str(exc) != 'Phoenix HTTP 404' or attempt == 5:
                    raise
                time.sleep(.25 * 2 ** attempt)
        if len(result.get('data', [])) != len(batch):
            raise ValueError('Phoenix did not confirm all annotations')
    return len(annotations)


def render(report):
    summary = report['summary']
    lines = ['# Runtime baseline перед заменой harness', '',
             f"Окно: `{report['provenance'].get('start_time')}` — `{report['provenance'].get('end_time')}` (UTC).", '']
    if window := summary.get('window'):
        lines += [f"За выбранный период **{window['spans']}** spans, **{window['llm_calls']}** вызовов LLM, "
                  f"учтено токенов **{window['tokens_known']}**.", '']
    lines += [f"С учётом истории **{summary['root_sessions']}** сессий — **{summary['spans']}** spans, "
             f"**{summary['llm_calls']}** вызовов LLM, учтено токенов **{summary['tokens_known']}**.", '',
             'Ошибки runtime и заявления completed не доказывают качество результата задачи.', '',
             '| Вид | Spans | ERROR | p50, с | p95, с | p99, с |',
             '|---|---:|---:|---:|---:|---:|']
    for name, row in report['by_kind'].items():
        latency = row['latency_seconds']
        lines.append(f"| {name} | {row['spans']} | {row['statuses'].get('ERROR', 0)} | "
                     f"{latency['p50']} | {latency['p95']} | {latency['p99']} |")
    if 'workflow_rankings' in summary:
        lines += ['', '## Лидеры по каждому показателю (до трёх workflow)', '', *ranking_lines(summary)]
    lines += ['', '## Разбор workflow по traces Phoenix', '',
              'Балл, доказательства и риски разделены. Неизвестные вклады сохраняют диапазон; это не статистический CI.', '',
              '| Workflow | Модели | Качество | Балл | Вывод | Evidence |',
              '|---|---|---:|---:|---|---|']
    for row in report['workflows']:
        lines.append(f'| `{row["id"]}` | {", ".join(row["models"])} | {row["quality"]} | '
                     f'{row["lower"]:.2f}–{row["upper"]:.2f} | {row["recommendation"]} | '
                     f'[Phoenix]({row["phoenix_url"]}) |')
        lines += ['', *['- ' + item for item in row['explanation']], '']
    if 'judge' in report['provenance']:
        lines += ['', '## Оценки Phoenix', '', 'Судья `' + report['provenance']['judge']['judge_model'] + '`', '']
        for row in report['workflows']:
            lines.append(f"### [Workflow {row['id']}]({row['phoenix_url']})")
            for grade in row['evaluations']:
                lines.append(f"- {grade['name']} · {grade['label']} · {grade['explanation']} "
                             f"({', '.join(grade['evidence_span_ids'])})")
    lines += ['', '## Расход по задачам и ролям', '',
              '| Workflow | Роль | Запросы | Известные токены | Без токенов | Известно, USD | Без цены |',
              '|---|---|---:|---:|---:|---:|---:|']
    for row in report['workflows']:
        usage = row.get('usage')
        if usage:
            for role, counts in [('Всего', usage), *sorted(usage['by_role'].items())]:
                cost = '—' if counts['unpriced_requests'] == counts['requests'] else f"{counts['cost_usd_known']:.6f}"
                lines.append(f"| {row['id']} | {role} | {counts['requests']} | {counts['tokens_known']} | "
                             f"{counts['unknown_token_requests']} | {cost} | "
                             f"{counts['unpriced_requests']} |")
    lines += ['', '## Полнота данных', '']
    lines += [f'- `{key}`: **{value}**.' for key, value in report['audit'].items()]
    lines += ['', '## Ограничения', '', *['- ' + item for item in report['limitations']], '']
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--endpoint', default='http://127.0.0.1:6006')
    parser.add_argument('--project', default='popot-runtime')
    parser.add_argument('--hours', type=float, default=12)
    parser.add_argument('--end', help='Timezone-aware ISO timestamp; defaults to now')
    parser.add_argument('--input', type=Path, help='Re-score a saved snapshot without fetching spans')
    parser.add_argument('--annotate', action='store_true', help='Write versioned annotations to Phoenix')
    judges = parser.add_mutually_exclusive_group()
    judges.add_argument('--judge', help='Explicit provider/model for this run. Online default is local Ollama')
    judges.add_argument('--no-judge', action='store_true', help='Only recorded observations')
    parser.add_argument('--evaluator', default='popot-workflow-v1', help='Phoenix LLM evaluator name')
    parser.add_argument('--baseline', type=Path, help='Saved runtime report.json for matched evidence comparisons')
    parser.add_argument('--api-key-env', default='PHOENIX_API_KEY')
    args = parser.parse_args()
    if not math.isfinite(args.hours) or args.hours <= 0:
        parser.error('--hours must be positive and finite')
    use_judge = not args.no_judge and (not args.input or bool(args.judge))
    worker = os.getenv('POPOT_PHOENIX_WORKER') == '1'
    if use_judge and not worker:
        from evals.worker import launch
        if args.endpoint not in {'http://127.0.0.1:6006', 'http://localhost:6006'}:
            parser.error('Use the local Phoenix worker for judged captures')
        arguments = ['--hours', str(args.hours), '--project', args.project, '--evaluator', args.evaluator]
        for flag, value in (('--judge', args.judge), ('--end', args.end)):
            if value:
                arguments += [flag, value]
        inputs = {}
        for flag, source in (('--input', args.input), ('--baseline', args.baseline)):
            if source:
                target = '/' + flag[2:] + '.json'
                inputs[source] = target
                arguments += [flag, target]
        if args.annotate:
            arguments.append('--annotate')
        launch('evals.runtime', args.output, arguments, inputs=inputs, api_key_env=args.api_key_env)
        return
    api = None
    if not args.input or args.annotate or use_judge:
        key = os.environ.get(args.api_key_env)
        if not key:
            parser.error(f'Set {args.api_key_env}; do not put tokens in command arguments')
        api = API(args.endpoint, key)
    if args.input:
        snapshot = json.loads(args.input.read_text())
        snapshot['spans'] = [sanitize_span(s) for s in snapshot['spans']]
    else:
        end = timestamp(args.end) if args.end else datetime.now(timezone.utc)
        start = end - timedelta(hours=args.hours)
        snapshot = {'provenance': {'endpoint': args.endpoint, 'project': args.project,
                                  'project_id': project_id(api, args.project),
                                  'start_time': start.isoformat(), 'end_time': end.isoformat(),
                                  'captured_at': datetime.now(timezone.utc).isoformat(),
                                  'evaluator_sha256': evaluator_fingerprint()},
                    'spans': fetch_spans(api, args.project, start.isoformat(), end.isoformat(), complete=True, selected_runs_only=True)}
    if not (worker and args.output == Path('/eval-run') and not any(args.output.iterdir())):
        args.output.mkdir(parents=True, mode=0o700, exist_ok=False)
    save(args.output / 'snapshot.json', snapshot)
    (args.output / 'snapshot.json').chmod(0o600)
    provenance = {**snapshot['provenance'],
                  'analysis_evaluator_sha256': evaluator_fingerprint(),
                  'snapshot_sha256': hashlib.sha256((args.output / 'snapshot.json').read_bytes()).hexdigest()}
    baseline = json.loads(args.baseline.read_text()) if args.baseline else None
    report = build_report(snapshot['spans'], provenance, baseline=baseline)
    if use_judge:
        from evals.evaluation import evaluate_workflows
        from evals.judges import PhoenixJudge, configuration
        judge = PhoenixJudge(api, configuration(api, args.judge, args.evaluator))
        with judge.http:
            evaluate_workflows(report, snapshot['spans'], judge)
    save(args.output / 'report.json', report)
    (args.output / 'summary.md').write_text(render(report))
    if args.annotate:
        count = annotate(api, snapshot['spans'], report)
        save(args.output / 'annotations.json', {'evaluator_version': VERSION, 'annotations': count,
                                               'snapshot_sha256': provenance['snapshot_sha256']})
    print(json.dumps({'output': str(args.output), 'spans': report['summary']['spans'], 'audit': report['audit']}))


if __name__ == '__main__':
    main()
