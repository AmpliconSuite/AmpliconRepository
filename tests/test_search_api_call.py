"""The Advanced search page's "this search as an API call" (caper/search_api_call.py)."""
from bson import ObjectId
from django.test import RequestFactory

from caper import search_api_call as sac

AMP5 = ['ecDNA', 'FAN', 'BFB', 'complex non-cyclic', 'linear amplification']


def _genes(terms, match='any', scope='amplicon'):
    return {'terms': terms, 'match': match, 'scope': scope}


def _build(**kw):
    args = dict(gene_request=_genes([]), classifications=[], project_ids=[], project_name='',
                name_matched_ids=None, sample_name='', legacy_fields=[], harmonized_params=[],
                result_sample_names=set())
    args.update(kw)
    return sac.build(**args)


def test_gene_match_and_scope_become_gene_any_gene_all_and_same_amp():
    assert _build(gene_request=_genes(['MYC', 'EGFR']))['params'] == [('gene_any', 'MYC,EGFR')]
    assert _build(gene_request=_genes(['MYC', 'EGFR'], 'all', 'sample'))['params'] == [
        ('gene_all', 'MYC,EGFR')]
    assert _build(gene_request=_genes(['MYC', 'PVT1'], 'all', 'amplicon'))['params'] == [
        ('gene_all', 'MYC,PVT1'), ('same_amp', 'true')]
    # One gene asked for "all" is just that gene.
    assert _build(gene_request=_genes(['MYC'], 'all'))['params'] == [('gene_any', 'MYC')]


def test_amplification_boxes():
    # Every box, or none: no filter, and the API returns no-amp samples too, as the page does.
    assert sac.classification_params(True, AMP5, True) == []
    assert sac.classification_params(False, AMP5, False) == [
        'ecDNA', 'FAN', 'BFB', 'Complex-non-cyclic', 'Linear']
    assert sac.classification_params(False, ['ecDNA'], True) == ['ecDNA', 'None']
    assert sac.classification_params(False, [], True) == ['None']


def test_every_classification_written_is_one_the_api_accepts():
    from caper.api_features import parse_classifications
    values = sac.classification_params(False, AMP5, True)
    assert parse_classifications(values) == values


def test_typed_project_text_becomes_the_ids_it_matched():
    a, b, c = ObjectId(), ObjectId(), ObjectId()
    call = _build(project_name='TCGA', name_matched_ids=[a, b])
    assert call['params'] == [('project_id', f'{a},{b}')]
    # With chosen projects too, the page searches the projects that are both.
    call = _build(project_ids=[a, c], project_name='TCGA', name_matched_ids=[a, b])
    assert call['params'] == [('project_id', str(a))]


def test_a_name_matching_nothing_is_no_call_never_an_unscoped_one():
    call = _build(project_name='nothing', name_matched_ids=[])
    assert call['params'] is None
    assert 'search every project' in call['notes'][0]
    call = _build(project_ids=[ObjectId()], project_name='TCGA', name_matched_ids=[ObjectId()])
    assert call['params'] is None
    assert 'None of the chosen projects' in call['notes'][0]


def test_sample_text_is_sample_name_contains_and_says_what_it_misses():
    call = _build(sample_name='h2170', result_sample_names={'NCIH2170', 'H-2170'})
    assert call['params'] == [('sample_name_contains', 'h2170')]
    assert 'H-2170' in call['notes'][0] and 'NCIH2170' not in call['notes'][0]
    assert _build(sample_name='H2170', result_sample_names={'NCIH2170'})['notes'] == []


def test_what_the_api_cannot_say_is_said_not_dropped_silently():
    call = _build(sample_name='GBM*', legacy_fields=['sample type'])
    assert call['params'] == []
    assert len(call['notes']) == 2
    assert _build(gene_request=_genes(['MYC*']))['notes']


def test_harmonized_filters_pass_through_under_their_own_names():
    call = _build(harmonized_params=[('oncotree', ['LUAD', 'PAAD']), ('sex', ['female'])])
    assert call['params'] == [('oncotree', 'LUAD'), ('oncotree', 'PAAD'), ('sex', 'female')]


def test_urls_are_absolute_and_keep_commas_readable():
    params = [('gene_any', 'MYC,EGFR'), ('classification', 'Complex-non-cyclic')]
    urls = sac.urls(RequestFactory(SERVER_NAME='localhost').get('/search_results/'), params)
    assert urls['features'] == ('http://localhost/api/v1/features/'
                                '?gene_any=MYC,EGFR&classification=Complex-non-cyclic')
    assert urls['samples'].startswith('http://localhost/api/v1/features/samples/?gene_any=MYC,EGFR')
    # A host the site does not answer to still gets the page, with relative URLs.
    urls = sac.urls(RequestFactory(SERVER_NAME='not-our-host.example').get('/search_results/'), params)
    assert urls['features'].startswith('/api/v1/features/?gene_any=MYC,EGFR')
