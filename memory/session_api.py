"""Authenticated lifecycle bridge for the pinned Cognee dashboard SDK.

Upstream exposes session traces over HTTP, but lifecycle completion and external
model usage only through Python. Extend its app without changing vendor files.
"""
import asyncio
import os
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
from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field

_AUTHENTICATED_USER = Depends(get_authenticated_user)


class ToolStep(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=200, pattern=r'^[a-zA-Z0-9_.:-]+$')
    status: Literal['success', 'error']
    output_chars: int = Field(default=0, ge=0, le=100000000)
    recall_outcome: Literal['useful', 'empty', 'warming_up'] | None = None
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
    return get_session_manager(dataset_id=dataset.id)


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


@app.post('/api/v1/popot/session')
async def session_event(payload: SessionEvent, user: User = _AUTHENTICATED_USER):
    row = await get_session_row(session_id=payload.session_id, user_id=user.id)
    if row is not None and row.status in ('completed', 'failed'):
        return {'status': row.status, 'session_id': payload.session_id}
    sm = await _touch_session(payload, user)
    tool_errors = [tool.name for tool in payload.tools if tool.status == 'error']
    memory_tools = [tool for tool in payload.tools if tool.name.startswith(
        ('cognee.', 'mcp__cognee__', 'memory.'))]
    memory_errors = [tool.name for tool in memory_tools if tool.status == 'error']
    await _record_tools(sm, payload, user)
    await _record_usage(payload, user)
    await _record_lifecycle(sm, payload, user, tool_errors, memory_errors, memory_tools)
    if payload.status != 'running':
        await mark_ended(session_id=payload.session_id, user_id=user.id,
                         status=SessionStatus(payload.status))
    return {'status': payload.status, 'session_id': payload.session_id}


@app.get('/api/v1/popot/sessions/{session_id}/provider-diagnostics')
async def session_provider_diagnostics(session_id: str, user: User = _AUTHENTICATED_USER):
    from fastapi import HTTPException
    from provider_diagnostics import provider_diagnostics

    # AX uses the local Cognee service user. Other tenants may choose their own
    # session identifiers and cannot use them to inspect an AX trace.
    if user.email != 'default_user@example.com':
        raise HTTPException(404, 'AX session not found')
    row = await get_session_row(session_id=session_id, user_id=user.id)
    if row is None:
        raise HTTPException(404, 'AX session not found')
    try:
        return await asyncio.to_thread(provider_diagnostics, session_id, row.started_at,
                                       row.ended_at or row.last_activity_at, os.getenv('PHOENIX_API_KEY'))
    except (OSError, ValueError, KeyError) as exc:
        raise HTTPException(503, 'Provider diagnostics unavailable') from exc
