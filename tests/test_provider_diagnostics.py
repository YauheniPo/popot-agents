from memory.provider_diagnostics import summarize_failures


def test_pr90_transport_errors_are_counted_by_host_and_role():
    dns = {'error_type': 'URLError', 'reason': '<urlopen error [Errno -5] No address associated with hostname>'}
    closed = {'error_type': 'RemoteDisconnected', 'reason': 'Remote end closed connection without response'}
    def sample(role, error):
        import json
        return {'role': role, 'profile': 'ollama_cloud', 'error': json.dumps(error), 'http': 502}
    rows = [sample('planner', dns)] * 60 + [sample('backend_engineer', dns)] * 19
    rows.extend([sample('backend_engineer', closed)] * 2)
    rows.append(sample('planner', {'kind': 'suppressed', 'stage': 'dns_budget'}))
    assert summarize_failures(rows) == [
        {'host': 'ollama.com', 'kind': 'dns_error', 'count': 79, 'roles': ['backend_engineer', 'planner']},
        {'host': 'ollama.com', 'kind': 'connection_closed', 'count': 2, 'roles': ['backend_engineer']},
    ]
    assert summarize_failures([sample('planner', {})])[0]['kind'] == 'unknown_http_502'


def test_historical_agent_lookup_allows_a_cold_phoenix_index(monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import Mock
    from memory import provider_diagnostics as diag

    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.headers = {}
    response.read.return_value = b'{"data":{"id":"fixture"}}'
    opener = Mock()

    def send(call, timeout):
        if call.full_url.endswith('/v1/spans'):
            if timeout < 12:
                raise TimeoutError('cold agent lookup exceeded the socket timeout')
            response.headers = {'Content-Type': 'multipart/mixed; boundary=example'}
            response.read.return_value = b'--example\r\nContent-Type: application/json\r\n\r\n{"data":[]}\r\n--example--\r\n'
        return response

    opener.open.side_effect = send
    monkeypatch.setattr(diag.request, 'build_opener', lambda *_: opener)
    assert diag.provider_diagnostics('a' * 16, None, datetime.now(timezone.utc), 'fixture')['trace'] is None
