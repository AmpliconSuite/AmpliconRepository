"""Harmonized metadata through the API: filters, facets and per-sample records.

The projects here are indexed by the real indexer, so the values filtered on
are the ones harmonization produces from a sheet, not a hand-written copy of
them. The staleness guard is forced true, as in ``test_api_features.py``: these
test what the API answers from the index, not whether the index is current.
"""
import datetime
from urllib.parse import quote

import pytest
from bson.objectid import ObjectId
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory

from caper import api_features
from caper.feature_index import feature_index_handle, index_access_filter, index_project, unindex_project
from caper.harmonize import query
from caper.harmonize.store import decisions_handle, record_decisions, seen_handle

pytestmark = pytest.mark.integration


def _project(name, samples, private='public'):
    """*samples*: ``{name: (cancer type, sex, age[, other columns])}``, as a sheet states them."""
    return {
        '_id': ObjectId(),
        'project_name': name,
        'private': private,
        'delete': False,
        'current': True,
        'version_chain_id': f'pytest-chain-{ObjectId()}',
        'project_members': ['pytest-harmonized-member'],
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
                'extra_metadata_from_csv': {'sex': sex, 'age': age, **(more[0] if more else {})},
            }] for sample, (cancer, sex, age, *more) in samples.items()
        },
    }


@pytest.fixture
def harmonized(monkeypatch):
    """A public and a private project, stored and indexed; removed afterwards."""
    from caper.utils import collection_handle_primary

    public = _project('pytest harmonized api', {
        'pytest_ha_luad': ('Lung Adenocarcinoma', 'Female', '45',
                           {'disease_state': 'Metastatic', 'specimen_site': 'Liver'}),
        'pytest_ha_lusc': ('Lung Squamous Cell Carcinoma', 'Male', '70',
                           {'disease_state': 'Primary', 'specimen_site': 'Lymph node'}),
        'pytest_ha_gbm': ('Glioblastoma', 'Male', '12'),
        'pytest_ha_paad': ('Pancreatic Adenocarcinoma', 'Female', ''),
        'pytest_ha_nosex': ('Colorectal Adenocarcinoma', '', ''),
    })
    private = _project('pytest harmonized api private',
                       {'pytest_hp_luad': ('Lung Adenocarcinoma', 'Female', '50')},
                       private='private')
    projects = [public, private]
    collection_handle_primary.insert_many(projects)
    for project in projects:
        index_project(project)
    monkeypatch.setattr(api_features, 'index_is_usable', lambda: True)
    try:
        yield {'public': public, 'private': private}
    finally:
        collection_handle_primary.delete_many({'_id': {'$in': [p['_id'] for p in projects]}})
        for project in projects:
            unindex_project(project['_id'])
            seen_handle.delete_many({'version_chain_id': project['version_chain_id']})
            decisions_handle.delete_many({'version_chain_id': project['version_chain_id']})


def _view(view, path, user=None, **kwargs):
    request = RequestFactory(SERVER_NAME='localhost').get(path)
    request.user = user or AnonymousUser()
    return view.as_view()(request, **kwargs)


def _features(qs, user=None):
    from caper.views_apis import FeatureSearchView
    return _view(FeatureSearchView, '/api/v1/features/' + qs, user)


def _samples(qs, user=None):
    from caper.views_apis import FeatureSamplesView
    return _view(FeatureSamplesView, '/api/v1/features/samples/' + qs, user)


def _names(project, qs, user=None):
    resp = _samples(f"?project_id={project['_id']}&{qs}", user)
    assert resp.status_code == 200, resp.data
    return sorted(r['sample_name'] for r in resp.data['results'])


def test_an_oncotree_node_matches_everything_under_it(harmonized):
    public = harmonized['public']
    assert _names(public, 'oncotree=LUNG') == ['pytest_ha_luad', 'pytest_ha_lusc']
    assert _names(public, 'oncotree=LUAD') == ['pytest_ha_luad']
    assert _names(public, 'oncotree=luad') == ['pytest_ha_luad']
    assert _names(public, 'oncotree=LUAD&oncotree=PAAD') == ['pytest_ha_luad', 'pytest_ha_paad']
    assert _names(public, 'oncotree=LUAD,PAAD') == ['pytest_ha_luad', 'pytest_ha_paad']


def test_a_grouping_reaches_the_pre_2021_label(harmonized):
    assert _names(harmonized['public'], 'grouping=GBM') == ['pytest_ha_gbm']
    assert _names(harmonized['public'], 'grouping=gbm') == ['pytest_ha_gbm']


def test_the_raw_cancer_type_filter_keeps_its_meaning(harmonized):
    """`cancer_type` is the submitter's text: an OncoTree code there matches nothing."""
    assert _names(harmonized['public'], 'cancer_type=Lung%20Adenocarcinoma') == ['pytest_ha_luad']
    assert _names(harmonized['public'], 'cancer_type=LUAD') == []


def test_enumerations_ages_and_flags_filter(harmonized):
    public = harmonized['public']
    assert _names(public, 'sex=female') == ['pytest_ha_luad', 'pytest_ha_paad']
    assert _names(public, 'sex=FEMALE&oncotree=LUNG') == ['pytest_ha_luad']
    # not_stated is a sample with no sex; with values it is an OR.
    assert _names(public, 'sex=not_stated') == ['pytest_ha_nosex']
    assert _names(public, 'sex=female&sex=not_stated') == ['pytest_ha_luad', 'pytest_ha_nosex', 'pytest_ha_paad']
    assert len(_names(public, 'sex=female,male,not_stated')) == len(_names(public, 'species=9606'))
    assert _names(public, 'age_min=40&age_max=60') == ['pytest_ha_luad']
    assert _names(public, 'age_min=40') == ['pytest_ha_luad', 'pytest_ha_lusc']
    assert _names(public, 'pediatric=true') == ['pytest_ha_gbm']
    assert _names(public, 'pediatric=false') == ['pytest_ha_luad', 'pytest_ha_lusc']
    assert _names(public, 'species=human') == _names(public, 'species=9606')
    assert len(_names(public, 'species=9606')) == 5
    assert _names(public, 'assay_read_type=short_read') == _names(public, 'species=9606')


def test_specimen_site_and_not_stated(harmonized):
    """Where the sample was taken: an organ by its OncoTree code, or a body site."""
    public = harmonized['public']
    assert _names(public, 'specimen_site=LIVER') == ['pytest_ha_luad']
    assert _names(public, 'specimen_site=liver') == ['pytest_ha_luad']
    assert _names(public, 'specimen_site=lymph_node') == ['pytest_ha_lusc']
    assert _names(public, 'specimen_site=LIVER,lymph_node') == ['pytest_ha_luad', 'pytest_ha_lusc']
    unstated = ['pytest_ha_gbm', 'pytest_ha_nosex', 'pytest_ha_paad']
    assert _names(public, 'specimen_site=not_stated') == unstated
    assert _names(public, 'specimen_site=LIVER&specimen_site=not_stated') == sorted(['pytest_ha_luad'] + unstated)
    # Tumour sampled takes not_stated as sex does.
    assert _names(public, 'disease_state=metastatic') == ['pytest_ha_luad']
    assert _names(public, 'disease_state=not_stated') == unstated
    assert _names(public, 'disease_state=primary,not_stated') == sorted(['pytest_ha_lusc'] + unstated)


def test_confidence_is_any_set_of_levels(harmonized):
    """A level is the sample's least certain value; a curator's value counts as high."""
    public = harmonized['public']
    at_least = {level: set(_names(public, f'min_confidence={level}')) for level in ('low', 'medium', 'high')}
    assert at_least['high'], 'the fixture should have a sample at high'
    assert set(_names(public, 'confidence=high')) == at_least['high']
    assert set(_names(public, 'confidence=medium')) == at_least['medium'] - at_least['high']
    assert set(_names(public, 'confidence=low')) == at_least['low'] - at_least['medium']
    assert set(_names(public, 'confidence=high,medium,low')) == at_least['low']
    assert set(_names(public, 'confidence=HIGH&confidence=low')) == (
        at_least['high'] | (at_least['low'] - at_least['medium']))


@pytest.mark.parametrize('qs,named', [
    ('oncotree=NOTACODE', 'oncotree'),
    ('oncotree=TISSUE', 'oncotree'),
    ('grouping=GLIOMA', 'grouping'),
    ('sex=unknown', 'sex'),
    ('species=rat', 'species'),
    ('age_min=old', 'age_min'),
    ('age_min=60&age_max=40', 'age_min'),
    ('pediatric=maybe', 'pediatric'),
    ('min_confidence=certain', 'min_confidence'),
    ('confidence=certain', 'confidence'),
    ('confidence=human', 'confidence'),
    ('specimen_site=MARS', 'specimen_site'),
    ('specimen_site=TISSUE', 'specimen_site'),
    ('specimen_kind=not_stated', 'specimen_kind'),
    ('age_min=40&age_min=50', 'age_min'),
])
def test_a_value_outside_the_vocabulary_is_a_400(harmonized, qs, named):
    """Never an empty result: a mistyped value would read as "no such samples"."""
    resp = _samples(f"?project_id={harmonized['public']['_id']}&{qs}")
    assert resp.status_code == 400, resp.data
    assert resp.data['code'] == 'invalid_parameter'
    assert named in resp.data['error']


def test_a_private_project_is_searched_by_its_members_only(harmonized):
    """Its rows carry harmonized values, and the access filter keeps them to members.

    Called below the view: the view resolves its user from an API token only,
    so a user set on the request would be served as anonymous.
    """
    from django.contrib.auth.models import AnonymousUser
    from django.http import QueryDict

    class Member:
        is_authenticated = True
        is_staff = False
        username = 'pytest-harmonized-member'
        email = 'pytest-harmonized-member@example.org'

    class Stranger(Member):
        username = 'pytest-harmonized-stranger'
        email = 'pytest-harmonized-stranger@example.org'

    def names(qs, user):
        body = api_features.search_feature_samples(
            QueryDict(f"project_id={harmonized['private']['_id']}&{qs}"), user)
        return [r['sample_name'] for r in body['results']]

    assert names('oncotree=LUAD', Member()) == ['pytest_hp_luad']
    assert names('oncotree=LUNG&sex=female', Member()) == ['pytest_hp_luad']
    assert names('oncotree=LUAD', Stranger()) == []
    assert names('oncotree=LUAD', AnonymousUser()) == []


def test_picker_counts_are_public_samples_only(harmonized):
    """One cache entry serves every visitor, so a private sample must not be in it."""
    query.forget_picker_counts()
    counts = query.picker_counts()
    # The fixture's public project has one LUAD sample, its private one another;
    # the local corpus may hold more public ones.
    public_luad = sum(1 for row in feature_index_handle.aggregate([
        {'$match': {'$and': [index_access_filter(None), {'harmonized.cancer_type_path': 'LUAD'}]}},
        {'$group': {'_id': '$sample_key'}}]))
    assert counts['oncotree']['LUAD'] == public_luad
    # Types are counted per tissue too: every public type lies under one tissue.
    assert counts['types_by_tissue'].get('LUNG', 0) >= 1
    assert sum(counts['types_by_tissue'].values()) <= counts['types']   # a type with no path counts in no tissue


def test_sample_results_carry_records_without_the_decider(harmonized):
    public = harmonized['public']
    record_decisions([{
        'version_chain_id': public['version_chain_id'], 'project_id': public['_id'],
        'sample_name': 'pytest_ha_paad', 'field': 'cancer_type', 'action': 'correct',
        'value': 'PANET', 'basis': 'publication', 'note': 'pytest note',
        'decided_by': 'pytest-decider', 'recorded_by': 'pytest',
        'decided_at': datetime.datetime(2026, 12, 5)}])
    index_project(public)

    resp = _samples(f"?project_id={public['_id']}")
    assert resp.data['vocabulary']['oncotree'].startswith('oncotree_')
    by_name = {r['sample_name']: r['harmonized'] for r in resp.data['results']}
    luad = by_name['pytest_ha_luad']['cancer_type']
    assert luad['value']['code'] == 'LUAD'
    assert luad['source'] == 'synonym'
    assert luad['evidence']
    decided = by_name['pytest_ha_paad']['cancer_type']
    assert decided['value']['code'] == 'PANET'
    assert decided['source'] == 'human'
    assert (decided['basis'], decided['note']) == ('publication', 'pytest note')
    assert decided['decided_at'] is not None
    assert 'pytest-decider' not in repr(resp.data)
    assert 'decision' not in decided
    assert _names(public, 'min_confidence=human') == []
    assert 'pytest_ha_paad' in _names(public, 'oncotree=PANET')


def test_the_one_sample_endpoint_carries_records(harmonized):
    from caper.views_apis import ProjectSampleDetailView
    public = harmonized['public']
    resp = _view(ProjectSampleDetailView,
                 f"/api/v1/projects/{public['_id']}/samples/pytest_ha_lusc/",
                 project_id=str(public['_id']), sample_name='pytest_ha_lusc')
    assert resp.status_code == 200, resp.data
    assert resp.data[0]['harmonized']['cancer_type']['value']['code'] == 'LUSC'
    assert resp.data[0]['Cancer_type'] == 'Lung Squamous Cell Carcinoma'


def test_rows_carry_the_values_their_filters_match(harmonized):
    resp = _features(f"?project_id={harmonized['public']['_id']}")
    assert resp.status_code == 200, resp.data
    rows = {r['sample_name']: r for r in resp.data['results']}
    luad = rows['pytest_ha_luad']
    assert luad['cancer_type'] == 'Lung Adenocarcinoma'
    values = luad['harmonized_values']
    assert (values['cancer_type'], values['cancer_type_name']) == ('LUAD', 'Lung Adenocarcinoma')
    assert (values['tissue'], values['tissue_name']) == ('LUNG', 'Lung')
    assert (values['sex'], values['age_years'], values['pediatric']) == ('female', 45, False)
    assert (values['specimen_site'], values['disease_state']) == ('LIVER', 'metastatic')
    assert values['species'] == 9606 and values['confidence'] in ('high', 'medium', 'low')
    assert rows['pytest_ha_gbm']['harmonized_values']['groupings'] == ['GBM']
    assert rows['pytest_ha_nosex']['harmonized_values']['sex'] is None
    # Each value is one the filter on it returns the row for.
    for sample, row in rows.items():
        v = row['harmonized_values']
        if v['sex']:
            assert sample in _names(harmonized['public'], f"sex={v['sex']}")
        if v['cancer_type']:
            assert sample in _names(harmonized['public'], f"oncotree={v['cancer_type']}")
    # Selectable by name like any field.
    resp = _features(f"?project_id={harmonized['public']['_id']}&fields=sample_name,harmonized_values")
    assert set(resp.data['results'][0]) == {'sample_name', 'harmonized_values'}


def test_row_search_reports_the_vocabulary(harmonized):
    resp = _features(f"?project_id={harmonized['public']['_id']}&oncotree=LUNG&count_only=true")
    assert resp.status_code == 200, resp.data
    assert resp.data['count'] == 2
    assert resp.data['vocabulary']['oncotree'].startswith('oncotree_')


def test_harmonized_facets_count_what_their_filters_return(harmonized):
    """Each harmonized facet entry, filtered on under its own name, returns its count.

    Over the whole index the caller can see, as test_facet_values_are_all_filterable
    does for the raw facets, so the comparison holds whatever else is indexed.
    """
    from caper.views_apis import FeatureFacetsView
    facets = _view(FeatureFacetsView, '/api/v1/features/facets/')
    assert facets.status_code == 200
    assert facets.data['vocabulary']['oncotree'].startswith('oncotree_')
    data = facets.data['facets']
    lung = next(e for e in data['oncotree'] if e['value'] == 'LUNG')
    luad = next(e for e in data['oncotree'] if e['value'] == 'LUAD')
    assert lung['count'] >= luad['count'] + 1
    assert lung['label']
    wrong = []
    liver = next(e for e in data['specimen_site'] if e['value'] == 'LIVER')
    assert liver['label'] == 'Liver'
    assert next(e for e in data['specimen_site'] if e['value'] == 'lymph_node')['label'] == 'Lymph node'
    for name in ('oncotree', 'grouping', 'species', 'specimen_kind', 'specimen_site', 'disease_state', 'sex',
                 'assay_strategy', 'assay_analyte', 'assay_resolution', 'assay_read_type',
                 'idh_status', 'h3_status', 'codel_1p19q', 'pediatric', 'has_os'):
        assert name in data, name
        for entry in data[name]:
            resp = _features('?%s=%s&count_only=true' % (name, quote(str(entry['value']))))
            if resp.status_code != 200 or resp.data['count'] != entry['count']:
                wrong.append((name, entry, resp.status_code, resp.data.get('count')))
    assert not wrong, wrong


def test_glioma_markers_filter_from_the_sheet_and_from_the_cancer_type(monkeypatch):
    """A marker the sheet states and one the cancer type's name states are filtered alike.

    A sample outside the gliomas that states nothing has no value, and the
    filter takes no ``not_stated``: it would match every other cancer.
    """
    from caper.utils import collection_handle_primary

    project = _project('pytest harmonized glioma markers', {
        'pytest_hg_gb': ('Glioblastoma', 'Male', '60', {'idh_status': 'IDH-wildtype'}),
        'pytest_hg_odg': ('', 'Female', '40', {'oncotree_code': 'ODG'}),
        'pytest_hg_dmg': ('Diffuse Glioma', 'Female', '8', {'h3k27m': 'K27M'}),
        'pytest_hg_luad': ('Lung Adenocarcinoma', 'Female', '70'),
    })
    collection_handle_primary.insert_one(project)
    index_project(project)
    monkeypatch.setattr(api_features, 'index_is_usable', lambda: True)
    try:
        assert _names(project, 'idh_status=wildtype') == ['pytest_hg_gb']
        assert _names(project, 'idh_status=MUTANT') == ['pytest_hg_odg']
        assert _names(project, 'idh_status=mutant,wildtype') == ['pytest_hg_gb', 'pytest_hg_odg']
        assert _names(project, 'codel_1p19q=codeleted') == ['pytest_hg_odg']
        assert _names(project, 'h3_status=k27_altered') == ['pytest_hg_dmg']
        assert _names(project, 'h3_status=k27_altered&oncotree=DIFG') == ['pytest_hg_dmg']
        resp = _samples(f"?project_id={project['_id']}&idh_status=not_stated")
        assert resp.status_code == 400 and 'idh_status' in resp.data['error']
        rows = {r['sample_name']: r['harmonized_values']
                for r in _features(f"?project_id={project['_id']}").data['results']}
        assert (rows['pytest_hg_odg']['idh_status'], rows['pytest_hg_odg']['codel_1p19q']) == ('mutant', 'codeleted')
        assert rows['pytest_hg_luad']['idh_status'] is None
        records = {r['sample_name']: r['harmonized']
                   for r in _samples(f"?project_id={project['_id']}").data['results']}
        assert records['pytest_hg_luad']['idh_status']['absence_reason'] == 'not_applicable'
        assert records['pytest_hg_dmg']['idh_status']['absence_reason'] == 'missing'
        assert records['pytest_hg_odg']['idh_status']['rule'].startswith('cancer_type:ODG@')
    finally:
        collection_handle_primary.delete_one({'_id': project['_id']})
        unindex_project(project['_id'])
        seen_handle.delete_many({'version_chain_id': project['version_chain_id']})
