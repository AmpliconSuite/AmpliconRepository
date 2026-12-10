"""
The home page's Study scope (#777): a study is a paper projects cite, found by
PMID, title, journal, first or last author, or the name of a project citing it.

Unit tests read references and service replies without the network; the
integration tests store projects and publication records in the test database
and search them as different visitors.
"""

import json
import uuid

import pytest

from caper import studies


# ── References ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize('reference, expected', [
    ('https://pubmed.ncbi.nlm.nih.gov/39402156/', {'pmid': '39402156'}),
    ('39402156', {'pmid': '39402156'}),
    ('PMID: 39402156', {'pmid': '39402156'}),
    ('https://www.ncbi.nlm.nih.gov/pubmed/28178237', {'pmid': '28178237'}),
    ('https://www.nature.com/articles/s41586-021-04116-8', {'doi': '10.1038/s41586-021-04116-8'}),
    ('https://doi.org/10.1158/2159-8290.CD-24-1532', {'doi': '10.1158/2159-8290.cd-24-1532'}),
    ('10.1158/2159-8290.CD-24-1532', {'doi': '10.1158/2159-8290.cd-24-1532'}),
    ('https://www.biorxiv.org/content/10.1101/2025.02.01.636064v1', {'doi': '10.1101/2025.02.01.636064'}),
    ('https://www.medrxiv.org/content/10.1101/2025.07.22.24308163v2.full',
     {'doi': '10.1101/2025.07.22.24308163'}),
    ('https://www.researchsquare.com/article/rs-6089646/v1', {'doi': '10.21203/rs.3.rs-6089646/v1'}),
    ('https://depmap.org/portal/', {}),
    ('Under review', {}),
])
def test_a_reference_says_what_identifiers_it_can(reference, expected):
    assert studies.identifiers(reference) == expected


def test_a_pmid_and_its_pubmed_url_are_one_reference():
    assert studies.reference_key('39402156') == studies.reference_key('https://pubmed.ncbi.nlm.nih.gov/39402156/')
    assert studies.reference_key('Under review') == ''


def test_a_project_cites_its_link_or_its_list_each_once():
    assert studies.project_references({'publication_link': ' 123456 '}) == ['123456']
    assert studies.project_references({'publication_link': ''}) == []
    assert studies.project_references({}) == []
    # The list, when a project has one, is every paper it cites.
    listed = {'publication_link': '111111', 'publications': ['222222', {'reference': '333333'}, '222222']}
    assert studies.project_references(listed) == ['222222', '333333']


# ── Service replies ─────────────────────────────────────────────────────────

PUBMED_XML = b"""<?xml version="1.0" ?>
<PubmedArticleSet><PubmedArticle>
<MedlineCitation><PMID Version="1">39402156</PMID><Article>
<Journal><JournalIssue><PubDate><Year>2024</Year><Month>Nov</Month></PubDate></JournalIssue>
<Title>Nature genetics</Title><ISOAbbreviation>Nat Genet</ISOAbbreviation></Journal>
<ArticleTitle>Mapping <i>extrachromosomal</i> DNA amplifications during cancer progression.</ArticleTitle>
<AuthorList>
<Author><LastName>Kim</LastName><ForeName>Hoon</ForeName><Initials>H</Initials></Author>
<Author><LastName>Bafna</LastName><ForeName>Vineet</ForeName><Initials>V</Initials></Author>
<Author><CollectiveName>The GLASS Consortium</CollectiveName></Author>
<Author><LastName>Verhaak</LastName><ForeName>Roel G W</ForeName><Initials>RGW</Initials></Author>
</AuthorList></Article></MedlineCitation>
<PubmedData><ArticleIdList><ArticleId IdType="pubmed">39402156</ArticleId>
<ArticleId IdType="doi">10.1038/s41588-024-01949-7</ArticleId></ArticleIdList></PubmedData>
</PubmedArticle></PubmedArticleSet>"""

CROSSREF_JSON = json.dumps({'message': {
    'DOI': '10.1101/2025.02.01.636064', 'title': ['Reconstructing the  three-dimensional architecture'],
    'container-title': [], 'group-title': 'Cancer Biology', 'institution': [{'name': 'bioRxiv'}],
    'publisher': 'Cold Spring Harbor Laboratory', 'issued': {'date-parts': [[2025, 2, 3]]},
    'author': [{'given': 'Kaiyuan', 'family': 'Zhu'}, {'given': 'Vineet', 'family': 'Bafna'}]}}).encode()


def test_a_pubmed_record_gives_title_journal_year_and_both_names_of_each_author():
    record = studies.parse_pubmed(PUBMED_XML)
    assert record['pmid'] == '39402156'
    assert record['doi'] == '10.1038/s41588-024-01949-7'
    assert record['title'] == 'Mapping extrachromosomal DNA amplifications during cancer progression'
    assert (record['journal'], record['journal_abbrev'], record['year']) == ('Nature genetics', 'Nat Genet', 2024)
    assert record['authors'][0] == {'family': 'Kim', 'given': 'Hoon'}
    assert record['authors'][-1] == {'family': 'Verhaak', 'given': 'Roel G W'}
    assert {'family': 'The GLASS Consortium', 'given': ''} in record['authors']


def test_a_preprint_is_named_after_its_server_not_its_subject():
    record = studies.parse_crossref(CROSSREF_JSON)
    assert record['journal'] == 'bioRxiv'
    assert record['title'] == 'Reconstructing the three-dimensional architecture'
    assert record['year'] == 2025 and record['authors'][-1]['family'] == 'Bafna'


def _replies(table):
    calls = []

    def get(url):
        calls.append(url)
        for part, reply in table.items():
            if part in url:
                if reply is studies.NotFound:
                    raise studies.NotFound(url)
                return reply
        raise AssertionError(f'unexpected request {url}')
    return get, calls


def test_a_journal_url_is_read_from_pubmed_when_pubmed_knows_its_doi():
    get, calls = _replies({'esearch': json.dumps({'esearchresult': {'idlist': ['39402156']}}).encode(),
                           'efetch': PUBMED_XML})
    record = studies.resolve('https://www.nature.com/articles/s41588-024-01949-7', get=get, pause=0)
    assert record['status'] == 'resolved' and record['pmid'] == '39402156' and record['source'] == 'pubmed'
    assert 'crossref' not in ' '.join(calls)


def test_a_doi_pubmed_does_not_know_is_read_from_crossref():
    get, _ = _replies({'esearch': json.dumps({'esearchresult': {'idlist': []}}).encode(),
                       'crossref': CROSSREF_JSON})
    record = studies.resolve('https://www.biorxiv.org/content/10.1101/2025.02.01.636064v1', get=get, pause=0)
    assert record['status'] == 'resolved' and record['source'] == 'crossref'
    assert record['doi'] == '10.1101/2025.02.01.636064'


def test_a_reference_naming_no_paper_is_stored_as_unresolved_with_why():
    get, calls = _replies({})
    assert studies.resolve('https://depmap.org/portal/', get=get, pause=0) == {
        'status': 'unresolved', 'error': 'no PMID or DOI in the link', 'pmid': '', 'doi': ''}
    assert calls == []
    get, _ = _replies({'esearch': json.dumps({'esearchresult': {'idlist': []}}).encode(),
                       'crossref': studies.NotFound})
    record = studies.resolve('https://doi.org/10.9999/nothing', get=get, pause=0)
    assert record['status'] == 'unresolved' and 'DOI 10.9999/nothing' in record['error']


def test_a_network_failure_stores_nothing():
    def get(url):
        raise OSError('network down')
    done = studies.refresh(['https://pubmed.ncbi.nlm.nih.gov/39402156/'], get=get, pause=0)
    assert done[0][2].startswith('failed')


# ── Matching ────────────────────────────────────────────────────────────────

def _study(key, title='', authors=(), journal='', abbrev='', year=None, pmid='', doi='', projects=()):
    return {'key': key, 'kind': 'paper', 'title': title, 'url': '', 'pmid': pmid, 'doi': doi,
            'journal': journal, 'journal_abbrev': abbrev, 'year': year,
            'authors': [{'family': f, 'given': g} for f, g in authors], 'references': [],
            'projects': [{'id': name.lower(), 'name': name, 'visibility': 'public'} for name in projects]}


KIM = _study('pmid:39402156', 'Mapping extrachromosomal DNA amplifications during cancer progression',
             [('Kim', 'Hoon'), ('Bafna', 'Vineet'), ('Verhaak', 'Roel')], 'Nature genetics', 'Nat Genet', 2024,
             '39402156', '10.1038/s41588-024-01949-7', ['TCGA', 'TCGA unfiltered', 'PCAWG', 'GLASS'])
CCLE = _study('pmid:31068700', 'Next-generation characterization of the Cancer Cell Line Encyclopedia',
              [('Ghandi', 'Mahmoud'), ('Sellers', 'William R')], 'Nature', 'Nature', 2019, '31068700',
              projects=['CCLE'])
TURNER = _study('pmid:28178237', 'Extrachromosomal oncogene amplification drives tumour evolution',
                [('Turner', 'Kristen M'), ('Kim', 'Hoon'), ('Mischel', 'Paul S')], 'Nature', 'Nature', 2017,
                '28178237', projects=['Turner 2017 cell lines', 'GBM39'])
MEDULLO = dict(_study('project:m', 'Medulloblastoma hg38 subset', projects=['Medulloblastoma hg38 subset']),
               kind='project')
ALL = [KIM, CCLE, TURNER, MEDULLO]


def _keys(query):
    return [s['key'] for s in studies.search(ALL, query)]


def test_a_pmid_finds_its_paper():
    assert _keys('39402156') == ['pmid:39402156']


def test_a_doi_finds_its_paper():
    assert _keys('10.1038/s41588-024-01949-7') == ['pmid:39402156']


def test_case_and_partial_words_need_no_wildcards():
    assert _keys('VERHA') == ['pmid:39402156']
    assert _keys('extrachrom')[:2] == ['pmid:39402156', 'pmid:28178237']
    assert _keys('nat genet') == ['pmid:39402156']


def test_a_surname_counts_more_than_a_word_of_a_title():
    # "Kim" is Turner's middle author only: neither first nor last, so it does not count there.
    assert _keys('kim') == ['pmid:39402156']
    sellers = _study('x', 'Sellers and the tumour', projects=['X'])
    assert [s['key'] for s in studies.search([sellers, CCLE], 'sellers')] == ['pmid:31068700', 'x']


def test_given_names_find_an_author_too():
    assert _keys('roel') == ['pmid:39402156']


def test_words_match_across_fields():
    assert _keys('turner tumour') == ['pmid:28178237']
    assert _keys('turner encyclopedia') == []


@pytest.mark.parametrize('acronym, key', [('TCGA', 'pmid:39402156'), ('pcawg', 'pmid:39402156'),
                                          ('CCLE', 'pmid:31068700')])
def test_a_project_name_finds_its_study(acronym, key):
    assert _keys(acronym)[0] == key


def test_an_acronym_finds_the_paper_that_spells_it_out():
    """No project is named CCLE here: the title says Cancer Cell Line Encyclopedia."""
    unnamed = dict(CCLE, projects=[{'id': 'x', 'name': 'Cell lines 2019', 'visibility': 'public'}])
    assert [s['key'] for s in studies.search([unnamed], 'ccle')] == ['pmid:31068700']


def test_a_project_without_a_paper_is_found_by_its_name():
    assert _keys('medullo') == ['project:m']


def test_a_pick_leads_to_the_projects_the_name_matched_else_to_all():
    found = studies.search(ALL, 'tcga')[0]
    assert [p['name'] for p in found['chosen']] == ['TCGA', 'TCGA unfiltered']
    found = studies.search(ALL, 'mapping')[0]
    assert len(found['chosen']) == 4


def test_a_word_that_names_the_paper_itself_leads_to_every_project():
    """"turner" is the first author, and also in a project's name: the pick takes
    the paper's projects, not only the one named after him."""
    found = studies.search(ALL, 'turner')[0]
    assert [p['name'] for p in found['chosen']] == ['Turner 2017 cell lines', 'GBM39']
    found = studies.search(ALL, 'kim tcga')[0]
    assert [p['name'] for p in found['chosen']] == ['TCGA', 'TCGA unfiltered']


def test_suggestions_name_the_first_and_last_authors():
    entry = studies.suggestion(studies.search(ALL, 'kim')[0])
    assert entry['authors'] == 'Kim … Verhaak'
    assert entry['journal'] == 'Nat Genet' and entry['year'] == 2024 and entry['pmid'] == '39402156'
    assert entry['project_ids'] == ['tcga', 'tcga unfiltered', 'pcawg', 'glass']


# ── Stored records, projects, visibility ────────────────────────────────────

TAG = 'Study' + uuid.uuid4().hex[:8]
# PMIDs no real paper has yet, unique to this run.
_BASE = 90000000 + uuid.uuid4().int % 9000000


def _pmid(n):
    return str(_BASE + n)


def _project(name, link, private='public', members=('someone_else',), **extra):
    doc = {'project_name': f'{TAG} {name}', 'description': '', 'date': '2026-12-10T12:00:00',
           'creator': members[0], 'project_members': list(members), 'private': private,
           'delete': False, 'current': True, 'FINISHED?': True, 'publication_link': link,
           'sample_count': 0, 'runs': {}, 'sample_data': []}
    doc.update(extra)
    return doc


def _record(pmid, title, authors=(('Surname', 'Given'),)):
    return {'status': 'resolved', 'error': '', 'pmid': pmid, 'doi': f'10.9999/{pmid}', 'title': title,
            'journal': 'Journal of Tests', 'journal_abbrev': 'J Tests', 'year': 2026, 'source': 'pubmed',
            'authors': [{'family': f, 'given': g} for f, g in authors]}


@pytest.fixture
def stored(mongo_collection, test_user, monkeypatch):
    monkeypatch.setattr(studies, 'RESOLVE_IN_BACKGROUND', False)
    shared, secret, doi_only = _pmid(1), _pmid(2), _pmid(3)
    records = {
        f'https://pubmed.ncbi.nlm.nih.gov/{shared}/': _record(shared, f'{TAG} shared paper', [('Alpha', 'Ann'), ('Omega', 'Olga')]),
        f'https://pubmed.ncbi.nlm.nih.gov/{secret}/': _record(secret, f'{TAG} secret paper'),
        # A journal URL of the shared paper: the same study, not a second one.
        f'https://doi.org/10.9999/{TAG}': _record(shared, f'{TAG} shared paper', [('Alpha', 'Ann'), ('Omega', 'Olga')]),
    }
    keys = [studies.store(reference, record) for reference, record in records.items()]
    docs = {
        'public': _project('Public', f'https://pubmed.ncbi.nlm.nih.gov/{shared}/'),
        'by_doi': _project('Journal link', f'https://doi.org/10.9999/{TAG}'),
        'others_private': _project('Hidden cohort', str(shared), private='private'),
        'secret_only': _project('Secret cohort', f'https://pubmed.ncbi.nlm.nih.gov/{secret}/', private='private'),
        'mine': _project('Mine', f'https://pubmed.ncbi.nlm.nih.gov/{secret}/', private='private',
                         members=(test_user.username,)),
        'superseded': _project('Old version', str(shared), current=False),
        'deleted': _project('Deleted', str(shared), delete=True),
        'no_paper': _project('PCAWG-like cohort', ''),
        'unresolved': _project('Waiting', f'https://pubmed.ncbi.nlm.nih.gov/{doi_only}/'),
        'two_papers': _project('Two papers', '', publications=[str(shared), f'https://pubmed.ncbi.nlm.nih.gov/{secret}/']),
    }
    ids = {key: mongo_collection.insert_one(doc).inserted_id for key, doc in docs.items()}
    yield {k: str(v) for k, v in ids.items()}
    mongo_collection.delete_many({'_id': {'$in': list(ids.values())}})
    studies._collection().delete_many({'_id': {'$in': keys}})


def _anonymous():
    from django.contrib.auth.models import AnonymousUser
    return AnonymousUser()


def _mine(found, ids):
    """The found studies with the test's projects in them: ``{title: {project ids}}``."""
    mine = set(ids.values())
    return {s['title']: {p['id'] for p in s['projects']} for s in found if mine & {p['id'] for p in s['projects']}}


@pytest.mark.integration
def test_one_paper_cited_by_different_links_is_one_study(stored):
    found = _mine(studies.search(studies.studies_for(_anonymous()), f'{TAG} shared'), stored)
    assert found == {f'{TAG} shared paper': {stored['public'], stored['by_doi'], stored['two_papers']}}


@pytest.mark.integration
def test_a_visitor_never_sees_a_project_they_cannot_open(stored):
    found = _mine(studies.studies_for(_anonymous()), stored)
    every = set().union(*found.values())
    assert not every & {stored['others_private'], stored['secret_only'], stored['mine']}
    # The secret paper is cited by private projects and one public: only that one is listed.
    assert found[f'{TAG} secret paper'] == {stored['two_papers']}


@pytest.mark.integration
def test_a_member_sees_their_own_project_under_its_paper(stored, test_user):
    found = _mine(studies.studies_for(test_user), stored)
    assert found[f'{TAG} secret paper'] == {stored['mine'], stored['two_papers']}
    assert stored['secret_only'] not in set().union(*found.values())


@pytest.mark.integration
def test_old_and_deleted_versions_are_left_out(stored):
    every = set().union(*_mine(studies.studies_for(_anonymous()), stored).values())
    assert not every & {stored['superseded'], stored['deleted']}


@pytest.mark.integration
def test_projects_without_a_known_paper_are_found_by_name(stored):
    found = studies.search(studies.studies_for(_anonymous()), f'{TAG} pcawg')
    assert [(s['kind'], s['title']) for s in found] == [('project', f'{TAG} PCAWG-like cohort')]
    found = studies.search(studies.studies_for(_anonymous()), f'{TAG} waiting')
    assert [(s['kind'], [p['id'] for p in s['projects']]) for s in found] == [('reference', [stored['unresolved']])]


@pytest.mark.integration
def test_a_reference_not_yet_stored_is_resolved_in_the_background(stored, monkeypatch):
    asked = []
    monkeypatch.setattr(studies, 'resolve_later', lambda references: asked.extend(references))
    studies.studies_for(_anonymous())
    assert f'https://pubmed.ncbi.nlm.nih.gov/{_pmid(3)}/' in asked
    assert f'https://pubmed.ncbi.nlm.nih.gov/{_pmid(1)}/' not in asked


@pytest.mark.integration
def test_an_unresolved_reference_is_asked_again_only_after_a_while():
    from datetime import timedelta
    reference = 'https://depmap.org/portal/'
    key = studies.reference_key(reference)
    recent = {key: {'status': 'unresolved', 'checked_at': studies._now() - timedelta(days=1)}}
    old = {key: {'status': 'unresolved', 'checked_at': studies._now() - studies.RETRY_AFTER - timedelta(days=1)}}
    assert studies.due([reference], recent) == []
    assert studies.due([reference], old) == [reference]
    assert studies.due([reference], recent, force=True) == [reference]
    assert studies.due(['Under review'], {}) == []


# ── The routes ──────────────────────────────────────────────────────────────

def _suggest(request_factory, query):
    from caper.views_apis import StudySuggestView
    response = StudySuggestView.as_view()(request_factory.get('/api/study-suggest/', {'q': query}))
    assert response['Cache-Control'] == 'private, no-store'
    response.render()
    return json.loads(response.content)


@pytest.mark.integration
def test_the_suggest_route_lists_studies_the_visitor_may_see(stored, request_factory):
    from django.urls import resolve
    from caper.views_apis import StudySuggestView
    assert resolve('/api/study-suggest/').func.view_class is StudySuggestView
    data = _suggest(request_factory, f'{TAG} paper')
    assert sorted(s['title'] for s in data['suggestions']) == [f'{TAG} secret paper', f'{TAG} shared paper']
    assert data['more'] == 0
    names = ' '.join(n for s in data['suggestions'] for n in s['projects'])
    assert 'Hidden cohort' not in names and 'Secret cohort' not in names and 'Mine' not in names


@pytest.mark.integration
def test_the_suggest_route_is_bounded(stored, request_factory, monkeypatch):
    many = [_study(f'k{i}', f'{TAG} paper {i}', projects=[f'P{i}']) for i in range(20)]
    monkeypatch.setattr(studies, 'studies_for', lambda user: many)
    data = _suggest(request_factory, TAG)
    assert len(data['suggestions']) == studies.SUGGESTIONS and data['more'] == 20 - studies.SUGGESTIONS


@pytest.mark.integration
def test_a_submitted_study_search_lists_studies_and_their_projects(stored, request_factory):
    from caper.views import search_results
    request = request_factory.get('/search_results/', {'scope': 'study', 'study': f'{TAG} alpha'})
    request.user = _anonymous()
    html = search_results(request).content.decode()
    assert f'{TAG} shared paper' in html
    assert f'/project/{stored["public"]}' in html and f'/project/{stored["by_doi"]}' in html
    assert f'project_id={stored["public"]}' in html          # its samples, on the Advanced page
    assert 'Hidden cohort' not in html and stored['others_private'] not in html
    assert 'Alpha' in html and 'Omega' in html and 'J Tests' in html


@pytest.mark.integration
def test_the_old_projects_scope_links_still_work(stored, request_factory):
    from caper.views import search_results
    request = request_factory.get('/search_results/', {'scope': 'project_name', 'project_name': f'{TAG} Public'})
    request.user = _anonymous()
    assert f'/project/{stored["public"]}' in search_results(request).content.decode()
