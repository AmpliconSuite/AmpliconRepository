"""
One accessor for a project version's sample rows (#735).

A project version's feature rows live in its document, under ``runs``:
``{run key: [feature row, ...]}``.  They are moving to their own collection,
one document per sample (``docs/project-samples-design.md``).  Every reader and
writer of the rows goes through this module, so that the move changes one place
instead of seventy.

**Which shape is in use** is the ``PROJECT_SAMPLES`` environment variable, read
once at start:

``runs`` (the default)
    Rows are written to and read from ``runs``, as they always were.
``both``
    Saves write sample documents as well, in one switch with ``runs``.  Reads
    still come from ``runs``.  Set this before building the collection, so that
    no save made meanwhile is missed.
``samples``
    Saves write both.  Reads come from the sample documents, and documents are
    loaded without ``runs``.  Code that decides which files are in use asks
    both shapes and refuses to answer if they differ.
``samples_only``
    Reads as ``samples``.  Saves write only the sample documents, and remove
    ``runs`` from the version they save, so no document holds rows older than
    its samples.  A version that still has ``runs`` is checked against it as
    in ``samples`` until it is saved or ``manage.py project_samples
    strip-runs`` removes it.  ``samples`` reads a version without ``runs`` the
    same way, and writes ``runs`` back when it saves it.  ``both`` and ``runs``
    cannot read it at all, and refuse it: go back to them only after
    ``restore-runs`` (run in ``samples``) has put every version's ``runs``
    back.

A version with no marker has not been converted, and its ``runs`` are read in
every mode.  A save in ``runs`` mode removes the marker, so one that is present
always describes the stored rows and switching back and forth is safe.  Code
from before this module's marker does not do that: after running it, compare
before trusting the sample documents (``manage.py project_samples compare``).

**Missing is never empty.**  ``doc.get('runs') or {}`` reads a document that
lacks the key as a version with no samples.  For a page that is a blank
table; for the code that decides which GridFS files are still in use it is
"no files in use", and the files get deleted.  Two kinds of document can lack
the key: a tombstone, whose payload was purged on purpose, and a document that
was loaded with a projection leaving ``runs`` out.  The first has no rows; the
second has rows the caller did not fetch, and reading it as empty is the bug.
So ``rows()`` returns ``{}`` for a tombstone and, for any other document it
cannot find rows for, raises ``MissingSampleRows``.  Measured 2026-12-17,
read-only, on the primary: every project document without ``runs`` is a
tombstone -- 16 of 258 on prod, 14 of 187 on dev, 3 of 18 locally.  An empty
``runs: {}`` is legitimate and common (empty versions, failed aggregations,
upload placeholders) and reads as ``{}``.
"""

import copy
import logging
import os

from . import project_sample_store as store
from .project_sample_store import (  # noqa: F401  (part of this module's interface)
    CARRY, COLLECTION, COUNTER, FLOOR, MARKER, REGIONS, MissingSampleRows, SaveConflict,
)
from .project_status import TOMBSTONE_MARKER_FIELDS, is_tombstone
from .project_version_cleanup import iter_gridfs_file_ids

logger = logging.getLogger(__name__)


RUNS = 'runs'
"""The field the rows live in until the move.  Spelled here and nowhere else
in application code; ``tests/test_project_samples_guard.py`` enforces that."""

ONLY_RUNS, BOTH, SAMPLES, SAMPLES_ONLY = 'runs', 'both', 'samples', 'samples_only'
MODES = (ONLY_RUNS, BOTH, SAMPLES, SAMPLES_ONLY)

MODE = os.getenv('PROJECT_SAMPLES') or ONLY_RUNS
if MODE not in MODES:
    # Not a fallback: a typo read as the default would stop writing sample
    # documents while the collection is taken to be complete.
    raise ValueError(f'PROJECT_SAMPLES is {MODE!r}; expected one of {", ".join(MODES)}')



def reads_samples():
    """Whether rows are read from the sample documents (``samples`` and
    ``samples_only``)."""
    return MODE in (SAMPLES, SAMPLES_ONLY)


def writes_runs():
    """Whether saves write ``runs`` (every mode but ``samples_only``)."""
    return MODE != SAMPLES_ONLY


ROW_FIELDS = (*(() if reads_samples() else (RUNS,)), MARKER, *TOMBSTONE_MARKER_FIELDS)
"""What a projection must include for ``rows()`` to answer.

The rows alone are not enough: a tombstone has none, and without its markers
in the projection it cannot be told from a document whose rows were left out,
so ``rows()`` raises for it.  Include these, never ``RUNS`` by itself."""

WITH_ROWS = {field: 1 for field in ROW_FIELDS}
"""An inclusion projection that loads the rows; add the caller's own fields."""

WITHOUT_ROWS = {RUNS: 0}
"""An exclusion projection that leaves the rows out.  Do not hand a document
loaded with it to ``rows()``: while rows are read from ``runs`` that raises,
and afterwards it costs the queries the projection was meant to save."""

WHOLE_DOCUMENT = WITHOUT_ROWS if reads_samples() else None
"""The projection for loading a document whose rows will be read.  Once they
come from the sample documents, ``runs`` is up to 16 MB nobody looks at."""

REGION_STATUS = 'unknown_amp_mode'
"""The project document's record that its version's adjacent unknown
amplification mode regions (#805) are known: ``{format, regions, samples,
source}``.  Absent, they are not known (built before the aggregator wrote
them, and not backfilled), which is not the same as having none."""

REGION_FILES = 'unknown_amp_mode_files'
"""The project document's list of the region BEDs its version holds,
``[{Sample_name, unknown_amp_mode_BED_file}]``.  The file ids are kept here
as well as on the sample documents because every check of which files are in
use walks the project document; on the samples alone they would look unused."""

RUN_FILE_KEY = 'runs'
"""The key the aggregator's run file (``*_result_data.json``) and the site's
own JSON export keep rows under.  A file format, not storage: it does not move
when the rows do, so it is named apart from ``RUNS``."""


class RowsDiffer(RuntimeError):
    """``runs`` and the sample documents name different files.

    Raised to code that decides which files are in use.  One of the two is
    wrong and nothing here can tell which, so nothing may be deleted.
    """


class _HeldRows(dict):
    """Rows a document in memory holds, as against ``runs`` as it was stored.

    Sample mode only.  *revision* is the revision they were read from, or None
    for rows put there by ``set_rows``.
    """

    def __init__(self, sample_rows, revision=None):
        super().__init__(sample_rows)
        self.revision = revision


_connected_to = None


def read_from(projects):
    """Read sample documents beside *projects*, not through the site's handle.

    For scripts that open their own connection; call it once connected.
    """
    global _connected_to
    _connected_to = projects


def _projects(primary=False):
    if _connected_to is not None:
        return store.primary(_connected_to) if primary else _connected_to
    from . import utils
    return utils.collection_handle_primary if primary else utils.collection_handle


def _held(doc):
    held = doc.get(RUNS)
    return held if isinstance(held, _HeldRows) else None


def rows(doc):
    """*doc*'s sample rows, ``{run key: [feature row, ...]}``.

    ``{}`` for a tombstone and for a version with no samples.  Raises
    ``MissingSampleRows`` for any other document whose rows are not to be
    found: see the module docstring.  The dict returned is the document's own,
    not a copy: rows read from the sample documents are kept on *doc*, so
    asking again costs nothing and gives the same answer even if the version
    has been saved or deleted meanwhile.  Asked for the first time after a
    save, it gives the new rows: code that saves a version and then needs the
    rows it had must ask for them before saving.
    """
    if doc is None:
        raise MissingSampleRows('no project document')
    if reads_samples():
        return _rows_from_samples(doc)
    if RUNS in doc:
        runs = doc[RUNS]
        if not runs:
            # None or an empty list: neither is on any database (every stored
            # `runs` was an object, 2026-12-17), but `or {}` read both as no
            # samples, and both are stored values rather than missing ones.
            return {}
        return runs
    if is_tombstone(doc):
        return {}
    raise _only_in_samples(doc) if MARKER in doc else _not_loaded(doc)


def _not_loaded(doc):
    return MissingSampleRows(
        f'{store.describe(doc)} has no sample rows and is not a tombstone; it was '
        f'probably loaded with a projection that left {RUNS!r} out')


def _only_in_samples(doc):
    """For a version whose rows are only in its sample documents, in a mode that
    reads ``runs``."""
    return MissingSampleRows(
        f'{store.describe(doc)} has no {RUNS!r}; its rows are only in its sample '
        f'documents, which PROJECT_SAMPLES={MODE} does not read. Use {SAMPLES} or '
        f'{SAMPLES_ONLY}, or restore {RUNS!r} first (manage.py project_samples '
        f'restore-runs, with PROJECT_SAMPLES={SAMPLES})')


def _rows_from_samples(doc):
    held = _held(doc)
    if held is not None:
        return held
    if MARKER not in doc and RUNS not in doc and not is_tombstone(doc):
        # An unconverted version loaded without its rows, or a projection that
        # names neither.  The database knows which.
        found = (_projects(primary=True).find_one(
            {'_id': doc['_id']}, {RUNS: 1, MARKER: 1}) if '_id' in doc else None) or {}
        if MARKER in found:
            doc[MARKER] = found[MARKER]
        elif RUNS in found:
            doc[RUNS] = found[RUNS]
        else:
            raise _not_loaded(doc)
    if MARKER in doc:
        marker, sample_rows = store.read_rows(_projects(), doc)
        doc[RUNS] = _HeldRows(sample_rows, marker['revision'])
        return doc[RUNS]
    return doc.get(RUNS) or {}


def _marker_to_trust(doc):
    """*doc*'s marker where its counts answer for the rows, else None."""
    if reads_samples() and doc is not None and _held(doc) is None:
        return doc.get(MARKER)
    return None


def rows_cut_to(doc, fields):
    """``rows(doc)`` for a reader that looks only at *fields* of each row.

    From the sample documents nothing else is fetched, which for a whole
    project is most of the time it takes.  Name every spelling a field is
    stored under.  The rows may hold more than was asked for, and are not kept
    on *doc*: ``rows(doc)`` still gives whole ones, so cut rows cannot be taken
    for the version's rows and saved.
    """
    if _marker_to_trust(doc):
        return store.read_rows(_projects(), doc, fields)[1]
    return rows(doc)


def rows_chosen(doc, fields, choose):
    """``{run key: rows}`` of the samples *choose* accepts, in stored order.

    *choose* gets a run key and its rows, of which it may look only at
    *fields*: from the sample documents nothing else is read for a sample
    until it has been chosen.
    """
    if _marker_to_trust(doc):
        return store.read_chosen(_projects(), doc, fields, choose)
    return {key: features for key, features in rows(doc).items() if choose(key, features)}


def any_row_has(doc, field):
    """Whether any row of *doc* carries *field*, whatever its value."""
    if _marker_to_trust(doc):
        return store.any_row_has(_projects(), doc, field)
    return any(field in row for features in rows(doc).values() for row in features)


def run_keys(doc):
    """The run keys of *doc*'s samples, in stored order."""
    return list(rows(doc))


def sample_count(doc):
    """How many samples *doc* holds, including samples with no feature rows."""
    marker = _marker_to_trust(doc)
    return len(rows(doc)) if marker is None else marker['sample_count']


def feature_count(doc):
    """How many feature rows *doc*'s samples hold, all samples together."""
    marker = _marker_to_trust(doc)
    return store.count_features(rows(doc)) if marker is None else marker['feature_count']


def is_empty(doc):
    """True when *doc* has no sample results to show.

    Document-level emptiness, which is not the chain-level EMPTY of T6: a
    project is EMPTY when every member of its chain is a tombstone, and this
    says only that *this* version has nothing to render.  The two coincide on
    the version a visitor lands on after the last one is deleted, which is how
    an emptied project gets an empty page instead of a broken one.

    One function because it was two.  project_page() asked for the 'EMPTY?'
    flag *or* absent runs; edit_project_page() asked only for the flag.  A
    tombstone has no runs and no flag, so the first said empty and the second
    said not-empty and then read a field the document does not carry.

    The flag is asked first, so a document that says it is empty is believed
    without its rows being read.
    """
    return bool(doc.get('EMPTY?')) or not sample_count(doc)


def with_rows(doc):
    """*doc* as one value that holds its rows, for a walker of its own.

    A few scripts walk a whole project document with a traversal of their own
    (every ObjectId anywhere, every reference by path).  Such a walk finds the
    rows only while they sit inside the document; handed this instead, it
    keeps finding them after they move.  It is *doc* itself, once
    ``rows_for_files()`` has put the rows there.  Do not write it back.
    """
    sample_rows = rows_for_files(doc)
    if sample_rows or RUNS in doc:
        doc[RUNS] = sample_rows
    return doc


def rows_for_files(doc):
    """``rows(doc)``, for code that decides which files are in use.

    While both shapes are stored and the sample documents are the ones read,
    the two must name the same files.  Raises ``RowsDiffer`` if they do not:
    a file only one of them names might be deleted on the word of the other.

    Unlike ``rows()``, the rows are those stored now, also for a document that
    has been saved again since its rows were read: those checked are those
    returned.
    """
    stored = doc.get(RUNS) if doc else None
    sample_rows = rows(doc)
    if getattr(sample_rows, 'revision', None) is None:
        return sample_rows       # not from the sample documents
    in_samples = sample_rows
    if stored is sample_rows or stored is None or sample_rows.revision != doc[MARKER]['revision']:
        # No stored `runs` at hand, or rows newer than the document: read the
        # two together, as one save left them.
        current = _projects(primary=True).find_one({'_id': doc['_id']}, {RUNS: 1, MARKER: 1})
        if current is None or MARKER not in current:
            raise MissingSampleRows(
                f'{store.describe(doc)} was deleted after it was loaded')
        if current[MARKER]['revision'] != sample_rows.revision:
            marker, found = store.read_rows(_projects(primary=True), current)
            in_samples = _HeldRows(found, marker['revision'])
        if RUNS not in current:
            return in_samples    # `runs` has been removed: nothing to compare
        stored = current[RUNS]
    if set(_row_file_ids(stored or {})) != set(_row_file_ids(in_samples)):
        raise RowsDiffer(
            f'{store.describe(doc)}: {RUNS!r} and the sample documents name '
            f'different files; nothing may be deleted until they agree '
            f'(manage.py project_samples compare)')
    return in_samples


def version_file_ids(doc):
    """Every GridFS file id *doc* names: project-level files and its rows'.

    Use this, not ``iter_gridfs_file_ids(doc)``, for a project document.  The
    generic walker finds ids wherever they sit in the value it is handed, so
    once rows leave the document it would return only the project's own files
    (``tarfile``) and every caller deciding what is still in use would see the
    sample files as unused.  This asks ``rows()`` for the rows, which raises
    rather than returning nothing when they are not there.

    The ids come in the order ``iter_gridfs_file_ids(doc)`` gives for a whole
    document: the document's keys in stored order, rows where ``runs`` sits.
    Callers that delete within a deadline delete in this order.

    The check runs when this is called, not when the result is first read, so
    a document without its rows fails before anything is deleted.
    """
    sample_rows = rows_for_files(doc)

    def walk():
        for key, value in doc.items():
            if key == RUNS:
                yield from _row_file_ids(sample_rows)
            else:
                yield from iter_gridfs_file_ids(value, key)
        if RUNS not in doc:
            # A tombstone: there is nothing to add.  Rows read from the sample
            # documents were put under this key by rows().
            yield from _row_file_ids(sample_rows)

    return walk()


def _row_file_ids(sample_rows):
    # Run keys are sample positions or names, never file slots.  Walked as the
    # generic walker walks a document, a sample stored under a key that is
    # also a slot name ('tarfile') is read as a slot holding a list, and its
    # files are not found; iter_backlinks never made that mistake.
    if not isinstance(sample_rows, dict):
        # Rows that are not a mapping are on no database (2026-12-17), but a
        # file walker that meets them finds what it can rather than failing:
        # the ids it finds are the ones a deleter must not mistake for unused.
        yield from iter_gridfs_file_ids(sample_rows)
        return
    for features in sample_rows.values():
        yield from iter_gridfs_file_ids(features)


# ---------------------------------------------------------------------------
# Writers
#
# Every write that puts rows into storage comes through one of these, and so
# does every write that removes a project document, which takes its samples
# with it.  Each function is a whole save: rows and every field derived from
# them go in one call, because they switch over in one update.  In ``runs``
# mode each is the one pymongo call it replaced; otherwise it is the save
# protocol in ``project_sample_store``.
# ---------------------------------------------------------------------------

def set_rows(doc, sample_rows):
    """Put *sample_rows* into *doc* in memory, replacing any it held.

    For a document about to be written whole with ``insert_version``, and for
    in-memory copies that stand for a document after an edit (statistics are
    counted from them).  Never followed by a write of the document's own.
    """
    doc[RUNS] = _HeldRows(sample_rows) if reads_samples() else sample_rows
    return doc


def stores_regions():
    """Whether saves keep adjacent unknown amplification mode regions.  Not
    in ``runs`` mode: they live only on the sample documents, which that mode
    does not keep."""
    return MODE != ONLY_RUNS


def insert_version(collection, doc, regions=None):
    """Insert a new project document, rows included.  Returns the insert result.

    *doc* carries its rows from ``set_rows``; a placeholder or an empty
    version carries ``{}``.  *regions*: see ``save_rows``.
    """
    sample_rows = rows(doc)
    if MODE == ONLY_RUNS:
        return collection.insert_one(doc)
    return store.insert_version(collection, doc, sample_rows, regions,
                                omit=() if writes_runs() else (RUNS,))


def row_path(run_key, index, field):
    """The update path of one field of one feature row: ``field`` of the
    *index*-th row of the sample stored under *run_key*."""
    return f'{RUNS}.{run_key}.{index}.{field}'


def is_row_path(path):
    """True when an update path writes rows: all of them, or part of one."""
    return path == RUNS or path.startswith(RUNS + '.')


def update_version(collection, query, set_fields, unset_fields=(), read_from_doc=None,
                   regions=CARRY):
    """One ``update_one`` on a project document whose ``$set`` may write rows.

    *set_fields* maps update paths to values, and may write rows whole (see
    ``save_rows``) or by ``row_path``; the rest are the document's own fields.
    *unset_fields* names fields to remove, never rows.  Returns the update
    result.

    *read_from_doc* is the document the new rows were worked out from, if they
    were: the save is then refused if another has finished since it was loaded,
    even if its rows were read later, because its other fields were not.
    (Not in the default mode, where the last save wins, as it always has.)

    Use this, not ``update_one``, for any update that writes rows.  An update
    that writes none can go straight to the collection.  Raises
    ``SaveConflict`` when refused, and when the version has been deleted.
    """
    set_fields, unset_fields = dict(set_fields), list(unset_fields)
    for path in unset_fields:
        if is_row_path(path):
            raise ValueError(f'{path!r} would unset sample rows; '
                             f'save {{}} with save_rows instead')
    for path in (*set_fields, *unset_fields):
        if path.split('.')[0] in store.BOOKKEEPING:
            raise ValueError(f'{path!r} is kept by the save itself')
    row_paths = [path for path in set_fields if is_row_path(path)]
    if RUNS in set_fields and len(row_paths) > 1:
        raise ValueError('rows written both whole and in part')

    if MODE == ONLY_RUNS or not row_paths:
        if row_paths:
            # These rows are in no revision.  The marker goes, so that nothing
            # reads the sample documents it named as this version's.  The
            # regions, which were only there, go with it (see ``regions``);
            # their files stay listed, or nothing would name them.
            unset_fields.append(MARKER)
            if RUNS not in set_fields:
                # Single fields of rows, written into the stored ``runs``.  On
                # a version whose ``runs`` has been removed that would store a
                # few fields as its rows, and take away the marker naming the
                # real ones.
                return _into_stored_runs(collection, query, _update(set_fields, unset_fields))
        return collection.update_one(query, _update(set_fields, unset_fields))

    if RUNS in set_fields:
        return store.save(collection, query, set_fields[RUNS],
                          _rows_update(set_fields, unset_fields),
                          replacing=store.ANY_REVISION if read_from_doc is None
                          else read_from_doc.get(MARKER),
                          regions=regions)
    if regions is not CARRY:
        raise ValueError('regions are saved with whole rows, not single fields')
    return _save_row_paths(collection, query, set_fields, unset_fields, row_paths)


def _update(set_fields, unset_fields):
    update = {'$set': set_fields}
    if unset_fields:
        update['$unset'] = {path: '' for path in unset_fields}
        if not set_fields:
            # MongoDB 4 and DocumentDB refuse an empty $set.  A save can come
            # to one in samples_only, where its rows are all it set.
            del update['$set']
    return update


def _rows_update(set_fields, unset_fields):
    """The project document's part of a save that writes rows whole.

    In ``samples_only`` the rows are not stored in it: ``runs`` is removed
    instead, in the same write that switches the marker, so that the document
    never holds rows other than its samples'.
    """
    if writes_runs():
        return _update(set_fields, unset_fields)
    set_fields = {path: value for path, value in set_fields.items() if path != RUNS}
    return _update(set_fields, [*unset_fields, RUNS])


def _into_stored_runs(collection, query, update):
    """``update_one`` of single row fields, refused where ``runs`` is not stored."""
    result = collection.update_one({'$and': [query, {RUNS: {'$exists': True}}]}, update)
    if not result.matched_count:
        found = store.primary(collection).find_one(
            query, {MARKER: 1, **dict.fromkeys(TOMBSTONE_MARKER_FIELDS, 1)})
        if found is not None and not is_tombstone(found):
            raise MissingSampleRows(
                f'{store.describe(found)} has no {RUNS!r} to write single fields into; '
                f'its rows are only in its sample documents (run with PROJECT_SAMPLES='
                f'{SAMPLES}, or restore {RUNS!r} first: manage.py project_samples restore-runs)')
    return result


def _save_row_paths(collection, query, set_fields, unset_fields, row_paths):
    """Write single fields of rows, as a save of the whole set they leave.

    A save replaces a version's samples; writing into the current ones would
    change them under a reader, and ``runs`` in a separate write.
    """
    doc = store.primary(collection).find_one(
        query, {RUNS: 1, MARKER: 1, **dict.fromkeys(TOMBSTONE_MARKER_FIELDS, 1)})
    if doc is None:
        return store.NOTHING_MATCHED
    # Beside *collection*, which need not be the site's own.
    if reads_samples() and MARKER in doc:
        _, sample_rows = store.read_rows(store.primary(collection), doc)
    elif RUNS in doc:
        sample_rows = doc[RUNS] or {}
    elif is_tombstone(doc):
        sample_rows = {}
    else:
        # Not "no samples": fields written into none would be saved as the
        # version's rows.
        raise _not_loaded(doc) if MARKER not in doc else _only_in_samples(doc)
    sample_rows = copy.deepcopy(dict(sample_rows))
    for path in row_paths:
        _, *inner, last = path.split('.')
        target = sample_rows
        for part in inner:
            target = target[int(part) if isinstance(target, list) else part]
        target[int(last) if isinstance(target, list) else last] = set_fields.pop(path)
    set_fields[RUNS] = sample_rows
    return store.save(collection, query, sample_rows, _rows_update(set_fields, unset_fields),
                      replacing=doc.get(MARKER))


def save_rows(collection, query, sample_rows, set_fields=None, unset_fields=(),
              read_from_doc=None, regions=CARRY):
    """Replace a version's rows, and set *set_fields* in the same update.

    *set_fields* carries everything derived from the rows (``Oncogenes``,
    ``Classification``, ``sample_data``, ``sample_count``, ...), so the
    document never holds rows and derived fields from two different saves.
    *read_from_doc*: see ``update_version``.

    *regions* (``{run key: records}``) are the samples' adjacent unknown
    amplification mode regions, for an upload or the backfill to pass with
    ``REGION_STATUS`` and ``REGION_FILES`` in *set_fields*.  By default each
    sample keeps the ones it has.  Ignored in ``runs`` mode (``stores_regions``).
    """
    fields = dict(set_fields or {})
    if any(is_row_path(path) for path in fields):
        raise ValueError('set_fields writes rows as well; pass them as sample_rows')
    fields[RUNS] = sample_rows
    return update_version(collection, query, fields, unset_fields, read_from_doc, regions)


def regions(doc):
    """``{run key: region records}`` of *doc*'s version, or None when they are
    not known (see ``REGION_STATUS``).  Samples without regions are left out.

    *doc* must have been loaded with ``REGION_STATUS`` and ``MARKER``.  Read
    from the sample documents in every mode that keeps them, as only they
    hold regions.

    The status counts the samples with regions, and the marker counts those
    its revision holds.  They differ after a save in ``runs`` mode, which
    leaves no revision, and after the sample documents were built again from
    ``runs``, which holds no regions: then they are not known.
    """
    if not _regions_known(doc):
        return None
    return store.read_regions(_projects(), doc)


def _regions_known(doc):
    status = doc.get(REGION_STATUS)
    marker = doc.get(MARKER)
    if not stores_regions() or not isinstance(status, dict) or not isinstance(marker, dict):
        return False
    return status.get('samples', 0) == marker.get(store.REGION_SAMPLES, 0)


def sample_regions(doc, sample_name):
    """The region records of *doc*'s sample *sample_name*, ``[]`` when it has
    none, or None when its version's are not known (as for ``regions()``,
    whose loading rule *doc* must meet too)."""
    if not _regions_known(doc):
        return None
    return store.read_sample_regions(_projects(), doc, sample_name)


def replace_with_tombstone(collection, project_id, tombstone):
    """Put *tombstone* in the place of a version, and remove its samples.

    In that order, in every mode: samples left behind by an interruption belong
    to nothing and are swept up, while a marker naming samples that are gone
    would make every read of the version raise.  *tombstone* must already carry
    the file ids still to be removed; they are not to be found afterwards.
    """
    result = collection.replace_one({'_id': project_id}, tombstone, upsert=True)
    store.remove_samples(collection, project_id)
    return result


def delete_version(collection, query):
    """Delete the project document *query* selects, then its samples.

    *query* names the document by ``_id``, and may add conditions.  Returns the
    delete result; when the conditions did not hold, nothing is removed.
    """
    project_id = query['_id']
    result = collection.delete_one(query)
    if result.deleted_count:
        store.remove_samples(collection, project_id)
    return result


def start_sweep():
    """Remove what interrupted saves and deletes left, off this thread.

    Makes sure of the indexes first.  Here and not in ``AppConfig.ready()``,
    which also runs for every management command, dry runs included: creating
    an index creates the collection.

    In a mode that reads ``runs``, it only counts the versions whose rows are
    in their sample documents alone, which that mode refuses to read or save,
    and logs an error if there are any.  The site still starts: refusing
    would take every page down, not only theirs.
    """
    from .background_tasks import _thread_executor
    if not reads_samples():
        return _thread_executor.submit(_warn_of_versions_without_runs,
                                       task_label='Versions without runs')

    def work():
        store.ensure_indexes(_projects(primary=True))
        return store.sweep(_projects(primary=True))
    return _thread_executor.submit(work, task_label='Leftover sample documents')


def _warn_of_versions_without_runs():
    count = store.primary(_projects()).count_documents(
        {MARKER: {'$exists': True}, RUNS: {'$exists': False}})
    if count:
        logger.error(
            'PROJECT_SAMPLES=%s reads rows from %r, and %d version(s) have none: their '
            'rows are only in their sample documents, so their pages and saves will '
            'fail. Run with %s or %s, or restore %r first (manage.py project_samples '
            'restore-runs, with PROJECT_SAMPLES=%s).',
            MODE, RUNS, count, SAMPLES, SAMPLES_ONLY, RUNS, SAMPLES)
    return count


# ---------------------------------------------------------------------------
# Server-side reads
#
# Some readers ask the database for part of the rows rather than loading them
# all: one sample, a few by name, the name of every sample, a few fields of
# every row.  From ``runs`` those are aggregations over ``$objectToArray`` of
# the document; from the sample documents they are queries on indexes.  Either
# way the callers see the same results, with one exception: a requested name
# starting with ``$`` is a field path to the aggregations and plain text to
# the queries.
#
# On the server, a document without rows reads as one with none (``$map`` and
# ``$filter`` over a missing field give nothing), which is right for a
# tombstone.  A version with a marker and no ``runs`` has its rows only in its
# sample documents (``strip-runs``); in a mode that reads ``runs`` the
# aggregations flag it, and it is refused as ``rows()`` refuses it rather than
# read as a version with no samples.
# ---------------------------------------------------------------------------

_ONLY_IN_SAMPLES = '_rows_only_in_samples'
# $ifNull, as in _samples_as_array, rather than $type: a stored `runs` is
# always an object (measured 2026-12-17), so null only ever means missing.
_ONLY_IN_SAMPLES_FLAG = {'$and': [
    {'$eq': [{'$ifNull': ['$' + RUNS, None]}, None]},
    {'$ne': [{'$ifNull': ['$' + MARKER, None]}, None]},
]}


def _refuse_only_in_samples(doc):
    if doc.pop(_ONLY_IN_SAMPLES, False):
        raise _only_in_samples(doc)
    return doc


def _marked(collection, match):
    """The first project *match* selects, if its samples are to be read from
    their own collection; None if not, and then ``runs`` answers."""
    if not reads_samples():
        return None
    doc = collection.find_one(match, {MARKER: 1})
    return doc if doc is not None and MARKER in doc else None


def _samples_as_array(missing_as_empty=False):
    rows_field = '$' + RUNS
    if missing_as_empty:
        return {'$objectToArray': {'$ifNull': [rows_field, {}]}}
    return {'$objectToArray': rows_field}


# The name a sample goes by on the server: its first feature row's.
_FIRST_SAMPLE_NAME = {'$arrayElemAt': ['$$r.v.Sample_name', 0]}


def sample_index_and_match(collection, match, sample_name):
    """``(index, matched)`` for the first project *match* selects, in one round trip.

    *index* is ``[(run key, first Sample_name)]`` for every sample, in stored
    order: a few bytes a sample, for prev/next navigation.  *matched* is
    ``[(run key, rows)]`` for the samples whose first row is named
    *sample_name*, in stored order.  None when no project matches.
    """
    doc = _marked(collection, match)
    if doc is not None:
        return store.read_matching(collection, doc, {'sample_name': sample_name},
                                   with_index=True)
    pipeline = [
        {'$match': match},
        {'$limit': 1},
        {'$project': {
            _ONLY_IN_SAMPLES: _ONLY_IN_SAMPLES_FLAG,
            '_sample_index': {'$map': {
                'input': _samples_as_array(),
                'as': 'r',
                'in': {'k': '$$r.k', 's': _FIRST_SAMPLE_NAME},
            }},
            '_matched': {'$filter': {
                'input': _samples_as_array(),
                'as': 'r',
                'cond': {'$eq': [_FIRST_SAMPLE_NAME, sample_name]},
            }},
        }},
    ]
    doc = next(iter(collection.aggregate(pipeline)), None)
    if doc is None:
        return None
    _refuse_only_in_samples(doc)
    return ([(entry.get('k'), entry.get('s')) for entry in doc.get('_sample_index') or []],
            [(entry.get('k'), entry.get('v')) for entry in doc.get('_matched') or []])


def samples_named(collection, match, sample_names):
    """``[(run key, rows)]``, in stored order, of the samples of the first
    project *match* selects whose first row's ``Sample_name`` is one of
    *sample_names*.  None when no project matches."""
    sample_names = list(sample_names)
    return _matching_samples(collection, match, {'$in': sample_names},
                             {'$in': [_FIRST_SAMPLE_NAME, sample_names]})


def sample_named(collection, match, sample_name):
    """``samples_named`` for one name, compared with ``$eq`` as the one-sample
    route always has.  Not ``samples_named([name])``: the two operators part
    ways when the name is read as an expression -- one starting with ``$`` is
    a field path to the server -- and the stored name is missing or null."""
    return _matching_samples(collection, match, sample_name,
                             {'$eq': [_FIRST_SAMPLE_NAME, sample_name]})


def _matching_samples(collection, match, wanted, cond):
    doc = _marked(collection, match)
    if doc is not None:
        return store.read_matching(collection, doc, {'sample_name': wanted})[1]
    pipeline = [
        {'$match': match},
        {'$limit': 1},
        {'$project': {
            _ONLY_IN_SAMPLES: _ONLY_IN_SAMPLES_FLAG,
            '_matched': {'$filter': {
                'input': _samples_as_array(),
                'as': 'r',
                'cond': cond,
            }},
        }},
    ]
    doc = next(iter(collection.aggregate(pipeline)), None)
    if doc is None:
        return None
    _refuse_only_in_samples(doc)
    return [(entry.get('k'), entry.get('v')) for entry in doc.get('_matched') or []]


def row_fields_by_sample(collection, match, fields, project_fields=(), **aggregate_options):
    """The projects *match* selects, one at a time, with a few fields of every row.

    Each result holds *project_fields* and ``samples``: one list per sample,
    of one ``{alias: value}`` per feature row, where *fields* maps each alias
    to the row field it reads.  Nothing else of a row leaves the database.
    """
    if reads_samples():
        return _row_fields_from_samples(collection, match, fields, project_fields,
                                        aggregate_options)
    return _row_fields_from_runs(collection, match, fields, project_fields,
                                 aggregate_options)


def _row_fields_from_samples(collection, match, fields, project_fields, aggregate_options):
    projection = {f'features.{field}': 1 for field in fields.values()}
    for doc in list(collection.find(match, {MARKER: 1, **{f: 1 for f in project_fields}})):
        if MARKER not in doc:
            yield from _row_fields_from_runs(collection, {'_id': doc['_id']}, fields,
                                             project_fields, aggregate_options)
            continue
        _, samples = store.read_samples(collection, doc, {'position': 1, **projection})
        del doc[MARKER]
        yield {**doc, 'samples': [
            [{alias: row[field] for alias, field in fields.items() if field in row}
             for row in sample.get('features') or []]
            for sample in samples]}


def _row_fields_from_runs(collection, match, fields, project_fields, aggregate_options):
    for doc in _row_fields_aggregation(collection, match, fields, project_fields,
                                       aggregate_options):
        yield _refuse_only_in_samples(doc)


def _row_fields_aggregation(collection, match, fields, project_fields, aggregate_options):
    return collection.aggregate([
        {'$match': match},
        {'$project': {
            **{field: 1 for field in project_fields},
            _ONLY_IN_SAMPLES: _ONLY_IN_SAMPLES_FLAG,
            'samples': {'$map': {
                'input': _samples_as_array(missing_as_empty=True),
                'as': 'run',
                'in': {'$map': {
                    'input': {'$ifNull': ['$$run.v', []]},
                    'as': 'row',
                    'in': {alias: f'$$row.{field}' for alias, field in fields.items()},
                }},
            }},
        }},
    ], **aggregate_options)
