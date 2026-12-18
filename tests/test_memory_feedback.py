"""AX automatic feedback uses a bounded, single-session Cognee operation."""
import json
import os
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from memory.feedback import feedback_status, schedule_feedback


class FeedbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cache = SimpleNamespace(set_value=AsyncMock(), get_value=AsyncMock())
        self.improve = AsyncMock()
        self.auto_improve = Mock(return_value=True)
        self.enterContext(patch.dict(sys.modules, {
            'cognee.infrastructure.databases.cache.get_cache_engine': SimpleNamespace(get_cache_engine=lambda: self.cache),
            'cognee.api.v1.remember.auto_improve_debounce': SimpleNamespace(auto_improve_enabled=self.auto_improve),
            'cognee.api.v1.improve': SimpleNamespace(improve=self.improve),
        }))
        self.enterContext(patch.dict(os.environ, LLM_API_KEY='fixture'))
        self.manager = Mock()
        self.user = SimpleNamespace(id='owner')
        self.payload = SimpleNamespace(session_id='turn', outcome='completed', reason='', memories_saved=0,
                                       tools=[SimpleNamespace(name='bash')])
        self.tasks = Mock()

    def status(self):
        key, value = self.cache.set_value.call_args.args
        self.assertEqual(key, 'popot-memory:owner:project:turn:feedback')
        return json.loads(value)

    async def schedule(self):
        await schedule_feedback(self.tasks, self.payload, self.user, 'project', self.manager)

    async def test_cognee_auto_improve_switch_also_controls_ax_terminal_events(self):
        self.auto_improve.return_value = False
        await self.schedule()
        self.assertEqual(self.status(), {'state': 'disabled'})
        self.tasks.add_task.assert_not_called()

    async def test_no_paid_call_for_partial_cancelled_or_memory_only_turn_or_without_key(self):
        for outcome, reason, tool, key, expected in (
                ('blocked', 'inspection_loop', 'bash', 'fixture', 'skipped'),
                ('partial', 'child_pending', 'bash', 'fixture', 'skipped'),
                ('failed', 'cancelled', 'bash', 'fixture', 'skipped'),
                ('completed', '', 'cognee.recall', 'fixture', 'skipped'),
                ('completed', '', 'bash', '', 'disabled')):
            self.payload.outcome, self.payload.reason = outcome, reason
            self.payload.tools[0].name = tool
            with patch.dict(os.environ, LLM_API_KEY=key):
                await self.schedule()
            self.assertEqual(self.status()['state'], expected)
        self.tasks.add_task.assert_not_called()

    async def test_already_captured_turn_does_not_create_a_second_document(self):
        self.payload.memories_saved = 1
        await self.schedule()
        self.assertEqual(self.status()['state'], 'skipped')
        self.tasks.add_task.assert_not_called()

    async def test_feedback_runs_after_response_and_only_in_the_current_project_and_turn(self):
        extraction = SimpleNamespace(stage='extract_agent_context', status='completed', counts={'lessons': 2})
        distill = SimpleNamespace(stage='distill_sessions', status='completed', counts={'documents': 1})
        stages = {s.stage: s for s in (extraction, distill)}
        self.improve.return_value = SimpleNamespace(status='completed', stages=list(stages.values()),
                                                   stage=stages.get)
        await self.schedule()
        self.assertEqual(self.status()['state'], 'running')
        self.improve.assert_not_awaited()
        task, *args = self.tasks.add_task.call_args.args
        await task(*args)
        self.improve.assert_awaited_once_with(dataset='project', user=self.user, session_ids=['turn'],
                                             review_conflicts=False, build_global_context_index=False)
        self.assertEqual(self.status(), {'state': 'completed', 'lessons': 2, 'documents': 1})

    async def test_failed_stage_and_transport_error_are_reported_without_private_details(self):
        await self.schedule()
        task, *args = self.tasks.add_task.call_args.args
        self.improve.return_value = SimpleNamespace(status='errored', stage=Mock(),
            stages=[SimpleNamespace(stage='distill_sessions', status='errored', error='private text')])
        await task(*args)
        self.assertEqual(self.status(), {'state': 'failed', 'stage': 'distill_sessions'})
        self.improve.side_effect = TimeoutError('secret')
        await task(*args)
        self.assertEqual(self.status(), {'state': 'failed', 'stage': 'TimeoutError'})

    async def test_interrupted_job_does_not_keep_dashboard_polling_forever(self):
        self.cache.get_value.return_value = json.dumps({'state': 'running', 'started': time.time() - 150})
        self.assertEqual(await feedback_status(self.cache, 'turn'), {'state': 'unconfirmed'})
