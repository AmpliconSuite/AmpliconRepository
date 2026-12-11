"""Harmonized filters on the search page: the API's filters, a cancer-type picker, and no silent fallback.

The page posts the API's parameter names and parses them with the same code, so
the same filter must return the same samples from both. Harmonized values exist
only on feature-index rows; a search that asks for one when the index cannot
serve it is refused, never answered without the filter.
"""
import pytest
from django.http import HttpResponse

from caper.harmonize import query
from caper.harmonize.vocab import DISEASE_STATES, MARKERS, SEXES, SPECIES, SPECIMEN_KINDS

from test_api_harmonized import _names, _samples, harmonized  # noqa: F401  (fixture)


# ── The picker ──────────────────────────────────────────────────────────────

def _values(text):
    return [entry['value'] for entry in query.suggest_cancer_types(text)]


def test_a_tissue_name_puts_the_tissue_first():
    assert _values('lung')[0] == 'LUNG'
    assert 'LUAD' in _values('lung adeno')


def test_codes_match_whatever_their_case():
    assert _values('luad')[0] == 'LUAD'
    assert query.resolve_typed('luad')[0]['value'] == 'LUAD'


def test_glioblastoma_resolves_to_the_grouping_not_one_idh_branch():
    """The pre-2021 label covers GB and the IDH-mutant astrocytomas: GBM is offered as one choice."""
    entry, _ = query.resolve_typed('glioblastoma')
    assert (entry['param'], entry['value']) == ('grouping', 'GBM')
    assert query.resolve_typed('GBM')[0]['value'] == 'GBM'


def test_text_a_sheet_would_be_read_as_resolves_the_same_way():
    entry, _ = query.resolve_typed('Prostate Cancer')
    assert entry['value'] == 'PROSTATE'
    assert entry['matched'] == 'Prostate Cancer'


def test_text_naming_several_types_is_not_searched_on_a_guess():
    """"Adenocarcinoma" names dozens of types and no one of them: the visitor picks."""
    entry, candidates = query.resolve_typed('adenocarcinoma')
    assert entry is None
    assert len(candidates) > 5


def test_sarcoma_searches_its_group_and_still_offers_each_type():
    entry, candidates = query.resolve_typed('sarcoma')
    assert (entry['param'], entry['value']) == ('grouping', 'SARCOMA')
    assert {'OS', 'LMS', 'SARCNOS'} <= {c['value'] for c in candidates}


@pytest.mark.parametrize('code, inside', [
    # bone, soft tissue, and the sarcomas filed under other organs
    ('OS', True), ('ES', True), ('CHDM', True), ('LMS', True), ('WDLS', True), ('GIST', True),
    ('ULMS', True), ('BA', True), ('MPT', True), ('CCSK', True), ('DFSP', True), ('MPNST', True),
    # epithelial, glial, haematolymphoid, and benign tumours OncoTree files beside sarcomas
    ('UCS', False), ('SARCL', False), ('SRCC', False), ('GSARC', False), ('HS', False), ('MS', False),
    ('ULM', False), ('FA', False), ('HEMA', False), ('CHBL', False), ('LM', False)])
def test_sarcoma_is_one_group_across_tissues(code, inside):
    """OncoTree has no sarcoma node: bone and soft tissue share none below the root."""
    from caper.harmonize.indexing import _groupings
    resolver = query._resolver()
    record = {'value': {'code': code, 'path': list(resolver.tree.path(code))}}
    assert ('SARCOMA' in _groupings(record, resolver.rules)) is inside


def test_mesothelioma_searches_every_site_at_once():
    """The MESOTHELIOMA grouping holds the three sites and site-not-stated."""
    entry, _ = query.resolve_typed('mesothelioma')
    assert (entry['param'], entry['value']) == ('grouping', 'MESOTHELIOMA')


@pytest.mark.parametrize('text', ['in situ', 'adenoma', 'DCIS', 'precancer', 'premalignant', 'pre-invasive'])
def test_precursor_lesions_are_offered_when_one_of_them_is_typed(text):
    """Typing a precursor type, or a word for precursors, offers the whole group too."""
    counts = {'oncotree': {'DCIS': 3, 'AIS': 6, 'AR:TVA': 13}, 'grouping': {'PRECURSOR': 28}}
    values = _values_with(text, counts)
    assert 'PRECURSOR' in values, values
    if text != 'DCIS':  # an exact code still comes first
        assert values[0] == 'PRECURSOR', values


def test_a_type_inside_a_group_does_not_resolve_to_the_group():
    """The group is offered beside the type, never searched in its place."""
    entry, entries = query.resolve_typed('DCIS')
    assert entry['value'] == 'DCIS'
    assert 'PRECURSOR' in [e['value'] for e in entries]


def test_unknown_text_offers_nothing():
    assert query.suggest_cancer_types('xyzzy') == []
    assert query.resolve_typed('xyzzy') == (None, [])


def test_the_root_is_never_offered():
    assert 'TISSUE' not in _values('tissue')


# Counts as picker_counts gives them, so the order below does not depend on
# whatever the database the tests run against happens to hold.
_SARCOMA_COUNTS = {'oncotree': {'OS': 120, 'BONE': 150, 'MCSL': 0, 'SARCNOS': 3}, 'grouping': {}}


def test_every_match_is_listed_none_dropped():
    """Typing "sarcoma" matches 86 OncoTree types; the picker lists all of them."""
    entries = query.suggest_cancer_types('sarcoma', counts=_SARCOMA_COUNTS)
    values = [e['value'] for e in entries]
    assert len(values) > 50
    assert {'OS', 'MCSL', 'ES', 'LMS'} <= set(values)


def test_matches_are_ordered_by_samples_not_by_where_the_word_falls():
    entries = query.suggest_cancer_types('sarcoma', counts=_SARCOMA_COUNTS)
    values = [e['value'] for e in entries]
    # The group the word names exactly comes first, then the rest by samples.
    assert values[:4] == ['SARCOMA', 'BONE', 'OS', 'SARCNOS']
    assert values.index('OS') < values.index('MCSL')
    assert entries[2]['count'] == 120
    assert all(e['count'] == 0 for e in entries[4:])


def test_what_the_text_names_exactly_comes_first_whatever_the_counts():
    counts = {'oncotree': {'LUNG': 1, 'LUAD': 500}, 'grouping': {}}
    assert _values_with('lung', counts)[0] == 'LUNG'


def _values_with(text, counts):
    return [e['value'] for e in query.suggest_cancer_types(text, counts=counts)]


def test_without_counts_the_picker_still_answers_and_says_none():
    entries = query.suggest_cancer_types('sarcoma', counts={'oncotree': {}, 'grouping': {}})
    assert entries and all(e['count'] is None for e in entries)


def test_a_long_list_of_types_is_said_in_full_with_the_rest_folded():
    codes = [e['value'] for e in query.suggest_cancer_types('sarcoma', counts=_SARCOMA_COUNTS)
             if e['param'] == 'oncotree']
    lines = query.describe({'oncotree': codes})
    line = lines[0]
    assert line['label'] == 'Cancer type'
    assert f'or one of {len(codes) - query.TYPES_SAID} more' in line['text']
    assert len(line['more']) == len(codes) - query.TYPES_SAID
    assert query.describe({'oncotree': ['LUNG']})[0]['text'] == 'Lung (LUNG)'


def test_table_cells_name_the_standardized_values():
    assert query.table_cells({'specimen_kind': 'cell_line', 'cancer_type': 'LUAD', 'tissue': 'LUNG'}) == (
        query.value_label('cell_line'), 'Lung Adenocarcinoma (LUAD)', 'Lung')
    assert query.table_cells(None) == (None, None, None)
    assert query.table_cells({'specimen_kind': None, 'cancer_type': None, 'tissue': None}) == (None, None, None)


def test_row_values_are_none_without_harmonized_values():
    assert query.row_values(None) is None
    assert query.row_values({'cancer_type': 'NOTACODE', 'tissue': None, 'min_confidence_rank': 4,
                             'age_years': float('nan')}) == {
        **{key: None for key in query.row_values({'x': 1})},
        'cancer_type': 'NOTACODE', 'groupings': [], 'confidence': 'human'}


def test_the_suggest_route_answers_from_memory(request_factory):
    import json
    from django.urls import resolve
    from caper.views import cancer_type_suggest

    assert resolve('/api/cancer-type-suggest/').func is cancer_type_suggest
    resp = cancer_type_suggest(request_factory.get('/api/cancer-type-suggest/', {'q': 'lung'}))
    assert resp.status_code == 200
    assert json.loads(resp.content)['suggestions'][0]['value'] == 'LUNG'


# ── The form ────────────────────────────────────────────────────────────────

def _offered(form):
    """Every name the form sends, with the values it offers, as the page writes them."""
    offered = {f['name']: [o['value'] for o in f['options']]
               for f in (form['specimen_kind'], form['disease_state'], form['sex'],
                         form['read_type'], form['analyte'], form['confidence'],
                         *(form[marker] for marker in MARKERS))}
    offered['oncotree'] = [t['value'] for t in form['tissues']]
    offered['grouping'] = [form['precursor']['value']]
    offered['specimen_site'] = [r['value'] for r in form['sites']]
    offered['species'] = [o['value'] for o in form['species'] if o['value']]
    return offered


def test_the_form_offers_exactly_the_values_the_filters_accept():
    form = query.advanced_form({})
    offered = _offered(form)
    assert offered['specimen_kind'] == list(SPECIMEN_KINDS)
    assert offered['disease_state'] == list(DISEASE_STATES) + ['not_stated']
    assert offered['sex'] == list(SEXES) + ['not_stated']
    assert offered['species'] == [str(v) for v in SPECIES]
    assert offered['confidence'] == list(query.CONFIDENCE_LEVELS)
    # The glioma markers take no not_stated: outside the gliomas they do not apply.
    assert all(offered[marker] == list(values) for marker, values in MARKERS.items())
    assert offered['specimen_site'][-1] == 'not_stated'
    assert set(offered['specimen_site'][:-1]) == set(query.specimen_sites())
    for name, values in offered.items():
        for value in values:
            query.parse(lambda param, n=name, v=value: [str(v)] if param == n else [])


def test_every_tissue_is_offered_with_its_samples():
    """All of them, in two columns: a tissue with no samples yet is still a choice."""
    form = query.advanced_form({}, counts={'oncotree': {'LUNG': 7}, 'grouping': {}, 'specimen_site': {},
                                           'types': 3, 'types_by_tissue': {'LUNG': 3}})
    tissues = form['tissues']
    assert len(tissues) == len([n for n in query.specimen_sites() if n.isupper()])
    # Each says how many cancer types lie under it, so a tissue is not mistaken for a type.
    assert tissues[0] == {'value': 'LUNG', 'name': 'Lung', 'count': 7, 'types': 3, 'checked': False}
    assert form['types'] == 3
    # Counts cached before types were kept per tissue still give a form.
    assert query.advanced_form({}, counts={'oncotree': {'LUNG': 7}})['tissues'][0]['types'] == 0
    assert all(t['count'] == 0 for t in tissues[1:])


def test_sex_is_ticked_in_any_combination():
    parsed = query.parse(lambda name: {'sex': ['female', 'not_stated']}.get(name, []))
    sex = query.advanced_form(parsed)['sex']
    assert [o['value'] for o in sex['options'] if o['checked']] == ['female', 'not_stated']
    assert {'label': 'Sex', 'text': 'Female or Not stated'} in [
        {k: line[k] for k in ('label', 'text')} for line in query.describe(parsed)]
    # Sex, tumour sampled and specimen site take not_stated; the specimen kind does not.
    query.parse(lambda name: {'disease_state': ['not_stated'], 'specimen_site': ['not_stated']}.get(name, []))
    with pytest.raises(query.HarmonizedFilterError):
        query.parse(lambda name: {'specimen_kind': ['not_stated']}.get(name, []))


def test_the_page_offers_only_the_assays_ampliconsuite_analyses():
    form = query.advanced_form({})
    assert [o['value'] for o in form['read_type']['options']] == ['short_read', 'long_read']
    assert [o['value'] for o in form['analyte']['options']] == ['genomic_dna', 'cell_free_dna']


def test_a_filter_the_page_has_no_control_for_stays_on_the_page():
    """A link may carry any filter the API takes; the page keeps it as a chip, never drops it."""
    parsed = query.parse(lambda name: {'assay_analyte': ['cell_free_dna'], 'assay_strategy': ['wes'],
                                       'pediatric': ['false'], 'min_confidence': ['medium']}.get(name, []))
    form = query.advanced_form(parsed)
    assert [o['value'] for o in form['analyte']['options'] if o['checked']] == ['cell_free_dna']
    extra = {x['name']: x['value'] for x in form['extra']}
    assert extra == {'assay_strategy': 'wes', 'pediatric': 'false', 'min_confidence': 'medium'}
    for x in form['extra']:
        query.parse(lambda param, x=x: [x['value']] if param == x['name'] else [])
    assert form['active']


def test_the_form_shows_the_filters_a_search_was_made_with():
    parsed = query.parse(lambda name: {'oncotree': ['luad', 'LUNG'], 'sex': ['female'], 'age_min': ['40'],
                                       'specimen_site': ['liver', 'not_stated'], 'confidence': ['high'],
                                       'species': ['10090'], 'has_os': ['true']}.get(name, []))
    form = query.advanced_form(parsed)
    assert [o['value'] for o in form['sex']['options'] if o['checked']] == ['female']
    assert form['age_min'] == '40'
    assert form['has_os'] is True
    assert [o['value'] for o in form['species'] if o['checked']] == ['10090']
    assert [o['value'] for o in form['confidence']['options'] if o['checked']] == ['high']
    assert form['chips'] == [{'param': 'oncotree', 'value': 'LUAD', 'text': 'Lung Adenocarcinoma (LUAD)'},
                             {'param': 'oncotree', 'value': 'LUNG', 'text': 'Lung (LUNG)'}]
    assert [t['value'] for t in form['tissues'] if t['checked']] == ['LUNG']
    assert [c['value'] for c in form['site_chips']] == ['LIVER', 'not_stated']
    assert form['extra'] == []
    assert form['active']


# ── The page searches what the API searches ─────────────────────────────────

@pytest.fixture
def search_page(monkeypatch, harmonized):  # noqa: F811
    """POST /search_results/ on the index path; returns the context the page was rendered with."""
    from django.conf import settings
    from django.contrib.auth.models import AnonymousUser
    from django.test import RequestFactory
    from caper import views

    monkeypatch.setattr(settings, 'USE_FEATURE_INDEX_SEARCH', True, raising=False)
    monkeypatch.setattr('caper.feature_index.index_is_usable', lambda: True)
    rendered = {}

    def render(request, template, context):
        rendered.clear()
        rendered.update(context)
        return HttpResponse('')

    monkeypatch.setattr(views, 'render', render)

    def search(data):
        request = RequestFactory().post('/search_results/', {
            'project_name': '"pytest harmonized api"', **data})
        request.user = AnonymousUser()
        assert views.search_results(request).status_code == 200
        return rendered

    return search


def _sample_names(context):
    return sorted({row['Sample_name'] for row in context['public_sample_data']})


@pytest.mark.integration
@pytest.mark.parametrize('form, qs', [
    ({'oncotree': 'LUNG'}, 'oncotree=LUNG'),
    ({'grouping': 'GBM'}, 'grouping=GBM'),
    ({'sex': 'female'}, 'sex=female'),
    ({'sex': 'female', 'oncotree': 'LUNG'}, 'sex=female&oncotree=LUNG'),
    ({'age_min': '40', 'age_max': '60'}, 'age_min=40&age_max=60'),
    ({'pediatric': 'true'}, 'pediatric=true'),
    ({'species': '9606', 'assay_read_type': 'short_read'}, 'species=9606&assay_read_type=short_read'),
    ({'oncotree': ['LUAD', 'PAAD']}, 'oncotree=LUAD&oncotree=PAAD'),
    ({'specimen_site': ['LIVER', 'not_stated']}, 'specimen_site=LIVER&specimen_site=not_stated'),
    ({'disease_state': 'not_stated'}, 'disease_state=not_stated'),
    ({'confidence': ['high', 'medium']}, 'confidence=high&confidence=medium'),
    # The fixture's features are on GRCh38, which both fold to hg38.
    ({'reference_build': 'GRCh38'}, 'reference_build=hg38'),
    ({'reference_build': 'hg38', 'oncotree': 'LUNG'}, 'reference_build=hg38&oncotree=LUNG'),
    ({'reference_build': 'hg19'}, 'reference_build=hg19'),
    # Several builds are an OR: hg19 and hg38 together, mm10 left out.
    ({'reference_build': ['hg19', 'GRCh38']}, 'reference_build=hg19&reference_build=hg38'),
])
def test_the_page_returns_what_the_api_returns(search_page, harmonized, form, qs):  # noqa: F811
    context = search_page(form)
    assert not context['harmonized_note']['blocking']
    assert _sample_names(context) == _names(harmonized['public'], qs)
    assert context['harmonized_note']['filters']
    # And the call the page's API button shows returns those samples too.
    assert _api_call_names(context) == _sample_names(context)


def _api_call_names(context):
    """The samples the page's own "this search as an API call" URL returns."""
    from urllib.parse import urlsplit
    call = context['api_call']
    assert call['notes'] == []
    resp = _samples('?' + urlsplit(call['samples']).query)
    assert resp.status_code == 200, resp.data
    return sorted(r['sample_name'] for r in resp.data['results'])


@pytest.mark.integration
def test_typed_cancer_type_text_goes_into_the_api_call_as_what_it_named(search_page, harmonized):  # noqa: F811
    context = search_page({'cancer_type_text': 'lung adenocarcinoma'})
    assert ('oncotree', 'LUAD') in context['api_call']['params']
    assert _api_call_names(context) == _sample_names(context) == ['pytest_ha_luad']


@pytest.mark.integration
def test_the_table_shows_standardized_values(search_page):
    context = search_page({'oncotree': 'LUAD'})
    row = next(r for r in context['public_sample_data'] if r['Sample_name'] == 'pytest_ha_luad')
    assert row['Cancer_type_std'] == 'Lung Adenocarcinoma (LUAD)'
    assert row['Tissue_std'] == 'Lung'


@pytest.mark.integration
def test_typed_text_is_searched_when_it_names_one_type(search_page):
    context = search_page({'cancer_type_text': 'lung adenocarcinoma'})
    assert context['harmonized_note']['typed']['entry']['value'] == 'LUAD'
    assert _sample_names(context) == ['pytest_ha_luad']
    assert context['user_query']['harmonized'] == {'oncotree': ['LUAD']}


@pytest.mark.integration
def test_ambiguous_text_runs_no_search_and_lists_the_choices(search_page):
    context = search_page({'cancer_type_text': 'adenocarcinoma'})
    assert context['harmonized_note']['blocking']
    assert context['harmonized_note']['candidates']
    assert context['public_sample_data'] == []


@pytest.mark.integration
def test_a_refused_value_is_reported_not_ignored(search_page):
    context = search_page({'oncotree': 'NOTACODE'})
    assert 'oncotree' in context['harmonized_note']['error']
    assert context['public_sample_data'] == []


@pytest.mark.integration
def test_the_reference_genome_is_searched_said_and_shown(search_page):
    context = search_page({'reference_build': 'GRCh38'})
    assert len(_sample_names(context)) == 5
    assert context['user_query']['harmonized'] == {'reference_build': ['hg38']}
    assert {'label': 'Reference genome', 'text': 'hg38'} in context['harmonized_note']['filters']
    assert ('reference_build', 'hg38') in context['api_call']['params']
    assert {row[9] for row in context['public_table']['rows']} == {'hg38'}


@pytest.mark.integration
def test_an_unknown_reference_genome_is_reported_not_ignored(search_page):
    context = search_page({'reference_build': 'hg17'})
    assert context['harmonized_note']['blocking']
    assert 'hg17' in context['harmonized_note']['error']
    assert context['public_sample_data'] == []


def test_the_form_offers_the_reference_genome_a_search_was_made_with():
    form = query.advanced_form({'reference_build': ['hs1']}, counts={})
    assert [o['value'] for o in form['reference']['options'] if o['checked']] == ['hs1']
    assert query.clauses({'reference_build': ['hg38']}) == [{'reference_build': 'hg38'}]


def test_several_reference_genomes_are_an_or():
    # Checkboxes, not a one-of: hg19 and hg38 ticked, mm10 left out.
    form = query.advanced_form({'reference_build': ['hg19', 'hg38']}, counts={})
    assert {o['value'] for o in form['reference']['options'] if o['checked']} == {'hg19', 'hg38'}
    assert all(o['value'] for o in form['reference']['options'])  # no "Any": none ticked is any
    assert query.clauses({'reference_build': ['hg19', 'hg38']}) == \
        [{'reference_build': {'$in': ['hg19', 'hg38']}}]
    lines = query.describe({'reference_build': ['hg19', 'hg38']})
    assert {'label': 'Reference genome', 'text': 'hg19 or hg38'} in lines


@pytest.mark.integration
def test_without_filters_the_page_is_unchanged(search_page):
    context = search_page({})
    assert len(_sample_names(context)) == 5
    assert context['harmonized_note']['filters'] == []
    assert not context['harmonized_note']['blocking']


@pytest.mark.integration
def test_new_filters_are_said_in_words():
    parsed = query.parse(lambda name: {'specimen_site': ['LIVER', 'lymph_node', 'not_stated'],
                                       'confidence': ['high', 'medium'], 'idh_status': ['wildtype'],
                                       'h3_status': ['WILDTYPE', 'k27_altered']}.get(name, []))
    lines = {line['label']: line['text'] for line in query.describe(parsed)}
    assert lines['Specimen site'] == 'Liver or Lymph node or Not stated'
    assert lines['Confidence'] == 'High or Medium'
    # Two markers share a value; each is said as pathology says it.
    assert lines['IDH status'] == 'IDH-wildtype'
    assert lines['H3 status'] == 'H3-wildtype or H3 K27-altered'


# ── Projects by id ──────────────────────────────────────────────────────────

@pytest.mark.integration
@pytest.mark.parametrize('indexed', [True, False])
def test_projects_are_searched_by_id(search_page, harmonized, monkeypatch, indexed):  # noqa: F811
    """Several projects at once, by id: a name may hold the characters the name search treats as operators."""
    from django.conf import settings
    monkeypatch.setattr(settings, 'USE_FEATURE_INDEX_SEARCH', indexed, raising=False)
    public, private = harmonized['public'], harmonized['private']
    everything = _names(public, '')
    context = search_page({'project_name': '', 'project_id': [str(public['_id'])]})
    assert _sample_names(context) == everything
    assert context['user_query']['project_ids'] == [str(public['_id'])]
    # Someone who may not see the private project finds nothing in it by its id.
    context = search_page({'project_name': '', 'project_id': [str(private['_id'])]})
    assert context['public_sample_data'] == [] and context['private_sample_data'] == []
    context = search_page({'project_name': '', 'project_id': [str(private['_id']), str(public['_id'])]})
    assert _sample_names(context) == everything
    assert context['private_sample_data'] == []


@pytest.mark.integration
def test_an_old_version_id_searches_the_current_version(search_page, harmonized):  # noqa: F811
    """A search link made before a project was updated keeps finding the project."""
    from bson.objectid import ObjectId
    from caper.utils import collection_handle_primary

    public = harmonized['public']
    old = {'_id': ObjectId(), 'project_name': public['project_name'], 'private': 'public', 'delete': False,
           'current': False, 'is_latest': False, 'version_ordinal': 1,
           'version_chain_id': public['version_chain_id'], 'runs': {}}
    collection_handle_primary.insert_one(old)
    try:
        context = search_page({'project_name': '', 'project_id': [str(old['_id'])]})
        assert context['user_query']['project_ids'] == [str(public['_id'])]
        assert _sample_names(context) == _names(public, '')
    finally:
        collection_handle_primary.delete_one({'_id': old['_id']})


@pytest.mark.integration
@pytest.mark.parametrize('value', ['not-an-id', str(__import__('bson').ObjectId())])
def test_a_project_id_that_names_no_project_is_reported(search_page, value):
    context = search_page({'project_name': '', 'project_id': [value]})
    assert 'project' in context['harmonized_note']['error']
    assert context['public_sample_data'] == []


# ── No silent fallback ──────────────────────────────────────────────────────

@pytest.mark.parametrize('enabled, usable', [(False, True), (True, False)])
def test_a_harmonized_search_the_index_cannot_serve_is_refused(monkeypatch, enabled, usable):
    """The scan path has no harmonized values: it would return every sample, unfiltered."""
    from django.conf import settings
    from django.contrib.auth.models import AnonymousUser
    from caper.search import perform_search

    monkeypatch.setattr(settings, 'USE_FEATURE_INDEX_SEARCH', enabled, raising=False)
    monkeypatch.setattr('caper.feature_index.index_is_usable', lambda: usable)
    with pytest.raises(query.HarmonizedSearchUnavailable):
        perform_search(harmonized={'oncotree': ['LUNG']}, user=AnonymousUser())


def test_free_text_metadata_with_a_harmonized_filter_is_refused(monkeypatch):
    """The index declines free-text metadata, and the scan has no harmonized values."""
    from django.conf import settings
    from django.contrib.auth.models import AnonymousUser
    from caper.search import perform_search

    monkeypatch.setattr(settings, 'USE_FEATURE_INDEX_SEARCH', True, raising=False)
    monkeypatch.setattr('caper.feature_index.index_is_usable', lambda: True)
    with pytest.raises(query.HarmonizedSearchUnavailable):
        perform_search(harmonized={'sex': ['male']}, extra_metadata='anything', user=AnonymousUser())


@pytest.mark.integration
def test_an_unavailable_index_is_said_on_the_page(search_page, monkeypatch):
    monkeypatch.setattr('caper.feature_index.index_is_usable', lambda: False)
    context = search_page({'sex': 'female'})
    assert context['harmonized_note']['error'] == query.HarmonizedSearchUnavailable.message
    assert context['public_sample_data'] == []


@pytest.mark.integration
def test_the_results_page_renders_the_filters_and_the_picker(monkeypatch, harmonized):  # noqa: F811
    """Rendered for real: the form, once, and the note in words."""
    from django.conf import settings
    from django.contrib.auth.models import AnonymousUser
    from django.contrib.messages.storage.fallback import FallbackStorage
    from django.contrib.sessions.backends.signed_cookies import SessionStore
    from django.test import RequestFactory
    from caper.views import search_results

    monkeypatch.setattr(settings, 'USE_FEATURE_INDEX_SEARCH', True, raising=False)
    monkeypatch.setattr('caper.feature_index.index_is_usable', lambda: True)
    request = RequestFactory().post('/search_results/', {
        'project_name': '"pytest harmonized api"', 'cancer_type_text': 'lung', 'sex': 'male'})
    request.user = AnonymousUser()
    request.session = SessionStore()
    request._messages = FallbackStorage(request)
    html = search_results(request).content.decode()
    assert 'Standardized metadata:' in html
    assert '<b>lung</b> &rarr; <b>Lung (LUNG)</b>' in html
    assert html.count('class="cancer-chip-input" name="cancer_type_text"') == 1
    assert html.count('<input type="hidden" name="oncotree" value="LUNG">') == 1
    assert '<input type="checkbox" data-tissue="LUNG" data-name="Lung" checked>' in html
    assert 'name="sex" value="male" data-label="Male" checked>' in html
    assert 'name="idh_status" value="mutant" data-label="IDH-mutant">' in html
    # The project name searched with stays, as its one "name contains" chip.
    assert '<input type="hidden" name="project_name" value="&quot;pytest harmonized api&quot;">' in html
    assert 'pytest_ha_lusc' in html and 'pytest_ha_luad' not in html
    assert 'name="metadata_cancer_tissue"' not in html   # the free-text boxes are gone
    assert 'Lung Squamous Cell Carcinoma (LUSC)' in html
    assert '<meta name="robots" content="noindex">' in html
    # The search as an API call: in the head for agents, and in the API panel.
    assert 'rel="alternate" type="application/json" href="http://testserver/api/v1/features/' in html \
        or 'rel="alternate" type="application/json" href="/api/v1/features/' in html
    assert 'oncotree=LUNG' in html and 'sex=male' in html


def _get(path, params=None):
    from django.contrib.auth.models import AnonymousUser
    from django.contrib.messages.storage.fallback import FallbackStorage
    from django.contrib.sessions.backends.signed_cookies import SessionStore
    from django.test import RequestFactory
    from caper.views import search_results
    request = RequestFactory().get(path, params or {})
    request.user = AnonymousUser()
    request.session = SessionStore()
    request._messages = FallbackStorage(request)
    return search_results(request)


@pytest.mark.integration
def test_the_search_page_with_nothing_asked_is_the_empty_form():
    """GET /search_results/ is the Advanced search, waiting: no search runs, nothing is listed."""
    response = _get('/search_results/')
    assert response.status_code == 200
    html = response.content.decode()
    assert 'id="searchForm" class="adv-search"' in html
    assert 'class="adv-empty"' in html
    assert 'class="results-container"' not in html
    # The API button is on the page before any search, pointing at the guides.
    assert 'id="api-call"' in html
    assert 'llms.txt" id="api-call-llms">' in html and 'to orient your AI agent' in html
    assert 'data-copy="api-call-llms">Copy</button>' in html
    assert '<a href="/api/v1/openapi.json">AmpliconRepository OpenAPI spec</a>' in html
    assert '<link rel="help" href="/llms.txt"' in html
    assert 'rel="alternate" type="application/json"' not in html


@pytest.mark.integration
def test_a_search_link_searches_as_the_form_does(monkeypatch, harmonized):  # noqa: F811
    """The same names by GET: a search is a link, and the page says what it searched."""
    from django.conf import settings
    monkeypatch.setattr(settings, 'USE_FEATURE_INDEX_SEARCH', True, raising=False)
    monkeypatch.setattr('caper.feature_index.index_is_usable', lambda: True)
    html = _get('/search_results/', {'project_name': '"pytest harmonized api"', 'oncotree': 'LUNG',
                                     'sex': 'male'}).content.decode()
    assert 'class="results-container"' in html
    assert 'Standardized metadata:' in html
    assert 'pytest_ha_lusc' in html and 'pytest_ha_luad' not in html
    # A link naming a filter the server does not take says so, and lists nothing.
    html = _get('/search_results/', {'oncotree': 'NOT_A_CODE'}).content.decode()
    assert 'NOT_A_CODE' in html
    assert 'pytest_ha_lusc' not in html


def test_a_link_with_no_search_names_is_not_a_search():
    """Only the search's own names make a GET a search: ?utm_source=... is the empty form."""
    from caper.views import SEARCH_PARAMS, _search_data
    from django.test import RequestFactory
    assert _search_data(RequestFactory().get('/search_results/', {'utm_source': 'paper'})) is None
    assert _search_data(RequestFactory().get('/search_results/', {'gene': 'MYC'}))['gene'] == 'MYC'
    assert {'gene', 'project_id', 'specimen_site', 'confidence', 'classquery'} <= SEARCH_PARAMS


def test_the_values_rows_carry_are_pinned_to_the_schema_version():
    """
    A field added to what rows carry changes nothing on a deployment until its
    index is rebuilt, and only SCHEMA_VERSION makes --check say so. specimen_site
    was added without the bump once: the check called old rows current, and a
    site filter would have matched none of them. Change this list and the
    version together.
    """
    from caper import feature_index
    from caper.harmonize.indexing import flat_values
    resolver = query._resolver()
    keys = sorted(flat_values(resolver.resolve({}, {}), resolver.rules))
    assert (feature_index.SCHEMA_VERSION, keys) == (10, [
        'absent', 'age_years', 'assay_analyte', 'assay_read_type', 'assay_resolution', 'assay_strategy',
        'cancer_type', 'cancer_type_path', 'codel_1p19q', 'disease_state', 'groupings', 'h3_status',
        'has_os', 'idh_status', 'min_confidence_rank',
        'pediatric', 'sex', 'species', 'specimen_kind', 'specimen_site', 'tissue'])


# ── The home page's search row and Cancer types figure ─────────────────────

def test_the_home_row_offers_the_advanced_pages_values_and_only_tissues_with_samples():
    counts = {'oncotree': {'LUNG': 30, 'BREAST': 60, 'LUAD': 25}, 'grouping': {'PRECURSOR': 4},
              'specimen_site': {}, 'samples': 100, 'typed': 90, 'types': 7}
    home = query.home_search(counts)
    form = query.advanced_form({}, counts)
    assert [(t['value'], t['n'], t['pct']) for t in home['tissues']] == [('BREAST', '60', 100.0), ('LUNG', '30', 50.0)]
    assert home['precursor']['value'] == 'PRECURSOR' and home['precursor']['n'] == '4'
    for name in ('specimen_kind', 'disease_state', 'read_type'):
        assert home[name] == form[name]
    assert (home['types'], home['samples_n'], home['typed_n']) == (7, '100', '90')
    assert [b['h'] for b in home['spark']] == [28.0, 14.0]
    assert home['spark_width'] == 7


def test_the_advanced_page_offers_every_group_that_crosses_tissues():
    counts = {'oncotree': {}, 'grouping': {'SARCOMA': 40, 'PRECURSOR': 4}, 'specimen_site': {}}
    groups = query.advanced_form({}, counts)['groups']
    assert [g['value'] for g in groups][:2] == ['SARCOMA', 'PRECURSOR']
    assert {'GBM', 'MESOTHELIOMA'} <= {g['value'] for g in groups}
    assert all(g['hint'] for g in groups)


def test_a_tissues_types_are_listed_parents_first_with_their_samples():
    counts = {'oncotree': {'BONE': 10, 'OS': 6, 'OSOS': 2, 'CHS': 4, 'LUNG': 3}}
    tree = query.cancer_type_tree(counts)['tissues']
    assert [(r['code'], r['depth'], r['n'], r['up']) for r in tree['BONE']] == [
        ('OS', 1, 6, []), ('OSOS', 2, 2, ['OS']), ('CHS', 1, 4, [])]
    assert tree['LUNG'] == []           # samples typed only to the tissue
    assert 'BREAST' not in tree         # no public samples


def test_the_home_row_without_counts_offers_no_tissues_and_no_figure():
    home = query.home_search({'oncotree': {}, 'grouping': {}, 'specimen_site': {}})
    assert home['tissues'] == [] and home['precursor'] is None and home['types'] == 0
    assert home['spark'] == [] and home['spark_width'] == 0


def test_the_home_page_keeps_its_search_box_when_the_filters_fail(monkeypatch):
    from django.test import Client

    def broken():
        raise RuntimeError('index unreadable')

    monkeypatch.setattr(query, 'home_search', broken)
    response = Client(HTTP_HOST='localhost').get('/')
    assert response.status_code == 200
    html = response.content.decode()
    assert 'id="home-query"' in html and 'id="home-advanced"' in html
    assert 'id="home-filters"' not in html
    assert 'class="home-fig home-fig-ct"' not in html and 'id="home-ct-overlay"' not in html


@pytest.mark.integration
def test_the_counts_say_how_many_public_samples_have_a_cancer_type(request):
    """The figure's numbers: each public sample once, a private one never."""
    query.forget_picker_counts()
    before = query.picker_counts()
    request.getfixturevalue('harmonized')
    query.forget_picker_counts()
    after = query.picker_counts()
    assert after['samples'] - before['samples'] == 5
    assert after['typed'] - before['typed'] == 5
    assert after['types'] >= before['types'] and after['types'] > 0
