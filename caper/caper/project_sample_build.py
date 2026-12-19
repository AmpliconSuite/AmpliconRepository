"""Building, checking and undoing the ``project_samples`` collection (#735).

``manage.py project_samples`` runs these; see its docstring for how.
"""

import hashlib

import bson

from . import project_sample_store as store
from .project_sample_store import COUNTER, MARKER, MissingSampleRows, SaveConflict
from .project_samples import RUNS, _row_file_ids
from .project_status import TOMBSTONE_MARKER_FIELDS, is_tombstone

#: A version saved again while it is being read is read again, this often.
ATTEMPTS = 3

CONVERTED, ALREADY, NO_ROWS, CHANGING = (
    'converted', 'already converted', 'tombstone', 'kept changing')

SAME, DIFFERENT, UNCONVERTED = 'same', 'different', 'not converted'

_FIELDS = {field: 1 for field in (RUNS, MARKER, 'date', *TOMBSTONE_MARKER_FIELDS)}


def _load(projects, project_id):
    return store.primary(projects).find_one({'_id': project_id}, _FIELDS)


def convert(projects, project_id):
    """Write one version's sample documents and its marker.  Returns what happened.

    A version that has a marker is left alone, so an interrupted run is resumed
    by running it again.  It is written by the save protocol, so a save by the
    site meanwhile wins and the version is read again.  That holds only while
    the site writes both shapes: a save in ``runs`` mode changes the rows and
    leaves no trace here unless it also stamps the document's ``date``.
    """
    for _ in range(ATTEMPTS):
        doc = _load(projects, project_id)
        if doc is None or (RUNS not in doc and is_tombstone(doc)):
            return NO_ROWS
        if MARKER in doc:
            return ALREADY
        if RUNS not in doc:
            raise MissingSampleRows(f'{store.describe(doc)} has no {RUNS!r} and is '
                                    f'not a tombstone')
        try:
            # A missing `date` matches null, so this holds for a document without one.
            result = store.save(projects, {'_id': project_id, 'date': doc.get('date')},
                                doc[RUNS] or {}, {}, replacing=None)
        except SaveConflict:
            continue
        if result.matched_count:
            return CONVERTED
    return CHANGING


def compare(projects, project_id):
    """``(verdict, [what differs])`` for one version, rows against sample documents.

    Same means: the same run keys in the same order, every sample's rows
    identical as stored (compared as BSON, so types and field order count), the
    same set of GridFS files, and a marker whose counts are right.
    """
    for _ in range(ATTEMPTS):
        doc = _load(projects, project_id)
        if doc is None:
            return NO_ROWS, []
        if MARKER not in doc:
            if RUNS not in doc and is_tombstone(doc):
                left = store.primary(store.samples_of(projects)).count_documents(
                    {'project_id': project_id})
                return (DIFFERENT, [f'a tombstone with {left} sample document(s)']) if left \
                    else (NO_ROWS, [])
            return UNCONVERTED, []
        try:
            marker, found = store.read_samples(projects, doc)
        except MissingSampleRows as missing:
            return DIFFERENT, [str(missing)]
        if marker['revision'] == doc[MARKER]['revision']:
            return _differences(doc.get(RUNS), marker, found)
    return CHANGING, []


def _differences(runs, marker, found):
    if runs is None:
        return DIFFERENT, [f'the document has no {RUNS!r} to compare with']
    differ = []
    in_samples = {sample['run_key']: sample['features'] for sample in found}
    if list(runs) != list(in_samples):
        missing, extra = set(runs) - set(in_samples), set(in_samples) - set(runs)
        differ.append(f'run keys: {len(missing)} missing, {len(extra)} extra'
                      if missing or extra else 'run keys are in another order')
    rows = [key for key in runs if key in in_samples
            and bson.encode({'v': runs[key]}) != bson.encode({'v': in_samples[key]})]
    if rows:
        differ.append(f'rows of {len(rows)} sample(s), first {rows[0]!r}')
    files, sample_files = set(_row_file_ids(runs)), set(_row_file_ids(in_samples))
    if files != sample_files:
        differ.append(f'files: {len(files - sample_files)} missing, '
                      f'{len(sample_files - files)} extra')
    if [s['position'] for s in found] != list(range(len(found))):
        differ.append('positions are not 0, 1, 2, ...')
    names = [s['run_key'] for s in found
             if s['sample_name'] != store.first_sample_name(s['features'])]
    if names:
        differ.append(f'sample_name of {len(names)} sample(s), first {names[0]!r}')
    expected = store.build_marker(marker['revision'], runs)
    if marker != expected:
        differ.append(f'marker says {marker!r}, the rows say {expected!r}')
    return (DIFFERENT if differ else SAME), differ


def undo(projects):
    """Remove every marker, then the collection.  Returns how many markers went.

    In that order: the other way round, a version could for a moment name
    samples that are gone.  Run it only while the site reads ``runs``.
    """
    cleared = projects.update_many(
        {'$or': [{MARKER: {'$exists': True}}, {COUNTER: {'$exists': True}}]},
        {'$unset': {MARKER: '', COUNTER: ''}}).modified_count
    projects.database.drop_collection(store.COLLECTION)
    return cleared


def digests(projects):
    """``(project id, sha256)`` of every project document as stored, without
    the two fields this work adds.  For showing that nothing else moved."""
    for raw in store.primary(projects).find({}, {MARKER: 0, COUNTER: 0}).sort('_id', 1):
        yield raw['_id'], hashlib.sha256(bson.encode(raw)).hexdigest()
