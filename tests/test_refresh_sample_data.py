"""manage.py refresh_sample_data: dry run writes nothing; --apply rebuilds only stale tables and records the undo."""

import io
import json
import uuid

import pytest
from bson import ObjectId, json_util
from django.core.management import call_command
from django.core.management.base import CommandError

from conftest import _cleanup_project

pytestmark = pytest.mark.integration
NAN = float('nan')


def _project(mongo_collection, cancer_type_in_table):
    runs = {'S1': [{'Sample_name': 'S1', 'Feature_ID': 'S1_amplicon1_ecDNA_1', 'Classification': 'ecDNA',
                    'Oncogenes': ['MYC'], 'Cancer type': 'Glioblastoma'}]}
    doc = {'project_name': f'RefreshSD_{uuid.uuid4().hex[:8]}', 'private': 'private', 'delete': False,
           'current': True, 'FINISHED?': True, 'previous_versions': [], 'runs': runs, 'date': '2026-12-10',
           'sample_data': [{'Sample_name': 'S1', 'Oncogenes': ['MYC'], 'Classifications': ['ecDNA'],
                            'Classifications_counted': ['ecDNA'], 'Features': 1, 'Cancer_type': cancer_type_in_table}],
           'metadata_stored': 'Yes', 'project_members': [], 'sample_count': 1}
    return str(mongo_collection.insert_one(doc).inserted_id)


@pytest.fixture
def two_projects(mongo_collection):
    stale, current = _project(mongo_collection, NAN), _project(mongo_collection, 'Glioblastoma')
    try:
        yield stale, current
    finally:
        for pid in (stale, current):
            _cleanup_project(mongo_collection, pid)


def _run(*args):
    out = io.StringIO()
    db = __import__('caper.utils', fromlist=['x']).collection_handle_primary.database.name
    call_command('refresh_sample_data', '--expect-db', db, *args, stdout=out)
    return out.getvalue()


def test_a_dry_run_lists_only_the_stale_project_and_writes_nothing(mongo_collection, two_projects):
    stale, current = two_projects
    out = _run('--project', stale, '--project', current)
    assert stale in out and current not in out
    assert "'Cancer_type': 1" in out
    assert mongo_collection.find_one({'_id': ObjectId(stale)})['sample_data'][0]['Cancer_type'] != 'Glioblastoma'


def test_apply_rebuilds_the_stale_table_and_records_what_it_replaced(mongo_collection, two_projects, tmp_path):
    stale, current = two_projects
    undo = tmp_path / 'undo.jsonl'
    before_current = mongo_collection.find_one({'_id': ObjectId(current)})
    _run('--project', stale, '--project', current, '--apply', '--undo-file', str(undo), '--no-lock', 'test')
    assert mongo_collection.find_one({'_id': ObjectId(stale)})['sample_data'][0]['Cancer_type'] == 'Glioblastoma'
    assert mongo_collection.find_one({'_id': ObjectId(current)}) == before_current
    records = [json_util.loads(line) for line in undo.read_text().splitlines()]
    assert [str(r['_id']) for r in records] == [stale]
    assert records[0]['sample_data'][0]['Cancer_type'] != records[0]['sample_data'][0]['Cancer_type']   # the NaN it had
    # A second run finds nothing left to do.
    assert '0 project(s) with a stale sample_data' in _run('--project', stale, '--project', current)


def test_apply_needs_an_undo_file(two_projects):
    with pytest.raises(CommandError, match='undo-file'):
        _run('--project', two_projects[0], '--apply')


def test_it_refuses_the_wrong_database(two_projects):
    with pytest.raises(CommandError, match='expected'):
        call_command('refresh_sample_data', '--expect-db', 'not-this-one', '--all-stale', stdout=io.StringIO())
