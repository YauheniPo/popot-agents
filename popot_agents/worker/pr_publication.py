"""Reconcile an authorized GitHub PR creation using the same base and head."""
import json

from .mcp_client import MCPToolError, MCPTransportError


def create_or_find(arguments, call):
    owner, repo, base, head = (arguments.get(k) for k in ('owner', 'repo', 'base', 'head'))
    if not all(isinstance(value, str) and value for value in (owner, repo, base, head)):
        raise MCPToolError('PR publication requires owner, repo, base and head')
    query = {'owner': owner, 'repo': repo, 'base': base, 'state': 'open',
             'head': head if ':' in head else f'{owner}:{head}', 'perPage': 2}

    def find():
        try:
            rows = json.loads(call('list_pull_requests', query))
        except (ValueError, TypeError) as exc:
            raise MCPToolError('Could not verify existing PRs for this base and head') from exc
        if rows == []:
            return None
        if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict):
            number = rows[0].get('number')
            if type(number) is int and number > 0:
                return json.dumps({'number': number, 'html_url': f'https://github.com/{owner}/{repo}/pull/{number}',
                                   'reused': True})
        raise MCPToolError('Ambiguous PR lookup for this base and head')

    existing = find()
    if existing:
        return existing
    try:
        return call('create_pull_request', arguments)
    except MCPToolError as error:
        if not isinstance(error, MCPTransportError) and 'pull request already exists' not in str(error).lower():
            raise
        try:
            existing = find()
        except MCPToolError as lookup_error:
            raise error from lookup_error
        if existing:
            return existing
        raise
