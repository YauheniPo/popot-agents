import json


def test_partial_sonar_pages_survive_export_and_resume_without_repeating_the_query():
    from popot_agents.worker.sonar_report import capture_page, report_artifact
    query = {'projects': ['example'], 'issueStatuses': ['OPEN'], 'ps': 5}
    report = {}
    def receive(page):
        issues = [{'key': f'I-{i}', 'message': 'Fix the check', 'component': 'example:src/a.py',
                   'textRange': {'startLine': i}, 'rule': 'python:S1', 'author': 'private',
                   'extra': 'x' * 11000} for i in range((page-1)*5, min(page*5, 17))]
        capture_page(report, {**query, 'p': page}, json.dumps({
            'issues': issues, 'paging': {'total': 17, 'pageIndex': page, 'pageSize': 5}}))
    receive(1)
    receive(3)
    receive(1)
    exported = report_artifact(report)
    from popot_agents.artifacts import validate_artifacts
    content = json.loads(validate_artifacts([exported])[0]['content'])
    assert (content['received'], content['total'], content['nextQuery']) == (10, 17, {**query, 'p': 2})
    assert content['issues'][0]['line'] == 0
    assert 'private' not in exported['content']
    assert 'xxxxx' not in exported['content']
    receive(2)
    receive(4)
    content = json.loads(report_artifact(report)['content'])
    assert (content['received'], content['total'], content['nextQuery']) == (17, 17, None)


def test_blocked_worker_exports_full_sonar_page_and_parent_reads_it_after_workspace_removal(monkeypatch):
    import io
    import shutil
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    from popot_agents import tools
    from popot_agents.child_results import ChildResults
    from popot_agents.worker import mcp_client
    from popot_agents.worker.pi_session import run_session

    name = 'mcp__sonarqube__search_sonar_issues_in_projects'
    schema = {'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}
    native = 'search_sonar_issues_in_projects'
    discovered = {name: {'schema': schema, 'server': 'sonarqube', 'native_name': native}}
    arguments = {'projects': ['example'], 'p': 1, 'ps': 5}
    output = json.dumps({'issues': [{'key': str(i), 'component': 'a.py', 'rule': 'test:R1',
        'extra': 'x' * 12000} for i in range(5)], 'paging': {'total': 17, 'pageIndex': 1, 'pageSize': 5}})
    messages = iter([{'tool_calls': [{'type': 'function', 'id': 'search', 'function': {
        'name': name, 'arguments': json.dumps(arguments)}}]}, {'content': json.dumps({
        'status': 'blocked', 'answer': 'Cannot continue', 'errors': ['Unavailable'],
        'evidence': [], 'remaining_work': ['Fetch remaining pages']})}])
    def respond(*args, **kwargs):
        return io.BytesIO(json.dumps({'choices': [{'message': next(messages)}]}).encode())
    state = {}
    child = 'c' * 16
    monkeypatch.setenv('HARNESS_BASE_URL', 'http://fixture/v1')
    monkeypatch.setenv('HARNESS_MODEL', 'fixture')
    monkeypatch.setenv('HARNESS_CHAT_ID', child)
    client = MagicMock()
    sonar = AsyncMock(return_value=SimpleNamespace(content=[SimpleNamespace(type='text', text=output)], is_error=False))
    client.__aenter__.return_value.call_tool = sonar
    with patch.object(mcp_client, 'discover_tools', return_value=discovered), \
         patch('mcp.Client', return_value=client), \
         patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
        run_session('Read the Sonar report', {'mcpServers': {'sonarqube': {'url': 'https://example.test/mcp'}}},
                 state=state, timeout_seconds=120)
    sonar.assert_awaited_once()
    assert state['outcome']['status'] == 'blocked'
    filename = state['outcome']['artifacts'][0]['name']
    assert list((tools.WORKSPACE_ROOT / '.tool-results').iterdir())
    shutil.rmtree(tools.WORKSPACE_ROOT)
    results = ChildResults()
    results.record_response(('security_engineer', 'Read issues'), json.dumps({'role': 'security_engineer',
        'sessionId': child, 'state': 'TASK_STATE_COMPLETED', 'answer': 'Cannot continue', 'outcome': state['outcome']}))
    source, artifact = ChildResults(results.snapshot()).artifact(filename, session_id=child)
    assert source == child
    content = json.loads(artifact['content'])
    assert [r['key'] for r in content['issues']] == list('01234')
    assert content['total'] == 17
    assert content['nextQuery'] == {**arguments, 'p': 2}
