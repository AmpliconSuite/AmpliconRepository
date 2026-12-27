"""Gene names on the site resolve to NCBI Gene IDs through the committed gene map.

The map is data built by ``build_gene_map.py``; these tests pin what the site
relies on it for, and that the files are the ones the generator wrote.
"""

import csv
import gzip
import hashlib
import json
import os

import pytest

from bson.objectid import ObjectId

from caper import feature_index, gene_ids
from caper.feature_index import feature_rows_for_project, gene_catalog_documents, project_digest
from caper.gene_ids import GENE_MAP_DIR, gene_id_of, gene_ids_of, gene_record, is_ac_name


def test_one_gene_under_its_names_in_both_builds():
    """C17orf37 is what the 2010 hg19 annotation calls MIEN1 (NCBI Gene 84299)."""
    assert gene_id_of('GRCh37', 'C17orf37') == 84299
    assert gene_id_of('hg19', 'C17ORF37') == 84299
    assert gene_id_of('GRCh38', 'MIEN1') == 84299
    assert gene_id_of('GRCh38_viral', 'MIEN1') == 84299
    # Different transcripts in the two builds, one gene.
    assert gene_id_of('hg19', 'MYC') == gene_id_of('hg38', 'MYC') == 4609
    assert gene_record(84299)[0] == 'MIEN1'


def test_names_outside_a_universe_resolve_to_nothing():
    assert gene_id_of('hg38', 'C17orf37') is None      # not an hg38 AC name
    assert gene_id_of('hg38', 'NOT_A_GENE') is None
    assert gene_id_of('mm10', 'Myc') is None           # no mouse map yet
    assert gene_id_of('', 'MYC') is None
    assert not is_ac_name('hg38', 'C17orf37') and is_ac_name('hg19', 'C17orf37')


def test_gene_ids_of_deduplicates_in_order():
    assert gene_ids_of('hg19', ['MYC', 'C17orf37', 'myc', 'NOT_A_GENE']) == [4609, 84299]


def _feature(sample, build, genes):
    return {'Sample_name': sample, 'Feature_ID': f'{sample}_amplicon1', 'Classification': 'ecDNA',
            'All_genes': genes, 'Oncogenes': [], 'Reference_version': build}


def test_index_rows_carry_gene_ids_by_their_own_build():
    project = {'_id': ObjectId(), 'project_name': 'p', 'private': 'public', 'project_members': [],
               'runs': {'old': [_feature('old', 'GRCh37', ["'C17orf37'", "'ERBB2'"])],
                        'new': [_feature('new', 'GRCh38', ["'MIEN1'", "'ERBB2'"])],
                        'mouse': [_feature('mouse', 'mm10', ["'Myc'"])],
                        'clean': []}}
    rows = {row['run_key']: row for row in feature_rows_for_project(project)}
    assert rows['old']['gene_ids'] == rows['new']['gene_ids'] == [84299, 2064]
    assert rows['mouse']['gene_ids'] == []
    assert rows['clean']['gene_ids'] == []
    assert rows['old']['genes'] == ['C17ORF37', 'ERBB2']   # name search unchanged


def test_catalogue_records_the_gene_id_per_name():
    rows = [{'genes': ['C17ORF37'], 'oncogenes': [], 'reference_build': 'hg19'},
            {'genes': ['MIEN1'], 'oncogenes': [], 'reference_build': 'hg38'},
            {'genes': ['NOT_A_GENE'], 'oncogenes': [], 'reference_build': 'hg38'}]
    catalogue = gene_catalog_documents(rows)
    assert catalogue['C17ORF37']['gene_ids'] == catalogue['MIEN1']['gene_ids'] == [84299]
    assert catalogue['NOT_A_GENE']['gene_ids'] == []


def test_a_rebuilt_map_makes_every_project_stale(monkeypatch):
    project = {'_id': ObjectId(), 'project_name': 'p', 'runs': {}}
    before = project_digest(project)
    monkeypatch.setattr(feature_index, 'gene_map_version', lambda: 'different')
    assert project_digest(project) != before


def test_map_files_are_the_ones_the_generator_wrote():
    """SOURCES.json's version is a hash of the two tables; a hand edit breaks it."""
    with open(os.path.join(GENE_MAP_DIR, 'SOURCES.json')) as handle:
        manifest = json.load(handle)
    blobs = b''.join(open(os.path.join(GENE_MAP_DIR, name), 'rb').read()
                     for name in ('ac_gene_ids.tsv.gz', 'gene_names.tsv.gz'))
    assert hashlib.sha1(blobs).hexdigest()[:12] == manifest['version'] == gene_ids.gene_map_version()


def test_no_two_ac_names_in_a_build_differ_only_by_case():
    """Lookups upper-case the name; two spellings folding together would be ambiguous."""
    seen = set()
    with gzip.open(os.path.join(GENE_MAP_DIR, 'ac_gene_ids.tsv.gz'), 'rt') as handle:
        for row in csv.DictReader(handle, delimiter='\t'):
            key = (row['universe'], row['ac_name'].upper())
            assert key not in seen, key
            seen.add(key)


def test_genes_ncbi_withdrew_keep_their_retired_id():
    """CRIPAK's transcript belongs to Gene 285464, withdrawn in 2019 with no successor."""
    from caper.gene_ids import gene_status
    assert gene_id_of('hg19', 'CRIPAK') == 285464
    assert gene_status(285464) == 'withdrawn'
    assert gene_status(84299) == 'current'


def test_transcripts_refLink_lacks_are_placed_by_ncbi():
    """DEC1's transcript NM_017418 is NCBI Gene 50514, now called DELEC1."""
    assert gene_id_of('hg19', 'DEC1') == 50514
    assert gene_record(50514)[0] == 'DELEC1'


def test_the_chromosome_settles_a_shared_symbol():
    """Two current genes are called RNR1; AC's hg38 file puts its RNR1 on chrM."""
    assert gene_id_of('hg38', 'RNR1') == 4549
    assert gene_id_of('hg38', 'RNR2') == 4550


def test_a_name_with_no_ncbi_record_is_left_unmapped():
    assert gene_id_of('hg19', 'FLJ22763') is None
    assert is_ac_name('hg19', 'FLJ22763')


# --- What a typed name means (phase 2) -------------------------------------

from caper.gene_ids import (  # noqa: E402
    gene_resolution_notes, query_terms, resolve_gene_term, suggest_genes)


def test_a_current_symbol_is_its_gene_even_when_it_is_also_an_alias():
    """PDK1 is PDK1's symbol and an alias of PDPK1: the symbol wins, the alias is reported."""
    result = resolve_gene_term('pdk1')
    assert result['outcome'] == 'gene' and result['gene']['symbol'] == 'PDK1'
    assert [c['symbol'] for c in result['also_alias_of']] == ['PDPK1']


def test_an_old_name_or_alias_of_one_gene_resolves_to_it():
    assert resolve_gene_term('C17orf37')['gene']['symbol'] == 'MIEN1'
    assert resolve_gene_term('HER2')['gene']['symbol'] == 'ERBB2'
    assert resolve_gene_term('84299')['gene']['symbol'] == 'MIEN1'
    assert resolve_gene_term('GeneID:2064')['gene']['symbol'] == 'ERBB2'


def test_a_name_with_no_single_preferred_meaning_is_ambiguous():
    neu = resolve_gene_term('NEU')
    assert neu['outcome'] == 'ambiguous'
    assert {'ERBB2', 'NEU1', 'NEURL1'} <= {c['symbol'] for c in neu['candidates']}
    # AOC1's hg19 name, and an alias of DBNL today: no one's current symbol.
    assert resolve_gene_term('ABP1')['outcome'] == 'ambiguous'


def test_untracked_and_unmapped_names():
    assert resolve_gene_term('FLJ12345')['outcome'] == 'not_tracked'
    assert resolve_gene_term('FLJ22763') == {'outcome': 'name_only', 'term': 'FLJ22763', 'name': 'FLJ22763'}


def test_query_terms_split_like_the_search():
    assert query_terms('MYC & egfr') == ['MYC', 'egfr']
    assert query_terms('MYC|EGFR') == ['MYC', 'EGFR']
    assert query_terms('MYC|EGFR&CDK4') == ['MYC|EGFR', 'CDK4']   # & wins, as in search_index
    assert query_terms('MYC*') == ['MYC*']


def test_gene_search_has_no_wildcards():
    assert resolve_gene_term('MYC*') == {'outcome': 'wildcard', 'term': 'MYC*'}
    [note] = gene_resolution_notes('MYC*')
    assert note['outcome'] == 'wildcard'
    assert [n['outcome'] for n in gene_resolution_notes('EGFR&MYC*')] == ['gene', 'wildcard']


def test_mixing_and_with_or_is_refused():
    """MYC|EGFR&CDK4 used to search for a gene named 'MYC|EGFR'."""
    assert gene_resolution_notes('MYC|EGFR&CDK4') == [{'outcome': 'mixed_operators', 'term': 'MYC|EGFR&CDK4'}]


def test_results_mark_every_name_of_the_searched_gene():
    from caper.gene_ids import highlight_names
    assert {'MIEN1', 'C17ORF37'} <= set(highlight_names('C17orf37'))
    assert 'ERBB2' in highlight_names('HER2&MYC') and 'MYC' in highlight_names('HER2&MYC')


def test_suggestions_start_at_three_characters_or_an_exact_name():
    assert [s['symbol'] for s in suggest_genes('AR')][:1] == ['AR']
    assert all(s['symbol'] == 'AR' or s.get('matched') == 'AR' for s in suggest_genes('AR'))
    assert suggest_genes('MY') == []                              # no exact MY, too short for a prefix
    myc = [s['symbol'] for s in suggest_genes('MYC')]
    assert myc[0] == 'MYC' and 'MYCN' in myc


def test_suggestions_list_every_match_or_say_how_many_more():
    from caper.gene_ids import SUGGEST_LIMIT, gene_suggestions
    casc = gene_suggestions('CASC')     # 23 genes: the old cap of 10 dropped 13 without a word
    assert len(casc['suggestions']) == SUGGEST_LIMIT and casc['more'] == 23 - SUGGEST_LIMIT
    assert 'CASC19' in [s['symbol'] for s in gene_suggestions('CASC1')['suggestions']]
    znf = gene_suggestions('ZNF')
    assert len(znf['suggestions']) == SUGGEST_LIMIT and znf['more'] > 0
    assert len(gene_suggestions('ZNF', limit=10 ** 6)['suggestions']) == SUGGEST_LIMIT + znf['more']


def test_blank_text_suggests_nothing_in_the_same_shape():
    # Clearing the box sends ?q= ; the view spreads the answer into its JSON, so
    # it must be the dict even when there is nothing to suggest (a bare [] made
    # /api/gene-suggest/ answer 500: seen on prod and dev 2026-12-21).
    from caper.gene_ids import gene_suggestions
    for text in ('', '   ', None):
        assert gene_suggestions(text) == {'suggestions': [], 'more': 0}
    assert suggest_genes('') == []


@pytest.mark.integration
def test_gene_suggest_answers_a_blank_query():
    from django.test import Client
    client = Client(HTTP_HOST='localhost')
    for query in ('', '%20'):
        response = client.get(f'/api/gene-suggest/?q={query}')
        assert response.status_code == 200
        assert response.json()['suggestions'] == [] and response.json()['more'] == 0


def test_suggestions_rank_a_symbol_above_an_alias_match():
    ranked = [s['symbol'] for s in suggest_genes('PDK1')]
    assert ranked.index('PDK1') < ranked.index('PDPK1')


def test_every_gene_gets_a_line_and_other_names_are_explained():
    [myc] = gene_resolution_notes('MYC')
    assert myc['gene']['symbol'] == 'MYC' and myc['gene']['gene_id'] == 4609
    assert not myc['gene']['note'] and not myc['gene'].get('matched')
    [note] = gene_resolution_notes('C17orf37')
    assert note['gene']['symbol'] == 'MIEN1' and 'C17orf37' in note['gene']['note']


def test_an_alias_never_merges_two_genes_ac_names_separately():
    """ZASP (chr7) is an alias of LDB3 (chr10), but AC's hg38 file names both."""
    from caper.gene_ids import gene_status
    assert gene_id_of('hg38', 'ZASP') != gene_id_of('hg38', 'LDB3')
    assert gene_status(gene_id_of('hg38', 'ZASP')) == 'withdrawn'


def test_ncbi_merges_are_followed():
    """NCBI merged C2orf48 into RRM2; AC's 2010 file still names both."""
    assert gene_id_of('hg19', 'C2orf48') == gene_id_of('hg19', 'RRM2') == 6241


def test_a_reissued_record_beats_the_withdrawn_one():
    """NCBI withdrew PPP1R2P1's old record and re-issued the gene under a new one."""
    from caper.gene_ids import gene_status
    assert gene_status(gene_id_of('hg19', 'PPP1R2P1')) == 'current'


def test_an_amplicon_suite_name_says_which_builds_use_it():
    """C17orf37 is MIEN1's name in hg19 results; hg38 results call it MIEN1."""
    [first] = suggest_genes('C17orf37')[:1]
    assert first['symbol'] == 'MIEN1' and first['matched_builds'] == ['hg19']
    assert first['annotated_in'] == ['hg19', 'hg38']


def test_a_gene_one_build_never_reports_is_flagged():
    """ACOD1 is in AC's hg38 gene file only, CT62 in its hg19 file only."""
    [acod1] = gene_resolution_notes('ACOD1')
    assert acod1['gene']['annotated_in'] == ['hg38'] and acod1['gene']['missing_in'] == ['hg19']
    [ct62] = gene_resolution_notes('CT62')
    assert ct62['gene']['missing_in'] == ['hg38']
    [myc] = gene_resolution_notes('MYC')
    assert myc['gene']['missing_in'] == []          # in both builds: no warning


def test_a_chip_title_names_the_gene_as_the_autocomplete_does():
    from caper.gene_ids import gene_chip_title
    assert gene_chip_title('C17orf37').startswith('MIEN1, ')
    assert gene_chip_title('myc').endswith('(NCBI Gene 4609)')
    assert gene_chip_title('NOTAGENEXYZ') == ''


# ---------------------------------------------------------------------------
# The project page's filter box
# ---------------------------------------------------------------------------

def test_the_filter_matches_what_the_projects_own_build_calls_the_gene():
    from caper.gene_ids import filter_resolution
    assert filter_resolution('C17orf37', 'hg38')['names'] == ['MIEN1']
    assert filter_resolution('MIEN1', 'hg19')['names'] == ['C17orf37']
    assert filter_resolution('HER2', 'hg38')['gene']['symbol'] == 'ERBB2'
    assert filter_resolution('84299', 'any')['names'] == ['C17orf37', 'MIEN1']
    # ACOD1 is in the hg38 gene file only: an hg19 project can never carry it.
    assert filter_resolution('ACOD1', 'hg19')['names'] == []
    assert filter_resolution('NEU', 'hg38')['outcome'] == 'ambiguous'
    assert 'names' not in filter_resolution('NOTAGENEXYZ', 'hg38')


def test_the_filter_knows_which_builds_it_can_resolve():
    from caper.gene_ids import filter_universe
    assert [filter_universe(b) for b in ('hg19', 'GRCh37', 'GRCh38', 'GRCh38_viral')] == \
        ['hg19', 'hg19', 'hg38', 'hg38']
    # No build recorded (3 superseded prod versions, 2026-10-30) or a mix.
    assert [filter_universe(b) for b in (None, 'Unknown', 'N/A', 'Multiple')] == ['any'] * 4
    assert filter_universe('mm10') is None
    # The document says nothing; its features do.
    assert filter_universe(None, {'s1': [{'Reference_version': 'mm10'}]}) is None
    assert filter_universe(None, {'s1': [{'Reference_version': 'GRCh38'}]}) == 'hg38'
    assert filter_universe('Multiple', {'s1': [{'Reference_version': 'hg19'}],
                                        's2': [{'Reference_version': 'GRCh38'}]}) == 'any'


def test_the_resolve_endpoint_answers_with_the_builds_names(request_factory):
    from caper import views
    request = request_factory.get('/api/gene-resolve/', {'q': 'c17orf37', 'universe': 'hg38'})
    answer = json.loads(views.gene_resolve(request).content)
    assert answer['outcome'] == 'gene' and answer['gene']['gene_id'] == 84299
    assert answer['names'] == ['MIEN1']


# ---------------------------------------------------------------------------
# What a search form asked for
# ---------------------------------------------------------------------------

def test_home_box_text_keeps_its_operators():
    both = gene_ids.gene_search_request(genequery='MYC&EGFR')
    assert (both['terms'], both['match'], both['scope'], both['same_sample'], both['query']) == \
        (['MYC', 'EGFR'], 'all', 'amplicon', False, 'MYC&EGFR')
    either = gene_ids.gene_search_request(genequery='MYC | EGFR')
    assert (either['terms'], either['match'], either['query']) == (['MYC', 'EGFR'], 'any', 'MYC|EGFR')
    one = gene_ids.gene_search_request(genequery=' MYC ')
    assert (one['terms'], one['query']) == (['MYC'], 'MYC')


def test_chips_take_the_forms_choices():
    request = gene_ids.gene_search_request(genes=['MYC', 'CDK4'], match='all', scope='sample')
    assert request['same_sample'] and request['query'] == 'MYC&CDK4'
    request = gene_ids.gene_search_request(genes=['MYC', 'CDK4'], match='all', scope='amplicon')
    assert not request['same_sample'] and request['query'] == 'MYC&CDK4'
    assert gene_ids.gene_search_request(genes=['MYC', 'CDK4'])['query'] == 'MYC|CDK4'
    # Values the form never sends fall back to the defaults.
    request = gene_ids.gene_search_request(genes=['MYC', 'CDK4'], match='most', scope='cell')
    assert (request['match'], request['scope']) == ('any', 'amplicon')


def test_one_gene_is_never_a_same_sample_question():
    assert not gene_ids.gene_search_request(genes=['MYC'], match='all', scope='sample')['same_sample']


def test_text_left_in_the_chip_box_joins_the_chips_once():
    request = gene_ids.gene_search_request(genes=['MYC', ' '], genequery='cdk4, myc', match='all')
    assert request['terms'] == ['MYC', 'cdk4']
    assert request['match'] == 'all'


def test_mixed_operators_are_passed_through_to_be_refused():
    request = gene_ids.gene_search_request(genequery='MYC|EGFR&CDK4')
    assert request['query'] == 'MYC|EGFR&CDK4'
    assert request['terms'] == ['MYC', 'EGFR', 'CDK4']
    assert gene_ids.gene_resolution_notes(request['query'])[0]['outcome'] == 'mixed_operators'


def test_a_gene_request_in_words():
    words = gene_ids.describe_gene_request
    assert words(gene_ids.gene_search_request(genes=['MYC'])) == 'MYC'
    assert words(gene_ids.gene_search_request(genes=['MYC', 'EGFR'])) == 'MYC or EGFR'
    assert words(gene_ids.gene_search_request(genes=['MYC', 'EGFR'], match='all')) == \
        'MYC and EGFR on one amplicon'
    assert words(gene_ids.gene_search_request(genes=['MYC', 'EGFR'], match='all', scope='sample')) == \
        'MYC and EGFR in one sample'


# ---------------------------------------------------------------------------
# The popover on a gene name
# ---------------------------------------------------------------------------

def test_the_popover_reads_a_name_in_its_own_build():
    from caper.gene_ids import gene_popover
    old, new = gene_popover('GRCh37', 'C17orf37'), gene_popover('hg38', 'MIEN1')
    assert old == new and old['gene_id'] == 84299 and old['symbol'] == 'MIEN1'
    assert gene_popover('hg38', 'C17orf37') is None
    # By name alone Mdm2 is the human gene; in a mouse project it is not.
    assert gene_popover('mm10', 'Mdm2') is None
    assert gene_popover('Multiple', 'MYC') is None


def test_the_popover_says_what_a_gene_does_and_what_to_link():
    from caper.gene_ids import gene_popover
    mdm2 = gene_popover('hg38', 'MDM2')
    assert mdm2['summary'].startswith('This gene encodes a nuclear-localized E3 ubiquitin ligase.')
    assert mdm2['ensembl'] == 'ENSG00000135679' and mdm2['protein_coding']
    assert not gene_popover('hg38', 'PVT1')['protein_coding']


def test_gene_summaries_are_short_and_carry_no_credit_line():
    from caper.gene_ids import _gene_details
    summaries = [summary for _, _, summary in _gene_details().values() if summary]
    assert len(summaries) > 19000                      # 20,017 on 2026-12-26
    assert max(map(len, summaries)) <= 301
    assert not [s for s in summaries if '[provided by' in s or '[supplied by' in s]


def test_the_popover_search_and_the_index_agree_on_every_gene():
    """One matching for all three: a name's popover shows the gene its index row is
    filed under, and the popover's search link finds that same gene."""
    from caper.gene_ids import _ac_gene_table, gene_popover, gene_status, resolve_gene_term
    for universe, name in _ac_gene_table()[0]:
        gene = gene_popover(universe, name)
        assert ([gene['gene_id']] if gene else []) == gene_ids_of(universe, [name])
        if gene and gene_status(gene['gene_id']) == 'current':
            found = resolve_gene_term(gene['symbol'])
            assert found['outcome'] == 'gene' and found['gene']['gene_id'] == gene['gene_id'], name


def test_gene_info_answers_with_a_gene_or_null(request_factory):
    from caper import views
    ask = lambda **q: json.loads(views.gene_info(request_factory.get('/api/gene-info/', q)).content)
    assert ask(name='myc', build='hg19')['gene']['symbol'] == 'MYC'
    assert ask(name='Mdm2', build='mm10') == {'gene': None}
    assert ask() == {'gene': None}
