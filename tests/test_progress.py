import asyncio
import io
import json
import tempfile
import threading
import unittest
import os
import socket
import subprocess
import sys
import time
import importlib.util
from pathlib import Path
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

from popot_agents.progress import observe_progress, emit_progress, forward_progress, format_progress
from popot_agents.mcp_server import OrchestratorClient, stream_call
from popot_agents.orchestrator.main import create_server, AgentRunError


class ProgressTests(unittest.TestCase):
    def test_scoped_progress_keeps_root_source_and_immediate_parent_through_nested_forwarding(self):
        from popot_agents.progress import scoped_progress, TurnProgress
        root, parent, child = 'a' * 16, 'b' * 16, 'c' * 16
        original = format_progress('tool_call', name='bash', root_session_id='untrusted-root')
        nested = scoped_progress('qa_engineer', original, session_id=child,
                                 root_session_id=root, parent_session_id=parent)
        forwarded = scoped_progress('backend_engineer', nested, session_id=parent,
                                    root_session_id=root, parent_session_id=root)
        event = json.loads(forwarded)
        self.assertEqual(event['root_session_id'], root)
        self.assertEqual(event['agent_session_id'], child)
        self.assertEqual(event['parent_session_id'], parent)
        self.assertEqual(event['agent_role'], 'qa_engineer')
        self.assertEqual(json.loads(original)['root_session_id'], 'untrusted-root')
        progress = TurnProgress(root)
        progress.update(forwarded)
        self.assertEqual({key: progress.snapshot()['lastAction'][key] for key in
                          ('root_session_id', 'agent_session_id', 'parent_session_id')},
                         {key: event[key] for key in
                          ('root_session_id', 'agent_session_id', 'parent_session_id')})

    def test_combo_progress_names_the_confirmed_target_and_clears_it_for_a_new_request(self):
        from urllib.request import Request
        from popot_agents.worker.model_transport import _model_request
        from popot_agents.progress import ProgressModel, scoped_progress, worker_model_scope
        events = []
        combo = 'ax-free'
        model = ProgressModel(combo, provider='omniroute_free')
        def collect(message):
            events.append(json.loads(scoped_progress('planner', message, session_id='a' * 16, model=model)))
        targets = ['sophea/qwen4-max:free', 'nvidia/nvidia/nemotron']
        replies = []
        for target in targets:
            response = io.BytesIO(b'{"model":"ax-free","choices":[]}')
            response.headers = {'X-Popot-Model': target}
            replies.append(response)
        with patch.dict(os.environ, {'HARNESS_MODEL': combo, 'HARNESS_MODEL_PROVIDER': 'omniroute_free'}), \
                worker_model_scope(), observe_progress(collect), \
                patch('urllib.request.urlopen', side_effect=replies), redirect_stderr(io.StringIO()):
            for _ in targets:
                _model_request(Request('http://worker.test'), round_number=1, messages=[], schemas=[],
                               remaining_seconds=lambda: 60, model=combo)
                emit_progress('tool_call')
        self.assertEqual([e['model'] for e in events if e['event'] == 'model_request'], [None, None])
        for kind in ('model_response', 'tool_call'):
            self.assertEqual([e['model'] for e in events if e['event'] == kind], [targets[0], 'nvidia/nemotron'])
        self.assertTrue(all(e['requested_model'] == combo for e in events))

    def test_provider_reasoning_is_reported_before_tools_and_preserved_for_model(self):
        from popot_agents.worker.pi_session import run_session
        first = {
            'role': 'assistant', 'content': None,
            'reasoning': 'Provider explanation. test-reasoning-secret',
            'reasoning_details': [
                {'type': 'reasoning.summary', 'summary': 'Provider summary.'},
                {'type': 'reasoning.encrypted', 'data': 'opaque-provider-block', 'id': 'r1'}],
            'tool_calls': [{'id': 'tool1', 'type': 'function',
                            'function': {'name': 'utc_time', 'arguments': '{}'}}],
        }
        responses = [first, {'role': 'assistant', 'content': 'done',
                             'reasoning_content': 'Provider final explanation.'}]
        calls, received = [], []

        def respond(call, timeout):
            calls.append(json.loads(call.data))
            return io.BytesIO(json.dumps({'model': f'upstream-{len(calls)}',
                'choices': [{'message': responses[len(calls) - 1]}]}).encode())

        def execute(*args, **kwargs):
            events = [json.loads(message) for message in received]
            self.assertIn({'event': 'assistant_reasoning', 'round': 1, 'model': 'upstream-1',
                           'reasoning': 'Provider explanation. [REDACTED]',
                           'reasoning_details': first['reasoning_details']}, events)
            return 'tool-result'

        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model.test/v1',
                                    'HARNESS_MODEL': 'test',
                                    'TEST_API_KEY': 'test-reasoning-secret'}, clear=True), \
             patch('urllib.request.urlopen', side_effect=respond), \
             patch('popot_agents.tools.execute_tool', side_effect=execute), \
             observe_progress(received.append), redirect_stderr(io.StringIO()):
            self.assertEqual(run_session('hello', {'tools': ['utc_time']}), 'done')
        self.assertEqual(calls[1]['messages'][1], first)
        events = [json.loads(message) for message in received]
        self.assertIn({'event': 'assistant_reasoning', 'round': 2, 'model': 'upstream-2',
                       'reasoning_content': 'Provider final explanation.'}, events)
        self.assertTrue(all(event.get('model') for event in events))
        self.assertEqual([event['model'] for event in events if event['event'] == 'model_request'],
                         ['test', 'test'])
        self.assertEqual([event['model'] for event in events if event['event'] == 'tool_result'],
                         ['upstream-1'])
        self.assertEqual(events[-1]['model'], 'upstream-2')
        self.assertNotIn('test-reasoning-secret', '\n'.join(received))

    def test_no_reasoning_event_is_invented_when_provider_omits_it(self):
        from popot_agents.worker.pi_session import run_session
        received = []
        response = {'choices': [{'message': {'content': 'done', 'reasoning': None,
                                             'reasoning_details': []}}]}
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://model.test/v1',
                                    'HARNESS_MODEL': 'test'}, clear=True), \
             patch('urllib.request.urlopen', return_value=io.BytesIO(json.dumps(response).encode())), \
             observe_progress(received.append), redirect_stderr(io.StringIO()):
            self.assertEqual(run_session('hello'), 'done')
        events = [json.loads(item) for item in received]
        self.assertNotIn('assistant_reasoning', [event['event'] for event in events])
        self.assertEqual({event['model'] for event in events}, {'test'})

    def test_harness_events_forward_original_fields_without_a_translation_catalog(self):
        from popot_agents.progress import trace_event as _trace
        received = []
        with observe_progress(received.append), redirect_stderr(io.StringIO()), \
             patch.dict(os.environ, {'TEST_API_KEY': 'test-secret-value'}):
            _trace('new_harness_event', phase='inspect', percent=12, details={'file': 'app.py'})
            _trace('assistant_message', content='Проверяю обработку ошибок в PR.')
            _trace('tool_error', name='mcp__github__pull_request_read', status=404,
                   error='not found', token='test-secret-value')
            _trace('assistant_answer', content='Готово. test-secret-value')
        events = [json.loads(message) for message in received]
        self.assertEqual(events, [
            {'event': 'new_harness_event', 'model': None, 'phase': 'inspect', 'percent': 12, 'details': {'file': 'app.py'}},
            {'event': 'assistant_message', 'model': None, 'content': 'Проверяю обработку ошибок в PR.'},
            {'event': 'tool_error', 'model': None, 'name': 'mcp__github__pull_request_read', 'status': 404,
             'error': 'not found', 'token': '[REDACTED]'},
            {'event': 'assistant_answer', 'model': None, 'content': 'Готово. [REDACTED]'}])

    def test_forwarded_progress_keeps_native_fields_and_rejects_invalid_frames(self):
        messages = []
        event = format_progress('new_event', agent_role='code_reviewer', content='Проверяю PR')
        with observe_progress(messages.append):
            for message in (event, 'not json', '{}', '[]', '{"event": null}', None, {}):
                forward_progress(message)
        self.assertEqual(messages, [event])

    def test_simultaneous_requests_have_separate_observers(self):
        from popot_agents.progress import select_worker_model, worker_model_scope
        barrier = threading.Barrier(2)
        received = [[], []]
        def run(index, event):
            with observe_progress(received[index].append), worker_model_scope():
                select_worker_model(f'model-{index}')
                barrier.wait(timeout=2)
                emit_progress('tool_call', name=event)
        threads = [threading.Thread(target=run, args=(0, 'bash')),
                   threading.Thread(target=run, args=(1, 'read_file'))]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=3)
        self.assertEqual([[json.loads(item) for item in group] for group in received],
                         [[{'event': 'tool_call', 'name': 'bash', 'model': 'model-0'}],
                          [{'event': 'tool_call', 'name': 'read_file', 'model': 'model-1'}]])

    def test_original_harness_fields_and_observers_are_request_scoped(self):
        first, second = [], []
        with observe_progress(first.append):
            emit_progress('tool_call', name='bash', arguments={'command': 'git status'})
            with observe_progress(second.append):
                emit_progress('assistant_message', content='Проверяю изменения')
            emit_progress('assistant_answer', content='Готово')
        emit_progress('model_request')
        self.assertEqual([json.loads(item) for item in first], [
            {'event': 'tool_call', 'model': None, 'name': 'bash', 'arguments': {'command': 'git status'}},
            {'event': 'assistant_answer', 'model': None, 'content': 'Готово'}])
        self.assertEqual(json.loads(second[0]), {'event': 'assistant_message', 'model': None, 'content': 'Проверяю изменения'})


class SessionWorkerProgressTests(unittest.TestCase):
    def test_docker_socket_client_reads_progress_and_fragmented_final_answer(self):
        from popot_agents.worker import session_worker
        from contextlib import redirect_stdout
        message = format_progress('tool_call', name='read_file')
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'chat.sock')
            progress_received = threading.Event()
            class Output(io.StringIO):
                def flush(self):
                    if self.getvalue().endswith('\n'):
                        progress_received.set()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(path)
                server.listen()
                def respond():
                    with server.accept()[0] as connection:
                        connection.recv(8192)
                        connection.sendall((json.dumps({'progress': message}) + '\n').encode())
                        if not progress_received.wait(1):
                            return
                        body = (json.dumps({'answer': 'готово'}, ensure_ascii=False) + '\n').encode()
                        try:
                            connection.sendall(body[:-3])
                            time.sleep(.02)
                            connection.sendall(body[-3:])
                        except OSError:
                            pass  # The regression closes the socket after the first frame.
                thread = threading.Thread(target=respond)
                thread.start()
                output = Output()
                with patch.object(session_worker, 'SOCKET_PATH', path), \
                     patch('sys.stdin', io.StringIO('{"message":"work","progress":true}')), \
                     redirect_stdout(output):
                    session_worker.client('message')
                thread.join(timeout=2)
        self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()],
                         [{'progress': message}, {'answer': 'готово'}])


class StreamingProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_progress_has_session_ids_from_acceptance_through_errors(self):
        started_ids, received = [], []
        class Chat:
            container_name = 'worker-test'
            def send(self, message):
                emit_progress('model_response', model='resolved-model')
                for event in ('output', 'tool_call', 'tool_result'):
                    emit_progress(event)
                if message == 'fail':
                    raise AgentRunError('worker failed')
                return {'answer': 'done'}
            def is_alive(self): return True
            def close(self): pass
        class Runner:
            model = 'route-alias'
            def start_chat(self, sid, *_):
                started_ids.append(sid)
                emit_progress('worker_starting')
                return Chat()
        class BrokenRunner:
            def start_chat(self, sid, *_):
                started_ids.append(sid)
                emit_progress('worker_starting')
                raise AgentRunError('startup failed')
        class Context:
            request_context = SimpleNamespace(meta={'progress_token': 'session-ids'})
            def __init__(self, events=None):
                self.events = received if events is None else events
            async def report_progress(self, value, total=None, message=None):
                self.events.append(json.loads(message))
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
            server = create_server({'test': Runner(), 'broken': BrokenRunner()},
                session_dir=directory, host='127.0.0.1', port=0)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            client = OrchestratorClient(f'http://127.0.0.1:{server.server_port}')
            try:
                result = await stream_call(client, '/tasks', {'agent': 'test', 'task': 'work'}, Context())
                root = result['sessionId']
                self.assertEqual(received[0]['event'], 'accepted')
                self.assertEqual(received[-1]['event'], 'completed')
                self.assertEqual(received[0]['model'], 'route-alias')
                self.assertEqual(received[-1]['model'], 'resolved-model')
                self.assertTrue(all(event.get('model') for event in received))
                self.assertEqual([json.loads(item) for item in result['activity']], received[-20:])
                for event in received:
                    self.assertEqual(event['root_session_id'], root)
                    self.assertEqual(event['agent_session_id'], root)
                    self.assertIsNone(event['parent_session_id'])
                streams = [[], []]
                results = await asyncio.gather(*(stream_call(client, '/tasks',
                    {'agent': 'test', 'task': 'work'}, Context(events)) for events in streams))
                self.assertNotEqual(results[0]['sessionId'], results[1]['sessionId'])
                for parallel, events in zip(results, streams):
                    for event in events:
                        self.assertEqual(event['root_session_id'], parallel['sessionId'])
                        self.assertEqual(event['agent_session_id'], parallel['sessionId'])
                        self.assertIsNone(event['parent_session_id'])
                for path, payload, expected_id in (
                        ('/messages', {'sessionId': root, 'message': 'fail'}, root),
                        ('/tasks', {'agent': 'broken', 'task': 'work'}, None)):
                    received.clear()
                    context = Context()
                    with self.assertRaisesRegex(RuntimeError, 'HTTP 502'):
                        await stream_call(client, path, payload, context)
                    expected_id = expected_id or started_ids[-1]
                    self.assertEqual(received[0]['event'], 'accepted')
                    self.assertEqual(received[-1]['event'], 'failed')
                    self.assertEqual(received[0]['model'], 'route-alias' if path == '/messages' else None)
                    self.assertEqual(received[-1]['model'], 'resolved-model' if path == '/messages' else None)
                    for event in received:
                        self.assertEqual(event['root_session_id'], expected_id)
                        self.assertEqual(event['agent_session_id'], expected_id)
                        self.assertIsNone(event['parent_session_id'])
                received.clear()
                context = Context()
                with self.assertRaisesRegex(RuntimeError, 'HTTP 404'):
                    await stream_call(client, '/tasks', {'agent': 'missing', 'task': 'work'}, context)
                self.assertEqual([event['event'] for event in received], ['accepted', 'failed'])
                for event in received:
                    for key in ('root_session_id', 'agent_session_id', 'parent_session_id', 'model'):
                        self.assertIsNone(event[key])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    @unittest.skipUnless(importlib.util.find_spec('mcp'), 'requires the installed MCP SDK')
    async def test_real_mcp_transport_sends_progress_notifications_before_result(self):
        from mcp import Client
        import httpx2
        finish = threading.Event()
        received = []
        class Chat:
            container_name = 'worker-test'
            def send(self, message):
                if message == 'fail':
                    raise AgentRunError('review failed sessionId=0123456789abcdef test-error-secret')
                forward_progress(format_progress('assistant_message', agent_role='code_reviewer', content='Проверяю PR'))
                forward_progress(format_progress('assistant_reasoning', agent_role='code_reviewer',
                                                 reasoning='Provider reasoning fixture.'))
                if not finish.wait(5): raise AgentRunError('progress was buffered until completion')
                return {'answer':'done'}
            def close(self): pass
            def is_alive(self): return True
        class Runner:
            model = 'review-model'
            def start_chat(self, *_): return Chat()
        async def progress(value, total=None, message=None):
            received.append((value, total, message))
            if json.loads(message).get('reasoning') == 'Provider reasoning fixture.': finish.set()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
            server = create_server({'test':Runner()}, session_dir=directory, host='127.0.0.1', port=0)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            with socket.socket() as reservation:
                reservation.bind(('127.0.0.1', 0))
                port = reservation.getsockname()[1]
            with open(os.path.join(directory, 'mcp.log'), 'wb') as log:
                process = subprocess.Popen([sys.executable, '-u', '-m', 'popot_agents.mcp_server'],
                    env={**{name: os.environ[name] for name in
                            ('PATH', 'PYTHONPATH', 'LANG', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'SYSTEMROOT')
                            if name in os.environ},
                         'MCP_HOST':'127.0.0.1','MCP_PORT':str(port),
                         'MCP_TEST_API_KEY': 'test-error-secret',
                         'MCP_ORCHESTRATOR_URL':f'http://127.0.0.1:{server.server_port}'},
                    stdout=subprocess.DEVNULL, stderr=log)
                try:
                    url = f'http://127.0.0.1:{port}/mcp'
                    async with httpx2.AsyncClient(trust_env=False, timeout=.3) as http:
                        for _ in range(60):
                            try:
                                async with http.stream('GET', url):
                                    pass  # SDK 2.x GET opens a persistent SSE stream.
                                break
                            except httpx2.HTTPError: await asyncio.sleep(.1)
                        else: self.fail('MCP server did not start: ' + open(log.name).read())
                    from popot_agents.worker import mcp_client
                    remote = {'url': url, 'bearer_token_env': 'GITHUB_PERSONAL_ACCESS_TOKEN',
                              'tools': ['list_chats']}
                    with patch.dict(os.environ, {
                            'HARNESS_TOOL_ENV_NAMES_JSON': '["GITHUB_PERSONAL_ACCESS_TOKEN"]',
                            'GITHUB_PERSONAL_ACCESS_TOKEN': 'http-sdk-test-token'}):
                        discovered = await mcp_client._discover_one('gateway', remote)
                        self.assertIn('mcp__gateway__list_chats', discovered)
                        output = await mcp_client._call_one(remote, 'list_chats', {})
                        self.assertEqual(json.loads(output), {'chats': []})
                    for mode in ('auto', 'legacy', '2026-07-28'):
                        with self.subTest(protocol=mode):
                            finish.clear()
                            received.clear()
                            async with Client(url, mode=mode) as session:
                                if mode != "legacy":
                                    self.assertEqual(session.session.protocol_version, "2026-07-28")
                                tools = await session.list_tools()
                                tool = next(t for t in tools.tools if t.name == 'run_task')
                                self.assertNotIn('ctx', tool.input_schema['properties'])
                                result = await session.call_tool('run_task', {'agent':'test','task':'work'},
                                    read_timeout_seconds=10, progress_callback=progress)
                                self.assertFalse(result.is_error, result)
                                data = result.structured_content or json.loads(next(c.text for c in result.content if c.type == 'text'))
                                self.assertEqual(data['answer'], 'done')
                                self.assertIn({'event': 'assistant_message', 'agent_role': 'code_reviewer',
                                               'model': 'review-model',
                                               'content': 'Проверяю PR', 'agent_session_id': data['sessionId'],
                                               'root_session_id': data['sessionId'], 'parent_session_id': None},
                                              [json.loads(item) for item in data['activity']])
                                self.assertIn({'event': 'assistant_reasoning', 'agent_role': 'code_reviewer',
                                               'model': 'review-model',
                                               'reasoning': 'Provider reasoning fixture.',
                                               'agent_session_id': data['sessionId'],
                                               'root_session_id': data['sessionId'], 'parent_session_id': None},
                                              [json.loads(item) for item in data['activity']])
                            self.assertTrue(finish.is_set())
                            self.assertEqual([r[0] for r in received], list(range(1,len(received)+1)))
                            self.assertTrue(all(r[1] is None for r in received))
                    # Raw HTTP preserves the exact token; ClientSession normally
                    # replaces it with its generated request ID.
                    async with httpx2.AsyncClient(trust_env=False, timeout=10) as http:
                        for version in ('2025-11-25', '2026-07-28'):
                            for tool_name, argument in [('run_task', 'task'), ('send_message', 'message')]:
                                for meta in (None, {}, {'progressToken': ''}, {'progressToken': None},
                                             {'progressToken': 0}, {'progressToken': 'review-70'}):
                                    with self.subTest(version=version, tool=tool_name, meta=meta):
                                        params = {'name': tool_name, 'arguments': {'agent': 'test', argument: 'work'}}
                                        if meta is not None:
                                            params['_meta'] = dict(meta)
                                        if version == '2026-07-28':
                                            params.setdefault('_meta', {}).update({
                                                'io.modelcontextprotocol/protocolVersion': version,
                                                'io.modelcontextprotocol/clientCapabilities': {},
                                            })
                                        response = await http.post(url, headers={
                                            'Accept': 'application/json, text/event-stream',
                                            'MCP-Protocol-Version': version,
                                            'Mcp-Method': 'tools/call',
                                            'Mcp-Name': tool_name,
                                        }, json={'jsonrpc': '2.0', 'id': 99, 'method': 'tools/call', 'params': params})
                                        self.assertEqual(response.status_code, 200, response.text)
                                        if response.headers['content-type'].startswith('application/json'):
                                            events = [response.json()]
                                        else:
                                            events = [json.loads(line[6:]) for line in response.text.splitlines()
                                                      if line.startswith('data: ')]
                                        self.assertTrue(all('error' not in event for event in events), events)
                                        updates = [event for event in events
                                                   if event.get('method') == 'notifications/progress']
                                        token = meta.get('progressToken') if meta is not None else None
                                        if token is None or token == '':
                                            self.assertEqual(updates, [])
                                        else:
                                            self.assertTrue(updates)
                                            self.assertTrue(all(event['params']['progressToken'] == token
                                                                for event in updates))
                                            self.assertEqual(events[-1]['id'], 99)
                                        replies = [event['result'] for event in events if event.get('id') == 99]
                                        self.assertEqual(len(replies), 1)
                                        self.assertFalse(replies[0].get('isError'), replies[0])
                                        data = replies[0].get('structuredContent') or json.loads(
                                            next(item['text'] for item in replies[0]['content'] if item['type'] == 'text'))
                                        self.assertEqual(data['answer'], 'done')
                        for tool_name, argument in [('run_task', 'task'), ('send_message', 'message')]:
                            for version in ('2025-11-25', '2026-07-28'):
                                params = {'name': tool_name, 'arguments': {'agent': 'test', argument: 'fail'}}
                                if version == '2026-07-28':
                                    params['_meta'] = {'io.modelcontextprotocol/protocolVersion': version,
                                                      'io.modelcontextprotocol/clientCapabilities': {}}
                                response = await http.post(url, headers={
                                    'Accept': 'application/json, text/event-stream',
                                    'MCP-Protocol-Version': version,
                                    'Mcp-Method': 'tools/call', 'Mcp-Name': tool_name,
                                }, json={'jsonrpc': '2.0', 'id': 100, 'method': 'tools/call', 'params': params})
                                self.assertEqual(response.status_code, 200, response.text)
                                events = ([response.json()] if response.headers['content-type'].startswith('application/json')
                                          else [json.loads(line[6:]) for line in response.text.splitlines()
                                                if line.startswith('data: ')])
                                result = next(event['result'] for event in events if event.get('id') == 100)
                                self.assertTrue(result['isError'])
                                text = '\n'.join(item['text'] for item in result['content'] if item['type'] == 'text')
                                self.assertIn('HTTP 502: review failed sessionId=0123456789abcdef', text)
                                self.assertNotIn('test-error-secret', text)
                finally:
                    finish.set()
                    process.terminate()
                    try: process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)

    async def test_failed_task_remains_an_error_after_progress_started(self):
        class Chat:
            container_name = 'worker-test'
            def send(self, message):
                emit_progress('tool_call', name='bash')
                raise AgentRunError('provider failed')
            def close(self): pass
            def is_alive(self): return True
        class Runner:
            def start_chat(self, *_): return Chat()
        class Context:
            request_context = SimpleNamespace(meta=None)
            async def report_progress(self, *_, **__): pass
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
            server = create_server({'test': Runner()}, session_dir=directory, host='127.0.0.1', port=0)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                with self.assertRaisesRegex(RuntimeError, 'HTTP 502: provider failed'):
                    await stream_call(OrchestratorClient(f'http://127.0.0.1:{server.server_port}'),
                                      '/tasks', {'agent':'test','task':'fail'}, Context())
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    async def test_mcp_receives_action_before_answer_and_keeps_final_result(self):
        started, finish = threading.Event(), threading.Event()

        class Chat:
            container_name = 'worker-test'
            def send(self, message):
                for _ in range(250):
                    emit_progress('new_harness_event', value=1)
                emit_progress('tool_call', name='read_file')
                started.set()
                if not finish.wait(3):
                    raise AgentRunError('test did not receive progress before final answer')
                return {'answer': 'done'}
            def close(self): pass
            def is_alive(self): return True

        class Runner:
            def start_chat(self, *_): return Chat()

        class Context:
            request_context = SimpleNamespace(meta={'progress_token': 'test'})
            def __init__(self): self.events = []
            async def report_progress(self, progress, total=None, message=None):
                self.events.append((progress, total, message))
                if json.loads(message).get('name') == 'read_file':
                    self.assert_before_answer = not finish.is_set()
                    finish.set()

        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
            server = create_server({'test': Runner()}, session_dir=directory, host='127.0.0.1', port=0)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                context = Context()
                result = await stream_call(OrchestratorClient(f'http://127.0.0.1:{server.server_port}'),
                                           '/tasks', {'agent': 'test', 'task': 'work'}, context)
                self.assertTrue(started.is_set())
                self.assertTrue(context.assert_before_answer)
                self.assertEqual(result['answer'], 'done')
                self.assertIn({'event': 'tool_call', 'name': 'read_file', 'model': None,
                               'root_session_id': result['sessionId'], 'agent_session_id': result['sessionId'],
                               'parent_session_id': None}, [json.loads(item) for item in result['activity']])
                self.assertEqual(sum(json.loads(e[2]).get('event') == 'new_harness_event' for e in context.events), 250)
                self.assertEqual([e[0] for e in context.events], list(range(1, len(context.events) + 1)))
                self.assertTrue(all(e[1] is None for e in context.events))
            finally:
                finish.set()
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


if __name__ == '__main__':
    unittest.main()


def test_fallback_progress_preserves_provider_model_id_and_reason_through_nested_forwarding():
    from popot_agents.progress import ProgressModel, scoped_progress, worker_model_response, worker_model_scope
    events = []
    state = ProgressModel('ax-free', provider='omniroute_free')
    def collect(message):
        event = scoped_progress('backend', message, model=state, session_id='child')
        events.append(json.loads(scoped_progress('planner', event, session_id='parent')))
    with patch.dict(os.environ, {'HARNESS_MODEL': 'ax-free', 'HARNESS_MODEL_PROVIDER': 'omniroute_free'}), worker_model_scope(), observe_progress(collect):
        emit_progress('model_request', request_id='a')
        worker_model_response({'X-Popot-Route': 'sophea/qwen,nvidia/nvidia/nemotron',
                               'X-Popot-Route-Reasons': 'initial,http_404',
                               'X-Popot-Model': 'nvidia/nvidia/nemotron'}, request_id='a')
        emit_progress('model_response', request_id='a')
    assert events[0]['route_state'] == 'pending'
    assert events[2]['fallback_reason'] == 'http_404'
    assert events[-1]['route_state'] == 'responded'
    assert events[-1]['model'] == 'nvidia/nemotron'
    assert events[-1]['model_id'] == 'nvidia/nemotron'
    assert events[-1]['provider'] == 'nvidia'


def test_scoped_model_restores_leaf_identity_and_handles_older_routed_workers():
    from popot_agents.progress import ProgressModel, scoped_progress

    model = ProgressModel('ax-free', provider='omniroute_free')
    source = {'event': 'model_response', 'requested_model': 'ax-free', 'model': 'leaf',
              'provider': 'nvidia', 'model_id': 'leaf', 'route_state': 'responded'}
    scoped = json.loads(scoped_progress('planner', json.dumps(source), model=model))
    assert scoped['model'] == 'leaf'
    assert model.name == 'nvidia/leaf'
    old_request = json.loads(scoped_progress('planner', '{"event":"model_request","model":"ax-free"}', model=model))
    assert old_request['model'] is None
    assert old_request['route_state'] == 'pending'
    old_alias = json.loads(scoped_progress('planner', '{"event":"model_request","model":"ax-free"}'))
    assert old_alias['model'] == 'ax-free'
    unusual = {**source, 'model': 'alias'}
    unusual.pop('route_state')
    assert json.loads(scoped_progress('planner', json.dumps(unusual)))['model'] == 'alias'
