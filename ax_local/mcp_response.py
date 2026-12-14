"""Read the final tool result from the MCP event stream."""
import json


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
