"""Non-export file actions keep working after the artifacts branch was added."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from popot_agents.worker import file_worker
from popot_agents import tools


class FileWorkerReadTests(unittest.TestCase):
    def test_empty_directory_is_explicit_not_a_silent_listing_header(self):
        with tempfile.TemporaryDirectory() as directory:
            content = self.read(Path(directory), '.')
            self.assertIn('(empty directory)', content)

    def read(self, root, path, **options):
        output = io.StringIO()
        with patch.object(file_worker, 'WORKSPACE_ROOT', root), \
                patch.object(tools, 'WORKSPACE_ROOT', root), \
                patch('sys.argv', ['file_worker.py', 'read']), \
                patch('sys.stdin', io.StringIO(json.dumps({'path': path, **options}))), \
                patch('sys.stdout', output):
            file_worker.main()
        return output.getvalue()

    def test_batch_keeps_line_numbers_and_isolates_decode_errors_and_long_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'source').write_bytes('first\r\n\r\nпривет\nlast'.encode())
            (root / 'long').write_text('x' * tools.MAX_TOOL_OUTPUT + '\nnext')
            (root / 'binary').write_bytes(b'\xff')
            files = [{'path': 'source', 'start_line': 2, 'end_line': 3},
                     {'path': 'source', 'start_line': 7}, {'path': 'binary'},
                     {'path': 'long'}, {'path': 'long', 'start_line': 2}]
            output = io.StringIO()
            with patch.object(tools, 'WORKSPACE_ROOT', root), \
                    patch('sys.argv', ['file_worker.py', 'read_files']), \
                    patch('sys.stdin', io.StringIO(json.dumps({'files': files}))), \
                    patch('sys.stdout', output):
                file_worker.main()
            rows = json.loads(output.getvalue())['files']
            self.assertEqual(rows[0]['lines'], ['', 'привет'])
            self.assertEqual(rows[1]['lines'], [])
            self.assertEqual(rows[2]['error'], 'UnicodeDecodeError')
            self.assertTrue(rows[3]['truncated'])
            self.assertEqual(rows[4]['lines'], ['next'])

    def test_read_workspace_root_lists_names_without_reading_file_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'source').mkdir()
            (root / 'note.txt').write_text('private file content', encoding='utf-8')
            for path in ('.', str(root)):
                with self.subTest(path=path):
                    content = self.read(root, path)
                    self.assertIn('Directory listing:', content)
                    self.assertIn('source/', content)
                    self.assertIn('note.txt', content)
                    self.assertNotIn('private file content', content)

    def test_directory_listing_paginates_with_existing_character_offsets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'source').mkdir()
            for i in range(30):
                (root / 'source' / ('file-' + str(i) + '.txt')).touch()
            full = self.read(root, 'source')
            offset, pages = 0, []
            while offset < len(full):
                page = self.read(root, 'source', offset=offset, limit=40)
                pages.append(page.split('\n[output truncated;', 1)[0])
                if offset + 40 < len(full):
                    self.assertIn('read_file offset=' + str(offset + 40), page)
                offset += 40
            self.assertEqual(''.join(pages), full)

    def test_directory_listing_does_not_follow_external_symlinks(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            root = Path(directory)
            (Path(outside) / 'secret.txt').write_text('outside secret')
            (root / 'external').symlink_to(outside, target_is_directory=True)
            self.assertIn('external@', self.read(root, '.'))
            for path in ('external', '../', outside):
                with self.subTest(path=path), self.assertRaises(tools.ToolInputError):
                    self.read(root, path)

    def test_tool_allows_root_only_for_read_and_gives_actionable_escape_error(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(tools, 'WORKSPACE_ROOT', Path(directory)), \
                patch.object(tools, '_file_action', return_value='Directory listing:') as action:
            tools.execute_tool('read_file', {'path': '.'}, ['read_file'])
            action.assert_called_once()
            action.reset_mock()
            for path in ('.', directory):
                with self.subTest(path=path), self.assertRaises(tools.ToolInputError):
                    tools.execute_tool('write_file', {'path': path, 'content': 'bad'}, ['write_file'])
            with self.assertRaises(tools.ToolInputError) as failure:
                tools.execute_tool('read_file', {'path': '/'}, ['read_file'])
            self.assertIn("read_file path='.'", str(failure.exception))
            action.assert_not_called()

    def test_read_action_returns_file_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'note.txt').write_text('hello', encoding='utf-8')
            output = io.StringIO()
            with patch.object(file_worker, 'WORKSPACE_ROOT', root), \
                    patch.object(file_worker, 'workspace_path', return_value=root / 'note.txt'), \
                    patch('sys.argv', ['file_worker.py', 'read']), \
                    patch('sys.stdin', io.StringIO(json.dumps({'path': 'note.txt'}))), \
                    patch('sys.stdout', output):
                file_worker.main()
            self.assertEqual(output.getvalue(), 'hello')


if __name__ == '__main__':
    unittest.main()
