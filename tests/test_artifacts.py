"""Unpublished deliverables must outlive the worker that produced them."""
import hashlib
import base64
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class ArtifactTests(unittest.TestCase):
    def test_unknown_artifact_code_does_not_expose_worker_output(self):
        from popot_agents.artifacts import artifact_error_message

        self.assertIsNone(artifact_error_message('unrecognized worker diagnostic'))
        self.assertIsNone(artifact_error_message({'stderr': 'internal file details'}))

    def test_dirty_repository_diagnostic_survives_file_worker_export(self):
        from popot_agents.artifacts import ArtifactError
        from popot_agents.worker import file_worker
        output = io.StringIO()
        with patch('popot_agents.repository_handoff.capture_repository_artifacts',
                   side_effect=ArtifactError('repository_dirty')), \
             patch('sys.argv', ['file_worker.py', 'export_artifacts']), \
             patch('sys.stdin', io.StringIO(json.dumps({'repository_revision': 'a' * 40}))), \
             patch('sys.stdout', output):
            with self.assertRaises(SystemExit) as caught:
                file_worker.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(json.loads(output.getvalue())['artifact_error'], 'repository_dirty')

    def test_repository_export_failure_uses_safe_specific_diagnostic(self):
        from popot_agents.worker import file_worker
        output = io.StringIO()
        with patch('popot_agents.repository_handoff.capture_repository_artifacts',
                   side_effect=ValueError('PRIVATE_GIT_STDERR')), \
             patch('sys.argv', ['file_worker.py', 'export_artifacts']), \
             patch('sys.stdin', io.StringIO(json.dumps({'repository_revision': 'a' * 40}))), \
             patch('sys.stdout', output):
            with self.assertRaises(SystemExit) as caught:
                file_worker.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(json.loads(output.getvalue())['artifact_error'], 'repository_handoff')
        self.assertNotIn('PRIVATE_GIT_STDERR', output.getvalue())

    def test_repository_diagnostic_is_preserved_by_file_action(self):
        from popot_agents import tools
        result = subprocess.CompletedProcess([], 2,
            stdout=b'{"artifact_error":"repository_handoff"}', stderr=b'PRIVATE_GIT_STDERR')
        with patch.object(tools.subprocess, 'run', return_value=result):
            with self.assertRaises(tools.ToolExecutionError) as caught:
                tools._file_action('export_artifacts', {'repository_revision': 'a' * 40})
        self.assertEqual(getattr(caught.exception, 'code', None), 'artifact_repository_handoff')
        self.assertIn('Repository', str(caught.exception))
        self.assertNotIn('PRIVATE_GIT_STDERR', str(caught.exception))

    def test_repository_export_reports_git_timeout_and_filesystem_errors_on_both_paths(self):
        from popot_agents import tools
        from popot_agents.worker import file_worker
        for action, operation, args in (
                ('export_artifacts', 'capture_repository_artifacts', {'repository_revision': 'a' * 40}),
                ('export_repository', 'export_repository', {'path': 'repo'})):
            for error, code in ((subprocess.TimeoutExpired('PRIVATE', 10), 'repository_git_timeout'),
                                (OSError('PRIVATE'), 'repository_io')):
                output = io.StringIO()
                with self.subTest(action=action, code=code), \
                     patch('popot_agents.repository_handoff.' + operation, side_effect=error), \
                     patch('sys.argv', ['file_worker.py', action]), patch('sys.stdout', output), \
                     patch('sys.stdin', io.StringIO(json.dumps(args))), self.assertRaises(SystemExit) as caught:
                    file_worker.main()
                result = subprocess.CompletedProcess([], caught.exception.code,
                    stdout=output.getvalue().encode(), stderr=b'PRIVATE')
                failure = tools._action_failure(action, result)
                self.assertEqual(failure.code, 'artifact_' + code)
                self.assertNotIn('PRIVATE', str(failure))

    def export_workspace(self, root):
        from popot_agents import tools
        if os.geteuid() == 0:
            os.chown(root, 10001, 10001)
        with patch.object(tools, 'WORKSPACE_ROOT', root):
            return tools.export_artifacts(timeout_seconds=3)

    def test_subprocess_export_explains_byte_limit_and_recovers_after_moving_inputs(self):
        from popot_agents import tools
        from popot_agents.runtime_config import RUNTIME
        limit = RUNTIME['limits']['tool_output_chars']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / 'artifacts'
            target.mkdir()
            (target / 'fix.patch').write_text('patch')
            raw = target / 'research.json'
            raw.write_bytes(b'x' * (limit + 1))
            with self.assertRaises(tools.ToolExecutionError) as caught:
                self.export_workspace(root)
            message = str(caught.exception)
            self.assertIn(f'{limit} bytes', message)
            self.assertIn(f'at least {limit + 6} bytes', message)
            self.assertIn('outside /workspace/artifacts', message)
            raw.rename(root / raw.name)
            self.assertEqual(self.export_workspace(root), [{'name': 'fix.patch', 'content': 'patch',
                'sha256': hashlib.sha256(b'patch').hexdigest()}])

    def test_subprocess_export_explains_file_count_limit(self):
        from popot_agents import tools
        from popot_agents.artifacts import MAX_ARTIFACTS
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / 'artifacts'
            target.mkdir()
            for index in range(MAX_ARTIFACTS):
                (target / f'{index}.log').write_text('check')
            self.assertEqual(len(self.export_workspace(root)), MAX_ARTIFACTS)
            (target / 'extra.log').write_text('over the limit')
            with self.assertRaises(tools.ToolExecutionError) as caught:
                self.export_workspace(root)
            self.assertIn(f'At most {MAX_ARTIFACTS} artifacts', str(caught.exception))
            self.assertIn(f'at least {MAX_ARTIFACTS + 1} files', str(caught.exception))

    def test_subprocess_export_preserves_binary_bytes_and_checksum(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / 'artifacts'
            target.mkdir()
            data = b'\x89PNG\r\n\x1a\n\x00\xff'
            (target / 'screenshot.png').write_bytes(data)
            artifact = self.export_workspace(root)[0]
            self.assertEqual(artifact['encoding'], 'base64')
            self.assertEqual(base64.b64decode(artifact['content'], validate=True), data)
            self.assertEqual(artifact['sha256'], hashlib.sha256(data).hexdigest())

    def test_binary_and_text_have_separate_bounded_budgets(self):
        from popot_agents.artifacts import ArtifactError, collect_artifacts, validate_artifacts
        from popot_agents.runtime_config import RUNTIME
        with tempfile.TemporaryDirectory() as directory, patch.dict(RUNTIME['limits'],
                artifact_bytes=64, tool_output_chars=8):
            root = Path(directory)
            target = root / 'artifacts'
            target.mkdir()
            (target / 'fix.patch').write_bytes(b'patch')
            (target / 'screenshot.png').write_bytes(b'\xff' * 59)
            artifacts = collect_artifacts(root)
            self.assertEqual(validate_artifacts(artifacts), artifacts)
            (target / 'screenshot.png').write_bytes(b'\xff' * 60)
            with self.assertRaises(ArtifactError) as caught:
                collect_artifacts(root)
            self.assertIn('at least 65 bytes', str(caught.exception))
            extra = {'name': 'extra.bin', 'encoding': 'base64',
                     'content': '/w==', 'sha256': hashlib.sha256(b'\xff').hexdigest()}
            with self.assertRaises(ArtifactError):
                validate_artifacts([*artifacts, extra])

    def test_binary_validation_rejects_invalid_encoding_corruption_and_oversized_payload(self):
        from popot_agents.artifacts import ArtifactError, validate_artifacts
        from popot_agents.runtime_config import RUNTIME
        artifact = {'name': 'screenshot.png', 'encoding': 'base64', 'content': '/w==',
                    'sha256': hashlib.sha256(b'\xff').hexdigest()}
        self.assertEqual(validate_artifacts([artifact]), [artifact])
        for changes in ({'encoding': 'hex'}, {'encoding': None}, {'content': '***'},
                        {'content': 'AAAA'}, {'content': 'é'}, {'extra': True}):
            with self.subTest(changes=changes), self.assertRaises(ArtifactError):
                validate_artifacts([{**artifact, **changes}])
        with patch.dict(RUNTIME['limits'], artifact_bytes=8), \
             patch('popot_agents.artifacts.base64.b64decode') as decode:
            with self.assertRaises(ArtifactError):
                validate_artifacts([{**artifact, 'content': 'A' * 100}])
            decode.assert_not_called()

    def test_subprocess_export_does_not_forward_arbitrary_error_output(self):
        from popot_agents import tools
        for output in (b'PRIVATE_DATA', b'{"artifact_error":"PRIVATE_DATA"}',
                       b'{"artifact_error":"byte_limit","minimum":"PRIVATE_DATA"}'):
            with self.subTest(output=output), patch.object(tools.subprocess, 'run', return_value=
                    subprocess.CompletedProcess([], 2, stdout=output, stderr=b'PRIVATE_DATA')):
                with self.assertRaises(tools.ToolExecutionError) as caught:
                    tools._file_action('export_artifacts', {})
                self.assertNotIn('PRIVATE_DATA', str(caught.exception))

    def test_export_preserves_patch_bytes_and_ignores_other_workspace_files(self):
        from popot_agents.artifacts import collect_artifacts
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(collect_artifacts(root), [])
            (root / 'artifacts').mkdir()
            content = 'diff --git a/check.py b/check.py\r\n+print("проверка")\r\n'
            data = content.encode()
            (root / 'artifacts' / 'fix.patch').write_bytes(data)
            (root / '.env').write_text('PRIVATE_DATA')
            self.assertEqual(collect_artifacts(root), [{'name': 'fix.patch', 'content': content,
                'sha256': hashlib.sha256(data).hexdigest()}])

    def test_unsafe_or_incomplete_exports_fail_without_a_truncated_success(self):
        from popot_agents.artifacts import ArtifactError, MAX_ARTIFACTS, collect_artifacts
        from popot_agents.runtime_config import RUNTIME
        for kind in ('directory_link', 'file_link', 'directory', 'large', 'many', 'hidden', 'fifo'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                outside = root / 'private'
                outside.write_text('PRIVATE_DATA')
                target = root / 'artifacts'
                if kind == 'directory_link': target.symlink_to(root, target_is_directory=True)
                else:
                    target.mkdir()
                    path = target / 'fix.patch'
                    if kind == 'file_link': path.symlink_to(outside)
                    elif kind == 'directory': path.mkdir()
                    elif kind == 'large': path.write_bytes(b'x' * (RUNTIME['limits']['tool_output_chars'] + 1))
                    elif kind == 'many':
                        for index in range(MAX_ARTIFACTS + 1):
                            (target / f'{index}.patch').write_text('x')
                    elif kind == 'hidden': (target / '.env').write_text('PRIVATE_DATA')
                    elif kind == 'fifo': os.mkfifo(path)
                with self.assertRaises(ArtifactError) as caught:
                    collect_artifacts(root)
                self.assertNotIn('PRIVATE_DATA', str(caught.exception))

    def test_validator_rejects_corrupted_content_and_duplicate_names(self):
        from popot_agents.artifacts import ArtifactError, MAX_ARTIFACTS, validate_artifacts
        from popot_agents.runtime_config import RUNTIME
        artifact = {'name': 'fix.patch', 'content': 'patch',
                    'sha256': hashlib.sha256(b'patch').hexdigest()}
        self.assertEqual(validate_artifacts([artifact]), [artifact])
        large = 'x' * (RUNTIME['limits']['tool_output_chars'] + 1)
        too_many = [{**artifact, 'name': f'fix-{index}.patch'} for index in range(MAX_ARTIFACTS + 1)]
        for invalid in ([{**artifact, 'content': 'changed'}], [artifact, artifact],
                        [{**artifact, 'name': '../private'}], too_many,
                        [{**artifact, 'content': large, 'sha256': hashlib.sha256(large.encode()).hexdigest()}]):
            with self.subTest(invalid=invalid), self.assertRaises(ArtifactError):
                validate_artifacts(invalid)

    def test_file_worker_exports_exact_contents_through_its_protocol(self):
        from popot_agents.worker import file_worker
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'artifacts').mkdir()
            (root / 'artifacts' / 'fix.patch').write_bytes(b'patch\r\n')
            output = io.StringIO()
            with patch.object(file_worker, 'WORKSPACE_ROOT', root), \
                 patch('sys.argv', ['file_worker.py', 'export_artifacts']), \
                 patch('sys.stdin', io.StringIO('{}')), patch('sys.stdout', output):
                file_worker.main()
            artifact = json.loads(output.getvalue())[0]
            self.assertEqual(artifact['content'], 'patch\r\n')
            self.assertEqual(artifact['sha256'], hashlib.sha256(b'patch\r\n').hexdigest())

    def test_export_wrapper_honors_deadline_and_reports_incomplete_transport(self):
        from popot_agents import tools
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'artifacts').mkdir()
            with patch.object(tools, 'WORKSPACE_ROOT', root):
                with patch.object(tools, '_file_action', return_value='[]') as action:
                    self.assertEqual(tools.export_artifacts(timeout_seconds=3), [])
                    self.assertEqual(action.call_args.args, ('export_artifacts', {}, 3))
                for error in (OSError('PRIVATE_DATA'), ValueError('PRIVATE_DATA'),
                              subprocess.TimeoutExpired('export', 3)):
                    with self.subTest(error=type(error).__name__), \
                         patch.object(tools, '_file_action', side_effect=error):
                        with self.assertRaises(tools.ToolExecutionError) as caught:
                            tools.export_artifacts(timeout_seconds=3)
                        self.assertNotIn('PRIVATE_DATA', str(caught.exception))
                        self.assertEqual('timed out' in str(caught.exception), isinstance(error, subprocess.TimeoutExpired))


class ArtifactBudgetTests(unittest.TestCase):
    def test_combined_text_bytes_count_towards_the_single_artifact_budget(self):
        import hashlib
        from unittest.mock import patch
        from popot_agents.artifacts import ArtifactError, validate_artifacts
        from popot_agents.runtime_config import RUNTIME
        artifacts = [{'name': 'a.txt', 'content': 'abc',
                      'sha256': hashlib.sha256(b'abc').hexdigest()},
                     {'name': 'b.txt', 'content': 'def',
                      'sha256': hashlib.sha256(b'def').hexdigest()}]
        with patch.dict(RUNTIME['limits'], artifact_bytes=5, tool_output_chars=100):
            with self.assertRaises(ArtifactError) as caught:
                validate_artifacts(artifacts)
        self.assertEqual(caught.exception.code, 'total_byte_limit')


def test_file_worker_returns_received_checkout(monkeypatch, capsys):
    import io
    import sys
    from popot_agents import repository_handoff
    from popot_agents.worker import file_worker

    payload = {'revision': 'a' * 40, 'content': 'fixture'}
    def receive(arguments):
        assert arguments == payload
        return '/workspace/checkout'
    monkeypatch.setattr(sys, 'argv', ['file_worker', 'receive_repository'])
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(repository_handoff, 'receive_repository', receive)
    file_worker.main()
    assert json.loads(capsys.readouterr().out) == '/workspace/checkout'


def test_file_worker_reports_git_failure_separately(monkeypatch):
    import subprocess
    import pytest
    from popot_agents.artifacts import ArtifactError
    from popot_agents import repository_handoff
    from popot_agents.worker import file_worker

    def fail(*_args):
        raise subprocess.CalledProcessError(1, ['git', 'bundle'])
    monkeypatch.setattr(repository_handoff, 'export_repository', fail)
    with pytest.raises(ArtifactError) as failure:
        file_worker._export('export_repository', {'path': '.'})
    assert failure.value.code == 'repository_git_failed'
