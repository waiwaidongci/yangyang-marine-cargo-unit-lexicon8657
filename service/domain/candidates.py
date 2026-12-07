"""Rank usable abbreviation candidates when a query has no exact equipment hit."""
import json

from . import postings, semantics, withdrawals

MAX_CANDIDATES = 3
EXACT_ALIAS = 0
PREFIX_ALIAS = 1
NEAR_ALIAS = 2
SIMILARITY = ('exact_alias', 'prefix', 'near_spelling')
SUGGESTION_KEYS = ('candidates', 'candidate_ids', 'candidate_note', 'candidate_pool_size',
                   'candidate_omitted', 'candidate_status')


def near_spelling(left, right):
    """True when two aliases differ by one substitution, insertion or deletion."""
    if left == right or abs(len(left) - len(right)) > 1:
        return False
    if len(left) == len(right):
        return sum(one != two for one, two in zip(left, right)) == 1
    short, long = (left, right) if len(left) < len(right) else (right, left)
    index = 0
    while index < len(short) and short[index] == long[index]:
        index += 1
    return short[index:] == long[index + 1:]


def relation(typed, alias):
    if alias == typed:
        return EXACT_ALIAS
    if len(typed) >= 2 and len(alias) >= 2 and (alias.startswith(typed) or typed.startswith(alias)):
        return PREFIX_ALIAS
    if len(typed) >= 2 and len(alias) >= 2 and near_spelling(typed, alias):
        return NEAR_ALIAS
    return None


def pool(db, version, query):
    """All published rules of the same line kind, regardless of equipment."""
    prefix = query['line_kind'] + '/'
    rows = db.execute('''SELECT DISTINCT p.record,p.packet,p.origin,p.payload
        FROM term_posting AS t JOIN published_record AS p ON p.version=t.version AND p.record=t.record
        WHERE t.version=? AND substr(t.term,1,?)=?''', (version, len(prefix), prefix))
    return postings.hits(rows)


def adoptions(db, line_kind):
    """Count how often completed queries adopted each alias and record, and which equipment."""
    aliases, records, equipment = {}, {}, set()
    rows = db.execute('SELECT query,adopted,adopted_alias,adopted_equipment FROM observation WHERE completed=1')
    for row in rows:
        query = json.loads(row['query'])
        if query.get('line_kind', 'manifest') != line_kind or not row['adopted']:
            continue
        aliases[row['adopted_alias']] = aliases.get(row['adopted_alias'], 0) + 1
        records[row['adopted']] = records.get(row['adopted'], 0) + 1
        equipment.add(row['adopted_equipment'])
    return aliases, records, equipment


def suggest(db, query, version, watermark):
    """Offer at most three usable candidates; exact aliases always rank first."""
    aliases, records, adopted_equipment = adoptions(db, query['line_kind'])
    incidents = withdrawals.active(db, watermark)
    unseen = set(semantics.EQUIPMENT) - adopted_equipment
    ranked = []
    for hit in pool(db, version, query):
        value = hit.content
        tier = relation(query['alias'], value['alias'])
        if tier is None:
            continue
        notes = incidents.get(hit.id, [])
        if any(note.effect == 'block' for note in notes):
            continue
        item = semantics.measurement(hit, [note.explanation() for note in notes], query)
        if item['reason'] is not None:
            continue
        item.update(similarity=SIMILARITY[tier], alias_adoptions=aliases.get(value['alias'], 0),
                    record_adoptions=records.get(hit.id, 0),
                    equipment_match=query['equipment'] in value['equipment'],
                    equipment_unseen=bool(unseen.intersection(value['equipment'])))
        ranked.append(item)
    ranked.sort(key=lambda item: (0 if item['similarity'] == SIMILARITY[EXACT_ALIAS] else 1,
                                  -item['alias_adoptions'], -item['record_adoptions'],
                                  SIMILARITY.index(item['similarity']),
                                  0 if item['equipment_match'] else 1, item['id']))
    selected = ranked[:MAX_CANDIDATES]
    displaced = None
    if not any(item['equipment_unseen'] for item in selected):
        newcomer = next((item for item in ranked if item['equipment_unseen']), None)
        if newcomer is not None and len(selected) < MAX_CANDIDATES:
            selected.append(newcomer)
        elif newcomer is not None:
            position = next((index for index in range(len(selected) - 1, -1, -1)
                             if selected[index]['similarity'] != SIMILARITY[EXACT_ALIAS]), None)
            if position is not None:
                displaced = selected[position]
                selected[position] = newcomer
                selected.sort(key=lambda item: (0 if item['similarity'] == SIMILARITY[EXACT_ALIAS] else 1,
                                                -item['alias_adoptions'], -item['record_adoptions'],
                                                item['id']))
    chosen = [dict(item, rank=position) for position, item in enumerate(selected, 1)]
    kept = {item['id'] for item in chosen}
    omitted = []
    for item in ranked:
        if item['id'] in kept:
            continue
        reason = ('equipment_diversity' if displaced is not None and item['id'] == displaced['id']
                  else 'slot_limit')
        omitted.append({'id': item['id'], 'alias': item['alias'], 'equipment': item['equipment'],
                        'similarity': item['similarity'], 'reason': reason})
    note = None
    if omitted:
        note = (f'Selected {len(chosen)} of {len(ranked)} usable candidates: exact alias first, then the '
                'most frequently adopted abbreviation, keeping a slot for unseen equipment.')
        if displaced is not None:
            note += f' Candidate {displaced["id"]} gave up its slot so unseen equipment could enter.'
    elif sum(item['alias_adoptions'] for item in chosen):
        note = ('Exact alias first, then the most frequently adopted abbreviation; all usable '
                'candidates fit within the three-candidate allowance.')
    return {'candidates': chosen, 'candidate_ids': [item['id'] for item in chosen], 'candidate_note': note,
            'candidate_pool_size': len(ranked), 'candidate_omitted': omitted,
            'candidate_status': 'available' if chosen else 'none'}


def empty():
    return {'candidates': [], 'candidate_ids': [], 'candidate_note': None, 'candidate_pool_size': 0,
            'candidate_omitted': [], 'candidate_status': 'none'}


MATERIAL = ('alias', 'dimension', 'basis', 'equipment', 'factor', 'maximum', 'line_kind')


def material(payload):
    if payload is None:
        return None
    value = json.loads(payload)
    return tuple(value.get(field) for field in MATERIAL)


def payload_at(db, version, record):
    row = db.execute('SELECT payload FROM published_record WHERE version=? AND record=?',
                     (version, record)).fetchone()
    return None if row is None else row['payload']


def stored(value):
    return json.loads(value) if value else []


def as_stored(saved):
    return {'candidates': saved, 'candidate_ids': [item['id'] for item in saved], 'candidate_note': None,
            'candidate_pool_size': len(saved), 'candidate_omitted': [],
            'candidate_status': 'available' if saved else 'none'}


def revalidate(db, row):
    """Compare a case's saved candidates with the live release.

    Completed cases read back the candidates stored under their case number unchanged.
    Pending cases are only invalidated when the evidence behind a saved candidate changed
    after capture (an amended upper-limit rule, or the key disappearing); they then
    receive fresh valid candidates. Cases whose saved evidence is untouched keep their set.
    """
    from . import decisions, journal

    saved = stored(row['candidates'])
    result = as_stored(saved)
    result.update(candidates_invalidated=False, changed_candidates=[], original_candidates=saved)
    if not saved or row['completed']:
        return result
    current = journal.current(db)
    if current != row['version']:
        changed = sorted(item['id'] for item in saved
                         if material(payload_at(db, row['version'], item['id']))
                         != material(payload_at(db, current, item['id'])))
        if changed:
            fresh = decisions.live_search(db, json.loads(row['query']))
            result.update({key: fresh[key] for key in SUGGESTION_KEYS})
            result.update(candidates_invalidated=True, changed_candidates=changed)
    return result
