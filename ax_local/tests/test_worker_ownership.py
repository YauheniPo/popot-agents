"""An exited process's AX assignments must release capacity without losing its workspace."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ax_local.api.worker_ownership import WorkerOwnership


class WorkerOwnershipTests(unittest.TestCase):
    def test_dead_owner_is_parked_live_owner_and_foreign_tasks_are_untouched(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            dead = 'popot-chat-' + 'a' * 16
            live = 'popot-chat-' + 'b' * 16
            owner = WorkerOwnership(directory)
            owner.claim(live)
            self.addCleanup(owner.release, live)
            code = ('from pathlib import Path\nfrom ax_local.api.worker_ownership import WorkerOwnership\n'
                    'import os, sys\nowner=WorkerOwnership(Path(sys.argv[1]))\n'
                    'owner.claim(sys.argv[2])\nos._exit(1)')
            self.assertEqual(subprocess.run([sys.executable, '-c', code, root, dead]).returncode, 1)
            self.assertTrue((directory / dead).exists())
            recovery = WorkerOwnership(directory)
            with self.assertRaises(BlockingIOError):
                recovery.claim(live)
            run = Mock(side_effect=[subprocess.CompletedProcess([], 0, 'Phase: Running\n', ''),
                                    subprocess.CompletedProcess([], 0, '', '')])
            recovery.reconcile(run)
            self.assertEqual([c.args for c in run.call_args_list],
                             [('describe', 'task', dead), ('suspend', 'task', dead)])
            self.assertTrue((directory / dead).exists(), 'suspend still needs confirmation')
            run = Mock(return_value=subprocess.CompletedProcess([], 0, 'Phase: Suspended\n', ''))
            recovery.reconcile(run)
            self.assertTrue((directory / dead).exists())
            with patch('ax_local.api.worker_ownership.time.time', return_value=(directory / dead).stat().st_mtime + 120):
                recovery.reconcile(run)
            self.assertFalse((directory / dead).exists())
            self.assertTrue((directory / live).exists())

    def test_interrupted_deletion_is_retried_and_transport_failure_keeps_marker(self):
        with tempfile.TemporaryDirectory() as root:
            name = 'popot-chat-' + 'c' * 16
            marker = Path(root, name)
            marker.touch()
            ownership = WorkerOwnership(Path(root))
            run = Mock(side_effect=[subprocess.CompletedProcess([], 0, 'Phase: Terminating\n', ''),
                                    subprocess.TimeoutExpired('ax', 5)])
            ownership.reconcile(run)
            self.assertEqual(run.call_args.args, ('delete', 'task', name))
            self.assertTrue(marker.exists())
            run = Mock(return_value=subprocess.CompletedProcess([], 1, '', 'connection refused'))
            ownership.reconcile(run)
            self.assertTrue(marker.exists())
            run.return_value = subprocess.CompletedProcess([], 1, '', 'rpc error: code = NotFound desc = task gone')
            ownership.reconcile(run)
            self.assertTrue(marker.exists())
            with patch('ax_local.api.worker_ownership.time.time', return_value=marker.stat().st_mtime + 120):
                ownership.reconcile(run)
            self.assertFalse(marker.exists())

    def test_late_apply_is_seen_after_initial_not_found(self):
        with tempfile.TemporaryDirectory() as root:
            name = 'popot-chat-' + 'd' * 16
            marker = Path(root, name)
            marker.touch()
            recovery = WorkerOwnership(Path(root))
            run = Mock(return_value=subprocess.CompletedProcess([], 1, '', 'code = NotFound'))
            recovery.reconcile(run)
            run.return_value = subprocess.CompletedProcess([], 0, 'Phase: Running', '')
            recovery.reconcile(run)
            self.assertEqual(run.call_args.args, ('suspend', 'task', name))
            self.assertEqual(marker.read_text(), '')
