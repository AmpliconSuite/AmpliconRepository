import logging
from collections import Counter, defaultdict

import pandas as pd
from bson import ObjectId
import pymongo
from pymongo import MongoClient,ReadPreference
from pymongo.errors import ConnectionFailure, PyMongoError, ServerSelectionTimeoutError
from allauth.account.adapter import DefaultAccountAdapter
from django import forms
from django.contrib.auth import get_user_model
from allauth.account.models import EmailAddress
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
import gridfs
import re
import os
from django.forms.models import model_to_dict
import datetime
import tarfile

# One authority for what a project document is.  Every query below that used to
# spell out 'delete'/'current' by hand now names the predicate it means, so the
# resolver and the tools that must agree with it read from the same table.
from . import project_samples
from .project_status import (
    HEAD_VERSION_QUERY,
    NOT_DELETED_QUERY,
    OPENABLE_WITH_PAYLOAD_QUERY,
    PRIOR_VERSION_QUERY,
    DELETE_FLAG_QUERY,
    STATUS_QUERIES,
    STATUS_FLAG_FIELDS,
    LIVE,
    SUPERSEDED,
    TOMBSTONE,
    classify as classify_status,
    combine,
    is_tombstone,
    iter_lineage_references,
    iter_previous_versions,
    status_query,
)
from . import lineage
from . import deleted_projects
from .project_version_cleanup import (
    GRIDFS_DELETE_BATCH,
    delete_gridfs_file_in_batches,
)

# def get_db_handle(db_name, host, read_preference=ReadPreference.SECONDARY_PREFERRED
#                   ):
#     client = MongoClient(host, read_preference=read_preference
#                         )
#     db_handle = client[db_name]
#     return db_handle, client


def get_db_handle(db_name, host, read_preference=None):
    """A database handle and its client.

    *read_preference* defaults to None, meaning **let the connection string
    decide**. It used to default to ``SECONDARY_PREFERRED``, which was passed to
    ``MongoClient`` as an explicit keyword and therefore silently overrode
    whatever the URI said. Deployed behaviour does not change: the prod and dev
    URIs already end ``readPreference=secondaryPreferred``, so the value they
    resolve to is the one the old default forced. A URI that names no
    preference -- the local single-node mongo -- now resolves to pymongo's
    default of primary, which is the only correct answer for one node anyway.

    What this fixes is that the override could not be undone from outside.
    Rewriting the URI had no effect, so the test suite could not ask for
    read-your-writes, and on 2026-08-31 that cost a run on the dev server four
    hours of misreading: `awkward_states.seed()` inserted its 22 documents
    correctly and the `count_documents` that checked it came back off by
    exactly 22, because the count went to a replica.

    Callers wanting the primary regardless of the URI still say so explicitly,
    which is what ``db_handle_primary`` below does.
    """
    try:
        client = MongoClient(
            host,
            **({} if read_preference is None
               else {'read_preference': read_preference}),
            maxPoolSize=50,
            minPoolSize=10,
            maxIdleTimeMS=300000,  # 5 minutes - keep connections alive during long operations
            connectTimeoutMS=30000,  # 30 seconds - initial connection timeout
            # Per-socket-operation stall limit, NOT a cap on total operation
            # time: a GridFS stream does many small reads, each of which gets a
            # fresh budget, so long downloads are unaffected as long as bytes
            # keep flowing.  This must never be None -- a stalled read with no
            # timeout blocks a gunicorn worker forever, which is what turned a
            # transient database slowdown into a 10-hour outage in Aug 2026.
            socketTimeoutMS=int(os.getenv('MONGO_SOCKET_TIMEOUT_MS', '120000')),
            serverSelectionTimeoutMS=30000,  # 30 seconds - time to select a server
            waitQueueTimeoutMS=10000,  # 10 seconds - wait for available connection from pool
            retryWrites=False,
            retryReads=False,
            w='majority',
            wtimeoutMS=60000  # 60 seconds - write operation acknowledgment timeout

        )

        # Verify connection is working
        client.admin.command('ismaster')

        db_handle = client[db_name]
        return db_handle, client

    except (ConnectionFailure, ServerSelectionTimeoutError) as e:
        logging.error(f"Could not connect to MongoDB: {str(e)}")
        raise


def get_collection_handle(db_handle,collection_name):
    return db_handle[collection_name]


def create_run_display(project):
    """
    Creates a flattened list of samples with underscores replacing spaces in keys.
    """
    return [
        {key.replace(" ", "_"): value for key, value in sample.items()}
        for run in project['runs']
        for sample in project['runs'][run]
    ]


# since we use email and/or username to control project visibility,
# we don't want a new, unknown user to come in and register an account
# where the 'username' matches an existing account's email address.
# We also don't want an email address that matches an existing username
class CustomAccountAdapter(DefaultAccountAdapter):
    def is_open_for_signup(self, request):
        """
        Check if new user registrations are allowed.
        Returns False if registration is disabled by admin.
        """
        from .context_processor import get_registration_disabled
        if get_registration_disabled():
            return False
        return super().is_open_for_signup(request)
    
    def clean_username(self, username, *args, **kwargs):
        User = get_user_model()
        users = User.objects.filter(email=username)

        if len(users) >= 1 :
            raise forms.ValidationError(f"{username} has already been registered to an account.")
        return super().clean_username(username)

    def clean_email(self, email):
        User = get_user_model()
        users = User.objects.filter(username=email)

        if len(users) >= 1:
            raise forms.ValidationError(f"{email} has already been registered to an account.")
        return super().clean_email(email)


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    def is_open_for_signup(self, request, sociallogin):
        """
        Check if new user registrations via social login are allowed.
        Returns False if registration is disabled by admin.
        """
        from .context_processor import get_registration_disabled
        if get_registration_disabled():
            return False
        return super().is_open_for_signup(request, sociallogin)
    
    def pre_social_login(self, request, sociallogin):
        """
        Invoked just after a user successfully authenticates via a
        social provider, but before the login is actually processed
        (and before the pre_social_login signal is emitted).

        We're trying to solve different use cases:
        - social account already exists, just go on
        - social account has no email or email is unknown, just go on
        - social account's email exists, link social account to existing user
        """

        # Ignore existing social accounts, just do this stuff for new ones
        if sociallogin.is_existing:
            return

        # some social logins don't have an email address, e.g. facebook accounts
        # with mobile numbers only, but allauth takes care of this case so just
        # ignore it
        if 'email' not in sociallogin.account.extra_data:
            return

        # check if given email address already exists.
        # Note: __iexact is used to ignore cases
        try:
            email = sociallogin.account.extra_data['email'].lower()
            email_address = EmailAddress.objects.get(email__iexact=email)

        # if it does not, let allauth take care of this new social account
        except EmailAddress.DoesNotExist:
            return

        # if it does, connect this new social login to the existing user
        user = email_address.user
        sociallogin.connect(request, user)



db_handle, mongo_client = get_db_handle(os.getenv('DB_NAME', default='caper'), os.environ['DB_URI_SECRET'])
db_handle_primary, mongo_client_primary = get_db_handle(os.getenv('DB_NAME', default='caper'), os.environ['DB_URI_SECRET'], read_preference=ReadPreference.PRIMARY)




collection_handle = get_collection_handle(db_handle,'projects')
collection_handle_primary = get_collection_handle(db_handle_primary,'projects')
audit_log_handle = get_collection_handle(db_handle_primary,'project_audit_log')
# One row per version of every deleted project: see deleted_projects.py.
deleted_urls_handle = get_collection_handle(db_handle_primary, deleted_projects.COLLECTION)

fs_handle = gridfs.GridFS(db_handle)

# The collections behind fs_handle.  Held once, like every other handle above:
# db_handle['fs.chunks'] builds a new Collection object on each subscript, so a
# caller that reaches for it repeatedly gets a different object every time.
gridfs_files_handle = get_collection_handle(db_handle, 'fs.files')
gridfs_chunks_handle = get_collection_handle(db_handle, 'fs.chunks')

def delete_gridfs_file(file_id, batch_size=GRIDFS_DELETE_BATCH):
    """Delete one GridFS file from this site's database, in bounded batches.

    The site's binding of delete_gridfs_file_in_batches(); the reasoning for
    batching lives there.  Never call ``fs_handle.delete()`` on anything a
    project references -- a tarfile is large enough to exceed the driver's
    socket timeout, and the caller is then told a delete failed that the server
    in fact completed.

    Returns the number of chunks removed.
    """
    return delete_gridfs_file_in_batches(gridfs_files_handle, gridfs_chunks_handle,
                                         file_id, batch_size)


def get_project_version_chain_for_document(project):
    """Every UUID in *project*'s version chain, and the name to display.

    Keyed on the document's own ``_id``.  Callers that already hold the
    document must use this rather than passing its name to
    ``get_project_version_chain()`` below, because a project name is not an
    identity and never has been:

    * **Names are not unique.**  Measured 2026-09-02: 6 names are shared by 18
      of production's 103 live projects, and 4 by 10 of dev's 53.
    * **The name match is case-insensitive**, so ``Test`` and ``test`` are one
      key.
    * **``alias_name`` is tried first and collides across documents.**  On dev,
      resolving the live project named ``Contino`` returned
      ``Contino_1-3_agguploader``, a different project that carries
      ``alias_name: 'Contino'`` -- so unique project names alone would not fix
      this.

    Any of those makes ``find_one`` hand back some other project, and the audit
    page then compares one project's document against another project's log.
    That is what put ``Sample Count 118 vs 7`` on a project with 7 samples.

    A pointered document needs no scan: ``chain_members`` is one indexed
    equality match and already covers the chain in both directions.  The
    ``previous_versions[]`` walk stays for documents the backfill could not
    order, and is unioned rather than preferred, because the two encodings are
    kept in step by the validator rather than by construction.
    """
    project_id = str(project['_id'])
    uuids = {project_id}
    display_name = project.get('project_name') or project_id

    members = lineage.chain_members(
        collection_handle_primary, project,
        {**lineage.POINTER_PROJECTION, 'project_name': 1})
    if members is not None:
        uuids.update(str(member['_id']) for member in members)
        current = lineage.head(members)
        if current is not None:
            display_name = current.get('project_name') or display_name

    for entry, _encoding in iter_previous_versions(project):
        linkid = entry.get('linkid')
        if linkid:
            uuids.add(str(linkid))

    if members is None:
        # No pointers, so nothing here knows about newer versions except the
        # array on those newer documents. This is the scan the pointers exist
        # to avoid; it runs only for the documents that still need it.
        for descendant in collection_handle_primary.find(
                {'previous_versions.linkid': project_id},
                {'_id': 1, 'project_name': 1, 'previous_versions': 1}):
            uuids.add(str(descendant['_id']))
            display_name = descendant.get('project_name') or display_name
            for entry, _encoding in iter_previous_versions(descendant):
                linkid = entry.get('linkid')
                if linkid:
                    uuids.add(str(linkid))

    return list(uuids), display_name


def get_project_version_chain(search_term):
    """
    Given a project name (current or historical) or UUID, return:
      - a list of all project UUIDs in the version chain (strings)
      - the display name to use for the chain

    Traverses previous_versions links so that audit-log queries span all
    versions and renames of the same logical project.
    """
    uuids = set()
    display_name = search_term

    # Try to find a current project matching the term
    project = None
    try:
        project = collection_handle_primary.find_one(
            combine(NOT_DELETED_QUERY, _id=ObjectId(search_term))
        )
    except Exception:
        pass

    if project is None:
        project = collection_handle_primary.find_one(
            combine(NOT_DELETED_QUERY, alias_name=search_term)
        )
    if project is None:
        # case-insensitive name search, pick the most recent current one
        project = collection_handle_primary.find_one(
            status_query(LIVE, project_name={'$regex': f'^{re.escape(search_term)}$',
                                             '$options': 'i'})
        )
    if project is None:
        # fall back to any project (including old versions / deleted) with that name
        project = collection_handle_primary.find_one(
            {'project_name': {'$regex': f'^{re.escape(search_term)}$', '$options': 'i'}}
        )

    if project is None:
        return list(uuids), display_name

    return get_project_version_chain_for_document(project)


def replace_space_to_underscore(runs):
    '''
    Replaces all spaces to underscores
    '''

    if type(runs) == dict:
        run_list = []
        for run in runs:
            for sample in runs[run]:
                for key in list(sample.keys()):
                    newkey = key.replace(" ", "_")
                    sample[newkey] = sample.pop(key)
                run_list.append(sample)
        return run_list

    else:
        run_list = []
        for sample in runs:
            run_list.append({})
            for key in list(sample.keys()):
                newkey = key.replace(" ", "_")
                run_list[-1][newkey] = sample[key]

        return run_list


def preprocess_sample_data(sample_data, copy=True, decimal_place=2):
    if copy:
        sample_data = [feature.copy() for feature in sample_data]

    _sentinel_fields = {'AA_amplicon_number', 'Classification'}
    _na_strings = {'NA', 'None', 'Not Provided', ''}

    # sample_data.sort(key=lambda x: (int(x['AA_amplicon_number']), x['Feature_ID']))
    for feature in sample_data:
        for key, value in feature.items():
            if type(value) == float:
                if key == 'AA_amplicon_number':
                    feature[key] = int(value)

                else:
                    feature[key] = round(value, 1)

            elif key in _sentinel_fields and type(value) == str and value in _na_strings:
                feature[key] = None

            elif type(value) == str and value.startswith('['):
                feature[key] = ', \n'.join(value[2:-2].split("', '"))

            else:
                feature[key] = value

        locations = [i.replace("'", "").strip() for i in feature['Location']]
        feature['Location'] = locations
        oncogenes = [i.replace("'", "").strip() for i in feature['Oncogenes']]
        feature['Oncogenes'] = oncogenes

    # print(sample_data[0])
    return sample_data


def page_query_timeout():
    """Deadline (seconds) for database work behind a page render.

    ``socketTimeoutMS`` only bounds a single socket operation, so it cannot cap
    a query that is slow for any other reason.  This is a true deadline for the
    whole operation (server selection, pool checkout and every socket op), which
    is what guarantees a worker comes back instead of wedging.

    Sized for recoverability, not for trimming tail latency: normal sample
    lookups run well under a second, so this is a large multiple of healthy
    latency and should only ever fire when something is genuinely wrong.
    Tune with MONGO_PAGE_TIMEOUT_SECONDS once you have measured the real
    distribution (grep '[PERF] get_one_sample took' in the app log).
    """
    return float(os.getenv('MONGO_PAGE_TIMEOUT_SECONDS', '20'))


def _fetch_sample_slice(match, sample_name):
    """Fetch one sample's feature rows plus a compact index of every sample name.

    Asks the server for just the matching run and a ``{run key -> first
    Sample_name}`` index (a few bytes per sample), instead of transferring the
    whole ``runs`` dict.  Returns ``(rows, prev_name, next_name)``.
    """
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
    doc = next(iter(collection_handle.aggregate(pipeline)), None)
    if doc is None:
        return None, None, None

    # Sorted by run key so prev/next ordering matches the previous implementation.
    index = sorted(
        ((entry.get('k'), entry.get('s')) for entry in doc.get('_sample_index') or []),
        key=lambda kv: kv[0],
    )
    position = next(
        (i for i, (_, name) in enumerate(index) if name == sample_name), None)
    if position is None:
        return None, None, None

    matched_key = index[position][0]
    rows = next((entry.get('v') for entry in doc.get('_matched') or []
                 if entry.get('k') == matched_key), None)

    prev_name = index[position - 1][1] if position > 0 else None
    next_name = index[position + 1][1] if position < len(index) - 1 else None
    return rows, prev_name, next_name


# What a sample-level route fetches of the project document.  ``runs`` was
# excluded in August 2026 for the read amplification it caused; ``sample_data``
# is the same shape one size down.  It is the per-sample summary table the
# *project* page renders -- one row per sample, cached out of ``runs`` -- and no
# sample-level route reads it, but on Hartwig it is 1,080 KiB of the 1,158 KiB
# that remained without ``runs`` (measured on prod 2026-09-19).  With the
# sample's own rows now coming from the sample index, this document was the
# largest thing a sample page fetched.  Everything else stays: ``ecDNA_context``
# (the page reads it), ``sample_downloads`` (the download route increments it),
# and the lookup-chain fields get_one_project_sans_runs needs.
SAMPLE_ROUTE_PROJECTION = {'runs': 0, 'sample_data': 0}


def _sample_slice_from_index(project_id, sample_name, neighbours=True):
    """The indexed copy of one sample, or ``None`` when the old path must run.

    Imported lazily because ``feature_index`` imports this module.  A failure
    reading the index is logged and treated as "not indexed" -- the
    aggregation path is the fallback for that, not the whole-document scan --
    except a deadline, which propagates for the reason ``get_one_sample``
    gives.
    """
    from .feature_index import sample_slice_from_index
    try:
        found = sample_slice_from_index(project_id, sample_name, neighbours=neighbours)
    except PyMongoError as exc:
        if getattr(exc, 'timeout', False):
            raise
        logging.warning(
            "sample index read failed for %s/%s (%s); reading the project instead",
            project_id, sample_name, exc)
        return None
    if found is not None:
        logging.info("[PERF] sample %s/%s served from the sample index", project_id, sample_name)
    return found


def get_one_sample_rows(project_name, sample_name):
    """Return ``(project, sample_rows)`` without building the sample-name index.

    ``_fetch_sample_slice()`` maps over every run in the project to build the
    ``{run key -> Sample_name}`` index that drives the prev/next links on the
    sample page.  On a 2,471-sample project that is 2,471 elements assembled
    server-side per request, and it measured ~1.4s on the metadata download
    route -- which needs none of it, having no navigation to render.

    Callers that only want one sample's rows should use this.  Callers that
    render prev/next still need get_one_sample().  Falls back to the full
    lookup on any server-side failure, so a query the backing engine dislikes
    degrades to slower rather than broken.
    """
    try:
        with pymongo.timeout(page_query_timeout()):
            project = get_one_project_sans_runs(project_name, SAMPLE_ROUTE_PROJECTION)
            if project is None:
                return validate_project(None, project_name), None

            indexed = _sample_slice_from_index(project['_id'], sample_name, neighbours=False)
            if indexed is not None:
                return project, replace_space_to_underscore(indexed[0])

            pipeline = [
                {'$match': {'_id': project['_id']}},
                {'$limit': 1},
                {'$project': {
                    '_matched': {'$filter': {
                        'input': {'$objectToArray': '$runs'},
                        'as': 'r',
                        'cond': {'$eq': [
                            {'$arrayElemAt': ['$$r.v.Sample_name', 0]},
                            sample_name]},
                    }},
                }},
            ]
            doc = next(iter(collection_handle.aggregate(pipeline)), None)
    except PyMongoError as exc:
        if getattr(exc, 'timeout', False):
            logging.warning(
                "get_one_sample_rows: timed out after %ss loading %s/%s",
                page_query_timeout(), project_name, sample_name)
            raise
        logging.warning(
            "get_one_sample_rows: server-side lookup failed for %s (%s); "
            "falling back", project_name, exc)
        project, rows, _, _ = get_one_sample(project_name, sample_name)
        return project, rows

    if doc is None:
        return project, None

    matched = doc.get('_matched') or []
    rows = matched[0].get('v') if matched else None
    if rows:
        rows = replace_space_to_underscore(rows)
    return project, rows


def fetch_sample_rows_by_name(project_id, sample_names, chunk_size=250):
    """Return ``{Sample_name: rows}`` for many samples of one project at once.

    ``get_one_sample()`` and ``get_one_sample_rows()`` each scan every run in
    the project server-side to find one sample, so calling either in a loop
    costs O(samples requested x samples in project).  Measured on dev
    2026-09-06 against HMF (4,170 samples, 12.6 MB document): 0.97s per sample
    through ``get_one_sample()``, which is 4,050s to gather the whole project
    for one batch download.  A single scan filtered against 250 names took
    1.05s, and against 1,000 names 0.76s.

    Names are chunked so that a large selection does not have to be assembled
    into one reply, and a name matching no run is simply absent from the
    result.  Where two runs carry the same ``Sample_name`` the lower run key
    wins, which is the sample ``get_one_sample()`` would have returned.

    Deadlines propagate rather than falling back, on the same reasoning as
    ``get_one_sample()``: a database too slow to meet this deadline should not
    then be asked to do the same work one sample at a time.
    """
    rows_by_name = {}
    wanted_all = [name for name in dict.fromkeys(sample_names) if name]

    for start in range(0, len(wanted_all), chunk_size):
        wanted = wanted_all[start:start + chunk_size]
        pipeline = [
            {'$match': {'_id': project_id}},
            {'$limit': 1},
            {'$project': {
                '_matched': {'$filter': {
                    'input': {'$objectToArray': '$runs'},
                    'as': 'r',
                    'cond': {'$in': [
                        {'$arrayElemAt': ['$$r.v.Sample_name', 0]}, wanted]},
                }},
            }},
        ]
        with pymongo.timeout(page_query_timeout()):
            doc = next(iter(collection_handle.aggregate(pipeline)), None)
        if doc is None:
            continue

        # Sorted by run key, so a duplicated Sample_name resolves the same way
        # _fetch_sample_slice() resolves it.
        for entry in sorted(doc.get('_matched') or [],
                            key=lambda e: e.get('k') or ''):
            rows = entry.get('v')
            if not rows:
                continue
            name = rows[0].get('Sample_name')
            if name is None or name in rows_by_name:
                continue
            rows_by_name[name] = replace_space_to_underscore(rows)

    return rows_by_name


def _get_one_sample_full_scan(project_name, sample_name):
    """Original whole-document implementation, kept as a fallback.

    Used only if the server-side slice above fails (e.g. an aggregation operator
    the backing engine does not support), so a server quirk degrades performance
    rather than breaking sample pages outright.
    """
    project = validate_project(get_one_project(project_name), project_name)
    prepare_project_linkid(project)

    runs = project['runs']
    sample_keys = sorted(runs.keys())

    sample_out = None
    prev_sample = None
    next_sample = None
    current_index = None

    for idx, sample_num in enumerate(sample_keys):
        current = runs[sample_num]
        try:
            if len(current) > 0 and current[0]['Sample_name'] == sample_name:
                sample_out = current
                current_index = idx
                break
        except Exception:
            # should not get here but we do sometimes for new projects, issue 194
            pass

    if current_index is not None:
        if current_index > 0:
            prev_sample = runs[sample_keys[current_index - 1]]
        if current_index < len(sample_keys) - 1:
            next_sample = runs[sample_keys[current_index + 1]]

    return project, sample_out, prev_sample, next_sample


def get_one_sample(project_name, sample_name):
    """Return ``(project, sample_rows, prev_sample, next_sample)`` for one sample.

    The project document is returned WITHOUT ``runs``.  Loading ``runs`` — every
    sample and every feature row in the project — to render a single sample page
    pulled megabytes from the database per request and was the read
    amplification behind the repeated production outages of 2026-07/08.
    No caller of this function uses ``project['runs']``.

    ``prev_sample``/``next_sample`` are name-only stubs: the sole consumer
    (``views.sample_page``) reads ``[0]['Sample_name']`` from them for the
    prev/next navigation links.

    Two ways to get the rows, tried in order.  The sample index
    (``feature_index.sample_slice_from_index``) is three point reads and does
    not grow with the project; the aggregation (``_fetch_sample_slice``) asks
    the server to unpack every run and does -- 1,033 ms against 1.6 ms on the
    largest prod project, measured 2026-09-18.  The aggregation is kept
    because the index only covers what ``indexable_projects_query`` covers,
    which superseded versions are not, and because it declines whenever it
    is not sure.
    """
    try:
        with pymongo.timeout(page_query_timeout()):
            # get_one_project_sans_runs() carries the full lookup semantics —
            # ObjectId, alias, project name, older versions (current=False) and
            # deleted-version redirect tombstones — while excluding runs.
            project = get_one_project_sans_runs(project_name, SAMPLE_ROUTE_PROJECTION)

            if project is None:
                # Preserve the previous not-found behaviour (log, return None).
                return validate_project(None, project_name), None, None, None

            # Match on the RESOLVED id: for a tombstone redirect this is the
            # surviving project, which is not the id in the URL.  The sample
            # index is asked first; it declines rather than guesses, so the
            # aggregation below is still the path for anything it does not
            # hold -- superseded versions, projects not yet reindexed after a
            # schema bump, samples it has no document for.
            indexed = _sample_slice_from_index(project['_id'], sample_name)
            if indexed is not None:
                rows, prev_name, next_name = indexed
            else:
                rows, prev_name, next_name = _fetch_sample_slice(
                    {'_id': project['_id']}, sample_name)
    except PyMongoError as exc:
        # ExecutionTimeout subclasses OperationFailure, so the error type alone
        # cannot tell a deadline from an unsupported aggregation operator.
        # Let deadlines propagate — falling back to the slower whole-document
        # scan is the last thing a database under stress needs.
        if getattr(exc, 'timeout', False):
            logging.warning(
                "get_one_sample: timed out after %ss loading %s/%s",
                page_query_timeout(), project_name, sample_name)
            raise
        logging.warning(
            "get_one_sample: server-side sample lookup failed for %s (%s); "
            "falling back to a full project scan", project_name, exc)
        return _get_one_sample_full_scan(project_name, sample_name)

    # validate_project() used to normalise space-containing keys for every
    # caller.  It needed the whole runs dict to do that, so apply the same
    # normalisation to just this sample's rows instead.
    if rows:
        rows = replace_space_to_underscore(rows)

    prev_sample = [{'Sample_name': prev_name}] if prev_name is not None else None
    next_sample = [{'Sample_name': next_name}] if next_name is not None else None

    return project, rows, prev_sample, next_sample


def is_macos_metadata_file(path):
    """True for the AppleDouble files macOS adds when it archives a folder.

    Finder and macOS ``tar`` write a ``._<name>`` sidecar next to each file, and
    zips made on a Mac carry them under ``__MACOSX/``. A sidecar holds extended
    attributes, not the file's content, but it keeps the file's suffix, so any
    lookup by name finds it too. The 2025-02-18 CCLE archive on dev carries
    ``._ccle_hg38_ecDNA_context_calls.tsv`` beside the real file; reading it as
    UTF-8 failed and logged an ERROR on the project's first page view
    (measured 2026-10-26).
    """
    parts = str(path).replace('\\', '/').rstrip('/').split('/')
    return parts[-1].startswith('._') or '__MACOSX' in parts


def initialize_ecDNA_context(project, fs=None):
    """
    Check for and initialize the ecDNA_context dictionary in a project.

    If the ecDNA_context dictionary already exists in the project, return immediately.
    If it doesn't exist, create a dictionary populated from ecDNA_context_calls.tsv files
    in the project's tar file and save it to the project in the database.

    Args:
        project: The project dictionary from the database
        fs: Where to read the archive from, for a caller that can't wait for a replica
            to have it: a failed read stores an empty context for good.

    Returns:
        None - modifies the project in the database if needed
    """
    # Check if ecDNA_context already exists
    if 'ecDNA_context' in project:
        logging.debug(f"Project {project.get('project_name', project['_id'])} already has ecDNA_context")
        return

    # Create ecDNA_context dictionary
    logging.info(f"Initializing ecDNA_context for project {project.get('project_name', project['_id'])}")
    ecDNA_context = {}

    # Check if project has a tarfile
    if 'tarfile' not in project:
        logging.warning(
            f"Project {project.get('project_name', project['_id'])} has no tarfile, storing empty ecDNA_context")
    else:
        # Get the tar file from GridFS and extract ecDNA_context_calls.tsv files
        try:
            tar_id = project['tarfile']
            tar_gridfs_file = (fs or fs_handle).get(ObjectId(tar_id))
            logging.debug(f"Retrieved tarfile from GridFS for project {project.get('project_name', project['_id'])}")

            # Open tar file and look for ecDNA_context_calls.tsv files
            with tarfile.open(fileobj=tar_gridfs_file, mode='r:gz') as tar:
                # Find all members ending with ecDNA_context_calls.tsv
                context_files = [m for m in tar.getmembers()
                                 if m.name.endswith('ecDNA_context_calls.tsv')
                                 and not is_macos_metadata_file(m.name)]

                logging.info(f"Found {len(context_files)} ecDNA_context_calls.tsv file(s) in project tar")

                # Process each file
                for member in context_files:
                    try:
                        # Extract and read the file
                        file_obj = tar.extractfile(member)
                        if file_obj:
                            content = file_obj.read().decode('utf-8')
                            lines = content.strip().split('\n')

                            logging.debug(f"Processing {member.name} with {len(lines)} line(s)")

                            # Parse each line
                            for line in lines:
                                line = line.strip()
                                if line:  # Skip empty lines
                                    parts = line.split(None, 1)  # Split on first whitespace
                                    if len(parts) >= 2:
                                        key = parts[0]
                                        value = parts[1].strip()
                                        ecDNA_context[key] = value
                                        logging.debug(f"Added ecDNA_context: {key} -> {value}")
                                    elif len(parts) == 1:
                                        # Handle case where there's only a key with no value
                                        key = parts[0]
                                        ecDNA_context[key] = ""
                                        logging.debug(f"Added ecDNA_context: {key} -> (empty)")
                    except Exception as e:
                        logging.error(f"Error processing {member.name}: {e}")

            logging.info(f"Populated ecDNA_context with {len(ecDNA_context)} entries")

        except Exception as e:
            logging.error(f"Error reading tarfile for ecDNA_context: {e}")
            logging.exception("Full traceback:")

    # Update the project in the database. Old versions too: this is derived
    # from this version's own archive, and a superseded version that cannot
    # store it re-reads the whole archive on every visit.
    query = combine(OPENABLE_WITH_PAYLOAD_QUERY, _id=project['_id'])
    new_values = {"$set": {'ecDNA_context': ecDNA_context}}
    collection_handle.update_one(query, new_values)

    # Update the local project object as well
    project['ecDNA_context'] = ecDNA_context
    logging.debug(f"ecDNA_context initialized and saved for project {project.get('project_name', project['_id'])}")


# The keys sample_data_from_feature_list() rolls up, in the order the pandas
# implementation it replaced produced them (it took the intersection of this
# list with the DataFrame's columns, so the order came from here, not the data).
_SAMPLE_DATA_COLUMNS = ['Sample_name', 'Oncogenes', 'Classification', 'Feature_ID',
                        'Sample_type', "Cancer_type", 'Tissue_of_origin',
                        'extra_metadata_from_csv']

# Classification strings that mean "no classification", stripped before counting.
_INVALID_CLASSIFICATIONS = {None, 'NA', 'None', 'Not Provided', ''}


def is_nan(value):
    """True for a float NaN, the value a blank spreadsheet cell becomes in pandas."""
    return isinstance(value, float) and value != value


def nan_to_none(constant):
    """``json.load(..., parse_constant=nan_to_none)``: Python's json reads the
    non-standard NaN and Infinity literals as floats, and the site would store
    them; a run.json written from a table with blank cells carries them."""
    return None


def sample_data_from_feature_list(features_list, present_keys=None):
    """
    extracts sample data from a list of features

    ## only these fields are returned in the sample data for search!! ##
    [['Sample_name', 'Oncogenes', 'Classification', 'Feature_ID', 'Sample_type', 'Tissue_of_origin', 'extra_metadata_from_csv']]

    This was a pandas rollup: build a DataFrame, ``groupby('Sample_name').groups``,
    then ``df.iloc[indices]`` once per sample.  That materialised a fresh
    sub-DataFrame -- a copy of eight object-dtype columns -- for every sample, and
    the loop body immediately converted the columns it wanted back into Python
    lists with ``.values.tolist()`` to do set/Counter arithmetic on them.  Grouping
    the rows directly gives the same answer without the copies: measured over every
    project in the local database (30 projects, 8,203 feature rows, 3,216 samples,
    2026-09-06) the output is identical and the cost falls from 23.2 to 5.9 us per
    feature row, a factor of 3.9.

    A missing value is ``None``.  It used to be ``float('nan')``, which is what
    ``pd.DataFrame`` filled in for an absent key, kept on purpose so the output
    stayed identical to the pandas version.  But NaN is not JSON, pages printed it
    as "nan", and the schema rejects it: on prod, 2026-12-17, seven live projects
    held it in ``sample_data``.  A NaN a feature row itself carries (metadata
    sheets stored blank cells that way before 2026-12-08) is read as missing too.

    One detail is load-bearing, and easy to lose:

    - ``present_keys`` is the set of keys to treat as available columns.  pandas
      took the column list from the whole DataFrame, so which optional fields
      appear in the result depended on *every* row passed in.  A caller that passes
      a subset of a project's rows must therefore pass the full project's key set,
      or the samples it kept will silently lose a column.  Not hypothetical:
      "PCAWG filtered" carries Cancer_type on 3,749 of its 3,880 feature rows
      (measured locally 2026-09-06).  Defaults to the keys in ``features_list``.
    """
    if not features_list:
        return []

    if present_keys is None:
        present_keys = set()
        for row in features_list:
            present_keys.update(row.keys())
    cols = [col for col in _SAMPLE_DATA_COLUMNS if col in present_keys]

    grouped = defaultdict(list)
    for row in features_list:
        grouped[row.get('Sample_name')].append(row)

    missing = None  # see the docstring
    sample_data = []
    for sample_name in sorted(grouped):   # pandas groupby sorts its keys
        rows = grouped[sample_name]
        sample_dict = dict()
        sample_dict['Sample_name'] = sample_name
        sample_dict['Oncogenes'] = sorted(set(flatten(
            [row.get('Oncogenes', missing) for row in rows], sort=False)))

        all_classifications = flatten(
            [row.get('Classification', missing) for row in rows], sort=False)
        classifications = [c for c in all_classifications
                           if c not in _INVALID_CLASSIFICATIONS]
        sample_dict['Classifications'] = list(set(classifications))
        class_counts = Counter(classifications)
        sample_dict['Classifications_counted'] = [
            f"{c} ({count})" if count > 1 else c
            for c, count in sorted(class_counts.items())
        ]
        sample_dict['Features'] = len(classifications) if classifications else 0

        for key in ('Sample_type', 'Cancer_type', 'Tissue_of_origin'):
            if key in cols:
                # pandas read .values[0]: the first row of the group in input order.
                value = rows[0].get(key, missing)
                sample_dict[key] = missing if is_nan(value) else value
        sample_data.append(sample_dict)
    return sample_data


def get_all_alias():
    """
    Gets all alias names in the db
    """
    return collection_handle.distinct('alias_name')
    

def resolve_redirect_tombstone(project, projection=None):
    redirect_to = project.get('redirect_to_project') if project else None
    if not redirect_to:
        return None
    try:
        redirected = collection_handle.find_one(
            combine(NOT_DELETED_QUERY, _id=ObjectId(str(redirect_to))), projection)
        if redirected is not None:
            prepare_project_linkid(redirected)
            return redirected
        # The tombstone points at whichever version was current when it was
        # deleted, and that version may itself have been superseded since. Ask
        # its chain for the head; fall back to the array scan for a target the
        # backfill has not reached.
        target = collection_handle.find_one(
            {'_id': ObjectId(str(redirect_to))}, lineage.POINTER_PROJECTION)
        current = (lineage.latest_version(collection_handle, target,
                                          lineage.POINTER_PROJECTION)
                   if target is not None else None)
        if current is not None:
            # status_query(LIVE) and not a bare _id lookup: the old array scan
            # asked only for a live head, and a tombstone whose whole chain has
            # since been soft-deleted must keep resolving to nothing rather
            # than redirecting a visitor into a deleted project.
            redirected = collection_handle.find_one(
                status_query(LIVE, _id=current['_id']), projection)
            if redirected is not None:
                prepare_project_linkid(redirected)
                return redirected

        redirected = collection_handle.find_one(
            status_query(LIVE, **{'previous_versions.linkid': str(redirect_to)}),
            projection)
        if redirected is not None:
            prepare_project_linkid(redirected)
            return redirected
    except Exception:
        logging.error(f"Could not resolve redirect tombstone {project.get('_id')} to {redirect_to}")
    return None


def current_flags(project):
    """*project*'s status flags, read from the primary.

    status_after() computes the status a half-write will produce from the flags
    already on the document, so it is only ever as right as the document it is
    handed.  Every read in these two views goes through collection_handle,
    which is SECONDARY_PREFERRED -- and on DocumentDB a read issued straight
    after a write usually returns the value from before it: 34 of 40 in a tight
    loop against caper-dev, measured 2026-08-28, each one exactly one write
    behind.

    That is not a theoretical window.  A project edit calls project_update()
    and then project_delete() back to back, so the second one recomputes the
    status from a document the first one has already changed.  Re-aggregating
    twice on dev on 2026-08-28 produced one version stored as 'SOFT_DELETED'
    while its flags said SUPERSEDED, and one that came out right -- the same
    code, decided by replica lag.

    The flags are two booleans, so re-reading them is cheap, and it is only the
    status computation that needs them: permission checks and payload reads
    stay on the secondary where they belong.
    """
    fresh = collection_handle_primary.find_one(
        {'_id': project['_id']}, {field: 1 for field in STATUS_FLAG_FIELDS})
    return {**project, **fresh} if fresh else project


def get_one_project(project_name_or_uuid):
    """
    Gets one project from name or UUID. 
    
    if name, then checks the DB for an "alias" field, then gets that project if it has one 
    
    """
    
    try:
        project = collection_handle.find(
            combine(NOT_DELETED_QUERY, _id=ObjectId(project_name_or_uuid)))[0]
        prepare_project_linkid(project)
        return project

    except:
        project = None

    # backstop using the name the old way
    if project is None:
        ## first try finding the alias name
        try:
            project = collection_handle.find(
                combine(NOT_DELETED_QUERY, alias_name=project_name_or_uuid))[0]
            prepare_project_linkid(project)
            return project
        except:
            project = None

        ## then find project via project name
        try:
            project = collection_handle.find_one(
                combine(NOT_DELETED_QUERY, project_name=project_name_or_uuid))
            if project is not None:
                logging.warning(f"Could not lookup project {project_name_or_uuid}, had to use project name!")
                prepare_project_linkid(project)
                return project
        except:
            project = None


    ## Maybe we are looking for a superseded version: PRIOR_VERSION_QUERY is the
    ## fallback every cleanup tool has missed.  It matches SUPERSEDED documents
    ## and the TOMBSTONE documents that redirect -- deliberately both, since
    ## excluding tombstones here is what breaks deleted-version redirects.
    if project is None:
        try:
            project = collection_handle.find_one(
                combine(PRIOR_VERSION_QUERY, _id=ObjectId(project_name_or_uuid)))
            if project is not None and deleted_projects.chain_is_deleted(collection_handle, project):
                # An older version of a deleted project goes with it.
                return None
            if project is not None:
                redirected = resolve_redirect_tombstone(project)
                if redirected is not None:
                    return redirected
                prepare_project_linkid(project)
                logging.warning(f"Could not lookup project {project_name_or_uuid}, had to use previous project ids!")

                return project
        except:
            project = None

    if project is None:
        try:
            project = collection_handle.find_one(
                combine(PRIOR_VERSION_QUERY, project_name=project_name_or_uuid))
            if project is not None and deleted_projects.chain_is_deleted(collection_handle, project):
                # An older version of a deleted project goes with it.
                return None
            if project is not None:
                redirected = resolve_redirect_tombstone(project)
                if redirected is not None:
                    return redirected
                prepare_project_linkid(project)
                logging.warning(f"Could not lookup project {project_name_or_uuid}, had to use previous project ids!")

                return project
        except:
            project = None



    if project is None:
        logging.error(f"Project is None for {project_name_or_uuid}")

    return project



def get_one_deleted_project(project_name_or_uuid):
    try:

        # old cursor
        project = collection_handle.find(
            combine(DELETE_FLAG_QUERY, _id=ObjectId(project_name_or_uuid)))[0]

        prepare_project_linkid(project)
        return project

    except:
        project = None

    # backstop using the name the old way
    if project is None:
        project = collection_handle.find_one(
            combine(NOT_DELETED_QUERY, project_name=project_name_or_uuid))
        logging.warning(f"Could not lookup project {project_name_or_uuid}, had to use project name!")
        # Only when the backstop found something: the line below used to run
        # unconditionally, so a lookup that found nothing raised TypeError out
        # of this function instead of returning None.  Callers check for None
        # -- the lines just below do -- and never saw one.
        if project is not None:
            prepare_project_linkid(project)

    if project is None:
        logging.error(f"Project is None for {project_name_or_uuid}")

    return project


def check_if_db_field_exists(project, field):
    try:
        if project[field]:
            return True
    except:
        return False



def get_date():
    today = datetime.datetime.now()
    date = today.strftime('%Y-%m-%dT%H:%M:%S.%f')
    return date


def get_date_short():
    today = datetime.datetime.now()
    date = today.strftime('%Y-%m-%d')
    return date


# Minimum AmpliconClassifier version considered current. Projects containing
# results from any AC release older than this are flagged so users know the
# classifications may be out of date.
MIN_CURRENT_AC_VERSION = (2, 0)

# Return values of classify_ac_version().
AC_VERSION_CURRENT = 'current'            # all identifiable AC versions are >= v2
AC_VERSION_OUTDATED = 'outdated'          # at least one identifiable AC version < v2
AC_VERSION_UNIDENTIFIED = 'unidentified'  # no AC version could be identified


def classify_ac_version(ac_version_str):
    """Classify a project's AmpliconClassifier version string.

    AC_version is a comma-separated string of the AC versions detected across a
    project's samples. It may also be a placeholder ('NA', 'None', ...), an empty
    string, or None when no version could be determined. When multiple versions
    are present, each is checked and the most concerning state wins.

    Returns one of:
      AC_VERSION_OUTDATED     - at least one identifiable AC version predates v2.0
      AC_VERSION_UNIDENTIFIED - no AC version could be identified for the project
      AC_VERSION_CURRENT      - all identifiable AC versions are >= v2.0
    """
    identified = False
    for token in str(ac_version_str or '').split(','):
        match = re.search(r'\d+(?:\.\d+)*', token)
        if not match:
            continue
        identified = True
        parts = tuple(int(p) for p in match.group(0).split('.'))
        # Pad/truncate to the threshold length so "2" compares equal to "2.0".
        n = len(MIN_CURRENT_AC_VERSION)
        normalized = (parts + (0,) * n)[:n]
        if normalized < MIN_CURRENT_AC_VERSION:
            return AC_VERSION_OUTDATED
    return AC_VERSION_CURRENT if identified else AC_VERSION_UNIDENTIFIED


VERSION_HISTORY_FIELDS = [
    'ASP_version', 'AA_version', 'AC_version', 'aggregator_version',
    'Reconstruction_tools', 'CoRAL_version',
]
DELETED_VERSION_HISTORY_FIELDS = [
    'version_deleted_from_history',
    'payload_purged',
    'redirect_to_project',
    'delete_date',
]


def _current_version_history_entry(project):
    entry = {
        'date': project.get('date', '1999-01-01T00:00:00.000000'),
        'linkid': str(project.get('linkid', project['_id'])),
        'publication_tag': project.get('publication_tag'),
    }
    for field in VERSION_HISTORY_FIELDS:
        entry[field] = project.get(field, 'NA')
    return entry


def _deleted_version_history_entry(tombstone):
    entry = {
        'date': tombstone.get('date', '1999-01-01T00:00:00.000000'),
        'linkid': str(tombstone['_id']),
    }
    for field in VERSION_HISTORY_FIELDS:
        entry[field] = tombstone.get(field, 'NA')
    for field in DELETED_VERSION_HISTORY_FIELDS:
        if field in tombstone:
            entry[field] = tombstone[field]
    entry.setdefault('version_deleted_from_history', True)
    entry.setdefault('payload_purged', True)
    return entry


def _version_history_linkids(project):
    linkids = []
    project_id = project.get('_id', project.get('linkid'))
    if project_id:
        linkids.append(str(project_id))
    # Third copy of "read previous_versions[]" that this module used to carry.
    # They disagreed about the pre-April 2024 encoding, which is how five
    # documents ended up with a history table nothing could follow.
    for linkid, _encoding in iter_lineage_references(project):
        linkids.append(linkid)
    return list(dict.fromkeys(linkids))


def _deleted_version_entries_for_project(project, members=None):
    """Tombstones redirecting into this project's history.

    *members*, when given, is the chain read from the pointers, and its ids are
    what a tombstone redirects to: a deleted version points at whichever member
    was the head when it was deleted, which is not always the head now, so
    asking only about the current document would miss it. The array path passes
    nothing and keeps using the ids the array names.
    """
    if members is not None:
        project_ids = list(dict.fromkeys(str(member['_id']) for member in members))
    else:
        project_ids = _version_history_linkids(project)
    if not project_ids:
        return []
    projection_fields = ['date'] + VERSION_HISTORY_FIELDS + DELETED_VERSION_HISTORY_FIELDS
    try:
        cursor = collection_handle.find(
            # Was a hand-written copy of STATUS_QUERIES[TOMBSTONE].  The grep
            # guard only looks for 'delete' and 'current' literals, so it walked
            # past this one; scripts/diagnostics/validate_project_lineage.py's I18 found it.
            combine(STATUS_QUERIES[TOMBSTONE],
                    redirect_to_project={'$in': project_ids}),
            {field: 1 for field in projection_fields},
        )
        entries = [_deleted_version_history_entry(doc) for doc in cursor]
        try:
            cursor.close()
        except Exception:
            pass
        return entries
    except Exception as e:
        logging.error(f"Error loading deleted version tombstones for project {project_ids[0]}: {e}")
        return []


def _merge_deleted_version_entries(entries, deleted_entries):
    merged = []
    by_linkid = {}
    for entry in entries:
        linkid = entry.get('linkid')
        if linkid:
            by_linkid[str(linkid)] = entry
        merged.append(entry)
    for deleted_entry in deleted_entries:
        linkid = str(deleted_entry['linkid'])
        if linkid in by_linkid:
            by_linkid[linkid].update(deleted_entry)
        else:
            merged.append(deleted_entry)
    return merged


def _sort_history_entries_newest_first(entries):
    return sorted(entries, key=lambda entry: entry.get('date') or '', reverse=True)


HISTORY_PROJECTION = {
    field: 1 for field in
    ['date', 'linkid', 'project_name', 'version_chain_id', 'version_ordinal',
     'is_latest', 'publication_tag'] + VERSION_HISTORY_FIELDS + DELETED_VERSION_HISTORY_FIELDS
}


def _history_entry_for_member(member):
    """One history row, read from the version's own document.

    The pointer path's replacement for _backfill_version_info_from_db(): that
    exists because an array entry carries a copy of the version fields and the
    copy is often absent or 'NA', so the reader has to go and fetch the document
    anyway -- one extra query per history table, and 'NA' in the column whenever
    it failed. A chain member *is* the document, so there is nothing to
    reconcile and nothing to fetch.
    """
    if is_tombstone(member):
        return _deleted_version_history_entry(member)
    return _current_version_history_entry(member)


def _previous_versions_from_pointers(project):
    """(entries, msg) built from the lineage pointers, or None if unpointered.

    Returning None rather than an empty list is the whole safety property: a
    document the backfill never reached falls back to the array it has always
    had, instead of rendering a project with no history.
    """
    members = lineage.chain_members(collection_handle, project, HISTORY_PROJECTION)
    if members is None:
        return None

    entries = [_history_entry_for_member(member) for member in members]

    # Deleted versions are still reached by redirect_to_project. They are not
    # chain members: both tombstones on production sit in single-member chains
    # of their own and redirect across a chain boundary into the chain they were
    # deleted from, so the pointers cannot see them. Measured 2026-08-27.
    entries = _merge_deleted_version_entries(
        entries, _deleted_version_entries_for_project(project, members))
    entries = _sort_history_entries_newest_first(entries)

    msg = None
    if not lineage.is_head(project, members):
        current = lineage.head(members)
        if current is not None:
            msg = (f"Viewing an older version of the project. "
                   f"View latest version <a href='/project/{str(current['_id'])}'>here</a>")
    return entries, msg


def previous_versions(project):
    """The project's version history, newest first, and a message or None.

    Read from the lineage pointers, and only from them.

    The denormalised previous_versions[] array was read here as a fallback for
    any document the backfill had not reached. That fallback was removed on
    2026-09-02, once both databases held no such document: caper 240 of 240
    with pointers, caper-dev 164 of 164. The array is still written, and still
    read by the resolver and the audit log, both of which say why at their own
    call sites.

    A document that somehow arrives without pointers now renders as a project
    with no history rather than falling back. That is the intended outcome: the
    fallback made a missing pointer invisible, and invariant I1 is what reports
    it instead.
    """
    from_pointers = _previous_versions_from_pointers(project)
    if from_pointers is not None:
        return from_pointers
    logging.warning(
        'lineage: project %s has no version_chain_id, so its history cannot be '
        'read. Run scripts/maintenance/backfill_project_status.py; invariant I1 lists these.',
        project.get('_id'))
    return [], None


# _previous_versions_from_array() was removed on 2026-09-02. It rendered a
# project's history by scanning previous_versions[] -- forward for the
# document's own entries, and in reverse with a
# {'previous_versions.linkid': ...} query to find the head. Both are now
# read from the lineage pointers, which every document in both databases
# has: caper 240 of 240, caper-dev 164 of 164, measured that day.


def form_to_dict(form):
    # print(form)
    run = form.save(commit=False)
    form_dict = model_to_dict(run)
    # Not a model field, so model_to_dict() leaves it out.
    if 'keep_current' in form.fields:
        form_dict['keep_current'] = bool(form.cleaned_data.get('keep_current'))

    if "alias" in form_dict:
        try:
            form_dict['alias'] = form_dict['alias'].replace(' ', '_')
            print(f'alias for this project is: {form_dict["alias"]}')
        except:
            print('No alias provided, probably Null')
    return form_dict



def get_latest_project_version(project):
    """The head of this project's chain, or *project* itself if it is the head.

    Reads the pointers, and falls back to the reverse array scan for documents
    the backfill has not reached. The pointer read is also the only one of the
    two that can see a reference stored in the pre-April 2024 encoding: the
    array query matches on previous_versions.linkid, and a legacy entry has no
    linkid to match, so those documents used to report themselves as the latest
    version of their own chain.
    """
    # Two queries rather than one, and deliberately: the chain is read with a
    # projection so an eight-version chain does not pull eight ~690 KB
    # documents into memory to find out which _id is the head.
    current = lineage.latest_version(collection_handle, project,
                                     lineage.POINTER_PROJECTION)
    if current is not None and current.get('_id') != project.get('_id'):
        current = collection_handle.find_one({'_id': current['_id']})
    elif current is None:
        # No pointers, so no chain. Removed as a fallback on 2026-09-02: the
        # reverse array scan could not see a pre-April 2024 reference anyway --
        # it matches on previous_versions.linkid and a legacy entry has no
        # linkid -- so it reported those documents as the latest version of
        # their own chain, which is the bug it looked like it was preventing.
        return project

    if current is None or current.get('_id') == project.get('_id'):
        return project

    prepare_project_linkid(current)
    return current

# What reading a chain's membership needs from each member.
_MEMBERSHIP_PROJECTION = dict(lineage.POINTER_PROJECTION, project_members=1)


def project_members_of(project):
    """The project's member list, read from the current version.

    Membership is chain-level (project_fields.CHAIN_LEVEL): a member of the
    project is a member of every version. Each version stores its own copy, but
    an edit writes only the current version, so an old version's copy is frozen
    at the moment it was superseded. On prod on 2026-10-03, 22 of 88 superseded
    versions with a live head had a different list, and in all 22 the head named
    someone the old copy did not: people added later could not open the
    project's older private versions.

    The site's is_user_a_project_member() and the API's access check both read
    this, so the two cannot answer differently for the same old version.
    """
    if classify_status(project) == SUPERSEDED:
        members = lineage.chain_members(collection_handle, project, _MEMBERSHIP_PROJECTION)
        if members and not lineage.is_head(project, members):
            head = lineage.head(members)
            if head is not None:
                return head.get('project_members') or []
    return project.get('project_members') or []


def get_one_project_sans_runs(project_name_or_uuid, projection=None):
    """
    Gets one project from name or UUID, excluding the 'runs' field to reduce memory usage.

    if name, then checks the DB for an "alias" field, then gets that project if it has one

    This is useful when you only need project metadata without the full sample/feature data.

    Callers that need even less than "everything but runs" may pass their own
    ``projection``.  Doing that here, rather than in a separate loader, keeps the
    lookup chain below (ObjectId, alias, project name, non-current versions and
    deleted-version redirect tombstones) in one place — it is easy to get wrong.
    Any custom projection must still be an exclusion of unwanted fields, or an
    inclusion that keeps everything the caller and ``prepare_project_linkid()``
    touch (``_id``, ``linkid``, ``delete``, ``current``, ``redirect_to_project``).
    """

    # Projection to exclude the runs field
    if projection is None:
        projection = {'runs': 0}

    try:
        project = collection_handle.find(
            combine(NOT_DELETED_QUERY, _id=ObjectId(project_name_or_uuid)), projection)[0]
        prepare_project_linkid(project)
        return project

    except:
        project = None

    # backstop using the name the old way
    if project is None:
        ## first try finding the alias name
        try:
            project = collection_handle.find(
                combine(NOT_DELETED_QUERY, alias_name=project_name_or_uuid), projection)[0]
            prepare_project_linkid(project)
            return project
        except:
            project = None

        ## then find project via project name
        try:
            project = collection_handle.find_one(
                combine(NOT_DELETED_QUERY, project_name=project_name_or_uuid), projection)
            if project is not None:
                logging.warning(f"Could not lookup project {project_name_or_uuid}, had to use project name!")
                prepare_project_linkid(project)
                return project
        except:
            project = None


    ## Maybe we are looking for a superseded version -- see get_one_project().
    if project is None:
        try:
            project = collection_handle.find_one(
                combine(PRIOR_VERSION_QUERY, _id=ObjectId(project_name_or_uuid)), projection)
            if project is not None and deleted_projects.chain_is_deleted(collection_handle, project):
                # An older version of a deleted project goes with it.
                return None
            if project is not None:
                redirected = resolve_redirect_tombstone(project, projection)
                if redirected is not None:
                    return redirected
                prepare_project_linkid(project)
                logging.warning(f"Could not lookup project {project_name_or_uuid}, had to use previous project ids!")

                return project
        except:
            project = None

    if project is None:
        try:
            project = collection_handle.find_one(
                combine(PRIOR_VERSION_QUERY, project_name=project_name_or_uuid), projection)
            if project is not None and deleted_projects.chain_is_deleted(collection_handle, project):
                # An older version of a deleted project goes with it.
                return None
            if project is not None:
                redirected = resolve_redirect_tombstone(project, projection)
                if redirected is not None:
                    return redirected
                prepare_project_linkid(project)
                logging.warning(f"Could not lookup project {project_name_or_uuid}, had to use previous project ids!")

                return project
        except:
            project = None



    if project is None:
        logging.error(f"Project is None for {project_name_or_uuid}")

    return project


def flatten(nested, lst=True, sort=True):
    """
    Recursively flattens a nested list and optionally sorts the result.
    Removes empty strings and single quotes from elements.

    Args:
        nested: A potentially nested list structure
        lst: Whether to return a list (if False, returns the internal working list)
        sort: Whether to sort the final result (only applies if lst=True)

    Returns:
        A flattened list of non-empty strings with quotes removed
    """

    def helper(items):
        for item in items:
            if isinstance(item, list):
                yield from helper(item)
            elif item:  # Checks for non-empty strings
                cleaned = item.replace("'", '')
                if cleaned:  # Check again after cleaning
                    yield cleaned

    result = list(helper(nested))
    return sorted(result) if lst and sort else result


def validate_project(project, project_name):
    """
    Normalises a project's ``runs`` in memory, and stores nothing.

    1. Keys that contain spaces are respelled with underscores, and numeric
       ``Sample_name`` values become strings.  The caller gets the corrected
       rows in ``project['runs']``; the stored document is left as it is.
    2. A project with no ``runs`` at all (an emptied one) is returned as it is.

    This is a read path -- every project page load runs it -- so it must not
    write: saving the ``runs`` read here back as a whole can overwrite an
    edit stored in between (#809).  The readers of stored ``runs`` accept both
    spellings, and the paths that store newly uploaded or aggregated rows write
    the underscored form.  Measured 2026-12-16: 0 of 258 project documents on
    prod held an old spelling.
    """

    # Handle case where project is None
    if project is None:
        logging.error(f"Cannot validate project: project is None for {project_name}")
        return None

    # project_samples.rows() rather than a subscript: this runs on every
    # project page load, before the empty-project branch, and an emptied
    # project carries no 'runs' at all.  Subscripting it turned "every version
    # of this project was deleted" into a 500 -- measured on dev, 2026-08-28.
    existing_runs = project_samples.rows(project)
    if any(_has_old_spelling(feature)
           for features in existing_runs.values() for feature in features):
        # Handed back in memory, which is what #181 needed (a sample opened
        # right after creation looked up underscore keys in the space-keyed
        # copy still in memory).  Not by re-reading the document: that fetched
        # it a second time on every page load whether or not anything was
        # rewritten (0.6-0.7 s for HMF's 15 MB document, measured on dev
        # 2026-10-16), and a re-read can be served by a replica that has not
        # yet seen a write.
        project_samples.set_rows(project, replace_underscore_keys(existing_runs))

    return project


def _has_old_spelling(feature):
    """True for a feature row with a space in a key or a numeric Sample_name."""
    if any(' ' in key for key in feature.keys()):
        return True
    return isinstance(feature.get('Sample_name'), (int, float))


def prepare_project_linkid(project):
    project['linkid'] = project['_id']


def replace_underscore_keys(runs_from_proj_creation):
    """
    Replaces spaces with underscores in the keys from runs at project creation step.
    Returns a new dictionary with transformed keys.
    Also ensures Sample_name field values are strings, not integers.
    """
    return {
        str(sample): [
            {
                key.replace(" ", "_"): (
                    str(value) if key in ["Sample_name", "Sample name"] else value
                )
                for key, value in feature.items()
            }
            for feature in features
        ]
        for sample, features in runs_from_proj_creation.items()
    }


def create_user_list(string, current_user, add_current_user=True):
    # user_list = str.split(',')
    if add_current_user:
        string = string + ',' + current_user
    # issue 21
    user_list = re.split(' |;|,|\t', string)
    # drop empty strings
    user_list =  [i for i in user_list if i]
    # clean whitespace
    user_list = [x.strip() for x in user_list]
    # remove duplicates
    user_list = list(set(user_list))
    return user_list


def get_projects_close_cursor(query, projection=None):
    """
    Querys the mongo database and closes the cursor after query is complete. 
    Returns a list of projects of the query with linkid set.

    ``projection`` is passed straight to ``find``; a caller that does not need
    ``runs`` should say so, since that field is most of every large document.

    A cursor is a pointer to the result set of a query in MongoDb
    https://stackoverflow.com/questions/36766956/what-is-a-cursor-in-mongodb
    """
    with collection_handle.find(query, projection) as cursor:
        # Get projects and set linkid in one pass
        projs = []
        for proj in cursor:
            proj['linkid'] = proj['_id']
            projs.append(proj)
    cursor.close()

    return projs




# Visibility lives in its own module so the standalone scripts, which have no
# Django, can import it too.  Re-exported here because the call sites that
# predate the split all say `from .utils import ...`.
from .visibility import (               # noqa: F401
    VISIBILITY_VALUES,
    VISIBILITY_QUERY_VALUES,
    PUBLIC_QUERY_VALUES,
    RESTRICTED_QUERY_VALUES,
    normalize_visibility_field,
    is_project_private,
    is_project_public,
    is_project_hidden_public,
    format_visibility_for_display,
)
