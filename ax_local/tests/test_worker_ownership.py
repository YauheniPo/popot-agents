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
            with patch('ax_local.api.worker_ownership.time.time',
                       return_value=(directory / dead).stat().st_mtime + 1):
                recovery.reconcile(run)
            self.assertTrue((directory / dead).exists(), 'an early status reply cannot retire the marker')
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


def test_owner_keeps_unconfirmed_marker_and_makes_claim_idempotent(tmp_path):
    import pytest
    ownership = WorkerOwnership(tmp_path)
    name = 'popot-chat-' + 'e' * 16
    with pytest.raises(ValueError, match='Invalid AX task name'):
        ownership.claim('another-task')
    ownership.claim(name)
    try:
        handle = ownership.handles[name]
        ownership.claim(name)
        assert ownership.handles[name] is handle
        ownership.release(name, confirmed=False)
        assert (tmp_path / name).is_file()
    finally:
        ownership.release(name)


def test_claim_detects_a_marker_replaced_during_locking(tmp_path):
    import pytest
    path = tmp_path / ('popot-chat-' + 'a' * 16)
    path.touch()
    with patch('ax_local.api.worker_ownership.os.path.samefile', return_value=False):
        with pytest.raises(FileNotFoundError):
            WorkerOwnership._lock(path, 'r+')
    with WorkerOwnership._lock(path, 'r+'):
        assert path.is_file()


def test_claim_retries_vanished_marker_but_not_vanished_directory(tmp_path):
    import pytest
    name = 'popot-chat-' + 'a' * 16
    ownership = WorkerOwnership(tmp_path)
    with patch.object(ownership, '_lock', side_effect=[FileNotFoundError, Mock()]) as lock:
        ownership.claim(name)
    assert lock.call_count == 2

    def vanish(path, mode):
        path.parent.rmdir()
        raise FileNotFoundError(path)

    root = tmp_path / 'disappearing'
    ownership = WorkerOwnership(root)
    with patch.object(ownership, '_lock', side_effect=vanish), pytest.raises(FileNotFoundError):
        ownership.claim(name)


def test_discovery_ignores_racing_marker_creation_and_inconclusive_status(tmp_path, caplog):
    ownership = WorkerOwnership(tmp_path)
    name = 'popot-chat-' + 'b' * 16
    with patch.object(Path, 'touch', side_effect=FileExistsError):
        ownership.adopt_legacy(name, lambda _session: True)
    ownership.reconcile(Mock())
    (tmp_path / name).touch()
    run = Mock(return_value=subprocess.CompletedProcess([], 0, 'not a task phase', ''))
    ownership.reconcile(run)
    assert run.call_args.args == ('describe', 'task', name)
    run.side_effect = [subprocess.CompletedProcess([], 0, 'Phase: Running', ''),
                       subprocess.CompletedProcess([], 1, '', 'not available')]
    ownership.reconcile(run)
    assert (tmp_path / name).exists()
    assert 'orphan suspend failed' in caplog.text
    absent = Mock()
    WorkerOwnership(tmp_path / 'absent').reconcile(absent)
    absent.assert_not_called()
