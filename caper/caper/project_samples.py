"""
One accessor for a project version's sample rows (#735).

A project version's feature rows live in its document today, under ``runs``:
``{run key: [feature row, ...]}``.  They are moving to their own collection,
one document per sample (``docs/project-samples-design.md``).  Before any data
moves, every reader and writer of the rows goes through this module, so that
the move changes one place instead of seventy.

Step 1 changes no data and no behaviour: everything here still reads ``runs``.
What it adds is one rule the old readers did not keep.

**Missing is never empty.**  ``doc.get('runs') or {}`` reads a document that
lacks the key as a version with no samples.  For a page that is a blank
table; for the code that decides which GridFS files are still in use it is
"no files in use", and the files get deleted.  Two kinds of document can lack
the key: a tombstone, whose payload was purged on purpose, and a document that
was loaded with a projection leaving ``runs`` out.  The first has no rows; the
second has rows the caller did not fetch, and reading it as empty is the bug.
Once rows move out of the document, every document will lack the key, and the
same mistake would read every project as empty.

So ``rows()`` returns ``{}`` for a tombstone and raises ``MissingSampleRows``
for any other document without the key.  Measured 2026-12-17, read-only, on
the primary: every project document without ``runs`` is a tombstone -- 16 of
258 on prod, 14 of 187 on dev, 3 of 18 locally.  An empty ``runs: {}`` is
legitimate and common (empty versions, failed aggregations, upload
placeholders) and reads as ``{}``.
"""

from .project_status import TOMBSTONE_MARKER_FIELDS, is_tombstone
from .project_version_cleanup import iter_gridfs_file_ids


RUNS = 'runs'
"""The field the rows live in until the move.  Spelled here and nowhere else
in application code; ``tests/test_project_samples_guard.py`` enforces that."""

ROW_FIELDS = (RUNS, *TOMBSTONE_MARKER_FIELDS)
"""What a projection must include for ``rows()`` to answer.

The rows alone are not enough: a tombstone has none, and without its markers
in the projection it cannot be told from a document whose rows were left out,
so ``rows()`` raises for it.  Include these, never ``RUNS`` by itself."""

WITH_ROWS = {field: 1 for field in ROW_FIELDS}
"""An inclusion projection that loads the rows; add the caller's own fields."""

WITHOUT_ROWS = {RUNS: 0}
"""An exclusion projection that leaves the rows out.  A document loaded with it
must never reach ``rows()``: it raises, which is the point."""

RUN_FILE_KEY = 'runs'
"""The key the aggregator's run file (``*_result_data.json``) and the site's
own JSON export keep rows under.  A file format, not storage: it does not move
when the rows do, so it is named apart from ``RUNS``."""

COLLECTION = 'project_samples'
"""The collection the rows move to.  Nothing writes it yet; it is named here
so that code dropping the project data wholesale drops it too."""


class MissingSampleRows(LookupError):
    """A project document that should carry sample rows does not.

    Either the document was loaded with a projection that left the rows out,
    or something removed them.  Never read as "no samples": that answer is
    what lets a file deleter see no files in use.
    """


def _describe(doc):
    return f"project document {doc.get('_id', '<no _id>')!r}"


def rows(doc):
    """*doc*'s sample rows, ``{run key: [feature row, ...]}``.

    ``{}`` for a tombstone and for a version with no samples.  Raises
    ``MissingSampleRows`` for any other document without the field: see the
    module docstring.  The dict returned is the document's own, not a copy.
    """
    if doc is None:
        raise MissingSampleRows('no project document')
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
    raise MissingSampleRows(
        f'{_describe(doc)} has no sample rows and is not a tombstone; it was '
        f'probably loaded with a projection that left {RUNS!r} out')


def run_keys(doc):
    """The run keys of *doc*'s samples, in stored order."""
    return list(rows(doc))


def sample_count(doc):
    """How many samples *doc* holds, including samples with no feature rows."""
    return len(rows(doc))


def feature_count(doc):
    """How many feature rows *doc*'s samples hold, all samples together."""
    return sum(len(features or ()) for features in rows(doc).values())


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
    return bool(doc.get('EMPTY?')) or not rows(doc)


def with_rows(doc):
    """*doc* as one value that holds its rows, for a walker of its own.

    A few scripts walk a whole project document with a traversal of their own
    (every ObjectId anywhere, every reference by path).  Such a walk finds the
    rows only while they sit inside the document; handed this instead, it
    keeps finding them after they move.  Today it is *doc* itself, once
    ``rows()`` has confirmed the rows are there.  Do not write it back.
    """
    rows(doc)
    return doc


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
    sample_rows = rows(doc)

    def walk():
        for key, value in doc.items():
            if key == RUNS:
                yield from _row_file_ids(sample_rows)
            else:
                yield from iter_gridfs_file_ids(value, key)
        if RUNS not in doc:
            # A tombstone: rows() returned {} and there is nothing to add.
            # Written out so the step that moves rows out of the document has
            # an obvious place to add them.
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
# Every write that puts rows into storage comes through one of these.  Today
# each is the one pymongo call it replaces, so nothing about a write changes:
# what they buy is that the step which moves rows into their own collection
# changes these functions and none of their callers.  That step is also where
# the save protocol (new revision, count check, marker switch) is added, so
# each function here is a whole save: rows and every field derived from them
# go in one call, as they went in one update before.
# ---------------------------------------------------------------------------

def set_rows(doc, sample_rows):
    """Put *sample_rows* into *doc* in memory, replacing any it held.

    For a document about to be written whole with ``insert_version``, and for
    in-memory copies that stand for a document after an edit (statistics are
    counted from them).  Never followed by a write of the document's own.
    """
    doc[RUNS] = sample_rows
    return doc


def insert_version(collection, doc):
    """Insert a new project document, rows included.  Returns the insert result.

    *doc* carries its rows from ``set_rows``; a placeholder or an empty
    version carries ``{}``.
    """
    rows(doc)
    return collection.insert_one(doc)


def row_path(run_key, index, field):
    """The update path of one field of one feature row: ``field`` of the
    *index*-th row of the sample stored under *run_key*."""
    return f'{RUNS}.{run_key}.{index}.{field}'


def is_row_path(path):
    """True when an update path writes rows: all of them, or part of one."""
    return path == RUNS or path.startswith(RUNS + '.')


def update_version(collection, query, set_fields, unset_fields=()):
    """One ``update_one`` on a project document whose ``$set`` may write rows.

    *set_fields* maps update paths to values, and may write rows whole (see
    ``save_rows``) or by ``row_path``; the rest are the document's own fields.
    *unset_fields* names fields to remove, never rows.  Returns the update
    result.

    Use this, not ``update_one``, for any update that writes rows.  An update
    that writes none can go straight to the collection.
    """
    unset_fields = list(unset_fields)
    for path in unset_fields:
        if is_row_path(path):
            raise ValueError(f'{path!r} would unset sample rows; '
                             f'save {{}} with save_rows instead')
    update = {'$set': dict(set_fields)}
    if unset_fields:
        update['$unset'] = {path: '' for path in unset_fields}
    return collection.update_one(query, update)


def save_rows(collection, query, sample_rows, set_fields=None, unset_fields=()):
    """Replace a version's rows, and set *set_fields* in the same update.

    *set_fields* carries everything derived from the rows (``Oncogenes``,
    ``Classification``, ``sample_data``, ``sample_count``, ...), so the
    document never holds rows and derived fields from two different saves.
    """
    fields = dict(set_fields or {})
    if any(is_row_path(path) for path in fields):
        raise ValueError('set_fields writes rows as well; pass them as sample_rows')
    fields[RUNS] = sample_rows
    return update_version(collection, query, fields, unset_fields)


# ---------------------------------------------------------------------------
# Server-side reads
#
# Some readers ask the database for part of the rows rather than loading them
# all: one sample, a few by name, the name of every sample, a few fields of
# every row.  While the rows sit in the project document those are
# aggregations over ``$objectToArray`` of it; after the move they are queries
# on the rows' own collection.  Either way the callers see the same results.
#
# On the server, a document without rows reads as one with none (``$map`` and
# ``$filter`` over a missing field give nothing), which is right for a
# tombstone and the only answer an aggregation can give; ``rows()``'s refusal
# applies to rows a caller holds.
# ---------------------------------------------------------------------------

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
    pipeline = [
        {'$match': match},
        {'$limit': 1},
        {'$project': {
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
    return ([(entry.get('k'), entry.get('s')) for entry in doc.get('_sample_index') or []],
            [(entry.get('k'), entry.get('v')) for entry in doc.get('_matched') or []])


def samples_named(collection, match, sample_names):
    """``[(run key, rows)]``, in stored order, of the samples of the first
    project *match* selects whose first row's ``Sample_name`` is one of
    *sample_names*.  None when no project matches."""
    return _matching_samples(collection, match,
                             {'$in': [_FIRST_SAMPLE_NAME, list(sample_names)]})


def sample_named(collection, match, sample_name):
    """``samples_named`` for one name, compared with ``$eq`` as the one-sample
    route always has.  Not ``samples_named([name])``: the two operators part
    ways when the name is read as an expression -- one starting with ``$`` is
    a field path to the server -- and the stored name is missing or null."""
    return _matching_samples(collection, match,
                             {'$eq': [_FIRST_SAMPLE_NAME, sample_name]})


def _matching_samples(collection, match, cond):
    pipeline = [
        {'$match': match},
        {'$limit': 1},
        {'$project': {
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
    return [(entry.get('k'), entry.get('v')) for entry in doc.get('_matched') or []]


def row_fields_by_sample(collection, match, fields, project_fields=(), **aggregate_options):
    """A cursor over the projects *match* selects, carrying a few fields of every row.

    Each result holds *project_fields* and ``samples``: one list per sample,
    of one ``{alias: value}`` per feature row, where *fields* maps each alias
    to the row field it reads.  Nothing else of a row leaves the database.
    """
    return collection.aggregate([
        {'$match': match},
        {'$project': {
            **{field: 1 for field in project_fields},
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
