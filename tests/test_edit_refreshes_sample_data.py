"""
An in-place edit rebuilds the project's sample_data from the runs it stores.

sample_data is a per-sample summary derived from runs: the project page's
sample table reads its counts, and the zero-feature search placeholders and the
feature index read its metadata fields. The in-place edit path used to write the
old copy back, so after a metadata sheet the cache disagreed with the feature
rows (prod 2026-12-10: 2,397 samples in 5 public projects). These tests run
edit_project_page against a project whose cached copy predates the sheet.
"""

import uuid

import pytest
from bson.objectid import ObjectId
from django.core.files.uploadedfile import SimpleUploadedFile

from caper import project_samples

from conftest import _cleanup_project

pytestmark = pytest.mark.integration

NAN = float('nan')


@pytest.fixture
def stale_project(mongo_collection, test_user):
    """Two samples, one with two features; sample_data cached before any metadata."""
    def feature(sample, fid, cls='ecDNA'):
        return {'Sample_name': sample, 'Feature_ID': fid, 'Classification': cls,
                'Oncogenes': ['MYC'], 'Sample type': 'tumor'}
    doc = {
        'project_name': f'SampleDataRefresh_{uuid.uuid4().hex[:8]}',
        'description': 'sample_data refresh test',
        'private': 'private', 'delete': False, 'current': True, 'FINISHED?': True,
        'previous_versions': [],
        'runs': {
            'S1': [feature('S1', 'S1_amplicon1_ecDNA_1'), feature('S1', 'S1_amplicon2_Linear_1', 'Linear')],
            'S2': [feature('S2', 'S2_amplicon1_ecDNA_1')],
        },
        'sample_data': [
            {'Sample_name': 'S1', 'Oncogenes': ['MYC'], 'Classifications': ['ecDNA', 'Linear'],
             'Classifications_counted': ['Linear', 'ecDNA'], 'Features': 2, 'Sample_type': 'tumor', 'Cancer_type': NAN},
            {'Sample_name': 'S2', 'Oncogenes': ['MYC'], 'Classifications': ['ecDNA'],
             'Classifications_counted': ['ecDNA'], 'Features': 1, 'Sample_type': 'tumor', 'Cancer_type': NAN},
        ],
        'metadata_stored': 'Yes',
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


def _edit_with_sheet(request_factory, test_user, project_id, project_name, sheet):
    from caper.views import edit_project_page
    data = {
        'project_name': project_name, 'description': 'sample_data refresh test', 'private': 'private',
        'publication_link': '', 'project_members': '', 'alias': '', 'remap_sample_names': 'false',
        'project_mode': 'append', 'accept_license': 'on',
        'metadataFile': SimpleUploadedFile('sheet.csv', sheet.encode(), content_type='text/csv'),
    }
    request = request_factory.post(f'/project/{project_id}/edit', data=data)
    request.user = test_user
    return edit_project_page(request, project_name=project_id)


def test_a_metadata_sheet_reaches_the_project_page_table(
        request_factory, test_user, mongo_collection, stale_project):
    project = mongo_collection.find_one({'_id': ObjectId(stale_project)})
    response = _edit_with_sheet(request_factory, test_user, stale_project, project['project_name'],
                                'sample_name,cancer_type\nS1,Glioblastoma\nS2,Neuroblastoma\n')
    assert response.status_code == 302

    after = mongo_collection.find_one({'_id': ObjectId(stale_project)})
    assert after['previous_versions'] == [], 'a metadata edit must not version the project'
    table = {row['Sample_name']: row for row in after['sample_data']}
    assert table['S1']['Cancer_type'] == 'Glioblastoma'
    assert table['S2']['Cancer_type'] == 'Neuroblastoma'
    # The rest of each row is what the page itself would build: counts and classifications kept.
    assert table['S1']['Features'] == 2 and table['S1']['Classifications_counted'] == ['Linear', 'ecDNA']
    assert table['S2']['Features'] == 1


def test_the_stored_feature_rows_keep_their_key_spellings(
        request_factory, test_user, mongo_collection, stale_project):
    """Building the table renames 'Sample type' to 'Sample_type'; that must not leak into runs."""
    project = mongo_collection.find_one({'_id': ObjectId(stale_project)})
    _edit_with_sheet(request_factory, test_user, stale_project, project['project_name'],
                     'sample_name,cancer_type\nS1,Glioblastoma\n')
    after = mongo_collection.find_one({'_id': ObjectId(stale_project)})
    sample_rows = project_samples.rows(after)
    assert sample_rows, 'the edited version has no samples'
    for features in sample_rows.values():
        for f in features:
            assert 'Sample type' in f and 'Sample_type' not in f, sorted(f)


def test_an_edit_overtaken_by_another_says_so_and_stores_nothing(
        request_factory, test_user, mongo_collection, stale_project, monkeypatch):
    """Two people saving one project at once, in the new shape (#735): the
    second gets the edit page back with a message, not a server error."""
    from caper import project_samples

    def overtaken(*args, **kwargs):
        raise project_samples.SaveConflict('changed by another save')
    monkeypatch.setattr(project_samples, 'save_rows', overtaken)
    mongo_collection.update_one({'_id': ObjectId(stale_project)}, {'$set': {'alias_name': 'kept'}})
    before = mongo_collection.find_one({'_id': ObjectId(stale_project)})
    response = _edit_with_sheet(request_factory, test_user, stale_project, before['project_name'],
                                'sample_name,cancer_type\nS1,Glioblastoma\n')
    assert response.status_code == 409
    assert b'your changes were not saved' in response.content
    after = mongo_collection.find_one({'_id': ObjectId(stale_project)})
    assert project_samples.rows(after) == project_samples.rows(before)
    assert after['date'] == before['date']
    assert after['alias_name'] == 'kept'
