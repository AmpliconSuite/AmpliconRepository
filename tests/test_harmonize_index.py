"""Harmonized values, review groups and the seen set, as indexing writes them.

The builder's output is tested in ``test_feature_index.py`` against documents
it is handed. These test what lands in the database and whether the drift
check can see it go wrong: the two prongs ``feature_index`` relies on.
"""
import pytest
from bson.objectid import ObjectId

from caper import project_samples
from caper.feature_index import (
    feature_index_drift,
    feature_index_handle,
    index_project,
    manifest_handle,
    sample_index_handle,
    unindex_project,
)
from caper.harmonize.store import decisions_handle, groups_handle, record_decisions, seen_handle

pytestmark = pytest.mark.integration


def _project(name, samples, private='public', chain=None):
    """A project whose samples state a cancer type and a sex in their sheet."""
    return {
        '_id': ObjectId(),
        'project_name': name,
        'private': private,
        'version_chain_id': chain or f'pytest-chain-{ObjectId()}',
        'project_members': ['someone@example.org'],
        'runs': {
            sample: [{
                'Sample_name': sample,
                'Feature_ID': f'{sample}_amplicon1',
                'Classification': 'ecDNA',
                'All_genes': ["'MYC'"],
                'Oncogenes': ["'MYC'"],
                'Location': ["'chr8:127000000-128000000'"],
                'Reference_version': 'GRCh38',
                'Reconstruction_tool': 'AmpliconArchitect',
                'Cancer_type': cancer,
                'extra_metadata_from_csv': {'sex': 'Female'},
            }] for sample, cancer in samples.items()
        },
    }


@pytest.fixture
def indexed():
    """Index throwaway projects; remove their rows, groups and seen entries afterwards."""
    created = []

    def index(project):
        created.append(project)
        index_project(project)
        return project

    try:
        yield index
    finally:
        for project in created:
            unindex_project(project['_id'])
            # The seen set and the decisions are append-only for the site; a test
            # removes what it minted.
            seen_handle.delete_many({'version_chain_id': project['version_chain_id']})
            decisions_handle.delete_many({'version_chain_id': project['version_chain_id']})


def _rows(project):
    return list(feature_index_handle.find({'project_id': project['_id']}))


def test_indexing_writes_values_groups_and_seen_entries(indexed):
    project = indexed(_project('pytest harmonize A', {
        'pytest_h_a1': 'Lung Adenocarcinoma', 'pytest_h_a2': 'Lung Adenocarcinoma',
        'pytest_h_a3': 'Pancreatic Adenocarcinoma'}))

    by_sample = {row['sample_name']: row['harmonized'] for row in _rows(project)}
    assert by_sample['pytest_h_a1']['cancer_type'] == 'LUAD'
    assert by_sample['pytest_h_a3']['cancer_type'] == 'PAAD'
    assert by_sample['pytest_h_a1']['sex'] == 'female'
    assert by_sample['pytest_h_a1']['assay_read_type'] == 'short_read'
    document = sample_index_handle.find_one({'project_id': project['_id'], 'sample_name': 'pytest_h_a1'})
    assert document['harmonized']['records']['cancer_type']['value']['code'] == 'LUAD'

    groups = list(groups_handle.find({'project_id': project['_id'], 'field': 'cancer_type'}))
    assert sorted(g['sample_count'] for g in groups) == [1, 2]
    luad = next(g for g in groups if g['sample_count'] == 2)
    assert luad['outcomes'][0]['value']['code'] == 'LUAD'
    assert luad['version_chain_id'] == project['version_chain_id']

    seen = {(d['kind'], d['key']) for d in seen_handle.find({'version_chain_id': project['version_chain_id']})}
    assert {('sample', name) for name in project['runs']} <= seen
    assert ('group', luad['group_id']) in seen

    manifest = manifest_handle.find_one({'project_id': project['_id']})
    assert manifest['harmonization']['status'] == 'ok'
    assert manifest['harmonization']['coverage']['cancer_type'] == {'synonym/high': 3}

    drift = feature_index_drift()
    for key in ('stale', 'harmonization_failed', 'groups_changed', 'seen_missing'):
        assert project['_id'] not in drift[key], key


def test_going_private_keeps_values_drops_groups_and_keeps_the_seen_set(indexed):
    """Acceptance 8, first half: in the same reindex that moves the rows' visibility."""
    project = indexed(_project('pytest harmonize B', {'pytest_h_b1': 'Lung'}))
    seen_before = seen_handle.count_documents({'version_chain_id': project['version_chain_id']})
    assert seen_before
    assert groups_handle.count_documents({'project_id': project['_id']})

    index_project(dict(project, private='private'))

    rows = _rows(project)
    assert rows and all(row['visibility'] == 'private' and row['harmonized']['cancer_type'] == 'LUNG'
                        for row in rows)
    assert sample_index_handle.find_one({'project_id': project['_id']})['harmonized']['cancer_type'] == 'LUNG'
    assert groups_handle.count_documents({'project_id': project['_id']}) == 0
    assert seen_handle.count_documents({'version_chain_id': project['version_chain_id']}) == seen_before
    record = manifest_handle.find_one({'project_id': project['_id']})['harmonization']
    assert record['status'] == 'ok' and record['reviewable'] is False and record['groups'] == 0

    index_project(project)
    assert all(row['harmonized']['cancer_type'] == 'LUNG' for row in _rows(project))
    assert groups_handle.count_documents({'project_id': project['_id']})


def test_a_private_project_adds_nothing_to_the_seen_set(indexed):
    project = indexed(_project('pytest harmonize P', {'pytest_h_p1': 'Lung'}, private='private'))
    assert seen_handle.count_documents({'version_chain_id': project['version_chain_id']}) == 0
    assert groups_handle.count_documents({'project_id': project['_id']}) == 0
    assert all(row['harmonized']['cancer_type'] == 'LUNG' for row in _rows(project))


def test_indexing_drops_the_cached_picker_counts(indexed):
    from django.core.cache import cache
    from caper.harmonize import query

    cache.set(query._PICKER_COUNTS_KEY, {'oncotree': {'LUNG': -1}, 'grouping': {}}, 60)
    indexed(_project('pytest harmonize C', {'pytest_h_c1': 'Lung'}))
    assert cache.get(query._PICKER_COUNTS_KEY) is None


def test_a_new_version_records_only_what_is_new_to_the_lineage(indexed):
    chain = f'pytest-chain-{ObjectId()}'
    first = indexed(_project('pytest harmonize C', {'pytest_h_c1': 'Lung'}, chain=chain))
    count = seen_handle.count_documents({'version_chain_id': chain})

    unindex_project(first['_id'])
    second = indexed(_project('pytest harmonize C', {'pytest_h_c1': 'Lung', 'pytest_h_c2': 'Lung'},
                              chain=chain))

    # One new sample; its cancer-type evidence matches c1's, so that group is not new,
    # and neither is any other group: c2's evidence is c1's in every field.
    assert seen_handle.count_documents({'version_chain_id': chain}) == count + 1
    manifest = manifest_handle.find_one({'project_id': second['_id']})
    assert manifest['harmonization']['seen_added'] == 1


def test_drift_reports_groups_that_differ_from_the_manifest(indexed):
    project = indexed(_project('pytest harmonize D', {'pytest_h_d1': 'Lung'}))
    groups_handle.delete_one({'project_id': project['_id'], 'field': 'sex'})
    assert project['_id'] in feature_index_drift()['groups_changed']


def test_drift_reports_a_gap_in_the_seen_set(indexed):
    project = indexed(_project('pytest harmonize E', {'pytest_h_e1': 'Lung'}))
    seen_handle.delete_one({'version_chain_id': project['version_chain_id'], 'kind': 'sample'})
    assert project['_id'] in feature_index_drift()['seen_missing']


def test_a_failed_harmonization_is_named_by_the_drift_check(indexed, monkeypatch):
    import caper.feature_index as fi

    def broken():
        raise RuntimeError('rules unreadable')

    monkeypatch.setattr(fi, 'harmonization_resolver', broken)
    project = indexed(_project('pytest harmonize F', {'pytest_h_f1': 'Lung'}))

    rows = _rows(project)
    assert rows and all(row['harmonized'] is None for row in rows)
    assert project['_id'] in feature_index_drift()['harmonization_failed']


def test_unindexing_removes_the_groups(indexed):
    project = indexed(_project('pytest harmonize G', {'pytest_h_g1': 'Lung'}))
    assert groups_handle.count_documents({'project_id': project['_id']})
    unindex_project(project['_id'])
    assert groups_handle.count_documents({'project_id': project['_id']}) == 0


def _decide(project, sample, value, action='correct', when=None):
    import datetime
    record_decisions([{
        'version_chain_id': project['version_chain_id'], 'project_id': project['_id'],
        'sample_name': sample, 'field': 'cancer_type', 'action': action,
        'value': value if action == 'correct' else None, 'basis': 'publication' if action == 'correct' else None,
        'note': 'pytest', 'decided_by': 'pytest', 'recorded_by': 'pytest',
        'decided_at': when or datetime.datetime.utcnow()}])


@pytest.fixture
def stored():
    """Store throwaway live projects in ``projects``, which the drift check reads."""
    from caper.utils import collection_handle_primary
    created = []

    def store(project):
        project.update(delete=False, current=True)
        collection_handle_primary.insert_one(project)
        created.append(project['_id'])
        return project

    try:
        yield store
    finally:
        collection_handle_primary.delete_many({'_id': {'$in': created}})


def test_a_decision_makes_the_project_stale_and_a_reindex_applies_it(indexed, stored):
    project = indexed(stored(_project('pytest harmonize H', {'pytest_h_h1': 'Lung Adenocarcinoma',
                                                             'pytest_h_h2': 'Lung Adenocarcinoma'})))
    groups_before = sorted(g['group_id'] for g in groups_handle.find({'project_id': project['_id']}))
    assert project['_id'] not in feature_index_drift()['stale']

    _decide(project, 'pytest_h_h1', 'PAAD')
    assert project['_id'] in feature_index_drift()['stale']
    index_project(project)
    assert project['_id'] not in feature_index_drift()['stale']
    by_sample = {row['sample_name']: row['harmonized'] for row in _rows(project)}
    assert by_sample['pytest_h_h1']['cancer_type'] == 'PAAD'
    assert by_sample['pytest_h_h1']['tissue'] == 'PANCREAS'
    assert by_sample['pytest_h_h2']['cancer_type'] == 'LUAD'
    manifest = manifest_handle.find_one({'project_id': project['_id']})
    assert manifest['harmonization']['decisions'] == 1
    assert manifest['harmonization']['coverage']['cancer_type'] == {'human': 1, 'synonym/high': 1}
    # A decision changes a value, not the evidence: the groups are the same groups.
    assert sorted(g['group_id'] for g in groups_handle.find({'project_id': project['_id']})) == groups_before

    # Undo is a new decision; the evidence decides again.
    _decide(project, 'pytest_h_h1', None, action='revert')
    assert project['_id'] in feature_index_drift()['stale']
    index_project(project)
    by_sample = {row['sample_name']: row['harmonized'] for row in _rows(project)}
    assert by_sample['pytest_h_h1']['cancer_type'] == 'LUAD'
    assert decisions_handle.count_documents({'version_chain_id': project['version_chain_id']}) == 2


def test_the_most_recent_decision_stands(indexed):
    import datetime
    project = indexed(_project('pytest harmonize I', {'pytest_h_i1': 'Lung Adenocarcinoma'}))
    earlier = datetime.datetime(2026, 1, 1)
    _decide(project, 'pytest_h_i1', 'BREAST')
    _decide(project, 'pytest_h_i1', 'PAAD', when=earlier)
    index_project(project)
    assert _rows(project)[0]['harmonized']['cancer_type'] == 'BREAST'


def test_the_decide_command_checks_before_it_writes(indexed, stored, tmp_path):
    from django.contrib.auth.models import User
    from django.core.management import CommandError, call_command
    from caper.utils import collection_handle_primary

    project = indexed(stored(_project('pytest harmonize J', {'pytest_h_j1': 'Lung Adenocarcinoma'})))
    admin = User.objects.create_user(username=f'pytest_decider_{ObjectId()}', is_staff=True)
    outsider = User.objects.create_user(username=f'pytest_outsider_{ObjectId()}')
    db = collection_handle_primary.database.name
    good = tmp_path / 'good.tsv'
    good.write_text('sample_name\tvalue\tbasis\tnote\npytest_h_j1\tPAAD\tpublication\tpytest\n')
    bad = tmp_path / 'bad.tsv'
    bad.write_text('sample_name\tvalue\tbasis\nnot_a_sample\tPAAD\tpublication\n'
                   'pytest_h_j1\tNOT_A_CODE\thunch\n')
    chain = {'version_chain_id': project['version_chain_id']}
    try:
        with pytest.raises(CommandError):
            call_command('harmonization_decide', str(project['_id']), file=str(bad),
                         decided_by=admin.username, expect_db=db, apply=True, no_lock='pytest')
        with pytest.raises(CommandError):
            call_command('harmonization_decide', str(project['_id']), file=str(good),
                         decided_by=outsider.username, expect_db=db, apply=True, no_lock='pytest')
        with pytest.raises(CommandError):
            call_command('harmonization_decide', str(project['_id']), file=str(good),
                         decided_by=admin.username, expect_db='not-this-db', apply=True, no_lock='pytest')
        call_command('harmonization_decide', str(project['_id']), file=str(good),
                     decided_by=admin.username, expect_db=db)
        assert decisions_handle.count_documents(chain) == 0, 'a dry run wrote'

        call_command('harmonization_decide', str(project['_id']), file=str(good),
                     decided_by=admin.username, expect_db=db, apply=True, no_lock='pytest')
        decision = decisions_handle.find_one(chain)
        assert decision['value'] == 'PAAD' and decision['decided_by'] == admin.username
        assert _rows(project)[0]['harmonized']['cancer_type'] == 'PAAD'
    finally:
        admin.delete()
        outsider.delete()


def test_the_decide_command_decides_a_private_projects_analyte(indexed, stored, tmp_path):
    from django.contrib.auth.models import User
    from django.core.management import call_command
    from caper.utils import collection_handle_primary

    project = indexed(stored(_project('pytest harmonize L', {'pytest_h_l1': 'Prostate Adenocarcinoma'},
                                      private='private')))
    assert _rows(project)[0]['harmonized']['assay_analyte'] == 'genomic_dna'
    admin = User.objects.create_user(username=f'pytest_decider_{ObjectId()}', is_staff=True)
    db = collection_handle_primary.database.name
    good = tmp_path / 'good.tsv'
    good.write_text('sample_name\tvalue\tbasis\tnote\npytest_h_l1\tcell_free_dna\tpublication\tplasma\n')
    try:
        call_command('harmonization_decide', str(project['_id']), file=str(good), field='assay_analyte',
                     decided_by=admin.username, expect_db=db, apply=True, no_lock='pytest')
        row = _rows(project)[0]
        assert row['visibility'] == 'private' and row['harmonized']['assay_analyte'] == 'cell_free_dna'
        assert groups_handle.count_documents({'project_id': project['_id']}) == 0
    finally:
        admin.delete()


def test_the_decide_command_decides_disease_state_with_a_confidence(indexed, stored, tmp_path):
    from django.contrib.auth.models import User
    from django.core.management import CommandError, call_command
    from caper.utils import collection_handle_primary

    project = indexed(stored(_project('pytest harmonize K', {'pytest_h_k1': 'Lung Adenocarcinoma'})))
    admin = User.objects.create_user(username=f'pytest_decider_{ObjectId()}', is_staff=True)
    db = collection_handle_primary.database.name
    chain = {'version_chain_id': project['version_chain_id']}
    good = tmp_path / 'good.tsv'
    good.write_text('sample_name\tvalue\tbasis\tnote\tconfidence\n'
                    'pytest_h_k1\tprimary\tpublication\tpytest\tmedium\n')
    try:
        for bad_row in ('pytest_h_k1\tLUAD\tpublication\tpytest\t\n',
                        'pytest_h_k1\tprimary\tpublication\tpytest\tsure\n'):
            bad = tmp_path / 'bad.tsv'
            bad.write_text('sample_name\tvalue\tbasis\tnote\tconfidence\n' + bad_row)
            with pytest.raises(CommandError):
                call_command('harmonization_decide', str(project['_id']), file=str(bad), field='disease_state',
                             decided_by=admin.username, expect_db=db, apply=True, no_lock='pytest')
        assert decisions_handle.count_documents(chain) == 0
        call_command('harmonization_decide', str(project['_id']), file=str(good), field='disease_state',
                     decided_by=admin.username, expect_db=db, apply=True, no_lock='pytest')
        decision = decisions_handle.find_one(chain)
        assert (decision['field'], decision['value'], decision['confidence']) == ('disease_state', 'primary', 'medium')
        harmonized = _rows(project)[0]['harmonized']
        assert harmonized['disease_state'] == 'primary'
        assert harmonized['cancer_type'] == 'LUAD'
        assert harmonized['min_confidence_rank'] == 2
    finally:
        admin.delete()


def test_the_decide_command_decides_a_glioma_marker(indexed, stored, tmp_path):
    """A decided IDH status is the sample's, and its legacy GBM moves to ASTR as a stated one would."""
    from django.contrib.auth.models import User
    from django.core.management import CommandError, call_command
    from caper.utils import collection_handle_primary

    project = indexed(stored(_project('pytest harmonize M', {'pytest_h_m1': 'Glioblastoma'})))
    harmonized = _rows(project)[0]['harmonized']
    assert (harmonized['cancer_type'], harmonized['idh_status']) == ('ADIFG', None)
    admin = User.objects.create_user(username=f'pytest_decider_{ObjectId()}', is_staff=True)
    db = collection_handle_primary.database.name
    chain = {'version_chain_id': project['version_chain_id']}
    good = tmp_path / 'good.tsv'
    good.write_text('sample_name\tvalue\tbasis\tnote\npytest_h_m1\tmutant\tpublication\tpytest\n')
    bad = tmp_path / 'bad.tsv'
    bad.write_text('sample_name\tvalue\tbasis\tnote\npytest_h_m1\tR132H\tpublication\tpytest\n')
    try:
        with pytest.raises(CommandError):
            call_command('harmonization_decide', str(project['_id']), file=str(bad), field='idh_status',
                         decided_by=admin.username, expect_db=db, apply=True, no_lock='pytest')
        assert decisions_handle.count_documents(chain) == 0
        call_command('harmonization_decide', str(project['_id']), file=str(good), field='idh_status',
                     decided_by=admin.username, expect_db=db, apply=True, no_lock='pytest')
        harmonized = _rows(project)[0]['harmonized']
        assert (harmonized['idh_status'], harmonized['cancer_type']) == ('mutant', 'ASTR')
        assert harmonized['groupings'] == ['GBM', 'GLIOMA']
    finally:
        admin.delete()


def test_a_decision_keeps_its_evidence_and_an_edit_after_it_shows(indexed, stored, tmp_path):
    from django.contrib.auth.models import User
    from django.core.management import call_command
    from caper.feature_index import sample_harmonized_records
    from caper.utils import collection_handle_primary

    project = indexed(stored(_project('pytest harmonize M', {'pytest_h_m1': 'Lung Adenocarcinoma'})))
    admin = User.objects.create_user(username=f'pytest_decider_{ObjectId()}', is_staff=True)
    db = collection_handle_primary.database.name
    good = tmp_path / 'good.tsv'
    good.write_text('sample_name\tvalue\tbasis\tnote\npytest_h_m1\tPAAD\tpublication\tpytest\n')
    try:
        call_command('harmonization_decide', str(project['_id']), file=str(good),
                     decided_by=admin.username, expect_db=db, apply=True, no_lock='pytest')
        decision = decisions_handle.find_one({'version_chain_id': project['version_chain_id']})
        assert {e['raw_value'] for e in decision['evidence']} == {'Lung Adenocarcinoma'}
        record = sample_harmonized_records(project['_id'], 'pytest_h_m1')['cancer_type']
        assert record['value']['code'] == 'PAAD' and 'evidence_changed' not in record

        # The owner edits the sheet after the decision: it still applies, marked.
        project['runs']['pytest_h_m1'][0]['Cancer_type'] = 'Breast Invasive Ductal Carcinoma'
        project_samples.save_rows(collection_handle_primary, {'_id': project['_id']}, project['runs'])
        index_project(project)
        record = sample_harmonized_records(project['_id'], 'pytest_h_m1')['cancer_type']
        assert record['value']['code'] == 'PAAD'
        assert record['evidence_changed'] is True
        assert {e['raw_value'] for e in record['decided_on']} == {'Lung Adenocarcinoma'}
    finally:
        admin.delete()


def test_the_evidence_backfill_fills_only_decisions_it_can_vouch_for(indexed, stored, tmp_path):
    import datetime
    from django.core.management import CommandError, call_command
    from caper.utils import collection_handle_primary

    project = _project('pytest harmonize N', {'pytest_h_n1': 'Lung Adenocarcinoma',
                                              'pytest_h_n2': 'Lung Adenocarcinoma'})
    project['date'] = '2026-12-01T10:00:00.000000'
    indexed(stored(project))
    chain = {'version_chain_id': project['version_chain_id']}
    _decide(project, 'pytest_h_n1', 'PAAD', when=datetime.datetime(2026, 12, 5))
    # Made before the project last changed: the text may not be what it saw.
    _decide(project, 'pytest_h_n2', 'PAAD', when=datetime.datetime(2026, 11, 30))
    index_project(project)
    assert project['_id'] not in feature_index_drift()['stale']
    db = collection_handle_primary.database.name
    undo = tmp_path / 'undo.txt'

    with pytest.raises(CommandError):
        call_command('harmonization_decision_evidence', str(project['_id']), expect_db=db, apply=True,
                     no_lock='pytest')
    call_command('harmonization_decision_evidence', str(project['_id']), expect_db=db)
    assert decisions_handle.count_documents(dict(chain, evidence={'$exists': True})) == 0, 'a dry run wrote'

    call_command('harmonization_decision_evidence', str(project['_id']), expect_db=db, apply=True,
                 undo_file=str(undo), no_lock='pytest')
    by_sample = {d['sample_name']: d for d in decisions_handle.find(chain)}
    assert {e['raw_value'] for e in by_sample['pytest_h_n1']['evidence']} == {'Lung Adenocarcinoma'}
    assert 'evidence' not in by_sample['pytest_h_n2']
    assert undo.read_text().split() == [str(by_sample['pytest_h_n1']['_id'])]
    # Decision ids are unchanged, so the project is not made stale.
    assert project['_id'] not in feature_index_drift()['stale']


def test_the_project_readers_give_each_sample_and_cut_records(indexed):
    from caper.feature_index import project_harmonized_records, project_harmonized_samples

    project = indexed(_project('pytest harmonize O', {'pytest_h_o1': 'Lung Adenocarcinoma',
                                                      'pytest_h_o2': 'Lung Adenocarcinoma',
                                                      'pytest_h_o3': 'zzz not a cancer'}))
    samples = project_harmonized_samples(project['_id'], ['cancer_type'])
    assert sorted(str(flat['cancer_type']) for flat in samples) == ['LUAD', 'LUAD', 'None']
    assert all(set(flat) == {'cancer_type'} for flat in samples)
    records = project_harmonized_records(project['_id'], ['cancer_type', 'sex'])
    assert set(records) == {'pytest_h_o1', 'pytest_h_o2', 'pytest_h_o3'}
    assert set(records['pytest_h_o1']) == {'cancer_type', 'sex'}
    assert set(records['pytest_h_o1']['cancer_type']) <= {'value', 'source', 'confidence', 'absence_reason'}
    assert records['pytest_h_o3']['cancer_type']['absence_reason'] == 'unmappable'


def test_the_metadata_download_appends_standardized_columns(indexed):
    from caper.views import add_standardized_summary, standardized_export

    project = indexed(_project('pytest harmonize P', {'pytest_h_p1': 'Lung Adenocarcinoma'}))
    sample_meta = {'pytest_h_p1': {'sample_name': 'pytest_h_p1', 'cancer_type': 'Lung Adenocarcinoma'},
                   'pytest_h_p9': {'sample_name': 'pytest_h_p9'}}
    columns, cells = standardized_export(project['_id'], sample_meta, {'sample_name', 'cancer_type'})
    assert columns[0] == 'std_cancer_type'
    assert cells['pytest_h_p1']['std_cancer_type'] == 'LUAD'
    assert 'pytest_h_p9' not in cells, 'a sample the index lacks gets empty cells from the caller'
    # An uploaded column of the same name is never overwritten.
    columns, cells = standardized_export(project['_id'], sample_meta, {'sample_name', 'std_sex'})
    assert columns[0] == 'amprepo_std_cancer_type'
    assert cells['pytest_h_p1']['amprepo_std_cancer_type'] == 'LUAD'
    # A project the index does not hold gets no columns at all.
    assert standardized_export(ObjectId(), sample_meta, set()) == ([], {})

    summary = add_standardized_summary({'available': False}, project)
    assert summary['available'] and not summary['uploaded_available']
    assert summary['search_project_name'] == '"pytest harmonize P"'
    standard = summary['standard']
    (lung,) = standard['cancer_types']
    assert (lung['name'], lung['code'], lung['count'], lung['searchable']) == (
        'Lung Adenocarcinoma (LUAD)', 'LUAD', 1, True)
    # One sample: a field has one value for every sample, or none.
    assert {fact['label']: fact['value'] for fact in standard['facts']}['Tissue'] == 'Lung'
    assert 'Age' in standard['unstated']


def test_a_whole_project_decision_fills_every_sample_that_states_nothing(indexed, stored, tmp_path):
    from django.contrib.auth.models import User
    from django.core.management import CommandError, call_command
    from caper.utils import collection_handle_primary

    raw = _project('pytest harmonize W', {'pytest_h_w1': 'Lung Adenocarcinoma', 'pytest_h_w2': 'Lung Adenocarcinoma'})
    raw['runs']['pytest_h_w2'][0]['Sample_type'] = 'Cell line'
    project = indexed(stored(raw))
    admin = User.objects.create_user(username=f'pytest_decider_{ObjectId()}', is_staff=True)
    db = collection_handle_primary.database.name
    chain = {'version_chain_id': project['version_chain_id']}
    good = tmp_path / 'good.tsv'
    good.write_text('sample_name\tvalue\tbasis\tnote\n*\ttumor_tissue\tpublication\tsurgical resections\n')
    bad = tmp_path / 'bad.tsv'
    bad.write_text('sample_name\tvalue\tbasis\tnote\n*\ttumour\tpublication\tpytest\n')
    try:
        with pytest.raises(CommandError):
            call_command('harmonization_decide', str(project['_id']), file=str(bad), field='specimen_kind',
                         decided_by=admin.username, expect_db=db, apply=True, no_lock='pytest')
        call_command('harmonization_decide', str(project['_id']), file=str(good), field='specimen_kind',
                     decided_by=admin.username, expect_db=db, apply=True, no_lock='pytest')
        decision = decisions_handle.find_one(chain)
        assert (decision['sample_name'], decision['scope'], decision['evidence']) == ('*', 'project', [])
        kinds = {r['sample_name']: r['harmonized']['specimen_kind'] for r in _rows(project)}
        assert kinds == {'pytest_h_w1': 'tumor_tissue', 'pytest_h_w2': 'cell_line'}
        # A revert of the whole-project row ends it.
        call_command('harmonization_decide', str(project['_id']), file=str(good), field='specimen_kind',
                     decided_by=admin.username, expect_db=db, apply=True, revert=True, no_lock='pytest')
        kinds = {r['sample_name']: r['harmonized']['specimen_kind'] for r in _rows(project)}
        assert kinds['pytest_h_w1'] is None and kinds['pytest_h_w2'] == 'cell_line'
    finally:
        admin.delete()
