"""Regrading creates a new result version and never replays agents or edits the source."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from evals import save


class EvalRegradeTests(unittest.TestCase):
    def test_regrade_preserves_execution_and_self_score_in_a_separate_copy(self):
        from evals.regrade import regrade
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / 'source', Path(tmp) / 'new'
            source.mkdir()
            config = {'experiment_name': 'old', 'monitoring_enabled': True, 'judge_fingerprint': 'old-fingerprint',
                      'primary_model': 'provider/model', 'profiles': {'agent': {'model_parameters': {'reasoning_effort': 'max'}}},
                      'cases': [{'id': 'session_resume', 'task': 'phase one', 'followup': 'phase two'}]}
            row = {'case_id': 'session_resume', 'repetition': 1, 'trace_file': 'events.jsonl',
                   'passed': True, 'functional_passed': True, 'elapsed_seconds': 4, 'tokens': 7,
                   'judge': {'score': .2}, 'self_assessment': {'score': .9},
                   'checks': {'snapshot_resume': True}, 'observed': {}, 'outcome': {}, 'result': {},
                   'false_completion': False, 'started_at_ns': 1, 'finished_at_ns': 10, 'session_id': 'root'}
            save(source / 'config.json', config)
            save(source / 'report.json', {'finished_at': 'done', 'results': [row], 'monitoring': {'ok': True}})
            (source / 'events.jsonl').write_text('')
            (source / 'phoenix.json').write_text('{"experiment_id":"old-id"}')
            (source / 'model-spans.jsonl').write_text('{"attributes":{}}\n')
            before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()}
            judge = MagicMock(config={'model': 'local', 'code_sha256': 'sdk-code'}, tools={}, usage=[])
            judge.workflow.return_value = {'task_completion': {'label': 'pass', 'score': 1, 'explanation': 'observed'}}
            with patch('evals.judges.PhoenixJudge', return_value=judge), \
                    patch('evals.judges.configuration', return_value=judge.config):
                regrade(source, output, api=MagicMock(), route='local')
            self.assertEqual(before, {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()})
            self.assertEqual((output / 'model-spans.jsonl').read_bytes(), (source / 'model-spans.jsonl').read_bytes())
            self.assertEqual((output / 'model-spans.jsonl').stat().st_mode & 0o777, 0o600)
            report = json.loads((output / 'report.json').read_text())
            self.assertNotIn('monitoring', report)
            new = report['results'][0]
            new_config = json.loads((output / 'config.json').read_text())
            self.assertNotIn('monitoring_enabled', new_config)
            self.assertEqual(new_config['experiment_name'], 'old-judge-v2-' + new_config['judge_fingerprint'][:12])
            self.assertEqual(new_config['evaluation']['evaluator_sha256'], 'sdk-code')
            self.assertEqual(new['self_assessment'], row['self_assessment'])
            self.assertEqual(new['elapsed_seconds'], 4)
            self.assertEqual(new['judge']['score'], 1)
            self.assertFalse((output / 'phoenix.json').exists())
            self.assertEqual(new['checks'], row['checks'])
            judge.workflow.assert_called_once()
