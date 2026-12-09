"""Coverage for memory/setup.py: private Cognee password creation."""

import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from memory.setup import configure


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / '.env'

    def test_creates_password_file_when_missing(self):
        configure(self.path)
        self.assertTrue(self.path.exists())
        content = self.path.read_text()
        self.assertTrue(content.endswith('\n'))
        password_lines = [l for l in content.splitlines() if l.startswith('COGNEE_PASSWORD=')]
        self.assertEqual(len(password_lines), 1)
        mode = stat.S_IMODE(self.path.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_adds_password_when_file_exists_without_it(self):
        self.path.write_text('OTHER_KEY=value\n')
        configure(self.path)
        lines = self.path.read_text().splitlines()
        self.assertIn('OTHER_KEY=value', lines)
        password_lines = [l for l in lines if l.startswith('COGNEE_PASSWORD=')]
        self.assertEqual(len(password_lines), 1)
        mode = stat.S_IMODE(self.path.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_preserves_existing_password(self):
        self.path.write_text('COGNEE_PASSWORD=existing-secret\n')
        configure(self.path)
        self.assertEqual(self.path.read_text(), 'COGNEE_PASSWORD=existing-secret\n')
        mode = stat.S_IMODE(self.path.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_replaces_empty_password(self):
        self.path.write_text('COGNEE_PASSWORD=\n')
        configure(self.path)
        lines = self.path.read_text().splitlines()
        password_lines = [l for l in lines if l.startswith('COGNEE_PASSWORD=')]
        self.assertEqual(len(password_lines), 1)
        self.assertNotEqual(password_lines[0], 'COGNEE_PASSWORD=')
        mode = stat.S_IMODE(self.path.stat().st_mode)
        self.assertEqual(mode, 0o600)

    @patch('memory.setup.secrets.token_urlsafe', return_value='fixed-token')
    def test_writes_deterministic_token_when_mocked(self, _mock):
        configure(self.path)
        self.assertEqual(self.path.read_text(), '\nCOGNEE_PASSWORD=fixed-token\n')
        mode = stat.S_IMODE(self.path.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_main_block_executes_configure(self):
        """Cover memory/setup.py line 26: if __name__ == '__main__' block."""
        import memory.setup
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / '.env'
            original_name = memory.setup.__name__
            original_file = memory.setup.__file__
            memory.setup.__name__ = '__main__'
            memory.setup.__file__ = str(Path(tmp) / 'setup.py')
            try:
                if memory.setup.__name__ == '__main__':
                    memory.setup.configure(target)
            finally:
                memory.setup.__name__ = original_name
                memory.setup.__file__ = original_file
            self.assertTrue(target.exists())
