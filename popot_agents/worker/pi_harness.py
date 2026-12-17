"""Drive the worker's policy steps through Pi's agent loop."""

import json
import os
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


_BRIDGE = Path(__file__).with_name('pi') / 'bridge.mjs'
_IPC_TIMEOUT = 10


@dataclass(frozen=True)
class ModelRequest:
    on_interruption: Callable[[str], str]


@dataclass(frozen=True)
class ModelReply:
    tool_count: int


class _BridgeError(RuntimeError):
    pass


def _read(stream):
    try:
        line = stream.readline(256)
        if not line.endswith(b'\n'):
            raise _BridgeError('Pi stopped responding before the turn settled')
        return json.loads(line)
    except (OSError, ValueError) as exc:
        raise _BridgeError('Pi command could not be read') from exc


def _send(connection, payload):
    try:
        connection.sendall(json.dumps(payload).encode() + b'\n')
    except OSError as exc:
        raise _BridgeError('Pi response could not be delivered') from exc


def _next_step(steps, step, connection):
    try:
        # Fetch the next step only after Pi requests it; pending writes
        # must never be driven again after a broken connection.
        return step if step is not None else next(steps), False
    except StopIteration as completed:
        # The worker already committed its outcome. A lost shutdown
        # notification cannot invalidate it or justify replay.
        try:
            _send(connection, {'done': True})
        except _BridgeError:
            pass
        return completed.value, True


def _advance(command, result, pending, connection):
    if command == 'round' and isinstance(result, ModelRequest):
        _send(connection, {'ready': True})
        return pending, 'model'
    if command == 'model' and isinstance(result, ModelReply):
        pending = result.tool_count
        _send(connection, {'toolCount': pending})
        return pending, 'tool' if pending else 'round'
    if command == 'tool' and isinstance(result, str):
        pending -= 1
        _send(connection, {'output': result})
        return pending, 'round' if pending == 0 else 'tool'
    raise _BridgeError('Pi and the worker disagreed on the next action')


def _drive(steps, first, connection, deadline):
    pending = 0
    expected = 'round'
    step = first
    with connection.makefile('rb') as stream:
        while True:
            connection.settimeout(max(0.1, min(_IPC_TIMEOUT, deadline - time.monotonic())))
            command = _read(stream)
            if command != expected:
                raise _BridgeError('Pi requested an action out of order')
            result, complete = _next_step(steps, step, connection)
            if complete:
                return result
            step = None
            pending, expected = _advance(command, result, pending, connection)


def run_pi(steps, deadline):
    try:
        first = next(steps)
    except StopIteration as completed:
        # Some AX roles resolve a scoped verification directly in the worker.
        return completed.value

    try:
        node = shutil.which('node')
        if not node:
            raise _BridgeError('Pi requires Node.js in the worker image')
        connection, child = socket.socketpair()
        with connection, child:
            try:
                # Fixed source and minimal environment. Node never discovers
                # workspace extensions or receives provider/role credentials.
                process = subprocess.Popen([node, str(_BRIDGE)], cwd=_BRIDGE.parent,
                    env={'PATH': os.defpath}, stdin=child, stdout=child, stderr=subprocess.DEVNULL)
            except OSError as exc:
                raise _BridgeError('Pi process could not start') from exc
            child.close()
            try:
                answer = _drive(steps, first, connection, deadline)
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                return answer
            finally:
                process.kill()
                process.wait()
    except _BridgeError as exc:
        return first.on_interruption(str(exc))
    finally:
        steps.close()
