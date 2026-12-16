"""Read a minimal projection of a local AX trace for an owned Cognee session."""
import json
import re
from collections import defaultdict
from datetime import timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib import error, request
from urllib.parse import quote, urlsplit

TRACING_CONFIG = Path(__file__).resolve().parents[1] / 'evals' / 'config.json'
LIMIT = 4096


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
        raise ValueError('Invalid Phoenix diagnostics endpoint')
    parsed = urlsplit(endpoint)
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment or parsed.path not in {'', '/'}):
        raise ValueError('Invalid Phoenix diagnostics endpoint')
    host = quote(parsed.hostname, safe='.-')
    if not re.fullmatch(r'[A-Za-z0-9.-]{1,253}', host):
        raise ValueError('Invalid Phoenix diagnostics endpoint')
    port = parsed.port
    if port is not None:
        if not 1 <= port <= 65535:
            raise ValueError('Invalid Phoenix diagnostics endpoint')
        host = f'{host}:{int(port)}'
    scheme = 'https' if parsed.scheme == 'https' else 'http'
    return f'{scheme}://{host}'


def provider_diagnostics(session_id, started, ended, api_key):
    match = re.fullmatch(r'popot-([a-f0-9]{16})-[a-f0-9]{16}', session_id)
    if not match or not api_key or not started or not ended:
        return {'trace': None, 'failures': []}
    settings = json.loads(TRACING_CONFIG.read_text())['x-tracing']
    endpoint = _safe_origin(settings)
    project_name = settings.get('project')
    if not isinstance(project_name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', project_name):
        raise ValueError('Invalid Phoenix diagnostics project')
    project_path = quote(project_name, safe='')
    opener = request.build_opener(_NoRedirect())
    headers = {'Authorization': 'Bearer ' + api_key, 'Content-Type': 'application/json', 'Accept': 'application/json'}

    def fetch(path, payload=None):
        call = request.Request(endpoint + path, headers=headers,
                               data=json.dumps(payload).encode() if payload is not None else None)
        with opener.open(call, timeout=8) as response:
            data = response.read(4 * 1024 * 1024 + 1)
            if len(data) > 4 * 1024 * 1024:
                raise ValueError('Phoenix diagnostic response exceeded size limit')
            return response.headers.get('Content-Type', ''), data

    def rows(columns, condition, limit, **window):
        query = {'select': {k: {'key': v} for k, v in columns.items()}, 'filter': {'condition': condition}}
        content_type, data = fetch('/v1/spans', {'project_name': project_name, 'queries': [query],
                                                  'limit': limit, **window})
        mime = BytesParser(policy=policy.default).parsebytes(
            b'Content-Type: ' + content_type.encode('ascii') + b'\r\n\r\n' + data)
        part, = mime.iter_parts()
        table = json.loads(part.get_payload(decode=True))
        return [{k.partition('_')[2]: v for k, v in row.items()} for row in table['data']]

    def utc(t):
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).isoformat()

    matches = rows({'trace': 'context.trace_id'}, f'span_kind == "LLM" and popot.agent_session_id == "{match[1]}"',
                   1, start_time=utc(started), end_time=utc(ended))
    trace = matches[0]['trace'] if matches else None
    if not isinstance(trace, str) or not re.fullmatch(r'[a-f0-9]{32}', trace):
        return {'trace': None, 'failures': []}
    errors = rows({'role': 'popot.role', 'profile': 'popot.agent_profile', 'http': 'http.response.status_code',
                   'error': 'error.value'}, f'context.trace_id == "{trace}" and span_kind == "LLM" '
                   'and status_code == "ERROR"', LIMIT + 1)
    project = json.loads(fetch('/v1/projects/' + project_path)[1])['data']['id']
    return {'trace': trace, 'project': project, 'failures': summarize_failures(errors[:LIMIT]),
            'truncated': len(errors) > LIMIT}
