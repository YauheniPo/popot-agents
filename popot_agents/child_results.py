"""Reconcile child reports while preserving unrelated assignments and evidence."""

import hashlib
import json
import re
from copy import deepcopy
from itertools import chain

from popot_agents.artifacts import artifact_error_message, validate_artifacts
from popot_agents.progress import redact_text
from popot_agents.work_evidence import child_resolution, MAX_RECEIPTS


_UPSTREAM_RETRY_ERRORS = {
    'model endpoint returned HTTP 502', 'model endpoint returned HTTP 503', 'model endpoint returned HTTP 504',
    'model endpoint is unreachable', 'model connection reset before a complete response',
    'model response interrupted before a complete response', 'model request timed out',
}
_MODEL_TIMEOUT = re.compile(r'model request timed out \(round=\d+, socket timeout=\d+\.\d+s, '
                            r'elapsed=\d+\.\d+s, attempt=\d+/\d+\)')
_UPSTREAM_OUTAGE_REASONS = {
    'model_request_failed', 'artifact_export_failed', 'invalid_final_result',
    'workflow_no_progress', 'workflow_turn_limit',
}
_OUTAGE_COMPANION_ERRORS = {
    'Artifact export failed: ' + artifact_error_message('repository_dirty'),
    'model returned an invalid final result: invalid_json',
}
_TOOL_RECEIPT = re.compile(
    r'Tool receipt (\w+) \([^)\n]+\); outcome requires interpretation: (.*)'
    r' \[sha256=([a-f0-9]{64})\](?: Full output: \S+)?')


# Compatibility for same-name transfers made with ordinary filesystem tools.
# Infer a destination only when an instruction names one path and explicitly
# asks for an unchanged copy from a child. Native copies carry their own receipt.
_ARTIFACT_PATH = re.compile(r'(?<![\w/.-])(?:/workspace/)?artifacts/([a-zA-Z0-9][a-zA-Z0-9._-]{0,199})(?![\w./-])')
_COPY_ACTION = re.compile(
    r"\b(?P<negated>not |never |don't |не )?(?:save|copy|forward|preserve|сохран(?:и|ите|ить)|"
    r"скопир(?:уй|уйте|овать))\b", re.I)
_CHILD_SOURCE = re.compile(r'\b(?:child|returned|полученн\w*|дочерн\w*)\b', re.I)
_EXACT_COPY = re.compile(r'\b(?:exact|unchanged|byte[- ]for[- ]byte|verbatim|точн\w* копи\w*|без изменений|побайтно)\b', re.I)

# Recognize a literal single-line deliverable, not arbitrary prose or code.
# A child-only creation request is a parent obligation only for a requested copy.
_LITERAL_LINE = re.compile(
    r'(?:^|(?<=[.!?])[^\S\n]+)(?P<delegated>ask (?:it|the child) to )?'
    r'(?:create|write) (?:the file )?[`"]?(?:/workspace/)?artifacts/(?P<name>[A-Za-z0-9][A-Za-z0-9._-]{0,199})[`"]?'
    r'(?: in (?:your|the)(?: own)?(?: \(child\))? workspace)?'
    r' (?:with|containing) exactly (?:the text )?'
    r'(?:"(?P<quoted>[^"\\\r\n]+)"|`(?P<code>[^`\\\r\n]+)`|(?P<token>[\w.-]+))'
    r' followed by (?:a single|one|a) newline(?: character)?'
    r'(?=$|\.(?:\s|$)| \(\d+ bytes?\b|(?:,? (?:then|and) |, )verify\b)', re.I | re.M)


def _literal_lines(messages):
    lines = {}
    for message in messages:
        text = message.get('content')
        if message.get('role') not in {'user', 'assigning_agent'} or not isinstance(text, str):
            continue
        # A later instruction for the same path can replace the original literal.
        for clause in re.split(r'(?<=[.!?])\s+|[;\n]', text):
            for path in _superseded_paths(clause):
                lines.pop(path, None)
        for match in _LITERAL_LINE.finditer(text):
            value = match['quoted'] or match['code'] or match['token']
            lines[match['name']] = (value + '\n', bool(match['delegated']))
    return lines


def _superseded_paths(clause):
    """Yield artifact names that one replacement instruction retires."""
    if not re.match(r'(?:replace|rewrite|change|update|delete|remove)\b', clause, re.I):
        return ()
    return (path[1].removesuffix('.') for path in _ARTIFACT_PATH.finditer(clause))


def _exact_copy_request(clause):
    """Return the single artifact a clause asks to copy verbatim, if any."""
    action = _COPY_ACTION.search(clause)
    if (not action or action['negated'] or not _CHILD_SOURCE.search(clause)
            or not _EXACT_COPY.search(clause)):
        return None
    paths = {m[1] for m in _ARTIFACT_PATH.finditer(clause)}
    return paths.pop() if len(paths) == 1 else None


def _requested_copies(messages, exported_names):
    for message in messages:
        text = message.get('content')
        if message.get('role') not in {'user', 'assigning_agent'} or not isinstance(text, str):
            continue
        for clause in re.split(r'(?<=[.!?])\s+|[;\n]', text):
            path = _exact_copy_request(clause)
            if path is None:
                continue
            name = path if path in exported_names else path.removesuffix('.')
            if name in exported_names:
                yield name


def _outage_receipt(item):
    """Identify a successful tool observation that can justify another attempt."""
    if not isinstance(item, str):
        return None
    match = _TOOL_RECEIPT.fullmatch(item.strip())
    if not match:
        return None
    tool, preview, digest = match.groups()
    if tool in {'await_tasks', 'read_tool_output', 'read_child_artifact'}:
        return None
    if 'context_compacted' in preview or '.tool-results/' in preview or re.search(
            r'^exit_code=(?!0(?:\D|$))|"(?:isError|outcome_unknown|pending)"\s*:\s*true|^\{\s*"error"\s*:',
            preview):
        return None
    return f'{tool}:{digest}'


def _outage_receipts(outcome):
    """Compare tool output independently of invocation IDs and archived filenames."""
    evidence = outcome.get('evidence')
    if not isinstance(evidence, list):
        return set()
    return {receipt for item in evidence if (receipt := _outage_receipt(item)) is not None}


def _outage_errors(outcome):
    errors = outcome.get('errors')
    if not isinstance(errors, list) or not all(isinstance(item, str) for item in errors):
        return set()
    # A final request may lack time after an outage consumed the working turn.
    return {'model request timed out' if _MODEL_TIMEOUT.fullmatch(item) else item for item in errors
            if item != 'Insufficient model request budget'}


def model_outage_recovery(failure):
    """Identify a retained child whose provider outage interrupted local work."""
    if not failure.get('resumable') or failure.get('pending'):
        return False
    outcome = failure.get('outcome', {})
    if outcome.get('reason') not in _UPSTREAM_OUTAGE_REASONS:
        return False
    reported = _outage_errors(outcome)
    return bool(reported & _UPSTREAM_RETRY_ERRORS and reported <= _UPSTREAM_RETRY_ERRORS | _OUTAGE_COMPANION_ERRORS)


def _has_new_outage_receipts(failure, outcome, previous):
    baseline = failure.get('previous_recovery_receipts')
    if baseline is None:
        if not previous:
            return False
        baseline = _outage_receipts(previous)
    elif not isinstance(baseline, list) or not all(isinstance(item, str) for item in baseline):
        return False
    return bool(_outage_receipts(outcome).difference(baseline))


def child_recovery_allowed(failure, used, limit):
    if budget_recovery_allowed(failure, used, limit):
        return True
    if model_outage_recovery(failure):
        if used >= limit:
            return False
        if not used:
            return True
        outcome = failure['outcome']
        previous = failure.get('previous_failure', {}).get('outcome', {})
        reported = _outage_errors(outcome)
        # If the provider alone stopped both activations, requiring new tool
        # output would make the remaining attempt unreachable.
        if (used == 1 and previous.get('reason') in _UPSTREAM_OUTAGE_REASONS
                and reported == _outage_errors(previous) and reported <= _UPSTREAM_RETRY_ERRORS):
            return True
        return _has_new_outage_receipts(failure, outcome, previous)
    return False


def budget_recovery_allowed(failure, used, limit):
    """A repeated budget recovery needs new checks, not a rewritten summary."""
    if (not failure.get('resumable') or failure.get('outcome', {}).get('reason') != 'workflow_turn_limit'
            or used >= limit):
        return False
    if not used:
        return True
    def checks(outcome):
        if not isinstance(outcome, dict):
            return set()
        receipts = outcome.get('checks')
        if not isinstance(receipts, list):
            return set()
        return {(check.get('revision'), check['commandSha256'], check.get('summary'), check['exitCode'])
            for check in receipts if isinstance(check, dict)
            and check.get('kind') == 'checks' and check.get('source') == 'tool_result'
            and check.get('status') in ('passed', 'failed') and type(check.get('exitCode')) is int
            and isinstance(check.get('summary'), str)
            and (check.get('revision') is None or isinstance(check['revision'], str))
            and isinstance(check.get('commandSha256'), str)
            and re.fullmatch(r'[a-f0-9]{64}', check['commandSha256'])
            and isinstance(check.get('outputSha256'), str)
            and re.fullmatch(r'[a-f0-9]{64}', check['outputSha256'])}
    previous = failure.get('previous_failure', {}).get('outcome', {})
    return bool(checks(failure.get('outcome', {})) - checks(previous))


def completed_answer(output: str, role: str, *, session_id: str | None = None) -> str:
    """Validate the untrusted response envelope returned by delegate_task."""
    try:
        result = json.loads(output)
    except (TypeError, ValueError):
        raise RuntimeError(f'delegation to {role} returned invalid JSON') from None
    if not isinstance(result, dict):
        raise RuntimeError(f'delegation to {role} returned an invalid result')
    session = result.get('sessionId')
    suffix = f' (sessionId={session})' if isinstance(session, str) and re.fullmatch(r'[0-9a-f]{16}', session) else ''
    answer = result.get('answer')
    outcome = result.get('outcome')
    if (result.get('isError') or result.get('error') or result.get('state') != 'TASK_STATE_COMPLETED'
            or (session_id is not None and session != session_id)
            or (outcome is not None and (not isinstance(outcome, dict) or outcome.get('status') != 'completed'
                                        or outcome.get('errors') or outcome.get('remaining_work')))
            or result.get('role') != role or result.get('truncated')
            or not isinstance(answer, str) or not answer.strip() or not suffix):
        diagnostic = '; '.join(redact_text(result[key])[:500] for key in ('state', 'error')
                               if isinstance(result.get(key), str) and result[key])
        raise RuntimeError(f'delegation to {role} did not return a complete successful answer{suffix}; '
                           + (diagnostic + '; ' if diagnostic else '')
                           + 'inspect the child result before retrying external actions')
    return f'{role} · sessionId: {session}\n\n{answer.strip()}'


class ChildResults:
    """Own the failed/completed/resolved portion of a harness checkpoint.

    Callers may read the collections for routing and acceptance decisions;
    changes go through record_response or deliver_reports. Authorization,
    waiting and worker lifecycle remain the caller's responsibility.
    """

    def __init__(self, checkpoint=None):
        checkpoint = checkpoint or {}
        self.failed = {tuple(key): deepcopy(value)
                       for key, value in checkpoint.get('failed_delegations', [])}
        self.completed = deepcopy(checkpoint.get('completed_delegations', {}))
        self.resolved = deepcopy(checkpoint.get('resolved_delegations', []))
        self.copied_artifacts = dict(checkpoint.get('copied_child_artifacts', {}))

    def snapshot(self):
        return deepcopy({
            'failed_delegations': [[list(key), value] for key, value in self.failed.items()],
            'completed_delegations': self.completed,
            'resolved_delegations': self.resolved,
            **({'copied_child_artifacts': self.copied_artifacts} if self.copied_artifacts else {}),
        })

    def _reports(self):
        return chain(self.completed.items(),
                     ((value.get('session_id'), value) for value in self.failed.values()))

    def observations(self):
        """Read-backs survive unfinished work without accepting its outcome."""
        for session_id, child in self._reports():
            receipts = child.get('observations', [])
            if session_id and isinstance(receipts, list):
                yield from (receipt for receipt in receipts if isinstance(receipt, dict)
                            and receipt.get('sourceSessionId') == session_id)

    def handoff_checks(self):
        """Prefer a worker's attributed observation when its report repeats the same check."""
        observed = [r for r in self.observations() if r.get('kind') == 'checks']
        for session_id, child in self.completed.items():
            for check in child.get('outcome', {}).get('checks', []):
                if isinstance(check, dict) and not any(
                    r['sourceSessionId'] == check.get('sourceSessionId', session_id)
                    and r.get('callId') and r['callId'] == check.get('callId')
                    and r.get('outputSha256') and r['outputSha256'] == check.get('outputSha256')
                    for r in observed
                ):
                    yield check
        yield from observed

    def artifact(self, name, *, session_id=None, text_only=True):
        """Resolve a verified export, never a path in another sandbox."""
        matches = [(source, item) for source, item in self._exports()
                   if item.get('name') == name and (session_id is None or source == session_id)]
        if not matches:
            raise ValueError('No matching exported artifact from a known direct child; '
                             'use the returned artifact name and source session_id.')
        if len(matches) != 1:
            raise ValueError('Artifact name is ambiguous; select its source using session_id.')
        source, artifact = matches[0]
        validate_artifacts([artifact])
        if text_only and 'encoding' in artifact:
            raise ValueError('The artifact reader supports exported text artifacts only.')
        return source, deepcopy(artifact)

    def _handoff_receipt(self, name):
        """Resolve the expected export for one name or raise ValueError."""
        source, artifact = self.artifact(name, text_only=False)
        receipt = {'session_id': source, 'sha256': artifact['sha256']}
        if 'encoding' in artifact:
            receipt['encoding'] = artifact['encoding']
        return receipt

    def handoff_errors(self, messages, exported):
        """Compare exact handoffs with this turn's verified parent export."""
        expected = dict(self.copied_artifacts)
        exported_names = {a['name'] for _, a in self._exports() if isinstance(a.get('name'), str)}
        literals = _literal_lines(messages)
        for name in _requested_copies(messages, exported_names | literals.keys()):
            expected.setdefault(name, None)
        local_literals = {name: content for name, (content, delegated) in literals.items()
                          if not delegated or name in expected}
        for name in dict.fromkeys([*expected, *local_literals]):
            error = self._handoff_error(name, expected, local_literals, exported)
            if error:
                yield name, error

    def _handoff_error(self, name, expected, local_literals, exported):
        """Return the correction needed for one requested handoff, or None when it matches."""
        receipt = expected.get(name)
        content = local_literals.get(name)
        if name in expected and receipt is None:
            try:
                receipt = self._handoff_receipt(name)
            except ValueError as exc:
                return f'Obtain the exact child export for {name}. {exc}'
        if content is not None:
            error = self._handoff_literal_error(name, content, receipt, exported)
            if error:
                return error
        if receipt:
            return self._handoff_receipt_error(name, receipt, exported)
        return None

    def _handoff_literal_error(self, name, content, receipt, exported):
        """Return the correction for one requested exact literal, or None when it matches."""
        data = content.encode('utf-8')
        digest = hashlib.sha256(data).hexdigest()
        if receipt and receipt['sha256'] != digest:
            return (f"Child {receipt['session_id']} exported incorrect bytes for {name}. "
                    f'Correct the source to the requested UTF-8 literal including its final LF '
                    f'({len(data)} bytes, SHA-256 {digest}) before copying it.')
        if not receipt and exported.get(name, {}).get('sha256') != digest:
            return (f'Write the requested UTF-8 literal including its final LF to artifacts/{name} '
                    f'and verify its {len(data)} bytes (SHA-256 {digest}).')
        return None

    def _handoff_receipt_error(self, name, receipt, exported):
        """Return the correction when a copied artifact differs from its child export."""
        if exported.get(name, {}).get('sha256') == receipt['sha256']:
            return None
        method = 'permitted binary file tools' if 'encoding' in receipt else 'copy_child_artifact'
        return (f"Restore artifacts/{name} from child {receipt['session_id']} "
                f"using {method}. Expected SHA-256 {receipt['sha256']}.")

    def artifact_catalog(self):
        """Text manifests available to the model-facing artifact reader."""
        return [{'session_id': source, 'name': item['name'], 'sha256': item.get('sha256')}
                for source, item in self._exports()
                if isinstance(item.get('name'), str) and 'encoding' not in item]

    def _exports(self):
        for source, child in self._reports():
            if not source:
                continue
            artifacts = (child.get('outcome') or {}).get('artifacts', [])
            if isinstance(artifacts, list):
                yield from ((source, item) for item in artifacts if isinstance(item, dict))

    def _resolve(self, previous, child, revision, *, require_evidence=True):
        resolution = child_resolution(previous, child, revision, require_evidence=require_evidence)
        self.resolved.append(resolution)
        self.resolved[:] = self.resolved[-MAX_RECEIPTS:]
        return resolution

    @staticmethod
    def _rejected_outcome(outcome, error):
        return {**outcome, 'status': 'failed', 'reason': 'child_reconciliation_invalid',
                'errors': [error],
                'remaining_work': ['Verify the required revision and remaining deliverables']}

    def record_response(self, key, output, *, session_id=None, revision=None, require_evidence=True):
        """Apply a tool response; return the accepted child and optional resolution."""
        old_failure = self._prior_failure(key, session_id)
        resolution = None
        try:
            completed_answer(output, key[0], session_id=session_id)
            child = json.loads(output)
            if old_failure:
                resolution = self._resolve(old_failure.get('previous_failure', old_failure),
                    child, revision, require_evidence=require_evidence)
        except RuntimeError as exc:
            self._record_failure(key, output, session_id, revision, old_failure, exc)
            return None, None
        self.completed[child['sessionId']] = child
        self._drop_failures(key[0], key, session_id)
        return child, resolution

    def _prior_failure(self, key, session_id):
        """The failure record this response continues, if any."""
        if key in self.failed:
            return self.failed[key]
        if not session_id:
            return None
        return next((value for value in self.failed.values()
                     if value.get('session_id') == session_id and value.get('role') == key[0]), None)

    def _drop_failures(self, role, key, session_id):
        """Forget the failures this accepted response supersedes."""
        self.failed.pop(key, None)
        if not session_id:
            return
        stale = [previous_key for previous_key, value in self.failed.items()
                 if previous_key[0] == role and value.get('session_id') == session_id]
        for previous_key in stale:
            del self.failed[previous_key]

    def _pop_failure(self, role, session_id):
        """Remove and return the failure record for this role and session."""
        match = next((previous_key for previous_key, value in self.failed.items()
                      if previous_key[0] == role and value.get('session_id') == session_id), None)
        return self.failed.pop(match) if match is not None else {}

    def _record_failure(self, key, output, session_id, revision, old_failure, exc):
        """Store the failure envelope for an unavailable or invalid response."""
        child = _parsed_child(output)
        child_session = session_id or (child.get('sessionId') if isinstance(child, dict) else None)
        previous = self._pop_failure(key[0], child_session) if session_id else {}
        failure = _failure_envelope(key[0], child, child_session, exc, previous)
        if old_failure and (not old_failure.get('pending') or old_failure.get('previous_failure')):
            failure['previous_failure'] = old_failure.get('previous_failure') or {
                name: old_failure.get(name) for name in ('role', 'session_id', 'outcome')}
            if model_outage_recovery(old_failure):
                failure['previous_recovery_receipts'] = sorted(_outage_receipts(old_failure['outcome']))
        if revision:
            failure['target_revision'] = revision
        if _own_answer(child, key[0], child_session):
            # Keep a rejected completed answer so a later report cannot hide it.
            failure['answer'] = child['answer']
            failure['outcome'] = child['outcome'] if isinstance(child.get('outcome'), dict) else {}
        if old_failure and failure.get('outcome', {}).get('status') == 'completed':
            failure.update(status='failed', resumable=False)
            failure['outcome'] = self._rejected_outcome(failure['outcome'], str(exc))
        self.failed[key] = failure

    def deliver_reports(self, receipts):
        """Apply terminal durable reports after the caller checked ownership.

        Durable reports already have a server-built envelope. Evidence/revision
        checks apply to recovery of a previous failure, unlike strict tool replies.
        Return the reconciled reports for delivery to the parent's conversation.
        """
        receipts = deepcopy(receipts)
        self._reject_role_mismatch(receipts)
        failed = {}
        for key, value in self.failed.items():
            receipt = receipts.get(value.get('session_id'))
            if receipt is None:
                failed[key] = value
                continue
            failed.update(self._reconciled_failure(key, value, receipt))
        self.failed.clear()
        self.failed.update(failed)
        for session_id, receipt in receipts.items():
            if receipt['outcome'].get('status') == 'completed':
                self.completed[session_id] = receipt
        return deepcopy(receipts)

    def _reject_role_mismatch(self, receipts):
        """A pending child's durable report must carry that child's own role."""
        for key, value in self.failed.items():
            receipt = receipts.get(value.get('session_id'))
            if receipt is not None and key[0] != receipt['role']:
                raise ValueError('Pending child role mismatch')

    def _reconciled_failure(self, key, value, receipt):
        """Failure records retained after a durable report arrived."""
        if receipt['outcome'].get('status') == 'completed' and value.get('previous_failure'):
            try:
                self._resolve(value['previous_failure'], receipt, value.get('target_revision'))
            except RuntimeError as exc:
                receipt.update(resumable=False, error=str(exc))
                receipt['outcome'] = self._rejected_outcome(receipt['outcome'], str(exc))
        if receipt['outcome'].get('status') == 'completed':
            return {}
        return {key: {**value, 'pending': False, 'answer': receipt['answer'],
            'status': receipt['outcome'].get('status'), 'outcome': receipt['outcome'],
            'observations': receipt.get('observations', value.get('observations', [])),
            'resumable': receipt.get('resumable', False),
            'error': receipt.get('error', 'Child returned incomplete work')}}

def _parsed_child(output):
    """The decoded response payload, or an empty mapping when it cannot be parsed."""
    try:
        return json.loads(output)
    except (TypeError, ValueError):
        return {}


def _child_outcome_status(child):
    """The reported outcome status of a parsed response, if any."""
    outcome = child.get('outcome') if isinstance(child, dict) else None
    return outcome.get('status') if isinstance(outcome, dict) else None


def _failure_envelope(role, child, session_id, exc, previous):
    """The stored failure record for one unusable response."""
    known = child if isinstance(child, dict) else {}
    observations = (known.get('observations') if known.get('role') == role
                    and known.get('sessionId') == session_id else None)
    return {**previous,
            **({'observations': deepcopy(observations)} if isinstance(observations, list) else {}),
            'pending': known.get('pending') is True, 'error': str(exc),
            'role': role, 'session_id': session_id, 'status': _child_outcome_status(child),
            'resumable': known.get('resumable') is True}


def _own_answer(child, role, session_id):
    """Whether the response carries this child's own non-empty answer."""
    return bool(isinstance(child, dict) and child.get('role') == role
                and child.get('sessionId') == session_id
                and isinstance(child.get('answer'), str) and child['answer'].strip())
