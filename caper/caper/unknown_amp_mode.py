"""AmpliconClassifier's adjacent unknown amplification mode regions on the site (#805).

When AC finds ecDNA or BFB in an amplicon, it puts the amplicon's other
copy-number-filtered segments in a feature named ``unknown_1``.  AC writes a
BED file and gene-list rows for it but no result-table row, so the site's
feature rows never held these genes.  Since aggregator 8.4.0, ``run.json``
carries them in a block of its own (``asa_unknown_amp_mode`` in the aggregator).

A region is not a feature.  It belongs to the ecDNA/BFB feature rows of its
amplicon (its parents), and nothing counts it.  Where it is stored, and why
not on the rows, is ``docs/unknown-features-plan.md``; in short:

- the records go on the sample documents (``project_samples.REGIONS``),
  one list per sample, carried over by every save;
- the project document says they are known (``project_samples.REGION_STATUS``)
  and lists their BEDs (``project_samples.REGION_FILES``), which is how the
  file checks find those.

This module turns the aggregator's block into what is stored.  It does no
database writes of its own: the caller stores the BEDs (so the upload's file
bookkeeping covers them) and saves the result with the rows.
"""

import json
import logging
import os

from bson import ObjectId

from .project_samples import REGION_FILES, REGION_STATUS, RUN_FILE_KEY
from .project_version_cleanup import REGION_FILE_KEYS

BLOCK_KEY = 'unknown_amp_mode'
"""The aggregator's key in ``run.json``."""

FORMAT = 1
"""The block format this module reads, and the stored records' format."""

BED_KEY = REGION_FILE_KEYS[0]
NOT_PROVIDED = 'Not Provided'


def read_run_file(run_file, parse_constant=None):
    """``(runs, block)`` from an open ``run.json``: its rows, keyed by string
    run keys, and its region block or None."""
    contents = json.load(run_file, parse_constant=parse_constant)
    runs = {str(key): features for key, features in contents[RUN_FILE_KEY].items()}
    return runs, contents.get(BLOCK_KEY)


def _sample_name(features):
    first = features[0] if features else {}
    return first.get('Sample name') or first.get('Sample_name')


def _feature_ids(features):
    return {str(row.get('Feature ID') or row.get('Feature_ID')) for row in features}


def _inside(results_dir, relative):
    """*relative* under *results_dir*, as a regular file there; ValueError if not.

    The path comes from run.json, which comes from an uploaded archive, and
    ``/upload_api/`` takes those without authentication: an absolute path or
    one climbing out with ``..`` would have the site store whatever it names.
    """
    root = os.path.realpath(results_dir)
    path = os.path.realpath(os.path.join(root, str(relative)))
    if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
        raise ValueError(f'not a file in the extracted results: {relative!r}')
    return path


def prepare(block, runs, results_dir, store_bed):
    """The regions of *runs* from the aggregator's *block*, BEDs stored.

    *runs* are the version's rows as the upload holds them, keyed by run key.
    *store_bed(path, sample_name)* stores one BED and returns its GridFS id;
    it may raise, and the region is then kept without one.

    Returns ``(regions, report)``: ``regions`` maps run keys to records, and
    is None when the block says nothing usable (absent, or another format):
    the version's regions are then not known, which is not "none".
    """
    if not isinstance(block, dict) or block.get('format') != FORMAT:
        if block is not None:
            logging.warning('run.json has adjacent unknown amplification mode regions '
                            'in a format this site does not read: %r',
                            block.get('format') if isinstance(block, dict) else type(block))
        return None, {}
    run_key_of = {}
    for run_key, features in runs.items():
        name = _sample_name(features)
        if name is not None:
            run_key_of.setdefault(str(name), run_key)
    report = {'regions': 0, 'samples': 0, 'without_bed': 0, 'not_in_project': 0,
              'without_parent_row': 0, 'beds_not_stored': 0}
    regions = {}
    for sample, records in sorted((block.get('regions') or {}).items()):
        run_key = run_key_of.get(str(sample))
        if run_key is None:
            # Removed from this version (samples_to_remove), or not one of its samples.
            report['not_in_project'] += len(records or ())
            continue
        feature_ids = _feature_ids(runs[run_key])
        for record in records or ():
            parents = [str(p) for p in record.get('parent_feature_ids') or ()]
            if not parents or not set(parents) & feature_ids:
                report['without_parent_row'] += 1
                continue
            bed = NOT_PROVIDED
            if record.get('bed_file'):
                try:
                    bed = store_bed(_inside(results_dir, record['bed_file']), str(sample))
                except Exception as error:
                    report['beds_not_stored'] += 1
                    logging.warning('Adjacent unknown amplification mode region BED %s of %s '
                                    'not stored: %s: %s', record['bed_file'], sample,
                                    type(error).__name__, error)
            if not isinstance(bed, ObjectId):
                report['without_bed'] += 1
            regions.setdefault(run_key, []).append({
                'amplicon_number': record.get('amplicon_number'),
                'feature': record.get('feature'),
                'parent_feature_ids': [p for p in parents if p in feature_ids],
                'genes': list(record.get('genes') or ()),
                'size_bp': record.get('size_bp'),
                BED_KEY: bed,
            })
            report['regions'] += 1
    report['samples'] = len(regions)
    return regions, report


def bed_ids(regions):
    """Every stored region BED id in *regions*."""
    return [record[BED_KEY] for records in (regions or {}).values()
            for record in records if isinstance(record.get(BED_KEY), ObjectId)]


def replace_bed_ids(regions, replacement):
    """Point records at re-stored files: *replacement* maps old ids to new."""
    for records in (regions or {}).values():
        for record in records:
            if record.get(BED_KEY) in replacement:
                record[BED_KEY] = replacement[record[BED_KEY]]


def project_fields(regions, runs, source):
    """The project document's fields for *regions*: the status and the BED list.

    *runs* are the rows as saved, so the list names each sample as the rows do.
    """
    files = []
    for run_key, records in regions.items():
        features = runs.get(run_key) or []
        name = _sample_name(features)
        for record in records:
            if isinstance(record.get(BED_KEY), ObjectId):
                files.append({'Sample_name': name, BED_KEY: record[BED_KEY]})
    status = {'format': FORMAT, 'regions': sum(len(records) for records in regions.values()),
              'samples': len(regions), 'source': source}
    return {REGION_STATUS: status, REGION_FILES: files}
