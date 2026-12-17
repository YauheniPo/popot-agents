"""Provisioning must preserve fallback order, secret boundaries and key policy."""

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from ax_local.omniroute import Api, ProvisionError, provision
from popot_agents.runtime_config import RUNTIME


class ManagedConfigTests(unittest.TestCase):
    def test_shared_policy_has_one_source_and_routes_only_override_their_budgets(self):
        root = Path(__file__).resolve().parents[2]
        config = json.loads((root / 'config/omniroute/settings.json').read_text())
        combos = json.loads((root / 'config/omniroute/combos.json').read_text())
        self.assertEqual(config['comboDefaults'], {
            'strategy': 'priority', 'config': {'maxRetries': 0, 'maxSetRetries': 0}})
        for name, combo in combos.items():
            self.assertNotIn('name', combo)
            self.assertNotIn('strategy', combo)
            for field in ('compressionMode', 'maxRetries', 'maxSetRetries', 'maxGlobalAttempts'):
                self.assertNotIn(field, combo['config'], (name, field))

    def test_managed_compression_is_enabled_for_agents_without_lossy_modes(self):
        root = Path(__file__).resolve().parents[2]
        config = json.loads((root / 'config/omniroute/settings.json').read_text())
        combos = json.loads((root / 'config/omniroute/combos.json').read_text())
        self.assertIs(config['compression']['enabled'], True)
        self.assertEqual(config['compression']['defaultMode'], 'lite')
        self.assertIs(config['compression']['preserveSystemPrompt'], True)
        self.assertIs(config['apiKey']['permissions']['compressionEnabled'], True)
        self.assertTrue(all('compressionMode' not in c['config'] for c in combos.values()))
        self.assertIs(config['resilience']['quotaPreflight']['enabled'], True)

    def test_paid_route_falls_back_to_the_existing_free_combo(self):
        root = Path(__file__).resolve().parents[2]
        combos = json.loads((root/'config/omniroute/combos.json').read_text())
        self.assertEqual(combos['ax-ollama']['models'][-1],
                         {'kind': 'combo-ref', 'comboName': 'ax-free'})
        self.assertEqual(combos['ax-ollama']['config']['nestedComboMode'], 'execute')

    def test_eval_permissions_do_not_duplicate_manual_grants(self):
        root = Path(__file__).resolve().parents[2]
        config = json.loads((root / 'config/omniroute/settings.json').read_text())
        variants = json.loads((root / 'evals/config.json').read_text())['x-evals']['variants']
        manual = set(config['apiKey']['permissions'].get('allowedModels', []))
        self.assertFalse(manual & {variant['model'] for variant in variants})

    def test_gateway_enables_credential_redaction(self):
        root = Path(__file__).resolve().parents[2]
        config = json.loads((root / 'config/omniroute/settings.json').read_text())
        self.assertIs(config['settings']['credentialRedactionEnabled'], True)

    def test_restricted_key_covers_each_managed_eval_variant(self):
        root = Path(__file__).resolve().parents[2]
        settings = json.loads((root / 'config/omniroute/settings.json').read_text())
        combos = json.loads((root / 'config/omniroute/combos.json').read_text())
        from ax_local.omniroute import gateway_eval_models
        models = gateway_eval_models(json.loads((root / 'evals/config.json').read_text()), settings['providers'])
        environment = {item['apiKeyEnv']: 'test-' + provider
                       for provider, item in settings['providers'].items() if 'apiKeyEnv' in item}
        environment.update(OMNIROUTE_INITIAL_PASSWORD='test-admin', OMNIROUTE_API_KEY='test-gateway')
        gateway = Gateway()
        provision(gateway, settings, combos, environment, eval_models=models)
        key = gateway.state['apiKeys'][0]
        self.assertEqual(key['modelAccessMode'], 'restricted')
        self.assertLessEqual(set(models), set(key['allowedModels']))

    def test_only_two_distinct_managed_routes_remain(self):
        root = Path(__file__).resolve().parents[2]
        combos = json.loads((root / 'config/omniroute/combos.json').read_text())
        self.assertEqual(set(combos), {'ax-free', 'ax-ollama'})
        self.assertEqual([target['model'] for target in combos['ax-free']['models']], [
            'openrouter/meta/muse-ember-1.1:free',
            'openrouter/nvidia/nemotron-3-ultra-550b-a55b:free',
            'nvidia/nvidia/nemotron-3.5-lightning-30b-a3b'])
        self.assertEqual([target['model'] for target in combos['ax-ollama']['models']
                          if target['kind'] == 'model'], [
            'ollama-cloud/deepseek-v4.1-flash:1017',
            'ollama-cloud/glm-5.3-flash',
            'ollama-cloud/deepseek-v4-pro:0813'])
        config = json.loads((root / 'config/omniroute/settings.json').read_text())
        self.assertIs(config['providers']['sophea']['enabled'], False)
        self.assertIs(config['providers']['ollama-local']['enabled'], False)
        self.assertEqual(config['comboDefaults']['config'], {'maxRetries': 0, 'maxSetRetries': 0})

    def test_ollama_budget_is_separate_from_free_routes_and_provisions_idempotently(self):
        root = Path(__file__).resolve().parents[2]
        config = json.loads((root / 'config/omniroute/settings.json').read_text())
        combos = json.loads((root / 'config/omniroute/combos.json').read_text())
        self.assertIs(config['settings']['call_log_pipeline_enabled'], True)
        budget = combos['ax-ollama']
        paid_targets = [target for target in budget['models'] if target['kind'] == 'model']
        self.assertEqual({target['providerId'] for target in paid_targets}, {'ollama-cloud'})
        for name, combo in combos.items():
            if name.endswith('-free'):
                self.assertNotIn('ollama-cloud', {target['providerId'] for target in combo['models']})
        environment = {item['apiKeyEnv']: 'test-' + provider
                       for provider, item in config['providers'].items()
                       if item.get('enabled', True) and 'apiKeyEnv' in item}
        environment.update(OMNIROUTE_INITIAL_PASSWORD='test-admin', OMNIROUTE_API_KEY='test-gateway')
        gateway = Gateway()
        provision(gateway, config, combos, environment)
        nodes = {node['prefix']: node for node in gateway.state['providerNodes']}
        self.assertNotIn('sophea', nodes)
        self.assertNotIn('ollama-local', nodes)
        free = next(c for c in gateway.state['combos'] if c['name'] == 'ax-free')
        first = free['models'][0]
        self.assertEqual(first['providerId'], 'openrouter')
        self.assertEqual(first['model'], combos['ax-free']['models'][0]['model'])
        self.assertLessEqual({target['model'] for target in free['models']},
                             set(gateway.state['apiKeys'][0]['allowedModels']))
        self.assertLessEqual({target['connectionId'] for target in free['models']},
                             set(gateway.state['apiKeys'][0]['allowedConnections']))
        ollama = next(c for c in gateway.state['providerConnections'] if c['provider'] == 'ollama-cloud')
        self.assertEqual(ollama['apiKey'], environment['OLLAMA_API_KEY'])
        actual = next(c for c in gateway.state['combos'] if c['name'] == 'ax-ollama')
        self.assertEqual(actual['strategy'], 'priority')
        self.assertEqual(actual['config']['maxGlobalAttempts'], 4)
        self.assertEqual(actual['config']['maxRetries'], 0)
        self.assertEqual(actual['config']['maxSetRetries'], 0)
        self.assertEqual([t.get('model', t.get('comboName')) for t in actual['models']],
                         [t.get('model', t.get('comboName')) for t in budget['models']])
        self.assertTrue(all(t['connectionId'] == ollama['id'] for t in actual['models']
                            if t['kind'] == 'model'))
        self.assertNotIn('connectionId', actual['models'][-1])
        self.assertLessEqual({t['model'] for t in paid_targets}, set(gateway.state['apiKeys'][0]['allowedModels']))
        writes = len(gateway.writes)
        provision(gateway, config, combos, environment)
        self.assertEqual(len(gateway.writes), writes)
        config['providers']['ollama-local']['enabled'] = True
        combos['ax-free']['models'].append(
            {'kind': 'model', 'providerId': 'ollama-local', 'model': 'ollama-local/example'})
        provision(gateway, config, combos, environment)
        node = next(n for n in gateway.state['providerNodes'] if n['prefix'] == 'ollama-local')
        self.assertEqual(node['baseUrl'], 'http://host.docker.internal:11434/v1')
        local = next(c for c in gateway.state['providerConnections'] if c['provider'] == node['id'])
        local.update(isActive=False, testStatus='unknown')
        writes = len(gateway.writes)
        provision(gateway, config, combos, environment)
        self.assertEqual(gateway.writes[writes:], [('POST', '/api/providers/' + local['id'] + '/test', {})])
        self.assertTrue(local['isActive'])

    def test_cooldown_budget_leaves_time_for_model_fallback(self):
        root = Path(__file__).resolve().parents[2]
        config = json.loads((root / 'config/omniroute/settings.json').read_text())
        combos = json.loads((root / 'config/omniroute/combos.json').read_text())
        wait = config['resilience']['comboCooldownWait']
        connection_wait = config['resilience']['waitForCooldown']
        connection_wait_ms = connection_wait['maxRetries'] * connection_wait['maxRetryWaitSec'] * 1000
        for name, combo in combos.items():
            with self.subTest(combo=name):
                budget = combo['config']
                self.assertLess(budget['comboTimeoutMs'], RUNTIME['timeouts']['model_request_seconds'] * 1000)
                if len(combo['models']) > 1:
                    self.assertLessEqual(max(wait['budgetMs'], connection_wait_ms) + budget['targetTimeoutMs'],
                                         budget['comboTimeoutMs'])

    def test_existing_sophea_prefix_must_match_the_configured_endpoint_before_key_setup(self):
        root = Path(__file__).resolve().parents[2]
        config = json.loads((root / 'config/omniroute/settings.json').read_text())
        combos = json.loads((root / 'config/omniroute/combos.json').read_text())
        config['providers']['sophea']['enabled'] = True
        combos['ax-free']['models'].insert(0, {
            'kind': 'model', 'providerId': 'sophea', 'model': 'sophea/qwen4-35b-a3b:free'})
        env = {item['apiKeyEnv']: 'test-' + name for name, item in config['providers'].items() if 'apiKeyEnv' in item}
        env.update(OMNIROUTE_INITIAL_PASSWORD='test-admin', OMNIROUTE_API_KEY='test-gateway')
        gateway = Gateway()
        gateway.state['providerNodes'] = [{**config['providers']['sophea']['node'],
            'id': 'prior-node', 'prefix': 'sophea', 'baseUrl': 'https://old.example.test/v1'}]
        with self.assertRaisesRegex(ProvisionError, 'unexpected endpoint'):
            provision(gateway, config, combos, env)
        self.assertEqual(gateway.writes, [])


class Gateway:
    def __init__(self):
        self.state = {'settings': {'unmanaged': True}, 'providerNodes': [], 'providerConnections': [],
                      'combos': [], 'apiKeys': []}
        self.compression = {'enabled': True, 'defaultMode': 'light'}
        self.resilience = {'providerCooldown': {'enabled': False}}
        self.writes = []
        self.fail_policy = False

    def request(self, method, path, body=None):
        if path == '/api/auth/login':
            return {'success': True}
        if method == 'GET':
            return copy.deepcopy({
                '/api/settings/export-json': self.state,
                '/api/settings/compression': self.compression,
                '/api/resilience': self.resilience,
            }[path])
        self.writes.append((method, path, copy.deepcopy(body)))
        if path == '/api/settings/compression':
            self.compression.update(body)
        elif path == '/api/resilience':
            self.resilience.update(body)
        elif path == '/api/provider-nodes':
            node = {**body, 'id': 'openai-compatible-chat-' + body['prefix']}
            self.state['providerNodes'].append(node)
            return {'node': node}
        elif path.endswith('/test') and path.startswith('/api/providers/'):
            next(c for c in self.state['providerConnections'] if c['id'] == path.split('/')[-2]).update(
                isActive=True, testStatus='active')
            return {'valid': True}
        elif path == '/api/providers':
            conn = {**body, 'id': f'connection-{len(self.state["providerConnections"])}'}
            node = next((n for n in self.state['providerNodes'] if n['id'] == conn['provider']), None)
            if node:
                conn['providerSpecificData'] = {'baseUrl': node['baseUrl']}
                conn.update(isActive=False, testStatus='unknown')
            self.state['providerConnections'].append(conn)
            return {'connection': conn}
        elif path.startswith('/api/providers/'):
            next(c for c in self.state['providerConnections']
                 if c['id'] == path.split('/')[-1]).update(body)
        elif path == '/api/combos':
            combo = {**body, 'id': f'combo-{len(self.state["combos"])}'}
            for i, model in enumerate(combo['models']):
                model['id'] = f'server-step-{i}'
            self.state['combos'].append(combo)
            return combo
        elif path.startswith('/api/combos/'):
            next(c for c in self.state['combos'] if c['id'] == path.split('/')[-1]).update(body)
        elif path == '/api/settings/import-json':
            self.state['settings'].update(body.get('settings', {}))
            self.state['apiKeys'].extend(copy.deepcopy(body.get('apiKeys', [])))
        elif path.startswith('/api/keys/'):
            if self.fail_policy:
                raise ProvisionError('PATCH /api/keys failed (HTTP 500)')
            next(k for k in self.state['apiKeys'] if k['id'] == path.split('/')[-1]).update(body)
        else:
            raise AssertionError((method, path))
        return {}


class ProvisionTests(unittest.TestCase):
    def test_shared_policy_is_applied_once_with_explicit_route_overrides(self):
        self.config['comboDefaults'] = {'strategy': 'round-robin',
                                        'config': {'maxRetries': 0, 'maxSetRetries': 0}}
        route = self.combos['ax-free']
        route.pop('name')
        route.pop('strategy')
        route['config'].pop('maxGlobalAttempts')
        route['config']['maxRetries'] = 1
        original = copy.deepcopy(self.combos)
        self.apply()
        actual = self.gateway.state['combos'][0]
        self.assertEqual(actual['name'], 'ax-free')
        self.assertEqual(actual['strategy'], 'round-robin')
        self.assertEqual(actual['config']['maxGlobalAttempts'], 2)
        self.assertEqual(actual['config']['maxSetRetries'], 0)
        self.assertEqual(actual['config']['maxRetries'], 1)
        self.assertEqual(self.combos, original)

    def test_removing_compression_override_restores_global_mode_without_losing_other_fields(self):
        self.apply()
        existing = self.gateway.state['combos'][0]
        existing['config'].update(compressionMode='ultra', stickyRoundRobinLimit=7)
        combo_id = existing['id']
        self.apply()
        actual = self.gateway.state['combos'][0]
        self.assertEqual(actual['id'], combo_id)
        self.assertNotIn('compressionMode', actual['config'])
        self.assertEqual(actual['config']['stickyRoundRobinLimit'], 7)
        update = next(body for method, path, body in reversed(self.gateway.writes)
                      if method == 'PUT' and path == '/api/combos/' + combo_id)
        self.assertEqual(set(update), {'config'})
        writes = len(self.gateway.writes)
        self.config['compression']['defaultMode'] = 'lite'
        self.apply()
        self.assertTrue(all(not path.startswith('/api/combos')
                            for _, path, _ in self.gateway.writes[writes:]))
        writes = len(self.gateway.writes)
        self.apply()
        self.assertEqual(len(self.gateway.writes), writes)

    def setUp(self):
        self.gateway = Gateway()
        self.env = {'OMNIROUTE_INITIAL_PASSWORD': 'test-admin-secret',
                    'OMNIROUTE_API_KEY': 'test-gateway-secret',
                    'OPENROUTER_API_KEY': 'test-upstream-secret',
                    'NVIDIA_API_KEY': 'test-other-upstream-secret'}
        self.config = {
            'settings': {'autoRefreshProviderQuota': True, 'autoRefreshProviderQuotaInterval': 180},
            'compression': {'enabled': False, 'defaultMode': 'off'},
            'resilience': {'connectionCooldown': {'apikey': {'useUpstreamRetryHints': True}}},
            'providers': {
                'openrouter': {'name': 'popot-openrouter', 'apiKeyEnv': 'OPENROUTER_API_KEY'},
                'nvidia': {'name': 'popot-nvidia', 'apiKeyEnv': 'NVIDIA_API_KEY'},
            },
            'apiKey': {'name': 'popot-ax-free', 'keyEnv': 'OMNIROUTE_API_KEY',
                       'permissions': {'compressionEnabled': False, 'cacheDefaultMode': 'bypass',
                                       'allowAutoCombos': False, 'scopes': ['self:usage']}},
        }
        self.combos = {'ax-free': {
            'name': 'ax-free', 'strategy': 'priority',
            'models': [{'kind': 'model', 'providerId': 'openrouter', 'model': 'openrouter/code:free'},
                       {'kind': 'model', 'providerId': 'nvidia', 'model': 'nvidia/backup'}],
            'config': {'targetTimeoutMs': 45000, 'comboTimeoutMs': 105000,
                       'maxGlobalAttempts': 3, 'maxSetRetries': 0},
        }}

    def apply(self):
        return provision(self.gateway, self.config, self.combos, self.env)

    def test_explicit_compression_can_be_updated(self):
        self.apply()
        self.combos['ax-free']['config']['compressionMode'] = 'lite'
        self.apply()
        self.assertEqual(self.gateway.state['combos'][0]['config']['compressionMode'], 'lite')

    def test_existing_key_with_another_name_is_not_reassigned(self):
        self.apply()
        self.gateway.state['apiKeys'][0]['name'] = 'other'
        with self.assertRaisesRegex(ProvisionError, 'another named API key'):
            self.apply()

    def test_refused_compression_reset_is_reported(self):
        self.apply()
        self.gateway.state['combos'][0]['config']['compressionMode'] = 'lite'
        request = self.gateway.request

        def ignore_combo_write(method, path, body=None):
            if method == 'PUT' and path.startswith('/api/combos/'):
                return {}
            return request(method, path, body)

        with patch.object(self.gateway, 'request', side_effect=ignore_combo_write):
            with self.assertRaisesRegex(ProvisionError, 'inheritance'):
                self.apply()

    def test_nested_combo_is_provisioned_after_its_dependency_without_expanding_permissions(self):
        self.combos = {'paid': {
            'name': 'paid', 'strategy': 'priority',
            'models': [{'kind': 'combo-ref', 'comboName': 'ax-free'}]}, **self.combos}
        self.apply()
        self.assertEqual([combo['name'] for combo in self.gateway.state['combos']], ['ax-free', 'paid'])
        target = self.gateway.state['combos'][1]['models'][0]
        self.assertEqual(target['comboName'], 'ax-free')
        self.assertNotIn('connectionId', target)
        self.assertEqual(self.gateway.state['apiKeys'][0]['allowedModels'],
                         ['openrouter/code:free', 'nvidia/backup'])
        writes = len(self.gateway.writes)
        self.apply()
        self.assertEqual(len(self.gateway.writes), writes)

    def test_invalid_combo_name_or_empty_targets_prevent_gateway_requests(self):
        for override in ({'name': 'different'}, {'models': []}):
            with self.subTest(override=override), patch.dict(self.combos['ax-free'], override), \
                    patch.object(self.gateway, 'request') as request:
                with self.assertRaisesRegex(ProvisionError, 'configured name and model targets'):
                    self.apply()
                request.assert_not_called()

    def test_unknown_or_cyclic_combo_reference_is_rejected_before_any_gateway_request(self):
        for target in ('missing', 'ax-free'):
            with self.subTest(target=target), patch.object(self.gateway, 'request') as request:
                self.combos['ax-free']['models'].append({'kind': 'combo-ref', 'comboName': target})
                with self.assertRaises(ProvisionError):
                    self.apply()
                request.assert_not_called()
                self.combos['ax-free']['models'].pop()
        self.combos['ax-free']['models'].append({'kind': 'combo-ref', 'comboName': 'paid'})
        self.combos['paid'] = {'name': 'paid', 'models': [{'kind': 'combo-ref', 'comboName': 'ax-free'}]}
        with patch.object(self.gateway, 'request') as request:
            with self.assertRaises(ProvisionError):
                self.apply()
            request.assert_not_called()

    def test_eval_models_extend_permissions_and_reconcile_removal_without_changing_combos(self):
        self.config['apiKey']['permissions']['allowedModels'] = ['nvidia/manual']
        models = ['nvidia/eval-only', 'openrouter/code:free', 'nvidia/eval-only']
        provision(self.gateway, self.config, self.combos, self.env, eval_models=models)
        key = self.gateway.state['apiKeys'][0]
        self.assertEqual(key['allowedModels'], ['openrouter/code:free', 'nvidia/backup',
                                                'nvidia/manual', 'nvidia/eval-only'])
        self.assertEqual(key['modelAccessMode'], 'restricted')
        self.assertEqual([t['model'] for t in self.gateway.state['combos'][0]['models']],
                         ['openrouter/code:free', 'nvidia/backup'])
        writes = len(self.gateway.writes)
        provision(self.gateway, self.config, self.combos, self.env, eval_models=models)
        self.assertEqual(len(self.gateway.writes), writes)
        provision(self.gateway, self.config, self.combos, self.env, eval_models=['nvidia/new-eval'])
        self.assertEqual(key['allowedModels'], ['openrouter/code:free', 'nvidia/backup',
                                                'nvidia/manual', 'nvidia/new-eval'])

    def test_invalid_eval_routes_are_rejected_before_any_gateway_request(self):
        for models in (['*'], ['unknown/model'], ['nvidia/'], ['nvidia/model with spaces'], [None], 'nvidia/model'):
            with self.subTest(models=models), patch.object(self.gateway, 'request') as request:
                with self.assertRaises(ProvisionError):
                    provision(self.gateway, self.config, self.combos, self.env, eval_models=models)
                request.assert_not_called()

    def test_explicit_direct_models_extend_allowlist_without_changing_fallbacks(self):
        self.config['apiKey']['permissions']['allowedModels'] = ['nvidia/eval-only', 'nvidia/backup']
        self.apply()
        key = self.gateway.state['apiKeys'][0]
        self.assertEqual(key['allowedModels'], ['openrouter/code:free', 'nvidia/backup', 'nvidia/eval-only'])
        self.assertEqual([x['model'] for x in self.gateway.state['combos'][0]['models']],
                         ['openrouter/code:free', 'nvidia/backup'])
        self.assertEqual(key['modelAccessMode'], 'restricted')
        writes = len(self.gateway.writes)
        self.apply()
        self.assertEqual(len(self.gateway.writes), writes)

    def test_invalid_direct_model_fails_before_mutation(self):
        for invalid in ('*', ['*'], ['unknown/model'], ['nvidia/'], [None]):
            with self.subTest(invalid=invalid):
                self.config['apiKey']['permissions']['allowedModels'] = invalid
                with self.assertRaises(ProvisionError):
                    self.apply()
                self.assertEqual(self.gateway.writes, [])

    def test_fresh_gateway_and_repeated_apply_preserve_order_policy_and_ids(self):
        self.apply()
        state = self.gateway.state
        combo = state['combos'][0]
        self.assertEqual([m['model'] for m in combo['models']],
                         ['openrouter/code:free', 'nvidia/backup'])
        self.assertEqual(combo['config'], self.combos['ax-free']['config'])
        self.assertEqual([m['connectionId'] for m in combo['models']],
                         ['connection-0', 'connection-1'])
        key = state['apiKeys'][0]
        self.assertEqual(key['modelAccessMode'], 'restricted')
        self.assertEqual(key['allowedModels'], ['openrouter/code:free', 'nvidia/backup'])
        self.assertEqual(key['allowedCombos'], ['ax-free'])
        self.assertEqual(key['allowedConnections'], ['connection-0', 'connection-1'])
        self.assertFalse(key['allowAutoCombos'])
        self.assertFalse(key['compressionEnabled'])
        self.assertEqual(key['cacheDefaultMode'], 'bypass')
        before = copy.deepcopy(state)
        self.gateway.writes.clear()
        self.apply()
        self.assertEqual(self.gateway.state, before)
        self.assertEqual(self.gateway.writes, [])

    def test_config_changes_update_fallbacks_and_key_allowlist_without_duplicates(self):
        self.apply()
        self.combos['ax-free']['models'].reverse()
        self.combos['ax-free']['models'][0]['model'] = 'nvidia/new-backup'
        self.apply()
        self.assertEqual(len(self.gateway.state['combos']), 1)
        self.assertEqual(self.gateway.state['combos'][0]['models'][0]['model'], 'nvidia/new-backup')
        self.assertEqual(self.gateway.state['apiKeys'][0]['allowedModels'],
                         ['nvidia/new-backup', 'openrouter/code:free'])

    def test_unmanaged_objects_and_settings_are_preserved(self):
        self.gateway.state['providerConnections'].append(
            {'id': 'personal', 'name': 'personal', 'provider': 'openrouter', 'apiKey': 'private'})
        self.gateway.state['combos'].append({'id': 'personal', 'name': 'personal', 'models': []})
        self.gateway.state['apiKeys'].append({'id': 'personal', 'name': 'personal', 'key': 'private'})
        original = copy.deepcopy(self.gateway.state)
        self.apply()
        for field in ('providerConnections', 'combos', 'apiKeys'):
            self.assertEqual(self.gateway.state[field][0], original[field][0])
        self.assertTrue(self.gateway.state['settings']['unmanaged'])

    def test_existing_account_with_same_secret_is_reused_without_renaming(self):
        self.gateway.state['providerConnections'].append({
            'id': 'manual-openrouter', 'name': 'My OpenRouter', 'provider': 'openrouter',
            'apiKey': self.env['OPENROUTER_API_KEY']})
        self.apply()
        self.apply()
        self.assertEqual(len(self.gateway.state['providerConnections']), 2)
        self.assertEqual(self.gateway.state['providerConnections'][0]['name'], 'My OpenRouter')
        self.assertEqual(self.gateway.state['combos'][0]['models'][0]['connectionId'],
                         'manual-openrouter')

    def test_missing_secret_and_invalid_provider_reference_fail_before_mutation(self):
        del self.env['NVIDIA_API_KEY']
        with self.assertRaisesRegex(ProvisionError, 'NVIDIA_API_KEY'):
            self.apply()
        self.assertEqual(self.gateway.writes, [])
        self.env['NVIDIA_API_KEY'] = 'restored'
        self.combos['ax-free']['models'][0]['providerId'] = 'missing'
        with self.assertRaises(ProvisionError):
            self.apply()
        self.assertEqual(self.gateway.writes, [])

    def test_existing_gateway_key_mismatch_fails_before_mutation(self):
        self.gateway.state['apiKeys'].append(
            {'id': 'old', 'name': 'popot-ax-free', 'key': 'different-secret'})
        with self.assertRaisesRegex(ProvisionError, 'does not match'):
            self.apply()
        self.assertEqual(self.gateway.writes, [])

    def test_disabled_gateway_key_is_not_reactivated(self):
        self.gateway.state['apiKeys'].append({
            'id': 'old', 'name': 'popot-ax-free', 'key': self.env['OMNIROUTE_API_KEY'],
            'isActive': False})
        with self.assertRaisesRegex(ProvisionError, 'inactive'):
            self.apply()
        self.assertEqual(self.gateway.writes, [])

    def test_hashed_gateway_key_is_reused(self):
        # OmniRoute SHA-256 fixture for 'test-gateway-secret', not an admin password.
        self.gateway.state['apiKeys'].append({
            'id': 'existing', 'name': 'popot-ax-free', 'key': 'masked',
            'keyHash': '5686319557f053a8c480deab360ac65ab8531b85c9280c19f318105eafa53f7e'})
        self.apply()
        self.assertEqual(len(self.gateway.state['apiKeys']), 1)
        self.assertEqual(self.gateway.state['apiKeys'][0]['id'], 'existing')

    def test_policy_failure_leaves_new_key_restricted_and_retry_finishes(self):
        self.gateway.fail_policy = True
        with self.assertRaises(ProvisionError):
            self.apply()
        key = self.gateway.state['apiKeys'][0]
        self.assertEqual(key['modelAccessMode'], 'restricted')
        self.assertEqual(key['allowedModels'], [])
        self.gateway.fail_policy = False
        self.apply()
        self.assertEqual(len(self.gateway.state['apiKeys']), 1)
        self.assertFalse(key['allowAutoCombos'])

    def test_server_ignoring_a_policy_field_is_a_failed_provision(self):
        original = self.gateway.request

        def ignore(method, path, body=None):
            if method == 'PATCH' and path.startswith('/api/keys/'):
                body = {**body, 'allowAutoCombos': True}
            return original(method, path, body)

        with patch.object(self.gateway, 'request', side_effect=ignore):
            with self.assertRaisesRegex(ProvisionError, 'verification'):
                self.apply()

    def test_secrets_are_not_printed(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.apply()
        for secret in self.env.values():
            self.assertNotIn(secret, output.getvalue())


class CliTests(unittest.TestCase):
    def test_explicit_local_configuration_paths_are_supported(self):
        from ax_local.omniroute import main
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / 'settings.json'
            combos = Path(directory) / 'combos.json'
            evals = Path(directory) / 'evals.json'
            config = {'providers': {'nvidia': {}, 'ollama-cloud': {}}}
            settings.write_text(json.dumps(config))
            combos.write_text('{"combos":"custom"}')
            evals.write_text(json.dumps({
                'x-evals': {'variants': [{'model': 'nvidia/vendor/eval-only'}, {'model': 'ollama-cloud/inkling'},
                                         {'model': 'sophea/qwen4-max:free'},
                                         {'model': 'ollama-local/inkling-2-mini:latest'}]},
            }))
            args = ['omniroute', '--config', str(settings), '--combos', str(combos), '--evals-config', str(evals)]
            with patch('sys.argv', args), patch('ax_local.omniroute.provision', return_value={'apiKeys': 1}) as apply, \
                 redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(), 0)
            self.assertEqual(apply.call_args.args[1:3], (config, {'combos': 'custom'}))
            self.assertEqual(apply.call_args.kwargs['eval_models'], ['nvidia/vendor/eval-only', 'ollama-cloud/inkling'])
            self.assertIn('configuration verified', output.getvalue())
            settings.write_text('not JSON')
            with patch('sys.argv', args), patch('ax_local.omniroute.provision') as apply, \
                 redirect_stderr(io.StringIO()) as output:
                self.assertEqual(main(), 1)
            apply.assert_not_called()
            self.assertIn('check configuration files', output.getvalue())

    def test_invalid_eval_configuration_fails_before_provisioning(self):
        from ax_local.omniroute import main
        with tempfile.TemporaryDirectory() as directory:
            evals = Path(directory) / 'evals.json'
            for variants in ([], {}, [None], [{}]):
                evals.write_text(json.dumps({'x-evals': {'variants': variants}}))
                with self.subTest(variants=variants), patch('sys.argv', ['omniroute', '--evals-config', str(evals)]), \
                        patch('ax_local.omniroute.provision') as provision, redirect_stderr(io.StringIO()):
                    self.assertEqual(main(), 1)
                provision.assert_not_called()

    def test_provisioning_failure_is_reported_as_a_failed_command(self):
        from ax_local.omniroute import main
        with patch('sys.argv', ['omniroute']), \
             patch('ax_local.omniroute.provision', side_effect=ProvisionError('policy verification failed')), \
             redirect_stderr(io.StringIO()) as output:
            self.assertEqual(main(), 1)
        self.assertIn('policy verification failed', output.getvalue())


class ApiTests(unittest.TestCase):
    def test_connection_and_invalid_json_errors_do_not_echo_credentials(self):
        api = Api('http://localhost:20128')
        for failure in (OSError('private-key'), TimeoutError('private-key')):
            with self.subTest(error=type(failure).__name__), \
                 patch.object(api.opener, 'open', side_effect=failure):
                with self.assertRaisesRegex(ProvisionError, 'connection unavailable') as result:
                    api.request('GET', '/api/settings')
                self.assertNotIn('private-key', str(result.exception))
        with patch.object(api.opener, 'open', return_value=io.BytesIO(b'private-key')):
            with self.assertRaisesRegex(ProvisionError, 'invalid JSON'):
                api.request('GET', '/api/settings')

    def test_login_cookie_is_kept_and_credential_posts_are_not_redirected(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length', '0')))
                seen.append(self.path)
                if self.path == '/redirect':
                    self.send_response(302)
                    self.send_header('Location', '/unexpected')
                else:
                    self.send_response(200)
                    self.send_header('Set-Cookie', 'auth_token=test-session; Path=/')
                self.end_headers()
                self.wfile.write(b'{}')

            def do_GET(self):
                seen.append(self.path)
                self.send_response(200 if self.headers.get('Cookie') == 'auth_token=test-session' else 401)
                self.end_headers()
                self.wfile.write(b'{"authenticated":true}')

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        api = Api(f'http://127.0.0.1:{server.server_port}')
        api.request('POST', '/api/auth/login', {'password': 'test-secret'})
        self.assertTrue(api.request('GET', '/api/settings')['authenticated'])
        with self.assertRaisesRegex(ProvisionError, 'HTTP 302'):
            api.request('POST', '/redirect', {'apiKey': 'test-secret'})
        self.assertNotIn('/unexpected', seen)

    def test_http_errors_do_not_echo_a_server_response_containing_credentials(self):
        api = Api('http://localhost:20128')
        error = HTTPError('http://localhost:20128/api/providers', 400, 'bad', {},
                          io.BytesIO(b'{"error":"echoed-private-secret"}'))
        with patch.object(api.opener, 'open', side_effect=error):
            with self.assertRaises(ProvisionError) as result:
                api.request('POST', '/api/providers', {'apiKey': 'private-secret'})
        self.assertNotIn('private-secret', str(result.exception))
        self.assertIn('HTTP 400', str(result.exception))


class ConfigPathSafetyTests(unittest.TestCase):
    """CLI-supplied config paths must not escape the repository (path traversal)."""

    def setUp(self):
        self.root = Path(__file__).resolve().parents[2]

    def test_read_config_accepts_in_repo_path(self):
        from ax_local.omniroute import _read_config_file
        cfg = self.root / 'config/omniroute/settings.json'
        self.assertIsInstance(_read_config_file(cfg, "--config", self.root), str)

    def test_read_config_accepts_temp_path(self):
        from ax_local.omniroute import _read_config_file
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'settings.json'
            cfg.write_text('{"settings": "custom"}')
            self.assertIsInstance(_read_config_file(cfg, "--config", self.root), str)

    def test_read_config_rejects_absolute_system_path(self):
        from ax_local.omniroute import _read_config_file, ProvisionError
        with self.assertRaisesRegex(ProvisionError, "must point inside"):
            _read_config_file(Path("/etc/passwd"), "--evals-config", self.root)

    def test_read_config_rejects_relative_traversal(self):
        from ax_local.omniroute import _read_config_file, ProvisionError
        with self.assertRaisesRegex(ProvisionError, "traverse|point inside"):
            _read_config_file(Path("../README.md"), "--combos", self.root)

    def test_read_config_rejects_symlink_outside_repo(self):
        from ax_local.omniroute import _read_config_file, ProvisionError
        link = self.root / "config/omniroute/evil-link.json"
        try:
            link.symlink_to("/etc/passwd")
            with self.assertRaisesRegex(ProvisionError, "must point inside"):
                _read_config_file(link, "--config", self.root)
        finally:
            if link.exists() or link.is_symlink():
                link.unlink()


if __name__ == '__main__':
    unittest.main()


def test_eval_variant_names_are_validated_before_provisioning():
    import pytest
    from ax_local.omniroute import gateway_eval_models

    for model, detail in ((42, 'must be strings'), ('nvidia/*', 'explicit provider/model'),
                          ('unknown/model', 'Unknown eval provider')):
        with pytest.raises(ProvisionError, match=detail):
            gateway_eval_models({'x-evals': {'variants': [{'model': model}]}}, {})


def test_connection_conflicts_do_not_reassign_managed_name_or_endpoint():
    import pytest
    from ax_local.omniroute import existing_connections

    config = {'sophea': {'name': 'managed', 'node': {'baseUrl': 'https://provider.test/v1'}}}
    before = {'providerConnections': [{'name': 'managed', 'provider': 'unrelated'}]}
    with pytest.raises(ProvisionError, match='belongs to another provider'):
        existing_connections(before, config, {'sophea': 'fixture'}, {'sophea': 'custom'})
    before['providerConnections'][0].update(provider='custom',
        providerSpecificData={'baseUrl': 'https://different.test/v1'})
    with pytest.raises(ProvisionError, match='unexpected endpoint settings'):
        existing_connections(before, config, {'sophea': 'fixture'}, {'sophea': 'custom'})


def test_duplicate_compatible_node_or_credentials_require_unique_gateway_configuration():
    import pytest
    from ax_local.omniroute import existing_connections, resolve_provider_ids

    nodes = {'providerNodes': [{'prefix': 'fixture'}, {'prefix': 'fixture'}]}
    api = Mock()
    with pytest.raises(ProvisionError, match='Duplicate compatible provider prefix'):
        resolve_provider_ids(api, nodes, {'fixture': {'node': {'name': 'Compatible'}}})
    api.request.assert_not_called()
    connections = {'providerConnections': [{'name': name, 'provider': 'fixture', 'apiKey': 'value'}
                                           for name in ('one', 'two')]}
    with pytest.raises(ProvisionError, match='Several connections'):
        existing_connections(connections, {'fixture': {'name': 'managed'}},
                             {'fixture': 'value'}, {'fixture': 'fixture'})


def test_managed_connection_can_update_credentials_in_place():
    from ax_local.omniroute import apply_connections

    api = Mock()
    result = apply_connections(api, {'fixture': {'name': 'managed'}}, {'fixture': 'new'},
                               {'fixture': {'id': 'existing', 'name': 'managed', 'provider': 'fixture',
                                            'apiKey': 'old'}}, {'fixture': 'fixture'})
    assert result == {'fixture': 'existing'}
    api.request.assert_called_once_with('PUT', '/api/providers/existing', {'name': 'managed', 'apiKey': 'new'})
