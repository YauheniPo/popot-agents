"""The operator runs the versioned evaluator using its own read-only credential."""
import asyncio
import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from popot_agents.artifacts import collect_artifacts


ROOT = Path(__file__).resolve().parents[1]


def observation():
    return {'context': {'span_id': '1' * 16, 'trace_id': '2' * 32},
            'name': 'model', 'span_kind': 'LLM', 'parent_id': None, 'status_code': 'OK',
            'start_time': '2026-11-12T10:00:00+00:00', 'end_time': '2026-11-12T10:00:02+00:00',
            'attributes': {'session.id': 'root', 'popot.root_session_id': 'root',
                           'popot.agent_session_id': 'root', 'popot.role': 'planner',
                           'llm.model_name': 'actual', 'llm.token_count.total': 10,
                           'input.value': 'private task'}, 'events': []}


def phoenix_pages(rows):
    def page(path, **kwargs):
        if path.endswith('/traces'):
            return {'data': [{'trace_id': s['context']['trace_id'], 'spans': [s['context']]}
                             for s in rows], 'next_cursor': None}
        return {'data': rows, 'next_cursor': None}
    return page


class OperatorEvalTests(unittest.TestCase):
    def test_baseline_report_symlink_cannot_escape_the_workspace(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'fixture-key'}), \
                patch('evals.operator_tools.BoundedAPI') as api:
            api.return_value.call.return_value = {'data': [], 'next_cursor': None}
            runner = RuntimeEvals(tmp)
            directory = runner.directory('a' * 32)
            directory.mkdir(parents=True)
            private = Path(outside) / 'private.json'
            private.write_text('{}')
            (directory / 'report.json').symlink_to(private)
            with self.assertRaisesRegex(ValueError, 'symlink'):
                runner.run(baseline_run_id='a' * 32, publish=False)

    def test_operator_exposes_workflow_evidence_from_original_payloads(self):
        from evals.operator_tools import RuntimeEvals
        from tests.test_trace_analysis import execution
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'fixture-key'}), \
                patch('evals.operator_tools.BoundedAPI') as api:
            api.return_value.call.side_effect = phoenix_pages(execution())
            runner = RuntimeEvals(tmp)
            result = runner.run(end='2026-11-12T11:00:00Z', publish=False)
            rows = runner.read(result['run_id'], 'workflows')
            self.assertEqual(rows[0]['quality'], 1)
            snapshot = runner.directory(result['run_id']) / 'snapshot.json'
            self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
            self.assertIn('input.value', snapshot.read_text())

    def test_runner_reads_phoenix_with_role_key_and_exports_real_report_artifacts(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'viewer-value',
                                          'PHOENIX_ADMIN_SECRET': 'admin-value'}), \
                patch('evals.operator_tools.BoundedAPI') as api_type:
            api_type.return_value.call.side_effect = phoenix_pages([observation()])
            runner = RuntimeEvals(tmp)
            result = runner.run(hours=12, end='2026-11-12T11:00:00Z', publish=False)
            self.assertEqual(result['summary']['spans'], 1)
            self.assertEqual(result['summary']['tokens'], 10)
            self.assertFalse(result['published'])
            self.assertEqual(api_type.call_args.args[1], 'viewer-value')
            api = api_type.return_value
            self.assertTrue(api.call.call_args_list)
            self.assertTrue(all('payload' not in call.kwargs for call in api.call.call_args_list))
            report = runner.read(result['run_id'], 'summary')
            self.assertEqual(report['llm_calls'], 1)
            artifacts = collect_artifacts(tmp)
            self.assertEqual({a['name'] for a in artifacts},
                             {'runtime-evals-report.json.gz', 'runtime-evals-summary.md'})
            report_bytes = (Path(tmp) / 'artifacts/runtime-evals-report.json.gz').read_bytes()
            exported = json.loads(gzip.decompress(report_bytes))
            self.assertEqual(exported['summary'], result['summary'])
            self.assertNotIn('private task', json.dumps(exported))
            self.assertNotIn('viewer-value', json.dumps(exported))
            self.assertNotIn('admin-value', json.dumps(exported))

    def test_operator_separates_requested_usage_from_session_history(self):
        from evals.operator_tools import RuntimeEvals
        inside, before, after = observation(), observation(), observation()
        before['context']['span_id'] = '3' * 16
        before['start_time'] = '2026-11-12T09:59:59Z'
        after['context']['span_id'] = '4' * 16
        after['start_time'] = '2026-11-12T11:00:00Z'
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'fixture-key'}), \
                patch('evals.operator_tools.BoundedAPI') as api:
            api.return_value.call.side_effect = [
                {'data': {'id': 'project'}}, {'data': [inside], 'next_cursor': None},
                {'data': [{'trace_id': inside['context']['trace_id'],
                           'spans': [s['context'] for s in (inside, before, after)]}], 'next_cursor': None},
                {'data': [before, after], 'next_cursor': None}]
            runner = RuntimeEvals(tmp)
            result = runner.run(hours=1, end='2026-11-12T11:00:00Z', publish=False)
            self.assertEqual(result['summary']['tokens'], 30)
            self.assertEqual(result['summary']['window']['tokens'], 10)
            self.assertEqual(result['summary']['window']['spans'], 1)
            self.assertEqual(runner.read(result['run_id']), result['summary'])

    def test_publish_uses_the_same_role_key_and_returns_a_write_receipt(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'member-value'}), \
                patch('evals.operator_tools.BoundedAPI') as api, \
                patch('evals.operator_tools.annotate', return_value=9) as annotate:
            api.return_value.call.side_effect = phoenix_pages([observation()])
            result = RuntimeEvals(tmp).run()
            self.assertTrue(result['published'])
            self.assertEqual(result['annotations'], 9)
            self.assertEqual(api.call_args.args[1], 'member-value')
            self.assertIs(annotate.call_args.args[0], api.return_value)

    def test_missing_role_key_never_falls_back_to_admin(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_ADMIN_SECRET': 'admin-only'}, clear=True), \
                patch('evals.operator_tools.BoundedAPI') as api:
            runner = RuntimeEvals(tmp)
            with self.assertRaisesRegex(ValueError, 'PHOENIX_API_KEY'):
                runner.run()
            api.assert_not_called()

    def test_failed_publish_returns_saved_run_and_unknown_write_count(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'member-value'}), \
                patch('evals.operator_tools.BoundedAPI') as api, \
                patch('evals.operator_tools.annotate', side_effect=RuntimeError('Phoenix HTTP 503')):
            api.return_value.call.side_effect = phoenix_pages([observation()])
            runner = RuntimeEvals(tmp)
            result = runner.run()
            self.assertFalse(result['published'])
            self.assertEqual(result['status'], 'failed_or_unknown')
            self.assertIsNone(result['annotations'])
            self.assertEqual(runner.read(result['run_id'], 'summary')['spans'], 1)

    def test_repeated_fixed_window_reuses_the_confirmed_run(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'member-value'}), \
                patch('evals.operator_tools.BoundedAPI') as api, \
                patch('evals.operator_tools.annotate', return_value=9) as annotate:
            api.return_value.call.side_effect = phoenix_pages([observation()])
            runner = RuntimeEvals(tmp)
            first = runner.run(end='2026-11-12T11:00:00Z')
            read_count = api.return_value.call.call_count
            second = runner.run(end='2026-11-12T11:00:00Z')
            self.assertEqual(first['run_id'], second['run_id'])
            self.assertTrue(second['reused'])
            self.assertEqual(annotate.call_count, 1)
            self.assertEqual(api.return_value.call.call_count, read_count)
            (runner.directory(first['run_id']) / 'publication.json').unlink()
            recovered = runner.run(end='2026-11-12T11:00:00Z')
            self.assertTrue(recovered['published'])
            self.assertTrue(recovered['reused'])
            self.assertEqual(annotate.call_count, 2)
            self.assertEqual(api.return_value.call.call_count, read_count)

    def test_bad_windows_and_report_paths_fail_before_access(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, patch('evals.operator_tools.BoundedAPI') as api:
            runner = RuntimeEvals(tmp)
            for hours in (True, 0, -1, 169, float('nan'), float('inf')):
                with self.subTest(hours=hours), self.assertRaises(ValueError):
                    runner.run(hours=hours)
            for run_id in ('../.env', '/reports/example.json', 'not-a-run'):
                with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                    runner.read(run_id, 'summary')
            with self.assertRaises(ValueError):
                runner.read('a' * 32, '../snapshot.json')
            api.assert_not_called()

    def test_capture_budget_stops_without_returning_a_partial_success(self):
        from evals.operator_tools import BoundedAPI
        api = BoundedAPI('http://localhost:6006', 'viewer', max_spans=1)
        with patch('evals.runtime.API.call', return_value={'data': [observation()], 'next_cursor': 'next'}):
            api.call('/spans')
            with self.assertRaisesRegex(ValueError, 'limit'):
                api.call('/spans')
        with patch('evals.operator_tools.time.monotonic', return_value=api.deadline + 1), \
                patch('evals.runtime.API.call') as underlying:
            with self.assertRaisesRegex(TimeoutError, 'deadline'):
                api.call('/spans')
            underlying.assert_not_called()

    def test_operator_retries_only_the_failed_get_once_within_its_deadline(self):
        import io
        from urllib.error import URLError
        from evals.operator_tools import BoundedAPI
        api = BoundedAPI('http://localhost:6006', 'viewer')
        fault = URLError('connection interrupted')
        good = io.BytesIO(b'{"data":[],"next_cursor":null}')
        with patch.object(api.opener, 'open', side_effect=[fault, good]) as request:
            page = api.call('/spans', params={'cursor': 'continue'})
            self.assertEqual(page['data'], [])
            first, retry = request.call_args_list
            self.assertEqual(first.args[0].full_url, retry.args[0].full_url)
        with patch.object(api.opener, 'open', side_effect=fault) as request:
            with self.assertRaisesRegex(RuntimeError, 'Phoenix connection failed'):
                api.call('/spans')
            self.assertEqual(request.call_count, 2)
            request.reset_mock()
            with self.assertRaisesRegex(RuntimeError, 'Phoenix connection failed'):
                api.call('/span_annotations', payload={'data': []})
            request.assert_called_once()
        with patch.object(api.opener, 'open', side_effect=fault) as request, \
                patch('evals.operator_tools.time.monotonic', side_effect=[api.deadline - 1, api.deadline]):
            with self.assertRaisesRegex(TimeoutError, 'deadline'):
                api.call('/spans')
            request.assert_called_once()

    def test_operator_retains_evidence_without_counting_llm_prompts_twice(self):
        from evals.operator_tools import BoundedAPI
        from evals.runtime import build_report
        from tests.test_trace_analysis import execution
        spans = execution()
        llm = next(s for s in spans if s['span_kind'] == 'LLM')
        llm['attributes']['input.value'] = 'private' * 30000
        llm['attributes']['llm.input_messages.0.message.content'] = llm['attributes']['input.value']
        api = BoundedAPI('http://localhost:6006', 'viewer', max_bytes=16000)
        with patch('evals.runtime.API.call', return_value={'data': spans, 'next_cursor': None}):
            captured = api.call('/v1/projects/test/spans')['data']
        self.assertNotIn('private', json.dumps(captured))
        provenance = {'snapshot_mode': 'llm_input_sha256'}
        self.assertEqual(build_report(captured, provenance)['workflows'], build_report(spans, {})['workflows'])
        self.assertFalse(build_report(captured, {})['workflows'][0]['telemetry_complete'])
        captured[-1]['attributes']['popot.input.truncated'] = True
        self.assertFalse(build_report(captured, provenance)['workflows'][0]['telemetry_complete'])
        self.assertEqual(api.seen, len(spans))
        self.assertLess(api.bytes_seen, api.max_bytes)

    def test_mcp_explains_capture_limit_and_hides_unexpected_exception_details(self):
        from mcp.server.mcpserver.exceptions import ToolError
        from evals.operator_tools import create_server, BoundedAPI
        server = create_server()
        api = BoundedAPI('http://localhost:6006', 'viewer', max_bytes=1)
        with patch('evals.runtime.API.call', return_value={'data': [observation()]}), \
                patch('evals.operator_tools.RuntimeEvals.run', side_effect=lambda *a: api.call('/spans')):
            with self.assertRaisesRegex(ToolError, 'payload limit.*narrow'):
                asyncio.run(server.call_tool('run_runtime_evals', {'hours': 24, 'publish': False}))
        with patch('evals.operator_tools.RuntimeEvals.run', side_effect=RuntimeError('sensitive')):
            with self.assertRaises(ToolError) as caught:
                asyncio.run(server.call_tool('run_runtime_evals', {'publish': False}))
            self.assertNotIn('sensitive', str(caught.exception))

    def test_only_operator_loads_eval_tools_and_runbook_is_in_effective_prompt(self):
        from popot_agents.skills import prepare_role_config
        roles = {p.stem: json.loads(p.read_text()) for p in (ROOT / 'config/roles').glob('*.json')}
        operator = roles['project_operator']
        self.assertEqual(operator['mcpServers']['evals'], {
            'optional': True,
            'command': ['python', '/app/evals/operator_tools.py'],
            'tools': ['run_runtime_evals', 'read_eval_report']})
        self.assertEqual({name for name, role in roles.items() if 'evals' in role.get('mcpServers', {})},
                         {'project_operator'})
        self.assertNotIn('PHOENIX_ADMIN_SECRET', operator['env_names'])
        self.assertNotIn('bash', operator['tools'])
        prepared = prepare_role_config(operator)
        for text in ('run_runtime_evals', 'read_eval_report', 'functional_success',
                     'cases.json', 'VIEWER', '64', 'PHOENIX_API_KEY', 'publish=false',
                     'uncovered period', 'continue independent diagnostics'):
            self.assertIn(text, prepared['instructions'])

    def test_operator_can_locate_dashboards_and_query_comparable_metric_evidence(self):
        from popot_agents.skills import prepare_role_config
        operator = json.loads((ROOT / 'config/roles/project_operator.json').read_text())
        instructions = prepare_role_config(operator)['instructions']
        for text in ('http://127.0.0.1:3002/d/popot-evals', 'kind=metrics',
                     'popot_eval_info', 'popot_eval_progress', 'popot_eval_comparison',
                     'popot_eval_value', 'popot_eval_improvement', 'last_over_time',
                     'series', 'baseline', 'baseline − experiment', 'experiment − baseline',
                     'judge_fingerprint', 'self_score', 'display_name', 'Phoenix experiment number'):
            with self.subTest(text=text):
                self.assertIn(text, instructions)

    def test_operator_guidance_covers_current_comparison_limits(self):
        from popot_agents.skills import prepare_role_config
        operator = json.loads((ROOT / 'config/roles/project_operator.json').read_text())
        instructions = prepare_role_config(operator)['instructions']
        for tool in operator['mcpServers']['evals']['tools']:
            self.assertIn('mcp__evals__' + tool, instructions)
        for text in ('compare different dates', 'same cases and repetitions',
                     'different matrix runs', 'judge_score', 'other independently measured metrics',
                     'MCP discovery', 'independent judge', 'telemetry_verification',
                     'Phoenix experiments and saved reports', 'separate retention',
                     'Качество результата', 'Ошибки и повторы'):
            with self.subTest(text=text):
                self.assertIn(text, instructions, 'Runbook must cover: ' + text)

    def test_worker_packages_evaluator_and_local_mcp_entrypoint(self):
        dockerfile = (ROOT / 'ax_local/docker/worker.Dockerfile').read_text()
        ignored = (ROOT / 'ax_local/docker/worker.Dockerfile.dockerignore').read_text()
        for path in ('evals/__init__.py', 'evals/runtime.py', 'evals/metrics.py', 'evals/operator_tools.py', 'evals/config.json'):
            self.assertIn(path, dockerfile)
            self.assertIn('!' + path, ignored)

    def test_deployment_manages_only_the_configured_operator_membership(self):
        from evals.phoenix_providers import provision_operator
        api = Mock()
        viewer = {'id': 'operator', 'email': 'operator@example.com', 'role': {'name': 'VIEWER'}}
        member = {**viewer, 'role': {'name': 'MEMBER'}}
        page = lambda user: {'users': {'edges': [{'node': user}],
                                     'pageInfo': {'hasNextPage': False, 'endCursor': None}}}
        api.query.side_effect = [page(viewer), {'patchUser': {'user': member}}, page(member)]
        result = provision_operator({'email': viewer['email'], 'role': 'MEMBER'}, api)
        self.assertEqual(result['role'], 'MEMBER')
        mutation = api.query.call_args_list[1]
        self.assertEqual(mutation.args[1], {'input': {'userId': 'operator', 'newRole': 'MEMBER'}})
        api.reset_mock()
        api.query.side_effect = [page(member)]
        self.assertEqual(provision_operator({'email': viewer['email'], 'role': 'MEMBER'}, api)['role'], 'MEMBER')
        self.assertEqual(api.query.call_count, 1)


if __name__ == '__main__':
    unittest.main()
