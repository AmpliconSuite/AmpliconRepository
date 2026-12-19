"""The accessor's server-side reads return what the pipelines they replaced
returned (#735), from either shape.

Each old pipeline is copied here as it stood before the move to the accessor,
and both run against the same documents in a scratch collection of the local
database, so "the same results" is checked by the server, not restated.
"""

import uuid

import pytest
from bson import ObjectId

from caper import project_sample_build, project_samples
from caper.project_status import LIVE, STATUS_QUERIES, status_flags


@pytest.fixture(params=[project_samples.ONLY_RUNS, project_samples.SAMPLES])
def shape(request, monkeypatch):
    monkeypatch.setattr(project_samples, 'MODE', request.param)
    return request.param


@pytest.fixture
def scratch(shape):
    from caper.utils import db_handle_primary
    collection = db_handle_primary['test_project_samples_queries_%s' % uuid.uuid4().hex[:8]]
    try:
        yield collection
    finally:
        project_samples.store.samples_of(collection).delete_many(
            {'project_id': {'$in': collection.distinct('_id')}})
        collection.drop()


def _convert(collection, shape):
    """Give every version its sample documents. ``runs`` stays, for the old
    pipelines, which are the comparison."""
    if shape == project_samples.SAMPLES:
        for doc in list(collection.find({'runs': {'$exists': True}}, {'_id': 1})):
            assert project_sample_build.convert(collection, doc['_id']) == 'converted'


def _rows(name, n, **fields):
    return [{'Sample_name': name, 'Feature_ID': f'{name}_amplicon{i}', **fields}
            for i in range(1, n + 1)]


def _project(**extra):
    return {
        '_id': ObjectId(), 'project_name': 'p', 'private': 'public',
        **status_flags(LIVE),
        'runs': {
            'sample_3': _rows('gamma', 2, **{'cnvkit_directory': ObjectId()}),
            'sample_1': _rows('alpha', 1, **{'CNV BED file': 'Not Provided'}),
            'sample_2': [],
            'sample_4': _rows('alpha', 3),          # a duplicated name
            'sample_5': _rows(7, 1),                # a numeric name
        },
        **extra,
    }


def _old_slice(collection, match, sample_name):
    pipeline = [
        {'$match': match},
        {'$limit': 1},
        {'$project': {
            '_sample_index': {'$map': {
                'input': {'$objectToArray': '$runs'},
                'as': 'r',
                'in': {'k': '$$r.k',
                       's': {'$arrayElemAt': ['$$r.v.Sample_name', 0]}},
            }},
            '_matched': {'$filter': {
                'input': {'$objectToArray': '$runs'},
                'as': 'r',
                'cond': {'$eq': [{'$arrayElemAt': ['$$r.v.Sample_name', 0]},
                                 sample_name]},
            }},
        }},
    ]
    doc = next(iter(collection.aggregate(pipeline)), None)
    if doc is None:
        return None
    return ([(e.get('k'), e.get('s')) for e in doc.get('_sample_index') or []],
            [(e.get('k'), e.get('v')) for e in doc.get('_matched') or []])


def _old_matched(collection, match, operator, operand):
    pipeline = [
        {'$match': match},
        {'$limit': 1},
        {'$project': {
            '_matched': {'$filter': {
                'input': {'$objectToArray': '$runs'},
                'as': 'r',
                'cond': {operator: [
                    {'$arrayElemAt': ['$$r.v.Sample_name', 0]}, operand]},
            }},
        }},
    ]
    doc = next(iter(collection.aggregate(pipeline)), None)
    if doc is None:
        return None
    return [(e.get('k'), e.get('v')) for e in doc.get('_matched') or []]


NAMES = ['alpha', 'gamma', 'beta', 7, '7', '']


@pytest.mark.parametrize('name', NAMES)
def test_the_sample_slice_is_unchanged(scratch, shape, name):
    doc = _project()
    scratch.insert_one(doc)
    _convert(scratch, shape)
    match = {'_id': doc['_id']}
    assert project_samples.sample_index_and_match(scratch, match, name) == \
        _old_slice(scratch, match, name)


@pytest.mark.parametrize('name', NAMES + ['$absent', None])
def test_one_sample_by_name_is_unchanged(scratch, shape, name):
    """Including a name the server reads as a field path, where $eq and a
    one-name $in disagree over missing and null names."""
    if shape == project_samples.SAMPLES and name in ('$absent', None):
        pytest.skip('the sample documents compare names as plain values; see below')
    doc = _project()
    doc['runs']['sample_6'] = [{'Feature_ID': 'no name'}]
    doc['runs']['sample_7'] = [{'Sample_name': None}]
    scratch.insert_one(doc)
    _convert(scratch, shape)
    match = {'_id': doc['_id']}
    assert project_samples.sample_named(scratch, match, name) == \
        _old_matched(scratch, match, '$eq', name)


def test_the_sample_documents_take_a_dollar_name_as_text(scratch, shape):
    """The one intended difference: to the pipelines '$absent' is a field path,
    equal to the name of every sample that has none."""
    doc = _project()
    doc['runs']['sample_6'] = [{'Sample_name': '$5 sample'}]
    scratch.insert_one(doc)
    _convert(scratch, shape)
    match = {'_id': doc['_id']}
    found = project_samples.sample_named(scratch, match, '$absent')
    if shape == project_samples.SAMPLES:
        assert found == []
        assert project_samples.sample_named(scratch, match, '$5 sample') == [
            ('sample_6', [{'Sample_name': '$5 sample'}])]
    else:
        assert [key for key, _rows_of in found] == ['sample_2']


def test_many_samples_by_name_are_unchanged(scratch, shape):
    doc = _project()
    scratch.insert_one(doc)
    _convert(scratch, shape)
    match = {'_id': doc['_id']}
    for names in (['alpha', 'gamma'], ['beta'], [], NAMES):
        assert project_samples.samples_named(scratch, match, names) == \
            _old_matched(scratch, match, '$in', names)


def test_no_project_is_none_and_a_tombstone_has_no_samples(scratch):
    tombstone = {'_id': ObjectId(), 'project_name': 'gone', 'delete': True, 'current': False,
                 'version_deleted_from_history': True, 'payload_purged': True}
    scratch.insert_one(tombstone)
    assert project_samples.samples_named(scratch, {'_id': ObjectId()}, ['a']) is None
    assert project_samples.sample_index_and_match(scratch, {'_id': ObjectId()}, 'a') is None
    assert project_samples.samples_named(scratch, {'_id': tombstone['_id']}, ['a']) == []
    assert project_samples.sample_index_and_match(
        scratch, {'_id': tombstone['_id']}, 'a') == ([], [])


def test_row_fields_by_sample_is_the_cnv_report_pipeline(scratch, shape):
    """The CNV coverage report's pipeline, as it was, against the accessor's."""
    from caper.cnv_coverage import _row_fields
    scratch.insert_many([_project(), _project(runs={}),
                         *([] if shape == project_samples.SAMPLES else [
                             {'_id': ObjectId(), 'project_name': 'no rows',
                              **status_flags(LIVE)}])])
    _convert(scratch, shape)
    # Literal, as the old pipeline numbered them, not derived from the code
    # under test.
    assert _row_fields() == {'f0': 'cnvkit_directory', 'f1': 'cnvkit directory',
                             'f2': 'CNV_BED_file', 'f3': 'CNV BED file'}
    fields = {'f0': '$$row.cnvkit_directory', 'f1': '$$row.cnvkit directory',
              'f2': '$$row.CNV_BED_file', 'f3': '$$row.CNV BED file'}
    old = list(scratch.aggregate([
        {'$match': STATUS_QUERIES[LIVE]},
        {'$project': {
            'project_name': 1,
            'private': 1,
            'samples': {'$map': {
                'input': {'$objectToArray': {'$ifNull': ['$runs', {}]}},
                'as': 'run',
                'in': {'$map': {
                    'input': {'$ifNull': ['$$run.v', []]},
                    'as': 'row',
                    'in': fields,
                }},
            }},
        }},
    ]))
    new = list(project_samples.row_fields_by_sample(
        scratch, STATUS_QUERIES[LIVE], _row_fields(),
        project_fields=('project_name', 'private')))
    assert new == old
    assert len(new) == (2 if shape == project_samples.SAMPLES else 3)
