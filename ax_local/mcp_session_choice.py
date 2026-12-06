"""Choose a retained AX root before issuing an idempotent MCP task request."""
import json
import os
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


def lookup_request(payload):
    args = payload['params']['arguments']
    task = args['task'].lower()
    if 'github.com/' not in task or '/pull/' not in task:
        return None
    lookup = {'task': args['task']}
    if args.get('role'):
        lookup['role'] = args['role']
    return {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'list_chats', 'arguments': lookup}}


def select_session(payload, response_lines, terminal):
    response = tool_result(response_lines)
    matches = json.loads(response['content'][0]['text'])['sessions']
    if not matches:
        return
    print('Сохранённые сессии по этому PR:', file=sys.stderr)
    for index, row in enumerate(matches, 1):
        print(f"{index}. {row['sessionId']}  {row['updatedAt']}  "
              f"SHA {(row.get('revision') or 'неизвестен')[:12]}", file=sys.stderr)
        for step in row['remaining_work']:
            print('   ' + step, file=sys.stderr)
    if terminal is None:
        print('Повторите команду с SESSION_ID=<id> или NEW_SESSION=true.', file=sys.stderr)
        raise SystemExit(2)
    print('Введите номер сессии или 0 для новой: ', end='', file=sys.stderr, flush=True)
    choice = terminal.readline().strip()
    if choice == '0':
        return
    if choice not in {str(i) for i in range(1, len(matches) + 1)}:
        raise SystemExit('Выбор отменён.')
    args = payload['params']['arguments']
    args['sessionId'] = matches[int(choice) - 1]['sessionId']
    args.pop('role', None)


if __name__ == '__main__':
    payload = json.load(sys.stdin)
    mode = sys.argv[1]
    if mode == 'lookup':
        lookup = lookup_request(payload)
        if lookup is not None:
            print(json.dumps(lookup))
    else:
        with os.fdopen(3, encoding='utf-8') as terminal, os.fdopen(4, encoding='utf-8') as response:
            # SSE framing uses LF, so Unicode separators remain in the JSON body.
            select_session(payload, response, terminal if mode == 'interactive' else None)
        print(json.dumps(payload))
