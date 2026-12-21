"""Final coverage gaps for PR-103 entry points."""
import runpy
import sys
from unittest.mock import patch

import pytest


def test_cache_cleanup_main_guard(monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['cache_cleanup', '--help'])
    with pytest.raises(SystemExit) as stopped:
        runpy.run_module('ax_local.cluster.cache_cleanup', run_name='__main__', alter_sys=True)
    assert stopped.value.code == 0


def test_terminal_show_blockers_skips_duplicate_root_errors():
    from ax_local import terminal_input

    root = {'role': 'backend_engineer', 'status': 'blocked', 'errors': ['dup', 'dup']}
    child = {'role': 'qa_engineer', 'status': 'blocked', 'errors': ['err']}
    with patch.object(terminal_input, 'show') as show:
        terminal_input.show_blockers([root, child])
    shown = [call.args[0] for call in show.call_args_list]
    assert any('err' in text for text in shown)
    assert sum(text.count('dup') for text in shown) == 1
