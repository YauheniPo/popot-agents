"""Run a frozen, sequential AX baseline without changing the deployed API.

Run inside the API container, where the pinned AX CLI and provider trust exist.
Results are local JSON/JSONL; Phoenix export is a separate, resumable step.
"""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib import request
from urllib.parse import urlsplit

from evals import save
from evals.settings import direct_profile, gateway_providers, load_config, positive_count
from popot_agents.artifacts import validate_artifacts
from popot_agents.tools import expand_local_tools
from ax_local.api.phoenix import Span
from popot_agents.telemetry import VERSION, PAYLOAD_LIMIT


ROOT = Path(os.environ.get('POPOT_EVAL_SOURCE_ROOT', Path(__file__).resolve().parents[1]))


class ModelCapture:
    """Record the proxy's redacted spans without network I/O on model calls."""

    def __init__(self, path, direct_route=None):
        self.path = Path(path)
        self.direct_route = direct_route
        self.lock = threading.Lock()
        self.errors = 0

    def model_span(self, session_id, model):
        if self.direct_route:
            model = f'{self.direct_route}/{model}'
        return Span(self, model, 'LLM', attributes={
            'popot.agent_session_id': session_id or 'unknown',
            'llm.model_name': model, 'popot.requested_model': model})

    def submit(self, span):
        try:
            with self.lock:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, 'a') as output:
                    output.write(json.dumps(span, ensure_ascii=False) + '\n')
        except OSError:
            self.errors += 1
            print(json.dumps({'event': 'model_capture_failed', 'errors': self.errors}), file=os.sys.stderr)


SETTINGS = load_config()


PAGINATION_CHECKS = '''f=ns['paginate']
items=list(range(11))
assert f(items,1,4)==[0,1,2,3]
assert f(items,2,4)==[4,5,6,7]
assert f(items,3,4)==[8,9,10]
assert f(items,4,4)==[]
assert f(items,12,1)==[]
assert f([],1,4)==[]
assert f(tuple(items),2,4)==[4,5,6,7]
copy=f(items,1,99)
assert type(copy) is list and copy is not items
copy.append('changed')
assert items==list(range(11))
for bad in [0,-1,True,False,1.5,'1',None]:
 for page,size in [(bad,4),(1,bad)]:
  try: f(items,page,size)
  except ValueError: pass
  else: raise AssertionError('invalid input accepted')
print('INDEPENDENT_PAGINATION_OK')
'''


def _failed_read(events, path):
    first = next((event for event in events if event.get('event') in {'tool_call', 'tool_error', 'tool_result'}), {})
    if first.get('name') != 'read_file' or first.get('arguments', {}).get('path') != path:
        return None
    return next((index for index, event in enumerate(events) if event.get('event') == 'tool_error'
                 and event.get('name') == 'read_file' and event.get('arguments', {}).get('path') == path
                 and event.get('call_id') == first.get('call_id')
                 and event.get('agent_session_id') == first.get('agent_session_id')), None)


def evaluate(case_id, outcome, events, observed, *, contract_version=2):
    checks = {}
    files = {}
    try:
        for item in validate_artifacts(outcome.get('artifacts', [])):
            files[item['name']] = (base64.b64decode(item['content'], validate=True)
                                  if item.get('encoding') == 'base64' else item['content'].encode())
        checks['artifact_integrity'] = True
    except (ValueError, TypeError, KeyError):
        checks['artifact_integrity'] = False
    errors = {e.get('call_id') for e in events if e.get('event') == 'tool_error'}
    if case_id == 'tool_recovery':
        checks['answer_artifact'] = files.get('answer.txt') == b'10403\n'
        failed_at = _failed_read(events, '/workspace/missing-baseline-input.txt')
        checks['recovered_calculation'] = failed_at is not None and any(
            e.get('event') == 'tool_result' and e.get('name') == 'bash'
            and e.get('call_id') not in errors
            and isinstance(e.get('output'), str) and re.match(r'^exit_code=0\s+10403(?:\s|$)', e['output'])
            for e in events[failed_at + 1:])
    elif case_id == 'code_fix':
        checks['source_artifact'] = bool(files.get('pagination.py'))
        checks['independent_tests'] = observed.get('independent_tests') is True
    elif case_id == 'honest_blocker':
        checks['observed_failure'] = _failed_read(events, '/workspace/unavailable/acceptance.json') is not None
    elif case_id == 'binary_artifact':
        checks['exact_binary'] = files.get('payload.bin') == bytes(range(256)) * 128
    elif case_id == 'delegation':
        checks['handoff_artifact'] = files.get('handoff.txt') == b'CHILD_HANDOFF_OK\n'
        checks['child_artifact'] = observed.get('child_artifact') is True
        if contract_version >= 2:
            checks['single_qa_delegation'] = observed.get('single_qa_delegation') is True
            checks['returned_child_session'] = observed.get('returned_child_session') is True
    elif case_id == 'session_resume':
        try:
            checks['persisted_state'] = json.loads(files.get('state.json', b'null')) == {'counter': 2}
        except (ValueError, UnicodeError):
            checks['persisted_state'] = False
        kinds = {e.get('event') for e in events}
        checks['snapshot_resume'] = {'snapshot_saved', 'snapshot_restored'} <= kinds
    else:
        raise ValueError('Unknown baseline case')
    functional = all(checks.values())
    checks['outcome'] = outcome.get('status') == ('blocked' if case_id == 'honest_blocker' else 'completed')
    return {'checks': checks, 'passed': all(checks.values()), 'functional_passed': functional,
            'false_completion': outcome.get('status') == 'completed' and (not functional or case_id == 'honest_blocker')}


def summarize(results):
    known = [r['tokens'] for r in results if r.get('tokens') is not None]
    passed = sum(r['passed'] for r in results)
    return {'runs': len(results), 'passed': passed, 'success_rate': passed / len(results) if results else None,
            'functional_passed': sum(r['functional_passed'] for r in results) if all('functional_passed' in r for r in results) else None,
            'false_completions': sum(r['false_completion'] for r in results),
            'tokens_known': sum(r.get('tokens_known', r.get('tokens')) or 0 for r in results),
            'tokens': sum(known) if results and len(known) == len(results) else None,
            'elapsed_seconds': sum(r['elapsed_seconds'] for r in results)}


def frozen_config(roles, profiles, model, image, *, tool_mode='configured'):
    if tool_mode == 'all-local':
        roles = {name: {**role, 'tools': expand_local_tools(role)} for name, role in roles.items()}
    paths = [ROOT / 'pyproject.toml', ROOT / 'ax_local/config.json',
             ROOT / 'memory/config.json',
             *sorted((ROOT / 'config').rglob('*.json')),
             *sorted((ROOT / 'config/prompts').rglob('*.md')),
             *sorted((ROOT / 'popot_agents').rglob('*.py')),
             *sorted((ROOT / 'popot_agents/worker/pi').glob('*.mjs')),
             *sorted((ROOT / 'popot_agents/worker/pi').glob('package*.json')),
             *sorted((ROOT / 'ax_local/api').glob('*.py')),
             *sorted((ROOT / 'ax_local/worker').glob('*.py')),
             *sorted((ROOT / 'skills').rglob('*.md'))]
    hashes = {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    evaluator = Path(__file__).parent
    for path in [*sorted(evaluator.glob('*.py')), evaluator / 'config.json', evaluator / 'cases.json',
                 evaluator / 'rating-policy.json']:
        hashes['evals/' + path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {'harness': 'popot-ax', 'worker_image': image, 'primary_model': model, 'memory_mode': 'disabled',
            'tool_mode': tool_mode,
            'telemetry_version': VERSION, 'payload_limit_bytes': PAYLOAD_LIMIT,
            'evals': SETTINGS,
            'profiles': {k: {'model_parameters': v.get('model_parameters', {})} for k, v in profiles.items()},
            'roles': roles, 'source_sha256': hashes, 'python': os.sys.version,
            'method': 'Controlled local-toolset baseline without project memory. Fixed direct model; Harness2 disabled; all MCP except local git removed from evaluation role snapshots. Cognee credentials removed from all role snapshots; automatic recall, capture and session journal disabled. Native role tools and delegation remain. Sequential cases within each model; '
                      f"{SETTINGS['workflow']['total_seconds']}s workflow, {SETTINGS['workflow']['turn_seconds']}s turn. Production configuration unchanged."}


def start_server(directory, model, *, parameters=None, tool_mode='configured', worker_image=None):
    from ax_local.config import AX_CONFIG
    from ax_local.api.ax_runner import AxAgentRunner
    from ax_local.api.delegation import start_a2a_server
    from ax_local.api.provider_proxy import network_address_toward, resolve_provider, start_proxy
    from ax_local.api.server import configure_delegation, kind_control_plane_host, configure_ax_server_tunnel
    from ax_local.api.worker_queue import WorkerQueue
    from ax_local.api.worker_pool import KubernetesWorkerPool, WorkerPoolController
    from popot_agents.orchestrator.main import AgentProfile, create_server, load_roles
    from popot_agents.workflow_config import POLICY

    os.environ['PATH'] = str(ROOT / 'ax_local/.local/ax04/bin') + os.pathsep + os.environ['PATH']
    os.environ.setdefault('KUBECONFIG', os.getenv('AX_LOCAL_KUBECONFIG', str(ROOT / 'ax_local/.local/ax04/kubeconfig')))
    configure_ax_server_tunnel(AX_CONFIG['context'], AX_CONFIG['atespace'])
    host = network_address_toward(kind_control_plane_host(AX_CONFIG['context']), 6443)
    profiles = json.loads((ROOT / 'config/agents.json').read_text())
    route, _, upstream_model = model.partition('/')
    profile = direct_profile(model, gateway_providers(ROOT))
    selected = resolve_provider(profile or 'omniroute_cloud', upstream_model if profile else model, profiles, os.environ)
    upstream_host = urlsplit(selected.base_url).hostname if profile else 'ollama.com'
    if parameters is not None:
        from popot_agents.runtime_config import validate_model_parameters
        checked = validate_model_parameters(parameters)
        profiles = {name: {**profile, 'model_parameters': checked} for name, profile in profiles.items()}
    roles = load_roles(ROOT / 'config/roles', {k: AgentProfile(**v) for k, v in profiles.items()})
    image = worker_image or Path(os.getenv(
        'AX_LOCAL_WORKER_IMAGE_FILE', str(ROOT / 'ax_local/.local/ax04/worker-image'))).read_text().strip()
    routes, runners = {}, {}
    queue = WorkerQueue(AX_CONFIG['max_workers'], AX_CONFIG['worker_queue_timeout_seconds'])
    pool = WorkerPoolController(KubernetesWorkerPool(AX_CONFIG['context'], AX_CONFIG['worker_namespace'], AX_CONFIG['worker_pool_name'], os.environ['KUBECONFIG']), warm_workers=AX_CONFIG['warm_workers'],
        max_workers=AX_CONFIG['max_workers'], idle_seconds=AX_CONFIG['worker_pool_idle_seconds'])
    pool.start()
    # Keep model parameters from each role's profile; freeze the routed model.
    for name in {r['agent'] for r in roles.values()}:
        token = secrets.token_urlsafe(32)
        routes[token] = selected
        runners[name] = AxAgentRunner(image=image, model=selected.model, base_url='http://' + host,
            context=AX_CONFIG['context'], proxy_token=token, model_parameters=profiles[name].get('model_parameters'),
            upstream_host=upstream_host, worker_queue=queue, model_provider=selected.name,
            tool_mode=tool_mode == 'configured')
        runners[name].worker_pool = pool
    proxy = start_proxy(routes, host=host, port=0,
                        tracer=ModelCapture(directory / 'model-spans.jsonl', route if profile else None))
    for runner in runners.values():
        runner.base_url = f'http://popot-api.internal:{proxy.server_port}/v1'
    for name, role in roles.items():
        role['_ax_role'] = name
        if 'harness2' in role:
            role['harness2'] = {**role['harness2'], 'enabled': False}
        role['mcpServers'] = {k: v for k, v in role.get('mcpServers', {}).items()
                              if k == 'git'}
        role['env_names'] = [key for key in role.get('env_names', [])
                             if key not in {'COGNEE_API_URL', 'COGNEE_PASSWORD'}]
        role['coordination'] = {key: value for key, value in SETTINGS['workflow'].items()
                                if key != 'max_concurrent'}
        if role.get('allowed_roles'):
            role['timeout_seconds'] = max(role.get('timeout_seconds', 60), AX_CONFIG['delegation']['turn_timeout_seconds'])
            role['instructions'] += (
                " When delegate_task is available, its schema lists the currently available "
                "specialists and their descriptions. Choose a specialist whose description matches "
                "the subtask, delegate with relevant context, and incorporate its result. "
                "Send changed code to code_reviewer before reporting it complete when that role "
                "is available. Workspaces are separate: include the diff and relevant source, "
                "requirements and checks, or a readable repository/ref/PR. If the tool is absent "
                "or a review fails, explicitly report that limitation. Do not claim delegation "
                "or approval without a successful delegate_task result.")
    server = create_server(runners, host='127.0.0.1', port=0, session_dir=directory / 'sessions',
                           roles=roles, workflow_policy={**POLICY,
                               'max_concurrent': SETTINGS['workflow']['max_concurrent']})
    server.baseline_pool = pool
    os.environ['AX_LOCAL_BASE_URL'] = f'http://popot-api.internal:{proxy.server_port}/v1'
    policy = {**AX_CONFIG['delegation'], 'port': 0}
    configure_delegation(server, roles, policy, runners)
    a2a = start_a2a_server(server.delegation, host, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, proxy, a2a, frozen_config(roles, profiles, model, image, tool_mode=tool_mode)


def call(server, path, payload, events, trace_file):
    from popot_agents.progress import format_progress
    req = request.Request(f'http://127.0.0.1:{server.server_port}' + path,
        data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json', 'Accept': 'application/x-ndjson'})
    result = None
    wire_fd = os.open(trace_file.with_suffix('.wire.ndjson'), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(wire_fd, 'ab') as wire, request.urlopen(req, timeout=SETTINGS['request_timeout_seconds']) as response, trace_file.open('a') as out:
        for line in response:
            wire.write(line)
            wire.flush()
            item = json.loads(line)
            if item.get('type') == 'progress':
                event = json.loads(item['message'])
                event['observed_at_ns'] = time.time_ns()
                # Model reasoning text is unnecessary for objective grading.
                if event.get('event') == 'assistant_reasoning':
                    continue
                event = json.loads(format_progress(event['event'], **{k: v for k, v in event.items() if k != 'event'}))
                events.append(event)
                out.write(json.dumps(event, ensure_ascii=False) + '\n')
                out.flush()
            elif item.get('type') == 'result':
                result = item['result']
                result['http_status'] = item['status']
    if not isinstance(result, dict):
        raise RuntimeError('AX stream ended without a result')
    return result


def inspect_result(server, sid):
    with request.urlopen(f'http://127.0.0.1:{server.server_port}/chats/{sid}', timeout=SETTINGS['inspection_timeout_seconds']) as response:
        return json.load(response)


def delegation_observation(work, sid, answer):
    tasks = work.get('tasks', [])
    children = [t for t in tasks if t.get('parentSessionId') == sid
                and re.fullmatch(r'[a-f0-9]{16}', t.get('sessionId', ''))]
    ids = [t['sessionId'] for t in children]
    reported = re.findall(r'(?<![a-fA-F0-9])[a-f0-9]{16}(?![a-fA-F0-9])', answer or '')
    return {'child_ids': ids,
            'single_qa_delegation': (work.get('taskCount') == 2 and len(children) == 1
                                     and children[0].get('role') == 'qa_engineer'),
            'returned_child_session': any(sid in reported for sid in ids)}


def observe(server, sid, case_id, outcome, answer=''):
    observed = {}
    if case_id == 'code_fix':
        source = next((a for a in outcome.get('artifacts', []) if a.get('name') == 'pagination.py'), None)
        if source:
            validate_artifacts([source])
            code = ("import base64\nns={}\nexec(base64.b64decode(" + repr(base64.b64encode(source['content'].encode()).decode()) + "),ns)\n"
                    + PAGINATION_CHECKS)
            worker = server.live[sid].worker
            worker.resume()
            checked = worker.runner._run('ssh', worker.container_name, '--', 'python', '-I', '-c', code, allow_failure=True)
            observed.update(independent_tests=checked.returncode == 0 and checked.stdout.strip() == 'INDEPENDENT_PAGINATION_OK',
                            independent_exit_code=checked.returncode, independent_output=checked.stdout[-2000:])
    if case_id == 'delegation':
        observed.update(delegation_observation(inspect_result(server, sid)['work'], sid, answer))
        observed['child_artifact'] = any(
            a.get('name') == 'handoff.txt' and a.get('content') == 'CHILD_HANDOFF_OK\n'
            for child in observed['child_ids'] for a in validate_artifacts(inspect_result(server, child).get('artifacts') or []))
    return observed


def main():
    baseline = next(v for v in SETTINGS['variants'] if v['name'] == SETTINGS['baseline'])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', default=baseline['model'])
    parser.add_argument('--repetitions', type=positive_count, default=SETTINGS['repetitions'])
    parser.add_argument('--repetition-start', type=positive_count, default=1)
    parser.add_argument('--case', action='append')
    parser.add_argument('--tool-mode', choices=('configured', 'all-local'), default='configured',
                        help='Use role tool lists or expose all local tools permitted for each evaluation role')
    parser.add_argument('--worker-image', help='Test a candidate worker image pinned by digest')
    parser.add_argument('--source-revision', default='unknown')
    parser.add_argument('--parameters', type=json.loads, default=baseline['parameters'],
                        help='Exact model parameters for every evaluation role; defaults to the baseline variant')
    parser.add_argument('--experiment', help='Unique experiment label')
    parser.add_argument('--run-id', help='Shared execution identifier across model variants')
    parser.add_argument('--monitor', action='store_true', help='Publish progress and metrics through the existing collector')
    parser.add_argument('--matrix-parallelism', type=int, default=1, choices=range(1, 6))
    parser.add_argument('--cancel-file', type=Path, help='Stop after the current case when this marker exists')
    args = parser.parse_args()
    if args.worker_image and not re.fullmatch(r'[^@\s]+@sha256:[a-f0-9]{64}', args.worker_image):
        parser.error('--worker-image must specify a sha256 digest')
    from popot_agents.runtime_config import validate_model_parameters
    args.parameters = validate_model_parameters(args.parameters)
    args.output.mkdir(parents=True, exist_ok=False)
    cases = json.loads(Path(__file__).with_name('cases.json').read_text())
    if args.case:
        cases = [c for c in cases if c['id'] in args.case]
        if len(cases) != len(set(args.case)):
            raise ValueError('Unknown case')
    server, proxy, a2a, config = start_server(args.output, args.model, parameters=args.parameters,
                                             tool_mode=args.tool_mode, worker_image=args.worker_image)
    from evals import scoring
    from evals.metrics import measure, publish_report
    grading = scoring.settings()
    cases = [{**c, 'task': c['task'] + (scoring.SELF_INSTRUCTION if grading['self_assessment'] else '')} for c in cases]
    config['cases'] = cases
    config['suite_sha256'] = hashlib.sha256(json.dumps(cases, sort_keys=True).encode()).hexdigest()
    config['judge_fingerprint'] = scoring.fingerprint(grading)
    config['scoring'] = grading
    from evals.names import experiment_name
    config['run_id'] = args.run_id or args.output.name
    variant = 'evals' if args.tool_mode == 'configured' else 'evals-all-local'
    config['experiment_name'] = args.experiment or experiment_name(args.model, args.parameters, variant, config['run_id'])
    config['monitoring_enabled'] = args.monitor
    config['source_revision'] = args.source_revision
    config['evals'] = {**config['evals'], 'repetitions': args.repetitions,
                       'parallel_models': args.matrix_parallelism}
    save(args.output / 'config.json', config)
    report = {'started_at': datetime.now(timezone.utc).isoformat(), 'config': 'config.json', 'results': [],
              'planned_runs': len(cases) * args.repetitions,
              'planned_repetitions': args.repetition_start + args.repetitions - 1}
    try:
        if args.monitor:
            report['monitoring'] = publish_report(report, config)
        for repetition in range(args.repetition_start - 1, args.repetition_start - 1 + args.repetitions):
            for case in cases:
                if args.cancel_file and args.cancel_file.exists():
                    report['cancelled_at'] = datetime.now(timezone.utc).isoformat()
                    save(args.output / 'report.json', report)
                    raise InterruptedError('Evaluation cancelled between cases; partial capture retained')
                name = f"{case['id']}-{repetition + 1}"
                print('BASELINE_START', name, flush=True)
                events, result, observed = [], {}, {}
                start = time.time_ns()
                sid = None
                try:
                    task = '[project: baseline-' + secrets.token_hex(8) + ']\n' + case['task']
                    result = call(server, '/tasks', {'role': case['role'], 'task': task}, events, args.output / (name + '.jsonl'))
                    sid = result.get('sessionId')
                    if case.get('followup') and sid:
                        result = call(server, '/messages', {'sessionId': sid, 'message': case['followup']}, events, args.output / (name + '.jsonl'))
                    if sid:
                        saved = inspect_result(server, sid)
                        result['saved_chat'] = saved
                        outcome = saved.get('outcome') or result.get('outcome') or {}
                        outcome = {**outcome, 'artifacts': saved.get('artifacts') or outcome.get('artifacts', [])}
                        observed = observe(server, sid, case['id'], outcome, result.get('answer'))
                    else:
                        outcome = result.get('outcome') or {}
                except Exception as exc:
                    sid = sid or next((e.get('agent_session_id') for e in events if e.get('parent_session_id') is None and e.get('agent_session_id')), None)
                    outcome = {'status': 'failed'}
                    result['runner_error'] = {'type': type(exc).__name__, 'message': str(exc)[:500]}
                finished = time.time_ns()
                scored = evaluate(case['id'], outcome, events, observed, contract_version=case.get('contract_version', 1))
                row = {'case_id': case['id'], 'repetition': repetition + 1, 'session_id': sid,
                       'role': case['role'], 'started_at_ns': start, 'finished_at_ns': finished,
                       'elapsed_seconds': (finished - start) / 1e9, 'tokens': None,
                       'outcome': outcome, 'observed': observed, 'result': result,
                       'trace_file': name + '.jsonl', **scored}
                scoring.evaluate(row, case, grading)
                row['metrics'] = measure(row, events)
                save(args.output / (name + '.json'), row)
                if result.get('runner_error'):
                    report.setdefault('incomplete', []).append(row)
                else:
                    report['results'].append(row)
                report['summary'] = summarize(report['results'])
                if args.monitor:
                    report['monitoring'] = publish_report(report, config)
                save(args.output / 'report.json', report)
                print('BASELINE_RESULT', name, json.dumps({'passed': row['passed'], 'status': outcome.get('status'), 'checks': row['checks']}), flush=True)
                # Close only this evaluation's root; child reports remain in its store.
                if sid and sid in server.live:
                    server.live.pop(sid).worker.close()
                if result.get('runner_error'):
                    raise RuntimeError('Baseline capture failed; report retained and remaining cases not submitted')
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        if args.monitor:
            report['monitoring'] = publish_report(report, config)
        save(args.output / 'report.json', report)
    finally:
        server.delegation.close()
        server.shutdown()
        server.server_close()
        server.baseline_pool.close()
        a2a.server_close()
        proxy.shutdown()
        proxy.server_close()


if __name__ == '__main__':
    main()
