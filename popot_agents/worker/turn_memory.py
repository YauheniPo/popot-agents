"""Bounded, project-scoped recall and evidence-backed memory capture per turn."""

from datetime import datetime, timezone
import hashlib
import json
import math
import uuid
import os
import re
import time

from popot_agents.workflow_config import INPUT_REASONS
from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import MEMORY, RUNTIME
from popot_agents.tools import safe_tool_env, source_blobs, source_symbols
from popot_agents.progress import trace_event, redact_text as scrub
from popot_agents.telemetry import safe_value
from popot_agents.network import NetworkSetupUnavailable, reachable
from .cognee_memory import CogneeMemory, MemoryConnectionError


def trace(event: str, **fields) -> None:
    trace_event(event, **fields)


def project_dataset(messages: list[dict], *, default: str | None = None) -> str | None:
    # Only user-authored context determines scope; fetched content cannot switch it.
    for message in reversed(messages):
        if message.get('role') != 'user':
            continue
        text = message.get('content', '')
        explicit = set(re.findall(r'\[project:\s*([a-zA-Z0-9_-]{1,64})\]', text))
        if explicit:
            return next(iter(explicit)) if len(explicit) == 1 else None
        repos = set()
        for owner, raw_repo in re.findall(
                r'https://github\.com/([A-Za-z0-9_-]+)/([A-Za-z0-9_.-]+)', text):
            repo = raw_repo.rstrip('.,;:!?').lower().removesuffix('.git')
            if repo:
                repos.add((owner.lower(), repo))
        if repos:
            if len(repos) != 1:
                return None
            owner, repo = next(iter(repos))
            canonical = f'{owner}/{repo}'
            readable = re.sub(r'[^a-z0-9_-]', '-', f'github-{owner}-{repo}')
            # Include the canonical owner/repo in the digest: punctuation and
            # the owner/repo boundary can otherwise collapse to the same slug.
            digest = hashlib.sha256(canonical.encode()).hexdigest()[:16]
            return f'{readable[:47].rstrip("-")}-{digest}'
    return default


def parse_summary(content) -> dict:
    """Normalize model JSON without trusting a provider's content/root shape."""
    if isinstance(content, list):
        content = ''.join(block.get('text', '') for block in content
                          if isinstance(block, dict) and block.get('type') == 'text'
                          and isinstance(block.get('text'), str))
    if not isinstance(content, str):
        raise ValueError('Memory summary has no text content')
    content = content.strip()
    if content.startswith('```') and '\n' in content:
        content = content.split('\n', 1)[1].rsplit('```', 1)[0]
    try:
        result = json.loads(content)
    except json.JSONDecodeError:
        # Some providers omit or duplicate the final object brace after a complete array.
        envelope = re.fullmatch(r'\{\s*"memories"\s*:\s*(\[.*\])\s*(?:}\s*})?', content.strip(), re.DOTALL)
        if envelope is None:
            raise
        result = json.loads(envelope[1])
    if isinstance(result, list):
        result = {'memories': result}
    if not isinstance(result, dict) or not isinstance(result.get('memories'), list):
        raise ValueError('Memory summary must contain a list of memories')
    return result


def _provenance(raw):
    metadata = raw.get('external_metadata')
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return {}
    memory = metadata.get('popot_memory') if isinstance(metadata, dict) else None
    record = memory.get('record') if isinstance(memory, dict) else None
    return safe_value(record) if isinstance(record, dict) else {}


def _review_flags(text, record, entry, assignments):
    """Flag conflicting literal settings and dated check results, never edit evidence."""
    try:
        recorded = datetime.fromisoformat(str(record.get('recorded_at', '')).replace('Z', '+00:00'))
    except ValueError:
        recorded = None
    items = record.get('memories')
    if recorded and recorded.tzinfo and isinstance(items, list) and any(
            isinstance(item, dict) and item.get('kind') == 'check' for item in items):
        if (datetime.now(timezone.utc) - recorded).days >= 30:
            entry['warnings'].append('Check result is at least 30 days old. Verify against the current revision.')
    for key, value in re.findall(r'\b([A-Z][A-Z0-9_]{2,63})[ \t]{0,8}=[ \t]{0,8}([\w./-]{1,128})', text):
        normalized = value.removesuffix('.') if len(value) > 1 else value
        assignments.setdefault(key, {}).setdefault(normalized, []).append(entry)


def _unrelated_check(record, revision):
    notes = record.get('memories')
    if not revision or not isinstance(notes, list) or not notes:
        return False
    if not all(isinstance(note, dict) and note.get('kind') == 'check' for note in notes):
        return False
    return any(not isinstance(note.get('provenance'), dict)
               or note['provenance'].get('revision') != revision for note in notes)


_SOURCE_PATH = re.compile(r'(?<![\w./-])[\w.-][\w./-]*\.[A-Za-z0-9]+')
_SOURCE_EXTENSIONS = frozenset({
    'py', 'js', 'mjs', 'ts', 'tsx', 'go', 'sh', 'md', 'txt', 'toml',
    'json', 'yml', 'yaml', 'properties',
})


def _source_paths(text):
    return {path for path in _SOURCE_PATH.findall(text)
            if path.rsplit('.', 1)[-1] in _SOURCE_EXTENSIONS}


_CODE_NAME = re.compile(r'\b(?:[a-zA-Z_]\w{1,79}(?=\()|[a-zA-Z_]\w{0,39}_\w{1,40}|[A-Z][a-z]+[A-Z]\w{1,60})\b', re.ASCII)


def _source_evidence(directory, revision, texts, seconds):
    started = time.monotonic()
    paths = {path for text in texts for path in _source_paths(text)}
    objects = source_blobs(directory, revision, paths, seconds)
    names = {name for text in texts if _source_paths(text)
             for name in _CODE_NAME.findall(_SOURCE_PATH.sub(' ', text))}
    return objects, source_symbols(directory, objects, names, seconds - (time.monotonic() - started))


def _symbol_hint(previous, text, symbols):
    paths = _source_paths(text)
    names = set(_CODE_NAME.findall(_SOURCE_PATH.sub(' ', text)))
    hints = []
    for key, (digest, line) in symbols.items():
        path, name = key.split('#')
        if path not in paths or name not in names:
            continue
        baseline = previous.get(key) if isinstance(previous, dict) else None
        status = 'located'
        if baseline:
            status = 'unchanged' if digest == baseline else 'changed'
        hints.append(f'{name} {status} at {path}:{line}')
    return ', '.join(hints[:3])


def _add_symbol_hints(chunks, pending, symbols, char_limit):
    """Spend only spare context on locations, after the last note was selected."""
    remaining = char_limit - len(json.dumps(chunks, ensure_ascii=False))
    for chunk, entry, previous in pending:
        hint = _symbol_hint(previous, chunk['text'], symbols)
        if not hint:
            continue
        suffix = '. Enola: ' + hint
        space = MEMORY['chunk_chars'] - len(json.dumps(chunk, ensure_ascii=False))
        if len(suffix) <= min(remaining, space):
            chunk['source_warning'] += suffix
            entry['warnings'][0] = chunk['source_warning']
            remaining -= len(suffix)


def _source_warning(record, text, objects):
    previous = record.pop('source_blobs', None)
    if objects is None:
        return 'Source version unavailable. Verify before use.' if previous else ''
    changed = []
    unknown = []
    for path in sorted(set(_SOURCE_PATH.findall(text))):
        baseline = previous.get(path) if isinstance(previous, dict) else None
        if not baseline or path not in objects:
            unknown.append(path)
        elif objects[path] != baseline:
            changed.append(path)
    if changed:
        return 'Source changed or removed. Recheck ' + ', '.join(changed[:5])
    if unknown:
        return 'No recorded source version. Verify ' + ', '.join(unknown[:5])
    return ''


def pack_recall(result, *, char_limit=None, revision=None, objects=None, symbols=None):  # NOSONAR (S3776)
    """Keep Cognee rank order and admit whole, distinct records only."""
    if char_limit is None:
        char_limit = MEMORY['context_chars']
    chunks, results, pending = [], [], []
    seen = set()
    assignments = {}
    warming_up = False
    for rank, item in enumerate(result if isinstance(result, list) else [], 1):
        if not isinstance(item, dict):
            continue
        if item.get('status') == 'memory_warming_up':
            warming_up = True
            continue
        text = item.get('text')
        if item.get('source') == 'system' or not isinstance(text, str) or not text.strip():
            continue
        text = safe_value(text)
        raw = item.get('raw')
        raw = raw if isinstance(raw, dict) else {}
        record = _provenance(raw)
        warning = _source_warning(record, text, objects)
        previous = record.pop('source_symbols', None)
        chunk_id = str(raw.get('id', ''))
        verified_id = bool(re.fullmatch(r'[a-f0-9-]{36}', chunk_id))
        if not verified_id:
            chunk_id = hashlib.sha256(text.encode()).hexdigest()
        chunk = {'text': text, 'id': chunk_id} if verified_id or record else text
        if record:
            chunk['provenance'] = record
        score = item.get('score')
        entry = {'rank': rank, 'id': chunk_id, 'chars': len(text), 'decision': 'selected', 'warnings': []}
        if warning and isinstance(chunk, dict):
            entry['warnings'].append(warning)
            chunk['source_warning'] = warning
        if item.get('retrieval') in ('chunks', 'graph', 'both', 'lexical', 'chunks+lexical', 'graph+lexical', 'all'):
            entry['retrieval'] = item['retrieval']
        _review_flags(text, record, entry, assignments)
        if type(score) in (float, int) and math.isfinite(score):
            entry['score'] = score
        # Only identified Cognee documents get a private preview, never tool payloads.
        if verified_id:
            entry['text'] = text[:4000]
            entry['recorded_at'] = str(record.get('recorded_at') or '')[:64]
            refs = record.get('references')
            if isinstance(refs, list) and refs:
                entry['source'] = str(refs[0])[:512]
        results.append(entry)
        if _unrelated_check(record, revision):
            entry['decision'] = 'revision_mismatch'
        elif text.strip() in seen:
            entry['decision'] = 'duplicate'
        elif len(json.dumps(chunk, ensure_ascii=False)) > MEMORY['chunk_chars']:
            entry['decision'] = 'record_limit'
        elif len(json.dumps([*chunks, chunk], ensure_ascii=False)) > char_limit:
            entry['decision'] = 'context_limit'
        else:
            seen.add(text.strip())
            chunks.append(chunk)
            if symbols and warning and isinstance(chunk, dict):
                pending.append((chunk, entry, previous))
    if pending:
        _add_symbol_hints(chunks, pending, symbols, char_limit)
    for key, values in assignments.items():
        if len(values) > 1:
            for entries in values.values():
                for entry in entries:
                    warning = f'Conflicting values for {key} in search results. Verify the applicable version.'
                    if len(entry['warnings']) < 5 and warning not in entry['warnings']:
                        entry['warnings'].append(warning)
    return chunks, results, warming_up


def _word_character(char):
    return char.isalnum() or char == '_'


def _path_character(char):
    return _word_character(char) or char in '.-/'


def _valid_project_path(candidate):
    parts = candidate.split('/')
    if len(parts) < 2 or not all(parts):
        return False
    return bool(parts[-1].rsplit('.', 1)[0])


def _path_end(text, start):
    end = start + 1
    while end < len(text) and _path_character(text[end]):
        end += 1
    return end


def _candidate_end(text, start, end):
    dot = end - 1
    while dot > start:
        if text[dot] == '.' and dot + 1 < end and _word_character(text[dot + 1]):
            candidate_end = dot + 2
            while candidate_end < end and _word_character(text[candidate_end]):
                candidate_end += 1
            return candidate_end
        dot -= 1
    return None


def _project_paths(text):
    start = 0
    while start < len(text):
        if not _path_character(text[start]):
            start += 1
            continue
        end = _path_end(text, start)
        candidate_end = _candidate_end(text, start, end)
        if candidate_end is not None:
            candidate = text[start:candidate_end]
            if _valid_project_path(candidate):
                yield candidate
        start = end


def _canonical_path(path):
    while path.startswith('./'):
        path = path[2:]
    return path


class TurnMemory:
    directory: str | None = None

    def __init__(self, role: dict, messages: list[dict], *, client=None, session_request_limit=float('inf')):
        env = safe_tool_env()
        self.dataset = project_dataset(messages, default=role.get('memory_project'))
        self.task = scrub(next((m['content'] for m in reversed(messages) if m.get('role') == 'user'), ''))[:MEMORY["task_chars"]]
        self.evidence = {'user': self.task}
        self.evidence_sources = {'user': {'source_type': 'user'}}
        self.enabled = bool(self.dataset and 'cognee' in role.get('mcpServers', {})
                            and env.get('COGNEE_PASSWORD'))
        self.network_recovery = False
        self.client = None
        chat_id = os.getenv('HARNESS_CHAT_ID', '')
        chat_id = chat_id if re.fullmatch(r'[0-9a-f]{16}', chat_id) else 'standalone'
        self.session_id = 'popot-' + chat_id + '-' + uuid.uuid4().hex[:16]
        self.role = role.get('_ax_role') or role.get('name', 'agent')
        if not isinstance(self.role, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', self.role):
            self.role = 'agent'
        self.tools = []
        self.started_at = time.perf_counter()
        self.resumed = False
        self.first_action_ms = None
        self.reused_checks = self.corrections = self.correction_attempts = 0
        self.tokens_in = self.tokens_out = 0
        self.cost_usd = 0.0
        self.cost_reported = False
        self.saved_count = 0
        self.recall_context = ''
        self.recalled_paths = {}
        self.checkout_directory = None
        self.memory_calls = set()
        self.progress = {'read': 'pending', 'write': 'pending', 'chunks': 0, 'notes': []}
        self.session_started = False
        self.scope_changed = False
        self.session_request_limit = session_request_limit
        self.run_complete = True
        self.outcome = None
        self.warnings = []
        if self.enabled:
            self.client = client or CogneeMemory(
                env.get('COGNEE_API_URL', 'http://host.docker.internal:3001'),
                env['COGNEE_PASSWORD'], timeout=MEMORY["timeouts"]["memory_request_seconds"])
        elif 'cognee' in role.get('mcpServers', {}):
            trace('memory_skipped', reason='no_project_or_credentials')

    def datasets_for(self, tool):
        """Only explicit read tools may access a related dataset. The primary stays first."""
        if not self.enabled:
            return []
        if tool in {'recall', 'code_dependencies'}:
            for group in MEMORY.get('recall_groups', []):
                if self.dataset in group:
                    return [self.dataset, *(name for name in group if name != self.dataset)]
        return [self.dataset]

    def _offline(self, exc):
        return self.network_recovery and isinstance(exc, MemoryConnectionError) and not reachable(self.client.api_url)

    def start_session(self):
        if not self.enabled:
            return
        try:
            self.client.timeout = min(MEMORY["timeouts"]["memory_session_start_seconds"], self.session_request_limit)
            self.client.session_event({'session_id': self.session_id,
                'dataset_name': self.dataset, 'role': self.role, 'status': 'running'})
            self.session_started = True
        except Exception as exc:
            if self._offline(exc):
                raise NetworkSetupUnavailable('cognee') from None
            self.enabled = False
            self.warnings.append('Project memory is unavailable; main work continues without memory.')
            trace('memory_session_failed', phase='start', error_type=type(exc).__name__, error=scrub(str(exc)))

    def memory_progress(self, **changes):
        self.progress.update(changes)
        if not self.session_started:
            return
        try:
            self.client.memory_progress(self.session_id, dict(self.progress))
        except (RuntimeError, OSError, ValueError) as exc:
            trace('memory_progress_failed', error_type=type(exc).__name__)

    def record_request(self, request_id, messages, result, failure, elapsed):  # NOSONAR (S3776)
        inspection = self.progress.get('inspection')
        if not inspection or not request_id:
            return
        included = bool(self.recall_context and any(
            m.get('role') == 'user' and m.get('content') == self.recall_context for m in messages))
        choices = (result or {}).get('choices') or []
        message = choices[0].get('message') or {} if choices else {}
        self.memory_calls.clear()
        if included and not failure:
            self.memory_calls.update(call['id'] for call in message.get('tool_calls') or []
                                     if isinstance(call, dict) and isinstance(call.get('id'), str))
        if self.memory_calls and self.recalled_paths:
            for item in messages:
                content = item.get('content')
                if isinstance(content, str) and content != self.recall_context:
                    for path in _project_paths(content):
                        self.recalled_paths.pop(_canonical_path(path), None)
        output = message.get('content')
        names = [scrub(str(call['function'].get('name', '')))[:128]
                 for call in (message.get('tool_calls') or [])[:16] if isinstance(call, dict)
                 and isinstance(call.get('function'), dict)]
        entry = {'id': request_id, 'included': included, 'elapsed_ms': round(elapsed * 1000),
                 'response': safe_value(output)[:500] if isinstance(output, str) else '',
                 'tools': names, 'error': scrub(str(failure))[:160] if failure else ''}
        inspection['attempts'] += 1
        inspection['with_memory'] += int(included)
        # Keep the first exchange and the latest attempts even during long runs.
        calls = inspection['requests']
        if len(calls) == 20:
            del calls[1]
        calls.append(entry)
        if len(calls) == 1:
            self.memory_progress()

    def record_usage(self, result):
        usage = result.get('usage') if isinstance(result, dict) else None
        if not isinstance(usage, dict):
            return
        for field, attr in [('prompt_tokens', 'tokens_in'), ('completion_tokens', 'tokens_out')]:
            value = usage.get(field)
            if type(value) is int and 0 <= value <= 10000000:
                setattr(self, attr, getattr(self, attr) + value)
        cost = usage.get('cost')
        if type(cost) in (int, float) and math.isfinite(cost) and 0 <= cost <= 10000:
            self.cost_usd += cost
            self.cost_reported = True

    def finish_session(self, success):  # NOSONAR (S3776)
        if not self.session_started:
            return
        try:
            info = self.progress.get('inspection', {})
            matched = sum(bool(r.get('action_match')) for r in info.get('results', []))
            if info.get('with_memory'):
                trace('memory_action_matches', matched=matched, selected=self.progress['chunks'])
            if self.progress['write'] == 'pending':
                self.memory_progress(write='skipped')
            elif info.get('attempts', 0) > 1 or matched:
                self.memory_progress()
            outcome = self.outcome or {}
            errors = [] if self.scope_changed else [scrub(value)[:500] for value in outcome.get('errors', [])[:8]]
            checkpoint = (outcome.get('status') == 'partial'
                          and outcome.get('reason') in {'work_budget_exhausted', 'child_pending'})
            waiting = outcome.get('status') in ('blocked', 'partial') and outcome.get('reason') in INPUT_REASONS
            failed = not waiting and (
                outcome.get('status') in {'failed', 'blocked'} or (bool(errors) and not checkpoint)
                or not success and not outcome)
            self.client.timeout = min(MEMORY["timeouts"]["memory_session_finish_seconds"], self.session_request_limit)
            self.client.session_event({'session_id': self.session_id,
                'dataset_name': self.dataset, 'role': self.role,
                'status': 'failed' if failed else 'completed', 'tools': self.tools,
                'outcome': outcome.get('status', 'completed' if success else 'failed'),
                'reason': outcome.get('reason', 'answer_returned' if success else 'execution_error'),
                'errors': errors,
                'model': os.getenv('HARNESS_MODEL', '')[:200],
                'tokens_in': self.tokens_in, 'tokens_out': self.tokens_out,
                'cost_usd': self.cost_usd, 'cost_reported': self.cost_reported,
                'resumed': self.resumed, 'first_action_ms': self.first_action_ms,
                'reused_checks': self.reused_checks, 'corrections': self.corrections,
                'correction_attempts': self.correction_attempts,
                'memories_saved': self.saved_count})
            trace('memory_session_recorded', session_id=self.session_id)
        except Exception as exc:
            trace('memory_session_failed', phase='finish', error_type=type(exc).__name__, error=scrub(str(exc)))

    def capture_failed(self, exc, *, phase='summary'):
        self.memory_progress(write='summary_failed' if phase == 'summary' else 'save_unconfirmed')
        self.warnings.append('Memory capture failed; main task result is unchanged.')
        # The terminal memory failure must remain visible even after a long tool loop.
        if len(self.tools) >= MEMORY['trace_tool_limit']:
            self.tools.pop()
        self.tools.append({'name': 'memory.capture', 'status': 'error', 'output_chars': 0,
                           'error_type': type(exc).__name__, 'phase': phase})

    def _budget(self, requirements):
        limits = MEMORY['recall_top_k'], MEMORY['context_chars']
        if self.role == 'planner' and requirements:
            count, chars = 2, 3000
        elif self.role == 'qa_engineer':
            count, chars = 4, 6000
        elif self.role in {'code_reviewer', 'security_engineer'}:
            count, chars = 5, 10000
        elif self.role in {'backend_engineer', 'frontend_engineer'}:
            count, chars = (4, 6000) if requirements else (6, 12000)
        else:
            return limits
        return min(count, limits[0]), min(chars, limits[1])

    def context(self, seconds: float, *, requirements=None, revision=None, directory=None) -> str:  # NOSONAR (S3776)
        self.directory = directory
        if not self.enabled or seconds < MEMORY["timeouts"]["memory_recall_min_seconds"]:
            return ''
        try:
            self.recall_context = ''
            query = safe_value(self.task)[:MEMORY['query_chars']]
            inspection = {'query': query, 'mode': MEMORY['recall_mode'], 'results': [], 'requests': [], 'attempts': 0,
                          'with_memory': 0, 'context_chars': 0}
            self.memory_progress(read='requesting', inspection=inspection)
            started = time.monotonic()
            # Login, dataset lookup and search share the actual remaining budget.
            self.client.timeout = seconds
            top_k, chars = self._budget(requirements)
            result = self.client.recall(query, self.dataset,
                                       top_k=top_k, timeout_seconds=seconds,
                                       mode=inspection['mode'], details=True, role=self.role)
            if isinstance(result, dict) and 'hits' in result:
                inspection['fallback'] = result.get('fallback')
                result = result['hits']
            inspection['elapsed_ms'] = round((time.monotonic() - started) * 1000)
            prefix = render_prompt('memory/context') + '\n'
            hits = result[:top_k] if isinstance(result, list) else []
            texts = [h['text'] for h in hits if isinstance(h, dict) and isinstance(h.get('text'), str)]
            objects, symbols = _source_evidence(directory, revision or 'HEAD', texts,
                                                seconds - (time.monotonic() - started))
            chunks, results, warming_up = pack_recall(hits, char_limit=chars, revision=revision,
                                                      objects=objects, symbols=symbols)
            inspection['results'] = results
            self.recalled_paths.clear()
            selected = (r for r in results if r['decision'] == 'selected')
            for entry, chunk in zip(selected, chunks, strict=True):
                text = chunk['text'] if isinstance(chunk, dict) else chunk
                for path in set(_project_paths(text)):
                    path = _canonical_path(path)
                    # Ambiguous and flagged references cannot identify a reliable source.
                    self.recalled_paths[path] = None if entry['warnings'] or path in self.recalled_paths else entry
            if chunks:
                self.recall_context = prefix + json.dumps(chunks, ensure_ascii=False)
                inspection['context_chars'] = len(self.recall_context)
            if chunks:
                outcome = 'retrieved'
            elif warming_up:
                outcome = 'warming_up'
            else:
                outcome = 'empty'
            self.tools.append({'name': 'cognee.recall', 'status': 'success',
                               'output_chars': len(json.dumps(result)),
                               'recall_outcome': outcome, 'chunks': len(chunks)})
            self.memory_progress(read=outcome, chunks=len(chunks))
            trace('memory_selection', selected=len(chunks), excluded=len(results) - len(chunks),
                  mode=inspection['mode'], fallback=inspection.get('fallback'),
                  elapsed_ms=inspection['elapsed_ms'], context_chars=inspection['context_chars'])
            trace('memory_recalled', dataset=self.dataset, chunks=len(chunks), outcome=outcome)
            return self.recall_context
        except Exception as exc:
            if self._offline(exc):
                raise NetworkSetupUnavailable('cognee') from None
            self.enabled = False
            self.warnings.append('Project memory recall failed; using current sources and tools.')
            self.tools.append({'name': 'cognee.recall', 'status': 'error', 'output_chars': 0,
                               'error_type': type(exc).__name__})
            self.memory_progress(read='failed', write='skipped')
            trace('memory_recall_failed', dataset=self.dataset, error_type=type(exc).__name__,
                  error=scrub(str(exc))[:500])
        return ''

    def _match_action(self, call_id, name, arguments, failed, report):
        if call_id not in self.memory_calls:
            return
        self.memory_calls.discard(call_id)
        if failed or name not in {'read_file', 'run_checks'} or not isinstance(arguments, dict):
            return
        if name == 'run_checks' and (not isinstance(report, dict) or report.get('exit_code') != 0
                                     or report.get('reused') or report.get('executed') is False):
            return
        paths = arguments.get('command') if name == 'run_checks' else [arguments.get('path')]
        for path in paths if isinstance(paths, list) else ():
            if isinstance(path, str) and (entry := self.recalled_paths.get(self._action_path(path))):
                entry.setdefault('action_match', name)

    def _action_path(self, path):
        path = _canonical_path(path)
        checkout = _canonical_path(self.checkout_directory or '').rstrip('/')
        if checkout and path.startswith(checkout + '/'):
            return path[len(checkout) + 1:]
        return path

    def observe(self, call_id: str, name: str, arguments: dict, output: str) -> None:  # NOSONAR (S3776)
        if not self.enabled:
            return
        is_error = False
        error_code = None
        parsed = None
        try:
            parsed = json.loads(output)
            is_error = bool(parsed.get('isError'))
            error_code = parsed.get('code')
            if name == 'run_checks' and (parsed.get('exit_code') != 0 or parsed.get('timed_out') or parsed.get('error')):
                is_error = True
                error_code = 'check_failed'
        except (ValueError, AttributeError, TypeError):
            pass
        self._match_action(call_id, name, arguments, is_error, parsed)
        if name == 'bash' and (failed := re.match(r'exit_code=(-?[1-9]\d{0,3})(?:\n|$)', output)):
            is_error = True
            error_code = 'exit_code_' + failed[1].replace('-', 'signal_')
        if name == 'run_checks' and isinstance(parsed, dict) and parsed.get('reused') is True:
            self.reused_checks += 1
        elif not is_error and self.first_action_ms is None and name in {'read_file', 'run_checks', 'bash', 'write_file'}:
            if not (isinstance(parsed, dict) and parsed.get('executed') is False):
                self.first_action_ms = round((time.perf_counter() - self.started_at) * 1000)
        if len(self.tools) < MEMORY["trace_tool_limit"]:
            self.tools.append({'name': name[:200], 'status': 'error' if is_error else 'success',
                               'output_chars': len(output)})
        if name == 'mcp__cognee__recall':
            self.memory_progress(tool_read='failed' if is_error else 'returned')
        if name.startswith('mcp__cognee__'):
            return
        if is_error:
            if not isinstance(error_code, str) or not re.fullmatch(r'[a-z][a-z0-9_]{2,62}', error_code):
                return
            output = f'{name[:100]} failed with {error_code}'
        self.evidence[call_id] = scrub(output)[:RUNTIME["limits"]["tool_evidence_chars"]]
        inspection = arguments.get('kind') if name == 'project_inspect' else None
        if inspection == 'holmes' or name in {'delegate_task', 'delegate_plan', 'await_tasks'}:
            source_type = 'analysis'
        elif is_error:
            source_type = 'error'
        else:
            source_type = 'observation'
        self.evidence_sources[call_id] = {
            'tool': name[:200], 'observed_at': datetime.now(timezone.utc).isoformat(),
            'source_type': source_type,
        }
        if (name == 'run_checks' and isinstance(parsed, dict) and not parsed.get('reused')
                and re.fullmatch('[a-f0-9]{40}', str(parsed.get('revision')))
                and parsed.get('revision_after') == parsed['revision']
                and parsed.get('dirty') == parsed.get('dirty_after') == 0):
            self.evidence_sources[call_id]['revision'] = parsed['revision']
        if isinstance(inspection, str):
            self.evidence_sources[call_id]['inspection_kind'] = inspection[:64]
        while len(self.evidence) > RUNTIME["limits"]["tool_evidence_count"] + 1:
            oldest = next(key for key in self.evidence if key != 'user')
            del self.evidence[oldest]
            del self.evidence_sources[oldest]

    def summary_messages(self, answer: str, *, task_status: str = 'completed') -> list[dict]:
        return [
            {'role': 'system', 'content':
             render_prompt('memory/extract', max_memories=MEMORY["max_memories"])},
            {'role': 'user', 'content': json.dumps({
                'project': self.dataset, 'agent_role': self.role, 'task_status': task_status,
                'task': self.task, 'answer': scrub(answer)[:MEMORY["answer_chars"]],
                'evidence': self.evidence, 'evidence_sources': self.evidence_sources}, ensure_ascii=False)},
        ]

    def save(self, result: dict, *, task_status: str = 'completed') -> int:
        if self.scope_changed:
            return 0
        accepted = []
        seen = set()
        items = result.get('memories', [])
        if not isinstance(items, list):
            return 0
        for item in items[:MEMORY["max_memories"]]:
            if not isinstance(item, dict):
                continue
            kind, source = item.get('kind'), item.get('source')
            text, quote = item.get('text'), item.get('quote')
            if (kind not in {'decision', 'constraint', 'fact', 'fix', 'check', 'failure', 'rule'}
                    or not isinstance(source, str) or source not in self.evidence or not isinstance(text, str)
                    or not text.strip() or len(text) > MEMORY["text_chars"] or not isinstance(quote, str)
                    or not quote.strip() or len(quote) > MEMORY["quote_chars"] or quote not in self.evidence[source]
                    or (source == 'user' and kind not in {'decision', 'constraint'})):
                continue
            if task_status != 'completed' and source != 'user' and kind not in {'fix', 'failure'}:
                continue
            provenance = self.evidence_sources[source]
            if provenance['source_type'] == 'analysis' or (provenance['source_type'] == 'error' and kind != 'failure'):
                continue
            clean_text, clean_quote = scrub(text), scrub(quote)
            if '[REDACTED]' in clean_text or '[REDACTED]' in clean_quote:
                continue
            if clean_text.strip() in seen:
                continue
            seen.add(clean_text.strip())
            accepted.append({'kind': kind, 'text': clean_text, 'source': source,
                             'evidence_quote': clean_quote, 'provenance': provenance})
        if accepted:
            references = list(dict.fromkeys(ref.rstrip('.,;:!?') for ref in
                re.findall(r'https://github\.com/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+'
                           r'(?:[/?#][^\s)\\\]"<>`*]*)?', self.task)))
            record = {'project': self.dataset, 'task_status': task_status, 'recorded_at': datetime.now(timezone.utc).isoformat(),
                      'agent_role': self.role, 'agent_model': os.getenv('HARNESS_MODEL', ''), 'references': references,
                      'trust': 'agent-derived historical notes; verify current sources', 'memories': accepted}
            objects, symbols = _source_evidence(self.directory, 'HEAD', [item['text'] for item in accepted], 2)
            if objects:
                record['source_blobs'] = {path: oid for path, oid in objects.items() if oid}
            if symbols:
                record['source_symbols'] = {key: value[0] for key, value in symbols.items()}
            self.memory_progress(write='saving', notes=[{'kind': item['kind'], 'text': item['text']}
                                                        for item in accepted])
            response = self.client.remember(json.dumps(record, ensure_ascii=False), self.dataset)
            if isinstance(response, dict) and response.get('status') in {'failed', 'errored'}:
                raise RuntimeError('Cognee rejected the memory document')
            self.memory_progress(write='accepted')
            if len(self.tools) < MEMORY["trace_tool_limit"]:
                self.tools.append({'name': 'cognee.remember', 'status': 'success', 'output_chars': 0})
        else:
            self.memory_progress(write='nothing_durable')
        self.saved_count = len(accepted)
        trace('memory_saved' if accepted else 'memory_skipped', dataset=self.dataset,
              count=len(accepted), reason='durable_evidence' if accepted else 'nothing_durable')
        return len(accepted)
