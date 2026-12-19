"""Check the upstream WorkerPool without replacing pods or changing replicas."""

import subprocess
import sys
import time
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ax_local.api.worker_pool import KubernetesWorkerPool
from ax_local.config import AX_CONFIG


def ensure_workers(backend, timeout_seconds):
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            snapshot = backend.inspect()
            if snapshot['ready'] == snapshot['desired']:
                return
            reason = f"{snapshot['ready']}/{snapshot['desired']} workers registered"
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            reason = type(exc).__name__
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"AX WorkerPool unavailable: {reason}")
        time.sleep(min(2, remaining))


if __name__ == "__main__":
    local = Path(__file__).resolve().parents[1] / '.local/ax04'
    pool = KubernetesWorkerPool(AX_CONFIG['context'], AX_CONFIG['worker_namespace'],
                                AX_CONFIG['worker_pool_name'], local / 'kubeconfig',
                                cli=str(local / 'bin/kubectl-ate'))
    ensure_workers(pool, AX_CONFIG['startup_timeout_seconds'])
