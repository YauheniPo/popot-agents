import os
from pathlib import Path
import runpy
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]


def test_invalid_profile_stops_config_check(tmp_path):
    from ax_local.preflight import check_config

    config = tmp_path / 'config'
    config.mkdir()
    (config / 'agents.json').write_text('{}')
    assert not check_config(tmp_path)


def test_fast_stops_on_lint_failure(tmp_path):
    ruff = tmp_path / 'ruff'
    ruff.write_text('#!/bin/sh\nexit 17\n')
    ruff.chmod(0o755)
    result = subprocess.run(['bash', 'scripts/check.sh', '--fast'], cwd=ROOT,
                            env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}"))
    assert result.returncode == 17


def test_mcp_probe_requires_run_task_but_never_calls_it(monkeypatch):
    from ax_local import preflight

    responses = iter(['data: {"id":1,"result":{"tools":[]}}', 'unavailable', 'data: {broken',
                      '{"method":"ping"}\n{"id":1,"result":{"tools":[{"name":"run_task"}]}}'])

    def probe(*command):
        assert 'tools/list' in command[-1]
        assert 'tools/call' not in command[-1]
        return next(responses)

    monkeypatch.setattr(preflight, 'probe', probe)
    assert not preflight.check_mcp(8003)
    assert not preflight.check_mcp(8003)
    assert not preflight.check_mcp(8003)
    assert preflight.check_mcp(8003)


def test_runtime_allows_optional_services_to_be_down(monkeypatch, tmp_path, capsys):
    from ax_local import preflight

    def probe(*command):
        if command[0] == 'kubectl':
            return 'ok'
        if command[0] == 'curl':
            return 'event: message\ndata: {"id":1,"result":{"tools":[{"name":"run_task"}]}}'
        return 'healthy' if command[-1] in ('popot-ax-local-api-1', 'popot-ax-local-db-1') else ''

    monkeypatch.setattr(preflight, 'probe', probe)
    assert preflight.check_runtime(tmp_path)
    assert '[WARN] memory-cognee' in capsys.readouterr().out
    monkeypatch.setattr(preflight, 'probe', lambda *args: '')
    assert not preflight.check_runtime(tmp_path)


def test_full_requires_explicit_test_database():
    result = subprocess.run(['bash', 'scripts/check.sh', '--full'], cwd=ROOT, capture_output=True,
                            env=dict(os.environ, AGENT_TEST_POSTGRES='0'))
    assert result.returncode == 2
    assert b'PGHOST' in result.stderr


def test_config_checks_tool_schemas_without_docker(monkeypatch, capsys):
    from ax_local import preflight
    from popot_agents.tools import TOOL_SCHEMAS

    monkeypatch.setattr(preflight.sys, 'argv', ['preflight', '--config'])
    with pytest.raises(SystemExit) as result:
        runpy.run_path(preflight.__file__, run_name='__main__')
    assert result.value.code == 0
    monkeypatch.setitem(TOOL_SCHEMAS, 'invalid', {'function': {'parameters': {'type': 'bogus'}}})
    assert preflight.main() == 1
    assert '[FAIL] JSON Schema for invalid' in capsys.readouterr().out


def test_startup_checks_host_without_exposing_provider_values(tmp_path, monkeypatch, capsys):
    from ax_local import preflight
    from popot_agents.orchestrator.main import load_agents

    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/agents.json').write_bytes((ROOT / 'config/agents.json').read_bytes())
    for agent in load_agents(str(tmp_path / 'config/agents.json')).values():
        key = agent.environment.get('HARNESS_API_KEY_ENV')
        if key:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(preflight, 'probe', lambda *args: 'server' if args[0] == 'docker' else '')
    assert preflight.check_host(tmp_path)
    assert '[WARN] Provider key' in capsys.readouterr().out
    (tmp_path / '.env').write_text('# providers\nOPENROUTER_API_KEY=\nOLLAMA_API_KEY=private-value\n')
    assert preflight.check_host(tmp_path)
    output = capsys.readouterr().out
    assert '[OK] Provider key' in output
    assert '[WARN] registry-1.docker.io' in output
    assert 'private-value' not in output
    monkeypatch.setattr(preflight, 'probe', lambda *args: '')
    assert not preflight.check_host(tmp_path)


def test_probe_returns_no_partial_output_on_failure():
    from ax_local.preflight import probe

    assert probe(sys.executable, '-c', 'print("ok")') == 'ok'
    assert probe(sys.executable, '-c', 'print("ok"); raise SystemExit(1)') == ''


def test_startup_requires_bootstrap_tools_only_before_install(monkeypatch, tmp_path):
    from ax_local import preflight

    monkeypatch.setattr(preflight, 'ROOT', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['preflight', '--startup'])
    assert preflight.main() == 1
    monkeypatch.setattr(preflight, 'check_config', lambda root: True)
    monkeypatch.setattr(preflight, 'check_host', lambda root: False)
    assert preflight.main() == 1
    monkeypatch.setattr(preflight, 'check_host', lambda root: True)
    monkeypatch.setattr(preflight.shutil, 'which', lambda name: name if name == 'kubectl' else None)
    assert preflight.main() == 1
    binary = tmp_path / 'ax_local/.local/ax04/bin/ax'
    binary.parent.mkdir(parents=True)
    binary.touch()
    assert preflight.main() == 0
    monkeypatch.setattr(sys, 'argv', ['preflight', '--runtime'])
    monkeypatch.setattr(preflight, 'check_runtime', lambda root: False)
    assert preflight.main() == 1
