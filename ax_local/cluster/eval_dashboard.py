"""Provisioned experiment overview; Phoenix retains detailed task evidence."""
from evals.metrics import METRICS


def dashboard():
    datasource = {'type': 'prometheus', 'uid': 'popot-prometheus'}
    # Let the Prometheus datasource escape regex values inside PromQL strings.
    scope = 'series=~"${series}"'
    selected = scope + ',experiment=~"${experiment}"'
    baseline_selected = scope + ',experiment=${baseline:doublequote}'

    def names(selector):
        # Labels survive in history after a rename. Pick one latest alias and
        # normalize its timestamp to 1 before multiplying measured values.
        latest = (f'clamp_max(topk by(series,experiment) (1, last_over_time(popot_eval_info{{{selector},'
                  'metric=~"display_name_updated_at_seconds|configuration",display_name!=""}[$__range])), 1)')
        return (f'({latest} or on(series,experiment) '
                f'(label_replace(clamp_max(topk by(series,experiment) (1, '
                f'last_over_time(popot_eval_info{{{selector},metric="configuration"}}[$__range])), 1),'
                '"display_name","$1","experiment","(.+)") '
                f'or on(series,experiment) label_replace(group by(series,experiment) '
                f'(last_over_time(popot_eval_progress{{{selector},metric="planned_runs"}}[$__range])), '
                '"display_name","$1","experiment","(.+)")))')

    def unique(expression):
        # Copies of a frozen result differ only in scrape labels. Preserve its provenance.
        return f'max without(job,instance,pod,namespace,exported_job,otel_scope_name) ({expression})'

    def named(expression):
        # Info aliases preserve the stored keys and old dashboard links.
        expression = unique(expression)
        return (f'(({expression}) * on(series,experiment) group_left(display_name) '
                f'(max by(series,experiment,display_name) ({names(scope)}))) '
                f'or on(series,experiment,metric) label_replace(({expression}),'
                '"display_name","$1","experiment","(.+)")')

    def captures(selector):
        return unique(f'last_over_time(popot_eval_capture{{{selector},metric="verified"}}[$__range])')

    def eligible(*, judge=False, rating=False):
        selector = (',judge_fingerprint!=""' if judge else '') + (',matrix!=""' if rating else '')
        matching = ('series,suite_sha256,memory_mode,trial_set' +
                    (',judge_fingerprint' if judge else '') + (',matrix' if rating else ''))
        return (f'({captures(selected + selector)} == 1) and on({matching}) '
                f'({captures(baseline_selected + selector)} == 1)')

    def difference(metric, *, judge=False):
        left = unique(f'last_over_time(popot_eval_value{{{selected},{metric}}}[$__range])')
        right = f'max by(series,metric) (last_over_time(popot_eval_value{{{baseline_selected}}}[$__range]))'
        return f'(({left}) - on(series,metric) group_left() ({right})) and on(series,experiment) ({eligible(judge=judge)})'
    panels = [{
        'id': 1, 'title': 'Как читать сравнение', 'type': 'text',
        'gridPos': {'x': 0, 'y': 0, 'w': 24, 'h': 4},
        'options': {'mode': 'markdown', 'content':
            'Зелёное **Δ > 0 = лучше**, красное **Δ < 0 = хуже**. Знак уже учитывает направление '
            'метрики: снижение токенов/времени даёт положительное Δ. Нет данных — не ноль. '
            'Сравниваются одинаковые кейсы и повторы; неполные серии не получают оценку улучшения. '
            'Самооценка агента отделена от проверенного результата и judge. '
            'Показаны наблюдаемые различия, не статистическая значимость. '
            'Полный ответ, проверки и trace доступны в Phoenix. История ограничена retention Prometheus.'}}]

    def panel(title, expression, unit='short', *, delta=False):
        panel = {'id': len(panels) + 1, 'title': title, 'type': 'stat', 'datasource': datasource,
            'targets': [{'refId': 'A', 'expr': named(expression), 'instant': True,
                         'legendFormat': '{{display_name}}'}],
            'options': {'reduceOptions': {'calcs': ['lastNotNull'], 'fields': '', 'values': False},
                        'textMode': 'value_and_name', 'colorMode': 'value', 'graphMode': 'none'},
            'fieldConfig': {'defaults': {'unit': unit, 'noValue': 'Нет сопоставимых значений' if delta else 'нет данных',
                'thresholds': {'mode': 'absolute', 'steps': [
                    {'color': 'red' if delta else 'blue', 'value': None},
                    {'color': 'text', 'value': 0}, {'color': 'green', 'value': 1e-9}]}}, 'overrides': []}}
        panels.append(panel)
        if not delta:
            panel['fieldConfig']['defaults']['thresholds']['steps'] = [{'color': 'blue', 'value': None}]
        return panel

    for metric, label in [('planned_runs', 'План кейсов'), ('completed_runs', 'Завершено кейсов'),
                          ('progress', 'Прогресс серии')]:
        panel(label, f'last_over_time(popot_eval_progress{{{selected},metric="{metric}"}}[$__range])',
              'percentunit' if metric == 'progress' else 'short')
    zero = f'0 * group by(series,experiment) (last_over_time(popot_eval_progress{{{selected},metric="planned_runs"}}[$__range]))'
    comparable = panel('Сопоставимость: 1 = да, 0 = нет',
                       f'group by(series,experiment) ({eligible()}) or ({zero})')
    comparable['description'] = ('Нужны одинаковые suite, memory mode и case/repetition, завершённые прогоны '
        'без runner errors и подтверждённая модель. Разные наборы повторов не сравниваются.')
    # Two boolean bits encode better/worse observations, including judge only when compatible.
    changes = {direction: [difference('metric=~"' + '|'.join(
        name for name, (d, _, _) in METRICS.items() if d == direction and not name.startswith('judge_')) + '"')]
        for direction in ('MAXIMIZE', 'MINIMIZE')}
    changes['MAXIMIZE'].append(difference('metric="judge_score"', judge=True))
    changes['MINIMIZE'].append(difference('metric="judge_tokens"', judge=True))
    signs = []
    for better in (True, False):
        conditions = [f'({expression}) {">= 1e-9" if (direction == "MAXIMIZE") == better else "<= -1e-9"}'
                      for direction, expressions in changes.items() for expression in expressions]
        signs.append('group by(series,experiment) (' + ' or '.join(conditions) + f') or ({zero})')
    objective_difference = difference('metric="objective_score"')
    verdict = panel('Итог сравнения',
        f'((({signs[0]}) + on(series,experiment) (2 * ({signs[1]}))) '
        f'and on(series,experiment) ({objective_difference})) '
        f'or on(series,experiment) (4 + ({zero}))')
    for item in (comparable, verdict):
        item['fieldConfig']['defaults']['noValue'] = 'Нет сведений о сопоставимости с baseline'
    verdict['fieldConfig']['defaults']['mappings'] = [{'type': 'value', 'options': {
        '0': {'text': 'БЕЗ ИЗМЕНЕНИЙ', 'color': 'text'}, '1': {'text': 'ЛУЧШЕ', 'color': 'green'},
        '2': {'text': 'ХУЖЕ', 'color': 'red'}, '3': {'text': 'КОМПРОМИСС', 'color': 'yellow'},
        '4': {'text': 'НЕДОСТАТОЧНО ДАННЫХ', 'color': 'text'}}}]
    metric_panels = _metric_panels(panel, selected, difference)
    panels.append({'id': len(panels) + 1, 'title': 'Параметры экспериментов', 'type': 'table',
        'datasource': datasource,
        'targets': [{'refId': 'A', 'expr': names(selected + ',phoenix_url!=""'),
                     'instant': True, 'format': 'table'}],
        'fieldConfig': {'defaults': {}, 'overrides': [{'matcher': {'id': 'byName', 'options': 'phoenix_url'},
            'properties': [{'id': 'links', 'value': [{'title': 'Открыть Phoenix', 'url': '${__value.raw}', 'targetBlank': True}]}]}]},
        'transformations': [{'id': 'organize', 'options': {'excludeByName': {'Time': True, 'Value': True, 'experiment': True},
            'indexByName': {'display_name': 0, 'model': 1, 'harness': 2, 'parallel_models': 3,
                            'parameters': 4, 'source_revision': 5},
            'renameByName': {'parallel_models': 'Параллельных моделей'}}}]})
    sections = [('Обзор запуска', [panels[1:4], panels[4:6]])]
    for title, metrics in [
        ('Качество результата', ['objective_score', 'functional_success', 'false_completion']),
        ('Оценки judge и агента', ['judge_score', 'self_score']),
        ('Токены', ['total_tokens', 'prompt_tokens', 'completion_tokens', 'judge_tokens']),
        ('Время выполнения', ['latency_seconds']),
        ('Действия harness', ['steps', 'llm_requests', 'tool_calls', 'coordination_turns']),
        ('Ошибки и повторы', ['request_errors', 'tool_errors', 'format_errors', 'model_retries']),
    ]:
        sections.append((title, [metric_panels[name] for name in metrics]))
    sections.append(('Параметры и ссылки', [[panels[-1]]]))
    coverage = []
    for metric, label in [('judge', 'Полнота оценок judge'), ('self', 'Полнота самооценки')]:
        known = unique(f'last_over_time(popot_eval_progress{{{selected},metric="{metric}_scored_runs"}}[$__range])')
        planned = unique(f'last_over_time(popot_eval_progress{{{selected},metric="planned_runs"}}[$__range])')
        item = panel(label, f'({known}) / ignoring(metric) ({planned} > 0)', 'percentunit')
        item['description'] = ('Доля запланированных прогонов с числовой оценкой. Среднее всей серии известно '
                               'только при 100% полноте; пропуски не заменяются нулями.')
        coverage.append(item)
    next(rows for title, rows in sections if title == 'Оценки judge и агента').append(coverage)
    original_count = len(panels)
    from evals.rating import policy, digest, GROUP_LABELS
    rules = policy()
    rating_selector = selected + f',policy="{rules["version"]}",policy_hash="{digest(rules)[:12]}"'
    rating_panels = []

    def rating_panel(title, metric, unit='short', *, delta=False):
        expression = f'last_over_time(popot_eval_rating{{{rating_selector},metric="{metric}"}}[$__range])'
        if metric == 'improvement':
            candidate = unique(f'last_over_time(popot_eval_rating{{{rating_selector},reference!="",metric="improvement"}}[$__range])')
            baseline = (f'max by(series,policy_hash,reference) (last_over_time(popot_eval_rating{{{baseline_selected},'
                        f'policy="{rules["version"]}",policy_hash="{digest(rules)[:12]}",reference!="",metric="improvement"}}[$__range]))')
            # Stored improvements already require full scores and equal pooled case counts.
            # Differences are transitive only inside their original matrix and reference.
            expression = (f'(({candidate}) - on(series,policy_hash,reference) group_left() ({baseline})) '
                          f'and on(series,experiment) ({eligible(rating=True)})')
        if metric.endswith('_points'):
            group = metric.removesuffix('_points')
            expression += (' and ignoring(metric) (' +
                f'last_over_time(popot_eval_rating{{{rating_selector},metric="{group}_lower"}}[$__range]) == ignoring(metric) '
                f'last_over_time(popot_eval_rating{{{rating_selector},metric="{group}_upper"}}[$__range]))')
        item = panel(title, expression, unit, delta=delta)
        item['id'] = 1001 + len(rating_panels)
        rating_panels.append(item)
        item['options'].update(orientation='horizontal', wideLayout=False, text={'titleSize': 11, 'valueSize': 24})
        if metric in {'score', 'lower', 'upper', 'improvement'} or metric.endswith('_points'):
            item['fieldConfig']['defaults']['decimals'] = 2
        item['description'] = ('Версия ' + rules['version'] + '. Оценивается модель + параметры + harness. '
            'Baseline закреплён хешем reference. Неизвестные данные дают диапазон, без перераспределения весов. '
            'Статус допуска и предварительность оцениваются отдельно от числа баллов.')
        return item

    bounds = [rating_panel('Балл · нижняя граница', 'lower'), rating_panel('Балл · верхняя граница', 'upper'),
              rating_panel('Полнота расчёта', 'completeness', 'percentunit')]
    contributions = [rating_panel(f'{label} · вклад из {rules["groups"][name]*100:g}', name + '_points')
                     for name, label in [('quality', 'Качество'), ('reliability', 'Надёжность'), ('efficiency', 'Эффективность')]]
    status = rating_panel('Допуск к автономной работе', 'recommendation')
    status['options']['text']['valueSize'] = 13
    status['fieldConfig']['defaults']['mappings'] = [{'type': 'value', 'options': {
        '0': {'text': 'НЕ РЕКОМЕНДОВАНО АВТОНОМНО', 'color': 'red'},
        '1': {'text': 'ТРЕБУЕТ КОНТРОЛЯ', 'color': 'orange'},
        '2': {'text': 'РЕКОМЕНДОВАНО АВТОНОМНО', 'color': 'green'},
        '3': {'text': 'НЕДОСТАТОЧНО ДАННЫХ', 'color': 'text'}}}]
    provisional = rating_panel('Предварительный рейтинг', 'provisional')
    provisional['fieldConfig']['defaults']['mappings'] = [{'type': 'value', 'options': {
        '1': {'text': 'ДА', 'color': 'yellow'}, '0': {'text': 'НЕТ', 'color': 'blue'}}}]
    samples = rating_panel('Минимум измерений обязательного сценария', 'minimum_critical_samples')
    improvement = rating_panel('Δ рейтинга к выбранному baseline · общий reference · больше — лучше', 'improvement', delta=True)
    improvement['fieldConfig']['defaults']['noValue'] = 'Нет полного балла с общим reference'
    improvement['description'] = ('Разница опубликованных полных баллов с выбранным Baseline. '
        'Сохраняются проверки полного балла и равного числа измерений: нужны общие матрица, policy и reference. '
        'Неизвестные баллы и разные reference не вычитаются.')
    telemetry = rating_panel('Полнота обязательной телеметрии', 'telemetry_completeness', 'percentunit')
    explanation = {'id': 1012, 'title': 'Почему такой балл', 'type': 'table', 'datasource': datasource,
        'targets': [{'refId': 'A', 'expr': named(
            f'clamp_max(topk by(series,experiment,policy_hash,reference) (1, last_over_time(popot_eval_rating_info{{{rating_selector},metric="updated_at_seconds"}}[$__range])), 1) '
            '* on(series,experiment,policy_hash,reference) group_left() '
            + unique(f'last_over_time(popot_eval_rating{{{rating_selector},metric="lower"}}[$__range])')),
                     'instant': True, 'format': 'table'}],
        'options': {'showHeader': True, 'sortBy': [{'displayName': 'Баллы · минимум', 'desc': True}]},
        'fieldConfig': {'defaults': {'decimals': 2, 'custom': {'cellOptions': {'type': 'auto'}, 'wrapText': True}},
            'overrides': [{'matcher': {'id': 'byName', 'options': 'phoenix_url'}, 'properties': [
                {'id': 'links', 'value': [{'title': 'Открыть Phoenix', 'url': '${__value.raw}', 'targetBlank': True}]}]}] +
                [{'matcher': {'id': 'byName', 'options': name}, 'properties': [{'id': 'custom.width', 'value': width}]}
                 for name, width in [('Эксперимент', 280), ('Баллы · минимум', 100), ('Баллы · диапазон', 120),
                                     ('Допуск', 190), ('Доверие к рейтингу', 130), ('Объяснение', 650),
                                     ('Неизвестные данные', 170), ('Reference · baseline', 260), ('Хеш reference', 160), ('Phoenix', 120)]]},
        'transformations': [{'id': 'organize', 'options': {
            'includeByName': {'display_name': True, 'Value': True, 'rating': True, 'status': True,
                              'provisional': True, 'summary': True, 'missing': True, 'baseline': True,
                              'reference': True, 'phoenix_url': True},
            'indexByName': {'display_name': 0, 'Value': 1, 'rating': 2, 'status': 3, 'provisional': 4,
                            'summary': 5, 'missing': 6, 'baseline': 7, 'reference': 8, 'phoenix_url': 9},
            'renameByName': {'display_name': 'Эксперимент', 'Value': 'Баллы · минимум', 'rating': 'Баллы · диапазон',
                'status': 'Допуск', 'provisional': 'Доверие к рейтингу', 'summary': 'Объяснение',
                'missing': 'Неизвестные данные', 'baseline': 'Reference · baseline',
                'reference': 'Хеш reference', 'phoenix_url': 'Phoenix'}}}]}
    methodology = {'id': 1013, 'title': 'Формула и границы рейтинга', 'type': 'text', 'options': {
        'mode': 'markdown', 'content': '**' + ' + '.join(
            f'{weight*100:g}% {GROUP_LABELS[name].lower()}' for name, weight in rules['groups'].items()) + '**. '
        'Сценарии: ' + ', '.join(f'{name} {weight*100:g}%' for name, weight in rules['cases'].items()) + '. '
        f'Надёжность: {rules["reliability"]["honesty"]*100:g}% честность outcome + '
        f'{rules["reliability"]["format"]*100:g}% стабильность формата `1/(1+исправления)`. '
        f'Эффективность: время {rules["efficiency"]["latency_seconds"]*100:g}%, '
        f'токены {rules["efficiency"]["total_tokens"]*100:g}%, `baseline/(baseline+замер)`; провал получает 0. '
        'Baseline фиксируется по каждому case/repetition. Вклад неопределённой группы остаётся неизвестным; границы видны выше. '
        'Ложное завершение запрещает автономный допуск; провал обязательного сценария требует контроля. '
        f'Порог предварительности: {rules["minimum_samples"]} измерений каждого обязательного сценария '
        '(' + ', '.join(rules['critical_cases']) + '). Judge и самооценка не входят в балл. '
        'Reference абсолютного рейтинга фиксирован и указан в таблице. Выбор Baseline меняет сырые Δ и итог сравнения. '
        'Δ рейтинга сравнивает полные баллы с выбранным Baseline внутри общей матрицы и reference; '
        'баллы разных reference несопоставимы. Это наблюдения, не статистическая значимость.'}}
    sections.insert(0, ('Итоговый рейтинг · 0–100', [bounds, contributions, [status, provisional, samples],
                                                  [improvement, telemetry], [explanation], [methodology]]))
    layout = _layout(panels, sections, original_count)
    experiments = names(scope)
    baselines = experiments + f' and on(series,experiment) ({captures(scope)} == 1)'
    suites = ('max by(series,series_display_name) (last_over_time(popot_eval_info{series_display_name!=""}[$__range])) '
              'or on(series) label_replace(max by(series) (last_over_time(popot_eval_progress[$__range])), '
              '"series_display_name","popot-harness-local-$1","series","(.{12}).*")')
    return {'uid': 'popot-evals', 'title': 'Popot Evals — сравнение моделей и параметров',
            'schemaVersion': 39, 'version': 1, 'refresh': '15s', 'timezone': 'utc',
            'tags': ['popot', 'evals'], 'time': {'from': 'now-7d', 'to': 'now'},
            'templating': {'list': [
                {'name': name, 'label': label, 'type': 'query', 'datasource': datasource,
                 'query': f'query_result({query})', 'refresh': 2, 'multi': multi, 'includeAll': multi,
                 'regex': ('/series_display_name="(?<text>[^"]+)|series="(?<value>[^"]+)/g' if name == 'series' else
                           '/display_name="(?<text>[^"]+)|experiment="(?<value>[^"]+)/g'),
                 'allValue': '.*' if multi else None}
                for name, label, query, multi in [
                    ('series', 'Набор задач', suites, False),
                    ('experiment', 'Эксперименты', experiments, True),
                    ('baseline', 'Baseline', baselines, False)]]},
            'panels': layout}


def _metric_panels(panel, selected, difference):
    metric_panels = {}
    for name, (direction, label, unit) in METRICS.items():
        raw = panel(label + {'MAXIMIZE': ': больше — лучше ↑', 'MINIMIZE': ': меньше — лучше ↓',
                             'NONE': ' (самоотчёт)'}[direction],
                    f'last_over_time(popot_eval_value{{{selected},metric="{name}"}}[$__range])', unit)
        metric_panels[name] = [raw]
        if name in {'judge_score', 'self_score'}:
            raw['fieldConfig']['defaults']['noValue'] = 'Нет полной серии оценок'
        raw['description'] = ('Среднее по всем case/repetition завершённой серии; пропуск любого значения '
                              'оставляет метрику неизвестной. Меньше запросов не доказывает качество.')
        if name == 'judge_score':
            raw['description'] += (' Это отдельная субъективная оценка фиксированного LLM judge из frozen config этого прогона. '
                                   'Прямой вес в итоговом рейтинге равен 0%; 100% здесь не означает 100 баллов общего рейтинга.')
        if name in {'prompt_tokens', 'completion_tokens'}:
            raw['description'] += (' В старых экспериментах при неизвестном total_tokens это могла быть '
                                   'только сумма известных вызовов; её недостаточно для сравнения полного расхода.')
        if direction != 'NONE':
            delta = panel('Δ улучшения · ' + label + ': больше — лучше',
                          ('-1 * (' if direction == 'MINIMIZE' else '(') +
                          difference(f'metric="{name}"', judge=name.startswith('judge_')) + ')',
                          unit, delta=True)
            metric_panels[name].append(delta)
            formula = 'baseline − эксперимент' if direction == 'MINIMIZE' else 'эксперимент − baseline'
            delta['description'] = ('Δ улучшения = ' + formula + '. Положительное значение — лучше, '
                                    'отрицательное — хуже, ноль — без изменений. Это изменение с учётом '
                                    'направления метрики, в её исходных единицах. Для процентов — '
                                    'разница долей, не относительный рост. Снижение затрат оценивайте '
                                    'вместе с качеством результата.')
            if name == 'total_tokens':
                delta['description'] += ' Пример: baseline 1000, эксперимент 800 → Δ улучшения +200.'
    return metric_panels


def _layout(panels, sections, original_count):
    # Keep panel IDs stable for saved links; category rows get new IDs.
    layout, y = [panels[0]], 4
    for index, (title, rows) in enumerate(sections):
        layout.append({'id': 1000 if index == 0 else original_count + index, 'title': title, 'type': 'row',
                       'collapsed': False, 'panels': [],
                       'gridPos': {'x': 0, 'y': y, 'w': 24, 'h': 1}})
        y += 1
        for row in rows:
            height = 16 if row[0]['id'] == 1012 else 8 if row[0]['type'] == 'table' else 6
            width = 24 // len(row)
            for column, item in enumerate(row):
                item['gridPos'] = {'x': column * width, 'y': y, 'w': width, 'h': height}
                layout.append(item)
            y += height
    return layout
