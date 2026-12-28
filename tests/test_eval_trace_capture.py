import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_trace_analysis import execution


class EvalTraceCaptureTests(unittest.TestCase):
    def test_capture_cli_uses_its_own_process_without_publishing_from_the_sdk_container(self):
        from contextlib import redirect_stdout
        import io
        import uuid
        from evals.trace_capture import main
        with patch('sys.argv', ['trace_capture', '--capture-experiment', '/fixture',
                               '--endpoint', 'http://phoenix:6006', '--api-key-env', 'FIXTURE_KEY']), \
                patch.dict('os.environ', FIXTURE_KEY=uuid.uuid4().hex), \
                patch('evals.trace_capture.capture_experiment', return_value=Path('/fixture/trace-analysis/report.json')) as capture, \
                redirect_stdout(io.StringIO()):
            main()
        self.assertEqual(capture.call_args.args[:2], (Path('/fixture'), 'http://phoenix:6006'))

    def test_completed_experiment_capture_is_private_reusable_and_does_not_run_models(self):
        from evals.trace_capture import capture_experiment
        from evals.phoenix import identifier
        spans = execution()
        trace = spans[0]['context']['trace_id']
        judge_trace = identifier('experiment/repair/1/judge', 32)
        judge = {**spans[-1], 'context': {'span_id': 'judge-span', 'trace_id': judge_trace},
                 'parent_id': None, 'attributes': {'popot.evaluation': 'judge_score'}}
        spans.append(judge)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'report.json').write_text(json.dumps({'started_at': '2030-01-01T00:00:00+00:00',
                'finished_at': '2030-01-01T01:00:00+00:00', 'planned_runs': 1, 'results': [
                    {'case_id': 'repair', 'repetition': 1, 'judge': {'started_at_ns': 1, 'finished_at_ns': 2}}]}))
            (directory / 'phoenix.json').write_text(json.dumps({'experiment_id': 'experiment',
                'project_name': 'project', 'display_name': 'model-effort-evals-run-9',
                'runs': {'repair/1': {'trace_id': trace, 'spans': len(spans),
                    'trace_spans': {trace: len(spans) - 1, judge_trace: 1}, 'evaluations_complete': True}}}))
            with patch('evals.runtime.API') as api, patch('evals.runtime.project_id', return_value='project-id'), \
                    patch('evals.runtime.fetch_spans', return_value=spans + execution('concurrent', 'other')) as fetch:
                report = capture_experiment(directory, 'http://phoenix:6006', 'key')
                first = json.loads(report.read_text())
                again = capture_experiment(directory, 'http://phoenix:6006', 'key')
                legacy = json.loads((directory / 'phoenix.json').read_text())
                del legacy['runs']['repair/1']['trace_spans']
                (directory / 'phoenix.json').write_text(json.dumps(legacy))
                capture_experiment(directory, 'http://phoenix:6006', 'key')
            self.assertEqual(report, again)
            self.assertEqual(fetch.call_count, 1)
            self.assertCountEqual(fetch.call_args.kwargs['trace_ids'], [trace, judge_trace])
            captured = json.loads((report.parent / 'snapshot.json').read_text())['spans']
            self.assertEqual({s['context']['trace_id'] for s in captured}, {trace, judge_trace})
            self.assertEqual(first['provenance']['experiment_name'], 'model-effort-evals-run-9')
            self.assertEqual(len(first['workflows']), 1)
            self.assertEqual((report.parent / 'snapshot.json').stat().st_mode & 0o777, 0o600)
            self.assertEqual(report.parent.stat().st_mode & 0o777, 0o700)

    def test_incomplete_ingestion_never_becomes_a_published_analysis(self):
        from evals.trace_capture import capture_experiment
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'report.json').write_text(json.dumps({'started_at': '2030-01-01T00:00:00+00:00',
                'finished_at': '2030-01-01T01:00:00+00:00', 'planned_runs': 1,
                'results': [{'case_id': 'repair', 'repetition': 1}]}))
            (directory / 'phoenix.json').write_text(json.dumps({'experiment_id': 'experiment', 'project_name': 'project',
                'runs': {'repair/1': {'trace_id': 'missing', 'spans': 3, 'evaluations_complete': True}}}))
            with patch('evals.runtime.API'), patch('evals.runtime.project_id', return_value='project-id'), \
                    patch('evals.runtime.fetch_spans', return_value=[]), \
                    self.assertRaisesRegex(RuntimeError, 'fully readable'):
                capture_experiment(directory, 'http://phoenix:6006', 'key')
            self.assertFalse((directory / 'trace-analysis/report.json').exists())
