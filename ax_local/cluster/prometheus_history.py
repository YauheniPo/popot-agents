"""Mirror sealed Prometheus blocks outside the disposable kind cluster."""

from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tarfile

ARCHIVE = Path(__file__).resolve().parents[1] / '.local/prometheus-history'
BLOCK = re.compile(r'[0-9A-HJKMNP-TV-Z]{26}')


@contextmanager
def _locked(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _verify(path, block, data):
    size = data['size']
    with tarfile.open(path, 'r:') as archive:
        files = set()
        for item in archive:
            if item.isdir() and item.name in (block, block + '/chunks'):
                continue
            if not item.isfile() or not re.fullmatch(block + r'/(meta\.json|index|tombstones|chunks/\d+)', item.name):
                raise ValueError(f'Unexpected file in Prometheus block {block}')
            files.add(item.name)
            size -= item.size
        if size or block + '/index' not in files or not any('/chunks/' in name for name in files):
            raise ValueError(f'Incomplete Prometheus block {block}')
        meta = json.load(archive.extractfile(block + '/meta.json'))
        if (meta['ulid'], meta['minTime'], meta['maxTime']) != (block, data['start'], data['end']):
            raise ValueError(f'Mismatched Prometheus block {block}')


def _exec(cluster, pod, *command, **kwargs):
    subprocess.run([*cluster.command, '--request-timeout=0', '-n', 'otel-system', 'exec',
                    *(['-i'] if 'stdin' in kwargs else []), pod, '--', *command],
                   check=True, timeout=600, **kwargs)


def _export(cluster, path, block, start, end, size):
    temp = path.with_suffix('.partial')
    try:
        with temp.open('wb') as stream:
            _exec(cluster, 'deployment/prometheus', 'tar', '-C', '/prometheus', '-cf', '-', block, stdout=stream)
        data = {'start': int(start), 'end': int(end), 'size': int(size),
                'bytes': temp.stat().st_size, 'sha256': _digest(temp)}
        _verify(temp, block, data)
        temp.replace(path)
        return data
    finally:
        temp.unlink(missing_ok=True)


def backup(cluster, directory=ARCHIVE):
    """Commit a complete generation before pruning superseded block files."""
    with _locked(directory):
        volumes = cluster.get('deployment', 'prometheus')['spec']['template']['spec']['volumes']
        if not any(v.get('persistentVolumeClaim', {}).get('claimName') == 'prometheus-resource-data'
                   for v in volumes if v['name'] == 'storage'):
            return 0  # A fresh cluster has not yet restored the archive.
        listing = cluster.run('-n', 'otel-system', 'exec', 'deployment/prometheus', '--',
                              'promtool', 'tsdb', 'list', '/prometheus')
        manifest = directory / 'blocks.json'
        previous = json.loads(manifest.read_text()) if manifest.exists() else {}
        blocks = {}
        for row in listing.splitlines()[1:]:
            block, start, end, *_, size = row.split()
            if not BLOCK.fullmatch(block):
                raise ValueError('Unexpected Prometheus block identifier')
            path = directory / (block + '.tar')
            if block in previous and path.is_file() and path.stat().st_size == previous[block]['bytes']:
                blocks[block] = previous[block]
                continue
            blocks[block] = _export(cluster, path, block, start, end, size)
        if not blocks:
            return 0
        if previous and max(b['end'] for b in blocks.values()) < max(b['end'] for b in previous.values()):
            raise RuntimeError('Refusing to replace Prometheus history with an older snapshot')
        temp = directory / 'blocks.partial'
        temp.write_text(json.dumps(blocks, sort_keys=True))
        temp.replace(manifest)
        for expired in previous.keys() - blocks.keys():
            if BLOCK.fullmatch(expired):
                (directory / (expired + '.tar')).unlink(missing_ok=True)
        return len(blocks)


def restore(cluster, pod, created, directory=ARCHIVE):
    """Seed a new PVC before copying the new instance's head and WAL."""
    with _locked(directory):
        manifest = directory / 'blocks.json'
        if not manifest.exists():
            return 0
        cutoff = int(datetime.fromisoformat(created).timestamp() * 1000)
        blocks = json.loads(manifest.read_text())
        for block, data in blocks.items():
            if not BLOCK.fullmatch(block) or data['end'] > cutoff:
                raise ValueError('Invalid or overlapping Prometheus history')
            path = directory / (block + '.tar')
            if _digest(path) != data['sha256']:
                raise ValueError(f'Corrupt Prometheus archive {block}')
            _verify(path, block, data)
            with path.open('rb') as stream:
                _exec(cluster, pod, 'tar', '-C', '/data', '-xf', '-', stdin=stream)
        return len(blocks)


if __name__ == '__main__':
    from ax_local.cluster.resource_monitoring import Cluster
    print(f'Archived {backup(Cluster())} Prometheus blocks')
