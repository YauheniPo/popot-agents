"""Opt-in verification against a disposable, network-isolated OmniRoute image."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import time
import unittest
from urllib import error, request
import uuid

from ax_local.omniroute import Api, ProvisionError, gateway_eval_models, provision


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.environ.get('AX_TEST_OMNIROUTE_LIVE') == '1',
                     'set AX_TEST_OMNIROUTE_LIVE=1 to use disposable Docker containers')
class LiveProvisionTests(unittest.TestCase):
    @classmethod
    def docker(cls, *args, **kwargs):
        result = subprocess.run(['docker', *args], capture_output=True, text=True,
                                timeout=90, **kwargs)
        if result.returncode:
            message = result.stderr[-2000:]
            for value in getattr(cls, 'env', {}).values():
                message = message.replace(value, '[redacted]')
            raise RuntimeError('Disposable Docker check failed: ' + message)
        return result.stdout.strip()

    @classmethod
    def setUpClass(cls):
        from ax_local.cluster.build_versions import BUILD_VERSIONS
        cls.versions = BUILD_VERSIONS
        cls.name = 'popot-omniroute-test-' + uuid.uuid4().hex[:10]
        cls.env = {
            'OMNIROUTE_INITIAL_PASSWORD': secrets.token_hex(24),
            'OMNIROUTE_API_KEY': 'sk-' + secrets.token_hex(24),
            'OPENROUTER_API_KEY': 'sk-test-' + secrets.token_hex(16),
            'NVIDIA_API_KEY': 'nvapi-test-' + secrets.token_hex(16),
            'OLLAMA_API_KEY': 'ollama-test-' + secrets.token_hex(16),
            'SOPHEA_API_KEY': 'fixture-sophea-' + secrets.token_hex(16),
        }
        cls.docker('run', '-d', '--name', cls.name, '--network', 'none', '-e', 'INITIAL_PASSWORD',
                   '-e', 'REQUIRE_API_KEY=true',
                   '-e', 'NODE_OPTIONS=--require=/tmp/omniroute-quota.cjs --import=/app/popot-run-cooldown.mjs',
                   '-e', 'POPOT_OMNIROUTE_RUN_COOLDOWN=1',
                   '-e', 'POPOT_MODEL_ROUTE_SOCKET=/tmp/popot-route-fixture.sock',
                   '-v', str(ROOT / 'ax_local/tests/fixtures/omniroute-quota.cjs') + ':/tmp/omniroute-quota.cjs:ro',
                   '-v', str(ROOT / 'ax_local/omniroute_run_cooldown.mjs') + ':/app/popot-run-cooldown.mjs:ro',
                   '-v', str(ROOT / 'config/omniroute/settings.json') + ':/app/popot-omniroute-settings.json:ro',
                   'diegosouzapw/omniroute:' + BUILD_VERSIONS['OMNIROUTE_VERSION'],
                   env={**os.environ, 'INITIAL_PASSWORD': cls.env['OMNIROUTE_INITIAL_PASSWORD']})
        cls.addClassCleanup(cls.docker, 'rm', '-f', cls.name)
        deadline = time.monotonic() + 90
        while True:
            ready = subprocess.run(['docker', 'exec', cls.name, 'node', 'healthcheck.mjs'],
                                   capture_output=True, timeout=10)
            if ready.returncode == 0:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('Disposable OmniRoute did not become ready')
            time.sleep(1)

    def test_bootstrap_container_repeat_policy_and_failure(self):
        command = ['run', '--rm', '--network', 'container:' + self.name,
                   '-e', 'OMNIROUTE_URL=http://127.0.0.1:20128']
        for name in self.env:
            command += ['-e', name]
        command += ['-v', str(ROOT / 'ax_local/omniroute.py') + ':/bootstrap/omniroute.py:ro',
                    '-v', str(ROOT / 'config') + ':/config:ro',
                    '-v', str(ROOT / 'evals/config.json') + ':/evals/config.json:ro',
                    self.versions['PYTHON_IMAGE'], 'python', '/bootstrap/omniroute.py',
                    '--config', '/config/omniroute/settings.json',
                    '--combos', '/config/omniroute/combos.json',
                    '--evals-config', '/evals/config.json']
        output = self.docker(*command, env={**os.environ, **self.env})
        self.assertIn('configuration verified', output)
        for secret in self.env.values():
            self.assertNotIn(secret, output)
        self.docker(*command, env={**os.environ, **self.env})
        check = ['run', '--rm', '--network', 'container:' + self.name, '-w', '/project',
                 '-e', '_AX_OMNIROUTE_INNER=1', '-e', 'PYTHONDONTWRITEBYTECODE=1']
        for name in self.env:
            check += ['-e', name]
        for path in ['ax_local/omniroute.py', 'ax_local/tests/test_omniroute_provision_live.py']:
            check += ['-v', str(ROOT / path) + ':/project/' + path + ':ro']
        check += ['-v', str(ROOT / 'config') + ':/project/config:ro',
                  '-v', str(ROOT / 'evals/config.json') + ':/project/evals/config.json:ro',
                  self.versions['PYTHON_IMAGE'], 'python', '-m', 'unittest',
                  'ax_local.tests.test_omniroute_provision_live.InnerProvisionTests']
        self.docker(*check, env={**os.environ, **self.env})


@unittest.skipUnless(os.environ.get('_AX_OMNIROUTE_INNER') == '1',
                     'executed inside the disposable gateway network namespace')
class InnerProvisionTests(unittest.TestCase):
    def test_combo_run_cooldown_keeps_fallback_order_and_isolates_runs(self):
        def completion(run, fail=False):
            prompt = 'paid-available run-cooldown-probe'
            if fail:
                prompt += ' run-cooldown-primary-failure'
            return request.Request('http://127.0.0.1:20128/v1/chat/completions',
                headers={'Authorization': 'Bearer ' + os.environ['OMNIROUTE_API_KEY'],
                         'Content-Type': 'application/json', 'X-Popot-Run-Id': run * 32,
                         'X-Popot-Root-Session-Id': 'a' * 16},
                data=json.dumps({'model': 'ax-ollama', 'max_tokens': 32,
                    'messages': [{'role': 'user', 'content': prompt}]}).encode())

        def dispatch(run, fail=False):
            with request.urlopen(completion(run, fail), timeout=30) as response:
                model = json.load(response)['choices'][0]['message']['content']
                self.assertEqual(response.headers.get('X-OmniRoute-Model'), model)
                self.assertEqual(response.headers.get('X-Popot-Model'), 'ollama-cloud/' + model)
                expected = ['ollama-cloud/deepseek-v4.1-flash:1017'] if fail else []
                self.assertEqual(response.headers.get('X-Popot-Route'), ','.join([*expected, 'ollama-cloud/' + model]))
                return model

        self.assertEqual(dispatch('b', fail=True), 'glm-5.3-flash')
        # Let the native 3-second account cooldown expire. This run must still
        # skip the recovered primary; another run must be able to use it.
        config = json.loads((ROOT / 'config/omniroute/settings.json').read_text())
        time.sleep(config['resilience']['connectionCooldown']['apikey']['baseCooldownMs'] / 1000 + 0.2)
        self.assertEqual(dispatch('b'), 'glm-5.3-flash')
        self.assertEqual(dispatch('c'), 'deepseek-v4.1-flash:1017')

        api = Api('http://127.0.0.1:20128')
        api.request('POST', '/api/auth/login', {'password': os.environ['OMNIROUTE_INITIAL_PASSWORD']})
        existing = next(c for c in api.request('GET', '/api/settings/export-json')['combos']
                        if c['name'] == 'ax-ollama')
        path = '/api/combos/' + existing['id']
        api.request('PUT', path, {'models': existing['models'][:1]})
        try:
            blocked = completion('b')
            with self.assertRaises(error.HTTPError) as failed:
                request.urlopen(blocked, timeout=30)
            with failed.exception as response:
                response.close()
                self.assertEqual(response.code, 503)
                retry_after = int(response.headers.get('Retry-After', '0'))
            self.assertGreater(retry_after, 0)
            self.assertLessEqual(retry_after, config['routing']['failedTargetCooldownSeconds'])
        finally:
            api.request('PUT', path, {'models': existing['models']})

    def test_global_compression_mode_is_inherited_after_stale_override_cleanup(self):
        api = Api('http://127.0.0.1:20128')
        api.request('POST', '/api/auth/login', {'password': os.environ['OMNIROUTE_INITIAL_PASSWORD']})
        config = json.loads((ROOT / 'config/omniroute/settings.json').read_text())
        combos = json.loads((ROOT / 'config/omniroute/combos.json').read_text())
        existing = next(c for c in api.request('GET', '/api/settings/export-json')['combos']
                        if c['name'] == 'ax-free')
        api.request('PUT', '/api/combos/' + existing['id'], {'config': {
            **existing['config'], 'compressionMode': 'ultra', 'stickyRoundRobinLimit': 7}})
        try:
            for mode in ('lite', 'off'):
                config['compression']['defaultMode'] = mode
                provision(api, config, combos, dict(os.environ))
                actual = next(c for c in api.request('GET', '/api/settings/export-json')['combos']
                              if c['name'] == 'ax-free')
                self.assertNotIn('compressionMode', actual['config'])
                self.assertEqual(actual['config']['stickyRoundRobinLimit'], 7)
                call = request.Request('http://127.0.0.1:20128/v1/chat/completions',
                    headers={'Authorization': 'Bearer ' + os.environ['OMNIROUTE_API_KEY'],
                             'Content-Type': 'application/json'},
                    data=json.dumps({'model': 'ax-free', 'max_tokens': 32,
                        'messages': [{'role': 'user', 'content': 'Check inherited compression'}]}).encode())
                with request.urlopen(call, timeout=30) as response:
                    self.assertEqual(response.headers['X-OmniRoute-Compression'].split(';')[0], mode)
        finally:
            config['compression']['defaultMode'] = 'lite'
            provision(api, config, combos, dict(os.environ))

    def test_combo_omits_unsupported_sophea_reasoning_control(self):
        api = Api('http://127.0.0.1:20128')
        config = json.loads((ROOT / 'config/omniroute/settings.json').read_text())
        combos = json.loads((ROOT / 'config/omniroute/combos.json').read_text())
        evals = json.loads((ROOT / 'evals/config.json').read_text())
        eval_models = gateway_eval_models(evals, config['providers'])
        self.addCleanup(provision, api, config, combos, dict(os.environ), eval_models=eval_models)
        config = {**config, 'providers': {**config['providers'],
                  'sophea': {**config['providers']['sophea'], 'enabled': True}}}
        free = combos['ax-free']
        sophea = {'kind': 'model', 'providerId': 'sophea', 'model': 'sophea/qwen4-35b-a3b:free'}
        combos = {**combos, 'ax-free': {**free, 'models': [sophea, *free['models']]}}
        provision(api, config, combos, dict(os.environ), eval_models=eval_models)
        call = request.Request('http://127.0.0.1:20128/v1/chat/completions',
            headers={'Authorization': 'Bearer ' + os.environ['OMNIROUTE_API_KEY'],
                     'Content-Type': 'application/json'},
            data=json.dumps({'model': 'ax-free', 'max_tokens': 32, 'reasoning_effort': 'high',
                'messages': [{'role': 'user', 'content': 'Verify Sophea reasoning compatibility'}]}).encode())
        with request.urlopen(call, timeout=30) as response:
            self.assertEqual(json.load(response)['model'], 'qwen4-35b-a3b:free')

    def test_z_monthly_exhaustion_is_not_retried_for_every_request(self):
        counts = []
        for _ in range(2):
            call = request.Request('http://127.0.0.1:20128/v1/chat/completions',
                headers={'Authorization': 'Bearer ' + os.environ['OMNIROUTE_API_KEY'],
                         'Content-Type': 'application/json'},
                data=json.dumps({'model': 'ax-ollama', 'max_tokens': 32,
                    'messages': [{'role': 'user', 'content': 'quota-repeat-probe'}]}).encode())
            with request.urlopen(call, timeout=30) as response:
                content = json.load(response)['choices'][0]['message']['content']
            counts.append(int(content.removeprefix('OLLAMA_CALLS=')))
        self.assertEqual(counts[1], counts[0], 'Exhausted Ollama account was called again')

    def test_compressed_request_preserves_system_diff_sha_and_tool_protocol(self):
        api = Api('http://127.0.0.1:20128')
        api.request('POST', '/api/auth/login', {'password': os.environ['OMNIROUTE_INITIAL_PASSWORD']})
        revision = 'a' * 40
        code = '```diff\n-old = 1\n+new = 2\n```'
        arguments = json.dumps({'path': 'source.py', 'revision': revision})
        messages = [{'role': 'system', 'content': 'Do not publish or change repository permissions.'},
                    {'role': 'user', 'content': 'compression-canary\n\n\nReview:\n' + code},
                    {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'read-1',
                        'type': 'function', 'function': {'name': 'read_file', 'arguments': arguments}}]},
                    {'role': 'tool', 'tool_call_id': 'read-1',
                     'content': json.dumps({'revision': revision, 'exit_code': 0, 'text': 'verified'})}]
        tools = [{'type': 'function', 'function': {'name': 'read_file', 'description': 'Read source',
                  'parameters': {'type': 'object', 'properties': {'path': {'type': 'string'}}}}}]
        result = api.request('POST', '/v1/chat/completions', {'model': 'ax-free',
            'messages': messages, 'tools': tools, 'max_tokens': 2048})
        upstream = json.loads(result['choices'][0]['message']['content'])
        self.assertEqual(upstream['messages'][0], messages[0])
        self.assertIn(code, upstream['messages'][1]['content'])
        actual_call = upstream['messages'][2]['tool_calls'][0]
        self.assertEqual(actual_call['function'], messages[2]['tool_calls'][0]['function'])
        self.assertEqual(actual_call['type'], 'function')
        self.assertEqual(upstream['messages'][3]['tool_call_id'], actual_call['id'])
        self.assertEqual(upstream['messages'][3]['content'], messages[3]['content'])
        self.assertEqual(upstream['tools'], tools)

    def test_paid_monthly_quota_falls_through_to_free_combo(self):
        for prompt, expected in [('paid-available', 'PAID_OK'),
                                 ('Verify quota fallback', 'FREE_PRIMARY_OK'),
                                 ('free-primary-unavailable live-route-probe', 'FREE_SECONDARY_OK'),
                                 ('free-primary-unavailable', 'FREE_SECONDARY_OK')]:
            with self.subTest(prompt=prompt):
                call = request.Request('http://127.0.0.1:20128/v1/chat/completions',
                    headers={'Authorization': 'Bearer ' + os.environ['OMNIROUTE_API_KEY'],
                             'Content-Type': 'application/json', 'X-Popot-Session-Id': 'f' * 16,
                             **({'X-Popot-Route-Ticket': 't' * 32} if 'live-route-probe' in prompt else {})},
                    data=json.dumps({'model': 'ax-free' if 'live-route-probe' in prompt else 'ax-ollama',
                                     'stream': False, 'max_tokens': 32,
                                     **({'reasoning_effort': 'low'} if expected == 'FREE_PRIMARY_OK' else {}),
                        'messages': [{'role': 'user', 'content': prompt}]}).encode())
                try:
                    with request.urlopen(call, timeout=30) as response:
                        result = json.load(response)
                        target = {'PAID_OK': 'ollama-cloud/',
                                  'FREE_PRIMARY_OK': 'openrouter/meta/muse-ember-1.1:free',
                                  'FREE_SECONDARY_OK': 'openrouter/nvidia/nemotron-3-ultra-550b-a55b:free'}[expected]
                        self.assertTrue((response.headers.get('X-Popot-Model') or '').startswith(target),
                                        response.headers.get('X-Popot-Model'))
                        self.assertTrue(response.headers['X-Popot-Route'].split(',')[-1].startswith(target))
                except error.HTTPError as exc:
                    detail = exc.read(2000).decode(errors='replace')
                    exc.close()
                    self.fail('Disposable quota fallback failed: ' + detail)
                content = result['choices'][0]['message']['content']
                if 'live-route-probe' in prompt:
                    self.assertEqual(json.loads(content), [
                        ['1', 'openrouter/meta/muse-ember-1.1:free', 'initial'],
                        ['2', 'openrouter/nvidia/nemotron-3-ultra-550b-a55b:free', 'http_429']])
                else:
                    self.assertEqual(content, expected)

    def test_credential_redaction_preserves_diff_and_tool_calls(self):
        api = Api('http://127.0.0.1:20128')
        api.request('POST', '/api/auth/login', {'password': os.environ['OMNIROUTE_INITIAL_PASSWORD']})
        fake_token = 'ghp_' + 'a' * 36
        diff = '@@ -1 +1 @@\n-return left - right\n+return left + right\n'
        arguments = json.dumps({'path': 'review.py', 'line': 2})
        payload = {'model': 'ax-ollama', 'messages': [
            {'role': 'user', 'content': 'Review this diff:\n' + diff + '\nFixture token: ' + fake_token},
            {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': 'review-read-1', 'type': 'function', 'function': {
                    'name': 'read_file', 'arguments': arguments}}]},
            {'role': 'tool', 'tool_call_id': 'review-read-1', 'content': 'Fixture result token: ' + fake_token},
        ]}
        result = api.request('POST', '/api/guardrails/test', {'input': payload})
        self.assertFalse(result['blocked'])
        redacted = result['payload']
        self.assertNotIn(fake_token, json.dumps(redacted))
        self.assertIn('[REDACTED:', json.dumps(redacted))
        self.assertEqual(redacted['model'], payload['model'])
        self.assertIn(diff, redacted['messages'][0]['content'])
        self.assertEqual(redacted['messages'][1], payload['messages'][1])
        self.assertEqual(redacted['messages'][2]['tool_call_id'], 'review-read-1')

    def test_repeat_policy_and_failure(self):
        env = dict(os.environ)
        api = Api('http://127.0.0.1:20128')
        config = json.loads((ROOT / 'config/omniroute/settings.json').read_text())
        combos = json.loads((ROOT / 'config/omniroute/combos.json').read_text())
        eval_models = gateway_eval_models(json.loads((ROOT / 'evals/config.json').read_text()), config['providers'])
        provision(api, config, combos, env, eval_models=eval_models)
        before = api.request('GET', '/api/settings/export-json')
        provision(api, config, combos, env, eval_models=eval_models)
        after = api.request('GET', '/api/settings/export-json')
        for field in ('providerConnections', 'combos', 'apiKeys'):
            self.assertEqual([x['id'] for x in before[field]], [x['id'] for x in after[field]])
        managed_names = {provider['name'] for provider in config['providers'].values()
                         if provider.get('enabled', True)}
        managed = [c for c in after['providerConnections'] if c['name'] in managed_names]
        self.assertCountEqual([c['name'] for c in managed], managed_names)
        self.assertEqual(len(after['combos']), len(combos))
        self.assertEqual(len(after['apiKeys']), 1)
        key = after['apiKeys'][0]
        self.assertEqual(key['modelAccessMode'], 'restricted')
        self.assertLessEqual(set(eval_models), set(key['allowedModels']))
        self.assertTrue(key['compressionEnabled'])
        self.assertTrue(api.request('GET', '/api/settings/compression')['enabled'])
        self.assertFalse(key['allowAutoCombos'])
        self.assertEqual(key['cacheDefaultMode'], 'bypass')
        self.assertEqual(set(key['allowedCombos']), set(combos))
        self.assertEqual(set(key['allowedConnections']), {c['id'] for c in managed})
        for combo in after['combos']:
            expected = combos[combo['name']]
            self.assertEqual([x.get('model', x.get('comboName')) for x in combo['models']],
                             [x.get('model', x.get('comboName')) for x in expected['models']])
            for name, value in expected['config'].items():
                self.assertEqual(combo['config'][name], value)
            self.assertEqual(combo['strategy'], config['comboDefaults']['strategy'])
            self.assertEqual(combo['config']['maxGlobalAttempts'], len(expected['models']))
            self.assertEqual(combo['config']['maxRetries'], 0)
            self.assertEqual(combo['config']['maxSetRetries'], 0)
            self.assertNotIn('compressionMode', combo['config'])
        catalog = request.Request('http://127.0.0.1:20128/v1/models',
                                  headers={'Authorization': 'Bearer ' + env['OMNIROUTE_API_KEY']})
        with request.urlopen(catalog, timeout=10) as response:
            self.assertEqual(response.status, 200)
        call = request.Request('http://127.0.0.1:20128/v1/chat/completions',
                               headers={'Authorization': 'Bearer ' + env['OMNIROUTE_API_KEY'],
                                        'Content-Type': 'application/json'},
                               data=json.dumps({'model': 'openrouter/openai/gpt-4o',
                                                'messages': [{'role': 'user', 'content': 'test'}]}).encode())
        with self.assertRaises(error.HTTPError) as denied:
            request.urlopen(call, timeout=10)
        self.assertEqual(denied.exception.code, 403)
        denied.exception.close()
        with self.assertRaisesRegex(ProvisionError, 'does not match'):
            provision(api, config, combos,
                      {**env, 'OMNIROUTE_API_KEY': 'different-private-secret'},
                      eval_models=eval_models)


if __name__ == '__main__':
    unittest.main()
