import unittest
import os
import json
import socket
import stat
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ax_local.worker.entrypoint import main
from ax_local.worker import entrypoint


class EntrypointTests(unittest.TestCase):
    def test_capability_bundle_cannot_override_unrelated_environment(self):
        for value in ('[]', '{"HOME":"/tmp"}', '{"AX_DELEGATION_TOKEN":123}'):
            with self.subTest(value=value), patch.dict(os.environ,
                    {'AX_CAPABILITIES_JSON': value, 'HOME': '/workspace'}, clear=True):
                with self.assertRaises(ValueError):
                    entrypoint.load_capabilities()
                self.assertEqual(os.environ['HOME'], '/workspace')

    def test_capability_bundle_restores_resource_metrics(self):
        values = {'POPOT_RESOURCE_METRICS_ROLE': 'backend_engineer',
                  'POPOT_RESOURCE_METRICS_CALL_ID': 'call-root'}
        with patch.dict(os.environ, {'AX_CAPABILITIES_JSON': json.dumps(values)}, clear=True):
            entrypoint.load_capabilities()
            self.assertEqual(os.environ['POPOT_RESOURCE_METRICS_ROLE'], 'backend_engineer')
            self.assertEqual(os.environ['POPOT_RESOURCE_METRICS_CALL_ID'], 'call-root')
            self.assertNotIn('AX_CAPABILITIES_JSON', os.environ)

    def test_data_restart_removes_only_a_stale_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'chat.sock')
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.bind(path)
            entrypoint.prepare_socket(path)
            self.assertFalse(os.path.lexists(path))
            entrypoint.prepare_socket(path)  # Fresh actor has no socket yet.

    def test_data_restart_refuses_to_replace_active_socket_files_or_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'chat.sock'
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.bind(str(path)); sock.listen(1)
                with self.assertRaisesRegex(RuntimeError, 'in use'):
                    entrypoint.prepare_socket(str(path))
                self.assertTrue(path.exists())
            path.unlink()
            path.write_text('keep this file')
            with self.assertRaisesRegex(RuntimeError, 'socket'):
                entrypoint.prepare_socket(str(path))
            self.assertEqual(path.read_text(), 'keep this file')
            target = Path(directory) / 'target'
            path.rename(target); path.symlink_to(target)
            with self.assertRaisesRegex(RuntimeError, 'socket'):
                entrypoint.prepare_socket(str(path))
            self.assertTrue(path.is_symlink())
            self.assertEqual(target.read_text(), 'keep this file')

    def test_root_overlay_allows_tool_uid_to_open_directories_before_harness_starts(self):
        modes = {"/": 0o700, "/workspace": 0o1777, "/dev/shm": 0o755}
        owners = {99: [0, 0], 100: [0, 0]}
        directories = {99: "/workspace", 100: "/dev/shm"}

        def chmod_directory(fd, mode):
            modes[directories[fd]] = mode

        def start_harness(*, extra_tools, use_pi):
            # O_RDONLY | O_DIRECTORY traversal also needs directory read access.
            self.assertTrue(use_pi)
            self.assertEqual(modes["/"] & 0o555, 0o555)
            self.assertEqual(modes["/"] & 0o022, 0)
            self.assertEqual(modes["/workspace"], 0o700)
            self.assertEqual(owners, {99: [10001, 10001], 100: [10001, 10001]})
            self.assertEqual(modes["/dev/shm"], 0o700)

        with patch.dict(os.environ, {"POPOT_TOOLS_UID": "10001"}), \
             patch("ax_local.worker.entrypoint.os.makedirs"), \
             patch("ax_local.worker.entrypoint.os.open",
                   side_effect=lambda path, flags: next(fd for fd, name in directories.items() if name == path)) as opened, \
             patch("ax_local.worker.entrypoint.os.lstat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_dev=1, st_ino=1)), \
             patch("ax_local.worker.entrypoint.os.fstat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_dev=1, st_ino=1)), \
             patch("ax_local.worker.entrypoint.os.close"), \
             patch("ax_local.worker.entrypoint.os.geteuid", return_value=0), \
             patch("ax_local.worker.entrypoint.os.stat",
                   side_effect=lambda path: SimpleNamespace(st_mode=modes[path])), \
             patch("ax_local.worker.entrypoint.os.chmod",
                   side_effect=lambda path, mode: modes.update({path: mode})), \
             patch("ax_local.worker.entrypoint.os.fchown",
                   side_effect=lambda fd, uid, gid: owners.__setitem__(fd, [uid, gid])), \
             patch("ax_local.worker.entrypoint.os.fchmod", side_effect=chmod_directory), \
             patch("ax_local.worker.entrypoint.make_tools", return_value={}), \
             patch("ax_local.worker.entrypoint.prepare_socket"), \
             patch("ax_local.worker.entrypoint.serve", side_effect=start_harness):
            main()
        for opened_call in opened.call_args_list:
            self.assertEqual(opened_call.args[1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def test_ax_entrypoint_supplies_the_delegation_tool_to_session_harness(self):
        tools = {"delegate_task": {"schema": {}, "call": lambda *_: ""}}
        with patch("ax_local.worker.entrypoint.os.makedirs"), \
             patch("ax_local.worker.entrypoint.os.geteuid", return_value=10001), \
             patch("ax_local.worker.entrypoint.make_tools", return_value=tools), \
             patch("ax_local.worker.entrypoint.serve") as serve:
            main()
        serve.assert_called_once_with(extra_tools=tools, use_pi=True)

    def test_workspace_setup_fails_closed_without_required_capabilities(self):
        with patch.dict(os.environ, {"POPOT_TOOLS_UID": "10001"}), \
             patch.object(entrypoint.os, "makedirs"), \
             patch.object(entrypoint.os, "geteuid", return_value=0), \
             patch.object(entrypoint.os, "stat", return_value=SimpleNamespace(st_mode=0o755)), \
             patch.object(entrypoint.os, "open", return_value=99), \
             patch.object(entrypoint.os, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_dev=1, st_ino=1)), \
             patch.object(entrypoint.os, "fstat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_dev=1, st_ino=1)), \
             patch.object(entrypoint.os, "close") as close, \
             patch.object(entrypoint.os, "fchmod"), \
             patch.object(entrypoint.os, "fchown", side_effect=PermissionError("Operation not permitted")), \
             patch.object(entrypoint.os, "chmod"), \
             patch.object(entrypoint, "serve") as serve:
            with self.assertRaises(PermissionError):
                main()
        close.assert_called_once_with(99)
        serve.assert_not_called()

    def test_shm_symlink_is_rejected_without_changing_its_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'workspace').mkdir()
            target = root / 'target'
            target.mkdir(mode=0o700)
            (root / 'shm').symlink_to(target, target_is_directory=True)
            real_open = os.open
            real_lstat = os.lstat
            with patch.dict(os.environ, {'POPOT_TOOLS_UID': '10001'}), \
                 patch.object(entrypoint.os, 'makedirs'), \
                 patch.object(entrypoint.os, 'geteuid', return_value=0), \
                 patch.object(entrypoint.os, 'stat', return_value=SimpleNamespace(st_mode=0o755)), \
                 patch.object(entrypoint.os, 'open', side_effect=lambda path, flags:
                              real_open(root / Path(path).name, flags)), \
                 patch.object(entrypoint.os, 'lstat', side_effect=lambda path: real_lstat(root / Path(path).name)), \
                 patch.object(entrypoint.os, 'fchown') as chown, \
                 patch.object(entrypoint, 'serve') as serve:
                with self.assertRaises(OSError):
                    main()
            self.assertEqual(chown.call_count, 1)  # Only the workspace was opened.
            self.assertEqual(target.stat().st_mode & 0o7777, 0o700)
            self.assertTrue((root / 'shm').is_symlink())
            serve.assert_not_called()

    def test_role_without_local_tools_keeps_private_root_workspace(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(entrypoint.os, "makedirs"), \
             patch.object(entrypoint.os, "geteuid", return_value=0), \
             patch.object(entrypoint.os, "stat", return_value=SimpleNamespace(st_mode=0o755)), \
             patch.object(entrypoint.os, "open", return_value=99), \
             patch.object(entrypoint.os, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_dev=1, st_ino=1)), \
             patch.object(entrypoint.os, "fstat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_dev=1, st_ino=1)), \
             patch.object(entrypoint.os, "close"), \
             patch.object(entrypoint.os, "fchown") as chown, \
             patch.object(entrypoint.os, "fchmod") as chmod, \
             patch.object(entrypoint.os, "chmod"), \
             patch.object(entrypoint, "prepare_socket"), \
             patch.object(entrypoint, "make_tools", return_value={}), \
             patch.object(entrypoint, "serve"):
            main()
        chown.assert_not_called()
        self.assertEqual(chmod.call_count, 2)
        self.assertTrue(all(call.args == (99, 0o700) for call in chmod.call_args_list))


if __name__ == "__main__":
    unittest.main()
