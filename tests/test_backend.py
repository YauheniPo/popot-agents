import os
import builtins
import json
import tempfile
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from popot_agents import tools as harness_tools
from popot_agents.tools import execute_tool
from popot_agents.orchestrator.main import load_agents, load_roles


BACKEND_TOOLS = [
    "bash", "read_file", "write_file", "git_clone", "download_file",
]


class BackendRoleTests(unittest.TestCase):
    def test_git_commits_use_owner_identity_despite_agent_config(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(harness_tools, 'WORKSPACE_ROOT', Path(directory)), \
             patch.dict(os.environ, {'GIT_AUTHOR_NAME': 'Fixture Owner',
                                     'GIT_AUTHOR_EMAIL': 'owner@example.com',
                                     'HARNESS_TOOL_ENV_NAMES_JSON': '["GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"]',
                                     'GIT_COMMITTER_EMAIL': 'agent@example.com'}):
            env = harness_tools.safe_tool_env()

            def git(*args):
                return subprocess.run(['git', *args], cwd=directory, env=env,
                                      check=True, capture_output=True, text=True).stdout.strip()

            git('init')
            git('config', 'user.name', 'backend_engineer')
            git('config', 'user.email', 'backend_engineer@users.noreply.github.com')
            git('-c', 'user.name=Codex', '-c', 'user.email=noreply@openai.com',
                'commit', '--allow-empty', '-m', 'fixture')
            expected = 'Fixture Owner|owner@example.com|Fixture Owner|owner@example.com'
            self.assertEqual(git('show', '-s', '--format=%an|%ae|%cn|%ce'), expected)
            git('commit', '--amend', '--reset-author', '--allow-empty', '-m', 'amended')
            self.assertEqual(git('show', '-s', '--format=%an|%ae|%cn|%ce'), expected)

    def test_git_identity_is_only_forwarded_to_selected_roles(self):
        with patch.dict(os.environ, {'HARNESS_TOOL_ENV_NAMES_JSON': '[]',
                                     'GIT_AUTHOR_NAME': 'Owner', 'GIT_AUTHOR_EMAIL': 'owner@example.com'}):
            env = harness_tools.safe_tool_env()
        self.assertFalse(any(key.startswith(('GIT_AUTHOR_', 'GIT_COMMITTER_')) for key in env))
        identity = {'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL'}
        for path in (Path(__file__).resolve().parents[1] / 'config/roles').glob('*.json'):
            role = json.loads(path.read_text())
            can_publish = 'create_pull_request' in role.get('mcpServers', {}).get('github', {}).get('tools', [])
            self.assertEqual(set(role.get('env_names', [])) & identity, identity if can_publish else set(), path.stem)

    def test_git_identity_rejects_blank_or_multiline_values(self):
        from popot_agents.role_env import selected_role_env
        for value in (' ', 'bad\nidentity', 'bad\x00identity'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'GIT_AUTHOR_NAME'):
                selected_role_env(['GIT_AUTHOR_NAME'], {'GIT_AUTHOR_NAME': value})

    def test_user_installed_commands_are_on_tool_path(self):
        with patch.dict(os.environ, {'PATH': '/usr/bin'}, clear=True), \
             patch.object(harness_tools, 'WORKSPACE_ROOT', Path('/workspace')):
            env = harness_tools.safe_tool_env()
        self.assertEqual(env['HOME'], '/workspace')
        self.assertIn('/workspace/.local/bin', env['PATH'].split(os.pathsep))
        self.assertIn('/usr/bin', env['PATH'].split(os.pathsep))
        self.assertEqual(env['NPM_CONFIG_PREFIX'], '/workspace/.local')

    def test_operator_secrets_only_reach_their_service_clients(self):
        from popot_agents.worker import mcp_client
        names = ['COGNEE_API_URL', 'COGNEE_PASSWORD', 'PHOENIX_API_KEY']
        with patch.dict(os.environ, {'HARNESS_TOOL_ENV_NAMES_JSON': json.dumps(names),
                                     **{name: 'test-value' for name in names}}, clear=True):
            self.assertFalse(set(names) & harness_tools.command_env().keys())
            cognee = Path(harness_tools.__file__).parent / 'worker' / 'cognee_memory.py'
            evals = Path(harness_tools.__file__).parents[1] / 'evals' / 'operator_tools.py'
            for command, expected in ((['python', str(evals)], {'PHOENIX_API_KEY'}),
                                      (['python', str(cognee)], {'COGNEE_PASSWORD', 'COGNEE_API_URL'}),
                                      (['python', 'other.py'], set())):
                self.assertEqual(set(names) & mcp_client._stdio_env(command).keys(), expected)
            self.assertEqual(mcp_client._bearer_token({'bearer_token_env': 'PHOENIX_API_KEY'}), 'test-value')

    def test_temporary_shell_requires_isolation(self):
        with patch.object(harness_tools.os, 'geteuid', return_value=10001), patch('subprocess.Popen') as popen:
            with self.assertRaisesRegex(harness_tools.ToolExecutionError, 'isolation'):
                execute_tool('bash', {'command': 'pwd'}, ['bash'], temporary_shell=True)
            popen.assert_not_called()

    def test_temporary_shell_directory_is_private_to_the_script_user(self):
        with patch.object(harness_tools.os, 'geteuid', return_value=0), \
                patch.object(harness_tools.os, 'chown') as chown:
            directory = Path(harness_tools._script_directory.__wrapped__())
            self.addCleanup(directory.rmdir)
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
            chown.assert_called_once_with(str(directory), 10002, 10002)

    def test_temporary_shell_uses_separate_uid_and_clean_environment(self):
        with patch.dict(os.environ, {'PHOENIX_API_KEY': 'private',
                                     'HARNESS_TOOL_ENV_NAMES_JSON': '["PHOENIX_API_KEY"]'}), \
                patch.object(harness_tools, '_script_directory', return_value='/tmp/scratch'), \
                patch.object(harness_tools, '_file_action', return_value='.tool-results/temp.txt'), \
                patch('subprocess.Popen') as popen:
            with self.assertRaisesRegex(harness_tools.ToolInputError, 'Omit directory'):
                execute_tool('bash', {'command': 'pwd', 'directory': '/workspace'}, ['bash'], temporary_shell=True)
            popen.assert_not_called()
            popen.return_value.__enter__.return_value.returncode = 0
            result = execute_tool('bash', {'command': 'python3 -c "print(2+2)"'}, ['bash'], temporary_shell=True)
            options = popen.call_args.kwargs
            self.assertIn('exit_code=0', result)
            self.assertEqual(options['cwd'], '/tmp')
            self.assertEqual((options['user'], options['group'], options['extra_groups']), (10002, 10002, []))
            self.assertEqual(options['env']['HOME'], '/tmp/scratch')
            self.assertTrue(popen.call_args.args[0][-1].startswith('cd -- "$HOME" || exit 1\n'))
            self.assertEqual(set(options['env']), {'LANG', 'HOME', 'PATH'})

    def test_role_env_is_forwarded_to_tools_without_other_credentials(self):
        with patch.dict(os.environ, {"HARNESS_TOOL_ENV_NAMES_JSON": '["GITHUB_TOKEN"]',
                 "GITHUB_TOKEN": "selected-secret",
                 "NOUS_API_KEY": "model-secret", "AX_DELEGATION_TOKEN": "runtime-secret"}):
            forwarded = harness_tools.safe_tool_env()
        self.assertEqual(forwarded["GITHUB_TOKEN"], "selected-secret")
        self.assertNotIn("NOUS_API_KEY", forwarded)
        self.assertNotIn("AX_DELEGATION_TOKEN", forwarded)
        self.assertIn("HOME", forwarded)
        with patch.dict(os.environ, {"HARNESS_TOOL_ENV_NAMES_JSON": "[]",
                                     "GITHUB_TOKEN": "selected-secret"}):
            self.assertNotIn("GITHUB_TOKEN", harness_tools.safe_tool_env())

    def test_mcp_launcher_resolves_command_before_dropping_privileges(self):
        launcher = Path(harness_tools.__file__).parent / "worker" / "tool_launcher.py"
        source = compile(launcher.read_text(), str(launcher), "exec")
        real_import = builtins.__import__
        dropped = False

        def drop_uid(uid):
            nonlocal dropped
            self.assertEqual(uid, 10001)
            dropped = True

        def guarded_import(name, *args, **kwargs):
            if dropped:
                raise ModuleNotFoundError(f"No module named '{name}' after UID drop")
            return real_import(name, *args, **kwargs)

        def exec_as_tool_user(path, arguments, environment):
            self.assertTrue(dropped)
            self.assertEqual(path, str(executable))
            self.assertEqual(arguments, ["test-mcp", "--stdio"])
            self.assertEqual(environment["PATH"], directory)

        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "test-mcp"
            executable.write_text("#!/bin/sh\nexit 0\n")
            executable.chmod(0o755)
            with patch.dict(os.environ, {"PATH": directory}), \
                 patch.object(sys, "argv", [str(launcher), "test-mcp", "--stdio"]), \
                 patch.object(os, "geteuid", return_value=0), \
                 patch.object(os, "setgroups") as groups, \
                 patch.object(os, "setgid") as gid, \
                 patch.object(os, "setuid", side_effect=drop_uid), \
                 patch.object(os, "execve", side_effect=exec_as_tool_user) as execute, \
                 patch.object(builtins, "__import__", side_effect=guarded_import):
                exec(source, {"__name__": "__main__"})
            groups.assert_called_once_with([])
            gid.assert_called_once_with(10001)
            execute.assert_called_once()

    def test_mcp_launcher_works_outside_package_directory(self):
        from popot_agents.worker.mcp_client import _parameters
        fake_sdk = SimpleNamespace(StdioServerParameters=lambda **kwargs: SimpleNamespace(**kwargs))
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(harness_tools, "WORKSPACE_ROOT", Path(directory)), \
             patch.dict(sys.modules, {"mcp": fake_sdk}), \
             patch.dict(os.environ, {"AX_DELEGATION_TOKEN": "private-test-value"}):
            params = _parameters({"command": [sys.executable, "-c",
                'import os; print(os.getenv("AX_DELEGATION_TOKEN", "unset"))']})
            self.assertNotIn("PYTHONPATH", params.env)
            completed = subprocess.run([params.command, *params.args], cwd=directory,
                                       env=params.env, capture_output=True, text=True, timeout=5)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "unset")

    def test_file_helpers_work_from_ax_workspace_without_pythonpath(self):
        real_run = subprocess.run
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(harness_tools, "WORKSPACE_ROOT", Path(directory)), \
             patch("popot_agents.tools.subprocess.run",
                   side_effect=lambda *args, **kwargs: real_run(*args, cwd=directory, **kwargs)):
            self.assertEqual(execute_tool("write_file", {
                "path": "code.txt", "content": "workspace data"}, BACKEND_TOOLS), "wrote code.txt")
            self.assertEqual(execute_tool("read_file", {"path": "code.txt"}, BACKEND_TOOLS),
                             "workspace data")

    def test_backend_role_has_explicit_permissions_and_mcp_tools(self):
        root = Path(__file__).resolve().parents[1] / "config"
        roles = load_roles(root / "roles", load_agents(root / "agents.json"))
        backend = roles["backend_engineer"]
        self.assertTrue(set(BACKEND_TOOLS).issubset(backend["tools"]))
        self.assertEqual(backend["permissions"], {
            "workspace": "persistent", "shell": True, "internet": True,
        })
        self.assertEqual(set(backend["mcpServers"]), {"fetch", "git", "github", "cognee", "context7", "sonarqube"})
        self.assertEqual(backend["mcpServers"]["fetch"]["tools"], ["fetch"])
        self.assertEqual(backend["mcpServers"]["git"]["tools"],
                         ["git_status", "git_diff_unstaged"])
        self.assertIn("search_repositories", backend["mcpServers"]["github"]["tools"])

    def test_file_and_shell_tools_work_only_with_allowlist_and_hide_model_key(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(harness_tools, "WORKSPACE_ROOT", Path(directory)):
                self.assertEqual(execute_tool("write_file", {
                    "path": "app/main.py", "content": "print('ok')\n"}, BACKEND_TOOLS),
                    "wrote app/main.py")
                self.assertEqual(execute_tool("read_file", {"path": "app/main.py"},
                                              BACKEND_TOOLS), "print('ok')\n")
                with patch.dict(os.environ, {"NOUS_API_KEY": "private-test-value"}):
                    output = execute_tool("bash", {
                        "command": "printf '%s' \"${NOUS_API_KEY:-unset}\""}, BACKEND_TOOLS)
                self.assertIn("unset", output)
                self.assertNotIn("private-test-value", output)
                with self.assertRaisesRegex(ValueError, "outside workspace"):
                    execute_tool("write_file", {"path": "../escape", "content": "x"},
                                 BACKEND_TOOLS)
                with self.assertRaisesRegex(ValueError, "not allowed"):
                    execute_tool("bash", {"command": "pwd"}, ["calculate"])

    def test_bash_runs_as_unprivileged_user_while_model_process_keeps_credential(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(harness_tools, "WORKSPACE_ROOT", Path(directory)):
                with patch("popot_agents.tools.os.geteuid", return_value=0):
                    with patch("popot_agents.tools.subprocess.Popen") as start, \
                         patch("popot_agents.tools._file_action", return_value=".tool-results/test.txt"):
                        start.return_value.__enter__.return_value.returncode = 0
                        execute_tool("bash", {"command": "pwd"}, ["bash"])
                self.assertEqual(start.call_args.kwargs["user"], 10001)
                self.assertEqual(start.call_args.kwargs["group"], 10001)

    def test_file_write_also_runs_as_unprivileged_workspace_user(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(harness_tools, "WORKSPACE_ROOT", Path(directory)):
                with patch("popot_agents.tools.os.geteuid", return_value=0):
                    with patch("popot_agents.tools.subprocess.run") as run:
                        run.return_value.returncode = 0
                        run.return_value.stdout = b"wrote code.py\n"
                        execute_tool("write_file", {"path": "code.py", "content": "x"},
                                     ["write_file"])
                self.assertEqual(run.call_args.kwargs["user"], 10001)
                self.assertEqual(run.call_args.kwargs["group"], 10001)

    def test_git_clone_does_not_accept_local_file_url(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(harness_tools, "WORKSPACE_ROOT", Path(directory)):
                with self.assertRaisesRegex(ValueError, "HTTPS"):
                    execute_tool("git_clone", {"url": "file:///etc", "directory": "repo"},
                                 BACKEND_TOOLS)

    def test_shell_and_mcp_require_internet_permission(self):
        root = Path(__file__).resolve().parents[1] / "config"
        roles = load_roles(root / "roles", load_agents(root / "agents.json"))
        # Removing bash must test permissions independently of the eager skill prompt size.
        roles["backend_engineer"]["skills"] = []
        roles["backend_engineer"]["permissions"]["internet"] = False
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "roles.json"
            roles["backend_engineer"]["tools"] = ["bash"]
            roles["backend_engineer"]["mcpServers"] = {}
            path.write_text(json.dumps(roles), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "internet permission"):
                load_roles(path, load_agents(root / "agents.json"))
            roles["backend_engineer"]["tools"] = []
            roles["backend_engineer"]["mcpServers"] = {
                "fetch": {"command": ["python", "-m", "mcp_server_fetch"], "tools": ["fetch"]}}
            path.write_text(json.dumps(roles), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "internet permission"):
                load_roles(path, load_agents(root / "agents.json"))

    def test_pi_session_exposes_and_calls_only_role_selected_mcp_tools(self):
        from popot_agents.worker.pi_session import run_session
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import json
        import threading

        calls = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append(payload)
                message = ({"content": None, "tool_calls": [{"id": "call-1", "type": "function",
                            "function": {"name": "mcp__fetch__fetch",
                                         "arguments": '{"url":"https://example.com"}'}}]}
                           if len(calls) == 1 else {"content": "done"})
                body = json.dumps({"choices": [{"message": message}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        config = {"fetch": {"command": ["python", "-m", "mcp_server_fetch"],
                            "tools": ["fetch"]}}
        discovered = {"mcp__fetch__fetch": {"server": "fetch", "native_name": "fetch",
                      "schema": {"type": "function", "function": {"name": "mcp__fetch__fetch",
                       "description": "fetch", "parameters": {"type": "object"}}}}}
        try:
            with patch.dict(os.environ, {"HARNESS_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                                      "HARNESS_MODEL": "test"}):
                with patch("popot_agents.worker.mcp_client.discover_tools", return_value=discovered), \
                     patch("popot_agents.worker.mcp_client.call_tool", return_value="page text") as call:
                    answer = run_session("fetch", {"tools": [], "mcpServers": config})
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        self.assertEqual(answer, "done")
        self.assertEqual(calls[0]["tools"], [discovered["mcp__fetch__fetch"]["schema"],
                                            harness_tools.TOOL_SCHEMAS["read_tool_output"]])
        self.assertEqual(calls[1]["messages"][-1]["content"], "page text")
        self.assertEqual(call.call_args.args, (config["fetch"], "fetch", {"url": "https://example.com"}))


if __name__ == "__main__":
    unittest.main()
