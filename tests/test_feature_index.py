"""The feature index must say what a search over the project documents says.

The index is derived data, so the defect to guard against is not corruption --
a rebuild fixes that -- but *divergence*: the index quietly answering a
different question than ``get_samples_from_features`` answers, so that a search
served from the index returns a different set of samples than the same search
served the old way, and nobody notices because both return something.

So the load-bearing tests here are the equivalence ones. The rest cover the
normalisations they depend on.
"""
import copy

import pytest
from bson.objectid import ObjectId

from caper.feature_index import (
    SCHEMA_VERSION,
    feature_rows_for_project,
    normalize_gene,
    normalize_reference,
    project_digest,
)
from caper.search import get_samples_from_features


def _project(**overrides):
    """A project document shaped the way the real ones are.

    ``All_genes`` is written here the way it is actually stored: as a list of
    strings that have been through a repr at some point and carry stray quote
    characters. Writing a clean list would test a document this site does not
    have.
    """
    project = {
        '_id': ObjectId(),
        'project_name': 'Test Project',
        'private': 'public',
        'project_members': ['someone@example.org'],
        'runs': {
            'sample_365': [
                {
                    'Sample_name': 'sample_365',
                    'Feature_ID': 'sample_365_amplicon1',
                    'Classification': 'ecDNA',
                    'All_genes': ["'MYC'", "'PVT1'", "'MYC'"],
                    'Oncogenes': ["'MYC'"],
                    'Location': ["'chr8:127000000-128000000'"],
                    'Reference_version': 'GRCh38',
                    'Sample_type': 'Cell Line',
                    'Cancer_type': 'Glioblastoma',
                    'Tissue_of_origin': 'Brain',
                    # In the mix of types prod holds (measured 2026-09-16):
                    # floats, ints, numeric strings, and 'NA'.
                    'Feature_maximum_copy_number': 91.00208132312208,
                    'Feature_median_copy_number': '88.5',
                    'Complexity_score': 'NA',
                    'Captured_interval_length': 1461334,
                },
                {
                    'Sample_name': 'sample_365',
                    'Feature_ID': 'sample_365_amplicon2',
                    'Classification': 'BFB',
                    'All_genes': ["'EGFR'"],
                    'Oncogenes': ["'EGFR'"],
                    'Location': ["'chr7:55000000-55300000'"],
                    'Reference_version': 'GRCh38',
                    'Sample_type': 'Cell Line',
                    'Cancer_type': 'Glioblastoma',
                    'Tissue_of_origin': 'Brain',
                },
            ],
            'sample_366': [],
        },
        'sample_data': [
            {'Sample_name': 'sample_366', 'Sample_type': 'Tissue',
             'Cancer_type': 'Sarcoma', 'Tissue_of_origin': 'Bone'},
        ],
    }
    project.update(overrides)
    return project


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('raw, expected', [
    ("'MYC'", 'MYC'),
    ('"MYC"', 'MYC'),
    ('  myc  ', 'MYC'),
    ('MYC', 'MYC'),
])
def test_normalize_gene_strips_quotes_and_case(raw, expected):
    assert normalize_gene(raw) == expected


@pytest.mark.parametrize('raw, expected', [
    ('GRCh37', 'hg19'),
    ('hg19', 'hg19'),
    ('GRCh38', 'hg38'),
    ('GRCh38_viral', 'hg38'),
    ('hg38', 'hg38'),
    ('', ''),
    (None, ''),
])
def test_normalize_reference_matches_coamp_equivalence(raw, expected):
    assert normalize_reference(raw) == expected


def test_unknown_reference_is_kept_verbatim():
    """An unrecognised build is not silently folded into hg19 or hg38.

    Mapping it to one of the two would be a claim about comparability that
    nothing supports, and it would be invisible afterwards. Keeping the string
    means a facet on reference_build shows it and someone can decide.
    """
    assert normalize_reference('mm10') == 'mm10'


# ---------------------------------------------------------------------------
# Row construction
# ---------------------------------------------------------------------------

def test_one_row_per_feature_plus_one_per_zero_feature_sample():
    rows = feature_rows_for_project(_project())
    assert len(rows) == 3
    assert {row['feature_id'] for row in rows} == {
        'sample_365_amplicon1', 'sample_365_amplicon2', ''}


def test_genes_are_normalised_and_deduplicated():
    rows = feature_rows_for_project(_project())
    amplicon1 = next(row for row in rows if row['feature_id'] == 'sample_365_amplicon1')
    assert amplicon1['genes'] == ['MYC', 'PVT1']


def test_zero_feature_row_inherits_metadata_from_sample_data():
    """A sample with no amplicon has no feature to carry its metadata.

    get_samples_from_features recovers it from the project's cached
    sample_data, and the index has to recover it from the same place or a
    cancer-type filter would drop these samples where the search page keeps
    them.
    """
    rows = feature_rows_for_project(_project())
    zero = next(row for row in rows if row['sample_name'] == 'sample_366')
    assert zero['metadata']['Cancer_type'] == 'Sarcoma'
    assert zero['metadata']['Tissue_of_origin'] == 'Bone'
    assert zero['has_amplicon'] is False
    assert zero['genes'] == []


@pytest.mark.parametrize('classification', ['NA', 'No FSCNA', 'no fscna', 'na'])
def test_no_amplicon_classifications_are_flagged_whatever_the_case(classification):
    project = _project()
    project['runs']['sample_365'][0]['Classification'] = classification
    rows = feature_rows_for_project(project)
    row = next(row for row in rows if row['feature_id'] == 'sample_365_amplicon1')
    assert row['has_amplicon'] is False


def test_has_amplicon_is_a_stored_flag_not_an_absent_field():
    """Every row carries the flag, so a query can ask for either answer.

    Relying on a field's absence to mean 'no amplicon' is the shape that has
    caught this codebase out before: absence also means 'written by an older
    version', and the two are indistinguishable at query time.
    """
    rows = feature_rows_for_project(_project())
    assert all('has_amplicon' in row for row in rows)
    assert {row['has_amplicon'] for row in rows} == {True, False}


def test_the_feature_numbers_are_floats_or_none_whatever_the_source_type():
    """Prod stores the four AmpliconClassifier numbers as floats, ints, numeric
    strings and the string 'NA' side by side (measured 2026-09-16: 27,040
    floats, 90 ints, 11,849 'NA' for Captured_interval_length alone).  A
    caller sorting or plotting them must never see a string, and 'NA' must
    become None rather than 0 -- 0 would rank a cleared sample as the lowest
    copy number in the corpus."""
    rows = feature_rows_for_project(_project())
    amplicon1 = next(row for row in rows if row['feature_id'] == 'sample_365_amplicon1')
    assert amplicon1['feature_max_copy_number'] == 91.00208132312208
    assert amplicon1['feature_median_copy_number'] == 88.5
    assert amplicon1['complexity_score'] is None
    assert amplicon1['captured_interval_length'] == 1461334.0
    assert all(isinstance(amplicon1[key], float) for key in
               ('feature_max_copy_number', 'feature_median_copy_number',
                'captured_interval_length'))


def test_every_row_carries_every_feature_number_key():
    """Absent and null must not be confused: a row written by this builder
    always has the four keys, so a projection on them never returns a
    document missing the column, and a row missing them is one written by an
    older schema."""
    keys = ('feature_max_copy_number', 'feature_median_copy_number',
            'complexity_score', 'captured_interval_length')
    rows = feature_rows_for_project(_project())
    assert all(key in row for row in rows for key in keys)
    cleared = next(row for row in rows if row['feature_id'] == '')
    assert all(cleared[key] is None for key in keys)
    # A feature that simply lacks the columns (an older aggregator) is None too.
    amplicon2 = next(row for row in rows if row['feature_id'] == 'sample_365_amplicon2')
    assert all(amplicon2[key] is None for key in keys)


def test_project_with_no_runs_yields_no_rows():
    assert feature_rows_for_project(_project(runs={})) == []


def test_runs_that_is_not_a_dict_yields_no_rows():
    """Upload placeholders and half-written documents exist; they are not rows."""
    assert feature_rows_for_project(_project(runs=None)) == []
    assert feature_rows_for_project(_project(runs=[])) == []


# ---------------------------------------------------------------------------
# The digest, which is what the drift check believes
# ---------------------------------------------------------------------------

def test_digest_ignores_fields_the_rows_are_not_built_from():
    """A download counter ticking is not drift.

    If it were, the drift report would be noise inside a day and nobody would
    read it -- which would cost more than the check is worth.
    """
    project = _project()
    before = project_digest(project)
    project['downloads'] = 41
    project['views'] = 9001
    project['project_downloads'] = {'2026-09-07': 3}
    assert project_digest(project) == before


def test_digest_changes_when_a_gene_changes():
    project = _project()
    before = project_digest(project)
    project['runs']['sample_365'][0]['All_genes'].append("'CDK4'")
    assert project_digest(project) != before


def test_digest_changes_when_visibility_or_membership_changes():
    """Both decide who a row is returned to, so both are part of the source."""
    project = _project()
    before = project_digest(project)
    project['private'] = 'private'
    assert project_digest(project) != before

    project = _project()
    before = project_digest(project)
    project['project_members'].append('someone-else@example.org')
    assert project_digest(project) != before


def test_digest_is_insensitive_to_member_order():
    project = _project(project_members=['a@example.org', 'b@example.org'])
    reordered = _project(project_members=['b@example.org', 'a@example.org'])
    reordered['_id'] = project['_id']
    assert project_digest(project) == project_digest(reordered)


def test_schema_version_is_part_of_the_digest():
    """Changing the builder has to invalidate every stored digest.

    Otherwise a release that changes what a row contains leaves the whole
    corpus reporting 'current' while every row is built the old way.
    """
    import caper.feature_index as fi

    project = _project()
    before = project_digest(project)
    original = fi.SCHEMA_VERSION
    try:
        fi.SCHEMA_VERSION = original + 1
        assert project_digest(project) != before
    finally:
        fi.SCHEMA_VERSION = original


def test_rows_carry_the_schema_version_they_were_built_by():
    rows = feature_rows_for_project(_project())
    assert all(row['schema_version'] == SCHEMA_VERSION for row in rows)


# ---------------------------------------------------------------------------
# Equivalence with the search path being replaced
# ---------------------------------------------------------------------------

def _search_rows(project, **kwargs):
    """Run the existing search over one project.

    Deep-copied because replace_space_to_underscore rewrites the project's
    feature dicts in place, so calling this twice on one document does not
    measure the same thing twice.
    """
    options = {
        'genequery': None, 'classquery': None, 'metadata_sample_name': None,
        'metadata_sample_type': None, 'metadata_cancer_type': None,
        'metadata_tissue_origin': None, 'extra_metadata': None,
        'include_no_amp': True, 'no_filter': True,
    }
    options.update(kwargs)
    return get_samples_from_features([copy.deepcopy(project)], **options)


def _key(sample_name, feature_id):
    return (str(sample_name), str(feature_id))


def test_index_covers_exactly_the_rows_search_returns():
    project = _project()
    indexed = {_key(row['sample_name'], row['feature_id'])
               for row in feature_rows_for_project(project)}
    searched = {_key(row.get('Sample_name'), row.get('Feature_ID', ''))
                for row in _search_rows(project)}
    assert indexed == searched


def test_gene_match_agrees_with_the_search_gene_filter():
    """The index's gene array must select the same rows the pandas filter does.

    This is the test that would fail if normalisation drifted -- a stray quote
    left on one side, or a case difference -- and it is the failure that would
    otherwise show up as a search silently returning fewer samples.
    """
    project = _project()
    indexed = {_key(row['sample_name'], row['feature_id'])
               for row in feature_rows_for_project(project)
               if 'MYC' in row['genes']}
    searched = {_key(row.get('Sample_name'), row.get('Feature_ID', ''))
                for row in _search_rows(project, genequery='MYC')}
    assert indexed == searched
    assert indexed == {('sample_365', 'sample_365_amplicon1')}


def test_and_across_genes_is_per_feature_in_todays_search():
    """Today's '&' means one amplicon carries both genes, not one sample.

    Recorded as a test because the API's gene_all default deliberately widens
    this to the sample, and that widening is a behaviour change someone will
    have to be told about. Measured on prod on 2026-09-07 the widening is
    real and uneven: MYC+EGFR goes from 11 rows to 32 samples, CDK4+MDM2 from
    102 to 114 -- 12q neighbours share an amplicon, genes on different
    chromosomes do not.
    """
    project = _project()
    searched = _search_rows(project, genequery='MYC&EGFR')
    assert searched == []

    rows = feature_rows_for_project(project)
    per_sample = {}
    for row in rows:
        per_sample.setdefault(row['sample_name'], set()).update(row['genes'])
    assert {'MYC', 'EGFR'} <= per_sample['sample_365']


def test_the_scan_answers_all_genes_in_one_sample():
    """The fallback path's "all of them, anywhere in the sample": the rows
    carrying any of the genes, kept only for samples that carry every one."""
    from caper.search import _samples_carrying_all
    project = _project()
    rows = _samples_carrying_all(_search_rows(project, genequery='MYC|EGFR'), ['MYC', 'EGFR'])
    assert rows and {row['Sample_name'] for row in rows} == {'sample_365'}
    assert _samples_carrying_all(_search_rows(project, genequery='MYC|EGFR'),
                                 ['MYC', 'EGFR', 'NOSUCHGENE']) == []


def test_classification_is_stored_verbatim_for_the_class_filter():
    rows = feature_rows_for_project(_project())
    assert {row['classification'] for row in rows} == {'ecDNA', 'BFB', 'NA'}


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------

class _User:
    def __init__(self, authenticated=True, username='someone', email='someone@example.org'):
        self.is_authenticated = authenticated
        self.username = username
        self.email = email


def test_anonymous_sees_public_rows_only():
    from caper.feature_index import index_access_filter
    from caper.visibility import PUBLIC_QUERY_VALUES

    assert index_access_filter(_User(authenticated=False)) == {
        'visibility': {'$in': PUBLIC_QUERY_VALUES}}


def test_anonymous_filter_has_no_membership_branch():
    """The failure to guard against is an unauthenticated request reaching
    restricted rows because a branch was added for the logged-in case and not
    fenced off from the anonymous one."""
    from caper.feature_index import index_access_filter

    assert '$or' not in index_access_filter(_User(authenticated=False))
    assert 'project_members' not in repr(index_access_filter(None))


def test_member_filter_matches_username_and_email():
    """project_members holds both spellings, so matching one of them silently
    hides a user's own projects from them."""
    from caper.feature_index import index_access_filter

    query = index_access_filter(_User())
    restricted = next(branch for branch in query['$or'] if 'project_members' in branch)
    assert restricted['project_members']['$in'] == ['someone', 'someone@example.org']


def test_hidden_public_is_restricted_not_public():
    """Unlisted projects are reachable by URL and must not be search results.

    site_statistics counts hidden_public in its own bucket while access control
    folds it in with private; taking the statistics sense here would publish
    every unlisted project.
    """
    from caper.feature_index import index_access_filter
    from caper.visibility import PUBLIC_QUERY_VALUES, RESTRICTED_QUERY_VALUES

    assert 'hidden_public' not in PUBLIC_QUERY_VALUES
    assert 'hidden_public' in RESTRICTED_QUERY_VALUES

    public_branch = index_access_filter(_User(authenticated=False))
    assert 'hidden_public' not in public_branch['visibility']['$in']


def test_user_without_identities_gets_the_public_filter():
    from caper.feature_index import index_access_filter
    from caper.visibility import PUBLIC_QUERY_VALUES

    assert index_access_filter(_User(username=None, email='')) == {
        'visibility': {'$in': PUBLIC_QUERY_VALUES}}


def test_visibility_values_are_imported_not_restated():
    """A copy of the visibility lists here would be the eleventh hand-written
    copy, and the reason visibility.py exists is that the tenth went stale."""
    source = open('caper/caper/feature_index.py').read()
    assert 'from .visibility import' in source
    assert "'hidden_public'" not in source.split('def index_access_filter')[0]


def test_visibility_is_normalised_into_the_row():
    """Derived data holds one encoding, not the two the projects hold.

    The legacy boolean is what makes ``{'private': False}`` match nothing and
    ``if project['private']`` true for a public project. Neither trap should be
    reachable from the index at all.
    """
    rows = feature_rows_for_project(_project(private=False))
    assert {row['visibility'] for row in rows} == {'public'}

    rows = feature_rows_for_project(_project(private=True))
    assert {row['visibility'] for row in rows} == {'private'}

    rows = feature_rows_for_project(_project(private='hidden_public'))
    assert {row['visibility'] for row in rows} == {'hidden_public'}


def test_rewriting_a_boolean_visibility_to_its_string_is_not_drift():
    """False and 'public' mean the same thing and build the same rows.

    Reporting that as drift would make a visibility backfill look like the
    whole corpus needing a rebuild.
    """
    boolean = _project(private=False)
    assert project_digest(boolean) == project_digest({**boolean, 'private': 'public'})


def test_changing_visibility_for_real_is_still_drift():
    boolean_private = _project(private=True)
    made_public = {**boolean_private, 'private': 'public'}
    assert project_digest(boolean_private) != project_digest(made_public)


# ---------------------------------------------------------------------------
# Display spelling vs match spelling
# ---------------------------------------------------------------------------

def test_display_genes_keep_their_case():
    """1,083 symbols in the corpus are not upper-case.

    Measured on caper-dev 2026-09-07: 11,986 of 325,264 gene mentions differ
    from their upper-case form, nearly all open reading frame names whose
    canonical refGene spelling is mixed case. Showing C17ORF37 for C17orf37
    would put a symbol on screen that is not the gene's name.
    """
    project = _project()
    project['runs']['sample_365'][0]['All_genes'] = ["'C17orf37'", "'MYC'"]
    rows = feature_rows_for_project(project)
    row = next(r for r in rows if r['feature_id'] == 'sample_365_amplicon1')

    assert row['genes_display'] == ['C17orf37', 'MYC']
    assert row['genes'] == ['C17ORF37', 'MYC']


def test_matching_is_still_case_insensitive():
    """The upper-cased array is what a query matches, so case cannot miss."""
    project = _project()
    project['runs']['sample_365'][0]['All_genes'] = ["'C17orf37'"]
    row = feature_rows_for_project(project)[0]
    assert 'C17ORF37' in row['genes']


def test_display_genes_are_not_deduplicated():
    """Today's output does not deduplicate, so neither does the display array.

    Deduplicating would be an improvement, and an improvement is a difference:
    a result served from the index has to be indistinguishable from one served
    the old way, or the equivalence gate is measuring the wrong thing.
    """
    project = _project()
    project['runs']['sample_365'][0]['All_genes'] = ["'MYC'", "'PVT1'", "'MYC'"]
    row = feature_rows_for_project(project)[0]

    assert row['genes_display'] == ['MYC', 'PVT1', 'MYC']
    assert row['genes'] == ['MYC', 'PVT1']


def test_display_genes_match_what_the_old_search_returns():
    """Byte-for-byte against get_samples_from_features, not by eye."""
    project = _project()
    project['runs']['sample_365'][0]['All_genes'] = ["'C17orf37'", "'MYC'", "'MYC'"]

    indexed = {row['feature_id']: row['genes_display']
               for row in feature_rows_for_project(project)}
    for row in _search_rows(project):
        feature_id = str(row.get('Feature_ID', ''))
        if feature_id in indexed and row.get('All_genes') is not None:
            assert indexed[feature_id] == list(row['All_genes'])


def test_oncogenes_carry_both_spellings_too():
    project = _project()
    project['runs']['sample_365'][0]['Oncogenes'] = ["'C17orf37'"]
    row = feature_rows_for_project(project)[0]
    assert row['oncogenes_display'] == ['C17orf37']
    assert row['oncogenes'] == ['C17ORF37']


# ---------------------------------------------------------------------------
# Metadata lifted out of the uploaded sheet
# ---------------------------------------------------------------------------

def _project_with_uploaded_metadata(**metadata):
    project = _project()
    for feature in project['runs']['sample_365']:
        feature['Cancer_type'] = ''
        feature['extra_metadata_from_csv'] = dict(metadata)
    return project


def test_cancer_type_is_lifted_out_of_the_uploaded_sheet():
    """A row can hold the metadata and no Cancer_type of its own.

    A project re-uploaded without a fresh metadata sheet before mid-2026
    carried extra_metadata_from_csv forward without rewriting the columns. The
    old path lifts the value back out at search time; an index that did not
    would report '' for samples the site shows as 'Adenocarcinoma' -- which is
    what 3 of the dev corpus's projects actually do.
    """
    project = _project_with_uploaded_metadata(cancer_type='Adenocarcinoma')
    rows = feature_rows_for_project(project)
    amplicon = next(r for r in rows if r['feature_id'] == 'sample_365_amplicon1')
    assert amplicon['metadata']['Cancer_type'] == 'Adenocarcinoma'


def test_the_sheet_overwrites_the_row_rather_than_only_filling_blanks():
    """`df.loc[values.index, column] = values` assigns, it does not coalesce.

    Reading it as a fallback-for-blanks is the natural misreading and produces
    a different answer for every row that has both.
    """
    project = _project_with_uploaded_metadata(cancer_type='Adenocarcinoma')
    for feature in project['runs']['sample_365']:
        feature['Cancer_type'] = 'Glioblastoma'
    rows = feature_rows_for_project(project)
    amplicon = next(r for r in rows if r['feature_id'] == 'sample_365_amplicon1')
    assert amplicon['metadata']['Cancer_type'] == 'Adenocarcinoma'


def test_a_blank_sheet_value_does_not_erase_the_rows_own():
    """Blanks are dropped, not written through.

    A sheet that leaves cancer_type empty for a sample must not erase what the
    AmpliconSuite run already recorded.
    """
    project = _project_with_uploaded_metadata(cancer_type='   ')
    for feature in project['runs']['sample_365']:
        feature['Cancer_type'] = 'Glioblastoma'
    rows = feature_rows_for_project(project)
    amplicon = next(r for r in rows if r['feature_id'] == 'sample_365_amplicon1')
    assert amplicon['metadata']['Cancer_type'] == 'Glioblastoma'


def test_the_sheet_key_is_matched_case_insensitively():
    project = _project_with_uploaded_metadata(Cancer_Type='Adenocarcinoma')
    rows = feature_rows_for_project(project)
    amplicon = next(r for r in rows if r['feature_id'] == 'sample_365_amplicon1')
    assert amplicon['metadata']['Cancer_type'] == 'Adenocarcinoma'


def test_lifted_metadata_matches_what_the_old_search_returns():
    """Compared against get_samples_from_features, not asserted by hand."""
    project = _project_with_uploaded_metadata(
        cancer_type='Adenocarcinoma', sample_type='Cell Line',
        tissue_of_origin='Ovary')

    indexed = {r['feature_id']: r['metadata'] for r in feature_rows_for_project(project)}
    for row in _search_rows(project):
        feature_id = str(row.get('Feature_ID', ''))
        if feature_id not in indexed:
            continue
        for column in ('Sample_type', 'Cancer_type', 'Tissue_of_origin'):
            assert indexed[feature_id][column] == (row.get(column) or '')


def test_oncogenes_come_back_without_quote_characters_on_either_path():
    """The old path stripped All_genes and not Oncogenes; 51 dev rows show it."""
    project = _project()
    project['runs']['sample_365'][0]['Oncogenes'] = ["'ARID2'", "'MYC'"]

    indexed = feature_rows_for_project(project)[0]['oncogenes_display']
    assert indexed == ['ARID2', 'MYC']

    for row in _search_rows(project):
        if str(row.get('Feature_ID', '')) == 'sample_365_amplicon1':
            assert list(row['Oncogenes']) == ['ARID2', 'MYC']


# ---------------------------------------------------------------------------
# Harmonized sample metadata on the rows
# ---------------------------------------------------------------------------

def _harmonized_rows(project):
    from caper.feature_index import harmonize_for_index, sample_documents_for_project

    harmonized, record = harmonize_for_index(project)
    samples = harmonized.samples if harmonized else None
    return (feature_rows_for_project(project, samples),
            sample_documents_for_project(project, samples), record)


def test_rows_of_a_public_project_carry_their_samples_harmonized_values():
    rows, documents, record = _harmonized_rows(_project())
    assert record['status'] == 'ok'
    by_sample = {row['sample_name']: row['harmonized'] for row in rows}
    # 'Glioblastoma' with no IDH status stated stops above GB (no IDH claim),
    # and keeps the pre-2021 label, so the GBM grouping still finds it.
    assert by_sample['sample_365']['cancer_type'] == 'ADIFG'
    assert by_sample['sample_365']['cancer_type_path'] == ['BRAIN', 'DIFG', 'ADIFG']
    assert by_sample['sample_365']['groupings'] == ['GBM', 'GLIOMA']
    assert by_sample['sample_365']['specimen_kind'] == 'cell_line'
    assert by_sample['sample_365']['species'] == 9606
    # A zero-feature sample is harmonized from sample_data, as its row's
    # metadata is.
    assert by_sample['sample_366']['tissue'] == 'BONE'
    assert 'cancer_type:unmappable' in by_sample['sample_366']['absent']


def test_provenance_records_are_on_the_sample_document_only():
    """One copy per sample, not one per feature row."""
    rows, documents, _ = _harmonized_rows(_project())
    assert all('records' not in row['harmonized'] for row in rows)
    document = next(d for d in documents if d['sample_name'] == 'sample_365')
    record = document['harmonized']['records']['cancer_type']
    assert record['source'] == 'synonym'
    assert record['evidence'] == [{'column': 'cancer_type', 'raw_value': 'Glioblastoma'}]
    assert document['harmonized']['cancer_type'] == 'ADIFG'


@pytest.mark.parametrize('private', ['private', True])
def test_a_private_project_is_harmonized_but_not_reviewed(private):
    """Its members search it by harmonized values; its labels never reach review."""
    rows, documents, record = _harmonized_rows(_project(private=private))
    assert record['status'] == 'ok' and record['reviewable'] is False
    assert record['groups'] == 0
    assert rows and all(row['harmonized'] is not None for row in rows)
    assert documents and all(doc['harmonized'] is not None for doc in documents)


def test_hidden_public_is_harmonized():
    rows, _, record = _harmonized_rows(_project(private='hidden_public'))
    assert record['status'] == 'ok' and record['reviewable'] is True
    assert all(row['harmonized'] is not None for row in rows)


def test_a_harmonization_failure_leaves_the_rows_without_values(monkeypatch):
    """I5: a resolver bug takes values out of harmonized search, never rows out of search."""
    import caper.feature_index as fi

    class Broken:
        class rules:   # indexing reads the rule set's identity table before resolving
            sample_identities = {}
        tree = None

        def resolve(self, columns, decisions=None):
            raise RuntimeError('resolver bug')

    monkeypatch.setattr(fi, 'harmonization_resolver', lambda: Broken())
    rows, _, record = _harmonized_rows(_project())
    assert record['status'] == 'failed' and 'resolver bug' in record['error']
    assert len(rows) == 3 and all(row['harmonized'] is None for row in rows)


def test_digest_changes_with_the_rule_set_for_every_project(monkeypatch):
    """A rule change makes every project stale, private ones too: all are harmonized."""
    import caper.harmonize.rules as rules_module

    public, private = _project(), _project(private='private')
    before = project_digest(public), project_digest(private)

    class Edited:
        version = 'edited-rules'

    monkeypatch.setattr(rules_module, 'seed_rules', lambda: Edited())
    assert project_digest(public) != before[0]
    assert project_digest(private) != before[1]


def test_digest_changes_with_the_resolver_version(monkeypatch):
    import caper.harmonize.resolve as resolve_module

    project = _project()
    before = project_digest(project)
    monkeypatch.setattr(resolve_module, 'RESOLVER_VERSION', resolve_module.RESOLVER_VERSION + 1)
    assert project_digest(project) != before


def test_digest_changes_with_the_lineage():
    """Review groups are keyed by lineage, so a project moved to another one is re-grouped."""
    project = _project()
    before = project_digest(project)
    project['version_chain_id'] = 'another-chain'
    assert project_digest(project) != before


def test_every_sample_is_in_one_group_per_evidence_field():
    from caper.feature_index import harmonize_for_index
    from caper.harmonize.evidence import FIELDS

    harmonized, record = harmonize_for_index(_project())
    for field in FIELDS:
        groups = [g for g in harmonized.groups if g['field'] == field]
        names = sorted(name for g in groups for name in g['sample_names'])
        assert names == ['sample_365', 'sample_366'], field
        assert all(sum(o['samples'] for o in g['outcomes']) == g['sample_count'] for g in groups)
    assert record['groups'] == len(harmonized.groups)
    assert record['coverage']['cancer_type'] == {'synonym/medium': 1, 'unmappable': 1}


def test_a_group_id_is_stable_across_versions_of_a_lineage():
    """Decisions are keyed by group, and survive re-aggregation through the lineage (spec 9.2)."""
    from caper.feature_index import harmonize_for_index

    first = _project(version_chain_id='chain-1')
    second = _project(version_chain_id='chain-1')        # a new version: new _id
    other = _project(version_chain_id='chain-2')
    ids = [{g['group_id'] for g in harmonize_for_index(p)[0].groups} for p in (first, second, other)]
    assert ids[0] == ids[1]
    assert not ids[0] & ids[2]
