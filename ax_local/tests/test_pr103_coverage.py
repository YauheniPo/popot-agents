"""Coverage for PR-103 AX-local edge branches."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest


def test_network_wait_breaks_when_remaining_reaches_zero(monkeypatch):
    from ax_local.api import network_wait

    run = SimpleNamespace(metadata={'networkWaitSeconds': 0}, network_waiters=set(),
                          root_id='root', canceled=threading.Event(),
                          lane_condition=threading.Condition(), network_tick=0.0,
                          deadline=0, workflow=None)
    job = SimpleNamespace(run=run, canceled=threading.Event(), session_id='session',
                          waiting_for='none', deadline=0, workflow=None,
                          config={'_ax_delegation': {'parent_session_id': 'root', 'deadline': 0}})
    service = SimpleNamespace(lock=threading.Lock(),
                              grants={'session': SimpleNamespace(run=run, config={'tools': [], 'mcpServers': {}})},
                              jobs={'session': job}, closed=False,
                              graph=SimpleNamespace(wait=lambda *args: None))
    worker = SimpleNamespace(runner=SimpleNamespace(network_probe=lambda timeout: False),
                             after_turn=lambda: None)
    monkeypatch.setattr(network_wait, '_remaining', Mock(side_effect=[5, 0]))
    monkeypatch.setattr(network_wait, 'emit_progress', lambda *args, **kwargs: None)
    assert network_wait.wait_for_network(service, 'session', worker) is False
    assert not run.network_waiters


def test_memory_worker_limit_requires_memavailable(monkeypatch):
    from ax_local.api import worker_pool

    class FakePath:
        def __init__(self, *args):
            pass

        def read_text(self):
            return 'MemTotal: 1024 kB\n'

    monkeypatch.setattr(worker_pool, 'Path', FakePath)
    with pytest.raises(ValueError, match='Missing MemAvailable'):
        worker_pool.memory_worker_limit()


def test_workflow_cards_rejects_approval_without_publication_reason():
    from ax_local.api import workflow_cards

    cards = workflow_cards.WorkflowCards.__new__(workflow_cards.WorkflowCards)
    cards.dashboard = False
    cards.api = SimpleNamespace()
    card = {'root': 'a' * 16, 'run': 'b' * 16,
            'rows': [{'reason': 'user_input_required'}], 'publications': []}
    with patch.object(workflow_cards, 'lookup', return_value=card):
        assert cards.dispatch('a' * 16, approve='b' * 16) == (409, {})


def test_resource_forward_runs_loop_once_and_stops(monkeypatch, tmp_path):
    from ax_local.cluster import resource_monitoring

    class Child:
        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(resource_monitoring, 'LOCAL', tmp_path)
    monkeypatch.setattr(resource_monitoring, 'Cluster', lambda: SimpleNamespace(command=['kubectl']))
    monkeypatch.setattr(resource_monitoring.fcntl, 'flock', lambda *args: None)
    with patch.object(resource_monitoring.signal, 'signal'), \
         patch.object(resource_monitoring.subprocess, 'Popen', return_value=Child()), \
         patch.object(resource_monitoring.time, 'sleep', side_effect=SystemExit(0)):
        with pytest.raises(SystemExit):
            resource_monitoring.forward()
