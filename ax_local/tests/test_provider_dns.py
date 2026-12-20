import io
import socket
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from urllib.error import URLError

import pytest

from ax_local.api import provider_proxy as proxy


@pytest.mark.parametrize('recovers', [False, True])
def test_parent_and_child_share_one_dns_recovery(recovers):
    now = [0.]
    budget = proxy.ProviderDnsBudget(clock=lambda: now[0])
    provider = proxy.Provider('ollama_cloud', 'model', 'https://ollama.com/v1', None)
    root, run = 'a' * 16, 'b' * 32

    def send(session, run_id=run):
        headers = {}
        status, _ = proxy.dispatch_request({'token': provider}, '/v1/chat/completions',
            'Bearer token', b'{"model":"model"}', dns_budget=budget, response_headers=headers,
            correlation={'X-Popot-Root-Session-Id': root, 'X-Popot-Run-Id': run_id,
                         'X-Popot-Session-Id': session})
        return status, headers

    def success():
        response = io.BytesIO(b'{"choices":[]}')
        response.status = 200
        return response

    failed = URLError(socket.gaierror(-5, 'No address associated with hostname'))
    started, release = Event(), Event()
    def attempt(*args, **kwargs):
        if upstream.call_count == 4:
            started.set()
            assert release.wait(5)
            if recovers:
                return success()
        if upstream.call_count > 4:
            return success()
        raise failed

    with patch.object(proxy.request, 'urlopen', side_effect=attempt) as upstream:
        child = 'c' * 16
        assert send(child)[0] == send(child)[0] == 502
        status, headers = send(root)
        assert status == 503
        assert int(headers['Retry-After']) > 0
        assert send(child)[0] == 503
        assert upstream.call_count == 3
        now[0] += int(headers['Retry-After'])
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(send, root)
            assert started.wait(5)
            try:
                assert send(child)[0] == 503
                assert upstream.call_count == 4
            finally:
                release.set()
            status, headers = result.result(5)
        if recovers:
            assert status == 200
            assert send(child)[0] == 200
        else:
            assert status == 502
            assert headers['X-Popot-DNS'] == 'blocked'
            assert send(child) == (502, headers)
            assert upstream.call_count == 4
        assert send(root, 'd' * 32)[0] == 200


def test_worker_preserves_checkpoint_and_stops_on_terminal_dns_response(monkeypatch):
    from urllib.error import HTTPError

    from popot_agents.worker.pi_session import run_session

    state = {}
    monkeypatch.setenv('HARNESS_BASE_URL', 'http://proxy.test/v1')
    monkeypatch.setenv('HARNESS_MODEL', 'model')
    failure = HTTPError('http://proxy.test', 502, 'Bad Gateway',
                        {'X-Popot-DNS': 'blocked'}, io.BytesIO(b'{}'))
    with patch('popot_agents.worker.model_transport.request.urlopen', side_effect=failure) as call:
        run_session('answer', {}, state=state, timeout_seconds=120)
    assert call.call_count == 1
    assert state['outcome']['status'] == 'blocked'
    assert state['outcome']['reason'] == 'provider_dns_unavailable'
    assert state['messages']


def test_http_502_from_provider_does_not_spend_dns_budget():
    from urllib.error import HTTPError

    budget = proxy.ProviderDnsBudget()
    provider = proxy.Provider('direct', 'model', 'https://example.test/v1', None)
    correlation = {'X-Popot-Root-Session-Id': 'c' * 16, 'X-Popot-Run-Id': 'e' * 32}
    def bad_gateway(*args, **kwargs):
        raise HTTPError(provider.base_url, 502, '', {}, io.BytesIO())

    with patch.object(proxy.request, 'urlopen', side_effect=bad_gateway) as upstream:
        for _ in range(5):
            headers = {}
            status, _ = proxy.dispatch_request({'token': provider}, '/v1/chat/completions',
                'Bearer token', b'{"model":"model"}', dns_budget=budget, response_headers=headers,
                correlation=correlation)
            assert status == 502
            assert 'X-Popot-DNS' not in headers
    assert upstream.call_count == 5


@pytest.mark.parametrize('recovers', [False, True])
def test_parent_turn_uses_last_shared_dns_attempt_and_records_its_outcome(monkeypatch, recovers):
    import json
    from urllib import request

    from popot_agents import tools
    from popot_agents.worker.pi_session import run_session

    root, run = 'a' * 16, 'b' * 32
    now = [5.]
    budget = proxy.ProviderDnsBudget(clock=lambda: now[0])
    provider = proxy.Provider('test', 'model', 'https://provider.test/v1', None)
    report = {'status': 'completed', 'answer': 'OK', 'evidence': [], 'remaining_work': [], 'errors': []}
    response = io.BytesIO(json.dumps({'choices': [{'message': {'content': json.dumps(report)}}]}).encode())
    response.status = 200
    dns = URLError(socket.gaierror(-2, 'Name or service not known'))
    write = {'id': 'write1', 'type': 'function', 'function': {'name': 'write_file',
             'arguments': json.dumps({'path': 'result.txt', 'content': 'delivered once'})}}
    initial = io.BytesIO(json.dumps({'choices': [{'message': {'tool_calls': [write]}}]}).encode())
    initial.status = 200
    network = [initial, dns, dns, dns, response if recovers else dns]
    real_open = request.urlopen
    attempts = []
    parent_messages = []

    def upstream_or_proxy(call, **kwargs):
        if call.host != 'provider.test':
            return real_open(call, **kwargs)
        attempts.append(call.get_header('X-popot-session-id'))
        if attempts[-1] == root:
            parent_messages.append(json.loads(call.data)['messages'])
        item = network.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    with patch.object(proxy, 'ProviderDnsBudget', return_value=budget):
        server = proxy.start_proxy({'test-token': provider}, host='127.0.0.1', port=0)
    try:
        base = f'http://127.0.0.1:{server.server_port}/v1'
        monkeypatch.setenv('HARNESS_BASE_URL', base)
        monkeypatch.setenv('HARNESS_CHAT_ID', root)
        monkeypatch.setenv('HARNESS_MODEL', 'model')
        monkeypatch.setenv('HARNESS_API_KEY_ENV', 'TEST_PROVIDER_KEY')
        monkeypatch.setenv('TEST_PROVIDER_KEY', 'test-token')
        state = {}
        def pause(seconds):
            now[0] += seconds
        child = 'c' * 16
        execute_tool = tools.execute_tool

        def perform_write(name, arguments, allowed, **kwargs):
            result = execute_tool(name, arguments, allowed, **kwargs)
            for _ in range(2):
                call = request.Request(base + '/chat/completions', b'{"model":"model"}', {
                    'Authorization': 'Bearer test-token', 'X-Popot-Root-Session-Id': root,
                    'X-Popot-Run-Id': run, 'X-Popot-Session-Id': child})
                with pytest.raises(request.HTTPError) as failure:
                    real_open(call, timeout=5)
                failure.value.close()
            return result
        with patch.object(request, 'urlopen', side_effect=upstream_or_proxy), \
                patch('popot_agents.worker.model_transport.time.sleep', side_effect=pause), \
                patch('popot_agents.tools.execute_tool', side_effect=perform_write) as writes:
            run_session('Save the result', {'tools': ['write_file']}, state=state, timeout_seconds=120,
                     run_context={'run_id': run, 'root_session_id': root})
        assert attempts == [root, child, child, root, root]
        assert parent_messages[1] == parent_messages[2]
        assert [m.get('tool_call_id') for m in parent_messages[2] if m['role'] == 'tool'] == ['write1']
        writes.assert_called_once()
        assert (tools.WORKSPACE_ROOT / 'result.txt').read_text() == 'delivered once'
        assert state['outcome']['status'] == ('completed' if recovers else 'blocked')
        if not recovers:
            assert state['outcome']['reason'] == 'provider_dns_unavailable'
    finally:
        server.shutdown()
        server.server_close()
