"""Bounded, project-scoped recall and evidence-backed memory capture per turn."""

from datetime import datetime, timezone
import hashlib
import json
import math
import uuid
import os
import re
import sys

from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import MEMORY, RUNTIME
from popot_agents.tools import safe_tool_env
from popot_agents.progress import trace_event, redact_text as scrub
from .cognee_memory import CogneeMemory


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


class TurnMemory:
    def __init__(self, role: dict, messages: list[dict], *, client=None, session_request_limit=float('inf')):
        env = safe_tool_env()
        self.dataset = project_dataset(messages, default=role.get('memory_project'))
        self.task = scrub(next((m['content'] for m in reversed(messages) if m.get('role') == 'user'), ''))[:MEMORY["task_chars"]]
        self.evidence = {'user': self.task}
        self.evidence_sources = {'user': {'source_type': 'user'}}
        self.enabled = bool(self.dataset and 'cognee' in role.get('mcpServers', {})
                            and env.get('COGNEE_PASSWORD'))
        self.client = None
        chat_id = os.getenv('HARNESS_CHAT_ID', '')
        chat_id = chat_id if re.fullmatch(r'[0-9a-f]{16}', chat_id) else 'standalone'
        self.session_id = 'popot-' + chat_id + '-' + uuid.uuid4().hex[:16]
        self.role = role.get('name', 'agent')
        if not isinstance(self.role, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', self.role):
            self.role = 'agent'
        self.tools = []
        self.tokens_in = self.tokens_out = 0
        self.cost_usd = 0.0
        self.cost_reported = False
        self.saved_count = 0
        self.session_started = False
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

    def start_session(self):
        if not self.enabled:
            return
        try:
            self.client.timeout = min(MEMORY["timeouts"]["memory_session_start_seconds"], self.session_request_limit)
            self.client.session_event({'session_id': self.session_id,
                'dataset_name': self.dataset, 'role': self.role, 'status': 'running'})
            self.session_started = True
        except Exception as exc:
            self.enabled = False
            self.warnings.append('Project memory is unavailable; main work continues without memory.')
            trace('memory_session_failed', phase='start', error_type=type(exc).__name__, error=scrub(str(exc)))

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

    def finish_session(self, success):
        if not self.session_started:
            return
        try:
            outcome = self.outcome or {}
            errors = [scrub(value)[:500] for value in outcome.get('errors', [])[:8]]
            checkpoint = (outcome.get('status') == 'partial'
                          and outcome.get('reason') in {'work_budget_exhausted', 'child_pending'})
            failed = (outcome.get('status') in {'failed', 'blocked'} or (bool(errors) and not checkpoint)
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
                'memories_saved': self.saved_count})
            trace('memory_session_recorded', session_id=self.session_id)
        except Exception as exc:
            trace('memory_session_failed', phase='finish', error_type=type(exc).__name__, error=scrub(str(exc)))

    def capture_failed(self, exc, *, phase='summary'):
        self.warnings.append('Memory capture failed; main task result is unchanged.')
        # The terminal memory failure must remain visible even after a long tool loop.
        if len(self.tools) >= MEMORY['trace_tool_limit']:
            self.tools.pop()
        self.tools.append({'name': 'memory.capture', 'status': 'error', 'output_chars': 0,
                           'error_type': type(exc).__name__, 'phase': phase})

    def context(self, seconds: float) -> str:
        if not self.enabled or seconds < MEMORY["timeouts"]["memory_recall_min_seconds"]:
            return ''
        try:
            # Login, dataset lookup and search share the actual remaining budget.
            self.client.timeout = seconds
            result = self.client.recall(self.task[:MEMORY["query_chars"]], self.dataset,
                                       top_k=MEMORY["recall_top_k"], timeout_seconds=seconds)
            chunks = []
            warming_up = False
            for item in (result if isinstance(result, list) else []):
                if not isinstance(item, dict) or not isinstance(item.get('text'), str):
                    continue
                if item.get('status') == 'memory_warming_up':
                    warming_up = True
                    continue
                if item.get('source') == 'system' or not item['text'].strip():
                    continue
                text = item['text']
                raw = item.get('raw')
                metadata = raw.get('external_metadata') if isinstance(raw, dict) else None
                try:
                    metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
                except ValueError:
                    metadata = None
                memory = metadata.get('popot_memory') if isinstance(metadata, dict) else None
                record = memory.get('record') if isinstance(memory, dict) else None
                if isinstance(record, dict):
                    text = json.dumps({'text': text, 'provenance': record}, ensure_ascii=False)
                chunks.append(scrub(text)[:MEMORY["chunk_chars"]])
            outcome = 'useful' if chunks else 'warming_up' if warming_up else 'empty'
            self.tools.append({'name': 'cognee.recall', 'status': 'success',
                               'output_chars': len(json.dumps(result)),
                               'recall_outcome': outcome, 'chunks': len(chunks)})
            trace('memory_recalled', dataset=self.dataset, chunks=len(chunks), outcome=outcome)
            if chunks:
                return (render_prompt('memory/context') + '\n'
                        + json.dumps(chunks, ensure_ascii=False)[:MEMORY["context_chars"]])
        except Exception as exc:
            self.enabled = False
            self.warnings.append('Project memory recall failed; using current sources and tools.')
            self.tools.append({'name': 'cognee.recall', 'status': 'error', 'output_chars': 0,
                               'error_type': type(exc).__name__})
            trace('memory_recall_failed', dataset=self.dataset, error_type=type(exc).__name__,
                  error=scrub(str(exc))[:500])
        return ''

    def observe(self, call_id: str, name: str, arguments: dict, output: str) -> None:
        if not self.enabled:
            return
        is_error = False
        try:
            is_error = bool(json.loads(output).get('isError'))
        except (ValueError, AttributeError, TypeError):
            pass
        if len(self.tools) < MEMORY["trace_tool_limit"]:
            self.tools.append({'name': name[:200], 'status': 'error' if is_error else 'success',
                               'output_chars': len(output)})
        if name.startswith('mcp__cognee__') or is_error:
            return
        self.evidence[call_id] = scrub(output)[:RUNTIME["limits"]["tool_evidence_chars"]]
        inspection = arguments.get('kind') if name == 'project_inspect' else None
        self.evidence_sources[call_id] = {
            'tool': name[:200], 'observed_at': datetime.now(timezone.utc).isoformat(),
            'source_type': 'analysis' if inspection == 'holmes' else 'observation',
        }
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
                'project': self.dataset, 'task_status': task_status, 'task': self.task, 'answer': scrub(answer)[:MEMORY["answer_chars"]],
                'evidence': self.evidence, 'evidence_sources': self.evidence_sources}, ensure_ascii=False)},
        ]

    def save(self, result: dict, *, task_status: str = 'completed') -> int:
        accepted = []
        items = result.get('memories', [])
        if not isinstance(items, list):
            return 0
        for item in items[:MEMORY["max_memories"]]:
            if not isinstance(item, dict):
                continue
            kind, source = item.get('kind'), item.get('source')
            text, quote = item.get('text'), item.get('quote')
            if (kind not in {'decision', 'constraint', 'fact', 'fix', 'check'}
                    or not isinstance(source, str) or source not in self.evidence or not isinstance(text, str)
                    or not text.strip() or len(text) > MEMORY["text_chars"] or not isinstance(quote, str)
                    or not quote.strip() or len(quote) > MEMORY["quote_chars"] or quote not in self.evidence[source]
                    or (source == 'user' and kind not in {'decision', 'constraint'})):
                continue
            provenance = self.evidence_sources[source]
            if provenance['source_type'] == 'analysis':
                continue
            clean_text, clean_quote = scrub(text), scrub(quote)
            if '[REDACTED]' in clean_text or '[REDACTED]' in clean_quote:
                continue
            accepted.append({'kind': kind, 'text': clean_text, 'source': source,
                             'evidence_quote': clean_quote, 'provenance': provenance})
        if accepted:
            references = list(dict.fromkeys(ref.rstrip('.,;:!?') for ref in
                re.findall(r'https://github\.com/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+'
                           r'(?:[/?#][^\s)\\\]"<>`*]*)?', self.task)))
            record = {'project': self.dataset, 'task_status': task_status, 'recorded_at': datetime.now(timezone.utc).isoformat(),
                      'agent_model': os.getenv('HARNESS_MODEL', ''), 'references': references,
                      'trust': 'agent-derived historical notes; verify current sources', 'memories': accepted}
            self.client.remember(json.dumps(record, ensure_ascii=False), self.dataset)
            if len(self.tools) < MEMORY["trace_tool_limit"]:
                self.tools.append({'name': 'cognee.remember', 'status': 'success', 'output_chars': 0})
        self.saved_count = len(accepted)
        trace('memory_saved' if accepted else 'memory_skipped', dataset=self.dataset,
              count=len(accepted), reason='durable_evidence' if accepted else 'nothing_durable')
        return len(accepted)
