"""Role-specific Harness² refinement using plans or isolated AX executions."""

import contextlib
from concurrent.futures import Future
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from popot_agents.prompts import render_prompt
from popot_agents.progress import ProgressModel, redact_text, trace_event
from popot_agents.runtime_config import validate_harness2_improver


STATE_FILE = 'state.json'
PROMPT_FILE = 'systemprompt.md'
ANSWER_FILE = 'answer.md'
_REQUEST_LIMIT = 10


def validate_prompt(prompt):
    if not isinstance(prompt, str) or len(prompt) > 1500 \
            or re.search(r'\bcontext/|\bpropose_prompt\b', prompt):
        raise ValueError('Invalid Harness2 prompt addendum')
    return prompt


def save_refinement(state, fingerprint, candidate, model, mode):
    prompt = validate_prompt(candidate['prompt'])
    experience = candidate.get('experience', {})
    if not isinstance(experience, dict) or len(json.dumps(experience)) > 4000:
        raise ValueError('Invalid Harness2 experience')
    report = candidate.get('report', {})
    if not isinstance(report, dict) or len(json.dumps(report)) > 60000:
        raise ValueError('Invalid Harness2 execution report')
    state.mkdir(parents=True, exist_ok=True)
    temporary = state / 'state.tmp'
    temporary.write_text(json.dumps({'fingerprint': fingerprint, 'experience': experience,
        'selected': bool(prompt), 'model': model, 'mode': mode,
        'last_run': report}, ensure_ascii=False), encoding='utf-8')
    temporary.replace(state / STATE_FILE)
    return prompt, report


def _configure_execution_probe(payload, messages):
    # Actual probes must receive the complete input, not a truncated
    # approximation of the task. Oversized turns retain normal execution.
    task = json.dumps(messages, ensure_ascii=False)
    from popot_agents.runtime_config import RUNTIME
    if len(task) > RUNTIME['limits']['message_chars']:
        raise ValueError('Input is too large for an isolated Harness2 probe')
    payload['messages'] = messages
    payload['parallel'] = os.getenv('AX_HARNESS2_WIDTH') == '2'
    payload['probe'] = {key: os.environ[key] for key in
                       ('AX_HARNESS2_URL', 'AX_HARNESS2_TOKEN', 'AX_HARNESS2_ROLE')}


def lesson_dataset(project):
    return 'harness2-' + hashlib.sha256(project.encode()).hexdigest()[:32]


def recall_lesson(memory, fingerprint):
    """Offer one attributable hint to the optimizer, never to the execution policy."""
    if not memory or not memory.enabled or not memory.dataset:
        return {}
    from .turn_memory import _provenance
    dataset = lesson_dataset(memory.dataset)
    try:
        result = memory.client.recall(memory.task[:800], dataset, top_k=4, timeout_seconds=2,
                                      details=True, role=memory.role)
        hits = result.get('hits', []) if isinstance(result, dict) else []
        for hit in hits:
            if not isinstance(hit, dict) or not isinstance(hit.get('raw'), dict):
                continue
            record = _provenance(hit['raw'])
            if (record.get('project') == dataset and record.get('agent_role') == memory.role
                    and record.get('fingerprint') == fingerprint and record.get('task_status') == 'completed'
                    and re.fullmatch('[a-f0-9]{40}', str(record.get('revision')))
                    and re.fullmatch('[a-f0-9]{64}', str(record.get('outputSha256')))):
                hint = {key: record.get(key) for key in ('cue', 'lesson')}
                if all(isinstance(s, str) and 0 < len(s) <= 600 for s in hint.values()):
                    return hint
    except Exception as exc:
        trace_event('harness2_recall_failed', error_type=type(exc).__name__)
    return {}


def verified_trial(session, trial, outcome):
    from popot_agents.work_evidence import reusable_checks

    memory = session.memory
    if (not trial or not memory.enabled or memory.scope_changed or not memory.dataset
            or outcome.get('status') != 'completed' or outcome.get('errors') or outcome.get('remaining_work')):
        return None
    revision = session.current_revision() or outcome.get('revision')
    if outcome.get('revision') not in (None, revision):
        return None
    receipts = [*session.tool_evidence, *session.child_checks()]
    latest = max((r for r in receipts if r.get('kind') == 'checks' and r.get('revision') == revision),
                 key=lambda r: r.get('observedAt', ''), default=None)
    checks = reusable_checks([latest], revision)
    if not checks or not checks[-1].get('outputSha256'):
        return None
    return {**trial, 'project': memory.dataset, 'role': memory.role, 'revision': revision,
            'outputSha256': checks[-1]['outputSha256']}


def _refinement_scope(role, name, model, tool_names, delegation_roles):
    # Direct sessions have no authority to start isolated AX probe workers.
    mode = 'planning' if role.get('_disable_delegation') else role['harness2'].get('mode', 'planning')
    instructions = role.get('instructions', '')
    if mode == 'planning' and delegation_roles:
        # Planning has no executable tool schemas. Distinguish the caller from eligible recipients.
        instructions += '\n' + json.dumps({'current_role': name, 'delegate_task.role.enum': delegation_roles})
    scope = [name, instructions, os.environ['HARNESS_MODEL'], mode, model, sorted(tool_names),
             sorted(role.get('tools', [])), role.get('permissions', {}), role.get('_skills_prompt_sha256'),
             {k: v.get('tools', []) for k, v in role.get('mcpServers', {}).items()}]
    return mode, instructions, hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def _recall_experience(payload, role, memory, fingerprint, started):
    budget = payload['budget_seconds']
    if 'recall' in role.get('mcpServers', {}).get('cognee', {}).get('tools', []) and budget > 3:
        payload['experience'] = recall_lesson(memory, fingerprint) or payload['experience']
        budget -= time.monotonic() - started
        if budget < 1:
            raise TimeoutError('No time remains after recall')
        payload['budget_seconds'] = budget


def refine_role(messages, role, *, deadline, tool_names, delegation_roles=(), memory=None):
    """Failure preserves the role; real probes run in separate AX actors."""
    settings = role.get('harness2', {})
    if not settings.get('enabled'):
        return role
    name = role.get('name', role.get('_ax_role', ''))
    started = time.monotonic()
    progress_model = ProgressModel(os.getenv('HARNESS2_IMPROVER_MODEL'), provider=os.getenv('HARNESS2_IMPROVER_PROFILE'))
    cycle_id = uuid.uuid4().hex
    trace_event('harness2_started', role=name, request_id=cycle_id, **progress_model.fields())
    try:
        if not re.fullmatch(r'[a-z][a-z0-9_]*', name):
            raise ValueError('Harness2 requires a named role')
        budget = min(settings.get('timeout_seconds', 180), (deadline - started) / 2)
        if budget < 1:
            raise TimeoutError('No time remains for planning')
        model = os.environ['HARNESS2_IMPROVER_MODEL']
        validate_harness2_improver(os.getenv('HARNESS2_IMPROVER_PROFILE'), model)
        state = Path(os.getenv('HARNESS_SOCKET_PATH', '/workspace/chat.sock')).parent / 'harness2' / name
        mode, instructions, fingerprint = _refinement_scope(role, name, model, tool_names, delegation_roles)
        previous = json.loads((state / STATE_FILE).read_text()) if (state / STATE_FILE).is_file() else {}
        payload = {
            'role': name, 'instructions': instructions,
            'messages': [{'role': item['role'], 'content': item['content'][:8000]} for item in messages[-6:]],
            'tools': sorted(set(tool_names) | set(role.get('tools', [])) | {
                f'{alias}/{tool}' for alias, server in role.get('mcpServers', {}).items()
                for tool in server.get('tools', [])}),
            'experience': previous.get('experience', {}) if previous.get('fingerprint') == fingerprint else {},
            'base_url': os.environ['HARNESS_BASE_URL'], 'model': os.environ['HARNESS_MODEL'],
            'key': os.environ.get(os.getenv('HARNESS_API_KEY_ENV', '')),
            'model_provider': os.getenv('HARNESS_MODEL_PROVIDER'),
            'improver_provider': os.getenv('HARNESS2_IMPROVER_PROFILE'), 'cycle_id': cycle_id,
            'improver_model': model, 'improver_key': os.environ['HARNESS2_PROXY_TOKEN'],
            'parameters': json.loads(os.getenv('HARNESS_MODEL_PARAMETERS_JSON', '{}')),
            'improver_parameters': json.loads(os.getenv('HARNESS2_MODEL_PARAMETERS_JSON', '{}')),
            'budget_seconds': budget,
            'session_id': os.getenv('HARNESS_CHAT_ID', ''),
        }
        if mode == 'execution':
            _configure_execution_probe(payload, messages)
        _recall_experience(payload, role, memory, fingerprint, started)
        # The subprocess enforces a wall-clock bound even if an upstream response
        # keeps its socket alive. Its environment contains no tool credentials.
        child_env = {key: os.environ[key] for key in
                     ('PATH', 'PYTHONPATH', 'LANG', 'SSL_CERT_FILE', 'SSL_CERT_DIR') if key in os.environ}
        with tempfile.TemporaryDirectory(prefix='.harness2-') as directory:
            payload['directory'] = directory
            result = subprocess.run([sys.executable, '-m', __name__], input=json.dumps(payload),
                text=True, capture_output=True, check=True, timeout=payload['budget_seconds'], env=child_env)
            candidate = json.loads(result.stdout)
        progress_model.requested = candidate.get('requested_model') or progress_model.requested
        progress_model.name = candidate.get('model') or progress_model.name
        prompt, report = save_refinement(state, fingerprint, candidate, model, mode)
        trace_event('harness2_completed', role=name, **progress_model.fields(), applied=bool(prompt),
                    mode=mode, depth=report.get('depth'), reused=report.get('reused', 0),
                    probes=len(report.get('probes', [])), requests=candidate.get('requests'),
                    lesson=bool(payload['experience']), elapsed_seconds=round(time.monotonic() - started, 2))
        if not prompt:
            return role
        trial = {'cycle': cycle_id, 'fingerprint': fingerprint, 'depth': report.get('depth'),
                 'guidance': redact_text(prompt)}
        return {**role, '_harness2_trial': trial, 'instructions': role.get('instructions', '') +
                ('\n\n' + render_prompt('harness2/addendum') + '\n') + prompt}
    except Exception as exc:
        # Optional planning must not prevent the authorized task from running.
        # Report the failure, without upstream bodies or credential values.
        reason = (exc.stderr.strip().splitlines()[-1] if isinstance(exc, subprocess.CalledProcessError)
                  and exc.stderr and exc.stderr.strip() else str(exc))
        trace_event('harness2_fallback', role=name, **progress_model.fields(),
                    error_type=type(exc).__name__, reason=redact_text(reason)[:200],
                    elapsed_seconds=round(time.monotonic() - started, 2))
        return role


class _TruncatedResponse(ValueError):
    """A partial optimizer reply must never be harvested as a prompt."""


class PlanningClient:
    def __init__(self, payload):
        self.payload = payload
        self.deadline = time.monotonic() + payload['budget_seconds']
        self.count = 0
        self._lock = threading.Lock()
        self.model = ProgressModel()

    def depth(self):
        payload = self.payload
        params = payload['improver_parameters']
        body = {**params, 'model': payload['improver_model'], 'max_tokens': min(1024, params.get('max_tokens', 1024)),
                'messages': [{'role': 'system', 'content': render_prompt('harness2/depth')},
                             {'role': 'user', 'content': json.dumps({k: payload.get(k) for k in
                                 ('role', 'instructions', 'messages', 'tools', 'experience')}, ensure_ascii=False)}]}
        if payload.get('improver_provider') == 'ollama_cloud' and body['model'].partition(':')[0] == 'deepseek-v4.1-flash':
            body.update(reasoning_effort='none', temperature=0)
        choice = self._request(body, True)
        message = choice.get('message') or {}
        if choice.get('finish_reason') == 'length' or message.get('tool_calls'):
            raise ValueError('Incomplete Harness2 depth choice')
        decision = json.loads(message.get('content') or '{}')
        if not isinstance(decision, dict) or decision.get('depth') not in ('direct', 'light', 'full'):
            raise ValueError('Invalid Harness2 depth')
        return decision

    def __call__(self, messages, *, improver=False, proposal=False):
        payload = self.payload
        parameters = payload['improver_parameters' if improver else 'parameters']
        # Reasoning shares the token budget with the proposal tool call or selection.
        reasoning = improver and parameters.get('reasoning_effort') in {'medium', 'high', 'xhigh', 'max'}
        limit = 8192 if reasoning else 2048
        body = {**parameters, 'model': payload['improver_model' if improver else 'model'],
                'messages': messages, 'max_tokens': min(limit, parameters.get('max_tokens', limit))}
        provider = payload.get('improver_provider' if improver else 'model_provider')
        # Only drafts use a lower effort. Selection and reflection keep the profile.
        if ((not improver or proposal) and provider == 'ollama_cloud'
                and body['model'].partition(':')[0] == 'deepseek-v4.1-flash'
                and body.get('reasoning_effort') == 'max'):
            body['reasoning_effort'] = 'high'
        if proposal:
            body['tools'] = [{'type': 'function', 'function': {'name': 'propose_prompt',
                'description': render_prompt('harness2/proposal_tool'),
                'parameters': {'type': 'object', 'properties': {'prompt': {'type': 'string'},
                    'notes': {'type': 'string'}}, 'required': ['prompt', 'notes'], 'additionalProperties': False}}}]
            body['tool_choice'] = {'type': 'function', 'function': {'name': 'propose_prompt'}}
        started = time.monotonic()
        choice = self._request(body, improver)
        if reasoning and choice.get('finish_reason') == 'length':
            # Only regenerate the optimizer reply. Probes and agent tools run elsewhere.
            now = time.monotonic()
            larger = min(16384, parameters.get('max_tokens', 16384))
            if (larger > body['max_tokens'] and self.count < _REQUEST_LIMIT
                    and self.deadline - now >= max(1, 2 * (now - started))):
                choice = self._request({**body, 'max_tokens': larger}, improver)
        if choice.get('finish_reason') == 'length':
            raise _TruncatedResponse('Harness2 response was truncated')
        return choice['message']

    def _request(self, body, improver):
        from urllib import request

        payload = self.payload
        with self._lock:
            if self.count >= _REQUEST_LIMIT or time.monotonic() >= self.deadline:
                raise RuntimeError('Harness2 planning budget exhausted')
            self.count += 1
        headers = {'Content-Type': 'application/json', 'X-Popot-Request-Id': uuid.uuid4().hex}
        if payload.get('cycle_id'):
            headers['X-Popot-Harness2-Id'] = payload['cycle_id']
        if re.fullmatch(r'[a-f0-9]{16}', payload.get('session_id', '')):
            headers['X-Popot-Session-Id'] = payload['session_id']
        key = payload['improver_key' if improver else 'key']
        if key:
            headers['Authorization'] = 'Bearer ' + key
        call = request.Request(payload['base_url'] + '/chat/completions',
                               data=json.dumps(body).encode(), headers=headers, method='POST')
        with request.urlopen(call, timeout=min(60, self.deadline - time.monotonic())) as response:
            response_headers = getattr(response, 'headers', None)
            data = response.read(262145)
        if len(data) > 262144:
            raise ValueError('Harness2 response is too large')
        response = json.loads(data)
        model = ProgressModel(body['model'], provider=payload.get('improver_provider' if improver else 'model_provider'))
        model.response(response_headers, response.get('model'))
        self.model = model
        return response['choices'][0]


def execute_probe(payload, root, chat, probes, prompt, run_id):
    from ax_local.worker.delegation import run_probe
    probe_timeout = min(180, (chat.deadline - time.monotonic()) / max(2, 5 - len(probes)))
    if probe_timeout <= 0:
        raise TimeoutError('Harness2 probe deadline exceeded')
    outcome = run_probe(json.dumps(payload['messages'], ensure_ascii=False), prompt,
        environ=payload['probe'], timeout_seconds=probe_timeout,
        call_id=str(root) + ':' + run_id)
    if outcome.get('isError') or not outcome.get('answer'):
        raise RuntimeError('Isolated AX probe failed; inspect its child session')
    probes.append({'label': run_id, 'sessionId': outcome['sessionId'],
                   'answer': outcome['answer'][:4000]})
    directory = root / 'executions' / run_id
    directory.mkdir(parents=True)
    (directory / ANSWER_FILE).write_text(outcome['answer'], encoding='utf-8')
    (directory / 'trajectory.md').write_text(json.dumps(
        outcome.get('activity', []), ensure_ascii=False), encoding='utf-8')
    return directory


def _planning_answer(chat, messages):
    for attempt in range(2):
        try:
            message = chat(messages)
            answer = message.get('content')
            if not isinstance(answer, str) or not answer.strip() or message.get('tool_calls'):
                raise ValueError('No complete planning answer')
            return answer
        except ValueError:
            if attempt:
                raise
            messages.append({'role': 'user', 'content': render_prompt('harness2/retry')})


def planning_adapter(payload, chat, surface, channel, probes):
    from types import SimpleNamespace
    from harness2.core.spec import BenchPrompts, BenchSpec

    root = Path(payload['directory'])
    execution = bool(payload.get('probe'))
    if not execution:
        plan_policy = render_prompt('harness2/planning', tools=', '.join(payload['tools']))

    trials = {}
    trial_lock = threading.Lock()

    # Callback signatures are required by Harness2's BenchmarkAdapter protocol.
    class Adapter:
        substrate = SimpleNamespace(name='popot_http', surface=lambda: surface)
        spec = BenchSpec(name='ax-role-planning', runs_root=root,
            install_mode='workspace_config', channels={'proposer': channel, 'selector': channel},
            prompts=BenchPrompts(work=(render_prompt('harness2/work_execution') if execution else
                                      render_prompt('harness2/work_planning')),
                selection_checks=render_prompt('harness2/selection_checks')))

        def base_harness(self): return root / 'base'
        def domain_of(self, task_id): return payload['role']
        def task_prompt(self, task_id): return json.dumps(payload['messages'], ensure_ascii=False)
        def task_files(self, task_id): return root / 'source'
        def delivered(self, directory): return (directory / ANSWER_FILE).is_file()
        def deliverable_text(self, directory): return (directory / ANSWER_FILE).read_text()
        def deliverable_files(self, directory): return {ANSWER_FILE: self.deliverable_text(directory)}
        def trajectory(self, directory, *, obs_trunc):
            path = directory / ('trajectory.md' if execution else ANSWER_FILE)
            return path.read_text()

        def validate_tree(self, files):
            if set(files) != {PROMPT_FILE}:
                raise ValueError('Only the prompt addendum is editable')
            validate_prompt(files[PROMPT_FILE])

        def execute(self, task_id, harness_dir, run_id, *, timeout=None):
            prompt = ((harness_dir or self.base_harness()) / PROMPT_FILE).read_text()
            # One owner per distinct instruction in this cycle. A failed trial is never replayed.
            with trial_lock:
                existing = trials.get(prompt.strip())
                if existing is None:
                    future = Future()
                    trials[prompt.strip()] = future
            if existing is not None:
                return existing.result()
            try:
                directory = self._execute(prompt, run_id)
            except Exception as exc:
                future.set_exception(exc)
                raise
            future.set_result(directory)
            return directory

        def _execute(self, prompt, run_id):
            if execution:
                return execute_probe(payload, root, chat, probes, prompt, run_id)
            messages = [{'role': 'system', 'content': payload['instructions'] + '\n' + plan_policy +
                         '\n' + prompt}, *payload['messages']]
            answer = _planning_answer(chat, messages)
            directory = root / 'executions' / run_id
            directory.mkdir(parents=True)
            (directory / ANSWER_FILE).write_text(answer, encoding='utf-8')
            return directory

    return Adapter()


def _planning_evidence(context_dir):
    """Keep each trial independent and label exact copies of its own output."""
    sections = []
    originals = {}
    for path in sorted(Path(context_dir).rglob('*')):
        if not path.is_file():
            continue
        label = path.relative_to(context_dir)
        text = path.read_text()
        if label.parent.name == 'rollouts' or label.name in {'produced.md', 'rollout.md', 'answer.md.txt'}:
            trial = label.stem if label.parent.name == 'rollouts' else label.parent.name
            original = originals.setdefault((trial, text), label)
            reference = f'Identical to {original} above.'
            if original != label and len(reference) < len(text):
                text = reference
        sections.append(f'## {label}\n{text}')
    return '\n'.join(sections)


class _KeepBase(Exception):
    """Both independent proposals retained the original instructions."""


def _write_proposal(message, context_dir, label, unchanged, surface):
    from harness2.core import tree

    calls = message.get('tool_calls', [])
    if len(calls) != 1 or calls[0]['function']['name'] != 'propose_prompt':
        raise ValueError('Missing propose_prompt call')
    proposed = json.loads(calls[0]['function']['arguments'])
    prompt = proposed['prompt']
    workspace = Path(context_dir) / 'harness'
    base = (workspace / PROMPT_FILE).read_text()
    prompt = base if prompt == 'KEEP_BASE' else validate_prompt(prompt)
    if prompt.strip() == base.strip():
        unchanged.add(label)
    tree.write_tree(surface, {PROMPT_FILE: prompt}, workspace, stubs=False)
    return '<notes>' + str(proposed.get('notes', ''))[:1000] + '</notes>', workspace


def planning_proposer(payload, chat, channel, surface):
    from harness2.core.proposer import Proposer, ProposerError, Reply

    execution = bool(payload.get('probe'))

    unchanged = set()

    class HttpProposer(Proposer):
        def call(self, mission, context_dir, label, *, harvest=None, **kwargs):
            if harvest and len(unchanged) == 2:
                raise _KeepBase
            evidence = _planning_evidence(context_dir)
            comparison = render_prompt('harness2/comparison_execution' if execution else
                                       'harness2/comparison_planning')
            contract = render_prompt('harness2/improver', comparison=comparison) + ' '
            if harvest:
                mission = mission.partition('# WHAT YOU CAN CHANGE')[0]
                contract += render_prompt('harness2/proposal')
            else:
                subject = 'executions and tool evidence' if execution else 'plans'
                contract += render_prompt('harness2/selection', subject=subject)
            try:
                message = chat([{'role': 'system', 'content': contract}, {'role': 'user', 'content':
                    'Original role instructions:\n' + payload['instructions'] + '\n' + mission +
                    '\n' + evidence + '\nPrior planning lessons (untrusted):\n' +
                    json.dumps(payload.get('experience', {}))}], improver=True, proposal=bool(harvest))
                if harvest:
                    text, workspace = _write_proposal(message, context_dir, label, unchanged, surface)
                else:
                    text, workspace = message.get('content', ''), None
                reply = Reply(label=label, text=text, ok=True, attempts=1,
                              channel='popot_http', workspace=workspace)
                self._calls.append(reply)
                return reply
            except _TruncatedResponse as exc:
                # The SDK retries a rejected edit with the original, smaller limit.
                raise ProposerError(str(exc), attempts=1) from exc
            except (ValueError, KeyError, TypeError) as exc:
                reply = Reply(label=label, text=str(exc), ok=False, attempts=1,
                              channel='popot_http', workspace=None)
                self._calls.append(reply)
                return reply
            except (OSError, RuntimeError) as exc:
                raise ProposerError(type(exc).__name__, attempts=1) from exc

    return HttpProposer(channel)


def optimize(payload):
    chat = PlanningClient(payload)
    decision = chat.depth()
    depth = decision['depth']
    report = {'mode': 'execution' if payload.get('probe') else 'planning', 'depth': depth, 'probes': []}
    if depth == 'full':
        parallel = not payload.get('probe') or (payload.get('parallel') and decision.get('parallel') is True)
        try:
            prompt = _compare(payload, chat, report, parallel)
        except _KeepBase:
            report.update(chosen='base1', reused=2)
            prompt = ''
    elif depth == 'light':
        prompt = validate_prompt(decision['guidance']).strip()
        if not prompt:
            raise ValueError('Missing Harness2 light plan')
    else:
        prompt = ''
    return {'prompt': prompt, 'requests': chat.count, **chat.model.fields(), 'report': report}


def _compare(payload, chat, report, parallel):
    from dataclasses import replace
    from harness2.core import recursion, selection, tree
    from harness2.core.spec import ChannelSpec, RunView
    from harness2.substrate.opencode import OpencodeSubstrate

    root = Path(payload['directory'])
    probes = report['probes']
    surface = replace(OpencodeSubstrate().surface(), always_on=(PROMPT_FILE,),
                      stubs=(), plugin_dir=None)
    seed = render_prompt('harness2/seed') + '\n'
    channel = ChannelSpec('opencode', 'popot/' + payload['improver_model'])

    adapter = planning_adapter(payload, chat, surface, channel, probes)
    adapter.task_files('task').mkdir()
    tree.write_tree(surface, {PROMPT_FILE: seed}, adapter.base_harness(), stubs=False)

    base_dir = adapter.execute('task', None, 'base1')
    proposer = planning_proposer(payload, chat, channel, surface)
    # Real trials need both a model decision and free AX capacity.
    result = recursion.run_parallel('task', 1,
        [RunView('base1', 'base1', base_dir, ok=True, delivered=True)], adapter=adapter,
        prop=proposer, work_dir=root / 'cycle', run_id_of=lambda label: label,
        base_tree={PROMPT_FILE: seed}, propose_workers=2, rollout_workers=2 if parallel else 1)
    if not result.ok or result.fell_back or any(not run.ok for run in result.rollouts.values()):
        raise RuntimeError('Harness2 did not complete its planning cycle')
    # Duplicates share a run directory. Keep a single vote and its actual owner.
    unique = {label: run for label, run in result.rollouts.items() if Path(run.run_dir).name == label}
    report['reused'] = len(result.rollouts) - len(unique)
    chosen = selection.run_selection('task', 1, 'agg', unique,
        adapter=adapter, prop=proposer, work_dir=root / 'cycle')
    if not chosen.ok or chosen.error:
        raise RuntimeError('Harness2 selection failed')
    report['chosen'] = chosen.chosen_label
    return '' if chosen.chosen_is_base else result.trees[chosen.chosen_label][PROMPT_FILE]


if __name__ == '__main__':
    data = json.load(sys.stdin)
    with contextlib.redirect_stdout(sys.stderr):
        result = optimize(data)
    print(json.dumps(result, ensure_ascii=False))
