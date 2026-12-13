"""One durable publication claim per authorized workflow and immutable operation."""
import hashlib
import json
import re
from datetime import datetime, timezone

REVIEW = {'pull_request_review_write', 'add_comment_to_pending_review'}
BRANCH = {'push', 'create_pull_request', 'create_branch', 'create_or_update_file', 'merge'}


def _validate(grant, op):
    if not isinstance(op, dict) or set(op) - {'repo', 'action', 'target', 'sha', 'digest'}:
        raise ValueError('invalid publication descriptor')
    if not all(isinstance(value, str) for value in op.values()):
        raise ValueError('invalid publication fields')
    action = op.get('action')
    if action not in BRANCH | REVIEW or not (
            re.fullmatch(r'[a-z0-9_.-]+/[a-z0-9_.-]+', op.get('repo', '')) and len(op['repo']) <= 200
            and re.fullmatch(r'[a-zA-Z0-9_.:/@+-]{1,250}', op.get('target', ''))
            and re.fullmatch('[a-f0-9]{40}', op.get('sha', ''))):
        raise ValueError('invalid publication identity')
    if action in REVIEW | {'create_or_update_file'}:
        if not re.fullmatch('[a-f0-9]{64}', op.get('digest', '')):
            raise ValueError('missing change digest')
    elif 'digest' in op:
        raise ValueError('unexpected change digest')
    if action in {'push', 'merge'}:
        permitted = 'bash' in grant.config.get('tools', [])
    else:
        permitted = action in grant.config.get('mcpServers', {}).get('github', {}).get('tools', [])
    if not permitted or (action in BRANCH and grant.run.metadata.get('publication_owner') != grant.session_id):
        raise ValueError('publication outside worker scope')


def publication_request(store, grant, body):
    """Claim before sending. A crash after claim leaves an uncertain effect, never a new permit."""
    if not isinstance(body, dict) or body.get('method') not in ('claim', 'confirm', 'observed'):
        raise ValueError('invalid publication method')
    op = body.get('operation')
    _validate(grant, op)
    meta = grant.run.metadata
    scope = meta.get('publication_scope') or meta.get('run_id')
    if not scope:
        raise ValueError('workflow required')
    key = hashlib.sha256(json.dumps(op, sort_keys=True).encode()).hexdigest()
    approval = '/approve ' + ' '.join(op[k] for k in ('action', 'repo', 'target', 'sha'))
    if op.get('digest'):
        approval += ' ' + op['digest']
    result = {'id': key}

    def change(details):
        records = details.setdefault('publications', {})
        item = records.get(key)
        now = datetime.now(timezone.utc).isoformat()
        if body['method'] == 'observed':
            if op['action'] != 'create_pull_request':
                raise ValueError('only PR lookups can reconcile an existing publication')
            if item:
                item.update(state='confirmed', updated=now)
            result['state'] = 'confirmed'
            return
        if body['method'] == 'confirm':
            if not item or item['state'] not in {'unknown', 'confirmed'}:
                raise ValueError('publication not claimed')
            item.update(state='confirmed', updated=now)
        elif not item:
            if len(records) >= 256:
                raise ValueError('publication limit reached')
            approved = op['action'] in REVIEW or meta.get('authorization', [])[-1:] == [approval]
            item = records[key] = {**op, 'id': key, 'updated': now,
                                   'state': 'approved' if approved else 'pending_approval'}
        if item['state'] == 'approved':
            item.update(state='unknown', actor=grant.session_id, updated=now)
            result['state'] = 'execute'
        else:
            result['state'] = item['state']

    store.run_details(grant.root_id, scope, change)
    return result


def approve_publication(store, root, run_id, key):
    """Only the authenticated dashboard handles approval. Workers cannot call this path."""
    config = (store.get(root) or {}).get('roleConfig') or {}
    meta = config.get('_workflow') or {}
    if meta.get('run_id') != run_id or meta.get('state') not in {'blocked', 'failed'}:
        return False

    def change(details):
        item = details.get('publications', {}).get(key)
        if not item or item['state'] != 'pending_approval':
            raise ValueError('operation no longer pending')
        item.update(state='approved', updated=datetime.now(timezone.utc).isoformat())

    try:
        store.run_details(root, meta.get('publication_scope', run_id), change)
    except ValueError:
        return False
    return True
