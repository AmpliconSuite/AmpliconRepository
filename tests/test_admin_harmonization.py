"""The admin harmonization coverage page: staff only, and it says what indexing recorded."""
import pytest

from caper import views
from caper.feature_index import index_project, unindex_project
from caper.harmonize.store import seen_handle
from test_harmonize_index import _project

pytestmark = pytest.mark.integration


@pytest.fixture
def indexed_project():
    project = _project('pytest harmonization page', {
        'pytest_hp_1': 'Lung Adenocarcinoma', 'pytest_hp_2': 'Nonsense Tumour Name'})
    index_project(project)
    try:
        yield project
    finally:
        unindex_project(project['_id'])
        seen_handle.delete_many({'version_chain_id': project['version_chain_id']})


def _get(request_factory, user, path='/admin-harmonization/'):
    request = request_factory.get(path, HTTP_HOST='localhost')
    request.user = user
    return views.admin_harmonization(request)


def test_the_page_is_staff_only(request_factory, non_member_user):
    response = _get(request_factory, non_member_user)
    assert response.status_code in (301, 302)
    assert '/notfound/' in response['Location']


def test_the_corpus_page_lists_a_harmonized_project(request_factory, admin_user, indexed_project):
    response = _get(request_factory, admin_user)
    assert response.status_code == 200
    body = response.content.decode()
    assert 'Metadata Harmonization' in body
    assert 'pytest harmonization page' in body
    assert f"?project={indexed_project['_id']}" in body


def test_the_project_page_lists_unmappable_evidence(request_factory, admin_user, indexed_project):
    response = _get(request_factory, admin_user,
                    f"/admin-harmonization/?project={indexed_project['_id']}")
    assert response.status_code == 200
    body = response.content.decode()
    assert 'cancer_type: Nonsense Tumour Name' in body
    assert 'Unmappable evidence (' in body


def test_a_bad_project_id_returns_to_the_corpus_page(request_factory, admin_user):
    response = _get(request_factory, admin_user, '/admin-harmonization/?project=nope')
    assert response.status_code in (301, 302)


def test_the_admin_menu_links_the_page():
    from pathlib import Path
    header = (Path(__file__).parents[1] / 'caper' / 'templates' / 'includes' /
              'header.html').read_text()
    assert 'href="/admin-harmonization/"' in header


def test_the_grouped_headings_cover_every_field_in_order():
    """The by-project table's two header rows must name each field once, in FIELDS order,
    or a heading would sit over another field's column."""
    from caper.harmonize.coverage import FIELDS, FIELD_GROUPS, _field_headers
    assert tuple(field for _, members in FIELD_GROUPS for field, _ in members) == FIELDS
    top, sub = _field_headers()
    assert sum(head.get('colspan', 0) for head in top) == len(sub)
    assert len([h for h in top if 'field' in h]) + len(sub) == len(FIELDS)
