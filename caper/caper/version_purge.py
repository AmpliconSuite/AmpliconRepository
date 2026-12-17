"""Removing a deleted version's payload, after its tombstone is written.

**Why this exists.** Deleting a version used to purge its GridFS payload first
and write the tombstone afterwards, all inside the web request. A version's
payload can take longer to delete than a request is allowed to live -- about
``96.4 * GiB + 0.035 * files`` seconds, against gunicorn's ``timeout = 900`` --
and when the worker is killed the tombstone is never written. Measured on dev
2026-09-02, deleting version 2 of a five-version PCAWG chain: the event was
recorded at 16:49:30, the worker was killed at 17:04:31 (901 s), **15,272 of
15,733 files were deleted**, and the document was left classified SUPERSEDED
with no tombstone markers and no ``redirect_to_project``. The site presented an
ordinary superseded version whose payload was 97% gone, and nothing looked for
that state: a SIGKILLed worker writes no traceback.

**The order is now inverted.** The tombstone is written first, synchronously,
because it is one document write and it is the part a user is waiting on. The
payload is then removed here, off the request thread, where no worker timeout
applies.

**Which makes the ids the thing to keep.** A tombstone is built fresh and does
not carry the payload keys, so after it is written nothing else knows which
files that version owned. They are therefore recorded on the tombstone itself
under ``PENDING_PAYLOAD_KEY`` and removed from it as they go. An interrupted
purge is then resumable by name rather than a matter for a global orphan sweep
-- which would not have found it anyway, since a sweep only considers files no
document references, and until this field is cleared the tombstone references
them.

**Resumption is per worker, and claimed.** Both servers restart on a timer
(dev 00:15, prod 07:12 UTC) and neither checks for running work, so a purge can
be interrupted by something other than a crash. ``resume_pending()`` runs from
gunicorn's ``post_fork`` hook -- not from ``AppConfig.ready()``, which under
``preload_app = True`` runs in the master, whose threads do not survive the
fork. Every worker calls it, so each pending purge is claimed atomically and
only one worker takes it.

**The S3 copy goes too.** A project's archive also lives in S3, at
``<id>/<id>.tar.gz``, as a download cache that ``project_download`` fills from
GridFS on first download. Only the admin permanent delete removed it, so every
version deleted from history left its archive behind: all six TOMBSTONEs on
prod had one on 2026-10-14 (2.1 GiB). The archive is removed after the GridFS
purge, by the same task.
"""

import datetime
import logging

from bson import ObjectId

from . import provenance
from .background_tasks import _thread_executor
from .project_version_cleanup import (
    PENDING_PAYLOAD_KEY,
    PURGE_CLAIM_KEY,
    PURGE_CLAIM_STALE_SECONDS,
    delete_payload_file_ids,
    protected_id_strings,
)
from .project_samples import version_file_ids


def payload_ids_to_purge(victim, protected_file_ids):
    """The file ids deleting *victim* should remove, protected ones excluded.

    Read from the document **before** its tombstone replaces it, which is the
    only moment the payload keys are still there.
    """
    protected = protected_id_strings(protected_file_ids)
    seen, wanted = set(), []
    for file_id in version_file_ids(victim):
        key = str(file_id)
        if key in seen or key in protected:
            continue
        seen.add(key)
        wanted.append(file_id)
    return wanted


#: How many files are deleted between updates to the pending list.  Small
#: enough that the list is a live progress reading rather than an all-or-
#: nothing flag, and that a resume picks up near where the last pass stopped
#: instead of retrying every id.  At the ~9 files/s measured on dev this is an
#: update every half minute or so, against a purge that runs for half an hour.
PURGE_PROGRESS_BATCH = 250


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _pull_purged(victim_id, file_ids):
    """Take the ids just deleted off the tombstone's pending list."""
    try:
        from .utils import collection_handle
        collection_handle.update_one(
            {'_id': ObjectId(str(victim_id))},
            {'$pull': {PENDING_PAYLOAD_KEY: {'$in': list(file_ids)}}})
    except Exception:
        logging.exception(
            "Could not shorten the pending payload list of %s; the deletes "
            "themselves may have succeeded, and a later resume will retry ids "
            "that are already gone, which is harmless.", victim_id)


def _release_claim(victim_id):
    """Drop the claim once there is nothing left to purge."""
    try:
        from .utils import collection_handle
        collection_handle.update_one(
            {'_id': ObjectId(str(victim_id))},
            {'$unset': {PURGE_CLAIM_KEY: ''}})
    except Exception:
        logging.exception("Could not release the purge claim on %s", victim_id)


def _s3_client():
    import boto3
    from django.conf import settings
    return boto3.Session(profile_name=settings.AWS_PROFILE_NAME).client('s3')


def delete_s3_archive(victim_id):
    """Remove the deleted version's S3 archive. Returns True, False or None.

    True when it was deleted, False when there was none, None when this
    deployment does not use S3 or the attempt failed (logged, never raised: the
    GridFS purge is the part that must finish). The bucket is versioned, so the
    delete leaves a marker and the bytes expire 90 days later; checking first
    keeps a version that never had an archive from adding a marker for nothing.
    """
    from django.conf import settings
    if not getattr(settings, 'USE_S3_DOWNLOADS', False):
        return None
    key = f'{settings.S3_DOWNLOADS_BUCKET_PATH}{victim_id}/{victim_id}.tar.gz'
    try:
        client = _s3_client()
        try:
            client.head_object(Bucket=settings.S3_DOWNLOADS_BUCKET, Key=key)
        except Exception as missing:
            code = str(getattr(missing, 'response', {}).get('Error', {}).get('Code', ''))
            if code in ('404', 'NoSuchKey', 'NotFound'):
                return False
            raise
        client.delete_object(Bucket=settings.S3_DOWNLOADS_BUCKET, Key=key)
        logging.info("Deleted the S3 archive %s of deleted version %s", key, victim_id)
        return True
    except Exception:
        logging.exception("Could not delete the S3 archive %s of deleted version %s",
                          key, victim_id)
        return None


def _files_others_need(victim_id, file_ids):
    """Those of *file_ids* another version still needs, or None if unknown.

    Versions of one project share unchanged files (version_file_sharing), so a
    deleted version's pending list can hold a file a surviving version names.
    """
    try:
        from .utils import collection_handle_primary
        from .version_file_sharing import still_needed_here
        tombstone = collection_handle_primary.find_one({'_id': ObjectId(str(victim_id))})
        return still_needed_here(tombstone or {'_id': ObjectId(str(victim_id))}, file_ids)
    except Exception:
        logging.exception("Could not tell which files of deleted version %s other "
                          "versions need; stopping its purge", victim_id)
        return None


def _run(victim_id, file_ids, delete_event, outcome, confirm_extra):
    """Delete the payload, clear the pending list, then confirm the event.

    The event is confirmed last and only on the way out, so a purge that never
    finishes leaves ``completed: False`` -- which is the signature that found
    the incident this module was written for.
    """
    from .utils import delete_gridfs_file

    file_ids = list(file_ids)
    deleted = 0
    kept_shared = 0
    # Batched so the pending list is a progress reading and not a flag. A purge
    # of 15,733 files runs for about half an hour, and while it does the only
    # honest answer to "how far has it got" should come from the document.
    for batch in _chunks(file_ids, PURGE_PROGRESS_BATCH):
        # Asked again here, not only when the pending list was written: a
        # version made since may have reused one of these files.
        keep = _files_others_need(victim_id, batch)
        if keep is None:
            # Unknown is not "nobody". Stop with the rest still pending and the
            # claim held; it goes stale in an hour and a restart resumes it.
            return deleted
        kept_shared += len(keep)
        deleted += delete_payload_file_ids(
            delete_gridfs_file, [f for f in batch if ObjectId(str(f)) not in keep],
            owner=victim_id).deleted
        _pull_purged(victim_id, batch)
    _release_claim(victim_id)
    logging.info("Purged %d GridFS file(s) of deleted version %s; kept %d that "
                 "another version still names", deleted, victim_id, kept_shared)
    s3_deleted = delete_s3_archive(victim_id)

    if delete_event is not None:
        from .utils import audit_log_handle
        provenance.confirm(audit_log_handle, delete_event,
                           outcome=outcome,
                           gridfs_files_purged=deleted,
                           gridfs_files_kept_shared=kept_shared,
                           s3_archive_deleted=s3_deleted,
                           **(confirm_extra or {}))
    return deleted


def start(victim_id, file_ids, delete_event=None, outcome=None, **confirm_extra):
    """Purge *file_ids* off the request thread. Returns immediately.

    Nothing is submitted for an empty list -- a version with no payload is
    already finished -- but the event is still confirmed, because the deletion
    itself did happen.
    """
    file_ids = list(file_ids or ())
    if not file_ids:
        # No GridFS payload, but an archive may still be in S3.
        s3_deleted = delete_s3_archive(victim_id)
        if delete_event is not None:
            from .utils import audit_log_handle
            provenance.confirm(audit_log_handle, delete_event, outcome=outcome,
                               gridfs_files_purged=0,
                               s3_archive_deleted=s3_deleted, **confirm_extra)
        return None
    return _thread_executor.submit(
        _run, victim_id, file_ids, delete_event, outcome, confirm_extra,
        task_label=f'Version payload purge: {victim_id}')


def _claim_one(collection, cutoff, now):
    return collection.find_one_and_update(
        {PENDING_PAYLOAD_KEY: {'$exists': True, '$ne': []},
         '$or': [{PURGE_CLAIM_KEY: {'$exists': False}},
                 {PURGE_CLAIM_KEY: {'$lt': cutoff}}]},
        {'$set': {PURGE_CLAIM_KEY: now}},
        projection={PENDING_PAYLOAD_KEY: 1})


def resume_pending(limit=25, collection=None):
    """Restart every payload purge an interruption left unfinished.

    Called by each gunicorn worker as it starts. The claim makes that safe to
    do from all of them: a document is only handed out once, and a claim older
    than an hour is treated as abandoned so a worker killed mid-purge does not
    strand its own work.

    Returns how many purges this caller took on.
    """
    if collection is None:
        from .utils import collection_handle
        collection = collection_handle

    now = datetime.datetime.utcnow()
    cutoff = now - datetime.timedelta(seconds=PURGE_CLAIM_STALE_SECONDS)
    resumed = 0
    for _ in range(limit):
        doc = _claim_one(collection, cutoff, now)
        if doc is None:
            break
        pending = doc.get(PENDING_PAYLOAD_KEY) or []
        logging.warning(
            "Resuming an interrupted payload purge for deleted version %s: "
            "%d file(s) were never removed.", doc['_id'], len(pending))
        start(str(doc['_id']), pending)
        resumed += 1
    return resumed
