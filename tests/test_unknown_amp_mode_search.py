"""Genes of neighboring unknown amplification mode regions in the index and in search (#805).

An unknown feature's genes go on its parent feature rows in fields of their own, and a
gene search matches them only when asked to.  What has to hold:

- with the toggle off, every search answers exactly what it answered before;
- with it on, the rows it adds are the ones labelled ``unknown-amp-mode``,
  and the counts of what the unknown features add agree between the two modes.
"""
import copy

import pytest
from bson.objectid import ObjectId

import caper.api_features as api_features
from caper import feature_index
from caper.classifications import is_no_amplicon
from caper.feature_index import (
    UNKNOWN_FEATURE_GENE_IDS, UNKNOWN_FEATURE_GENES, UNKNOWN_FEATURE_GENES_DISPLAY, UNKNOWN_FEATURES_KNOWN,
    feature_index_handle, feature_rows_for_project, project_digest,
)
from caper.gene_ids import gene_ids_of


# ---------------------------------------------------------------------------
# The rows
# ---------------------------------------------------------------------------

def _project():
    return {
        '_id': ObjectId(),
        'project_name': 'Unknown features test',
        'private': 'public',
        'project_members': [],
        'runs': {
            'S1': [
                {'Sample_name': 'S1', 'Feature_ID': 'S1_amplicon1_ecDNA_1', 'Classification': 'ecDNA',
                 'All_genes': ['MYC'], 'Oncogenes': ['MYC'], 'Reference_version': 'hg38'},
                {'Sample_name': 'S1', 'Feature_ID': 'S1_amplicon1_ecDNA_2', 'Classification': 'ecDNA',
                 'All_genes': ['PVT1'], 'Oncogenes': [], 'Reference_version': 'hg38'},
                {'Sample_name': 'S1', 'Feature_ID': 'S1_amplicon2_Linear_1',
                 'Classification': 'Linear', 'All_genes': ['EGFR'], 'Oncogenes': ['EGFR'],
                 'Reference_version': 'hg38'},
            ],
            'S2': [],
        },
    }


def _unknown_features(genes=('CCND1', 'C17orf37'), bed=None):
    return {'S1': [{
        'amplicon_number': 1, 'feature': 'unknown_1',
        'parent_feature_ids': ['S1_amplicon1_ecDNA_1', 'S1_amplicon1_ecDNA_2'],
        'genes': [{'gene': g, 'gene_cn': 5.0, 'truncated': None,
                   'is_canonical_oncogene': g == 'CCND1', 'ncbi_id': None} for g in genes],
        'size_bp': 1000, 'unknown_amp_mode_BED_file': bed or ObjectId(),
    }]}


def _by_feature(rows):
    return {row['feature_id']: row for row in rows}


def test_every_parent_carries_its_unknown_feature_genes_and_nothing_else_does():
    rows = _by_feature(feature_rows_for_project(_project(), unknown_features=_unknown_features()))
    for parent in ('S1_amplicon1_ecDNA_1', 'S1_amplicon1_ecDNA_2'):
        assert rows[parent][UNKNOWN_FEATURE_GENES] == ['CCND1', 'C17ORF37']
        assert rows[parent][UNKNOWN_FEATURE_GENES_DISPLAY] == ['CCND1', 'C17orf37']
        assert rows[parent][UNKNOWN_FEATURE_GENE_IDS] == gene_ids_of('hg38', ['CCND1', 'C17ORF37'])
    assert rows['S1_amplicon2_Linear_1'][UNKNOWN_FEATURE_GENES] == []
    assert all(row[UNKNOWN_FEATURES_KNOWN] for row in rows.values())


def test_unknown_feature_genes_never_join_the_features_own_genes():
    rows = _by_feature(feature_rows_for_project(_project(), unknown_features=_unknown_features()))
    assert rows['S1_amplicon1_ecDNA_1']['genes'] == ['MYC']
    assert 'CCND1' not in rows['S1_amplicon1_ecDNA_1']['genes_display']


def test_unknown_features_not_known_are_not_none():
    unknown = feature_rows_for_project(_project(), unknown_features=None)
    none = feature_rows_for_project(_project(), unknown_features={})
    assert not any(row[UNKNOWN_FEATURES_KNOWN] for row in unknown)
    assert all(row[UNKNOWN_FEATURES_KNOWN] for row in none)
    assert all(row[UNKNOWN_FEATURE_GENES] == [] for row in unknown + none)


def test_the_rows_are_otherwise_what_they_were():
    """Unknown features add fields; every other field of every row is unchanged."""
    added = {UNKNOWN_FEATURE_GENES, UNKNOWN_FEATURE_GENE_IDS, UNKNOWN_FEATURE_GENES_DISPLAY, UNKNOWN_FEATURES_KNOWN}
    project = _project()
    before = feature_rows_for_project(project)
    after = feature_rows_for_project(project, unknown_features=_unknown_features())
    assert len(before) == len(after)
    for old, new in zip(before, after):
        assert {k: v for k, v in old.items() if k not in added} == \
               {k: v for k, v in new.items() if k not in added}


def test_digest_follows_the_unknown_feature_genes_but_not_their_bed():
    project = _project()
    first = project_digest(project, _unknown_features())
    assert project_digest(project, _unknown_features(bed=ObjectId())) == first
    assert project_digest(project, _unknown_features(genes=('CCND1',))) != first
    assert project_digest(project, None) != first


def test_a_project_without_known_unknown_features_keeps_its_digest():
    """project_samples.regions() is None for a document loaded without a status, which is
    every version before #805: their digest must not move with this change
    beyond the schema version, or the drift check would call them stale for
    a reason that is not in the data."""
    project = _project()
    assert project_digest(project) == project_digest(project, None)


# ---------------------------------------------------------------------------
# The API
# ---------------------------------------------------------------------------

def _row(project_id, sample, feature_id, classification, genes, unknown=(), build='hg38',
         known=True):
    upper = [g.upper() for g in genes]
    unknown_feature_upper = [g.upper() for g in unknown]
    return feature_index._row(
        project_id=project_id, project_name='Reg', project_sample_count=4,
        visibility='public', members=[], run_key=sample, sample_name=sample,
        feature_id=feature_id, classification=classification,
        genes=upper, genes_display=list(genes), gene_ids=gene_ids_of(build, upper),
        oncogenes=[], oncogenes_display=[], locations=[], reference_build=build,
        numbers={key: None for key, _ in feature_index._FEATURE_NUMBERS},
        metadata={}, extra_metadata={}, has_amplicon=not is_no_amplicon(classification),
        unknown_features_known=known, unknown_feature_genes=unknown_feature_upper,
        unknown_feature_gene_ids=gene_ids_of(build, unknown_feature_upper), unknown_feature_genes_display=list(unknown))


@pytest.fixture
def corpus(monkeypatch):
    """Four samples:

    R1  CCND1 on its ecDNA
    R2  CCND1 only in the unknown feature beside its ecDNA (two parents), MYC on one of them
    R3  MYC on an ecDNA, CCND1 in the unknown feature of a BFB in another amplicon
    R4  unknown features not known
    """
    project = ObjectId()
    rows = [
        _row(project, 'R1', 'R1_a1', 'ecDNA', ['CCND1']),
        _row(project, 'R2', 'R2_a1_1', 'ecDNA', ['MYC'], unknown=['CCND1', 'ORAOV1']),
        _row(project, 'R2', 'R2_a1_2', 'ecDNA', ['PVT1'], unknown=['CCND1', 'ORAOV1']),
        _row(project, 'R3', 'R3_a1', 'ecDNA', ['MYC']),
        _row(project, 'R3', 'R3_a2', 'BFB', ['EGFR'], unknown=['CCND1']),
        _row(project, 'R4', 'R4_a1', 'ecDNA', ['MYC'], known=False),
    ]
    feature_index_handle.insert_many(rows)
    monkeypatch.setattr(api_features, 'index_is_usable', lambda: True)
    yield project
    feature_index_handle.delete_many({'project_id': project})


def _api(corpus, qs, path='/api/v1/features/'):
    from django.contrib.auth.models import AnonymousUser
    from django.test import RequestFactory
    from caper.views_apis import FeatureSamplesView, FeatureSearchView
    view = FeatureSamplesView if path.endswith('samples/') else FeatureSearchView
    request = RequestFactory(SERVER_NAME='localhost').get(f'{path}?project_id={corpus}&{qs}')
    request.user = AnonymousUser()
    return view.as_view()(request)


def _features(response):
    return {row['feature_id']: row['matched_in'] for row in response.data['results']}


def test_off_by_default_a_gene_matches_on_the_feature_only(corpus):
    response = _api(corpus, 'gene_any=CCND1')
    assert _features(response) == {'R1_a1': 'feature'}
    # And says what it left out: three rows in two samples.
    assert response.data['unknown_amp_mode'] == {'included': False, 'count': 3, 'sample_count': 2}


def test_included_the_added_rows_are_labelled_and_counted_the_same(corpus):
    response = _api(corpus, 'gene_any=CCND1&include_unknown_amp_mode=true')
    assert _features(response) == {'R1_a1': 'feature', 'R2_a1_1': 'unknown-amp-mode',
                                   'R2_a1_2': 'unknown-amp-mode', 'R3_a2': 'unknown-amp-mode'}
    assert response.data['unknown_amp_mode'] == {'included': True, 'count': 3, 'sample_count': 2}
    assert response.data['count'] == 4 and response.data['sample_count'] == 3


def test_count_only_reports_the_same(corpus):
    off = _api(corpus, 'gene_any=CCND1&count_only=true').data
    on = _api(corpus, 'gene_any=CCND1&count_only=true&include_unknown_amp_mode=true').data
    assert on['count'] - off['count'] == off['unknown_amp_mode']['count']
    assert on['sample_count'] - off['sample_count'] == on['unknown_amp_mode']['sample_count']


def test_same_sample_and_through_an_unknown_feature_labels_every_row_it_adds(corpus):
    """R3 has MYC on one amplicon and CCND1 only in another's unknown feature: it
    answers MYC AND CCND1 only with unknown_features, so its MYC row is one the
    unknown features add although MYC matched on the feature."""
    assert _api(corpus, 'gene_all=MYC,CCND1').data['count'] == 0
    response = _api(corpus, 'gene_all=MYC,CCND1&include_unknown_amp_mode=true')
    assert set(_features(response).values()) == {'unknown-amp-mode'}
    assert {r['sample_name'] for r in response.data['results']} == {'R2', 'R3'}


def test_same_amp_through_an_unknown_feature_needs_it_on_that_row(corpus):
    response = _api(corpus, 'gene_all=MYC,CCND1&same_amp=true&include_unknown_amp_mode=true')
    assert _features(response) == {'R2_a1_1': 'unknown-amp-mode'}


def test_a_search_without_genes_is_untouched(corpus):
    off = _api(corpus, 'classification=ecDNA').data
    on = _api(corpus, 'classification=ecDNA&include_unknown_amp_mode=true').data
    assert off['count'] == on['count'] == 5
    assert off['unknown_amp_mode']['count'] == 0


def test_rows_report_the_unknown_feature_genes_and_whether_they_are_known(corpus):
    rows = {row['feature_id']: row for row in _api(corpus, 'gene_any=MYC').data['results']}
    assert rows['R2_a1_1']['unknown_amp_mode_genes'] == ['CCND1', 'ORAOV1']
    assert rows['R3_a1']['unknown_amp_mode_genes'] == []
    assert rows['R3_a1']['unknown_amp_mode_known'] is True
    assert rows['R4_a1']['unknown_amp_mode_known'] is False


def test_the_samples_endpoint_labels_samples(corpus):
    response = _api(corpus, 'gene_any=CCND1&include_unknown_amp_mode=true',
                    path='/api/v1/features/samples/')
    assert {r['sample_name']: r['matched_in'] for r in response.data['results']} == {
        'R1': 'feature', 'R2': 'unknown-amp-mode', 'R3': 'unknown-amp-mode'}
    assert response.data['unknown_amp_mode']['sample_count'] == 2


def test_the_parameter_is_a_boolean(corpus):
    assert _api(corpus, 'gene_any=CCND1&include_unknown_amp_mode=maybe').status_code == 400


# ---------------------------------------------------------------------------
# The search page's query
# ---------------------------------------------------------------------------

def _page(corpus, genes, include=False, same_sample=False):
    from caper.search_index import search_from_index
    return search_from_index(genequery=genes, project_ids=[corpus], include_no_amp=True,
                             no_filter=True, gene_same_sample=same_sample,
                             include_unknown_amp_mode=include)


def test_the_page_off_matches_the_feature_and_counts_what_it_left_out(corpus):
    found = _page(corpus, 'CCND1')
    assert [row['Feature_ID'] for row in found['public_sample_data']] == ['R1_a1']
    assert found['unknown_amp_mode'] == {'included': False, 'feature_samples': 1,
                                         'unknown_feature_only_samples': 2}


def test_the_page_on_adds_and_marks_those_samples(corpus):
    found = _page(corpus, 'CCND1', include=True)
    marked = {row['Feature_ID']: row['matched_in'] for row in found['public_sample_data']}
    assert marked == {'R1_a1': 'feature', 'R2_a1_1': 'unknown-amp-mode',
                      'R2_a1_2': 'unknown-amp-mode', 'R3_a2': 'unknown-amp-mode'}
    assert found['unknown_amp_mode'] == {'included': True, 'feature_samples': 1,
                                         'unknown_feature_only_samples': 2}


def test_the_page_and_the_api_agree_on_a_same_sample_and(corpus):
    page = _page(corpus, 'MYC&CCND1', include=True, same_sample=True)
    api = _api(corpus, 'gene_all=MYC,CCND1&include_unknown_amp_mode=true').data
    assert {row['Feature_ID'] for row in page['public_sample_data']} == \
           {row['feature_id'] for row in api['results']}


def test_the_fields_rows_carry_are_pinned_to_the_schema_version():
    """A field added to the rows reaches a deployment's index only through a
    rebuild, and only SCHEMA_VERSION makes the index guard and --check say one
    is due.  The unknown feature fields were first written without the bump.  Change
    this list and the version together."""
    rows = feature_rows_for_project(_project(), unknown_features=_unknown_features())
    assert (feature_index.SCHEMA_VERSION, sorted(rows[0])) == (11, sorted([
        'project_id', 'project_name', 'sample_key', 'project_name_lower', 'project_sample_count',
        'visibility', 'project_members', 'run_key', 'sample_name', 'sample_name_lower',
        'feature_id', 'classification', 'has_amplicon', 'genes', 'gene_ids', 'genes_display',
        'oncogenes', 'oncogenes_display', 'locations', 'reference_build',
        *(key for key, _ in feature_index._FEATURE_NUMBERS),
        'metadata', 'extra_metadata', 'harmonized',
        UNKNOWN_FEATURE_GENES, UNKNOWN_FEATURE_GENE_IDS, UNKNOWN_FEATURE_GENES_DISPLAY, UNKNOWN_FEATURES_KNOWN, 'schema_version']))
