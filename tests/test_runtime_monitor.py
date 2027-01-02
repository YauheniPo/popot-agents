"""Runtime monitoring uses only completed AX traces from the configured project."""
import json
import sqlite3
import unittest

from evals.runtime_monitor import collect, report, selection

NOW = 1_800_000_000


def database():
    db = sqlite3.connect(':memory:')
    db.executescript("""
        CREATE TABLE projects (id INTEGER, name TEXT, deleted_at TEXT);
        INSERT INTO projects VALUES (1,'popot-runtime',NULL),(2,'popot-evals',NULL),(3,'popot-runtime-legacy',NULL);
        CREATE TABLE traces (id INTEGER, project_rowid INTEGER, trace_id TEXT, last_span_ingested_at TEXT);
        CREATE TABLE spans (id INTEGER PRIMARY KEY, trace_rowid INTEGER, span_id TEXT, parent_id TEXT,
            span_kind TEXT, name TEXT, start_time TEXT, end_time TEXT, status_code TEXT, attributes TEXT, events TEXT);
        CREATE TABLE span_annotations (span_rowid INTEGER, name TEXT, score REAL, explanation TEXT, metadata TEXT);
    """)
    return db


def span(db, i, kind='AGENT', duration=10, end=NOW-90, parent=None, project=1, **attrs):
    db.execute("INSERT INTO traces SELECT ?,?,?,datetime(?,'unixepoch') WHERE NOT EXISTS (SELECT 1 FROM traces WHERE id=?)",
               (i, project, f'{i:032x}', end, i))
    popot = {'role': 'planner', 'worker_origin': 'delegation' if parent else 'direct', 'outcome': 'completed'}
    popot.update(attrs.pop('popot', {}))
    sid = db.execute('SELECT COUNT(*) + 1 FROM spans').fetchone()[0]
    return db.execute("""INSERT INTO spans VALUES (NULL,?,?,?,?,?,datetime(?,'unixepoch'),datetime(?,'unixepoch'),?,?,?)""",
                      (i, f'{sid:016x}', parent, kind, kind, end-duration, end, attrs.pop('status', 'OK'),
                       json.dumps({'popot': popot, **attrs}), json.dumps(attrs.pop('events', [])))).lastrowid


class RuntimeMonitorTests(unittest.TestCase):
    def setUp(self):
        self.db = database()
        self.addCleanup(self.db.close)

    def test_isolation_completed_and_late_spans(self):
        for i in [1, 2, 3]:
            span(self.db, i, project=i)
        span(self.db, 4, 'LLM', parent='pending')
        span(self.db, 5, popot={'worker_origin': 'schedule'})
        data = collect(self.db, NOW, {})
        self.assertEqual(report(data, NOW)['count'], 1)
        self.assertEqual(report(data, NOW, origin='schedule')['count'], 1)
        span(self.db, 4)
        self.db.execute("UPDATE traces SET last_span_ingested_at=datetime(?,'unixepoch') WHERE id=4", (NOW-10,))
        fresh = collect(self.db, NOW, data)
        self.assertEqual(report(fresh, NOW)['count'], 2)
        self.db.execute('DELETE FROM traces WHERE id=1')
        self.assertEqual(report(collect(self.db, NOW, fresh), NOW)['count'], 1)

    def test_children_usage_errors_wait_repeats_and_no_payload_leak(self):
        events = [{'name': 'model_request', 'attributes': {'popot.event.value': json.dumps({'attempt': i})}}
                  for i in [1, 2]] + [{'name': 'model_timeout'}]
        span(self.db, 1, duration=350, events=events)
        span(self.db, 1, parent='root')
        for s in ['OK', 'ERROR']:
            span(self.db, 1, 'LLM', parent='root', status=s,
                 llm={'model_name': 'a', 'token_count': {'total': 10}, 'cost': {'total': .2}})
        for i in range(5):
            span(self.db, 1, 'TOOL', parent='root', duration=1, end=NOW-200+i, tool={'name': 'bash'},
                 input={'value': '{"cmd":"private-evidence"}'}, output={'value': f'exit_code={int(i == 1)}\n'})
        for i in range(2):
            span(self.db, 1, 'TOOL', parent='root', duration=10, end=NOW-100+i, tool={'name': 'await_tasks'})
        result = report(collect(self.db, NOW, {}), NOW)
        for key, value in dict(duration=350, llm_latency=10, tool_latency=10, children=1, wait=11,
                               tool_calls=7, commands=5, failed_commands=1, errors=1, steps=1, retries=1,
                               timeouts=1, repeated=4, consecutive=5, tokens=20, cost=.4).items():
            self.assertEqual(result['metrics'][key]['p95'], value, key)
        self.assertEqual(result['affected'], 1)
        self.assertIn('loop', result['anomalies'][0]['reasons'])
        self.assertNotIn('private-evidence', json.dumps(result))

    def test_partial_usage_and_quality_are_unknown(self):
        span(self.db, 1)
        for llm in [{'token_count': {'total': 10}}, {}]:
            span(self.db, 1, 'LLM', parent='root', llm=llm)
        metrics = report(collect(self.db, NOW, {}), NOW)['metrics']
        for key in ['tokens', 'cost', 'steps', 'task_completion', 'judge_cost']:
            self.assertEqual(metrics[key]['n'], 0, key)
            self.assertIsNone(metrics[key]['p95'], key)

    def test_comparison_uses_raw_samples_in_disjoint_windows_and_matching_group(self):
        for i in range(1, 21):
            span(self.db, i, duration=i, end=NOW-90000)
            span(self.db, i, 'LLM', parent='root', end=NOW-90000, llm={'model_name': 'a', 'token_count': {'total': 10}})
        for i in range(21, 41):
            span(self.db, i, duration=650, end=NOW-1000)
            span(self.db, i, 'LLM', parent='root', end=NOW-1000, llm={'model_name': 'a', 'token_count': {'total': 31}})
        result = report(collect(self.db, NOW, {}), NOW)
        self.assertEqual(result['metrics']['duration']['baseline']['p95'], 19)
        self.assertEqual(result['metrics']['duration']['n'], 20)
        self.assertEqual(result['affected'], 20)
        self.assertIn('tokens', result['anomalies'][0]['reasons'])
        self.assertEqual(result['alerts'][0]['level'], 'critical')
        self.assertEqual(result['alerts'][0]['affected'], 20)
        self.assertEqual(report(collect(self.db, NOW, {}), NOW, model='b')['count'], 0)

    def test_token_warning_requires_a_positive_historical_baseline(self):
        for i in range(40):
            end, tokens = (NOW-90000, 0) if i < 20 else (NOW-1000, 100000)
            span(self.db, i, end=end)
            span(self.db, i, 'LLM', parent='root', end=end, llm={'token_count': {'total': tokens}})
        result = report(collect(self.db, NOW, {}), NOW)
        self.assertEqual(result['metrics']['tokens']['baseline']['p95'], 0)
        self.assertEqual(result['metrics']['tokens']['n'], 20)
        self.assertEqual(result['alerts'], [])
        self.assertEqual(result['affected'], 0)

    def test_no_population_alert_for_one_task_or_too_little_history(self):
        span(self.db, 1)
        for i in range(51):
            span(self.db, 1, 'TOOL', parent='root', tool={'name': 'bash'}, duration=121)
        result = report(collect(self.db, NOW, {}), NOW)
        self.assertEqual(result['alerts'], [])
        self.assertEqual(result['affected'], 1)
        self.assertEqual(result['metrics']['tool_latency']['n'], 51)
        self.assertEqual(result['metrics']['tool_latency']['max'], 121)
        self.assertEqual(result['anomalies'][0]['reasons'], ['tool · bash'])

    def test_selection_is_stable_and_skips_graded_and_probes(self):
        span(self.db, 20)
        span(self.db, 21, status='ERROR')
        span(self.db, 40, popot={'worker_origin': 'github_mcp_probe'})
        tasks = collect(self.db, NOW, {})['tasks']
        self.assertEqual(selection(tasks, NOW), {f'{20:032x}': 'control', f'{21:032x}': 'anomaly'})
        self.db.execute("""INSERT INTO span_annotations VALUES (1,'popot.task_completion',.5,'review',?)""",
                        (json.dumps({'monitor_sample': 'control', 'judge_tokens': 123}),))
        fresh = collect(self.db, NOW, {})
        self.assertEqual(selection(fresh['tasks'], NOW), {f'{21:032x}': 'anomaly'})
        self.assertEqual(report(fresh, NOW)['quality'][0]['task_completion']['mean'], .5)
        self.assertEqual(report(fresh, NOW)['metrics']['judge_tokens']['sum'], 123)

    def test_supplemental_llm_usage_does_not_hide_harness_steps_or_timeouts(self):
        span(self.db, 1, events=[{'name': 'harness_started'}, {'name': 'model_request'}])
        for _ in range(2):
            span(self.db, 1, 'LLM', parent='root', llm={'token_count': {'prompt': 12, 'completion': 5}})
        span(self.db, 1, 'TOOL', parent='root', tool={'name': 'bash'}, output={'value': '{"error":"command timed out after 5s"}'})
        result = report(collect(self.db, NOW, {}), NOW)
        for key, expected in [('tokens', 34), ('steps', 1), ('timeouts', 1), ('errors', 1)]:
            self.assertEqual(result['metrics'][key]['sum'], expected, key)

    def test_one_slow_call_does_not_explain_a_sustained_regression(self):
        for i in range(1, 21):
            span(self.db, i, duration=20, end=NOW-90000)
        for i in range(21, 41):
            span(self.db, i, duration=700, end=NOW-80)
        r = report(collect(self.db, NOW, {}), NOW)
        self.assertEqual(r['alerts'][0]['level'], 'warning')
        self.assertEqual(r['metrics']['duration']['trend'][-1]['spikes'], 20)

    def test_review_failures_and_control_scores_remain_separate(self):
        for i, sample in enumerate(('control', 'anomaly'), 1):
            span(self.db, i)
            self.db.execute("""INSERT INTO span_annotations VALUES (?,'popot.task_completion',?,'review',?)""",
                            (i, int(i==1), json.dumps({'monitor_sample': sample})))
        result = report(collect(self.db, NOW, {}), NOW)
        self.assertEqual(result['affected'], 1)
        self.assertEqual(result['samples']['control']['task_completion']['mean'], 1)
        self.assertEqual(result['samples']['anomaly']['task_completion']['mean'], 0)

    def test_bad_trace_cannot_stop_refresh(self):
        span(self.db, 1)
        span(self.db, 2)
        self.db.execute("UPDATE spans SET attributes='null' WHERE id=2")
        data = report(collect(self.db, NOW, {}), NOW)
        self.assertEqual((data['invalid'], data['count']), (1, 1))

    def test_judge_only_reads_selected_runtime_task_and_bounded_tool_evidence(self):
        from evals.monitor_worker import _evidence
        span(self.db, 1, input={'value': 'request'}, output={'value': 'answer'})
        span(self.db, 1, 'LLM', parent='root', input={'value': 'hidden-history'})
        for i in range(25):
            span(self.db, 1, 'TOOL', parent='root', end=NOW-200+i, output={'value': 'x'*5000})
        task = collect(self.db, NOW, {})['tasks'][0]
        evidence = _evidence(self.db, task)
        self.assertNotIn('hidden-history', json.dumps(evidence))
        self.assertEqual((evidence['task'], evidence['answer']), ('request', 'answer'))
        self.assertEqual(evidence['tools_omitted'], 1)
        self.assertTrue(all(len(item['output']) <= 350 for item in evidence['tools']))
        self.db.execute('UPDATE traces SET project_rowid=2')
        with self.assertRaisesRegex(ValueError, 'disappeared'):
            _evidence(self.db, task)

    def test_model_and_tool_filters_preserve_workflow_but_isolate_call_latency(self):
        for i, model in enumerate(['first', 'second'], 1):
            span(self.db, i)
            span(self.db, i, 'LLM', parent='root', llm={'model_name': model})
            span(self.db, i, 'TOOL', parent='root', tool={'name': 'bash'}, duration=130)
            span(self.db, i, 'TOOL', parent='root', tool={'name': 'read_file'}, duration=2)
        data = report(collect(self.db, NOW, {}), NOW, model='first', tool='read_file')
        self.assertEqual((data['count'], data['affected']), (1, 0))
        self.assertEqual(data['metrics']['tool_latency']['p95'], 2)
        self.assertEqual(data['metrics']['tool_calls']['sum'], 2)

    def test_select_project_by_id_including_empty_and_deleted(self):
        from evals.runtime_monitor import projects
        span(self.db, 1)
        span(self.db, 2, duration=700, project=3)
        data = collect(self.db, NOW, {}, project=3)
        result = report(data, NOW)
        self.assertEqual((result['project'], result['count'], result['metrics']['duration']['max']), (3, 1, 700))
        self.assertEqual(report(collect(self.db, NOW, data, project=2), NOW)['count'], 0)
        self.db.execute("UPDATE projects SET deleted_at='today' WHERE id=3")
        self.assertEqual({p['id'] for p in projects(self.db)}, {1, 2})
        for i in [3, 404]:
            with self.assertRaises(LookupError):
                collect(self.db, NOW, data, project=i)

    def test_eval_chain_uses_native_annotations_and_excludes_judge_trace(self):
        span(self.db, 1, 'CHAIN', duration=42, project=2, baseline={'case_id':'a'})
        span(self.db, 1, 'AGENT', parent='0000000000000001', popot={'role':'qa'})
        span(self.db, 1, 'LLM', parent='0000000000000002', llm={'model_name':'abc', 'token_count':{'total':8}})
        span(self.db, 2, 'LLM', project=2, popot={'evaluation':'judge_score'}, llm={'token_count':{'total':100}})
        self.db.execute("""INSERT INTO span_annotations VALUES (1,'popot.task_completion',.5,'review','{}')""")
        result = report(collect(self.db, NOW, {}, project=2), NOW, origin='all')
        self.assertEqual(result['count'], 1)
        self.assertEqual((result['roles'], result['models']), (['qa'], ['abc']))
        self.assertEqual(result['metrics']['tokens']['sum'], 8)
        self.assertEqual(result['metrics']['children']['sum'], 0)
        self.assertEqual(result['quality'][0]['sample'], 'saved')
        self.assertEqual(result['samples']['saved']['task_completion']['mean'], .5)

    def test_non_ax_project_includes_standalone_llm_but_not_unfinished_children(self):
        self.db.execute("INSERT INTO projects VALUES (4,'Other',NULL)")
        span(self.db, 1, 'LLM', project=4, popot={'worker_origin':None}, llm={'model_name':'abc'})
        span(self.db, 2, 'TOOL', parent='pending', project=4)
        result = report(collect(self.db, NOW, {}, project=4), NOW, origin='all')
        self.assertEqual((result['count'], result['metrics']['llm_requests']['sum']), (1, 1))
        self.assertEqual(result['metrics']['children']['sum'], 0)

    def test_project_views_cannot_enqueue_work_or_overwrite_runtime_snapshot(self):
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        from evals.monitor_worker import Monitor

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.db'
            span(self.db, 1)
            span(self.db, 2, 'CHAIN', project=2, duration=800, baseline={'case_id':'a'})
            self.db.commit()
            disk = sqlite3.connect(path)
            self.db.backup(disk)
            disk.close()
            monitor = Monitor(path)
            with patch('evals.monitor_worker.time.time', return_value=NOW):
                monitor.refresh()
                self.assertEqual(monitor.catalog()['id'], 1)
                monitor.loading.add(2)
                monitor._load_view(2, 86400, {})
                other = monitor.read(86400,'','','','',project=2)
                self.assertEqual((other['count'], other['affected'], other['pending']), (1, 1, 0))
                self.assertFalse(other['runtime'])
                self.assertEqual(monitor.pending, {})
                self.assertEqual(monitor.read(86400,'direct','','','')['metrics']['duration']['max'],10)
                with self.assertRaises(LookupError):
                    monitor.read(86400,'all','','','',project=404)
