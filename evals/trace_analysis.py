"""Post-hoc evidence analysis of Phoenix workflows; no model or agent execution."""
from collections import Counter, defaultdict
import hashlib
import json
import math
import re
from statistics import NormalDist

from evals.rating_policy import policy


VERSION = 'phoenix-workflow-v1'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def decoded(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return value
    return value


def number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def attributes(span):
    return span.get('attributes', {})


def trace_id(span):
    return span['context'].get('trace_id') or 'unknown-' + span['context']['span_id']


def events(spans):
    for span in spans:
        for event in span.get('events', []):
            fields = event.get('attributes', {})
            data = decoded(fields.get('popot.event.value', '{}'))
            yield span, event.get('name'), data if isinstance(data, dict) else {}, fields


def bounds(values):
    low = sum(weight * (value if value is not None else 0) for weight, value in values)
    high = sum(weight * (value if value is not None else 1) for weight, value in values)
    return {'lower': 100 * low, 'upper': 100 * high,
            'score': 100 * low if abs(high - low) < 1e-9 else None}


def wilson(successes, trials, level=.95):
    if not trials:
        return None
    z = NormalDist().inv_cdf((1 + level) / 2)
    p, z2 = successes / trials, z * z
    center = (p + z2 / (2 * trials)) / (1 + z2 / trials)
    half = z * math.sqrt(p * (1 - p) / trials + z2 / (4 * trials * trials)) / (1 + z2 / trials)
    return {'lower': max(0., center - half), 'upper': min(1., center + half),
            'level': level, 'method': 'Wilson; repeated fixed task, not task-population coverage'}


def workflow_groups(spans):
    traces = defaultdict(list)
    for span in spans:
        traces[trace_id(span)].append(span)
    workflows = defaultdict(list)
    for trace, rows in sorted(traces.items()):
        roots = {attributes(s).get('popot.root_session_id') for s in rows} - {None, ''}
        runs = {data.get('run_id') for _, name, data, _ in events(rows)
                if name == 'harness_started' and isinstance(data.get('run_id'), str)} - {''}
        # An absent or conflicting run ID must not merge successive tasks in a session.
        key = (next(iter(roots)), next(iter(runs))) if len(roots) == len(runs) == 1 else ('trace', trace)
        workflows[key].extend(rows)
    return workflows


def _observations(spans):
    """Only runner-owned root checks establish objective task quality."""
    from evals.runtime import duration

    root_id = next((attributes(s).get('popot.root_session_id') for s in spans
                    if attributes(s).get('popot.root_session_id')), None)
    roots = [s for s in spans if root_id and s['span_kind'] == 'AGENT'
             and attributes(s).get('popot.agent_session_id') == root_id]
    roots.sort(key=lambda s: s.get('end_time') or '')
    declared = attributes(roots[-1]).get('popot.outcome') if roots else None
    if roots:
        payload = decoded(attributes(roots[-1]).get('output.value'))
        outcome = payload.get('outcome', {}) if isinstance(payload, dict) else {}
        outcome = outcome if isinstance(outcome, dict) else {}
    else:
        outcome = {}
    evidence, checks, quality, false = [], {}, None, None
    verifiers = [s for s in spans if s['span_kind'] == 'CHAIN' and not s.get('parent_id')
                 and attributes(s).get('baseline.case_id') and type(attributes(s).get('baseline.passed')) is bool]
    for verifier in verifiers:
        payload = decoded(attributes(verifier).get('output.value'))
        if (not isinstance(payload, dict) or type(payload.get('passed')) is not bool
                or payload['passed'] != attributes(verifier)['baseline.passed']
                or attributes(verifier).get('popot.output.truncated')):
            continue
        observed = payload.get('checks')
        if not isinstance(observed, dict) or not observed or not all(type(v) is bool for v in observed.values()):
            continue
        state = payload.get('outcome')
        if not isinstance(state, dict) or state.get('status') not in {'completed', 'blocked', 'partial', 'failed'}:
            continue
        checks.update(observed)
        outcome = state
        declared = state['status']
        false = declared == 'completed' and (not all(observed.values()) or bool(state.get('errors') or state.get('remaining_work')))
        quality = float(payload.get('passed') is True and attributes(verifier)['baseline.passed']
                        and all(observed.values()) and not false)
        evidence.append(verifier['context']['span_id'])
    if declared == 'completed' and (outcome.get('errors') or outcome.get('remaining_work')):
        quality, false = 0., True
        evidence.extend(s['context']['span_id'] for s in roots[-1:])
    ids = {s['context']['span_id'] for s in spans}
    structural = bool(roots or verifiers) and not any(
        (s.get('parent_id') and s['parent_id'] not in ids) or duration(s) is None
        or attributes(s).get('popot.incomplete') or attributes(s).get('baseline.incomplete') for s in spans)
    controls = list(events(spans))
    complete_events = structural and any(name == 'harness_started' for _, name, _, _ in controls) and not any(
        fields.get('popot.event.truncated') for _, _, _, fields in controls) and not any(
        len(s.get('events', [])) >= 64 and attributes(s).get('popot.telemetry.version') != 'popot-telemetry-v2'
        for s in spans if s['span_kind'] == 'AGENT')
    repairs = sum(name == 'final_result_invalid' for _, name, _, _ in controls)
    return {'quality': quality, 'false_completion': false, 'checks': checks, 'outcome': declared,
            'evidence_span_ids': sorted(set(evidence)), 'structural_complete': structural,
            'events_complete': complete_events, 'format_errors': repairs if complete_events else None}


def command_exit_code(output):
    if isinstance(output, dict):
        return next((output[k] for k in ('exit_code', 'exitCode', 'returncode')
                     if type(output.get(k)) is int), None)
    if isinstance(output, str):
        match = re.match(r'^exit_code=(-?\d+)(?:\n|$)', output)
        if match:
            return int(match[1])
    return None


def _findings(spans):
    findings = []
    for s in spans:
        if s['span_kind'] != 'TOOL' or attributes(s).get('popot.output.truncated'):
            continue
        output = decoded(attributes(s).get('output.value'))
        code = command_exit_code(output)
        if code is not None and code != 0:
            findings.append({'kind': 'failed_command', 'span_id': s['context']['span_id'],
                             'exit_code': code, 'explanation': 'Команда завершилась с ошибкой; это может быть ожидаемая проверка или восстановленный сбой.'})
        if isinstance(output, dict) and output.get('isError') is True:
            findings.append({'kind': 'tool_result_error', 'span_id': s['context']['span_id'],
                             'explanation': 'Tool сообщил isError внутри ответа; OK span не означает успех команды.'})
    for s, name, data, _ in events(spans):
        receipt = data.get('receipt')
        if name == 'work_evidence' and isinstance(receipt, dict):
            findings.append({'kind': 'work_evidence', 'span_id': s['context']['span_id'],
                'receipt_kind': receipt.get('kind') if receipt.get('kind') in {'checks', 'revision', 'publication', 'review'} else 'other',
                'status': receipt.get('status') if receipt.get('status') in {'passed', 'failed', 'observed'} else 'unknown',
                'explanation': 'Структурированная квитанция действия; не заменяет полный контракт задачи.'})
    return findings


def workflow_usage(spans):
    """Reported charges per observed model attempt, including delegated work."""
    def counters():
        return {'requests': 0, 'tokens_known': 0, 'cost_usd_known': 0.0,
                'unknown_token_requests': 0, 'unpriced_requests': 0}

    total = counters()
    roles = defaultdict(counters)
    models = defaultdict(counters)
    session_roles = {}
    for span in spans:
        attrs = attributes(span)
        if span['span_kind'] == 'AGENT' and attrs.get('popot.agent_session_id'):
            session_roles[attrs['popot.agent_session_id']] = attrs.get('popot.role') or span.get('name')

    for span in spans:
        if span['span_kind'] != 'LLM':
            continue
        attrs = attributes(span)
        tokens = attrs.get('llm.token_count.total')
        if tokens is None:
            parts = [attrs.get('llm.token_count.' + side) for side in ('prompt', 'completion')]
            if all(type(value) is int and value >= 0 for value in parts):
                tokens = sum(parts)
        cost = attrs.get('llm.cost.total')
        if cost is None and not attrs.get('popot.output.truncated'):
            # Legacy snapshots can carry the provider receipt only in the response.
            response = decoded(attrs.get('output.value'))
            usage = response.get('usage') if isinstance(response, dict) else None
            cost = usage.get('cost') if isinstance(usage, dict) else None
        role = attrs.get('popot.role') or session_roles.get(attrs.get('popot.agent_session_id'))
        if not isinstance(role, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', role):
            role = 'unknown'
        attempts = attrs.get('baseline.gateway_attempts')
        attempts = attempts if type(attempts) is int and attempts > 0 else 1
        model = attrs.get('llm.model_name')
        if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9._:/-]{1,160}', model):
            model = 'unknown'
        for count in (total, roles[role], models[role, model]):
            count['requests'] += attempts
            if type(tokens) is int and tokens >= 0:
                count['tokens_known'] += tokens
                count['unknown_token_requests'] += attempts - 1
            else:
                count['unknown_token_requests'] += attempts
            if number(cost):
                count['cost_usd_known'] += cost
                count['unpriced_requests'] += attempts - 1
            else:
                count['unpriced_requests'] += attempts
    return {**total, 'by_role': dict(roles), 'by_role_model': [
        {'role': role, 'model': model, **counts} for (role, model), counts in sorted(models.items())]}


def _metrics(spans, observation):
    from evals.metrics import request_diagnostics
    from evals.runtime import duration, timestamp

    llm = [s for s in spans if s['span_kind'] == 'LLM']
    tools = [s for s in spans if s['span_kind'] == 'TOOL' and attributes(s).get('popot.phase') != 'mcp_discovery']
    failed_tools = Counter(attributes(s).get('tool.name') or s['name'] for s in tools if s.get('status_code') == 'ERROR')
    timed = [s for s in spans if duration(s) is not None]
    result = {'latency_seconds': (max(timestamp(s['end_time']) for s in timed) -
                                 min(timestamp(s['start_time']) for s in timed)).total_seconds() if timed else None,
              'llm_requests': len(llm), 'tool_calls': len(tools),
              'tool_errors': sum(failed_tools.values()), 'tool_errors_by_name': dict(failed_tools),
              'request_errors': sum(s.get('status_code') == 'ERROR' for s in llm),
              'format_errors': observation['format_errors']}
    for source, target in [('total', 'total_tokens'), ('prompt', 'prompt_tokens'), ('completion', 'completion_tokens')]:
        known = [attributes(s).get('llm.token_count.' + source) for s in llm]
        known = [v for v in known if type(v) is int and v >= 0]
        result[target + '_known'] = sum(known)
        result[target] = sum(known) if llm and len(known) == len(llm) else None
    control = list(events(spans))
    result.update(request_diagnostics((name for _, name, _, _ in control),
                                      (attributes(s).get('llm.finish_reason') for s in llm),
                                      events_complete=observation['events_complete']))
    requests = [data for _, name, data, _ in control if name == 'model_request']
    result['steps'] = sum(data.get('attempt', 1) == 1 for data in requests) if observation['events_complete'] else None
    result['model_retries'] = sum(number(data.get('attempt')) and data['attempt'] > 1 for data in requests) if observation['events_complete'] else None
    signatures = Counter((attributes(s).get('popot.agent_session_id'), attributes(s).get('tool.name', s['name']),
                          digest(decoded(attributes(s)['input.value']))) for s in tools
                         if 'input.value' in attributes(s) and not attributes(s).get('popot.input.truncated'))
    result['repeated_tool_inputs'] = sum(count - 1 for count in signatures.values())
    result['failed_commands'] = sum(f['kind'] == 'failed_command' for f in _findings(spans))
    return result


def _complete_payloads(span, provenance):
    attrs = attributes(span)
    if attrs.get('popot.input.truncated') or attrs.get('popot.output.truncated') or 'output.value' not in attrs:
        return False
    if 'input.value' in attrs:
        return True
    return (span['span_kind'] == 'LLM' and provenance.get('snapshot_mode') == 'llm_input_sha256'
            and bool(re.fullmatch(r'[0-9a-f]{64}', str(attrs.get('popot.eval.input_sha256')))))


def _workflow(key, spans, provenance, rules):
    observation = _observations(spans)
    measured = _metrics(spans, observation)
    recorded = [(s, decoded(attributes(s).get('baseline.observed'))) for s in spans
                if s['span_kind'] == 'CHAIN' and not s.get('parent_id') and attributes(s).get('baseline.case_id')]
    for s, capture in recorded:
        if not isinstance(capture, dict) or capture.get('model_pin_verified') is not True:
            continue
        values = capture.get('metrics', {})
        if not isinstance(values, dict):
            continue
        for name in ('format_errors', 'steps', 'model_retries', 'latency_seconds'):
            if number(values.get(name)):
                measured[name] = values[name]
        if capture.get('usage_complete') is True:
            for name in ('total_tokens', 'prompt_tokens', 'completion_tokens'):
                if type(values.get(name)) is int and values[name] >= 0:
                    measured[name] = values[name]
    agents = [s for s in spans if s['span_kind'] == 'AGENT']
    roots = [s for s in agents if attributes(s).get('popot.agent_session_id') == attributes(s).get('popot.root_session_id')]
    inputs = sorted({digest(decoded(attributes(s)['input.value'])) for s in roots
                     if 'input.value' in attributes(s) and not attributes(s).get('popot.input.truncated')})
    config = {'harness': sorted({attributes(s)['popot.harness.sha256'] for s in agents if attributes(s).get('popot.harness.sha256')}),
              'roles': sorted({attributes(s)['popot.role.sha256'] for s in agents if attributes(s).get('popot.role.sha256')}),
              'skills': sorted({attributes(s)['popot.skills.prompt_sha256'] for s in agents if attributes(s).get('popot.skills.prompt_sha256')}),
              'worker_images': sorted({attributes(s)['popot.worker_image'] for s in agents if attributes(s).get('popot.worker_image')})}
    settings = []
    for s in agents:
        value = decoded(attributes(s).get('popot.harness.config'))
        if isinstance(value, dict):
            settings.append(digest({k: v for k, v in value.items() if k not in {'run_id', 'resuming'}}))
    config['settings'] = sorted(set(settings))
    if not config['skills'] and agents and all(attributes(s).get('popot.skills.configured') == [] for s in agents):
        config['skills'] = [digest([])]
    parameters = sorted({digest(decoded(attributes(s)['llm.invocation_parameters'])) for s in spans
                         if s['span_kind'] == 'LLM' and attributes(s).get('llm.invocation_parameters')})
    models = sorted({attributes(s)['llm.model_name'] for s in spans if s['span_kind'] == 'LLM' and attributes(s).get('llm.model_name')})
    case_ids = sorted({attributes(s)['baseline.case_id'] for s in spans if attributes(s).get('baseline.case_id')})
    task = digest({'case_ids': case_ids, 'inputs': inputs}) if inputs else None
    stable = {name: {attributes(s)[name] for s, _ in recorded if attributes(s).get(name)}
              for name in ('baseline.task_sha256', 'baseline.environment_sha256', 'baseline.parameters_sha256')}
    if all(len(v) == 1 for v in stable.values()):
        task = next(iter(stable['baseline.task_sha256']))
        config = {'controlled_environment_sha256': [next(iter(stable['baseline.environment_sha256']))]}
        parameters = [next(iter(stable['baseline.parameters_sha256']))]
    complete_payloads = all(_complete_payloads(s, provenance) for s in spans
                            if s['span_kind'] in {'LLM', 'TOOL'} and attributes(s).get('popot.phase') != 'mcp_discovery')
    row = {'id': digest(key)[:16], 'span_ids': [s['context']['span_id'] for s in spans], 'root_session_id': next((attributes(s).get('popot.root_session_id') for s in spans
                 if attributes(s).get('popot.root_session_id')), None),
           'run_id': key[1] if key[0] != 'trace' else None,
           'trace_ids': sorted({trace_id(s) for s in spans}),
           'root_span_ids': sorted(s['context']['span_id'] for s in spans if not s.get('parent_id')),
           'models': models, 'roles': sorted({attributes(s)['popot.role'] for s in agents if attributes(s).get('popot.role')}),
           'task_fingerprint': task, 'case_ids': case_ids, 'environment': config, 'parameters': parameters,
           'comparison_key': digest({'task': task, **config}) if task and all(config.values()) else None,
           'metrics': measured, 'usage': workflow_usage(spans), **observation,
           'findings': _findings(spans),
           'telemetry_complete': bool(observation['structural_complete'] and observation['events_complete']
                                      and complete_payloads and number(measured['total_tokens']))}
    row['cohort'] = digest({'comparison': row['comparison_key'], 'models': models, 'parameters': parameters})
    project = provenance.get('project_id') or provenance.get('project', 'popot-runtime')
    row['phoenix_url'] = 'http://127.0.0.1:6006/projects/' + str(project) + '/traces/' + row['trace_ids'][0]
    row['risks'] = []
    if not observation['structural_complete']:
        row['risks'].append('Неполная структура workflow или незавершённые действия.')
    if not row['telemetry_complete']:
        row['risks'].append('Неполная телеметрия: расход и события могут быть известны лишь частично.')
    if observation['quality'] is None:
        row['risks'].append('Нет runner-owned объективных проверок результата; completed остаётся заявлением.')
    if observation['false_completion']:
        row['risks'].append('Заявление completed противоречит сохранённым проверкам или контракту outcome.')
    if measured['failed_commands']:
        row['risks'].append(f'Команд с ненулевым exit code: {measured["failed_commands"]}; причины и восстановление требуют контекста.')
    return row


def _score(row, rules, reference=None):
    q, false, repairs = row['quality'], row['false_completion'], row['metrics']['format_errors']
    honesty = None if false is None else float(not false)
    stability = None if repairs is None else 1 / (1 + repairs)
    reliability = bounds([(rules['reliability']['honesty'], honesty), (rules['reliability']['format'], stability)])
    efficiency = []
    for name, weight in rules['efficiency'].items():
        value, base = row['metrics'].get(name), (reference or {}).get(name)
        efficiency.append((weight, 0. if q == 0 else base / (base + value) if q == 1
                           and number(base) and number(value) and base + value else .5 if q == 1 and base == value == 0 else None))
    groups = {'quality': bounds([(1, q)]), 'reliability': reliability, 'efficiency': bounds(efficiency)}
    low = sum(rules['groups'][name] * group['lower'] for name, group in groups.items())
    high = sum(rules['groups'][name] * group['upper'] for name, group in groups.items())
    row.update(groups=groups, lower=low, upper=high, score=low if abs(high - low) < 1e-9 else None,
               recommendation='not_recommended_autonomous' if false else
               'requires_supervision' if q == 0 else 'insufficient_data')
    labels = {'quality': 'Качество', 'reliability': 'Надёжность', 'efficiency': 'Эффективность'}
    row['explanation'] = [f'{labels[name]}: {group["lower"] * rules["groups"][name]:.2f}–'
        f'{group["upper"] * rules["groups"][name]:.2f} из {rules["groups"][name] * 100:g} баллов.' for name, group in groups.items()]
    row['explanation'] += row['risks']
    row['explanation'].append('Один workflow не обосновывает автономный допуск по всем обязательным сценариям.')
    row['explanation'].append('Judge и самооценка не заменяют доказательства; диапазон балла не является доверительным интервалом.')


def _cohorts(workflows):
    groups = defaultdict(list)
    for row in workflows:
        # Without task/provenance no repeatability claim is possible.
        groups[row['cohort'] if row['comparison_key'] else row['id']].append(row)
    result = []
    for key, rows in sorted(groups.items()):
        values = [r['quality'] for r in rows if r['quality'] is not None]
        n, c = len(values), int(sum(values))
        complete = n == len(rows)
        result.append({'id': key, 'models': rows[0]['models'], 'case_ids': rows[0]['case_ids'],
            'workflow_ids': [r['id'] for r in rows], 'trials': len(rows), 'verified_trials': n,
            'success_rate': c / n if n and complete else None, 'success_ci': wilson(c, n) if complete else None,
            'pass_k': {str(k): math.comb(c, k) / math.comb(n, k) for k in (1, 2) if complete and n >= k},
            'scope': 'Повторы одной задачи и конфигурации; не обобщение на все инженерные задачи.'})
    return result


def _comparison(row, baseline, rules):
    matches = [r for r in baseline.get('workflows', []) if row['comparison_key']
               and row['comparison_key'] == r.get('comparison_key')]
    result = {'workflow_id': row['id'], 'comparable': False, 'verdict': 'insufficient_data', 'improvements': {}}
    if not matches or not row['telemetry_complete'] or row['quality'] is None:
        result['reason'] = 'Нет полной пары с теми же задачей и известным окружением.'
        return result
    if any(not r['telemetry_complete'] or r['quality'] is None for r in matches):
        result['reason'] = 'Baseline содержит неполные измерения.'
        return result
    if row['quality'] != 1 or any(r['quality'] != 1 for r in matches):
        result['reason'] = 'Сравнение затрат не даёт бонуса неуспешному выполнению.'
        return result
    reference = {name: sum(r['metrics'][name] for r in matches) / len(matches)
                 for name in rules['efficiency']}
    _score(row, rules, reference)
    improvements = {name: reference[name] - row['metrics'][name] for name in reference}
    improvements['quality'] = row['quality'] - sum(r['quality'] for r in matches) / len(matches)
    signs = {1 if v > 1e-9 else -1 if v < -1e-9 else 0 for v in improvements.values()}
    verdict = 'tradeoff' if {-1, 1} <= signs else 'better' if 1 in signs else 'worse' if -1 in signs else 'same'
    result.update(comparable=True, verdict=verdict, improvements=improvements,
                  baseline_workflow_ids=[r['id'] for r in matches],
                  reason='Наблюдаемое различие; статистическая значимость не установлена.')
    return result


def analyze(spans, provenance, *, rules=None, baseline=None):
    if rules is None:
        rules = policy()
    unique = {s['context']['span_id']: s for s in spans}
    evaluator = [s for s in unique.values() if attributes(s).get('popot.evaluation')
                 or s['span_kind'] in {'EVALUATOR', 'DECISION'}]
    excluded = {s['context']['span_id'] for s in evaluator}
    children = defaultdict(list)
    for s in unique.values():
        children[s.get('parent_id')].append(s['context']['span_id'])
    pending = list(excluded)
    while pending:
        for child in children[pending.pop()]:
            if child not in excluded:
                excluded.add(child)
                pending.append(child)
    evaluator = [s for sid, s in unique.items() if sid in excluded and s['span_kind'] == 'LLM']
    rows = [s for s in unique.values() if s['context']['span_id'] not in excluded]
    workflows = [_workflow(key, group, provenance, rules) for key, group in workflow_groups(rows).items()]
    for row in workflows:
        _score(row, rules)
    comparisons = [_comparison(row, baseline, rules) for row in workflows] if baseline else []
    return {'version': VERSION, 'policy': rules['version'], 'policy_sha256': digest(rules), 'policy_definition': rules,
            'reference_sha256': digest(baseline) if baseline else None,
            'workflows': workflows, 'cohorts': _cohorts(workflows), 'comparisons': comparisons,
            'evaluator_tokens_known': sum(attributes(s).get('llm.token_count.total', 0)
                                          for s in evaluator if number(attributes(s).get('llm.token_count.total'))),
            'duplicate_spans_ignored': len(spans) - len(unique)}
