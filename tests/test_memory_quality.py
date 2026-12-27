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


def test_memory_action_counts_are_bounded_and_exclude_unseen_records():
    from memory.quality_metrics import MemoryMetrics
    from ax_local.cluster.memory_dashboard import dashboard

    metrics = MemoryMetrics()
    info = {'with_memory':1, 'attempts':1, 'context_chars':200, 'results':[
        {'decision':'selected', 'action_match':'read_file'}, {'decision':'selected'},
        {'decision':'duplicate', 'action_match':'run_checks'}]}
    payload = SimpleNamespace(outcome='completed', memories_saved=0, errors=[])
    metrics.turn(payload, {'read':'retrieved', 'write':'skipped', 'inspection':info})
    info['with_memory'] = 0
    metrics.turn(payload, {'read':'retrieved', 'write':'skipped', 'inspection':info})
    assert 'popot_memory_action_matches_total{status="read_file"} 1\n' in metrics.render()
    assert 'popot_memory_action_matches_total{status="unknown"} 1\n' in metrics.render()
    assert 'popot_memory_action_matches_total{status="run_checks"} 0\n' in metrics.render()
    assert 'popot_memory_action_matches_total' in str(dashboard())


def test_agent_metrics_are_bounded_and_do_not_infer_cost_or_first_action():
    from memory.quality_metrics import MemoryMetrics
    from ax_local.cluster.memory_dashboard import dashboard

    metrics = MemoryMetrics()
    payload = SimpleNamespace(outcome='completed', resumed=True, reused_checks=1, corrections=2,
                              correction_attempts=3, first_action_ms=250, cost_reported=True, cost_usd=0.01)
    metrics.agent(payload)
    metrics.agent(SimpleNamespace(outcome='completed', resumed=False, reused_checks=0, corrections=0, correction_attempts=0, first_action_ms=None, cost_reported=False, cost_usd=0.0))
    metrics.agent(SimpleNamespace(outcome='partial', resumed=True, first_action_ms=None, cost_reported=False,
                                  cost_usd=999, reused_checks=0, corrections=0, correction_attempts=0))
    report = metrics.render()
    panels = str(dashboard())
    for metric, value in [('reused_checks', 1), ('corrections', 2), ('correction_attempts', 3),
                          ('resumes', 2), ('resumes_completed', 1), ('resume_action_seconds', 0.25),
                          ('resume_actions', 1), ('cost_usd', 0.01), ('priced_turns', 1)]:
        key = 'popot_memory_' + metric + '_total'
        assert f'{key} {value}\n' in report
        assert key in panels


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
    assert report['paired_effect'] == {'helped':0, 'hurt':0, 'unchanged':len(CASES)}


def test_dashboard_tracks_inventory_and_changes_separately():
    from ax_local.cluster.memory_dashboard import dashboard

    panels = dashboard()['panels']
    assert len({panel['id'] for panel in panels}) == len(panels)
    queries = ' '.join(t['expr'] for panel in panels for t in panel['targets'])
    for metric in ('inventory_documents', 'inventory_notes', 'graph_nodes', 'document_changes_total',
                   'unreplaced_documents', 'corrections_total', 'inventory_seconds'):
        assert 'popot_health_' + metric in queries


def test_paired_effect_uses_context_flag_in_both_trial_orders():
    from evals.memory_quality import evaluate, CASES

    def recall(question):
        return [{'text':next(text for q, text, _ in CASES if q == question)}]

    def answer(messages):
        question = messages[-1]['content']
        expected = next(value for q, _, value in CASES if q == question)
        correct = (len(messages) == 3) == (question == CASES[0][0])
        return {'answer': expected if correct else 'unknown'}

    assert evaluate(recall, answer)['paired_effect'] == {'helped':1, 'hurt':1, 'unchanged':0}
    assert evaluate(recall)['paired_effect'] is None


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
