"""Coverage for publication validation, claiming, and approval edge paths."""
from types import SimpleNamespace

import pytest

from ax_local.api import publications

SHA = 'a' * 40
DIGEST = 'b' * 64
PUSH = {'action': 'push', 'repo': 'owner/repo', 'target': 'topic', 'sha': SHA}


def _grant(meta=None):
    metadata = {'run_id': 'run-1', 'publication_scope': 'run-1',
                'publication_owner': 'worker-1'} if meta is None else meta
    return SimpleNamespace(
        session_id='worker-1', root_id='root-1',
        config={'tools': ['bash'], 'mcpServers': {'github': {'tools': [
            'create_pull_request', 'pull_request_review_write']}}},
        run=SimpleNamespace(metadata=metadata),
    )


class _Store:
    def __init__(self, details=None, saved=None):
        self.details = details or {}
        self.saved = saved
        self.calls = []

    def get(self, root):
        return self.saved

    def run_details(self, root, run, change):
        self.calls.append((root, run))
        change(self.details)


def test_validate_rejects_descriptor_fields_and_identity():
    grant = _grant()
    with pytest.raises(ValueError, match='invalid publication descriptor'):
        publications._validate(grant, {'unexpected': 1})
    with pytest.raises(ValueError, match='invalid publication fields'):
        publications._validate(grant, {**PUSH, 'target': 5})
    with pytest.raises(ValueError, match='invalid publication identity'):
        publications._validate(grant, {**PUSH, 'repo': 'bad repo'})
    with pytest.raises(ValueError, match='missing change digest'):
        publications._validate(grant, {**PUSH, 'action': 'pull_request_review_write'})


def test_publication_request_requires_workflow_scope():
    store = _Store()
    grant = _grant({'publication_owner': 'worker-1'})
    with pytest.raises(ValueError, match='workflow required'):
        publications.publication_request(store, grant, {'method': 'claim', 'operation': PUSH})


def test_publication_request_observed_reconciles_pr_lookup_only():
    op = {**PUSH, 'action': 'create_pull_request'}
    store = _Store()
    result = publications.publication_request(
        store, _grant(), {'method': 'observed', 'operation': op})
    assert result == {'id': result['id'], 'state': 'confirmed'}
    assert store.calls == [('root-1', 'run-1')]

    store = _Store()
    grant = _grant()
    with pytest.raises(ValueError, match='only PR lookups'):
        publications.publication_request(
            store, grant, {'method': 'observed', 'operation': PUSH})


def test_publication_request_confirm_and_limit_errors():
    store = _Store()
    grant = _grant()
    with pytest.raises(ValueError, match='publication not claimed'):
        publications.publication_request(store, grant, {'method': 'confirm', 'operation': PUSH})

    details = {'publications': {f'op-{i}': {'state': 'confirmed'} for i in range(256)}}
    store = _Store(details=details)
    grant = _grant()
    with pytest.raises(ValueError, match='publication limit reached'):
        publications.publication_request(
            store, grant, {'method': 'claim', 'operation': PUSH})


def test_approve_publication_rejects_wrong_run_and_missing_item():
    saved = {'roleConfig': {'_workflow': {'run_id': 'other', 'state': 'blocked'}}}
    assert publications.approve_publication(_Store(saved=saved), 'root-1', 'run-1', 'key') is False

    saved = {'roleConfig': {'_workflow': {
        'run_id': 'run-1', 'state': 'blocked', 'publication_scope': 'scope-1'}}}
    store = _Store(saved=saved)
    assert publications.approve_publication(store, 'root-1', 'run-1', 'key') is False
    assert store.calls == [('root-1', 'scope-1')]
