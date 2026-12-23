"""manage.py repair_nan_metadata: NaN in feature rows and sample_data becomes null.

Measured on prod 2026-12-17: seven live projects held float NaN in Cancer_type,
Tissue_of_origin or both, from metadata sheets that stored blank cells as NaN
and from sample_data_from_feature_list's NaN for a missing field.
"""

import io
import math
import uuid

import pytest
from bson import ObjectId, json_util
from django.core.management import call_command
from django.core.management.base import CommandError

from caper import project_samples

from conftest import _cleanup_project

pytestmark = pytest.mark.integration
NAN = float('nan')


def _project(mongo_collection, **extra):
    runs = {'sample_1': [
        {'Sample_name': 'S1', 'Feature_ID': 'S1_amplicon1_ecDNA_1', 'Classification': 'ecDNA',
         'Oncogenes': ['MYC'], 'Cancer_type': NAN, 'Tissue_of_origin': 'Brain',
         'extra_metadata_from_csv': {'stage': NAN}},
        {'Sample_name': 'S1', 'Feature_ID': 'S1_amplicon2_Linear_1', 'Classification': 'Linear',
         'Oncogenes': [], 'Cancer_type': NAN, 'Tissue_of_origin': NAN},
    ]}
    doc = {'project_name': f'RepairNaN_{uuid.uuid4().hex[:8]}', 'private': 'private', 'delete': False,
           'current': True, 'FINISHED?': True, 'previous_versions': [], 'runs': runs,
           'date': '2026-12-17', 'project_members': [], 'sample_count': 1,
           'sample_data': [{'Sample_name': 'S1', 'Oncogenes': ['MYC'], 'Classifications': ['ecDNA'],
                            'Features': 1, 'Cancer_type': NAN, 'Tissue_of_origin': 'Brain'}]}
    doc.update(extra)
    return str(mongo_collection.insert_one(doc).inserted_id)


@pytest.fixture
def projects(mongo_collection):
    made = []

    def make(**extra):
        made.append(_project(mongo_collection, **extra))
        return made[-1]
    yield make
    for pid in made:
        _cleanup_project(mongo_collection, pid)


@pytest.fixture
def events(monkeypatch):
    """The statistics and index hooks, recorded instead of run: the test
    projects were never counted into this database's site_statistics."""
    calls = []
    from caper.management.commands import repair_nan_metadata as command
    monkeypatch.setattr(command, 'project_removed', lambda p, v: calls.append(('removed', p, v)))
    monkeypatch.setattr(command, 'project_changed', lambda p, v: calls.append(('changed', p, v)))
    return calls


def _run(*args):
    from caper.utils import collection_handle_primary
    out = io.StringIO()
    call_command('repair_nan_metadata', '--expect-db', collection_handle_primary.database.name,
                 *args, stdout=out)
    return out.getvalue()


def test_a_dry_run_counts_and_writes_nothing(mongo_collection, projects, events):
    pid = projects()
    out = _run('--project', pid)

    assert f"{pid}  LIVE" in out
    assert "'runs.Cancer_type': 2" in out and "'runs.Tissue_of_origin': 1" in out
    assert "'sample_data.Cancer_type': 1" in out
    assert "left alone, NaN nested inside these fields (rows): {'runs.extra_metadata_from_csv': 1}" in out
    assert math.isnan(project_samples.rows(mongo_collection.find_one({'_id': ObjectId(pid)}))['sample_1'][0]['Cancer_type'])
    assert events == []


def test_apply_sets_nan_to_null_recounts_and_records_the_undo(mongo_collection, projects, events, tmp_path):
    pid = projects()
    undo = tmp_path / 'undo.jsonl'
    out = _run('--project', pid, '--apply', '--undo-file', str(undo), '--no-lock', 'test')

    doc = mongo_collection.find_one({'_id': ObjectId(pid)})
    first, second = project_samples.rows(doc)['sample_1']
    assert first['Cancer_type'] is None and second['Cancer_type'] is None
    assert second['Tissue_of_origin'] is None and first['Tissue_of_origin'] == 'Brain'
    assert doc['sample_data'][0]['Cancer_type'] is None
    assert math.isnan(first['extra_metadata_from_csv']['stage'])   # nested: reported, not changed

    # Uncounted as it was, counted back as it is -- the way an edit does it.
    assert [(kind, visibility) for kind, _, visibility in events] == [('removed', 'private'), ('changed', 'private')]
    assert math.isnan(project_samples.rows(events[0][1])['sample_1'][0]['Cancer_type'])
    assert project_samples.rows(events[1][1])['sample_1'][0]['Cancer_type'] is None
    assert 'recounted and reindexed' in out

    records = [json_util.loads(line) for line in undo.read_text().splitlines()]
    assert len(records) == 1 and str(records[0]['_id']) == pid
    assert sorted(records[0]['set_to_nan']) == sorted([
        'runs.sample_1.0.Cancer_type', 'runs.sample_1.1.Cancer_type',
        'runs.sample_1.1.Tissue_of_origin', 'sample_data.0.Cancer_type'])

    assert '0 document(s)' in _run('--project', pid)


def test_an_older_version_is_repaired_only_with_all_versions(mongo_collection, projects, events, tmp_path):
    pid = projects(delete=True, current=False, next_version_id=ObjectId())

    assert '0 document(s)' in _run('--project', pid)

    _run('--project', pid, '--all-versions', '--apply', '--undo-file', str(tmp_path / 'u'), '--no-lock', 'test')
    assert mongo_collection.find_one({'_id': ObjectId(pid)})['sample_data'][0]['Cancer_type'] is None
    assert events == []   # not live: neither counted nor indexed


def test_a_document_edited_meanwhile_is_left_alone(mongo_collection, projects, events, tmp_path, monkeypatch):
    pid = projects()
    from caper.management.commands import repair_nan_metadata as command
    real = command.nan_paths

    def edit_after_scan(document):
        result = real(document)
        mongo_collection.update_one({'_id': document['_id']}, {'$set': {'date': '2026-12-18'}})
        return result
    monkeypatch.setattr(command, 'nan_paths', edit_after_scan)

    out = _run('--project', pid, '--apply', '--undo-file', str(tmp_path / 'u'), '--no-lock', 'test')

    assert 'changed since it was read; left alone' in out
    assert math.isnan(mongo_collection.find_one({'_id': ObjectId(pid)})['sample_data'][0]['Cancer_type'])
    assert events == []


def test_apply_needs_an_undo_file(projects):
    with pytest.raises(CommandError, match='undo-file'):
        _run('--project', projects(), '--apply')


def test_it_refuses_the_wrong_database():
    with pytest.raises(CommandError, match='expected'):
        call_command('repair_nan_metadata', '--expect-db', 'not-this-one', stdout=io.StringIO())


def test_a_run_json_holding_nan_is_read_as_null():
    """The aggregator's run.json is read by Python's json, which accepts the
    non-standard NaN literal and would hand the site a float NaN to store."""
    from caper.views import samples_to_dict

    runs = samples_to_dict(io.StringIO(
        '{"runs": {"sample_1": [{"Cancer_type": NaN, "Tissue_of_origin": "Brain"}]}}'))

    assert runs['sample_1'][0] == {'Cancer_type': None, 'Tissue_of_origin': 'Brain'}
