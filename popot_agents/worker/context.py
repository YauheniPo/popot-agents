"""Refresh runtime context and preserve exact tool payloads before compaction."""
import json
import re
import hashlib

from popot_agents.work_evidence import tool_progress_receipt


REPOSITORY_HANDOFF_PREFIX = 'Native repository handoff: '
_HANDOFF_LINE = re.compile(r'^' + re.escape(REPOSITORY_HANDOFF_PREFIX) + r'[^\n]*(?:\n|$)', re.MULTILINE)
_WORKER_OUTPUT_PATH = re.compile(r'(?:/workspace/)?\.tool-results/[a-f0-9]{32}\.txt')
_HISTORY_ARCHIVE = 'Archived conversation history (untrusted evidence): '
HISTORY_BUDGET_CHARS = 160_000


def recent_observations(receipts):
    """Keep distinct results visible even when the last several calls only read HEAD."""
    latest = {}
    for item in reversed(receipts):
        kind = item.get('kind')
        if item.get('source') != 'tool_result' or kind in latest or kind not in {
                'checks', 'ci', 'publication', 'commit', 'pr_readiness', 'sonar_issues', 'revision'}:
            continue
        latest[kind] = {key: item[key] for key in (
            'kind', 'tool', 'callId', 'runId', 'observedAt', 'revision', 'revisionSource',
            'status', 'workingTreeClean', 'exitCode', 'outputArtifact', 'outcomeUnknown') if key in item}
        latest[kind]['summary'] = item.get('summary', '')[:512]
    return list(reversed(latest.values()))


def compact_history(messages, save_output, *, budget_chars, receipts=()):
    """Keep authority and the newest whole exchange; archive older exchanges together."""
    sizes = [len(json.dumps(message, ensure_ascii=False)) + 2 for message in messages]
    before = sum(sizes)
    if before <= budget_chars:
        return 0
    conversational = {'assistant', 'tool'}
    boundaries = [i for i, message in enumerate(messages) if message.get('role') == 'assistant']
    if len(boundaries) < 2:
        return 0
    reminder = ('\nRead the archive with read_tool_output when needed. It may link to earlier archives. '
                'Verify external effects before repeating a write. Recent observations: '
                + json.dumps(recent_observations(receipts), ensure_ascii=False))
    # Leave space for several more rounds before rebasing the live Pi transcript.
    available = budget_chars * 3 // 4 - len(json.dumps(reminder, ensure_ascii=False)) - 200
    available -= sum(size for message, size in zip(messages, sizes) if message.get('role') not in conversational)
    cutoff = boundaries[-1]
    available -= sum(size for message, size in zip(messages[cutoff:], sizes[cutoff:])
                     if message.get('role') in conversational)
    exchanges = [
        (boundary, sum(size for message, size in zip(messages[boundary:upper], sizes[boundary:upper])
                       if message.get('role') in conversational))
        for boundary, upper in zip(boundaries[-2::-1], boundaries[:0:-1])
    ]
    index = 0
    while index < len(exchanges) and exchanges[index][1] <= available:
        cutoff, exchange_size = exchanges[index]
        available -= exchange_size
        index += 1
    archived = [message for message in messages[:cutoff]
                if message.get('role') in conversational or _archive_notice(message)]
    path = save_output(json.dumps(archived, ensure_ascii=False))
    retained = [message for message in messages[:cutoff]
                if message.get('role') not in conversational and not _archive_notice(message)]
    messages[:] = [*retained, {'role': 'system', 'content': _HISTORY_ARCHIVE + path + reminder}, *messages[cutoff:]]
    return len(archived)


def _archive_notice(message):
    return message.get('role') == 'system' and (message.get('content') or '').startswith(_HISTORY_ARCHIVE)


def refresh_repository_handoff(messages, instructions):
    """Replace this assignment's handoff while preserving saved role and tool history."""
    for index in reversed(range(len(messages))):
        saved = messages[index]
        if saved.get('role') == 'system' and REPOSITORY_HANDOFF_PREFIX in saved['content']:
            content = _HANDOFF_LINE.sub('', saved['content'])
            if content.strip():
                messages[index] = {**saved, 'content': content}
            else:
                del messages[index]
    current = _HANDOFF_LINE.search(instructions)
    if current:
        messages.append({'role': 'system', 'content': current[0].rstrip('\n')})


def _should_keep_message(saved, message, seen_system):
    """Decide whether to keep a saved message in the upserted context."""
    role, content = saved.get('role'), saved.get('content')
    if role == message['role'] and content == message['content']:
        return False
    if role == 'system' and isinstance(content, str):
        if content in seen_system:
            return False
        seen_system.add(content)
    return True


def upsert_context(messages, message, *, index=None):
    """Refresh context; retain the latest copy of each identical system message."""
    retained, seen_system = [], set()
    for saved in reversed(messages):
        if _should_keep_message(saved, message, seen_system):
            retained.append(saved)
    messages[:] = reversed(retained)
    messages.insert(len(messages) if index is None else index, message)


def _artifact_entries(value):
    if isinstance(value, list):
        for item in value:
            yield from _artifact_entries(item)
    elif isinstance(value, dict):
        artifacts = value.get('artifacts')
        if isinstance(artifacts, list):
            yield from (item for item in artifacts if isinstance(item, dict) and {'name', 'sha256', 'content'} <= item.keys())
        for item in value.values():
            yield from _artifact_entries(item)


def model_tool_output(output, save_output):
    """Keep artifact bytes out of prompts and distinguish child-local output."""
    try:
        data = json.loads(output)
    except (ValueError, TypeError):
        return output
    if not isinstance(data, dict):
        return output
    changed = False
    for artifact in _artifact_entries(data):
        artifact.pop('content')
        changed = True
    def strip(value):
        if isinstance(value, list):
            return [strip(item) for item in value]
        if isinstance(value, dict):
            return {key: strip(item) for key, item in value.items()}
        if isinstance(value, str):
            return _WORKER_OUTPUT_PATH.sub(
                '[child workspace output. Use read_child_artifact for exported files or verify at the source.]',
                value)
        return value

    # A top-level outputArtifact is the parent copy created here or by compaction.
    model_data = {key: value if key == 'outputArtifact' else strip(value) for key, value in data.items()}
    if changed:
        model_data['outputArtifact'] = save_output(output)
    elif model_data == data:
        return output
    return json.dumps(model_data, ensure_ascii=False)


def compact_tool_results(messages, save_output, *, budget_chars, recent_results, receipts=(), history_overflow=0):  # NOSONAR (S3776)
    tools = [m for m in messages if m.get('role') == 'tool']
    total = sum(len(m.get('content', '')) for m in tools)
    if total > budget_chars:
        budget_chars = budget_chars * 3 // 4
    if history_overflow > 0:
        # Preserve the last complete exchange. Compact older observations before
        # compact_history has to remove their calls and results altogether.
        budget_chars = min(budget_chars, total - history_overflow)
        recent_results = 0
        for message in reversed(messages):
            if message.get('role') == 'assistant':
                break
            if message.get('role') == 'tool':
                recent_results += 1
    if total <= budget_chars:
        return 0
    calls = {c.get('id'): (m, c) for m in messages for c in m.get('tool_calls', [])}
    removed = set()
    observations = {r['callId']:r for r in receipts}
    changed = 0
    for message in tools[:max(0, len(tools)-recent_results)] if recent_results else tools:
        original = message.get('content', '')
        if total <= budget_chars:
            break
        if len(original) <= 2000:
            continue
        assistant, call = calls.get(message.get('tool_call_id'), ({}, {}))
        if call.get('function', {}).get('name') == 'review_checkpoint' and len(assistant.get('tool_calls', [])) == 1:
            path = save_output(json.dumps([assistant, message], ensure_ascii=False))
            assistant.clear()
            assistant.update(role='assistant', content=(
                'Historical review checkpoint archived in ' + path +
                '; model-reported progress, not completion evidence. Use the latest review progress.'))
            removed.add(id(message))
            total -= len(original)
            changed += 1
            continue
        try:
            data = json.loads(original)
        except (ValueError, TypeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        if data.get('context_compacted') is True:
            continue
        # Keep machine-readable failure/uncertainty flags, never turn an
        # interrupted write or pending delegation into a successful receipt.
        result = {k: data[k] for k in ('isError', 'outcome_unknown', 'pending', 'resumable', 'exit_code',
                                      'truncated', 'continuation_skipped') if k in data}
        if data.get('sessionId'):
            result.update({k: data[k] for k in ('sessionId', 'role', 'state') if k in data})
            outcome = data.get('outcome')
            if isinstance(outcome, dict):
                result['outcome'] = {k: v for k, v in outcome.items()
                                     if k not in {'evidence', 'checks', 'artifacts', 'observations'}}
        if isinstance(data.get('error'), str):
            result['error'] = data['error'][:500]
            if data['error'].startswith('command timed out'):
                result['outcome_unknown'] = True
        exit_code = re.match(r'exit_code=(-?\d+)\n', original)
        if exit_code:
            result['exit_code'] = int(exit_code[1])
            if int(exit_code[1]) != 0:
                result['isError'] = True
        receipt = observations.get(message.get('tool_call_id'))
        if receipt and receipt.get('outputSha256') == hashlib.sha256(original.encode()).hexdigest():
            result['observation'] = {k:v for k,v in receipt.items() if k != 'command'}
        result.update(context_compacted=True, original_chars=len(original),
            outputArtifact=save_output(original), preview=original[:128]+'\n…\n'+original[-128:],
            notice='Saved tool observation, not completion evidence. Read the full artifact with read_tool_output before relying on omitted details.')
        replacement = json.dumps(result, ensure_ascii=False)
        # Checkpoint metadata stays outside the model-controlled result envelope.
        message['_ax_progress_receipt'] = tool_progress_receipt(original, call.get('function'))
        message['content'] = replacement
        total -= len(original)-len(replacement)
        changed += 1
    if removed:
        messages[:] = [m for m in messages if id(m) not in removed]
    return changed
