"""
Site statistics around an edit that is rolled back, and what a snapshot stores.

#821: an edit that makes a new version retires the old one first, which counts
it out of the statistics. When the new version can't be started, the old one is
put back, and it used to be put back into the search index only. Every such
rollback left the statistics one project short (measured on dev 2026-12-19).

#822: every incremental update stored the derived otherfscna total, which then
went stale.
"""

import pytest
from bson.objectid import ObjectId

from conftest import _cleanup_project
from test_sample_removal_versions import _edit_post
from test_site_stats import _cleanup_stats_since, _project, _stat_subset

pytestmark = pytest.mark.integration


def _stored_latest():
    from caper.site_stats import site_statistics_handle
    return site_statistics_handle.find().sort('_id', -1).limit(1).next()


@pytest.fixture
def counted_project(mongo_collection, test_user):
    """A live private project with two samples, counted into the statistics."""
    from caper.site_stats import add_project_to_site_statistics, get_latest_site_statistics

    start_id = get_latest_site_statistics()['_id']
    runs = {f'sample_{i}': [{'Sample_name': f'Rollback_{i}', 'Classification': 'ecDNA',
                             'Tissue_of_origin': 'lung', 'Oncogenes': [], 'Features': []}]
            for i in (1, 2)}
    doc = {'project_name': 'pytest rollback stats', 'description': 'pytest', 'private': 'private',
           'delete': False, 'current': True, 'FINISHED?': True, 'previous_versions': [],
           'runs': runs, 'sample_data': [{'Sample_name': 'Rollback_1'}, {'Sample_name': 'Rollback_2'}],
           'project_members': [test_user.username], 'views': 0, 'downloads': 0,
           'date': '2024-01-01', 'sample_count': 2}
    project_id = mongo_collection.insert_one(doc).inserted_id
    mongo_collection.update_one({'_id': project_id}, {'$set': {'linkid': str(project_id)}})
    add_project_to_site_statistics(doc, 'private')
    try:
        yield str(project_id)
    finally:
        _cleanup_project(mongo_collection, str(project_id))
        _cleanup_stats_since(start_id)


def test_a_rolled_back_edit_counts_the_old_version_back_in(
        request_factory, test_user, mongo_collection, counted_project, monkeypatch):
    from caper import views
    from caper.project_status import LIVE, classify
    from caper.site_stats import get_latest_site_statistics

    before = _stat_subset(get_latest_site_statistics())

    def cannot_start(*args, **kwargs):
        raise RuntimeError('simulated: the new version could not be started')
    monkeypatch.setattr(views, 'insert_new_version_placeholder', cannot_start)

    request = _edit_post(request_factory, test_user, counted_project, 'pytest rollback stats',
                         samples_to_remove=['Rollback_2'])
    response = views.edit_project_page(request, project_name=counted_project)

    assert b'An error occurred during project update' in response.content
    assert classify(mongo_collection.find_one({'_id': ObjectId(counted_project)})) == LIVE
    assert _stat_subset(get_latest_site_statistics()) == before


def test_an_incremental_update_stores_no_derived_count():
    from caper.site_stats import (add_project_to_site_statistics, get_latest_site_statistics,
                                  site_statistics_handle)

    start_id = get_latest_site_statistics()['_id']
    try:
        # As every snapshot written since 2026-12-17 does on dev.
        stale = _stored_latest()
        stale.pop('_id')
        stale['public_amplicon_classifications_count'] = dict(
            stale['public_amplicon_classifications_count'], otherfscna=10615)
        site_statistics_handle.insert_one(stale)

        add_project_to_site_statistics(_project([('BFB', 'lung')], visibility='public'), 'public')

        stored = _stored_latest()
        for bucket in ('public', 'all_private', 'hidden_public'):
            assert 'otherfscna' not in stored[f'{bucket}_amplicon_classifications_count'], bucket
        shown = get_latest_site_statistics()['public_amplicon_classifications_count']
        assert shown['otherfscna'] >= 1
    finally:
        _cleanup_stats_since(start_id)
