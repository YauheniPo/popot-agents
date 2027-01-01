"""AX workers can read public sources without receiving a provider credential."""

import json
from unittest.mock import patch

import pytest

from ax_local.api.ax_runner import AxAgentRunner
from ax_local.api.provider_proxy import start_proxy
from ax_local.api.web_access import WebAccess
from popot_agents.tools import ToolExecutionError, ToolInputError, command_env, execute_tool


@pytest.fixture
def web(monkeypatch):
    access = WebAccess('private-provider-key')
    server = start_proxy({}, host='127.0.0.1', port=0, web=access)
    monkeypatch.setenv('HARNESS_BASE_URL', f'http://127.0.0.1:{server.server_port}/v1')
    monkeypatch.setenv('AX_WEB_TOKEN', access.token)
    monkeypatch.setattr('ax_local.api.web_access.getaddrinfo',
                        lambda *args: [(None, None, None, None, ('1.1.1.1', 443))])
    try:
        with patch('ax_local.api.web_access.HTTPSConnection') as connect:
            upstream = connect.return_value
            response = upstream.getresponse.return_value
            response.status = 200
            yield connect, upstream, response
    finally:
        server.shutdown()
        server.server_close()


def test_web_grant_is_private_and_missing_credentials_hide_tools():
    runner = AxAgentRunner(image='worker@sha256:' + 'b' * 64, model='test', base_url='http://proxy/v1',
                           tool_mode=False)
    role = {'tools': ['web_search', 'web_fetch'], 'permissions': {'internet': True}}
    try:
        def launch(config):
            env = runner.worker_launch('a' * 16, config)['env']
            return env, json.loads(env['HARNESS_ROLE_JSON'])['tools']
        assert not set(role['tools']) & set(launch(role)[1])
        runner.web_token = 'private-web-grant'
        env, offered = launch(role)
        assert env['AX_WEB_TOKEN'] == runner.web_token
        assert set(role['tools']) <= set(offered)
        assert runner.web_token not in json.dumps(runner.task_manifest('a' * 16, role))
        for restricted in ({'tools': []}, {'tools': [], 'permissions': {'internet': True}},
                           {**role, 'permissions': {}}, {**role, '_ax_harness2_probe': True},
                           {**role, '_ax_delegation': {'consultation': True}},
                           {**role, '_ax_delegation': {'stage': 'pr_readiness'}}):
            env, offered = launch(restricted)
            assert 'AX_WEB_TOKEN' not in env
            assert not set(role['tools']) & set(offered)
    finally:
        runner.shutdown_worker_queue()


def test_web_tools_use_only_the_api_grant_and_fixed_upstream(web):
    connect, upstream, response = web
    assert 'AX_WEB_TOKEN' not in command_env()
    page = 'https://docs.example.org/status'
    response.read.return_value = json.dumps({'results': [{'title': 'Status', 'url': page, 'content': 'Incident'}]}).encode()
    answer = json.loads(execute_tool('web_search', {'query': 'public service health', 'max_results': 2}, ['web_search']))
    assert answer['results'][0]['url'] == page
    assert connect.call_args.args[0] == 'ollama.com'
    args, kwargs = upstream.request.call_args
    assert args[:2] == ('POST', '/api/web_search')
    assert json.loads(kwargs['body']) == {'query': 'public service health', 'max_results': 2}
    assert kwargs['headers']['Authorization'] == 'Bearer private-provider-key'
    response.read.return_value = json.dumps({'title': 'Status', 'content': 'start ' + 'x' * 50000, 'links': []}).encode()
    first = json.loads(execute_tool('web_fetch', {'url': page}, ['web_fetch']))
    assert first['url'] == page
    assert first['content'].startswith('start ')
    assert first['next_offset'] == len(first['content'])
    last = json.loads(execute_tool('web_fetch', {'url': page, 'offset': first['next_offset']}, ['web_fetch']))
    assert first['content'] + last['content'] == 'start ' + 'x' * 50000
    assert 'next_offset' not in last
    assert upstream.request.call_args.args[:2] == ('POST', '/api/web_fetch')
    assert json.loads(upstream.request.call_args.kwargs['body']) == {'url': page}


def test_web_rejects_private_targets_secret_input_and_wrong_grants(web, monkeypatch):
    connect, _, _ = web
    for url in ('file:///tmp/secret', 'https://localhost/', 'https://127.0.0.1/', 'https://[::1]/',
                'https://service.internal/', 'https://u:p@public.example/', 'https://public.example:8080/',
                'https://docs.example.org/a b'):
        with pytest.raises(ToolInputError):
            execute_tool('web_fetch', {'url': url}, ['web_fetch'])
    with patch('ax_local.api.web_access.getaddrinfo', return_value=[
            (None, None, None, None, ('10.0.0.2', 443))]):
        with pytest.raises(ToolInputError):
            execute_tool('web_fetch', {'url': 'https://private.example.org'}, ['web_fetch'])
    monkeypatch.setenv('SAMPLE_TOKEN', 'never-forward-this')
    for args in ({'query': 'never-forward-this'}, {'query': 'q', 'max_results': True},
                 {'query': 'q', 'url': 'https://public.example'}, {'query': ''}):
        with pytest.raises(ToolInputError):
            execute_tool('web_search', args, ['web_search'])
    with pytest.raises(ToolExecutionError, match='413'):
        execute_tool('web_search', {'query': 'x' * 8192}, ['web_search'])
    monkeypatch.setenv('AX_WEB_TOKEN', 'unrelated-worker')
    with pytest.raises(ToolExecutionError, match='401'):
        execute_tool('web_search', {'query': 'health'}, ['web_search'])
    connect.assert_not_called()


@pytest.mark.parametrize('host', ['a..example.org', 'a' * 64 + '.org', 'docs.example.c', 'example.' + 'a' * 64])
def test_web_rejects_invalid_host_labels_before_dns(host):
    with patch('ax_local.api.web_access.getaddrinfo', return_value=[]) as lookup:
        body = json.dumps({'url': 'https://' + host}).encode()
        assert WebAccess('provider-only-key').request('web_fetch', body) == (400, b'{}')
        lookup.assert_not_called()


def test_api_validates_requests_even_without_worker_checks(monkeypatch):
    monkeypatch.setenv('OLLAMA_API_KEY', 'provider-only-key')
    access = WebAccess('provider-only-key')
    with patch('ax_local.api.web_access.HTTPSConnection') as connect:
        for tool, body in (('other', b'{}'), ('web_fetch', b'[]'), ('web_fetch', b'{"url":null}'),
                           ('web_search', b'x' * 8193),
                           ('web_search', b'{"query":"provider%2Donly%2Dkey"}')):
            assert access.request(tool, body) == (400, b'{}')
        connect.assert_not_called()


@pytest.mark.parametrize('missing', ['HARNESS_BASE_URL', 'AX_WEB_TOKEN'])
def test_worker_requires_both_endpoint_and_grant(monkeypatch, missing):
    monkeypatch.setenv('HARNESS_BASE_URL', 'http://proxy/v1')
    monkeypatch.setenv('AX_WEB_TOKEN', 'worker-grant')
    monkeypatch.delenv(missing)
    with patch('popot_agents.tools.request.urlopen') as send:
        with pytest.raises(ToolExecutionError, match='Public web access is unavailable'):
            execute_tool('web_search', {'query': 'health'}, ['web_search'])
        send.assert_not_called()


def test_worker_reports_proxy_timeout_without_transport_details(monkeypatch):
    monkeypatch.setenv('HARNESS_BASE_URL', 'http://proxy/v1')
    monkeypatch.setenv('AX_WEB_TOKEN', 'worker-grant')
    with patch('popot_agents.tools.request.urlopen', side_effect=TimeoutError('private endpoint')):
        with pytest.raises(ToolExecutionError) as error:
            execute_tool('web_search', {'query': 'health'}, ['web_search'])
    assert str(error.value) == 'web_search could not reach the AX web service.'


def test_web_provider_failures_are_safe_to_report(web):
    _, _, response = web
    response.status = 429
    response.read.return_value = b'private response'
    with pytest.raises(ToolExecutionError, match='429') as error:
        execute_tool('web_search', {'query': 'health'}, ['web_search'])
    assert 'private' not in str(error.value)
    response.status = 200
    for body in (b'not JSON', b'{"results":{}}', b'x' * 2_000_001):
        response.read.return_value = body
        with pytest.raises(ToolExecutionError, match='502'):
            execute_tool('web_search', {'query': 'health'}, ['web_search'])
    response.read.return_value = b'{"content":[]}'
    with pytest.raises(ToolExecutionError, match='502'):
        execute_tool('web_fetch', {'url': 'https://docs.example.org/'}, ['web_fetch'])


def test_web_response_never_echoes_the_provider_key(web):
    _, _, response = web
    response.read.return_value = b'{"content":"provider said private-provider-key"}'
    with pytest.raises(ToolExecutionError, match='502') as error:
        execute_tool('web_fetch', {'url': 'https://docs.example.org/'}, ['web_fetch'])
    assert 'private-provider-key' not in str(error.value)
