"""Keep provider credentials in the AX API container, outside AX Task manifests."""

from __future__ import annotations

from contextlib import nullcontext
from functools import partial
import hmac
import json
import math
import re
import socket
import ssl
import sys
import threading
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime, format_datetime
from http.client import IncompleteRead, RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error, request
from urllib.parse import urlsplit

from ax_local.config import AX_CONFIG
from popot_agents.network import reachable as provider_reachable
from popot_agents.runtime_config import RUNTIME
from popot_agents.progress import valid_target


@dataclass(frozen=True)
class Provider:
    name: str
    model: str
    base_url: str
    api_key: str | None = field(repr=False)


def resolve_provider(name: str, model: str, profiles: dict, environ: dict) -> Provider:
    if not isinstance(name, str) or name not in profiles:
        raise ValueError("provider must name a configured agent profile")
    if not isinstance(model, str) or not model.strip() or len(model) > 300:
        source = profiles[name].get('model_env') or 'HARNESS_MODEL'
        raise ValueError(f"provider {name} requires a valid model in {source}")
    profile = profiles[name]
    environment = profile.get("environment", {})
    base_url = environment.get("HARNESS_BASE_URL", "")
    if profile.get("session_mode") != "http" or not base_url.startswith(("http://", "https://")):
        raise ValueError(f"provider {name} has no HTTP chat endpoint")
    key_name = environment.get("HARNESS_API_KEY_ENV")
    api_key = environ.get(key_name) if key_name else None
    if key_name and not api_key:
        raise ValueError(f"provider {name} requires {key_name}")
    return Provider(name, model.strip(), base_url.rstrip("/"), api_key)


CORRELATION_HEADERS = {'X-Popot-Session-Id':16, 'X-Popot-Run-Id':32,
                       'X-Popot-Root-Session-Id':16, 'X-Popot-Request-Id':32}


def observe(method, *args, **kwargs):
    """Trace failures must not replace a provider response or execute a retry."""
    try:
        return method(*args, **kwargs)
    except Exception as exc:
        print(json.dumps({'event': 'model_capture_failed', 'error_type': type(exc).__name__}),
              file=sys.stderr, flush=True)


def _model_payload(body: bytes, selected: Provider) -> dict:
    """Decode the worker's request body and confirm it targets the selected model."""
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("model request must contain JSON") from exc
    if not isinstance(payload, dict) or payload.get("model") != selected.model:
        raise ValueError("model request does not match the selected model")
    return payload


def _sophea_without_reasoning(selected: Provider, gateway: bool) -> bool:
    """Report whether this profile rejects a reasoning-effort field outright."""
    return ((selected.name == 'sophea' and selected.model == 'qwen4-35b-a3b:free')
            or (gateway and selected.model == 'sophea/qwen4-35b-a3b:free'))


def _needs_payload_rewrite(selected: Provider) -> bool:
    """Report whether this profile needs schema or reasoning fields corrected."""
    gateway = selected.name.startswith('omniroute_')
    return (selected.name == 'sophea' or _sophea_without_reasoning(selected, gateway)
            or (gateway and selected.model == 'ax-free'))


def _normalized_payload(selected: Provider, payload: dict) -> dict:
    """Strip or correct the fields the selected upstream profile does not accept."""
    # The worker validates its JSON report locally.
    payload.pop('response_format', None)
    if _sophea_without_reasoning(selected, selected.name.startswith('omniroute_')):
        payload.pop('reasoning_effort', None)
    elif selected.model in {'qwen4-max:free', 'ax-free'} and payload.get('reasoning_effort') == 'max':
        # Sessions saved before the profile correction still send "max".
        payload['reasoning_effort'] = 'xhigh'
    return payload


def _correlation_headers(correlation) -> dict:
    """Keep only correlation identifiers that arrive in the documented shape."""
    headers = {}
    for name, size in CORRELATION_HEADERS.items():
        value = (correlation or {}).get(name)
        if isinstance(value, str) and re.fullmatch(r'[a-f0-9]{' + str(size) + '}', value):
            headers[name] = value
    return headers


def make_upstream_request(selected: Provider, body: bytes, *, correlation=None) -> request.Request:
    payload = _model_payload(body, selected)
    if _needs_payload_rewrite(selected):
        body = json.dumps(_normalized_payload(selected, payload)).encode()
    headers = {"Content-Type": "application/json"}
    headers.update(_correlation_headers(correlation))
    if selected.api_key:
        headers["Authorization"] = f"Bearer {selected.api_key}"
    return request.Request(f"{selected.base_url}/chat/completions", data=body,
                           headers=headers, method="POST")




def network_address_toward(host: str, port: int) -> str:
    """Find this container's source IP on the network toward a known peer."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
        connection.connect((host, port))
        return connection.getsockname()[0]


def authorized_provider(routes: dict[str, Provider], authorization: str) -> Provider | None:
    for token, provider in routes.items():
        if hmac.compare_digest(authorization.encode(), f'Bearer {token}'.encode()):
            return provider
    return None


class ProviderCooldown:
    """Coordinate workers sharing an upstream credential within this proxy."""

    def __init__(self):
        self.deadlines = {}
        self.lock = threading.Lock()

    def remaining(self, provider):
        with self.lock:
            deadline = self.deadlines.get((provider.base_url, provider.api_key), 0)
            return max(0, math.ceil(deadline - time.monotonic()))

    def record(self, provider, hint):
        # Without a provider hint, use the worker's first retry interval.
        delay = 2
        if hint:
            delay = int(hint) if hint.isdecimal() else max(0, parsedate_to_datetime(hint).timestamp() - time.time())
        key = (provider.base_url, provider.api_key)
        with self.lock:
            self.deadlines[key] = max(self.deadlines.get(key, 0), time.monotonic() + delay)


@dataclass
class _DnsState:
    failures: int = 0
    active: int = 0
    retry_at: float = 0
    blocked: bool = False
    last_used: float = 0


class ProviderDnsBudget:
    """Share three DNS failures and one recovery request across a run's roles."""
    threshold = 3
    pause_seconds = 15

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.changed = threading.Condition()
        self.states = {}

    def _reply(self, headers, observer, blocked, delay=1):
        headers['X-Popot-DNS'] = 'blocked' if blocked else 'waiting'
        if not blocked:
            headers['Retry-After'] = str(max(1, math.ceil(delay)))
        if observer:
            observe(observer, {'kind': 'suppressed', 'stage': 'dns_budget'})
        return (502 if blocked else 503), b'{}'

    def _prune_stale(self, now):
        cutoff = now - RUNTIME['workflow']['total_seconds']
        stale = [key for key, state in self.states.items()
                 if not state.active and state.last_used < cutoff]
        for key in stale:
            del self.states[key]

    def _reserve(self, key, headers, observer):
        now = self.clock()
        state = self.states.setdefault(key, _DnsState())
        state.last_used = now
        if state.blocked:
            return self._reply(headers, observer, True), None, False
        recovering = state.failures >= self.threshold
        if recovering and (state.active or now < state.retry_at):
            return self._reply(headers, observer, False, state.retry_at - now), None, False
        if recovering or state.active + state.failures < self.threshold:
            state.active += 1
            return None, state, recovering
        return None, None, False

    def _finish_send(self, state, headers, recovering, result, dns_failed):
        with self.changed:
            if dns_failed:
                state.failures += 1
                if recovering:
                    state.blocked = True
                    headers['X-Popot-DNS'] = 'blocked'
                elif state.failures == self.threshold:
                    state.retry_at = self.clock() + self.pause_seconds
                    headers.update({'X-Popot-DNS': 'waiting', 'Retry-After': str(self.pause_seconds)})
                    return 503, b'{}'
            else:
                state.failures = 0
            return result

    def dispatch(self, key, headers, observer, send):
        # Reserve a failure slot before sending. Concurrent roles cannot spend
        # the same slot, including the single request after the pause.
        with self.changed:
            self._prune_stale(self.clock())
            while True:
                reply, state, recovering = self._reserve(key, headers, observer)
                if reply is not None:
                    return reply
                if state is not None:
                    break
                if not self.changed.wait(timeout=RUNTIME['timeouts']['model_request_seconds']):
                    return self._reply(headers, observer, False)
        try:
            return self._finish_send(state, headers, recovering, send(),
                                     headers.get('X-Popot-DNS') == 'failure')
        finally:
            with self.changed:
                state.active -= 1
                state.last_used = self.clock()
                if not state.active and not state.failures:
                    del self.states[key]
                self.changed.notify_all()


def copy_route_headers(selected, source, output):
    if output is None or not source or not selected.name.startswith('omniroute_'):
        return
    target = source.get('X-Popot-Model')
    if not valid_target(target):
        provider, model = source.get('X-OmniRoute-Provider'), source.get('X-OmniRoute-Model')
        target = f'{provider}/{model}' if provider and model and model != selected.model else None
        # Models pinned by full ID can be returned verbatim by the gateway.
        if provider and model == selected.model and valid_target(model):
            target = model
    if valid_target(target):
        output['X-Popot-Model'] = target
    _copy_route_history(source, output)


def _copy_route_history(source, output):
    route = source.get('X-Popot-Route', '')
    if not (isinstance(route, str) and 0 < len(route) <= 3612
            and all(valid_target(name) for name in route.split(','))):
        return
    output['X-Popot-Route'] = route
    reasons = source.get('X-Popot-Route-Reasons', '')
    if (isinstance(reasons, str) and len(reasons) <= 192 and reasons.count(',') == route.count(',')
            and re.fullmatch(r'(?:initial|unknown|http_[45]\d{2}|timeout|aborted|upstream_error)'
                             r'(?:,(?:unknown|http_[45]\d{2}|timeout|aborted|upstream_error))*', reasons, re.ASCII)):
        output['X-Popot-Route-Reasons'] = reasons
    index = source.get('X-Popot-Route-Index', '1')
    if isinstance(index, str) and re.fullmatch(r'[1-9]\d{0,6}', index, re.ASCII):
        output['X-Popot-Route-Index'] = index


def _observe_http_error(error_observer, exc):
    if error_observer:
        try:
            captured = exc.read(65537)
            observe(error_observer, {'status': exc.code, 'body': captured[:65536].decode('utf-8', errors='replace'),
                                     'truncated': len(captured) > 65536})
        except (OSError, IncompleteRead) as failure:
            observe(error_observer, {'status': exc.code, 'error_type': type(failure).__name__})


def dispatch_request(routes: dict[str, Provider], path: str,
                     authorization: str, body: bytes, *, correlation=None, error_observer=None,
                     response_headers=None, cooldown=None, route_ticket=None, dns_budget=None,
                     network_recovery=False) -> tuple[int, bytes]:
    if path != "/v1/chat/completions":
        return 404, b'{}'
    selected = authorized_provider(routes, authorization)
    if selected is None:
        return 401, b'{}'
    if len(body) < 1 or len(body) > AX_CONFIG["proxy"]["max_request_bytes"]:
        return 413, b'{}'
    try:
        upstream = make_upstream_request(selected, body, correlation=correlation)
    except ValueError:
        return 400, b'{}'
    if route_ticket and selected.name.startswith('omniroute_'):
        upstream.add_header('X-Popot-Route-Ticket', route_ticket)
    remaining = cooldown.remaining(selected) if cooldown is not None and selected.name == 'sophea' else 0
    if remaining:
        if response_headers is not None:
            response_headers['Retry-After'] = str(remaining)
        return 429, b'{}'
    headers = response_headers if response_headers is not None else {}
    send = partial(_dispatch_upstream, selected, upstream, headers, error_observer, cooldown, network_recovery)
    root = upstream.get_header('X-popot-root-session-id')
    run = upstream.get_header('X-popot-run-id')
    if dns_budget is not None and root and run:
        return dns_budget.dispatch((root, run, urlsplit(selected.base_url).hostname), headers, error_observer, send)
    return send()


def _dispatch_upstream(selected, upstream, response_headers, error_observer, cooldown, network_recovery=False):
    # Leave time to deliver an upstream timeout before the worker's socket expires.
    # A shorter remaining turn budget can still disconnect; _reply handles that.
    model_timeout = RUNTIME["timeouts"]["model_request_seconds"]
    timeout = model_timeout - min(AX_CONFIG["proxy"]["response_margin_seconds"], model_timeout / 2)
    started_at = time.monotonic()
    try:
        with request.urlopen(upstream, timeout=timeout) as response:
            answer = response.read(AX_CONFIG["proxy"]["max_response_bytes"] + 1)
            if len(answer) > AX_CONFIG["proxy"]["max_response_bytes"]:
                return 502, b'{}'
            # A bounded HTTPResponse.read can return early on EOF without raising.
            unread = getattr(response, 'length', None)
            if isinstance(unread, int) and unread > 0:
                raise IncompleteRead(answer, unread)
            copy_route_headers(selected, getattr(response, 'headers', None), response_headers)
            return response.status, answer
    except error.HTTPError as exc:
        copy_route_headers(selected, exc.headers, response_headers)
        _apply_retry_after(exc, selected, response_headers, cooldown)
        _observe_http_error(error_observer, exc)
        exc.close()
        return exc.code, b'{}'
    except (OSError, IncompleteRead) as exc:
        cause = getattr(exc, 'reason', exc)
        kind = 'transport_error'
        if isinstance(cause, socket.gaierror):
            kind = 'dns_error'
            response_headers['X-Popot-DNS'] = 'failure'
        elif isinstance(cause, (RemoteDisconnected, ConnectionResetError, IncompleteRead)):
            kind = 'connection_closed'
        elif isinstance(cause, TimeoutError):
            kind = 'timeout'
        if network_recovery and not isinstance(cause, ssl.SSLError) and not provider_reachable(selected.base_url):
            # AX now owns the wait. Do not latch the short DNS circuit breaker.
            response_headers.pop('X-Popot-DNS', None)
            response_headers['X-Popot-Network'] = 'offline'
        return _transport_failure(selected, exc, timeout, started_at, error_observer, kind)


def _apply_retry_after(exc, selected, response_headers, cooldown):
    if exc.code not in {429, 503}:
        return
    safe_hint = _normalized_retry_after(exc.headers.get('Retry-After', '') if exc.headers else '')
    if safe_hint and response_headers is not None:
        response_headers['Retry-After'] = safe_hint
    if exc.code == 429 and cooldown is not None and selected.name == 'sophea':
        cooldown.record(selected, safe_hint)


def _normalized_retry_after(hint):
    if not hint or len(hint) > 128:
        return None
    try:
        if hint.isascii() and hint.isdecimal():
            return str(int(hint))
        return format_datetime(parsedate_to_datetime(hint), usegmt=True)
    except (ValueError, TypeError, OverflowError):
        return None


def _transport_failure(selected, exc, timeout, started_at, error_observer, kind):
    if error_observer:
        observe(error_observer, {'error_type': type(exc).__name__, 'reason': str(exc), 'kind': kind})
    timed_out = isinstance(exc, TimeoutError) or (
        isinstance(exc, error.URLError) and isinstance(exc.reason, TimeoutError))
    print(json.dumps({
        "event": "model_upstream_timeout" if timed_out else "model_upstream_error",
        "provider": selected.name, "model": selected.model,
        "elapsed_seconds": round(time.monotonic() - started_at, 1),
        "timeout_seconds": timeout,
    }), file=sys.stderr, flush=True)
    return (504 if timed_out else 502), b'{}'


def _dispatch_observed(dispatch, provider, body, headers, tracer, model_routes):
    span = (observe(tracer.model_span, headers.get('X-Popot-Session-Id'),
            provider.model) if tracer else None)
    if span:
        observe(span.model_input, body, request_id=headers.get('X-Popot-Request-Id'))
    response_headers = {}
    try:
        subscription = (model_routes.request(headers.get('X-Popot-Session-Id'),
                            headers.get('X-Popot-Request-Id'), cycle=headers.get('X-Popot-Harness2-Id'),
                            requested=provider.model)
                        if model_routes and provider.name.startswith('omniroute_') else nullcontext())
        with subscription as ticket:
            status, answer = dispatch(
                correlation={name: headers.get(name) for name in CORRELATION_HEADERS},
                error_observer=(lambda value: observe(span.upstream_error, {**value, 'host': urlsplit(provider.base_url).hostname})) if span else None,
                response_headers=response_headers, route_ticket=ticket)
    except BaseException:
        if span:
            observe(span.model_result, 502, b'{}')
        raise
    if span:
        observe(span.model_result, status, answer)
    return status, answer, response_headers


def start_proxy(routes: dict[str, Provider], host: str = "0.0.0.0",
                port: int = AX_CONFIG["proxy"]["port"], *, tracer=None, model_routes=None, web=None) -> ThreadingHTTPServer:
    cooldown = ProviderCooldown()
    dns_budget = ProviderDnsBudget()

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, body: bytes, headers=None) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def do_POST(self) -> None:
            authorization = self.headers.get("Authorization", "")
            web_request = web is not None and self.path in {'/v1/web_search', '/v1/web_fetch'}
            if web_request and not web.authorized(authorization):
                self._reply(401, b'{}')
                return
            provider = authorized_provider(routes, authorization)
            if not web_request and (self.path != "/v1/chat/completions" or provider is None):
                status, body = dispatch_request(routes, self.path,
                                                authorization, b"")
                self._reply(status, body)
                return
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self._reply(400, b'{}')
                return
            if size < 1 or size > (8192 if web_request else AX_CONFIG["proxy"]["max_request_bytes"]):
                self._reply(413, b'{}')
                return
            body = self.rfile.read(size)
            if web_request:
                self._reply(*web.request(self.path.rsplit('/', 1)[1], body))
                return
            dispatch = partial(dispatch_request, routes, self.path, authorization, body, cooldown=cooldown,
                               dns_budget=dns_budget, network_recovery=self.headers.get('X-Popot-Network-Wait') == '1')
            status, answer, response_headers = _dispatch_observed(
                dispatch, provider, body, self.headers, tracer, model_routes)
            self._reply(status, answer, response_headers)

        def log_message(self, _format: str, *_args) -> None:
            return

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server
