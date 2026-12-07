"""Capture the operator's observed result and safely replay current evidence."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import candidates, journal, postings, semantics, withdrawals

COLUMNS = {
    'candidates': "TEXT NOT NULL DEFAULT '[]'", 'completed': 'INTEGER NOT NULL DEFAULT 0',
    'adopted': 'TEXT', 'adopted_alias': 'TEXT', 'adopted_equipment': 'TEXT',
}


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS observation(
        case_id TEXT PRIMARY KEY, query TEXT NOT NULL, version INTEGER NOT NULL,
        signature TEXT NOT NULL, status TEXT NOT NULL, incident_sequence INTEGER NOT NULL,
        evidence_digests TEXT NOT NULL, entered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    existing = {row['name'] for row in db.execute('PRAGMA table_info(observation)')}
    for name, declaration in COLUMNS.items():
        if name not in existing:
            db.execute(f'ALTER TABLE observation ADD COLUMN {name} {declaration}')
    db.execute('''CREATE TABLE IF NOT EXISTS case_verdict(
        case_id TEXT NOT NULL REFERENCES observation(case_id), ordinal INTEGER NOT NULL,
        operator TEXT NOT NULL, verdict TEXT NOT NULL, note TEXT NOT NULL,
        checked_version INTEGER NOT NULL, checked_incidents INTEGER NOT NULL,
        checked_signature TEXT NOT NULL, assessed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(case_id,ordinal)
    ) WITHOUT ROWID''')


def live_search(db, data, version=None):
    prepared = semantics.query(data)
    current = journal.current(db) if version is None else version
    watermark = withdrawals.sequence(db)
    seen = postings.retrieve(db, current, semantics.terms(prepared))
    full, _ = withdrawals.overlay(seen, {})
    visible, held = withdrawals.overlay(seen, withdrawals.active(db, watermark))
    result = semantics.evaluate(visible, prepared)
    if held:
        reference = semantics.evaluate(full, prepared)
        if reference['outcome'] != result['outcome'] or reference['match_ids'] != result['match_ids']:
            result['outcome'] = 'evidence_withheld'
    suggestion = candidates.suggest(db, prepared, current, watermark) if not seen else candidates.empty()
    return {'version': current, 'incident_sequence': watermark, **result, 'withheld': held, **suggestion}


CANDIDATE_KEYS = candidates.SUGGESTION_KEYS


def sign(result):
    ignored = {'version', 'incident_sequence', *CANDIDATE_KEYS}
    observed = {key: value for key, value in result.items() if key not in ignored}
    return payload_hash(observed)


def fingerprint(result):
    return {row['id']: payload_hash(row) for row in result['matches'] if 'id' in row}


def capture(db, data):
    case_id = journal.identifier(data.get('case'), 'case')
    query = data.get('query')
    if not isinstance(query, dict):
        raise ValueError('query must be a JSON object')
    chosen = data.get('adopt')
    if chosen is not None:
        chosen = journal.identifier(chosen, 'adopt')
    observed = live_search(db, query)
    if observed['version'] == 0:
        raise ServiceError(409, 'unpublished', 'Publish an evidence packet before capturing a query')
    old = db.execute('SELECT * FROM observation WHERE case_id=?', (case_id,)).fetchone()
    if old:
        if json.loads(old['query']) != query:
            raise ServiceError(409, 'case_reused', 'Case identifier already binds another query')
        pending = candidates.revalidate(db, old)
        chosen = _readopt(db, old, pending, chosen)
        return {'case': case_id, 'version': old['version'], 'outcome': old['status'],
                'incident_sequence': old['incident_sequence'], 'created': False,
                'adopted': chosen, **pending}
    adopted = None
    if chosen is not None:
        if chosen not in observed['candidate_ids']:
            raise ServiceError(409, 'candidate_unavailable', 'The adopted candidate is not a current valid option')
        adopted = next(item for item in observed['candidates'] if item['id'] == chosen)
    db.execute('INSERT INTO observation(case_id,query,version,signature,status,incident_sequence,evidence_digests,'
               'candidates,completed,adopted,adopted_alias,adopted_equipment) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
               (case_id, encode(query), observed['version'], sign(observed), observed['outcome'],
                observed['incident_sequence'], encode(fingerprint(observed)), encode(observed['candidates']),
                1 if adopted else 0, adopted['id'] if adopted else None,
                adopted['alias'] if adopted else None, observed['equipment'] if adopted else None))
    result = {'case': case_id, 'version': observed['version'], 'outcome': observed['outcome'],
              'incident_sequence': observed['incident_sequence'], 'created': True,
              'adopted': adopted['id'] if adopted else None}
    return result | {key: observed[key] for key in candidates.SUGGESTION_KEYS}


def _readopt(db, row, pending, chosen):
    """Bind an adopted candidate to a case; a completed case never changes its record."""
    if row['completed']:
        if chosen is not None and chosen != row['adopted']:
            raise ServiceError(409, 'case_reused', 'A completed case cannot adopt another candidate')
        return row['adopted']
    if chosen is not None and chosen not in pending['candidate_ids']:
        raise ServiceError(409, 'candidate_unavailable', 'The adopted candidate is not a current valid option')
    if chosen is None:
        if row['adopted'] is not None and row['adopted'] not in pending['candidate_ids']:
            db.execute('UPDATE observation SET adopted=NULL,adopted_alias=NULL,adopted_equipment=NULL WHERE case_id=?',
                       (row['case_id'],))
            return None
        return row['adopted']
    if row['adopted'] is not None and chosen == row['adopted'] and not pending['candidates_invalidated']:
        return chosen
    if row['adopted'] is not None and chosen != row['adopted'] and not pending['candidates_invalidated']:
        raise ServiceError(409, 'case_reused', 'Case identifier already binds another candidate')
    adopted = next(item for item in pending['candidates'] if item['id'] == chosen)
    query = json.loads(row['query'])
    db.execute('UPDATE observation SET adopted=?,adopted_alias=?,adopted_equipment=? WHERE case_id=?',
               (adopted['id'], adopted['alias'], query['equipment'], row['case_id']))
    return adopted['id']


def load(db, data):
    case_id = journal.identifier(data.get('case'), 'case')
    row = db.execute('SELECT * FROM observation WHERE case_id=?', (case_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'case_unknown', 'The requested observation is missing')
    return row


def replay(db, data):
    old = load(db, data)
    query = json.loads(old['query'])
    saved = json.loads(old['evidence_digests'])
    live = live_search(db, query)
    current = fingerprint(live)
    archived = live_search(db, query, old['version'])
    revalidated = candidates.revalidate(db, old)
    return {'case': old['case_id'], 'original_outcome': old['status'], 'original_version': old['version'],
            'live_outcome': live['outcome'], 'live_version': live['version'], 'incident_sequence': live['incident_sequence'],
            'result_changed': old['signature'] != sign(live), 'original_release_view': archived,
            'new_matches': sorted(current.keys() - saved.keys()), 'removed_matches': sorted(saved.keys() - current.keys()),
            'updated_matches': sorted(key for key in saved.keys() & current.keys() if saved[key] != current[key]),
            'adopted': old['adopted'], **revalidated}


def review(db, data):
    observed = load(db, data)
    reviewer = journal.identifier(data.get('operator'), 'operator')
    note = journal.text(data.get('note'), 'note', 300)
    verdict = data.get('verdict')
    if verdict not in ('confirmed', 'needs_revision', 'hold_acknowledged'):
        raise ValueError('unknown review verdict')
    expected = journal.integer(data.get('expected_version'), 1, journal.MAX_SEQUENCE, 'expected_version')
    expected_incidents = journal.integer(data.get('expected_incident_sequence'), 0, journal.MAX_SEQUENCE, 'expected_incident_sequence')
    live = live_search(db, json.loads(observed['query']))
    if (expected, expected_incidents) != (live['version'], live['incident_sequence']):
        raise ServiceError(409, 'stale_evidence', 'Review must reference the current release and incident sequence')
    if verdict == 'confirmed' and live['outcome'] != semantics.CONFIRMED:
        raise ServiceError(409, 'interpretation_unresolved', 'This result needs a disposition before confirmation')
    if verdict == 'hold_acknowledged' and live['outcome'] != 'evidence_withheld':
        raise ServiceError(409, 'no_hold', 'The active result has no applicable withdrawal')
    pending = candidates.revalidate(db, observed)
    if observed['adopted'] is not None and pending['candidates_invalidated']:
        raise ServiceError(409, 'candidates_stale', 'The adopted candidate set was invalidated by a rule change')
    if observed['adopted'] is not None and observed['adopted'] not in pending['candidate_ids']:
        raise ServiceError(409, 'candidate_unavailable', 'The adopted candidate is no longer a valid option')
    order = db.execute('SELECT COALESCE(MAX(ordinal),0)+1 FROM case_verdict WHERE case_id=?', (observed['case_id'],)).fetchone()[0]
    db.execute('INSERT INTO case_verdict(case_id,ordinal,operator,verdict,note,checked_version,checked_incidents,checked_signature) VALUES(?,?,?,?,?,?,?,?)',
               (observed['case_id'], order, reviewer, verdict, note, expected, expected_incidents, sign(live)))
    db.execute('UPDATE observation SET completed=1 WHERE case_id=?', (observed['case_id'],))
    return {'case': observed['case_id'], 'ordinal': order, 'verdict': verdict, 'outcome': live['outcome'],
            'adopted': observed['adopted'], **pending}


def timeline(db, data):
    row = load(db, data)
    after = journal.integer(data.get('after', 0), 0, journal.MAX_SEQUENCE, 'after')
    limit = journal.integer(data.get('limit', 30), 1, 100, 'limit')
    reviews = db.execute('''SELECT ordinal,operator,verdict,note,checked_version,checked_incidents,assessed_at
        FROM case_verdict WHERE case_id=? AND ordinal>? ORDER BY ordinal LIMIT ?''', (row['case_id'], after, limit + 1)).fetchall()
    return {'case': row['case_id'], 'original_outcome': row['status'], 'version': row['version'],
            'reviews': [dict(item) for item in reviews[:limit]],
            'next_after': reviews[limit - 1]['ordinal'] if len(reviews) > limit else None}


def review_queue(db, data):
    before = data.get('before')
    if before is not None:
        journal.identifier(before, 'before')
    limit = journal.integer(data.get('limit', 20), 1, 60, 'limit')
    version = journal.current(db)
    current_incidents = withdrawals.sequence(db)
    rows = db.execute('''SELECT o.case_id,o.version,o.incident_sequence,o.status,o.entered_at,
        v.verdict,v.checked_version,v.checked_incidents FROM observation AS o
        LEFT JOIN case_verdict AS v ON v.case_id=o.case_id AND v.ordinal=(
            SELECT MAX(w.ordinal) FROM case_verdict AS w WHERE w.case_id=o.case_id
        ) WHERE (? IS NULL OR o.case_id<?) AND (
            v.verdict IS NULL OR v.verdict!='confirmed' OR v.checked_version!=? OR v.checked_incidents!=?
        ) ORDER BY o.case_id DESC LIMIT ?''', (before, before, version, current_incidents, limit + 1)).fetchall()
    queued = []
    for row in rows[:limit]:
        reason = 'awaiting_operator' if row['verdict'] is None else 'review_required'
        if row['verdict'] == 'confirmed':
            reason = 'confirmation_stale'
        queued.append(dict(row, queue_reason=reason))
    return {'version': version, 'incident_sequence': current_incidents, 'cases': queued,
            'next_before': rows[limit - 1]['case_id'] if len(rows) > limit else None}
