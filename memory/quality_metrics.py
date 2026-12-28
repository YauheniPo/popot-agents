"""Aggregate completed AX turns in the single Cognee worker. No free-text labels."""
from collections import Counter


if __package__:
    from .turn_status import WAITING
else:
    from turn_status import WAITING


def _waiting(payload):
    return payload.outcome in ('blocked', 'partial') and getattr(payload, 'reason', '') in WAITING


MODES = ('CHUNKS', 'GRAPH_COMPLETION', 'HYBRID')


class MemoryMetrics:
    def __init__(self):
        self.counts = Counter()
        for metric, label, values in [
            ('selected', 'source', ['chunks', 'graph', 'both', 'lexical', 'chunks+lexical', 'graph+lexical', 'all']),
            ('fallback', 'reason', ['graph_timeout', 'chunks_timeout', 'graph_empty', 'chunks_empty',
                                    'graph_error', 'chunks_error', 'lexical_error', 'lexical_timeout']),
            ('recalls', 'status', ['retrieved', 'useful', 'empty', 'warming_up', 'failed']),
            ('action_matches', 'status', ['read_file', 'run_checks', 'unknown']),
            ('records', 'decision', ['selected', 'context_limit', 'record_limit', 'duplicate', 'revision_mismatch']),
            ('candidates', 'decision', ['kept', 'excluded']),
            ('requests', 'context', ['included', 'absent']),
            ('feedback', 'status', ['completed', 'failed', 'skipped', 'disabled']),
            ('writes', 'status', ['accepted', 'summary_failed', 'save_unconfirmed', 'skipped',
                                  'nothing_durable', 'insufficient_time', 'unknown']),
            ('turns', 'status', ['completed', 'other']),
        ]:
            for value in values:
                self.counts[f'{metric}_total{{{label}="{value}"}}'] = 0
        for mode in MODES:
            for name in ('turns', 'eligible', 'included', 'completed', 'failed', 'tokens', 'repeats', 'seconds', 'timed'):
                self.counts[f'mode_{name}_total{{mode="{mode}"}}'] = 0
        for stage in ('global_context_index', 'build_truth_subspace'):
            for status in ('completed', 'already_completed', 'skipped', 'errored'):
                self.counts[f'index_build_total{{stage="{stage}",status="{status}"}}'] = 0
        for channel in ('chunks', 'graph', 'lexical', 'index', 'multilingual'):
            for name in ('requests', 'seconds', 'nonempty', 'errors'):
                self.counts[f'channel_{name}_total{{channel="{channel}"}}'] = 0
        self.bounds = (0.1, 0.5, 1, 2, 5, 10, 20, 40, '+Inf')
        for bound in self.bounds:
            self.counts[f'recall_seconds_bucket{{le="{bound}"}}'] = 0
        for key in ('recall_seconds_count', 'recall_seconds_sum', 'context_chars_total',
                    'saved_notes_total', 'repeated_errors_total', 'review_flags_total',
                    'reused_checks_total', 'correction_attempts_total', 'corrections_total',
                    'resumes_total', 'resumes_completed_total', 'resume_actions_total',
                    'resume_action_seconds_total', 'cost_usd_total', 'priced_turns_total'):
            self.counts[key] = 0

    def add(self, key, amount=1):
        if key in self.counts:
            self.counts[key] += amount

    def feedback(self, status):
        self.add(f'feedback_total{{status="{status}"}}')

    def candidates(self, total, kept):
        self.add('candidates_total{decision="kept"}', kept)
        self.add('candidates_total{decision="excluded"}', total - kept)

    def channel(self, name, elapsed, count, failed):
        self.add(f'channel_requests_total{{channel="{name}"}}')
        self.add(f'channel_seconds_total{{channel="{name}"}}', elapsed)
        self.add(f'channel_nonempty_total{{channel="{name}"}}', int(count > 0))
        self.add(f'channel_errors_total{{channel="{name}"}}', int(failed))

    def retrieval(self, payload, info, read):
        mode = info.get('mode')
        if mode not in MODES:
            return
        values = {'turns': 1, 'eligible': int(not _waiting(payload)), 'included': int(info['with_memory'] > 0),
                  'completed': int(payload.outcome == 'completed'), 'failed': int(read == 'failed'),
                  'tokens': payload.tokens_in + payload.tokens_out,
                  'repeats': len(payload.errors) - len(set(payload.errors))}
        if info.get('elapsed_ms') is not None:
            values.update(seconds=info['elapsed_ms'] / 1000, timed=1)
        for name, value in values.items():
            self.add(f'mode_{name}_total{{mode="{mode}"}}', value)
        self.add(f'fallback_total{{reason="{info.get("fallback")}"}}')
        for result in info['results']:
            if result['decision'] == 'selected':
                self.add(f'selected_total{{source="{result.get("retrieval")}"}}')

    def agent(self, payload):
        self.add('reused_checks_total', payload.reused_checks)
        self.add('correction_attempts_total', payload.correction_attempts)
        self.add('corrections_total', payload.corrections)
        if payload.resumed and not _waiting(payload):
            self.add('resumes_total')
            self.add('resumes_completed_total', int(payload.outcome == 'completed'))
            if payload.first_action_ms is not None:
                self.add('resume_actions_total')
                self.add('resume_action_seconds_total', payload.first_action_ms / 1000)
        if payload.cost_reported:
            self.add('priced_turns_total')
            self.add('cost_usd_total', payload.cost_usd)

    def turn(self, payload, snapshot):  # NOSONAR (S3776)
        info = snapshot.get('inspection')
        if not info or snapshot['read'] in ('pending', 'requesting'):
            return
        self.retrieval(payload, info, snapshot['read'])
        self.add(f'recalls_total{{status="{snapshot["read"]}"}}')
        write = snapshot['write']
        if write in ('pending', 'summarizing', 'saving'):
            write = 'unknown'
        self.add(f'writes_total{{status="{write}"}}')
        self.add('saved_notes_total', payload.memories_saved)
        for record in info['results']:
            self.add(f'records_total{{decision="{record["decision"]}"}}')
            if record['decision'] == 'selected' and info['with_memory']:
                match = record.get('action_match')
                status = match if match in ('read_file', 'run_checks') else 'unknown'
                self.add(f'action_matches_total{{status="{status}"}}')
            self.add('review_flags_total', int(bool(record.get('warnings'))))
        included = info['with_memory']
        self.add('requests_total{context="included"}', included)
        self.add('requests_total{context="absent"}', max(0, info['attempts'] - included))
        if included:
            self.add('context_chars_total', info['context_chars'] * included)
            status = 'completed' if payload.outcome == 'completed' else 'other'
            if not _waiting(payload):
                self.add(f'turns_total{{status="{status}"}}')
        self.add('repeated_errors_total', len(payload.errors) - len(set(payload.errors)))
        if info.get('elapsed_ms') is not None:
            seconds = info['elapsed_ms'] / 1000
            self.add('recall_seconds_sum', seconds)
            self.add('recall_seconds_count')
            for bound in self.bounds:
                if seconds <= float(bound):
                    self.add(f'recall_seconds_bucket{{le="{bound}"}}')

    def render(self):
        return '# TYPE popot_memory_recall_seconds histogram\n' + ''.join(
            f'popot_memory_{key} {count}\n' for key, count in self.counts.items())


metrics = MemoryMetrics()
