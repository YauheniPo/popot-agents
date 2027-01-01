"""Authenticated lifecycle bridge for the pinned Cognee dashboard SDK.

Upstream exposes session traces over HTTP, but lifecycle completion and external
model usage only through Python. Extend its app without changing vendor files.
"""
import asyncio
import json
import os
import logging
import re
from datetime import datetime, timezone
from typing import Literal

from cognee.api.client import app
from cognee.infrastructure.session.get_session_manager import get_session_manager
from cognee.modules.data.methods import create_authorized_dataset, get_datasets_by_name
from cognee.modules.session_lifecycle.metrics import (
    SessionStatus,
    accumulate_usage,
    ensure_and_touch_session,
    get_session_row,
    mark_ended,
)
from cognee.modules.users.methods import get_authenticated_user
from cognee.modules.users.models import User
from starlette.requests import Request
from fastapi import BackgroundTasks, Depends
from feedback import feedback_status, metrics, schedule_feedback
from pydantic import BaseModel, ConfigDict, Field

_AUTHENTICATED_USER = Depends(get_authenticated_user)
DEFAULT_USER_EMAIL = 'default_user@example.com'
AX_SESSION_NOT_FOUND = 'AX session not found'
UNKNOWN_TURN = 'Unknown turn'


class ToolStep(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=200, pattern=r'^[a-zA-Z0-9_.:-]+$')
    status: Literal['success', 'error']
    output_chars: int = Field(default=0, ge=0, le=100000000)
    recall_outcome: Literal['retrieved', 'useful', 'empty', 'warming_up'] | None = None
    chunks: int | None = Field(default=None, ge=0, le=20)
    error_type: str | None = Field(default=None, max_length=200, pattern=r'^[a-zA-Z0-9_.]+$')
    phase: Literal['summary', 'save'] | None = None


class SessionEvent(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    session_id: str = Field(pattern=r'^popot-[a-z0-9-]{1,80}$')
    dataset_name: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    role: str = Field(default='agent', pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    status: Literal['running', 'completed', 'failed']
    tools: list[ToolStep] = Field(default_factory=list, max_length=200)
    model: str = Field(default='', max_length=200)
    tokens_in: int = Field(default=0, ge=0, le=100000000)
    tokens_out: int = Field(default=0, ge=0, le=100000000)
    cost_usd: float = Field(default=0, ge=0, le=100000)
    cost_reported: bool = False
    resumed: bool = False
    first_action_ms: int | None = Field(default=None, ge=0)
    reused_checks: int = Field(default=0, ge=0)
    correction_attempts: int = Field(default=0, ge=0)
    corrections: int = Field(default=0, ge=0)
    memories_saved: int = Field(default=0, ge=0, le=5)
    outcome: Literal['completed', 'partial', 'blocked', 'failed'] | None = None
    reason: str = Field(default='', max_length=200)
    errors: list[str] = Field(default_factory=list, max_length=8)


async def _touch_session(payload, user):
    # Give the first turn a project even when it produces no memory document.
    datasets = await get_datasets_by_name([payload.dataset_name], user.id)
    dataset = datasets[0] if datasets else await create_authorized_dataset(payload.dataset_name, user)
    await ensure_and_touch_session(session_id=payload.session_id, user_id=user.id,
                                   dataset_id=dataset.id)
    return dataset.id, get_session_manager(dataset_id=dataset.id)


def _tool_step(tool):
    step = {'name': tool.name, 'status': tool.status, 'output_chars': tool.output_chars}
    if tool.recall_outcome is not None:
        step.update(recall_outcome=tool.recall_outcome, chunks=tool.chunks)
    if tool.error_type is not None:
        step['error_type'] = tool.error_type
    if tool.phase is not None:
        step['phase'] = tool.phase
    return step


async def _record_tools(sm, payload, user):
    if not payload.tools:
        return
    # Each SDK trace append rewrites session state and updates lifecycle
    # metrics. The pinned SDK sanitizes each container to 20 items, so use
    # ordered batches (at most 10 x 20) inside one trace to retain all 200.
    steps = [_tool_step(tool) for tool in payload.tools]
    await sm.add_agent_trace_step(user_id=str(user.id), session_id=payload.session_id,
        origin_function='popot.tools',
        status='error' if any(tool.status == 'error' for tool in payload.tools) else 'success',
        generate_feedback_with_llm=False,
        method_return_value={'tool_batches': [steps[i:i + 20] for i in range(0, len(steps), 20)]})


def _memory_status(memory_errors, memory_tools):
    if memory_errors:
        return 'degraded'
    if memory_tools:
        return 'available'
    return 'unused'


async def _record_usage(payload, user):
    if payload.status == 'running':
        return
    await accumulate_usage(session_id=payload.session_id, user_id=user.id,
        tokens_in=payload.tokens_in, tokens_out=payload.tokens_out,
        cost_usd=payload.cost_usd if payload.cost_reported else 0,
        model=payload.model or None)


async def _record_lifecycle(sm, payload, user, tool_errors, memory_errors, memory_tools):
    await sm.add_agent_trace_step(user_id=str(user.id), session_id=payload.session_id,
        origin_function='popot.' + payload.role + '.' + payload.status,
        status='error' if payload.status == 'failed' and not tool_errors else 'success',
        generate_feedback_with_llm=False,
        method_return_value={'project': payload.dataset_name,
            'outcome': payload.outcome or payload.status, 'reason': payload.reason,
            'errors': [value[:500] for value in payload.errors],
            'memory_status': _memory_status(memory_errors, memory_tools),
            'memory_errors': memory_errors,
            'memories_saved': payload.memories_saved,
            'cost_reported': payload.cost_reported,
            'cost_note': 'provider-reported' if payload.cost_reported else 'not reported by provider'})


async def _retain_result(payload, user, tool_errors, memory_errors):
    """Keep enough evidence for the dashboard after the seven-day trace expires."""
    from cognee.infrastructure.databases.cache.get_cache_engine import get_cache_engine

    record = {'outcome': payload.outcome or payload.status, 'role': payload.role,
              'reason': payload.reason if re.fullmatch('[a-z_]{1,80}', payload.reason) else '',
              'memory_error': bool(memory_errors), 'tool_error': bool(set(tool_errors) - set(memory_errors))}
    await get_cache_engine().set_value(f'popot-result:{user.id}:{payload.session_id}',
                                       json.dumps(record), ttl=90 * 86400)


async def _finish_session(payload, tasks, user, dataset_id, sm):
    is_turn = re.fullmatch(r'popot-[a-f0-9]{16}-[a-f0-9]{16}', payload.session_id) is not None
    if user.email == DEFAULT_USER_EMAIL and is_turn:
        await schedule_feedback(tasks, payload, user, dataset_id, sm)
    await mark_ended(session_id=payload.session_id, user_id=user.id,
                     status=SessionStatus(payload.status))
    if not is_turn:
        return
    try:
        metrics.agent(payload)
        from cognee.infrastructure.databases.cache.get_cache_engine import get_cache_engine
        key = f'popot-memory:{user.id}:{dataset_id}:{payload.session_id}'
        raw = await get_cache_engine().get_value(key)
        if not raw:
            return
        snapshot = MemoryProgress.model_validate_json(raw).model_dump()
        metrics.turn(payload, snapshot)
        if snapshot['inspection']:
            from health_api import store
            store.observe_turn(str(user.id), str(dataset_id), payload.session_id,
                               snapshot['inspection'], payload.outcome or payload.status)
    except Exception as exc:
        logging.getLogger(__name__).warning('Memory metrics unavailable (%s)', type(exc).__name__)


@app.post('/api/v1/popot/session')
async def session_event(payload: SessionEvent, tasks: BackgroundTasks, user: User = _AUTHENTICATED_USER):  # NOSONAR (S3776)
    row = await get_session_row(session_id=payload.session_id, user_id=user.id)
    if row is not None and row.status in ('completed', 'failed'):
        return {'status': row.status, 'session_id': payload.session_id}
    dataset_id, sm = await _touch_session(payload, user)
    tool_errors = [tool.name for tool in payload.tools if tool.status == 'error']
    memory_tools = [tool for tool in payload.tools if tool.name.startswith(
        ('cognee.', 'mcp__cognee__', 'memory.'))]
    memory_errors = [tool.name for tool in memory_tools if tool.status == 'error']
    await _record_tools(sm, payload, user)
    await _record_usage(payload, user)
    await _record_lifecycle(sm, payload, user, tool_errors, memory_errors, memory_tools)
    if payload.status != 'running':
        await _finish_session(payload, tasks, user, dataset_id, sm)
        if user.email == DEFAULT_USER_EMAIL and re.fullmatch(r'popot-[a-f0-9]{16}-[a-f0-9]{16}', payload.session_id):
            try:
                await _retain_result(payload, user, tool_errors, memory_errors)
            except Exception as exc:
                logging.getLogger(__name__).warning('AX status retention failed (%s)', type(exc).__name__)
    return {'status': payload.status, 'session_id': payload.session_id}


@app.get('/internal/popot-memory-metrics')
async def memory_metrics():
    from starlette.responses import PlainTextResponse

    from health_api import health_metrics
    return PlainTextResponse(metrics.render() + health_metrics(), media_type='text/plain; version=0.0.4')


@app.get('/api/v1/popot/sessions/{session_id}/provider-diagnostics')
async def session_provider_diagnostics(session_id: str, user: User = _AUTHENTICATED_USER, at: int | None = None):
    from fastapi import HTTPException
    from provider_diagnostics import provider_diagnostics

    # AX uses the local Cognee service user. Other tenants may choose their own
    # session identifiers and cannot use them to inspect an AX trace.
    if user.email != DEFAULT_USER_EMAIL:
        raise HTTPException(404, AX_SESSION_NOT_FOUND)
    # Grafana also links scheduled probes, which have no Cognee turn.
    if re.fullmatch(r'[a-f0-9]{16}', session_id):
        if at is None or not 0 < at <= 4102444800000:
            raise HTTPException(422, 'Invalid observation time')
        worker, start, end = session_id, None, datetime.fromtimestamp(at / 1000, timezone.utc)
    else:
        match = re.fullmatch(r'popot-([a-f0-9]{16})-[a-f0-9]{16}', session_id)
        row = await get_session_row(session_id=session_id, user_id=user.id) if match else None
        if row is None:
            raise HTTPException(404, AX_SESSION_NOT_FOUND)
        worker, start, end = match[1], row.started_at, row.ended_at or row.last_activity_at
    try:
        return await asyncio.to_thread(provider_diagnostics, worker, start, end, os.getenv('PHOENIX_API_KEY'))
    except (OSError, ValueError, KeyError) as exc:
        raise HTTPException(503, 'Provider diagnostics unavailable') from exc


def _workflow_request(payload):
    import json
    import socket

    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(12)
        client.connect(os.environ['AX_SESSIONS_SOCKET'])
        client.sendall(json.dumps(payload).encode() + b'\n')
        with client.makefile('rb') as response:
            return json.loads(response.read(8 * 1024 * 1024))


def _local_dashboard(request):
    import socket

    if request.method == 'POST' and request.headers.get('origin') != 'http://localhost:3001':
        return False
    return request.client is not None and request.client.host in socket.gethostbyname_ex('cognee-web')[2]


async def _workflow(session_id, request, user, *, artifact=None):
    from fastapi import HTTPException
    from starlette.responses import JSONResponse

    match = re.fullmatch(r'popot-([a-f0-9]{16})-[a-f0-9]{16}', session_id)
    if not match or user.email != DEFAULT_USER_EMAIL or not await asyncio.to_thread(_local_dashboard, request):
        raise HTTPException(404, AX_SESSION_NOT_FOUND)
    row = await get_session_row(session_id=session_id, user_id=user.id)
    if not row or not row.started_at:
        raise HTTPException(404, AX_SESSION_NOT_FOUND)
    started = row.started_at
    if not started.tzinfo:
        started = started.replace(tzinfo=timezone.utc)
    try:
        status, data = await asyncio.to_thread(_workflow_request, {'worker': match[1], 'at': started.timestamp(), 'artifact': artifact})
    except (OSError, ValueError, KeyError) as exc:
        raise HTTPException(503, 'Workflow unavailable') from exc
    return JSONResponse(data, status_code=status, headers={'Cache-Control': 'no-store'})


@app.get('/api/v1/popot/turn-status')
async def turn_status(request: Request, range: Literal['24h', '7d', '30d', 'all'] = '30d',
                      user: User = _AUTHENTICATED_USER):
    from pathlib import Path
    from fastapi import HTTPException
    from starlette.responses import JSONResponse
    from turn_status import summary

    if user.email != DEFAULT_USER_EMAIL or not await asyncio.to_thread(_local_dashboard, request):
        raise HTTPException(404, AX_SESSION_NOT_FOUND)
    directory = Path(os.environ['SYSTEM_ROOT_DIRECTORY']) / 'databases'
    data = await asyncio.to_thread(summary, directory, user.id, range, _workflow_request)
    return JSONResponse(data, headers={'Cache-Control': 'no-store'})


@app.get('/api/v1/popot/sessions/{session_id}/workflow')
async def workflow_card(session_id: str, request: Request, user: User = _AUTHENTICATED_USER):
    return await _workflow(session_id, request, user)


@app.get('/api/v1/popot/sessions/{session_id}/workflow/artifacts/{worker}/{digest}')
async def workflow_artifact(session_id: str, worker: str, digest: str, request: Request, user: User = _AUTHENTICATED_USER):
    from fastapi import HTTPException

    if not re.fullmatch('[a-f0-9]{16}', worker) or not re.fullmatch('[a-f0-9]{64}', digest):
        raise HTTPException(422, 'Invalid artifact')
    return await _workflow(session_id, request, user, artifact=[worker, digest])


class MemoryNote(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['decision', 'constraint', 'fact', 'fix', 'check', 'failure', 'rule']
    text: str = Field(min_length=1, max_length=1600)


class RecallResult(BaseModel):
    action_match: Literal['read_file', 'run_checks'] | None = None
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    id: str = Field(pattern=r'^(?:[a-f0-9-]{36}|[a-f0-9]{64})$')
    rank: int = Field(ge=1, le=20)
    retrieval: Literal['graph', 'chunks', 'both', 'lexical', 'chunks+lexical', 'graph+lexical', 'all'] | None = None
    chars: int = Field(ge=0)
    score: float | None = None
    decision: Literal['selected', 'record_limit', 'context_limit', 'duplicate', 'revision_mismatch']
    text: str = Field(default='', max_length=4000)
    source: str = Field(default='', max_length=512)
    recorded_at: str = Field(default='', max_length=64)
    warnings: list[str] = Field(default_factory=list, max_length=5)


class ModelExchange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^[a-f0-9]{32}$')
    included: bool
    elapsed_ms: int = Field(ge=0)
    response: str = Field(max_length=500)
    tools: list[str] = Field(max_length=16)
    error: str = Field(max_length=160)


class MemoryInspection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    query: str = Field(max_length=4000)
    mode: Literal['CHUNKS', 'GRAPH_COMPLETION', 'HYBRID'] | None = None
    fallback: Literal['graph_timeout', 'chunks_timeout', 'graph_empty', 'chunks_empty',
                      'graph_error', 'chunks_error', 'lexical_error', 'lexical_timeout'] | None = None
    elapsed_ms: int | None = Field(default=None, ge=0)
    context_chars: int = Field(ge=0)
    attempts: int = Field(ge=0)
    with_memory: int = Field(ge=0)
    results: list[RecallResult] = Field(max_length=20)
    requests: list[ModelExchange] = Field(max_length=20)


class MemoryProgress(BaseModel):
    model_config = ConfigDict(extra='forbid')
    inspection: MemoryInspection | None = None
    read: Literal['pending', 'requesting', 'retrieved', 'useful', 'empty', 'warming_up', 'failed']
    chunks: int = Field(ge=0, le=20)
    tool_read: Literal['requesting', 'failed', 'returned'] | None = None
    write: Literal['pending', 'summarizing', 'saving', 'accepted', 'summary_failed',
                   'save_unconfirmed', 'skipped', 'nothing_durable', 'insufficient_time']
    notes: list[MemoryNote] = Field(max_length=5)


async def _memory_owner(session_id, user):
    from fastapi import HTTPException

    if not re.fullmatch(r'popot-(?:[a-f0-9]{16}|standalone)-[a-f0-9]{16}', session_id):
        raise HTTPException(404, UNKNOWN_TURN)
    row = await get_session_row(session_id=session_id, user_id=user.id)
    if not row or not row.dataset_id or row.user_id != user.id:
        raise HTTPException(404, UNKNOWN_TURN)
    return row, f'popot-memory:{user.id}:{row.dataset_id}:{session_id}'


@app.post('/api/v1/popot/sessions/{session_id}/memory')
async def report_memory(session_id: str, payload: MemoryProgress, user: User = _AUTHENTICATED_USER):
    from cognee.infrastructure.databases.cache.get_cache_engine import get_cache_engine
    from fastapi import HTTPException

    row, key = await _memory_owner(session_id, user)
    if row.ended_at is not None:
        raise HTTPException(409, 'Turn already closed')
    # Keep curated statements private to the turn owner, outside shared agent traces.
    await get_cache_engine().set_value(key, payload.model_dump_json(), ttl=7 * 86400)
    return {'ok': True}


async def _document_status(user, dataset_id, notes):
    import hashlib
    from cognee.infrastructure.databases.relational import get_relational_engine
    from cognee.modules.data.models.Data import Data
    from cognee.modules.ingestion.identify import content_hash_predicates
    from cognee.modules.pipelines.models.DataItemStatus import is_data_item_completed
    from sqlalchemy import select

    # Match the pinned Cognee content lookup, then verify every actual statement.
    text = '\n\n'.join(item.kind.capitalize() + ': ' + item.text.strip() for item in notes)
    digest = hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()
    async with get_relational_engine().get_async_session() as session:
        rows = await session.execute(select(Data.id, Data.external_metadata, Data.pipeline_status).where(
            *content_hash_predicates(digest, user, dataset_id)))
        for document, metadata, status in rows:
            if not isinstance(metadata, dict):
                continue
            record = (metadata.get('popot_memory') or {}).get('record') or {}
            items = record.get('memories')
            if not isinstance(items, list) or len(items) != len(notes) or not all(
                    isinstance(item, dict) and item.get('kind') == note.kind and item.get('text') == note.text
                    for item, note in zip(items, notes)):
                continue
            slot = ((status or {}).get('cognify_pipeline') or {}).get(str(dataset_id))
            return {'document': str(document), 'indexed': is_data_item_completed(slot)}
    return {}


class PassageRating(BaseModel):
    model_config = ConfigDict(extra='forbid')
    rank: int = Field(ge=1, le=20)
    id: str = Field(max_length=64)
    vote: Literal['helpful', 'unhelpful', 'clear']


@app.post('/api/v1/popot/sessions/{session_id}/memory/rating')
async def rate_passage(session_id: str, payload: PassageRating, request: Request, user: User = _AUTHENTICATED_USER):
    from cognee.infrastructure.databases.cache.get_cache_engine import get_cache_engine
    from fastapi import HTTPException
    from health import reviewable
    from health_api import store

    if not await asyncio.to_thread(_local_dashboard, request):
        raise HTTPException(404, UNKNOWN_TURN)
    row, key = await _memory_owner(session_id, user)
    raw = await get_cache_engine().get_value(key)
    if not row.ended_at or not raw:
        raise HTTPException(409, 'Turn still running or inspection expired')
    info = MemoryProgress.model_validate_json(raw).model_dump()['inspection']
    for item in reviewable(info):
        if (item['rank'], item['id']) == (payload.rank, payload.id):
            scope = (str(user.id), str(row.dataset_id), session_id)
            store.rate(*scope, item['text'], payload.vote)
            return store.ratings(*scope, [item['text']])[item['text']]
    raise HTTPException(404, 'Passage unavailable')


@app.get('/api/v1/popot/sessions/{session_id}/memory')
async def memory_progress(session_id: str, request: Request, user: User = _AUTHENTICATED_USER):
    from cognee.infrastructure.databases.cache.get_cache_engine import get_cache_engine
    from fastapi import HTTPException
    from starlette.responses import JSONResponse

    if not await asyncio.to_thread(_local_dashboard, request):
        raise HTTPException(404, UNKNOWN_TURN)
    from cognee.infrastructure.databases.relational import get_relational_engine
    from cognee.modules.data.models.Dataset import Dataset
    from sqlalchemy import select

    row, key = await _memory_owner(session_id, user)
    async with get_relational_engine().get_async_session() as session:
        project = await session.scalar(select(Dataset.name).where(Dataset.id == row.dataset_id,
                                                                  Dataset.owner_id == user.id))
    raw = await get_cache_engine().get_value(key)
    data = {'active': row.ended_at is None, 'datasetId': str(row.dataset_id), 'project': project}
    if feedback := await feedback_status(get_cache_engine(), key):
        data['feedback'] = feedback
    if raw:
        snapshot = MemoryProgress.model_validate_json(raw)
        data.update(snapshot.model_dump())
        if row.ended_at and data['inspection']:
            from health import reviewable
            from health_api import store
            info = data['inspection']
            items = reviewable(info)
            ratings = store.ratings(str(user.id), str(row.dataset_id), session_id, [r['text'] for r in items])
            for item in items:
                item['rating'] = ratings[item['text']]
                item['mentioned'] = any(call['included'] and item['id'] in call['response']
                                        for call in info['requests'])
        if snapshot.notes and snapshot.write == 'accepted':
            data.update(await _document_status(user, row.dataset_id, snapshot.notes))
    return JSONResponse(data, headers={'Cache-Control': 'no-store'})
