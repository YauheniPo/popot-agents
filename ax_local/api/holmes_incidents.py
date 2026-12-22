"""Coalesce local AX infrastructure signals outside request and admission paths."""
from datetime import datetime, timezone
import json
import os
import re
import subprocess
import threading

from ax_local.config import AX_CONFIG
from popot_agents.progress import trace_event

NAMESPACES = ('ax-system', 'ate-system', AX_CONFIG['worker_namespace'], 'otel-system')
# Match reason and termination time in the same scrape window, even for a deleted pod.
OOM_QUERY = (
    'max_over_time((kube_pod_container_status_last_terminated_timestamp'
    '{job="popot-kube-state-metrics",namespace=~"' + '|'.join(NAMESPACES) + '"}'
    ' * on(namespace,pod,uid,container) group_left(reason) '
    '(kube_pod_container_status_last_terminated_reason'
    '{job="popot-kube-state-metrics",reason="OOMKilled"} == 1))[5m:15s]) > time() - 300'
)


def confirmed_oom(sample, now):
    labels = sample.get('metric', {})
    if labels.get('reason') != 'OOMKilled' or labels.get('namespace') not in NAMESPACES:
        return None
    names = [labels.get(field, '') for field in ('pod', 'container')]
    if not all(re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', name) for name in names):
        return None
    timestamp = float(sample['value'][1])
    if not 0 <= now.timestamp() - timestamp <= 300:
        return None
    when = datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
    return when, f"{labels['namespace']}/{names[0]}/{names[1]} terminated at {when} with reason OOMKilled."


class IncidentMonitor:
    def __init__(self, operations, pool=None):
        self.ops = operations
        self.pool = pool
        self.policy = json.loads((operations.root / 'config/holmes.json').read_text())['automatic']
        self.http_503 = threading.Event()
        self.worker_unavailable = threading.Event()
        self.unavailable = False
        self.seen = {}
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._loop, name='holmes-incidents', daemon=True)

    def start(self, pool):
        self.pool = pool
        if self.enabled():
            self.thread.start()

    def enabled(self):
        return (self.policy['enabled'] is True and os.getenv('HOLMES_MODEL') == 'ax-free'
                and bool(os.getenv('OMNIROUTE_API_KEY')))

    def close(self):
        self.stopped.set()
        if self.thread.is_alive():
            self.thread.join(15)

    def _loop(self):
        while not self.stopped.wait(60):
            try:
                self.poll(datetime.now(timezone.utc))
            except Exception as exc:
                # A monitoring failure must neither stop AX nor schedule another investigation.
                trace_event('holmes_monitor_error', error_type=type(exc).__name__)

    def _available(self, now):
        history = self.ops.incident_history()
        if any(item['state'] == 'active' for item in history):
            return False
        ages = [(now - datetime.fromisoformat(item['created'])).total_seconds() for item in history]
        return (sum(age < 86400 for age in ages) < self.policy['max_jobs_per_day']
                and all(age >= self.policy['cooldown_seconds'] for age in ages))

    def poll(self, now):
        if not self.enabled() or self.stopped.is_set():
            return
        status = self.pool.status()
        waiting = status['pending'] and not status['active'] and not status['ready']
        unavailable = bool(status['error'] or waiting)
        sustained, self.unavailable = self.unavailable and unavailable, unavailable
        oom = self._observe_oom(now)
        if oom:
            trigger = 'oom', oom
        elif self.http_503.is_set():
            self.http_503.clear()
            trigger = 'http-503', 'AX API returned HTTP 503. Check worker availability.'
        elif self.worker_unavailable.is_set():
            self.worker_unavailable.clear()
            trigger = 'worker-unavailable', 'The scheduled AX probe could not reach a worker.'
        elif sustained:
            trigger = 'worker-unavailable', 'Worker pool checks failed or demand had no ready workers twice.'
        else:
            return
        if self._available(now) and not self.stopped.is_set():
            self._start(*trigger, now)
        else:
            trace_event('holmes_incident_suppressed', trigger=trigger[0])

    def _observe_oom(self, now):
        self.seen = {key: t for key, t in self.seen.items() if (now - t).total_seconds() < 360}
        latest = None
        try:
            data = self.ops.inspect('metrics', {'query': OOM_QUERY})
            if data['observation']['availability'] != 'available':
                return None
            for sample in data['data']['result']:
                event = confirmed_oom(sample, now)
                if not event or event in self.seen:
                    continue
                self.seen[event] = now
                latest = event[1]
                self._remember(*event)
        except (KeyError, ValueError, TypeError, IndexError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            trace_event('holmes_metrics_unavailable', error_type=type(exc).__name__)
        return latest

    def _remember(self, when, evidence):
        project = self.ops.roles.get('project_operator', {}).get('memory_project', 'popot-agents')
        note = {'project': project, 'recorded_at': when, 'agent_role': 'project_operator',
                'trust': 'Historical container termination only. Verify current state.',
                'memories': [{'kind': 'failure', 'text': evidence, 'source': 'prometheus',
                              'provenance': {'source_type': 'observation', 'query': OOM_QUERY}}]}
        try:
            client = self.ops._memory()
            result = client.remember(json.dumps(note), project)
            if isinstance(result, dict) and result.get('status') in {'failed', 'errored'}:
                raise RuntimeError('Cognee rejected the observation')
        except (KeyError, ValueError, OSError, RuntimeError) as exc:
            trace_event('holmes_memory_unavailable', error_type=type(exc).__name__)

    def _start(self, trigger, evidence, now):
        question = (f'{evidence} Observed at {now.isoformat()}. Check ax-system, ate-system and '
                    f'{AX_CONFIG["worker_namespace"]}. Correlate with recent Prometheus history. '
                    'Report primary evidence and uncertainty in Russian. Do not change anything.')
        job = self.ops.start_investigation({'question': question}, 'ax-automatic',
                                           f'{trigger}-{int(now.timestamp())}', trigger=trigger)
        trace_event('holmes_incident', trigger=trigger, job=job)
