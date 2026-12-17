"""Read a minimal projection of a local AX trace for an owned Cognee session."""
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib import error, request
from urllib.parse import quote, urlsplit

TRACING_CONFIG = Path(__file__).resolve().parents[1] / 'evals' / 'config.json'
LIMIT = 4096
INVALID_ENDPOINT = 'Invalid Phoenix diagnostics endpoint'
SESSION_ATTRIBUTE = 'popot.agent_session_id'


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise error.HTTPError(req.full_url, code, 'Phoenix redirect refused', headers, fp)


def _classify(detail, status):
    if detail.get('kind') in {'dns_error', 'connection_closed', 'timeout', 'transport_error', 'suppressed'}:
        return detail['kind']
    # Old proxy spans retained the exception class and message, without a kind.
    reason = str(detail.get('reason') or '').lower()
    if detail.get('error_type') in {'URLError', 'gaierror'} and any(text in reason for text in
            ('no address associated with hostname', 'name or service not known',
             'temporary failure in name resolution', 'nodename nor servname provided')):
        return 'dns_error'
    if detail.get('error_type') in {'RemoteDisconnected', 'ConnectionResetError', 'IncompleteRead'}:
        return 'connection_closed'
    if isinstance(detail.get('status'), int):
        return f'upstream_http_{detail["status"]}'
    return f'unknown_http_{status}' if isinstance(status, int) else 'unknown'


def _failure_detail(row):
    try:
        detail = json.loads(row.get('error') or '{}')
    except (ValueError, TypeError):
        return {}
    return detail if isinstance(detail, dict) else {}


def _failure_host(detail, row):
    host = detail.get('host')
    if not host and row.get('profile') == 'ollama_cloud':
        host = 'ollama.com'  # The historical direct profile has a fixed origin.
    if isinstance(host, str) and re.fullmatch(r'[A-Za-z0-9.:-]{1,253}', host):
        return host
    return None


def _failure_role(row):
    role = row.get('role')
    if isinstance(role, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', role):
        return role
    return None


def summarize_failures(rows):
    counts, roles = defaultdict(int), defaultdict(set)
    for row in rows:
        detail = _failure_detail(row)
        kind = _classify(detail, row.get('http'))
        if kind == 'suppressed':
            continue
        host = _failure_host(detail, row)
        key = host, kind
        counts[key] += 1
        role = _failure_role(row)
        if role:
            roles[key].add(role)
    return [{'host': host, 'kind': kind, 'count': count, 'roles': sorted(roles[host, kind])}
            for (host, kind), count in sorted(counts.items(), key=lambda item: -item[1])]


def _safe_origin(settings):
    endpoint = settings.get('endpoint')
    if not isinstance(endpoint, str):
        raise ValueError(INVALID_ENDPOINT)
    parsed = urlsplit(endpoint)
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment or parsed.path not in {'', '/'}):
        raise ValueError(INVALID_ENDPOINT)
    host = quote(parsed.hostname, safe='.-')
    if not re.fullmatch(r'[A-Za-z0-9.-]{1,253}', host):
        raise ValueError(INVALID_ENDPOINT)
    port = parsed.port
    if port is not None:
        if not 1 <= port <= 65535:
            raise ValueError(INVALID_ENDPOINT)
        host = f'{host}:{int(port)}'
    scheme = 'https' if parsed.scheme == 'https' else 'http'
    return f'{scheme}://{host}'


def provider_diagnostics(session_id, started, ended, api_key):  # NOSONAR (S3776)
    if not re.fullmatch(r'[a-f0-9]{16}', session_id) or not api_key or not ended:
        return {'trace': None, 'failures': []}
    settings = json.loads(TRACING_CONFIG.read_text())['x-tracing']
    endpoint = _safe_origin(settings)
    project_name = settings.get('project')
    if not isinstance(project_name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', project_name):
        raise ValueError('Invalid Phoenix diagnostics project')
    project_path = quote(project_name, safe='')
    opener = request.build_opener(_NoRedirect())
    headers = {'Authorization': 'Bearer ' + api_key, 'Content-Type': 'application/json', 'Accept': 'application/json'}

    def fetch(path, payload=None, *, timeout=8):
        call = request.Request(endpoint + path, headers=headers,
                               data=json.dumps(payload).encode() if payload is not None else None)
        with opener.open(call, timeout=timeout) as response:
            data = response.read(4 * 1024 * 1024 + 1)
            if len(data) > 4 * 1024 * 1024:
                raise ValueError('Phoenix diagnostic response exceeded size limit')
            return response.headers.get('Content-Type', ''), data

    def rows(columns, condition, limit, **window):
        query = {'select': {k: {'key': v} for k, v in columns.items()}, 'filter': {'condition': condition}}
        # Searching by worker can scan hours of attributes on a cold Phoenix database.
        # Once the trace ID is known, the indexed lookups keep the shorter timeout.
        content_type, data = fetch('/v1/spans', {'project_name': project_name, 'queries': [query],
                                                  'limit': limit, **window},
                                   timeout=20 if condition.startswith(SESSION_ATTRIBUTE) else 8)
        mime = BytesParser(policy=policy.default).parsebytes(
            b'Content-Type: ' + content_type.encode('ascii') + b'\r\n\r\n' + data)
        part, = mime.iter_parts()
        table = json.loads(part.get_payload(decode=True))
        return [{k.partition('_')[2]: v for k, v in row.items()} for row in table['data']]

    def utc(t):
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).isoformat()

    condition = f'{SESSION_ATTRIBUTE} == "{session_id}"'
    columns = {'trace': 'context.trace_id', 'span': 'context.span_id', 'start': 'start_time', 'end': 'end_time',
               'origin': 'popot.worker_origin', 'parent': 'popot.parent_session_id', 'role': 'popot.role',
               'outcome': 'popot.outcome', 'model_requests': 'popot.model_requests', 'mcp': 'popot.mcp_diagnostic'}
    # An AGENT span starts before Cognee records the turn. Use the end of the
    # window to find it, then check overlap to avoid a previous turn's failure.
    project = json.loads(fetch('/v1/projects/' + project_path)[1])['data']['id']
    # AX workflow spans can start up to one workflow budget before the selected turn.
    runtime = json.loads((TRACING_CONFIG.parents[1] / 'config' / 'runtime.json').read_text())
    earliest = (started or ended) - timedelta(seconds=runtime['workflow']['total_seconds'])
    candidates = rows(columns, condition + ' and span_kind == "AGENT"', 64,
                      start_time=utc(earliest), end_time=utc(ended))
    agents = sorted((row for row in candidates if row.get('start') and row.get('end')),
                    key=lambda row: row['start'], reverse=True)
    if started:
        agents = [row for row in agents if datetime.fromisoformat(row['end']) >= datetime.fromisoformat(utc(started))]
    agent = agents[0] if agents else {}
    trace = agent.get('trace')
    if not trace and started:
        matches = rows({'trace': 'context.trace_id'}, condition + ' and span_kind == "LLM"',
                       1, start_time=utc(started), end_time=utc(ended))
        trace = matches[0]['trace'] if matches else None
    if not isinstance(trace, str) or not re.fullmatch(r'[a-f0-9]{32}', trace):
        return {'trace': None, 'failures': []}
    in_trace = f'context.trace_id == "{trace}"'
    errors = []
    worker_only = started is None
    if not worker_only or agent.get('model_requests') != 0:
        scope, window = in_trace, {}
        if worker_only:
            scope += f' and parent_id == "{agent["span"]}"'
            window = {'start_time': agent['start'], 'end_time': agent['end']}
        errors = rows({'role': 'popot.role', 'profile': 'popot.agent_profile', 'http': 'http.response.status_code',
                       'error': 'error.value'}, scope + ' and span_kind == "LLM" and status_code == "ERROR"',
                      LIMIT + 1, **window)
    report = {'trace': trace, 'project': project, 'failures': summarize_failures(errors[:LIMIT]),
              'truncated': len(errors) > LIMIT}
    if not worker_only:
        calls = rows({'worker': SESSION_ATTRIBUTE, 'model': 'llm.model_name'},
                     in_trace + ' and span_kind == "LLM"', LIMIT + 1)
        agents = rows({'worker': SESSION_ATTRIBUTE}, in_trace + ' and span_kind == "AGENT"', LIMIT + 1)
        def worker_ids(entries):
            return [r['worker'] for r in entries if re.fullmatch('[a-f0-9]{16}', r.get('worker') or '')]
        report['sample'] = {'counts': dict(Counter(worker_ids(calls))), 'agents': sorted(set(worker_ids(agents))),
                            'truncated': max(len(calls), len(agents)) > LIMIT}
        models = defaultdict(set)
        for call in calls:
            worker, model = call.get('worker'), call.get('model')
            if re.fullmatch('[a-f0-9]{16}', worker or '') and re.fullmatch(r'[a-zA-Z0-9_./:+-]{1,160}', model or ''):
                models[worker].add(model)
        report['models'] = {key: sorted(values)[:6] for key, values in models.items()}
    if not agent:
        return report
    diagnostic = json.loads(agent['mcp']) if agent.get('mcp') else None
    origin = agent.get('origin') or ('delegation' if agent.get('parent') else None)
    count = agent.get('model_requests')
    if count is None:
        # Legacy workers did not export a counter. Only count this activation.
        calls = rows({'span': 'context.span_id'}, in_trace + f' and parent_id == "{agent["span"]}"'
                     ' and span_kind == "LLM"', LIMIT + 1,
                     start_time=agent['start'], end_time=agent['end'])
        count = len(calls) if len(calls) <= LIMIT else None
    if not agent.get('origin'):
        # Older AX versions recorded MCP only as Phoenix span events. Request
        # only those events, never the agent's prompt, output or tool arguments.
        payload = {'query': 'query($id:String!){getSpanByOtelId(spanId:$id){events{name attributes}}}',
                   'variables': {'id': agent['span']}}
        result = json.loads(fetch('/graphql', payload)[1])
        for event in reversed((result['data']['getSpanByOtelId'] or {}).get('events', [])):
            if event['name'] not in {'mcp_discovery_failed', 'mcp_probe_result'}:
                continue
            fields = json.loads(event['attributes'].get('popot.event.value') or '{}')
            probe = event['name'] == 'mcp_probe_result'
            if probe:
                origin = 'github_mcp_probe'
            diagnostic = {**fields, 'ok': probe and fields.get('ok') is True}
            break
    if diagnostic:
        public = {key: value for key in ('server', 'stage', 'reason')
                  if isinstance(value := diagnostic.get(key), str) and re.fullmatch(r'[A-Za-z0-9_/-]{1,64}', value)}
        if type(diagnostic.get('attempt')) is int:
            public['attempt'] = diagnostic['attempt']
        public['ok'] = diagnostic.get('ok') is True
        report['mcp'] = public
    report.update(worker=session_id, role=agent.get('role'), parent=agent.get('parent'), origin=origin,
                  started=agent['start'], ended=agent['end'], outcome=agent.get('outcome'), modelRequests=count)
    return report
