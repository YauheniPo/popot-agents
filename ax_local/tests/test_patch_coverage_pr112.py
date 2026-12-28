import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ax_local.api.delegation import Run, MAX_RECEIPTS
from ax_local.cluster import cache_cleanup, registry_cleanup as registry


class FakeResponse:
    def __init__(self, status=200, headers=None, body=None):
        self.status = status
        self.headers = headers or {}
        self.body = json.dumps(body if body is not None else {}).encode()

    def getheader(self, name):
        return self.headers.get(name)

    def read(self):
        return self.body


class FakeConnection:
    instances = []
    response = None

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.requested = None
        self.closed = False
        FakeConnection.instances.append(self)

    def request(self, method, path, headers=None):
        self.requested = (method, path, headers)

    def getresponse(self):
        return FakeConnection.response

    def close(self):
        self.closed = True


def test_registry_helpers_cover_request_validation_and_responses(monkeypatch):
    with patch.object(registry, 'subprocess') as subprocess:
        subprocess.check_output.return_value = ' value \n'
        assert registry._docker('image', 'ls') == 'value'
        assert subprocess.check_output.call_args.args[0] == [*registry.DOCKER, 'image', 'ls']

    with pytest.raises(ValueError, match='Invalid registry path'):
        registry._request('GET', '../bad')

    monkeypatch.setattr(FakeConnection, 'response', FakeResponse(200, {'Docker-Content-Digest': 'digest'}, {'ok': True}))
    with patch.object(registry, 'HTTPConnection', FakeConnection):
        assert registry._request('GET', 'tags/list', 5000) == ('digest', {'ok': True})
    assert FakeConnection.instances[-1].closed is True

    monkeypatch.setattr(FakeConnection, 'response', FakeResponse(202))
    with patch.object(registry, 'HTTPConnection', FakeConnection):
        assert registry._request('DELETE', 'manifests/digest', 5000) is None

    monkeypatch.setattr(FakeConnection, 'response', FakeResponse(500))
    with patch.object(registry, 'HTTPConnection', FakeConnection):
        with pytest.raises(RuntimeError, match='Unexpected registry response'):
            registry._request('GET', 'tags/list')

    monkeypatch.setattr(FakeConnection, 'response', FakeResponse(200, {'Link': 'next'}))
    with patch.object(registry, 'HTTPConnection', FakeConnection):
        with pytest.raises(RuntimeError, match='Unexpected registry response'):
            registry._request('DELETE', 'manifests/digest')


def test_registry_tags_candidates_revisions_uploads_and_wait():
    def request(method, path, *args, **kwargs):
        assert method == 'GET'
        if path == 'tags/list':
            return None, {'tags': ['one', 'two']}
        return 'd-' + path.rsplit('/', 1)[-1], {}

    with patch.object(registry, '_request', side_effect=request):
        assert registry._tags() == {'one': 'd-one', 'two': 'd-two'}

    manifests = {
        'a': ('a', {'schemaVersion': 2, 'manifests': [{'digest': 'b'}]}),
        'b': ('b', {'schemaVersion': 2}),
    }
    with patch.object(registry, '_request', side_effect=lambda _m, p: manifests[p.rsplit('/', 1)[-1]]):
        assert registry._candidates({'a', 'b'}, {'a', 'b'}, {'a'}) == []
        with pytest.raises(ValueError, match='Missing worker manifest'):
            registry._candidates({'a'}, set(), {'a'})
    with patch.object(registry, '_request', return_value=('wrong', {'schemaVersion': 2})):
        with pytest.raises(ValueError, match='Unexpected worker manifest'):
            registry._candidates({'a'}, set(), {'a'})

    path = f'{registry.STORAGE}/{registry.REPO}/_manifests/revisions/sha256'
    good = f'{path}/{"a" * 64}/link'
    with patch.object(registry, '_docker', return_value=f'{good}\n{path}/bad/link') as docker:
        assert registry._revisions('-mtime', '+6') == {'sha256:' + 'a' * 64}
        assert docker.call_args.args[:3] == ('exec', registry.REGISTRY, 'find')

    with patch.object(registry, '_docker', return_value='upload'):
        assert registry._uploads() is True

    with patch.object(registry, '_tags', side_effect=[ConnectionError(), {'ax04': 'pin'}]), \
         patch.object(registry, 'time'):
        registry._wait_for_tags(5001, {'ax04': 'pin'})
    with patch.object(registry, '_tags', side_effect=ConnectionError()), patch.object(registry, 'time'):
        with pytest.raises(RuntimeError, match='did not respond'):
            registry._wait_for_tags(5001, {})
    with patch.object(registry, '_tags', return_value={'other': 'tag'}), patch.object(registry, 'time'):
        with pytest.raises(RuntimeError, match='tags changed'):
            registry._wait_for_tags(5001, {'ax04': 'pin'})


def test_registry_rotate_returns_early_for_each_precondition(tmp_path, monkeypatch):
    assert registry.rotate(tmp_path) == 0

    (tmp_path / 'ax04').mkdir()
    pin = tmp_path / 'ax04/worker-image'
    pin.write_text(f'localhost:5001/{registry.REPO}@pin')
    info = '[{"Config":{"Image":"registry:3"},"State":{"Running":true},"Image":"id","Id":"registry"}]'

    def docker(*args):
        if args[:2] == ('container', 'inspect'):
            return '[{"Config":{"Image":"other"},"State":{"Running":true}}]'
        return ''

    monkeypatch.setattr(registry, '_docker', docker)
    assert registry.rotate(tmp_path) == 0

    def docker_port(*args):
        if args[:2] == ('container', 'inspect'):
            return info
        if args[0] == 'port':
            return '127.0.0.1:9999'
        return ''

    monkeypatch.setattr(registry, '_docker', docker_port)
    assert registry.rotate(tmp_path) == 0

    monkeypatch.setattr(registry, '_docker', lambda *args: info if args[0] == 'container' else '127.0.0.1:5001')
    monkeypatch.setattr(registry, '_revisions', lambda *args, **kwargs: {'old'} if args else set())
    monkeypatch.setattr(registry, '_uploads', lambda *args: False)
    monkeypatch.setattr(registry, '_tags', lambda: {'ax04': 'pin'})
    with patch.object(registry.subprocess, 'check_output', return_value='NAME\nactive'):
        assert registry.rotate(tmp_path) == 0

    pin.write_text(f'localhost:5001/{registry.REPO}@pin')
    monkeypatch.setattr(registry, '_revisions', lambda *args, **kwargs: {'old'} if args else {'pin', 'old'})
    monkeypatch.setattr(registry, '_uploads', lambda *args: True)
    with patch.object(registry.subprocess, 'check_output', return_value='NAME\nactive'):
        assert registry.rotate(tmp_path) == 0

    monkeypatch.setattr(registry, '_uploads', lambda *args: False)
    monkeypatch.setattr(registry, '_candidates', lambda *args: [])
    with patch.object(registry.subprocess, 'check_output', return_value='NAME\nactive'):
        assert registry.rotate(tmp_path) == 0


def test_cache_cleanup_handles_empty_and_unused_images():
    with patch.object(cache_cleanup.subprocess, 'check_output', return_value=''):
        assert cache_cleanup.prune_test_images() == 0
    outputs = ['id\n', '[{"Id":"img","RepoTags":[]}]', '']
    with patch.object(cache_cleanup.subprocess, 'check_output', side_effect=outputs):
        assert cache_cleanup.prune_test_images() == 0


def _job(run_id='run', observations=None, outcome=None, parent='parent'):
    return SimpleNamespace(session_id='child', config={
        '_ax_delegation': {
            'parent_session_id': parent, 'run_id': run_id,
            'outcome': outcome or {'status': 'completed', 'revision': 'a' * 40},
        },
        '_work_evidence': observations or [],
    })


def _check(revision='a' * 40, suite='suite', observed='2026-01-02T00:00:00Z', **extra):
    item = {
        'kind': 'checks', 'source': 'tool_result', 'runId': 'run', 'observedAt': observed,
        'tool': 'run_checks', 'revision': revision, 'suiteKey': suite, 'status': 'passed',
        'workingTreeClean': True, 'exitCode': 0, 'summary': 'ok',
    }
    item.update(extra)
    return item


def test_remember_suites_covers_invalid_stale_and_eviction_paths():
    run = Run(deadline=0)
    run.metadata['run_id'] = 'run'
    # Invalid suite key is ignored.
    run.remember_suites(_job(observations=[_check(suite='')]))
    assert run.suites == {}

    run.remember_suites(_job(observations=[_check(observed='2026-02-01T00:00:00Z')]))
    assert len(run.suites) == 1
    # Older observation for an existing key does not replace the newer receipt.
    run.remember_suites(_job(observations=[_check(observed='2026-01-01T00:00:00Z')]))
    assert len(run.suites) == 1

    # A non-completed outcome skips storing while still evaluating eviction.
    run.remember_suites(_job(observations=[_check(suite='other')],
                             outcome={'status': 'failed', 'revision': 'a' * 40}))
    assert len(run.suites) == 1

    run.suites = {('parent', str(i), 'suite'): {'observedAt': 'z'} for i in range(MAX_RECEIPTS)}
    run.remember_suites(_job(observations=[_check(revision='b' * 40, suite='new')],
                             outcome={'status': 'completed', 'revision': 'b' * 40}))
    assert len(run.suites) == MAX_RECEIPTS
    assert ('parent', 'b' * 40, 'new') in run.suites
