"""Forward native harness events without translating or selecting event names."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
import re
import sys
import threading
import time

_REDACTED = '[REDACTED]'

_observer = ContextVar('agent_progress', default=None)
_worker_model = ContextVar('worker_progress_model', default=None)


class ProgressModel:
    """Latest requested or reported model for one event source."""

    def __init__(self, name=None, *, provider=None):
        self.provider = provider
        self.routed = bool(provider and provider.startswith('omniroute_'))
        self.requested = None
        self.name = None
        self.request(name)

    def request(self, name):
        if isinstance(name, str) and name.strip():
            self.requested = name.strip()
            self.name = None if self.routed else self.qualify(self.requested)

    def qualify(self, name):
        if self.provider and not self.routed and not name.startswith(self.provider + '/'):
            return self.provider + '/' + name
        return name

    def select(self, name):
        if isinstance(name, str) and name.strip():
            self.name = self.qualify(name.strip())

    def response(self, headers, reported=None):
        target = (headers or {}).get('X-Popot-Model')
        if self.routed and valid_target(target):
            self.name = target
        elif not self.routed:
            self.select(reported)

    def fields(self):
        return {'model': self.name, **({'requested_model': self.requested} if self.provider else {})}


def valid_target(name):
    return isinstance(name, str) and len(name) <= 300 and re.fullmatch(
        r'[a-zA-Z0-9_.:-]+/[a-zA-Z0-9_./:-]+', name) is not None


def fallback_fields(index, reason):
    if index <= 1:
        return {}
    known = isinstance(reason, str) and re.fullmatch(r'http_[45]\d{2}|timeout|aborted|upstream_error', reason, re.ASCII)
    return {'fallback_reason': reason if known else 'unknown'}


def _route_fields(event):
    """Present the gateway target without losing the provider's original model ID."""
    target = event['model']
    response = event['event'] in {'model_response', 'memory_summary_response'}
    if valid_target(target):
        provider, model_id = target.split('/', 1)
        return {'provider': provider, 'model_id': model_id,
                'model': model_id if model_id.startswith(provider + '/') else target,
                'route_state': 'responded' if response else 'selected'}
    if target is None:
        terminal = response or event['event'] in {'model_http_error', 'model_transport_error', 'model_timeout'}
        return {'route_state': 'unknown' if terminal else 'pending'}
    return {}


@contextmanager
def worker_model_scope():
    # A socket turn encloses run_session; standalone harness calls own their scope.
    token = _worker_model.set(_worker_model.get() or ProgressModel(os.getenv('HARNESS_MODEL'),
        provider=os.getenv('HARNESS_MODEL_PROVIDER')))
    try:
        yield
    finally:
        _worker_model.reset(token)


def select_worker_model(name):
    if (model := _worker_model.get()) is not None:
        model.request(name)


def _trace_model_route(model, headers, correlation):
    attempts = headers.get('X-Popot-Route', '')
    if not (model.routed and isinstance(attempts, str) and len(attempts) <= 3612):
        return
    offset = headers.get('X-Popot-Route-Index', '1')
    first = int(offset) if isinstance(offset, str) and re.fullmatch(r'[1-9]\d{0,6}', offset, re.ASCII) else 1
    targets = attempts.split(',')
    reasons = headers.get('X-Popot-Route-Reasons', '').split(',')
    for index, target in enumerate(targets, start=first):
        if valid_target(target):
            model.select(target)
            reason = reasons[index-first] if len(reasons) == len(targets) else None
            trace_event('model_route', model=target, route_index=index, **fallback_fields(index, reason), **correlation)
    model.name = None  # Only the response header can confirm which target answered.


def worker_model_response(headers, reported=None, **correlation):
    model = _worker_model.get()
    if model is None:
        return
    _trace_model_route(model, headers or {}, correlation)
    model.response(headers, reported)


class TurnProgress:
    """Bounded, payload-free snapshot for concurrent status readers."""

    def __init__(self, session_id=None):
        self._session_id = session_id
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._state = {
            'state': 'running', 'startedAt': datetime.now(timezone.utc).isoformat(),
            'sequence': 0, 'modelCalls': 0, 'toolCalls': 0,
            'lastAction': None, 'lastError': None,
        }

    def update(self, message, *, finished=False):
        if not is_progress_message(message):
            return
        value = json.loads(message)
        event = value['event']
        if event in {'output', 'assistant_reasoning', 'assistant_message', 'assistant_answer'}:
            return
        action = {'event': redact_text(event)[:160], 'model': None}
        for key in ('name', 'model', 'requested_model', 'provider', 'model_id', 'route_state', 'fallback_reason',
                    'server', 'agent_role', 'agent_session_id',
                    'root_session_id', 'parent_session_id', 'request_id', 'error_type',
                    'code', 'stage', 'phase', 'reason'):
            if isinstance(value.get(key), str):
                action[key] = redact_text(value[key])[:160]
        if 'parent_session_id' in value and value['parent_session_id'] is None:
            action['parent_session_id'] = None
        if (event == 'tool_error' and value.get('recoverable') is True
                and value.get('error_type') in {'ToolInputError', 'MCPToolError'}
                and isinstance(value.get('error'), str)):
            action['message'] = redact_text(value['error'])[:400]
        for key in ('round', 'attempt', 'route_index'):
            if type(value.get(key)) is int and 0 <= value[key] <= 1000000:
                action[key] = value[key]
        with self._lock:
            self._state['sequence'] += 1
            action['sequence'] = self._state['sequence']
            action['observedAt'] = datetime.now(timezone.utc).isoformat()
            if 'agent_session_id' not in action and 'agent_role' not in action and self._session_id:
                action['agent_session_id'] = self._session_id
            self._state['updatedAt'] = datetime.now(timezone.utc).isoformat()
            self._state['lastAction'] = action
            if event == 'model_request':
                self._state['modelCalls'] += 1
            elif event == 'tool_call':
                self._state['toolCalls'] += 1
            if event.endswith(('_error', '_failed', '_timeout')) or event == 'failed':
                self._state['lastError'] = dict(action)
            if finished and event in {'completed', 'failed'}:
                self._state['state'] = event
                self._state['elapsedSeconds'] = round(time.monotonic() - self._started, 1)

    def snapshot(self):
        with self._lock:
            result = dict(self._state)
            for key in ('lastAction', 'lastError'):
                if result[key] is not None:
                    result[key] = dict(result[key])
            if result['state'] == 'running':
                result['elapsedSeconds'] = round(time.monotonic() - self._started, 1)
            result['eventsAfterLastError'] = (result['sequence'] - result['lastError']['sequence']
                                               if result['lastError'] else None)
            return result


def _redact_private_keys(text):
    markers = re.finditer(r'-----(BEGIN|END) [^\r\n-]{0,100}PRIVATE KEY-----', text)
    parts = []
    start = None
    copied = 0
    for marker in markers:
        if marker[1] == 'BEGIN':
            if start is None:
                start = marker.start()
        elif start is not None:
            parts.extend((text[copied:start], _REDACTED))
            copied, start = marker.end(), None
    parts.append(text[copied:])
    return ''.join(parts)


def redact_text(text):
    for name, value in os.environ.items():
        if len(value) >= 4 and re.search(r'(TOKEN|PASSWORD|SECRET|_KEY)$', name):
            text = text.replace(value, _REDACTED)
    text = _redact_private_keys(text)
    text = re.sub(r'\bgh[pousr]_\w{20,}', _REDACTED, text)
    text = re.sub(r'\bgithub_pat_\w+', _REDACTED, text)
    text = re.sub(r'\bsk-[\w-]{20,}', _REDACTED, text)
    label = (r'(?i)(\b(?:[a-z0-9_]{1,128}[_-])?'
             r'(?:password|passwd|pasw|token|api[_-]?key|secret(?:[_-]access[_-]key)?|пароль)\b[ \t]*[:=][ \t]*)')
    value = r"""(?:"[^"]*"|'[^']*'|[^\s,;]+)"""
    text = re.sub(label + value, r'\1' + _REDACTED, text)
    text = re.sub(r'(?i)(authorization[ \t]*:[ \t]*(?:bearer|basic)[ \t]+)\S+', r'\1' + _REDACTED, text)
    text = re.sub(r'(?im)(\b(?:set-cookie|cookie|mcp-session-id)[ \t]*:[ \t]*)[^\r\n]+',
                  r'\1' + _REDACTED, text)
    return re.sub(r'(https?://)([^\s/@]+)@',
                  lambda m: m[1] + _REDACTED + '@' if ':' in m[2] else m[0], text)


def _safe_fields(value):
    if isinstance(value, dict):
        return {key: _REDACTED if re.search(
                    r'(?i)(?:^|[_-])(?:authorization|cookie|password|passwd|secret|token|api[_-]?key|private[_-]?key)$', key)
                else _safe_fields(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_fields(item) for item in value]
    return redact_text(value) if isinstance(value, str) else value


def format_progress(event, **fields):
    model = _worker_model.get()
    if model is not None:
        for key, value in model.fields().items():
            fields.setdefault(key, value)
    fields.setdefault('model', None)
    return json.dumps(_safe_fields({'event': event, **fields}), ensure_ascii=False)


def is_progress_message(message):
    if not isinstance(message, str):
        return False
    try:
        value = json.loads(message)
    except (ValueError, RecursionError):
        return False
    return isinstance(value, dict) and isinstance(value.get('event'), str) and bool(value['event'])


def _attribute_scoped_model(value, model):
    if 'requested_model' in value:
        # A fresh gateway request can have no confirmed target yet.
        model.requested = value['requested_model']
        model.name = value.get('model')
        if value.get('provider') and value.get('model_id') and value.get('route_state'):
            model.name = f"{value['provider']}/{value['model_id']}"
    elif model.routed and value['event'] == 'model_request':
        # Retained workers from earlier releases only sent the requested alias.
        model.request(model.requested)
    elif value.get('model') and (not model.routed or valid_target(value['model'])):
        model.select(value['model'])
    if 'route_state' not in value:
        value.update(model.fields())


def scoped_progress(role, message, *, session_id=None, root_session_id=None, parent_session_id=None, model=None):
    if not is_progress_message(message):
        return None
    value = json.loads(message)
    # Preserve the source and its immediate parent through nested delegation.
    # The caller supplies the authoritative root for the stream; the harness's
    # own "role" field stays separate from source attribution.
    if role is not None:
        value.setdefault('agent_role', role)
    if not value.get('agent_session_id') or value['agent_session_id'] == session_id:
        value['agent_session_id'] = session_id
        value['parent_session_id'] = parent_session_id
        if model is not None:
            _attribute_scoped_model(value, model)
    value.setdefault('model', None)
    if value.get('requested_model') and 'route_state' not in value:
        value.update(_route_fields(value))
    value.setdefault('parent_session_id', None)
    value['root_session_id'] = root_session_id or value.get('root_session_id') or session_id
    return json.dumps(value, ensure_ascii=False)


def progress_observer():
    return _observer.get()


@contextmanager
def observe_progress(callback):
    token = _observer.set(callback)
    try:
        yield
    finally:
        _observer.reset(token)


def forward_progress(message):
    callback = _observer.get()
    if callback is not None and is_progress_message(message):
        callback(message)


def emit_progress(event, **fields):
    if _observer.get() is not None:
        forward_progress(format_progress(event, **fields))


def trace_event(event, **fields):
    message = format_progress(event, **fields)
    forward_progress(message)
    print(message, file=sys.stderr, flush=True)


def trace_output(text):
    emit_progress('output', stream='stderr', content=text)
    print(redact_text(text), file=sys.stderr, flush=True)
