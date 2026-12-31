"""Exercise revision checkout against real Git objects, without network access."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from popot_agents import tools


def assigned_clone():
    return {'tool_calls': [{'id': 'checkout', 'function': {
        'name': 'git_clone', 'arguments': '{"assigned_pr":true}'}}]}


class GitRevisionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.com')
        (self.source / 'version.txt').write_text('main')
        self.git('add', '.')
        self.git('commit', '-m', 'Main fixture')
        self.git('checkout', '-b', 'review')
        (self.source / 'version.txt').write_text('review')
        self.git('commit', '-am', 'Review fixture')
        self.sha = self.git('rev-parse', 'HEAD').strip()
        self.git('checkout', 'main')
        # Keep the real command runner; only replace the public remote with a fixture.
        for patcher in (patch.object(tools, 'WORKSPACE_ROOT', self.root),
                        patch.object(tools, '_public_url', return_value=self.source.as_uri())):
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, *arguments):
        return subprocess.check_output(['git', '-C', str(self.source), *arguments],
                                       stderr=subprocess.STDOUT, text=True)

    def test_recalled_rule_is_flagged_only_when_its_source_changes(self):
        from popot_agents.worker.turn_memory import TurnMemory

        role = {'mcpServers': {'cognee': {'tools': ['recall', 'remember']}}}
        with patch.dict(os.environ, {'COGNEE_PASSWORD': 'fixture',
                                    'HARNESS_TOOL_ENV_NAMES_JSON': '["COGNEE_PASSWORD"]'}):
            memory = TurnMemory(role, [{'role': 'user', 'content': 'https://github.com/acme/demo'}], client=Mock())
        memory.client.recall.return_value = []
        memory.context(10, directory='source')
        memory.observe('read', 'read_file', {'path': 'source/version.txt'}, 'main')
        note = {'kind': 'rule', 'source': 'read', 'quote': 'main', 'text': 'version.txt specifies main'}
        self.assertEqual(memory.save({'memories': [note]}), 1)
        record = json.loads(memory.client.remember.call_args.args[0])
        memory.client.recall.return_value = [{'text': 'Rule: ' + note['text'],
            'raw': {'external_metadata': {'popot_memory': {'record': record}}}}]
        self.assertNotIn('Source changed', memory.context(10, directory='source'))
        self.git('checkout', 'review')
        self.assertIn('Source changed', memory.context(10, directory='source'))
        self.assertIn('version.txt', memory.recall_context)
        self.assertNotIn('Source changed', memory.context(10, directory='source', revision=self.git('rev-parse', 'main').strip()))

    def test_memory_symbol_hints_follow_the_committed_source(self):
        from popot_agents.worker.turn_memory import TurnMemory

        role = {'mcpServers': {'cognee': {'tools': ['recall', 'remember']}}}
        with patch.dict(os.environ, {'COGNEE_PASSWORD': 'fixture',
                                    'HARNESS_TOOL_ENV_NAMES_JSON': '["COGNEE_PASSWORD"]'}):
            memory = TurnMemory(role, [{'role': 'user', 'content': 'https://github.com/acme/demo'}], client=Mock())
        path = self.source / 'cache.py'
        path.write_text('def cache_key(): return 42\n')
        self.git('add', 'cache.py')
        self.git('commit', '-m', 'Cache key')
        memory.client.recall.return_value = []
        memory.context(10, directory='source')
        memory.observe('read', 'read_file', {'path': 'source/cache.py'}, path.read_text())
        note = {'kind': 'fact', 'source': 'read', 'quote': 'return 42', 'text': 'cache.py uses cache_key()'}
        live = os.getenv('AX_TEST_ENOLA') == '1'
        if not live:
            lookup = self.enterContext(patch.object(tools, '_file_action'))
            lookup.return_value = json.dumps({'cache.py#cache_key': ['a'*16, 1]})
        self.assertEqual(memory.save({'memories': [note]}), 1)
        record = json.loads(memory.client.remember.call_args.args[0])
        self.assertIn('cache.py#cache_key', record['source_symbols'])
        memory.client.recall.return_value = [{'text': note['text'],
            'raw': {'external_metadata': {'popot_memory': {'record': record}}}}]
        path.write_text('# header\ndef cache_key(): return 42\n')
        self.git('commit', '-am', 'Move down one line')
        pinned = self.git('rev-parse', 'HEAD').strip()
        path.write_text('def cache_key(): return 0\n')
        if not live:
            lookup.return_value = json.dumps({'cache.py#cache_key': ['a'*16, 2]})
        context = memory.context(10, directory='source')
        self.assertIn('cache_key unchanged at cache.py:2', context)
        self.assertNotIn('source_symbols', context)
        self.git('commit', '-am', 'New cache key')
        if not live:
            lookup.return_value = json.dumps({'cache.py#cache_key': ['b'*16, 1]})
        self.assertIn('cache_key changed at cache.py:1', memory.context(10, directory='source'))
        if live:
            self.assertIn('cache_key unchanged', memory.context(10, directory='source', revision=pinned))
        else:
            lookup.side_effect = subprocess.TimeoutExpired('enola', 1)
            self.assertIn('Source changed', memory.context(10, directory='source'))
            self.assertTrue(memory.enabled)

    def test_symbol_hints_never_displace_recalled_notes(self):
        from popot_agents.worker.turn_memory import pack_recall

        note = {'text': 'Use cache_key() in cache.py', 'raw': {'external_metadata': {
            'popot_memory': {'record': {'project': 'demo'}}}}}
        hits = [note, {'text': 'Another fact'}]
        objects = {'cache.py': 'a' * 40}
        baseline = pack_recall(hits, objects=objects)[0]
        symbols = {'cache.py#cache_key': ['b'*16, 8], 'other.py#cache_key': ['a'*16, 1]}
        limited = pack_recall(hits, objects=objects, symbols=symbols, char_limit=len(json.dumps(baseline)))
        self.assertEqual(limited[0], baseline)
        full = pack_recall(hits, objects=objects, symbols=symbols)[0]
        self.assertIn('cache_key located at cache.py:8', full[0]['source_warning'])
        self.assertNotIn('other.py', full[0]['source_warning'])

    def test_pr_tree_changes_only_with_checkout_content(self):
        def digest():
            return tools.pr_tree_digest('source', 5)
        clean = digest()
        self.assertTrue(clean)
        (self.source / 'version.txt').write_text('edited')
        tracked = digest()
        self.assertNotEqual(clean, tracked)
        new_file = self.source / 'a new file'
        new_file.write_text('one')
        added = digest()
        new_file.write_text('two')
        self.assertNotEqual(added, digest())
        new_file.unlink()
        self.assertEqual(digest(), tracked)

    def clone(self, sha):
        return tools.execute_tool('git_clone', {'url': 'https://example.com/repo.git',
            'directory': 'checkout', 'commit_sha': sha}, ['git_clone'])

    def test_repair_can_start_with_a_read_without_fetching_any_repository(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash', 'read_file'],
                'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
        context = {'target_revision': self.sha, 'pr_requirements': {'repository': 'example/repo',
                   'pullRequest': 12, 'repair': True, 'coverage_scope': 'none',
                   'minimum_coverage': 0, 'issues': False}}
        (self.root / 'notes.txt').write_text('Read first')
        with patch('popot_agents.worker.pi_session.prepare_pr_checkout', return_value={}) as prepare:
            _, state, bodies = helper.run_sequence([
                call('read_file', {'path': 'notes.txt'}, 'inspect'),
                helper.result('partial', remaining=['Assess scope'])], role=role, run_context=context)
        prepare.assert_not_called()
        self.assertIn('assigned_pr', str(bodies[0]['tools']))
        self.assertIn('Read first', str(bodies[1]['messages']))
        self.assertNotIn('auto_pr_checkout', state)

    def test_pinned_repair_cannot_write_or_redirect_the_checkout_before_verification(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash', 'write_file'],
                'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
        context = {'target_revision': self.sha, 'pr_requirements': {'repository': 'example/repo',
                   'pullRequest': 12, 'repair': True, 'coverage_scope': 'none',
                   'minimum_coverage': 0, 'issues': False}}
        helper = AgentReliabilityTests()
        with patch('popot_agents.worker.pi_session.prepare_pr_checkout') as prepare:
            _, _, bodies = helper.run_sequence([
                call('git_clone', {'assigned_pr': True, 'directory': 'other'}, 'redirect'),
                call('write_file', {'path': 'unsafe', 'content': 'edited'}, 'unsafe'),
                helper.result('partial', remaining=['Check target'])], role=role, run_context=context)
        prepare.assert_not_called()
        self.assertFalse((self.root / 'unsafe').exists())
        errors = [json.loads(m['content']) for m in bodies[-1]['messages'] if m.get('role') == 'tool']
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(error['isError'] for error in errors))

    def test_repair_worker_requests_pr_checkout_and_resumes_unpublished_work(self):
        from tests.test_agent_reliability import AgentReliabilityTests

        self.git('update-ref', 'refs/pull/90/head', self.sha)
        helper = AgentReliabilityTests()
        role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash'],
                'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
        context = {'authorization': ['Fix checks on https://github.com/example/repo/pull/90'],
                   'target_revision': self.sha, 'pr_requirements': {'repository': 'example/repo',
                       'pullRequest': 90, 'repair': True, 'coverage_scope': 'none',
                       'minimum_coverage': 0, 'issues': False}}
        def invoke(state=None):
            shell = {'tool_calls': [{'id': 'head', 'function': {
                'name': 'bash', 'arguments': '{"command":"git rev-parse HEAD"}'}}]}
            steps = [] if state else [assigned_clone()]
            _, state, bodies = helper.run_sequence([*steps, shell, helper.result('partial', remaining=['Run tests'])],
                                                  state=state, role=role, run_context=context,
                                                  env={'PATH': os.environ['PATH']})
            return state, bodies

        state, bodies = invoke()
        output = next(m['content'] for m in bodies[-1]['messages'] if m.get('tool_call_id') == 'head')
        self.assertIn(self.sha, output)
        checkout = self.root / 'pr-90.example.repo'
        self.assertEqual((checkout / 'version.txt').read_text(), 'review')
        self.assertIn('pr-90.example.repo', str(bodies[1]['messages']))
        prepared = next(r for r in state['tool_evidence'] if r['tool'] == 'prepare_pr_checkout')
        self.assertEqual(prepared['revision'], self.sha)
        self.assertNotIn('workingTreeClean', prepared)
        self.assertEqual(self.git('branch', '--show-current').strip(), 'main')

        (checkout / 'version.txt').write_text('local fix')
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.com',
                        'commit', '-qam', 'Local fix'], cwd=checkout, check=True)
        local_head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=checkout, text=True).strip()
        (checkout / 'version.txt').write_text('unfinished edit')
        _, resumed = invoke(state)
        self.assertIn(local_head, str(resumed[0]['messages']))
        self.assertEqual((checkout / 'version.txt').read_text(), 'unfinished edit')

    def test_check_root_resolves_only_to_prepared_pr(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_harness_loops import tool_call

        self.git('update-ref', 'refs/pull/90/head', self.sha)
        helper = AgentReliabilityTests()
        role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash', 'run_checks'],
                'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
        context = {'target_revision': self.sha, 'pr_requirements': {'repository': 'example/repo',
                   'pullRequest': 90, 'repair': True, 'coverage_scope': 'none',
                   'minimum_coverage': 0, 'issues': False}}
        checks = [tool_call(tag, 'run_checks', {'command': ['git', 'rev-parse', 'HEAD'], 'directory': path})
                  for tag, path in [('check', '.'), ('outside', '..')]]
        _, _, bodies = helper.run_sequence([assigned_clone(), *({'tool_calls': [call]} for call in checks),
            helper.result('partial', remaining=['Review'])], role=role, run_context=context,
            env={'PATH': os.environ['PATH']})
        outputs = {m['tool_call_id']: json.loads(m['content']) for m in bodies[-1]['messages'] if m.get('role') == 'tool'}
        self.assertEqual(outputs['check']['revision'], self.sha)
        self.assertTrue(outputs['outside']['isError'])

    def test_missing_report_recovers_from_checkout_without_shadowing_workspace_files(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_harness_loops import tool_call

        self.git('update-ref', 'refs/pull/90/head', self.sha)
        helper = AgentReliabilityTests()
        role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash', 'read_file'],
                'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
        context = {'target_revision': self.sha, 'pr_requirements': {'repository': 'example/repo',
                   'pullRequest': 90, 'repair': True, 'coverage_scope': 'none',
                   'minimum_coverage': 0, 'issues': False}}
        path = 'pr-90.example.repo/report.txt'
        calls = [
            tool_call('generate', 'bash', {'command': 'printf verified > report.txt'}),
            tool_call('read', 'read_file', {'path': 'report.txt'}),
            tool_call('page', 'read_file', {'path': 'report.txt', 'offset': 2, 'limit': 3}),
            tool_call('inspect', 'bash', {'command': 'printf original > ../report.txt'}),
            tool_call('repeat', 'read_file', {'path': 'report.txt'}),
            tool_call('correct', 'read_file', {'path': path}),
        ]
        replies = [{'tool_calls': [call]} for call in calls]
        _, state, bodies = helper.run_sequence([assigned_clone(), *replies, helper.result('partial', remaining=['Run tests'])],
            role=role, run_context=context, env={'PATH': os.environ['PATH']})
        self.assertNotEqual(state['outcome']['reason'], 'output_read_loop')
        outputs = {m['tool_call_id']: m['content'] for m in bodies[-1]['messages'] if m.get('role') == 'tool'}
        self.assertIn(path, outputs['read'])
        self.assertTrue(outputs['read'].endswith('verified'))
        self.assertIn('rif', outputs['page'])
        self.assertEqual(outputs['repeat'], 'original')
        self.assertEqual(outputs['correct'], 'verified')

    def test_checkout_remains_editable_after_fifteen_shell_inspections(self):
        from tests.test_agent_reliability import AgentReliabilityTests

        self.git('update-ref', 'refs/pull/90/head', self.sha)
        helper = AgentReliabilityTests()
        role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash'],
                'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
        context = {'target_revision': self.sha, 'pr_requirements': {'repository': 'example/repo',
                   'pullRequest': 90, 'repair': True, 'coverage_scope': 'none',
                   'minimum_coverage': 0, 'issues': False}}
        def run(commands):
            replies = [{'tool_calls': [{'id': str(i), 'function': {
                'name': 'bash', 'arguments': json.dumps({'command': cmd})}}]} for i, cmd in enumerate(commands)]
            return helper.run_sequence([assigned_clone(), *replies, helper.result('partial', remaining=['Run tests'])],
                role=role, run_context=context, env={'PATH': os.environ['PATH']})

        reads = [f"awk 'NR <= {i}' version.txt" for i in range(1, 16)]
        _, state, requests = run([*reads, 'echo edited > version.txt'])
        self.assertEqual(len(requests), 18)
        self.assertIn('tools', requests[16])
        self.assertEqual(state['outcome']['reason'], 'artifact_export_failed')
        self.assertEqual(state['outcome']['handoff_error'], 'repository_dirty')
        self.assertEqual((self.root / 'pr-90.example.repo/version.txt').read_text(), 'edited\n')

    def test_workflow_can_resume_an_inspection_checkpoint_and_apply_a_fix(self):
        from popot_agents.orchestrator.workflow import WorkflowRun
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_harness_loops import tool_call
        from tests.test_workflow import POLICY

        self.git('update-ref', 'refs/pull/42/head', self.sha)
        helper = AgentReliabilityTests()
        workflow = WorkflowRun({**POLICY, 'max_turns': 10}, 'Repair the checkout')
        role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash'],
                'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
        context = {'run_id': workflow.meta['run_id'], 'target_revision': self.sha,
                   'pr_requirements': {'repository': 'example/repo', 'pullRequest': 42, 'repair': True,
                                       'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': False}}
        state = {}

        def step(commands):
            workflow.begin()
            replies = [{'tool_calls': [tool_call(str(i), 'bash', {'command': cmd})]}
                       for i, cmd in enumerate(commands)]
            if not state:
                replies.insert(0, assigned_clone())
            answer, _, requests = helper.run_sequence([*replies, helper.result('partial', remaining=['Verify'])],
                role=role, run_context=context, state=state, env={'PATH': os.environ['PATH']})
            return workflow.record({'answer': answer, 'outcome': state['outcome']}, dict(state)), requests

        reads = [f"awk 'NR <= {i}' version.txt" for i in range(1, 16)]
        terminal, _ = step(reads)
        self.assertIsNone(terminal)
        self.assertEqual(state['outcome']['reason'], 'agent_reported')
        before = state['pr_tree']
        self.assertIn('Verify', workflow.continuation(compact=True))
        terminal, _ = step(['echo fixed > version.txt'])
        self.assertIsNone(terminal)
        self.assertNotEqual(before, state['pr_tree'])
        self.assertEqual((self.root / 'pr-42.example.repo/version.txt').read_text(), 'fixed\n')
        for _ in range(workflow.policy['max_no_progress']):
            terminal, _ = step(reads)
        self.assertEqual(terminal['outcome']['reason'], 'workflow_no_progress')

    def test_workspace_edits_are_only_applied_on_explicit_execution(self):
        from tests.test_agent_reliability import AgentReliabilityTests

        self.git('update-ref', 'refs/pull/42/head', self.sha)
        helper = AgentReliabilityTests()
        role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash', 'write_file', 'run_checks'],
                'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
        context = {'target_revision': self.sha, 'pr_requirements': {'repository': 'example/repo',
                   'pullRequest': 42, 'repair': True, 'coverage_scope': 'none',
                   'minimum_coverage': 0, 'issues': False}}

        def call(index, name='bash', **args):
            return {'tool_calls': [{'id': str(index), 'function': {
                'name': name, 'arguments': json.dumps(args)}}]}

        def run(*steps):
            script = 'echo repaired >> version.txt'
            replies = [assigned_clone(), call(1, 'write_file', path='scratch/apply.sh', content=script),
                       call(2, command='cat ../scratch/apply.sh'),
                       *[call(i, command=f"awk 'NR <= {i}' version.txt") for i in range(3, 16)],
                       *steps, helper.result('partial', remaining=['Check edits'])]
            return helper.run_sequence(replies, role=role, run_context=context, env={'PATH': os.environ['PATH']})

        checkout = self.root / 'pr-42.example.repo'
        _, state, requests = run(call(16, 'write_file', path='another.txt', content='scratch'))
        self.assertEqual(len(requests), 18)
        self.assertEqual(state['outcome']['reason'], 'agent_reported')
        self.assertEqual((checkout / 'version.txt').read_text(), 'review')
        results = {m['tool_call_id']: m['content'] for m in requests[3]['messages'] if m['role'] == 'tool'}
        self.assertIn('../scratch/apply.sh', results['1'])
        self.assertIn('echo repaired >> version.txt', results['2'])
        self.assertIn('../another.txt', next(m['content'] for m in requests[-1]['messages']
                                              if m.get('tool_call_id') == '16'))

        pytest = self.root / 'scratch' / 'pytest'
        pytest.write_text('#!/bin/sh\ncat version.txt\n')
        pytest.chmod(0o700)
        _, state, requests = run(call(16, command='sh ../scratch/apply.sh && ../scratch/pytest -q'),
                                 call(17, 'run_checks', directory=checkout.name, command=['../scratch/pytest', '-q']))
        self.assertEqual(len(requests), 19)
        self.assertNotEqual(state['outcome']['reason'], 'inspection_loop')
        self.assertEqual((checkout / 'version.txt').read_text(), 'reviewrepaired\n')
        self.assertIn('reviewrepaired', next(m['content'] for m in requests[-1]['messages']
                                             if m.get('tool_call_id') == '16'))
        check = json.loads(next(m['content'] for m in requests[-1]['messages'] if m.get('tool_call_id') == '17'))
        self.assertEqual(check['exit_code'], 0)
        self.assertEqual(check['dirty'], 1)
        self.assertIn('reviewrepaired', check['output_tail'])

    def test_repair_keeps_prior_inspection_visible_after_one_shot_recall(self):
        from tests.test_agent_reliability import AgentReliabilityTests

        self.git('update-ref', 'refs/pull/90/head', self.sha)
        helper = AgentReliabilityTests()
        role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash'],
                'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
        context = {'target_revision': self.sha, 'pr_requirements': {'repository': 'example/repo',
                   'pullRequest': 90, 'repair': True, 'coverage_scope': 'none',
                   'minimum_coverage': 0, 'issues': False}}
        calls = [{'tool_calls': [{'id': name, 'function': {'name': 'bash',
                  'arguments': json.dumps({'command': f"printf '{name}%09000d' 1"})}}]}
                 for name in ('first', 'second')]
        memory = 'project evidence ' * 1000
        # Leave space for one full result and the compacted preview of its predecessor.
        with patch('popot_agents.worker.pi_session.TurnMemory.context', return_value=memory), \
             patch('popot_agents.worker.turn_request.HISTORY_BUDGET_CHARS', 14000):
            _, _, requests = helper.run_sequence(
                [assigned_clone(), *calls, helper.result('partial', remaining=['Run tests'])],
                role=role, run_context=context, env={'PATH': os.environ['PATH']})
        sent = requests[-1]['messages']
        self.assertIn(memory, [msg.get('content') for msg in requests[0]['messages']])
        self.assertNotIn(memory, [msg.get('content') for msg in sent])
        results = {m['tool_call_id']: m['content'] for m in sent if m['role'] == 'tool'}
        self.assertEqual(list(results), ['checkout', 'first', 'second'])
        prior = json.loads(results['first'])
        self.assertTrue(prior['context_compacted'])
        self.assertIn('first', prior['preview'])
        self.assertIn('first', (self.root / prior['outputArtifact']).read_text())
        self.assertIn('second', results['second'])
        self.assertGreater(len(results['second']), 9000)

    def test_checkout_failure_allows_diagnosis_without_writes_or_false_completion(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash', 'read_file', 'write_file', 'pr_readiness'],
                'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
        context = {'target_revision': self.sha, 'pr_requirements': {'repository': 'example/repo',
                   'pullRequest': 90, 'repair': True, 'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': False}}
        (self.root / 'notes.txt').write_text('Saved diagnosis')
        with patch('popot_agents.worker.pi_session.prepare_pr_checkout', side_effect=tools.ToolExecutionError('Fetch timed out')):
            _, state, bodies = helper.run_sequence([
                assigned_clone(), call('read_file', {'path': 'notes.txt'}, 'inspect'),
                call('write_file', {'path': 'unsafe', 'content': 'bad'}, 'write'), helper.result()],
                role=role, run_context=context)
        self.assertTrue(bodies)
        offered = {t['function']['name'] for t in bodies[1]['tools']}
        self.assertLessEqual({'pr_readiness', 'read_file'}, offered)
        self.assertFalse({'git_clone', 'bash', 'write_file'} & offered)
        self.assertIn('Fetch timed out', str(bodies[1]['messages']))
        self.assertIn('Saved diagnosis', str(bodies[2]['messages']))
        self.assertFalse((self.root / 'unsafe').exists())
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertTrue(state['auto_pr_checkout'])

    def test_stale_assigned_pr_revision_stops_requested_checkout_before_mutation(self):
        from tests.test_agent_reliability import AgentReliabilityTests

        self.git('update-ref', 'refs/pull/90/head', self.sha)
        _, state, requests = AgentReliabilityTests().run_sequence([assigned_clone()],
            role={'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash'],
                  'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}},
            run_context={'target_revision': 'a' * 40, 'pr_requirements': {
                'repository': 'example/repo', 'pullRequest': 90, 'repair': True,
                'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': False}})
        self.assertEqual(len(requests), 1)
        self.assertEqual(state['outcome']['reason'], 'pr_checkout_unavailable')
        self.assertIn(self.sha, ' '.join(state['outcome']['errors']))
        self.assertFalse((self.root / 'pr-90.example.repo').exists())

    def test_review_only_and_restricted_workers_skip_pr_checkout(self):
        from tests.test_agent_reliability import AgentReliabilityTests

        helper = AgentReliabilityTests()
        for role, internet, repair in [('backend_engineer', True, False), ('qa_engineer', True, True),
                                       ('backend_engineer', False, True)]:
            config = {'_ax_role': role, 'tools': ['git_clone', 'bash'],
                      'permissions': {'shell': True, 'workspace': 'persistent', 'internet': internet}}
            scope = {'pr_requirements': {'repository': 'example/repo', 'pullRequest': 90, 'repair': repair,
                                         'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': False}}
            with self.subTest(role=role, internet=internet, repair=repair), patch.object(tools, '_run_command') as git:
                helper.run_sequence([helper.result('partial', remaining=['Inspect evidence'])],
                                    role=config, run_context=scope)
                git.assert_not_called()

    @patch.object(Path, 'rename', side_effect=PermissionError('supervisor cannot rename'))
    @patch('shutil.rmtree', side_effect=PermissionError('supervisor cannot remove'))
    def test_checkout_can_retry_after_fetch_failure_without_replacing_another_repository(self, remove, rename):
        with self.assertRaisesRegex(tools.ToolExecutionError, 'refs/pull/90/head'):
            tools.prepare_pr_checkout('example/repo', 90, None, 10)
        self.assertEqual(list(self.root.iterdir()), [self.source])
        self.git('update-ref', 'refs/pull/90/head', self.sha)
        prepared = tools.prepare_pr_checkout('example/repo', 90, None, 10)
        self.assertEqual(prepared['local_head_at_setup'], self.sha)
        remove.assert_not_called()
        rename.assert_not_called()
        with patch.object(tools, '_public_url', return_value='https://example.com/other.git'):
            with self.assertRaisesRegex(tools.ToolInputError, 'different origin'):
                tools.prepare_pr_checkout('example/repo', 90, None, 10)

    def test_failed_cleanup_preserves_git_error(self):
        with patch.object(tools, '_file_action', side_effect=tools.ToolExecutionError('cleanup failed')), \
                patch.object(tools, 'trace_event') as trace:
            with self.assertRaisesRegex(tools.ToolExecutionError, 'refs/pull/90/head'):
                tools.prepare_pr_checkout('example/repo', 90, None, 10)
        trace.assert_called_once_with('pr_checkout_cleanup_failed', reason='ToolExecutionError')

    def test_checkout_actions_preserve_unrelated_directories(self):
        name = 'pr-checkout-' + 'a' * 32
        staged = self.root / name
        staged.symlink_to(self.source, target_is_directory=True)
        with self.assertRaises(tools.ToolExecutionError):
            tools._file_action('discard_checkout', {'path': name})
        self.assertTrue((self.source / 'version.txt').is_file())
        staged.unlink()
        staged.mkdir()
        destination = 'pr-90.example.repo'
        (self.root / destination).mkdir()
        for target in (destination, '../outside'):
            with self.subTest(target=target), self.assertRaises(tools.ToolExecutionError):
                tools._file_action('install_checkout', {'path': name, 'destination': target})
        self.assertTrue(staged.is_dir())

    def test_updated_pr_refreshes_clean_checkout_and_protects_dirty_checkout(self):
        ref = 'refs/pull/90/head'
        self.git('checkout', 'review')
        self.git('update-ref', ref, self.sha)
        prepared = tools.prepare_pr_checkout('example/repo', 90, None, 10)
        file = self.root / prepared['directory'] / 'version.txt'
        file.write_text('local edit')
        (self.source / 'version.txt').write_text('upstream fix')
        self.git('commit', '-am', 'Update PR')
        new_head = self.git('rev-parse', 'HEAD').strip()
        self.git('update-ref', ref, new_head)
        with self.assertRaisesRegex(tools.ToolExecutionError, 'existing worktree'):
            tools.prepare_pr_checkout('example/repo', 90, new_head, 10)
        self.assertEqual(file.read_text(), 'local edit')

        file.write_text('review')
        with self.assertRaisesRegex(tools.ToolExecutionError, 'Assigned revision'):
            tools.prepare_pr_checkout('example/repo', 90, self.sha, 10)
        self.assertEqual(file.read_text(), 'review')
        refreshed = tools.prepare_pr_checkout('example/repo', 90, new_head, 10)
        self.assertEqual(refreshed['local_head_at_setup'], new_head)
        self.assertEqual(file.read_text(), 'upstream fix')

    def test_additional_clone_of_repair_target_uses_pr_head_when_unpinned(self):
        from tests.test_agent_reliability import AgentReliabilityTests

        self.git('update-ref', 'refs/pull/90/head', self.sha)
        helper = AgentReliabilityTests()
        clone = {'tool_calls': [{'id': 'clone', 'function': {'name': 'git_clone', 'arguments': json.dumps(
            {'url': 'https://github.com/Example/Repo', 'directory': 'another'})}}]}
        role = {'_ax_role': 'frontend_engineer', 'tools': ['git_clone', 'bash'],
                'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
        context = {'pr_requirements': {'repository': 'example/repo', 'pullRequest': 90, 'repair': True,
                                       'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': False}}
        helper.run_sequence([assigned_clone(), clone, helper.result('partial', remaining=['Run tests'])], role=role, run_context=context)
        self.assertEqual((self.root / 'another/version.txt').read_text(), 'review')

    def test_nondefault_commit_is_checked_out_and_verified(self):
        result = self.clone(self.sha)
        self.assertEqual((self.root / 'checkout/version.txt').read_text(), 'review')
        head = subprocess.check_output(['git', '-C', str(self.root / 'checkout'),
                                        'rev-parse', 'HEAD'], text=True).strip()
        self.assertEqual(head, self.sha)
        self.assertIn('verified_commit=' + self.sha, result)

    def test_existing_checkout_is_reused_at_the_requested_revision_without_changing_files(self):
        from popot_agents.work_evidence import observe_tool_result

        self.clone(self.sha)
        file = self.root / 'checkout/version.txt'
        file.write_text('keep unpublished edits')
        result = self.clone(self.sha)
        self.assertIn('reused checkout at ', result)
        self.assertEqual(file.read_text(), 'keep unpublished edits')
        receipt = observe_tool_result('git_clone', {'commit_sha': self.sha}, result, 'reuse')
        self.assertEqual(receipt['revision'], self.sha)
        self.assertNotIn('workingTreeClean', receipt)
        arguments = {'url': 'https://example.com/repo.git', 'directory': 'checkout'}
        unpinned = tools.execute_tool('git_clone', arguments, ['git_clone'])
        self.assertIn(f'local_head={self.sha} (not fetched)', unpinned)
        self.assertIsNone(observe_tool_result('git_clone', arguments, unpinned, 'unpinned'))

    def test_existing_checkout_is_rejected_if_origin_or_revision_differs(self):
        self.clone(self.sha)
        main_sha = self.git('rev-parse', 'main').strip()
        with self.assertRaisesRegex(tools.ToolInputError, 'different HEAD'):
            self.clone(main_sha)
        with patch.object(tools, '_public_url', return_value='https://example.com/another.git'):
            with self.assertRaisesRegex(tools.ToolInputError, 'different origin'):
                self.clone(self.sha)
        self.assertEqual((self.root / 'checkout/version.txt').read_text(), 'review')

    def test_existing_github_checkout_accepts_the_same_url_without_git_suffix(self):
        self.clone(self.sha)
        checkout = self.root / 'checkout'
        github_url = 'https://github.com/YauheniPo/popot-agents'
        subprocess.run(['git', 'remote', 'set-url', 'origin', github_url + '.git'], cwd=checkout, check=True)
        with patch.object(tools, '_public_url', return_value=github_url):
            self.assertIn('verified_commit=' + self.sha, self.clone(self.sha))

    def test_existing_directory_inside_another_checkout_is_not_reused(self):
        with patch.object(tools, 'WORKSPACE_ROOT', self.source):
            (self.source / 'checkout').mkdir()
            with self.assertRaisesRegex(tools.ToolInputError, 'not the root of a Git checkout'):
                self.clone(self.sha)

    def test_existing_checkout_without_head_or_time_is_not_reused(self):
        checkout = self.root / 'checkout'
        subprocess.run(['git', 'init', '-q', str(checkout)], check=True)
        subprocess.run(['git', 'remote', 'add', 'origin', self.source.as_uri()], cwd=checkout, check=True)
        with self.assertRaisesRegex(tools.ToolInputError, 'without a verified HEAD'):
            self.clone(self.sha)
        with self.assertRaisesRegex(tools.ToolExecutionError, 'timed out'):
            tools.execute_tool('git_clone', {'url': 'https://example.com/repo.git', 'directory': 'checkout'},
                               ['git_clone'], timeout_seconds=0)

    def test_handoff_from_pinned_clone_transfers_only_unpublished_work(self):
        from popot_agents.artifacts import collect_artifacts
        from popot_agents.repository_handoff import bundle_from_artifacts, capture_repository_artifacts

        self.clone(self.sha)
        self.assertFalse(capture_repository_artifacts(self.sha))
        checkout = self.root / 'checkout'
        (checkout / 'version.txt').write_text('local fix')
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.com',
                        'commit', '-qam', 'Local fix'], cwd=checkout, check=True)
        revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=checkout, text=True).strip()
        self.assertTrue(capture_repository_artifacts(revision))
        bundle = bundle_from_artifacts(collect_artifacts(self.root), revision)
        self.assertEqual(bundle['base_revision'], self.sha)
        self.git('fetch', str(self.root / 'artifacts/review-repository.bundle'), 'HEAD')
        self.assertEqual(self.git('show', 'FETCH_HEAD:version.txt'), 'local fix')

    def test_pr_head_readback_avoids_repacking_a_published_checkpoint(self):
        import random
        from popot_agents.repository_handoff import _bundle_limit
        from tests.test_agent_reliability import AgentReliabilityTests

        self.clone(self.sha)
        checkout = self.root / 'checkout'
        (checkout / 'version.txt').write_bytes(random.Random(9).randbytes(_bundle_limit() + 4096))
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.com',
                        'commit', '-qam', 'Publish fix'], cwd=checkout, check=True)
        subprocess.run(['git', 'push', '-q', 'origin', 'HEAD:review'], cwd=checkout, check=True)
        revision = self.git('rev-parse', 'review').strip()
        helper = AgentReliabilityTests()
        name = 'mcp__github__pull_request_read'
        arguments = {'method': 'get', 'owner': 'example', 'repo': 'repo', 'pullNumber': 63}
        read = {'tool_calls': [{'id': 'metadata', 'function': {
            'name': name, 'arguments': json.dumps(arguments)}}]}
        schema = {'server': 'github', 'native_name': 'pull_request_read', 'schema': {
            'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
        role = {'_ax_role': 'backend_engineer', 'tools': ['bash'], 'permissions': {'shell': True},
                'mcpServers': {'github': {}}}
        with patch('popot_agents.worker.mcp_client.discover_tools', return_value={name: schema}), \
             patch('popot_agents.worker.mcp_client.call_tool',
                   return_value=json.dumps({'head': {'sha': revision}})):
            for requested_pr, dirty in ((64, False), (63, False), (63, True)):
                if dirty:
                    (checkout / 'version.txt').write_text('uncommitted follow-up')
                with self.subTest(requested_pr=requested_pr, dirty=dirty):
                    _, state, _ = helper.run_sequence([read, helper.result('partial', remaining=['Check CI'])],
                        role=role, run_context={'authorization': [f'Verify https://github.com/example/repo/pull/{requested_pr}']})
                    outcome = state['outcome']
                    self.assertEqual(outcome['revision'], revision)
                    if requested_pr != 63:
                        self.assertEqual(outcome['reason'], 'artifact_export_failed')
                        self.assertIn('bundle exceeds', ' '.join(outcome['errors']))
                        self.assertIn('bundle exceeds', ' '.join(outcome['remaining_work']))
                    elif dirty:
                        self.assertIn('Commit tracked changes', ' '.join(outcome['errors']))
                    else:
                        self.assertEqual(outcome['errors'], [])
                        self.assertFalse(outcome.get('artifacts'))

    def test_verified_clone_revision_reaches_coordinator_acceptance_after_report_correction(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        helper = AgentReliabilityTests()
        clone = {'tool_calls': [{'id': 'clone', 'function': {'name': 'git_clone',
            'arguments': json.dumps({'url': 'https://example.com/repo.git',
                'directory': 'checkout', 'commit_sha': self.sha.upper()})}}]}
        _, child, _ = helper.run_sequence([clone, helper.result()],
            role={'name': 'backend_engineer', 'tools': ['git_clone']})
        children = {'a' * 16: {'sessionId': 'a' * 16, 'role': 'backend_engineer',
            'reportedAt': '2026-11-06T21:09:10Z', 'outcome': child['outcome']}}
        # Reviewer/QA inspected the same immutable source before the report was
        # reissued; the later producer only corrected report citations.
        for sid, role in [('b' * 16, 'code_reviewer'), ('c' * 16, 'qa_engineer')]:
            children[sid] = {'sessionId': sid, 'role': role, 'outcome': {
                'status': 'completed', 'revision': self.sha, 'evidence': ['source verified']},
                'observations': [{'kind': 'revision', 'revision': self.sha, 'status': 'observed',
                    'sourceSessionId': sid, 'revisionSource': 'pr_head',
                    'repository': 'example/repo', 'pullRequest': 47,
                    'observedAt': '2026-11-06T21:03:59Z'}]}
        state = {'messages': [{'role': 'user', 'content':
            'Diagnose https://github.com/example/repo/pull/47 without source changes'}],
            'outcome': {'status': 'partial'}, 'completed_delegations': children}
        _, state, _ = helper.run_sequence([helper.result()], state=state,
            role={'name': 'tech_lead', '_workflow_coordinator': True, 'tools': []},
            run_context={'authorization': [state['messages'][0]['content']]})
        self.assertEqual(state['outcome']['status'], 'completed', state['outcome'])
        self.assertEqual(child['outcome']['revision'], self.sha)
        self.assertEqual(state['outcome']['revision'], self.sha)
        receipt = child['tool_evidence'][0]
        self.assertEqual(receipt['tool'], 'git_clone')
        self.assertNotIn('revisionSource', receipt)

    def test_missing_commit_does_not_leave_default_branch_source(self):
        with self.assertRaises(tools.ToolExecutionError):
            self.clone('a' * 40)
        self.assertFalse((self.root / 'checkout/version.txt').exists())

    def test_invalid_sha_is_rejected_before_any_command(self):
        for sha in ('main', 'abc123', '--upload-pack=bad', None, 123):
            with self.subTest(sha=sha), patch.object(tools, '_run_command') as command:
                with self.assertRaisesRegex(tools.ToolInputError, 'commit_sha'):
                    self.clone(sha)
                command.assert_not_called()

    def test_failed_checkout_never_reports_verified_success(self):
        with patch.object(tools, '_run_command', side_effect=[
                'exit_code=0\n', 'exit_code=0\n', 'exit_code=1\ncheckout failed']) as command:
            with self.assertRaises(tools.ToolExecutionError):
                self.clone(self.sha)
            self.assertEqual(command.call_count, 3)

    def test_head_mismatch_never_reports_verified_success(self):
        with patch.object(tools, '_run_command', side_effect=[
                'exit_code=0\n'] * 3 + ['exit_code=0\n' + 'b' * 40]):
            with self.assertRaisesRegex(tools.ToolExecutionError, 'HEAD does not match'):
                self.clone(self.sha)

    def test_process_timeout_returns_a_recoverable_unverified_checkout_error(self):
        with patch.object(tools, '_run_command', side_effect=RuntimeError('command timed out')):
            with self.assertRaisesRegex(tools.ToolExecutionError, 'unverified'):
                self.clone(self.sha)

    def test_clone_steps_share_one_deadline(self):
        with patch.object(tools.time, 'monotonic', side_effect=[0, 1, 10]), \
                patch.object(tools, '_run_command', return_value='exit_code=0\n') as command:
            with self.assertRaisesRegex(tools.ToolExecutionError, 'timed out'):
                tools.execute_tool('git_clone', {'url': 'https://example.com/repo.git',
                    'directory': 'checkout', 'commit_sha': self.sha}, ['git_clone'], timeout_seconds=10)
            command.assert_called_once()
            self.assertEqual(command.call_args.kwargs['timeout'], 9)
