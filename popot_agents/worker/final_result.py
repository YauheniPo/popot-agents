"""Validate final reports and retain bounded receipts when formatting fails."""
import hashlib
import json
import re

from popot_agents.runtime_config import RUNTIME
from popot_agents.prompts import render_prompt
from .turn_memory import scrub
from .verification import validate_findings


REPORT_LIST_FIELDS = ('evidence', 'remaining_work', 'errors')
# Constrain generation of the core report; parse_result still validates the
# response, including optional revision, findings and verification metadata.
RESULT_SCHEMA = {
    'type': 'object',
    'properties': {
        'status': {'type': 'string', 'enum': ['completed', 'partial', 'blocked', 'failed']},
        'answer': {'type': 'string'},
        **{key: {'type': 'array', 'items': {'type': 'string'}}
           for key in REPORT_LIST_FIELDS},
    },
    'required': ['status', 'answer', *REPORT_LIST_FIELDS],
    'additionalProperties': True,
}


class ReportListValidationError(ValueError):
    def __init__(self, key, detail):
        self.code = 'invalid_' + key
        self.detail = detail
        super().__init__(f'{self.code}: {detail}')


def without_format_repairs(messages):
    """Retire request-only system instructions saved by older workers."""
    marker = 'FORMAT_ERROR_REASON'
    prefix, suffix = render_prompt('reporting/repair', reason=marker, result_contract='').split(marker, 1)
    return [message for message in messages if not (
        message.get('role') == 'system' and isinstance(message.get('content'), str)
        and message['content'].startswith(prefix) and suffix in message['content'][len(prefix):])]


def evidence_transcript(messages, context=(), *, budget_chars=None, observations=(), previously_offered_tools=()):
    """Keep ordered receipts and scope, excluding the model's self-confirming prose."""
    names = {call.get('id'): call.get('function', {}).get('name', 'unknown')
             for message in messages for call in message.get('tool_calls', [])}
    recorded = [{'source': 'recorded_tool_result', **item} for item in observations]
    transcript = [*recorded, *(item for message in messages
                               if (item := _transcript_item(message, context, names)) is not None)]
    if previously_offered_tools:
        transcript.insert(0, {'source': 'runtime_notice', 'previously_offered_tools': previously_offered_tools})
    if budget_chars is None or len(json.dumps(transcript, ensure_ascii=False)) <= budget_chars:
        return transcript
    return _bounded_transcript(transcript, context, messages, budget_chars, recorded)


def _bounded_transcript(transcript, context, messages, budget_chars, recorded=()):
    """Return scope entries plus the newest receipts that fit the character budget."""
    scope = context or [message for message in messages if message.get('role') in {'user', 'assigning_agent'}]
    required = [{'source': 'scope_or_context_not_execution_evidence', 'role': message.get('role'),
                 'content': message.get('content')} for message in scope]
    required.append({'source': 'runtime_notice',
                     'content': 'This transcript includes excerpts of recent tool results. The full history is retained.'})
    available = budget_chars - len(json.dumps(required, ensure_ascii=False))
    for item in reversed(recorded):
        size = len(json.dumps(item, ensure_ascii=False)) + 2
        if size <= available:
            required.append(item)
            available -= size
    recent = []
    references = []
    for item in reversed(transcript):
        if item.get('source') == 'skill_reference' or 'previously_offered_tools' in item:
            references.append(item)
            continue
        if 'call_id' not in item:
            continue
        entry = dict(item)
        content = entry.get('content')
        if isinstance(content, str) and len(content) > 1024:
            entry.update(content=content[:768] + '\n…\n' + content[-256:], truncated=True)
        size = len(json.dumps(entry, ensure_ascii=False)) + 2
        if size > available:
            break
        recent.append(entry)
        available -= size
    # Reference material can use the space left after actual execution results.
    for item in references:
        size = len(json.dumps(item, ensure_ascii=False)) + 2
        if size <= available:
            required.append(item)
            available -= size
    return [*required, *reversed(recent)]


def _transcript_item(message, context, names):
    """Map one message to its evidence transcript entry, or None when it carries no evidence."""
    role = message.get('role')
    if role == 'assistant' and message not in context:
        if not message.get('tool_calls'):
            return None
        return {'source': 'tool_calls_not_proof_of_execution',
                'tool_calls': [_report_tool_call(call) for call in message['tool_calls']]}
    if role == 'tool':
        name = names.get(message.get('tool_call_id'), 'unknown')
        source = ('skill_reference' if name == 'read_skill' else
                  'model_reported_progress' if name == 'review_checkpoint' else
                  'historical_memory' if name.startswith('mcp__cognee__') else
                  'delegated_report' if name == 'delegate_task' else 'tool_result')
        return {'source': source, 'tool': name, 'call_id': message.get('tool_call_id'),
                'content': message.get('content')}
    return {'source': 'scope_or_context_not_execution_evidence',
            'role': role, 'content': message.get('content')}


def _report_tool_call(call):
    function = call.get('function', {})
    arguments = function.get('arguments')
    if not isinstance(arguments, str) or len(arguments) <= 1024:
        return call
    return {**call, 'function': {**function, 'arguments': arguments[:512],
                                 'arguments_truncated': True}}


def _quoted_step(char, escaped):
    """Return (still_quoted, escaped) after one character inside a string."""
    if escaped:
        return True, False
    if char == '\\':
        return True, True
    return char != '"', False


def _drops_trailing_comma(text, index, previous):
    """True when this comma is followed (modulo whitespace) by } or ]."""
    if previous in '[{,:':
        return False
    following = index + 1
    while following < len(text) and text[following] in ' \t\r\n':
        following += 1
    return following < len(text) and text[following] in '}]'


def _without_trailing_commas(text):
    result = []
    quoted = escaped = False
    previous = ''
    for index, char in enumerate(text):
        if quoted:
            quoted, escaped = _quoted_step(char, escaped)
        elif char == '"':
            quoted = True
        elif char == ',' and _drops_trailing_comma(text, index, previous):
            continue
        result.append(char)
        if char not in ' \t\r\n':
            previous = char
    return ''.join(result)


def _normalize_list_fields(report, repair_evidence):
    """Require string lists for the report list fields and trim their items."""
    missing = [key for key in REPORT_LIST_FIELDS if key not in report]
    if missing:
        raise ReportListValidationError(missing[0], 'missing required fields: ' + ', '.join(missing)
                                        + '. Supply each as an array of strings.')
    evidence = report.get('evidence')
    if isinstance(evidence, str) and evidence.strip():
        report['evidence'] = [evidence]
    elif (repair_evidence is not None and report['status'] != 'completed'
          and isinstance(evidence, list) and any(not isinstance(item, str) for item in evidence)):
        report['evidence'] = list(dict.fromkeys([*(item for item in evidence if isinstance(item, str)),
                                                *repair_evidence()]))
    for key in REPORT_LIST_FIELDS:
        items = report.get(key)
        if not isinstance(items, list):
            raise ReportListValidationError(key, f'{key} must be an array of strings')
        for index, item in enumerate(items):
            if not isinstance(item, str):
                raise ReportListValidationError(key, f'{key}[{index}] must be a string')
        report[key] = [item.strip() for item in items if item.strip()]


def _validate_report(report, repair_evidence):
    """Validate the normalized report fields; raise ValueError on violation."""
    if not isinstance(report, dict):
        raise ValueError('expected_object')
    if report.get('status') not in ('completed', 'partial', 'blocked', 'failed'):
        raise ValueError('invalid_status')
    if not isinstance(report.get('answer'), str) or not report['answer'].strip():
        raise ValueError('missing_answer')
    _normalize_list_fields(report, repair_evidence)
    if report['status'] == 'completed' and (report['remaining_work'] or report['errors']):
        report['status'] = 'partial'
    if 'revision' in report and (not isinstance(report['revision'], str) or not re.fullmatch(r'[a-f0-9]{40}', report['revision'])):
        raise ValueError('invalid_revision')
    if 'verification_status' in report and report['verification_status'] not in ('passed', 'failed'):
        raise ValueError('invalid_verification_status')
    if 'findings' in report:
        validate_findings(report['findings'])
    return report


def parse_result(content, finish_reason=None, *, repair_evidence=None):
    if finish_reason not in (None, 'stop'):
        raise ValueError('truncated_result' if finish_reason == 'length' else 'unexpected_finish_reason')
    if not isinstance(content, str) or not content.strip():
        raise ValueError('empty_content')
    text = content.strip().lstrip('\ufeff').strip()
    fence = re.fullmatch(r'```(?:json)?[ \t]*\r?\n(.*?)\r?\n```', text, re.I | re.S)
    if fence:
        text = fence[1]
    try:
        report = json.loads(text)
    except ValueError:
        # Normalize only separators and literal text whitespace. Never invent
        # missing fields, closing delimiters or escapes for ambiguous quotes.
        text = _without_trailing_commas(text)
        try:
            if re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', text):
                raise ValueError('invalid_control_character')
            report = json.loads(text, strict=False)
        except ValueError:
            raise ValueError('invalid_json') from None
    return _validate_report(report, repair_evidence)


def _tool_receipt(message, name, chars):
    content = message.get('content')
    if not isinstance(content, str) or not content.strip():
        return None
    preview = ' | '.join(scrub(content).splitlines()[:3])[:min(chars, 240)]
    artifact = re.search(r'Full output: (\.tool-results/[a-f0-9]{32}\.txt)', content)
    return (f'Tool receipt {name} ({message.get("tool_call_id")}); '
            + f'outcome requires interpretation: {preview}'
            + f' [sha256={hashlib.sha256(content.encode()).hexdigest()}]'
            + (f' Full output: {artifact[1]}' if artifact else ''))


def retained_receipts(messages, completed_children, observations=(), *, target_revision=None):
    """Receipts are attributed observations, never proof of whole-task completion."""
    limit = RUNTIME['limits']['tool_evidence_count']
    chars = RUNTIME['limits']['tool_evidence_chars']
    # Check outcomes survive transcript compaction and later file reads. An
    # unbound check remains useful evidence, but cannot verify a specific SHA.
    receipts = [(item.get('revision'), _observation_receipt(item, chars)) for item in reversed(observations)
                if item.get('source') == 'tool_result' and item.get('kind') in {'checks', 'ci'}]
    receipts.extend(_child_receipts(completed_children, chars))
    names = {call.get('id'): call.get('function', {}).get('name', 'tool')
             for m in messages for call in m.get('tool_calls', [])}
    for m in [m for m in messages if m.get('role') == 'tool'][-limit:]:
        name = names.get(m.get('tool_call_id'), 'tool')
        # Delegation and memory traffic is reported by the server, not as raw receipts.
        if name in {'delegate_task', 'review_checkpoint', 'read_skill'} or name.startswith('mcp__cognee__'):
            continue
        receipt = _tool_receipt(m, name, chars)
        if receipt:
            receipts.append((None, receipt))
    if target_revision:
        receipts.sort(key=lambda item: item[0] != target_revision)
    return list(dict.fromkeys(receipt for _, receipt in receipts))[:limit]


def _child_receipts(completed_children, chars):
    """Attributed answer and evidence receipts from completed child sessions."""
    receipts = []
    for child in completed_children.values():
        label = f"Child {child['role']} (sessionId={child['sessionId']}) reported: "
        revision = child.get('outcome', {}).get('revision')
        if isinstance(revision, str) and re.fullmatch(r'[a-fA-F0-9]{40}', revision):
            label += f'[revision={revision}] '
        receipts.append((revision, label + scrub(child['answer'])[:chars]))
        for item in child.get('outcome', {}).get('evidence', []):
            if isinstance(item, str) and item.strip():
                receipts.append((revision, label + scrub(item)[:chars]))
    return receipts


def _observation_receipt(item, chars):
    '''One attributed check or CI observation, including its skip details.'''
    receipt = (f"Observed {item['kind']} {item.get('tool')} ({item.get('callId')}): "
               f"{item.get('status')}; {item.get('summary')}; "
               f"revision={item.get('revision') or 'unverified'}")
    if item.get('sourceSessionId'):
        receipt += f"; child_session={item['sourceSessionId']}"
    if 'exitCode' in item:
        receipt += f"; exit_code={item['exitCode']}"
    if 'skipCount' in item:
        receipt += f"; skipped={item['skipCount']}; unknown_skip_reasons={item.get('unknownSkipReasons', 0)}"
    receipt += f" [sha256={item.get('outputSha256')}]"
    if item.get('outputArtifact'):
        receipt += f" Full output: {item['outputArtifact']}"
    if item.get('skippedTests'):
        receipt += '; skip details=' + json.dumps(item['skippedTests'], ensure_ascii=False)
    return scrub(receipt)[:chars]
