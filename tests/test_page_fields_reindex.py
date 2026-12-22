"""The first page view stores sample_data and reference_genome; the index must follow.

Both are inputs to the feature index -- sample_data directly (a sample with no
features takes its metadata columns from it), reference_genome through the
harmonization build when the project has no Genome_build -- and a new version
is indexed when its upload finishes, before anyone has opened its page.  Until
2026-12-21 the first view wrote them without a reindex, so
``rebuild_feature_index --check`` called every new version stale from then on:
measured that day, 12 of 13 stale manifests on dev and prod hash exactly to
their document without those two fields.
"""

from bson.objectid import ObjectId

from caper import views


class _Recorder:
    def __init__(self):
        self.updates = []

    def update_one(self, query, update):
        self.updates.append((query, update))


class _RunNow:
    """Stands in for the background executor: runs the task at once."""

    def __init__(self):
        self.labels = []

    def submit(self, fn, *args, task_label=None, **kwargs):
        self.labels.append(task_label)
        return fn(*args, **kwargs)


class _Manifest:
    def __init__(self, ids):
        self.ids = set(ids)

    def find_one(self, query, projection=None):
        return {'_id': 1} if query.get('project_id') in self.ids else None


def _store(monkeypatch, project, indexed, **kwargs):
    collection = _Recorder()
    executor = _RunNow()
    reindexed = []
    monkeypatch.setattr(views, 'collection_handle', collection)
    monkeypatch.setattr(views, '_thread_executor', executor)
    monkeypatch.setattr(views, 'reindex_project', reindexed.append)
    monkeypatch.setattr(views.feature_index, 'manifest_handle', _Manifest(indexed))
    monkeypatch.setattr(views, 'initialize_ecDNA_context', lambda project, fs=None: None)
    monkeypatch.setattr(views, 'create_aggregate_df',
                        lambda project, samples: (__import__('pandas').DataFrame(), 'aggregate.csv'))
    views.store_page_fields(project, **kwargs)
    return collection, executor, reindexed


def _project():
    return {'_id': ObjectId(), 'project_name': 'p', 'tarfile': None,
            'runs': {'s1': [{'Sample_name': 's1', 'Feature_ID': 's1_amplicon1',
                             'Classification': 'ecDNA', 'Oncogenes': ['MYC'],
                             'Reference_version': 'hg38'}]}}


def test_storing_page_fields_reindexes_an_indexed_project(monkeypatch):
    project = _project()
    collection, executor, reindexed = _store(monkeypatch, project, indexed=[project['_id']])
    assert [set(update['$set']) >= {'sample_data', 'reference_genome'} for _, update in collection.updates] == [True]
    assert reindexed == [project['_id']]
    assert executor.labels and str(project['_id']) in executor.labels[0]


def test_a_project_the_index_does_not_hold_is_not_indexed_by_a_page_view(monkeypatch):
    # Old versions, and anything an upload did not index: a page view keeps an
    # existing entry true, it does not add one.
    project = _project()
    collection, executor, reindexed = _store(monkeypatch, project, indexed=[])
    assert len(collection.updates) == 1 and reindexed == [] and executor.labels == []


def test_the_upload_stores_them_without_queueing_a_second_reindex(monkeypatch):
    # The upload indexes the version itself right after storing them.
    project = _project()
    collection, executor, reindexed = _store(monkeypatch, project, indexed=[project['_id']], reindex=False)
    assert len(collection.updates) == 1 and reindexed == [] and executor.labels == []


class _Primary:
    def __init__(self, project):
        self.project = project

    def find_one(self, query, projection=None):
        return self.project if query.get('_id') == self.project['_id'] else None


def test_a_failure_at_upload_leaves_the_fields_to_the_page_and_does_not_raise(monkeypatch):
    project = _project()
    monkeypatch.setattr(views, 'collection_handle_primary', _Primary(project))

    def broken(*args, **kwargs):
        raise RuntimeError('archive unreadable')
    monkeypatch.setattr(views, 'store_page_fields', broken)
    assert views.store_page_fields_at_upload(project['_id']) is False


def test_the_upload_reads_the_version_from_the_primary_and_skips_the_reindex(monkeypatch):
    project = _project()
    calls = []
    monkeypatch.setattr(views, 'collection_handle_primary', _Primary(project))
    monkeypatch.setattr(views, 'store_page_fields',
                        lambda p, fs=None, reindex=True: calls.append((p['_id'], fs is not None, reindex)))
    assert views.store_page_fields_at_upload(str(project['_id'])) is True
    assert calls == [(project['_id'], True, False)]
    assert views.store_page_fields_at_upload(ObjectId()) is False


def test_page_fields_missing_names_what_the_page_would_otherwise_work_out():
    complete = {'metadata_stored': 'Yes', 'ecDNA_context': {},
                'sample_data': [{'Sample_name': 's1', 'Classifications_counted': {}}]}
    assert not views.page_fields_missing(complete)
    for key in ('metadata_stored', 'sample_data', 'ecDNA_context'):
        assert views.page_fields_missing({k: v for k, v in complete.items() if k != key})
    assert views.page_fields_missing(dict(complete, sample_data=[{'Sample_name': 's1'}]))
