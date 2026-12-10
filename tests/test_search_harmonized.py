"""Harmonized filters on the search page: the API's filters, a cancer-type picker, and no silent fallback.

The page posts the API's parameter names and parses them with the same code, so
the same filter must return the same samples from both. Harmonized values exist
only on feature-index rows; a search that asks for one when the index cannot
serve it is refused, never answered without the filter.
"""
import re

import pytest
from django.http import HttpResponse

from caper.harmonize import query
from caper.harmonize.vocab import ASSAY_PARTS, DISEASE_STATES, SEXES, SPECIES, SPECIMEN_KINDS

from test_api_harmonized import _names, harmonized  # noqa: F401  (fixture)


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
    """"Sarcoma" names dozens of types and no one of them: the visitor picks."""
    entry, candidates = query.resolve_typed('sarcoma')
    assert entry is None
    assert {'OS', 'LMS', 'SARCNOS'} <= {c['value'] for c in candidates}


def test_mesothelioma_searches_every_site_at_once():
    """The MESOTHELIOMA grouping holds the three sites and site-not-stated."""
    entry, _ = query.resolve_typed('mesothelioma')
    assert (entry['param'], entry['value']) == ('grouping', 'MESOTHELIOMA')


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
    assert values[:3] == ['BONE', 'OS', 'SARCNOS']
    assert values.index('OS') < values.index('MCSL')
    assert entries[1]['count'] == 120
    assert all(e['count'] == 0 for e in entries[3:])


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
    assert query.describe({'oncotree': ['LUNG']})[0]['text'] == 'Lung (LUNG), with every type under it'


def test_table_cells_name_the_standardized_values():
    assert query.table_cells({'specimen_kind': 'cell_line', 'cancer_type': 'LUAD', 'tissue': 'LUNG'}) == (
        query.value_label('cell_line'), 'Lung Adenocarcinoma (LUAD)', 'Lung')
    assert query.table_cells(None) == (None, None, None)
    assert query.table_cells({'specimen_kind': None, 'cancer_type': None, 'tissue': None}) == (None, None, None)


def test_the_suggest_route_answers_from_memory(request_factory):
    import json
    from django.urls import resolve
    from caper.views import cancer_type_suggest

    assert resolve('/api/cancer-type-suggest/').func is cancer_type_suggest
    resp = cancer_type_suggest(request_factory.get('/api/cancer-type-suggest/', {'q': 'lung'}))
    assert resp.status_code == 200
    assert json.loads(resp.content)['suggestions'][0]['value'] == 'LUNG'


# ── The form ────────────────────────────────────────────────────────────────

def test_the_form_offers_exactly_the_values_the_filters_accept():
    fields = query.form_fields({})
    offered = {f['name']: [o['value'] for o in f['options']] for f in fields['fields'] + fields['assay']}
    assert offered['specimen_kind'] == list(SPECIMEN_KINDS)
    assert offered['disease_state'] == list(DISEASE_STATES)
    assert [o['value'] for o in fields['sex']['options']] == list(SEXES) + ['not_stated']
    offered['sex'] = [o['value'] for o in fields['sex']['options']]
    assert offered['species'] == list(SPECIES)
    for part, values in query.PAGE_ASSAY.items():
        assert offered[part] == [v for v in ASSAY_PARTS[part] if v in values]
    assert set(offered) & set(ASSAY_PARTS) == set(query.PAGE_ASSAY)
    for name, values in offered.items():
        for value in values:
            query.parse(lambda param, n=name, v=value: [str(v)] if param == n else [])


def test_sex_is_ticked_in_any_combination():
    parsed = query.parse(lambda name: {'sex': ['female', 'not_stated']}.get(name, []))
    sex = query.form_fields(parsed)['sex']
    assert [o['value'] for o in sex['options'] if o['checked']] == ['female', 'not_stated']
    assert {'label': 'Sex', 'text': 'Female or Not stated'} in [
        {k: line[k] for k in ('label', 'text')} for line in query.describe(parsed)]
    # Sex, tumour sampled and specimen site take not_stated; the specimen kind does not.
    query.parse(lambda name: {'disease_state': ['not_stated'], 'specimen_site': ['not_stated']}.get(name, []))
    with pytest.raises(query.HarmonizedFilterError):
        query.parse(lambda name: {'specimen_kind': ['not_stated']}.get(name, []))


def test_the_page_offers_only_the_assays_ampliconsuite_analyses():
    offered = {f['name']: [o['value'] for o in f['options']] for f in query.form_fields({})['assay']}
    assert offered == {'assay_analyte': ['genomic_dna', 'cell_free_dna'],
                       'assay_read_type': ['short_read', 'long_read']}


def test_an_assay_a_search_was_made_with_stays_on_the_page():
    parsed = query.parse(lambda name: {'assay_analyte': ['cell_free_dna'], 'assay_strategy': ['wes']}.get(name, []))
    fields = {f['name']: f for f in query.form_fields(parsed)['assay']}
    assert [o['value'] for o in fields['assay_analyte']['options'] if o['selected']] == ['cell_free_dna']
    assert [o['value'] for o in fields['assay_strategy']['options']] == ['wes']
    assert [o['value'] for o in fields['assay_strategy']['options'] if o['selected']] == ['wes']


def test_the_form_shows_the_filters_a_search_was_made_with():
    parsed = query.parse(lambda name: {'oncotree': ['luad'], 'sex': ['female'], 'pediatric': ['false'],
                                       'age_min': ['40']}.get(name, []))
    fields = query.form_fields(parsed)
    chosen = {f['name']: [o['value'] for o in f['options'] if o['selected']] for f in fields['fields']}
    assert [o['value'] for o in fields['sex']['options'] if o['checked']] == ['female']
    assert chosen['pediatric'] == ['false']
    assert fields['age_min'] == '40'
    assert fields['chips'] == [{'param': 'oncotree', 'value': 'LUAD', 'text': 'Lung Adenocarcinoma (LUAD)'}]
    assert fields['active']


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
])
def test_the_page_returns_what_the_api_returns(search_page, harmonized, form, qs):  # noqa: F811
    context = search_page(form)
    assert not context['harmonized_note']['blocking']
    assert _sample_names(context) == _names(harmonized['public'], qs)
    assert context['harmonized_note']['filters']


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
    context = search_page({'cancer_type_text': 'sarcoma'})
    assert context['harmonized_note']['blocking']
    assert context['harmonized_note']['candidates']
    assert context['public_sample_data'] == []


@pytest.mark.integration
def test_a_refused_value_is_reported_not_ignored(search_page):
    context = search_page({'oncotree': 'NOTACODE'})
    assert 'oncotree' in context['harmonized_note']['error']
    assert context['public_sample_data'] == []


@pytest.mark.integration
def test_without_filters_the_page_is_unchanged(search_page):
    context = search_page({})
    assert len(_sample_names(context)) == 5
    assert context['harmonized_note']['filters'] == []
    assert not context['harmonized_note']['blocking']


@pytest.mark.integration
def test_new_filters_are_said_in_words():
    parsed = query.parse(lambda name: {'specimen_site': ['LIVER', 'lymph_node', 'not_stated'],
                                       'confidence': ['high', 'medium']}.get(name, []))
    lines = {line['label']: line['text'] for line in query.describe(parsed)}
    assert lines['Specimen site'] == 'Liver or Lymph node or Not stated'
    assert lines['Confidence'] == 'High or Medium'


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
    """Rendered for real: the form (twice, with the header's copy) and the note in words."""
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
    assert html.count('class="cancer-chip-input" name="cancer_type_text"') == 2
    assert html.count('<input type="hidden" name="oncotree" value="LUNG">') == 2
    assert re.search(r'name="sex" value="male"\s+id="[^"]*h-sex-male" checked>', html)
    assert 'pytest_ha_lusc' in html and 'pytest_ha_luad' not in html
    assert 'name="metadata_cancer_tissue"' not in html   # the free-text boxes are gone
    assert 'Lung Squamous Cell Carcinoma (LUSC)' in html
