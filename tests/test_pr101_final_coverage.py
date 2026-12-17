"""Remaining branch coverage for PR 101 reliability and Sonar fixes."""

import asyncio
import io
import json
import time
import unittest

import pytest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

from ax_local.api import cron, provider_proxy
from ax_local.api.delegation import A2AError
from ax_local.tests import test_delegation
from popot_agents import tools, work_evidence
from popot_agents.worker import http_harness, mcp_client, session_worker
from tests import test_agent_reliability


def test_provider_dns_budget_rechecks_after_condition_wakeup():
    budget = provider_proxy.ProviderDnsBudget(clock=lambda: 0.0)
    key = ('root', 'run', 'provider.test')
    state = provider_proxy._DnsState(active=budget.threshold, last_used=0.0)
    budget.states[key] = state

    def wake(*, timeout):
        state.active = 0
        return True

    budget.changed.wait = wake
    status, body = budget.dispatch(key, {}, None, lambda: (200, b'ok'))
    assert status == 200
    assert body == b'ok'


def test_prepare_pr_tree_same_head_updates_ref(tmp_path):
    worktree = tmp_path / 'checkout'
    worktree.mkdir()
    sha = 'a' * 40
    calls = []

    def git(call, timeout=None, cwd=None):
        args = call[1:]
        calls.append(args)
        if args[0] == 'fetch':
            return 'exit_code=0\n'
        if args[:2] == ['rev-parse', '--verify'] and args[2].startswith('refs/ax/pr-head'):
            return 'exit_code=0\n' + sha
        if args[0] == 'update-ref':
            return 'exit_code=0\n'
        raise AssertionError(call)

    with patch.object(tools, '_checkout_head', return_value=sha), \
            patch.object(tools, '_run_command', side_effect=git):
        assert tools._prepare_pr_tree(
            worktree, 'file:///repo', 'refs/pull/1/head', None, time.monotonic() + 10, True
        ) == (sha, sha)
    assert any(args[0] == 'update-ref' for args in calls)


def test_sonar_issue_missing_key_skips_summary():
    output = json.dumps({'issues': [{'key': 'a'}, {'missing': 'key'}], 'paging': {'total': 2}})
    receipt = work_evidence.observe_tool_result(
        'mcp__sonarqube__search_sonar_issues_in_projects', {}, output, 'poll')
    assert receipt is None


def test_discover_with_retry_without_context_state():
    async def fake_one(alias, config):
        return {'tools': {alias: config['url']}}

    with patch.object(mcp_client, '_discover_one', side_effect=fake_one), \
            patch.object(mcp_client, 'trace_event'):
        result = asyncio.run(mcp_client._discover_with_retry(
            'alias', {'url': 'https://example.test/mcp'}))
    assert result == {'tools': {'alias': 'https://example.test/mcp'}}


def test_session_worker_prepare_bundle_and_completed_result_details():
    role = {'instructions': 'base'}
    payload = {
        'repository_bundle': {'base_revision': 'b' * 40, 'revision': 'a' * 40, 'sha256': 'c' * 64},
        'timeout_seconds': 30,
    }
    with patch('popot_agents.tools._file_action', return_value=json.dumps('/tmp/bundle')):
        remaining = session_worker._prepare_bundle(role, 'Base', payload)
    assert remaining > 0
    assert 'fetch base commit' in role['instructions']

    result = {}
    session_worker._add_result_details(
        result,
        {'result_details': True},
        {'outcome': {'status': 'completed', 'reason': 'answer_returned'}, 'intervention_ids': []},
    )
    assert result['outcome']['status'] == 'completed'
    assert 'checkpoint' not in result


def test_cron_recover_latest_probe_and_interrupted_children():
    rows = [
        {'sessionId': 'a' * 16, 'agent': 'test', 'messages': [], 'role': 'backend_engineer',
         'updatedAt': '2026-12-12T10:00:00+00:00', 'roleConfig': {'_ax_cron': {
             'probe': 'github', 'consecutive_failures': 2,
             'scheduled_at': '2026-12-12T10:00:00+00:00', 'state': 'TASK_STATE_COMPLETED'}}},
        {'sessionId': 'b' * 16, 'agent': 'test', 'messages': [], 'role': 'backend_engineer',
         'updatedAt': '2026-12-12T09:00:00+00:00', 'roleConfig': {'_ax_cron': {
             'probe': 'github', 'consecutive_failures': 9,
             'scheduled_at': '2026-12-12T09:00:00+00:00', 'state': 'TASK_STATE_COMPLETED'}}},
        {'sessionId': 'c' * 16, 'agent': 'test', 'messages': [], 'role': 'backend_engineer',
         'updatedAt': '2026-12-12T11:00:00+00:00', 'roleConfig': {'_ax_cron': {
             'probe': 'github', 'consecutive_failures': 1,
             'scheduled_at': '2026-12-12T11:00:00+00:00', 'state': 'TASK_STATE_COMPLETED'}}},
        {'sessionId': 'd' * 16, 'agent': 'test', 'messages': [], 'role': 'backend_engineer',
         'updatedAt': '2026-12-12T12:00:00+00:00', 'roleConfig': {'_ax_cron': {
             'state': 'TASK_STATE_WORKING'}}},
    ]
    saved = []
    closed = []

    class Store:
        def list_chats(self):
            return rows

        def save(self, *args):
            saved.append(args)

    class Runner:
        def close_session(self, session_id):
            closed.append(session_id)

    scheduler = cron.CronScheduler({}, {'test': Runner()}, Store())
    scheduler.recover_interrupted()
    assert scheduler.probe_failures == 1
    assert closed == ['d' * 16]
    assert rows[3]['roleConfig']['_ax_cron']['state'] == 'TASK_STATE_FAILED'
    assert saved


def test_cron_probe_worker_unavailable_records_failure():
    saved = []
    closed = []

    class Store:
        def save(self, *args):
            saved.append(args)

    class Chat:
        def probe_github(self):
            raise RuntimeError('worker unavailable')

        def close(self):
            closed.append(True)

    class Runner:
        def start_chat(self, *args, **kwargs):
            return Chat()

    config = {'agent': 'test', '_ax_cron': {'probe': 'github', 'state': 'TASK_STATE_SUBMITTED'}}
    scheduler = cron.CronScheduler({}, {'test': Runner()}, Store())
    with patch.object(cron, 'trace_event'), redirect_stderr(io.StringIO()):
        scheduler._execute_observed(('backend_engineer', -1), 'a' * 16, config, 'probe')
    assert config['_ax_cron']['state'] == 'TASK_STATE_FAILED'
    assert config['_ax_cron']['consecutive_failures'] == 1
    assert closed == [True]
    assert saved


class DelegationCoverageTests(unittest.TestCase):
    setUp = test_delegation.DelegationTests.setUp
    send = test_delegation.DelegationTests.send
    wait_task_internal = test_delegation.DelegationTests.wait_task_internal

    def test_dispatch_blocks_when_run_has_provider_dns_block(self):
        with self.service.workflow(self.parent, time.monotonic() + 5, max_turns=4):
            self.service.grants[self.parent].run.metadata['providerDnsBlock'] = 'blocked'
            with self.service.turn(self.parent, 1):
                with self.assertRaisesRegex(A2AError, 'provider DNS'):
                    self.send()

    def test_persistent_child_provider_dns_outcome_blocks_run(self):
        self.runner.callback = lambda *_: {
            'answer': 'DNS unavailable',
            'outcome': {'status': 'failed', 'reason': 'provider_dns_unavailable',
                        'evidence': [], 'errors': [], 'remaining_work': []},
        }
        with self.service.workflow(self.parent, time.monotonic() + 5, max_turns=4):
            with self.service.turn(self.parent, 1):
                task = self.send()
            self.wait_task_internal(task['id'])
            assert self.service.grants[self.parent].run.metadata['providerDnsBlock'] == task['id']

    def test_restore_discovery_streaks_handles_failed_and_matching_children(self):
        run = SimpleNamespace(root_id=self.parent, metadata={'run_id': 'run-1'})

        def row(session, meta, config_extra=None):
            config = {'_ax_delegation': {
                'root_session_id': self.parent, 'run_id': 'run-1',
                'state': 'TASK_STATE_COMPLETED', **meta},
                'mcpServers': {'github': {'url': 'https://example.test/mcp'}}}
            config.update(config_extra or {})
            return {'sessionId': session, 'role': 'backend_engineer', 'roleConfig': config,
                    'updatedAt': '2026-12-12T10:00:00+00:00'}

        failing = row('a' * 16, {'outcome': {'reason': 'provider_dns_unavailable'}})
        skipped = row('b' * 16, {}, {'_ax_harness2_probe': True})
        matching = row('c' * 16, {
            'failure': {'code': 'mcp_discovery_failed'},
            'error': 'MCP server github failed during discovery',
            'workflow': {'checkpoint': {
                'pr_tree': 'saved-tree', 'pr_observations': ['observation']}},
            'outcomeRecordedAt': '2026-12-12T11:00:00+00:00',
        })
        self.store.list_chats = lambda: [skipped, matching, failing]
        with patch.object(self.service, '_record_discovery_outcome',
                          wraps=self.service._record_discovery_outcome) as record:
            self.service._restore_discovery_streaks(run)
        assert run.metadata['providerDnsBlock'] == 'a' * 16
        assert record.call_count == 2
        assert run.metadata['discoveryStreaks']

        metadata = {'run_id': 'run-1'}
        self.service._record_discovery_outcome(metadata, None)
        assert metadata == {'run_id': 'run-1'}


def test_repair_checkpoint_keeps_saved_tree_when_digest_is_unavailable():
    helper = test_agent_reliability.AgentReliabilityTests()
    context = {
        'run_id': 'run-tree',
        'authorization': ['Fix https://github.com/example/repo/pull/90'],
        'pr_requirements': {
            'repository': 'example/repo', 'pullRequest': 90, 'repair': True,
            'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': False,
        },
    }
    state = {
        'run_id': 'run-tree',
        'messages': [{'role': 'user', 'content': 'Fix PR'}],
        'outcome': {'status': 'partial'},
        'auto_pr_checkout': True,
        'pr_tree': 'saved-tree',
    }
    role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash'],
            'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
    checkout = {'directory': 'checkout', 'repository': 'example/repo',
                'pull_request': 90, 'pr_head_at_setup': 'a' * 40,
                'local_head_at_setup': 'a' * 40}
    with patch('popot_agents.worker.http_harness.prepare_pr_checkout', return_value=checkout), \
            patch('popot_agents.worker.http_harness.pr_tree_digest', return_value=None), \
            patch('popot_agents.worker.http_harness.export_artifacts', return_value=[]):
        _, resumed, _ = helper.run_sequence(
            [helper.result('partial', remaining=['verify'])],
            role=role, state=state, run_context=context)
    assert resumed['pr_tree'] == 'saved-tree'
    assert resumed['auto_pr_checkout'] is True


def test_repair_checkpoint_digest_unavailable_without_saved_tree():
    helper = test_agent_reliability.AgentReliabilityTests()
    context = {
        'run_id': 'run-tree-2',
        'authorization': ['Fix https://github.com/example/repo/pull/91'],
        'pr_requirements': {
            'repository': 'example/repo', 'pullRequest': 91, 'repair': True,
            'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': False,
        },
    }
    state = {
        'run_id': 'run-tree-2',
        'messages': [{'role': 'user', 'content': 'Fix PR'}],
        'outcome': {'status': 'partial'},
        'auto_pr_checkout': True,
    }
    role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash'],
            'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
    checkout = {'directory': 'checkout', 'repository': 'example/repo',
                'pull_request': 91, 'pr_head_at_setup': 'a' * 40,
                'local_head_at_setup': 'a' * 40}
    with patch('popot_agents.worker.http_harness.prepare_pr_checkout', return_value=checkout), \
            patch('popot_agents.worker.http_harness.pr_tree_digest', return_value=None), \
            patch('popot_agents.worker.http_harness.export_artifacts', return_value=[]):
        _, resumed, _ = helper.run_sequence(
            [helper.result('partial', remaining=['verify'])],
            role=role, state=state, run_context=context)
    assert 'pr_tree' not in resumed


def test_interrupted_pi_completes_missing_tool_results_and_pending_children():
    helper = test_agent_reliability.AgentReliabilityTests()
    state = {
        'messages': [
            {'role': 'user', 'content': 'Run checks'},
            {'role': 'assistant', 'tool_calls': [
                {'id': 'call-1', 'function': {'name': 'calculate', 'arguments': '{}'}},
                {'id': 'call-2', 'function': {'name': 'calculate', 'arguments': '{}'}},
            ]},
            {'role': 'tool', 'tool_call_id': 'call-1', 'content': 'done'},
        ],
        'outcome': {'status': 'partial'},
    }

    def interrupt(steps, _deadline):
        try:
            step = next(steps)
            return step.on_interruption('Pi stopped')
        finally:
            steps.close()

    with patch.object(http_harness, 'run_pi', side_effect=interrupt), \
            patch.object(http_harness, '_pending_interventions', return_value=[]):
        _, interrupted, _ = helper.run_sequence(
            [], role={'tools': []}, state=state, use_pi=True)
    assert interrupted['outcome']['reason'] == 'pi_interrupted'

    state_with_children = {
        'messages': [{'role': 'assistant', 'tool_calls': [{'id': 'call-3'}]}],
        'outcome': {'status': 'partial'},
        'failed_delegations': [
            [['qa_engineer', 'check'], {'role': 'qa_engineer', 'session_id': 'a' * 16, 'pending': True}]
        ],
    }
    with patch.object(http_harness, 'run_pi', side_effect=interrupt), \
            patch.object(http_harness, '_pending_interventions', return_value=[]):
        _, waiting, _ = helper.run_sequence(
            [], role={'tools': []}, state=state_with_children, use_pi=True)
    assert waiting['outcome']['reason'] == 'child_pending'


def test_interrupted_pi_loop_with_only_tool_messages_completes_normally():
    def interrupt(steps, _deadline):
        try:
            return next(steps).on_interruption('Pi stopped')
        finally:
            steps.close()

    with patch.dict('os.environ', {'HARNESS_BASE_URL': 'http://fake/v1',
                                    'HARNESS_MODEL': 'fake'}, clear=True), \
            patch.object(http_harness, 'run_pi', side_effect=interrupt), \
            patch.object(http_harness, '_pending_interventions', return_value=[]), \
            redirect_stderr(io.StringIO()):
        answer = http_harness.run_http(
            [{'role': 'tool', 'tool_call_id': 'call-1', 'content': 'done'}],
            {'tools': []}, use_pi=True)
    assert answer == 'Pi stopped'


def test_pending_intervention_resets_incompatible_checkout():
    helper = test_agent_reliability.AgentReliabilityTests()
    comment = {'id': 'c' * 32, 'message': 'Fix https://github.com/example/repo/pull/92'}
    context = {
        'run_id': 'run-intervention',
        'authorization': ['Fix https://github.com/example/repo/pull/90'],
        'pr_requirements': {
            'repository': 'example/repo', 'pullRequest': 90, 'repair': True,
            'coverage_scope': 'none', 'minimum_coverage': 0, 'issues': False,
        },
    }
    state = {
        'run_id': 'run-intervention',
        'messages': [{'role': 'user', 'content': 'Fix PR'}],
        'outcome': {'status': 'partial'},
        'auto_pr_checkout': True,
        'pr_tree': 'saved-tree',
    }
    role = {'_ax_role': 'backend_engineer', 'tools': ['git_clone', 'bash'],
            'permissions': {'shell': True, 'internet': True, 'workspace': 'persistent'}}
    checkout = {'directory': 'checkout', 'repository': 'example/repo',
                'pull_request': 90, 'pr_head_at_setup': 'a' * 40,
                'local_head_at_setup': 'a' * 40}
    pending = {'calls': 0}

    def interventions():
        pending['calls'] += 1
        return [] if pending['calls'] == 1 else [comment]

    with patch('popot_agents.worker.http_harness._pending_interventions', side_effect=interventions), \
            patch('popot_agents.worker.http_harness.prepare_pr_checkout', return_value=checkout), \
            patch('popot_agents.worker.http_harness.pr_tree_digest', return_value=None), \
            patch('popot_agents.worker.http_harness.export_artifacts', return_value=[]):
        _, resumed, _ = helper.run_sequence(
            [helper.result('partial', remaining=['verify'])],
            role=role, state=state, run_context=context)
    assert 'pr_tree' not in resumed
    assert resumed['outcome']['status'] == 'partial'


def test_model_response_rejects_malformed_tool_call_without_id():
    helper = test_agent_reliability.AgentReliabilityTests()
    malformed = {'tool_calls': [{'function': {'name': 'calculate', 'arguments': '{"expression":"1+1"}'}}]}
    with pytest.raises(RuntimeError, match='invalid tool call'):
        helper.run_sequence([malformed], role={'tools': ['calculate']})
