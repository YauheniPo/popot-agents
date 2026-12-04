"""Choose a retained AX root before issuing an idempotent MCP task request."""
import json
import subprocess
import sys


def tool_result(lines):
    for line in lines:
        if not line.startswith('data: '):
            continue
        try:
            message = json.loads(line[6:])
        except ValueError:
            continue
        if message.get('id') == 1:
            if message.get('error') or message.get('result', {}).get('isError'):
                raise SystemExit('MCP tool returned an error; see the response above')
            return message['result']
    raise SystemExit('MCP returned no final result')


def select_session(payload, curl_args, interactive):
    args = payload['params']['arguments']
    if 'github.com/' not in args['task'].lower() or '/pull/' not in args['task'].lower():
        return
    lookup = {'task': args['task']}
    if args.get('role'):
        lookup['role'] = args['role']
    req = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
           'params': {'name': 'list_chats', 'arguments': lookup}}
    # Use explicit argument list to prevent Command Argument Injection (S8705)
    result = subprocess.run(curl_args, input=json.dumps(req), stdout=subprocess.PIPE,
                            encoding='utf-8', check=True)
    response = tool_result(result.stdout.split('\n'))
    matches = json.loads(response['content'][0]['text'])['sessions']
    if not matches:
        return
    print('Сохранённые сессии по этому PR:', file=sys.stderr)
    for index, row in enumerate(matches, 1):
        print(f"{index}. {row['sessionId']}  {row['updatedAt']}  "
              f"SHA {(row.get('revision') or 'неизвестен')[:12]}", file=sys.stderr)
        for step in row['remaining_work']:
            print('   ' + step, file=sys.stderr)
    if not interactive:
        print('Повторите команду с SESSION_ID=<id> или NEW_SESSION=true.', file=sys.stderr)
        raise SystemExit(2)
    print('Введите номер сессии или 0 для новой: ', end='', file=sys.stderr, flush=True)
    with open(3, encoding='utf-8', closefd=False) as terminal:
        choice = terminal.readline().strip()
    if choice == '0':
        return
    if choice not in {str(i) for i in range(1, len(matches) + 1)}:
        raise SystemExit('Выбор отменён.')
    args['sessionId'] = matches[int(choice) - 1]['sessionId']
    args.pop('role', None)


if __name__ == '__main__':
    payload = json.load(sys.stdin)
    select_session(payload, sys.argv[2:], sys.argv[1] == 'interactive')
    print(json.dumps(payload))
