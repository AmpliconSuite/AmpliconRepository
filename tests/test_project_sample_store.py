"""The sample documents (#735): saved whole, read whole or refused, removed with
their version.

Against the local MongoDB, in a scratch projects collection, which has a sample
collection of its own.
"""

import datetime
import itertools
import threading
import uuid

import bson
import pytest
from bson import ObjectId
from pymongo.errors import AutoReconnect

from caper import project_sample_build as build
from caper import project_sample_store as store
from caper import project_samples
from caper.gridfs_backlinks import iter_backlinks
from caper.project_status import LIVE, SUPERSEDED, status_flags
from caper.project_samples import (
    BOTH, ONLY_RUNS, SAMPLES, MissingSampleRows, RowsDiffer, SaveConflict,
)

pytestmark = pytest.mark.integration

YEAR = datetime.timedelta(days=365)


@pytest.fixture(autouse=True)
def mode(monkeypatch):
    """Sets the shape in use; tests start in sample mode."""
    def use(value):
        monkeypatch.setattr(project_samples, 'MODE', value)
    use(SAMPLES)
    # The suite's own check of every save (conftest) reads the version after
    # it; here other things happen to it in between.
    for name in ('save', 'insert_version'):
        monkeypatch.setattr(store, name, getattr(getattr(store, name), 'unchecked', getattr(store, name)))
    return use


@pytest.fixture
def projects(monkeypatch):
    from caper.utils import db_handle_primary
    collection = db_handle_primary['test_sample_store_%s' % uuid.uuid4().hex[:8]]
    store.ensure_indexes(collection)
    monkeypatch.setattr(project_samples, '_projects', lambda primary=False: collection)
    try:
        yield collection
    finally:
        store.samples_of(collection).drop()
        collection.drop()


def _rows(tag, samples=4):
    """Rows whose every feature carries *tag*, so a mixture of two saves shows."""
    return {f'sample_{i}': [{'Sample_name': f'S{i}', 'Feature_ID': f'S{i}_{n}', 'tag': tag,
                             'Feature BED file': ObjectId()} for n in range(i % 3)]
            for i in range(samples, 0, -1)}


def _document(sample_rows, **extra):
    return {'_id': ObjectId(), 'project_name': 'p', 'date': '2026-12-18', 'tarfile': ObjectId(),
            **status_flags(LIVE), 'runs': sample_rows, **extra}


def _new(projects, sample_rows=None, **extra):
    doc = _document(_rows('first') if sample_rows is None else sample_rows, **extra)
    project_samples.insert_version(projects, doc)
    return doc['_id']


def _load(projects, project_id):
    return projects.find_one({'_id': project_id}, {'runs': 0})


def _revisions(projects, project_id):
    return sorted(store.samples_of(projects).distinct('revision', {'project_id': project_id}))


def _complete(projects, project_id, sample_rows):
    """The version reads as exactly *sample_rows*, in both shapes."""
    assert project_samples.rows(_load(projects, project_id)) == sample_rows
    assert list(project_samples.rows(_load(projects, project_id))) == list(sample_rows)
    assert build.compare(projects, project_id) == (build.SAME, [])


# ---------------------------------------------------------------------------
# Saving and reading
# ---------------------------------------------------------------------------

def test_a_new_version_is_readable_from_its_samples_alone(projects):
    sample_rows = _rows('first')
    project_id = _new(projects, sample_rows)
    _complete(projects, project_id, sample_rows)
    marker = _load(projects, project_id)['samples']
    assert marker == {'format': 1, 'revision': 1, 'sample_count': 4,
                      'feature_count': sum(map(len, sample_rows.values()))}


def test_counts_come_from_the_marker_without_reading_a_sample(projects, monkeypatch):
    project_id = _new(projects)
    doc = _load(projects, project_id)
    monkeypatch.setattr(store, 'read_samples', lambda *a, **k: pytest.fail('read the samples'))
    assert project_samples.sample_count(doc) == 4
    assert project_samples.feature_count(doc) == 4
    assert project_samples.is_empty(doc) is False


def test_a_save_replaces_the_set_and_its_derived_fields_together(projects):
    project_id = _new(projects, metadata_stored='Yes')
    second = _rows('second', samples=2)
    result = project_samples.save_rows(projects, {'_id': project_id}, second,
                                       set_fields={'Oncogenes': ['MYC']},
                                       unset_fields=('metadata_stored',))
    assert result.matched_count == 1
    _complete(projects, project_id, second)
    doc = _load(projects, project_id)
    assert doc['Oncogenes'] == ['MYC'] and 'metadata_stored' not in doc
    # The one before stays for a page about to read it, until the next save.
    assert _revisions(projects, project_id) == [1, 2]
    third = _rows('third')
    project_samples.save_rows(projects, {'_id': project_id}, third)
    assert _revisions(projects, project_id) == [2, 3]
    _complete(projects, project_id, third)


def test_a_version_emptied_of_samples_is_empty_and_not_missing(projects):
    project_id = _new(projects)
    project_samples.save_rows(projects, {'_id': project_id}, {})
    assert project_samples.rows(_load(projects, project_id)) == {}
    assert project_samples.is_empty(_load(projects, project_id))
    assert _revisions(projects, project_id) == [1]


def test_single_fields_are_written_through_a_whole_save(projects):
    project_id = _new(projects)
    path = project_samples.row_path('sample_2', 1, 'tag')
    project_samples.update_version(projects, {'_id': project_id},
                                   {path: None, 'description': 'd'})
    doc = _load(projects, project_id)
    tags = [row['tag'] for row in project_samples.rows(doc)['sample_2']]
    assert tags == ['first', None] and doc['description'] == 'd'
    assert build.compare(projects, project_id) == (build.SAME, [])


def test_a_save_whose_query_selects_nothing_writes_nothing(projects):
    project_id = _new(projects)
    result = project_samples.save_rows(projects, {'_id': project_id, 'date': 'another'}, {})
    assert result.matched_count == 0
    assert _revisions(projects, project_id) == [1]


def test_rows_in_memory_win_over_the_stored_ones(projects):
    doc = project_samples.set_rows(_load(projects, _new(projects)), {'a': [{}], 'b': []})
    assert project_samples.rows(doc) == {'a': [{}], 'b': []}
    assert project_samples.sample_count(doc) == 2
    assert project_samples.feature_count(doc) == 1


def test_rows_cut_to_some_fields_are_never_taken_for_the_whole(projects, mode):
    sample_rows = {'b': [{'n': 1, 'm': 2}, {'m': 3}], 'a': [], 'c': [{'n': 4, 'x y': 5, 'm': 6}]}
    project_id = _new(projects, sample_rows)
    doc = projects.find_one({'_id': project_id}, {'runs': 0})
    cut = project_samples.rows_cut_to(doc, ('n', 'x y'))
    assert list(cut.items()) == [('b', [{'n': 1}, {}]), ('a', []), ('c', [{'n': 4, 'x y': 5}])]
    assert 'runs' not in doc
    assert project_samples.rows(doc) == sample_rows
    # Whole rows already at hand are given as they are, and so are those of `runs`.
    assert project_samples.rows_cut_to(doc, ('n',)) is project_samples.rows(doc)
    for value in (ONLY_RUNS, BOTH):
        mode(value)
        doc = projects.find_one({'_id': project_id})
        assert project_samples.rows_cut_to(doc, ('n',)) == sample_rows


def test_rows_cut_to_some_fields_are_refused_if_incomplete(projects):
    doc = _load(projects, _new(projects, _rows('one')))
    store.samples_of(projects).delete_one({'project_id': doc['_id']})
    with pytest.raises(MissingSampleRows):
        project_samples.rows_cut_to(doc, ('tag',))


@pytest.mark.parametrize('value', [ONLY_RUNS, BOTH, SAMPLES])
def test_chosen_samples_come_whole_and_in_stored_order(projects, mode, value):
    sample_rows = {'b': [{'Sample_name': 'X', 'n': 1}, {'Sample_name': 'Y', 'n': 2}],
                   'a': [{'Sample name': 'X', 'n': 3}], 'c': [], 'd': [{'Sample_name': 'Z'}]}
    doc = projects.find_one({'_id': _new(projects, sample_rows)})
    mode(value)
    if value == SAMPLES:
        del doc['runs']

    def choose(key, features):
        return any('X' in (row.get('Sample_name'), row.get('Sample name')) for row in features)
    chosen = project_samples.rows_chosen(doc, ('Sample_name', 'Sample name'), choose)
    assert list(chosen.items()) == [('b', sample_rows['b']), ('a', sample_rows['a'])]
    assert project_samples.rows_chosen(doc, ('n',), lambda key, features: key == 'c') == {'c': []}
    assert project_samples.rows_chosen(doc, ('n',), lambda key, features: False) == {}


@pytest.mark.parametrize('value', [ONLY_RUNS, BOTH, SAMPLES])
def test_whether_any_row_has_a_field(projects, mode, value):
    doc = projects.find_one({'_id': _new(projects, {'a': [], 'b': [{'n': 1}, {'empty': None}]})})
    empty = projects.find_one({'_id': _new(projects, {})})
    mode(value)
    if value == SAMPLES:
        del doc['runs'], empty['runs']
    assert project_samples.any_row_has(doc, 'n') is True
    assert project_samples.any_row_has(doc, 'empty') is True, 'present, though None'
    assert project_samples.any_row_has(doc, 'other') is False
    assert project_samples.any_row_has(empty, 'n') is False


def test_chosen_samples_are_read_again_if_their_revision_goes_meanwhile(projects, monkeypatch):
    project_id = _new(projects)
    held, third, ran = _load(projects, project_id), _rows('third'), []

    def choose(key, features):
        if not ran:
            ran.append(True)
            for new_rows in (_rows('second'), third):
                project_samples.save_rows(projects, {'_id': project_id}, new_rows)
        return key == 'sample_2'
    assert project_samples.rows_chosen(held, ('tag',), choose) == {'sample_2': third['sample_2']}


# ---------------------------------------------------------------------------
# Missing is never empty
# ---------------------------------------------------------------------------

def test_a_set_that_is_not_all_there_raises(projects):
    project_id = _new(projects)
    store.samples_of(projects).delete_one({'project_id': project_id, 'run_key': 'sample_3'})
    readers = [
        lambda doc: project_samples.rows(doc),
        lambda doc: project_samples.version_file_ids(doc),
        lambda doc: iter_backlinks(doc),
        lambda doc: project_samples.samples_named(projects, {'_id': project_id}, ['S1']),
        lambda doc: project_samples.sample_index_and_match(projects, {'_id': project_id}, 'S1'),
        lambda doc: project_samples.rows_chosen(doc, ('tag',), lambda key, rows: False),
        lambda doc: project_samples.any_row_has(doc, 'no such field'),
        lambda doc: list(project_samples.row_fields_by_sample(
            projects, {'_id': project_id}, {'f': 'tag'})),
    ]
    for read in readers:
        with pytest.raises(MissingSampleRows):
            read(_load(projects, project_id))


def test_a_document_held_across_a_save_reads_the_rows_it_was_loaded_with(projects):
    """With its own description, members and visibility, which changed in the
    same save."""
    first = _rows('first')
    project_id = _new(projects, first)
    held = _load(projects, project_id)
    project_samples.save_rows(projects, {'_id': project_id}, _rows('second'))
    assert project_samples.rows(held) == first


def test_held_across_two_saves_it_reads_the_current_rows(projects):
    """Its own revision is gone; the marker is read again."""
    project_id = _new(projects)
    held, third = _load(projects, project_id), _rows('third')
    for new_rows in (_rows('second'), third):
        project_samples.save_rows(projects, {'_id': project_id}, new_rows)
    assert project_samples.rows(held) == third


def test_a_file_decision_is_about_the_rows_stored_now(projects):
    """Not those a document read before a save: a purge list made from them
    would miss the files the save added."""
    project_id = _new(projects, {'a': [{'Sample_name': 'A'}]})
    held, file_id = _load(projects, project_id), ObjectId()
    assert not any('Feature BED file' in row for row in project_samples.rows(held)['a'])
    project_samples.save_rows(projects, {'_id': project_id},
                              {'a': [{'Sample_name': 'A', 'Feature BED file': file_id}]})
    assert file_id in set(project_samples.version_file_ids(held))
    assert file_id in {found for found, _s, _k in iter_backlinks(held)}
    assert project_samples.with_rows(held)['runs']['a'][0]['Feature BED file'] == file_id


def test_an_edit_of_a_project_loaded_before_a_save_is_refused_however_late_it_read_its_rows(projects):
    """Newer rows with the older description, members and visibility."""
    project_id = _new(projects)
    held = _load(projects, project_id)
    for tag in ('second', 'third'):
        project_samples.save_rows(projects, {'_id': project_id}, _rows(tag))
    newer = project_samples.rows(held)
    assert newer['sample_2'][0]['tag'] == 'third'
    with pytest.raises(SaveConflict):
        project_samples.save_rows(projects, {'_id': project_id}, newer, read_from_doc=held)


def test_a_walker_handed_a_version_emptied_since_sees_no_rows(projects):
    project_id = _new(projects)
    held = _load(projects, project_id)
    assert project_samples.rows(held)
    project_samples.save_rows(projects, {'_id': project_id}, {})
    for _ in range(2):
        assert project_samples.with_rows(held)['runs'] == {}


def test_a_walker_can_be_handed_a_saved_version_twice(projects):
    project_id, second = _new(projects), _rows('second')
    held = _load(projects, project_id)
    project_samples.rows(held)
    project_samples.save_rows(projects, {'_id': project_id}, second)
    for _ in range(2):
        assert project_samples.with_rows(held)['runs'] == second


def test_a_single_field_is_repaired_beside_the_collection_given(projects, monkeypatch):
    """A copy of the site's database holds the same ids; the site's rows must
    not end up in it."""
    other = projects.database[projects.name + '_site']
    project_id = _new(projects, {'a': [{'tag': 'copy'}]})
    try:
        project_samples.insert_version(other, {**_document({'a': [{'tag': 'site'}]}),
                                               '_id': project_id})
        monkeypatch.setattr(project_samples, '_projects', lambda primary=False: other)
        project_samples.update_version(projects, {'_id': project_id},
                                       {project_samples.row_path('a', 0, 'n'): 1})
        assert projects.find_one({'_id': project_id})['runs'] == {'a': [{'tag': 'copy', 'n': 1}]}
    finally:
        store.samples_of(other).drop()
        other.drop()


@pytest.mark.parametrize('change', [
    {'$set': {'features': []}}, {'$push': {'features': {'extra': 1}}}])
def test_a_sample_with_the_wrong_number_of_rows_raises(projects, change):
    project_id = _new(projects)
    store.samples_of(projects).update_one({'project_id': project_id, 'run_key': 'sample_2'}, change)
    with pytest.raises(MissingSampleRows):
        project_samples.rows(_load(projects, project_id))
    with pytest.raises(MissingSampleRows):
        project_samples.rows_chosen(_load(projects, project_id), ('tag',), lambda key, rows: False)


def test_rows_once_read_do_not_change_under_their_reader(projects):
    """A delete counts the version out of the statistics after removing it."""
    project_id = _new(projects)
    held = _load(projects, project_id)
    before = dict(project_samples.rows(held))
    project_samples.delete_version(projects, {'_id': project_id})
    assert project_samples.rows(held) == before


@pytest.mark.parametrize('how', ['deleted', 'tombstone'])
def test_a_version_deleted_since_it_was_loaded_raises(projects, how):
    """Not {}: a second delete of the same version would record that there is
    nothing left to purge, over the first one's list."""
    project_id = _new(projects)
    held = _load(projects, project_id)
    if how == 'deleted':
        project_samples.delete_version(projects, {'_id': project_id})
    else:
        project_samples.replace_with_tombstone(projects, project_id, _tombstone(project_id))
    with pytest.raises(MissingSampleRows):
        project_samples.rows(held)


def test_a_version_not_converted_is_read_from_runs(projects):
    sample_rows = _rows('old')
    doc = _document(sample_rows)
    projects.insert_one(doc)
    assert project_samples.rows(projects.find_one({'_id': doc['_id']})) == sample_rows
    # Loaded the way pages load it, without `runs`.
    assert project_samples.rows(_load(projects, doc['_id'])) == sample_rows
    assert project_samples.samples_named(projects, {'_id': doc['_id']}, ['S1']) == [
        ('sample_1', sample_rows['sample_1'])]


# ---------------------------------------------------------------------------
# Interrupted saves
# ---------------------------------------------------------------------------

class _Failing:
    """A collection that fails one method, before or after doing it."""

    def __init__(self, real, method, after=False, error=AutoReconnect):
        self._real, self._method, self._after, self._error = real, method, after, error

    def __getattr__(self, name):
        real = getattr(self._real, name)
        if name != self._method:
            return real

        def fail(*args, **kwargs):
            if self._after:
                real(*args, **kwargs)
            raise self._error('the connection dropped')
        return fail

    def with_options(self, **_):
        return self


def _save_through(monkeypatch, projects, project_id, new_rows, samples=None, through=None):
    if samples is not None:
        monkeypatch.setattr(store, 'samples_of', lambda _p: samples)
    try:
        project_samples.save_rows(through or projects, {'_id': project_id}, new_rows)
    finally:
        monkeypatch.undo()
        monkeypatch.setattr(project_samples, 'MODE', SAMPLES)
        monkeypatch.setattr(project_samples, '_projects', lambda primary=False: projects)


@pytest.mark.parametrize('after', [False, True])
def test_failing_while_the_samples_are_written_leaves_the_old_set(projects, monkeypatch, after):
    first = _rows('first')
    project_id = _new(projects, first)
    samples = _Failing(store.samples_of(projects), 'insert_many', after)
    with pytest.raises(AutoReconnect):
        _save_through(monkeypatch, projects, project_id, _rows('second'), samples=samples)
    _complete(projects, project_id, first)
    assert _revisions(projects, project_id) == [1]


def test_a_short_count_stops_the_save_before_the_switch(projects, monkeypatch):
    first = _rows('first')
    project_id = _new(projects, first)

    class Losing(_Failing):
        def insert_many(self, documents, **kwargs):
            return self._real.insert_many(documents[:-1], **kwargs)

    samples = Losing(store.samples_of(projects), None)
    with pytest.raises(MissingSampleRows):
        _save_through(monkeypatch, projects, project_id, _rows('second'), samples=samples)
    _complete(projects, project_id, first)
    assert _revisions(projects, project_id) == [1]


@pytest.mark.parametrize('switched', [False, True])
def test_a_switch_with_no_answer_is_never_guessed_at(projects, monkeypatch, switched):
    """The update may or may not have been made, or may still be. Whichever it
    was, the set the marker names is there, and the other is swept up later."""
    first, second = _rows('first'), _rows('second')
    project_id = _new(projects, first)
    with pytest.raises(AutoReconnect):
        _save_through(monkeypatch, projects, project_id, second,
                      through=_Failing(projects, 'update_one', after=switched))
    _complete(projects, project_id, second if switched else first)
    assert _revisions(projects, project_id) == [1, 2]

    # Either way the next save is a clean one, and takes the leftovers with it.
    third = _rows('third')
    project_samples.save_rows(projects, {'_id': project_id}, third)
    _complete(projects, project_id, third)
    assert _revisions(projects, project_id) == ([2, 3] if switched else [1, 2, 3])
    store.sweep(projects)
    assert _revisions(projects, project_id) == [3]


def test_a_failed_clean_up_does_not_fail_the_save(projects, monkeypatch):
    project_id = _new(projects)
    second = _rows('second')
    _save_through(monkeypatch, projects, project_id, second,
                  samples=_Failing(store.samples_of(projects), 'delete_many'))
    _complete(projects, project_id, second)
    assert _revisions(projects, project_id) == [1, 2]
    assert store.sweep(projects) == 4, 'a superseded set needs no waiting period at a start'
    _complete(projects, project_id, second)


def test_an_insert_refused_for_its_id_leaves_the_existing_version_alone(projects):
    first = {'a': [{'Sample_name': 'A'}]}
    project_id = _new(projects, first)
    with pytest.raises(Exception):
        project_samples.insert_version(projects, {**_document({'b': []}), '_id': project_id})
    _complete(projects, project_id, first)


# ---------------------------------------------------------------------------
# Competing saves
# ---------------------------------------------------------------------------

def _save_during(monkeypatch, project_id, projects, inner):
    """Run *inner* once, between another save's samples and its switch."""
    real = store._write_revision
    ran = []

    def write(*args):
        written = real(*args)
        if not ran:
            ran.append(True)
            inner()
        return written
    monkeypatch.setattr(store, '_write_revision', write)


def test_an_edit_of_rows_another_save_replaced_is_refused(projects, monkeypatch):
    """Whether the other finished before this one was sent, or during it."""
    project_id = _new(projects)
    edited = _load(projects, project_id)
    project_samples.rows(edited)

    def edit(what, read_from_doc=None):
        return project_samples.save_rows(projects, {'_id': project_id}, _rows(what),
                                         set_fields={'description': what},
                                         read_from_doc=read_from_doc)
    edit('before')
    with pytest.raises(SaveConflict):
        edit('late', read_from_doc=edited)
    _complete(projects, project_id, _rows_like(projects, project_id, 'before'))

    edited = _load(projects, project_id)
    _save_during(monkeypatch, project_id, projects, lambda: edit('during'))
    with pytest.raises(SaveConflict):
        edit('late', read_from_doc=edited)
    _complete(projects, project_id, _rows_like(projects, project_id, 'during'))
    assert _load(projects, project_id)['description'] == 'during'


def _rows_like(projects, project_id, tag):
    """The stored rows, after checking they are all of one save."""
    found = project_samples.rows(projects.find_one({'_id': project_id}))
    assert {row['tag'] for features in found.values() for row in features} == {tag}
    return found


def test_an_edit_of_the_rows_stored_now_goes_through(projects, mode):
    for value in (BOTH, SAMPLES):
        mode(value)
        project_id = _new(projects)
        for tag in ('second', 'third'):
            doc = projects.find_one({'_id': project_id}, project_samples.WITHOUT_ROWS
                                    if value == SAMPLES else None)
            project_samples.save_rows(projects, {'_id': project_id}, _rows(tag), read_from_doc=doc)
            _rows_like(projects, project_id, tag)


@pytest.mark.parametrize('from_the_start', [True, False])
def test_rows_that_owe_nothing_to_the_stored_ones_are_saved_again(projects, monkeypatch, from_the_start):
    """An upload: refused, it would throw away the files it has just stored.
    Overtaken before its samples are counted, or after."""
    project_id, upload = _new(projects), _rows('upload')
    real, ran = store.samples_of(projects), []

    def overtake():
        for tag in ('other', 'another'):
            project_samples.save_rows(projects, {'_id': project_id}, _rows(tag))

    class Overtaken(_Failing):
        def insert_many(self, documents, **kwargs):
            result = self._real.insert_many(documents, **kwargs)
            if not ran:
                ran.append(True)
                overtake()
            return result
    if from_the_start:
        monkeypatch.setattr(store, 'samples_of', lambda _p: Overtaken(real, None))
    else:
        _save_during(monkeypatch, project_id, projects, overtake)
    project_samples.save_rows(projects, {'_id': project_id}, upload, set_fields={'FINISHED?': True})
    monkeypatch.setattr(store, 'samples_of', lambda _p: real)
    _complete(projects, project_id, upload)
    assert _load(projects, project_id)['FINISHED?'] is True


def test_an_upload_finishing_during_the_build_is_kept(projects, monkeypatch):
    """The build gets there first; the upload's rows must still go in."""
    project_id, upload = _old_version(projects, {}), _rows('upload')
    _save_during(monkeypatch, project_id, projects,
                 lambda: build.convert(projects, project_id))
    project_samples.save_rows(projects, {'_id': project_id}, upload)
    _complete(projects, project_id, upload)


def test_a_revision_already_cleaned_up_cannot_come_back(projects, monkeypatch, mode):
    """Overtaken by a save that is then followed by one in the default mode,
    which takes the marker away: no marker again, as when this one began."""
    project_id, late = _old_version(projects), _rows('late')

    def meanwhile():
        project_samples.save_rows(projects, {'_id': project_id}, _rows('other'))
        project_samples.save_rows(projects, {'_id': project_id}, _rows('another'))
        mode(ONLY_RUNS)
        project_samples.save_rows(projects, {'_id': project_id}, _rows('default'))
        mode(SAMPLES)
    _save_during(monkeypatch, project_id, projects, meanwhile)
    project_samples.save_rows(projects, {'_id': project_id}, late)
    _complete(projects, project_id, late)


def test_a_swept_revision_cannot_be_switched_to(projects, monkeypatch):
    """A save held up for longer than the sweep waits, then let go."""
    project_id, late = _new(projects), _rows('late')
    in_a_year = datetime.datetime.now(datetime.timezone.utc) + YEAR

    def swept():
        assert _revisions(projects, project_id) == [1, 2]
        store.sweep(projects, now=in_a_year)
        assert _revisions(projects, project_id) == [1]
    _save_during(monkeypatch, project_id, projects, swept)
    project_samples.save_rows(projects, {'_id': project_id}, late)
    _complete(projects, project_id, late)


@pytest.mark.parametrize('an_edit', [True, False])
@pytest.mark.parametrize('when', ['before', 'during'])
def test_nothing_is_saved_into_a_tombstone(projects, monkeypatch, when, an_edit):
    project_id = _new(projects)
    edited, tombstone = _load(projects, project_id), _tombstone(project_id)
    project_samples.rows(edited)

    def delete():
        project_samples.replace_with_tombstone(projects, project_id, tombstone)
    if when == 'before':
        delete()
    else:
        _save_during(monkeypatch, project_id, projects, delete)
    with pytest.raises(SaveConflict):
        project_samples.save_rows(projects, {'_id': project_id}, _rows('late'),
                                  read_from_doc=edited if an_edit else None)
    assert projects.find_one({'_id': project_id}) == tombstone
    assert _revisions(projects, project_id) == []


@pytest.mark.parametrize('an_edit', [True, False])
def test_an_empty_save_of_a_version_deleted_meanwhile_is_refused_too(projects, an_edit):
    """Only an edit that began with the tombstone may change it."""
    project_id = _new(projects)
    live, tombstone = _load(projects, project_id), _tombstone(project_id)
    project_samples.replace_with_tombstone(projects, project_id, tombstone)
    with pytest.raises(SaveConflict):
        project_samples.save_rows(projects, {'_id': project_id}, {}, set_fields={'description': 'x'},
                                  read_from_doc=live if an_edit else None)
    assert projects.find_one({'_id': project_id}) == tombstone


def test_a_version_deleted_during_its_build_stays_deleted(projects, monkeypatch):
    project_id = _old_version(projects)
    tombstone = {**_tombstone(project_id), 'date': '2026-12-18'}
    _save_during(monkeypatch, project_id, projects, lambda:
                 project_samples.replace_with_tombstone(projects, project_id, tombstone))
    assert build.convert(projects, project_id) == build.NO_ROWS
    assert projects.find_one({'_id': project_id}) == tombstone
    assert _revisions(projects, project_id) == []


def test_an_emptied_projects_own_fields_can_still_be_edited(projects):
    """Its page offers the edit form. There are no rows, so no marker either."""
    project_id = _new(projects)
    project_samples.replace_with_tombstone(projects, project_id, _tombstone(project_id))
    doc = _load(projects, project_id)
    result = project_samples.save_rows(projects, {'_id': project_id}, {},
                                       set_fields={'description': 'new'}, read_from_doc=doc)
    assert result.matched_count == 1
    doc = projects.find_one({'_id': project_id})
    assert doc['description'] == 'new' and 'samples' not in doc
    assert build.compare(projects, project_id) == (build.NO_ROWS, [])


def test_a_save_of_a_version_deleted_meanwhile_leaves_nothing(projects, monkeypatch):
    project_id = _new(projects)
    _save_during(monkeypatch, project_id, projects,
                 lambda: project_samples.delete_version(projects, {'_id': project_id}))
    result = project_samples.save_rows(projects, {'_id': project_id}, _rows('second'))
    assert result.matched_count == 0
    assert _revisions(projects, project_id) == []


def test_clean_up_spares_a_save_that_switched_after_this_one(projects, monkeypatch):
    """Why clean-up removes what is below a revision and not "the rest"."""
    project_id = _new(projects)
    later = _rows('later')
    real, ran = store._discard, []

    def discard(samples, query, what):
        if not ran:
            ran.append(True)
            project_samples.save_rows(projects, {'_id': project_id}, later)
        return real(samples, query, what)
    monkeypatch.setattr(store, '_discard', discard)
    project_samples.save_rows(projects, {'_id': project_id}, _rows('second'))
    _complete(projects, project_id, later)


def test_readers_never_see_a_mixture(projects):
    """Writers and readers at once: every read is one save's rows, whole."""
    project_id = _new(projects, _rows(0, samples=40))
    stop, problems, reads, saves = threading.Event(), [], itertools.count(), itertools.count()
    tags = itertools.count(1)

    def write():
        while not stop.is_set():
            try:
                project_samples.save_rows(projects, {'_id': project_id},
                                          _rows(next(tags), samples=40))
                next(saves)
            except SaveConflict:
                pass
            except Exception as error:
                problems.append(repr(error))

    def read():
        while not stop.is_set():
            try:
                found = project_samples.rows(_load(projects, project_id))
                seen = {row['tag'] for features in found.values() for row in features}
                if len(found) != 40 or len(seen) != 1:
                    problems.append(f'{len(found)} samples from saves {seen}')
                next(reads)
            except MissingSampleRows:
                # Refused, after three sets in a row went while it read them:
                # only under writers that never pause. Not a wrong answer.
                next(refused)
            except Exception as error:
                problems.append(repr(error))

    refused = itertools.count()
    threads = [threading.Thread(target=t) for t in (write, write, read, read, read)]
    for thread in threads:
        thread.start()
    stop.wait(3)
    stop.set()
    for thread in threads:
        thread.join(30)
    assert not problems, problems[:5]
    reads, saves, refused = next(reads), next(saves), next(refused)
    assert reads > 20 and saves > 5, (reads, saves)
    assert refused < reads / 4, (reads, refused)
    assert build.compare(projects, project_id)[0] == build.SAME
    store.sweep(projects)
    assert len(_revisions(projects, project_id)) == 1


# ---------------------------------------------------------------------------
# Deleting
# ---------------------------------------------------------------------------

def _tombstone(project_id):
    return {'_id': project_id, 'project_name': 'p', **status_flags(SUPERSEDED),
            'version_deleted_from_history': True, 'payload_purged': True}


def test_a_tombstone_takes_the_samples_and_only_its_own(projects):
    gone, kept = _new(projects), _new(projects)
    project_samples.replace_with_tombstone(projects, gone, _tombstone(gone))
    assert _revisions(projects, gone) == []
    assert project_samples.rows(_load(projects, gone)) == {}
    assert build.compare(projects, gone) == (build.NO_ROWS, [])
    assert build.compare(projects, kept) == (build.SAME, [])


def test_a_conditional_delete_that_does_not_hold_removes_nothing(projects):
    project_id = _new(projects)
    result = project_samples.delete_version(projects, {'_id': project_id, 'date': 'another'})
    assert result.deleted_count == 0
    assert build.compare(projects, project_id) == (build.SAME, [])


@pytest.mark.parametrize('value', [ONLY_RUNS, BOTH, SAMPLES])
def test_samples_go_with_their_version_in_every_mode(projects, mode, value):
    """Also in the default mode: after switching back, they are still there."""
    project_id = _new(projects)
    mode(value)
    project_samples.delete_version(projects, {'_id': project_id})
    assert _revisions(projects, project_id) == []


def test_the_document_goes_before_its_samples(projects, monkeypatch):
    """Interrupted in between, the leftovers belong to nothing and are swept."""
    project_id = _new(projects)
    monkeypatch.setattr(store, 'samples_of', lambda _p, real=store.samples_of(projects):
                        _Failing(real, 'delete_many'))
    project_samples.delete_version(projects, {'_id': project_id})
    monkeypatch.undo()
    assert projects.find_one({'_id': project_id}) is None
    assert _revisions(projects, project_id) == [1]
    mine = [left for left in store.leftovers(projects, min_age=datetime.timedelta(0),
                                             now=datetime.datetime.now(datetime.timezone.utc) + YEAR)
            if left[0] == project_id]
    assert mine == [(project_id, 1, 'its version is gone')]


# ---------------------------------------------------------------------------
# Which files are in use
# ---------------------------------------------------------------------------

def test_the_files_are_the_same_from_either_shape(projects, mode):
    project_id = _new(projects)
    whole = projects.find_one({'_id': project_id})
    mode(ONLY_RUNS)
    expected = set(project_samples.version_file_ids(dict(whole)))
    assert len(expected) == 5                 # four features and the archive
    mode(SAMPLES)
    assert set(project_samples.version_file_ids(whole)) == expected
    assert set(project_samples.version_file_ids(_load(projects, project_id))) == expected
    assert {file_id for file_id, _s, _k in iter_backlinks(_load(projects, project_id))} == expected


@pytest.mark.parametrize('loaded_with_runs', [False, True])
@pytest.mark.parametrize('reader', [project_samples.version_file_ids, iter_backlinks,
                                    project_samples.with_rows])
def test_shapes_that_name_different_files_stop_a_deleter(projects, reader, loaded_with_runs):
    """Whichever shape lost one: here `runs` was changed without a save."""
    project_id = _new(projects)
    projects.update_one({'_id': project_id},
                        {'$set': {'runs.sample_1.0.Feature BED file': ObjectId()}})
    doc = projects.find_one({'_id': project_id}) if loaded_with_runs else _load(projects, project_id)
    with pytest.raises(RowsDiffer):
        reader(doc)


def test_without_runs_the_samples_answer_alone(projects):
    """The last step: `runs` removed from the documents."""
    project_id = _new(projects)
    expected = set(project_samples.version_file_ids(_load(projects, project_id)))
    projects.update_one({'_id': project_id}, {'$unset': {'runs': ''}})
    assert set(project_samples.version_file_ids(projects.find_one({'_id': project_id}))) == expected


# ---------------------------------------------------------------------------
# Switching modes
# ---------------------------------------------------------------------------

def test_building_mode_writes_both_and_reads_runs(projects, mode, monkeypatch):
    mode(BOTH)
    project_id = _new(projects)
    second = _rows('second')
    project_samples.save_rows(projects, {'_id': project_id}, second)
    monkeypatch.setattr(store, 'read_samples', lambda *a, **k: pytest.fail('read the samples'))
    assert project_samples.rows(projects.find_one({'_id': project_id})) == second
    monkeypatch.undo()
    assert build.compare(projects, project_id) == (build.SAME, [])


def test_a_save_in_the_default_mode_takes_the_marker_away(projects, mode):
    """Otherwise the samples, now out of date, would be read after switching on
    again."""
    project_id = _new(projects)
    second = _rows('second')
    mode(ONLY_RUNS)
    project_samples.save_rows(projects, {'_id': project_id}, second)
    mode(SAMPLES)
    assert 'samples' not in _load(projects, project_id)
    assert project_samples.rows(_load(projects, project_id)) == second
    assert build.convert(projects, project_id) == build.CONVERTED
    _complete(projects, project_id, second)
    store.sweep(projects)
    assert len(_revisions(projects, project_id)) == 1


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------

def test_the_sweep_waits_for_a_set_that_may_still_be_in_progress(projects):
    project_id = _new(projects)
    store._write_revision(store.samples_of(projects), project_id, 7, _rows('unfinished'))
    now = datetime.datetime.now(datetime.timezone.utc)

    def mine(**when):
        return [left[1:] for left in store.leftovers(projects, **when) if left[0] == project_id]
    assert mine() == []
    assert mine(now=now + datetime.timedelta(hours=25)) == [(7, 'never finished')]


def test_the_sweep_never_takes_the_set_the_marker_names(projects):
    project_id = _new(projects)
    edited_tombstone = _new(projects)
    projects.update_one({'_id': edited_tombstone}, {'$set': {
        'version_deleted_from_history': True, 'payload_purged': True}})
    left = store.leftovers(projects, now=datetime.datetime.now(datetime.timezone.utc) + YEAR)
    assert not {project_id, edited_tombstone} & {entry[0] for entry in left}


# ---------------------------------------------------------------------------
# Building, comparing, undoing
# ---------------------------------------------------------------------------

def _old_version(projects, sample_rows=None, **extra):
    doc = _document(_rows('old') if sample_rows is None else sample_rows, **extra)
    projects.insert_one(doc)
    return doc['_id']


def test_a_build_copies_every_version_and_changes_nothing_else(projects):
    odd = {'r': [{'Sample_name': 7, 'n': 1.5, 'list': [1, {'a': None}], 'when': datetime.datetime(2026, 1, 2)}],
           'run1': [], 'sample_10': [{'no name': True}], 'sample_2': [{'Sample_name': None}]}
    ids = [_old_version(projects), _old_version(projects, odd), _old_version(projects, {})]
    tombstone = _tombstone(ObjectId())
    projects.insert_one(tombstone)
    before = list(build.digests(projects))

    assert [build.convert(projects, i) for i in ids] == [build.CONVERTED] * 3
    assert build.convert(projects, tombstone['_id']) == build.NO_ROWS
    assert [build.convert(projects, i) for i in ids] == [build.ALREADY] * 3

    assert [build.compare(projects, i) for i in ids] == [(build.SAME, [])] * 3
    assert list(build.digests(projects)) == before
    assert project_samples.rows(_load(projects, ids[1])) == odd


def test_a_save_during_the_build_of_a_version_wins(projects, monkeypatch):
    project_id = _old_version(projects)
    edited = _rows('edited')
    _save_during(monkeypatch, project_id, projects, lambda: project_samples.save_rows(
        projects, {'_id': project_id}, edited, set_fields={'date': '2026-12-19'}))
    assert build.convert(projects, project_id) == build.ALREADY
    _complete(projects, project_id, edited)


def test_a_dated_edit_in_the_old_shape_is_read_again(projects, monkeypatch):
    """The site should be writing both by now; if it is not, an edit stamps
    the date, and the rows read before it are not stored."""
    project_id = _old_version(projects)
    edited = _rows('edited')
    _save_during(monkeypatch, project_id, projects, lambda: projects.update_one(
        {'_id': project_id}, {'$set': {'runs': edited, 'date': '2026-12-19'}}))
    assert build.convert(projects, project_id) == build.CONVERTED
    _complete(projects, project_id, edited)


@pytest.mark.parametrize('change, says', [
    ({'$set': {'runs.sample_1.0.tag': 'changed'}}, "rows of 1 sample(s), first 'sample_1'"),
    ({'$set': {'runs.sample_1.0.extra': 1}}, "rows of 1 sample(s)"),
    ({'$set': {'runs.sample_9': []}}, 'run keys: 1 missing, 0 extra'),
    ({'$unset': {'runs.sample_3': ''}}, 'run keys: 0 missing, 1 extra'),
    ({'$set': {'runs.sample_1.0.Feature BED file': ObjectId()}}, 'files: 1 missing, 1 extra'),
    ({'$set': {'samples.feature_count': 99}}, 'marker says'),
])
def test_the_comparison_sees_every_kind_of_difference(projects, change, says):
    project_id = _new(projects)
    projects.update_one({'_id': project_id}, change)
    verdict, differ = build.compare(projects, project_id)
    assert verdict == build.DIFFERENT
    assert any(says in line for line in differ), differ


def test_the_comparison_sees_what_equal_values_hide(projects):
    """1 == True in Python, not in a query; and a set that should be empty."""
    project_id = _new(projects, {'a': [{'Sample_name': 1}]})
    samples = store.samples_of(projects)
    samples.update_one({'project_id': project_id}, {'$set': {'sample_name': True}})
    assert 'sample_name of 1 sample(s)' in build.compare(projects, project_id)[1][0]
    moved = _new(projects, {'a': []})
    samples.update_one({'project_id': moved}, {'$set': {'position': False}})
    assert 'positions are not' in build.compare(projects, moved)[1][0]
    empty = _new(projects, {})
    samples.insert_one({'project_id': empty, 'revision': 1, 'run_key': 'x', 'position': 0,
                        'sample_name': None, 'features': []})
    assert build.compare(projects, empty)[0] == build.DIFFERENT
    tombstone = _new(projects)
    projects.update_one({'_id': tombstone}, {'$set': _tombstone(tombstone)})
    assert build.compare(projects, tombstone)[0] == build.DIFFERENT


def test_the_comparison_is_about_a_document_that_held_still(projects, monkeypatch):
    project_id = _new(projects)
    real, ran = build._differences, []

    def meanwhile(*args):
        if not ran:
            ran.append(True)
            projects.update_one({'_id': project_id}, {'$set': {'runs.sample_1.0.tag': 'x'}})
        return real(*args)
    monkeypatch.setattr(build, '_differences', meanwhile)
    assert build.compare(projects, project_id)[0] == build.DIFFERENT


def test_a_scratch_copy_has_samples_of_its_own(projects):
    """The sweep takes every set without an owner: the real ones must be out of
    its reach."""
    assert store.samples_of(projects).name == f'{projects.name}_samples'
    assert store.samples_of(projects.database['projects']).name == 'project_samples'


def test_the_comparison_sees_order_and_type(projects):
    project_id = _new(projects, {'a': [{'n': 1}], 'b': []})
    for runs, says in (({'b': [], 'a': [{'n': 1}]}, 'run keys are in another order'),
                       ({'a': [{'n': 1.0}], 'b': []}, 'rows of 1 sample(s)')):
        projects.update_one({'_id': project_id}, {'$set': {'runs': runs}})
        assert says in build.compare(projects, project_id)[1][0]


def test_an_unconverted_version_is_reported_as_one(projects):
    assert build.compare(projects, _old_version(projects)) == (build.UNCONVERTED, [])


def test_an_undo_leaves_the_documents_as_they_were(projects):
    for _ in range(3):
        _old_version(projects)

    def stored():
        return [bson.encode(doc) for doc in projects.find().sort('_id', 1)]
    before = stored()
    for project_id in projects.distinct('_id'):
        build.convert(projects, project_id)
    assert stored() != before
    assert build.undo(projects) == 3
    assert stored() == before
    assert store.samples_of(projects).name not in projects.database.list_collection_names()


# ---------------------------------------------------------------------------
# Adjacent unknown amplification mode regions (#805)
# ---------------------------------------------------------------------------

def _region(amplicon=1, bed=None):
    return {'amplicon_number': amplicon, 'feature': 'unknown_1', 'parent_feature_ids': ['f'],
            'genes': [{'gene': 'CCND1', 'gene_cn': 9.0, 'truncated': None,
                       'is_canonical_oncogene': True, 'ncbi_id': None}],
            'size_bp': 1000, 'unknown_amp_mode_BED_file': bed or ObjectId()}


def _with_regions(projects, project_id, regions, sample_rows=None):
    """Save *regions* the way an upload does: with the status and the file list."""
    sample_rows = sample_rows or project_samples.rows(_load(projects, project_id))
    files = [{'Sample_name': first['Sample_name'] if (first := (sample_rows[k] or [None])[0]) else k,
              'unknown_amp_mode_BED_file': record['unknown_amp_mode_BED_file']}
             for k, records in regions.items() for record in records]
    status = {'format': 1, 'regions': sum(map(len, regions.values())),
              'samples': len(regions), 'source': 'test'}
    project_samples.save_rows(projects, {'_id': project_id}, sample_rows,
                              {project_samples.REGION_STATUS: status,
                               project_samples.REGION_FILES: files},
                              regions=regions)


def _regions(projects, project_id):
    return project_samples.regions(_load(projects, project_id))


def test_regions_are_read_from_the_samples_they_were_saved_with(projects):
    project_id = _new(projects)
    regions = {'sample_2': [_region()], 'sample_4': [_region(1), _region(2)]}
    _with_regions(projects, project_id, regions)
    assert _regions(projects, project_id) == regions
    marker = _load(projects, project_id)[store.MARKER]
    assert marker[store.REGION_SAMPLES] == 2
    _complete(projects, project_id, project_samples.rows(_load(projects, project_id)))


def test_a_version_never_given_regions_has_none_known(projects):
    project_id = _new(projects)
    assert _regions(projects, project_id) is None
    assert store.REGION_SAMPLES not in _load(projects, project_id)[store.MARKER]


@pytest.mark.parametrize('how', ['whole', 'single field'])
def test_every_later_save_keeps_the_regions(projects, how):
    project_id = _new(projects)
    regions = {'sample_2': [_region()]}
    _with_regions(projects, project_id, regions)
    if how == 'whole':
        changed = _rows('second')
        project_samples.save_rows(projects, {'_id': project_id}, changed, {'Oncogenes': ['MYC']})
    else:
        project_samples.update_version(projects, {'_id': project_id},
                                       {project_samples.row_path('sample_2', 0, 'tag'): 'edited'})
    assert len(_revisions(projects, project_id)) >= 2
    assert _regions(projects, project_id) == regions


def test_a_different_sample_under_the_same_run_key_gets_none(projects):
    project_id = _new(projects)
    _with_regions(projects, project_id, {'sample_2': [_region()]})
    renamed = _rows('second')
    for row in renamed['sample_2']:
        row['Sample_name'] = 'someone else'
    project_samples.save_rows(projects, {'_id': project_id}, renamed, {})
    # The status still counts one sample, the revision none: not known, never
    # read as "none".
    assert _regions(projects, project_id) is None


def test_regions_of_a_sample_the_save_leaves_out_go_with_it(projects):
    project_id = _new(projects)
    _with_regions(projects, project_id, {'sample_2': [_region()], 'sample_4': [_region()]})
    fewer = {key: rows for key, rows in _rows('second').items() if key != 'sample_4'}
    project_samples.save_rows(projects, {'_id': project_id}, fewer, {})
    assert _load(projects, project_id)[store.MARKER][store.REGION_SAMPLES] == 1
    assert _regions(projects, project_id) is None     # the status said two


def test_regions_can_be_replaced_and_emptied(projects):
    project_id = _new(projects)
    _with_regions(projects, project_id, {'sample_2': [_region()]})
    _with_regions(projects, project_id, {'sample_4': [_region(3)]})
    assert list(_regions(projects, project_id)) == ['sample_4']
    _with_regions(projects, project_id, {})
    assert _regions(projects, project_id) == {}
    assert store.REGION_SAMPLES not in _load(projects, project_id)[store.MARKER]


def test_a_set_missing_region_documents_is_refused_not_read_as_fewer(projects):
    project_id = _new(projects)
    _with_regions(projects, project_id, {'sample_2': [_region()], 'sample_4': [_region()]})
    revision = _load(projects, project_id)[store.MARKER]['revision']
    store.samples_of(projects).update_one(
        {'project_id': project_id, 'revision': revision, 'run_key': 'sample_4'},
        {'$unset': {store.REGIONS: ''}})
    with pytest.raises(MissingSampleRows):
        _regions(projects, project_id)
    # A save that would carry them over is refused too, rather than dropping one.
    with pytest.raises(SaveConflict):
        project_samples.save_rows(projects, {'_id': project_id}, _rows('second'), {})


def test_a_save_in_runs_mode_leaves_them_not_known(projects, mode):
    project_id = _new(projects)
    _with_regions(projects, project_id, {'sample_2': [_region()]})
    mode(ONLY_RUNS)
    project_samples.save_rows(projects, {'_id': project_id}, _rows('second'), {})
    assert _regions(projects, project_id) is None
    mode(BOTH)
    # Built again from `runs`, which never held them: still not known.
    assert build.convert(projects, project_id) == build.CONVERTED
    assert _regions(projects, project_id) is None
    # Their files are still named, so nothing deletes them.
    doc = projects.find_one({'_id': project_id})
    listed = doc[project_samples.REGION_FILES]
    assert {entry['unknown_amp_mode_BED_file'] for entry in listed} <= set(
        project_samples.version_file_ids(doc))


def test_the_file_walkers_find_the_region_beds(projects):
    project_id = _new(projects)
    bed = ObjectId()
    _with_regions(projects, project_id, {'sample_2': [_region(bed=bed)]})
    doc = projects.find_one({'_id': project_id})
    assert bed in set(project_samples.version_file_ids(doc))
    assert (bed, 'S2', 'unknown_amp_mode_BED_file') in set(iter_backlinks(doc))


def test_a_carrying_save_never_undoes_regions_set_meanwhile(projects, monkeypatch):
    """A save that carries regions over replaces only the revision it read them from.

    Here another save, which took its revision first, switches to new regions
    while this one is reading the old ones; this one must not then switch to
    a copy of the old ones."""
    project_id = _new(projects)
    _with_regions(projects, project_id, {'sample_2': [_region(1)]})
    newer = {'sample_4': [_region(5)]}
    reserved, _ = store.take_revision(projects, project_id)      # the other save's number
    real, calls = store._regions_of_revision, []

    def overtaken(samples, pid, marker, sample_rows):
        found = real(samples, pid, marker, sample_rows)
        if not calls:
            calls.append(1)
            rows = project_samples.rows(_load(projects, project_id))
            store._write_revision(samples, pid, reserved, rows, newer)
            projects.update_one({'_id': pid}, {'$set': {
                store.MARKER: store.build_marker(reserved, rows, newer), store.FLOOR: reserved,
                project_samples.REGION_STATUS: {'format': 1, 'regions': 1, 'samples': 1}}})
        return found

    monkeypatch.setattr(store, '_regions_of_revision', overtaken)
    project_samples.save_rows(projects, {'_id': project_id}, _rows('second'), {'Oncogenes': ['X']})
    assert calls
    assert _regions(projects, project_id) == newer
