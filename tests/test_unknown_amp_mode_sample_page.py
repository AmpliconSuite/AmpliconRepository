"""Neighboring unknown amplification mode regions on the sample page and in
its downloads (#805).

A region belongs to one amplicon of one sample and names its parents, the
ecDNA/BFB rows of that amplicon.  The page shows it under each parent, read
from that sample's document alone; its BED is served by a route of its own,
only for the sample whose version lists it; a sample zip holds it once,
however many parents it has.
"""
import io
import os

import pytest
from bson.objectid import ObjectId
from django.http import Http404

from caper import project_samples, unknown_amp_mode, views
from caper import project_sample_store as store
from caper.download_gate import grant_download_pass
from caper.utils import fs_handle

pytestmark = pytest.mark.integration

BED = b'chr11\t69000000\t69152000\n'


class _Anon:
    is_authenticated = False
    is_staff = False
    is_superuser = False
    username = ''
    email = ''


class _Member(_Anon):
    is_authenticated = True
    username = 'pytest_uf_member'
    email = 'pytest_uf_member@example.com'


def _row(sample, amplicon, cls):
    return {'Sample_name': sample, 'AA_amplicon_number': amplicon, 'Classification': cls,
            'Feature_ID': f'{sample}_amplicon{amplicon}_{cls}_1' if cls != 'ecDNA2'
            else f'{sample}_amplicon{amplicon}_ecDNA_2',
            'Feature_BED_file': 'Not Provided', 'Location': ['chr11:1-2'], 'Oncogenes': [],
            'Reference_version': 'hg38'}


@pytest.fixture
def stores_regions(monkeypatch):
    if not project_samples.stores_regions():
        monkeypatch.setattr(project_samples, 'MODE', project_samples.BOTH)


@pytest.fixture
def make_project(stores_regions, mongo_collection):
    """A version whose S1 has one region with two ecDNA parents, and whose S2
    has none."""
    made, beds = [], []

    def _make(visibility='public', known=True):
        pid = ObjectId()
        bed = fs_handle.put(io.BytesIO(BED), filename='S1_amplicon1_unknown_1.bed')
        beds.append(bed)
        runs = {'sample_1': [_row('S1', 1, 'ecDNA'), _row('S1', 1, 'ecDNA2'), _row('S1', 2, 'Linear')],
                'sample_2': [_row('S2', 1, 'BFB')]}
        regions = {'sample_1': [{
            'amplicon_number': 1, 'feature': 'unknown_1',
            'parent_feature_ids': ['S1_amplicon1_ecDNA_1', 'S1_amplicon1_ecDNA_2'],
            'genes': [{'gene': 'CCND1', 'gene_cn': 12.44, 'truncated': None,
                       'is_canonical_oncogene': True, 'ncbi_id': 'NM_053056'},
                      {'gene': 'ORAOV1', 'gene_cn': 11.0, 'truncated': '5p',
                       'is_canonical_oncogene': False, 'ncbi_id': 'NM_153451'}],
            'size_bp': 152000, unknown_amp_mode.BED_KEY: bed}]}
        doc = {'_id': pid, 'project_name': f'pytest-uf-{pid}', 'private': visibility,
               'project_members': [_Member.username], 'delete': False, 'current': True,
               'runs': runs}
        if known:
            doc.update(unknown_amp_mode.project_fields(regions, runs, 'upload'))
        project_samples.insert_version(mongo_collection, doc, regions=regions if known else None)
        made.append(pid)
        return pid, bed

    yield _make
    for pid in made:
        store.remove_samples(mongo_collection, pid)
        mongo_collection.delete_one({'_id': pid})
    for bed in beds:
        fs_handle.delete(bed)


def _load(mongo_collection, pid):
    return mongo_collection.find_one({'_id': pid}, project_samples.WITHOUT_ROWS)


def test_one_sample_s_regions_are_read_alone(make_project, mongo_collection):
    pid, bed = make_project()
    doc = _load(mongo_collection, pid)
    (record,) = project_samples.sample_regions(doc, 'S1')
    assert record[unknown_amp_mode.BED_KEY] == bed
    assert project_samples.sample_regions(doc, 'S2') == []


def test_not_known_is_not_none(make_project, mongo_collection):
    pid, _ = make_project(known=False)
    doc = _load(mongo_collection, pid)
    assert project_samples.sample_regions(doc, 'S1') is None
    assert views.unknown_features_by_parent(doc, 'S1') == (False, {})


def test_every_parent_shows_the_region_and_nothing_else_does(make_project, mongo_collection):
    pid, bed = make_project()
    known, by_parent = views.unknown_features_by_parent(_load(mongo_collection, pid), 'S1')
    assert known
    assert set(by_parent) == {'S1_amplicon1_ecDNA_1', 'S1_amplicon1_ecDNA_2'}
    (shown,) = by_parent['S1_amplicon1_ecDNA_1']
    assert shown == by_parent['S1_amplicon1_ecDNA_2'][0]
    assert shown['bed'] == str(bed) and shown['size_bp'] == 152000 and shown['size'] == '152.0 kbp'
    assert shown['bed_name'] == 'S1_amplicon1_unknown_1.bed'
    # Its intervals, as a feature row's Location lists them: its BED's lines.
    assert shown['locations'] == ['chr11:69000000-69152000']
    assert shown['parents'] == ['S1_amplicon1_ecDNA_1', 'S1_amplicon1_ecDNA_2']
    assert [(g['gene'], g['oncogene'], g['truncated']) for g in shown['genes']] == [
        ('CCND1', True, None), ('ORAOV1', False, '5p')]


def _request(request_factory, user):
    req = request_factory.get('/project/x/sample/S1/unknown_amp_mode/download/y',
                              REMOTE_ADDR='203.0.113.9')
    req.user = user
    req.session = {}
    grant_download_pass(req)
    return req


def _call(req, pid, sample, file_id):
    try:
        response = views.unknown_feature_download(req, str(pid), sample, str(file_id))
    except Http404:
        return 404, None
    return response.status_code, response


def test_the_bed_is_served_under_its_own_sample_only(make_project, request_factory):
    pid, bed = make_project()
    req = _request(request_factory, _Anon())
    status, response = _call(req, pid, 'S1', bed)
    assert status == 200 and response.content == BED
    assert 'S1_amplicon1_unknown_1.bed' in response['Content-Disposition']
    assert _call(req, pid, 'S2', bed)[0] == 404
    assert _call(req, pid, 'S1', ObjectId())[0] == 404
    assert _call(req, pid, 'S1', 'not-an-id')[0] == 404


def test_a_private_project_s_bed_is_for_its_members(make_project, request_factory):
    pid, bed = make_project(visibility='private')
    assert _call(_request(request_factory, _Anon()), pid, 'S1', bed)[0] != 200
    assert _call(_request(request_factory, _Member()), pid, 'S1', bed)[0] == 200


def test_the_route_is_gated():
    from caper.download_gate import is_download_path
    assert is_download_path('/project/p/sample/S1/unknown_amp_mode/download/abc')
    assert getattr(views.unknown_feature_download, 'download_gated', False)


def test_a_sample_zip_holds_the_region_bed_once(make_project, mongo_collection, tmp_path):
    pid, _ = make_project()
    doc = _load(mongo_collection, pid)
    rows = project_samples.rows(mongo_collection.find_one({'_id': pid}))['sample_1']
    path, _ = views.process_sample_data(doc, 'S1', rows, output_dir=str(tmp_path / 'S1'),
                                        record_download=False)
    beds = sorted(os.listdir(os.path.join(path, 'S1_classification_bed_files')))
    assert beds == ['S1_amplicon1_unknown_1.bed']
    with open(os.path.join(path, 'S1_classification_bed_files', beds[0]), 'rb') as f:
        assert f.read() == BED


def test_a_sample_without_regions_zips_as_before(make_project, mongo_collection, tmp_path):
    pid, _ = make_project()
    doc = _load(mongo_collection, pid)
    rows = project_samples.rows(mongo_collection.find_one({'_id': pid}))['sample_2']
    path, _ = views.process_sample_data(doc, 'S2', rows, output_dir=str(tmp_path / 'S2'),
                                        record_download=False)
    assert os.listdir(os.path.join(path, 'S2_classification_bed_files')) == []


def test_sizes_read_as_the_page_shows_them():
    from caper.templatetags.custom_filters import bp_text
    assert [bp_text(v) for v in (174, 19700, 62686.0, 32421000, '85000.0', None, 'NA', float('nan'))] == [
        '174 bp', '19.7 kbp', '62.7 kbp', '32.42 Mbp', '85.0 kbp', '', '', '']


def _search_row(**extra):
    return {'project_linkid': 'p1', 'project_name': 'P', 'project_url': '/project/p1',
            'Sample_name': 'S1', 'Feature_ID': 'S1_amplicon1_ecDNA_1', 'All_genes': ['MYC'],
            'Classification': 'ecDNA', 'Oncogenes': ['MYC'], 'Reference_version': 'hg38', **extra}


def test_a_gene_search_s_rows_carry_their_region_genes():
    """Rows whose amplicon has a region carry its genes and whether the search
    matched only there; other rows, and every row of a search with no gene,
    are the eleven elements they were."""
    rows = [_search_row(unknown_amp_mode_genes=['CCND1', 'ORAOV1'], matched_in='unknown-amp-mode'),
            _search_row(unknown_amp_mode_genes=['CCND1'], matched_in='feature'),
            _search_row()]
    with_genes = views._results_table(rows, unknown_features=True)['rows']
    assert with_genes[0][11:] == ['CCND1, ORAOV1', 1]
    assert with_genes[1][11:] == ['CCND1', 0]
    assert len(with_genes[2]) == 11
    assert all(len(r) == 11 for r in views._results_table(rows)['rows'])
