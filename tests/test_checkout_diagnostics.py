"""Boundary cases for checkout diagnostics and pre-commit verification."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from popot_agents import runtime_config, tools
from popot_agents.worker import git_checks
from popot_agents.worker.tool_calls import ToolBatch, ToolCall


def test_git_profile_requires_a_stage_and_excludes_unknown_fields():
    with pytest.raises(ValueError, match='Invalid git_checks profile'):
        runtime_config._validate_git_check('broken', {'files': ['marker']})


def test_checkout_probe_skips_disabled_checks_and_tolerates_unavailable_tools():
    session = SimpleNamespace(allowed=set(), tool_seconds=lambda: 4)
    command = ['npm', 'ls']
    assert git_checks._probe(session, 'repo', command) == {'status': 'skipped'}
    session.allowed.add('run_checks')
    with patch.object(tools, 'execute_tool', side_effect=tools.ToolExecutionError('offline')):
        assert git_checks._probe(session, 'repo', command) == {'status': 'unavailable'}


def test_missing_package_manifest_skips_npm_install():
    directory = tools.WORKSPACE_ROOT / 'repo'
    directory.mkdir()
    (directory / 'package-lock.json').touch()
    assert list(git_checks._npm_setup(directory, {'npm_ci': ['.']})) == []


def test_checkout_uses_explicit_directory_without_git_operation():
    directory = tools.WORKSPACE_ROOT / 'repo'
    directory.mkdir()
    with patch.object(tools, '_run_command', return_value=f'exit_code=0\n{directory}'):
        assert git_checks._checkout({'directory': 'repo'}, [], ['git', 'status']) == directory.resolve()


def test_clone_without_matching_checks_preserves_raw_output():
    directory = tools.WORKSPACE_ROOT / 'repo'
    directory.mkdir()
    checks = git_checks.GitChecks({'git_checks': ['go'], 'project_diagnostics': False})
    session = SimpleNamespace(git_checks=checks, allowed={'git_clone'}, checkout=None, child_recovery_errors=set(),
                              tool_seconds=lambda: 4, repository_context='previous')
    batch = ToolBatch(session, 1, None, None, [])
    clone = ToolCall(name='git_clone', arguments={'directory': 'repo'})
    with patch.object(tools, 'execute_tool', return_value='cloned'):
        assert batch.call_local(clone) == 'cloned'
    assert session.repository_context == ''
    (directory / 'package.json').write_text('{}')
    checks.diagnostics = True
    env = checks.inspect_checkout(session, 'repo')['environment']
    assert env['node_modules'] is False
    assert 'npm_ls' not in env


def test_unobserved_check_does_not_create_a_reusable_receipt():
    session = SimpleNamespace(allowed={'run_checks'}, tool_seconds=lambda: 4,
                              check_cache={}, record_receipt=Mock())
    checks = git_checks.GitChecks({'git_checks': ['go']})
    with patch.object(tools, 'execute_tool', return_value='{"exit_code":0}'), \
            patch.object(git_checks, 'observe_tool_result', return_value=None):
        checks._run(session, 'call', 'go', 'before_commit', {'directory': 'repo', 'command': ['go', 'test']})
    session.record_receipt.assert_not_called()
