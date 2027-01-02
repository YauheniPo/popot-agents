"""Install and freeze Phoenix dataset evaluators, including dataset-specific overrides."""
from pathlib import Path
from urllib.parse import quote

from evals.judges import DEFAULT, criteria
from evals.phoenix_contract import CHECKS
from evals.runtime import _pages

OBJECTIVE = 'popot-objective-v1'
OUTCOMES = ('success', 'functional_success', 'false_completion')


def _path(dataset_id):
    return '/v1/datasets/' + quote(dataset_id, safe='') + '/evaluators'


def _sandboxes(api):
    return [s['id'] for s in _pages(api, '/v1/sandbox_configs', {})
            if s['language'] == 'PYTHON' and s['backend_type'] == 'MONTY' and s['is_usable']]


def _create_code(api):
    sandboxes = _sandboxes(api)
    if not sandboxes:
        raise ValueError('Enable a Phoenix Monty Python sandbox for AX')
    outputs = [{'type': 'CATEGORICAL', 'name': key,
                'optimization_direction': 'MINIMIZE' if key == 'false_completion' else 'MAXIMIZE',
                'values': [{'label': 'true', 'score': 1}, {'label': 'false', 'score': 0},
                           {'label': 'unknown'}, {'label': 'skip'}]} for key in (*OUTCOMES, *CHECKS)]
    return api.call('/v1/evaluators', payload={
        'name': OBJECTIVE, 'type': 'code', 'language': 'PYTHON', 'sandbox_config_id': sandboxes[0],
        'description': 'Check AX receipts, artifacts, outcomes and optional expected answers.',
        'source_code': Path(__file__).with_name('phoenix_contract.py').read_text(),
        'input_mapping': mapping('facts'), 'output_configs': outputs})['data']


def mapping(field):
    return {'path_mapping': {field: '$.output.' + field}, 'literal_mapping': {}}


def install(api, dataset_id):
    path = _path(dataset_id)
    existing = list(_pages(api, path, {}))
    for name, kind, field in [(DEFAULT, 'llm', 'evidence'), (OBJECTIVE, 'code', 'facts')]:
        if any(b['name'] == name for b in existing):
            continue
        if kind == 'llm':
            definition = criteria(api)
        else:
            named = api.call('/v1/evaluators', params={'type': 'code', 'name': name})['data']
            definition = named[0] if named else _create_code(api)
        if not any(b['evaluator_id'] == definition['id'] for b in existing):
            api.call(path, payload={'name': name, 'evaluator_id': definition['id'], 'input_mapping': mapping(field)})


def resolve(api, dataset_id, workflow, objective=OBJECTIVE):
    bindings = list(_pages(api, _path(dataset_id), {}))

    def select(name, kind):
        binding = next((b for b in bindings if b['name'] == name and b['evaluator_type'] == kind
                        and b['dataset_id'] == dataset_id), None)
        if not binding:
            raise ValueError(f'Missing {kind} evaluator {name} on this dataset')
        definition = api.call('/v1/evaluators/' + quote(binding['evaluator_id'], safe=''))['data']
        if definition['type'] != kind or definition['id'] != binding['evaluator_id']:
            raise ValueError('Phoenix dataset evaluator mismatch')
        return {**definition, 'name': name, 'binding_id': binding['id'], 'dataset_id': dataset_id,
                'input_mapping': binding['input_mapping'],
                'output_configs': binding.get('output_configs') or definition['output_configs']}

    llm = select(workflow, 'llm')
    code = select(objective, 'code')
    if (code['language'] != 'PYTHON' or code['sandbox_config_id'] not in _sandboxes(api)
            or not code['current_version_id'] or not code['source_code']):
        raise ValueError('AX requires a versioned Phoenix Monty evaluator')
    if not set(OUTCOMES) <= {c['name'] for c in code['output_configs']}:
        raise ValueError('Missing AX objective outputs')
    for output in code['output_configs']:
        labels = {value['label'] for value in output.get('values', [])}
        if not {'true', 'false', 'unknown'} <= labels or labels - {'true', 'false', 'unknown', 'skip'}:
            raise ValueError('AX objective checks require true, false, unknown and optional skip labels')
    for definition, key in [(code, 'facts'), (llm, 'evidence')]:
        inputs = definition['input_mapping']
        if key not in inputs['path_mapping'] and key not in inputs['literal_mapping']:
            raise ValueError(f'Missing dataset mapping for {key}')
    return criteria(api, workflow, definition=llm), code


def context(case, output):
    return {'input': case.get('input', {}), 'reference': case.get('reference', {}),
            'metadata': case.get('metadata', {}), 'output': output}


async def execute(code, record):
    """Run the exact saved version using Phoenix's restricted Python runtime."""
    from phoenix.db.types.annotation_configs import OutputConfig
    from phoenix.db.types.evaluators import InputMapping
    from phoenix.server.evaluators.runtime.code import CodeEvaluatorRunner
    from phoenix.server.monty_runtime import MontyRuntime
    from phoenix.server.sandbox.monty_backend import MontySandboxBackend

    outputs = [OutputConfig.model_validate(c).root for c in code['output_configs']]
    async with MontyRuntime(max_processes=1) as runtime:
        runner = CodeEvaluatorRunner(name=code['name'], description=code.get('description'),
            source_code=code['source_code'], stored_output_configs=outputs, language='PYTHON',
            sandbox_backend=MontySandboxBackend(runtime), sandbox_session_manager=None, timeout=5,
            evaluator_version_id=code['current_version_id'])
        results = await runner.evaluate(context=record, name=code['name'], output_configs=outputs,
                                        input_mapping=InputMapping.model_validate(code['input_mapping']))
    if any(item['error'] for item in results):
        raise ValueError('Phoenix Monty evaluator failed. Check the source, input mapping and output labels.')
    return {out.name: {k: item[k] for k in ('label', 'score', 'explanation')}
            for out, item in zip(outputs, results, strict=True)}
