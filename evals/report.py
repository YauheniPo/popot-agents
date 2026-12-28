"""Join owned gateway measurements to a baseline and render its observed results."""
import argparse
from collections import Counter
import json
import os
import secrets
from pathlib import Path
from statistics import median

from evals import exclusive, save
from evals.contracts import delegation_observation, evaluate, summarize
from evals.metrics import measure
from popot_agents.artifacts import validate_artifacts


def proxy_receipts(directory):
    path = directory / 'model-spans.jsonl'
    if not path.exists():
        return []
    calls = []
    with path.open() as capture:
        for line in capture:
            span = json.loads(line)
            attrs = span['attributes']
            sid, rid = attrs.get('popot.agent_session_id'), attrs.get('popot.request_id')
            if not sid or not rid:
                continue
            requested = attrs.get('popot.requested_model', '')
            usage = {field + '_tokens': attrs['llm.token_count.' + field]
                     for field in ('prompt', 'completion', 'total')
                     if type(attrs.get('llm.token_count.' + field)) is int
                     and attrs['llm.token_count.' + field] >= 0}
            tokens = usage.get('total_tokens')
            if tokens is None and {'prompt_tokens', 'completion_tokens'} <= usage.keys():
                tokens = usage['prompt_tokens'] + usage['completion_tokens']
            status = attrs.get('http.response.status_code', 502)
            calls.append({'id': span['context']['span_id'], 'session_id': sid, 'request_id': rid,
                          'requested_model': requested, 'provider': requested.partition('/')[0],
                          'model': attrs.get('llm.model_name') if status < 400 else None,
                          'started_at': span['start_time'], 'status': status,
                          'error': status >= 400, 'tokens': tokens, 'usage': usage, 'source': 'proxy',
                          'cost_usd': attrs.get('llm.cost.total'), 'finish_reason': attrs.get('llm.finish_reason')})
    return calls


def merge_receipts(gateway, proxy):
    # A gateway can make multiple billed attempts for one worker request.
    # Keep those receipts; proxy usage is a fallback, never an added charge.
    merged, requests, seen = [], {}, set()
    for index, call in enumerate(gateway):
        key = (call.get('session_id'), call.get('request_id'))
        receipt = (*key, call.get('id', index))
        if receipt not in seen:
            seen.add(receipt)
            merged.append(dict(call))
            requests.setdefault(key, []).append(merged[-1])
    for call in proxy:
        key = (call.get('session_id'), call.get('request_id'))
        matches = requests.get(key, [])
        if not matches:
            merged.append(dict(call))
            requests[key] = [merged[-1]]
        elif len(matches) == 1:
            existing = matches[0]
            if existing.get('tokens') is None:
                existing['tokens'] = call.get('tokens')
            if existing.get('cost_usd') is None:
                existing['cost_usd'] = call.get('cost_usd')
            existing['usage'] = {**(call.get('usage') or {}), **(existing.get('usage') or {})}
    return merged


def enrich(report, calls, directory, config, *, judge=None):
    proxy = proxy_receipts(directory)
    versions = {case['id']: case.get('contract_version', 1) for case in config.get('cases', [])}

    # Older captures stored evaluator failures in the scored results.
    measured = []
    for row in report['results']:
        if row.get('result', {}).get('runner_error'):
            report.setdefault('incomplete', []).append(row)
            continue
        measured.append(row)
        if judge and 'evaluations' in row:
            continue
        if row['case_id'] == 'delegation' and ('checks' not in row or not config.get('cases')):
            result = row['result']
            row['observed'].update(delegation_observation(result.get('saved_chat', {}).get('work', {}),
                                                         row['session_id'], result.get('answer')))
            delivered = False
            for child in row['observed']['child_ids']:
                if 'child_artifacts' in row['observed']:
                    artifacts = validate_artifacts(row['observed']['child_artifacts'].get(child, []))
                else:
                    # Historical captures kept the evidence in the durable child session.
                    path = directory / 'sessions' / (child + '.json')
                    if not path.exists():
                        delivered = row['observed'].get('child_artifact')
                        break
                    saved = json.loads(path.read_text())
                    meta = saved.get('roleConfig', {}).get('_ax_delegation', {})
                    if meta.get('parent_session_id') != row['session_id']:
                        continue
                    artifacts = validate_artifacts(meta.get('outcome', {}).get('artifacts', []))
                delivered |= any(a.get('name') == 'handoff.txt' and a.get('content') == 'CHILD_HANDOFF_OK\n' for a in artifacts)
            row['observed']['child_artifact'] = delivered
        trace = directory / row['trace_file']
        events = [json.loads(x) for x in trace.read_text().splitlines()] if trace.exists() else []
        sessions = {row['session_id'], *(e.get('agent_session_id') for e in events)}
        route_responses = [c for c in proxy if c['session_id'] in sessions]
        own = merge_receipts([c for c in calls if c.get('root_session_id') == row['session_id']],
                             [{**c, 'root_session_id': row['session_id']} for c in route_responses])
        row['gateway_calls'] = own
        row['event_counts'] = dict(Counter(e.get('event') for e in events))
        counts = row['event_counts']
        row['tokens_known'] = sum(c['tokens'] for c in own if c['tokens'] is not None)
        row['usage_complete'] = (bool(own) and all(c['tokens'] is not None for c in own)
                                 and len(own) == counts.get('model_request', 0) == counts.get('model_response', 0)
                                 and not any(counts.get(k) for k in ('model_http_error', 'model_timeout', 'model_transport_error')))
        requests = [e for e in events if e.get('event') == 'model_request']
        requests_matched = len(own) == len(requests)
        if requests and all(e.get('request_id') for e in requests):
            expected = {(e.get('agent_session_id'), e['request_id']) for e in requests}
            captured = {(c.get('session_id'), c.get('request_id')) for c in own}
            requests_matched = expected == captured
            row['usage_complete'] = bool(own) and expected <= captured and all(c['tokens'] is not None for c in own)
            row['usage_audit'] = {'method': 'request_id', 'expected_requests': len(expected),
                                 'captured_requests': len(captured), 'missing_requests': len(expected - captured),
                                 'extra_requests': len(captured - expected),
                                 'unknown_usage_requests': sum(c['tokens'] is None for c in own)}
        row['tokens'] = row['tokens_known'] if row['usage_complete'] else None
        model = config['primary_model']
        provider, _, short_model = model.partition('/')
        row['model_pin_verified'] = bool(own) and requests_matched and all(
            c.get('requested_model') == model and c.get('provider') == provider and
            (c.get('model') == short_model or c.get('error')) for c in own)
        if judge:
            from evals.evaluation import objective
            case = next(c for c in config['cases'] if c['id'] == row['case_id'])
            objective(row, case, events, code=judge.config.get('objective'))
            grade_trial(directory, config, judge, row, case, events)
        elif 'checks' not in row or not config.get('cases'):
            row.update(evaluate(row['case_id'], row['outcome'], events, row['observed'],
                                contract_version=versions.get(row['case_id'], 1)))
        row['metrics'] = measure(row, events, finish_reasons=(c['finish_reason'] for c in route_responses))
        save(directory / (Path(row['trace_file']).stem + '.json'), row)
        if judge:
            save(directory / 'report.json', report)
    report['results'] = measured
    report['summary'] = summarize(measured)
    report['summary']['model_pin_verified'] = all(r['model_pin_verified'] for r in measured) if measured else None
    report['summary']['gateway_calls'] = len(calls)
    report['summary']['observed_models'] = dict(Counter(
        c.get('model') for row in report['results'] for c in row['gateway_calls']))
    return report


def grade_trial(directory, config, judge, row, case, events):
    from evals.evaluation import evaluate_trial
    from evals.phoenix import build_spans, model_records

    sessions = {row.get('session_id'), *(e.get('agent_session_id') for e in events)}
    records = build_spans(row, events, config['trace_namespace'], config=config,
                          model_records=model_records(directory / 'model-spans.jsonl', sessions))
    evaluate_trial(judge, row, case, records)


def prepare(directory, config, api, *, route=None, evaluator=None, objective=None):
    from evals.judges import configuration, PhoenixJudge
    from evals.scoring import settings
    from evals.trace_analysis import digest

    if 'trace_namespace' not in config:
        frozen = Path(__file__).with_name('judging') / 'selection.json'
        if (directory / 'selection.json').exists():
            frozen = directory / 'selection.json'
        defaults = settings()['judge']
        dataset_id = config.get('phoenix_dataset', {}).get('dataset_id')
        selected = (json.loads(frozen.read_text()) if frozen.exists() and not route else
                    configuration(api, route or defaults['model'], evaluator or defaults['evaluator'],
                                  dataset_id=dataset_id, objective=objective))
        if dataset_id and selected['evaluator'].get('dataset_id') != dataset_id:
            raise ValueError('The frozen evaluators belong to another dataset')
        if selected.get('objective'):
            config['objective_fingerprint'] = digest(selected['objective'])
        config.update(scoring={'judge': selected}, judge_fingerprint=digest(selected),
                      trace_namespace=secrets.token_hex(16))
        if 'evaluation' in config:
            config['evaluation']['evaluator_sha256'] = selected['code_sha256']
            config['experiment_name'] += '-' + config['judge_fingerprint'][:12]
        save(directory / 'config.json', config)
    return PhoenixJudge(api, config['scoring']['judge'])


def render(report, config):
    def ratio(rows, key):
        if any(row[key] is None for row in rows):
            return 'unknown'
        return f"{sum(row[key] is True for row in rows)}/{len(rows)}"

    summary = {k: v if v is not None else 'unknown' for k, v in report['summary'].items()}
    memory_enabled = config.get('memory_mode', 'enabled') != 'disabled'
    lines = ['# Baseline воркера AX', '',
             f"Исходная ревизия: `{config['source_revision']}`.",
             f"Worker image: `{config['worker_image']}`.",
             f"Запрошен прямой маршрут модели: `{config['primary_model']}`. Сверка фактической модели приведена ниже.", '',
             'В локальных сценариях используются отдельный AX API, воркер указанной ревизии, ',
             'нативные инструменты ролей и локальный Git. Внешние MCP исключены; Harness² выключен.',
             ('Cognee включён; начальная память каждого запуска пуста.' if memory_enabled else
              'Cognee MCP и его credentials исключены из всех ролей, включая дочерние. Автоматические recall, capture и журнал Cognee отключены.'),
             'Рабочая конфигурация проекта не менялась.', '',
             f"Запусков: **{summary['runs']}**, прошли весь контракт: **{summary['passed']}**; ",
             f"прошли функциональные проверки: **{summary.get('functional_passed')}**; ",
             f"ложных завершений: **{summary['false_completions']}**.",
             f"Токены найденных LLM-вызовов{' (включая извлечение памяти)' if memory_enabled else ''}: **{summary['tokens_known']}**.",
             'Это нижняя граница: для неуспешных или незавершённых model requests usage может отсутствовать.',
             f"Проверка закреплённой модели по gateway: **{summary.get('model_pin_verified')}**.", '',
             '| Сценарий | Полный успех | Функционально | Медиана, с | Токены |',
             '|---|---:|---:|---:|---:|']
    for case_id in dict.fromkeys(r['case_id'] for r in report['results']):
        rows = [r for r in report['results'] if r['case_id'] == case_id]
        tokens = str(sum(r['tokens_known'] for r in rows))
        if not all(r['usage_complete'] for r in rows):
            tokens = '≥' + tokens
        lines.append(f"| {case_id} | {ratio(rows, 'passed')} | {ratio(rows, 'functional_passed')} | "
                     f"{median(r['elapsed_seconds'] for r in rows):.1f} | {tokens} |")
    lines += ['', '## Проваленные проверки и недостающие данные', '']
    for row in report['results']:
        if row['passed']:
            continue
        failed = ', '.join(k + (' (unknown)' if v is None else '') for k, v in row['checks'].items() if not v)
        lines.append(f"- `{row['case_id']}/{row['repetition']}`: {failed}; "
                     f"outcome `{row['outcome'].get('status')}`, reason `{row['outcome'].get('reason', '')}`; "
                     f"session `{row['session_id']}`.")
    lines += ['', '## Границы измерения', '',
              '- Небольшое число повторов — начальная точка сравнения, не статистическая оценка качества модели.',
              '- Время включает создание/допуск worker, инструменты, делегирование, сохранение и проверки оценщика.',
              '- Ожидаемые ошибки чтения включены в число tool_error; их нельзя считать регрессиями по одному счётчику.',
              '- Spans импортированы после выполнения. Их время — наблюдение оценщика; исходные JSONL сохранены.',
              '- Нет измерений переключения моделей, внешнего GitHub, настоящего падения процесса API и публикации PR.',
              '- Стоимость в Phoenix известна только при наличии цены каждого запроса и полном учёте токенов.', '']
    if report.get('measurement_note'):
        lines += ['## Сбор данных', '', report['measurement_note'], '',
                  'Оригинальные отчёты, конфигурации и версии runner сохранены в `provenance/`. ',
                  'Реальные неудачи агентов сохранены в 12 измерениях; переиграны только отсутствующие измерения.', '']
    return '\n'.join(lines)


def finalize(directory, gateway):
    config = json.loads((directory / 'config.json').read_text())
    report = json.loads((directory / 'report.json').read_text())
    if not report.get('finished_at'):
        raise ValueError('Only a finished capture can be evaluated')
    if config.get('evidence_version') and not report.get('evaluated_at'):
        from evals.runtime import API
        judge = prepare(directory, config, API('http://phoenix:6006', os.environ['PHOENIX_ADMIN_SECRET']))
        with judge.http:
            enrich(report, json.loads(gateway.read_text()), directory, config, judge=judge)
        from datetime import datetime, timezone
        report['evaluated_at'] = datetime.now(timezone.utc).isoformat()
    elif not config.get('evaluation') and not config.get('evidence_version'):
        enrich(report, json.loads(gateway.read_text()), directory, config)
    save(directory / 'report.json', report)
    (directory / 'summary.md').write_text(render(report, config))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('gateway', type=Path)
    args = parser.parse_args()
    with exclusive(args.directory / '.phoenix.lock'):
        finalize(args.directory, args.gateway)
