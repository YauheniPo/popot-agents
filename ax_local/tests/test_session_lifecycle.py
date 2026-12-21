import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ax_local.api.ax_runner import AxAgentRunner, AxChat
from ax_local.config import AX_CONFIG
from popot_agents.orchestrator.main import AgentRunError, ChatServer, create_server
from popot_agents.orchestrator import main as orchestrator
from popot_agents.orchestrator.session_store import SessionStore
from popot_agents.runtime_config import RUNTIME
from tests.test_chat import FakeChat
from tests import test_chat as chat_tests


class ParkedChat(FakeChat):
    idle_timeout_seconds = 7200

    def __init__(self, name, store, session_id):
        super().__init__(name)
        self.store = store
        self.session_id = session_id
        self.suspended = False
        self.suspend_count = 0
        self.resume_count = 0

    @property
    def status(self):
        return 'suspended' if self.suspended else 'running'

    def after_turn(self):
        self.assert_saved = self.store.get(self.session_id)['messages'][-1]['content']
        self.suspended = True
        self.suspend_count += 1

    def send(self, message):
        self.resume()
        return super().send(message)

    def resume(self):
        if self.suspended:
            self.resume_count += 1
            self.suspended = False


class SessionLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = SessionStore(self.directory.name)
        self.chats = []
        runner = SimpleNamespace(start_chat=self.start_chat, retain_session_history=True)
        with patch('popot_agents.orchestrator.main.ChatServer') as server_class:
            create_server({'test_agent': runner})
        self.handler = server_class.call_args.args[1]
        self.locks = {}
        self.server = SimpleNamespace(
            store=self.store, live={}, live_lock=threading.RLock(),
            session_lock=lambda sid: self.locks.setdefault(sid, threading.RLock()),
            pending_expired=set(),
            idle_seconds=900, last_prune=time.monotonic(),
        )

    def start_chat(self, session_id, role_config=None):
        chat = ParkedChat('worker-' + session_id, self.store, session_id)
        self.chats.append(chat)
        return chat

    def post(self, payload):
        return chat_tests.TaskSessionTests._post_to_handler(self.handler, self.server, payload)

    def test_answer_is_saved_before_suspend_and_followup_resumes_same_worker(self):
        status, first = self.post({'agent': 'test_agent', 'message': 'first task'})
        self.assertEqual(status, 200)
        chat = self.chats[0]
        self.assertTrue(chat.suspended)
        self.assertEqual(chat.assert_saved, first['answer'])
        status, second = self.post({'sessionId': first['sessionId'], 'message': 'continue'})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.chats), 1)
        self.assertEqual(chat.resume_count, 1)
        self.assertEqual(chat.suspend_count, 2)
        self.assertEqual(second['answer'], 'turn 2')

    def test_worker_survives_previous_idle_timeout_and_expires_at_two_hours(self):
        _, first = self.post({'agent': 'test_agent', 'message': 'first task'})
        sid = first['sessionId']
        record = self.server.live[sid]
        with patch('popot_agents.orchestrator.main.time.monotonic', return_value=10000):
            record.last_used = 10000 - 901
            ChatServer.service_actions(self.server)
            self.assertFalse(self.chats[0].closed)
            record.last_used = 10000 - 7200
            ChatServer.service_actions(self.server)
        self.assertTrue(self.chats[0].closed)
        self.assertNotIn(sid, self.server.live)
        self.assertIsNotNone(self.store.get(sid))
        status, second = self.post({'sessionId': sid, 'message': 'continue after expiry'})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.chats), 2)
        self.assertEqual(self.chats[1].restored, [
            {'role': 'user', 'content': 'first task'},
            {'role': 'assistant', 'content': 'turn 1'},
        ])
        self.assertEqual(second['answer'], 'turn 2')
        self.assertTrue(self.chats[1].suspended)

    def test_followup_enforces_expiry_even_before_janitor_runs(self):
        _, first = self.post({'agent': 'test_agent', 'message': 'first task'})
        sid = first['sessionId']
        self.server.live[sid].last_used = time.monotonic() - 7201
        status, _ = self.post({'sessionId': sid, 'message': 'continue'})
        self.assertEqual(status, 200)
        self.assertTrue(self.chats[0].closed)
        self.assertEqual(self.chats[0].resume_count, 0)
        self.assertEqual(len(self.chats), 2)
        self.assertTrue(self.chats[1].restored)

    def test_failed_resume_restores_history_and_sends_next_turn_once(self):
        _, first = self.post({'agent': 'test_agent', 'message': 'first task'})
        sid = first['sessionId']
        original = self.chats[0]
        with patch.object(original, 'resume', side_effect=AgentRunError('snapshot failed')), \
             patch.object(original, 'send', wraps=original.send) as old_send:
            status, second = self.post({'sessionId': sid, 'message': 'continue'})
        self.assertEqual(status, 200, second)
        self.assertTrue(original.closed)
        old_send.assert_not_called()
        self.assertEqual(len(self.chats), 2)
        self.assertEqual(self.chats[1].restored, [
            {'role': 'user', 'content': 'first task'},
            {'role': 'assistant', 'content': 'turn 1'},
        ])
        self.assertEqual(self.store.get(sid)['messages'], [
            {'role': 'user', 'content': 'first task'},
            {'role': 'assistant', 'content': 'turn 1'},
            {'role': 'user', 'content': 'continue'},
            {'role': 'assistant', 'content': 'turn 2'},
        ])

    def test_recoverable_snapshot_failure_keeps_worker_and_never_runs_a_turn(self):
        _, first = self.post({'agent': 'test_agent', 'message': 'first task'})
        sid = first['sessionId']
        original = self.chats[0]
        # A long approval wait exceeds the shorter idle timeout for failed resumes.
        self.server.live[sid].last_used -= 3600
        with patch.object(original, 'resume', side_effect=orchestrator.AgentResumeError('retry later')), \
             patch.object(original, 'send', wraps=original.send) as send:
            status, result = self.post({'sessionId': sid, 'message': 'continue'})
        self.assertEqual(status, 503, result)
        original.idle_timeout_seconds = 900
        ChatServer.service_actions(self.server)
        self.assertIn(sid, self.server.live)
        self.assertIs(self.server.live[sid].worker, original)
        self.assertFalse(original.closed)
        send.assert_not_called()
        self.assertEqual(len(self.chats), 1)
        self.assertEqual(len(self.store.get(sid)['messages']), 2)
        status, result = self.post({'sessionId': sid, 'message': 'continue'})
        self.assertEqual(status, 200, result)
        self.assertEqual(result['answer'], 'turn 2')

    def test_ax_history_remains_available_after_default_retention(self):
        _, first = self.post({'agent': 'test_agent', 'message': 'first task'})
        sid = first['sessionId']
        path = Path(self.directory.name) / (sid + '.json')
        saved = json.loads(path.read_text())
        saved['createdAt'] = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        path.write_text(json.dumps(saved))
        self.assertIsNotNone(self.store.get(sid))
        self.assertIsNone(self.store.expires_at(saved))
        self.assertNotIn(sid, self.store.prune_expired())

    def test_followup_marks_existing_session_history_persistent_immediately(self):
        _, first = self.post({'agent': 'test_agent', 'message': 'first task'})
        sid = first['sessionId']
        path = Path(self.directory.name) / (sid + '.json')
        saved = json.loads(path.read_text())
        saved['roleConfig'].pop('_retain_history')
        path.write_text(json.dumps(saved))
        self.server.live[sid].role_config = saved['roleConfig']
        status, _ = self.post({'sessionId': sid, 'message': 'continue'})
        self.assertEqual(status, 200)
        self.assertIsNone(self.store.expires_at(self.store.get(sid)))

    def test_expiry_does_not_close_session_owned_by_an_active_request(self):
        _, first = self.post({'agent': 'test_agent', 'message': 'first task'})
        sid = first['sessionId']
        self.server.live[sid].last_used = time.monotonic() - 7201
        held, release = threading.Event(), threading.Event()
        def own_session():
            with self.server.session_lock(sid):
                held.set()
                release.wait(3)
        thread = threading.Thread(target=own_session)
        thread.start()
        try:
            self.assertTrue(held.wait(2))
            ChatServer.service_actions(self.server)
            self.assertFalse(self.chats[0].closed)
        finally:
            release.set()
            thread.join(3)

    def test_expiry_applies_even_when_role_requests_unlimited_worker_lifetime(self):
        _, first = self.post({'agent': 'test_agent', 'message': 'first task'})
        sid = first['sessionId']
        self.server.live[sid].role_config['ttl_seconds'] = 0
        self.server.live[sid].last_used = time.monotonic() - 7201
        ChatServer.service_actions(self.server)
        self.assertTrue(self.chats[0].closed)
        self.assertIsNotNone(self.store.get(sid))

    def test_listing_suspended_session_reports_status_without_resuming(self):
        _, first = self.post({'agent': 'test_agent', 'message': 'first task'})
        handler = self.handler.__new__(self.handler)
        handler.path = '/chats'
        handler.server = self.server
        responses = []
        handler._reply = lambda status, result: responses.append((status, result))
        handler._get()
        self.assertEqual(responses[0][1]['chats'][0]['status'], 'suspended')
        handler._get_chat(first['sessionId'])
        self.assertEqual(responses[1][1]['status'], 'suspended')
        self.assertEqual(self.chats[0].resume_count, 0)


class RecordingWorkerPool:
    def __init__(self, error=None):
        self.acquired, self.released, self.error = [], [], error

    def acquire(self, name, **options):
        if self.error:
            raise self.error
        self.acquired.append(name)

    def release(self, name):
        self.released.append(name)


class AxLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.runner = AxAgentRunner(
            image='localhost:5001/worker@sha256:' + 'a' * 64,
            model='test', base_url='http://localhost:1/v1',
        )
        self.chat = AxChat(self.runner, 'popot-chat-0123456789abcdef', 12)
        self.runner.snapshot_mode = 'full'

    def test_multibyte_checkpoint_uses_same_limit_as_worker(self):
        checkpoint = {'messages': [{'content': chr(1103) * 40000}] * 35}
        with patch.object(self.runner, 'remote', return_value={'status': 'ok'}):
            self.chat.restore([], checkpoint=checkpoint)
        self.assertEqual(self.chat.get_checkpoint(), checkpoint)

    def test_publication_hold_outlives_a_day_without_extending_live_worker_timeout(self):
        self.chat.awaiting_user_input = True
        self.assertEqual(self.chat.idle_timeout_seconds, RUNTIME['sessions']['default_idle_seconds'])
        self.chat.suspended = True
        self.assertGreater(self.chat.idle_timeout_seconds, 24 * 3600)

    def test_only_confirmed_suspension_uses_long_snapshot_retention(self):
        self.assertEqual(self.chat.idle_timeout_seconds, RUNTIME['sessions']['default_idle_seconds'])
        self.chat.suspended = True
        self.assertEqual(self.chat.idle_timeout_seconds, AX_CONFIG['suspend_retention_seconds'])
        for issue in ('snapshot_unconfirmed', 'resume_failed'):
            with self.subTest(issue=issue):
                self.chat._snapshot_issue = issue
                self.assertEqual(self.chat.idle_timeout_seconds, RUNTIME['sessions']['default_idle_seconds'])

    def test_pool_failure_while_acquiring_releases_the_queue_reservation(self):
        self.runner.worker_pool = RecordingWorkerPool(error=RuntimeError('pool down'))
        deadline = time.monotonic() + 5
        with self.assertRaisesRegex(RuntimeError, 'pool down'):
            self.runner.start_chat('0123456789abcdef', deadline=deadline)
        self.assertEqual(self.runner.worker_queue.status()['active'], 0)

    def test_failed_workspace_start_releases_the_pooled_worker(self):
        self.runner.worker_pool = RecordingWorkerPool()
        deadline = time.monotonic() + 5
        with patch.object(self.runner, '_start_reserved_chat',
                          side_effect=RuntimeError('workspace failed')):
            with self.assertRaisesRegex(RuntimeError, 'workspace failed'):
                self.runner.start_chat('0123456789abcdef', deadline=deadline)
        self.assertEqual(self.runner.worker_pool.released,
                         ['popot-chat-0123456789abcdef'])

    def test_releasing_a_worker_frees_its_pooled_slot(self):
        self.runner.worker_pool = RecordingWorkerPool()
        lease = self.runner.worker_queue.acquire('pooled')
        self.runner._release_worker('pooled', lease)
        self.assertEqual(self.runner.worker_pool.released, ['pooled'])

    def test_data_resume_restores_conversation_before_the_next_model_turn(self):
        self.runner.snapshot_mode = 'data'
        history = [{'role': 'user', 'content': 'first'},
                   {'role': 'assistant', 'content': 'answer 1'}]
        with patch.object(self.runner, 'remote', return_value={'status': 'ok'}):
            self.chat.restore(history)
        history[0]['content'] = 'caller changed its copy'
        self.chat.suspended = True
        calls = []
        def remote(task, payload, **kwargs):
            calls.append(payload)
            return {'answer': 'answer 2'} if payload['action'] == 'message' else {'status': 'ok'}
        with patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(self.runner, 'remote', side_effect=remote):
            self.assertEqual(self.chat.send('second'), {'answer': 'answer 2'})
            self.assertEqual([p['action'] for p in calls], ['ping', 'restore', 'message'])
            self.assertEqual(calls[1]['messages'][0]['content'], 'first')
            self.chat.suspended = True
            calls.clear()
            self.chat.resume()
        self.assertEqual(calls[1]['messages'], [
            {'role': 'user', 'content': 'first'}, {'role': 'assistant', 'content': 'answer 1'},
            {'role': 'user', 'content': 'second'}, {'role': 'assistant', 'content': 'answer 2'},
        ])

    def test_data_resume_waits_for_a_restarted_chat_socket(self):
        self.runner.snapshot_mode = 'data'
        self.chat.suspended = True
        with patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(self.runner, 'task_status', return_value=('Running', None)), \
             patch.object(self.runner, 'remote', side_effect=[
                 AgentRunError('ConnectionRefusedError'), {'status': 'ok'}, {'status': 'ok'}]) as remote, \
             patch('ax_local.api.ax_runner.time.sleep') as sleep:
            self.chat.resume()
        self.assertFalse(self.chat.closed)
        self.assertEqual(remote.call_count, 3)
        sleep.assert_called_once()

    def test_data_resume_does_not_send_next_turn_when_history_restore_fails(self):
        self.runner.snapshot_mode = 'data'
        self.chat.suspended = True
        with patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(self.runner, 'remote', side_effect=[{'status': 'ok'}, {'error': 'restore failed'}]) as remote:
            with self.assertRaises(AgentRunError):
                self.chat.send('must not run')
        self.assertNotIn('message', [call.args[1]['action'] for call in remote.call_args_list])

    def test_suspend_waits_for_confirmed_phase_and_probe_does_not_wake_worker(self):
        self.runner.worker_pool = RecordingWorkerPool()
        with patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(self.runner, 'task_status', side_effect=[('Running', None), ('Suspended', None)]), \
             patch('ax_local.api.ax_runner.time.sleep'), \
             patch.object(self.runner, 'remote') as remote:
            self.chat.after_turn()
            self.assertEqual(self.chat.status, 'suspended')
            self.assertTrue(self.chat.is_alive())
        remote.assert_not_called()
        self.assertEqual(self.runner.worker_pool.released, [self.chat.container_name])

    def test_suspend_without_a_worker_pool_keeps_the_task_available(self):
        self.assertIsNone(self.runner.worker_pool)
        with patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(self.runner, 'task_status', return_value=('Suspended', None)), \
             patch.object(self.runner, 'remote') as remote:
            self.chat.after_turn()
        self.assertEqual(self.chat.status, 'suspended')
        self.assertTrue(self.chat.is_alive())
        remote.assert_not_called()

    def test_next_message_resumes_then_waits_for_worker_before_sending(self):
        self.chat.suspended = True
        self.runner.worker_pool = RecordingWorkerPool()
        with patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)) as run, \
             patch.object(self.runner, 'remote', side_effect=[{'status': 'ok'}, {'answer': 'continued'}]) as remote:
            self.assertEqual(self.chat.send('continue'), {'answer': 'continued'})
        self.assertEqual(run.call_args_list[0].args[:3],
                         ('resume', 'task', self.chat.container_name))
        self.assertEqual(remote.call_args_list[0].args[1], {'action': 'ping'})
        self.assertEqual(remote.call_args_list[1].args[1]['message'], 'continue')
        self.assertEqual(self.runner.worker_pool.acquired, [self.chat.container_name])

    def test_suspend_failure_keeps_worker_and_answer_and_checks_it_on_next_message(self):
        with patch.object(self.runner, '_run', side_effect=[
                subprocess.TimeoutExpired(['ax', 'private-value'], 1),
                subprocess.CompletedProcess([], 0)]) as run, \
             patch('sys.stderr', new_callable=io.StringIO) as log:
            self.chat.after_turn()
        self.assertFalse(self.chat.closed)
        self.assertEqual(self.chat.status, 'snapshot_unconfirmed')
        self.assertIn('AX suspension not confirmed', log.getvalue())
        self.assertNotIn('private-value', log.getvalue())
        self.assertEqual(run.call_count, 1)
        with patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)) as run, \
             patch.object(self.runner, 'task_status', return_value=('Suspended', None)), \
             patch.object(self.runner, 'remote', return_value={'status': 'ok'}):
            self.chat.resume()
        self.assertEqual(run.call_args.args[0], 'resume')
        self.assertEqual(self.chat.status, 'running')

    def test_maintenance_parks_a_retained_worker_without_another_user_turn(self):
        self.runner.worker_pool = SimpleNamespace(release=lambda name: released.append(name))
        released = []
        with patch.object(self.runner, '_run', side_effect=subprocess.TimeoutExpired('ax', 1)):
            self.chat.after_turn()
        with patch.object(self.runner, 'task_status', return_value=('Running', None)), \
             patch.object(self.runner, '_run') as run:
            self.runner.maintenance()
            self.assertEqual(run.call_args.args, ('suspend', 'task', self.chat.container_name))
        self.assertFalse(released)
        with patch.object(self.runner, 'task_status', return_value=('Suspended', None)), \
             patch('ax_local.api.ax_runner.time.monotonic', return_value=self.runner._next_suspend_check):
            self.runner.maintenance()
        self.assertEqual(released, [self.chat.container_name])
        self.assertEqual(self.chat.status, 'suspended')

    def test_unconfirmed_suspend_waits_before_issuing_resume(self):
        self.chat.suspended = True
        self.chat._snapshot_issue = 'snapshot_unconfirmed'
        phases = iter(['Suspending', 'Suspended'])
        observed = []

        def status(*args, **kwargs):
            phase = next(phases)
            observed.append(phase)
            return phase, None

        def command(*args, **kwargs):
            if not observed or observed[-1] != 'Suspended':
                raise AgentRunError('AssignWorker prerequisite not met: ACTOR_STATE_SUSPENDING')
            return subprocess.CompletedProcess([], 0)

        with patch.object(self.runner, 'task_status', side_effect=status), \
             patch.object(self.runner, '_run', side_effect=command) as run, \
             patch.object(self.runner, 'remote', return_value={'status': 'ok'}), \
             patch('ax_local.api.ax_runner.time.sleep'):
            self.chat.resume(timeout_seconds=10)
        self.assertEqual(observed, ['Suspending', 'Suspended'])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self.chat.status, 'running')

    def test_unconfirmed_suspend_timeout_never_resumes_or_sends_a_turn(self):
        self.chat.suspended = True
        self.chat._snapshot_issue = 'snapshot_unconfirmed'
        self.chat._checkpoint = {'outcome': {'evidence': ['saved receipt']}}
        clock = [100.0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(self.runner, 'task_status', return_value=('Suspending', None)), \
             patch.object(self.runner, '_run') as run, \
             patch.object(self.runner, 'remote') as remote, \
             patch('ax_local.api.ax_runner.time.monotonic', side_effect=lambda: clock[0]), \
             patch('ax_local.api.ax_runner.time.sleep', side_effect=sleep):
            with self.assertRaises(orchestrator.AgentResumeError):
                self.chat.send('must not execute', timeout_seconds=1)
        run.assert_not_called()
        remote.assert_not_called()
        self.assertEqual(self.chat._checkpoint['outcome']['evidence'], ['saved receipt'])
        self.assertFalse(self.chat.closed)
        self.assertTrue(self.chat._suspend_pending)
        with patch.object(self.runner, 'task_status', return_value=('Suspended', 'TaskSuspended')) as status, \
             patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(self.runner, 'remote', return_value={'status': 'ok'}):
            self.chat.resume(timeout_seconds=10)
        status.assert_called_once()
        self.assertFalse(self.chat._suspend_pending)

    def test_background_suspend_retry_keeps_busy_and_failed_sessions_for_next_pass(self):
        self.chat._suspend_pending = True
        pending = self.runner._pending_suspensions
        pending[self.chat.container_name] = self.chat
        phases = [OSError('transport unavailable'), ('Suspending', None),
                  ('Running', None), ('Suspended', None)]
        with patch.object(self.runner, 'task_status', side_effect=phases) as status, \
             patch.object(self.runner, '_run') as command, \
             patch.object(self.chat, '_close_lock') as lock:
            lock.acquire.return_value = False
            self.runner._retry_pending_suspensions()
            status.assert_not_called()
            lock.acquire.return_value = True
            for _ in phases.copy():
                self.runner._next_suspend_check = 0
                self.runner._retry_pending_suspensions()
        command.assert_called_once()
        self.assertEqual(command.call_args.args, ('suspend', 'task', self.chat.container_name))
        self.assertNotIn(self.chat.container_name, pending)

    def test_suspend_retry_does_not_remove_replacement_pending_record(self):
        old = self.chat
        pending = self.runner._pending_suspensions
        pending[old.container_name] = old
        old.closed = True
        old._suspend_pending = True
        # The maintenance loop takes a snapshot before locking a Task.
        replacement = AxChat(self.runner, old.container_name, 60)
        pending[old.container_name] = replacement
        self.runner._retry_suspension(old)
        self.assertIs(pending[old.container_name], replacement)

    def test_suspend_retry_is_bounded_and_timeout_preserves_last_phase(self):
        self.chat.suspended = True
        self.chat._snapshot_issue = 'snapshot_unconfirmed'
        clock = [100.0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(self.runner, 'task_status', return_value=('Failed', 'ActorSuspendFailed')), \
             patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)) as run, \
             patch.object(self.runner, 'remote') as remote, \
             patch('ax_local.api.ax_runner.time.monotonic', side_effect=lambda: clock[0]), \
             patch('ax_local.api.ax_runner.time.sleep', side_effect=sleep):
            with self.assertRaises(orchestrator.AgentResumeError) as caught:
                self.chat.resume(timeout_seconds=5)
        self.assertEqual([call.args[0] for call in run.call_args_list], ['suspend'] * 3)
        self.assertEqual(clock[0], 105)
        self.assertEqual(caught.exception.diagnostic['phase'], 'Failed')
        self.assertEqual(caught.exception.diagnostic['reason'], 'ActorSuspendFailed')
        remote.assert_not_called()

    def test_unconfirmed_suspend_retries_transient_status_failure_within_deadline(self):
        self.chat.suspended = True
        self.chat._snapshot_issue = 'snapshot_unconfirmed'
        with patch.object(self.runner, 'task_status', side_effect=[
                AgentRunError('controller unavailable'), ('Running', None), ('Suspended', None)]) as status, \
             patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(self.runner, 'remote', return_value={'status': 'ok'}), \
             patch('ax_local.api.ax_runner.time.sleep'):
            self.chat.resume(timeout_seconds=10)
        self.assertEqual(status.call_count, 3)

    def test_unconfirmed_suspend_terminal_failure_does_not_issue_resume(self):
        self.chat.suspended = True
        self.chat._snapshot_issue = 'snapshot_unconfirmed'
        with patch.object(self.runner, 'task_status', return_value=('Failed', 'ActorCreationFailed')), \
             patch.object(self.runner, '_run') as run, \
             patch.object(self.runner, 'remote') as remote:
            with self.assertRaises(orchestrator.AgentResumeError) as caught:
                self.chat.resume(timeout_seconds=10)
        run.assert_not_called()
        remote.assert_not_called()
        self.assertEqual(caught.exception.diagnostic['phase'], 'Failed')
        self.assertEqual(caught.exception.diagnostic['reason'], 'ActorCreationFailed')

    def test_unconfirmed_suspend_recovers_controller_failure_before_resume(self):
        self.chat.suspended = True
        self.chat._snapshot_issue = 'snapshot_unconfirmed'
        with patch.object(self.runner, 'task_status', side_effect=[
                ('Failed', 'ActorSuspendFailed'), ('Suspended', 'TaskSuspended')]), \
             patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)) as run, \
             patch.object(self.runner, 'remote', return_value={'status': 'ok'}), \
             patch('ax_local.api.ax_runner.time.sleep'):
            self.chat.resume(timeout_seconds=10)
        self.assertEqual([c.args[0] for c in run.call_args_list], ['suspend', 'resume'])
        self.assertEqual(self.chat.status, 'running')

    def test_unconfirmed_suspend_reissues_request_that_may_not_have_arrived(self):
        self.chat.suspended = True
        self.chat._snapshot_issue = 'snapshot_unconfirmed'
        with patch.object(self.runner, 'task_status', side_effect=[
                ('Running', 'TaskRunning'), ('Suspended', 'TaskSuspended')]), \
             patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)) as run, \
             patch.object(self.runner, 'remote', return_value={'status': 'ok'}), \
             patch('ax_local.api.ax_runner.time.sleep'):
            self.chat.resume(timeout_seconds=10)
        self.assertEqual([c.args[0] for c in run.call_args_list], ['suspend', 'resume'])

    def test_unconfirmed_suspend_recovers_atespace_failure_without_replaying_work(self):
        self.runner.snapshot_mode = 'data'
        self.runner.worker_pool = RecordingWorkerPool()
        self.chat.suspended = True
        self.chat._suspend_pending = True
        self.chat._snapshot_issue = 'resume_failed'
        self.chat._messages = [{'role': 'user', 'content': 'saved task'}]
        self.chat._checkpoint = {'outcome': {'evidence': ['saved child receipts']}}
        phases = [('Failed', 'AtespaceCreationFailed'), ('Suspended', 'TaskSuspended')]
        commands = []
        def command(*args, **kwargs):
            commands.append(args[0])
            if args[0] == 'resume':
                self.assertEqual(phases, [])
            return subprocess.CompletedProcess([], 0)
        with patch.object(self.runner, 'task_status', side_effect=lambda *a, **kw: phases.pop(0)), \
             patch.object(self.runner, '_run', side_effect=command), \
             patch.object(self.runner, 'remote', return_value={'status': 'ok'}) as remote, \
             patch('ax_local.api.ax_runner.time.sleep'):
            self.chat.resume(timeout_seconds=5)
        self.assertEqual(commands, ['suspend', 'resume'])
        self.assertEqual([c.args[1]['action'] for c in remote.call_args_list], ['ping', 'restore'])
        self.assertEqual(remote.call_args.args[1]['checkpoint'], self.chat._checkpoint)
        self.assertEqual(self.runner.worker_pool.acquired, [self.chat.container_name])
        self.assertEqual(self.runner.worker_pool.released, [])
        self.assertEqual(self.chat.status, 'running')
        self.assertFalse(self.chat._suspend_pending)

    def test_atespace_suspend_retries_stop_at_the_original_deadline(self):
        self.chat.suspended = True
        self.chat._snapshot_issue = 'snapshot_unconfirmed'
        self.chat._checkpoint = {'outcome': {'evidence': ['saved child receipts']}}
        clock = [100.0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(self.runner, 'task_status', return_value=('Failed', 'AtespaceCreationFailed')), \
             patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)) as run, \
             patch.object(self.runner, 'remote') as remote, \
             patch('ax_local.api.ax_runner.time.monotonic', side_effect=lambda: clock[0]), \
             patch('ax_local.api.ax_runner.time.sleep', side_effect=sleep):
            with self.assertRaises(orchestrator.AgentResumeError) as caught:
                self.chat.resume(timeout_seconds=5)
        self.assertEqual([c.args[0] for c in run.call_args_list], ['suspend'] * 3)
        self.assertEqual(clock[0], 105)
        self.assertEqual(caught.exception.diagnostic['reason'], 'AtespaceCreationFailed')
        self.assertEqual(self.chat._checkpoint['outcome']['evidence'], ['saved child receipts'])
        self.assertTrue(self.chat._suspend_pending)
        self.assertFalse(self.chat.closed)
        remote.assert_not_called()

    def test_failed_resume_never_sends_model_turn_and_preserves_checkpoint_for_retry(self):
        self.chat.suspended = True
        with patch.object(self.runner, '_run', side_effect=[
                subprocess.TimeoutExpired(['ax', 'private-value'], 1),
                subprocess.CompletedProcess([], 0)]), \
             patch.object(self.runner, 'remote') as remote:
            with self.assertRaisesRegex(Exception, 'checkpoint retained') as caught:
                self.chat.send('continue')
        self.assertNotIn('private-value', str(caught.exception))
        self.assertFalse(self.chat.closed)
        self.assertEqual(self.chat.status, 'resume_failed')
        self.assertTrue(self.chat.is_alive())  # Listing cannot erase the saved actor.
        remote.assert_not_called()

    def test_resume_retries_capacity_when_workspace_is_already_ready(self):
        ready = '  Ready False ActorResumeFailed rpc error: code = ResourceExhausted desc = no free workers available'
        workspace = '  WorkspaceReady True SetupComplete workspace initialized'
        for conditions in ((ready, workspace), (workspace, ready)):
            with self.subTest(first=conditions[0]):
                self.chat.suspended = True
                self.chat._checkpoint = {'run_id': 'saved'}
                failed = subprocess.CompletedProcess([], 0, 'Phase: Failed\nConditions:\n' + '\n'.join(conditions))
                with patch.object(self.runner, '_run', return_value=failed) as command, \
                     patch.object(self.chat, 'is_alive', side_effect=[False, True]), \
                     patch.object(self.runner, 'remote') as remote, patch('ax_local.api.ax_runner.time.sleep'):
                    self.chat.resume()
                self.assertEqual([call.args for call in command.call_args_list],
                                 [(verb, 'task', self.chat.container_name)
                                  for verb in ('resume', 'describe', 'describe', 'resume')])
                self.assertEqual(self.chat.get_checkpoint(), {'run_id': 'saved'})
                remote.assert_not_called()

    def test_resume_readiness_timeout_preserves_phase_and_transport_diagnostic(self):
        self.chat.suspended = True
        self.runner.snapshot_mode = 'data'
        self.chat._checkpoint = {'outcome': {'evidence': ['saved receipt']}}
        clock = [100.0]
        with patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(self.runner, 'remote', side_effect=AgentRunError('private SSH detail')), \
             patch.object(self.runner, 'task_status', return_value=('Running', 'TaskRunning')), \
             patch('ax_local.api.ax_runner.time.monotonic', side_effect=lambda: clock[0]), \
             patch('ax_local.api.ax_runner.time.sleep', side_effect=lambda seconds: clock.__setitem__(0, clock[0]+seconds)):
            with self.assertRaises(orchestrator.AgentResumeError) as caught:
                self.chat.send('must not run', timeout_seconds=2)
        self.assertEqual(clock[0], 102)
        self.assertEqual(caught.exception.diagnostic['phase'], 'Running')
        self.assertEqual(caught.exception.diagnostic['reason'], 'TaskRunning')
        self.assertEqual(caught.exception.diagnostic['operation'], 'wait_for_chat')
        self.assertEqual(caught.exception.diagnostic['probe'], 'AX ssh failed')
        self.assertNotIn('private SSH detail', str(caught.exception.diagnostic))
        self.assertEqual(self.chat._checkpoint['outcome']['evidence'], ['saved receipt'])
        self.assertEqual(self.chat.status, 'resume_failed')

    def test_resumed_task_with_missing_chat_socket_fails_without_full_startup_wait(self):
        self.chat.suspended = True
        with patch.object(self.runner, '_run', return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(self.runner, 'task_status', return_value=('Running', None)), \
             patch.object(self.runner, 'remote', side_effect=AgentRunError(
                 'FileNotFoundError: [Errno 2] No such file or directory')) as remote, \
             patch('ax_local.api.ax_runner.time.sleep', side_effect=AssertionError('must fail promptly')):
            with self.assertRaises(AgentRunError):
                self.chat.resume()
        self.assertFalse(self.chat.closed)
        self.assertEqual(self.chat.status, 'resume_failed')
        self.assertEqual(remote.call_count, 1)


if __name__ == '__main__':
    unittest.main()


def test_worker_deletion_releases_ownership_only_after_not_found(tmp_path):
    from ax_local.api.worker_ownership import WorkerOwnership

    runner = AxAgentRunner('fixture@sha256:' + 'a' * 64, 'model', 'http://fixture.invalid')
    owner = WorkerOwnership(tmp_path)
    released = []
    runner.worker_pool = SimpleNamespace(ownership=owner, release=released.append)
    task = 'popot-chat-' + 'b' * 16
    def command(action, *_args, **_kwargs):
        assert task in owner.handles
        if action == 'delete':
            return subprocess.CompletedProcess([], 0)
        return subprocess.CompletedProcess([], 1, '', 'code = NotFound')
    with patch.object(runner, '_run', side_effect=command):
        runner._delete_worker(task, None)
    assert released == [task]
    assert not (tmp_path / task).exists()
