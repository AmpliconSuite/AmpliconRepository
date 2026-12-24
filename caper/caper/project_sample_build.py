"""Building, checking and undoing the ``project_samples`` collection (#735).

``manage.py project_samples`` runs these; see its docstring for how.
"""

import hashlib

import bson

from . import project_sample_store as store
from .project_sample_store import (
    BOOKKEEPING, COUNTER, MARKER, MissingSampleRows, SaveConflict,
)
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


def _has_none_to_have(doc):
    """A tombstone: no rows, or the empty ones an edit of its fields stores."""
    return is_tombstone(doc) and not doc.get(RUNS) and MARKER not in doc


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
        if doc is None or _has_none_to_have(doc):
            return NO_ROWS
        if MARKER in doc:
            return ALREADY
        if RUNS not in doc:
            raise MissingSampleRows(f'{store.describe(doc)} has no {RUNS!r} and is '
                                    f'not a tombstone')
        try:
            # A missing `date` matches null, so this holds for a document without one.
            result = store.save(projects, {'_id': project_id, 'date': doc.get('date'),
                                           RUNS: {'$exists': True}, **store.NOT_A_TOMBSTONE},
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
    same set of GridFS files, and a marker whose counts are right.  The
    document is read again afterwards, so the verdict is about one that did not
    change meanwhile.
    """
    for _ in range(ATTEMPTS):
        doc = _load(projects, project_id)
        if doc is None:
            return NO_ROWS, []
        samples = store.primary(store.samples_of(projects))
        if is_tombstone(doc):
            left = samples.count_documents({'project_id': project_id})
            verdict = (NO_ROWS, []) if not left and _has_none_to_have(doc) else (
                DIFFERENT, [f'a tombstone with rows, a marker or samples ({left})'])
        elif MARKER not in doc:
            verdict = UNCONVERTED, []
        else:
            marker = doc[MARKER]
            found = list(samples.find({'project_id': project_id, 'revision': marker.get('revision')})
                         .sort('position', 1))
            verdict = _differences(doc.get(RUNS), marker, found)
        again = _load(projects, project_id)
        if again is not None and bson.encode(again) == bson.encode(doc):
            return verdict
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
    if len(found) != len(in_samples):
        differ.append(f'{len(found) - len(in_samples)} run key(s) stored twice')
    if bson.encode({'v': [s['position'] for s in found]}) != bson.encode(
            {'v': list(range(len(found)))}):
        differ.append('positions are not 0, 1, 2, ...')
    names = [s['run_key'] for s in found
             if bson.encode({'v': s['sample_name']})
             != bson.encode({'v': store.first_sample_name(s['features'])})]
    if names:
        differ.append(f'sample_name of {len(names)} sample(s), first {names[0]!r}')
    # Regions are on the sample documents only, so the marker's count of them
    # is checked against those.
    regions = {s['run_key']: s[store.REGIONS] for s in found if s.get(store.REGIONS)}
    expected = store.build_marker(marker['revision'], runs, regions)
    if bson.encode(marker) != bson.encode(expected):
        differ.append(f'marker says {marker!r}, the rows say {expected!r}')
    return (DIFFERENT if differ else SAME), differ


def undo(projects):
    """Remove every marker, then the collection.  Returns how many markers went.

    In that order: the other way round, a version could for a moment name
    samples that are gone.  Run it only once nothing writes sample documents:
    with the site in its default mode, restarted a few minutes ago.  A write the
    old process had already sent can still arrive after it is gone.
    """
    cleared = projects.update_many(
        {'$or': [{field: {'$exists': True}} for field in BOOKKEEPING]},
        {'$unset': dict.fromkeys(BOOKKEEPING, '')}).modified_count
    store.samples_of(projects).drop()
    if projects.count_documents({MARKER: {'$exists': True}}):
        raise RuntimeError('something saved sample documents while they were being removed; '
                           'put the site in its default mode and run this again')
    return cleared


def digests(projects):
    """``(project id, sha256)`` of every project document as stored, without
    the fields this work adds.  For showing that nothing else moved."""
    for raw in store.primary(projects).find({}, dict.fromkeys(BOOKKEEPING, 0)).sort('_id', 1):
        yield raw['_id'], hashlib.sha256(bson.encode(raw)).hexdigest()
