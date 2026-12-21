"""Role-local MCP entrypoint for the versioned Phoenix runtime evaluator."""
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Literal
import uuid


if not __package__:
    # Avoid placing evals/phoenix.py ahead of installed packages.
    sys.path[0] = str(Path(__file__).resolve().parents[1])

from evals import exclusive, save
from evals.runtime import (API, VERSION, PhoenixConnectionError, RuntimeEvalError, annotate, build_report, evaluator_fingerprint,
                          fetch_spans, metrics, project_id, render, sanitize_span, timestamp)


def _operator_span(row):
    # The evaluator hashes agent/tool inputs but never reads model prompt bodies.
    span = sanitize_span(row)
    attrs = span['attributes']
    attrs.pop('popot.eval.input_sha256', None)
    if span['span_kind'] == 'LLM':
        for name in list(attrs):
            if name.startswith('llm.input_messages'):
                del attrs[name]
        if 'input.value' in attrs:
            value = attrs.pop('input.value')
            body = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
            attrs['popot.eval.input_sha256'] = hashlib.sha256(body.encode()).hexdigest()
    return span


class BoundedAPI(API):
    def __init__(self, endpoint, key, *, max_spans=20000, max_bytes=128 * 1024 * 1024):
        super().__init__(endpoint, key)
        self.deadline = time.monotonic() + 90
        self.max_spans, self.seen = max_spans, 0
        self.max_bytes, self.bytes_seen = max_bytes, 0

    def _request(self, path, params, payload, timeout):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Runtime eval deadline exceeded; narrow the time window')
        self.timeout_seconds = min(timeout, remaining)
        return super().call(path, params=params, payload=payload)

    def call(self, path, *, params=None, payload=None):
        if payload is not None:
            return self._request(path, params, payload, 30)
        try:
            page = self._request(path, params, None, 15)
        except (PhoenixConnectionError, TimeoutError):
            # Resume the same GET without restarting pagination or replaying writes.
            page = self._request(path, params, None, 30)
        if path.endswith('/spans'):
            page = {**page, 'data': [_operator_span(row) for row in page['data']]}
            self.seen += len(page['data'])
        self.bytes_seen += len(json.dumps(page, ensure_ascii=False).encode())
        if self.seen > self.max_spans:
            raise RuntimeEvalError('Runtime eval span limit exceeded; narrow the time window')
        if self.bytes_seen > self.max_bytes:
            raise RuntimeEvalError('Runtime eval payload limit exceeded; narrow the time window')
        return page


class RuntimeEvals:
    def __init__(self, workspace='/workspace'):
        self.workspace = Path(workspace).resolve()

    def directory(self, run_id):
        if not isinstance(run_id, str) or not re.fullmatch(r'[a-f0-9]{32}', run_id):
            raise RuntimeEvalError('run_id must be the ID returned by run_runtime_evals')
        directory = (self.workspace / '.runtime-evals' / run_id).resolve()
        if not directory.is_relative_to(self.workspace):
            raise RuntimeEvalError('Eval directory must be inside the workspace')
        return directory

    def run(self, hours=12, end=None, publish=True, project=None, baseline_run_id=None):
        if type(hours) not in (int, float) or not math.isfinite(hours) or not 0 < hours <= 168:
            raise RuntimeEvalError('hours must be between 0 and 168')
        if type(publish) is not bool:
            raise RuntimeEvalError('publish must be boolean')
        try:
            stop = timestamp(end) if end else datetime.now(timezone.utc)
        except ValueError as exc:
            raise RuntimeEvalError('end must be an ISO timestamp with timezone') from exc
        start = stop - timedelta(hours=hours)
        key = os.environ.get('PHOENIX_API_KEY')
        if not key:
            raise RuntimeEvalError('PHOENIX_API_KEY is required in the role environment')
        config = json.loads(Path(__file__).with_name('config.json').read_text())['x-tracing']
        if project is not None and (not isinstance(project, str) or not project or len(project) > 256):
            raise RuntimeEvalError('project must be a Phoenix project name or ID')
        baseline = None
        if baseline_run_id:
            baseline_path = self.directory(baseline_run_id) / 'report.json'
            if baseline_path.is_symlink():
                raise RuntimeEvalError('Baseline report symlinks are not supported')
            baseline = json.loads(baseline_path.read_text())
        provenance = {'project': project or config['project'], 'endpoint': config['endpoint'],
                      'start_time': start.isoformat(), 'end_time': stop.isoformat(),
                      'snapshot_mode': 'llm_input_sha256', 'evaluator_sha256': evaluator_fingerprint(),
                      'baseline_sha256': hashlib.sha256(json.dumps(baseline, sort_keys=True).encode()).hexdigest() if baseline else None}
        run_id = (hashlib.sha256(json.dumps(provenance, sort_keys=True).encode()).hexdigest()[:32]
                  if end else uuid.uuid4().hex)
        directory = self.directory(run_id)
        api = BoundedAPI(config['endpoint'], key)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with exclusive(directory / '.lock'):
            return self._capture(directory, provenance, api, publish, baseline)

    def _capture(self, directory, provenance, api, publish, baseline):
        run_id = directory.name
        reused = (directory / 'snapshot.json').is_file()
        if reused:
            snapshot = json.loads((directory / 'snapshot.json').read_text())
            provenance, spans = snapshot['provenance'], snapshot['spans']
        else:
            provenance['project_id'] = project_id(api, provenance['project'])
            spans = fetch_spans(api, provenance['project'], provenance['start_time'], provenance['end_time'], complete=True)
            provenance['captured_at'] = datetime.now(timezone.utc).isoformat()
            save(directory / 'snapshot.json', {'provenance': provenance, 'spans': spans})
            (directory / 'snapshot.json').chmod(0o600)
        provenance['snapshot_sha256'] = hashlib.sha256((directory / 'snapshot.json').read_bytes()).hexdigest()
        report = build_report(spans, provenance, baseline=baseline)
        # Match Phoenix's half-open start-time filter, including on snapshot reuse.
        start, end = timestamp(provenance['start_time']), timestamp(provenance['end_time'])
        report['summary']['window'] = metrics([s for s in spans if start <= timestamp(s['start_time']) < end])
        save(directory / 'report.json', report)
        summary = render(report)
        (directory / 'summary.md').write_text(summary)
        receipt_path = directory / 'publication.json'
        receipt = (json.loads(receipt_path.read_text()) if receipt_path.is_file() else
                   {'run_id': run_id, 'published': False, 'annotations': 0})
        save(directory / 'publication.json', receipt)
        # Keep large snapshots out of native artifact handoff. Compressed JSON
        # preserves the full report within the existing binary artifact budget.
        artifacts = (self.workspace / 'artifacts').resolve()
        if not artifacts.is_relative_to(self.workspace):
            raise RuntimeEvalError('Artifact directory must be inside the workspace')
        artifacts.mkdir(exist_ok=True)
        for name, data in {'runtime-evals-summary.md': summary.encode(),
                           'runtime-evals-report.json.gz': gzip.compress(
                               (directory / 'report.json').read_bytes(), mtime=0)}.items():
            target = artifacts / name
            if target.is_symlink():
                raise RuntimeEvalError('Artifact symlinks are not supported')
            target.write_bytes(data)
        if publish and not receipt['published']:
            # The role's own MEMBER key writes annotations. No admin fallback.
            try:
                receipt['annotations'] = annotate(api, spans, report)
                receipt['published'] = True
                receipt.pop('status', None)
                receipt.pop('error_type', None)
            except (RuntimeError, ValueError, OSError) as exc:
                receipt.update(status='failed_or_unknown', annotations=None,
                               error_type=type(exc).__name__)
            save(directory / 'publication.json', receipt)
        return {**receipt, 'reused': reused, 'evaluator_version': VERSION, 'provenance': provenance,
                'summary': report['summary'], 'audit': report['audit'],
                'artifacts': ['runtime-evals-summary.md', 'runtime-evals-report.json.gz']}

    def read(self, run_id, section='summary'):
        allowed = {'summary', 'audit', 'by_kind', 'by_role', 'by_model', 'by_tool',
                   'sessions', 'limitations', 'provenance', 'publication',
                   'workflows', 'cohorts', 'comparisons', 'trace_analysis'}
        if section not in allowed:
            raise RuntimeEvalError('Unknown report section')
        directory = self.directory(run_id)
        path = directory / ('publication.json' if section == 'publication' else 'report.json')
        if path.is_symlink():
            raise RuntimeEvalError('Report symlinks are not supported')
        report = json.loads(path.read_text())
        return report if section == 'publication' else report[section]


def create_server():
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    def response(fn, *args):
        try:
            return json.dumps(fn(*args), ensure_ascii=False)
        except RuntimeEvalError as exc:
            raise ToolError(str(exc)) from exc
        except TimeoutError as exc:
            raise ToolError('Phoenix capture timed out. Narrow the window or continue other diagnostics.') from exc
        except FileNotFoundError as exc:
            raise ToolError('Eval report unavailable. Use an existing run_id in this workspace.') from exc
        except RuntimeError as exc:
            if re.fullmatch(r'Phoenix (HTTP [0-9]{3}|connection failed)', str(exc)):
                raise ToolError(str(exc)) from exc
            raise

    server = MCPServer('Popot Runtime Evals')
    runner = RuntimeEvals()

    @server.tool()
    def run_runtime_evals(hours: float = 12, end: str | None = None, publish: bool = True,
                          project: str | None = None, baseline_run_id: str | None = None) -> str:
        """Run the versioned CODE evaluator on existing Phoenix spans using the role key.

        Captures a fixed window up to 7 days, at most 20000 spans, within 90 seconds.
        Saves a private snapshot with hashed LLM inputs and a report with workflows/cohorts/comparisons.
        Use summary.window for the requested interval. Session totals include related spans outside it.
        project selects a Phoenix project; baseline_run_id compares a saved report.
        publish=true upserts harness.* and workflow.* annotations with the role key.
        Use publish=false for read-only diagnostics. This runs no agents/model judge.
        Reuse the returned run_id with read_eval_report for detailed analysis.
        """
        return response(runner.run, hours, end, publish, project, baseline_run_id)

    @server.tool()
    def read_eval_report(run_id: str, section: Literal[
            'summary', 'audit', 'by_kind', 'by_role', 'by_model', 'by_tool',
            'sessions', 'limitations', 'provenance', 'publication',
            'workflows', 'cohorts', 'comparisons', 'trace_analysis'] = 'summary') -> str:
        """Read one section of this session's saved eval report without rerunning it.

        Start with audit and limitations; use by_role/by_model/by_tool/sessions
        for breakdowns and publication to inspect the confirmed write receipt.
        """
        return response(runner.read, run_id, section)

    return server


if __name__ == '__main__':
    create_server().run(transport='stdio')
