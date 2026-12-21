"""Prepare AX's durable workspace for the unprivileged tool user, then serve chat."""

import os
import socket
import stat
import errno

from popot_agents.worker.session_worker import SOCKET_PATH, serve
from .delegation import make_tools
from .project_tools import make_tools as make_project_tools
from .process_metrics import ProcessMetrics

WORKSPACE_PATH = "/workspace"


def prepare_socket(path: str) -> None:
    """Discard a dead listener left in a DATA snapshot, preserving other files."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        raise RuntimeError('AX chat socket path is not a socket')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        try:
            probe.connect(path)
        except ConnectionRefusedError:
            os.unlink(path)
        else:
            raise RuntimeError('AX chat socket is already in use')


def prepare_directory(path: str, *, tool_user: bool) -> None:
    """Pin the original directory even on runtimes with incomplete O_NOFOLLOW."""
    original = os.lstat(path)
    if not stat.S_ISDIR(original.st_mode):
        raise OSError(errno.ELOOP, 'Expected a directory without symlinks', path)
    # The fixed AX mount is owned by UID 1000 on every restore. The
    # supervisor can chown it, but lacks CAP_DAC_OVERRIDE and CAP_FOWNER.
    if path == WORKSPACE_PATH:
        os.chown(path, 0, 0, follow_symlinks=False)
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISDIR(opened.st_mode) or (opened.st_dev, opened.st_ino) != (original.st_dev, original.st_ino):
            raise OSError(errno.ESTALE, 'Directory changed while opening', path)
        workspace = path == WORKSPACE_PATH and tool_user
        # AX starts control commands in /workspace. Allow the supervisor
        # group to traverse it without granting access to unrelated UIDs.
        os.fchmod(descriptor, 0o710 if workspace else 0o700)
        if tool_user:
            os.fchown(descriptor, 10001, 0 if workspace else 10001)
    finally:
        os.close(descriptor)


def main() -> None:
    os.makedirs(WORKSPACE_PATH, mode=0o700, exist_ok=True)
    if os.geteuid() == 0:
        # Substrate creates the private overlay root as 0700. UID 10001 needs
        # read/search permission on / for O_RDONLY | O_DIRECTORY traversal.
        # Preserve existing write bits and the private child-directory modes.
        root_mode = os.stat("/").st_mode & 0o7777
        if root_mode & 0o555 != 0o555:
            os.chmod("/", root_mode | 0o555)
        # AX creates /dev/shm as root:0755. All tools share UID 10001, so
        # their POSIX semaphores need no access from other unprivileged users.
        # Pin each directory rather than following a replacement or symlink.
        tool_user = os.getenv("POPOT_TOOLS_UID") == "10001"
        for path in (WORKSPACE_PATH, "/dev/shm"):
            prepare_directory(path, tool_user=tool_user)
    prepare_socket(SOCKET_PATH)
    tools = make_tools()
    tools.update(make_project_tools())
    with ProcessMetrics.from_env():
        serve(extra_tools=tools, use_pi=True)


if __name__ == "__main__":
    main()
