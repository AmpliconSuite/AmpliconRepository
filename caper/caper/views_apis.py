"""
API views for the Caper application.
This module contains all API endpoints for file uploads and project management.
"""

import glob
import logging
import math
import os
import re
import shutil
import uuid
import tarfile

from django.conf import settings
from django.contrib.auth.models import User
from django.core.mail import EmailMessage
from django.template.loader import render_to_string
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from django.db.models import Q

from rest_framework.views import APIView
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework import status

from .email_contact import contact_context, reply_to
from .project_status import LIVE, classify, iter_previous_versions, status_query
from . import deleted_projects, lineage, project_samples

from threading import Thread

from .serializers import FileSerializer
from .forms import RunForm
from .classifications import _CANONICAL_CLASSIFICATION, _canonical_classifications
from . import api_features
from . import feature_index
from .harmonize import query as harmonized_query
from .sample_suggestions import suggest_samples
from .request_url import absolute_base, absolute_url
from .api_errors import API_V1_PREFIX
from .utils import (
    deleted_urls_handle,
    collection_handle, get_one_project, get_one_project_sans_runs, form_to_dict,
    get_latest_project_version, normalize_visibility_field, is_project_private,
    fs_handle, PUBLIC_QUERY_VALUES, RESTRICTED_QUERY_VALUES, project_members_of,
)
from .visibility import VISIBILITY_QUERY_VALUES, is_project_hidden_public
from .extra_metadata import *
from .background_tasks import get_background_task_status


def parse_project_members(request):
    """
    Read the 'project_members' form field off a request and return the members
    as a list, in the order they were given.

    The field is a free-text list of usernames/emails separated by whitespace,
    commas or semicolons, and may also be repeated as multiple form fields.
    The first entry is the project owner. Returns [] if nothing was supplied.
    """
    raw = ','.join(request.POST.getlist('project_members'))
    return [member.strip() for member in re.split(r'[\s,;]+', raw) if member.strip()]


class FileUploadView(APIView):
    parser_class = (MultiPartParser,)
    permission_classes = []

    def get(self, request):
        logging.debug('Hello')
        return Response({'response':'success'})

    def post(self, request, format= None):
        '''
        Post API
        '''
        # the first member listed owns the project. Checked before the upload is
        # saved so a bad request does not leave a stray file behind.
        project_members = parse_project_members(request)
        if not project_members:
            return Response({'error': 'project_members is required'},
                            status=status.HTTP_400_BAD_REQUEST)

        current_user = project_members[0]
        file_serializer = FileSerializer(data = request.data)

        if file_serializer.is_valid():
            file_serializer.save()
            form = RunForm(request.POST)
            form_dict = form_to_dict(form)
            proj_name = form_dict['project_name']
            request_file = request.FILES['file']
            # extract contents of file
            logging.info(f'Creating project for user {current_user}')
            if 'MULTIPART' in proj_name:
                _, api_id, final_file, actual_proj_name = proj_name.split('__')
            else:
                api_id = uuid.uuid4().hex

            api_dir = os.path.join(settings.MEDIA_ROOT, api_id)
            os.makedirs(api_dir, exist_ok=True)
            shutil.move(
                os.path.join(settings.MEDIA_ROOT, request_file.name),
                os.path.join(api_dir, request_file.name),
            )

            if 'MULTIPART' in proj_name:
                if str(final_file) in str(request_file.name):
                    ## we've reached the last file in the multifile upload, time to zip them up together
                    print('reached the final file, creating reconstructed zip now. ')
                    reconstructed = os.path.join(api_dir, 'reconstructed.tar.gz')
                    post_files = sorted(glob.glob(os.path.join(api_dir, 'POST*')))
                    with open(reconstructed, 'wb') as _out:
                        for _pf in post_files:
                            with open(_pf, 'rb') as _inp:
                                shutil.copyfileobj(_inp, _out)
                    file = open(reconstructed, 'rb')
                    print('removing POST files now')
                    for _pf in post_files:
                        os.remove(_pf)

                    helper_thread = Thread(target=self.api_helper, args=(form, current_user, file , api_id, actual_proj_name, True))
                    helper_thread.start()
            else:
                ## no multipart, just run the api helper:
                file = open(os.path.join(api_dir, request_file.name), 'rb')
                actual_proj_name = request_file.name.split('.')[0]
                helper_thread = Thread(target=self.api_helper, args=(form, current_user,file, api_id, actual_proj_name))
                helper_thread.start()

            print('hanging up now')
            # Both paths hand off to api_helper in a thread and return before the
            # project exists, so both get the same 'come back later' message.
            return Response({'Message': 'Successfully uploaded. Project creation will take more than 2 mins. Upload may time-out.'}, status=status.HTTP_201_CREATED)
        else:
            return Response(file_serializer.errors, status=status.HTTP_400_BAD_REQUEST)


    def api_helper(self, form, current_user, request_file, api_id,actual_proj_name, multifile = False):
        """
        Helper function for API, to be run asynchronously
        """
        from .views import (
            create_project_helper, extract_project_files,
            upload_file_to_s3
        )
        from .project_events import project_content_changed
        
        logging.info('starting api helper')
        project, tmp_id = create_project_helper(form, current_user, request_file, save = False, tmp_id = api_id, from_api = True)
        if multifile:
            project['project_name'] = actual_proj_name
        logging.info('the project is here: ')
        new_id = project_samples.insert_version(collection_handle, project)
        # A chain of one, as the site's create paths make; without it every
        # later version is left off the chain too (#750).
        lineage.link_new_version(collection_handle, new_id.inserted_id, None)
        # Index-only.  The project is LIVE and therefore indexable from here;
        # extract_project_files fills in runs on another thread and reindexes
        # when it does.  Without this the project is indexable-but-unindexed for
        # the length of the aggregation, which index_coverage() reads as the
        # whole index being behind.  Statistics are deliberately left alone:
        # this path has never counted an API upload in site_statistics, and
        # changing that is a separate question from making it searchable.
        project_content_changed(new_id.inserted_id)
        logging.info(str(new_id))
        project_data_path = os.path.join(settings.MEDIA_ROOT, api_id)
        # move the project location to a new name using the UUID to prevent name collisions
        # new_project_data_path = f"tmp/{new_id.inserted_id}"
        # os.rename(project_data_path, new_project_data_path)
        # project_data_path = new_project_data_path

        file_location = f'{request_file.name}'
        logging.debug('the project is here: ')
        logging.debug(str(file_location))

            # extract the files async also
        samples_to_remove = []
        extract_thread = Thread(target=extract_project_files, args=(tarfile, file_location, project_data_path, new_id.inserted_id, None, None, samples_to_remove))
        extract_thread.start()

        if settings.USE_S3_DOWNLOADS:
            # load the zip asynch to S3 for later use
            file_location = f'{project_data_path}/{request_file.name}'

            s3_thread = Thread(target=upload_file_to_s3, args=(f'{request_file.name}', f'{new_id.inserted_id}/{new_id.inserted_id}.tar.gz'))
            s3_thread.start()


@method_decorator(csrf_exempt, name='dispatch')
class ProjectFileAddView(APIView):
    parser_class = (MultiPartParser,)
    permission_classes = []

    def post(self, request, format=None):
        project_uuid = request.data.get('project_uuid')
        project_key = request.data.get('project_key')

        # Validate project exists
        project = get_one_project(project_uuid)
        if not project:
            return Response({'error': 'Project not found'}, status=status.HTTP_404_NOT_FOUND)

        # If project is not current, get the latest version.  check that the user is still a member of the latest version
        # but compare the project key to the original project version submitted.  This allows a user to run several
        # additions of samples without going back and forth to get the updated uuid and key after each one
        # Equivalent to the flag test this replaced -- `not project.get('current',
        # True) or project.get('delete', False)` -- for every document that can
        # reach this line.  get_one_project() resolves through queries that all
        # name both flags explicitly (NOT_DELETED_QUERY, PRIOR_VERSION_QUERY), so
        # a document with a missing flag cannot arrive here and the defaults in
        # those .get() calls were never exercised.  Stating it as "not LIVE" also
        # sends tombstones down the redirect path, which is what step 4/5 of the
        # resolver already does for them.
        if classify(project) != LIVE:
            # get the latest
            latest_proj = get_latest_project_version(project)
            original_project = project
            project = latest_proj
        else:
            original_project = project

        # Validate user is a project member
        # Get the identifier (could be username or email)
        user_identifier = request.data.get('username')

        # Get all usernames and emails from project members
        project_members = project.get('project_members', [])
        user_objs = User.objects.filter(username__in=project_members) | User.objects.filter(email__in=project_members)
        member_identifiers = set([u.username for u in user_objs] + [u.email for u in user_objs])

        if user_identifier not in member_identifiers:
            return Response({'error': 'User not authorized'}, status=status.HTTP_403_FORBIDDEN)

        # Validate project key
        if original_project.get('privateKey') != project_key:
            return Response({'error': 'Invalid project key'}, status=status.HTTP_403_FORBIDDEN)

        # The new version's id is fixed here, before anything is aggregated, so
        # the aggregator is handed the id of the document its archive will
        # belong to -- the same order the edit page uses.
        from .views import (
            project_update, project_delete, previous_version_entry,
            insert_new_version_placeholder, restore_superseded_version,
        )
        from .background_tasks import _thread_executor

        user = User.objects.get(Q(username=user_identifier) | Q(email=user_identifier))
        old_project_id = str(project['linkid'])
        temp_proj_id = str(ObjectId())
        project_data_path = f"tmp/{temp_proj_id}"

        uploaded_file = request.FILES['file']
        os.makedirs(project_data_path, exist_ok=True)
        file_path = os.path.join(project_data_path, uploaded_file.name)

        with open(file_path, 'wb+') as destination:
            for chunk in uploaded_file.chunks():
                destination.write(chunk)

        # project_update/project_delete check edit rights against request.user;
        # this endpoint authenticates by project key, so the request is anonymous.
        request.user = user
        # Its rows are needed below. Without them, stop while it is still live.
        project_samples.rows(project)
        project_update(request, old_project_id)
        project_delete(request, old_project_id)

        new_prev_versions = list(project.get('previous_versions', []))
        new_prev_versions.append(previous_version_entry(project))

        # What the edit page would post for an append that changes nothing but
        # the samples.  Version fields are left out, so the new version's
        # versions are read from its data alone, as this endpoint always did.
        form_data = {
            'project_name': project.get('project_name', ''),
            'publication_link': project.get('publication_link', ''),
            'description': project.get('description', ''),
            'private': normalize_visibility_field(project.get('private', 'private')),
            'project_members': ','.join(project.get('project_members', [])),
            'alias': project.get('alias_name', ''),
            'accept_license': True,
            # Said either way: a form left without it reads as unticked.
            'keep_current': 'true' if project.get('keep_current') else 'false',
        }

        try:
            insert_new_version_placeholder(
                temp_proj_id, form_data['project_name'], user,
                normalize_visibility_field(form_data['private']))
            _thread_executor.submit(
                self.process_file_in_background,
                [file_path], temp_proj_id, project_data_path, form_data, user,
                new_prev_versions, project,
                task_label=f'API Add Samples: {temp_proj_id}',
            )
        except Exception as e:
            logging.error(f"add_samples_to_project_api - could not start new version "
                          f"{temp_proj_id} of {old_project_id}: {e}")
            try:
                project_samples.delete_version(collection_handle,
                                               {'_id': ObjectId(temp_proj_id)})
            except Exception:
                pass
            restore_superseded_version(old_project_id)
            shutil.rmtree(project_data_path, ignore_errors=True)
            return Response({'error': 'Could not start processing the uploaded file.'},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response({'message': 'Files uploaded successfully and submitted for processing.'}, status=status.HTTP_200_OK)


    def process_file_in_background(self, file_fps, temp_proj_id, project_data_path, form_data,
                                   user, previous_versions, project):
        """Aggregate the upload with the project's archive into the placeholder
        version, through the edit page's pipeline, then email the uploader."""
        from .views import _process_edit_and_notify

        old_project_id = str(project['linkid'])
        _process_edit_and_notify(
            file_fps, temp_proj_id, project_data_path, f"./tmp/{temp_proj_id}",
            form_data, user, None,
            previous_versions, [project.get('views', 0), project.get('downloads', 0)],
            project.get('subscribers', []), project,
            f'http://localhost:8000/project/{old_project_id}/download',
            [], False, False,
            oldFeatured=project.get('featured', False),
            rollback_project_id=old_project_id,
            old_extra_metadata=get_extra_metadata_from_project(project),
        )

        result = collection_handle.find_one({'_id': ObjectId(temp_proj_id)},
                                            {'aggregation_failed': 1, 'error_message': 1})
        if result and not result.get('aggregation_failed'):
            alert_message = f"Aggregation successful. New samples added to project version: {temp_proj_id}"
        else:
            reason = (result or {}).get('error_message') or 'Error performing aggregation.'
            alert_message = (f"Edit project failed. {reason} The project is unchanged "
                             f"at version {old_project_id}.")

        logging.info(f"add_samples_to_project_api - {temp_proj_id}: {alert_message}")
        form_dict = {}
        # add details for the template
        form_dict['SITE_TITLE'] = settings.SITE_TITLE
        form_dict['SITE_URL'] = settings.SITE_URL
        form_dict['sharing_user_email'] = user.email
        form_dict['project_name'] = project.get('project_name', old_project_id)
        form_dict['project_id'] = old_project_id
        form_dict['alert_message'] = alert_message
        form_dict.update(contact_context())

        html_message = render_to_string('contacts/project_api_file_added.html', form_dict)

        email = EmailMessage(
            f"Project update on {form_dict['project_name']}",
            html_message,
            settings.EMAIL_HOST_USER,
            [user.email],
            reply_to=reply_to()
        )
        email.content_subtype = "html"
        email.send(fail_silently=False)


# ===========================================================================
# REST API v1 — programmatic / curl access
# ===========================================================================

from bson.objectid import ObjectId
from django.http import StreamingHttpResponse, HttpResponseRedirect
from rest_framework.authentication import TokenAuthentication, SessionAuthentication
from rest_framework.renderers import JSONRenderer
from rest_framework.exceptions import AuthenticationFailed
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from drf_spectacular.renderers import OpenApiJsonRenderer
from drf_spectacular.views import SpectacularAPIView

from . import api_schema
from .throttles import ApiScopedRateThrottle


# ── Error bodies ────────────────────────────────────────────────────────────

def api_error(message, code, status_code):
    """
    The one error shape for /api/v1/: ``{"error": ..., "code": ...}``.

    `error` is prose for a human reading a terminal; `code` is the stable slug a
    program branches on.  Framework-raised errors (429, malformed JSON, wrong
    method) are given the same shape by caper/api_errors.py, so a v1 client only
    ever has to parse one thing.
    """
    return Response({'error': message, 'code': code}, status=status_code)


def _project_not_found(request, project_id):
    """404 for an id nothing resolves to, saying so when it was a deleted project.

    Still a 404 with code not_found, so no client that branches on either sees
    a change; ``deleted`` and ``deleted_at`` are added, and ``project_name``
    when the project was one this caller could have been told the name of.
    """
    body = {'error': 'Project not found', 'code': 'not_found'}
    row = deleted_projects.find_deleted(deleted_urls_handle, project_id)
    if row is not None:
        body['error'] = 'This project was deleted'
        body['deleted'] = True
        body['deleted_at'] = row.get('deleted_at')
        name = deleted_projects.public_name(row, request)
        if name:
            body['project_name'] = name
    return Response(body, status=status.HTTP_404_NOT_FOUND)


def _access_error(user):
    """
    The right refusal for a caller who may not read this project.

    401 and 403 are not interchangeable here, and the difference is the whole
    point for an unattended client: 401 means *authenticate and try again*, 403
    means *this token will never work, stop retrying*.  Returning 401 to a
    caller who is already authenticated -- which this API used to do -- invites
    exactly the retry loop the status code exists to prevent.

    Neither reveals more than the other: both confirm the project exists, as the
    404-vs-401 split above already did.
    """
    if user is None:
        return api_error('Authentication required', 'authentication_required',
                         status.HTTP_401_UNAUTHORIZED)
    return api_error('You do not have access to this project',
                     'permission_denied', status.HTTP_403_FORBIDDEN)


# ── Auth + access-control helpers ───────────────────────────────────────────

def _authenticate_api_request(request):
    """
    Inspect the Authorization header for a DRF Token.

    Returns:
      (user, None)       — valid token
      (None, None)       — no token present (anonymous caller)
      (None, Response)   — token present but invalid; caller must return this
    """
    auth = TokenAuthentication()
    try:
        result = auth.authenticate(request)
        return (result[0], None) if result else (None, None)
    except AuthenticationFailed as exc:
        return (None, api_error(str(exc), 'invalid_token',
                                status.HTTP_401_UNAUTHORIZED))


def _user_can_access_project(project, user):
    """Return True if user (Django User or None for anonymous) may read project."""
    vis = normalize_visibility_field(project.get('private', 'private'))
    if not is_project_private(vis):
        return True
    if user is None:
        return False
    # Anyone with the link can open a hidden-public project on the site. Through the API,
    # members and site admins can; admins need it to download projects for updates.
    if is_project_hidden_public(vis) and getattr(user, 'is_staff', False):
        return True
    # The current version's list, for an old version too: membership is chain-level.
    members = project_members_of(project)
    return user.username in members or (user.email and user.email in members)


def _admin_from_token(request):
    """(admin user, None), or (None, the refusal).

    A token alone isn't enough, because anyone with an account can make one. A browser
    session never gets this far: these views take no session authentication, so a cookie
    can't reach them and they need no CSRF check.
    """
    user, error = _authenticate_api_request(request)
    if error:
        return None, error
    if user is None:
        return None, api_error('An API token is required.', 'authentication_required',
                               status.HTTP_401_UNAUTHORIZED)
    if not user.is_staff:
        return None, api_error('Only site admins can do this.', 'admin_required',
                               status.HTTP_403_FORBIDDEN)
    return user, None


class ProjectReplaceView(APIView):
    """
    Replace a project's results with a new archive, as the edit form's replace does.

    Admins only, by API token. A multipart POST of:
      document            the archive, built with the aggregator
      expected_latest_id  the version the archive was built from; refused if it has moved on
      dry_run             `true` to report what would happen, or `false` to do it. Required,
                          so a mistyped request can't write.
      metadataFile        optional sheet, replacing the project's metadata

    Answers 202 with a `job_id` for `upload_api/replace-status/<job_id>/`. Refused during
    shutdown mode by ShutdownUploadGuardMiddleware.
    """
    authentication_classes = []
    permission_classes = []
    parser_classes = [MultiPartParser]
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_replace'

    def post(self, request, project_id):
        from . import project_replace

        # Before the body is read, so a refused caller doesn't cost a parse of the archive.
        user, error = _admin_from_token(request)
        if error:
            return error

        dry_run = str(request.data.get('dry_run', '')).lower()
        if dry_run not in ('true', 'false'):
            return api_error('dry_run must be true or false.', 'invalid_dry_run',
                             status.HTTP_400_BAD_REQUEST)
        archive = request.FILES.get('document')
        if archive is None:
            return api_error('No archive in `document`.', 'no_archive', status.HTTP_400_BAD_REQUEST)
        expected = request.data.get('expected_latest_id')
        if not expected:
            return api_error('expected_latest_id is required.', 'no_expected_id',
                             status.HTTP_400_BAD_REQUEST)

        # After the body is read, which can take minutes, so this is close to the write.
        head = project_replace.current_head(project_id)
        if head is None:
            return api_error('Project not found.', 'not_found', status.HTTP_404_NOT_FOUND)
        try:
            refusal = project_replace.refusal_for(head, expected)
            if refusal:
                raise refusal
            if dry_run == 'true':
                job_id = project_replace.start_dry_run(
                    archive, request.FILES.get('metadataFile'), head)
            else:
                job_id = project_replace.start_replacement(request._request, user, head)
        except project_replace.Refusal as refused:
            return Response({'error': str(refused), 'code': refused.code, **refused.extra},
                            status=status.HTTP_409_CONFLICT)
        return Response({'job_id': job_id, 'dry_run': dry_run == 'true', 'replaces': str(head['_id'])},
                        status=status.HTTP_202_ACCEPTED)


class ProjectReplaceStatusView(APIView):
    """
    What a job from ProjectReplaceView has got to. Admins only, by API token.

    A POST though it only reads: the WAF lets non-browser POSTs through under upload_api/ and
    sends GETs there to Bot Control. Not refused during shutdown mode, because a deploy waits
    for these jobs and a client has to be able to see them end.
    """
    authentication_classes = []
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_read'

    def post(self, request, job_id):
        from . import project_replace

        _user, error = _admin_from_token(request)
        if error:
            return error
        result = project_replace.job_status(job_id)
        if result is None:
            return api_error('No such job. A dry run\'s result is kept for about an hour.',
                             'not_found', status.HTTP_404_NOT_FOUND)
        return Response(result)


class KeepCurrentListView(APIView):
    """
    The current version of every public or hidden-public project whose owners ticked "Keep
    this project's classifications up to date". Admins only, by API token; the
    reclassifier's `plan` reads it.

    The form refuses the box on a private project. A project made private some other way
    keeps its stored flag but drops off this list until it isn't private.

    A POST though it only reads, for the same WAF reason as ProjectReplaceStatusView.
    """
    authentication_classes = []
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_read'

    def post(self, request):
        _user, error = _admin_from_token(request)
        if error:
            return error
        heads = collection_handle.find(status_query(LIVE, keep_current=True,
                                                    private={'$in': PUBLIC_QUERY_VALUES
                                                             + VISIBILITY_QUERY_VALUES['hidden_public']}),
                                       {'project_name': 1, 'private': 1, 'sample_count': 1})
        return Response({'projects': sorted(
            ({'id': str(head['_id']),
              'project_name': head.get('project_name', ''),
              'visibility': normalize_visibility_field(head.get('private', 'private')),
              'sample_count': head.get('sample_count', 0)}
             for head in heads),
            key=lambda row: (row['project_name'], row['id']))})


class ProjectReplacePrepareView(APIView):
    """
    Store what a finished replacement's page needs, in the background. Admins only, by API token.

    A version doesn't have these until its page is first opened. A script can't open it: the
    WAF sends non-browser page requests to Bot Control, and a private page needs a login.
    Status reports `page_ready` and `page_fields`. Safe to repeat.
    """
    authentication_classes = []
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_replace'

    def post(self, request, version_id):
        from . import project_replace

        _user, error = _admin_from_token(request)
        if error:
            return error
        try:
            ready = project_replace.prepare_page(version_id)
        except project_replace.Refusal as refused:
            return Response({'error': str(refused), 'code': refused.code, **refused.extra},
                            status=status.HTTP_409_CONFLICT)
        if ready is None:
            return api_error('No such version.', 'not_found', status.HTTP_404_NOT_FOUND)
        return Response({'page_ready': ready}, status=status.HTTP_202_ACCEPTED)


# A tuple, so every history entry lists its keys in this order. Built from a
# set, the order followed the process's hash seed, so the same project's
# response differed between gunicorn workers (#823).
_SAFE_PREV_VERSION_KEYS = (
    'date', 'linkid', 'AA_version', 'AC_version', 'ASP_version',
    'aggregator_version', 'Reconstruction_tools', 'CoRAL_version',
)
_SAMPLE_SKIP_FIELDS = frozenset({'Features', 'Sample_metadata_JSON', 'Sample_files_JSON'})

# Projection for the endpoints that return project metadata or a download
# redirect.  All four excluded fields grow with the project's sample count and
# none is read by _project_to_dict(), _user_can_access_project(), or the
# download views; on a 2471-sample project they were 8.5 MB of the read.
# Keep in sync with _project_to_dict() if it ever needs a new field.
_PROJECT_METADATA_PROJECTION = {
    **project_samples.WITHOUT_ROWS, 'sample_data': 0, 'ecDNA_context': 0, 'aggregate_df': 0,
}


# What a history row exposes to an API client, and the fields needed to build
# one from a chain member.
_PREV_VERSION_PROJECTION = {field: 1 for field in
                            ['date', 'linkid', 'version_chain_id',
                             'version_ordinal', 'is_latest']
                            + sorted(_SAFE_PREV_VERSION_KEYS)}


def _previous_versions_payload(project, members):
    """The `previous_versions` field of the API response.

    From the chain when the pointers reach it, from the stored array otherwise.
    The array is read through iter_previous_versions() rather than directly: a
    raw `pv.items()` over it raises AttributeError on an entry in the pre-April
    2024 encoding, which is a JSON *string*, not a dict. No such entry is on
    production or dev today -- I19 is green on both, 2026-08-27 -- so this is a
    latent 500 rather than a live one, and it costs nothing to close.
    """
    if members:
        return [_history_row(member) for member in lineage.ancestors(members, project)]
    return [{key: entry[key] for key in _SAFE_PREV_VERSION_KEYS if key in entry}
            for entry, _encoding in iter_previous_versions(project)]


def _history_row(member):
    row = {key: member.get(key, '') for key in _SAFE_PREV_VERSION_KEYS}
    row['date'] = str(member.get('date', ''))
    row['linkid'] = str(member.get('linkid') or member.get('_id', ''))
    return row




def _version_fields(project, members):
    """Which version of its project this document is, and how many there are.

    The API always resolves a project name to its current version, so without
    this a client has no way to say *which* version it read -- and results
    published from a superseded version are still cited by that version's id.
    `previous_versions` already lists the history, but it makes the caller count
    entries to work out where it is standing.

    Two sources, in the order lineage.py established: the pointers when the
    document carries them, and the cumulative `previous_versions` array
    otherwise.  A document written before the pointer backfill has no
    `version_ordinal`, but its array holds every earlier version, so its
    position is `len(previous_versions) + 1` either way.
    """
    ordinal = project.get('version_ordinal')
    if not isinstance(ordinal, int) or isinstance(ordinal, bool):
        ordinal = len(project.get('previous_versions') or []) + 1

    if members:
        count = len(members)
    else:
        count = max(ordinal, len(project.get('previous_versions') or []) + 1)

    is_latest = project.get('is_latest')
    if not isinstance(is_latest, bool):
        # No pointer to trust: a document is the head when nothing follows it.
        is_latest = ordinal >= count
    return ordinal, count, is_latest


def _project_to_dict(project, members=None, coverage=None):
    """Serialize a MongoDB project document to a JSON-safe dict, omitting internal fields.

    *members* is this project's chain, oldest first, when the caller has already
    read it. The list endpoint reads every chain on the page in one query and
    passes them in; asking per row would be a query per project.

    *coverage* is ``metadata_coverage_by_project()``, read once per response for
    the same reason.
    """
    linkid = str(project.get('linkid') or project.get('_id', ''))
    version, version_count, is_latest = _version_fields(project, members)
    return {
        'id':                 linkid,
        'project_name':       project.get('project_name', ''),
        'description':        project.get('description', ''),
        'sample_count':       project.get('sample_count', 0),
        'visibility':         normalize_visibility_field(project.get('private', 'private')),
        'date':               str(project.get('date', '')),
        'publication_link':   project.get('publication_link', ''),
        'creator':            project.get('creator', ''),
        'reference_genome':   project.get('Genome_build', project.get('reference_genome', '')),
        'AA_version':         project.get('AA_version', ''),
        'AC_version':         project.get('AC_version', ''),
        'ASP_version':        project.get('ASP_version', ''),
        'aggregator_version': project.get('aggregator_version', ''),
        'reconstruction_tools': project.get('Reconstruction_tools', ''),
        'CoRAL_version':      project.get('CoRAL_version', ''),
        # Sorted on the way out as well as on the way in: documents uploaded
        # before #677 hold these lists in whatever order a set gave them.
        'oncogenes':          sorted(project.get('Oncogenes') or [], key=str),
        'classifications':    _canonical_classifications(project),
        'version':            version,
        'version_count':      version_count,
        'is_latest_version':  is_latest,
        'metadata_coverage':  (coverage or {}).get(linkid),
        'previous_versions': _previous_versions_payload(project, members),
    }


def _json_safe(value):
    """Recursively coerce BSON/Mongo values into JSON-serializable Python types.

    DRF's JSON renderer cannot encode bson ObjectId, and float NaN/Inf render as
    invalid JSON tokens that break strict parsers (pandas.read_json, JS JSON.parse).
    """
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _sample_to_dict(sample, run_name):
    """Serialize a sample dict, omitting GridFS-ID fields that are useless externally.

    Fields whose value is a raw ObjectId are GridFS references (file blobs) that
    mean nothing outside the server, so they are dropped. Remaining values are
    coerced to JSON-safe types.
    """
    d = {'run': run_name}
    for k, v in sample.items():
        if k in _SAMPLE_SKIP_FIELDS or isinstance(v, ObjectId):
            continue
        d[k] = _json_safe(v)
    return d


class SampleSuggestView(APIView):
    """Autocomplete for the Samples search field in a browser session."""
    authentication_classes = [SessionAuthentication]
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'sample_suggest'
    renderer_classes = [JSONRenderer]
    schema = None  # Browser-session endpoint outside the v1 API.

    def get(self, request):
        results, more = suggest_samples(
            request.query_params.get('q', ''), feature_index.collection_handle_primary,
            feature_index.sample_index_handle, feature_index.manifest_handle,
            feature_index.index_access_filter(request.user, visibility_field='private'),
            feature_index.SCHEMA_VERSION)
        return Response({'suggestions': results, 'more': more},
                        headers={'Cache-Control': 'private, no-store'})


class CohortSuggestView(APIView):
    """The home box's Cohort scope: ``GET ?q=`` -> the best matching projects, and how many more matched.

    Projects only the visitor may see, matched on what each says of itself
    (caper/cohorts.py). Each request reads the projects afresh, so it is
    throttled like the sample suggestions.
    """
    authentication_classes = [SessionAuthentication]
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'cohort_suggest'
    renderer_classes = [JSONRenderer]
    schema = None  # Browser-session endpoint outside the v1 API.

    def get(self, request):
        from . import cohorts
        query = request.query_params.get('q', '')[:128]
        entries, more = cohorts.suggestions(query, request.user)
        return Response({'query': query, 'suggestions': entries, 'more': more},
                        headers={'Cache-Control': 'private, no-store'})


# ── GET /api/v1/projects/ ────────────────────────────────────────────────────

class ProjectListView(APIView):
    """
    List all projects visible to the caller.

    Unauthenticated callers see public projects only.
    Authenticated callers (API token) also see private/hidden projects where
    they are listed in project_members.

    Optional query parameter:
        ?name=<substring>   case-insensitive filter on project_name

    curl example:
        curl https://ampliconrepository.org/api/v1/projects/ \\
             -H "Authorization: Token <your-token>"
    """
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_read'

    @extend_schema(
        operation_id='listProjects',
        summary='List projects',
        description='Every project the caller may read. Anonymous callers get '
                    'public projects; a token adds the private projects the '
                    'caller is a member of, sorted by project name, then id. Not '
                    'paginated: the response is the whole visible set. Sample-level '
                    'data is not included -- '
                    'follow `id` to `/api/v1/projects/{id}/samples/`.',
        parameters=[
            OpenApiParameter('name', str, OpenApiParameter.QUERY, required=False,
                             description='Case-insensitive substring filter on '
                                         'project_name.'),
        ],
        responses={200: api_schema.ProjectSerializer(many=True),
                   401: api_schema.AUTH_REQUIRED,
                   429: api_schema.RATE_LIMITED},
        tags=['projects'],
    )
    def get(self, request):
        user, err = _authenticate_api_request(request)
        if err:
            return err

        name_filter = request.query_params.get('name', '').strip()
        name_q = {'$regex': name_filter, '$options': 'i'} if name_filter else None

        public_q = status_query(LIVE, private={'$in': PUBLIC_QUERY_VALUES})
        if name_q:
            public_q['project_name'] = name_q
        # Same projection as the detail/download views: _project_to_dict() reads
        # only top-level metadata, but this query spans EVERY public project, so
        # without it one listing pulls every feature row on the site.  This is
        # the API's entry point -- the first call any client, crawler or agent
        # makes -- which makes it the worst place to leave the amplification in.
        projects = list(collection_handle.find(public_q, _PROJECT_METADATA_PROJECTION))

        if user is not None:
            private_q = status_query(
                LIVE,
                private={'$in': RESTRICTED_QUERY_VALUES},
                **{'$or': [{'project_members': user.username},
                           {'project_members': user.email}]})
            if name_q:
                private_q['project_name'] = name_q
            seen = {str(p['_id']) for p in projects}
            for p in collection_handle.find(private_q, _PROJECT_METADATA_PROJECTION):
                if str(p['_id']) not in seen:
                    projects.append(p)

        for p in projects:
            if 'linkid' not in p:
                p['linkid'] = str(p['_id'])
        # Sorted here, after the private projects are merged in: find() returns
        # whatever order the server gives, which changed between calls (#823).
        projects.sort(key=lambda p: (str(p.get('project_name') or '').casefold(), str(p['_id'])))

        # One query for every chain on the page, not one per project.
        chains = lineage.chains_for(collection_handle, projects,
                                    _PREV_VERSION_PROJECTION)
        coverage = feature_index.metadata_coverage_by_project()
        return Response([
            _project_to_dict(p, chains.get(p.get('version_chain_id')), coverage)
            for p in projects])


# ── GET /api/v1/projects/<project_id>/ ──────────────────────────────────────

class ProjectDetailView(APIView):
    """
    Return metadata for a single project.

    curl example:
        curl https://ampliconrepository.org/api/v1/projects/<id>/ \\
             -H "Authorization: Token <your-token>"
    """
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_read'

    @extend_schema(
        operation_id='getProject',
        summary='Get one project',
        description='Metadata for a single project, including its version '
                    'history. Does not include samples.',
        parameters=[OpenApiParameter('project_id', str, OpenApiParameter.PATH,
                             description='Project id, as returned in `id` by the '
                                         'list endpoint. Ids of superseded '
                                         'versions also resolve.')],
        responses={200: api_schema.ProjectSerializer,
                   401: api_schema.AUTH_REQUIRED,
                   403: api_schema.FORBIDDEN,
                   404: api_schema.NOT_FOUND,
                   429: api_schema.RATE_LIMITED},
        tags=['projects'],
    )
    def get(self, request, project_id):
        user, err = _authenticate_api_request(request)
        if err:
            return err

        # sans_runs: the response is project metadata only.  Fetching the runs
        # dict here read megabytes to return a few KB (~570x on a 329-sample
        # project) — the read amplification that took production down.
        project = get_one_project_sans_runs(project_id, _PROJECT_METADATA_PROJECTION)
        if not project:
            return _project_not_found(request, project_id)
        if not _user_can_access_project(project, user):
            return _access_error(user)

        if 'linkid' not in project:
            project['linkid'] = str(project['_id'])
        members = lineage.chain_members(collection_handle, project,
                                        _PREV_VERSION_PROJECTION)
        return Response(_project_to_dict(
            project, members, feature_index.metadata_coverage_by_project()))


# ── GET /api/v1/projects/<project_id>/samples/ ───────────────────────────────

class ProjectSamplesView(APIView):
    """
    Return the list of samples (with metadata) for a project.

    curl example:
        curl https://ampliconrepository.org/api/v1/projects/<id>/samples/ \\
             -H "Authorization: Token <your-token>"
    """
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_read'

    @extend_schema(
        operation_id='listProjectSamples',
        summary='List a project\'s samples',
        description='Every sample in the project, with its per-sample metadata '
                    'and amplicon calls. This is the endpoint to read when '
                    'answering a question about genes or classifications. The '
                    'response can be large -- it scales with `sample_count` '
                    'from the project endpoint.',
        parameters=[OpenApiParameter('project_id', str, OpenApiParameter.PATH,
                             description='Project id, as returned in `id` by the '
                                         'list endpoint. Ids of superseded '
                                         'versions also resolve.')],
        responses={200: api_schema.SampleSerializer(many=True),
                   401: api_schema.AUTH_REQUIRED,
                   403: api_schema.FORBIDDEN,
                   404: api_schema.NOT_FOUND,
                   429: api_schema.RATE_LIMITED},
        tags=['projects'],
    )
    def get(self, request, project_id):
        user, err = _authenticate_api_request(request)
        if err:
            return err

        # This endpoint legitimately returns every run, so the runs payload IS
        # the response.  But authorize before reading it: resolving the project
        # and the access check need metadata only, and doing the full read first
        # let an anonymous caller trigger a multi-megabyte read and get a 401.
        project = get_one_project_sans_runs(project_id, _PROJECT_METADATA_PROJECTION)
        if not project:
            return _project_not_found(request, project_id)
        if not _user_can_access_project(project, user):
            return _access_error(user)

        # Authorized: now fetch the runs, by the id the lookup above resolved to.
        doc = collection_handle.find_one({'_id': project['_id']}, project_samples.WITH_ROWS)
        if doc is None:
            # Gone since the lookup above: not a project with no samples.
            return _project_not_found(request, project_id)

        samples = []
        for run_name, run_samples in project_samples.rows(doc).items():
            for sample in run_samples:
                samples.append(_sample_to_dict(sample, run_name))

        return Response(samples)


# ── GET /api/v1/projects/<project_id>/samples/<sample_name>/ ────────────────

class ProjectSampleDetailView(APIView):
    """
    One sample's rows, by name.

    curl example:
        curl https://ampliconrepository.org/api/v1/projects/<id>/samples/<name>/
    """
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_read'

    @extend_schema(
        operation_id='getProjectSample',
        summary='Get one sample',
        description='The amplicon rows for a single sample. This is what a '
                    'search result\'s `sample_url` points at: the list '
                    'endpoint is the whole project, which for a large one is '
                    'thousands of rows to read back the handful a search '
                    'matched. Matching on the name is case-insensitive, as it '
                    'is everywhere else in the API.',
        parameters=[
            OpenApiParameter('project_id', str, OpenApiParameter.PATH,
                description='Project id. Ids of superseded versions also resolve.'),
            OpenApiParameter('sample_name', str, OpenApiParameter.PATH,
                description='Sample name, as reported in `sample_name`. '
                            'Case-insensitive; percent-encode it.'),
        ],
        responses={200: api_schema.SampleSerializer(many=True),
                   401: api_schema.AUTH_REQUIRED,
                   403: api_schema.FORBIDDEN,
                   404: api_schema.NOT_FOUND,
                   429: api_schema.RATE_LIMITED},
        tags=['projects'],
    )
    def get(self, request, project_id, sample_name):
        user, err = _authenticate_api_request(request)
        if err:
            return err

        # Authorize on metadata before reading runs, for the same reason the
        # list endpoint does: otherwise an anonymous caller triggers a
        # multi-megabyte read and then gets a 401 for it.
        project = get_one_project_sans_runs(project_id, _PROJECT_METADATA_PROJECTION)
        if not project:
            return _project_not_found(request, project_id)
        if not _user_can_access_project(project, user):
            return _access_error(user)

        doc = collection_handle.find_one({'_id': project['_id']}, project_samples.WITH_ROWS)
        if doc is None:
            # Gone since the lookup above: not a project with no samples.
            return _project_not_found(request, project_id)
        wanted = str(sample_name).strip().lower()
        samples = []
        keys = []

        def is_wanted(sample, run_name):
            # The index's spelling of the name, not a second reading of the
            # document: the URL that got here was built from the index.
            return feature_index.sample_name_of(sample, run_name).strip().lower() == wanted

        chosen = project_samples.rows_chosen(
            doc, feature_index.SAMPLE_NAME_KEYS,
            lambda run_name, rows: any(is_wanted(sample, run_name) for sample in rows))
        for run_name, run_samples in chosen.items():
            for sample in run_samples:
                if is_wanted(sample, run_name):
                    name = feature_index.sample_name_of(sample, run_name)
                    samples.append(_sample_to_dict(sample, run_name))
                    keys.append(f"{project['_id']}:{name}")

        # The sample's harmonized values with their provenance, on each of its
        # rows. Read from the sample index, which holds them for the current
        # version of a project only: an older version's id gets None. Access
        # was checked above.
        records = api_features.harmonized_records(set(keys))
        for row, key in zip(samples, keys):
            row['harmonized'] = records.get(key)

        if not samples:
            # A 404 rather than an empty list: an empty list is what a sample
            # with no rows would look like, and the two want different
            # responses from the caller.
            return api_error('Sample not found in this project', 'not_found',
                             status.HTTP_404_NOT_FOUND)
        return Response(samples)


# ── GET /api/v1/projects/<project_id>/download/ ──────────────────────────────

class ProjectDownloadView(APIView):
    """
    Download the project tar.gz archive.

    S3-backed deployments: returns HTTP 302 to a time-limited presigned URL.
    Local-storage deployments: streams the file from GridFS.

    curl example (follow redirect with -L):
        curl -L -o project.tar.gz https://ampliconrepository.org/api/v1/projects/<id>/download/ \\
             -H "Authorization: Token <your-token>"
    """
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_download'

    @extend_schema(
        operation_id='downloadProject',
        summary='Download a project archive',
        description='Returns the project\'s `.tar.gz` result archive. Normally '
                    'a 302 to a short-lived pre-signed storage URL, so a client '
                    'must follow redirects. The archive can be large; prefer '
                    '`/samples/` when metadata is enough. The URL ends in a '
                    'slash, so name the output file explicitly '
                    '(`curl -L -o project.tar.gz ...`).\n\n'
                    'The archive is the complete AmpliconSuite output the '
                    'submitter uploaded, which is far richer than what the API '
                    'reports: per sample, AmpliconArchitect\'s graph and cycles '
                    'files and AmpliconClassifier\'s full output, whose files '
                    'are documented in the AmpliconClassifier README '
                    '(https://github.com/AmpliconSuite/AmpliconClassifier#3-outputs). '
                    'Its layout is documented at '
                    'https://docs.ampliconrepository.org/en/latest/project-structure/. '
                    'Two things only the archive answers: per-gene copy number '
                    'and truncation (`*_gene_list.tsv`, columns `gene_cn` and '
                    '`truncated`; a row\'s `feature_id` is its `sample_name`, '
                    '`amplicon_number` and `feature` columns joined with '
                    'underscores), and the amplicon\'s reconstructed structure '
                    '(the `*_cycles.txt` and `*_graph.txt` files). Glob for '
                    'them under `results/`: archives built by the current '
                    'aggregator put one gene list at '
                    '`results/consolidated_classification/` and the cycles '
                    'under `results/samples/<sample>/`, but projects submitted '
                    'before the layout was standardised keep them wherever '
                    'the submitter\'s run wrote them.',
        parameters=[OpenApiParameter('project_id', str, OpenApiParameter.PATH,
                             description='Project id, as returned in `id` by the '
                                         'list endpoint.')],
        responses={
            200: OpenApiResponse(description='The archive, streamed as application/gzip.'),
            302: OpenApiResponse(description='Redirect to a pre-signed storage URL, valid ~10 minutes.'),
            401: api_schema.AUTH_REQUIRED,
            403: api_schema.FORBIDDEN,
            404: api_schema.NO_ARCHIVE,
            429: api_schema.RATE_LIMITED,
            503: api_schema.DOWNLOAD_UNAVAILABLE,
        },
        tags=['downloads'],
    )

    def get(self, request, project_id):
        from django.conf import settings as django_settings

        user, err = _authenticate_api_request(request)
        if err:
            return err

        # sans_runs: this resolves a single tarfile id and redirects/streams.
        # It is also the endpoint crawlers hammer hardest, so the whole-document
        # read here was the most expensive amplification of the set.
        project = get_one_project_sans_runs(project_id, _PROJECT_METADATA_PROJECTION)
        if not project:
            return _project_not_found(request, project_id)
        if not _user_can_access_project(project, user):
            return _access_error(user)

        tar_id = project.get('tarfile')
        if not tar_id:
            return api_error('Project has no downloadable archive yet',
                             'no_archive', status.HTTP_404_NOT_FOUND)

        linkid = str(project.get('linkid') or project.get('_id', ''))
        filename = f"{project.get('project_name', linkid)}.tar.gz"

        # S3 path — redirect to a presigned URL
        if getattr(django_settings, 'USE_S3_DOWNLOADS', False):
            try:
                import boto3
                bucket_path = getattr(django_settings, 'S3_DOWNLOADS_BUCKET_PATH', '')
                s3_key = f'{bucket_path}{linkid}/{linkid}.tar.gz'
                session = boto3.Session(
                    profile_name=getattr(django_settings, 'AWS_PROFILE_NAME', None) or 'default')
                s3client = session.client('s3')
                presigned_url = s3client.generate_presigned_url(
                    'get_object',
                    Params={'Bucket': django_settings.S3_DOWNLOADS_BUCKET, 'Key': s3_key},
                    ExpiresIn=600,
                )
                return HttpResponseRedirect(presigned_url)
            except Exception as exc:
                logging.error(f"[API] S3 presigned URL failed for {linkid}: {exc}")
                return api_error('Download temporarily unavailable',
                                 'service_unavailable',
                                 status.HTTP_503_SERVICE_UNAVAILABLE)

        # Non-S3 path — stream from GridFS
        try:
            gridfs_file = fs_handle.get(ObjectId(str(tar_id)))

            def _stream():
                while True:
                    chunk = gridfs_file.read(32768)
                    if not chunk:
                        break
                    yield chunk

            response = StreamingHttpResponse(_stream(), content_type='application/gzip')
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            return response
        except Exception as exc:
            logging.error(f"[API] GridFS stream failed for {linkid}: {exc}")
            return api_error('Download temporarily unavailable',
                             'service_unavailable',
                             status.HTTP_503_SERVICE_UNAVAILABLE)


# ── POST /api/v1/projects/download/ (batch) ──────────────────────────────────

class ProjectBatchDownloadView(APIView):
    """
    Resolve a list of project IDs to individual download URLs in one call.

    Request body: {"ids": ["<id1>", "<id2>", ...]}

    Response:
      {
        "downloads": [
          {"id": "...", "project_name": "...", "download_url": "https://..."},
          ...
        ],
        "skipped": ["<id_not_found_or_inaccessible>", ...]
      }

    The caller then fetches each download_url individually (curl -L -o <id>.tar.gz ...).
    IDs that do not exist, have no archive, or are inaccessible to the caller
    are silently placed in "skipped".

    curl example:
        curl -X POST https://ampliconrepository.org/api/v1/projects/download/ \\
             -H "Authorization: Token <your-token>" \\
             -H "Content-Type: application/json" \\
             -d '{"ids": ["abc123", "def456"]}'
    """
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_batch'

    @extend_schema(
        operation_id='resolveDownloadUrls',
        summary='Resolve many project ids to download URLs',
        description='Takes a list of project ids and returns the download URL '
                    'for each one the caller may download. Resolves URLs only; '
                    'it transfers no data and changes nothing. The only POST in '
                    'the public API.',
        request=api_schema.BatchDownloadRequestSerializer,
        responses={200: api_schema.BatchDownloadResponseSerializer,
                   400: api_schema.BAD_REQUEST,
                   401: api_schema.AUTH_REQUIRED,
                   429: api_schema.RATE_LIMITED},
        tags=['downloads'],
    )
    def post(self, request):
        user, err = _authenticate_api_request(request)
        if err:
            return err

        # A body without `ids` used to fall through to `{"downloads": [],
        # "skipped": []}` with a 200 -- so a caller that misspelled the key, or
        # sent the wrong shape entirely, got something indistinguishable from
        # "none of your projects are downloadable".  Silence that reads as
        # success is the worst answer to give an unattended client, which has no
        # way to tell it guessed wrong.  Say so instead.
        if not isinstance(request.data, dict) or 'ids' not in request.data:
            return api_error("Request body must be a JSON object with an 'ids' key",
                             'ids_required', status.HTTP_400_BAD_REQUEST)
        ids = request.data['ids']
        if not isinstance(ids, list):
            return api_error("'ids' must be a JSON array", 'ids_not_a_list',
                             status.HTTP_400_BAD_REQUEST)

        # build_absolute_uri raises DisallowedHost in test environments;
        # construct the base URL directly from META to avoid that.
        # Behind the TLS-terminating load balancer the WSGI scheme is 'http';
        # trust X-Forwarded-Proto (set by the ELB) so download_url is https.
        base = absolute_base(request)
        downloads, skipped = [], []

        for pid in ids:
            # sans_runs: only tarfile/linkid/name are used below, and this loop
            # multiplies any per-project read cost by the number of ids posted.
            project = get_one_project_sans_runs(str(pid), _PROJECT_METADATA_PROJECTION)
            if not project or not _user_can_access_project(project, user) \
                    or not project.get('tarfile'):
                skipped.append(pid)
                continue
            linkid = str(project.get('linkid') or project.get('_id', ''))
            downloads.append({
                'id':           linkid,
                'project_name': project.get('project_name', ''),
                'download_url': f'{base}/api/v1/projects/{linkid}/download/',
            })

        return Response({'downloads': downloads, 'skipped': skipped})


# ── /api/v1/token/ — token management (browser session) ─────────────────────

class ApiTokenView(APIView):
    """
    Manage the caller's personal API token.

    Must be called from a logged-in browser session (Django session cookie +
    CSRF token).  Not reachable via the API token itself, by design: a stolen
    token should not be usable to mint its own replacement.

    GET    — {"has_token": true,  "token_suffix": "...last8chars"}
             {"has_token": false, "token_suffix": null}
    POST   — generate / regenerate token → {"token": "<full-token>"}
             The full token is returned only on creation; store it securely.
    DELETE — revoke token → {"detail": "API token revoked"}
    """
    # Plain SessionAuthentication, which enforces CSRF on unsafe methods.  This
    # previously used a subclass with enforce_csrf() stubbed out, on the reasoning
    # that a cross-origin POST cannot read the response body and so gains the
    # attacker nothing.  That misses the damage such a POST does even unread:
    # POST rotates the token, so a forged request silently invalidates whatever
    # token the victim's scripts and pipelines are using, and DELETE revokes it
    # outright.  Both are state-changing operations on an authenticated session,
    # which is exactly the case CSRF protection exists for.  GET is unaffected --
    # Django's CSRF check exempts safe methods -- so the settings page's initial
    # status fetch still works with no token.
    authentication_classes = [SessionAuthentication]
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]

    # Documented, but flagged: a programmatic client cannot use this endpoint.
    # It authenticates by browser session and enforces CSRF on POST/DELETE, so a
    # caller holding only an API token gets 401 here no matter what it sends.
    # Leaving it out of the document entirely would be worse -- a client would
    # discover the 401 by trying.
    _TOKEN_NOTE = ('Browser-session endpoint: requires a logged-in session '
                   'cookie and CSRF token. It cannot be called with an API '
                   'token, by design -- a stolen token must not be able to '
                   'mint its replacement. Obtain a token from the Settings '
                   'page in a browser.')
    throttle_scope = 'api_token'

    def _session_user(self, request):
        user = request.user
        return user if (user and user.is_authenticated) else None

    @extend_schema(
        operation_id='getTokenStatus', summary='Token status',
        description=_TOKEN_NOTE, request=None,
        responses={200: api_schema.TokenStatusSerializer,
                   401: api_schema.LOGIN_REQUIRED},
        tags=['token'],
    )
    def get(self, request):
        user = self._session_user(request)
        if not user:
            return api_error('Login required', 'login_required',
                             status.HTTP_401_UNAUTHORIZED)
        from rest_framework.authtoken.models import Token
        try:
            token = Token.objects.get(user=user)
            return Response({'has_token': True, 'token_suffix': token.key[-8:]})
        except Token.DoesNotExist:
            return Response({'has_token': False, 'token_suffix': None})

    @extend_schema(
        operation_id='createToken', summary='Create or regenerate a token',
        description=_TOKEN_NOTE + ' The full token is returned only here; '
                    'regenerating invalidates the previous one.',
        request=None,
        responses={201: api_schema.TokenSerializer,
                   401: api_schema.LOGIN_REQUIRED},
        tags=['token'],
    )
    def post(self, request):
        user = self._session_user(request)
        if not user:
            return api_error('Login required', 'login_required',
                             status.HTTP_401_UNAUTHORIZED)
        from rest_framework.authtoken.models import Token
        Token.objects.filter(user=user).delete()
        token = Token.objects.create(user=user)
        return Response({'token': token.key}, status=status.HTTP_201_CREATED)

    @extend_schema(
        operation_id='revokeToken', summary='Revoke the token',
        description=_TOKEN_NOTE, request=None,
        responses={200: api_schema.TokenRevokedSerializer,
                   401: api_schema.LOGIN_REQUIRED,
                   404: api_schema.NO_TOKEN},
        tags=['token'],
    )
    def delete(self, request):
        user = self._session_user(request)
        if not user:
            return api_error('Login required', 'login_required',
                             status.HTTP_401_UNAUTHORIZED)
        from rest_framework.authtoken.models import Token
        deleted, _ = Token.objects.filter(user=user).delete()
        if deleted:
            return Response({'detail': 'API token revoked'})
        return api_error('No active token to revoke', 'no_token',
                         status.HTTP_404_NOT_FOUND)


class BackgroundTaskStatusView(APIView):
    """
    Public read-only API endpoint that reports whether any project
    create/edit background tasks are currently running in the thread pool.

    GET /api/background-task-status/

    Returns JSON:
    {
        "is_busy": true,
        "active_count": 2,
        "max_workers": 4,
        "tasks": [
            {"id": "...", "label": "Project Edit: <id>", "state": "running", "started_at": "..."},
            ...
        ]
    }

    Example curl usage:
        curl https://example.com/api/background-task-status/
    """

    permission_classes = []  # publicly accessible – read-only and contains no sensitive data

    def get(self, request):
        task_status = get_background_task_status()
        return Response(task_status, status=status.HTTP_200_OK)



# ── GET /api/v1/openapi.json ────────────────────────────────────────────────

class ApiSchemaView(SpectacularAPIView):
    """
    The OpenAPI 3 description of `/api/v1/`.

    Public and unauthenticated: a client has to be able to read the description
    before it has any credentials, and the document contains no data -- only the
    shape of the endpoints, which the published documentation states anyway.

    Throttled on the `api_read` scope like the other read endpoints.  It is a
    generated document rather than a checked-in file so that it cannot quietly
    fall out of step with the views; the price is that generation happens per
    request, which is why it shares the read throttle.
    """

    permission_classes = []
    authentication_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_read'
    # SpectacularAPIView negotiates YAML by default, so the URL would end in
    # .json and return YAML unless the caller knew to ask.  A client that
    # fetches a path called openapi.json and cannot json.loads() the body has
    # been misled by the URL; pin the renderer to match it.
    renderer_classes = [OpenApiJsonRenderer]


class ApiIndexView(APIView):
    """
    ``GET /api/v1/`` -- where a client that knows only the prefix starts.

    Measured on prod 2026-09-16: an agent evaluating the API opened with
    ``GET /api/v1/`` and got the JSON 404, then guessed ``openapi.json`` five
    seconds later.  The guess happened to be right; the root should not make a
    client guess.  This answers with the spec, the prose companion, and the
    endpoint paths -- read from the URLconf rather than written out again, so
    that a route added there appears here without anyone remembering to.

    curl example:
        curl https://ampliconrepository.org/api/v1/
    """
    permission_classes = []
    authentication_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_read'

    @extend_schema(
        operation_id='apiIndex',
        summary='API index',
        description=(
            'The starting point for a client that knows only the prefix: '
            'absolute URLs for the OpenAPI document, the agent-facing '
            '/llms.txt, and every endpoint under /api/v1/. Contains no data.'),
        responses={200: api_schema.ApiIndexSerializer,
                   429: api_schema.RATE_LIMITED},
        tags=['discovery'],
    )
    def get(self, request):
        return Response({
            'name': settings.SPECTACULAR_SETTINGS['TITLE'],
            'version': 'v1',
            'openapi': absolute_url(request, '/api/v1/openapi.json'),
            'llms_txt': absolute_url(request, '/llms.txt'),
            'documentation': 'https://docs.ampliconrepository.org/en/latest/api/',
            'start_here': absolute_url(request, '/api/v1/features/'),
            'endpoints': [absolute_url(request, path) for path in _api_v1_paths()],
        })


def _api_v1_paths():
    """Every routed path under /api/v1/ except this index, as OpenAPI templates.

    Same rewrite the spec's route-coverage test uses (``<str:project_id>``
    becomes ``{project_id}``), so the paths here are the keys of openapi.json.
    """
    from django.urls import get_resolver
    paths = []
    for pattern in get_resolver().url_patterns:
        route = str(getattr(pattern, 'pattern', ''))
        if route.startswith(API_V1_PREFIX.lstrip('/')):
            paths.append('/' + re.sub(r'<(?:[a-z_]+:)?([^>]+)>', r'{\1}', route))
    return [p for p in paths if p != API_V1_PREFIX]


# The filters /features/ and /features/samples/ have in common.  Written once
# and shared, the way SAMPLE_ACCEPTED_PARAMS is derived from ACCEPTED_PARAMS
# rather than written out again: the two lists had already diverged, with the
# samples endpoint re-declaring eleven of these with no description at all and
# omitting the `tissue` alias it accepts.  A published spec that under-describes
# half its own parameters is the failure a generated spec is supposed to make
# impossible.
#
# Paging is not in here.  Both endpoints take `limit`, but a row and a sample
# are not the same unit and the description has to say which one it is counting.
_SHARED_FEATURE_FILTERS = [
    OpenApiParameter('gene_any', str, OpenApiParameter.QUERY, required=False,
        description='Comma-delimited gene names: NCBI symbols, aliases, former '
                    'names or NCBI Gene IDs, each resolved to one gene; matches '
                    'rows carrying ANY of them. An ambiguous name or one '
                    'AmpliconSuite does not annotate is a 400.'),
    OpenApiParameter('gene_all', str, OpenApiParameter.QUERY, required=False,
        description='Comma-delimited gene names, resolved as for gene_any; '
                    'matches samples carrying ALL of them.'),
    OpenApiParameter('same_amp', bool, OpenApiParameter.QUERY, required=False,
        description='Narrow gene_all from same-sample to a single focal amplification.'),
    OpenApiParameter('include_unknown_amp_mode', bool, OpenApiParameter.QUERY, required=False,
        description='Also match a gene in a feature\'s unassigned region (AmpliconClassifier\'s '
                    'unknown amplification mode), which borders the ecDNA or BFB but could not be '
                    'confidently assigned to it. Off by default, so a gene match means on the '
                    'feature. Rows matched only that way have matched_in '
                    '"unknown-amp-mode"; the response\'s unknown_amp_mode says how '
                    'many there are, or would be.'),
    OpenApiParameter('classification', str, OpenApiParameter.QUERY, required=False,
        description='Amplicon class, repeatable or comma-delimited. An '
                    'unknown value is a 400, never an empty result.'),
    OpenApiParameter('oncogenes_only', bool, OpenApiParameter.QUERY, required=False,
        description='Only rows carrying at least one catalogued oncogene.'),
    OpenApiParameter('project_id', str, OpenApiParameter.QUERY, required=False,
        description='Restrict to projects by the id /api/v1/projects/ '
                    'reports. Repeat it (or join ids with commas) for several '
                    'projects, as OR. A malformed id is a 400.'),
    OpenApiParameter('project_name', str, OpenApiParameter.QUERY, required=False,
        description='Restrict to one project by name. Exact match with case '
                    'folded -- not a substring. /api/v1/projects/?name= is the '
                    'substring filter; these two are spelled alike and behave '
                    'differently.'),
    OpenApiParameter('sample_name', str, OpenApiParameter.QUERY, required=False,
        description='Exact sample name, matched case-insensitively. '
                    'There is no partial match here -- use '
                    'sample_name_contains for that.'),
    OpenApiParameter('sample_name_contains', str, OpenApiParameter.QUERY,
        required=False,
        description='Case-insensitive substring of the sample name, '
                    'for resolving a name spelled differently here '
                    '(U2OS against U2OS_BONE). Plain text, not a '
                    'pattern. A name that contains another name is a '
                    'different sample: read '
                    '/api/v1/features/samples/ to see which ones '
                    'matched before aggregating them.'),
    OpenApiParameter('sample_type', str, OpenApiParameter.QUERY, required=False,
        description='Sample type, as spelled by the facets endpoint. Free text '
                    'written by the submitter: matched exactly with case '
                    'folded, never split on commas (real values contain them). '
                    'Repeat the parameter for several values.'),
    OpenApiParameter('cancer_type', str, OpenApiParameter.QUERY, required=False,
        description='Cancer type, as spelled by the facets endpoint. Same '
                    'matching as sample_type: exact, case folded, repeatable, '
                    'never comma-split.'),
    OpenApiParameter('tissue_of_origin', str, OpenApiParameter.QUERY,
        required=False,
        description='Tissue of origin, as spelled by the facets endpoint.'),
    OpenApiParameter('tissue', str, OpenApiParameter.QUERY, required=False,
        deprecated=True,
        description='Former name for tissue_of_origin; still accepted.'),
    OpenApiParameter('reference_build', str, OpenApiParameter.QUERY, required=False,
        description='Any build the corpus carries, as listed by the facets '
                    'endpoint (hg38, hg19 and a few mm10 rows on 2026-09-14); '
                    'GRCh37 and GRCh38 fold to hg19 and hg38. Several are an OR: '
                    'repeat it (reference_build=hg19&reference_build=hg38) '
                    'or join with commas. An unknown build is a 400 naming '
                    'the valid ones.'),
] + [
    # Harmonized sample metadata: values resolved against OncoTree and closed
    # vocabularies from whatever the submitter's sheet said, for public and
    # hidden projects, and for private ones to their members. A row whose
    # harmonization failed matches none of these. Several values of one are an OR (repeat it, or join with
    # commas); a value outside the vocabulary is a 400 naming the valid ones.
    OpenApiParameter(name, typ, OpenApiParameter.QUERY, required=False, description=text)
    for name, typ, text in (
        ('oncotree', str,
         'Harmonized cancer type, as an OncoTree code (LUNG, LUAD, GB), matching '
         'that node and every node under it: LUNG returns LUAD, LUSC, SCLC and '
         'samples coded LUNG itself. Case-insensitive. The release is '
         'reported in each response\'s `vocabulary`; /features/facets/ lists '
         'the codes that occur. Independent of `cancer_type`, which matches '
         'the submitter\'s text.'),
        ('grouping', str,
         'A search grouping: a set of OncoTree subtrees and legacy labels '
         'searched as one. GBM is OncoTree\'s GB plus samples labelled '
         'glioblastoma before the 2021 WHO reclassification; PRECURSOR is '
         'the precancerous lesions.'),
        ('species', str,
         'NCBI Taxonomy id or scientific name: '
         + ', '.join(f'{taxon} ({name})' for taxon, name in harmonized_query.SPECIES.items())
         + '; human and mouse are accepted too.'),
        *((name, str, f"One of: {', '.join(harmonized_query.accepted(name))}." + {
            'specimen_kind': ' What was sequenced.',
            'specimen_site': (' Where in the body the specimen was taken from: a body site, '
                              'or an organ by OncoTree tissue code (case-insensitive). For a '
                              'metastasis, the site of the metastasis; the organ of the primary '
                              'tumour is the cancer type\'s. not_stated matches a sample with no '
                              'site recorded.'),
            'disease_state': (' Which tumour the sample was taken from. not_stated matches '
                              'a sample with none recorded.'),
            'sex': (' As the source records it: sex at birth for a patient, the '
                    'sex of the cell for a cell line. not_stated matches a sample '
                    'with no sex recorded; several values are an OR.'),
            'assay_read_type': ' From the reconstruction tool where the aggregator '
                               'recorded it (AmpliconArchitect short, CoRAL long).',
            'idh_status': (' IDH1/2 mutation status, as the metadata states it or as a glioma '
                           'cancer type names it (GB is IDH-wildtype, ASTR and ODG IDH-mutant).'),
            'h3_status': (' Histone H3 status of a diffuse glioma, as the metadata states it or '
                          'as the cancer type names it (DMG is K27-altered, DHG G34-mutant).'),
            'codel_1p19q': (' 1p/19q codeletion, as the metadata states it or as the cancer type '
                            'names it (ODG is codeleted).'),
        }.get(name, '')) for name in harmonized_query.ENUM_FILTERS),
        ('pediatric', bool,
         'true for patients under 18, false for 18 and over; '
         'from age in years or an age-group label. A sample with neither '
         'matches neither.'),
        ('has_os', bool,
         'Whether the sample has overall survival data (time and event).'),
        ('age_min', float,
         'Lowest age in years, inclusive, at diagnosis or sampling as the '
         'source states it. Matches samples with an '
         'age in years only; an age-group label is not an age.'),
        ('age_max', float, 'Highest age in years, inclusive.'),
        ('min_confidence', str,
         'low, medium, high or human: keep only samples none of whose '
         'harmonized values is below it (a value a person decided ranks '
         'above high). Samples with no harmonized value are not kept.'),
        ('confidence', str,
         'high, medium or low, several an OR: keep samples whose least '
         'certain harmonized value is at that level (a value a person '
         'decided counts as high). Samples with no harmonized value are not kept.'),
    )
]


# ── GET /api/v1/features/ ────────────────────────────────────────────────────

class FeatureSearchView(APIView):
    """
    Search amplicons across every project the caller may read.

    curl examples:
        curl "https://ampliconrepository.org/api/v1/features/?gene_any=MYC,EGFR"
        curl "https://ampliconrepository.org/api/v1/features/?gene_all=MYC,CDK4&same_amp=true"
        curl "https://ampliconrepository.org/api/v1/features/?classification=ecDNA&count_only=true"
    """
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_read'

    @extend_schema(
        operation_id='searchFeatures',
        summary='Search amplicons',
        description=(
            'Find focal amplifications by gene, classification, project or '
            'sample metadata, across every project the caller may read. This '
            'is the endpoint to use for "which samples have X"; reading '
            '/projects/{id}/samples/ for every project transfers the whole '
            'corpus to answer the same question.\n\n'
            'Gene operators are in the parameter name, not the value: '
            '`gene_any` is OR, `gene_all` is AND, and supplying both ANDs the '
            'two clauses. `gene_all` means "in the same sample"; add '
            '`same_amp=true` to require one focal amplification. Each gene '
            'term is resolved to an NCBI Gene ID -- a symbol, alias, former '
            'name or ID, matched whole and case-insensitively -- so a gene is '
            'found under every name AmpliconSuite gave it: C17orf37 in hg19 '
            'results and MIEN1 in hg38 ones are both Gene 84299. A name that '
            'is a gene\'s current symbol means that gene; a name with no '
            'single meaning is a 400 (`ambiguous_gene`) listing the '
            'candidates, and one AmpliconSuite does not annotate is a 400 '
            '(`gene_not_tracked`). There are no wildcards, because a partial '
            'symbol conflates real genes.\n\n'
            'Responses that name genes carry `gene_terms`, saying what each '
            'term was taken to mean, and each row carries `gene_ids`. Results '
            'also carry a `reference_builds` breakdown.'),
        parameters=_SHARED_FEATURE_FILTERS + [
            OpenApiParameter('fields', str, OpenApiParameter.QUERY, required=False,
                description='Comma-delimited subset of the row fields to return.'),
            OpenApiParameter('limit', int, OpenApiParameter.QUERY, required=False,
                description=f'Rows per page, 1-{api_features.MAX_LIMIT}, default {api_features.DEFAULT_LIMIT}.'),
            OpenApiParameter('page_size', int, OpenApiParameter.QUERY, required=False,
                description='Same as limit; accepted because it is the usual name. '
                            'Sending both with different values is a 400.'),
            OpenApiParameter('cursor', str, OpenApiParameter.QUERY, required=False,
                description='Opaque cursor from a previous response\'s next_cursor.'),
            OpenApiParameter('count_only', bool, OpenApiParameter.QUERY, required=False,
                description='Return only the counts and the build breakdown, '
                            'without the rows.'),
        ],
        responses={200: api_schema.FeatureSearchSerializer,
                   400: api_schema.BAD_REQUEST,
                   401: api_schema.AUTH_REQUIRED,
                   429: api_schema.RATE_LIMITED,
                   503: api_schema.INDEX_UNAVAILABLE},
        tags=['search'],
    )
    def get(self, request):
        user, err = _authenticate_api_request(request)
        if err:
            return err
        try:
            body = api_features.search_features(request.query_params, user, request)
        except api_features.FeatureQueryError as exc:
            return api_error(exc.message, exc.code, exc.status_code)
        _add_gene_terms(body, request.query_params)
        return Response(body)


def _add_gene_terms(body, params):
    """Say what each gene term was taken to mean: its Gene ID and symbol.

    Only when the request named genes.  Additive: existing keys are unchanged.
    """
    if params.get('gene_any') or params.get('gene_all'):
        body['gene_terms'] = api_features.gene_terms_report(params)


# ── GET /api/v1/features/samples/ ────────────────────────────────────────────

class FeatureSamplesView(APIView):
    """
    The same search, answered one row per sample instead of per amplicon.

    curl examples:
        curl "https://ampliconrepository.org/api/v1/features/samples/?sample_name_contains=U2OS"
        curl "https://ampliconrepository.org/api/v1/features/samples/?gene_any=MYC&classification=ecDNA"
    """
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_read'

    @extend_schema(
        operation_id='searchFeatureSamples',
        summary='Search, grouped by sample',
        description=(
            'Every filter `/api/v1/features/` takes, answered as one entry per '
            'sample rather than per amplicon. Two questions need this '
            'granularity.\n\n'
            '**"What fraction of samples..."** A sample carries a mean of 1.97 '
            'rows and up to 161, so a fraction computed from row counts is not '
            'the fraction of samples: ecDNA is 11.5% of public rows and 15.7% '
            'of public samples (prod, 2026-09-12).\n\n'
            '**"Which sample is this?"** Sample identity is the pair '
            '(`project_id`, `sample_name`), never the name alone -- 2,324 names '
            'occur in more than one project. Combined with '
            '`sample_name_contains`, this endpoint is how to resolve a cell '
            'line whose name is spelled differently here: it returns the '
            'candidates, so `HOS` and `HOS-MNNG` can be told apart rather than '
            'summed. 315 of the corpus\'s names are a prefix of another, so '
            'prefix matching a name client-side will merge distinct lines.'),
        parameters=_SHARED_FEATURE_FILTERS + [
            OpenApiParameter('limit', int, OpenApiParameter.QUERY, required=False,
                description=f'Samples per page, 1-{api_features.MAX_LIMIT}, '
                            f'default {api_features.DEFAULT_LIMIT}.'),
            OpenApiParameter('page_size', int, OpenApiParameter.QUERY, required=False,
                description='Same as limit; accepted because it is the usual name. '
                            'Sending both with different values is a 400.'),
            OpenApiParameter('cursor', str, OpenApiParameter.QUERY, required=False,
                description='Opaque cursor from a previous response\'s next_cursor.'),
        ],
        responses={200: api_schema.FeatureSampleSearchSerializer,
                   400: api_schema.BAD_REQUEST,
                   401: api_schema.AUTH_REQUIRED,
                   429: api_schema.RATE_LIMITED,
                   503: api_schema.INDEX_UNAVAILABLE},
        tags=['search'],
    )
    def get(self, request):
        user, err = _authenticate_api_request(request)
        if err:
            return err
        try:
            body = api_features.search_feature_samples(
                request.query_params, user, request)
        except api_features.FeatureQueryError as exc:
            return api_error(exc.message, exc.code, exc.status_code)
        _add_gene_terms(body, request.query_params)
        return Response(body)


# ── GET /api/v1/features/facets/ ─────────────────────────────────────────────

class FeatureFacetsView(APIView):
    """
    The values a caller can actually filter on, with counts.

    curl example:
        curl https://ampliconrepository.org/api/v1/features/facets/
    """
    permission_classes = []
    throttle_classes = [ApiScopedRateThrottle]
    throttle_scope = 'api_read'

    @extend_schema(
        operation_id='featureFacets',
        summary='Discover filter values',
        description=(
            'Every classification, sample type, cancer type, tissue and '
            'reference build that appears in the rows the caller may read, '
            'with a count for each. Read this before filtering on metadata: '
            'metadata is not unified across projects, so a reasonable guess '
            'usually returns an empty result rather than an error.\n\n'
            'The harmonized facets (`oncotree`, `grouping`, `species`, '
            '`specimen_kind`, `specimen_site`, `disease_state`, `sex`, the four assay parts, '
            '`idh_status`, `h3_status`, `codel_1p19q`, `pediatric`, `has_os`) count the same rows by their harmonized '
            'values. An `oncotree` entry counts its node with everything under '
            'it, as the filter matches it, so entries overlap and do not sum '
            'to a total.'),
        responses={200: api_schema.FeatureFacetsSerializer,
                   401: api_schema.AUTH_REQUIRED,
                   429: api_schema.RATE_LIMITED,
                   503: api_schema.INDEX_UNAVAILABLE},
        tags=['search'],
    )
    def get(self, request):
        user, err = _authenticate_api_request(request)
        if err:
            return err
        try:
            return Response(api_features.feature_facets(user))
        except api_features.FeatureQueryError as exc:
            return api_error(exc.message, exc.code, exc.status_code)
