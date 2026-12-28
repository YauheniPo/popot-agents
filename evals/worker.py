"""Run SDK work in the existing Phoenix image, keeping credentials out of argv."""
import os
from pathlib import Path
import subprocess


def launch(module, output, arguments, *, inputs=None, api_key_env='PHOENIX_API_KEY'):
    root = Path(__file__).resolve().parents[1]
    command = ['bash', str(root / 'compose.sh'), '--env-file', str(root / '.env'),
               '-f', str(root / 'evals/compose.yaml'), 'run', '--rm', '--no-deps', '-T']
    if api_key_env in os.environ:
        command += ['-e', api_key_env]
    for source, target in (inputs or {}).items():
        command += ['--volume', f'{source.resolve(strict=True)}:{target}:ro']
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    command += ['--volume', f'{output.resolve()}:/eval-run', 'phoenix-import', '-u', '-m', module,
                '--output', '/eval-run', '--api-key-env', api_key_env, '--endpoint', 'http://phoenix:6006']
    subprocess.run(command + arguments, cwd=root, check=True)
