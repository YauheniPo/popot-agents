"""One local AX launch at a time. Phoenix has no Docker or Kubernetes access."""
import base64
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from evals import exclusive

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / 'ax_local/.local/phoenix-ax'
MAX_TRIALS = 100


def catalog():
    settings = json.loads(Path(__file__).with_name('config.json').read_text())
    judges = ['ollama-local/qwen4:latest', 'ollama-local/inkling-2-mini:latest']
    judges.extend(provider.get('route', provider['provider']) + '/' + name
                  for provider in settings['x-providers'] for name in provider['models'])
    return {'variants': settings['x-evals']['variants'], 'judges': judges,
            'evaluator': settings['x-scoring']['judge']['evaluator'], 'max_trials': MAX_TRIALS}


def validate(job):
    if not isinstance(job, dict) or set(job) - {'objective'} != {
            'dataset', 'version', 'examples', 'variant', 'judge', 'evaluator', 'repetitions', 'external'}:
        raise ValueError('Invalid launch fields')
    ids, repeats = job['examples'], job['repetitions']
    if (type(repeats) is not int or repeats < 1 or not isinstance(ids, list)
            or not 1 <= len(ids) * repeats <= MAX_TRIALS or not all(isinstance(i, str) for i in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError('Invalid number of trials or duplicate examples')
    for kind, value in [('Dataset', job['dataset']), ('DatasetVersion', job['version']),
                        *(('DatasetExample', i) for i in ids)]:
        if (not isinstance(value, str) or len(value) > 80
                or not re.fullmatch(kind.encode() + rb':[0-9]+', base64.b64decode(value, validate=True))):
            raise ValueError('Invalid Phoenix ID')
    options = catalog()
    variant = next((v for v in options['variants'] if v['name'] == job['variant']), None)
    if not variant or job['judge'] not in options['judges']:
        raise ValueError('Unknown model')
    for key in ('evaluator', 'objective'):
        if key in job and (not isinstance(job[key], str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,127}', job[key])):
            raise ValueError('Invalid evaluator name')
    if (not all(m.startswith('ollama-local/') for m in (variant['model'], job['judge']))
            and job['external'] is not True):
        raise ValueError('Explicit confirmation required for external models')
    return variant


def _write(path, data):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as out:
        json.dump(data, out)
    os.replace(out.name, path)


def _read(path):
    if not path.is_file() or path.is_symlink():
        return {}
    with open(path, opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW)) as src:
        return json.loads(src.read(32768))


def status(directory):
    ready = directory / 'ready'
    result = _read(directory / 'status.json')
    pending = _read(directory / 'request.json')
    if pending and pending['id'] != result.get('id'):
        result = {k: pending[k] for k in ('id', 'dataset', 'variant', 'trials')}
        result['state'] = 'queued'
    return {**result, 'online': ready.is_file() and time.time() - ready.stat().st_mtime < 15}


def submit(directory, job):
    validate(job)
    with exclusive(directory / 'submit.lock'):
        current = status(directory)
        if not current['online']:
            raise ValueError('AX launcher offline. Run bash evals/up.sh on the host.')
        if current.get('state') in ('queued', 'running'):
            raise ValueError('Another AX experiment is active')
        ticket = {'id': secrets.token_hex(12), 'dataset': job['dataset'], 'variant': job['variant'],
                  'trials': len(job['examples']) * job['repetitions']}
        _write(directory / 'request.json', {**ticket, 'job': job, 'created': time.time()})
        return {**ticket, 'state': 'queued'}


def consume(directory, reports):
    from evals import dataset, matrix
    from evals.settings import load_config

    pending = _read(directory / 'request.json')
    receipt = directory / 'status.json'
    if not pending or pending['id'] == _read(receipt).get('id'):
        return
    ticket = {k: pending[k] for k in ('id', 'dataset', 'variant', 'trials')}
    if not re.fullmatch('[a-f0-9]{24}', ticket['id']):
        raise ValueError('Invalid launch ticket')
    _write(receipt, {**ticket, 'state': 'running'})
    phase = 'validation'
    try:
        job = pending['job']
        variant = validate(job)
        if time.time() - pending['created'] > 60:
            raise ValueError('Expired launch request')
        config = {**load_config(), 'variants': [variant], 'baseline': variant['name'],
                  'repetitions': job['repetitions'], 'parallel_models': 1}
        output = reports / ('ax-' + ticket['id'])
        phase = 'dataset'
        source = dataset.load(job['dataset'], job['version'], job['examples'])
        phase = 'execution'
        matrix.run(output, config, dataset=source, judge=job['judge'], evaluator=job['evaluator'],
                   objective=job.get('objective'), set_baseline=False)
        phase = 'publication'
        journal = output / variant['name'] / 'baseline/phoenix.json'
        ticket.update(state='completed', experiment=json.loads(journal.read_text())['experiment_id'])
    except Exception as exc:
        traceback.print_exc()
        ticket.update(state='failed', phase=phase, error=type(exc).__name__)
    _write(receipt, ticket)


def serve():
    # Keep the host lock outside the directory writable by Phoenix.
    with exclusive(LOCAL.parent / 'phoenix-ax.lock'), ThreadPoolExecutor(max_workers=1) as pool:
        current = _read(LOCAL / 'status.json')
        if current.get('state') == 'running':
            _write(LOCAL / 'status.json', {**current, 'state': 'failed', 'phase': 'interrupted'})
        generation = _read(LOCAL / 'generation')
        _write(LOCAL / 'ready', generation)
        while _read(LOCAL / 'generation') == generation:
            os.utime(LOCAL / 'ready', follow_symlinks=False)
            if status(LOCAL).get('state') == 'queued':
                future = pool.submit(consume, LOCAL, ROOT / 'reports/evals')
                while not future.done():
                    time.sleep(2)
                    os.utime(LOCAL / 'ready', follow_symlinks=False)
                future.result()
            time.sleep(2)


def ensure():
    LOCAL.mkdir(exist_ok=True, parents=True, mode=0o700)
    if status(LOCAL).get('state') == 'running' and status(LOCAL)['online']:
        return
    generation = secrets.token_hex(8)
    _write(LOCAL / 'generation', generation)
    with (LOCAL.parent / 'phoenix-ax.log').open('a') as log:
        proc = subprocess.Popen([sys.executable, '-m', 'evals.launcher', 'serve'], cwd=ROOT,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)
    for _ in range(60):
        if _read(LOCAL / 'ready') == generation:
            return
        if proc.poll() is not None:
            break
        time.sleep(.25)
    raise RuntimeError('AX launcher unavailable. Check ax_local/.local/phoenix-ax.log')


if __name__ == '__main__':
    if sys.argv[1:] == ['serve']:
        for attempt in range(10):
            try:
                serve()
                break
            except BlockingIOError:
                if attempt == 9:
                    raise
                time.sleep(.5)
    else:
        ensure()
