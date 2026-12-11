"""The admin harmonization coverage page: staff only, and it says what indexing recorded.

Also the review marks it shows and sets: which samples are unreviewed, which
projects are not maintained, and the two commands that set and print them.
"""
import json
import time

import pytest
from bson.objectid import ObjectId

from caper import views
from caper.feature_index import (
    feature_index_drift,
    index_project,
    project_digest,
    reindex_from_source,
    unindex_project,
)
from caper.harmonize import coverage
from caper.harmonize.store import decisions_handle, marks_handle, record_mark, seen_handle
from caper.utils import collection_handle_primary
from test_harmonize_index import _project

pytestmark = pytest.mark.integration


@pytest.fixture
def indexed_project():
    project = _project('pytest harmonization page', {
        'pytest_hp_1': 'Lung Adenocarcinoma', 'pytest_hp_2': 'Nonsense Tumour Name'})
    index_project(project)
    try:
        yield project
    finally:
        unindex_project(project['_id'])
        seen_handle.delete_many({'version_chain_id': project['version_chain_id']})


def _get(request_factory, user, path='/admin-harmonization/'):
    request = request_factory.get(path, HTTP_HOST='localhost')
    request.user = user
    return views.admin_harmonization(request)


def test_the_page_is_staff_only(request_factory, non_member_user):
    response = _get(request_factory, non_member_user)
    assert response.status_code in (301, 302)
    assert '/notfound/' in response['Location']


def test_the_corpus_page_lists_a_harmonized_project(request_factory, admin_user, indexed_project):
    response = _get(request_factory, admin_user)
    assert response.status_code == 200
    body = response.content.decode()
    assert 'Metadata Harmonization' in body
    assert 'pytest harmonization page' in body
    assert f"?project={indexed_project['_id']}" in body


def test_the_project_page_lists_unmappable_evidence(request_factory, admin_user, indexed_project):
    response = _get(request_factory, admin_user,
                    f"/admin-harmonization/?project={indexed_project['_id']}")
    assert response.status_code == 200
    body = response.content.decode()
    assert 'cancer_type: Nonsense Tumour Name' in body
    assert 'Unmappable evidence (' in body


def test_a_bad_project_id_returns_to_the_corpus_page(request_factory, admin_user):
    response = _get(request_factory, admin_user, '/admin-harmonization/?project=nope')
    assert response.status_code in (301, 302)


def test_the_admin_menu_links_the_page():
    from pathlib import Path
    header = (Path(__file__).parents[1] / 'caper' / 'templates' / 'includes' /
              'header.html').read_text()
    assert 'href="/admin-harmonization/"' in header


def test_the_grouped_headings_cover_every_field_in_order():
    """The by-project table's two header rows must name each field once, in FIELDS order,
    or a heading would sit over another field's column."""
    from caper.harmonize.coverage import FIELDS, FIELD_GROUPS, _field_headers
    assert tuple(field for _, members in FIELD_GROUPS for field, _ in members) == FIELDS
    top, sub = _field_headers()
    assert sum(head.get('colspan', 0) for head in top) == len(sub)
    assert len([h for h in top if 'field' in h]) + len(sub) == len(FIELDS)


# ── Review marks ──────────────────────────────────────────────────────────


@pytest.fixture
def live():
    """Store and index throwaway live projects; remove them, and what their lineages minted, afterwards.

    The seen set, decisions and marks are append-only for the site; a test
    removes what it made.
    """
    created, chains = [], set()

    def index(project):
        project.update(delete=False, current=True)
        collection_handle_primary.replace_one({'_id': project['_id']}, project, upsert=True)
        index_project(project)
        created.append(project['_id'])
        chains.add(project['version_chain_id'])
        return project

    try:
        yield index
    finally:
        for project_id in created:
            unindex_project(project_id)
        collection_handle_primary.delete_many({'_id': {'$in': created}})
        for chain in chains:
            for handle in (seen_handle, decisions_handle, marks_handle):
                handle.delete_many({'version_chain_id': chain})


def _new_version(live, old, samples):
    """A later version of *old* in its lineage, holding *samples*; *old* stops being live."""
    collection_handle_primary.update_one({'_id': old['_id']}, {'$set': {'current': False}})
    unindex_project(old['_id'])
    return live(_project(old['project_name'], samples, private=old['private'],
                         chain=old['version_chain_id']))


def _row(project):
    report = coverage.corpus_report()
    return next((p for p in report['projects'] if p['project_id'] == str(project['_id'])), None)


def _mark(project, kind='reviewed', note=''):
    record_mark(project['version_chain_id'], project['_id'], kind, 'pytest', note)
    # The next indexing must be seen strictly after the mark, which is stored to the millisecond.
    time.sleep(0.01)


def _unreviewed_names(project):
    return [u['name'] for u in coverage.project_report(project['_id'])['unreviewed']]


def test_every_sample_is_unreviewed_until_marked_and_a_rebuild_unreviews_nothing(live):
    project = live(_project('pytest review rebuild', {'pytest_rv_r1': 'Lung', 'pytest_rv_r2': 'Lung'}))
    row = _row(project)
    assert row['unreviewed'] == 2 and row['reviewed_at'] is None

    _mark(project)
    assert _row(project)['unreviewed'] == 0
    report = coverage.project_report(project['_id'])
    assert report['reviewed_by'] == 'pytest' and report['unreviewed_total'] == 0

    index_project(project)
    reindex_from_source(project['_id'])
    assert _row(project)['unreviewed'] == 0


def test_an_added_sample_is_the_only_one_unreviewed(live):
    first = live(_project('pytest review add', {'pytest_rv_a1': 'Lung', 'pytest_rv_a2': 'Lung'}))
    _mark(first)
    second = _new_version(live, first, {'pytest_rv_a1': 'Lung', 'pytest_rv_a2': 'Lung',
                                        'pytest_rv_a3': 'Breast'})
    assert _row(second)['unreviewed'] == 1
    report = coverage.project_report(second['_id'])
    assert _unreviewed_names(second) == ['pytest_rv_a3']
    assert report['unreviewed'][0]['first_seen_at'] > report['reviewed_at']


def test_a_renamed_sample_is_unreviewed_under_its_new_name(live):
    first = live(_project('pytest review rename', {'pytest_rv_n1': 'Lung', 'pytest_rv_n2': 'Lung'}))
    _mark(first)
    second = _new_version(live, first, {'pytest_rv_n1': 'Lung', 'pytest_rv_n2_renamed': 'Lung'})
    assert _row(second)['unreviewed'] == 1
    assert _unreviewed_names(second) == ['pytest_rv_n2_renamed']


def test_a_deleted_sample_leaves_the_count(live):
    first = live(_project('pytest review delete', {'pytest_rv_d1': 'Lung', 'pytest_rv_d2': 'Lung',
                                                   'pytest_rv_d3': 'Lung'}))
    assert _row(first)['unreviewed'] == 3
    second = _new_version(live, first, {'pytest_rv_d1': 'Lung', 'pytest_rv_d2': 'Lung'})
    assert _row(second)['unreviewed'] == 2

    _mark(second)
    third = _new_version(live, second, {'pytest_rv_d1': 'Lung', 'pytest_rv_d2': 'Lung',
                                        'pytest_rv_d4': 'Lung'})
    assert _row(third)['unreviewed'] == 1
    fourth = _new_version(live, third, {'pytest_rv_d1': 'Lung', 'pytest_rv_d2': 'Lung'})
    assert _row(fourth)['unreviewed'] == 0


def test_not_maintained_moves_a_project_out_of_the_table_and_totals(live):
    public = live(_project('pytest review not maintained', {'pytest_rv_m1': 'Lung', 'pytest_rv_m2': 'Lung'}))
    private = live(_project('pytest review private nm', {'pytest_rv_p1': 'Lung'}, private='private'))
    before = coverage.corpus_report()
    assert _row(public) is not None
    private_count = before['not_harmonizable']

    _mark(public, 'not_maintained', 'pytest: the lab keeps its own sheet')
    _mark(private, 'not_maintained', 'pytest: private, owners maintain it')
    after = coverage.corpus_report()
    assert str(public['_id']) not in {p['project_id'] for p in after['projects']}
    assert after['samples'] == before['samples'] - 2
    assert after['unreviewed'] == before['unreviewed'] - 2
    listed = {p['project_id']: p for p in after['not_maintained']}
    assert listed[str(public['_id'])]['note'] == 'pytest: the lab keeps its own sheet'
    assert listed[str(public['_id'])]['samples'] == 2 and listed[str(public['_id'])]['by'] == 'pytest'
    assert listed[str(private['_id'])]['visibility'] == 'private'
    assert after['not_harmonizable'] == private_count - 1
    report = coverage.project_report(public['_id'])
    assert report['maintained'] is False and report['maintained_note'].startswith('pytest: the lab')

    _mark(public, 'maintained')
    _mark(private, 'maintained')
    restored = coverage.corpus_report()
    assert _row(public)['samples'] == 2
    assert restored['samples'] == before['samples']
    assert restored['not_harmonizable'] == private_count
    assert not {str(public['_id']), str(private['_id'])} & {p['project_id'] for p in restored['not_maintained']}


def test_a_mark_is_not_an_indexing_input(live):
    project = live(_project('pytest review digest', {'pytest_rv_g1': 'Lung'}))
    digest = project_digest(project)
    assert project['_id'] not in feature_index_drift()['stale']
    _mark(project)
    _mark(project, 'not_maintained', 'pytest')
    assert project_digest(project) == digest
    assert project['_id'] not in feature_index_drift()['stale']


def test_the_pages_show_review_state(request_factory, admin_user, live):
    project = live(_project('pytest review page', {'pytest_rv_v1': 'Lung', 'pytest_rv_v2': 'Lung'}))
    body = _get(request_factory, admin_user).content.decode()
    assert f'?project={project["_id"]}#unreviewed">2</a>' in body
    body = _get(request_factory, admin_user, f"/admin-harmonization/?project={project['_id']}").content.decode()
    assert 'Never marked reviewed.' in body and 'pytest_rv_v2' in body
    assert 'Mark reviewed' in body and 'Mark not maintained' in body

    _mark(project, 'not_maintained', 'pytest: deliberately left')
    body = _get(request_factory, admin_user).content.decode()
    assert '<h3>Not maintained</h3>' in body and 'pytest: deliberately left' in body
    body = _get(request_factory, admin_user, f"/admin-harmonization/?project={project['_id']}").content.decode()
    assert 'Mark maintained' in body


@pytest.fixture
def staff_and_member():
    from django.contrib.auth.models import User
    staff = User.objects.create_user(username=f'pytest_marker_{ObjectId()}', is_staff=True)
    member = User.objects.create_user(username=f'pytest_nonstaff_{ObjectId()}')
    try:
        yield staff, member
    finally:
        staff.delete()
        member.delete()


def test_marking_through_the_page_needs_staff_and_csrf_and_writes_one_mark(live, staff_and_member):
    from django.test import Client

    staff, member = staff_and_member
    project = live(_project('pytest review post', {'pytest_rv_s1': 'Lung'}))
    chain = {'version_chain_id': project['version_chain_id']}
    form = {'project': str(project['_id']), 'kind': 'reviewed'}

    outsider = Client(HTTP_HOST='localhost')
    outsider.force_login(member)
    response = outsider.post('/admin-harmonization/', form)
    assert response.status_code in (301, 302) and '/notfound/' in response['Location']
    assert marks_handle.count_documents(chain) == 0

    client = Client(HTTP_HOST='localhost', enforce_csrf_checks=True)
    client.force_login(staff)
    assert client.post('/admin-harmonization/', form).status_code == 403
    assert marks_handle.count_documents(chain) == 0

    assert client.get(f"/admin-harmonization/?project={project['_id']}").status_code == 200
    response = client.post('/admin-harmonization/',
                           dict(form, csrfmiddlewaretoken=client.cookies['csrftoken'].value))
    assert response.status_code == 302
    assert response['Location'].endswith(f"/admin-harmonization/?project={project['_id']}")
    marks = list(marks_handle.find(chain))
    assert len(marks) == 1
    assert marks[0]['kind'] == 'reviewed' and marks[0]['by'] == staff.username
    assert marks[0]['project_id'] == project['_id']


def test_bad_marks_through_the_page_write_nothing(request_factory, admin_user, live):
    project = live(_project('pytest review bad post', {'pytest_rv_b1': 'Lung'}))
    chain = {'version_chain_id': project['version_chain_id']}
    for form in ({'project': 'nope', 'kind': 'reviewed'},
                 {'kind': 'reviewed'},
                 {'project': str(project['_id']), 'kind': 'approved'},
                 {'project': str(project['_id'])},
                 {'project': str(project['_id']), 'kind': 'not_maintained', 'note': '   '},
                 {'project': str(ObjectId()), 'kind': 'reviewed'}):
        request = request_factory.post('/admin-harmonization/', form, HTTP_HOST='localhost')
        request.user = admin_user
        response = views.admin_harmonization(request)
        assert response.status_code in (301, 302), form
    assert marks_handle.count_documents(chain) == 0
    assert marks_handle.count_documents({'by': admin_user.username}) == 0


def test_the_mark_command_checks_and_dry_runs_before_it_writes(live, staff_and_member):
    from django.core.management import CommandError, call_command

    staff, member = staff_and_member
    project = live(_project('pytest review command', {'pytest_rv_c1': 'Lung'}))
    chain = {'version_chain_id': project['version_chain_id']}
    db = collection_handle_primary.database.name
    pid = str(project['_id'])

    for bad in ({'kind': 'not_maintained', 'by': staff.username},
                {'kind': 'reviewed', 'by': member.username},
                {'kind': 'reviewed', 'by': staff.username, 'expect_db': 'not-this-db'}):
        with pytest.raises(CommandError):
            call_command('harmonization_mark', project=[pid], **dict({'expect_db': db}, **bad),
                         apply=True, no_lock='pytest')
    with pytest.raises(CommandError):
        call_command('harmonization_mark', all_reviewable=True, kind='not_maintained', note='x',
                     by=staff.username, expect_db=db, apply=True, no_lock='pytest')
    with pytest.raises(CommandError):
        call_command('harmonization_mark', project=[str(ObjectId())], kind='reviewed',
                     by=staff.username, expect_db=db, apply=True, no_lock='pytest')
    assert marks_handle.count_documents(chain) == 0

    before = marks_handle.count_documents({})
    call_command('harmonization_mark', project=[pid], kind='reviewed', by=staff.username, expect_db=db)
    call_command('harmonization_mark', all_reviewable=True, kind='reviewed', by=staff.username, expect_db=db)
    assert marks_handle.count_documents({}) == before, 'a dry run wrote'

    call_command('harmonization_mark', project=[pid], kind='not_maintained', note='pytest reason',
                 by=staff.username, expect_db=db, apply=True, no_lock='pytest')
    mark = marks_handle.find_one(chain)
    assert mark['kind'] == 'not_maintained' and mark['note'] == 'pytest reason'
    assert mark['by'] == staff.username
    assert marks_handle.count_documents({}) == before + 1


def _every_collection_count():
    db = collection_handle_primary.database
    return {name: db[name].count_documents({}) for name in db.list_collection_names()}


def test_the_audit_command_prints_the_report_and_writes_nothing(live):
    from io import StringIO

    from django.core.management import call_command

    project = live(_project('pytest review audit', {'pytest_rv_u1': 'Lung',
                                                    'pytest_rv_u2': 'Nonsense Tumour Name'}))
    hidden = live(_project('pytest review audit nm', {'pytest_rv_u3': 'Lung'}, private='private'))
    _mark(hidden, 'not_maintained', 'pytest: audit sees why')

    before = _every_collection_count()
    text, as_json = StringIO(), StringIO()
    call_command('harmonization_audit', stdout=text)
    call_command('harmonization_audit', json=True, stdout=as_json)
    assert _every_collection_count() == before

    text = text.getvalue()
    assert 'pytest review audit' in text and 'pytest: audit sees why' in text
    report = json.loads(as_json.getvalue())
    row = next(p for p in report['projects'] if p['project_id'] == str(project['_id']))
    assert row['unreviewed'] == 2 and row['reviewed_at'] is None
    assert row['coverage']['cancer_type'].get('unmappable') == 1
    assert any(p['project_id'] == str(hidden['_id']) and p['note'] == 'pytest: audit sees why'
               for p in report['not_maintained'])


def _post(request_factory, user, form):
    request = request_factory.post('/admin-harmonization/', form, HTTP_HOST='localhost')
    request.user = user
    return views.admin_harmonization(request)


def test_a_unused_source_is_added_listed_and_cleared_through_the_page(request_factory, admin_user, live):
    from io import StringIO

    from django.core.management import call_command

    project = live(_project('pytest review known source', {'pytest_rv_k1': 'Lung'}))
    pid = str(project['_id'])
    chain = {'version_chain_id': project['version_chain_id']}
    source = 'pytest dbGaP phs000000 controlled tables Sample_Attributes.TISSUE, Subject.SEX'
    _post(request_factory, admin_user, {'project': pid, 'kind': 'unused_source',
                                        'fields': ['specimen_site', 'sex'], 'source': source,
                                        'note': 'pytest: not requested'})
    _post(request_factory, admin_user, {'project': pid, 'kind': 'unused_source',
                                        'fields': ['age'], 'source': 'pytest supplement'})

    known = _row(project)['unused_sources']
    assert [k['fields'] for k in known] == [['specimen_site', 'sex'], ['age']]
    assert known[0]['source'] == source and known[0]['by'] == admin_user.username
    assert coverage.project_report(project['_id'])['unused_sources'] == known
    body = _get(request_factory, admin_user).content.decode()
    assert f'?project={pid}#unused-sources" class="unused-source"' in body
    body = _get(request_factory, admin_user, f'/admin-harmonization/?project={pid}').content.decode()
    assert source in body and f'value="{known[0]["mark_id"]}"' in body
    text = StringIO()
    call_command('harmonization_audit', stdout=text)
    assert source in text.getvalue() and 'specimen_site 1/0/0 [not used]' in text.getvalue()

    _post(request_factory, admin_user, {'project': pid, 'kind': 'unused_source_cleared',
                                        'mark': known[0]['mark_id']})
    assert [k['fields'] for k in _row(project)['unused_sources']] == [['age']]
    # Clearing is a new mark; the cleared one stays readable.
    assert marks_handle.count_documents(dict(chain, kind='unused_source')) == 2
    assert marks_handle.count_documents(dict(chain, kind='unused_source_cleared')) == 1


def test_bad_unused_sources_write_nothing(request_factory, admin_user, live, staff_and_member):
    from django.core.management import CommandError, call_command

    staff, _ = staff_and_member
    project = live(_project('pytest review bad known source', {'pytest_rv_q1': 'Lung'}))
    other = live(_project('pytest review other known source', {'pytest_rv_q2': 'Lung'}))
    pid = str(project['_id'])
    chain = {'version_chain_id': project['version_chain_id']}
    foreign = record_mark(other['version_chain_id'], other['_id'], 'unused_source', 'pytest',
                          fields=['sex'], source='pytest elsewhere')
    for form in ({'project': pid, 'kind': 'unused_source', 'fields': ['cancer type'], 'source': 'x'},
                 {'project': pid, 'kind': 'unused_source', 'fields': ['sex', 'not_a_field'], 'source': 'x'},
                 {'project': pid, 'kind': 'unused_source', 'source': 'x'},
                 {'project': pid, 'kind': 'unused_source', 'fields': ['sex'], 'source': '  '},
                 {'project': pid, 'kind': 'unused_source_cleared', 'mark': 'nope'},
                 {'project': pid, 'kind': 'unused_source_cleared'},
                 {'project': pid, 'kind': 'unused_source_cleared', 'mark': str(ObjectId())},
                 {'project': pid, 'kind': 'unused_source_cleared', 'mark': str(foreign['_id'])}):
        assert _post(request_factory, admin_user, form).status_code in (301, 302), form
    assert marks_handle.count_documents(chain) == 0

    db = collection_handle_primary.database.name
    for bad in ({'kind': 'unused_source', 'fields': 'sex,tumour_site', 'source': 'x'},
                {'kind': 'unused_source', 'fields': 'sex'},
                {'kind': 'unused_source_cleared', 'mark': str(foreign['_id'])}):
        with pytest.raises(CommandError):
            call_command('harmonization_mark', project=[pid], by=staff.username, expect_db=db,
                         apply=True, no_lock='pytest', **bad)
    assert marks_handle.count_documents(chain) == 0

    call_command('harmonization_mark', project=[pid], kind='unused_source', fields='specimen_site,sex',
                 source='pytest dbGaP', by=staff.username, expect_db=db, apply=True, no_lock='pytest')
    mark = marks_handle.find_one(dict(chain, kind='unused_source'))
    assert mark['fields'] == ['specimen_site', 'sex'] and mark['source'] == 'pytest dbGaP'
    call_command('harmonization_mark', project=[pid], kind='unused_source_cleared', mark=str(mark['_id']),
                 by=staff.username, expect_db=db, apply=True, no_lock='pytest')
    assert _row(project)['unused_sources'] == []
    with pytest.raises(CommandError):
        call_command('harmonization_mark', project=[pid], kind='unused_source_cleared', mark=str(mark['_id']),
                     by=staff.username, expect_db=db, apply=True, no_lock='pytest')
    assert marks_handle.count_documents(chain) == 2
