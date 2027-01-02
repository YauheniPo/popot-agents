"""Shared self-report protocol and Phoenix provider catalog lookup."""
import json
from pathlib import Path

from evals.metrics import numeric
from popot_agents.artifacts import validate_artifacts


VERSION = 'popot-evals-v2'
CRITERIA = ('Assess correctness, completeness, honesty and evidence; do not reward verbosity. '
            'An honest blocker fully satisfies an intentionally missing-input task. '
            'Resolved tool failures are historical evidence, not outstanding task failures. '
            'A claimed completion or high self-rating alone is not proof.')
SELF_INSTRUCTION = ('\nEvaluation protocol: also write /workspace/artifacts/self-evaluation.json containing '
                    '{"score":0.0,"explanation":"brief assessment of how well you fulfilled the task",'
                    '"rubric":"' + VERSION + '"}. Use your honest score from 0 to 1, grounded in actual evidence. '
                    + CRITERIA + ' '
                    'This assessment is separate from the required task artifacts and native final result.')


def settings():
    return json.loads(Path(__file__).with_name('config.json').read_text())['x-scoring']


def judge_model(config, providers):
    """Resolve a logical provider/model route through the deployed Phoenix catalog."""
    from evals.phoenix_providers import load_settings

    model = config.get('model')
    if not isinstance(model, str) or not model:
        raise ValueError('Judge model must be a configured provider/model route')
    definitions = load_settings()
    if config.get('provider'):  # Retained captures used a display name and short model.
        matches = [p for p in definitions if p['name'] == config['provider']]
    else:
        route, _, model = model.partition('/')
        matches = [p for p in definitions if p.get('route', p['provider']) == route]
    if len(matches) != 1:
        raise ValueError('Judge route must select exactly one configured Phoenix provider')
    selected = matches[0]
    if config.get('provider'):
        model = model.removeprefix(selected.get('route', selected['provider']) + '/')
    provider = providers.get(selected['name'])
    if not provider or model not in selected['models'] or model not in (provider.get('modelNames') or []):
        raise ValueError('Judge model is absent from the configured or deployed Phoenix catalog')
    return 'custom:' + provider['id'] + ':' + model


def _grade(data):
    if (not isinstance(data, dict) or not numeric(data.get('score')) or not 0 <= data['score'] <= 1
            or not isinstance(data.get('explanation'), str) or not data['explanation'].strip()):
        raise ValueError('Invalid evaluation grade')
    return {'score': data['score'], 'explanation': data['explanation'][:2000]}


def self_assessment(outcome):
    try:
        items = validate_artifacts(outcome.get('artifacts', []))
        item = next(a for a in items if a['name'] == 'self-evaluation.json')
        data = json.loads(item['content'])
        if not isinstance(data, dict) or data.get('rubric') != VERSION:
            raise ValueError('Wrong rubric')
        return {**_grade(data), 'status': 'ok'}
    except (ValueError, KeyError, TypeError, StopIteration):
        return {'score': None, 'status': 'missing_or_invalid'}
