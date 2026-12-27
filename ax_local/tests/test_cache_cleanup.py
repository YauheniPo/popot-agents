import json
import os
import plistlib
import runpy
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ax_local.cluster import cache_cleanup


class CacheCleanupTests(unittest.TestCase):
    def test_sandbox_audit_is_read_only_and_marks_failed_scans_as_unknown(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cache_cleanup.subprocess, 'run') as run:
            root = Path(tmp)
            run.return_value.stdout = b'..'
            for code, expected in ((0, 2), (1, None)):
                run.return_value.returncode = code
                cache_cleanup.report(root)
                report = json.loads((root / 'cache-cleanup.json').read_text())
                self.assertEqual(report['sandbox_overlays_older_than_7_days'], expected)
                command = run.call_args.args[0]
                self.assertIn('find', command)
                self.assertIn('/var/lib/ate/actors', command)
                self.assertNotIn('-delete', command)
                self.assertNotIn('-exec', command)

    def test_only_stale_partial_builds_are_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('old', 'fresh'):
                folder = root / 'gvisor' / name
                folder.mkdir(parents=True)
                (folder / 'gvisor.tar.zstd.partial').touch()
            old = root / 'gvisor/old/gvisor.tar.zstd.partial'
            archive = old.with_suffix('')
            archive.touch()
            stamp = time.time() - 8 * 86400
            for path in (old, archive):
                os.utime(path, (stamp, stamp))
            cache_cleanup.clean_files(root)
            self.assertFalse(old.exists())
            self.assertTrue(archive.exists())
            self.assertTrue((root / 'gvisor/fresh/gvisor.tar.zstd.partial').exists())

    def test_weekly_job_is_local_age_filtered_and_never_prunes_volumes(self):
        with patch.object(cache_cleanup.subprocess, 'run') as run, \
             patch.object(cache_cleanup, 'prune_test_images', return_value=2), \
             patch.object(cache_cleanup.registry_cleanup, 'rotate', return_value=3):
            self.assertEqual(cache_cleanup.prune(), {'worker_manifests_removed': 3, 'test_images_removed': 2})
        commands = [c.args[0] for c in run.call_args_list]
        self.assertEqual(len(commands), 3)
        for command in commands:
            self.assertEqual(command[:3], ['docker', '--context', 'desktop-linux'])
            self.assertIn('until=24h' if '--max-used-space' in command else 'until=168h', command)
            self.assertNotIn('--all', command)
            self.assertNotIn('volume', command)
        self.assertIn('label=com.popot.project=popot-agents', commands[1])
        self.assertIn('20gb', commands[2])

    def test_only_old_single_tagged_unused_test_images_are_removed(self):
        images = [
            {'Id': key, 'RepoTags': tags, 'Created': '2020-01-01T10:00:00Z'}
            for key, tags in [('old', ['popot-ax-worker:verify-sample']),
                              ('busy', ['popot-worker:verification']),
                              ('shared', ['popot-worker:verification', 'popot-worker:local']),
                              ('live', ['localhost:5001/popot-agent-ax:ax04']),
                              ('foreign', ['another:verify']), ('fresh', ['popot-ax-api:check-test'])]
        ]
        images[-1]['Created'] = '2099-01-01T10:00:00Z'
        with patch.object(cache_cleanup.subprocess, 'check_output',
                          side_effect=['old busy shared live foreign fresh', json.dumps(images), 'container', 'busy']) as read, \
             patch.object(cache_cleanup.subprocess, 'run') as remove:
            self.assertEqual(cache_cleanup.prune_test_images(), 1)
        self.assertIn('label=com.popot.project=popot-agents', read.call_args_list[0].args[0])
        self.assertEqual(remove.call_args.args[0], [*cache_cleanup.DOCKER, 'image', 'rm', 'old'])


def test_cleanup_skips_missing_and_locked_targets_and_dispatches_cli_actions(tmp_path, monkeypatch):
    from ax_local.cluster import cache_cleanup

    cache_cleanup.clean_files(tmp_path)
    (tmp_path / 'gvisor').mkdir()
    with patch.object(cache_cleanup.fcntl, 'flock', side_effect=BlockingIOError):
        cache_cleanup.clean_files(tmp_path)
    with patch.object(cache_cleanup, 'install') as install:
        cache_cleanup.main(['--install'])
    install.assert_called_once()
    monkeypatch.setattr(cache_cleanup, 'LOCAL', tmp_path)
    with patch.object(cache_cleanup, 'clean_files') as clean, \
         patch.object(cache_cleanup, 'prune') as prune, \
         patch.object(cache_cleanup, 'report') as report:
        cache_cleanup.main([])
    clean.assert_called_once_with(cache_cleanup.LOCAL)
    prune.assert_called_once()
    report.assert_called_once_with(cache_cleanup.LOCAL, prune.return_value)


def test_cache_cleanup_install_guards_and_launchctl(tmp_path, monkeypatch):
    from ax_local.cluster import cache_cleanup

    with patch.object(cache_cleanup.sys, 'platform', 'linux'), \
         patch.object(cache_cleanup.shutil, 'which', return_value=None):
        with pytest.raises(SystemExit, match='Requires macOS'):
            cache_cleanup.install()

    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setattr(cache_cleanup, 'LOCAL', tmp_path / 'local')
    monkeypatch.setattr(cache_cleanup, 'ROOT', tmp_path / 'root')
    plist = home / 'Library/LaunchAgents' / (cache_cleanup.LABEL + '.plist')
    run = Mock(return_value=SimpleNamespace(returncode=0))
    with patch.object(cache_cleanup.sys, 'platform', 'darwin'), \
         patch.object(cache_cleanup.shutil, 'which', return_value='/usr/local/bin/docker'), \
         patch.object(cache_cleanup.Path, 'home', return_value=home), \
         patch.object(cache_cleanup.subprocess, 'run', run):
        cache_cleanup.install()
        assert plist.exists()
        assert any('bootstrap' in call.args[0] for call in run.call_args_list)
        run.reset_mock()
        cache_cleanup.install()
        assert any('bootout' in call.args[0] for call in run.call_args_list)
        run.reset_mock()
        run.return_value = SimpleNamespace(returncode=1)
        cache_cleanup.install()
        assert not any('bootout' in call.args[0] for call in run.call_args_list)
        plist.write_bytes(plistlib.dumps({'WorkingDirectory': '/elsewhere'}))
        with pytest.raises(SystemExit, match='another checkout'):
            cache_cleanup.install()


def test_cleanup_cli_help_exits_successfully(monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['cache_cleanup', '--help'])
    monkeypatch.delitem(sys.modules, 'ax_local.cluster.cache_cleanup', raising=False)
    with pytest.raises(SystemExit) as stopped:
        runpy.run_module('ax_local.cluster.cache_cleanup', run_name='__main__', alter_sys=True)
    assert stopped.value.code == 0
    assert '--install' in capsys.readouterr().out
