"""Reversible document-level review decisions for the AX recall path."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
import time


HELD = {'stale', 'disputed', 'archived'}
BEGIN_IMMEDIATE = 'BEGIN IMMEDIATE'


_CLEANUP_SQL = 'SELECT * FROM cleanup WHERE revision=?'

def reviewable(info):
    if not info or not info['with_memory']:
        return []
    return [r for r in info['results'] if r['decision'] == 'selected' and r.get('text')
            and len(r['text']) == r['chars']]


def _digest(text):
    return hashlib.sha256(text.strip().encode()).hexdigest()


ASSIGNMENT = re.compile(r'\b([A-Z][A-Z0-9_]{2,63})[ \t]{0,8}=[ \t]{0,8}([\w./-]{1,128})')


def _recorded_at(record):
    try:
        date = datetime.fromisoformat(str(record.get('recorded_at', '')).replace('Z', '+00:00'))
        return date.astimezone(timezone.utc) if date.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _dated_check(record, days=30):
    date = _recorded_at(record)
    items = record.get('memories')
    return (date is not None and (datetime.now(timezone.utc) - date).days >= days and items
            and all(isinstance(m, dict) and m.get('kind') == 'check' for m in items))


def _unchanged(doc, row):
    return row and row['signature'].startswith(hashlib.sha256(doc['text'].encode()).hexdigest() + '.')


def _candidate(doc, row):
    return (row and row['action'] == 'scan' and row['status'] in {'active', 'stale'}
            and _eligible(doc, row))


def _eligible(doc, row, *, imported=False):
    record = doc['record']
    if not _unchanged(doc, row):
        return False
    if imported and doc.get('lesson'):
        return True
    trusted = record.get('task_status') in ('completed', 'partial', 'blocked')
    if not doc.get('attributable') or not record.get('project') or not (trusted or (
            imported and record.get('trust') == 'historical')):
        return False
    kinds = {'fact', 'check', 'rule', 'fix', 'failure'}
    if imported:
        kinds.update(('constraint', 'decision'))
    items = record.get('memories')
    return isinstance(items, list) and bool(items) and all(
        isinstance(m, dict) and m.get('kind') in kinds
        and isinstance(m.get('text'), str) and m['text'].strip() for m in items)


def _signature(doc, status, reason='', replacement=''):
    # Keep the text prefix for manual holds, invalidate reviews on provenance changes.
    digest = hashlib.sha256(doc['text'].encode()).hexdigest()
    record = doc['record']
    version = [status, reason, replacement, record.get('project'), record.get('references', []),
               record.get('recorded_at'), record.get('task_status'), record.get('memories')]
    if record.get('source_blobs'):
        version.append(record['source_blobs'])
    return digest + '.' + _digest(json.dumps(version, sort_keys=True))


def _fingerprint(doc):
    return _digest(json.dumps(doc, sort_keys=True))


def _needs_review(row, imported, lesson):
    return (row['revision'] in imported or (lesson and row['action'] == 'scan')
            or (row['action'] == 'archive' and row['status'] == 'archived' and row['reason'] != 'Manual review')
            or (row['action'] == 'scan' and row['status'] in ('disputed', 'stale')))


def _due(job, now):
    return job['state'] == 'pending' or (job['state'] == 'waiting' and now >= job['deadline'])


def _subset(doc, keep):
    # The model can retain original statements, never write its own instructions into recall.
    notes = doc['record'].get('memories', [])
    required = {i for i, m in enumerate(notes) if m['kind'] not in ('check', 'fact')}
    if not keep or len(keep) != len(set(keep)) or not required <= set(keep) < set(range(len(notes))):
        return None
    return '\n\n'.join(m['kind'].capitalize() + ': ' + m['text'].strip()
                         for i, m in enumerate(notes) if i in keep)


def _review_item(doc, row, scope, date):
    record = doc['record']
    protected = {_digest(m['kind'] + ':' + m['text']) for m in record['memories']
                 if m['kind'] not in ('fact', 'check')}
    return {'revision': row['revision'], 'text': doc['text'], 'scope': scope,
            'protected': protected, 'date': date.isoformat()}


def _verified(doc, sources):
    # Only replace an entire, unambiguous assertion with an explicit source.
    record = doc['record']
    refs = record.get('references')
    if not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], str):
        return None
    source = refs[0]
    value = doc['text'].removeprefix('Fact: ')
    assignment = ASSIGNMENT.fullmatch(value)
    if assignment:
        key = assignment[1]
        setting = sources.get(source, {}).get(key)
        if setting is None:
            return None
        actual = key + '=' + setting
    elif re.fullmatch(r'Python [0-9.]+ is used in CI\.?', value):
        python = sources.get(source, {}).get('python-version')
        if not python:
            return None
        actual = f'Python {python} is used in CI' + ('.' if value.endswith('.') else '')
    else:
        return None
    if actual == value or actual + '.' == value:
        return 'verified', source, ''
    return 'corrected', source, 'Fact: ' + actual


def classify(documents, conflicts, sources):
    values = defaultdict(set)
    for doc in documents:
        for key, value in ASSIGNMENT.findall(doc['text']):
            values[key].add(value.removesuffix('.') if len(value) > 1 else value)
    for doc in documents:
        keys = sorted({key for key, _ in ASSIGNMENT.findall(doc['text']) if len(values[key]) > 1})
        verified = _verified(doc, sources)
        if verified:
            yield doc, *verified
        elif doc['id'] in conflicts:
            yield doc, 'disputed', 'Cognee conflict · ' + conflicts[doc['id']], ''
        elif keys:
            yield doc, 'disputed', 'Different values for ' + ', '.join(keys[:5]), ''
        elif _dated_check(doc['record']):
            yield doc, 'stale', 'Check is at least 30 days old', ''
        else:
            yield doc, 'active', '', ''


class HealthStore:
    """Store statuses and their history outside Cognee's indexed text."""
    def __init__(self, path, *, local_projects=()):
        if not isinstance(local_projects, (list, tuple)) or not all(isinstance(p, str) and p for p in local_projects):
            raise ValueError('x-local-source-datasets must contain dataset names')
        self.local_projects = frozenset(local_projects)
        self.path = path
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS ratings (
                    owner TEXT, dataset TEXT, digest TEXT, turn TEXT, vote TEXT,
                    PRIMARY KEY(owner,dataset,digest,turn));
                CREATE TABLE IF NOT EXISTS exposures (
                    owner TEXT, dataset TEXT, digest TEXT, turn TEXT, outcome TEXT,
                    PRIMARY KEY(owner,dataset,digest,turn));
                CREATE TABLE IF NOT EXISTS reviews (
                    owner TEXT, dataset TEXT, revision INTEGER, status TEXT, at INTEGER,
                    PRIMARY KEY(owner,dataset));
                CREATE TABLE IF NOT EXISTS budget (last_call INTEGER);
                CREATE TABLE IF NOT EXISTS memory_calls (at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS cleanup (
                    revision INTEGER PRIMARY KEY, digest TEXT NOT NULL, state TEXT NOT NULL,
                    queued INTEGER NOT NULL, deadline INTEGER, reason TEXT NOT NULL DEFAULT '',
                    backup TEXT, updated INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS archive_review (revision INTEGER PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS curated (revision INTEGER PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS inventory (
                    owner TEXT PRIMARY KEY, snapshot TEXT, missing TEXT, documents INTEGER, notes INTEGER, at INTEGER,
                    created INTEGER, deleted INTEGER, replaced INTEGER, edited INTEGER);
                CREATE TABLE IF NOT EXISTS events (
                    revision INTEGER PRIMARY KEY, owner TEXT, dataset TEXT, document TEXT,
                    signature TEXT, status TEXT, reason TEXT, replacement TEXT, action TEXT, at INTEGER);
                CREATE INDEX IF NOT EXISTS health_scope ON events(owner,dataset,document,revision);
                CREATE TABLE IF NOT EXISTS current (
                    owner TEXT, dataset TEXT, document TEXT, revision INTEGER,
                    PRIMARY KEY(owner,dataset,document));
            """)

            columns = {r['name'] for r in db.execute('PRAGMA table_info(exposures)')}
            if 'matched' not in columns:
                db.execute('ALTER TABLE exposures ADD COLUMN matched INTEGER DEFAULT 0')
            if 'observed_at' not in columns:
                db.execute('ALTER TABLE exposures ADD COLUMN observed_at INTEGER')

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _current(self, db, owner, dataset):
        rows = db.execute("""SELECT e.* FROM current c JOIN events e ON e.revision=c.revision
                             WHERE c.owner=? AND c.dataset=?""", (owner, dataset))
        return {r['document']: dict(r) for r in rows}

    def _append(self, db, owner, dataset, doc, signature, status, reason, replacement, action):
        scope = (owner, dataset, doc)
        row = db.execute('INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?,?)',
                         (*scope, signature, status, reason, replacement, action, int(time.time())))
        db.execute('INSERT OR REPLACE INTO current VALUES(?,?,?,?)', (*scope, row.lastrowid))

    def _scan_doc(self, db, owner, dataset, classified, old, status, reason, replacement):
        key = classified['id']
        digest = hashlib.sha256(classified['text'].encode()).hexdigest()
        if old and old['signature'].startswith(digest + '.'):
            if old['action'] == 'hold':
                return
            if (status == 'active' and old['action'] not in ('update', 'keep')
                    and (old['status'] in {'corrected', 'verified'} or old['reason'] == 'Source requires confirmation')):
                status, reason = 'disputed', 'Source requires confirmation'
        signature = _signature(classified, status, reason, replacement)
        if old and old['signature'] == signature:
            return
        self._append(db, owner, dataset, key, signature, status, reason, replacement, 'scan')

    def scan(self, owner, dataset, project, documents, conflicts=None, sources=None):  # NOSONAR (S3776)
        with self.db() as db:
            db.execute(BEGIN_IMMEDIATE)
            previous = self._current(db, owner, dataset)
            evidence = (sources or {}) if project in self.local_projects else {}
            visible = []
            for doc in documents:
                old = previous.get(doc['id'])
                if _unchanged(doc, old) and old['status'] == 'archived':
                    previous.pop(doc['id'])
                else:
                    visible.append(doc)
            for doc, status, reason, replacement in classify(visible, conflicts or {}, evidence):
                old = previous.pop(doc['id'], None)
                self._scan_doc(db, owner, dataset, doc, old, status, reason, replacement)
            for key in previous:
                db.execute('DELETE FROM current WHERE owner=? AND dataset=? AND document=?', (owner, dataset, key))
            rows = self._current(db, owner, dataset)
            queued = {r[0] for r in db.execute("""SELECT document FROM current JOIN cleanup USING(revision)
                         WHERE owner=? AND dataset=? AND state IN ('waiting','approved')""", (owner, dataset))}
        items = [{'id': doc['id'], 'text': doc['text'][:8500 if doc['id'] in queued else 600],
                  **{k: rows[doc['id']][k] for k in ('revision','status','reason','replacement','action','at')}}
                 for doc in documents if rows[doc['id']]['status'] != 'active' or doc['id'] in queued]
        return {'dataset': dataset, 'project': project, 'items': items,
                'counts': dict(Counter(r['status'] for r in rows.values()))}

    def curate(self, owner, dataset, documents, *, pool=False):  # NOSONAR (S3776)
        """Archive unambiguous cases first. Return one bounded project for semantic review."""
        with self.db() as db:
            db.execute(BEGIN_IMMEDIATE)
            rows = self._current(db, owner, dataset)
            seen = {}
            batch = {}
            reviewed = {r[0] for r in db.execute(
                'SELECT revision FROM current JOIN curated USING(revision) WHERE owner=? AND dataset=?',
                (owner, dataset))}
            # A rescan can change the classification suffix without changing the content digest.
            reviewed_manually = {r[0] for r in db.execute("""
                SELECT c.document FROM current c JOIN events e USING(revision)
                WHERE c.owner=? AND c.dataset=? AND EXISTS (
                    SELECT 1 FROM events u
                    WHERE u.owner=c.owner AND u.dataset=c.dataset AND u.document=c.document
                      AND u.action IN ('undo', 'verify', 'keep', 'restore', 'update') AND substr(u.signature,1,64)=substr(e.signature,1,64)
                )""", (owner, dataset))}
            queued = {r[0] for r in db.execute("""SELECT document FROM current JOIN cleanup USING(revision)
                         WHERE owner=? AND dataset=? AND state IN ('waiting','approved','pending')""", (owner, dataset))}
            candidates = {d['id']: d for d in documents if d['id'] not in queued and (
                _candidate(d, rows.get(d['id'])) or
                (d['id'] in reviewed_manually and rows[d['id']]['status'] in ('active', 'verified')
                 and _eligible(d, rows[d['id']])))}
            dates = ((_recorded_at(doc['record']), key) for key, doc in candidates.items())
            # Compare against kept knowledge first, even when the new copy is newer.
            order = ((key in reviewed_manually, date, key) for date, key in dates if date is not None)
            for retained, date, key in sorted(order, reverse=True):
                doc = candidates[key]
                record = doc['record']
                row = rows[key]
                scope = _digest(json.dumps([record.get('references', []), record.get('source_blobs')], sort_keys=True))
                identity = (doc['text'], scope)
                if not retained and _dated_check(record, 7):
                    reason = 'Check at least seven days old'
                elif not retained and identity in seen and row['revision'] > seen[identity]:
                    reason = 'Duplicate document'
                else:
                    # Undo restores both existing copies. Only archive later duplicates.
                    seen[identity] = row['revision'] if row['action'] == 'undo' else 0
                    if len(doc['text']) <= 2500 and not record.get('curated_from'):
                        batch[key] = _review_item(doc, row, scope, date)
                        batch[key]['retained'] = retained
                    continue
                self._append(db, owner, dataset, key, row['signature'], 'archived', reason, '', 'archive')
        fresh = [k for k in batch if not batch[k]['retained'] and batch[k]['revision'] not in reviewed]
        if not fresh or len(batch) < 2:
            return {}
        if pool:
            keys = dict.fromkeys([*fresh[:12], *batch])
            return {k: batch[k] for k in keys}
        keys = fresh[:12] + [k for k in batch if k not in fresh[:12]][:12]
        return {k: batch[k] for k in keys}

    def apply_review(self, owner, dataset, batch, pairs):
        """Only hide a whole document if the retained version is still present."""
        drops = dict(pairs)
        if (len(drops) != len(pairs) or set(drops).intersection(drops.values())
                or not (set(drops) | set(drops.values())).issubset(batch.keys())):
            return 0
        with self.db() as db:
            db.execute(BEGIN_IMMEDIATE)
            rows = self._current(db, owner, dataset)
            if any(rows.get(k, {}).get('revision') != item['revision'] for k, item in batch.items()):
                return 0
            drops = {key: keep for key, keep in drops.items()
                     if not batch[key].get('retained') and batch[key]['scope'] == batch[keep]['scope']
                     and batch[key]['date'] <= batch[keep]['date']
                     and batch[key]['protected'] <= batch[keep]['protected']}
            for key, keep in drops.items():
                self._append(db, owner, dataset, key, rows[key]['signature'], 'archived',
                             'Covered or superseded by ' + keep, '', 'archive')
            db.executemany('INSERT OR IGNORE INTO curated VALUES(?)', [(b['revision'],) for b in batch.values()])
        return len(drops)

    def archived(self, owner, dataset):
        with self.db() as db:
            return [doc for doc, row in self._current(db, owner, dataset).items()
                    if row['status'] == 'archived']

    def history(self, owner, dataset, doc):
        with self.db() as db:
            return [dict(row) for row in db.execute(
                'SELECT revision,status,reason,replacement,action,at FROM events '
                'WHERE owner=? AND dataset=? AND document=? ORDER BY revision DESC LIMIT 20',
                (owner, dataset, doc))]

    def reserve_memory_call(self, now, limit):
        with self.db() as db:
            db.execute(BEGIN_IMMEDIATE)
            db.execute('DELETE FROM memory_calls WHERE at<=?', (now - 86400,))
            if db.execute('SELECT count(*) FROM memory_calls').fetchone()[0] >= limit:
                return False
            db.execute('INSERT INTO memory_calls VALUES(?)', (now,))
            return True

    def include_existing(self, owner):
        """Opt in a snapshot for initial curation. Future revisions follow the seven-day policy."""
        with self.db() as db:
            return db.execute("""INSERT OR IGNORE INTO archive_review
                SELECT revision FROM current JOIN events USING(owner,dataset,document,revision)
                WHERE owner=? AND ((action='archive' AND status='archived' AND reason='Manual review')
                                    OR (action='scan' AND status='active'))""",
                (owner,)).rowcount

    def comparison(self, owner, dataset, project, documents):
        """Only show the reviewer current, attributable AX notes in the same project."""
        with self.db() as db:
            rows = self._current(db, owner, dataset)
        reviewing = self.queue_status(owner, dataset)
        active = []
        for doc in documents:
            row = rows.get(doc['id'])
            if (not row or doc['id'] in reviewing or row['status'] in HELD
                    or not _eligible(doc, row, imported=True) or doc['record'].get('project') != project):
                continue
            active.append({'text': (row['replacement'] or doc['text'])[:2500],
                           'date': str(doc['record'].get('recorded_at', ''))[:40]})
        return sorted(active, key=lambda item: item['date'], reverse=True)

    def enqueue(self, owner, dataset, project, documents, now):  # NOSONAR (S3776)
        """Keep the deadline attached to the exact version the user was shown."""
        with self.db() as db:
            db.execute(BEGIN_IMMEDIATE)
            rows = self._current(db, owner, dataset)
            imported = {r[0] for r in db.execute('SELECT revision FROM archive_review JOIN current USING(revision) '
                                                  'WHERE owner=? AND dataset=?', (owner, dataset))}
            # A restored legacy lesson can acquire a new scan revision with identical content.
            retained = {r[0] for r in db.execute("""
                SELECT digest FROM cleanup JOIN events USING(revision)
                WHERE owner=? AND dataset=? AND state IN ('keep','restore')""", (owner, dataset))}
            jobs = []
            for doc in documents:
                row = rows.get(doc['id'])
                lesson = bool(doc.get('lesson'))
                if not row or not _needs_review(row, imported, lesson):
                    continue
                legacy = row['revision'] in imported
                if not _eligible(doc, row, imported=legacy or lesson):
                    continue
                if (not lesson and doc['record'].get('project') != project) or len(doc['text']) > 8500:
                    continue
                revision = row['revision']
                digest = _fingerprint(doc)
                if lesson and row['status'] == 'active' and digest in retained:
                    continue
                db.execute("""INSERT OR IGNORE INTO cleanup(revision,digest,state,queued,updated)
                              VALUES(?,?,'pending',?,?)""", (revision, digest, now, now))
                job = db.execute(_CLEANUP_SQL, (revision,)).fetchone()
                if job['digest'] == digest and job['state'] in ('pending', 'waiting', 'approved'):
                    jobs.append({**dict(job), 'doc': doc, 'cause': row['reason'], 'archived': row['status'] == 'archived', 'legacy': legacy})
            return jobs

    def queue_status(self, owner, dataset):
        with self.db() as db:
            return {r['document']: dict(r) for r in db.execute("""
                SELECT document,state,queued,deadline,reason FROM current JOIN cleanup USING(revision)
                WHERE owner=? AND dataset=? AND state IN ('pending','waiting','approved')
                ORDER BY deadline IS NULL,deadline,queued""", (owner, dataset))}

    def resolve(self, owner, dataset, job, action, reason, keep, now):  # NOSONAR (S3776)
        """Reject replies to a superseded request, including a concurrent user decision."""
        doc = job['doc']
        revision = job['revision']
        with self.db() as db:
            db.execute(BEGIN_IMMEDIATE)
            row = self._current(db, owner, dataset).get(doc['id'])
            live = db.execute(_CLEANUP_SQL, (revision,)).fetchone()
            if (not row or row['revision'] != revision or not live or live['digest'] != _fingerprint(doc)
                    or live['state'] != job['state'] or not _due(live, now)):
                return False
            if action == 'delete' and live['state'] == 'pending':
                action = 'ask'
            if action == 'ask' and live['state'] == 'pending':
                db.execute("""UPDATE cleanup SET state='waiting',deadline=?,reason=?,updated=?
                              WHERE revision=?""", (now + 7 * 86400, reason, now, revision))
            elif action == 'delete':
                db.execute("UPDATE cleanup SET state='approved',reason=?,updated=? WHERE revision=?",
                           (reason, now, revision))
            elif action in ('update', 'restore'):
                replacement = _subset(doc, keep) if action == 'update' else ''
                if replacement is None:
                    return False
                if action == 'restore' and row['status'] == 'active':
                    db.execute('INSERT OR IGNORE INTO curated VALUES(?)', (revision,))
                else:
                    signature = _signature(doc, 'active') if row['status'] == 'archived' else row['signature']
                    self._append(db, owner, dataset, doc['id'], signature,
                                 'corrected' if replacement else 'active', reason, replacement, action)
                db.execute('UPDATE cleanup SET state=?,reason=?,updated=? WHERE revision=?',
                           (action, reason, now, revision))
            else:
                return False
            return True

    def authorized(self, owner, dataset, job, doc):
        with self.db() as db:
            return bool(db.execute("""SELECT 1 FROM current JOIN cleanup USING(revision)
                WHERE owner=? AND dataset=? AND document=? AND revision=? AND digest=? AND state='approved'""",
                (owner, dataset, doc['id'], job['revision'], _fingerprint(doc))).fetchone())

    def purged(self, revision, backup):
        with self.db() as db:
            db.execute("""UPDATE cleanup SET state='purged',backup=?,updated=?
                          WHERE revision=? AND state='approved'""", (backup, int(time.time()), revision))
            db.execute("DELETE FROM current WHERE revision=? AND EXISTS "
                       "(SELECT 1 FROM cleanup WHERE revision=? AND state='purged')", (revision, revision))

    def decide(self, owner, dataset, doc, revision, action):  # NOSONAR (S3776)
        with self.db() as db:
            db.execute(BEGIN_IMMEDIATE)
            row = self._current(db, owner, dataset).get(doc)
            if not row or row['revision'] != revision:
                raise ValueError('Review changed. Refresh first.')
            job = db.execute(_CLEANUP_SQL, (revision,)).fetchone()
            now = int(time.time())
            if job and job['state'] == 'approved':
                raise ValueError('Deletion already approved')
            if job and job['state'] == 'waiting' and action not in ('keep', 'approve_delete'):
                raise ValueError('Use the pending deletion review')
            if action in ('keep', 'approve_delete'):
                if not job or job['state'] != 'waiting' or now >= job['deadline']:
                    raise ValueError('Review window closed. Refresh first.')
                db.execute('UPDATE cleanup SET state=?,reason=?,updated=? WHERE revision=?',
                           ('approved' if action == 'approve_delete' else 'keep', 'User decision', now, revision))
                if action == 'approve_delete':
                    return
            replacement = ''
            if action == 'keep':
                status, reason = 'active', 'User decision'
            elif action == 'undo':
                prior = db.execute('SELECT * FROM events WHERE owner=? AND dataset=? AND document=? '
                                   'AND signature=? AND revision<? ORDER BY revision DESC LIMIT 1',
                                   (owner,dataset,doc,row['signature'],revision)).fetchone()
                if not prior:
                    raise ValueError('No previous decision for this version')
                status, reason, replacement = prior['status'], prior['reason'], prior['replacement']
            elif action in ('verify','archive','hold'):
                status = {'verify':'verified','archive':'archived','hold':'disputed'}[action]
                reason = 'Manual review'
            else:
                raise ValueError('Unknown action')
            self._append(db, owner, dataset, doc, row['signature'], status, reason, replacement, action)

    def observe_turn(self, owner, dataset, turn, info, outcome):
        # A failed task can still have used correct information. Count exposures
        # separately and never turn the overall outcome into a passage rating.
        with self.db() as db:
            db.executemany('INSERT OR IGNORE INTO exposures VALUES(?,?,?,?,?,?,?)',
                           [(owner, dataset, _digest(item['text']), turn, outcome,
                             int(item.get('action_match') in ('read_file', 'run_checks')), int(time.time()))
                            for item in reviewable(info)])

    def rate(self, owner, dataset, turn, text, vote):
        key = (owner, dataset, _digest(text), turn)
        with self.db() as db:
            if vote == 'clear':
                db.execute('DELETE FROM ratings WHERE owner=? AND dataset=? AND digest=? AND turn=?', key)
            elif vote in ('helpful', 'unhelpful'):
                db.execute('INSERT OR REPLACE INTO ratings VALUES(?,?,?,?,?)', (*key, vote))
            else:
                raise ValueError('Unknown rating')

    def ratings(self, owner, dataset, turn, texts):
        result = {}
        with self.db() as db:
            for text in texts:
                row = db.execute("""SELECT count(*) FILTER(WHERE vote='helpful') helpful,
                    count(*) FILTER(WHERE vote='unhelpful') unhelpful,
                    max(CASE WHEN turn=? THEN vote END) vote FROM ratings
                    WHERE owner=? AND dataset=? AND digest=?""", (turn, owner, dataset, _digest(text)))
                result[text] = dict(row.fetchone())
                result[text]['outcomes'] = dict(db.execute(
                    'SELECT outcome, count(*) FROM exposures WHERE owner=? AND dataset=? AND digest=? GROUP BY outcome',
                    (owner, dataset, _digest(text))))
        return result

    def weights(self, owner, dataset):
        with self.db() as db:
            rows = db.execute("""SELECT digest, count(*) n,
                sum(CASE WHEN vote='helpful' THEN 1 ELSE -1 END) balance FROM ratings
                WHERE owner=? AND dataset=? GROUP BY digest""", (owner, dataset))
            # One vote moves close neighbours. Even unanimous reviews cannot
            # double or halve relevance, and never bypass the document filter.
            factors = {r['digest']: 2 ** (r['balance'] / (r['n'] + 0.5)) for r in rows if r['balance']}
            matches = db.execute("""SELECT digest, sum(matched) hits, count(*) n FROM exposures
                WHERE owner=? AND dataset=? AND outcome='completed' AND observed_at>=?
                GROUP BY digest HAVING hits>0""",
                (owner, dataset, int(time.time()) - 30 * 86400))
            for row in matches:
                factors.setdefault(row['digest'], 1 + .15 * row['hits'] / (row['n'] + 2))
            for row in self._current(db, owner, dataset).values():
                if row['status'] in ('verified', 'corrected'):
                    key = _digest(row['replacement']) if row['replacement'] else row['signature'].split('.')[0]
                    if factors.get(key, 1) >= 1:
                        factors[key] = max(factors.get(key, 1), 1.6)
        return factors

    def filter(self, owner, dataset, hits):  # NOSONAR (S3776)
        with self.db() as db:
            rows = self._current(db, owner, dataset)
        kept = []
        restricted = any(r['status'] in HELD | {'corrected'} for r in rows.values())
        replaced = set()
        for hit in hits:
            raw = hit.get('raw') or {}
            row = rows.get(str(raw.get('document_id'))) if isinstance(raw, dict) else None
            if (not row and restricted) or (row and row['status'] in HELD):
                continue
            if row and row['status'] == 'corrected':
                # Never leak the obsolete statement via another field of a raw MCP hit.
                if row['document'] in replaced:
                    continue
                replaced.add(row['document'])
                text = row['replacement']
                record = ({'trust': 'model-curated'} if row['action'] == 'update' else
                          {'references': [row['reason']], 'trust': 'source-corrected'})
                hit = {'text': text, 'raw': {'id': raw.get('id'), 'document_id': raw['document_id'],
                       'text': text, 'external_metadata': {'popot_memory': {'record': record}}}}
            kept.append(hit)
        return kept

    def inventory(self, owner, snapshot, notes, links):
        """Commit a complete owner snapshot. The first observation is a baseline."""
        with self.db() as db:
            db.execute(BEGIN_IMMEDIATE)
            old = db.execute('SELECT * FROM inventory WHERE owner=?', (owner,)).fetchone()
            previous = json.loads(old['snapshot']) if old else snapshot
            missing = {tuple(key) for key in json.loads(old['missing'])} if old else set()
            created = deleted = replaced = edited = 0
            for dataset in previous.keys() | snapshot.keys():
                before, after = previous.get(dataset, {}), snapshot.get(dataset, {})
                removed = before.keys() - after.keys()
                added = after.keys() - before.keys()
                missing.update((dataset, key) for key in removed)
                deleted += len(removed)
                created += len(added)
                edited += sum(before[key] != after[key] for key in before.keys() & after.keys())
                # Never pair unrelated additions and deletions by time or count.
                restored = {(dataset, key) for key in added} & missing
                linked = {(dataset, links[dataset, key]) for key in added
                          if (dataset, key) in links and (dataset, key) not in restored}
                matched = restored | (linked & missing)
                missing -= matched
                replaced += len(matched)
            db.execute("""INSERT INTO inventory VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(owner) DO UPDATE SET snapshot=excluded.snapshot, missing=excluded.missing,
                    documents=excluded.documents, notes=excluded.notes, at=excluded.at, created=created+excluded.created,
                    deleted=deleted+excluded.deleted, replaced=replaced+excluded.replaced,
                    edited=edited+excluded.edited""",
                (owner, json.dumps(snapshot), json.dumps(sorted(missing)), sum(map(len, snapshot.values())),
                 notes, int(time.time()),
                 created, deleted, replaced, edited))

    def inventory_metrics(self, db, owner):
        row = db.execute('SELECT documents, notes, at, created, deleted, replaced, edited '
                         'FROM inventory WHERE owner=?', (owner,)).fetchone()
        if not row:
            return ''
        return (f'popot_health_inventory_documents {row["documents"]}\n'
                f'popot_health_inventory_notes {row["notes"]}\n'
                f'popot_health_inventory_seconds {row["at"]}\n'
                f'popot_health_unreplaced_documents {row["deleted"] - row["replaced"]}\n'
                + ''.join(f'popot_health_document_changes_total{{change="{key}"}} {row[key]}\n'
                          for key in ('created', 'deleted', 'replaced', 'edited')))

    def metrics(self, owner):
        with self.db() as db:
            current = dict(db.execute('SELECT status, count(*) FROM current c JOIN events e '
                                      'ON e.revision=c.revision WHERE c.owner=? GROUP BY status', (owner,)))
            changes = dict(db.execute('SELECT status, count(*) FROM events WHERE owner=? GROUP BY status', (owner,)))
            corrections = db.execute("SELECT count(*) FROM events WHERE owner=? AND action='scan' "
                                     "AND status='corrected'", (owner,)).fetchone()[0]
            inventory = self.inventory_metrics(db, owner)
            queue = dict(db.execute('SELECT state,count(*) FROM current JOIN cleanup USING(revision) '
                                    'WHERE owner=? GROUP BY state', (owner,)))
            inventory += ''.join(f'popot_health_cleanup{{state="{state}"}} {queue.get(state, 0)}\n'
                                 for state in ('pending', 'waiting', 'approved'))
            deleted = db.execute("SELECT count(*) FROM events JOIN cleanup USING(revision) "
                                 "WHERE owner=? AND state='purged'", (owner,)).fetchone()[0]
            inventory += f'popot_health_purged_total {deleted}\n'
            votes = dict(db.execute('SELECT vote, count(*) FROM ratings WHERE owner=? GROUP BY vote', (owner,)))
        ratings = ''.join(f'popot_memory_ratings{{vote="{v}"}} {votes.get(v,0)}\n' for v in ('helpful','unhelpful'))
        return ratings + inventory + f'popot_health_corrections_total {corrections}\n' + ''.join(
            f'popot_health_documents{{status="{s}"}} {current.get(s,0)}\n'
            f'popot_health_decisions_total{{status="{s}"}} {changes.get(s,0)}\n'
            for s in ('active','verified','stale','disputed','archived','corrected'))

    def pending(self, owner, dataset, disputed):
        # Establish a baseline on installation. Existing clean projects do not
        # cause an unsolicited review of their full history.
        with self.db() as db:
            scope = (owner, dataset)
            db.execute(BEGIN_IMMEDIATE)
            version = db.execute("SELECT max(revision) FROM events WHERE owner=? AND dataset=? AND action='scan'",
                                 scope).fetchone()[0]
            if not version:
                return None
            db.execute('INSERT OR IGNORE INTO reviews VALUES(?,?,?,NULL,0)',
                       (*scope, 0 if disputed else version))
            last = db.execute('SELECT revision FROM reviews WHERE owner=? AND dataset=?', scope).fetchone()[0]
            return version if version > last else None

    def review(self, owner, dataset):
        with self.db() as db:
            row = db.execute('SELECT status,at FROM reviews WHERE owner=? AND dataset=? AND status IS NOT NULL',
                             (owner, dataset)).fetchone()
            return dict(row) if row else None

    def finish(self, owner, dataset, version, status):
        with self.db() as db:
            db.execute('INSERT OR REPLACE INTO reviews VALUES(?,?,?,?,?)',
                       (owner, dataset, version, status, int(time.time())))

    def budget_available(self, now):
        with self.db() as db:
            return not db.execute('SELECT 1 FROM budget WHERE last_call>?', (now - 86400,)).fetchone()

    def reserve_review(self, now):
        """One vendor conflict prompt per rolling day, including retries and restarts."""
        with self.db() as db:
            db.execute(BEGIN_IMMEDIATE)
            if db.execute('SELECT 1 FROM budget WHERE last_call>?', (now - 86400,)).fetchone():
                return False
            db.execute('DELETE FROM budget')
            db.execute('INSERT INTO budget VALUES(?)', (now,))
            return True
