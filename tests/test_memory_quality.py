"""Public memory observations and synthetic quality evaluation."""
from types import SimpleNamespace


def test_prometheus_counts_finished_turns_without_record_contents():
    from memory.quality_metrics import MemoryMetrics
    from ax_local.cluster.memory_dashboard import dashboard

    metrics = MemoryMetrics()
    stats = {'read':'useful','write':'accepted','inspection':{'elapsed_ms':130, 'context_chars':480,
             'attempts':3,'with_memory':2, 'query':'Private task',
             'results':[{'decision':'selected'}, {'decision':'context_limit'}, {'decision':'duplicate'}]}}
    metrics.turn(SimpleNamespace(outcome='completed', memories_saved=1, errors=[]), stats)
    metrics.feedback('completed')
    report = metrics.render()
    assert 'popot_memory_records_total{decision="selected"} 1' in report
    assert 'popot_memory_requests_total{context="included"} 2' in report
    assert 'popot_memory_feedback_total{status="completed"} 1' in report
    assert 'popot_memory_recall_seconds_bucket{le="0.5"} 1' in report
    assert 'Private task' not in report
    assert dashboard()['uid'] == 'popot-memory'


def test_synthetic_search_scores_rank_and_checks_identical_paired_questions():
    from evals.memory_quality import evaluate, CASES, DISTRACTORS

    requests = []
    def answer(messages):
        requests.append(messages)
        return {'answer': 'unknown', 'elapsed_ms': 10}

    def recall(query):
        best = next(fact for question, fact, _ in CASES if query == question)
        return [{'text': DISTRACTORS[0]}, {'text': best}, {'text': best}]

    report = evaluate(recall, answer)
    assert report['recall@3'] == 1
    assert report['precision@3'] == 1 / 3
    assert report['mrr'] == 0.5
    assert len(requests) == 2 * len(CASES)
    for left, right in zip(requests[::2], requests[1::2]):
        assert left[-1] == right[-1]
        assert abs(len(left) - len(right)) == 1
    assert all(not row['correct'] for row in report['runs'])


def test_dashboard_tracks_inventory_and_changes_separately():
    from ax_local.cluster.memory_dashboard import dashboard

    panels = dashboard()['panels']
    assert len({panel['id'] for panel in panels}) == len(panels)
    queries = ' '.join(t['expr'] for panel in panels for t in panel['targets'])
    for metric in ('inventory_documents', 'inventory_notes', 'graph_nodes', 'document_changes_total',
                   'unreplaced_documents', 'corrections_total', 'inventory_seconds'):
        assert 'popot_health_' + metric in queries


def test_retrieval_metrics_count_real_inclusions_and_bound_labels():
    from memory.quality_metrics import MemoryMetrics
    from ax_local.cluster.memory_dashboard import dashboard

    metrics = MemoryMetrics()
    stats = {'read': 'useful', 'write': 'accepted', 'inspection': {
        'mode': 'HYBRID', 'fallback': 'graph_timeout', 'elapsed_ms': 100, 'context_chars': 90,
        'attempts': 1, 'with_memory': 1, 'results': [
            {'decision': 'selected', 'retrieval': 'chunks'}, {'decision': 'context_limit', 'retrieval': 'graph'}]}}
    payload = SimpleNamespace(tokens_in=300, tokens_out=15, outcome='blocked', memories_saved=0,
                              errors=['private task', 'private task'])
    metrics.turn(payload, stats)
    stats['inspection']['mode'] = 'private task'
    metrics.turn(payload, stats)
    report = metrics.render()
    assert 'popot_memory_mode_turns_total{mode="HYBRID"} 1\n' in report
    assert 'popot_memory_mode_tokens_total{mode="HYBRID"} 315\n' in report
    assert 'popot_memory_mode_repeats_total{mode="HYBRID"} 1\n' in report
    assert 'popot_memory_mode_included_total{mode="HYBRID"} 1\n' in report
    assert 'popot_memory_selected_total{source="graph"} 0\n' in report
    assert 'popot_memory_selected_total{source="chunks"} 1\n' in report
    assert 'popot_memory_fallback_total{reason="graph_timeout"} 1\n' in report
    assert 'private task' not in report
    queries = str(dashboard()['panels'])
    for metric in ('mode_turns', 'mode_tokens', 'mode_repeats', 'mode_included', 'selected', 'fallback'):
        assert f'popot_memory_{metric}_total' in queries


def test_compare_uses_same_synthetic_corpus_and_excludes_metadata_from_answers():
    from evals.memory_quality import COMPARISON_CASES, compare

    class Search:
        def recall(self, query, dataset, *, mode, **kwargs):
            fact = next(f for q, f, _ in COMPARISON_CASES if q == query)
            return {'hits': [{'text': fact, 'raw': {'external_metadata': {
                'popot_memory': {'record': {'private': 'private note'}}}}}], 'fallback': None}

    calls = []
    def answer(messages):
        calls.append(messages)
        return {'answer': COMPARISON_CASES[0][2] if len(messages) == 3 else 'UNKNOWN'}

    result = compare(Search(), answer)
    assert len(calls) == 4
    assert 'private note' not in str(calls)
    assert [row['correct'] for row in result['runs']] == [False, True, True, True]
    assert all(m['recall@3'] == 1 for m in result['modes'].values())


def test_weekly_comparison_reserves_budget_before_first_call_and_keeps_failures(tmp_path):
    import json

    import pytest

    from evals.memory_quality import CASES, weekly

    calls = []

    def answer(messages):
        calls.append(messages)
        return {'answer': next((code for query, _, code in CASES if query == messages[-1]['content']), '')
                if len(messages) == 3 else 'UNKNOWN'}

    def recall(query):
        return [{'text': next(f for q, f, _ in CASES if q == query)}]

    def timeout(messages):
        raise TimeoutError

    first = weekly(tmp_path, '2026-W50', recall, answer)
    assert first['accuracy_delta'] == 1
    assert len(calls) == 4
    assert weekly(tmp_path, '2026-W50', recall, answer) is None
    assert len(calls) == 4
    assert json.loads((tmp_path / '2026-W50.json').read_text()) == first
    with pytest.raises(TimeoutError):
        weekly(tmp_path, '2026-W51', recall, timeout)
    assert weekly(tmp_path, '2026-W51', recall, answer) is None
    assert len(calls) == 4
    assert json.loads((tmp_path / '2026-W51.json').read_text())['status'] == 'failed'


def test_dashboard_compares_review_loss_with_delivery_to_model():
    from ax_local.cluster.memory_dashboard import dashboard
    from memory.quality_metrics import MemoryMetrics

    metrics = MemoryMetrics()
    metrics.candidates(20, 2)
    assert 'popot_memory_candidates_total{decision="kept"} 2\n' in metrics.render()
    assert 'popot_memory_candidates_total{decision="excluded"} 18\n' in metrics.render()
    queries = [target['expr'] for panel in dashboard()['panels'] for target in panel['targets']]
    assert any('decision="excluded"' in query and query.count('popot_memory_candidates_total') == 2
               for query in queries)
    assert any('by(context)' in query and 'popot_memory_requests_total[1h]' in query for query in queries)
