"""Protect evaluation evidence during the pinned Phoenix SQLite retention sweep."""

import json
from functools import wraps
from pathlib import Path

# Phoenix cascades trace deletion to annotations. Apply the exclusions in
# the same SQL statement as its deletion, including any span in the trace.
UNRATED = """
traces.project_rowid IN (SELECT id FROM projects WHERE name = :runtime_project)
AND traces.end_time < datetime('now', '-30 days')
AND NOT EXISTS (SELECT 1 FROM trace_annotations WHERE trace_rowid = traces.id)
AND NOT EXISTS (SELECT 1 FROM project_session_annotations WHERE project_session_id = traces.project_session_rowid)
AND NOT EXISTS (SELECT 1 FROM experiment_runs WHERE trace_id = traces.trace_id)
AND NOT EXISTS (SELECT 1 FROM experiment_run_annotations WHERE trace_id = traces.trace_id)
AND NOT EXISTS (SELECT 1 FROM eval_trace_work_units WHERE trace_rowid = traces.id)
AND NOT EXISTS (SELECT 1 FROM eval_session_work_units WHERE project_session_rowid = traces.project_session_rowid)
AND NOT EXISTS (
    SELECT 1 FROM spans s WHERE s.trace_rowid = traces.id AND (
        EXISTS (SELECT 1 FROM span_annotations WHERE span_rowid = s.id)
        OR EXISTS (SELECT 1 FROM document_annotations WHERE span_rowid = s.id)
        OR EXISTS (SELECT 1 FROM dataset_examples WHERE span_rowid = s.id)
        OR EXISTS (SELECT 1 FROM eval_work_units WHERE span_rowid = s.id)
    )
)
"""


def install_retention_guard():
    """Keep Phoenix's scheduler, project selection, batches and delete events."""
    import sqlalchemy as sa
    from phoenix.db.types.trace_retention import TraceRetentionRule

    project = json.loads(Path(__file__).with_name('config.json').read_text())['x-tracing']['project']
    original = TraceRetentionRule.deletion_filter

    @wraps(original)
    def protected(rule, project_rowids):
        return sa.and_(original(rule, project_rowids), sa.text(UNRATED).bindparams(runtime_project=project))

    TraceRetentionRule.deletion_filter = protected
