"""Where harmonization keeps the group registry, the seen set and human decisions.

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
"""

import hashlib
import json

from pymongo.errors import BulkWriteError

from ..utils import db_handle_primary, get_collection_handle

GROUPS_COLLECTION = 'harmonization_groups'
SEEN_COLLECTION = 'harmonization_seen'
DECISIONS_COLLECTION = 'harmonization_decisions'

groups_handle = get_collection_handle(db_handle_primary, GROUPS_COLLECTION)
seen_handle = get_collection_handle(db_handle_primary, SEEN_COLLECTION)
decisions_handle = get_collection_handle(db_handle_primary, DECISIONS_COLLECTION)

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

