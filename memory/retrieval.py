"""Rank only attributable, policy-filtered sources. Never pass a vendor prompt to AX."""
import asyncio
import logging
import time


def graph_sources(results, dataset, documents):
    sources = {}
    for hit in results:
        if hit.get('dataset_id') != dataset:
            continue
        for ref in (hit.get('metadata') or {}).get('evidence', []):
            if ref.get('dataset_id') != dataset:
                continue
            if ref.get('kind') == 'graph_node':
                key = ref.get('artifact_id')
            elif ref.get('kind') == 'segment':
                key = ref.get('data_id')
            else:
                continue
            if key in documents:
                sources[key] = documents[key]
    return list(sources.values())


async def _search(channel, fetch, timeout):
    start = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            hits = await fetch()
        return hits, None, time.monotonic() - start
    except Exception as exc:
        logging.getLogger(__name__).warning('Recall %s failed (%s)', channel, type(exc).__name__)
        error = channel + ('_timeout' if isinstance(exc, TimeoutError) else '_error')
        return [], error, time.monotonic() - start


async def retrieve(mode, limit, chunks, graph, filter_hits, *, timeout=10, observe=None):
    channels = {'CHUNKS': [('chunks', chunks)], 'GRAPH_COMPLETION': [('graph', graph)],
                'HYBRID': [('chunks', chunks), ('graph', graph)]}[mode]
    results = await asyncio.gather(*(_search(name, fetch, timeout) for name, fetch in channels))
    # Reciprocal rank fusion. The short lists have incompatible raw scores.
    # Preserve chunk order on ties and count each text only once per channel.
    candidates, scores = {}, {}
    warming = fallback = None
    for (name, _), (hits, error, elapsed) in zip(channels, results):
        seen = set()
        for hit in filter_hits(hits):
            if hit.get('source') == 'system':
                if hit.get('status') == 'memory_warming_up':
                    warming = hit
                continue
            text = (hit.get('text') or '').strip()
            if not text or text in seen:
                continue
            seen.add(text)
            if text in candidates:
                candidates[text]['retrieval'] = 'both'
            else:
                candidates[text] = {**hit, 'retrieval': name}
            scores[text] = scores.get(text, 0) + 1 / (1 + len(seen))
        if observe:
            observe(name, elapsed, len(seen), bool(error))
        if mode == 'HYBRID' and not seen and (error or not fallback):
            fallback = error or name + '_empty'
    if all(error for _, error, _ in results):
        raise RuntimeError('No memory search completed')
    ranked = sorted(candidates, key=scores.get, reverse=True)
    selected = [candidates[key] for key in ranked[:limit]]
    if not selected and warming:
        selected.append(warming)
    if not selected and fallback and fallback.endswith('_empty'):
        fallback = None
    return {'mode': mode, 'fallback': fallback, 'hits': selected}
