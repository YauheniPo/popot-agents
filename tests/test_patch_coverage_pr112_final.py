import json
from types import SimpleNamespace

from ax_local.cluster import registry_cleanup as registry
from memory import health, retrieval
from popot_agents import tools
from popot_agents.child_results import ChildResults
from popot_agents.worker import turn_result
from popot_agents.worker.pi_session import PiSession


def test_registry_candidates_skip_existing_and_rotate_guard(tmp_path, monkeypatch):
    def request(method, path, port=5001):
        digest = path.rsplit('/', 1)[-1]
        return digest, {'schemaVersion': 2, 'manifests': [{'digest': 'a'}, {'digest': 'b'}]}

    monkeypatch.setattr(registry, '_request', request)
    result = registry._candidates({'a', 'b'}, set(), {'a', 'b'})
    assert result == []

    pin = tmp_path / 'ax04/worker-image'
    pin.parent.mkdir(parents=True)
    pin.write_text(f'localhost:5001/{registry.REPO}@new')

    def docker(*args):
        if args[:2] == ('container', 'inspect'):
            return json.dumps([{'State': {'Running': True}, 'Config': {'Image': 'registry:3'}, 'Id': 'cid', 'Image': 'img'}])
        if args[0] == 'port':
            return '127.0.0.1:5001'
        raise AssertionError(args)

    revisions = iter([{'old'}, {'new'}])
    uploads = iter([False, True, False, False, False])
    tags = iter([{'ax04': 'new'}, {'other': 'x'}])
    monkeypatch.setattr(registry, '_docker', docker)
    monkeypatch.setattr(registry, '_revisions', lambda *args: next(revisions))
    monkeypatch.setattr(registry, '_uploads', lambda *args: next(uploads))
    monkeypatch.setattr(registry, '_tags', lambda *args, **kwargs: next(tags))
    monkeypatch.setattr(registry, '_candidates', lambda *args: {'sha'})
    monkeypatch.setattr(registry.subprocess, 'check_output', lambda *args, **kwargs: 'NAME\n')
    assert registry.rotate(tmp_path) == 0


def test_source_blobs_truncated_and_failed(monkeypatch):
    monkeypatch.setattr(tools, '_run_command', lambda *args, **kwargs: 'exit_code=1\n')
    assert tools.source_blobs('dir', 'HEAD', ['a.py'], 10) is None
    monkeypatch.setattr(tools, '_run_command', lambda *args, **kwargs: tools._EXIT_ZERO + '\n[output truncated]')
    assert tools.source_blobs('dir', 'HEAD', ['a.py'], 10) is None


def test_health_enqueue_digest_and_state_conditions(tmp_path, monkeypatch):
    store = health.HealthStore(tmp_path / 'db')
    doc = {'id': 'doc', 'text': 'A useful fact', 'record': {'project': 'p', 'recorded_at': '2026-01-01'},
           'content_hash': 'h', 'source': 'x'}
    store.scan('u', 'ds', 'project', [doc])

    monkeypatch.setattr(health, '_fingerprint', lambda _doc: 'same')
    monkeypatch.setattr(health, '_CLEANUP_SQL',
                        "SELECT revision, 'same' AS digest, 'bogus' AS state, queued, updated, deadline, reason "
                        "FROM cleanup WHERE revision=?")
    assert store.enqueue('u', 'ds', 'project', [{**doc, 'lesson': True}], 100) == []
    monkeypatch.setattr(health, '_CLEANUP_SQL',
                        "SELECT revision, 'other' AS digest, 'pending' AS state, queued, updated, deadline, reason "
                        "FROM cleanup WHERE revision=?")
    assert store.enqueue('u', 'ds', 'project', [{**doc, 'lesson': True}], 101) == []


def test_selected_all_branch_combinations():
    def src(doc, text):
        record = {'project': 'p', 'references': ['r'], 'memories': [{'kind': 'fact', 'text': text}]}
        return {'text': 'Fact: ' + text, 'raw': {'document_id': doc,
                'external_metadata': {'popot_memory': {'record': record}}}}

    def hit(doc, text):
        return {'text': 'Fact: ' + text, 'raw': {'document_id': doc}, 'retrieval': {}}

    a, b, c = hit('d1', 'a'), hit('d2', 'b'), hit('d3', 'c')
    ref = ('', (src('d1', 'a'), src('d2', 'b'), src('d3', 'c')))
    empty = {'text': 'none', 'raw': {'document_id': 'missing'}, 'retrieval': {}}
    assert retrieval._selected([], 5, None) == []
    assert retrieval._selected([a], 1, ref) == [a]
    assert retrieval._selected([a, empty], 1, ref) == [a]
    retrieval._selected([a, b, c], 1, ref)


def test_verified_readiness_source_session_conditions():
    session = PiSession.__new__(PiSession)
    session.tool_evidence = []
    session.requirements = {'repository': 'o/r', 'pullRequest': 1, 'coverage_scope': 'none',
                            'issues': False, 'repair': False}
    receipt = {'kind': 'pr_readiness', 'source': 'tool_result', 'repository': 'o/r', 'pullRequest': 1,
               'revision': 'a' * 40, 'status': 'passed', 'observedAt': '2026-01-01T00:00:00Z'}
    for source in ('other', 'c'):
        child = {'stage': 'pr_readiness', 'observations': [{**receipt, 'sourceSessionId': source}]}
        session.child_results = ChildResults({'completed_delegations': {'c': child}})
        report = {'remaining_work': []}
        verified = turn_result._assess_requirements(session, receipt['revision'], report, published=False)
        assert verified is (source == 'c')


def test_checkpoint_skips_unsuccessful_cached_suite():
    session = SimpleNamespace(
        role_config={}, messages=[], child_results=SimpleNamespace(snapshot=lambda: {}),
        child_recoveries={}, handoff_recoveries=set(), tool_evidence=[], implementation_possible=False,
        included_intervention_ids=set(), delivered_intervention_ids=set(), user_updates={},
        requirements=None, published_pr=None, auto_checkout=False, sonar_report={}, eval_summary=[], operator_progress={},
        run_id='run-1', check_cache={'failed': {'suiteKey': 'suite', 'status': 'failed'}},
        run_context={'session_id': 'session-1'}, requested_wait=None, review_progress=None,
        state={}, memory=SimpleNamespace(scope_changed=False))
    turn_result._checkpoint(session, 'partial', {'status': 'partial'})
    assert session.state['run_id'] == 'run-1'
    assert 'last_passed_suite' not in session.state
