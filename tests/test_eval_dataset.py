"""AX launch and result identity for native Phoenix examples."""
from pathlib import Path
import json
import pytest


def example(text='Review the patch', **fields):
    return {'id': 'RGF0YXNldEV4YW1wbGU6MQ==', 'input': {'task': text, **fields},
            'output': {'criterion': 'Identify the bug'}}


def test_dataset_launch_freezes_selected_examples_and_reference():
    from evals.dataset import snapshot
    record = example(role='code_reviewer', followup='Check again')
    other = {**example('Other'), 'id': 'RGF0YXNldEV4YW1wbGU6Mg=='}
    data = {'dataset_id': 'dataset', 'version_id': 'v1', 'examples': [other, record]}
    result = snapshot(data, [record['id']])
    assert result['version_id'] == 'v1'
    case, = result['cases']
    assert case['example_id'] == record['id']
    assert case['role'] == 'code_reviewer'
    assert case['task'] == 'Review the patch'
    assert case['followup'] == 'Check again'
    assert case['reference'] == record['output']
    with pytest.raises(ValueError):
        snapshot(data, ['missing'])


def test_custom_tasks_cannot_silently_inherit_unrelated_checks_or_privileged_roles():
    from evals.dataset import snapshot
    def select(row):
        return snapshot({'dataset_id': 'd', 'version_id': 'v', 'examples': [row]})['cases'][0]
    for fields in [{'case_id': '../config'}, {'role': 'project_operator'}, {'role': 'missing'}]:
        row = example(**fields)
        with pytest.raises(ValueError):
            select(row)
    custom = select(example(case_id='code_fix'))
    assert custom['contract'] == 'custom'
    built_in = next(c for c in json.loads(Path('evals/cases.json').read_text()) if c['id'] == 'delegation')
    case = select(example(built_in['task'], case_id='delegation', role='planner'))
    assert case['contract'] == 'delegation'
    assert case['contract_version'] == 2


def test_pinned_phoenix_examples_are_used_instead_of_local_seed_on_edits():
    from evals.dataset import fetch
    calls = []

    class Phoenix:
        def call(self, path, *, params):
            calls.append((path, params))
            return {'data': {'version_id': 'v2', 'dataset_id': 'dataset', 'examples': [example('Edited in Phoenix')]}}

    client = Phoenix()
    saved = fetch(client, 'dataset', 'v2')
    assert calls == [('/v1/datasets/dataset/examples', {'version_id': 'v2'})]
    assert saved['cases'][0]['task'] == 'Edited in Phoenix'
    with pytest.raises(ValueError):
        fetch(client, 'dataset', 'stale')


def test_ax_runs_pinned_task_with_original_example_id(tmp_path, monkeypatch):
    from unittest.mock import Mock, patch
    from evals import baseline, save
    from evals.dataset import snapshot
    from evals.scoring import SELF_INSTRUCTION

    dataset = snapshot({'dataset_id': 'd', 'version_id': 'v', 'examples': [example('Edited in Phoenix' + SELF_INSTRUCTION)]})
    save(tmp_path / 'dataset.json', dataset)
    directory = tmp_path / 'result'
    monkeypatch.setattr('sys.argv', ['baseline', '--output', str(directory), '--dataset', str(tmp_path / 'dataset.json')])
    with patch('evals.baseline.start_server', return_value=(Mock(), Mock(), Mock(), {'evals': {}})), \
            patch('evals.baseline.call', return_value={'outcome': {'status': 'completed'}}) as send:
        baseline.main()
    prompt = send.call_args.args[2]['task']
    assert 'Edited in Phoenix' in prompt
    assert prompt.count(SELF_INSTRUCTION) == 1
    config = json.loads((directory / 'config.json').read_text())
    assert config['phoenix_dataset'] == {'dataset_id': 'd', 'version_id': 'v'}
    assert config['cases'][0]['example_id'] == example()['id']


def test_matrix_uses_frozen_tasks_and_does_not_replace_baseline_for_ui_runs(tmp_path):
    from unittest.mock import patch
    from evals.dataset import snapshot
    from evals.matrix import run
    from tests.test_eval_settings import unified_settings
    dataset = snapshot({'dataset_id': 'd', 'version_id': 'v', 'examples': [example()]})
    output = tmp_path / 'matrix'
    config = unified_settings()
    config['variants'] = config['variants'][:1]
    with patch('subprocess.run', side_effect=OSError('no AX available')) as launch, pytest.raises(OSError):
        run(output, config, dataset=dataset, set_baseline=False)
    assert json.loads((output / '.launcher/evals/dataset.json').read_text()) == dataset
    assert launch.call_args.kwargs['env']['POPOT_EVAL_BASELINE'] == '0'
    assert json.loads((output / 'matrix.json').read_text())['phoenix_dataset']['version_id'] == 'v'


def request():
    return dict(dataset='RGF0YXNldDoxNA==', version='RGF0YXNldFZlcnNpb246MTQ=', examples=[example()['id']],
                variant='qwen4-local', judge='ollama-local/qwen4:latest', evaluator='popot-workflow-v1',
                repetitions=1, external=False)


def test_launcher_rejects_untrusted_options_and_never_implicitly_uses_external_models():
    from evals.launcher import validate
    validate(request())
    for change in (dict(variant='../../evil'), dict(dataset='../tmp'), dict(examples=[]),
                   dict(examples=[example()['id']] * 2), dict(variant='nemotron-3.5-super-vl'),
                   dict(judge='not-configured/model', external=True), dict(roles={'admin': {}}),
                   dict(repetitions=True), dict(repetitions=0), dict(evaluator='--help')):
        job = {**request(), **change}
        with pytest.raises(ValueError):
            validate(job)
    validate({**request(), 'variant': 'nemotron-3.5-super-vl', 'external': True})


def test_launch_is_single_use_and_reuses_the_existing_matrix_runner(tmp_path):
    from unittest.mock import patch
    from evals import save
    from evals.launcher import submit, consume, status
    (tmp_path / 'ready').touch()
    job = request()
    ticket = submit(tmp_path, job)
    assert status(tmp_path)['state'] == 'queued'
    with pytest.raises(ValueError):
        submit(tmp_path, job)
    def measured(output, config, **kwargs):
        assert status(tmp_path)['state'] == 'running'
        assert kwargs['set_baseline'] is False
        assert kwargs['judge'] == job['judge']
        assert config['variants'][0]['name'] == job['variant']
        assert config['repetitions'] == 1
        save(output / job['variant'] / 'baseline/phoenix.json', {'experiment_id': 'result'})
    with patch('evals.dataset.load', return_value={'cases': [example()]}) as load, \
            patch('evals.matrix.run', side_effect=measured) as run:
        consume(tmp_path, tmp_path / 'reports')
        consume(tmp_path, tmp_path / 'reports')
        assert run.call_count == 1
        load.assert_called_once_with(job['dataset'], job['version'], job['examples'])
    receipt = status(tmp_path)
    assert receipt['id'] == ticket['id']
    assert receipt['state'] == 'completed'
    assert receipt['experiment'] == 'result'


def test_subset_limits_phoenix_expected_runs_and_does_not_change_existing_splits():
    from evals.dataset import experiment_splits
    from types import SimpleNamespace
    from unittest.mock import Mock
    api = Mock()
    dataset = SimpleNamespace(id='ds', version_id='v', examples=[{'id': 'a'}, {'id': 'b'}])
    api.call.return_value = {'data': {'id': 'split'}}
    cases = [{'example_id': 'a', 'id': 'one'}, {'example_id': 'b', 'id': 'two'}]
    assert experiment_splits(api, dataset, cases) is None
    api.call.assert_not_called()
    selected, = experiment_splits(api, dataset, cases[:1])
    payload = api.call.call_args.kwargs['payload']
    assert payload['example_ids'] == ['a']
    assert payload['name'] == selected
    api.call.side_effect = [RuntimeError('Phoenix HTTP 409'), {'data': {'examples': [{'id': 'a'}]}}]
    assert experiment_splits(api, dataset, cases[:1]) == [selected]
    api.call.side_effect = [RuntimeError('Phoenix HTTP 409'), {'data': {'examples': dataset.examples}}]
    with pytest.raises(ValueError):
        experiment_splits(api, dataset, cases[:1])


def test_custom_task_preserves_unknown_and_skips_engineering_rating(tmp_path):
    from evals import save
    from evals.contracts import summarize
    from evals.rating import write_ratings
    from evals.report import render

    row = {'case_id': 'review', 'passed': None, 'functional_passed': None, 'false_completion': None,
           'outcome': {'status': 'completed'}, 'checks': {'expected_answer': None}, 'elapsed_seconds': 1,
           'tokens_known': 7, 'usage_complete': True, 'session_id': 'task', 'repetition': 1}
    config = {'cases': [{'id': 'review', 'contract': 'custom'}], 'source_revision': 'a', 'worker_image': 'b',
              'primary_model': 'local'}
    report = {'results': [row], 'summary': summarize([row])}
    save(tmp_path / 'config.json', config)
    save(tmp_path / 'report.json', report)
    assert '| review | unknown | unknown |' in render(report, config)
    assert write_ratings(tmp_path) == {}
    assert not (tmp_path / 'rating-reference.json').exists()


def test_dataset_evaluators_inherit_edits_and_never_fall_back_to_global_definitions():
    from evals.bindings import install, resolve
    from evals.judges import DEFAULT

    class Phoenix:
        def __init__(self):
            self.bindings = []
            self.definitions = [{'type': 'llm', 'id': 'judge', 'name': DEFAULT,
                                 'prompt': {'resolved_prompt_version_id': 'pv'},
                                 'output_configs': [{'type': 'CATEGORICAL', 'name': 'task_completion',
                                                     'values': [{'label': 'pass', 'score': 1}, {'label': 'unknown'}]}]}]

        def call(self, path, *, params=None, payload=None):
            if path == '/v1/datasets/ds/evaluators':
                if payload:
                    b = {**payload, 'id': str(len(self.bindings)), 'dataset_id': 'ds',
                         'evaluator_type': 'llm' if payload['evaluator_id'] == 'judge' else 'code'}
                    self.bindings.append(b)
                    return {'data': b}
                return {'data': self.bindings, 'next_cursor': None}
            if path == '/v1/sandbox_configs':
                return {'data': [{'backend_type': 'MONTY', 'is_usable': True, 'id': 'local',
                                  'language': 'PYTHON'}], 'next_cursor': None}
            if path == '/v1/evaluators':
                if payload:
                    item = {**payload, 'id': 'code', 'current_version_id': 'cv'}
                    self.definitions.append(item)
                    return {'data': item}
                return {'data': [d for d in self.definitions if d['name'] == params['name']]}
            if path.startswith('/v1/evaluators/'):
                return {'data': next(d for d in self.definitions if path.endswith('/' + d['id']))}
            if path == '/v1/prompt_versions/pv':
                return {'data': {'id': 'pv', 'template_format': 'MUSTACHE',
                                 'template': {'messages': [{'role': 'user', 'content': '{{evidence}}'}]}}}
            raise AssertionError(path)

    api = Phoenix()
    install(api, 'ds')
    assert len(api.bindings) == 2
    llm, code = api.bindings
    assert llm['input_mapping']['path_mapping'] == {'evidence': '$.output.evidence'}
    assert code['input_mapping']['path_mapping'] == {'facts': '$.output.facts'}
    llm['output_configs'] = [{'type': 'CATEGORICAL', 'name': 'task_completion',
                              'values': [{'label': 'pass', 'score': .8}, {'label': 'unknown'}]}]
    llm['output_configs'].append({'type': 'CATEGORICAL', 'name': 'conciseness',
                                  'values': [{'label': 'short', 'score': 1}, {'label': 'unknown'}]})
    api.definitions[1].update(source_code="def evaluate(facts): return 'pass'", current_version_id='edited')
    install(api, 'ds')
    assert len(api.bindings) == 2
    judge, objective = resolve(api, 'ds', DEFAULT)
    assert judge['outputs']['task_completion']['pass'] == .8
    assert judge['outputs']['conciseness']['short'] == 1
    assert judge['binding_id'] == llm['id']
    assert objective['current_version_id'] == 'edited'
    assert objective['binding_id'] == code['id']
    api.bindings.remove(llm)
    with pytest.raises(ValueError, match='dataset'):
        resolve(api, 'ds', DEFAULT)


def test_ax_freezes_both_dataset_evaluators_before_execution(tmp_path):
    from unittest.mock import patch
    from evals import save
    from evals.matrix import run
    from tests.test_eval_settings import unified_settings
    output = tmp_path / 'output'
    config = unified_settings()
    config['variants'] = config['variants'][:1]
    source = {'dataset_id': 'ds', 'version_id': 'version', 'cases': [{'id': 'case'}]}

    def freeze(module, directory, args, **kwargs):
        assert module == 'evals.judges'
        assert args[args.index('--dataset') + 1] == 'ds'
        assert args[args.index('--objective') + 1] == 'strict'
        save(directory / 'selection.json', {'model': 'local', 'evaluator': {'name': 'judge', 'dataset_id': 'ds'},
                                           'objective': {'name': 'strict', 'current_version_id': 'v1'}})

    with patch('evals.worker.launch', side_effect=freeze), patch('subprocess.run', side_effect=OSError('stop')):
        with pytest.raises(OSError):
            run(output, config, dataset=source, judge='local', evaluator='judge', objective='strict')
    frozen = json.loads((output / 'matrix.json').read_text())['judge']
    assert frozen['objective']['current_version_id'] == 'v1'
    with pytest.raises(ValueError, match='Resume'):
        run(output, config, resume=True, judge='local', evaluator='judge', objective='different')
