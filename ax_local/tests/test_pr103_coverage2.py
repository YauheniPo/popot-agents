"""Coverage for PR-103 AX graph, runner, delegation and cleanup branches."""
import json
import plistlib
import threading
import time
from collections import deque
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest


def test_agent_graph_export_errors_other_roots_and_close():
    from ax_local.api import agent_graph
    from ax_local.api.agent_graph import AgentGraph

    graph = AgentGraph()
    graph.start(SimpleNamespace(root_id='root1', metadata={'run_id': 'r1'}), 'a', 'backend_engineer')
    graph.start(SimpleNamespace(root_id='root2', metadata={'run_id': 'r2'}), 'b', 'backend_engineer')
    graph.finish(SimpleNamespace(root_id='root1'))
    assert 'a' not in graph.nodes
    assert 'b' in graph.nodes

    graph.stop = Mock()
    graph.stop.wait.side_effect = [False, True]
    graph.snapshot = Mock(side_effect=[{'resourceMetrics': []}, None])
    with patch.object(agent_graph, '_post', side_effect=OSError('down')) as post:
        graph._export()
    post.assert_called_once()

    graph.thread = Mock()
    graph.thread.is_alive.return_value = True
    graph.close()
    graph.thread.join.assert_called_once_with(timeout=3)


def test_ax_chat_resolve_contract_and_network_pause_paths():
    from ax_local.api import ax_runner
    from popot_agents.worker.model_transport import _NetworkOffline

    runner = SimpleNamespace(network_probe=None, proxy_token=None, base_url='http://fixture/v1',
                             model='m', model_parameters={}, delegation=None,
                             remote=Mock(), snapshot_mode='messages')
    chat = ax_runner.AxChat(runner=runner, container_name='popot-chat-session', timeout_seconds=5)
    chat.resume = Mock()
    run = SimpleNamespace(persistent=True, root_id='session', metadata={'run_id': 'run'})
    with patch.object(ax_runner, 'model_contract', return_value={'criteria': 1}) as contract:
        assert chat._resolve_contract(run, 'session', 5) is None
    assert run.metadata['criteria'] == 1
    headers = contract.call_args.kwargs['headers']
    assert 'X-Popot-Network-Wait' not in headers
    assert 'Authorization' not in headers

    runner.network_probe = object()
    runner.proxy_token = 'tok'
    exc = ax_runner.ContractError('offline')
    exc.__cause__ = _NetworkOffline()
    with patch.object(ax_runner, 'model_contract', side_effect=exc):
        assert chat._resolve_contract(run, 'session', 5) == {'network_pause': True}

    service = SimpleNamespace(turn=Mock(return_value=nullcontext(run)),
                              turn_context=Mock(return_value=None))
    runner.delegation = service
    chat._resolve_contract = Mock(return_value={'network_pause': True})
    assert chat.send('work') == {'network_pause': True}

    chat._resolve_contract = Mock(return_value=None)
    with patch.object(ax_runner, 'worker_turn_seconds', return_value=30), \
         patch.object(ax_runner.time, 'monotonic', side_effect=[0, 10, 20]):
        with pytest.raises(Exception, match='deadline exceeded during task interpretation'):
            chat.send('work')

    runner.delegation = service
    runner.network_probe = None
    service.turn = Mock(return_value=nullcontext(None))
    service.turn_context = Mock(return_value={'network_recovery': True, 'keep': 1})
    runner.remote = Mock(return_value={'answer': 'ok'})
    with patch.object(ax_runner, 'worker_turn_seconds', return_value=30):
        assert chat.send('work') == {'answer': 'ok'}
    payload = runner.remote.call_args.args[1]
    assert payload['run_context'] == {'keep': 1}

    paused_run = SimpleNamespace(persistent=True, root_id='other', metadata={'run_id': 'run'})
    service.turn = Mock(return_value=nullcontext(paused_run))
    service.turn_context = Mock(return_value=None)
    runner.remote = Mock(return_value={'network_setup_pause': 'github'})
    with patch.object(ax_runner, 'worker_turn_seconds', return_value=30):
        assert chat.send('work') == {'network_pause': 'github'}


def test_delegation_await_children_credits_network_wait_and_progress_phases():
    from ax_local.api import delegation
    from ax_local.api.delegation import DelegationService

    def make_service(run):
        service = DelegationService.__new__(DelegationService)
        service.lock = threading.Lock()
        service.jobs = {}
        service.grants = {'parent': SimpleNamespace(run=run)}
        service.store = SimpleNamespace(get=lambda sid: {
            'roleConfig': {'_ax_delegation': {'parent_session_id': 'parent'}}})
        service.closed = False
        service.graph = SimpleNamespace(wait=Mock())
        return service

    run = SimpleNamespace(metadata={'run_id': 'run', 'networkWaitSeconds': 0},
                          network_waiters={'parent'}, deadline=0,
                          canceled=threading.Event(), root_id='parent')
    service = make_service(run)
    worker = SimpleNamespace(get_checkpoint=Mock(return_value={
        'failed_delegations': [('k', {'pending': True, 'session_id': 'child'})]}))
    with patch.object(delegation, 'emit_progress'), \
         patch.object(delegation.network_wait, '_credit') as credit:
        deadline = time.monotonic() + 10
        with pytest.raises(TimeoutError):
            service.await_children('parent', worker, [], deadline)
    credit.assert_called_once()

    run.network_waiters = set()
    run.metadata = {'run_id': 'run', 'networkWaitSeconds': 5}
    service = make_service(run)
    with patch.object(delegation, 'emit_progress'), \
         patch.object(delegation.network_wait, '_credit') as credit:
        deadline = time.monotonic() + 10
        with pytest.raises(TimeoutError):
            service.await_children('parent', worker, [], deadline)
    credit.assert_not_called()

    job = SimpleNamespace(
        config={'_ax_role': 'backend_engineer',
                '_ax_delegation': {'root_session_id': 'root', 'parent_session_id': 'parent'}},
        session_id='sess', progress_model='m', canceled=threading.Event(),
        run=SimpleNamespace(canceled=threading.Event()), lock=threading.Lock(),
        activity=deque(), activity_seq=0, waiting_for=None)
    progress_service = DelegationService.__new__(DelegationService)
    with patch.object(delegation, 'scoped_progress', side_effect=lambda role, message, **kwargs: message):
        for event, waiting in [('waiting_for_network', 'network'),
                               ('network_restored', None),
                               ('network_wait_expired', None)]:
            progress_service._record_progress(job, json.dumps({
                'event': event, 'agent_role': 'backend_engineer',
                'agent_session_id': 'sess', 'root_session_id': 'root',
                'parent_session_id': 'parent', 'model': 'm'}))
            assert job.waiting_for == waiting


def test_cache_cleanup_skips_missing_locked_and_cli_paths(tmp_path, monkeypatch):
    from ax_local.cluster import cache_cleanup

    cache_cleanup.clean_files(tmp_path)
    (tmp_path / 'gvisor').mkdir()
    with patch.object(cache_cleanup.fcntl, 'flock', side_effect=BlockingIOError):
        cache_cleanup.clean_files(tmp_path)
    with patch.object(cache_cleanup, 'install') as install:
        cache_cleanup.main(['--install'])
    install.assert_called_once()
    monkeypatch.setattr(cache_cleanup, 'LOCAL', tmp_path)
    with patch.object(cache_cleanup, 'clean_files') as clean, \
         patch.object(cache_cleanup, 'prune') as prune, \
         patch.object(cache_cleanup, 'report') as report:
        cache_cleanup.main([])
    clean.assert_called_once_with(cache_cleanup.LOCAL)
    prune.assert_called_once()
    report.assert_called_once_with(cache_cleanup.LOCAL, prune.return_value)


def test_cache_cleanup_install_guards_and_launchctl(tmp_path, monkeypatch):
    from ax_local.cluster import cache_cleanup

    with patch.object(cache_cleanup.sys, 'platform', 'linux'), \
         patch.object(cache_cleanup.shutil, 'which', return_value=None):
        with pytest.raises(SystemExit, match='Requires macOS'):
            cache_cleanup.install()

    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setattr(cache_cleanup, 'LOCAL', tmp_path / 'local')
    monkeypatch.setattr(cache_cleanup, 'ROOT', tmp_path / 'root')
    plist = home / 'Library/LaunchAgents' / (cache_cleanup.LABEL + '.plist')
    run = Mock(return_value=SimpleNamespace(returncode=0))
    with patch.object(cache_cleanup.sys, 'platform', 'darwin'), \
         patch.object(cache_cleanup.shutil, 'which', return_value='/usr/local/bin/docker'), \
         patch.object(cache_cleanup.Path, 'home', return_value=home), \
         patch.object(cache_cleanup.subprocess, 'run', run):
        cache_cleanup.install()
        assert plist.exists()
        assert any('bootstrap' in call.args[0] for call in run.call_args_list)
        run.reset_mock()
        cache_cleanup.install()
        assert any('bootout' in call.args[0] for call in run.call_args_list)
        run.reset_mock()
        run.return_value = SimpleNamespace(returncode=1)
        cache_cleanup.install()
        assert not any('bootout' in call.args[0] for call in run.call_args_list)
        plist.write_bytes(plistlib.dumps({'WorkingDirectory': '/elsewhere'}))
        with pytest.raises(SystemExit, match='another checkout'):
            cache_cleanup.install()


def test_ax_chat_restore_rejects_invalid_checkpoint():
    from ax_local.api import ax_runner
    from popot_agents.runtime_config import RUNTIME
    runner = SimpleNamespace(remote=Mock(), snapshot_mode='messages')
    chat = ax_runner.AxChat(runner=runner, container_name='popot-chat-session', timeout_seconds=5)
    oversized = {'messages': ['x' * (RUNTIME['limits']['history_bytes'] + 1)]}
    for checkpoint in (['not-a-dict'], oversized):
        with pytest.raises(ax_runner.AgentRunError, match='invalid workflow checkpoint'):
            chat.restore([], checkpoint=checkpoint)
    runner.remote.assert_not_called()


def test_ax_chat_retains_setup_checkpoint_only_for_same_run():
    from ax_local.api import ax_runner
    runner = SimpleNamespace(remote=Mock(), snapshot_mode='messages')
    chat = ax_runner.AxChat(runner=runner, container_name='popot-chat-session', timeout_seconds=5)
    checkpoint = {'run_id': 'run-1', 'messages': [{'role': 'tool', 'content': 'receipt'}]}
    chat._checkpoint = dict(checkpoint)
    chat._retain_setup_checkpoint(SimpleNamespace(metadata={'run_id': 'run-1'}))
    assert chat._checkpoint == checkpoint
    chat._retain_setup_checkpoint(SimpleNamespace(metadata={'run_id': 'run-2'}))
    assert chat._checkpoint == {}
