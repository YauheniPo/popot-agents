"""Provision the resource-only Grafana dashboard for the local cluster."""

from itertools import count

POD_LEGEND = '{{pod}}'


def _link_sessions(panels, agent_legend):
    for entry in panels:
        if entry['targets'][0].get('legendFormat') == agent_legend:
            moment = '${__value.raw}' if entry['type'] == 'stat' else '${__value.time}'
            entry['fieldConfig']['defaults']['links'] = [{
                'title': 'Open worker in Sessions',
                'url': 'http://localhost:3001/sessions?worker=${__field.labels.session_id}&at=' + moment,
                'targetBlank': True,
            }]


def dashboard() -> dict:
    ns = 'namespace=~"$namespace",pod=~"$pod"'
    containers = ns + ',container!="",container!="POD"'
    process = 'role=~"$role",task=~"$task",process=~"$process"'
    task_scope = ('role=~"$role",task=~"$task",root_session_id!="",'
                  'root_session_id=~"$root_session_id",session_id=~"$session_id",call_id=~"$call_id"')
    # Collector caches gauges briefly after exit. Hide them in current views,
    # while keeping the historical samples available for range queries.
    active = f'(time() - popot_sandbox_process_sampled_at_seconds{{{process}}} < 20)'
    pid = 'role,task,pid,process,process_start'
    panels = []
    panel_ids = count(1)

    def panel(title, expression, unit, legend, description='', *, width=12, slot=None):
        index = len(panels) if slot is None else slot
        panels.append({
            'id': next(panel_ids), 'title': title, 'type': 'timeseries',
            'description': description,
            'datasource': {'type': 'prometheus', 'uid': 'popot-prometheus'},
            'gridPos': {'x': 0 if width == 24 else (index % 2) * 12,
                        'y': (index // 2) * 8, 'w': width, 'h': 8},
            'targets': [{'refId': 'A', 'expr': expression, 'legendFormat': legend}],
            'fieldConfig': {'defaults': {'unit': unit, 'min': 0,
                'custom': {'drawStyle': 'line', 'lineWidth': 1, 'fillOpacity': 8,
                           'spanNulls': False}}, 'overrides': []},
            'options': {'legend': {'displayMode': 'table', 'placement': 'bottom',
                                  'calcs': ['lastNotNull', 'max']},
                        'tooltip': {'mode': 'multi', 'sort': 'desc'}},
        })

    all_containers = 'job="popot-cadvisor",namespace!="",container!="",container!="POD"'
    nodes = 'job="popot-cadvisor",id="/"'
    for title, metric, unit in [
        ('Cluster CPU (cores)', 'container_cpu_usage_seconds_total', 'cores'),
        ('Cluster memory (working set)', 'container_memory_working_set_bytes', 'bytes'),
    ]:
        def total(selector):
            value = f'{metric}{{{selector}}}'
            if unit == 'cores':
                value = f'rate({value}[$__rate_interval])'
            return f'sum({value})'

        panel(title, total(all_containers), unit, 'All pods',
              'Totals across all namespaces, independent of dashboard filters. '
              'Nodes includes system overhead outside pods. These two lines overlap; do not add them. '
              + ('1 core = 100% of one CPU.' if unit == 'cores' else 'Memory is the working set, not allocated requests or limits.'))
        panels[-1]['targets'].append({'refId': 'B', 'expr': total(nodes),
                                     'legendFormat': 'Nodes including system overhead'})

    panel('Pod CPU (cores)', f'sum by(namespace,pod)(rate(container_cpu_usage_seconds_total{{{containers}}}[$__rate_interval]))',
          'cores', '{{namespace}} / {{pod}}', '1 core = 100% of one CPU.')
    panel('Pod memory (working set)', f'sum by(namespace,pod)(container_memory_working_set_bytes{{{containers}}})',
          'bytes', '{{namespace}} / {{pod}}')
    panel('Container CPU (cores)', f'sum by(namespace,pod,container)(rate(container_cpu_usage_seconds_total{{{containers}}}[$__rate_interval]))',
          'cores', '{{pod}} / {{container}}')
    panel('Container memory (working set)', f'max by(namespace,pod,container)(container_memory_working_set_bytes{{{containers}}})',
          'bytes', '{{pod}} / {{container}}')
    for resource, unit in [('cpu', 'cores'), ('memory', 'bytes')]:
        panel(f'Pod {resource} requests', f'sum by(namespace,pod)(kube_pod_container_resource_requests{{{ns},resource="{resource}"}})', unit, POD_LEGEND)
        panel(f'Pod {resource} limits', f'sum by(namespace,pod)(kube_pod_container_resource_limits{{{ns},resource="{resource}"}})', unit, POD_LEGEND)
    panel('Sandbox CPU by process (%)', f'100 * rate(popot_sandbox_process_cpu_seconds_total{{{process}}}[$__rate_interval]) and on({pid}) {active}',
          'percent', '{{role}} / {{task}} / {{process}} [{{pid}}]', '100% = one CPU core. Includes the harness and its child processes.')
    panel('Sandbox RSS by process', f'popot_sandbox_process_memory_bytes{{{process}}} and on({pid}) {active}',
          'bytes', '{{role}} / {{task}} / {{process}} [{{pid}}]', 'RSS can count shared pages in multiple processes; do not sum it as unique sandbox memory.')
    panel('Sandbox process count', f'count by(role,task)({active})', 'short', '{{role}} / {{task}}',
          'Sampling runs only while the sandbox is active. Empty results are expected when all tasks are suspended.')
    panel('Container restarts', f'max by(namespace,pod,container)(kube_pod_container_status_restarts_total{{{ns}}})',
          'short', '{{pod}} / {{container}}')
    panel('Role CPU (%)', f'sum by(role)(100 * rate(popot_sandbox_process_cpu_seconds_total{{{process}}}[$__rate_interval]) and on({pid}) {active})',
          'percent', '{{role}}', 'Sum of process CPU for the selected tasks. 100% = one CPU core.')
    next(panel_ids)  # Keep existing links to panels after the removed role RSS panel.
    panel('Active tasks by role', f'count by(role)(count by(role,task)({active}))',
          'short', '{{role}}', 'Active sampled sandboxes, not the shared warm worker pods. Role filters apply to sandbox panels; pod/container panels show infrastructure totals.')
    panel('Tasks by role in selected period', f'count by(role)(count by(role,task)(max_over_time(popot_sandbox_process_sampled_at_seconds{{{process}}}[$__range])))',
          'short', '{{role}}', 'Distinct tasks sampled in the selected time range, including suspended and finished work. Older samples without role labels cannot be attributed to a role.')
    panels[-1]['type'] = 'stat'
    panels[-1]['targets'][0].update(instant=True, range=False)
    panels[-1]['options'] = {'reduceOptions': {'calcs': ['lastNotNull'], 'fields': '', 'values': False},
                            'textMode': 'value_and_name', 'colorMode': 'value'}

    task_active = f'(time() - popot_sandbox_process_sampled_at_seconds{{{task_scope}}} < 20)'
    identity = 'root_session_id,call_id,session_id,role,agent'
    agent_legend = '{{root_session_id}} / {{call_id}} / {{role}} ({{agent}}) [{{session_id}}]'
    panel('Agent activity by task', f'clamp_max(count by({identity})({task_active}), 1)',
          'short', agent_legend, '1 while this agent session is active. Filter by root sessionId or initiating callId.')
    panel('Agent CPU by task and role',
          f'sum by({identity})(100 * rate(popot_sandbox_process_cpu_seconds_total{{{task_scope}}}[$__rate_interval]) and on({pid}) {task_active})',
          'percent', agent_legend, 'CPU for each agent session in the selected root task. 100% = one CPU core.')
    panel('Agent RSS by task and role',
          f'sum by({identity})(popot_sandbox_process_memory_bytes{{{task_scope}}} and on({pid}) {task_active})',
          'bytes', agent_legend, 'Sum of process RSS for each agent session; shared pages may be counted more than once.')
    panel('Agents involved in selected period',
          f'floor(1000 * max by({identity})(max_over_time(popot_sandbox_process_sampled_at_seconds{{{task_scope}}}[$__range])))',
          'short', agent_legend, 'Includes finished and suspended agent sessions sampled in the selected time range.')
    panels[-1]['type'] = 'stat'
    panels[-1]['targets'][0].update(instant=True, range=False)
    panels[-1]['options'] = {'reduceOptions': {'calcs': ['lastNotNull'], 'fields': '', 'values': False},
                            'textMode': 'name', 'colorMode': 'value'}

    _link_sessions(panels, agent_legend)

    # Keep both ends of each edge when filtering a run by its root or call.
    scope = 'root_session_id=~"$root_session_id",call_id=~"$call_id"'
    source = {'type': 'prometheus', 'uid': 'popot-prometheus'}
    panels.append({
        'id': next(panel_ids), 'title': 'Agent dependency graph', 'type': 'nodeGraph',
        'description': 'Select a root session and call. Blue arrows show delegation. Orange arrows '
                       'connect a prerequisite to the task waiting for its result. Node values show seconds spent waiting. Includes queued tasks.',
        'datasource': source, 'gridPos': {'x': 0, 'y': 88, 'w': 15, 'h': 16},
        'targets': [{'refId': item + 's', 'format': 'table', 'instant': True, 'range': False,
                     'expr': f'last_over_time(popot_agent_{item}{{{scope}}}[$__range])'}
                    for item in ('node', 'edge')],
        'fieldConfig': {'defaults': {'unit': 's'}, 'overrides': []},
        'options': {'layoutAlgorithm': 'layered', 'nodes': {'mainStatUnit': 's'}},
    })
    panels.append({
        'id': next(panel_ids), 'title': 'Agent wait time', 'type': 'bargauge',
        'description': 'Accumulated seconds per run. Dependencies wait for prerequisites, capacity waits '
                       'for worker admission, children waits for delegated results. Times can overlap.',
        'datasource': source, 'gridPos': {'x': 15, 'y': 88, 'w': 9, 'h': 16},
        'targets': [{'refId': 'A', 'instant': True, 'range': False,
                     'expr': f'last_over_time(popot_agent_wait_seconds{{{scope},role=~"$role",session_id=~"$session_id"}}[$__range])',
                     'legendFormat': '{{role}} · {{reason}} · {{session_id}}'}],
        'fieldConfig': {'defaults': {'unit': 's', 'min': 0, 'color': {'mode': 'palette-classic'}}, 'overrides': []},
        'options': {'orientation': 'horizontal', 'displayMode': 'gradient',
                    'reduceOptions': {'values': False, 'calcs': ['lastNotNull'], 'fields': ''}},
    })

    # Two 16-unit panels above end at y=104. Keep existing panel IDs stable.
    holmes = 'namespace="ax-diagnostics",pod=~"holmes-ax-.+"'
    panel('Holmes investigations by phase', f'sum by(phase)(kube_pod_status_phase{{{holmes}}} == 1)',
          'short', '{{phase}}', 'Pods at each scrape, including finished investigations until TTL cleanup. '
          'Succeeded means the runner finished. It does not confirm the diagnosis.', slot=26)
    panel('Holmes investigation duration', f'kube_pod_completion_time{{{holmes}}} - '
          f'on(namespace,pod,uid) kube_pod_start_time{{{holmes}}}', 's', POD_LEGEND,
          'Time from pod start to completion.', slot=27)
    panel('Holmes memory', f'max by(pod)(container_memory_working_set_bytes{{{holmes},container="holmes"}})',
          'bytes', POD_LEGEND, 'Sampled working set. Short jobs can finish between scrapes.', slot=28)
    panel('Holmes CPU time', f'sum by(pod)(container_cpu_usage_seconds_total{{{holmes},container="holmes"}})',
          's', POD_LEGEND, 'Cumulative CPU time through the last scrape. This can miss the end of a run.', slot=29)

    def variable(name, query):
        return {'name': name, 'label': name.title(), 'type': 'query',
                'datasource': {'type': 'prometheus', 'uid': 'popot-prometheus'},
                'query': query, 'refresh': 2, 'multi': True, 'includeAll': True,
                'allValue': '.*', 'current': {'text': 'All', 'value': '$__all'}}

    return {'uid': 'popot-resources', 'title': 'Popot — cluster & sandbox resources',
            'schemaVersion': 39, 'version': 1, 'editable': False,
            'tags': ['popot', 'resources'], 'timezone': 'browser', 'refresh': '15s',
            'time': {'from': 'now-30m', 'to': 'now'},
            'templating': {'list': [
                variable('namespace', 'label_values(kube_pod_info,namespace)'),
                variable('pod', 'label_values(kube_pod_info{namespace=~"$namespace"},pod)'),
                variable('role', 'label_values(popot_sandbox_process_sampled_at_seconds,role)'),
                variable('task', 'label_values(popot_sandbox_process_sampled_at_seconds{role=~"$role"},task)'),
                variable('root_session_id', 'label_values(popot_sandbox_process_sampled_at_seconds,root_session_id)'),
                variable('call_id', 'label_values(popot_sandbox_process_sampled_at_seconds{root_session_id=~"$root_session_id"},call_id)'),
                variable('session_id', 'label_values(popot_sandbox_process_sampled_at_seconds{root_session_id=~"$root_session_id"},session_id)'),
                variable('process', 'label_values(popot_sandbox_process_sampled_at_seconds{role=~"$role",task=~"$task"},process)')]},
            'panels': panels}
