from unittest.mock import Mock, patch

import pytest

from ax_local.cluster import registry_cleanup as registry


def test_preserves_tagged_and_recent_indexes_including_old_nested_layers():
    children = {'pin': ['image', 'attestation'], 'recent': ['old-index'], 'old-index': ['image', 'child']}

    def request(method, path):
        assert method == 'GET'
        digest = path.split('/')[-1]
        return digest, {'schemaVersion': 2, 'manifests': [{'digest': c} for c in children.get(digest, [])]}

    old = {'pin', 'image', 'attestation', 'child', 'old-index', 'abandoned'}
    with patch.object(registry, '_request', request):
        assert registry._candidates(old | {'recent'}, old, {'pin'}) == ['abandoned']
        with pytest.raises(ValueError, match='Missing'):
            registry._candidates(old - {'child'}, old, {'pin', 'old-index'})


def test_restores_original_registry_on_failed_delete():
    docker = Mock(side_effect=['', 'private', '127.0.0.1:123', '', ''])
    with patch.object(registry, '_docker', docker), patch.object(registry, '_uploads', return_value=False), \
         patch.object(registry, '_wait_for_tags'), patch.object(registry, '_revisions', return_value={'old'}), \
         patch.object(registry, '_request', side_effect=OSError):
        with pytest.raises(OSError):
            registry._collect('original', 'image', ['old'], {'ax04': 'pin'}, {'old'})
    assert [call.args for call in docker.call_args_list[-2:]] == [('stop', 'private'), ('start', 'original')]


def test_busy_or_mismatched_cluster_skips_collection(tmp_path, monkeypatch):
    (tmp_path / 'ax04').mkdir()
    (tmp_path / 'ax04/worker-image').write_text('localhost:5001/popot-agent-ax@pin')
    info = '[{"Config":{"Image":"registry:3"},"State":{"Running":true},"Image":"id","Id":"registry"}]'
    monkeypatch.setattr(registry, '_docker', lambda cmd, *_: info if cmd == 'container' else '127.0.0.1:5001')
    monkeypatch.setattr(registry, '_revisions', lambda *args: {'old'} if args else {'pin', 'old'})
    monkeypatch.setattr(registry, '_uploads', lambda: False)
    monkeypatch.setattr(registry, '_tags', lambda: {'ax04': 'pin'})
    monkeypatch.setattr(registry, '_request', lambda *args: ('pin', {'schemaVersion': 2}))
    collect = Mock(return_value=1)
    monkeypatch.setattr(registry, '_collect', collect)
    with patch.object(registry.subprocess, 'check_output', side_effect=['NAME\nactive', 'NAME', 'NAME']):
        assert registry.rotate(tmp_path) == 0
        assert registry.rotate(tmp_path) == 1
        (tmp_path / 'ax04/worker-image').write_text('other')
        assert registry.rotate(tmp_path) == 0
    collect.assert_called_once_with('registry', 'id', ['old'], {'ax04': 'pin'}, {'pin', 'old'})


@pytest.mark.parametrize('changed', ['upload', 'revision', 'tag', None])
def test_exclusive_registry_maintenance_rechecks_state_and_preserves_other_repositories(changed):
    tags = {'ax04': 'pin'}
    commands = []

    def docker(*args):
        commands.append(args)
        if args[:2] == ('run', '-d'):
            return 'private'
        if args[0] == 'port':
            return '127.0.0.1:123'
        return ''

    revisions = {'old', 'pin'}
    current = revisions | {'new'} if changed == 'revision' else revisions
    with patch.object(registry, '_docker', docker), \
         patch.object(registry, '_uploads', return_value=changed == 'upload'), \
         patch.object(registry, '_revisions', return_value=current), \
         patch.object(registry, '_tags', return_value={'ax04': 'new'} if changed == 'tag' else tags), \
         patch.object(registry, '_request') as request:
        if changed == 'tag':
            with pytest.raises(RuntimeError, match='tags changed'):
                registry._collect('original', 'image', ['old'], tags, revisions)
        else:
            assert registry._collect('original', 'image', ['old'], tags, revisions) == int(not changed)
    assert commands[-1] == ('start', 'original')
    assert commands.index(('stop', 'private')) < len(commands) - 1
    gc = [cmd for cmd in commands if 'garbage-collect' in cmd]
    if changed:
        request.assert_not_called()
        assert not gc
    else:
        request.assert_called_once_with('DELETE', 'manifests/old', 123)
        assert len(gc) == 1
        assert '--delete-untagged' not in gc[0]
        assert '-m' not in gc[0]


def test_rotate_exits_when_candidates_empty(tmp_path, monkeypatch):
    import json
    (tmp_path / 'ax04').mkdir()
    (tmp_path / 'ax04/worker-image').write_text('localhost:5001/ax04@pin')
    docker = Mock(side_effect=[json.dumps([{'State': {'Running': True}, 'Config': {'Image': 'registry:3'}, 'Id': 'id', 'Image': 'img'}]), '127.0.0.1:5001:5000'])
    monkeypatch.setattr(registry, '_docker', docker)
    monkeypatch.setattr(registry, '_revisions', Mock(return_value={'old'}))
    monkeypatch.setattr(registry, '_uploads', Mock(return_value=False))
    monkeypatch.setattr(registry, '_tags', Mock(return_value={'ax04': 'pin'}))
    monkeypatch.setattr(registry.subprocess, 'check_output', Mock(return_value='NAME\nx\n'))
    monkeypatch.setattr(registry, '_candidates', Mock(return_value=[]))
    assert registry.rotate(tmp_path) == 0
