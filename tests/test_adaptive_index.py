"""Bounds and isolation of the adaptive test index shared between PR workers."""
import base64
import gzip
import io
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from popot_agents import tools
from popot_agents.worker import file_worker, git_checks

INDEX = '.testmondata.ax'
HEADER = b'SQLite format 3\0'
REPO = 'Example/Project'


def test_index_roundtrip_and_exclusive_import(monkeypatch, capsys):
    checkout = tools.WORKSPACE_ROOT / 'repo'
    checkout.mkdir()
    path = checkout / INDEX
    data = HEADER + bytes(range(256))
    monkeypatch.setattr(file_worker.sys, 'argv', ['worker', 'test_index'])

    def transfer(**args):
        stream = io.StringIO(json.dumps({'directory': 'repo', **args}))
        monkeypatch.setattr(file_worker.sys, 'stdin', stream)
        file_worker.main()
        return capsys.readouterr().out

    assert transfer() == ''
    path.write_bytes(b'unknown format')
    assert transfer() == ''
    path.write_bytes(data)
    packed = transfer()
    assert gzip.decompress(base64.b64decode(packed)) == data
    path.unlink()
    assert transfer(content=packed) == ''
    assert path.read_bytes() == data
    with pytest.raises(FileExistsError):
        transfer(content=packed)


def test_index_rejects_symlink_and_invalid_data():
    checkout = tools.WORKSPACE_ROOT / 'repo'
    checkout.mkdir()
    path = checkout / INDEX
    path.symlink_to(checkout / 'private')
    with pytest.raises(ValueError, match='unsafe test index'):
        file_worker._test_index('repo')
    path.unlink()
    packed = base64.b64encode(gzip.compress(b'invalid database')).decode()
    with pytest.raises(ValueError, match='invalid test index'):
        file_worker._test_index('repo', packed)
    assert not path.exists()


@pytest.fixture
def index_client(monkeypatch):
    monkeypatch.setenv('AX_DELEGATION_URL', 'http://localhost:9000')
    monkeypatch.setenv('AX_DELEGATION_TOKEN', 'fixture')
    session = SimpleNamespace(requirements={'repository': REPO})
    with patch.object(git_checks, 'HTTPConnection') as connect, \
            patch.object(git_checks, '_git') as git, patch.object(tools, '_file_action') as action:
        git.side_effect = lambda _, cmd, *args: 'https://github.com/' + REPO if cmd == 'config' else INDEX
        conn = connect.return_value
        conn.getresponse.return_value.status = 200
        yield session, git, conn, action


def test_index_transfer_respects_origin_ignore_rules_and_local_state(index_client, tmp_path):
    session, git, conn, action = index_client
    local = tmp_path / INDEX
    local.touch()
    git_checks._share_index(session, tmp_path, upload=False)
    git.assert_not_called()
    local.unlink()
    for results in (['https://github.com/other/project'], ['https://github.com/' + REPO, '']):
        git.side_effect = results
        git_checks._share_index(session, tmp_path, upload=False)
    conn.request.assert_not_called()
    action.assert_not_called()


def test_index_transfer_roundtrip_and_failure_isolation(index_client, tmp_path):
    session, _, conn, action = index_client
    action.return_value = ''
    git_checks._share_index(session, tmp_path, upload=True)
    conn.request.assert_not_called()
    action.return_value = 'encoded'
    git_checks._share_index(session, tmp_path, upload=True)
    method, path, body, headers = conn.request.call_args.args
    assert (method, path, body) == ('POST', '/test-index', 'encoded')
    assert headers['X-Repository'] == REPO.lower()
    conn.getresponse.return_value.read.return_value = b'encoded'
    git_checks._share_index(session, tmp_path, upload=False)
    action.assert_called_with('test_index', {'directory': str(tmp_path), 'content': 'encoded'}, 5)
    action.reset_mock()
    conn.getresponse.return_value.read.return_value = b''
    git_checks._share_index(session, tmp_path, upload=False)
    conn.getresponse.side_effect = OSError('offline')
    with patch.object(git_checks.progress, 'trace_event') as event:
        git_checks._share_index(session, tmp_path, upload=False)
    event.assert_called_once_with('test_index_unavailable', reason='OSError')
    action.assert_not_called()
    assert conn.close.call_count == 5
