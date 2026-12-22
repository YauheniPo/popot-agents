import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from ax_local.cluster import prometheus_history as history


class PrometheusHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.cluster = MagicMock()
        self.volume = {'name': 'storage', 'persistentVolumeClaim': {'claimName': 'prometheus-resource-data'}}
        self.cluster.get.return_value = {'spec': {'template': {'spec': {'volumes': [self.volume]}}}}
        self.block = '01MA6TS5PJM7NBXXJTEDY7BEAP'
        self.created = '2026-12-19T10:00:00Z'
        self.prepare(self.block)

    def prepare(self, block, end=2000):
        meta = json.dumps({'ulid': block, 'minTime': 1000, 'maxTime': end}).encode()
        files = {'meta.json': meta, 'index': b'index', 'chunks/000001': b'chunk'}
        self.cluster.run.return_value = f'BLOCK ULID MIN TIME MAX TIME SIZE\n{block} 1000 {end} 1s 2 1 1 {len(meta)+10}\n'
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w') as archive:
            for name, value in files.items():
                entry = tarfile.TarInfo(f'{block}/{name}')
                entry.size = len(value)
                archive.addfile(entry, io.BytesIO(value))
        self.raw = buf.getvalue()

    def save(self):
        def send(command, stdout, **kwargs):
            self.assertIn('deployment/prometheus', command)
            stdout.write(self.raw)
        with patch.object(subprocess, 'run', side_effect=send):
            self.assertEqual(history.backup(self.cluster, self.directory), 1)

    def test_roundtrip_reuses_blocks_and_prunes_only_after_success(self):
        self.save()
        with patch.object(subprocess, 'run') as command:
            self.assertEqual(history.backup(self.cluster, self.directory), 1)
            command.assert_not_called()
            self.assertEqual(history.restore(self.cluster, 'copy', self.created, self.directory), 1)
            self.assertIn('-i', command.call_args.args[0])
            self.assertEqual(Path(command.call_args.kwargs['stdin'].name).read_bytes(), self.raw)
        original = self.directory / (self.block + '.tar')
        self.prepare('01MA6TXRWMEDA09GQW5K98YMFW', 3000)
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('tar', 600)), \
                self.assertRaises(subprocess.TimeoutExpired):
            history.backup(self.cluster, self.directory)
        self.assertTrue(original.exists())
        self.assertFalse(list(self.directory.glob('*.partial')))
        self.save()
        self.assertFalse(original.exists())

    def test_fresh_cluster_does_not_replace_archive(self):
        self.assertEqual(history.restore(self.cluster, 'copy', self.created, self.directory), 0)
        self.save()
        self.volume.clear()
        self.volume.update(name='storage', emptyDir={})
        self.assertEqual(history.backup(self.cluster, self.directory), 0)
        self.assertTrue((self.directory / (self.block + '.tar')).is_file())

    def test_refuses_overlap_and_corruption_before_import(self):
        self.save()
        with patch.object(subprocess, 'run') as command:
            with self.assertRaisesRegex(ValueError, 'overlapping'):
                history.restore(self.cluster, 'copy', '1970-01-01T00:00:01Z', self.directory)
            (self.directory / (self.block + '.tar')).write_bytes(b'bad')
            with self.assertRaisesRegex(ValueError, 'Corrupt'):
                history.restore(self.cluster, 'copy', self.created, self.directory)
            command.assert_not_called()
