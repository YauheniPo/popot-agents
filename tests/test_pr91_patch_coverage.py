"""Regression tests for the PR-91 patch hunks that still lacked coverage.

Each test drives a public or module-level seam of the helper and asserts the
observable outcome for the branch it exercises: rejecting a malformed
``coverage run`` command line, a missing executable for the check cache key,
history compaction without a second exchange, an oversized transcript entry,
and undecodable review covered-file payloads.
"""
import json
from pathlib import Path
from unittest import mock

import popot_agents.worker.checks as checks
import popot_agents.worker.context as context
import popot_agents.worker.final_result as final_result
import popot_agents.worker.review_progress as review_progress


def test_full_pytest_rejects_coverage_run_without_module():
    """A coverage run with no module argument is not a full pytest run."""
    assert checks.full_pytest(['coverage', 'run', '-m']) is False


def test_full_pytest_rejects_coverage_run_with_unsupported_option():
    """Only the documented coverage options may precede ``-m``."""
    assert checks.full_pytest(['coverage', 'run', '--bogus', '-m', 'pytest']) is False


def test_check_key_ignores_a_command_that_is_not_on_path():
    """A missing executable yields no cache key, so the check is never served from cache."""
    assert checks._check_key(Path('.'), 'revision', ['definitely-not-a-real-binary'], {'PATH': ''}) is None


def test_check_key_ignores_an_executable_that_disappeared():
    """An executable that cannot be stat-ed yields no cache key."""
    with mock.patch.object(checks.shutil, 'which', return_value='/opt/vanished/pytest'):
        with mock.patch.object(checks, 'Path') as path:
            path.return_value.stat.side_effect = OSError('vanished')

            assert checks._check_key(Path('.'), 'revision', ['pytest'], {'PATH': '/opt/vanished'}) is None


def test_compact_history_keeps_the_budget_when_no_exchange_is_complete():
    """A conversation with fewer than two agent exchanges is left untouched."""
    messages = [{'role': 'user', 'content': 'x' * 2000}]

    assert context.compact_history(messages, lambda text: 'archive.txt', budget_chars=100) == 0
    assert messages == [{'role': 'user', 'content': 'x' * 2000}]


def test_compact_history_keeps_the_revision_receipt_when_archiving():
    """The revision receipt survives even when it is older than the last five observations."""
    messages = [
        {'role': 'system', 'content': 'policy'},
        {'role': 'assistant', 'content': 'y' * 1200},
        {'role': 'tool', 'content': 'z' * 1200},
        {'role': 'tool', 'content': 'w' * 1200},
        {'role': 'assistant', 'content': 'v' * 1200},
        {'role': 'tool', 'content': 'u' * 1200},
    ]
    receipts = [
        {'kind': 'checks', 'revision': 'r1', 'status': 'passed', 'summary': 'ok'},
        {'kind': 'revision', 'revision': 'r2'},
    ]
    saved = []
    original = list(messages)

    def save_output(text):
        saved.append(text)
        return 'archive.txt'

    count = context.compact_history(messages, save_output, budget_chars=1200, receipts=receipts)

    assert count > 0
    assert len(saved) == 1
    assert json.loads(saved[0]) == original[1:4]
    reminder = next(message for message in messages if message['role'] == 'system' and 'Archived conversation history' in message['content'])
    assert '"revision": "r2"' in reminder['content']
    assert messages[-2:] == original[4:6]


def test_bounded_transcript_stops_before_an_entry_that_does_not_fit():
    """An entry larger than the remaining budget ends the transcript instead of overflowing it."""
    transcript = [
        {'call_id': 'old', 'content': 'x' * 4000},
        {'call_id': 'new', 'content': 'small'},
    ]

    bounded = final_result._bounded_transcript(transcript, [], [], 600)

    assert [item.get('call_id') for item in bounded if 'call_id' in item] == ['new']


def test_decode_covered_files_keeps_blank_payloads_unchanged():
    """A blank payload is returned as-is instead of being parsed."""
    assert review_progress._decode_covered_files('   ') == '   '


def test_decode_covered_files_returns_items_once_the_cap_is_exceeded():
    """Decoding stops and returns the collected items when the cap is crossed."""
    payload = json.dumps([f'file{index}.py' for index in range(review_progress.MAX_ITEMS + 1)])

    decoded = review_progress._decode_covered_files(payload)

    assert decoded == [f'file{index}.py' for index in range(review_progress.MAX_ITEMS + 1)]


def test_compact_history_can_keep_more_than_one_recent_exchange():
    messages = [
        {'role': 'system', 'content': 'policy'},
        {'role': 'assistant', 'content': 'a' * 300},
        {'role': 'tool', 'content': 'b' * 300},
        {'role': 'assistant', 'content': 'c' * 300},
        {'role': 'tool', 'content': 'd' * 300},
        {'role': 'assistant', 'content': 'e' * 300},
        {'role': 'tool', 'content': 'f' * 300},
    ]
    before = sum(len(json.dumps(message, ensure_ascii=False)) + 2 for message in messages)
    saved = []

    def save_output(text):
        saved.append(text)
        return 'archive.txt'

    count = context.compact_history(messages, save_output, budget_chars=before - 1)

    assert count == 2
    assert len(json.loads(saved[0])) == 2
    assert [message['content'] for message in messages[2:]] == ['c' * 300, 'd' * 300, 'e' * 300, 'f' * 300]
