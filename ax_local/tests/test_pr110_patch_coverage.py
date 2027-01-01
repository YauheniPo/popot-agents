"""Coverage for PR-110 AX runtime patch branches."""

import io
import json
import runpy
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

from ax_local.api.ax_runner import AxAgentRunner, AxChat
from ax_local.cluster import deployment_cleanup, prometheus_history, worker_health
from ax_local.config import load_ax_config
from ax_local.worker import remote_client, start
from popot_agents.orchestrator.main import AgentRunError

IMAGE = "localhost:5001/popot-agent-ax@sha256:" + "a" * 64
POPEN_TARGET = "ax_local.api.ax_runner.subprocess.Popen"
FIXTURE_COMMAND = ("ssh", "fixture-task")
BLOCK = "01MA6TS5PJM7NBXXJTEDY7BEAP"
SECOND_BLOCK = "01MA6TXRWMEDA09GQW5K98YMFW"
PVC = {"name": "storage", "persistentVolumeClaim": {"claimName": "prometheus-resource-data"}}


def make_runner():
    return AxAgentRunner(image=IMAGE, model="test-model",
                         base_url="http://host.docker.internal:11434/v1",
                         context="kind-popot-ax", tool_mode=True)


class AxRunnerPatchCoverageTests(unittest.TestCase):
    def test_task_manifest_rejects_invalid_session_id(self):
        runner = make_runner()
        with self.assertRaisesRegex(ValueError, "invalid session ID"):
            runner.task_manifest("not-a-session")

    def test_stream_command_drains_stderr_after_closed_stdin(self):
        real_popen = subprocess.Popen
        program = "import sys; sys.stdin.close(); sys.stderr.write('stdin closed'); sys.exit(9)"

        def spawn(*args, **kwargs):
            return real_popen([sys.executable, "-c", program], **kwargs)

        runner = make_runner()
        with patch("ax_local.api.ax_runner.subprocess.Popen", side_effect=spawn):
            with self.assertRaisesRegex(AgentRunError, "stdin closed"):
                runner._stream_command(("ssh", "fixture-task"), 5, lambda message: None,
                                       "x" * 200000)

    def test_stream_command_ignores_malformed_or_unknown_lines(self):
        real_popen = subprocess.Popen
        lines = [remote_client.PROGRESS_PREFIX + "not-json",
                 remote_client.PROGRESS_PREFIX + "{}", "ignored"]
        events = []

        def spawn(*args, **kwargs):
            program = "import sys; print('\\n'.join(sys.argv[1:]))"
            return real_popen([sys.executable, "-c", program, *lines], **kwargs)

        with patch(POPEN_TARGET, side_effect=spawn):
            result = make_runner()._stream_command(FIXTURE_COMMAND, 5, events.append, "{}\n")
        self.assertEqual(result.stdout, "")
        self.assertEqual(events, [])

    def test_stream_command_forwards_recognized_progress_message(self):
        real_popen = subprocess.Popen
        line = remote_client.PROGRESS_PREFIX + '{"event": "tool_call"}'
        events = []

        def spawn(*args, **kwargs):
            return real_popen([sys.executable, "-c", "import sys; print(sys.argv[1])", line], **kwargs)

        with patch("ax_local.api.ax_runner.is_progress_message", return_value=True), \
             patch(POPEN_TARGET, side_effect=spawn):
            make_runner()._stream_command(FIXTURE_COMMAND, 5, events.append, "{}\n")
        self.assertEqual(events, [{"event": "tool_call"}])

    def test_close_stream_process_ignores_already_exited_process_group(self):
        process = MagicMock()
        process.poll.return_value = None
        with patch("ax_local.api.ax_runner.os.killpg", side_effect=ProcessLookupError):
            AxAgentRunner._close_stream_process(process)
        process.wait.assert_called_once_with(timeout=3)
        process.stdin.close.assert_called_once_with()
        process.stdout.close.assert_called_once_with()
        process.stderr.close.assert_called_once_with()

    def test_after_turn_records_unconfirmed_snapshot_when_task_crashes(self):
        runner = make_runner()
        chat = AxChat(runner, "popot-chat-0123456789abcdef", 30)
        with patch.object(runner, "_run", return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(runner, "task_status", return_value=("Crashed", None)), \
             patch("sys.stderr", new_callable=io.StringIO):
            chat.after_turn()
        self.assertEqual(chat.status, "snapshot_unconfirmed")
        self.assertTrue(chat._suspend_pending)
        self.assertIs(runner._pending_suspensions[chat.container_name], chat)


class DeploymentCleanupPatchCoverageTests(unittest.TestCase):
    def test_main_uses_ax04_kubeconfig_and_worker_namespace(self):
        config = {"context": "kind-popot-ax04", "worker_namespace": "ate-workers"}
        root = Path(deployment_cleanup.__file__).resolve().parents[2]
        with patch.object(Path, "read_text", return_value=json.dumps(config)), \
             patch.object(deployment_cleanup, "cleanup_cluster") as cleanup, \
             patch.object(deployment_cleanup, "cleanup_docker") as docker:
            deployment_cleanup.main()
        cleanup.assert_called_once_with(root / "ax_local/.local/ax04/kubeconfig",
                                        "kind-popot-ax04",
                                        ["ate-system", "ax-system", "ate-workers"])
        docker.assert_called_once_with(root)


class PrometheusHistoryPatchCoverageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.cluster = MagicMock()
        self.cluster.get.return_value = {
            "spec": {"template": {"spec": {"volumes": [PVC]}}}}

    def write_verification_archive(self, entries, data):
        path = self.directory / (BLOCK + ".tar")
        with tarfile.open(path, "w") as archive:
            for name, payload, is_dir in entries:
                info = tarfile.TarInfo(name)
                if is_dir:
                    info.type = tarfile.DIRTYPE
                    archive.addfile(info)
                else:
                    info.size = len(payload)
                    archive.addfile(info, io.BytesIO(payload))
        data = {**data, "size": sum(len(payload) for _, payload, is_dir in entries if not is_dir)}
        return path, data

    def verification_entries(self, meta_end=2000):
        meta = json.dumps({"ulid": BLOCK, "minTime": 1000, "maxTime": meta_end}).encode()
        return [
            (BLOCK, b"", True),
            (BLOCK + "/chunks", b"", True),
            (BLOCK + "/meta.json", meta, False),
            (BLOCK + "/index", b"index", False),
            (BLOCK + "/chunks/000001", b"chunk", False),
        ]

    def block_tar(self, block, end):
        meta = json.dumps({"ulid": block, "minTime": 1000, "maxTime": end}).encode()
        files = {"meta.json": meta, "index": b"index", "chunks/000001": b"chunk"}
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name, payload in files.items():
                info = tarfile.TarInfo(f"{block}/{name}")
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
        return buffer.getvalue(), len(meta) + len(b"index") + len(b"chunk")

    def listing(self, block, end, size):
        return f"BLOCK ULID MIN TIME MAX TIME SIZE\n{block} 1000 {end} 1s 2 1 1 {size}\n"

    def test_verify_rejects_unexpected_incomplete_and_mismatched_blocks(self):
        data = {"start": 1000, "end": 2000}
        path, valid = self.write_verification_archive(self.verification_entries(), data)
        prometheus_history._verify(path, BLOCK, valid)

        unexpected = [*self.verification_entries(), (BLOCK + "/extra", b"extra", False)]
        path, bad = self.write_verification_archive(unexpected, data)
        with self.assertRaisesRegex(ValueError, "Unexpected file"):
            prometheus_history._verify(path, BLOCK, bad)

        incomplete = [entry for entry in self.verification_entries()
                      if not entry[0].startswith(BLOCK + "/chunks/")]
        path, partial = self.write_verification_archive(incomplete, data)
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            prometheus_history._verify(path, BLOCK, partial)

        path, mismatched = self.write_verification_archive(
            self.verification_entries(meta_end=1500), {"start": 1000, "end": 2000})
        with self.assertRaisesRegex(ValueError, "Mismatched"):
            prometheus_history._verify(path, BLOCK, mismatched)

    def test_backup_rejects_invalid_block_identifier(self):
        self.cluster.run.return_value = (
            "BLOCK ULID MIN TIME MAX TIME SIZE\ninvalid-block 1000 2000 1s 2 1 1 10\n")
        with self.assertRaisesRegex(ValueError, "Unexpected Prometheus block identifier"):
            prometheus_history.backup(self.cluster, self.directory)

    def test_backup_returns_zero_when_listing_has_no_blocks(self):
        self.cluster.run.return_value = "BLOCK ULID MIN TIME MAX TIME SIZE\n"
        self.assertEqual(prometheus_history.backup(self.cluster, self.directory), 0)

    def test_backup_refuses_older_snapshot(self):
        raw, size = self.block_tar(BLOCK, 3000)
        self.cluster.run.return_value = self.listing(BLOCK, 3000, size)
        with patch.object(subprocess, "run", side_effect=lambda command, stdout, **kwargs: stdout.write(raw)):
            self.assertEqual(prometheus_history.backup(self.cluster, self.directory), 1)

        raw, size = self.block_tar(SECOND_BLOCK, 1500)
        self.cluster.run.return_value = self.listing(SECOND_BLOCK, 1500, size)
        with patch.object(subprocess, "run", side_effect=lambda command, stdout, **kwargs: stdout.write(raw)):
            with self.assertRaisesRegex(RuntimeError, "older snapshot"):
                prometheus_history.backup(self.cluster, self.directory)

    def test_backup_ignores_non_block_manifest_entries_when_pruning(self):
        raw, size = self.block_tar(BLOCK, 2000)
        self.cluster.run.return_value = self.listing(BLOCK, 2000, size)
        with patch.object(subprocess, "run", side_effect=lambda command, stdout, **kwargs: stdout.write(raw)):
            self.assertEqual(prometheus_history.backup(self.cluster, self.directory), 1)
        manifest = self.directory / "blocks.json"
        saved = json.loads(manifest.read_text())
        saved["not-a-block"] = {"start": 0, "end": 100, "size": 0, "bytes": 0, "sha256": "x"}
        manifest.write_text(json.dumps(saved))
        self.assertEqual(prometheus_history.backup(self.cluster, self.directory), 1)

    def test_cli_entrypoint_prints_archive_count(self):
        self.cluster.run.return_value = "BLOCK ULID MIN TIME MAX TIME SIZE\n"
        script = self.directory / "cluster" / "prometheus_history.py"
        with patch("ax_local.cluster.resource_monitoring.Cluster", return_value=self.cluster), \
             patch.object(Path, "resolve", return_value=script), \
             redirect_stdout(io.StringIO()) as output:
            runpy.run_path(prometheus_history.__file__, run_name="__main__")
        self.assertIn("Archived 0 Prometheus blocks", output.getvalue())
        self.assertTrue((self.directory / ".local/prometheus-history/lock").is_file())


class ResourceMonitoringPatchCoverageTests(unittest.TestCase):
    def test_migrate_prometheus_storage_reports_restored_history(self):
        from ax_local.cluster import resource_monitoring

        cluster = MagicMock(command=["kubectl"])
        prom = {"metadata": {"creationTimestamp": "2026-12-19T10:00:00Z"},
                "spec": {"template": {"spec": {
                    "securityContext": {},
                    "volumes": [{"name": "storage", "emptyDir": {}}],
                    "containers": [{"image": "prometheus"}]}}}}
        source = MagicMock()
        source.poll.return_value = 0
        source.returncode = 0
        source.communicate.return_value = (b"", b"")
        with patch.object(resource_monitoring.prometheus_history, "restore", return_value=3), \
             patch("ax_local.cluster.resource_monitoring.subprocess.Popen", return_value=source), \
             patch("ax_local.cluster.resource_monitoring.subprocess.run"), \
             redirect_stdout(io.StringIO()) as output:
            resource_monitoring.migrate_prometheus_storage(cluster, prom)
        self.assertEqual(source.communicate.call_count, 2)
        self.assertIn("Restored 3 archived Prometheus blocks", output.getvalue())


class WorkerHealthPatchCoverageTests(unittest.TestCase):
    def test_script_entrypoint_checks_upstream_worker_pool(self):
        pool = MagicMock()
        pool.inspect.return_value = {"ready": 1, "desired": 1}
        with patch("ax_local.api.worker_pool.KubernetesWorkerPool", return_value=pool) as factory:
            runpy.run_path(worker_health.__file__, run_name="__main__")
        factory.assert_called_once()
        args = factory.call_args.args
        self.assertEqual(args[:3], (worker_health.AX_CONFIG["context"],
                                    worker_health.AX_CONFIG["worker_namespace"],
                                    worker_health.AX_CONFIG["worker_pool_name"]))
        self.assertEqual(args[3].name, "kubeconfig")
        self.assertEqual(args[3].parent.name, "ax04")
        self.assertEqual(factory.call_args.kwargs["cli"], str(args[3].parent / "bin/kubectl-ate"))
        pool.inspect.assert_called_once()


class ConfigAndWorkerScriptPatchCoverageTests(unittest.TestCase):
    def test_non_object_task_resources_are_rejected(self):
        settings = load_ax_config()
        settings["task_resources"] = None
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(settings))
            with self.assertRaisesRegex(ValueError, "task resources"):
                load_ax_config(path)

    def test_remote_client_script_entrypoint_reads_stdin(self):
        class Stdin:
            buffer = io.BytesIO(b'{"status": "ping"}\n')

        connection = MagicMock()
        reader = MagicMock()
        reader.readline.return_value = b'{"status": "ok"}\n'
        connection.makefile.return_value.__enter__.return_value = reader
        with patch("sys.stdin", Stdin()), \
             patch("socket.socket") as socket_class, \
             redirect_stdout(io.StringIO()) as output:
            socket_class.return_value.__enter__.return_value = connection
            runpy.run_path(remote_client.__file__, run_name="__main__")
        self.assertIn(remote_client.RESPONSE_PREFIX, output.getvalue())
        self.assertIn('"status": "ok"', output.getvalue())

    def test_start_script_entrypoint_reads_launch_json(self):
        payload = {"command": ["python"], "env": {"AX_PROXY_TOKEN": "fixture"}}
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("builtins.open", mock_open()) as opened, \
             patch("subprocess.Popen") as popen:
            runpy.run_path(start.__file__, run_name="__main__")
        opened.assert_called_once_with("/run/popot/worker.log", "wb")
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0], ["python"])
        self.assertEqual(popen.call_args.kwargs["cwd"], "/app")


if __name__ == "__main__":
    unittest.main()
