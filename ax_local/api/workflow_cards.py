"""Local Sessions and terminal adapter. Only run summaries, exported files and explicit continuation."""
import json
import re
from datetime import datetime
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingUnixStreamServer
from threading import Lock, Thread

from ax_local.api.publications import approve_publication
from popot_agents.artifacts import validate_artifacts
from popot_agents.orchestrator.recovery import can_continue, child_action, valid_answers
from popot_agents.workflow_config import INPUT_REASONS
from popot_agents.progress import redact_text
from popot_agents.runtime_config import RUNTIME


def _config(saved):
    return (saved or {}).get('roleConfig') or {}


def _row(saved, meta, actions):
    running = meta.get('state') in {'running', 'TASK_STATE_SUBMITTED', 'TASK_STATE_WORKING'}
    outcome = {} if running else meta.get('outcome') or {}
    workflow = meta.get('workflow') or meta
    return {'id': saved['sessionId'], 'role': saved['role'], 'profile': saved['agent'],
            'started': workflow.get('started_at') or saved.get('createdAt'),
            'ended': workflow.get('finished_at') or meta.get('outcomeRecordedAt'),
            'status': outcome.get('status') or meta.get('state'),
            'reason': redact_text(str(outcome.get('reason') or meta.get('reason') or ''))[:180],
            'errors': [redact_text(e)[:240] for e in outcome.get('errors', [])[:3] if isinstance(e, str)],
            'action': actions.get(saved['sessionId']),
            'artifacts': [{'name': item['name'], 'sha256': item['sha256']}
                          for item in outcome.get('artifacts', [])]}


def _task_title(task):
    lines = redact_text(task).splitlines()
    title = next((' '.join(line.split()) for line in lines if line.strip()), '')
    return title if len(title) <= 140 else title[:139] + '…'


def lookup(api, worker, at, artifact=None):  # NOSONAR (S3776)
    """Match the selected Cognee turn by time. Never attach a newer run to an old turn."""
    saved = api.store.get(worker)
    root = _config(saved).get('_ax_delegation', {}).get('root_session_id', worker)
    if at is None and worker != root:
        return None
    parent = saved if root == worker else api.store.get(root)
    config = _config(parent)
    current = config.get('_workflow') or {}
    for meta in [current, *reversed(config.get('_workflow_runs', []))]:
        if not meta.get('started_at') or not meta.get('run_id'):
            continue
        if at is None:
            if meta is not current:
                return None
            break
        if datetime.fromisoformat(meta['started_at']).timestamp() > at:
            continue
        if meta.get('finished_at') and datetime.fromisoformat(meta['finished_at']).timestamp() < at:
            continue
        break
    else:
        return None
    children = api.store.workflow_children(root, meta['run_id'])
    members = [(parent, meta)] + [(item, _config(item)['_ax_delegation']) for item in children]
    if not any(item['sessionId'] == worker for item, _ in members):
        return None
    if artifact:
        for item, state in members:
            if item['sessionId'] == artifact[0]:
                files = (state.get('outcome') or {}).get('artifacts', [])
                validate_artifacts(files)
                return next((f for f in files if f['sha256'] == artifact[1]), None)
        return None
    eligible = meta is current and not config.get('_ax_cron') and can_continue(meta)
    actions = {}
    if eligible:
        available = api.delegation.retained_children(root) if api.delegation else set()
        actions = {c['session_id']: child_action(c, available)
                   for _, c in meta['checkpoint'].get('failed_delegations', []) if c.get('session_id')}
    details = api.store.run_details(root, meta['run_id'])
    scope = meta.get('publication_scope')
    ledger = api.store.run_details(root, scope) if scope else details
    if at is None:
        publications = [op for op in ledger.get('publications', {}).values()
                        if op.get('requestedRun', meta['run_id']) == meta['run_id']
                        or op['state'] in {'confirmed', 'unknown', 'approved'}]
        answer = meta.get('blocked_message') or ''
        if not answer and meta.get('state') == 'completed' and parent['messages']:
            last = parent['messages'][-1]
            if last.get('role') == 'assistant':
                answer = last['content']
        outcome = meta.get('outcome') or {}
        waiting = outcome.get('reason') in INPUT_REASONS
        return {'root': root, 'run': meta['run_id'], 'resumedFrom': meta.get('resumed_from'),
                **({'taskTitle': _task_title(meta.get('original_task') or '')} if waiting else {}),
                'questions': outcome.get('questions', []) if waiting else [],
                'canContinue': eligible, 'publications': publications,
                'rows': [_row(item, state, actions) for item, state in members],
                'answer': redact_text(answer[:6000]), 'checks': _checks(api, publications)}
    tracer = getattr(api, 'tracer', None)
    return {'publications': list(ledger.get('publications', {}).values()),
            'traces': details.get('traces', {}), 'export': tracer.export_status() if tracer else None,
            'root': root, 'run': meta['run_id'], 'current': meta is current, 'canContinue': eligible,
            'rows': [_row(item, state, actions) for item, state in members],
            'continuedBy': current.get('run_id') if current.get('resumed_from') == meta['run_id'] else None}


def _checks(api, publications):
    checks = []
    for op in publications:
        if op['state'] not in {'pending_approval', 'approved'} or not op.get('requester'):
            continue
        config = _config(api.store.get(op['requester']))
        for receipt in config.get('_work_evidence', []):
            if receipt.get('kind') == 'checks' and receipt.get('revision') == op['sha']:
                summary = redact_text(str(receipt.get('summary', ''))[:180])
                checks.append(f"{op['sha'][:12]} · {receipt.get('status')} · {summary}")
    return checks[-8:]


class _Handler(StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(10)
        try:
            request = json.loads(self.rfile.readline(320000))
            status, body = self.server.dispatch(**request)
        except (ValueError, KeyError, TypeError, OSError):
            status, body = 503, {}
        self.wfile.write(json.dumps([status, body], ensure_ascii=False).encode())


class WorkflowCards(ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path, api):
        self.api = api
        self.path = Path(path)
        self.lock = Lock()
        self.pending = set()
        self.failures = {}
        if self.path.is_socket():
            self.path.unlink()
        super().__init__(str(self.path), _Handler)

    def start(self):
        # Only Cognee (uid 1000) and AX share this volume.
        self.path.chmod(0o666)
        Thread(target=self.serve_forever, daemon=True).start()

    def server_close(self):
        super().server_close()
        if self.path.is_socket():
            self.path.unlink()

    def dispatch(self, worker, at=None, resume=None, artifact=None, approve=None, run=None, answers=None):  # NOSONAR (S3776)
        if worker == 'pending' and all(v is None for v in (at, resume, artifact, approve, run, answers)):
            rows = []
            for item in self.api.store.list_chats():
                meta = _config(item).get('_workflow') or {}
                if can_continue(meta) and meta['outcome'].get('reason') in INPUT_REASONS:
                    rows.append({'root': item['sessionId'], 'role': item['role'],
                                 'reason': meta['outcome']['reason'],
                                 'taskTitle': _task_title(meta['original_task'])})
            return 200, rows
        if not re.fullmatch('[a-f0-9]{16}', worker) or (at is not None and not 0 < at < 4102444800):
            return 400, {}
        card = lookup(self.api, worker, at, artifact)
        if card is None:
            return 404, {}
        if artifact:
            return 200, card
        root = card['root']
        if card['rows'][0]['reason'] == 'user_input_required' and (resume is not None or approve is not None):
            if (at is not None or approve is not None or not valid_answers(card['questions'], answers)):
                return 409, {}
        elif answers is not None:
            return 409, {}
        elif at is None and (approve or resume):
            if card['rows'][0]['reason'] != 'publication_approval_required':
                return 409, {}
            allowed = [op for op in card['publications'] if op.get('requestedRun', card['run']) == card['run']]
            if approve and not any(op['id'] == approve and op['state'] == 'pending_approval' for op in allowed):
                return 409, {}
            if resume and not any(op['state'] == 'approved' for op in allowed):
                return 409, {}
        if approve is not None:
            if not card['canContinue'] or card['run'] != run or resume is not None:
                return 409, {}
            with self.api.session_lock(root):
                if approve_publication(self.api.store, root, run, approve):
                    return 200, {'status': 'approved'}
            return 409, {}
        with self.lock:
            if resume is None:
                card['pending'] = root in self.pending
                card['requestFailed'] = self.failures.get(root) == card['run']
                return 200, card
            if resume != card['run'] or not card['canContinue'] or root in self.pending:
                return 409, {}
            self.pending.add(root)
            self.failures.pop(root, None)
        Thread(target=self._continue, args=(root, resume, answers), daemon=True).start()
        return 202, {'status': 'accepted'}

    def _continue(self, root, run, answers=None):
        # Re-enter the normal admission path. The session lock checks run identity again.
        connection = HTTPConnection(*self.api.server_address[:2], timeout=RUNTIME['workflow']['total_seconds'] + 60)
        failed = True
        try:
            payload = {'sessionId': root, 'resumeRunId': run}
            if answers is not None:
                payload['answers'] = answers
            connection.request('POST', '/messages', json.dumps(payload),
                               {'Content-Type': 'application/json'})
            response = connection.getresponse()
            failed = response.status >= 400
            response.read()
        except (OSError, HTTPException):
            failed = True
        finally:
            connection.close()
            with self.lock:
                self.pending.discard(root)
                if failed:
                    self.failures[root] = run
