"""Private AX outbox for post-verification Harness² reflection."""

from datetime import datetime, timezone
import json
import logging
import os
import re
import tempfile
import threading
import time

from popot_agents.progress import redact_text
from popot_agents.prompts import render_prompt
from popot_agents.worker.harness2 import PlanningClient, lesson_dataset


log = logging.getLogger(__name__)


class ReflectionQueue:
    """One bounded consumer per API. Only sanitized trial facts survive a restart."""

    def __init__(self, directory, runner, memory):
        self.directory = directory
        self.runner = runner
        self.memory = memory
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name='harness2-reflection')

    def start(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)

    def submit(self, candidate, role, project):
        if (not project or not isinstance(candidate, dict) or candidate.get('project') != project
                or not role.get('harness2', {}).get('enabled') or role.get('_ax_harness2_probe')
                or candidate.get('role') != role.get('_ax_role')
                or 'remember' not in role.get('mcpServers', {}).get('cognee', {}).get('tools', [])):
            return
        for key, pattern in [('cycle', '[a-f0-9]{32}'), ('fingerprint', '[a-f0-9]{64}'),
                             ('revision', '[a-f0-9]{40}'), ('outputSha256', '[a-f0-9]{64}')]:
            if not isinstance(candidate.get(key), str) or not re.fullmatch(pattern, candidate[key]):
                return
        guidance = candidate.get('guidance')
        if (not isinstance(guidance, str) or not 0 < len(guidance) <= 1500 or '[REDACTED]' in guidance
                or redact_text(guidance) != guidance):
            return
        job = {key: candidate[key] for key in ('cycle', 'role', 'fingerprint', 'guidance', 'revision', 'outputSha256')}
        job.update(dataset=lesson_dataset(project), model=self.runner.model,
                   improver=self.runner.harness2_environment['HARNESS2_IMPROVER_MODEL'])
        self._write(self.directory / (job['cycle'] + '.json'), job)
        self.wake.set()

    def _write(self, path, job):
        with tempfile.NamedTemporaryFile(dir=self.directory, mode='w', delete=False) as file:
            json.dump(job, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(file.name, path)

    def _run(self):
        while not self.stop.is_set():
            self.wake.clear()
            for path in self.directory.iterdir():
                if self.stop.is_set():
                    return
                try:
                    if time.time() - path.stat().st_mtime >= 86400:
                        path.unlink()
                    elif path.suffix == '.json':
                        self._process(path)
                except Exception as exc:
                    log.warning('harness2_reflection_failed error_type=%s', type(exc).__name__)
            self.wake.wait(timeout=60)

    def _process(self, path):
        job = json.loads(path.read_text())
        if job.get('attempts', 0) >= 2:
            path.unlink()
            return
        job['attempts'] = job.get('attempts', 0) + 1
        self._write(path, job)
        record = self._reflect(job)
        if not record:
            path.unlink()
            return
        # A lost Cognee acknowledgement does not authorize replaying an uncertain write.
        sending = path.with_suffix('.sending')
        path.replace(sending)
        response = self.memory.remember(json.dumps(record, ensure_ascii=False), job['dataset'])
        if isinstance(response, dict) and response.get('status') in ('failed', 'errored'):
            raise RuntimeError('Cognee rejected reflection')
        sending.unlink()
        log.info('harness2_reflection_saved role=%s', job['role'])

    def _reflect(self, job):
        env = self.runner.harness2_environment
        if job['model'] != self.runner.model or job['improver'] != env['HARNESS2_IMPROVER_MODEL']:
            return
        client = PlanningClient({'base_url': self.runner.base_url, 'budget_seconds': 60,
            'improver_parameters': json.loads(env['HARNESS2_MODEL_PARAMETERS_JSON']),
            'improver_provider': env['HARNESS2_IMPROVER_PROFILE'], 'improver_model': job['improver'],
            'improver_key': env['HARNESS2_PROXY_TOKEN'], 'cycle_id': job['cycle']})
        facts = {'role': job['role'], 'guidance': job['guidance'], 'check': 'passed on clean revision'}
        reply = client([{'role': 'system', 'content': render_prompt('harness2/experience')},
                        {'role': 'user', 'content': json.dumps(facts)}], improver=True)
        if reply.get('tool_calls'):
            return
        try:
            hint = json.loads(reply.get('content') or '{}')
        except ValueError:
            return
        if not isinstance(hint, dict):
            return
        for key in ('cue', 'lesson'):
            text = hint.get(key)
            if (not isinstance(text, str) or not 0 < len(text.strip()) <= 600 or '[REDACTED]' in text
                    or redact_text(text) != text):
                return
        record = {key: job[key] for key in ('cycle', 'fingerprint', 'revision', 'outputSha256')}
        record.update(project=job['dataset'], agent_role=job['role'], agent_model=job['model'],
                      task_status='completed', recorded_at=datetime.now(timezone.utc).isoformat(),
                      cue=hint['cue'], lesson=hint['lesson'], note=hint['cue'] + ' — ' + hint['lesson'])
        return record
