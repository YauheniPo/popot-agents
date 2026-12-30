"""Approval and verification evidence must stay scoped to the current run."""
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import patch

from ax_local.api import publications
from ax_local.api.delegation import Run
from ax_local.api.workflow_cards import WorkflowCards


def test_newer_patch_evicts_oldest_and_keeps_replacements_current(monkeypatch):
    monkeypatch.setattr(publications, '_PATCHES', OrderedDict())
    for i in range(8):
        publications._cache_patch('root', {'id': i}, str(i))
    publications._cache_patch('root', {'id': 0}, 'updated')
    publications._cache_patch('root', {'id': 8}, 'latest')
    assert publications.pending_patch('root', {'id': 1}) is None
    assert publications.pending_patch('root', {'id': 0}) == 'updated'


def test_repair_pause_requires_same_worker_and_original_failure():
    item = {'session_id': 'child', 'outcome': {'reason': 'publication_approval_required'}}
    assert not publications._repair_pause(item, 'child', 'head')
    item['previous_failure'] = {'reason': 'checks'}
    assert not publications._repair_pause(item, 'other', 'head')


def test_pending_diff_cannot_reveal_another_publication():
    worker = 'a' * 16
    handler = SimpleNamespace(api=object(), dashboard=False)
    assert WorkflowCards.dispatch(handler, worker, base='stale') == (409, {})
    card = {'root': worker, 'rows': [{'reason': 'publication_approval_required'}],
            'canContinue': True, 'run': 'run', 'publications': [
                {'id': 'other'}, {'id': 'selected', 'requestedRun': 'past'}]}
    with patch('ax_local.api.workflow_cards.lookup', return_value=card):
        assert WorkflowCards.dispatch(handler, worker, diff='selected', run='run') == (409, {})


def test_failed_child_cannot_supply_a_passing_readiness_observation():
    run = Run(deadline=100, metadata={'run_id': 'run'})
    sha = 'a' * 40
    job = SimpleNamespace(session_id='child', config={
        '_ax_delegation': {'parent_session_id': 'root', 'run_id': 'run', 'outcome': {'status': 'failed'}},
        '_work_evidence': [{'source': 'tool_result', 'tool': 'pr_readiness', 'kind': 'pr_readiness',
                            'observedAt': '2026-01-01', 'runId': 'run', 'repository': 'org/repo',
                            'pullRequest': 1, 'revision': sha, 'status': 'passed'}]})
    run.remember_suites(job)
    parent, item = run.pr_observations[0]
    assert parent == 'root'
    assert item['status'] == 'failed'
