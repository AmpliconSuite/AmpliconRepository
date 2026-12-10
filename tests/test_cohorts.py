"""
The home page's Cohort scope: projects found by name, description, or the
acronym they spell out (caper/cohorts.py), in a dropdown as the text is typed
and on the results page.

Unit tests match project documents in memory; the integration tests store
projects in the test database and search them as different visitors.
"""

import json
import uuid

import pytest
from bson.objectid import ObjectId

from caper import cohorts


def _p(name, description=''):
    return {'_id': ObjectId(), 'project_name': name, 'description': description, 'private': 'public'}


def _names(projects, query):
    return [p['project_name'] for p in cohorts.search(projects, query)]


# ── Matching ────────────────────────────────────────────────────────────────

def test_case_and_any_part_of_a_name_need_no_wildcards():
    projects = [_p('TCGA_Sarcoma'), _p('CCLE'), _p('PCAWG unfiltered')]
    assert _names(projects, 'sarcoma') == ['TCGA_Sarcoma']
    assert _names(projects, 'tcg') == ['TCGA_Sarcoma']
    assert _names(projects, 'filter') == ['PCAWG unfiltered']   # inside a word of the name
    assert _names(projects, 'CcLe') == ['CCLE']


def test_every_word_must_match_and_words_may_match_different_fields():
    projects = [_p('Lab cohort', 'Neuroblastoma tumours, long reads'), _p('Lab cell lines', 'Glioma lines')]
    assert _names(projects, 'lab neuroblastoma') == ['Lab cohort']
    assert _names(projects, 'lab') == ['Lab cell lines', 'Lab cohort']
    assert _names(projects, 'lab sarcoma') == []


def test_a_description_matches_whole_words_and_word_starts_only():
    projects = [_p('One', 'Neuroblastoma tumours')]
    assert _names(projects, 'neuro') == ['One']
    assert _names(projects, 'blastoma') == []


def test_an_acronym_finds_the_project_that_spells_it_out():
    projects = [_p('Atlas tumours', 'Samples of The Cancer Genome Atlas'), _p('Other', 'Cancer cell lines')]
    assert _names(projects, 'tcga') == ['Atlas tumours']
    assert cohorts.match(projects[0], 'tcga')[1] == ['acronym']


def test_a_name_match_ranks_above_a_description_match():
    projects = [_p('A lab cohort', 'Compared with PCAWG'), _p('PCAWG')]
    assert _names(projects, 'pcawg') == ['PCAWG', 'A lab cohort']


def test_an_empty_query_matches_nothing():
    assert cohorts.match(_p('Anything'), '  ') is None


# ── Visibility and the routes ───────────────────────────────────────────────

TAG = 'Cohort' + uuid.uuid4().hex[:8]


def _project(name, description='', private='public', members=('someone_else',), **extra):
    doc = {'project_name': f'{TAG} {name}', 'description': description, 'date': '2026-12-10T12:00:00',
           'creator': members[0], 'project_members': list(members), 'private': private,
           'delete': False, 'current': True, 'FINISHED?': True, 'publication_link': '',
           'sample_count': 0, 'runs': {}, 'sample_data': []}
    doc.update(extra)
    return doc


@pytest.fixture
def stored(mongo_collection, test_user):
    docs = {
        'named': _project('Glioma cohort', 'Tumours from one clinic'),
        'described': _project('Lab lines', 'Glioma cell lines grown in the lab'),
        'others_private': _project('Hidden glioma', private='private'),
        'mine': _project('My glioma', private='private', members=(test_user.username,)),
        'superseded': _project('Old glioma', current=False),
        'deleted': _project('Deleted glioma', delete=True),
    }
    ids = {key: mongo_collection.insert_one(doc).inserted_id for key, doc in docs.items()}
    yield {k: str(v) for k, v in ids.items()}
    mongo_collection.delete_many({'_id': {'$in': list(ids.values())}})


def _anonymous():
    from django.contrib.auth.models import AnonymousUser
    return AnonymousUser()


def _suggest(request_factory, query):
    from caper.views_apis import CohortSuggestView
    response = CohortSuggestView.as_view()(request_factory.get('/api/cohort-suggest/', {'q': query}))
    assert response['Cache-Control'] == 'private, no-store'
    response.render()
    return json.loads(response.content)


@pytest.mark.integration
def test_the_suggest_route_lists_only_projects_the_visitor_may_open(stored, request_factory):
    from django.urls import resolve
    from caper.views_apis import CohortSuggestView
    assert resolve('/api/cohort-suggest/').func.view_class is CohortSuggestView
    data = _suggest(request_factory, f'{TAG} glioma')
    every, *each = data['suggestions']
    assert every['all'] and every['project_ids'] == [stored['named'], stored['described']]
    assert [s['id'] for s in each] == [stored['named'], stored['described']]
    assert each[1]['matched'] == ['name', 'description']
    assert data['more'] == 0


@pytest.mark.integration
def test_a_member_is_offered_their_own_private_project(stored, test_user):
    entries, _ = cohorts.suggestions(f'{TAG} glioma', test_user)
    ids = {s['id'] for s in entries if not s.get('all')}
    assert stored['mine'] in ids and stored['others_private'] not in ids
    assert [s['restricted'] for s in entries if s.get('id') == stored['mine']] == [True]


@pytest.mark.integration
def test_old_and_deleted_versions_are_left_out(stored):
    ids = {str(p['_id']) for p in cohorts.search(cohorts.accessible_projects(_anonymous()), TAG)}
    assert not ids & {stored['superseded'], stored['deleted'], stored['others_private'], stored['mine']}


@pytest.mark.integration
def test_one_match_has_no_entry_for_all(stored, request_factory):
    data = _suggest(request_factory, f'{TAG} clinic')
    assert [s.get('id') for s in data['suggestions']] == [stored['named']]


@pytest.mark.integration
def test_the_suggest_route_is_bounded(request_factory, monkeypatch):
    many = [_p(f'{TAG} {i}') for i in range(20)]
    monkeypatch.setattr(cohorts, 'accessible_projects', lambda user: many)
    data = _suggest(request_factory, TAG)
    assert len(data['suggestions']) == cohorts.SUGGESTIONS + 1   # and the entry for all
    assert len(data['suggestions'][0]['project_ids']) == 20
    assert data['more'] == 20 - cohorts.SUGGESTIONS


@pytest.mark.integration
def test_the_results_page_lists_matches_best_first_and_searches_their_samples_by_id(stored, request_factory):
    import re
    from caper.views import search_results
    request = request_factory.get('/search_results/', {'scope': 'project_name', 'project_name': f'{TAG} glioma'})
    request.user = _anonymous()
    html = search_results(request).content.decode()
    rows = re.findall(r'href="/project/([0-9a-f]{24})"', html)
    assert rows == [stored['named'], stored['described']]
    button = re.search(r'<form[^>]*id="ps-sample-search".*?</form>', html, re.S).group(0)
    assert re.findall(r'name="project_id" value="([0-9a-f]{24})"', button) == rows
    assert 'csrfmiddlewaretoken' not in button
