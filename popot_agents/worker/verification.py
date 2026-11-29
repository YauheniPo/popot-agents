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
    """The single pull request linked by a user request, or None when that is ambiguous."""
    targets = set()
    for message in messages or ():
        if not isinstance(message, dict) or message.get('role') != 'user':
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


def merge_assessment(messages):
    return any(re.search(r'(?:(?:can|may|should) (?:I|we)|safe to|read(?:y|iness) (?:for|to)) merge|'
                         r'merge[- ]ready|prep(?:are)?\b.{0,35}\b(?:PR|pull request)\b.{0,20}for (?:review and )?merge|'
                         r'(?:готов|подготов|можно|можешь).{0,45}(?:merge|мерж|мердж|слияни)|'
                         r'(?:merge|мерж|мердж).{0,16}(?:нажимать|нажать)', m['content'], re.I)
               for m in messages or [] if m.get('role') in {'user', 'assigning_agent'}
               and isinstance(m.get('content'), str))


def _coverage_target(text):
    pattern = r'(?:покрыти[еяю]|coverage)[^\n%\d]{0,36}(\d{1,3}(?:[.,]\d+)?)\s*%'
    match = re.search(pattern, text, re.I) or re.search(r'(\d{1,3}(?:[.,]\d+)?)\s*%\s*(?:покрыти|coverage)', text, re.I)
    if match:
        percent = float(match[1].replace(',', '.'))
        if percent <= 100:
            patch = re.search(r'\bpatch\b|new code|changed (?:code|lines)|измен[её]нн|ново(?:го|м) код', text, re.I)
            return ('patch' if patch else 'project', percent)
    return None


def requested_coverage(messages):
    """An explicit numeric coverage target on a PR needs a scoped evidence receipt."""
    for msg in reversed(messages or []):
        text = msg.get('content') if msg.get('role') in {'user', 'assigning_agent'} else None
        if not isinstance(text, str):
            continue
        target = _coverage_target(text)
        if target:
            return target
    return None


def requires_issue_check(messages):
    pattern = r'(?:no|zero|0|без|ноль|не должно быть)\s+(?:(?:open|unresolved|открытых)\s+)?(?:issues?|замечани[йя])'
    return any(re.search(pattern, m['content'], re.I) for m in messages
               if m.get('role') in {'user', 'assigning_agent'} and isinstance(m.get('content'), str))


def readiness_observation(receipts, target, head, requirement, *, issues=False):
    if not isinstance(target, dict):
        return None
    scoped = [r for r in receipts if r.get('kind') == 'pr_readiness' and r.get('source') == 'tool_result'
              and r.get('repository') == target['repository'] and r.get('pullRequest') == target['pullRequest']]
    if not scoped:
        return None
    latest = max(scoped, key=lambda r: r.get('observedAt', ''))
    checked_at = _moment(latest.get('observedAt'))
    if not checked_at or any(r.get('kind') == 'publication' and r.get('source') == 'tool_result'
            and (not r.get('repository') or (r.get('repository') == target['repository']
                                             and r.get('pullRequest') == target['pullRequest']))
            and _fresh(r, checked_at) for r in receipts):
        return None
    if head and latest.get('revision') != head:
        return None
    if issues and latest.get('issuesChecked') is not True:
        return None
    if requirement and (latest.get('coverageScope') != requirement[0]
                        or latest.get('minimumCoverage', -1) < requirement[1]):
        return None
    return latest
