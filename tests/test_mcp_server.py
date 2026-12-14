import asyncio
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import AsyncMock, patch


class ImagePackagingTests(unittest.TestCase):
    def test_mcp_image_contains_modules_needed_at_import(self):
        project = Path(__file__).resolve().parents[1]
        dockerfile = project / "docker" / "mcp.Dockerfile"
        with tempfile.TemporaryDirectory() as directory:
            image_root = Path(directory)
            for line in dockerfile.read_text().splitlines():
                if not line.startswith('COPY '):
                    continue
                parts = shlex.split(line)
                destination = parts[-1]
                sources = parts[1:-1]
                for source in sources:
                    target = image_root / destination.lstrip("/")
                    if destination.endswith("/") or len(sources) > 1:
                        target /= Path(source).name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(project / source, target)
            result = subprocess.run(
                [sys.executable, "-S", "-c", "import popot_agents.mcp_server"],
                cwd=image_root, env={**os.environ, "PYTHONPATH": str(image_root / "app")},
                text=True, capture_output=True, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.base_url = "http://orchestrator.test:8000"

    def urlopen(self, request, timeout):
        self.assertGreaterEqual(timeout, 180)
        self.assertEqual(request.get_header("User-agent"), "popot-agents-mcp/1")
        path = request.full_url.removeprefix(self.base_url)
        payload = json.loads(request.data) if request.data else None
        self.calls.append((request.get_method(), path, payload))
        if path == "/tasks":
            result = {"answer": "task done", "sessionId": "task123",
                      "container": "popot-chat-task123"}
        elif payload and payload.get("sessionId") == "missing":
            raise HTTPError(request.full_url, 404, "Not Found", {},
                            io.BytesIO(b'{"error":"unknown sessionId"}'))
        elif path == "/messages":
            session_id = payload.get("sessionId", "abc123")
            result = {"answer": "turn done", "sessionId": session_id,
                      "container": f"popot-chat-{session_id}"}
        elif path == "/chats/abc123":
            result = {"sessionId": "abc123", "role": "backend_engineer",
                      "status": "stopped"}
        else:
            result = {"chats": [{"sessionId": "abc123", "role": "backend_engineer"}]}
        return io.BytesIO(json.dumps(result).encode())

    def test_tools_forward_task_and_resume_session_without_creating_new_chat(self):
        from popot_agents.mcp_server import OrchestratorClient

        client = OrchestratorClient(self.base_url)
        with patch("urllib.request.urlopen", side_effect=self.urlopen):
            task = client.run_task("build a feature", role="backend_engineer")
            self.assertEqual(task, {"answer": "task done", "sessionId": "task123",
                                    "container": "popot-chat-task123"})
            task_followup = client.send_message("refine it", session_id=task["sessionId"])
            self.assertEqual(task_followup["sessionId"], task["sessionId"])
            self.assertEqual(task_followup["container"], task["container"])
            first = client.send_message("start", role="backend_engineer")
            resumed = client.send_message("continue", session_id=first["sessionId"])
        self.assertEqual(first["sessionId"], resumed["sessionId"])
        self.assertEqual(first["container"], resumed["container"])
        self.assertEqual(self.calls, [
            ("POST", "/tasks", {"task": "build a feature", "role": "backend_engineer"}),
            ("POST", "/messages", {"message": "refine it", "sessionId": "task123"}),
            ("POST", "/messages", {"message": "start", "role": "backend_engineer"}),
            ("POST", "/messages", {"message": "continue", "sessionId": "abc123"}),
        ])

    def test_run_task_with_session_id_reuses_the_existing_chat(self):
        from popot_agents.mcp_server import OrchestratorClient

        client = OrchestratorClient(self.base_url)
        with patch("urllib.request.urlopen", side_effect=self.urlopen):
            resumed = client.run_task("что еще добавишь?", role="planner",
                                      session_id="d7ed630a2ce24092")
        self.assertEqual(resumed["sessionId"], "d7ed630a2ce24092")
        self.assertEqual(resumed["container"], "popot-chat-d7ed630a2ce24092")
        self.assertEqual(self.calls, [("POST", "/messages", {
            "message": "что еще добавишь?", "sessionId": "d7ed630a2ce24092",
            "role": "planner",
        })])

    def test_run_task_with_empty_session_id_starts_new_chat(self):
        from popot_agents.mcp_server import OrchestratorClient

        client = OrchestratorClient(self.base_url)
        with patch("urllib.request.urlopen", side_effect=self.urlopen):
            for session_id in ("", "   "):
                with self.subTest(session_id=session_id):
                    result = client.run_task("1+3?", role="planner",
                                             session_id=session_id)
                    self.assertEqual(result["sessionId"], "task123")
                    self.assertEqual(result["container"], "popot-chat-task123")
        self.assertEqual(self.calls, [
            ("POST", "/tasks", {"task": "1+3?", "role": "planner"}),
            ("POST", "/tasks", {"task": "1+3?", "role": "planner"}),
        ])

    def test_run_task_forwards_disable_delegation(self):
        from popot_agents.mcp_server import OrchestratorClient

        client = OrchestratorClient(self.base_url)
        with patch("urllib.request.urlopen", side_effect=self.urlopen):
            client.run_task("work alone", role="backend_engineer", disable_delegation=True)
            client.run_task("continue", session_id="abc123", disable_delegation=True)
        self.assertIs(self.calls[0][2]["disableDelegation"], True)
        self.assertIs(self.calls[1][2]["disableDelegation"], True)

    def test_tool_errors_keep_orchestrator_status_and_message(self):
        from popot_agents.mcp_server import OrchestratorClient

        client = OrchestratorClient(self.base_url)
        with patch("urllib.request.urlopen", side_effect=self.urlopen):
            with self.assertRaisesRegex(RuntimeError, "404.*unknown sessionId"):
                client.send_message("continue", session_id="missing")

    def test_new_chat_defaults_to_coordinator_and_rejects_blank_override(self):
        from popot_agents.mcp_server import OrchestratorClient

        client = OrchestratorClient(self.base_url)
        with patch("urllib.request.urlopen", side_effect=self.urlopen):
            client.run_task("2+1?")
            self.assertEqual(self.calls[-1], ('POST', '/tasks', {'task':'2+1?', 'role':'planner'}))
            client.send_message("2+1?")
            self.assertEqual(self.calls[-1][2]['role'], 'planner')
            client.run_task("2+1?", session_id="   ")
            self.assertEqual(self.calls[-1][2]['role'], 'planner')
            count = len(self.calls)
            with self.assertRaisesRegex(ValueError, "role must be a nonempty string"):
                client.run_task("2+1?", role="   ")
        self.assertEqual(len(self.calls), count)

    def test_new_chat_uses_configured_default_role_and_preserves_explicit_selection(self):
        from popot_agents.mcp_server import OrchestratorClient, RUNTIME
        client = OrchestratorClient(self.base_url)
        with patch.dict(RUNTIME['mcp'], {'default_role': 'backend_engineer'}), \
             patch('urllib.request.urlopen', side_effect=self.urlopen):
            client.run_task('implement')
            self.assertEqual(self.calls[-1][2]['role'], 'backend_engineer')
            client.send_message('inspect')
            self.assertEqual(self.calls[-1][2]['role'], 'backend_engineer')
            client.run_task('review', role='code_reviewer')
            self.assertEqual(self.calls[-1][2]['role'], 'code_reviewer')

    def test_list_chats_uses_existing_api(self):
        from popot_agents.mcp_server import OrchestratorClient

        client = OrchestratorClient(self.base_url)
        with patch("urllib.request.urlopen", side_effect=self.urlopen):
            self.assertEqual(client.list_chats()["chats"][0]["sessionId"], "abc123")
            self.assertEqual(client.get_chat("abc123")["status"], "stopped")
        self.assertEqual(self.calls, [("GET", "/chats", None),
                                      ("GET", "/chats/abc123", None)])

    def test_previous_sessions_match_one_pr_and_only_retained_roots(self):
        from popot_agents.mcp_server import OrchestratorClient

        client = OrchestratorClient(self.base_url)
        url = 'https://github.com/Org/Repo/pull/63'
        root = {'sessionId': 'first', 'role': 'planner', 'status': 'suspended',
                'updatedAt': '2026-10-01', 'workflow': {'state': 'blocked'}}
        rows = [root, dict(root, sessionId='other'), dict(root, sessionId='active'), dict(root, parentSessionId='first'),
                dict(root, status='stopped'), dict(root, role='qa_engineer'),
                dict(root, workflow={'state': 'completed'})]
        def details(sid):
            ref = url if sid == 'first' else url.replace('/Org/', '/Another/')
            return {'sessionId': sid, 'status': 'running' if sid == 'active' else 'suspended',
                    'workflow': {'result': {'outcome': {'revision': 'a' * 40}}},
                    'work': {'tasks': [{'sessionId': sid, 'references': [{'url': ref}],
                                       'outcome': {'remaining_work': ['finish tests']}}]}}
        with patch.object(client, 'list_chats', return_value={'chats': rows}) as listing, \
                patch.object(client, 'get_chat', side_effect=details) as detail:
            for task in ('PR #63', url + ' ' + url + '4', url.replace('github.com', 'evilgithub.com')):
                self.assertEqual(client.previous_sessions(task, 'planner', None), [])
            listing.assert_not_called()
            for role in (None, 'planner'):
                found = client.previous_sessions('review ' + url.lower() + '#discussion_r123', role, None)
                self.assertEqual([(r['sessionId'], r['revision'], r['remaining_work']) for r in found],
                                 [('first', 'a' * 40, ['finish tests'])])
            self.assertEqual(detail.call_count, 6)

    def test_server_registers_expected_tools_over_streamable_http(self):
        from popot_agents.mcp_server import main

        class FakeMCPServer:
            instance = None

            def __init__(self, name, **settings):
                self.name = name
                self.settings = settings
                self.tools = {}
                FakeMCPServer.instance = self

            def tool(self):
                def register(function):
                    self.tools[function.__name__] = (lambda *args, **kwargs: asyncio.run(function(*args, **kwargs))) if asyncio.iscoroutinefunction(function) else function
                    return function
                return register

            async def list_tools(self):
                return [types.SimpleNamespace(name=name, input_schema={
                    "type": "object", "properties": {},
                    "required": ["task" if name == "run_task" else "message"],
                }) for name in ("run_task", "send_message")]

            def run(self, transport, **settings):
                self.transport = transport
                self.transport_settings = settings

            def streamable_http_app(self, **settings):
                return "upstream-asgi-app"

        mcpserver = types.ModuleType("mcp.server.mcpserver")
        mcpserver.MCPServer = FakeMCPServer
        mcpserver.Context = type('Context', (), {})
        security = types.ModuleType("mcp.server.transport_security")
        security.TransportSecuritySettings = lambda **settings: settings
        with patch.dict(sys.modules, {
            "mcp": types.ModuleType("mcp"),
            "mcp.server": types.ModuleType("mcp.server"),
            "mcp.server.mcpserver": mcpserver,
            "mcp.server.transport_security": security,
        }), patch.dict(os.environ, {"MCP_ORCHESTRATOR_URL": self.base_url}), \
                patch("urllib.request.urlopen", side_effect=self.urlopen):
            main()
            self.assertEqual(FakeMCPServer.instance.tools["run_task"](
                "build a feature", role="backend_engineer"),
                {"answer": "task done", "sessionId": "task123",
                 "container": "popot-chat-task123"})
            context = types.SimpleNamespace(request_context=types.SimpleNamespace(meta={'callId': 'solo-call'}))
            run = FakeMCPServer.instance.tools['run_task']
            pr = 'https://github.com/org/repo/pull/63'
            matches = [{'sessionId': 'retained'}]
            with patch('popot_agents.mcp_server.OrchestratorClient.previous_sessions', return_value=matches) as lookup:
                self.assertEqual(run(pr)['sessionId'], 'task123')
                self.assertEqual(self.calls[-1], ('POST', '/tasks', {'task': pr, 'role': 'planner'}))
                self.assertEqual(run(pr, sessionId='retained')['sessionId'], 'retained')
                with patch('popot_agents.mcp_server.stream_call', new_callable=AsyncMock) as replay:
                    replay.return_value = {'sessionId': 'replayed'}
                    self.assertEqual(run(pr, ctx=context)['sessionId'], 'replayed')
                    self.assertEqual(replay.call_args.args[2]['requestId'], 'solo-call')
                lookup.assert_not_called()
            with patch('popot_agents.mcp_server.stream_call', new_callable=AsyncMock) as answer:
                answer.return_value = {'sessionId': 'retained'}
                respond = FakeMCPServer.instance.tools['answer_questions']
                self.assertEqual(respond('retained', 'run', {'q': 'CSV'}, ctx=context), answer.return_value)
                self.assertEqual(answer.call_args.args[1:3], ('/messages', {
                    'sessionId': 'retained', 'resumeRunId': 'run', 'answers': {'q': 'CSV'}}))
            list_chats = FakeMCPServer.instance.tools['list_chats']
            with patch('popot_agents.mcp_server.OrchestratorClient.list_chats', return_value={'chats': []}):
                self.assertEqual(list_chats(), {'chats': []})
            with patch('popot_agents.mcp_server.OrchestratorClient.previous_sessions', return_value=matches) as lookup:
                self.assertEqual(list_chats(task=pr, role='planner'), {'sessions': matches})
                lookup.assert_called_once_with(pr, 'planner', None)
            no_id = types.SimpleNamespace(request_context=types.SimpleNamespace(meta={}))
            with patch('popot_agents.mcp_server.stream_call', new_callable=AsyncMock) as fresh:
                fresh.return_value = {'sessionId': 'fresh'}
                self.assertEqual(run(pr, ctx=no_id)['sessionId'], 'fresh')
                self.assertEqual(fresh.call_args.args[1:3], ('/tasks', {'task': pr, 'role': 'planner'}))
            with patch('popot_agents.mcp_server.stream_call', new_callable=AsyncMock) as streamed:
                streamed.return_value = {'sessionId': 'solo123', 'answer': 'done'}
                solo = FakeMCPServer.instance.tools["run_task"](
                    "work alone", role="backend_engineer", disable_delegation=True, ctx=context)
                self.assertEqual(solo['sessionId'], 'solo123')
                self.assertEqual(streamed.call_args.args[1:3], ('/tasks', {
                    'task': 'work alone', 'requestId': 'solo-call',
                    'role': 'backend_engineer', 'disableDelegation': True}))
                FakeMCPServer.instance.tools["run_task"](
                    "work alone", role="backend_engineer", ctx=context)
                self.assertNotIn('disableDelegation', streamed.call_args.args[2])
            continued = FakeMCPServer.instance.tools["run_task"](
                "что еще добавишь?", role="planner",
                sessionId="d7ed630a2ce24092")
            self.assertEqual(continued["sessionId"], "d7ed630a2ce24092")
            self.assertEqual(continued["container"], "popot-chat-d7ed630a2ce24092")
            self.assertEqual(self.calls[-1], ("POST", "/messages", {
                "message": "что еще добавишь?", "sessionId": "d7ed630a2ce24092",
                "role": "planner",
            }))
            self.assertEqual(FakeMCPServer.instance.tools["run_task"](
                "continue", session_id="d7ed630a2ce24092")["sessionId"],
                "d7ed630a2ce24092")
            message = FakeMCPServer.instance.tools["send_message"](
                "one more turn", session_id="d7ed630a2ce24092")
            self.assertEqual(message["sessionId"], "d7ed630a2ce24092")
            self.assertEqual(message["container"], "popot-chat-d7ed630a2ce24092")
            self.assertEqual(FakeMCPServer.instance.tools["run_task"](
                "1+3?", role="planner", sessionId="")["sessionId"],
                "task123")
            self.assertEqual(self.calls[-1], ("POST", "/tasks", {
                "task": "1+3?", "role": "planner",
            }))
            self.assertEqual(FakeMCPServer.instance.tools["run_task"](
                "continue", sessionId="", session_id="d7ed630a2ce24092")["sessionId"],
                "d7ed630a2ce24092")
            with self.assertRaisesRegex(ValueError, "must match"):
                FakeMCPServer.instance.tools["run_task"](
                    "continue", sessionId="first", session_id="second")
        server = FakeMCPServer.instance
        advertised = {tool.name: tool.input_schema
                      for tool in asyncio.run(server.list_tools())}
        self.assertNotIn('anyOf', advertised['run_task'])
        self.assertNotIn('anyOf', advertised['send_message'])
        self.assertIn("each role coordinates", advertised["run_task"]["properties"]["role"]["description"])
        self.assertIn("session", advertised["send_message"]["properties"]["session_id"]["description"])
        self.assertEqual(server.name, "popot-agents")
        self.assertEqual(server.transport, "streamable-http")
        self.assertEqual(set(server.tools), {"run_task", "send_message", "answer_questions", "list_chats", "get_chat"})
        self.assertTrue(server.transport_settings["stateless_http"])
        self.assertFalse(server.transport_settings["json_response"])
        self.assertTrue(server.transport_settings["transport_security"]["enable_dns_rebinding_protection"])
        from popot_agents.mcp_server import MCPHTTPLoggingMiddleware
        logged_app = server.streamable_http_app(stateless_http=True, json_response=False)
        self.assertIsInstance(logged_app, MCPHTTPLoggingMiddleware)
        self.assertEqual(logged_app.app, "upstream-asgi-app")


class HttpLoggingTests(unittest.TestCase):
    def test_mcp_logs_request_body_and_response_headers_without_changing_asgi_messages(self):
        from popot_agents.mcp_server import MCPHTTPLoggingMiddleware

        scope = {"type": "http", "method": "POST", "path": "/mcp",
                 "client": ("192.0.2.7", 4321), "headers": [
                     (b"content-type", b"application/json"),
                     (b"authorization", b"Bearer request-secret"),
                     (b"mcp-session-id", b"session-secret"),
                 ]}
        body = json.dumps({"method": "tools/call", "params": {
            "arguments": {"task": "Write a story", "api_key": "body-secret"}}}).encode()
        received = []
        sent = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            sent.append(message)

        async def app(_scope, receive_message, send_message):
            received.append(await receive_message())
            await send_message({"type": "http.response.start", "status": 200,
                                "headers": [(b"content-type", b"application/json"),
                                            (b"set-cookie", b"response-secret")]})
            await send_message({"type": "http.response.body", "body": b"{}"})

        output = io.StringIO()
        with redirect_stderr(output):
            asyncio.run(MCPHTTPLoggingMiddleware(app)(scope, receive, send))
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([event["event"] for event in events],
                         ["mcp_request", "mcp_request_body", "mcp_response"])
        self.assertEqual({event["request_id"] for event in events}, {events[0]["request_id"]})
        self.assertEqual(events[0]["client_ip"], "192.0.2.7")
        self.assertEqual(events[0]["method"], "POST")
        self.assertEqual(events[1]["body"]["params"]["arguments"]["task"], "Write a story")
        self.assertEqual(events[2]["status"], 200)
        self.assertIn(["content-type", "application/json"], events[2]["headers"])
        self.assertEqual(received[0]["body"], body)
        self.assertEqual(sent[1]["body"], b"{}")
        for secret in ("request-secret", "session-secret", "body-secret", "response-secret"):
            self.assertNotIn(secret, output.getvalue())


if __name__ == "__main__":
    unittest.main()
