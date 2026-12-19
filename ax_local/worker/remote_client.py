"""Run one JSON request against the existing Unix-socket chat process in an AX actor."""

import json
import os
import socket
import sys
from popot_agents.progress import is_progress_message
from popot_agents.runtime_config import RUNTIME

RESPONSE_PREFIX = "POPOT_AX_RESPONSE:"
PROGRESS_PREFIX = "POPOT_AX_PROGRESS:"


def call(data: str) -> dict:
    payload = json.loads(data)
    if not isinstance(payload, dict):
        raise ValueError("request must be a JSON object")
    socket_path = os.getenv("HARNESS_SOCKET_PATH", "/run/popot/chat.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(float(os.getenv("HARNESS_TURN_TIMEOUT_SECONDS", "180")) + 10)
        connection.connect(socket_path)
        connection.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        with connection.makefile('rb') as reader:
            while True:
                line = reader.readline(8 * 1024 * 1024 + 1)
                if not line or not line.endswith(b'\n'):
                    raise RuntimeError("AX chat worker closed the connection or response is too large")
                result = json.loads(line)
                if isinstance(result, dict) and 'progress' in result:
                    if payload.get('progress') is True and is_progress_message(result['progress']):
                        print(PROGRESS_PREFIX + json.dumps(result['progress'], ensure_ascii=False), flush=True)
                    continue
                return result


def main(stream) -> None:
    limit = RUNTIME['limits']['socket_message_bytes']
    request = stream.readline(limit + 1)
    if len(request) > limit or not request.endswith(b'\n'):
        raise ValueError("incomplete or oversized AX request")
    result = call(request.decode('utf-8'))
    print(RESPONSE_PREFIX + json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main(sys.stdin.buffer)
