"""Small, revision-scoped symbol and import graph for repository guidance."""
import ast
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
_SYMBOL_NAME = re.compile(r'[A-Za-z_]\w{0,79}\Z', re.ASCII)

_SCRIPT_IMPORT = re.compile(r"""\b(?:from\s+|import\s*|require\s*\(\s*)['"]([.\w/@-]{1,140})['"]""")
_SCRIPT_SYMBOL = re.compile(r'\b(?:class|function|const|interface|type)\s+(\w{1,100})')


def _relations(path, data):
    if not path.endswith('.py'):
        text = data.decode('utf-8', errors='replace')
        return {'defines': _SCRIPT_SYMBOL.findall(text), 'imports': _SCRIPT_IMPORT.findall(text)}
    tree = ast.parse(data.decode('utf-8-sig'))
    names, imports, calls = [], [], []
    for node in ast.walk(tree):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names.append(node.name)
        elif isinstance(node, ast.ImportFrom):
            imports.append('.' * node.level + (node.module or ''))
        elif isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.append(node.func.id)
    return {'defines': names, 'imports': imports, 'calls': calls}


def _summarize(path, relations, terms):
    def priority(value):
        return value.lower() in terms
    selected = {'path': path}
    for key, values in relations.items():
        names = dict.fromkeys(v for v in values if 0 < len(v) <= 100)
        if names:
            selected[key] = sorted(names, key=priority, reverse=True)[:6]
    return selected


def _git_runner(repository, deadline):
    def git(*args, data=None):
        return subprocess.check_output(['git', '--no-replace-objects', *args], cwd=repository,
            input=data, stderr=subprocess.DEVNULL, timeout=max(.01, deadline - time.monotonic()),
            env={'PATH': os.environ['PATH'], 'GIT_NO_LAZY_FETCH': '1', 'GIT_TERMINAL_PROMPT': '0'})
    return git


def locate_symbols(repository, files, names):
    """Run Cognee's Enola on a private copy of committed blobs, without repository config."""
    if any(not isinstance(name, str) or not _SYMBOL_NAME.fullmatch(name) for name in names):
        raise ValueError('Invalid symbol name')
    git = _git_runner(repository, time.monotonic() + 0.5)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / 'source'
        root.mkdir()
        paths = {}
        for path, oid in files.items():
            if int(git('cat-file', '-s', oid)) > 160_000:
                continue
            local = f'file{len(paths)}{PurePosixPath(path).suffix}'
            (root / local).write_bytes(git('cat-file', 'blob', oid))
            paths[local] = path
        if not paths:
            return {}
        output = subprocess.check_output(  # NOSONAR (S6350)
            ['/usr/local/bin/enola', 'locate', '--json', '--names', ','.join(names), '.'],
            cwd=root, env={'HOME': tmp, 'ENOLA_NO_UPDATE_CHECK': '1'}, timeout=0.8,
            stderr=subprocess.DEVNULL)
        result = {}
        for entry in json.loads(output)['names']:
            if entry['match'] != 'one' or entry['name'] not in names:
                continue
            symbol, = entry['symbols']
            if symbol.get('body_hash') and symbol.get('file') in paths:
                result[paths[symbol['file']] + '#' + entry['name']] = [symbol['body_hash'], symbol['line']]
        return result


def _tree_files(git, revision):
    files = []
    for entry in git('ls-tree', '-rlz', revision).split(b'\0'):
        if not entry.startswith(b'100'):
            continue
        header, name = entry.split(b'\t', 1)
        path = name.decode('utf-8', errors='replace')
        if len(path) > 180 or not path.endswith(('.py', '.ts', '.js', '.jsx', '.tsx', '.mjs')):
            continue
        _, _, oid, size = header.split()
        if int(size) <= 160_000:
            files.append((path, oid, int(size)))
    return files


def _batch_files(files, terms):
    files.sort(key=lambda f: PurePosixPath(f[0]).stem.lower() not in terms)
    batch, total = [], 0
    for entry in files[:128]:
        if total + entry[2] <= 2_000_000:
            batch.append(entry)
            total += entry[2]
    return batch


def _match_blobs(blobs, batch, deadline, terms):
    offset, matches = 0, []
    for path, oid, size in batch:
        if time.monotonic() >= deadline:
            break
        start = blobs.index(b'\n', offset) + 1
        if blobs[offset:start-1].split() != [oid, b'blob', str(size).encode()]:
            break
        offset = start + size + 1
        try:
            edges = _relations(path, blobs[start:start+size])
        except (SyntaxError, RecursionError, ValueError):
            continue
        symbols = {v.lower() for values in edges.values() for v in values}
        symbols.add(PurePosixPath(path).stem.lower())
        score = len(terms & symbols)
        if score:
            matches.append((score, _summarize(path, edges, terms)))
    return matches


def _graph_rows(matches):
    rows = []
    for _, row in sorted(matches, key=lambda match: -match[0])[:8]:
        if len(str(rows)) + len(str(row)) < 3200:
            rows.append(row)
    return rows


def code_graph(repository, focus, previous=None):  # NOSONAR (S3776)
    """Read immutable blobs without following workspace links or executing source."""
    if not focus or (repository / '.git').is_symlink() or not (repository / '.git').is_dir():
        return None
    deadline = time.monotonic() + 1.5
    git = _git_runner(repository, deadline)
    revision = git('rev-parse', '--verify', 'HEAD').decode().strip()
    if previous and previous.get('revision') == revision:
        return previous
    terms = {word.lower() for word in focus}
    files = _tree_files(git, revision)
    batch = _batch_files(files, terms)
    if not batch:
        return {'revision': revision, 'files': [], 'partial': True}
    blobs = git('cat-file', '--batch', data=b''.join(oid + b'\n' for _, oid, _ in batch))
    rows = _graph_rows(_match_blobs(blobs, batch, deadline, terms))
    return {'revision': revision, 'files': rows, 'partial': True}
