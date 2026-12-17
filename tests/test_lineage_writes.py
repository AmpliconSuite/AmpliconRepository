"""Tests for the write half of caper.lineage and the paths that call it.

One rule governs all of it, and every test here is a consequence of it:

    Pointers are structure.  is_latest is position.  status is state.

A deletion never rewrites a pointer and never renumbers an ordinal.  The
deleted version stays a node of the chain whose payload is gone -- which is
what keeps its URL resolving, and what lets a history table say "version 2
deleted, version 3 current" instead of quietly rendering two versions where
there were three.

The transition names (T1, T2, T3, T7, T8, T9) are the spec's, kept because the
shapes are easier to talk about with names than with prose.
"""

import pytest
from bson import ObjectId

from caper import lineage, utils, version_purge, views
from caper.project_status import (classify, status_after, TOMBSTONE,
                                  SUPERSEDED, LIVE)
from caper.project_version_cleanup import (
    build_deleted_version_tombstone,
    iter_gridfs_file_ids,
)

from test_project_version_cleanup import FakeGridFS, FakeHistoryCollection


@pytest.fixture
def tombstone_marks():
    """What makes classify() call a document a TOMBSTONE."""
    return {'delete': True, 'current': False,
            'version_deleted_from_history': True, 'payload_purged': True}


def version(chain, ordinal, previous=None, is_latest=False, **extra):
    doc = {'_id': ObjectId(), 'version_chain_id': chain,
           'version_ordinal': ordinal, 'is_latest': is_latest,
           'previous_version_id': previous, 'next_version_id': None,
           'project_name': 'p', 'date': f'2026-0{min(ordinal, 9)}-01T00:00:00.000000'}
    doc.update(extra)
    return doc


def linked(count, **head_extra):
    """A chain of *count* versions with every pointer wired up."""
    members = []
    chain = None
    for ordinal in range(1, count + 1):
        previous = members[-1]['_id'] if members else None
        doc = version(chain, ordinal, previous, is_latest=(ordinal == count))
        if chain is None:
            chain = doc['_id']
            doc['version_chain_id'] = chain
        if members:
            members[-1]['next_version_id'] = doc['_id']
        members.append(doc)
    members[-1].update(head_extra)
    return members


# ---------------------------------------------------------------------------
# T1 / T9 -- a new version joins the chain
# ---------------------------------------------------------------------------

def test_a_project_with_no_history_becomes_a_chain_of_one():
    new_id = ObjectId()
    fields, updates = lineage.plan_new_version([], new_id)
    assert updates == {}
    assert fields == {'version_chain_id': new_id, 'previous_version_id': None,
                      'next_version_id': None, 'version_ordinal': 1,
                      'is_latest': True}


def test_the_chain_is_named_by_its_oldest_member_so_a_rebuild_agrees():
    """Derivable from the data rather than minted.

    The backfill computes the same value from previous_versions[]; if the id
    were random the two would never agree and there would be nothing to check.
    """
    members = linked(3)
    fields, _ = lineage.plan_new_version(members, ObjectId())
    assert fields['version_chain_id'] == members[0]['_id']


def test_a_new_version_is_appended_after_the_highest_ordinal():
    members = linked(3)
    new_id = ObjectId()
    fields, updates = lineage.plan_new_version(members, new_id)

    assert fields['version_ordinal'] == 4
    assert fields['previous_version_id'] == members[-1]['_id']
    assert fields['is_latest'] is True
    # On an undeleted chain the predecessor and the outgoing head are the same
    # document, so both fields land in one update.
    assert updates == {members[-1]['_id']: {'next_version_id': new_id,
                                            'is_latest': False}}


def test_ordinals_count_from_the_high_water_mark_not_the_member_count():
    """A chain that has had a version deleted still contains it.

    Ordinals are identity, so they are never reused. Counting from len(members)
    would hand the new version an ordinal some other version already holds the
    moment anything is ever removed from the collection.
    """
    members = linked(3)
    members.pop(1)                       # as if ordinal 2 were gone entirely
    fields, _ = lineage.plan_new_version(members, ObjectId())
    assert fields['version_ordinal'] == 4


def test_the_predecessor_may_be_a_tombstone(tombstone_marks):
    """T9: re-populating an emptied project.

    A deleted version is a legitimate previous_version_id. The history then
    reads "version 1 deleted, version 2 current" -- true, and the thing the
    array encoding cannot express at all.
    """
    members = linked(1)
    members[0].update(tombstone_marks)
    fields, updates = lineage.plan_new_version(members, ObjectId())
    assert list(updates) == [members[0]['_id']]
    assert fields['version_ordinal'] == 2


# ---------------------------------------------------------------------------
# Finding the chain to extend -- and refusing to guess
# ---------------------------------------------------------------------------

def test_no_predecessors_means_a_new_chain():
    assert lineage.predecessor_chain(FakeHistoryCollection([]), []) == []
    assert lineage.predecessor_chain(FakeHistoryCollection([]), None) == []


def test_an_unpointered_predecessor_leaves_the_new_version_unpointered():
    """The safety property the read switch was measured against.

    Pointering the new version alone would strand its predecessors: it would
    read its history from a chain of one and render a project with no history,
    while the array it inherited names every version it has. Leaving both on
    the array path keeps them together, and the backfill is what gives such a
    chain pointers. 26 documents on dev are in this state, 0 on prod.
    """
    old = {'_id': ObjectId(), 'project_name': 'p'}
    collection = FakeHistoryCollection([old])
    assert lineage.predecessor_chain(
        collection, [{'linkid': str(old['_id'])}]) is None


def test_references_spanning_two_chains_are_refused_rather_than_picked_from():
    first, second = linked(1), linked(1)
    collection = FakeHistoryCollection(first + second)
    assert lineage.predecessor_chain(
        collection, [{'linkid': str(first[0]['_id'])},
                     {'linkid': str(second[0]['_id'])}]) is None


def test_the_chain_is_read_from_the_pointers_not_from_the_array():
    """The array names one member; the chain read back has all of them.

    This is what makes "nothing orders previous_versions[]" stop mattering:
    the predecessor is the highest ordinal in the chain, however the array that
    led there happened to be sorted.
    """
    members = linked(3)
    collection = FakeHistoryCollection(members)
    found = lineage.predecessor_chain(
        collection, [{'linkid': str(members[0]['_id'])}])
    assert [d['_id'] for d in found] == [d['_id'] for d in members]


def test_link_new_version_writes_both_ends():
    members = linked(2)
    new_id = ObjectId()
    collection = FakeHistoryCollection(members + [{'_id': new_id, 'project_name': 'p'}])

    written = lineage.link_new_version(
        collection, new_id, [{'linkid': str(members[0]['_id'])}])

    assert written['version_ordinal'] == 3
    new_doc = collection.docs[str(new_id)]
    assert new_doc['previous_version_id'] == members[-1]['_id']
    assert new_doc['is_latest'] is True
    old_head = collection.docs[str(members[-1]['_id'])]
    assert old_head['is_latest'] is False
    assert old_head['next_version_id'] == new_id


def test_link_new_version_leaves_a_refused_chain_completely_alone():
    old = {'_id': ObjectId(), 'project_name': 'p'}
    new_id = ObjectId()
    collection = FakeHistoryCollection([old, {'_id': new_id, 'project_name': 'p'}])

    assert lineage.link_new_version(
        collection, new_id, [{'linkid': str(old['_id'])}]) == {}
    assert 'version_chain_id' not in collection.docs[str(new_id)]
    assert 'is_latest' not in collection.docs[str(old['_id'])]


def test_unlink_restores_the_predecessor_as_head():
    """The rollback path: aggregation failed, the old version comes back.

    Without this the chain keeps a head the user was told had failed.
    """
    members = linked(2)
    new_id = ObjectId()
    collection = FakeHistoryCollection(members + [{'_id': new_id, 'project_name': 'p'}])
    lineage.link_new_version(collection, new_id, [{'linkid': str(members[0]['_id'])}])

    lineage.unlink_new_version(collection, new_id)

    assert 'version_chain_id' not in collection.docs[str(new_id)]
    assert 'version_ordinal' not in collection.docs[str(new_id)]
    restored = collection.docs[str(members[-1]['_id'])]
    assert restored['is_latest'] is True
    assert restored['next_version_id'] is None


def test_unlink_is_a_no_op_on_a_document_that_was_never_linked():
    doc = {'_id': ObjectId(), 'project_name': 'p'}
    collection = FakeHistoryCollection([doc])
    assert lineage.unlink_new_version(collection, doc['_id']) == {}


# ---------------------------------------------------------------------------
# T2 / T3 / T7 / T8 -- planning a deletion
# ---------------------------------------------------------------------------

def test_deleting_a_middle_version_touches_nothing_else():
    """T2. The head is untouched, the neighbours are untouched, and the victim
    keeps the ordinal it has always had -- renumbering would move every
    downstream version and invalidate every audit event naming the old one."""
    members = linked(3)
    plan = lineage.plan_deletion(members, members[1]['_id'])
    assert plan.promoted_id is None
    assert plan.victim_keeps_head is False
    assert plan.chain_emptied is False


def test_deleting_the_head_promotes_the_highest_surviving_ordinal():
    members = linked(3)
    plan = lineage.plan_deletion(members, members[2]['_id'])
    assert plan.promoted_id == members[1]['_id']
    assert plan.victim_keeps_head is False


def test_promotion_skips_versions_that_are_already_tombstones(tombstone_marks):
    """T7 in its non-terminal form: the version below the head is gone."""
    members = linked(3)
    members[1].update(tombstone_marks)
    plan = lineage.plan_deletion(members, members[2]['_id'])
    assert plan.promoted_id == members[0]['_id']


def test_promotion_ignores_the_order_the_array_happened_to_be_in():
    """The hazard this replaces: promotion used to be previous_versions[-1].

    Nothing orders that array, and production has same-day version pairs where
    a date sort ties as well. Here the chain arrives with its members shuffled
    and the answer is still the highest ordinal.
    """
    members = linked(3)
    shuffled = [members[1], members[2], members[0]]
    plan = lineage.plan_deletion(shuffled, members[2]['_id'])
    assert plan.promoted_id == members[1]['_id']


def test_deleting_the_last_survivor_leaves_it_holding_the_head(tombstone_marks):
    """T7. An empty project still has a current version to render and restore
    into; it just has no payload behind it."""
    members = linked(2)
    members[0].update(tombstone_marks)
    plan = lineage.plan_deletion(members, members[1]['_id'])
    assert plan.promoted_id is None
    assert plan.victim_keeps_head is True
    assert plan.chain_emptied is True


def test_deleting_the_only_version_is_the_same_shape():
    """T8, the degenerate case of T7 -- and the one the old code got wrong."""
    members = linked(1)
    plan = lineage.plan_deletion(members, members[0]['_id'])
    assert plan.promoted_id is None
    assert plan.victim_keeps_head is True
    assert plan.chain_emptied is True


def test_there_is_no_plan_without_pointers():
    """The signal to the caller that it should keep doing what it did before."""
    assert lineage.plan_deletion(None, ObjectId()) is None
    assert lineage.plan_deletion([], ObjectId()) is None
    assert lineage.plan_deletion(linked(2), ObjectId()) is None


def test_pointer_fields_carries_every_one_of_them():
    """A tombstone is written with replace_one, so anything not named is lost.

    Dropping these is exactly why both tombstones on production sit in chains
    of their own, invisible to every pointer read.
    """
    members = linked(2)
    fields = lineage.pointer_fields(members[1], is_latest=False)
    assert set(fields) == set(lineage.POINTER_FIELDS)
    assert fields['version_ordinal'] == 2
    assert fields['previous_version_id'] == members[0]['_id']
    assert fields['is_latest'] is False
    assert lineage.pointer_fields({'_id': ObjectId()}) == {}


# ---------------------------------------------------------------------------
# Through delete_project_version() -- the write paths themselves
# ---------------------------------------------------------------------------

def payload(doc):
    doc['tarfile'] = ObjectId()
    return doc


def chain_project(count, member_username):
    """*count* linked versions with payloads and the array kept in step."""
    members = linked(count)
    for ordinal, member in enumerate(members, start=1):
        member.update({'private': 'private', 'project_members': [member_username],
                       'delete': ordinal != count, 'current': ordinal == count,
                       'runs': {}, 'AA_version': f'AA-{ordinal}'})
        payload(member)
    members[-1]['previous_versions'] = [
        {'date': m['date'], 'linkid': str(m['_id']), 'AA_version': m['AA_version']}
        for m in members[:-1]]
    return members


def run_delete(monkeypatch, request_factory, user, members, victim):
    collection = FakeHistoryCollection(members)
    fs = FakeGridFS()
    monkeypatch.setattr(utils, 'collection_handle', collection)
    monkeypatch.setattr(views, 'collection_handle', collection)
    monkeypatch.setattr(views, 'delete_gridfs_file', fs.delete)
    # version_purge resolves its handles from utils at call time, so the fakes
    # have to be there too.
    monkeypatch.setattr(utils, 'delete_gridfs_file', fs.delete)
    # The payload is purged off the request thread now. Run it inline so these
    # tests stay about *what* a deletion does rather than when it finishes;
    # that the tombstone is written first is asserted in test_version_purge.
    monkeypatch.setattr(version_purge._thread_executor, 'submit',
                        lambda fn, *a, task_label=None, **kw: fn(*a, **kw))

    head_id = str(members[-1]['_id'])
    request = request_factory.post(f'/project/{head_id}/delete_version/{victim}')
    request.user = user
    response = views.delete_project_version(request, head_id, str(victim))
    return response, collection, fs


def test_deleting_the_only_version_purges_the_payload_and_writes_a_tombstone(
        monkeypatch, request_factory, test_user):
    """T8, and the reason invariant I18 exists.

    This path used to spell the tombstone marker by hand and skip everything
    else: no GridFS purge, no payload_purged, no redirect. The document it left
    classified as SUPERSEDED and stayed resolvable with its entire payload
    still stored and still billed, while the log line said the project was
    fully removed. Measured on prod 2026-08-27: 0 documents in that state, so
    the path was unexercised rather than damaging -- but it was not correct.
    """
    members = chain_project(1, test_user.username)
    tarfile_id = members[0]['tarfile']

    response, collection, fs = run_delete(
        monkeypatch, request_factory, test_user, members, members[0]['_id'])

    assert response.status_code == 200
    tombstone = collection.docs[str(members[0]['_id'])]
    assert classify(tombstone) == TOMBSTONE
    assert tombstone['payload_purged'] is True
    assert str(tarfile_id) in fs.deleted
    # Nowhere to redirect to: the URL resolves to the deleted version rather
    # than forwarding, which is the difference between an empty project and an
    # absent one.
    assert 'redirect_to_project' not in tombstone
    # And it is still the chain's position-in-time, so the project can be
    # restored into and re-populated.
    assert tombstone['is_latest'] is True
    assert tombstone['version_chain_id'] == members[0]['version_chain_id']
    assert tombstone['version_ordinal'] == 1


def test_the_sole_version_path_no_longer_leaves_a_resolvable_superseded_document(
        monkeypatch, request_factory, test_user):
    """The precise defect, stated as the state it used to produce.

    Also invariants I8 and I14: a tombstone names no GridFS file. The document
    it left behind was SUPERSEDED, reachable by URL, and still named every file
    it had ever uploaded -- which is what made "project fully removed" false in
    both directions at once.
    """
    members = chain_project(1, test_user.username)
    _response, collection, _fs = run_delete(
        monkeypatch, request_factory, test_user, members, members[0]['_id'])

    left = collection.docs[str(members[0]['_id'])]
    assert classify(left) != SUPERSEDED
    assert list(iter_gridfs_file_ids(left)) == []


def test_deleting_the_head_promotes_by_ordinal_and_moves_only_is_latest(
        monkeypatch, request_factory, test_user):
    """T3. The tombstone keeps its ordinal and its neighbours keep pointing at
    it, so the promoted version ends up is_latest=True *with* a
    next_version_id. That is the shape, not a violation."""
    members = chain_project(2, test_user.username)
    head, older = members[1], members[0]

    response, collection, fs = run_delete(
        monkeypatch, request_factory, test_user, members, head['_id'])

    assert response.status_code == 200
    promoted = collection.docs[str(older['_id'])]
    tombstone = collection.docs[str(head['_id'])]

    assert classify(promoted) == LIVE
    assert promoted['is_latest'] is True
    assert promoted['next_version_id'] == head['_id']      # unchanged
    assert promoted['version_ordinal'] == 1                # never renumbered

    assert classify(tombstone) == TOMBSTONE
    assert tombstone['is_latest'] is False
    assert tombstone['version_ordinal'] == 2
    assert tombstone['previous_version_id'] == older['_id']
    assert tombstone['version_chain_id'] == older['version_chain_id']
    assert str(head['tarfile']) in fs.deleted


def test_a_deleted_head_still_appears_in_the_history_it_was_deleted_from(
        monkeypatch, request_factory, test_user):
    """The point of keeping the tombstone in the chain.

    The array cannot say "this version was deleted", so before the pointers the
    only way to find a deleted version was a separate lookup by
    redirect_to_project. Now it is simply a member.
    """
    members = chain_project(2, test_user.username)
    _response, collection, _fs = run_delete(
        monkeypatch, request_factory, test_user, members, members[1]['_id'])

    promoted = collection.docs[str(members[0]['_id'])]
    entries, _msg = utils.previous_versions(promoted)

    rows = {e['linkid']: e for e in entries}
    assert set(rows) == {str(members[0]['_id']), str(members[1]['_id'])}
    assert rows[str(members[1]['_id'])]['version_deleted_from_history'] is True


def test_deleting_a_middle_version_leaves_the_head_alone(
        monkeypatch, request_factory, test_user):
    """T2 through the view: the head keeps its flag, its ordinal and its
    pointers, and only the victim's document changes."""
    members = chain_project(3, test_user.username)
    head, victim = members[2], members[1]

    response, collection, fs = run_delete(
        monkeypatch, request_factory, test_user, members, victim['_id'])

    assert response.status_code == 200
    unchanged = collection.docs[str(head['_id'])]
    assert unchanged['is_latest'] is True
    assert unchanged['version_ordinal'] == 3
    assert unchanged['previous_version_id'] == victim['_id']

    tombstone = collection.docs[str(victim['_id'])]
    assert classify(tombstone) == TOMBSTONE
    assert tombstone['version_ordinal'] == 2
    assert tombstone['next_version_id'] == head['_id']
    assert str(victim['tarfile']) in fs.deleted


def test_an_unpointered_project_still_deletes_the_way_it_always_did(
        monkeypatch, request_factory, test_user):
    """No pointers, no plan: the array decides, exactly as before.

    26 documents on dev are unpointered. Their delete button must keep working.
    """
    members = chain_project(2, test_user.username)
    for member in members:
        for field in lineage.POINTER_FIELDS:
            member.pop(field, None)

    response, collection, fs = run_delete(
        monkeypatch, request_factory, test_user, members, members[1]['_id'])

    assert response.status_code == 200
    promoted = collection.docs[str(members[0]['_id'])]
    assert classify(promoted) == LIVE
    assert classify(collection.docs[str(members[1]['_id'])]) == TOMBSTONE


def test_an_emptied_project_still_resolves_by_url(
        monkeypatch, request_factory, test_user):
    """Deleting every version leaves an empty project, not an absent one.

    The tombstone has no redirect_to_project -- there is nowhere to forward to
    -- so get_one_project() has to return the tombstone itself rather than
    None. If it returned None the URL would 404 and the project would be gone
    in the only sense a visitor can observe, which is exactly the distinction
    the terminal deletion is written to preserve.
    """
    members = chain_project(1, test_user.username)
    _response, collection, _fs = run_delete(
        monkeypatch, request_factory, test_user, members, members[0]['_id'])

    resolved = utils.get_one_project(str(members[0]['_id']))

    assert resolved is not None, 'the emptied project 404s'
    assert resolved['_id'] == members[0]['_id']
    assert classify(resolved) == TOMBSTONE


def test_an_emptied_project_reads_as_empty_rather_than_as_broken(
        monkeypatch, request_factory, test_user):
    """The project page's own emptiness test, applied to what deletion leaves.

    A tombstone carries no 'runs', which is what makes is_empty_project true
    and what routes the page around the metadata and charting work rather than
    into it with nothing to work on.
    """
    members = chain_project(1, test_user.username)
    _response, collection, _fs = run_delete(
        monkeypatch, request_factory, test_user, members, members[0]['_id'])
    tombstone = collection.docs[str(members[0]['_id'])]

    # The expression from project_page(), applied to the document it would get.
    is_empty_project = (
        ('EMPTY?' in tombstone and tombstone['EMPTY?'] is True)
        or (not tombstone.get('runs'))
        or (len(tombstone.get('runs', {})) == 0))
    assert is_empty_project

    # Nothing on the document sends the page down another branch first.
    assert 'FINISHED?' not in tombstone
    assert tombstone.get('aggregation_failed') is None
    assert 'redirect_to_project' not in tombstone


def test_the_emptied_projects_history_says_the_version_was_deleted(
        monkeypatch, request_factory, test_user):
    """One row, marked deleted, and nothing offered for promotion.

    The history table is the only thing left that says what happened to this
    project, so it has to say it.
    """
    members = chain_project(1, test_user.username)
    _response, collection, _fs = run_delete(
        monkeypatch, request_factory, test_user, members, members[0]['_id'])
    tombstone = collection.docs[str(members[0]['_id'])]

    entries, msg = utils.previous_versions(tombstone)

    assert msg is None, 'there is no newer version to point at'
    assert [e['linkid'] for e in entries] == [str(members[0]['_id'])]
    assert entries[0]['version_deleted_from_history'] is True

    # project_page builds the promote control from the rows that are not
    # deleted, and there are none.
    active = [e for e in entries if not e.get('version_deleted_from_history')]
    assert active == []


def test_an_unreadable_history_stops_the_delete_rather_than_purging(
        monkeypatch, request_factory, test_user):
    """The one case where refusing is the safe answer.

    An unpointered document whose array holds only the pre-April-2024 encoding
    -- the whole entry serialised into the linkid -- names a predecessor that
    cannot be resolved. Treating that as "no previous versions" would take the
    terminal branch and purge the payload of a project whose own history says
    it has a predecessor.
    """
    members = chain_project(2, test_user.username)
    for member in members:
        for field in lineage.POINTER_FIELDS:
            member.pop(field, None)
    members[-1]['previous_versions'] = ['[{"date": "2024-01-01T00:00:00"}]']

    response, collection, fs = run_delete(
        monkeypatch, request_factory, test_user, members, members[1]['_id'])

    assert response.status_code == 409
    assert fs.deleted == []
    assert classify(collection.docs[str(members[1]['_id'])]) != TOMBSTONE


# ---------------------------------------------------------------------------
# The one tombstone-creation routine
# ---------------------------------------------------------------------------

def test_the_tombstone_routine_carries_the_pointers_across_the_replace():
    members = linked(2)
    tombstone = build_deleted_version_tombstone(
        members[1], members[0], 'someone', '2026-08-27T00:00:00.000000',
        is_latest=False)
    for field in lineage.POINTER_FIELDS:
        assert field in tombstone
    assert tombstone['version_ordinal'] == 2
    assert tombstone['is_latest'] is False


def test_the_tombstone_routine_takes_no_successor_for_a_terminal_delete():
    members = linked(1)
    members[0].update({'private': 'public', 'project_members': ['someone']})
    tombstone = build_deleted_version_tombstone(
        members[0], None, 'someone', '2026-08-27T00:00:00.000000', is_latest=True)

    assert classify(tombstone) == TOMBSTONE
    assert 'redirect_to_project' not in tombstone
    # Membership and visibility come from the deleted document itself, because
    # there is no surviving version to inherit them from.
    assert tombstone['private'] == 'public'
    assert tombstone['project_members'] == ['someone']


# ---------------------------------------------------------------------------
# The status a half-write computes has to come from the document as it is now
# ---------------------------------------------------------------------------

class OneWriteBehind:
    """A collection whose reads lag, the way a DocumentDB secondary does.

    find_one() serves the value from before the most recent write.  This is not
    an exotic failure mode to simulate: reads through collection_handle are
    SECONDARY_PREFERRED, and against caper-dev on 2026-08-28 a read issued
    straight after a write returned the previous value 34 times out of 40.
    """

    def __init__(self, document):
        self.committed = dict(document)
        self.pending = dict(document)

    def find_one(self, query, projection=None):
        served = dict(self.committed)
        self.committed = dict(self.pending)     # catches up, one read late
        if projection:
            return {key: served[key] for key in projection if key in served}
        return served

    def update_one(self, query, update):
        self.pending.update(update.get('$set', {}))


def test_a_half_write_reads_its_flags_from_the_primary(monkeypatch):
    """project_delete() must not compute status from a stale replica.

    An edit calls project_update() and then project_delete(). The first clears
    'current'; the second sets 'delete' and recomputes the status from what it
    reads. Reading a replica that is one write behind, it sees current=True and
    writes SOFT_DELETED onto a document whose flags now say SUPERSEDED -- which
    is exactly what one of two re-aggregations produced on dev on 2026-08-28,
    the same code decided by replica lag.
    """
    project_id = ObjectId()
    # As project_update() has just left it: superseded, not soft-deleted.
    primary = OneWriteBehind({'_id': project_id, 'delete': False, 'current': False})
    monkeypatch.setattr(utils, 'collection_handle_primary', primary)

    # What the view was handed: the pre-update read, one write out of date.
    stale = {'_id': project_id, 'delete': False, 'current': True}

    assert status_after(stale, delete=True) == 'SOFT_DELETED', \
        'the stale document is what produces the wrong answer'
    assert status_after(utils.current_flags(stale), delete=True) == SUPERSEDED, \
        'reading the flags from the primary produces the right one'


def test_reading_the_flags_keeps_the_rest_of_the_document(monkeypatch):
    """Only the two flags come from the primary; the caller's document stands.

    The view still needs the fields it already read -- members, visibility,
    name -- and re-fetching the whole document to get two booleans would cost
    a full project read on every delete.
    """
    project_id = ObjectId()
    monkeypatch.setattr(utils, 'collection_handle_primary',
                        OneWriteBehind({'_id': project_id, 'delete': True,
                                        'current': False}))
    project = {'_id': project_id, 'delete': False, 'current': True,
               'project_name': 'p', 'project_members': ['someone']}

    flags = utils.current_flags(project)
    assert flags['project_members'] == ['someone']
    assert flags['project_name'] == 'p'
    assert (flags['delete'], flags['current']) == (True, False)


def test_an_unreadable_primary_falls_back_to_the_document_in_hand(monkeypatch):
    """A missing row must not crash the delete.

    find_one() returning None means the document is gone from under us. There
    is nothing better to compute from than what the caller already read, and
    raising here would turn a stale status into a failed request.
    """
    class Missing:
        def find_one(self, query, projection=None):
            return None

    monkeypatch.setattr(utils, 'collection_handle_primary', Missing())
    project = {'_id': ObjectId(), 'delete': False, 'current': True}
    assert utils.current_flags(project) == project


# ---------------------------------------------------------------------------
# Deleting from a chain that already holds a tombstone
# ---------------------------------------------------------------------------
#
# Every transition test above starts from a clean chain, and on a clean chain
# "the highest surviving ordinal" and "the highest ordinal" are the same
# document. They stop being the same the moment one version has already been
# deleted, which is the ordinary case after any project has been tidied once.
# Deleting the head then promoted the tombstone on dev, 2026-08-28.

def test_promotion_skips_a_tombstone_and_takes_the_live_version(tombstone_marks):
    """Ordinal 2 is deleted, then ordinal 3. Ordinal 1 is what survives."""
    members = linked(3)
    members[1].update(tombstone_marks)
    plan = lineage.plan_deletion(members, members[2]['_id'])
    assert plan.promoted_id == members[0]['_id'], \
        'a deleted version cannot be promoted back into being the current one'
    assert plan.chain_emptied is False


def test_promotion_reads_the_markers_through_the_projection(tombstone_marks):
    """The predicate has to survive the projection the caller actually uses.

    plan_deletion() is handed whatever chain_members() fetched, and
    chain_members() fetches POINTER_PROJECTION. If a field is_tombstone() reads
    is not in that projection, every tombstone reads as a survivor -- and the
    planner is perfectly correct in isolation while being wrong in the only
    place it is called from.
    """
    members = linked(3)
    members[1].update(tombstone_marks)
    collection = FakeHistoryCollection(members)

    projected = list(collection.find({'version_chain_id': members[0]['_id']},
                                     lineage.POINTER_PROJECTION))
    plan = lineage.plan_deletion(projected, members[2]['_id'])
    assert plan.promoted_id == members[0]['_id'], \
        'POINTER_PROJECTION dropped a field is_tombstone() needs'


def test_deleting_the_head_of_an_all_tombstone_chain_empties_it(tombstone_marks):
    """Nothing survives, so nothing is promoted and the chain is emptied."""
    members = linked(3)
    members[0].update(tombstone_marks)
    members[1].update(tombstone_marks)
    plan = lineage.plan_deletion(members, members[2]['_id'])
    assert plan.promoted_id is None
    assert plan.victim_keeps_head is True
    assert plan.chain_emptied is True


def test_deleting_a_middle_version_beside_a_tombstone_promotes_nothing(tombstone_marks):
    """A non-head deletion never promotes, tombstones in the chain or not."""
    members = linked(3)
    members[0].update(tombstone_marks)
    plan = lineage.plan_deletion(members, members[1]['_id'])
    assert plan.promoted_id is None
    assert plan.victim_keeps_head is False
    assert plan.chain_emptied is False


def test_every_field_the_planner_reads_is_in_the_projection(tombstone_marks):
    """The general form, so the next field added does not repeat this.

    Runs the planner over a chain projected down to POINTER_PROJECTION and over
    the same chain in full, and requires the same answer. A field the planner
    starts reading without adding it here makes the two disagree.
    """
    members = linked(4)
    members[1].update(tombstone_marks)
    members[2].update(tombstone_marks)
    collection = FakeHistoryCollection(members)
    projected = list(collection.find({'version_chain_id': members[0]['_id']},
                                     lineage.POINTER_PROJECTION))

    for victim in members:
        assert (lineage.plan_deletion(projected, victim['_id'])
                == lineage.plan_deletion(members, victim['_id'])), \
            f'the projection changes the plan for {victim["version_ordinal"]}'


# ---------------------------------------------------------------------------
# T9 after a promotion: the predecessor and the outgoing head are not the same
# ---------------------------------------------------------------------------

def test_a_new_version_after_a_promotion_takes_the_flag_from_the_real_head(
        tombstone_marks):
    """Ordinal 3 ends the chain; ordinal 1 holds is_latest. Both must move.

    This is the chain left by deleting the head of a three-version project:
    ordinal 3 is a tombstone that still terminates the pointer list, and
    ordinal 1 was promoted into the head. Appending to it has to attach after
    ordinal 3 and take the flag off ordinal 1 -- clearing it on ordinal 3, which
    never had it, leaves two heads.
    """
    members = linked(3)
    members[2].update(tombstone_marks, is_latest=False)
    members[0]['is_latest'] = True                     # promoted
    new_id = ObjectId()

    fields, updates = lineage.plan_new_version(members, new_id)

    assert fields['previous_version_id'] == members[2]['_id'], \
        'the new version comes after the highest ordinal, tombstone or not'
    assert fields['version_ordinal'] == 4
    assert updates[members[2]['_id']] == {'next_version_id': new_id}
    assert updates[members[0]['_id']] == {'is_latest': False}, \
        'the promoted version is the one that gives up the head'


def test_appending_to_an_emptied_chain_leaves_exactly_one_head(tombstone_marks):
    """T9 proper: every member deleted, then a new upload.

    The emptied chain's head is whichever version was current when the last
    deletion landed -- ordinal 1 here, because a head deletion promoted it
    before it was itself deleted. Applying the plan must leave the new version
    as the only is_latest member, which is what I3 and I16 require.
    """
    members = linked(3)
    for member in members:
        member.update(tombstone_marks)
    members[2]['is_latest'] = False
    members[0]['is_latest'] = True
    new_id = ObjectId()

    collection = FakeHistoryCollection(members + [{'_id': new_id}])
    lineage.link_new_version(collection, new_id,
                             [{'linkid': str(members[0]['_id'])}])

    after = list(collection.find({'version_chain_id': members[0]['_id']}, None))
    heads = [doc for doc in after if doc.get('is_latest') is True]
    assert [str(doc['_id']) for doc in heads] == [str(new_id)], \
        f'expected only the new version to be the head, got {len(heads)}'


def test_appending_to_a_headless_chain_still_produces_one_head():
    """No member flagged is_latest at all -- head() falls back to the highest.

    A chain in that state is already an I3 finding, but appending to it must
    not make a second one, and must not raise.
    """
    members = linked(2)
    for member in members:
        member['is_latest'] = False
    new_id = ObjectId()

    fields, updates = lineage.plan_new_version(members, new_id)
    assert fields['is_latest'] is True
    assert updates[members[-1]['_id']]['is_latest'] is False


# ---------------------------------------------------------------------------
# Statistics readers must tolerate a document with no runs
# ---------------------------------------------------------------------------

def test_site_statistics_read_a_tombstone_without_raising():
    """A tombstone carries no 'runs', and every deletion path hands it to these.

    Six functions in site_stats read the field; before this they disagreed
    about whether it was optional, and the two that did not check took down the
    whole upload with KeyError the first time an emptied project was
    re-populated. The path was unreachable until terminal deletion started
    producing documents with no runs, so the disagreement survived a long time.
    """
    from caper import site_stats

    tombstone = {'_id': ObjectId(), 'project_name': 'p', 'private': 'private',
                 'delete': True, 'current': False,
                 'version_deleted_from_history': True, 'payload_purged': True}

    assert site_stats.project_runs(tombstone) == {}
    assert site_stats.count_ecdna_positive_samples(tombstone) == 0
    # The amplicon counter always emits its 'otherfscna' roll-up, so an empty
    # project is {'otherfscna': 0} rather than {} -- zero either way.
    class_keys, amplicon_counts = site_stats.get_project_amplicon_counts(tombstone)
    assert class_keys == set()
    assert not any(amplicon_counts.values())
    assert site_stats.get_project_tissue_of_origin_counts(tombstone) == {}
    assert site_stats.get_project_cancer_type_counts(tombstone) == {}


def test_project_runs_is_the_only_reader_of_the_field():
    """Nothing in site_stats may reach for 'runs' directly again.

    The grep guard for this module, in the same spirit as the one that keeps
    'delete'/'current' literals out of query sites. Six readers that disagreed
    is what made the KeyError possible; one reader is the fix, and this is what
    keeps it one.
    """
    import inspect
    from caper import site_stats

    source = inspect.getsource(site_stats)
    body = source.split('def count_ecdna_positive_samples', 1)[1]
    for spelling in ("['runs']", '["runs"]', "get('runs'", 'get("runs"'):
        assert spelling not in body, (
            f'{spelling} is spelled outside project_runs(); route it through '
            f'the helper so a document without the field reaches one place')


def test_one_emptiness_predicate_and_both_pages_use_it():
    """project_page and edit_project_page must not disagree about empty.

    They did: one asked for the 'EMPTY?' flag or absent runs, the other only
    for the flag. A tombstone has neither, so the project page short-circuited
    into the empty branch while the edit page carried on and read a field the
    document does not carry.
    """
    from caper.project_status import is_empty_project

    tombstone = {'_id': ObjectId(), 'project_name': 'p',
                 'delete': True, 'current': False,
                 'version_deleted_from_history': True, 'payload_purged': True}
    assert is_empty_project(tombstone) is True
    assert is_empty_project({'runs': {}}) is True
    assert is_empty_project({'EMPTY?': True, 'runs': {'s': [{}]}}) is True
    assert is_empty_project({'runs': {'s': [{}]}}) is False


def test_the_edit_page_can_read_an_emptied_project():
    """Every field the edit form initialises must survive a tombstone.

    Opening the edit page of an emptied project is an ordinary thing to do --
    it is how T9 starts -- and it 500'd on project['description'].
    """
    from caper.project_version_cleanup import build_deleted_version_tombstone

    live = {'_id': ObjectId(), 'project_name': 'p', 'private': 'private',
            'project_members': ['someone'], 'date': '2026-08-01T00:00:00.000000',
            'description': 'gone now', 'runs': {'s': [{}]}}
    tombstone = build_deleted_version_tombstone(live, None, 'someone',
                                                '2026-08-28T00:00:00.000000')

    # What UpdateForm(initial=...) reads out of the document.
    assert tombstone['project_name'] == 'p'
    assert tombstone['project_members'] == ['someone']
    assert tombstone['private'] == 'private'
    assert tombstone.get('description', '') == ''
    assert 'runs' not in tombstone, \
        'a tombstone holds no results; that is what purging the payload means'


# ---------------------------------------------------------------------------
# T9 over every shape an emptied chain can be in
# ---------------------------------------------------------------------------
#
# The head of an emptied chain can sit at any ordinal, and which one depends
# on the order the versions were deleted in. T3 promotes the highest surviving
# ordinal, so each head deletion walks the flag backwards; T7/T8 then leaves it
# wherever the last survivor happened to be. A three-version project emptied
# newest-first ends with the head on ordinal 1; emptied oldest-first it ends on
# ordinal 3; emptied middle-first, on 3 as well but by a different route.
#
# So "the end of the chain" and "the current version" can be any two members,
# and appending has to attach after the first and take the flag off the second.
# These enumerate that rather than sampling it.

@pytest.mark.parametrize('length', [1, 2, 3, 4, 5])
def test_appending_to_an_emptied_chain_from_every_head_position(
        length, tombstone_marks):
    for head_ordinal in range(1, length + 1):
        members = linked(length)
        for member in members:
            member.update(tombstone_marks)
            member['is_latest'] = False
        members[head_ordinal - 1]['is_latest'] = True
        new_id = ObjectId()

        fields, updates = lineage.plan_new_version(members, new_id)

        assert fields['version_ordinal'] == length + 1, (
            f'length {length}, head at {head_ordinal}: ordinals must continue '
            f'from the high-water mark')
        assert fields['previous_version_id'] == members[-1]['_id'], (
            f'length {length}, head at {head_ordinal}: the new version '
            f'attaches after the highest ordinal, wherever the head is')
        assert fields['is_latest'] is True
        assert updates[members[-1]['_id']].get('next_version_id') == new_id
        assert updates[members[head_ordinal - 1]['_id']]['is_latest'] is False, (
            f'length {length}, head at {head_ordinal}: the flag has to come '
            f'off the member that actually holds it')
        # Nobody else is touched, and nobody else loses a flag they never had.
        for index, member in enumerate(members, start=1):
            if index not in (head_ordinal, length):
                assert member['_id'] not in updates or not updates[member['_id']]


@pytest.mark.parametrize('length', [1, 2, 3, 4])
def test_the_emptied_chain_has_one_head_however_it_was_emptied(
        length, tombstone_marks):
    """The same enumeration, applied rather than planned.

    plan_new_version() returning the right map and link_new_version() writing
    it are different claims; this one is the claim I3 and I16 actually check.
    """
    for head_ordinal in range(1, length + 1):
        members = linked(length)
        for member in members:
            member.update(tombstone_marks)
            member['is_latest'] = False
        members[head_ordinal - 1]['is_latest'] = True
        new_id = ObjectId()

        collection = FakeHistoryCollection(members + [{'_id': new_id}])
        lineage.link_new_version(collection, new_id,
                                 [{'linkid': str(members[head_ordinal - 1]['_id'])}])

        after = list(collection.find({'version_chain_id': members[0]['_id']}, None))
        heads = [doc for doc in after if doc.get('is_latest') is True]
        assert [str(doc['_id']) for doc in heads] == [str(new_id)], (
            f'length {length}, head at {head_ordinal}: expected only the new '
            f'version to be the head, got {len(heads)}')
        ordinals = sorted(doc.get('version_ordinal') for doc in after)
        assert ordinals == list(range(1, length + 2)), (
            f'length {length}, head at {head_ordinal}: ordinals stopped being '
            f'contiguous, which is I4')


def test_a_chain_emptied_oldest_first_leaves_the_head_at_the_top():
    """The shape the other enumeration would miss if it only built one route.

    Delete ordinal 1 (a non-head deletion, so nothing is promoted), then 2,
    then 3 -- the last of which is the head deletion with no survivor, so
    ordinal 3 keeps the flag. The highest ordinal *is* the head here, which is
    the case where the two documents coincide and a wrong implementation still
    looks right.
    """
    members = linked(3)
    marks = {'delete': True, 'current': False,
             'version_deleted_from_history': True, 'payload_purged': True}
    for member in members:
        member.update(marks)
    # ordinal 3 was the head when it was deleted, and terminal deletion keeps it
    members[2]['is_latest'] = True
    new_id = ObjectId()

    fields, updates = lineage.plan_new_version(members, new_id)
    assert fields['previous_version_id'] == members[2]['_id']
    assert updates[members[2]['_id']] == {'next_version_id': new_id,
                                          'is_latest': False}, \
        'one document, both fields -- not two updates that race'


def test_validate_project_does_not_raise_on_an_emptied_project():
    """The crash that made an emptied project's page a 500.

    validate_project() runs at the top of project_page(), *before* the
    is_empty_project branch that was supposed to handle this. It subscripted
    project['runs'], and a tombstone has no such key -- purging the payload is
    what that means. So every check that the empty branch was correct was
    checking code the request never reached.

    Worth stating plainly because the earlier verification of this was wrong in
    a specific way: it evaluated the branch condition against the document and
    concluded the page rendered, instead of rendering the page.
    """
    from caper.utils import validate_project
    from caper.project_version_cleanup import build_deleted_version_tombstone

    live = {'_id': ObjectId(), 'project_name': 'p', 'private': 'private',
            'project_members': ['someone'], 'date': '2026-08-01T00:00:00.000000',
            'runs': {'sample_1': [{'Sample_name': 'GBM39'}]}}
    tombstone = build_deleted_version_tombstone(live, None, 'someone',
                                                '2026-08-28T00:00:00.000000')
    assert 'runs' not in tombstone

    # The assertion is that this returns at all.
    validate_project(tombstone, str(tombstone['_id']))


def test_validate_project_does_not_fetch_the_document_again(monkeypatch):
    """It re-read the whole document on every project page load.

    For HMF's 15 MB document that second fetch was 0.6-0.7 s (dev,
    2026-10-16), and 207 of 213 documents on prod need no rewrite at all.
    """
    from caper import utils

    def no_second_fetch(*args, **kwargs):
        raise AssertionError('validate_project fetched the document again')
    monkeypatch.setattr(utils, 'get_one_project', no_second_fetch)

    project = {'_id': ObjectId(), 'runs': {'sample_1': [{'Sample_name': 'GBM39',
                                                          'Feature_ID': 'f1'}]}}
    assert utils.validate_project(project, str(project['_id'])) is project


def test_validate_project_hands_back_the_runs_it_respelled_and_writes_nothing(monkeypatch):
    """#181: a sample opened right after creation needs the underscore keys.

    The caller gets the respelled rows in memory, without depending on a
    re-read that a replica may answer stale, and nothing is stored (#809).
    """
    from caper import utils

    writes = []
    for method in ('update_one', 'update_many', 'replace_one'):
        monkeypatch.setattr(utils.collection_handle, method,
                            lambda *args, **kwargs: writes.append(args))
    monkeypatch.setattr(utils, 'get_one_project', lambda *a, **k: None)

    project = {'_id': ObjectId(), 'runs': {'sample_1': [{'Sample name': 12,
                                                          'AA directory': 'x'}]}}
    result = utils.validate_project(project, str(project['_id']))

    assert result['runs'] == {'sample_1': [{'Sample_name': '12', 'AA_directory': 'x'}]}
    assert writes == []


def test_project_runs_is_one_accessor_shared_by_its_readers():
    """site_stats and utils must not grow a second spelling between them."""
    from caper.project_status import project_runs
    from caper import site_stats

    assert site_stats.project_runs is project_runs, \
        'site_stats defined its own again; import the canonical one'
    assert project_runs({}) == {}
    assert project_runs({'runs': None}) == {}
    assert project_runs({'runs': {}}) == {}
    assert project_runs({'runs': {'s': [1]}}) == {'s': [1]}


# ---------------------------------------------------------------------------
# Provenance: the deletion paths now say who acted, and whether they finished.
# ---------------------------------------------------------------------------

class RecordingAudit:
    """Captures provenance events without a database."""

    def __init__(self):
        self.docs = {}
        self._n = 0

    def insert_one(self, doc):
        self._n += 1
        key = f'e{self._n}'
        self.docs[key] = dict(doc)
        return type('R', (), {'inserted_id': key})()

    def update_one(self, query, update):
        self.docs.setdefault(query['_id'], {}).update(update['$set'])

    def events(self, event_type):
        return [d for d in self.docs.values() if d.get('event_type') == event_type]


def run_delete_with_audit(monkeypatch, request_factory, user, members, victim):
    audit = RecordingAudit()
    monkeypatch.setattr(views, 'audit_log_handle', audit)
    monkeypatch.setattr(utils, 'audit_log_handle', audit)
    response, collection, fs = run_delete(monkeypatch, request_factory, user,
                                          members, victim)
    return response, collection, fs, audit


def test_deleting_a_version_records_who_did_it(
        monkeypatch, request_factory, test_user):
    """The gap this closes: a deleted version used to leave no trace of an actor."""
    from caper import provenance

    members = chain_project(3, test_user.username)
    victim = members[1]

    _response, _collection, _fs, audit = run_delete_with_audit(
        monkeypatch, request_factory, test_user, members, victim['_id'])

    deletes = audit.events(provenance.DELETE_VERSION)
    assert len(deletes) == 1
    event = deletes[0]
    assert event['user_email'] in (test_user.email, test_user.username)
    # The snapshot is of the version being deleted, not of the chain head.
    assert event['before']['project_id'] == str(victim['_id'])
    assert event['before']['version_ordinal'] == 2
    assert event['completed'] is True
    assert event['outcome'] == 'tombstoned_in_place'


def test_deleting_the_head_records_the_promotion_separately(
        monkeypatch, request_factory, test_user):
    """Which version was promoted is the fact the 2026-08 chain repairs needed."""
    from caper import provenance

    members = chain_project(2, test_user.username)
    head, survivor = members[1], members[0]

    _response, _collection, _fs, audit = run_delete_with_audit(
        monkeypatch, request_factory, test_user, members, head['_id'])

    promotions = audit.events(provenance.PROMOTE_VERSION)
    assert len(promotions) == 1
    assert promotions[0]['before']['project_id'] == str(survivor['_id'])
    assert promotions[0]['replacing_project_id'] == str(head['_id'])
    assert promotions[0]['completed'] is True

    deletes = audit.events(provenance.DELETE_VERSION)
    assert deletes[0]['outcome'] == 'promoted'
    assert deletes[0]['intended']['promoting'] == str(survivor['_id'])


def test_the_event_exists_even_when_the_deletion_does_not_finish(
        monkeypatch, request_factory, test_user):
    """Recorded before the mutation, so a crash leaves the intent visible.

    The failure is injected at the GridFS purge, which runs after the event is
    written and before any confirm() -- the same shape as a worker dying
    mid-delete.
    """
    from caper import provenance

    members = chain_project(3, test_user.username)
    victim = members[1]
    audit = RecordingAudit()
    collection = FakeHistoryCollection(members)

    # Not the GridFS purge: that path deliberately swallows its own failures
    # and carries on, so a file that will not delete does not abort a
    # deletion. The tombstone write is where a failure really does propagate.
    def explode(*_args, **_kwargs):
        raise RuntimeError('worker died writing the tombstone')

    monkeypatch.setattr(views, 'audit_log_handle', audit)
    monkeypatch.setattr(utils, 'collection_handle', collection)
    monkeypatch.setattr(views, 'collection_handle', collection)
    monkeypatch.setattr(collection, 'replace_one', explode)

    head_id = str(members[-1]['_id'])
    request = request_factory.post(f'/project/{head_id}/delete_version/{victim["_id"]}')
    request.user = test_user
    with pytest.raises(RuntimeError):
        views.delete_project_version(request, head_id, str(victim['_id']))

    deletes = audit.events(provenance.DELETE_VERSION)
    assert len(deletes) == 1, 'the intent was not recorded before the mutation'
    assert deletes[0]['completed'] is False, (
        'an interrupted deletion must not look like a completed one')


def test_a_broken_audit_log_does_not_break_the_deletion(
        monkeypatch, request_factory, test_user):
    """Evidence must never be able to veto the event it describes."""
    class BrokenAudit:
        def insert_one(self, doc):
            raise RuntimeError('audit collection unavailable')

        def update_one(self, query, update):
            raise RuntimeError('audit collection unavailable')

    members = chain_project(3, test_user.username)
    monkeypatch.setattr(views, 'audit_log_handle', BrokenAudit())

    response, collection, _fs = run_delete(
        monkeypatch, request_factory, test_user, members, members[1]['_id'])

    assert response.status_code == 200
    assert classify(collection.docs[str(members[1]['_id'])]) == TOMBSTONE
