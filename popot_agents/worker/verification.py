"""Bind reported repository verification to an observed immutable revision."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from itertools import chain
from typing import TYPE_CHECKING, TypeGuard

from popot_agents.work_evidence import reusable_checks

if TYPE_CHECKING:
    from .contracts import AgentOutcome, DelegationResult, VerificationEvidence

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


def pull_request_candidates(messages, *, https_only=False):
    """Keep distinct references in the order supplied by the caller."""
    targets = {}
    pattern = _HTTPS_PULL_REQUEST if https_only else _PULL_REQUEST
    roles = {'user', 'assigning_agent', 'clarification'}
    for message in messages or ():
        if not isinstance(message, dict) or message.get('role') not in roles:
            continue
        content = message.get('content')
        if isinstance(content, str):
            for owner, repo, number in pattern.findall(content):
                repository = owner.lower() + '/' + repo.lower()
                targets[repository, int(number)] = {'repository': repository, 'pullRequest': int(number)}
    return list(targets.values())


def requested_pull_request(messages, *, https_only=False, selected=None):
    """A model selection can disambiguate a supplied target, never create one."""
    targets = pull_request_candidates(messages, https_only=https_only)
    if not targets:
        return None
    if len(targets) != 1:
        return next((t for t in targets if selected and t.items() <= selected.items()), AMBIGUOUS)
    return targets[0]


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
                and (r.get('tool') == 'bash' and r.get('exitCode') == 0
                     or r.get('tool') == 'mcp__github__create_pull_request' and matches(r))
                and r.get('status') == 'observed'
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


def requires_implementation_checks(child: DelegationResult) -> bool:
    # A missing marker on an older report cannot prove read-only execution.
    return (child.get('stage') not in ('pr_readiness', 'consultation')
            and child.get('role') in {'backend_engineer', 'frontend_engineer'}
            and (child.get('outcome') or {}).get('implementation_possible') is not False)


def acceptance_revision(children, receipts, target=None):
    children = list(children)
    implementations: list[DelegationResult] = [c for c in children if requires_implementation_checks(c)]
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
    """Only a recheck of the same assignment on the same revision supersedes a verdict."""
    latest = {}
    for index, child in enumerate(sorted(children, key=lambda c: _moment(c.get('reportedAt')) or _EPOCH)):
        revision = (child.get('outcome') or {}).get('revision')
        if child.get('stage') != 'pr_readiness' and child.get('role') and (target is None or revision == target):
            key = child.get('work_key')
            identity = ('work', key) if isinstance(key, str) and key else ('session', child.get('sessionId') or index)
            latest[child['role'], revision if isinstance(revision, str) else None, identity] = child
    return list(latest.values())


def verified_roles(children, target, *, require_findings=False):
    checks = latest_verification(children, target)
    rejected = {c['role'] for c in checks if verification_failed(c.get('outcome', {}))}
    return {c['role'] for c in checks if c['role'] not in rejected
            and c.get('outcome', {}).get('status') == 'completed' and c['outcome'].get('evidence')
            and (not require_findings or c['role'] not in {'code_reviewer', 'qa_engineer'}
                 or 'findings' in c['outcome'])}


def _verified_checks(receipts, target, run_id):
    """Match the latest actual result of each suite on this run and revision."""
    current = [r for r in receipts if r.get('kind') == 'checks' and r.get('tool') == 'run_checks'
               and r.get('runId') == run_id and r.get('revision') == target and r.get('suiteKey')]
    latest = {r['suiteKey']: r for r in sorted(current, key=lambda r: _moment(r.get('observedAt')) or _EPOCH)}
    return bool(latest) and len(reusable_checks(latest.values(), target)) == len(latest)


def implementation_verification_gap(children, target, run_id, verdict, receipts):
    """Honor the agent's verification assignments, including those made before a head change."""
    assigned = {c['role'] for c in children if c.get('role') in {'code_reviewer', 'qa_engineer'}
                or (not requires_implementation_checks(c) and c.get('role')
                    and c.get('outcome', {}).get('verification_status'))}
    if assigned:
        missing = assigned - verified_roles(children, target, require_findings=bool(run_id))
        if missing:
            return 'Obtain current revision evidence for the assigned checks from ' + ', '.join(sorted(missing))
    elif verdict != 'passed' or not _verified_checks(receipts, target, run_id):
        return ('Verify the implementation on the current revision. Supply a specialist assessment '
                'or confirm passing run_checks evidence with verification_status=passed.')
    return None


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
    if target.get('require_gitguardian') and latest.get('gitGuardianState') not in {'passed', 'failed', 'unknown'}:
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
