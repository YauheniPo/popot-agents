import io
import json
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib import error, request

from ax_local.api.cron import CronScheduler, cron_matches, validate_cron
from ax_local.api.ax_runner import AxAgentRunner, AxChat
from ax_local.tests.test_worker_queue import wait_for
from popot_agents.orchestrator.main import create_server
from popot_agents.orchestrator.session_store import SessionStore


class FakeChat:
    def __init__(self):
        self.closed = False

    def send(self, task):
        return {"answer": "done: " + task}

    def close(self):
        self.closed = True


class FakeRunner:
    def __init__(self):
        self.calls = []
        self.chats = []

    def start_chat(self, session_id, config, **_kwargs):
        self.calls.append((session_id, config))
        chat = FakeChat()
        self.chats.append(chat)
        return chat

    def close_session(self, session_id):
        pass


class CronTests(unittest.TestCase):
    def test_github_connection_alone_does_not_schedule_a_worker(self):
        runner = FakeRunner()
        roles = {'backend_engineer': {'agent': 'test', 'mcpServers': {
            'github': {'url': 'https://example.test/mcp'}}}}
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(directory)
            with patch.dict('os.environ', {}, clear=True):
                scheduler = CronScheduler(roles, {'test': runner}, store)
            scheduler.run_due(datetime(2026, 12, 12, 10, 5, tzinfo=timezone.utc))
            scheduler.wait_for_jobs()
            self.assertEqual(runner.calls, [])
            self.assertEqual(store.list_chats(), [])

    def test_github_probe_alerts_after_two_failures_and_recovers_without_model_calls(self):
        runner = FakeRunner()
        roles = {'backend_engineer': {'agent': 'test', 'env_names': ['TOKEN'],
                 'mcpServers': {'github': {'url': 'https://example.test/mcp', 'bearer_token_env': 'TOKEN',
                                            'tools': ['get_commit']}}}}
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(directory)
            with patch.dict('os.environ', AX_GITHUB_MCP_PROBE_ENABLED='true'):
                scheduler = CronScheduler(roles, {'test': runner}, store)
            failed = {'ok': False, 'reason': 'dns_timeout', 'stage': 'dns', 'elapsed_seconds': 1, 'attempt': 1}
            healthy = {**failed, 'ok': True, 'reason': 'ok', 'stage': 'tools/list'}
            with patch.object(FakeChat, 'probe_github', create=True, side_effect=[failed, failed, healthy]), \
                    patch.object(FakeChat, 'send', side_effect=AssertionError('unexpected model call')), \
                    redirect_stderr(io.StringIO()) as events:
                for minute in (0, 5, 10):
                    scheduler.run_due(datetime(2026, 12, 12, 10, minute, tzinfo=timezone.utc))
                    scheduler.wait_for_jobs()
                scheduler.close()
            states = [c['roleConfig']['_ax_cron'] for c in store.list_chats()]
            self.assertEqual(sorted(s['consecutive_failures'] for s in states), [0, 1, 2])
            self.assertEqual(events.getvalue().count('"event": "mcp_probe_alert"'), 1)
            self.assertIn('"event": "mcp_probe_recovered"', events.getvalue())

    def test_each_scheduled_role_uses_its_own_profile(self):
        runners = {name: FakeRunner() for name in ('openrouter', 'ollama_local')}
        roles = {name + '_role': {
            'agent': name, 'instructions': '', 'tools': [],
            'cron': [{'schedule': '* * * * *', 'task': name + ' report'}],
        } for name in runners}
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(directory)
            scheduler = CronScheduler(roles, runners, store)
            try:
                scheduler.run_due(datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc))
                scheduler.wait_for_jobs()
                for name, runner in runners.items():
                    self.assertEqual(len(runner.calls), 1)
                    session_id, config = runner.calls[0]
                    self.assertEqual(config['agent'], name)
                    self.assertEqual(store.get(session_id)['agent'], name)
                    self.assertTrue(runner.chats[0].closed)
            finally:
                scheduler.close()

    def test_distinct_schedules_are_admitted_without_separate_capacity_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(directory)
            runner = AxAgentRunner('localhost:5001/popot-agent-ax@sha256:' + 'a' * 64,
                                   'unused', 'http://localhost:1/v1')
            from ax_local.api.worker_queue import WorkerQueue
            runner.worker_queue = WorkerQueue(10, 5)
            leases = [runner.worker_queue.acquire(f'occupied-{index}') for index in range(10)]
            roles = {'analyst': {'agent': 'openrouter', 'instructions': 'Analyze', 'tools': [],
                                'cron': [{'schedule': '* * * * *', 'task': f'report {index}'}
                                         for index in range(4)]}}
            scheduler = CronScheduler(roles, {"openrouter": runner}, store)
            def cli(*args, **_kwargs):
                return subprocess.CompletedProcess([], 1 if args[0] in {'get','describe'} else 0, '',
                                                   'NotFound' if args[0] in {'get','describe'} else '')
            with patch.object(runner, '_run', side_effect=cli) as run, \
                 patch.object(runner, '_wait_for_chat', side_effect=lambda chat, *_args: chat), \
                 patch.object(AxChat, 'send', return_value={'answer': 'report ready'}), \
                 redirect_stderr(io.StringIO()):
                try:
                    scheduler.run_due(datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc))
                    wait_for(lambda: runner.worker_queue.status()['queued'] == 4)
                    self.assertEqual(runner.worker_queue.status()['active'], 10)
                    self.assertEqual(len(store.list_chats()), 4)
                    run.assert_not_called()
                    # The next minute must not overlap the same active schedules.
                    scheduler.run_due(datetime(2026, 10, 1, 10, 1, tzinfo=timezone.utc))
                    self.assertEqual(len(store.list_chats()), 4)
                    runner.worker_queue.release('occupied-0', leases[0])
                    wait_for(lambda: not scheduler.jobs)
                    self.assertTrue(all(saved['roleConfig']['_ax_cron']['state'] == 'TASK_STATE_COMPLETED'
                                        for saved in store.list_chats()))
                    self.assertEqual(runner.worker_queue.status()['active'], 9)
                    self.assertEqual(runner.worker_queue.status()['queued'], 0)
                finally:
                    scheduler.close()
                    runner.shutdown_worker_queue()
                    scheduler.wait_for_jobs()

    def test_cron_matches_utc_minute_and_sunday(self):
        self.assertTrue(cron_matches("*/15 9-17 * * 1-5", datetime(2026, 10, 1, 9, 30, tzinfo=timezone.utc)))
        self.assertFalse(cron_matches("*/15 9-17 * * 1-5", datetime(2026, 10, 1, 9, 31, tzinfo=timezone.utc)))
        self.assertTrue(cron_matches("0 0 * * 0", datetime(2026, 10, 4, 0, 0, tzinfo=timezone.utc)))
        self.assertTrue(cron_matches("0 0 1 * 1", datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)))

    def test_wildcard_step_keeps_day_fields_conjunctive(self):
        first = datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)
        second = datetime(2026, 10, 2, 9, 0, tzinfo=timezone.utc)
        self.assertTrue(cron_matches("0 9 1 * */1", first))
        self.assertFalse(cron_matches("0 9 1 * */1", second))
        self.assertFalse(cron_matches("0 9 */1 * 4", second))

    def test_invalid_cron_is_rejected(self):
        for expression in ("* * * *", "60 * * * *", "*/0 * * * *", "* * * * MON", "* * * * 8"):
            with self.subTest(expression=expression), self.assertRaises(ValueError):
                validate_cron(expression)

    def test_due_run_persists_result_and_does_not_repeat_same_minute(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            runner = FakeRunner()
            roles = {"analyst": {"agent": "openrouter", "instructions": "Analyze", "tools": [],
                                 "cron": [{"schedule": "* * * * *", "task": "report"}]}}
            scheduler = CronScheduler(roles, {"openrouter": runner}, store)
            now = datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc)
            scheduler.run_due(now)
            scheduler.wait_for_jobs()
            scheduler.run_due(now)
            self.assertEqual(len(runner.calls), 1)
            self.assertTrue(runner.chats[0].closed)
            saved = store.list_chats()[0]
            self.assertEqual(saved["messages"], [{"role": "user", "content": "report"},
                                                 {"role": "assistant", "content": "done: report"}])
            self.assertEqual(saved["roleConfig"]["_ax_cron"]["state"], "TASK_STATE_COMPLETED")
            self.assertEqual(saved["roleConfig"]["_ax_cron"]["scheduled_at"], "2026-10-01T10:00:00+00:00")
            self.assertNotIn("cron", runner.calls[0][1])
            scheduler.close()
            restarted = CronScheduler(roles, {"openrouter": FakeRunner()}, store)
            restarted.run_due(now)
            self.assertEqual(len(store.list_chats()), 1)
            restarted.close()

    def test_failed_worker_is_saved_and_closed(self):
        class FailingChat(FakeChat):
            def send(self, task):
                raise RuntimeError("model failed")

        class FailingRunner(FakeRunner):
            def start_chat(self, session_id, config, **_kwargs):
                chat = FailingChat()
                self.chats.append(chat)
                return chat

        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            runner = FailingRunner()
            roles = {"analyst": {"agent": "openrouter", "instructions": "Analyze", "tools": [],
                                 "cron": [{"schedule": "* * * * *", "task": "report"}]}}
            scheduler = CronScheduler(roles, {"openrouter": runner}, store)
            scheduler.run_due(datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc))
            scheduler.wait_for_jobs()
            saved = store.list_chats()[0]
            self.assertEqual(saved["roleConfig"]["_ax_cron"]["state"], "TASK_STATE_FAILED")
            self.assertEqual(saved["roleConfig"]["_ax_cron"]["stage"], "worker_message")
            self.assertEqual(saved["messages"], [])
            self.assertTrue(runner.chats[0].closed)
            scheduler.close()

    def test_active_cron_chat_cannot_be_deleted_until_owner_finishes(self):
        entered, release = threading.Event(), threading.Event()

        class BlockingChat(FakeChat):
            def send(self, task):
                entered.set()
                release.wait(2)
                return super().send(task)

        with tempfile.TemporaryDirectory() as directory:
            store = SessionStore(directory)
            runner = FakeRunner()
            runner.start_chat = lambda session_id, config, **kwargs: BlockingChat()
            roles = {"analyst": {"agent": "openrouter", "instructions": "Analyze", "tools": [],
                                 "cron": [{"schedule": "* * * * *", "task": "report"}]}}
            scheduler = CronScheduler(roles, {"openrouter": runner}, store)
            with patch("popot_agents.orchestrator.main.ChatServer") as server_class:
                create_server({"openrouter": runner})
            handler_class = server_class.call_args.args[1]
            server = SimpleNamespace(store=store, live={}, live_lock=threading.RLock(),
                                     session_lock=lambda _session_id: threading.RLock(),
                                     delegation=None, cron=scheduler)

            def delete(session_id):
                handler = handler_class.__new__(handler_class)
                handler.client_address = ("192.0.2.7", 1234)
                handler.command = "DELETE"
                handler.path = f"/chats/{session_id}"
                handler.request_version = "HTTP/1.1"
                handler.requestline = f"DELETE {handler.path} HTTP/1.1"
                handler.headers = Message()
                handler.server = server
                handler.wfile = io.BytesIO()
                with redirect_stderr(io.StringIO()):
                    handler.do_DELETE()
                raw = handler.wfile.getvalue()
                return int(raw.split(b" ", 2)[1]), json.loads(raw.split(b"\r\n\r\n", 1)[1])

            try:
                scheduler.run_due(datetime(2026, 10, 1, 10, 0, tzinfo=timezone.utc))
                self.assertTrue(entered.wait(2))
                session_id = store.list_chats()[0]["sessionId"]
                self.assertEqual(delete(session_id)[0], 409)
                self.assertIsNotNone(store.get(session_id))
                release.set()
                scheduler.wait_for_jobs()
                self.assertEqual(store.get(session_id)["roleConfig"]["_ax_cron"]["state"],
                                 "TASK_STATE_COMPLETED")
                self.assertEqual(delete(session_id), (200, {"status": "closed"}))
                self.assertIsNone(store.get(session_id))
            finally:
                release.set()
                scheduler.wait_for_jobs()
                scheduler.close()

    def test_message_cannot_replace_an_active_cron_session(self):
        entered, release = threading.Event(), threading.Event()

        class Chat(FakeChat):
            container_name = 'cron-fixture'
            def send(self, task, **kwargs):
                if task == 'report':
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError('test did not release cron')
                return {'answer': 'done: ' + task, 'outcome': {'status': 'completed',
                    'reason': 'verified', 'evidence': ['receipt'], 'errors': [], 'remaining_work': []}}
            def restore(self, messages): pass
            def is_alive(self): return True

        class Runner(FakeRunner):
            def start_chat(self, sid, config, **kwargs):
                self.calls.append(sid)
                return Chat()

        runner = Runner()
        roles = {'analyst': {'agent': 'test', 'instructions': '', 'tools': [],
                            'cron': [{'schedule': '* * * * *', 'task': 'report'}]}}
        with tempfile.TemporaryDirectory() as directory:
            server = create_server({'test': runner}, roles=roles, session_dir=directory,
                                   host='127.0.0.1', port=0)
            scheduler = CronScheduler(roles, {'test': runner}, server.store)
            server.cron = scheduler
            thread = threading.Thread(target=server.serve_forever)
            thread.start()

            def send(sid):
                call = request.Request(f'http://127.0.0.1:{server.server_port}/messages',
                    data=json.dumps({'sessionId': sid, 'message': 'add details'}).encode(),
                    headers={'Content-Type': 'application/json'})
                try:
                    response = request.urlopen(call, timeout=3)
                except error.HTTPError as exc:
                    response = exc
                with response:
                    return response.status, json.load(response)

            try:
                scheduler.run_due(datetime.now(timezone.utc))
                self.assertTrue(entered.wait(2))
                sid = server.store.list_chats()[0]['sessionId']
                self.assertEqual(send(sid)[0], 409)
                self.assertEqual(runner.calls, [sid])
                self.assertTrue(scheduler.is_active(sid))
                release.set()
                scheduler.wait_for_jobs()
                self.assertEqual(send(sid)[0], 200)
                saved = server.store.get(sid)
                self.assertEqual(saved['roleConfig']['_ax_cron']['state'], 'TASK_STATE_COMPLETED')
                self.assertEqual([message['content'] for message in saved['messages']],
                                 ['report', 'done: report', 'add details', 'done: add details'])
            finally:
                release.set()
                scheduler.wait_for_jobs()
                scheduler.close()
                server.shutdown()
                thread.join()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
