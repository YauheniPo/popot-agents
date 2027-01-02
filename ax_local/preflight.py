"""Read-only checks before AX startup and on a running local stack."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def report(name: str, ok: bool, *, optional: bool = False) -> bool:
    status = 'WARN' if optional else 'FAIL'
    if ok:
        status = 'OK'
    print(f'[{status}] {name}', flush=True)
    return ok or optional


def check_config(root: Path) -> bool:
    try:
        from ax_local.cluster.build_versions import BUILD_VERSIONS
        from ax_local.config import AX_CONFIG
        from popot_agents.orchestrator.main import load_agents, load_roles
        from popot_agents.runtime_config import RUNTIME

        agents = load_agents(str(root / 'config/agents.json'))
        roles = load_roles(root / 'config/roles', agents)
        default = RUNTIME['mcp']['default_role']
        return report(f"AX {BUILD_VERSIONS['AX_VERSION']} / {AX_CONFIG['context']}, "
                      f"{len(roles)} roles, MCP default role configured", default in roles)
    except (OSError, ValueError, KeyError, TypeError, ImportError) as exc:
        # Configuration errors can contain environment values.
        return report(f'AX configuration ({type(exc).__name__})', False)


def check_schemas() -> bool:
    from jsonschema import Draft202012Validator, SchemaError
    from popot_agents.tools import TOOL_SCHEMAS
    from popot_agents.worker.final_result import RESULT_SCHEMA

    schemas = {key: value['function']['parameters'] for key, value in TOOL_SCHEMAS.items()}
    schemas['agent_outcome'] = RESULT_SCHEMA
    for name, schema in schemas.items():
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError:
            return report(f'JSON Schema for {name}', False)
    return report(f'{len(schemas)} JSON schemas', True)


def probe(*command: str) -> str:
    try:
        return subprocess.check_output(command, timeout=6, stderr=subprocess.DEVNULL, text=True).strip()
    except (OSError, subprocess.SubprocessError):
        return ''


def check_host(root: Path) -> bool:
    from popot_agents.orchestrator.main import load_agents

    free = shutil.disk_usage(root).free / 1024**3
    report(f'{free:.1f} GiB free on project volume', free >= 5, optional=True)
    report('registry-1.docker.io host DNS', bool(probe(
        sys.executable, '-c', "import socket; print(bool(socket.getaddrinfo('registry-1.docker.io', 443)))")),
        optional=True)
    agents = load_agents(str(root / 'config/agents.json'))
    keys = {agent.environment.get('HARNESS_API_KEY_ENV') for agent in agents.values()} - {None}
    env_file = root / '.env'
    present = {key for key, value in os.environ.items() if value.strip()}
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            key, _, value = line.partition('=')
            if value.strip() not in ('', '""', "''") and not value.lstrip().startswith('#'):
                present.add(key.strip().removeprefix('export '))
    report('Provider key configured (presence only)', bool(keys & present), optional=True)
    return report('Docker daemon', bool(probe('docker', 'info', '--format', '{{.ServerVersion}}')))


def check_mcp(port: int) -> bool:
    data = probe('curl', '--disable', '--noproxy', '*', '--fail', '--silent', '--max-time', '5',
                 f'http://127.0.0.1:{port}/mcp', '-H', 'Content-Type: application/json',
                 '-H', 'Accept: application/json, text/event-stream', '-H', 'MCP-Protocol-Version: 2025-11-25',
                 '--data-binary', '{"jsonrpc":"2.0","id":1,"method":"tools/list"}')
    # MCP returns either JSON or a stream containing JSON-RPC messages.
    for line in data.splitlines():
        if line.startswith('data:'):
            line = line[5:].strip()
        if not line.startswith('{'):
            continue
        try:
            response = json.loads(line)
            if response.get('id') == 1:
                return any(tool.get('name') == 'run_task' for tool in response['result']['tools'])
        except (ValueError, KeyError, TypeError, AttributeError):
            return False
    return False


def check_runtime(root: Path) -> bool:
    from ax_local.config import AX_CONFIG

    kubeconfig = root / 'ax_local/.local/ax04/kubeconfig'
    ready = probe('kubectl', '--kubeconfig', str(kubeconfig), '--context', AX_CONFIG['context'],
                  'get', '--raw=/readyz')
    ok = report('Kubernetes API ready', ready == 'ok')
    port = os.environ.get('AX_MCP_PUBLISH_PORT', '8003')
    ok &= report('MCP tools/list includes run_task', port.isdecimal() and check_mcp(int(port)))
    for name, optional in [('ax-local-api', False), ('ax-local-db', False),
                           ('memory-cognee', True), ('ax-local-omniroute', True)]:
        state = probe('docker', 'inspect', '--format',
                      '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}',
                      f'popot-{name}-1')
        ok &= report(name, state == 'healthy',
                     optional=optional)
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ('config', 'startup', 'runtime'):
        mode.add_argument('--' + name, action='store_true')
    args = parser.parse_args()
    if not check_config(ROOT):
        return 1
    if args.config:
        return int(not check_schemas())
    if not check_host(ROOT):
        return 1
    if args.runtime:
        return int(not check_runtime(ROOT))
    required = ['kubectl']
    local = ROOT / 'ax_local/.local/ax04'
    if not (local / 'bin/ax').is_file():
        required.extend(['go', 'git'])
    return int(not all(report(program, bool(shutil.which(program))) for program in required))


if __name__ == '__main__':
    sys.exit(main())
