"""Run frozen model/parameter variants with bounded parallelism and save paired comparisons."""
import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import shutil

from evals import exclusive, save
from evals.compare import compare, load, render
from evals.settings import direct_profile, gateway_providers, load_config, validate_config, positive_count
from evals.names import experiment_name


ROOT = Path(__file__).resolve().parents[1]


def run(output, config, *, cases=(), repetitions=None, resume=False, parallel_models=None, rating_reference=None,
        judge=None, evaluator=None, dataset=None, dataset_id=None, set_baseline=True, objective=None):
    config = dict(config)
    if repetitions is not None:
        config['repetitions'] = repetitions
    if parallel_models is not None:
        config['parallel_models'] = parallel_models
    validate_config(config)
    from ax_local.config import AX_CONFIG
    concurrency = min(config.get('parallel_models', 1), len(config['variants']))
    slots = concurrency * (AX_CONFIG['delegation']['max_depth'] + 1) + AX_CONFIG['warm_workers']
    if concurrency > 1 and slots > AX_CONFIG['max_workers']:
        raise ValueError(f'Parallel evals need {slots} worker slots including reserve; max_workers={AX_CONFIG["max_workers"]}')
    if resume:
        source = output / '.launcher/evals/dataset.json'
        dataset = json.loads(source.read_text()) if source.exists() else None
        if dataset_id and (not dataset or dataset['dataset_id'] != dataset_id):
            raise ValueError('Resume dataset must match the saved matrix')
    elif dataset is None and (judge or dataset_id):
        from evals.dataset import load as load_dataset
        dataset = load_dataset(dataset_id)
    all_cases = dataset['cases'] if dataset else json.loads((ROOT / 'evals/cases.json').read_text())
    known = {c['id'] for c in all_cases}
    if set(cases) - known:
        raise ValueError('Unknown case')
    if rating_reference is not None and not resume:
        from evals.rating import validate_reference
        from evals.scoring import settings, SELF_INSTRUCTION
        reference = json.loads(Path(rating_reference).read_text())
        validate_reference(reference)
        instruction = SELF_INSTRUCTION if settings()['self_assessment'] else ''
        selected = [{**c, 'task': c['task'] + instruction} for c in all_cases if not cases or c['id'] in cases]
        suite = hashlib.sha256(json.dumps(selected, sort_keys=True).encode()).hexdigest()
        if reference.get('suite_sha256') != suite or reference.get('memory_mode') != 'disabled':
            raise ValueError('Rating reference is incompatible with this suite/memory mode; no agents started')
    if not resume:
        output.mkdir(parents=True, exist_ok=False)
    with exclusive(output / '.matrix.lock'):
        return _run(output, config, cases=cases, resume=resume, rating_reference=rating_reference,
                    judge=judge, evaluator=evaluator, dataset=dataset, set_baseline=set_baseline, objective=objective)


def _launch(job):
    with job['log'].open('a') as log:
        # Let the coordinator handle terminal cancellation and await cleanup.
        subprocess.run(job['command'], cwd=ROOT, env=job['env'], check=True,
                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def _cancel(jobs):
    errors = []
    for job in jobs:
        try:
            subprocess.run(['docker', 'exec', 'popot-ax-local-api-1', 'python', '-c',
                'import sys; from pathlib import Path; Path(sys.argv[1]).touch()', job['cancel_file']],
                check=True, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append({'variant': job['name'], 'error_type': type(exc).__name__})
    return errors


def _run(output, config, *, cases, resume, rating_reference, judge, evaluator, dataset, set_baseline, objective):
    if resume:
        manifest = json.loads((output / 'matrix.json').read_text())
        previous = {**manifest['configuration'], 'parallel_models': manifest['configuration'].get('parallel_models', 1)}
        requested = {**config, 'parallel_models': config.get('parallel_models', 1)}
        legacy = previous.get('direct_profiles')
        if isinstance(legacy, dict):
            providers = gateway_providers(ROOT)
            if all(legacy.get(v['model'].partition('/')[0]) == direct_profile(v['model'], providers)
                   for v in previous['variants']):
                del previous['direct_profiles']
        if previous != requested or manifest.get('cases', []) != list(cases):
            raise ValueError('Resume configuration must match the saved matrix')
        run_id = manifest['run_id']
        set_baseline = manifest.get('set_baseline', True)
        if 'phoenix_dataset' in manifest and (not dataset or manifest['phoenix_dataset'] != {
                key: dataset[key] for key in ('dataset_id', 'version_id')}):
            raise ValueError('Missing or mismatched frozen dataset')
    else:
        run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S') + '-' + os.urandom(3).hex()
        manifest = {'configuration': config, 'started_at': datetime.now(timezone.utc).isoformat(),
                    'cases': list(cases), 'run_id': run_id, 'runs': {}, 'comparisons': {}}
    snapshot = output / '.launcher/evals'
    if not snapshot.exists():
        shutil.copytree(ROOT / 'evals', snapshot, ignore=shutil.ignore_patterns('__pycache__'))
        settings_path = snapshot / 'config.json'
        settings = json.loads(settings_path.read_text())
        settings['x-evals'] = config
        save(settings_path, settings)
        manifest['set_baseline'] = set_baseline
        if dataset:
            save(snapshot / 'dataset.json', dataset)
            manifest['phoenix_dataset'] = {key: dataset[key] for key in ('dataset_id', 'version_id')}
    if judge:
        from evals.worker import launch
        selected = snapshot / 'judging/selection.json'
        arguments = ['--judge', judge, '--evaluator', evaluator]
        if dataset:
            from evals.bindings import OBJECTIVE
            objective = objective or OBJECTIVE
            arguments += ['--dataset', dataset['dataset_id'], '--objective', objective]
        if not selected.exists() and not resume:
            launch('evals.judges', selected.parent, arguments, api_key_env='PHOENIX_ADMIN_SECRET')
        if selected.exists():
            frozen = json.loads(selected.read_text())
            if (judge, evaluator) != (frozen['model'], frozen['evaluator']['name']):
                raise ValueError('Resume judge must match the saved matrix')
            if dataset and (frozen['evaluator'].get('dataset_id') != dataset['dataset_id']
                            or frozen.get('objective', {}).get('name') != objective):
                raise ValueError('Resume requires the same frozen dataset evaluators')
            manifest['judge'] = frozen
        elif 'judge' in manifest:
            raise ValueError('Missing frozen Phoenix selection')
    manifest.update(status='running', failures={}, active_variants=[])
    for key in ('failed_variant', 'exit_code', 'error_type', 'failed_at', 'active_variant', 'finished_at'):
        manifest.pop(key, None)
    save(output / 'matrix.json', manifest)
    variants = sorted(config['variants'], key=lambda v: v['name'] != config['baseline'])
    concurrency = min(config.get('parallel_models', 1), len(variants))
    jobs, errors, attempted = [], [], set()

    def failed(name, exc):
        detail = {'error_type': type(exc).__name__, 'exit_code': getattr(exc, 'returncode', None),
                  'failed_at': datetime.now(timezone.utc).isoformat()}
        manifest['failures'][name] = detail
        if not errors:
            manifest.update(failed_variant=name, **detail)
        errors.append(exc)

    for variant in variants:
        name = variant['name']
        if name in manifest['runs']:
            continue
        directory = output / name / 'baseline'
        cancel = '/tmp/matrix-' + run_id + '-' + name + '-' + os.urandom(3).hex() + '.cancel'
        command = ['bash', str(snapshot / 'run-all.sh'), 'matrix-' + run_id + '-' + name,
                   '--model', variant['model'], '--parameters', json.dumps(variant['parameters']),
                   '--experiment', experiment_name(variant['model'], variant['parameters'], 'evals', run_id + '-' + name),
                   '--run-id', run_id, '--repetitions', str(config['repetitions']),
                   '--matrix-parallelism', str(concurrency), '--cancel-file', cancel]
        for case in cases:
            command += ['--case', case]
        if resume and (output / name).exists():
            report_path = directory / 'report.json'
            report = json.loads(report_path.read_text()) if report_path.exists() else {}
            if (not report.get('finished_at') or not report.get('planned_runs')
                    or len(report.get('results', [])) != report['planned_runs']):
                exc = ValueError('Saved capture is incomplete; refusing to repeat agents automatically')
                failed(name, exc)
                manifest['status'] = 'failed'
                save(output / 'matrix.json', manifest)
                raise exc
            command = ['bash', str(snapshot / 'publish.sh'), str(directory)]
            if set_baseline and name == config['baseline']:
                command.append('--baseline')
        env = {**os.environ, 'POPOT_EVAL_REPO_ROOT': str(ROOT),
               'POPOT_EVAL_MATRIX_RUN': '1',
               'POPOT_EVAL_LAUNCHER_ROOT': str(snapshot), 'POPOT_EVAL_OUTPUT': str(output / name), 'POPOT_EVAL_SKIP_RUNTIME': '1',
               'POPOT_EVAL_BASELINE': '1' if set_baseline and name == config['baseline'] else '0'}
        jobs.append({'name': name, 'command': command, 'env': env, 'cancel_file': cancel,
                     'log': output / (name + '.log')})

    def comparisons():
        if config['baseline'] not in manifest['runs']:
            return
        for variant in variants:
            name = variant['name']
            if name == config['baseline'] or name not in manifest['runs'] or name in manifest['comparisons'] or name in attempted:
                continue
            attempted.add(name)
            try:
                reference = load(output / config['baseline'] / 'baseline')
                candidate = load(output / name / 'baseline')
                result = compare(reference, candidate)
                save(output / name / 'baseline/comparison.json', result)
                (output / name / 'baseline/comparison.md').write_text(render(result))
                manifest['comparisons'][name] = result
            except Exception as exc:
                failed(name, exc)
        try:
            from evals.rating import write_ratings, policy
            save(output / 'matrix.json', manifest)
            rated = write_ratings(output, reference=rating_reference,
                                  rules=policy(snapshot / 'rating-policy.json') if (snapshot / 'rating-policy.json').exists() else policy())
            manifest['ratings'] = {name: {k: row[k] for k in ('score', 'lower', 'upper', 'provisional', 'recommendation')}
                                   for name, row in rated.items()}
        except Exception as exc:
            failed('rating', exc)

    pending, queue = {}, iter(jobs)
    executor = ThreadPoolExecutor(max_workers=concurrency)

    def submit():
        for job in queue:
            pending[executor.submit(_launch, job)] = job
            print('MATRIX_START', job['name'], 'log', job['log'], flush=True)
            break
        manifest['active_variants'] = [j['name'] for j in pending.values()]
        if len(pending) == 1:
            manifest['active_variant'] = manifest['active_variants'][0]
        else:
            manifest.pop('active_variant', None)
        save(output / 'matrix.json', manifest)

    try:
        for _ in range(concurrency):
            submit()
        comparisons()
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                job = pending.pop(future)
                try:
                    future.result()
                    manifest['runs'][job['name']] = str(output / job['name'] / 'baseline')
                    print('MATRIX_DONE', job['name'], flush=True)
                except Exception as exc:
                    failed(job['name'], exc)
                    print('MATRIX_FAILED', job['name'], type(exc).__name__, flush=True)
                comparisons()
                submit()
    except KeyboardInterrupt:
        manifest['cancel_errors'] = _cancel(list(pending.values()))
        for future in pending:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        for future, job in pending.items():
            if not future.cancelled() and future.exception() is None:
                manifest['runs'][job['name']] = str(output / job['name'] / 'baseline')
        manifest.update(status='cancelled', cancelled_at=datetime.now(timezone.utc).isoformat(), active_variants=[])
        manifest.pop('active_variant', None)
        save(output / 'matrix.json', manifest)
        raise
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    manifest.update(status='failed' if errors else 'completed', active_variants=[])
    manifest.pop('active_variant', None)
    manifest['finished_at'] = datetime.now(timezone.utc).isoformat()
    save(output / 'matrix.json', manifest)
    if errors:
        raise errors[0]
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--dataset', help='Phoenix dataset ID (default: Popot AX)')
    parser.add_argument('--variant', action='append', help='Select configured variants; include the baseline')
    parser.add_argument('--baseline', help='Override the configured baseline variant')
    parser.add_argument('--rating-reference', type=Path, help='Frozen rating-reference.json to reuse across matrices')
    parser.add_argument('--case', action='append', default=[])
    from evals.scoring import settings
    defaults = settings()['judge']
    parser.add_argument('--judge', default=defaults['model'])
    parser.add_argument('--evaluator', default=defaults['evaluator'])
    parser.add_argument('--objective', help='Name of the dataset code evaluator')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--quick', action='store_const', dest='repetitions', const=1)
    mode.add_argument('--repetitions', type=positive_count)
    parser.set_defaults(repetitions=5)
    parser.add_argument('--parallel-models', type=int, choices=range(1, 6), help='Maximum simultaneously measured model variants')
    parser.add_argument('--resume', action='store_true', help='Resume saved publication; never repeat an incomplete capture')
    args = parser.parse_args()
    config = load_config()
    if args.variant:
        if set(args.variant) - {v['name'] for v in config['variants']}:
            parser.error('Unknown variant')
        config['variants'] = [v for v in config['variants'] if v['name'] in args.variant]
    if args.baseline:
        config['baseline'] = args.baseline
    run(args.output.resolve(), config, cases=args.case, repetitions=args.repetitions, resume=args.resume,
        parallel_models=args.parallel_models, rating_reference=args.rating_reference,
        judge=args.judge, evaluator=args.evaluator, objective=args.objective, dataset_id=args.dataset)


if __name__ == '__main__':
    main()
