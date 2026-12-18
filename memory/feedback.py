"""One bounded Cognee improvement run per eligible AX turn."""
import asyncio
import json
import logging
import os
import time

if __package__:
    from .quality_metrics import metrics
else:
    from quality_metrics import metrics

_TIMEOUT = 90
_logger = logging.getLogger(__name__)


async def _store(key, state, **details):
    from cognee.infrastructure.databases.cache.get_cache_engine import get_cache_engine

    metrics.feedback(state)
    value = json.dumps({'state': state, **details})
    await get_cache_engine().set_value(key, value, ttl=7 * 86400)


async def feedback_status(cache, key):
    raw = await cache.get_value(key + ':feedback')
    if not raw:
        return None
    status = json.loads(raw)
    if status['state'] == 'running' and time.time() - status['started'] > _TIMEOUT + 5:
        return {'state': 'unconfirmed'}
    return status


async def schedule_feedback(tasks, payload, user, dataset_id, manager):
    key = f'popot-memory:{user.id}:{dataset_id}:{payload.session_id}:feedback'
    try:
        from cognee.api.v1.remember.auto_improve_debounce import auto_improve_enabled

        if not os.getenv('LLM_API_KEY') or not manager.is_auto_feedback_enabled() or not auto_improve_enabled():
            await _store(key, 'disabled')
        elif payload.outcome != 'completed' or payload.reason in {'cancelled', 'canceled', 'user_cancelled'}:
            await _store(key, 'skipped', stage='incomplete turn')
        elif payload.memories_saved:
            await _store(key, 'skipped', stage='already captured')
        elif not any(not step.name.startswith(('memory.', 'cognee.', 'mcp__cognee__')) for step in payload.tools):
            await _store(key, 'skipped', stage='no task tools')
        else:
            await _store(key, 'running', started=time.time())
            tasks.add_task(_run_feedback, key, user, dataset_id, payload.session_id)
    except Exception as exc:
        _logger.warning('Feedback scheduling failed (%s)', type(exc).__name__)


async def _run_feedback(key, user, dataset_id, session_id):
    try:
        from cognee.api.v1.improve import improve

        async with asyncio.timeout(_TIMEOUT):
            result = await improve(dataset=dataset_id, user=user, session_ids=[session_id],
                                   review_conflicts=False, build_global_context_index=False)
        failed = next((stage for stage in result.stages if stage.status == 'errored'), None)
        extraction = result.stage('extract_agent_context')
        if failed or result.status == 'errored':
            status = {'state': 'failed', 'stage': failed.stage if failed else 'improve'}
        elif extraction and extraction.status == 'completed':
            status = {'state': 'completed', 'lessons': extraction.counts['lessons']}
            distill = result.stage('distill_sessions')
            if distill and distill.status == 'completed':
                status['documents'] = distill.counts['documents']
        else:
            status = {'state': 'skipped', 'stage': extraction.reason if extraction else 'improve'}
    except Exception as exc:
        status = {'state': 'failed', 'stage': type(exc).__name__}
    try:
        await _store(key, **status)
    except Exception as exc:
        _logger.warning('Feedback status unavailable (%s)', type(exc).__name__)
