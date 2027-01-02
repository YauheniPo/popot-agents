"""Incremental Phoenix monitor. Local judging is serial and independent of collection."""
from collections import OrderedDict
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
from threading import Lock, Thread
import time

from evals.evaluation import finding
from evals.judges import LOCAL, PhoenixJudge, configuration, provenance
from evals.runtime import API, grade_annotations, write_annotations
from evals.runtime_monitor import DAY, PROJECT, QUALITY, collect, projects, report, selection
from evals.trace_analysis import number

LOG = logging.getLogger(__name__)


def _evidence(db, task):
    # Fetch bounded evidence only after selection. Never read or send LLM chat history.
    evidence = {'metrics': task['metrics'], 'outcome': task['outcome'], 'tools': [], 'children': []}
    for sid, kind, name, status, raw in db.execute("""
        SELECT s.span_id,s.span_kind,s.name,s.status_code,s.attributes FROM spans s
        JOIN traces t ON t.id=s.trace_rowid JOIN projects p ON t.project_rowid=p.id
        WHERE t.id=? AND t.trace_id=? AND p.name=? AND p.deleted_at IS NULL
          AND s.span_kind IN ('TOOL','AGENT') ORDER BY s.start_time""", (task['rowid'], task['id'], PROJECT)):
        attrs = json.loads(raw)
        request = str(attrs.get('input', {}).get('value', ''))
        answer = str(attrs.get('output', {}).get('value', ''))
        if sid == task['span']:
            evidence.update(task=request[-4000:], answer=answer[:4000])
        elif kind == 'AGENT':
            evidence['children'].append(dict(role=name, status=status, answer=answer[:500]))
            evidence['children'] = evidence['children'][-8:]
        else:
            evidence['tools'].append(dict(name=name, status=status, arguments=request[:200], output=answer[:350]))
            evidence['tools'] = evidence['tools'][-24:]
    if 'task' not in evidence:
        raise ValueError('Runtime trace disappeared')
    evidence['tools_omitted'] = max(0, task['metrics']['tool_calls'] - len(evidence['tools']))
    return evidence


def grade(api, task, sample, evidence):
    config = configuration(api, LOCAL)
    judge = PhoenixJudge(api, config)
    started = time.monotonic()
    with closing(judge.http):
        verdict = judge.workflow(evidence)
    grades = [finding(key, [task['span']], **verdict[key]) for key in QUALITY if key in verdict]
    if not grades:
        raise ValueError('No supported runtime criteria')
    meta = dict(**provenance(config), monitor_sample=sample, judge_duration=time.monotonic()-started,
                judge_tokens=sum(judge.usage) if judge.usage and all(map(number, judge.usage)) else None,
                judge_cost=sum(judge.costs) if judge.costs and all(map(number, judge.costs)) else None)
    write_annotations(api, list(grade_annotations(grades, meta, task['id'])))


class Monitor:
    def __init__(self, path):
        self.path = path
        self.snapshot = {}
        self.failed = False
        self.judge_error = False
        self.pending = {}
        self.retry_after = {}
        self.views = OrderedDict()
        self.loading = set()
        self.lock = Lock()

    def _open(self):
        db = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)
        db.execute('PRAGMA cache_size=-4096')
        return db

    def refresh(self):
        now = time.time()
        with closing(self._open()) as db:
            data = collect(db, now, self.snapshot)
        data['now'] = now
        self.pending = selection(data['tasks'], now)
        self.snapshot = data
        self.failed = False

    def catalog(self):
        with closing(self._open()) as db:
            choices = projects(db)
        default = next((p['id'] for p in choices if p['name'] == PROJECT), None)
        return {'id': default, 'name': PROJECT, 'projects': choices}

    def _load_view(self, project, window, previous):
        # A large project may contain gigabytes of prompts. Make the current
        # window available first, then fill in its comparison period.
        now = time.time()
        days = window / DAY
        try:
            with closing(self._open()) as db:
                for depth in ([days, days+7] if not previous else [max(previous['days'], days+7)]):
                    data = collect(db, now, previous, project, days=depth)
                    data.update(now=now, days=depth)
                    with self.lock:
                        self.views[project] = data
                        self.views.move_to_end(project)
                        if len(self.views) > 3:
                            self.views.popitem(last=False)
                    previous = data
        except Exception as exc:
            LOG.warning('Project monitoring unavailable (%s)', type(exc).__name__)
            with self.lock:
                self.views[project] = {'error': True, 'now': time.time()}
        finally:
            with self.lock:
                self.loading.remove(project)

    def _read_view(self, project, window, origin, role, model, tool):
        with self.lock:
            view = self.views.get(project, {})
            if view.get('error'):
                if time.time() - view['now'] < 30:
                    return {'state': 'error'}
                view = {}
            refreshing = not view or time.time()-view['now'] >= 30 or view['days'] < window/DAY + 7
            if refreshing and project not in self.loading and len(self.loading) < 2:
                self.loading.add(project)
                Thread(target=self._load_view, args=(project, window, view), daemon=True).start()
            if not view or view['days'] < window/DAY:
                return {'state': 'starting'}
            self.views.move_to_end(project)
        return dict(state='ready', refreshing=refreshing, history_loading=view['days'] < window/DAY + 7,
                    pending=0, judge_error=False,
                    **report(view, view['now'], window, origin, role, model, tool))

    def read(self, window, origin, role, model, tool, project=None):
        if project is not None:
            catalog = self.catalog()
            if project not in {p['id'] for p in catalog['projects']}:
                raise LookupError('Project unavailable')
            if project != catalog['id']:
                return self._read_view(project, window, origin or 'all', role, model, tool)
        snapshot = self.snapshot
        if not snapshot or (project is not None and snapshot['project'] != project):
            return {'state': 'error' if self.failed else 'starting'}
        return dict(state='stale' if self.failed else 'ready', pending=len(self.pending), judge_error=self.judge_error,
                    **report(snapshot, snapshot['now'], window, origin or 'direct', role, model, tool))

    def _collect(self):
        while True:
            try:
                self.refresh()
            except Exception as exc:
                # The Phoenix database may not yet exist during startup/migrations.
                self.failed = True
                LOG.warning('Runtime collection unavailable (%s)', type(exc).__name__)
            time.sleep(30 if self.snapshot else 5)

    def _judge(self):
        api = API('http://127.0.0.1:6006', os.environ['PHOENIX_ADMIN_SECRET'])
        while True:
            now = time.time()
            pending = self.pending
            self.retry_after = {k: v for k, v in self.retry_after.items() if k in pending}
            task = next((t for t in self.snapshot.get('tasks', []) if t['id'] in pending
                         and self.retry_after.get(t['id'], 0) <= now), None)
            if task is None or self.failed:
                time.sleep(5)
                continue
            try:
                with closing(self._open()) as db:
                    evidence = _evidence(db, task)
                grade(api, task, pending[task['id']], evidence)
                self.judge_error = False
            except Exception as exc:
                # Keep the queue available for a later retry. Exceptions may include private evidence.
                self.judge_error = True
                LOG.warning('Local runtime judge unavailable (%s)', type(exc).__name__)
                time.sleep(30)
            self.retry_after[task['id']] = time.time() + 300

    def start(self):
        for target in (self._collect, self._judge):
            Thread(target=target, daemon=True, name='runtime' + target.__name__).start()


def install_monitor(router):
    from fastapi import HTTPException, Query, Response
    monitor = Monitor(Path(os.environ['PHOENIX_WORKING_DIR']) / 'phoenix.db')

    @router.get('/monitor/project')
    def project(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return monitor.catalog()

    @router.get('/monitor/report')
    def dashboard(response: Response, window: int = Query(86400, ge=3600, le=604800),
                  origin: str = '', role: str = '', model: str = '', tool: str = '',
                  project: int | None = Query(None, ge=1, le=2**63-1)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return monitor.read(window, origin, role, model, tool, project)
        except LookupError:
            raise HTTPException(404, 'Project unavailable') from None

    monitor.start()
