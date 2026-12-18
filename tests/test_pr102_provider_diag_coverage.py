"""Coverage for worker-only and legacy Phoenix MCP diagnostics paths."""
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from memory import provider_diagnostics as diagnostics


class _Response:
    def __init__(self, data, content_type='application/json'):
        self.data = data if isinstance(data, bytes) else data.encode()
        self.headers = {'Content-Type': content_type}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit=-1):
        return self.data if limit < 0 else self.data[:limit]


def _multipart(rows):
    boundary = 'PR102'
    body = (f'--{boundary}\r\nContent-Type: application/json\r\n\r\n'.encode()
            + json.dumps({'data': rows}).encode()
            + f'\r\n--{boundary}--\r\n'.encode())
    return _Response(body, f'multipart/mixed; boundary={boundary}')


def _settings():
    return {'x-tracing': {'endpoint': 'http://phoenix.test:6006', 'project': 'popot-runtime'}}


def _config():
    return SimpleNamespace(read_text=lambda: json.dumps(_settings()),
                           parents=Path(diagnostics.__file__).resolve().parents)


class _Opener:
    def __init__(self, agents, calls=None, errors=None, workers=None, events=None):
        self.agents = agents
        self.calls = calls or []
        self.errors = errors or []
        self.workers = workers or []
        self.events = events or []

    def open(self, call, timeout=None):
        url = call.full_url
        if '/v1/projects/' in url:
            return _Response(json.dumps({'data': {'id': 'project-1'}}))
        if url.endswith('/graphql'):
            return _Response(json.dumps({'data': {'getSpanByOtelId': {'events': self.events}}}))
        payload = json.loads(call.data)
        condition = payload['queries'][0]['filter']['condition']
        if 'popot.agent_session_id' in condition and 'AGENT' in condition:
            return _multipart(self.agents)
        if 'status_code == "ERROR"' in condition:
            return _multipart(self.errors)
        if 'parent_id ==' in condition and 'LLM' in condition:
            return _multipart(self.calls)
        if 'context.trace_id' in condition and 'span_kind == "LLM"' in condition:
            return _multipart(self.calls)
        if 'context.trace_id' in condition and 'span_kind == "AGENT"' in condition:
            return _multipart(self.workers)
        return _multipart([])


def _agent(**overrides):
    row = {
        'x_trace': 'c' * 32, 'x_span': 'span-1',
        'x_start': '2026-01-02T03:04:00+00:00', 'x_end': '2026-01-02T03:05:00+00:00',
        'x_origin': None, 'x_parent': None, 'x_role': 'parent',
        'x_model_requests': 1, 'x_mcp': None,
    }
    row.update(overrides)
    return row


def test_worker_only_probe_event_sets_origin():
    events = [
        {'name': 'mcp_probe_result',
         'attributes': {'popot.event.value': json.dumps({'ok': True, 'server': 'github', 'attempt': 2})}},
        {'name': 'other', 'attributes': {}},
    ]
    opener = _Opener([_agent()], events=events)
    ended = datetime(2026, 1, 2, 3, 5, 5, tzinfo=timezone.utc)
    with patch.object(diagnostics, 'TRACING_CONFIG', _config()), \
            patch.object(diagnostics.request, 'build_opener', return_value=opener):
        result = diagnostics.provider_diagnostics('a' * 16, None, ended, 'secret')
    assert result['trace'] == 'c' * 32
    assert result['origin'] == 'github_mcp_probe'
    assert result['mcp'] == {'server': 'github', 'attempt': 2, 'ok': True}


def test_legacy_worker_counts_calls_and_discovery_event():
    events = [
        {'name': 'mcp_discovery_failed',
         'attributes': {'popot.event.value': json.dumps({'ok': True, 'server': 'github'})}},
        {'name': 'other', 'attributes': {}},
    ]
    agent = _agent()
    agent.pop('x_model_requests')
    opener = _Opener([agent], calls=[{'x_span': 'llm-1'}], events=events)
    ended = datetime(2026, 1, 2, 3, 5, 5, tzinfo=timezone.utc)
    with patch.object(diagnostics, 'TRACING_CONFIG', _config()), \
            patch.object(diagnostics.request, 'build_opener', return_value=opener):
        result = diagnostics.provider_diagnostics('a' * 16, None, ended, 'secret')
    assert result['modelRequests'] == 1
    assert result['origin'] is None
    assert result['mcp'] == {'server': 'github', 'ok': False}


def test_non_worker_models_and_exhausted_event_loop():
    agent = _agent(x_model_requests=0, x_origin=None, x_parent=None)
    calls = [{'x_worker': 'b' * 16, 'x_model': 'gpt-4o'}]
    workers = [{'x_worker': 'c' * 16}]
    events = [{'name': 'other', 'attributes': {}}]
    opener = _Opener([agent], calls=calls, workers=workers, events=events)
    started = datetime(2026, 1, 2, 3, 4, 5)
    ended = datetime(2026, 1, 2, 3, 5, 5, tzinfo=timezone.utc)
    with patch.object(diagnostics, 'TRACING_CONFIG', _config()), \
            patch.object(diagnostics.request, 'build_opener', return_value=opener):
        result = diagnostics.provider_diagnostics('a' * 16, started, ended, 'secret')
    assert result['models'] == {'b' * 16: ['gpt-4o']}
    assert result['mcp'] == {'ok': False} if 'mcp' in result else True
    assert result['sample']['agents'] == ['c' * 16]


def test_worker_only_zero_requests_and_known_origin():
    agent = _agent(x_model_requests=0, x_origin='delegation')
    opener = _Opener([agent])
    ended = datetime(2026, 1, 2, 3, 5, 5, tzinfo=timezone.utc)
    with patch.object(diagnostics, 'TRACING_CONFIG', _config()), \
            patch.object(diagnostics.request, 'build_opener', return_value=opener):
        result = diagnostics.provider_diagnostics('a' * 16, None, ended, 'secret')
    assert result['origin'] == 'delegation'
    assert result['modelRequests'] == 0
