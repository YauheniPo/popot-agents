import base64
import hashlib
import json
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

from popot_agents import repository_handoff as handoff
from popot_agents import tools


def bundle(content=b'changes'):
    return {'revision': 'a' * 40, 'sha256': hashlib.sha256(content).hexdigest(),
            'content': base64.b64encode(content).decode()}


@pytest.mark.parametrize('invalid', [
    None, {}, {'extra': 1}, {'revision': 'short'}, {'sha256': 'short'}, {'content': 7},
    {'base_revision': 'a' * 40}, {'base_revision': 'invalid'},
])
def test_invalid_bundle_is_rejected(invalid):
    payload = {**bundle(), **invalid} if invalid else invalid
    with pytest.raises(ValueError):
        handoff.validate_bundle(payload)


def test_reserved_handoff_files_preserve_known_content_and_reject_other_files():
    root = tools.WORKSPACE_ROOT
    payload = bundle()
    handoff._write_repository_artifacts(root, payload)
    handoff._write_repository_artifacts(root, payload)
    target = root / 'artifacts' / handoff.REVIEW_REPOSITORY_BUNDLE
    assert target.read_bytes() == b'changes'
    target.write_bytes(b'unrelated')
    with pytest.raises(ValueError, match='unrecognized'):
        handoff._write_repository_artifacts(root, payload)
    assert target.read_bytes() == b'unrelated'
    target.unlink()
    target.symlink_to(root / 'missing')
    with pytest.raises(ValueError, match='symlinks'):
        handoff._write_repository_artifacts(root, payload)


def test_existing_different_received_handoff_is_preserved():
    payload = bundle()
    path = Path(handoff.receive_repository(payload))
    path.write_bytes(b'local')
    with pytest.raises(ValueError, match='checksum'):
        handoff.receive_repository(payload)
    assert path.read_bytes() == b'local'


def test_capture_bounds_discovery_and_skips_wrong_revisions():
    root = tools.WORKSPACE_ROOT
    for index in range(18):
        (root / str(index) / '.git').mkdir(parents=True)
    (root / 'nested/inner/deep/deeper/.git').mkdir(parents=True)
    assert not handoff.capture_repository_artifacts('missing')
    error = subprocess.CalledProcessError(1, 'git')
    with patch.object(handoff.subprocess, 'check_output', side_effect=[error] + [b'b' * 40] * 15) as git:
        assert not handoff.capture_repository_artifacts('a' * 40)
    assert git.call_count == 16
    nested = root / 'nested'
    assert nested / 'inner/deep/deeper' not in list(handoff._workspace_repositories(root))
    assert list(handoff._workspace_repositories(nested)) == [nested / 'inner/deep/deeper']


@pytest.mark.parametrize('path', [None, '', 'x' * 301])
def test_export_requires_bounded_directory_name(path):
    with pytest.raises(ValueError, match='path is required'):
        handoff.export_repository(path)


def test_unrelated_or_published_remote_refs_do_not_become_bundle_prerequisites(tmp_path):
    def git(directory, *args, timeout=None):
        if 'for-each-ref' in args:
            return 'bad\npublished'
        if 'bad' in args:
            raise ValueError('unrelated histories')
        if 'published' in args:
            return 'a' * 40
        assert timeout == handoff.RUNTIME['timeouts']['file_action_seconds']
        assert args[0:2] == ('bundle', 'create')
        assert args[-1] == 'HEAD'
        Path(args[2]).write_bytes(b'bundle')
    with patch.object(handoff, '_run_git', side_effect=git):
        assert handoff._create_bundle(tmp_path, 'a' * 40, 99) == (b'bundle', None)
    with pytest.raises(handoff.ArtifactError, match='Git failed during repository export'):
        handoff._run_git(tmp_path, 'rev-parse', 'HEAD')


@pytest.mark.parametrize(('metadata', 'reason'), [
    ('[]', 'object'), (json.dumps({'revision': 'a' * 40}), 'checksum'),
])
def test_invalid_export_metadata_cannot_be_used_for_delegation(metadata, reason):
    from popot_agents.artifacts import collect_artifacts
    root = tools.WORKSPACE_ROOT
    payload = bundle()
    handoff._write_repository_artifacts(root, payload)
    (root / 'artifacts' / handoff.REVIEW_REPOSITORY_JSON).write_text(metadata)
    with pytest.raises(ValueError, match=reason):
        handoff.bundle_from_artifacts(collect_artifacts(root), payload['revision'])


@pytest.mark.parametrize('artifacts', [[], [{'name': handoff.REVIEW_REPOSITORY_JSON}]])
def test_incomplete_artifact_pair_cannot_supply_repository(artifacts):
    assert handoff.bundle_from_artifacts(artifacts, 'a' * 40) is None


def test_export_rejects_bundle_over_the_encoded_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, 'WORKSPACE_ROOT', tmp_path)
    monkeypatch.setattr(handoff, '_bundle_limit', lambda: 5)
    with patch.object(handoff, '_run_git', side_effect=['a' * 40, '']), \
         patch.object(handoff, '_create_bundle', return_value=(b'abc123', None)):
        with pytest.raises(handoff.ArtifactError) as failure:
            handoff.export_repository('.')
        assert failure.value.code == 'repository_bundle_limit'
