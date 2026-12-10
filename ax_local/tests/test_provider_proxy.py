import io
import json
import unittest
from contextlib import redirect_stderr
from http.client import IncompleteRead
from urllib.error import URLError
from unittest.mock import Mock, patch

from ax_local.config import AX_CONFIG
from ax_local.api.provider_proxy import dispatch_request, make_upstream_request, resolve_provider, start_proxy
from popot_agents.runtime_config import RUNTIME


class ProviderProxyTests(unittest.TestCase):
    def test_shorter_or_missing_retry_hint_does_not_shorten_active_cooldown(self):
        from ax_local.api.provider_proxy import Provider, ProviderCooldown
        provider = Provider('sophea', 'qwen4-max:free', 'https://cloud.test/v1', 'key')
        cooldown = ProviderCooldown()
        with patch('ax_local.api.provider_proxy.time.monotonic', return_value=10) as clock:
            with patch('ax_local.api.provider_proxy.time.time', return_value=0):
                cooldown.record(provider, 'Thu, 01 Jan 1970 00:00:09 GMT')
            clock.return_value = 13.2
            cooldown.record(provider, None)
            self.assertEqual(cooldown.remaining(provider), 6)
            clock.return_value = 19
            self.assertEqual(cooldown.remaining(provider), 0)
            cooldown.record(provider, None)
            self.assertEqual(cooldown.remaining(provider), 2)

    def test_sophea_rate_limit_is_shared_by_workers_using_the_same_key(self):
        from urllib import request
        from urllib.error import HTTPError
        from ax_local.api.provider_proxy import Provider

        routes = {token: Provider('sophea', 'qwen4-max:free', 'https://cloud.test/v1', key)
                  for token, key in [('worker1', 'shared'), ('worker2', 'shared'), ('worker3', 'other')]}
        proxy = start_proxy(routes, host='127.0.0.1', port=0)
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        endpoint = f'http://127.0.0.1:{proxy.server_port}/v1/chat/completions'
        original = request.urlopen
        upstream = []

        def opened(call, **kwargs):
            if call.full_url == endpoint:
                return original(call, **kwargs)
            upstream.append(call.get_header('Authorization'))
            if len(upstream) == 1:
                raise HTTPError(call.full_url, 429, 'limited', {'Retry-After': '45'}, io.BytesIO())
            response = io.BytesIO(b'{}')
            response.status = 200
            return response

        with patch('ax_local.api.provider_proxy.request.urlopen', side_effect=opened):
            for token in routes:
                req = request.Request(endpoint, data=b'{"model":"qwen4-max:free"}',
                                      headers={'Authorization': 'Bearer ' + token})
                if token == 'worker3':
                    with request.urlopen(req, timeout=2) as result:
                        self.assertEqual(result.status, 200)
                else:
                    with self.assertRaises(HTTPError) as failure:
                        request.urlopen(req, timeout=2)
                    with failure.exception as result:
                        self.assertEqual(result.code, 429)
                        self.assertTrue(0 < int(result.headers['Retry-After']) <= 45)
        self.assertEqual(upstream, ['Bearer shared', 'Bearer other'])

    def test_retry_after_hint_reaches_worker_without_other_upstream_headers_or_body(self):
        from urllib import request
        from urllib.error import HTTPError
        from ax_local.api.provider_proxy import Provider

        proxy = start_proxy({'capability': Provider('cloud', 'model', 'https://cloud.test/v1', 'secret')},
                            host='127.0.0.1', port=0)
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        endpoint = f'http://127.0.0.1:{proxy.server_port}/v1/chat/completions'
        original = request.urlopen
        for code, hint, expected in [
                (429, '12', '12'), (503, '12', '12'),
                (429, 'Wed, 18 Nov 2026 12:00:00 GMT', 'Wed, 18 Nov 2026 12:00:00 GMT'),
                (503, 'secret\r\nSet-Cookie: secret', None), (429, 'secret', None)]:
            def opened(call, **kwargs):
                if call.full_url == endpoint:
                    return original(call, **kwargs)
                raise HTTPError(call.full_url, code, 'unavailable',
                    {'Retry-After': hint, 'Set-Cookie': 'secret'}, io.BytesIO(b'{"apiKey":"secret"}'))
            with self.subTest(code=code, hint=hint), patch('ax_local.api.provider_proxy.request.urlopen', side_effect=opened):
                call = request.Request(endpoint, data=b'{"model":"model"}',
                                       headers={'Authorization': 'Bearer capability'})
                with self.assertRaises(HTTPError) as failure:
                    request.urlopen(call, timeout=2)
                self.assertEqual(failure.exception.code, code)
                self.assertEqual(failure.exception.headers.get('Retry-After'), expected)
                self.assertIsNone(failure.exception.headers.get('Set-Cookie'))
                self.assertEqual(failure.exception.read(), b'{}')
                failure.exception.close()

    def test_real_proxy_binds_upstream_to_profile_token_even_with_identical_models(self):
        from urllib import request
        from urllib.error import HTTPError
        from ax_local.api.provider_proxy import Provider

        routes = {
            'cloud-capability': Provider('cloud', 'same-model', 'https://cloud.test/v1', 'cloud-key'),
            'local-capability': Provider('local', 'same-model', 'http://local.test/v1', None),
        }
        proxy = start_proxy(routes, host='127.0.0.1', port=0)
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        endpoint = f'http://127.0.0.1:{proxy.server_port}'
        original_urlopen = request.urlopen
        upstream_calls = []

        def open_request(call, **kwargs):
            if call.full_url.startswith(endpoint):
                return original_urlopen(call, **kwargs)
            upstream_calls.append(call)
            response = io.BytesIO(b'{"choices":[]}')
            response.status = 200
            return response

        with patch('ax_local.api.provider_proxy.request.urlopen', side_effect=open_request):
            for token, provider in routes.items():
                call = request.Request(endpoint + '/v1/chat/completions',
                    data=b'{"model":"same-model"}', headers={'Authorization': 'Bearer ' + token})
                with request.urlopen(call, timeout=2) as response:
                    self.assertEqual(response.status, 200)
                self.assertEqual(upstream_calls[-1].full_url, provider.base_url + '/chat/completions')
                self.assertEqual(upstream_calls[-1].get_header('Authorization'),
                                 'Bearer cloud-key' if provider.name == 'cloud' else None)
            for path, token, model, status in (
                    ('/v1/chat/completions', 'invalid', 'same-model', 401),
                    ('/v1/chat/completions', 'cloud-capability', 'other-model', 400),
                    ('/providers/local/v1/chat/completions', 'cloud-capability', 'same-model', 404)):
                call = request.Request(endpoint + path, data=json.dumps({'model': model}).encode(),
                                       headers={'Authorization': 'Bearer ' + token})
                with self.assertRaises(HTTPError) as failure:
                    request.urlopen(call, timeout=2)
                self.assertEqual(failure.exception.code, status)
                failure.exception.close()
            self.assertEqual(len(upstream_calls), 2)

    def test_proxy_forwards_only_valid_correlation_ids(self):
        from ax_local.api.provider_proxy import Provider
        selected=Provider('cloud','model','https://gateway.test/v1',None)
        with patch('ax_local.api.provider_proxy.request.urlopen') as opened:
            opened.return_value.__enter__.return_value.status=200
            opened.return_value.__enter__.return_value.read.return_value=b'{}'
            dispatch_request({'capability':selected},'/v1/chat/completions','Bearer capability',
                b'{"model":"model"}',correlation={'X-Popot-Session-Id':'a'*16,
                    'X-Popot-Run-Id':'b'*32,'X-Popot-Root-Session-Id':'c'*16,
                    'X-Popot-Request-Id':'d'*32,
                    'Cookie':'secret','X-Popot-Other':'unsupported'})
            headers={k.lower():v for k,v in opened.call_args.args[0].header_items()}
            self.assertEqual(headers['x-popot-session-id'],'a'*16)
            self.assertEqual(headers['x-popot-run-id'],'b'*32)
            self.assertEqual(headers['x-popot-root-session-id'],'c'*16)
            self.assertEqual(headers['x-popot-request-id'],'d'*32)
            self.assertNotIn('cookie',headers)
            self.assertNotIn('x-popot-other',headers)
            dispatch_request({'capability':selected},'/v1/chat/completions','Bearer capability',
                b'{"model":"model"}',correlation={'X-Popot-Session-Id':'invalid'})
            self.assertIsNone(opened.call_args.args[0].get_header('X-popot-session-id'))

    def test_timeout_is_logged_without_secrets_and_returns_gateway_timeout(self):
        selected = resolve_provider('openrouter', 'example/model', self.profiles,
                                    {'OPENROUTER_API_KEY': 'private-key'})
        for failure in (TimeoutError('private-key'), URLError(TimeoutError('private-key'))):
            with self.subTest(failure=type(failure).__name__), \
                 patch('ax_local.api.provider_proxy.request.urlopen', side_effect=failure) as call, \
                 redirect_stderr(io.StringIO()) as logs:
                status, _ = dispatch_request({'capability': selected}, '/v1/chat/completions',
                                             'Bearer capability', b'{"model":"example/model"}')
                self.assertEqual(status, 504)
                self.assertLess(call.call_args.kwargs['timeout'],
                                RUNTIME['timeouts']['model_request_seconds'])
                call.assert_called_once()
                event = json.loads(logs.getvalue())
                self.assertEqual(event['event'], 'model_upstream_timeout')
                self.assertEqual(event['provider'], 'openrouter')
                self.assertNotIn('private-key', logs.getvalue())
                self.assertNotIn('capability', logs.getvalue())

    def test_interrupted_upstream_response_returns_retryable_gateway_error(self):
        selected = resolve_provider('openrouter', 'example/model', self.profiles,
                                    {'OPENROUTER_API_KEY': 'fixture-key'})
        for failure in (IncompleteRead(b'{'), None):
            response = io.BytesIO(b'{')
            response.status = 200
            response.length = 5  # HTTPResponse.read(size) can hit EOF without raising.
            with self.subTest(failure=failure), \
                 patch('ax_local.api.provider_proxy.request.urlopen', return_value=response,
                       side_effect=failure), redirect_stderr(io.StringIO()) as logs:
                result = dispatch_request({'capability': selected}, '/v1/chat/completions',
                                          'Bearer capability', b'{"model":"example/model"}')
                self.assertEqual(result, (502, b'{}'))
                self.assertEqual(json.loads(logs.getvalue())['event'], 'model_upstream_error')

    def test_proxy_handles_disconnected_client_at_headers_or_body(self):
        with patch('ax_local.api.provider_proxy.ThreadingHTTPServer') as server, \
             patch('ax_local.api.provider_proxy.threading.Thread'):
            start_proxy({'capability': Mock()})
        handler_class = server.call_args.args[1]
        for stage in ('end_headers', 'write'):
            with self.subTest(stage=stage):
                handler = handler_class.__new__(handler_class)
                handler.send_response = Mock()
                handler.send_header = Mock()
                handler.end_headers = Mock()
                handler.wfile = Mock()
                target = handler.end_headers if stage == 'end_headers' else handler.wfile.write
                target.side_effect = BrokenPipeError()
                handler._reply(504, b'{}')
                self.assertTrue(handler.close_connection)

    def setUp(self):
        self.profiles = {
            "openrouter": {
                "session_mode": "http",
                "environment": {
                    "HARNESS_BASE_URL": "https://openrouter.ai/api/v1",
                    "HARNESS_API_KEY_ENV": "OPENROUTER_API_KEY",
                },
            },
            "ollama_local": {
                "session_mode": "http",
                "environment": {"HARNESS_BASE_URL": "http://host.docker.internal:11434/v1"},
            },
            "nous": {
                "session_mode": "http",
                "environment": {
                    "HARNESS_BASE_URL": "https://inference-api.nousresearch.com/v1",
                    "HARNESS_API_KEY_ENV": "NOUS_API_KEY",
                },
            },
            "nvidia_nim": {
                "session_mode": "http",
                "environment": {
                    "HARNESS_BASE_URL": "https://integrate.api.nvidia.com/v1",
                    "HARNESS_API_KEY_ENV": "NVIDIA_API_KEY",
                },
            },
            "ollama_claude_local": {"session_mode": "cli"},
        }

    def test_resolves_configured_provider_and_model_without_inventing_key(self):
        selected = resolve_provider("openrouter", "example/model", self.profiles,
                                    {"OPENROUTER_API_KEY": "private-key"})
        self.assertEqual(selected.name, "openrouter")
        self.assertEqual(selected.model, "example/model")
        self.assertEqual(selected.base_url, "https://openrouter.ai/api/v1")
        self.assertEqual(selected.api_key, "private-key")
        with self.assertRaises(ValueError):
            resolve_provider("openrouter", "example/model", self.profiles, {})

    def test_proxy_request_uses_selected_upstream_and_key(self):
        selected = resolve_provider("openrouter", "example/model", self.profiles,
                                    {"OPENROUTER_API_KEY": "private-key"})
        body = b'{"model":"example/model","messages":[]}'
        request = make_upstream_request(selected, body)
        self.assertEqual(request.full_url,
                         "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer private-key")
        self.assertEqual(request.data, body)

    def test_proxy_rejects_another_model(self):
        selected = resolve_provider("ollama_local", "local-model", self.profiles, {})
        with self.assertRaises(ValueError):
            make_upstream_request(selected, b'{"model":"other","messages":[]}')

    def test_sophea_forwards_tools_without_unsupported_response_format(self):
        from ax_local.api.provider_proxy import Provider
        for name, model, url in [('sophea', 'qwen4-max:free', 'https://platform.sophea.ai/api/v1'),
                                 ('omniroute_free', 'ax-free', 'https://omniroute:20128/v1')]:
            with self.subTest(model=model):
                selected = Provider(name, model, url, 'test-key')
                body = {'model': model, 'tools': [{'type': 'function'}],
                        'messages': [{'role': 'user', 'content': 'Return JSON'}]}
                payload = dict(body, response_format={'type': 'json_object'}, reasoning_effort='max')
                call = make_upstream_request(selected, json.dumps(payload).encode())
                self.assertEqual(json.loads(call.data), dict(body, reasoning_effort='xhigh'))

    def test_sophea_qwen_uses_accepted_effort_for_new_and_saved_chats(self):
        from pathlib import Path

        profiles = json.loads((Path(__file__).resolve().parents[2] / 'config/agents.json').read_text())
        model = 'qwen4-max:free'
        selected = resolve_provider('sophea', model, profiles, {'SOPHEA_API_KEY': 'test-key'})
        with self.subTest(source='new profile'):
            self.assertEqual(profiles['sophea']['model_parameters']['reasoning_effort'], 'high')
        for effort in ('max', 'none', 'low', 'high', 'xhigh'):
            with self.subTest(saved_effort=effort):
                payload = {'model': model, 'messages': [], 'reasoning_effort': effort}
                call = make_upstream_request(selected, json.dumps(payload).encode())
                self.assertEqual(json.loads(call.data), {**payload, 'reasoning_effort': 'xhigh' if effort == 'max' else effort})

    def test_sophea_qwen4_35b_omits_unsupported_reasoning_control(self):
        from ax_local.api.provider_proxy import Provider
        cases = [('sophea', 'qwen4-35b-a3b:free', 'https://platform.sophea.ai/api/v1'),
                 ('omniroute_free', 'sophea/qwen4-35b-a3b:free', 'https://omniroute:20128/v1')]
        for profile, model, url in cases:
            with self.subTest(profile=profile):
                selected = Provider(profile, model, url, 'test-key')
                body = {'model': model, 'messages': [], 'max_tokens': 8192, 'tools': [{'type': 'function'}]}
                call = make_upstream_request(selected, json.dumps({**body, 'reasoning_effort': 'high',
                    'response_format': {'type': 'json_object'}}).encode())
                self.assertEqual(json.loads(call.data), body)

    def test_other_http_providers_use_their_own_endpoints_and_keys(self):
        for name, key_name, endpoint in (
            ("nous", "NOUS_API_KEY", "https://inference-api.nousresearch.com/v1"),
            ("nvidia_nim", "NVIDIA_API_KEY", "https://integrate.api.nvidia.com/v1"),
        ):
            with self.subTest(provider=name):
                selected = resolve_provider(name, "free-model", self.profiles,
                                            {key_name: "provider-key"})
                self.assertEqual(selected.base_url, endpoint)
                self.assertEqual(selected.api_key, "provider-key")

    def test_cli_profile_is_not_silently_routed_to_ollama(self):
        with self.assertRaisesRegex(ValueError, "no HTTP chat endpoint"):
            resolve_provider("ollama_claude_local", "local-model", self.profiles, {})

    def test_proxy_authenticates_capability_and_keeps_provider_key_upstream(self):
        selected = resolve_provider("openrouter", "example/model", self.profiles,
                                    {"OPENROUTER_API_KEY": "private-key"})

        class UpstreamResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self, _limit):
                return b'{"choices":[{"message":{"content":"ok"}}]}'

        body = json.dumps({"model": "example/model", "messages": []}).encode()
        with patch("ax_local.api.provider_proxy.request.urlopen", return_value=UpstreamResponse()) as upstream:
            status, _ = dispatch_request({"task-capability": selected}, "/v1/chat/completions",
                                         "", body)
            self.assertEqual(status, 401)
            upstream.assert_not_called()

            status, _ = dispatch_request({"task-capability": selected}, "/v1/chat/completions",
                                         "Bearer task-capability", body)
            self.assertEqual(status, 200)
            upstream_request = upstream.call_args.args[0]
            self.assertEqual(upstream_request.get_header("Authorization"),
                             "Bearer private-key")

    def test_proxy_enforces_configured_request_limit(self):
        selected = resolve_provider("ollama_local", "local-model", self.profiles, {})
        with patch.dict(AX_CONFIG["proxy"], {"max_request_bytes": 8}):
            status, _ = dispatch_request({"task-capability": selected}, "/v1/chat/completions",
                                         "Bearer task-capability", b"123456789")
        self.assertEqual(status, 413)


if __name__ == "__main__":
    unittest.main()


def test_live_routes_report_fallback_before_response_and_survive_transport_reset():
    from ax_local.api.model_routes import LiveModelRoutes
    routes = LiveModelRoutes()
    sid, request_id = 'a' * 16, 'b' * 32
    seen = []
    with routes.listen(sid, lambda raw: seen.append(json.loads(raw))) as stream:
        with routes.request(sid, request_id) as ticket:
            assert not routes.notify('wrong-ticket', '1', 'sophea/first')
            assert routes.notify(ticket, '1', 'sophea/first')
            stream.flush()  # The CLI has not delivered the worker request yet.
            assert not seen
            stream(json.dumps({'event': 'model_request', 'request_id': request_id,
                                      'round': 2, 'attempt': 1, 'model': None, 'requested_model': 'ax-free'}))
            assert routes.notify(ticket, '2', 'nvidia/second', 'http_404')
            stream.flush()
            assert seen[-1]['fallback_reason'] == 'http_404'
            assert [e['model'] for e in seen] == [None, 'sophea/first', 'nvidia/second']
            assert not routes.notify(ticket, '1', 'sophea/first')
        assert not routes.notify(ticket, '3', 'late/target')
        stream(json.dumps({'event': 'model_transport_error', 'request_id': request_id,
                                  'model': None, 'requested_model': 'ax-free'}))
        assert seen[-1]['model'] == 'nvidia/second'
        stream(json.dumps({'event': 'model_retry', 'model': None, 'requested_model': 'ax-free'}))
        assert seen[-1]['model'] == 'nvidia/second'
        stream(json.dumps({'event': 'model_response', 'request_id': request_id,
                           'model': None, 'requested_model': 'ax-free'}))
        assert seen[-1]['model'] is None
        stream(json.dumps({'event': 'turn_completed', 'model': None, 'requested_model': 'ax-free'}))
        assert seen[-1]['model'] is None
        stream(json.dumps({'event': 'model_request', 'request_id': 'd' * 32,
                                  'model': None, 'requested_model': 'ax-free'}))
        assert seen[-1]['model'] is None


def test_proxy_delivers_gateway_callback_while_the_completion_is_pending():
    from concurrent.futures import ThreadPoolExecutor
    from http.client import HTTPResponse
    import socket
    import tempfile
    import threading
    from urllib import request
    from ax_local.api.model_routes import LiveModelRoutes, RouteNotificationServer
    from ax_local.api.provider_proxy import Provider

    routes = LiveModelRoutes()
    # Unix socket paths have a low platform limit. Keep the fixture path short.
    socket_directory = tempfile.TemporaryDirectory(dir='/tmp')
    callback = RouteNotificationServer(socket_directory.name + '/routes.sock', routes)
    callback.start()
    provider = Provider('omniroute_free', 'ax-free', 'http://gateway.test/v1', 'fixture')
    proxy = start_proxy({'worker': provider}, host='127.0.0.1', port=0, model_routes=routes)
    endpoint = f'http://127.0.0.1:{proxy.server_port}/v1/chat/completions'
    original = request.urlopen
    dispatched, release = threading.Event(), threading.Event()
    target, sid, rid = 'sophea/qwen4-max:free', 'a' * 16, 'c' * 32

    def notify(ticket, index, model, reason):
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(2)
            connection.connect(str(callback.path))
            connection.sendall(('POST /internal/model-route HTTP/1.1\r\n'
                                'Host: localhost\r\nContent-Length: 0\r\n'
                                f'X-Popot-Route-Ticket: {ticket}\r\nX-Popot-Route-Index: {index}\r\n'
                                f'X-Popot-Model: {model}\r\nX-Popot-Route-Reason: {reason}\r\n\r\n').encode())
            with HTTPResponse(connection) as response:
                response.begin()
                return response.status

    def upstream(call, **kwargs):
        if call.full_url != provider.base_url + '/chat/completions':
            return original(call, **kwargs)
        ticket = call.get_header('X-popot-route-ticket')
        assert ticket
        assert ticket != 'untrusted'
        assert notify('unknown', '1', 'other/first', 'initial') == 404
        assert notify(ticket, '1', 'other/first', 'initial') == 204
        assert notify(ticket, '2', target, 'http_404') == 204
        dispatched.set()
        assert release.wait(4)
        response = io.BytesIO(b'{}')
        response.status = 200
        response.headers = {'X-Popot-Model': target, 'X-Popot-Route': 'other/first,' + target,
                            'X-Popot-Route-Reasons': 'initial,http_404'}
        return response

    events = []
    try:
        with routes.listen(sid, lambda message: events.append(json.loads(message))) as stream, \
                patch('urllib.request.urlopen', side_effect=upstream), ThreadPoolExecutor(1) as pool:
            stream(json.dumps({'event': 'model_request', 'model': None,
                'request_id': rid, 'requested_model': 'ax-free'}))
            call = request.Request(endpoint, data=b'{"model":"ax-free"}', headers={
                'Authorization': 'Bearer worker', 'X-Popot-Session-Id': sid,
                'X-Popot-Request-Id': rid, 'X-Popot-Route-Ticket': 'untrusted'})
            future = pool.submit(original, call, timeout=8)
            try:
                assert dispatched.wait(3)
                stream.flush()
                assert not future.done()
                assert [(e['event'], e['model']) for e in events] == [
                    ('model_request', None), ('model_route', 'other/first'), ('model_route', target)]
                assert events[-1]['fallback_reason'] == 'http_404'
            finally:
                release.set()
            with future.result() as response:
                assert response.getheader('X-Popot-Model') == target
                assert response.getheader('X-Popot-Route-Reasons') == 'initial,http_404'
                assert response.getheader('X-Popot-Route-Ticket') is None
    finally:
        proxy.shutdown()
        proxy.server_close()
        callback.shutdown()
        callback.server_close()
        assert not callback.path.exists()
        socket_directory.cleanup()


def test_optimizer_routes_are_matched_by_cycle_and_reset_for_each_model_call():
    from ax_local.api.model_routes import LiveModelRoutes
    routes = LiveModelRoutes()
    events = []
    sid, cycle = 'a' * 16, 'b' * 32
    with routes.listen(sid, lambda raw: events.append(json.loads(raw))) as stream:
        stream(json.dumps({'event': 'harness2_started', 'request_id': cycle, 'model': None}))
        for char, group in [('c', cycle), ('d', 'e' * 32), ('f', cycle)]:
            with routes.request(sid, char * 32, cycle=group, requested='ax-free') as ticket:
                assert routes.notify(ticket, '1', f'provider/{char}')
                stream.flush()
        assert [(event['model'], event['request_id']) for event in events[1:]] == [
            ('provider/c', 'c' * 32), ('provider/f', 'f' * 32)]


def test_route_headers_fall_back_to_native_model_without_trusting_invalid_history():
    from ax_local.api.provider_proxy import Provider, copy_route_headers

    provider = Provider('omniroute_free', 'nvidia/model', 'https://gateway.test/v1', None)
    for headers, expected in (
        ({'X-OmniRoute-Provider': 'nvidia', 'X-OmniRoute-Model': 'nvidia/model'}, {'X-Popot-Model': 'nvidia/model'}),
        ({'X-OmniRoute-Provider': 'nvidia', 'X-OmniRoute-Model': 'other'}, {'X-Popot-Model': 'nvidia/other'}),
        ({'X-Popot-Model': 'alias', 'X-Popot-Route': 'alias'}, {}),
        ({'X-Popot-Route': 'nvidia/model', 'X-Popot-Route-Reasons': 'initial,unknown',
          'X-Popot-Route-Index': '1x'}, {'X-Popot-Route': 'nvidia/model'}),
    ):
        result = {}
        copy_route_headers(provider, headers, result)
        assert result == expected


def test_route_stream_preserves_child_events_and_deduplicates_current_route():
    from ax_local.api.model_routes import LiveModelRoutes

    events = []
    sid, rid = 'a' * 16, 'b' * 32
    routes = LiveModelRoutes()
    def emit(message):
        events.append(json.loads(message))
    with routes.listen(sid, emit) as stream:
        with routes.request(sid, 'invalid') as ticket:
            assert ticket is None
        assert not routes.notify('none', '0', 'not-a-leaf')
        stream(json.dumps({'event': 'harness2_started', 'request_id': rid}))
        stream(json.dumps({'event': 'tool_started', 'agent_session_id': 'child', 'model': None}))
        leaf = {'event': 'model_route', 'request_id': rid, 'model': 'nvidia/leaf', 'route_index': 2}
        stream(json.dumps(leaf))
        stream(json.dumps(leaf))
        stream(json.dumps({'event': 'harness2_completed', 'request_id': rid}))
        assert stream.target is None
    assert [(event['event'], event.get('model')) for event in events] == [
        ('harness2_started', None), ('tool_started', None), ('model_route', 'nvidia/leaf'),
        ('harness2_completed', 'nvidia/leaf')]


def test_route_listener_leaves_replacement_registered():
    from ax_local.api.model_routes import LiveModelRoutes

    routes = LiveModelRoutes()
    sid = 'a' * 16
    with routes.listen(sid, lambda _e: None):
        route = routes.listen(sid, lambda _e: None)
        current = route.__enter__()
    try:
        assert routes.streams[sid] is current
    finally:
        route.__exit__(None, None, None)


def test_route_socket_replaces_stale_path_and_accepts_repeated_cleanup():
    import socket
    import tempfile
    from ax_local.api.model_routes import LiveModelRoutes, RouteNotificationServer

    with tempfile.TemporaryDirectory(dir='/tmp') as root:
        path = root + '/routes.sock'
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(path)
        receiver = RouteNotificationServer(path, LiveModelRoutes())
        receiver.server_close()
        receiver.server_close()


def test_late_live_notification_does_not_overwrite_newer_reported_target():
    from ax_local.api.model_routes import LiveModelRoutes

    routes = LiveModelRoutes()
    sid, rid = 'a' * 16, 'b' * 32
    events = []
    with routes.listen(sid, events.append) as stream:
        stream(json.dumps({'event': 'model_request', 'request_id': rid}))
        stream(json.dumps({'event': 'model_route', 'request_id': rid, 'route_index': 2, 'model': 'nvidia/latest'}))
        with routes.request(sid, rid) as ticket:
            assert routes.notify(ticket, '1', 'nvidia/earlier', 'initial')
            stream.flush()
    assert stream.target == 'nvidia/latest'
    assert len(events) == 2


def test_sophea_cooldown_without_header_sink_still_avoids_upstream_request():
    from ax_local.api.provider_proxy import Provider, ProviderCooldown

    provider = Provider('sophea', 'qwen4-max:free', 'https://provider.test/v1', None)
    cooldown = ProviderCooldown()
    cooldown.record(provider, '45')
    with patch('urllib.request.urlopen') as upstream:
        status, _ = dispatch_request({'fixture': provider}, '/v1/chat/completions',
                                     'Bearer fixture', b'{"model":"qwen4-max:free"}', cooldown=cooldown)
    assert status == 429
    upstream.assert_not_called()


def test_proxy_reports_transport_exception_to_the_open_span():
    import pytest
    from ax_local.api.provider_proxy import Provider, _dispatch_observed

    provider = Provider('direct', 'requested', 'https://provider.test/v1', None)
    tracer, dispatch = Mock(), Mock(side_effect=RuntimeError('unexpected transport error'))
    span = tracer.model_span.return_value
    for observer in (tracer, None):
        with pytest.raises(RuntimeError, match='unexpected transport error'):
            _dispatch_observed(dispatch, provider, b'{}', {}, observer, None)
    span.model_result.assert_called_once_with(502, b'{}')
