import os
import json
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path


@unittest.skipUnless(os.getenv("AGENT_TEST_POSTGRES"), "requires a PostgreSQL test database")
class PostgresSessionStoreTests(unittest.TestCase):
    def test_binary_artifact_survives_database_reconnection(self):
        import base64
        from popot_agents.artifacts import collect_artifacts
        from popot_agents.orchestrator.postgres_session_store import PostgresSessionStore
        data = bytes(range(256)) * 1000
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'artifacts'
            target.mkdir()
            (target / 'screenshot.png').write_bytes(data)
            artifacts = collect_artifacts(directory)
        self.store.save(self.session_id, 'test', [], 'qa_engineer', {'_ax_delegation': {
            'state': 'TASK_STATE_COMPLETED', 'outcome': {'status': 'completed', 'artifacts': artifacts}}})
        stored = PostgresSessionStore().get(self.session_id)['roleConfig']['_ax_delegation']['outcome']['artifacts']
        self.assertEqual(stored, artifacts)
        self.assertEqual(base64.b64decode(stored[0]['content'], validate=True), data)

    def test_unpublished_artifact_survives_database_reconnection(self):
        import hashlib
        from popot_agents.orchestrator.postgres_session_store import PostgresSessionStore
        content = 'diff --git a/a.py b/a.py\r\n+print("проверка")\r\n'
        artifact = {'name': 'fix.patch', 'content': content,
                    'sha256': hashlib.sha256(content.encode()).hexdigest()}
        self.store.save(self.session_id, 'test', [], 'backend_engineer', {'_ax_delegation': {
            'state': 'TASK_STATE_COMPLETED', 'outcome': {'status': 'completed', 'artifacts': [artifact]}}})
        stored = PostgresSessionStore().get(self.session_id)['roleConfig']['_ax_delegation']['outcome']['artifacts']
        self.assertEqual(stored, [artifact])
        self.assertEqual(hashlib.sha256(stored[0]['content'].encode()).hexdigest(), artifact['sha256'])

    def setUp(self):
        from popot_agents.orchestrator.postgres_session_store import PostgresSessionStore

        self.store = PostgresSessionStore()
        self.session_id = uuid.uuid4().hex[:16]

    def tearDown(self):
        self.store.delete(self.session_id)

    def test_projection_and_scoped_lookups_omit_other_conversations(self):
        run = uuid.uuid4().hex
        meta = dict(run_id=run, request_id=run, state='running', checkpoint={'data': 'private'})
        self.store.save(self.session_id, 'test', [{'content': 'private'}] * 2, 'planner',
                        {'_workflow': meta, 'instructions': 'private'})
        summary = next(x for x in self.store.chat_summaries() if x['sessionId'] == self.session_id)
        self.assertNotIn('private', str(summary))
        self.assertEqual(summary['turns'], 1)
        self.assertIn((self.session_id, run), self.store.running_workflows())
        self.assertEqual(self.store.request_chats(run), [self.store.get(self.session_id)])
        self.assertNotIn('private', str(self.store.related_chats(self.session_id)))

    def test_workflow_card_only_reads_children_of_selected_run(self):
        root, run = uuid.uuid4().hex[:16], uuid.uuid4().hex
        self.store.save(self.session_id, 'test', [{'role': 'user', 'content': 'private'}], 'qa_engineer',
                        {'_ax_delegation': {'root_session_id': root, 'run_id': run}, 'instructions': 'private'})
        child, = self.store.workflow_children(root, run)
        self.assertEqual(child['sessionId'], self.session_id)
        self.assertNotIn('private', str(child))
        self.assertEqual(self.store.workflow_children(root, 'other'), [])
        self.assertEqual(self.store.workflow_children('other', run), [])

    def test_history_role_and_creation_time_survive_reconnection(self):
        from popot_agents.orchestrator.postgres_session_store import PostgresSessionStore

        role = {"agent": "test_agent", "instructions": "Original instructions", "tools": []}
        self.store.save(self.session_id, "test_agent", [], "analyst", role)
        created_at = self.store.get(self.session_id)["createdAt"]
        history = [{"role": "user", "content": "hello"},
                   {"role": "assistant", "content": "hi"}]
        self.store.save(self.session_id, "test_agent", history, "analyst", role)
        restored = PostgresSessionStore().get(self.session_id)
        self.assertEqual(restored["messages"], history)
        self.assertEqual(restored["role"], "analyst")
        self.assertEqual(restored["roleConfig"], role)
        self.assertEqual(restored["createdAt"], created_at)

    def test_intervention_survives_reconnection_and_is_acknowledged(self):
        from popot_agents.orchestrator.postgres_session_store import PostgresSessionStore

        self.store.save(self.session_id, 'test_agent', [], 'planner', {})
        item = self.store.enqueue_intervention(self.session_id, 'Use the new API', 'comment-1')
        self.assertEqual(self.store.enqueue_intervention(self.session_id, 'Use the new API', 'comment-1')['id'],
                         item['id'])
        self.store.save(self.session_id, 'test_agent', [{'role': 'user', 'content': 'task'}], 'planner', {})
        reopened = PostgresSessionStore()
        self.assertEqual(reopened.pending_interventions(self.session_id)[0]['id'], item['id'])
        reopened.acknowledge_interventions(self.session_id, [item['id']])
        self.assertEqual(reopened.pending_interventions(self.session_id), [])
        self.assertEqual(reopened.recent_interventions(self.session_id)[0]['status'], 'delivered')

    def test_work_evidence_survives_stale_role_config_and_concurrent_updates(self):
        from concurrent.futures import ThreadPoolExecutor
        from popot_agents.work_evidence import observe_tool_result
        self.store.save(self.session_id, 'test', [], 'analyst', {'instructions':'original'})
        def observe(i):
            receipt = observe_tool_result('bash', {'command':'python3 -m unittest'},
                'exit_code=0\nRan 7 tests in 1s\nOK', str(i))
            self.store.record_evidence(self.session_id, receipt)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(observe, range(8)))
        self.store.save(self.session_id, 'test', [], 'analyst', {'instructions':'new'})
        evidence = self.store.get(self.session_id)['roleConfig']['_work_evidence']
        self.assertEqual({r['callId'] for r in evidence}, {str(i) for i in range(8)})

    def test_recent_update_does_not_extend_seven_day_retention(self):
        import psycopg

        self.store.save(self.session_id, "test_agent", [], "analyst", {})
        with psycopg.connect(connect_timeout=5) as connection:
            connection.execute(
                "UPDATE agent_sessions SET created_at = %s, updated_at = %s WHERE session_id = %s",
                (datetime.now(timezone.utc) - timedelta(days=8),
                 datetime.now(timezone.utc), self.session_id),
            )
        self.assertIsNone(self.store.get(self.session_id))
        self.assertIn(self.session_id, self.store.prune_expired())
        self.assertIsNone(self.store.get(self.session_id))

    def test_zero_ttl_keeps_session_past_seven_days(self):
        import psycopg

        role = {"agent": "test_agent", "instructions": "x", "tools": [], "ttl_seconds": 0}
        self.store.save(self.session_id, "test_agent", [], "analyst", role)
        with psycopg.connect(connect_timeout=5) as connection:
            connection.execute(
                "UPDATE agent_sessions SET created_at = %s WHERE session_id = %s",
                (datetime.now(timezone.utc) - timedelta(days=8), self.session_id),
            )
        self.assertIsNotNone(self.store.get(self.session_id))
        self.assertIsNone(self.store.expires_at(self.store.get(self.session_id)))
        self.assertNotIn(self.session_id, self.store.prune_expired())

    def test_ax_history_survives_retention_and_all_pruning_paths(self):
        import psycopg

        role = {'_retain_history': True, 'ttl_seconds': 900}
        history = [{'role': 'user', 'content': 'original task'},
                   {'role': 'assistant', 'content': 'previous answer'}]
        self.store.save(self.session_id, 'test_agent', history, None, role)
        with psycopg.connect(connect_timeout=5) as connection:
            connection.execute(
                'UPDATE agent_sessions SET created_at = %s WHERE session_id = %s',
                (datetime.now(timezone.utc) - timedelta(days=30), self.session_id),
            )
        saved = self.store.get(self.session_id)
        self.assertEqual(saved['messages'], history)
        self.assertIsNone(self.store.expires_at(saved))
        self.assertIn(self.session_id, {chat['sessionId'] for chat in self.store.list_chats()})
        self.assertNotIn(self.session_id, self.store.expired_ids())
        self.assertFalse(self.store.delete_expired(self.session_id))
        self.assertNotIn(self.session_id, self.store.prune_expired())

    def test_imports_legacy_json_session_without_replacing_existing_data(self):
        with tempfile.TemporaryDirectory() as directory:
            created_at = datetime.now(timezone.utc).isoformat()
            old = {
                "sessionId": self.session_id, "agent": "test_agent", "role": "analyst",
                "roleConfig": {"instructions": "Original"},
                "messages": [{"role": "user", "content": "old chat"},
                             {"role": "assistant", "content": "answer"}],
                "updatedAt": created_at,
            }
            (Path(directory) / f"{self.session_id}.json").write_text(json.dumps(old))
            self.store.import_legacy(directory)
            saved = self.store.get(self.session_id)
            self.assertEqual(saved["messages"], old["messages"])
            self.assertEqual(saved["roleConfig"], old["roleConfig"])
            self.assertEqual(saved["createdAt"], created_at)
            self.store.delete(self.session_id)
            self.store.import_legacy(directory)
            self.assertIsNone(self.store.get(self.session_id))


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(os.getenv('AGENT_TEST_POSTGRES'), 'requires a PostgreSQL test database')
class PublicationStoreTests(unittest.TestCase):
    def test_only_one_worker_can_claim_the_same_publication(self):
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace
        from ax_local.api.publications import publication_request
        from popot_agents.orchestrator.postgres_session_store import PostgresSessionStore

        store = PostgresSessionStore()
        sid, run = uuid.uuid4().hex[:16], uuid.uuid4().hex
        self.addCleanup(store.delete, sid)
        store.save(sid, 'test', [], 'backend_engineer', {})
        sha = 'a' * 40
        op = {'action': 'push', 'repo': 'example/project', 'target': 'branch', 'sha': sha}
        meta = {'publication_owner': sid, 'run_id': run,
                'authorization': [f'/approve push example/project branch {sha}']}
        grant = SimpleNamespace(session_id=sid, root_id=sid, config={'tools': ['bash']},
                                run=SimpleNamespace(metadata=meta))

        def attempt(_):
            return publication_request(store, grant, {'method': 'claim', 'operation': op})['state']

        with ThreadPoolExecutor(max_workers=4) as pool:
            states = list(pool.map(attempt, range(8)))
        self.assertEqual(states.count('execute'), 1)
        self.assertEqual(states.count('unknown'), 7)
        store.save(sid, 'test', [], 'backend_engineer', {})
        reopened = PostgresSessionStore()
        self.assertEqual(len(reopened.run_details(sid, run)['publications']), 1)
        store.delete(sid)
        self.assertEqual(reopened.run_details(sid, run), {})
