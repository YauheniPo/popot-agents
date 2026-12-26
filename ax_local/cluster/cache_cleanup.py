"""Weekly local Docker Desktop cache maintenance, independent of AX sessions."""

import argparse
import fcntl
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from ax_local.cluster import registry_cleanup
from ax_local.cluster.deployment_cleanup import IMAGE_LABEL

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / 'ax_local/.local'
LABEL = 'local.popot-agents.cache-cleanup'
DOCKER = registry_cleanup.DOCKER
TEST_IMAGE = re.compile(
    r'(?:popot-[a-z0-9._-]+|localhost:5001/popot-agent-ax):'
    r'(?:verify|verification|verified|check|test)(?:-[a-zA-Z0-9._-]+)?'
)


def clean_files(local):
    cache = local.resolve() / 'gvisor'
    if cache.is_symlink() or not cache.is_dir():
        return
    with (cache / 'install.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # The runtime installer owns the partial archive.
        cutoff = time.time() - 7 * 86400
        for path in cache.glob('*/gvisor.tar.zstd.partial'):
            if path.resolve() == path and path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()


def prune_test_images():
    ids = subprocess.check_output(
        [*DOCKER, 'image', 'ls', '-q', '--no-trunc', '--filter', f'label={IMAGE_LABEL}'],
        text=True, timeout=30,
    ).split()
    if not ids:
        return 0
    images = json.loads(subprocess.check_output(
        [*DOCKER, 'image', 'inspect', *sorted(set(ids))], timeout=60,
    ))
    used = set(subprocess.check_output(
        [*DOCKER, 'ps', '-aq'], text=True, timeout=30,
    ).split())
    if used:
        used = set(subprocess.check_output(
            [*DOCKER, 'container', 'inspect', '--format', '{{.Image}}', *sorted(used)],
            text=True, timeout=60,
        ).split())
    removed = 0
    for image in images:
        tags = image.get('RepoTags') or []
        if image['Id'] in used or len(tags) != 1 or not TEST_IMAGE.fullmatch(tags[0]):
            continue
        if datetime.fromisoformat(image['Created']).timestamp() > time.time() - 7 * 86400:
            continue
        # Never force an in-use image or untag a replacement build by name.
        subprocess.run([*DOCKER, 'image', 'rm', image['Id']], check=True, timeout=60,
                       stdout=subprocess.DEVNULL)
        removed += 1
    return removed


def prune():
    age = ['--force', '--filter', 'until=168h']
    subprocess.run([*DOCKER, 'buildx', 'prune', '--builder', 'desktop-linux', *age],
                   check=True, timeout=1800, stdout=subprocess.DEVNULL)
    subprocess.run([*DOCKER, 'image', 'prune', *age, '--filter', f'label={IMAGE_LABEL}'],
                   check=True, timeout=300, stdout=subprocess.DEVNULL)
    subprocess.run([*DOCKER, 'buildx', 'prune', '--builder', 'desktop-linux', '--force',
                    '--filter', 'until=24h', '--max-used-space', '20gb'],
                   check=True, timeout=1800, stdout=subprocess.DEVNULL)
    return {'test_images_removed': prune_test_images(),
            'worker_manifests_removed': registry_cleanup.rotate(LOCAL)}


def report(local, removed=None):
    # Age alone cannot distinguish a suspended session from an abandoned bundle.
    context = json.loads((ROOT / 'ax_local/config.json').read_text())['context']
    node = context.removeprefix('kind-') + '-control-plane'
    scan = subprocess.run(
        [*DOCKER, 'exec', node, 'find', '/var/lib/ate/actors', '-maxdepth', '4',
         '-type', 'f', '-name', 'rootfs-overlay.json', '-mmin', '+10080', '-printf', '.'],
        check=False, timeout=60, stdout=subprocess.PIPE,
    )
    local.mkdir(parents=True, exist_ok=True)
    (local / 'cache-cleanup.json').write_text(json.dumps({
        **(removed or {}),
        'checked_at': time.time(),
        'free_bytes': shutil.disk_usage(local).free,
        'sandbox_overlays_older_than_7_days': len(scan.stdout) if scan.returncode == 0 else None,
    }) + '\n')


def install():
    docker = shutil.which('docker')
    if sys.platform != 'darwin' or not docker:
        raise SystemExit('Requires macOS and Docker Desktop')
    plist = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
    plist.parent.mkdir(parents=True, exist_ok=True)
    LOCAL.mkdir(parents=True, exist_ok=True)
    domain = f'gui/{os.getuid()}'
    job = {
        'Label': LABEL,
        'WorkingDirectory': str(ROOT),
        'ProgramArguments': [sys.executable, '-m', 'ax_local.cluster.cache_cleanup'],
        'StartCalendarInterval': {'Weekday': 0, 'Hour': 11, 'Minute': 0},
        'EnvironmentVariables': {'PATH': f'{Path(docker).parent}:/usr/bin:/bin:/usr/sbin:/sbin'},
        'StandardErrorPath': str(LOCAL / 'cache-cleanup.err'),
    }
    if plist.exists():
        if plistlib.loads(plist.read_bytes()).get('WorkingDirectory') != str(ROOT):
            raise SystemExit('Existing schedule belongs to another checkout')
        if subprocess.run(['launchctl', 'print', domain + '/' + LABEL], capture_output=True, check=False).returncode == 0:
            subprocess.run(['launchctl', 'bootout', domain, str(plist)], check=True)
    plist.write_bytes(plistlib.dumps(job))
    subprocess.run(['launchctl', 'bootstrap', domain, str(plist)], check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--install', action='store_true', help='Install weekly cleanup for this macOS login')
    if parser.parse_args(argv).install:
        install()
    else:
        LOCAL.mkdir(parents=True, exist_ok=True)
        with (LOCAL / 'cache-cleanup.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            clean_files(LOCAL)
            report(LOCAL, prune())


if __name__ == '__main__':
    main()
