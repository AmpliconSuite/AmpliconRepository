"""
Shutdown mode refuses requests that change project data on the server, not only
in the page's JavaScript.

Before caper/shutdown_guard.py the flag reached the templates alone: on dev,
2026-11-02, with it on, a /create-project/ POST and three run_uploader.py calls
to /add_samples_to_project_api/ were all accepted and aggregated.  #808 added
project and version deletes, the data-QC repairs and account deletion.  Since
2026-12-17 the guard refuses every unsafe request it does not list as allowed:
the refused-route list had missed featuring a project, clearing caches and
deleting a saved audit report.
"""

import json
import uuid

import pytest
from bson import ObjectId
from django.contrib.auth import get_user_model
from django.test import Client

from caper.shutdown_guard import SHUTDOWN_MESSAGE


@pytest.fixture
def flag(monkeypatch):
    """Set the flag the guard reads, and count how often it is read."""
    state = {'on': False, 'reads': 0}

    def _read():
        state['reads'] += 1
        return state['on']

    monkeypatch.setattr('caper.shutdown_guard.get_shutdown_pending', _read)
    return state


@pytest.fixture
def client():
    return Client(SERVER_NAME='localhost')


@pytest.mark.parametrize('path', ['/add_samples_to_project_api/', '/upload_api/'])
def test_pipeline_uploads_are_refused_with_a_retry(flag, client, path):
    flag['on'] = True
    response = client.post(path, data={'project_uuid': 'x', 'project_key': 'y',
                                       'username': 'z'})

    assert response.status_code == 503
    assert response['Retry-After']
    assert json.loads(response.content) == {'error': SHUTDOWN_MESSAGE}


def test_pipeline_uploads_reach_the_view_when_the_flag_is_off(flag, client):
    response = client.post('/add_samples_to_project_api/',
                           data={'project_uuid': '000000000000000000000000',
                                 'project_key': 'y', 'username': 'z'})

    assert flag['reads'] == 1
    assert response.status_code == 404, 'The view did not answer'


@pytest.mark.parametrize('path, back_to', [
    ('/create-project/', '/create-project/'),
    ('/project/000000000000000000000000/edit', '/project/000000000000000000000000/edit'),
    ('/create-empty-project/', '/accounts/profile/'),
])
def test_site_uploads_are_sent_back_with_the_banner_message(flag, client, path, back_to):
    flag['on'] = True
    response = client.post(path, data={'project_name': 'x'})

    assert response.status_code == 302
    assert response['Location'] == back_to
    stored = [str(m) for m in response.wsgi_request._messages]
    assert stored == [SHUTDOWN_MESSAGE]


def test_other_requests_never_read_the_flag(flag, client):
    flag['on'] = True
    client.get('/create-project/')
    client.get('/add_samples_to_project_api/')
    client.post('/search_results/', data={})
    # Pages that change nothing when loaded, and POSTs that only preview.
    client.get('/project/000000000000000000000000/delete')
    client.get('/accounts/delete/')
    client.post('/data-qc/fix-schema', data={'action': 'preview'})
    client.post('/admin-delete-user/', data={'action': 'select_user'})
    # Allowed while the flag is on: they only read, or touch the visitor's session.
    client.post('/accounts/login/', data={})
    client.post('/coamplification-graph/', data={})
    client.post('/api/metadata-sheet-check/', data={})
    client.post('/upload_api/keep-current/', data={})
    client.post('/admin-prepare-shutdown/', data={})

    assert flag['reads'] == 0


# ---------------------------------------------------------------------------
# Batch sample download: only the emailed-link path runs in the background
# ---------------------------------------------------------------------------

@pytest.fixture
def logged_in(client, monkeypatch, flag):
    from django.contrib.auth.models import User

    monkeypatch.setattr('caper.views.get_shutdown_pending', lambda: flag['on'])
    username = 'pytest_shutdown_guard'
    User.objects.filter(username=username).delete()
    user = User.objects.create_user(username=username, email=f'{username}@example.com')
    client.force_login(user)
    try:
        yield client
    finally:
        user.delete()


_NO_SUCH_SAMPLE = '000000000000000000000000:nobody'


def test_an_emailed_batch_is_refused_with_its_reason(flag, logged_in):
    flag['on'] = True
    response = logged_in.post('/batch-sample-download/',
                              data={'samples': [_NO_SUCH_SAMPLE], 'emailResults': 'true'},
                              HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    assert response.status_code == 503
    assert response['Retry-After']
    assert json.loads(response.content) == {'success': False, 'message': SHUTDOWN_MESSAGE}


def test_an_emailed_batch_from_a_form_is_sent_back_with_the_message(flag, logged_in):
    flag['on'] = True
    response = logged_in.post('/batch-sample-download/',
                              data={'samples': [_NO_SUCH_SAMPLE], 'emailResults': 'true'})

    assert response.status_code == 302
    assert [str(m) for m in response.wsgi_request._messages] == [SHUTDOWN_MESSAGE]


def test_a_batch_streamed_in_the_request_is_still_served(flag, logged_in):
    flag['on'] = True
    response = logged_in.post('/batch-sample-download/',
                              data={'samples': [_NO_SUCH_SAMPLE]})

    try:
        assert response.status_code == 200
        assert 'zip' in response['Content-Type']
    finally:
        # The zip is written to the working directory and removed when the
        # response is closed, as the server closes it after streaming.
        response.close()


# ---------------------------------------------------------------------------
# Routes that delete projects, change which version is current, run a data
# repair over project documents, or delete an account (which deletes or hands
# over that account's projects).  #808: with the flag on, each is refused and
# writes nothing; with it off, each still works.
# ---------------------------------------------------------------------------

_RUNS = {'run1': [{
    'Sample_name': 'Sample_001', 'Feature_ID': 'Sample_001_amplicon1_ecDNA_1',
    'Feature_BED_file': 'Not Provided', 'Classification': 'ecDNA', 'Oncogenes': [],
    'AA_amplicon_number': 1, 'Location': ['chr1:1-2'], 'Reference_version': 'GRCh38',
    'CNV_BED_file': 'Not Provided', 'AA_PNG_file': 'Not Provided',
    'AA_PDF_file': 'Not Provided', 'Feature_maximum_copy_number': 12.5,
    'Feature_median_copy_number': 8.0}]}


def _make_user(**extra):
    suffix = uuid.uuid4().hex[:12]
    return get_user_model().objects.create_user(
        username=f'shutdown_{suffix}', email=f'shutdown_{suffix}@example.com', **extra)


@pytest.fixture
def users():
    """Make users on demand; delete whichever are left at the end."""
    made = []

    def make(**extra):
        user = _make_user(**extra)
        made.append(user.pk)
        return user

    yield make
    get_user_model().objects.filter(pk__in=made).delete()


def _signed_in(user):
    client = Client(SERVER_NAME='localhost')
    client.force_login(user)
    return client


@pytest.fixture(autouse=True)
def _uncounted(monkeypatch):
    """The fixture projects were never counted into site_statistics or the
    feature index, so a delete, restore or make-current must not touch either."""
    from caper import views, views_admin
    monkeypatch.setattr(views, 'project_removed', lambda project, visibility: None)
    monkeypatch.setattr(views_admin, 'project_changed', lambda project, visibility: None)


@pytest.fixture
def chain(mongo_collection):
    """A two-version project owned by *owner*: returns (old id, head id) as strings."""
    from caper.utils import audit_log_handle, deleted_urls_handle
    made = []

    def make(owner, **head_fields):
        old, head = ObjectId(), ObjectId()
        name = f'ShutdownGuard_{uuid.uuid4().hex[:8]}'
        base = {'project_name': name, 'private': 'private',
                'project_members': [owner.username], 'runs': _RUNS, 'sample_count': 1,
                'views': 0, 'downloads': 0, 'date': '2024-01-01',
                'date_created': '2024-01-01', 'FINISHED?': True,
                'version_chain_id': old, 'previous_version_id': None, 'next_version_id': None}
        mongo_collection.insert_many([
            {**base, '_id': old, 'linkid': str(old), 'delete': False, 'current': False,
             'status': 'SUPERSEDED', 'version_ordinal': 1, 'is_latest': False,
             'next_version_id': head, 'previous_versions': []},
            {**base, '_id': head, 'linkid': str(head), 'delete': False, 'current': True,
             'status': 'LIVE', 'version_ordinal': 2, 'is_latest': True,
             'previous_version_id': old,
             'previous_versions': [{'linkid': str(old), 'date': '2024-01-01'}],
             **head_fields}])
        made.extend([old, head])
        return str(old), str(head)

    yield make
    mongo_collection.delete_many({'_id': {'$in': made}})
    deleted_urls_handle.delete_many({'_id': {'$in': made}})
    audit_log_handle.delete_many({'project_uuid': {'$in': [str(i) for i in made]}})


def _doc(mongo_collection, project_id):
    return mongo_collection.find_one({'_id': ObjectId(project_id)})


def _sent_back(response, to):
    assert response.status_code == 302
    assert response['Location'] == to
    assert [str(m) for m in response.wsgi_request._messages] == [SHUTDOWN_MESSAGE]


@pytest.fixture
def only_this_project(monkeypatch):
    """update_sample_counts and change_database_dates walk every live project.
    Other suites share this database, so point them at the fixture's head only."""
    from caper import views

    def narrow(project_id):
        monkeypatch.setattr(views, 'NOT_DELETED_QUERY',
                            {'delete': False, '_id': ObjectId(project_id)})
    return narrow


# --- delete the whole project ---------------------------------------------

@pytest.mark.integration
def test_deleting_a_project_is_refused(flag, users, chain, mongo_collection):
    flag['on'] = True
    owner = users()
    _old, head = chain(owner)
    url = f'/project/{head}/delete'

    # Back to the page the button was on: the edit page or the profile.
    _sent_back(_signed_in(owner).post(url, HTTP_REFERER=f'/project/{head}/edit'),
               f'/project/{head}/edit')
    _sent_back(_signed_in(owner).post(url), '/accounts/profile/')
    # Somewhere else's page is not a place to send them back to.
    _sent_back(_signed_in(owner).post(url, HTTP_REFERER='https://example.org/x'),
               '/accounts/profile/')
    assert _doc(mongo_collection, head)['delete'] is False


@pytest.mark.integration
def test_deleting_a_project_works_when_the_flag_is_off(flag, users, chain, mongo_collection):
    owner = users()
    _old, head = chain(owner)

    response = _signed_in(owner).post(f'/project/{head}/delete')

    assert response.status_code == 302
    assert _doc(mongo_collection, head)['delete'] is True


@pytest.mark.integration
def test_a_get_does_not_delete_a_project(flag, users, chain, mongo_collection):
    """Until #808 the view had no method check, so following a link deleted the project."""
    owner = users()
    _old, head = chain(owner)

    response = _signed_in(owner).get(f'/project/{head}/delete')

    assert _doc(mongo_collection, head)['delete'] is False
    assert response.status_code == 302
    assert response['Location'] == f'/project/{head}/edit'


@pytest.mark.integration
def test_the_profile_page_deletes_by_post(flag, users, chain, monkeypatch):
    monkeypatch.setattr('caper.context_processor.get_shutdown_pending', lambda: True)
    owner = users()
    _old, head = chain(owner)

    html = _signed_in(owner).get('/accounts/profile/').content.decode()

    form_start = html.index(f'action="/project/{head}/delete"')
    form = html[html.rindex('<form', 0, form_start):html.index('</form>', form_start)]
    assert 'method="post"' in form
    assert 'csrfmiddlewaretoken' in form
    assert 'data-shutdown-blocked' in form
    assert f'href="/project/{head}/delete"' not in html


# --- delete one version ---------------------------------------------------

@pytest.mark.integration
def test_deleting_a_version_is_refused_in_json(flag, users, chain, mongo_collection):
    flag['on'] = True
    owner = users()
    old, head = chain(owner)
    before = [_doc(mongo_collection, old), _doc(mongo_collection, head)]

    response = _signed_in(owner).post(f'/project/{head}/delete_version/{old}',
                                      data='{}', content_type='application/json')

    assert response.status_code == 503
    assert response['Retry-After']
    assert json.loads(response.content) == {'error': SHUTDOWN_MESSAGE}
    assert [_doc(mongo_collection, old), _doc(mongo_collection, head)] == before


@pytest.mark.integration
def test_deleting_a_version_reaches_the_view_when_the_flag_is_off(flag, users, chain):
    owner, outsider = users(), users()
    old, head = chain(owner)

    response = _signed_in(outsider).post(f'/project/{head}/delete_version/{old}',
                                         data='{}', content_type='application/json')

    assert flag['reads'] == 1
    assert response.status_code == 403, 'The view did not answer'


# --- the admins' delete page: permanent delete, bulk delete, un-delete ----

@pytest.mark.integration
@pytest.mark.parametrize('form', [
    {'action': 'un-delete'},
    {'action': 'delete', 'delete': 'on'},
    {'action': 'delete-selected'},
])
def test_the_admin_delete_page_is_refused(flag, users, chain, mongo_collection, form):
    flag['on'] = True
    admin = users(is_staff=True)
    _old, head = chain(users(), delete=True, status='SOFT_DELETED')
    data = {'project_name': 'x', 'project_id': head, 'project_ids': [head], **form}

    response = _signed_in(admin).post('/admin-delete-project/', data)

    _sent_back(response, '/admin-delete-project/')
    assert _doc(mongo_collection, head)['delete'] is True


@pytest.mark.integration
def test_the_admin_delete_page_restores_when_the_flag_is_off(flag, users, chain, mongo_collection):
    admin = users(is_staff=True)
    _old, head = chain(users(), delete=True, status='SOFT_DELETED')

    response = _signed_in(admin).post('/admin-delete-project/', {
        'project_name': 'x', 'project_id': head, 'action': 'un-delete'})

    assert response.status_code == 200
    assert _doc(mongo_collection, head)['delete'] is False


# --- the data-QC repairs ----------------------------------------------------

@pytest.fixture
def fix_schema_calls(monkeypatch):
    """Never let fix_schema run for real here: it repairs every document in the
    shared database."""
    calls = []

    def run_fix_schema(**kwargs):
        calls.append(kwargs['apply_changes'])
        return 'report'
    monkeypatch.setattr('caper.schema_validate.run_fix_schema', run_fix_schema)
    return calls


@pytest.mark.integration
def test_applying_schema_repairs_is_refused(flag, users, fix_schema_calls):
    flag['on'] = True

    response = _signed_in(users(is_staff=True)).post('/data-qc/fix-schema', {'action': 'apply'})

    _sent_back(response, '/data-qc/')
    assert fix_schema_calls == []


@pytest.mark.integration
def test_schema_repairs_still_preview_and_apply_when_allowed(flag, users, fix_schema_calls):
    client = _signed_in(users(is_staff=True))
    flag['on'] = True
    assert client.post('/data-qc/fix-schema', {'action': 'preview'}).status_code == 200
    assert flag['reads'] == 0, 'A preview writes nothing, so the flag is not asked'

    flag['on'] = False
    assert client.post('/data-qc/fix-schema', {'action': 'apply'}).status_code == 200
    assert fix_schema_calls == [False, True]


@pytest.mark.integration
@pytest.mark.parametrize('path, field, stale', [
    ('/data-qc/update_sample_counts', 'sample_count', 99),
    ('/data-qc/change-database-dates', 'date', 'March 1, 2024'),
])
def test_a_data_qc_repair_is_refused(flag, users, chain, mongo_collection, only_this_project,
                                     path, field, stale):
    flag['on'] = True
    _old, head = chain(users(), **{field: stale})
    only_this_project(head)

    response = _signed_in(users(is_staff=True)).post(path)

    _sent_back(response, '/data-qc/')
    assert _doc(mongo_collection, head)[field] == stale


@pytest.mark.integration
@pytest.mark.parametrize('path, field, stale, repaired', [
    ('/data-qc/update_sample_counts', 'sample_count', 99, 1),
    ('/data-qc/change-database-dates', 'date', 'March 1, 2024', '2024-03-01T00:00:00'),
])
def test_a_data_qc_repair_writes_only_on_post(flag, users, chain, mongo_collection,
                                              only_this_project, path, field, stale, repaired):
    """Both used to run from a plain link. A GET now changes nothing."""
    _old, head = chain(users(), **{field: stale})
    only_this_project(head)
    client = _signed_in(users(is_staff=True))

    response = client.get(path)
    assert _doc(mongo_collection, head)[field] == stale
    assert response.status_code == 302 and response['Location'] == '/data-qc/'

    assert client.post(path).status_code == 302
    assert _doc(mongo_collection, head)[field] == repaired


@pytest.mark.integration
def test_making_a_project_current_is_refused(flag, users, chain, mongo_collection):
    flag['on'] = True
    old, _head = chain(users())

    response = _signed_in(users(is_staff=True)).post(f'/data-qc/make-project-current/{old}/')

    _sent_back(response, '/data-qc/')
    assert _doc(mongo_collection, old)['current'] is False


@pytest.mark.integration
def test_making_a_project_current_works_when_the_flag_is_off(flag, users, chain, mongo_collection):
    old, _head = chain(users())

    response = _signed_in(users(is_staff=True)).post(f'/data-qc/make-project-current/{old}/')

    assert response.status_code == 302
    assert _doc(mongo_collection, old)['current'] is True


# --- deleting an account ----------------------------------------------------

def _exists(user):
    return get_user_model().objects.filter(pk=user.pk).exists()


@pytest.mark.integration
def test_closing_your_own_account_is_refused(flag, users):
    flag['on'] = True
    person = users()

    response = _signed_in(person).post('/accounts/delete/',
                                       {'confirm_username': person.username})

    _sent_back(response, '/accounts/delete/')
    assert _exists(person)


@pytest.mark.integration
def test_closing_your_own_account_works_when_the_flag_is_off(flag, users):
    person = users()

    _signed_in(person).post('/accounts/delete/', {'confirm_username': person.username})

    assert not _exists(person)


@pytest.mark.integration
def test_the_admin_delete_user_page_is_refused_but_still_previews(flag, users):
    flag['on'] = True
    admin, victim = users(is_staff=True), users()
    client = _signed_in(admin)

    preview = client.post('/admin-delete-user/',
                          {'user_name': victim.username, 'action': 'select_user'})
    assert preview.status_code == 200
    assert flag['reads'] == 0

    response = client.post('/admin-delete-user/',
                           {'user_name': victim.username, 'action': 'delete_user'})
    _sent_back(response, '/admin-delete-user/')
    assert _exists(victim)


@pytest.mark.integration
def test_the_admin_delete_user_page_deletes_when_the_flag_is_off(flag, users):
    admin, victim = users(is_staff=True), users()

    _signed_in(admin).post('/admin-delete-user/',
                           {'user_name': victim.username, 'action': 'delete_user'})

    assert not _exists(victim)


def _django_admin_deletes(victim):
    """Both ways Django's own /admin/ deletes a user: its delete page, and the
    changelist's bulk action once confirmed."""
    return [
        (f'/admin/auth/user/{victim.pk}/delete/', {'post': 'yes'}),
        ('/admin/auth/user/', {'action': 'delete_selected', '_selected_action': [victim.pk],
                               'post': 'yes'}),
    ]


@pytest.mark.integration
@pytest.mark.parametrize('which', [0, 1])
def test_deleting_a_user_from_django_admin_is_refused(flag, users, which):
    flag['on'] = True
    admin, victim = users(is_staff=True, is_superuser=True), users()
    path, data = _django_admin_deletes(victim)[which]

    response = _signed_in(admin).post(path, data)

    _sent_back(response, '/admin/auth/user/')
    assert _exists(victim)


@pytest.mark.integration
@pytest.mark.parametrize('which', [0, 1])
def test_deleting_a_user_from_django_admin_works_when_the_flag_is_off(flag, users, which):
    admin, victim = users(is_staff=True, is_superuser=True), users()
    path, data = _django_admin_deletes(victim)[which]

    response = _signed_in(admin).post(path, data)

    assert response.status_code == 302
    assert not _exists(victim)


@pytest.mark.integration
def test_the_data_qc_page_runs_its_repairs_by_post(flag, users, monkeypatch):
    monkeypatch.setattr('caper.schema_validate.run_validation', lambda **kwargs: 'report')

    html = _signed_in(users(is_staff=True)).get('/data-qc/').content.decode()

    for path in ('/data-qc/change-database-dates', '/data-qc/update_sample_counts'):
        form_start = html.index(f'action="{path}"')
        form = html[html.rindex('<form', 0, form_start):html.index('</form>', form_start)]
        assert 'method="post"' in form and 'csrfmiddlewaretoken' in form
        assert f'href="{path}"' not in html


# ---------------------------------------------------------------------------
# Refused unless allowed: writes nobody listed are refused too
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('path, data, back_to', [
    # The three found on dev 2026-12-17, none of them on the old list.
    ('/admin-featured-projects/', {'project_id': 'x', 'featured': 'True'}, '/admin-featured-projects/'),
    ('/admin-clear-cache/', {'clear_charts': 'true'}, '/admin-clear-cache/'),
    ('/admin-project-files-report/', {'action': 'delete', 'report_id': 'x'},
     '/admin-project-files-report/'),
    ('/admin-stats/site_statistics/regenerate/', {}, '/'),
    ('/admin-harmonization/', {'action': 'x'}, '/admin-harmonization/'),
    ('/profile-update-notification-preferences/', {}, '/'),
    ('/admin/auth/user/', {'action': 'something_else'}, '/admin/auth/user/'),
    ('/accounts/email/', {'email': 'x@example.com'}, '/'),
    ('/a-route-added-later/', {}, '/'),
])
def test_an_unlisted_write_is_refused(flag, client, path, data, back_to):
    flag['on'] = True
    response = client.post(path, data=data)

    assert flag['reads'] == 1
    _sent_back(response, back_to)


def test_an_unlisted_write_is_sent_back_to_its_page(flag, client):
    flag['on'] = True
    response = client.post('/admin-featured-projects/', data={},
                           HTTP_REFERER='http://localhost/admin-featured-projects/?page=2')

    _sent_back(response, 'http://localhost/admin-featured-projects/?page=2')


@pytest.mark.parametrize('method', ['put', 'patch', 'delete'])
def test_other_unsafe_methods_are_refused(flag, client, method):
    flag['on'] = True
    response = getattr(client, method)('/project/000000000000000000000000/toggle_subscription')

    assert response.status_code == 302
    assert flag['reads'] == 1


def test_a_page_script_is_refused_in_json(flag, client):
    flag['on'] = True
    response = client.post('/project/000000000000000000000000/toggle_subscription',
                           HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    assert response.status_code == 503
    assert response['Retry-After']
    assert json.loads(response.content) == {'error': SHUTDOWN_MESSAGE}


@pytest.mark.parametrize('path, back_to', [
    ('/create-project/', '/create-project/'),
    ('/project/000000000000000000000000/edit', '/project/000000000000000000000000/edit'),
])
def test_the_upload_pages_script_is_handed_its_way_back(flag, client, path, back_to):
    """project_upload_submit.html navigates to {'redirect': url}; a 503 would
    leave the overlay on an HTTP error instead of the message."""
    flag['on'] = True
    response = client.post(path, data={'project_name': 'x'},
                           HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    assert response.status_code == 200
    assert json.loads(response.content) == {'redirect': back_to}
    assert [str(m) for m in response.wsgi_request._messages] == [SHUTDOWN_MESSAGE]


def test_an_unlisted_write_reaches_the_view_when_the_flag_is_off(flag, users):
    response = _signed_in(users()).post('/admin-featured-projects/', data={})

    assert flag['reads'] == 1
    # Not staff: the view's own decorator answers, not the guard.
    assert response.status_code == 302 and '/notfound/' in response['Location']


# ---------------------------------------------------------------------------
# Admin tools that wrote on a GET
# ---------------------------------------------------------------------------

@pytest.fixture
def chart_clears(monkeypatch):
    calls = []
    monkeypatch.setattr('caper.views.invalidate_project_charts', calls.append)
    monkeypatch.setattr('caper.neo4j_utils.clear_graph_cache',
                        lambda project_ids=None: calls.append(('graphs', project_ids)) or 0)
    return calls


@pytest.mark.integration
def test_a_get_does_not_clear_the_caches(flag, users, chart_clears):
    response = _signed_in(users(is_staff=True)).get(
        '/admin-clear-cache/?clear_charts=true&clear_graphs=true')

    assert response.status_code == 302 and response['Location'] == '/admin-clear-cache/'
    assert chart_clears == []


@pytest.mark.integration
def test_clearing_every_cache_is_a_post(flag, users, chart_clears):
    response = _signed_in(users(is_staff=True)).post(
        '/admin-clear-cache/', data={'clear_graphs': 'true'})

    assert response.status_code == 302
    assert chart_clears == [('graphs', None)]


@pytest.mark.integration
def test_the_cache_page_clears_by_post(flag, users, monkeypatch):
    monkeypatch.setattr('caper.neo4j_utils.list_cached_graphs',
                        lambda: [{'cache_key': 'k', 'project_ids': ['p'], 'size_bytes': 1}])
    monkeypatch.setattr('caper.views.count_chart_caches', lambda: 4)

    html = _signed_in(users(is_staff=True)).get('/admin-clear-cache/').content.decode()

    for field in ('clear_charts', 'clear_graphs'):
        at = html.index(f'name="{field}"')
        form = html[html.rindex('<form', 0, at):html.index('</form>', at)]
        assert 'method="post"' in form and 'csrfmiddlewaretoken' in form


@pytest.mark.integration
def test_site_statistics_regenerate_only_on_post(flag, users, monkeypatch):
    calls = []
    monkeypatch.setattr('caper.views_admin.regenerate_site_statistics',
                        lambda: calls.append(1))
    staff = _signed_in(users(is_staff=True))

    staff.get('/admin-stats/site_statistics/regenerate/')
    assert calls == []
    response = staff.post('/admin-stats/site_statistics/regenerate/')
    assert calls == [1]
    assert response['Location'] == '/admin-stats/'


# ---------------------------------------------------------------------------
# The banner
# ---------------------------------------------------------------------------

BANNER = 'Site undergoing maintenance. Some features may be unavailable for a few minutes.'


@pytest.mark.parametrize('on', [True, False])
def test_every_page_carries_the_banner_while_the_flag_is_on(monkeypatch, client, on):
    monkeypatch.setattr('caper.context_processor.get_shutdown_pending', lambda: on)

    html = client.get('/privacy/').content.decode()

    assert (BANNER in html) is on
