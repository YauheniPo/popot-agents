"""Only the upstream controller owns Substrate pod recovery."""

import subprocess
import unittest
from unittest.mock import Mock, patch

from ax_local.cluster.worker_health import ensure_workers


class HealthTests(unittest.TestCase):
    def test_waits_for_all_registrations_after_a_transient_outage(self):
        backend = Mock()
        backend.inspect.side_effect = [
            subprocess.CalledProcessError(1, 'kubectl'),
            subprocess.TimeoutExpired('kubectl-ate', 20),
            {'ready': 1, 'desired': 2}, {'ready': 2, 'desired': 2},
        ]
        with patch('time.sleep') as sleep:
            ensure_workers(backend, 30)
        self.assertEqual(sleep.call_count, 3)
        backend.scale.assert_not_called()

    def test_idle_pool_can_start_without_a_worker(self):
        backend = Mock()
        backend.inspect.return_value = {'ready': 0, 'desired': 0}
        ensure_workers(backend, 10)
        backend.inspect.assert_called_once()

    def test_missing_worker_blocks_startup_without_deleting_pods(self):
        backend = Mock()
        backend.inspect.return_value = {'ready': 0, 'desired': 1}
        with self.assertRaisesRegex(TimeoutError, '0/1 workers'):
            ensure_workers(backend, 0)
        backend.scale.assert_not_called()
