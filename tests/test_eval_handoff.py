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
    def test_published_clone_is_not_auto_exported_as_a_large_local_implementation(self):
        import random
        from unittest.mock import patch
        from popot_agents.repository_handoff import capture_repository_artifacts
        def git(directory, *args):
            return subprocess.check_output(['git', *args], cwd=directory, text=True,
                                           stderr=subprocess.DEVNULL).strip()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            origin, workspace = root / 'origin', root / 'workspace'
            origin.mkdir(); workspace.mkdir()
            git(origin, 'init', '-q')
            (origin / 'history.bin').write_bytes(random.Random(3).randbytes(8192))
            git(origin, 'add', '.')
            git(origin, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                'commit', '-qm', 'Published base\n\nAssisted-by: Codex <noreply@openai.com>')
            git(workspace, 'clone', '-q', str(origin), 'repo')
            revision = git(workspace / 'repo', 'rev-parse', 'HEAD')
            with patch('popot_agents.tools.WORKSPACE_ROOT', workspace), \
                 patch('popot_agents.repository_handoff._bundle_limit', return_value=64):
                self.assertFalse(capture_repository_artifacts(revision))
                (workspace / 'repo' / 'history.bin').write_bytes(b'uncommitted work')
                with self.assertRaisesRegex(ValueError, 'Commit tracked changes') as caught:
                    capture_repository_artifacts(revision)
                self.assertEqual(getattr(caught.exception, 'code', None), 'repository_dirty')
            self.assertFalse((workspace / 'artifacts').exists())

    def test_implementation_checkpoint_exports_repository_without_model_transcription(self):
        import json
        from unittest.mock import patch
        from tests.test_agent_reliability import AgentReliabilityTests
        from popot_agents.repository_handoff import bundle_from_artifacts
        def git(directory, *args):
            return subprocess.check_output(['git', *args], cwd=directory, text=True, stderr=subprocess.DEVNULL).strip()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / 'repo'
            repo.mkdir()
            git(repo, 'init', '-q')
            (repo / 'source.py').write_text('value = 42\n')
            git(repo, 'add', '.')
            git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '-qm',
                'Local fix\n\nAssisted-by: Codex <noreply@openai.com>')
            revision = git(repo, 'rev-parse', 'HEAD')
            helper = AgentReliabilityTests()
            report = helper.result('partial', remaining=['Independent verification'])
            report['content'] = json.dumps({**json.loads(report['content']), 'revision': revision})
            read = {'tool_calls': [{'id': 'head', 'function': {'name': 'bash',
                    'arguments': '{"command":"cd repo && git rev-parse HEAD"}'}}]}
            with patch('popot_agents.tools.WORKSPACE_ROOT', root):
                _, state, _ = helper.run_sequence([read, report], role={
                    '_ax_role': 'backend_engineer', 'tools': ['bash'], 'permissions': {'shell': True}})
            bundle = bundle_from_artifacts(state['outcome'].get('artifacts', []), revision)
            self.assertIsNotNone(bundle)
            self.assertEqual(bundle['revision'], revision)

    def test_large_repository_exports_only_local_delta_as_verifiable_artifacts(self):
        import json
        import random
        from unittest.mock import patch
        from popot_agents.artifacts import collect_artifacts
        from popot_agents.repository_handoff import capture_repository_artifacts, bundle_from_artifacts, receive_repository
        from popot_agents.runtime_config import RUNTIME

        def git(directory, *args):
            return subprocess.check_output(['git', *args], cwd=directory, text=True, stderr=subprocess.DEVNULL).strip()

        with tempfile.TemporaryDirectory() as tmp, patch.dict(RUNTIME['limits'],
                request_bytes=128 * 1024, message_chars=4096, artifact_bytes=32 * 1024):
            root = Path(tmp)
            origin, sender, receiver = root / 'origin', root / 'sender', root / 'receiver'
            origin.mkdir(); sender.mkdir(); receiver.mkdir()
            git(origin, 'init', '-q')
            (origin / 'large.bin').write_bytes(random.Random(4).randbytes(64 * 1024))
            git(origin, 'add', '.')
            git(origin, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '-qm',
                'Base\n\nAssisted-by: Codex <noreply@openai.com>')
            base = git(origin, 'rev-parse', 'HEAD')
            git(sender, 'clone', '-q', str(origin), 'repo')
            repo = sender / 'repo'
            (repo / 'fix.py').write_text('value = 42\n')
            local_data = random.Random(5).randbytes(4 * 1024)
            (repo / 'local.bin').write_bytes(local_data)
            git(repo, 'add', '.')
            git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '-qm',
                'Fix\n\nAssisted-by: Codex <noreply@openai.com>')
            revision = git(repo, 'rev-parse', 'HEAD')
            with patch('popot_agents.tools.WORKSPACE_ROOT', sender):
                self.assertTrue(capture_repository_artifacts(revision))
                artifacts = collect_artifacts(sender)
                bundle = bundle_from_artifacts(artifacts, revision)
                self.assertEqual(bundle['base_revision'], base)
                self.assertIsNone(bundle_from_artifacts(artifacts, 'f' * 40))
                (repo / 'fix.py').write_text('uncommitted = True\n')
                with self.assertRaisesRegex(ValueError, 'Commit tracked changes') as caught:
                    capture_repository_artifacts(revision)
                self.assertEqual(getattr(caught.exception, 'code', None), 'repository_dirty')
            with patch('popot_agents.tools.WORKSPACE_ROOT', receiver):
                path = receive_repository(bundle)
            git(receiver, 'clone', '-q', str(origin), 'review')
            git(receiver / 'review', 'fetch', '-q', path, 'HEAD')
            git(receiver / 'review', 'checkout', '-q', revision)
            self.assertEqual(git(receiver / 'review', 'rev-parse', 'HEAD'), revision)
            self.assertEqual((receiver / 'review' / 'fix.py').read_text(), 'value = 42\n')
            self.assertEqual((receiver / 'review' / 'local.bin').read_bytes(), local_data)
            meta = next(a for a in artifacts if a['name'] == 'review-repository.json')
            self.assertNotIn('content', json.loads(meta['content']))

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


def test_oversize_repository_bundle_rejected_before_decoding(monkeypatch):
    from unittest.mock import Mock
    import pytest
    from popot_agents import repository_handoff as handoff
    monkeypatch.setattr(handoff, '_bundle_limit', lambda: 3)
    decode = Mock()
    monkeypatch.setattr(handoff.base64, 'b64decode', decode)
    with pytest.raises(ValueError, match='bundle size'):
        handoff.validate_bundle({'revision': 'a' * 40, 'sha256': 'b' * 64, 'content': 'A' * 8})
    decode.assert_not_called()
