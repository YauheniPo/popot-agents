"""AX delegation telemetry contains topology and elapsed time, never task text."""
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ax_local.cluster.resource_dashboard import dashboard


def test_graph_records_parallel_branches_and_waits_until_final_flush():
    from ax_local.api.agent_graph import AgentGraph

    graph = AgentGraph()
    root, one, two, last = (c * 16 for c in 'abcd')
    run = SimpleNamespace(root_id=root, metadata={'run_id': 'f' * 32, 'request_id': 'check',
                                                 'original_task': 'private assignment'})
    with patch('ax_local.api.agent_graph.time.monotonic', return_value=10) as clock:
        graph.start(run, root, 'planner')
        graph.start(run, one, 'analyst', root)
        graph.start(run, two, 'analyst', root)
        graph.start(run, last, 'qa_engineer', root, [one, two])
        graph.wait(last, 'dependencies')
        graph.wait(root, 'children')
        clock.return_value = 13
        graph.wait(last, 'capacity')
        clock.return_value = 14
        graph.wait(last, None)
        clock.return_value = 18
        graph.wait(root, None)
        graph.finish(run)
        body = graph.snapshot()
    assert 'private assignment' not in json.dumps(body)
    assert graph.snapshot() is None
    metrics = body['resourceMetrics'][0]['scopeMetrics'][0]['metrics']
    def points(name):
        data = next(m for m in metrics if m['name'] == name)['gauge']['dataPoints']
        return [{**{a['key']: a['value']['stringValue'] for a in p['attributes']}, 'value': p['asDouble']}
                for p in data]
    edges = points('popot_agent_edge')
    assert len(edges) == 5
    assert len({p['id'] for p in edges}) == 5
    nodes = points('popot_agent_node')
    assert len(nodes) == 4
    ids = {n['session_id']: n['id'] for n in nodes}
    assert {p['source'] for p in edges if p['target'] == ids[last]} == {ids[root], ids[one], ids[two]}
    waits = {(p['session_id'], p['reason']): p['value'] for p in points('popot_agent_wait_seconds')}
    assert waits[last, 'dependencies'] == 3
    assert waits[last, 'capacity'] == 1
    assert waits[root, 'children'] == 8


def test_graph_panels_use_same_root_and_call_filters():
    panels = dashboard()['panels']
    graph = next(p for p in panels if p['type'] == 'nodeGraph')
    assert {t['refId'] for t in graph['targets']} == {'nodes', 'edges'}
    assert all(t['format'] == 'table' and t['instant'] for t in graph['targets'])
    waits = next(p for p in panels if 'popot_agent_wait_seconds' in p['targets'][0]['expr'])
    for target in graph['targets'] + waits['targets']:
        assert 'root_session_id=~"$root_session_id"' in target['expr']
        assert 'call_id=~"$call_id"' in target['expr']
        assert '[$__range]' in target['expr']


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


def test_agent_graph_uses_only_the_local_prometheus_otlp_endpoint():
    from unittest.mock import MagicMock, patch
    import pytest
    from ax_local.api.agent_graph import _post
    from ax_local.config import AX_CONFIG
    child = MagicMock()
    child.stdout.readline.return_value = 'Starting to serve on 127.0.0.1:12345\n'
    child.poll.return_value = 0
    client = MagicMock()
    client.open.return_value.__enter__.return_value.read.return_value = b'{}'
    with patch.dict(AX_CONFIG, context='kind-test'), \
            patch('ax_local.api.agent_graph.subprocess.Popen', return_value=child) as process, \
            patch('ax_local.api.agent_graph.select.select', return_value=([child.stdout], [], [])), \
            patch('ax_local.api.agent_graph.request.build_opener', return_value=client):
        _post({'resourceMetrics': []})
        client.open.return_value.__enter__.return_value.read.return_value = b''
        _post({'resourceMetrics': []})
        client.open.return_value.__enter__.return_value.read.return_value = b'{"partialSuccess":{"rejectedDataPoints":1}}'
        with pytest.raises(RuntimeError, match='Prometheus rejected'):
            _post({'resourceMetrics': []})
    url = client.open.call_args.args[0].full_url
    assert '/services/http:prometheus:9090/proxy/api/v1/otlp/v1/metrics' in url
    assert '--accept-paths=^' + url.removeprefix('http://127.0.0.1:12345') + '$' in process.call_args.args[0]
