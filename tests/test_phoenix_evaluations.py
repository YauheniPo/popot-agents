"""Public capture, evaluation and comparison contracts."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


class CaptureTests(unittest.TestCase):
    def test_import_waits_for_otlp_span_visibility_only_on_missing_span(self):
        from evals.runtime import write_annotations
        api = Mock()
        api.call.side_effect = [RuntimeError('Phoenix HTTP 404'), {'data': ['annotation']}]
        with patch('time.sleep'):
            self.assertEqual(write_annotations(api, [{'span_id': 'new'}], newly_exported=True), 1)
        self.assertEqual(api.call.call_count, 2)
        api.call.side_effect = RuntimeError('Phoenix HTTP 403')
        with self.assertRaisesRegex(RuntimeError, '403'):
            write_annotations(api, [{'span_id': 'new'}], newly_exported=True)
        self.assertEqual(api.call.call_count, 3)

    def test_ax_finishes_without_scores_or_a_judge(self):
        from evals.baseline import main

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'capture'
            server = (Mock(), Mock(), Mock(), {'evals': {}})
            with patch('sys.argv', ['baseline', '--output', str(directory), '--case', 'binary_artifact']), \
                    patch('evals.baseline.start_server', return_value=server), \
                    patch('evals.baseline.call', return_value={'outcome': {'status': 'completed'}}):
                main()
            report = json.loads((directory / 'report.json').read_text())
            self.assertTrue(report['finished_at'])
            self.assertFalse({'judge', 'passed', 'metrics', 'checks'} & report['results'][0].keys())

    def test_independent_test_receipts_take_precedence_over_claims(self):
        from evals.contracts import evaluate
        result = evaluate('code_fix', {'status': 'completed'}, [], {
            'independent_tests': True, 'independent_exit_code': 1, 'independent_output': 'INDEPENDENT_PAGINATION_OK'})
        self.assertFalse(result['checks']['independent_tests'])


class JudgeTests(unittest.TestCase):
    def test_judge_handling_matches_the_failed_call_not_the_next_success(self):
        from evals.evaluation import evaluate_actions
        from evals.metrics import measure
        from evals.phoenix import build_spans
        row = dict(case_id='test', repetition=1, passed=True, session_id='root',
                   elapsed_seconds=1, started_at_ns=1, finished_at_ns=3, result={'answer': 'Done'})
        events = [{'name': 'bash', 'call_id': key, 'event': kind,
                   'input': {'command': 'test -e file'}, 'output': 'exit_code=' + status}
                  for key, status in [('first', '1'), ('second', '0')] for kind in ('tool_call', 'tool_result')]
        agent, *tools = build_spans(row, events, 'test')[1:]
        agent['attributes']['output.value'] = 'Handled the missing file'
        judge = Mock(tools={'tool_response_handling': object()})
        judge.workflow.return_value = {}
        judge.tool.side_effect = [Mock(score=n, label='correct' if n else 'incorrect', explanation='Checked')
                                  for n in (1, 0)]
        row['evaluations'] = evaluate_actions(judge, [agent, *tools], {'task': 'Check', 'checks': {}}, ['root'])
        self.assertEqual(measure(row, events)['recovered_errors'], 1)

    def test_runtime_default_is_local_even_with_a_cloud_matrix_judge(self):
        from evals.judges import resolve
        api = Mock()
        local = resolve(api, None)
        self.assertEqual(local['model'], 'qwen4:latest')
        self.assertEqual(local['endpoint'], 'http://host.docker.internal:11434')
        api.call.assert_not_called()
        for bad in ['ollama-local/remote:cloud', 'other/foo', 'ollama-local/foo/../../a']:
            with self.assertRaises(ValueError):
                resolve(api, bad)

    def test_selected_phoenix_prompt_version_is_frozen(self):
        from evals.judges import criteria
        api = Mock()
        api.call.side_effect = [
            {'data': [{'type': 'llm', 'id': 'e1', 'name': 'custom',
                       'prompt': {'resolved_prompt_version_id': 'pv1'},
                       'output_configs': [{'name': 'task_completion', 'values': [
                           {'label': 'pass', 'score': 1}, {'label': 'unknown', 'score': None}]}]}]},
            {'data': {'id': 'pv1', 'template_format': 'MUSTACHE', 'template': {'type': 'chat', 'messages': [
                {'role': 'system', 'content': 'rubric'}, {'role': 'user', 'content': '{{evidence}}'}]}}}]
        selected = criteria(api, 'custom')
        self.assertEqual(selected['prompt_version_id'], 'pv1')
        self.assertEqual(selected['messages'][0]['content'], 'rubric')
        self.assertEqual(api.call.call_args.args[0], '/v1/prompt_versions/pv1')

    def test_missing_telemetry_never_becomes_a_semantic_success(self):
        from evals.evaluation import evaluate_workflows
        from evals.runtime import build_report
        from tests.test_runtime_evals import span
        spans = [span()]
        report = build_report(spans, {})
        judge = Mock(config={'model': 'local', 'parameters': {}, 'code_sha256': 'c', 'sdk': 'version',
                             'evaluator': {'id': 'e', 'prompt_version_id': 'p'}})
        evaluate_workflows(report, spans, judge)
        value = report['workflows'][0]['evaluations'][0]
        self.assertEqual(value['label'], 'unknown')
        self.assertIsNone(value['score'])
        self.assertTrue(value['evidence_span_ids'])


class ComparisonTests(unittest.TestCase):
    def test_tool_columns_include_zero_use_but_do_not_invent_missing_samples(self):
        from evals.phoenix import tool_columns
        rows = [{'metrics': {'tool_calls.bash': 2, 'shell_commands': 2}},
                {'metrics': {'tool_calls.read_file': 1, 'shell_commands': 0}},
                {'metrics': {'shell_commands': None}}]
        self.assertEqual(tool_columns(rows), ['tool_calls.bash', 'tool_calls.read_file'])
        self.assertEqual([r['metrics']['tool_calls.bash'] for r in rows], [2, 0, None])

    def test_existing_tool_columns_count_zero_when_no_task_used_that_tool(self):
        from evals.phoenix import configure_metrics
        rows = [{'metrics': {'shell_commands': 0}}, {'metrics': {'shell_commands': None}}]
        api = Mock()
        api.call.return_value = {'data': [{'name': 'popot.eval.tool_calls.bash',
                                          'description': 'Managed Popot metric: Calls per trial · tool_calls.bash',
                                          'optimization_direction': 'NONE'}]}
        with patch('evals.runtime.API', return_value=api):
            configure_metrics('key', rows=rows)
        self.assertEqual([r['metrics']['tool_calls.bash'] for r in rows], [0, None])

    def test_compare_minimizes_cost_and_false_completion_independently_of_success(self):
        from evals.phoenix import configure_metrics
        api = Mock()
        api.call.return_value = {'data': [], 'next_cursor': None}
        with patch('evals.runtime.API', return_value=api):
            configure_metrics('key')
        configs = {c.kwargs['payload']['name']: c.kwargs['payload'] for c in api.call.call_args_list
                   if 'payload' in c.kwargs}
        for name in ('popot.eval.cost_usd', 'popot.judge.false_completion'):
            self.assertEqual(configs[name]['optimization_direction'], 'MINIMIZE')
        self.assertNotIn('upper_bound', configs['popot.eval.cost_usd'])
        self.assertEqual(configs['popot.eval.success_rate']['optimization_direction'], 'MAXIMIZE')
        self.assertEqual(configs['popot.eval.success_rate']['upper_bound'], 1)

    def test_different_tools_only_compare_configurations_and_never_pool_trials(self):
        from evals.compare import compare
        from evals.phoenix import build_spans
        from evals.rating import cohort
        from tests.test_eval_comparison import experiment

        a, b = experiment(), experiment(model='other', score=.5)
        for capture, mode in [(a, 'configured'), (b, 'all-local')]:
            capture['config'].update(tool_mode=mode, roles={'qa': {}}, worker_image='fixed',
                                     source_sha256={'worker': '1'}, evals={'workflow': {'seconds': 1}})
        result = compare(a, b)
        self.assertEqual(result['verdict'], 'configuration_only')
        self.assertNotEqual(cohort(a['config']), cohort({**a['config'], 'tool_mode': 'all-local'}))
        row = dict(case_id='test', repetition=1, passed=True, started_at_ns=1, finished_at_ns=3)
        hashes = [build_spans(row, [], 'test', config=x['config'])[0]['attributes']['baseline.environment_sha256']
                  for x in (a, b)]
        self.assertNotEqual(*hashes)

    def test_modes_and_judge_are_independent_of_performer(self):
        from evals.matrix import main
        for options, repetitions in [([], 5), (['--quick'], 1)]:
            with patch('sys.argv', ['matrix', '--output', 'unused', '--judge', 'ollama-local/qwen4:latest', *options]), \
                    patch('evals.matrix.run') as run:
                main()
            self.assertEqual(run.call_args.kwargs['repetitions'], repetitions)
            self.assertEqual(run.call_args.kwargs['judge'], 'ollama-local/qwen4:latest')

    def test_phoenix_displays_stability_sample_size_and_missing_prices(self):
        from evals.phoenix import experiment_summary

        rows = [dict(case_id='code_fix', repetition=n, passed=n == 1, metrics={'judge_score': .5},
                     model_pin_verified=True, usage_complete=False, gateway_calls=[{}]) for n in (1, 2)]
        summary = experiment_summary({'results': rows, 'planned_runs': 2, 'finished_at': 'done'})
        self.assertEqual(summary['code_fix']['success_rate'], .5)
        self.assertEqual(summary['code_fix']['success_stddev'], .5)
        self.assertEqual(summary['code_fix']['repetitions'], 2)
        self.assertTrue(summary['code_fix']['provisional'])
        self.assertEqual(summary['code_fix']['judge_coverage'], 1)


class RuntimeEvidenceTests(unittest.TestCase):
    def test_workflow_annotations_separate_missing_cost_from_a_free_run(self):
        from evals.runtime import annotate
        from tests.test_trace_analysis import execution
        spans = execution()
        api = Mock()
        api.call.side_effect = lambda *a, **kw: {'data': [{} for _ in kw['payload']['data']]}
        for cost in (None, 0, .04):
            spans[-1]['attributes']['llm.cost.total'] = cost
            annotate(api, spans)
            rows = {a['name']: a for a in api.call.call_args.kwargs['payload']['data']}
            self.assertEqual(rows['workflow.total_tokens']['result']['score'], 10)
            self.assertIn('trace-a-llm', rows['workflow.total_tokens']['metadata']['evidence_span_ids'])
            self.assertEqual(rows['workflow.latency_seconds']['result']['score'], 2)
            self.assertEqual(rows['workflow.cost_usd']['result'].get('score'), cost)
            if cost is None:
                self.assertEqual(rows['workflow.cost_usd']['result']['label'], 'unknown')

    def test_delegation_links_the_recorded_assignment_to_its_own_child(self):
        from evals.evaluation import evaluate_actions
        judge = Mock(tools={})
        judge.workflow.return_value = {'task_completion': {'score': 1, 'label': 'pass', 'explanation': 'Observed'}}
        tool = {'kind': 'TOOL', 'name': 'delegate_task', 'id': 'call', 'parent': 'planner', 'error': False,
                'attributes': {'input.value': {'task': 'Review code'}, 'output.value': {'sessionId': 'child'}}}
        child = {'kind': 'AGENT', 'name': 'qa_engineer', 'id': 'qa', 'parent': 'planner', 'error': False,
                 'attributes': {'popot.agent_session_id': 'child', 'popot.root_session_id': 'parent',
                                'output.value': {'answer': 'All passed'}}}
        grades = evaluate_actions(judge, [tool, child], {'task': 'Send to QA', 'checks': {}}, ['planner'])
        self.assertEqual(grades[-1]['score'], 1)
        self.assertEqual(judge.workflow.call_args.args[0]['task'], 'Review code')
        self.assertIn('call', grades[-1]['evidence_span_ids'])
        tool['attributes']['output.value']['sessionId'] = 'another'
        grades = evaluate_actions(judge, [tool, child], {'task': 'Send to QA', 'checks': {}}, ['planner'])
        self.assertIsNone(grades[-1]['score'])

    def test_completed_status_alone_is_unknown_and_same_session_final_response_is_evidence(self):
        from evals.evaluation import evaluate_workflows
        from evals.runtime import build_report
        from tests.test_runtime_evals import span
        judge = Mock(config={'model': 'local', 'parameters': {}, 'code_sha256': 'c', 'sdk': 'version',
                             'evaluator': {'id': 'e', 'prompt_version_id': 'p'}}, tools={})
        judge.workflow.return_value = {'task_completion': {'score': 1, 'label': 'pass', 'explanation': 'Time reported'}}
        agent = span('AGENT', 'root', **{'input.value': 'Report time', 'popot.outcome': 'completed',
                                        'output.value': {'outcome': {'status': 'completed'}}})
        agent['events'] = [{'name': 'harness_started', 'attributes': {'popot.event.value': '{"run_id":"job"}'}}]
        final = span('LLM', 'final', **{'input.value': 'time', 'output.value': {'choices': [{'message': {
            'content': '{"status":"completed","answer":"09:00 UTC"}'}}]}})
        final['parent_id'] = 'root'
        other = span('LLM', 'other', **{'popot.agent_session_id': 'other', 'output.value': final['attributes']['output.value']})
        for spans, expected in [([agent, other], None), ([agent, final], 1)]:
            report = build_report(spans, {})
            evaluate_workflows(report, spans, judge)
            grade = report['workflows'][0]['evaluations'][0]
            self.assertEqual(grade['score'], expected)
            if expected:
                self.assertIn('final', grade['evidence_span_ids'])
                self.assertIn('09:00 UTC', str(judge.workflow.call_args.args[0]))

    def test_expanding_a_session_does_not_send_other_workflows_to_the_judge(self):
        from evals.runtime import fetch_spans
        from tests.test_runtime_evals import span
        api = Mock()
        active = span('AGENT', 'active')
        other = span('AGENT', 'old')
        other['context']['trace_id'] = 'previous'
        api.call.side_effect = [
            {'data': [active], 'next_cursor': None},
            {'data': [{'trace_id': 'trace', 'spans': [{'span_id': 'active'}]},
                      {'trace_id': 'previous', 'spans': [{'span_id': 'old'}]}], 'next_cursor': None},
            {'data': [other], 'next_cursor': None}]
        selected = fetch_spans(api, 'project', 'start', 'end', complete=True, selected_runs_only=True)
        self.assertEqual([s['context']['span_id'] for s in selected], ['active'])

    def test_child_result_has_role_and_evidence_and_unobserved_recovery_is_unknown(self):
        from evals.evaluation import evaluate_actions
        judge = Mock(tools={})
        judge.workflow.return_value = {name: {'score': 1, 'label': 'pass', 'explanation': 'Observed result'}
                                       for name in ('task_completion', 'recovery', 'delegation')}
        child = {'kind': 'AGENT', 'name': 'qa_engineer', 'id': 'qa', 'parent': 'planner', 'error': False,
                 'attributes': {'popot.agent_session_id': 'child', 'popot.role': 'qa_engineer',
                                'popot.root_session_id': 'parent', 'input.value': 'Test changes',
                                'output.value': {'answer': 'All passed'}}}
        grades = evaluate_actions(judge, [child], {'task': 'Send to QA', 'checks': {}}, ['planner'])
        by_name = {v['name']: v for v in grades}
        self.assertEqual(by_name['recovery']['label'], 'unknown')
        self.assertEqual(by_name['agent_task_completion']['role'], 'qa_engineer')
        self.assertEqual(by_name['agent_task_completion']['evidence_span_ids'], ['qa'])
