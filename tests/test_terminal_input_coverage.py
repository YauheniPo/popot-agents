"""Coverage for interactive terminal prompts and follow loops."""
import json
import runpy
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ax_local import terminal_input as ti


ROOT = 'a' * 16
RUN = 'b' * 32


def _card(**overrides):
    card = {
        'root': ROOT, 'run': RUN, 'taskTitle': 'title',
        'rows': [{'role': 'parent', 'status': 'completed'}],
        'publications': [], 'pending': False, 'canContinue': True,
        'questions': [], 'checks': [],
    }
    card.update(overrides)
    return card


class _Terminal:
    def __init__(self, *replies):
        self.replies = list(replies)
    def readline(self):
        return self.replies.pop(0) if self.replies else ''
    def isatty(self):
        return True


def test_request_response_and_error(monkeypatch):
    run = Mock(return_value=SimpleNamespace(stdout=json.dumps([200, {'ok': True}])))
    monkeypatch.setattr(ti.subprocess, 'run', run)
    assert ti.request('root', answer='yes') == {'ok': True}
    assert run.call_args.kwargs['input'] == '{"worker": "root", "answer": "yes"}\n'

    monkeypatch.setattr(ti.subprocess, 'run',
                        Mock(return_value=SimpleNamespace(stdout=json.dumps([202, {'queued': True}]))))
    assert ti.request('root') == {'queued': True}
    monkeypatch.setattr(ti.subprocess, 'run',
                        Mock(return_value=SimpleNamespace(stdout=json.dumps([500, {}]))))
    with pytest.raises(ValueError, match='AX 500'):
        ti.request('root')


def test_ask_rejects_invalid_then_accepts():
    card = {'root': ROOT, 'taskTitle': 't', 'questions': [
        {'requester': 'r', 'role': 'role', 'question': 'q', 'id': 'q1', 'options': []}]}
    terminal = _Terminal('x' * 4001 + '\n', 'answer\n')
    assert ti.ask(card, terminal) == {'q1': 'answer'}
    assert ti.ask(card, _Terminal('= 42\n')) == {'q1': '42'}


def test_choose_without_preview_and_with_digest(capsys):
    card = {'root': ROOT, 'taskTitle': 't', 'run': RUN, 'canContinue': True, 'checks': [],
            'publications': [{'state': 'pending_approval', 'action': 'push', 'repo': 'o/r',
                              'target': 'main', 'sha': ROOT, 'digest': 'd' * 64}]}
    terminal = _Terminal('1\n')
    selected = ti.choose(card, terminal)
    assert selected['action'] == 'push'
    output = capsys.readouterr().err
    assert 'SHA-256' in output


def test_follow_starting_error_and_unchanged_state(monkeypatch):
    monkeypatch.setattr(ti.time, 'sleep', Mock())
    monkeypatch.setattr(ti, 'ask', Mock(return_value={'q1': 'a'}))
    cards = iter([
        _card(rows=[{'role': 'parent', 'status': 'completed'}], pending=True,
              canContinue=True, questions=[{'id': 'q1'}], reason=None) if False else None,
    ])
    # User input accepted then next card reports resume failure while starting.
    first = _card(rows=[{'role': 'parent', 'status': 'waiting', 'reason': 'user_input_required'}],
                  canContinue=True, pending=True)
    first['rows'][0]['status'] = 'waiting'
    # Trigger user input branch despite pending flag by using pending False and reason path.
    user_input = _card(rows=[{'role': 'parent', 'status': 'completed'}], pending=False,
                       canContinue=True)
    user_input['rows'][0]['reason'] = 'user_input_required'
    # Follow reads reason from rows[0]; top-level card fields are used for pending/canContinue.
    user_input['rows'][0]['status'] = 'completed'
    # reason is read from rows[0]['reason'].
    calls = []

    def send(root, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return user_input
        if kwargs.get('answers'):
            return {'status': 'accepted'}
        if kwargs.get('resume') and kwargs.get('answers') is None and len(calls) == 2:
            return {'status': 'accepted'}
        return _card(rows=[{'role': 'parent', 'status': 'completed'}], requestFailed=True)

    # Simplify: directly drive a user input answer whose response is accepted, then requestFailed.
    seq = []
    def send_request_failed(root, **kwargs):
        seq.append(kwargs)
        if len(seq) == 1:
            return user_input
        if len(seq) == 2:
            return {'status': 'accepted'}
        return _card(rows=[{'role': 'parent', 'status': 'completed'}], requestFailed=True)

    calls.clear()
    assert ti.follow(ROOT, RUN, _Terminal(), send_request_failed) == 1
    assert len(seq) == 3

    # Rejected answer response returns 1 immediately.
    responses = iter([user_input, {'status': 'rejected'}])
    assert ti.follow(ROOT, RUN, _Terminal(), lambda *a, **k: next(responses)) == 1

    # starting=True on a settled card without requestFailed also returns 1.
    responses = iter([user_input, {'status': 'accepted'},
                      _card(rows=[{'role': 'parent', 'status': 'completed'}], pending=False)])
    assert ti.follow(ROOT, RUN, _Terminal(), lambda *a, **k: next(responses)) == 1

    # Same visible state skips the repeated header and finishes normally.
    settled = _card(pending=False)
    pending_same = _card(pending=True)
    responses = iter([pending_same, settled])
    assert ti.follow(ROOT, RUN, _Terminal(), lambda *a, **k: next(responses)) == 0


def test_follow_approval_errors_and_publication_uncertain(monkeypatch):
    item = {'id': 'op1', 'state': 'pending_approval', 'action': 'push', 'repo': 'o/r',
            'target': 'main', 'sha': ROOT, 'requestedRun': RUN}
    card = _card(rows=[{'role': 'parent', 'status': 'completed',
                        'reason': 'publication_approval_required'}],
                 publications=[item], canContinue=True)
    card['rows'][0]['status'] = 'completed'
    card['rows'][0]['reason'] = 'publication_approval_required'
    monkeypatch.setattr(ti, 'choose', Mock(return_value=item))

    # Approval response rejected.
    responses = iter([card, {'status': 'pending'}])
    assert ti.follow(ROOT, RUN, _Terminal(), lambda *a, **k: next(responses)) == 1

    # Approved operation: resume response rejected.
    approved = {**item, 'state': 'approved'}
    monkeypatch.setattr(ti, 'choose', Mock(return_value=approved))
    responses = iter([card, {'status': 'failed'}])
    assert ti.follow(ROOT, RUN, _Terminal(), lambda *a, **k: next(responses)) == 1

    # Publication uncertainty: non-matching row skipped, matching errors shown, completed -> 0.
    uncertain = _card(rows=[
        {'role': 'parent', 'status': 'completed', 'reason': 'publication_uncertain'},
        {'role': 'child', 'status': 'completed', 'reason': 'other'},
    ])
    assert ti.follow(ROOT, RUN, _Terminal(), lambda *a, **k: uncertain) == 0


def test_main_validation_tty_interrupt_and_errors(monkeypatch, capsys):
    terminal = _Terminal()
    with pytest.raises(SystemExit):
        ti.main('bad', None, terminal)

    fake_stderr = SimpleNamespace(isatty=lambda: True, write=lambda s: None, flush=lambda: None)
    monkeypatch.setattr(ti.sys, 'stderr', fake_stderr)
    terminal = _Terminal()
    monkeypatch.setattr(terminal, 'isatty', lambda: False)
    assert ti.main(ROOT, None, terminal) == 2

    terminal = _Terminal()
    monkeypatch.setattr(ti, 'follow', Mock(return_value=7))
    assert ti.main(ROOT, RUN, terminal) == 7
    monkeypatch.setattr(ti, 'follow', Mock(side_effect=KeyboardInterrupt))
    assert ti.main(ROOT, RUN, terminal) == 130
    monkeypatch.setattr(ti, 'follow', Mock(side_effect=OSError('down')))
    assert ti.main(ROOT, RUN, terminal) == 1
    with pytest.raises(SystemExit):
        ti.main('bad', 'bad-run', terminal)


def test_script_main_pending_and_direct_branches(monkeypatch, capsys):
    script = ti.__file__
    rows = [{'root': ROOT, 'role': 'parent', 'reason': 'user_input_required', 'taskTitle': 't'}]
    proc = SimpleNamespace(stdout=json.dumps([200, rows]))
    monkeypatch.setattr(subprocess, 'run', Mock(return_value=proc))
    monkeypatch.setattr(sys, 'argv', [script, '--pending'])
    runpy.run_path(script, run_name='__main__')
    assert ROOT in capsys.readouterr().err

    monkeypatch.setattr(subprocess, 'run', Mock(return_value=SimpleNamespace(stdout=json.dumps([200, []]))))
    runpy.run_path(script, run_name='__main__')
    assert 'Нет задач, ожидающих решения.' in capsys.readouterr().err

    monkeypatch.setattr(subprocess, 'run', Mock(side_effect=OSError('down')))
    with pytest.raises(SystemExit):
        runpy.run_path(script, run_name='__main__')

    fake_stderr = SimpleNamespace(isatty=lambda: False, write=lambda s: None, flush=lambda: None)
    monkeypatch.setattr(ti.sys, 'stderr', fake_stderr)
    monkeypatch.setattr(sys, 'stdin', _Terminal())
    monkeypatch.setattr(sys, 'argv', [script, ROOT])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(script, run_name='__main__')
    assert exc.value.code == 2


def test_terminal_show_blockers_skips_duplicate_root_errors():
    from ax_local import terminal_input

    root = {'role': 'backend_engineer', 'status': 'blocked', 'errors': ['dup', 'dup']}
    child = {'role': 'qa_engineer', 'status': 'blocked', 'errors': ['err']}
    with patch.object(terminal_input, 'show') as show:
        terminal_input.show_blockers([root, child])
    shown = [call.args[0] for call in show.call_args_list]
    assert any('err' in text for text in shown)
    assert sum(text.count('dup') for text in shown) == 1
