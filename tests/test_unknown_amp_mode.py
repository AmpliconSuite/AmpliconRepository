"""AmpliconClassifier's adjacent unknown amplification mode regions (#805).

How the aggregator's run.json block becomes what is stored, and an upload that
stores it: records on the sample documents, their BEDs in GridFS, named by the
project document so that every file check finds them, and gone with the version.
"""

import io
import os

import pytest
from bson import ObjectId

from caper import project_sample_store as store
from caper import project_samples, unknown_amp_mode, views
from caper.gridfs_backlinks import iter_backlinks
from caper.utils import fs_handle

from conftest import (
    DATASET_AC2_HG38_TAR, _build_create_request, _cleanup_project,
    _poll_until_finished, _project_id_from_redirect,
)


def _rows(*samples):
    """run.json rows: (sample name, [(feature id, classification, amplicon)])."""
    return {f'sample_{i}': [{'Sample name': name, 'Feature ID': fid, 'Classification': cls,
                             'AA amplicon number': amp} for fid, cls, amp in features]
            for i, (name, features) in enumerate(samples, 1)}


def _record(amplicon=1, parents=('S1_amplicon1_ecDNA_1',), bed='bed/S1_amplicon1_unknown_1_intervals.bed'):
    return {'amplicon_number': amplicon, 'feature': 'unknown_1',
            'parent_feature_ids': list(parents),
            'genes': [{'gene': 'CCND1', 'gene_cn': 9.5, 'truncated': None,
                       'is_canonical_oncogene': True, 'ncbi_id': None}],
            'bed_file': bed, 'size_bp': 1200}


def _block(**regions):
    return {'format': 1, 'regions': regions, 'report': {}}


RUNS = _rows(('S1', [('S1_amplicon1_ecDNA_1', 'ecDNA', 1)]),
             ('S2', [('S2_amplicon1_BFB_1', 'BFB', 1)]))


@pytest.fixture
def results(tmp_path):
    """An extracted results directory holding the BEDs the records name."""
    root = tmp_path / 'results'
    (root / 'bed').mkdir(parents=True)
    for name in ('S1_amplicon1_unknown_1_intervals.bed',):
        (root / 'bed' / name).write_text('chr11\t69000000\t69500000\n')
    return str(root)


def _stored(paths):
    def store_bed(path, sample_name):
        paths.append((path, sample_name))
        return ObjectId()
    return store_bed


def test_records_are_keyed_by_run_key_and_name_their_stored_bed(results):
    paths = []
    regions, report = unknown_amp_mode.prepare(_block(S1=[_record()]), RUNS, results, _stored(paths))
    assert list(regions) == ['sample_1']
    (record,) = regions['sample_1']
    assert isinstance(record['unknown_amp_mode_BED_file'], ObjectId)
    assert 'bed_file' not in record
    assert record['genes'][0]['gene'] == 'CCND1'
    assert paths == [(os.path.join(results, 'bed/S1_amplicon1_unknown_1_intervals.bed'), 'S1')]
    assert report['regions'] == 1 and report['samples'] == 1


@pytest.mark.parametrize('block', [None, {'format': 2, 'regions': {}}, 'nonsense'])
def test_a_block_that_is_absent_or_unreadable_means_not_known(block):
    assert unknown_amp_mode.prepare(block, RUNS, '/r', _stored([]))[0] is None


def test_an_empty_block_means_known_and_none():
    assert unknown_amp_mode.prepare(_block(), RUNS, '/r', _stored([]))[0] == {}


def test_regions_of_samples_not_in_the_version_are_left_out():
    regions, report = unknown_amp_mode.prepare(
        _block(S9=[_record(parents=['S9_amplicon1_ecDNA_1'])]), RUNS, '/r', _stored([]))
    assert regions == {} and report['not_in_project'] == 1


def test_a_region_whose_parent_row_is_not_there_is_left_out():
    regions, report = unknown_amp_mode.prepare(
        _block(S1=[_record(parents=['S1_amplicon7_ecDNA_1'])]), RUNS, '/r', _stored([]))
    assert regions == {} and report['without_parent_row'] == 1


def test_a_bed_that_cannot_be_stored_leaves_the_region_without_one():
    def failing(path, sample_name):
        raise OSError('gone')
    regions, report = unknown_amp_mode.prepare(_block(S1=[_record()]), RUNS, '/r', failing)
    assert regions['sample_1'][0]['unknown_amp_mode_BED_file'] == 'Not Provided'
    assert report['beds_not_stored'] == 1 and report['without_bed'] == 1


def test_the_project_fields_list_every_stored_bed_under_its_sample(results):
    regions, _ = unknown_amp_mode.prepare(
        _block(S1=[_record()], S2=[_record(parents=['S2_amplicon1_BFB_1'], bed=None)]),
        RUNS, results, _stored([]))
    fields = unknown_amp_mode.project_fields(regions, RUNS, 'upload')
    status = fields[project_samples.REGION_STATUS]
    assert status == {'format': 1, 'regions': 2, 'samples': 2, 'source': 'upload'}
    (listed,) = fields[project_samples.REGION_FILES]
    assert listed == {'Sample_name': 'S1',
                      'unknown_amp_mode_BED_file': regions['sample_1'][0]['unknown_amp_mode_BED_file']}


def test_the_run_file_reader_gives_rows_and_block():
    runs, block = unknown_amp_mode.read_run_file(
        io.StringIO('{"runs": {"1": []}, "unknown_amp_mode": {"format": 1, "regions": {}}}'))
    assert runs == {'1': []} and block['format'] == 1
    assert unknown_amp_mode.read_run_file(io.StringIO('{"runs": {}}'))[1] is None


# ---------------------------------------------------------------------------
# An upload
# ---------------------------------------------------------------------------

@pytest.fixture
def stores_regions(monkeypatch):
    """Regions live on the sample documents, which the default mode does not keep."""
    if not project_samples.stores_regions():
        monkeypatch.setattr(project_samples, 'MODE', project_samples.BOTH)


@pytest.fixture
def uploaded(stores_regions, request_factory, test_user, mongo_collection):
    request, handles = _build_create_request(
        request_factory, test_user, 'pytest unknown amp mode', tar_path=DATASET_AC2_HG38_TAR)
    project_id = None
    try:
        project_id = _project_id_from_redirect(views.create_project(request))
        assert project_id, 'upload did not redirect to a project'
        document = _poll_until_finished(mongo_collection, project_id)
        assert document is not None and not document.get('aggregation_failed')
        yield ObjectId(project_id)
    finally:
        for handle in handles:
            handle.close()
        if project_id:
            _cleanup_project(mongo_collection, project_id)
            store.remove_samples(mongo_collection, ObjectId(project_id))


@pytest.mark.slow
@pytest.mark.integration
def test_an_upload_stores_its_regions_and_their_beds(uploaded, mongo_collection):
    document = mongo_collection.find_one({'_id': uploaded})
    status = document[project_samples.REGION_STATUS]
    assert status['source'] == 'upload' and status['regions'] > 0, status
    regions = project_samples.regions(document)
    assert sum(map(len, regions.values())) == status['regions']

    rows = project_samples.rows(document)
    listed = {entry['unknown_amp_mode_BED_file'] for entry in document[project_samples.REGION_FILES]}
    for run_key, records in regions.items():
        feature_ids = {row['Feature_ID'] for row in rows[run_key]}
        for record in records:
            # Every region hangs off an ecDNA/BFB row of its own sample.
            assert set(record['parent_feature_ids']) <= feature_ids
            bed = record['unknown_amp_mode_BED_file']
            if isinstance(bed, ObjectId):
                assert bed in listed
                assert fs_handle.get(bed).read().strip(), 'an empty region BED was stored'
    assert listed, 'no region BED was stored'
    # Found by the walkers every file check uses, with the sample they belong to.
    assert listed <= set(project_samples.version_file_ids(document))
    names = {name for file_id, name, key in iter_backlinks(document) if file_id in listed}
    assert names <= {rows[k][0]['Sample_name'] for k in regions}
    # Not counted anywhere: no region is a feature row.
    assert not any('unknown' in str(row.get('Classification', '')).lower()
                   for features in rows.values() for row in features)


@pytest.mark.slow
@pytest.mark.integration
def test_a_later_save_keeps_them_and_a_delete_takes_their_beds(uploaded, mongo_collection):
    document = mongo_collection.find_one({'_id': uploaded})
    before = project_samples.regions(document)
    listed = [entry['unknown_amp_mode_BED_file'] for entry in document[project_samples.REGION_FILES]]
    # Any save of the rows, here one field of one row.
    run_key = next(iter(project_samples.rows(document)))
    project_samples.update_version(mongo_collection, {'_id': uploaded},
                                   {project_samples.row_path(run_key, 0, 'pytest_mark'): 1})
    assert project_samples.regions(mongo_collection.find_one({'_id': uploaded})) == before

    from caper.project_version_cleanup import delete_gridfs_payload_for_project
    from caper.utils import delete_gridfs_file
    delete_gridfs_payload_for_project(delete_gridfs_file, mongo_collection.find_one({'_id': uploaded}), set())
    assert not [file_id for file_id in listed if fs_handle.exists(file_id)]


@pytest.mark.parametrize('bed', ['/etc/hostname', '../../outside.bed', 'missing.bed'])
def test_a_bed_path_outside_the_extracted_results_is_never_stored(tmp_path, bed):
    results = tmp_path / 'results'
    results.mkdir()
    (tmp_path / 'outside.bed').write_text('chr1\t1\t2\n')
    stored = []
    regions, report = unknown_amp_mode.prepare(
        _block(S1=[_record(bed=bed)]), RUNS, str(results), _stored(stored))
    assert stored == []
    assert regions['sample_1'][0]['unknown_amp_mode_BED_file'] == 'Not Provided'
    assert report['beds_not_stored'] == 1


def test_a_bed_inside_the_results_is_stored_by_its_real_path(tmp_path):
    (tmp_path / 'results' / 'bed').mkdir(parents=True)
    (tmp_path / 'results' / 'bed' / 'S1_amplicon1_unknown_1_intervals.bed').write_text('chr1\t1\t2\n')
    stored = []
    unknown_amp_mode.prepare(_block(S1=[_record()]), RUNS, str(tmp_path / 'results'), _stored(stored))
    assert stored == [(str(tmp_path / 'results' / 'bed' / 'S1_amplicon1_unknown_1_intervals.bed'), 'S1')]


@pytest.mark.slow
@pytest.mark.integration
def test_a_new_version_reuses_its_predecessors_region_beds(
        uploaded, request_factory, test_user, mongo_collection):
    """Re-aggregating stores no second copy of an identical region BED (#624).

    Re-aggregation downloads the old archive from the site, so this needs a
    local server on port 8000, as the other re-aggregation tests do."""
    from conftest import _build_edit_request
    first = mongo_collection.find_one({'_id': uploaded})
    first_beds = {e['unknown_amp_mode_BED_file'] for e in first[project_samples.REGION_FILES]}
    request, handles = _build_edit_request(request_factory, test_user, str(uploaded),
                                           project_name='pytest unknown amp mode')
    new_id = None
    try:
        new_id = _project_id_from_redirect(views.edit_project_page(request, str(uploaded)))
        assert new_id and new_id != str(uploaded), 're-aggregation made no new version'
        second = _poll_until_finished(mongo_collection, new_id)
        assert second is not None and not second.get('aggregation_failed'), \
            second and second.get('error_message')
        second_beds = {e['unknown_amp_mode_BED_file'] for e in second[project_samples.REGION_FILES]}
        assert second_beds == first_beds
        assert project_samples.regions(second) == project_samples.regions(first)
    finally:
        for handle in handles:
            handle.close()
        if new_id and new_id != str(uploaded):
            # Through the cleanup that also unindexes it. Most of its files are
            # the first version's too; the fixture's cleanup then finds them gone.
            _cleanup_project(mongo_collection, new_id)
            store.remove_samples(mongo_collection, ObjectId(new_id))
