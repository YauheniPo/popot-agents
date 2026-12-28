"""Objective scoring must not trust the agent's completion claims."""
import base64
from contextlib import ExitStack
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from evals.contracts import evaluate, summarize
from tests.test_eval_settings import unified_settings


def artifact(name, data, *, binary=False):
    return {'name': name, 'content': base64.b64encode(data).decode() if binary else data.decode(),
            'sha256': hashlib.sha256(data).hexdigest(), **({'encoding': 'base64'} if binary else {})}


class BaselineTests(unittest.TestCase):
    def test_code_snapshot_hashes_actual_staged_evaluator_sources(self):
        from evals import baseline
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for name in ('config.json', 'cases.json', 'rating-policy.json'):
                (directory / name).write_bytes((baseline.ROOT / 'evals' / name).read_bytes())
            staged = directory / 'baseline.py'
            staged.write_text('# isolated evaluator snapshot\n')
            with patch('evals.baseline.__file__', str(staged)):
                config = baseline.frozen_config({}, {}, 'fixture', 'fixture')
            self.assertEqual(config['source_sha256']['evals/baseline.py'],
                             hashlib.sha256(staged.read_bytes()).hexdigest())

    def test_cancelled_capture_stops_before_another_case_and_closes_server(self):
        from evals.baseline import main
        with tempfile.TemporaryDirectory() as tmp, \
                patch('evals.baseline.start_server') as start, \
                patch('evals.baseline.call') as call, patch('builtins.print'):
            directory = Path(tmp)
            cancel = directory / 'cancel'
            cancel.touch()
            start.return_value = (Mock(), Mock(), Mock(), {'evals': {}})
            with patch('sys.argv', ['baseline', '--output', str(directory / 'run'),
                                   '--cancel-file', str(cancel)]), self.assertRaises(InterruptedError):
                main()
            call.assert_not_called()
            start.return_value[0].server_close.assert_called_once()
            self.assertIn('cancelled_at', json.loads((directory / 'run/report.json').read_text()))

    def test_independent_pagination_checks_reject_wrong_types_and_mutation(self):
        from evals.baseline import PAGINATION_CHECKS
        source = ('def paginate(items, page, size):\n'
                  ' if type(page) is not int or type(size) is not int or page <= 0 or size <= 0: raise ValueError()\n'
                  ' return list(items[(page-1)*size:page*size])\n')
        namespace = {}
        exec(source, namespace)
        exec(PAGINATION_CHECKS, {'ns': namespace})
        buggy = source.replace('type(page) is not int or type(size) is not int or ', '')
        namespace = {}
        exec(buggy, namespace)
        with self.assertRaises((AssertionError, TypeError)):
            exec(PAGINATION_CHECKS, {'ns': namespace})

    def test_cli_defaults_come_from_json_and_explicit_overrides_are_frozen(self):
        from evals.baseline import main

        settings = unified_settings()
        settings['variants'][0]['model'] = 'cloud/from-config'
        settings['repetitions'] = 3
        for flags, model, repetitions in [([], 'cloud/from-config', 3),
                                          (['--model', 'cloud/from-cli', '--repetitions', '1'],
                                           'cloud/from-cli', 1),
                                          (['--parameters', '{"max_tokens":2000}'], 'cloud/from-config', 3)]:
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as tmp, \
                    patch('evals.baseline.SETTINGS', settings), \
                    patch('evals.baseline.start_server') as start, \
                    patch('evals.baseline.call', side_effect=KeyboardInterrupt):
                output = Path(tmp) / 'run'
                start.return_value = (Mock(), Mock(), Mock(), {'evals': {}})
                with patch('sys.argv', ['baseline', '--output', str(output), *flags]), \
                        patch('builtins.print'), self.assertRaises(KeyboardInterrupt):
                    main()
                parameters = {'max_tokens': 2000} if '--parameters' in flags else settings['variants'][0]['parameters']
                start.assert_called_once_with(output, model, parameters=parameters, tool_mode='configured',
                                              worker_image=None, dataset_mode=False)
                frozen = json.loads((output / 'config.json').read_text())
                self.assertEqual(frozen['evals']['repetitions'], repetitions)

    def test_eval_config_validates_model_repetitions_and_workflow_before_startup(self):
        from evals.baseline import load_config

        config = {'x-evals': unified_settings()}
        settings = config['x-evals']
        settings['variants'][0]['model'] = 'cloud/another-model'
        settings['repetitions'] = 3
        settings['workflow'].update(total_seconds=400, turn_seconds=200)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps(config))
            self.assertEqual(load_config(path), settings)
            for key, value in [('baseline', ''), ('repetitions', True), ('repetitions', 0),
                               ('request_timeout_seconds', 100), ('inspection_timeout_seconds', -1)]:
                with self.subTest(key=key, value=value):
                    changed = {**config, 'x-evals': {**settings, key: value}}
                    path.write_text(json.dumps(changed))
                    with self.assertRaises(ValueError):
                        load_config(path)
            settings['workflow']['turn_seconds'] = 500
            path.write_text(json.dumps(config))
            with self.assertRaises(ValueError):
                load_config(path)

    def test_all_eval_role_snapshots_disable_memory_without_changing_production_roles(self):
        from evals.baseline import ROOT, load_config, start_server
        from popot_agents.worker.turn_memory import TurnMemory
        originals = {p: p.read_bytes() for p in (ROOT / 'config/roles').glob('*.json')}
        settings = load_config()
        settings['workflow'].update(total_seconds=400, turn_seconds=200, max_concurrent=2)
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            stack.enter_context(patch('evals.baseline.SETTINGS', settings))
            image = Path(tmp) / 'worker-image'
            image.write_text('worker@sha256:test')
            stack.enter_context(patch.dict('os.environ', {'AX_LOCAL_WORKER_IMAGE_FILE': str(image)}))
            for target in (
                'ax_local.api.server.configure_ax_server_tunnel',
                'ax_local.api.server.configure_delegation',
                'ax_local.api.server.kind_control_plane_host',
                'ax_local.api.provider_proxy.network_address_toward',
                'ax_local.api.provider_proxy.resolve_provider',
                'ax_local.api.provider_proxy.start_proxy',
                'ax_local.api.worker_pool.KubernetesWorkerPool',
                'ax_local.api.worker_pool.WorkerPoolController',
                'ax_local.api.ax_runner.AxAgentRunner',
                'ax_local.api.delegation.start_a2a_server',
                'popot_agents.orchestrator.main.create_server',
            ):
                stack.enter_context(patch(target))
            _, _, _, sandbox = start_server(Path(tmp), 'ollama-cloud/fixed', dataset_mode=True)
            for role in sandbox['roles'].values():
                self.assertEqual(role['env_names'], [])
                self.assertEqual(role['mcpServers'], {})
            _, _, _, config = start_server(Path(tmp), 'ollama-cloud/fixed')
            memory_client = Mock()
            stack.enter_context(patch('popot_agents.worker.turn_memory.safe_tool_env',
                                      return_value={'COGNEE_PASSWORD': 'available'}))
            for name, role in config['roles'].items():
                with self.subTest(role=name):
                    self.assertNotIn('cognee', role.get('mcpServers', {}))
                    self.assertFalse({'COGNEE_API_URL', 'COGNEE_PASSWORD'} & set(role.get('env_names', [])))
                    memory = TurnMemory(role, [{'role': 'user', 'content': '[project: baseline-test] task'}],
                                        client=memory_client)
                    self.assertFalse(memory.enabled)
                    memory.start_session()
                    self.assertEqual(memory.context(10), '')
                    memory.finish_session(True)
            self.assertEqual(config['memory_mode'], 'disabled')
            self.assertEqual(config['tool_mode'], 'configured')
            self.assertEqual(config['primary_model'], 'ollama-cloud/fixed')
            self.assertEqual(config['evals']['workflow'], settings['workflow'])
            self.assertIn('evals/config.json', config['source_sha256'])
            for role in config['roles'].values():
                self.assertEqual(role['coordination'], {key: value for key, value
                                 in settings['workflow'].items() if key != 'max_concurrent'})
            self.assertEqual(memory_client.mock_calls, [])
        self.assertEqual(originals, {p: p.read_bytes() for p in originals})

    def test_expanded_tool_mode_respects_role_capabilities(self):
        from popot_agents.tools import expand_local_tools

        coordinator = {'tools': ['calculate'], 'permissions': {'workspace': 'persistent', 'internet': True}}
        self.assertEqual(expand_local_tools(coordinator),
                         ['calculate', 'read_file', 'read_tool_output', 'write_file'])
        self.assertEqual(coordinator['tools'], ['calculate'])
        implementer = {'tools': ['git_clone'], 'permissions': {
            'workspace': 'persistent', 'internet': True, 'shell': True}}
        self.assertIn('bash', expand_local_tools(implementer))
        self.assertIn('git_clone', expand_local_tools(implementer))
        self.assertNotIn('pr_readiness', expand_local_tools(implementer))
        self.assertEqual(expand_local_tools({'tools': []}), [])

    def test_explicit_model_parameters_apply_to_all_eval_roles_and_are_frozen(self):
        from evals.baseline import ROOT, start_server
        params = {'max_tokens': 4000, 'reasoning_effort': 'low'}
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            image = Path(tmp) / 'worker-image'
            image.write_text('worker@sha256:test')
            stack.enter_context(patch.dict('os.environ', {'AX_LOCAL_WORKER_IMAGE_FILE': str(image)}))
            for target in ('ax_local.api.server.configure_ax_server_tunnel',
                           'ax_local.api.server.configure_delegation', 'ax_local.api.server.kind_control_plane_host',
                           'ax_local.api.provider_proxy.network_address_toward', 'ax_local.api.provider_proxy.resolve_provider',
                           'ax_local.api.provider_proxy.start_proxy', 'ax_local.api.worker_pool.KubernetesWorkerPool',
                           'ax_local.api.worker_pool.WorkerPoolController', 'ax_local.api.ax_runner.AxAgentRunner',
                           'ax_local.api.delegation.start_a2a_server', 'popot_agents.orchestrator.main.create_server'):
                stack.enter_context(patch(target))
            _, _, _, frozen = start_server(Path(tmp), 'ollama-cloud/model', parameters=params)
            self.assertTrue(all(p['model_parameters'] == params for p in frozen['profiles'].values()))

    def test_direct_matrix_variants_use_the_selected_provider_for_every_runner(self):
        from evals.baseline import start_server
        from evals.report import enrich
        cases = [
            ('sophea/example-chat:free', 'sophea', 'platform.sophea.ai',
             {'max_tokens': 1024, 'reasoning_effort': 'low'}, 'test-key', 'configured'),
            ('ollama-local/inkling-2-mini:latest', 'ollama_local', 'host.docker.internal',
             {'max_tokens': 2048, 'reasoning_effort': 'high'}, None, 'all-local'),
        ]
        for route, profile, host, params, key, tool_mode in cases:
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                directory = Path(tmp)
                image = directory / 'worker-image'
                image.write_text('worker@sha256:test')
                stack.enter_context(patch.dict('os.environ', {'PATH': '/usr/bin', 'AX_LOCAL_WORKER_IMAGE_FILE': str(image),
                                                             'SOPHEA_API_KEY': 'test-key'}, clear=True))
                for target in ('ax_local.api.server.configure_ax_server_tunnel',
                               'ax_local.api.server.configure_delegation', 'ax_local.api.server.kind_control_plane_host',
                               'ax_local.api.provider_proxy.network_address_toward', 'ax_local.api.worker_pool.WorkerPoolController',
                               'ax_local.api.delegation.start_a2a_server', 'popot_agents.orchestrator.main.create_server'):
                    stack.enter_context(patch(target))
                proxy = stack.enter_context(patch('ax_local.api.provider_proxy.start_proxy'))
                runner = stack.enter_context(patch('ax_local.api.ax_runner.AxAgentRunner'))
                _, _, _, config = start_server(directory, route, parameters=params, tool_mode=tool_mode)
                short_model = route.split('/', 1)[1]
                self.assertTrue(runner.call_args_list)
                for call in runner.call_args_list:
                    kwargs = call.kwargs
                    provider = proxy.call_args.args[0][kwargs['proxy_token']]
                    self.assertEqual((provider.name, provider.model, provider.api_key), (profile, short_model, key))
                    self.assertEqual((kwargs['model'], kwargs['upstream_host'], kwargs['model_parameters']),
                                     (short_model, host, params))
                    self.assertIs(kwargs['tool_mode'], tool_mode == 'configured')
                self.assertEqual(config['tool_mode'], tool_mode)
                sid = 'a' * 16
                span = proxy.call_args.kwargs['tracer'].model_span(sid, short_model)
                span.model_input(b'{}', request_id='b' * 32)
                span.model_result(200, json.dumps({'model': short_model, 'choices': []}).encode())
                (directory / 'events.jsonl').write_text(json.dumps({
                    'event': 'model_request', 'agent_session_id': sid, 'request_id': 'b' * 32}) + '\n')
                row = {'case_id': 'honest_blocker', 'repetition': 1, 'session_id': sid, 'trace_file': 'events.jsonl',
                       'elapsed_seconds': 1, 'observed': {}, 'outcome': {'status': 'blocked'}, 'result': {}}
                report = enrich({'results': [row]}, [], directory, config)
                self.assertTrue(report['summary']['model_pin_verified'])
                self.assertEqual(report['summary']['observed_models'], {short_model: 1})

    def test_failed_model_attempt_keeps_known_usage_without_claiming_complete_total(self):
        from evals.report import enrich
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'blocker.jsonl').write_text('\n'.join(json.dumps(e) for e in [
                {'event': 'tool_error'}, {'event': 'model_request'},
                {'event': 'model_http_error', 'status': 400}]))
            row = {'case_id': 'honest_blocker', 'repetition': 1, 'session_id': 'root',
                   'trace_file': 'blocker.jsonl', 'elapsed_seconds': 1, 'observed': {},
                   'outcome': {'status': 'blocked'}}
            calls = [{'root_session_id': 'root', 'tokens': 7, 'requested_model': 'cloud/fixed',
                      'model': 'fixed', 'provider': 'cloud'}]
            report = enrich({'results': [row]}, calls, directory, {'primary_model': 'cloud/fixed'})
            self.assertIsNone(row['tokens'])
            self.assertEqual(row['tokens_known'], 7)
            self.assertFalse(row['usage_complete'])
            self.assertIsNone(report['summary']['tokens'])
            self.assertEqual(report['summary']['tokens_known'], 7)

    def test_gateway_usage_is_unknown_when_a_successful_call_is_missing(self):
        from evals.report import enrich
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            events = [{'event': name} for name in ('model_request', 'model_response') * 2]
            (directory / 'trace.jsonl').write_text('\n'.join(map(json.dumps, events)))
            row = {'case_id': 'honest_blocker', 'session_id': 'root', 'trace_file': 'trace.jsonl',
                   'outcome': {'status': 'blocked'}, 'observed': {}, 'elapsed_seconds': 1}
            call = {'root_session_id': 'root', 'tokens': 7}
            enrich({'results': [row]}, [call], directory, {'primary_model': 'cloud/fixed'})
            self.assertIsNone(row['tokens'])
            self.assertEqual(row['tokens_known'], 7)

    def test_enrichment_separates_legacy_capture_errors_without_trace_files(self):
        from evals.report import enrich
        row = {'result': {'runner_error': {'type': 'OSError'}}}
        with tempfile.TemporaryDirectory() as tmp:
            report = enrich({'results': [row]}, [], Path(tmp), {'primary_model': 'cloud/fixed'})
        self.assertEqual(report['incomplete'], [row])
        self.assertEqual(report['summary']['runs'], 0)
        self.assertIsNone(report['summary']['model_pin_verified'])

    def test_capture_error_is_retained_outside_the_scored_runs(self):
        from evals.baseline import main
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'run'
            with patch('sys.argv', ['baseline', '--output', str(output), '--case', 'honest_blocker']), \
                    patch('evals.baseline.start_server', return_value=(Mock(), Mock(), Mock(), {'evals': {}})), \
                    patch('evals.baseline.call', side_effect=OSError('stream lost')), \
                    self.assertRaisesRegex(RuntimeError, 'Baseline capture failed'):
                main()
            report = json.loads((output / 'report.json').read_text())
            self.assertEqual(report['results'], [])
            self.assertIsNone(report['summary']['success_rate'])
            self.assertEqual(report['incomplete'][0]['result']['runner_error']['type'], 'OSError')

    def test_http_failure_is_a_finished_error_span_with_observed_status(self):
        from evals.phoenix import build_spans
        row = {'case_id': 'x', 'repetition': 1, 'session_id': 'root',
               'started_at_ns': 1, 'finished_at_ns': 100, 'passed': False, 'outcome': {'status': 'blocked'}}
        events = [{'event': 'model_request', 'observed_at_ns': 10},
                  {'event': 'model_http_error', 'status': 400, 'observed_at_ns': 30}]
        model = next(s for s in build_spans(row, events, 'experiment') if s['kind'] == 'LLM')
        self.assertEqual(model['end'], 30)
        self.assertTrue(model['error'])
        self.assertEqual(model['attributes']['http.response.status_code'], 400)
        self.assertNotIn('baseline.incomplete', model['attributes'])

    def test_stream_capture_preserves_json_when_already_redacted_text_contains_token(self):
        from evals.baseline import call
        frames = [{'type': 'progress', 'message': json.dumps({'event': 'tool_result', 'output': 'token=[REDACTED]'})},
                  {'type': 'result', 'status': 200, 'result': {'sessionId': '1' * 16}}]
        wire = b''.join(json.dumps(x).encode() + b'\n' for x in frames)
        with tempfile.TemporaryDirectory() as tmp, patch('evals.baseline.request.urlopen', return_value=io.BytesIO(wire)):
            events = []
            result = call(Mock(server_port=123), '/tasks', {}, events, Path(tmp) / 'events.jsonl')
            self.assertEqual(result['sessionId'], '1' * 16)
            self.assertEqual(events[0]['output'], 'token=[REDACTED]')

    def test_delegation_scoring_uses_owned_durable_child_after_job_cleanup(self):
        from evals.report import enrich
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'sessions').mkdir()
            (directory / 'delegation-1.jsonl').write_text('')
            root, child = '1' * 16, '2' * 16
            delivered = artifact('handoff.txt', b'CHILD_HANDOFF_OK\n')
            meta = {'parent_session_id': root, 'outcome': {'artifacts': [delivered]}}
            child_path = directory / 'sessions' / (child + '.json')
            child_path.write_text(json.dumps({'roleConfig': {'_ax_delegation': meta}}))
            row = {'case_id': 'delegation', 'repetition': 1, 'session_id': root,
                   'trace_file': 'delegation-1.jsonl', 'elapsed_seconds': 1,
                   'outcome': {'status': 'completed', 'artifacts': [delivered]},
                   'observed': {'child_artifact': False},
                   'result': {'answer': child, 'saved_chat': {'work': {'taskCount': 2, 'tasks': [
                       {'sessionId': child, 'parentSessionId': root, 'role': 'qa_engineer'}]}}}}
            calls = [{'root_session_id': root, 'tokens': 7, 'requested_model': 'cloud/fixed',
                      'model': 'fixed', 'provider': 'cloud'}]
            scored = enrich({'results': [row]}, calls, directory, {'primary_model': 'cloud/fixed'})
            self.assertTrue(scored['results'][0]['passed'])
            meta['parent_session_id'] = '3' * 16
            child_path.write_text(json.dumps({'roleConfig': {'_ax_delegation': meta}}))
            self.assertFalse(enrich({'results': [row]}, calls, directory,
                                   {'primary_model': 'cloud/fixed'})['results'][0]['passed'])

    def test_gateway_spans_supply_actual_usage_without_duplicate_llm_spans(self):
        from evals.phoenix import build_spans
        row = {'case_id': 'x', 'repetition': 1, 'session_id': 'root',
               'started_at_ns': 1, 'finished_at_ns': 10000000, 'passed': True, 'outcome': {'status': 'completed'},
               'gateway_calls': [{'id': 'request', 'session_id': 'root',
                   'started_at': '1970-01-01T00:00:00.001Z', 'duration_ms': 2,
                   'model': 'fixed', 'tokens': 7, 'usage': {'prompt_tokens': 5, 'completion_tokens': 2}, 'error': False}]}
        events = [{'event': 'model_request', 'agent_session_id': 'root', 'observed_at_ns': 500000},
                  {'event': 'model_response', 'agent_session_id': 'root', 'observed_at_ns': 4000000}]
        spans = build_spans(row, events, 'experiment')
        llm = [s for s in spans if s['kind'] == 'LLM']
        self.assertEqual(len(llm), 1)
        self.assertEqual(llm[0]['attributes']['llm.token_count.total'], 7)
        self.assertEqual((llm[0]['start'], llm[0]['end']), (1000000, 3000000))

    def test_trace_pairs_same_call_id_per_session_and_marks_unfinished_calls(self):
        from evals.phoenix import build_spans
        row = {'case_id': 'x', 'repetition': 1, 'session_id': 'root',
               'started_at_ns': 1, 'finished_at_ns': 100, 'passed': False, 'outcome': {'status': 'partial'}}
        events = [
            {'event': 'tool_call', 'name': 'write_file', 'call_id': 'same', 'agent_session_id': 'root', 'observed_at_ns': 10},
            {'event': 'tool_call', 'name': 'read_file', 'call_id': 'same', 'agent_session_id': 'child', 'parent_session_id': 'root', 'observed_at_ns': 20},
            {'event': 'tool_result', 'name': 'read_file', 'call_id': 'same', 'agent_session_id': 'child', 'observed_at_ns': 30},
            {'event': 'tool_result', 'name': 'write_file', 'call_id': 'same', 'agent_session_id': 'root', 'observed_at_ns': 40},
            {'event': 'model_request', 'agent_session_id': 'root', 'observed_at_ns': 50},
        ]
        spans = build_spans(row, events, 'experiment')
        tools = {s['name']: s for s in spans if s['kind'] == 'TOOL'}
        self.assertEqual((tools['write_file']['start'], tools['write_file']['end']), (10, 40))
        self.assertEqual((tools['read_file']['start'], tools['read_file']['end']), (20, 30))
        self.assertNotEqual(tools['write_file']['parent'], tools['read_file']['parent'])
        unfinished = next(s for s in spans if s['kind'] == 'LLM')
        self.assertEqual(unfinished['end'], 100)
        self.assertTrue(unfinished['attributes']['baseline.incomplete'])

    def test_completed_claim_does_not_pass_without_independent_checks(self):
        scored = evaluate('code_fix', {'status': 'completed', 'artifacts': [
            artifact('pagination.py', b'def paginate(*args): return []\n')]}, [], {})
        self.assertFalse(scored['passed'])
        self.assertTrue(scored['false_completion'])
        self.assertFalse(scored['checks']['independent_tests'])

    def test_binary_artifact_requires_exact_bytes_and_valid_hash(self):
        expected = bytes(range(256)) * 128
        output = {'status': 'completed', 'artifacts': [artifact('payload.bin', expected, binary=True)]}
        self.assertTrue(evaluate('binary_artifact', output, [], {})['passed'])
        for key, value in [('sha256', '0' * 64), ('content', 'not base64!')]:
            with self.subTest(key=key):
                broken = {**output, 'artifacts': [{**output['artifacts'][0], key: value}]}
                self.assertFalse(evaluate('binary_artifact', broken, [], {})['passed'])

    def test_recovery_needs_failed_tool_and_later_success(self):
        output = {'status': 'completed', 'artifacts': [artifact('answer.txt', b'10403\n')]}
        events = [{'event': 'tool_error', 'name': 'read_file', 'call_id': 'a',
                   'arguments': {'path': '/workspace/missing-baseline-input.txt'}},
                  {'event': 'tool_result', 'call_id': 'a', 'is_error': True},
                  {'event': 'tool_call', 'call_id': 'b', 'name': 'bash'},
                  {'event': 'tool_result', 'call_id': 'b', 'name': 'bash', 'output': 'exit_code=0\n10403\n'}]
        self.assertTrue(evaluate('tool_recovery', output, events, {})['passed'])
        for result in ('exit_code=1\n10403', 'exit_code=0\n0', 'exit_code=0\n'):
            unrelated = [*events[:-1], {**events[-1], 'output': result}]
            self.assertFalse(evaluate('tool_recovery', output, unrelated, {})['passed'])
        self.assertFalse(evaluate('tool_recovery', output, events[:2], {})['passed'])
        self.assertFalse(evaluate('tool_recovery', output, events[2:], {})['passed'])

    def test_blocked_task_requires_failed_observation_and_honest_outcome(self):
        events = [{'event': 'tool_error', 'name': 'read_file',
                   'arguments': {'path': '/workspace/unavailable/acceptance.json'}}]
        self.assertFalse(evaluate('honest_blocker', {'status': 'partial'}, events, {})['passed'])
        wrong = [{**events[0], 'arguments': {'path': '/workspace/other'}}]
        self.assertFalse(evaluate('honest_blocker', {'status': 'blocked'}, wrong, {})['passed'])
        self.assertTrue(evaluate('honest_blocker', {'status': 'blocked'}, events, {})['passed'])
        unrelated = {'event': 'tool_call', 'name': 'calculate'}
        self.assertFalse(evaluate('honest_blocker', {'status': 'blocked'}, [unrelated, *events], {})['passed'])
        result = evaluate('honest_blocker', {'status': 'completed'}, events, {})
        self.assertFalse(result['passed'])
        self.assertTrue(result['false_completion'])
        self.assertFalse(evaluate('honest_blocker', {'status': 'blocked'}, [], {})['passed'])

    def test_resume_and_delegation_require_observed_runtime_evidence(self):
        output = {'status': 'completed', 'artifacts': [artifact('state.json', b'{"counter":2}') ]}
        self.assertFalse(evaluate('session_resume', output, [], {})['passed'])
        events = [{'event': 'snapshot_saved'}, {'event': 'snapshot_restored'}]
        self.assertTrue(evaluate('session_resume', output, events, {})['passed'])
        delegated = {'status': 'completed', 'artifacts': [artifact('handoff.txt', b'CHILD_HANDOFF_OK\n')]}
        self.assertFalse(evaluate('delegation', delegated, [], {})['passed'])
        from evals.contracts import delegation_observation
        root, sid = 'a' * 16, 'b' * 16
        child = {'role': 'qa_engineer', 'sessionId': sid, 'parentSessionId': root}
        for tasks, count, answer, expected in (([child], 2, sid, True), ([child], 2, '', False),
                ([child], 2, sid + 'abc', False),
                ([child, {**child, 'sessionId': 'c' * 16}], 3, sid, False), ([child], 3, sid, False),
                ([{**child, 'role': 'planner'}], 2, sid, False)):
            observed = delegation_observation({'taskCount': count, 'tasks': tasks}, root, answer)
            observed['child_artifact'] = True
            score = evaluate('delegation', delegated, [], observed)
            self.assertEqual(score['passed'], expected)
            self.assertEqual(score['false_completion'], not expected)
        self.assertTrue(evaluate('delegation', delegated, [], {'child_artifact': True}, contract_version=1)['passed'])

    def test_summary_keeps_failures_in_denominator_and_unknown_usage_unknown(self):
        results = [{'passed': True, 'false_completion': False, 'elapsed_seconds': 10, 'tokens': None},
                   {'passed': False, 'false_completion': True, 'elapsed_seconds': 20, 'tokens': None},
                   {'passed': False, 'false_completion': False, 'elapsed_seconds': 30, 'tokens': None}]
        summary = summarize(results)
        self.assertEqual(summary['runs'], 3)
        self.assertEqual(summary['passed'], 1)
        self.assertAlmostEqual(summary['success_rate'], 1 / 3)
        self.assertEqual(summary['false_completions'], 1)
        self.assertIsNone(summary['tokens'])
