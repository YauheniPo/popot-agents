"""The same checked-in pins must work in Docker's sh and local Python tooling."""

import subprocess
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
PINS = ('[project]\nname = "fixture"\n\n[tool.popot.build]\n'
        'AX_VERSION = "v0.4.0"\nAX_COMMIT = "' + 'a' * 40 + '"\n'
        'SUBSTRATE_COMMIT = "' + 'b' * 40 + '"\nSUBSTRATE_VERSION = "v1.1.0"\n')
SERVICE_PINS = {
    'AX_INSTALLER_COMMIT': 'e' * 40,
    'AX_SERVER_IMAGE': 'ghcr.io/google/ax/ax-server@sha256:' + 'c' * 64,
    'AX_RUNNER_VOLUME_IMAGE': 'ghcr.io/google/ax/ax-runner-volume@sha256:' + 'd' * 64,
    'OMNIROUTE_VERSION': '9.8.7', 'COGNEE_VERSION': 'main-ccccccc',
    'COGNEE_COMMIT': 'c' * 40, 'COGNEE_SOURCE_SHA256': 'd' * 64,
    'HOLMES_VERSION': '0.99.0', 'POSTGRES_VERSION': '18',
    'GRAFANA_VERSION': '12.4.11', 'KUBE_STATE_METRICS_VERSION': 'v2.19.1',
    'NGINX_VERSION': '1.29-alpine', 'KUBECTL_VERSION': 'v1.36.0',
    'PYTHON_IMAGE': 'python:3.13-slim',
    'GO_IMAGE': 'golang:1.28.0-bookworm',
    'NODE_IMAGE': 'node:24-alpine@sha256:' + 'e' * 64,
    'WORKER_NODE_IMAGE': 'node:24-bookworm-slim@sha256:' + 'f' * 64,
    'PHOENIX_IMAGE': 'arizephoenix/phoenix:version-99.0.0@sha256:' + 'a' * 64,
    'SONARQUBE_MCP_IMAGE': 'sonarsource/sonarqube-mcp:1.0.0@sha256:' + 'b' * 64,
}
PINS += ''.join(f'{key} = "{value}"\n' for key, value in SERVICE_PINS.items())


class BuildVersionTests(unittest.TestCase):
    def test_service_versions_are_loaded_and_validated(self):
        from ax_local.cluster.build_versions import load_build_versions
        versions = load_build_versions()
        self.assertLessEqual(SERVICE_PINS.keys(), versions.keys())

    def test_compose_receives_changed_pins_and_preserves_arguments_and_exit_code(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cluster = root / 'ax_local/cluster'
            cluster.mkdir(parents=True)
            shutil.copyfile(ROOT / 'ax_local/cluster/build_versions.py', cluster / 'build_versions.py')
            shutil.copyfile(ROOT / 'compose.sh', root / 'compose.sh')
            (root / 'pyproject.toml').write_text(PINS)
            binary = root / 'bin'
            binary.mkdir()
            (binary / 'python3').symlink_to(sys.executable)
            docker = binary / 'docker'
            docker.write_text(f'#!{sys.executable}\nimport json,os,sys\n'
                              f'print(json.dumps({{"args":sys.argv[1:],"pins":{{k:os.environ.get(k) for k in {list(SERVICE_PINS)!r}}}}}))\n'
                              'raise SystemExit(int(os.environ.get("FAKE_DOCKER_EXIT", "0")))\n')
            docker.chmod(0o700)
            env = {**os.environ, 'PATH': str(binary) + os.pathsep + os.defpath,
                   'OMNIROUTE_VERSION': 'stale', 'FAKE_DOCKER_EXIT': '17'}
            result = subprocess.run(['bash', str(root / 'compose.sh'), '-f', 'path with spaces.yaml', 'config'],
                                    env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 17, result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual(output['args'], ['compose', '-f', 'path with spaces.yaml', 'config'])
            self.assertEqual(output['pins'], SERVICE_PINS)
            (root / 'pyproject.toml').write_text(PINS.replace('9.8.7', '$(false)'))
            invalid = subprocess.run(['bash', str(root / 'compose.sh'), 'config'],
                                     env=env, text=True, capture_output=True)
            self.assertNotEqual(invalid.returncode, 0)
            self.assertEqual(invalid.stdout, '')

    def test_bootstrap_checks_the_installer_before_starting_the_cluster(self):
        from ax_local.cluster.build_versions import BUILD_VERSIONS as versions

        with tempfile.TemporaryDirectory() as directory:
            ax = Path(directory) / 'ax_local'
            local = ax / '.local/ax04'
            binary = local / 'bin'
            binary.mkdir(parents=True)
            (ax / 'cluster').mkdir()
            for name in ('bootstrap.sh', 'config.json', 'cluster/build_versions.py'):
                shutil.copyfile(ROOT / 'ax_local' / name, ax / name)
            shutil.copyfile(ROOT / 'pyproject.toml', ax.parent / 'pyproject.toml')
            (ax / 'container_kubeconfig.py').write_text('')
            for name in ('ax', 'substrate', 'installer'):
                (local / 'src' / name / '.git').mkdir(parents=True)
            pin = local / 'src/installer/internal/install/substrate/manifests/version.txt'
            pin.parent.mkdir(parents=True)
            for name in ('git', 'go', 'kubectl', 'docker', 'ax-installer', 'ax'):
                command = binary / name
                command.write_text("""#!/bin/sh
case "$(basename "$0") $*" in
  git*installer*) echo "$AX_INSTALLER_COMMIT";;
  git*substrate*) echo "$SUBSTRATE_COMMIT";;
  git*) echo "$AX_COMMIT";;
  "docker port "*) echo 127.0.0.1:5001;;
  ax-installer*) echo "$KUBECONFIG $* $AX_SERVER_IMAGE $AX_RUNNER_VOLUME_IMAGE";;
esac
""")
                command.chmod(0o700)
            env = {**os.environ, **versions, 'PATH': str(binary) + os.pathsep + os.environ['PATH']}

            def bootstrap(version):
                pin.write_text(version)
                return subprocess.run(['bash', str(ax / 'bootstrap.sh')], env=env,
                                      capture_output=True, text=True, timeout=15)

            rejected = bootstrap('v1.0.0')
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn('embedded Substrate version', rejected.stderr)
            self.assertNotIn('local start', rejected.stdout)
            result = bootstrap(versions['SUBSTRATE_VERSION'])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), f"{local}/kubeconfig local start --name popot-ax04 "
                             f"--workers 1 {versions['AX_SERVER_IMAGE']} {versions['AX_RUNNER_VOLUME_IMAGE']}")

    def test_shell_and_python_read_the_same_shared_versions(self):
        from ax_local.cluster.build_versions import DEFAULT_PATH, load_build_versions
        self.assertEqual(DEFAULT_PATH, ROOT / 'pyproject.toml')
        versions = load_build_versions()
        exported = subprocess.run([sys.executable, str(ROOT / 'ax_local/cluster/build_versions.py')],
                                  check=True, capture_output=True, text=True)
        result = subprocess.run(['sh', '-c', 'eval "$1"; printf "%s\\n" "$AX_VERSION" "$AX_COMMIT" "$SUBSTRATE_COMMIT" "$SUBSTRATE_VERSION"',
                                 'version-check', exported.stdout],
                                check=True, capture_output=True, text=True)
        self.assertEqual(result.stdout.splitlines(),
                         [versions[key] for key in ('AX_VERSION', 'AX_COMMIT', 'SUBSTRATE_COMMIT', 'SUBSTRATE_VERSION')])

    def test_python_consumers_follow_changed_shared_commits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / 'ax_local/cluster'
            scripts.mkdir(parents=True)
            (scripts.parent / '__init__.py').touch()
            (scripts / '__init__.py').touch()
            source = ROOT / 'ax_local/cluster'
            for name in ('build_versions.py', 'holmes.py'):
                shutil.copyfile(source / name, scripts / name)
            (root / 'pyproject.toml').write_text(PINS)
            (root / 'config').mkdir()
            shutil.copyfile(ROOT / 'config/holmes.json', root / 'config/holmes.json')
            code = (f'import sys; sys.path.append({str(ROOT)!r}); '
                    'from ax_local.cluster import build_versions, holmes; '
                    'assert build_versions.BUILD_VERSIONS["AX_COMMIT"] == "a" * 40; '
                    'assert build_versions.BUILD_VERSIONS["SUBSTRATE_COMMIT"] == "b" * 40; '
                    'assert holmes.IMAGE == "robustadev/holmes:0.99.0"; '
                    'assert holmes.investigation_job("Check AX", "test-model")["spec"]'
                    '["template"]["spec"]["containers"][0]["image"] == holmes.IMAGE')
            result = subprocess.run([sys.executable, '-c', code], cwd=root,
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_incomplete_duplicate_and_invalid_pins_are_rejected(self):
        from ax_local.cluster.build_versions import load_build_versions
        variants = [PINS.replace('AX_VERSION = "v0.4.0"\n', ''),
                    PINS + '\nAX_VERSION = "v0.5.0"\n',
                    PINS.replace('v0.4.0', '$(false)'),
                    PINS.replace('a' * 40, 'short'),
                    PINS.replace('"v0.4.0"', '123'),
                    PINS.replace('OMNIROUTE_VERSION = "9.8.7"\n', ''),
                    PINS.replace('python:3.13-slim', 'python:$(false)'),
                    PINS.replace('d' * 64, 'invalid-checksum'),
                    PINS.replace('main-ccccccc', 'main-aaaaaaa'),
                    PINS + 'UNKNOWN = "v1.1.0"\n',
                    '[project]\nname = "fixture"\n']
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'pyproject.toml'
            for text in variants:
                with self.subTest(text=text):
                    path.write_text(text)
                    with self.assertRaises(ValueError):
                        load_build_versions(path)

    def test_toml_comments_and_unrelated_sections_are_supported(self):
        from ax_local.cluster.build_versions import load_build_versions
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'pyproject.toml'
            path.write_text(PINS.replace('"v0.4.0"', "'v0.4.0' # release")
                            + '\n[tool.other]\nAX_VERSION = "ignored"\n')
            self.assertEqual(load_build_versions(path), {
                'AX_VERSION': 'v0.4.0', 'AX_COMMIT': 'a' * 40,
                'SUBSTRATE_COMMIT': 'b' * 40, 'SUBSTRATE_VERSION': 'v1.1.0', **SERVICE_PINS})


if __name__ == '__main__':
    unittest.main()
