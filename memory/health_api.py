"""Owner-scoped Cognee review, with a separate read path for AX."""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from importlib import import_module
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Literal
from urllib.parse import unquote, urlsplit
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from cognee.api.v1.recall import recall
from cognee.modules.conflicts.methods import list_conflicts
from cognee.modules.data.methods.get_dataset_data import get_dataset_data
from cognee.modules.data.methods.get_datasets import get_datasets
from cognee.modules.data.methods.get_datasets_graph_counts import get_datasets_graph_counts
from cognee.modules.search.types import SearchType
from cognee.modules.users.methods import get_authenticated_user, get_default_user
from cognee.modules.users.models import User

from popot_agents.prompts import render_prompt
from popot_agents.progress import redact_text

from health import HELD, HealthStore
from retrieval import MultilingualRanker, context_factor, graph_sources, retrieve
from session_api import _local_dashboard, metrics


storage = Path(os.environ['SYSTEM_ROOT_DIRECTORY'])
storage.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = Path('/app/popot-sync/config.json')
store = HealthStore(storage / 'popot-health.sqlite',
                    local_projects=json.loads(CONFIG_PATH.read_text()).get('x-local-source-datasets', []))
logger = logging.getLogger(__name__)
DASHBOARD_ONLY = 'Dashboard only'
scan_lock = asyncio.Lock()
stats = Counter()
last_scan = 0
owner_id = None
graph_nodes = None
dataset_nodes = {}
ranker = MultilingualRanker()


async def load_ranker():
    try:
        await asyncio.to_thread(ranker.load)
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        logger.warning('Multilingual ranking unavailable (%s)', type(exc).__name__)


def source_settings():
    # The user text never determines a file path or a network target.
    env = json.loads(CONFIG_PATH.read_text())['services']['cognee']['environment']
    sources = {'memory/config.json': {k: env[k] for k in (
        'IMPROVE_AUTO_ENABLED', 'IMPROVE_REVIEW_CONFLICTS', 'AUTO_FEEDBACK',
        'TELEMETRY_DISABLED', 'EMBEDDING_PROVIDER', 'GRAPH_EXTRACTOR', 'EMBEDDING_MODEL',
        'AX_MULTILINGUAL_MODEL', 'CACHE_BACKEND', 'IMPROVE_DISTILL_MAX_BATCHES_PER_RUN') if k in env}}
    ci = Path('/app/project-workflows/ci.yml')
    if ci.is_file():
        versions = re.findall(r"""(?m)^[ \t]*python-version:[ \t]*['"]?([0-9.]+)['"]?[ \t]*$""", ci.read_text())
        if len(set(versions)) == 1:
            sources['.github/workflows/ci.yml'] = {'python-version': versions[0]}
    return sources


def document(row, project):
    meta = row.external_metadata
    note = meta.get('popot_memory') if isinstance(meta, dict) else None
    record = note.get('record') if isinstance(note, dict) else None
    record = record if isinstance(record, dict) else {}
    items = record.get('memories')
    text = ''
    if isinstance(items, list):
        text = '\n\n'.join(str(m.get('kind', 'fact')).capitalize() + ': ' + str(m.get('text', '')).strip()
                            for m in items if isinstance(m, dict))
    text = text or record.get('note') or record.get('text') or row.name
    text = str(text).strip()
    # Cognee stores the MD5 of the uploaded file. Only use matching AX
    # metadata for a replacement, never a title supplied by another uploader.
    matches = hashlib.md5(text.encode(), usedforsecurity=False).hexdigest() == row.content_hash
    attributable = matches and bool(record) and record.get('project') in (None, project)
    if record.get('project') != project or not items or not matches:
        record = {**record, 'references': []}
    return {'id': str(row.id), 'text': text, 'record': record, 'attributable': attributable}


def archived_lesson(row):
    """Only read small, hash-matched text files from the local Cognee data volume."""
    meta = row.external_metadata or {}
    nodes = meta.get('node_set') if isinstance(meta, dict) else None
    if not isinstance(nodes, list) or 'session_learnings' not in nodes:
        return None
    location = urlsplit(row.raw_data_location)
    if location.scheme != 'file' or location.netloc:
        return None
    path = Path(unquote(location.path)).resolve()
    if not path.is_relative_to(Path(os.environ['DATA_ROOT_DIRECTORY']).resolve()):
        return None
    try:
        with path.open('rb') as source:
            data = source.read(8501)
        if len(data) > 8500 or hashlib.md5(data, usedforsecurity=False).hexdigest() != row.content_hash:
            return None
        return {'raw': data.decode(), 'metadata': meta}
    except (OSError, UnicodeError):
        return None


async def load_lessons(rows, docs):
    for row, doc in zip(rows, docs, strict=True):
        if not doc['attributable']:
            lesson = await asyncio.to_thread(archived_lesson, row)
            if lesson:
                doc['lesson'] = lesson


def _note_count(metadata):
    note = metadata.get('popot_memory') if isinstance(metadata, dict) else None
    record = note.get('record') if isinstance(note, dict) else None
    if not isinstance(record, dict):
        return 0
    items = record.get('memories')
    return len(items) if isinstance(items, list) else 1


async def scan_dataset(user, dataset, *, sources=None, batches=None):  # NOSONAR (S3776)
    async with scan_lock:
        rows = await get_dataset_data(dataset.id)
        docs = [document(row, dataset.name) for row in rows]
        if sources is not None:
            for doc in docs:
                if doc['attributable']:
                    key = doc['id']
                    sources[key] = {'text': doc['text'], 'raw': {'id': key, 'document_id': key,
                        'external_metadata': {'popot_memory': {'record': doc['record']}}}}
        conflicts = {}
        if rows:
            for conflict in await list_conflicts(dataset.id, user=user):
                for fact in conflict.facts:
                    if (conflict.status == 'resolved' and not conflict.write_pending
                            and fact.id == conflict.selected_fact_id):
                        continue
                    for source in fact.sources:
                        conflicts[str(source.get('data_id'))] = conflict.attribute[:100]
        settings = source_settings() if dataset.name in store.local_projects else {}
        owner, key = str(user.id), str(dataset.id)
        report = store.scan(owner, key, dataset.name, docs, conflicts, settings)
        if sources is None and batches is None:
            report['notes'] = sum(_note_count(row.external_metadata) for row in rows)
        if batches is not None:
            await load_lessons(rows, docs)
            batch = store.curate(owner, key, docs, pool=True)
            report['jobs'] = store.enqueue(owner, key, dataset.name, docs, int(time.time()))
            report['source_dataset'] = dataset
            if report['jobs']:
                report['comparison'] = store.comparison(owner, key, dataset.name, docs)
            if batch:
                batches[key] = batch
        elif sources is None and report.get('items'):
            await load_lessons(rows, docs)
            previews = {d['id']: d['lesson']['raw'] for d in docs if d.get('lesson')}
            for item in report['items']:
                if item['id'] in previews:
                    item['text'] = redact_text(previews[item['id']])
        return report


async def scan_all(user, *, batches=None):
    reports = []
    for ds in await get_datasets(user.id):
        report = await scan_dataset(user, ds, batches=batches)
        if report['counts']:
            reports.append(report)
    return reports


async def refresh_inventory(user):  # NOSONAR (S3776)
    """Observe all datasets independently of recall, conflict review and model calls."""
    global graph_nodes, dataset_nodes
    datasets = await get_datasets(user.id)
    snapshot, links = {}, {}
    notes = 0
    for dataset in datasets:
        key = str(dataset.id)
        snapshot[key] = {}
        for row in await get_dataset_data(dataset.id):
            doc_id = str(row.id)
            snapshot[key][doc_id] = row.content_hash
            meta = row.external_metadata
            note = meta.get('popot_memory') if isinstance(meta, dict) else None
            if not isinstance(note, dict):
                continue
            notes += _note_count(meta)
            source = note.get('replaces_document_id')
            if isinstance(source, str):
                links[key, doc_id] = source
    store.inventory(str(user.id), snapshot, notes, links)
    graph_nodes = None
    counts = await get_datasets_graph_counts(datasets)
    # Cognee returns a placeholder zero on a failed lookup for an indexed dataset.
    dataset_nodes = {str(ds.id): (c.num_nodes if (c := counts.get(ds.id)) is not None and
                     (c.pipeline_run_id is None or c.computed_at is not None) else None) for ds in datasets}
    if None not in dataset_nodes.values():
        graph_nodes = sum(dataset_nodes.values())


async def inventory_loop():
    global owner_id, graph_nodes, dataset_nodes
    while True:
        try:
            async with asyncio.timeout(45):
                user = await get_default_user()
                if user:
                    owner_id = str(user.id)
                    await refresh_inventory(user)
        except Exception as exc:
            graph_nodes = None
            dataset_nodes = {}
            stats['inventory_errors'] += 1
            logger.warning('Memory inventory failed (%s)', type(exc).__name__)
        await asyncio.sleep(60)


def limit_vendor_review():
    # Cognee can split a failed batch and retry each half.
    # Limit at its single prompt boundary so even a split consumes the same quota.
    reviewer = import_module('cognee.tasks.memify.review_conflicts.review_entities')
    ask = reviewer._ask_llm

    async def bounded(prompt, system_prompt):
        if not store.reserve_review(int(time.time())):
            stats['deferred'] += 1
            raise RuntimeError('Daily conflict review limit reached')
        stats['prompts'] += 1
        return await ask(prompt, system_prompt)

    reviewer._ask_llm = bounded


class CoveragePair(BaseModel):
    redundant: str
    retained: str


class Curation(BaseModel):
    pairs: list[CoveragePair]


class CleanupDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str
    action: Literal['delete', 'restore', 'update', 'ask']
    reason: str = Field(min_length=1, max_length=240)
    keep: list[int] = Field(strict=True)


class CleanupReview(BaseModel):
    decisions: list[CleanupDecision]


def reserve_memory():
    limit = int(os.getenv('AX_MEMORY_REVIEW_CALLS', '4'))
    return store.reserve_memory_call(int(time.time()), min(4, limit))


async def semantic_batch(pool):
    try:
        pairs = await asyncio.to_thread(ranker.similar_pairs, pool) if os.getenv('AX_MULTILINGUAL_MODEL') else {}
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning('Memory neighbours unavailable (%s)', type(exc).__name__)
        pairs = {}
    keys = list(dict.fromkeys([*list(pool)[:12], *pairs.values(), *pool]))[:24]
    batch = {key: pool[key] for key in keys}
    for key, other in pairs.items():
        batch[key]['similar_to'] = other
    return batch


def backup_document(job, dataset, doc):
    from reindex import memory_document, save_archive

    lesson = doc.get('lesson')
    record = doc['record'] if not lesson else {'project': dataset.name, 'note': lesson['raw'].strip(),
                                                'source': 'session_learnings'}
    data = json.dumps(record, ensure_ascii=False)
    text, _ = memory_document(data, dataset.name)
    if text != (lesson['raw'].strip() if lesson else doc['text']) or len(data.encode()) > 100000:
        raise ValueError('Record cannot be restored')
    path = storage / 'memory-backups' / f"{job['revision']}-{job['digest']}.json"
    archive = {'version': 1, 'datasets': [{'id': str(dataset.id), 'name': dataset.name,
               'documents': [{'row': {'id': doc['id']}, 'text': data, 'deleted': True}]}]}
    if lesson:
        archive['original_lesson'] = lesson
    if not path.exists():
        save_archive(path, archive)
    if json.loads(path.read_text()) != archive:
        raise ValueError('Memory backup verification failed')
    return path.name


async def purge(user, dataset, job):
    from cognee import datasets

    owner, key = str(user.id), str(dataset.id)
    async with scan_lock:
        rows = await get_dataset_data(dataset.id)
        row = next((r for r in rows if str(r.id) == job['doc']['id']), None)
        if row is None:
            return
        doc = document(row, dataset.name)
        if job['doc'].get('lesson'):
            await load_lessons([row], [doc])
        if not store.authorized(owner, key, job, doc):
            return
        backup = await asyncio.to_thread(backup_document, job, dataset, doc)
        receipt = await datasets.delete_data(dataset.id, row.id, user)
        if (receipt.get('status') != 'success' or receipt.get('data_remaining') is not False
                or str(receipt.get('data_id')) != doc['id'] or str(receipt.get('dataset_id')) != key):
            raise RuntimeError('No verified deletion receipt')
        store.purged(job['revision'], backup)


def candidate_input(job):
    doc = job['doc']
    record = doc['record']
    notes = ([{'kind': 'lesson', 'text': doc['lesson']['raw']}] if doc.get('lesson')
             else record['memories'])
    return {'final': job['state'] == 'waiting', 'cause': redact_text(job['cause']),
            'previous_reason': redact_text(job['reason']),
            'date': str(record.get('recorded_at', ''))[:40], 'archived': job['archived'],
            'notes': [{'kind': m['kind'], 'text': redact_text(m['text'])} for m in notes]}


async def comparison_input(batch, active):
    candidates = {key: candidate_input(job) for key, job in batch.items()}
    texts = [' '.join(m['text'] for m in item['notes']) for item in candidates.values()]
    if active:
        indices = await asyncio.to_thread(ranker.neighbours, texts, [d['text'] for d in active])
        for item, neighbours in zip(candidates.values(), indices, strict=True):
            item['current'] = [dict(active[i], text=redact_text(active[i]['text'])) for i in neighbours]
    return candidates


async def review_candidates(user, dataset, jobs, active):
    from cognee.infrastructure.llm.LLMGateway import LLMGateway

    if not reserve_memory():
        stats['deferred'] += 1
        return False
    batch = {job['doc']['id']: job for job in jobs}
    candidates = await comparison_input(batch, active)
    stats['prompts'] += 1
    async with asyncio.timeout(90):
        response = await LLMGateway.acreate_structured_output(
            text_input=json.dumps(candidates, ensure_ascii=False),
            system_prompt=render_prompt('memory/cleanup'), response_model=CleanupReview)
    decisions = CleanupReview.model_validate(response, strict=True).decisions
    if len(decisions) != len(batch) or {d.id for d in decisions} != batch.keys():
        raise ValueError('Unexpected review IDs')
    if any(d.keep and d.action != 'update' for d in decisions):
        raise ValueError('Unexpected note selection')
    if any(d.action == 'ask' and candidates[d.id]['final'] for d in decisions):
        raise ValueError('Expected a final review decision')
    for decision in decisions:
        job = batch[decision.id]
        accepted = store.resolve(str(user.id), str(dataset.id), job, decision.action,
                                 redact_text(decision.reason), decision.keep, int(time.time()))
        if accepted and decision.action == 'delete' and store.authorized(
                str(user.id), str(dataset.id), job, job['doc']):
            await purge(user, dataset, job)
    return True


async def review_due(user, due, reports):
    def priority(pair):
        job = pair[1]
        return (0, job['deadline']) if job['state'] == 'waiting' else (1, job['queued'])

    due.sort(key=priority)
    while due:
        dataset, first = due[0]
        active = next(r.get('comparison', []) for r in reports if r.get('source_dataset') == dataset)
        expired = first['state'] == 'waiting'
        jobs = [job for ds, job in due if ds.id == dataset.id and job['state'] == first['state']][:14]
        if not await review_candidates(user, dataset, jobs, active) or not expired:
            return
        reviewed = {job['revision'] for job in jobs}
        due = [(ds, job) for ds, job in due if job['state'] == 'waiting' and job['revision'] not in reviewed]


async def maintain_memory(user, reports, batches, now):  # NOSONAR (S3776)
    due = []
    for report in reports:
        jobs = report.get('jobs', [])
        for job in jobs:
            if job['state'] == 'approved':
                try:
                    await purge(user, report['source_dataset'], job)
                except Exception as exc:
                    stats['errors'] += 1
                    logger.warning('Memory deletion deferred (%s)', type(exc).__name__)
            elif job['state'] == 'pending' or (job['deadline'] and job['deadline'] <= now):
                due.append((report['source_dataset'], job))
    if not os.getenv('LLM_API_KEY') or os.getenv('IMPROVE_REVIEW_CONFLICTS') != 'true':
        return
    if due:
        await review_due(user, due, reports)
    elif batches:
        key, pool = next(iter(batches.items()))
        await review_memory(str(user.id), key, pool)


async def review_memory(owner, dataset, batch):
    from cognee.infrastructure.llm.LLMGateway import LLMGateway

    if not reserve_memory():
        stats['deferred'] += 1
        return
    batch = await semantic_batch(batch)
    payload = {key: {k: item[k] for k in ('date', 'scope', 'similar_to') if k in item}
               | {'text': redact_text(item['text'])} for key, item in batch.items()}
    stats['prompts'] += 1
    async with asyncio.timeout(90):
        response = await LLMGateway.acreate_structured_output(
            text_input=json.dumps(payload, ensure_ascii=False),
            system_prompt=render_prompt('memory/curation'),
            response_model=Curation)
    pairs = [(p.redundant, p.retained) for p in Curation.model_validate(response).pairs]
    stats['curated'] += store.apply_review(owner, dataset, batch, pairs)


async def scheduled_scan():  # NOSONAR (S3776)
    global last_scan, owner_id
    from cognee.api.v1.improve import improve

    user = await get_default_user()
    if not user:
        return
    owner_id = str(user.id)
    enabled = os.getenv('IMPROVE_AUTO_ENABLED') == 'true'
    batches = {}
    reports = await scan_all(user, batches=batches if enabled else None)
    last_scan = int(time.time())
    stats['scans'] += 1
    if enabled and (batches or any(r.get('jobs') for r in reports)):
        try:
            await maintain_memory(user, reports, batches, last_scan)
        except Exception as exc:
            stats['errors'] += 1
            logger.warning('Memory cleanup deferred (%s)', type(exc).__name__)
    queue = []
    disputes = []
    for report in reports:
        key = report['dataset']
        if os.getenv('IMPROVE_AUTO_ENABLED') == 'true':
            await refresh_indexes(user, UUID(key))
        disputed = any(i['status'] == 'disputed' and i['action'] == 'scan' for i in report['items'])
        version = store.pending(owner_id, key, disputed)
        if version:
            (disputes if disputed else queue).append((key, version))
    if (not (disputes or queue) or not os.getenv('LLM_API_KEY') or not enabled
            or os.getenv('IMPROVE_REVIEW_CONFLICTS') != 'true'):
        return
    if not store.budget_available(last_scan):
        stats['deferred'] += 1
        return
    key, version = (disputes or queue)[0]
    status = 'failed'
    try:
        async with asyncio.timeout(90):
            result = await improve(dataset=UUID(key), user=user, session_ids=[],
                                   review_conflicts=True, build_global_context_index=False)
        stage = result.stage('review_conflicts')
        if stage and stage.status == 'completed':
            status = 'partial' if any(stage.counts.get(k) for k in ('entities_failed','entities_skipped')) else 'completed'
        elif stage and stage.status == 'skipped':
            status = 'skipped'
    finally:
        store.finish(owner_id, key, version, status)
        stats[status] += 1


async def refresh_indexes(user, dataset):
    """Rebuild from the whole project. A turn's own lessons must not displace earlier turns."""
    from cognee.api.v1.improve import improve
    from cognee.exceptions import CogneeApiError
    from cognee.modules.truth_subspace.build import build_truth_subspace

    disabled = set(os.getenv('IMPROVE_STAGES_DISABLED', '').split(','))
    for stage in ('global_context_index', 'build_truth_subspace'):
        if stage in disabled:
            continue
        try:
            async with asyncio.timeout(90):
                if stage == 'global_context_index':
                    result = await improve(dataset=dataset, user=user, session_ids=[], review_conflicts=False,
                                           build_global_context_index=True)
                    outcome = result.stage(stage)
                    status = outcome.status if outcome else 'skipped'
                else:
                    result = await build_truth_subspace(dataset=dataset, session_ids=None, user=user)
                    status = result['status']
                    if status == 'completed' and not result.get('anchors'):
                        status = 'skipped'
        except (CogneeApiError, OSError, RuntimeError, ValueError) as exc:
            logger.warning('Memory index %s failed (%s)', stage, type(exc).__name__)
            status = 'errored'
        metrics.add(f'index_build_total{{stage="{stage}",status="{status}"}}')


async def periodic():
    while True:
        try:
            await scheduled_scan()
        except Exception as exc:
            stats['errors'] += 1
            logger.warning('Memory health scan failed (%s)', type(exc).__name__)
        await asyncio.sleep(6 * 3600)


def health_metrics():
    graph = '' if graph_nodes is None else f'popot_health_graph_nodes {graph_nodes}\n'
    return (store.metrics(owner_id) + graph + f'popot_health_last_scan_seconds {last_scan}\n' +
            f'popot_health_inventory_errors_total {stats["inventory_errors"]}\n' +
            ''.join(f'popot_health_events_total{{event="{k}"}} {stats[k]}\n' for k in (
                'scans','prompts','curated','deferred','completed','partial','skipped','failed','errors','filtered')))


class Search(BaseModel):
    model_config = ConfigDict(extra='forbid')
    query: str = Field(min_length=1, max_length=100000)
    role: str | None = Field(default=None, pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    datasets: list[str] = Field(min_length=1, max_length=1)
    search_type: Literal['CHUNKS', 'GRAPH_COMPLETION', 'HYBRID']
    top_k: int = Field(ge=1, le=20)
    details: bool = False
    budget_seconds: float = Field(default=30, gt=0, le=120)


class Decision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    dataset: UUID
    document: UUID
    revision: int = Field(gt=0)
    action: Literal['verify','archive','hold','undo','keep','approve_delete']


def install(app):  # NOSONAR (S3776)
    limit_vendor_review()
    lifespan = app.router.lifespan_context
    code_state = storage / 'popot-code-index.json'

    @asynccontextmanager
    async def lifespan_with_review(application):
        async with lifespan(application) as context:
            from index_code import index_loop
            tasks = [asyncio.create_task(periodic()), asyncio.create_task(inventory_loop()),
                     asyncio.create_task(index_loop(code_state))]
            if os.getenv('AX_MULTILINGUAL_MODEL'):
                tasks.append(asyncio.create_task(load_ranker()))
            try:
                yield context
            finally:
                for task in tasks:
                    task.cancel()
                for task in tasks:
                    with suppress(asyncio.CancelledError):
                        await task

    app.router.lifespan_context = lifespan_with_review

    @app.get('/api/v1/popot/code-graph')
    async def code_graph(dataset_id: UUID, query: str = '', node_id: UUID | None = None,
                         user: User = Depends(get_authenticated_user)):
        from cognee.modules.graph.methods import get_formatted_graph_data
        from index_code import dependencies

        if not (node_id or query.strip()) or len(query) > 512:
            raise HTTPException(422, 'Provide a file, symbol or graph node')
        dataset = next((d for d in await get_datasets(user.id) if d.id == dataset_id), None)
        if not dataset:
            raise HTTPException(404, 'Unknown project')
        graph = await get_formatted_graph_data(dataset.id, user)
        result = dependencies(graph, query, str(node_id) if node_id else None)
        if dataset.name == 'popot-agents' and code_state.exists() and user.id == (await get_default_user()).id:
            state = json.loads(code_state.read_bytes())
            result['indexed_at'] = state['indexed_at']
            if 'path' in result:
                result['purpose'] = state['purposes'].get(result['path'])
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    @app.post('/api/v1/popot/recall')
    async def recall_for_ax(payload: Search, user: User = Depends(get_authenticated_user)):
        started = time.monotonic()
        ds = next((d for d in await get_datasets(user.id) if d.name == payload.datasets[0]), None)
        if not ds:
            raise HTTPException(404, 'Unknown project')
        sources = {}
        report = await scan_dataset(user, ds, sources=sources)
        held = sum(report['counts'].get(status, 0) for status in HELD)
        params = {'query_text': payload.query, 'dataset_ids': [ds.id], 'user': user}
        now = datetime.now(timezone.utc)
        weights = store.weights(str(user.id), str(ds.id))
        for source in sources.values():
            record = source['raw']['external_metadata']['popot_memory']['record']
            digest = hashlib.sha256(source['text'].encode()).hexdigest()
            weights[digest] = weights.get(digest, 1) * context_factor(record, payload.role, payload.query, now)

        async def chunks(window, kind=SearchType.CHUNKS):
            hits = jsonable_encoder(await recall(query_type=kind, top_k=window, **params))
            return [hit for hit in hits if hit.get('dataset_id') == str(ds.id)
                    or hit.get('status') == 'memory_warming_up']

        async def graph(window):
            result = await recall(query_type=SearchType.GRAPH_COMPLETION, only_context=True,
                                  include_references=True, top_k=window, **params)
            return graph_sources(jsonable_encoder(result), str(ds.id), sources, distinct=False)

        def allowed(hits):
            kept = store.filter(str(user.id), str(ds.id), hits)
            metrics.candidates(len(hits), len(kept))
            stats['filtered'] += len(hits) - len(kept)
            return kept

        remaining = payload.budget_seconds - (time.monotonic() - started)
        if remaining <= 0:
            raise HTTPException(504, 'Memory search deadline exhausted')
        multilingual = (payload.search_type == 'HYBRID' and os.getenv('AX_MULTILINGUAL_MODEL')
                        and any(c.isalpha() and not c.isascii() for c in payload.query))

        async def rerank(texts):
            return await asyncio.to_thread(ranker.rank, payload.query, texts)

        async def adjust(candidates):
            from index_weights import index_factors
            return await index_factors(ds, payload.query, candidates)

        try:
            result = await retrieve(payload.search_type, payload.top_k, chunks, graph, allowed,
                                    seconds=min(remaining * 0.9, 12), observe=metrics.channel,
                                    rerank=rerank if multilingual else None,
                                    lexical=lambda window: chunks(window, SearchType.CHUNKS_LEXICAL), held=held,
                                    adjust=adjust if payload.search_type == 'HYBRID' else None,
                                    weights=weights, reference=(payload.query, sources.values()))
        except RuntimeError as exc:
            raise HTTPException(503, 'Memory search unavailable') from exc
        return result if payload.details else result['hits']

    @app.get('/api/v1/popot/memory-health/{dataset}/archived')
    async def archived(dataset: UUID, request: Request, user: User = Depends(get_authenticated_user)):
        if not await asyncio.to_thread(_local_dashboard, request):
            raise HTTPException(404, DASHBOARD_ONLY)
        project = next((ds for ds in await get_datasets(user.id) if ds.id == dataset), None)
        if not project:
            raise HTTPException(404, 'Unknown dataset')
        ids = await asyncio.to_thread(store.archived, str(user.id), str(dataset))
        headers = {'Cache-Control': 'no-store'}
        if project.name == 'popot-agents':
            headers['X-Popot-Repository'] = '1'
        return JSONResponse(ids, headers=headers)

    @app.get('/api/v1/popot/memory-health')
    async def overview(request: Request, user: User = Depends(get_authenticated_user)):
        if not await asyncio.to_thread(_local_dashboard, request):
            raise HTTPException(404, DASHBOARD_ONLY)
        projects = await scan_all(user)
        for report in projects:
            report['nodes'] = dataset_nodes.get(report['dataset'])
            report['review'] = store.review(str(user.id), report['dataset'])
            jobs = store.queue_status(str(user.id), report['dataset'])
            for item in report['items']:
                if item['id'] in jobs:
                    item['cleanup'] = jobs[item['id']]
                item['history'] = store.history(str(user.id), report['dataset'], item['id'])
            report['items'].sort(key=lambda i, jobs=jobs: jobs.get(i['id'], {}).get('deadline') or float('inf'))
        return JSONResponse({'projects': projects, 'checked': int(time.time()), 'scheduled': last_scan},
                            headers={'Cache-Control': 'no-store'})

    @app.post('/api/v1/popot/memory-health')
    async def decide(payload: Decision, request: Request, user: User = Depends(get_authenticated_user)):
        if not await asyncio.to_thread(_local_dashboard, request):
            raise HTTPException(404, DASHBOARD_ONLY)
        ds = next((d for d in await get_datasets(user.id) if d.id == payload.dataset), None)
        if not ds:
            raise HTTPException(404, 'Unknown dataset')
        await scan_dataset(user, ds)
        try:
            store.decide(str(user.id), str(ds.id), str(payload.document), payload.revision, payload.action)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {'ok': True}
