"""Deployment must validate every GitHub role without invoking write tools."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest


def test_preflight_checks_all_configured_roles_and_restores_environment():
    from ax_local.worker.tool_preflight import check_github_roles
    root = Path(__file__).resolve().parents[1] / 'config/roles'
    seen = []
    def discover(servers, **kwargs):
        seen.append(servers['github'])
        assert 'GITHUB_PERSONAL_ACCESS_TOKEN' in json.loads(os.environ['HARNESS_TOOL_ENV_NAMES_JSON'])
        return {name:{} for name in servers['github']['tools']}
    with patch.dict(os.environ, {'HARNESS_TOOL_ENV_NAMES_JSON':'["original"]'}), \
         patch('ax_local.worker.tool_preflight.discover_tools', side_effect=discover):
        result = check_github_roles(root)
        assert os.environ['HARNESS_TOOL_ENV_NAMES_JSON'] == '["original"]'
    assert set(result) == {'backend_engineer','frontend_engineer','qa_engineer','code_reviewer','security_engineer'}
    assert len(seen) == 5
    assert all(count > 0 for count in result.values())


def test_preflight_aggregates_failures_without_exposing_tokens(tmp_path):
    from ax_local.worker.tool_preflight import check_github_roles
    server = {'url':'https://example.com/mcp','tools':['read'],'bearer_token_env':'GITHUB_PERSONAL_ACCESS_TOKEN'}
    for name in ('first','second'):
        (tmp_path/(name+'.json')).write_text(json.dumps({'env_names':['GITHUB_PERSONAL_ACCESS_TOKEN'],
                                                       'mcpServers':{'github':server}}))
    with patch.dict(os.environ, {'GITHUB_PERSONAL_ACCESS_TOKEN':'private-preflight-token'}), \
         patch('ax_local.worker.tool_preflight.discover_tools', side_effect=[
             RuntimeError('denied private-preflight-token'), {'read':{}}]) as call:
        with pytest.raises(RuntimeError,match='first') as caught:
            check_github_roles(tmp_path)
        assert call.call_count == 2
        assert 'private-preflight-token' not in str(caught.value)


def test_missing_role_directory_fails_preflight(tmp_path):
    from ax_local.worker.tool_preflight import check_github_roles
    with pytest.raises(RuntimeError,match='directory'):
        check_github_roles(tmp_path/'missing')
