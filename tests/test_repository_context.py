"""Workers receive guidance from their own checkout during each turn."""
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from popot_agents import tools
from popot_agents.runtime_config import RUNTIME
from popot_agents.worker import file_worker
from popot_agents.worker.pi_session import run_session


class RepositoryContextTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        self.requests = []
        self.model_timeouts = []

    def repository(self, name='repo', **documents):
        root = self.workspace / name
        (root / '.git').mkdir(parents=True)
        for name, content in documents.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8')
        return root

    def run_turn(self, responses=None, *, allowed=None, state=None, timeout_seconds=None,
                 model_delay=0.0, model_error=None):
        if responses is None:
            responses = [{'content': 'done'}]
        responses = iter(responses)

        def model_response(call, **kwargs):
            self.requests.append(json.loads(call.data))
            self.model_timeouts.append(kwargs.get('timeout'))
            if model_delay:
                time.sleep(model_delay)
            if model_error is not None:
                raise model_error
            return io.BytesIO(json.dumps({'choices': [{'message': next(responses)}]}).encode())

        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1',
                                    'HARNESS_MODEL': 'fake'}, clear=True), \
             patch.object(tools, 'WORKSPACE_ROOT', self.workspace), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=model_response):
            return run_session('work on the repository', {
                'instructions': 'Keep the role permissions.',
                'tools': ['read_file'] if allowed is None else allowed,
                'max_tool_rounds': 3}, state=state, timeout_seconds=timeout_seconds)

    @staticmethod
    def context(request):
        return '\n'.join(message.get('content', '') for message in request['messages'])

    def test_workspace_guidance_and_adr_paths_reach_the_model(self):
        self.repository(**{
            'AGENTS.md': 'REPO_RULES: use the local checks.',
            'CLAUDE.md': 'REPO_CLAUDE: preserve contracts.',
            'GLOSSARY.md': 'REPO_TERMS: a session outlives a worker.',
            'GLOSSARY-MAP.md': 'REPO_MAP: read the relevant context.',
            'docs/agents/domain.md': 'REPO_DOMAIN: inspect relevant decisions.',
            'docs/adr/0001-choice.md': 'UNRELATED_ADR_BODY'})
        self.run_turn()
        context = self.context(self.requests[0])
        for marker in ('REPO_RULES', 'REPO_CLAUDE', 'REPO_TERMS', 'REPO_MAP', 'REPO_DOMAIN'):
            self.assertIn(marker, context)
        self.assertIn('docs/adr/0001-choice.md', context)
        self.assertNotIn('UNRELATED_ADR_BODY', context)
        self.assertIn('Keep the role permissions.', context)
        self.assertEqual([tool['function']['name'] for tool in self.requests[0]['tools']], ['read_file'])

    def test_stable_checkout_is_loaded_once_per_turn(self):
        from tests.test_harness_loops import tool_call

        self.repository(**{'AGENTS.md': 'WORKSPACE_RULES'})
        reads = [{'tool_calls': [tool_call(str(i), 'read_file', {'path': '.'})]} for i in range(2)]
        with patch('popot_agents.worker.turn_request.read_repository_context',
                   wraps=tools.read_repository_context) as discover:
            self.run_turn([*reads, {'content': 'done'}])
        discover.assert_called_once()
        for body in self.requests:
            self.assertEqual(self.context(body).count('WORKSPACE_RULES'), 1)

    def test_writing_guidance_refreshes_the_checkout_in_the_same_turn(self):
        from tests.test_harness_loops import tool_call

        self.repository(**{'AGENTS.md': 'ORIGINAL_RULES'})
        write = tool_call('rules', 'write_file', {'path': 'repo/AGENTS.md', 'content': 'UPDATED_RULES'})
        self.run_turn([{'tool_calls': [write]}, {'content': 'done'}], allowed=['read_file', 'write_file'])
        self.assertIn('ORIGINAL_RULES', self.context(self.requests[0]))
        self.assertNotIn('ORIGINAL_RULES', self.context(self.requests[1]))
        self.assertIn('UPDATED_RULES', self.context(self.requests[1]))

    def test_clone_guidance_is_available_on_the_next_model_request(self):
        clone = {'tool_calls': [{'id': 'clone', 'type': 'function', 'function': {
            'name': 'git_clone', 'arguments': json.dumps({
                'url': 'https://github.com/example/repo.git', 'directory': 'repo'})}}]}

        def checkout(*args, **kwargs):
            self.repository(**{'AGENTS.md': 'FRESH_CHECKOUT_RULES'})
            return 'exit_code=0\n'

        with patch.object(tools, '_run_command', side_effect=checkout) as command:
            self.run_turn([clone, {'content': 'done'}], allowed=['git_clone', 'read_file'])
        command.assert_called_once()
        self.assertNotIn('FRESH_CHECKOUT_RULES', self.context(self.requests[0]))
        self.assertIn('FRESH_CHECKOUT_RULES', self.context(self.requests[1]))

    def test_resumed_checkpoint_reads_current_guidance_without_retaining_old_context(self):
        root = self.repository(**{'AGENTS.md': 'OLD_WORKSPACE_RULES'})
        state = {}
        report = {'content': json.dumps({'status': 'partial', 'answer': 'continue',
            'evidence': [], 'remaining_work': ['inspect the implementation'], 'errors': []})}
        self.run_turn([report], state=state)
        self.assertIn('OLD_WORKSPACE_RULES', self.context(self.requests[0]))
        self.assertNotIn('OLD_WORKSPACE_RULES', json.dumps(state))
        self.assertTrue(state['messages'])
        (root / 'AGENTS.md').write_text('CURRENT_WORKSPACE_RULES', encoding='utf-8')
        self.run_turn([report], state=state)
        self.assertIn('CURRENT_WORKSPACE_RULES', self.context(self.requests[-1]))
        self.assertNotIn('OLD_WORKSPACE_RULES', self.context(self.requests[-1]))

    def test_empty_workspace_never_imports_the_service_checkout(self):
        with tempfile.TemporaryDirectory() as service:
            (Path(service) / '.git').mkdir()
            (Path(service) / 'AGENTS.md').write_text('SERVICE_REPO_ONLY', encoding='utf-8')
            previous = Path.cwd()
            try:
                os.chdir(service)
                self.run_turn()
            finally:
                os.chdir(previous)
        self.assertNotIn('SERVICE_REPO_ONLY', self.context(self.requests[0]))

    def test_multiple_checkouts_are_listed_without_mixing_their_documents(self):
        self.repository('alpha', **{'AGENTS.md': 'ALPHA_ONLY_RULES'})
        self.repository('beta', **{'AGENTS.md': 'BETA_ONLY_RULES'})
        self.run_turn()
        context = self.context(self.requests[0])
        for name in ('alpha', 'beta'):
            self.assertIn(name, context)
        self.assertNotIn('ALPHA_ONLY_RULES', context)
        self.assertNotIn('BETA_ONLY_RULES', context)

    def test_inaccessible_sibling_does_not_hide_readable_repository(self):
        self.repository(**{'AGENTS.md': 'READABLE_REPOSITORY_RULES'})
        inaccessible = self.workspace / 'private-output'
        inaccessible.mkdir(mode=0o700)
        inaccessible.chmod(0)
        try:
            self.assertEqual(self.run_turn(), 'done')
        finally:
            inaccessible.chmod(0o700)
        context = self.context(self.requests[0])
        self.assertIn('READABLE_REPOSITORY_RULES', context)
        self.assertIn('private-output', context)
        self.assertIn('PermissionError', context)

    def test_unreadable_workspace_returns_a_discovery_error(self):
        with patch.object(file_worker, 'WORKSPACE_ROOT', self.workspace), \
             patch.object(Path, 'iterdir', side_effect=PermissionError):
            context = file_worker.repository_context()
        self.assertEqual(context['discovery_errors'], {'.': 'PermissionError'})

    def test_discovery_errors_are_bounded(self):
        for index in range(33):
            (self.workspace / f'private-{index}').mkdir()
        exists = Path.exists

        def inspect(path):
            if path.name == '.git' and path.parent.name.startswith('private-'):
                raise PermissionError
            return exists(path)

        with patch.object(file_worker, 'WORKSPACE_ROOT', self.workspace), \
             patch.object(Path, 'exists', inspect):
            context = file_worker.repository_context()
        self.assertEqual(len(context['discovery_errors']), 32)
        self.assertTrue(context['discovery_errors_truncated'])

    def test_root_checkout_is_not_confused_with_a_nested_checkout(self):
        self.repository('.', **{'AGENTS.md': 'WORKSPACE_ROOT_RULES'})
        self.repository('dependency', **{'AGENTS.md': 'DEPENDENCY_ONLY_RULES'})
        self.run_turn()
        context = self.context(self.requests[0])
        self.assertIn('WORKSPACE_ROOT_RULES', context)
        self.assertNotIn('DEPENDENCY_ONLY_RULES', context)

    def test_symlinked_documents_cannot_escape_the_checkout(self):
        root = self.repository()
        with tempfile.TemporaryDirectory() as outside:
            secret = Path(outside) / 'rules.md'
            secret.write_text('OUTSIDE_CHECKOUT_DATA', encoding='utf-8')
            (root / 'AGENTS.md').symlink_to(secret)
            self.run_turn()
        context = self.context(self.requests[0])
        self.assertNotIn('OUTSIDE_CHECKOUT_DATA', context)
        self.assertIn('AGENTS.md', context)
        self.assertIn('outside', context)

    def test_large_documents_are_bounded_and_explicitly_truncated(self):
        self.repository(**{'AGENTS.md': 'LARGE_RULES_START\n' + 'x' * 100000 + '\nLARGE_RULES_END'})
        self.run_turn()
        context = self.context(self.requests[0])
        self.assertIn('LARGE_RULES_START', context)
        self.assertNotIn('LARGE_RULES_END', context)
        self.assertIn('"truncated": true', context)
        self.assertLess(len(context), tools.MAX_TOOL_OUTPUT + 6000)

    def test_broken_guidance_links_do_not_hide_readable_documents(self):
        root = self.repository(**{'GLOSSARY.md': 'READABLE_DOMAIN_TERMS'})
        (root / 'AGENTS.md').symlink_to('AGENTS.md')
        (root / 'docs').mkdir()
        (root / 'docs/adr').symlink_to('adr')
        self.run_turn()
        context = self.context(self.requests[0])
        self.assertIn('READABLE_DOMAIN_TERMS', context)
        self.assertIn('AGENTS.md', context)
        self.assertIn('docs/adr', context)
        self.assertIn('"error":', context)

    def test_roles_without_workspace_read_capabilities_receive_no_documents(self):
        self.repository(**{'AGENTS.md': 'FILE_READER_ONLY'})
        self.run_turn(allowed=['calculate'])
        self.assertNotIn('FILE_READER_ONLY', self.context(self.requests[0]))

    def test_guidance_read_timeout_does_not_fail_the_coordination_turn(self):
        self.repository(**{'AGENTS.md': 'UNREACHABLE_GUIDANCE'})
        timeout = subprocess.TimeoutExpired('file_worker.py', 0.001)
        with patch.object(tools, '_file_action', side_effect=timeout) as guidance:
            self.assertEqual(self.run_turn(), 'done')
        self.assertEqual(len(self.requests), 1)
        guidance.assert_called_once()
        context = self.context(self.requests[0])
        self.assertNotIn('UNREACHABLE_GUIDANCE', context)
        self.assertIn('Keep the role permissions.', context)

    def test_near_deadline_coordination_turn_returns_partial_answer_without_guidance_read(self):
        self.repository(**{'AGENTS.md': 'LATE_GUIDANCE'})
        timeout = subprocess.TimeoutExpired('file_worker.py', 0.001)
        with patch.object(tools, '_file_action', side_effect=timeout) as guidance:
            answer = self.run_turn(timeout_seconds=2)
        self.assertTrue(answer.startswith('Partial result: the model request failed'), answer)
        guidance.assert_not_called()
        self.assertEqual(self.requests, [])

    def slow_guidance(self, action, arguments, timeout_seconds=None, **options):
        """A real child process that outlives its slice, so the timeout is wall-clock."""
        self.guidance_timeouts.append(timeout_seconds)
        subprocess.run(['sleep', '10'], timeout=timeout_seconds, check=False)
        return '{}'

    def test_slow_guidance_read_keeps_the_model_request_reserve(self):
        self.repository(**{'AGENTS.md': 'SLOW_GUIDANCE_MARKER'})
        self.guidance_timeouts = []
        started = time.monotonic()
        with patch.dict(RUNTIME['model'], final_answer_reserve_seconds=2, final_answer_reserve_divisor=3), \
             patch.dict(RUNTIME['timeouts'], min_turn_seconds=2, file_action_seconds=10), \
             patch.object(tools, '_file_action', side_effect=self.slow_guidance):
            answer = self.run_turn(timeout_seconds=6)
        elapsed = time.monotonic() - started
        self.assertEqual(answer, 'done')
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(self.guidance_timeouts)
        # The read gets a bounded slice instead of the whole budget:
        # coordination turn - final-answer reserve - minimum model request - handshake slack.
        self.assertLessEqual(max(self.guidance_timeouts), 1.05)
        self.assertGreaterEqual(elapsed, 0.8)
        self.assertLess(elapsed, 4.0)
        self.assertNotIn('SLOW_GUIDANCE_MARKER', self.context(self.requests[0]))

    def test_coordination_turn_skips_guidance_when_no_slice_is_left(self):
        self.repository(**{'AGENTS.md': 'SKIPPED_GUIDANCE_MARKER'})
        self.guidance_timeouts = []

        def unexpected(action, arguments, timeout_seconds=None, **options):
            self.guidance_timeouts.append(timeout_seconds)
            raise AssertionError('guidance must not spend the model request reserve')

        with patch.dict(RUNTIME['model'], final_answer_reserve_seconds=1, final_answer_reserve_divisor=3), \
             patch.dict(RUNTIME['timeouts'], min_turn_seconds=2), \
             patch.object(tools, '_file_action', side_effect=unexpected):
            answer = self.run_turn(timeout_seconds=3)
        self.assertEqual(self.guidance_timeouts, [])
        self.assertEqual(len(self.requests), 1)
        # The whole remaining budget reaches the model instead of the auxiliary read.
        self.assertGreaterEqual(self.model_timeouts[0], 2.0)
        self.assertTrue(answer.startswith('Partial result:'), answer)
        self.assertIn('done', answer)
        self.assertNotIn('SKIPPED_GUIDANCE_MARKER', self.context(self.requests[0]))

    def test_model_answer_after_the_coordination_deadline_saves_a_partial_checkpoint(self):
        self.repository(**{'AGENTS.md': 'GUIDANCE'})
        state = {}
        started = time.monotonic()
        self.run_turn(state=state, timeout_seconds=4, model_delay=4.2)
        self.assertGreaterEqual(time.monotonic() - started, 4.0)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertTrue(state['messages'])

    def test_model_failure_after_the_coordination_deadline_saves_a_partial_checkpoint(self):
        self.repository(**{'AGENTS.md': 'GUIDANCE'})
        state = {}
        self.run_turn(state=state, timeout_seconds=4, model_delay=4.2,
                      model_error=TimeoutError('read timed out'))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'model_request_failed')
        self.assertIn('turn deadline exceeded', state['outcome']['errors'])
        self.assertTrue(state['messages'])

    def test_guidance_read_failures_leave_the_coordination_turn_running(self):
        self.repository(**{'AGENTS.md': 'FAILED_GUIDANCE_MARKER'})
        failures = {'timeout': subprocess.TimeoutExpired('file_worker.py', 1),
                    'tool_failure': tools.ToolExecutionError('exit_code=2'),
                    'os_error': OSError('checkout unavailable')}
        for name, failure in failures.items():
            with self.subTest(failure=name):
                self.requests.clear()

                def broken(action, arguments, timeout_seconds=None, **options):
                    raise failure

                with patch.object(tools, '_file_action', side_effect=broken):
                    self.assertEqual(self.run_turn(), 'done')
                self.assertEqual(len(self.requests), 1)
                self.assertNotIn('FAILED_GUIDANCE_MARKER', self.context(self.requests[0]))

    def test_non_json_guidance_leaves_the_coordination_turn_running(self):
        self.repository(**{'AGENTS.md': 'NON_JSON_GUIDANCE_MARKER'})
        with patch.object(tools, '_file_action', return_value='not json'):
            self.assertEqual(self.run_turn(), 'done')
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn('NON_JSON_GUIDANCE_MARKER', self.context(self.requests[0]))
