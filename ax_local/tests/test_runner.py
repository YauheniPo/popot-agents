import io
import json
import os
import socket
import subprocess
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ax_local.api.ax_runner import AxAgentRunner, AxChat
from ax_local.config import AX_CONFIG
from popot_agents.orchestrator.main import AgentRunError
from popot_agents.runtime_config import RUNTIME


class AxRunnerTests(unittest.TestCase):
    def test_repository_bundle_uses_control_payload_instead_of_bounded_environment(self):
        payload = {'revision': 'a' * 40, 'sha256': 'b' * 64, 'content': 'x' * 40000}
        manifest = self.runner.worker_launch('c' * 16, {'_ax_delegation': {'repository_bundle': payload}})
        environment = manifest['env']
        self.assertNotIn('_ax_delegation', json.loads(environment['HARNESS_ROLE_JSON']))
        chat = AxChat(self.runner, 'popot-chat-' + 'c' * 16, 30, repository_bundle=payload)
        with patch.object(chat, 'resume'), patch.object(self.runner, 'remote', return_value={'answer': 'verified'}) as remote:
            chat.send('verify source')
        self.assertEqual(remote.call_args.args[1]['repository_bundle'], payload)

    def test_gateway_only_permits_external_tls_for_internet_roles(self):
        for internet in (True, False):
            config = {'permissions': {'internet': internet}}
            gateway = self.runner.gateway_manifest(config)
            rules = gateway['spec']['egress']
            tls = [rule['tlsPassthrough'] for rule in rules if 'tlsPassthrough' in rule]
            self.assertEqual(bool(tls), internet)
            if internet:
                self.assertIn("github.com", tls[0]["hostnames"])
                self.assertIn("galaxy.ansible.com", tls[0]["hostnames"])
                self.assertNotIn("*.ansible.com", tls[0]["hostnames"])
                self.assertNotIn("*", tls[0]["hostnames"])
                self.assertEqual(tls[0]["ports"], {"numbers": [443]})
            task = self.runner.task_manifest("0123456789abcdef", config)
            self.assertEqual(task['spec']['gateway']['name'], gateway['metadata']['name'])

    def test_resume_delivers_role_environment_only_over_stdin(self):
        chat = AxChat(self.runner, 'popot-chat-' + 'd' * 16, 90,
                      launch={'command': ['python'], 'env': {'AX_PROXY_TOKEN': 'fixture'}})
        with patch.object(self.runner, '_run') as run:
            self.runner._start_worker(chat, lambda limit: min(limit, 31))
        resume, ssh = run.call_args_list
        self.assertEqual(resume.args, ('resume', 'task', chat.container_name))
        self.assertEqual(ssh.args[:3], ('ssh', chat.container_name, '--'))
        self.assertNotIn('fixture', str(ssh.args))
        self.assertEqual(json.loads(ssh.kwargs['input']), chat.launch)
        self.assertEqual(ssh.kwargs['timeout'], 31)

    def test_resume_failure_never_reissues_a_write(self):
        missing = subprocess.CompletedProcess([], 1, '', 'NotFound')
        ok = subprocess.CompletedProcess([], 0, '', '')
        with patch.object(self.runner, '_run', side_effect=[
                missing, ok, ok, AgentRunError('rejected'), missing]) as run, self.assertRaisesRegex(AgentRunError, 'rejected'):
            self.runner.start_chat("0123456789abcdef")
        self.assertEqual([call.args[0] for call in run.call_args_list], ['get', 'apply', 'apply', 'resume', 'delete'])
        self.assertEqual([json.loads(call.kwargs['input'])['kind'] for call in run.call_args_list[1:3]],
                         ['Gateway', 'Task'])

    def test_transport_disconnect_recovers_the_same_request_without_resending_work(self):
        failure = self.runner._command_error('ssh', subprocess.CompletedProcess([], 1, '',
            'Error: receiving output stream: rpc error: code = Unavailable desc = EOF, '
            'received prior goaway: code: NO_ERROR'))
        progress = []
        with patch.object(self.runner, '_remote_command', side_effect=[
                failure, failure, {'answer': 'original result'}]) as command, \
             patch('ax_local.api.ax_runner.time.sleep'):
            result = self.runner.remote('task', {'action': 'message', 'message': 'publish'},
                                        timeout=10, on_progress=progress.append)
        requests = [json.loads(call.args[1])
                    for call in command.call_args_list]
        self.assertEqual([p['action'] for p in requests], ['message', 'recover', 'recover'])
        self.assertEqual(len({p['request_id'] for p in requests}), 1)
        self.assertTrue(all('message' not in p for p in requests[1:]))
        self.assertEqual(result['answer'], 'original result')
        self.assertEqual(json.loads(progress[-1])['event'], 'worker_reconnected')
        self.assertLessEqual(command.call_args_list[-1].kwargs['timeout'], 10)

    def test_unknown_recovery_does_not_fall_back_to_executing_the_message(self):
        failure = self.runner._command_error('ssh', subprocess.CompletedProcess([], 1, '',
            'Error: starting process: rpc error: code = Unavailable'))
        with patch.object(self.runner, '_remote_command', side_effect=[failure,
                {'error': 'result unavailable', 'error_type': 'RecoveryUnavailable'}]) as command, \
             patch('ax_local.api.ax_runner.time.sleep'):
            result = self.runner.remote('task', {'action': 'message', 'message': 'publish'}, timeout=3)
        self.assertEqual(result['error_type'], 'RecoveryUnavailable')
        self.assertEqual(command.call_count, 2)

    def test_message_recovery_is_bounded_by_the_original_deadline(self):
        clock = [0]

        def disconnect(*args, **kwargs):
            clock[0] = 11
            raise self.runner._command_error('ssh', subprocess.CompletedProcess([], 1, '',
                'Error: receiving output stream: rpc error: code = Unavailable'))

        with patch.object(self.runner, '_remote_command', side_effect=disconnect) as command, \
             patch('ax_local.api.ax_runner.time.monotonic', side_effect=lambda: clock[0]), \
             patch('ax_local.api.ax_runner.time.sleep') as sleep:
            with self.assertRaises(subprocess.TimeoutExpired):
                self.runner.remote('task', {'action': 'message', 'message': 'publish'}, timeout=10)
        command.assert_called_once()
        sleep.assert_not_called()

    def test_application_errors_are_not_retried_as_network_failures(self):
        failure = self.runner._command_error('ssh', subprocess.CompletedProcess([], 1, '',
            'Error: permission denied'))
        with patch.object(self.runner, '_remote_command', side_effect=failure) as command:
            with self.assertRaises(AgentRunError):
                self.runner.remote('task', {'action': 'message', 'message': 'publish'})
        command.assert_called_once()

    def test_stream_enforces_the_configured_response_line_limit(self):
        from ax_local.worker.remote_client import RESPONSE_PREFIX
        real_popen = subprocess.Popen
        payload = {'answer': 'x' * 100}
        response = RESPONSE_PREFIX + json.dumps(payload)

        def spawn(*args, **kwargs):
            return real_popen([sys.executable, '-c', 'import sys; print(sys.argv[1])', response], **kwargs)

        with patch('ax_local.api.ax_runner.subprocess.Popen', side_effect=spawn):
            with patch.dict(RUNTIME['limits'], socket_message_bytes=len(response) + 1):
                result = self.runner._stream_command(('ssh', 'fixture-task'), 10, lambda message: None, '{}\n')
                self.assertEqual(json.loads(result.stdout.removeprefix(RESPONSE_PREFIX)), payload)
            with patch.dict(RUNTIME['limits'], socket_message_bytes=len(response)):
                with self.assertRaisesRegex(AgentRunError, 'worker response is too large'):
                    self.runner._stream_command(('ssh', 'fixture-task'), 10, lambda message: None, '{}\n')

    def test_unterminated_reply_respects_limit_and_polls_model_routes(self):
        from ax_local.api.model_routes import LiveModelRoutes

        real_popen = subprocess.Popen
        def spawn(*args, **kwargs):
            return real_popen([sys.executable, '-c', 'import sys; sys.stdout.write("x" * 50)'], **kwargs)

        with LiveModelRoutes().listen('fixture-task', lambda _message: None) as stream, \
             patch.object(stream, 'flush', wraps=stream.flush) as flush, \
             patch('ax_local.api.ax_runner.subprocess.Popen', side_effect=spawn), \
             patch.dict(RUNTIME['limits'], socket_message_bytes=50):
            with self.assertRaisesRegex(AgentRunError, 'worker response is too large'):
                self.runner._stream_command(('ssh', 'fixture-task'), 10, stream, '{}\n')
            flush.assert_called()

    def test_stream_failure_keeps_bounded_redacted_stderr_and_does_not_retry(self):
        from ax_local.api.delegation import _worker_failure
        secret = 'fixture-stream-capability'
        self.runner.proxy_token = secret
        real_popen = subprocess.Popen
        program = "import sys; sys.stderr.write('x'*10000 + '\\nconnection refused ' + sys.argv[1]); sys.exit(7)"
        def spawn(*args, **kwargs):
            return real_popen([sys.executable, '-c', program, secret], **kwargs)
        with patch('ax_local.api.ax_runner.subprocess.Popen', side_effect=spawn) as popen:
            with self.assertRaises(AgentRunError) as caught:
                self.runner._stream_command(('ssh', 'fixture-task'), 5, lambda message: None, '{}\n')
        _, failure = _worker_failure(caught.exception, 'worker_message')
        self.assertEqual(failure['diagnostic']['command'], 'ssh')
        self.assertEqual(failure['diagnostic']['exit_code'], 7)
        self.assertIn('connection refused', failure['diagnostic']['stderr'])
        self.assertLessEqual(len(failure['diagnostic']['stderr']), 2000)
        self.assertNotIn(secret, json.dumps(failure))
        self.assertEqual(popen.call_count, 1)

    def test_failed_command_retains_bounded_redacted_diagnostics(self):
        from ax_local.api.delegation import _worker_failure
        secret = 'fixture-secret-value'
        self.runner.proxy_token = 'ephemeral-capability-value'
        self.runner.delegation = SimpleNamespace(tokens={'hashed-lookup-key': SimpleNamespace(
            token='child-capability-value', probe_token='probe-capability-value')})
        result = subprocess.CompletedProcess([], 7, '',
            'x' * 3000 + '\nconnection refused ' + self.runner.proxy_token +
            ' child-capability-value probe-capability-value; token=' + secret)
        with patch.dict(os.environ, {'MODEL_API_KEY': secret}), \
             patch('ax_local.api.ax_runner.subprocess.run', return_value=result):
            with self.assertRaises(AgentRunError) as caught:
                self.runner._run('apply', '-f', '-', input='private task environment')
        _, failure = _worker_failure(caught.exception, 'worker_startup')
        self.assertEqual(failure['code'], 'ax_command_failed')
        self.assertEqual(failure['diagnostic']['exit_code'], 7)
        self.assertEqual(failure['diagnostic']['command'], 'apply')
        self.assertIn('connection refused', failure['diagnostic']['stderr'])
        self.assertLessEqual(len(failure['diagnostic']['stderr']), 2000)
        self.assertNotIn(secret, json.dumps(failure))
        self.assertNotIn(self.runner.proxy_token, json.dumps(failure))
        self.assertNotIn('child-capability-value', json.dumps(failure))
        self.assertNotIn('probe-capability-value', json.dumps(failure))
        self.assertNotIn('private task environment', json.dumps(failure))

    def test_git_identity_enters_only_pr_publisher_task_environment(self):
        from pathlib import Path
        directory = Path(__file__).resolve().parents[2] / 'config/roles'
        values = {name: 'fixture' for name in RUNTIME['role_env_names']}
        values.update(GIT_AUTHOR_NAME='Owner', GIT_AUTHOR_EMAIL='owner@example.com')
        with patch.dict(os.environ, values):
            for path in directory.glob('*.json'):
                role = json.loads(path.read_text())
                env = self.runner.worker_launch('0123456789abcdef', role)['env']
                can_publish = 'create_pull_request' in role.get('mcpServers', {}).get('github', {}).get('tools', [])
                self.assertEqual('GIT_AUTHOR_NAME' in env, can_publish, path.stem)
                self.assertEqual('GIT_AUTHOR_EMAIL' in env, can_publish, path.stem)
                if can_publish:
                    self.assertEqual(env['GIT_AUTHOR_NAME'], 'Owner')
                    self.assertEqual(env['GIT_AUTHOR_EMAIL'], 'owner@example.com')
                self.assertNotIn("AX_CAPABILITIES_JSON", env)

    def test_server_checkpoints_and_delegation_inputs_do_not_enter_worker_environment(self):
        role = {'_ax_role': 'code_reviewer', '_workflow_coordinator': True,
                'instructions': 'Review the supplied change', 'tools': ['calculate'],
                '_ax_delegation': {'input': 'контекст ' * 6000, 'parent_session_id': 'a' * 16},
                '_workflow': {'checkpoint': {'messages': ['x' * 40000]}}}
        manifest = self.runner.worker_launch('0123456789abcdef', role)
        env = manifest['env']
        self.assertLessEqual(max(len(value.encode()) for value in env.values()), 32768)
        worker_role = json.loads(env['HARNESS_ROLE_JSON'])
        self.assertNotIn('_ax_delegation', worker_role)
        self.assertNotIn('_workflow', worker_role)
        self.assertTrue(worker_role['_workflow_coordinator'])
        self.assertEqual(worker_role['tools'], ['calculate'])
        self.assertEqual(role['_ax_delegation']['input'], 'контекст ' * 6000)
        self.assertEqual(role['_workflow']['checkpoint']['messages'], ['x' * 40000])

    def test_resource_metrics_identify_root_call_and_child_agent(self):
        role={'_ax_role':'code_reviewer','agent':'omniroute_cloud',
              '_ax_metrics_call_id':'call-root',
              '_ax_delegation':{'root_session_id':'a'*16,'root_call_id':'call-root'}}
        env=self.runner.worker_launch('b'*16,role)['env']
        metrics = env
        self.assertEqual(metrics['POPOT_RESOURCE_METRICS_SESSION_ID'],'b'*16)
        self.assertEqual(metrics['POPOT_RESOURCE_METRICS_ROOT_SESSION_ID'],'a'*16)
        self.assertEqual(metrics['POPOT_RESOURCE_METRICS_CALL_ID'],'call-root')
        self.assertEqual(metrics['POPOT_RESOURCE_METRICS_AGENT'],'omniroute_cloud')
        self.assertNotIn('_ax_metrics_call_id',json.loads(env['HARNESS_ROLE_JSON']))

    def test_invalid_delegated_root_session_falls_back_to_the_task_session(self):
        role={'_ax_role':'code_reviewer',
              '_ax_delegation':{'root_session_id':'not-a-session','root_call_id':'call-root'}}
        env=self.runner.worker_launch('b'*16,role)['env']
        metrics = env
        self.assertEqual(metrics['POPOT_RESOURCE_METRICS_ROOT_SESSION_ID'],'b'*16)
        self.assertEqual(metrics['POPOT_RESOURCE_METRICS_CALL_ID'],'call-root')

    def test_backend_task_with_delegation_fits_ax_environment_limit(self):
        role = json.loads((Path(__file__).resolve().parents[2] /
                           'config/roles/backend_engineer.json').read_text())
        role.update(_ax_role='backend_engineer', _ax_metrics_call_id='call-root')
        self.runner.proxy_token = 'proxy-token'
        self.runner.upstream_host = 'upstream.example'
        self.runner.model_parameters = {'temperature': 0.5}
        self.runner.delegation = SimpleNamespace(
            worker_environment=lambda *_: {'AX_DELEGATION_URL': 'http://delegate',
                                           'AX_DELEGATION_TOKEN': 'grant'},
            policy={'poll_interval_seconds': 1})
        with patch.dict(os.environ, {name: 'fixture' for name in role['env_names']}):
            env = self.runner.worker_launch('a' * 16, role)['env']
        self.assertEqual(env["AX_DELEGATION_TOKEN"], "grant")
        self.assertNotIn("AX_CAPABILITIES_JSON", env)

    def test_control_socket_is_outside_the_tool_owned_workspace(self):
        manifest = self.runner.worker_launch('0123456789abcdef', {'tools': ['bash']})
        env = manifest['env']
        self.assertEqual(env['HARNESS_SOCKET_PATH'], '/run/popot/chat.sock')
        self.assertEqual(env['POPOT_TOOLS_UID'], '10001')

    def test_oversized_request_is_rejected_before_any_remote_side_effect(self):
        payload = {'messages': ['я' * 128]}
        limit = len(json.dumps(payload, ensure_ascii=False).encode())
        with patch.dict(RUNTIME['limits'], socket_message_bytes=limit), \
             patch.object(self.runner, '_remote_command') as command:
            with self.assertRaisesRegex(AgentRunError, 'too large'):
                self.runner.remote('task', payload)
        command.assert_not_called()

    def test_metrics_role_is_task_identity_and_defaults_to_unassigned(self):
        from ax_local.worker.process_metrics import ProcessMetrics, make_payload
        sample = dict(pid=41, name='python', start_ticks=900, cpu_seconds=2.5,
                      rss_bytes=8192, virtual_bytes=16384, threads=3)
        for config, expected in [({'_ax_role': 'backend_engineer',
                                  'instructions': 'private instructions'}, 'backend_engineer'),
                                 ({}, 'unassigned')]:
            manifest = self.runner.worker_launch('0123456789abcdef', config)
            env = manifest['env']
            with patch.dict(os.environ, env, clear=True):
                exporter = ProcessMetrics.from_env()
            payload = make_payload([sample], task=exporter.task, role=exporter.role,
                                   timestamp_ns=123456789)
            metrics = payload['resourceMetrics'][0]['scopeMetrics'][0]['metrics']
            for metric in metrics:
                point = metric.get('sum', metric.get('gauge'))['dataPoints'][0]
                labels = {a['key']: a['value']['stringValue'] for a in point['attributes']}
                self.assertEqual(labels['role'], expected)
                self.assertEqual(labels['task'], 'popot-chat-0123456789abcdef')
            self.assertNotIn('private instructions', json.dumps(payload))

    def test_memory_dns_outage_does_not_prevent_worker_startup(self):
        with patch.dict(RUNTIME, {'role_env_names': ['COGNEE_API_URL', 'COGNEE_PASSWORD']}), \
             patch.dict(os.environ, {'COGNEE_API_URL': 'http://popot-cognee.internal:8000',
                                     'COGNEE_PASSWORD': 'memory-password'}), \
             patch('socket.gethostbyname', side_effect=socket.gaierror('memory offline')):
            manifest = self.runner.worker_launch('0123456789abcdef', {
                'env_names': ['COGNEE_API_URL', 'COGNEE_PASSWORD'],
            })
        env = manifest['env']
        self.assertEqual(env['COGNEE_API_URL'], 'http://popot-cognee.internal:8000')

    def test_task_adds_only_selected_role_env_values(self):
        with patch.dict(RUNTIME, {"role_env_names": ["GITHUB_TOKEN"]}), \
             patch.dict(os.environ, {"GITHUB_TOKEN": "selected-secret", "OTHER_TOKEN": "other-secret"}):
            manifest = self.runner.worker_launch("0123456789abcdef", {
                "instructions": "x", "tools": [], "env_names": ["GITHUB_TOKEN"]})
        env = manifest['env']
        self.assertEqual(env["GITHUB_TOKEN"], "selected-secret")
        self.assertNotIn("OTHER_TOKEN", env)
        self.assertNotIn("selected-secret", env["HARNESS_ROLE_JSON"])
        self.assertEqual(json.loads(env["HARNESS_TOOL_ENV_NAMES_JSON"]), ["GITHUB_TOKEN"])
        with patch.dict(RUNTIME, {"role_env_names": []}), \
             patch.dict(os.environ, {"GITHUB_TOKEN": "selected-secret"}):
            revoked = self.runner.worker_launch("0123456789abcdef", {
                "env_names": ["GITHUB_TOKEN"]})
        self.assertNotIn("GITHUB_TOKEN", revoked["env"])
        revoked_env = revoked['env']
        self.assertEqual(json.loads(revoked_env["HARNESS_TOOL_ENV_NAMES_JSON"]), [])

    def test_task_rejects_missing_role_env_without_exposing_values(self):
        with patch.dict(RUNTIME, {"role_env_names": ["GITHUB_TOKEN"]}), \
             patch.dict(os.environ, {"GITHUB_TOKEN": ""}):
            with self.assertRaisesRegex(Exception, "GITHUB_TOKEN"):
                self.runner.worker_launch("0123456789abcdef", {"env_names": ["GITHUB_TOKEN"]})

    def setUp(self):
        self.runner = AxAgentRunner(
            image="localhost:5001/popot-agent-ax@sha256:" + "a" * 64,
            model="test-model",
            base_url="http://host.docker.internal:11434/v1",
            context="kind-popot-ax",
            tool_mode=True,
        )

    def test_task_uses_existing_harness_without_credential_values(self):
        manifest = self.runner.worker_launch("0123456789abcdef", {
            "instructions": "Be concise", "tools": ["calculate"],
        })
        task = self.runner.task_manifest("0123456789abcdef")
        self.assertEqual(task["kind"], "Task")
        self.assertEqual(task["metadata"]["name"], "popot-chat-0123456789abcdef")
        self.assertEqual(manifest["command"], ["python", "-u", "-m", "ax_local.worker.entrypoint"])
        self.assertNotIn("HARNESS_ROLE_JSON", json.dumps(task))
        env = manifest["env"]
        self.assertEqual(env["HARNESS_MODEL"], "test-model")
        self.assertEqual(env["HARNESS_SESSION_MODE"], "http")
        self.assertEqual(json.loads(env["HARNESS_ROLE_JSON"])["tools"], ["calculate"])
        self.assertNotIn("OPENROUTER_API_KEY", json.dumps(manifest))

    def test_global_tool_mode_applies_to_saved_roles_within_their_permissions(self):
        stored_role = {"tools": ["calculate"], "permissions": {"workspace": "persistent"},
                       "mcpServers": {"git": {"tools": ["git_status"]}}}
        with patch.dict(AX_CONFIG, {"tool_mode": False}):
            runner = AxAgentRunner(self.runner.image, self.runner.model, self.runner.base_url)
        manifest = runner.worker_launch("0123456789abcdef", stored_role)
        env = manifest['env']
        worker_role = json.loads(env["HARNESS_ROLE_JSON"])
        self.assertNotIn("utc_time", worker_role["tools"])
        self.assertIn("write_file", worker_role["tools"])
        self.assertNotIn("bash", worker_role["tools"])
        self.assertNotIn("git_clone", worker_role["tools"])
        self.assertEqual(worker_role["permissions"], stored_role["permissions"])
        self.assertEqual(worker_role["mcpServers"], stored_role["mcpServers"])
        self.assertEqual(stored_role["tools"], ["calculate"])

    def test_expanded_shell_tools_avoid_duplicate_clock_and_calculator_unless_requested(self):
        runner = AxAgentRunner(self.runner.image, self.runner.model, self.runner.base_url, tool_mode=False)
        role = {'tools': [], 'permissions': {'workspace': 'persistent', 'shell': True}}
        allowed = set(runner._worker_role(role)['tools'])
        self.assertIn('bash', allowed)
        self.assertFalse({'calculate', 'utc_time', 'run_checks', 'download_file', 'pr_readiness'} & allowed)
        for tool in ('calculate', 'utc_time'):
            explicit = runner._worker_role({**role, 'tools': [tool]})
            self.assertEqual(set(explicit['tools']), allowed | {tool})

    def test_work_roles_use_shell_without_implicit_specialized_tools(self):
        root = Path(__file__).parents[2] / 'config' / 'roles'
        for mode in (False, True):
            runner = AxAgentRunner(self.runner.image, self.runner.model, self.runner.base_url, tool_mode=mode)
            self.addCleanup(runner.shutdown_worker_queue)
            for path in root.glob('*.json'):
                with self.subTest(role=path.stem, mode=mode):
                    role = json.loads(path.read_text())
                    env = runner.worker_launch('a' * 16, {**role, 'env_names': []})['env']
                    launched = json.loads(env['HARNESS_ROLE_JSON'])
                    exposed = set(launched['tools'])
                    if path.stem == 'cron_demo':
                        self.assertEqual(exposed, {'utc_time'})
                        continue
                    self.assertIn('bash', exposed)
                    self.assertTrue(role['permissions']['shell'])
                    self.assertFalse({'calculate', 'utc_time'} & exposed)
                    if path.stem in {'chat', 'analyst', 'tech_lead', 'project_operator'}:
                        self.assertEqual(exposed, {'bash'})
                        self.assertEqual(launched['permissions']['workspace'], 'temporary')
                    else:
                        self.assertEqual(launched['permissions']['workspace'], 'persistent')

    def test_evals_probes_and_consultations_keep_configured_tools_in_expanded_mode(self):
        with patch.dict(AX_CONFIG, {"tool_mode": False}):
            probe_runner = AxAgentRunner(self.runner.image, self.runner.model, self.runner.base_url)
            eval_runner = AxAgentRunner(self.runner.image, self.runner.model, self.runner.base_url,
                                        tool_mode=True)
        role = {"tools": ["calculate"], "permissions": {"workspace": "persistent"}}
        for runner, config in ((probe_runner, {**role, "_ax_harness2_probe": True}),
                               (probe_runner, {**role, "_ax_delegation": {"consultation": True}}),
                               (eval_runner, role)):
            manifest = runner.worker_launch("0123456789abcdef", config)
            env = manifest['env']
            self.assertEqual(json.loads(env["HARNESS_ROLE_JSON"])["tools"], ["calculate"])

    def test_only_tool_roles_request_privilege_drop_capabilities(self):
        for config in ({"tools": ["bash"]}, {"tools": ["write_file"]},
                       {"mcpServers": {"fetch": {}}}, {"tools": ["calculate"]}, {}):
            with self.subTest(config=config):
                manifest = self.runner.worker_launch("0123456789abcdef", config)
                env = manifest['env']
                if config.get("mcpServers") or set(config.get("tools", [])) & {"bash", "write_file"}:
                    self.assertEqual(env["POPOT_TOOLS_UID"], "10001")
                else:
                    self.assertNotIn("POPOT_TOOLS_UID", env)

    def test_task_uses_proxy_capability_not_provider_key(self):
        runner = AxAgentRunner(
            image=self.runner.image, model="example/model",
            base_url="http://172.18.0.5:8004/v1", context="kind-popot-ax",
            proxy_token="session-capability",
        )
        manifest = runner.worker_launch("0123456789abcdef")
        env = manifest['env']
        self.assertEqual(env["HARNESS_API_KEY_ENV"], "AX_PROXY_TOKEN")
        self.assertEqual(env["AX_PROXY_TOKEN"], "session-capability")
        self.assertNotIn("private-provider-key", json.dumps(manifest))

    def test_ax_04_manifest_uses_profile_and_session_id(self):
        manifest = self.runner.task_manifest("0123456789abcdef")
        self.assertEqual(manifest["metadata"]["atespace"], AX_CONFIG["atespace"])
        spec = manifest["spec"]
        self.assertEqual(spec["profile"], {"image": self.runner.image,
            "resources": {"limits": AX_CONFIG["task_resources"]["limits"]}})
        self.assertEqual(spec["commands"], ["chmod", "0711", "/workspace"])
        self.assertEqual(spec["debug"], AX_CONFIG["task_debug"])
        self.assertEqual(spec["sessionId"], "0123456789abcdef")
        self.assertTrue(spec["gateway"]["name"])
        self.assertFalse({"image", "command", "workspaces", "resources"} & spec.keys())

    def test_task_uses_data_snapshots(self):
        env = self.runner.worker_launch("0123456789abcdef")["env"]
        self.assertEqual(env["POPOT_SESSION_SNAPSHOT"], "data")

    def test_requires_local_context_and_digest_image(self):
        with self.assertRaises(ValueError):
            AxAgentRunner(image="worker:latest", model="x", base_url="http://localhost:1/v1")
        with self.assertRaises(ValueError):
            AxAgentRunner(image=self.runner.image, model="x", base_url="http://localhost:1/v1",
                          context="production")

    def test_chat_send_and_restore_use_ax_ssh_without_stdin(self):
        chat = AxChat(self.runner, "popot-chat-0123456789abcdef", 12)
        with patch.object(self.runner, "remote", side_effect=[
            {"status": "ok"}, {"answer": "hello"},
        ]) as remote:
            chat.restore([{"role": "user", "content": "hi"},
                          {"role": "assistant", "content": "hello"}])
            self.assertEqual(chat.send("again"), {"answer": "hello"})
        self.assertEqual(remote.call_args_list[0].args[1]["action"], "restore")
        self.assertEqual(remote.call_args_list[1].args[1]["message"], "again")

    def test_chat_skips_reflection_without_memory_credentials(self):
        self.runner.harness2_feedback = Mock()
        chat = AxChat(self.runner, 'popot-chat-0123456789abcdef', 30, launch={'env': {}})
        result = {'answer': 'done', 'outcome': {'status': 'completed'}}
        with patch.object(self.runner, 'remote', return_value={**result, 'harness2_feedback': {'project': 'other'}}), \
                patch('ax_local.api.ax_runner.emit_progress') as progress:
            self.assertEqual(chat.send('Verify.'), result)
        self.runner.harness2_feedback.submit.assert_not_called()
        progress.assert_not_called()

    def test_feedback_uses_authorized_project_and_outbox_failure_preserves_completed_answer(self):
        self.runner.delegation = SimpleNamespace(turn=Mock(return_value=nullcontext()),
            turn_context=Mock(return_value={'authorization': ['[project:approved] Verify.']}))
        self.runner.harness2_feedback = Mock()
        self.runner.harness2_feedback.submit.side_effect = OSError('private outbox path')
        role = {'_ax_role': 'engineer'}
        env = {'HARNESS_ROLE_JSON': json.dumps(role), 'COGNEE_PASSWORD': 'fixture'}
        chat = AxChat(self.runner, 'popot-chat-0123456789abcdef', 30, launch={'env': env})
        result = {'answer': 'done', 'outcome': {'status': 'completed'}}
        candidate = {'project': 'approved'}
        with patch.object(self.runner, 'remote', return_value={**result, 'harness2_feedback': candidate}), \
                patch('ax_local.api.ax_runner.emit_progress') as progress:
            self.assertEqual(chat.send('[project:other] Continue.'), result)
        self.runner.harness2_feedback.submit.assert_called_once_with(candidate, role, 'approved')
        progress.assert_called_once_with('harness2_feedback_failed', error_type='OSError')

    def test_worker_programming_error_keeps_its_type(self):
        chat = AxChat(self.runner, "popot-chat-0123456789abcdef", 12)
        with patch.object(self.runner, "remote", return_value={"error": "failed", "error_type": "TypeError"}), \
                self.assertRaises(AgentRunError) as caught:
            chat.send("continue")
        self.assertEqual(caught.exception.diagnostic['reason'], 'TypeError')

    def test_worker_timeout_keeps_its_cause_without_replaying_the_message(self):
        from ax_local.api.delegation import _worker_failure
        chat = AxChat(self.runner, "popot-chat-0123456789abcdef", 12)
        with patch.object(self.runner, "remote", return_value={
                "error": "Worker operation timed out (TimeoutExpired)",
                "error_type": "TimeoutExpired"}) as remote:
            with self.assertRaisesRegex(AgentRunError, "TimeoutExpired") as caught:
                chat.send("continue")
        remote.assert_called_once()
        _, failure = _worker_failure(caught.exception, 'worker_message')
        self.assertEqual(failure['diagnostic']['reason'], 'TimeoutExpired')
        self.assertEqual(failure['diagnostic']['task'], chat.container_name)
        self.assertNotIn('command', failure['diagnostic'])
        self.assertEqual(chat._messages, [])

    def test_chat_passes_shortened_turn_budget_to_worker(self):
        chat = AxChat(self.runner, "popot-chat-0123456789abcdef", 900)
        with patch.object(self.runner, 'remote', return_value={'answer': 'partial'}) as remote:
            chat.send('review', timeout_seconds=120)
        self.assertEqual(remote.call_args.args[1].get('timeout_seconds'),
                         120 - RUNTIME['timeouts']['turn_response_margin_seconds'])

    def test_short_turn_leaves_time_for_a_model_call_after_setup(self):
        from popot_agents.worker.pi_session import run_session
        manifest = self.runner.worker_launch('0123456789abcdef', {'timeout_seconds': 34})
        env = manifest['env']
        chat = AxChat(self.runner, 'popot-chat-0123456789abcdef', 900)
        reply = {'choices': [{'message': {'content': 'verified'}}]}
        def remote(_container, payload, **_kwargs):
            self.assertLess(payload['timeout_seconds'], 34)
            return {'answer': run_session(payload['message'], {}, timeout_seconds=payload['timeout_seconds'])}
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model/v1', 'HARNESS_MODEL': 'test',
                'HARNESS_TURN_TIMEOUT_SECONDS': env['HARNESS_TURN_TIMEOUT_SECONDS']}, clear=True), \
             patch.object(self.runner, 'remote', side_effect=remote), \
             patch('popot_agents.worker.model_transport.request.urlopen',
                   return_value=io.BytesIO(json.dumps(reply).encode())) as model:
            self.assertEqual(chat.send('finish', timeout_seconds=34)['answer'], 'verified')
        self.assertGreater(model.call_args.kwargs['timeout'], RUNTIME['timeouts']['min_turn_seconds'])

    def test_probe_reports_safe_ssh_failure_category(self):
        chat = AxChat(self.runner, "popot-chat-0123456789abcdef", 12)
        with patch.object(self.runner, "remote",
                          side_effect=AgentRunError("private-provider-key: connection refused")):
            self.assertFalse(chat.is_alive())
        self.assertEqual(chat.probe_issue, "AX ssh connection failed")

    def test_start_applies_gateway_and_task_then_resumes_and_starts_private_chat(self):
        missing = subprocess.CompletedProcess([], 1, "", "rpc error: code = NotFound")
        applied = subprocess.CompletedProcess([], 0, "", "")
        with patch.object(self.runner, "_run", side_effect=[missing, applied, applied, applied, applied]) as run, \
             patch.object(self.runner, "remote", return_value={"status": "ok"}):
            chat = self.runner.start_chat("0123456789abcdef")
        self.assertEqual(chat.container_name, "popot-chat-0123456789abcdef")
        manifests = [json.loads(call.kwargs["input"]) for call in run.call_args_list
                     if call.args[0] == "apply"]
        self.assertEqual([item["kind"] for item in manifests], ["Gateway", "Task"])
        self.assertEqual([call.args[0] for call in run.call_args_list], ["get", "apply", "apply", "resume", "ssh"])
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), chat.launch)

    def test_lookup_connection_error_does_not_apply_task(self):
        unavailable = subprocess.CompletedProcess([], 1, "", "connection refused")
        with patch.object(self.runner, "_run", return_value=unavailable) as run:
            with self.assertRaises(AgentRunError):
                self.runner.start_chat("0123456789abcdef")
        run.assert_called_once()

    def test_expired_parent_deadline_prevents_child_start(self):
        with patch.object(self.runner, "_run") as run, \
             patch("ax_local.api.ax_runner.time.monotonic", return_value=20):
            with self.assertRaisesRegex(TimeoutError, "deadline"):
                self.runner.start_chat("0123456789abcdef", deadline=10)
        run.assert_not_called()

    def test_ax_manifest_reserves_time_to_return_and_record_the_answer(self):
        manifest = self.runner.worker_launch("0123456789abcdef", {"timeout_seconds": 300})
        env = manifest['env']
        from popot_agents.runtime_config import RUNTIME
        self.assertEqual(env["HARNESS_TURN_TIMEOUT_SECONDS"], str(300 - RUNTIME['timeouts']['turn_response_margin_seconds']))

    def test_existing_task_is_replaced_after_api_restart(self):
        present = subprocess.CompletedProcess([], 0, "", "")
        deleted = subprocess.CompletedProcess([], 0, "", "")
        applied = subprocess.CompletedProcess([], 0, "", "")
        with patch.object(self.runner, "_run", side_effect=[present, deleted, applied, applied, applied, applied]) as run, \
             patch.object(self.runner, "remote", return_value={"status": "ok"}):
            self.runner.start_chat("0123456789abcdef")
        self.assertEqual(run.call_args_list[1].args[:3],
                         ("delete", "task", "popot-chat-0123456789abcdef"))

    def test_cleanup_timeout_identifies_session_start_stage_without_applying(self):
        present = subprocess.CompletedProcess([], 0, "", "")
        error = subprocess.TimeoutExpired(["ax", "private-command-value"], 17,
                                          stderr="private-stderr-value")
        with patch.dict(AX_CONFIG, {"cli_timeout_seconds": 17}), \
             patch.object(self.runner, "_run", side_effect=[present, error]) as run:
            with self.assertRaisesRegex(AgentRunError, "deleting previous AX task") as caught:
                self.runner.start_chat("0123456789abcdef")
        self.assertIn("popot-chat-0123456789abcdef", str(caught.exception))
        self.assertNotIn("private", str(caught.exception))
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.kwargs["timeout"], 17)

    def test_cleanup_uses_remaining_parent_budget(self):
        present = subprocess.CompletedProcess([], 0, "", "")
        error = subprocess.TimeoutExpired(["ax"], 2)
        with patch.dict(AX_CONFIG, {"cli_timeout_seconds": 17}), \
             patch.object(self.runner, "_run", side_effect=[present, error]) as run, \
             patch.object(self.runner.worker_queue, "clock", return_value=8), \
             patch("ax_local.api.ax_runner.time.monotonic", return_value=8):
            with self.assertRaises(AgentRunError):
                self.runner.start_chat("0123456789abcdef", deadline=10)
        self.assertEqual(run.call_args.kwargs["timeout"], 2)

    def test_close_reports_unconfirmed_cleanup_without_exposing_stderr(self):
        failures = [subprocess.CompletedProcess([], 1, "", "private-stderr-value"),
                    subprocess.TimeoutExpired(["ax", "private-command-value"], 5)]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                chat = AxChat(self.runner, "popot-chat-0123456789abcdef", 12)
                kwargs = ({"side_effect": failure} if isinstance(failure, Exception)
                          else {"return_value": failure})
                with patch.object(self.runner, "_run", **kwargs) as run, \
                     patch("sys.stderr", new_callable=io.StringIO) as log:
                    chat.close()
                    chat.close()
                run.assert_called_once()
                self.assertTrue(chat.closed)
                self.assertIn("AX task cleanup not confirmed", log.getvalue())
                self.assertIn(chat.container_name, log.getvalue())
                self.assertNotIn("private", log.getvalue())

    def test_failed_ax_task_stops_startup_with_its_status_reason(self):
        missing = subprocess.CompletedProcess([], 1, "", "rpc error: code = NotFound")
        applied = subprocess.CompletedProcess([], 0, "", "")
        described = subprocess.CompletedProcess([], 0,
            "Name: popot-chat-0123456789abcdef\nState: Crashed\nConditions:\n"
            "  TYPE STATUS REASON MESSAGE\n  Ready False ImagePullBackOff image unavailable\n", "")
        deleted = subprocess.CompletedProcess([], 0, "", "")
        with patch.object(self.runner, "_run",
                          side_effect=[missing, applied, applied, applied, applied, described, deleted, missing]) as run, \
             patch("ax_local.api.ax_runner.AxChat.is_alive", return_value=False), \
             patch("ax_local.api.ax_runner.time.monotonic", side_effect=[0, 301, 301, 301]), \
             patch("ax_local.api.ax_runner.time.sleep"):
            with self.assertRaisesRegex(AgentRunError, "Crashed.*ImagePullBackOff") as caught:
                self.runner.start_chat("0123456789abcdef")
        self.assertEqual(caught.exception.diagnostic['phase'], 'Crashed')
        self.assertEqual(caught.exception.diagnostic['reason'], 'ImagePullBackOff')
        self.assertEqual(run.call_args_list[5].args[:3],
                         ("describe", "task", "popot-chat-0123456789abcdef"))

    def test_large_restore_uses_one_stdin_request_without_cli_payload(self):
        response = subprocess.CompletedProcess([], 0, 'POPOT_AX_RESPONSE:{"status":"ok"}\n', '')
        with patch.object(self.runner, "_run", return_value=response) as run:
            result = self.runner.remote("popot-chat-0123456789abcdef",
                                        {"action": "restore", "messages": [{
                                            "role": "user", "content": "a" * 100000,
                                        }]})
        self.assertEqual(result, {"status": "ok"})
        run.assert_called_once()
        self.assertEqual(json.loads(run.call_args.kwargs['input'])['messages'][0]['content'], 'a' * 100000)
        self.assertTrue(all(len(arg) < 60000 for call in run.call_args_list
                            for arg in call.args if isinstance(arg, str)))


    def test_message_deadline_already_expired_raises_timeout_without_a_request(self):
        with patch.object(self.runner, '_remote_payload') as payload, \
             patch('ax_local.api.ax_runner.time.monotonic', return_value=100):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.runner.remote('task', {'action': 'message', 'message': 'hi'}, timeout=0)
        payload.assert_not_called()

    def test_transport_retry_that_exhausts_the_deadline_reports_timeout(self):
        failure = self.runner._command_error('ssh', subprocess.CompletedProcess([], 1, '',
            'Error: receiving output stream: rpc error: code = Unavailable desc = EOF'))
        with patch.object(self.runner, '_remote_payload', side_effect=failure), \
             patch('ax_local.api.ax_runner.time.monotonic', side_effect=[0, 0, 999]), \
             patch('ax_local.api.ax_runner.time.sleep'):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.runner.remote('task', {'action': 'message', 'message': 'hi'}, timeout=10)


    def test_worker_error_without_recovery_type_keeps_no_diagnostic(self):
        chat = AxChat(self.runner, "popot-chat-0123456789abcdef", 12)
        with patch.object(self.runner, 'remote', return_value={'error': 'worker exploded'}):
            with self.assertRaisesRegex(AgentRunError, 'worker exploded') as caught:
                chat.send('continue')
        self.assertIsNone(getattr(caught.exception, 'diagnostic', None))


def test_ax_chat_preserves_network_pauses_and_shares_the_interpretation_deadline():
    from ax_local.api import ax_runner
    from popot_agents.worker.model_transport import _NetworkOffline

    runner = SimpleNamespace(network_probe=None, proxy_token=None, base_url='http://fixture/v1',
                             model='m', model_parameters={}, delegation=None,
                             remote=Mock(), snapshot_mode='messages')
    chat = ax_runner.AxChat(runner=runner, container_name='popot-chat-session', timeout_seconds=5)
    chat.resume = Mock()
    run = SimpleNamespace(persistent=True, root_id='session', metadata={'run_id': 'run'})
    with patch.object(ax_runner, 'model_contract', return_value={'criteria': 1}) as contract:
        assert chat._resolve_contract(run, 'session', 5) is None
    assert run.metadata['criteria'] == 1
    headers = contract.call_args.kwargs['headers']
    assert 'X-Popot-Network-Wait' not in headers
    assert 'Authorization' not in headers

    runner.network_probe = object()
    runner.proxy_token = 'tok'
    exc = ax_runner.ContractError('offline')
    exc.__cause__ = _NetworkOffline()
    with patch.object(ax_runner, 'model_contract', side_effect=exc):
        assert chat._resolve_contract(run, 'session', 5) == {'network_pause': True}

    service = SimpleNamespace(turn=Mock(return_value=nullcontext(run)),
                              turn_context=Mock(return_value=None))
    runner.delegation = service
    chat._resolve_contract = Mock(return_value={'network_pause': True})
    assert chat.send('work') == {'network_pause': True}

    chat._resolve_contract = Mock(return_value=None)
    with patch.object(ax_runner, 'worker_turn_seconds', return_value=30), \
         patch.object(ax_runner.time, 'monotonic', side_effect=[0, 10, 20]):
        with pytest.raises(ax_runner.AgentRunError, match='deadline exceeded during task interpretation'):
            chat.send('work')
    runner.remote.assert_not_called()

    runner.delegation = service
    runner.network_probe = None
    service.turn = Mock(return_value=nullcontext(None))
    service.turn_context = Mock(return_value={'network_recovery': True, 'keep': 1})
    runner.remote = Mock(return_value={'answer': 'ok'})
    with patch.object(ax_runner, 'worker_turn_seconds', return_value=30):
        assert chat.send('work') == {'answer': 'ok'}
    payload = runner.remote.call_args.args[1]
    assert payload['run_context'] == {'keep': 1}

    paused_run = SimpleNamespace(persistent=True, root_id='other', metadata={'run_id': 'run'})
    service.turn = Mock(return_value=nullcontext(paused_run))
    service.turn_context = Mock(return_value=None)
    runner.remote = Mock(return_value={'network_setup_pause': 'github'})
    with patch.object(ax_runner, 'worker_turn_seconds', return_value=30):
        assert chat.send('work') == {'network_pause': 'github'}


def test_ax_chat_restore_rejects_invalid_checkpoint():
    from ax_local.api import ax_runner
    from popot_agents.runtime_config import RUNTIME
    runner = SimpleNamespace(remote=Mock(), snapshot_mode='messages')
    chat = ax_runner.AxChat(runner=runner, container_name='popot-chat-session', timeout_seconds=5)
    oversized = {'messages': ['x' * (RUNTIME['limits']['history_bytes'] + 1)]}
    for checkpoint in (['not-a-dict'], oversized):
        with pytest.raises(ax_runner.AgentRunError, match='invalid workflow checkpoint'):
            chat.restore([], checkpoint=checkpoint)
    runner.remote.assert_not_called()


def test_ax_chat_retains_setup_checkpoint_only_for_same_run():
    from ax_local.api import ax_runner
    runner = SimpleNamespace(remote=Mock(), snapshot_mode='messages')
    chat = ax_runner.AxChat(runner=runner, container_name='popot-chat-session', timeout_seconds=5)
    checkpoint = {'run_id': 'run-1', 'messages': [{'role': 'tool', 'content': 'receipt'}]}
    chat._checkpoint = dict(checkpoint)
    chat._retain_setup_checkpoint(SimpleNamespace(metadata={'run_id': 'run-1'}))
    assert chat._checkpoint == checkpoint
    chat._retain_setup_checkpoint(SimpleNamespace(metadata={'run_id': 'run-2'}))
    assert chat._checkpoint == {}


if __name__ == "__main__":
    unittest.main()
