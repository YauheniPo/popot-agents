"""Rotate old, untagged AX worker manifests in the local kind registry."""

import json
import os
import re
import subprocess
import time
from http.client import HTTPConnection

REPO = 'popot-agent-ax'
REGISTRY = 'kind-registry'
STORAGE = '/var/lib/registry/docker/registry/v2/repositories'
DOCKER = ['docker', '--context', 'desktop-linux']
ACCEPT = ', '.join((
    'application/vnd.oci.image.index.v1+json',
    'application/vnd.oci.image.manifest.v1+json',
    'application/vnd.docker.distribution.manifest.list.v2+json',
    'application/vnd.docker.distribution.manifest.v2+json',
))
_MANIFESTS = 'manifests/'
_PATH = re.compile(r'(?:tags/list|manifests/[A-Za-z0-9_.:-]{1,200})')


def _docker(*args):
    return subprocess.check_output([*DOCKER, *args], text=True, timeout=300).strip()


def _request(method, path, port=5001):
    if not _PATH.fullmatch(path):
        raise ValueError(f'Invalid registry path: {path}')
    conn = HTTPConnection('127.0.0.1', port, timeout=15)
    try:
        conn.request(method, f'/v2/{REPO}/{path}', headers={'Accept': ACCEPT})  # NOSONAR (S7044)
        response = conn.getresponse()
        if response.status != (202 if method == 'DELETE' else 200) or response.getheader('Link'):
            raise RuntimeError(f'Unexpected registry response for {method} {path}: {response.status}')
        if method == 'GET':
            return response.getheader('Docker-Content-Digest'), json.load(response)
    finally:
        conn.close()


def _tags(port=5001):
    _, data = _request('GET', 'tags/list', port)
    return {tag: _request('GET', _MANIFESTS + tag, port)[0] for tag in data['tags']}


def _candidates(revisions, old, protected):
    # OCI indexes reference platform images and attestations without their own tags.
    keep = set()
    pending = (revisions - old) | protected
    while pending:
        digest = pending.pop()
        if digest in keep:
            continue
        if digest not in revisions:
            raise ValueError('Missing worker manifest in local registry')
        actual, manifest = _request('GET', _MANIFESTS + digest)
        if actual != digest or manifest.get('schemaVersion') != 2:
            raise ValueError('Unexpected worker manifest in local registry')
        keep.add(digest)
        pending.update(item['digest'] for item in manifest.get('manifests', []))
    return sorted(old - keep)


def _revisions(*filters, container=REGISTRY):
    path = f'{STORAGE}/{REPO}/_manifests/revisions/sha256'
    files = _docker('exec', container, 'find', path, '-name', 'link', *filters)
    return {'sha256:' + line.split('/')[-2] for line in files.splitlines()
            if re.fullmatch(path + r'/[0-9a-f]{64}/link', line)}


def _uploads(container=REGISTRY):
    return bool(_docker('exec', container, 'find', STORAGE, '-path', '*/_uploads/*', '-print', '-quit'))


def _wait_for_tags(port, expected):
    for _ in range(30):
        try:
            if _tags(port) != expected:
                raise RuntimeError('Registry tags changed during maintenance')
            return
        except ConnectionError:
            time.sleep(1)
    raise RuntimeError('Local registry did not respond')


def _collect(container, image, candidates, tags, revisions):
    # Distribution requires exclusive storage access during mark and sweep.
    _docker('stop', container)
    try:
        # Keep the regular push endpoint offline until both phases have finished.
        private = _docker('run', '-d', '--rm', '--pull', 'never', '--volumes-from', container,
                          '-p', '127.0.0.1::5000', image)
        try:
            port = int(_docker('port', private, '5000/tcp').rsplit(':', 1)[1])
            _wait_for_tags(port, tags)
            if _uploads(private) or _revisions(container=private) != revisions:
                return 0
            for digest in candidates:
                _request('DELETE', _MANIFESTS + digest, port)
            _wait_for_tags(port, tags)
        finally:
            _docker('stop', private)
        _docker('run', '--rm', '--pull', 'never', '--network', 'none', '--volumes-from', container,
                '--env', 'REGISTRY_LOG_LEVEL=error',
                image, 'garbage-collect', '--quiet', '/etc/distribution/config.yml')
    finally:
        _docker('start', container)
    _wait_for_tags(5001, tags)
    return len(candidates)


def rotate(local):
    pin = local / 'ax04/worker-image'
    if not pin.is_file():
        return 0
    info = json.loads(_docker('container', 'inspect', REGISTRY))[0]
    if not info['State']['Running'] or info['Config']['Image'] != 'registry:3':
        return 0
    if '127.0.0.1:5001' not in _docker('port', REGISTRY, '5000/tcp').splitlines():
        return 0
    old = _revisions('-mtime', '+6')
    if not old or _uploads():
        return 0
    env = dict(os.environ, KUBECONFIG=str(local / 'ax04/kubeconfig'))
    tasks = subprocess.check_output([local / 'ax04/bin/ax', 'get', 'tasks'], text=True, env=env, timeout=30)
    if len(tasks.strip().splitlines()) != 1 or not tasks.strip().startswith('NAME'):
        return 0
    tags = _tags()
    if not tags.get('ax04') or pin.read_text().strip() != f'localhost:5001/{REPO}@{tags["ax04"]}':
        return 0
    revisions = _revisions()
    candidates = _candidates(revisions, old, set(tags.values()))
    if not candidates or _uploads() or _tags() != tags:
        return 0
    return _collect(info['Id'], info['Image'], candidates, tags, revisions)
