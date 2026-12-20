"""Account for overlapping provider outages once per live AX workflow."""

from functools import partial
import time

from popot_agents.network import READINESS_URLS, reachable, service_url

from popot_agents.progress import emit_progress
from popot_agents.runtime_config import RUNTIME


def _extend(owner, meta, elapsed):
    owner.deadline += elapsed
    if owner.workflow:
        owner.workflow.deadline = owner.deadline
    for field in ('deadlineAt', 'implementationDeadlineAt'):
        if meta.get(field) is not None:
            meta[field] += elapsed


def _paused_jobs(service, run):
    pending = list(run.network_waiters)
    pending.extend(job.session_id for job in service.jobs.values()
                   if job.run is run and job.waiting_for in {'dependencies', 'capacity'})
    seen = {run.root_id}
    while pending:
        sid = pending.pop()
        job = service.jobs.get(sid)
        if sid in seen or job is None or job.run is not run:
            continue
        seen.add(sid)
        yield job
        pending.append(job.config['_ax_delegation']['parent_session_id'])


def _credit(service, run):
    """Called under the delegation lock at each change of the waiting set."""
    now = time.monotonic()
    remaining = max(0, RUNTIME['timeouts']['network_wait_seconds'] - run.metadata.get('networkWaitSeconds', 0))
    if run.network_waiters:
        elapsed = min(remaining, max(0, now - run.network_tick))
        run.metadata['networkWaitSeconds'] = run.metadata.get('networkWaitSeconds', 0) + elapsed
        _extend(run, run.metadata, elapsed)
        for job in _paused_jobs(service, run):
            _extend(job, job.config['_ax_delegation'], elapsed)
        remaining -= elapsed
    run.network_tick = now
    return remaining


def _remaining(service, run, job):
    with service.lock:
        if service.closed or run.canceled.is_set() or (job and job.canceled.is_set()):
            raise TimeoutError('Network wait canceled')
        return _credit(service, run)


def wait_for_network(service, session_id, worker, dependency=True):
    """Park a checkpointed sandbox. Probes carry no model data or tool calls."""
    with service.lock:
        grant = service.grants[session_id]
        run = grant.run
        if dependency is True:
            probe = worker.runner.network_probe
            dependency = 'model'
        else:
            url = service_url(dependency, grant.config.get('mcpServers', {}))
            if not url and 'pr_readiness' in grant.config.get('tools', []):
                url = READINESS_URLS.get(dependency)
            if not url:
                raise RuntimeError('Unconfigured network dependency')
            probe = partial(reachable, url)
        job = service.jobs.get(session_id)
        remaining = _credit(service, run)
        run.network_waiters.add(session_id)
    try:
        service.graph.wait(session_id, 'network')
        emit_progress('waiting_for_network', session_id=session_id, service=dependency, remaining_seconds=int(remaining))
        worker.after_turn()
        while (remaining := _remaining(service, run, job)) > 0:
            ready = probe(timeout=min(4, remaining))
            remaining = _remaining(service, run, job)
            if remaining <= 0:
                break
            if ready:
                if session_id == run.root_id:
                    run.resuming_network_turn = True
                emit_progress('network_restored', session_id=session_id, service=dependency)
                return True
            with run.lane_condition:
                run.lane_condition.wait(min(15, remaining))
        emit_progress('network_wait_expired', session_id=session_id, service=dependency)
        return False
    finally:
        with service.lock:
            _credit(service, run)
            run.network_waiters.remove(session_id)
        service.graph.wait(session_id, None)
