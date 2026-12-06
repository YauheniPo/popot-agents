"""Process-owned AX tasks shared by the API and evals on the same local filesystem."""
import fcntl
import logging
import os
from pathlib import Path
import re
import subprocess
import threading
import time

from ax_local.config import AX_CONFIG


log = logging.getLogger(__name__)
TASK_NAME = re.compile(r'popot-chat-[0-9a-f]{16}')


class WorkerOwnership:
    def __init__(self, directory):
        self.directory = directory
        self.handles = {}
        self.lock = threading.Lock()

    @classmethod
    def local(cls, context, namespace):
        root = Path(os.getenv('AX_WORKER_LEASE_DIR') or Path.home() / '.ax' / 'worker-leases')
        return cls(root / context / namespace)

    @staticmethod
    def _lock(path, mode):
        handle = path.open(mode)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Another process may have unlinked this inode between open and flock.
            if not os.path.samefile(path, handle.fileno()):
                raise FileNotFoundError(path)
        except BaseException:
            handle.close()
            raise
        return handle

    def claim(self, name):
        if not TASK_NAME.fullmatch(name):
            raise ValueError('Invalid AX task name')
        with self.lock:
            if name in self.handles:
                return
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            while True:
                try:
                    handle = self._lock(self.directory / name, 'a')
                    handle.truncate(0)
                    self.handles[name] = handle
                    return
                except FileNotFoundError:
                    if not self.directory.is_dir():
                        raise
                    # Recovery finished with the old inode. Open the new name.

    def release(self, name, *, confirmed=True):
        with self.lock:
            handle = self.handles.pop(name, None)
            if handle is not None:
                with handle:
                    if confirmed:
                        (self.directory / name).unlink(missing_ok=True)

    @staticmethod
    def _confirm_idle(path, handle):
        # An AX apply/resume subprocess may still be finishing after its parent dies.
        # Keep watching past its request timeout before retiring this task's marker.
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write('idle')
        elif time.time() - path.stat().st_mtime >= AX_CONFIG['cli_timeout_seconds']:
            path.unlink()

    def adopt_legacy(self, tasks, session_exists):
        """Track pre-lease Tasks belonging to persisted sessions of this API."""
        for line in tasks.splitlines():
            fields = line.split()
            if not fields or not TASK_NAME.fullmatch(fields[0]):
                continue
            name = fields[0]
            marker = self.directory / name
            if marker.exists() or not session_exists(name.removeprefix('popot-chat-')):
                continue
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                marker.touch(exist_ok=False)
            except FileExistsError:
                continue  # Another process registered this Task concurrently.

    def reconcile(self, run):
        """Park abandoned work. Retry an existing deletion until AX confirms absence."""
        if not self.directory.is_dir():
            return
        for path in self.directory.iterdir():
            if not TASK_NAME.fullmatch(path.name):
                continue
            try:
                with self._lock(path, 'r+') as handle:
                    options = {'timeout': AX_CONFIG['delete_timeout_seconds']}
                    state = run('describe', 'task', path.name, **options)
                    if state.returncode:
                        if 'code = NotFound' in state.stderr:
                            self._confirm_idle(path, handle)
                        else:
                            log.warning('AX orphan status unavailable for %s (exit %d)', path.name, state.returncode)
                        continue
                    phase = re.search(r'^Phase:[ \t]*(\w+)', state.stdout, re.MULTILINE)
                    if phase is None:
                        continue
                    if phase[1] == 'Suspended':
                        self._confirm_idle(path, handle)
                        continue
                    handle.truncate(0)
                    action = 'delete' if phase[1] == 'Terminating' else 'suspend'
                    result = run(action, 'task', path.name, **options)
                    if result.returncode:
                        log.warning('AX orphan %s failed for %s (exit %d)', action, path.name, result.returncode)
            except (FileNotFoundError, BlockingIOError):
                continue  # Already released or still owned.
            except subprocess.TimeoutExpired:
                log.warning('AX orphan recovery timed out for %s; will retry', path.name)
