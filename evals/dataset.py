"""Freeze Phoenix examples before starting AX. Never execute dataset-supplied code."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import quote

from evals import save


DEFAULT = 'Popot AX'
ROLES = ('backend_engineer', 'qa_engineer', 'planner', 'code_reviewer', 'frontend_engineer', 'analyst')
SEED = Path(__file__).with_name('cases.json')


def snapshot(data, selected=()):
    from evals.scoring import SELF_INSTRUCTION

    contracts = {c['id']: c for c in json.loads(SEED.read_text())}
    wanted = set(selected)
    cases = []
    for row in data['examples']:
        node_id = row.get('node_id', row['id'])
        if wanted and node_id not in wanted:
            continue
        item = row['input']
        task, role = item.get('task'), item.get('role', 'backend_engineer')
        case_id = item.get('case_id', 'task-' + hashlib.sha256(node_id.encode()).hexdigest()[:16])
        if not isinstance(case_id, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}', case_id):
            raise ValueError('Invalid case_id')
        if role not in ROLES or not isinstance(task, str) or not task.strip():
            raise ValueError('Expected a task and an allowed AX role')
        case = {'id': case_id, 'task': task, 'role': role, 'example_id': row['id']}
        if item.get('followup') is not None:
            if not isinstance(item['followup'], str) or not item['followup'].strip():
                raise ValueError('Expected a non-empty followup')
            case['followup'] = item['followup']
        # Older AX exports included the harness instruction in the input.
        case['task'] = task.removesuffix(SELF_INSTRUCTION)
        original = contracts.get(case_id)
        if original and all(case.get(k) == original.get(k) for k in ('role', 'task', 'followup')):
            case['contract'] = case_id
            if 'contract_version' in original:
                case['contract_version'] = original['contract_version']
        else:
            case['contract'] = 'custom'
            if original:
                case['id'] = 'custom-' + case_id
        case['input'] = item
        if row.get('metadata'):
            case['metadata'] = row['metadata']
        if row.get('output'):
            case['reference'] = row['output']
        cases.append(case)
    if not cases or len({c['id'] for c in cases}) != len(cases):
        raise ValueError('Expected tasks with unique case IDs')
    if selected and (len(cases) != len(selected) or len(wanted) != len(selected)):
        raise ValueError('Invalid example selection')
    return {'dataset_id': data['dataset_id'], 'version_id': data['version_id'], 'cases': cases}


def fetch(api, dataset_id, version_id=None, selected=()):
    data = api.call('/v1/datasets/' + quote(dataset_id, safe='') + '/examples',
                    params={'version_id': version_id} if version_id else {})['data']
    if data['dataset_id'] != dataset_id or (version_id and data['version_id'] != version_id):
        raise ValueError('Phoenix dataset version mismatch')
    return snapshot(data, selected)


def experiment_splits(api, dataset, cases):
    """Tell Phoenix how many examples to expect without copying the dataset."""
    ids = sorted(case['example_id'] for case in cases)
    if set(ids) == {row['id'] for row in dataset.examples}:
        return None
    digest = hashlib.sha256(json.dumps([dataset.id, ids]).encode()).hexdigest()[:16]
    name = f'AX-{len(ids)}-{digest}'
    path = '/v1/datasets/' + quote(dataset.id, safe='')
    try:
        api.call(path + '/splits', payload={'name': name, 'example_ids': ids})
    except RuntimeError as exc:
        if str(exc) != 'Phoenix HTTP 409':
            raise
        data = api.call(path + '/examples', params={'version_id': dataset.version_id, 'split': name})['data']
        if sorted(row['id'] for row in data['examples']) != ids:
            raise ValueError('Phoenix split contains a different selection') from exc
    return [name]


def default_id(api, *, seed=False):
    from evals.runtime import _pages
    existing = next((d for d in _pages(api, '/v1/datasets', {}) if d['name'] == DEFAULT), None)
    if existing:
        if seed:
            from evals.bindings import OBJECTIVE, install
            # Migrate the original unbound dataset once. Keep later UI removals.
            if not api.call('/v1/evaluators', params={'type': 'code', 'name': OBJECTIVE})['data']:
                install(api, existing['id'])
        return existing['id']
    if not seed:
        raise ValueError('Missing Popot AX dataset. Run bash evals/up.sh')
    from phoenix.client import Client
    client = Client(base_url=api.endpoint, api_key=api.api_key)
    cases = json.loads(SEED.read_text())
    dataset = client.datasets.create_dataset(name=DEFAULT, inputs=[
        {'case_id': c['id'], 'role': c['role'], 'task': c['task'], 'followup': c.get('followup')}
        for c in cases])
    from evals.bindings import install
    install(api, dataset.id)
    return dataset.id


def load(dataset_id=None, version_id=None, selected=()):
    from tempfile import TemporaryDirectory
    from evals.worker import launch

    arguments = []
    if dataset_id:
        arguments += ['--dataset', dataset_id]
    if version_id:
        arguments += ['--version', version_id]
    for example_id in selected:
        arguments += ['--example', example_id]
    with TemporaryDirectory() as tmp:
        target = Path(tmp) / 'source'
        launch('evals.dataset', target, arguments, api_key_env='PHOENIX_ADMIN_SECRET')
        return json.loads((target / 'dataset.json').read_text())


if __name__ == '__main__':
    from evals.runtime import API
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', default='http://phoenix:6006')
    parser.add_argument('--api-key-env', default='PHOENIX_ADMIN_SECRET')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--dataset')
    parser.add_argument('--version')
    parser.add_argument('--example', action='append', default=[])
    parser.add_argument('--seed', action='store_true')
    parser.add_argument('--freeze-evaluators', action='store_true')
    args = parser.parse_args()
    api = API(args.endpoint, os.environ[args.api_key_env])
    if args.seed:
        print('Popot AX dataset:', default_id(api, seed=True))
    else:
        if not args.output:
            parser.error('--output is required for a dataset snapshot')
        data = fetch(api, args.dataset or default_id(api), args.version, args.example)
        save(args.output / 'dataset.json', data)
        if args.freeze_evaluators:
            from evals.judges import configuration
            from evals.scoring import settings
            judge = settings()['judge']
            save(args.output / 'selection.json',
                 configuration(api, judge['model'], judge['evaluator'], dataset_id=data['dataset_id']))
