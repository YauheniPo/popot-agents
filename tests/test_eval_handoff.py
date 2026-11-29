"""A local bundle preserves the identity required by delegated verification."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from popot_agents.work_evidence import observe_tool_result
from popot_agents.worker.verification import observed_revision


@unittest.skipUnless(shutil.which('git'), 'requires local git for the fixture handoff')
class EvalHandoffTests(unittest.TestCase):
    def test_runtime_images_include_the_native_handoff_module(self):
        root = Path(__file__).resolve().parents[1]
        for image in ('api', 'worker'):
            with self.subTest(image=image):
                dockerfile = root / f'ax_local/docker/{image}.Dockerfile'
                self.assertIn('popot_agents/repository_handoff.py', dockerfile.read_text())
                self.assertIn('!popot_agents/repository_handoff.py',
                              dockerfile.with_suffix('.Dockerfile.dockerignore').read_text())

    def test_code_fix_requests_native_bytes_instead_of_model_transcription(self):
        import json
        cases = json.loads((Path(__file__).resolve().parents[1] / 'evals/cases.json').read_text())
        task = next(c['task'] for c in cases if c['id'] == 'code_fix')
        self.assertIn('repository_path', task)
        self.assertNotIn('include its base64 bytes', task)
        self.assertIn('git rev-parse HEAD', task)

    def test_native_handoff_preserves_bundle_bytes_and_rejects_wrong_revision(self):
        import base64
        import random
        from unittest.mock import patch
        from popot_agents.repository_handoff import export_repository, receive_repository

        def git(directory, *args):
            return subprocess.check_output(['git', *args], cwd=directory, text=True, stderr=subprocess.DEVNULL).strip()

        with tempfile.TemporaryDirectory() as tmp:
            parent, child = Path(tmp) / 'parent', Path(tmp) / 'child'
            parent.mkdir()
            child.mkdir()
            git(parent, 'init', '-q')
            data = random.Random(0).randbytes(12000)
            (parent / 'source.bin').write_bytes(data)
            git(parent, 'add', 'source.bin')
            git(parent, '-c', 'user.name=Eval', '-c', 'user.email=eval@example.test', 'commit', '-qm', 'Fixture')
            revision = git(parent, 'rev-parse', 'HEAD')
            with patch('popot_agents.tools.WORKSPACE_ROOT', parent):
                payload = export_repository('.', revision)
                self.assertGreater(len(base64.b64decode(payload['content'])), 4000)
                with self.assertRaisesRegex(ValueError, 'revision'):
                    export_repository('.', 'f' * 40)
                with self.assertRaises(ValueError):
                    export_repository('..', revision)
            with patch('popot_agents.tools.WORKSPACE_ROOT', child):
                path = receive_repository(payload)
                self.assertEqual(receive_repository(payload), path)
                with self.assertRaisesRegex(ValueError, 'checksum'):
                    receive_repository({**payload, 'sha256': '0' * 64})
            git(child, 'clone', '-q', path, 'review')
            self.assertEqual(git(child / 'review', 'rev-parse', 'HEAD'), revision)
            self.assertEqual((child / 'review' / 'source.bin').read_bytes(), data)

    def test_bundle_clone_verifies_the_parent_commit_without_recreating_it(self):
        def git(directory, *args):
            return subprocess.check_output(['git', *args], cwd=directory, text=True, stderr=subprocess.DEVNULL).strip()

        with tempfile.TemporaryDirectory() as tmp:
            parent, child, bundle = Path(tmp) / 'parent', Path(tmp) / 'child', Path(tmp) / 'review.bundle'
            parent.mkdir()
            git(parent, 'init', '-q')
            (parent / 'pagination.py').write_text('def paginate(items, page, size): return list(items)\n')
            git(parent, 'add', 'pagination.py')
            git(parent, '-c', 'user.name=Eval', '-c', 'user.email=eval@example.test', 'commit', '-qm',
                'Add fixture\n\nAssisted-by: Codex <noreply@openai.com>')
            revision = git(parent, 'rev-parse', 'HEAD')
            git(parent, 'bundle', 'create', str(bundle), 'HEAD')
            git(Path(tmp), 'clone', '-q', str(bundle), str(child))
            actual = git(child, 'rev-parse', 'HEAD')
            receipt = observe_tool_result('bash', {'command': 'git rev-parse HEAD'},
                                          'exit_code=0\n' + actual + '\n', 'read-head')
            self.assertEqual(actual, revision)
            self.assertEqual(observed_revision({'revision': revision}, [receipt], revision), revision)
            self.assertIsNone(observed_revision({'revision': 'f' * 40}, [receipt], 'f' * 40))
