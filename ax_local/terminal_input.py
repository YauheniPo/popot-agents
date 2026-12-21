"""Interactive client for the AX private workflow socket. No MCP approval tool."""
import json
import re
import subprocess
import sys
import time

PAUSED_MESSAGE = 'Задача остаётся на паузе.'

# The socket is private to the AX API container. No new HTTP endpoint or credentials.
_BRIDGE = """
import os, socket, sys
with socket.socket(socket.AF_UNIX) as client:
    client.settimeout(15)
    client.connect(os.environ['AX_TERMINAL_SOCKET'])
    client.sendall(sys.stdin.buffer.read())
    with client.makefile('rb') as reply:
        sys.stdout.buffer.write(reply.read(8 * 1024 * 1024))
"""


def request(root, **fields):
    payload = json.dumps({'worker': root, **fields}) + '\n'
    result = subprocess.run(['docker', 'exec', '-i', 'popot-ax-local-api-1', 'python', '-c', _BRIDGE],
                            input=payload, text=True, capture_output=True, timeout=20, check=True)
    status, data = json.loads(result.stdout)
    if status not in (200, 202):
        raise ValueError(f'AX {status}')
    return data


def show(text):
    # Never render control sequences or invisible direction overrides from a repository.
    print(''.join(c for c in text if c.isprintable() or c == '\n'), file=sys.stderr, flush=True)


def identify(card):
    show('Задача · ' + (card.get('taskTitle') or 'название недоступно'))
    show('Основная сессия · ' + card['root'])


def ask(card, terminal):  # NOSONAR (S3776)
    identify(card)
    answers = {}
    for item in card['questions']:
        show(f"Сессия исполнителя · {item['requester']} · {item['role']}")
        show('Вопрос · ' + item['question'])
        choices = item.get('options', [])
        for i, option in enumerate(choices, 1):
            show(f'{i}. {option}')
        show('Введите номер или свой ответ. Для буквального ответа начните с =. '
             '0 или Enter — отложить всю группу. Не вводите секреты.')
        while True:
            text = terminal.readline().strip()
            if text in ('', '0'):
                return None
            if choices and text.isdecimal():
                if text not in {str(i) for i in range(1, len(choices) + 1)}:
                    show('Такого варианта нет. Для числового ответа используйте =число.')
                    continue
                text = choices[int(text) - 1]
            elif text.startswith('='):
                text = text[1:].strip()
            if text and len(text) <= 4000 and '\x00' not in text:
                answers[item['id']] = text
                break
            show('Введите от 1 до 4000 символов.')
    return answers


def _show_patch(card, item, send):
    patch = send(card['root'], run=card['run'], diff=item['id']).get('patch')
    if patch:
        show('Git diff от агента\n' + '\n'.join('  │ ' + line.expandtabs(4) for line in patch.splitlines()))
    else:
        show('Полный diff недоступен. Проверьте коммиты перед подтверждением.')
    show('Публикация на паузе. Введите номер для подтверждения или 0 для выхода.')


def choose(card, terminal, send=request):  # NOSONAR (S3776)
    options = [item for item in card['publications'] if item['state'] in ('pending_approval', 'approved')
               and item.get('requestedRun', card['run']) == card['run']]
    if not options or not card['canContinue']:
        show('Нет доступных операций для подтверждения.')
        return None
    if not card.get('checks'):
        show('В журнале нет проверок для этой ревизии.')
    for check in card.get('checks', []):
        show(f'Проверка · {check}')
    for number, item in enumerate(options, 1):
        if preview := item.get('preview'):
            show('Сводка изменений от агента\n' + '\n'.join('  │ ' + line for line in preview.splitlines()))
        show(f"{number}. {item['action']} · {item['repo']} → {item['target']}\n   SHA {item['sha']}")
        if item.get('requester'):
            show('   Сессия исполнителя · ' + item['requester'])
        if item.get('digest'):
            show('   SHA-256 параметров ' + item['digest'])
        if item['state'] == 'approved':
            show('   Уже одобрено. Выбор только продолжит задачу.')
        elif item['action'] == 'push':
            show(f'   d{number} — посмотреть diff без подтверждения')
    identify(card)
    show('Введите номер, чтобы разрешить одну попытку и продолжить задачу. Возможны платные запросы.\n'
         '0 или Enter — оставить на паузе.')
    while True:
        choice = terminal.readline().strip()
        if choice in ('', '0'):
            return None
        for i, op in enumerate(options, 1):
            if str(i) == choice:
                return op
            if choice == f'd{i}' and op['action'] == 'push' and op['state'] == 'pending_approval':
                _show_patch(card, op, send)
                break
        else:
            show('Нет такого номера. Введите номер операции или 0.')


def show_blockers(rows):
    seen = set()
    # The planner may repeat a child's errors. Attribute them to the child first.
    for row in [*rows[1:], rows[0]]:
        if row['status'] not in ('blocked', 'failed'):
            continue
        if row is not rows[0]:
            show(' · '.join(filter(None, (row['role'], row.get('id'), row.get('reason') or row['status']))))
        for error in row.get('errors', []):
            if row is rows[0] and error in seen:
                continue
            show(f"{row['role']} · {' '.join(error.split())}")
            seen.add(error)


def confirm_resume(card, terminal):
    identify(card)
    for item in card.get('remaining', []):
        show('Осталось · ' + ' '.join(item.split()))
    show('1. Продолжить исходную задачу с новым бюджетом. Возможны платные запросы. '
         'Права не меняются.\n0 или Enter — оставить на паузе.')
    while True:
        choice = terminal.readline().strip()
        if choice in ('', '0', '1'):
            return choice == '1'
        show('Введите 1 для продолжения или 0 для выхода.')


def follow(root, run, terminal, send=request):  # NOSONAR (S3776)
    """Wait outside the worker budget. Never retry a write after losing a reply."""
    previous = None
    starting = False
    while True:
        card = send(root)
        if card['root'] != root or (run and card['run'] != run and card.get('resumedFrom') != run):
            show('Запуск сменился. Ответ не отправлен.')
            return 1
        if run != card['run']:
            starting = False
        run = card['run']
        rows = card['rows']
        status, reason = rows[0]['status'], rows[0].get('reason')
        state = (run, [(row['role'], row['status']) for row in rows],
                 [(p['action'], p['sha'][:12], p['state']) for p in card['publications']])
        if state != previous:
            show(f'AX · {root} · {run}\n' + ' · '.join(' '.join(r) for r in state[1]))
            for op in state[2]:
                show(' '.join(op))
            if any(op[2] == 'unknown' for op in state[2]):
                show('Результат записи пока не подтверждён. Не повторяйте её вручную.')
            previous = state
        if starting and card.get('requestFailed'):
            code = card.get('requestStatus')
            if code is None:
                show('AX не получил полный ответ API. Проверьте состояние запуска перед повтором.')
            else:
                detail = {409: 'Проверьте текущий запуск и ожидающие вопросы.',
                          429: 'Дождитесь свободного места для запуска.',
                          502: 'Проверьте журнал исполнителя AX.',
                          503: 'Проверьте доступность исполнителя и восстановление сессии AX.'}
                show(f'AX не смог возобновить задачу (HTTP {code}). ' +
                     detail.get(code, 'Проверьте журнал API AX.'))
            return 1
        if card['pending'] or status in ('running', 'waiting_for_network'):
            time.sleep(5)
            continue
        if starting:
            show('Новый запуск не подтверждён. Повторной отправки не будет.')
            return 1
        if reason == 'user_input_required' and card['canContinue']:
            answers = ask(card, terminal)
            if not answers:
                show(PAUSED_MESSAGE)
                return 2
            if send(root, resume=run, answers=answers).get('status') != 'accepted':
                return 1
            starting = True
            show('AX принял ответы. Ожидаю продолжения.')
            continue
        if reason != 'publication_approval_required':
            show(f"Task {root} · {status} · {reason or ''}\n{card.get('answer') or ''}")
            if status in ('blocked', 'failed'):
                show_blockers(rows)
            if status not in ('blocked', 'failed') or not card['canContinue'] or reason == 'user_input_required':
                return 0 if status == 'completed' else 1
            if not confirm_resume(card, terminal):
                show(PAUSED_MESSAGE)
                return 2
        else:
            item = choose(card, terminal, send)
            if not item:
                show(PAUSED_MESSAGE)
                return 2
            if item['state'] == 'pending_approval':
                expected = {'base': item['base']} if 'base' in item else {}
                if send(root, run=run, approve=item['id'], **expected).get('status') != 'approved':
                    return 1
                show('Разрешение записано. Публикацию ещё нужно проверить.')
        if send(root, resume=run).get('status') != 'accepted':
            return 1
        starting = True
        show('AX принял запрос на продолжение.')


def main(root, run, terminal):
    if not re.fullmatch('[a-f0-9]{16}', root) or (run and not re.fullmatch('[a-f0-9]{32}', run)):
        sys.exit('Ожидается ID корневой сессии AX и, при наличии, ID запуска.')
    show(f'Вернуться к задаче из корня проекта · bash ax_local/run-mcp-task.sh --respond {root}')
    if not terminal.isatty() or not sys.stderr.isatty():
        show('Нужен интерактивный терминал. Ответ не отправлен.')
        return 2
    try:
        return follow(root, run, terminal)
    except KeyboardInterrupt:
        show('Просмотр остановлен. Уже принятые действия AX сохраняются.')
        return 130
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        show(f'Не удалось проверить ответ AX ({type(exc).__name__}). Проверьте состояние командой выше.')
        return 1


if __name__ == '__main__':
    if sys.argv[1] == '--pending':
        try:
            rows = request('pending')
        except (OSError, ValueError, subprocess.SubprocessError):
            sys.exit('Не удалось получить список задач AX.')
        for row in rows:
            show(f"{row['root']} · {row['role']} · {row['reason']} · {row['taskTitle']}")
        show('bash ax_local/run-mcp-task.sh --respond ROOT_SESSION_ID' if rows else 'Нет задач, ожидающих решения.')
    else:
        sys.exit(main(sys.argv[1], None, sys.stdin))
