"""Install the optional weekly synthetic Cognee A/B under the current macOS login."""
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

from evals.memory_quality import ROOT, WEEKLY_DIR

LABEL = 'local.popot-agents.memory-ab'


def install():
    docker = shutil.which('docker')
    if sys.platform != 'darwin' or not docker:
        raise SystemExit('Requires macOS and Docker')
    WEEKLY_DIR.mkdir(parents=True, exist_ok=True)
    plist = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
    plist.parent.mkdir(parents=True, exist_ok=True)
    job = {
        'Label': LABEL,
        'WorkingDirectory': str(ROOT),
        'ProgramArguments': [sys.executable, '-m', 'evals.memory_quality', '--weekly', '--paid'],
        'StartCalendarInterval': {'Weekday': 0, 'Hour': 18, 'Minute': 0},
        'EnvironmentVariables': {'PATH': f'{Path(docker).parent}:/usr/bin:/bin:/usr/sbin:/sbin'},
        'StandardOutPath': str(WEEKLY_DIR / 'schedule.log'),
        'StandardErrorPath': str(WEEKLY_DIR / 'schedule.err'),
    }
    domain = f'gui/{os.getuid()}'
    if plist.exists():
        if plistlib.loads(plist.read_bytes()).get('WorkingDirectory') != str(ROOT):
            raise SystemExit('Existing schedule belongs to another checkout')
        if subprocess.run(['launchctl', 'print', domain + '/' + LABEL], capture_output=True, check=False).returncode == 0:
            subprocess.run(['launchctl', 'bootout', domain, str(plist)], check=True)
    plist.write_bytes(plistlib.dumps(job))
    subprocess.run(['launchctl', 'bootstrap', domain, str(plist)], check=True)


if __name__ == '__main__':
    install()
