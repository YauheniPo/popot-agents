"""Bounded in-process delegation telemetry. The exporter never blocks worker admission."""
import json
import logging
import os
import re
import select
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from urllib import request


@dataclass
class Node:
    labels: dict
    parent: str | None
    dependencies: tuple
    waits: dict = field(default_factory=dict)
    reason: str | None = None
    since: float = 0

    def times(self, now):
        result = self.waits.copy()
        if self.reason:
            result[self.reason] = result.get(self.reason, 0) + now - self.since
        return result

    def points(self, now):
        labels = self.labels
        key = labels['run_id'] + '/'
        identifier = key + labels['session_id']
        times = self.times(now)
        yield 'popot_agent_node', {**labels, 'id': identifier, 'title': labels['role'],
                                  'subtitle': labels['session_id']}, sum(times.values())
        for reason, seconds in times.items():
            yield 'popot_agent_wait_seconds', {**labels, 'reason': reason}, seconds
        for source in chain(([self.parent] if self.parent else []), self.dependencies):
            relation = 'delegates' if source == self.parent else 'prerequisite'
            yield 'popot_agent_edge', {**labels, 'source': key + source, 'target': identifier,
                                      'id': identifier + '/' + source, 'mainstat': relation,
                                      'color': '#5794F2' if source == self.parent else '#FF9830'}, 1


class AgentGraph:
    def __init__(self):
        self.lock = threading.Lock()
        self.nodes = {}
        self.finished = deque(maxlen=1024)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._export, name='agent-graph', daemon=True)

    def start(self, run, sid, role, parent=None, dependencies=()):
        call = run.metadata.get('request_id') or ''
        labels = {'root_session_id': run.root_id, 'run_id': run.metadata.get('run_id') or run.root_id,
                  'session_id': sid, 'role': role,
                  'call_id': call if isinstance(call, str) and re.fullmatch('[A-Za-z0-9_-]{1,64}', call) else ''}
        with self.lock:
            node = self.nodes.setdefault(sid, Node(labels, parent, tuple(dependencies)))
            node.dependencies = tuple(dict.fromkeys((*node.dependencies, *dependencies)))

    def wait(self, sid, reason):
        with self.lock:
            node = self.nodes.get(sid)
            if node:
                now = time.monotonic()
                node.waits = node.times(now)
                node.reason, node.since = reason, now

    def finish(self, run):
        with self.lock:
            now = time.monotonic()
            stale = [sid for sid, node in self.nodes.items()
                     if node.labels['root_session_id'] == run.root_id]
            for sid in stale:
                node = self.nodes.pop(sid)
                node.waits = node.times(now)
                node.reason = None
                self.finished.append(node)

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            samples = [point for n in [*self.finished, *self.nodes.values()] for point in n.points(now)]
            self.finished.clear()
        if not samples:
            return None
        timestamp = str(time.time_ns())
        groups = {}
        for name, labels, value in samples:
            groups.setdefault(name, []).append({
                'attributes': [{'key': k, 'value': {'stringValue': v}} for k, v in labels.items()],
                'timeUnixNano': timestamp, 'asDouble': value})
        return {'resourceMetrics': [{'scopeMetrics': [{'scope': {'name': 'popot.delegation'},
                'metrics': [{'name': name, 'gauge': {'dataPoints': points}} for name, points in groups.items()]}]}]}

    def _export(self):
        while True:
            stopping = self.stop.wait(10)
            try:
                if body := self.snapshot():
                    _post(body)
            except (OSError, ValueError, RuntimeError) as exc:
                logging.warning('Agent graph export failed (%s)', type(exc).__name__)
            if stopping:
                return

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(timeout=3)


def _post(body):
    """Let kubectl own credentials; expose only this OTLP path on loopback."""
    from ax_local.config import AX_CONFIG

    path = '/api/v1/namespaces/otel-system/services/http:prometheus:9090/proxy/api/v1/otlp/v1/metrics'
    command = ['kubectl', '--context=' + AX_CONFIG['context'], 'proxy', '--address=127.0.0.1',
               '--port=0', '--accept-paths=^' + path + '$']
    if not AX_CONFIG['context'].startswith('kind-'):
        raise ValueError('Agent graph monitoring requires the local kind cluster')
    env = dict(os.environ)
    kubeconfig = Path(__file__).resolve().parents[1] / '.local/ax04/kubeconfig'
    if 'KUBECONFIG' not in env and kubeconfig.is_file():
        env['KUBECONFIG'] = str(kubeconfig)
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
    try:
        if not select.select([child.stdout], [], [], 8)[0]:
            raise TimeoutError('OTLP proxy startup timeout')
        match = re.search(r'127\.0\.0\.1:(\d+)', child.stdout.readline())
        if not match:
            raise RuntimeError('OTLP proxy did not report its port')
        call = request.Request('http://127.0.0.1:' + match[1] + path,
                               data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
        with request.build_opener(request.ProxyHandler({})).open(call, timeout=8) as response:
            content = response.read()
            result = json.loads(content) if content else {}
        if result.get('partialSuccess', {}).get('rejectedDataPoints', 0):
            raise RuntimeError('Prometheus rejected agent graph points')
    finally:
        if child.poll() is None:
            child.terminate()
        try:
            child.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
