"""
Integration tests for REST API endpoints.

FileUploadView (/upload_api/) and ProjectFileAddView (/add_samples_to_project_api/)
are tested via DRF's APIRequestFactory so that multipart uploads work correctly.

ProjectFileAddView requires a real Django User object in the database
(it calls User.objects.get(...)).  Tests that need this are skipped when no
suitable database user exists, to avoid hard failures in environments that
only use mock users.

BackgroundTaskStatusView (/api/background-task-status/) is a simple GET
endpoint with no auth requirements and is always tested.
"""

import time
import os
import pytest

from caper import project_samples
from caper.project_status import LIVE, NOT_DELETED_QUERY, STATUS_QUERIES, combine

from conftest import (
    _cleanup_project,
    _poll_until_finished,
    _project_id_from_redirect,
    DATASET_SMALL_TAR,
    DATASET_MEDIUM_TAR,
    DATASET_ADDL_TAR,
)


# ---------------------------------------------------------------------------
# Background task status (no auth, no file upload)
# ---------------------------------------------------------------------------

@pytest.mark.integration
def test_background_task_status_returns_200():
    """
    GET /api/background-task-status/ must return 200 and a JSON body
    containing the 'is_busy' key.
    """
    from rest_framework.test import APIRequestFactory
    from caper.views_apis import BackgroundTaskStatusView

    rf  = APIRequestFactory()
    req = rf.get('/api/background-task-status/')
    resp = BackgroundTaskStatusView.as_view()(req)

    assert resp.status_code == 200, \
        f"Expected 200 from BackgroundTaskStatusView, got {resp.status_code}"
    assert 'is_busy' in resp.data, \
        f"Response JSON must contain 'is_busy'; got keys: {list(resp.data.keys())}"
    assert 'active_count' in resp.data, \
        f"Response JSON must contain 'active_count'; got keys: {list(resp.data.keys())}"


# ---------------------------------------------------------------------------
# File upload API
# ---------------------------------------------------------------------------

@pytest.mark.integration
def test_file_upload_get_returns_200():
    """GET /upload_api/ must return 200 with a success response body."""
    from rest_framework.test import APIRequestFactory
    from caper.views_apis import FileUploadView

    rf = APIRequestFactory()
    req = rf.get('/upload_api/')
    resp = FileUploadView.as_view()(req)

    assert resp.status_code == 200, \
        f"Expected 200 from FileUploadView GET, got {resp.status_code}"
    assert resp.data.get('response') == 'success', \
        f"Expected {{'response': 'success'}}, got {resp.data}"

@pytest.mark.slow
@pytest.mark.integration
def test_upload_api_accepts_tar_file(mongo_collection):
    """
    POST /upload_api/ with a valid tar.gz and required form fields must
    return 201.  The project document is cleaned up after the test.

    The FileUploadView starts an async thread for aggregation; this test
    only verifies that the upload itself is accepted (201), not that
    aggregation succeeds.
    """
    from rest_framework.test import APIRequestFactory
    from caper.views_apis import FileUploadView

    assert os.path.exists(DATASET_SMALL_TAR), \
        f"Test dataset not found: {DATASET_SMALL_TAR}"

    rf = APIRequestFactory()

    with open(DATASET_SMALL_TAR, 'rb') as fh:
        resp = rf.post(
            '/upload_api/',
            data={
                'project_name':    'APITest_Upload',
                'description':     'Automated pytest API upload test',
                'private':         'private',
                'publication_link': '',
                'project_members':  'pytest_test_user',
                'alias':           '',
                'remap_sample_names': 'false',
                'accept_license':  'on',
                'file':             fh,
            },
            format='multipart')

    before_ids = {d['_id'] for d in mongo_collection.find(
        combine(NOT_DELETED_QUERY, project_name='APITest_Upload'), {'_id': 1})}

    response = FileUploadView.as_view()(resp)

    assert response.status_code == 201, \
        f"Expected 201 from FileUploadView, got {response.status_code}: {getattr(response, 'data', '')}"

    # Clean up the document THIS run created, which means waiting for it.
    #
    # FileUploadView hands off to api_helper on a thread and returns 201 before
    # the project exists.  Looking it up by name straight away therefore finds
    # the *previous* run's leftover and deletes that instead.  Traced with an
    # instrumented collection handle, 2026-09-08: cleanup deleted 6aa0441a at
    # t=0.69s and api_helper inserted 6aa0465b at t=0.72s.  The collection was
    # left holding exactly one stale project forever, which is why a count that
    # never moved off 1 never looked like a leak.
    #
    # Identify by id, not by name -- the same reason the gene search results
    # table had to stop grouping projects by name.
    if response.status_code in (200, 201):
        new_id = None
        deadline = time.time() + 60
        while time.time() < deadline:
            fresh = [d['_id'] for d in mongo_collection.find(
                combine(NOT_DELETED_QUERY, project_name='APITest_Upload'),
                {'_id': 1}) if d['_id'] not in before_ids]
            if fresh:
                new_id = fresh[0]
                break
            time.sleep(0.25)
        assert new_id is not None, (
            'api_helper never inserted a project. The endpoint returned 201 and '
            'then did nothing, which the status code alone cannot tell you -- '
            'this is the only check in the suite that covers that thread at all.')
        # Let the extraction thread finish before removing the document out from
        # under it, or it spends its time updating a document that is gone.
        for _ in range(120):
            doc = mongo_collection.find_one({'_id': new_id}, {'FINISHED?': 1})
            if doc is None or doc.get('FINISHED?'):
                break
            time.sleep(0.25)
        _cleanup_project(mongo_collection, str(new_id))


def _upload_via_api(mongo_collection, project_name):
    """POST DATASET_SMALL_TAR to /upload_api/ and return the finished document.

    The view answers 201 before api_helper has inserted anything, so the new
    document is found by its (unique) name and then waited on until the
    extraction thread marks it FINISHED? or failed.
    """
    from rest_framework.test import APIRequestFactory
    from caper.views_apis import FileUploadView

    with open(DATASET_SMALL_TAR, 'rb') as fh:
        request = APIRequestFactory().post('/upload_api/', format='multipart', data={
            'project_name': project_name, 'description': 'legacy upload_api test',
            'private': 'private', 'publication_link': '',
            'project_members': 'pytest_test_user', 'alias': '',
            'remap_sample_names': 'false', 'accept_license': 'on', 'file': fh})
        response = FileUploadView.as_view()(request)
    assert response.status_code == 201, getattr(response, 'data', '')

    deadline = time.time() + 60
    doc = None
    while doc is None and time.time() < deadline:
        doc = mongo_collection.find_one({'project_name': project_name}, {'_id': 1})
        if doc is None:
            time.sleep(0.25)
    assert doc is not None, 'api_helper never inserted a project'
    finished = _poll_until_finished(mongo_collection, str(doc['_id']))
    assert finished is not None, 'extraction never finished'
    return finished


@pytest.fixture
def api_project_name(mongo_collection):
    from bson import ObjectId
    name = f'APILegacyUpload-{ObjectId()}'
    yield name
    for doc in mongo_collection.find({'project_name': name}, {'_id': 1}):
        _cleanup_project(mongo_collection, str(doc['_id']))


@pytest.mark.slow
@pytest.mark.integration
def test_upload_api_builds_a_working_project(mongo_collection, api_project_name):
    """The route is not exercised by the site's own pages, so nothing else in
    the suite says whether what it builds is a usable project."""
    doc = _upload_via_api(mongo_collection, api_project_name)
    assert not doc.get('aggregation_failed'), doc.get('error_message')
    assert doc['FINISHED?'] is True
    assert doc['status'] == LIVE
    assert project_samples.rows(doc), 'the project has no samples'
    assert doc['project_members'] == ['pytest_test_user']
    assert doc.get('tarfile'), 'no archive stored for the project'


@pytest.mark.slow
@pytest.mark.integration
def test_upload_api_puts_the_project_in_a_chain_of_one(mongo_collection, api_project_name):
    """The same hazard as #750: a LIVE document inserted with no
    version_chain_id leaves every later version off the chain too."""
    doc = _upload_via_api(mongo_collection, api_project_name)
    missing = [f for f in ('version_chain_id', 'version_ordinal', 'is_latest')
               if f not in doc]
    assert not missing, f'upload_api project lacks {missing}'
    assert doc['version_chain_id'] == doc['_id']
    assert doc['version_ordinal'] == 1
    assert doc['is_latest'] is True


# ---------------------------------------------------------------------------
# Add samples to project API
# ---------------------------------------------------------------------------

@pytest.mark.integration
def test_add_samples_requires_valid_project_key(mongo_collection):
    """
    POST /add_samples_to_project_api/ with an invalid project_key must
    return 403 Forbidden.

    Uses a real existing project because the endpoint requires the project to
    exist. The endpoint validates the key before touching files.
    """
    from rest_framework.test import APIRequestFactory
    from caper.views_apis import ProjectFileAddView

    assert os.path.exists(DATASET_ADDL_TAR), \
        f"Test dataset not found: {DATASET_ADDL_TAR}"

    # Use an existing non-deleted project to exercise the authorization check
    # against realistic MongoDB state without invoking aggregation.
    existing = mongo_collection.find_one(STATUS_QUERIES[LIVE])
    if not existing:
        pytest.skip("No existing projects in database — cannot test add_samples auth")

    project_uuid = str(existing['_id'])

    rf = APIRequestFactory()
    with open(DATASET_ADDL_TAR, 'rb') as fh:
        req = rf.post(
            '/add_samples_to_project_api/',
            data={
                'project_uuid': project_uuid,
                'project_key':  'THIS_IS_A_WRONG_KEY',
                'username':     'pytest_test_user',
                'file':         fh,
            },
            format='multipart')

    response = ProjectFileAddView.as_view()(req)

    # Wrong key must be rejected — 403 or 404 (project not found as member)
    assert response.status_code in (403, 404), \
        f"Invalid project key should be rejected (403/404), got {response.status_code}"


@pytest.mark.integration
def test_add_samples_requires_project_member(mongo_collection):
    """
    POST /add_samples_to_project_api/ by a user who is not a project member
    must return 403 Forbidden, even with the correct project key.
    """
    from rest_framework.test import APIRequestFactory
    from caper.views_apis import ProjectFileAddView

    assert os.path.exists(DATASET_ADDL_TAR), \
        f"Test dataset not found: {DATASET_ADDL_TAR}"

    existing = mongo_collection.find_one(STATUS_QUERIES[LIVE])
    if not existing:
        pytest.skip("No existing projects in database — cannot test add_samples auth")

    project_uuid = str(existing['_id'])
    real_key = existing.get('privateKey', 'no-key')

    rf = APIRequestFactory()
    with open(DATASET_ADDL_TAR, 'rb') as fh:
        req = rf.post(
            '/add_samples_to_project_api/',
            data={
                'project_uuid': project_uuid,
                'project_key':  real_key,
                'username':     'pytest_nonexistent_user_xyz',
                'file':         fh,
            },
            format='multipart')

    response = ProjectFileAddView.as_view()(req)

    # Non-member must be rejected
    assert response.status_code in (403, 404), \
        f"Non-member should be rejected (403/404), got {response.status_code}"


# ---------------------------------------------------------------------------
# project_members parsing on /upload_api/
# ---------------------------------------------------------------------------

def _members_from_post(data):
    """Build a POST request and run it through parse_project_members."""
    from rest_framework.test import APIRequestFactory
    from caper.views_apis import parse_project_members

    req = APIRequestFactory().post('/upload_api/', data=data, format='multipart')
    return parse_project_members(req)


@pytest.mark.integration
def test_parse_project_members_single_user():
    """
    A single member must come back whole, not split into characters.

    Regression: the old code did request.POST['project_members'][0], which
    took the first *character* of the string, so the project creator ended
    up as 'p' instead of 'pytest_test_user'.
    """
    members = _members_from_post({'project_members': 'pytest_test_user'})
    assert members == ['pytest_test_user'], \
        f"Expected the whole username, got {members}"


@pytest.mark.integration
def test_parse_project_members_multiple_and_order():
    """Separators are commas/semicolons/whitespace; the owner stays first."""
    members = _members_from_post(
        {'project_members': 'owner@example.com, second@example.com;third@example.com  fourth'})
    assert members == ['owner@example.com', 'second@example.com',
                       'third@example.com', 'fourth'], \
        f"Members parsed in the wrong order or wrongly split: {members}"


@pytest.mark.integration
def test_parse_project_members_empty():
    """Blank or absent project_members yields no members."""
    assert _members_from_post({'project_members': '  '}) == []
    assert _members_from_post({'project_name': 'x'}) == []


@pytest.mark.integration
def test_upload_api_without_project_members_returns_400():
    """
    POST /upload_api/ with no project_members must be rejected with 400
    rather than creating an ownerless project (or raising a 500).
    """
    from rest_framework.test import APIRequestFactory
    from caper.views_apis import FileUploadView

    assert os.path.exists(DATASET_SMALL_TAR), \
        f"Test dataset not found: {DATASET_SMALL_TAR}"

    rf = APIRequestFactory()
    with open(DATASET_SMALL_TAR, 'rb') as fh:
        req = rf.post(
            '/upload_api/',
            data={
                'project_name':     'APITest_NoMembers',
                'description':      'Automated pytest API upload test',
                'private':          'private',
                'publication_link': '',
                'project_members':  '',
                'alias':            '',
                'remap_sample_names': 'false',
                'accept_license':   'on',
                'file':             fh,
            },
            format='multipart')

    response = FileUploadView.as_view()(req)

    assert response.status_code == 400, \
        f"Expected 400 without project_members, got {response.status_code}"
