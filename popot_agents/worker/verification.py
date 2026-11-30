"""Bind reported repository verification to an observed immutable revision."""
import re
from datetime import datetime, timezone
from itertools import chain

_PULL_REQUEST = re.compile(r'github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)',
                          re.IGNORECASE)
# Several requested pull requests: acceptance must not trust any pr_head receipt.
AMBIGUOUS = object()
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


class FindingsValidationError(ValueError):
    code = 'invalid_findings'

    def __init__(self, detail):
        self.detail = detail
        super().__init__(f'{self.code}: {detail}')


def validate_findings(findings):
    if not isinstance(findings, list):
        raise FindingsValidationError('findings must be a list')
    for index, finding in enumerate(findings):
        path = f'findings[{index}]'
        if not isinstance(finding, dict):
            raise FindingsValidationError(path + ' must be an object')
        if not isinstance(finding.get('description'), str) or not finding['description'].strip():
            raise FindingsValidationError(path + '.description must be a nonempty string')
        if finding.get('scope') not in ('in_scope', 'out_of_scope'):
            raise FindingsValidationError(path + '.scope must be in_scope or out_of_scope')
        if finding.get('status') not in ('open', 'resolved'):
            raise FindingsValidationError(path + '.status must be open or resolved')
        if finding['scope'] == 'out_of_scope' and (
                not isinstance(finding.get('rationale'), str) or not finding['rationale'].strip()):
            raise FindingsValidationError(path + '.rationale must be a nonempty string for out_of_scope')


def unresolved_findings(outcome):
    if not isinstance(outcome, dict):
        return []
    findings = outcome.get('findings', [])
    return [finding for finding in findings if isinstance(finding, dict)
            and finding.get('scope') == 'in_scope' and finding.get('status') == 'open'] \
        if isinstance(findings, list) else []


def verification_failed(outcome):
    if not isinstance(outcome, dict):
        return True
    try:
        validate_findings(outcome.get('findings', []))
    except ValueError:
        return True
    return outcome.get('verification_status') == 'failed' or bool(unresolved_findings(outcome))


def _moment(value):
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _fresh(receipt, reported):
    observed = _moment(receipt.get('observedAt'))
    if observed is None:
        return False
    return reported is None or observed > reported


def requested_pull_request(messages):
    """Find the PR identified by the user or the delegated assignment."""
    targets = set()
    for message in messages or ():
        if not isinstance(message, dict) or message.get('role') not in {'user', 'assigning_agent'}:
            continue
        content = message.get('content')
        if isinstance(content, str):
            targets.update((owner.lower(), repo.lower(), int(number))
                           for owner, repo, number in _PULL_REQUEST.findall(content))
    if not targets:
        return None
    if len(targets) != 1:
        return AMBIGUOUS
    owner, repo, number = targets.pop()
    return {'repository': f'{owner}/{repo}', 'pullRequest': number}


def observed_revision(report, receipts, target=None):
    observed = [r['revision'] for r in receipts if re.fullmatch(r'[a-f0-9]{40}', r.get('revision',''))
                and r.get('status') not in {'failed','unknown'}]
    requested = (report or {}).get('revision') or target
    if requested:
        return requested if requested in observed else None
    return observed[-1] if observed else None


def acceptance_revision(children, receipts, target=None):
    children = list(children)
    implementations = [c for c in children if c.get('role') in {'backend_engineer','frontend_engineer'}]
    # Reversing keeps the last report when timestamps tie, as the stable sort did.
    latest = max(reversed(implementations), key=lambda c:c.get('reportedAt',''), default={})
    revision = latest.get('outcome',{}).get('revision')
    reported = _moment(latest.get('reportedAt'))
    if target is AMBIGUOUS:
        return revision
    # The server forwards actual child tool observations with session attribution;
    # a child's prose or declared revision alone cannot establish a PR head.
    child_receipts = (r for child in children
                      if (child.get('outcome') or {}).get('status') == 'completed'
                      for r in child.get('observations', [])
                      if child.get('sessionId') and r.get('sourceSessionId') == child['sessionId'])
    fresh = (r for r in chain(receipts, child_receipts)
             if re.fullmatch(r'[a-f0-9]{40}', r.get('revision', '')) and r.get('revisionSource') == 'pr_head'
             and r.get('status') not in {'failed','unknown'}
             and _fresh(r, reported)
             and (target is None or (str(r.get('repository','')).lower() == target['repository']
                                     and r.get('pullRequest') == target['pullRequest'])))
    newest = max(fresh, key=lambda r: _moment(r.get('observedAt')) or _EPOCH, default=None)
    return newest['revision'] if newest else revision


def latest_verification(children, target):
    """A later verdict supersedes earlier verification of the same revision."""
    latest = {}
    for child in sorted(children, key=lambda c: _moment(c.get('reportedAt')) or _EPOCH):
        if child.get('role') and (
                target is None or child.get('outcome', {}).get('revision') == target):
            latest[child['role']] = child
    return list(latest.values())


def verified_roles(children, target, *, require_findings=False):
    return {c.get('role') for c in latest_verification(children, target)
        if c.get('outcome',{}).get('status') == 'completed' and c.get('outcome',{}).get('evidence')
        and not verification_failed(c.get('outcome', {}))
        and (not require_findings or c.get('role') not in {'code_reviewer', 'qa_engineer'}
             or 'findings' in c.get('outcome', {}))}
