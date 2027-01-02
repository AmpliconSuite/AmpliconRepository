"""The sample-row accessor (#735 step 1): what it returns, and when it refuses.

No database: every function here takes a document the caller already holds.
"""

import pytest
from bson.objectid import ObjectId
from pymongo.results import UpdateResult

from caper import project_samples
from caper.gridfs_backlinks import iter_backlinks
from caper.project_samples import (
    MissingSampleRows, is_empty, rows, run_keys, sample_count, version_file_ids,
)
from caper.project_status import LIVE, SUPERSEDED, status_flags
from caper.project_version_cleanup import (
    delete_payload_within_deadline, iter_gridfs_file_ids,
)


@pytest.fixture(autouse=True)
def _rows_in_the_document(monkeypatch):
    """The default shape, whatever the rest of the suite runs in. The other is
    in test_project_sample_store.py."""
    monkeypatch.setattr(project_samples, 'MODE', project_samples.ONLY_RUNS)


def _tombstone():
    return {'_id': ObjectId(), 'project_name': 'p',
            **status_flags(SUPERSEDED),
            'version_deleted_from_history': True, 'payload_purged': True}


def _whole_document():
    """A document whose file ids sit in every shape the walkers handle."""
    ids = [ObjectId() for _ in range(8)]
    doc = {
        '_id': ObjectId(),
        'project_name': 'p',
        **status_flags(LIVE),
        'tarfile': ids[0],
        'runs': {
            'sample_1': [
                {'Sample_name': 'S1', 'Feature_ID': 'S1_amplicon1_ecDNA_1',
                 'Feature BED file': ids[1], 'AA_PNG_file': str(ids[2]),
                 'Reconstruction directory': 'Not Provided'},
                {'Sample_name': 'S1', 'Feature_ID': 'S1_amplicon2_BFB_1',
                 'AA directory': ids[3], 'Feature_ID_extra': 'not a file'},
            ],
            'sample_2': [],
            'r': [{'Sample_name': 'S3', 'cnvkit_directory': ids[4]}],
        },
        'sample_data': [{'Sample_name': 'S1'}],
        'Oncogenes': ['MYC'],
    }
    return doc, ids[:5]


# ---------------------------------------------------------------------------
# rows(): missing is never empty
# ---------------------------------------------------------------------------

def test_rows_are_the_documents_own():
    doc, _ = _whole_document()
    assert rows(doc) is doc['runs']
    assert run_keys(doc) == ['sample_1', 'sample_2', 'r']
    assert sample_count(doc) == 3


def test_a_sample_with_no_feature_rows_is_still_a_sample():
    assert sample_count({'runs': {'sample_1': []}}) == 1


@pytest.mark.parametrize('stored', [{}, None])
def test_a_version_with_no_samples_reads_as_empty(stored):
    """`runs: {}` is common (empty versions, failed aggregations, upload
    placeholders); None was accepted by the old `or {}` and stays accepted."""
    assert rows({'_id': ObjectId(), 'runs': stored}) == {}


def test_a_tombstone_has_no_rows():
    assert rows(_tombstone()) == {}
    assert sample_count(_tombstone()) == 0


@pytest.mark.parametrize('doc', [
    {'_id': ObjectId(), 'project_name': 'p', **status_flags(LIVE)},
    {'_id': ObjectId(), **status_flags(SUPERSEDED), 'version_deleted_from_history': True},
    {},
])
def test_a_document_loaded_without_its_rows_raises(doc):
    """The case `doc.get('runs') or {}` read as "no samples": a projection
    that left the rows out, or a partial tombstone that still has its files."""
    with pytest.raises(MissingSampleRows):
        rows(doc)


def test_no_document_at_all_raises():
    with pytest.raises(MissingSampleRows):
        rows(None)


# ---------------------------------------------------------------------------
# is_empty(): the one emptiness predicate
# ---------------------------------------------------------------------------

def test_emptiness():
    assert is_empty(_tombstone()) is True
    assert is_empty({'runs': {}}) is True
    assert is_empty({'runs': {'s': [{}]}}) is False
    assert is_empty({'EMPTY?': True, 'runs': {'s': [{}]}}) is True


def test_the_empty_flag_is_believed_without_reading_rows():
    assert is_empty({'_id': ObjectId(), 'EMPTY?': True}) is True


def test_emptiness_of_a_document_without_rows_raises():
    with pytest.raises(MissingSampleRows):
        is_empty({'_id': ObjectId(), **status_flags(LIVE)})


# ---------------------------------------------------------------------------
# version_file_ids(): the same answer as the generic walk, or a refusal
# ---------------------------------------------------------------------------

def test_file_ids_match_the_generic_walk_in_order():
    """Step 1 changes no behaviour: for a whole document the accessor gives
    exactly what iter_gridfs_file_ids gave, in the same order, which is the
    order a deadline-bounded delete works through."""
    doc, ids = _whole_document()
    assert list(version_file_ids(doc)) == list(iter_gridfs_file_ids(doc))
    assert set(version_file_ids(doc)) == set(ids)


def test_file_ids_with_the_rows_stored_after_the_project_fields():
    doc, _ = _whole_document()
    reordered = {key: value for key, value in doc.items() if key != 'runs'}
    reordered['runs'] = doc['runs']
    assert list(version_file_ids(reordered)) == list(iter_gridfs_file_ids(reordered))


def test_a_tombstone_names_only_its_project_level_files():
    tombstone = _tombstone()
    assert list(version_file_ids(tombstone)) == []
    tombstone['tarfile'] = ObjectId()
    assert list(version_file_ids(tombstone)) == [tombstone['tarfile']]


def test_file_ids_refuse_before_the_first_id_is_read():
    """The check runs at the call, not lazily, so a deleter cannot have
    started on the project-level files before finding the rows missing."""
    projected = {'_id': ObjectId(), **status_flags(LIVE), 'tarfile': ObjectId()}
    with pytest.raises(MissingSampleRows):
        version_file_ids(projected)


def test_backlinks_agree_with_file_ids():
    doc, _ = _whole_document()
    assert ({file_id for file_id, _, _ in iter_backlinks(doc)}
            == set(version_file_ids(doc)))


def test_backlinks_carry_the_sample_name():
    doc, ids = _whole_document()
    by_id = {file_id: (sample, key) for file_id, sample, key in iter_backlinks(doc)}
    assert by_id[ids[1]] == ('S1', 'Feature BED file')
    assert by_id[ids[4]] == ('S3', 'cnvkit_directory')
    assert by_id[ids[0]] == (None, 'tarfile')


def test_backlinks_refuse_before_the_first_link_is_read():
    with pytest.raises(MissingSampleRows):
        iter_backlinks({'_id': ObjectId(), **status_flags(LIVE)})


# ---------------------------------------------------------------------------
# The deleters
# ---------------------------------------------------------------------------

def test_a_payload_delete_of_a_document_without_rows_deletes_nothing():
    """The hazard the accessor exists for: a projected document handed to the
    payload deleter used to delete its tarfile and report success, leaving
    every sample file it could not see either stranded or, for a protection
    set, unprotected."""
    deleted = []
    projected = {'_id': ObjectId(), **status_flags(LIVE), 'tarfile': ObjectId()}
    with pytest.raises(MissingSampleRows):
        delete_payload_within_deadline(deleted.append, projected,
                                       protected_file_ids=set())
    assert deleted == []


def test_a_payload_delete_of_a_whole_document_is_unchanged():
    doc, ids = _whole_document()
    deleted = []
    outcome = delete_payload_within_deadline(deleted.append, doc,
                                             protected_file_ids={str(ids[1])})
    assert deleted == [i for i in iter_gridfs_file_ids(doc) if i != ids[1]]
    assert outcome.remaining == []


def test_failed_upload_cleanup_treats_a_missing_document_as_naming_nothing():
    from caper.upload_cleanup import _named_by
    assert _named_by(None) == set()
    doc, ids = _whole_document()
    assert _named_by(doc) == {str(i) for i in ids}


def test_the_field_name_is_spelled_once():
    assert project_samples.RUNS == 'runs'


def test_an_empty_list_reads_as_no_samples_as_before():
    """`or {}` read every empty stored value as no samples; so does rows()."""
    tarfile = ObjectId()
    doc = {'_id': ObjectId(), 'runs': [], 'tarfile': tarfile}
    assert rows(doc) == {}
    assert list(version_file_ids(doc)) == [tarfile]
    assert [link for link in iter_backlinks(doc)] == [(tarfile, None, 'tarfile')]


# ---------------------------------------------------------------------------
# For scripts: the projection, and the version as one value
# ---------------------------------------------------------------------------

def _project(doc, fields):
    return {key: doc[key] for key in ('_id', *fields) if key in doc}


def test_a_projection_of_the_row_fields_answers_for_every_document():
    doc, _ids = _whole_document()
    assert rows(_project(doc, ('runs', *project_samples.ROW_FIELDS))) == doc['runs']
    assert rows(_project(_tombstone(), project_samples.ROW_FIELDS)) == {}


def test_a_projection_of_the_rows_alone_cannot_answer_for_a_tombstone():
    """The trap ROW_FIELDS exists for: without its markers a tombstone looks
    like a document whose rows were left out."""
    with pytest.raises(MissingSampleRows):
        rows(_project(_tombstone(), [project_samples.RUNS]))


def test_with_rows_is_the_document_once_its_rows_are_there():
    doc, _ids = _whole_document()
    assert project_samples.with_rows(doc) is doc
    tombstone = _tombstone()
    assert project_samples.with_rows(tombstone) is tombstone


def test_with_rows_refuses_a_document_without_them():
    with pytest.raises(MissingSampleRows):
        project_samples.with_rows({'_id': ObjectId(), 'tarfile': ObjectId()})


def test_a_sample_whose_run_key_is_a_file_slot_name_keeps_its_files():
    """Run keys are names.  The generic walker read a sample stored under
    'tarfile' as the slot of that name, found a list and not an id, and
    stopped: version_file_ids missed the sample's files, iter_backlinks found
    them, and a deleter would have seen them as unused."""
    bed = ObjectId()
    doc = {'_id': ObjectId(), 'tarfile': None,
           'runs': {'tarfile': [{'Sample_name': 'tarfile', 'Feature BED file': bed}]}}
    assert list(version_file_ids(doc)) == [bed]
    assert [file_id for file_id, _s, _k in iter_backlinks(doc)] == [bed]


# ---------------------------------------------------------------------------
# Writers: each is the one pymongo call it replaced, until the move
# ---------------------------------------------------------------------------

class _Recording:
    def __init__(self):
        self.calls = []

    def update_one(self, query, update):
        self.calls.append(('update_one', query, update))
        return 'result'

    def insert_one(self, doc):
        self.calls.append(('insert_one', doc))
        return 'inserted'


def test_save_rows_is_one_update_with_its_derived_fields():
    collection = _Recording()
    query = {'_id': ObjectId()}
    new_rows = {'sample_1': [{'Sample_name': 'S1'}]}

    assert project_samples.save_rows(
        collection, query, new_rows, set_fields={'Oncogenes': ['MYC']},
        unset_fields=('metadata_stored',)) == 'result'

    assert collection.calls == [('update_one', query, {
        '$set': {'Oncogenes': ['MYC'], 'runs': new_rows},
        '$unset': {'metadata_stored': '', 'samples': ''}})]


def test_save_rows_refuses_rows_smuggled_into_the_other_fields():
    with pytest.raises(ValueError):
        project_samples.save_rows(_Recording(), {}, {}, set_fields={'runs.s.0.x': 1})


def test_update_version_passes_row_paths_and_fields_through():
    collection = _Recording()
    path = project_samples.row_path('sample_1', 0, 'Cancer_type')
    assert path == 'runs.sample_1.0.Cancer_type'

    collection.update_one = lambda query, update: (
        collection.calls.append(('update_one', query, update))
        or UpdateResult({'n': 1, 'nModified': 1}, True))

    project_samples.update_version(collection, {'_id': 1},
                                   {path: None, 'sample_data.0.x': None})

    # Only into a stored `runs`: see the next test.
    assert collection.calls == [('update_one', {'$and': [{'_id': 1}, {'runs': {'$exists': True}}]}, {
        '$set': {path: None, 'sample_data.0.x': None}, '$unset': {'samples': ''}})]


def test_a_write_without_rows_leaves_the_marker_alone():
    """Only a write of rows makes the sample documents out of date."""
    collection = _Recording()
    project_samples.update_version(collection, {'_id': 1}, {'sample_data.0.x': None})
    assert collection.calls == [('update_one', {'_id': 1}, {'$set': {'sample_data.0.x': None}})]


@pytest.mark.parametrize('path', ['samples', 'samples.revision', 'samples_revision_counter'])
def test_no_caller_writes_the_marker_itself(path):
    for set_fields, unset_fields in (({path: 1}, ()), ({}, (path,))):
        with pytest.raises(ValueError):
            project_samples.update_version(_Recording(), {}, set_fields, unset_fields)


def test_update_version_never_unsets_rows():
    """An unset row field would leave a document 'without rows' in part; the
    whole-rows case is the missing state the readers refuse."""
    for path in ('runs', 'runs.sample_1'):
        with pytest.raises(ValueError):
            project_samples.update_version(_Recording(), {}, {}, unset_fields=[path])


def test_row_paths_are_recognised_and_nothing_else_is():
    assert project_samples.is_row_path('runs')
    assert project_samples.is_row_path('runs.s.0.f')
    assert not project_samples.is_row_path('runs_backup')
    assert not project_samples.is_row_path('sample_data.0.runs')


def test_insert_version_inserts_the_document_with_its_rows():
    collection = _Recording()
    doc = project_samples.set_rows({'_id': ObjectId(), 'project_name': 'p'}, {})
    assert project_samples.insert_version(collection, doc) == 'inserted'
    assert collection.calls == [('insert_one', doc)]
    assert doc['runs'] == {}


def test_insert_version_refuses_a_document_without_rows():
    """Inserting one would create the state every reader refuses."""
    collection = _Recording()
    with pytest.raises(MissingSampleRows):
        project_samples.insert_version(collection, {'_id': ObjectId(), 'project_name': 'p'})
    assert collection.calls == []


def test_rows_that_are_not_a_mapping_still_give_up_their_files():
    """On no database (2026-12-17); if met, a file walker finds what it can,
    as the generic walk did, rather than failing or seeing nothing."""
    bed = ObjectId()
    doc = {'_id': ObjectId(), 'runs': [{'Feature BED file': bed}]}
    assert list(version_file_ids(doc)) == [bed]
    assert [file_id for file_id, _s, _k in iter_backlinks(doc)] == [bed]


# ---------------------------------------------------------------------------
# Readers converted in PR 4
# ---------------------------------------------------------------------------

def test_the_digest_still_hashes_the_rows_under_runs():
    """Every stored digest was taken with the rows under the key 'runs'.
    Recomputed here the way it was computed before the accessor: a project
    whose digest moved would read as stale to --check."""
    import hashlib
    import json
    from caper import feature_index
    from caper.visibility import normalize_visibility_field

    doc, _ids = _whole_document()
    doc.update(private='public', project_members=['b', 'a'])
    old_source = {
        'schema_version': feature_index.SCHEMA_VERSION,
        'gene_map': feature_index.gene_map_version(),
        'project_name': doc.get('project_name'),
        'visibility': normalize_visibility_field(doc.get('private')),
        'project_members': sorted(str(m) for m in (doc.get('project_members') or [])),
        'runs': doc.get('runs') or {},
        'sample_data': doc.get('sample_data') or [],
        'harmonization': feature_index.harmonization_inputs(doc),
    }
    expected = hashlib.sha1(json.dumps(old_source, sort_keys=True, default=str)
                            .encode('utf-8')).hexdigest()
    assert feature_index.project_digest(doc) == expected


def test_the_index_projection_carries_what_rows_needs():
    from caper.feature_index import INDEX_SOURCE_PROJECTION
    for field in project_samples.ROW_FIELDS:
        assert INDEX_SOURCE_PROJECTION.get(field) == 1


def test_the_empty_coamp_summary_is_the_summary_of_no_rows():
    from caper.feature_index import coamp_summary_for_project, coamp_summary_of_rows
    assert coamp_summary_of_rows({}) == {
        'reference_genome': 'Unknown', 'sample_count': 0, 'ecdna_sample_count': 0}
    assert coamp_summary_for_project(_tombstone()) == coamp_summary_of_rows({})
    with pytest.raises(MissingSampleRows):
        coamp_summary_for_project({'_id': ObjectId()})


def test_the_admin_audit_reports_rows_it_was_not_given_as_missing():
    """Its callers may project the rows away; a confident 0 would be wrong."""
    from caper.views_admin import _run_audit_checks
    entry = {'sample_count': 3}
    without = _run_audit_checks({'_id': ObjectId()}, entry)
    with_rows = _run_audit_checks({'_id': ObjectId(), 'runs': {'a': [], 'b': [], 'c': []}}, entry)
    count = lambda result: next(c for c in result['checks'] if c['field'] == 'Sample Count')
    assert count(without)['missing']
    assert count(with_rows)['match']


def test_the_admin_audit_reports_a_tombstones_sample_count_as_missing():
    """Its payload was purged on purpose; 0 against the log's count would be
    a mismatch that means nothing."""
    from caper.views_admin import _run_audit_checks
    result = _run_audit_checks(_tombstone(), {'sample_count': 3})
    count = next(c for c in result['checks'] if c['field'] == 'Sample Count')
    assert count['missing'] and not count['match']


def test_a_graph_is_not_drawn_without_a_project_deleted_since_selection(monkeypatch):
    from caper import views
    monkeypatch.setattr(views, 'get_one_project', lambda name: _tombstone())
    with pytest.raises(LookupError):
        views.concat_projects(['gone'])
