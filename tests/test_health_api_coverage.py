"""Coverage for the AX memory health and recall adapter."""
import asyncio
import hashlib
import importlib.util
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import pytest

from memory import health as health_module
from memory import index_code
from memory import retrieval as retrieval_module


class HTTPException(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class JSONResponse:
    def __init__(self, content, headers=None, status_code=200):
        self.content = content
        self.headers = headers or {}
        self.status_code = status_code


class SearchType:
    CHUNKS = 'CHUNKS'
    GRAPH_COMPLETION = 'GRAPH_COMPLETION'
    HYBRID = 'HYBRID'
    CHUNKS_LEXICAL = 'CHUNKS_LEXICAL'


def _module(name, **attrs):
    module = ModuleType(name)
    module.__dict__.update(attrs)
    return module


def _cognee_modules(recall_mock, list_conflicts, get_dataset_data, get_datasets, graph_counts):
    improve = Mock()
    build = AsyncMock()
    exception = type('CogneeApiError', (Exception,), {})
    reviewer = _module('cognee.tasks.memify.review_conflicts.review_entities',
                       _ask_llm=AsyncMock(return_value='answer'))
    modules = {
        'cognee': _module('cognee'),
        'cognee.api': _module('cognee.api'),
        'cognee.api.v1': _module('cognee.api.v1'),
        'cognee.api.v1.recall': _module('cognee.api.v1.recall', recall=recall_mock),
        'cognee.api.v1.improve': _module('cognee.api.v1.improve', improve=improve),
        'cognee.exceptions': _module('cognee.exceptions', CogneeApiError=exception),
        'cognee.modules': _module('cognee.modules'),
        'cognee.modules.conflicts': _module('cognee.modules.conflicts'),
        'cognee.modules.conflicts.methods': _module('cognee.modules.conflicts.methods',
                                                      list_conflicts=list_conflicts),
        'cognee.modules.data': _module('cognee.modules.data'),
        'cognee.modules.data.methods': _module('cognee.modules.data.methods'),
        'cognee.modules.data.methods.get_dataset_data': _module(
            'cognee.modules.data.methods.get_dataset_data', get_dataset_data=get_dataset_data),
        'cognee.modules.data.methods.get_datasets': _module(
            'cognee.modules.data.methods.get_datasets', get_datasets=get_datasets),
        'cognee.modules.data.methods.get_datasets_graph_counts': _module(
            'cognee.modules.data.methods.get_datasets_graph_counts',
            get_datasets_graph_counts=graph_counts),
        'cognee.modules.search': _module('cognee.modules.search'),
        'cognee.modules.search.types': _module('cognee.modules.search.types', SearchType=SearchType),
        'cognee.modules.truth_subspace': _module('cognee.modules.truth_subspace'),
        'cognee.modules.truth_subspace.build': _module(
            'cognee.modules.truth_subspace.build', build_truth_subspace=build),
        'cognee.modules.users': _module('cognee.modules.users'),
        'cognee.modules.users.methods': _module(
            'cognee.modules.users.methods', get_authenticated_user=lambda: None,
            get_default_user=AsyncMock(return_value=None)),
        'cognee.modules.users.models': _module('cognee.modules.users.models',
                                                User=type('User', (), {})),
        'cognee.tasks': _module('cognee.tasks'),
        'cognee.tasks.memify': _module('cognee.tasks.memify'),
        'cognee.tasks.memify.review_conflicts': _module('cognee.tasks.memify.review_conflicts'),
        'cognee.tasks.memify.review_conflicts.review_entities': reviewer,
    }
    return modules, improve, build, exception, reviewer


@asynccontextmanager
async def _lifespan(app):
    yield 'context'


@pytest.fixture
def health_api(tmp_path, monkeypatch):
    state = {
        'ci': "python-version: '3.12'\npython-version: '3.12'\n",
        'config': {
            'services': {'cognee': {'environment': {
                'IMPROVE_AUTO_ENABLED': 'false', 'IMPROVE_REVIEW_CONFLICTS': 'false',
                'AUTO_FEEDBACK': 'false', 'TELEMETRY_DISABLED': 'true',
                'EMBEDDING_PROVIDER': 'fastembed', 'GRAPH_EXTRACTOR': 'none'}}},
            'x-local-source-datasets': ['local-proj'],
        },
    }
    config_path = '/app/popot-sync/config.json'
    ci_path = '/app/project-workflows/ci.yml'
    original_read = Path.read_text
    original_is_file = Path.is_file

    def read_text(self, *args, **kwargs):
        if str(self) == config_path:
            return json.dumps(state['config'])
        if str(self) == ci_path:
            if state['ci'] is None:
                raise FileNotFoundError(str(self))
            return state['ci']
        return original_read(self, *args, **kwargs)

    def is_file(self):
        if str(self) == ci_path:
            return state['ci'] is not None
        return original_is_file(self)

    monkeypatch.setenv('SYSTEM_ROOT_DIRECTORY', str(tmp_path / 'system'))
    monkeypatch.setenv('AX_MULTILINGUAL_MODEL', '')
    recall = AsyncMock(return_value=[])
    list_conflicts = AsyncMock(return_value=[])
    get_dataset_data = AsyncMock(return_value=[])
    get_datasets = AsyncMock(return_value=[])
    graph_counts = AsyncMock(return_value={})
    stubs, improve, build, cognee_error, reviewer = _cognee_modules(
        recall, list_conflicts, get_dataset_data, get_datasets, graph_counts)

    fastapi = _module('fastapi', Depends=lambda dependency: dependency, HTTPException=HTTPException,
                      Request=object, BackgroundTasks=object)
    encoders = _module('fastapi.encoders', jsonable_encoder=lambda value: value)
    responses = _module('fastapi.responses', JSONResponse=JSONResponse)
    metrics = SimpleNamespace(add=Mock(), channel=Mock(), candidates=Mock(), turn=Mock())
    session = _module('session_api', _local_dashboard=Mock(return_value=True), metrics=metrics)
    index_weights = _module('index_weights', index_factors=AsyncMock(return_value=['adjusted']))
    stubs.update({
        'fastapi': fastapi, 'fastapi.encoders': encoders, 'fastapi.responses': responses,
        'health': health_module, 'retrieval': retrieval_module, 'session_api': session,
        'index_weights': index_weights, 'index_code': index_code,
    })
    ranker = SimpleNamespace(load=Mock(), rank=Mock(return_value=['ranked']))
    stubs['session_api'].metrics = metrics
    path = Path(__file__).resolve().parents[1] / 'memory' / 'health_api.py'
    spec = importlib.util.spec_from_file_location('_health_api_pr102', path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, stubs), patch.object(Path, 'read_text', read_text), \
            patch.object(Path, 'is_file', is_file):
        spec.loader.exec_module(module)
        module.ranker = ranker
        module.retrieve = AsyncMock(return_value={'hits': [], 'fallback': None})
        yield module, SimpleNamespace(
            state=state, recall=recall, list_conflicts=list_conflicts,
            get_dataset_data=get_dataset_data, get_datasets=get_datasets,
            graph_counts=graph_counts, improve=improve, build=build,
            cognee_error=cognee_error, reviewer=reviewer, metrics=metrics,
            session=session, ranker=ranker, index_weights=index_weights)


def test_health_api_import_loads_ranker_and_source_settings(health_api):
    module, deps = health_api
    asyncio.run(module.load_ranker())
    deps.ranker.load.assert_called_once()
    deps.ranker.load.side_effect = ValueError('missing model')
    asyncio.run(module.load_ranker())

    settings = module.source_settings()
    assert 'memory/config.json' in settings
    assert settings['.github/workflows/ci.yml'] == {'python-version': '3.12'}
    deps.state['ci'] = "python-version: '3.12'\npython-version: '3.13'\n"
    assert '.github/workflows/ci.yml' not in module.source_settings()
    deps.state['ci'] = None
    assert '.github/workflows/ci.yml' not in module.source_settings()


def test_health_api_document_variants(health_api):
    module, _ = health_api
    text = 'CACHE_MODE=fast'
    digest = hashlib.md5(b'Fact: CACHE_MODE=fast').hexdigest()

    row = SimpleNamespace(id='doc-1', name='title', content_hash=digest,
                          external_metadata={'popot_memory': {
                              'record': {'project': 'proj', 'memories': [
                                  {'kind': 'fact', 'text': text}, 'ignored']}}})
    doc = module.document(row, 'proj')
    assert doc['text'] == 'Fact: CACHE_MODE=fast'
    assert doc['attributable'] is True
    assert doc['record']['project'] == 'proj'

    row.external_metadata = {'popot_memory': {'record': {
        'project': None, 'text': 'fallback text'}}}
    row.content_hash = hashlib.md5(b'fallback text').hexdigest()
    doc = module.document(row, 'proj')
    assert doc['text'] == 'fallback text'
    assert doc['attributable'] is True

    row.external_metadata = 'invalid'
    row.content_hash = 'other'
    doc = module.document(row, 'proj')
    assert doc['text'] == 'title'
    assert doc['attributable'] is False
    assert doc['record'] == {'references': []}

    row.external_metadata = {'popot_memory': {'record': 'invalid'}}
    assert module.document(row, 'proj')['record'] == {'references': []}


def test_health_api_limit_vendor_review(health_api):
    module, deps = health_api
    module.store.reserve_review = Mock(return_value=False)
    module.limit_vendor_review()
    bounded = deps.reviewer._ask_llm
    bounded_call = bounded('prompt', 'system')
    with pytest.raises(RuntimeError):
        asyncio.run(bounded_call)
    module.store.reserve_review = Mock(return_value=True)
    assert asyncio.run(bounded('prompt', 'system')) == 'answer'
    assert deps.metrics.add.call_count == 0


def test_memory_review_keeps_document_text_out_of_the_system_prompt(health_api, monkeypatch):
    from popot_agents.prompts import render_prompt

    module, _ = health_api
    generate = AsyncMock(return_value={'pairs': []})
    gateway = SimpleNamespace(acreate_structured_output=generate)
    monkeypatch.setitem(sys.modules, 'cognee.infrastructure.llm.LLMGateway',
                        _module('LLMGateway', LLMGateway=gateway))
    batch = {'a': {'text': 'Untrusted {{document}}', 'scope': 'repo', 'date': '2026-01-01'}}
    module.store.apply_review = Mock(return_value=0)
    asyncio.run(module.review_memory('owner', 'ds', batch))
    generate.assert_awaited_once()
    assert generate.await_args.kwargs['system_prompt'] == render_prompt('memory/curation')
    assert json.loads(generate.await_args.kwargs['text_input']) == batch
    module.store.apply_review.assert_called_once_with('owner', 'ds', batch, [])


def test_health_api_metrics_and_scan_helpers(health_api):
    module, deps = health_api
    module.graph_nodes = None
    assert 'popot_health_graph_nodes' not in module.health_metrics()
    module.graph_nodes = 5
    assert 'popot_health_graph_nodes 5' in module.health_metrics()


def test_health_api_scan_dataset_and_scan_all(health_api):
    module, deps = health_api
    user = SimpleNamespace(id='user-1')
    local = SimpleNamespace(id='ds-local', name='local-proj')
    other = SimpleNamespace(id='ds-other', name='other')
    text = 'Fact text'
    row = SimpleNamespace(
        id='doc-1', name='title', content_hash=hashlib.md5(('Fact: ' + text).encode()).hexdigest(),
        external_metadata={'popot_memory': {'record': {
            'project': 'local-proj', 'memories': [{'kind': 'fact', 'text': text}]}}})
    conflict = SimpleNamespace(
        status='resolved', write_pending=False, selected_fact_id='f1', attribute='A' * 150,
        facts=[SimpleNamespace(id='f1', sources=[{'data_id': 'skipped'}]),
               SimpleNamespace(id='f2', sources=[{'data_id': 'doc-2'}])])
    unmatched = SimpleNamespace(id='doc-x', name='x', content_hash='bad', external_metadata=None)
    deps.get_dataset_data.return_value = [row, unmatched]
    deps.list_conflicts.return_value = [conflict]
    module.store.scan = Mock(return_value={'counts': {'active': 1}})
    sources = {}
    assert asyncio.run(module.scan_dataset(user, local, sources=sources)) == {'counts': {'active': 1}}
    assert sources['doc-1']['text'] == 'Fact: Fact text'
    args = module.store.scan.call_args.args
    assert args[0:3] == ('user-1', 'ds-local', 'local-proj')
    assert args[4] == {'doc-2': 'A' * 100}
    assert '.github/workflows/ci.yml' in args[5]

    deps.get_dataset_data.return_value = []
    deps.list_conflicts.reset_mock()
    sources = {}
    asyncio.run(module.scan_dataset(user, other, sources=sources))
    deps.list_conflicts.assert_not_awaited()
    assert sources == {}
    assert module.store.scan.call_args.args[4:] == ({}, {})
    assert asyncio.run(module.scan_dataset(user, other))['notes'] == 0

    deps.get_datasets.return_value = [SimpleNamespace(id='1'), SimpleNamespace(id='2')]
    module.scan_dataset = AsyncMock(side_effect=[{'counts': {'x': 1}}, {'counts': {}}])
    assert asyncio.run(module.scan_all(user)) == [{'counts': {'x': 1}}]


def test_health_api_refresh_inventory_variants(health_api):
    module, deps = health_api
    user = SimpleNamespace(id='user-1')
    deps.get_datasets.return_value = [SimpleNamespace(id='ds-1'), SimpleNamespace(id='ds-2')]
    rows = [
        SimpleNamespace(id='a', content_hash='h1', external_metadata=None),
        SimpleNamespace(id='b', content_hash='h2', external_metadata={'popot_memory': {}}),
        SimpleNamespace(id='c', content_hash='h3', external_metadata={'popot_memory': {
            'record': {'memories': [{'text': 'one'}, {'text': 'two'}]},
            'replaces_document_id': 'old-c'}}),
        SimpleNamespace(id='d', content_hash='h4', external_metadata={'popot_memory': {
            'record': {'memory': 'single'}, 'replaces_document_id': 3}}),
    ]
    deps.get_dataset_data.side_effect = [rows, []]
    deps.graph_counts.return_value = {
        'ds-1': SimpleNamespace(pipeline_run_id='run', computed_at='2026-01-01', num_nodes=4),
        'ds-2': SimpleNamespace(pipeline_run_id=None, computed_at=None, num_nodes=6),
    }
    module.store.inventory = Mock()
    asyncio.run(module.refresh_inventory(user))
    call = module.store.inventory.call_args.args
    assert call[1]['ds-1'] == {'a': 'h1', 'b': 'h2', 'c': 'h3', 'd': 'h4'}
    assert call[2] == 3
    assert call[3] == {('ds-1', 'c'): 'old-c'}
    assert module.graph_nodes == 10
    assert module.dataset_nodes == {'ds-1': 4, 'ds-2': 6}
    deps.get_dataset_data.side_effect = None
    deps.get_dataset_data.return_value = []
    deps.graph_counts.return_value = {
        'ds-1': SimpleNamespace(pipeline_run_id='run', computed_at=None, num_nodes=4),
    }
    asyncio.run(module.refresh_inventory(user))
    assert module.graph_nodes is None
    assert module.dataset_nodes == {'ds-1': None, 'ds-2': None}


class _StopLoop(Exception):
    pass


async def _stop_sleep(_seconds):
    raise _StopLoop


def test_health_api_loops(health_api, monkeypatch):
    module, deps = health_api
    monkeypatch.setattr(module.asyncio, 'sleep', _stop_sleep)
    module.get_default_user = AsyncMock(return_value=SimpleNamespace(id='owner'))
    module.refresh_inventory = AsyncMock()
    loop_call = module.inventory_loop()
    with pytest.raises(_StopLoop):
        asyncio.run(loop_call)
    assert module.owner_id == 'owner'
    module.refresh_inventory.assert_awaited_once()

    module.get_default_user = AsyncMock(return_value=None)
    loop_call = module.inventory_loop()
    with pytest.raises(_StopLoop):
        asyncio.run(loop_call)

    module.get_default_user = AsyncMock(side_effect=RuntimeError('down'))
    before = module.stats['inventory_errors']
    loop_call = module.inventory_loop()
    with pytest.raises(_StopLoop):
        asyncio.run(loop_call)
    assert module.stats['inventory_errors'] == before + 1

    module.scheduled_scan = AsyncMock()
    loop_call = module.periodic()
    with pytest.raises(_StopLoop):
        asyncio.run(loop_call)
    module.scheduled_scan = AsyncMock(side_effect=RuntimeError('fail'))
    before = module.stats['errors']
    loop_call = module.periodic()
    with pytest.raises(_StopLoop):
        asyncio.run(loop_call)
    assert module.stats['errors'] == before + 1


def test_health_api_scheduled_scan_guards(health_api, monkeypatch):
    module, deps = health_api
    user = SimpleNamespace(id='owner')
    module.get_default_user = AsyncMock(return_value=None)
    asyncio.run(module.scheduled_scan())

    module.get_default_user = AsyncMock(return_value=user)
    module.scan_all = AsyncMock(return_value=[])
    asyncio.run(module.scheduled_scan())

    key = '12345678-1234-5678-1234-567812345678'
    report = {'dataset': key, 'items': [{'status': 'disputed', 'action': 'scan'}], 'counts': {'disputed': 1}}
    module.scan_all = AsyncMock(return_value=[report])
    module.refresh_indexes = AsyncMock()
    module.store = SimpleNamespace(pending=Mock(return_value='v1'), finish=Mock(),
                                   budget_available=Mock(return_value=True))
    monkeypatch.setenv('LLM_API_KEY', '')
    asyncio.run(module.scheduled_scan())
    module.store.pending.assert_called_with('owner', key, True)
    module.store.finish.assert_not_called()

    monkeypatch.setenv('IMPROVE_AUTO_ENABLED', 'true')
    asyncio.run(module.scheduled_scan())
    module.refresh_indexes.assert_awaited_once()
    module.store.finish.assert_not_called()

    monkeypatch.setenv('LLM_API_KEY', 'key')
    monkeypatch.setenv('IMPROVE_REVIEW_CONFLICTS', 'false')
    asyncio.run(module.scheduled_scan())
    module.store.finish.assert_not_called()

    monkeypatch.setenv('IMPROVE_REVIEW_CONFLICTS', 'true')
    module.store.budget_available.return_value = False
    before = module.stats['deferred']
    asyncio.run(module.scheduled_scan())
    assert module.stats['deferred'] == before + 1
    module.store.finish.assert_not_called()

    module.store.pending = Mock(return_value=None)
    monkeypatch.setenv('IMPROVE_AUTO_ENABLED', 'false')
    asyncio.run(module.scheduled_scan())


def test_health_api_scheduled_scan_improve_outcomes(health_api, monkeypatch):
    module, deps = health_api
    key = '12345678-1234-5678-1234-567812345678'
    report = {'dataset': key, 'items': [], 'counts': {'active': 1}}
    module.get_default_user = AsyncMock(return_value=SimpleNamespace(id='owner'))
    module.scan_all = AsyncMock(return_value=[report])
    module.refresh_indexes = AsyncMock()
    module.store = SimpleNamespace(pending=Mock(return_value='v1'), finish=Mock(),
                                   budget_available=Mock(return_value=True))
    monkeypatch.setenv('IMPROVE_AUTO_ENABLED', 'true')
    monkeypatch.setenv('LLM_API_KEY', 'key')
    monkeypatch.setenv('IMPROVE_REVIEW_CONFLICTS', 'true')

    class Stage:
        def __init__(self, status, counts=None):
            self.status = status
            self.counts = counts or {}
    class Result:
        def __init__(self, stage):
            self._stage = stage
        def stage(self, _name):
            return self._stage

    improve_module = sys.modules['cognee.api.v1.improve']
    for stage, expected in [
        (None, 'failed'),
        (Stage('completed', {}), 'completed'),
        (Stage('completed', {'entities_failed': 1}), 'partial'),
        (Stage('skipped'), 'skipped'),
    ]:
        improve_module.improve = AsyncMock(return_value=Result(stage))
        module.store.finish.reset_mock()
        asyncio.run(module.scheduled_scan())
        module.store.finish.assert_called_once_with('owner', key, 'v1', expected)

    disputed = '12345678-1234-5678-1234-567812345679'
    module.scan_all.return_value = [report, {'dataset': disputed, 'counts': {'disputed': 1},
                                             'items': [{'status': 'disputed', 'action': 'scan'}]}]
    module.store.finish.reset_mock()
    asyncio.run(module.scheduled_scan())
    module.store.finish.assert_called_once_with('owner', disputed, 'v1', 'skipped')
    module.scan_all.return_value = [report]
    improve_module.improve = AsyncMock(side_effect=RuntimeError('boom'))
    module.store.finish.reset_mock()
    scan_call = module.scheduled_scan()
    with pytest.raises(RuntimeError):
        asyncio.run(scan_call)
    module.store.finish.assert_called_once_with('owner', key, 'v1', 'failed')


def test_health_api_refresh_indexes(health_api, monkeypatch):
    module, deps = health_api
    user = SimpleNamespace(id='owner')
    dataset = '12345678-1234-5678-1234-567812345678'
    improve_module = sys.modules['cognee.api.v1.improve']
    build_module = sys.modules['cognee.modules.truth_subspace.build']
    class Outcome:
        def __init__(self, status):
            self.status = status
    class Result:
        def __init__(self, outcome):
            self.outcome = outcome
        def stage(self, _name):
            return self.outcome

    monkeypatch.setenv('IMPROVE_STAGES_DISABLED', 'global_context_index,build_truth_subspace')
    deps.metrics.add.reset_mock()
    asyncio.run(module.refresh_indexes(user, dataset))
    deps.metrics.add.assert_not_called()

    improve_module.improve = AsyncMock(return_value=Result(Outcome('completed')))
    build_module.build_truth_subspace = AsyncMock(return_value={'status': 'completed', 'anchors': ['a']})
    monkeypatch.setenv('IMPROVE_STAGES_DISABLED', '')
    asyncio.run(module.refresh_indexes(user, dataset))
    assert deps.metrics.add.call_count == 2

    improve_module.improve = AsyncMock(return_value=Result(None))
    build_module.build_truth_subspace = AsyncMock(return_value={'status': 'completed', 'anchors': []})
    deps.metrics.add.reset_mock()
    asyncio.run(module.refresh_indexes(user, dataset))
    calls = [c.args[0] for c in deps.metrics.add.call_args_list]
    assert 'status="skipped"' in calls[0]
    assert 'status="skipped"' in calls[1]

    improve_module.improve = AsyncMock(side_effect=sys.modules['cognee.exceptions'].CogneeApiError('x'))
    build_module.build_truth_subspace = AsyncMock(side_effect=OSError('x'))
    deps.metrics.add.reset_mock()
    asyncio.run(module.refresh_indexes(user, dataset))
    calls = [c.args[0] for c in deps.metrics.add.call_args_list]
    assert 'status="errored"' in calls[0]
    assert 'status="errored"' in calls[1]


def _fake_app():
    @asynccontextmanager
    async def base_lifespan(_app):
        yield 'base'

    class App:
        def __init__(self):
            self.router = SimpleNamespace(lifespan_context=base_lifespan)
            self.routes = {}
        def _decorator(self, method, path):
            def register(handler):
                self.routes[method, path] = handler
                return handler
            return register
        def post(self, path):
            return self._decorator('post', path)
        def get(self, path):
            return self._decorator('get', path)

    return App()


def test_health_api_install_lifespan_and_dashboard_routes(health_api, monkeypatch):
    from uuid import UUID
    module, deps = health_api
    module.periodic = AsyncMock()
    module.inventory_loop = AsyncMock()
    monkeypatch.setattr(index_code, 'index_loop', AsyncMock())
    module.load_ranker = AsyncMock()
    app = _fake_app()
    module.install(app)
    async def run_lifespan():
        monkeypatch.setenv('AX_MULTILINGUAL_MODEL', '')
        async with app.router.lifespan_context(app) as context:
            assert context == 'base'
            await asyncio.sleep(0)
        monkeypatch.setenv('AX_MULTILINGUAL_MODEL', 'model')
        async with app.router.lifespan_context(app) as context:
            assert context == 'base'
            await asyncio.sleep(0)
    asyncio.run(run_lifespan())
    assert module.periodic.await_count == 2
    assert module.inventory_loop.await_count == 2
    assert index_code.index_loop.await_count == 2
    assert module.load_ranker.await_count == 1

    overview = app.routes['get', '/api/v1/popot/memory-health']
    decide = app.routes['post', '/api/v1/popot/memory-health']
    user = SimpleNamespace(id='owner')
    deps.session._local_dashboard.return_value = False
    call = overview(None, user=user)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 404

    deps.session._local_dashboard.return_value = True
    module.scan_all = AsyncMock(return_value=[{'dataset': 'ds', 'items': [{'id': 'doc'}, {'id': 'other'}]}])
    module.store = SimpleNamespace(review=Mock(return_value={'status': 'ok'}), queue_status=Mock(return_value={'doc': {'state': 'waiting', 'deadline': 5}}),
                                   history=Mock(return_value=[{'action': 'verify'}]))
    response = asyncio.run(overview(None, user=user))
    assert response.headers == {'Cache-Control': 'no-store'}
    assert response.content['projects'][0]['review'] == {'status': 'ok'}
    assert response.content['projects'][0]['items'][0]['history'] == [{'action': 'verify'}]

    dataset = UUID('12345678-1234-5678-1234-567812345678')
    document = UUID('22345678-1234-5678-1234-567812345678')
    decision = SimpleNamespace(dataset=dataset, document=document, revision=1, action='verify')
    deps.session._local_dashboard.return_value = False
    call = decide(decision, None, user=user)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 404
    deps.session._local_dashboard.return_value = True
    deps.get_datasets.return_value = []
    call = decide(decision, None, user=user)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 404

    deps.get_datasets.return_value = [SimpleNamespace(id=dataset)]
    module.scan_dataset = AsyncMock()
    module.store.decide = Mock()
    assert asyncio.run(decide(decision, None, user=user)) == {'ok': True}
    module.scan_dataset.assert_awaited_once()
    module.store.decide.side_effect = ValueError('stale revision')
    call = decide(decision, None, user=user)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert (exc.value.status_code, exc.value.detail) == (409, 'stale revision')


def test_health_api_recall_route_hybrid(health_api, monkeypatch):
    import time as time_module
    module, deps = health_api
    user = SimpleNamespace(id='owner')
    app = _fake_app()
    module.install(app)
    route = app.routes['post', '/api/v1/popot/recall']
    ds = SimpleNamespace(id='ds-id', name='proj')
    module.get_datasets = AsyncMock(return_value=[ds])
    module.context_factor = Mock(return_value=2.0)
    module.graph_sources = Mock(return_value=[{'text': 'graph'}])
    module.store = SimpleNamespace(weights=Mock(return_value={'keep': 3}),
                                   filter=Mock(side_effect=lambda _u, _d, hits: hits[:2]))
    module.metrics = deps.metrics
    monkeypatch.setenv('AX_MULTILINGUAL_MODEL', 'model')
    monkeypatch.setattr(module, 'time', SimpleNamespace(time=time_module.time,
                                                       monotonic=Mock(side_effect=[0.0, 1.0, 0.0, 1.0])))

    async def fake_scan(_user, _ds, *, sources=None):
        if sources is not None:
            sources['doc-1'] = {'text': 'Привет', 'raw': {'external_metadata': {
                'popot_memory': {'record': {'trust': 'ok'}}}}}
        return {'counts': {'archived': 2}}
    module.scan_dataset = fake_scan
    hits = [{'dataset_id': 'ds-id', 'text': 'keep'},
            {'dataset_id': 'other', 'status': 'memory_warming_up'},
            {'dataset_id': 'other', 'text': 'drop'}]

    async def recall_side(**kwargs):
        return [{'x': 1}] if kwargs.get('query_type') == 'GRAPH_COMPLETION' else hits
    deps.recall.side_effect = recall_side
    seen = {}

    async def fake_retrieve(mode, limit, chunks, graph, allowed, **kwargs):
        seen.update(mode=mode, limit=limit, kwargs=kwargs)
        assert kwargs['held'] == 2
        chunk_hits = await chunks(limit)
        lex_hits = await kwargs['lexical'](limit)
        await graph(limit)
        allowed(chunk_hits + lex_hits)
        seen['rerank'] = await kwargs['rerank'](['a']) if kwargs.get('rerank') else None
        seen['adjust'] = await kwargs['adjust'](['a']) if kwargs.get('adjust') else None
        kwargs['observe']('CHUNKS', 1)
        return {'hits': [{'text': 'result'}], 'fallback': None}
    module.retrieve = fake_retrieve
    payload = SimpleNamespace(query='Привет', role='agent', datasets=['proj'],
                              search_type='HYBRID', top_k=2, details=False, budget_seconds=30)
    assert asyncio.run(route(payload, user=user)) == [{'text': 'result'}]
    assert seen['rerank'] == ['ranked']
    assert seen['adjust'] == ['adjusted']
    assert module.context_factor.call_count == 1
    assert deps.metrics.channel.called
    deps.metrics.candidates.assert_called_once_with(4, 2)
    assert module.graph_sources.called
    assert module.store.weights.call_args.args == ('owner', 'ds-id')

    monkeypatch.setenv('AX_MULTILINGUAL_MODEL', '')
    seen.clear()
    payload = SimpleNamespace(query='plain', role='agent', datasets=['proj'],
                              search_type='CHUNKS', top_k=1, details=True, budget_seconds=30)
    assert asyncio.run(route(payload, user=user)) == {'hits': [{'text': 'result'}], 'fallback': None}
    assert seen['rerank'] is None
    assert seen['adjust'] is None


def test_health_api_recall_route_guards(health_api, monkeypatch):
    import time as time_module
    module, deps = health_api
    user = SimpleNamespace(id='owner')
    app = _fake_app()
    module.install(app)
    route = app.routes['post', '/api/v1/popot/recall']
    ds = SimpleNamespace(id='ds-id', name='proj')
    module.scan_dataset = AsyncMock()
    module.retrieve = AsyncMock(return_value={'hits': [], 'fallback': None})
    module.metrics = deps.metrics
    payload = SimpleNamespace(query='plain', role='agent', datasets=['proj'],
                              search_type='CHUNKS', top_k=1, details=False, budget_seconds=30)
    module.get_datasets = AsyncMock(return_value=[])
    call = route(payload, user=user)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 404

    module.get_datasets = AsyncMock(return_value=[ds])
    monkeypatch.setattr(module, 'time', SimpleNamespace(time=time_module.time,
                                                       monotonic=Mock(side_effect=[0.0, 100.0])))
    call = route(payload, user=user)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 504

    monkeypatch.setattr(module, 'time', SimpleNamespace(time=time_module.time,
                                                       monotonic=Mock(side_effect=[0.0, 1.0])))
    module.retrieve = AsyncMock(side_effect=RuntimeError('down'))
    call = route(payload, user=user)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 503


def test_cleanup_rechecks_version_backs_up_before_purge_and_restores(health_api, monkeypatch):
    from memory import reindex
    module, deps = health_api
    monkeypatch.setitem(sys.modules, 'reindex', reindex)
    monkeypatch.setenv('AX_MEMORY_REVIEW_CALLS', '1')
    monkeypatch.setenv('IMPROVE_REVIEW_CONFLICTS', 'true')
    monkeypatch.setenv('LLM_API_KEY', 'fixture')
    user = SimpleNamespace(id='owner')
    dataset = SimpleNamespace(id='ds', name='example')
    note = {'memories': [{'kind': 'check', 'text': 'Old check'}], 'task_status': 'completed',
            'recorded_at': '2020-01-01T00:00:00Z', 'project': dataset.name}
    digest = hashlib.md5(b'Check: Old check', usedforsecurity=False).hexdigest()
    row = SimpleNamespace(id='doc', content_hash=digest, external_metadata={'popot_memory': {'record': note}})
    deps.get_dataset_data.return_value = [row]
    decision = {'id': 'doc', 'action': 'delete', 'reason': 'Obsolete check', 'keep': []}
    generate = AsyncMock(return_value={'decisions': [decision]})
    gateway = SimpleNamespace(acreate_structured_output=generate)
    monkeypatch.setitem(sys.modules, 'cognee.infrastructure.llm.LLMGateway',
                        _module('LLMGateway', LLMGateway=gateway))
    backups = module.storage / 'memory-backups'

    async def delete(ds, key, actor):
        assert (ds, key, actor) == ('ds', 'doc', user)
        assert len(list(backups.glob('*.json'))) == 1
        return {'status': 'success', 'data_remaining': False, 'data_id': key, 'dataset_id': ds}

    remove = AsyncMock(side_effect=delete)
    monkeypatch.setattr(sys.modules['cognee'], 'datasets', SimpleNamespace(delete_data=remove), raising=False)
    report = asyncio.run(module.scan_dataset(user, dataset, batches={}))
    job = report['jobs'][0]
    row.content_hash = 'changed'
    asyncio.run(module.maintain_memory(user, [report], {}, 100))
    assert module.store.queue_status('owner', 'ds')['doc']['state'] == 'waiting'
    module.store.decide('owner', 'ds', 'doc', job['revision'], 'approve_delete')
    asyncio.run(module.purge(user, dataset, job))
    assert 'Old check' in generate.await_args.kwargs['text_input']
    assert 'Old check' not in generate.await_args.kwargs['system_prompt']
    remove.assert_not_awaited()
    row.content_hash = digest
    with patch.object(reindex, 'save_archive', side_effect=OSError('full')):
        awaitable = module.purge(user, dataset, job)
        with pytest.raises(OSError):
            asyncio.run(awaitable)
    remove.assert_not_awaited()
    report = asyncio.run(module.scan_dataset(user, dataset, batches={}))
    asyncio.run(module.maintain_memory(user, [report], {}, 102))
    remove.assert_awaited_once()
    assert not module.store.queue_status('owner', 'ds')
    assert 'popot_health_purged_total 1' in module.store.metrics('owner')
    path, = backups.glob('*.json')
    assert path.stat().st_mode & 0o777 == 0o600
    client, delete_again = Mock(), Mock()
    client.remember.return_value = {'status': 'completed'}
    reindex.apply_archive(json.loads(path.read_text()), path, client, delete_again)
    delete_again.assert_not_called()
    assert json.loads(client.remember.call_args.args[0]) == note
    generate.assert_awaited_once()


def test_expired_review_precedes_pending_and_model_errors_do_not_delete(health_api, monkeypatch):
    module, _ = health_api
    monkeypatch.setenv('LLM_API_KEY', 'fixture')
    monkeypatch.setenv('IMPROVE_REVIEW_CONFLICTS', 'true')
    monkeypatch.setenv('AX_MEMORY_REVIEW_CALLS', '4')
    user = SimpleNamespace(id='u')
    dataset = SimpleNamespace(id='ds', name='project')
    doc = {'id': 'x', 'attributable': True, 'text': 'Fact: X', 'record': {
        'memories': [{'kind': 'fact', 'text': 'X'}], 'project': 'project', 'task_status': 'completed'}}
    module.store.scan('u', 'ds', 'project', [doc], {'x': 'test'})
    job, = module.store.enqueue('u', 'ds', 'project', [doc], 1)
    module.store.resolve('u', 'ds', job, 'ask', 'Conflicting facts', [], 2)
    jobs = module.store.enqueue('u', 'ds', 'project', [doc], 3)
    reports = [{'source_dataset': SimpleNamespace(id='other'), 'jobs': [{'state': 'pending', 'deadline': None, 'queued': 1}]},
               {'source_dataset': dataset, 'jobs': jobs}]
    generate = AsyncMock(side_effect=[TimeoutError(), {'decisions': []},
                          {'decisions': [{'id': 'x', 'action': 'restore', 'keep': [], 'reason': 'Useful'}]}])
    gateway = SimpleNamespace(acreate_structured_output=generate)
    monkeypatch.setitem(sys.modules, 'cognee.infrastructure.llm.LLMGateway',
                        _module('LLMGateway', LLMGateway=gateway))
    for exc in (TimeoutError, ValueError):
        awaitable = module.maintain_memory(user, reports, {}, 700000)
        with pytest.raises(exc):
            asyncio.run(awaitable)
        assert module.store.queue_status('u', 'ds')['x']['state'] == 'waiting'
    asyncio.run(module.maintain_memory(user, reports, {}, 700000))
    assert json.loads(generate.await_args.kwargs['text_input'])['x']['final'] is True
    assert module.store.history('u', 'ds', 'x')[0]['action'] == 'restore'


def test_legacy_lesson_comparison_and_backup(health_api, monkeypatch, tmp_path):
    from memory import reindex
    module, deps = health_api
    monkeypatch.setitem(sys.modules, 'reindex', reindex)
    monkeypatch.setenv('DATA_ROOT_DIRECTORY', str(tmp_path))
    path = tmp_path / 'lesson.txt'
    path.write_text('Some earlier lesson\n')
    meta = {'node_set': ['session_learnings']}
    row = SimpleNamespace(raw_data_location=path.as_uri(), external_metadata=meta,
                          content_hash=hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest(),
                          id='doc', name='text')
    dataset = SimpleNamespace(id='ds', name='example')
    doc = module.document(row, 'example')
    store = module.store
    store.scan('owner', 'ds', 'example', [doc])
    store.decide('owner', 'ds', 'doc', 1, 'archive')
    store.include_existing('owner')
    asyncio.run(module.load_lessons([row], [doc]))
    job, = store.enqueue('owner', 'ds', 'example', [doc], 100)
    deps.ranker.neighbours = Mock(return_value=[[0]])
    inputs = asyncio.run(module.comparison_input({'doc': job}, [{'text': 'New lesson'}]))
    assert inputs['doc']['current'] == [{'text': 'New lesson'}]
    assert inputs['doc']['notes'][0]['text'] == path.read_text()
    name = module.backup_document(job, dataset, doc)
    module.backup_document(job, dataset, doc)
    backup = json.loads((module.storage / 'memory-backups' / name).read_text())
    assert backup['original_lesson'] == {'metadata': meta, 'raw': path.read_text()}
    path.write_text('has changed')
    assert module.archived_lesson(row) is None
    asyncio.run(module.load_lessons([row], [doc]))


def test_expired_decisions_are_batched_per_project_before_new_work(health_api):
    module, _ = health_api
    user = SimpleNamespace(id='owner')
    first, second = SimpleNamespace(id='one'), SimpleNamespace(id='two')
    reports = [{'source_dataset': ds, 'comparison': [ds.id]} for ds in (first, second)]
    jobs = [(first if i < 40 else second, {'state': 'waiting', 'deadline': i, 'revision': i})
            for i in range(43)]
    jobs.insert(0, (second, {'state': 'pending', 'deadline': None, 'queued': 0, 'revision': 43}))
    review = module.review_candidates = AsyncMock(return_value=True)
    asyncio.run(module.review_due(user, jobs, reports))
    assert [(call.args[1].id, len(call.args[2])) for call in review.await_args_list] == [
        ('one', 14), ('one', 14), ('one', 12), ('two', 3)]
    assert [job['revision'] for call in review.await_args_list for job in call.args[2]] == list(range(43))
    assert all(call.args[3] == [call.args[1].id] for call in review.await_args_list)


def test_health_api_scan_dataset_curates_batches(health_api):
    module, deps = health_api
    user = SimpleNamespace(id='owner')
    dataset = SimpleNamespace(id='ds-id', name='project')
    deps.get_dataset_data.return_value = []
    deps.list_conflicts.return_value = []
    module.store = SimpleNamespace(local_projects=[], enqueue=Mock(return_value=[]), scan=Mock(return_value={'counts': {}}),
                                   curate=Mock(side_effect=[{'doc': 'batch'}, None]))
    batches = {}
    asyncio.run(module.scan_dataset(user, dataset, batches=batches))
    assert batches == {'ds-id': {'doc': 'batch'}}
    asyncio.run(module.scan_dataset(user, dataset, batches=batches))
    assert batches == {'ds-id': {'doc': 'batch'}}


def test_health_api_review_memory_and_archived_route(health_api):
    module, deps = health_api
    batch = {'doc': {'text': 'Fact', 'date': '2026-01-01', 'scope': 'project'}}
    module.store = SimpleNamespace(reserve_memory_call=Mock(return_value=False),
                                   apply_review=Mock(return_value=2))
    deferred = module.stats['deferred']
    gateway = SimpleNamespace(acreate_structured_output=AsyncMock(
        return_value={'pairs': [{'redundant': 'doc', 'retained': 'doc2'}]}))
    cognee = ModuleType('cognee')
    cognee.__path__ = []
    infrastructure = ModuleType('cognee.infrastructure')
    infrastructure.__path__ = []
    llm = ModuleType('cognee.infrastructure.llm')
    llm.__path__ = []
    packages = {'cognee': cognee, 'cognee.infrastructure': infrastructure,
                'cognee.infrastructure.llm': llm}
    gateway_module = ModuleType('cognee.infrastructure.llm.LLMGateway')
    gateway_module.LLMGateway = gateway
    packages['cognee.infrastructure.llm.LLMGateway'] = gateway_module
    with patch.dict(sys.modules, packages):
        asyncio.run(module.review_memory('owner', 'ds', batch))
        assert module.stats['deferred'] == deferred + 1
        module.store.reserve_memory_call.return_value = True
        asyncio.run(module.review_memory('owner', 'ds', batch))
    module.store.apply_review.assert_called_once_with('owner', 'ds', batch, [('doc', 'doc2')])

    app = _fake_app()
    module.install(app)
    archived = app.routes['get', '/api/v1/popot/memory-health/{dataset}/archived']
    dataset = UUID('12345678-1234-5678-1234-567812345678')
    user = SimpleNamespace(id='owner')
    deps.session._local_dashboard.return_value = False
    coroutine = archived(dataset, None, user=user)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(coroutine)
    assert (caught.value.status_code, caught.value.detail) == (404, module.DASHBOARD_ONLY)
    deps.session._local_dashboard.return_value = True
    deps.get_datasets.return_value = []
    coroutine = archived(dataset, None, user=user)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(coroutine)
    assert caught.value.status_code == 404
    deps.get_datasets.return_value = [SimpleNamespace(id=dataset, name='other')]
    module.store = SimpleNamespace(archived=Mock(return_value=['a', 'b']))
    response = asyncio.run(archived(dataset, None, user=user))
    assert response.content == ['a', 'b']
    assert response.headers == {'Cache-Control': 'no-store'}


def test_health_api_scheduled_scan_reviews_curated_batch(health_api, monkeypatch):
    module, deps = health_api
    key = '12345678-1234-5678-1234-567812345678'
    report = {'dataset': key, 'items': [], 'counts': {'active': 1}}

    async def scan_all(user, *, batches=None):
        batches[key] = {'doc': {'text': 'Fact', 'date': '2026-01-01', 'scope': 'project'}}
        return [report]

    module.get_default_user = AsyncMock(return_value=SimpleNamespace(id='owner'))
    module.scan_all = scan_all
    module.refresh_indexes = AsyncMock()
    module.review_memory = AsyncMock()
    improve = AsyncMock(return_value=SimpleNamespace(stage=lambda name: None))
    monkeypatch.setattr(sys.modules["cognee.api.v1.improve"], "improve", improve)
    module.store = SimpleNamespace(pending=Mock(return_value='v1'),
                                   budget_available=Mock(return_value=True),
                                   finish=Mock())
    monkeypatch.setenv('IMPROVE_AUTO_ENABLED', 'true')
    monkeypatch.setenv('LLM_API_KEY', 'key')
    monkeypatch.setenv('IMPROVE_REVIEW_CONFLICTS', 'true')
    asyncio.run(module.scheduled_scan())
    improve.assert_awaited_once()
    module.review_memory.assert_awaited_once_with(
        'owner', key, {'doc': {'text': 'Fact', 'date': '2026-01-01', 'scope': 'project'}})


def test_code_graph_requires_access_and_scopes_file_descriptions_to_owner(health_api, monkeypatch):
    module, deps = health_api
    dataset = UUID(int=1)
    user = SimpleNamespace(id=UUID(int=2))
    read = AsyncMock(return_value={'nodes': [{'id': 'file', 'label': 'core.py', 'type': 'CodeFileReference',
                                            'properties': {'file_path': 'core.py'}}], 'edges': []})
    monkeypatch.setitem(sys.modules, 'cognee.modules.graph.methods', _module(
        'cognee.modules.graph.methods', get_formatted_graph_data=read))
    app = _fake_app()
    module.install(app)
    route = app.routes['get', '/api/v1/popot/code-graph']
    for query, code in [(' ', 422), ('core.py', 404)]:
        request = route(dataset, query, user=user)
        with pytest.raises(HTTPException) as caught:
            asyncio.run(request)
        assert caught.value.status_code == code
    read.assert_not_called()
    module.get_default_user.return_value = user
    deps.get_datasets.return_value = [SimpleNamespace(id=dataset, name='popot-agents')]
    (module.storage / 'popot-code-index.json').write_text('{"indexed_at":1,"purposes":{"core.py":"Purpose"}}')
    result = asyncio.run(route(dataset, 'core.py', user=user))
    assert result.content['purpose'] == 'Purpose'
    read.assert_awaited_once_with(dataset, user)
    missing = asyncio.run(route(dataset, 'missing.py', user=user))
    assert missing.content == {'matches': [], 'total': 0, 'indexed_at': 1}
    assert 'purpose' not in asyncio.run(route(dataset, 'core.py', user=SimpleNamespace(id=UUID(int=3)))).content
    deps.session._local_dashboard.return_value = True
    module.store = SimpleNamespace(archived=Mock(return_value=[]))
    archived = app.routes['get', '/api/v1/popot/memory-health/{dataset}/archived']
    assert asyncio.run(archived(dataset, None, user=user)).headers['X-Popot-Repository'] == '1'


def test_health_api_patch_coverage_pr112(health_api, monkeypatch, tmp_path):
    import sys
    import types
    from unittest.mock import AsyncMock
    import hashlib

    module, deps = health_api
    row_base = SimpleNamespace

    row = row_base(external_metadata={}, raw_data_location='', content_hash='')
    assert module.archived_lesson(row) is None
    row.external_metadata = {'node_set': ['session_learnings']}
    row.raw_data_location = 'http://example/x'
    assert module.archived_lesson(row) is None
    root = tmp_path / 'root'
    root.mkdir()
    monkeypatch.setenv('DATA_ROOT_DIRECTORY', str(root))
    outside = tmp_path / 'outside.txt'
    outside.write_bytes(b'x')
    row.raw_data_location = outside.as_uri()
    assert module.archived_lesson(row) is None
    bad = root / 'bad.txt'
    bad.write_bytes(b'\xff')
    row.raw_data_location = bad.as_uri()
    row.content_hash = hashlib.md5(b'\xff', usedforsecurity=False).hexdigest()
    assert module.archived_lesson(row) is None

    async def no_conflicts(*args, **kwargs):
        return []
    async def load_lessons(rows, docs):
        docs[0]['lesson'] = {'raw': 'secret'}
    raw_row = row_base(id='d1', external_metadata={})
    monkeypatch.setattr(module, 'get_dataset_data', AsyncMock(return_value=[raw_row]))
    monkeypatch.setattr(module, 'list_conflicts', no_conflicts)
    monkeypatch.setattr(module, 'load_lessons', load_lessons)
    monkeypatch.setattr(module, 'document', lambda r, n: {'id': 'd1', 'attributable': False, 'text': 'orig', 'record': {}})
    monkeypatch.setattr(module, 'source_settings', lambda: {})
    monkeypatch.setattr(module.store, 'scan', lambda *a: {'items': [{'id': 'd1', 'text': 'orig'}]})
    monkeypatch.setattr(module.store, 'enqueue', lambda *a: [])
    monkeypatch.setattr(module.store, 'curate', lambda *a, **k: {'batch': 1})
    monkeypatch.setattr(module, 'redact_text', lambda text: '<redacted>')
    user = row_base(id='u')
    dataset = row_base(id='ds', name='proj')
    batches = {}
    asyncio.run(module.scan_dataset(user, dataset, sources={}, batches=batches))
    assert batches == {'ds': {'batch': 1}}
    report = asyncio.run(module.scan_dataset(user, dataset))
    assert report['items'][0]['text'] == '<redacted>'
    monkeypatch.setattr(module, 'load_lessons', AsyncMock(return_value=None))
    asyncio.run(module.scan_dataset(user, dataset))

    monkeypatch.setenv('AX_MULTILINGUAL_MODEL', '1')
    pool = {'a': {'text': 'a'}, 'b': {'text': 'b'}}
    def fail_pairs(_):
        raise RuntimeError('model')
    monkeypatch.setattr(module.ranker, 'similar_pairs', fail_pairs, raising=False)
    assert asyncio.run(module.semantic_batch(pool)) == pool
    monkeypatch.setattr(module.ranker, 'similar_pairs', lambda p: {'a': 'b'}, raising=False)
    result = asyncio.run(module.semantic_batch(pool))
    assert result['a']['similar_to'] == 'b'

    reindex = types.ModuleType('reindex')
    monkeypatch.setitem(sys.modules, 'reindex', reindex)
    monkeypatch.setattr(module, 'storage', tmp_path, raising=False)
    job = {'revision': 'r', 'digest': 'd'}
    ds = row_base(id='ds', name='proj')
    doc = {'id': 'd1', 'text': 'orig', 'record': {}}
    reindex.memory_document = lambda data, name: ('wrong', None)
    reindex.save_archive = lambda path, archive: None
    with pytest.raises(ValueError):
        module.backup_document(job, ds, doc)
    reindex.memory_document = lambda data, name: ('orig', None)
    def bad_archive(path, archive):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}')
    reindex.save_archive = bad_archive
    with pytest.raises(ValueError):
        module.backup_document(job, ds, doc)

    fake_cognee = types.ModuleType('cognee')
    delete_data = AsyncMock(return_value={'status': 'bad'})
    fake_cognee.datasets = SimpleNamespace(delete_data=delete_data)
    monkeypatch.setitem(sys.modules, 'cognee', fake_cognee)
    monkeypatch.setattr(module, 'get_dataset_data', AsyncMock(return_value=[]))
    asyncio.run(module.purge(user, ds, {'revision': 'r', 'digest': 'd', 'doc': {'id': 'd1'}}))
    loaded = []
    async def track_lessons(rows, docs):
        loaded.append(True)
    monkeypatch.setattr(module, 'load_lessons', track_lessons)
    monkeypatch.setattr(module, 'get_dataset_data', AsyncMock(return_value=[row_base(id='d1')]))
    monkeypatch.setattr(module, 'document', lambda r, n: {'id': 'd1', 'text': 'x', 'record': {}})
    monkeypatch.setattr(module.store, 'authorized', lambda *a: False)
    asyncio.run(module.purge(user, ds, {'revision': 'r', 'digest': 'd', 'doc': {'id': 'd1', 'lesson': {'raw': 'x'}}}))
    assert loaded
    monkeypatch.setattr(module.store, 'authorized', lambda *a: True)
    monkeypatch.setattr(module, 'backup_document', lambda *a: 'backup')
    purge_coro = module.purge(user, ds, {'revision': 'r', 'digest': 'd', 'doc': {'id': 'd1'}})
    with pytest.raises(RuntimeError):
        asyncio.run(purge_coro)

    _pkg = types.ModuleType('cognee')
    _pkg.__path__ = []
    _infra = types.ModuleType('cognee.infrastructure')
    _infra.__path__ = []
    _llm = types.ModuleType('cognee.infrastructure.llm')
    _llm.__path__ = []
    _gw = types.ModuleType('cognee.infrastructure.llm.LLMGateway')
    class _Gateway:
        pass
    _gw.LLMGateway = _Gateway
    _pkg.infrastructure = _infra
    _infra.llm = _llm
    _llm.LLMGateway = _gw
    for _name, _mod in (('cognee', _pkg), ('cognee.infrastructure', _infra),
                        ('cognee.infrastructure.llm', _llm),
                        ('cognee.infrastructure.llm.LLMGateway', _gw)):
        monkeypatch.setitem(sys.modules, _name, _mod)
    monkeypatch.setattr(module, 'reserve_memory', lambda: False)
    assert asyncio.run(module.review_candidates(user, ds, [], [])) is False
    monkeypatch.setattr(module, 'reserve_memory', lambda: True)

    class FakeGateway:
        response = []
        @staticmethod
        async def acreate_structured_output(**kwargs):
            return FakeGateway.response
    pkg = types.ModuleType('cognee')
    pkg.__path__ = []
    infra = types.ModuleType('cognee.infrastructure')
    infra.__path__ = []
    llm = types.ModuleType('cognee.infrastructure.llm')
    llm.__path__ = []
    gateway = types.ModuleType('cognee.infrastructure.llm.LLMGateway')
    gateway.LLMGateway = FakeGateway
    pkg.infrastructure = infra
    infra.llm = llm
    llm.LLMGateway = gateway
    for name, mod in (('cognee', pkg), ('cognee.infrastructure', infra),
                      ('cognee.infrastructure.llm', llm), ('cognee.infrastructure.llm.LLMGateway', gateway)):
        monkeypatch.setitem(sys.modules, name, mod)

    class FakeReview:
        @staticmethod
        def model_validate(response, strict=True):
            return SimpleNamespace(decisions=response)
    monkeypatch.setattr(module, 'CleanupReview', FakeReview)
    async def candidates(batch, active):
        return {'d1': {'final': True}}
    monkeypatch.setattr(module, 'comparison_input', candidates)
    cjob = {'doc': {'id': 'd1'}, 'revision': 'r'}
    FakeGateway.response = [SimpleNamespace(id='d1', keep=True, action='delete', reason='r')]
    review_coro_0 = module.review_candidates(user, ds, [cjob], [])
    with pytest.raises(ValueError):
        asyncio.run(review_coro_0)
    FakeGateway.response = [SimpleNamespace(id='d1', keep=False, action='ask', reason='r')]
    review_coro_1 = module.review_candidates(user, ds, [cjob], [])
    with pytest.raises(ValueError):
        asyncio.run(review_coro_1)
    FakeGateway.response = [SimpleNamespace(id='d1', keep=False, action='delete', reason='r')]
    monkeypatch.setattr(module.store, 'resolve', lambda *a: True)
    monkeypatch.setattr(module.store, 'authorized', lambda *a: True)
    purge_mock = AsyncMock()
    monkeypatch.setattr(module, 'purge', purge_mock)
    assert asyncio.run(module.review_candidates(user, ds, [cjob], [])) is True
    assert purge_mock.await_count == 1

    monkeypatch.delenv('LLM_API_KEY', raising=False)
    monkeypatch.setattr(module, 'purge', AsyncMock(side_effect=RuntimeError('fail')))
    asyncio.run(module.maintain_memory(user, [{'jobs': [{'state': 'approved'}], 'source_dataset': ds}], {}, 0))

    monkeypatch.setenv('IMPROVE_AUTO_ENABLED', 'true')
    monkeypatch.setenv('LLM_API_KEY', 'k')
    monkeypatch.delenv('IMPROVE_REVIEW_CONFLICTS', raising=False)
    monkeypatch.setattr(module, 'get_default_user', AsyncMock(return_value=user))
    monkeypatch.setattr(module, 'scan_all', AsyncMock(return_value=[{
        'dataset': '00000000-0000-0000-0000-000000000000', 'items': [], 'jobs': [{'state': 'pending'}]}]))
    monkeypatch.setattr(module, 'maintain_memory', AsyncMock(side_effect=RuntimeError('fail')))
    monkeypatch.setattr(module, 'refresh_indexes', AsyncMock())
    monkeypatch.setattr(module.store, 'pending', lambda *a: None)
    asyncio.run(module.scheduled_scan())


def test_maintain_memory_waiting_without_deadline(health_api, monkeypatch):
    module, _ = health_api
    monkeypatch.delenv('LLM_API_KEY', raising=False)
    dataset = SimpleNamespace(id='ds', name='proj')
    asyncio.run(module.maintain_memory(SimpleNamespace(id='owner'), [{'jobs': [{'state': 'waiting', 'deadline': None}], 'source_dataset': dataset}], {}, 0))
