"""Incidents which happen before the model can produce a session report."""
import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx

from ax_local.api.cron import CronScheduler
from ax_local.api.phoenix import AgentSpan
from ax_local.cluster.resource_dashboard import dashboard
from ax_local.tests.test_cron import FakeRunner
from popot_agents.orchestrator.session_store import SessionStore
from popot_agents.worker.mcp_client import probe_github


def test_scheduled_github_failure_creates_one_worker_zero_model_requests_and_explains_why(tmp_path, monkeypatch):
    from contextlib import contextmanager

    stored = []
    tracer = Mock()
    tracer.submit.side_effect = stored.append

    @contextmanager
    def trace(sid, role, config):
        span = AgentSpan(tracer, sid, role, config, None)
        try:
            yield span
        finally:
            span.finish()
    tracer.session.side_effect = trace
    runner = FakeRunner()
    monkeypatch.setenv('AX_GITHUB_MCP_PROBE_ENABLED', 'true')
    github = {'url': 'https://127.0.0.1/mcp', 'tools': ['get_me']}
    roles = {'backend_engineer': {'agent': 'test', 'mcpServers': {'github': github}}}
    scheduler = CronScheduler(roles, {'test': runner}, SessionStore(tmp_path))
    scheduler.tracer = tracer
    due = datetime(2026, 12, 12, 10, 5, tzinfo=timezone.utc)
    remote = MagicMock()
    denied = httpx.HTTPStatusError('Forbidden', request=httpx.Request('GET', github['url']),
                                   response=httpx.Response(403))
    remote.__aenter__.return_value.list_tools = AsyncMock(side_effect=denied)
    with patch('mcp.Client', return_value=remote), \
         patch('ax_local.tests.test_cron.FakeChat.probe_github', create=True,
               side_effect=lambda: asyncio.run(probe_github(github))), \
         patch('ax_local.tests.test_cron.FakeChat.send', side_effect=AssertionError('unexpected model call')):
        scheduler.run_due(due)
        scheduler.wait_for_jobs()
        scheduler.run_due(due)
        scheduler.wait_for_jobs()
    assert len(runner.calls) == len(stored) == 1
    attrs = stored[0]['attributes']
    assert attrs['popot.worker_origin'] == 'github_mcp_probe'
    assert attrs['popot.model_requests'] == 0
    assert attrs['popot.outcome'] == 'failed'
    assert json.loads(attrs['popot.mcp_diagnostic']) == {
        'server': 'github', 'stage': 'tools/list', 'reason': 'http_403', 'ok': False, 'attempt': 1}
    from io import BytesIO

    from memory import provider_diagnostics as diagnostics

    worker = runner.calls[0][0]
    def phoenix(request, timeout):
        response = BytesIO()
        if request.data is None:
            response.write(b'{"data":{"id":"fixture-project"}}')
        else:
            body = json.loads(request.data)
            projection = body['queries'][0]
            assert 'span_kind == "AGENT"' in projection['filter']['condition']
            assert worker in projection['filter']['condition']
            assert body['start_time']
            assert body['end_time']
            fields = {**attrs, 'context.trace_id': stored[0]['context']['trace_id'],
                      'context.span_id': stored[0]['context']['span_id'],
                      'start_time': due.isoformat(), 'end_time': due.isoformat()}
            row = {f'{i}_{name}': fields.get(field['key'])
                   for i, (name, field) in enumerate(projection['select'].items())}
            response.write(b'--test\r\nContent-Type: application/json\r\n\r\n'
                           + json.dumps({'data': [row]}).encode() + b'\r\n--test--\r\n')
        response.headers = {'Content-Type': 'multipart/mixed; boundary=test'}
        response.seek(0)
        return response
    opener = Mock()
    opener.open.side_effect = phoenix
    with patch.object(diagnostics.request, 'build_opener', return_value=opener):
        card = diagnostics.provider_diagnostics(worker, None, due, 'fixture-viewer')
    assert card['worker'] == worker
    assert card['trace'] == stored[0]['context']['trace_id']
    assert card['mcp']['stage'] == 'tools/list'
    assert card['mcp']['reason'] == 'http_403'
    assert card['origin'] == 'github_mcp_probe'
    assert card['modelRequests'] == 0
    links = next(p for p in dashboard()['panels'] if p['title'] == 'Agent activity by task')
    assert '${__field.labels.session_id}' in links['fieldConfig']['defaults']['links'][0]['url']


def test_delegated_worker_records_required_mcp_failure_before_model_request(monkeypatch):
    import pytest

    from popot_agents.progress import observe_progress
    from popot_agents.worker.pi_session import run_session

    parent, worker = 'a' * 16, 'b' * 16
    config = {'_ax_delegation': {'parent_session_id': parent}, 'mcpServers': {
        'github': {'url': 'https://127.0.0.1/mcp', 'tools': ['get_me']}}}
    tracer = Mock()
    span = AgentSpan(tracer, worker, 'backend_engineer', config, None)
    client = MagicMock()
    denied = httpx.HTTPStatusError('Forbidden', request=httpx.Request('GET', 'https://127.0.0.1'),
                                   response=httpx.Response(403))
    client.__aenter__.return_value.list_tools = AsyncMock(side_effect=denied)
    monkeypatch.setenv('HARNESS_BASE_URL', 'http://fixture/v1')
    monkeypatch.setenv('HARNESS_MODEL', 'fixture')
    monkeypatch.setenv('HARNESS_CHAT_ID', worker)
    with patch('mcp.Client', return_value=client), observe_progress(span.event), \
         patch('popot_agents.worker.model_transport.request.urlopen', side_effect=AssertionError('unexpected model call')), \
         pytest.raises(RuntimeError, match='MCP server github failed during discovery'):
        run_session('Check the PR', config, state={}, timeout_seconds=120)
    span.finish()
    attrs = tracer.submit.call_args.args[0]['attributes']
    assert attrs['popot.worker_origin'] == 'delegation'
    assert attrs['popot.parent_session_id'] == parent
    assert attrs['popot.model_requests'] == 0
    assert json.loads(attrs['popot.mcp_diagnostic']) == {
        'server': 'github', 'stage': 'tools/list', 'reason': 'http_403', 'attempt': 1, 'ok': False}
