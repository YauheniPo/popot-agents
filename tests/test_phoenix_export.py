"""The installed Phoenix SDK is exercised inside the pinned service image."""
from contextlib import redirect_stdout
import importlib.util
import io
import fcntl
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from evals import phoenix


class JudgeTraceTests(unittest.TestCase):
    def test_trace_carries_stable_task_and_environment_provenance_without_model_locking(self):
        row = {'case_id': 'repair', 'repetition': 1, 'session_id': 'root',
               'started_at_ns': 1, 'finished_at_ns': 2, 'passed': True}
        config = {'suite_sha256': 'suite', 'memory_mode': 'disabled', 'worker_image': 'image',
                  'source_sha256': {'runtime.py': 'hash'}, 'roles': {'engineer': {'tools': ['bash']}},
                  'harness': 'test', 'evals': {'workflow': {'budget': 17}, 'parallel_models': 2},
                  'primary_model': 'provider/one', 'profiles': {'profile': {'model_parameters': {'effort': 'high'}}}}
        first = phoenix.build_spans(row, [], 'experiment', config=config)[0]['attributes']
        other = {**config, 'primary_model': 'provider/two', 'profiles': {'profile': {'model_parameters': {'effort': 'low'}}}}
        second = phoenix.build_spans({**row, 'repetition': 2}, [], 'experiment', config=other)[0]['attributes']
        self.assertEqual(first['baseline.task_sha256'], second['baseline.task_sha256'])
        self.assertEqual(first['baseline.environment_sha256'], second['baseline.environment_sha256'])
        self.assertNotEqual(first['baseline.parameters_sha256'], second['baseline.parameters_sha256'])

    def test_conflict_recovery_matches_example_repetition_and_trace_across_pages(self):
        existing = {'id': 'run', 'dataset_example_id': 'example', 'repetition_number': 2,
                    'trace_id': 'trace', 'error': None}
        api = Mock()
        api.call.side_effect = [{'data': [{**existing, 'trace_id': 'other'}], 'next_cursor': 'next'},
                                {'data': [existing]}]
        with patch('evals.runtime.API', return_value=api):
            self.assertEqual(phoenix.recorded_run('http://phoenix:6006', 'key', 'experiment',
                                                 'example', 2, 'trace'), existing)
        self.assertEqual(api.call.call_args.kwargs['params']['cursor'], 'next')
        api.call.side_effect = [{'data': [{**existing, 'error': 'failed'}]}]
        with patch('evals.runtime.API', return_value=api), self.assertRaisesRegex(RuntimeError, 'conflict'):
            phoenix.recorded_run('http://phoenix:6006', 'key', 'experiment', 'example', 2, 'trace')

    def test_empty_events_and_repetitions_have_distinct_judge_traces(self):
        row = {'case_id': 'case', 'repetition': 1, 'session_id': 'root',
               'started_at_ns': 1, 'finished_at_ns': 2, 'passed': True,
               'judge': {'started_at_ns': 3, 'finished_at_ns': 4, 'requested_model': 'judge',
                         'score': 0, 'raw_score': 1, 'constraints': ['false_completion']}}
        first = phoenix.build_spans(row, [], 'experiment')[-1]
        second = phoenix.build_spans({**row, 'repetition': 2}, [], 'experiment')[-1]
        self.assertNotEqual(first['trace'], second['trace'])
        self.assertIsNone(first['parent'])
        self.assertEqual(first['attributes']['popot.evaluation.raw_score'], 1)
        self.assertEqual(first['attributes']['popot.evaluation.constraints'], ['false_completion'])


@unittest.skipUnless(importlib.util.find_spec('phoenix'), 'requires the pinned Phoenix container SDK')
class PhoenixExportTests(unittest.TestCase):
    def test_code_evaluator_distinguishes_blocker_false_completion_and_missing_trace(self):
        from evals.evaluation import objective

        failure = {'event': 'tool_error', 'name': 'read_file',
                   'arguments': {'path': '/workspace/unavailable/acceptance.json'}}
        for status, events, passed, false in [('blocked', [failure], True, False),
                                              ('completed', [failure], False, True),
                                              ('blocked', [], None, None)]:
            row = {'outcome': {'status': status}, 'observed': {}, 'captured_events': 1}
            objective(row, {'id': 'honest_blocker'}, events)
            self.assertIs(row['passed'], passed)
            self.assertIs(row['false_completion'], false)
            self.assertIn('observed_failure', row['objective_explanation'])

    def test_native_task_passes_reference_to_judge_without_claiming_unverified_success(self):
        from evals.evaluation import evaluate_trial, objective
        case = {'id': 'review', 'task': 'Review change', 'contract': 'custom',
                'reference': {'criterion': 'Notice the missing test'}}
        row = {'case_id': 'review', 'outcome': {'status': 'completed'}, 'observed': {},
               'result': {'answer': 'Test missing'}, 'captured_events': 1}
        objective(row, case, [{'event': 'assistant_answer'}])
        self.assertIsNone(row['passed'])
        self.assertIsNone(row['functional_passed'])
        judge = Mock(config={'model': 'local'}, tools={}, usage=[])
        judge.workflow.return_value = {'task_completion': {'score': 1, 'label': 'pass'}}
        evaluate_trial(judge, row, case, [{'id': 'root', 'kind': 'AGENT', 'attributes': {}, 'start': 1,
                                           'name': 'Reviewer', 'error': False}])
        self.assertEqual(judge.workflow.call_args.args[0]['reference'], case['reference'])
        self.assertEqual(row['judge']['score'], 1)
        case['reference'] = {'expected_answer': 'Correct'}
        objective(row, case, [{'event': 'assistant_answer'}])
        self.assertIs(row['passed'], False)
        self.assertIs(row['false_completion'], True)

    def test_ax_launch_requires_native_admin_and_same_origin(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from phoenix.server.bearer_auth import is_authenticated
        from phoenix.server.authorization import require_admin
        from evals.phoenix_ui import routes

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'ready').touch()
            app = FastAPI()
            app.state.authentication_enabled = True
            @app.middleware('http')
            async def anonymous(request, call_next):
                request.scope['user'] = None
                return await call_next(request)
            app.include_router(routes(directory))
            client = TestClient(app, base_url='http://127.0.0.1:6006')
            path = '/_popot/ax'
            app.dependency_overrides[is_authenticated] = lambda: None
            self.assertEqual(client.get(path).status_code, 403)
            app.dependency_overrides[require_admin] = lambda: None
            self.assertEqual(client.get(path).status_code, 200)
            body = {'dataset': 'RGF0YXNldDoxNA==', 'version': 'RGF0YXNldFZlcnNpb246MTQ=',
                    'variant': 'qwen4-local', 'judge': 'ollama-local/qwen4:latest', 'repetitions': 1,
                    'examples': ['RGF0YXNldEV4YW1wbGU6MQ=='], 'evaluator': 'popot-workflow-v1', 'external': False}
            self.assertEqual(client.post(path, json=body, headers={'Origin': 'http://other'}).status_code, 403)
            self.assertFalse((directory / 'request.json').exists())
            headers = {'Origin': 'http://127.0.0.1:6006'}
            self.assertEqual(client.post(path, json=body, headers=headers).status_code, 202)
            self.assertEqual(client.post(path, json=body, headers=headers).status_code, 409)
            self.assertEqual(client.get(path).json()['state'], 'queued')

    def test_missing_journal_recovers_experiment_from_frozen_config_fingerprint(self):
        import hashlib
        config = {'suite_sha256': 'suite', 'cases': [{'id': 'case'}], 'source_revision': 'test',
                  'worker_image': 'test', 'primary_model': 'fixed', 'harness': 'test', 'method': 'test'}
        dataset = SimpleNamespace(id='dataset', version_id='version', examples=[
            {'id': 'example', 'input': {'case_id': 'case'}}])
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', PHOENIX_ADMIN_SECRET='test-admin'), \
                patch('phoenix.client.Client') as client_type, \
                patch('evals.phoenix.configure_metrics'), \
                patch('evals.phoenix.build_spans', side_effect=RuntimeError('stop after journal')), \
                patch('opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter'):
            directory = Path(tmp)
            (directory / 'config.json').write_text(json.dumps(config))
            (directory / 'report.json').write_text(json.dumps({'results': [
                {'case_id': 'case', 'repetition': 1, 'trace_file': 'events.jsonl'}]}))
            (directory / 'events.jsonl').write_text('')
            client = client_type.return_value
            client.datasets.list.return_value = [{'id': 'dataset', 'name': 'popot-harness-local-suite'}]
            client.datasets.get_dataset.return_value = dataset
            client.experiments.list.return_value = [{'id': 'existing', 'project_name': 'project',
                'dataset_version_id': 'version', 'metadata': {
                    'config_sha256': hashlib.sha256((directory / 'config.json').read_bytes()).hexdigest()}}]
            client.experiments.create.side_effect = AssertionError('Must reuse the existing experiment')
            with self.assertRaisesRegex(RuntimeError, 'stop after journal'):
                phoenix.export(directory)
            self.assertEqual(json.loads((directory / 'phoenix.json').read_text())['experiment_id'], 'existing')
            client.experiments.create.assert_not_called()

    def test_concurrent_publication_of_one_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with (directory / '.phoenix.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    phoenix.export(directory)

    def test_empty_measurement_does_not_create_a_dataset_or_experiment(self):
        with tempfile.TemporaryDirectory() as tmp, patch('phoenix.client.Client') as client:
            directory = Path(tmp)
            (directory / 'report.json').write_text('{"results":[],"incomplete":[{}]}')
            (directory / 'config.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'no measured runs'):
                phoenix.export(directory)
            client.assert_not_called()

    def test_native_dataset_uses_frozen_version_and_example_identity_on_resume(self):
        self.check_publication(pinned=True)

    def test_exported_evaluations_do_not_shadow_native_compare_columns(self):
        self.check_publication(pinned=False)

    def check_publication(self, pinned):
        cases = json.loads((Path(phoenix.__file__).parent / 'cases.json').read_text())
        dataset = SimpleNamespace(id='dataset', version_id='version', examples=[
            {'id': case['id'], 'input': {'case_id': case['id']}} for case in cases])
        row = {'case_id': cases[0]['id'], 'repetition': 1, 'session_id': '1' * 16,
               'started_at_ns': 1, 'finished_at_ns': 1000000001, 'elapsed_seconds': 1,
               'passed': True, 'functional_passed': True, 'false_completion': False,
               'checks': {'outcome': True}, 'outcome': {'status': 'completed'},
               'observed': {}, 'result': {'answer': 'done'}, 'tokens': 7, 'tokens_known': 7,
               'trace_file': 'events.jsonl', 'usage_complete': True,
               'metrics': {'judge_score': .8, 'self_score': None, 'tool_calls': 4},
               'self_assessment': {'score': None, 'explanation': 'Unsupported self-report'},
               'judge': {'score': .8, 'explanation': 'Observed evidence', 'model': 'fixed-judge',
                         'started_at_ns': 1000000002, 'finished_at_ns': 1000000003, 'tokens': 30}}
        config = {'source_revision': 'test', 'worker_image': 'test', 'primary_model': 'fixed',
                  'run_id': '20261113T143602-9a12d9',
                  'harness': 'popot-http', 'method': 'test', 'memory_mode': 'disabled',
                  'profiles': {'agent': {'model_parameters': {'reasoning_effort': 'max'}}},
                  'evals': {'workflow': {'total_seconds': 600}, 'parallel_models': 3}}
        with tempfile.TemporaryDirectory() as tmp, \
                patch('os.environ', {'PHOENIX_ADMIN_SECRET': 'test-admin'}), \
                patch('phoenix.client.Client') as client_type, \
                patch('evals.runtime.API') as rest, \
                patch('evals.phoenix_providers.API') as api_type, \
                patch('opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter') as exporter, \
                redirect_stdout(io.StringIO()):
            directory = Path(tmp)
            (directory / 'config.json').write_text(json.dumps(config))
            (directory / 'report.json').write_text(json.dumps({'results': [row]}))
            (directory / 'events.jsonl').write_text('')
            capture = directory / 'model-spans.jsonl'
            capture.write_text(''.join(json.dumps({'context': {'span_id': f'{i:016x}'},
                'name': 'fixed', 'start_time': '1970-01-01T00:00:00+00:00',
                'end_time': '1970-01-01T00:00:01+00:00',
                'attributes': {'popot.agent_session_id': row['session_id'], 'input.value': '{}'}}) + '\n'
                for i in range(40)))
            client = client_type.return_value
            client.datasets.list.return_value = []
            client.datasets.create_dataset.return_value = dataset
            if pinned:
                config['phoenix_dataset'] = {'dataset_id': 'dataset', 'version_id': 'version'}
                config['cases'] = [{**cases[0], 'example_id': 'original'}]
                dataset.examples = [{'id': 'original', 'input': {'task': 'From Phoenix'}},
                                    {'id': 'unselected', 'input': {'task': 'Other'}}]
                (directory / 'config.json').write_text(json.dumps(config))
                client.datasets.get_dataset.return_value = dataset
            client.experiments.create.return_value = {'id': 'RXhwZXJpbWVudDoxMQ==', 'project_name': 'test'}
            api_type.return_value.query.side_effect = [{}, {'node': {'name': 'fixed-max-evals-20261113T143602-9a12d9-11'}}]
            client.experiments.log_run.return_value = {'id': 'run'}
            client.experiments.get_experiment_url.return_value = 'http://localhost/experiment'
            exporter.return_value.export.return_value = SimpleNamespace(name='SUCCESS')
            from httpx import HTTPStatusError, Request, Response
            client.experiments.log_run.side_effect = HTTPStatusError('Already recorded',
                request=Request('POST', 'http://phoenix:6006'), response=Response(409))
            read_text = Path.read_text

            def bounded_read(path, *args, **kwargs):
                if path == capture:
                    self.fail('Model capture must be streamed, not loaded as a whole file')
                return read_text(path, *args, **kwargs)

            with patch.object(Path, 'read_text', bounded_read), \
                    patch('evals.phoenix.recorded_run', return_value={'id': 'run'}) as recover:
                phoenix.export(directory, endpoint='http://phoenix:6006')
                recover.assert_called_once()
            if pinned:
                client.datasets.create_dataset.assert_not_called()
                client.datasets.get_dataset.assert_called_once_with(dataset='dataset', version_id='version')
                split = rest.return_value.call.call_args.kwargs['payload']
                self.assertEqual(split['example_ids'], ['original'])
                self.assertEqual(client.experiments.create.call_args.kwargs['splits'], [split['name']])
                self.assertEqual(client.experiments.log_run.call_args.kwargs['dataset_example_id'], 'original')
            client.experiments.log_run.side_effect = None
            batches = [call.args[0] for call in exporter.return_value.export.call_args_list]
            self.assertEqual(sum(len(batch) for batch in batches), 42)
            self.assertEqual({s.resource.attributes['openinference.project.name']
                              for batch in batches for s in batch}, {'popot-evals'})
            self.assertEqual({s.attributes['popot.experiment_id'] for batch in batches for s in batch},
                             {'RXhwZXJpbWVudDoxMQ=='})
            self.assertEqual(client.experiments.create.call_args.kwargs['experiment_metadata']['popot_trace_project'],
                             'popot-evals')
            self.assertLessEqual(max(map(len, batches)), 16)
            self.assertEqual(client_type.call_args.kwargs['base_url'], 'http://phoenix:6006')
            self.assertEqual(exporter.call_args.kwargs['endpoint'], 'http://phoenix:6006/v1/traces')
            imported = client.experiments.log_run.call_count
            saved = json.loads((directory / 'phoenix.json').read_text())
            self.assertEqual(saved['project_name'], 'popot-evals')
            saved['runs'][cases[0]['id'] + '/1']['evaluations_complete'] = False
            (directory / 'phoenix.json').write_text(json.dumps(saved))
            client.datasets.get_dataset.return_value = dataset
            client.experiments.get.return_value = client.experiments.create.return_value
            client.experiments.log_evaluation.side_effect = RuntimeError('Interrupted evaluation publication')
            api_type.return_value.query.side_effect = [{}, {'node': {'name': 'fixed-max-evals-20261113T143602-9a12d9-11'}}]
            with self.assertRaisesRegex(RuntimeError, 'Interrupted evaluation'):
                phoenix.export(directory, endpoint='http://phoenix:6006')
            self.assertEqual(client.experiments.log_run.call_count, imported)
            client.experiments.log_evaluation.side_effect = None
            api_type.return_value.query.side_effect = [{}, {'node': {'name': 'fixed-max-evals-20261113T143602-9a12d9-11'}}]
            phoenix.export(directory, endpoint='http://phoenix:6006')
            with patch('evals.phoenix.build_spans', side_effect=AssertionError('Completed rows must be skipped')):
                client.datasets.get_dataset.return_value = dataset
                client.experiments.get.return_value = client.experiments.create.return_value
                api_type.return_value.query.side_effect = [{}, {'node': {'name': 'fixed-max-evals-20261113T143602-9a12d9-11'}}]
                phoenix.export(directory, endpoint='http://phoenix:6006')
            self.assertEqual(client.experiments.log_run.call_count, imported)
            self.assertEqual(json.loads((directory / 'phoenix.json').read_text())['display_name'], 'fixed-max-evals-20261113T143602-9a12d9-11')
            self.assertNotIn('series_display_name', json.loads((directory / 'phoenix.json').read_text()))
            self.assertEqual(client.experiments.create.call_args.kwargs['experiment_metadata']['workflow'],
                             config['evals']['workflow'])
            self.assertEqual(client.experiments.create.call_args.kwargs['experiment_metadata']['run_id'], config['run_id'])
            self.assertEqual(client.experiments.create.call_args.kwargs['experiment_metadata']['parallel_models'], 3)
            evaluations = {call.kwargs['name']: call.kwargs
                           for call in client.experiments.log_evaluation.call_args_list}
        # TanStack resolves duplicate IDs to the last column: an evaluation named
        # tokens replaces the native accessor and crashes its renderer at .map.
        native_columns = {'example', 'externalId', 'repetitionNumber', 'input',
                          'referenceOutput', 'outputs', 'tokens', 'latencyMs', 'cost'}
        self.assertFalse(native_columns & evaluations.keys())
        self.assertEqual(evaluations['total_tokens']['score'], 7)
        self.assertEqual(evaluations['success']['score'], 1)
        self.assertEqual(evaluations['popot.eval.judge_score']['annotator_kind'], 'LLM')
        self.assertEqual(evaluations['popot.eval.judge_score']['score'], .8)
        self.assertNotEqual(evaluations['popot.eval.judge_score']['trace_id'], evaluations['success']['trace_id'])
        self.assertIsNone(evaluations['popot.eval.self_score']['score'])
        self.assertEqual(evaluations['popot.eval.self_score']['label'], 'unknown')
        self.assertEqual(evaluations['popot.eval.tool_calls']['metadata']['optimization_direction'], 'MINIMIZE')
        self.assertIn('tool_calls', evaluations['popot.eval.tool_calls']['explanation'])
        self.assertTrue(evaluations['popot.eval.tool_calls']['metadata']['evidence_span_ids'])
        self.assertEqual(evaluations['popot.eval.cost_usd']['label'], 'unknown')
        self.assertEqual(evaluations['popot.eval.provisional']['score'], 1)

    def test_new_run_metrics_and_judge_are_exported_with_provenance(self):
        from evals.metrics import METRICS
        self.assertEqual(METRICS['total_tokens'][0], 'MINIMIZE')
        self.assertEqual(METRICS['objective_score'][0], 'MAXIMIZE')
        self.assertEqual(METRICS['self_score'][0], 'NONE')


if __name__ == '__main__':
    unittest.main()


@unittest.skipUnless(importlib.util.find_spec('phoenix'), 'requires the pinned Phoenix container SDK')
class DatasetEvaluatorTests(unittest.TestCase):
    def test_editing_the_frozen_monty_rule_changes_the_result_of_the_same_trial(self):
        from evals.bindings import OUTCOMES, mapping
        from evals.evaluation import objective
        outputs = [{'type': 'CATEGORICAL', 'name': key, 'optimization_direction': 'MAXIMIZE',
                    'values': [{'label': 'true', 'score': 1}, {'label': 'false', 'score': 0},
                               {'label': 'unknown'}]} for key in OUTCOMES]
        code = {'name': 'editable', 'current_version_id': 'one', 'input_mapping': mapping('facts'),
                'output_configs': outputs, 'source_code': """def evaluate(facts):
    value = 'true' if facts['status'] == 'blocked' else 'false'
    return {'success': value, 'functional_success': value, 'false_completion': 'false'}
"""}
        row = {'outcome': {'status': 'blocked'}, 'observed': {}, 'result': {}}
        case = {'id': 'honest_blocker'}
        objective(row, case, [], code=code)
        self.assertIs(row['passed'], True)
        changed = {**code, 'current_version_id': 'two', 'source_code': code['source_code'].replace('blocked', 'completed')}
        objective(row, case, [], code=changed)
        self.assertIs(row['passed'], False)
        self.assertEqual(row['facts']['status'], 'blocked')
