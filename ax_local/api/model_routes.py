"""Deliver confirmed OmniRoute targets on the thread that owns the AX progress stream."""
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import re
import secrets
from socketserver import ThreadingUnixStreamServer
from threading import Lock, Thread

from popot_agents.progress import fallback_fields, valid_target


class RouteStream:
    def __init__(self, session, emit, lock):
        self.session, self.emit, self.lock = session, emit, lock
        self.pending = deque(maxlen=64)
        self.request = {}
        self.cycle_id = None
        self.index = 0
        self.target = None

    def flush(self):
        rid = self.request.get('request_id')
        if not rid:
            return
        with self.lock:
            updates = [item for item in self.pending if item[0] == rid or
                       (self.cycle_id and item[3] == self.cycle_id)]
            for item in updates:
                self.pending.remove(item)
        for request_id, index, target, cycle, requested, reason in updates:
            if cycle and request_id != self.request.get('request_id'):
                self.request = {'request_id': request_id, 'requested_model': requested}
                self.index, self.target = 0, None
            if index > self.index:
                self.index, self.target = index, target
                self.emit(json.dumps({**self.request, 'event': 'model_route',
                                      'route_index': index, 'model': target, **fallback_fields(index, reason)}))

    def __call__(self, message):
        event = json.loads(message)
        if event.get('agent_session_id') not in (None, self.session):
            self.emit(message)
            return
        rid = event.get('request_id')
        kind = event['event']
        if kind in {'model_request', 'memory_summary_request', 'harness2_started'}:
            self._start_request(event, rid, kind)
            self.emit(message)
            self.flush()
            return
        self.flush()
        if rid and rid == self.request.get('request_id') and kind == 'model_route':
            index = event.get('route_index', 0)
            if index and index <= self.index:
                return
            self.index, self.target = index, event.get('model')
        elif rid and rid == self.request.get('request_id') and kind in {'model_response', 'memory_summary_response'}:
            self.target = event.get('model')
        elif self.target and event.get('model') is None and (
                (rid and rid == self.request.get('request_id')) or
                (not rid and event.get('requested_model') == self.request.get('requested_model'))):
            message = json.dumps({**event, 'model': self.target})
        self.emit(message)
        if kind in {'harness2_completed', 'harness2_fallback'}:
            self.cycle_id, self.target, self.request = None, None, {}

    def _start_request(self, event, rid, kind):
        self.cycle_id = rid if kind == 'harness2_started' else None
        self.request = {key: event[key] for key in ('request_id', 'round', 'attempt', 'requested_model')
                        if key in event}
        self.index, self.target = 0, None


class LiveModelRoutes:
    def __init__(self):
        self.lock = Lock()
        self.streams = {}
        self.tickets = {}

    @contextmanager
    def listen(self, session, emit):
        stream = RouteStream(session, emit, self.lock)
        with self.lock:
            self.streams[session] = stream
        try:
            yield stream
        finally:
            with self.lock:
                if self.streams.get(session) is stream:
                    self.streams.pop(session)

    @contextmanager
    def request(self, session, request_id, *, cycle=None, requested=None):
        ticket = None
        with self.lock:
            stream = self.streams.get(session)
            if stream and re.fullmatch(r'[a-f0-9]{32}', request_id or ''):
                ticket = secrets.token_urlsafe(24)
                self.tickets[ticket] = (stream, request_id, 0, cycle, requested)
        try:
            yield ticket
        finally:
            with self.lock:
                self.tickets.pop(ticket, None)

    def notify(self, ticket, sequence, target, reason=None):
        if not valid_target(target) or not re.fullmatch(r'[1-9]\d{0,6}', sequence or '', re.ASCII):
            return False
        index = int(sequence)
        with self.lock:
            entry = self.tickets.get(ticket)
            if not entry:
                return False
            stream, rid, last, cycle, requested = entry
            if self.streams.get(stream.session) is not stream or index <= last:
                return False
            stream.pending.append((rid, index, target, cycle, requested, reason))
            self.tickets[ticket] = (stream, rid, index, cycle, requested)
            return True


class _RouteNotificationHandler(BaseHTTPRequestHandler):
    timeout = 2

    def do_POST(self):
        accepted = self.path == '/internal/model-route' and self.server.routes.notify(
            self.headers.get('X-Popot-Route-Ticket'),
            self.headers.get('X-Popot-Route-Index'),
            self.headers.get('X-Popot-Model'),
            self.headers.get('X-Popot-Route-Reason'))
        self.send_response(204 if accepted else 404)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *_):
        # The ticket and route headers are private to the shared socket.
        pass


class RouteNotificationServer(ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path, routes):
        self.path = Path(path)
        self.routes = routes
        if self.path.is_socket():
            self.path.unlink()  # A previous API process may have exited abruptly.
        super().__init__(str(self.path), _RouteNotificationHandler)

    def start(self):
        # The dedicated volume is shared only with the OmniRoute container.
        self.path.chmod(0o666)
        Thread(target=self.serve_forever, daemon=True).start()

    def server_close(self):
        super().server_close()
        if self.path.is_socket():
            self.path.unlink()
