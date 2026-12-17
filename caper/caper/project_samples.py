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
                yield from iter_gridfs_file_ids(sample_rows, key)
            else:
                yield from iter_gridfs_file_ids(value, key)
        if RUNS not in doc:
            # A tombstone: rows() returned {} and there is nothing to add.
            # Written out so the step that moves rows out of the document has
            # an obvious place to add them.
            yield from iter_gridfs_file_ids(sample_rows, RUNS)

    return walk()
