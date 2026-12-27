"""Rank only attributable, policy-filtered sources. Never pass a vendor prompt to AX."""
import asyncio
import hashlib
import heapq
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from threading import Lock


_PULL_REQUEST = re.compile(r'https://github\.com/[\w.-]+/[\w.-]+/pull/\d+\b', re.I | re.ASCII)
_MAX_WINDOW = 256


def _reference_hits(query, sources):
    """Match complete GitHub PR URLs in attributable records from this dataset."""
    targets = {url.lower() for url in _PULL_REQUEST.findall(query)}
    if not targets:
        return []
    matches = []
    for source in sources:
        record = source['raw']['external_metadata']['popot_memory']['record']
        refs = record.get('references')
        if isinstance(refs, list) and any(url.lower() in targets for ref in refs
                                          if isinstance(ref, str) for url in _PULL_REQUEST.findall(ref)):
            matches.append(source)
    return matches


def graph_sources(results, dataset, documents, *, distinct=True):  # NOSONAR (S3776)
    # Retrieval needs the number of evidence links before document deduplication.
    sources = []
    raw_count = 0
    for hit in results:
        if hit.get('dataset_id') != dataset:
            continue
        evidence = (hit.get('metadata') or {}).get('evidence', [])
        raw_count += len(evidence)
        for ref in evidence:
            if ref.get('dataset_id') != dataset:
                continue
            if ref.get('kind') == 'graph_node':
                key = ref.get('artifact_id')
            elif ref.get('kind') == 'segment':
                key = ref.get('data_id')
            else:
                continue
            if key in documents:
                sources.append(key)
    if not distinct:
        return [documents[key] for key in sources], raw_count
    return [documents[key] for key in dict.fromkeys(sources)]


async def _search(channel, fetch, timeout):  # NOSONAR (S7483)
    start = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            hits = await fetch()
        return hits, None, time.monotonic() - start
    except Exception as exc:
        logging.getLogger(__name__).warning('Recall %s failed (%s)', channel, type(exc).__name__)
        error = channel + ('_timeout' if isinstance(exc, TimeoutError) else '_error')
        return [], error, time.monotonic() - start


class MultilingualRanker:
    """Run one local batch at a time, even if a waiting caller times out."""
    def __init__(self):
        self.model = None
        self.lock = Lock()

    def load(self):
        from fastembed import TextEmbedding
        self.model = TextEmbedding(os.environ['AX_MULTILINGUAL_MODEL'], threads=2,
                                   cache_dir=os.environ['FASTEMBED_CACHE_PATH'],
                                   local_files_only=os.getenv('HF_HUB_OFFLINE') == '1')

    def rank(self, query, texts):
        if self.model is None or not self.lock.acquire(blocking=False):
            raise RuntimeError('Multilingual model unavailable or busy')
        try:
            question, *vectors = self.model.embed([query[:4000], *(text[:4000] for text in texts)], batch_size=8)
            similarity = {text: float(question @ vector) for text, vector in zip(texts, vectors, strict=True)}
            return sorted(texts, key=similarity.get, reverse=True)
        finally:
            self.lock.release()

    def similar_pairs(self, pool):
        """Find same-scope neighbours locally. Only the reviewer can archive a pair."""
        if self.model is None or not self.lock.acquire(blocking=False):
            return {}
        try:
            keys = list(pool)
            targets = {}
            best = {}
            for start in range(0, len(keys), 128):
                group = keys[start:start + 128]
                vectors = dict(zip(group, self.model.embed([pool[k]['text'] for k in group], batch_size=8),
                                   strict=True))
                if not targets:
                    targets = {k: vectors[k] for k in keys[:12]}
                for key, vector in targets.items():
                    scores = ((float(vector @ vec), other) for other, vec in vectors.items()
                              if other != key and pool[key]['scope'] == pool[other]['scope'])
                    best[key] = max(best.get(key, (0, '')), max(scores, default=(0, '')))
            return {key: other for key, (score, other) in best.items() if score >= .88}
        finally:
            self.lock.release()

    def neighbours(self, candidates, current):
        """Compare incoming and archived candidates against the same current knowledge."""
        if self.model is not None and self.lock.acquire(blocking=False):
            try:
                targets = list(self.model.embed(candidates, batch_size=8))
                best = [[] for _ in targets]
                for start in range(0, len(current), 128):
                    refs = list(self.model.embed(current[start:start + 128], batch_size=8))
                    for scores, target in zip(best, targets, strict=True):
                        scores.extend((float(target @ ref), -i) for i, ref in enumerate(refs, start))
                        scores[:] = heapq.nlargest(2, scores)
                return [[-index for _, index in scores] for scores in best]
            except (RuntimeError, ValueError, OSError) as exc:
                logging.getLogger(__name__).warning('Local comparison unavailable (%s)', type(exc).__name__)
            finally:
                self.lock.release()
        words = [set(text.casefold().split()) for text in current]
        return [sorted(range(len(words)), key=lambda i, query=query: len(query & words[i]), reverse=True)[:2]
                for query in (set(text.casefold().split()) for text in candidates)]


def _time_window(query, now):
    dates = re.findall(r'\b\d{4}-\d{2}-\d{2}\b', query)
    if dates:
        start, end = sorted((dates[0], dates[-1]))
        return start, end
    today = now.date()
    if re.search(r'\b(yesterday|вчера)\b', query, re.IGNORECASE):
        day = (today - timedelta(days=1)).isoformat()
        return day, day
    if re.search(r'\b(today|сегодня)\b', query, re.IGNORECASE):
        return today.isoformat(), today.isoformat()
    match = re.search(r'\b(?:last|past|последни[ех])\s+(\d{1,3})\s+(?:days?|дн[яе]й?|день)\b', query, re.IGNORECASE)
    if match and int(match[1]):
        return (today - timedelta(days=int(match[1])-1)).isoformat(), today.isoformat()
    return None


def context_factor(record, role, query, now):
    """Prefer role experience, share rules, and use recording time only for dated queries."""
    kinds = {m.get('kind') for m in record.get('memories') or [] if isinstance(m, dict)
             and isinstance(m.get('kind'), str)}
    shared = bool(kinds & {'rule', 'decision', 'constraint'})
    factor = 1.25 if shared or (role and record.get('agent_role') == role) else 1
    window = _time_window(query, now)
    if window:
        try:
            stamp = datetime.fromisoformat(str(record.get('recorded_at', '')).replace('Z', '+00:00'))
        except ValueError:
            return factor
        if stamp.tzinfo:
            day = stamp.astimezone(timezone.utc).date().isoformat()
            factor *= 1.6 if window[0] <= day <= window[1] else 0.6
    return factor


def _statements(hit, sources):
    """Only combine whole, attributable records. Never expand a filtered passage."""
    doc = (hit.get('raw') or {}).get('document_id')
    source = sources.get(doc)
    if not source or source['text'] != hit['text']:
        return None
    record = source['raw']['external_metadata']['popot_memory']['record']
    notes = record.get('memories')
    if (not record.get('project') or not record.get('references') or not isinstance(notes, list)
            or not all(isinstance(n, dict) and n.get('kind') in ('fact', 'rule', 'fix', 'failure')
                       and isinstance(n.get('text'), str) for n in notes)):
        return None
    lines = [n['kind'].capitalize() + ': ' + n['text'].strip() for n in notes]
    if '\n\n'.join(lines) != hit['text']:
        return None
    return record, lines


def _combine(left, right, parts):
    a, first = parts[0]
    b, second = parts[1]
    if (a['project'] != b['project'] or a['references'] != b['references']
            or a.get('source_blobs') != b.get('source_blobs') or not set(first).intersection(second)):
        return None
    merged = dict(zip(first + second, a['memories'] + b['memories'], strict=True))
    lines = list(merged)
    sources = [{'document': hit['raw']['document_id'], 'date': record.get('recorded_at'),
                'statements': [lines.index(line) for line in statements]}
               for hit, (record, statements) in zip((left, right), parts, strict=True)]
    record = {'project': a['project'], 'references': a['references'], 'sources': sources,
              'memories': list(merged.values()), 'source_blobs': a.get('source_blobs')}
    text = '\n\n'.join(lines)
    if len(text) + len(json.dumps(record, ensure_ascii=False)) > 3500:
        return None
    return {'text': text, 'retrieval': left.get('retrieval'),
            'raw': {'external_metadata': {'popot_memory': {'record': record}}}}


def _selected(ranked, limit, reference):  # NOSONAR (S3776)
    if not reference or len(ranked) < 2:
        return ranked[:limit]
    sources = {s['raw']['document_id']: s for s in reference[1]
               if isinstance(s, dict) and isinstance(s.get('raw'), dict) and s['raw'].get('document_id')}
    selected, parts = [], {}
    for hit in ranked:
        current = _statements(hit, sources)
        if current:
            for index, previous in parts.items():
                merged = _combine(selected[index], hit, (previous, current))
                if merged:
                    selected[index] = merged
                    del parts[index]
                    break
            else:
                if len(selected) < limit:
                    parts[len(selected)] = current
                    selected.append(hit)
        elif len(selected) < limit:
            selected.append(hit)
        if len(selected) == limit and not parts:
            break
    return selected


def _distinct(hits):
    unique = {}
    for hit in hits:
        text = (hit.get('text') or '').strip()
        if text or hit.get('status') == 'memory_warming_up':
            unique.setdefault(text, hit)
    return list(unique.values())


async def _channel_search(name, fetch, filter_hits, limit, held, budget):
    # Cognee limits raw passages or edges. Cover known exclusions in the first
    # request, then widen for multi-chunk documents inside the same budget.
    start = time.monotonic()
    target = limit + 12
    window = min(_MAX_WINDOW, target + held)
    eligible = []
    while True:
        remaining = budget - (time.monotonic() - start)
        hits, error, _ = await _search(name, lambda size=window: fetch(size), remaining)
        if error:
            break
        raw_count = len(hits)
        if name == 'graph' and isinstance(hits, tuple):
            hits, raw_count = hits
        eligible = _distinct(filter_hits(hits))
        # Many edges can resolve to the same document, even on a full page.
        more = raw_count >= window or (name == 'graph' and len(eligible) < len(hits))
        if len(eligible) >= limit or not more or window == _MAX_WINDOW:
            break
        window = min(_MAX_WINDOW, window * 2)
    return eligible[:target], error, time.monotonic() - start


async def retrieve(mode, limit, chunks, graph, filter_hits, *, seconds=10, observe=None, weights=None,  # NOSONAR (S3776)
                   rerank=None, lexical=None, adjust=None, held=0, reference=None):
    deadline = time.monotonic() + seconds
    channels = {'CHUNKS': [('chunks', chunks)], 'GRAPH_COMPLETION': [('graph', graph)],
                'HYBRID': [('chunks', chunks), ('graph', graph)]}[mode]
    if mode == 'HYBRID' and lexical:
        channels.append(('lexical', lexical))
    results = await asyncio.gather(*(_channel_search(name, fetch, filter_hits, limit, held, seconds)
                                     for name, fetch in channels))
    # Reciprocal rank fusion. The short lists have incompatible raw scores.
    # Preserve chunk order on ties and count each text only once per channel.
    candidates, scores = {}, {}
    warming = fallback = None
    referenced = set()
    for (name, _), (hits, error, elapsed) in zip(channels, results):
        if name == 'lexical':
            query, sources = reference or ('', ())
            matches = _distinct(filter_hits(_reference_hits(query, sources)))
            referenced = {hit['text'].strip() for hit in matches}
            hits = matches + hits
        seen = set()
        for hit in hits:
            if hit.get('source') == 'system':
                if hit.get('status') == 'memory_warming_up':
                    warming = hit
                continue
            text = (hit.get('text') or '').strip()
            if not text or text in seen:
                continue
            seen.add(text)
            if text in candidates:
                previous = candidates[text]['retrieval']
                if name == 'graph':
                    combined = 'both'
                elif previous == 'both':
                    combined = 'all'
                else:
                    combined = previous + '+lexical'
                candidates[text]['retrieval'] = combined
            else:
                candidates[text] = {**hit, 'retrieval': name}
            scores[text] = scores.get(text, 0) + 1 / (1 + len(seen))
        if observe:
            observe(name, elapsed, len(seen), bool(error))
        if mode == 'HYBRID' and not seen and (error or (name != 'lexical' and not fallback)):
            fallback = error or name + '_empty'
    if not scores and all(error for _, error, _ in results):
        raise RuntimeError('No memory search completed')
    if adjust and scores:
        factors, error, elapsed = await _search('index', lambda: adjust(candidates),
                                                min(2, deadline - time.monotonic()))
        if observe:
            observe('index', elapsed, len(factors), bool(error))
        if not error:
            for text in scores:
                scores[text] *= factors.get(text, 1)
    if rerank and len(scores) > 1:
        order, error, elapsed = await _search('multilingual', lambda: rerank(list(scores)),
                                               min(2, deadline - time.monotonic()))
        if observe:
            observe('multilingual', elapsed, len(order), bool(error))
        if not error:
            # Use the multilingual order to break ties with the original channels.
            scores = {text: scores[text] + 1 / (1 + rank) for rank, text in enumerate(order, 1)}
    if weights:
        for text in scores:
            scores[text] *= weights.get(hashlib.sha256(text.encode()).hexdigest(), 1)
    for text in referenced:
        if text in scores:
            scores[text] *= 2
    ranked = sorted(scores, key=scores.get, reverse=True)
    ordered = [candidates[key] for key in ranked]
    selected = _selected(ordered, limit, reference if mode == 'HYBRID' else None)
    if not selected and warming:
        selected.append(warming)
    if not selected and fallback and fallback.endswith('_empty'):
        fallback = None
    return {'mode': mode, 'fallback': fallback, 'hits': selected}
