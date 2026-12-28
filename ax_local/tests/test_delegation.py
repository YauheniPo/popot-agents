"""Delegation must enforce API-side authority and clean up child actors."""

import asyncio
import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from collections import deque
from contextlib import redirect_stderr
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ax_local.api.ax_runner import AxAgentRunner, AxChat
from ax_local.api.delegation import A2AError, DelegationService, start_a2a_server
from ax_local.tests.test_worker_queue import wait_for
from popot_agents.child_results import ChildResults
from popot_agents.orchestrator.main import create_server
from popot_agents.orchestrator.session_store import SessionStore
from popot_agents.progress import emit_progress, observe_progress
from popot_agents.runtime_config import RUNTIME


class FakeChat:
    def __init__(self, runner, session_id, config):
        self.runner, self.session_id, self.config = runner, session_id, config
        self.closed = False
        self.suspended = False
        self.files = {}

    def send(self, task, *, timeout_seconds=None):
        with self.runner.delegation.turn(self.session_id, timeout_seconds):
            self.runner.entered.set()
            if self.runner.callback:
                result = self.runner.callback(self, task)
                if isinstance(result, dict):
                    return result
            return {"answer": "child result: " + task}

    def after_turn(self):
        self.suspended = True

    def close(self):
        self.closed = True
        self.runner.delegation.revoke(self.session_id)


class FakeRunner:
    def __init__(self):
        self.chats = []
        self.entered = threading.Event()
        self.callback = None
        self.recovered = []

    def close_session(self, session_id):
        self.recovered.append(session_id)

    def start_chat(self, session_id, config, *, deadline=None, cancel_event=None):
        self.delegation.worker_environment(session_id, config)
        chat = FakeChat(self, session_id, config)
        self.chats.append(chat)
        return chat


class DelegationTests(unittest.TestCase):
    def test_coordinator_relays_only_same_run_owner_repository_to_verification(self):
        import base64
        import hashlib
        owner, revision = 'b' * 16, 'a' * 40
        content = base64.b64encode(b'native bundle').decode()
        digest = hashlib.sha256(b'native bundle').hexdigest()
        manifest = json.dumps({'revision': revision, 'sha256': digest})
        artifacts = [
            {'name': 'review-repository.bundle', 'encoding': 'base64', 'content': content, 'sha256': digest},
            {'name': 'review-repository.json', 'content': manifest,
             'sha256': hashlib.sha256(manifest.encode()).hexdigest()}]
        self.roles['tech_lead']['allowed_roles'].append('qa_engineer')
        with self.service.workflow(self.parent, time.monotonic() + 10,
                                  metadata={'run_id': 'relay', 'publication_owner': owner}, max_turns=4):
            for changed, expected in [({}, True), ({'run_id': 'old'}, False),
                                      ({'parent_session_id': 'e' * 16}, False),
                                      ({'revision': 'f' * 40}, False)]:
                with self.subTest(changed=changed):
                    meta = {'run_id': 'relay', 'parent_session_id': self.parent,
                            'root_session_id': self.parent, 'outcome': {
                                'status': 'partial', 'revision': changed.get('revision', revision),
                                'artifacts': artifacts}}
                    meta.update({k: v for k, v in changed.items() if k != 'revision'})
                    self.store.save(owner, 'test', [], 'backend_engineer', {
                        'tools': ['bash'], 'permissions': {'shell': True}, '_ax_delegation': meta})
                    with self.service.turn(self.parent, 5):
                        task = self.service.dispatch(self.token, 'qa_engineer', 'SendMessage', {
                            'message': {'messageId': 'review-' + str(changed), 'role': 'ROLE_USER',
                                        'parts': [{'text': 'Verify the local fix'}],
                                        'metadata': {'revision': revision}}})['task']
                        result = self.wait_task(task['id'], role='qa_engineer')
                    saved = self.store.get(result['id'])['roleConfig']['_ax_delegation']
                    self.assertEqual(saved.get('repository_bundle') is not None, expected)
                    if expected:
                        self.assertEqual(saved['repository_bundle']['revision'], revision)
                        meta['outcome']['artifacts'][0] = {**artifacts[0], 'sha256': '0' * 64}
                        self.store.save(owner, 'test', [], 'backend_engineer', {
                            'tools': ['bash'], 'permissions': {'shell': True}, '_ax_delegation': meta})
                        with self.service.turn(self.parent, 5), self.assertRaisesRegex(A2AError, 'handoff is invalid'):
                            self.service.dispatch(self.token, 'qa_engineer', 'SendMessage', {
                                'message': {'messageId': 'invalid-bundle', 'role': 'ROLE_USER',
                                            'parts': [{'text': 'Verify'}], 'metadata': {'revision': revision}}})


    def test_catalog_exposes_configured_capabilities_without_credentials(self):
        self.roles['backend_engineer'].update(tools=['bash', 'git_clone'],
            permissions={'shell': True}, env_names=['GITHUB_PERSONAL_ACCESS_TOKEN'],
            mcpServers={'github': {'url': 'https://example.invalid/mcp',
                'bearer_token_env': 'GITHUB_PERSONAL_ACCESS_TOKEN', 'tools': ['pull_request_read']}})
        env = self.service.worker_environment(self.parent, self.roles['tech_lead'])
        catalog = json.loads(env['AX_DELEGATION_CAPABILITIES'])
        self.assertEqual(catalog, {'backend_engineer': {'tools': ['bash', 'git_clone'],
            'shell': True, 'mcp_tools': {'github': ['pull_request_read']}}})
        self.assertNotIn('GITHUB_PERSONAL_ACCESS_TOKEN', json.dumps(catalog))

    def test_repository_bundle_is_validated_pinned_and_stored_only_for_authorized_sender(self):
        import base64
        import hashlib
        payload = {'revision': 'a' * 40, 'content': base64.b64encode(b'bundle fixture').decode(),
                   'sha256': hashlib.sha256(b'bundle fixture').hexdigest()}
        grant = self.service.grants[self.parent]
        grant.config.update(tools=['bash'], permissions={'shell': True}, allowed_roles=['qa_engineer'])
        self.roles['tech_lead'].update(grant.config)
        params = {'message': {'messageId': 'bundle', 'role': 'ROLE_USER', 'parts': [{'text': 'verify'}],
                             'metadata': {'revision': payload['revision'], 'repository_bundle': payload}}}
        with self.service.turn(self.parent, 5):
            task = self.service.dispatch(self.token, 'qa_engineer', 'SendMessage', params)['task']
            self.wait_task(task['id'], role='qa_engineer')
            saved = self.store.get(task['id'])['roleConfig']['_ax_delegation']
            self.assertEqual(saved.get('repository_bundle'), payload)
            assessment = json.loads(json.dumps(params))
            assessment['message']['messageId'] = 'status-with-checkout'
            assessment['message']['metadata']['stage'] = 'pr_readiness'
            with self.assertRaisesRegex(A2AError, 'stage=subtask'):
                self.service.dispatch(self.token, 'qa_engineer', 'SendMessage', assessment)
            bad = json.loads(json.dumps(params))
            bad['message']['messageId'] = 'bad-bundle'
            bad['message']['metadata']['repository_bundle']['sha256'] = '0' * 64
            with self.assertRaises(A2AError):
                self.service.dispatch(self.token, 'qa_engineer', 'SendMessage', bad)
            grant.config['permissions']['workspace'] = 'temporary'
            params['message']['messageId'] = 'temporary-shell'
            with self.assertRaisesRegex(A2AError, 'Repository handoff requires'):
                self.service.dispatch(self.token, 'qa_engineer', 'SendMessage', params)
            grant.config['permissions']['workspace'] = 'persistent'
            grant.config['permissions']['shell'] = False
            params['message']['messageId'] = 'no-shell'
            with self.assertRaises(A2AError):
                self.service.dispatch(self.token, 'qa_engineer', 'SendMessage', params)

    def test_resumed_verifier_receives_current_bundle_and_drops_it_when_repinned(self):
        import base64
        import hashlib
        bundle = {'revision': 'a' * 40, 'content': base64.b64encode(b'source').decode(),
                  'sha256': hashlib.sha256(b'source').hexdigest()}
        self.service.grants[self.parent].config.update(
            tools=['bash'], permissions={'shell': True}, allowed_roles=['qa_engineer'])
        self.roles['tech_lead']['allowed_roles'] = ['qa_engineer']
        received = []

        def verify(chat, task):
            if task == 'start':
                chat.repository_bundle = None
            received.append(chat.repository_bundle)
            return {'answer': task, 'outcome': {'status': 'completed' if task == 'repin' else 'partial'}}

        self.runner.callback = verify
        with self.service.turn(self.parent, 5):
            task_id = self.send(role='qa_engineer', task='start')['id']
            self.wait_task(task_id, role='qa_engineer')
            for action, meta in [('attach', {'revision': bundle['revision'], 'repository_bundle': bundle}),
                                 ('repin', {'revision': 'b' * 40})]:
                self.service.dispatch(self.token, 'qa_engineer', 'SendMessage', {'message': {
                    'taskId': task_id, 'messageId': action, 'role': 'ROLE_USER',
                    'parts': [{'text': action}], 'metadata': meta}})
                self.wait_task(task_id, role='qa_engineer')
        self.assertEqual(received, [None, bundle, None])
        self.assertEqual(len(self.runner.chats), 1)

    def test_retained_verifiers_leave_capacity_for_fixes_and_can_resume(self):
        from ax_local.api.worker_queue import WorkerQueue
        self.runner.worker_queue = pool = WorkerQueue(7, 1)
        root = pool.acquire(self.parent)
        self.addCleanup(pool.release, self.parent, root)
        self.policy['max_calls_per_turn'] = 6
        self.roles['code_reviewer'] = {**self.roles['qa_engineer'], '_ax_role': 'code_reviewer'}
        self.roles['tech_lead']['allowed_roles'] = ['code_reviewer', 'qa_engineer', 'backend_engineer']
        original = self.runner.start_chat
        def start(sid, config, **kwargs):
            name = 'popot-chat-'+sid
            lease = pool.acquire(name, reservation=config['_ax_delegation']['pool_reservation'])
            chat = original(sid, config, **kwargs)
            chat.container_name = name
            close = chat.close
            def release():
                close()
                pool.release(name, lease)
            chat.close = release
            return chat
        self.runner.start_chat = start
        def callback(chat, task):
            if task == 'verify':
                chat.files['evidence.txt'] = 'saved evidence'
                return {'answer': 'Findings', 'outcome': {'status': 'blocked'}}
            if task == 'resume verification':
                self.assertEqual(chat.files['evidence.txt'], 'saved evidence')
            self.assertLessEqual(len(pool.active)+pool._reserved(), pool.max_workers)
            return {'answer': 'Done', 'outcome': {'status': 'completed'}}
        self.runner.callback = callback
        with self.service.workflow(self.parent, time.monotonic()+5, max_turns=4,
                metadata={'turns': 1, 'run_id': 'run'}), self.service.turn(self.parent, 5):
            retained = []
            for role in ('code_reviewer', 'qa_engineer'):
                task = self.wait_task(self.send(role=role, message_id=role, task='verify')['id'], role=role)
                self.assertTrue(task['metadata']['resumable'])
                retained.append((role, task['id']))
            backend = self.wait_task(self.send(message_id='fixes')['id'])
            self.assertEqual(backend['status']['state'], 'TASK_STATE_COMPLETED')
            self.assertEqual(backend['metadata']['outcome']['status'], 'completed')
            self.assertEqual(pool.status()['active'], 3)
            for role, sid in retained:
                self.service.dispatch(self.token, role, 'SendMessage', {'message': {
                    'messageId': 'resume-'+role, 'role': 'ROLE_USER', 'taskId': sid,
                    'parts': [{'text': 'resume verification'}]}})
                self.assertEqual(self.wait_task(sid, role=role)['metadata']['outcome']['status'], 'completed')
            self.assertEqual(len(self.runner.chats), 3)
            self.assertEqual(pool.status()['active'], 1)
            self.assertEqual(pool.reservations['run'], 2)
        self.assertEqual(pool.reservations, {})

    def test_capacity_timeout_reports_blocked_without_starting_worker(self):
        from ax_local.api.delegation import Job, Run
        from ax_local.api.worker_queue import WorkerQueue
        pool = WorkerQueue(3, 1)
        pool.acquire('root')
        pool.reserve_full('run', 2, deadline=time.monotonic()+1)
        for index in range(2): pool.acquire('retained-'+str(index), reservation='run')
        run = Run(time.monotonic()+1, persistent=True, pool=pool,
                  reservation='run', reserved_slots=2)
        config = {**self.roles['backend_engineer'], '_ax_delegation': {
            'parent_session_id': self.parent, 'root_session_id': self.parent,
            'lineage': ['tech_lead', 'backend_engineer']}}
        job = Job('f'*16, config, 'fix findings', run, time.monotonic()+.03)
        self.service.jobs[job.session_id] = job
        self.service._execute(job)
        task = self.service._task(self.store.get(job.session_id))
        self.assertEqual(task['status']['state'], 'TASK_STATE_COMPLETED')
        self.assertEqual(task['metadata']['outcome']['status'], 'blocked')
        self.assertEqual(task['metadata']['outcome']['reason'], 'worker_capacity_unavailable')
        self.assertEqual(task['metadata']['failure']['code'], 'worker_capacity_unavailable')
        self.assertEqual(self.runner.chats, [])
        self.assertEqual(pool.status()['active'], 3)

    def test_capacity_wait_wakes_after_release_and_honors_cancellation(self):
        from ax_local.api.delegation import Job, Run
        from ax_local.api.worker_queue import WorkerQueue
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                pool = WorkerQueue(5, 1)
                pool.acquire('root')
                pool.reserve_full('run', 2, deadline=time.monotonic()+1)
                for index in range(2):
                    pool.acquire('retained-'+str(index), reservation='run')
                    pool.acquire('other-'+str(index))
                run = Run(time.monotonic()+5, persistent=True, pool=pool,
                          reservation='run', reserved_slots=2)
                config = {**self.roles['backend_engineer'], '_ax_delegation': {
                    'parent_session_id': self.parent, 'root_session_id': self.parent,
                    'lineage': ['tech_lead', 'backend_engineer']}}
                sid = ('e' if cancel else 'd')*16
                job = Job(sid, config, 'fix findings', run, run.deadline)
                self.service.jobs[sid] = job
                before = len(self.runner.chats)
                thread = threading.Thread(target=self.service._execute, args=(job,))
                thread.start()
                self.addCleanup(thread.join, 2)
                wait_for(lambda: job.waiting_for == 'capacity')
                self.assertEqual(len(self.runner.chats), before)
                if cancel:
                    job.canceled.set()
                else:
                    for index in range(2): pool.release('other-'+str(index))
                thread.join(2)
                self.assertFalse(thread.is_alive())
                task = self.service._task(self.store.get(sid))
                self.assertEqual(task['status']['state'],
                                 'TASK_STATE_CANCELED' if cancel else 'TASK_STATE_COMPLETED')
                self.assertEqual(len(self.runner.chats), before+(not cancel))
                self.assertEqual(run.admitted, {})

    def test_corrupted_artifact_cannot_be_reported_durable_or_delete_the_sandbox(self):
        self.runner.callback = lambda *_: {'answer': 'Patch prepared', 'outcome': {
            'status': 'completed', 'evidence': ['tests passed'], 'errors': [], 'remaining_work': [],
            'artifacts': [{'name': 'fix.patch', 'content': 'corrupted', 'sha256': 'a' * 64}]}}
        with self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()['id'])
        self.assertEqual(task['metadata']['outcome']['status'], 'partial')
        self.assertEqual(task['metadata']['outcome']['reason'], 'artifact_persistence_failed')
        self.assertNotIn('artifacts', task['metadata']['outcome'])
        self.assertTrue(task['metadata']['resumable'])
        self.assertFalse(self.runner.chats[0].closed)

    def test_cancellation_after_artifact_save_does_not_erase_the_saved_patch(self):
        import hashlib
        artifact = {'name': 'fix.patch', 'content': 'patch',
                    'sha256': hashlib.sha256(b'patch').hexdigest()}
        self.runner.callback = lambda *_: {'answer': 'Patch prepared', 'outcome': {
            'status': 'completed', 'evidence': ['tests passed'], 'errors': [], 'remaining_work': [],
            'artifacts': [artifact]}}
        original, canceled = self.store.save, []
        def save(sid, agent, messages, role, config):
            value = original(sid, agent, messages, role, config)
            if not canceled and config.get('_ax_delegation', {}).get('outcome', {}).get('artifacts'):
                canceled.append(True)
                self.service.jobs[sid].canceled.set()
            return value
        with patch.object(self.store, 'save', save), self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()['id'])
        self.assertEqual(task['status']['state'], 'TASK_STATE_CANCELED')
        self.assertEqual(task['metadata']['outcome']['artifacts'], [artifact])

    def test_artifact_store_failure_keeps_the_child_sandbox_for_retry(self):
        import hashlib
        artifact = {'name': 'fix.patch', 'content': 'patch',
                    'sha256': hashlib.sha256(b'patch').hexdigest()}
        self.runner.callback = lambda *_: {'answer': 'Patch prepared', 'outcome': {
            'status': 'completed', 'evidence': ['tests passed'], 'errors': [], 'remaining_work': [],
            'artifacts': [artifact]}}
        original, failed = self.store.save, []
        def save(sid, agent, messages, role, config):
            meta = config.get('_ax_delegation', {})
            if not failed and meta.get('outcome', {}).get('artifacts'):
                failed.append(True)
                raise OSError('test database outage')
            return original(sid, agent, messages, role, config)
        with patch.object(self.store, 'save', save), self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()['id'])
        self.assertEqual(task['metadata']['outcome']['reason'], 'artifact_persistence_failed')
        self.assertEqual(task['metadata']['outcome']['status'], 'partial')
        self.assertTrue(task['metadata']['resumable'])
        self.assertFalse(self.runner.chats[0].closed)
        self.assertTrue(self.runner.chats[0].suspended)

    def test_artifacts_are_durable_before_completed_child_is_deleted(self):
        import hashlib
        artifact = {'name': 'fix.patch', 'content': 'unpublished patch',
            'sha256': hashlib.sha256(b'unpublished patch').hexdigest()}
        self.runner.callback = lambda *_: {'answer': 'Local patch prepared', 'outcome': {
            'status': 'completed', 'evidence': ['tests passed'], 'errors': [], 'remaining_work': [],
            'artifacts': [artifact]}}
        original = FakeChat.close
        def close(chat):
            saved = self.store.get(chat.session_id)
            self.assertEqual(saved['roleConfig']['_ax_delegation']['outcome']['artifacts'], [artifact])
            original(chat)
        with patch.object(FakeChat, 'close', close), self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()['id'])
        self.assertEqual(task['status']['state'], 'TASK_STATE_COMPLETED')
        self.assertEqual(task['metadata']['outcome']['artifacts'], [artifact])
        self.assertTrue(self.runner.chats[0].closed)
        reopened = SessionStore(self.temporary.name)
        self.assertEqual(reopened.get(task['id'])['roleConfig']['_ax_delegation']['outcome']['artifacts'], [artifact])

    @patch.dict(RUNTIME['limits'], artifact_bytes=300 * 1024)
    def test_binary_artifact_is_durable_before_cleanup_and_readable_after_api_reopen(self):
        import base64
        import hashlib
        from popot_agents.artifacts import collect_artifacts
        from pathlib import Path
        data = b'\x89PNG\r\n\x1a\n' + bytes(range(256)) * 1000
        with tempfile.TemporaryDirectory() as workspace:
            target = Path(workspace) / 'artifacts'
            target.mkdir()
            (target / 'screenshot.png').write_bytes(data)
            artifacts = collect_artifacts(workspace)
        self.runner.callback = lambda *_: {'answer': 'Browser check completed', 'outcome': {
            'status': 'completed', 'evidence': ['UI check passed'], 'errors': [], 'remaining_work': [],
            'artifacts': artifacts}}
        original = FakeChat.close
        def close(chat):
            saved = self.store.get(chat.session_id)['roleConfig']['_ax_delegation']['outcome']['artifacts']
            self.assertEqual(saved, artifacts)
            original(chat)
        with patch.object(FakeChat, 'close', close), self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()['id'])
        self.assertTrue(self.runner.chats[0].closed)
        self.assertEqual(task['metadata']['outcome']['status'], 'completed')
        stored = SessionStore(self.temporary.name).get(task['id'])['roleConfig']['_ax_delegation']['outcome']['artifacts'][0]
        restored = base64.b64decode(stored['content'], validate=True)
        self.assertEqual(restored, data)
        self.assertEqual(stored['sha256'], hashlib.sha256(restored).hexdigest())

    def test_consumed_child_comment_is_preserved_in_server_assignment_on_resume(self):
        message = 'Require 100% coverage'
        def first(chat, task):
            item = self.store.enqueue_intervention(chat.session_id, message)
            return {'answer': 'Checks pending', 'interventionIds': [item['id']],
                    'outcome': {'status': 'partial'}}
        self.runner.callback = first
        with self.service.workflow(self.parent, time.monotonic() + 5, max_turns=4), self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()['id'])
            def resumed(chat, task):
                self.assertIn(message, self.service.turn_context(chat.session_id)['assignments'])
                return {'answer': 'verified', 'outcome': {'status': 'completed'}}
            self.runner.callback = resumed
            self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', {'message': {
                'messageId': 'continue-comment', 'taskId': task['id'], 'role': 'ROLE_USER',
                'parts': [{'text': 'Finish the checks'}]}})
            resumed_task = self.wait_task(task['id'])
            self.assertEqual(resumed_task['status']['state'], 'TASK_STATE_COMPLETED')
            self.assertEqual(resumed_task['metadata']['outcome']['status'], 'completed')

    def test_consultation_cannot_edit_publish_or_delegate(self):
        from ax_local.worker.delegation import make_tools
        self.sdk_server()
        env = self.service.worker_environment(self.parent, self.roles['tech_lead'])
        delegate = make_tools(env)['delegate_task']['call']
        self.runner.callback = lambda chat, task: {'answer': 'Advice', 'outcome': {'status': 'completed'}}
        self.roles['backend_engineer'].update(tools=['bash', 'write_file', 'read_file', 'calculate'],
            allowed_roles=['qa_engineer'], permissions={'shell': True},
            mcpServers={'github': {'tools': ['get_file_contents', 'create_pull_request']}})
        metadata = {'run_id': 'run'}
        with self.service.workflow(self.parent, time.monotonic() + 900, max_turns=4, metadata=metadata), \
                self.service.turn(self.parent, 5):
            task = json.loads(delegate({'role': 'backend_engineer', 'stage': 'consultation',
                                        'task': 'Explain the deployment'}, timeout_seconds=3, call_id='one'))
            sid = task['sessionId']
            self.assertEqual(task['stage'], 'consultation')
            parent = SimpleNamespace(restore=Mock(), get_checkpoint=lambda: {
                'failed_delegations': [[['backend_engineer', 'Explain'], {'session_id': sid, 'pending': True}]]})
            self.service.await_children(self.parent, parent, [], time.monotonic() + 3)
            completed = parent.restore.call_args.kwargs['checkpoint']['completed_delegations']
            self.assertEqual(completed[sid]['stage'], 'consultation')
            self.assertIsNone(metadata['publication_owner'])
            config = self.store.get(sid)['roleConfig']
            self.assertEqual(config['tools'], ['read_file', 'calculate'])
            self.assertFalse(config['permissions']['shell'])
            self.assertTrue(config['_disable_delegation'])
            self.assertEqual(config['mcpServers']['github']['tools'], ['get_file_contents'])
            self.assertIn('bash', self.roles['backend_engineer']['tools'])
            with self.assertRaisesRegex(A2AError, 'preserve the consultation'):
                self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', {'message': {
                    'messageId': 'two', 'role': 'ROLE_USER', 'taskId': sid, 'parts': [{'text': 'Publish'}]}})

    def test_api_rejects_consultation_for_qa(self):
        self.roles['tech_lead']['allowed_roles'].append('qa_engineer')
        with self.service.turn(self.parent, 5), self.assertRaisesRegex(A2AError, 'implementation specialist'):
            self.service.dispatch(self.token, 'qa_engineer', 'SendMessage', {'message': {
                'messageId': 'one', 'role': 'ROLE_USER', 'parts': [{'text': 'Verify'}],
                'metadata': {'stage': 'consultation'}}})

    def test_active_pr_assessment_reuses_worker_and_retry_after_completion(self):
        finish = threading.Event()
        self.runner.callback = lambda chat, task: finish.wait(3)
        def submit(message, text, revision):
            return self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', {'message': {
                'messageId': message, 'role': 'ROLE_USER', 'parts': [{'text': text}],
                'metadata': {'stage': 'pr_readiness', 'revision': revision}}})['task']
        requirements = {'repository': 'team/repo', 'pullRequest': 74, 'coverage_scope': 'project',
                        'minimum_coverage': 100, 'issues': True, 'repair': True}
        metadata = {'run_id': 'run', 'pr_requirements': requirements}
        with self.service.workflow(self.parent, time.monotonic() + 10, max_turns=4, metadata=metadata), self.service.turn(self.parent, 5):
            with self.assertRaisesRegex(A2AError, 'role with pr_readiness'):
                submit('one', 'Assess CI', 'a' * 40)
            self.roles['backend_engineer']['tools'].append('pr_readiness')
            try:
                first = submit('one', 'Assess CI', 'a' * 40)
                self.assertTrue(self.runner.entered.wait(1))
                self.assertEqual(self.service.turn_context(first['id'])['stage'], 'pr_readiness')
                # During recovery the root contract may be reloaded after the child.
                metadata.pop('pr_requirements')
                context = self.service.turn_context(first['id'])
                self.assertEqual(context['pr_requirements'], requirements)
                self.assertEqual(context['target_revision'], 'a' * 40)
                metadata['authorization'] = ['Use another pull request']
                self.assertIsNone(self.service.turn_context(first['id']).get('pr_requirements'))
                metadata.pop('authorization')
                metadata['pr_requirements'] = {**requirements, 'pullRequest': 75}
                self.assertIsNone(self.service.turn_context(first['id']).get('pr_requirements'))
                metadata['pr_requirements'] = requirements
                self.assertEqual(submit('two', 'Inspect the PR head', 'a' * 40)['id'], first['id'])
                self.assertNotEqual(submit('three', 'Inspect the updated PR', 'b' * 40)['id'], first['id'])
                self.assertIsNone(metadata['publication_owner'])
            finally:
                finish.set()
            result = self.wait_task(first['id'])
            self.assertEqual(result['metadata']['stage'], 'pr_readiness')
            self.assertEqual(submit('two', 'Inspect the PR head', 'a' * 40)['id'], first['id'])
            self.assertEqual(self.service.grants[self.parent].run.calls, 2)

    def test_child_revision_observations_reach_task_and_durable_parent(self):
        with self.service.workflow(self.parent, time.monotonic() + 5, max_turns=4,
                metadata={'run_id': 'current-run'}):
            with self.service.turn(self.parent, .1): task = self.send()
            self.wait_task_internal(task['id'])
            saved = self.store.get(task['id'])
            receipt = {'kind': 'revision', 'source': 'tool_result', 'status': 'observed',
                'revision': 'a' * 40, 'revisionSource': 'pr_head', 'repository': 'example/repo',
                'pullRequest': 46, 'observedAt': '2026-11-05T22:19:00Z', 'runId': 'current-run',
                'callId': 'head-read', 'outputSha256': 'b' * 64, 'tool': 'mcp__github__pull_request_read'}
            push = {k: receipt[k] for k in ('runId', 'source', 'status', 'repository', 'pullRequest')}
            push.update(kind='publication', tool='bash', exitCode=0, callId='push', observedAt='2026-11-05T22:20:00Z')
            checks = {**receipt, 'kind': 'ci', 'revisionSource': 'pr_checks', 'status': 'failed',
                      'summary': 'CI failures: suite', 'callId': 'checks', 'observedAt': '2026-11-05T22:21:00Z'}
            suite = {k: v for k, v in receipt.items() if k not in {'revisionSource', 'repository', 'pullRequest'}}
            suite.update(kind='checks', status='passed', tool='run_checks', exitCode=0,
                         summary='1641 passed, 32 skipped', skipCount=32, workingTreeClean=True)
            saved['roleConfig']['_work_evidence'] = [{**receipt, 'command': 'private command', 'raw_output': 'private'},
                {**push, 'command': 'private command'}, {**push, 'exitCode': 1}, checks, suite,
                {**receipt, 'runId': 'old-run'}, {**receipt, 'revisionSource': 'git_head'},
                {**receipt, 'status': 'failed'}, {**receipt, 'revision': 'not-a-sha'}]
            self.store.save(task['id'], saved['agent'], saved['messages'], saved['role'], saved['roleConfig'])
            expected = [{**r, 'sourceSessionId': task['id']} for r in (receipt, push, checks, suite)]
            self.assertEqual(self.service._task(self.store.get(task['id']))['metadata'].get('observations'), expected)
            class Parent:
                def get_checkpoint(inner):
                    return {'failed_delegations': [[['backend_engineer', 'implement'],
                        {'session_id': task['id'], 'pending': True}]]}
                def restore(inner, history, **options): inner.checkpoint = options['checkpoint']
            parent = Parent()
            diagnostic = {'code': 'request_failed', 'stage': 'worker_send', 'error_type': 'RuntimeError'}
            saved['roleConfig']['_ax_delegation']['failure'] = {**diagnostic, 'internal': 'private'}
            self.store.save(task['id'], saved['agent'], saved['messages'], saved['role'], saved['roleConfig'])
            self.service.await_children(self.parent, parent, [], time.monotonic() + 3)
            self.assertEqual(parent.checkpoint['completed_delegations'][task['id']]['failure'], diagnostic)
            self.assertEqual(parent.checkpoint['completed_delegations'][task['id']]['observations'], expected)

    def test_standalone_implementation_role_keeps_its_verification_ownership(self):
        root = 'f' * 16
        env = self.service.worker_environment(root, self.roles['backend_engineer'])
        token = env['AX_DELEGATION_TOKEN']
        with self.service.workflow(root, time.monotonic() + 5, max_turns=4), self.service.turn(root, 5):
            self.assertEqual(self.service.turn_context(root)['verification_owner'], root)
            task = self.send(token=token, role='qa_engineer')
            result = self.wait_task(task['id'], token=token, role='qa_engineer')
            self.assertEqual(result['status']['state'], 'TASK_STATE_COMPLETED')

    def test_root_owns_verification_and_child_cannot_duplicate_it(self):
        self.roles['frontend_engineer'] = {**self.roles['backend_engineer'], '_ax_role': 'frontend_engineer',
                                           'allowed_roles': []}
        self.roles['backend_engineer']['allowed_roles'] = ['qa_engineer', 'frontend_engineer']
        checked = []
        def attempt_duplicate(chat, task):
            environment = self.service.worker_environment(chat.session_id, chat.config)
            token = environment['AX_DELEGATION_TOKEN']
            self.assertNotIn('qa_engineer', json.loads(environment.get('AX_DELEGATION_ROLES', '[]')))
            with self.assertRaisesRegex(A2AError, 'verification owner'):
                self.send(token=token, role='qa_engineer', message_id='duplicate-check')
            with self.assertRaisesRegex(A2AError, 'verification owner'):
                self.service.dispatch(token, 'frontend_engineer', 'SendMessage', {'message': {
                    'messageId': 'takeover', 'role': 'ROLE_USER', 'parts': [{'text': 'Integrate'}],
                    'metadata': {'integration_owner': True}}})
            checked.append(chat.session_id)
            return {'answer': 'Implementation ready'}
        self.runner.callback = attempt_duplicate
        with self.service.workflow(self.parent, time.monotonic() + 5, max_turns=4,
                metadata={'turns': 1, 'run_id': 'ownership-test'}), self.service.turn(self.parent, 5):
            context = self.service.turn_context(self.parent)
            self.assertEqual(context['verification_owner'], self.parent)
            task = self.send()
            child_id = task['id']
            self.wait_task(child_id)
            self.assertEqual(checked, [child_id])

    def test_same_revision_review_and_qa_overlap_with_reserved_capacity(self):
        from ax_local.api.worker_queue import WorkerQueue
        self.policy['max_depth']=2
        self.runner.worker_queue=pool=WorkerQueue(10,1)
        root=pool.acquire(self.parent)
        self.addCleanup(pool.release,self.parent,root)
        self.roles['code_reviewer']={**self.roles['qa_engineer'],'_ax_role':'code_reviewer'}
        self.roles['code_reviewer']['allowed_roles']=['backend_engineer']
        self.roles['qa_engineer']['allowed_roles']=['backend_engineer']
        self.roles['tech_lead']['allowed_roles']=['code_reviewer','qa_engineer']
        original=self.runner.start_chat
        def start(sid,config,**kwargs):
            name = 'popot-chat-'+sid
            token=pool.acquire(name,reservation=config['_ax_delegation']['pool_reservation'])
            chat=original(sid,config,**kwargs)
            chat.container_name=name
            close=chat.close
            def release():
                close();pool.release(name,token)
            chat.close=release
            return chat
        self.runner.start_chat=start
        entered={r:threading.Event() for r in ('code_reviewer','qa_engineer')}
        finish=threading.Event();self.addCleanup(finish.set)
        def callback(chat,task):
            entered[chat.config['_ax_role']].set();finish.wait(2)
            return {'answer':'verified','outcome':{'status':'completed'}}
        self.runner.callback=callback
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4,
                metadata={'turns':1,'authorization':['review only'],'run_id':'run'}),self.service.turn(self.parent,5):
            jobs=[]
            for role in entered:
                task=self.service.dispatch(self.token,role,'SendMessage',{'message':{
                    'messageId':role,'role':'ROLE_USER','parts':[{'text':'verify'}],
                    'metadata':{'revision':'a'*40,'scope_assignment':'verify'}},
                    'configuration':{'returnImmediately':True}})['task']
                jobs.append((role,task['id']))
            self.assertTrue(all(e.wait(1) for e in entered.values()))
            self.assertEqual(pool.reservations['run'],3)
            # Root + two verifiers; spare reservations remain available to nested tasks.
            self.assertEqual(pool.status()['active'],3)
            finish.set()
            for role,sid in jobs:self.wait_task(sid,role=role)
            self.assertEqual(pool.status()['active'],1)
            self.assertEqual(pool.reservations['run'],2)
        wait_for(lambda:pool.status()['active']==1)
        self.assertEqual(pool.reservations,{})

    def test_admission_cleanup_preserves_outcome_when_pool_closes(self):
        from ax_local.api.delegation import Job,Run
        from ax_local.api.worker_queue import WorkerQueue
        pool=WorkerQueue(3,1);pool.acquire('root');pool.reserve('run',2)
        run=Run(time.monotonic()+5,persistent=True,pool=pool,reservation='run',reserved_slots=2)
        config={**self.roles['backend_engineer'],'_ax_delegation':{
            'parent_session_id':self.parent,'root_session_id':self.parent,
            'lineage':['tech_lead','backend_engineer']}}
        job=Job('f'*16,config,'finish',run,run.deadline)
        self.service.jobs[job.session_id]=job
        def callback(*_args):
            pool.close()
            return {'answer':'verified','outcome':{'status':'completed'}}
        self.runner.callback=callback
        self.service._execute(job)
        task=self.service._task(self.store.get(job.session_id))
        self.assertEqual(task['status']['state'],'TASK_STATE_COMPLETED')
        self.assertEqual(task['metadata']['outcome']['status'],'completed')
        self.assertEqual(run.admitted,{})

    def test_admission_depends_on_depth_capacity_instead_of_role_or_revision(self):
        from ax_local.api.delegation import Job,Run
        from ax_local.api.worker_queue import WorkerQueue
        for slots,capacity,revision,expected in [(6,10,'a',True),(6,10,'b',True),
                                                 (5,10,'a',True),(5,5,'a',False)]:
            with self.subTest(slots=slots,capacity=capacity,revision=revision):
                self.policy['max_depth']=5
                pool=WorkerQueue(capacity,1);pool.reserve('run',slots)
                run=Run(time.monotonic()+5,reserved_slots=slots,pool=pool,reservation='run')
                first=Job('a'*16,{'_ax_role':'code_reviewer','allowed_roles':['analyst'],'_ax_delegation':{
                    'revision':'a'*40,'lineage':['tech_lead','code_reviewer']}},'',run,run.deadline)
                second=Job('b'*16,{'_ax_role':'qa_engineer','allowed_roles':['analyst'],'_ax_delegation':{
                    'revision':revision*40,'lineage':['tech_lead','qa_engineer']}},'',run,run.deadline)
                run.admitted[first.session_id]=first
                self.assertEqual(self.service._can_start(second),expected)
                if expected:
                    run.admitted.clear()
                    self.assertTrue(self.service._can_start(second))
                    self.assertEqual(pool.reservations['run'],slots)

    def test_saturated_siblings_leave_reserved_capacity_for_a_nested_leaf(self):
        from ax_local.api.worker_queue import WorkerQueue
        self.runner.worker_queue=pool=WorkerQueue(3,1)
        root=pool.acquire(self.parent)
        self.addCleanup(pool.release,self.parent,root)
        self.roles['code_reviewer']={**self.roles['qa_engineer'],'_ax_role':'code_reviewer',
                                     'allowed_roles':['backend_engineer']}
        self.roles['tech_lead']['allowed_roles'].append('code_reviewer')
        self.roles['analyst']={**self.roles['qa_engineer'],'_ax_role':'analyst'}
        self.roles['backend_engineer']['allowed_roles'].append('analyst')
        original=self.runner.start_chat
        def start(sid,config,**kwargs):
            name='popot-chat-'+sid
            lease=pool.acquire(name,reservation=config['_ax_delegation']['pool_reservation'])
            chat=original(sid,config,**kwargs)
            chat.container_name=name
            close=chat.close
            def release():
                close();pool.release(name,lease)
            chat.close=release
            return chat
        self.runner.start_chat=start
        backend_entered=threading.Event();reviewer_entered=threading.Event()
        allow_leaf=threading.Event();leaf_finished=threading.Event();finish=threading.Event()
        self.addCleanup(allow_leaf.set);self.addCleanup(finish.set)
        def callback(chat,task):
            role=chat.config['_ax_role']
            if role=='backend_engineer':
                backend_entered.set()
                self.assertTrue(allow_leaf.wait(2))
                token=self.service.worker_environment(chat.session_id,chat.config)['AX_DELEGATION_TOKEN']
                leaf=self.send(token=token,role='analyst',task='inspect leaf')
                result=self.wait_task(leaf['id'],token=token,role='analyst')
                self.assertEqual(result['status']['state'],'TASK_STATE_COMPLETED')
                leaf_finished.set()
                self.assertTrue(finish.wait(2))
            elif role=='code_reviewer':
                reviewer_entered.set()
            return {'answer':'verified','outcome':{'status':'completed'}}
        self.runner.callback=callback
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4,
                metadata={'turns':1,'run_id':'run'}),self.service.turn(self.parent,5):
            backend=self.send()
            self.assertTrue(backend_entered.wait(1))
            reviewer=self.send(role='code_reviewer',message_id='review')
            wait_for(lambda:self.service.jobs[reviewer['id']].waiting_for=='capacity')
            self.assertFalse(reviewer_entered.is_set())
            self.assertEqual(pool.reservations['run'],2)
            allow_leaf.set()
            self.assertTrue(leaf_finished.wait(1))
            self.assertFalse(reviewer_entered.is_set())
            finish.set()
            self.assertTrue(reviewer_entered.wait(1))
            for task,role in ((backend,'backend_engineer'),(reviewer,'code_reviewer')):
                self.assertEqual(self.wait_task(task['id'],role=role)['status']['state'],
                                 'TASK_STATE_COMPLETED')
        self.assertEqual(pool.status()['active'],1)
        self.assertEqual(pool.reservations,{})

    def test_reduced_path_reservation_rejects_deeper_child(self):
        from ax_local.api.delegation import Job,Run
        from ax_local.api.worker_queue import WorkerQueue
        from popot_agents.orchestrator.main import WorkerCapacityTimeout
        pool=WorkerQueue(2,1);pool.acquire('root');pool.reserve('run',1)
        run=Run(time.monotonic()+5,reserved_slots=1,pool=pool,reservation='run')
        first=Job('a'*16,{'allowed_roles':['qa_engineer'],'_ax_delegation':{
            'lineage':['tech_lead','backend_engineer']}},'',run,run.deadline)
        self.assertTrue(self.service._can_start(first))
        run.admitted[first.session_id]=first
        leaf=Job('b'*16,{'_ax_delegation':{
            'lineage':['tech_lead','backend_engineer','qa_engineer']}},'',run,run.deadline)
        with self.assertRaises(WorkerCapacityTimeout):self.service._can_start(leaf)

    def test_continuation_preserves_prior_child_assignment_restrictions(self):
        contexts=[]
        def callback(chat,task):
            contexts.append(self.service.turn_context(chat.session_id))
            return {'answer':'checkpoint','outcome':{'status':'partial' if task=='start' else 'completed'}}
        self.runner.callback=callback
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4,
                metadata={'turns':1,'authorization':['authorized scope'],'run_id':'run'}),self.service.turn(self.parent,5):
            first=self.service.dispatch(self.token,'backend_engineer','SendMessage',{'message':{
                'messageId':'start','role':'ROLE_USER','parts':[{'text':'start'}],
                'metadata':{'scope_assignment':'Inspect only. Do not push.'}}})['task']
            self.wait_task(first['id'])
            self.service.dispatch(self.token,'backend_engineer','SendMessage',{'message':{
                'messageId':'finish','taskId':first['id'],'role':'ROLE_USER','parts':[{'text':'finish'}],
                'metadata':{'scope_assignment':'Finish verification.'}}})
            self.wait_task(first['id'])
        self.assertEqual(contexts[-1]['assignments'],['Inspect only. Do not push.','Finish verification.'])
        self.assertNotIn('publication_policy', self.runner.chats[-1].config)
        self.assertNotIn('publication_policy', self.service.store.get(first['id'])['roleConfig'])

    def test_partial_child_resumes_same_sandbox_and_preserves_transcript(self):
        def callback(chat, task):
            if task == 'implement':
                chat.files['work.txt'] = 'verified state'
                return {'answer': 'Tests remain to run',
                        'outcome': {'status': 'partial', 'reason': 'work_budget_exhausted'}}
            self.assertEqual(chat.files['work.txt'], 'verified state')
            return {'answer': 'Checks passed', 'outcome': {'status': 'completed'}}
        self.runner.callback = callback
        with self.service.turn(self.parent, 5):
            first = self.wait_task(self.send()['id'])
            self.assertEqual(first['metadata']['outcome']['status'], 'partial')
            self.assertTrue(first['metadata']['resumable'])
            self.assertTrue(self.runner.chats[0].suspended)
            self.assertFalse(self.runner.chats[0].closed)
            params = {'message': {'messageId': 'continue-1', 'role': 'ROLE_USER',
                                  'taskId': first['id'], 'parts': [{'text': 'Run the remaining checks'}]}}
            resumed = self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', params)['task']
            self.assertEqual(resumed['id'], first['id'])
            result = self.wait_task(first['id'])
            duplicate = self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', params)['task']
            self.assertEqual(duplicate['id'], first['id'])
            self.assertEqual(self.service.grants[self.parent].run.calls, 2)
        self.assertEqual(result['metadata']['outcome']['status'], 'completed')
        self.assertEqual(len(self.runner.chats), 1)
        self.assertEqual(len(self.store.get(first['id'])['messages']), 4)
        self.assertTrue(self.runner.chats[0].closed)

    def test_continuation_rejects_unrecognized_saved_outcome(self):
        self.runner.callback = lambda *_: {'answer': 'Incomplete', 'outcome': {'status': 'partial'}}
        with self.service.turn(self.parent, 5):
            first = self.wait_task(self.send()['id'])
            saved = self.store.get(first['id'])
            saved['roleConfig']['_ax_delegation']['outcome']['status'] = 'unknown'
            self.store.save(first['id'], saved['agent'], saved['messages'], saved['role'], saved['roleConfig'])
            params = {'message': {'messageId': 'continue', 'role': 'ROLE_USER',
                                  'taskId': first['id'], 'parts': [{'text': 'Continue'}]}}
            with self.assertRaisesRegex(A2AError, 'only unfinished'):
                self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', params)
        self.assertEqual(len(self.runner.chats), 1)

    def test_continuation_enforces_parent_role_call_limit_and_missing_checkpoint(self):
        self.runner.callback = lambda *_: {'answer': 'Incomplete', 'outcome': {'status': 'partial'}}
        with self.service.turn(self.parent, 5):
            first = self.wait_task(self.send()['id'])
            params = {'message': {'messageId': 'continue', 'role': 'ROLE_USER',
                                  'taskId': first['id'], 'parts': [{'text': 'Continue'}]}}
            other = '1111111111111111'
            env = self.service.worker_environment(other, self.roles['tech_lead'])
            with self.service.turn(other, 5), self.assertRaisesRegex(A2AError, 'not found'):
                self.service.dispatch(env['AX_DELEGATION_TOKEN'], 'backend_engineer', 'SendMessage', params)
            self.roles['tech_lead']['allowed_roles'].append('qa_engineer')
            with self.assertRaisesRegex(A2AError, 'not found'):
                self.service.dispatch(self.token, 'qa_engineer', 'SendMessage', params)
            with patch.dict(self.policy, {'max_calls_per_turn': 1}), self.assertRaisesRegex(A2AError, 'call limit'):
                self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', params)
            chat, touched = self.service.retained.pop(first['id'])
            with self.assertRaisesRegex(A2AError, 'empty replacement'):
                self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', params)
            chat.close()
        self.assertEqual(len(self.runner.chats), 1)

    def test_concurrent_continuation_has_one_execution_and_duplicate_is_idempotent(self):
        entered, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)
        def callback(chat, task):
            if task != 'implement':
                entered.set()
                finish.wait(2)
            return {'answer': 'Incomplete', 'outcome': {'status': 'partial'}}
        self.runner.callback = callback
        with self.service.turn(self.parent, 5):
            first = self.wait_task(self.send()['id'])
            params = {'message': {'messageId': 'continue-1', 'role': 'ROLE_USER',
                                  'taskId': first['id'], 'parts': [{'text': 'Continue'}]}}
            self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', params)
            self.assertTrue(entered.wait(1))
            duplicate = self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', params)['task']
            self.assertEqual(duplicate['id'], first['id'])
            params['message']['messageId'] = 'continue-2'
            with self.assertRaisesRegex(A2AError, 'already active'):
                self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', params)
            self.assertEqual(self.service.grants[self.parent].run.calls, 2)
            finish.set()
            self.wait_task(first['id'])
        self.assertEqual(len(self.runner.chats), 1)

    def test_native_sdk_continuation_reuses_child_session(self):
        from ax_local.worker.delegation import make_tools
        self.runner.callback = lambda chat, task: {
            'answer': task, 'outcome': {'status': 'partial' if task == 'start' else 'completed'}}
        server = start_a2a_server(self.service, '127.0.0.1', 0)
        self.addCleanup(server.server_close)
        env = self.service.worker_environment(self.parent, self.roles['tech_lead'])
        env['AX_DELEGATION_POLL_SECONDS'] = '0.01'
        tool = make_tools(env)['delegate_task']['call']
        with self.service.turn(self.parent, 5):
            first = json.loads(tool({'role': 'backend_engineer', 'task': 'start'},
                                    timeout_seconds=3, call_id='start'))
            self.assertEqual(first['outcome']['status'], 'partial')
            second = json.loads(tool({'role': 'backend_engineer', 'session_id': first['sessionId'],
                                      'task': 'finish'}, timeout_seconds=3, call_id='continue'))
        self.assertEqual(second.get('outcome', {}).get('status'), 'completed', second)
        self.assertEqual(second['sessionId'], first['sessionId'])
        self.assertEqual(len(self.runner.chats), 1)

    def test_parent_can_continue_child_in_a_later_turn_until_checkpoint_expires(self):
        self.runner.callback = lambda *_: {'answer': 'Incomplete', 'outcome': {'status': 'partial'}}
        with self.service.turn(self.parent, 5):
            first = self.wait_task(self.send()['id'])
        with self.service.turn(self.parent, 5):
            params = {'message': {'messageId': 'later-turn', 'role': 'ROLE_USER',
                                  'taskId': first['id'], 'parts': [{'text': 'Continue'}]}}
            self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', params)
            self.assertTrue(self.wait_task(first['id'])['metadata']['resumable'])
            chat, _ = self.service.retained[first['id']]
            self.service.retained[first['id']] = (chat, time.monotonic() - 10000)
            self.service.maintenance()
            self.assertTrue(chat.closed)
            self.assertFalse(self.wait_task(first['id'])['metadata']['resumable'])
            params['message']['messageId'] = 'expired-turn'
            with self.assertRaisesRegex(A2AError, 'empty replacement'):
                self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', params)
        self.assertEqual(len(self.runner.chats), 1)

    def test_native_sdk_reads_result_when_child_completed_before_continuation(self):
        from ax_local.worker.delegation import make_tools
        revision = 'a' * 40
        self.runner.callback = lambda *_: {'answer': 'Branch verified', 'outcome': {
            'status': 'completed', 'revision': revision, 'evidence': ['Verified published revision']}}
        server = start_a2a_server(self.service, '127.0.0.1', 0)
        self.addCleanup(server.server_close)
        env = self.service.worker_environment(self.parent, self.roles['tech_lead'])
        tool = make_tools(env)['delegate_task']['call']
        with self.service.turn(self.parent, 5):
            first = self.wait_task(self.send()['id'])
            result = json.loads(tool({
                'role': 'backend_engineer', 'session_id': first['id'], 'task': 'Finish work',
                '_scope_revision': revision}, timeout_seconds=3, call_id='late-continue'))
            self.assertNotIn('isError', result)
            self.assertEqual(result['sessionId'], first['id'])
            self.assertTrue(result['continuation_skipped'])
            self.assertEqual(result['outcome']['revision'], revision)
            self.assertEqual(result['answer'], 'Branch verified')
            mismatched = json.loads(tool({
                'role': 'backend_engineer', 'session_id': first['id'], 'task': 'Finish work',
                '_scope_revision': 'b' * 40}, timeout_seconds=3, call_id='different-revision'))
            self.assertTrue(mismatched['isError'])
            self.assertIn('different revision', mismatched['error'])
            self.assertEqual(self.service.grants[self.parent].run.calls, 1)
        self.assertEqual(len(self.runner.chats), 1)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.runner = FakeRunner()
        self.roles = {name: {"agent": "test", "instructions": name, "tools": [],
                             "_ax_role": name}
                      for name in ("tech_lead", "backend_engineer", "qa_engineer")}
        self.roles["tech_lead"]["allowed_roles"] = ["backend_engineer"]
        self.roles["backend_engineer"]["allowed_roles"] = ["qa_engineer", "tech_lead"]
        self.policy = {"enabled": True, "port": 8005, "max_depth": 2,
                       "max_calls_per_turn": 4,
                       "turn_timeout_seconds": 300, "poll_interval_seconds": 0.01}
        self.store = SessionStore(self.temporary.name)
        self.service = DelegationService(self.roles, self.policy, {"test": self.runner}, self.store,
                                         "http://127.0.0.1:8005")
        self.runner.delegation = self.service
        self.addCleanup(self.service.close)
        self.parent = "0123456789abcdef"
        env = self.service.worker_environment(self.parent, self.roles["tech_lead"])
        self.token = env["AX_DELEGATION_TOKEN"]

    def send(self, token=None, role="backend_engineer", message_id="message-1", task="implement"):
        return self.service.dispatch(token or self.token, role, "SendMessage", {
            "message": {"messageId": message_id, "role": "ROLE_USER",
                        "parts": [{"text": task}]},
            "configuration": {"returnImmediately": True},
        })["task"]

    def wait_task(self, task_id, token=None, role="backend_engineer"):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            task = self.service.dispatch(token or self.token, role, "GetTask", {"id": task_id})
            if task["status"]["state"] not in {"TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"}:
                return task
            time.sleep(0.01)
        self.fail("child did not finish")

    def test_invalid_revision_is_rejected_before_delegation(self):
        message = {'messageId': 'invalid-revision', 'role': 'ROLE_USER',
                   'parts': [{'text': 'Review the current source'}],
                   'metadata': {'revision': 'topic-branch'}}
        with self.service.turn(self.parent, 5):
            with self.assertRaisesRegex(A2AError, 'invalid target revision'):
                self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', {'message': message})

    def test_delegates_and_saves_child_transcript_and_parent_link(self):
        with self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()["id"])
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(task["artifacts"][0]["parts"][0]["text"], "child result: implement")
        saved = self.store.get(task["id"])
        self.assertEqual(saved["role"], "backend_engineer")
        self.assertEqual(saved["roleConfig"]["_ax_delegation"]["parent_session_id"], self.parent)
        self.assertEqual(saved["messages"][-1]["content"], "child result: implement")
        self.assertTrue(self.runner.chats[0].closed)
        self.assertNotIn(self.token, str(saved))

    def test_running_child_can_read_only_its_queued_comments(self):
        from urllib import request, error
        self.policy['max_depth'] = 1
        received = []
        def callback(chat, _):
            own = self.store.enqueue_intervention(chat.session_id, 'Change the API contract')
            environment = self.service.worker_environment(chat.session_id, chat.config)
            self.assertNotIn('AX_DELEGATION_ROLES', environment)
            call = request.Request(self.service.base_url + '/interventions', data=b'{}',
                headers={'Authorization': 'Bearer ' + environment['AX_DELEGATION_TOKEN']})
            with request.urlopen(call, timeout=2) as response:
                received.extend(json.load(response)['interventions'])
            self.assertEqual(received[0]['id'], own['id'])
            unauthenticated = request.Request(self.service.base_url + '/interventions', data=b'{}')
            with self.assertRaises(error.HTTPError) as denied:
                request.urlopen(unauthenticated, timeout=2)
            self.assertEqual(denied.exception.code, 403)
            return {'answer': 'child result', 'interventionIds': [own['id']]}
        self.runner.callback = callback
        a2a = start_a2a_server(self.service, '127.0.0.1', 0)
        self.addCleanup(a2a.shutdown)
        with self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()['id'])
        self.assertEqual(task['status']['state'], 'TASK_STATE_COMPLETED')
        self.assertEqual([item['message'] for item in received], ['Change the API contract'])
        self.assertEqual(self.store.pending_interventions(task['id']), [])

    def test_root_call_id_reaches_delegated_session(self):
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4,
                metadata={'turns':1,'request_id':'call-root','run_id':'run'}), \
                self.service.turn(self.parent,5):
            task=self.wait_task(self.send()['id'])
        saved=self.store.get(task['id'])
        self.assertEqual(saved['roleConfig']['_ax_delegation']['root_call_id'],'call-root')
        self.assertEqual(saved['roleConfig']['_ax_delegation']['root_session_id'],self.parent)

    def test_exceeded_coordinator_turn_rejects_child_before_startup(self):
        with self.service.workflow(self.parent,time.monotonic()+30,max_turns=4,
                                   metadata={'turns':5,'original_task':'fix'}):
            with self.service.turn(self.parent,5):
                with self.assertRaisesRegex(A2AError,'turn limit'):
                    self.send()
        self.assertEqual(self.runner.chats,[])

    def test_server_scope_does_not_inherit_generated_continuations(self):
        authority=['Original task; do not publish']
        with self.service.workflow(self.parent,time.monotonic()+30,max_turns=4,
            metadata={'turns':1,'authorization':authority,'original_task':authority[0]}):
            with self.service.turn(self.parent,5):
                context=self.service.turn_context(self.parent)
                self.assertEqual(context['authorization'],authority)
                self.assertEqual(context['assignments'],[])
                self.assertEqual(context['role'],'tech_lead')

    def test_coordinator_can_choose_a_later_integration_owner_over_the_transport(self):
        from ax_local.worker.delegation import make_tools
        self.sdk_server()
        env = self.service.worker_environment(self.parent, self.roles['tech_lead'])
        delegate = make_tools(env)['delegate_task']['call']
        self.runner.callback = lambda chat, task: {'answer': 'Done', 'outcome': {'status': 'completed'}}
        metadata = {'run_id': 'run'}
        with self.service.workflow(self.parent, time.monotonic() + 900, max_turns=4, metadata=metadata), \
                self.service.turn(self.parent, 5):
            initial = {'role': 'backend_engineer', 'task': 'Inspect dependencies'}
            first = json.loads(delegate(initial, timeout_seconds=3, call_id='one'))
            self.assertIsNone(metadata['publication_owner'])
            selected = {**initial, 'task': 'Integrate edits', 'integration_owner': True}
            second = json.loads(delegate(selected, timeout_seconds=3, call_id='two'))
            self.assertNotEqual(first['sessionId'], second['sessionId'])
            self.assertEqual(metadata['publication_owner'], second['sessionId'])
            self.wait_task(first['sessionId'])
            self.wait_task(second['sessionId'])

    def test_api_rejects_an_invalid_or_conflicting_integration_owner(self):
        self.roles['tech_lead']['allowed_roles'].append('qa_engineer')
        finish = threading.Event()
        self.runner.callback = lambda chat, task: finish.wait(5)
        with self.service.workflow(self.parent, time.monotonic() + 900, max_turns=4), self.service.turn(self.parent, 5):
            def assign(key, role='backend_engineer', **extra):
                return self.service.dispatch(self.token, role, 'SendMessage', {'message': {
                    'messageId': key, 'role': 'ROLE_USER', 'parts': [{'text': 'Integrate'}],
                    'metadata': {'integration_owner': True, **extra}}})['task']
            with self.assertRaisesRegex(A2AError, 'integration_owner'):
                assign('bad', integration_owner='yes')
            with self.assertRaisesRegex(A2AError, 'integration_owner'):
                assign('advice', stage='consultation')
            with self.assertRaisesRegex(A2AError, 'integration_owner'):
                assign('qa', role='qa_engineer')
            owner = assign('one')
            try:
                self.assertTrue(self.runner.entered.wait(1))
                self.assertEqual(assign('one')['id'], owner['id'])
                with self.assertRaisesRegex(A2AError, 'integration_owner'):
                    assign('two')
            finally:
                finish.set()
            self.wait_task(owner['id'])

    def test_reviewer_handoff_assigns_backend_publication_owner(self):
        reviewer = 'f' * 16
        self.roles['code_reviewer'] = {'agent': 'test', 'instructions': 'review',
                                       'tools': [], '_ax_role': 'code_reviewer',
                                       'allowed_roles': ['backend_engineer']}
        token = self.service.worker_environment(reviewer, self.roles['code_reviewer'])['AX_DELEGATION_TOKEN']
        with self.service.workflow(reviewer, time.monotonic() + 5, max_turns=4), self.service.turn(reviewer, 5):
            self.assertIsNone(self.service.turn_context(reviewer)['publication_owner'])
            child = self.service.dispatch(token, 'backend_engineer', 'SendMessage', {'message': {
                'messageId': 'one', 'role': 'ROLE_USER', 'parts': [{'text': 'fix approved finding'}],
                'metadata': {'integration_owner': True}}})['task']
            self.assertEqual(self.service.turn_context(reviewer)['publication_owner'], child['id'])
            self.wait_task(child['id'], token=token)

    def test_child_tool_observation_is_persisted_before_its_turn_finishes(self):
        from popot_agents.work_evidence import observe_tool_result
        entered, release = threading.Event(), threading.Event()
        def callback(chat, task):
            emit_progress('work_evidence', receipt=observe_tool_result('bash', {'command':'git push'},
                'exit_code=0\n old..new HEAD -> fix\n', 'push'))
            entered.set()
            release.wait(3)
        self.runner.callback = callback
        try:
            with self.service.turn(self.parent, 5):
                task = self.send()
                self.assertTrue(entered.wait(1))
                saved = self.store.get(task['id'])
                self.assertEqual(saved['roleConfig']['_work_evidence'][0]['kind'], 'publication')
                self.assertNotIn('outcome', saved['roleConfig']['_ax_delegation'])
                release.set()
                self.wait_task(task['id'])
                self.assertEqual(len(self.store.get(task['id'])['roleConfig']['_work_evidence']), 1)
        finally:
            release.set()

    def test_child_deadline_uses_call_budget_and_cannot_extend_parent_deadline(self):
        remaining = []
        self.runner.callback = lambda chat, _: remaining.append(
            self.service.grants[chat.session_id].deadline - time.monotonic())
        with self.service.turn(self.parent, 50):
            for index, budget in enumerate((2, 500)):
                task = self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', {
                    'message': {'messageId': f'budget-{index}', 'role': 'ROLE_USER',
                                'parts': [{'text': 'review'}], 'metadata': {'timeout_seconds': budget}},
                    'configuration': {'returnImmediately': True},
                })['task']
                self.assertEqual(self.wait_task(task['id'])['status']['state'], 'TASK_STATE_COMPLETED')
        self.assertGreater(remaining[0], 0)
        self.assertLessEqual(remaining[0], 2)
        self.assertLessEqual(remaining[1], 50)

    def test_invalid_call_budget_does_not_start_a_child(self):
        with self.service.turn(self.parent, 50):
            for budget in (0, -1, True, '2', float('nan'), float('inf')):
                with self.subTest(budget=budget), self.assertRaisesRegex(A2AError, 'timeout_seconds'):
                    self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', {
                        'message': {'messageId': 'bad-budget', 'role': 'ROLE_USER',
                                    'parts': [{'text': 'review'}], 'metadata': {'timeout_seconds': budget}},
                        'configuration': {'returnImmediately': True},
                    })
        self.assertFalse(self.runner.chats)

    def test_child_uses_its_role_profile_instead_of_the_parent_provider(self):
        child_runner = FakeRunner()
        child_runner.delegation = self.service
        self.service.runners['child_provider'] = child_runner
        self.roles['backend_engineer']['agent'] = 'child_provider'
        with self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()['id'])
        self.assertEqual(task['status']['state'], 'TASK_STATE_COMPLETED')
        self.assertEqual(self.runner.chats, [])
        self.assertEqual(len(child_runner.chats), 1)
        self.assertTrue(child_runner.chats[0].closed)
        self.assertEqual(self.store.get(task['id'])['agent'], 'child_provider')

    def test_nested_child_progress_reaches_parent_before_final_answer_via_a2a(self):
        from ax_local.worker.delegation import make_tools
        received, completed = [], threading.Event()
        server = start_a2a_server(self.service, '127.0.0.1', 0)
        self.addCleanup(server.server_close)

        def delegate(session_id, config, role):
            env = self.service.worker_environment(session_id, config)
            env['AX_DELEGATION_POLL_SECONDS'] = '0.01'
            tools = make_tools(env)
            return json.loads(tools['delegate_task']['call'](
                {'role': role, 'task': 'inspect'}, timeout_seconds=5, call_id=session_id + '-inspect'))

        def notify(message):
            received.append(message)
            if json.loads(message).get('agent_role') == 'qa_engineer' and json.loads(message).get('name') == 'mcp__github__pull_request_read':
                completed.set()

        def callback(chat, _):
            emit_progress('model_request', model=chat.config['_ax_role'] + '-model')
            if chat.config['_ax_role'] == 'backend_engineer':
                result = delegate(chat.session_id, chat.config, 'qa_engineer')
                self.assertEqual(result.get('state'), 'TASK_STATE_COMPLETED', result)
            else:
                emit_progress('tool_call', name='mcp__github__pull_request_read',
                              arguments={'token': 'PRIVATE'})
                if not completed.wait(2):
                    raise RuntimeError('child progress was not received before completion')

        self.runner.callback = callback
        with self.service.turn(self.parent, 10), observe_progress(notify):
            result = delegate(self.parent, self.roles['tech_lead'], 'backend_engineer')
        self.assertTrue(completed.is_set(), received)
        self.assertEqual(result.get('state'), 'TASK_STATE_COMPLETED', result)
        self.assertEqual(sum(json.loads(m).get('agent_role') == 'qa_engineer' and json.loads(m).get('name') == 'mcp__github__pull_request_read' for m in received), 1)
        events = [json.loads(message) for message in received]
        self.assertTrue(any(event.get('event') == 'model_request' and
            event.get('agent_role') == 'backend_engineer' and
            event.get('agent_session_id') == self.runner.chats[0].session_id for event in events))
        self.assertTrue(any(event.get('name') == 'mcp__github__pull_request_read' and
            event.get('agent_session_id') == self.runner.chats[1].session_id for event in events))
        parent_id, child_id = (chat.session_id for chat in self.runner.chats)
        for event in events:
            self.assertEqual(event['root_session_id'], self.parent)
            if event['event'] in {'model_request', 'tool_call', 'completed'}:
                self.assertEqual(event['model'], event['agent_role'] + '-model')
            self.assertEqual(event['parent_session_id'],
                             parent_id if event['agent_session_id'] == child_id else self.parent)
        self.assertNotIn('PRIVATE', json.dumps(received))
        wait_for(lambda: not self.service.jobs)
        self.assertTrue(all(chat.closed for chat in self.runner.chats))

    def test_child_activity_is_bounded_and_cannot_be_read_by_another_parent(self):
        ready, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)
        def callback(*_):
            for _ in range(100):
                emit_progress('model_request')
                emit_progress('tool_call', name='read_file', arguments={'path': 'app.py', 'token': 'PRIVATE'})
            ready.set()
            finish.wait(3)
        self.runner.callback = callback
        other = '1111111111111111'
        other_env = self.service.worker_environment(other, self.roles['tech_lead'])
        with self.service.turn(self.parent, 5), self.service.turn(other, 5):
            task_id = self.send()['id']
            self.assertTrue(ready.wait(2))
            task = self.service.dispatch(self.token, 'backend_engineer', 'GetTask', {'id': task_id})
            activity = task['metadata'].get('activity', [])
            self.assertEqual(len(activity), 64)
            self.assertTrue(all(json.loads(a['message']).get('agent_role') == 'backend_engineer' for a in activity))
            self.assertEqual([a['seq'] for a in activity], sorted(set(a['seq'] for a in activity)))
            with self.assertRaises(A2AError):
                self.service.dispatch(other_env['AX_DELEGATION_TOKEN'], 'backend_engineer',
                                      'GetTask', {'id': task_id})
            finish.set()
            task = self.wait_task(task_id)
            self.assertEqual(task['status']['state'], 'TASK_STATE_COMPLETED')
            self.assertIn('activity', task['metadata'])
            self.assertNotIn('PRIVATE', json.dumps(task))

    def test_large_progress_does_not_hide_completed_child_result_over_a2a(self):
        from ax_local.worker.delegation import make_tools
        from popot_agents.runtime_config import RUNTIME

        server = start_a2a_server(self.service, '127.0.0.1', 0)
        self.addCleanup(server.server_close)
        env = self.service.worker_environment(self.parent, self.roles['tech_lead'])
        env['AX_DELEGATION_POLL_SECONDS'] = '0.01'
        delegate = make_tools(env)['delegate_task']['call']
        received = []

        def callback(*_):
            for index in range(60):
                emit_progress('assistant_reasoning', content='x' * 10000, index=index)
            emit_progress('assistant_reasoning', content=('🔍\\"\n' * 100000))

        self.runner.callback = callback
        with self.service.turn(self.parent, 10), observe_progress(received.append):
            result = json.loads(delegate({'role': 'backend_engineer', 'task': 'inspect'},
                                         timeout_seconds=8, call_id='large-progress'))
        self.assertEqual(result.get('state'), 'TASK_STATE_COMPLETED', result)
        self.assertFalse(result.get('isError'), result)
        self.assertEqual(result['answer'], 'child result: inspect')
        self.assertTrue(any(json.loads(item).get('truncated') for item in received))
        saved = self.store.get(result['sessionId'])
        activity = saved['roleConfig']['_ax_delegation']['activity']
        self.assertLessEqual(len(json.dumps(activity).encode()),
                             min(65536, RUNTIME['limits']['history_bytes'] // 4))
        self.assertTrue(all(len(json.dumps(item).encode()) <= 16384 for item in activity))
        self.assertEqual(activity[-1]['seq'], 63)  # Start, 61 harness events, completion.
        self.assertEqual([item['seq'] for item in activity], sorted({item['seq'] for item in activity}))

    def test_persisted_progress_leaves_room_for_a_large_task_result(self):
        from google.protobuf.json_format import MessageToDict, ParseDict
        from a2a.types import a2a_pb2 as types
        from popot_agents.runtime_config import RUNTIME

        with self.service.turn(self.parent, 5):
            task_id = self.wait_task(self.send()['id'])['id']
            wait_for(lambda: not self.service.jobs)
            saved = self.store.get(task_id)
            meta = saved['roleConfig']['_ax_delegation']
            # Simulate a stored Task from before byte limits, including JSON
            # escaping and Unicode expansion beyond plain text length.
            meta['activity'] = [{'seq': index, 'message': json.dumps({
                'event': 'tool_result', 'agent_role': 'qa_engineer',
                'output': '🧪\\"\n' * 5000}, ensure_ascii=False)} for index in range(1, 65)]
            meta['answer'] = 'verified ' * 55000
            self.store.save(task_id, saved['agent'], saved['messages'], saved['role'], saved['roleConfig'])
            task = self.service.dispatch(self.token, 'backend_engineer', 'GetTask', {'id': task_id})
            wire = MessageToDict(ParseDict(task, types.Task()))
            payload = json.dumps({'jsonrpc': '2.0', 'id': 'response-id', 'result': {'task': wire}}).encode()
            self.assertLessEqual(len(payload), RUNTIME['limits']['history_bytes'] + 4096)
            self.assertEqual(task['artifacts'][0]['parts'][0]['text'], meta['answer'])
            # Returned progress is reduced without changing the saved answer.
            self.assertEqual(self.store.get(task_id)['roleConfig']['_ax_delegation']['answer'], meta['answer'])

    def test_progress_with_unicode_and_escaping_obeys_a_custom_small_byte_budget(self):
        from ax_local.api.delegation import Job, Run
        from popot_agents.runtime_config import RUNTIME

        run = Run(time.monotonic() + 5)
        job = Job('f' * 16, {'_ax_role': 'backend_engineer'}, '', run, run.deadline)
        with patch.dict(RUNTIME['limits'], {'history_bytes': 8192}):
            for index in range(10):
                self.service._record_progress(job, json.dumps({
                    'event': 'assistant_reasoning', 'agent_role': 'qa_engineer', 'agent_session_id': 'd'*16,
                    'model': 'child-model',
                    'root_session_id': 'a' * 16, 'parent_session_id': 'b' * 16,
                    'reasoning_details': [{'text': '🧪\\"\n' * 5000}], 'index': index}, ensure_ascii=False))
        self.assertTrue(job.activity)
        self.assertLessEqual(len(json.dumps(list(job.activity)).encode()), 2048)
        self.assertEqual(job.activity[-1]['seq'], 10)
        event = json.loads(job.activity[-1]['message'])
        self.assertEqual(event['agent_role'], 'qa_engineer')
        self.assertEqual(event['agent_session_id'], 'd'*16)
        self.assertEqual(event['root_session_id'], 'a' * 16)
        self.assertEqual(event['parent_session_id'], 'b' * 16)
        self.assertTrue(event['truncated'])
        self.assertEqual(event['model'], 'child-model')


    def test_denies_unavailable_role_even_if_request_claims_other_parent(self):
        with self.service.turn(self.parent, 5), self.assertRaisesRegex(A2AError, "not allowed"):
            self.send(role="qa_engineer")
        self.assertEqual(self.runner.chats, [])

    def test_capability_is_invalid_outside_parent_turn_or_after_revoke(self):
        with self.assertRaises(A2AError):
            self.send()
        self.service.revoke(self.parent)
        with self.assertRaises(A2AError):
            self.send()

    def test_repeated_message_id_does_not_spawn_another_child(self):
        with self.service.turn(self.parent, 5):
            first = self.wait_task(self.send()["id"])
            second = self.send()
            self.assertEqual(first["id"], second["id"])
            with self.assertRaisesRegex(A2AError, "different"):
                self.send(task="changed input")
        self.assertEqual(len(self.runner.chats), 1)

    def test_workflow_child_survives_parent_turn_and_finishes_before_parent_resumes(self):
        entered, release = threading.Event(), threading.Event()
        def callback(chat, task):
            entered.set()
            release.wait(2)
            return {'answer':'child checked', 'outcome':{'status':'completed',
                'evidence':['child receipt'], 'errors':[], 'remaining_work':[]}}
        self.runner.callback = callback
        with self.service.workflow(self.parent, time.monotonic()+5, max_turns=4):
            with self.service.turn(self.parent, .1):
                task=self.send(); self.assertTrue(entered.wait(1))
                job=self.service.jobs[task['id']]
                self.assertGreater(job.deadline, self.service.grants[self.parent].deadline)
                self.assertTrue(task['metadata']['durable'])
            self.assertFalse(job.canceled.is_set())
            release.set()
            class Parent:
                def get_checkpoint(inner):
                    return {'messages':[{'role':'tool','content':json.dumps({'sessionId':task['id'],'pending':True})}],
                        'failed_delegations':[[['backend_engineer','implement'],{'session_id':task['id'],'pending':True}]],
                        'outcome':{'status':'partial'}}
                def restore(inner, history, **options): inner.checkpoint=options['checkpoint']
            parent=Parent()
            self.assertTrue(self.service.await_children(self.parent,parent,[],time.monotonic()+3))
            self.assertEqual(parent.checkpoint['failed_delegations'],[])
            self.assertEqual(parent.checkpoint['completed_delegations'][task['id']]['outcome']['status'],'completed')
            self.assertEqual(json.loads(parent.checkpoint['messages'][0]['content'])['state'],'TASK_STATE_COMPLETED')

    def test_parent_readiness_retry_keeps_the_child_receipt_and_does_not_repeat_work(self):
        from popot_agents.orchestrator.main import AgentResumeError
        failure = AgentResumeError('readiness timeout')
        failure.diagnostic = {'phase': 'Running', 'reason': 'TaskRunning',
                              'operation': 'wait_for_chat', 'probe': 'AX ssh timed out'}
        self.runner.callback = lambda *_: {'answer': 'published once', 'outcome': {
            'status': 'completed', 'evidence': ['one verified publication'], 'errors': [], 'remaining_work': []}}
        with self.service.workflow(self.parent, time.monotonic()+5, max_turns=4):
            with self.service.turn(self.parent, .1): task = self.send()
            self.wait_task_internal(task['id'])
            parent = SimpleNamespace(runner=SimpleNamespace(worker_pool=object()),
                after_turn=Mock(), resume=Mock(side_effect=[failure, None]), restore=Mock(), send=Mock(),
                get_checkpoint=lambda: {'failed_delegations': [[['backend_engineer', 'implement'],
                    {'session_id': task['id'], 'pending': True}]]})
            self.assertTrue(self.service.await_children(self.parent, parent, [], time.monotonic()+3))
            self.assertEqual(parent.resume.call_count, 2)
            parent.restore.assert_called_once()
            parent.send.assert_not_called()
            checkpoint = parent.restore.call_args.kwargs['checkpoint']
            self.assertEqual(checkpoint['completed_delegations'][task['id']]['answer'], 'published once')
            self.assertEqual(len(self.runner.chats), 1)

    def test_parent_readiness_retry_is_bounded_by_failure_kind_deadline_and_cancel(self):
        from popot_agents.orchestrator.main import AgentResumeError
        self.runner.callback = lambda *_: {'answer': 'checked', 'outcome': {
            'status': 'completed', 'evidence': ['receipt'], 'errors': [], 'remaining_work': []}}
        for case in ('exhausted', 'terminal', 'unknown', 'restore', 'deadline', 'canceled'):
            with self.subTest(case=case), self.service.workflow(self.parent, time.monotonic()+5, max_turns=4):
                with self.service.turn(self.parent, .1): task = self.send(message_id=case)
                self.wait_task_internal(task['id'])
                failure = AgentResumeError('retained worker')
                failure.diagnostic = {'phase': 'Failed' if case == 'terminal' else 'Running',
                    'operation': 'restore_history' if case == 'restore' else 'wait_for_chat',
                    'probe': 'AX chat socket unavailable' if case == 'unknown' else 'AX ssh timed out'}
                clock = [100.0]
                calls = []
                def resume(**options):
                    calls.append(options['timeout_seconds'])
                    if case == 'deadline': clock[0] = 105
                    if case == 'canceled': self.service.grants[self.parent].run.canceled.set()
                    raise failure
                parent = SimpleNamespace(runner=SimpleNamespace(worker_pool=object()),
                    after_turn=Mock(), resume=Mock(side_effect=resume), restore=Mock(), send=Mock(),
                    get_checkpoint=lambda: {'failed_delegations': [[['backend_engineer', case],
                        {'session_id': task['id'], 'pending': True}]]})
                with patch('ax_local.api.delegation.time.monotonic', side_effect=lambda: clock[0]):
                    with self.assertRaises((AgentResumeError, TimeoutError)):
                        self.service.await_children(self.parent, parent, [], 105)
                self.assertEqual(len(calls), 2 if case == 'exhausted' else 1)
                self.assertTrue(all(0 < timeout <= 5 for timeout in calls))
                parent.restore.assert_not_called()
                parent.send.assert_not_called()
                self.assertEqual(self.store.get(task['id'])['roleConfig']['_ax_delegation']['outcome']['evidence'], ['receipt'])

    def wait_task_internal(self, sid):
        deadline=time.monotonic()+2
        while time.monotonic()<deadline:
            saved=self.store.get(sid)
            if saved['roleConfig']['_ax_delegation']['state'] not in {'TASK_STATE_SUBMITTED','TASK_STATE_WORKING'}:
                return self.service._task(saved)
            time.sleep(.01)
        self.fail('durable task did not finish')

    def test_server_delivered_blocker_updates_pending_failure_status(self):
        self.runner.callback = lambda *_: {'answer':'Need a decision', 'outcome':{
            'status':'blocked','evidence':[],'errors':[],'remaining_work':['User decision']}}
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4):
            with self.service.turn(self.parent,.1): task=self.send()
            class Parent:
                def get_checkpoint(inner): return {'failed_delegations':[[
                    ['backend_engineer','implement'], {'session_id':task['id'],
                        'pending':True,'status':'partial'}]]}
                def restore(inner, history, **options): inner.checkpoint=options['checkpoint']
            parent=Parent()
            self.service.await_children(self.parent,parent,[],time.monotonic()+3)
            failure=parent.checkpoint['failed_delegations'][0][1]
            self.assertEqual(failure['status'],'blocked')
            self.assertFalse(failure['pending'])

    def test_child_question_reaches_root_and_answer_returns_to_retained_worker(self):
        from popot_agents.orchestrator.workflow import WorkflowRun, POLICY
        from popot_agents.orchestrator.recovery import continue_run

        self.store.save(self.parent, 'test', [], 'tech_lead', self.roles['tech_lead'])
        workflow = WorkflowRun(POLICY, 'Prepare a document')
        workflow.meta['checkpoint'] = {'messages': [{'role': 'user', 'content': 'Prepare a document'}]}
        observed = []

        def child(chat, task):
            if task == 'Prepare the layout':
                return {'answer': 'Page size?', 'outcome': {'status': 'blocked', 'reason': 'user_input_required',
                        'questions': [{'id': 'q', 'question': 'Page size?', 'options': ['A4', 'Letter']}],
                        'remaining_work': ['Page size?'], 'errors': [], 'evidence': []}}
            observed.append(self.service.turn_context(chat.session_id)['user_answers'])
            return {'answer': 'Layout ready', 'outcome': {'status': 'completed', 'evidence': ['A4'],
                                                           'remaining_work': [], 'errors': []}}

        self.runner.callback = child
        with self.service.workflow(self.parent, workflow.deadline, max_turns=4, metadata=workflow.meta):
            with self.service.turn(self.parent, 3):
                sid = self.send(task='Prepare the layout')['id']
            self.wait_task_internal(sid)
            result = workflow.dependency_stop()
            question, = result['outcome']['questions']
            self.assertEqual(question['requester'], sid)
            self.assertEqual(question['role'], 'backend_engineer')
        saved = self.store.get(sid)
        saved['roleConfig']['_ax_delegation']['deadlineAt'] = time.time() - 86400
        self.store.save(sid, 'test', saved['messages'], saved['role'], saved['roleConfig'])
        resumed = continue_run(POLICY, workflow.meta, {sid}, {'q': 'A4'})
        with self.service.workflow(self.parent, resumed.deadline, max_turns=4, metadata=resumed.meta):
            with self.service.turn(self.parent, 3):
                decision, = self.service.turn_context(self.parent)['user_answers']
                self.assertEqual(decision['answer'], 'A4')
                params = {'message': {'messageId': 'resume-layout', 'role': 'ROLE_USER',
                                      'taskId': sid, 'parts': [{'text': 'Finish the layout'}]}}
                self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', params)
            self.wait_task_internal(sid)
        self.assertEqual(observed, [[decision]])
        self.assertEqual(len(self.runner.chats), 1)
        self.assertEqual(resumed.meta['authorization'], ['Prepare a document'])

    def test_turn_context_excludes_closed_child_sandboxes(self):
        self.runner.callback = lambda *_: {'answer': 'Check the remote head', 'outcome': {
            'status': 'blocked', 'evidence': ['push may have succeeded'], 'errors': [],
            'remaining_work': ['verify the remote head']}}
        with self.service.workflow(self.parent, time.monotonic() + 5, max_turns=4):
            with self.service.turn(self.parent, 1):
                child = self.send()
            child_id = child['id']
            self.wait_task_internal(child_id)
            self.assertEqual(self.service.turn_context(self.parent)['available_child_sessions'], [child_id])
            self.assertEqual(self.service.turn_context(child_id)['available_child_sessions'], [])
            self.service.retained[child_id][0].close()
            self.assertEqual(self.service.turn_context(self.parent)['available_child_sessions'], [])
            self.assertEqual(self.store.get(child_id)['roleConfig']['_ax_delegation']['outcome']['evidence'],
                             ['push may have succeeded'])

    def test_durable_recovery_validates_revision_and_records_resolution(self):
        for observed in ('a' * 40, 'b' * 40):
            with self.subTest(observed=observed):
                self.runner.callback = lambda *_: {'answer': 'Read-back complete', 'outcome': {
                    'status': 'completed', 'revision': observed, 'evidence': ['artifact verified'],
                    'remaining_work': [], 'errors': []}}
                with self.service.workflow(self.parent, time.monotonic() + 5, max_turns=4):
                    with self.service.turn(self.parent, .1):
                        task = self.send(message_id=observed)
                    class Parent:
                        def get_checkpoint(inner):
                            return {'failed_delegations': [[['backend_engineer', 'implement'], {
                                'role': 'backend_engineer', 'session_id': task['id'], 'pending': True,
                                'target_revision': 'b' * 40,
                                'previous_failure': {'role': 'backend_engineer', 'session_id': task['id'],
                                    'outcome': {'reason': 'workflow_turn_limit'}}}]]}
                        def restore(inner, history, **options):
                            inner.checkpoint = options['checkpoint']
                    parent = Parent()
                    self.service.await_children(self.parent, parent, [], time.monotonic() + 3)
                    if observed == 'b' * 40:
                        self.assertEqual(parent.checkpoint['failed_delegations'], [])
                        self.assertEqual(parent.checkpoint['resolved_delegations'][0]['revision'], observed)
                    else:
                        self.assertTrue(parent.checkpoint['failed_delegations'])
                        self.assertNotIn(task['id'], parent.checkpoint['completed_delegations'])

    def test_resumed_coordinator_sees_last_confirmed_push_separately_from_approval(self):
        run, scope = 'a' * 32, 'b' * 32
        self.store.save(self.parent, 'test', [], 'tech_lead', self.roles['tech_lead'])
        op = {'action': 'push', 'repo': 'example/app', 'target': 'feature', 'state': 'confirmed'}
        records = {
            'latest': dict(op, sha='2' * 40, updated='2026-01-01T10:00:00Z', preview='private diff'),
            'older': dict(op, sha='1' * 40, updated='2026-01-01T09:00:00Z'),
            'pending': dict(op, sha='3' * 40, updated='2026-01-01T11:00:00Z', state='approved'),
        }
        self.store.run_details(self.parent, scope, lambda details: details.update(publications=records))
        with self.service.workflow(self.parent, time.monotonic() + 5, max_turns=4,
                                   metadata={'run_id': run, 'publication_scope': scope}):
            context = self.service.turn_context(self.parent)
            self.assertEqual(context['last_confirmed_push'],
                             {'repo': 'example/app', 'target': 'feature', 'sha': '2' * 40})
            self.assertEqual([item['sha'] for item in context['approved_publications']], ['3' * 40])

    def test_approved_repair_reconciles_only_a_verified_chain_of_pushes(self):
        sid, run, scope = 'a' * 16, 'b' * 32, 'c' * 32
        old, middle, head = ('d' * 40, 'e' * 40, 'f' * 40)
        target = {'repository': 'example/app', 'pullRequest': 12}
        metadata = {'run_id': run, 'publication_scope': scope, 'publication_owner': sid,
                    'pr_requirements': dict(target, repair=True, issues=True,
                                            coverage_scope='patch', minimum_coverage=100)}
        base = dict(target, source='tool_result', runId=run)
        push = dict(base, kind='publication', tool='bash', status='observed', exitCode=0,
                    observedAt='2026-01-01T10:00:00Z')
        readiness = dict(base, kind='pr_readiness', tool='pr_readiness', revisionSource='pr_assessment',
                         status='passed', revision=head, coverageScope='patch', minimumCoverage=100,
                         issuesChecked=True, observedAt='2026-01-01T10:00:02Z')
        operation = {'action': 'push', 'repo': 'example/app', 'actor': sid, 'claimedRun': run,
                     'target': 'feature', 'state': 'confirmed'}
        self.store.save(self.parent, 'test', [], 'tech_lead', self.roles['tech_lead'])

        first = '1' * 16

        def recover(*, role='backend_engineer', pin=None, last=None, check=None, later=(), newer=False,
                    replaced=False, approval_revision=old, reason='publication_approval_required', follow_up=None):
            children = ChildResults()
            key = (role, 'repair')
            if replaced:
                children.record_response(key, json.dumps({
                    'role': role, 'sessionId': first, 'answer': 'worker failed',
                    'outcome': {'status': 'failed', 'reason': 'worker_failed', 'revision': old}}), revision=old)
            pending = json.dumps({'sessionId': sid, 'role': role, 'pending': True})
            children.record_response(key, pending, revision=old)
            children.deliver_reports({sid: {
                'sessionId': sid, 'role': role, 'answer': 'waiting', 'resumable': True,
                'outcome': {'status': 'blocked', 'reason': reason, 'revision': approval_revision}}})
            children.record_response(key, pending, session_id=sid, revision=old)
            if follow_up:
                children.deliver_reports({sid: {
                    'sessionId': sid, 'role': role, 'answer': 'waiting for the next push', 'resumable': True,
                    'outcome': {'status': 'blocked', 'reason': 'agent_reported', 'revision': follow_up}}})
                children.record_response(key, pending, session_id=sid, revision=middle)
            parent = Mock(runner=None)
            parent.get_checkpoint.return_value = children.snapshot()
            records = {'first': dict(operation, base=old, sha=middle, updated='2026-01-01T09:00:00Z'),
                       'second': {**operation, 'base': middle, 'sha': head,
                                  'updated': '2026-01-01T10:00:00Z', **(last or {})}}
            if newer:
                records['third'] = dict(operation, base=head, sha='0' * 40, updated='2026-01-01T11:00:00Z')
            if follow_up:
                records['first']['claimedRun'] = scope
            self.store.run_details(self.parent, scope, lambda details: details.update(publications=records))
            config = {'_ax_delegation': {'parent_session_id': self.parent, 'state': 'TASK_STATE_COMPLETED',
                      'run_id': run, 'revision': pin, 'answer': 'verified', 'outcome': {
                          'status': 'completed', 'revision': head, 'evidence': ['verified']}},
                      '_work_evidence': [push, {**readiness, **(check or {})}, *later]}
            self.store.delete(sid)
            self.store.save(sid, 'test', [], role, config)
            self.service.await_children(self.parent, parent, [], time.monotonic() + 3)
            return parent.restore.call_args.kwargs['checkpoint']

        with self.service.workflow(self.parent, time.monotonic() + 5, max_turns=4, metadata=metadata):
            for replaced in (False, True):
                for revision in (old, middle):
                    with self.subTest(replaced=replaced, approval_revision=revision):
                        accepted = recover(replaced=replaced, approval_revision=revision)
                        self.assertFalse(accepted['failed_delegations'])
                        resolution = accepted['resolved_delegations'][0]
                        self.assertEqual(resolution['revision'], head)
                        self.assertEqual(resolution['session_id'], first if replaced else sid)
                        self.assertEqual(resolution['resolved_by'], sid)
                        self.assertIn(sid, accepted['completed_delegations'])
            accepted = recover(follow_up=head)
            self.assertFalse(accepted['failed_delegations'])
            self.assertEqual(accepted['resolved_delegations'][0]['revision'], head)
            stale = dict(base, kind='revision', revisionSource='pr_head', status='observed',
                         revision=middle, observedAt='2026-01-01T10:00:03Z')
            for case in ({'pin': old}, {'role': 'qa_engineer'}, {'later': [stale]}, {'newer': True},
                         {'follow_up': head, 'pin': middle}, {'follow_up': middle},
                         {'follow_up': head, 'reason': 'workflow_turn_limit'},
                         {'follow_up': head, 'last': {'actor': self.parent}},
                         {'follow_up': head, 'last': {'state': 'unknown'}},
                         {'follow_up': head, 'check': {'status': 'failed'}},
                         {'replaced': True, 'approval_revision': '0' * 40},
                         {'replaced': True, 'reason': 'workflow_turn_limit'},
                         {'replaced': True, 'pin': old, 'approval_revision': middle},
                         {'last': {'target': 'other'}}, {'last': {'repo': 'other/app'}},
                         {'last': {'actor': self.parent}}, {'last': {'claimedRun': scope}},
                         {'last': {'state': 'unknown'}}, {'last': {'base': '0' * 40}},
                         {'check': {'pullRequest': 13}}, {'check': {'status': 'failed'}},
                         {'check': {'minimumCoverage': 80}}, {'check': {'issuesChecked': False}},
                         {'check': {'observedAt': '2026-01-01T09:00:00Z'}}):
                with self.subTest(case=case):
                    rejected = recover(**case)
                    self.assertIn('different revision', rejected['failed_delegations'][0][1]['error'])
                    self.assertNotIn(sid, rejected['completed_delegations'])

    def test_durable_workflow_end_cancels_parallel_children(self):
        entered,release=threading.Event(),threading.Event()
        def callback(chat,task):
            entered.set();release.wait(2)
            return {'answer':'done'}
        self.runner.callback=callback
        try:
            with self.service.workflow(self.parent,time.monotonic()+5,max_turns=2):
                with self.service.turn(self.parent,.1):
                    one=self.send(message_id='one');self.assertTrue(entered.wait(1))
                    two=self.send(message_id='two')
                wait_for(lambda:len(self.runner.chats)==2)
                jobs=[self.service.jobs[one['id']],self.service.jobs[two['id']]]
            self.assertTrue(all(job.canceled.is_set() for job in jobs))
        finally:release.set()
        for job in jobs:job.thread.join(2)
        self.assertTrue(all(chat.closed for chat in self.runner.chats))

    def test_measured_mcp_setup_replaces_cold_start_estimate(self):
        from ax_local.api.delegation import Job, Run
        role=self.roles['backend_engineer'];role['mcpServers']={'github':{},'fetch':{}}
        cold=self.service.setup_estimate(role)
        run=Run(time.monotonic()+5)
        job=Job('a'*16,role,'',run,run.deadline)
        self.service._record_progress(job,json.dumps({'event':'mcp_discovery_completed',
            'server':'github','elapsed_seconds':2}))
        self.service._record_progress(job,json.dumps({'event':'mcp_discovery_completed',
            'server':'fetch','elapsed_seconds':1}))
        self.assertLess(self.service.setup_estimate(role),cold)
        self.assertGreaterEqual(self.service.setup_estimate(role),3)

    def test_durable_admission_excludes_optional_mcp_setup(self):
        self.roles['backend_engineer']['mcpServers'] = {
            'github': {}, 'context7': {'optional': True}, 'sonarqube': {'optional': True}}
        self.service.discovery_samples[('backend_engineer', 'github')] = [2]
        metadata = {'delegationCalls': 0}
        with self.service.workflow(self.parent, time.monotonic() + 200, max_turns=1, metadata=metadata):
            with self.service.turn(self.parent, 1):
                task = self.send()
                self.wait_task_internal(task['id'])
        saved = self.store.get(task['id'])['roleConfig']['_ax_delegation']
        self.assertEqual(saved['setupEstimateSeconds'], 4)
        self.assertEqual(metadata['delegationCalls'], 1)

    def test_durable_admission_uses_measured_setup_and_preserves_call_budget(self):
        role = self.roles['backend_engineer']
        role['mcpServers'] = {'github': {}, 'fetch': {}}
        metadata = {'delegationCalls': 3}
        with self.service.workflow(self.parent, time.monotonic()+200, max_turns=1, metadata=metadata):
            with self.service.turn(self.parent, 1):
                with self.assertRaisesRegex(A2AError, 'setup'):
                    self.send()
                self.service.discovery_samples[('backend_engineer','github')] = [2]
                self.service.discovery_samples[('backend_engineer','fetch')] = [1]
                self.wait_task_internal(self.send()['id'])
                self.assertEqual(metadata['delegationCalls'], 4)
                with self.assertRaisesRegex(A2AError, 'limit'):
                    self.send(message_id='over-budget')

    def test_single_api_request_resumes_same_parent_after_longer_child(self):
        from urllib import request
        service = self.service
        calls = []
        class Parent(FakeChat):
            container_name = 'test-parent'
            checkpoint = {}
            def is_alive(inner): return True
            def get_checkpoint(inner): return inner.checkpoint
            def restore(inner, history, **options): inner.checkpoint = options.get('checkpoint', {})
            def send(inner, message, *, timeout_seconds=None):
                with service.turn(inner.session_id, timeout_seconds):
                    calls.append(message)
                    if len(calls) == 1:
                        token = service.grants[inner.session_id].token
                        task = self.send(token=token, task='long child')
                        inner.checkpoint = {'messages': [{'role':'tool', 'content':json.dumps(
                            {'sessionId':task['id'], 'pending':True})}], 'failed_delegations':[
                                [['backend_engineer','long child'], {'session_id':task['id'],'pending':True}]]}
                        return {'answer':'waiting', 'outcome':{'status':'partial', 'reason':'child_pending',
                            'evidence':[], 'errors':[], 'remaining_work':['Await child']}}
                    self.assertEqual(len(inner.checkpoint['completed_delegations']), 1)
                    return {'answer':'verified child', 'outcome':{'status':'completed',
                        'evidence':['child receipt verified'], 'errors':[], 'remaining_work':[]}}
        original_start = self.runner.start_chat
        def start(sid, config, **kwargs):
            if config['_ax_role'] != 'tech_lead': return original_start(sid, config, **kwargs)
            service.worker_environment(sid, config)
            return Parent(self.runner, sid, config)
        def child(*_):
            time.sleep(1.1)
            return {'answer':'checked', 'outcome':{'status':'completed',
                'evidence':['child verified'], 'errors':[], 'remaining_work':[]}}
        self.runner.callback = child
        server = create_server({'test':self.runner}, roles=self.roles, session_dir=self.temporary.name,
            host='127.0.0.1', port=0, workflow_policy={'max_turns':4,'total_seconds':5,
                'turn_seconds':1,'max_no_progress':2,'max_concurrent':1})
        service.store = server.store
        thread = threading.Thread(target=server.serve_forever); thread.start()
        try:
            with patch.object(self.runner, 'start_chat', side_effect=start):
                call = request.Request(f'http://127.0.0.1:{server.server_port}/tasks',
                    data=json.dumps({'role':'tech_lead','task':'coordinate'}).encode(),
                    headers={'Content-Type':'application/json'})
                with request.urlopen(call, timeout=4) as response: result = json.load(response)
            self.assertEqual(result['outcome']['status'], 'completed')
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(self.runner.chats), 1)
            saved = server.store.get(result['sessionId'])
            self.assertEqual(saved['roleConfig']['_workflow']['delegationCalls'], 1)
        finally:
            server.shutdown();thread.join();server.server_close()

    def test_partial_receipts_are_persisted_while_child_is_still_working(self):
        entered, release = threading.Event(), threading.Event()
        count = []
        def callback(chat, task):
            count.append(task)
            if len(count) == 1:
                return {'answer': 'Commit published; QA pending', 'outcome': {'status': 'partial',
                    'evidence': ['published commit'], 'remaining_work': ['QA'], 'errors': []}}
            entered.set()
            release.wait(3)
            return {'answer': 'QA passed', 'outcome': {'status': 'completed',
                    'evidence': ['QA passed'], 'remaining_work': [], 'errors': []}}
        self.runner.callback = callback
        with patch.object(FakeChat, 'get_checkpoint', return_value={'messages': []}, create=True), \
             self.service.turn(self.parent, 5):
            task = self.send()
            try:
                self.assertTrue(entered.wait(1))
                saved = self.store.get(task['id'])
                meta = saved['roleConfig']['_ax_delegation']
                self.assertEqual(meta['state'], 'TASK_STATE_WORKING')
                self.assertEqual(meta['outcome']['evidence'], ['published commit'])
                self.assertTrue(meta['outcomeRecordedAt'])
                self.assertEqual(meta['workflow']['turns'], 2)
            finally:
                release.set()
            self.assertEqual(self.wait_task(task['id'])['metadata']['outcome']['status'], 'completed')

    def test_child_failure_after_partial_preserves_evidence_for_parent_reconciliation(self):
        calls = []
        def callback(chat, task):
            calls.append(task)
            if len(calls) == 1:
                return {'answer': 'Read CI logs; checks remain', 'outcome': {'status': 'partial',
                    'evidence': ['CI logs read in this sandbox'], 'errors': [],
                    'remaining_work': ['verify the patch']}}
            from popot_agents.orchestrator.main import AgentRunError
            raise AgentRunError('MCP server fetch timed out during discovery')
        self.runner.callback = callback
        with patch.object(FakeChat, 'get_checkpoint', return_value={'messages': []}, create=True), \
             self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()['id'])
        self.assertEqual(task['status']['state'], 'TASK_STATE_FAILED')
        outcome = task['metadata']['outcome']
        self.assertEqual(outcome['status'], 'failed')
        self.assertIn('Read CI logs; checks remain', outcome.get('last_partial_answer', ''))
        self.assertIn('CI logs read in this sandbox', outcome.get('evidence', []))
        self.assertIn('verify the patch', outcome.get('remaining_work', []))
        self.assertIn('MCP server fetch timed out during discovery', outcome.get('errors', []))

    def test_child_yields_checkpoint_when_parent_budget_cannot_cover_mcp_rediscovery(self):
        calls = []
        self.roles['backend_engineer']['mcpServers'] = {'fetch': {}}
        def callback(chat, task):
            calls.append(task)
            if task == 'QA now':
                return {'answer': 'QA verified', 'outcome': {'status': 'completed',
                    'evidence': ['QA passed'], 'errors': [], 'remaining_work': []}}
            return {'answer': 'Patch published; QA remains', 'outcome': {'status': 'partial',
                'evidence': ['published commit'], 'errors': [], 'remaining_work': ['QA']}}
        self.runner.callback = callback
        with patch.object(FakeChat, 'get_checkpoint', return_value={'messages': []}, create=True), \
             self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()['id'])
            self.assertEqual(len(calls), 1)
            self.assertEqual(task['metadata']['outcome']['status'], 'partial')
            self.assertTrue(task['metadata']['resumable'])
            self.assertEqual(task['metadata']['outcome']['evidence'], ['published commit'])
        with patch.object(FakeChat, 'get_checkpoint', return_value={'messages': []}, create=True), \
             self.service.turn(self.parent, 500):
            resumed = self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', {
                'message': {'messageId': 'fresh-turn', 'taskId': task['id'], 'role': 'ROLE_USER',
                            'parts': [{'text': 'QA now'}]}})['task']
            final = self.wait_task(resumed['id'])
            self.assertEqual(final['metadata']['outcome']['status'], 'completed')
            self.assertEqual(len(self.runner.chats), 1)
            self.assertEqual(calls, ['implement', 'QA now'])

    def test_nested_coordinators_continue_partial_without_returning_to_parent(self):
        counts = {'backend_engineer': 0, 'qa_engineer': 0}
        received = []
        def callback(chat, task):
            role = chat.config['_ax_role']
            counts[role] += 1
            if counts[role] == 1:
                return {'answer': 'more work', 'outcome': {'status': 'partial',
                    'evidence': [], 'errors': [], 'remaining_work': ['finish ' + role]}}
            if role == 'backend_engineer':
                token = self.service.worker_environment(chat.session_id, chat.config)['AX_DELEGATION_TOKEN']
                received.append(self.wait_task(self.send(token=token, role='qa_engineer')['id'],
                                               token=token, role='qa_engineer'))
            return {'answer': role + ' verified', 'outcome': {'status': 'completed',
                'evidence': [role + ' diagnostic'], 'errors': [], 'remaining_work': []}}
        self.runner.callback = callback
        with patch.object(FakeChat, 'get_checkpoint', return_value={'messages': []}, create=True), \
             self.service.turn(self.parent, 5):
            result = self.wait_task(self.send()['id'])
        self.assertEqual(counts, {'backend_engineer': 2, 'qa_engineer': 2})
        self.assertEqual(result['metadata']['outcome']['status'], 'completed')
        self.assertEqual(received[0]['metadata']['outcome']['status'], 'completed')
        self.assertTrue(all(chat.closed for chat in self.runner.chats))

    def test_nested_delegation_and_cycle_rejection(self):
        nested = []
        def callback(chat, _task):
            if chat.config["_ax_role"] == "backend_engineer":
                token = self.service.worker_environment(chat.session_id, chat.config)["AX_DELEGATION_TOKEN"]
                with self.assertRaisesRegex(A2AError, "cycle"):
                    self.send(token=token, role="tech_lead")
                nested.append(self.wait_task(self.send(token=token, role="qa_engineer")["id"],
                                             token=token, role="qa_engineer"))
        self.runner.callback = callback
        with self.service.turn(self.parent, 5):
            self.wait_task(self.send()["id"])
        self.assertEqual(nested[0]["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertTrue(all(chat.closed for chat in self.runner.chats))

    def test_children_wait_in_shared_worker_queue_without_separate_capacity_rejection(self):
        runner = AxAgentRunner('localhost:5001/popot-agent-ax@sha256:' + 'a' * 64,
                               'unused', 'http://localhost:1/v1')
        from ax_local.api.worker_queue import WorkerQueue
        runner.worker_queue = WorkerQueue(10, 5)
        runner.delegation = self.service
        self.service.runners = {"test": runner}
        leases = [runner.worker_queue.acquire(f'occupied-{index}') for index in range(10)]
        def cli(*args, **_kwargs):
            return subprocess.CompletedProcess([], 1 if args[0] in {'get','describe'} else 0, '',
                                               'NotFound' if args[0] in {'get','describe'} else '')
        with patch.object(runner, '_run', side_effect=cli) as run, \
             patch.object(runner, '_wait_for_chat', side_effect=lambda chat, *_args: chat), \
             patch.object(AxChat, 'send', return_value={'answer': 'child result', 'outcome': {
                 'status': 'completed', 'evidence': ['queue fixture result'], 'remaining_work': [], 'errors': []}}):
            try:
                with self.service.turn(self.parent, 5):
                    tasks = [self.send(message_id=f'child-{index}') for index in range(4)]
                    wait_for(lambda: runner.worker_queue.status()['queued'] == 4)
                    self.assertEqual(runner.worker_queue.status()['active'], 10)
                    run.assert_not_called()
                    runner.worker_queue.release('occupied-0', leases[0])
                    for task in tasks:
                        result = self.wait_task(task['id'])
                        self.assertEqual(result['status']['state'], 'TASK_STATE_COMPLETED')
                    wait_for(lambda: not self.service.jobs)
                    self.assertEqual(runner.worker_queue.status()['active'], 9)
                    self.assertEqual(runner.worker_queue.status()['queued'], 0)
            finally:
                runner.shutdown_worker_queue()
                self.service.close()

    def test_failures_are_persisted_and_do_not_leak_exception_secrets(self):
        self.runner.callback = lambda *_: (_ for _ in ()).throw(RuntimeError("private-key"))
        with self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()["id"])
        self.assertEqual(task["status"]["state"], "TASK_STATE_FAILED")
        self.assertNotIn("private-key", str(task))
        self.assertEqual(task["metadata"]["failure"], {
            "stage": "worker_message", "code": "worker_failed", "error_type": "RuntimeError"})
        self.assertTrue(self.runner.chats[0].closed)

    def test_worker_model_and_mcp_failures_have_safe_diagnostics(self):
        from popot_agents.orchestrator.main import AgentRunError
        failures = [
            ("model endpoint returned HTTP 429", "model_http_error",
             "model endpoint returned HTTP 429"),
            ("MCP server fetch failed during discovery: private-key", "mcp_discovery_failed",
             "MCP server fetch failed during discovery"),
        ]
        for index, (error, code, reason) in enumerate(failures):
            with self.subTest(code=code):
                self.runner.callback = lambda *_: (_ for _ in ()).throw(AgentRunError(error))
                with self.service.turn(self.parent, 5):
                    task = self.wait_task(self.send(message_id=f"failure-{index}")["id"])
                self.assertEqual(task["metadata"]["failure"]["code"], code)
                self.assertEqual(task["status"]["message"]["parts"][0]["text"], reason)
                self.assertNotIn("private-key", str(task))

    def test_child_startup_failure_is_distinct_from_child_model_failure(self):
        import subprocess
        with self.service.turn(self.parent, 5), \
             patch.object(self.runner, "start_chat", side_effect=subprocess.TimeoutExpired("ax", 10)):
            task = self.wait_task(self.send()["id"])
        self.assertEqual(task["metadata"]["failure"], {
            "stage": "worker_startup", "code": "ax_command_timeout", "error_type": "TimeoutExpired"})
        self.assertEqual(self.runner.chats, [])

    def test_catalog_mismatch_is_actionable_and_blocks_an_unchanged_replacement(self):
        from popot_agents.orchestrator.main import AgentRunError
        message = ('MCP server github failed during discovery: RuntimeError: '
                   'MCP server github does not expose: actions_list, get_job_logs')
        self.runner.callback = lambda *_: (_ for _ in ()).throw(AgentRunError(message))
        with self.service.workflow(self.parent,time.monotonic()+300,max_turns=4,
                metadata={'run_id':'catalog-run'}), self.service.turn(self.parent,5):
            task = self.wait_task(self.send()['id'])
            self.assertEqual(task['metadata']['failure']['code'],'mcp_catalog_mismatch')
            self.assertIn('actions_list',task['status']['message']['parts'][0]['text'])
            with self.assertRaisesRegex(A2AError,'unchanged.*catalog'):
                self.send(message_id='replacement')
            self.assertEqual(len(self.runner.chats),1)
            self.roles['backend_engineer']['mcpServers'] = {'github':{'url':'https://example.com/fixed','tools':['read']}}
            self.runner.callback = None
            repaired = self.wait_task(self.send(message_id='fixed')['id'])
            self.assertEqual(repaired['status']['state'],'TASK_STATE_COMPLETED')

    def test_two_failed_discoveries_block_the_run_across_child_sessions(self):
        from popot_agents.orchestrator.main import AgentRunError
        self.runner.callback = lambda *_: (_ for _ in ()).throw(
            AgentRunError('MCP server github failed during discovery: private network detail'))
        metadata = {'run_id': 'discovery-run'}
        with self.service.workflow(self.parent, time.monotonic() + 10, max_turns=4, metadata=metadata), \
                self.service.turn(self.parent, 5):
            first = self.wait_task(self.send(message_id='first')['id'])
            second = self.wait_task(self.send(message_id='second')['id'])
            with self.assertRaisesRegex(A2AError, 'github'):
                self.send(message_id='third')
            self.assertEqual(metadata['discoveryBlock']['sessions'], [first['id'], second['id']])
            self.assertNotIn('private network detail', str(metadata['discoveryBlock']))

    def test_recovered_root_counts_saved_discovery_failures_only_in_its_run(self):
        from popot_agents.orchestrator.main import AgentRunError
        self.runner.callback = lambda *_: (_ for _ in ()).throw(
            AgentRunError('MCP server github timed out during discovery'))
        for run_id, turns in [('restore-run', 0), ('restore-run', 1), ('new-run', 0)]:
            metadata = {'run_id': run_id, 'turns': turns}
            with self.service.workflow(self.parent, time.monotonic() + 10, max_turns=4, metadata=metadata), \
                    self.service.turn(self.parent, 5):
                self.wait_task(self.send(message_id=run_id + str(turns))['id'])
                self.assertEqual('discoveryBlock' in metadata, turns == 1)

    def test_transient_discovery_failure_can_retry_and_catalog_failure_does_not_cross_runs(self):
        from popot_agents.orchestrator.main import AgentRunError
        self.runner.callback = lambda *_: (_ for _ in ()).throw(
            AgentRunError('MCP server github timed out during discovery'))
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4,
                metadata={'run_id':'first-run'}),self.service.turn(self.parent,5):
            self.wait_task(self.send()['id'])
            self.runner.callback = None
            retried = self.wait_task(self.send(message_id='retry')['id'])
            self.assertEqual(retried['status']['state'],'TASK_STATE_COMPLETED')
            self.runner.callback = lambda *_: (_ for _ in ()).throw(AgentRunError(
                'MCP server github failed during discovery: RuntimeError: '
                'MCP server github does not expose: actions_list'))
            failed = self.wait_task(self.send(message_id='catalog')['id'])
            self.assertEqual(failed['metadata']['failure']['code'],'mcp_catalog_mismatch')
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4,
                metadata={'run_id':'new-run'}),self.service.turn(self.parent,5):
            self.runner.callback = None
            next_run = self.wait_task(self.send(message_id='next-run')['id'])
            self.assertEqual(next_run['status']['state'],'TASK_STATE_COMPLETED')

    def test_unknown_task_and_other_parent_cannot_read_child(self):
        env = self.service.worker_environment("1111111111111111", self.roles["tech_lead"])
        with self.service.turn(self.parent, 5), self.service.turn("1111111111111111", 5):
            task = self.wait_task(self.send()["id"])
            with self.assertRaises(A2AError):
                self.service.dispatch(env["AX_DELEGATION_TOKEN"], "backend_engineer", "GetTask",
                                      {"id": task["id"]})

    def test_depth_and_total_call_limits(self):
        self.policy["max_calls_per_turn"] = 1
        with self.service.turn(self.parent, 5):
            self.wait_task(self.send()["id"])
            with self.assertRaisesRegex(A2AError, "call limit"):
                self.send(message_id="second")
        self.policy["max_depth"] = 1
        failures = []
        def callback(chat, _):
            environment = self.service.worker_environment(chat.session_id, chat.config)
            self.assertEqual(environment['AX_DELEGATION_URL'], self.service.base_url)
            self.assertEqual(environment['AX_DELEGATION_TOKEN'], self.service.grants[chat.session_id].token)
            self.assertNotIn('AX_DELEGATION_ROLES', environment)
            # Even a caller holding a previously issued capability cannot bypass the depth limit.
            token = self.service.grants[chat.session_id].token
            with self.assertRaisesRegex(A2AError, "depth limit"):
                self.send(token=token, role="qa_engineer")
            failures.append("denied")
        self.runner.callback = callback
        self.policy["max_calls_per_turn"] = 4
        with self.service.turn(self.parent, 5):
            self.wait_task(self.send(message_id="new-turn")["id"])
        self.assertEqual(failures, ["denied"])

    def test_cancel_and_parent_completion_stop_children(self):
        release = threading.Event()
        self.runner.callback = lambda *_: release.wait(1)
        try:
            with self.service.turn(self.parent, 5):
                task = self.send()
                self.assertTrue(self.runner.entered.wait(1))
                canceled = self.service.dispatch(self.token, "backend_engineer", "CancelTask", {"id": task["id"]})
                self.assertEqual(canceled["status"]["state"], "TASK_STATE_CANCELED")
                self.assertTrue(self.runner.chats[0].closed)
                release.set()
            for job in list(self.service.jobs.values()):
                job.thread.join(1)
            self.assertEqual(self.store.get(task["id"])["roleConfig"]["_ax_delegation"]["state"],
                             "TASK_STATE_CANCELED")
        finally:
            release.set()

    def test_active_child_cannot_be_deleted_until_owner_finishes(self):
        release = threading.Event()
        self.runner.callback = lambda *_: release.wait(2)
        with patch("popot_agents.orchestrator.main.ChatServer") as server_class:
            create_server({"test": self.runner})
        handler_class = server_class.call_args.args[1]
        server = SimpleNamespace(store=self.store, live={}, live_lock=threading.RLock(),
                                 session_lock=lambda _session_id: threading.RLock(),
                                 delegation=self.service, cron=None)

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
            with self.service.turn(self.parent, 5):
                session_id = self.send()["id"]
                self.assertTrue(self.runner.entered.wait(2))
                self.assertEqual(delete(session_id)[0], 409)
                self.assertIsNotNone(self.store.get(session_id))
                release.set()
                self.wait_task(session_id)
                self.assertEqual(self.store.get(session_id)["roleConfig"]["_ax_delegation"]["state"],
                                 "TASK_STATE_COMPLETED")
                self.assertEqual(delete(session_id), (200, {"status": "closed"}))
                self.assertIsNone(self.store.get(session_id))
        finally:
            release.set()

    def test_restart_marks_pending_tasks_failed_and_preserves_idempotency(self):
        with self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()["id"])
        saved = self.store.get(task["id"])
        saved["roleConfig"]["_ax_delegation"]["state"] = "TASK_STATE_WORKING"
        self.store.save(saved["sessionId"], saved["agent"], saved["messages"], saved["role"], saved["roleConfig"])
        self.service.recover_interrupted()
        self.assertEqual(self.runner.recovered, [task["id"]])
        with self.service.turn(self.parent, 5):
            replay = self.send()
        self.assertEqual(replay["id"], task["id"])
        self.assertEqual(replay["status"]["state"], "TASK_STATE_FAILED")
        self.assertEqual(len(self.runner.chats), 1)

    def test_restart_marks_lost_child_checkpoint_non_resumable(self):
        self.runner.callback = lambda *_: {'answer': 'Patch may be published',
            'outcome': {'status': 'partial', 'evidence': ['commit abc may exist'],
                        'errors': [], 'remaining_work': ['check remote head']}}
        with self.service.turn(self.parent, 5):
            task = self.wait_task(self.send()['id'])
        self.assertTrue(task['metadata']['resumable'])
        self.service.retained.clear()  # A fresh API process has no in-memory chat.
        self.runner.chats[0].close()
        self.service.recover_interrupted()
        saved = self.store.get(task['id'])['roleConfig']['_ax_delegation']
        self.assertFalse(saved['resumable'])
        self.assertEqual(saved['outcome']['evidence'], ['commit abc may exist'])
        self.assertIn('check remote head', saved['outcome']['remaining_work'])
        self.assertTrue(any('sandbox' in item.lower() for item in saved['outcome']['errors']))
        with self.service.turn(self.parent, 5):
            recovered = self.service.dispatch(self.token, 'backend_engineer', 'GetTask', {'id': task['id']})
            self.assertFalse(recovered['metadata']['resumable'])
            self.assertEqual(recovered['metadata']['outcome']['evidence'], ['commit abc may exist'])
            with self.assertRaisesRegex(A2AError, 'reconcile.*replacement'):
                self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', {
                    'message': {'messageId': 'after-restart', 'taskId': task['id'],
                                'role': 'ROLE_USER', 'parts': [{'text': 'Continue'}]}})

    def test_parent_turn_end_cancels_a_running_child(self):
        release = threading.Event()
        self.runner.callback = lambda *_: release.wait(1)
        try:
            with self.service.turn(self.parent, 5):
                task = self.send()
                self.assertTrue(self.runner.entered.wait(1))
            self.assertTrue(self.runner.chats[0].closed)
            release.set()
            for job in list(self.service.jobs.values()):
                job.thread.join(1)
            self.assertEqual(self.store.get(task["id"])["roleConfig"]["_ax_delegation"]["state"],
                             "TASK_STATE_CANCELED")
        finally:
            release.set()

    def test_child_completion_cancels_unfinished_grandchild(self):
        release = threading.Event()
        grandchild_started = threading.Event()
        nested = []
        def callback(chat, _):
            if chat.config["_ax_role"] == "backend_engineer":
                token = self.service.worker_environment(chat.session_id, chat.config)["AX_DELEGATION_TOKEN"]
                nested.append(self.send(token=token, role="qa_engineer")["id"])
                grandchild_started.wait(1)
            else:
                grandchild_started.set()
                release.wait(1)
        self.runner.callback = callback
        try:
            with self.service.turn(self.parent, 5):
                self.wait_task(self.send()["id"])
                release.set()
                for job in list(self.service.jobs.values()):
                    job.thread.join(1)
            saved = self.store.get(nested[0])
            self.assertEqual(saved["roleConfig"]["_ax_delegation"]["state"], "TASK_STATE_CANCELED")
            self.assertTrue(all(chat.closed for chat in self.runner.chats))
        finally:
            release.set()

    def test_existing_parent_sessions_gain_delegation_when_recreated(self):
        self.store.save(self.parent, "test", [], "tech_lead", {"tools": []})
        config = self.service.prepare_config(self.parent, {"tools": []})
        self.assertEqual(config["_ax_role"], "tech_lead")
        self.assertEqual(config["timeout_seconds"], 300)

    def test_catalog_uses_current_descriptions_and_excludes_ancestors(self):
        import json
        self.roles["qa_engineer"]["description"] = "Plan regression checks."
        config = {**self.roles["backend_engineer"], "_ax_delegation": {
            "root_session_id": self.parent, "lineage": ["tech_lead", "backend_engineer"]}}
        env = self.service.worker_environment("2222222222222222", config)
        self.assertEqual(json.loads(env["AX_DELEGATION_ROLES"]), ["qa_engineer"])
        self.assertEqual(json.loads(env["AX_DELEGATION_DESCRIPTIONS"]),
                         {"qa_engineer": "Plan regression checks."})
        self.assertEqual(self.service.card("qa_engineer")["description"], "Plan regression checks.")

    def test_saved_role_settings_cannot_expand_current_delegation_permissions(self):
        parent = "1111111111111111"
        stale = {**self.roles["tech_lead"], "allowed_roles": ["qa_engineer"]}
        env = self.service.worker_environment(parent, stale)
        import json
        self.assertEqual(json.loads(env["AX_DELEGATION_ROLES"]), ["backend_engineer"])
        with self.service.turn(parent, 5), self.assertRaisesRegex(A2AError, "not allowed"):
            self.send(token=env["AX_DELEGATION_TOKEN"], role="qa_engineer")

    def test_disabled_delegation_hides_tool_and_rejects_existing_token(self):
        from ax_local.worker.delegation import make_tools
        from unittest.mock import Mock

        config = {**self.roles["tech_lead"], "_disable_delegation": True}
        env = self.service.worker_environment("2222222222222222", config)
        self.assertNotIn("AX_DELEGATION_ROLES", env)
        self.assertNotIn("delegate_task", make_tools(env))
        self.runner.worker_queue = pool = Mock()
        with self.service.workflow("2222222222222222", time.monotonic() + 5,
                max_turns=2, metadata={'run_id': 'solo'}):
            self.assertFalse(self.service.turn_context("2222222222222222")['can_delegate'])
        pool.reserve_full.assert_not_called()
        with self.service.turn("2222222222222222", 5), self.assertRaisesRegex(
                A2AError, "delegation is disabled"):
            self.send(token=env["AX_DELEGATION_TOKEN"])

    def test_actual_worker_tool_waits_for_a2a_child_result(self):
        from ax_local.worker.delegation import make_tools
        server = start_a2a_server(self.service, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        tools = make_tools({"AX_DELEGATION_URL": f"http://127.0.0.1:{server.server_port}",
                            "AX_DELEGATION_TOKEN": self.token,
                            "AX_DELEGATION_ROLES": '["backend_engineer"]',
                            "AX_DELEGATION_POLL_SECONDS": "0.01"})
        import json
        with self.service.turn(self.parent, 5):
            output = tools["delegate_task"]["call"]({"role": "backend_engineer", "task": "actual HTTP"},
                                                    timeout_seconds=2, call_id="call-1")
        result = json.loads(output)
        self.assertEqual(result["answer"], "child result: actual HTTP")
        self.assertEqual(result["state"], "TASK_STATE_COMPLETED")

    def test_model_selected_pr_comment_followup_uses_actual_a2a(self):
        self.enterContext(patch('popot_agents.worker.pi_session.model_contract',
                                return_value={'pr_requirements': None, 'artifact_requirements': {}}))
        import os
        from ax_local.worker.delegation import make_tools
        from popot_agents.worker.pi_session import run_session
        self.roles['code_reviewer'] = {'agent': 'test', 'instructions': 'review', 'tools': [],
                                       '_ax_role': 'code_reviewer', 'allowed_roles': []}
        self.roles['backend_engineer']['allowed_roles'].append('code_reviewer')
        parent = '1111111111111111'
        environment = self.service.worker_environment(parent, self.roles['backend_engineer'])
        server = start_a2a_server(self.service, '127.0.0.1', 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        tools = make_tools({**environment,
                           'AX_DELEGATION_URL': f'http://127.0.0.1:{server.server_port}',
                           'AX_DELEGATION_POLL_SECONDS': '0.01'})
        pr = 'https://github.com/example/project/pull/70'
        history = [{'role': 'user', 'content': 'Review ' + pr + '; do not merge.'},
                   {'role': 'assistant', 'content': 'Old unverified findings.'},
                   {'role': 'user', 'content': 'оставь комментарии в PR'}]
        requests = []
        replies = [{'role': 'assistant', 'tool_calls': [{'id': 'review', 'type': 'function', 'function': {
            'name': 'delegate_task', 'arguments': json.dumps({'role': 'code_reviewer', 'task': 'Check the PR'})}}]},
                   {'role': 'assistant', 'content': 'Review child completed.'}]
        def respond(call, **kwargs):
            requests.append(json.loads(call.data))
            return io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())
        with self.service.turn(parent, 5), \
             patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1',
                                     'HARNESS_MODEL': 'fake'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond) as parent_model, \
             redirect_stderr(io.StringIO()):
            answer = run_session(history, self.roles['backend_engineer'], extra_tools=tools)
        self.assertEqual(parent_model.call_count, 2)
        self.assertEqual(len(self.runner.chats), 1)
        child = self.runner.chats[0]
        self.assertTrue(child.closed)
        saved = self.store.get(child.session_id)
        self.assertEqual(saved['role'], 'code_reviewer')
        self.assertEqual(saved['roleConfig']['_ax_delegation']['parent_session_id'], parent)
        self.assertIn(pr, saved['messages'][0]['content'])
        self.assertIn('do not merge', saved['messages'][0]['content'])
        self.assertEqual(json.loads(requests[-1]['messages'][-1]['content'])['sessionId'], child.session_id)
        self.assertEqual(answer, 'Review child completed.')

    def test_worker_retries_lost_submission_response_without_duplicate_actor(self):
        import json
        import httpx
        from ax_local.worker.delegation import make_tools
        server = start_a2a_server(self.service, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        tools = make_tools({"AX_DELEGATION_URL": f"http://127.0.0.1:{server.server_port}",
                            "AX_DELEGATION_TOKEN": self.token,
                            "AX_DELEGATION_ROLES": '["backend_engineer"]',
                            "AX_DELEGATION_POLL_SECONDS": "0.01"})
        from ax_local.worker.delegation import BoundedHTTPTransport
        original = BoundedHTTPTransport.handle_async_request
        messages = []
        async def drop_response(transport, call):
            response = await original(transport, call)
            body = json.loads(call.content)
            if body["method"] == "SendMessage":
                messages.append(body["params"]["message"]["messageId"])
                if len(messages) == 1:
                    await response.aclose()
                    raise httpx.ReadError("lost response", request=call)
            return response
        with self.service.turn(self.parent, 5), \
             patch.object(BoundedHTTPTransport, "handle_async_request", new=drop_response):
            result = json.loads(tools["delegate_task"]["call"](
                {"role": "backend_engineer", "task": "retry"}, timeout_seconds=2, call_id="tool-call"))
        self.assertEqual(result["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(messages, [messages[0], messages[0]])
        self.assertEqual(len(self.runner.chats), 1)

    def test_agent_card_and_jsonrpc_over_http(self):
        import json
        from urllib import request
        server = start_a2a_server(self.service, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/a2a/backend_engineer"
        with request.urlopen(url + "/.well-known/agent-card.json") as response:
            card = json.load(response)
        self.assertEqual(card["supportedInterfaces"][0]["protocolBinding"], "JSONRPC")
        with self.service.turn(self.parent, 5):
            body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {
                "message": {"messageId": "http-message", "role": "ROLE_USER",
                            "parts": [{"text": "HTTP task"}]}}}
            call = request.Request(url, data=json.dumps(body).encode(), headers={
                "Content-Type": "application/json", "A2A-Version": "1.0",
                "Authorization": "Bearer " + self.token})
            with request.urlopen(call) as response:
                result = json.load(response)
            self.assertEqual(result["id"], 1)
            self.wait_task(result["result"]["task"]["id"])

    def test_protocol_validation_rejects_malformed_history_length_before_starting_worker(self):
        from urllib import request
        server = start_a2a_server(self.service, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        body = {"jsonrpc": "2.0", "id": "bad-history", "method": "SendMessage", "params": {
            "message": {"messageId": "bad-history", "role": "ROLE_USER",
                        "parts": [{"text": "must not run"}]},
            "configuration": {"returnImmediately": True, "historyLength": "invalid"}}}
        call = request.Request(f"http://127.0.0.1:{server.server_port}/a2a/backend_engineer",
                               data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "A2A-Version": "1.0",
            "Authorization": "Bearer " + self.token})
        with self.service.turn(self.parent, 5), request.urlopen(call) as response:
            result = json.load(response)
            self.assertIn("error", result)
            self.assertEqual(result["error"]["code"], -32602)
            self.assertEqual(self.runner.chats, [])

    def sdk_server(self):
        server = start_a2a_server(self.service, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.service.base_url = f"http://127.0.0.1:{server.server_port}"
        return self.service.base_url + "/a2a/backend_engineer"

    def test_official_sdk_discovers_card_submits_polls_and_cancels(self):
        import httpx
        from a2a.client.card_resolver import A2ACardResolver
        from a2a.client.transports.jsonrpc import JsonRpcTransport
        from a2a.types import a2a_pb2 as types
        from a2a.utils.errors import TaskNotFoundError, UnsupportedOperationError
        url = self.sdk_server()
        release = threading.Event()
        self.addCleanup(release.set)
        self.runner.callback = lambda *_: release.wait(2)

        async def check():
            async with httpx.AsyncClient(headers={"A2A-Version": "1.0",
                     "Authorization": "Bearer " + self.token}, trust_env=False) as http:
                card = await A2ACardResolver(http, url).get_agent_card()
                self.assertEqual(card.supported_interfaces[0].protocol_version, "1.0")
                self.assertEqual(card.supported_interfaces[0].url, url)
                transport = JsonRpcTransport(http, card, card.supported_interfaces[0].url)
                params = types.SendMessageRequest(message=types.Message(
                    message_id="sdk-cancel", role=types.ROLE_USER,
                    parts=[types.Part(text="wait for cancellation")]),
                    configuration=types.SendMessageConfiguration(return_immediately=True))
                task = (await transport.send_message(params)).task
                again = (await transport.send_message(params)).task
                self.assertEqual(task.id, again.id)
                with self.assertRaises(TaskNotFoundError):
                    await transport.get_task(types.GetTaskRequest(id="unknown"))
                with self.assertRaises(UnsupportedOperationError):
                    await transport.list_tasks(types.ListTasksRequest())
                canceled = await transport.cancel_task(types.CancelTaskRequest(id=task.id))
                self.assertEqual(canceled.status.state, types.TASK_STATE_CANCELED)
                polled = await transport.get_task(types.GetTaskRequest(id=task.id))
                self.assertEqual(polled.status.state, types.TASK_STATE_CANCELED)
                release.set()
        with self.service.turn(self.parent, 5):
            asyncio.run(check())
        self.assertLessEqual(len(self.runner.chats), 1)
        self.assertTrue(all(chat.closed for chat in self.runner.chats))

    def test_sdk_blocking_submission_waits_for_result_without_blocking_other_requests(self):
        import httpx
        from a2a.client.transports.jsonrpc import JsonRpcTransport
        from a2a.types import a2a_pb2 as types
        url = self.sdk_server()
        release = threading.Event()
        self.addCleanup(release.set)
        self.runner.callback = lambda *_: release.wait(2)

        async def check():
            async with httpx.AsyncClient(headers={"A2A-Version": "1.0",
                     "Authorization": "Bearer " + self.token}, trust_env=False) as http:
                client = JsonRpcTransport(http, types.AgentCard(), url)
                pending = asyncio.create_task(client.send_message(types.SendMessageRequest(
                    message=types.Message(message_id="sdk-blocking", role=types.ROLE_USER,
                                          parts=[types.Part(text="blocking result")]))))
                self.assertTrue(await asyncio.to_thread(self.runner.entered.wait, 1))
                self.assertFalse(pending.done())
                task_id = self.runner.chats[0].session_id
                polled = await asyncio.wait_for(client.get_task(
                    types.GetTaskRequest(id=task_id)), timeout=1)
                self.assertEqual(polled.status.state, types.TASK_STATE_WORKING)
                release.set()
                result = await asyncio.wait_for(pending, timeout=1)
                self.assertEqual(result.task.status.state, types.TASK_STATE_COMPLETED)
                self.assertEqual(result.task.artifacts[0].parts[0].text, "child result: blocking result")
        with self.service.turn(self.parent, 5):
            asyncio.run(check())

    def test_http_authority_version_and_request_size_are_enforced(self):
        import httpx
        url = self.sdk_server()
        body = {"jsonrpc": "2.0", "id": "guard", "method": "SendMessage", "params": {
            "message": {"messageId": "guard", "role": "ROLE_USER", "parts": [{"text": "deny"}]},
            "configuration": {"returnImmediately": True}}}
        with httpx.Client(trust_env=False) as http:
            self.assertEqual(http.post(url, json=body).status_code, 403)
            with self.service.turn(self.parent, 5):
                headers = {"A2A-Version": "1.0", "Authorization": "Bearer " + self.token}
                self.assertEqual(http.post(url.replace("backend_engineer", "qa_engineer"),
                                           json=body, headers=headers).status_code, 403)
                wrong_version = http.post(url, json=body, headers={**headers, "A2A-Version": "2.0"})
                self.assertEqual(wrong_version.json()["error"]["code"], -32009)
                with patch.dict("ax_local.api.a2a_sdk.RUNTIME", {"limits": {"request_bytes": 16}}):
                    self.assertEqual(http.post(url, content=b"x" * 17, headers=headers).status_code, 413)
                self.assertEqual(self.runner.chats, [])

    def test_sdk_cannot_read_another_parents_child_or_expose_storage_exceptions(self):
        import httpx
        url = self.sdk_server()
        other = "1111111111111111"
        other_token = self.service.worker_environment(other, self.roles["tech_lead"])["AX_DELEGATION_TOKEN"]
        with self.service.turn(self.parent, 5), self.service.turn(other, 5):
            task = self.wait_task(self.send()["id"])
            body = {"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": task["id"]}}
            with httpx.Client(trust_env=False) as http:
                headers = {"A2A-Version": "1.0", "Authorization": "Bearer " + other_token}
                self.assertEqual(http.post(url, json=body, headers=headers).json()["error"]["code"], -32001)
                with patch.object(self.store, "get", side_effect=OSError("private-db-credential")):
                    response = http.post(url, json=body, headers=headers)
                    self.assertEqual(response.json()["error"]["code"], -32603)
                    self.assertNotIn("private-db-credential", response.text)

    def test_worker_deadline_sends_sdk_cancel_and_releases_child(self):
        from ax_local.worker.delegation import make_tools
        url = self.sdk_server()
        release = threading.Event()
        self.addCleanup(release.set)
        self.runner.callback = lambda *_: release.wait(2)
        tools = make_tools({"AX_DELEGATION_URL": url.rsplit("/a2a/", 1)[0],
                           "AX_DELEGATION_TOKEN": self.token,
                           "AX_DELEGATION_ROLES": '["backend_engineer"]',
                           "AX_DELEGATION_POLL_SECONDS": "0.01"})
        with self.service.turn(self.parent, 5):
            started = time.monotonic()
            result = json.loads(tools["delegate_task"]["call"](
                {"role": "backend_engineer", "task": "timeout"},
                timeout_seconds=0.2, call_id="deadline"))
            self.assertLess(time.monotonic() - started, 1)
            self.assertIn("error", result)
            self.assertEqual(self.store.get(result["sessionId"])["roleConfig"]["_ax_delegation"]["state"],
                             "TASK_STATE_CANCELED")
            self.assertTrue(self.runner.chats[0].closed)
            release.set()

    def test_nested_workers_delegate_over_sdk_http(self):
        from ax_local.worker.delegation import make_tools
        self.sdk_server()
        results = []
        def callback(chat, _task):
            if chat.config["_ax_role"] == "backend_engineer":
                env = self.service.worker_environment(chat.session_id, chat.config)
                env["AX_DELEGATION_POLL_SECONDS"] = "0.01"
                results.append(json.loads(make_tools(env)["delegate_task"]["call"](
                    {"role": "qa_engineer", "task": "nested SDK"},
                    timeout_seconds=2, call_id="nested")))
        self.runner.callback = callback
        env = self.service.worker_environment(self.parent, self.roles["tech_lead"])
        env["AX_DELEGATION_POLL_SECONDS"] = "0.01"
        with self.service.turn(self.parent, 5):
            result = json.loads(make_tools(env)["delegate_task"]["call"](
                {"role": "backend_engineer", "task": "delegate onward"},
                timeout_seconds=3, call_id="parent"))
        self.assertEqual(result["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(results[0]["answer"], "child result: nested SDK")
        self.assertEqual(len(self.runner.chats), 2)
        self.assertTrue(all(chat.closed for chat in self.runner.chats))


def test_delegation_await_children_credits_network_wait_and_progress_phases():
    from ax_local.api import delegation
    from ax_local.api.delegation import DelegationService

    def make_service(run):
        service = DelegationService.__new__(DelegationService)
        service.lock = threading.Lock()
        service.jobs = {}
        service.grants = {'parent': SimpleNamespace(run=run)}
        service.store = SimpleNamespace(get=lambda sid: {
            'roleConfig': {'_ax_delegation': {'parent_session_id': 'parent'}}})
        service.closed = False
        service.graph = SimpleNamespace(wait=Mock())
        return service

    run = SimpleNamespace(metadata={'run_id': 'run', 'networkWaitSeconds': 0},
                          network_waiters={'parent'}, deadline=0,
                          canceled=threading.Event(), root_id='parent')
    service = make_service(run)
    worker = SimpleNamespace(get_checkpoint=Mock(return_value={
        'failed_delegations': [('k', {'pending': True, 'session_id': 'child'})]}))
    with patch.object(delegation, 'emit_progress'), \
         patch.object(delegation.network_wait, '_credit') as credit:
        deadline = time.monotonic() + 10
        with pytest.raises(TimeoutError):
            service.await_children('parent', worker, [], deadline)
    credit.assert_called_once()

    run.network_waiters = set()
    run.metadata = {'run_id': 'run', 'networkWaitSeconds': 5}
    service = make_service(run)
    with patch.object(delegation, 'emit_progress'), \
         patch.object(delegation.network_wait, '_credit') as credit:
        deadline = time.monotonic() + 10
        with pytest.raises(TimeoutError):
            service.await_children('parent', worker, [], deadline)
    credit.assert_not_called()

    job = SimpleNamespace(
        config={'_ax_role': 'backend_engineer',
                '_ax_delegation': {'root_session_id': 'root', 'parent_session_id': 'parent'}},
        session_id='sess', progress_model='m', canceled=threading.Event(),
        run=SimpleNamespace(canceled=threading.Event()), lock=threading.Lock(),
        activity=deque(), activity_seq=0, waiting_for=None)
    progress_service = DelegationService.__new__(DelegationService)
    with patch.object(delegation, 'scoped_progress', side_effect=lambda role, message, **kwargs: message):
        for event, waiting in [('waiting_for_network', 'network'),
                               ('network_restored', None),
                               ('network_wait_expired', None)]:
            progress_service._record_progress(job, json.dumps({
                'event': event, 'agent_role': 'backend_engineer',
                'agent_session_id': 'sess', 'root_session_id': 'root',
                'parent_session_id': 'parent', 'model': 'm'}))
            assert job.waiting_for == waiting


if __name__ == "__main__":
    unittest.main()


class WorkerFailureMappingTests(unittest.TestCase):
    def test_worker_detail_without_exit_code_keeps_generic_code_and_diagnostic(self):
        from ax_local.api.delegation import _worker_failure
        from popot_agents.orchestrator.main import AgentRunError
        exc = AgentRunError('AX command failed')
        exc.diagnostic = {'command': ['ax', 'run'], 'stderr': 'boom'}
        reason, payload = _worker_failure(exc, 'start')
        self.assertEqual(payload['code'], 'worker_failed')
        self.assertEqual(payload['diagnostic'], {'command': ['ax', 'run'], 'stderr': 'boom'})
        self.assertNotIn('boom', reason)

    def test_unmatched_worker_detail_keeps_the_generic_code(self):
        from ax_local.api.delegation import _worker_failure
        from popot_agents.orchestrator.main import AgentRunError
        reason, payload = _worker_failure(AgentRunError('AX task lookup failed unexpectedly'), 'start')
        self.assertEqual(payload['code'], 'worker_failed')
        self.assertNotIn('unexpectedly', reason)


class RestartRecoveryTests(unittest.TestCase):
    """Restart recovery must only flatten children that lost their sandbox."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.runner = FakeRunner()
        self.roles = {name: {"agent": "test", "instructions": name, "tools": [], "_ax_role": name}
                      for name in ("tech_lead", "backend_engineer")}
        self.policy = {"enabled": True, "port": 8005, "max_depth": 2, "max_calls_per_turn": 4,
                       "turn_timeout_seconds": 300, "poll_interval_seconds": 0.01}
        self.store = SessionStore(self.temporary.name)
        self.service = DelegationService(self.roles, self.policy, {"test": self.runner}, self.store,
                                         "http://127.0.0.1:8005")
        self.runner.delegation = self.service
        self.addCleanup(self.service.close)

    def test_retained_child_stays_resumable_while_orphan_child_is_flattened(self):
        retained_id, orphan_id = 'a' * 16, 'b' * 16
        for session_id in (retained_id, orphan_id):
            self.store.save(session_id, 'test', [{'role': 'user', 'content': 'do'}], 'backend_engineer',
                            {'_ax_delegation': {'state': 'TASK_STATE_COMPLETED', 'resumable': True,
                                                'outcome': {'status': 'partial',
                                                            'remaining_work': ['finish']}}})
        self.service.retained[retained_id] = (Mock(), time.monotonic())
        self.service.recover_interrupted()
        kept = self.store.get(retained_id)['roleConfig']['_ax_delegation']
        self.assertTrue(kept['resumable'])
        self.assertEqual(kept['outcome']['remaining_work'], ['finish'])
        orphan = self.store.get(orphan_id)['roleConfig']['_ax_delegation']
        self.assertFalse(orphan['resumable'])
        self.assertIn('Continuation sandbox unavailable after API restart',
                      orphan['outcome']['errors'])
        self.assertEqual(self.runner.recovered, [])


def test_bounded_route_event_retains_public_attribution():
    from ax_local.api.delegation import _bounded_progress

    entry = {'seq': 2, 'message': json.dumps({'event': 'model_route', 'model': 'nvidia/leaf',
        'route_state': 'selected', 'request_id': 'a' * 32, 'route_index': 2,
        'fallback_reason': 'http_503', 'large_payload': 'x' * 1500})}
    bounded = json.loads(_bounded_progress(entry, 500)['message'])
    assert bounded['truncated']
    assert bounded['route_index'] == 2
    assert bounded['fallback_reason'] == 'http_503'
    assert bounded['request_id'] == 'a' * 32
