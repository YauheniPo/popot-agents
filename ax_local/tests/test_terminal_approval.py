"""Public terminal contract, with no paid requests or GitHub writes."""
import io
import json
import os
import pty
import subprocess
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from ax_local.terminal_input import follow

ROOT = 'a' * 16
RUN = 'b' * 32
NEXT = 'd' * 32
SCRIPT = Path(__file__).resolve().parents[1] / 'run-mcp-task.sh'
OP = {'action': 'push', 'target': 'feature', 'sha': 'c' * 40, 'repo': 'sample/app',
      'id': 'e' * 64, 'state': 'pending_approval', 'preview': 'lib/a.py | 2 +-\x1b[2J'}
CARD = {'root': ROOT, 'run': RUN, 'canContinue': True, 'pending': False, 'publications': [OP],
        'rows': [{'role': 'planner', 'status': 'blocked', 'reason': 'publication_approval_required'}],
        'checks': ['81 passed']}
DONE = {**CARD, 'run': NEXT, 'resumedFrom': RUN, 'canContinue': False,
        'publications': [{**OP, 'state': 'confirmed'}],
        'rows': [{'role': 'planner', 'status': 'completed'}], 'answer': 'Finished'}


def test_terminal_approves_once_then_follows_without_replaying(capsys):
    send = Mock(side_effect=[CARD, {'status': 'approved'}, {'status': 'accepted'}, DONE])
    assert follow(ROOT, RUN, io.StringIO('1\n'), send) == 0
    assert send.call_args_list == [call(ROOT), call(ROOT, run=RUN, approve=OP['id']),
                                    call(ROOT, resume=RUN), call(ROOT)]
    out = capsys.readouterr().err
    for visible in ('lib/a.py', OP['sha'], 'sample/app', '81 passed', 'feature', 'Finished', 'confirmed'):
        assert visible in out
    assert '\x1b' not in out


@pytest.mark.parametrize('reply', ['', '0\n', '\n', 'yes\n'])
def test_terminal_never_defaults_to_approval(reply):
    send = Mock(return_value=CARD)
    assert follow(ROOT, RUN, io.StringIO(reply), send) != 0
    send.assert_called_once_with(ROOT)


def test_different_run_cannot_be_approved():
    send = Mock(return_value={**CARD, 'run': NEXT})
    assert follow(ROOT, RUN, io.StringIO('1\n'), send) != 0
    send.assert_called_once_with(ROOT)


def test_approved_after_interruption_only_needs_continue():
    approved = {**CARD, 'publications': [{**OP, 'state': 'approved'}]}
    send = Mock(side_effect=[approved, {'status': 'accepted'}, DONE])
    assert follow(ROOT, RUN, io.StringIO('1\n'), send) == 0
    assert send.call_args_list == [call(ROOT), call(ROOT, resume=RUN), call(ROOT)]


def test_launcher_separates_tty_approval_from_piped_task(tmp_path):
    payload = {'sessionId': ROOT, 'inputRunId': RUN, 'outcome': {'status': 'blocked',
               'reason': 'publication_approval_required'}}
    response = {'id': 1, 'result': {'content': [{'type': 'text', 'text': json.dumps(payload)}]}}
    curl = tmp_path / 'curl'
    curl.write_text('#!/bin/sh\ncat >/dev/null\n' + "echo 'data: " + json.dumps(response) + "'\n")
    curl.chmod(0o755)
    docker = tmp_path / 'docker'
    docker.write_text("""#!/usr/bin/env python3
import json,sys
data=json.load(sys.stdin)
assert 'approve' not in data and 'resume' not in data
print(json.dumps([200, """ + repr(CARD) + """]))
""")
    docker.chmod(0o755)
    env = {**os.environ, 'TASK': '', 'CALL_ID': 'fixture', 'PATH': str(tmp_path)+os.pathsep+os.environ['PATH']}
    run = subprocess.run(['bash', str(SCRIPT)], input='1\n', env=env, text=True, capture_output=True, timeout=10, check=False)
    assert run.returncode != 0
    assert '--respond ' + ROOT in run.stderr
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(['bash', str(SCRIPT)], stdin=slave, stderr=slave, stdout=subprocess.PIPE,
                                env={**env, 'TASK': 'fixture'})
        os.write(master, b'0\n')
        proc.communicate(timeout=10)
        assert proc.returncode != 0
        assert OP['sha'].encode() in os.read(master, 8192)
    finally:
        os.close(slave)
        os.close(master)


def test_new_revision_requires_a_new_human_choice():
    changed = {**OP, 'sha': 'f' * 40, 'id': '5' * 64, 'requestedRun': NEXT}
    following = {**CARD, 'run': NEXT, 'resumedFrom': RUN, 'publications': [
        {**OP, 'requestedRun': RUN, 'state': 'confirmed'}, changed]}
    send = Mock(side_effect=[CARD, {'status': 'approved'}, {'status': 'accepted'}, following])
    assert follow(ROOT, RUN, io.StringIO('1\n0\n'), send) == 2
    assert send.call_args_list == [call(ROOT), call(ROOT, run=RUN, approve=OP['id']),
                                    call(ROOT, resume=RUN), call(ROOT)]


def test_lost_approval_reply_cannot_cause_an_automatic_resume_or_retry():
    send = Mock(side_effect=[CARD, TimeoutError()])
    with pytest.raises(TimeoutError):
        follow(ROOT, RUN, io.StringIO('1\n'), send)
    assert send.call_args_list == [call(ROOT), call(ROOT, run=RUN, approve=OP['id'])]


def test_terminal_does_not_repeat_an_unknown_write():
    unknown = {**CARD, 'publications': [{**OP, 'state': 'unknown'}]}
    send = Mock(return_value=unknown)
    assert follow(ROOT, RUN, io.StringIO('1\n'), send) != 0
    send.assert_called_once_with(ROOT)


def test_approval_prompt_shows_task_and_both_sessions_after_preview(capsys):
    child = '9' * 16
    card = {**CARD, 'taskTitle': 'Проверить сборку', 'publications': [{**OP, 'requester': child}]}
    assert follow(ROOT, None, io.StringIO('0\n'), Mock(return_value=card)) == 2
    prompt = capsys.readouterr().err.split('lib/a.py')[-1].split('Введите номер')[0]
    assert 'Задача · Проверить сборку' in prompt
    assert 'Основная сессия · ' + ROOT in prompt
    assert 'Сессия исполнителя · ' + child in prompt


def test_multiple_roles_share_one_prompt_and_replies_cannot_approve_publication(capsys):
    items = [{'id': 'q1', 'requester': ROOT, 'role': 'planner', 'question': 'Язык?', 'options': ['EN', 'RU']},
             {'id': 'q2', 'requester': 'b'*16, 'role': 'writer', 'question': 'Формат?', 'options': []}]
    card = {**CARD, 'taskTitle': 'Отчёт', 'questions': items,
            'rows': [{'role': 'planner', 'status': 'blocked', 'reason': 'user_input_required'}]}
    send = Mock(side_effect=[card, {'status': 'accepted'}, DONE])
    assert follow(ROOT, RUN, io.StringIO('9\n2\nСвободный текст\n'), send) == 0
    assert send.call_args_list == [call(ROOT), call(ROOT, resume=RUN, answers={'q1': 'RU', 'q2': 'Свободный текст'}),
                                   call(ROOT)]
    out = capsys.readouterr().err
    assert 'Язык?' in out
    assert 'Формат?' in out
    assert 'Отчёт' in out
    assert 'b'*16 in out
    send = Mock(return_value=card)
    assert follow(ROOT, RUN, io.StringIO('1\n\n'), send) == 2
    send.assert_called_once_with(ROOT)


def test_terminal_shows_child_diagnosis_without_offering_an_uncertain_write(capsys):
    child = {'role': 'backend_engineer', 'status': 'blocked', 'reason': 'publication_uncertain',
             'errors': ['Push reply lost. Verify the remote revision on Continue.']}
    card = {**CARD, 'rows': [{**CARD['rows'][0], 'reason': 'publication_uncertain'}, child],
            'publications': [{**OP, 'state': 'unknown'}]}
    send = Mock(return_value=card)
    assert follow(ROOT, RUN, io.StringIO('\n'), send) == 2
    send.assert_called_once_with(ROOT)
    assert child['errors'][0] in capsys.readouterr().err


def test_terminal_reports_blocked_child_after_confirmed_push_without_retry(capsys):
    child = {'id': 'f' * 16, 'role': 'implementer', 'status': 'blocked', 'reason': 'inspection_loop',
             'errors': ['Loop detected after 15 rounds.', 'Artifact export failed.']}
    other = {**child, 'id': '1' * 16, 'status': 'completed', 'errors': ['Unrelated report']}
    card = {**CARD, 'rows': [{**CARD['rows'][0], 'reason': 'delegated_task_blocked'}, child, other],
            'publications': [{**OP, 'state': 'confirmed'}], 'answer': ''}
    send = Mock(return_value=card)
    assert follow(ROOT, RUN, io.StringIO('\n'), send) == 2
    send.assert_called_once_with(ROOT)
    out = capsys.readouterr().err
    for visible in ('confirmed', 'delegated_task_blocked', child['id'], child['reason'], *child['errors']):
        assert visible in out
    assert 'Unrelated report' not in out


@pytest.mark.parametrize('reason', ['workflow_no_progress', 'network_wait_expired',
                                    'model_rate_limited', 'delegated_task_blocked', 'publication_uncertain'])
def test_manual_resume_without_approval_or_replay(reason, capsys):
    card = {**CARD, 'taskTitle': 'Build a sample', 'publications': [{**OP, 'state': 'unknown'}],
            'rows': [{'role': 'planner', 'status': 'blocked', 'reason': reason}],
            'remaining': ['Check previous results']}
    send = Mock(side_effect=[card, {'status': 'accepted'}, DONE])
    assert follow(ROOT, RUN, io.StringIO('1\n'), send) == 0
    assert send.call_args_list == [call(ROOT), call(ROOT, resume=RUN), call(ROOT)]
    text = capsys.readouterr().err
    assert all(item in text for item in (reason, ROOT, 'Check previous results', 'Build a sample'))


@pytest.mark.parametrize('answer', ['\n', '0\n', 'yes\n', ''])
def test_manual_resume_requires_explicit_choice(answer):
    card = {**CARD, 'rows': [{'role': 'planner', 'status': 'failed', 'reason': 'model_request_failed'}]}
    send = Mock(return_value=card)
    assert follow(ROOT, RUN, io.StringIO(answer), send) == 2
    send.assert_called_once_with(ROOT)


@pytest.mark.parametrize('status,detail', [(409, 'HTTP 409'), (503, 'HTTP 503'), (None, 'ответ API')])
def test_manual_resume_reports_failure_without_replaying(status, detail, capsys):
    card = {**CARD, 'rows': [{'role': 'planner', 'status': 'blocked', 'reason': 'delegated_task_blocked'}]}
    send = Mock(side_effect=[card, {'status': 'accepted'}, dict(card, requestFailed=True, requestStatus=status)])
    assert follow(ROOT, RUN, io.StringIO('1\n'), send) == 1
    assert send.call_args_list == [call(ROOT), call(ROOT, resume=RUN), call(ROOT)]
    assert detail in capsys.readouterr().err


def test_diff_only_uses_the_private_request_and_waits_for_an_explicit_action(capsys):
    send = Mock(side_effect=[CARD, {'patch': '+\x1b[31mnew\u202e\n1\n'}, {'patch': None}])
    assert follow(ROOT, RUN, io.StringIO('d1\nd1\n0\n'), send) == 2
    assert send.call_args_list == [call(ROOT), call(ROOT, run=RUN, diff=OP['id']),
                                    call(ROOT, run=RUN, diff=OP['id'])]
    output = capsys.readouterr().err
    assert 'new' in output
    assert '\x1b' not in output
    assert '\u202e' not in output
    assert 'Полный diff недоступен' in output


def test_merge_approval_has_no_push_diff_option(capsys):
    merge = {**OP, 'action': 'merge'}
    send = Mock(return_value={**CARD, 'publications': [merge]})
    assert follow(ROOT, RUN, io.StringIO('0\n'), send) == 2
    assert 'd1' not in capsys.readouterr().err
