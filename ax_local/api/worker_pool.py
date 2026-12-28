"""Scale the local AX WorkerPool as active tasks need registered workers."""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import threading
import time

from ax_local.config import AX_CONFIG
from .worker_ownership import WorkerOwnership


def memory_worker_limit():
    """Docker Desktop exposes the Linux VM's available memory to the API."""
    for line in Path('/proc/meminfo').read_text().splitlines():
        if line.startswith('MemAvailable:'):
            available_kib = int(line.split(':')[1].split('kB')[0])
            if available_kib > 6 * 1024**2:
                return 4
            if available_kib >= 3 * 1024**2:
                return 2
            return int(available_kib >= 1536 * 1024)
    raise ValueError('Missing MemAvailable in /proc/meminfo')


class KubernetesWorkerPool:
    def __init__(self, context, namespace, name, kubeconfig, cli='kubectl-ate'):
        self.namespace, self.name = namespace, name
        self.flags = [f'--kubeconfig={kubeconfig}', f'--context={context}']
        self.cli = cli
        self.ownership = WorkerOwnership.local(context, namespace)
        self.ax = ['ax', f'--context={context}', f"--atespace={AX_CONFIG['atespace']}"]
        self.kubeconfig = kubeconfig

    def recover_workers(self):
        def run(*args, timeout):
            return subprocess.run([*self.ax, *args], capture_output=True, text=True,
                                  timeout=timeout, env={**os.environ, 'KUBECONFIG': str(self.kubeconfig)})
        self.ownership.reconcile(run)

    def _read(self, command):
        result = subprocess.run(command, text=True, capture_output=True, check=True, timeout=20)
        return json.loads(result.stdout)

    def inspect(self):
        kube = ['kubectl', *self.flags, '--request-timeout=15s', '-n', self.namespace]
        pool = self._read([*kube, 'get', 'workerpool', self.name, '-o', 'json'])
        pods = self._read([*kube, 'get', 'pods', '-l', f'ate.dev/worker-pool={self.name}', '-o', 'json'])['items']
        cli = [self.cli, *self.flags]
        workers = self._read([*cli, 'get', 'workers', '-n', self.namespace, '-o', 'json']).get('workers', [])
        actors = self._read([*cli, 'get', 'actors', '-A', '-o', 'json']).get('actors', [])
        ready = set()
        for pod in pods:
            meta, state = pod['metadata'], pod.get('status', {})
            if meta.get('deletionTimestamp') or not any(c.get('type') == 'Ready' and c.get('status') == 'True'
                    for c in state.get('conditions', [])):
                continue
            matches = [w for w in workers if w.get('workerPodUid') == meta['uid']
                       and w.get('workerPod') == meta['name']
                       and w.get('workerNamespace') == self.namespace
                       and w.get('workerPool') == self.name
                       and state.get('podIP') in w.get('status', {}).get('ips', [])
                       and w.get('status', {}).get('state') == 'WORKER_STATE_ACTIVE'
                       and any(c.get('sandboxClass') == 'gvisor' and c.get('defaultRuntime')
                               for c in w['status'].get('sandboxClasses', []))]
            if len(matches) == 1:
                ready.add(meta['name'])
        busy = set()
        for actor in actors:
            assignment = actor.get('status', {}).get('workerAssignment') or {}
            if assignment.get('workerNamespace') == self.namespace and assignment.get('workerPool') == self.name:
                busy.add(actor['metadata']['name'])
        return {'desired': pool['spec']['replicas'], 'ready': len(ready), 'busy': busy,
                'resource_version': pool['metadata']['resourceVersion']}

    def demand_lock(self, operation):
        directory = self.ownership.directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = (directory / f'{self.name}.demand').open('a')
        try:
            fcntl.flock(handle, operation | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise
        return handle

    def scale(self, count, snapshot, *, idle_seconds=0):
        if count < snapshot.get('desired', count):
            # The API and eval processes share this pool. A request may be waiting
            # for its first registered pod and have no visible actor assignment yet.
            try:
                guard = self.demand_lock(fcntl.LOCK_EX)
            except BlockingIOError:
                return
            with guard:
                if not idle_seconds or time.time() - os.fstat(guard.fileno()).st_mtime >= idle_seconds:
                    self._patch_replicas(count, snapshot)
        else:
            self._patch_replicas(count, snapshot)

    def _patch_replicas(self, count, snapshot):
        patch = {'metadata': {'resourceVersion': snapshot['resource_version']},
                 'spec': {'replicas': count}}
        subprocess.run(['kubectl', *self.flags, '--request-timeout=15s', '-n', self.namespace,
                        'patch', 'workerpool', self.name, '--type=merge', '-p', json.dumps(patch)],
                       text=True, capture_output=True, check=True, timeout=20)


class WorkerPoolController:
    def __init__(self, backend, *, warm_workers, max_workers, idle_seconds,
                 poll_seconds=1, clock=time.monotonic, capacity_limit=None):
        self.backend = backend
        self.capacity_limit = capacity_limit
        self.warm_workers, self.max_workers = warm_workers, max_workers
        self.idle_seconds, self.poll_seconds, self.clock = idle_seconds, poll_seconds, clock
        self.condition = threading.Condition()
        self.pending = {}
        self.admitted = set()
        self.ready = 0
        self.capacity = 0
        self.last_demand = clock()
        self.closed = False
        self.thread = None
        self.error = None
        self.ownership = getattr(backend, 'ownership', None)
        self._demand = None

    def start(self):
        self.thread = threading.Thread(target=self._loop, name='ax-worker-pool', daemon=True)
        self.thread.start()

    def _loop(self):
        next_recovery = 0
        while True:
            with self.condition:
                if self.closed:
                    return
                try:
                    self._update_capacity()
                    self.error = None
                except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                    self.ready = 0
                    self.capacity = 0
                    self.error = type(exc).__name__
                self.condition.notify_all()
                self.condition.wait(self.poll_seconds)
            if self.ownership is not None and not self.closed and self.clock() >= next_recovery:
                try:
                    self.backend.recover_workers()
                except (OSError, subprocess.SubprocessError) as exc:
                    self.error = type(exc).__name__
                next_recovery = self.clock() + self.idle_seconds

    def _update_capacity(self):
        snapshot = self.backend.inspect()
        if snapshot['busy'] or self.pending or self.admitted:
            self.last_demand = self.clock()
        external = snapshot['busy'] - self.admitted
        limit = self.max_workers
        if self.capacity_limit is not None:
            limit = min(limit, self.capacity_limit())
        self.capacity = max(0, limit - len(external))
        self.ready = max(0, min(snapshot['ready'], limit) - len(external))
        target = min(limit, max(self.warm_workers,
                     len(self.pending) + len(self.admitted) + len(external)))
        if target > snapshot['desired']:
            self.backend.scale(target, snapshot)
        elif not self.pending and not self.admitted and not snapshot['busy'] \
                and self.clock() - self.last_demand >= self.idle_seconds \
                and snapshot['desired'] > self.warm_workers:
            self.backend.scale(self.warm_workers, snapshot, idle_seconds=self.idle_seconds)

    def has_spare_capacity(self, slots=1):
        """A probe may trigger scale-up, but must not wait behind other work."""
        with self.condition:
            return not self.closed and not self.pending and len(self.admitted) + slots <= self.capacity

    def acquire(self, name, *, deadline, cancel_event=None):
        with self.condition:
            if name in self.admitted:
                return
            if name in self.pending:
                raise RuntimeError('duplicate AX worker demand')
            ticket = object()
            self.pending[name] = ticket
            self.last_demand = self.clock()
            self.condition.notify_all()
            try:
                self._await_capacity(name, ticket, deadline, cancel_event)
            finally:
                if self.pending.get(name) is ticket:
                    self.pending.pop(name)
                    self._release_idle_demand()
                    self.condition.notify_all()

    def _await_capacity(self, name, ticket, deadline, cancel_event):
        while True:
            if self.closed:
                raise RuntimeError('AX worker pool is shutting down')
            if cancel_event is not None and cancel_event.is_set():
                raise TimeoutError('AX worker startup canceled')
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise TimeoutError('AX worker pool readiness deadline exceeded')
            if not self._lock_demand():
                self.condition.wait(min(remaining, .1))
                continue
            if next(iter(self.pending.values())) is ticket and len(self.admitted) < self.ready:
                self.admitted.add(name)
                self.pending.pop(name)
                self.condition.notify_all()
                return
            self.condition.wait(min(remaining, .1))

    def _lock_demand(self):
        if self.ownership is not None and self._demand is None:
            try:
                self._demand = self.backend.demand_lock(fcntl.LOCK_SH)
                self.ready = 0  # A peer could have shrunk the pool since our last inspection.
                self.condition.notify_all()
            except BlockingIOError:
                return False
        return True

    def _release_idle_demand(self):
        if self._demand is not None and (self.closed or not (self.pending or self.admitted)):
            with self._demand as guard:
                self._demand = None
                os.utime(guard.fileno())

    def release(self, name):
        with self.condition:
            if name in self.admitted:
                self.admitted.remove(name)
                self._release_idle_demand()
                self.ready = 0  # Wait for registry to confirm the old assignment is gone.
                self.last_demand = self.clock()
                self.condition.notify_all()

    def status(self):
        with self.condition:
            return {'active': len(self.admitted), 'pending': len(self.pending),
                    'ready': self.ready, 'error': self.error}

    def close(self):
        with self.condition:
            self.closed = True
            self._release_idle_demand()
            self.condition.notify_all()
        if self.thread:
            self.thread.join(25)
