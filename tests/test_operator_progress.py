"""Operator checkpoints only reuse valid, matching observations."""
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from popot_agents.worker import operator_progress as monitor


def test_holmes_bad_output_and_unrelated_jobs_do_not_change_active_investigation():
    question = {'kind': 'holmes', 'parameters': {'question': 'What happened?'}}
    session = SimpleNamespace(operator_progress={})
    assert monitor.holmes_request(session, question) == question
    monitor.record_holmes(session, {'kind': 'health'}, '{}')
    monitor.record_holmes(session, question, 'not json')
    monitor.record_holmes(session, question, '{"status": {}, "job": "untrusted"}')
    assert session.operator_progress == {}
    first = 'holmes-ax-active'
    monitor.record_holmes(session, question, json.dumps({'job': first, 'status': {'active': 1}}))
    other = {'kind': 'holmes', 'parameters': {'job': 'holmes-ax-other'}}
    monitor.record_holmes(session, other, json.dumps({'job': 'holmes-ax-other', 'status': {'failed': 1}}))
    assert monitor.holmes_request(session, question)['parameters'] == {'job': first}
    assert monitor.holmes_request(session, other) == other


def test_eval_section_cache_evicts_oldest_run():
    session = SimpleNamespace(operator_progress={})
    for key in ('a', 'b', 'c'):
        monitor._remember(session, key, 'audit', key)
    assert session.operator_progress['sections'] == {'b': {'audit': 'b'}, 'c': {'audit': 'c'}}


def test_malformed_summary_is_not_cached_or_reused():
    session = SimpleNamespace(operator_progress={}, memory_warnings=[], eval_summary=['old'],
                              mcp_servers={'evals': object()}, tool_seconds=Mock(return_value=4))
    monitor._capture_summary(session, {}, '{"run_id": "invalid"}')
    assert session.eval_summary == []
    assert session.memory_warnings

    def read_summary(server, native, params, *, timeout_seconds, on_result):
        on_result(params, 'invalid response')
        return 'invalid response'

    with patch.object(monitor.mcp_client, 'call_tool', side_effect=read_summary):
        output = monitor.call(session, 'read_runtime_evals', {'run_id': 'a' * 32})
    assert output == 'invalid response'
    assert 'sections' not in session.operator_progress
