"""HTTP API and profile validation for AX tasks and resumable sessions."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import weakref
import secrets
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from popot_agents.prompts import render_prompt
from popot_agents.orchestrator.recovery import can_continue, continue_run, recovery_outcome, valid_answers
from popot_agents.tools import TOOL_SCHEMAS, WEB_TOOLS
from popot_agents.progress import is_progress_message, emit_progress, observe_progress, format_progress, scoped_progress, TurnProgress, ProgressModel
from popot_agents.role_env import validate_role_env_names
from popot_agents.runtime_config import RUNTIME, load_git_checks, validate_model_parameters
from popot_agents.skills import load_skill_instructions
from .session_store import SessionStore
from .work_status import build_work_status
from popot_agents.work_evidence import evidence_event
from popot_agents.workflow_config import role_policy
from .workflow import POLICY, WorkflowRun, continuation_fields, public_workflow, public_outcome_reason, validate_policy, recover_workflows, recoverable_phase, run_history
from .errors import AgentRunError
from .workflow_execution import run_root


MAX_REQUEST_BYTES = RUNTIME["limits"]["request_bytes"]
MAX_TASK_LENGTH = RUNTIME["limits"]["message_chars"]
WORKFLOW_RUNNING_ERROR = "workflow is already running; read get_chat instead"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOG_SECRET_FIELDS = {"api_key", "apikey", "authorization", "cookie", "password",
                     "secret", "token", "access_token", "refresh_token"}


def _is_secret_field(key) -> bool:
    if not isinstance(key, str):
        return False
    name = key.lower()
    return name == 'answers' or name in LOG_SECRET_FIELDS or name.endswith(
        ("_api_key", "_password", "_secret", "_token"))


def _log_body(value):
    if isinstance(value, dict):
        return {key: "[REDACTED]" if _is_secret_field(key) else _log_body(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_log_body(item) for item in value]
    return value


class AgentResumeError(AgentRunError):
    """Resume failed with a retained checkpoint; do not replace the worker."""


class AgentConfigurationError(Exception):
    """A selected agent profile needs operator configuration."""


class WorkerCapacityTimeout(AgentRunError):
    """No worker slot became available before the admission deadline."""


class AgentProfile:
    """Validated provider settings; AX owns worker creation and resources."""

    def __init__(
        self,
        env_names: list[str] | None = None,
        environment: dict[str, str] | None = None,
        model_env: str | None = None,
        session_mode: str = "http",
        model_parameters: dict | None = None,
    ) -> None:
        if session_mode not in {"cli", "http"}:
            raise ValueError("session_mode must be 'cli' or 'http'")
        for name in env_names or []:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError(f"invalid environment variable name: {name}")
        if model_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", model_env):
            raise ValueError("invalid model environment variable name")
        model_parameters = validate_model_parameters(
            {} if model_parameters is None else model_parameters, "model_parameters")
        self.env_names = env_names or []
        self.environment = environment or {}
        self.model_env = model_env
        self.session_mode = session_mode
        self.model_parameters = model_parameters


def load_agents(path: str) -> dict[str, AgentProfile]:
    with open(path, encoding="utf-8") as file:
        profiles = json.load(file)
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError("agents file must contain at least one profile")
    agents = {}
    for name, profile in profiles.items():
        if not isinstance(profile, dict):
            raise ValueError(f"invalid agent profile: {name}")
        agents[name] = AgentProfile(**profile)
    return agents


def load_roles(path: str | Path, agents: Mapping[str, AgentProfile]) -> dict[str, dict]:
    path = Path(path)
    if path.is_dir():
        roles = {file.stem: json.loads(file.read_text(encoding="utf-8"))
                 for file in sorted(path.glob("*.json"))}
    else:
        with path.open(encoding="utf-8") as file:
            roles = json.load(file)
    if not isinstance(roles, dict):
        raise ValueError("roles file must be a JSON object")
    for name, config in roles.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise ValueError(f"invalid role name: {name}")
        required = {"agent", "instructions", "tools"}
        optional = {"permissions", "mcpServers", "timeout_seconds", "max_tool_rounds",
                    "ttl_seconds", "allowed_roles", "cron", "env_names", "skills", "description", "name", "harness2", "memory_project", "coordination", "git_checks", "project_diagnostics"}
        if not isinstance(config, dict) or not required.issubset(config) \
                or set(config) - required - optional:
            raise ValueError(f"role {name} must define agent, instructions and tools")
        if "name" in config and config["name"] != name:
            raise ValueError(f"role {name} has an invalid name")
        if 'memory_project' in config and (not isinstance(config['memory_project'],str)
                or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}',config['memory_project'])):
            raise ValueError(f'role {name} has invalid memory_project')
        role_policy(config)
        agent = config["agent"]
        if not isinstance(agent, str) or agent not in agents:
            raise ValueError(f"role {name} uses an unknown agent")
        if 'harness2' in config:
            settings = config['harness2']
            if not isinstance(settings, dict) or set(settings) - {'enabled', 'timeout_seconds', 'mode'} \
                    or type(settings.get('enabled')) is not bool:
                raise ValueError(f'role {name} harness2 must define enabled and optionally timeout_seconds/mode')
            if not isinstance(settings.get('mode', 'planning'), str) \
                    or settings.get('mode', 'planning') not in {'planning', 'execution'}:
                raise ValueError(f'role {name} has invalid harness2.mode')
            budget = settings.get('timeout_seconds', 180)
            if type(budget) is not int or not 1 <= budget <= 900:
                raise ValueError(f'role {name} has invalid harness2.timeout_seconds (1..900)')
            if settings['enabled'] and agents[agent].session_mode != 'http':
                raise ValueError(f'role {name} needs an HTTP agent for harness2')
        if not isinstance(config["instructions"], str) or len(config["instructions"]) > 4000:
            raise ValueError(f"role {name} has invalid instructions")
        if "description" in config and (not isinstance(config["description"], str)
                or not config["description"].strip() or len(config["description"]) > 1000):
            raise ValueError(f"role {name} has invalid description")
        allowed_roles = config.get("allowed_roles", [])
        if not isinstance(allowed_roles, list) or any(
                not isinstance(target, str) or target not in roles or target == name
                for target in allowed_roles):
            raise ValueError(f"role {name} has invalid allowed_roles: use existing other roles")
        if len(allowed_roles) != len(set(allowed_roles)):
            raise ValueError(f"role {name} has duplicate allowed_roles")
        if "env_names" in config:
            try:
                selected = validate_role_env_names(config["env_names"])
            except ValueError as exc:
                raise ValueError(f"role {name} has invalid env_names") from exc
            if not set(selected).issubset(RUNTIME["role_env_names"]):
                raise ValueError(f"role {name} env_names must be allowed by runtime config")
        if "cron" in config:
            from .cron import validate_cron
            schedules = config["cron"]
            if not isinstance(schedules, list) or not schedules:
                raise ValueError(f"role {name} has invalid cron schedules")
            for schedule in schedules:
                if not isinstance(schedule, dict) or set(schedule) != {"schedule", "task"} \
                        or not isinstance(schedule["task"], str) \
                        or not schedule["task"].strip() \
                        or len(schedule["task"]) > RUNTIME["limits"]["message_chars"]:
                    raise ValueError(f"role {name} has invalid cron task")
                try:
                    validate_cron(schedule["schedule"])
                except ValueError as exc:
                    raise ValueError(f"role {name} has invalid cron expression") from exc
        tools = config["tools"]
        if not isinstance(tools, list) or any(not isinstance(tool, str) for tool in tools):
            raise ValueError(f"role {name} has invalid tools")
        if len(tools) != len(set(tools)):
            raise ValueError(f"role {name} has duplicate tools")
        if any(tool not in TOOL_SCHEMAS for tool in tools):
            raise ValueError(f"role {name} has an unknown tool")
        if tools and agents[agent].session_mode != "http":
            raise ValueError(f"role {name} needs an HTTP agent for built-in tools")
        try:
            load_skill_instructions(config.get("skills", []), include_references=agents[agent].session_mode != 'http')
        except ValueError as exc:
            raise ValueError(f"role {name} has invalid skills: {exc}") from exc
        permissions = config.get("permissions", {})
        if not isinstance(permissions, dict) or set(permissions) - {"workspace", "shell", "internet"}:
            raise ValueError(f"role {name} has invalid permissions")
        if not isinstance(permissions.get("workspace", "temporary"), str) \
                or permissions.get("workspace", "temporary") not in {"temporary", "persistent"} \
                or not all(isinstance(permissions.get(key, False), bool)
                           for key in ("shell", "internet")):
            raise ValueError(f"role {name} has invalid permissions")
        if {"bash", "run_checks"} & set(tools) and not permissions.get("shell"):
            raise ValueError(f"role {name} must grant shell permission for bash or run_checks")
        if ({"git_clone", "download_file"} | WEB_TOOLS) & set(tools) and not permissions.get("internet"):
            raise ValueError(f"role {name} must grant internet permission")
        if permissions.get("shell") and not permissions.get("internet"):
            raise ValueError(f"role {name} must grant internet permission for shell")
        if "bash" in tools and "workspace" not in permissions:
            raise ValueError(f"role {name} needs a persistent workspace or explicit temporary shell")
        if {"run_checks", "read_file", "write_file", "git_clone", "download_file"} & set(tools) \
                and permissions.get("workspace") != "persistent":
            raise ValueError(f"role {name} needs a persistent workspace")
        if type(config.get('project_diagnostics', True)) is not bool:
            raise ValueError(f'role {name} needs a boolean project_diagnostics')
        if load_git_checks(config.get('git_checks', [])) and not {'bash', 'run_checks'}.issubset(tools):
            raise ValueError(f'role {name} needs bash and run_checks for git_checks')
        timeout = config.get("timeout_seconds", RUNTIME["timeouts"]["turn_seconds"])
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= RUNTIME["timeouts"]["max_turn_seconds"]:
            raise ValueError(f"role {name} has invalid timeout_seconds")
        ttl = config.get("ttl_seconds", RUNTIME["sessions"]["default_idle_seconds"])
        if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 0:
            raise ValueError(f"role {name} has invalid ttl_seconds")
        rounds = config.get("max_tool_rounds", RUNTIME["model"]["default_max_tool_rounds"])
        if not isinstance(rounds, int) or isinstance(rounds, bool) or not 1 <= rounds <= RUNTIME["model"]["max_tool_rounds"]:
            raise ValueError(f"role {name} has invalid max_tool_rounds")
        mcp_servers = config.get("mcpServers", {})
        if not isinstance(mcp_servers, dict) or (mcp_servers and agents[agent].session_mode != "http"):
            raise ValueError(f"role {name} needs an HTTP agent for MCP servers")
        if mcp_servers and not permissions.get("internet"):
            raise ValueError(f"role {name} must grant internet permission for MCP servers")
        for alias, server in mcp_servers.items():
            if not isinstance(alias, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", alias) \
                    or not isinstance(server, dict) or set(server) - {'optional'} not in (
                        {"command", "tools"}, {"url", "tools"}, {"url", "bearer_token_env", "tools"}):
                raise ValueError(f"role {name} has invalid MCP server")
            if type(server.get('optional', False)) is not bool:
                raise ValueError(f"role {name} has invalid MCP optional flag")
            offered = server["tools"]
            if "url" in server:
                url = server["url"]
                if not isinstance(url, str):
                    raise ValueError(f"role {name} has invalid MCP URL")
                parsed = urlsplit(url)
                local_phoenix = (name == 'project_operator' and alias == 'phoenix'
                    and parsed.scheme == 'http' and parsed.netloc == 'host.docker.internal:6006'
                    and parsed.path == '/mcp'
                    and server.get('bearer_token_env') == 'PHOENIX_API_KEY')
                local_sonar = (name in {'backend_engineer', 'frontend_engineer', 'qa_engineer',
                                       'code_reviewer', 'security_engineer'} and alias == 'sonarqube'
                    and (parsed.scheme, parsed.netloc, parsed.path) == ('http', 'host.docker.internal:8065', '/mcp')
                    and server.get('bearer_token_env') == 'SONAR_TOKEN')
                if ((parsed.scheme != "https" and not local_phoenix and not local_sonar) or not parsed.hostname or parsed.username is not None
                        or parsed.password is not None or parsed.query or parsed.fragment
                        or any(char.isspace() for char in url)):
                    raise ValueError(f"role {name} needs a credential-free HTTPS MCP URL or an approved local MCP endpoint")
                if 'bearer_token_env' in server:
                    token_name = server["bearer_token_env"]
                    if not isinstance(token_name, str) or token_name not in config.get("env_names", []):
                        raise ValueError(f"role {name} MCP token must be selected in env_names")
            else:
                command = server["command"]
                if not isinstance(command, list) or not command or not all(
                        isinstance(part, str) and part for part in command):
                    raise ValueError(f"role {name} has invalid MCP command")
            if not isinstance(offered, list) or not offered or not all(
                    isinstance(tool, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", tool)
                    for tool in offered) or len(offered) != len(set(offered)):
                raise ValueError(f"role {name} has invalid MCP tools")
    # Role identity comes from the filename (or legacy block key), not settings.
    return {name: {**config, "name": name} for name, config in roles.items()}


def load_dotenv(path: str | Path) -> None:
    """Load simple KEY=value settings; exported process variables take priority."""
    file = Path(path)
    if not file.exists():
        return
    for line_number, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"invalid .env entry on line {line_number}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if value:
            os.environ.setdefault(name, value)


@dataclass
class ChatRecord:
    agent: str
    worker: Any
    messages: list[dict[str, str]]
    role: str | None = None
    role_config: dict | None = None
    last_used: float = field(default_factory=time.monotonic)
    progress: TurnProgress | None = None


def session_has_active_owner(server, session_id: str) -> bool:
    return any(owner is not None and owner.is_active(session_id)
               for owner in (getattr(server, "delegation", None),
                             getattr(server, "cron", None)))


class ChatServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, address, handler, session_dir: str | Path, idle_seconds: int,
                 store=None):
        self.store = store if store is not None else SessionStore(session_dir)
        self.live: dict[str, ChatRecord] = {}
        self.live_lock = threading.RLock()
        self.session_locks = weakref.WeakValueDictionary()
        self.session_locks_guard = threading.Lock()
        self.worker_managers = ()
        self.pending_expired: set[str] = set()
        self.idle_seconds = idle_seconds
        self.last_prune = 0.0
        super().__init__(address, handler)

    def session_lock(self, session_id: str):
        # Waiting for worker capacity can take an hour. Unrelated sessions must
        # not share a striped lock while a request owns its session in the queue.
        with self.session_locks_guard:
            lock = self.session_locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self.session_locks[session_id] = lock
            return lock

    def service_actions(self) -> None:
        if hook := getattr(self, 'workflow_recovery', None):
            hook()
        for manager in getattr(self, "worker_managers", ()):
            manager.maintenance()
        now = time.monotonic()
        if now - self.last_prune >= RUNTIME["sessions"]["prune_interval_seconds"]:
            self.last_prune = now
            try:
                expired = self.store.expired_ids()
            except OSError:
                expired = set()
            self.pending_expired.update(expired)
        for session_id in tuple(self.pending_expired):
            lock = self.session_lock(session_id)
            if not lock.acquire(blocking=False):
                continue
            try:
                if session_has_active_owner(self, session_id):
                    continue
                try:
                    deleted = self.store.delete_expired(session_id)
                except OSError:
                    continue
                self.pending_expired.discard(session_id)
                if not deleted:
                    continue
                with self.live_lock:
                    record = self.live.pop(session_id, None)
                if record is not None:
                    record.worker.close()
            finally:
                lock.release()
        with self.live_lock:
            session_ids = list(self.live)
        for session_id in session_ids:
            lock = self.session_lock(session_id)
            if not lock.acquire(blocking=False):
                continue
            try:
                with self.live_lock:
                    record = self.live.get(session_id)
                if record is None:
                    continue
                ttl = getattr(record.worker, "idle_timeout_seconds",
                              (record.role_config or {}).get("ttl_seconds", self.idle_seconds))
                if ttl > 0 and now - record.last_used >= ttl:
                    with self.live_lock:
                        self.live.pop(session_id, None)
                    record.worker.close()
            finally:
                lock.release()

    def server_close(self) -> None:
        self._workflow_closing = True
        # Wake queued requests before ThreadingHTTPServer joins their threads.
        for manager in getattr(self, "worker_managers", ()):
            manager.shutdown_worker_queue()
        super().server_close()
        with self.live_lock:
            records = list(self.live.values())
            self.live.clear()
        for record in records:
            record.worker.close()
        for thread in tuple(getattr(self, '_workflow_threads', ())):
            thread.join(timeout=5)


def create_server(
    agents: Mapping[str, Callable[[str], dict[str, str]]],
    host: str = "127.0.0.1",
    port: int = 8002,
    session_dir: str | Path | None = None,
    idle_seconds: int = RUNTIME["sessions"]["default_idle_seconds"],
    roles: Mapping[str, dict] | None = None,
    store=None,
    workflow_policy=None,
) -> ChatServer:
    roles = roles or {}
    workflow_policy = validate_policy(workflow_policy or POLICY)
    workflow_slots = threading.BoundedSemaphore(workflow_policy['max_concurrent'])
    workflow_token = secrets.token_urlsafe(32)
    starting_requests = {}
    starting_requests_lock = threading.Lock()
    class Handler(BaseHTTPRequestHandler):
        def _log_request(self, body) -> None:
            self._request_id = uuid.uuid4().hex[:12]
            print(json.dumps({
                "event": "request", "request_id": self._request_id,
                "client_ip": self.client_address[0],
                "client_port": self.client_address[1],
                "user_agent": self.headers.get("User-Agent"),
                "method": self.command, "path": self.path, "body": _log_body(body),
            }, ensure_ascii=False), file=sys.stderr, flush=True)

        def _workspace(self, saved: dict, live: ChatRecord | None = None) -> str | None:
            if live is not None:
                return getattr(live.worker, "workspace_path", None)
            return None

        def _begin_progress(self, session_id, *, role=None, role_config=None, agent=None) -> None:
            meta = (role_config or {}).get('_ax_delegation', {})
            runner = agents.get(agent) if isinstance(agent, str) else None
            self._progress_scope = {'role': role, 'session_id': session_id,
                'model': ProgressModel(getattr(runner, 'model', None), provider=getattr(runner, 'model_provider', None)),
                'root_session_id': meta.get('root_session_id') or session_id,
                'parent_session_id': meta.get('parent_session_id')}
            emit_progress('accepted')

        def _progress(self, message: str, *, finished: bool = False) -> None:
            scope = getattr(self, '_progress_scope', None) or {'role': None}
            message = scoped_progress(message=message, **scope)
            if message is None:
                return
            if progress := getattr(self, '_turn_progress', None):
                progress.update(message, finished=finished)
            if (sid := getattr(self, '_work_session_id', None)) and (receipt := evidence_event(message)):
                event = json.loads(message)
                if (event.get('agent_session_id') == sid
                        or 'agent_session_id' not in event and 'agent_role' not in event):
                    self.server.store.record_evidence(sid, receipt)
            if not getattr(self, '_wants_progress', False):
                return
            if not is_progress_message(message) or getattr(self, '_progress_broken', False):
                return
            try:
                if not getattr(self, '_stream_started', False):
                    self.connection.settimeout(5)
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/x-ndjson; charset=utf-8')
                    self.send_header('X-Content-Type-Options', 'nosniff')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('X-Accel-Buffering', 'no')
                    self.end_headers()
                    self._stream_started = True
                    self.close_connection = True
                self.wfile.write((json.dumps({'type': 'progress', 'message': message}, ensure_ascii=False) + '\n').encode())
                self.wfile.flush()
            except OSError:
                self._progress_broken = True

        def _reply(self, status: int, payload: dict) -> None:
            if status == 503 and (incidents := getattr(self.server, 'incidents', None)):
                incidents.http_503.set()
            if getattr(self, '_wants_progress', False) and getattr(self, '_progress_scope', None) is None:
                self._begin_progress(payload.get('sessionId'), role=payload.get('role'))
            if getattr(self, '_stream_started', False) or getattr(self, '_turn_progress', None):
                self._progress(format_progress('completed' if status < 400 else 'failed', status=status), finished=True)
            if getattr(self, '_stream_started', False):
                if not getattr(self, '_progress_broken', False):
                    self.wfile.write((json.dumps({'type': 'result', 'status': status, 'result': payload}, ensure_ascii=False) + '\n').encode())
                    self.wfile.flush()
            else:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            print(json.dumps({
                "event": "response", "request_id": self._request_id,
                "client_ip": self.client_address[0],
                "method": self.command, "path": self.path,
                "status": status, "body": _log_body(payload),
            }, ensure_ascii=False), file=sys.stderr, flush=True)

        def do_GET(self) -> None:
            self._log_request(None)
            try:
                self._get()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except OSError:
                self._reply(500, {"error": "session storage failed"})

        def _get(self) -> None:
            if self.path == "/healthz":
                self._reply(200, {"status": "ok"})
            elif self.path == "/chats":
                with self.server.live_lock:
                    statuses = {sid: getattr(record.worker, "status", "running")
                                for sid, record in self.server.live.items()}
                    progress = {sid: record.progress.snapshot() if record.progress else None
                                for sid, record in self.server.live.items()}
                self._reply(200, {"chats": [
                    {
                        "sessionId": saved["sessionId"],
                        "agent": saved["agent"],
                        "role": saved.get("role"),
                        "createdAt": saved.get("createdAt", saved["updatedAt"]),
                        "expiresAt": (expiry.isoformat() if (expiry := self.server.store.expires_at(saved))
                                      else None),
                        "updatedAt": saved["updatedAt"],
                        "turns": saved["turns"],
                        "status": statuses.get(saved["sessionId"], 'running' if
                            ((saved.get('roleConfig') or {}).get('_ax_delegation') or {}).get('state')
                            in {'TASK_STATE_SUBMITTED', 'TASK_STATE_WORKING'} else 'stopped'),
                        "progress": progress.get(saved["sessionId"]),
                        "workflow": public_workflow(saved),
                        "parentSessionId": ((saved.get('roleConfig') or {}).get('_ax_delegation') or {}).get('parent_session_id'),
                        "rootSessionId": ((saved.get('roleConfig') or {}).get('_ax_delegation') or {}).get('root_session_id'),
                        "runId": ((saved.get('roleConfig') or {}).get('_ax_delegation') or {}).get('run_id'),
                        "runStates": {r['run_id']:r['state'] for r in (saved.get('roleConfig') or {}).get('_workflow_runs',[])},
                        "outcomeStatus": (((saved.get('roleConfig') or {}).get('_ax_delegation') or {}).get('outcome') or {}).get('status'),
                        "outcomeReason": public_outcome_reason(
                            ((saved.get('roleConfig') or {}).get('_ax_delegation') or {}).get('outcome')),
                        "waitingFor": (getattr(getattr(self.server,'delegation',None),'wait_state',lambda _:None)(saved['sessionId'])
                            or ((saved.get('roleConfig') or {}).get('_workflow') or {}).get('waiting_for')),
                    }
                    for saved in self.server.store.chat_summaries()
                ]})
            elif self.path.startswith("/chats/"):
                session_id = self.path.removeprefix("/chats/")
                lock = self.server.session_lock(session_id)
                acquired = lock.acquire(blocking=False)
                try:
                    self._get_chat(session_id, busy=not acquired)
                finally:
                    if acquired:
                        lock.release()
            else:
                self._reply(404, {"error": "not found"})

        def _get_chat(self, session_id: str, *, busy: bool = False) -> None:
            saved = self.server.store.get(session_id)
            if saved is None:
                self._reply(404, {"error": "unknown sessionId"})
            else:
                with self.server.live_lock:
                    live = self.server.live.get(session_id)
                if live and not busy and not live.worker.is_alive():
                    live.worker.close()
                    with self.server.live_lock:
                        self.server.live.pop(session_id, None)
                    live = None
                child_state = ((saved.get('roleConfig') or {}).get('_ax_delegation') or {}).get('state')
                stored_status = 'running' if child_state in {'TASK_STATE_SUBMITTED', 'TASK_STATE_WORKING'} else 'stopped'
                if live:
                    status = "running" if busy else getattr(live.worker, "status", "running")
                else:
                    status = stored_status
                workflow = public_workflow(saved, include_result=True)
                meta = (saved.get('roleConfig') or {}).get('_workflow') or {}
                if workflow and workflow.get('reason') != 'user_input_required' and can_continue(meta) and not busy:
                    delegation = getattr(self.server, 'delegation', None)
                    available = delegation.retained_children(session_id) if delegation else set()
                    workflow['result']['outcome'] = recovery_outcome(meta, available)
                self._reply(200, {
                    "sessionId": session_id, "agent": saved["agent"],
                    "role": saved.get("role"),
                    "createdAt": saved.get("createdAt", saved["updatedAt"]),
                    "expiresAt": (expiry.isoformat() if (expiry := self.server.store.expires_at(saved))
                                  else None),
                    "status": status,
                    "progress": live.progress.snapshot() if live and live.progress else None,
                    "workflow": workflow,
                    "runs": (saved.get('roleConfig') or {}).get('_workflow_runs', []) +
                            ([{k:v for k,v in (saved.get('roleConfig') or {}).get('_workflow', {}).items()
                               if k in {'run_id','started_at','finished_at','deadlineAt','state','turns'}}]
                             if (saved.get('roleConfig') or {}).get('_workflow') else []),
                    "work": build_work_status(saved, self.server.store.related_chats(
                        ((saved.get('roleConfig') or {}).get('_ax_delegation') or {}).get('root_session_id', session_id))),
                    "artifacts": ((saved.get('roleConfig') or {}).get('_ax_delegation', {}).get('outcome')
                                  or (saved.get('roleConfig') or {}).get('_workflow', {}).get('outcome')
                                  or {}).get('artifacts', []),
                    "interventions": self.server.store.recent_interventions(session_id),
                    "container": live.worker.container_name if live else None,
                    "workspace": self._workspace(saved, live),
                    "turns": len(saved["messages"]) // 2,
                })

        def _read_payload(self) -> dict | None:
            if self.headers.get_content_type() != "application/json":
                self._log_request(None)
                self._reply(415, {"error": "Content-Type must be application/json"})
                return None
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if not 0 < length <= MAX_REQUEST_BYTES:
                self._log_request(None)
                self._reply(413, {"error": "invalid request size"})
                return None
            try:
                payload = json.loads(self.rfile.read(length))
            except OSError:
                self._log_request({"read_error": True})
                raise
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._log_request({"invalid_json": True})
                self._reply(400, {"error": "invalid JSON"})
                return None
            self._log_request(payload)
            if not isinstance(payload, dict):
                self._reply(400, {"error": "JSON object is required"})
                return None
            return payload

        def _task(self, payload: dict) -> None:
            task = payload.get("task")
            if not isinstance(task, str) or not task.strip() or len(task) > MAX_TASK_LENGTH:
                self._reply(400, {"error": f"task must be a nonempty string up to {MAX_TASK_LENGTH} characters"})
                return
            role = payload.get("role")
            if role is not None and (not isinstance(role, str) or role not in roles):
                self._reply(404, {"error": "unknown role"})
                return
            role_config = roles.get(role) if role else None
            if not role_config and "agent" not in payload:
                self._reply(400, {"error": "agent or role is required"})
                return
            agent = role_config["agent"] if role_config else payload["agent"]
            if role_config and "agent" in payload and payload["agent"] != agent:
                self._reply(409, {"error": "role uses another agent"})
                return
            if not isinstance(agent, str) or agent not in agents:
                self._reply(404, {"error": "unknown agent"})
                return
            if hasattr(agents[agent], "start_chat"):
                self._message({"agent": agent, "role": role, "message": task.strip(),
                               **({'disableDelegation': payload['disableDelegation']}
                                  if 'disableDelegation' in payload else {}),
                               **({'requestId': payload['requestId']} if 'requestId' in payload else {})})
                return
            self._begin_progress(None, role=role, role_config=role_config, agent=agent)
            result = agents[agent](task.strip(), role_config) if role_config else agents[agent](task.strip())
            if role_config:
                result = {**result, "role": role, "agent": agent}
            self._reply(200, result)

        def _message(self, payload: dict) -> None:
            if 'disableDelegation' in payload and type(payload['disableDelegation']) is not bool:
                self._reply(400, {'error': 'disableDelegation must be a boolean'})
                return
            session_id = payload.get("sessionId")
            if 'resumeRunId' in payload:
                if set(payload) - {'sessionId', 'resumeRunId', 'answers'} or not isinstance(session_id, str):
                    self._reply(400, {'error': 'continuation requires sessionId, resumeRunId and optionally answers'})
                    return
                with self.server.session_lock(session_id):
                    saved = self.server.store.get(session_id)
                    config = (saved or {}).get('roleConfig') or {}
                    previous = config.get('_workflow') or {}
                    if (not can_continue(previous) or previous['run_id'] != payload['resumeRunId']
                            or config.get('_ax_delegation') or config.get('_ax_cron') or not saved.get('role')):
                        self._reply(409, {'error': 'workflow is no longer available for continuation'})
                        return
                    outcome = previous['outcome']
                    if outcome.get('reason') == 'user_input_required':
                        if not valid_answers(outcome.get('questions'), payload.get('answers')):
                            self._reply(409, {'error': 'answer every pending question for this run'})
                            return
                    elif 'answers' in payload:
                        self._reply(409, {'error': 'no pending questions for this run'})
                        return
                    self._begin_progress(session_id, role=saved['role'], role_config=config, agent=saved['agent'])
                    self._coordinated_message(payload)
                return
            if session_id is None:
                new_session_id = uuid.uuid4().hex[:16]
                request_id = payload.get('requestId')
                coordinated = (isinstance(payload.get('role'), str)
                               and role_policy(roles.get(payload['role']), workflow_policy))
                claimed = coordinated and request_id is not None
                if claimed:
                    # Reserve the ID before startup, when no durable session exists yet.
                    # Keep the guard out of worker startup/execution so other IDs proceed.
                    with starting_requests_lock:
                        if not self._workflow_request(payload, payload.get('message')):
                            return
                        pending = starting_requests.get(request_id)
                        if pending and not self._workflow_request(payload, payload.get('message'), pending):
                            return
                        starting_requests[request_id] = {'sessionId': new_session_id,
                            'role': payload['role'], 'roleConfig': {
                                '_disable_delegation': payload.get('disableDelegation', False),
                                '_workflow': {'request_id': request_id, 'state': 'running',
                                              'original_task': payload.get('message')}}}
                role = payload.get('role')
                config = roles.get(role, {}) if isinstance(role, str) else {}
                self._begin_progress(new_session_id, role=role, agent=config.get('agent', payload.get('agent')))
                try:
                    with self.server.session_lock(new_session_id):
                        self._coordinated_message(payload, new_session_id)
                finally:
                    if claimed:
                        with starting_requests_lock:
                            starting_requests.pop(request_id, None)
            elif isinstance(session_id, str):
                cron = getattr(self.server, 'cron', None)
                if cron is not None and cron.is_active(session_id):
                    self._reply(409, {'error': 'cron task is still active; retry after it finishes',
                                      'sessionId': session_id})
                    return
                saved = self.server.store.get(session_id)
                self._begin_progress(session_id, role=saved.get('role') if saved else None,
                                     role_config=saved.get('roleConfig') if saved else None,
                                     agent=saved.get('agent') if saved else None)
                if saved and 'disableDelegation' in payload and payload['disableDelegation'] != bool(
                        (saved.get('roleConfig') or {}).get('_disable_delegation')):
                    self._reply(409, {'error': 'disableDelegation cannot change for an existing session'})
                    return
                meta = (saved.get('roleConfig') or {}).get('_workflow') if saved else None
                child = (saved.get('roleConfig') or {}).get('_ax_delegation', {}) if saved else {}
                recovering = secrets.compare_digest(self.headers.get('X-Popot-Workflow-Recovery', ''), workflow_token)
                if not recovering and (meta and meta.get('state') == 'running' or
                        child.get('state') in {'TASK_STATE_SUBMITTED', 'TASK_STATE_WORKING'}):
                    message = payload.get('message')
                    request_id = payload.get('requestId')
                    if not isinstance(message, str) or not message.strip() or len(message) > MAX_TASK_LENGTH:
                        self._reply(400, {'error': f'message must be a nonempty string up to {MAX_TASK_LENGTH} characters'})
                        return
                    if request_id is not None and (not isinstance(request_id, str)
                            or not request_id.strip() or len(request_id) > 256):
                        self._reply(400, {'error': 'requestId must be a nonempty string up to 256 characters'})
                        return
                    if meta and request_id is not None and request_id == meta.get('request_id'):
                        self._reply(409, {'error': WORKFLOW_RUNNING_ERROR,
                                          'sessionId': session_id})
                        return
                    if (payload.get('role') not in (None, saved['role']) or
                            payload.get('agent') not in (None, saved['agent'])):
                        self._reply(409, {'error': 'sessionId belongs to another role or agent'})
                        return
                    try:
                        item = self.server.store.enqueue_intervention(session_id, message.strip(), request_id)
                    except ValueError as exc:
                        self._reply(409, {'error': str(exc)})
                        return
                    except OverflowError:
                        self._reply(429, {'error': 'too many pending comments'})
                        return
                    if item is None:
                        self._reply(404, {'error': 'unknown sessionId'})
                        return
                    self._reply(202, {'sessionId': session_id, 'interventionId': item['id'],
                                      'status': item['status']})
                    return
                if meta and not recovering:
                    # A running session was answered from the queue above, so this
                    # path only reconciles ids for a session that is not running.
                    if not self._workflow_request(payload, payload.get('message'), saved):
                        return
                with self.server.session_lock(session_id):
                    # Another request may have completed while this one waited for startup.
                    saved = self.server.store.get(session_id)
                    if (saved and (saved.get('roleConfig') or {}).get('_workflow') and not recovering
                            and not self._workflow_request(payload, payload.get('message'), saved)):
                        return
                    self._coordinated_message(payload)
            else:
                self._message_locked(payload)

        def _workflow_request(self, payload, message, saved=None):
            request_id = payload.get('requestId')
            if request_id is None:
                return True
            if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 256:
                self._reply(400, {'error': 'requestId must be a nonempty string up to 256 characters'})
                return False
            candidates = [saved] if saved else self.server.store.request_chats(request_id)
            for item in candidates:
                meta = (item.get('roleConfig') or {}).get('_workflow', {})
                if meta.get('request_id') != request_id:
                    continue
                if ('disableDelegation' in payload and payload['disableDelegation'] != bool(
                        (item.get('roleConfig') or {}).get('_disable_delegation'))):
                    self._reply(409, {'error': 'requestId belongs to another delegation setting'})
                elif meta.get('original_task') != message or (payload.get('role') is not None
                        and payload['role'] != item.get('role')):
                    self._reply(409, {'error': 'requestId belongs to another task or role'})
                elif meta.get('state') == 'running':
                    self._reply(409, {'error': WORKFLOW_RUNNING_ERROR,
                                      'sessionId': item['sessionId']})
                else:
                    result = public_workflow(item, include_result=True)['result']
                    self._reply(200, {'sessionId': item['sessionId'], 'role': item.get('role'),
                                      'agent': item['agent'], **result})
                return False
            return True

        def _coordinated_message(self, payload, new_session_id=None):
            saved = self.server.store.get(payload['sessionId']) if isinstance(payload.get('sessionId'), str) else None
            role = saved.get('role') if saved else payload.get('role')
            if saved:
                config = saved.get('roleConfig')
            elif isinstance(role, str):
                config = roles.get(role)
            else:
                config = None
            selected_policy = role_policy(config, workflow_policy, stored=bool(saved)) if role is not None else None
            if selected_policy is None:
                return self._message_locked(payload, new_session_id)
            if not workflow_slots.acquire(blocking=False):
                self._reply(429, {'error': 'autonomous workflow capacity reached'})
                return
            try:
                previous = (saved.get('roleConfig') or {}).get('_workflow', {}) if saved else {}
                recovering = secrets.compare_digest(self.headers.get('X-Popot-Workflow-Recovery', ''), workflow_token)
                if recovering and (previous.get('state') != 'running' or not recoverable_phase(previous)
                        or payload.get('recoveryPoint') != [previous['run_id'], previous['phase'], previous['turns']]):
                    self._reply(409, {'error': 'workflow checkpoint is no longer pending'})
                    return
                if ('resumeRunId' not in payload and not recovering and previous.get('state') == 'blocked'
                        and (previous.get('outcome') or {}).get('reason') == 'user_input_required'):
                    self._reply(409, {'error': 'Use answer_questions with the current inputRunId from get_chat '
                                               'or --respond with the root session ID.'})
                    return
                if 'resumeRunId' in payload:
                    delegation = getattr(self.server, 'delegation', None)
                    available = delegation.retained_children(saved['sessionId']) if delegation else set()
                    self._workflow = continue_run(selected_policy, previous, available, payload.get('answers'))
                    payload = {**payload, 'message': self._workflow.continuation(compact=True)}
                else:
                    self._workflow = WorkflowRun(selected_policy, payload.get('message', ''), previous if recovering else None)
                self._run_history = run_history(saved, self._workflow)
                if saved and not recovering and 'resumeRunId' not in payload:
                    authority = list(previous.get('authorization', [previous['original_task']] if previous.get('original_task') else []))
                    if not authority or authority[-1] != payload.get('message',''):
                        authority.append(payload.get('message',''))
                    self._workflow.set_authorization(authority)
                if payload.get('requestId'):
                    self._workflow.meta['request_id'] = payload['requestId']
                if recovering and previous.get('checkpoint'):
                    checkpoint = dict(previous['checkpoint'])
                    checkpoint.setdefault('run_id', self._workflow.meta['run_id'])
                    self._workflow.meta['checkpoint'] = checkpoint
                self._message_locked(payload, new_session_id)
            finally:
                workflow_slots.release()

        def _message_locked(self, payload: dict, new_session_id: str | None = None) -> None:
            message = payload.get("message")
            if not isinstance(message, str) or not message.strip() or len(message) > MAX_TASK_LENGTH:
                self._reply(400, {"error": f"message must be a nonempty string up to {MAX_TASK_LENGTH} characters"})
                return
            session_id = payload.get("sessionId")
            if session_id is None:
                role = payload.get("role")
                if role is not None and (not isinstance(role, str) or role not in roles):
                    self._reply(404, {"error": "unknown role"})
                    return
                role_config = roles.get(role) if role else None
                if not role_config and "agent" not in payload:
                    self._reply(400, {"error": "agent or role is required"})
                    return
                agent = role_config["agent"] if role_config else payload["agent"]
                if role_config and "agent" in payload and payload["agent"] != agent:
                    self._reply(409, {"error": "role uses another agent"})
                    return
                if not isinstance(agent, str) or agent not in agents:
                    self._reply(404, {"error": "unknown agent"})
                    return
                session_id = new_session_id
                if payload.get('disableDelegation'):
                    role_config = {**(role_config or {}), '_disable_delegation': True,
                                   'allowed_roles': [],
                                   'instructions': (role_config or {}).get('instructions', '') +
                                   '\n\n' + render_prompt('delegation/disabled')}
                if getattr(agents[agent], "retain_session_history", False):
                    role_config = {**(role_config or {}), "_retain_history": True}
                if getattr(self, '_workflow', None):
                    role_config = {**(role_config or {}), '_workflow':self._workflow.meta,
                                   '_workflow_runs':self._run_history}
                worker_config = {k: v for k, v in (role_config or {}).items() if k not in {'_workflow','_workflow_runs'}}
                if getattr(self, '_workflow', None):
                    worker_config['_workflow_coordinator'] = True
                    worker_config['timeout_seconds'] = self._workflow.policy['turn_seconds']
                    worker_config['_ax_metrics_call_id'] = self._workflow.meta.get('request_id', '')
                worker_kwargs = {'deadline': self._workflow.deadline} if getattr(self, '_workflow', None) else {}
                worker = (agents[agent].start_chat(session_id, worker_config, **worker_kwargs) if worker_config
                          else agents[agent].start_chat(session_id))
                if getattr(self, '_workflow', None):
                    self._workflow.meta['phase'] = 'queued'
                record = ChatRecord(agent, worker, [], role, role_config)
                with self.server.live_lock:
                    self.server.live[session_id] = record
                try:
                    self.server.store.save(session_id, agent, [], role, role_config)
                except OSError:
                    worker.close()
                    with self.server.live_lock:
                        self.server.live.pop(session_id, None)
                    raise
            else:
                if not isinstance(session_id, str):
                    self._reply(400, {"error": "sessionId must be a string"})
                    return
                saved = self.server.store.get(session_id)
                if saved is None:
                    self._reply(404, {"error": "unknown sessionId"})
                    return
                agent = saved["agent"]
                if agent not in agents:
                    self._reply(503, {"error": "saved agent profile is unavailable"})
                    return
                if "agent" in payload and payload["agent"] != agent:
                    self._reply(409, {"error": "sessionId belongs to another agent"})
                    return
                role = saved.get("role")
                role_config = saved.get("roleConfig")
                if getattr(self, '_workflow', None):
                    role_config = {**(role_config or {}), '_workflow':self._workflow.meta,
                                   '_workflow_runs':self._run_history}
                if getattr(agents[agent], "retain_session_history", False):
                    role_config = {**(role_config or {}), "_retain_history": True}
                if "role" in payload and payload["role"] != role:
                    self._reply(409, {"error": "sessionId belongs to another role"})
                    return
                with self.server.live_lock:
                    record = self.server.live.get(session_id)
                idle_limit = getattr(record.worker, "idle_timeout_seconds", 0) if record else 0
                if record is not None and idle_limit > 0 \
                        and time.monotonic() - record.last_used >= idle_limit:
                    record.worker.close()
                    with self.server.live_lock:
                        self.server.live.pop(session_id, None)
                    record = None
                if record is not None and hasattr(record.worker, "resume"):
                    try:
                        # Resume must finish before any new model/tool execution.
                        delegation = getattr(self.server, 'delegation', None)
                        if 'resumeRunId' in payload and delegation:
                            delegation.resume_parent(session_id, record.worker, self._workflow.deadline)
                        else:
                            record.worker.resume()
                    except AgentResumeError:
                        # The shorter failed-resume idle window starts now, after the approval wait.
                        record.last_used = time.monotonic()
                        raise
                    except AgentRunError:
                        record.worker.close()
                        with self.server.live_lock:
                            self.server.live.pop(session_id, None)
                        record = None
                if record is not None and not record.worker.is_alive():
                    record.worker.close()
                    with self.server.live_lock:
                        self.server.live.pop(session_id, None)
                    record = None
                if record is not None and 'resumeRunId' in payload:
                    record.worker.restore(saved['messages'], checkpoint=self._workflow.meta['checkpoint'])
                if record is None:
                    worker_config = {k: v for k, v in (role_config or {}).items() if k not in {'_workflow','_workflow_runs'}}
                    if getattr(self, '_workflow', None):
                        worker_config['_workflow_coordinator'] = True
                        worker_config['timeout_seconds'] = self._workflow.policy['turn_seconds']
                        worker_config['_ax_metrics_call_id'] = self._workflow.meta.get('request_id', '')
                    worker_kwargs = {'deadline': self._workflow.deadline} if getattr(self, '_workflow', None) else {}
                    worker = (agents[agent].start_chat(session_id, worker_config, **worker_kwargs) if worker_config
                              else agents[agent].start_chat(session_id))
                    try:
                        checkpoint = (role_config or {}).get('_workflow', {}).get('checkpoint')
                        if isinstance(checkpoint, dict):
                            worker.restore(saved['messages'], checkpoint=checkpoint)
                        else:
                            worker.restore(saved["messages"])
                    except Exception:
                        worker.close()
                        raise
                    record = ChatRecord(agent, worker, saved["messages"], role, role_config)
                    with self.server.live_lock:
                        self.server.live[session_id] = record
            with self.server.live_lock:
                record.progress = TurnProgress(session_id)
                self._turn_progress = record.progress
                self._work_session_id = session_id
            result = run_root(self.server, session_id, record, message,
                getattr(self, '_workflow', None), role_config=role_config,
                delegation=getattr(agents[record.agent], 'delegation', None))
            self._reply(200, {
                "sessionId": session_id, "container": record.worker.container_name,
                "answer": result["answer"], "role": record.role, "agent": record.agent,
                "workspace": getattr(record.worker, "workspace_path", None),
                **(continuation_fields(self._workflow.meta, result.get('outcome'))
                   if getattr(self, '_workflow', None) else {}),
                **({'outcome': result['outcome']} if 'outcome' in result else {}),
            })

        def do_POST(self) -> None:
            self._progress_scope = None
            self._turn_progress = None
            self._work_session_id = None
            if self.path not in {"/tasks", "/messages"}:
                self._log_request(None)
                self._reply(404, {"error": "not found"})
                return
            payload = self._read_payload()
            if payload is None:
                return
            try:
                streaming = self.headers.get('Accept') == 'application/x-ndjson'
                self._wants_progress = streaming
                with observe_progress(self._progress):
                    if self.path == "/tasks":
                        self._task(payload)
                    else:
                        self._message(payload)
            except subprocess.TimeoutExpired:
                self._reply(504, {"error": "agent timed out"})
            except FileNotFoundError:
                self._reply(503, {"error": "AX runtime executable or file is unavailable"})
            except AgentConfigurationError as exc:
                self._reply(503, {"error": str(exc)})
            except (WorkerCapacityTimeout, AgentResumeError) as exc:
                self._reply(503, {"error": str(exc)})
            except AgentRunError as exc:
                self._reply(502, {"error": str(exc)})
            except (BrokenPipeError, ConnectionResetError):
                pass
            except OSError:
                self._reply(500, {"error": "session storage failed"})

        def do_DELETE(self) -> None:
            self._log_request(None)
            try:
                self._delete()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except OSError:
                self._reply(500, {"error": "session storage failed"})

        def _delete(self) -> None:
            if not self.path.startswith("/chats/"):
                self._reply(404, {"error": "not found"})
                return
            session_id = self.path.removeprefix("/chats/")
            with self.server.session_lock(session_id):
                self._delete_chat(session_id)

        def _delete_chat(self, session_id: str) -> None:
            if self.server.store.get(session_id) is None:
                self._reply(404, {"error": "unknown sessionId"})
                return
            if session_has_active_owner(self.server, session_id):
                self._reply(409, {"error": "session is owned by an active task"})
                return
            with self.server.live_lock:
                record = self.server.live.pop(session_id, None)
            if record is not None:
                record.worker.close()
            self.server.store.delete(session_id)
            self._reply(200, {"status": "closed"})

    directory = session_dir or PROJECT_ROOT / ".sessions"
    server = ChatServer((host, port), Handler, directory, idle_seconds, store)
    server.worker_managers = tuple({id(runner): runner for runner in agents.values()
        if getattr(runner, "queues_worker_start", False)
        and hasattr(runner, "shutdown_worker_queue")}.values())
    server._workflow_recovering = set()
    server._workflow_threads = set()
    server.workflow_recovery = lambda: recover_workflows(server, workflow_policy, workflow_token)
    return server
