"""The ``project_samples`` collection: one document per sample per version (#735).

How sample documents are saved, read and removed.  Application code does not
call this module: it goes through ``project_samples``, which decides whether
the rows live in the project document, here, or both.

**Shape.**  One document per run key::

    {project_id, revision, run_key, position, sample_name, features}

``features`` is the list ``runs`` holds for that key, unchanged.  A sample
with adjacent unknown amplification mode regions (#805) also has ``REGIONS``,
which ``runs`` never holds; every save carries it over from the revision it
replaces (see ``save``).  ``position``
is the key's place in ``runs``, because readers show samples in stored order
and take the first of two samples with one name.  ``sample_name`` is the first
row's ``Sample_name``, or None where there is none.

The project document names its samples with a marker::

    samples: {format: 1, revision, sample_count, feature_count}

**A revision is one save of one version's samples**, not a project version.  A
save writes a complete new set under a new revision number, counts it, and then
points the marker at it in one conditional update.  A reader sees the old set
or the new one, never a mixture, and a set whose count does not match its
marker is refused rather than read as fewer samples.

**Only the revision the marker names is data.**  Everything else is leftovers:
lower revisions were superseded, higher ones failed or are still being written.
Revision numbers come from an atomic counter on the project document, so no two
saves share one.  The one just replaced stays until the next save or the next
start of the site, for pages that are about to read it; lower ones go at once.
Removing "everything else" instead would remove the live rows of a save that
switched in between.

**Nothing is switched to once it may have been removed** (``FLOOR``), and no
samples go into a tombstone.
"""

import datetime
import logging

from bson import ObjectId
from pymongo import ReadPreference
from pymongo.errors import DuplicateKeyError
from pymongo.results import UpdateResult

from .project_status import STATUS_QUERIES, TOMBSTONE, TOMBSTONE_MARKER_FIELDS, is_tombstone

COLLECTION = 'project_samples'

MARKER = 'samples'
"""The project document's field naming its current revision."""

COUNTER = 'samples_revision_counter'
"""The project document's field the next revision number comes from.  Gaps are
normal: a failed save uses up a number."""

FLOOR = 'samples_revision_floor'
"""The project document's field naming the highest revision that can no longer
be switched to: the last one that was, or one the sweep removed.  It outlives
the marker, so a save still under way when the marker goes cannot bring back a
revision whose samples have been cleaned up."""

BOOKKEEPING = (MARKER, COUNTER, FLOOR)

REGIONS = 'unknown_amp_mode'
"""A sample document's adjacent unknown amplification mode regions (#805):
records the upload or the backfill made, never part of the rows.  The marker
counts the samples that have them (``REGION_SAMPLES``), so a save that carries
them over can tell a set it read whole from one a clean-up took meanwhile."""

REGION_SAMPLES = 'region_samples'

CARRY = object()
"""``save``'s default for *regions*: those of the revision being replaced."""

FORMAT = 1

INSERT_BATCH = 1000

#: How old an unreferenced revision above the marker must be before it is
#: removed.  Younger, it may be a save in progress.  The longest save runs
#: inside a request, which is killed at 900 s.
SWEEP_MIN_AGE = datetime.timedelta(hours=24)

#: How often a reader re-reads the marker after finding its samples gone,
#: before it gives up.  Once covers a save that finished meanwhile.
READ_ATTEMPTS = 3

#: How often a save is made again after being overtaken.
SAVE_ATTEMPTS = 5

NOTHING_MATCHED = UpdateResult({'n': 0, 'nModified': 0}, True)


class MissingSampleRows(LookupError):
    """A project document that should carry sample rows does not.

    Either the document was loaded with a projection that left the rows out,
    or something removed them.  Never read as "no samples": that answer is
    what lets a file deleter see no files in use.
    """


class SaveConflict(RuntimeError):
    """Another save of the same version finished while this one was running.

    Nothing of this save was kept: the version holds the other save's rows.
    """


def describe(doc):
    return f"project document {doc.get('_id', '<no _id>')!r}"


def samples_of(projects):
    """The sample collection beside the *projects* collection.

    A projects collection by any other name has samples of its own: a scratch
    copy must never read, or sweep up, those of the real one.
    """
    return projects.database[COLLECTION if projects.name == 'projects'
                             else f'{projects.name}_samples']


def primary(collection):
    return collection.with_options(read_preference=ReadPreference.PRIMARY)


def ensure_indexes(projects):
    """The two indexes every read and the save protocol rely on."""
    samples = samples_of(projects)
    samples.create_index([('project_id', 1), ('revision', 1), ('run_key', 1)],
                         name='ux_project_revision_run_key', unique=True)
    samples.create_index([('project_id', 1), ('revision', 1), ('sample_name', 1)],
                         name='ix_project_revision_sample_name')


# ---------------------------------------------------------------------------
# Shape
# ---------------------------------------------------------------------------

def count_features(sample_rows):
    return sum(len(features or ()) for features in sample_rows.values())


def build_marker(revision, sample_rows, regions=None):
    marker = {'format': FORMAT, 'revision': revision,
              'sample_count': len(sample_rows),
              'feature_count': count_features(sample_rows)}
    with_regions = len(_regions_kept(sample_rows, regions))
    if with_regions:
        # Only when there are some, so a marker without regions is the one
        # every version had before they existed.
        marker[REGION_SAMPLES] = with_regions
    return marker


def _regions_kept(sample_rows, regions):
    """*regions* cut to the samples of *sample_rows* that have any."""
    return {run_key: records for run_key, records in (regions or {}).items()
            if records and run_key in sample_rows}


def first_sample_name(features):
    """The name a sample goes by: its first feature row's, or None."""
    first = features[0] if isinstance(features, (list, tuple)) and features else None
    return first.get('Sample_name') if isinstance(first, dict) else None


def sample_documents(project_id, revision, sample_rows, regions=None):
    """The documents of one revision.  *regions* maps run keys to region
    records; a sample not in *sample_rows* has none to keep."""
    regions = _regions_kept(sample_rows, regions)
    documents = []
    for position, (run_key, features) in enumerate(sample_rows.items()):
        document = {'_id': ObjectId(), 'project_id': project_id, 'revision': revision,
                    'run_key': run_key, 'position': position,
                    'sample_name': first_sample_name(features), 'features': features}
        if run_key in regions:
            document[REGIONS] = regions[run_key]
        documents.append(document)
    return documents


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

def _write_revision(samples, project_id, revision, sample_rows, regions=None):
    """Insert one complete set, count it and return its documents' ids.

    Removes its own documents on failure.

    Its own by ``_id``, not by revision number: a new document's first revision
    does not come from the counter, so the number alone does not prove whose
    the documents are.
    """
    documents = sample_documents(project_id, revision, sample_rows, regions)
    written = [document['_id'] for document in documents]
    try:
        for start in range(0, len(documents), INSERT_BATCH):
            samples.insert_many(documents[start:start + INSERT_BATCH], ordered=False)
        stored = primary(samples).count_documents(
            {'project_id': project_id, 'revision': revision})
        if stored != len(documents):
            raise MissingSampleRows(
                f'project {project_id}: wrote {len(documents)} samples as revision '
                f'{revision}, found {stored}')
    except Exception:
        _discard(samples, {'_id': {'$in': written}},
                 f'the failed revision {revision} of {project_id}')
        raise
    return written


def _discard(samples, query, what):
    """Remove leftovers.  Never raises: a leftover is harmless and ``sweep``
    finds it, while an exception here would hide the save's own outcome."""
    try:
        return samples.delete_many(query).deleted_count
    except Exception:
        logging.exception('Could not remove sample documents of %s; the next '
                          'sweep will', what)
        return 0


def insert_version(projects, doc, sample_rows, regions=None, omit=()):
    """Insert the new project document *doc*, whose samples are *sample_rows*,
    with *regions* (``{run key: records}``) on those that have any.

    The samples go first, so the document never exists without them.  Returns
    the insert result.  *doc* gets its ``_id``, as ``insert_one`` gives it one,
    and is otherwise left alone.  Its fields named in *omit* are not stored.
    """
    doc.setdefault('_id', ObjectId())
    stored = {key: value for key, value in doc.items()
              if key not in BOOKKEEPING and key not in omit}
    stored[MARKER] = build_marker(1, sample_rows, regions)
    stored[COUNTER] = stored[FLOOR] = 1
    samples = samples_of(projects)
    written = _write_revision(samples, doc['_id'], 1, sample_rows, regions)
    try:
        return projects.insert_one(stored)
    except DuplicateKeyError:
        # Refused, so certainly not stored.  Any other failure may be a write
        # that went through and lost its answer: those samples stay, and the
        # sweep removes them if no document turns up to own them.
        _discard(samples, {'_id': {'$in': written}},
                 f'the refused insert of {doc["_id"]}')
        raise


def take_revision(projects, project_id):
    """``(a new revision number, the marker now)``, or None without a document
    that can hold samples."""
    doc = projects.find_one_and_update(
        {'_id': project_id, **NOT_A_TOMBSTONE}, {'$inc': {COUNTER: 1}},
        projection={COUNTER: 1, MARKER: 1}, return_document=True)
    return None if doc is None else (doc[COUNTER], doc.get(MARKER))


NOT_A_TOMBSTONE = {'$nor': [STATUS_QUERIES[TOMBSTONE]]}

ANY_REVISION = object()


def _may_switch(revision, replacing):
    """The condition on the project document for pointing it at *revision*."""
    terms = [NOT_A_TOMBSTONE, {'$nor': [{FLOOR: {'$gte': revision}}]}]
    if replacing is None:
        terms.append({MARKER: {'$exists': False}})
    elif replacing is not ANY_REVISION:
        terms.append({f'{MARKER}.revision': _revision_of(replacing)})
    return terms


def save(projects, query, sample_rows, update, replacing=ANY_REVISION, regions=CARRY):
    """Replace the samples of the one document *query* selects.

    *update* is the rest of the project document's update, ``{'$set': ...,
    '$unset': ...}``, applied in the same write that switches the marker.

    *replacing* is the marker the caller's rows were read from (None: there was
    none), for a save built on rows it read.  It is refused with
    ``SaveConflict`` if another save has finished since.  Without it the rows
    owe nothing to the stored ones, so a save that is overtaken is simply made
    again: the last one wins.

    *regions* (``{run key: records}``) replaces the samples' regions; by
    default each sample keeps those it has in the revision being replaced,
    if it is the same sample (run key and name).  Only an upload and the
    backfill pass them: no other save knows them, and a save that dropped
    them would lose them for good.

    Returns the update result, with ``matched_count`` 0 when *query* selects
    nothing.  Raises ``SaveConflict`` as well when the version has been deleted
    from its project's history, which leaves a document rows must not go into.
    """
    for _ in range(SAVE_ATTEMPTS):
        result = _save_once(projects, query, sample_rows, update, replacing, regions)
        if result is not None:
            return result
    raise SaveConflict('the project was saved by others %d times meanwhile' % SAVE_ATTEMPTS)


def _save_once(projects, query, sample_rows, update, replacing, regions=CARRY):
    """``save``, or None when overtaken."""
    found = primary(projects).find_one(query, {'_id': 1, **dict.fromkeys(TOMBSTONE_MARKER_FIELDS, 1)})
    if found is None:
        return NOTHING_MATCHED
    project_id = found['_id']
    if is_tombstone(found):
        if sample_rows or replacing is not None or (regions is not CARRY and regions):
            raise SaveConflict(f'project {project_id} has been deleted')
        # An edit of an emptied project: its own fields can still change.
        return projects.update_one({'$and': [query, STATUS_QUERIES[TOMBSTONE]]}, update)
    taken = take_revision(projects, project_id)
    if taken is None:
        return None
    revision, current = taken
    if replacing is not ANY_REVISION and _revision_of(replacing) != _revision_of(current):
        raise SaveConflict(f'project {project_id} was changed by another save')

    samples = samples_of(projects)
    switch_from = replacing
    if regions is CARRY:
        regions = _regions_of_revision(samples, project_id, current, sample_rows)
        if regions is None:
            return None     # the revision being replaced went meanwhile
        # Carried from *current*, so only *current* may be replaced: a save
        # that set other regions meanwhile must not be undone by these.
        switch_from = current
    try:
        _write_revision(samples, project_id, revision, sample_rows, regions)
    except MissingSampleRows:
        # Short because a later save has switched, and a clean-up took this
        # one's samples as it wrote them?
        if primary(projects).find_one({'_id': project_id, FLOOR: {'$gte': revision}}, {'_id': 1}):
            return None
        raise

    update = dict(update)
    update['$set'] = {**update.get('$set', {}),
                      MARKER: build_marker(revision, sample_rows, regions), FLOOR: revision}
    # An exception here does not say whether the switch happened, or whether
    # it still will: a timed-out write can land after we look.  So the new
    # revision is left for the sweep, never removed on a guess.
    result = projects.update_one({'$and': [query, *_may_switch(revision, switch_from)]}, update)
    if not result.matched_count:
        _discard(samples, {'project_id': project_id, 'revision': revision},
                 f'the unused revision {revision} of {project_id}')
        return None
    if current is not None:
        # Below the one just replaced, not below the new one: a page that
        # loaded the project document a moment ago is about to read that one.
        _discard(samples, {'project_id': project_id, 'revision': {'$lt': current['revision']}},
                 f'the superseded revisions of {project_id}')
    return result


def _revision_of(marker):
    return None if marker is None else marker.get('revision')


def _regions_of_revision(samples, project_id, marker, sample_rows):
    """The regions of *marker*'s revision, for the samples of *sample_rows*
    that are the same samples; None if that revision is no longer all there.

    A sample is the same when its run key and its name both match: an edit
    that put another sample under a run key gets none of the old one's.
    """
    if not marker or not marker.get(REGION_SAMPLES):
        return {}
    found = list(primary(samples).find(
        {'project_id': project_id, 'revision': marker['revision'], REGIONS: {'$exists': True}},
        {'run_key': 1, 'sample_name': 1, REGIONS: 1}))
    if len(found) != marker[REGION_SAMPLES]:
        return None
    kept = {}
    for document in found:
        run_key = document['run_key']
        if run_key in sample_rows and first_sample_name(sample_rows[run_key]) == document.get('sample_name'):
            kept[run_key] = document[REGIONS]
        else:
            logging.warning('Sample %s of %s is not the one it was; its adjacent unknown '
                            'amplification mode regions are not kept', run_key, project_id)
    return kept


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _checked(marker):
    if not isinstance(marker, dict) or marker.get('format') != FORMAT:
        raise MissingSampleRows(f'sample marker not understood: {marker!r}')
    return marker


def _read_once(samples, project_id, marker, projection):
    """The revision's documents in stored order, or None if they are not all there."""
    marker = _checked(marker)
    if not marker['sample_count']:
        return []
    found = list(samples.find({'project_id': project_id, 'revision': marker['revision']},
                              projection))
    if len(found) != marker['sample_count']:
        return None
    found.sort(key=lambda document: document['position'])
    return found


def read_samples(projects, doc, projection=None, read=_read_once):
    """``(marker, the sample documents of doc's version)``, all of them.

    *doc* is a project document carrying its marker.  A save that finished
    since *doc* was loaded has removed the revision it names; then the marker
    is read again, from the primary, and the current samples returned.  Raises
    ``MissingSampleRows`` if they cannot be found, or if the version has been
    deleted since.
    """
    project_id, marker = doc['_id'], doc[MARKER]
    samples = samples_of(projects)
    for _ in range(READ_ATTEMPTS):
        found = read(samples, project_id, marker, projection)
        if found is not None:
            return marker, found
        samples = primary(samples)
        fresh = primary(projects).find_one(
            {'_id': project_id}, {field: 1 for field in (MARKER, *TOMBSTONE_MARKER_FIELDS)})
        if fresh is None or MARKER not in fresh:
            gone = 'deleted' if fresh is None or is_tombstone(fresh) else 'left without a marker'
            raise MissingSampleRows(f'{describe(doc)} was {gone} after it was loaded')
        marker = fresh[MARKER]
    raise MissingSampleRows(
        f'{describe(doc)}: the sample documents its marker names are not all there '
        f'({marker!r})')


def _row_projection(fields=None):
    """The projection for whole rows, or for rows cut down to *fields*."""
    return {'run_key': 1, 'position': 1,
            **({'features': 1} if fields is None else {f'features.{field}': 1 for field in fields})}


def read_rows(projects, doc, fields=None):
    """``(marker, rows)``: *doc*'s rows as ``runs`` holds them, or cut down to
    *fields*, and the marker they were read under, which is newer than *doc*'s
    if a save came between."""
    marker, found = read_samples(projects, doc, _row_projection(fields))
    sample_rows = {document['run_key']: document['features'] for document in found}
    if count_features(sample_rows) != marker['feature_count']:
        raise MissingSampleRows(f'{describe(doc)}: {count_features(sample_rows)} feature rows '
                                f'stored, its marker says {marker!r}')
    return marker, sample_rows


def read_matching(projects, doc, condition, with_index=False):
    """``(index, matched)``: the samples matching *condition*, in stored order.

    *matched* is ``[(run key, rows)]``.  *index* is ``[(run key, first
    Sample_name)]`` for every sample, or None unless asked for.

    The matching samples are read first and the whole set counted after.
    Samples of a revision are only ever removed, never added, so a set that is
    complete afterwards was complete when they were read.  On the primary only:
    a replica could catch up between the two.
    """
    def read(samples, project_id, marker, _projection):
        samples, marker = primary(samples), _checked(marker)
        revision = {'project_id': project_id, 'revision': marker['revision']}
        if not marker['sample_count']:
            return [], []
        matched = sorted(samples.find({**revision, **condition},
                                      {'run_key': 1, 'position': 1, 'features': 1}),
                         key=lambda document: document['position'])
        if with_index:
            names = _read_once(samples, project_id, marker,
                               {'run_key': 1, 'position': 1, 'sample_name': 1})
            if names is None:
                return None
        else:
            names = []
            if samples.count_documents(revision) != marker['sample_count']:
                return None
        return names, matched

    _, (names, matched) = read_samples(projects, doc, read=read)
    return ([(d['run_key'], d.get('sample_name')) for d in names] if with_index else None,
            [(d['run_key'], d['features']) for d in matched])


def read_chosen(projects, doc, fields, choose):
    """``{run key: rows}`` of the samples *choose* picks, in stored order.

    *choose* is called with a run key and that sample's rows cut down to
    *fields*, for every sample of the version; only those it accepts are read
    whole.
    """
    def read(samples, project_id, marker, _projection):
        samples = primary(samples)      # as in read_matching
        found = _read_once(samples, project_id, marker,
                           _row_projection(fields))
        if found is None:
            return None
        if sum(len(d['features']) for d in found) != marker['feature_count']:
            raise MissingSampleRows(f'{describe(doc)}: not the {marker["feature_count"]} '
                                    f'feature rows its marker names')
        keys = [d['run_key'] for d in found if choose(d['run_key'], d['features'])]
        if not keys:
            return []
        chosen = list(samples.find({'project_id': project_id, 'revision': marker['revision'],
                                    'run_key': {'$in': keys}},
                                   {'run_key': 1, 'position': 1, 'features': 1}))
        # Fewer: a save removed the revision between the two reads.
        return chosen if len(chosen) == len(keys) else None

    _, chosen = read_samples(projects, doc, read=read)
    return {d['run_key']: d['features']
            for d in sorted(chosen, key=lambda document: document['position'])}


def read_sample_regions(projects, doc, sample_name):
    """The region records of *doc*'s version's samples named *sample_name*:
    ``[]`` when they have none.  One sample's, through the index on name, so
    that its page does not read every sample's.  Refused like rows when the
    version holds no sample of that name: a save may have replaced it."""
    def read(samples, project_id, marker, _projection):
        samples, marker = primary(samples), _checked(marker)
        found = list(samples.find({'project_id': project_id, 'revision': marker['revision'],
                                   'sample_name': sample_name},
                                  {'position': 1, REGIONS: 1}))
        if not found:
            return None
        found.sort(key=lambda document: document['position'])
        return [record for document in found for record in document.get(REGIONS) or []]

    _, records = read_samples(projects, doc, read=read)
    return records


def read_regions(projects, doc):
    """``{run key: region records}`` of *doc*'s version, samples without
    regions left out.  Refused like rows when the set is not all there."""
    def read(samples, project_id, marker, _projection):
        samples, marker = primary(samples), _checked(marker)
        expected = marker.get(REGION_SAMPLES, 0)
        if not expected:
            return {}
        found = list(samples.find({'project_id': project_id, 'revision': marker['revision'],
                                   REGIONS: {'$exists': True}},
                                  {'run_key': 1, 'position': 1, REGIONS: 1}))
        if len(found) != expected:
            return None
        found.sort(key=lambda document: document['position'])
        return {document['run_key']: document[REGIONS] for document in found}

    return read_samples(projects, doc, read=read)[1]


def any_row_has(projects, doc, field):
    """Whether any row of *doc*'s version carries *field*, whatever its value."""
    def read(samples, project_id, marker, _projection):
        samples, marker = primary(samples), _checked(marker)
        if not marker['sample_count']:
            return False
        revision = {'project_id': project_id, 'revision': marker['revision']}
        if samples.find_one({**revision, f'features.{field}': {'$exists': True}}, {'_id': 1}):
            return True
        # "No" takes a set that is all there.
        return False if samples.count_documents(revision) == marker['sample_count'] else None

    return read_samples(projects, doc, read=read)[1]


# ---------------------------------------------------------------------------
# Removing
# ---------------------------------------------------------------------------

def remove_samples(projects, project_id):
    """Remove every sample document of a version that is gone or a tombstone.

    Call it after the project document's own write.  Never raises."""
    return _discard(samples_of(projects), {'project_id': project_id},
                    f'deleted version {project_id}')


def leftovers(projects, min_age=SWEEP_MIN_AGE, now=None):
    """``[(project id, revision, why)]`` of every set no marker names.

    The sets are listed first and the markers read after, so a set that was
    current when listed and superseded since is at worst reported correctly as
    superseded.  A set above its marker, or with no marker to compare with, is
    reported only once its newest document is older than *min_age*: until then
    it may be a save in progress.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    samples = primary(samples_of(projects))
    sets = [(row['_id']['p'], row['_id']['r']) for row in samples.aggregate(
        [{'$group': {'_id': {'p': '$project_id', 'r': '$revision'}}}])]
    if not sets:
        return []
    owners = {doc['_id']: doc for doc in primary(projects).find({}, {MARKER: 1, FLOOR: 1})}

    found = []
    for project_id, revision in sets:
        owner = owners.get(project_id, {})
        if _revision_of(owner.get(MARKER)) == revision:
            continue
        if revision <= owner.get(FLOOR, 0):
            found.append((project_id, revision, 'superseded'))
            continue
        newest = samples.find_one({'project_id': project_id, 'revision': revision},
                                  {'_id': 1}, sort=[('_id', -1)])
        if newest is None or now - newest['_id'].generation_time < min_age:
            continue
        found.append((project_id, revision,
                      'its version is gone' if project_id not in owners
                      else 'never finished'))
    return found


def sweep(projects, min_age=SWEEP_MIN_AGE, now=None):
    """Remove every leftover set.  Returns how many sample documents went.

    For what an interruption left: a save or a delete that finishes removes its
    own leftovers.
    """
    removed = 0
    samples = samples_of(projects)
    for project_id, revision, why in leftovers(projects, min_age, now):
        # However late, a switch to this revision must not succeed once its
        # samples are gone.
        fenced = projects.update_one(
            {'_id': project_id, f'{MARKER}.revision': {'$ne': revision}},
            {'$max': {FLOOR: revision}}).matched_count
        if not fenced and primary(projects).find_one({'_id': project_id}, {'_id': 1}):
            continue            # switched to since it was listed
        count = _discard(samples, {'project_id': project_id, 'revision': revision},
                         f'revision {revision} of {project_id}')
        logging.warning('Removed %d leftover sample document(s) of project %s, '
                        'revision %s: %s', count, project_id, revision, why)
        removed += count
    return removed
