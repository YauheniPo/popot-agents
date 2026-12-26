import hashlib
import io
import json
import runpy
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import ax_local.api.delegation as delegation
from popot_agents import tools
from popot_agents.repository_handoff import REVIEW_REPOSITORY_BUNDLE
from popot_agents.worker import checks, child_tasks, tool_calls
from popot_agents.worker.pi_session import PiSession
from popot_agents.work_evidence import evidence_event, observe_tool_result

HEAD = 'a' * 40
BASE = 'b' * 40


def test_tool_receipt_and_evidence_keep_normalized_base_revision():
    data = {'number': 111, 'head': {'sha': HEAD}, 'headRefOid': HEAD, 'baseRefOid': BASE,
            'base': {'sha': BASE, 'ref': 'main'}, 'user': {'login': 'u'}, 'state': 'open'}
    receipt = observe_tool_result(
        'mcp__github__pull_request_read',
        {'owner': 'yauhenipo', 'repo': 'popot-agents', 'pullNumber': 111, 'method': 'get'},
        json.dumps(data), 'call-1')
    assert receipt['revision'] == HEAD
    assert receipt['baseRevision'] == BASE
    receipt['baseRevision'] = BASE.upper()
    saved = evidence_event(json.dumps({'event': 'work_evidence', 'receipt': receipt}))
    assert saved['baseRevision'] == BASE


def test_suite_key_skips_non_invocations_and_output_flags(tmp_path):
    (tmp_path / '.git').mkdir()
    assert checks._suite_key(tmp_path, HEAD, ['python', '-c', 'x'], {}) is None
    assert checks._suite_key(tmp_path, HEAD, ['python', '-m', 'pytest', '--cov=x'], {}) is None
    assert checks._suite_key(tmp_path, HEAD, ['python', '-m', 'pytest', '-q'], {}) is not None


def test_handoff_appends_reusable_assessment_without_assessment_key():
    call = SimpleNamespace(arguments={'task': 'fix', 'role': 'backend_engineer'},
                           revision=HEAD, delegation_key='key')
    session = SimpleNamespace(
        role_config={}, user_updates={}, tool_evidence=[], user_context={}, requirements={},
        child_results=SimpleNamespace(failed={}, handoff_checks=lambda: []))
    captured = {}
    assessment = {'callId': 'assessment'}

    def fake_handoff(task, context, role_config, previous_attempt=None, checks=None):
        captured['checks'] = checks
        return 'rendered'

    with patch.object(child_tasks, 'needs_checkpoint', return_value=False), \
         patch.object(child_tasks, 'publication_policy', return_value='policy'), \
         patch.object(child_tasks, 'reusable_checks', return_value=[]), \
         patch.object(child_tasks, 'reusable_assessment', return_value=assessment), \
         patch.object(child_tasks, 'handoff_task', side_effect=fake_handoff):
        child_tasks._handoff(session, call, None, None)
    assert captured['checks'] == [assessment]


def test_pi_session_dependency_checks_match_run_and_revision():
    session = object.__new__(PiSession)
    session.resuming = False
    session.run_id = 'run-1'
    session.check_cache = {}
    match = {'runId': 'run-1', 'revision': HEAD, 'suiteKey': 'suite-1'}
    session.run_context = {'target_revision': HEAD, 'dependency_checks': [
        match,
        {'runId': 'other', 'revision': HEAD, 'suiteKey': 'suite-2'},
        {'runId': 'run-1', 'revision': BASE, 'suiteKey': 'suite-3'},
    ]}
    session._load_dependency_checks()
    assert session.check_cache == {'suite-1': match}
    session.resuming = True
    session.check_cache = {}
    session._load_dependency_checks()
    assert session.check_cache == {}


def test_read_workspace_keeps_missing_file_when_fallback_fails():
    executor = object.__new__(tool_calls.ToolBatch)
    executor.reads = None
    executor.session = SimpleNamespace(allowed=[], tool_seconds=lambda: 10,
                                       checkout={'directory': 'repo'},
                                       memory=SimpleNamespace(correction_attempts=0, corrections=0))
    call = SimpleNamespace(call_id='c1', name='read_file', arguments={'path': 'src/a.py'})
    missing = tools.MissingWorkspaceFile('missing')
    with patch.object(tool_calls.tools, 'execute_tool',
                      side_effect=[missing, tool_calls.ToolInputError('bad')]):
        with pytest.raises(tools.MissingWorkspaceFile) as exc:
            executor.read_workspace(call)
    assert exc.value is missing
    assert executor.session.memory.correction_attempts == 1
    assert executor.session.memory.corrections == 0


def _file_worker_exit_code(tmp_path, action):
    with patch.object(tools, 'WORKSPACE_ROOT', tmp_path), \
         patch.object(sys, 'argv', ['file_worker.py', action]), \
         patch.object(sys, 'stdin', io.StringIO(json.dumps({'path': 'missing.txt'}))):
        with pytest.raises(SystemExit) as exc:
            runpy.run_module('popot_agents.worker.file_worker', run_name='__main__')
    return exc.value.code


def test_file_worker_missing_path_uses_action_exit_code(tmp_path, capsys):
    assert _file_worker_exit_code(tmp_path, 'read') == 3
    assert 'missing.txt' in capsys.readouterr().err
    assert _file_worker_exit_code(tmp_path, 'read_tool_output') == 2


def test_wait_dependencies_wraps_export_validation_error():
    service = object.__new__(delegation.DelegationService)
    service.graph = SimpleNamespace(wait=lambda *args: None)
    service.store = {'dep-1': {
        'role': 'backend_engineer',
        'roleConfig': {'_ax_delegation': {
            'state': 'completed',
            'outcome': {'status': 'completed', 'revision': HEAD, 'artifacts': []},
        }},
    }}
    service.lock = threading.Lock()
    service._startup_remaining = lambda job: 10
    service._dependency_exports = lambda *args: (_ for _ in ()).throw(ValueError('bad export'))
    job = SimpleNamespace(session_id='child-1', waiting_for=None, dependency_artifacts={},
                          config={'_ax_delegation': {'depends_on': ['dep-1']}})
    blocked = getattr(delegation, 'DependencyBlocked', Exception)
    with pytest.raises(blocked, match='Dependency export failed: bad export'):
        service._wait_dependencies(job)


def test_dependency_exports_skip_repository_handoff_only_payloads():
    content = 'bundle'
    artifact = {'name': REVIEW_REPOSITORY_BUNDLE, 'content': content,
                'sha256': hashlib.sha256(content.encode()).hexdigest()}
    job = SimpleNamespace(config={'_ax_delegation': {}}, dependency_artifacts={})
    report = {'sessionId': 'dep-1', 'outcome': {'revision': HEAD}}
    delegation.DelegationService._dependency_exports(job, [report], [[artifact]])
    assert job.dependency_artifacts == {}
    assert 'artifacts' not in report
    assert 'artifacts_unavailable' not in report


def _readiness_receipt(observed_at):
    return {
        'kind': 'pr_readiness', 'source': 'tool_result', 'status': 'passed',
        'revisionSource': 'pr_assessment', 'runId': 'run-1', 'repository': 'o/r',
        'pullRequest': 111, 'revision': HEAD, 'baseRevision': BASE,
        'observedAt': observed_at, 'coverageScope': 'patch', 'minimumCoverage': 100,
        'issuesChecked': False, 'summary': 'assessment', 'sourceSessionId': 'child-assessment',
    }


def _assessment_session(child, observed_at):
    receipt = _readiness_receipt(observed_at)
    session = SimpleNamespace(
        run_id='run-1',
        requirements={'repository': 'o/r', 'pullRequest': 111,
                      'coverage_scope': 'patch', 'minimum_coverage': 100, 'issues': False},
        tool_evidence=[receipt],
        child_results=SimpleNamespace(completed={'child-assessment': child}, failed={},
                                      observations=lambda: []))
    session.scoped_assessment = lambda receipts, target: PiSession.scoped_assessment(session, receipts, target)
    return session, receipt


def test_reusable_assessment_requires_matching_scoped_revision():
    from datetime import datetime, timezone
    observed_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    session, receipt = _assessment_session(
        {'stage': 'pr_readiness', 'outcome': {'revision': HEAD}}, observed_at)
    assert child_tasks.reusable_assessment(session, HEAD) == receipt
    assert child_tasks.reusable_assessment(session, BASE) is None


@pytest.mark.parametrize('child', [
    {'stage': 'code_review', 'role': 'code_reviewer', 'outcome': {'revision': HEAD}},
    {'stage': 'pr_readiness', 'role': 'pr_readiness', 'outcome': {'revision': BASE}},
])
def test_delegate_skips_reuse_for_mismatched_stage_or_revision(child):
    from datetime import datetime, timezone
    observed_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    session, _ = _assessment_session(child, observed_at)
    assessment_key = ('pr_readiness', 'o/r', 111, HEAD, 'patch', 100, False)
    call = SimpleNamespace(
        arguments={'role': 'code_reviewer', 'task': 'assess PR'},
        revision=HEAD, delegation_scope='subtask', identity=None,
        completed_child=None, delegation_key=None)
    with patch.object(child_tasks, '_assignment', return_value=(assessment_key, None)), \
         patch.object(child_tasks, '_select_child', return_value=('assignment', None)), \
         patch.object(child_tasks, 'enforce_child_recovery', return_value=False), \
         patch.object(child_tasks, '_check_replacement'), \
         patch.object(child_tasks, '_handoff'), \
         patch.object(child_tasks, '_submit', return_value='submitted') as submit, \
         patch.object(child_tasks.progress, 'trace_event') as trace:
        assert child_tasks._delegate(session, call) == 'submitted'
        submit.assert_called_once()
        trace.assert_not_called()


def test_delegate_reuses_matching_readiness_assessment():
    from datetime import datetime, timezone
    observed_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    child = {'stage': 'pr_readiness', 'role': 'pr_readiness', 'outcome': {'revision': HEAD}}
    session, receipt = _assessment_session(child, observed_at)
    assessment_key = ('pr_readiness', 'o/r', 111, HEAD, 'patch', 100, False)
    call = SimpleNamespace(
        arguments={'role': 'code_reviewer', 'task': 'assess PR'},
        revision=HEAD, delegation_scope='subtask', identity=None,
        completed_child=None, delegation_key=None)
    with patch.object(child_tasks, '_assignment', return_value=(assessment_key, None)), \
         patch.object(child_tasks, '_select_child', return_value=('assignment', None)), \
         patch.object(child_tasks, 'enforce_child_recovery', return_value=False), \
         patch.object(child_tasks, '_check_replacement'), \
         patch.object(child_tasks, '_handoff'), \
         patch.object(child_tasks, '_submit', return_value='submitted') as submit, \
         patch.object(child_tasks.progress, 'trace_event') as trace:
        reused = json.loads(child_tasks._delegate(session, call))
        assert reused == {
            'sessionId': 'child-assessment', 'role': 'pr_readiness', 'executed': False,
            'stage': 'pr_readiness', 'state': 'TASK_STATE_COMPLETED', 'revision': HEAD,
            'observedAt': receipt['observedAt'], 'answer': 'assessment',
            'notice': 'Reused prior observation. Omit revision to refresh the live PR.',
        }
        submit.assert_not_called()
        trace.assert_called_once_with('pr_assessment_reused', session_id='child-assessment', revision=HEAD)
