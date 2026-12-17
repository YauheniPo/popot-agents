"""Coverage for Sonar issue capture and repository code-graph helpers."""
import json
import time

from popot_agents.worker import code_graph as cg
from popot_agents.worker import sonar_report


def test_sonar_page_issue_capture_and_report_edges(monkeypatch):
    assert sonar_report._page_info({'paging': [1]}, {}) is None
    assert sonar_report._page_info({'paging': {'pageIndex': 1, 'pageSize': 10, 'total': -1}}, {}) is None
    assert sonar_report._issue_row({}) is None
    truncated = sonar_report._issue_row({'key': 'k', 'message': 'x' * 2001})
    assert len(truncated['message']) == 2000
    assert truncated['messageTruncated'] is True

    report = {}
    sonar_report.capture_page(report, {}, 'not-json')
    sonar_report.capture_page(report, {}, '[]')
    sonar_report.capture_page(report, {}, json.dumps({'issues': [], 'paging': []}))
    sonar_report.capture_page(report, {}, json.dumps({
        'issues': [{}], 'paging': {'pageIndex': 1, 'pageSize': 10, 'total': 1}}))
    assert report['rows'] == {}

    monkeypatch.setattr(sonar_report, 'RUNTIME', {'limits': {'tool_output_chars': 10}})
    report = {}
    sonar_report.capture_page(report, {}, json.dumps({
        'issues': [{'key': 'k'}], 'paging': {'pageIndex': 1, 'pageSize': 10, 'total': 1}}))
    assert report['rows'] == {}

    artifact = sonar_report.report_artifact({
        'query': {}, 'total': 2, 'size': 10,
        'rows': {'0': {'key': 'k', 'message': 'a'}, '1': {'key': 'k', 'message': 'b'}},
    })
    content = json.loads(artifact['content'])
    assert content['received'] == 1


def test_code_graph_relations_tree_files_and_batch(monkeypatch):
    relations = cg._relations('a.py', b'import os\n')
    assert 'os' in relations['imports']

    git = lambda *args, **kwargs: (
        b'100644 blob oid 200000\ta.py\0'
        b'100644 blob oid 10\tREADME.md\0')
    assert cg._tree_files(git, 'HEAD') == []

    batch = cg._batch_files([('a.py', b'one', 1_500_000), ('b.py', b'two', 1_000_000)], set())
    assert [entry[0] for entry in batch] == ['a.py']


def test_code_graph_match_blobs_errors_and_deadline():
    assert cg._match_blobs(b'', [('a.py', b'oid', 1)], time.monotonic() - 1, set()) == []
    assert cg._match_blobs(b'badheader\nbody\n', [('a.py', b'oid', 1)], time.monotonic() + 10, set()) == []
    malformed = b'oid blob 5\ndef (\n'
    assert cg._match_blobs(malformed, [('a.py', b'oid', 5)], time.monotonic() + 10, set()) == []


def test_code_graph_guard_and_empty_batch(monkeypatch, tmp_path):
    assert cg.code_graph(tmp_path, []) is None
    assert cg._graph_rows([(1, {'path': 'x', 'defines': ['a' * 4000]})]) == []

    repo = tmp_path / 'repo'
    (repo / '.git').mkdir(parents=True)
    monkeypatch.setattr(cg, '_git_runner', lambda repository, deadline: (
        lambda *args, **kwargs: b'abc\n'))
    monkeypatch.setattr(cg, '_tree_files', lambda git, revision: [])
    monkeypatch.setattr(cg, '_batch_files', lambda files, terms: [])
    assert cg.code_graph(repo, ['focus']) == {'revision': 'abc', 'files': [], 'partial': True}
