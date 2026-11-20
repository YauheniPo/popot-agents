"""Validate GitHub MCP catalogs for every configured role before deployment."""

import json
import os
from pathlib import Path
import sys

from popot_agents.worker.mcp_client import discover_tools


def check_github_roles(directory):
    if not Path(directory).is_dir():
        raise RuntimeError('GitHub MCP role directory is missing: ' + str(directory))
    results, failures = {}, []
    previous = os.environ.get('HARNESS_TOOL_ENV_NAMES_JSON')
    try:
        for path in sorted(Path(directory).glob('*.json')):
            role = json.loads(path.read_text())
            server = role.get('mcpServers', {}).get('github')
            if server is None:
                continue
            os.environ['HARNESS_TOOL_ENV_NAMES_JSON'] = json.dumps(role.get('env_names', []))
            try:
                tools = discover_tools({'github':server})
                results[path.stem] = len(tools)
            except Exception as exc:
                detail = str(exc)
                for name in role.get('env_names', []):
                    value = os.environ.get(name)
                    if value:
                        detail = detail.replace(value, '<REDACTED>')
                failures.append(path.stem + ': ' + detail[:1500])
    finally:
        if previous is None:
            os.environ.pop('HARNESS_TOOL_ENV_NAMES_JSON', None)
        else:
            os.environ['HARNESS_TOOL_ENV_NAMES_JSON'] = previous
    if failures:
        raise RuntimeError('GitHub MCP preflight failed: ' + '; '.join(failures))
    return results


if __name__ == '__main__':
    try:
        print(json.dumps(check_github_roles(sys.argv[1] if len(sys.argv)>1 else '/app/config/roles')))
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
