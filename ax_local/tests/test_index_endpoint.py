"""The index endpoint trusts only the server-side repository and role."""
import asyncio
from threading import Lock
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from ax_local.api.a2a_sdk import _test_index
from ax_local.api.delegation import A2AError


def test_index_rejects_expired_grant_and_repository_mismatch():
    authorize = Mock(side_effect=A2AError('expired'))
    service = SimpleNamespace(authorized_interventions=authorize)
    request = SimpleNamespace(headers={'authorization': 'Bearer test', 'x-repository': 'other/repo'},
                              body=AsyncMock(return_value=b'opaque'))
    assert asyncio.run(_test_index(service, request)).status_code == 403
    authorize.side_effect = None
    authorize.return_value = SimpleNamespace(
        run=SimpleNamespace(metadata={'pr_requirements': {'repository': 'Org/Repo'}}),
        config={'git_checks': ['popot_adaptive']})
    assert asyncio.run(_test_index(service, request)).status_code == 403


def test_index_evicts_oldest_repository_but_refreshes_replaced_entries():
    run = SimpleNamespace(metadata={})
    grant = SimpleNamespace(run=run, config={'git_checks': ['popot_adaptive']})
    service = SimpleNamespace(authorized_interventions=Mock(return_value=grant), test_indexes={}, lock=Lock())

    def request(repo, data=b''):
        run.metadata['pr_requirements'] = {'repository': repo}
        call = SimpleNamespace(headers={'authorization': 'Bearer test', 'x-repository': repo.lower()},
                               body=AsyncMock(return_value=data))
        return asyncio.run(_test_index(service, call))

    for name in ('Org/A', 'Org/B', 'Org/C', 'Org/D', 'Org/A', 'Org/E'):
        assert request(name, name.encode()).status_code == 204
    assert request('org/b').body == b''
    assert request('org/a').body == b'Org/A'
    assert len(service.test_indexes) == 4
