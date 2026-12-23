"""The backfill of adjacent unknown amplification mode regions for stored versions (#805).

The fixture project is uploaded as the site does it, which stores its regions;
each test then makes it look like a version stored before that, and backfills.
"""

import collections
import json

import pytest
from bson import ObjectId
from django.core.management import call_command

from caper import project_samples
from caper import unknown_amp_mode, unknown_amp_mode_backfill as backfill
from caper.project_samples import REGION_FILES, REGION_STATUS
from caper.utils import db_handle_primary, delete_gridfs_file, fs_handle

from test_unknown_amp_mode import stores_regions, uploaded  # noqa: F401  (fixtures)

BED_KEY = unknown_amp_mode.BED_KEY


# ---------------------------------------------------------------------------
# Which regions are kept
# ---------------------------------------------------------------------------

def _row(amplicon, cls='ecDNA'):
    return {'Sample_name': 'S1', 'Classification': cls, 'AA_amplicon_number': amplicon,
            'Feature_ID': f'S1_amplicon{amplicon}_{cls}_1'}


def _region(amplicon, cls='ecDNA'):
    return {'amplicon_number': amplicon, 'parent_feature_ids': [f'S1_amplicon{amplicon}_{cls}_1'],
            BED_KEY: 'Not Provided'}


def _report():
    return {'sample_differs': 0, 'parent_differs': 0}


def test_regions_are_kept_where_the_stored_rows_still_hold_sample_and_parent():
    archive = {'sample_1': [{}, {}], 'sample_2': [{}], 'sample_3': [{}]}
    stored = {'sample_1': [_row(1), _row(2, 'Linear')], 'sample_2': [_row(1, 'BFB')],
              'sample_3': [_row(1), _row(4)]}
    report = _report()
    other_parent = {**_region(1), 'parent_feature_ids': ['S7_amplicon1_ecDNA_1']}
    kept = backfill.kept_for_version(
        {'sample_1': [_region(1), _region(2), other_parent], 'sample_2': [_region(1, 'BFB')],
         'sample_3': [_region(1)], 'sample_9': [_region(1)]},
        archive, stored, report)
    # sample_1 amplicon 2 has no ecDNA/BFB row, and other_parent names a feature
    # the sample does not have; sample_3 has another row count; sample_9 is not
    # in the version.
    assert kept == {'sample_1': [_region(1)], 'sample_2': [_region(1, 'BFB')]}
    assert report == {'sample_differs': 2, 'parent_differs': 2}


# ---------------------------------------------------------------------------
# Against an uploaded project
# ---------------------------------------------------------------------------

def _without_beds(regions):
    return {key: [{k: v for k, v in record.items() if k != BED_KEY} for record in records]
            for key, records in regions.items()}


def _bed_bytes(regions):
    return sorted(fs_handle.get(record[BED_KEY]).read()
                  for records in regions.values() for record in records
                  if isinstance(record[BED_KEY], ObjectId))


def _forget(collection, project_id):
    """Make the version look stored before regions were: none known, no BEDs."""
    doc = collection.find_one({'_id': project_id})
    beds = [entry[BED_KEY] for entry in doc[REGION_FILES]]
    project_samples.save_rows(collection, {'_id': project_id}, project_samples.rows(doc), {},
                              [REGION_STATUS, REGION_FILES], read_from_doc=doc, regions={})
    for bed in beds:
        delete_gridfs_file(bed)
    return beds


def _backfill(*args):
    call_command('unknown_amp_mode', 'backfill', '--expect-db', db_handle_primary.name, *args)


@pytest.fixture
def at_upload(uploaded, mongo_collection):
    """The regions as the upload stored them, before they are forgotten."""
    doc = mongo_collection.find_one({'_id': uploaded})
    regions = project_samples.regions(doc)
    assert regions, 'the fixture project has no regions'
    return regions, _bed_bytes(regions)


@pytest.mark.slow
@pytest.mark.integration
@pytest.mark.parametrize('archive_block', [True, False], ids=['run.json block', 'from AC files'])
def test_a_backfill_gives_what_the_upload_stored(
        uploaded, at_upload, mongo_collection, tmp_path, monkeypatch, archive_block):
    regions, beds = at_upload
    _forget(mongo_collection, uploaded)
    assert project_samples.regions(mongo_collection.find_one({'_id': uploaded})) is None
    if not archive_block:
        # An archive from before aggregator 8.4.0: the aggregator's function
        # works the regions out from AC's own files instead.
        real = unknown_amp_mode.read_run_file
        monkeypatch.setattr(unknown_amp_mode, 'read_run_file',
                            lambda handle, **kw: (real(handle, **kw)[0], None))
    log = tmp_path / 'undo.jsonl'
    _backfill('--project', str(uploaded), '--apply', '--undo-log', str(log))

    doc = mongo_collection.find_one({'_id': uploaded})
    assert doc[REGION_STATUS]['source'] == 'backfill'
    found = project_samples.regions(doc)
    assert _without_beds(found) == _without_beds(regions)
    assert _bed_bytes(found) == beds
    (entry,) = [json.loads(line) for line in log.read_text().splitlines()]
    assert entry['status_before'] is None and len(entry['written']) == len(beds)


@pytest.mark.slow
@pytest.mark.integration
def test_a_dry_run_writes_nothing(uploaded, at_upload, mongo_collection, tmp_path):
    _forget(mongo_collection, uploaded)
    before = mongo_collection.find_one({'_id': uploaded})
    files = db_handle_primary['fs.files'].estimated_document_count()
    _backfill('--project', str(uploaded))
    assert mongo_collection.find_one({'_id': uploaded}) == before
    assert db_handle_primary['fs.files'].estimated_document_count() == files


@pytest.mark.slow
@pytest.mark.integration
def test_running_again_stores_nothing_twice(uploaded, at_upload, mongo_collection, tmp_path):
    """Known versions are left alone; one whose regions were lost to a `runs`-mode
    save gets them back with the BEDs it still lists."""
    log = tmp_path / 'undo.jsonl'
    _backfill('--project', str(uploaded), '--apply', '--undo-log', str(log))
    assert not log.exists() or not log.read_text().strip(), 'a known version was saved again'

    doc = mongo_collection.find_one({'_id': uploaded})
    listed = [entry[BED_KEY] for entry in doc[REGION_FILES]]
    # As a `runs`-mode save leaves it: the status counts samples the revision does not.
    project_samples.save_rows(mongo_collection, {'_id': uploaded}, project_samples.rows(doc), {},
                              read_from_doc=doc, regions={})
    assert project_samples.regions(mongo_collection.find_one({'_id': uploaded})) is None
    _backfill('--project', str(uploaded), '--apply', '--undo-log', str(log))
    doc = mongo_collection.find_one({'_id': uploaded})
    assert sorted(entry[BED_KEY] for entry in doc[REGION_FILES]) == sorted(listed)
    (entry,) = [json.loads(line) for line in log.read_text().splitlines()]
    assert entry['written'] == [] and entry['reused'] == []


@pytest.mark.slow
@pytest.mark.integration
def test_undo_puts_the_version_back_and_removes_the_beds(uploaded, at_upload, mongo_collection, tmp_path):
    _forget(mongo_collection, uploaded)
    before = project_samples.rows(mongo_collection.find_one({'_id': uploaded}))
    log = tmp_path / 'undo.jsonl'
    _backfill('--project', str(uploaded), '--apply', '--undo-log', str(log))
    written = [ObjectId(i) for i in json.loads(log.read_text())['written']]
    assert written and all(fs_handle.exists(i) for i in written)

    call_command('unknown_amp_mode', 'undo', '--expect-db', db_handle_primary.name,
                 '--undo-log', str(log), '--apply')
    doc = mongo_collection.find_one({'_id': uploaded})
    assert REGION_STATUS not in doc and REGION_FILES not in doc
    assert project_samples.regions(doc) is None
    assert project_samples.rows(doc) == before
    assert not any(fs_handle.exists(i) for i in written)


@pytest.mark.slow
@pytest.mark.integration
def test_the_report_counts_known_versions(uploaded, at_upload, capsys):
    call_command('unknown_amp_mode', 'report', '--expect-db', db_handle_primary.name,
                 '--project', str(uploaded))
    assert "'known': 1" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Archives
# ---------------------------------------------------------------------------

import io
import os
import tarfile


def _archive(members):
    """A stored .tar.gz holding *members* (name -> text)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as tar:
        for name, text in members.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    buffer.seek(0)
    return fs_handle.put(buffer)


@pytest.fixture
def stored_archive():
    made = []

    def make(members):
        made.append(_archive(members))
        return made[-1]
    yield make
    for file_id in made:
        delete_gridfs_file(file_id)


@pytest.mark.integration
def test_members_outside_the_extraction_are_skipped(stored_archive, tmp_path):
    archive = stored_archive({'/abs/run.json': '{"runs": {}}', '../up/run.json': '{"runs": {}}',
                              'results/run.json': '{"runs": {}}'})
    assert backfill.extract_inputs(fs_handle, archive, str(tmp_path)) == str(
        tmp_path / 'results' / 'run.json')
    assert not (tmp_path.parent / 'up').exists()


@pytest.mark.integration
def test_the_upload_s_run_json_is_preferred_to_a_shallower_one(stored_archive, tmp_path):
    archive = stored_archive({'run.json': '{"runs": {}}', 'results/run.json': '{"runs": {}}'})
    assert backfill.extract_inputs(fs_handle, archive, str(tmp_path)).endswith(
        os.path.join('results', 'run.json'))


@pytest.mark.integration
def test_ac_files_are_looked_for_inside_the_extraction_only(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    (work / 'run.json').write_text('{"runs": {}}')
    # A gene list beside the extraction, as another job's would be in the temp dir.
    (tmp_path / 'other_gene_list.tsv').write_text('sample_name\tamplicon_number\tfeature\tgene\n')
    assert backfill.block_from_archive(str(work / 'run.json'), {}, None, str(work)) == (None, None)


GENES = ('sample_name\tamplicon_number\tfeature\tgene\tgene_cn\ttruncated\tis_canonical_oncogene\tncbi_id\n'
         'S1\tamplicon1\tunknown_1\tCCND1\t9.0\tNone\tTrue\tNone\n')
RUN = json.dumps({'runs': {'sample_1': [{'Sample name': 'S1', 'Feature ID': 'S1_amplicon1_ecDNA_1',
                                          'Classification': 'ecDNA', 'AA amplicon number': 1}]}})


@pytest.mark.integration
def test_ac_files_beside_the_results_give_regions_with_their_beds(tmp_path):
    work = tmp_path / 'work'
    (work / 'results').mkdir(parents=True)
    (work / 'results' / 'run.json').write_text(RUN)
    (work / 'classification').mkdir()
    (work / 'classification' / 'p_gene_list.tsv').write_text(GENES)
    (work / 'classification' / 'S1_amplicon1_unknown_1_intervals.bed').write_text('chr11\t1\t500\n')
    archive_runs = json.loads(RUN)['runs']
    block, base = backfill.block_from_archive(str(work / 'results' / 'run.json'), archive_runs,
                                              None, str(work))
    assert base == str(work)
    seen = []
    regions, _ = unknown_amp_mode.prepare(block, archive_runs, base,
                                          lambda path, sample: seen.append(path) or ObjectId())
    assert seen == [os.path.realpath(work / 'classification' / 'S1_amplicon1_unknown_1_intervals.bed')]
    assert regions['sample_1'][0]['genes'][0]['gene'] == 'CCND1'


def _version(archive, **extra):
    return {'_id': ObjectId(), 'tarfile': archive, 'delete': False, 'current': True,
            project_samples.MARKER: {'format': 1, 'revision': 1, 'sample_count': 1,
                                     'feature_count': 1}, **extra}


@pytest.mark.integration
@pytest.mark.parametrize('extra', [{'FINISHED?': False}, {'aggregation_in_progress': True},
                                   {'aggregation_failed': True}])
def test_a_version_still_uploading_is_left_to_its_upload(extra):
    outcome, _ = backfill.backfill_version(None, fs_handle, None, _version(ObjectId(), **extra),
                                           apply=True)
    assert outcome == backfill.NOT_FINISHED


@pytest.mark.integration
@pytest.mark.parametrize('members, outcome', [
    ({'results/run.json': RUN}, backfill.NO_AC_FILES),
    ({'results/run.json': RUN, 'results/c/p_gene_list.tsv': 'a\x00b'}, backfill.UNREADABLE),
], ids=['no AC files', 'unreadable gene list'])
def test_a_version_whose_ac_files_are_missing_or_unreadable_stays_not_known(
        stored_archive, members, outcome):
    assert backfill.backfill_version(None, fs_handle, None, _version(stored_archive(members)),
                                     apply=True)[0] == outcome


@pytest.mark.slow
@pytest.mark.integration
def test_files_a_stopped_run_wrote_are_taken_up_not_stored_again(
        uploaded, at_upload, mongo_collection, tmp_path):
    """A run killed between storing the BEDs and saving leaves them named by
    nothing; the next run uses them instead of storing copies."""
    _forget(mongo_collection, uploaded)
    _, beds = at_upload
    # What the stopped run had stored, under the version's own backlink.
    from caper.gridfs_backlinks import put_with_backlink
    from caper.version_file_sharing import file_digest
    left = []
    for content in beds:
        handle = io.BytesIO(content)
        sha256, _ = file_digest(handle)
        left.append(put_with_backlink(fs_handle, handle, project_id=uploaded, sample_name='x',
                                      feature_key=BED_KEY, sha256=sha256))
    log = tmp_path / 'undo.jsonl'
    _backfill('--project', str(uploaded), '--apply', '--undo-log', str(log))
    doc = mongo_collection.find_one({'_id': uploaded})
    assert sorted(entry[BED_KEY] for entry in doc[REGION_FILES]) == sorted(set(left))
    (entry,) = [json.loads(line) for line in log.read_text().splitlines()]
    assert sorted(entry['written']) == sorted(map(str, set(left)))


@pytest.mark.slow
@pytest.mark.integration
def test_undo_of_an_entry_whose_save_never_landed_removes_its_files(
        uploaded, at_upload, mongo_collection, tmp_path):
    from caper.gridfs_backlinks import put_with_backlink
    stray = put_with_backlink(fs_handle, io.BytesIO(b'chr1\t1\t2\n'), project_id=uploaded,
                              feature_key=BED_KEY)
    log = tmp_path / 'undo.jsonl'
    log.write_text(json.dumps({'project_id': str(uploaded), 'status_before': None,
                               'files_before': [], 'written': [str(stray)], 'reused': [],
                               'outcome_unknown': True}) + '\n')
    call_command('unknown_amp_mode', 'undo', '--expect-db', db_handle_primary.name,
                 '--undo-log', str(log), '--apply')
    # The version keeps the regions its upload stored; the stray file is gone.
    assert project_samples.regions(mongo_collection.find_one({'_id': uploaded}))
    assert not fs_handle.exists(stray)


@pytest.mark.integration
def test_an_archive_made_from_a_directory_s_dot_is_read(stored_archive, tmp_path):
    """`tar czf x.tgz -C dir .` makes '.' and './'-prefixed members."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as tar:
        info = tarfile.TarInfo('.')
        info.type = tarfile.DIRTYPE
        tar.addfile(info)
        data = b'{"runs": {}}'
        info = tarfile.TarInfo('./results/run.json')
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    buffer.seek(0)
    archive = fs_handle.put(buffer)
    try:
        assert backfill.extract_inputs(fs_handle, archive, str(tmp_path)) == str(
            tmp_path / 'results' / 'run.json')
    finally:
        delete_gridfs_file(archive)


# ---------------------------------------------------------------------------
# Samples renamed to aliases after AC ran (PCAWG-Kim2023 on dev, 12-23: 0 of
# 313 samples matched by name, all 1,155 regions dropped)
# ---------------------------------------------------------------------------

ALIASED = {'sample_1': [{'Sample name': 'ALIAS1', 'Feature ID': 'U1_amplicon1_ecDNA_1',
                         'Classification': 'ecDNA', 'AA amplicon number': 1},
                        {'Sample name': 'ALIAS1', 'Feature ID': 'U1_amplicon2_Linear_1',
                         'Classification': 'Linear amplification', 'AA amplicon number': 2}]}


def test_a_renamed_sample_pairs_with_the_name_its_feature_ids_begin_with():
    assert backfill.renamed_samples(ALIASED) == {'U1': 'ALIAS1'}
    assert backfill.renamed_samples(json.loads(RUN)['runs']) == {}


def test_a_name_that_pairs_with_two_is_left_unmatched():
    runs = {'a': [{'Sample name': 'X', 'Feature ID': 'U1_amplicon1_ecDNA_1'}],
            'b': [{'Sample name': 'Y', 'Feature ID': 'U1_amplicon2_BFB_1'}],
            'c': [{'Sample name': 'Z', 'Feature ID': 'U2_amplicon1_ecDNA_1'},
                  {'Sample name': 'Z', 'Feature ID': 'U3_amplicon1_ecDNA_1'}]}
    assert backfill.renamed_samples(runs) == {}


@pytest.mark.integration
def test_a_renamed_sample_s_regions_are_found_and_filed_under_its_alias(tmp_path):
    work = tmp_path / 'work'
    (work / 'results').mkdir(parents=True)
    (work / 'results' / 'run.json').write_text(json.dumps({'runs': ALIASED}))
    (work / 'results' / 'U1_gene_list.tsv').write_text(GENES.replace('S1\t', 'U1\t'))
    (work / 'results' / 'U1_amplicon1_unknown_1_intervals.bed').write_text('chr11\t1\t500\n')
    block, base = backfill.block_from_archive(str(work / 'results' / 'run.json'), ALIASED,
                                              None, str(work))
    assert list(block['regions']) == ['ALIAS1'] and block['report']['renamed_samples'] == 1
    regions, report = unknown_amp_mode.prepare(block, ALIASED, base, lambda path, sample: ObjectId())
    assert report['not_in_project'] == 0
    (record,) = regions['sample_1']
    assert record['parent_feature_ids'] == ['U1_amplicon1_ecDNA_1']
    assert isinstance(record[BED_KEY], ObjectId)


def test_an_archive_s_own_block_under_ac_names_is_filed_under_aliases():
    block = {'format': 1, 'regions': {'U1': [{'amplicon_number': 1}]}, 'report': {}}
    moved, count = backfill._under_row_names(block, ALIASED)
    assert list(moved['regions']) == ['ALIAS1'] and count == 1
    assert list(block['regions']) == ['U1']     # the caller's block is not changed


def test_resource_forks_are_not_taken_for_ac_files():
    assert not backfill._wanted('c/._COLO320DM_LC_gene_list.tsv')
    assert not backfill._wanted('c/._COLO320DM_LC_amplicon1_unknown_1_intervals.bed')
    assert backfill._wanted('c/COLO320DM_LC_gene_list.tsv')


# Older stored run.json files hold amplicon numbers as floats (CCLE, CUGA, HMF
# on dev, 12-23): the aggregator's own parsing drops every region of those.

def test_amplicon_numbers_are_read_in_every_stored_spelling():
    assert [backfill.amplicon_int(v) for v in (3, '3', 'amplicon3', 3.0, '3.0', 3.5, None, 'x')] == \
        [3, 3, 3, 3, 3, None, None, None]


@pytest.mark.integration
def test_float_amplicon_numbers_still_find_their_parents(tmp_path):
    runs = json.loads(RUN)['runs']
    runs['sample_1'][0]['AA amplicon number'] = 1.0
    work = tmp_path / 'work'
    (work / 'results').mkdir(parents=True)
    (work / 'results' / 'run.json').write_text(json.dumps({'runs': runs}))
    (work / 'results' / 'p_gene_list.tsv').write_text(GENES)
    block, _ = backfill.block_from_archive(str(work / 'results' / 'run.json'), runs, None, str(work))
    assert [r['amplicon_number'] for r in block['regions']['S1']] == [1]
    assert not block['report']['dropped_without_parent']
    stored = {'sample_1': [{'Sample_name': 'S1', 'Classification': 'ecDNA', 'AA_amplicon_number': 1.0,
                            'Feature_ID': 'S1_amplicon1_ecDNA_1'}]}
    report = collections.Counter()
    regions = {'sample_1': [{'amplicon_number': 1, 'parent_feature_ids': ['S1_amplicon1_ecDNA_1']}]}
    assert backfill.kept_for_version(regions, runs, stored, report) == regions
