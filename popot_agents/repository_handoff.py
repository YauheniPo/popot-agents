"""Bounded Git bundles transported as bytes, outside model-generated text."""
import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from popot_agents import tools
from popot_agents.artifacts import ArtifactError
from popot_agents.runtime_config import RUNTIME


def _bundle_limit():
    # Leave room for the assignment and scope in the existing A2A request limit.
    return max(0, min(RUNTIME['limits']['artifact_bytes'],
               (RUNTIME['limits']['request_bytes'] - 2 * RUNTIME['limits']['message_chars'] - 16384) * 3 // 4))


def validate_bundle(payload):
    limit = _bundle_limit()
    if (not isinstance(payload, dict) or not {'revision', 'sha256', 'content'} <= set(payload)
            or set(payload) - {'revision', 'sha256', 'content', 'base_revision'}
            or not isinstance(payload['revision'], str) or not re.fullmatch('[a-f0-9]{40}', payload['revision'])
            or not isinstance(payload['sha256'], str) or not re.fullmatch('[a-f0-9]{64}', payload['sha256'])
            or not isinstance(payload['content'], str) or len(payload['content']) > 4 * ((limit + 2) // 3)):
        raise ValueError('Invalid repository bundle or bundle size; use an accessible repository/ref for large histories')
    if 'base_revision' in payload and (not isinstance(payload['base_revision'], str)
            or not re.fullmatch('[a-f0-9]{40}', payload['base_revision'])
            or payload['base_revision'] == payload['revision']):
        raise ValueError('Invalid repository bundle base revision')
    data = base64.b64decode(payload['content'], validate=True)
    if len(data) > limit or hashlib.sha256(data).hexdigest() != payload['sha256']:
        raise ValueError('Repository bundle checksum or size mismatch')
    return data


def export_repository(path, revision=None):
    root = tools.WORKSPACE_ROOT.resolve()
    if not isinstance(path, str) or not path or len(path) > 300:
        raise ValueError('Repository path is required')
    directory = (root / path).resolve()
    if not directory.is_relative_to(root):
        raise ValueError('Repository path is outside workspace')

    def git(*args, timeout=10):
        try:
            return subprocess.check_output(['git', *args], cwd=directory, timeout=timeout,
                                           stderr=subprocess.PIPE, env=tools.safe_tool_env()).decode().strip()
        except subprocess.CalledProcessError:
            raise ArtifactError('repository_git_failed') from None

    actual = git('rev-parse', 'HEAD')
    if revision is not None and actual != revision:
        raise ArtifactError('repository_revision')
    if git('status', '--porcelain', '--untracked-files=no'):
        raise ArtifactError('repository_dirty')
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / 'review.bundle'
        limit = _bundle_limit()
        bases = []
        for ref in git('for-each-ref', '--format=%(refname)', 'refs/remotes', tools.CLONE_BASE_REF).splitlines()[:16]:
            try:
                candidate = git('merge-base', 'HEAD', ref)
                if candidate != actual:
                    bases.append((int(git('rev-list', '--count', candidate + '..HEAD')), candidate))
            except ValueError:
                continue
        base = min(bases)[1] if bases else None
        git('bundle', 'create', str(bundle), 'HEAD', *(['^' + base] if base else []),
            timeout=RUNTIME['timeouts']['file_action_seconds'])
        with bundle.open('rb') as source:
            data = source.read(limit + 1)
        if len(data) > limit:
            raise ArtifactError('repository_bundle_limit')
    payload = {'revision': actual, 'sha256': hashlib.sha256(data).hexdigest(),
               'content': base64.b64encode(data).decode()}
    if base:
        payload['base_revision'] = base
    validate_bundle(payload)
    return payload


def capture_repository_artifacts(revision, *, published=False):
    """Export a local implementation for sibling verification without publishing it."""
    if not isinstance(revision, str) or not re.fullmatch('[a-f0-9]{40}', revision):
        return False
    root = tools.WORKSPACE_ROOT.resolve()
    inspected = 0
    for directory, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in {
            '.git', '.handoff', '.tool-results', 'artifacts', 'node_modules', '.venv'}]
        if len(Path(directory).relative_to(root).parts) >= 3:
            dirs[:] = []
        if '.git' not in files and not (Path(directory) / '.git').is_dir():
            continue
        inspected += 1
        if inspected > 16:
            break
        try:
            actual = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=directory,
                timeout=5, stderr=subprocess.DEVNULL, env=tools.safe_tool_env()).decode().strip()
        except subprocess.CalledProcessError:
            continue
        if actual != revision:
            continue
        if published or subprocess.check_output(['git', 'for-each-ref', '--format=%(refname)',
                '--contains=' + actual, 'refs/remotes', tools.CLONE_BASE_REF], cwd=directory, timeout=5,
                stderr=subprocess.DEVNULL, env=tools.safe_tool_env()).strip():
            if subprocess.check_output(['git', 'status', '--porcelain', '--untracked-files=no'],
                    cwd=directory, timeout=5, stderr=subprocess.DEVNULL,
                    env=tools.safe_tool_env()).strip():
                raise ArtifactError('repository_dirty')
            # A verifier can fetch this published revision. Export only local
            # work, rather than packing an unchanged clone's entire history.
            return False
        payload = export_repository(str(Path(directory).relative_to(root)), revision)
        if (root / 'artifacts').is_symlink() or any((root / 'artifacts' / name).is_symlink()
                for name in ('review-repository.bundle', 'review-repository.json')):
            raise ValueError('Repository artifacts must not be symlinks')
        target = tools.workspace_path('artifacts/review-repository.bundle')
        metadata = tools.workspace_path('artifacts/review-repository.json')
        if target.exists() or metadata.exists():
            try:
                previous = json.loads(metadata.read_text())
                if not isinstance(previous, dict) or hashlib.sha256(target.read_bytes()).hexdigest() != previous.get('sha256'):
                    raise ValueError('Repository artifact checksum mismatch')
            except ValueError as exc:
                raise ValueError('Reserved repository artifact names contain unrecognized files') from exc
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.write_bytes(validate_bundle(payload))
        metadata.write_text(json.dumps({k: v for k, v in payload.items() if k != 'content'}))
        return True
    return False


def bundle_from_artifacts(artifacts, revision):
    """Read exact bytes from an exported implementation, never a model's path claim."""
    from popot_agents.artifacts import validate_artifacts
    selected = {a.get('name'): a for a in artifacts if isinstance(a, dict)
                and a.get('name') in {'review-repository.bundle', 'review-repository.json'}}
    if len(selected) != 2:
        return None
    validate_artifacts(list(selected.values()))
    metadata = json.loads(selected['review-repository.json']['content'])
    if not isinstance(metadata, dict):
        raise ValueError('Repository artifact metadata must be an object')
    if metadata.get('revision') != revision:
        return None
    binary = selected['review-repository.bundle']
    if binary.get('encoding') != 'base64' or binary['sha256'] != metadata.get('sha256'):
        raise ValueError('Repository artifact checksum or encoding mismatch')
    payload = {**metadata, 'content': binary['content']}
    validate_bundle(payload)
    return payload


def receive_repository(payload):
    data = validate_bundle(payload)
    path = tools.workspace_path('.handoff/' + payload['sha256'] + '.bundle')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError('Existing repository handoff checksum mismatch')
    else:
        with path.open('xb') as target:
            target.write(data)
    return str(path)
