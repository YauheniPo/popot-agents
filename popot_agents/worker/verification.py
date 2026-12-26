"""Bind reported repository verification to an observed immutable revision."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from itertools import chain
from typing import TYPE_CHECKING, TypeGuard

if TYPE_CHECKING:
    from .contracts import AgentOutcome, DelegationResult, VerificationEvidence

_PULL_REQUEST = re.compile(r'github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)',
                          re.IGNORECASE)
_HTTPS_PULL_REQUEST = re.compile(r'(?<![\w./:@-])https://(?:www\.)?' + _PULL_REQUEST.pattern + r'(?![\w-])',
                                 re.IGNORECASE)
_GITHUB_REPOSITORY_REFERENCE = re.compile(r'github\.com/([\w.-]+/[\w.-]+)', re.IGNORECASE)
_GITHUB_REPOSITORY_READS = {'get_commit', 'actions_list', 'list_branches', 'get_code_scanning_alert',
                            'list_code_scanning_alerts'}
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
    targets: set[tuple[str, str, int]] = set()
    pattern = _HTTPS_PULL_REQUEST if https_only else _PULL_REQUEST
    roles = {'user', 'assigning_agent', 'clarification'}
    for message in messages or ():
        if not isinstance(message, dict) or message.get('role') not in roles:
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


def _mentions_other_repository(messages, expected):
    for message in messages:
        if not isinstance(message, dict) or message.get('role') not in {'user', 'assigning_agent'}:
            continue
        content = message.get('content')
        if not isinstance(content, str):
            continue
        if _content_names_other_repository(content, expected):
            return True
    return False


def _content_names_other_repository(content, expected):
    """Report whether one message body links a different GitHub repository."""
    for match in _GITHUB_REPOSITORY_REFERENCE.finditer(content):
        reference = match[1].lower()
        if reference == expected:
            continue
        # A bare link can end a sentence. Preserve dots inside explicit URL paths.
        if (match.end() == len(content) or content[match.end()].isspace()) \
                and reference.rstrip('.') == expected:
            continue
        return True
    return False


def _scoped_repository_names(arguments, target):
    """Return the requested repository name and the expected one for a well-formed scoped read."""
    expected_owner, expected_repo = target['repository'].split('/')
    owner, repo = arguments.get('owner'), arguments.get('repo')
    if (not isinstance(owner, str) or owner.lower() != expected_owner or expected_owner in {'.', '..'}
            or not isinstance(repo, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', repo)
            or expected_repo in {'.', '..'}):
        return None, expected_repo
    return repo.lower(), expected_repo


def _has_observed_head(receipts, target):
    """Report whether this turn already observed the scoped pull request head."""
    return any(
        r.get('source') == 'tool_result' and r.get('tool') == 'mcp__github__pull_request_read'
        and _observed_pr_head(r, r.get('revision')) and r.get('repository') == target['repository']
        and r.get('pullRequest') == target['pullRequest'] for r in receipts)


def _matching_pull_number(arguments, expected):
    """Report whether the scoped read names a positive pull request number that matches."""
    number = arguments.get('pullNumber')
    return type(number) is int and number == expected and number > 0


def github_read_repository_correction(native_tool, arguments, messages, *, receipts=None):
    """Resolve a close typo in a scoped read. Before dispatch, require an observed PR head."""
    if native_tool != 'pull_request_read' and native_tool not in _GITHUB_REPOSITORY_READS:
        return None
    target = requested_pull_request(messages, https_only=True)
    if not isinstance(target, dict):
        return None
    repo, expected_repo = _scoped_repository_names(arguments, target)
    if repo is None or repo == expected_repo:
        return None
    if receipts is not None and not _has_observed_head(receipts, target):
        return None
    if native_tool == 'pull_request_read' and not _matching_pull_number(arguments, target['pullRequest']):
        return None
    if (native_tool != 'pull_request_read' or receipts is not None) \
            and _mentions_other_repository(messages, target['repository']):
        return None
    if _is_repository_typo(repo, expected_repo):
        return expected_repo
    return None




def _is_repository_typo(repo, expected_repo):
    """Report whether a scoped read names a close typo of the expected repository."""
    if len(repo) != len(expected_repo):
        shorter, longer = sorted((repo, expected_repo), key=len)
        extra = len(longer) - len(shorter)
        start = next((i for i, (a, b) in enumerate(zip(shorter, longer)) if a != b), len(shorter))
        prefix, repeated, suffix = longer[:start], longer[start:start + extra], longer[start + extra:]
        return prefix + suffix == shorter and (extra == 1 or extra == 2 and prefix.endswith(repeated))
    differences = [(actual, expected) for actual, expected in zip(repo, expected_repo)
                   if actual != expected]
    return len(differences) == 1 or len(differences) == 2 and differences[0] == differences[1][::-1]


def _is_revision(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and COMMIT_SHA.fullmatch(value) is not None


def observed_revision(report: AgentOutcome | None, receipts: list[VerificationEvidence],
                      target: str | None = None) -> str | None:
    observed = [sha for r in receipts if _is_revision(sha := r.get('revision'))
                and r.get('status') not in {'failed', 'unknown'}]
    requested = (report or {}).get('revision') or target
    if requested:
        return requested if requested in observed else None
    return observed[-1] if observed else None


def _current_pr_assessment(receipt):
    return (receipt.get('revisionSource') == 'pr_assessment' and receipt.get('source') == 'tool_result'
            and receipt.get('kind') == 'pr_readiness' and receipt.get('tool') == 'pr_readiness'
            and receipt.get('status') in {'passed', 'failed'})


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
            and _is_revision(sha))


def _record_pinned_check(checks_by_sha, receipt, sha):
    """Keep a passed check-run read for this head; any other status clears it."""
    if receipt['status'] == 'passed':
        checks_by_sha[sha] = receipt
    else:
        checks_by_sha.pop(sha, None)


def _record_unpinned_check(checks_by_sha, head, unpinned_checks, sha):
    """Attach an unpinned read when both reads bracket the same PR head."""
    if unpinned_checks and head and head['revision'] == sha:
        checks_by_sha[sha] = {**unpinned_checks, 'revision': sha}


def _selected_checks(checks_by_sha, head, unpinned_checks):
    """A check-run read only applies when it is pinned to the accepted head."""
    if not head or unpinned_checks:
        return None
    return checks_by_sha.get(head['revision'])


def _match_pr_checks(receipts):
    head = unpinned_checks = None
    checks_by_sha: dict[str, VerificationEvidence] = {}
    for r in receipts:
        sha = r.get('revision')
        if _current_pr_assessment(r) and _is_revision(sha):
            head, unpinned_checks = r, None
            _record_pinned_check(checks_by_sha, r, sha)
        elif _observed_pr_head(r, sha):
            # Minimal GitHub MCP check runs omit head_sha. Two reads of the
            # same PR head bracket the query, including when a specialist did it.
            _record_unpinned_check(checks_by_sha, head, unpinned_checks, sha)
            head, unpinned_checks = r, None
        elif r.get('revisionSource') == 'pr_checks' and r.get('kind') == 'ci':
            checks_by_sha.update({sha: r} if sha else {})
            unpinned_checks = None if sha else r
    return head, _selected_checks(checks_by_sha, head, unpinned_checks)


def _fresh_revision_receipt(receipt, reported, target):
    """True when this receipt can pin the accepted revision for the given target."""
    if not _is_revision(receipt.get('revision')) or not _fresh(receipt, reported):
        return False
    if not (_current_pr_assessment(receipt)
            or receipt.get('revisionSource') == 'pr_head' and receipt.get('status') not in {'failed', 'unknown'}):
        return False
    if target is None:
        return True
    return (str(receipt.get('repository', '')).lower() == target['repository']
            and receipt.get('pullRequest') == target['pullRequest'])


def acceptance_revision(children, receipts, target=None):
    children = list(children)
    implementations: list[DelegationResult] = [c for c in children if c.get('stage') != 'pr_readiness' and c.get('role') in {'backend_engineer','frontend_engineer'}]
    # Reversing keeps the last report when timestamps tie, as the stable sort did.
    latest: DelegationResult = max(reversed(implementations), key=lambda c: c.get('reportedAt', '')) if implementations else {}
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
    fresh = (r for r in receipts if _fresh_revision_receipt(r, reported, target))
    newest = max(fresh, key=lambda r: _moment(r.get('observedAt')) or _EPOCH, default=None)
    return newest['revision'] if newest else revision


def latest_verification(children, target):
    """A later verdict supersedes earlier verification of the same revision."""
    latest: dict[str, DelegationResult] = {}
    for child in sorted(children, key=lambda c: _moment(c.get('reportedAt')) or _EPOCH):
        if child.get('stage') != 'pr_readiness' and child.get('role') and (
                target is None or child.get('outcome', {}).get('revision') == target):
            latest[child['role']] = child
    return list(latest.values())


def verified_roles(children, target, *, require_findings=False):
    return {c.get('role') for c in latest_verification(children, target)
        if c.get('outcome',{}).get('status') == 'completed' and c.get('outcome',{}).get('evidence')
        and not verification_failed(c.get('outcome', {}))
        and (not require_findings or c.get('role') not in {'code_reviewer', 'qa_engineer'}
             or 'findings' in c.get('outcome', {}))}


def _readiness_receipts(receipts, target):
    return [r for r in receipts if r.get('kind') == 'pr_readiness' and r.get('source') == 'tool_result'
            and r.get('repository') == target['repository'] and r.get('pullRequest') == target['pullRequest']]


def _publication_supersedes(receipts, target, checked_at):
    return any(r.get('kind') == 'publication' and r.get('source') == 'tool_result'
               and (not r.get('repository') or (r.get('repository') == target['repository']
                                                and r.get('pullRequest') == target['pullRequest']))
               and _fresh(r, checked_at) for r in receipts)


def _checks_supersede(receipts, target, latest, checked_at):
    return any(r.get('revisionSource') == 'pr_checks' and r.get('source') == 'tool_result'
               and r.get('repository') == target['repository'] and r.get('pullRequest') == target['pullRequest']
               and (not r.get('revision') or r['revision'] == latest.get('revision'))
               and r.get('status') != 'passed' and _fresh(r, checked_at) for r in receipts)


def _requirement_matches(latest, requirement):
    return (latest.get('coverageScope') == requirement[0]
            and latest.get('minimumCoverage', -1) >= requirement[1])


def readiness_observation(receipts, target, head, requirement, *, issues=False):  # NOSONAR (S3776)
    if not isinstance(target, dict):
        return None
    scoped = _readiness_receipts(receipts, target)
    if not scoped:
        return None
    latest = max(scoped, key=lambda r: r.get('observedAt', ''))
    checked_at = _moment(latest.get('observedAt'))
    if not checked_at or _publication_supersedes(receipts, target, checked_at):
        return None
    if _checks_supersede(receipts, target, latest, checked_at):
        return None
    if head and latest.get('revision') != head:
        return None
    for r in receipts:
        if (r.get('source') == 'tool_result' and r.get('revisionSource') == 'pr_head'
                and r.get('repository') == target['repository'] and r.get('pullRequest') == target['pullRequest']
                and (_moment(r.get('observedAt')) or checked_at) >= checked_at
                and (r.get('revision') != latest.get('revision') or
                     r.get('baseRevision') and r['baseRevision'] != latest.get('baseRevision'))):
            return None
    if issues and latest.get('issuesChecked') is not True:
        return None
    if requirement and not _requirement_matches(latest, requirement):
        return None
    return latest


def reusable_assessment(session, revision):
    """Share recent evidence only for an explicitly pinned assignment in this run."""
    if not revision or not session.run_id or not session.requirements:
        return None
    receipts = [*session.tool_evidence, *session.child_results.observations()]
    item = session.scoped_assessment(receipts, revision)
    return recent_assessment(item, session.run_id, session.requirements)


def recent_assessment(item, run_id, requirements):
    if (not item or item.get('runId') != run_id or item.get('status') != 'passed'
            or item.get('revisionSource') != 'pr_assessment' or not item.get('baseRevision')
            or item.get('coverageScope') != requirements['coverage_scope']
            or item.get('minimumCoverage') != requirements['minimum_coverage']):
        return None
    age = (datetime.now(timezone.utc) - _moment(item['observedAt'])).total_seconds()
    if 0 <= age <= 60:
        return item
    return None
