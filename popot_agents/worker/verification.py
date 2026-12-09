"""Bind reported repository verification to an observed immutable revision."""
import re
from datetime import datetime, timezone
from itertools import chain

_PULL_REQUEST = re.compile(r'github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)',
                          re.IGNORECASE)
_HTTPS_PULL_REQUEST = re.compile(r'(?<![\w./:@-])https://(?:www\.)?' + _PULL_REQUEST.pattern + r'(?![\w-])',
                                 re.IGNORECASE)
# Several requested pull requests: acceptance must not trust any pr_head receipt.
COMMIT_SHA = re.compile(r'[a-f0-9]{40}')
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


def requested_pull_request(messages, *, https_only=False):
    """Find the PR identified by the user or the delegated assignment."""
    targets = set()
    pattern = _HTTPS_PULL_REQUEST if https_only else _PULL_REQUEST
    for message in messages or ():
        if not isinstance(message, dict) or message.get('role') not in {'user', 'assigning_agent'}:
            continue
        content = message.get('content')
        if isinstance(content, str):
            targets.update((owner.lower(), repo.lower(), int(number))
                           for owner, repo, number in pattern.findall(content))
    if not targets:
        return None
    if len(targets) != 1:
        return AMBIGUOUS
    owner, repo, number = targets.pop()
    return {'repository': f'{owner}/{repo}', 'pullRequest': number}


def pr_read_repository_after_not_found(arguments, messages):
    """Find the repository named by a single PR link after a close misspelling."""
    target = requested_pull_request(messages, https_only=True)
    if not isinstance(target, dict):
        return None
    owner, repo = arguments.get('owner'), arguments.get('repo')
    number = arguments.get('pullNumber')
    expected_owner, expected_repo = target['repository'].split('/')
    if (not isinstance(owner, str) or owner.lower() != expected_owner or expected_owner in {'.', '..'}
            or type(number) is not int or number <= 0 or number != target['pullRequest']
            or not isinstance(repo, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', repo)
            or expected_repo in {'.', '..'}
            or len(repo) != len(expected_repo)):
        return None
    differences = [(actual, expected) for actual, expected in zip(repo.lower(), expected_repo)
                   if actual != expected]
    if len(differences) == 1 or len(differences) == 2 and differences[0] == differences[1][::-1]:
        return expected_repo
    return None


def observed_revision(report, receipts, target=None):
    observed = [r['revision'] for r in receipts if COMMIT_SHA.fullmatch(r.get('revision',''))
                and r.get('status') not in {'failed','unknown'}]
    requested = (report or {}).get('revision') or target
    if requested:
        return requested if requested in observed else None
    return observed[-1] if observed else None


def published_pr_state(receipts, target):
    """Latest push, subsequent PR head, and check runs observed for that head."""
    if not isinstance(target, dict):
        return None
    def matches(r):
        return r.get('repository', '').lower() == target['repository'] and r.get('pullRequest') == target['pullRequest']

    # An unscoped push from an older checkpoint can invalidate a cached head,
    # but only a read of the requested PR can establish the new revision.
    push = max((r for r in receipts if r.get('kind') == 'publication' and r.get('source') == 'tool_result'
                and r.get('tool') == 'bash' and r.get('exitCode') == 0 and r.get('status') == 'observed'
                and (not r.get('repository') or matches(r)) and _moment(r.get('observedAt'))),
               key=lambda r: _moment(r['observedAt']), default=None)
    if not push:
        return None
    later = sorted((r for r in receipts if matches(r) and _fresh(r, _moment(push['observedAt']))),
                   key=lambda r: _moment(r['observedAt']))
    head, checks = _match_pr_checks(later)
    return push, head, checks


def _observed_pr_head(receipt, sha):
    return (receipt.get('revisionSource') == 'pr_head' and receipt.get('status') == 'observed'
            and COMMIT_SHA.fullmatch(sha or ''))


def _match_pr_checks(receipts):
    head = unpinned_checks = None
    checks_by_sha = {}
    for r in receipts:
        sha = r.get('revision')
        if _observed_pr_head(r, sha):
            # Minimal GitHub MCP check runs omit head_sha. Two reads of the
            # same PR head bracket the query, including when a specialist did it.
            if unpinned_checks and head and head['revision'] == sha:
                checks_by_sha[sha] = {**unpinned_checks, 'revision': sha}
            head, unpinned_checks = r, None
        elif r.get('revisionSource') == 'pr_checks' and r.get('kind') == 'ci':
            if sha:
                checks_by_sha[sha] = r
                unpinned_checks = None
            else:
                unpinned_checks = r
    checks = checks_by_sha.get(head['revision']) if head and not unpinned_checks else None
    return head, checks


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
    receipts = list(chain(receipts, child_receipts))
    publication = published_pr_state(receipts, target)
    if publication:
        push, head, _ = publication
        if head and (not revision or revision == head['revision'] or _fresh(head, reported)):
            return head['revision']
        return revision if not _fresh(push, reported) else None
    fresh = (r for r in receipts
             if COMMIT_SHA.fullmatch(r.get('revision', '')) and r.get('revisionSource') == 'pr_head'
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
