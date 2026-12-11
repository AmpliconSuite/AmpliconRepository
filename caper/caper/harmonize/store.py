"""Where harmonization keeps the group registry, the seen set, human decisions and review marks.

The only module here that writes.

``harmonization_groups`` is derived: per project, one document per review
group (field and evidence), with its samples and how they came out. It is
rewritten with the project's rows and is in ``feature_index``'s derived
registry, so a rebuild reconstructs it and the drift check measures it.

``harmonization_seen`` is authoritative and append-only: per lineage, every
sample name and group ever harmonized, with when it was first seen. It cannot
be rebuilt once a sample is removed from a project, which is why it is written
from the first phase that indexes harmonized values rather than from the phase
that first reads it (owner email, which tells an owner what is new). Nothing
here deletes from it; it is deliberately not a derived collection, so nothing
that wipes derived data wipes it.

``harmonization_decisions`` is authoritative and append-only too: per lineage,
every human decision about one sample's field, with who made it, on what basis
and when. A sample's current decision for a field is its most recent one; a
``revert`` ends it, leaving the evidence to decide again. Undo is a new decision
and nothing here deletes one, so every earlier value stays readable. Decisions
are an input to indexing, not an output: the digest folds in each lineage's
current decisions, so recording one makes the project stale until reindexed.

``harmonization_marks`` is authoritative and append-only as well: per lineage,
every review mark an admin set on the whole project, with who set it, when and
why. ``reviewed`` says an admin looked at the project's harmonized metadata as
it stood then; a sample first seen after the lineage's last ``reviewed`` mark
is unreviewed, so a rebuild, which adds nothing to the seen set, unreviews
nothing, while an added or renamed sample is unreviewed until the next mark.
``not_maintained`` records a decision not to keep the project's metadata up to
date, with a note saying why, and ``maintained`` ends it; the latest of the two
stands, and a lineage with neither is maintained. ``unused_source`` records
that better metadata for some fields is at a known place we have chosen not to
fetch for now (restricted dbGaP tables, say), so that a gap with a known,
deferred source reads apart from a gap nobody has looked into; a project may
have several, and ``unused_source_cleared`` ends one by its id. Nothing here deletes a mark,
so the history stays readable, and it is not a derived collection, so nothing
that wipes derived data wipes it. Marks are not an input to indexing: no digest
reads them, so recording one leaves the project current.
"""

import datetime
import hashlib
import json

from bson.errors import InvalidId
from bson.objectid import ObjectId
from pymongo.errors import BulkWriteError

from ..utils import db_handle_primary, get_collection_handle

GROUPS_COLLECTION = 'harmonization_groups'
SEEN_COLLECTION = 'harmonization_seen'
DECISIONS_COLLECTION = 'harmonization_decisions'
MARKS_COLLECTION = 'harmonization_marks'

groups_handle = get_collection_handle(db_handle_primary, GROUPS_COLLECTION)
seen_handle = get_collection_handle(db_handle_primary, SEEN_COLLECTION)
decisions_handle = get_collection_handle(db_handle_primary, DECISIONS_COLLECTION)
marks_handle = get_collection_handle(db_handle_primary, MARKS_COLLECTION)

# What an admin can say about a whole project: its metadata has been reviewed
# as it stands; it is not (or again is) kept up to date; better metadata for
# some fields exists at a known source we are not fetching now, or no longer.
MARK_KINDS = ('reviewed', 'not_maintained', 'maintained', 'unused_source', 'unused_source_cleared')

# A decision corrects a value or reverts the sample's earlier decision. The
# basis says what the person relied on (spec: Human decisions, Correct).
DECISION_ACTIONS = ('correct', 'revert')
DECISION_BASES = ('shown_evidence', 'publication', 'lab_records', 'other')

# Mongo's duplicate-key error. Two indexers of one lineage can race to record
# the same key; the second insert losing is the append-only set working.
DUPLICATE_KEY = 11000


def ensure_indexes():
    groups_handle.create_index([('project_id', 1), ('group_id', 1)], name='ix_project_group', unique=True)
    groups_handle.create_index([('version_chain_id', 1), ('field', 1)], name='ix_chain_field')
    seen_handle.create_index([('version_chain_id', 1), ('kind', 1), ('key', 1)],
                             name='ix_chain_kind_key', unique=True)
    decisions_handle.create_index([('version_chain_id', 1), ('sample_name', 1), ('field', 1),
                                   ('decided_at', 1)], name='ix_chain_sample_field_time')
    marks_handle.create_index([('version_chain_id', 1), ('at', 1)], name='ix_chain_at')


def replace_groups(project_id, groups, indexed_at):
    """Make the registry hold exactly *groups* for one project."""
    groups_handle.delete_many({'project_id': project_id})
    if groups:
        groups_handle.insert_many([dict(group, project_id=project_id, indexed_at=indexed_at)
                                   for group in groups])


def remove_groups(project_id):
    return groups_handle.delete_many({'project_id': project_id}).deleted_count


def stored_groups_by_project():
    """``{project_id: [(group_id, sample_count), ...]}`` over the whole registry."""
    found = {}
    for group in groups_handle.find({}, {'project_id': 1, 'group_id': 1, 'sample_count': 1}):
        found.setdefault(group['project_id'], []).append(
            {'group_id': group['group_id'], 'sample_count': group['sample_count']})
    return found


def record_seen(chain_id, project_id, sample_names, group_ids, seen_at):
    """Add the lineage's sample names and group ids not already in the seen set. Returns how many."""
    new = [{'version_chain_id': chain_id, 'kind': kind, 'key': key,
            'first_seen_at': seen_at, 'first_project_id': project_id}
           for kind, key in sorted(unseen(chain_id, sample_names, group_ids))]
    if not new:
        return 0
    try:
        return len(seen_handle.insert_many(new, ordered=False).inserted_ids)
    except BulkWriteError as error:
        errors = error.details.get('writeErrors') or []
        if any(e.get('code') != DUPLICATE_KEY for e in errors):
            raise
        return error.details.get('nInserted', 0)


def unseen(chain_id, sample_names, group_ids):
    """The ``(kind, key)`` pairs of these that the seen set lacks."""
    wanted = {('sample', name) for name in sample_names} | {('group', gid) for gid in group_ids}
    known = {(doc['kind'], doc['key'])
             for doc in seen_handle.find({'version_chain_id': chain_id}, {'kind': 1, 'key': 1})}
    return wanted - known


def record_decisions(decisions):
    """Append decision documents. Returns how many were written."""
    if not decisions:
        return 0
    return len(decisions_handle.insert_many([dict(d) for d in decisions]).inserted_ids)


def current_decisions(chain_id):
    """``{sample name: {field: decision}}``: each sample's most recent standing decision per field.

    Most recent by ``decided_at``, then by insertion order. A field whose most
    recent decision is a ``revert`` has none.
    """
    latest = {}
    for doc in decisions_handle.find({'version_chain_id': chain_id}).sort([('decided_at', 1), ('_id', 1)]):
        latest[(doc['sample_name'], doc['field'])] = doc
    current = {}
    for (sample, field), doc in latest.items():
        if doc.get('action') == 'correct':
            current.setdefault(sample, {})[field] = doc
    return current


def decisions_digest(current):
    """A hash of a lineage's standing decisions, or None when it has none.

    Part of the project digest, so a new decision or a revert makes the
    project stale; a lineage without decisions adds nothing to the digest.
    """
    if not current:
        return None
    encoded = json.dumps(sorted((sample, field, str(doc['_id']))
                                for sample, fields in current.items()
                                for field, doc in fields.items()),
                         separators=(',', ':')).encode('utf-8')
    return hashlib.sha1(encoded).hexdigest()


def mark_fields(chain_id, kind, note='', fields=None, source=None, cleared=None):
    """The kind-specific fields of a mark, checked and cleaned. Raises ValueError and writes nothing.

    A ``not_maintained`` mark needs a note. A ``unused_source`` mark needs
    *fields* (standardized field names, as the coverage report names them)
    and *source*, the text saying where the better metadata is. A
    ``unused_source_cleared`` mark needs *cleared*, the id of a standing
    ``unused_source`` mark of the same lineage.
    """
    if kind not in MARK_KINDS:
        raise ValueError(f"{kind!r} is not one of {', '.join(MARK_KINDS)}")
    extra = {'note': (note or '').strip()}
    if kind == 'not_maintained' and not extra['note']:
        raise ValueError('a not_maintained mark needs a note')
    if kind == 'unused_source':
        from .coverage import FIELDS

        names = []
        for name in fields or []:
            name = str(name).strip()
            if name and name not in names:
                names.append(name)
        if not names:
            raise ValueError('a unused_source mark needs at least one field')
        unknown = [name for name in names if name not in FIELDS]
        if unknown:
            raise ValueError(f"not a standardized field: {', '.join(unknown)}")
        extra['fields'] = names
        extra['source'] = (source or '').strip()
        if not extra['source']:
            raise ValueError('a unused_source mark needs the source')
    elif kind == 'unused_source_cleared':
        try:
            # ObjectId(None) would mint a new id rather than refuse.
            cleared = ObjectId(cleared or '')
        except (InvalidId, TypeError):
            raise ValueError(f'not a mark id: {cleared!r}')
        open_ids = {entry['mark_id'] for entry in current_marks([chain_id])[str(chain_id)]['unused_sources']}
        if str(cleared) not in open_ids:
            raise ValueError(f'{cleared} is not a standing unused_source mark of this project')
        extra['cleared'] = cleared
    return extra


def record_mark(chain_id, project_id, kind, by, note='', at=None, fields=None, source=None, cleared=None):
    """Append one review mark for a lineage. Returns the stored document.

    *chain_id* is ``indexing.chain_of(project)``, the key the seen set uses;
    *project_id* is the version the mark was set on. What each kind needs
    besides is checked by ``mark_fields``; a mark that fails is not written.
    """
    extra = mark_fields(chain_id, kind, note, fields, source, cleared)
    if not by:
        raise ValueError('a mark needs the username of who set it')
    doc = dict({'version_chain_id': str(chain_id), 'project_id': project_id, 'kind': kind,
                'at': at or datetime.datetime.utcnow(), 'by': by}, **extra)
    marks_handle.insert_one(doc)
    return doc


def current_marks(chain_ids):
    """``{chain id: state}`` for each of *chain_ids*, from the marks in force.

    ``reviewed_at`` and ``reviewed_by`` come from the lineage's last
    ``reviewed`` mark (None without one). ``maintained`` is False when the
    latest of its ``not_maintained`` and ``maintained`` marks is
    ``not_maintained``, and ``maintained_note``, ``maintained_by`` and
    ``maintained_at`` are that mark's (None without one). Latest by ``at``,
    then by insertion order. ``unused_sources`` lists the lineage's
    ``unused_source`` marks that no ``unused_source_cleared`` mark has ended,
    oldest first, each as ``{mark_id, fields, source, note, by, at}``.
    """
    states = {str(chain): {'reviewed_at': None, 'reviewed_by': None, 'maintained': True,
                           'maintained_note': None, 'maintained_by': None, 'maintained_at': None,
                           'unused_sources': []}
              for chain in chain_ids}
    if not states:
        return states
    cleared = set()
    for doc in marks_handle.find({'version_chain_id': {'$in': list(states)}}).sort([('at', 1), ('_id', 1)]):
        state = states[doc['version_chain_id']]
        if doc['kind'] == 'reviewed':
            state.update(reviewed_at=doc['at'], reviewed_by=doc.get('by'))
        elif doc['kind'] in ('not_maintained', 'maintained'):
            state.update(maintained=doc['kind'] == 'maintained', maintained_note=doc.get('note') or None,
                         maintained_by=doc.get('by'), maintained_at=doc['at'])
        elif doc['kind'] == 'unused_source':
            state['unused_sources'].append({'mark_id': str(doc['_id']), 'fields': doc.get('fields') or [],
                                           'source': doc.get('source'), 'note': doc.get('note') or None,
                                           'by': doc.get('by'), 'at': doc['at']})
        elif doc['kind'] == 'unused_source_cleared':
            cleared.add(str(doc.get('cleared')))
    for state in states.values():
        state['unused_sources'] = [k for k in state['unused_sources'] if k['mark_id'] not in cleared]
    return states


def sample_first_seen(chain_ids):
    """``{chain id: {sample name: first_seen_at}}`` from the seen set, for *chain_ids*."""
    found = {str(chain): {} for chain in chain_ids}
    if not found:
        return found
    for doc in seen_handle.find({'version_chain_id': {'$in': list(found)}, 'kind': 'sample'},
                                {'version_chain_id': 1, 'key': 1, 'first_seen_at': 1}):
        found[doc['version_chain_id']][doc['key']] = doc.get('first_seen_at')
    return found

