"""Keep provider credentials in the AX API container, outside AX Task manifests."""

from __future__ import annotations

import hmac
import json
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime, format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error, request

from ax_local.config import AX_CONFIG
from popot_agents.runtime_config import RUNTIME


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


def make_upstream_request(selected: Provider, body: bytes, *, correlation=None) -> request.Request:
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("model request must contain JSON") from exc
    if not isinstance(payload, dict) or payload.get("model") != selected.model:
        raise ValueError("model request does not match the selected model")
    headers = {"Content-Type": "application/json"}
    for name, size in CORRELATION_HEADERS.items():
        value = (correlation or {}).get(name)
        if isinstance(value,str) and re.fullmatch(r'[a-f0-9]{'+str(size)+'}',value):
            headers[name] = value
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


def _observe_http_error(error_observer, exc):
    if error_observer:
        try:
            captured = exc.read(65537)
            observe(error_observer, {'status': exc.code, 'body': captured[:65536].decode('utf-8', errors='replace'),
                                     'truncated': len(captured) > 65536})
        except OSError as failure:
            observe(error_observer, {'status': exc.code, 'error_type': type(failure).__name__})


def _handle_retry_after(exc, response_headers):
    """Handle Retry-After header for 429 responses."""
    hint = exc.headers.get('Retry-After', '') if exc.headers else ''
    if exc.code == 429 and response_headers is not None and hint and len(hint) <= 128:
        try:
            response_headers['Retry-After'] = (str(int(hint)) if hint.isascii() and hint.isdecimal()
                else format_datetime(parsedate_to_datetime(hint), usegmt=True))
        except (ValueError, TypeError, OverflowError):
            pass


def dispatch_request(routes: dict[str, Provider], path: str,
                     authorization: str, body: bytes, *, correlation=None, error_observer=None,
                     response_headers=None) -> tuple[int, bytes]:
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
            return response.status, answer
    except error.HTTPError as exc:
        _handle_retry_after(exc, response_headers)
        _observe_http_error(error_observer, exc)
        exc.close()
        return exc.code, b'{}'
    except (error.URLError, TimeoutError, OSError) as exc:
        return _transport_failure(selected, exc, timeout, started_at, error_observer)


def _transport_failure(selected, exc, timeout, started_at, error_observer):
    if error_observer:
        observe(error_observer, {'error_type': type(exc).__name__, 'reason': str(exc)})
    timed_out = isinstance(exc, TimeoutError) or (
        isinstance(exc, error.URLError) and isinstance(exc.reason, TimeoutError))
    print(json.dumps({
        "event": "model_upstream_timeout" if timed_out else "model_upstream_error",
        "provider": selected.name, "model": selected.model,
        "elapsed_seconds": round(time.monotonic() - started_at, 1),
        "timeout_seconds": timeout,
    }), file=sys.stderr, flush=True)
    return (504 if timed_out else 502), b'{}'


def start_proxy(routes: dict[str, Provider], host: str = "0.0.0.0",
                port: int = AX_CONFIG["proxy"]["port"], *, tracer=None) -> ThreadingHTTPServer:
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
            if self.path != "/v1/chat/completions" or authorized_provider(routes, authorization) is None:
                status, body = dispatch_request(routes, self.path,
                                                authorization, b"")
                self._reply(status, body)
                return
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self._reply(400, b'{}')
                return
            if size < 1 or size > AX_CONFIG["proxy"]["max_request_bytes"]:
                self._reply(413, b'{}')
                return
            body = self.rfile.read(size)
            span = (observe(tracer.model_span, self.headers.get('X-Popot-Session-Id'),
                    authorized_provider(routes, authorization).model) if tracer else None)
            if span:
                observe(span.model_input, body, request_id=self.headers.get('X-Popot-Request-Id'))
            response_headers = {}
            try:
                status, answer = dispatch_request(routes, self.path,
                                                  authorization, body, correlation={
                                                      name:self.headers.get(name) for name in CORRELATION_HEADERS},
                                                  error_observer=(lambda value: observe(span.upstream_error, value)) if span else None,
                                                  response_headers=response_headers)
            except BaseException:
                if span:
                    observe(span.model_result, 502, b'{}')
                raise
            if span:
                observe(span.model_result, status, answer)
            self._reply(status, answer, response_headers)

        def log_message(self, _format: str, *_args) -> None:
            return

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server
