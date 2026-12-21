"""Populate the optional testmon index from coverage.py's per-test branch data."""
from collections import defaultdict
from contextlib import closing
import hashlib
from importlib.metadata import version
import os
from pathlib import Path
import platform
import sqlite3
import sys
import tempfile

CACHE = Path('.testmondata.ax')
_reports = defaultdict(dict)


def _environment():
    from testmon.common import get_system_packages

    digest = hashlib.sha256()
    for value in (sys.version, platform.platform(), version('pytest-testmon'), get_system_packages()):
        digest.update(value.encode() + b'\0')
    for path in ('pyproject.toml', 'conftest.py', 'scripts/testmon_cache.py',
                 'scripts/package-lock.json', 'popot_agents/worker/pi/package-lock.json'):
        if Path(path).is_file():
            digest.update(Path(path).read_bytes())
    return digest.hexdigest()


def compatible():
    if not CACHE.is_file() or CACHE.is_symlink():
        return False
    try:
        with closing(sqlite3.connect(f'file:{CACHE}?mode=ro&immutable=1', uri=True)) as db:
            return (db.execute('SELECT digest FROM ax_environment').fetchone() == (_environment(),)
                    and db.execute('SELECT 1 FROM test WHERE deps IS NOT NULL LIMIT 1').fetchone() == (1,)
                    and db.execute('PRAGMA quick_check').fetchone() == ('ok',))
    except (sqlite3.Error, OSError, ImportError):
        return False


def pytest_runtest_logstart(nodeid):
    from coverage import Coverage

    Coverage.current().switch_context(nodeid)


def pytest_runtest_logreport(report):
    _reports[report.nodeid][report.when] = report


def pytest_runtest_logfinish(nodeid):
    from coverage import Coverage

    Coverage.current().switch_context('')


def _dependencies(data, root):
    nodes = {name: {name.split('::')[0]: {1}} for name in _reports}
    for path in data.measured_files():
        absolute = Path(path).absolute()
        if not absolute.is_relative_to(root):
            continue
        relative = str(absolute.relative_to(root))
        for line, contexts in data.contexts_by_lineno(path).items():
            for name in contexts:
                if name in nodes:
                    nodes[name].setdefault(relative, set()).add(line)
    return nodes


def _build(data, root):
    from testmon.testmon_core import TestmonData

    with TestmonData.for_local_run(rootdir=str(root)) as index:
        index.determine_stable()
        index.sync_db_fs_tests(retain=set(_reports))
        fingerprints = index.get_tests_fingerprints(_dependencies(data, root), _reports)
        index.save_test_execution_file_fps(fingerprints)
        index.finish_execution(sum(item['duration'] for item in fingerprints.values()), False)


def pytest_sessionfinish(session, exitstatus):
    from coverage import Coverage

    if exitstatus or not _reports:
        return
    previous = os.environ.get('TESTMON_DATAFILE')
    try:
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            path = Path(temp) / 'index'
            os.environ['TESTMON_DATAFILE'] = str(path)
            _build(Coverage.current().get_data(), Path.cwd())
            with closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE ax_environment(digest TEXT)')
                db.execute('INSERT INTO ax_environment VALUES (?)', (_environment(),))
                db.commit()
            path.replace(CACHE)
    except Exception as exc:
        # The optional accelerator cannot turn a passing suite into a failed check.
        print(f'testmon cache unavailable: {type(exc).__name__}: {exc}', file=sys.stderr)
    finally:
        if previous is None:
            os.environ.pop('TESTMON_DATAFILE', None)
        else:
            os.environ['TESTMON_DATAFILE'] = previous


if __name__ == '__main__':
    print('--affected' if compatible() else '--fast')
