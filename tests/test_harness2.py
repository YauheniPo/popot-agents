import io
import importlib.util
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from contextlib import nullcontext

from popot_agents.orchestrator.main import load_agents, load_roles
from popot_agents.worker.pi_session import run_session


class Harness2RoleTests(unittest.TestCase):
    def test_role_opt_in_is_validated_and_disabled_by_default(self):
        profile = type('Profile', (), {'session_mode': 'http'})()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'roles.json'
            role = {'agent': 'test', 'instructions': 'Review evidence.', 'tools': []}
            for setting in ({'enabled': True}, {'enabled': False},
                            {'enabled': True, 'timeout_seconds': 180},
                            {'enabled': True, 'mode': 'execution', 'timeout_seconds': 600}):
                role['harness2'] = setting
                path.write_text(json.dumps({'reviewer': role}))
                self.assertEqual(load_roles(path, {'test': profile})['reviewer']['harness2'], setting)
            for setting in (True, {}, {'enabled': 'yes'}, {'enabled': True, 'timeout_seconds': 0},
                            {'enabled': True, 'timeout_seconds': True}, {'enabled': True, 'unknown': 1},
                            {'enabled': True, 'mode': 'invalid'}, {'enabled': True, 'timeout_seconds': 901}):
                with self.subTest(setting=setting):
                    role['harness2'] = setting
                    path.write_text(json.dumps({'reviewer': role}))
                    with self.assertRaisesRegex(ValueError, 'harness2'):
                        load_roles(path, {'test': profile})
            profile.session_mode = 'cli'
            role['harness2'] = {'enabled': True}
            path.write_text(json.dumps({'reviewer': role}))
            with self.assertRaisesRegex(ValueError, 'HTTP'):
                load_roles(path, {'test': profile})

    def test_every_project_role_has_a_bounded_refinement_mode(self):
        config = Path(__file__).resolve().parents[1] / 'config'
        roles = load_roles(config / 'roles', load_agents(config / 'agents.json'))
        planning = {'chat', 'cron_demo', 'planner', 'project_operator', 'tech_lead'}
        self.assertEqual({name for name, role in roles.items()
                          if role.get('harness2', {}).get('mode') == 'planning'}, planning)
        for name, role in roles.items():
            with self.subTest(role=name):
                settings = role['harness2']
                self.assertTrue(settings['enabled'])
                if name in planning:
                    self.assertEqual(settings['timeout_seconds'], 180)
                else:
                    self.assertEqual(settings['mode'], 'execution')
                    self.assertEqual(settings['timeout_seconds'], 300 if name == 'analyst' else 600)

    def test_planning_sees_the_current_recipient_enum_without_copying_tool_credentials(self):
        from ax_local.worker.delegation import make_tools
        from popot_agents.worker.pi_session import _refined_role_config

        role = {'name': 'coordinator', 'instructions': 'Check evidence.', 'allowed_roles': ['stale'],
                'harness2': {'enabled': True}}
        tools = make_tools({'AX_DELEGATION_URL': 'http://fake', 'AX_DELEGATION_TOKEN': 'private-delegation',
                            'AX_DELEGATION_ROLES': '["reviewer","engineer"]'})
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
                'HARNESS_SOCKET_PATH': work + '/chat.sock', 'HARNESS_MODEL': 'solver',
                'HARNESS_BASE_URL': 'http://model.test/v1', 'HARNESS2_IMPROVER_MODEL': 'ax-free',
                'HARNESS2_PROXY_TOKEN': 'test'}, clear=True), \
                patch('popot_agents.worker.harness2.subprocess.run', return_value=subprocess.CompletedProcess(
                    [], 0, '{"prompt": ""}', '')) as child:
            for enabled in (True, False):
                result = _refined_role_config(role, [], tools, time.monotonic() + 40, None, {'can_delegate': enabled})
                payload = json.loads(child.call_args.kwargs['input'])
                self.assertNotIn('private-delegation', child.call_args.kwargs['input'])
                self.assertEqual(result['instructions'], 'Check evidence.')
                if enabled:
                    contract = json.loads(payload['instructions'].splitlines()[-1])
                    self.assertEqual(contract['current_role'], 'coordinator')
                    self.assertEqual(contract['delegate_task.role.enum'], ['reviewer', 'engineer'])
                else:
                    self.assertNotIn('delegate_task', payload['tools'])
                    self.assertEqual(payload['instructions'], 'Check evidence.')

    def test_direct_work_uses_planning_without_creating_probe_workers(self):
        from popot_agents.worker.harness2 import refine_role
        role = {'name': 'engineer', 'instructions': 'Verify the change.', '_disable_delegation': True,
                'harness2': {'enabled': True, 'mode': 'execution', 'timeout_seconds': 600}}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                'HARNESS_SOCKET_PATH': directory + '/chat.sock', 'HARNESS_MODEL': 'solver',
                'HARNESS_BASE_URL': 'http://model.test/v1', 'HARNESS2_IMPROVER_MODEL': 'ax-free',
                'HARNESS2_PROXY_TOKEN': 'test'}, clear=True), \
             patch('popot_agents.worker.harness2.subprocess.run', return_value=subprocess.CompletedProcess(
                 [], 0, json.dumps({'prompt': 'Inspect the existing evidence.'}), '')) as child:
            updated = refine_role([{'role': 'user', 'content': 'Check the diff'}], role,
                                  deadline=time.monotonic() + 40, tool_names=[])
            child.assert_called_once()
            payload = json.loads(child.call_args.kwargs['input'])
            self.assertNotIn('probe', payload)
            self.assertLessEqual(payload['budget_seconds'], 20)
            self.assertIn('Inspect the existing evidence.', updated['instructions'])
            self.assertTrue(updated['_disable_delegation'])
            self.assertEqual(role['harness2']['mode'], 'execution')

    def test_worker_applies_addendum_once_and_preserves_original_configuration(self):
        from popot_agents.worker.harness2 import refine_role
        from popot_agents.progress import observe_progress
        events = []
        role = {'name': 'reviewer', 'instructions': 'Keep the original policy.',
                'tools': [], 'harness2': {'enabled': True, 'timeout_seconds': 5}}
        environment = {'HARNESS_BASE_URL': 'http://model.test/v1', 'HARNESS_MODEL': 'ax-ollama',
                       'HARNESS2_IMPROVER_MODEL': 'ax-free',
                       'HARNESS2_PROXY_TOKEN': 'opaque-improver-token'}
        with tempfile.TemporaryDirectory() as directory, observe_progress(events.append), \
             patch.dict(os.environ, {**environment, 'HARNESS_SOCKET_PATH': directory + '/chat.sock'}, clear=True), \
             patch('popot_agents.worker.harness2.subprocess.run', return_value=subprocess.CompletedProcess(
                 [], 0, json.dumps({'prompt': 'Check the full source before reporting a defect.',
                                    'model': 'resolved-improver',
                                    'experience': {'lesson': 'Verify surrounding code.'}}), '')) as child:
            updated = refine_role([{'role': 'user', 'content': 'Review this change'}], role,
                                  deadline=time.monotonic() + 20, tool_names=[])
            self.assertIn(role['instructions'], updated['instructions'])
            self.assertEqual([json.loads(message)['model'] for message in events], ['ax-free', 'resolved-improver'])
            self.assertIn('Check the full source', updated['instructions'])
            self.assertEqual(role['instructions'], 'Keep the original policy.')
            child.assert_called_once()
            self.assertLessEqual(child.call_args.kwargs['timeout'], 5)
            self.assertNotIn('GITHUB_PERSONAL_ACCESS_TOKEN', child.call_args.kwargs['env'])
            self.assertEqual(list((Path(directory) / 'harness2').iterdir()),
                             [Path(directory) / 'harness2/reviewer'])
            self.assertEqual(list(Path(directory).glob('.harness2-*')), [])

    def test_recall_skips_empty_lessons_and_uses_the_next_verified_hit(self):
        from popot_agents.worker.harness2 import lesson_dataset, recall_lesson

        memory = Mock(enabled=True, dataset='project', task='Review pagination', role='reviewer')
        record = {'project': lesson_dataset(memory.dataset), 'agent_role': memory.role,
                  'fingerprint': 'd' * 64, 'task_status': 'completed', 'revision': 'a' * 40,
                  'outputSha256': 'b' * 64, 'cue': 'Pagination'}
        memory.client.recall.return_value = {'hits': [
            {'raw': {'external_metadata': {'popot_memory': {'record': {**record, 'lesson': lesson}}}}}
            for lesson in ('', 'Check the last page.')]}
        self.assertEqual(recall_lesson(memory, record['fingerprint']),
                         {'cue': 'Pagination', 'lesson': 'Check the last page.'})

    def test_recall_charges_planning_budget_and_preserves_prior_lesson_without_memory(self):
        from popot_agents.worker.harness2 import _recall_experience

        payload = {'budget_seconds': 10, 'experience': {'lesson': 'Verify inputs.'}}
        role = {'mcpServers': {'cognee': {'tools': ['recall']}}}
        with patch('popot_agents.worker.harness2.time.monotonic', return_value=103):
            _recall_experience(payload, role, None, 'scope', 100)
        self.assertEqual(payload['budget_seconds'], 7)
        self.assertEqual(payload['experience'], {'lesson': 'Verify inputs.'})

        with patch('popot_agents.worker.harness2.time.monotonic', return_value=110):
            with self.assertRaisesRegex(TimeoutError, 'after recall'):
                _recall_experience(payload, role, None, 'scope', 103)

    def test_timeout_or_invalid_candidate_keeps_original_role(self):
        from popot_agents.worker.harness2 import refine_role
        role = {'name': 'qa_engineer', 'instructions': 'Derive test scenarios.',
                'tools': [], 'harness2': {'enabled': True}}
        for outcome in (subprocess.TimeoutExpired('harness2', 1),
                        subprocess.CompletedProcess([], 0, '{invalid', ''),
                        subprocess.CompletedProcess([], 0, json.dumps({'prompt': 'x' * 1601}), '')):
            with self.subTest(outcome=type(outcome).__name__), tempfile.TemporaryDirectory() as directory, \
                 patch.dict(os.environ, {'HARNESS_SOCKET_PATH': directory + '/chat.sock',
                    'HARNESS_MODEL': 'ax-free', 'HARNESS_BASE_URL': 'http://proxy.test/v1',
                    'HARNESS2_IMPROVER_MODEL': 'ax-free', 'HARNESS2_PROXY_TOKEN': 'token'}), \
                 patch('popot_agents.worker.harness2.subprocess.run',
                       **({'side_effect': outcome} if isinstance(outcome, Exception) else {'return_value': outcome})):
                self.assertEqual(refine_role([], role, deadline=time.monotonic() + 5,
                                            tool_names=[]), role)
                self.assertEqual(list(Path(directory).glob('.harness2-*')), [])

    def test_unselected_role_never_starts_optimizer(self):
        from popot_agents.worker.harness2 import refine_role
        with patch('popot_agents.worker.harness2.subprocess.run') as child:
            role = {'name': 'chat', 'instructions': 'Answer briefly.'}
            self.assertEqual(refine_role([], role, deadline=time.monotonic() + 10, tool_names=[]), role)
            child.assert_not_called()

    def test_paid_improver_requires_the_explicit_cloud_profile_and_separate_proxy_token(self):
        from popot_agents.worker.harness2 import refine_role
        role = {'name': 'chat', 'instructions': 'Answer briefly.', 'harness2': {'enabled': True}}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                'HARNESS_SOCKET_PATH': directory + '/chat.sock', 'HARNESS_MODEL': 'solver',
                'HARNESS_API_KEY_ENV': 'AX_PROXY_TOKEN', 'AX_PROXY_TOKEN': 'solver-token',
                'HARNESS_BASE_URL': 'http://model.test/v1', 'HARNESS2_IMPROVER_MODEL': 'example-cloud',
                'HARNESS2_PROXY_TOKEN': 'improver-token'}, clear=True), \
             patch('popot_agents.worker.harness2.subprocess.run', return_value=subprocess.CompletedProcess(
                 [], 0, json.dumps({'prompt': 'Verify the answer.'}), '')) as child:
            deadline = time.monotonic() + 20
            self.assertIs(refine_role([], role, deadline=deadline, tool_names=[]), role)
            child.assert_not_called()
            os.environ['HARNESS2_IMPROVER_PROFILE'] = 'ollama_cloud'
            updated = refine_role([], role, deadline=deadline, tool_names=[])
            self.assertIn('Verify the answer.', updated['instructions'])
            child.assert_called_once()
            payload = json.loads(child.call_args.kwargs['input'])
            self.assertEqual((payload['improver_provider'], payload['improver_model'], payload['improver_key']),
                             ('ollama_cloud', 'example-cloud', 'improver-token'))
            self.assertEqual(payload['key'], 'solver-token')

    def test_execution_mode_preserves_oversized_input_by_skipping_probes(self):
        from popot_agents.worker.harness2 import refine_role
        role = {'name': 'analyst', 'instructions': 'Analyze.',
                'harness2': {'enabled': True, 'mode': 'execution'}}
        with patch.dict(os.environ, {'HARNESS_MODEL': 'ax-free',
                'HARNESS_BASE_URL': 'http://proxy.test/v1',
                'HARNESS2_IMPROVER_MODEL': 'ax-free', 'HARNESS2_PROXY_TOKEN': 'test'}), \
             patch('popot_agents.worker.harness2.subprocess.run') as child:
            self.assertEqual(refine_role([{'role':'user', 'content':'x' * 30001}], role,
                deadline=time.monotonic() + 30, tool_names=[]), role)
            child.assert_not_called()

    def test_planning_state_is_scoped_to_role_and_reused_only_for_same_instructions(self):
        from popot_agents.worker.harness2 import refine_role
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                'HARNESS_BASE_URL': 'http://proxy.test/v1', 'HARNESS_MODEL': 'ax-free',
                'HARNESS_SOCKET_PATH': directory + '/chat.sock',
                'HARNESS2_IMPROVER_MODEL': 'ax-free', 'HARNESS2_PROXY_TOKEN': 'token'}), \
             patch('popot_agents.worker.harness2.subprocess.run', return_value=subprocess.CompletedProcess(
                 [], 0, json.dumps({'prompt': '', 'experience': {'lesson': 'Check relevant sources.'}}), '')) as child:
            role = {'name': 'reviewer', 'instructions': 'Review.', 'harness2': {'enabled': True}}
            refine_role([], role, deadline=time.monotonic() + 10, tool_names=[])
            refine_role([], role, deadline=time.monotonic() + 10, tool_names=[])
            self.assertIn('lesson', json.loads(child.call_args.kwargs['input'])['experience'])
            refine_role([], {**role, 'name': 'qa_engineer'}, deadline=time.monotonic() + 10, tool_names=[])
            self.assertEqual(json.loads(child.call_args.kwargs['input'])['experience'], {})
            refine_role([], {**role, 'instructions': 'New policy.'}, deadline=time.monotonic() + 10, tool_names=[])
            self.assertEqual(json.loads(child.call_args.kwargs['input'])['experience'], {})

    def test_deadline_terminates_real_child_and_cleans_temporary_directory(self):
        from popot_agents.worker.harness2 import refine_role
        import sys
        actual_run = subprocess.run
        directories = []

        def delayed_child(_args, **kwargs):
            directories.append(json.loads(kwargs['input'])['directory'])
            return actual_run([sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs)

        role = {'name': 'reviewer', 'instructions': 'Review.',
                'harness2': {'enabled': True, 'timeout_seconds': 1}}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                'HARNESS_BASE_URL': 'http://proxy.test/v1', 'HARNESS_MODEL': 'ax-free',
                'HARNESS_SOCKET_PATH': directory + '/chat.sock',
                'HARNESS2_IMPROVER_MODEL': 'ax-free', 'HARNESS2_PROXY_TOKEN': 'token'}), \
             patch('popot_agents.worker.harness2.subprocess.run', side_effect=delayed_child):
            started = time.monotonic()
            self.assertEqual(refine_role([], role, deadline=started + 20, tool_names=[]), role)
            self.assertLess(time.monotonic() - started, 5)
            self.assertTrue(directories)
            self.assertTrue(all(not Path(path).exists() for path in directories))

    def test_http_task_uses_selected_prompt_and_executes_only_once(self):
        role = {'name': 'reviewer', 'instructions': 'Original.', 'tools': [],
                'harness2': {'enabled': True}}
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://proxy.test/v1',
                                    'HARNESS_MODEL': 'ax-free', 'HARNESS_API_KEY_ENV': ''}), \
             patch('popot_agents.worker.harness2.refine_role',
                   return_value={**role, 'instructions': 'Original. Check source.'}) as refine, \
             patch('urllib.request.urlopen', return_value=io.BytesIO(
                 b'{"choices":[{"message":{"content":"review result"}}]}')) as upstream:
            self.assertEqual(run_session('review', role), 'review result')
        refine.assert_called_once()
        upstream.assert_called_once()
        body = json.loads(upstream.call_args.args[0].data)
        self.assertIn('Check source.', body['messages'][0]['content'])


class PlanningClientTests(unittest.TestCase):
    def test_only_exact_copies_of_the_same_trial_are_referenced(self):
        from popot_agents.worker.harness2 import _planning_evidence

        text = 'Verified by the original tool receipt. ' * 4
        different = text + 'Correction: the last check failed.'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, value in [('deliverables/a/answer.md.txt', text), ('rollouts/a.md', text),
                                ('rollouts/b.md', text), ('pool/a/rollout.md', different),
                                ('candidates/A.md', text), ('candidates/B.md', text)]:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(value)
            evidence = _planning_evidence(root)
        self.assertIn('## rollouts/a.md\nIdentical to deliverables/a/answer.md.txt above.', evidence)
        self.assertIn('## pool/a/rollout.md\n' + different, evidence)
        for name in ('rollouts/b.md', 'candidates/A.md', 'candidates/B.md'):
            self.assertIn(f'## {name}\n{text}', evidence)

    def setUp(self):
        from popot_agents.worker.harness2 import PlanningClient
        self.client = PlanningClient({
            'base_url': 'http://model.test/v1', 'budget_seconds': 30,
            'model': 'worker-model', 'improver_model': 'ax-free',
            'key': None, 'improver_key': 'planning-token',
            'parameters': {}, 'improver_parameters': {},
        })

    def test_reasoning_proposals_and_selection_can_finish_within_the_profile_limit(self):
        requests = []

        def respond(req, **kwargs):
            body = json.loads(req.data)
            requests.append(body)
            reason = 'tool_calls' if 'tools' in body else 'stop'
            message = ({'tool_calls': [{'function': {'name': 'propose_prompt'}}]} if 'tools' in body
                       else {'content': 'selection'})
            if body['max_tokens'] < 5000:
                reason = 'length'
            return io.BytesIO(json.dumps({'choices': [{'finish_reason': reason, 'message': message}]}).encode())

        params = {'reasoning_effort': 'max', 'max_tokens': 65536}
        self.client.payload['improver_parameters'] = params
        with patch('urllib.request.urlopen', side_effect=respond):
            result = self.client([], improver=True, proposal=True)
            self.assertEqual(result['tool_calls'][0]['function']['name'], 'propose_prompt')
            self.assertEqual(self.client([], improver=True), {'content': 'selection'})
            self.client.payload['improver_parameters'] = {**params, 'max_tokens': 1500}
            with self.assertRaisesRegex(ValueError, 'truncated'):
                self.client([], improver=True, proposal=True)
        self.assertEqual([body['max_tokens'] for body in requests], [8192, 8192, 1500])
        self.assertEqual(requests[0]['reasoning_effort'], 'max')
        self.assertEqual(params['max_tokens'], 65536)

    def test_request_cap_and_expired_deadline_prevent_network_calls(self):
        answer = b'{"choices":[{"message":{"content":"plan"}}]}'
        with patch('urllib.request.urlopen', side_effect=lambda *a, **k: io.BytesIO(answer)) as upstream:
            for _ in range(10):
                self.assertEqual(self.client([]), {'content': 'plan'})
            with self.assertRaisesRegex(RuntimeError, 'budget exhausted'):
                self.client([])
            self.assertEqual(upstream.call_count, 10)
            self.client.count = 0
            self.client.deadline = time.monotonic() - 1
            with self.assertRaisesRegex(RuntimeError, 'budget exhausted'):
                self.client([])
            self.assertEqual(upstream.call_count, 10)

    def test_plans_have_room_for_reasoning_without_overriding_the_profile(self):
        answer = b'{"choices":[{"message":{"content":"plan"}}]}'
        with patch('urllib.request.urlopen', side_effect=lambda *a, **k: io.BytesIO(answer)) as upstream:
            self.client([])
            self.client.payload['parameters'] = {'max_tokens': 1000}
            self.client([])
        self.assertEqual([json.loads(c.args[0].data)['max_tokens'] for c in upstream.call_args_list], [2048, 1000])

    def test_only_ollama_deepseek_drafts_use_high_without_changing_the_solver_or_judge(self):
        answer = b'{"choices":[{"message":{"content":"plan"}}]}'
        params = {'max_tokens': 65536, 'reasoning_effort': 'max'}
        model = 'deepseek-v4.1-flash:1017'
        self.client.payload.update(model_provider='ollama_cloud', improver_provider='ollama_cloud',
                                   model=model, improver_model=model, parameters=params, improver_parameters=params)
        with patch('urllib.request.urlopen', side_effect=lambda *a, **k: io.BytesIO(answer)) as upstream:
            self.client([])
            self.client([], improver=True, proposal=True)
            self.client([], improver=True)
            self.client.payload['improver_provider'] = 'other'
            self.client([], improver=True, proposal=True)
            self.client.payload['model'] = 'other'
            self.client([])
            self.client.payload.update(model=model, parameters={'reasoning_effort': 'low'})
            self.client([])
        self.assertEqual([json.loads(c.args[0].data)['reasoning_effort'] for c in upstream.call_args_list],
                         ['high', 'high', 'max', 'max', 'max', 'low'])
        self.assertEqual(params, {'max_tokens': 65536, 'reasoning_effort': 'max'})

    def test_only_a_truncated_reasoning_response_gets_one_larger_request(self):
        short = b'{"choices":[{"finish_reason":"length","message":{"content":"partial"}}]}'
        complete = b'{"choices":[{"finish_reason":"stop","message":{"content":"complete"}}]}'
        params = {'reasoning_effort': 'max', 'max_tokens': 12000}
        self.client.payload.update(improver_parameters=params, cycle_id='cycle')
        with patch('urllib.request.urlopen', side_effect=map(io.BytesIO, [short, complete, short, short])) as upstream:
            self.assertEqual(self.client([], improver=True), {'content': 'complete'})
            self.client.payload['improver_parameters'] = {'reasoning_effort': 'high'}
            with self.assertRaisesRegex(ValueError, 'truncated'):
                self.client([], improver=True, proposal=True)
        requests = [c.args[0] for c in upstream.call_args_list]
        bodies = [json.loads(c.data) for c in requests]
        self.assertEqual([b['max_tokens'] for b in bodies], [8192, 12000, 8192, 16384])
        self.assertEqual(bodies[-1], {**bodies[-2], 'max_tokens': 16384})
        self.assertEqual(len({c.get_header('X-popot-request-id') for c in requests}), 4)
        self.assertEqual({c.get_header('X-popot-harness2-id') for c in requests}, {'cycle'})
        self.assertEqual(self.client.count, 4)
        self.assertEqual(params['max_tokens'], 12000)

    def test_no_larger_retry_without_time_or_request_capacity(self):
        self.client.payload['improver_parameters'] = {'reasoning_effort': 'high'}
        for used, duration in [(9, 1), (0, 15)]:
            clock = [0]
            def truncated(*args, **kwargs):
                clock[0] += duration
                return io.BytesIO(b'{"choices":[{"finish_reason":"length"}]}')

            self.client.count = used
            self.client.deadline = 25
            with self.subTest(used=used), patch('time.monotonic', side_effect=lambda: clock[0]), \
                    patch('urllib.request.urlopen', side_effect=truncated) as upstream:
                with self.assertRaisesRegex(ValueError, 'truncated'):
                    self.client([], improver=True)
                upstream.assert_called_once()

    def test_oversized_truncated_and_invalid_responses_are_rejected(self):
        for response, message in (
                (b'x' * 262145, 'too large'),
                (b'{"choices":[{"finish_reason":"length","message":{"content":"partial"}}]}', 'truncated'),
                (b'not-json', 'Expecting value')):
            with self.subTest(message=message), \
                 patch('urllib.request.urlopen', return_value=io.BytesIO(response)):
                with self.assertRaisesRegex(ValueError, message):
                    self.client([])

    def test_proposals_use_improver_capability_and_only_the_prompt_tool(self):
        self.client.payload['session_id'] = 'a' * 16
        answer = b'{"model":"resolved-improver","choices":[{"message":{"content":"plan"}}]}'
        with patch('urllib.request.urlopen', return_value=io.BytesIO(answer)) as upstream:
            self.client([{'role': 'user', 'content': 'Plan'}], improver=True, proposal=True)
        call = upstream.call_args.args[0]
        body = json.loads(call.data)
        self.assertEqual(call.get_header('Authorization'), 'Bearer planning-token')
        self.assertEqual(call.get_header('X-popot-session-id'), 'a' * 16)
        self.assertEqual(body['model'], 'ax-free')
        self.assertEqual(self.client.model.name, 'resolved-improver')
        self.assertEqual(body['max_tokens'], 2048)
        self.assertEqual([tool['function']['name'] for tool in body['tools']], ['propose_prompt'])
        self.assertEqual(body['tool_choice']['function']['name'], 'propose_prompt')
        self.assertGreater(upstream.call_args.kwargs['timeout'], 0)
        self.assertLessEqual(upstream.call_args.kwargs['timeout'], 30)


@unittest.skipUnless(importlib.util.find_spec('harness2'), 'Harness2 requires the Python 3.12 worker environment')
class Harness2NativeTests(unittest.TestCase):
    def test_plain_text_proposal_cannot_replace_the_prompt(self):
        from harness2.core.spec import ChannelSpec
        from popot_agents.worker.harness2 import planning_proposer

        chat = Mock(return_value={'content': 'Replace the prompt.'})
        proposer = planning_proposer({'instructions': 'Review.'}, chat, ChannelSpec('opencode', 'popot/model'), None)
        with tempfile.TemporaryDirectory() as work:
            reply = proposer.call('Review.', Path(work), 'attempt', harvest='context/harness')
            self.assertFalse(reply.ok)
            self.assertIn('Missing propose_prompt', reply.text)
            self.assertIsNone(reply.workspace)
            self.assertEqual(list(Path(work).iterdir()), [])

    def test_failed_plan_is_retried_once_and_not_replayed_for_the_same_prompt(self):
        from harness2.core.spec import ChannelSpec
        from popot_agents.worker.harness2 import planning_adapter

        with tempfile.TemporaryDirectory() as work:
            payload = {'directory': work, 'instructions': 'Check evidence.', 'tools': [], 'messages': []}
            chat = Mock(return_value={'content': ''})
            adapter = planning_adapter(payload, chat, None, ChannelSpec('opencode', 'popot/model'), [])
            base = adapter.base_harness()
            base.mkdir()
            (base / 'systemprompt.md').write_text('Check the input.')
            for run in ('first', 'repeat'):
                with self.assertRaisesRegex(ValueError, 'No complete planning answer'):
                    adapter.execute('task', base, run)
                self.assertEqual(chat.call_count, 2)

    def test_exhausted_proposal_is_not_returned_to_the_sdk_as_an_edit_to_repair(self):
        from harness2.core.proposer import ProposerError
        from harness2.core.spec import ChannelSpec
        from popot_agents.worker.harness2 import PlanningClient, planning_proposer

        payload = {'instructions': 'Check evidence.', 'base_url': 'http://model.test/v1', 'budget_seconds': 30,
                   'improver_model': 'model', 'improver_key': None, 'improver_parameters': {'reasoning_effort': 'max'}}
        client = PlanningClient(payload)
        proposer = planning_proposer(payload, client, ChannelSpec('opencode', 'popot/model'), None)
        partial = b'{"choices":[{"finish_reason":"length","message":{"content":"partial"}}]}'
        with tempfile.TemporaryDirectory() as work, \
                patch('urllib.request.urlopen', side_effect=lambda *a, **k: io.BytesIO(partial)):
            with self.assertRaisesRegex(ProposerError, 'truncated'):
                proposer.call('Review.', Path(work), 'attempt', harvest='context/harness')
            self.assertEqual(list(Path(work).iterdir()), [])
        self.assertEqual(client.count, 2)

    def test_independent_proposals_and_text_plans_overlap_within_the_same_budget(self):
        from popot_agents.worker.harness2 import PlanningClient

        original = PlanningClient.__call__
        proposals, plans = threading.Barrier(2), threading.Barrier(2)
        calls = []

        def observe(client, messages, *, improver=False, proposal=False):
            phase = 'proposal' if proposal else 'judge' if improver else 'plan'
            calls.append(phase)
            if phase == 'proposal' and calls.count(phase) <= 2:
                proposals.wait(timeout=3)
            if phase == 'plan' and calls.count(phase) in (2, 3):
                plans.wait(timeout=3)
            return original(client, messages, improver=improver, proposal=proposal)

        with patch.object(PlanningClient, '__call__', observe):
            self.run_cycle(in_process=True)
        self.assertEqual(calls, ['plan', 'proposal', 'proposal', 'plan', 'plan',
                                 'proposal', 'plan', 'judge'])

    def test_execution_mode_compares_actual_tool_results(self):
        from popot_agents.worker.harness2 import optimize
        from popot_agents.tools import execute_tool
        calls, probes = [], []
        variants = iter(('Check inputs.', 'Check outputs.', 'Check both.'))

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append(body)
                system = body['messages'][0]['content']
                if body.get('tools'):
                    message = {'tool_calls': [{'id': 'edit', 'type': 'function', 'function': {
                        'name': 'propose_prompt', 'arguments': json.dumps({
                            'prompt': next(variants), 'notes': 'Use tool evidence.'})}}]}
                elif 'Choose using only' in system:
                    candidates = []
                    for section in ('\n' + body['messages'][1]['content']).split('\n## ')[1:]:
                        heading, separator, _text = section.partition('\n')
                        if separator and heading.startswith('candidates/') and heading.endswith('.md'):
                            label = heading.removeprefix('candidates/').removesuffix('.md')
                            if label and '/' not in label:
                                candidates.append(label)
                    message = {'content': '```choice\n' + candidates[-1] + '\n```\n<why>Verified calculation.</why>'}
                else:
                    message = {'content': '{"depth":"full"}'}
                truncated = 'Choose using only' in system and body['max_tokens'] == 8192
                answer = json.dumps({'choices': [{'message': message,
                    'finish_reason': 'length' if truncated else 'stop'}]}).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *_args):
                pass

        def probe(task, prompt, **kwargs):
            result = execute_tool('calculate', {'expression': '2+2'}, ['calculate'])
            probes.append((task, prompt, result))
            return {'sessionId': str(len(probes)), 'answer': 'Verified result: ' + result,
                    'activity': [{'seq': 1, 'message': '{"event":"tool_result","output":"4"}'}]}

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory, \
                 patch('ax_local.worker.delegation.run_probe', side_effect=probe):
                result = optimize({'directory': directory, 'role': 'analyst', 'instructions': 'Calculate.',
                    'messages': [{'role': 'user', 'content': 'Compute 2+2 using calculate.'}],
                    'tools': ['calculate'], 'base_url': f'http://127.0.0.1:{server.server_port}/v1',
                    'model': 'solver', 'key': None, 'improver_model': 'improver:free', 'improver_key': 'test',
                    'parameters': {}, 'improver_parameters': {'reasoning_effort': 'high'}, 'budget_seconds': 20,
                    'probe': {'AX_HARNESS2_ROLE': 'analyst', 'AX_HARNESS2_URL': 'http://test',
                              'AX_HARNESS2_TOKEN': 'test'}})
            self.assertEqual(len(probes), 4)
            self.assertTrue(all(item[2] == '4' for item in probes))
            self.assertEqual(len(calls), 6)
            self.assertEqual([call['max_tokens'] for call in calls[-2:]], [8192, 16384])
            self.assertEqual(result['requests'], 6)
            self.assertTrue(all(call['model'] == 'improver:free' for call in calls))
            self.assertEqual(len(result['report']['probes']), 4)
            self.assertTrue(all('Verified result: 4' in item['answer'] for item in result['report']['probes']))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_real_recursion_selection_and_worker_tools_execute_once(self):
        self.run_cycle()

    def test_empty_planning_answer_is_repaired_within_the_request_cap(self):
        self.run_cycle(empty_first=True)

    def test_selector_can_keep_the_original_role(self):
        self.run_cycle(keep_base=True)

    def test_optimizer_selects_from_real_sdk_plans_in_process(self):
        for options in ({}, {'empty_first': True}, {'keep_base': True}):
            with self.subTest(options=options):
                self.run_cycle(in_process=True, **options)

    def run_cycle(self, *, empty_first=False, keep_base=False, in_process=False):
        calls = []
        variants = iter(('Check inputs.', 'Check outputs.', 'Check both.'))
        initial = 'Plan without a source check. ' + 'Inspect the existing evidence carefully. ' * 4

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append(body)
                system = body['messages'][0]['content']
                if body['model'] == 'ax-free':
                    if body.get('tools'):
                        self_test.assertEqual(body['tools'][0]['function']['name'], 'propose_prompt')
                        message = {'tool_calls': [{'id': 'proposal', 'type': 'function', 'function': {
                            'name': 'propose_prompt', 'arguments': json.dumps({
                                'prompt': 'Verify the full source. ' + next(variants),
                                'notes': 'The initial plan omitted source verification.'})}}]}
                    elif 'Choose using only' in system:
                        evidence = body['messages'][1]['content']
                        candidates = []
                        for section in ('\n' + evidence).split('\n## ')[1:]:
                            heading, separator, text = section.partition('\n')
                            if separator and heading.startswith('candidates/') and heading.endswith('.md'):
                                label = heading.removeprefix('candidates/').removesuffix('.md')
                                if label and '/' not in label:
                                    candidates.append((label, text))
                        self_test.assertGreaterEqual(len(candidates), 2)
                        expected_plan = 'Plan without a source check.' if keep_base else 'Plan with source verification.'
                        chosen = next(name for name, text in candidates if expected_plan in text)
                        message = {'content': '```choice\n' + chosen + '\n```\n<why>Checks source.</why>'}
                    else:
                        message = {'content': '{"depth":"full"}'}
                elif body.get('tools'):
                    self_test.assertEqual(body['tools'][0]['function']['name'], 'calculate')
                    if any(item.get('role') == 'tool' for item in body['messages']):
                        message = {'content': 'Executed result: 4'}
                    else:
                        message = {'tool_calls': [{'id': 'calc', 'type': 'function', 'function': {
                            'name': 'calculate', 'arguments': '{"expression":"2+2"}'}}]}
                else:
                    message = ({'content': None} if empty_first and len(calls) == 2 else
                               {'content': 'Plan with source verification.' if 'Verify the full source' in system
                                else initial})
                answer = json.dumps({'choices': [{'finish_reason': 'stop', 'message': message}]}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *_args):
                pass

        self_test = self
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                    'HARNESS_BASE_URL': f'http://127.0.0.1:{server.server_port}/v1',
                    'HARNESS_MODEL': 'ax-ollama', 'HARNESS_API_KEY_ENV': '',
                    'HARNESS_SOCKET_PATH': directory + '/chat.sock', 'HARNESS_TURN_TIMEOUT_SECONDS': '30',
                    'HARNESS2_IMPROVER_MODEL': 'ax-free', 'HARNESS2_PROXY_TOKEN': 'opaque-token'}):
                role = {'name': 'code_reviewer', 'instructions': 'Review evidence.', 'tools': ['calculate'],
                        'harness2': {'enabled': True, 'timeout_seconds': 10}}
                from popot_agents import tools
                def execute_planner(command, **kwargs):
                    from popot_agents.worker.harness2 import optimize
                    result = optimize(json.loads(kwargs['input']))
                    return subprocess.CompletedProcess(command, 0, json.dumps(result), '')

                planner = (patch('popot_agents.worker.harness2.subprocess.run', side_effect=execute_planner)
                           if in_process else nullcontext())
                with planner, patch.object(tools, 'execute_tool', wraps=tools.execute_tool) as tool:
                    self.assertEqual(run_session('Review the supplied change', role), 'Executed result: 4')
                tool.assert_called_once()
                state = json.loads((Path(directory) / 'harness2/code_reviewer/state.json').read_text())
                self.assertEqual(state['selected'], not keep_base)
                self.assertEqual(state['last_run']['depth'], 'full')
                self.assertFalse(any('<experience>' in b['messages'][0]['content'] for b in calls))
                self.assertEqual(len(calls), 12 if empty_first else 11)
                proposal = next(body for body in calls if body['model'] == 'ax-free' and body.get('tools'))
                evidence = proposal['messages'][1]['content']
                self.assertEqual(evidence.count(initial.strip()), 1)
                self.assertIn('rollouts/base1.md', evidence)
                self.assertIn('deliverables/base1/answer.md.txt', evidence)
                actual = [body for body in calls if body.get('tools', [{}])[0].get('function', {}).get('name') == 'calculate']
                self.assertEqual(len(actual), 2)
                self.assertEqual('Verify the full source' in actual[0]['messages'][0]['content'], not keep_base)
                self.assertEqual(list(Path(directory).glob('.harness2-*')), [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()


def test_execution_probe_rejects_oversized_input_before_dispatch():
    import pytest
    from popot_agents.runtime_config import RUNTIME
    from popot_agents.worker.harness2 import _configure_execution_probe

    payload = {'messages': []}
    with patch.dict(RUNTIME['limits'], message_chars=35):
        messages = [{'role': 'user', 'content': 'Fixture content larger than the configured maximum'}]
        with pytest.raises(ValueError, match='too large'):
            _configure_execution_probe(payload, messages)
    assert payload['messages'] == []
