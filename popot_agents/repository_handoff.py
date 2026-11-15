"""Bounded Git bundles transported as bytes, outside model-generated text."""
import base64
import hashlib
import re
import subprocess
import tempfile
from pathlib import Path

from popot_agents import tools
from popot_agents.runtime_config import RUNTIME


def validate_bundle(payload):
    limit = min(RUNTIME['limits']['artifact_bytes'], RUNTIME['limits']['tool_output_chars'])
    if (not isinstance(payload, dict) or set(payload) != {'revision', 'sha256', 'content'}
            or not isinstance(payload['revision'], str) or not re.fullmatch('[a-f0-9]{40}', payload['revision'])
            or not isinstance(payload['sha256'], str) or not re.fullmatch('[a-f0-9]{64}', payload['sha256'])
            or not isinstance(payload['content'], str) or len(payload['content']) > 4 * ((limit + 2) // 3)):
        raise ValueError('Invalid repository bundle or bundle size; use an accessible repository/ref for large histories')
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

    def git(*args):
        try:
            return subprocess.check_output(['git', *args], cwd=directory, timeout=10,
                                           stderr=subprocess.PIPE, env=tools.safe_tool_env()).decode().strip()
        except subprocess.CalledProcessError as exc:
            raise ValueError('Repository handoff git operation failed: ' + exc.stderr.decode(errors='replace')[:500]) from None

    actual = git('rev-parse', 'HEAD')
    if revision is not None and actual != revision:
        raise ValueError('Repository revision differs from assigned revision')
    if git('status', '--porcelain', '--untracked-files=no'):
        raise ValueError('Commit tracked changes before handing off the repository')
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / 'review.bundle'
        git('bundle', 'create', str(bundle), 'HEAD')
        limit = min(RUNTIME['limits']['artifact_bytes'], RUNTIME['limits']['tool_output_chars'])
        with bundle.open('rb') as source:
            data = source.read(limit + 1)
    payload = {'revision': actual, 'sha256': hashlib.sha256(data).hexdigest(),
               'content': base64.b64encode(data).decode()}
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
