"""Reading a project must not rewrite its ``runs`` (#809).

``validate_project`` used to respell old keys (``AA PDF file``) and numeric
``Sample_name`` values and then save the whole ``runs`` back, on every read path
that called it: the project page, ``concat_projects``, the sample page's
full-scan fallback and the replace route's page-field step.  A save of the
``runs`` read earlier can overwrite an edit stored in between, and the
single-document-per-sample storage change needs ``runs`` to hold still while it
is copied.

Each test stores a document with the old spellings, reads it through one of the
callers, and compares the stored document before and after.  The caller still
has to hand back normalised rows, which is what #181 (a sample opened right
after creation) needs.

The write paths at the end are the other half: with the repair gone from the
read side, every path that stores ``runs`` has to store the new spelling itself.

Why a new file: these need the database fixtures and the ``integration`` marker,
which ``test_lineage_writes.py`` (where the unit tests of ``validate_project``
live) does not use.
"""

import copy
import json
import uuid
from io import StringIO

import pytest
from bson.objectid import ObjectId

from caper import project_samples

from conftest import _cleanup_project

pytestmark = pytest.mark.integration


def _legacy_runs():
    """Two samples spelled the way old documents were: spaced keys, a number for a name."""
    return {
        'sample_1': [
            {'Sample name': 'S1', 'Feature ID': 'S1_amplicon1_ecDNA_1', 'Classification': 'ecDNA',
             'Oncogenes': ['MYC'], 'AA amplicon number': 1, 'AA PDF file': 'a.pdf', 'Reference version': 'GRCh38'},
            {'Sample name': 'S1', 'Feature ID': 'S1_amplicon2_Linear_1', 'Classification': 'Linear',
             'Oncogenes': [], 'AA amplicon number': 2, 'AA PDF file': 'b.pdf', 'Reference version': 'GRCh38'},
        ],
        'sample_2': [
            {'Sample_name': 42, 'Feature_ID': '42_amplicon1_BFB_1', 'Classification': 'BFB',
             'Oncogenes': ['EGFR'], 'AA_amplicon_number': 1, 'AA_PDF_file': 'c.pdf', 'Reference_version': 'GRCh38'},
        ],
    }


@pytest.fixture
def legacy_project(mongo_collection, test_user):
    """A stored project with old key spellings, as a project that has never been viewed."""
    doc = {
        'project_name': f'ValidateNoWrite_{uuid.uuid4().hex[:8]}',
        'description': 'validate_project must not write',
        'private': 'private', 'delete': False, 'current': True, 'FINISHED?': True,
        'previous_versions': [],
        'runs': _legacy_runs(),
        'project_members': [test_user.username, test_user.email],
        'views': 0, 'downloads': 0, 'date': '2024-01-01', 'sample_count': 2,
    }
    result = mongo_collection.insert_one(doc)
    project_id = str(result.inserted_id)
    mongo_collection.update_one({'_id': result.inserted_id}, {'$set': {'linkid': project_id}})
    try:
        yield project_id
    finally:
        _cleanup_project(mongo_collection, project_id)


def _stored_runs(collection, project_id):
    return project_samples.rows(collection.find_one({'_id': ObjectId(project_id)}))


def _assert_normalised(runs):
    for features in runs.values():
        for feature in features:
            assert not [key for key in feature if ' ' in key], sorted(feature)
            if 'Sample_name' in feature:
                assert isinstance(feature['Sample_name'], str), feature['Sample_name']


def test_validate_project_returns_normalised_rows_and_stores_nothing(mongo_collection, legacy_project):
    from caper.utils import get_one_project, validate_project

    before = _stored_runs(mongo_collection, legacy_project)
    assert before == _legacy_runs(), 'the fixture must hold the old spellings'

    project = validate_project(get_one_project(legacy_project), legacy_project)

    _assert_normalised(project_samples.rows(project))
    assert project_samples.rows(project)['sample_2'][0]['Sample_name'] == '42'
    assert project_samples.rows(project)['sample_1'][0]['AA_PDF_file'] == 'a.pdf'
    assert _stored_runs(mongo_collection, legacy_project) == before


def test_validate_project_does_not_overwrite_a_newer_edit(mongo_collection, legacy_project):
    """The lost update: runs stored between the read and the repair must survive it."""
    from caper.utils import get_one_project, validate_project

    project = get_one_project(legacy_project)
    edited = {'sample_1': [{'Sample_name': 'S1', 'Feature_ID': 'edited', 'Classification': 'ecDNA'}]}
    project_samples.save_rows(mongo_collection, {'_id': ObjectId(legacy_project)}, edited)

    validate_project(project, legacy_project)

    assert _stored_runs(mongo_collection, legacy_project) == edited


def test_project_page_renders_and_leaves_runs_alone(
        request_factory, test_user, mongo_collection, legacy_project):
    from django.contrib.messages.storage.fallback import FallbackStorage
    from django.contrib.sessions.middleware import SessionMiddleware
    from caper.views import project_page

    before = _stored_runs(mongo_collection, legacy_project)
    request = request_factory.get(f'/project/{legacy_project}', HTTP_HOST='localhost')
    request.user = test_user
    SessionMiddleware(lambda r: None).process_request(request)
    request.session.save()
    request._messages = FallbackStorage(request)

    response = project_page(request, project_name=legacy_project)
    if hasattr(response, 'render'):
        response.render()

    assert response.status_code == 200
    assert _stored_runs(mongo_collection, legacy_project) == before
    body = response.content.decode()
    assert 'S1' in body and '42' in body, 'both samples should be listed on the page'


def test_concat_projects_reads_normalised_rows_and_stores_nothing(mongo_collection, legacy_project):
    from caper.views import concat_projects

    before = _stored_runs(mongo_collection, legacy_project)

    result = concat_projects([legacy_project])
    frame = result[0] if isinstance(result, tuple) else result

    assert 'Feature_ID' in frame.columns and 'Feature ID' not in frame.columns
    assert sorted(frame['Sample_name'].astype(str)) == ['42', 'S1', 'S1']
    assert _stored_runs(mongo_collection, legacy_project) == before


def test_sample_page_full_scan_fallback_reads_normalised_rows_and_stores_nothing(
        mongo_collection, legacy_project):
    from caper.utils import _get_one_sample_full_scan

    before = _stored_runs(mongo_collection, legacy_project)

    project, rows, prev_sample, next_sample = _get_one_sample_full_scan(legacy_project, 'S1')

    assert rows is not None and len(rows) == 2
    _assert_normalised({'sample_1': rows})
    assert rows[0]['Feature_ID'] == 'S1_amplicon1_ecDNA_1'
    assert _stored_runs(mongo_collection, legacy_project) == before


def test_replace_page_fields_step_stores_page_fields_but_not_runs(mongo_collection, legacy_project):
    from caper.project_replace import _store_page_fields

    before = _stored_runs(mongo_collection, legacy_project)

    _store_page_fields(ObjectId(legacy_project))

    after = mongo_collection.find_one({'_id': ObjectId(legacy_project)})
    assert project_samples.rows(after) == before
    assert after['metadata_stored'] == 'Yes', 'the step must still store what the page needs'
    stored_names = sorted(row['Sample_name'] for row in after['sample_data'])
    assert stored_names == ['42', 'S1']


# ---------------------------------------------------------------------------
# Every path that stores runs must store the new spelling itself.
# ---------------------------------------------------------------------------

def test_build_project_document_stores_underscored_keys_and_string_names():
    from caper.views import build_project_document

    form_dict = {'project_name': 'p', 'publication_link': '', 'description': 'd', 'private': 'private',
                 'project_members': '', 'alias': '', 'keep_current': False}
    project = {}
    build_project_document(project, None, form_dict, 'someone', copy.deepcopy(_legacy_runs()),
                           None, [], 0, None)

    _assert_normalised(project_samples.rows(project))
    assert project_samples.rows(project)['sample_2'][0]['Sample_name'] == '42'


def test_in_place_edit_stores_added_samples_with_underscored_keys(
        request_factory, test_user, mongo_collection, legacy_project, monkeypatch):
    """The edit path that merges an uploaded run.json into the stored runs."""
    from caper import views

    added = json.dumps({'runs': {'sample_3': [
        {'Sample name': 7, 'Feature ID': '7_amplicon1_ecDNA_1', 'Classification': 'ecDNA',
         'Oncogenes': ['MYC'], 'Reference version': 'GRCh38'}]}})

    project = mongo_collection.find_one({'_id': ObjectId(legacy_project)})
    form_dict = {'file': StringIO(added), 'project_name': project['project_name'],
                 'description': 'd', 'private': 'private', 'publication_link': '',
                 'project_members': [test_user.username], 'alias': ''}

    class Form:
        cleaned_data = {}

        @staticmethod
        def is_valid():
            return True

    request = request_factory.post(f'/project/{legacy_project}/edit')
    request.user = test_user
    # What the edit does after the write is not under test.
    monkeypatch.setattr(views, 'log_project_audit_event', lambda **kw: None)
    monkeypatch.setattr(views, 'project_visibility_changed', lambda *a, **k: None)
    monkeypatch.setattr(views.lineage, 'sync_chain_visibility', lambda *a, **k: None)

    views.edit_project_without_reversioning(
        request, legacy_project, project, form_dict, Form, None, 'private', 'private')

    stored = _stored_runs(mongo_collection, legacy_project)
    added_rows = stored['sample_3']
    assert added_rows[0]['Sample_name'] == '7'
    assert 'Feature_ID' in added_rows[0] and 'Feature ID' not in added_rows[0]
    assert not [key for key in added_rows[0] if ' ' in key]
