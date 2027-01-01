import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from popot_agents.orchestrator.main import load_roles
from popot_agents.worker import agent_worker, session_worker
from popot_agents.worker.pi_session import run_session


class SkillTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.skill = self.root / "engineering" / "testing"
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_text(
            "---\nname: testing\ndescription: Test behavior\n---\nUnique skill instruction.\n")
        (self.skill / "references.md").write_text("Unique reference example.\n")
        other = self.root / "other"
        other.mkdir()
        (other / "SKILL.md").write_text("Unselected private skill.\n")
        self.role = {"agent": "test", "instructions": "Base role instruction.",
                     "tools": [], "skills": ["engineering/testing"]}
        self.env = {"HARNESS_BASE_URL": "https://model.example/v1", "HARNESS_MODEL": "test",
                    "HARNESS_SESSION_MODE": "http", "HARNESS_ROLE_JSON": json.dumps(self.role)}
        self.root_patch = patch("popot_agents.skills.SKILLS_ROOT", self.root)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def model_response(self):
        return io.BytesIO(b'{"choices":[{"message":{"content":"done"}}]}')

    def test_each_http_role_starts_with_a_catalog_and_only_its_own_reader(self):
        for tools in ([], ['bash']):
            with self.subTest(tools=tools), patch.dict(os.environ, self.env), \
                 patch('popot_agents.worker.model_transport.request.urlopen',
                       return_value=self.model_response()) as request:
                self.assertEqual(run_session('hello', dict(self.role, tools=tools)), 'done')
                body = json.loads(request.call_args.args[0].data)
                self.assert_catalog(body['messages'][0]['content'])
                reader = next(item['function'] for item in body['tools'] if item['function']['name'] == 'read_skill')
                self.assertEqual(reader['parameters']['properties']['name']['enum'], ['engineering/testing'])
                self.assertEqual('bash' in tools, any(item['function']['name'] == 'bash' for item in body['tools']))

    def assert_catalog(self, content):
        self.assertIn('Base role instruction.', content)
        self.assertIn('Test behavior', content)
        self.assertIn('read_skill', content)
        self.assertNotIn('Unique skill instruction.', content)
        self.assertNotIn('Unique reference example.', content)
        self.assertNotIn(str(self.root), content)
        self.assertNotIn('Unselected private skill.', content)

    def test_skill_read_survives_continuation_and_never_counts_as_implementation(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        args = {'name': 'engineering/testing'}
        role = {**self.role, '_ax_role': 'backend_engineer'}
        context = {'run_id': 'example', 'authorization': ['Investigate parser behavior'],
                   'session_id': 'child', 'root_session_id': 'parent'}
        _, state, first = helper.run_sequence([call('read_skill', args, 'entry'),
            helper.result('partial', remaining=['Inspect example'])], role=role, run_context=context)
        self.assertIn('Unique skill instruction.', json.dumps(first[-1]['messages']))
        self.assertNotIn('Unique reference example.', json.dumps(first[-1]['messages']))
        _, state, second = helper.run_sequence([call('read_skill', args, 'again'),
            call('read_skill', {**args, 'path': 'references.md'}, 'ref'), helper.result()],
            role=role, state=state, run_context=context)
        messages = second[-1]['messages']
        self.assertEqual(json.dumps(messages).count('Unique skill instruction.'), 1)
        self.assertIn('Unique reference example.', json.dumps(messages))
        self.assertIn('already', next(m['content'] for m in messages if m.get('tool_call_id') == 'again'))
        self.assertFalse(state['outcome']['implementation_possible'])
        self.assertFalse(state['tool_evidence'])
        from popot_agents.worker.final_result import evidence_transcript
        transcript = evidence_transcript(messages)
        references = [item for item in transcript if item.get('tool') == 'read_skill']
        self.assertTrue(references)
        self.assertEqual({item['source'] for item in references}, {'skill_reference'})

    def test_format_repair_keeps_selected_reference_and_previously_offered_tool_names(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        args = {'name': 'engineering/testing', 'path': 'references.md'}
        _, state, bodies = helper.run_sequence([
            call('read_skill', args, 'reference'), {'content': 'invalid JSON'}, helper.result()],
            role=self.role)
        repair = bodies[-1]
        self.assertNotIn('tools', repair)
        transcript = json.loads(repair['messages'][1]['content'])
        reference = next(item for item in transcript if item.get('call_id') == 'reference')
        self.assertEqual(reference['source'], 'skill_reference')
        self.assertIn('Unique reference example.', reference['content'])
        self.assertNotIn('Unselected private skill.', str(transcript))
        offered = next(item['previously_offered_tools'] for item in transcript if 'previously_offered_tools' in item)
        self.assertEqual(offered, [tool['function']['name'] for tool in bodies[-2]['tools']])
        self.assertFalse(state['tool_evidence'])

    def test_large_skill_reference_cannot_displace_execution_evidence(self):
        from popot_agents.worker.final_result import evidence_transcript

        calls = [{'id': name, 'function': {'name': name}} for name in ('calculate', 'read_skill')]
        messages = [{'role': 'user', 'content': 'Check the calculation'},
                    {'role': 'assistant', 'tool_calls': calls},
                    {'role': 'tool', 'tool_call_id': 'calculate', 'content': '42'},
                    {'role': 'tool', 'tool_call_id': 'read_skill', 'content': 'x' * 2000}]
        transcript = evidence_transcript(messages, budget_chars=600)
        self.assertIn('42', [item.get('content') for item in transcript if item['source'] == 'tool_result'])
        self.assertLessEqual(len(json.dumps(transcript, ensure_ascii=False)), 600)

    def test_reader_limits_each_page_and_refuses_unselected_references(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call
        from popot_agents.tools import MAX_TOOL_OUTPUT

        helper = AgentReliabilityTests()
        (self.skill / 'large.md').write_text('x' * MAX_TOOL_OUTPUT + 'Last line')
        (self.skill / 'script.py').write_text('private')
        args = {'name': 'engineering/testing', 'path': 'large.md'}
        _, _, replies = helper.run_sequence([call('read_skill', args, 'page'),
            call('read_skill', {**args, 'offset': MAX_TOOL_OUTPUT}, 'next'), helper.result()], role=self.role)
        pages = {m['tool_call_id']: m['content'] for m in replies[-1]['messages'] if m.get('role') == 'tool'}
        self.assertIn(f'offset={MAX_TOOL_OUTPUT}', pages['page'])
        self.assertNotIn('Last line', pages['page'])
        self.assertIn('Last line', pages['next'])
        for bad in ({'name': 'other'}, {'path': '../../other/SKILL.md'}, {'path': str(self.skill / 'SKILL.md')},
                    {'path': 'script.py'}, {'offset': True}, {'offset': -1}, {'offset': 9999999}, {'unexpected': 'extra'}):
            with self.subTest(bad=bad):
                _, _, replies = helper.run_sequence([call('read_skill', {**args, **bad}), helper.result()], role=self.role)
                result = next(m['content'] for m in replies[-1]['messages'] if m.get('tool_call_id') == 'call')
                self.assertTrue(json.loads(result)['isError'])
                self.assertNotIn('private', result)

    def test_manual_skill_requires_the_user_to_name_it(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call
        (self.skill / 'SKILL.md').write_text(
            '---\nname: testing\ndescription: hidden guide\ndisable-model-invocation: true\n---\nManual details')
        helper = AgentReliabilityTests()
        for text, allowed in [('Discuss alternatives', False), ('Use $testing', True), ('Use engineering/testing', True)]:
            _, _, replies = helper.run_sequence([call('read_skill', {'name': 'engineering/testing'}), helper.result()],
                role=self.role, run_context={'run_id': 'a', 'authorization': [text], 'assignments': ['Use $testing']})
            self.assertNotIn('hidden guide', json.dumps(replies[0]))
            result = next(m['content'] for m in replies[-1]['messages'] if m.get('tool_call_id') == 'call')
            self.assertEqual('Manual details' in result, allowed)

    def test_shell_guidance_is_in_the_workflow_skill_only(self):
        role = dict(self.role, tools=['bash'], permissions={'shell': True})
        with patch.dict(os.environ, self.env), \
             patch('popot_agents.worker.model_transport.request.urlopen', return_value=self.model_response()) as call:
            self.assertEqual(run_session('inspect files', role), 'done')
        instructions = json.loads(call.call_args.args[0].data)['messages'][0]['content']
        guide = (Path(__file__).parents[1] / 'skills/engineering/ax-workflow/inspection.md').read_text()
        for rule in ('Group independent read-only', 'Keep writes'):
            self.assertNotIn(rule, instructions)
            self.assertIn(rule, guide)

    def assert_instructions(self, content):
        self.assertIn("Base role instruction.", content)
        self.assertIn("Unique skill instruction.", content)
        self.assertIn("Unique reference example.", content)
        self.assertNotIn("Unselected private skill.", content)
        self.assertEqual(content.count("Unique skill instruction."), 1)

    def test_role_selection_is_validated_without_expanding_stored_config(self):
        path = self.root / "roles.json"
        path.write_text(json.dumps({"engineer": self.role}))
        loaded = load_roles(path, {"test": SimpleNamespace(session_mode="http")})
        self.assertEqual(loaded["engineer"], {**self.role, "name": "engineer"})
        for selection in (None, "testing", [1], ["missing"], ["../other"],
                          [str(self.skill)], ["engineering//testing"],
                          ["engineering/testing", "engineering/testing"]):
            with self.subTest(selection=selection):
                path.write_text(json.dumps({"engineer": dict(self.role, skills=selection)}))
                with self.assertRaisesRegex(ValueError, "skills"):
                    load_roles(path, {"test": SimpleNamespace(session_mode="http")})

    def test_role_validation_uses_the_workers_reference_loading_mode(self):
        from popot_agents.runtime_config import RUNTIME
        from popot_agents.skills import prepare_role_config
        (self.skill / 'references.md').write_text('Example.\n' * RUNTIME['limits']['skill_prompt_bytes'])
        path = self.root / 'roles.json'
        agents = {'test': SimpleNamespace(session_mode='http')}
        shell_role = dict(self.role, tools=['bash'],
                          permissions={'shell': True, 'internet': True, 'workspace': 'persistent'})
        path.write_text(json.dumps({'engineer': shell_role}))
        loaded = load_roles(path, agents)
        prepared = prepare_role_config(loaded['engineer'])
        self.assertNotIn(str(self.skill / 'references.md'), prepared['instructions'])
        self.assertNotIn('Example.', prepared['instructions'])
        path.write_text(json.dumps({'engineer': self.role}))
        self.assert_catalog(prepare_role_config(load_roles(path, agents)['engineer'])['instructions'])
        cli_agents = {'test': SimpleNamespace(session_mode='cli')}
        with self.assertRaisesRegex(ValueError, 'skills exceed'):
            load_roles(path, cli_agents)

    def test_http_model_receives_only_selected_documents(self):
        with patch.dict(os.environ, self.env), \
                patch("popot_agents.worker.model_transport.request.urlopen",
                      return_value=self.model_response()) as request:
            self.assertEqual(run_session("hello", self.role), "done")
        body = json.loads(request.call_args.args[0].data)
        self.assert_catalog(body["messages"][0]["content"])
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertEqual(body["messages"][1], {"role": "user", "content": "hello"})
        self.assertEqual(self.role["instructions"], "Base role instruction.")

    def test_ax_forwards_selection_to_worker_startup(self):
        from ax_local.api.ax_runner import AxAgentRunner
        from popot_agents.skills import prepare_role_config

        ax = AxAgentRunner(image="localhost:5001/popot-agent-ax@sha256:" + "a" * 64,
                           model="test", base_url="http://localhost:11434/v1",
                           context="kind-popot-ax", tool_mode=True)
        ax_json = ax.worker_launch("0123456789abcdef", self.role)["env"]["HARNESS_ROLE_JSON"]
        self.assertEqual(json.loads(ax_json), self.role)
        self.assert_catalog(prepare_role_config(json.loads(ax_json))["instructions"])

    def test_session_snapshots_skills_at_start_for_http_and_cli(self):
        for mode in ("http", "cli"):
            with self.subTest(mode=mode):
                (self.skill / "references.md").write_text("Unique reference example.\n")
                with patch.dict(os.environ, dict(self.env, HARNESS_SESSION_MODE=mode)), \
                        patch("popot_agents.worker.session_worker.socketserver.UnixStreamServer") as server, \
                        patch("popot_agents.worker.model_transport.request.urlopen",
                              side_effect=lambda *a, **kw: io.BytesIO(json.dumps({'choices': [{'message': {
                                  'content': json.dumps({'status': 'completed', 'answer': 'done',
                                                        'evidence': [], 'remaining_work': [], 'errors': []})
                              }}]}).encode())) as request, \
                        patch("popot_agents.worker.session_worker.run_harness", return_value="done") as cli:
                    session_worker.serve()
                    (self.skill / "references.md").write_text("Changed after startup.")
                    handler_class = server.call_args.args[1]
                    for _ in range(2):
                        handler = handler_class.__new__(handler_class)
                        handler.rfile = io.BytesIO(b'{"action":"message","message":"hello"}\n')
                        handler.wfile = io.BytesIO()
                        handler.handle()
                        self.assertEqual(json.loads(handler.wfile.getvalue()), {"answer": "done"})
                    content = (json.loads(request.call_args.args[0].data)["messages"][0]["content"]
                               if mode == "http" else cli.call_args.args[0])
                    if mode == 'http':
                        self.assert_catalog(content)
                    else:
                        self.assert_instructions(content)
                    self.assertNotIn("Changed after startup.", content)

    def test_one_shot_cli_receives_skills(self):
        with patch.dict(os.environ, dict(self.env, HARNESS_SESSION_MODE="cli")), \
                patch("sys.stdin", io.StringIO('{"task":"hello"}')), \
                patch("popot_agents.worker.agent_worker.run_harness", return_value="done") as cli, \
                redirect_stdout(io.StringIO()):
            agent_worker.main()
        self.assert_instructions(cli.call_args.args[0])

    def test_empty_selection_preserves_instructions_and_emits_no_skill_log(self):
        from popot_agents.skills import prepare_role_config
        for config in ({}, {"instructions": "Original"}, {"instructions": "Original", "skills": []}):
            with redirect_stderr(io.StringIO()) as logs:
                result = prepare_role_config(config)
            self.assertEqual(result.get("instructions"), config.get("instructions"))
            self.assertEqual(logs.getvalue(), "")

    def test_plain_markdown_is_discoverable_but_only_usable_utf8_may_be_loaded(self):
        from popot_agents.skills import load_skill_instructions

        entry = self.skill / "SKILL.md"
        entry.write_text("plain instructions")
        catalog = load_skill_instructions(self.role["skills"])
        self.assertIn("engineering/testing", catalog)
        self.assertNotIn("plain instructions", catalog)
        for data, reason in ((b"  ", "empty"), (b"\xff", "UTF-8")):
            with self.subTest(data=data):
                entry.write_bytes(data)
                with self.assertRaisesRegex(ValueError, reason):
                    load_skill_instructions(self.role["skills"])

    def test_cli_budget_covers_the_combined_documents_and_headers(self):
        from popot_agents.skills import load_skill_instructions
        from popot_agents.runtime_config import RUNTIME

        names = self.role["skills"]
        size = len(load_skill_instructions(names, include_references=True).encode())
        with patch.dict(RUNTIME["limits"], {"skill_prompt_bytes": size - 1}):
            with self.assertRaisesRegex(ValueError, "skill_prompt_bytes"):
                load_skill_instructions(names, include_references=True)

    def test_rejects_symlinks_missing_entrypoint_and_oversized_content(self):
        from popot_agents.skills import prepare_role_config
        from popot_agents.runtime_config import RUNTIME
        (self.root / "linked").symlink_to(self.skill, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "skills"):
            prepare_role_config(dict(self.role, skills=["linked"]))
        (self.skill / "link.md").symlink_to(self.root / "other" / "SKILL.md")
        with self.assertRaisesRegex(ValueError, "skills"):
            prepare_role_config(self.role)
        (self.skill / "link.md").unlink()
        with patch.dict(RUNTIME["limits"], {"skill_prompt_bytes": 32}):
            with self.assertRaisesRegex(ValueError, "skills"):
                prepare_role_config(self.role)
        (self.skill / "SKILL.md").unlink()
        with self.assertRaisesRegex(ValueError, "skills"):
            prepare_role_config(self.role)


def test_skill_without_description_is_still_discoverable_by_name(tmp_path, monkeypatch):
    from popot_agents import skills

    skill = tmp_path / 'sample'
    skill.mkdir()
    (skill / 'SKILL.md').write_text('---\nname: sample\nlicense: MIT\n---\nUnique body.\n')
    monkeypatch.setattr(skills, 'SKILLS_ROOT', tmp_path)
    text = skills.load_skill_instructions(['sample'], include_references=False)
    assert 'sample' in text
    assert 'Unique body.' not in text


if __name__ == "__main__":
    unittest.main()
