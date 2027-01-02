"""Versions whose rows are only in their sample documents (#735, last step).

Once saves stop writing ``runs`` and it is removed from stored versions, a
project document holds a marker and no rows.  These are the paths that had
assumed the rows sit in the document.

Against the local MongoDB, in a scratch projects collection, which has a sample
collection of its own.
"""

import uuid

import bson
import pytest
from bson import ObjectId
from django.core.management import CommandError, call_command

from caper import project_sample_build as build
from caper import project_sample_store as store
from caper import project_samples, schema_validate
from caper.management.commands import project_samples as command
from caper.project_samples import BOTH, ONLY_RUNS, SAMPLES, SAMPLES_ONLY, MissingSampleRows
from caper.project_status import LIVE, status_flags

pytestmark = pytest.mark.integration

SCHEMA = str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'caper' / 'schema' / 'schema.json')


@pytest.fixture(autouse=True)
def mode(monkeypatch):
    def use(value):
        monkeypatch.setattr(project_samples, 'MODE', value)
    use(SAMPLES)
    for name in ('save', 'insert_version'):
        monkeypatch.setattr(store, name, getattr(getattr(store, name), 'unchecked', getattr(store, name)))
    return use


@pytest.fixture
def projects(monkeypatch):
    from caper.utils import db_handle_primary
    collection = db_handle_primary['test_without_runs_%s' % uuid.uuid4().hex[:8]]
    store.ensure_indexes(collection)
    monkeypatch.setattr(project_samples, '_projects', lambda primary=False: collection)
    try:
        yield collection
    finally:
        store.samples_of(collection).drop()
        collection.drop()


def _rows(samples=3):
    return {f'sample_{i}': [{'Sample_name': f'S{i}', 'Feature_ID': f'S{i}_1',
                             'Feature BED file': ObjectId()}]
            for i in range(1, samples + 1)}


def _stored_without_runs(projects, sample_rows, **extra):
    """A version saved in both shapes, then with ``runs`` removed."""
    doc = {'_id': ObjectId(), 'project_name': 'p', 'date': '2027-01-02', 'tarfile': ObjectId(),
           'date_created': '2027-01-02', 'project_members': ['owner'], 'private': 'public',
           'sample_count': len(sample_rows), **status_flags(LIVE), 'runs': sample_rows, **extra}
    project_samples.insert_version(projects, doc)
    projects.update_one({'_id': doc['_id']}, {'$unset': {'runs': ''}})
    return doc['_id']


@pytest.mark.parametrize('shape', [SAMPLES, SAMPLES_ONLY])
def test_the_schema_repair_leaves_a_version_without_runs_its_samples(projects, mode, shape):
    """It used to add the missing 'runs' as {} and save that: every sample gone
    (measured locally 2027-01-02: marker sample_count 3 -> 0)."""
    mode(shape)
    sample_rows = _rows()
    project_id = _stored_without_runs(projects, sample_rows)

    schema_validate.run_fix_schema(db_name=projects.database.name,
                                   collection_name=projects.name,
                                   schema_path=SCHEMA, apply_changes=True)

    stored = projects.find_one({'_id': project_id})
    assert stored['samples']['sample_count'] == 3
    repaired = project_samples.rows(projects.find_one({'_id': project_id}, {'runs': 0}))
    assert list(repaired) == list(sample_rows)
    for key, features in sample_rows.items():
        # Kept, with the row fields the schema requires added.
        assert [dict(row, **features[n]) for n, row in enumerate(repaired[key])] == repaired[key]
    assert ('runs' in stored) == (shape == SAMPLES)
    assert build.compare(projects, project_id)[0] == (build.SAME if shape == SAMPLES
                                                      else build.SAMPLES_ONLY)


def _load(projects, project_id):
    return projects.find_one({'_id': project_id}, {'runs': 0})


def _whole(projects, project_id):
    return projects.find_one({'_id': project_id})


# ---------------------------------------------------------------------------
# Saves in samples_only
# ---------------------------------------------------------------------------

def test_a_new_version_in_samples_only_stores_no_runs(projects, mode):
    mode(SAMPLES_ONLY)
    sample_rows = _rows()
    doc = {'_id': ObjectId(), 'project_name': 'p', **status_flags(LIVE)}
    project_samples.set_rows(doc, sample_rows)
    project_samples.insert_version(projects, doc)

    stored = _whole(projects, doc['_id'])
    assert 'runs' not in stored
    assert stored['samples']['sample_count'] == 3
    assert project_samples.rows(_load(projects, doc['_id'])) == sample_rows
    assert build.compare(projects, doc['_id']) == (build.SAMPLES_ONLY, [])


def test_a_save_in_samples_only_removes_the_runs_it_replaces(projects, mode):
    project_id = _stored_without_runs(projects, _rows())
    projects.update_one({'_id': project_id}, {'$set': {'runs': _rows()}})   # as before strip
    mode(SAMPLES_ONLY)
    second = _rows(samples=2)

    project_samples.save_rows(projects, {'_id': project_id}, second, set_fields={'sample_count': 2})

    stored = _whole(projects, project_id)
    assert 'runs' not in stored
    assert stored['sample_count'] == 2 and stored['samples']['sample_count'] == 2
    assert project_samples.rows(_load(projects, project_id)) == second


def test_a_row_field_written_in_samples_only_lands_in_the_samples(projects, mode):
    mode(SAMPLES_ONLY)
    project_id = _stored_without_runs(projects, _rows())

    project_samples.update_version(projects, {'_id': project_id},
                                   {project_samples.row_path('sample_2', 0, 'Cancer_type'): 'Breast'})

    stored = _whole(projects, project_id)
    assert 'runs' not in stored
    assert project_samples.rows(_load(projects, project_id))['sample_2'][0]['Cancer_type'] == 'Breast'
    assert build.compare(projects, project_id) == (build.SAMPLES_ONLY, [])


@pytest.mark.parametrize('shape', [ONLY_RUNS, BOTH])
def test_a_row_field_is_refused_where_runs_is_gone_and_not_read(projects, mode, shape):
    """Written into a missing ``runs``, a few fields would become the version's rows."""
    project_id = _stored_without_runs(projects, _rows())
    before = _whole(projects, project_id)
    mode(shape)

    with pytest.raises(MissingSampleRows):
        project_samples.update_version(projects, {'_id': project_id},
                                       {project_samples.row_path('sample_2', 0, 'Cancer_type'): 'x'})
    assert _whole(projects, project_id) == before


def test_an_edit_of_a_tombstone_in_samples_only_writes_its_fields(projects, mode):
    """A tombstone's own fields can still change; its save sets no rows."""
    from caper.project_status import TOMBSTONE
    mode(SAMPLES_ONLY)
    project_id = ObjectId()
    projects.insert_one({'_id': project_id, 'project_name': 'gone', **status_flags(TOMBSTONE)})

    # As an edit saves it: read from the document, which has no marker.
    tombstone = _whole(projects, project_id)
    project_samples.save_rows(projects, {'_id': project_id}, {}, read_from_doc=tombstone)
    project_samples.save_rows(projects, {'_id': project_id}, {}, set_fields={'description': 'x'},
                              read_from_doc=tombstone)

    stored = _whole(projects, project_id)
    assert stored['description'] == 'x' and 'runs' not in stored and 'samples' not in stored


# ---------------------------------------------------------------------------
# compare, undo
# ---------------------------------------------------------------------------

def test_compare_still_checks_a_version_without_runs_against_its_marker(projects):
    project_id = _stored_without_runs(projects, _rows())
    assert build.compare(projects, project_id) == (build.SAMPLES_ONLY, [])

    projects.update_one({'_id': project_id}, {'$set': {'samples.sample_count': 7}})
    verdict, differ = build.compare(projects, project_id)
    assert verdict == build.DIFFERENT and 'marker says' in differ[0]


def test_undo_is_refused_while_a_version_has_no_runs(projects):
    project_id = _stored_without_runs(projects, _rows())
    with pytest.raises(RuntimeError, match='restore-runs'):
        build.undo(projects)
    assert store.samples_of(projects).count_documents({'project_id': project_id}) == 3
    assert 'samples' in _whole(projects, project_id)


# ---------------------------------------------------------------------------
# strip-runs and restore-runs
# ---------------------------------------------------------------------------

def _both_shapes(projects, sample_rows):
    doc = {'_id': ObjectId(), 'project_name': 'p', 'date': '2027-01-02', **status_flags(LIVE),
           'runs': sample_rows}
    project_samples.insert_version(projects, doc)
    return doc['_id']


def _as_before(doc, encoded):
    """The same document, ``runs`` identical as stored; it goes back as the
    last field, which is the one difference."""
    before = bson.decode(encoded)
    assert bson.encode({'v': doc['runs']}) == bson.encode({'v': before['runs']})
    assert list(doc)[-1] == 'runs'
    assert doc == before


def test_strip_then_restore_gives_back_the_document(projects, tmp_path):
    ids = [_both_shapes(projects, _rows(n)) for n in (1, 3, 0)]
    before = {i: bson.encode(_whole(projects, i)) for i in ids}
    rows_out = dict(build.digests(projects, without_rows=True))

    with open(tmp_path / 'export.bson', 'xb') as export:
        assert [build.strip_runs(projects, i, export)[0] for i in ids] == [build.STRIPPED] * 3
    assert all('runs' not in _whole(projects, i) for i in ids)
    assert dict(build.digests(projects, without_rows=True)) == rows_out
    assert [build.compare(projects, i)[0] for i in ids] == [build.SAMPLES_ONLY] * 3
    with open(tmp_path / 'export.bson', 'rb') as f:
        exported = list(bson.decode_file_iter(f))
    assert [(r['_id'], r['runs']) for r in exported] == [
        (i, bson.decode(before[i])['runs']) for i in ids]

    assert [build.restore_runs(projects, i)[0] for i in ids] == [build.RESTORED] * 3
    for i in ids:
        _as_before(_whole(projects, i), before[i])


def test_restore_from_the_export_gives_back_the_same(projects, tmp_path):
    project_id = _both_shapes(projects, _rows())
    before = bson.encode(_whole(projects, project_id))
    with open(tmp_path / 'export.bson', 'xb') as export:
        build.strip_runs(projects, project_id, export)
    with open(tmp_path / 'export.bson', 'rb') as f:
        record, = bson.decode_file_iter(f)

    assert build.restore_runs(projects, project_id, record) == (build.RESTORED, [])
    _as_before(_whole(projects, project_id), before)


def test_an_export_of_an_older_revision_is_not_restored(projects, tmp_path):
    project_id = _both_shapes(projects, _rows())
    with open(tmp_path / 'export.bson', 'xb') as export:
        build.strip_runs(projects, project_id, export)
    with open(tmp_path / 'export.bson', 'rb') as f:
        record, = bson.decode_file_iter(f)
    project_samples.save_rows(projects, {'_id': project_id}, _rows(2))   # a later save
    projects.update_one({'_id': project_id}, {'$unset': {'runs': ''}})

    outcome, why = build.restore_runs(projects, project_id, record)
    assert outcome == build.SKIPPED and 'revision 1' in why[0]
    assert 'runs' not in _whole(projects, project_id)


def test_strip_leaves_a_version_whose_samples_differ(projects, tmp_path):
    project_id = _both_shapes(projects, _rows())
    projects.update_one({'_id': project_id}, {'$set': {'runs.sample_1.0.Feature_ID': 'other'}})

    with open(tmp_path / 'export.bson', 'xb') as export:
        outcome, why = build.strip_runs(projects, project_id, export)
    assert outcome == build.SKIPPED and why[0] == build.DIFFERENT
    assert 'runs' in _whole(projects, project_id)
    assert (tmp_path / 'export.bson').stat().st_size == 0


def test_strip_leaves_tombstones_and_unconverted_versions(projects, tmp_path):
    unconverted = ObjectId()
    projects.insert_one({'_id': unconverted, 'project_name': 'u', **status_flags(LIVE),
                         'runs': _rows()})
    with open(tmp_path / 'export.bson', 'xb') as export:
        assert build.strip_runs(projects, unconverted, export)[0] == build.SKIPPED
    assert 'runs' in _whole(projects, unconverted)


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------

@pytest.fixture
def run(projects, monkeypatch):
    monkeypatch.setattr(command, 'collection_handle_primary', projects)

    def run(*args):
        call_command('project_samples', *args, '--expect-db', projects.database.name,
                     '--no-lock', 'test')
    return run


def test_the_command_strips_only_in_a_mode_that_reads_samples(projects, run, mode, tmp_path):
    project_id = _both_shapes(projects, _rows())
    mode(BOTH)
    with pytest.raises(CommandError, match='reads rows'):
        run('strip-runs', '--apply', '--export', str(tmp_path / 'e.bson'))
    mode(SAMPLES_ONLY)
    with pytest.raises(CommandError, match='--export'):
        run('strip-runs', '--apply')
    run('strip-runs', '--apply', '--export', str(tmp_path / 'e.bson'))
    assert 'runs' not in _whole(projects, project_id)
    with pytest.raises(FileExistsError):
        run('strip-runs', '--apply', '--export', str(tmp_path / 'e.bson'))
    run('compare')   # a version without runs is fine here


def test_the_command_restores_only_in_samples(projects, run, mode, tmp_path):
    project_id = _both_shapes(projects, _rows())
    before = bson.encode(_whole(projects, project_id))
    run('strip-runs', '--apply', '--export', str(tmp_path / 'e.bson'))
    mode(BOTH)
    with pytest.raises(CommandError, match='do not match'):
        run('compare')   # read from runs, a version without it is a fault
    mode(ONLY_RUNS)
    with pytest.raises(CommandError, match='restore-runs'):
        run('undo', '--apply')
    for wrong in (ONLY_RUNS, BOTH, SAMPLES_ONLY):
        mode(wrong)
        with pytest.raises(CommandError, match='restore runs with the site in samples'):
            run('restore-runs', '--apply')
    mode(SAMPLES)
    run('restore-runs', '--apply', '--from-export', str(tmp_path / 'e.bson'))
    _as_before(_whole(projects, project_id), before)
    run('compare')


# ---------------------------------------------------------------------------
# The schema
# ---------------------------------------------------------------------------

def test_the_validator_checks_rows_that_are_only_in_the_sample_documents(projects, capsys):
    sample_rows = _rows()
    sample_rows['sample_1'][0]['Cancer_type'] = float('nan')
    _stored_without_runs(projects, sample_rows)

    schema_validate.validate_collection(schema_validate.load_schema(SCHEMA), projects.name,
                                        db_handle=projects.database)
    out = capsys.readouterr().out
    assert 'NOT VALID' in out and 'Cancer_type' in out


# ---------------------------------------------------------------------------
# The modes that read runs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('shape', [ONLY_RUNS, BOTH])
def test_a_version_without_runs_is_refused_where_runs_is_read(projects, mode, shape):
    """Not read as a version with no samples: its sample page would say the
    sample does not exist, and a report would count none."""
    project_id = _stored_without_runs(projects, _rows())
    mode(shape)
    match = {'_id': project_id}

    for read in (lambda: project_samples.sample_index_and_match(projects, match, 'S1'),
                 lambda: project_samples.sample_named(projects, match, 'S1'),
                 lambda: project_samples.samples_named(projects, match, ['S1']),
                 lambda: list(project_samples.row_fields_by_sample(
                     projects, match, {'name': 'Sample_name'})),
                 lambda: project_samples.rows(_whole(projects, project_id))):
        with pytest.raises(MissingSampleRows, match='restore-runs'):
            read()


@pytest.mark.parametrize('shape', [ONLY_RUNS, BOTH])
def test_a_tombstone_still_reads_as_no_samples_where_runs_is_read(projects, mode, shape):
    project_id = ObjectId()
    projects.insert_one({'_id': project_id, 'project_name': 'gone',
                         **{field: True for field in project_samples.TOMBSTONE_MARKER_FIELDS}})
    mode(shape)
    match = {'_id': project_id}

    assert project_samples.sample_index_and_match(projects, match, 'S1') == ([], [])
    assert project_samples.samples_named(projects, match, ['S1']) == []
    assert [doc['samples'] for doc in project_samples.row_fields_by_sample(
        projects, match, {'name': 'Sample_name'})] == [[]]


@pytest.mark.parametrize('shape', [SAMPLES, SAMPLES_ONLY])
def test_a_version_without_runs_is_read_from_its_samples_where_they_are_read(projects, mode, shape):
    project_id = _stored_without_runs(projects, _rows())
    mode(shape)
    match = {'_id': project_id}

    index, matched = project_samples.sample_index_and_match(projects, match, 'S2')
    assert [name for _, name in index] == ['S1', 'S2', 'S3']
    assert [key for key, _ in matched] == ['sample_2']
    assert [doc['samples'] for doc in project_samples.row_fields_by_sample(
        projects, match, {'name': 'Sample_name'})] == [
            [[{'name': 'S1'}], [{'name': 'S2'}], [{'name': 'S3'}]]]


def test_a_site_started_where_runs_is_read_logs_the_versions_without_it(projects, mode,
                                                                       monkeypatch):
    _stored_without_runs(projects, _rows())
    _stored_without_runs(projects, _rows())
    _both_shapes(projects, _rows())
    logged = []
    monkeypatch.setattr(project_samples.logger, 'error', lambda *args: logged.append(args))
    mode(BOTH)

    assert project_samples._warn_of_versions_without_runs() == 2
    message, *values = logged[0]
    assert 2 in values and 'restore-runs' in message


def test_restore_takes_back_rows_that_do_not_match_the_samples(projects, monkeypatch):
    """A wrong copy left in place is what the modes that read runs would serve."""
    project_id = _stored_without_runs(projects, _rows())
    monkeypatch.setattr(build, 'compare', lambda projects, project_id: (build.DIFFERENT, ['made up']))

    outcome, why = build.restore_runs(projects, project_id)
    assert outcome == build.DIFFERENT and why == [build.DIFFERENT, 'made up']
    assert 'runs' not in _whole(projects, project_id)
