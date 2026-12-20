"""Private Pi transport. Only the worker can reach providers and execute tools."""

import json
import os
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


_BRIDGE = Path(__file__).with_name('pi') / 'bridge.mjs'
_NODE = shutil.which('node')
_IPC_TIMEOUT = 10
_MAX_FRAME = 32 * 1024 * 1024


@dataclass(frozen=True)
class ModelRequest:
    model: str
    schemas: list
    history: list
    guidance: list
    final: bool
    strip_reasoning: bool
    compacted: bool

    def frame(self, committed):
        reset = self.compacted or not committed or committed > len(self.history)
        # The bridge schedules named calls. AX sends the full schemas to the provider.
        tools = [{'name': f['name'], 'description': f.get('description', '')}
                 for f in (schema['function'] for schema in self.schemas)]
        return {'model': self.model, 'tools': tools,
                'history' if reset else 'append': self.history if reset else self.history[committed:],
                'guidance': self.guidance, 'final': self.final, 'stripReasoning': self.strip_reasoning}


@dataclass(frozen=True)
class ModelReply:
    message: dict
    finish_reason: str | None
    usage: dict | None
    parallel: bool = False


class _BridgeError(RuntimeError):
    pass


def _read(stream):
    try:
        line = stream.readline(_MAX_FRAME)
        if not line.endswith(b'\n'):
            raise _BridgeError('Pi stopped responding before the turn settled')
        command = json.loads(line)
        if not isinstance(command, dict):
            raise _BridgeError('Invalid Pi command')
        return command
    except (OSError, ValueError) as exc:
        raise _BridgeError('Pi command could not be read') from exc


def _send(connection, payload):
    try:
        connection.sendall(json.dumps(payload, allow_nan=False).encode() + b'\n')
    except (OSError, ValueError) as exc:
        raise _BridgeError('Pi response could not be delivered') from exc


def _tool_commands(stream, pending, parallel):
    # Pi invokes an entire parallel batch before consuming any results.
    # Validate all its callbacks before allowing any speculative local read.
    commands = []
    for call in reversed(pending):
        command = _read(stream)
        if (command.get('action') != 'tool' or command.get('id') != call['id']
                or command.get('name') != call['function']['name']
                or parallel and command.get('rejected') is not False):
            raise _BridgeError('Pi requested an unexpected tool')
        commands.append(command)
        if not parallel:
            break
    return list(reversed(commands))


def _drive(turn, connection, deadline):  # NOSONAR (S3776)
    number = committed = 0
    expected = 'prepare'
    current = None
    pending = []
    commands = []
    parallel = False
    with connection.makefile('rb') as stream:
        while True:
            connection.settimeout(max(0.1, min(_IPC_TIMEOUT, deadline - time.monotonic())))
            if expected == 'tool' and not commands:
                commands = _tool_commands(stream, pending, parallel)
            command = commands.pop() if commands else _read(stream)
            action = command.get('action')
            if action != expected:
                raise _BridgeError('Pi requested an action out of order')
            try:
                if action == 'prepare':
                    number += 1
                    current = turn(number)
                    result = next(current)
                elif action == 'model':
                    if not isinstance(command.get('messages'), list):
                        raise _BridgeError('Pi omitted the model context')
                    result = current.send(command['messages'])
                elif action == 'tool':
                    # Authorize the original provider payload, never input supplied
                    # or coerced by the bridge. Consume this call exactly once.
                    call = pending.pop()
                    result = current.send((call, command.get('rejected') is not False))
                else:
                    result = current.send(None)
            except StopIteration as completed:
                if completed.value is None and action == 'finish':
                    expected = 'prepare'
                    _send(connection, {'settled': True})
                    continue
                # A lost shutdown notification cannot invalidate a saved result.
                try:
                    _send(connection, {'done': True})
                except _BridgeError:
                    connection.close()
                return completed.value
            if isinstance(result, ModelRequest):
                expected = 'model'
                _send(connection, result.frame(committed))
                committed = len(result.history)
            elif isinstance(result, ModelReply):
                pending = list(reversed(result.message.get('tool_calls') or []))
                expected = 'tool' if pending else 'finish'
                parallel = result.parallel
                committed += 1 + len(pending)
                _send(connection, {'message': result.message, 'finishReason': result.finish_reason,
                                   'usage': result.usage, 'parallel': parallel})
            elif action == 'tool' and isinstance(result, str):
                expected = 'tool' if pending else 'finish'
                _send(connection, {'output': result})
            else:
                raise _BridgeError('Pi and the worker disagreed on the next action')


def run_pi(turn, deadline, on_interruption):
    try:
        if not _NODE:
            raise _BridgeError('Pi requires Node.js in the worker image')
        connection, child = socket.socketpair()
        with connection, child:
            try:
                process = subprocess.Popen([_NODE, str(_BRIDGE)], cwd=_BRIDGE.parent,
                    env={'PATH': os.defpath}, stdin=child, stdout=child, stderr=subprocess.DEVNULL)
            except OSError as exc:
                raise _BridgeError('Pi process could not start') from exc
            child.close()
            try:
                return _drive(turn, connection, deadline)
            finally:
                connection.close()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    except _BridgeError as exc:
        return on_interruption(str(exc))
