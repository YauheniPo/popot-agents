import io
import json
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from memory import quality_metrics, retrieval
from memory.health import HealthStore, _eligible
from popot_agents import tools
from popot_agents.worker import code_graph, file_worker, pi_session, turn_memory, turn_result


def test_health_restore_active_and_eligible(tmp_path):
    assert _eligible({'text': 't', 'record': {}}, {'signature': 'bad', 'status': 'active'}) is False
    store = HealthStore(tmp_path / 'db')
    doc = {'id': 'doc', 'text': 'A useful fact', 'record': {'project': 'p', 'recorded_at': '2026-01-01'},
           'content_hash': 'h', 'source': 'x'}
    store.scan('u', 'ds', 'project', [doc])
    job = store.enqueue('u', 'ds', 'project', [{**doc, 'lesson': True}], 100)[0]
    assert store.resolve('u', 'ds', job, 'restore', 'Useful', [], 101) is True


class BadModel:
    def embed(self, texts, **kwargs):
        raise RuntimeError('no model')


def test_retrieval_fallback_statements_and_combine(monkeypatch):
    ranker = object.__new__(retrieval.MultilingualRanker)
    ranker.model = BadModel()
    ranker.lock = threading.Lock()
    assert ranker.neighbours(['alpha beta'], ['alpha beta']) == [[0]]
    ranker.model = None
    ranker.lock = threading.Lock()
    assert ranker.neighbours(['alpha beta'], ['alpha beta']) == [[0]]

    record = {'project': 'p', 'references': ['r'], 'memories': [{'kind': 'fact', 'text': 'a'}]}
    hit = {'text': 'wrong', 'raw': {'document_id': 'd'}}
    sources = {'d': {'text': 'wrong', 'raw': {'external_metadata': {'popot_memory': {'record': record}}}}}
    assert retrieval._statements(hit, sources) is None

    left = {'text': 'Fact: a', 'raw': {'document_id': 'd1'}, 'retrieval': {}}
    right = {'text': 'Fact: a', 'raw': {'document_id': 'd2'}, 'retrieval': {}}
    assert retrieval._combine(left, right, [(record, ['Fact: a']),
                                            ({**record, 'project': 'other'}, ['Fact: a'])]) is None
    huge = {'project': 'p', 'references': ['r'], 'memories': [{'kind': 'fact', 'text': 'x' * 4000}]}
    assert retrieval._combine(left, right, [(huge, ['Fact: ' + 'x' * 4000]),
                                            (huge, ['Fact: ' + 'x' * 4000])]) is None


def test_source_blobs_and_symbols_guards(monkeypatch, tmp_path):
    assert tools.source_blobs('', 'HEAD', ['a'], 1) is None
    assert tools.source_blobs(str(tmp_path), 'HEAD', [], 1) is None
    assert tools.source_blobs(str(tmp_path), 'HEAD', ['..'], 1) is None
    with patch.object(tools, '_run_command', side_effect=OSError):
        assert tools.source_blobs(str(tmp_path), 'HEAD', ['a.py'], 5) is None
    with patch.object(tools, '_run_command', return_value='failed'):
        assert tools.source_blobs(str(tmp_path), 'HEAD', ['a.py'], 5) is None
    payload = tools._EXIT_ZERO + '100644 blob ' + 'a' * 40 + '\tfoo.py\x00'
    with patch.object(tools, '_run_command', return_value=payload), patch.object(tools, 'workspace_path', return_value=str(tmp_path)):
        assert tools.source_blobs(str(tmp_path), 'HEAD', ['foo.py'], 5) == {'foo.py': 'a' * 40}
    assert tools.source_symbols(str(tmp_path), {'a.txt': 'a' * 40}, {'x'}, 5) == {}
    assert tools.source_symbols(str(tmp_path), {}, {'x'}, 5) == {}


def test_code_graph_locate_symbols(monkeypatch):
    output = json.dumps({'names': [
        {'match': 'one', 'name': 'f', 'symbols': [{'body_hash': 'h', 'line': 2, 'file': 'file0.py'}]},
        {'match': 'two', 'name': 'skip', 'symbols': [{'body_hash': 'h', 'line': 1, 'file': 'file0.py'}]},
        {'match': 'one', 'name': 'no', 'symbols': [{'line': 1, 'file': 'file0.py'}]},
        {'match': 'one', 'name': 'missing', 'symbols': [{'body_hash': 'h', 'line': 1, 'file': 'other.py'}]},
    ]}).encode()

    def fake(cmd, *args, **kwargs):
        if cmd[0] == 'git':
            if '-s' in cmd:
                return b'200000' if cmd[-1] == 'b' * 40 else b'10'
            return b'def f():\n    pass\n'
        return output

    monkeypatch.setattr(code_graph.subprocess, 'check_output', fake)
    with pytest.raises(ValueError):
        code_graph.locate_symbols('.', {'a.py': 'a' * 40}, ['bad name'])
    assert code_graph.locate_symbols('.', {'big.py': 'b' * 40}, ['f']) == {}
    result = code_graph.locate_symbols('.', {'a.py': 'a' * 40, 'big.py': 'b' * 40}, ['f', 'skip', 'no', 'missing'])
    assert result == {'a.py#f': ['h', 2]}


def test_file_worker_source_symbols_action(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, 'argv', ['file_worker', 'source_symbols'])
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(
        {'directory': str(tmp_path), 'files': {'a.py': 'a' * 40}, 'names': ['f']})))
    out = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', out)
    with patch.object(file_worker, 'workspace_path', return_value=str(tmp_path)), \
            patch.object(code_graph, 'locate_symbols', return_value={'a.py#f': ['h', 1]}):
        file_worker.main()
    assert json.loads(out.getvalue()) == {'a.py#f': ['h', 1]}


def test_pi_session_resumed_checks_and_start_assessment():
    fake = SimpleNamespace(
        run_id='r1', state={'last_passed_suite': 's', 'run_id': 'r1'},
        run_context={'session_id': 'src'}, tool_evidence=[{'suiteKey': 'other'}, {'suiteKey': 's', 'runId': 'other'}])
    assert pi_session.PiSession._resumed_checks(fake) == {}

    def session(user_updates=False, pending=False):
        obj = SimpleNamespace(
            resuming=False, role_config={}, readiness_only=lambda: True,
            requirements={'assessment_role': 'code_reviewer'},
            run_context={'can_delegate': True, 'delegations_remaining': 1},
            extra_tools=['await_tasks', 'delegate_task'], owns_verification=True,
            include_interventions=Mock(), user_updates=user_updates, turn_id='t1', messages=[],
            child_results=SimpleNamespace(failed={}, completed={}))
        class Batch:
            def __init__(self, *args): pass
            def invoke(self, *args, **kwargs):
                if pending:
                    obj.child_results.failed['c'] = {'pending': True}
            def finish(self, calls): return 'FINISHED'
        return obj, Batch

    obj, Batch = session()
    with patch.object(pi_session, 'available_roles', return_value=set()), \
            patch.object(pi_session, 'tool_calls') as tc:
        tc.ToolBatch = Batch
        assert pi_session.PiSession._start_assessment(obj) is None
    obj, Batch = session(user_updates=True)
    with patch.object(pi_session, 'available_roles', return_value={'code_reviewer'}), \
            patch.object(pi_session, 'verification_allows_role', return_value=True), \
            patch.object(pi_session, 'tool_calls') as tc:
        tc.ToolBatch = Batch
        assert pi_session.PiSession._start_assessment(obj) is None
    obj, Batch = session(pending=True)
    with patch.object(pi_session, 'available_roles', return_value={'code_reviewer'}), \
            patch.object(pi_session, 'verification_allows_role', return_value=True), \
            patch.object(pi_session, 'tool_calls') as tc, \
            patch.object(turn_result, 'wait_for_children', return_value='WAIT'):
        tc.ToolBatch = Batch
        assert pi_session.PiSession._start_assessment(obj) == 'WAIT'
    obj, Batch = session(pending=False)
    with patch.object(pi_session, 'available_roles', return_value={'code_reviewer'}), \
            patch.object(pi_session, 'verification_allows_role', return_value=True), \
            patch.object(pi_session, 'tool_calls') as tc:
        tc.ToolBatch = Batch
        assert pi_session.PiSession._start_assessment(obj) == 'FINISHED'


def test_turn_memory_and_turn_result_branches(monkeypatch):
    with patch.object(turn_memory, '_symbol_hint', return_value=None):
        assert turn_memory._add_symbol_hints([], [({'text': 'a'}, {}, None)], {}, 100) is None
    context = next(v for v in vars(turn_memory).values() if isinstance(v, type) and hasattr(v, '_budget'))
    for role in ('qa_engineer', 'code_reviewer', 'backend_engineer'):
        obj = SimpleNamespace(role=role)
        context._budget(obj, True)
        context._budget(obj, False)

    session = SimpleNamespace(
        child_results=SimpleNamespace(failed={'x': {}}, completed={}),
        current_revision=lambda: 'r')
    assert turn_result.verified_readiness(session) is None
    session.child_results = SimpleNamespace(failed={}, completed={'c': {'stage': 'pr_readiness'}})
    with patch.object(turn_result, 'reusable_assessment', return_value=None):
        assert turn_result.verified_readiness(session) is None


def test_retrieval_selected_and_retrieve_duplicate_branches():
    import asyncio
    record = {'project': 'p', 'references': ['r'], 'memories': [{'kind': 'fact', 'text': 'a'}]}
    record2 = {'project': 'p', 'references': ['r'], 'memories': [{'kind': 'fact', 'text': 'a'}, {'kind': 'fact', 'text': 'b'}]}
    other = {**record, 'project': 'q'}
    def src(doc, rec, text='Fact: a'):
        return {'text': text, 'raw': {'document_id': doc, 'external_metadata': {'popot_memory': {'record': rec}}}}
    def hit(text, doc):
        return {'text': text, 'raw': {'document_id': doc}, 'retrieval': {}}
    h1, h2, h3 = hit('Fact: a', 'd1'), hit('Fact: b', 'd2'), hit('Fact: a', 'd3')
    ref = ('', (src('d1', record), src('d2', other), src('d3', record)))
    retrieval._selected([h1, h3], 1, ref)
    ref2 = ('', (src('d1', record2), src('d2', record2, 'Fact: b')))
    retrieval._selected([h1, h2], 2, ref2)
    retrieval._selected([h1, h2, {'text': 'nostmt', 'raw': {'document_id': 'x'}}], 1, ref2)
    retrieval._selected([{'text': 'nostmt', 'raw': {'document_id': 'x'}}, h1], 2, ref2)
    async def chunks(size):
        return [{'text': ''}, {'text': 'same'}, {'text': 'same'}, {'text': 'ok'}]
    asyncio.run(retrieval.retrieve('CHUNKS', 5, chunks, None, lambda hits: hits))
