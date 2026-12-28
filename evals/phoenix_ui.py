"""Small same-origin extension for the pinned Phoenix Dataset page."""
from functools import wraps
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from evals import EVAL_PROJECT
from evals.dataset import ROLES
from evals.launcher import catalog, status, submit


def routes(directory):
    from phoenix.server.api.routers.v1.datasets import get_dataset_examples
    from phoenix.server.authorization import require_admin, require_auth_enabled
    from phoenix.server.bearer_auth import is_authenticated

    api = APIRouter(prefix='/_popot/ax', include_in_schema=False, dependencies=[
        Depends(require_auth_enabled), Depends(is_authenticated), Depends(require_admin)])

    @api.get('')
    def current():
        return status(directory)

    @api.get('/{dataset}')
    async def options(request: Request, dataset: str):
        result = await get_dataset_examples(request, id=dataset, version_id=None, split=None)
        data = result.data
        examples = []
        for row in data.examples:
            item = row.input
            role = item.get('role', 'backend_engineer')
            text = item.get('task')
            valid = role in ROLES and isinstance(text, str) and bool(text.strip())
            examples.append({'id': row.node_id, 'role': role, 'name': item.get('case_id'),
                             'task': text if valid else '', 'valid': valid})
        return {**catalog(), 'version': data.version_id, 'examples': examples, 'roles': ROLES}

    @api.post('', status_code=202)
    def launch(request: Request, job: dict):
        origin = request.headers.get('origin')
        if origin not in ('http://127.0.0.1:6006', 'http://localhost:6006') or origin != str(request.base_url).rstrip('/'):
            raise HTTPException(403, 'Use the local Phoenix Dataset page')
        try:
            return submit(directory, job)
        except BlockingIOError:
            raise HTTPException(409, 'Another submission is in progress') from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    return api


def install_experiment_links():
    """Point Traces at the shared project without giving an experiment ownership of it."""
    from phoenix.server.api.types.Experiment import Experiment
    from phoenix.server.api.types.Project import Project

    field = next(f for f in Experiment.__strawberry_definition__.fields if f.python_name == 'project')
    original = field.base_resolver.wrapped_func

    @wraps(original)
    async def project(self, info):
        metadata = await self.metadata(info)
        if (metadata or {}).get('popot_trace_project') == EVAL_PROJECT:
            shared = await info.context.data_loaders.project_by_name.load(EVAL_PROJECT)
            if shared is not None:
                return Project(id=shared.id, db_record=shared)
        return await original(self, info)

    field.base_resolver.wrapped_func = project


def install(directory):
    from jinja2 import ChoiceLoader, DictLoader
    from phoenix.server.app import router, templates

    install_experiment_links()
    from evals.monitor_worker import install_monitor

    api = routes(directory)
    install_monitor(api)
    router.include_router(api)

    @router.get('/_popot/runtime-monitor.mjs', include_in_schema=False)
    def runtime_monitor():
        return FileResponse(Path(__file__).with_name('runtime-monitor.mjs'), media_type='text/javascript',
                            headers={'Cache-Control': 'no-store'})

    @router.get('/_popot/run-ax.mjs', include_in_schema=False)
    def script():
        return FileResponse(Path(__file__).with_name('run-ax.mjs'), media_type='text/javascript',
                            headers={'Cache-Control': 'no-store'})

    @router.get('/_popot/metric-help.mjs', include_in_schema=False)
    def metric_help():
        return FileResponse(Path(__file__).with_name('metric-help.mjs'), media_type='text/javascript',
                            headers={'Cache-Control': 'no-store'})

    # Override only the HTML entry point in memory, leaving Phoenix assets untouched.
    env = templates.env
    source = env.loader.get_source(env, 'index.html')[0]
    if '</body>' not in source:
        raise RuntimeError('Phoenix index template has changed')
    script_tag = ('<script type="module" src="/_popot/run-ax.mjs"></script>'
                  '<script type="module" src="/_popot/metric-help.mjs"></script>'
                  '<script type="module" src="/_popot/runtime-monitor.mjs"></script>')
    env.loader = ChoiceLoader([DictLoader({'index.html': source.replace('</body>', script_tag + '</body>')}), env.loader])
