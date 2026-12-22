"""Start one trusted chat after AX restores its workspace, before any tool runs."""

import json
import os
import subprocess
import sys


def start(launch):
    # AX runs spec.commands as UID 1000. Only the SSH control process can
    # prepare the volume, protect the socket and drop tools to UID 10001.
    env = {**os.environ, **launch["env"], "PYTHONNOUSERSITE": "1", "PYTHONSAFEPATH": "1"}
    with open("/run/popot/worker.log", "wb") as log:
        subprocess.Popen(launch["command"], cwd="/app", env=env, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)


if __name__ == "__main__":
    start(json.load(sys.stdin))
