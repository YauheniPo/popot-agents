"""Measure ranked synthetic recall in an isolated Cognee and optionally run four model calls."""
import argparse
import http.client
import json
import os
import secrets
import subprocess
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from statistics import median
from urllib import request

from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import RECALL_MODES
from popot_agents.worker.cognee_memory import CogneeMemory
from popot_agents.worker.turn_memory import pack_recall

ROOT = Path(__file__).resolve().parents[1]
WEEKLY_DIR = Path.home() / '.local/state/popot-agents/memory-ab'
MODEL = 'deepseek-v4.1-flash:1214'
CASES = (
    ('What is the Nimbus orchid sensor calibration code?',
     'The Nimbus orchid sensor calibration code is IVORY-4827.', 'IVORY-4827'),
    ('Which routing lane is assigned to the Solace paper archive?',
     'The Solace paper archive uses routing lane JUNIPER-9614.', 'JUNIPER-9614'),
)
DISTRACTORS = ('The Nimbus weather station uses maintenance desk ALDER-3021.',
               'The Solace orchid garden uses watering zone PINE-8310.',
               'The Delta archive sends paper to recycling lane HAZEL-2173.')
COMPARISON_CASES = CASES + (
    ('Which queue should I use to rerun failed Atlas webhook deliveries?',
     'Atlas retries undelivered webhooks through queue MAPLE-4832.', 'MAPLE-4832'),
    ('What is the identifier for restoring a Zephyr database backup?',
     'Zephyr restores PostgreSQL snapshots with job AZURE-5364.', 'AZURE-5364'),
    ('Какой код у проверки миграций проекта Quartz?',
     'Quartz verifies database migrations with check QUILL-8445.', 'QUILL-8445'),
    ('How do I identify the offline test for the Atlas event dispatcher?',
     'Atlas dispatcher runs offline tests in suite COMET-3579.', 'COMET-3579'),
)


def compare(client, answer=None):
    """Rotate retrieval order. Only the first case optionally uses the paid model."""
    modes = {mode: {'ranks': [], 'latency_ms': [], 'fallbacks': []} for mode in RECALL_MODES}
    contexts = {'NONE': []}
    corpus = {*DISTRACTORS, *(row[1] for row in COMPARISON_CASES)}
    for i, (query, fact, _) in enumerate(COMPARISON_CASES):
        offset = i % len(RECALL_MODES)
        for mode in RECALL_MODES[offset:] + RECALL_MODES[:offset]:
            start = time.monotonic()
            result = client.recall(query, 'synthetic-eval', top_k=3, mode=mode, details=True)
            row = modes[mode]
            row['latency_ms'].append(round(1000 * (time.monotonic() - start)))
            if result['fallback']:
                row['fallbacks'].append(result['fallback'])
            packed, _, _ = pack_recall(result['hits'])
            texts = [item['text'] if isinstance(item, dict) else item for item in packed]
            if not set(texts) <= corpus:
                raise ValueError('Unexpected synthetic search result')
            row['ranks'].append(texts.index(fact) + 1 if fact in texts else 0)
            if i == 0:
                contexts[mode] = texts
    for row in modes.values():
        ranks = row['ranks']
        row['recall@3'] = sum(bool(rank) for rank in ranks) / len(ranks)
        row['precision@3'] = row['recall@3'] / 3
        row['mrr'] = sum(1 / rank for rank in ranks if rank) / len(ranks)
        row['median_ms'] = median(row['latency_ms'])
    runs = []
    if answer:
        question, _, expected = COMPARISON_CASES[0]
        for mode, texts in contexts.items():
            messages = [{'role': 'system', 'content': 'Return only the requested identifier or UNKNOWN if absent. Do not guess.'}]
            if texts:
                messages.append({'role': 'user', 'content': render_prompt('memory/context') + '\n' + json.dumps(texts)})
            messages.append({'role': 'user', 'content': question})
            result = answer(messages)
            runs.append({'mode': mode, 'correct': result['answer'].strip() == expected,
                         **{k: v for k, v in result.items() if k != 'answer'}})
    return {'modes': modes, 'runs': runs}


def evaluate(recall, answer=None):
    """One relevant record per case. Duplicate hits get no additional credit."""
    ranks, runs = [], []
    for index, (question, fact, expected) in enumerate(CASES):
        started = time.monotonic()
        hits = recall(question)[:3]
        elapsed = round(1000 * (time.monotonic() - started))
        texts = [hit.get('text', '').strip() for hit in hits]
        rank = texts.index(fact) + 1 if fact in texts else 0
        ranks.append(rank)
        if not answer:
            continue
        chunks, _, _ = pack_recall(hits)
        # Restrict paid requests to the synthetic corpus, even on a bad retrieval.
        if not chunks or any(text not in {*DISTRACTORS, *(row[1] for row in CASES)} for text in texts):
            raise ValueError('Unexpected synthetic search result')
        context = render_prompt('memory/context') + '\n' + json.dumps(chunks, ensure_ascii=False)
        for enabled in ([False, True] if index % 2 == 0 else [True, False]):
            messages = [{'role': 'system', 'content': 'Return only the requested identifier or UNKNOWN if absent. Do not guess.'}]
            if enabled:
                messages.append({'role': 'user', 'content': context})
            messages.append({'role': 'user', 'content': question})
            result = answer(messages)
            runs.append({'case': index + 1, 'memory': enabled, 'rank': rank if enabled else None,
                         'recall_ms': elapsed if enabled else 0, 'correct': result['answer'].strip() == expected,
                         **{k: v for k, v in result.items() if k != 'answer'}})
    hit_rate = sum(bool(r) for r in ranks) / len(ranks)
    effect = {'helped': 0, 'hurt': 0, 'unchanged': 0}
    for left, right in zip(runs[::2], runs[1::2]):
        enabled, baseline = (left, right) if left['memory'] else (right, left)
        if enabled['correct'] == baseline['correct']:
            effect['unchanged'] += 1
        else:
            effect['helped' if enabled['correct'] else 'hurt'] += 1
    return {'ranks': ranks, 'recall@3': hit_rate, 'precision@3': hit_rate / 3,
            'mrr': sum(1 / r for r in ranks if r) / len(ranks), 'runs': runs,
            'paired_effect': effect if runs else None}


def ollama(messages):
    connection = http.client.HTTPSConnection('ollama.com', timeout=35)
    body = json.dumps({'model': MODEL, 'messages': messages, 'temperature': 0,
                       'max_tokens': 40, 'reasoning_effort': 'none', 'stream': False})
    started = time.monotonic()
    try:
        connection.request('POST', '/v1/chat/completions', body.encode(), {
            'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['OLLAMA_API_KEY']})
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f'Ollama HTTP {response.status}')
        result = json.load(response)
    finally:
        connection.close()
    usage = result.get('usage') or {}
    return {'answer': result['choices'][0]['message']['content'], 'model': result.get('model', MODEL),
            'elapsed_ms': round(1000 * (time.monotonic() - started)), 'cost_usd': usage.get('cost'),
            'tokens_in': usage.get('prompt_tokens'), 'tokens_out': usage.get('completion_tokens')}


@contextmanager
def isolated_cognee(*, multilingual=False):
    """Only share the existing model cache, read-only. Never mount project memory."""
    config = json.loads((ROOT / 'memory/config.json').read_text())['services']['cognee']
    image = subprocess.check_output(['docker', 'inspect', '-f', '{{.Config.Image}}',
                                     'popot-memory-cognee-1'], text=True).strip()
    env = dict(config['environment'], DEFAULT_USER_PASSWORD=secrets.token_urlsafe(24),
               HF_HUB_OFFLINE='1', HF_HOME='/fixture-cache/huggingface',
               FASTEMBED_CACHE_PATH='/fixture-cache/fastembed', LLM_MODEL='openai/' + MODEL)
    args = ['docker', 'run', '--rm', '-d', '--tmpfs', '/cognee-storage:rw,mode=1777',
            '--add-host', 'cognee-web:127.0.0.1', '-p', '127.0.0.1::8000',
            '--mount', 'type=volume,source=popot-memory_cognee-system,volume-subpath=model-cache,target=/fixture-cache,readonly']
    if multilingual:
        env['EMBEDDING_MODEL'] = env.pop('AX_MULTILINGUAL_MODEL')
    for name in env:
        args.extend(['-e', name])
    for folder, target in [('memory', 'popot-sync'), ('.github/workflows', 'project-workflows'),
                           ('config', 'config'), ('popot_agents', 'popot_agents')]:
        args.extend(['-v', f'{ROOT / folder}:/app/{target}:ro'])
    args.extend(['--entrypoint', config['entrypoint'][0], image, *config['entrypoint'][1:]])
    cid = subprocess.check_output(args, text=True, env={**os.environ, **env}).strip()
    try:
        host = subprocess.check_output(['docker', 'port', cid, '8000/tcp'], text=True).strip()
        url = 'http://' + host
        for _ in range(60):
            try:
                with request.urlopen(url + '/health', timeout=2) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(1)
        else:
            raise TimeoutError('Isolated Cognee did not start')
        yield CogneeMemory(url, env['DEFAULT_USER_PASSWORD'], timeout=120)
    finally:
        subprocess.run(['docker', 'stop', '-t', '10', cid], check=True, stdout=subprocess.DEVNULL)


def weekly(directory, week, recall, answer):
    """Reserve this week's four synthetic calls before any request, even on failure."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (week + '.json')
    try:
        with path.open('x') as out:
            json.dump({'status': 'reserved'}, out)
    except FileExistsError:
        return None
    calls = 0

    def bounded(messages):
        nonlocal calls
        if calls >= 4:
            raise RuntimeError('Weekly request budget exhausted')
        calls += 1
        return answer(messages)

    try:
        report = evaluate(recall, bounded)
        delta = sum((1 if r['memory'] else -1) for r in report['runs'] if r['correct'])
        report.update(status='completed', accuracy_delta=delta / len(CASES), week=week)
    except Exception as exc:
        path.write_text(json.dumps({'status': 'failed', 'calls': calls, 'error': type(exc).__name__}))
        raise
    path.write_text(json.dumps(report, indent=2))
    return report


def compare_embeddings():
    translations = (
        'Как откалибровать датчик орхидей Nimbus, какой нужен код?',
        'По какой линии отправлять бумаги в архив Solace?',
        'Через какую очередь Atlas повторяет доставку вебхуков после сбоя?',
        'Какая задача восстанавливает базу Zephyr из резервной копии?',
        'Which check verifies database migrations in Quartz?',
        'Как называется автономный тест диспетчера событий Atlas?',
    )
    cases = {'en': [], 'ru': []}
    for (query, fact, _), translation in zip(COMPARISON_CASES, translations, strict=True):
        english, russian = (query, translation) if query.isascii() else (translation, query)
        cases['en'].append((english, fact))
        cases['ru'].append((russian, fact))
    negatives = ('Nimbus orchid sensor replacement part number is LEAF-9431.',
                 'The Solace paper archive backup job is PEAR-8754.',
                 'Atlas restores its database with job STAR-4392.',
                 'Zephyr checks migration files in test NIGHT-8493.',
                 'Quartz archives completed jobs in queue PLUM-7302.')
    report = {}
    for multilingual in (False, True):
        with isolated_cognee(multilingual=multilingual) as client:
            for text in [*DISTRACTORS, *negatives, *(row[1] for row in COMPARISON_CASES)]:
                client.remember(text, 'synthetic-eval', run_in_background=False)
            rows = {}
            for lang, questions in cases.items():
                ranks = []
                for query, fact in questions:
                    hits = client.recall(query, 'synthetic-eval', top_k=3, mode='CHUNKS')
                    texts = [h['text'].strip() for h in hits]
                    ranks.append(texts.index(fact) + 1 if fact in texts else 0)
                rows[lang] = {'ranks': ranks, 'recall@3': sum(map(bool, ranks)) / len(ranks),
                              'mrr': sum(1 / r for r in ranks if r) / len(ranks)}
            report['multilingual' if multilingual else 'configured'] = rows
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compare', action='store_true', help='Compare chunks, graph and hybrid on six cases')
    parser.add_argument('--embeddings', action='store_true', help='Compare local embeddings on paired English and Russian queries')
    parser.add_argument('--paid', action='store_true', help='Allow four synthetic Ollama Cloud requests')
    parser.add_argument('--weekly', action='store_true', help='Run one paired paid evaluation per ISO week')
    args = parser.parse_args()
    if args.weekly:
        if not args.paid or args.compare or args.embeddings:
            parser.error('Use --weekly only with --paid')
        week = date.today().strftime('%G-W%V')
        directory = WEEKLY_DIR
        if (directory / (week + '.json')).exists():
            print('Already reserved', week)
            return
    if args.embeddings:
        if args.paid or args.compare:
            parser.error('--embeddings runs separately without paid requests')
        print(json.dumps(compare_embeddings(), indent=2))
        return
    if args.paid:
        from popot_agents.orchestrator.main import load_dotenv
        load_dotenv(ROOT / '.env')
        if not os.getenv('OLLAMA_API_KEY'):
            parser.error('OLLAMA_API_KEY is missing')
    with isolated_cognee() as client:
        cases = COMPARISON_CASES if args.compare else CASES
        for text in [*(row[1] for row in cases), *DISTRACTORS]:
            client.remember(text, 'synthetic-eval', run_in_background=False)
        if args.weekly:
            from popot_agents.runtime_config import MEMORY
            mode = MEMORY['recall_mode']
            report = weekly(directory, week, lambda q: client.recall(q, 'synthetic-eval', top_k=3, mode=mode), ollama)
            print(json.dumps(report, indent=2))
            return
        if args.compare:
            print(json.dumps(compare(client, ollama if args.paid else None), indent=2))
            return
        report = evaluate(lambda q: client.recall(q, 'synthetic-eval', top_k=3), ollama if args.paid else None)
        print(json.dumps(report, indent=2))
        if report['recall@3'] < 1:
            raise SystemExit('Missing synthetic references')


if __name__ == '__main__':
    main()
