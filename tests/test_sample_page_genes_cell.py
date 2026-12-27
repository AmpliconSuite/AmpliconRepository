"""The sample page's Genes column (was Oncogenes).

Oncogenes are bold and first. A feature with up to five genes lists them all;
one with more lists its oncogenes and an "All N genes" list, as the search
results' Genes column folds at five.
"""
import re

from django.contrib.auth.models import AnonymousUser
from django.template.loader import render_to_string

from caper.templatetags.custom_filters import feature_genes


def _text(html):
    return ' '.join(re.sub(r'<[^>]+>', ' ', str(html)).split()).replace(' ,', ',')


def _name(gene, oncogene=False):
    return (f'<span class="gene-name{" is-onco" if oncogene else ""}" role="button" tabindex="0">'
            f'{f"<b>{gene}</b>" if oncogene else gene}</span>')


def test_a_few_genes_are_all_shown_oncogenes_first_and_bold():
    html = str(feature_genes({'Oncogenes': ['MYC'], 'All_genes': ['PVT1', 'MYC', 'CASC8']}))
    assert html == ', '.join([_name('MYC', True), _name('PVT1'), _name('CASC8')])


def test_many_genes_show_the_oncogenes_and_an_all_genes_list():
    genes = [f'G{i}' for i in range(22)] + ['GRM1', 'MYCL1']
    html = str(feature_genes({'Oncogenes': ['GRM1', 'MYCL1'], 'All_genes': genes}))
    shown, listed = html.split('<button', 1)
    assert _text(shown) == 'GRM1, MYCL1'
    assert '<b>GRM1</b>' in shown and 'G0' not in shown
    assert 'All 24 genes</button>' in listed and ' hidden>' in listed
    assert listed.count('<li>') == 24
    # Oncogenes first in the list too.
    assert re.findall(r'<li>(.*?)</li>', listed)[:3] == [_name('GRM1', True), _name('MYCL1', True), _name('G0')]


def test_many_genes_and_no_oncogene_show_only_the_list():
    html = str(feature_genes({'Oncogenes': [], 'All_genes': [f'G{i}' for i in range(9)]}))
    assert html.startswith('<button') and 'All 9 genes' in html


def test_an_oncogene_missing_from_all_genes_is_still_shown():
    assert str(feature_genes({'Oncogenes': ['EGFR'], 'All_genes': ['SEC61G']})) == _name('EGFR', True) + ', ' + _name('SEC61G')


def test_no_genes_is_an_empty_cell():
    assert str(feature_genes({'Oncogenes': [], 'All_genes': []})) == ''
    assert str(feature_genes({})) == ''


def test_names_are_escaped():
    assert '<x>' not in str(feature_genes({'Oncogenes': ['<x>'], 'All_genes': ['a&b']}))


def test_the_page_renders_the_column(request_factory):
    row = {'Feature_ID': 'S1_amplicon1_ecDNA_2', 'AA_amplicon_number': '1',
           'Classification': 'ecDNA', 'Location': ['6:146284764-146536750'],
           'Oncogenes': ['GRM1'], 'All_genes': ['GRM1'] + [f'G{i}' for i in range(8)],
           'Feature_BED_file': 'Not Provided', 'AA_PDF_file': 'Not Provided', 'AA_PNG_file': 'Not Provided'}
    req = request_factory.get('/')
    req.user = AnonymousUser()
    req.session = {}
    html = render_to_string('pages/sample.html', {
        'project': {'linkid': 'P', 'project_name': 'x'},
        'sample_name': 'S1', 'sample_data': [row], 'reference_genome': 'GRCh38'}, request=req)
    assert "data-gene-build=\"GRCh38\"" in html and 'const GenePopover' in html
    assert '<th>Oncogenes</th>' not in html
    assert re.search(r'<th[^>]*>\s*Genes\s*<span', html)
    assert f'<div>{_name("GRM1", True)}</div><button type="button" class="uf-more" aria-expanded="false">All 9 genes</button>' in html
