"""Coverage for Phoenix memory attributes, MCP diagnostics, and outbox failures."""
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from ax_local.api import phoenix
from tests.test_phoenix_runtime import PhoenixRuntimeTests


def _settings(tmp_path):
    return PhoenixRuntimeTests().settings(str(tmp_path / 'outbox'), 'http://127.0.0.1:9')


def test_memory_attributes_malformed_and_non_list_payload():
    prefix = phoenix.MEMORY_PREFIX
    assert phoenix._memory_attributes([
        {'role': 'user', 'content': prefix + '{bad'},
    ]) == {'popot.memory.malformed': True}
    attrs = phoenix._memory_attributes([
        {'role': 'user', 'content': prefix + '{}'},
        {'role': 'assistant', 'content': 'ignored'},
    ])
    assert attrs['popot.memory.chunk_count'] == 0


def test_agent_span_default_probe_attempt_and_missing_model_parent(tmp_path):
    tracer = phoenix.PhoenixTracer(_settings(tmp_path), api_key='test')
    tracer.stop.set()
    try:
        span = tracer.model_span('missing-session', 'model-x')
        assert span.data['attributes']['popot.attribution_missing'] is True
        with tracer.session('a' * 16, 'role', {}) as agent:
            agent.event(json.dumps({'event': 'mcp_probe_result', 'server': 'github', 'ok': True}))
            diagnostic = json.loads(agent.data['attributes']['popot.mcp_diagnostic'])
            assert diagnostic['attempt'] == 1
            assert diagnostic['ok'] is True
    finally:
        tracer.close()


def test_session_record_failure_is_warned(tmp_path):
    class Store:
        def run_details(self, root, run, change):
            raise ValueError('store unavailable')

    tracer = phoenix.PhoenixTracer(_settings(tmp_path), api_key='test', store=Store())
    tracer.stop.set()
    try:
        with tracer.session('a' * 16, 'role', {'_workflow': {'run_id': '1' * 32}}):
            pass
    finally:
        tracer.close()


def _bare_tracer(tmp_path):
    outbox = tmp_path / 'outbox'
    outbox.mkdir(parents=True)
    quarantine = outbox / 'quarantine'
    quarantine.mkdir(parents=True)
    tracer = object.__new__(phoenix.PhoenixTracer)
    tracer.outbox = outbox
    tracer.quarantine = quarantine
    tracer.stop = threading.Event()
    tracer.last_errors = {}
    tracer.last_success = None
    tracer._deliver = Mock()
    return tracer


def test_flush_outbox_invalid_record_quarantine_failure(tmp_path, monkeypatch):
    tracer = _bare_tracer(tmp_path)
    (tracer.outbox / 'bad.json').write_text(json.dumps({'span': {}}))
    monkeypatch.setattr(Path, 'rename', lambda self, target: (_ for _ in ()).throw(OSError('rename failed')))
    assert tracer._flush_outbox() is False
    assert tracer.last_errors == {'Queue quarantine failed': 1}


def test_flush_outbox_quarantine_name_collision(tmp_path):
    tracer = _bare_tracer(tmp_path)
    (tracer.outbox / 'dup.json').write_text('{}')
    (tracer.quarantine / 'dup.json').write_text('existing')
    assert tracer._flush_outbox() is True
    assert len(list(tracer.quarantine.glob('*.json'))) == 2


def test_flush_outbox_read_failure(tmp_path, monkeypatch):
    tracer = _bare_tracer(tmp_path)
    (tracer.outbox / 'unreadable.json').write_text('{}')
    monkeypatch.setattr(Path, 'read_text', lambda self, *args, **kwargs: (_ for _ in ()).throw(OSError('read failed')))
    assert tracer._flush_outbox() is False
    assert tracer.last_errors == {'Queue read failed': 1}


def test_flush_outbox_invalid_delivery_and_retryable_http(tmp_path):
    tracer = _bare_tracer(tmp_path)
    (tracer.outbox / 'span.json').write_text(json.dumps({'span': {'context': {}}, 'project': 'p'}))
    tracer._deliver = Mock(side_effect=ValueError('invalid span'))
    assert tracer._flush_outbox() is False
    assert tracer.last_errors == {'Invalid span or response': 1}

    tracer = _bare_tracer(tmp_path / 'second')
    (tracer.outbox / 'span.json').write_text(json.dumps({'span': {'context': {}}, 'project': 'p'}))
    http_error = phoenix.error.HTTPError('http://phoenix.test', 400, 'bad', {}, None)
    tracer._deliver = Mock(side_effect=http_error)
    assert tracer._flush_outbox() is False
    assert tracer.last_errors == {'HTTP 400': 1}
