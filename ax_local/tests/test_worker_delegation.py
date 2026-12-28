import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from ax_local.worker.delegation import make_tools
from popot_agents.worker.pi_session import run_session
from popot_agents.runtime_config import RUNTIME


class WorkerDelegationTests(unittest.TestCase):
    def test_tool_catalog_includes_capabilities_only_for_allowed_roles(self):
        tools = make_tools({'AX_DELEGATION_URL': 'http://unused', 'AX_DELEGATION_TOKEN': 'fixture',
            'AX_DELEGATION_ROLES': '["backend_engineer"]',
            'AX_DELEGATION_CAPABILITIES': json.dumps({
                'backend_engineer': {'tools': ['bash', 'git_clone'], 'shell': True,
                    'mcp_tools': {'github': ['pull_request_read']}},
                'forbidden': {'tools': ['forbidden_tool']}})})
        description = tools['delegate_task']['schema']['function']['description']
        for text in ('Configured capabilities', 'git_clone', 'pull_request_read', 'shell'):
            self.assertIn(text, description)
        self.assertIn('belong to the selected child role', description)
        self.assertIn('do not grant you these tools', description)
        self.assertNotIn('forbidden_tool', description)

    def test_placeholder_child_id_is_rejected_with_precise_correction_before_submission(self):
        from popot_agents.tools import ToolInputError
        tools = make_tools({'AX_DELEGATION_URL': 'http://api:8005', 'AX_DELEGATION_TOKEN': 'cap',
                            'AX_DELEGATION_ROLES': '["backend_engineer"]'})
        for session_id in ('None', 'null', '', None, 123):
            with self.subTest(session_id=session_id), \
                 patch('httpx.AsyncHTTPTransport.handle_async_request') as submit:
                with self.assertRaises(ToolInputError) as failure:
                    tools['delegate_task']['call']({'role': 'backend_engineer', 'task': 'Inspect repository',
                        'session_id': session_id}, timeout_seconds=5, call_id='invalid-session')
                self.assertIn('Omit session_id', str(failure.exception))
                submit.assert_not_called()

    def test_repository_path_schema_matches_sender_authority_and_recipients(self):
        for config, roles, probe, visible in (
            ({'tools': ['read_file'], 'permissions': {'shell': False}}, ['qa_engineer'], None, False),
            ({'tools': ['bash'], 'permissions': {'shell': False}}, ['qa_engineer'], None, False),
            ({'tools': ['bash'], 'permissions': {'shell': True, 'workspace': 'temporary'}}, ['qa_engineer'], None, False),
            ({'tools': [], 'permissions': {'shell': True}}, ['qa_engineer'], None, False),
            ({'tools': ['bash'], 'permissions': {'shell': True}}, ['backend_engineer'], None, False),
            ({'tools': ['bash'], 'permissions': {'shell': True}}, ['qa_engineer'], {}, False),
            ({'tools': ['bash'], 'permissions': {'shell': True}}, ['qa_engineer'], None, True),
            ({'tools': ['bash'], 'permissions': {'shell': True}}, ['code_reviewer', 'backend_engineer'], None, True),
        ):
            with self.subTest(config=config, roles=roles, probe=probe):
                tools = make_tools({'AX_DELEGATION_URL': 'http://api:8005', 'AX_DELEGATION_TOKEN': 'cap',
                    'AX_DELEGATION_ROLES': json.dumps(roles), 'HARNESS_ROLE_JSON': json.dumps(config)}, probe=probe)
                schema = tools['delegate_task']['schema']['function']
                self.assertEqual('repository_path' in schema['parameters']['properties'], visible)
                self.assertEqual(schema['parameters']['properties']['role']['enum'], roles)
                if not visible:
                    self.assertIn('repository URL', schema['description'])

    def test_invalid_handoff_can_be_corrected_without_export_or_duplicate_submission(self):
        config = {'tools': ['read_file'], 'permissions': {'shell': False}}
        environment = {'AX_DELEGATION_URL': 'http://api:8005', 'AX_DELEGATION_TOKEN': 'cap',
            'AX_DELEGATION_ROLES': '["project_operator"]', 'HARNESS_ROLE_JSON': json.dumps(config),
            'HARNESS_BASE_URL': 'http://model/v1', 'HARNESS_MODEL': 'test'}
        tools = make_tools(environment)
        task = {'role': 'project_operator', 'task': 'Inspect https://github.com/example/repo at main'}
        response = httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': {'task': {
            'id': 'c' * 16, 'status': {'state': 'TASK_STATE_COMPLETED'},
            'metadata': {'outcome': {'status': 'completed', 'evidence': ['inspection receipt'],
                'remaining_work': [], 'errors': []}},
            'artifacts': [{'artifactId': 'answer', 'parts': [{'text': 'Inspected'}]}]}}})
        with patch.dict(os.environ, environment), \
             patch('popot_agents.tools._file_action') as capture, \
             patch('httpx.AsyncHTTPTransport.handle_async_request', return_value=response) as submit:
            with self.assertRaises(ValueError) as failure:
                tools['delegate_task']['call']({**task, 'repository_path': '/workspace'},
                    timeout_seconds=5, call_id='bad')
            self.assertIn('Omit repository_path', str(failure.exception))
            capture.assert_not_called()
            submit.assert_not_called()
            result = json.loads(tools['delegate_task']['call'](task, timeout_seconds=5, call_id='corrected'))
        self.assertEqual(result['outcome']['status'], 'completed')
        capture.assert_not_called()
        submit.assert_called_once()

    def test_repository_handoff_is_native_metadata_and_requires_shell_authority(self):
        payload = {'revision': 'a' * 40, 'sha256': 'b' * 64, 'content': 'native-bytes'}
        tools = make_tools({'AX_DELEGATION_URL': 'http://api:8005', 'AX_DELEGATION_TOKEN': 'cap',
                            'AX_DELEGATION_ROLES': '["qa_engineer"]'})
        sent = []

        async def accept(request):
            sent.append(json.loads(request.content)['params']['message'])
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': {'task': {
                'id': 'c' * 16, 'status': {'state': 'TASK_STATE_WORKING'}, 'metadata': {'durable': True}}}})

        with patch.dict(os.environ, {'HARNESS_ROLE_JSON': json.dumps({'tools': ['bash'], 'permissions': {'shell': True}})}), \
                patch('popot_agents.tools._file_action', return_value=json.dumps(payload)) as capture, \
                patch('httpx.AsyncHTTPTransport.handle_async_request', side_effect=accept):
            result = json.loads(tools['delegate_task']['call'](
                {'role': 'qa_engineer', 'task': 'verify', 'repository_path': '/workspace/repo'},
                timeout_seconds=5, call_id='native-handoff'))
        self.assertTrue(result.get('pending'))
        self.assertEqual(sent[0]['metadata']['repository_bundle'], payload)
        self.assertEqual(sent[0]['metadata']['revision'], payload['revision'])
        self.assertNotIn(payload['content'], sent[0]['parts'][0]['text'])
        capture.assert_called_once()
        with patch.dict(os.environ, {'HARNESS_ROLE_JSON': json.dumps({'tools': ['read_file']})}), \
                patch('popot_agents.tools._file_action') as capture:
            with self.assertRaises(ValueError):
                tools['delegate_task']['call'](
                    {'role': 'qa_engineer', 'task': 'verify', 'repository_path': '/workspace/repo'},
                    timeout_seconds=5, call_id='not-allowed')
        capture.assert_not_called()

    def test_network_recovery_retries_the_same_durable_submission(self):
        tools = make_tools({'AX_DELEGATION_URL': 'http://api:8005',
                            'AX_DELEGATION_TOKEN': 'test-capability',
                            'AX_DELEGATION_ROLES': '["backend_engineer"]'})
        message_ids = []

        async def reconnect(request):
            message_ids.append(json.loads(request.content)['params']['message']['messageId'])
            if len(message_ids) <= 3:
                raise httpx.ReadError('connection dropped after accepting the request', request=request)
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': {'task': {
                'id': 'c' * 16, 'contextId': 'parent', 'status': {'state': 'TASK_STATE_WORKING'},
                'metadata': {'durable': True}}}})

        with patch('httpx.AsyncHTTPTransport.handle_async_request', side_effect=reconnect), \
             patch('ax_local.worker.delegation.asyncio.sleep', new_callable=AsyncMock):
            result = json.loads(tools['delegate_task']['call'](
                {'role': 'backend_engineer', 'task': 'publish the fix'},
                timeout_seconds=5, call_id='same-submission'))
        self.assertTrue(result['pending'])
        self.assertEqual(result['sessionId'], 'c' * 16)
        self.assertEqual(len(message_ids), 4)
        self.assertEqual(len(set(message_ids)), 1)

    def test_network_recovery_stops_at_its_deadline(self):
        tools = make_tools({'AX_DELEGATION_URL': 'http://api:8005',
                            'AX_DELEGATION_TOKEN': 'test-capability',
                            'AX_DELEGATION_ROLES': '["backend_engineer"]'})
        started = time.monotonic()
        with patch('httpx.AsyncHTTPTransport.handle_async_request',
                   side_effect=httpx.ReadError('network unavailable')) as send:
            result = json.loads(tools['delegate_task']['call'](
                {'role': 'backend_engineer', 'task': 'publish'},
                timeout_seconds=.05, call_id='short-budget'))
        self.assertTrue(result['isError'])
        self.assertLess(time.monotonic() - started, 2)
        send.assert_called_once()

    def test_harness_delegation_is_isolated_from_existing_workspace_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            artifacts = Path(directory) / 'artifacts'
            artifacts.mkdir()
            existing = artifacts / 'existing-report.log'
            content = b'x' * 26000
            existing.write_bytes(content)
            result = subprocess.run([sys.executable, '-m', 'pytest',
                'ax_local/tests/test_worker_delegation.py::WorkerDelegationTests::'
                'test_harness_passes_child_answer_back_to_parent_model', '-q'],
                cwd=Path(__file__).resolve().parents[2],
                env=os.environ | {'TOOL_WORKSPACE_ROOT': directory},
                capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(existing.read_bytes(), content)

    def test_completed_child_preserves_attributed_observations(self):
        from a2a.types import a2a_pb2 as types
        from ax_local.worker.delegation import delegated_result
        observation = {'kind': 'revision', 'revision': 'a' * 40, 'sourceSessionId': 'b' * 16,
                       'revisionSource': 'pr_head', 'pullRequest': 46}
        task = types.Task(id='b' * 16, status=types.TaskStatus(state=types.TASK_STATE_COMPLETED),
            metadata={'observations': [observation], 'outcome': {'status': 'completed'}},
            artifacts=[types.Artifact(artifact_id='answer', parts=[types.Part(text='verified')])])
        self.assertEqual(delegated_result(task, 'qa_engineer', None).get('observations'), [observation])

    def test_durable_child_returns_pending_without_polling_or_canceling(self):
        tools=make_tools({'AX_DELEGATION_URL':'http://api:8005','AX_DELEGATION_TOKEN':'cap',
                          'AX_DELEGATION_ROLES':'["qa_engineer"]'})
        task={'id':'a'*16,'contextId':'parent','status':{'state':'TASK_STATE_WORKING'},
              'metadata':{'durable':True}}
        response=httpx.Response(200,json={'jsonrpc':'2.0','id':1,'result':{'task':task}})
        with patch('httpx.AsyncHTTPTransport.handle_async_request',return_value=response) as send:
            result=json.loads(tools['delegate_task']['call']({'role':'qa_engineer','task':'check'},
                              timeout_seconds=5,call_id='pending'))
        self.assertTrue(result['pending'])
        self.assertEqual(send.call_count,1)

    def test_continuation_sends_native_task_id_and_preserves_partial_outcome(self):
        session = '0123456789abcdef'
        tools = make_tools({'AX_DELEGATION_URL': 'http://api:8005',
                            'AX_DELEGATION_TOKEN': 'test-capability',
                            'AX_DELEGATION_ROLES': '["code_reviewer"]'})
        task = {'id': session, 'contextId': 'parent', 'status': {'state': 'TASK_STATE_COMPLETED'},
                'metadata': {'outcome': {'status': 'partial', 'reason': 'work_budget_exhausted'},
                             'resumable': True},
                'artifacts': [{'artifactId': 'answer', 'parts': [{'text': 'Remaining checks'}]}]}
        response = httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': {'task': task}})
        with patch('httpx.AsyncHTTPTransport.handle_async_request', return_value=response) as send:
            result = json.loads(tools['delegate_task']['call'](
                {'role': 'code_reviewer', 'session_id': session, 'task': 'Continue checks'},
                timeout_seconds=5, call_id='continue'))
        self.assertEqual(json.loads(send.call_args.args[0].content)['params']['message']['taskId'], session)
        self.assertEqual(result['outcome']['status'], 'partial')
        self.assertTrue(result['resumable'])
        self.assertEqual(result['answer'], 'Remaining checks')

    def test_tool_explains_each_allowed_specialist_and_handoff(self):
        tools = make_tools({"AX_DELEGATION_URL": "http://api:8005",
                            "AX_DELEGATION_TOKEN": "private-token",
                            "AX_DELEGATION_ROLES": '["code_reviewer"]',
                            "AX_DELEGATION_DESCRIPTIONS": json.dumps({
                                "code_reviewer": "Review code for bugs and regressions.",
                                "forbidden": "Hidden specialist."})})
        schema = tools["delegate_task"]["schema"]["function"]
        text = json.dumps(schema)
        self.assertIn("Review code for bugs and regressions", text)
        self.assertNotIn("Hidden specialist", text)
        self.assertNotIn("private-token", text)
        self.assertIn("diff", text)
        self.assertEqual(schema["parameters"]["properties"]["role"]["enum"], ["code_reviewer"])

    def test_failed_task_preserves_child_stage_and_safe_reason(self):
        tools = make_tools({"AX_DELEGATION_URL": "http://api:8005",
                            "AX_DELEGATION_TOKEN": "test-capability",
                            "AX_DELEGATION_ROLES": '["backend_engineer"]'})
        failure = {"stage": "worker_message", "code": "mcp_discovery_failed",
                   "error_type": "AgentRunError"}
        task = {"id": "0123456789abcdef", "contextId": "parent-context",
                "status": {"state": "TASK_STATE_FAILED",
                "message": {"messageId": "failure", "role": "ROLE_AGENT",
                            "parts": [{"text": "MCP server fetch failed during discovery"}]}},
                "metadata": {"failure": failure}}
        response = httpx.Response(200, json={"jsonrpc": "2.0", "id": 1,
                                             "result": {"task": task}})
        with patch("httpx.AsyncHTTPTransport.handle_async_request", return_value=response) as send:
            result = json.loads(tools["delegate_task"]["call"](
                {"role": "backend_engineer", "task": "delegate onward"},
                timeout_seconds=5, call_id="call-1"))
        self.assertEqual(result["sessionId"], "0123456789abcdef")
        self.assertEqual(result["role"], "backend_engineer")
        self.assertEqual(result["error"], "MCP server fetch failed during discovery")
        self.assertEqual(result["failure"], failure)
        self.assertTrue(result['isError'])
        metadata = json.loads(send.call_args.args[0].content)['params']['message']['metadata']
        self.assertGreater(metadata.get('timeout_seconds', 0), 0)
        self.assertLessEqual(metadata['timeout_seconds'], 5)

    def test_empty_or_truncated_completed_task_is_reported_as_incomplete(self):
        tools = make_tools({'AX_DELEGATION_URL': 'http://api:8005',
                            'AX_DELEGATION_TOKEN': 'test-capability',
                            'AX_DELEGATION_ROLES': '["code_reviewer"]'})
        for answer, limit in [('', 24000), ('long review', 4)]:
            with self.subTest(answer=answer):
                task = {'id': '0123456789abcdef', 'contextId': 'parent-context',
                        'status': {'state': 'TASK_STATE_COMPLETED'},
                        'artifacts': [{'artifactId': 'review', 'parts': [{'text': answer}]}]}
                response = httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1,
                                                     'result': {'task': task}})
                with patch('httpx.AsyncHTTPTransport.handle_async_request', return_value=response), \
                     patch.dict(RUNTIME['limits'], {'tool_output_chars': limit}):
                    result = json.loads(tools['delegate_task']['call'](
                        {'role': 'code_reviewer', 'task': 'review'},
                        timeout_seconds=5, call_id='review-call'))
                self.assertTrue(result['isError'])
                self.assertIn('error', result)
                self.assertEqual(result['sessionId'], '0123456789abcdef')

    def test_sdk_rejects_incomplete_task_response_without_claiming_success(self):
        tools = make_tools({"AX_DELEGATION_URL": "http://api:8005",
                            "AX_DELEGATION_TOKEN": "test-capability",
                            "AX_DELEGATION_ROLES": '["qa_engineer"]'})
        response = httpx.Response(200, json={"jsonrpc": "2.0", "id": 1,
                                             "result": {"task": {"status": {"state": "TASK_STATE_COMPLETED"}}}})
        with patch("httpx.AsyncHTTPTransport.handle_async_request", return_value=response):
            result = json.loads(tools["delegate_task"]["call"](
                {"role": "qa_engineer", "task": "check"}, timeout_seconds=2, call_id="invalid"))
        self.assertIn("error", result)
        self.assertTrue(result['isError'])
        self.assertNotIn("answer", result)
        self.assertNotIn("test-capability", json.dumps(result))

    def test_response_size_limit_applies_before_sdk_json_parsing(self):
        tools = make_tools({"AX_DELEGATION_URL": "http://api:8005",
                            "AX_DELEGATION_TOKEN": "test-capability",
                            "AX_DELEGATION_ROLES": '["qa_engineer"]'})
        response = httpx.Response(200, content=b"x" * 4200)
        with patch("httpx.AsyncHTTPTransport.handle_async_request", return_value=response), \
             patch.dict(RUNTIME["limits"], {"history_bytes": 16}):
            result = json.loads(tools["delegate_task"]["call"](
                {"role": "qa_engineer", "task": "check"}, timeout_seconds=2, call_id="large"))
        self.assertIn("resource limit", result["error"])
        self.assertTrue(response.is_closed)

    def test_only_ax_workers_with_allowed_roles_get_delegation_tool(self):
        self.assertEqual(make_tools({}), {})
        tools = make_tools({"AX_DELEGATION_URL": "http://api:8005",
                            "AX_DELEGATION_TOKEN": "test-capability",
                            "AX_DELEGATION_ROLES": '["qa_engineer"]'})
        schema = tools["delegate_task"]["schema"]["function"]["parameters"]
        self.assertEqual(schema["properties"]["role"]["enum"], ["qa_engineer"])
        self.assertEqual(schema["required"], ["role", "task"])

    def test_harness_passes_child_answer_back_to_parent_model(self):
        schemas = {"delegate_task": {"schema": {"type": "function", "function": {
            "name": "delegate_task", "parameters": {"type": "object", 'properties': {
                'role': {'type': 'string', 'enum': ['qa_engineer']}}}}},
            "call": Mock(return_value=json.dumps({'sessionId': '0123456789abcdef',
                'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                'answer': 'tested', 'truncated': False}))}}
        answers = [
            {"content": None, "tool_calls": [{"id": "call-1", "type": "function",
                "function": {"name": "delegate_task",
                             "arguments": '{"role":"qa_engineer","task":"test"}'}}]},
            {"content": "final answer"},
        ]
        requests = []
        def urlopen(call, **_kwargs):
            requests.append(json.loads(call.data))
            return io.BytesIO(json.dumps({"choices": [{"message": answers.pop(0)}]}).encode())
        with patch.dict(os.environ, {"HARNESS_BASE_URL": "http://model/v1", "HARNESS_MODEL": "test"}), \
             patch("popot_agents.worker.model_transport.request.urlopen", side_effect=urlopen):
            result = run_session("do work", {}, extra_tools=schemas)
        self.assertEqual(result, "final answer")
        self.assertEqual(json.loads(requests[1]["messages"][-1]["content"])['answer'], 'tested')
        self.assertRegex(schemas["delegate_task"]["call"].call_args.kwargs["call_id"],
                         r"^[0-9a-f]{32}:call-1$")


if __name__ == "__main__":
    unittest.main()
