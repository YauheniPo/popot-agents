"""Coverage for workflow card lookup and validation branches."""
import socket
from contextlib import nullcontext
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock

from ax_local.api import workflow_cards as wc
from popot_agents.orchestrator.session_store import SessionStore

ROOT = 'a' * 16
RUN = '1' * 32
AT = 1750000000


def _api(tmp_path):
    store = SessionStore(tmp_path)
    return SimpleNamespace(store=store, delegation=None)


def test_lookup_skips_current_without_started_at_and_returns_none(tmp_path):
    api = _api(tmp_path)
    api.store.save(ROOT, 'fixture', [], 'planner', {
        '_workflow': {'run_id': '2' * 32},
        '_workflow_runs': [{'run_id': RUN, 'started_at': '2025-01-01T00:00:00+00:00'}],
    })
    assert wc.lookup(api, ROOT, None) is None


def test_lookup_skips_finished_before_selected_turn(tmp_path):
    api = _api(tmp_path)
    api.store.save(ROOT, 'fixture', [], 'planner', {
        '_workflow': {
            'run_id': RUN, 'started_at': '2025-01-01T00:00:00+00:00',
            'finished_at': '2025-02-01T00:00:00+00:00', 'state': 'blocked',
            'outcome': {'reason': 'workflow_no_progress'},
        },
    })
    assert wc.lookup(api, ROOT, AT) is None


def test_lookup_completed_non_assistant_message_and_no_blocked_answer(tmp_path):
    api = _api(tmp_path)
    api.store.save(ROOT, 'fixture', [{'role': 'user', 'content': 'hello'}], 'planner', {
        '_workflow': {
            'run_id': RUN, 'started_at': '2025-01-01T00:00:00+00:00',
            'state': 'completed', 'outcome': {'status': 'completed'},
        },
    })
    card = wc.lookup(api, ROOT, None)
    assert card['answer'] == ''
    assert card['canContinue'] is False


def test_workflow_cards_socket_cleanup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = Path('stale.sock')
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(path))
    sock.close()
    cards = wc.WorkflowCards(str(path), SimpleNamespace())
    try:
        cards.server_close()
        assert not path.exists()
        cards.server_close()
    finally:
        if path.exists():
            path.unlink()


def test_dispatch_validation_artifact_answers_and_approval_branches(monkeypatch):
    cards = object.__new__(wc.WorkflowCards)
    cards.dashboard = False
    cards.api = SimpleNamespace(store=SimpleNamespace(), session_lock=lambda root: nullcontext())
    cards.lock = Lock()
    cards.pending = set()
    cards.failures = {}
    assert cards.dispatch('bad') == (400, {})

    monkeypatch.setattr(wc, 'lookup', lambda api, worker, at, artifact=None: {'artifact': True})
    assert cards.dispatch(ROOT, artifact=('x', 'y')) == (200, {'artifact': True})

    monkeypatch.setattr(wc, 'lookup', lambda api, worker, at, artifact=None: {
        'root': ROOT, 'run': RUN, 'rows': [{'reason': 'other'}]})
    assert cards.dispatch(ROOT, answers={'q': 'a'}) == (409, {})
    assert cards.dispatch(ROOT, resume='run') == (409, {})

    monkeypatch.setattr(wc, 'lookup', lambda api, worker, at, artifact=None: {
        'root': ROOT, 'run': RUN, 'canContinue': True, 'rows': [{'reason': 'publication_approval_required'}],
        'publications': [{'id': 'op', 'state': 'pending_approval', 'requestedRun': RUN}]})
    assert cards.dispatch(ROOT, approve='wrong') == (409, {})
    approval = Mock(spec=wc.approve_publication, return_value=False)
    monkeypatch.setattr(wc, 'approve_publication', approval)
    assert cards.dispatch(ROOT, approve='op', run=RUN, base='b' * 40) == (409, {})
    approval.assert_called_once_with(cards.api.store, ROOT, RUN, 'op', base='b' * 40)


def test_continue_records_transport_failure(monkeypatch):
    cards = object.__new__(wc.WorkflowCards)
    cards.api = SimpleNamespace(server_address=('127.0.0.1', 12345))
    cards.lock = Lock()
    cards.pending = set()
    cards.failures = {}

    class Connection:
        def __init__(self, *args, **kwargs):
            self.close = Mock()

        def request(self, *args, **kwargs):
            raise OSError('down')
    monkeypatch.setattr(wc, 'HTTPConnection', Connection)
    cards._continue('root', 'run')
    assert cards.failures == {'root': ('run', None)}
    assert cards.pending == set()
