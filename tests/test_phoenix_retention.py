"""Use the pinned Phoenix table and foreign key names on a disposable SQLite DB."""
import sqlite3
import unittest

from evals.phoenix_retention import UNRATED


class PhoenixRetentionTests(unittest.TestCase):
    def test_only_completed_unrated_runtime_traces_are_candidates(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE projects (id, name);
            INSERT INTO projects VALUES (1, 'runtime'), (2, 'Experiment');
            CREATE TABLE traces (id, trace_id, project_rowid, project_session_rowid, end_time);
            CREATE TABLE spans (id, trace_rowid);
            CREATE TABLE span_annotations (span_rowid);
            CREATE TABLE document_annotations (span_rowid);
            CREATE TABLE trace_annotations (trace_rowid);
            CREATE TABLE project_session_annotations (project_session_id);
            CREATE TABLE experiment_runs (trace_id);
            CREATE TABLE experiment_run_annotations (trace_id);
            CREATE TABLE dataset_examples (span_rowid);
            CREATE TABLE eval_work_units (span_rowid);
            CREATE TABLE eval_trace_work_units (trace_rowid);
            CREATE TABLE eval_session_work_units (project_session_rowid);
            INSERT INTO traces VALUES (1, '1', 1, NULL, '2000-01-01'), (2, '2', 2, NULL, '2000-01-01'),
                (3, '3', 1, NULL, NULL), (4, '4', 1, NULL, '2999-01-01');
        """)
        for i, table in enumerate(('span_annotations', 'document_annotations', 'trace_annotations',
                'project_session_annotations', 'experiment_runs', 'experiment_run_annotations',
                'dataset_examples', 'eval_work_units', 'eval_trace_work_units', 'eval_session_work_units'), 5):
            db.execute("INSERT INTO traces VALUES (?, ?, 1, ?, '2000-01-01')", (i, i, i))
            db.execute('INSERT INTO spans VALUES (?, ?)', (i, i))
            db.execute(f'INSERT INTO {table} VALUES (?)', (i,))
        rows = db.execute('SELECT id FROM traces WHERE ' + UNRATED, {'runtime_project': 'runtime'})
        self.assertEqual(rows.fetchall(), [(1,)])
