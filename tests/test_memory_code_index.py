import asyncio
from io import BytesIO
import json
import runpy
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from memory import index_code


def test_received_snapshot_is_private_to_the_indexer(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(sys, 'argv', [index_code.__file__, '--receive'])
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(buffer=BytesIO(b'{}')))
    receiver = runpy.run_path(index_code.__file__, run_name='__main__')
    snapshot = receiver['PENDING']
    assert snapshot.is_relative_to(tmp_path)
    assert receiver['REPO'].parent == snapshot.parent
    assert snapshot.read_bytes() == b'{}'
    assert snapshot.stat().st_mode & 0o077 == 0
    assert snapshot.parent.stat().st_mode & 0o077 == 0


def test_snapshot_contains_only_tracked_runtime_sources_from_the_working_tree(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
    for path in ('pyproject.toml', 'popot_agents/tool.py', 'memory/ui/panel.tsx', 'ax_local/tests/test.py',
                 'scripts/run.mjs', 'memory/.env', 'memory/settings.json', 'other/tool.py'):
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text('initial')
    (repo / 'memory/link.py').symlink_to(repo / 'memory/.env')
    subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
    (repo / 'popot_agents/tool.py').write_text('working_tree')
    (repo / 'memory/local.py').write_text('untracked')
    dest = tmp_path / 'snapshot'
    index_code.materialize(index_code.sources(repo), dest)
    assert {str(p.relative_to(dest)) for p in dest.rglob('*') if p.is_file()} == {
        'pyproject.toml', 'popot_agents/tool.py', 'memory/ui/panel.tsx', 'scripts/run.mjs'}
    assert (dest / 'popot_agents/tool.py').read_text() == 'working_tree'


def test_index_loop_retries_failed_snapshot_once_then_skips_unchanged_input(tmp_path, monkeypatch, caplog):
    pending = tmp_path / 'pending'
    state = tmp_path / 'state'
    monkeypatch.setattr(index_code, 'PENDING', pending)
    monkeypatch.setattr(index_code, 'REPO', tmp_path / 'repo')
    remember = AsyncMock(side_effect=[ValueError('private source text'), SimpleNamespace(status='completed')])
    monkeypatch.setitem(sys.modules, 'cognee', SimpleNamespace(remember=remember))
    ticks = iter(range(4))

    async def tick(_):
        step = next(ticks)
        if step == 0:
            pending.write_text(json.dumps({'pyproject.toml': '', 'popot_agents/core.py': 'pass'}))
        if step == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, 'sleep', tick)
    loop = index_code.index_loop(state)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loop)
    assert remember.await_count == 2
    assert state.exists()
    assert 'will retry' in caplog.text
    assert 'private source text' not in caplog.text


def test_refresh_validates_snapshot_and_retries_only_unfinished_work(tmp_path):
    state = tmp_path / 'state'
    pending = tmp_path / 'pending'
    repo = tmp_path / 'popot-agents'
    files = {'pyproject.toml': '[project]', 'popot_agents/core.py': '"""Operate the queue."""'}
    remember = AsyncMock(return_value=SimpleNamespace(status='completed'))

    def refresh():
        pending.write_text(json.dumps(files))
        return asyncio.run(index_code.refresh(remember, pending, state, repo))

    assert refresh()
    assert not repo.exists()
    assert json.loads(state.read_text())['purposes']['popot_agents/core.py'] == 'Operate the queue.'
    assert not refresh()
    initial = state.read_bytes()
    del files['pyproject.toml']
    with pytest.raises(ValueError, match='Incomplete'):
        refresh()
    files['pyproject.toml'] = '[project]'
    for path in ('../outside.py', '/etc/secret.py', 'memory/tests/bad.py', 'memory/.env'):
        files[path] = 'invalid'
        with pytest.raises(ValueError):
            refresh()
        del files[path]
    files['popot_agents/core.py'] = 'def incomplete('
    with pytest.raises(SyntaxError):
        refresh()
    remember.assert_awaited_once()
    files['popot_agents/core.py'] = 'def replacement(): pass'
    remember.return_value.status = 'errored'
    with pytest.raises(RuntimeError):
        refresh()
    assert not repo.exists()
    assert state.read_bytes() == initial
    remember.return_value.status = 'completed'
    assert refresh()
    assert json.loads(state.read_text())['purposes'] == {}


def test_file_dependencies_are_scoped_bounded_and_directional():
    def node(key, kind, path, label):
        return dict(id=key, type=kind, label=label, properties={'file_path': path, 'line': 7})
    graph = dict(nodes=[node('f', 'CodeFileReference', 'a.py', 'a.py'),
                        node('a', 'CodeSymbol', 'a.py', 'a.start'),
                        node('b', 'CodeSymbol', 'b.py', 'b.run'),
                        node('c', 'CodeSymbol', 'c.py', 'c.run'),
                        node('i', 'ExternalDependency', 'a.py', 'a -> os'),
                        node('x', 'TextDocument', 'a.py', 'private')],
                 edges=[dict(source=s, target=t, label='calls') for s, t in [('a', 'b'), ('c', 'a'), ('x', 'a')]])
    graph['edges'].append({'source': 'a', 'target': 'c', 'label': 'contains'})
    data = index_code.dependencies(graph, 'a.py')
    assert data == index_code.dependencies(graph, node_id='f')
    assert data['symbols'] == ['a.start · a.py:7']
    assert data['imports'] == ['os']
    assert data['outgoing'] == ['calls b.run · b.py:7']
    assert data['incoming'] == ['calls from c.run · c.py:7']
    assert index_code.dependencies(graph, 'start')['path'] == 'a.py'
    assert index_code.dependencies(graph, 'STA')['path'] == 'a.py'
    assert index_code.dependencies(graph, ' ')['matches'] == []
    assert index_code.dependencies(graph, 'run')['matches'] == ['b.py', 'c.py']
    assert index_code.dependencies(graph, 'private')['matches'] == []
    graph['nodes'].extend(node(str(i), 'CodeSymbol', 'a.py', f'a.fn{i}') for i in range(60))
    result = index_code.dependencies(graph, 'a.py')
    assert len(result['symbols']) <= 30
    assert result['totals']['symbols'] == 61


def test_code_import_only_builds_repository_graph(tmp_path):
    remember = AsyncMock(return_value=SimpleNamespace(status='completed'))
    asyncio.run(index_code.ingest(remember, tmp_path))
    remember.assert_awaited_once_with(str(tmp_path), dataset_name='popot-agents', self_improvement=False,
                                     codegraph_config={'treat_as_repository': True, 'include_documents': False,
                                                       'index_vectors': False})
    remember.return_value.status = 'errored'
    with pytest.raises(RuntimeError, match='errored'):
        asyncio.run(index_code.ingest(remember, tmp_path))


def test_publisher_cli_sends_sources_over_stdin_and_rejects_unknown_options(monkeypatch, tmp_path):
    run = Mock()
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(index_code, 'ROOT', tmp_path)
    files = {'popot_agents/core.py': '"""Compute totals."""'}
    monkeypatch.setattr(index_code, 'sources', lambda root: files)
    monkeypatch.setattr(sys, 'argv', [index_code.__file__])
    index_code.main()
    assert run.call_args.args[0][-1] == '--receive'
    assert json.loads(run.call_args.kwargs['input']) == files
    monkeypatch.setattr(sys, 'argv', [index_code.__file__, '--unknown'])
    with pytest.raises(SystemExit, match='Usage'):
        index_code.main()
    run.assert_called_once()


def test_background_publisher_exits_when_another_watcher_holds_the_lock(monkeypatch, tmp_path):
    start = Mock()
    monkeypatch.setattr(index_code, 'ROOT', tmp_path)
    monkeypatch.setattr(subprocess, 'Popen', start)
    monkeypatch.setattr(sys, 'argv', [index_code.__file__, '--start'])
    index_code.main()
    assert start.call_args.kwargs['start_new_session']
    assert start.call_args.args[0][-1] == '--watch'
    monkeypatch.setattr(sys, 'argv', start.call_args.args[0][1:])
    monkeypatch.setattr(index_code.fcntl, 'flock', Mock(side_effect=BlockingIOError))
    inspect = Mock(side_effect=AssertionError('Second watcher started polling'))
    monkeypatch.setattr(index_code, 'container_start', inspect)
    index_code.main()
    inspect.assert_not_called()


def test_publisher_debounces_changes_and_retries_docker_restarts(monkeypatch, tmp_path):
    monkeypatch.setattr(index_code, 'ROOT', tmp_path)
    monkeypatch.setattr(index_code.time, 'sleep', lambda delay: None)
    busy = subprocess.TimeoutExpired('docker', 20)
    running = SimpleNamespace(stdout='running first')
    restarted = SimpleNamespace(stdout='running second')
    down = SimpleNamespace(stdout='exited second')
    states = [running] * 5 + [busy, down, restarted, restarted, down, down, down]
    monkeypatch.setattr(subprocess, 'run', Mock(side_effect=states))
    monkeypatch.setattr(index_code, 'sources', Mock(side_effect=[
        {'name': name} for name in ('editing', 'saved', 'saved', 'saved', 'saved', 'saved', 'saved')]))
    sent = Mock(side_effect=[subprocess.CalledProcessError(1, 'docker'), None, None])
    monkeypatch.setattr(index_code, 'publish', sent)
    index_code.watch()
    assert [call.args[0] for call in sent.call_args_list] == [b'{"name": "saved"}'] * 3


def test_query_includes_requested_definition_even_in_large_files():
    nodes = [dict(id=str(i), type='CodeSymbol', label=f'core.method{i}', properties={'file_path': 'core.py'})
             for i in range(70)]
    result = index_code.dependencies(dict(nodes=nodes, edges=[]), 'method69')
    assert result['symbols'][0] == 'core.method69 · core.py'
