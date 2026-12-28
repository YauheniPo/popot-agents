"""AX Task adapter for the existing HTTP chat API."""

from __future__ import annotations

import copy
from contextlib import nullcontext, suppress
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from popot_agents.orchestrator.main import AgentConfigurationError, AgentRunError, AgentResumeError
from popot_agents.role_env import selected_role_env
from popot_agents.runtime_config import RUNTIME, validate_model_parameters
from popot_agents.worker.task_contract import ContractError, model_contract, rate_limit_result
from popot_agents.tools import WEB_TOOLS, expand_local_tools
from popot_agents.workflow_config import worker_turn_seconds
from popot_agents.progress import is_progress_message, emit_progress, progress_observer, redact_text, format_progress
from ax_local.config import AX_CONFIG
from ..worker.remote_client import RESPONSE_PREFIX, PROGRESS_PREFIX
from .model_routes import RouteStream
from .delegation import SESSION_ID_RE
from .worker_queue import WorkerQueue


class AxCommandError(AgentRunError):
    def __init__(self, command, result, secrets=()):
        stderr = redact_text(result.stderr or '')
        for secret in secrets:
            if isinstance(secret, str) and len(secret) >= 4:
                stderr = stderr.replace(secret, '[REDACTED]')
        stderr = stderr[-2000:]
        self.diagnostic = {'command': command, 'exit_code': result.returncode, 'stderr': stderr}
        super().__init__(stderr.splitlines()[-1] if stderr.strip() else 'AX command failed: ' + command)


STREAM_RESPONSE_TOO_LARGE = 'AX worker response is too large'


@dataclass
class _StreamPump:
    process: subprocess.Popen
    deadline: float
    timeout: float
    line_limit: int
    on_progress: object
    request: memoryview
    pending: bytes = b''
    answer: str | None = None
    stderr: bytes = b''


class AxAgentRunner:
    session_mode = "http"
    retain_session_history = True
    queues_worker_start = True

    def __init__(self, image: str, model: str, base_url: str,
                 context: str = AX_CONFIG["context"],
                 proxy_token: str | None = None, model_parameters: dict | None = None,
                 worker_queue: WorkerQueue | None = None,
                 upstream_host: str | None = None, model_provider: str | None = None,
                 tool_mode: bool | None = None) -> None:
        if not re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", image):
            raise ValueError("AX worker image must be pinned by sha256 digest")
        if not context.startswith("kind-") or not re.fullmatch(r"[a-z0-9-]+", context):
            raise ValueError("AX requires a local kind context")
        if not model or not base_url.startswith(("http://", "https://")):
            raise ValueError("a model and HTTP base URL are required")
        self.image = image
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.model_routes = None
        self.model_provider = model_provider
        self.upstream_host = upstream_host
        self.network_probe = None
        self.context = context
        self.snapshot_mode = AX_CONFIG['snapshot_mode']
        self.tool_mode = AX_CONFIG['tool_mode'] if tool_mode is None else tool_mode
        self.proxy_token = proxy_token
        self.web_token: str | None = None
        self.model_parameters = validate_model_parameters(
            {} if model_parameters is None else model_parameters, 'model_parameters')
        self.harness2_environment = {}
        self.harness2_feedback = None
        self.delegation = None
        self.worker_pool = None
        self.worker_queue = worker_queue if worker_queue is not None else WorkerQueue(
            AX_CONFIG['max_workers'], AX_CONFIG['worker_queue_timeout_seconds'])
        self._cleanup_pending = {}
        self._pending_suspensions = {}
        self._next_suspend_check = 0.0
        self._cleanup_lock = threading.RLock()

    @property
    def ownership(self):
        return getattr(self.worker_pool, 'ownership', None)

    def _command_error(self, command, result):
        secrets = [self.proxy_token, self.web_token, *self.harness2_environment.values()]
        if self.delegation:
            for grant in self.delegation.tokens.copy().values():
                secrets.extend((grant.token, grant.probe_token))
        return AxCommandError(command, result, secrets)

    def _run(self, *args: str, input: str | None = None,
             timeout: int = AX_CONFIG["cli_timeout_seconds"],
             allow_failure: bool = False) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(
                ["ax", f"--context={self.context}",
                 f"--atespace={AX_CONFIG['atespace']}", *args], input=input,
                text=True, capture_output=True, timeout=timeout, check=False,
            )
        except FileNotFoundError as exc:
            raise AgentConfigurationError("AX CLI is not installed") from exc
        if result.returncode and not allow_failure:
            raise self._command_error(args[0], result)
        return result

    def gateway_manifest(self, role_config: dict | None = None) -> dict:
        internet = (role_config or {}).get('permissions', {}).get('internet') is True
        proxy = urlsplit(self.base_url)
        ports = [proxy.port or 80]
        if self.delegation:
            ports.append(urlsplit(self.delegation.base_url).port)
        rules = [
            {"http": {"hostnames": [proxy.hostname], "ports": {"numbers": ports}}},
            {"http": {"hostnames": ["popot-cognee.internal"], "ports": {"numbers": [8000]}}},
            {"http": {"hostnames": ["opentelemetry-collector.otel-system.svc.cluster.local"],
                      "ports": {"numbers": [4318]}}},
        ]
        if internet:
            rules.extend([
                {"http": {"hostnames": ["host.docker.internal"], "ports": {"numbers": [6006, 8065]}}},
                {"tlsPassthrough": {"ports": {"numbers": [443]}, "hostnames": AX_CONFIG['https_hosts']}},
            ])
        name = "popot-tools" if internet else "popot-local"
        return {
            "apiVersion": "ax.io/v1alpha1", "kind": "Gateway",
            "metadata": {"name": name, "atespace": AX_CONFIG["atespace"]},
            "spec": {"egress": rules},
        }

    def worker_launch(self, chat_id: str, role_config: dict | None = None) -> dict:
        role_config = role_config or {}
        worker_role = self._worker_role(role_config)
        delegation = role_config.get('_ax_delegation', {})
        root_session_id, call_id = self._delegation_ids(chat_id, role_config, delegation)
        env = {
            "HARNESS_BASE_URL": self.base_url,
            "HARNESS_MODEL": self.model,
            "HARNESS_ROLE_JSON": json.dumps(worker_role, ensure_ascii=False),
            "HARNESS_SESSION_MODE": "http",
            "HARNESS_CHAT_ID": chat_id,
            "HARNESS_SOCKET_PATH": "/run/popot/chat.sock",
            "POPOT_SESSION_SNAPSHOT": self.snapshot_mode,
            "POPOT_RESOURCE_METRICS_URL": "http://opentelemetry-collector.otel-system.svc.cluster.local:4318/v1/metrics",
            "POPOT_RESOURCE_METRICS_TASK": f"popot-chat-{chat_id}",
            "POPOT_RESOURCE_METRICS_ROLE": role_config.get("_ax_role") or "unassigned",
            "POPOT_RESOURCE_METRICS_AGENT": role_config.get("agent") or "unassigned",
            "POPOT_RESOURCE_METRICS_SESSION_ID": chat_id,
            "POPOT_RESOURCE_METRICS_ROOT_SESSION_ID": root_session_id,
            "POPOT_RESOURCE_METRICS_CALL_ID": call_id,
            "PYTHONPATH": "/app",
            "HOME": "/workspace",
            "XDG_CACHE_HOME": "/workspace/.cache",
            "XDG_CONFIG_HOME": "/workspace/.config",
            "HARNESS_TURN_TIMEOUT_SECONDS": str(worker_turn_seconds(
                role_config.get("timeout_seconds", RUNTIME["timeouts"]["turn_seconds"]))),
        }
        self._apply_worker_options(env, chat_id, role_config)
        if self.web_token and WEB_TOOLS.intersection(worker_role.get('tools', [])):
            env['AX_WEB_TOKEN'] = self.web_token
        self._apply_role_env(env, role_config)
        return {"command": ["python", "-u", "-m", "ax_local.worker.entrypoint"], "env": env}

    def _worker_role(self, role_config: dict) -> dict:
        restricted = role_config.get('_ax_harness2_probe') or role_config.get('_ax_delegation', {}).get('consultation')
        if self.tool_mode is False and not restricted:
            role_config = {**role_config, 'tools': expand_local_tools(role_config)}
        if (restricted or not self.web_token or role_config.get('permissions', {}).get('internet') is not True
                or role_config.get('_ax_delegation', {}).get('stage') == 'pr_readiness'):
            if WEB_TOOLS.intersection(role_config.get('tools', [])):
                role_config = {**role_config, 'tools': [t for t in role_config['tools'] if t not in WEB_TOOLS]}
        # Server bookkeeping can exceed AX's 32 KiB per-env-value limit. The
        # worker receives its task/checkpoint over the control socket instead.
        return {key: value for key, value in role_config.items()
                if key not in {'_ax_delegation', '_workflow', '_work_evidence', '_workflow_runs',
                               '_ax_metrics_call_id'}}

    @staticmethod
    def _delegation_ids(chat_id: str, role_config: dict, delegation: dict) -> tuple[str, str]:
        root_session_id = delegation.get('root_session_id', chat_id)
        if not isinstance(root_session_id, str) or not re.fullmatch(SESSION_ID_RE, root_session_id):
            root_session_id = chat_id
        call_id = delegation.get('root_call_id') or role_config.get('_ax_metrics_call_id', '')
        if not isinstance(call_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', call_id):
            call_id = ''
        return root_session_id, call_id

    def _apply_worker_options(self, env: dict, chat_id: str, role_config: dict) -> None:
        if self.model_provider:
            env['HARNESS_MODEL_PROVIDER'] = self.model_provider
        if self.upstream_host:
            env['HARNESS_UPSTREAM_HOST'] = self.upstream_host
        if self.model_parameters:
            env['HARNESS_MODEL_PARAMETERS_JSON'] = json.dumps(self.model_parameters)
        if role_config.get('harness2', {}).get('enabled'):
            env.update(self.harness2_environment)
        if role_config.get("mcpServers") or set(role_config.get("tools", [])) & {
                "bash", "git_clone", "read_file", "write_file", "download_file"}:
            env["POPOT_TOOLS_UID"] = "10001"
        if self.delegation:
            env.update(self.delegation.worker_environment(chat_id, role_config))
            env["AX_DELEGATION_POLL_SECONDS"] = str(self.delegation.policy["poll_interval_seconds"])
        if self.proxy_token:
            env["HARNESS_API_KEY_ENV"] = "AX_PROXY_TOKEN"
            env["AX_PROXY_TOKEN"] = self.proxy_token

    @staticmethod
    def _apply_role_env(env: dict, role_config: dict) -> None:
        try:
            names = [name for name in role_config.get("env_names", [])
                     if name in RUNTIME["role_env_names"]]
            env.update(selected_role_env(names))
            env["HARNESS_TOOL_ENV_NAMES_JSON"] = json.dumps(names)
            if role_config.get('_ax_harness2_probe') and 'github' in role_config.get('mcpServers', {}):
                env['AX_HARNESS2_GITHUB_TOKEN'] = os.environ['GITHUB_PERSONAL_ACCESS_TOKEN']
        except ValueError as exc:
            raise AgentConfigurationError(str(exc)) from exc

    def task_manifest(self, chat_id: str, role_config: dict | None = None) -> dict:
        if not re.fullmatch(SESSION_ID_RE, chat_id):
            raise ValueError("invalid session ID")
        # AX exposes spec to the guest metadata API. Keep grants and role
        # credentials out of it and deliver them only to the private chat.
        return {
            "apiVersion": "ax.io/v1alpha1", "kind": "Task",
            "metadata": {"name": f"popot-chat-{chat_id}",
                         "atespace": AX_CONFIG["atespace"]},
            "spec": {
                "sessionId": chat_id,
                "profile": {"image": self.image, "resources": AX_CONFIG["task_resources"]},
                "gateway": {"name": self.gateway_manifest(role_config)["metadata"]["name"]},
                # AX restores the mount as UID 1000. Allow SSH to enter it
                # before the supervisor takes ownership and locks it down.
                "commands": ["chmod", "0711", "/workspace"],
                "env": [
                    {"name": "HARNESS_SOCKET_PATH", "value": "/run/popot/chat.sock"},
                    {"name": "HARNESS_TURN_TIMEOUT_SECONDS", "value": str(RUNTIME["timeouts"]["max_turn_seconds"])},
                ],
                "debug": AX_CONFIG["task_debug"],
            },
        }

    def remote(self, task_name: str, payload: dict, timeout: int = 60, *, on_progress=None) -> dict:
        if payload.get('action') != 'message':
            return self._remote_payload(task_name, payload, timeout, on_progress=on_progress)
        routes = (self.model_routes.listen(task_name.removeprefix('popot-chat-'), on_progress)
                  if self.model_routes and on_progress else nullcontext())
        # A transport reconnect can still be observing the same in-flight model request.
        with routes as stream:
            return self._remote_message(task_name, payload, timeout, stream or on_progress)

    def _remote_message(self, task_name, payload, timeout, on_progress):
        request_id = uuid.uuid4().hex
        payload = {**copy.deepcopy(payload), 'request_id': request_id}
        deadline = time.monotonic() + timeout
        recovering, attempt = False, 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(['ax', 'ssh'], timeout)
            try:
                result = self._remote_payload(task_name,
                    {'action': 'recover', 'request_id': request_id} if recovering else payload,
                    remaining, on_progress=on_progress)
            except AxCommandError as exc:
                recovering = True
                attempt = self._transport_retry(
                    exc, deadline, timeout, attempt, on_progress)
                continue
            if attempt and not result.get('error') and on_progress:
                on_progress(format_progress('worker_reconnected', attempt=attempt))
            return result

    def _transport_retry(self, exc, deadline, timeout, attempt, on_progress):
        """Back off after an Unavailable transport error; return the attempt number."""
        if 'rpc error: code = Unavailable' not in exc.diagnostic.get('stderr', ''):
            raise exc
        attempt += 1
        if on_progress:
            on_progress(format_progress('worker_reconnecting', attempt=attempt,
                                        reason='ax_transport_unavailable'))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(['ax', 'ssh'], timeout) from exc
        time.sleep(min(2, .5 * attempt, remaining))
        return attempt

    def _remote_payload(self, task_name: str, payload: dict, timeout: int = 60, *, on_progress=None) -> dict:
        data = json.dumps(payload, ensure_ascii=False) + '\n'
        if len(data.encode('utf-8')) > RUNTIME['limits']['socket_message_bytes']:
            raise AgentRunError('AX request is too large')
        return self._remote_command(task_name, data, timeout=timeout, on_progress=on_progress)

    def _remote_command(self, task_name: str, data: str, *, timeout: float, on_progress=None) -> dict:
        args = ("ssh", task_name, "--", "python", "/app/ax_local/worker/remote_client.py")
        result = (self._stream_command(args, timeout, on_progress, data) if on_progress
                  else self._run(*args, input=data, timeout=timeout))
        for line in reversed(result.stdout.splitlines()):
            if line.startswith(RESPONSE_PREFIX):
                try:
                    answer = json.loads(line[len(RESPONSE_PREFIX):])
                except json.JSONDecodeError as exc:
                    raise AgentRunError("AX worker returned invalid JSON") from exc
                if isinstance(answer, dict):
                    return answer
        raise AgentRunError("AX worker returned no response")

    def _stream_command(self, args, timeout, on_progress, data):
        """Drain both CLI pipes with a wall-clock deadline and bounded buffers."""
        command = ['ax', f'--context={self.context}', f'--atespace={AX_CONFIG["atespace"]}', *args]
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, start_new_session=True)
        except FileNotFoundError as exc:
            raise AgentConfigurationError('AX CLI is not installed') from exc
        try:
            pump = _StreamPump(
                process=process, deadline=time.monotonic() + timeout, timeout=timeout,
                line_limit=RUNTIME['limits']['socket_message_bytes'], on_progress=on_progress,
                request=memoryview(data.encode('utf-8')))
            answer, stderr = self._pump_stream(pump)
            code = process.wait(timeout=max(.001, pump.deadline - time.monotonic()))
            if code:
                raise self._command_error(args[0], subprocess.CompletedProcess(
                    command, code, '', stderr.decode('utf-8', errors='replace')))
            return subprocess.CompletedProcess(command, code, answer or '', '')
        finally:
            self._close_stream_process(process)

    def _pump_stream(self, pump):
        with selectors.DefaultSelector() as selector:
            self._register_stream(pump, selector)
            while selector.get_map():
                self._flush_stream_progress(pump)
                for key, _ in self._select_stream_events(pump, selector):
                    self._handle_stream_event(pump, selector, key)
        return pump.answer, pump.stderr

    @staticmethod
    def _register_stream(pump, selector):
        selector.register(pump.process.stdin, selectors.EVENT_WRITE, 'in')
        selector.register(pump.process.stdout, selectors.EVENT_READ, 'out')
        selector.register(pump.process.stderr, selectors.EVENT_READ, 'err')

    @staticmethod
    def _flush_stream_progress(pump):
        if isinstance(pump.on_progress, RouteStream):
            pump.on_progress.flush()

    @staticmethod
    def _select_stream_events(pump, selector):
        remaining = pump.deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(['ax', 'ssh'], pump.timeout)
        return selector.select(min(remaining, .2))

    def _handle_stream_event(self, pump, selector, key):
        if key.data == 'in':
            self._write_stream_input(pump, selector)
            return
        chunk = os.read(key.fileobj.fileno(), 65536)
        if not chunk:
            selector.unregister(key.fileobj)
            return
        if key.data == 'err':
            # Keep a bounded tail; _command_error redacts capabilities
            # before any diagnostic leaves the adapter.
            pump.stderr = (pump.stderr + chunk)[-8192:]
            return
        self._consume_stream_chunk(pump, chunk)

    @staticmethod
    def _write_stream_input(pump, selector):
        try:
            sent = os.write(pump.process.stdin.fileno(), pump.request[:4096])
            pump.request = pump.request[sent:]
        except BrokenPipeError:
            # Drain stderr and collect the CLI failure below.
            pump.request = b''
        if not pump.request:
            selector.unregister(pump.process.stdin)
            pump.process.stdin.close()

    def _consume_stream_chunk(self, pump, chunk):
        pump.pending += chunk
        while b'\n' in pump.pending:
            line, pump.pending = pump.pending.split(b'\n', 1)
            self._consume_stream_line(pump, line)
        if len(pump.pending) >= pump.line_limit:
            raise AgentRunError(STREAM_RESPONSE_TOO_LARGE)

    def _consume_stream_line(self, pump, line):
        if len(line) >= pump.line_limit:
            raise AgentRunError(STREAM_RESPONSE_TOO_LARGE)
        if line.startswith(PROGRESS_PREFIX.encode()):
            self._forward_stream_progress(pump, line)
        elif line.startswith(RESPONSE_PREFIX.encode()):
            pump.answer = line.decode('utf-8')

    @staticmethod
    def _forward_stream_progress(pump, line):
        try:
            message = json.loads(line[len(PROGRESS_PREFIX):])
        except (ValueError, UnicodeDecodeError):
            return
        if is_progress_message(message):
            pump.on_progress(message)

    @staticmethod
    def _close_stream_process(process):
        if process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=3)
        process.stdin.close()
        process.stdout.close()
        process.stderr.close()

    def task_status(self, task_name: str, timeout: float = 15) -> tuple[str | None, str | None]:
        """Read only AX status fields; never expose Task environment values."""
        result = self._run("describe", "task", task_name, timeout=timeout, allow_failure=True)
        if result.returncode:
            return None, None
        phase = None
        reason = None
        in_conditions = False
        for line in result.stdout.splitlines():
            if line.startswith("State:"):
                candidate = line.partition(":")[2].strip()
                if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", candidate):
                    phase = candidate
            elif line == "Conditions:":
                in_conditions = True
            elif in_conditions:
                fields = line.split(maxsplit=3)
                if len(fields) >= 3 and fields[0] == "Ready" and fields[1] in {"True", "False", "Unknown"} \
                        and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", fields[2]):
                    reason = fields[2]
        return phase, reason

    def _reject_ungranted_delegation(self, chat_id: str, role_config: dict | None) -> None:
        if (role_config or {}).get('_ax_delegation') and self.delegation \
                and chat_id not in self.delegation.jobs:
            raise AgentRunError('Delegated sessions must continue through delegate_task with role and session_id')

    def _release_failed_start(self, task_name: str, lease, exc: Exception) -> None:
        # If cleanup was not confirmed, maintenance still owns this lease.
        if isinstance(exc, AgentRunError):
            exc.diagnostic = {**getattr(exc, 'diagnostic', {}), 'task': task_name}
        with self._cleanup_lock:
            pending = task_name in self._cleanup_pending
        if pending:
            return
        if self.ownership is not None:
            self.ownership.release(task_name, confirmed=False)
        self.worker_queue.release(task_name, lease)
        if self.worker_pool is not None:
            self.worker_pool.release(task_name)

    def start_chat(self, chat_id: str, role_config: dict | None = None,
                   *, deadline: float | None = None, cancel_event=None) -> AxChat:
        if not re.fullmatch(SESSION_ID_RE, chat_id):
            raise ValueError("invalid session ID")
        self._reject_ungranted_delegation(chat_id, role_config)
        task_name = f"popot-chat-{chat_id}"
        emit_progress('waiting_for_worker')
        reservation = (role_config or {}).get('_ax_delegation', {}).get('pool_reservation')
        lease = self.worker_queue.acquire(task_name, deadline=deadline, cancel_event=cancel_event,
            **({'reservation':reservation} if reservation else {}))
        try:
            if self.worker_pool is not None:
                self.worker_pool.acquire(task_name,
                    deadline=deadline or time.monotonic() + self.worker_queue.timeout_seconds,
                    cancel_event=cancel_event)
        except Exception:
            self.worker_queue.release(task_name, lease)
            raise
        try:
            if self.ownership is not None:
                self.ownership.claim(task_name)
            emit_progress('preparing_workspace')
            return self._start_reserved_chat(chat_id, role_config, lease,
                                             deadline=deadline, cancel_event=cancel_event)
        except Exception as exc:
            self._release_failed_start(task_name, lease, exc)
            raise

    def _start_reserved_chat(self, chat_id, role_config, lease,
                             *, deadline=None, cancel_event=None) -> AxChat:
        if self.delegation:
            role_config = self.delegation.prepare_config(chat_id, role_config)
        task_name = f"popot-chat-{chat_id}"
        def remaining(limit):
            if cancel_event is not None and cancel_event.is_set():
                raise TimeoutError("AX startup canceled")
            if deadline is None:
                return limit
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise TimeoutError("AX startup deadline exceeded")
            return min(limit, budget)

        existing = self._run("get", "task", task_name, allow_failure=True,
                             timeout=remaining(AX_CONFIG["cli_timeout_seconds"]))
        if existing.returncode and "NotFound" not in existing.stderr:
            failure = AgentRunError("AX task lookup failed")
            failure.diagnostic = self._command_error('get', existing).diagnostic
            raise failure
        if not existing.returncode:
            # A previous API process may have left a task with an expired proxy token.
            try:
                self._run("delete", "task", task_name,
                          timeout=remaining(AX_CONFIG["cli_timeout_seconds"]))
            except subprocess.TimeoutExpired as exc:
                self._defer_cleanup(task_name, lease)
                # No model turn has started. Do not report this as an agent timeout
                # or create a replacement while the previous actor may still exist.
                raise AgentRunError(
                    f"Timed out deleting previous AX task {task_name} after {exc.timeout:g}s; "
                    "session restart blocked before worker startup. "
                    "Check AX task status and ax-server logs for cleanup errors."
                ) from None
            except (AgentRunError, AgentConfigurationError, OSError):
                self._defer_cleanup(task_name, lease)
                raise
        chat = AxChat(self, task_name,
                      (role_config or {}).get("timeout_seconds",
                                              RUNTIME["timeouts"]["turn_seconds"]),
                      slot_token=lease,
                      launch=self.worker_launch(chat_id, role_config),
                      repository_bundle=(role_config or {}).get('_ax_delegation', {}).get('repository_bundle'))
        try:
            self._run("apply", "-f", "-", input=json.dumps(self.gateway_manifest(role_config)),
                      timeout=remaining(AX_CONFIG["cli_timeout_seconds"]))
            self._run("apply", "-f", "-", input=json.dumps(self.task_manifest(chat_id, role_config)),
                      timeout=remaining(AX_CONFIG["cli_timeout_seconds"]))
            self._start_worker(chat, remaining)
            return self._wait_for_chat(chat, remaining, deadline)
        except Exception:
            chat.close()
            raise

    def _start_worker(self, chat, remaining):
        self._run("resume", "task", chat.container_name, timeout=remaining(AX_CONFIG["startup_timeout_seconds"]))
        self._run("ssh", chat.container_name, "--", "python", "-I", "/app/ax_local/worker/start.py",
                  input=json.dumps(chat.launch), timeout=remaining(AX_CONFIG["cli_timeout_seconds"]))

    def _wait_for_chat(self, chat: AxChat, remaining, outer_deadline: float | None,
                       *, resuming: bool = False) -> AxChat:
        deadline = time.monotonic() + AX_CONFIG["startup_timeout_seconds"]
        if outer_deadline is not None:
            deadline = min(deadline, outer_deadline)
        task_name = chat.container_name
        last_phase = None
        last_reason = None
        last_report = None
        while True:
            try:
                if chat.is_alive(timeout_seconds=remaining(AX_CONFIG["probe_timeout_seconds"])):
                    return chat
            except TimeoutError:
                break
            try:
                phase, reason = self.task_status(task_name, timeout=remaining(AX_CONFIG["probe_timeout_seconds"]))
            except (AgentRunError, subprocess.TimeoutExpired, OSError):
                phase, reason = None, None
            report = (phase, reason, chat.probe_issue)
            if phase and report != last_report:
                print(f"AX task {task_name}: phase={phase} reason={reason or 'none'} "
                      f"probe={chat.probe_issue or 'waiting'}",
                      file=sys.stderr, flush=True)
                last_report = report
            if phase:
                last_phase, last_reason = phase, reason
            if phase in {"Crashed", "Deleting", "Terminating"}:
                if not resuming:
                    chat.close()
                detail = f"AX task entered {phase} before chat worker became ready"
                if reason:
                    detail += f" (reason: {reason})"
                failure = AgentRunError(detail)
                failure.diagnostic = {'task': task_name, 'phase': phase, 'reason': reason,
                                      'probe': chat.probe_issue, 'operation': 'wait_for_chat'}
                raise failure
            if time.monotonic() >= deadline:
                break
            try:
                time.sleep(remaining(AX_CONFIG["startup_probe_interval_seconds"]))
            except TimeoutError:
                break
        if not resuming:
            chat.close()
        detail = "AX chat worker did not become ready"
        if last_phase:
            detail += f" (last phase: {last_phase}"
            if last_reason:
                detail += f", reason: {last_reason}"
            if chat.probe_issue:
                detail += f", probe: {chat.probe_issue}"
            detail += ")"
        elif chat.probe_issue:
            detail += f" (probe: {chat.probe_issue})"
        failure = AgentRunError(detail)
        failure.diagnostic = {'task': task_name, 'phase': last_phase, 'reason': last_reason,
                              'probe': chat.probe_issue, 'operation': 'wait_for_chat'}
        raise failure

    def close_session(self, session_id: str) -> None:
        if not re.fullmatch(SESSION_ID_RE, session_id):
            raise ValueError("invalid AX session ID")
        AxChat(self, f"popot-chat-{session_id}", 1).close()

    def _defer_cleanup(self, task_name, lease) -> None:
        with self._cleanup_lock:
            self._cleanup_pending[task_name] = lease

    def _release_worker(self, task_name, lease) -> None:
        with self._cleanup_lock:
            if lease is None or self._cleanup_pending.get(task_name) is lease:
                self._cleanup_pending.pop(task_name, None)
        if self.ownership is not None:
            self.ownership.release(task_name)
        self.worker_queue.release(task_name, lease)
        if self.worker_pool is not None:
            self.worker_pool.release(task_name)

    def _delete_worker(self, task_name, lease):
        # Serialize retries with explicit close operations. A copied cleanup
        # entry must never issue a late delete against a replacement worker.
        with self._cleanup_lock:
            if self.ownership is not None:
                self.ownership.claim(task_name)
            try:
                deadline = time.monotonic() + AX_CONFIG['delete_timeout_seconds']
                result = self._run('delete', 'task', task_name,
                                   timeout=AX_CONFIG['delete_timeout_seconds'], allow_failure=True)
                if result.returncode == 0:
                    # Delete acknowledges an asynchronous controller request.
                    # Keep the lease until the controller confirms absence.
                    while True:
                        remaining = deadline-time.monotonic()
                        if remaining <= 0:
                            result = subprocess.CompletedProcess([],1,'','AX deletion not confirmed')
                            break
                        state = self._run('describe','task',task_name,timeout=remaining,allow_failure=True)
                        if state.returncode:
                            result = state
                            break
                        time.sleep(min(.1,max(0,deadline-time.monotonic())))
            except (AgentRunError, AgentConfigurationError, subprocess.TimeoutExpired, OSError):
                self._defer_cleanup(task_name, lease)
                raise
            if result.returncode and 'NotFound' not in result.stderr:
                self._defer_cleanup(task_name, lease)
            else:
                self._release_worker(task_name, lease)
            return result

    def _retry_pending_suspensions(self):
        with self._cleanup_lock:
            if not self._pending_suspensions or time.monotonic() < self._next_suspend_check:
                return
            self._next_suspend_check = time.monotonic() + AX_CONFIG['probe_timeout_seconds']
            chats = tuple(self._pending_suspensions.values())
        for chat in chats:
            if not chat._close_lock.acquire(blocking=False):
                continue
            try:
                self._retry_suspension(chat)
            except (AgentRunError, OSError, subprocess.TimeoutExpired):
                continue  # Keep the lease and check the phase again on the next pass.
            finally:
                chat._close_lock.release()

    def _retry_suspension(self, chat):
        if chat._suspend_pending and not chat.closed:
            limit = AX_CONFIG['delete_timeout_seconds']
            phase, _ = self.task_status(chat.container_name, timeout=limit)
            if phase == 'Suspended':
                chat._mark_suspended()
            elif phase == 'Running':
                self._run('suspend', 'task', chat.container_name, timeout=limit)
            if chat._suspend_pending:
                return
        with self._cleanup_lock:
            if self._pending_suspensions.get(chat.container_name) is chat:
                del self._pending_suspensions[chat.container_name]

    def maintenance(self) -> None:
        self._retry_pending_suspensions()
        if self.delegation:
            self.delegation.maintenance()
        with self._cleanup_lock:
            pending = tuple(self._cleanup_pending.items())
        for task_name, lease in pending:
            with self._cleanup_lock:
                if task_name not in self._cleanup_pending or self._cleanup_pending[task_name] is not lease:
                    continue
                try:
                    self._delete_worker(task_name, lease)
                except (AgentRunError, AgentConfigurationError, subprocess.TimeoutExpired, OSError):
                    pass  # Keep capacity reserved until AX confirms deletion.

    def shutdown_worker_queue(self) -> None:
        self.worker_queue.close()

    def recover_workers(self) -> None:
        """Remove previous-process Tasks before accepting requests with a new proxy token."""
        result = self._run('get', 'tasks')
        names = [line.split()[0] for line in result.stdout.splitlines()
                 if line.split() and re.fullmatch(r"popot-chat-" + SESSION_ID_RE, line.split()[0])]
        for name in names:
            # Failure blocks startup, so an orphan cannot bypass the new limit.
            self._run('delete', 'task', name)


@dataclass
class AxChat:
    supports_run_context = True
    runner: AxAgentRunner
    container_name: str
    timeout_seconds: int
    workspace_path: None = None
    closed: bool = False
    suspended: bool = False
    probe_issue: str | None = None
    slot_token: object = field(default=None, repr=False)
    _close_lock: object = field(default_factory=threading.RLock, repr=False)
    _messages: list[dict[str, str]] = field(default_factory=list, repr=False)
    _snapshot_issue: str | None = field(default=None, repr=False)
    _suspend_pending: bool = field(default=False, repr=False)
    awaiting_user_input: bool = False
    _checkpoint: dict[str, object] = field(default_factory=dict, repr=False)
    repository_bundle: dict | None = field(default=None, repr=False)
    launch: dict = field(default_factory=dict, repr=False)

    @property
    def idle_timeout_seconds(self) -> int:
        if self.status != 'suspended':
            return RUNTIME['sessions']['default_idle_seconds']
        retention = AX_CONFIG['suspend_retention_seconds']
        return max(retention, 48 * 3600) if self.awaiting_user_input else retention

    @property
    def status(self) -> str:
        if self.closed:
            return 'stopped'
        return self._snapshot_issue or ('suspended' if self.suspended else 'running')

    def after_turn(self) -> None:
        """Checkpoint only after the orchestrator has committed the conversation."""
        with self._close_lock:
            if self.closed or self.suspended:
                return
            started = time.monotonic()
            deadline = started + AX_CONFIG["cli_timeout_seconds"]
            emit_progress('suspending')
            try:
                self.runner._run("suspend", "task", self.container_name,
                                 timeout=AX_CONFIG["cli_timeout_seconds"])
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("AX suspension deadline exceeded")
                    phase, _ = self.runner.task_status(
                        self.container_name,
                        timeout=min(remaining, AX_CONFIG["probe_timeout_seconds"]))
                    if phase == "Suspended":
                        self._mark_suspended()
                        elapsed = round(time.monotonic() - started, 3)
                        emit_progress('snapshot_saved', mode=self.runner.snapshot_mode,
                                      elapsed_seconds=elapsed)
                        print(f"AX task suspended: task={self.container_name} "
                              f"snapshot={self.runner.snapshot_mode} elapsed_seconds={elapsed}",
                              file=sys.stderr, flush=True)
                        return
                    if phase in {"Crashed", "Deleting", "Terminating"}:
                        raise AgentRunError("AX task could not suspend")
                    time.sleep(min(AX_CONFIG["startup_probe_interval_seconds"],
                                   max(0, deadline - time.monotonic())))
            except (AgentRunError, AgentConfigurationError, subprocess.TimeoutExpired, OSError, TimeoutError) as exc:
                # Keep the lease until maintenance or a resume confirms the snapshot.
                self.suspended = True
                self._suspend_pending = True
                self._snapshot_issue = 'snapshot_unconfirmed'
                with self.runner._cleanup_lock:
                    self.runner._pending_suspensions[self.container_name] = self
                emit_progress('snapshot_unconfirmed', mode=self.runner.snapshot_mode)
                print(f"AX suspension not confirmed: task={self.container_name} "
                      f"reason={type(exc).__name__}; task retained for retry",
                      file=sys.stderr, flush=True)

    def _mark_suspended(self):
        self.suspended = True
        self._suspend_pending = False
        self._snapshot_issue = None
        if self.runner.worker_pool is not None:
            self.runner.worker_pool.release(self.container_name)

    def _confirm_suspended(self, remaining) -> None:
        """Finish an uncertain suspend before changing AX's desired state."""
        retry_at, retry_delay = 0, 1
        diagnostic = {'task': self.container_name, 'operation': 'confirm_suspension'}

        def budget(limit):
            try:
                return remaining(limit)
            except TimeoutError as exc:
                exc.diagnostic = dict(diagnostic)
                raise

        while True:
            phase, reason = self._probe_phase(budget, diagnostic)
            if phase:
                diagnostic.update(phase=phase, reason=reason)
            if phase == 'Suspended':
                self._suspend_pending = False
                return
            if phase == 'Running':
                if time.monotonic() >= retry_at:
                    retry_at, retry_delay = self._retry_suspend(budget, diagnostic, retry_delay)
            elif phase in {'Crashed', 'Deleting', 'Terminating'}:
                raise self._suspension_failure(diagnostic)
            time.sleep(budget(AX_CONFIG['startup_probe_interval_seconds']))

    def _probe_phase(self, budget, diagnostic):
        """One bounded status probe, recording transport errors instead of failing."""
        budget(AX_CONFIG['probe_timeout_seconds'])
        try:
            return self.runner.task_status(self.container_name,
                timeout=budget(AX_CONFIG['probe_timeout_seconds']))
        except (AgentRunError, subprocess.TimeoutExpired, OSError) as exc:
            diagnostic['probe_error_type'] = type(exc).__name__
            return None, None

    def _retry_suspend(self, budget, diagnostic, retry_delay):
        """Retry the suspend once; return the next retry time and backoff delay."""
        # Substrate resumes the same in-progress snapshot on a retry.
        # Repeating suspend never starts a model turn or replays tools.
        emit_progress('snapshot_suspend_retry', mode=self.runner.snapshot_mode)
        try:
            self.runner._run('suspend', 'task', self.container_name,
                timeout=budget(AX_CONFIG['cli_timeout_seconds']))
        except (AgentRunError, subprocess.TimeoutExpired, OSError) as exc:
            diagnostic['retry_error_type'] = type(exc).__name__
        return time.monotonic() + retry_delay, min(retry_delay * 2, 30)

    def _suspension_failure(self, diagnostic):
        """The error raised for an AX state that cannot be suspended."""
        failure = AgentRunError('AX suspension could not be confirmed')
        failure.diagnostic = diagnostic
        return failure

    def resume(self, *, timeout_seconds: float | None = None) -> None:
        with self._close_lock:
            if self.closed:
                raise AgentRunError("AX chat worker is closed")
            if not self.suspended:
                return
            emit_progress('resuming')
            started = time.monotonic()
            deadline = started + AX_CONFIG["startup_timeout_seconds"]
            if timeout_seconds is not None:
                deadline = min(deadline, started + timeout_seconds)
            def remaining(limit):
                budget = deadline - time.monotonic()
                if budget <= 0:
                    raise TimeoutError("AX resume deadline exceeded")
                return min(limit, budget)

            operation = 'confirm_suspension'
            try:
                if self._suspend_pending or self._snapshot_issue == 'snapshot_unconfirmed':
                    self._suspend_pending = True
                    self._confirm_suspended(remaining)
                if self.runner.worker_pool is not None:
                    operation = 'acquire_worker'
                    self.runner.worker_pool.acquire(self.container_name, deadline=deadline)
                operation = 'resume_task'
                self.runner._start_worker(self, remaining)
                self.suspended = False
                operation = 'wait_for_chat'
                self.runner._wait_for_chat(self, remaining, deadline, resuming=True)
                # DATA restores the actor's workspace and boots a new chat
                # process. Replay only the committed dialogue, never a turn.
                operation = 'restore_history'
                self.restore(self._messages, timeout_seconds=remaining(
                    AX_CONFIG['restore_timeout_seconds']))
                self._snapshot_issue = None
                elapsed = round(time.monotonic() - started, 3)
                emit_progress('snapshot_restored', mode=self.runner.snapshot_mode,
                              elapsed_seconds=elapsed)
                print(f"AX task resumed: task={self.container_name} "
                      f"snapshot={self.runner.snapshot_mode} elapsed_seconds={elapsed}",
                      file=sys.stderr, flush=True)
            except (AgentRunError, AgentConfigurationError, subprocess.TimeoutExpired, OSError) as exc:
                self.suspended = True
                self._snapshot_issue = 'resume_failed'
                emit_progress('snapshot_restore_failed', mode=self.runner.snapshot_mode)
                failure = AgentResumeError(
                    "AX chat worker could not resume; task and checkpoint retained; "
                    "retry with the same sessionId"
                )
                failure.diagnostic = {'task': self.container_name, 'operation': operation,
                                      **getattr(exc, 'diagnostic', {})}
                raise failure from None

    def is_alive(self, timeout_seconds: float = AX_CONFIG["probe_timeout_seconds"]) -> bool:
        if self.closed:
            return False
        if self.suspended:
            # Inspecting/listing a chat must never wake its sandbox with SSH.
            return True
        try:
            ready = self.runner.remote(self.container_name, {"action": "ping"},
                                       timeout=timeout_seconds).get("status") == "ok"
            self.probe_issue = None if ready else "worker ping did not succeed"
            return ready
        except AgentRunError as exc:
            detail = str(exc).lower()
            if "filenotfounderror" in detail or "connectionrefusederror" in detail:
                self.probe_issue = "AX chat socket unavailable"
            elif "connection refused" in detail:
                self.probe_issue = "AX ssh connection failed"
            elif "guest services" in detail:
                self.probe_issue = "AX guest services unavailable"
            elif "no response" in detail:
                self.probe_issue = "AX remote client returned no response"
            elif "phase" in detail:
                self.probe_issue = "AX task is not running"
            else:
                self.probe_issue = "AX ssh failed"
            return False
        except subprocess.TimeoutExpired:
            self.probe_issue = "AX ssh timed out"
            return False
        except OSError:
            self.probe_issue = "AX ssh OS error"
            return False

    def probe_github(self):
        result = self.runner.remote(self.container_name, {'action': 'probe_github'}, timeout=30)
        if type(result.get('ok')) is not bool:
            raise AgentRunError('GitHub MCP probe returned no result')
        return result

    def get_checkpoint(self) -> dict:
        return json.loads(json.dumps(self._checkpoint))

    def restore(self, messages: list[dict[str, str]], *, timeout_seconds: float | None = None,
                checkpoint: dict | None = None) -> None:
        if checkpoint is not None:
            if not isinstance(checkpoint, dict) or len(json.dumps(checkpoint, ensure_ascii=False).encode()) > RUNTIME['limits']['history_bytes']:
                raise AgentRunError('invalid workflow checkpoint')
            self._checkpoint = checkpoint
        messages = [dict(item) for item in messages]
        result = self.runner.remote(self.container_name,
                                    {"action": "restore", "messages": messages,
                                     **({'checkpoint': self._checkpoint} if self._checkpoint else {})},
                                    timeout=(AX_CONFIG["restore_timeout_seconds"]
                                             if timeout_seconds is None else timeout_seconds))
        if result.get("status") != "ok":
            raise AgentRunError(result.get("error", "AX chat worker could not restore history"))
        self._messages = messages

    def _retain_setup_checkpoint(self, run):
        # A new task can reuse a live chat with a previous run's checkpoint.
        if self._checkpoint.get('run_id') != run.metadata['run_id']:
            self._checkpoint = {}

    def _resolve_contract(self, run, session_id, timeout):
        metadata = run.metadata
        headers = {'Content-Type': 'application/json', 'X-Popot-Session-Id': session_id,
                   'X-Popot-Root-Session-Id': session_id, 'X-Popot-Run-Id': metadata['run_id']}
        if getattr(self.runner, 'network_probe', None):
            headers['X-Popot-Network-Wait'] = '1'
        if self.runner.proxy_token:
            headers['Authorization'] = f'Bearer {self.runner.proxy_token}'
        try:
            texts = metadata.get('authorization', [metadata.get('original_task', '')])
            criteria = model_contract(texts, base_url=self.runner.base_url,
                                      model=self.runner.model, parameters=self.runner.model_parameters,
                                      headers=headers, timeout=timeout, answers=metadata.get('user_answers', []),
                                      clarification_context=getattr(run, 'clarification_context', None))
        except ContractError as exc:
            self._retain_setup_checkpoint(run)
            if exc.offline and 'X-Popot-Network-Wait' in headers:
                return {'network_pause': True}
            if exc.rate_limited:
                return rate_limit_result(self._checkpoint)
            if exc.transport_failure:
                raise AgentRunError(str(exc)) from None
            return {'answer': str(exc), 'outcome': {
                'status': 'blocked', 'reason': 'task_interpretation_failed', 'errors': [str(exc)],
                'remaining_work': ['Review the task instructions and answers before retrying.'], 'evidence': []}}
        if questions := criteria.get('clarification_required'):
            self._retain_setup_checkpoint(run)
            prompts = [item['question'] for item in questions]
            return {'answer': '\n'.join(prompts), 'outcome': {
                'status': 'blocked', 'reason': 'user_input_required', 'stage': 'task_interpretation',
                'questions': questions, 'remaining_work': prompts, 'errors': [], 'evidence': []}}
        metadata.update(criteria)

    def send(self, message: str, *, timeout_seconds: float | None = None) -> dict[str, str]:  # NOSONAR (S3776)
        timeout = self.timeout_seconds if timeout_seconds is None else min(
            self.timeout_seconds, timeout_seconds)
        started = time.monotonic()
        was_suspended = self.suspended
        self.resume(timeout_seconds=timeout)
        if was_suspended:
            timeout -= time.monotonic() - started
        if timeout <= 0:
            raise AgentRunError('AX continuation deadline exceeded during resume')
        service = self.runner.delegation
        session_id = self.container_name.removeprefix('popot-chat-')
        with (service.turn(session_id, timeout, message=message) if service else nullcontext()) as run:
            if run and run.persistent and session_id == run.root_id and 'artifact_requirements' not in run.metadata:
                before = time.monotonic()
                interrupted = self._resolve_contract(run, session_id, timeout)
                if interrupted:
                    return interrupted
                timeout -= time.monotonic() - before
                if timeout <= 0:
                    raise AgentRunError('AX deadline exceeded during task interpretation')
            callback = progress_observer()
            payload = {"action": "message", "message": message, 'result_details': True,
                       "timeout_seconds": worker_turn_seconds(timeout)}
            if self.repository_bundle is not None:
                payload['repository_bundle'] = self.repository_bundle
            if service:
                context = service.turn_context(self.container_name.removeprefix('popot-chat-'))
                if context:
                    if not getattr(self.runner, 'network_probe', None):
                        context.pop('network_recovery', None)
                    payload['run_context'] = context
            if callback:
                payload['progress'] = True
            result = self.runner.remote(self.container_name,
                                        payload,
                                        timeout=timeout + AX_CONFIG["response_margin_seconds"],
                                        **({'on_progress': callback} if callback else {}))
        if isinstance(result.get("error"), str):
            failure = AgentRunError(result["error"])
            if result.get('error_type') in {'TimeoutExpired', 'RecoveryUnavailable', 'KeyError', 'TypeError'}:
                failure.diagnostic = {'task': self.container_name,
                                      'operation': 'worker_message', 'reason': result['error_type']}
            raise failure
        if run and run.persistent and result.get('network_setup_pause'):
            self._retain_setup_checkpoint(run)
            return {'network_pause': result['network_setup_pause']}
        if not isinstance(result.get("answer"), str):
            raise AgentRunError("AX chat worker returned no answer")
        if (result.get('harness2_feedback') and result.get('outcome', {}).get('status') == 'completed'
                and getattr(self.runner, 'harness2_feedback', None)):
            self._queue_reflection(payload, result['harness2_feedback'])
        self._checkpoint = result.get('checkpoint', {})
        if (run and run.persistent and self._checkpoint.get('network_pause')
                and result.get('outcome', {}).get('reason') == 'waiting_for_network'):
            return {'network_pause': self._checkpoint['network_pause'].get('service', True)}
        self._messages = self._messages + [
            {'role': 'user', 'content': message.strip()},
            {'role': 'assistant', 'content': result['answer']},
        ]
        return {key: result[key] for key in ('answer', 'outcome', 'interventionIds') if key in result}

    def _queue_reflection(self, payload, candidate):
        from popot_agents.worker.turn_memory import project_dataset

        try:
            env = self.launch['env']
            if not env.get('COGNEE_PASSWORD'):
                return
            role = json.loads(env['HARNESS_ROLE_JSON'])
            if 'run_context' in payload:
                scope = [{'role': 'user', 'content': text} for text in payload['run_context'].get('authorization', [])]
            else:
                scope = [*self._messages, {'role': 'user', 'content': payload['message']}]
            project = project_dataset(scope, default=role.get('memory_project'))
            self.runner.harness2_feedback.submit(candidate, role, project)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            emit_progress('harness2_feedback_failed', error_type=type(exc).__name__)

    def close(self) -> None:
        with self._close_lock:
            if self.closed:
                return
            self.closed = True
            if self.runner.delegation:
                self.runner.delegation.revoke(self.container_name.removeprefix("popot-chat-"))
            try:
                result = self.runner._delete_worker(self.container_name, self.slot_token)
                if result.returncode and 'NotFound' not in result.stderr:
                    self._report_cleanup_failure(f"CLI exit {result.returncode}")
            except (AgentRunError, AgentConfigurationError, subprocess.TimeoutExpired, OSError) as exc:
                self._report_cleanup_failure(type(exc).__name__)

    def _report_cleanup_failure(self, reason: str) -> None:
        # CLI output and exception strings can include environment or command data.
        print(f"AX task cleanup not confirmed: task={self.container_name} reason={reason}; "
              "check AX task status and ax-server logs",
              file=sys.stderr, flush=True)
