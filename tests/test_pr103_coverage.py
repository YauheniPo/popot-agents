"""Focused coverage for PR-103 small edge branches."""
import asyncio
import io
import json
import ssl
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.error import URLError

import pytest


def test_skill_frontmatter_without_description_keeps_full_content(tmp_path, monkeypatch):
    from popot_agents import skills

    skill = tmp_path / 'sample'
    skill.mkdir()
    (skill / 'SKILL.md').write_text('---\nname: sample\nlicense: MIT\n---\nUnique body.\n')
    monkeypatch.setattr(skills, 'SKILLS_ROOT', tmp_path)
    text = skills.load_skill_instructions(['sample'], include_references=False)
    assert 'Unique body.' in text


def test_health_curate_skips_oversized_and_curated_documents(tmp_path):
    from memory.health import HealthStore
    from tests.test_memory_health import capture

    store = HealthStore(tmp_path / 'health.db')
    big = capture('big', 'x' * 2600)
    store.scan('user', 'ds', 'project', [big])
    store.curate('user', 'ds', [big])
    assert not store.archived('user', 'ds')


def test_bounded_transcript_skips_observations_that_do_not_fit():
    from popot_agents.worker.final_result import _bounded_transcript

    scope = [{'role': 'user', 'content': 'task'}]
    recorded = [{'source': 'recorded_tool_result', 'content': 'x' * 500}]
    result = _bounded_transcript([recorded[0]], scope, [], 10, recorded)
    assert result[0]['source'] == 'scope_or_context_not_execution_evidence'


def test_agent_worker_main_uses_http_session(monkeypatch, capsys):
    from popot_agents.worker import agent_worker

    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'task': 'verify'})))
    monkeypatch.setenv('HARNESS_SESSION_MODE', 'http')
    monkeypatch.setenv('HARNESS_ROLE_JSON', '{}')
    with patch('popot_agents.worker.pi_session.run_session', return_value='done') as run:
        agent_worker.main()
    assert json.loads(capsys.readouterr().out) == {'answer': 'done'}
    run.assert_called_once()


def test_tools_network_recovery_readiness_offline(monkeypatch):
    from popot_agents import tools

    args = {'repository': 'owner/repo', 'number': 1, 'sonar_project': 'proj',
            'coverage_scope': 'patch', 'minimum_coverage': 100}
    monkeypatch.setattr(tools, 'safe_tool_env', lambda: {'GITHUB_PERSONAL_ACCESS_TOKEN': 'token'})
    completed = SimpleNamespace(returncode=3, stdout=json.dumps({'offline': {'service': 'github'}}))
    with patch.object(tools.subprocess, 'run', return_value=completed):
        with pytest.raises(tools.ReadinessOffline) as caught:
            tools.execute_tool('pr_readiness', args, ['pr_readiness'], network_recovery=True)
    assert caught.value.args[0] == {'service': 'github'}


def test_retrieval_skips_unusable_hits_and_missing_reference(monkeypatch):
    from memory import retrieval

    assert retrieval._distinct([{'status': 'other'}, {'text': ' kept '}]) == [{'text': ' kept '}]

    async def run():
        chunks = AsyncMock(return_value=[{'text': 'A', 'source': 'chunks'}])
        graph = AsyncMock(return_value=[])
        lexical = AsyncMock(return_value=[])
        monkeypatch.setattr(retrieval, '_reference_hits',
                            lambda query, sources: [{'text': 'missing', 'source': 'system'}])
        return await retrieval.retrieve('HYBRID', 3, chunks, graph, lambda rows: rows,
                                        lexical=lexical, reference=('query', ('src',)))

    result = asyncio.run(run())
    assert [hit['text'] for hit in result['hits']] == ['A']


def test_offline_service_ignores_non_resumable_and_maps_sonarqube():
    from popot_agents.worker import mcp_client

    assert mcp_client.offline_service('unknown', {}, RuntimeError('x')) is None
    with patch.object(mcp_client, 'service_url', return_value=None):
        assert mcp_client.offline_service('sonarqube', {}, mcp_client.MCPToolError('bad')) is None


def test_pi_harness_rejects_invalid_command_and_missing_messages():
    from popot_agents.worker import pi_harness

    stream = io.BytesIO(b'[]\n')
    with pytest.raises(pi_harness._BridgeError, match='Invalid Pi command'):
        pi_harness._read(stream)

    class Connection:
        def __init__(self):
            self.sent = []

        def makefile(self, mode):
            return io.BytesIO(b'{"action":"prepare"}\n{"action":"model"}\n')

        def settimeout(self, timeout):
            pass

        def sendall(self, data):
            self.sent.append(data)

    def turn(number):
        yield pi_harness.ModelRequest('model', [], [], [], False, False, False)

    connection = Connection()
    deadline = time.monotonic() + 10
    with pytest.raises(pi_harness._BridgeError, match='model context'):
        pi_harness._drive(turn, connection, deadline)


def test_publications_chain_and_repair_skip_paths():
    from ax_local.api import publications

    assert publications._confirmed_chain({}, 'actor', 'run', 'owner/repo', 'base', 'head', approval_revision='head') is False
    records = {'push': {'action': 'push', 'actor': 'actor', 'claimedRun': 'run', 'repo': 'owner/repo',
                        'updated': '2026-01-01', 'target': 'topic', 'state': 'confirmed',
                        'sha': 'head', 'base': 'other'}}
    assert publications._confirmed_chain(records, 'actor', 'run', 'owner/repo', 'base', 'head', approval_revision='head') is False

    receipt = {'sessionId': 'worker', 'role': 'backend_engineer',
               'outcome': {'status': 'completed'}, 'observations': []}
    run = SimpleNamespace(metadata={'publication_owner': 'worker', 'run_id': 'run-1',
                                    'pr_requirements': {'repair': True}}, root_id='root')
    checkpoint = {'failed_delegations': [('key', {'session_id': 'other'})]}
    assert publications.reconcile_repair(SimpleNamespace(), run, checkpoint, receipt,
                                         {'run_id': 'run-1'}) is None


def test_cognee_request_tls_and_connection_errors():
    from popot_agents.worker.cognee_memory import CogneeMemory, MemoryConnectionError, MemoryServiceError

    memory = CogneeMemory('http://fixture.invalid', 'password')
    with patch.object(memory.opener, 'open', side_effect=URLError(ssl.SSLError('bad'))):
        with pytest.raises(MemoryServiceError, match='TLS failure'):
            memory._request('/api/v1/auth/login', login=True)
    with patch.object(memory.opener, 'open', side_effect=URLError(ConnectionRefusedError('down'))):
        with pytest.raises(MemoryConnectionError, match='dataset lookup'):
            memory._request('/api/v1/datasets', login=True)


def test_session_worker_network_pause_and_turn_trim():
    from popot_agents.network import NetworkSetupUnavailable
    from popot_agents.worker import session_worker

    handler = session_worker._SessionHandler.__new__(session_worker._SessionHandler)
    handler.rfile = io.BytesIO()
    handler.wfile = io.BytesIO()
    handler.session = SimpleNamespace(last_reply=None)
    with patch.object(session_worker, '_read_payload', return_value={'action': 'message'}), \
         patch.object(handler, '_dispatch', side_effect=NetworkSetupUnavailable('offline')):
        handler.handle()
    assert json.loads(handler.wfile.getvalue()) == {'network_setup_pause': 'offline'}

    class Conversation:
        def __init__(self):
            self.messages = [{'role': 'user'}, {'role': 'assistant'},
                             {'role': 'user'}, {'role': 'assistant'}]

        def ask(self, message, **options):
            return 'waiting'

    conversation = Conversation()
    session = SimpleNamespace(role_config={}, base_instructions='', conversation=conversation,
                              harness_state={'outcome': {'reason': 'waiting_for_network',
                                                        'status': 'partial'},
                                             'intervention_ids': []},
                              http_mode=True, last_reply=None)
    handler = session_worker._SessionHandler.__new__(session_worker._SessionHandler)
    handler.session = session
    handler.wfile = io.BytesIO()
    with patch.object(session_worker, '_prepare_bundle', return_value=None):
        result = handler._message({'action': 'message', 'message': 'go',
                                   'result_details': True}, {})
    assert result['outcome']['reason'] == 'waiting_for_network'
    assert conversation.messages == [{'role': 'user'}, {'role': 'assistant'}]


def test_turn_request_initialize_coordinator_budget_and_dependency_results(monkeypatch):
    from popot_agents.worker import turn_request

    session = SimpleNamespace(
        role_config={'_disable_delegation': False, '_workflow_coordinator': True,
                     'instructions': 'Base'},
        allowed=set(), extra_tools={},
        run_context={'can_delegate': True, 'budget': {'limit': 10},
                     'dependency_results': {'child': 'result'},
                     'verification_owner': None, 'session_id': 'session'},
        memory_warnings=[], resuming=False, messages=[], state={},
        mcp_servers=set(), reviewer=False, review_progress=None,
        assessment_stage=False, repairing_checkpoint=False,
        deadline=time.monotonic() + 100, schemas=[], final_reserve=0,
        memory=SimpleNamespace(context=lambda seconds: '', dataset=None),
    )
    monkeypatch.setattr(turn_request, 'delegation_instructions', lambda config, tools: 'Delegation.')
    turn_request.initialize(session)
    contents = [message.get('content', '') for message in session.messages]
    assert any('Delegation.' == content for content in contents)
    assert any('Server-delivered dependency results' in content for content in contents)
    assert session.result_contract


def test_work_evidence_readiness_detail_and_retention_limit():
    from popot_agents.work_evidence import MAX_RECEIPTS, _readiness_detail, retain_evidence

    value = 'failure details ' * 30
    assert _readiness_detail('ci', {'state': 'failed', 'value': value}) == value[:120]
    old = [{'callId': str(i), 'observedAt': '2026-01-01T00:00:00Z',
            'kind': 'revision', 'runId': 'run'} for i in range(MAX_RECEIPTS)]
    new = {'callId': 'latest', 'observedAt': '2026-01-02T00:00:00Z',
           'kind': 'revision', 'runId': 'run'}
    kept = retain_evidence(old, new)
    assert len(kept) == MAX_RECEIPTS
    assert kept[-1] == new
