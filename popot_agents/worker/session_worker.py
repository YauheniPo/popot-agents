"""One long-lived conversation process inside one Docker chat container."""

import asyncio
import hashlib
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import time
import traceback

from .agent_worker import run_harness
from .context import REPOSITORY_HANDOFF_PREFIX
from .pi_session import NetworkSetupUnavailable, run_session
from .mcp_client import DiscoveryCache, probe_github
from popot_agents.runtime_config import RUNTIME
from popot_agents.progress import emit_progress, trace_event, observe_progress, is_progress_message, redact_text, worker_model_scope
from popot_agents.skills import prepare_role_config


SOCKET_PATH = os.getenv("HARNESS_SOCKET_PATH", "/workspace/chat.sock")
MAX_HISTORY_BYTES = RUNTIME["limits"]["history_bytes"]


@worker_model_scope()
def _trace(event: str, **fields) -> None:
    trace_event(event, **fields)


class Conversation:
    def __init__(self, answer):
        self.answer = answer
        self.messages = []

    @worker_model_scope()
    def ask(self, message: str, *, timeout_seconds: float | None = None, run_context=None) -> str:
        if not isinstance(message, str) or not message.strip() \
                or len(message) > RUNTIME["limits"]["message_chars"]:
            raise ValueError(f"message must be a nonempty string up to {RUNTIME['limits']['message_chars']} characters")
        candidate = self.messages + [{"role": "user", "content": message.strip()}]
        if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) > MAX_HISTORY_BYTES:
            raise ValueError("chat history is full; start a new chat")
        turn = len(self.messages) // 2 + 1
        started_at = time.monotonic()
        _trace("turn_started", turn=turn)
        try:
            options = {} if timeout_seconds is None else {'timeout_seconds':timeout_seconds}
            if run_context is not None:
                options['run_context'] = run_context
            answer = self.answer(candidate, **options)
            if not isinstance(answer, str) or not answer.strip():
                raise RuntimeError("harness returned an empty answer")
            completed = candidate + [{"role": "assistant", "content": answer}]
            if len(json.dumps(completed, ensure_ascii=False).encode("utf-8")) > MAX_HISTORY_BYTES:
                raise ValueError("chat history is full; start a new chat")
            self.messages = completed
        except Exception as exc:
            _trace("turn_failed", turn=turn, error_type=type(exc).__name__,
                   elapsed_seconds=round(time.monotonic() - started_at, 1))
            raise
        _trace("turn_completed", turn=turn, answer_chars=len(answer),
               elapsed_seconds=round(time.monotonic() - started_at, 1))
        return answer

    def restore(self, messages: list[dict[str, str]]) -> None:
        if not isinstance(messages, list) or len(messages) % 2:
            raise ValueError("invalid chat history")
        for index, item in enumerate(messages):
            expected = "user" if index % 2 == 0 else "assistant"
            if (not isinstance(item, dict) or item.get("role") != expected
                    or not isinstance(item.get("content"), str)):
                raise ValueError("invalid chat history")
        if len(json.dumps(messages, ensure_ascii=False).encode("utf-8")) > MAX_HISTORY_BYTES:
            raise ValueError("chat history is full")
        self.messages = [dict(item) for item in messages]


def answer_with_cli(messages: list[dict[str, str]], instructions: str = "", *,
                    timeout_seconds: float | None = None) -> str:
    if len(messages) == 1:
        prompt = messages[0]["content"]
    else:
        prompt = "\n\n".join(
            f"{item['role'].capitalize()}: {item['content']}" for item in messages
        ) + "\n\nAssistant:"
    if instructions:
        prompt = f"Instructions: {instructions}\n\n{prompt}"
    return (run_harness(prompt) if timeout_seconds is None else
            run_harness(prompt, timeout_seconds=timeout_seconds))


def _valid_request_id(value):
    return isinstance(value, str) and re.fullmatch(r'[a-f0-9]{32}', value) is not None


def _read_payload(stream):
    payload = json.loads(stream.readline(RUNTIME["limits"]["socket_message_bytes"]))
    if not isinstance(payload, dict):
        raise ValueError("JSON object is required")
    return payload


def _prepare_bundle(role_config, base_instructions, payload):
    turn_timeout = payload.get('timeout_seconds')
    role_config['instructions'] = base_instructions
    bundle = payload.get('repository_bundle')
    if bundle is None:
        return turn_timeout
    from popot_agents.tools import _file_action
    prepared_at = time.monotonic()
    path = json.loads(_file_action('receive_repository', bundle, turn_timeout))
    if turn_timeout is not None:
        turn_timeout -= time.monotonic() - prepared_at
        if turn_timeout <= 0:
            raise TimeoutError('Repository preparation exhausted turn deadline before model execution')
    preparation = (f'In your own checkout of the assigned repository, fetch base commit '
        f'{bundle["base_revision"]} from its remote, then git fetch {path} HEAD and '
        f'git checkout {bundle["revision"]}. This is an incremental bundle; do not clone it alone.'
        if bundle.get('base_revision') else f'Clone {path} into your own checkout.')
    role_config['instructions'] = base_instructions + (
        f'\n{REPOSITORY_HANDOFF_PREFIX}{preparation} '
        f'Expected HEAD: {bundle["revision"]}; bundle SHA-256: {bundle["sha256"]}. '
        'Read git rev-parse HEAD there and verify the original commit. Keep probes and logs outside the checkout.')
    return turn_timeout


def _emit_loaded_skills(role_config):
    if role_config.get("_loaded_skills"):
        emit_progress("skills_loaded", skills=role_config["_loaded_skills"],
                      prompt_sha256=role_config.get("_skills_prompt_sha256", ""))


def _add_result_details(result, payload, harness_state):
    if payload.get('result_details') is not True:
        return
    result['outcome'] = harness_state.get('outcome', {
        'status': 'completed', 'reason': 'answer_returned'})
    result['interventionIds'] = harness_state.get('intervention_ids', [])
    feedback = harness_state.pop('harness2_feedback', None)
    if feedback and result['outcome']['status'] == 'completed':
        result['harness2_feedback'] = feedback
    if result['outcome']['status'] in {'partial', 'blocked', 'failed'}:
        result['checkpoint'] = harness_state


class _WorkerSession:
    def __init__(self, role_config, extra_tools, use_pi):
        self.role_config = role_config
        self.base_instructions = role_config.get('instructions', '')
        self.extra_tools = extra_tools
        self.harness_state = {}
        self.discovery_cache = DiscoveryCache()
        self.http_mode = use_pi or os.getenv("HARNESS_SESSION_MODE") == "http"
        self.conversation = Conversation(self._answer)
        self.last_reply = None

    def _answer(self, messages, **options):
        if self.http_mode:
            return run_session(messages, self.role_config, extra_tools=self.extra_tools,
                            state=self.harness_state, discovery_cache=self.discovery_cache, **options)
        return answer_with_cli(messages, self.role_config.get("instructions", ""), **options)


class _SessionHandler(socketserver.StreamRequestHandler):
    session = None

    def handle(self):
        cache = {}
        try:
            payload = _read_payload(self.rfile)
            result = self._dispatch(payload, cache)
            if result is None:
                return
        except NetworkSetupUnavailable as exc:
            result = {'network_setup_pause': exc.args[0] if exc.args else True}
        except subprocess.TimeoutExpired:
            _trace("worker_error", error_type="TimeoutExpired")
            # The subprocess may already have changed external state. Return
            # the cause without exposing its command or replaying the turn.
            result = {"error": "Worker operation timed out (TimeoutExpired); "
                      "reconcile partial effects before retrying",
                      "error_type": "TimeoutExpired"}
        except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
            _trace("worker_error", error_type=type(exc).__name__)
            result = {"error": str(exc)}
            if isinstance(exc, (TypeError, KeyError)):
                frame = traceback.extract_tb(exc.__traceback__)[-1]
                result["error_type"] = type(exc).__name__
                result["error"] = (f"{type(exc).__name__}: {redact_text(str(exc))[:160]} "
                                   f"({os.path.basename(frame.filename)}:{frame.lineno} in {frame.name})")
        reply = (json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8")
        if cache:
            # Save immutable bytes before delivery: a lost observer cannot
            # turn an already executed request into another execution.
            self.session.last_reply = (cache['request_id'], cache['fingerprint'], reply)
        try:
            self.wfile.write(reply)
        except OSError:
            pass  # The response remains available to a reconnecting client.

    def _dispatch(self, payload, cache):
        action = payload.get("action")
        if action == "ping":
            return {"status": "ok"}
        if action == 'probe_github':
            return asyncio.run(probe_github(self.session.role_config['mcpServers']['github']))
        if action == "message":
            return self._message(payload, cache)
        if action == 'recover':
            return self._recover(payload)
        if action == "restore":
            return self._restore(payload)
        return {"error": "unknown action"}

    def _notify(self, message):
        try:
            self.wfile.write((json.dumps({'progress': message}, ensure_ascii=False) + '\n').encode())
            self.wfile.flush()
        except OSError:
            pass  # A disconnected observer must not stop agent work.

    def _message(self, payload, cache):
        request_id = payload.get('request_id')
        if 'request_id' in payload and not _valid_request_id(request_id):
            raise ValueError('invalid worker request ID')
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        session = self.session
        if request_id and session.last_reply and session.last_reply[0] == request_id:
            if session.last_reply[1] != fingerprint:
                raise ValueError('worker request ID was already used with different input')
            self.wfile.write(session.last_reply[2])
            return None
        session.last_reply = None
        if request_id is not None:
            cache.update(request_id=request_id, fingerprint=fingerprint)
        turn_timeout = _prepare_bundle(session.role_config, session.base_instructions, payload)
        observer = self._notify if payload.get('progress') is True else None
        with observe_progress(observer):
            _emit_loaded_skills(session.role_config)
            result = {"answer": session.conversation.ask(payload.get("message"),
                      timeout_seconds=turn_timeout,
                      run_context=payload.get('run_context') if session.http_mode else None)}
            _add_result_details(result, payload, session.harness_state)
            if result.get('outcome', {}).get('reason') == 'waiting_for_network':
                session.conversation.messages = session.conversation.messages[:-2]
        return result

    def _recover(self, payload):
        request_id = payload.get('request_id')
        if not _valid_request_id(request_id):
            raise ValueError('invalid worker request ID')
        if self.session.last_reply and self.session.last_reply[0] == request_id:
            self.wfile.write(self.session.last_reply[2])
            return None
        return {'error': 'Worker result is unavailable; reconcile effects before retrying',
                'error_type': 'RecoveryUnavailable'}

    def _restore(self, payload):
        checkpoint = payload.get('checkpoint', {})
        if not isinstance(checkpoint, dict) or len(json.dumps(checkpoint, ensure_ascii=False).encode()) > MAX_HISTORY_BYTES:
            raise ValueError('invalid harness checkpoint')
        session = self.session
        session.conversation.restore(payload.get("messages"))
        session.harness_state.clear()
        session.harness_state.update(checkpoint)
        session.last_reply = None
        _trace("session_restored", turns=len(session.conversation.messages) // 2)
        return {"status": "ok"}


def serve(*, extra_tools: dict | None = None, use_pi: bool = False) -> None:
    role_config = prepare_role_config(json.loads(os.getenv("HARNESS_ROLE_JSON", "{}")),
        include_references=not use_pi and os.getenv("HARNESS_SESSION_MODE") != "http")
    session = _WorkerSession(role_config, extra_tools, use_pi)
    handler = type('Handler', (_SessionHandler,), {'session': session})
    with socketserver.UnixStreamServer(SOCKET_PATH, handler) as server:
        _trace("worker_ready", session_mode="pi" if session.http_mode else "cli")
        server.serve_forever()


def client(action: str) -> None:
    payload = {"action": action}
    if action in {"message", "restore"}:
        payload.update(json.load(sys.stdin))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(SOCKET_PATH)
        connection.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        with connection.makefile('rb') as reader:
            while True:
                line = reader.readline(8 * 1024 * 1024 + 1)
                if not line or not line.endswith(b'\n'):
                    raise RuntimeError("chat worker closed the connection or response is too large")
                result = json.loads(line)
                if isinstance(result, dict) and 'progress' in result:
                    if payload.get('progress') is True and is_progress_message(result['progress']):
                        print(json.dumps(result, ensure_ascii=False), flush=True)
                    continue
                print(json.dumps(result, ensure_ascii=False), flush=True)
                return


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in {"serve", "ping", "message", "restore"}:
        raise SystemExit("usage: session_worker.py serve|ping|message|restore")
    if sys.argv[1] == "serve":
        serve()
    else:
        client(sys.argv[1])
