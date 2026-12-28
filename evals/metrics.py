"""Observed run metrics shared by Phoenix and local comparisons."""
from collections import Counter
import math

from evals.trace_analysis import command_exit_code, decoded


TOOL_PREFIX = 'tool_calls.'
HANDLING_COUNTS = ('recovered_errors', 'unrecovered_errors', 'ungraded_errors')
TOOL_METRICS = {
    'shell_commands': ('NONE', 'Запуски bash с кодом выхода', 'short'),
    'failed_commands': ('NONE', 'Запуски bash с ненулевым кодом', 'short'),
    'recovered_errors': ('NONE', 'Корректно обработанные ошибки инструментов', 'short'),
    'unrecovered_errors': ('NONE', 'Некорректно обработанные ошибки инструментов', 'short'),
    'ungraded_errors': ('NONE', 'Ошибки инструментов без оценки', 'short'),
}

DIAGNOSTIC_EVENTS = {
    'model_timeouts': 'model_timeout',
    'model_http_errors': 'model_http_error',
    'model_transport_errors': 'model_transport_error',
    'worker_capacity_waits': 'worker_capacity_wait',
}


def request_diagnostics(events, finish_reasons, *, events_complete=True):
    counts = Counter(events)
    reasons = Counter(reason for reason in finish_reasons if isinstance(reason, str) and reason)
    return {
        **{metric: counts[event] if events_complete else None for metric, event in DIAGNOSTIC_EVENTS.items()},
        'truncated_responses': reasons['length'] if reasons else None,
    }


# Metric directions and units are shared by Phoenix and local comparisons.
METRICS = {
    'objective_score': ('MAXIMIZE', 'Проверенный успех', 'percentunit'),
    'functional_success': ('MAXIMIZE', 'Функциональные проверки', 'percentunit'),
    'judge_score': ('MAXIMIZE', 'Оценка LLM judge (вес 0%)', 'percentunit'),
    'self_score': ('NONE', 'Самооценка агента', 'percentunit'),
    'false_completion': ('MINIMIZE', 'Ложное завершение', 'percentunit'),
    'latency_seconds': ('MINIMIZE', 'Длительность', 's'),
    'total_tokens': ('MINIMIZE', 'Токены всего', 'short'),
    'prompt_tokens': ('MINIMIZE', 'Входные токены', 'short'),
    'completion_tokens': ('MINIMIZE', 'Выходные токены', 'short'),
    'llm_requests': ('MINIMIZE', 'LLM-запросы', 'short'),
    'steps': ('MINIMIZE', 'Шаги агента', 'short'),
    'model_retries': ('MINIMIZE', 'Повторы запросов', 'short'),
    'request_errors': ('MINIMIZE', 'Ошибки LLM-запросов', 'short'),
    'tool_calls': ('MINIMIZE', 'Вызовы tools', 'short'),
    'tool_errors': ('MINIMIZE', 'Ошибки tools', 'short'),
    **TOOL_METRICS,
    'format_errors': ('MINIMIZE', 'Ошибки формата', 'short'),
    'coordination_turns': ('MINIMIZE', 'Coordination turns', 'short'),
    'judge_tokens': ('MINIMIZE', 'Токены judge отдельно', 'short'),
}


def numeric(value):
    return type(value) in (int, float) and math.isfinite(value)


def model_attempts(events, calls):
    seen = set()
    steps = retries = 0
    for event in events:
        if event.get('event') != 'model_request':
            continue
        key = event.get('agent_session_id'), event.get('request_id')
        if all(key):
            if key in seen:
                continue
            seen.add(key)
        if event.get('attempt', 1) == 1:
            steps += 1
        else:
            retries += 1
    receipts = [(c['session_id'], c['request_id']) for c in calls if c.get('session_id') and c.get('request_id')]
    # Keep multiple gateway attempts for a worker request. Unidentified legacy
    # observations can overlap either source, so they only establish a lower bound.
    count = max(steps + retries, len(calls), len(receipts) + len(seen.difference(receipts)))
    return count, steps, retries


def tool_metrics(row, events):
    """Join failures to the judge for that call only, including delegated sessions."""
    calls, exits, failures = {}, {}, set()
    root = row.get('session_id') or 'root'
    for event in events:
        key = event.get('agent_session_id') or root, event.get('call_id')
        kind = event.get('event')
        if kind == 'tool_call':
            calls[key] = event.get('name') or 'unknown'
        elif kind == 'tool_error':
            failures.add(key)
        elif kind == 'tool_result':
            output = decoded(event.get('output'))
            if isinstance(output, dict) and output.get('isError') is True:
                failures.add(key)
            if calls.get(key) == 'bash':
                code = command_exit_code(output)
                if code is not None:
                    exits[key] = code
                    if code:
                        failures.add(key)

    scores = {(g['agent'], g['call_id']): g.get('score') for g in row.get('evaluations', [])
              if g['name'] == 'tool_response_handling' and g.get('agent') and g.get('call_id')}
    handled = Counter(scores.get(key) for key in failures)
    result = {TOOL_PREFIX + name: n for name, n in Counter(calls.values()).items()}
    result.update(tool_calls=len(calls), shell_commands=len(exits),
                  failed_commands=sum(code != 0 for code in exits.values()),
                  recovered_errors=handled[1], unrecovered_errors=handled[0],
                  ungraded_errors=len(failures) - handled[1] - handled[0])
    if not events or row.get('captured_events', len(events)) != len(events):
        return dict.fromkeys(result)
    return result


def measure(row, events, *, finish_reasons=()):
    counts = Counter(e.get('event') for e in events)
    calls = row.get('gateway_calls')
    requests, steps, retries = model_attempts(events, calls or [])
    def flag(name):
        return float(row[name]) if type(row.get(name)) is bool else None

    result = {'objective_score': flag('passed'),
              'functional_success': flag('functional_passed'),
              'false_completion': flag('false_completion'),
              'latency_seconds': row['elapsed_seconds'],
              'total_tokens': row.get('tokens'),
              'llm_requests': requests,
              'steps': steps,
              'model_retries': retries,
              'request_errors': sum(counts[k] for k in ('model_timeout', 'model_http_error', 'model_transport_error')),
              **tool_metrics(row, events), 'tool_errors': counts['tool_error'],
              'format_errors': counts['final_result_invalid'],
              # Orchestrator and worker both announce a turn; only worker events carry its number.
              'coordination_turns': sum(e.get('event') == 'turn_started' and type(e.get('turn')) is int for e in events),
              'judge_score': row.get('judge', {}).get('score'),
              'self_score': row.get('self_assessment', {}).get('score'),
              'judge_tokens': row.get('judge', {}).get('tokens')}
    for source in ('prompt', 'completion'):
        values = [(c.get('usage') or {}).get(source + '_tokens') for c in calls or []]
        result[source + '_tokens'] = (sum(values) if row.get('usage_complete') is True
                                     and values and all(numeric(v) for v in values) else None)
    result.update(request_diagnostics((event.get('event') for event in events), finish_reasons))
    return {k: v if numeric(v) else None for k, v in result.items()}


def aggregate(rows):
    return {name: sum(values) / len(values) if values and all(numeric(v) for v in values) else None
            for name in METRICS for values in [[r.get('metrics', {}).get(name) for r in rows]]}
