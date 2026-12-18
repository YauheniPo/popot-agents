"""Coverage for small PR-102 branches across worker helpers and MCP adapters."""
import asyncio
import json
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from popot_agents.worker import context
from popot_agents.worker import delegation_policy
from popot_agents.worker import file_worker
from popot_agents.worker import publication_journal as pj


def test_compact_tool_results_history_overflow_branch_edges():
    messages = [{'role': 'tool', 'content': 'x'}]
    assert context.compact_tool_results(
        messages, lambda *args: 'saved', budget_chars=10, recent_results=0, history_overflow=1) == 0
    messages = [
        {'role': 'assistant'},
        {'role': 'user', 'content': 'hi'},
        {'role': 'tool', 'content': 'x'},
    ]
    assert context.compact_tool_results(
        messages, lambda *args: 'saved', budget_chars=10, recent_results=0, history_overflow=1) == 0


def test_pending_assignment_skips_child_with_different_revision():
    arguments = {'role': 'backend_engineer', 'task': 'fix', 'revision': 'abc'}
    children = {('backend_engineer', 'fix'): {'pending': True, 'target_revision': 'def'}}
    assert delegation_policy.pending_assignment(arguments, (), children, {}) is None


def test_repository_context_code_graph_failures(monkeypatch, tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    monkeypatch.setattr(file_worker, 'WORKSPACE_ROOT', tmp_path)
    monkeypatch.setattr(file_worker, '_discover_repositories', lambda root: ([repo], [], False))
    monkeypatch.setattr(file_worker, '_read_documents', lambda repository, root: {})
    monkeypatch.setattr(file_worker, '_read_adrs', lambda repository, root: ([], {}))
    from popot_agents.worker import code_graph as cg

    monkeypatch.setattr(cg, 'code_graph', lambda *args, **kwargs: (_ for _ in ()).throw(ValueError('bad graph')))
    result = file_worker.repository_context(focus='source.py')
    assert result['code_graph_error'] == 'ValueError'

    monkeypatch.setattr(cg, 'code_graph', lambda *args, **kwargs: {})
    result = file_worker.repository_context(focus='source.py')
    assert 'code_graph' not in result


def test_publication_journal_non_push_flow_and_git_rejection_edges(monkeypatch):
    arguments = {'command': 'echo hi'}
    execute = Mock(return_value='ok')
    monkeypatch.setattr(pj, 'executed_commands', lambda command: [['echo', 'hi']])
    monkeypatch.setattr(pj, '_publication_command', lambda words: None)
    assert pj.shell_publication(arguments, execute) == 'ok'
    assert execute.call_args.args[0] is arguments

    assert pj._git_line_failure(
        '!\trefs/heads/topic:refs/heads/topic\tunexpected', 'refs/heads/topic', 'exit_code=1') is None

    op = {'action': 'push', 'repo': 'owner/repo', 'target': 'topic', 'sha': 'a' * 40}
    monkeypatch.setattr(pj, 'executed_commands', lambda command: [['git', 'push']])
    monkeypatch.setattr(pj, '_publication_command', lambda words: 'push')
    monkeypatch.setattr(pj, '_push_plan', lambda args: (op, '/tmp', 'url', 'ref', 'pinned', []))
    monkeypatch.setattr(pj, '_remote_head', Mock(side_effect=['b' * 40, 'c' * 40]))
    monkeypatch.setattr(pj, '_push_preview', lambda *args: 'preview')
    monkeypatch.setattr(pj, 'journal', lambda *args, **kwargs: 'execute')
    with pytest.raises(pj.PublicationBlocked):
        pj.shell_publication({'command': 'git push'}, Mock(return_value='exit_code=0\n'))


def test_mcp_server_stream_and_threaded_answer_paths():
    class FakeMCPServer:
        instance = None

        def __init__(self, name, **settings):
            self.name = name
            self.settings = settings
            self.tools = {}
            FakeMCPServer.instance = self

        def tool(self):
            def register(function):
                self.tools[function.__name__] = (
                    lambda *args, **kwargs: asyncio.run(function(*args, **kwargs))
                    if asyncio.iscoroutinefunction(function) else function)
                return function
            return register

        async def list_tools(self):
            return []

        def run(self, transport, **settings):
            self.transport = transport
            self.transport_settings = settings

        def streamable_http_app(self, **settings):
            return 'app'

    mcpserver = types.ModuleType('mcp.server.mcpserver')
    mcpserver.MCPServer = FakeMCPServer
    mcpserver.Context = type('Context', (), {})
    security = types.ModuleType('mcp.server.transport_security')
    security.TransportSecuritySettings = lambda **settings: settings
    with patch.dict(sys.modules, {
        'mcp': types.ModuleType('mcp'),
        'mcp.server': types.ModuleType('mcp.server'),
        'mcp.server.mcpserver': mcpserver,
        'mcp.server.transport_security': security,
    }), patch.dict(os.environ, {'MCP_ORCHESTRATOR_URL': 'http://127.0.0.1:9'}), \
            patch('urllib.request.urlopen'):
        from popot_agents import mcp_server
        mcp_server.main()
        tools = FakeMCPServer.instance.tools
        context_obj = SimpleNamespace(request_context=SimpleNamespace(meta={'callId': 'call-1'}))
        with patch.object(mcp_server, 'stream_call', new_callable=AsyncMock) as stream:
            stream.return_value = {'sessionId': 's', 'answer': 'ok'}
            result = tools['send_message']('hello', role='backend_engineer', ctx=context_obj)
            assert result == {'sessionId': 's', 'answer': 'ok'}
            assert stream.call_args.args[2] == {'message': 'hello', 'requestId': 'call-1',
                'role': 'backend_engineer'}
        with patch.object(mcp_server.OrchestratorClient, '_request', return_value={'ok': True}) as request:
            result = tools['answer_questions']('sid', 'run', {'q': 'a'})
            assert result == {'ok': True}
            request.assert_called_once_with('POST', mcp_server.MESSAGE_PATH,
                {'sessionId': 'sid', 'resumeRunId': 'run', 'answers': {'q': 'a'}})


def test_cognee_memory_requests_roles_and_mcp_recall_tool(monkeypatch, tmp_path):
    from popot_agents.worker import cognee_memory

    memory = cognee_memory.CogneeMemory('http://cognee.test', 'secret')
    memory._request = Mock(return_value={'status': 'ok'})
    assert memory.memory_progress('sess-1', {'phase': 'recall'}) == {'status': 'ok'}
    memory._request.assert_called_once()
    assert memory._request.call_args.args[0] == '/api/v1/popot/sessions/sess-1/memory'

    memory = cognee_memory.CogneeMemory('http://cognee.test', 'secret')
    memory._dataset_id = Mock(return_value='dataset-id')
    memory._request = Mock(return_value={'status': 'ok'})
    memory.recall('query', dataset_name='project-a', role='qa_engineer')
    payload = json.loads(memory._request.call_args.args[1])
    assert payload['role'] == 'qa_engineer'

    class FakeServer:
        def __init__(self, name):
            self.tools = {}

        def tool(self):
            def register(function):
                self.tools[function.__name__] = function
                return function
            return register

    with patch.dict(os.environ, {'COGNEE_API_URL': 'http://cognee.test', 'COGNEE_PASSWORD': 'secret'}), \
            patch.object(cognee_memory.CogneeMemory, 'recall', return_value={'status': 'empty', 'memories': []}) as recall, \
            patch('mcp.server.mcpserver.MCPServer', FakeServer):
        server = cognee_memory.create_server()
        result = json.loads(server.tools['recall']('query'))
        assert result == {'status': 'empty', 'memories': []}
        assert recall.call_args.args == ('query', 'popot-agents', 5)

    source = Path(cognee_memory.__file__).read_text()
    fake_file = tmp_path / 'isolated' / 'cognee_memory.py'
    namespace = {'__package__': None, '__file__': str(fake_file), '__name__': 'cognee_isolated_probe'}
    exec(compile(source, cognee_memory.__file__, 'exec'), namespace)
    assert 'CogneeMemory' in namespace
