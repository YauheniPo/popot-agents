import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ax_local.api import server as server_module
from ax_local.api.server import kind_control_plane_host, make_server


class AxServerTests(unittest.TestCase):
    def test_sophea_primary_profile_for_new_roles_and_saved_sessions(self):
        environment = {
            'AX_LOCAL_WORKER_IMAGE': 'worker@sha256:' + 'a' * 64, 'AX_LOCAL_BASE_URL': 'http://proxy.test/v1',
            'AX_LOCAL_SESSION_BACKEND': 'file', 'AX_PRIMARY_PROFILE': 'sophea',
            'SOPHEA_API_KEY': 'private-sophea-key', 'SOPHEA_MODEL': 'example-chat:free',
            'HARNESS2_IMPROVER_PROFILE': 'sophea',
            'OMNIROUTE_CLOUD_MODEL': 'ax-ollama', 'OMNIROUTE_API_KEY': 'saved-session-key',
            'OLLAMA_LOCAL_MODEL': 'inkling-2-mini:latest',
        }
        with patch.dict(os.environ, environment, clear=True), \
             patch('ax_local.api.server.create_server') as create:
            server = make_server()
        roles = create.call_args.kwargs['roles']
        runners = create.call_args.args[0]
        self.addCleanup(runners['sophea'].shutdown_worker_queue)
        self.assertEqual({role['agent'] for role in roles.values()}, {'sophea'})
        self.assertIs(server.delegation.runners['sophea'], runners['sophea'])
        self.assertEqual(server.cron.roles['cron_demo']['agent'], 'sophea')
        self.assertEqual(runners['omniroute_cloud'].model, 'ax-ollama')
        local = runners['ollama_local']
        self.assertEqual(local.model, 'inkling-2-mini:latest')
        local_route = server.provider_routes[local.proxy_token]
        self.assertEqual((local_route.base_url, local_route.api_key), ('http://host.docker.internal:11434/v1', None))
        self.assertNotIn('omniroute_free', runners)  # No model configured for this old profile.
        runner = runners['sophea']
        for token in (runner.proxy_token, runner.harness2_environment['HARNESS2_PROXY_TOKEN']):
            route = server.provider_routes[token]
            self.assertEqual((route.base_url, route.model, route.api_key),
                             ('https://platform.sophea.ai/api/v1', 'example-chat:free', 'private-sophea-key'))
        with patch.dict(os.environ, {**environment, 'COGNEE_API_URL': 'http://memory.test',
                                     'COGNEE_PASSWORD': 'memory-test-key'}, clear=True):
            manifest = runner.worker_launch('0123456789abcdef', roles['analyst'])
        self.assertNotIn('private-sophea-key', json.dumps(manifest))

        del environment['SOPHEA_API_KEY']
        with patch.dict(os.environ, environment, clear=True), self.assertRaisesRegex(ValueError, 'SOPHEA_API_KEY'):
            make_server()

    def test_default_free_combo_with_sophea_key_but_no_model(self):
        from popot_agents.orchestrator.main import load_dotenv
        environment = dict(AX_LOCAL_WORKER_IMAGE='worker@sha256:' + 'a' * 64, AX_LOCAL_BASE_URL='http://proxy.test/v1',
                           AX_LOCAL_SESSION_BACKEND='file', SOPHEA_API_KEY='old', OMNIROUTE_API_KEY='new')
        with patch.dict(os.environ, environment, clear=True), patch('ax_local.api.server.create_server') as create:
            load_dotenv(Path(__file__).resolve().parents[2] / '.env.example')
            server = make_server()
        runners = create.call_args.args[0]
        self.addCleanup(runners['omniroute_free'].shutdown_worker_queue)
        self.assertEqual({r['agent'] for r in create.call_args.kwargs['roles'].values()}, {'omniroute_free'})
        self.assertEqual(server.cron.roles['cron_demo']['agent'], 'omniroute_free')
        self.assertEqual(server.delegation.runners['omniroute_free'].model, 'ax-free')
        self.assertNotIn('sophea', runners)

    def test_api_leaves_discovered_tunnel_under_cli_management(self):
        from ax_local.api.server import configure_ax_server_tunnel
        with patch.dict(os.environ, {'AX_SERVER': ''}), \
             patch('ax_local.api.server.subprocess.run') as run:
            configure_ax_server_tunnel('kind-popot-ax', 'ate-demo-counter')
            self.assertFalse(os.environ.get('AX_SERVER'))
        self.assertEqual(run.call_args.args[0][-2:], ['get', 'tasks'])
        self.assertEqual(run.call_count, 1)

    def test_api_keeps_an_already_configured_ax_tunnel(self):
        from ax_local.api.server import configure_ax_server_tunnel
        with patch.dict(os.environ, {'AX_SERVER': 'http://127.0.0.1:1'}), \
             patch('ax_local.api.server.subprocess.run') as run:
            configure_ax_server_tunnel('kind-popot-ax', 'ate-demo-counter')
            self.assertEqual(os.environ['AX_SERVER'], 'http://127.0.0.1:1')
        run.assert_not_called()

    def test_api_reports_failed_ax_warmup(self):
        from ax_local.api.server import configure_ax_server_tunnel
        failure = subprocess.CalledProcessError(1, ['ax', 'get', 'tasks'])
        with patch.dict(os.environ, {'AX_SERVER': ''}), \
             patch('ax_local.api.server.subprocess.run', side_effect=failure), \
             self.assertRaises(subprocess.CalledProcessError):
            configure_ax_server_tunnel('kind-popot-ax', 'ate-demo-counter')

    def test_workflow_capacity_reserves_room_for_nested_specialists(self):
        from ax_local.api.server import AX_CONFIG
        with patch.dict(os.environ, {'AX_LOCAL_WORKER_IMAGE': 'test-image'}), \
             patch.dict(AX_CONFIG, {'max_workers': 2}), \
             self.assertRaisesRegex(ValueError, 'workflow.*worker capacity'):
            make_server()

    def test_harness2_inherits_its_profile_model_unless_explicitly_overridden(self):
        profiles = json.loads((Path(__file__).resolve().parents[2] / 'config/agents.json').read_text())
        role = {'harness2': {'enabled': True}}
        for profile, model, expected in [
            (None, None, 'openrouter/example:free'),
            (' ', ' ', 'openrouter/example:free'),
            ('omniroute_free', 'ax-free', 'ax-free'),
            ('sophea', None, 'example-chat:free'),
            ('ollama_cloud', None, 'example-cloud'),
        ]:
            env = {'OMNIROUTE_FREE_MODEL': 'openrouter/example:free', 'OMNIROUTE_API_KEY': 'gateway',
                   'OLLAMA_CLOUD_MODEL': 'example-cloud', 'OLLAMA_API_KEY': 'cloud',
                   'SOPHEA_API_KEY': 'direct', 'SOPHEA_MODEL': 'example-chat:free', 'AX_PRIMARY_PROFILE': 'omniroute_cloud'}
            if profile is not None:
                env['HARNESS2_IMPROVER_PROFILE'] = profile
            if model is not None:
                env['HARNESS2_IMPROVER_MODEL'] = model
            with self.subTest(profile=profile, model=model), patch.dict(os.environ, env, clear=True):
                runner, routes = SimpleNamespace(), {}
                server_module.configure_harness2({'reviewer': role}, profiles, {'runner': runner}, routes)
                settings = runner.harness2_environment
                selected = routes[settings['HARNESS2_PROXY_TOKEN']]
                self.assertEqual(settings['HARNESS2_IMPROVER_MODEL'], expected)
                self.assertEqual((selected.name, selected.model), ((profile or '').strip() or 'omniroute_free', expected))

    def test_harness2_rejects_invalid_routes_before_launch(self):
        profiles = json.loads((Path(__file__).resolve().parents[2] / 'config/agents.json').read_text())
        for settings, diagnostic in [
            ({'HARNESS2_IMPROVER_PROFILE': 'ax-free'}, 'HARNESS2_IMPROVER_PROFILE'),
            ({'OMNIROUTE_FREE_MODEL': 'ax-ollama'}, 'free model'),
            ({'OMNIROUTE_FREE_MODEL': 'ax-free', 'HARNESS2_IMPROVER_MODEL': 'ax-ollama'}, 'free model'),
            ({'HARNESS2_IMPROVER_PROFILE': 'ollama_cloud', 'OLLAMA_API_KEY': 'cloud',
              'OLLAMA_CLOUD_MODEL': 'selected', 'HARNESS2_IMPROVER_MODEL': 'different'}, 'OLLAMA_CLOUD_MODEL'),
        ]:
            routes = {}
            with self.subTest(settings=settings), patch.dict(os.environ, {'OMNIROUTE_API_KEY': 'gateway',
                    **settings}, clear=True), self.assertRaisesRegex(ValueError, diagnostic):
                server_module.configure_harness2({'reviewer': {'harness2': {'enabled': True}}}, profiles, {}, routes)
            self.assertEqual(routes, {})

    def test_harness2_model_is_required_only_when_a_role_enables_it(self):
        environment = {
            'AX_LOCAL_WORKER_IMAGE': 'worker@sha256:' + 'a' * 64,
            'AX_LOCAL_BASE_URL': 'http://proxy.test/v1',
            'AX_LOCAL_SESSION_BACKEND': 'file',
            'OMNIROUTE_CLOUD_MODEL': 'ax-ollama', 'OMNIROUTE_API_KEY': 'test-gateway-key',
        }
        role = {'agent': 'omniroute_cloud', 'instructions': '', 'tools': [], 'harness2': {'enabled': True}}
        for value in (None, '', '   '):
            selected_env = dict(environment)
            if value is not None:
                selected_env['HARNESS2_IMPROVER_MODEL'] = value
            with self.subTest(value=value), patch.dict(os.environ, selected_env, clear=True), \
                 patch('ax_local.api.server.load_roles', return_value={'reviewer': role, 'planner': dict(role)}), \
                 patch('ax_local.api.server.create_server') as create:
                with self.assertRaisesRegex(ValueError, 'OMNIROUTE_FREE_MODEL'):
                    make_server()
                create.assert_not_called()
        disabled = {**role, 'harness2': {'enabled': False}}
        with patch.dict(os.environ, environment, clear=True), \
             patch('ax_local.api.server.load_roles', return_value={'reviewer': disabled, 'planner': dict(disabled)}), \
             patch('ax_local.api.server.create_server') as create:
            make_server()
        runner = create.call_args.args[0]['omniroute_cloud']
        self.assertEqual(runner.harness2_environment, {})
        runner.shutdown_worker_queue()

    def test_harness2_capability_is_sent_only_to_selected_roles(self):
        environment = {
            'AX_LOCAL_WORKER_IMAGE': 'worker@sha256:' + 'a' * 64,
            'AX_LOCAL_BASE_URL': 'http://proxy.test/v1',
            'AX_LOCAL_SESSION_BACKEND': 'file',
            'OMNIROUTE_FREE_MODEL': 'ax-free', 'OMNIROUTE_CLOUD_MODEL': 'ax-ollama',
            'OMNIROUTE_API_KEY': 'private-gateway-key',
        }
        roles = {'reviewer': {'agent': 'omniroute_cloud', 'instructions': '', 'tools': [],
                              'harness2': {'enabled': True}},
                 'backend': {'agent': 'omniroute_cloud', 'instructions': '', 'tools': []}}
        with patch.dict(os.environ, environment, clear=True), \
             patch('ax_local.api.server.load_roles', return_value={**roles, 'planner': dict(roles['backend'])}), \
             patch('ax_local.api.server.create_server') as create:
            server = make_server()
        runner = create.call_args.args[0]['omniroute_cloud']
        try:
            manifests = {name: runner.worker_launch('0123456789abcdef', role)
                         for name, role in roles.items()}
            env = manifests['reviewer']['env']
            self.assertEqual(env['HARNESS2_IMPROVER_MODEL'], 'ax-free')
            self.assertEqual(server.provider_routes[env['HARNESS2_PROXY_TOKEN']].model, 'ax-free')
            self.assertNotEqual(env['HARNESS2_PROXY_TOKEN'], env['AX_PROXY_TOKEN'])
            self.assertNotIn('private-gateway-key', json.dumps(manifests))
            ordinary = manifests['backend']['env']
            self.assertNotIn('HARNESS2_PROXY_TOKEN', ordinary)
        finally:
            runner.shutdown_worker_queue()

    def test_role_profiles_select_models_and_share_one_worker_queue(self):
        environment = {
            'AX_LOCAL_WORKER_IMAGE': 'worker@sha256:' + 'a' * 64,
            'AX_LOCAL_BASE_URL': 'http://proxy.test/v1',
            'AX_LOCAL_SESSION_BACKEND': 'file',
            'OPENROUTER_MODEL': 'role-cloud-model',
            'OPENROUTER_API_KEY': 'private-cloud-key',
            'OLLAMA_CLOUD_MODEL': 'deepseek-v4.1-flash:1017', 'OLLAMA_API_KEY': 'private-ollama-key',
            'OMNIROUTE_FREE_MODEL': 'ax-free',
            'OMNIROUTE_CLOUD_MODEL': 'ax-ollama',
            'OMNIROUTE_API_KEY': 'private-gateway-key',
            'HARNESS2_IMPROVER_MODEL': 'ax-free',
            # Stale overrides must not replace the role's profile.
            'AX_LOCAL_PROVIDER': 'openrouter', 'AX_LOCAL_MODEL': 'wrong-model',
            'AX_LOCAL_PROXY_TOKEN': 'old-global-capability',
        }
        with patch.dict(os.environ, environment, clear=True), \
             patch('ax_local.api.server.create_server') as create:
            server = make_server()
        roles = create.call_args.kwargs['roles']
        self.assertEqual(roles['analyst']['agent'], 'omniroute_free')
        runners = create.call_args.args[0]
        self.assertEqual(set(runners), {'omniroute_free', 'omniroute_cloud', 'omniroute_ops'})
        for name in ('backend_engineer', 'code_reviewer', 'qa_engineer', 'planner', 'tech_lead'):
            self.assertEqual(roles[name]['agent'], 'omniroute_cloud')
        for name in ('chat', 'cron_demo'):
            self.assertEqual(roles[name]['agent'], 'omniroute_free')
        self.assertEqual(runners['omniroute_free'].model, 'ax-free')
        self.assertEqual(runners['omniroute_cloud'].model, 'ax-ollama')
        self.assertIs(runners['omniroute_free'].worker_queue, runners['omniroute_cloud'].worker_queue)
        self.assertNotEqual(runners['omniroute_free'].proxy_token, runners['omniroute_cloud'].proxy_token)
        queue = runners['omniroute_free'].worker_queue
        leases = [(f'occupied-{index}', queue.acquire(f'occupied-{index}'))
                  for index in range(queue.max_workers)]
        with patch.object(runners['omniroute_cloud'], '_run') as run:
            with self.assertRaises(TimeoutError):
                runners['omniroute_cloud'].start_chat('0123456789abcdef', deadline=time.monotonic() + 0.03)
            run.assert_not_called()
        for name, lease in leases:
            queue.release(name, lease)
        self.assertEqual(queue.status()['active'], 0)
        for name, runner in runners.items():
            self.assertEqual(server.provider_routes[runner.proxy_token].name, name)
            self.assertIs(runner.delegation, server.delegation)
            manifest = runner.worker_launch('0123456789abcdef')
            env = manifest['env']
            from urllib.parse import urlsplit
            self.assertEqual(env['HARNESS_UPSTREAM_HOST'],
                             urlsplit(server.provider_routes[runner.proxy_token].base_url).hostname)
            self.assertNotIn('private-cloud-key', json.dumps(manifest))
            self.assertNotIn('private-gateway-key', json.dumps(manifest))
            self.assertNotIn('private-ollama-key', json.dumps(manifest))
            runner.shutdown_worker_queue()

    def test_missing_used_model_is_reported_without_falling_back_to_another_provider(self):
        environment = {
            'AX_LOCAL_WORKER_IMAGE': 'worker@sha256:' + 'a' * 64,
            'AX_LOCAL_BASE_URL': 'http://proxy.test/v1',
            'AX_LOCAL_SESSION_BACKEND': 'file',
            'OPENROUTER_MODEL': 'cloud-model', 'OPENROUTER_API_KEY': 'test-key',
            'OMNIROUTE_FREE_MODEL': 'ax-free',
            'OMNIROUTE_API_KEY': 'test-gateway-key',
        }
        with patch.dict(os.environ, environment, clear=True), \
             self.assertRaisesRegex(ValueError, 'omniroute_cloud.*OMNIROUTE_CLOUD_MODEL'):
            make_server()

    def test_control_plane_host_follows_ax_context(self):
        self.assertEqual(kind_control_plane_host("kind-popot-ax"),
                         "popot-ax-control-plane")

    def test_roles_keep_tools_and_their_own_agent(self):
        environment = {
            "AX_LOCAL_WORKER_IMAGE": "localhost:5001/popot-agent-ax@sha256:" + "a" * 64,
            "OPENROUTER_MODEL": "selected-model",
            "OPENROUTER_API_KEY": "test-key",
            "OLLAMA_CLOUD_MODEL": "deepseek-v4.1-flash:1017", "OLLAMA_API_KEY": "test-ollama-key",
            "OMNIROUTE_FREE_MODEL": "ax-free",
            "OMNIROUTE_CLOUD_MODEL": "ax-ollama",
            "OMNIROUTE_API_KEY": "gateway-key",
            "HARNESS2_IMPROVER_MODEL": "ax-free",
            "AX_LOCAL_BASE_URL": "http://172.18.0.5:8004/v1",
            "AX_LOCAL_SESSION_BACKEND": "file",
        }
        with patch.dict(os.environ, environment, clear=True), patch("ax_local.api.server.create_server") as create:
            server = make_server()
        roles = create.call_args.kwargs["roles"]
        self.assertEqual(roles["backend_engineer"]["agent"], "omniroute_cloud")
        self.assertIn("bash", roles["backend_engineer"]["tools"])
        self.assertEqual(set(create.call_args.args[0]), {"omniroute_free", "omniroute_cloud", "omniroute_ops"})
        self.assertNotIn("allowed_roles", server.delegation.policy)
        self.assertEqual(roles["backend_engineer"]["allowed_roles"], ["qa_engineer", "analyst", "code_reviewer"])
        env = server.delegation.worker_environment("0123456789abcdef", roles["backend_engineer"])
        self.assertEqual(env['AX_DELEGATION_URL'],
                         f"http://172.18.0.5:{server_module.AX_CONFIG['delegation']['port']}")
        import json
        self.assertEqual(json.loads(env["AX_DELEGATION_ROLES"]), roles["backend_engineer"]["allowed_roles"])
        descriptions = json.loads(env["AX_DELEGATION_DESCRIPTIONS"])
        self.assertEqual(set(descriptions), set(roles["backend_engineer"]["allowed_roles"]))
        self.assertEqual(descriptions["code_reviewer"], roles["code_reviewer"]["description"])
        self.assertIn("delegate_task", roles["backend_engineer"]["instructions"])

    def test_container_bind_host_is_configurable(self):
        environment = {
            "AX_LOCAL_WORKER_IMAGE": "localhost:5001/popot-agent-ax@sha256:" + "a" * 64,
            "OPENROUTER_MODEL": "selected-model",
            "OPENROUTER_API_KEY": "test-key",
            "OLLAMA_CLOUD_MODEL": "deepseek-v4.1-flash:1017", "OLLAMA_API_KEY": "test-ollama-key",
            "OMNIROUTE_FREE_MODEL": "ax-free",
            "OMNIROUTE_CLOUD_MODEL": "ax-ollama",
            "OMNIROUTE_API_KEY": "gateway-key",
            "HARNESS2_IMPROVER_MODEL": "ax-free",
            "AX_LOCAL_BASE_URL": "http://172.18.0.5:8004/v1",
            "AX_LOCAL_SESSION_BACKEND": "file",
            "AX_LOCAL_BIND_HOST": "0.0.0.0",
        }
        with patch.dict(os.environ, environment, clear=True), patch("ax_local.api.server.create_server") as create:
            make_server()
        self.assertEqual(create.call_args.kwargs["host"], "0.0.0.0")

    def test_selected_profile_model_parameters_reach_ax_worker(self):
        from ax_local.api.server import ROOT
        from ax_local.api.provider_proxy import Provider, make_upstream_request
        from popot_agents.worker.pi_session import run_session

        profiles = json.loads((ROOT / 'config/agents.json').read_text())
        profiles['openrouter']['model_parameters'] = {
            'reasoning': {'effort': 'high', 'exclude': True}, 'max_tokens': 4096}
        profiles['nous']['model_parameters'] = {'temperature': 0.1}
        profiles['nvidia_nim']['model_parameters'] = {'chat_template_kwargs': {'enable_thinking': True}}
        for provider in ('openrouter', 'nous', 'nvidia_nim'):
            environment = {
                'AX_LOCAL_WORKER_IMAGE': 'worker@sha256:' + 'a' * 64,
                'OPENROUTER_MODEL': 'test', 'OPENROUTER_API_KEY': 'test-key',
                'NOUS_MODEL': 'test', 'NOUS_API_KEY': 'test-key',
                'NVIDIA_MODEL': 'test', 'NVIDIA_API_KEY': 'test-key',
                'OLLAMA_LOCAL_MODEL': 'local-model',
                'AX_LOCAL_BASE_URL': 'http://model.test/v1',
                'AX_LOCAL_SESSION_BACKEND': 'file',
            }
            with self.subTest(provider=provider), patch.dict(os.environ, environment, clear=True), \
                 patch('ax_local.api.server.Path.read_text', return_value=json.dumps(profiles)), \
                 patch('ax_local.api.server.load_roles', return_value={
                     role: {'agent': provider, 'instructions': '', 'tools': []}
                     for role in ('backend_engineer', 'code_reviewer', 'planner')}), \
                 patch('ax_local.api.server.create_server') as create:
                make_server()
            runner = create.call_args.args[0][provider]
            try:
                for role in ('backend_engineer', 'code_reviewer'):
                    manifest = runner.worker_launch('0123456789abcdef', {'_ax_role': role})
                    env = manifest['env']
                    parameters = profiles[provider]['model_parameters']
                    self.assertEqual(json.loads(env['HARNESS_MODEL_PARAMETERS_JSON']), parameters)
                    calls = []

                    def respond(call, timeout):
                        upstream = make_upstream_request(
                            Provider(provider, 'test', 'https://provider.test/v1', None), call.data)
                        calls.append(json.loads(upstream.data))
                        return io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')

                    with patch.dict(os.environ, env, clear=True), \
                         patch('urllib.request.urlopen', side_effect=respond):
                        self.assertEqual(run_session('hello'), 'ok')
                    for key, value in parameters.items():
                        self.assertEqual(calls[0][key], value)
            finally:
                runner.shutdown_worker_queue()


class FakeCron:
    def __init__(self):
        self.closed = 0

    def recover_interrupted(self):
        pass

    def start(self):
        pass

    def close(self):
        self.closed += 1


class FakeProxy:
    def __init__(self):
        self.shutdowns = 0

    def shutdown(self):
        self.shutdowns += 1

    def server_close(self):
        pass


class FakeServer:
    def __init__(self, delegation=None):
        self.provider_routes = {'a2a': SimpleNamespace(name='a2a')}
        self.model_routes = server_module.LiveModelRoutes()
        self.store = SimpleNamespace(get=lambda _session_id: None)
        self.worker_managers = [SimpleNamespace(recover_workers=lambda: None,
                                                worker_pool=None)]
        self.delegation = delegation
        self.cron = FakeCron()
        self.server_address = ('127.0.0.1', 8080)
        self.server_port = 8080

    def serve_forever(self):
        raise KeyboardInterrupt

    def server_close(self):
        pass


class ServerMainTests(unittest.TestCase):
    def make_root(self, temp):
        root = Path(temp).resolve()
        local = root / 'ax_local' / '.local'
        local.mkdir(parents=True)
        (local / 'kubeconfig').write_text('', encoding='utf-8')
        return root

    def make_pool(self):
        pool = SimpleNamespace(started=0, closed=0)
        pool.start = lambda: setattr(pool, 'started', pool.started + 1)
        pool.close = lambda: setattr(pool, 'closed', pool.closed + 1)
        return pool

    def test_main_wires_the_shared_pool_and_closes_it_after_sigterm(self):
        with tempfile.TemporaryDirectory() as temp:
            server, proxy, pool = FakeServer(Mock()), FakeProxy(), self.make_pool()
            server.incidents = Mock()
            startup = []
            start_pool = pool.start

            def recover(name):
                self.assertIs(server.worker_managers[0].worker_pool, pool)
                startup.append(name)

            def start_tracked_pool():
                startup.append('pool')
                start_pool()

            server.delegation.recover_interrupted.side_effect = lambda: recover('delegation')
            server.cron.recover_interrupted = lambda: recover('cron')
            pool.start = start_tracked_pool
            a2a = Mock()
            with patch.object(server_module, 'ROOT', self.make_root(temp)), \
                 patch.object(server_module, 'load_dotenv'), \
                 patch.object(server_module, 'configure_ax_server_tunnel'), \
                 patch.object(server_module, 'network_address_toward',
                              return_value='127.0.0.1'), \
                 patch.object(server_module, 'make_server', return_value=server), \
                 patch.object(server_module, 'start_proxy', return_value=proxy), \
                 patch.object(server_module, 'WorkerPoolController', return_value=pool), \
                 patch.object(server_module, 'KubernetesWorkerPool'), \
                 patch.object(server_module, 'start_a2a_server', return_value=a2a), \
                 patch.object(server_module.signal, 'signal'), \
                 patch.dict(os.environ,
                            {'AX_LOCAL_WORKER_IMAGE': 'worker@sha256:' + 'a' * 64}):
                server_module.main()
                self.assertEqual(os.environ['AX_LOCAL_BASE_URL'],
                                 f"http://popot-api.internal:{server_module.AX_CONFIG['proxy']['port']}/v1")
            self.assertEqual(startup, ['delegation', 'cron', 'pool'])
            server.incidents.start.assert_called_once_with(pool)
            self.assertIs(server.cron.worker_unavailable, server.incidents.worker_unavailable)
            server.incidents.close.assert_called_once_with()
            a2a.server_close.assert_called_once_with()
            self.assertEqual(pool.started, 1)
            self.assertEqual(pool.closed, 1)
            self.assertEqual(server.worker_managers[0].worker_pool, pool)
            self.assertEqual(proxy.shutdowns, 1)

    def test_main_closes_the_pool_when_startup_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            delegation = SimpleNamespace(close=lambda: None,
                                         recover_interrupted=lambda: None)
            server, proxy, pool = FakeServer(delegation), FakeProxy(), self.make_pool()
            with patch.object(server_module, 'ROOT', self.make_root(temp)), \
                 patch.object(server_module, 'load_dotenv'), \
                 patch.object(server_module, 'configure_ax_server_tunnel'), \
                 patch.object(server_module, 'network_address_toward',
                              return_value='127.0.0.1'), \
                 patch.object(server_module, 'make_server', return_value=server), \
                 patch.object(server_module, 'start_proxy', return_value=proxy), \
                 patch.object(server_module, 'WorkerPoolController', return_value=pool), \
                 patch.object(server_module, 'KubernetesWorkerPool'), \
                 patch.object(server_module, 'start_a2a_server',
                              side_effect=RuntimeError('a2a down')), \
                 patch.object(server_module.signal, 'signal'), \
                 patch.dict(os.environ,
                            {'AX_LOCAL_WORKER_IMAGE': 'worker@sha256:' + 'a' * 64}):
                with self.assertRaisesRegex(RuntimeError, 'a2a down'):
                    server_module.main()
            self.assertEqual(pool.closed, 1)
            self.assertEqual(proxy.shutdowns, 1)


if __name__ == "__main__":
    unittest.main()


class FalsyPool:
    def __init__(self):
        self.started = 0
        self.closed = 0

    def start(self):
        self.started += 1

    def close(self):
        self.closed += 1

    def __bool__(self):
        return False


class ServerMainFalsyPoolTests(unittest.TestCase):
    def make_root(self, temp):
        root = Path(temp).resolve()
        local = root / 'ax_local' / '.local'
        local.mkdir(parents=True)
        (local / 'kubeconfig').write_text('', encoding='utf-8')
        return root

    def test_sigterm_skips_closing_a_pool_that_reports_itself_stopped(self):
        with tempfile.TemporaryDirectory() as temp:
            server, proxy, pool = FakeServer(), FakeProxy(), FalsyPool()
            a2a = SimpleNamespace(server_close=lambda: None, shutdown=lambda: None)
            with patch.object(server_module, 'ROOT', self.make_root(temp)), \
                 patch.object(server_module, 'load_dotenv'), \
                 patch.object(server_module, 'configure_ax_server_tunnel'), \
                 patch.object(server_module, 'network_address_toward',
                              return_value='127.0.0.1'), \
                 patch.object(server_module, 'make_server', return_value=server), \
                 patch.object(server_module, 'start_proxy', return_value=proxy), \
                 patch.object(server_module, 'WorkerPoolController', return_value=pool), \
                 patch.object(server_module, 'KubernetesWorkerPool'), \
                 patch.object(server_module, 'start_a2a_server', return_value=a2a), \
                 patch.object(server_module.signal, 'signal'), \
                 patch.dict(os.environ,
                            {'AX_LOCAL_WORKER_IMAGE': 'worker@sha256:' + 'a' * 64}):
                server_module.main()
            self.assertEqual(pool.started, 1)
            self.assertEqual(pool.closed, 0)
            self.assertEqual(server.cron.closed, 1)

    def test_failed_startup_skips_closing_a_pool_that_reports_itself_stopped(self):
        with tempfile.TemporaryDirectory() as temp:
            delegation = SimpleNamespace(close=lambda: None,
                                         recover_interrupted=lambda: None)
            server, proxy, pool = FakeServer(delegation), FakeProxy(), FalsyPool()
            with patch.object(server_module, 'ROOT', self.make_root(temp)), \
                 patch.object(server_module, 'load_dotenv'), \
                 patch.object(server_module, 'configure_ax_server_tunnel'), \
                 patch.object(server_module, 'network_address_toward',
                              return_value='127.0.0.1'), \
                 patch.object(server_module, 'make_server', return_value=server), \
                 patch.object(server_module, 'start_proxy', return_value=proxy), \
                 patch.object(server_module, 'WorkerPoolController', return_value=pool), \
                 patch.object(server_module, 'KubernetesWorkerPool'), \
                 patch.object(server_module, 'start_a2a_server',
                              side_effect=RuntimeError('a2a down')), \
                 patch.object(server_module.signal, 'signal'), \
                 patch.dict(os.environ,
                            {'AX_LOCAL_WORKER_IMAGE': 'worker@sha256:' + 'a' * 64}):
                with self.assertRaisesRegex(RuntimeError, 'a2a down'):
                    server_module.main()
            self.assertEqual(pool.started, 1)
            self.assertEqual(pool.closed, 0)
            self.assertEqual(server.cron.closed, 1)


def test_model_route_listener_is_started_and_closed_with_ax(monkeypatch):
    import pytest

    for start_error in (None, OSError('socket permissions')):
        server, proxy = FakeServer(), FakeProxy()
        listener = Mock()
        listener.start.side_effect = start_error
        monkeypatch.setenv('POPOT_MODEL_ROUTE_SOCKET', '/tmp/fixture-routes/notify.sock')
        with patch.object(server_module, 'make_server', return_value=server), \
             patch.object(server_module, 'configure_ax_server_tunnel'), \
             patch.object(server_module, 'start_proxy', return_value=proxy), \
             patch.object(server_module, 'KubernetesWorkerPool'), \
             patch.object(server_module, 'WorkerPoolController'), \
             patch.object(server_module, 'RouteNotificationServer', return_value=listener) as factory:
            if start_error:
                with pytest.raises(OSError, match='socket permissions'):
                    server_module._run_server('fixture', '127.0.0.1', '/tmp/config')
                listener.shutdown.assert_not_called()
            else:
                server, pool, proxy, a2a, tracer = server_module._run_server(
                    'fixture', '127.0.0.1', '/tmp/config')
                server_module._close_server_components(server, pool, proxy, tracer, a2a)
                listener.shutdown.assert_called_once()
            factory.assert_called_once_with('/tmp/fixture-routes/notify.sock', server.model_routes)
            listener.server_close.assert_called_once()


def test_server_starts_and_stops_provider_feedback(monkeypatch, tmp_path):
    monkeypatch.setenv('AX_WORKER_LEASE_DIR', str(tmp_path))
    monkeypatch.setenv('COGNEE_API_URL', 'http://memory.test')
    monkeypatch.setenv('COGNEE_PASSWORD', 'fixture')
    server = FakeServer()
    runner, = server.worker_managers
    runner.model_provider = 'fixture'
    runner.harness2_environment = {'HARNESS2_IMPROVER_MODEL': 'ax-free'}
    server_module._start_worker_services(server.worker_managers, None, None)
    try:
        queue = runner.harness2_feedback
        assert queue.directory == tmp_path / 'harness2' / runner.model_provider
        assert queue.thread.is_alive()
    finally:
        server_module._close_server_components(server, None, None, None)
    assert not queue.thread.is_alive()


def test_invalid_memory_configuration_keeps_worker_services_available(monkeypatch, capsys):
    monkeypatch.setenv('COGNEE_API_URL', 'invalid')
    monkeypatch.setenv('COGNEE_PASSWORD', 'fixture')
    runner = SimpleNamespace(harness2_environment={'HARNESS2_IMPROVER_MODEL': 'ax-free'})
    pool = Mock()
    server_module._start_worker_services([runner], pool, SimpleNamespace(token='grant'))
    assert runner.worker_pool is pool
    assert runner.web_token == 'grant'
    assert not hasattr(runner, 'harness2_feedback')
    assert capsys.readouterr().out.strip() == 'Harness2 reflection unavailable: ValueError'


def test_github_webhook_is_closed_with_the_api():
    server = FakeServer()
    server.github_webhook = Mock()
    server_module._close_server_components(server, None, None, None)
    server.github_webhook.shutdown.assert_called_once()
    server.github_webhook.server_close.assert_called_once()


def test_unknown_primary_profile_is_rejected(monkeypatch):
    import pytest

    monkeypatch.setenv('AX_PRIMARY_PROFILE', 'fixture-unknown')
    with pytest.raises(ValueError, match='Unknown AX_PRIMARY_PROFILE'):
        server_module._select_profiles({}, {})


def test_session_backend_factory_supports_postgres_and_validates_kind(monkeypatch):
    import pytest

    monkeypatch.setenv('AX_LOCAL_SESSION_BACKEND', 'postgres')
    with patch('popot_agents.orchestrator.postgres_session_store.PostgresSessionStore') as pg:
        assert server_module._session_store() is pg.return_value
        pg.assert_called_once_with()
    monkeypatch.setenv('AX_LOCAL_SESSION_BACKEND', 'unsupported')
    with pytest.raises(ValueError, match='must be postgres or file'):
        server_module._session_store()
