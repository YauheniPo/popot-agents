"""Read the final tool result from the MCP event stream."""
import json


def tool_result(lines):
    reply = None
    for line in lines:
        # Drain the transport even after the reply so a late curl failure wins.
        if reply is not None or not line.startswith('data: '):
            continue
        try:
            message = json.loads(line[6:])
        except ValueError:
            continue
        if isinstance(message, dict) and message.get('id') == 1:
            reply = message
    if reply is None:
        raise SystemExit('MCP returned no final result')
    if reply.get('error') or reply.get('result', {}).get('isError'):
        raise SystemExit('MCP tool returned an error; see the response above')
    return reply['result']
