"""Coverage for PR-110 worker file actions and turn result branches."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from popot_agents.worker import file_worker, turn_result


class FileWorkerCheckoutPatchCoverageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.staged = self.root / ("pr-checkout-" + "a" * 32)

    def run_action(self, action, arguments):
        with patch.object(file_worker, "WORKSPACE_ROOT", self.root), \
             patch("sys.argv", ["file_worker.py", action]), \
             patch("sys.stdin", io.StringIO(json.dumps(arguments))):
            file_worker.main()

    def test_discard_checkout_removes_only_the_staging_directory(self):
        self.staged.mkdir()
        sibling = self.root / "keep"
        sibling.mkdir()
        self.run_action("discard_checkout", {"path": self.staged.name})
        self.assertFalse(self.staged.exists())
        self.assertTrue(sibling.is_dir())

    def test_install_checkout_renames_staged_directory(self):
        self.staged.mkdir()
        (self.staged / "version.txt").write_text("verified")
        destination = "pr-110.example.repo"
        self.run_action("install_checkout", {"path": self.staged.name,
                                             "destination": destination})
        self.assertEqual((self.root / destination / "version.txt").read_text(), "verified")
        self.assertFalse(self.staged.exists())

    def test_checkout_actions_reject_invalid_names_symlinks_and_existing_targets(self):
        with self.assertRaisesRegex(ValueError, "invalid checkout staging directory"):
            self.run_action("discard_checkout", {"path": "not-staged"})
        target = self.root / "target"
        target.mkdir()
        self.staged.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "invalid checkout staging directory"):
            self.run_action("discard_checkout", {"path": self.staged.name})
        self.assertTrue(self.staged.is_symlink())
        self.staged.unlink()
        self.staged.mkdir()
        with self.assertRaisesRegex(ValueError, "invalid checkout destination"):
            self.run_action("install_checkout", {"path": self.staged.name,
                                                 "destination": "../outside"})
        existing = self.root / "pr-110.example.repo"
        existing.mkdir()
        with self.assertRaisesRegex(FileExistsError, "pr-110.example.repo"):
            self.run_action("install_checkout", {"path": self.staged.name,
                                                 "destination": existing.name})
        self.assertTrue(self.staged.is_dir())
        self.assertTrue(existing.is_dir())


class TurnResultPatchCoverageTests(unittest.TestCase):
    def test_closed_pr_repair_ignores_a_child_session(self):
        session = SimpleNamespace(
            run_context={"root_session_id": "root-session", "session_id": "child-session"},
            requirements={"repair": True})
        self.assertIsNone(turn_result.closed_pr_repair(session))


if __name__ == "__main__":
    unittest.main()
