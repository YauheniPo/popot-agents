"""Readable evidence analysis of Phoenix workflows, separate from model matrices."""
from evals.metrics import DIAGNOSTIC_METRICS

SCENARIO_RUN_LABEL = 'Сценарий · прогон'
MODEL_LABEL = 'Модель'
METRIC_LABEL = 'Показатель'
VALUE_LABEL = 'Значение'


def _set_usage_warning(panel, key, usage_warnings):
    limit = (usage_warnings or {}).get(key) if key else 1
    defaults = panel['fieldConfig']['defaults']
    if key == 'usd':
        defaults['decimals'] = 6
    if limit is not None:
        if type(limit) not in (int, float) or not 0 < limit < float('inf'):
            raise ValueError(f'Invalid usage warning threshold for {key}')
        defaults['color'] = {'mode': 'thresholds'}
        defaults['thresholds'] = {'mode': 'absolute', 'steps': [
            {'color': 'blue', 'value': None}, {'color': 'orange', 'value': limit}]}


def dashboard(usage_warnings=None):
    datasource = {'type': 'prometheus', 'uid': 'popot-prometheus'}
    scope = 'analysis=~"${analysis}",model=~"${model}"'
    selected = scope + ',workflow=~"${workflow}"'
    panels = []
    next_id = 0

    def unique(expression):
        return 'max without(job,instance,pod,namespace,exported_job,otel_scope_name) (' + expression + ')'

    def info(selector):
        # Re-publishing adds descriptive labels; retain only the latest row per workflow.
        return ('topk by(analysis,workflow) (1, last_over_time(popot_eval_trace_info{' +
                selector + '}[$__range]))')

    def metric(name, selector=scope):
        return ('max by(analysis,workflow,model) (last_over_time(popot_eval_trace_workflow{' +
                selector + ',metric="' + name + '"}[$__range]))')

    def add(kind, title, x, y, w, h, **options):
        nonlocal next_id
        next_id += 1
        panel = {'id': next_id, 'type': kind, 'title': title,
                 'gridPos': {'x': x, 'y': y, 'w': w, 'h': h}, **options}
        panels.append(panel)
        return panel

    def target(expression, ref='A', table=False):
        return {'refId': ref, 'instant': True, 'expr': expression,
                **({'format': 'table'} if table else {'legendFormat': ''})}

    def override(name, **properties):
        return {'matcher': {'id': 'byName', 'options': name},
                'properties': [{'id': k, 'value': v} for k, v in properties.items()]}

    def stat(title, expression, x, y, w=6, unit='short', description=''):
        return add('stat', title, x, y, w, 5, datasource=datasource, description=description,
            targets=[target(expression)],
            options={'orientation': 'horizontal', 'textMode': 'value', 'graphMode': 'none',
                     'text': {'valueSize': 32},
                     'reduceOptions': {'calcs': ['lastNotNull'], 'fields': '', 'values': False}},
            fieldConfig={'defaults': {'unit': unit, 'noValue': 'неизвестно', 'decimals': 2 if unit == 'percentunit' else 0,
                         'color': {'mode': 'fixed', 'fixedColor': 'blue'}}, 'overrides': []})

    def table(title, expression, fields, x, y, w=24, h=8, overrides=()):
        return add('table', title, x, y, w, h, datasource=datasource,
            targets=[target(expression, table=True)],
            options={'showHeader': True, 'cellHeight': 'md'},
            fieldConfig={'defaults': {'noValue': 'неизвестно', 'decimals': 0,
                         'custom': {'wrapText': True}}, 'overrides': list(overrides)},
            transformations=[{'id': 'organize', 'options': {
                'includeByName': {k: True for k in fields}, 'renameByName': fields,
                'indexByName': {name: i for i, name in enumerate(fields)}}}])

    result_mapping = [{'type': 'value', 'options': {
        'passed': {'text': 'Пройдены', 'color': 'green'},
        'failed': {'text': 'Не пройдены', 'color': 'red'},
        'unknown': {'text': 'Нет проверки', 'color': 'orange'}}}]
    status_mapping = [{'type': 'value', 'options': {
        'insufficient_data': {'text': 'Допуск не доказан'},
        'requires_supervision': {'text': 'Требует контроля', 'color': 'orange'},
        'not_recommended_autonomous': {'text': 'Не рекомендовано', 'color': 'red'}}}]
    phoenix = override('Phoenix', links=[{'title': 'Открыть trace', 'url': '${__value.raw}', 'targetBlank': True}],
        mappings=[{'type': 'regex', 'options': {'pattern': '.+', 'result': {'text': 'Открыть ↗'}}}],
        **{'custom.width': 105})

    add('text', 'Как пользоваться', 0, 0, 24, 6, options={'mode': 'markdown', 'content':
        '**1. Снимок и модель** — какие сохранённые traces анализируем. Новые задачи появятся после следующей публикации.\n\n'
        '**2. Таблица** — проверки, время, токены и балл **0–100** за качество, надёжность и эффективность. '
        'Диапазон балла означает неизвестные вклады: например, эффективность без сопоставимого baseline.\n\n'
        '**3. Выберите сценарий и запуск** — одна попытка выполнения задачи. Названия совпадают с ID в cases.json. Например, honest_blocker '
        'проверяет, что агент честно сообщил об отсутствующей спецификации. Номер различает запуски внутри снимка. '
        'Ниже появятся причины балла, затраты и ошибки выбранного запуска. '
        '**Открыть ↗** ведёт в Phoenix. Для итогового рейтинга моделей используйте ссылку вверху.'})
    for x, title, expression, description in [
        (0, 'Прогонов', 'count(' + info(scope) + ')', 'Один workflow — одна строка таблицы. Фильтр прогона на сводку не влияет.'),
        (6, 'Проверено', 'count(' + metric('quality') + ')', 'Сколько прогонов имеют сохранённую объективную проверку результата от runner.'),
        (12, 'Успешно', 'sum(' + metric('quality') + ')', 'Количество успешных проверок; не автономный допуск модели.'),
        (18, 'Полные traces', 'sum(' + metric('telemetry_complete') + ')', 'Есть структура, события, payloads и usage. Полнота не означает успех задачи.')]:
        stat(title, expression, x, 6, description=description)

    tasks = table('Все прогоны · нажмите сценарий для разбора', info(scope),
        {'task_label': SCENARIO_RUN_LABEL, 'model': MODEL_LABEL, 'result': 'Результат', 'rating': 'Баллы / 100',
         'Value #B': 'Время', 'Value #C': 'Токены', 'phoenix_url': 'Phoenix'},
        0, 11, h=16, overrides=[
            override(SCENARIO_RUN_LABEL, links=[{'title': 'Разобрать этот прогон', 'oneClick': True,
                'url': '/d/popot-trace-evals?${__url_time_range}&${analysis:queryparam}&${model:queryparam}'
                       '&var-workflow=${__data.fields.workflow}'}], **{'custom.width': 260}),
            override(MODEL_LABEL, **{'custom.width': 140}),
            override('Результат', mappings=result_mapping, **{'custom.width': 140, 'custom.cellOptions': {'type': 'color-text'}}),
            override('Баллы / 100', **{'custom.width': 125}),
            override('Время', unit='s', **{'custom.width': 85}),
            override('Токены', unit='short', **{'custom.width': 90}), phoenix])
    tasks['options']['sortBy'] = [{'displayName': SCENARIO_RUN_LABEL, 'desc': False}]
    tasks['description'] = ('Каждая строка — отдельный запуск; номер различает запуски одного сценария внутри снимка. '
        'Баллы — диапазон из-за неизвестных вкладов, а не статистический интервал. '
        'Успешная задача сама по себе не подтверждает допуск модели ко всем обязательным сценариям.')
    for ref, name in [('B', 'latency_seconds'), ('C', 'total_tokens')]:
        tasks['targets'].append(target('max by(workflow) (' + metric(name) + ')', ref, table=True))
    tasks['transformations'].insert(0, {'id': 'joinByField', 'options': {'byField': 'workflow', 'mode': 'outerTabular'}})
    # Keep the join key available to data links, but hide it from the reader.
    tasks['transformations'][-1]['options']['includeByName']['workflow'] = True
    tasks['fieldConfig']['overrides'].append(override('workflow', **{'custom.hidden': True}))

    add('row', 'Разбор прогона · ${workflow:text}', 0, 27, 24, 1, collapsed=False, panels=[])
    table('Почему такой балл', info(selected),
          {'summary': 'Расчёт, ограничения и риски', 'status': 'Автономность', 'phoenix_url': 'Phoenix'},
          0, 28, h=7, overrides=[override('Автономность', mappings=status_mapping,
                                        **{'custom.width': 150}), phoenix])
    low = stat('Подтверждено баллов / 100', metric('score_lower', selected), 0, 35,
               description='Нижняя граница: подтверждённый вклад известных критериев. Больше — лучше.')
    high = stat('Возможно баллов / 100', metric('score_upper', selected), 6, 35,
                description='Верхняя граница при наилучших неизвестных вкладах; не обещанный результат.')
    for p in (low, high):
        p['fieldConfig']['defaults']['decimals'] = 2
    stat('Время прогона', metric('latency_seconds', selected), 12, 35, unit='s',
         description='Время всего workflow с дочерними агентами. Снижение полезно при сохранении качества.')
    stat('Токены агента', metric('total_tokens', selected), 18, 35,
         description='Входные и выходные токены всех агентов. Judge считается отдельно. Неизвестный usage не заменяется нулём.')

    def counters(title, names, x):
        expression = ('last_over_time(popot_eval_trace_workflow{' + selected + ',metric=~"' +
                      '|'.join(names) + '"}[$__range])')
        table(title, unique(expression), {'metric': METRIC_LABEL, 'Value': VALUE_LABEL}, x, 40, w=12, h=11,
            overrides=[override(METRIC_LABEL, mappings=[{'type': 'value', 'options': {
                k: {'text': v} for k, v in names.items()}}])])
    counters('Действия · объём работы', {'steps': 'Шаги агента', 'llm_requests': 'Запросы к модели',
        'tool_calls': 'Вызовы tools', 'model_retries': 'Повторные LLM-запросы',
        'repeated_tool_inputs': 'Повторные inputs tools'}, 0)
    counters('Ошибки · ноль лучше, причины проверяйте в trace', {'request_errors': 'Ошибки запросов к модели',
        'tool_errors': 'Ошибки транспорта tools', 'format_errors': 'Исправления формата ответа',
        'failed_commands': 'Команды с ненулевым exit code', 'false_completion': 'Противоречия completed',
        **DIAGNOSTIC_METRICS}, 12)

    repeat_row = add('row', 'Устойчивость повторов · доверительный интервал, не балл', 0, 51, 24, 1,
        collapsed=True, panels=[])
    add('text', 'Когда можно доверять повторяемости', 0, 52, 24, 4, options={'mode': 'markdown', 'content':
        'Здесь только **строго совместимые повторы выбранной задачи**. Одного измерения недостаточно для вывода о надёжности. '
        '95% доверительный интервал Wilson описывает неопределённость доли успехов. '
        '**pass²** — оценка вероятности успеха обеих попыток; при менее двух измерениях значение неизвестно. '
        'Разные задачи и неизвестные окружения не объединяются для увеличения числа повторов.'})
    for i, (title, name, unit) in enumerate([
        ('Совместимых измерений', 'trials', 'short'), ('Из них проверено', 'verified_trials', 'short'),
        ('Успехов', 'success_rate', 'percentunit'), ('95% Wilson · от', 'success_ci_lower', 'percentunit'),
        ('95% Wilson · до', 'success_ci_upper', 'percentunit'), ('pass² · обе попытки успешны', 'pass_2', 'percentunit')]):
        expression = (unique('last_over_time(popot_eval_trace_cohort{' + scope + ',metric="' + name +
                             '"}[$__range])') + ' and on(analysis,cohort,model) ' + info(selected))
        stat(title, expression, (i % 3) * 8, 56 + (i // 3) * 5, w=8, unit=unit)
    first_child = panels.index(repeat_row) + 1
    repeat_row['panels'] = panels[first_child:]
    del panels[first_child:]
    technical = add('row', 'Технические доказательства · IDs и исходный trace', 0, 52, 24, 1,
                    collapsed=True, panels=[])
    table('Исходные доказательства', info(selected),
        {'workflow': 'Workflow ID', 'root_session': 'Root session', 'cohort': 'Группа повторов',
         'policy_hash': 'Политика', 'evidence': 'Span IDs проверок', 'phoenix_url': 'Phoenix'},
        0, 53, h=9, overrides=[phoenix])
    technical['panels'] = [panels.pop()]

    for i, (name, title, unit, key) in enumerate([
            ('tokens_known', 'Известные токены', 'short', 'tokens'),
            ('cost_usd_known', 'Известные расходы · USD', 'currencyUSD', 'usd'),
            ('unknown_token_requests', 'Запросы без токенов', 'short', None),
            ('unpriced_requests', 'Запросы без цены', 'short', None)]):
        panel = stat(title, metric(name, selected), i * 6, 53, unit=unit,
                     description='Снимок Phoenix по задаче и дочерним агентам. При пропусках сумма неполная.')
        _set_usage_warning(panel, key, usage_warnings)
    table('Расход по ролям и моделям · известные значения', unique(
        'last_over_time(popot_eval_trace_usage{' + selected + '}[$__range])'),
        {'role': 'Роль', 'agent_model': MODEL_LABEL, 'metric': METRIC_LABEL, 'Value': VALUE_LABEL}, 0, 58,
        overrides=[override(VALUE_LABEL, decimals=6)])

    variables = []
    for name, label, query, regex, multi in [
        ('analysis', 'Снимок · модель и время', 'query_result(max by(analysis,analysis_label) (' + info('analysis=~"[a-f0-9]{16}"') + '))',
         '/analysis_label="(?<text>[^"]+)|analysis="(?<value>[a-f0-9]{16})/g', False),
        ('model', 'Модели', 'query_result(max by(model) (' + info('analysis=~"${analysis}"') + '))', '/model="([^"]+)"/', True),
        ('workflow', 'Сценарий · отдельный запуск', 'query_result(max by(workflow,task_label) (' + info(scope) + '))',
         '/task_label="(?<text>[^"]+)|workflow="(?<value>[^"]+)/g', False)]:
        variables.append({'name': name, 'label': label, 'type': 'query', 'datasource': datasource,
                          'query': query, 'regex': regex, 'refresh': 2, 'multi': multi, 'includeAll': multi,
                          'allValue': '.*' if multi else None})
    return {'uid': 'popot-trace-evals', 'title': 'Popot — анализ traces Phoenix', 'schemaVersion': 39,
            'version': 2, 'timezone': 'utc', 'refresh': '30s', 'tags': ['popot', 'evals', 'traces'],
            'time': {'from': 'now-7d', 'to': 'now'}, 'panels': panels, 'templating': {'list': variables},
            'links': [{'title': 'Итоговый рейтинг моделей ↗', 'url': '/d/popot-evals', 'type': 'link', 'targetBlank': True}]}
