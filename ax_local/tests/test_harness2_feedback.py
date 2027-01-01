import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ax_local.api.harness2_feedback import ReflectionQueue
from popot_agents.worker.harness2 import recall_lesson, verified_trial


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runner = SimpleNamespace(base_url='http://proxy.test/v1', model='solver', harness2_environment={
            'HARNESS2_IMPROVER_MODEL': 'ax-free', 'HARNESS2_IMPROVER_PROFILE': 'omniroute_free',
            'HARNESS2_MODEL_PARAMETERS_JSON': '{}', 'HARNESS2_PROXY_TOKEN': 'private-proxy'})
        self.client = Mock()
        self.memory = SimpleNamespace(enabled=True, client=self.client, dataset='project', role='engineer',
                                      task='Check pagination.', scope_changed=False)
        self.receipt = dict(kind='checks', source='tool_result', tool='run_checks', status='passed', exitCode=0,
                            revision='a'*40, outputSha256='b'*64, workingTreeClean=True)
        self.session = SimpleNamespace(tool_evidence=[self.receipt], child_checks=lambda: [],
                                       current_revision=lambda: 'a'*40, memory=self.memory)
        self.trial = dict(cycle='c'*32, fingerprint='d'*64, guidance='Test the zero boundary.', depth='light')
        self.outcome = {'status': 'completed', 'errors': []}
        self.role = {'_ax_role': 'engineer', 'harness2': {'enabled': True},
                     'mcpServers': {'cognee': {'tools': ['remember', 'recall']}}}

    def test_only_confirmed_current_revision_is_promoted(self):
        self.assertIsNotNone(verified_trial(self.session, self.trial, self.outcome))
        for status in ('partial', 'blocked', 'failed'):
            self.assertIsNone(verified_trial(self.session, self.trial, {'status': status}))
        for invalid in ({'revision': 'e'*40}, {'workingTreeClean': False}, {'status': 'failed'},
                        {'source': 'model'}, {'exitCode': 1}):
            self.session.tool_evidence = [{**self.receipt, **invalid}]
            self.assertIsNone(verified_trial(self.session, self.trial, self.outcome))

    def test_queue_survives_restart_and_returns_before_model_and_cognee(self):
        pending = verified_trial(self.session, self.trial, self.outcome)
        first = ReflectionQueue(self.directory, self.runner, self.client)
        first.submit(pending, self.role, 'project')
        self.assertEqual(len(list(self.directory.glob('*.json'))), 1)
        self.assertNotIn('private-proxy', next(self.directory.glob('*.json')).read_text())
        entered, release, saved = threading.Event(), threading.Event(), threading.Event()
        def infer(*args, **kwargs):
            entered.set()
            release.wait(4)
            return {'content': '{"cue":"Pagination", "lesson":"Test exact multiples."}'}
        self.client.remember.side_effect = lambda *a: saved.set()
        queue = ReflectionQueue(self.directory, self.runner, self.client)
        with patch('ax_local.api.harness2_feedback.PlanningClient.__call__', side_effect=infer):
            queue.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(saved.is_set())
                release.set()
                self.assertTrue(saved.wait(2))
            finally:
                release.set()
                queue.close()
        record, dataset = self.client.remember.call_args.args
        self.client.recall.return_value = {'hits': [{'raw': {'external_metadata': {
            'popot_memory': {'record': json.loads(record)}}}}]}
        self.assertEqual(recall_lesson(self.memory, 'd'*64)['lesson'], 'Test exact multiples.')
        self.assertEqual(self.client.recall.call_args.args[1], dataset)
        self.assertFalse(recall_lesson(self.memory, 'f'*64))
        self.memory.role = 'other'
        self.assertFalse(recall_lesson(self.memory, 'd'*64))
        self.memory.role = 'engineer'
        self.memory.dataset = 'other-project'
        self.assertFalse(recall_lesson(self.memory, 'd'*64))
        self.assertEqual(list(self.directory.glob('*.json')), [])

    def test_no_project_switch_or_write_without_permission(self):
        pending = verified_trial(self.session, self.trial, self.outcome)
        queue = ReflectionQueue(self.directory, self.runner, self.client)
        queue.submit(pending, self.role, 'different')
        queue.submit(pending, {**self.role, 'mcpServers': {}}, 'project')
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_worker_feedback_is_private_and_bound_to_server_scope(self):
        from ax_local.api.ax_runner import AxChat
        from popot_agents.worker.session_worker import _add_result_details

        job = verified_trial(self.session, self.trial, self.outcome)
        state = {'harness2_feedback': job, 'outcome': self.outcome}
        reply = {'answer': 'OK'}
        _add_result_details(reply, {'result_details': True}, state)
        self.assertNotIn('harness2_feedback', state)
        self.runner.delegation = None
        self.runner.remote = Mock(return_value=reply)
        self.runner.harness2_feedback = ReflectionQueue(self.directory, self.runner, self.client)
        chat = AxChat(self.runner, 'popot-chat-aaaaaaaaaaaaaaaa', 30, launch={'env': {
            'COGNEE_PASSWORD': 'private', 'HARNESS_ROLE_JSON': json.dumps(self.role)}})
        self.assertNotIn('harness2_feedback', chat.send('[project:other] Run checks.'))
        self.assertFalse(list(self.directory.iterdir()))
        self.assertNotIn('harness2_feedback', chat.send('[project:project] Run checks.'))
        self.assertEqual(len(list(self.directory.glob('*.json'))), 1)

    def test_saved_reflection_never_logs_untrusted_job_fields(self):
        queue = ReflectionQueue(self.directory, self.runner, self.client)
        path = self.directory / 'job.json'
        path.write_text(json.dumps({'role': 'engineer\nforged entry', 'dataset': 'project'}))
        with patch.object(queue, '_reflect', return_value={'lesson': 'test'}), \
                self.assertLogs('ax_local.api.harness2_feedback', 'INFO') as logs:
            queue._process(path)
        self.assertEqual([record.getMessage() for record in logs.records], ['harness2_reflection_saved'])

    def test_uncertain_cognee_write_is_not_replayed(self):
        queue = ReflectionQueue(self.directory, self.runner, self.client)
        queue.submit(verified_trial(self.session, self.trial, self.outcome), self.role, 'project')
        self.client.remember.side_effect = TimeoutError()
        pending = next(self.directory.glob('*.json'))
        with patch.object(queue, '_reflect', return_value={'lesson': 'test'}), self.assertRaises(TimeoutError):
            queue._process(pending)
        self.assertFalse(list(self.directory.glob('*.json')))
        self.assertEqual(len(list(self.directory.glob('*.sending'))), 1)

    def test_consumer_expires_old_jobs_and_leaves_rejected_writes_unconfirmed(self):
        queue = ReflectionQueue(self.directory, self.runner, self.client)
        expired = self.directory / 'expired.json'
        expired.touch()
        os.utime(expired, (0, 0))
        pending = self.directory / 'pending.json'
        pending.write_text(json.dumps({'dataset': 'project'}))
        deferred = self.directory / 'deferred.json'
        deferred.write_text(pending.read_text())
        self.client.remember.return_value = {'status': 'failed'}

        def entries():
            yield expired
            yield pending
            yield pending.with_suffix('.sending')
            queue.close()
            yield deferred

        with patch.object(Path, 'iterdir', return_value=entries()), \
                patch.object(queue, '_reflect', return_value={'lesson': 'test'}), \
                self.assertLogs('ax_local.api.harness2_feedback', 'WARNING') as logs:
            queue._run()
        self.assertFalse(expired.exists())
        self.assertTrue(pending.with_suffix('.sending').exists())
        self.assertTrue(deferred.exists())
        self.client.remember.assert_called_once()
        self.assertEqual(logs.records[0].getMessage(), 'harness2_reflection_failed error_type=RuntimeError')

    def test_latest_failed_check_and_an_inconsistent_final_revision_prevent_learning(self):
        self.session.tool_evidence.append({**self.receipt, 'status': 'failed', 'observedAt': '2026-01-02'})
        self.assertIsNone(verified_trial(self.session, self.trial, self.outcome))
        self.session.tool_evidence.pop()
        self.assertIsNone(verified_trial(self.session, self.trial, {**self.outcome, 'revision': 'f'*40}))

    def test_malformed_or_unavailable_memory_is_optional(self):
        self.client.recall.side_effect = [OSError('unavailable'), {'hits': [{'raw': 'bad'}]}]
        for _ in range(2):
            self.assertEqual(recall_lesson(self.memory, 'd'*64), {})

    def test_invalid_guidance_and_untrusted_paths_never_enter_the_outbox(self):
        queue = ReflectionQueue(self.directory, self.runner, self.client)
        pending = verified_trial(self.session, self.trial, self.outcome)
        for changes in ({'cycle': '../not-a-cycle'}, {'guidance': '[REDACTED]'}, {'guidance': 'x' * 1501},
                        {'fingerprint': 'unknown'}, {'revision': 'HEAD'}):
            queue.submit({**pending, **changes}, self.role, 'project')
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_failed_generation_has_a_bounded_retry_after_restart(self):
        pending = verified_trial(self.session, self.trial, self.outcome)
        queue = ReflectionQueue(self.directory, self.runner, self.client)
        queue.submit(pending, self.role, 'project')
        path = next(self.directory.glob('*.json'))
        with patch.object(queue, '_reflect', side_effect=TimeoutError) as generate:
            for _ in range(2):
                with self.assertRaises(TimeoutError):
                    queue._process(path)
            queue._process(path)
            self.assertEqual(generate.call_count, 2)
        self.assertFalse(path.exists())
        self.client.remember.assert_not_called()

    def test_malformed_lessons_and_superseded_model_are_discarded(self):
        pending = verified_trial(self.session, self.trial, self.outcome)
        queue = ReflectionQueue(self.directory, self.runner, self.client)
        for reply in ({'tool_calls': [{}]}, {'content': 'plain text'}, {'content': '[]'}, {'content': '{}'},
                      {'content': '{"cue":"code","lesson":"[REDACTED]"}'}):
            queue.submit(pending, self.role, 'project')
            with patch('ax_local.api.harness2_feedback.PlanningClient.__call__', return_value=reply):
                queue._process(next(self.directory.glob('*.json')))
        queue.submit(pending, self.role, 'project')
        self.runner.model = 'changed'
        with patch('ax_local.api.harness2_feedback.PlanningClient.__call__') as generate:
            queue._process(next(self.directory.glob('*.json')))
        generate.assert_not_called()
        self.client.remember.assert_not_called()
        self.assertFalse(list(self.directory.iterdir()))
