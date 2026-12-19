"""The Kubernetes AX adapter reads the pool, pod, worker and actor snapshots."""

import json
import subprocess
import tempfile
import unittest
from unittest import mock
from threading import Event, Thread
from time import monotonic

from ax_local.api.worker_pool import KubernetesWorkerPool, WorkerPoolController
from ax_local.tests.test_worker_queue import wait_for


NAMESPACE = 'ate-demo-counter'


def completed(command, payload):
    return subprocess.CompletedProcess(command, 0, json.dumps(payload))


class KubernetesWorkerPoolTests(unittest.TestCase):
    def test_other_controller_cannot_shrink_while_first_worker_is_starting(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.dict('os.environ', {'AX_WORKER_LEASE_DIR': root}):
            client, _ = self.backend()
            peer, _ = self.backend()
            snapshot = {'ready': 0, 'desired': 1, 'busy': set(), 'resource_version': '10'}
            client.inspect = lambda: snapshot.copy()
            pool = WorkerPoolController(client, warm_workers=0, max_workers=16, idle_seconds=60, poll_seconds=.01)
            pool.start()
            try:
                done = Event()
                thread = Thread(target=lambda: (pool.acquire('cold', deadline=monotonic() + 5), done.set()))
                thread.start()
                wait_for(lambda: pool.status()['pending'] == 1)
                with mock.patch('subprocess.run') as run:
                    peer.scale(0, snapshot, idle_seconds=60)
                    run.assert_not_called()
                    snapshot['ready'] = 1
                    self.assertTrue(done.wait(2))
                    peer.scale(0, snapshot, idle_seconds=60)
                    run.assert_not_called()
                    pool.release('cold')
                    peer.scale(0, snapshot, idle_seconds=60)
                    run.assert_not_called()
                    peer.scale(0, snapshot, idle_seconds=0)
                    run.assert_called_once()
                    pool.acquire('last', deadline=monotonic() + 2)
                    pool.close()
                    peer.scale(0, snapshot, idle_seconds=0)
                    self.assertEqual(run.call_count, 2)
                thread.join(2)
            finally:
                pool.close()

    def backend(self, *, pod_ready=True, worker_ip='10.0.0.1', runtime=True,
                actor_pool='counter', actor_namespace=NAMESPACE):
        self.calls = []

        def run(command, **kw):
            self.calls.append((command, kw))
            self.assertEqual(kw['timeout'], 20)
            if 'workerpool' in command:
                return completed(command, {'metadata': {'resourceVersion': '42'},
                                           'spec': {'replicas': 3}})
            if 'pods' in command:
                return completed(command, {'items': [
                    {'metadata': {'name': 'popot-workers-0', 'uid': 'u0'},
                     'status': {'podIP': '10.0.0.1', 'conditions': [
                         {'type': 'Ready', 'status': 'True' if pod_ready else 'False'}]}}]})
            if '-A' in command:
                return completed(command, {'actors': [
                    {'metadata': {'name': 'actor-1'},
                     'status': {'workerAssignment': {'workerNamespace': actor_namespace,
                                                     'workerPool': actor_pool}}}]})
            return completed(command, {'workers': [
                {'workerPodUid': 'u0', 'workerPod': 'popot-workers-0',
                 'workerNamespace': NAMESPACE, 'workerPool': 'counter',
                 'status': {'ips': [worker_ip], 'state': 'WORKER_STATE_ACTIVE', 'sandboxClasses': [
                     {'sandboxClass': 'gvisor', 'defaultRuntime': {'version': {}}}] if runtime else []}}]})

        return KubernetesWorkerPool('kind-popot-ax', NAMESPACE, 'counter',
                                    '/tmp/kubeconfig'), run

    def test_startup_recovers_only_orphans_with_a_local_lease(self):
        old = 'popot-chat-' + 'a' * 16
        foreign = 'popot-chat-' + 'b' * 16
        active = 'popot-chat-' + 'c' * 16
        with tempfile.TemporaryDirectory() as root, mock.patch.dict('os.environ', {'AX_WORKER_LEASE_DIR': root}):
            backend, _ = self.backend()
            backend.ownership.claim(old)
            backend.ownership.release(old, confirmed=False)
            backend.ownership.claim(active)
            try:
                with mock.patch('subprocess.run', side_effect=[
                    subprocess.CompletedProcess([], 0, 'State: Running', ''),
                    subprocess.CompletedProcess([], 0, '', ''),
                ]) as run:
                    backend.recover_workers()
                self.assertEqual([call.args[0][3:] for call in run.call_args_list],
                                 [['describe', 'task', old], ['suspend', 'task', old]])
                self.assertTrue((backend.ownership.directory / old).exists())
                self.assertFalse((backend.ownership.directory / foreign).exists())
                with mock.patch('subprocess.run', return_value=subprocess.CompletedProcess(
                        [], 0, 'State: Suspended', '')) as run:
                    backend.recover_workers()
                self.assertEqual(run.call_args.args[0][3:], ['describe', 'task', old])
            finally:
                backend.ownership.release(active)

    def test_active_registration_without_sandbox_runtime_cannot_admit_tasks(self):
        backend, run = self.backend(runtime=False)
        with mock.patch('subprocess.run', side_effect=run):
            self.assertEqual(backend.inspect()['ready'], 0)

    def test_inspect_counts_ready_registered_workers_and_busy_actors(self):
        backend, run = self.backend()
        with mock.patch('subprocess.run', side_effect=run):
            snapshot = backend.inspect()
        self.assertEqual(snapshot, {'desired': 3, 'ready': 1, 'busy': {'actor-1'},
                                    'resource_version': '42'})
        names = [command[0] for command, _ in self.calls]
        self.assertEqual(names, ['kubectl', 'kubectl', 'kubectl-ate', 'kubectl-ate'])
        self.assertTrue(all('--kubeconfig=/tmp/kubeconfig' in command for command, _ in self.calls))
        self.assertIn('-A', self.calls[-1][0])

    def test_inspect_ignores_actors_assigned_to_another_pool(self):
        backend, run = self.backend(actor_pool='other')
        with mock.patch('subprocess.run', side_effect=run):
            self.assertEqual(backend.inspect()['busy'], set())

    def test_inspect_ignores_unready_pods_and_workers_with_another_ip(self):
        backend, run = self.backend(pod_ready=False)
        with mock.patch('subprocess.run', side_effect=run):
            self.assertEqual(backend.inspect()['ready'], 0)
        backend, run = self.backend(worker_ip='10.0.0.9')
        with mock.patch('subprocess.run', side_effect=run):
            self.assertEqual(backend.inspect()['ready'], 0)

    def test_scale_patches_replicas_and_guards_the_resource_version(self):
        backend, run = self.backend()
        with mock.patch('subprocess.run', side_effect=run):
            backend.scale(5, {'resource_version': '42'})
        command, kw = self.calls[-1]
        self.assertEqual(command[:3], ['kubectl', '--kubeconfig=/tmp/kubeconfig', '--context=kind-popot-ax'])
        self.assertIn('patch', command)
        self.assertEqual(json.loads(command[command.index('-p') + 1]),
                         {'metadata': {'resourceVersion': '42'}, 'spec': {'replicas': 5}})
        self.assertEqual(kw['timeout'], 20)


def test_fresh_cluster_does_not_adopt_untracked_tasks(tmp_path, monkeypatch):
    monkeypatch.setenv('AX_WORKER_LEASE_DIR', str(tmp_path))
    backend = KubernetesWorkerPool('kind-fixture', NAMESPACE, 'counter', '/tmp/config')
    with mock.patch('subprocess.run') as cli:
        backend.recover_workers()
    cli.assert_not_called()


def test_waiting_worker_retries_a_peer_demand_lock(tmp_path, monkeypatch):
    import fcntl

    monkeypatch.setenv('AX_WORKER_LEASE_DIR', str(tmp_path))
    backend = KubernetesWorkerPool('kind-fixture', NAMESPACE, 'counter', '/tmp/config')
    controller = WorkerPoolController(backend, warm_workers=0, max_workers=1, idle_seconds=60)
    with backend.demand_lock(fcntl.LOCK_EX) as peer:
        def wait(_):
            fcntl.flock(peer, fcntl.LOCK_UN)
            controller.ready = 1

        # On the next poll after acquiring the lock, the pool sees current capacity.
        with mock.patch.object(controller.condition, 'wait', side_effect=wait) as poll:
            controller.acquire('child', deadline=monotonic() + 2)
        assert poll.call_count == 2
        controller.release('child')
    controller.close()


def test_worker_pool_reports_a_lease_recovery_error():
    class Backend:
        ownership = object()

        def inspect(self):
            return {'ready': 0, 'desired': 0, 'busy': set()}

        def recover_workers(self):
            controller.closed = True
            raise OSError('lease directory temporarily unavailable')

    controller = WorkerPoolController(Backend(), warm_workers=0, max_workers=1,
                                      idle_seconds=60, poll_seconds=.001)
    controller._loop()
    assert controller.status()['error'] == 'OSError'
