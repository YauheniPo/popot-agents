"""One durable publication claim per authorized workflow and immutable operation."""
import hashlib
import json
import re
from collections import OrderedDict
from datetime import datetime, timezone
from threading import Lock

from popot_agents.progress import redact_text
from popot_agents.worker.verification import (
    published_pr_state,
    readiness_observation,
    verification_failed,
)

REVIEW = {'pull_request_review_write', 'add_comment_to_pending_review'}
BRANCH = {'push', 'create_pull_request', 'create_branch', 'create_or_update_file', 'merge'}


# Keep source out of the durable ledger, model context and dashboard.
_PATCHES: OrderedDict = OrderedDict()
_PATCH_LOCK = Lock()


def _patch_key(root, item):
    return root, item.get('requestedRun'), item['id'], item.get('base'), item.get('requester')


def pending_patch(root, item):
    with _PATCH_LOCK:
        return _PATCHES.get(_patch_key(root, item))


def _cache_patch(root, item, patch):
    key = _patch_key(root, item)
    with _PATCH_LOCK:
        _PATCHES.pop(key, None)
        if patch:
            _PATCHES[key] = patch
            if len(_PATCHES) > 8:
                _PATCHES.popitem(last=False)


def _confirmed_chain(records, actor, run_id, repo, base, head, approval_revision):
    """Follow confirmed pushes backwards. Ledger order is not chronological."""
    pushes = [item for item in records.values() if item.get('action') == 'push'
              and item.get('actor') == actor and item.get('claimedRun') == run_id
              and item.get('repo') == repo]
    if not pushes:
        return False
    pushes.sort(key=lambda item: item['updated'], reverse=True)
    branch = pushes[0]['target']
    for item in pushes:
        if item['state'] != 'confirmed' or item['target'] != branch or item['sha'] != head:
            return False
        head = item.get('base')
        if head == base:
            # The approval stop can report the remote base or the local commit awaiting push.
            return approval_revision in (base, item['sha'])
    return False


def _verified_repair(receipt, target, head):
    observations = receipt['observations']
    _, current, checks = published_pr_state(observations, target) or (None, None, None)
    if not current or current['revision'] != head or not checks or checks.get('status') != 'passed':
        return False
    scope = target['coverage_scope']
    coverage = (scope, target['minimum_coverage']) if scope != 'none' else None
    assessment = readiness_observation(observations, target, head, coverage, issues=target.get('issues'))
    return assessment and assessment['status'] == 'passed' and not verification_failed(receipt['outcome'])


def _repair_pause(pending, sid, head):
    previous = pending.get('previous_failure')
    if pending.get('session_id') != sid or not previous:
        return False
    outcome = pending.get('outcome') or {}
    if outcome.get('reason') == 'publication_approval_required':
        return True
    # A worker may pause for a follow-up push itself, before calling the journal.
    # The original approval must belong to this worker, and the candidate must
    # be exactly the commit it subsequently published and verified.
    return (outcome.get('status') == 'blocked' and outcome.get('reason') == 'agent_reported'
            and outcome.get('revision') == head and previous.get('session_id') == sid
            and (previous.get('outcome') or {}).get('reason') == 'publication_approval_required')


def reconcile_repair(store, run, checkpoint, receipt, assignment):
    """Advance only an inferred pre-approval head, never an explicit revision."""
    sid = receipt['sessionId']
    target = run.metadata.get('pr_requirements') or {}
    if (sid != run.metadata.get('publication_owner') or not target.get('repair')
            or receipt['role'] not in {'backend_engineer', 'frontend_engineer'}
            or assignment.get('revision') or assignment.get('pr_assessment')
            or not assignment.get('run_id') or assignment['run_id'] != run.metadata.get('run_id')
            or receipt['outcome'].get('status') != 'completed'):
        return
    head = receipt['outcome'].get('revision')
    for _, pending in checkpoint.get('failed_delegations', []):
        base = pending.get('target_revision')
        if not base or base == head or not _repair_pause(pending, sid, head):
            continue
        if not _verified_repair(receipt, target, head):
            return
        scope = run.metadata.get('publication_scope', run.metadata['run_id'])
        records = store.run_details(run.root_id, scope).get('publications', {})
        if _confirmed_chain(records, sid, assignment['run_id'], target['repository'], base, head,
                            pending['outcome'].get('revision')):
            pending['target_revision'] = head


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


def _continues_approved_push(records, op, base):
    """Only the last confirmed push can authorize the next push to this branch."""
    if op['action'] != 'push' or not base:
        return False
    confirmed = (item for item in records.values() if item['state'] == 'confirmed'
                 and all(item[field] == op[field] for field in ('action', 'repo', 'target')))
    latest = max(confirmed, key=lambda item: item['updated'], default=None)
    return latest is not None and latest['sha'] == base


def publication_request(store, grant, body):  # NOSONAR (S3776)
    """Claim before sending. A crash after claim leaves an uncertain effect, never a new permit."""
    if not isinstance(body, dict) or body.get('method') not in ('claim', 'confirm', 'observed', 'reject'):
        raise ValueError('invalid publication method')
    op = body.get('operation')
    _validate(grant, op)
    base = body.get('base')
    if base is not None and (op['action'] != 'push' or not isinstance(base, str)
                             or not re.fullmatch('(?:[a-f0-9]{40})?', base)):
        raise ValueError('invalid remote revision')
    meta = grant.run.metadata
    scope = meta.get('publication_scope') or meta.get('run_id')
    if not scope:
        raise ValueError('workflow required')
    key = hashlib.sha256(json.dumps(op, sort_keys=True).encode()).hexdigest()
    approval = '/approve ' + ' '.join(op[k] for k in ('action', 'repo', 'target', 'sha'))
    if op.get('digest'):
        approval += ' ' + op['digest']
    result = {'id': key}
    patch = body.get('patch')
    patch = redact_text(patch) if isinstance(patch, str) and len(patch.encode()) <= 513 * 1024 else None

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
        if body['method'] == 'reject':
            if (not item or item['state'] != 'unknown' or base is None or item.get('base') != base
                    or item.get('actor') != grant.session_id or item.get('claimedRun') != meta['run_id']):
                raise ValueError('rejection does not match the current push')
            item.update(state='pending_approval', updated=now)
        elif body['method'] == 'confirm':
            if not item or item['state'] not in {'unknown', 'confirmed'}:
                raise ValueError('publication not claimed')
            if item['state'] == 'unknown':
                item.update(state='confirmed', updated=now)
        elif not item:
            if len(records) >= 256:
                raise ValueError('publication limit reached')
            approved = (op['action'] in REVIEW or meta.get('authorization', [])[-1:] == [approval]
                        or _continues_approved_push(records, op, base))
            item = records[key] = {**op, 'id': key, 'updated': now,
                                   'state': 'approved' if approved else 'pending_approval'}
        elif item['state'] == 'approved' and op['action'] == 'push' and item.get('base') != base:
            # The user reviewed a different diff. Keep the operation key stable across base changes.
            item.update(state='pending_approval', updated=now)
        if base is not None and item['state'] in {'pending_approval', 'approved'}:
            item['base'] = base
        if item['state'] == 'pending_approval':
            item.update(requestedRun=meta['run_id'], requester=grant.session_id)
            if op['action'] == 'push':
                _cache_patch(grant.root_id, item, patch)
            preview = body.get('preview')
            if isinstance(preview, str) and preview:
                item['preview'] = redact_text(preview[:3000])
        if item['state'] == 'approved':
            item.update(state='unknown', actor=grant.session_id, claimedRun=meta['run_id'], updated=now)
            result['state'] = 'execute'
        else:
            result['state'] = item['state']

    store.run_details(grant.root_id, scope, change)
    return result


def approve_publication(store, root, run_id, key, *, base=None):
    """Approval uses the private local socket. Workers cannot call this path."""
    config = (store.get(root) or {}).get('roleConfig') or {}
    meta = config.get('_workflow') or {}
    if meta.get('run_id') != run_id or meta.get('state') not in {'blocked', 'failed'}:
        return False

    def change(details):
        item = details.get('publications', {}).get(key)
        if not item or item['state'] != 'pending_approval':
            raise ValueError('operation no longer pending')
        if base is not None and item.get('base') != base:
            raise ValueError('remote revision changed since preview')
        item.update(state='approved', updated=datetime.now(timezone.utc).isoformat())
        _cache_patch(root, item, None)

    try:
        store.run_details(root, meta.get('publication_scope', run_id), change)
    except ValueError:
        return False
    return True
