"""Adjacent unknown amplification mode regions for versions stored before they were (#805).

Every archive the site stores holds what AmpliconClassifier wrote: its gene
list and the regions' BED files, and, from aggregator 8.4.0 on, the regions
block in ``run.json``.  This reads them from the stored archive and saves them
the way an upload does (``unknown_amp_mode.prepare``), without aggregating
again: no new version, no change to anything a page counts.

One version at a time, oldest first, so that a version made from another can
take the identical BEDs its predecessor already holds (``version_file_sharing``),
as an upload does.  Each version is its own save, refused if the version was
saved by anyone else meanwhile; running again picks up where it stopped,
because a version whose regions are known is left alone.

**Which regions belong to the version.**  The archive's own ``run.json`` rows
decide, as they did when the version was uploaded: they name the samples and
their ecDNA/BFB features (the parents).  A region is kept only if the version's
stored rows still hold its sample under the same run key with the same number
of features, and a parent row of the same amplicon; anything else is counted
and left out.  An archive without a ``run.json`` is skipped: there is nothing
to tell its features by.

**What is left "not known"** rather than saved: a version still uploading
(its upload saves its regions), an archive without a ``run.json``, without any
AC gene list or region BED, or with one the aggregator could not read.  A
rerun looks at those again; nothing is turned from "not known" into "none".

**The undo record** is one JSON line per saved version: the fields as they were,
the BEDs written and those reused.  ``undo`` puts the fields back and removes
the written BEDs nothing names any more.
"""

import datetime
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile

from asa_unknown_amp_mode import (  # the aggregator's, so both read AC's files alike
    GENE_LIST_SUFFIX, find_inputs, is_region_bed, unknown_amp_mode_regions,
)
from bson import ObjectId

from . import project_samples, unknown_amp_mode
from .gridfs_backlinks import METADATA_FIELD, PROJECT_ID, REUSED_BY, put_with_backlink
from .project_samples import REGION_FILES, REGION_STATUS
from .project_status import is_tombstone
from .tar_safety import safe_extract_member
from .utils import nan_to_none
from .version_file_sharing import SHA256, PredecessorFiles, file_digest, files_still_needed

BED_KEY = unknown_amp_mode.BED_KEY

# What happened to one version.
SAVED = 'saved'
WOULD_SAVE = 'would save'
KNOWN = 'already known'
TOMBSTONE = 'tombstone'
NOT_CONVERTED = 'no sample documents'
NO_ARCHIVE = 'no archive'
NO_RUN_FILE = 'no run.json in the archive'
CHANGED = 'saved by someone else meanwhile; run again'
LISTED_WITHOUT_STATUS = 'lists region BEDs it does not account for; needs a look'
NOT_FINISHED = 'upload not finished, or failed'
NO_AC_FILES = 'no gene list or region BED in the archive'
UNREADABLE = 'an AC file could not be read; left not known'
FAILED = 'failed'

# Not saved, and so left "not known": a rerun looks at them again.
NOT_SAVED = (NO_RUN_FILE, NO_AC_FILES, UNREADABLE, CHANGED, LISTED_WITHOUT_STATUS, FAILED)


def _wanted(name):
    base = os.path.basename(name)
    if base.startswith('._'):
        return False    # macOS resource forks that tar on a Mac adds; never AC's
    return base == 'run.json' or base.endswith(GENE_LIST_SUFFIX) or is_region_bed(base)


_PARENT_FEATURE_ID = re.compile(r'^(?P<sample>.+)_amplicon\d+_(?:ecDNA|BFB)_\d+$')


def renamed_samples(archive_runs):
    """``{name in AC's files: Sample name in the rows}`` for samples renamed after AC ran.

    Aggregator 8.3.0 and later rename ``Feature ID``, the gene list and the
    result table along with ``Sample name``; earlier ones renamed only
    ``Sample name``, so in archives they wrote ``Feature ID`` still begins with
    the name AC wrote its files under (402 samples in the two dev versions
    with renamed samples, both from 2023-2024; measured 2026-12-23).  Only one-to-one pairs count; a name that pairs with
    two is left unmatched.
    """
    pairs = {}
    for rows in archive_runs.values():
        for row in rows or ():
            match = _PARENT_FEATURE_ID.match(str(row.get('Feature ID', '')))
            name = row.get('Sample name')
            if match and name is not None and match['sample'] != str(name):
                pairs.setdefault(match['sample'], set()).add(str(name))
    one_to_one = {ac: names.pop() for ac, names in pairs.items() if len(names) == 1}
    taken = [name for name in one_to_one.values()]
    return {ac: name for ac, name in one_to_one.items() if taken.count(name) == 1}


def _under_row_names(block, archive_runs):
    """*block* with regions filed under AC's names moved to the rows' names."""
    renamed = renamed_samples(archive_runs)
    if not renamed or not isinstance(block, dict) or not isinstance(block.get('regions'), dict):
        return block, 0
    row_names = {str(row.get('Sample name')) for rows in archive_runs.values() for row in rows or ()}
    regions, moved = {}, 0
    for sample, records in block['regions'].items():
        if str(sample) not in row_names and str(sample) in renamed:
            sample, moved = renamed[str(sample)], moved + 1
        regions.setdefault(sample, []).extend(records or ())
    return {**block, 'regions': regions}, moved


def _plain(name):
    """*name* as a path inside the extraction, or None for one that is not:
    absolute, or climbing out with ``..``.  Such members are skipped rather
    than extracted somewhere the code would then not look."""
    parts = name.replace('\\', '/').split('/')
    if name.startswith('/') or '..' in parts:
        return None
    kept = [part for part in parts if part not in ('', '.')]
    return os.path.join(*kept) if kept else None


def extract_inputs(fs, tarfile_id, into):
    """Extract the archive's ``run.json`` files, gene lists and region BEDs into *into*.

    Reads the archive once, as a stream: a large one never has to fit
    anywhere.  Returns the path of the ``run.json`` to use, or None: the one
    the upload reads (``results/run.json``) if there is one, else the
    shallowest.
    """
    run_files = []
    root = os.path.realpath(into)
    stored = fs.get(tarfile_id)
    try:
        with tarfile.open(fileobj=stored, mode='r|gz') as tar:
            for member in tar:
                relative = _plain(member.name)
                if relative is None or not member.isfile() or not _wanted(relative):
                    continue
                if safe_extract_member(tar, member, into, description=f'archive {tarfile_id}'):
                    path = os.path.realpath(os.path.join(root, relative))
                    if (os.path.basename(relative) == 'run.json' and os.path.isfile(path)
                            and os.path.commonpath([root, path]) == root):
                        run_files.append((relative, path))
    finally:
        stored.close()
    run_files.sort(key=lambda found: (found[0] != os.path.join('results', 'run.json'),
                                      found[0].count(os.sep), found[0]))
    return run_files[0][1] if run_files else None


def block_from_archive(run_file, archive_runs, block, root):
    """``(block, base)``: the archive's regions block, and the directory its
    BED paths are relative to.

    Its own block if ``run.json`` has one; else worked out with the
    aggregator's function from AC's files under the results, or, for older
    layouts that keep them beside the results, anywhere in the extraction
    *root*, never above it.  ``(None, None)`` when there are no AC files.
    """
    results_dir = os.path.dirname(run_file)
    if block is not None:
        return _under_row_names(block, archive_runs)[0], results_dir
    base = results_dir
    gene_lists, beds = find_inputs(base)
    if not gene_lists and not beds:
        base = root
        gene_lists, beds = find_inputs(base)
    if not gene_lists and not beds:
        return None, None
    # The aggregator reads amplicon numbers as ints; older stored run.json files
    # hold floats (3.0), which it would take for no number and drop every region.
    rows = [{**row, 'AA amplicon number': amplicon_int(row.get('AA amplicon number'))}
            if isinstance(row.get('AA amplicon number'), float) else row
            for found in archive_runs.values() for row in found or ()]
    # Each parent row once more under the name AC used, so a renamed sample's
    # regions find their parents; they are then filed under the row's name.
    ac_name = {name: ac for ac, name in renamed_samples(archive_runs).items()}
    rows += [{**row, 'Sample name': ac_name[str(row.get('Sample name'))]}
             for row in rows if str(row.get('Sample name')) in ac_name]
    made = unknown_amp_mode_regions(gene_lists, beds, rows, relative_to=base)
    made, moved = _under_row_names(made, archive_runs)
    made.setdefault('report', {})['renamed_samples'] = moved
    return made, base


def amplicon_int(value):
    """An AA amplicon number as an int: ``3``, ``'3'``, ``'amplicon3'``, and the
    ``3.0`` that older stored run.json files hold; None for anything else."""
    text = str(value).strip()
    if text.startswith('amplicon'):
        text = text[len('amplicon'):]
    try:
        return int(text)
    except ValueError:
        try:
            number = float(text)
        except ValueError:
            return None
        return int(number) if number.is_integer() else None


def _parent_amplicons(rows):
    found = set()
    for row in rows or ():
        if str(row.get('Classification', '')).strip() in ('ecDNA', 'BFB'):
            amplicon = amplicon_int(row.get('AA_amplicon_number', row.get('AA amplicon number')))
            if amplicon is not None:
                found.add(amplicon)
    return found


def _feature_ids(rows):
    return {str(row.get('Feature_ID', row.get('Feature ID'))) for row in rows or ()}


def kept_for_version(regions, archive_runs, stored_rows, report):
    """*regions* cut to those whose sample and parent the stored rows still hold.

    The same sample: the same run key, the same number of feature rows, and
    every parent among its Feature IDs (an alias remap at upload renames the
    sample, never its Feature IDs).  The same parent: an ecDNA/BFB row of the
    region's amplicon.
    """
    kept = {}
    for run_key, records in regions.items():
        stored = stored_rows.get(run_key)
        if stored is None or len(stored) != len(archive_runs.get(run_key) or ()):
            report['sample_differs'] += len(records)
            continue
        amplicons, feature_ids = _parent_amplicons(stored), _feature_ids(stored)
        for record in records:
            if (record.get('amplicon_number') in amplicons
                    and set(record.get('parent_feature_ids') or ()) <= feature_ids
                    and record.get('parent_feature_ids')):
                kept.setdefault(run_key, []).append(record)
            else:
                report['parent_differs'] += 1
    return kept


class _Pending:
    """A BED to store once the records it belongs to are known to be kept."""

    def __init__(self, path, sample_name):
        self.path, self.sample_name = path, sample_name


class BedStore:
    """Stores a version's region BEDs as an upload would, reusing what it can.

    In order: a file the version already lists with the same content (so
    running again stores nothing twice), the predecessor's identical file,
    else a new one.
    """

    def __init__(self, projects, fs, fs_files, doc):
        self.fs, self.fs_files, self.version_id = fs, fs_files, doc['_id']
        self.written, self.reused = [], []
        self.listed = {}
        listed_ids = [entry.get(BED_KEY) for entry in doc.get(REGION_FILES) or ()]
        listed_ids = [i for i in listed_ids if isinstance(i, ObjectId)]
        # The version's own region BEDs: those it lists, and any a run that was
        # stopped before its save wrote for it (their backlink says so), so
        # running again stores nothing twice and leaves nothing behind.
        own = {'$or': [{'_id': {'$in': listed_ids}},
                       {f'{METADATA_FIELD}.{PROJECT_ID}': doc['_id'],
                        f'{METADATA_FIELD}.feature_key': BED_KEY}]}
        rows = list(fs_files.find(own, {'length': 1, f'{METADATA_FIELD}.{SHA256}': 1}))
        # Listed files first, so one the version names is always the one used.
        rows.sort(key=lambda row: row['_id'] not in set(listed_ids))
        for row in rows:
            sha256 = (row.get(METADATA_FIELD) or {}).get(SHA256)
            if sha256:
                self.listed.setdefault((sha256, row.get('length')), row['_id'])
        # Every one of its files the version does not list: used if their
        # content is wanted, removed otherwise.
        self.adopted = [row['_id'] for row in rows if row['_id'] not in set(listed_ids)]
        self.predecessor = PredecessorFiles(projects, fs_files, doc['_id'])

    def store(self, pending):
        with open(pending.path, 'rb') as bed:
            sha256, length = file_digest(bed)
            own = self.listed.get((sha256, length))
            if own is not None:
                return own
            reused = self.predecessor.claim(sha256, length, None, pending.sample_name, BED_KEY)
            if reused is not None:
                self.reused.append(reused)
                return reused
            new_id = put_with_backlink(self.fs, bed, project_id=self.version_id,
                                       sample_name=pending.sample_name, feature_key=BED_KEY,
                                       sha256=sha256)
            self.written.append(new_id)
            return new_id

    def lost(self):
        """Reused files deleted since they were claimed."""
        return self.predecessor.missing(self.reused) if self.reused else set()


def _new_report():
    return {'regions': 0, 'samples': 0, 'beds_written': 0, 'beds_reused': 0,
            'sample_differs': 0, 'parent_differs': 0, 'beds_not_stored': 0,
            'not_in_project': 0, 'without_parent_row': 0}


def _still_uploading(doc):
    return (doc.get('FINISHED?') is False or doc.get('aggregation_in_progress')
            or doc.get('aggregation_failed'))


def backfill_version(projects, fs, fs_files, doc, *, apply, undo_log=None, delete_file=None, tmp_root=None):
    """Work out, and with *apply* save, one version's regions.  Returns ``(outcome, report)``.

    Only a version whose AC files were all read is saved: one with none, or
    with one that could not be read, stays "not known" rather than becoming
    "known, with fewer".
    """
    report = _new_report()
    if is_tombstone(doc):
        return TOMBSTONE, report
    if _still_uploading(doc):
        # Its upload saves the regions itself; a backfill now would be overwritten
        # by the upload's rows, or would leave a status the upload carries over.
        return NOT_FINISHED, report
    if project_samples.MARKER not in doc:
        return NOT_CONVERTED, report
    if project_samples.regions(doc) is not None:
        return KNOWN, report
    if not isinstance(doc.get('tarfile'), ObjectId):
        return NO_ARCHIVE, report

    work = tempfile.mkdtemp(prefix='unknown-amp-mode.', dir=tmp_root)
    bed_store = None
    try:
        run_file = extract_inputs(fs, doc['tarfile'], work)
        if run_file is None:
            return NO_RUN_FILE, report
        with open(run_file) as handle:
            archive_runs, own_block = unknown_amp_mode.read_run_file(handle, parse_constant=nan_to_none)
        block, base = block_from_archive(run_file, archive_runs, own_block, work)
        if block is None:
            return NO_AC_FILES, report
        made = (block.get('report') or {}) if isinstance(block, dict) else {}
        report['from'] = 'run.json' if own_block is not None else 'AC files'
        # Worked out here, a skipped file leaves the regions not known.  An
        # archive's own block is taken as its upload took it.
        if own_block is None and (made.get('gene_lists_skipped') or made.get('beds_skipped')):
            report['skipped'] = [entry.get('file') for entry in
                                 (made.get('gene_lists_skipped') or []) + (made.get('beds_skipped') or [])]
            return UNREADABLE, report
        regions, prepared = unknown_amp_mode.prepare(
            block, archive_runs, base, lambda path, sample: _Pending(path, sample))
        if regions is None:
            return UNREADABLE, report
        for key in ('beds_not_stored', 'not_in_project', 'without_parent_row'):
            report[key] = prepared.get(key, 0)
        report['dropped_without_parent'] = len(made.get('dropped_without_parent') or ())
        report['renamed_samples'] = made.get('renamed_samples', 0)
        stored_rows = project_samples.rows(doc)
        regions = kept_for_version(regions, archive_runs, stored_rows, report)
        report['regions'] = sum(len(records) for records in regions.values())
        report['samples'] = len(regions)

        entries_before = list(doc.get(REGION_FILES) or ())
        listed_before = {entry.get(BED_KEY) for entry in entries_before}
        if not apply:
            # At most: a predecessor saved earlier in the same run may share
            # some, and a dry run has stored none to share (1,113 of 5,144 on
            # dev, 2026-12-23).
            report['beds_to_store_at_most'] = sum(isinstance(r[BED_KEY], _Pending)
                                                  for records in regions.values() for r in records)
            report['listed_before'] = len(entries_before)
            return WOULD_SAVE, report

        bed_store = BedStore(projects, fs, fs_files, doc)
        try:
            for records in regions.values():
                for record in records:
                    if isinstance(record[BED_KEY], _Pending):
                        try:
                            record[BED_KEY] = bed_store.store(record[BED_KEY])
                        except Exception as error:
                            logging.warning('Region BED of %s not stored: %s: %s',
                                            doc['_id'], type(error).__name__, error)
                            record[BED_KEY] = unknown_amp_mode.NOT_PROVIDED
                            report['beds_not_stored'] += 1
            used = {record[BED_KEY] for records in regions.values() for record in records}
            # Files a stopped run wrote for this version: kept where used, and
            # removed where not, as nothing names them.
            adopted = [i for i in bed_store.adopted if i in used]
            _remove_unnamed(projects, [i for i in bed_store.adopted if i not in used],
                            delete_file, doc)
            report['beds_written'] = len(bed_store.written) + len(adopted)
            report['beds_reused'] = len(bed_store.reused)

            fields = unknown_amp_mode.project_fields(regions, stored_rows, 'backfill')
            listed_now = {entry[BED_KEY] for entry in fields[REGION_FILES]}
            if listed_before - listed_now - {None}:
                _discard(bed_store, delete_file)
                return LISTED_WITHOUT_STATUS, report
            if bed_store.lost():
                _discard(bed_store, delete_file)
                return CHANGED, report
        except Exception:
            _discard(bed_store, delete_file)
            raise

        before = {'project_id': str(doc['_id']),
                  'at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                  'revision_before': doc[project_samples.MARKER].get('revision'),
                  'status_before': doc.get(REGION_STATUS),
                  'files_before': [{'Sample_name': entry.get('Sample_name'),
                                    'id': str(entry[BED_KEY])} for entry in entries_before
                                   if isinstance(entry.get(BED_KEY), ObjectId)],
                  'written': [str(i) for i in bed_store.written + adopted],
                  'reused': [str(i) for i in bed_store.reused]}
        try:
            project_samples.save_rows(projects, {'_id': doc['_id']}, stored_rows, fields,
                                      read_from_doc=doc, regions=regions)
        except project_samples.SaveConflict:
            _discard(bed_store, delete_file)
            return CHANGED, report
        except Exception:
            # Whether the save went through is not known: the files stay, and the
            # undo record says what they are.  Running again adopts them.
            if undo_log is not None:
                undo_log.write(json.dumps({**before, 'outcome_unknown': True}) + '\n')
                undo_log.flush()
            raise
        if undo_log is not None:
            undo_log.write(json.dumps(before) + '\n')
            undo_log.flush()
        return SAVED, report
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _remove_unnamed(projects, file_ids, delete_file, version):
    """Remove those of *file_ids* that nothing needs.

    Kept if any project document lists it as a region BED, or if
    ``files_still_needed`` says another document of *version*'s chain names it
    or a version still being written has claimed it.
    """
    if delete_file is None or not file_ids:
        return
    needed = files_still_needed(projects, projects.database['fs.files'], version, file_ids)
    for file_id in file_ids:
        if file_id in needed:
            continue
        if not projects.count_documents({f'{REGION_FILES}.{BED_KEY}': file_id}):
            try:
                delete_file(file_id)
            except Exception:
                logging.exception('Could not remove the unnamed region BED %s', file_id)


def _discard(bed_store, delete_file):
    """Remove the BEDs this run wrote for a version it then did not save."""
    if delete_file is None:
        return
    for file_id in bed_store.written:
        try:
            delete_file(file_id)
        except Exception:
            logging.exception('Could not remove the unsaved region BED %s', file_id)


def candidates(projects, ids=None):
    """Version ids in creation order: a predecessor always before its successors."""
    query = {'_id': {'$in': ids}} if ids else {}
    return [doc['_id'] for doc in projects.find(query, {'_id': 1}).sort('_id', 1)]


def load(projects, project_id):
    return projects.find_one({'_id': project_id}, project_samples.WHOLE_DOCUMENT)


def undo_version(projects, entry, delete_file):
    """Put one version back as the undo record *entry* says it was.  Returns an outcome.

    A version saved again since, by anything but this backfill, is left alone.
    Either way the BEDs the entry says were written are removed where no
    project document names them: that is also what clears the files of a run
    whose save never landed.
    """
    project_id = ObjectId(entry['project_id'])
    doc = load(projects, project_id)
    outcome = None
    if doc is None or is_tombstone(doc):
        outcome = 'gone'
    else:
        status = doc.get(REGION_STATUS) or {}
        listed = {str(e.get(BED_KEY)) for e in doc.get(REGION_FILES) or ()
                  if isinstance(e.get(BED_KEY), ObjectId)}
        ours = (set(entry['written']) | set(entry['reused'])
                | {before['id'] for before in entry['files_before']})
        if status.get('source') != 'backfill' or not listed <= ours:
            outcome = 'changed since; left alone'
    if outcome is None:
        set_fields, unset_fields = {}, []
        if entry.get('status_before') is None:
            unset_fields.append(REGION_STATUS)
        else:
            set_fields[REGION_STATUS] = entry['status_before']
        if entry['files_before']:
            # Only for a version whose regions were lost to a `runs`-mode save.
            set_fields[REGION_FILES] = [{'Sample_name': before['Sample_name'],
                                         BED_KEY: ObjectId(before['id'])}
                                        for before in entry['files_before']]
        else:
            unset_fields.append(REGION_FILES)
        project_samples.save_rows(projects, {'_id': project_id}, project_samples.rows(doc),
                                  set_fields, unset_fields, read_from_doc=doc, regions={})
        outcome = 'undone'
        # This version no longer takes them; a hint only (documents decide).
        files = projects.database['fs.files']
        for file_id in map(ObjectId, entry['reused']):
            files.update_one({'_id': file_id},
                             {'$pull': {f'{METADATA_FIELD}.{REUSED_BY}': project_id}})
    _remove_unnamed(projects, [ObjectId(i) for i in entry['written']], delete_file,
                    doc or {'_id': project_id})
    return outcome
