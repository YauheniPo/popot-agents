"""The AX one-command launcher selects setup or refresh safely."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SOURCE = Path(__file__).parents[1] / "up.sh"


class ComposeProvisioningTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('docker'), 'Docker Compose CLI is required')
    def test_gateway_health_and_successful_provision_are_required_before_api(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / 'project'
            ax = project / 'ax_local'
            ax.mkdir(parents=True)
            for name in ('compose.yaml', 'compose.omniroute.yaml'):
                shutil.copyfile(SOURCE.parent / name, ax / name)
            env_file = project / '.env'
            env_file.write_text('POPOT_DB_PASSWORD=compose-test\n')
            result = subprocess.run([
                'bash', str(SOURCE.parent.parent / 'compose.sh'), '--env-file', str(env_file),
                '-f', str(ax / 'compose.yaml'),
                '-f', str(ax / 'compose.omniroute.yaml'),
                '--profile', 'omniroute', 'config', '--format', 'json'],
                cwd=temporary,
                env={key: value for key, value in os.environ.items()
                     if not key.startswith('COMPOSE_')} | {'POPOT_OMNIROUTE_CONFIG_SHA256': 'fixture-config-hash',
                                                          'POPOT_OMNIROUTE_ROUTE_SHA256': 'fixture-route-hash'},
                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        services = json.loads(result.stdout)['services']
        gate = services['api']['depends_on']['omniroute-init']
        self.assertEqual(gate, {'condition': 'service_completed_successfully', 'required': True})
        self.assertEqual(services['omniroute-init']['depends_on']['omniroute']['condition'],
                         'service_healthy')
        self.assertTrue(all(mount['read_only'] for mount in services['omniroute-init']['volumes']))
        self.assertNotIn('env_file', services['omniroute-init'])
        self.assertEqual(services['omniroute']['depends_on']['omniroute-tls-init']['condition'],
                         'service_completed_successfully')
        self.assertEqual(services['omniroute-init']['environment']['OMNIROUTE_URL'], 'https://omniroute:20128')
        self.assertEqual(services['omniroute']['labels']['popot.route.sha256'], 'fixture-route-hash')
        bootstrap = services['omniroute-init']
        self.assertEqual(bootstrap['environment']['POPOT_OMNIROUTE_CONFIG_SHA256'], 'fixture-config-hash')
        self.assertIn('--evals-config', bootstrap['command'])
        evals_path = bootstrap['command'][bootstrap['command'].index('--evals-config') + 1]
        self.assertTrue(any(m['target'] == evals_path and m['read_only'] for m in bootstrap['volumes']))
        self.assertEqual(services['omniroute']['environment']['OMNIROUTE_TLS_KEY'], '/run/popot-tls/key.pem')
        self.assertNotIn('CALL_LOG_PIPELINE_MAX_SIZE_KB', services['omniroute']['environment'])
        logging = next(m for m in services['omniroute']['volumes']
                       if m['target'] == '/app/popot-omniroute-settings.json')
        self.assertTrue(logging['read_only'])
        patch = next(m for m in services['omniroute']['volumes']
                     if m['target'] == '/app/popot-conversation-fallback.mjs')
        self.assertTrue(patch['read_only'])
        for name in ('api', 'omniroute-init'):
            trust = next(mount for mount in services[name]['volumes'] if mount['target'] == '/run/popot-tls')
            self.assertTrue(trust['read_only'])
            self.assertEqual(trust['volume']['subpath'], 'trust')
            self.assertEqual(services[name]['environment']['SSL_CERT_FILE'], '/run/popot-tls/ca-bundle.pem')
        self.assertEqual(services['omniroute']['ports'][0]['host_ip'], '127.0.0.1')


class UpScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.ax = self.root / "ax_local"
        self.ax.mkdir()
        (self.ax / "preflight.py").write_text(
            'import os, sys\nassert sys.argv[1:] == ["--startup"]\n'
            'sys.exit(int(os.environ.get("PREFLIGHT_FAIL", "0")))\n')
        memory = self.root / 'memory'
        memory.mkdir()
        (memory / 'up.sh').write_text(
            '#!/usr/bin/env bash\nprintf "memory-up\\n" >> "$CALLS"\n')
        evals = self.root / 'evals'
        evals.mkdir()
        (evals / 'config.json').write_text('{"x-evals":{"variants":[{"model":"provider/first"}]}}')
        (evals / 'up.sh').write_text(
            '#!/usr/bin/env bash\nprintf "phoenix-up\\n" >> "$CALLS"\n'
            'exit "${PHOENIX_FAIL:-0}"\n')
        shutil.copyfile(SOURCE, self.ax / "up.sh")
        shutil.copyfile(SOURCE.parent / 'compose.sh', self.ax / 'compose.sh')
        shutil.copyfile(SOURCE.parent / 'omniroute.py', self.ax / 'omniroute.py')
        shutil.copyfile(SOURCE.parent / 'omniroute_run_cooldown.mjs', self.ax / 'omniroute_run_cooldown.mjs')
        config = self.root / 'config'
        config.mkdir()
        (config / 'agents.json').write_text('{}')
        (config / 'roles').mkdir()
        (config / 'roles/analyst.json').write_text(json.dumps({'agent': 'omniroute_free'}))
        (config / 'omniroute').mkdir()
        for name in ('settings.json', 'combos.json'):
            (config / 'omniroute' / name).write_text('{}')
        cluster = self.ax / "cluster"
        cluster.mkdir()
        shutil.copyfile(SOURCE.parent / 'cluster/build_versions.py', cluster / 'build_versions.py')
        shutil.copyfile(SOURCE.parent.parent / 'pyproject.toml', self.root / 'pyproject.toml')
        shutil.copyfile(SOURCE.parent.parent / 'compose.sh', self.root / 'compose.sh')
        shutil.copyfile(SOURCE.parent / "cluster" / "router_timeout.py",
                        cluster / "router_timeout.py")
        (cluster / "worker_health.py").write_text(
            "import os\nfrom pathlib import Path\n"
            "with Path(os.environ['CALLS']).open('a') as f: f.write('worker-health\\n')\n"
            "raise SystemExit(int(os.environ.get('HEALTH_FAIL', '0')))\n")
        (cluster / 'deployment_cleanup.py').write_text(
            "import os\nfrom pathlib import Path\n"
            "with Path(os.environ['CALLS']).open('a') as f: f.write('deployment-cleanup\\n')\n"
            "raise SystemExit(int(os.environ.get('DEPLOYMENT_CLEANUP_FAIL', '0')))\n")
        (cluster / 'resource_monitoring.py').write_text(
            "import os, sys\nfrom pathlib import Path\n"
            "assert sys.argv[1:] == ['install']\n"
            "with Path(os.environ['CALLS']).open('a') as f: f.write('resource-monitoring\\n')\n"
            "raise SystemExit(int(os.environ.get('MONITORING_FAIL', '0')))\n")
        (self.root / "ax_local/config.json").write_text(
            json.dumps({"context": "kind-popot-ax", "route_timeout_seconds": 330}), encoding="utf-8")
        (self.root / ".env").write_text("POPOT_DB_PASSWORD=test\n", encoding="utf-8")
        self.calls = self.root / "calls"
        (self.ax / "bootstrap.sh").write_text(
            'echo bootstrap.sh >> "$CALLS"\nmkdir -p "$(dirname "$0")/.local/ax04"\n'
            'echo ready > "$(dirname "$0")/.local/ax04/kubeconfig-container"\n')
        shutil.copyfile(SOURCE.parent / "rebuild-worker.sh", self.ax / "rebuild-worker.sh")
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        (fake_bin / 'python3').symlink_to(sys.executable)
        docker = fake_bin / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            "if [[ \" $* \" == *' config --format json api '* ]]; then\n"
            "  printf '{\"services\":{\"api\":{\"environment\":%s}}}\\n' \"$TEST_API_ENV\"\n"
            "  exit 0\n"
            "fi\n"
            "printf 'docker %s\\n' \"$*\" >> \"$CALLS\"\n"
            "if [[ $1 == build && -n ${BUILD_ERROR:-} ]]; then\n"
            "  if [[ ${FAIL_ONCE:-} != 1 || $(grep -c '^docker build ' \"$CALLS\") == 1 ]]; then\n"
            "    echo \"$BUILD_ERROR\" >&2; exit 17\n"
            "  fi\n"
            "fi\n"
            "if [[ -n ${OMNIROUTE_HASH_FILE:-} ]]; then printf '%s' \"${POPOT_OMNIROUTE_CONFIG_SHA256:-}\" > \"$OMNIROUTE_HASH_FILE\"; fi\n"
            "if [[ $1 == inspect ]]; then\n"
            "  if [[ ${DOCKER_STOPPED:-} == kind-registry && $4 == kind-registry ]]; then\n"
            "    printf 'false\\n'\n"
            "  else\n"
            "    printf 'true\\n'\n"
            "  fi\n"
            "fi\n",
            encoding="utf-8",
        )
        with docker.open("a") as script:
            script.write('if [[ $1 == image ]]; then echo "localhost:5001/popot-agent-ax@sha256:'
                         + 'a' * 64 + '"; fi\n')
        go = fake_bin / "go"
        go.write_text("#!/usr/bin/env bash\necho arm64\n")
        go.chmod(0o755)
        docker.chmod(0o755)
        kubectl = fake_bin / "kubectl"
        kubectl.write_text(
            "#!/usr/bin/env bash\n"
            "printf 'kubectl %s\\n' \"$*\" >> \"$CALLS\"\n"
            "if [[ \" $* \" == *' get deployment atenet-router -o json'* ]]; then\n"
            "  printf '%s\\n' '{\"spec\":{\"template\":{\"spec\":{\"containers\":[{\"name\":\"atenet-router\",\"args\":[\"router\"]}]}}}}'\n"
            "fi\n",
            encoding="utf-8",
        )
        kubectl.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}",
                    "CALLS": str(self.calls), "TEST_API_ENV": "{}"}

    def run_up(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(self.ax / "up.sh")], env=self.env,
                              text=True, capture_output=True, check=False)

    def test_preflight_failure_stops_before_starting_any_service(self):
        self.env['PREFLIGHT_FAIL'] = '7'
        self.assertEqual(self.run_up().returncode, 7)
        self.assertFalse(self.calls.exists() and self.calls.read_text())

    def prepare_local(self) -> None:
        local = self.ax / ".local/ax04"
        (local / "bin").mkdir(parents=True)
        (local / "src/ax/.git").mkdir(parents=True)
        (local / "src/substrate/.git").mkdir(parents=True)
        for name in ("kubeconfig", "kubeconfig-container", "worker-image"):
            (local / name).write_text("ready\n", encoding="utf-8")
        for name in ("ax", "kubectl-ate"):
            binary = local / "bin" / name
            binary.write_text("ready\n", encoding="utf-8")
            binary.chmod(0o755)

    def test_first_run_bootstraps_then_starts_compose(self) -> None:
        result = self.run_up()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text(encoding="utf-8").splitlines()
        self.assertEqual(calls[:2], ["phoenix-up", "bootstrap.sh"])
        self.assertLess(calls.index('memory-up'), calls.index('worker-health'))
        self.assertLess(calls.index('worker-health'), next(i for i, call in enumerate(calls) if call.startswith('docker build')))
        self.assertIn("compose --env-file", calls[-3])
        self.assertIn("up --build --force-recreate -d --wait --wait-timeout 300 api mcp-server", calls[-3])
        self.assertEqual(calls[-2:], ['resource-monitoring', 'deployment-cleanup'])
        self.assertTrue(any("--kubeconfig=" in call and "--context=kind-popot-ax" in call
                            for call in calls if call.startswith("kubectl ")))

    def test_standalone_memory_creates_socket_volume_before_compose(self):
        memory = self.root / 'memory'
        shutil.copyfile(SOURCE.parent.parent / 'memory/up.sh', memory / 'up.sh')
        (memory / 'setup.py').write_text('')
        (memory / 'index_code.py').write_text(
            "import os, sys\nassert sys.argv[1:] == ['--start']\n"
            "with open(os.environ['CALLS'], 'a') as log: log.write('code-index-start\\n')\n")
        result = subprocess.run(['bash', str(memory / 'up.sh')], env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertLess(calls.index('docker volume create popot-workflow-cards'),
                        next(i for i, call in enumerate(calls) if ' up --build ' in call))
        self.assertLess(next(i for i, call in enumerate(calls) if 'import_skills.py' in call),
                        calls.index('code-index-start'))

    def test_invalid_build_config_prevents_cluster_changes(self):
        (self.root / 'pyproject.toml').write_text('[tool.popot.build]\n')
        result = self.run_up()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.calls.exists())

    def test_failed_phoenix_provision_prevents_ax_start(self):
        self.env['PHOENIX_FAIL'] = '1'
        result = self.run_up()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines(), ['phoenix-up'])

    def test_operator_prepares_holmes_without_starting_an_investigation(self):
        (self.root / 'config/roles/project_operator.json').write_text(json.dumps({'agent':'omniroute_free'}))
        (self.ax / 'omniroute_tls.py').write_text(
            "import os,sys\nfrom pathlib import Path\nassert sys.argv[1:]==['export']\n"
            "with Path(os.environ['CALLS']).open('a') as f:f.write('tls-export\\n')\n")
        (self.ax / 'cluster/holmes.py').write_text(
            "import os,sys\nfrom pathlib import Path\nassert sys.argv[1:]==['--prepare']\n"
            "with Path(os.environ['CALLS']).open('a') as f:f.write('holmes-prepare\\n')\n")
        result=self.run_up()
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(self.calls.read_text().splitlines()[-2:],['tls-export','holmes-prepare'])

    def test_omniroute_roles_select_provisioning_dependency(self):
        result = self.run_up()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text()
        self.assertIn('compose.omniroute.yaml --profile omniroute', calls)

    def test_other_profiles_do_not_start_omniroute(self):
        (self.root / 'config/roles/analyst.json').write_text(
            json.dumps({'agent': 'openrouter'}))
        result = self.run_up()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('compose.omniroute.yaml', self.calls.read_text())

    def test_direct_roles_can_use_the_gateway_for_the_primary_or_improver_profile(self):
        for settings, enabled, gateway in [
            ({'AX_PRIMARY_PROFILE': 'omniroute_free'}, False, True),
            ({}, True, True),
            ({'HARNESS2_IMPROVER_PROFILE': 'sophea'}, True, False),
            ({'HARNESS2_IMPROVER_PROFILE': 'omniroute_free'}, False, False),
        ]:
            with self.subTest(settings=settings, enabled=enabled):
                (self.root / 'config/roles/analyst.json').write_text(
                    json.dumps({'agent': 'openrouter', 'harness2': {'enabled': enabled}}))
                self.calls.write_text('')
                result = subprocess.run(['bash', str(self.ax / 'compose.sh'), 'config'],
                    env={**self.env, 'TEST_API_ENV': json.dumps(settings)}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual('compose.omniroute.yaml' in self.calls.read_text(), gateway)

    def test_webhook_port_is_only_published_with_a_configured_secret(self):
        for value in ('', 'fixture'):
            self.calls.write_text('')
            settings = json.dumps({'AX_GITHUB_WEBHOOK_SECRET': value})
            result = subprocess.run(['bash', str(self.ax / 'compose.sh'), 'config'],
                                    env={**self.env, 'TEST_API_ENV': settings}, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual('compose.github.yaml' in self.calls.read_text(), bool(value))

    def test_compose_wrapper_selects_omniroute_provisioning(self):
        self.prepare_local()
        result = subprocess.run(['bash', str(self.ax / 'compose.sh'), 'config'],
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('compose.omniroute.yaml --profile omniroute config', self.calls.read_text())

    def test_bootstrap_inputs_change_the_service_identity(self):
        fingerprint = self.root / 'evals-hash'
        self.env['OMNIROUTE_HASH_FILE'] = str(fingerprint)
        command = ['bash', str(self.ax / 'compose.sh'), 'config']
        first = subprocess.run(command, env=self.env, text=True, capture_output=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        original = fingerprint.read_text()
        self.assertEqual(len(original), 64)
        for relative in ('config/agents.json', 'config/omniroute/settings.json', 'config/omniroute/combos.json',
                         'evals/config.json', 'ax_local/omniroute.py'):
            with self.subTest(path=relative):
                path = self.root / relative
                contents = path.read_text()
                path.write_text(contents + '\n')
                changed = subprocess.run(command, env=self.env, text=True, capture_output=True)
                self.assertEqual(changed.returncode, 0, changed.stderr)
                self.assertNotEqual(fingerprint.read_text(), original)
                path.write_text(contents)

    def test_failed_worker_recovery_prevents_api_start(self):
        self.env["HEALTH_FAIL"] = "1"
        result = self.run_up()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("compose", self.calls.read_text())

    def test_repeat_run_refreshes_worker_and_compose(self) -> None:
        self.prepare_local()
        result = self.run_up()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text(encoding="utf-8").splitlines()
        self.assertEqual(calls[-2:], ["resource-monitoring", "deployment-cleanup"])
        self.assertNotIn("bootstrap.sh", calls)

    def test_repeat_run_starts_stopped_local_registry(self) -> None:
        self.prepare_local()
        self.env["DOCKER_STOPPED"] = "kind-registry"
        result = self.run_up()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text(encoding="utf-8").splitlines()
        self.assertIn("docker start kind-registry", calls)
        self.assertEqual(calls[-2:], ["resource-monitoring", "deployment-cleanup"])

    def test_worker_build_retries_only_registry_dns_failures(self):
        self.prepare_local()
        sleep = self.root / 'bin' / 'sleep'
        sleep.write_text('#!/usr/bin/env bash\necho "wait $1" >> "$CALLS"\n')
        sleep.chmod(0o755)
        dns_error = ('ERROR: failed to solve: failed to resolve source metadata for '
                     'docker.io/library/golang:1.27.3-bookworm: dial tcp: '
                     'lookup registry-1.docker.io: no such host')
        for error, once, attempts, code in (
            (dns_error, '1', 2, 0),
            (dns_error.replace('no such host', 'i/o timeout'), '1', 2, 0),
            (dns_error, '0', 3, 17),
            ('failed to resolve source metadata for docker.io/library/golang: unauthorized', '0', 1, 17),
            ('RUN npm ci: lookup registry.npmjs.org: no such host', '0', 1, 17),
        ):
            with self.subTest(error=error, once=once):
                self.calls.write_text('')
                self.env.update(BUILD_ERROR=error, FAIL_ONCE=once)
                result = self.run_up()
                calls = self.calls.read_text().splitlines()
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(error, result.stderr)
                self.assertEqual(sum(c.startswith('docker build ') for c in calls), attempts)
                self.assertEqual([c for c in calls if c.startswith('wait ')], ['wait 5', 'wait 10'][:attempts - 1])
                self.assertEqual(calls.count('memory-up'), 1)
                self.assertEqual(sum(c.startswith('docker push ') for c in calls), int(code == 0))
                self.assertEqual(calls.count('resource-monitoring'), int(code == 0))

    def test_rebuild_checks_workers_before_starting_api(self):
        self.prepare_local()
        result = self.run_up()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertIn("worker-health", calls)
        self.assertLess(calls.index('worker-health'), next(i for i, call in enumerate(calls) if call.startswith('docker build')))
        self.assertIn("up --build --force-recreate -d --wait --wait-timeout 300 api mcp-server", calls[-3])
        self.assertIn('compose.omniroute.yaml --profile omniroute', calls[-3])
        self.assertEqual(calls.count('resource-monitoring'), 1)
        self.assertEqual(calls[-2:], ['resource-monitoring', 'deployment-cleanup'])
        self.calls.write_text('')
        self.env["MONITORING_FAIL"] = "1"
        result = subprocess.run(["bash", str(self.ax / "rebuild-worker.sh")], env=self.env,
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines()[-1], 'resource-monitoring')
        self.env.pop("MONITORING_FAIL")
        self.calls.write_text("")
        self.env["HEALTH_FAIL"] = "1"
        result = subprocess.run(["bash", str(self.ax / "rebuild-worker.sh")], env=self.env,
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines()[-1], "worker-health")

    def test_cleanup_failure_is_visible_as_failed_up(self):
        self.prepare_local()
        self.env['DEPLOYMENT_CLEANUP_FAIL'] = '1'
        self.assertNotEqual(self.run_up().returncode, 0)

    def test_monitoring_failure_is_visible_as_failed_up(self):
        self.prepare_local()
        self.env['MONITORING_FAIL'] = '1'
        self.assertNotEqual(self.run_up().returncode, 0)


if __name__ == "__main__":
    unittest.main()
