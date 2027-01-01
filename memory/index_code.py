"""Publish tracked source snapshots and refresh the code graph in Cognee's own process."""
import ast
import asyncio
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
CONTAINER = 'popot-memory-cognee-1'
SOURCES = ('ax_local', 'popot_agents', 'memory', 'scripts', 'evals')
PROJECT_FILE = 'pyproject.toml'
INDEX_DIR = Path.home() / '.popot-code-index'
PENDING = INDEX_DIR / 'popot-source.json'
REPO = INDEX_DIR / 'popot-agents'
INTERVAL = 15


def allowed(path):
    return path == Path(PROJECT_FILE) or (
        len(path.parts) > 1 and path.parts[0] in SOURCES
        and not {'tests', '..'}.intersection(path.parts)
        and path.suffix in {'.py', '.ts', '.tsx', '.js', '.mjs', '.cjs'})


def sources(repo):
    paths = subprocess.check_output(
        ['git', 'ls-files', '-z', '--', *SOURCES, PROJECT_FILE], cwd=repo)
    files = {}
    for name in paths.split(b'\0'):
        path = Path(os.fsdecode(name))
        source = repo / path
        if allowed(path) and source.resolve() == source:
            # Missing tracked files may be temporary. Stage deletions to publish them.
            files[str(path)] = source.read_text(encoding='utf-8')
    return files


def materialize(files, dest):
    if PROJECT_FILE not in files or not any(name.startswith('popot_agents/') for name in files):
        raise ValueError('Incomplete popot-agents snapshot')
    purposes = {}
    for name, text in files.items():
        path = Path(name)
        if not allowed(path):
            raise ValueError('Unexpected source path')
        if path.suffix == '.py':
            doc = ast.get_docstring(ast.parse(text, name))
            if doc:
                purposes[name] = doc.split('\n\n')[0][:400]
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    return purposes


async def ingest(remember, repo):
    result = await remember(str(repo), dataset_name='popot-agents', self_improvement=False,
                            codegraph_config={'treat_as_repository': True, 'include_documents': False,
                                              'index_vectors': False})
    if result.status != 'completed':
        raise RuntimeError(f'Cognee code indexing returned {result.status}')


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(data)
    os.replace(out.name, path)


async def refresh(remember, pending, state, repo):
    raw = pending.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if state.exists() and json.loads(state.read_bytes())['digest'] == digest:
        return False
    # A stable path preserves Cognee's repository identity for its stale-edge sweep.
    repo.mkdir(mode=0o700)
    try:
        purposes = await asyncio.to_thread(materialize, json.loads(raw), repo)
        await ingest(remember, repo)
        metadata = {'digest': digest, 'indexed_at': int(time.time()), 'purposes': purposes}
        atomic_write(state, json.dumps(metadata).encode())
        return True
    finally:
        shutil.rmtree(repo)


async def index_loop(state):
    import cognee
    last = None
    while True:
        try:
            if PENDING.exists():
                stamp = PENDING.stat().st_mtime_ns
                if stamp != last:
                    await refresh(cognee.remember, PENDING, state, REPO)
                    last = stamp
        except Exception as exc:
            # A parser traceback may include source text from the private snapshot.
            logging.warning('Code graph refresh failed (%s), will retry', type(exc).__name__)
        await asyncio.sleep(INTERVAL)


def publish(raw):
    subprocess.run(['docker', 'exec', '-i', CONTAINER, 'python', '/app/popot-sync/index_code.py',
                    '--receive'], input=raw, check=True, timeout=30)


def container_start():
    try:
        status = subprocess.run(['docker', 'inspect', '-f', '{{.State.Status}} {{.State.StartedAt}}',
                                 CONTAINER], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return status.stdout if status.stdout.startswith('running ') else None


def watch():
    # Keep one publisher per checkout. A restarted container needs a fresh snapshot.
    lock_dir = ROOT / 'ax_local/.local'
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / 'code-index.lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        previous = sent = None
        missed = 0
        while missed < 3:
            started = container_start()
            if not started:
                missed += 1
                previous = None
                time.sleep(INTERVAL)
                continue
            missed = 0
            try:
                raw = json.dumps(sources(ROOT), ensure_ascii=False).encode()
                key = started, hashlib.sha256(raw).digest()
                if previous == key and sent != key:
                    publish(raw)
                    sent = key
                previous = key
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                logging.warning('Cannot publish code snapshot (%s)', type(exc).__name__)
            time.sleep(INTERVAL)


def code_path(node):
    if node['type'] in {'CodeFileReference', 'CodeSymbol', 'ExternalDependency', 'CodeModule',
                        'ApiEndpoint', 'CodeTestReference', 'StorageResource'}:
        return node['properties'].get('file_path')
    return None


def matching_paths(nodes, query):
    needle = query.strip().casefold()
    if not needle:
        return []
    exact, symbols, partial = set(), set(), set()
    for node in nodes.values():
        path = code_path(node)
        label = node['label'].casefold()
        if path.casefold() == needle:
            exact.add(path)
        elif label == needle or label.endswith('.' + needle):
            symbols.add(path)
        elif needle in label or needle in path.casefold():
            partial.add(path)
    return sorted(exact or symbols or partial)


def location(node):
    line = node['properties'].get('line')
    suffix = f':{line}' if line else ''
    return f"{node['label']} · {code_path(node)}{suffix}"


def dependencies(graph, query='', node_id=None):
    nodes = {n['id']: n for n in graph['nodes'] if code_path(n)}
    if node_id:
        paths = [code_path(nodes[node_id])] if node_id in nodes else []
    else:
        paths = matching_paths(nodes, query)
    if len(paths) != 1:
        return {'matches': paths[:24], 'total': len(paths)}
    path = paths[0]
    local = {key for key, n in nodes.items() if code_path(n) == path}
    groups = {
        'symbols': {location(nodes[k]) for k in local if nodes[k]['type'] == 'CodeSymbol'},
        'imports': {nodes[k]['label'].split(' -> ')[-1] for k in local if nodes[k]['type'] == 'ExternalDependency'},
        'incoming': set(), 'outgoing': set(),
    }
    for edge in graph['edges']:
        a, b, label = edge['source'], edge['target'], edge['label']
        if label not in {'calls', 'instantiates', 'imports', 'implements', 'makes_request'}:
            continue
        if a in local and b in nodes and b not in local:
            groups['outgoing'].add(f'{label} {location(nodes[b])}')
        if b in local and a in nodes and a not in local:
            groups['incoming'].add(f'{label} from {location(nodes[a])}')
    needle = query.strip().casefold()

    def rank(row):
        name = row.partition(' · ')[0].casefold()
        return (not (name == needle or name.endswith('.' + needle)), needle not in name, row)

    return dict(path=path, totals={key: len(rows) for key, rows in groups.items()},
                **{key: sorted(rows, key=rank)[:24] for key, rows in groups.items()})


def main():
    if sys.argv[1:] == ['--receive']:
        INDEX_DIR.mkdir(mode=0o700, exist_ok=True)
        atomic_write(PENDING, sys.stdin.buffer.read())
    elif sys.argv[1:] == ['--watch']:
        watch()
    elif sys.argv[1:] == ['--start']:
        directory = ROOT / 'ax_local/.local'
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / 'code-index.log').open('ab') as log:
            subprocess.Popen([sys.executable, __file__, '--watch'], stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, start_new_session=True)
    elif not sys.argv[1:]:
        publish(json.dumps(sources(ROOT), ensure_ascii=False).encode())
        print('Queued popot-agents for indexing.')
    else:
        raise SystemExit('Usage: python3 memory/index_code.py [--start]')


if __name__ == '__main__':
    main()
