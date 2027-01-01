"""Connect role-selected MCP stdio and authenticated HTTPS servers."""

import asyncio
import json
import hashlib
from copy import deepcopy
import os
import sys
import time
import socket
import ssl
from contextvars import ContextVar
from urllib.parse import urlsplit
from contextlib import asynccontextmanager
from pathlib import Path

from popot_agents.network import NetworkSetupUnavailable, reachable, service_url
from popot_agents.runtime_config import MEMORY, RUNTIME
from popot_agents.progress import trace_event
from popot_agents.tools import MAX_TOOL_OUTPUT, command_env, preserve_tool_output, safe_tool_env


_discovery_state = ContextVar('mcp_discovery_state', default=None)
_result_observer = ContextVar('mcp_result_observer', default=None)


def _stage(name):
    state = _discovery_state.get()
    if state is not None:
        state['stage'] = name


async def _response_received(_response):
    state = _discovery_state.get()
    if state is not None and state['stage'] == 'https':
        state['stage'] = 'initialize'
    await asyncio.sleep(0)


class CatalogMismatch(RuntimeError):
    """The role requires tools missing from the negotiated catalog."""


_ERROR_CODES = {'ConnectTimeout': 'connect_timeout', 'ConnectError': 'connect_error',
                'ReadTimeout': 'read_timeout', 'RemoteProtocolError': 'protocol_error'}


def _immediate_reason(error):
    for error_type, reason in ((CatalogMismatch, 'catalog_mismatch'),
                               (socket.gaierror, 'dns_error'), (ssl.SSLError, 'tls_error')):
        if isinstance(error, error_type):
            return reason
    status = getattr(getattr(error, 'response', None), 'status_code', None)
    if isinstance(status, int) and 100 <= status <= 599:
        return f'http_{status}'
    return None


def _error_reason(error, stage, reason):
    code = _ERROR_CODES.get(type(error).__name__)
    if code:
        return code
    if isinstance(error, ConnectionError):
        return 'connect_error'
    if isinstance(error, TimeoutError) and reason == 'discovery_error':
        return {'dns': 'dns_timeout', 'https': 'connect_timeout'}.get(stage, 'deadline_exceeded')
    return reason


def _discovery_reason(exc, stage):
    """Classify exception chains without copying server messages into telemetry."""
    visited, pending = set(), [exc]
    reason = 'discovery_error'
    while pending:
        error = pending.pop()
        if id(error) in visited:
            continue
        visited.add(id(error))
        immediate = _immediate_reason(error)
        if immediate:
            return immediate
        reason = _error_reason(error, stage, reason)
        pending.extend(getattr(error, 'exceptions', ()))
        if error.__cause__ or error.__context__:
            pending.append(error.__cause__ or error.__context__)
    return reason


class MCPToolError(RuntimeError):
    """The server returned isError: the model may correct its tool arguments."""


class MCPTransportError(MCPToolError):
    """No confirmed response; external effects must be checked before retrying."""


_RESUMABLE_READS = {
    'github': {
        'get_me', 'get_commit', 'get_file_contents', 'search_repositories', 'list_branches',
        'pull_request_read', 'list_pull_requests', 'actions_list', 'actions_get', 'get_job_logs',
        'get_code_scanning_alert', 'list_code_scanning_alerts', 'get_dependabot_alert',
        'list_dependabot_alerts', 'get_secret_scanning_alert', 'list_secret_scanning_alerts',
    },
    'sonarqube': {
        'list_pull_requests', 'search_security_hotspots', 'search_files_by_coverage',
        'get_file_coverage_details', 'get_component_measures', 'search_sonar_issues_in_projects',
        'get_project_quality_gate_status', 'show_security_hotspot',
    },
    'cognee': {'memory_status', 'recall', 'code_dependencies'},
}


def resumable_read(selected):
    return selected and selected['native_name'] in _RESUMABLE_READS.get(selected['server'], ())


def offline_service(alias, servers, exc):  # NOSONAR (S3776)
    """Distinguish a failed local gateway from its unreachable upstream."""
    if alias not in _RESUMABLE_READS:
        return None
    if isinstance(exc, MCPToolError) and not isinstance(exc, MCPTransportError):
        if alias == 'github':
            return None
        if alias == 'sonarqube':
            alias = 'sonarcloud'
    else:
        reason = _discovery_reason(exc, 'https')
        if reason.startswith('http_') or reason in {'tls_error', 'catalog_mismatch'}:
            return None
        if (reason == 'discovery_error' and not isinstance(exc, (MCPTransportError, OSError))
                and not _retryable_discovery_error(exc)):
            return None
    url = service_url(alias, servers)
    if url and not reachable(url):
        return alias
    if alias == 'sonarqube' and not reachable(service_url('sonarcloud', servers)):
        return 'sonarcloud'


def _bearer_token(config):
    name = config.get('bearer_token_env', '')
    if name == 'AX_HARNESS2_GITHUB_TOKEN' \
            and config.get('url') == 'https://api.githubcopilot.com/mcp/x/all/readonly':
        return os.environ.get(name)
    return safe_tool_env().get(name)


def _stdio_env(command):
    env = command_env()
    if len(command) == 2 and command[0] in ('python', sys.executable):
        credentials = {
            Path(__file__).with_name('cognee_memory.py'): ('COGNEE_API_URL', 'COGNEE_PASSWORD'),
            Path(__file__).parents[2] / 'evals' / 'operator_tools.py': ('PHOENIX_API_KEY',),
        }.get(Path(command[1]), ())
        if credentials:
            selected = safe_tool_env()
            env.update({key: selected[key] for key in credentials if key in selected})
    return env


def _parameters(config: dict):
    from mcp import StdioServerParameters

    command = config["command"]
    return StdioServerParameters(command=sys.executable,
                                 args=["-I", str(Path(__file__).with_name("tool_launcher.py")),
                                       *command],
                                 env=_stdio_env(command))


@asynccontextmanager
async def _streams(config: dict):
    if "url" in config:
        headers = {}
        if 'bearer_token_env' in config:
            token = _bearer_token(config)
            if not token:
                raise ValueError(f"required MCP environment variable is missing or not selected: {config['bearer_token_env']}")
            headers['Authorization'] = f'Bearer {token}'
        import httpx2
        from mcp.client.streamable_http import streamable_http_client

        async with (httpx2.AsyncClient(headers=headers, event_hooks={'response': [_response_received]},
                                      follow_redirects=False,
                                      # Outer discovery/tool deadlines still apply.
                                      timeout=httpx2.Timeout(RUNTIME['timeouts']['mcp_http_seconds'],
                                          read=RUNTIME['timeouts']['mcp_sse_read_seconds'])) as client,
                    streamable_http_client(config["url"], http_client=client) as (read, write)):
            yield read, write
    else:
        from mcp.client.stdio import stdio_client

        async with stdio_client(_parameters(config)) as streams:
            yield streams


def _error_text(config: dict, exc: Exception) -> str:
    def details(error: BaseException) -> str:
        # anyio uses native ExceptionGroup or its Python 3.10 backport.
        children = getattr(error, "exceptions", ())
        if children:
            return "; ".join(details(child) for child in children)
        name = 'RuntimeError' if isinstance(error, CatalogMismatch) else type(error).__name__
        return f"{name}: {error}"

    text = details(exc)
    token = _bearer_token(config)
    text = text.replace(token, "[REDACTED]") if token else text
    return text[:MAX_TOOL_OUTPUT]


async def _discover_one(alias: str, config: dict) -> dict:
    from mcp import Client

    # The SDK negotiates modern MCP and falls back for older tool servers.
    _stage('https' if config.get('url', '').startswith('https://') else 'initialize')
    async with Client(_streams(config)) as client:
        _stage('tools/list')
        listed, cursors = {}, set()
        cursor = None
        while True:
            page = await client.list_tools(cursor=cursor)
            listed.update({tool.name: tool for tool in page.tools})
            cursor = page.next_cursor
            if not cursor:
                break
            if cursor in cursors:
                raise RuntimeError("MCP server repeated a tools cursor")
            cursors.add(cursor)
    missing = set(config["tools"]) - listed.keys()
    if missing:
        # The public error prefix is consumed by older delegation services.
        raise CatalogMismatch(f"MCP server {alias} does not expose: {', '.join(sorted(missing))}")
    result = {}
    for native_name in config["tools"]:
        tool = listed[native_name]
        name = f"mcp__{alias}__{native_name}"
        result[name] = {
            "server": alias,
            "native_name": native_name,
            "schema": {"type": "function", "function": {
                "name": name,
                "description": tool.description or f"{alias}: {native_name}",
                "parameters": tool.input_schema,
            }},
        }
    return result


def _retryable_discovery_error(exc: Exception) -> bool:
    try:
        import httpx2 as httpx
    except ImportError:
        return False  # Preserve the original configuration/dependency failure.

    children = getattr(exc, 'exceptions', ())
    if children:
        return all(_retryable_discovery_error(child) for child in children)
    return isinstance(exc, (httpx.NetworkError, httpx.TimeoutException,
                            httpx.RemoteProtocolError))


async def _discover_with_retry(alias: str, config: dict) -> dict:
    policy = RUNTIME['mcp']
    started = time.monotonic()
    for attempt in range(1, policy['discovery_attempts'] + 1):
        state = _discovery_state.get()
        if state is not None:
            state.update(attempt=attempt, stage='initialize')
        trace_event('mcp_discovery_started', server=alias, attempt=attempt)
        try:
            result = await _discover_one(alias, config)
        except Exception as exc:
            if 'url' not in config or attempt == policy['discovery_attempts'] or not _retryable_discovery_error(exc):
                raise
            delay = policy['discovery_backoff_seconds'] * attempt
            trace_event('mcp_discovery_retry', server=alias, attempt=attempt,
                        delay_seconds=delay, stage=(state or {}).get('stage', 'initialize'),
                        elapsed_seconds=round(time.monotonic() - started, 3),
                        reason=_discovery_reason(exc, (state or {}).get('stage')), error=_error_text(config, exc))
            # Only handshake/list_tools are replayed. Sleep and connection
            # cleanup share the caller's existing discovery deadline.
            await asyncio.sleep(delay)
        else:
            trace_event('mcp_discovery_completed', server=alias, attempt=attempt,
                        tool_count=len(result), elapsed_seconds=round(time.monotonic()-started, 3))
            return result


class DiscoveryCache:
    """Schemas only, scoped to one live conversation; never cached tool results."""
    def __init__(self):
        self.entries = {}
        self.warnings = []

    def key(self, config):
        credentials = _bearer_token(config) if 'url' in config else _stdio_env(config['command'])
        return hashlib.sha256(json.dumps([config, credentials], sort_keys=True).encode()).hexdigest()

    def invalidate(self, alias):
        self.entries.pop(alias, None)


def discover_tools(servers: dict, *, timeout_seconds: float | None = None,
                   cache: DiscoveryCache | None = None, network_recovery=False) -> dict:
    discovered = {}
    if cache is not None:
        cache.warnings.clear()
    deadline = time.monotonic() + timeout_seconds if timeout_seconds is not None else None
    for alias, config in sorted(servers.items(), key=lambda item: item[0] == 'cognee' or item[1].get('optional', False)):
        optional = alias == 'cognee' or config.get('optional', False)
        key = cache.key(config) if cache is not None else None
        entry = cache.entries.get(alias) if cache is not None else None
        if entry and entry['key'] == key and (entry['tools'] is not None or time.monotonic() < entry['retry_at']):
            if entry['tools'] is not None:
                discovered.update(deepcopy(entry['tools']))
                trace_event('mcp_discovery_cached', server=alias, elapsed_seconds=0)
            else:
                cache.warnings.append(_optional_warning(alias))
                trace_event('mcp_optional_unavailable', server=alias, cached=True)
            continue
        state = {'stage': 'initialize', 'attempt': 0}
        token = _discovery_state.set(state)
        started = time.monotonic()
        try:
            timeout = RUNTIME["timeouts"]["mcp_discovery_seconds"]
            if alias == 'cognee':
                timeout = min(timeout, MEMORY['timeouts']['memory_session_start_seconds'])
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                timeout = min(timeout, remaining)
            tools = asyncio.run(asyncio.wait_for(_discover_with_retry(alias, config), timeout))
            discovered.update(tools)
            if cache is not None:
                cache.entries[alias] = {'key':key, 'tools':deepcopy(tools)}
        except Exception as exc:
            if network_recovery and alias != 'cognee' and (offline := offline_service(alias, servers, exc)):
                raise NetworkSetupUnavailable(offline) from None
            if optional:
                _optional_failure(alias, key, cache)
                continue
            if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                trace_event('mcp_discovery_failed', server=alias, reason='deadline_exceeded',
                            elapsed_seconds=round(time.monotonic() - started, 3), **state)
                raise RuntimeError(f"MCP server {alias} timed out during discovery") from exc
            trace_event('mcp_discovery_failed', server=alias, error=_error_text(config, exc),
                        reason=_discovery_reason(exc, state['stage']),
                        elapsed_seconds=round(time.monotonic() - started, 3), **state)
            raise RuntimeError(f"MCP server {alias} failed during discovery: {_error_text(config, exc)}") from None
        finally:
            _discovery_state.reset(token)
    return discovered


_GITHUB_PROBE_TIMEOUT = 20


async def probe_github(config):
    """One bounded, read-only probe using the role's own endpoint, token and allowlist."""
    state = {'stage': 'dns', 'attempt': 1}
    token = _discovery_state.set(state)
    started = time.monotonic()

    async def probe():
        url = urlsplit(config['url'])
        if url.scheme != 'https' or not url.hostname:
            raise ValueError('Expected GitHub HTTPS transport')
        port = url.port or 443
        await asyncio.get_running_loop().getaddrinfo(url.hostname, port, type=socket.SOCK_STREAM)
        # Observe TLS on the SDK connection, including its proxy and trust settings.
        return await _discover_one('github', config)

    try:
        async with asyncio.timeout(_GITHUB_PROBE_TIMEOUT):
            tools = await probe()
        result = {'ok': True, 'reason': 'ok', 'tool_count': len(tools)}
    except Exception as exc:
        result = {'ok': False, 'reason': _discovery_reason(exc, state['stage'])}
    finally:
        _discovery_state.reset(token)
    return {**result, **state, 'elapsed_seconds': round(time.monotonic() - started, 3)}


def _optional_warning(alias):
    return ('Project memory MCP is unavailable; using current sources.' if alias == 'cognee' else
            f'MCP server {alias} is unavailable; using current sources.')


def _optional_failure(alias, key, cache):
    trace_event('mcp_optional_unavailable', server=alias, warning=_optional_warning(alias))
    if cache is not None:
        cache.warnings.append(_optional_warning(alias))
        cache.entries[alias] = {'key':key, 'tools':None,
            'retry_at':time.monotonic() + RUNTIME['timeouts']['mcp_discovery_seconds']}


async def _call_one(config: dict, native_name: str, arguments: dict) -> str:
    from mcp import Client

    if config.get('url', '').startswith('https://api.githubcopilot.com/mcp/') \
            and native_name in {'list_secret_scanning_alerts', 'get_secret_scanning_alert'}:
        arguments = {**arguments, 'hide_secret': True}
    result = None
    try:
        async with Client(_streams(config)) as client:
            result = await client.call_tool(native_name, arguments=arguments)
    except (Exception, asyncio.CancelledError) as exc:
        if result is None:
            raise
        # A completed RPC must not become an unknown write when closing its
        # transport fails or the outer deadline cancels cleanup. Preserve the
        # received result, including is_error; cancellation before it propagates.
        trace_event('mcp_cleanup_failed', tool=native_name,
                    error=_error_text(config, exc), result_received=True)
    parts = []
    for item in result.content:
        kind = getattr(item, "type", None)
        if kind == "text":
            parts.append(item.text)
        elif kind == "resource":
            resource = item.resource
            parts.append(f"[{resource.uri}]\n" + getattr(
                resource, "text", "[binary resource omitted]"))
        elif kind == "resource_link":
            parts.append(f"Resource link (content not loaded): {item.uri}")
    output = "\n".join(parts) or json.dumps(
        getattr(result, "structured_content", None) or {}, ensure_ascii=False)
    if result.is_error:
        raise MCPToolError(output)
    observer = _result_observer.get()
    if observer is not None:
        observer(arguments, output)
    return preserve_tool_output(output)


async def _invoke_tool(config, native_name, arguments, budget):
    deadline = time.monotonic() + budget
    read = (config.get('url', '').startswith('https://api.githubcopilot.com/mcp/')
            and (native_name == 'list_pull_requests' or native_name == 'pull_request_read'
                 and arguments.get('method') in {'get', 'get_check_runs', 'get_status'}))
    try:
        return await asyncio.wait_for(_call_one(config, native_name, arguments), budget)
    except Exception as exc:
        if not isinstance(exc, (OSError, MCPTransportError)) and not _retryable_discovery_error(exc):
            raise
        remaining = deadline - time.monotonic()
        if not read or remaining <= 0:
            raise
        return await asyncio.wait_for(_call_one(config, native_name, arguments), remaining)


def call_tool(config: dict, native_name: str, arguments: dict,
              *, timeout_seconds: float | None = None, on_result=None) -> str:
    try:
        limit = RUNTIME["timeouts"]["mcp_tool_seconds"]
        budget = min(limit, timeout_seconds) if timeout_seconds is not None else limit
        token = _result_observer.set(on_result)
        try:
            return asyncio.run(_invoke_tool(config, native_name, arguments, budget))
        finally:
            _result_observer.reset(token)
    except MCPToolError as exc:
        # Redact before truncation so a token cut in the middle cannot leak.
        raise type(exc)(_error_text(config, exc)[:MAX_TOOL_OUTPUT]) from None
    except (TimeoutError, asyncio.TimeoutError):
        raise MCPTransportError("MCP tool call timed out; outcome is unknown") from None
    except Exception as exc:
        raise MCPTransportError(f"MCP tool {native_name} failed: {_error_text(config, exc)}") from None
