import json
import logging
import os
import re
import sys
import gc
import functools
import inspect
import traceback
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from .background_tasks import _thread_executor, get_background_task_status
from .context_processor import get_shutdown_pending
from .shutdown_guard import SHUTDOWN_MESSAGE, RETRY_AFTER as SHUTDOWN_RETRY_AFTER
from . import version_purge
from . import feature_index
from .canonical import project_canonical_url, sample_canonical_url
from .email_contact import contact_footer_text, reply_to
from .api_features import FeatureQueryError, parse_reference_builds
from .gene_ids import (BLOCKING_OUTCOMES, describe_gene_request, filter_resolution,
                       filter_universe, gene_chip_title, gene_resolution_notes,
                       gene_search_request, gene_suggestions, highlight_names)
from .feature_index import (gene_term_clause, normalize_reference, project_harmonized_records,
                            sample_harmonized_records)
from .harmonize import display as harmonized_display
from .harmonize import query as harmonized_query
from .harmonize import sheet as harmonized_sheet
from . import cohorts
from . import search_api_call
from .harmonize.query import HarmonizedSearchUnavailable

logging.basicConfig(format='%(asctime)s %(levelname)-8s %(message)s',
                    level=logging.DEBUG, datefmt='%Y-%m-%d %H:%M:%S')

logging.getLogger("pymongo").setLevel(logging.WARNING)

from bson.objectid import ObjectId

from django.http import HttpResponse, StreamingHttpResponse, FileResponse, HttpResponseRedirect, HttpResponseNotFound, Http404, JsonResponse
from django.shortcuts import render, redirect
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.utils.http import urlencode

from django.contrib.auth.models import User

## API framework packages
from rest_framework.response import Response

from .user_preferences import update_user_preferences, get_user_preferences, notify_users_of_project_membership_change
from .site_stats import get_latest_site_statistics
from .project_events import (
    project_changed, project_content_changed, project_removed,
    project_visibility_changed, reindex_project,
)
from .user_preferences import notify_subscribers_of_project_update
from .utils import normalize_visibility_field, is_project_private, is_project_public, is_project_hidden_public, format_visibility_for_display, PUBLIC_QUERY_VALUES, RESTRICTED_QUERY_VALUES

from rest_framework.views import APIView
from rest_framework.parsers import MultiPartParser
from rest_framework import status
from pathlib import Path

# Import admin views from separate module
from .views_admin import (
    admin_featured_projects, admin_all_projects, admin_version_details, admin_sendemail, admin_stats,
    admin_permanent_delete_project, admin_delete_user, admin_delete_project,
    tag_publication_version,
    user_stats_download, site_stats_regenerate, project_stats_download, sizeof_fmt,
    fix_schema, data_qc, admin_prepare_shutdown, admin_project_files_report, make_project_current,
    admin_audit_log,
    admin_audit_log_validate,
    admin_file_ownership,
    admin_backups,
    admin_backup_download,
    admin_cnv_coverage,
    admin_harmonization,
)

# Import API views from separate module
from .views_apis import (
    ProjectReplaceView, ProjectReplaceStatusView, ProjectReplacePrepareView, KeepCurrentListView,
    FileUploadView, ProjectFileAddView, BackgroundTaskStatusView,
    ProjectListView, ProjectDetailView, ProjectSamplesView,
    ProjectSampleDetailView, FeatureSamplesView,
    ProjectDownloadView, ProjectBatchDownloadView, ApiTokenView,
    ApiSchemaView, FeatureSearchView, FeatureFacetsView, ApiIndexView,
    _version_fields,
)

# from django.views.generic import TemplateView
# from pymongo import MongoClient
from django.conf import settings
from django.db.models import Q

# from .models import File
from .forms import RunForm, UpdateForm, OldVersionEditForm, UserPreferencesForm, DownloadCaptchaForm
from .download_gate import (
    download_gate, grant_download_pass, internal_download_headers,
    is_download_path, is_internal_call, may_download, pass_duration_label,
)

# Import utils functions
from .utils import (
    collection_handle, collection_handle_primary, db_handle_primary, current_flags, fs_handle,
    audit_log_handle, deleted_urls_handle,
    fetch_sample_rows_by_name,
    get_one_project, get_one_project_sans_runs, get_one_sample, get_one_sample_rows,
    get_one_deleted_project,
    prepare_project_linkid, check_if_db_field_exists,
    get_date, get_date_short, previous_versions, form_to_dict,
    replace_space_to_underscore, sample_data_from_feature_list, nan_to_none,
    get_all_alias, get_projects_close_cursor, create_user_list,
    preprocess_sample_data, validate_project, project_page_rows, replace_underscore_keys,
    get_latest_project_version, flatten, classify_ac_version, project_members_of,
    delete_gridfs_file,
    AC_VERSION_OUTDATED, AC_VERSION_UNIDENTIFIED
)
from .tar_safety import safe_extract_member, safe_extractall
from .tar_utils import pack_directory_targz
from .aggregation_failure import aggregation_error_message
from .gridfs_backlinks import put_with_backlink
from .version_file_sharing import PredecessorFiles, file_digest, still_needed_here
from .upload_cleanup import discard_failed_upload_payload
from . import project_samples, unknown_amp_mode
from .templatetags.custom_filters import bp_text
from .project_samples import is_empty as project_is_empty, version_file_ids
from .project_status import (
    DELETE_FLAG_QUERY,
    LIVE,
    NOT_DELETED_QUERY,
    OPENABLE_WITH_PAYLOAD_QUERY,
    SOFT_DELETED,
    STATUS_FLAG_FIELDS,
    is_tombstone,
    STATUS_QUERIES,
    TOMBSTONE_MARKER_FIELDS,
    SUPERSEDED,
    TOMBSTONE,
    classify as classify_status,
    combine,
    status_after,
    status_flags,
    status_query,
)
from . import deleted_projects, download_totals, lineage, project_fields, provenance, publication_versions
from .project_version_cleanup import (
    FEATURE_FILE_KEYS,
    NOT_A_FILE,
    build_deleted_version_tombstone,
    discard_unrecorded_gridfs_files,
    not_a_file,
    retarget_deleted_version_tombstones,
)

from .extra_metadata import *
from .extra_metadata import _has_metadata_value
from .sample_metadata_rows import sample_metadata_of
from .project_record_size import (
    LIMIT_BYTES, refuse_new_version_over_limit, size_after_metadata_edit, too_large_message)

# imports for coamp graph
from .neo4j_utils import (load_graph, fetch_subgraph, fetch_overview,
                          NEO4J_UNAVAILABLE, NEO4J_BUSY_MESSAGE)

# Import search function
from .search import (
    ProjectIdError,
    UnknownFeatureSearchUnavailable,
    current_project_ids,
    perform_search,
    find_projects_by_name,
    is_literal_search_term,
    quote_search_term,
)

import subprocess
import shutil
import caper.sample_plot as sample_plot
import caper.StackedBarChart as stacked_bar
import caper.summarybar as summarybar
from .sample_table import sample_table_rows
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import TemporaryUploadedFile

from wsgiref.util import FileWrapper
import requests
import boto3, botocore, fnmatch, uuid, datetime, time
import dateutil.parser

## Message framework
from django.contrib import messages
from django.utils.safestring import mark_safe

from .view_download_stats import *

## aggregator — sys.path is primed for AGGREGATOR_DEV_PATH in settings.py,
## so this import will always resolve to the dev tree when the env var is set.
import AmpliconSuiteAggregator
from AmpliconSuiteAggregator import Aggregator

# search
from .search import *

# _thread_executor is imported from .background_tasks (BackgroundTaskTracker)

# SET UP HANDLE
def loading(request):
    return render(request, "pages/loading.html")


# Site-wide focal amp color scheme
fa_cmap = {
                'ecDNA': '#B33A3A',
                'FAN': '#D87524',
                'BFB': '#A85A8A',
                'Complex non-cyclic': '#C49A32',
                'Linear amplification': '#A7ADB4',
                'Complex-non-cyclic': '#C49A32',
                'Linear': '#A7ADB4',
                'Virus': '#287C8E',
                }





def get_one_feature(project_name, sample_name, feature_name):
    project, sample, _, _ = get_one_sample(project_name, sample_name)
    feature = list(filter(lambda s: s['Feature_ID'] == feature_name, sample))
    return project, sample, feature


def check_project_exists(project_id):
    if collection_handle.count_documents({'_id': ObjectId(project_id)}, limit = 1):
        return True

    elif collection_handle.count_documents({'project_name': project_id}, limit = 1):
        return True

    else:
        return False


def samples_to_dict(form_file):
    # NaN in run.json would be stored as a float NaN; see utils.nan_to_none.
    runs = json.load(form_file, parse_constant=nan_to_none)[project_samples.RUN_FILE_KEY]
    # Ensure all sample names (keys) are strings, not integers
    return {str(sample_name): features for sample_name, features in runs.items()}



# Sorted, not list(set): a set's order changes with the process's hash seed, so
# two uploads of the same data stored the lists in different orders (#677).
def get_project_oncogenes(runs):
    return sorted({
        gene.strip().replace("'", '')
        for sample in runs
        for feature in runs[sample]
        if feature['Oncogenes']
        for gene in feature['Oncogenes']
        if gene
    })


def get_project_classifications(runs):
    return sorted({
        feature['Classification'].upper()
        for sample in runs
        for feature in runs[sample]
        if feature['Classification'] and feature['Classification'] != 'NA'
    })


def get_sample_oncogenes(feature_list, sample_name):
    """
    Finds the oncogenes for a given sample_name
    """
    return sorted({
        gene.strip().replace("'", '')
        for feature in feature_list
        if feature['Sample_name'] == sample_name and feature['Oncogenes']
        for gene in feature['Oncogenes']
        if gene
    })


def get_sample_classifications(feature_list, sample_name):
    return list({
        feature['Classification'].upper()
        for feature in feature_list
        if feature['Sample_name'] == sample_name and feature['Classification']
    })


# @caper.context_processor
def get_files(fs_id):
    wrapper = fs_handle.get(fs_id)
    # response =  StreamingHttpResponse(FileWrapper(wrapper),content_type=file_['contentType'])
    return wrapper





def check_sample_count_status(projects):
    for project in projects:
        if not 'sample_count' in project:
            return 1

    return 0


def change_to_standard_date(date):
    date = dateutil.parser.parse(date)
    date = date.strftime(f'%Y-%m-%dT%H:%M:%S')
    return date


def _data_qc_repair_refused_on_get(request):
    """The data-QC repairs write every live project, so they run only from the
    page's POST forms. Until #808 they ran on any GET, a followed link included."""
    if request.method == 'POST':
        return None
    messages.info(request, 'Nothing was changed. Run this repair from its button on this page.')
    return redirect('data_qc')


def change_database_dates(request):
    if not request.user.is_staff:
        return redirect('/accounts/logout')
    refused = _data_qc_repair_refused_on_get(request)
    if refused:
        return refused

    logging.debug('Starting to update timestamps...')
    projects = list(collection_handle.find(NOT_DELETED_QUERY))

    for project in projects:
        recently_updated = change_to_standard_date(project['date'])
        date_created = change_to_standard_date(project['date_created'])
        new_values = {"$set" : {'date' : recently_updated,
                                'date_created' : date_created}}
        query = combine(NOT_DELETED_QUERY, _id=project['_id'])
        collection_handle.update_one(query, new_values)

        # if "previous_versions" in project:
        #     updated_versions = project.previous_versions.view()
        #     #for version in json.loads(project['previous_versions'][0]):
        #     #    re_up = change_to_standard_date(version['date'])
        #     #    version['date'] = re_up
        #     #    updated_versions.append(version)
        #     another_update = {'date':recently_updated, 'link':str(project['linkid'])}
        #     updated_versions.append(another_update)
        #
        #     # Update the previous_versions field with the updated versions
        #     collection_handle.update(
        #         {'_id': project['_id']},
        #         {'$set': {'previous_versions': updated_versions}}
        #     )

    response = redirect('/data-qc')
    logging.info('Updated timestamps')
    return response


def update_sample_counts(request):
    if not request.user.is_staff:
        return redirect('/accounts/logout')
    refused = _data_qc_repair_refused_on_get(request)
    if refused:
        return refused

    logging.debug('Starting to update sample count for each project...')
    projects = get_projects_close_cursor(NOT_DELETED_QUERY)

    for project in projects:
        # Update current project sample count
        sample_count = project_samples.sample_count(project)
        new_values = {"$set": {'sample_count': sample_count}}
        query = combine(NOT_DELETED_QUERY, _id=project['_id'])
        collection_handle.update_one(query, new_values)


    response = redirect('/data-qc')
    logging.info('Updated sample counts for each project and their previous versions')
    return response


def index(request):
    # Exclude large fields that aren't needed for the index page
    projection = {
        **project_samples.WITHOUT_ROWS,
        'Oncogenes': 0,
        'Classification': 0,
        'sample_data': 0,
        'aggregate_df': 0,
        'previous_versions': 0,
        'tarfile': 0
    }

    # Get public projects (including featured) in one query
    # Handle both legacy boolean False and new string 'public'
    public_query = status_query(LIVE, private={'$in': PUBLIC_QUERY_VALUES})
    public_projects = list(collection_handle.find(public_query, projection))

    # Partition public_projects into featured and non-featured in a single pass
    featured_projects = []
    non_featured_projects = []
    for proj in public_projects:
        if proj.get('featured'):
            featured_projects.append(proj)
        else:
            non_featured_projects.append(proj)
    public_projects = non_featured_projects

    # Process project links
    for proj in public_projects:
        prepare_project_linkid(proj)
        proj['visibility_display'] = format_visibility_for_display(proj.get('private', False))
    
    for proj in featured_projects:
        prepare_project_linkid(proj)
        proj['visibility_display'] = format_visibility_for_display(proj.get('private', False))

    # Handle private projects for authenticated users
    if request.user.is_authenticated:
        # Include both legacy boolean True and new string 'private' and 'hidden_public'
        private_query = status_query(
            LIVE,
            private={'$in': RESTRICTED_QUERY_VALUES},
            **{'$or': [
                {'project_members': request.user.username},
                {'project_members': request.user.email}
            ]}
        )
        private_projects = list(collection_handle.find(private_query, projection))

        for proj in private_projects:
            prepare_project_linkid(proj)
            proj['visibility_display'] = format_visibility_for_display(proj.get('private', True))
    else:
        private_projects = []

    site_stats = get_latest_site_statistics()
    return render(request, "pages/index.html", {
        'public_projects': public_projects,
        'private_projects': private_projects,
        'featured_projects': featured_projects,
        'site_stats': site_stats,
        'sample_breakdown': _home_sample_breakdown(site_stats),
        'home_search': _home_search(),
    })


def _home_search():
    """The home search row's filters and the Cancer types figure; None if they cannot be built.

    The home page is the busiest page, so a fault here costs the filters and
    the figure, never the page: the search box itself needs none of this.
    """
    try:
        return harmonized_query.home_search()
    except Exception:
        logging.exception('Home page search filters could not be built')
        return None


# Uploaders record "no value" in several different ways; all of them mean
# unknown and none of them count as an annotation.
UNANNOTATED_LABEL_VALUES = {'na', 'n/a', 'not provided', 'unknown', 'none', ''}


def _annotated_sample_count(label_counts):
    """Total samples carrying a real value in one of the label counters."""
    return sum(
        count for name, count in (label_counts or {}).items()
        if str(name).strip().lower() not in UNANNOTATED_LABEL_VALUES
    )


def _home_sample_breakdown(site_stats):
    """Sample composition for the home page disclosure.

    Deliberately reports how many samples are annotated rather than ranking
    the values: tissue of origin and cancer type are free text and are not
    standardised across projects, so a leaderboard of them would read as more
    authoritative than the underlying data supports.

    Reads only the site_statistics document the page has already loaded, so
    this costs no extra queries -- the home page stays a single round trip.
    """
    return {
        'total': site_stats.get('public_sample_count', 0),
        'coral': site_stats.get('public_coral_sample_count', 0),
        'coral_projects': site_stats.get('public_coral_project_count', 0),
        'with_tissue': _annotated_sample_count(
            site_stats.get('public_tissue_of_origin_count')),
        'with_cancer_type': _annotated_sample_count(
            site_stats.get('public_cancer_type_count')),
    }


def profile(request, message_to_user=None):

    username = request.user.username
    try:
        useremail = request.user.email
    except:
        # not logged in
        # print(request.user)
        ## if user is anonymous, then need to login
        useremail = ""
        ## redirect to login page
        return redirect('account_login')


    # prevent an absent/null email from matching on anything
    if not useremail:
        useremail = username
    projects = list(collection_handle.find(status_query(
        LIVE,
        **{"$or": [{"project_members": username}, {"project_members": useremail}]}),
        project_samples.WHOLE_DOCUMENT))

    # One query for the whole page rather than one per row. Asking each
    # project for its chain separately is the read amplification this codebase
    # has already had to go and fix twice.
    chains = lineage.chains_for(collection_handle, projects,
                                lineage.POINTER_PROJECTION)

    for proj in projects:
        prepare_project_linkid(proj)
        test = get_extra_metadata_from_project(proj)
        proj['sample_metadata_available'] = has_sample_metadata(proj)
        proj['sample_count'] = project_samples.sample_count(proj)
        # Format visibility for display
        proj['visibility_display'] = format_visibility_for_display(proj.get('private', True))
        # How many versions this project's chain holds, the one on screen
        # included, so a project uploaded once reads 1 rather than 0.
        #
        # Counted from the chain, which is what the history table on the
        # project page is built from. A version that was deleted and now
        # redirects sits in a chain of its own and so is not counted here,
        # while the project page does list it -- two on production as of
        # 2026-08-27. The number links through, so the page that can show the
        # whole history is one click away rather than being summarised badly.
        members = chains.get(proj.get('version_chain_id'))
        proj['version_count'] = len(members) if members else None

    prefs = get_user_preferences(request.user)
    if (prefs.pop('welcomeMessage', None)):
        if (message_to_user == None):
            message_to_user = ""
        message_to_user = message_to_user + "Email notification preferences can now be set under Settings."


    messages.add_message(request, messages.INFO, message_to_user)
    return render(request, "pages/profile.html", {'projects': projects, 'SITE_TITLE':settings.SITE_TITLE})


@login_required(login_url='/accounts/login/')
def user_settings(request, message_to_user=None):
    """Everything about the account that is not a project.

    The projects page was carrying three unrelated things: your projects, your
    notification preferences and your API token.  The preferences and the token
    are settings, and so are the two account actions that were only reachable
    from the header menu -- changing your email and changing your password --
    so they are all in one place and the projects page is about projects.
    """
    prefs = get_user_preferences(request.user)
    prefs.pop('welcomeMessage', None)

    if message_to_user:
        messages.add_message(request, messages.INFO, message_to_user)

    return render(request, "pages/settings.html", {
        'SITE_TITLE': settings.SITE_TITLE,
        'preferences': prefs,
    })


@login_required(login_url='/accounts/login/')
def delete_account(request):
    """Let people close their own account, having first shown them the damage.

    Everything this does to the projects is done by the post_delete receiver in
    account_signals.py, so this view is only the consent step: show what will
    happen, make the person type their username to say they mean it, then call
    delete(). The listing comes from plan_account_deletion, the same function
    the deletion itself uses, so the page cannot promise an outcome the deletion
    does not deliver.

    The typed username is not a security control -- the session already proves
    who they are and the form is CSRF-protected. It is there because the action
    cannot be undone and a misplaced click should not be enough to trigger it.
    """
    from django.contrib.auth import logout as auth_logout
    from .account_deletion import DELETE, REASSIGN, RELEASE, plan_account_deletion

    user = request.user
    plan = plan_account_deletion(user.username, user.email)
    to_delete = [p for p, action, _ in plan if action == DELETE]
    to_reassign = [p for p, action, _ in plan if action == REASSIGN]
    to_release = [p for p, action, _ in plan if action == RELEASE]

    if request.method == "POST":
        typed = (request.POST.get('confirm_username') or '').strip()
        if typed != user.username:
            messages.add_message(
                request, messages.ERROR,
                "That did not match your username, so nothing was deleted.")
        else:
            username = user.username
            deleted_count = len(to_delete)
            reassigned_count = len(to_reassign)

            # Log out before deleting: afterwards request.user names a row that
            # is gone while the session still points at its primary key. Logging
            # out flushes the session, so the confirmation message has to be
            # added after that or it is flushed along with everything else --
            # the fallback storage puts it in a cookie, which survives.
            auth_logout(request)
            user.delete()
            logging.info(
                "Account closed by its owner: %d project(s) deleted, "
                "%d reassigned", deleted_count, reassigned_count)

            messages.add_message(
                request, messages.SUCCESS,
                f"The account {username} has been deleted.")
            return redirect('/')

    return render(request, "pages/delete_account.html", {
        'SITE_TITLE': settings.SITE_TITLE,
        'projects_to_delete': to_delete,
        'projects_to_reassign': to_reassign,
        'projects_to_release': to_release,
    })


def login(request):
    return render(request, "pages/login.html")



def reference_genome_from_project(samples):
    reference_genomes = list()
    for sample, features in samples.items():
        for feature in features:
            # Check if Reference_version exists before accessing
            if 'Reference_version' in feature:
                reference_genomes.append(feature['Reference_version'])
            else:
                # If not found, add a placeholder or default value
                print(f"Warning: Missing Reference_version in feature from sample {sample}")
                reference_genomes.append('Unknown')

    # Handle case with no reference genomes found
    if not reference_genomes:
        return 'Unknown'

    # Handle multiple reference genomes
    if len(set(reference_genomes)) > 1:
        return 'Multiple'

    # Return the single reference genome
    return reference_genomes[0]

def reference_genome_from_sample(sample_data):
    reference_genomes = list()
    for feature in sample_data:
        reference_genomes.append(feature['Reference_version'])
    if len(set(reference_genomes)) > 1:
        reference_genome = 'Multiple'
    else:
        reference_genome = reference_genomes[0]
    return reference_genome


def is_user_a_project_member(project, request):
    # Anonymous first, before project_members_of() can cost a query: crawlers
    # reach old versions too.
    if not getattr(getattr(request, 'user', None), 'is_authenticated', False):
        return False
    try:
        current_user_email = request.user.email
        current_user_username = request.user.username
        if not current_user_email:
            current_user_email = current_user_username
    except:
        current_user_email = 0
        current_user_username = 0

    members = project_members_of(project)
    if current_user_username in members:
        return True
    if current_user_email in members:
        return True
    return False


def may_view_project(project, request):
    """Whether this visitor may open a private project's pages and downloads.

    Its members, and site admins (``is_staff``) for every project: they already
    reach the data through the database and the bucket, so refusing them the
    page only sent them around it.  Membership itself is unchanged for the
    subscription box and the audit log's by_admin.
    """
    if is_user_a_project_member(project, request):
        return True
    return bool(getattr(getattr(request, 'user', None), 'is_staff', False))


def may_edit_project(project, request):
    """Whether this visitor may edit, delete or version a project.

    The same people as may_view_project(): its members, and site admins for
    every project, private ones included.  Admins were held to public projects
    until 2026-10-30, which left a private project nobody could delete without
    first adding themselves to it (#401).  A delete by a non-member admin is
    recorded as by_admin in the audit log.
    """
    return may_view_project(project, request)


def set_project_edit_OK_flag(project, request):
    if may_edit_project(project, request):
        project['current_user_may_edit'] = True
    else:
        project['current_user_may_edit'] = False


def create_aggregate_df(project, samples):
    """
    creates the aggregate dataframe for figures:
    """
    dfl = []
    for _, dlist in samples.items():
        dfl.append(pd.DataFrame(dlist))
    aggregate = pd.concat(dfl)
    aggregate.columns = [col.replace(' ', "_") for col in aggregate.columns]
    proj_id = str(project['_id'])
    if not os.path.exists(os.path.join('tmp', proj_id)):
        os.system(f'mkdir -p tmp/{proj_id}')
    aggregate_save_fp = os.path.join('tmp', proj_id, f'{proj_id}_aggregated_df.csv')
    aggregate.to_csv(aggregate_save_fp)

    return aggregate, aggregate_save_fp


# Read back as the text they were stored as. Inferred, a project whose sample
# names all look like numbers lost their leading zeros ("053" became 53) on
# every render after the first, and a name such as "NA" became a missing value
# (#820). converters, not dtype: dtype=str still turns "NA" into NaN.
_AGGREGATE_TEXT_COLUMNS = ('Sample_name', 'Feature_ID')


def read_aggregate_df(path):
    """The frame create_aggregate_df() wrote to *path*, as it built it."""
    return pd.read_csv(path, index_col=0,
                       converters={column: str for column in _AGGREGATE_TEXT_COLUMNS})


def get_cached_chart(project, chart_type, generator_func, *args, **kwargs):
    """
    Get cached chart HTML or generate new one.
    Cache key uses project ID only - charts are cached until manually invalidated.
    
    Args:
        project: Project dictionary with _id
        chart_type: Type of chart ('stackedbar', 'piechart', etc.)
        generator_func: Function to generate chart if not cached
        *args, **kwargs: Arguments to pass to generator_func
    
    Returns:
        Chart HTML string
    """
    from django.core.cache import cache
    import time
    
    project_id = str(project['_id'])
    # Use simple cache key without version - charts rarely change
    # This maximizes cache hit rate for infrequent access patterns
    cache_key = f"chart_{project_id}_{chart_type}"
    
    # Try to get from cache
    try:
        cached = cache.get(cache_key)
        if cached is not None:
            logging.info(f"[CACHE] Chart cache HIT for {chart_type} (project {project_id})")
            return cached
    except Exception as e:
        logging.warning(f"Cache get failed for {cache_key}: {e}")
    
    # Cache miss - generate chart
    logging.info(f"[CACHE] Chart cache MISS for {chart_type} (project {project_id}, key: {cache_key})")
    t_start = time.time()
    
    chart_html = generator_func(*args, **kwargs)
    
    generation_time = time.time() - t_start
    logging.info(f"[PERF] {chart_type} generation took {generation_time:.3f}s")
    
    # Cache for 1 hour (charts valid until project update)
    try:
        cache.set(cache_key, chart_html, 3600)
        logging.info(f"[CACHE] Cached {chart_type} chart for project {project_id} (key: {cache_key})")
    except Exception as e:
        logging.warning(f"Cache set failed for {cache_key}: {e}")
    
    return chart_html


def count_chart_caches():
    """
    Count the actual number of chart cache entries in Django's cache.
    
    Returns:
        int: Number of chart cache entries found, or -1 if exact count unavailable
    """
    from django.core.cache import cache
    from django.conf import settings
    import os
    
    count = 0
    
    try:
        # Get all project IDs and check if their chart caches exist
        projects = list(collection_handle.find({}, {'_id': 1}))
        chart_types = ['stackedbar', 'summarybar']
        
        logging.info(f"[CACHE] Counting chart caches for {len(projects)} projects...")
        
        for project in projects:
            project_id = str(project['_id'])
            for chart_type in chart_types:
                cache_key = f"chart_{project_id}_{chart_type}"
                try:
                    # Check if the cache key exists without retrieving the full value
                    # For file-based cache, we can use cache.has_key() if available
                    # Otherwise, we need to use get() which is less efficient
                    cached_value = cache.get(cache_key)
                    if cached_value is not None:
                        count += 1
                except Exception as e:
                    logging.debug(f"Error checking cache key {cache_key}: {e}")
        
        logging.info(f"[CACHE] Found {count} chart cache entries")
        return count
                        
    except Exception as e:
        logging.warning(f"Error counting chart caches: {e}")
        return -1  # Indicate that exact count is not available


def invalidate_project_charts(project_id):
    """
    Invalidate all cached charts for a project.
    Call this when a project is updated.
    
    Args:
        project_id: Project ID (string or ObjectId)
    """
    from django.core.cache import cache
    
    project_id = str(project_id)
    
    # Delete specific chart caches
    chart_types = ['stackedbar', 'summarybar']
    
    for chart_type in chart_types:
        cache_key = f"chart_{project_id}_{chart_type}"
        try:
            cache.delete(cache_key)
            logging.info(f"[CACHE] Invalidated {chart_type} chart cache for project {project_id}")
        except Exception as e:
            logging.warning(f"Could not invalidate chart cache {cache_key}: {e}")
            logging.info(f"Chart cache invalidation requested for {chart_type} (project {project_id})")
        except Exception as e:
            logging.debug(f"Could not invalidate chart cache: {e}")


def invalidate_project_coamp_graphs(project_id):
    """
    Drop any cached Neo4j co-amplification graph built from a project.

    Call this whenever a project's data is superseded or removed (edit into a new
    version, sample add via the API, project or version delete). Edits mint a new
    project ID, so the old cache entries can never be hit again - but nothing else
    ever reclaims them, and they can be large.

    Never raises: Neo4j being unavailable must not fail the surrounding operation.

    Args:
        project_id: Project ID (string or ObjectId)
    """
    try:
        from .neo4j_utils import clear_graph_cache_for_project
        cleared = clear_graph_cache_for_project(project_id)
        logging.info(f"[CACHE] Cleared {cleared} Neo4j graph cache entry/entries for project {project_id}")
    except Exception as e:
        logging.warning(f"Could not invalidate Neo4j graph cache for project {project_id}: {e}")


def _is_deleted_version_tombstone_id(project_name_or_uuid):
    try:
        if not ObjectId.is_valid(str(project_name_or_uuid)):
            return False
        return collection_handle.find_one(
            combine(DELETE_FLAG_QUERY, STATUS_QUERIES[TOMBSTONE],
                    _id=ObjectId(str(project_name_or_uuid))),
            {'_id': 1},
        ) is not None
    except Exception:
        return False


def _warn_deleted_version_redirect(request):
    messages.warning(
        request,
        "The project version you selected was deleted, so you were redirected "
        "to the latest version of the project.",
    )


def annotate_metadata_summary_search_links(summary, project):
    """
    Mark which rows of the metadata summary can link out to a scoped search.

    Clicking a cancer type searches for that exact type *within this project*,
    so both names go out quoted -- that makes them literal, which is the only
    way a value containing & or | survives, and exact, so clicking 'Lung' does
    not also drag in 'Lung-AdenoCA'.  A value containing a double quote cannot
    be quoted (there is no escape for it) and gets no link rather than a wrong
    one; so does the synthetic 'Not specified' bucket, which is a label this
    page invents for samples with no cancer type and matches nothing stored.

    Mutates ``summary`` in place, adding 'search_project_name' and a 'searchable'
    flag on each cancer type entry.  Both names are stored pre-quoted, ready to
    post straight to the search view.
    """
    if not summary.get('available'):
        return summary

    name = project.get('project_name', '') or ''
    project_ok = is_literal_search_term(name)
    summary['search_project_name'] = quote_search_term(name) if project_ok else ''

    for entry in summary.get('cancer_types', []):
        entry_name = entry.get('name', '')
        entry['searchable'] = (project_ok
                               and entry_name != UNSPECIFIED_CATEGORY
                               and is_literal_search_term(entry_name))
        entry['search_term'] = (quote_search_term(entry_name)
                                if entry['searchable'] else '')

    return summary


def add_standardized_summary(summary, project):
    """Put the standardized cancer types and per-field shares beside the uploaded ones.

    Under ``summary['standard']``, None when the project has none. The summary
    is offered when either half has something to show: a sample with no
    uploaded metadata can still have standardized values (a named cell line,
    the site's assay). A failure costs the standardized half only.
    """
    summary['uploaded_available'] = bool(summary.get('available'))
    try:
        standard = harmonized_display.standardized_summary(project.get('_id'), MAX_SUMMARY_CATEGORIES)
    except Exception:
        logging.exception('standardized summary for %s', project.get('_id'))
        standard = None
    summary['standard'] = standard
    if standard:
        summary['available'] = True
        name = project.get('project_name', '') or ''
        if not summary.get('search_project_name') and is_literal_search_term(name):
            summary['search_project_name'] = quote_search_term(name)
        if not summary.get('search_project_name'):
            # A name that cannot be quoted cannot scope a search to this project.
            for entry in standard['cancer_types']:
                entry['searchable'] = False
    return summary


def no_access_response(request):
    """The right answer to "you cannot see this", which depends on who is asking.

    A visitor who is not signed in gets the login form with the page they were
    trying to reach attached, so signing in finishes the trip.  Private project
    and sample links are handed around -- a member mails a colleague a link, the
    colleague has no session yet -- so the login form is almost never where they
    were going.  ``next`` is what allauth reads back: account/login.html posts it
    as a hidden field and provider_login_url puts it on the Globus and Google
    buttons, so it survives whichever way they sign in.  The whole path goes in,
    urlencoded, because a project can be reached by its alias and an alias is
    user-supplied text that may contain an ampersand.

    A visitor who is already signed in and still has no access gets a 404.  The
    login form has nothing to offer them, and sending them there is a redirect
    loop: allauth bounces an authenticated visitor straight back to ``next``,
    which bounces them back to the login form.
    """
    if request.user.is_authenticated:
        raise Http404("Project not found")

    return redirect('/accounts/login/?' + urlencode({'next': request.get_full_path()}))


def project_access_refusal(request, project):
    """What a project's pages answer a visitor who may not see it, or ``None``.

    The rule the project, sample and feature pages apply: a private project is
    for its members and the site admins (may_view_project), a hidden_public one for anyone holding the link.  The
    download routes call this so that a file answers a visitor exactly as the
    page that links to it does.  Until 2026-10-14 six of them checked nothing,
    and a signed-in non-member could download a private project's archive, its
    sample zips and any of its files.
    """
    visibility = normalize_visibility_field(project.get('private', 'private'))
    if (is_project_private(visibility) and not is_project_hidden_public(visibility)
            and not may_view_project(project, request)):
        return no_access_response(request)
    return None


# The fields each per-feature file route may serve, both spellings: documents
# written before the underscore rewrite still carry the spaced forms.
_ROUTE_FILE_KEYS = {
    'bed': ('Feature_BED_file',),
    'pdf': ('AA_PDF_file', 'Graph_PDF_file', 'Cycles_PDF_file'),
    'png': ('AA_PNG_file', 'Graph_PNG_file', 'Cycles_PNG_file'),
}


def sample_file_or_refusal(request, project_name, sample_name, file_id, kind):
    """``(None, ObjectId)`` for a file this visitor may fetch, else ``(response, None)``.

    The per-feature file routes take a GridFS id from the URL and used to serve
    it whatever project the URL named, so any id from any project came back.
    Now the id must be one the named sample's rows hold under a field of this
    *kind*, and the project must be one the visitor may see.
    """
    if file_id in _MISSING_FILE_SENTINELS or not ObjectId.is_valid(str(file_id)):
        raise Http404(f"No {kind.upper()} available")
    project, rows = get_one_sample_rows(project_name, sample_name)
    if project is None or not rows:
        raise Http404("Project not found")
    refusal = project_access_refusal(request, project)
    if refusal is not None:
        return refusal, None
    wanted = str(file_id)
    keys = _ROUTE_FILE_KEYS[kind]
    for row in rows:
        for key in keys:
            for spelling in (key, key.replace('_', ' ')):
                if str(row.get(spelling)) == wanted:
                    return None, ObjectId(wanted)
    raise Http404(f"No {kind.upper()} available")


def sample_unknown_features(project, sample_name):
    """*sample_name*'s neighboring unknown amplification mode regions (#805):
    ``[record, ...]``, ``[]`` when it has none, or None when its version's are
    not known (never recorded, or not readable just now; logged)."""
    try:
        return project_samples.sample_regions(project, sample_name)
    except Exception:
        logging.exception(f"Unknown amplification mode regions of {sample_name!r} "
                          f"in {project.get('_id')} could not be read")
        return None


def unknown_feature_bed_name(sample_name, record):
    """The file name a region's BED gets in downloads: the feature BEDs'
    convention, ``{sample}_amplicon{N}_{feature}.bed``."""
    return f"{sample_name}_amplicon{record.get('amplicon_number')}_{record.get('feature')}.bed"


# A region BED is a few intervals; one far larger is not one to list on a page.
_REGION_BED_READ_LIMIT = 64 * 1024


def _bed_locations(file_id):
    """``['chr:start-end', ...]`` from a stored BED, as the rows' Location
    holds a feature's (its BED's lines, verbatim); ``[]`` when unreadable."""
    try:
        text = fs_handle.get(ObjectId(file_id)).read(_REGION_BED_READ_LIMIT).decode('utf-8', 'replace')
    except Exception:
        logging.exception(f"Region BED {file_id} could not be read")
        return []
    locations = []
    for line in text.splitlines():
        fields = line.split('\t')
        if len(fields) >= 3 and not line.startswith(('#', 'track', 'browser')):
            locations.append(f'{fields[0]}:{fields[1]}-{fields[2]}')
    return locations


def unknown_features_by_parent(project, sample_name):
    """``(known, {parent feature id: [region, ...]})`` for the sample page.

    Each region is shown under every parent it names (Jens, 2026-12-11).  A
    region is ``{feature, amplicon_number, size_bp, genes: [{gene, gene_cn,
    truncated, oncogene}], locations, parents, bed}``, *bed* the file id or None and
    *locations* its intervals, as a feature row's Location lists them.  The
    BED is read for them, one small file per region the sample has.
    """
    records = sample_unknown_features(project, sample_name)
    if records is None:
        return False, {}
    by_parent = {}
    for record in records:
        bed = record.get(unknown_amp_mode.BED_KEY)
        shown = {
            'feature': record.get('feature'),
            'amplicon_number': record.get('amplicon_number'),
            'size_bp': record.get('size_bp'),
            'size': bp_text(record.get('size_bp')),
            'genes': [{'gene': g.get('gene'), 'gene_cn': g.get('gene_cn'),
                       'truncated': g.get('truncated'),
                       'oncogene': bool(g.get('is_canonical_oncogene'))}
                      for g in record.get('genes') or []],
            'bed': str(bed) if bed and ObjectId.is_valid(str(bed)) else None,
            'locations': _bed_locations(bed) if bed and ObjectId.is_valid(str(bed)) else [],
            'parents': list(record.get('parent_feature_ids') or []),
            'bed_name': unknown_feature_bed_name(sample_name, record),
        }
        for parent in record.get('parent_feature_ids') or []:
            by_parent.setdefault(parent, []).append(shown)
    return True, by_parent


def page_fields_missing(project):
    """Whether *project* lacks a field its page works out from the rows and stores.

    A new version gets them at the end of its upload (store_page_fields_at_upload);
    the page computes them for one that has not, such as a version uploaded
    before that, or one whose samples an edit removed.
    """
    return ('metadata_stored' not in project or
            'sample_data' not in project or
            'ecDNA_context' not in project or
            any('Classifications_counted' not in item for item in project.get('sample_data', [])))


def store_page_fields(project, fs=None, reindex=True):
    """Work out and store what a project's page needs, which a version doesn't have until now.

    A new version's upload does this before it indexes the version
    (store_page_fields_at_upload); otherwise the first page view does. *fs* is where
    to read the archive from. *reindex* False is for the upload, which indexes the
    version itself right after.
    Returns (samples, reference_genome, sample_data, aggregate).
    """
    initialize_ecDNA_context(project, fs)

    samples = project_samples.rows(project).copy()
    features_list = replace_space_to_underscore(samples)
    reference_genome = reference_genome_from_project(samples)
    sample_data = sample_data_from_feature_list(features_list)
    aggregate, aggregate_save_fp = create_aggregate_df(project, samples)

    logging.debug(f'aggregate shape: {aggregate.shape}')
    new_values = {"$set" : {'sample_data' : sample_data,
                            'reference_genome' : reference_genome,
                            'aggregate_df' : aggregate_save_fp,
                            'metadata_stored': 'Yes'}}
    # Old versions too; see OPENABLE_WITH_PAYLOAD_QUERY.
    query = combine(OPENABLE_WITH_PAYLOAD_QUERY, _id=project['_id'])

    logging.debug('Inserting Now')
    collection_handle.update_one(query, new_values)
    logging.debug('Insert complete')
    # sample_data and reference_genome are inputs to the feature index. A page view
    # gets here only for a version indexed without them -- uploaded before the
    # upload stored them, or one whose samples an edit removed -- and without a
    # reindex the drift check calls it stale from this view on, and a sample with no
    # features keeps the metadata it had before. Off the request: the first view of
    # a large project should not wait for its search rows.
    # Only a project the index already holds: this keeps an existing entry true,
    # and indexing what an upload did not is the upload's business (and the drift
    # check's, which names a missing project). That skips old versions too.
    project_id = project['_id']
    if reindex and feature_index.manifest_handle.find_one({'project_id': project_id}, {'_id': 1}):
        _thread_executor.submit(lambda: reindex_project(project_id),
                                task_label=f'Reindex after page fields: {project_id}')
    return samples, reference_genome, sample_data, aggregate


def store_page_fields_at_upload(project_id):
    """Store a new version's page fields as its upload finishes, before it is indexed.

    sample_data and reference_genome are feature-index inputs. Left to the first
    page view, they arrived after the upload had indexed the version without them,
    so the version read as stale from then on, and a version nobody opened went
    without them. Read from the primary: this runs moments after the rows were
    written, and a replica read can miss them or the archive. Never raises: a
    failure leaves the fields to the first page view, as before, and the upload
    goes on. Returns whether the fields were stored.
    """
    import gridfs
    try:
        project = collection_handle_primary.find_one({'_id': ObjectId(str(project_id))})
        if project is None:
            return False
        project = validate_project(project, str(project_id))
        store_page_fields(project, fs=gridfs.GridFS(db_handle_primary), reindex=False)
        return True
    except Exception:
        logging.exception('Page fields not stored at upload for %s; the first page view '
                          'will store them', project_id)
        return False


def project_page(request, project_name, message=''):
    """
    Render Project Page

    will append sample_data, ref genome, feature_list to project json in the database
    for faster querying in the future.
    """
    import time
    t_total_start = time.time()
    
    logging.info(f"[PERF] Loading project page for {project_name}")
    
    ## leaving this bit of code here
    ### this part will delete the metadata_stored field for a project
    ### is is only run IF we need to reset a project and reload the data

    t_query = time.time()
    project = get_one_project(project_name)
    if project is not None and project.get('redirect_to_project'):
        redirect_target = str(project['redirect_to_project'])
        if redirect_target != str(project.get('_id')):
            _warn_deleted_version_redirect(request)
            return redirect('project_page', project_name=redirect_target)

    logging.info(f"[PERF] Project query took {time.time() - t_query:.3f}s")
    
    # Handle case where project doesn't exist or is invalid
    if project is None:
        raise Http404("Project not found")
    
    if 'FINISHED?' in project and project['FINISHED?'] == False:
        return render(request, "pages/loading.html", {"project_name":project_name})

    # Check if this is an empty project
    is_empty_project = project_is_empty(project)

    # Handle access control based on visibility
    visibility = normalize_visibility_field(project.get('private', 'private'))
    if is_project_private(visibility) and not may_view_project(project, request):
        # For private and hidden_public projects, members can view
        # For private, non-members must login
        if not is_project_hidden_public(visibility):
            return no_access_response(request)

    # if we got here by an OLD project id (prior to edits) then we want to redirect to the new one
    if not project_name == str(project['linkid']):
        if _is_deleted_version_tombstone_id(project_name):
            _warn_deleted_version_redirect(request)
        return redirect('project_page', project_name=project['linkid'])

    # Short-circuit: if aggregation failed, show a dedicated error page so the
    # owner can see what went wrong and delete the project — without triggering
    # any of the heavy metadata / charting logic below.
    if project.get('aggregation_failed', False):
        rollback_id = project.get('rollback_project_id')
        if rollback_id:
            # This was a failed edit: the old project has been restored.
            # Redirect the user to that project's edit page with an explanatory message.
            messages.warning(
                request,
                "Project aggregation failed during editing. "
                "Your previous version has been automatically restored — "
                "you can retry the edit from here. "
                f"{project.get('error_message') or ''}".strip()
            )
            return redirect('edit_project_page', project_name=rollback_id)
        set_project_edit_OK_flag(project, request)
        return render(request, "pages/project_failed.html", {
            'project': project,
            'error_message': project.get('error_message', 'An error occurred during aggregation.'),
            'proj_id': project_name,
        })

    prev_versions, prev_ver_msg = previous_versions(project)
    viewing_old_project = False
    if prev_ver_msg:
        messages.error(request, mark_safe(prev_ver_msg))
        viewing_old_project = True

    # Warn when the latest project version contains any pre-v2 AmpliconClassifier
    # results (strong warning), or when no AC version could be identified (soft
    # warning). Old project versions already show a banner about being outdated,
    # so only warn on the current version (see issue #602).
    ac_version_status = None
    if not viewing_old_project:
        ac_version_status = classify_ac_version(project.get('AC_version'))
    has_outdated_ac = ac_version_status == AC_VERSION_OUTDATED
    ac_version_unidentified = ac_version_status == AC_VERSION_UNIDENTIFIED
    active_prev_versions = [
        version for version in prev_versions
        if not version.get('version_deleted_from_history')
    ]
    has_promotable_project_version = any(
        str(version.get('linkid')) != str(project['linkid'])
        for version in active_prev_versions
    )

    set_project_edit_OK_flag(project, request)

    # Old versions get their own edit form, with permission taken from the
    # current version. Signed-in users only, so anonymous traffic to old
    # versions pays no extra query.
    old_version_may_edit = False
    if viewing_old_project and getattr(getattr(request, 'user', None), 'is_authenticated', False):
        old_version_head = editable_old_version_head(project)
        old_version_may_edit = (old_version_head is not None
                                and may_edit_old_version(old_version_head, request))

    # Check if user is actually a project member (for subscription checkbox visibility)
    is_project_member = is_user_a_project_member(project, request)
    # An admin reading a private project they are not a member of is told so,
    # since nothing else on the page would show it.
    admin_viewing_private = (is_project_private(visibility) and not is_project_member
                             and bool(getattr(request.user, 'is_staff', False)))

    # Check if metadata needs regeneration
    needs_metadata = page_fields_missing(project)
    logging.info(f'project needs metadata generation: {needs_metadata}')

    # Whole rows are read only where something has to be worked out again.
    page_rows = project_page_rows(project)

    # For empty projects, set defaults
    if is_empty_project:
        samples = {}
        reference_genome = 'N/A'
        sample_data = []
        aggregate = None
        stacked_bar_plot = None
        pc_fig = None
    # For regular projects missing one or more keys
    elif needs_metadata:
        validate_project(project, project_name)
        samples, reference_genome, sample_data, aggregate = store_page_fields(project)

        # Use cached chart generation
        stacked_bar_plot = get_cached_chart(
            project, 'stackedbar',
            stacked_bar.StackedBarChart,
            aggregate, fa_cmap
        )
        pc_fig = get_cached_chart(
            project, 'summarybar',
            summarybar.summarybar,
            aggregate, fa_cmap
        )
    else:
        logging.info('Already have the necessary lists in DB')
        samples = page_rows
        reference_genome = project['reference_genome']
        sample_data = project['sample_data']
        aggregate_df_fp = project['aggregate_df']
        if not os.path.exists(aggregate_df_fp):
            aggregate, aggregate_df_fp = create_aggregate_df(
                project, project_samples.rows(validate_project(project, project_name)))
        else:
            aggregate = read_aggregate_df(aggregate_df_fp)
            
        # Use cached chart generation
        stacked_bar_plot = get_cached_chart(
            project, 'stackedbar',
            stacked_bar.StackedBarChart,
            aggregate, fa_cmap
        )
        pc_fig = get_cached_chart(
            project, 'summarybar',
            summarybar.summarybar,
            aggregate, fa_cmap
        )

    # check for an error when project was created, but don't override a message that was already sent in
    if not message:
        if "warning" in project:
            message = project["warning"]

    ## download & view statistics
    views = session_visit(request, project)
    if views is not None:
        # This version's own count is not the project's. Same rule as
        # downloads: every version counts its own from zero, and the project is
        # the sum over the chain.
        views = download_totals.chain_sum(collection_handle, project, 'views')
    # The project's downloads, not this version's. Every version keeps its own
    # count starting at zero, so the project's number is the sum over the chain
    # -- including the tombstones of versions that were deleted, whose
    # downloads still happened. On prod 2026-08-30 the head of a multi-version
    # chain held 5,218 of the 7,466 downloads its chain had served.
    downloads = download_totals.total(
        download_totals.chain_totals(collection_handle, project)['project_downloads'])

    # DEBUG: Get delete and current flag values
    debug_delete_flag = project.get('delete', 'NOT SET')
    debug_current_flag = project.get('current', 'NOT SET')

    # Strip invalid classifications from sample_data regardless of cache path.
    # Features and Classifications_counted already contain the totals calculated
    # from every feature row. Do not recalculate either from Classifications,
    # which is intentionally a unique list used by search.
    _invalid_classes = {None, 'NA', 'None', 'Not Provided', ''}
    for item in sample_data:
        valid = [c for c in item.get('Classifications', []) if c not in _invalid_classes]
        item['Classifications'] = list(set(valid))
        item['Classifications_counted'] = [
            counted
            for counted in item.get('Classifications_counted', [])
            if re.sub(r' \(\d+\)$', '', str(counted)) not in _invalid_classes
        ]
        if not valid:
            item['Features'] = 0

    # Aggregate counts for the on-demand metadata summary popup. Cheap: the rows
    # are already in memory on every path above, and only per-category totals are
    # emitted, so the embedded payload stays small no matter how many samples the
    # project has.
    metadata_summary = summarize_project_metadata(project, page_rows)
    annotate_metadata_summary_search_links(metadata_summary, project)
    add_standardized_summary(metadata_summary, project)

    # Log total page generation time
    total_time = time.time() - t_total_start
    logging.info(f"[PERF] Total project_page processing for {project_name}: {total_time:.3f}s")

    may_tag_publication_versions = bool(getattr(getattr(request, 'user', None), 'is_staff', False))

    # "v8", or "v3 of 8" on an old version, in the header's facts line. Same
    # numbering as the API's version / version_count. The chain is the history
    # minus the tombstones of deleted versions; an ordinal can still exceed it
    # when a version in the middle was deleted, hence the max().
    version_number, version_count, _ = _version_fields(project, active_prev_versions)
    version_count = max(version_count, version_number)

    return render(request, "pages/project.html", {
        'project': project,
        'metadata_summary': metadata_summary,
        'sample_data': sample_data,
        'sample_table_rows': sample_table_rows(sample_data, samples),
        'gene_filter_universe': filter_universe(reference_genome, samples),
        'reference_genome': reference_genome,
        # Counted from the runs, as the home page's project table does.
        'sample_count': len(samples),
        'version_number': version_number,
        'version_count': version_count,
        'stackedbar_graph': stacked_bar_plot,
        'summarybar': pc_fig,
        'prev_versions': prev_versions,
        'may_tag_publication_versions': may_tag_publication_versions,
        'publication_link_to_offer': (publication_versions.link_to_offer(collection_handle, project)
                                      if may_tag_publication_versions else ''),
        'prev_versions_length': len(prev_versions),
        'active_prev_versions_length': len(active_prev_versions),
        'has_promotable_project_version': has_promotable_project_version,
        'views': views,
        'downloads': downloads,
        'is_project_member': is_project_member,  # Pass actual membership status for subscription UI
        'admin_viewing_private': admin_viewing_private,
        'proj_id': project_name,
        'viewing_old_project': viewing_old_project,
        # A version URL is only worth citing where a reader can open it: public
        # and hidden_public (the one shared with reviewers).  A private project's
        # link sends them to a login page.
        'version_url_citable': (not is_project_private(visibility)) or is_project_hidden_public(visibility),
        'old_version_may_edit': old_version_may_edit,
        'has_outdated_ac': has_outdated_ac,  # Strong warning: pre-v2 AmpliconClassifier results
        'ac_version_unidentified': ac_version_unidentified,  # Soft warning: AC version unknown
        'is_empty_project': is_empty_project,  # Pass this flag to the template
        'debug_delete_flag': debug_delete_flag,  # DEBUG: display delete flag
        'debug_current_flag': debug_current_flag,  # DEBUG: display current flag
        'visibility_display': format_visibility_for_display(project.get('private', True)),  # Formatted visibility
        # Superseded linkids render this same page; file it under the head.
        'CANONICAL_URL': project_canonical_url(collection_handle, project),
    })



def upload_file_to_s3(file_path_and_location_local, file_path_and_name_in_bucket,
                      on_upload_complete=None):
    """
    Upload a local file to S3.

    Args:
        file_path_and_location_local:  Local path of the file to upload.
        file_path_and_name_in_bucket:  Key suffix within the bucket (bucket_path is prepended).
        on_upload_complete:            Optional callable invoked as
                                       on_upload_complete(s3_uri, file_size_bytes) after a
                                       successful upload.  Errors in the callback are logged
                                       but do not propagate.
    """
    import os
    import threading

    session = boto3.Session(profile_name=settings.AWS_PROFILE_NAME)
    s3client = session.client('s3')

    file_size = os.path.getsize(file_path_and_location_local)
    full_s3_key = f'{settings.S3_DOWNLOADS_BUCKET_PATH}{file_path_and_name_in_bucket}'
    s3_uri = f's3://{settings.S3_DOWNLOADS_BUCKET}/{full_s3_key}'
    logging.info(f'==== XXX STARTING upload of {file_path_and_location_local} to '
                 f'{s3_uri} (size: {file_size} bytes)')

    transferred = {'bytes': 0}
    last_log = {'time': 0.0}
    lock = threading.Lock()

    def progress_callback(bytes_transferred):
        import time
        with lock:
            transferred['bytes'] += bytes_transferred
            now = time.monotonic()
            if now - last_log['time'] >= 30:
                last_log['time'] = now
                pct = (transferred['bytes'] / file_size * 100) if file_size else 0
                logging.info(
                    f'[S3 UPLOAD] {file_path_and_name_in_bucket}: '
                    f'{transferred["bytes"]}/{file_size} bytes ({pct:.1f}%)'
                )

    s3client.upload_file(
        f'{file_path_and_location_local}',
        settings.S3_DOWNLOADS_BUCKET,
        full_s3_key,
        Callback=progress_callback
    )
    logging.info('==== XXX uploaded to bucket')

    if on_upload_complete is not None:
        try:
            on_upload_complete(s3_uri, file_size)
        except Exception as cb_exc:
            logging.error(f'on_upload_complete callback failed for {s3_uri}: {cb_exc}')




def find_one(pattern, path):
    for root, dirs, files in os.walk(path):
        for name in files:
            if fnmatch.fnmatch(name, pattern):
                return os.path.join(root, name)

    return None


@download_gate
def project_download(request, project_name):
    # The largest single response the site can produce -- a whole-project
    # tarball, potentially hundreds of megabytes.
    project = get_one_project(project_name)
    if project is None:
        raise Http404(f"Project {project_name!r} not found")
    # Editing a project into a new version, and adding samples through the
    # API, fetch the old archive from this route with no session, only the
    # internal token (download_gate.is_internal_call).  Refusing that request
    # hands the aggregator a login page, and the new version fails: every edit
    # of a private project did, from v4.4.3 until this exemption.
    refusal = None if is_internal_call(request) else project_access_refusal(request, project)
    if refusal is not None:
        return refusal
    update_project_download_count(project, project_name)
    # get the 'real_project_name' since we might have gotten  here with either the name or the project id passed in
    try:
        real_project_name = project['project_name']
    except:
        real_project_name = ""

    project_data_path = f"tmp/{project_name}"

    if settings.USE_S3_DOWNLOADS:
        logging.debug("Download with USE_S3_DOWNLOADS True")
        if '_id' in project:
            project_linkid = project['_id']
        elif 'linkid' in project:
            project_linkid = project['linkid']
        else:
            logging.error("Could not create linkid for project!")
            message = f"Project {project_name} is unavailable or deleted."
            messages.error(request, message)
            return redirect(request.META['HTTP_REFERER'])

        s3_file_location = f'{settings.S3_DOWNLOADS_BUCKET_PATH}{project_linkid}/{project_linkid}.tar.gz'
        logging.info(f'==== XXX STARTING download for {s3_file_location} for project {real_project_name}')

        if not settings.AWS_PROFILE_NAME:
            settings.AWS_PROFILE_NAME = 'default'

        session = boto3.Session(profile_name=settings.AWS_PROFILE_NAME)
        s3client = session.client('s3')

        logging.info("BUCKET "+ settings.S3_DOWNLOADS_BUCKET)
        logging.info("FILELOC " + s3_file_location)
        logging.info("PROFILE " + settings.AWS_PROFILE_NAME)

        try:
            s3client.head_object(Bucket=settings.S3_DOWNLOADS_BUCKET, Key=s3_file_location)
        except botocore.exceptions.ClientError as e:
            if e.response['Error']['Code'] == "404":
                # The object does not exist.
                # so we need to get a local file from mongo and push that to S3
                logging.debug("===== XXX PROJECT FILE NOT IN S3 --  GET IT IN THERE")
                tar_id = project.get('tarfile')
                if not tar_id:
                    # Project has no samples yet (empty project) – nothing to download
                    logging.info(f"==== XXX project {project_name} has no tarfile yet (empty project), returning 404")
                    return HttpResponseNotFound('Project has no samples yet.')
                tar_file_wrapper = FileWrapper(fs_handle.get(ObjectId(tar_id)), blksize=32728)

                isExist = os.path.exists(f'{project_data_path}')
                if not isExist:
                    # Create a new directory because it does not exist
                    os.makedirs(f'{project_data_path}')

                output = open(f'{project_data_path}/{project_linkid}.tar.gz', "wb")
                for chunk in tar_file_wrapper:
                    output.write(chunk)
                output.close()
                # recreate the path without the {settings.S3_DOWNLOADS_BUCKET} which the upload_file_to_s3 adds as well
                s3_file_location_bucketless = f'{project_linkid}/{project_linkid}.tar.gz'
                upload_file_to_s3(f'{project_data_path}/{project_linkid}.tar.gz', s3_file_location_bucketless)
                logging.info('==== XXX upload to bucket complete, move on to get one time url')

            else:
                # Something else has gone wrong.
                raise
        else:
            # The object does exist.
            logging.debug('==== XXX found it in bucket, move on to get one time url')

        # we should have uploaded the file if it was not already there
        # get a one-time-use url and redirect the response
        expiration=600
        # good for seconds, can move this to settings later
        presigned_url = s3client.generate_presigned_url('get_object', Params = {'Bucket': settings.S3_DOWNLOADS_BUCKET, 'Key': s3_file_location}, ExpiresIn = expiration)
        return HttpResponseRedirect(presigned_url)

    ###### the following is used when S3 is not used for download
    chunk_size = 8192
    logging.info('==== XXX file DOES NOT EXIST must make it first and upload to S3 ')
    try:
        file_location = find_one('*.tar.gz', project_data_path)
        if file_location:
            source, filename = open(file_location, "rb"), file_location.split('/')[-1]
        elif project.get('tarfile'):
            # The extracted copy is scratch, and the temp-dir reaper removes
            # it; the archive itself is in GridFS, as the S3 branch above
            # already assumes when it fills the bucket.
            source, filename = fs_handle.get(ObjectId(project['tarfile'])), f"{project['_id']}.tar.gz"
        else:
            # Project has no samples yet (empty project) – nothing to download
            logging.info(f"==== XXX project {project_name} has no tarfile yet (empty project), returning 404")
            return HttpResponseNotFound('Project has no samples yet.')
        response = StreamingHttpResponse(FileWrapper(source, chunk_size))
        response['Content-Type'] = f'application/tar+gzip'
        response['Content-Disposition'] = f'attachment; filename={filename}'
        # clear_tmp()
        return response
    except:
        message = f"Project {project_name} is unavailable or deleted."
        messages.error(request, message)
        if 'HTTP_REFERER' in request.META:
            return redirect(request.META['HTTP_REFERER'])
        return HttpResponseNotFound(message)

    #except:
       # raise Http404()


@download_gate
def project_summary_download(request, project_name):
    """
    Download the project summary table as JSON or CSV format.
    This reads run.json from the filesystem where it was extracted during project creation.
    
    Query parameters:
        format: 'json' (default) or 'csv'
    """
    project = get_one_project(project_name)
    
    if not project:
        message = f"Project {project_name} not found."
        messages.error(request, message)
        return redirect(request.META.get('HTTP_REFERER', '/'))

    update_project_download_count(project, project_name)

    # Check if user has access to private project
    visibility = normalize_visibility_field(project.get('private', 'private'))
    if is_project_private(visibility) and not is_project_hidden_public(visibility) and not may_view_project(project, request):
        message = "You do not have permission to access this project."
        messages.error(request, message)
        return redirect(request.META.get('HTTP_REFERER', '/'))
    
    # Get the project linkid for the filesystem path
    if '_id' in project:
        project_id = str(project['_id'])
    elif 'linkid' in project:
        project_id = project['linkid']
    else:
        message = f"Could not determine project ID for {project_name}."
        messages.error(request, message)
        return redirect(request.META.get('HTTP_REFERER', '/'))
    
    # Path to run.json in filesystem
    run_json_path = f'tmp/{project_id}/results/run.json'
    
    if not os.path.exists(run_json_path):
        # Try to get run.json from GridFS (from the tarfile)
        logging.info(f"run.json not found at {run_json_path}, attempting to retrieve from GridFS or S3")
        
        try:
            import tarfile
            import tempfile
            
            # Ensure the directory exists
            os.makedirs(f'tmp/{project_id}/results', exist_ok=True)
            
            # First, try to get it from GridFS
            if 'tarfile' in project and project['tarfile']:
                try:
                    logging.info(f"Attempting to extract run.json from GridFS tarfile")
                    tar_id = project['tarfile']
                    
                    # Copy the archive to disk in chunks.  Reading it with
                    # .read() puts the whole tarball in memory as one bytes
                    # object, and these are project archives: HMF's is 2.05 GiB.
                    # That is what killed a prod worker on 2026-08-29 -- the
                    # kernel OOM-killed a gunicorn process holding 3.35 GiB
                    # against the container's 8 GiB cap, while serving this
                    # exact view for HMF.  The bytes are needed on disk, not in
                    # memory: the code below seeks around the archive
                    # (getnames(), then getmember()), which a streamed .tar.gz
                    # cannot do, so the temp file stays -- only the copy changes.
                    with tempfile.NamedTemporaryFile(delete=False, suffix='.tar.gz') as temp_tar:
                        temp_tar_path = temp_tar.name
                        shutil.copyfileobj(
                            fs_handle.get(ObjectId(tar_id)), temp_tar, 1024 * 1024)
                    
                    # Extract run.json from the tar file
                    with tarfile.open(temp_tar_path, 'r:gz') as tar:
                        # List all members to find run.json
                        member_names = tar.getnames()
                        logging.info(f"GridFS tar contains {len(member_names)} files")
                        run_json_members = [name for name in member_names if 'run.json' in name]
                        logging.info(f"Found run.json candidates in GridFS tar: {run_json_members}")
                        
                        try:
                            safe_extract_member(tar, 'results/run.json', f'tmp/{project_id}')
                            logging.info(f"Successfully extracted run.json from GridFS to {run_json_path}")
                        except KeyError:
                            logging.warning(f"'results/run.json' not found in GridFS tarfile. First 20 members: {member_names[:20]}")
                            # Try alternative path if run.json exists with different structure
                            if run_json_members:
                                logging.info(f"Attempting to extract alternative path: {run_json_members[0]}")
                                # Member name is attacker-influenced here: any name
                                # containing 'run.json' matches, including one that
                                # traverses out of tmp/{project_id}.
                                member = tar.getmember(run_json_members[0])
                                if not safe_extract_member(tar, member, f'tmp/{project_id}'):
                                    raise ValueError(
                                        f'Refused unsafe run.json member: {member.name}')
                                # Move to expected location if different
                                extracted_path = os.path.join(f'tmp/{project_id}', run_json_members[0])
                                if extracted_path != run_json_path:
                                    os.makedirs(os.path.dirname(run_json_path), exist_ok=True)
                                    shutil.move(extracted_path, run_json_path)
                                    logging.info(f"Moved {extracted_path} to {run_json_path}")
                    
                    # Clean up temp tar file
                    os.remove(temp_tar_path)
                    
                except Exception as e:
                    logging.warning(f"Failed to extract run.json from GridFS: {e}")
            
            # If still not found and S3 is enabled, try S3
            if not os.path.exists(run_json_path) and settings.USE_S3_DOWNLOADS:
                temp_tar_path = None
                try:
                    logging.info(f"Attempting to download run.json from S3")
                    
                    # Determine project linkid
                    project_linkid = project.get('linkid', str(project['_id']))
                    s3_file_location = f'{settings.S3_DOWNLOADS_BUCKET_PATH}{project_linkid}/{project_linkid}.tar.gz'
                    
                    if not settings.AWS_PROFILE_NAME:
                        settings.AWS_PROFILE_NAME = 'default'
                    
                    session = boto3.Session(profile_name=settings.AWS_PROFILE_NAME)
                    s3client = session.client('s3')
                    
                    # Check if file exists in S3
                    s3client.head_object(Bucket=settings.S3_DOWNLOADS_BUCKET, Key=s3_file_location)
                    logging.info(f"Downloading tar file from S3: s3://{settings.S3_DOWNLOADS_BUCKET}/{s3_file_location}")
                    
                    # Download tar file to temp location
                    with tempfile.NamedTemporaryFile(delete=False, suffix='.tar.gz') as temp_tar:
                        temp_tar_path = temp_tar.name
                        s3client.download_file(settings.S3_DOWNLOADS_BUCKET, s3_file_location, temp_tar_path)
                    
                    logging.info(f"Downloaded tar to {temp_tar_path}, size: {os.path.getsize(temp_tar_path)} bytes")
                    
                    # Extract run.json from the tar file
                    with tarfile.open(temp_tar_path, 'r:gz') as tar:
                        # List all members to find run.json
                        member_names = tar.getnames()
                        logging.info(f"S3 tar contains {len(member_names)} files")
                        run_json_members = [name for name in member_names if 'run.json' in name]
                        logging.info(f"Found run.json candidates in S3 tar: {run_json_members}")
                        
                        extracted = False
                        try:
                            safe_extract_member(tar, 'results/run.json', f'tmp/{project_id}')
                            logging.info(f"Successfully extracted run.json from S3 to {run_json_path}")
                            extracted = True
                        except KeyError:
                            logging.warning(f"'results/run.json' not found in S3 tarfile. First 20 members: {member_names[:20]}")
                            # Try alternative path if run.json exists with different structure
                            if run_json_members:
                                logging.info(f"Attempting to extract alternative path: {run_json_members[0]}")
                                # Member name is attacker-influenced here: any name
                                # containing 'run.json' matches, including one that
                                # traverses out of tmp/{project_id}.
                                member = tar.getmember(run_json_members[0])
                                if not safe_extract_member(tar, member, f'tmp/{project_id}'):
                                    raise ValueError(
                                        f'Refused unsafe run.json member: {member.name}')
                                # Move to expected location if different
                                extracted_path = os.path.join(f'tmp/{project_id}', run_json_members[0])
                                if extracted_path != run_json_path:
                                    os.makedirs(os.path.dirname(run_json_path), exist_ok=True)
                                    shutil.move(extracted_path, run_json_path)
                                    logging.info(f"Moved {extracted_path} to {run_json_path}")
                                extracted = True
                        
                        if not extracted:
                            # Keep temp file for debugging
                            logging.error(f"Could not extract run.json. Temp tar file preserved at: {temp_tar_path}")
                            temp_tar_path = None  # Don't delete it
                    
                    # Clean up temp tar file only if extraction was successful
                    if temp_tar_path and os.path.exists(temp_tar_path):
                        os.remove(temp_tar_path)
                        logging.info("Cleaned up temporary tar file")
                    
                except botocore.exceptions.ClientError as e:
                    logging.warning(f"Failed to download run.json from S3: {e}")
                    if temp_tar_path and os.path.exists(temp_tar_path):
                        os.remove(temp_tar_path)
                except Exception as e:
                    logging.error(f"Error extracting run.json from S3: {e}")
                    if temp_tar_path and os.path.exists(temp_tar_path):
                        logging.error(f"Temp tar file preserved at: {temp_tar_path}")
            
        except Exception as e:
            logging.error(f"Error attempting to retrieve run.json: {e}")
    
    # Final check if run.json exists
    if not os.path.exists(run_json_path):
        message = f"Summary data file not found for project {project_name}."
        messages.error(request, message)
        return redirect(request.META.get('HTTP_REFERER', '/'))
    
    # Get the requested format (default to json)
    output_format = request.GET.get('format', 'json').lower()
    
    try:
        with open(run_json_path, 'r') as run_json_file:
            # A stored archive's run.json can hold NaN, which is not JSON.
            run_json_data = json.load(run_json_file, parse_constant=nan_to_none)
        
        # Ensure sample names are strings when extracting runs data
        run_key = project_samples.RUN_FILE_KEY
        if run_key in run_json_data:
            runs_data = {str(sample_name): features for sample_name, features in run_json_data[run_key].items()}
            run_json_data[run_key] = runs_data
        
        # Get the project name for the filename
        real_project_name = project.get('project_name', project_name)
        safe_filename = real_project_name.replace(' ', '_').replace('/', '_')
        
        if output_format == 'csv':
            # Convert run.json to CSV format
            csv_content = convert_runs_to_csv(run_json_data.get(run_key, {}))
            
            response = HttpResponse(
                csv_content,
                content_type='text/csv'
            )
            response['Content-Disposition'] = f'attachment; filename="{safe_filename}_summary.csv"'
        else:
            # Return JSON format
            response = HttpResponse(
                json.dumps(run_json_data, indent=2),
                content_type='application/json'
            )
            response['Content-Disposition'] = f'attachment; filename="{safe_filename}_run.json"'
        
        return response
        
    except Exception as e:
        logging.error(f"Error reading run.json for project {project_name}: {str(e)}")
        message = f"Error retrieving summary data for project {project_name}."
        messages.error(request, message)
        return redirect(request.META.get('HTTP_REFERER', '/'))


def _standardized_prefix(taken):
    """``std_``, or ``amprepo_std_`` when an uploaded column already has one of the names."""
    if taken & set(harmonized_display.export_columns('std_')):
        return 'amprepo_std_'
    return 'std_'


def standardized_export(project_id, sample_meta, taken):
    """``(columns, {sample name: {column: cell}})``: the standardized columns of the metadata TSV.

    Appended after every uploaded column, which keep their names, order and
    values. Prefixed ``std_``; should the sheet already have a column of one
    of those names, the prefix becomes ``amprepo_std_`` so that no uploaded
    column is overwritten. No columns at all for a project the index holds no
    standardized values for (a superseded version, say), so its file is what it
    was before. A failure costs the columns, never the download.
    """
    try:
        records = project_harmonized_records(project_id, [field for field, _ in harmonized_display.FIELDS])
    except Exception:
        logging.exception('standardized values for the metadata download of %s', project_id)
        return [], {}
    if not records or not any(name in records for name in sample_meta):
        return [], {}
    prefix = _standardized_prefix(taken)
    columns = harmonized_display.export_columns(prefix)
    cells = {name: harmonized_display.export_cells(records[name], prefix)
             for name in sample_meta if name in records}
    return columns, cells


@download_gate
def project_metadata_download(request, project_name):
    """
    Download all sample metadata for a project as a TSV spreadsheet.
    One row per unique sample.  Column priority (highest wins):
      1. extra_metadata_from_csv  (user-supplied CSV overrides everything)
      2. MongoDB top-level fields  (Sample_type, Tissue_of_origin, Cancer_type)
      3. Sample_metadata_JSON      (GridFS blob: sample_description, sample_source, etc.)
    Fixed columns appear first; any additional keys are appended sorted. The
    standardized values follow as ``std_`` columns (standardized_export).
    """
    import csv
    import io

    project = get_one_project(project_name)
    if not project:
        messages.error(request, f"Project {project_name} not found.")
        return redirect(request.META.get('HTTP_REFERER', '/'))

    # Access control
    visibility = normalize_visibility_field(project.get('private', 'private'))
    if is_project_private(visibility) and not is_project_hidden_public(visibility) \
            and not may_view_project(project, request):
        messages.error(request, "You do not have permission to access this project.")
        return redirect(request.META.get('HTTP_REFERER', '/'))

    runs = project_samples.rows(project)

    # Fields to promote to the front of the TSV (in order)
    FIXED_COLS = [
        'sample_name', 'sample_type', 'tissue_of_origin', 'cancer_type',
        'sample_description', 'sample_source', 'reference_genome',
        'number_of_AA_amplicons', 'number_of_AA_features',
    ]

    sample_meta = {}
    for _sample_key, feature_list in runs.items():
        for feature in feature_list:
            sample_name = str(feature.get('Sample_name', '')).strip()
            if not sample_name:
                continue
            if sample_name in sample_meta:
                # Already have core fields; still merge any new extra_metadata keys
                for k, v in feature.get('extra_metadata_from_csv', {}).items():
                    sample_meta[sample_name].setdefault(k, v)
                continue

            # ── Layer 1: GridFS Sample_metadata_JSON (base layer) ──────────────
            meta = {}
            metadata_id = feature.get('Sample_metadata_JSON')
            if metadata_id and metadata_id not in ('Not Provided', '', None):
                try:
                    raw = fs_handle.get(ObjectId(str(metadata_id))).read()
                    json_meta = json.loads(raw.decode('utf-8'))
                    for k, v in json_meta.items():
                        meta[k] = '' if v is None else v
                except Exception as e:
                    logging.warning(f"Could not read Sample_metadata_JSON for {sample_name}: {e}")

            # ── Layer 2: MongoDB top-level fields (override if non-empty) ──────
            meta['sample_name'] = sample_name
            for mongo_key, tsv_key in (
                ('Sample_type',      'sample_type'),
                ('Tissue_of_origin', 'tissue_of_origin'),
                ('Cancer_type',      'cancer_type'),
            ):
                val = feature.get(mongo_key) or ''
                if val:
                    meta[tsv_key] = val
                else:
                    meta.setdefault(tsv_key, '')

            # ── Layer 3: extra_metadata_from_csv (highest priority) ────────────
            for k, v in feature.get('extra_metadata_from_csv', {}).items():
                meta[k] = v

            sample_meta[sample_name] = meta

    if not sample_meta:
        messages.error(request, "No sample metadata found for this project.")
        return redirect(request.META.get('HTTP_REFERER', '/'))

    # Build column order: fixed columns first, then any remaining keys sorted
    extra_cols = sorted(
        k for k in {k for m in sample_meta.values() for k in m}
        if k not in FIXED_COLS
    )
    all_cols = FIXED_COLS + extra_cols
    standard_cols, standard = standardized_export(project.get('_id'), sample_meta, set(all_cols))

    # Write TSV to an in-memory buffer
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=all_cols + standard_cols, delimiter='\t',
                            extrasaction='ignore', lineterminator='\n')
    writer.writeheader()
    for sample_name, meta in sample_meta.items():
        # Fill any fixed columns that didn't appear in this sample's data
        row = {col: meta.get(col, '') for col in all_cols}
        if standard_cols:
            row.update(standard.get(sample_name) or dict.fromkeys(standard_cols, ''))
        writer.writerow(row)

    safe_name = project.get('project_name', project_name).replace(' ', '_').replace('/', '_')
    response = HttpResponse(output.getvalue(), content_type='text/tab-separated-values')
    response['Content-Disposition'] = f'attachment; filename="{safe_name}_metadata.tsv"'
    return response


@download_gate
def project_sheet_download(request, project_name):
    """The project's metadata sheet as stored: the file to edit and upload back.

    Only what sheets put there -- ``sample_name``, the identity columns and
    every uploaded column -- with each cell as stored. Uploaded back unedited on
    the edit page it changes nothing (docs/metadata-sheet-contract.md §5.1),
    which the full metadata TSV cannot promise: that one adds the analysis's own
    values and the standardized ones.
    """
    import csv
    import io

    project = get_one_project(project_name)
    if not project:
        raise Http404("Project not found")
    refusal = project_access_refusal(request, project)
    if refusal is not None:
        return refusal
    stored = get_extra_metadata_from_project(project)
    if not stored:
        raise Http404("No metadata sheet has been uploaded for this project")
    identity = ['sample_name'] + [c for c in ('original_sample_name', 'sample_name_alias')
                                  if any(c in m for m in stored.values())]
    columns = list(identity)
    for metadata in stored.values():
        for key in metadata:
            if key not in columns and str(key).lower() not in identity:
                columns.append(key)
    output = io.StringIO()
    writer = csv.writer(output, delimiter='\t', lineterminator='\n')
    writer.writerow(columns)
    for name, metadata in stored.items():
        cells = {'sample_name': name, **metadata}
        # NaN is how older uploads stored a blank cell: written blank, so the
        # sheet reads as it was uploaded.
        writer.writerow([str(cells.get(c)) if _has_metadata_value(cells.get(c)) else '' for c in columns])
    safe_name = project.get('project_name', project_name).replace(' ', '_').replace('/', '_')
    response = HttpResponse(output.getvalue(), content_type='text/tab-separated-values')
    response['Content-Disposition'] = f'attachment; filename="{safe_name}_sheet.tsv"'
    return response


def metadata_sheet_template(request):
    """A sheet with the standard columns as its header row (docs/metadata-sheet-contract.md §4.3)."""
    response = HttpResponse('\t'.join(harmonized_sheet.template_header()) + '\n',
                            content_type='text/tab-separated-values')
    response['Content-Disposition'] = 'attachment; filename="amplicon_repository_metadata_template.tsv"'
    return response


# The most rows the upload-time check reads; a larger sheet is checked with
# scripts/diagnostics/check_metadata_sheet.py instead.
SHEET_CHECK_MAX_ROWS = 100000


def metadata_sheet_check(request):
    """The upload preview's check: ``POST {headers, rows}`` -> how the site will read the sheet.

    *rows* carry only the columns the site reads (the page filters them with
    ``harmonize.sheet.READ_COLUMNS``); *headers* is every column of the sheet.
    Signed-in users only, as uploads are. Nothing is stored.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST only'}, status=405)
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Sign in to check a sheet.'}, status=403)
    try:
        body = json.loads(request.body)
        headers = [str(h) for h in body.get('headers') or []]
        rows = body.get('rows') or []
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError('rows must be a list of objects')
    except (ValueError, TypeError, AttributeError) as e:
        return JsonResponse({'error': f'Unreadable request: {e}'}, status=400)
    if len(rows) > SHEET_CHECK_MAX_ROWS:
        return JsonResponse({'error': f'The sheet has more than {SHEET_CHECK_MAX_ROWS:,} rows, '
                                      'too many to check here.'}, status=413)
    from .feature_index import harmonization_resolver
    report = harmonized_sheet.check(rows, harmonization_resolver(), headers=headers)
    return JsonResponse(report)


def update_project_download_count(project, project_name):
    """Record one download against the version that served it.

    Two records, and they are not duplicates: the per-date dict says which
    version and which day, the int is that version's running total. Both are
    per version and both start at zero on a new version, which is what lets the
    project's number be a sum across the chain rather than a reconciliation.

    Written with $inc rather than by reading the dict, adding one and writing it
    back. The read-modify-write this replaces lost a download whenever two
    arrived for the same project between the read and the write -- and the
    downloads that matter most are the ones that arrive in bursts.
    """
    query = {'_id': ObjectId(project_name)}
    today = get_date_short()

    stored = project.get('project_downloads')
    if stored is not None and not isinstance(stored, dict):
        # Pre-dating the per-date form: a bare int, whose date is unknown. It
        # is moved under today's key rather than discarded, and $inc takes over
        # from the next download onwards.
        collection_handle.update_one(
            query, {'$set': {'project_downloads': {today: as_download_count(stored) + 1}}})
    else:
        collection_handle.update_one(query, {'$inc': {f'project_downloads.{today}': 1}})

    increment_download(project)


def as_download_count(value):
    """A stored counter as an int; anything else counts as no downloads."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def convert_runs_to_csv(runs):
    """
    Convert the runs dictionary from run.json into CSV format.
    Each row represents a feature, with sample name included.
    """
    import csv
    import io
    
    if not runs:
        return ""
    
    # Columns to exclude (file and directory paths)
    exclude_columns = {
        "AA PDF file", "AA PNG file", "AA directory", "AA summary file",
        "CNV BED file", "Feature BED file", "Run metadata JSON",
        "Sample metadata JSON", "cnvkit directory"
    }
    
    # Collect all features and determine all unique column names
    all_features = []
    all_columns = set()
    
    for sample_name, features in runs.items():
        for feature in features:
            all_columns.update(feature.keys())
            all_features.append(feature)
    
    # Remove excluded columns
    all_columns -= exclude_columns
    
    # Define preferred column order (most important columns first)
    ordered_columns = ['Feature ID', 'Sample name', 'AA amplicon number', 'Classification', 'Oncogenes']
    
    
    # Sort remaining columns alphabetically
    remaining_columns = sorted(list(all_columns - set(ordered_columns)))
    
    # Final column order
    columns = [col for col in ordered_columns if col in all_columns] + remaining_columns
    
    # Create CSV content
    output = io.StringIO()
    writer = csv.writer(output)
    
    # Write header
    writer.writerow(columns)
    
    # Write data rows
    for feature in all_features:
        row = []
        for col in columns:
            val = feature.get(col, '')
            # Handle list values (like Oncogenes)
            if isinstance(val, list):
                val = '; '.join(str(v) for v in val if v)
            elif val is None:
                val = ''
            row.append(str(val))
        writer.writerow(row)
    
    return output.getvalue()


def igv_features_creation(locations):
    """
    Locations should look like: ["'chr11:56595156-58875237'", " 'chr11:66684707-68055335'", " 'chr11:69975662-70290667'"]

    """
    features = []

    ## for locuses, the structure should be like this:
        ## each key is a chromosome
        ## each value is a constructed focal range, including chr_num, chr_min, chr_max
    locuses = {}
    unparsed = []
    for location in locations:
        if not location:
            continue
        parsed = location.replace(":", ",").replace("'", "").replace("-", ",").replace(" ", '').split(",")
        # A Location need not be a range at all.  The aggregator writes
        # sentinels such as 'Interval file not found' into this field, and that
        # splits to a single element, so parsed[1] raised IndexError and 500'd
        # the whole sample page.  Guarding the plot's copy of this problem was
        # not enough: fixing sample_plot.py alone only moved the 500 here.
        if len(parsed) < 3:
            unparsed.append(location)
            continue
        try:
            chrom = parsed[0]
            start = int(parsed[1])
            end = int(parsed[2])
        except ValueError:
            unparsed.append(location)
            continue
        features.append({
            'chr':chrom,
            'start':start,
            'end':end,
        })
        if chrom in locuses:
            if start < locuses[chrom]['min']:
                locuses[chrom]['min'] = start
            if end > locuses[chrom]['max']:
                locuses[chrom]['max'] = end
        else:
            locuses[chrom] = {
                'min':start,
                'max':end,

                }

    if unparsed:
        logging.warning('igv_features_creation: skipped unparseable location(s) %r', unparsed)

    ## reconstruct locuses
    for key in locuses.keys():
        chr_min = int(locuses[key]['min'])
        chr_max = int(locuses[key]['max'])
        chr_num = key.replace('chr', '')
        locuses[key] = f"{chr_num}:{(int(chr_min)):,}-{(int(chr_max)):,}"

    return features, locuses


def get_sample_metadata(sample_data):
    """A sample's metadata: its GridFS JSON, overlaid with the CSV extras.

    The sample page's table, the sample zip and the metadata download all read
    this, so they agree. Many samples carry 'Not Provided' instead of a JSON id
    (7,838 of 15,707 live samples on caper-dev, 2026-10-16); they get the
    extras alone, or an empty dict.
    """
    sample_metadata_id = sample_data[0].get('Sample_metadata_JSON')
    sample_metadata = defaultdict(str)
    if sample_metadata_id not in _MISSING_FILE_SENTINELS:
        try:
            raw = fs_handle.get(ObjectId(sample_metadata_id)).read()
            sample_metadata = json.loads(raw.decode())
        except Exception as e:
            logging.warning(f"Could not read Sample_metadata_JSON {sample_metadata_id!r}: {e}")
    try:
        # Add metadata from the `extra_metadata_from_csv` field
        sample_metadata.update(sample_metadata_of(sample_data) or {})
    except Exception as e:
        logging.exception(e)
        #sample_metadata = defaultdict(str)

    return sample_metadata

def sample_metadata_json(sample_metadata):
    """Serialise sample metadata as strict JSON.

    The CSV extras come through pandas, so an empty cell is a float NaN, which
    json.dumps writes as a bare NaN -- valid Python, invalid JSON, refused by
    JSON.parse and jq. A missing value is written as null instead.
    """
    clean = {k: None if isinstance(v, float) and v != v else v
             for k, v in sample_metadata.items()}
    return json.dumps(clean, indent=2, allow_nan=False)

@download_gate
def sample_metadata_download(request, project_name, sample_name):
    # get_one_sample_rows() instead of get_one_sample(): this route renders no
    # prev/next navigation, so the whole-project sample-name index that
    # get_one_sample() builds is pure waste here.  It measured ~1.4s per request
    # to return ~1KB of JSON, and made up 35% of the crawl that wedged the site
    # on 2026-08-09.
    project, sample_data = get_one_sample_rows(project_name, sample_name)
    if project is None or not sample_data:
        raise Http404("Sample not found")
    refusal = project_access_refusal(request, project)
    if refusal is not None:
        return refusal
    sample_metadata = get_sample_metadata(sample_data)
    if not sample_metadata:
        # The page hides the button in this case; this answers a direct link.
        raise Http404("No metadata recorded for this sample")
    # The standardized values follow, keyed as the project TSV's columns are, so
    # one script reads both files. A failure costs these keys, never the file.
    try:
        records = sample_harmonized_records(project['_id'], sample_name)
    except Exception:
        logging.exception('standardized values for the sample metadata download of %s', sample_name)
        records = None
    if records:
        prefix = _standardized_prefix(set(sample_metadata))
        sample_metadata = {**sample_metadata, **harmonized_display.export_cells(records, prefix)}
    response = HttpResponse(sample_metadata_json(sample_metadata).encode('utf-8'),
                            content_type='application/json')
    response['Content-Disposition'] = f'attachment; filename={sample_name}.json'
    return response

def download_verify(request):
    """Human-verification challenge shown before an anonymous download.

    Reached only by redirect from a @download_gate view, which stores the
    original path in the session.  A solved challenge grants a time-boxed pass
    covering every gated route, so a visitor collecting several files answers
    once rather than once per file.  See caper/download_gate.py.
    """
    target = request.session.get('download_next') or '/'
    # Never bounce off-site, whatever ended up in the session.
    if not target.startswith('/') or target.startswith('//'):
        target = '/'

    def _resume():
        """Where to send the visitor once they are allowed through.

        Sending them straight to the file leaves them stranded here: a
        Content-Disposition attachment downloads without navigating, so the
        challenge page stays on screen.  Go back to the page they came from and
        let it fetch the file, falling back to the file itself when there is no
        trustworthy page to return to.
        """
        origin = request.session.get('download_origin')
        if origin and is_download_path(target):
            joiner = '&' if '?' in origin else '?'
            return f'{origin}{joiner}auto_download={quote(target, safe="")}'
        return target

    if may_download(request):
        return redirect(_resume())

    if request.method == 'POST':
        form = DownloadCaptchaForm(request.POST)
        if form.is_valid():
            grant_download_pass(request)
            destination = _resume()
            request.session.pop('download_next', None)
            request.session.pop('download_origin', None)
            return redirect(destination)
    else:
        form = DownloadCaptchaForm()

    return render(request, 'pages/download_verify.html', {
        'form': form,
        'target': target,
        'pass_duration': pass_duration_label(),
    })


def sample_standardized_rows(project_id, sample_name):
    """``(rows, not stated)`` of the sample's standardized values for its page; empty on any failure.

    One indexed point read. Who decided a value is left out, as in the API.
    A failure costs the section, never the page: the uploaded metadata is
    shown either way.
    """
    try:
        records = harmonized_query.public_records(sample_harmonized_records(project_id, sample_name))
        return harmonized_display.sample_rows(records) if records else ([], [])
    except Exception:
        logging.exception('standardized values for %s/%s', project_id, sample_name)
        return [], []


# @cache_page(600) # 10 minutes
def sample_page(request, project_name, sample_name):
    import time
    t_total_start = time.time()
    
    logging.info(f"[PERF] Loading sample page for {sample_name}")
    
    t1 = time.time()
    project, sample_data, prev_sample, next_sample = get_one_sample(project_name, sample_name)
    logging.info(f"[PERF] get_one_sample took {time.time() - t1:.3f}s")
    # Same as edit_project_page: the resolver returning nothing is a 404, not
    # a crash. A sample URL under a soft-deleted project reached here.
    if project is None:
        raise Http404("Project not found")
    project_linkid = project['_id']
    
    # Handle access control based on visibility
    visibility = normalize_visibility_field(project.get('private', 'private'))
    if is_project_private(visibility) and not may_view_project(project, request):
        # For private and hidden_public projects, members can view
        # For private, non-members must login
        if not is_project_hidden_public(visibility):
            return no_access_response(request)

    # Extract sample names from prev_sample and next_sample
    prev_sample_name = None
    if prev_sample and len(prev_sample) > 0:
        prev_sample_name = prev_sample[0].get('Sample_name')
    
    next_sample_name = None
    if next_sample and len(next_sample) > 0:
        next_sample_name = next_sample[0].get('Sample_name')

    if sample_data is None:
        raise Http404(f"Sample {sample_name!r} not found in project {project_name!r}")

    sample_metadata = get_sample_metadata(sample_data)
    reference_genome = reference_genome_from_sample(sample_data)
    sample_data_processed = preprocess_sample_data(replace_space_to_underscore(sample_data))
    filter_plots = not request.GET.get('display_all_chr')
    all_locuses = []
    igv_tracks = []
    download_png = []
    reference_version = []

    # Check if ec3D visualization is available
    ec3d_available = check_ec3d_available(project['project_name'], sample_name)

    # Filter out features with no valid amplicon number for the table; pass full data to plot
    # (sample_plot handles null AA_amplicon_number internally via dropna)
    sample_data_for_table = [f for f in sample_data_processed if f.get('AA_amplicon_number') is not None]

    t_plot_start = time.time()
    plot = sample_plot.plot(db_handle, sample_data_processed, sample_name, project_name, filter_plots=filter_plots)
    logging.info(f"[PERF] Plot generation in view took {time.time() - t_plot_start:.3f}s")

    if sample_data_for_table:
        for feature in sample_data_for_table:
            reference_version.append(feature['Reference_version'])
            download_png.append({
                'aa_amplicon_number': feature['AA_amplicon_number'],
                'download_link': f"//{request.get_host()}/project/{project_linkid}/sample/{sample_name}/feature/{feature['Feature_ID']}/download/png/{feature['AA_PNG_file']}".replace(" ", "_")
            })

            roi_features, locus = igv_features_creation(feature['Location'])
            all_locuses.append(locus)
            # print("Converted location list {} to IGV formatted string {}".format(str(feature['Location']), locus))
            track = {
                'name': feature['Feature_ID'],
                # 'type': "seg",
                # 'url' : f"http://{request.get_host()}/project/{project_linkid}/sample/{sample_name}/feature/{feature['Feature_ID']}/download/{feature['Feature_BED_file']}".replace(" ", "%"),
                # 'indexed':False,
                'color': "rgba(94,255,1,0.25)",
                'features': roi_features,
            }

            igv_tracks.append(track)

            ## use safe encoding
            ## when we embed the django template, we can separate filters, and there's one that's "safe", and will
            ## have the IGV button in the features table
            ## https://docs.djangoproject.com/en/4.1/ref/templates/builtins/#safe
    # Get ecDNA_context dictionary from project, default to empty dict if not present
    ecDNA_context = project.get('ecDNA_context', {})

    standardized, not_stated = sample_standardized_rows(project_linkid, sample_name)
    unknown_known, unknown_features = unknown_features_by_parent(project, sample_name)
    # Regions neighbor ecDNA and BFB only, so "not recorded" is said only where
    # the sample has one of those.
    has_parent_class = any(any(c in str(f.get('Classification') or '') for c in ('ecDNA', 'BFB'))
                           for f in sample_data_for_table)

    # Log total page generation time
    total_time = time.time() - t_total_start
    logging.info(f"[PERF] Total sample_page processing for {sample_name}: {total_time:.3f}s")

    return render(request, "pages/sample.html",
                  {'project': project,
                   'project_name': project_name,
                   'project_linkid': project_linkid,
                   'sample_data': sample_data_for_table,
                   'sample_metadata': dict(sample_metadata),
                   'reference_genome': reference_genome,
                   'sample_name': sample_name,
                   'prev_sample': prev_sample_name,
                   'next_sample': next_sample_name,
                   'graph': plot,
                   'igv_tracks': json.dumps(igv_tracks),
                   'locuses': json.dumps(all_locuses),
                   'download_links': json.dumps(download_png),
                   'reference_versions': json.dumps(reference_version),
                   'ec3d_available': ec3d_available,  # New context variable
                   'ecDNA_context': ecDNA_context,  # Add ecDNA_context dictionary
                   'standardized': standardized,
                   'standardized_not_stated': not_stated,
                   'unknown_features': unknown_features,
                   'unknown_features_not_recorded': not unknown_known and has_parent_class,
                   'CANONICAL_URL': sample_canonical_url(collection_handle, project, sample_name),
        }
    )

# Custom JSON encoder to handle any remaining ObjectId
class JSONEncoder(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, ObjectId):
            return str(o)
        return super().default(o)


def _remove_file(path):
    """Remove a file if it is there, logging rather than raising on failure."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception as e:
        logging.error(f"Failed to clean up file {path}: {e}")


def _remove_tree(path):
    """Remove a directory tree if it is there, logging rather than raising."""
    try:
        if os.path.exists(path):
            shutil.rmtree(path)
            logging.debug(f"Cleaned up temporary directory: {path}")
    except Exception as e:
        logging.error(f"Failed to clean up directory {path}: {e}")


class ZipFileResponse(FileResponse):
    """A FileResponse that deletes the file it streamed once it is done with it.

    The archive cannot be removed before returning the response the way it was
    under HttpResponse, because nothing has been sent yet at that point.  close()
    is called by the WSGI server once the body has been iterated, and also when a
    client disconnects part way through, so this covers both.
    """

    def __init__(self, *args, cleanup_paths=(), **kwargs):
        self._cleanup_paths = list(cleanup_paths)
        super().__init__(*args, **kwargs)

    def close(self):
        try:
            super().close()
        finally:
            for path in self._cleanup_paths:
                _remove_file(path)


def create_zip_response(zip_source_dir, filename):
    """
    Create a zip file from a directory and return it as an HTTP response.
    Cleans up both the zip file and the source directory.

    Args:
        zip_source_dir: Directory to zip
        filename: Name of the zip file (without .zip extension)

    Returns:
        HttpResponse with the zip file
    """
    logging.debug("Creating sample download zip file from directory " + zip_source_dir)
    zip_path = f"{filename}.zip"

    try:
        # Create the zip archive
        shutil.make_archive(filename, 'zip', zip_source_dir)

        # The archive is written; the directory it was built from is dead weight
        # from here on, so drop it now rather than after the response has been
        # streamed.  On a whole-project download that is several GB of disk
        # returned while the client is still receiving.
        _remove_tree(zip_source_dir)

        # FileResponse streams the archive in fixed-size blocks.  HttpResponse
        # does not stream: it consumes the file object, and a binary file
        # iterates by *line*, so a multi-GB archive was split on whatever 0x0a
        # bytes it happened to contain, held as a list of chunks, and then
        # joined -- both copies alive at once.  Measured on dev 2026-09-06 that
        # cost ~1.8x the archive: a 2.66 GB download peaked at 6,675 MB of
        # container anonymous memory against a 1,862 MB baseline.
        response = ZipFileResponse(open(zip_path, 'rb'), cleanup_paths=[zip_path])
        response['Content-Type'] = 'application/x-zip-compressed'
        response['Content-Disposition'] = f'attachment; filename={filename}.zip'
        return response

    except Exception:
        # Nothing will stream, so the archive is cleaned up here instead.
        _remove_file(zip_path)
        _remove_tree(zip_source_dir)
        raise


def record_sample_downloads(project, count=1):
    """Add ``count`` to today's entry in the project's sample_downloads counter.

    This used to run at the top of process_sample_data(), which meant a batch
    download paid one write per sample.  DocumentDB rewrites the whole document
    for any update, so what this costs is set by the size of the project, not
    the size of the field: measured on dev 2026-09-06 it took 537ms against
    HMF's 12.62 MB document and 10.7ms against a 0.07 MB one.  Per sample that
    was 90% of process_sample_data()'s time under cProfile, and 2,281s of the
    time to gather all 4,170 samples of HMF.

    ``project`` is mutated as well as written, so a caller holding one project
    document across several calls accumulates rather than overwrites.
    """
    # Track downloads
    if check_if_db_field_exists(project, 'sample_downloads'):
        sample_download_data = project['sample_downloads']
        if isinstance(sample_download_data, int):
            # Legacy whole-project integer: migrate it under today's date.  The
            # migration branch used not to count the download that triggered it,
            # which is invisible at one download per call but would have lost a
            # whole batch.  3 of 243 production project documents still hold an
            # int here (measured 2026-09-06), so this corrects at most three
            # counters by one.
            temp_data = sample_download_data
            sample_download_data = dict()
            sample_download_data[get_date_short()] = temp_data + count
        elif get_date_short() in sample_download_data:
            sample_download_data[get_date_short()] += count
        else:
            sample_download_data[get_date_short()] = count
    else:
        sample_download_data = dict()
        sample_download_data[get_date_short()] = count

    project['sample_downloads'] = sample_download_data
    query = {'_id': ObjectId(project['_id'])}
    new_val = {"$set": {'sample_downloads': sample_download_data}}
    collection_handle.update_one(query, new_val)


def process_sample_data(project, sample_name, sample_data, output_dir=None,
                        record_download=True):
    """
    Process sample data and save it to the specified directory or a temporary directory.

    Args:
        project: The project containing the sample
        sample_name: Name of the sample
        sample_data: Sample data to process
        output_dir: Directory to save processed data (or None for a temp directory)
        record_download: Whether to bump the project's sample_downloads counter.
            Batch downloads pass False and call record_sample_downloads() once
            for the whole project instead -- see that function.

    Returns:
        tuple: (sample_data_path, updated_data) where
            sample_data_path is the directory containing the processed sample data
            updated_data is the processed feature data
    """
    if record_download:
        record_sample_downloads(project)

    # Create directory for files
    if output_dir is None:
        # For single sample download, use default path
        sample_data_path = f"tmp/{project['_id']}/{sample_name}"
    else:
        # For batch download, use provided path
        sample_data_path = output_dir

    os.makedirs(sample_data_path, exist_ok=True)

    # Create new specialized directories
    bed_files_dir = f"{sample_data_path}/{sample_name}_classification_bed_files"
    sashimi_plots_dir = f"{sample_data_path}/{sample_name}_sashimi_plots"

    os.makedirs(bed_files_dir, exist_ok=True)
    os.makedirs(sashimi_plots_dir, exist_ok=True)

    # Get and save sample metadata
    try:
        sample_metadata = get_sample_metadata(sample_data)
        with open(f'{sample_data_path}/{sample_name}_sample_metadata.json', 'w') as metadata_file:
            metadata_file.write(sample_metadata_json(sample_metadata))
        metadata_file_path = f"{sample_name}_sample_metadata.json"
    except Exception as e:
        logging.exception(e)
        metadata_file_path = "Not Provided"

    # Process sample data
    sample_data_processed = preprocess_sample_data(replace_space_to_underscore(sample_data))
    updated_data = []
    cnv_file_processed = False

    # Process feature files (existing logic from sample_download)
    for feature in sample_data_processed:
        # Create a copy of the feature to update paths
        updated_feature = feature.copy()

        # Update the Sample_metadata_JSON to reference the new file
        if 'Sample_metadata_JSON' in updated_feature:
            updated_feature['Sample_metadata_JSON'] = metadata_file_path

        # Set up file system
        feature_id = feature['Feature_ID']
        amplicon_number = feature['AA_amplicon_number']

        # Updates paths to use the new directory structure
        bed_file_path = f"{sample_name}_classification_bed_files/{feature_id}.bed"
        pdf_file_path = f"{sample_name}_sashimi_plots/{sample_name}_amplicon{amplicon_number}.pdf"
        png_file_path = f"{sample_name}_sashimi_plots/{sample_name}_amplicon{amplicon_number}.png"
        cnv_file_path = f"{sample_name}_CNV_CALLS.bed"

        # Get object ids
        if feature['Feature_BED_file'] != 'Not Provided':
            bed_id = feature['Feature_BED_file']
            # Update the path in the feature copy
            updated_feature['Feature_BED_file'] = bed_file_path
        else:
            bed_id = False

        # CNV file is at the sample level
        if feature.get('CNV_BED_file', 'Not Provided') != 'Not Provided':
            cnv_id = feature['CNV_BED_file']
            # All features reference the same CNV file at the sample level
            updated_feature['CNV_BED_file'] = cnv_file_path
        else:
            cnv_id = False

        if feature.get('AA_PDF_file', 'Not Provided') != 'Not Provided':
            pdf_id = feature['AA_PDF_file']
            # Update the path to use amplicon number in the filename
            updated_feature['AA_PDF_file'] = pdf_file_path
        else:
            pdf_id = False

        if feature.get('AA_PNG_file', 'Not Provided') != 'Not Provided':
            png_id = feature['AA_PNG_file']
            # Update the path to use amplicon number in the filename
            updated_feature['AA_PNG_file'] = png_file_path
        else:
            png_id = False

        if feature.get('AA_directory', 'Not Provided') != 'Not Provided':
            aa_directory_id = feature['AA_directory']
            # Retrieve the original archive name from GridFS metadata (new-format projects).
            # Old-format projects were stored without a filename, so fall back to the legacy name.
            try:
                aa_archive_name = fs_handle.get(ObjectId(aa_directory_id)).filename or 'aa_directory.tar.gz'
            except Exception:
                aa_archive_name = 'aa_directory.tar.gz'
            updated_feature['AA_directory'] = aa_archive_name
        else:
            aa_directory_id = False
            aa_archive_name = 'aa_directory.tar.gz'

        # Aggregator 7 keeps graph and cycles artifacts in distinct fields.
        # Rewrite each provided GridFS ID to the path that will appear in the
        # sample ZIP. Graph PNG/PDF share the legacy AA alias files above.
        new_artifact_paths = {
            'Graph_PNG_file': png_file_path,
            'Graph_PDF_file': pdf_file_path,
            'Cycles_PNG_file': (
                f"{sample_name}_sashimi_plots/"
                f"{sample_name}_amplicon{amplicon_number}_cycles.png"
            ),
            'Cycles_PDF_file': (
                f"{sample_name}_sashimi_plots/"
                f"{sample_name}_amplicon{amplicon_number}_cycles.pdf"
            ),
            'Graph_file': f"{sample_name}_amplicon{amplicon_number}_graph.txt",
            'Cycles_file': f"{sample_name}_amplicon{amplicon_number}_cycles.txt",
        }
        new_artifact_ids = {}
        for field, export_path in new_artifact_paths.items():
            file_id = feature.get(field, 'Not Provided')
            if file_id != 'Not Provided':
                new_artifact_ids[field] = file_id
                updated_feature[field] = export_path

        if feature.get('Reconstruction_directory', 'Not Provided') != 'Not Provided':
            updated_feature['Reconstruction_directory'] = aa_archive_name

        # Add the updated feature to our list
        updated_data.append(updated_feature)

        # Get files from gridfs
        if bed_id is not None and bed_id:
            if not ObjectId.is_valid(bed_id):
                logging.debug(
                    "Sample: " + sample_name + ", Feature: " + feature_id + ", BED_ID is ->" + str(bed_id) + " <-")
                break

            bed_file = fs_handle.get(ObjectId(bed_id)).read()
            with open(f'{bed_files_dir}/{feature_id}.bed', "wb+") as bed_file_tmp:
                bed_file_tmp.write(bed_file)

        # Only process the CNV file once for the whole sample
        if cnv_id and not cnv_file_processed:
            cnv_file = fs_handle.get(ObjectId(cnv_id)).read()
            with open(f'{sample_data_path}/{sample_name}_CNV_CALLS.bed', "wb+") as cnv_file_tmp:
                cnv_file_tmp.write(cnv_file)
            cnv_file_processed = True

        if pdf_id:
            pdf_file = fs_handle.get(ObjectId(pdf_id)).read()
            # Save the PDF in the sashimi plots directory
            with open(f'{sashimi_plots_dir}/{sample_name}_amplicon{amplicon_number}.pdf', "wb+") as pdf_file_tmp:
                pdf_file_tmp.write(pdf_file)

        if png_id:
            png_file = fs_handle.get(ObjectId(png_id)).read()
            # Save the PNG in the sashimi plots directory
            with open(f'{sashimi_plots_dir}/{sample_name}_amplicon{amplicon_number}.png', "wb+") as png_file_tmp:
                png_file_tmp.write(png_file)

        if aa_directory_id:
            if not os.path.exists(f'{sample_data_path}/{aa_archive_name}'):
                aa_directory_file = fs_handle.get(ObjectId(aa_directory_id)).read()
                with open(f'{sample_data_path}/{aa_archive_name}', "wb+") as aa_directory_tmp:
                    aa_directory_tmp.write(aa_directory_file)

        # Graph PNG/PDF were already written through their AA compatibility
        # aliases. Export the remaining Aggregator 7 artifacts directly.
        for field in ('Cycles_PNG_file', 'Cycles_PDF_file', 'Graph_file', 'Cycles_file'):
            file_id = new_artifact_ids.get(field)
            if not file_id:
                continue
            export_path = new_artifact_paths[field]
            full_export_path = os.path.join(sample_data_path, export_path)
            os.makedirs(os.path.dirname(full_export_path), exist_ok=True)
            file_data = fs_handle.get(ObjectId(file_id)).read()
            with open(full_export_path, 'wb+') as exported_file:
                exported_file.write(file_data)

    # Neighboring unknown amplification mode regions (#805): one BED per
    # region, beside the feature BEDs, although a region has several parents.
    for record in sample_unknown_features(project, sample_name) or []:
        bed = record.get(unknown_amp_mode.BED_KEY)
        if bed and ObjectId.is_valid(str(bed)):
            with open(f'{bed_files_dir}/{unknown_feature_bed_name(sample_name, record)}', 'wb') as out:
                out.write(fs_handle.get(ObjectId(str(bed))).read())

    # Generate TSV file using the updated data
    with open(f'{sample_data_path}/{sample_name}_result_data.tsv', 'w') as tsv_file:
        # Define the column order for the first four columns
        ordered_columns = ['Sample_name', 'AA_amplicon_number', 'Feature_ID', 'Classification']

        # Get all column names from the data
        all_columns = set()
        for feature in updated_data:
            all_columns.update(feature.keys())

        # Sort remaining columns alphabetically
        remaining_columns = sorted(list(all_columns - set(ordered_columns)))

        # Final column order
        columns = ordered_columns + remaining_columns

        # Write header
        tsv_file.write('\t'.join(columns) + '\n')

        # Write data rows
        for feature in updated_data:
            row = []
            for col in columns:
                val = feature.get(col, '')
                # Convert ObjectId to string if needed
                if isinstance(val, ObjectId):
                    val = str(val)
                row.append(str(val))
            tsv_file.write('\t'.join(row) + '\n')

    return sample_data_path, updated_data


@download_gate
def sample_download(request, project_name, sample_name):
    """
    Download a single sample's data.

    Gated deliberately.  This is the most expensive endpoint on the site: it
    gathers files into a temporary directory, zips them, and reads the whole
    archive into memory before responding (0.53MB mean, 9.7MB max observed).
    The worker then blocks writing that body to the client, and the load
    shedder has already released its slot by then -- which is how a dispersed
    crawl at ~110 req/min wedged all nine workers on 2026-08-09.
    """
    project, sample_data, _, _ = get_one_sample(project_name, sample_name)
    if project is None or not sample_data:
        raise Http404("Sample not found")
    refusal = project_access_refusal(request, project)
    if refusal is not None:
        return refusal

    # Process the sample data
    sample_data_path, _ = process_sample_data(project, sample_name, sample_data)

    # Create and return the response
    return create_zip_response(sample_data_path, sample_name)


def _email_batch_archive(username, user_email, batch_dir, zip_filename):
    """Archive batch_dir, put it in S3 and email a presigned link to user_email.

    Split out of handle_email_results() so that it can also run on a background
    thread, where there is no request to take the username and address from and
    no response to return.  Raises on failure; the caller decides what that
    looks like.  Returns the S3 key, so a caller that fails afterwards can
    remove the object.
    """
    from django.core.mail import EmailMessage

    if not settings.AWS_PROFILE_NAME:
        settings.AWS_PROFILE_NAME = 'default'

    session = boto3.Session(profile_name=settings.AWS_PROFILE_NAME)
    s3_client = session.client('s3')
    bucket_name = settings.S3_DOWNLOADS_BUCKET
    s3_key = f"batch_downloads/{username}/{uuid.uuid4()}/{zip_filename}.zip"

    # make_archive's base_name must not carry the .zip extension; it appends one.
    parent_dir = os.path.dirname(batch_dir)
    zip_base_path = os.path.join(parent_dir, zip_filename)
    zip_path = f"{zip_base_path}.zip"

    try:
        logging.info(f"Creating zip file at: {zip_path}")
        shutil.make_archive(zip_base_path, 'zip', batch_dir)
        if not os.path.exists(zip_path):
            raise FileNotFoundError(
                f"Zip file was not created at expected location: {zip_path}")

        logging.info(f"Uploading {zip_path} to S3: s3://{bucket_name}/{s3_key}")
        # upload_fileobj streams in parts, so this does not hold the archive in
        # memory the way the direct-download path once did.
        with open(zip_path, 'rb') as zip_file:
            s3_client.upload_fileobj(zip_file, bucket_name, s3_key)
        logging.info(f"Successfully uploaded to S3: {s3_key}")

        presigned_url = s3_client.generate_presigned_url(
            'get_object',
            Params={'Bucket': bucket_name, 'Key': s3_key},
            ExpiresIn=604800  # 7 days in seconds
        )

        subject = f"Your batch sample download is ready - {zip_filename}"
        email_body = f"""
Dear {username},

Your batch sample download is ready!

Download URL: {presigned_url}

Filename: {zip_filename}.zip

This link will expire in 7 days.

Best regards,
{settings.SITE_TITLE} Team
{settings.SITE_URL}

{contact_footer_text()}
"""
        email = EmailMessage(
            subject,
            email_body,
            settings.EMAIL_HOST_USER,
            [user_email],
            reply_to=reply_to()
        )
        email.send(fail_silently=False)

        # The recipient is the requesting user, so naming the archive is enough
        # to tie this line to the request that produced it without copying an
        # address into the application log.
        logging.info(f"Batch download link emailed for {zip_filename}")
        return s3_key

    finally:
        _remove_file(zip_path)


def _delete_s3_object(s3_key):
    """Remove an uploaded archive, for when the send failed after the upload."""
    if not s3_key:
        return
    try:
        session = boto3.Session(profile_name=settings.AWS_PROFILE_NAME)
        session.client('s3').delete_object(
            Bucket=settings.S3_DOWNLOADS_BUCKET, Key=s3_key)
    except Exception as cleanup_error:
        logging.exception(f"Error cleaning up S3 file: {cleanup_error}")


def handle_email_results(request, batch_dir, zip_filename):
    """
    Upload the zip file to S3, generate a presigned URL, and email it to the user.

    The work itself is in _email_batch_archive(); what is left here is the
    request-shaped part -- deciding what the caller sees when it works and when
    it does not.

    Args:
        request: The HTTP request object
        batch_dir: Directory containing the files to zip
        zip_filename: Name of the zip file (without .zip extension)

    Returns:
        HttpResponse with a message about the email
    """
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    def fail(message, status=500):
        if is_ajax:
            return JsonResponse({'success': False, 'error': message}, status=status)
        messages.error(request, message)
        return redirect('gene_search_page')

    if not settings.USE_S3_DOWNLOADS:
        return fail("Email results feature requires S3 to be configured.", status=400)

    user_email = request.user.email
    if not user_email:
        return fail("Your account does not have an email address. "
                    "Please add one under Change Email.", status=400)

    s3_key = None
    try:
        s3_key = _email_batch_archive(
            request.user.username, user_email, batch_dir, zip_filename)
    except Exception as e:
        logging.exception(f"Error handling email results: {e}")
        _delete_s3_object(s3_key)
        return fail(f"Error processing your request: {str(e)}")

    message = (f"A download link has been sent to {user_email}. "
               f"The link will be valid for 7 days.")
    if is_ajax:
        return JsonResponse({'success': True, 'message': message})
    messages.success(request, message)
    return redirect('gene_search_page')


# Above this many samples a batch is delivered by email instead of in the
# response.  It matches the threshold the gene search page has always applied
# client-side; the point of naming it here is that the server now applies it too.
BATCH_DIRECT_DOWNLOAD_MAX_SAMPLES = 100


def _gather_batch_samples(projects_and_samples, batch_dir):
    """Write every selected sample of every project into batch_dir.

    Returns the number of samples actually written, which can be short of the
    number selected: a name that resolves to no rows is skipped.
    """
    processed_count = 0
    for project_id, project_info in projects_and_samples.items():
        project = project_info['project']
        project_dir = f"{batch_dir}/{project['project_name']}"
        os.makedirs(project_dir, exist_ok=True)

        # One server-side pass over this project's runs for the whole
        # selection, rather than one per sample.  get_one_sample() scans
        # every run in the project to find one of them, so calling it in
        # this loop made a project cost O(selected x total): 0.97s per
        # sample on HMF, 4,050s to gather its 4,170 samples.  Measured on
        # dev 2026-09-06.
        rows_by_name = fetch_sample_rows_by_name(
            project['_id'], project_info['samples'])

        project_processed = 0
        for sample_name in project_info['samples']:
            try:
                sample_data = rows_by_name.get(sample_name)
                if not sample_data:
                    continue

                sample_dir = f"{project_dir}/{sample_name}"
                # The download counter is written once for the project below,
                # not once per sample: see record_sample_downloads().
                process_sample_data(project, sample_name, sample_data,
                                    sample_dir, record_download=False)

                project_processed += 1
                processed_count += 1
                if processed_count % 20 == 0:
                    logging.info(f"Processed {processed_count} samples so far...")

            except Exception as e:
                logging.exception(f"Error processing sample {sample_name}: {e}")
                continue

        if project_processed:
            record_sample_downloads(project, project_processed)

    logging.info(f"Completed processing {processed_count} samples total")
    return processed_count


def _run_batch_download_and_email(projects_and_samples, batch_dir, zip_filename,
                                  username, user_email):
    """Gather, archive, upload and email a batch.  Runs on a background thread.

    Nothing here touches the request: it is gone by the time this runs.  The
    task tracker removes batch_dir when this returns, however it returns.
    """
    try:
        _gather_batch_samples(projects_and_samples, batch_dir)
        _email_batch_archive(username, user_email, batch_dir, zip_filename)
    except Exception:
        # There is no response left to carry this, so the log is the only place
        # it can be seen.  The user is left waiting for an email that will not
        # arrive, which is worth saying plainly here.
        logging.exception(
            f"Batch download {zip_filename} failed; no link was emailed")
        raise


@login_required(login_url='/accounts/login/')
def batch_sample_download(request):
    """
    Download multiple samples organized by project.
    If emailResults is set to 'true', uploads the zip to S3 and emails a presigned URL.
    """
    # These refusals used to pass the message as a reverse() keyword argument --
    # redirect('gene_search_page', alert_message=...) -- but that route takes no
    # arguments, so every one of them raised NoReverseMatch and returned a 500
    # instead of the message it was written to show.  Neither is reachable from
    # the UI, because the JavaScript returns early on an empty selection, so a
    # direct request was the only way to see it.  base.html already renders
    # django.contrib.messages, which is where a message like this belongs.
    if request.method != 'POST':
        messages.error(request, "Invalid request method. Please use the selection "
                                "checkboxes to choose samples.")
        return redirect('gene_search_page')
    logging.error("begin batch download")
    samples = request.POST.getlist('samples')
    email_results = request.POST.get('emailResults', 'false').lower() == 'true'

    if not samples:
        messages.error(request, "No samples were selected. Please select at least "
                                "one sample to download.")
        return redirect('gene_search_page')

    # There is deliberately no cap on len(samples).  A `len(samples) > 1000`
    # refusal stood here until #469 removed it, implementing #348: batches over
    # a thousand samples are meant to work, delivered as an emailed link rather
    # than a wait the user has to sit through.  Do not reinstate it.  What #348
    # also asked for and did not get is that the work run off the request
    # thread -- handle_email_results() still zips, uploads and mails inline --
    # which is the part that needs finishing.  See #637.

    # Create a temporary directory for the batch
    batch_id = uuid.uuid4()
    batch_dir = f"tmp/batch_{batch_id}"
    os.makedirs(batch_dir, exist_ok=True)

    # Group samples by project
    projects_and_samples = {}

    # One lookup per project, not one per selected sample: a "Select All"
    # download names every sample on the site but only a couple of dozen
    # distinct projects, and this loop was re-fetching the whole project
    # document -- runs included, which is ~93% of its bytes -- for each one.
    # Nothing below reads project['runs']: process_sample_data() touches only
    # '_id', record_sample_downloads() only 'sample_downloads' and '_id', and
    # fetch_sample_rows_by_name() asks the server for the rows it needs.
    project_cache = {}

    for sample_str in samples:
        try:
            project_id, sample_name = sample_str.split(':')

            # Skip if no access
            if project_id not in project_cache:
                project_cache[project_id] = get_one_project_sans_runs(project_id)
            project = project_cache[project_id]
            if project is None:
                continue
            visibility = normalize_visibility_field(project.get('private', 'private'))
            # Allow access for members, or for hidden_public/public projects
            if is_project_private(visibility) and not is_project_hidden_public(visibility) and not is_user_a_project_member(project, request):
                continue

            # Add to our grouping
            if project_id not in projects_and_samples:
                projects_and_samples[project_id] = {
                    'project': project,
                    'samples': []
                }

            projects_and_samples[project_id]['samples'].append(sample_name)

        except (ValueError, Exception) as e:
            logging.exception(f"Error processing sample string {sample_str}: {e}")
            continue
    logging.error("batch download - processing samples ")

    selected_count = sum(len(info['samples']) for info in projects_and_samples.values())
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    zip_filename = f"batch_samples_{timestamp}"

    # Which delivery this gets is decided here rather than by the page, which
    # only ever advised: the form carries emailResults, and a request that does
    # not come from the page can leave it out for any size of selection.  That
    # is how a 4,170-sample direct download was made while testing on
    # 2026-09-06.
    #
    # This is NOT the `len(samples) > 1000` refusal that #469 removed to
    # implement #348.  That one rejected the batch outright; this one bounds
    # only the synchronous path, and the email path it points at has no cap at
    # all.  Batches of any size still work -- see #348 before adding a limit
    # anywhere else.
    if email_results or selected_count > BATCH_DIRECT_DOWNLOAD_MAX_SAMPLES:
        if not email_results:
            messages.error(
                request,
                f"{selected_count} samples is too many to download in one "
                f"request; batches over {BATCH_DIRECT_DOWNLOAD_MAX_SAMPLES} are "
                f"delivered by email. Re-submit with the emailed-link option.")
            _remove_tree(batch_dir)
            return redirect('gene_search_page')

        # Shutdown mode stops new background work before a restart would kill
        # it; this is the only path here that starts any.  A batch small enough
        # to stream back in the request is still served.  The other refusals
        # are in caper/shutdown_guard.py.
        if get_shutdown_pending():
            _remove_tree(batch_dir)
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                response = JsonResponse({'success': False, 'message': SHUTDOWN_MESSAGE},
                                        status=503)
                response['Retry-After'] = SHUTDOWN_RETRY_AFTER
                return response
            messages.error(request, SHUTDOWN_MESSAGE)
            return redirect('gene_search_page')

        if not settings.USE_S3_DOWNLOADS:
            messages.error(request, "Email results feature requires S3 to be configured.")
            _remove_tree(batch_dir)
            return redirect('gene_search_page')

        user_email = request.user.email
        if not user_email:
            messages.error(request, "Your account does not have an email address. "
                                    "Please add one under Change Email.")
            _remove_tree(batch_dir)
            return redirect('gene_search_page')

        # Off the request thread.  Gathering the whole public corpus took ~596s
        # of the 900s gunicorn timeout on dev on 2026-09-06, against a corpus
        # smaller than production's, so the request cannot be where this runs.
        # submit() also records batch_dir against the task, which is what stops
        # cleanup_stale_temp_dirs() removing a directory that is still being
        # written into -- the top-level mtime stops advancing as soon as the
        # first project subdirectory exists, so age alone does not protect it.
        _thread_executor.submit(
            _run_batch_download_and_email,
            projects_and_samples, batch_dir, zip_filename,
            request.user.username, user_email,
            task_label='batch_sample_download', temp_dir=batch_dir)

        message = (f"Preparing {selected_count} samples. A download link will be "
                   f"emailed to {user_email} when it is ready.")
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'message': message})
        messages.success(request, message)
        return redirect('gene_search_page')

    # Small enough to answer in the request: gather, then stream the archive.
    try:
        _gather_batch_samples(projects_and_samples, batch_dir)
        return create_zip_response(batch_dir, zip_filename)
    except Exception:
        _remove_tree(batch_dir)
        raise


def feature_page(request, project_name, sample_name, feature_name):
    project, sample_data, feature = get_one_feature(project_name,sample_name, feature_name)

    # The same gate the project and sample pages carry. This page had none, so a
    # private project's amplicon detail rendered for anyone holding the URL --
    # and the URL is guessable from a project id, since the sample and feature
    # names in it are the ones printed in the archive.
    if project is None:
        raise Http404(f"Project {project_name!r} not found")
    visibility = normalize_visibility_field(project.get('private', 'private'))
    if is_project_private(visibility) and not may_view_project(project, request):
        if not is_project_hidden_public(visibility):
            return no_access_response(request)

    feature_data = replace_space_to_underscore(feature)
    return render(request, "pages/feature.html", {
        'project': project,
        'sample_name': sample_name,
        'feature_name': feature_name,
        'feature': feature_data,
        'visibility_display': format_visibility_for_display(project.get('private', True))
    })


_MISSING_FILE_SENTINELS = NOT_A_FILE


@download_gate
def feature_download(request, project_name, sample_name, feature_name, feature_id):
    refusal, file_id = sample_file_or_refusal(request, project_name, sample_name,
                                              feature_id, 'bed')
    if refusal is not None:
        return refusal
    bed_file = fs_handle.get(file_id).read()
    response = HttpResponse(bed_file, content_type='application/caper.bed+csv')
    response['Content-Disposition'] = f'attachment; filename="{feature_name}.bed"'
    return response


@download_gate
def unknown_feature_download(request, project_name, sample_name, file_id):
    """A neighboring unknown amplification mode region's BED (#805).  Served
    only when the project's version lists it for that sample
    (``project_samples.REGION_FILES``), to a visitor who may see the project."""
    if not ObjectId.is_valid(str(file_id)):
        raise Http404("No BED available")
    project, rows = get_one_sample_rows(project_name, sample_name)
    if project is None or not rows:
        raise Http404("Project not found")
    refusal = project_access_refusal(request, project)
    if refusal is not None:
        return refusal
    listed = [f for f in project.get(project_samples.REGION_FILES) or []
              if f.get('Sample_name') == sample_name
              and str(f.get(unknown_amp_mode.BED_KEY)) == str(file_id)]
    if not listed:
        raise Http404("No BED available")
    record = next((r for r in sample_unknown_features(project, sample_name) or []
                   if str(r.get(unknown_amp_mode.BED_KEY)) == str(file_id)), {})
    name = unknown_feature_bed_name(sample_name, record) if record else f'{sample_name}_unknown.bed'
    response = HttpResponse(fs_handle.get(ObjectId(str(file_id))).read(),
                            content_type='application/caper.bed+csv')
    response['Content-Disposition'] = f'attachment; filename="{name}"'
    return response


@download_gate
def pdf_download(request, project_name, sample_name, feature_name, feature_id):
    refusal, file_id = sample_file_or_refusal(request, project_name, sample_name,
                                              feature_id, 'pdf')
    if refusal is not None:
        return refusal
    img_file = fs_handle.get(file_id).read()
    response = HttpResponse(img_file, content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{feature_name}.pdf"'
    return response


def png_download(request, project_name, sample_name, feature_name, feature_id):
    # NOT gated: the sample page embeds these as <img> sources, so a redirect to
    # the challenge page would break the rendered page rather than protect it.
    # Feature PNGs are also the cheapest of the download routes.
    refusal, file_id = sample_file_or_refusal(request, project_name, sample_name,
                                              feature_id, 'png')
    if refusal is not None:
        return refusal
    img_file = fs_handle.get(file_id).read()
    response = HttpResponse(img_file, content_type='image/png')
    response['Content-Disposition'] = f'inline; filename="{feature_name}.png"'
    return response


#
# actually the old gene search page function, deprecated and replaced
#
# def class_search_page(request):
#     genequery = request.GET.get("genequery")
#     genequery = genequery.upper()
#     gen_query = {'$regex': genequery }
#
#     classquery = request.GET.get("classquery")
#     classquery = classquery.upper()
#     class_query = {'$regex': classquery}
#
#     # Gene Search
#     if request.user.is_authenticated:
#         username = request.user.username
#         useremail = request.user.email
#         private_projects = list(collection_handle.find({'private' : True, "$or": [{"project_members": username}, {"project_members": useremail}], 'Oncogenes' : gen_query, 'Classification' : class_query}))
#     else:
#         private_projects = []
#
#     public_projects = list(collection_handle.find({'private' : False, 'Oncogenes' : gen_query, 'Classification' : class_query}))
#
#     for proj in private_projects:
#         prepare_project_linkid(proj)
#     for proj in public_projects:
#         prepare_project_linkid(proj)
#
#     sample_data = []
#     for project in public_projects:
#         project_name = project['project_name']
#         features = project['runs']
#         features_list = replace_space_to_underscore(features)
#         data = sample_data_from_feature_list(features_list)
#         for sample in data:
#             sample['project_name'] = project_name
#             if genequery in sample['Oncogenes']:
#                 sample_data.append(sample)
#
#     return render(request, "pages/gene_search.html", {'public_projects': public_projects, 'private_projects' : private_projects, 'sample_data': sample_data, 'query': query})
#

def gene_search_page(request):
    """Permanently redirect the retired advanced search to the home page.

    `/gene-search/` was added on 2022-11-30 ("get ready for demo") and was
    superseded by the search redesign of 2025-02-13, which added
    `/search_results/` and the home page search box that posts to it. The old
    page was never removed, so the site carried two search implementations
    sharing no query code -- and the older one was strictly less capable: three
    parameters against five, all three of them among the five.

    Three days of production ALB logs (130,338 requests, 2026-09-06 to 09-08)
    found 34 requests here: sixteen from one address running measurements, about
    seven from bingbot, two that abandoned the load, one blocked bot. Against 30
    requests to `/search_results/` from ten distinct addresses worldwide. Nobody
    was using it.

    Retiring it closes #635 -- Feature ID, Genes and Classification rendered
    empty on every row here, because this view produced per-sample rollups while
    the template reads per-feature keys. `/search_results/` renders the same
    template and fills those columns correctly, so the defect went with the
    view rather than needing a fix.

    The route and its name are kept deliberately: ten call sites in
    `batch_sample_download` and `handle_email_results` redirect here after a
    batch download, bingbot has the URL indexed, and a 301 is a better answer to
    both than a 404.
    """
    return redirect('index', permanent=True)



def get_current_user(request):
    current_user = request.user.username
    try:
        if current_user.email:
            current_user = current_user.email
        else:
            current_user = current_user.username
    except:
        current_user = request.user.username

    return current_user


def _get_project_s3_uri(project_linkid):
    """
    Returns the raw S3 URI for a project's tar.gz file, mirroring the path used
    by project_download().  Returns None when S3 downloads are not configured.
    """
    if not getattr(settings, 'USE_S3_DOWNLOADS', False):
        return None
    bucket = getattr(settings, 'S3_DOWNLOADS_BUCKET', '')
    bucket_path = getattr(settings, 'S3_DOWNLOADS_BUCKET_PATH', '')
    return f's3://{bucket}/{bucket_path}{project_linkid}/{project_linkid}.tar.gz'


def _get_s3_file_size_bytes(s3_uri):
    """
    Returns the size in bytes of the S3 object at *s3_uri* (s3://bucket/key),
    or None if it cannot be determined (object missing, no S3 config, any error).
    """
    if not s3_uri:
        return None
    try:
        # Parse s3://bucket/key
        without_prefix = s3_uri[len('s3://'):]
        bucket, _, key = without_prefix.partition('/')
        if not bucket or not key:
            return None
        profile = getattr(settings, 'AWS_PROFILE_NAME', None) or 'default'
        session = boto3.Session(profile_name=profile)
        s3client = session.client('s3')
        resp = s3client.head_object(Bucket=bucket, Key=key)
        return resp.get('ContentLength')
    except Exception as e:
        logging.debug(f"Could not get S3 file size for {s3_uri}: {e}")
        return None


# Canonical event-type constants used in the audit log
AUDIT_EVENT_CREATE = 'create'
AUDIT_EVENT_EDIT_NEW_VERSION = 'edit_new_version'
AUDIT_EVENT_EDIT_NO_VERSION = 'edit_no_version'


def _audit_chain_id(project_uuid):
    """The chain a project belongs to, as a string, for stamping on an event.

    Resolved here rather than passed in by the eight callers, most of which do
    not hold the document: the placeholder-upload paths have only an id, and
    one caller passes ``linkid`` where the others pass ``_id``. Both spellings
    are tried, which is what the audit-log reader already does.

    Returns ``None`` when the project has no chain yet -- a placeholder written
    before ``link_new_version()`` runs is the ordinary case, and a missing
    chain id on such an event is accurate rather than a failure.
    """
    try:
        doc = collection_handle.find_one(
            {'$or': [{'_id': lineage.resolve_id(project_uuid)},
                     {'linkid': str(project_uuid)}]},
            {'version_chain_id': 1})
        chain_id = (doc or {}).get('version_chain_id')
        return str(chain_id) if chain_id is not None else None
    except Exception:
        logging.exception('Could not resolve chain id for audit event on %s',
                          project_uuid)
        return None


def log_project_audit_event(user, project_uuid, project_name, is_new_version,
                             aa_version, ac_version, asp_version, s3_uri,
                             event_type=None, sample_count=None):
    """
    Writes a single audit-log document to the project_audit_log MongoDB collection.

    Args:
        user:           Django User object (or username string as fallback)
        project_uuid:   The project linkid / UUID string
        project_name:   Human-readable project name
        is_new_version: True when a brand-new project record is being created
                        (create_project or edit_project_into_new_version)
        aa_version:     AA version string (may be 'NA')
        ac_version:     AC version string (may be 'NA')
        asp_version:    ASP version string (may be 'NA')
        s3_uri:         Raw S3 URI of the tar.gz file (None when S3 not configured)
        event_type:     One of AUDIT_EVENT_CREATE / AUDIT_EVENT_EDIT_NEW_VERSION /
                        AUDIT_EVENT_EDIT_NO_VERSION  (inferred from is_new_version when omitted)
        sample_count:   Number of samples in the project at the time of the event
    """
    try:
        if hasattr(user, 'email'):
            user_email = user.email or user.username
        else:
            user_email = str(user)

        # Infer event_type when not explicitly supplied (backwards-compat)
        if event_type is None:
            event_type = AUDIT_EVENT_EDIT_NEW_VERSION if is_new_version else AUDIT_EVENT_EDIT_NO_VERSION

        # Best-effort S3 file size (non-blocking – errors are swallowed)
        s3_file_size_bytes = _get_s3_file_size_bytes(s3_uri)

        audit_entry = {
            'timestamp': datetime.datetime.utcnow(),
            'user_email': user_email,
            'project_uuid': str(project_uuid),
            'project_name': project_name,
            'event_type': event_type,
            'new_version': bool(is_new_version),
            'AA_version': aa_version or 'NA',
            'AC_version': ac_version or 'NA',
            'ASP_version': asp_version or 'NA',
            's3_uri': s3_uri,
            's3_file_size_bytes': s3_file_size_bytes,
            'sample_count': sample_count,
            # Ties the event to a lineage rather than to one document, so it
            # survives that document being deleted. Every event written before
            # 2026-08-30 lacks it, apart from those a one-time backfill (since
            # retired) could resolve from a project that still existed.
            'version_chain_id': _audit_chain_id(project_uuid),
        }
        audit_log_handle.insert_one(audit_entry)
        # The submitter stays in the audit entry above -- that record is the point
        # of provenance and is meant to name who did what. This line only confirms
        # the write succeeded, so it does not repeat the address into the general
        # application log, where it would be retained on a different schedule and
        # for no purpose.
        logging.info(f"Audit log written for project {project_uuid} ({event_type}), "
                     f"samples={sample_count}, s3_size={s3_file_size_bytes}")
    except Exception as e:
        logging.error(f"Failed to write audit log for project {project_uuid}: {e}")


def delete_whole_project(request, project_name):
    """The Delete button: the project and every version of it.

    project_delete() writes only the document it is given, which is all a
    project edit needs when it calls it to retire the version it replaced.  A
    deletion by the button also closes the older versions -- the resolver stops
    serving them once their project's head is deleted -- and records each
    version's URL, under the name it had, in deleted_project_urls.

    Only a POST deletes. Until #808 a GET did too, so a followed link was enough;
    a GET now goes to the edit page, whose delete section asks first.
    """
    if request.method != 'POST':
        return redirect('edit_project_page', project_name=project_name)
    project = get_one_project(project_name)
    # Asked only here, not in project_delete(), which is also a step of every edit.
    # Read from the primary: a tag written a moment ago must not be missed.
    if (project and may_edit_project(project, request)
            and publication_versions.tagged_versions_in_chain(collection_handle_primary, project)
            and not publication_versions.name_confirmed(
                project, request.POST.get('confirm_project_name'))):
        messages.error(request, 'This project holds a version used in a publication. '
                                'Type the project name in the delete section to delete it.')
        return redirect('edit_project_page', project_name=str(project['_id']))
    return project_delete(request, project_name, whole_project=True)


def project_delete(request, project_name, whole_project=False):
    project = get_one_project(project_name)
    deleter = get_current_user(request)
    is_admin = getattr(request.user, 'is_staff', False)
    visibility = normalize_visibility_field(project.get('private', 'private'))
    allowed = may_edit_project(project, request)
    was_live = classify_status(project) == LIVE
    if check_project_exists(project_name) and allowed:
        query = {'_id': project['_id']}
        #query = {'project_name': project_name}
        # Half of the flag pair: this sets 'delete' and leaves 'current'
        # alone, so a LIVE project becomes SOFT_DELETED (delete=True,
        # current=True) and stays recoverable from the admin page.  Writing
        # the pair in full would also stamp current=True on the SUPERSEDED and
        # DETACHED documents get_one_project() can return here.
        # 'status' comes from status_after() rather than from the constant,
        # because a half-write's result depends on the 'current' already there:
        # LIVE becomes SOFT_DELETED, SUPERSEDED stays SUPERSEDED.
        intended_status = status_after(current_flags(project), delete=True)
        # Counted out of the statistics below; read while nothing has changed.
        project_samples.rows(project)
        event_id = provenance.record(
            audit_log_handle, provenance.DELETE_PROJECT, request.user, project,
            intended={'status': intended_status},
            by_admin=bool(is_admin and not is_user_a_project_member(project, request)))
        new_val = { "$set": {'delete': status_flags(SOFT_DELETED)['delete'],
                             'status': intended_status,
                             'delete_user': deleter, 'delete_date': get_date()} }
        collection_handle.update_one(query, new_val)
        provenance.confirm(audit_log_handle, event_id)
        project_removed(project, visibility)
        if whole_project and was_live:
            deleted_projects.record_project_deleted(
                collection_handle, deleted_urls_handle, project, request.user,
                by_admin=bool(is_admin and not is_user_a_project_member(project, request)))

        # No Neo4j graph invalidation here on purpose. This is a reversible soft
        # delete and it runs synchronously on the request path (including as the
        # first step of every project edit), so a Neo4j outage would stall the
        # request. The cache is dropped instead by the background edit thread and
        # by admin_permanent_delete_project.

        # Clean up large objects
        del project

        return redirect('profile')
    else:
        # Clean up even on error path
        del project
        return HttpResponse("Project does not exist")


def _previous_version_linkid(previous_version):
    if isinstance(previous_version, dict):
        return previous_version.get('linkid')
    return previous_version


def _files_others_need(victim):
    """The ids among *victim*'s files that another version still needs.

    Versions of one project share the files that did not change between them
    (version_file_sharing). If the answer cannot be read, every id is returned:
    nothing is purged, and a leaked file is recoverable where a lost one is not.
    """
    file_ids = set(version_file_ids(victim))
    try:
        return still_needed_here(victim, file_ids)
    except Exception:
        logging.exception(f"Could not tell which files of {victim.get('_id')} other "
                          f"versions need; none of its files will be purged")
        return file_ids


@login_required
def delete_project_version(request, project_name, version_id):
    """
    Delete a specific version from the project history.

    Cases:
    1. Deleting an old (non-current) version: it becomes a tombstone in place.
       Its neighbours in the chain do not change and its ordinal is not
       renumbered -- a deleted version is a node whose payload is gone, not a
       node that is gone.
    2. Deleting the current version when a version survives to take its place:
       that version is promoted. The promoted version is the highest surviving
       ordinal, not the last element of previous_versions[] -- nothing orders
       that array, and production has same-day version pairs where a date sort
       would tie as well.
    3. Deleting the last surviving version: it becomes a tombstone that keeps
       is_latest and redirects nowhere. The chain is then empty -- every member
       a tombstone -- which is a property of the project, not a state of any
       document, and it is derived rather than stored.

    All three write the tombstone through one routine
    (build_deleted_version_tombstone) and all three purge the GridFS payload.
    Case 3 used to do neither.

    **The tombstone is written before the payload is removed, and the removal
    happens off this thread.** Every document write here is sub-second; the
    payload walk is minutes, and on a large version it is longer than a request
    is allowed to live. Doing it inline is what left a version on dev on
    2026-09-02 with 15,272 of 15,733 files deleted and no tombstone at all --
    the worker was killed at gunicorn's 900 s timeout between the two. So this
    view returns as soon as the lineage is correct, and ``version_purge``
    finishes the bytes and confirms the audit event when it is done.
    """
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    # Get the project being viewed
    project = get_one_project(project_name)
    if not project:
        return JsonResponse({"error": "Project not found"}, status=404)

    # Determine the current (latest) version of this project
    latest_project = get_latest_project_version(project)
    current_linkid = str(latest_project['_id'])

    # Check permissions using the latest project version (has up-to-date members)
    allowed = may_edit_project(latest_project, request)
    if not allowed:
        return JsonResponse({"error": "Permission denied"}, status=403)

    deleting_current = (version_id == current_linkid)
    deleter = get_current_user(request)

    # Read from the primary: a tag written a moment ago must not be missed.
    tagged = collection_handle_primary.find_one({'_id': ObjectId(version_id)})
    if publication_versions.is_protected(tagged):
        try:
            typed = json.loads(request.body or b'{}').get('confirm_project_name')
        except (ValueError, AttributeError):
            typed = None
        if not publication_versions.name_confirmed(tagged, typed):
            return JsonResponse({
                'error': 'This version is recorded as used in a publication. '
                         'Type the project name to delete it.',
                'publication': tagged[publication_versions.FIELD].get('publication'),
                'project_name': tagged.get('project_name'),
            }, status=409)

    # this version's data is going away; any graph cached from it is dead weight
    invalidate_project_coamp_graphs(version_id)

    # The chain, and what deleting this version does to it. None when the
    # documents carry no pointers -- 26 such documents on dev, 0 on prod,
    # measured 2026-08-27 -- and then the array decides, exactly as before.
    chain_members = lineage.chain_members(collection_handle, latest_project,
                                          lineage.POINTER_PROJECTION)
    plan = lineage.plan_deletion(chain_members, version_id)

    # Recorded here rather than at each branch below: this is the last point
    # where every deletion shape still shares a code path, and the record has
    # to exist before the first write whichever shape it turns out to be. The
    # victim document is fetched for the snapshot because latest_project is the
    # head, which for an old-version delete is a different document.
    victim = collection_handle.find_one({'_id': ObjectId(version_id)}) or latest_project
    # Both documents' file ids are read further down, after the chain has
    # started to change. A document without its rows makes that read raise
    # (project_samples), so ask now, while refusing still leaves nothing
    # half-done.
    project_samples.rows_for_files(victim)
    project_samples.rows_for_files(latest_project)
    if project_samples.MODE == project_samples.SAMPLES:
        # The same for the rest of the chain, whose rows are read there too.
        _files_others_need(victim)
    delete_event = provenance.record(
        audit_log_handle, provenance.DELETE_VERSION, request.user, victim,
        intended={'status': TOMBSTONE,
                  'deleting_current': deleting_current,
                  'promoting': str(plan.promoted_id) if plan is not None
                               and plan.promoted_id is not None else None},
        chain_size=len(chain_members) if chain_members else 1,
        head_project_id=str(latest_project.get('_id')))

    if deleting_current:
        prev_versions_list = latest_project.get('previous_versions', [])

        if plan is not None:
            promoted_id = plan.promoted_id
        elif prev_versions_list:
            promoted_id = lineage.resolve_id(
                _previous_version_linkid(prev_versions_list[-1]))
            if promoted_id is None:
                # An unpointered document whose array holds only the
                # pre-April-2024 encoding, where the whole entry was
                # serialised into the linkid.  Falling through would take the
                # terminal branch and purge a payload this project's history
                # says has a predecessor -- which is the opposite of what the
                # caller asked for.  Stop instead, and let the backfill give
                # this chain pointers.
                logging.error(
                    f"Refusing to delete {current_linkid}: it has "
                    f"{len(prev_versions_list)} previous version(s) but none "
                    f"of them names a usable id, and the document has no "
                    f"lineage pointers to read instead.")
                return JsonResponse(
                    {"error": "This project's version history cannot be read, "
                              "so the version was not deleted. Please contact "
                              "an administrator."},
                    status=409)
        else:
            promoted_id = None

        if promoted_id is not None:
            # Case 2: promote the highest surviving ordinal to current
            prev_linkid = str(promoted_id)

            # Build the new previous_versions for the promoted version (exclude itself).
            # _previous_version_linkid() rather than pv['linkid'] because the
            # pre-April-2024 entries are JSON strings, not dicts, and a bare
            # subscript raises on them.
            new_prev_versions = [
                pv for pv in prev_versions_list
                if str(_previous_version_linkid(pv)) != prev_linkid
            ]

            # Carry the project's own fields onto the version taking its
            # place. The set is read from project_fields, not written out here:
            # a literal list is a second place to remember, and the one time it
            # was not remembered is why project_downloads went missing from
            # every promotion for as long as the feature existed. Which fields
            # belong to the project, and which two are deliberately left where
            # they were earned, are stated there next to the measurements that
            # settled them.
            metadata_to_copy = {field: latest_project[field]
                                for field in project_fields.CARRIED_ON_PROMOTION
                                if field in latest_project}

            # Promote the previous version to the live head of the chain.
            # (The reverse operation is called "Un-delete" only because
            # 'delete' means "not the live document" -- see project_status.)
            #
            # is_latest moves backwards along a chain whose pointers do not
            # change, so the promoted version ends up flagged is_latest while
            # still carrying a next_version_id -- pointing at the tombstone it
            # has just outlived. That is the intended shape: position and
            # structure are different questions.
            update_fields = {
                **status_flags(LIVE),
                'previous_versions': new_prev_versions,
            }
            if plan is not None:
                update_fields['is_latest'] = True
            update_fields.update(metadata_to_copy)

            # A separate event from the delete: promotion is the half that
            # changes which document the project's URL resolves to, and the
            # 2026-08 chain repairs needed to know which version had been
            # promoted, not merely that something had been deleted.
            promoted_before = collection_handle.find_one({'_id': ObjectId(prev_linkid)})
            if promoted_before is not None:
                # Its file ids are read after the promotion below; refuse a
                # document without its rows before anything is written.
                project_samples.rows_for_files(promoted_before)
            promote_event = provenance.record(
                audit_log_handle, provenance.PROMOTE_VERSION, request.user,
                promoted_before,
                intended={'status': LIVE, 'is_latest': True},
                replacing_project_id=str(latest_project.get('_id')),
                fields_copied=sorted(metadata_to_copy))

            collection_handle.update_one(
                {'_id': ObjectId(prev_linkid)},
                {'$set': update_fields}
            )
            provenance.confirm(audit_log_handle, promote_event)

            promoted_found = collection_handle.find_one({'_id': ObjectId(prev_linkid)})
            promoted_project = promoted_found or {
                '_id': ObjectId(prev_linkid),
                **update_fields,
            }
            # A promoted version that cannot be read names no files of its own
            # here; the stand-in above carries only the fields just set, none
            # of them a file. What other documents still need comes from
            # _files_others_need, which reads the primary.
            promoted_file_ids = (set(version_file_ids(promoted_found))
                                 if promoted_found is not None else set())
            # Read before the tombstone replaces the document: a tombstone does
            # not carry the payload keys, so this is the last moment the ids
            # exist anywhere. See version_purge.
            pending_ids = version_purge.payload_ids_to_purge(
                latest_project, promoted_file_ids | _files_others_need(latest_project))
            tombstone = build_deleted_version_tombstone(
                latest_project,
                promoted_project,
                deleter,
                get_date(),
                is_latest=False if plan is not None else None,
                pending_payload_ids=pending_ids,
            )
            project_samples.replace_with_tombstone(
                collection_handle, ObjectId(current_linkid), tombstone)
            retarget_count = retarget_deleted_version_tombstones(
                collection_handle,
                current_linkid,
                prev_linkid,
            )

            # Update site statistics
            vis = normalize_visibility_field(latest_project.get('private', 'private'))
            project_removed(latest_project, vis)
            # The predecessor is the head of the chain now, so it is what a
            # search has to find. Reindexing only the deleted version would
            # take the whole project out of search results: the version that
            # was indexed is gone, and the one that replaced it was never
            # indexed as a head.
            project_content_changed(prev_linkid)

            version_purge.start(current_linkid, pending_ids, delete_event,
                                outcome='promoted',
                                promoted_project_id=str(prev_linkid),
                                tombstones_retargeted=retarget_count)

            logging.info(
                f"Deleted current version {current_linkid}, promoted {prev_linkid} "
                f"to current; queued {len(pending_ids)} GridFS files for "
                f"removal; retargeted {retarget_count} tombstones"
            )

            return JsonResponse({
                "success": True,
                "redirect": f"/project/{prev_linkid}"
            })
        else:
            # Case 3: nothing survives to be promoted.  The project becomes an
            # empty chain: its last version is a tombstone that keeps
            # is_latest, because an empty project still has a current version
            # to render and to restore into -- it just has no payload behind
            # it.  There is nowhere to redirect, so the tombstone carries no
            # redirect_to_project and /project/<id> resolves to the deleted
            # version rather than forwarding.
            #
            # This path used to write the marker by hand and skip everything
            # else: no GridFS purge, no payload_purged, no redirect. The
            # document it left classified as SUPERSEDED and stayed resolvable
            # with its entire payload still stored and still billed, while the
            # log line said "project fully removed".
            pending_ids = version_purge.payload_ids_to_purge(
                latest_project, _files_others_need(latest_project))
            tombstone = build_deleted_version_tombstone(
                latest_project,
                None,
                deleter,
                get_date(),
                is_latest=True if plan is not None else None,
                pending_payload_ids=pending_ids,
            )
            project_samples.replace_with_tombstone(
                collection_handle, ObjectId(current_linkid), tombstone)

            vis = normalize_visibility_field(latest_project.get('private', 'private'))
            project_removed(latest_project, vis)

            version_purge.start(current_linkid, pending_ids, delete_event,
                                outcome='chain_emptied')

            logging.info(
                f"Deleted last surviving version {current_linkid}; queued "
                f"{len(pending_ids)} GridFS files for removal. The project is "
                f"now an empty chain."
            )

            return JsonResponse({
                "success": True,
                "redirect": "/accounts/profile/"
            })
    else:
        # Case 1: deleting an old (non-current) version. Its neighbours in the
        # chain do not change and it keeps its ordinal: renumbering would break
        # every downstream version's position and invalidate every audit event
        # that names the old one.
        old_version = collection_handle.find_one({'_id': ObjectId(version_id)})
        if old_version is None:
            return JsonResponse({"error": "Version not found"}, status=404)

        # Remove from the current project's previous_versions array. The array
        # has no way to say "this version was deleted", so a deleted version
        # leaves it entirely -- which is why the pointer lineage is a superset
        # of the array from the first deletion onwards, and why I11 compares
        # the two across surviving versions only.
        new_prev_versions = [
            pv for pv in latest_project.get('previous_versions', [])
            if str(_previous_version_linkid(pv)) != version_id
        ]

        collection_handle.update_one(
            {'_id': latest_project['_id']},
            {'$set': {'previous_versions': new_prev_versions}}
        )

        latest_file_ids = set(version_file_ids(latest_project))
        pending_ids = version_purge.payload_ids_to_purge(
            old_version, latest_file_ids | _files_others_need(old_version))
        tombstone = build_deleted_version_tombstone(
            old_version,
            latest_project,
            deleter,
            get_date(),
            is_latest=plan.victim_keeps_head if plan is not None else None,
            pending_payload_ids=pending_ids,
        )
        project_samples.replace_with_tombstone(
            collection_handle, ObjectId(version_id), tombstone)

        version_purge.start(version_id, pending_ids, delete_event,
                            outcome='tombstoned_in_place')

        logging.info(
            f"Deleted old version {version_id} from history of project "
            f"{current_linkid}; queued {len(pending_ids)} GridFS files for removal"
        )

        return JsonResponse({
            "success": True,
            "redirect": f"/project/{current_linkid}"
        })


def project_update(request, project_name):
    """
    Updates the 'current' field for a project that has been updated
    current = False when a project is edited.
    update_date will be changed after project has been updated.
    """
    project = get_one_project_sans_runs(project_name)
    allowed = may_edit_project(project, request)
    if check_project_exists(project_name) and allowed:
        query = {'_id': project['_id']}
        ## 2 new fields: current, and update_date, $set will add a new field with the specified value.
        # The other half.  project_delete() ran first, so clearing 'current'
        # here completes the move from SOFT_DELETED to SUPERSEDED -- the old
        # head of the chain, still reachable by URL (utils.py:722).
        new_val = { "$set": {'current': status_flags(SUPERSEDED)['current'],
                             'status': status_after(current_flags(project), current=False),
                             'update_date': get_date()} }
        collection_handle.update_one(query, new_val)

        return redirect('profile')
    else:
        return HttpResponse("Project does not exist")


def download_file(url, save_path):
    # Send a GET request to the URL.  When the URL is this application's own
    # download endpoint (project re-aggregation refetches the old tarball), the
    # internal token identifies it to @download_gate; for any other host
    # internal_download_headers() returns {} and nothing is disclosed.
    response = requests.get(url, headers=internal_download_headers(url))

    # Raise an error for bad status codes
    response.raise_for_status()

    # Ensure the directory exists before writing the file
    save_dir = os.path.dirname(save_path)
    if save_dir:
        os.makedirs(save_dir, exist_ok=True)

    # Write the content to the specified file location
    with open(save_path, 'wb') as file:
        file.write(response.content)

    print(f"File downloaded successfully and saved to {save_path}")



def remove_samples_from_runs(runs, samples_to_remove):
    """
    Removes specified samples from the runs dictionary.

    Args:
        runs: Dictionary where keys are sample identifiers and values are arrays of feature objects
        samples_to_remove: List of sample identifiers to remove

    Returns:
        Updated runs dictionary with specified samples removed
    """
    # Create a copy of the runs dictionary to avoid modifying the original
    updated_runs = runs.copy()

    # Find keys to remove by matching Sample_name in the feature objects
    keys_to_remove = []
    for key, features in updated_runs.items():
        # Check if the array is not empty
        if features and len(features) > 0:
            # Get the sample name from the first feature
            sample_name = features[0].get('Sample_name')
            if sample_name in samples_to_remove:
                keys_to_remove.append(key)

    # Remove the identified keys
    for key in keys_to_remove:
        del updated_runs[key]

    return updated_runs


def create_name_map_from_old_metadata(old_extra_metadata, output_dir):
    """
    Creates a name map TSV from old_extra_metadata dict (already stored in DB).

    old_extra_metadata has the shape:
        {sample_name: {"sample_name_alias": "...", ...other cols...}, ...}

    Returns the path to the written TSV, or None if no alias data found.
    """
    import pandas as pd

    if not old_extra_metadata:
        return None

    rows = get_retained_name_map_rows(old_extra_metadata)

    if not rows:
        logging.warning(
            "Retained metadata has no recoverable original-to-alias name map"
        )
        return None

    os.makedirs(output_dir, exist_ok=True)
    name_map_path = os.path.join(output_dir, 'sample_name_map.tsv')
    pd.DataFrame(rows, columns=['sample_name', 'sample_name_alias']).to_csv(
        name_map_path, sep='\t', index=False, header=False
    )
    logging.info(f"Created name map from retained metadata with {len(rows)} entries at: {name_map_path}")
    return name_map_path


def get_metadata_remap_edit_context(project):
    """Build the edit-page state for retaining and reapplying metadata aliases."""
    has_metadata = has_sample_metadata(project)
    old_metadata = get_extra_metadata_from_project(project) if has_metadata else {}
    has_alias = has_retained_alias_metadata(old_metadata)
    has_reusable_map = bool(get_retained_name_map_rows(old_metadata))

    # Sample identities and current coverage let the page show what metadata is
    # already attached, and let the browser compute — before anything is
    # uploaded — how much of the project a newly selected sheet would cover.
    coverage = metadata_coverage(project)

    return {
        'has_existing_metadata': has_metadata,
        'old_metadata_has_alias': has_reusable_map,
        'old_metadata_alias_requires_reupload': has_alias and not has_reusable_map,
        'sample_name_remap_enabled': (
            has_reusable_map
            and infer_metadata_remap_enabled(project, old_metadata)
        ),
        'metadata_sample_names': project_sample_names(project),
        'metadata_coverage_total': coverage['total'],
        'metadata_coverage_covered': coverage['covered'],
        'metadata_coverage_percent': (
            round(100.0 * coverage['covered'] / coverage['total'], 1)
            if coverage['total'] else 0.0
        ),
        'existing_metadata_preview': existing_metadata_preview(project),
    }


def create_name_map_from_metadata(metadata_file, output_dir):
    """
    Creates a 2-column name map file from metadata file containing sample_name and sample_name_alias columns.
    
    Args:
        metadata_file: The uploaded metadata file (CSV, TSV, or XLSX)
        output_dir: Directory where the name map file should be saved
        
    Returns:
        str: Path to the created name map file, or None if sample_name_alias column not found
    """
    import pandas as pd
    
    if not metadata_file:
        logging.warning("No metadata file provided for name map creation")
        return None
    
    try:
        # Ensure output directory exists
        os.makedirs(output_dir, exist_ok=True)
        
        # Reset file pointer to the beginning (in case it was already read)
        if hasattr(metadata_file, 'seek'):
            metadata_file.seek(0)
        
        # Read the metadata file based on extension
        file_name = metadata_file.name.lower()
        
        if file_name.endswith('.xlsx'):
            # For Excel files, reset again just before reading
            if hasattr(metadata_file, 'seek'):
                metadata_file.seek(0)
            df = pd.read_excel(metadata_file, dtype=str)
        elif file_name.endswith('.csv'):
            # For CSV files, reset again just before reading
            if hasattr(metadata_file, 'seek'):
                metadata_file.seek(0)
            df = pd.read_csv(metadata_file, dtype=str)
        elif file_name.endswith('.tsv'):
            # For TSV files, reset again just before reading
            if hasattr(metadata_file, 'seek'):
                metadata_file.seek(0)
            df = pd.read_csv(metadata_file, delimiter='\t', dtype=str)
        else:
            logging.error(f"Unsupported metadata file format: {file_name}")
            return None
        
        # Normalize column names to lowercase for case-insensitive matching
        df.columns = df.columns.str.strip()
        column_map = {col: col.lower() for col in df.columns}
        df_lower = df.rename(columns=column_map)
        
        # Check if both required columns exist
        if 'sample_name' not in df_lower.columns:
            logging.error("Metadata file missing 'sample_name' column")
            return None
            
        if 'sample_name_alias' not in df_lower.columns:
            logging.warning("Metadata file missing 'sample_name_alias' column - no name map created")
            return None
        
        # A metadata table downloaded after remapping has sample_name set to the
        # current alias. Prefer AmpRepo's preserved original identity when it is
        # present so the round trip still produces original -> alias.
        source_names = df_lower['sample_name']
        if 'original_sample_name' in df_lower.columns:
            preserved_names = df_lower['original_sample_name']
            has_preserved_name = (
                preserved_names.notna()
                & preserved_names.astype(str).str.strip().ne('')
            )
            source_names = preserved_names.where(has_preserved_name, source_names)

        name_map_df = pd.DataFrame({
            'sample_name': source_names,
            'sample_name_alias': df_lower['sample_name_alias'],
        })
        
        # Remove rows with missing values in either column
        name_map_df = name_map_df.dropna()
        name_map_df['sample_name'] = name_map_df['sample_name'].astype(str).str.strip()
        name_map_df['sample_name_alias'] = name_map_df['sample_name_alias'].astype(str).str.strip()
        name_map_df = name_map_df[
            name_map_df['sample_name'].ne('')
            & name_map_df['sample_name_alias'].ne('')
            & name_map_df['sample_name'].ne(name_map_df['sample_name_alias'])
        ].drop_duplicates()

        conflicting_originals = (
            name_map_df.groupby('sample_name')['sample_name_alias'].nunique() > 1
        ).any()
        conflicting_aliases = (
            name_map_df.groupby('sample_name_alias')['sample_name'].nunique() > 1
        ).any()
        if conflicting_originals or conflicting_aliases:
            logging.error("Metadata contains an ambiguous sample-name alias map")
            return None
        
        if name_map_df.empty:
            logging.warning("No valid sample_name/sample_name_alias pairs found in metadata")
            return None
        
        # Save as tab-separated file (2 columns)
        name_map_path = os.path.join(output_dir, 'sample_name_map.tsv')
        name_map_df.to_csv(name_map_path, sep='\t', index=False, header=False)
        
        logging.info(f"Created name map file with {len(name_map_df)} entries at: {name_map_path}")
        return name_map_path
        
    except Exception as e:
        logging.error(f"Error creating name map from metadata: {e}")
        logging.exception(e)
        return None


def edit_project_without_reversioning(request, project_name, project, form_dict, form, metadata_file, samples_to_remove, old_privacy, new_privacy):
    """
    Handle simple project edits that don't require creating a new version:
    - Title (project_name)
    - Description
    - Membership (project_members)
    - Version strings (AA_version, AC_version, ASP_version)
    - Metadata updates

    Sample removal is handled here too, but no longer reaches it from the edit
    form: removals now version the project.  The in-place removal below is the
    fallback for the one case where the versioning path declines to run -- a
    "replace entire project" submitted with no file, where there is nothing to
    aggregate and edit_project_into_new_version returns None.
    """
    if 'file' in form_dict:
        runs = samples_to_dict(form_dict['file'])
    else:
        runs = 0

    if check_project_exists(project_name):
        new_project_name = form_dict['project_name']

        logging.info(f"project name: {project_name}  change to {new_project_name}")
        # A copy, to avoid holding a reference to the original.  An emptied
        # project's metadata edit reaches here with a tombstone, which has no
        # rows: rows() reads that as none, and refuses a document loaded
        # without them.
        current_runs = dict(project_samples.rows(project))

        if runs != 0:
            # Stored in the current spelling: nothing repairs old ones on a read.
            current_runs.update(replace_underscore_keys(runs))
        query = {'_id': ObjectId(project_name)}
        try:
            alias_name = form_dict['alias']
        except:
            print('no alias to be found')
            alias_name = None

        old_extra_metadata = get_extra_metadata_from_project(project)
        current_runs = process_metadata_no_request(current_runs, metadata_file=metadata_file, old_extra_metadata=old_extra_metadata)

        if project.get('sample_data', False) and samples_to_remove and len(samples_to_remove) > 0:
            current_runs = remove_samples_from_runs(current_runs, samples_to_remove)

        # sample_data is a per-sample summary derived from runs: the project
        # page's table reads its counts, and the search placeholders and feature
        # index read its Cancer_type / Sample_type / Tissue_of_origin for samples
        # stored with no feature rows.  It is rebuilt from the runs this edit
        # stores, exactly as store_page_fields builds it.  Carrying the old copy
        # forward left it behind every metadata sheet: on prod 2026-12-10 the
        # cached cancer type of 2,397 samples in 5 public projects was blank
        # while their feature rows had one.  Nothing displayed the stale cells
        # then (prod held no sample with an empty feature list), but every
        # reader of the cache would have.
        # replace_underscore_keys returns copies, which replace_space_to_underscore
        # may rename in place: the runs written below keep their stored spellings.
        # It also makes a numeric Sample_name a string, which the table needs to
        # sort the names of a document stored that way.
        sample_data = sample_data_from_feature_list(replace_space_to_underscore(
            replace_underscore_keys(
                {key: [feature for feature in features or [] if isinstance(feature, dict)]
                 for key, features in current_runs.items()})))

        # Remove any project members from the subscribers list
        current_subscribers = project.get('subscribers', [])
        updated_subscribers = [email for email in current_subscribers if email not in form_dict['project_members']]

        new_val = {"$set": {'project_name': new_project_name,
                            'description': form_dict['description'], 'date': get_date(),
                            'private': normalize_visibility_field(form_dict['private']),
                            'sample_data': sample_data,
                            'sample_count': len(current_runs),
                            'project_members': form_dict['project_members'],
                            'subscribers': updated_subscribers,
                            'publication_link': form_dict['publication_link'],
                            'Oncogenes': get_project_oncogenes(current_runs),
                            # Recomputed alongside Oncogenes: both are derived
                            # from the run set, and an edit that changes the
                            # samples changes both.  Leaving this out left the
                            # project's classifications describing the sample
                            # set it had at creation.
                            'Classification': get_project_classifications(current_runs),
                            'alias_name': alias_name,
                            'keep_current': bool(form_dict.get('keep_current'))}}

        if project.get('sample_data', False) and samples_to_remove and len(samples_to_remove) > 0:
            new_val["$unset"] = {'metadata_stored': ""}

        # After form_dict is created and before new_val is defined
        for version_field in ['ASP_version', 'AA_version', 'AC_version', 'CoRAL_version']:
            value = form.cleaned_data.get(version_field, 'NA').strip()
            if value and value != 'NA':
                # Add to new_val to be saved in mongo
                new_val.setdefault('$set', {})[version_field] = value

        if form.is_valid():
            try:
                project_samples.save_rows(collection_handle, query, current_runs,
                                          set_fields=new_val['$set'],
                                          unset_fields=new_val.get('$unset', {}),
                                          read_from_doc=project)
            except project_samples.SaveConflict:
                # Nothing of this edit was stored. form_dict_for_edit() has
                # taken the alias off the project to hand it over: put it back.
                if project.get('alias_name'):
                    collection_handle.update_one(
                        {**query, 'alias_name': None},
                        {'$set': {'alias_name': project['alias_name']}})
                return _render_edit_project_page(
                    request, project, form, status=409,
                    alert_message='Someone else saved this project at the same moment, so '
                                  'your changes were not saved. Please reload the page and '
                                  'make them again.')
            # Visibility is the project's, not this version's: older versions
            # must not keep a setting the owner has just changed.
            lineage.sync_chain_visibility(
                collection_handle_primary, query['_id'],
                normalize_visibility_field(form_dict['private']))

            # Update site statistics -------------------------------------------
            # Determine whether any samples were actually removed.
            samples_were_removed = (
                samples_to_remove
                and len(samples_to_remove) > 0
                and len(current_runs) != project_samples.sample_count(project)
            )
            if samples_were_removed:
                # Samples were removed (possibly alongside a privacy change).
                # We must:
                #   1. Subtract the OLD project's full contribution from stats.
                #   2. Add back the NEW project (fewer samples, potentially new privacy).
                old_visibility = normalize_visibility_field(old_privacy)
                new_visibility = normalize_visibility_field(new_privacy)

                # Build an in-memory snapshot of the updated project for adding stats.
                updated_project_snapshot = project_samples.set_rows(
                    dict(project), current_runs)
                updated_project_snapshot['private'] = normalize_visibility_field(form_dict['private'])

                project_removed(project, old_visibility)
                project_changed(updated_project_snapshot, new_visibility)
                logging.debug(
                    f"Site stats updated after sample removal: "
                    f"{project_samples.sample_count(project)} → {len(current_runs)} samples"
                )
            else:
                # No samples removed – only a potential privacy change.
                project_visibility_changed(project, old_privacy, new_privacy)
            # ------------------------------------------------------------------

            logging.debug("Updated collection_handle with new data")
            # Audit log: record the edit_project (no new version) event.
            # Use the stored linkid (not the URL param) to build the correct S3 URI.
            _aa = form.cleaned_data.get('AA_version', '') or project.get('AA_version', 'NA')
            _ac = form.cleaned_data.get('AC_version', '') or project.get('AC_version', 'NA')
            _asp = form.cleaned_data.get('ASP_version', '') or project.get('ASP_version', 'NA')
            _sample_count = len(current_runs)   # use updated count, not stale project field
            _linkid = str(project.get('linkid', project_name))
            log_project_audit_event(
                user=request.user,
                project_uuid=_linkid,
                project_name=new_project_name,
                is_new_version=False,
                aa_version=_aa,
                ac_version=_ac,
                asp_version=_asp,
                s3_uri=_get_project_s3_uri(_linkid),
                event_type=AUDIT_EVENT_EDIT_NO_VERSION,
                sample_count=_sample_count,
            )

            # Clean up large objects before redirect
            del project
            del current_runs
            del old_extra_metadata

            return redirect('project_page', project_name=project_name)
        else:
            raise Http404()

    else:
        return HttpResponse("Project does not exist")


def _process_edit_and_notify(file_fps, placeholder_project_id, project_data_path, temp_directory,
                             form_data, user, extra_metadata_file_fp,
                             previous_versions, previous_views, old_subscribers, old_project_data,
                             download_url, samples_to_remove, replace_project, remap_sample_names,
                             reaggregate_project=False, oldFeatured=False, rollback_project_id=None,
                             old_extra_metadata=None, keep_members=None):
    """
    Wrapper function for edit operations that handles notification and then calls _process_and_aggregate_files.
    This runs in a background thread for edit operations.
    
    Args:
        file_fps: List of file paths to aggregate (mutable list, will be modified)
        placeholder_project_id: Project ID to update
        project_data_path: Path to project data directory
        temp_directory: Temporary directory for aggregation
        form_data: Form data dictionary
        user: User object
        extra_metadata_file_fp: Path to extra metadata file
        previous_versions: List of previous project versions
        previous_views: List containing [views, downloads] counts
        old_subscribers: List of subscriber emails
        old_project_data: Old project data for subscriber notification
        download_url: URL to download old project file
        samples_to_remove: List of sample names to remove from old project
        replace_project: Boolean indicating if we should replace the entire project (skip download)
        remap_sample_names: Boolean indicating if we should create a name map for sample remapping
        reaggregate_project: Boolean indicating if we should reaggregate the project without new files
        oldFeatured: Boolean indicating if the old project was featured (to be transferred to new version)
    """
    try:
        logging.info(f"_process_edit_and_notify - starting for project {placeholder_project_id} (reaggregate_project={reaggregate_project})")
        
        # Create name map file if remapping is requested
        name_map_file_path = None
        if remap_sample_names:
            temp_name_map_dir = f"tmp/name_map_{placeholder_project_id}"
            try:
                if extra_metadata_file_fp:
                    # New metadata file uploaded - derive name map from it
                    logging.info(f"Creating name map from metadata file: {extra_metadata_file_fp}")
                    os.makedirs(temp_name_map_dir, exist_ok=True)
                    with open(extra_metadata_file_fp, 'rb') as metadata_file:
                        name_map_file_path = create_name_map_from_metadata(metadata_file, temp_name_map_dir)
                elif old_extra_metadata:
                    # Retaining old metadata - derive name map from stored sample metadata
                    logging.info("Creating name map from retained (old) metadata")
                    name_map_file_path = create_name_map_from_old_metadata(old_extra_metadata, temp_name_map_dir)

                if name_map_file_path:
                    logging.info(f"Name map file created at: {name_map_file_path}")
                else:
                    logging.warning("Failed to create name map file - sample_name_alias column may be missing")
            except Exception as e:
                logging.error(f"Error creating name map file: {e}")
                logging.error(traceback.format_exc())
                # Continue without name map - it's optional
        
        # Removing every sample leaves nothing to aggregate, so there is nothing
        # to fetch the old archive for either. Decided here, while file_fps still
        # holds only what the user uploaded -- the old archive is appended to it
        # below, after which "did they upload anything?" can no longer be asked.
        empty_edit = removes_every_sample(old_project_data, samples_to_remove,
                                          file_fps)

        # Download old project file if not replacing the entire project
        download_path = os.path.join(project_data_path, 'download.tar.gz')

        if empty_edit:
            logging.info(f"Project {placeholder_project_id}: edit removes every "
                         f"sample ({samples_to_remove}); skipping the old-archive "
                         f"download, there is nothing to aggregate it with")
        elif replace_project and not samples_to_remove:
            logging.info("Skipping old project download - replacing entire project")
        else:
            # The old archive always goes in whole.  Removing samples is the
            # aggregator's job (exclude_samples), so there is nothing for the
            # site to rewrite first: the sample's rows live in cohort-level
            # classification tables that only the merge can filter correctly.
            if samples_to_remove:
                logging.info(f"Aggregation will exclude samples: {samples_to_remove}")
            try:
                os.makedirs(project_data_path, exist_ok=True)
            except Exception as e:
                logging.error(f'Failed to make directory {project_data_path}: {e}')

            try:
                logging.info(f"Downloading old project from {download_url}")
                download_file(download_url, download_path)
                file_fps.append(download_path)
                logging.info(f"Successfully downloaded old project to {download_path}")
            except Exception as e:
                logging.error(f'Failed to download the old project file: {e}')
                # Continue without the old project file - user might be replacing it
        
        logging.info(f"Files to aggregate: {file_fps}")
        
        # Track files to clean up after aggregation
        files_to_cleanup = []
        if name_map_file_path:
            files_to_cleanup.append(name_map_file_path)
        if not replace_project:
            # Add downloaded old project file
            if os.path.exists(download_path):
                files_to_cleanup.append(download_path)
        
        # Call _process_and_aggregate_files to do the actual aggregation and project creation.
        # Passing audit_event_type causes the audit log to be written inside
        # upload_file_to_s3 once the S3 upload finishes, so the real file size is captured.
        _process_and_aggregate_files(
            file_fps,
            placeholder_project_id,
            project_data_path,
            temp_directory,
            form_data,
            user,
            extra_metadata_file_fp,
            name_map_file_path,
            previous_versions=previous_versions,
            previous_views=previous_views,
            old_subscribers=old_subscribers,
            audit_event_type=AUDIT_EVENT_EDIT_NEW_VERSION,
            oldFeatured=oldFeatured,
            rollback_project_id=rollback_project_id,
            old_extra_metadata=old_extra_metadata,
            exclude_samples=samples_to_remove,
            empty_edit=empty_edit,
            # Read before the edit cleared it from the database.
            rollback_alias=old_project_data.get('alias_name'),
            keep_members=keep_members,
        )

        # Clean up temporary files (downloaded old project and name map) after aggregation
        for file_path in files_to_cleanup:
            try:
                if os.path.exists(file_path):
                    os.remove(file_path)
                    logging.info(f"Cleaned up temporary file: {file_path}")
                # If it's a directory (like name map directory), remove it
                elif os.path.isdir(file_path):
                    shutil.rmtree(file_path)
                    logging.info(f"Cleaned up temporary directory: {file_path}")
            except Exception as e:
                logging.warning(f"Failed to clean up file {file_path}: {e}")

        # Also clean up the name map directory if it exists
        if name_map_file_path:
            try:
                temp_name_map_dir = os.path.dirname(name_map_file_path)
                if os.path.exists(temp_name_map_dir) and temp_name_map_dir.startswith('tmp/name_map_'):
                    shutil.rmtree(temp_name_map_dir)
                    logging.info(f"Cleaned up name map directory: {temp_name_map_dir}")
            except Exception as e:
                logging.warning(f"Failed to clean up name map directory: {e}")

        # Drop the superseded version's cached co-amplification graph(s). The new
        # version has a new ID, so those entries are unreachable from here on.
        if rollback_project_id:
            invalidate_project_coamp_graphs(rollback_project_id)

        # Notify subscribers after aggregation
        try:
            from .user_preferences import notify_subscribers_of_project_update

            # Check if aggregation was successful by looking at the project status
            result_project = collection_handle.find_one({'_id': ObjectId(placeholder_project_id)})
            aggregation_failed = (not result_project) or result_project.get('aggregation_failed', False)
            new_sample_count = (0 if aggregation_failed
                                else result_project['sample_count'] if 'sample_count' in result_project
                                else project_samples.sample_count(result_project))

            if not aggregation_failed:
                # Aggregation succeeded - notify subscribers
                notify_subscribers_of_project_update(old_project_data, placeholder_project_id, new_sample_count)
                logging.info(f"Successfully notified subscribers for project {placeholder_project_id}")
            else:
                logging.info(f"Skipping subscriber notification due to aggregation failure for project {placeholder_project_id}")

        except Exception as e:
            logging.error(f"Failed to notify subscribers of project update for {placeholder_project_id}: {str(e)}")
            logging.error(traceback.format_exc())
            # Don't fail the entire operation just because notification failed
        
        logging.info(f"_process_edit_and_notify - completed for project {placeholder_project_id}")
        
    except Exception as e:
        logging.error(f"Error in _process_edit_and_notify for project {placeholder_project_id}: {str(e)}")
        logging.error(traceback.format_exc())
        # The error will be logged, and the project status will reflect the failure
        # (handled by _process_and_aggregate_files)


def drop_prefilled_versions(form_data, old_project):
    """Reset version fields the user left at the edit page's pre-filled value.

    The edit page pre-fills AA/AC/AS-p versions with the old version's stored
    values, and build_project_document() treats any non-NA form value as typed
    by the user, unioning it with what the new data holds. When the upload
    replaces the project, those values describe data that is gone, so a
    project re-run with a newer tool would keep listing the old version too.

    Append and reaggregate keep the old samples, so the carried value still
    describes some of the data; only replace calls this. A value the user
    actually changed is kept.
    """
    for key in ('AA_version', 'AC_version', 'ASP_version'):
        submitted = str(form_data.get(key, '') or '').strip()
        prefilled = str(old_project.get(key, '') or '').strip()
        if submitted and submitted == prefilled:
            form_data[key] = 'NA'


def previous_version_entry(project):
    """The previous_versions[] entry recording *project* as the version an edit supersedes."""
    return {
        'date': str(project['date']),
        'linkid': str(project['linkid']),
        'ASP_version': project.get('ASP_version', 'NA'),
        'AA_version': project.get('AA_version', 'NA'),
        'AC_version': project.get('AC_version', 'NA'),
        'aggregator_version': project.get('aggregator_version', 'NA'),
        'Reconstruction_tools': project.get('Reconstruction_tools', 'NA'),
        'CoRAL_version': project.get('CoRAL_version', 'NA'),
    }


def insert_new_version_placeholder(temp_proj_id, project_name, user, visibility):
    """Insert the LIVE placeholder an edit's new version occupies while it aggregates.

    visibility is an already-normalised visibility string.

    The aggregator is handed temp_proj_id as the project name, so the archive it
    writes carries this document's id; _process_and_aggregate_files later fills
    the same document in place.
    """
    authenticated = user.is_authenticated
    _now = get_date()
    placeholder_project = {
        '_id': ObjectId(temp_proj_id),
        'project_name': f"{project_name} (Processing...)",
        'original_project_name': project_name,
        'linkid': temp_proj_id,
        'FINISHED?': False,
        'aggregation_in_progress': True,
        'created_at': datetime.datetime.now(),
        'date_created': _now,
        'date': _now,
        'update_date': _now,
        'owner': user.username if authenticated else 'anonymous',
        'private': visibility,
        'sample_count': 0,
        **status_flags(LIVE),  # the new version becomes the chain head
        # Seed project_members with the owner so the profile page query finds this
        # placeholder immediately and access-control lets the owner view/delete it
        # even if aggregation fails before _process_and_aggregate_files can update it.
        'project_members': list(filter(None, {
            user.username if authenticated else None,
            getattr(user, 'email', None) if authenticated else None,
        })),
    }
    project_samples.set_rows(placeholder_project, {})
    project_samples.insert_version(collection_handle, placeholder_project)
    # Index-only, deliberately.  The placeholder is LIVE from this
    # moment, so it is indexable, and an indexable project with no
    # manifest row makes index_coverage() report the index incomplete --
    # which switches every search on the site back to the slow path
    # until aggregation finishes.  It holds no runs yet, so this writes
    # a manifest row and zero feature rows.  It must NOT go through
    # project_changed(): that also counts the project in
    # site_statistics, and the real document is counted when
    # aggregation finishes, so the placeholder would be counted twice.
    project_content_changed(ObjectId(temp_proj_id))


def restore_superseded_version(project_id, alias=None):
    """Put back the version project_update/project_delete just retired, when its
    replacement could not even be started. *alias* is the one the edit took from it."""
    try:
        restored = dict(status_flags(LIVE))
        if alias:
            restored['alias_name'] = alias
        collection_handle.update_one(
            {'_id': ObjectId(project_id)},
            {'$set': restored,
             '$unset': {'delete_user': '', 'delete_date': ''}}
        )
        # project_delete already ran, which took this project out of the
        # index.  Restoring it to LIVE without putting the rows back
        # leaves the index short of a live project for good.
        project_content_changed(ObjectId(project_id))
    except Exception as rb_err:
        logging.error(f"Failed to rollback old project {project_id}: {rb_err}")


def edit_project_into_new_version(request, project_name, project, form_dict, form, metadata_file,
                                   samples_to_remove, remap_sample_names, file_fps, temp_proj_id, 
                                   project_data_path, reaggregate_project=False, keep_members=None):
    """
    Handle project edits that require creating a new version:
    - Adding new samples
    - Uploading new data files
    - Running aggregator

    keep_members: the new version's member list, when the person uploading shouldn't be added
    to it. They're still its creator: that field says who ran each version.
    """
    try:
        files = request.FILES.getlist('document')
        
        # Ensure the directory exists
        os.makedirs(project_data_path, exist_ok=True)
        
        for file in files:
            try:
                # Save the file manually instead of using fs.save() to avoid temp file issues in Docker
                file_path = os.path.join(project_data_path, file.name)
                with open(file_path, 'wb') as destination:
                    # If file is in memory, it has chunks()
                    if hasattr(file, 'chunks'):
                        for chunk in file.chunks():
                            destination.write(chunk)
                    # Otherwise read the file directly
                    else:
                        destination.write(file.read())
                logging.info(f"Successfully saved file to {file_path}")
                file_fps.append(file_path)

                # Reset file pointer if possible, in case file is reused later
                if hasattr(file, 'seek'):
                    try:
                        file.seek(0)
                    except:
                        pass  # File may not support seeking or may be closed
            except Exception as e:
                logging.error(f"Error saving file {file.name}: {e}", exc_info=True)
                raise

    except:
        print('no file uploaded')

    # Prepare download URL for old project (download will happen in background thread)
    download_url = f'http://localhost:8000/project/{project["linkid"]}/download'
    
    # Check if user wants to replace the entire project
    # Read from new 3-way radio button (project_mode) or legacy field
    replace_project = False
    try:
        project_mode = request.POST.get('project_mode', '')
        if project_mode == 'replace' or request.POST.get('replace_project') == 'on':
            replace_project = True
            print('Replacing project with new uploaded file')
    except:
        pass

    try:
        request_file = request.FILES.get('document')
    except:
        request_file = None

    # Check if we have files to aggregate
    if len(file_fps) > 0 or not replace_project:
        # Its rows are needed below. Without them, stop while it is still live.
        project_samples.rows(project)
        # mark the current project as updated
        update_project = project_update(request, project_name)
        # mark current project as deleted as well
        delete_project = project_delete(request, project_name)

        ## get list of previous versions before this and insert it along with the _create project function .
        new_prev_versions = []
        if 'previous_versions' in project:
            new_prev_versions = project['previous_versions']

        ## update for current
        new_prev_versions.append(previous_version_entry(project))

        # Carried forward from the version being superseded, and absent when
        # that version is a tombstone -- re-populating an emptied project (T9)
        # builds the new version on top of one. Zero is what the counters mean
        # there: the payload they counted views and downloads of is gone, and
        # _create_project's own default for a project with no predecessor is
        # the same [0, 0].
        views = project.get('views', 0)
        downloads = project.get('downloads', 0)
        # Preserve subscribers from the old project version
        old_subscribers = project.get('subscribers', [])
        # Remove any new project members from the subscribers list
        old_subscribers = [email for email in old_subscribers if email not in form_dict['project_members']]
        # create a new one with the new form
        extra_metadata_file_fp = save_metadata_file(request, project_data_path)
        ## get extra metadata from csv first (if exists in old project), add it to the new proj
        old_extra_metadata = get_extra_metadata_from_project(project)

        # Check if user wants to retain old metadata (and no new file was uploaded)
        retain_old_metadata = request.POST.get('retain_old_metadata', 'false').lower() == 'true'
        if not retain_old_metadata or extra_metadata_file_fp:
            old_extra_metadata = None

        oldFeatured = project.get('featured', False)

        temp_directory = os.path.join('./tmp/', str(temp_proj_id))

        try:
            insert_new_version_placeholder(
                temp_proj_id, form_dict['project_name'], request.user,
                normalize_visibility_field(form_dict.get('private', 'private')))
            logging.info(f"EditProject - placeholder insert complete for new version {temp_proj_id}")
            # Audit log is written inside _process_and_aggregate_files after aggregation
            # completes (or fails), so it captures the real S3 URI, file size, and sample count.
            # Save form data for the background thread
            form_data = dict(request.POST)
            # Convert lists to single values for QueryDict compatibility
            for key, value in form_data.items():
                if isinstance(value, list) and len(value) == 1:
                    form_data[key] = value[0]
            # edit_project_page puts the old alias into form_dict when the user
            # left the alias field blank; request.POST still carries the empty
            # string.
            # Sync the alias explicitly so the background thread gets the right value.
            form_data['alias'] = form_dict.get('alias', '')
            if replace_project:
                drop_prefilled_versions(form_data, project)

            logging.info(f"EditProject - start background thread to _process_edit_and_notify")
            _thread_executor.submit(
                _process_edit_and_notify,
                file_fps, temp_proj_id, project_data_path, temp_directory,
                form_data, request.user, extra_metadata_file_fp,
                new_prev_versions, [views, downloads], old_subscribers, project,
                download_url, samples_to_remove, replace_project, remap_sample_names,
                reaggregate_project=reaggregate_project,
                oldFeatured=oldFeatured,
                rollback_project_id=str(project['linkid']),
                task_label=f'Project Edit: {temp_proj_id}',
                old_extra_metadata=old_extra_metadata,
                keep_members=keep_members,
            )
            logging.info(f"EditProject - finished launch of background thread")

            return redirect('project_page', project_name=temp_proj_id)
        
        except Exception as e:
            logging.error(f"Error during project edit setup: {str(e)}")
            logging.error(traceback.format_exc())
            
            # Clean up the failed placeholder if it was inserted
            try:
                project_samples.delete_version(collection_handle, {'_id': ObjectId(temp_proj_id)})
                # The placeholder was indexed on insert; the document is gone
                # now, so this re-read finds nothing and drops its rows.
                project_content_changed(ObjectId(temp_proj_id))
            except:
                pass

            # Restore the old project since project_update/project_delete already ran
            restore_superseded_version(project_name, alias=project.get('alias_name'))
            
            alert_message = f"An error occurred during project update: {str(e)}"
            _metadata_context = get_metadata_remap_edit_context(project)
            return render(request, 'pages/edit_project.html',
                          {'project': project,
                           'project_linkid': str(project['_id']),
                           'run': form,
                           'alert_message': alert_message,
                           'all_alias': json.dumps(get_all_alias()),
                           **_metadata_context})
    
    return None  # Indicate no new version was created


# What a chain-head lookup needs to read: the pointers, the status flags, and
# the two fields edit permission is decided on.
_HEAD_PROJECTION = dict(
    lineage.POINTER_PROJECTION,
    **{field: 1 for field in STATUS_FLAG_FIELDS},
    project_members=1, private=1)

# The version fields an old version's form can carry. AA/AS-p are only rendered
# for AmpliconArchitect projects and CoRAL only for CoRAL ones, as on the main
# edit page, so a field absent from the POST is left as stored, not cleared.
OLD_VERSION_TOOL_FIELDS = ('ASP_version', 'AA_version', 'AC_version', 'CoRAL_version')


def chain_head_if_not_head(project):
    """The current version of *project*'s chain, or None if *project* is it.

    None too for a document with no chain, which has no other version to be
    behind.
    """
    members = lineage.chain_members(collection_handle, project, _HEAD_PROJECTION)
    if not members or lineage.is_head(project, members):
        return None
    return lineage.head(members)


def editable_old_version_head(project):
    """The live head *project* is an old version of, or None.

    Only a plain superseded version of a live project qualifies. A tombstone
    has no payload left to describe, and the old versions of a deleted project
    are not something to keep curating.
    """
    if project is None or classify_status(project) != SUPERSEDED:
        return None
    head = chain_head_if_not_head(project)
    if head is None or classify_status(head) != LIVE:
        return None
    return head


def may_edit_old_version(head, request):
    """Edit permission for an old version, decided on the current version.

    The old document's own project_members is a copy taken when it was
    superseded, so someone removed from the project since would still be on it.
    """
    if not getattr(request.user, 'is_authenticated', False):
        return False
    return may_edit_project(head, request)


def _render_old_version_edit(request, project, head, form=None):
    if form is None:
        form = OldVersionEditForm(initial={
            'description': project.get('description', ''),
            **{key: project.get(key, 'NA') for key in OLD_VERSION_TOOL_FIELDS},
        })
    tools = project.get('Reconstruction_tools')
    shown_fields = ['description', 'AC_version']
    if not tools or 'AmpliconArchitect' in tools:
        shown_fields[1:1] = ['ASP_version', 'AA_version']
    if tools and 'CoRAL' in tools:
        shown_fields.append('CoRAL_version')
    return render(request, "pages/edit_project_version.html", {
        'project': project,
        'head_id': str(head['_id']),
        'form': form,
        'fields': [form[name] for name in shown_fields],
    })


def edit_old_version(request, project, head):
    """Correct an old version's description and tool versions.

    Written to that version's document alone. Nothing else holds a copy that a
    reader uses: the history table reads each version's own document, and the
    search and sample indexes carry neither field. The copies in other
    versions' previous_versions[] arrays are left alone; the history reader
    stopped trusting them because they were often missing or 'NA' anyway.
    """
    linkid = str(project['_id'])
    needs_new_version = (
        request.FILES
        or request.POST.getlist('samples_to_remove')
        or request.POST.get('project_mode')
        or request.POST.get('reaggregate_project') == 'on'
        or request.POST.get('remap_sample_names', 'false').lower() == 'true')
    if needs_new_version:
        # A new version made from an old one would fork the history.
        messages.error(request, "Samples and data can only be changed on the current version of a project.")
        return redirect('edit_project_page', project_name=linkid)

    form = OldVersionEditForm(request.POST)
    if not form.is_valid():
        return _render_old_version_edit(request, project, head, form)

    submitted = {'description': form.cleaned_data['description']}
    for key in OLD_VERSION_TOOL_FIELDS:
        if key in request.POST:
            submitted[key] = form.cleaned_data[key].strip() or 'NA'
    changes = {key: value for key, value in submitted.items()
               if value != (project.get(key) or ('NA' if key in OLD_VERSION_TOOL_FIELDS else ''))}
    if not changes:
        messages.info(request, "No changes to save.")
        return redirect('project_page', project_name=linkid)

    # Filtered on status as well as id, so a version deleted while the form was
    # open is not written to.
    result = collection_handle.update_one(
        status_query(SUPERSEDED, _id=project['_id']), {'$set': changes})
    if result.matched_count == 0:
        messages.error(request, "This version changed while you were editing it, so nothing was saved.")
        return redirect('project_page', project_name=linkid)

    updated = dict(project, **changes)
    log_project_audit_event(
        user=request.user,
        project_uuid=linkid,
        project_name=project.get('project_name'),
        is_new_version=False,
        aa_version=updated.get('AA_version', 'NA'),
        ac_version=updated.get('AC_version', 'NA'),
        asp_version=updated.get('ASP_version', 'NA'),
        s3_uri=_get_project_s3_uri(linkid),
        event_type=AUDIT_EVENT_EDIT_NO_VERSION,
        sample_count=project_samples.sample_count(project),
    )
    logging.info(f"Edited old version {linkid} of project {head['_id']}: {sorted(changes)}")
    messages.success(request, "Saved. Only this version was changed.")
    return redirect('project_page', project_name=linkid)


def _redirect_as_json_for_xhr(view):
    """The create and edit pages submit with XMLHttpRequest so they can show
    upload progress and report a failed upload. XHR follows a redirect on its
    own, so the browser would fetch the project page -- and use up its flash
    messages -- inside a request the script then discards. Hand the script the
    URL instead and let it navigate."""
    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        if (request.headers.get('X-Requested-With') == 'XMLHttpRequest'
                and response.status_code in (301, 302, 303, 307, 308)
                and response.has_header('Location')):
            return JsonResponse({'redirect': response['Location']})
        return response
    return wrapped


@_redirect_as_json_for_xhr
def edit_project_page(request, project_name):
    if request.method == "GET":
        project = get_one_project(project_name)
        # None means the resolver would not serve this project to anyone --
        # a soft-deleted one, most often. project_page() raises Http404 here;
        # this dereferenced it and turned the same URL into a 500.
        if project is None:
            raise Http404("Project not found")
        old_version_head = editable_old_version_head(project)
        if old_version_head is not None:
            if not may_edit_old_version(old_version_head, request):
                return HttpResponse("Project does not exist")
            return _render_old_version_edit(request, project, old_version_head)
        if not may_edit_project(project, request):
            return HttpResponse("Project does not exist")
    if request.method == "POST":
       
        metadata_file = None
        try:
            metadata_file = request.FILES.get("metadataFile")
        except Exception as e:
            print(f'Failed to get the metadata file from the form')
            print(e)

        samples_to_remove = request.POST.getlist('samples_to_remove')
        
        # Get the remap_sample_names parameter from POST request
        remap_sample_names = request.POST.get('remap_sample_names', 'false').lower() == 'true'
        print(f'Remap sample names with sample_name_alias: {remap_sample_names}')

        project = get_one_project(project_name)
        if project is None:
            raise Http404("Project not found")

        # Before anything below writes: the alias handling clears alias_name on
        # whatever document this is, and the full edit either rewrites it in
        # place or makes a new version from it -- a fork, when it is not the
        # current version. The GET handler redirected old versions away, but
        # nothing stopped a POST.
        old_version_head = editable_old_version_head(project)
        if old_version_head is not None:
            if not may_edit_old_version(old_version_head, request):
                return HttpResponse("Project does not exist")
            return edit_old_version(request, project, old_version_head)
        if chain_head_if_not_head(project) is not None:
            messages.error(request, "Only the current version of this project can be edited.")
            return redirect('project_page', project_name=project_name)

        # no edits for anyone but members and admins
        if not may_edit_project(project, request):
            return HttpResponse("Project does not exist")
        
        form = UpdateForm(request.POST, request.FILES)

        # Before anything is written. Without it an unticked license box reached
        # form_to_dict(), whose form.save() raised ValueError -- a 500, after
        # the alias handoff below had already cleared the project's alias.
        if not form.is_valid():
            return _render_edit_project_page(request, project, form, status=400)

        # A sheet the edit could not apply is refused before anything is written.
        # Without a new archive it applies to these samples, so it must name one.
        if metadata_file:
            refusal = metadata_sheet_refusal(
                metadata_file, None if request.FILES.getlist('document') else project)
            if refusal is not None:
                return _render_edit_project_page(request, project, form, status=400,
                                                 alert_message=refusal)

        # Also before anything is written. A sheet with no new archive applies to
        # these samples, so its size can be known exactly and refused right away.
        if (metadata_file and not request.FILES.getlist('document')
                and not samples_to_remove and project_samples.rows(project)):
            try:
                record_size = size_after_metadata_edit(project, metadata_file)
            except Exception:
                # An unreadable sheet is reported by the edit itself.
                logging.exception('Could not size a metadata sheet for %s', project_name)
                record_size = None
            if record_size is not None and record_size > LIMIT_BYTES:
                return _render_edit_project_page(
                    request, project, form, status=400,
                    alert_message=too_large_message(record_size, True))

        form_dict = form_dict_for_edit(request, project, form)

        # lets notify users (if their preferences request it) if project membership has changed
        new_membership = form_dict['project_members']
        old_membership = project['project_members']
        # Normalized at the source rather than at each of the two places these
        # are consumed, so a third consumer cannot be added without one.
        old_privacy = normalize_visibility_field(project['private'])
        new_privacy = normalize_visibility_field(form_dict['private'])

        try:
            notify_users_of_project_membership_change(request.user, old_membership, new_membership, project['project_name'], project['_id'])
        except:
            print("Failed to notify users of project membership change")

        # Determine if we need to create a new version or just update metadata
        # New version is required if:
        # 1. New sample files are being uploaded (request.FILES.getlist('document'))
        # 2. Metadata file is being uploaded with name remapping
        # 3. Name remapping is requested (requires re-aggregation)
        # 4. reaggregate_project is requested (force re-aggregation on existing data)
        # 5. Samples are being removed
        #
        # (5) is the one that changed.  Removing a sample used to edit the
        # project in place: the form said it would make a new version, the
        # accordion above the checkboxes still says so, and it did not.  The
        # sample left the runs, it left the archive on the next download, and
        # there was nothing left to go back to -- which is the wrong shape for
        # an irreversible operation on data other people may already be citing.
        # It now takes the same road as the other three: the old version stays
        # in Project History, openable and downloadable, and the new one is the
        # project minus the samples.

        files_uploaded = request.FILES.getlist('document')

        # Determine mode from the new 3-way radio button (project_mode) or fall back
        # to the legacy individual boolean fields sent by the XHR path.
        project_mode = request.POST.get('project_mode', '')  # 'append' | 'replace' | 'reaggregate'
        if project_mode == 'reaggregate':
            reaggregate_project = True
        elif project_mode in ('append', 'replace'):
            reaggregate_project = False
        else:
            # Legacy / XHR fallback
            reaggregate_project = request.POST.get('reaggregate_project') == 'on'

        needs_new_version = (len(files_uploaded) > 0 or
                            remap_sample_names or
                            reaggregate_project or
                            len(samples_to_remove) > 0)

        if needs_new_version:
            # Create a new version with aggregation
            file_fps = []
            temp_proj_id = str(ObjectId())  # Must be a valid MongoDB ObjectId (24-char hex)
            project_data_path = f"tmp/{temp_proj_id}" ## to change
            
            # Only a site admin gets this far without being a member. Uploading doesn't put
            # them on the project: an in-place edit already left them off, and a new version
            # used to add them (HCC827 on prod, measured 2026-11-06).
            keep_members = None
            if not is_user_a_project_member(project, request):
                keep_members = form_dict['project_members']

            result = edit_project_into_new_version(
                request, project_name, project, form_dict, form, metadata_file,
                samples_to_remove, remap_sample_names, file_fps, temp_proj_id, project_data_path,
                reaggregate_project=reaggregate_project, keep_members=keep_members
            )
            
            if result is not None:
                return result
        
        # If no new version was created, handle simple updates (metadata, title, description, membership, versions)
        return edit_project_without_reversioning(
            request, project_name, project, form_dict, form, metadata_file,
            samples_to_remove, old_privacy, new_privacy
        )
    else:
        # get method handling
        project = get_one_project(project_name)

        prev_versions, prev_ver_msg = previous_versions(project)
        if prev_ver_msg:
            messages.error(request, "Redirected to latest version, editing of old versions not allowed. ")
            return redirect('project_page', project_name = prev_versions[0]['linkid'])

        # split up the project members and remove the empties
        members = project['project_members']
        try:
            publication_link = project['publication_link']
        except KeyError:
            publication_link = None
        members = [i for i in members if i]
        memberString = ', '.join(members)


        AAVersion=project.get('AA_version', 'NA')
        ACVersion=project.get('AC_version', 'NA')
        ASPVersion=project.get('ASP_version', 'NA')
        CoRALVersion=project.get('CoRAL_version', 'NA')

        form = UpdateForm(initial={"project_name": project['project_name'],
                                   "description": project.get('description', ''),
                                   # The form's visibility field is a ChoiceField over the
                                   # three strings.  A legacy boolean here matches no choice
                                   # and renders the dropdown with nothing selected.
                                   "private": normalize_visibility_field(project['private']),
                                   "project_members": memberString,
                                   "publication_link": publication_link,
                                   "keep_current": bool(project.get('keep_current')),
                                   "AA_version": AAVersion,
                                   "ASP_version": ASPVersion,
                                   "AC_version": ACVersion,
                                   "CoRAL_version": CoRALVersion })

    return _render_edit_project_page(request, project, form)


def form_dict_for_edit(request, project, form):
    """What a validated edit form means for this project's next version.

    Hands the alias over when the form leaves it blank, which clears it on the
    current document, so call this only once the edit is going ahead. Also builds
    the member list. An admin who isn't a member isn't added to it, though a new
    version's document still has to be told so: see keep_members.
    """
    old_alias_name = project.get('alias_name')

    ## give the new project the old project alias.
    inherit_alias = not form.cleaned_data.get('alias') and bool(old_alias_name)
    if inherit_alias:
        ## update old project so its alias is set to None, and the alias is set to the new project
        collection_handle.update_one({'_id': ObjectId(project['_id'])},
                                     {"$set": {'alias_name': None}})

    ## new project information is stored in form_dict
    form_dict = form_to_dict(form)
    # Set here, not in form.data: the form is already validated, and
    # form.save() returns the instance built from what was submitted.
    if inherit_alias:
        form_dict['alias'] = old_alias_name

    is_member = is_user_a_project_member(project, request)
    add_self = not (getattr(request.user, 'is_staff', False) and not is_member)
    form_dict['project_members'] = create_user_list(
        form_dict['project_members'], get_current_user(request), add_current_user=add_self)
    return form_dict


def _render_edit_project_page(request, project, form, status=200, alert_message=None):
    """The edit page for *project*, around *form* -- unbound on GET, or the
    bound one a POST failed to validate, so its errors and entries show."""
    sample_names = set()
    for features in project_samples.rows(project).values():
        if features and isinstance(features, list):
            for feature in features:
                if isinstance(feature, dict) and 'Sample_name' in feature:
                    sample_names.add(feature['Sample_name'])
                    break  # All features in a list have the same sample name
    sample_names = sorted(sample_names)

    return render(request, "pages/edit_project.html",
                  {'project': project,
                   'project_linkid': str(project['_id']),
                   'run': form,
                   'sample_names': sample_names,
                   'all_alias': json.dumps(get_all_alias()),
                   "is_empty_project": project_is_empty(project),
                   'alert_message': alert_message,
                   'tagged_version_count': len(publication_versions.tagged_versions_in_chain(
                       collection_handle_primary, project)),
                   **get_metadata_remap_edit_context(project),
                   }, status=status)


def clear_tmp(folder = 'tmp/'):
    for filename in os.listdir(folder):
        file_path = os.path.join(folder, filename)
        try:
            if os.path.isfile(file_path) or os.path.islink(file_path):
                os.unlink(file_path)
            elif os.path.isdir(file_path):
                shutil.rmtree(file_path)
        except Exception as e:
            logging.exception('Failed to delete %s. Reason: %s' % (file_path, e))


def update_notification_preferences(request):

    if request.method == "POST":
        form = UserPreferencesForm(request.POST)
        form_dict = form_to_dict(form)
        update_user_preferences(request.user, form_dict)

    return user_settings(request, message_to_user="User preferences updated.")

# extract_project_files is meant to be called in a seperate thread to reduce the wait
# for users as they create the project

def extract_project_files(tarfile, file_location, project_data_path, project_id, extra_metadata_filepath, old_extra_metadata, samples_to_remove, remap_names_to_alias=False):
    logging.info("Extracting files from tar...")
    try:
        # Check tar file structure before extraction
        with tarfile.open(file_location, "r:gz") as tar_file:
            member_names = tar_file.getnames()
            logging.info(f"Tar file contains {len(member_names)} members")
            logging.info(f"First 10 members: {member_names[:10]}")
            # Check if run.json exists and where
            run_json_members = [m for m in member_names if 'run.json' in m]
            logging.info(f"run.json locations in tar: {run_json_members}")
        
        with tarfile.open(file_location, "r:gz") as tar_file:
            # Uploaded tarballs are untrusted: /upload_api/ takes them without
            # authentication.  safe_extractall keeps every member inside
            # project_data_path.
            safe_extractall(tar_file, project_data_path,
                            description=f'project {project_id}')

        # Verify extraction completed by checking if the path exists
        if not os.path.exists(project_data_path):
            logging.error(f"CRITICAL: Extraction target directory doesn't exist after extractall: {project_data_path}")
            raise FileNotFoundError(f"Extraction directory not found: {project_data_path}")
            
        logging.info("Tar file extracted.")
        
        # Debug: Check what was actually extracted
        logging.info(f"Checking extracted contents in {project_data_path}")
        if os.path.exists(project_data_path):
            contents = os.listdir(project_data_path)
            logging.info(f"Top-level contents: {contents}")
            if os.path.exists(f'{project_data_path}/results'):
                results_contents = os.listdir(f'{project_data_path}/results')
                logging.info(f"Results directory contents: {results_contents[:10]}")  # First 10 items
        else:
            logging.error(f"Project data path does not exist: {project_data_path}")

        # get run.json
        run_path = f'{project_data_path}/results/run.json'
        if not os.path.exists(run_path):
            logging.error(f"run.json not found at expected path: {run_path}")
            # Try to find it
            for root, dirs, files in os.walk(project_data_path):
                if 'run.json' in files:
                    actual_path = os.path.join(root, 'run.json')
                    logging.info(f"Found run.json at: {actual_path}")
                    run_path = actual_path
                    break
        
        with open(run_path, 'r') as run_json:
            # NaN in run.json would be stored as a float NaN; see utils.nan_to_none.
            runs, region_block = unknown_amp_mode.read_run_file(run_json, parse_constant=nan_to_none)

        if samples_to_remove:
            runs = remove_samples_from_runs(runs, samples_to_remove)

        logging.info("Processing and uploading individual files to GridFS...")
        feature_count = 0
        total_features = sum(len(features) for features in runs.values())

        # Every GridFS id written below, until the project document that names
        # them is saved.  If this run fails before that point the ids are
        # discarded, because nothing would ever reference — or delete — them.
        uploaded_file_ids = []

        # run.json has one row per feature and repeats the sample's columns on
        # every row, so the sample-level files (CNV BED, metadata JSONs, the
        # reconstruction directory) are named once per feature.  Each
        # (sample, key, path) is stored once and its id reused; storing it per
        # feature made 137.4 of the 185.5 GiB that prod's documents name repeat
        # copies (measured 2026-10-14).  The key is part of the cache key so every file's
        # backlink names the field it was stored for.  Only successes are
        # cached: a failed put is retried by the next feature naming the path.
        stored_ids = {}
        files_written = 0
        bytes_written = 0

        # A version made from another takes the identical files its
        # predecessor names instead of storing them again (#624). The scope,
        # and what every deletion path does about the sharing, are in
        # version_file_sharing. Reused ids never join uploaded_file_ids: they
        # belong to the predecessor, and a failure here must not delete them.
        predecessor_files = PredecessorFiles(
            collection_handle_primary, db_handle_primary['fs.files'], project_id)
        # id -> (sample, key, filename, opener): how to store a reused file
        # again if a deletion takes it before this version's document names it.
        reused_sources = {}
        files_reused = 0
        bytes_reused = 0

        def store(fileobj, sample, key, filename=None, opener=None):
            """(id, newly written?, length) for one file."""
            nonlocal files_reused, bytes_reused
            sha256, length = file_digest(fileobj)
            reused = predecessor_files.claim(sha256, length, filename, sample, key)
            if reused is not None:
                reused_sources.setdefault(reused, (sample, key, filename, opener))
                files_reused += 1
                bytes_reused += length
                return reused, False, length
            new_id = put_with_backlink(
                fs_handle, fileobj, filename=filename, project_id=project_id,
                sample_name=sample, feature_key=key, sha256=sha256)
            return new_id, True, length

        gfs_start_time = time.time()
        # get cnv, image, bed files
        for sample, features in runs.items():
            for feature in features:
                feature_count += 1
                if feature_count % 100 == 0:
                    logging.info(f"Processing feature {feature_count}/{total_features}...")


                if len(feature) > 0:
                    # The run key is positional ('sample_1'); the backlink and
                    # the predecessor match name the sample itself.
                    sample_name = feature.get('Sample name') or sample
                    # get paths
                    # 'AA graph file' and 'AA cycles file' are new keys (new-format archives only)
                    # stored individually in GridFS for direct access.
                    # 'AA directory' is handled separately below: old-format archives supply a
                    # .tar.gz file; new-format archives supply a plain directory that we tar
                    # in-memory before storing in GridFS.
                    # Aggregator <=6 used the AA-prefixed image/text keys. 7.0
                    # emits distinct graph/cycles artifacts. Upload whichever
                    # schema is present and retain its original field names.
                    # The list lives in project_version_cleanup so the deletion
                    # paths cannot fall behind what this loop uploads.
                    for k in FEATURE_FILE_KEYS:
                        if k not in feature:
                            continue
                        # The aggregator writes "Not Provided" for an artifact
                        # the run did not produce, e.g. cycles images when only
                        # the cycles text was generated.  Opening that as a
                        # path failed and logged a warning for every feature.
                        if not_a_file(feature[k]):
                            feature[k] = "Not Provided"
                            continue
                        id_var = "Not Provided"
                        written = False
                        try:
                            path_var = feature[k]
                            cache_key = (sample, k, path_var)
                            if cache_key in stored_ids:
                                id_var = stored_ids[cache_key]
                            else:
                                file_path = f'{project_data_path}/results/{path_var}'
                                with open(file_path, "rb") as file_var:
                                    id_var, written, file_size = store(
                                        file_var, sample_name, k,
                                        opener=lambda p=file_path: open(p, 'rb'))
                                stored_ids[cache_key] = id_var
                                if written:
                                    uploaded_file_ids.append(id_var)
                                    files_written += 1
                                    bytes_written += file_size
                        except Exception as upload_error:
                            # Previously a bare `except:` that silently recorded
                            # "Not Provided".  A missing artifact left no trace at
                            # all, so nobody could tell a file had been dropped.
                            # Only a file this upload wrote is discarded; a reused
                            # one is the predecessor's.
                            if written and isinstance(id_var, ObjectId):
                                discard_unrecorded_gridfs_files(delete_gridfs_file, [id_var])
                                id_var = "Not Provided"
                            logging.warning(
                                f"GridFS upload failed for {k!r} in sample {sample!r} "
                                f"of project {project_id}: {type(upload_error).__name__}: "
                                f"{upload_error}"
                            )
                        feature[k] = id_var

                    # Existing pages and API clients use AA_PNG/PDF. For 7.0
                    # archives, expose the graph render through those legacy
                    # aliases while preserving every new-format field above.
                    if 'AA PNG file' not in feature and 'Graph PNG file' in feature:
                        feature['AA PNG file'] = feature['Graph PNG file']
                    if 'AA PDF file' not in feature and 'Graph PDF file' in feature:
                        feature['AA PDF file'] = feature['Graph PDF file']

                    # Handle AA directory: new-format archives supply a plain directory;
                    # old-format archives supply a .tar.gz file.  Either way we end up with
                    # a named tar.gz blob in GridFS.
                    # Reset before the try: `id_var` still holds the last id from
                    # the loop above, and the failure path below deletes whatever
                    # it points at.  Without this, a directory that fails to
                    # upload would delete the *previous* artifact — one that the
                    # document does reference.
                    id_var = 'Not Provided'
                    written = False
                    try:
                        directory_key = (
                            'Reconstruction directory'
                            if 'Reconstruction directory' in feature
                            else 'AA directory'
                        )
                        path_var = feature[directory_key]
                        full_path = f'{project_data_path}/results/{path_var}'
                        # Aggregator 7 identifies CoRAL as the reconstruction
                        # tool but does not yet emit its version. Recover the
                        # stable `CoRAL vX.Y.Z` summary banner as a fallback.
                        if (
                            feature.get('Reconstruction tool') == 'CoRAL'
                            and not feature.get('Reconstruction version')
                            and os.path.isdir(full_path)
                        ):
                            for filename in os.listdir(full_path):
                                if not filename.endswith(('_summary.txt', '_amplicon_summary.txt')):
                                    continue
                                try:
                                    with open(os.path.join(full_path, filename)) as summary_file:
                                        banner = summary_file.readline().strip()
                                    match = re.match(r'^CoRAL\s+v?([^\s]+)', banner, re.IGNORECASE)
                                    if match:
                                        feature['Reconstruction version'] = match.group(1)
                                        break
                                except OSError:
                                    continue
                        cache_key = (sample, directory_key, path_var)
                        if not_a_file(path_var):
                            # The aggregator writes "Not Provided" when the upload
                            # holds no AA results for the sample (no valid
                            # *_summary.txt).  Opening that as a path logged a
                            # spurious warning (#744).
                            id_var = 'Not Provided'
                        elif cache_key in stored_ids:
                            id_var = stored_ids[cache_key]
                        elif os.path.isdir(full_path):
                            dir_name = os.path.basename(path_var.rstrip('/'))
                            archive_name = f'{dir_name}.tar.gz'
                            buf = pack_directory_targz(full_path, dir_name)
                            id_var, written, file_size = store(
                                buf, sample_name, directory_key, filename=archive_name,
                                opener=lambda p=full_path, n=dir_name: pack_directory_targz(p, n))
                        else:
                            with open(full_path, 'rb') as file_var:
                                id_var, written, file_size = store(
                                    file_var, sample_name, directory_key,
                                    opener=lambda p=full_path: open(p, 'rb'))
                        if cache_key not in stored_ids:
                            stored_ids[cache_key] = id_var
                            if written:
                                uploaded_file_ids.append(id_var)
                                files_written += 1
                                bytes_written += file_size
                    except Exception as upload_error:
                        if written and isinstance(id_var, ObjectId):
                            discard_unrecorded_gridfs_files(delete_gridfs_file, [id_var])
                        id_var = 'Not Provided'
                        logging.warning(
                            f"GridFS upload failed for {directory_key!r} in sample "
                            f"{sample!r} of project {project_id}: "
                            f"{type(upload_error).__name__}: {upload_error}"
                        )
                    feature[directory_key] = id_var
                    if directory_key == 'Reconstruction directory':
                        feature['AA directory'] = id_var

        # AC's adjacent unknown amplification mode regions (#805): their BEDs
        # go in with the rest, so a failure below discards them and a deletion
        # of the predecessor meanwhile is caught below.  Never fails the upload.
        regions = None
        if project_samples.stores_regions():
            region_ids_written, region_ids_reused = [], []

            def store_region_bed(path, sample_name):
                with open(path, 'rb') as bed_file:
                    bed_id, written, _length = store(
                        bed_file, sample_name, unknown_amp_mode.BED_KEY,
                        opener=lambda p=path: open(p, 'rb'))
                if written:
                    region_ids_written.append(bed_id)
                else:
                    region_ids_reused.append(bed_id)
                return bed_id

            try:
                regions, region_report = unknown_amp_mode.prepare(
                    region_block, runs, f'{project_data_path}/results', store_region_bed)
                uploaded_file_ids.extend(region_ids_written)
                if regions is not None:
                    logging.info(f"Adjacent unknown amplification mode regions of {project_id}: "
                                 f"{region_report}")
            except Exception:
                logging.exception(f"Adjacent unknown amplification mode regions of {project_id} "
                                  f"not stored; the version is saved without them")
                discard_unrecorded_gridfs_files(delete_gridfs_file, region_ids_written)
                # Nothing will name the reused ones either: not to be stored
                # again below if the predecessor goes meanwhile.
                for reused_id in region_ids_reused:
                    if reused_sources.get(reused_id, (None, None))[1] == unknown_amp_mode.BED_KEY:
                        del reused_sources[reused_id]
                regions = None

        gfs_end_time = time.time()
        # Files, MiB and s/MiB, so a change in write speed shows up as a number
        # (scripts/diagnostics/report_upload_rates.py reads the same figures from fs.files
        # for every past upload).
        gfs_seconds = gfs_end_time - gfs_start_time
        mib_written = bytes_written / 2**20
        rate = f"{gfs_seconds / mib_written:.3f} s/MiB" if mib_written else "n/a s/MiB"
        logging.info(f"Putting files in GridFS took {gfs_seconds:.1f}s: "
                     f"{files_written:,} files, {mib_written:,.1f} MiB, {rate}")
        if predecessor_files.predecessor_id is not None:
            logging.info(f"Reused {files_reused:,} file(s), {bytes_reused / 2**20:,.1f} MiB, "
                         f"from predecessor {predecessor_files.predecessor_id}")

        # Until the document below names them, a reused file is named only by
        # the predecessor, and a deletion of the predecessor in that window
        # could take it. Store any that went again, from the bytes on disk.
        lost = predecessor_files.missing(reused_sources) if reused_sources else set()
        if lost:
            replacement = {}
            for old_id in lost:
                lost_sample, lost_key, lost_filename, opener = reused_sources[old_id]
                with opener() as fileobj:
                    sha256, _length = file_digest(fileobj)
                    replacement[old_id] = put_with_backlink(
                        fs_handle, fileobj, filename=lost_filename,
                        project_id=project_id, sample_name=lost_sample,
                        feature_key=lost_key, sha256=sha256)
                uploaded_file_ids.append(replacement[old_id])
            for features in runs.values():
                for feature in features:
                    for key, value in feature.items():
                        if isinstance(value, ObjectId) and value in replacement:
                            feature[key] = replacement[value]
            logging.warning(f"{len(lost)} reused file(s) were deleted before project "
                            f"{project_id} named them; stored them again")
            unknown_amp_mode.replace_bed_ids(regions, replacement)
        logging.info("All features processed. Updating project in database...")

        # Now update the project with the updated runs
        project = get_one_project(project_id)
        query = {'_id': ObjectId(project_id)}
        if extra_metadata_filepath:
            runs = process_metadata_no_request(replace_underscore_keys(runs), file_path=extra_metadata_filepath, old_extra_metadata = old_extra_metadata, remap_name_to_alias=remap_names_to_alias)
            # The metadata file is saved inside tmp/<project_id>/, so remove
            # only the file: removing its directory took the project's
            # extracted results and archive with it.
            _remove_file(extra_metadata_filepath)
        else:
            runs = process_metadata_no_request(replace_underscore_keys(runs), old_extra_metadata = old_extra_metadata, remap_name_to_alias=remap_names_to_alias )

        derived = {'Oncogenes': get_project_oncogenes(runs),
                   # See the note at the edit path above: derived from
                   # runs, so it must be refreshed whenever runs is.
                   'Classification': get_project_classifications(runs)}

        get_tool_versions(project, runs)
        version_keys = [
            'AA_version', 'AC_version', 'ASP_version',
            'Reconstruction_tools', 'CoRAL_version',
        ]
        tool_versions = {k: project[k] for k in version_keys if k in project}

        derived.update(tool_versions)

        if regions is not None:
            derived.update(unknown_amp_mode.project_fields(regions, runs, 'upload'))
            project_samples.save_rows(collection_handle, query, runs, set_fields=derived,
                                      regions=regions)
        else:
            project_samples.save_rows(collection_handle, query, runs, set_fields=derived)

        # What the page works out from the rows, stored before the index reads it:
        # two of those fields are index inputs. See store_page_fields_at_upload.
        store_page_fields_at_upload(project_id)

        # The samples only exist as of this write. The site statistics were
        # taken when the document was inserted and do not change here, but the
        # feature index does -- before this line the project has no searchable
        # rows at all, because it had no runs to build them from.
        project_content_changed(project_id)

        # The document now names every file written above, so they are reachable
        # and must NOT be discarded if a later step fails.
        uploaded_file_ids = []

        finish_flag = {
            "$set" : {
                'FINISHED?' : True
            }
        }
        collection_handle.update_one(query, finish_flag)
        # The version is complete, so its visibility is now the project's.
        # Here rather than where the version joins its chain, because a failed
        # upload is rolled back after that point and must not leave its
        # visibility on the versions it was rolled back to.
        lineage.sync_chain_visibility(collection_handle_primary, query['_id'])
        logging.info("Finished extracting from tar and updating database")
        
       

    except Exception as anError:
        logging.error("Error occurred extracting project tarfile results into "+ project_data_path)
        logging.error(type(anError))  # the exception type
        logging.error(anError.args)  # arguments stored in .args
        logging.error(anError)

        # This handler swallows the error, so without the following the run's
        # GridFS writes would survive with nothing referencing them: unreachable
        # by the app and invisible to every deletion path. That is where the
        # existing orphan population came from.
        stranded = locals().get('uploaded_file_ids') or []
        if stranded:
            discarded = discard_unrecorded_gridfs_files(delete_gridfs_file, stranded)
            logging.error(
                f"Discarded {discarded} of {len(stranded)} GridFS files written "
                f"before this failure; they were never recorded in project "
                f"{project_id} and would otherwise be unreachable."
            )
        # print error to file called project_extraction_errors.txt that we can
        # see and let owner know to contact an admin
        with open(project_data_path + '/project_extraction_errors.txt', 'a') as fh:
            print("Error occurred extracting project tarfile results into " + project_data_path, file = fh)
            print(type(anError), file = fh)  # the exception type
            print(anError.args, file = fh )  # arguments stored in .args
            print(anError, file=fh)

    

    finish_flag = f"{project_data_path}/results/finished_project_creation.txt"
    with open(finish_flag, 'w') as finish_flag_file:
        finish_flag_file.write("FINISHED")
    finish_flag_file.close()
    
    # Clean up the tar file after successful extraction to save disk space
    try:
        if os.path.exists(file_location):
            os.remove(file_location)
            logging.info(f"Cleaned up tar file: {file_location}")
    except Exception as e:
        logging.warning(f"Failed to clean up tar file {file_location}: {e}")


def sizeof_fmt(num, suffix="B"):
    for unit in ("", "K", "M", "G", "T", "P", "E", "Z"):
        if abs(num) < 1024.0:
            return f"{num:3.1f} {unit}{suffix}"
        num /= 1024.0
    return f"{num:.1f}Yi{suffix}"

@login_required(login_url='/accounts/login/')
def regenerate_project_key(request, project_name):
    """
    Regenerates a private key for a project.
    Only project owners/members or admins can regenerate keys.
    Returns the new key as JSON.
    """
    # Check if this is a POST request
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    # Get the project
    project = get_one_project(project_name)
    if not project:
        return JsonResponse({"error": "Project not found"}, status=404)

    # Check if user is authorized (project member or admin)
    if not (is_user_a_project_member(project, request) or request.user.is_staff):
        return JsonResponse({"error": "Unauthorized"}, status=403)

    # Generate a new UUID key
    new_key = str(uuid.uuid4())

    # Update the project with the new key
    query = {'_id': project['_id']}
    new_val = {"$set": {'privateKey': new_key}}
    collection_handle.update_one(query, new_val)

    # Return the new key
    return JsonResponse({"key": new_key})


@login_required
def toggle_project_subscription(request, project_name):
    """
    Toggle a user's subscription to a project.
    Non-members can subscribe to receive notifications about project changes.
    Returns JSON with subscription status.
    """
    # Check if this is a POST request
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    # Get the project
    project = get_one_project(project_name)
    if not project:
        return JsonResponse({"error": "Project not found"}, status=404)

    # Get current user
    current_user_email = request.user.email if request.user.email else request.user.username
    current_user_username = request.user.username

    # Check if user is a project member (members cannot subscribe/unsubscribe)
    is_member = current_user_username in project.get('project_members', []) or \
                current_user_email in project.get('project_members', [])

    if is_member:
        return JsonResponse({
            "error": "Project members are automatically notified of changes",
            "is_subscribed": True,
            "is_member": True
        }, status=400)

    # Initialize subscribers array if it doesn't exist
    subscribers = project.get('subscribers', [])

    # Toggle subscription
    if current_user_email in subscribers:
        # Unsubscribe
        subscribers.remove(current_user_email)
        is_subscribed = False
        message = "Successfully unsubscribed from project updates"
    else:
        # Subscribe
        subscribers.append(current_user_email)
        is_subscribed = True
        message = "Successfully subscribed to project updates"

    # Update the project with new subscribers list
    query = {'_id': project['_id']}
    new_val = {"$set": {'subscribers': subscribers}}
    collection_handle_primary.update_one(query, new_val)

    # Return the subscription status
    return JsonResponse({
        "is_subscribed": is_subscribed,
        "is_member": False,
        "message": message
    })


def create_empty_project(request):
    """
    Creates an empty project with minimal information.
    Only requires project name and description.
    Can only be private, not public.
    """
    if request.method == "POST":
        # Extract minimal required fields
        project_name = request.POST.get('project_name', '').strip()
        description = request.POST.get('description', '').strip()
        alias = request.POST.get('alias', '').strip()
        publication_link = request.POST.get('publication_link', '').strip()

        # Get project members if provided
        project_members_raw = request.POST.get('project_members', '')

        # Validate inputs
        if not project_name:
            messages.error(request, "Project name is required")
            return redirect('profile')
        # The page only enables this button once the box is ticked, and that
        # JS was the whole of the check: the button submits with form.submit(),
        # which skips the browser's own required-field validation.
        if request.POST.get('accept_license') != 'on':
            messages.error(request, "Please accept the license agreement to create a project.")
            return redirect('create_project')

        # Get current user info
        creator = get_current_user(request)

        # Process project members (ensure creator is included)
        project_members = create_user_list(project_members_raw, creator)

        # Set up timestamps
        current_date = get_date()

        # Create minimal project document
        project = {
            'creator': creator,
            'project_name': project_name,
            'description': description,
            'date_created': current_date,
            'date': current_date,
            'private': 'private',  # Empty projects can only be private
            'project_members': project_members,
            'Oncogenes': [],
            'Classification': [],
            'linkid': ObjectId(),  # Generate a new linkid
            **status_flags(LIVE),
            'empty': True,  # Flag to identify empty projects
            'FINISHED?': True,  # Mark as finished since there's no extraction needed
            'EMPTY?': True, # Mark as empty
            'sample_count': 0,
            # 'Yes', not True: schema.json declares this field a string and the
            # other writer (the metadata regeneration pass) spells it 'Yes'.
            # Only presence is ever tested, so the two encodings were harmless,
            # but two writers disagreeing is how the value checks go wrong later.
            'metadata_stored': 'Yes'  # Prevent reprocessing attempts
        }
        if publication_link:
            project['publication_link'] = publication_link
        # Add alias if provided
        if alias:
            project['alias'] = alias

        # Insert the project into MongoDB, with no samples
        project_samples.set_rows(project, {})
        result = project_samples.insert_version(collection_handle, project)
        project_id = str(result.inserted_id)

        # Update project with its own ID
        collection_handle.update_one(
            {'_id': ObjectId(project_id)},
            {"$set": {'linkid': project_id}}
        )
        # A chain of one, as the other create paths make. Without it every
        # version added later is left off the chain too: predecessor_chain()
        # refuses to extend a predecessor that has no version_chain_id (#750).
        lineage.link_new_version(collection_handle, ObjectId(project_id), None)
        # An empty project is a real LIVE project that happens to hold no runs.
        # It contributes no feature rows but must still be counted as indexed,
        # or index_coverage() reads the site as permanently behind.
        project_content_changed(ObjectId(project_id))

        # Create empty project directory structure
        project_data_path = f"tmp/{project_id}"
        os.makedirs(project_data_path, exist_ok=True)

        messages.success(request, f"Empty project '{project_name}' created successfully. You can now add files to it.")

        # Return to project page with alias if available
        if alias:
            return redirect('project_page', project_name=f"{project_id}")
        else:
            return redirect('project_page', project_name=project_id)

    # GET request - render the same form used for creating regular projects
    return render(request, "pages/create_project.html", {'all_alias': get_all_alias()})


def removes_every_sample(old_project, samples_to_remove, new_files):
    """Would this edit leave the project with no samples at all?

    True only when the edit removes every sample the project has and adds none
    back.  The names compared are ``Sample_name`` from the feature rows, which
    is what the edit form posts -- *not* the ``runs`` keys, which are positional
    (``sample_1``) and never match.
    """
    if not samples_to_remove or new_files:
        return False
    remaining = set()
    for features in project_samples.rows(old_project).values():
        for feature in features or []:
            name = feature.get('Sample_name')
            if name:
                remaining.add(name)
    if not remaining:
        return False           # nothing to remove; not this case
    return remaining.issubset(set(samples_to_remove))


def _finalize_empty_version(form_data, user, temp_proj_id, previous_versions,
                            previous_views, old_subscribers, oldFeatured,
                            audit_event_type, keep_members=None):
    """Write the new version of a project whose samples were all removed.

    The aggregator cannot help here: given every sample excluded it aborts with
    "there is nothing left to aggregate", which is correct on its own terms --
    it has no empty result table to emit. But an empty project is a legitimate
    state in the version model, and removing every sample is something users are
    allowed to do, so the site makes the version itself.

    No aggregator, no payload: no archive is built, nothing goes to GridFS or
    S3, and the document's ``tarfile`` is None. Downloads of it 404, which is
    what a version with nothing in it should do. A later upload appends the next
    ordinal to the same chain and the project has samples again.

    Everything except the payload goes through the same builder the aggregated
    path uses, so the two cannot drift apart.

    Returns True on success; False leaves the caller to mark the placeholder
    failed exactly as an aggregation failure would be.
    """
    from django.http import QueryDict

    post = QueryDict('', mutable=True)
    post.update(form_data)
    form = UpdateForm(post)
    if not form.is_valid():
        logging.error(f"Form validation failed for empty version {temp_proj_id}: "
                      f"{form.errors}")
        return False

    project_id = ObjectId(temp_proj_id)
    project = {}
    # Resolved through get_current_user() on a stand-in request, the same way
    # the aggregated path does it, so 'creator' cannot come out different here.
    creator = get_current_user(type('obj', (object,), {'user': user})())
    build_project_document(
        project, form, form_to_dict(form), creator, {}, None,
        previous_versions or [], previous_views or [0, 0], old_subscribers)
    if keep_members is not None:
        project['project_members'] = keep_members

    # Nothing is extracted afterwards, so the version is complete as written.
    # The aggregated path leaves this False for extract_project_files to flip.
    project['FINISHED?'] = True
    # Both, and in this order, because project_changed() passes the dict
    # straight to add_project_to_site_statistics(), which reads _id off it
    # rather than from the database.
    project['_id'] = project_id
    project['linkid'] = str(project_id)

    # Rows included: build_project_document set them, to {}.
    project_samples.update_version(
        collection_handle, {'_id': project_id},
        {key: value for key, value in project.items() if key != '_id'},
        unset_fields=('aggregation_in_progress', 'original_project_name', 'owner'))

    # Same ordering as the aggregated path: the document is complete before it
    # is put in the chain, so nothing can observe a head that is still a
    # placeholder.
    lineage.link_new_version(collection_handle, project_id,
                             project.get('previous_versions'))
    # Nothing is extracted for an empty version, so it is complete here and
    # its visibility is the project's (see extract_project_files).
    lineage.sync_chain_visibility(collection_handle_primary, project_id,
                                  normalize_visibility_field(project['private']))

    if oldFeatured:
        project['featured'] = True
        collection_handle.update_one({'_id': project_id},
                                     {"$set": {'featured': True}})

    project_changed(project, normalize_visibility_field(project['private']))

    if audit_event_type is not None:
        try:
            log_project_audit_event(
                user=user,
                project_uuid=str(project_id),
                project_name=form_data.get('project_name', ''),
                is_new_version=True,
                aa_version=form_data.get('AA_version', 'NA'),
                ac_version=form_data.get('AC_version', 'NA'),
                asp_version=form_data.get('ASP_version', 'NA'),
                s3_uri=None,                 # there is no payload to point at
                event_type=audit_event_type,
                sample_count=0,
            )
        except Exception as audit_exc:
            logging.error(f"Failed to write audit log for empty version "
                          f"{temp_proj_id}: {audit_exc}")

    logging.info(f"Project {temp_proj_id}: every sample removed; wrote an empty "
                 f"version with no payload")
    return True



def _discard_failed_upload(temp_proj_id, rollback_project_id=None):
    """Remove what this upload stored before it failed.

    Called from every failure site in _process_and_aggregate_files. Only the
    exception class of failure reaches here; a killed worker runs no failure
    path, and the weekly sweep is the backstop for that.
    """
    return discard_failed_upload_payload(
        collection_handle_primary, db_handle_primary['fs.files'],
        delete_gridfs_file, temp_proj_id, rollback_project_id)


def _process_and_aggregate_files(file_fps, temp_proj_id, project_data_path, temp_directory, form_data, user, extra_metadata_file_fp, name_map_file_path=None, previous_versions=None, previous_views=None, old_subscribers=None, audit_event_type=None, oldFeatured=False, remap_name_to_alias=False, rollback_project_id=None, old_extra_metadata=None, exclude_samples=None, empty_edit=False, rollback_alias=None, keep_members=None):
    """
    Background thread function to process files and run aggregator.
    Updates the project once aggregation is complete.

    Args:
        file_fps: List of file paths to aggregate
        temp_proj_id: Temporary project ID (MongoDB ObjectId string — used as both DB _id and FS path segment)
        project_data_path: Path to project data directory
        temp_directory: Temporary directory for aggregation
        form_data: Form data dictionary
        user: User object
        extra_metadata_file_fp: Path to extra metadata file (optional)
        name_map_file_path: Path to name map file for sample remapping (optional)
        previous_versions: List of previous project versions (optional, for edit operations)
        previous_views: List containing [views, downloads] counts (optional, for edit operations)
        old_subscribers: List of subscriber emails (optional, for edit operations)
        audit_event_type: If not None, a project audit log entry is written at every outcome
                          (success or failure) using this event type string.  Pass None when
                          the caller (e.g. _process_edit_and_notify) will write the log itself.
        oldFeatured: Boolean indicating if the old project was featured (optional, for edit operations)
        rollback_project_id: When set (edit operations only), the old project's ID.  On any
                             failure the old project is restored to current/non-deleted state and
                             the failed placeholder is updated with rollback_project_id so that
                             project_page can redirect the user to the old project's edit page.
        exclude_samples: Sample names to leave out of the aggregation (optional).  Requires
                         AmpliconSuiteAggregator >= 8.3.0; see the guard below.
        rollback_alias: The old project's alias, put back with it on failure. The edit cleared
                        it from the old project to hand it to the new version.
    """

    def _do_rollback(failed_placeholder_id, old_project_id, error_msg):
        """Restore *old_project_id* and mark the failed placeholder so project_page redirects."""
        # 0. Take the failed version back out of the chain, before restoring
        #    the old one -- otherwise the chain briefly has two is_latest
        #    members, and if the second write fails it keeps them.  A no-op
        #    unless _create_project got far enough to link it.
        try:
            lineage.unlink_new_version(collection_handle,
                                       ObjectId(failed_placeholder_id))
        except Exception as unlink_err:
            logging.error(f"Failed to unlink failed version "
                          f"{failed_placeholder_id} from its chain: {unlink_err}")

        # 1. Restore old project to current, non-deleted state
        try:
            restored = dict(status_flags(LIVE))
            if rollback_alias:
                restored['alias_name'] = rollback_alias
            collection_handle.update_one(
                {'_id': ObjectId(old_project_id)},
                {
                    '$set': restored,
                    '$unset': {'delete_user': '', 'delete_date': ''}
                }
            )
            logging.info(f"Rolled back project {old_project_id} to current/active state")
        except Exception as rb_err:
            logging.error(f"Failed to rollback old project {old_project_id}: {rb_err}")

        # 2. Mark the failed placeholder (current: False so it doesn't appear on profile)
        #
        # This is the one write in the codebase with no status to name, and it
        # is not an oversight in the routing -- it is the defect itself.  The
        # placeholder was inserted with status_flags(LIVE), so clearing
        # 'current' while leaving 'delete' False produces delete=False,
        # current=False: DETACHED by classify(), and still reachable by URL --
        # which it has to stay, because project_page() reads rollback_project_id
        # off this document to send the user back to the restored version.
        #
        # The status is recorded rather than left behind. status_flags() refuses
        # to write DETACHED because it builds transitions *into* a status, and
        # nothing should deliberately move a document into "meaning lost". This
        # is the other job: recording what a document has *become*, which is what
        # status_after() is for and what scripts/maintenance/backfill_project_status.py already does.
        # Leaving it unwritten kept the 'LIVE' from the placeholder insert, so
        # every failed edit stored a status that lied and I2 counted it.
        #
        # What a failed placeholder *should* be is still open, and deliberately
        # not decided here. Measured 2026-08-29: 0 on prod, 2 on caper-dev. A
        # hazard at that size, not an incident, and a new status would change
        # read paths on a population that does not exist in production.
        try:
            current_doc = collection_handle_primary.find_one(
                {'_id': ObjectId(failed_placeholder_id)},
                {field: 1 for field in STATUS_FLAG_FIELDS + TOMBSTONE_MARKER_FIELDS}
            ) or {}
            collection_handle.update_one(
                {'_id': ObjectId(failed_placeholder_id)},
                {"$set": {
                    'FINISHED?': True,
                    'aggregation_failed': True,
                    'current': False,
                    'status': status_after(current_doc, current=False),
                    'error_message': error_msg,
                    'rollback_project_id': str(old_project_id),
                }}
            )
        except Exception as upd_err:
            logging.error(f"Failed to update failed placeholder {failed_placeholder_id}: {upd_err}")

        # Last, after the old version is safely back: remove what the failed
        # version stored. The restored project is read fresh inside, so any
        # file it still names is kept -- the rollback target must not lose
        # payload to the cleanup of the version that replaced it.
        _discard_failed_upload(failed_placeholder_id, old_project_id)

        # Both documents changed indexability, in opposite directions: the old
        # project is LIVE again and searchable, the placeholder is DETACHED and
        # must not be. This function has no site-statistics hook -- the counters
        # were never decremented for the placeholder, so there is nothing to put
        # back -- which is why the index is brought into line explicitly rather
        # than as a side effect of one.
        project_content_changed(old_project_id)
        project_content_changed(failed_placeholder_id)

    try:
        logging.info(f"_process_and_aggregate_files - start")

        # An edit that removed every sample. The aggregator cannot produce an
        # empty result and aborts if asked to, so the site writes the version
        # itself. Placed inside this try, after _do_rollback is defined, so a
        # failure here unwinds exactly the way an aggregation failure does --
        # the old version is already marked superseded by the time we get here.
        if empty_edit:
            if not _finalize_empty_version(
                    form_data, user, temp_proj_id, previous_versions,
                    previous_views, old_subscribers, oldFeatured,
                    audit_event_type, keep_members=keep_members):
                _err_msg = ('Form validation failed. Please check your project '
                            'information.')
                if rollback_project_id:
                    _do_rollback(temp_proj_id, rollback_project_id, _err_msg)
                else:
                    collection_handle.update_one(
                        {'_id': ObjectId(temp_proj_id)},
                        {"$set": {'FINISHED?': True,
                                  'aggregation_failed': True,
                                  'error_message': _err_msg}})
                    _discard_failed_upload(temp_proj_id)
            if os.path.exists(temp_directory):
                shutil.rmtree(temp_directory, ignore_errors=True)
            return

        print(AmpliconSuiteAggregator.__file__)
        print(f"AmpliconSuiteAggregator version: {AmpliconSuiteAggregator.__version__}")
        logging.info(f"_process_and_aggregate_files - Aggregator start")

        # Resolve to absolute paths so the Aggregator works correctly regardless of cwd
        abs_temp_directory = os.path.abspath(temp_directory)
        abs_name_map_file_path = os.path.abspath(name_map_file_path) if name_map_file_path else None

        agg_kwargs = {}
        if exclude_samples:
            # Fail loudly rather than aggregating without the exclusion: an old
            # aggregator would silently hand back a project that still contains
            # the sample the user asked us to remove, which is the one outcome
            # worse than an error.
            if 'exclude_samples' not in inspect.signature(Aggregator).parameters:
                raise RuntimeError(
                    f'Sample removal needs AmpliconSuiteAggregator >= 8.3.0, but '
                    f'{AmpliconSuiteAggregator.__file__} is version '
                    f'{AmpliconSuiteAggregator.__version__}.')
            agg_kwargs['exclude_samples'] = exclude_samples

        agg = Aggregator(
            input_paths=file_fps,
            project_name=str(temp_proj_id),
            name_map_file=abs_name_map_file_path,
            work_dir=abs_temp_directory,
            **agg_kwargs,
        )

        # A name that matched nothing means the user asked to remove a sample
        # that is not in the project — worth a log line, since the edit
        # otherwise reports success.
        for missing in getattr(agg, 'unmatched_exclusions', []):
            logging.warning(
                f"Project {temp_proj_id}: asked to remove sample {missing!r}, "
                f"which is not in the project.")

        logging.info(f"_process_and_aggregate_files - Aggregator END")

        if not agg.completed:
            _err_msg = 'Aggregation failed. Please ensure all uploaded samples have the same reference genome and are valid AmpliconSuite results.'
            if rollback_project_id:
                _do_rollback(temp_proj_id, rollback_project_id, _err_msg)
            else:
                # Brand-new project — just mark as failed (no rollback needed)
                collection_handle.update_one(
                    {'_id': ObjectId(temp_proj_id)},
                    {"$set": {
                        'FINISHED?': True,
                        'aggregation_failed': True,
                        'error_message': _err_msg,
                    }}
                )
                # Remove what this upload already stored. Only the exception
                # class of failure reaches here: a killed worker runs no failure
                # path at all, and the weekly sweep is the backstop for that.
                _discard_failed_upload(temp_proj_id)
            if os.path.exists(temp_directory):
                shutil.rmtree(temp_directory)
            logging.error(f"Aggregation failed for project {temp_proj_id}")
            if audit_event_type is not None:
                try:
                    log_project_audit_event(
                        user=user,
                        project_uuid=temp_proj_id,
                        project_name=form_data.get('project_name', ''),
                        is_new_version=True,
                        aa_version=form_data.get('AA_version', 'NA'),
                        ac_version=form_data.get('AC_version', 'NA'),
                        asp_version=form_data.get('ASP_version', 'NA'),
                        s3_uri=_get_project_s3_uri(temp_proj_id),
                        event_type=audit_event_type,
                        sample_count=0,
                    )
                except Exception as audit_exc:
                    logging.error(f"Failed to write audit log for project {temp_proj_id}: {audit_exc}")
            return

        ## after running aggregator, use the aggregated file for project creation:
        logging.info(f"Aggregated filename: {agg.aggregated_filename}")

        # Before anything is stored. Raising here reaches the handler below, which
        # rolls an edit back to the old version or marks a new project as failed.
        refuse_new_version_over_limit(
            agg.aggregated_filename, extra_metadata_file_fp, old_extra_metadata,
            remap_names_to_alias=(name_map_file_path is not None))

        # Read the aggregated file and create a temporary uploaded file
        with open(agg.aggregated_filename, 'rb') as f:
            temp_file = TemporaryUploadedFile(
                name=os.path.basename(agg.aggregated_filename),
                content_type='application/gzip',
                size=os.path.getsize(agg.aggregated_filename),
                charset=None
            )
            # Copy file in chunks
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                temp_file.write(chunk)
            temp_file.seek(0)

        # Create a mock request object with the aggregated file
        from django.http import QueryDict
        mock_request = type('obj', (object,), {
            'FILES': {'document': temp_file},
            'POST': QueryDict('', mutable=True),
            'user': user
        })()
        mock_request.POST.update(form_data)

        # Recreate form from saved data.
        # Use UpdateForm so that the version fields (AA_version, AC_version,
        # ASP_version) — which are only defined on UpdateForm, not RunForm —
        # are parsed into cleaned_data and available to create_project_helper.
        form = UpdateForm(mock_request.POST)

        # Validate the form before passing to _create_project
        if not form.is_valid():
            logging.error(f"Form validation failed in _process_and_aggregate_files: {form.errors}")
            _err_msg = 'Form validation failed. Please check your project information.'
            if rollback_project_id:
                _do_rollback(temp_proj_id, rollback_project_id, _err_msg)
            else:
                collection_handle.update_one(
                    {'_id': ObjectId(temp_proj_id)},
                    {"$set": {
                        'FINISHED?': True,
                        'aggregation_failed': True,
                        'error_message': _err_msg,
                    }}
                )
                # Remove what this upload already stored. Only the exception
                # class of failure reaches here: a killed worker runs no failure
                # path at all, and the weekly sweep is the backstop for that.
                _discard_failed_upload(temp_proj_id)
            if os.path.exists(temp_directory):
                shutil.rmtree(temp_directory)
            logging.error(f"Form validation failed for project {temp_proj_id}")
            if audit_event_type is not None:
                try:
                    log_project_audit_event(
                        user=user,
                        project_uuid=temp_proj_id,
                        project_name=form_data.get('project_name', ''),
                        is_new_version=True,
                        aa_version=form_data.get('AA_version', 'NA'),
                        ac_version=form_data.get('AC_version', 'NA'),
                        asp_version=form_data.get('ASP_version', 'NA'),
                        s3_uri=_get_project_s3_uri(temp_proj_id),
                        event_type=audit_event_type,
                        sample_count=0,
                    )
                except Exception as audit_exc:
                    logging.error(f"Failed to write audit log for project {temp_proj_id}: {audit_exc}")
            return
        
        # Now process the aggregated file through _create_project
        # Pass the placeholder project ID so it updates in place
        # Also pass version history parameters if provided (for edit operations)
        # Build audit_params to pass into _create_project so the log is written
        # after the S3 upload finishes (real URI + file size available).
        # NOTE: sample_count is intentionally omitted here; the on_complete callback
        # inside _create_project fetches it live from MongoDB after the project document
        # has been fully written, so the count reflects the new samples.
        cp_audit_params = None
        if audit_event_type is not None:
            cp_audit_params = {
                'user': user,
                'project_name': form_data.get('project_name', ''),
                'aa_version': form_data.get('AA_version', 'NA'),
                'ac_version': form_data.get('AC_version', 'NA'),
                'asp_version': form_data.get('ASP_version', 'NA'),
                'event_type': audit_event_type,
            }

        if previous_versions is not None or previous_views is not None or old_subscribers is not None:
            success = _create_project(form, mock_request, extra_metadata_file_fp,
                                       old_extra_metadata=old_extra_metadata,
                                       placeholder_project_id=temp_proj_id,
                                       previous_versions=previous_versions or [],
                                       previous_views=previous_views or [0, 0],
                                       old_subscribers=old_subscribers,
                                       audit_params=cp_audit_params,
                                       oldFeatured=oldFeatured, remap_name_to_alias=(name_map_file_path is not None),
                                       keep_members=keep_members)

        else:
            success = _create_project(form, mock_request, extra_metadata_file_fp, 
                                       old_extra_metadata=old_extra_metadata,
                                       placeholder_project_id=temp_proj_id, 
                                       audit_params=cp_audit_params,
                                       remap_name_to_alias=(name_map_file_path is not None))

        # Don't clean up temp directory yet - the background extraction thread needs access to the tar file
        # The cleanup will happen in extract_project_files after extraction completes

        if not success:
            _err_msg = 'The input file was not a valid aggregation. Please see site documentation.'
            if rollback_project_id:
                _do_rollback(temp_proj_id, rollback_project_id, _err_msg)
            else:
                collection_handle.update_one(
                    {'_id': ObjectId(temp_proj_id)},
                    {"$set": {
                        'FINISHED?': True,
                        'aggregation_failed': True,
                        'error_message': _err_msg,
                    }}
                )
                # Remove what this upload already stored. Only the exception
                # class of failure reaches here: a killed worker runs no failure
                # path at all, and the weekly sweep is the backstop for that.
                _discard_failed_upload(temp_proj_id)
            logging.error(f"Project creation failed for {temp_proj_id}")
            # _create_project did not reach the upload step so log here directly
            if audit_event_type is not None:
                try:
                    log_project_audit_event(
                        user=user,
                        project_uuid=temp_proj_id,
                        project_name=form_data.get('project_name', ''),
                        is_new_version=True,
                        aa_version=form_data.get('AA_version', 'NA'),
                        ac_version=form_data.get('AC_version', 'NA'),
                        asp_version=form_data.get('ASP_version', 'NA'),
                        s3_uri=None,
                        event_type=audit_event_type,
                        sample_count=0,
                    )
                except Exception as audit_exc:
                    logging.error(f"Failed to write audit log for project {temp_proj_id}: {audit_exc}")
        else:
            if rollback_project_id:
                retarget_count = retarget_deleted_version_tombstones(
                    collection_handle,
                    rollback_project_id,
                    temp_proj_id,
                )
                if retarget_count:
                    logging.info(
                        f"Retargeted {retarget_count} deleted-version tombstones "
                        f"from {rollback_project_id} to {temp_proj_id}"
                    )
            agg_version = getattr(AmpliconSuiteAggregator, '__version__', None) or 'NA'
            collection_handle.update_one(
                {'_id': ObjectId(temp_proj_id)},
                {'$set': {'aggregator_version': agg_version}}
            )
            logging.info(f"Project {temp_proj_id} aggregation complete (aggregator version: {agg_version})")
            # Audit log is handled inside _create_project / upload_file_to_s3 callback


    except BaseException as e:

        logging.error(f"Error in background aggregation for project {temp_proj_id}: {str(e)}")
        logging.error(traceback.format_exc())

        # str(e) is '1' for the SystemExit the aggregator raises when it aborts,
        # which told the user the exit status and threw away the sentence saying
        # what was wrong with their input.
        _err_msg = aggregation_error_message(e)
        if rollback_project_id:
            try:
                _do_rollback(temp_proj_id, rollback_project_id, _err_msg)
            except Exception as rb_outer:
                logging.error(f"_do_rollback itself raised: {rb_outer}")
        else:
            # Brand-new project — just mark as failed
            try:
                collection_handle.update_one(
                    {'_id': ObjectId(temp_proj_id)},
                    {"$set": {
                        'FINISHED?': True,
                        'aggregation_failed': True,
                        'error_message': _err_msg,
                    }}
                )
                # Remove what this upload already stored. Only the exception
                # class of failure reaches here: a killed worker runs no failure
                # path at all, and the weekly sweep is the backstop for that.
                _discard_failed_upload(temp_proj_id)
            except:
                pass

        if audit_event_type is not None:
            try:
                log_project_audit_event(
                    user=user,
                    project_uuid=temp_proj_id,
                    project_name=form_data.get('project_name', ''),
                    is_new_version=True,
                    aa_version=form_data.get('AA_version', 'NA'),
                    ac_version=form_data.get('AC_version', 'NA'),
                    asp_version=form_data.get('ASP_version', 'NA'),
                    s3_uri=_get_project_s3_uri(temp_proj_id),
                    event_type=audit_event_type,
                    sample_count=0,
                )
            except Exception as audit_exc:
                logging.error(f"Failed to write audit log for project {temp_proj_id}: {audit_exc}")


@_redirect_as_json_for_xhr
def create_project(request):
    if request.method == "POST":
        # The page offers the form only to signed-in users, but nothing stopped
        # the POST itself: an anonymous one made a project with creator '' and
        # no members, which nobody could then edit, delete or (if private) see.
        if not request.user.is_authenticated:
            return HttpResponse("Sign in to create a project.", status=403)
        ## preprocess request
        # request = preprocess(request)
        logging.info(f"Starting create project")
        form = RunForm(request.POST)
        if not form.is_valid():
            # An unticked license box, most often. This was a bare 404.
            return render(request, 'pages/create_project.html',
                          {'run': form, 'all_alias': json.dumps(get_all_alias())},
                          status=400)
        
        # The project's samples do not exist until the archive is aggregated, so
        # only the sheet's own shape can be checked here.
        sheet = request.FILES.get("metadataFile")
        refusal = metadata_sheet_refusal(sheet) if sheet else None
        if refusal is not None:
            return render(request, 'pages/create_project.html',
                          {'run': form, 'all_alias': json.dumps(get_all_alias()),
                           'alert_message': refusal},
                          status=400)

        # Get the remap_sample_names parameter from POST request
        remap_sample_names = request.POST.get('remap_sample_names', 'false').lower() == 'true'
        print(f'Remap sample names with sample_name_alias: {remap_sample_names}')
        
        ## check multi files, send files to GP and run aggregator there:
        file_fps = []
        temp_proj_id = str(ObjectId())  ## Generate a valid MongoDB ObjectId
        files = request.FILES.getlist('document')
        project_data_path = f"tmp/{temp_proj_id}" ## to change
        
        # Create name map file BEFORE save_metadata_file consumes the uploaded file
        name_map_file_path = None
        if remap_sample_names:
            metadata_file = request.FILES.get("metadataFile")
            if metadata_file:
                # Create name map in the project data path
                name_map_file_path = create_name_map_from_metadata(metadata_file, project_data_path)
                
                # Reset file pointer so save_metadata_file can read it
                if hasattr(metadata_file, 'seek'):
                    metadata_file.seek(0)
                
                if name_map_file_path:
                    logging.info(f"Name map file created at: {name_map_file_path}")
                    print(f"Name map file created for sample remapping: {name_map_file_path}")
                else:
                    logging.warning("Failed to create name map file - sample_name_alias column may be missing")
                    print("Warning: Could not create name map file. Proceeding without remapping.")
            else:
                logging.warning("Remap requested but no metadata file provided")
        
        # Now save the metadata file (this will consume the file)
        extra_metadata_file_fp = save_metadata_file(request, project_data_path)
        
        logging.info(f"CreateProject - START save files to disk")
        # Save files to disk
        # Ensure the directory exists
        os.makedirs(project_data_path, exist_ok=True)
        
        for file in files:
            try:
                # Save the file manually instead of using fs.save() to avoid temp file issues in Docker
                file_path = os.path.join(project_data_path, file.name)
                with open(file_path, 'wb') as destination:
                    # If file is in memory, it has chunks()
                    if hasattr(file, 'chunks'):
                        for chunk in file.chunks():
                            destination.write(chunk)
                    # Otherwise read the file directly
                    else:
                        destination.write(file.read())
                logging.info(f"Successfully saved file to {file_path}")
                file_fps.append(file_path)
            except Exception as e:
                logging.error(f"Error saving file {file.name}: {e}", exc_info=True)
                raise
            finally:
                # Ensure file is closed even if error occurs
                try:
                    file.close()
                except Exception as e:
                    logging.error(f"Error closing file {getattr(file, 'name', repr(file))}: {e}", exc_info=True)
        temp_directory = os.path.join('./tmp/', str(temp_proj_id))
        logging.info(f"CreateProject - FINISHED save files to disk")
        # Create a placeholder "processing" project in the database
        form_dict = form_to_dict(form)
        project_name = form_dict.get('project_name', 'Unnamed Project')
        
        _now = get_date()
        placeholder_project = {
            '_id': ObjectId(temp_proj_id),  # temp_proj_id is already a valid ObjectId string
            'project_name': f"{project_name} (Processing...)",
            'original_project_name': project_name,
            'linkid': temp_proj_id,
            'FINISHED?': False,
            'aggregation_in_progress': True,
            'created_at': datetime.datetime.now(),
            'date_created': _now,
            'date': _now,
            'update_date': _now,
            'owner': request.user.username if request.user.is_authenticated else 'anonymous',
            'private': normalize_visibility_field(form_dict.get('private', 'private')),
            'sample_count': 0,
            **status_flags(LIVE),  # live head of a new chain
            # Seed project_members with the owner so the profile page query finds this
            # placeholder immediately and access-control lets the owner view/delete it
            # even if aggregation fails before _process_and_aggregate_files can update it.
            'project_members': list(filter(None, {
                request.user.username if request.user.is_authenticated else None,
                getattr(request.user, 'email', None) if request.user.is_authenticated else None,
            })),
        }
        
        project_samples.set_rows(placeholder_project, {})
        project_samples.insert_version(collection_handle, placeholder_project)
        # Index-only; see the note on the edit path's placeholder for why this
        # must not be project_changed().
        project_content_changed(placeholder_project['_id'])
        logging.info(f"CreateProject - placeholder insert complete")
        # Audit log is written inside _process_and_aggregate_files after aggregation
        # completes (or fails), so it captures the real S3 URI, file size, and sample count.
        # Save form data for the background thread
        form_data = dict(request.POST)
        # Convert lists to single values for QueryDict compatibility
        for key, value in form_data.items():
            if isinstance(value, list) and len(value) == 1:
                form_data[key] = value[0]
        
        # Start background thread to process and aggregate files
        #agg_thread = Thread(
        #    target=_process_and_aggregate_files,
        #    args=(file_fps, temp_proj_id, project_data_path, temp_directory, 
        #          form_data, request.user, extra_metadata_file_fp)
        #)
        #agg_thread.start()
        logging.info(f"CreateProject - start background thread to _process_and_aggregate_files")
        _thread_executor.submit(
            _process_and_aggregate_files,
            file_fps, temp_proj_id, project_data_path, temp_directory,
            form_data, request.user, extra_metadata_file_fp, name_map_file_path,
            None, None, None, AUDIT_EVENT_CREATE,
            task_label=f'Project Create: {temp_proj_id}',
        )
        # Immediately redirect to the processing project page
        logging.info(f"CreateProject - finished launch of background thread to _process_and_aggregate_files")

        return redirect('project_page', project_name=temp_proj_id)
    else:
        # The page has nothing for a visitor who is not signed in: send them to
        # sign in, and back here after.
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        form = RunForm()
    return render(request, 'pages/create_project.html', {'run' : form,
                                                         'all_alias' : json.dumps(get_all_alias())})


def _resolved_tool_versions(project, fallback):
    """The tool versions as stored on the finished document, not as typed.

    The upload form's version fields default to the placeholder 'NA', and most
    submitters leave them there; get_tool_versions() then fills the document in
    from what was actually detected inside the uploaded data. Logging the form
    value recorded the placeholder, so the admin audit table compared 'NA'
    against a real version and called it a mismatch -- 12 of the 70 live
    documents on dev on 2026-08-30, every one of that shape and not one a
    genuine disagreement between two real values.

    The document wins where it has a value; *fallback* (what the user typed) is
    used only when it does not, which is the case on the failure paths where no
    aggregation ever ran.
    """
    def pick(key):
        stored = (project or {}).get(key)
        stored = str(stored).strip() if stored is not None else ''
        if stored and stored.upper() != 'NA':
            return stored
        return fallback.get(key.lower().replace('_version', '') + '_version',
                            fallback.get(key, 'NA'))

    return pick('AA_version'), pick('AC_version'), pick('ASP_version')


def _create_project(form, request, extra_metadata_file_fp = None, old_extra_metadata = None,  previous_versions = [], previous_views = [0, 0], old_subscribers = None, agg_fp = None, placeholder_project_id=None, audit_params=None, oldFeatured=False, remap_name_to_alias=False, keep_members=None):
    """
    Creates or updates a project.
    
    If placeholder_project_id is provided, updates that existing project in place.
    Otherwise, creates a new project.

    audit_params: optional dict with keys user, project_name, aa_version, ac_version,
                  asp_version, event_type, sample_count.  When provided, a project audit
                  log entry is written:
                    - after the S3 upload completes (if S3 is enabled) so the real file
                      size is captured, or
                    - immediately after project creation (if S3 is not enabled).
    """
    # it could be a new file was provided at the same time as sampels to be
    # removed from the project. That can't be done until runs is populated in the project
    samples_to_remove = request.POST.getlist('samples_to_remove')

    form_dict = form_to_dict(form)
    project_name = form_dict['project_name']
    publication_link = form_dict['publication_link']
    user = get_current_user(request)
    # file download
    request_file = request.FILES['document'] if 'document' in request.FILES else None
    logging.debug("request_file var:" + str(request.FILES['document'].name))

    # If updating a placeholder, use that ID; otherwise generate new temp ID
    if placeholder_project_id:
        tmp_id = placeholder_project_id
        project_id = ObjectId(placeholder_project_id)
        project_data_path = f"tmp/{tmp_id}"
    else:
        ## try to get metadata file
        project, tmp_id = create_project_helper(form, user, request_file, previous_versions = previous_versions, previous_views = previous_views, old_subscribers = old_subscribers)
        if project is None or tmp_id is None:
            return None
        project['sample_name_remap_enabled'] = bool(remap_name_to_alias)
        project_data_path = f"tmp/{tmp_id}"

        # Create new project
        new_id = project_samples.insert_version(collection_handle, project)
        project_changed(project, normalize_visibility_field(project['private']))
        project_id = new_id.inserted_id

        # Put the document in its chain: a new project is a chain of one, an
        # edit appends to the chain its predecessors are already in. The
        # predecessor is read out of the chain rather than off the end of
        # previous_versions[], so it does not matter that nothing orders that
        # array. Done here rather than in create_project_helper() because the
        # _id is minted by the insert.
        lineage.link_new_version(collection_handle, project_id,
                                 project.get('previous_versions'))

        # move the project location to a new name using the UUID to prevent name collisions
        new_project_data_path = f"tmp/{project_id}"
        os.rename(project_data_path, new_project_data_path)
        project_data_path = new_project_data_path

    # For placeholder updates, create the project data now
    if placeholder_project_id:
        project, _ = create_project_helper(form, user, request_file, tmp_id=tmp_id,
                                          previous_versions=previous_versions,
                                          previous_views=previous_views,
                                          old_subscribers=old_subscribers)
        if project is None:
            return False

        if keep_members is not None:
            project['project_members'] = keep_members
        project['sample_name_remap_enabled'] = bool(remap_name_to_alias)
        # Update the placeholder project with real data
        project['_id'] = project_id
        project['linkid'] = str(project_id)
        

        # Remove placeholder-specific fields and ensure project_name doesn't have "(Processing...)"
        update_fields = {k: v for k, v in project.items() if k not in ['_id']}

        # Remove aggregation-specific placeholder fields.  update_fields
        # carries the rows build_project_document put in the document.
        project_samples.update_version(
            collection_handle, {'_id': project_id}, update_fields,
            unset_fields=('aggregation_in_progress', 'original_project_name', 'owner'))
        # The placeholder was inserted as LIVE before aggregation started, but
        # without pointers: until the real document lands there is nothing to
        # append to a chain, and a failed aggregation must not leave a chain
        # with a head the user was told had failed. _do_rollback() undoes this.
        lineage.link_new_version(collection_handle, project_id,
                                 project.get('previous_versions'))

        if oldFeatured:
            project['featured'] = True
            collection_handle.update_one({'_id': project_id}, {"$set": {'featured': True}})

        project_changed(project, normalize_visibility_field(project['private']))

    file_location = f'{project_data_path}/{request_file.name}'
    logging.debug("file stats: " + str(os.stat(file_location).st_size))

    # extract the files async also using thread pool
    _thread_executor.submit(
        extract_project_files,
        tarfile, file_location, project_data_path, project_id,
        extra_metadata_file_fp, old_extra_metadata, samples_to_remove,
        remap_names_to_alias=remap_name_to_alias,
        task_label=f'File Extraction: {project_id}',
    )

    if settings.USE_S3_DOWNLOADS:
        # Build the audit callback so the log is written only after the upload
        # finishes and the real S3 URI / file size are known.
        s3_key_suffix = f'{project_id}/{project_id}.tar.gz'
        on_complete = None
        if audit_params:
            _ap = audit_params  # capture for closure
            _pid = project_id   # capture for closure
            def on_complete(s3_uri, file_size_bytes):
                # Fetch sample_count here, after _create_project has written the
                # real project document to MongoDB, so the count is accurate.
                try:
                    _proj = collection_handle.find_one({'_id': ObjectId(str(_pid))})
                    _sample_count = (
                        (_proj['sample_count'] if 'sample_count' in _proj
                         else project_samples.sample_count(_proj))
                        if _proj else 0
                    )
                except Exception:
                    _sample_count = 0
                    _proj = None
                # Same reason the sample count is fetched here rather than
                # passed in: the document is only complete at this point.
                _aa, _ac, _asp = _resolved_tool_versions(_proj, _ap)
                log_project_audit_event(
                    user=_ap['user'],
                    project_uuid=str(_pid),
                    project_name=_ap.get('project_name', ''),
                    is_new_version=True,
                    aa_version=_aa,
                    ac_version=_ac,
                    asp_version=_asp,
                    s3_uri=s3_uri,
                    event_type=_ap.get('event_type'),
                    sample_count=_sample_count,
                )
        # load the zip asynch to S3 for later use
        _thread_executor.submit(
            upload_file_to_s3,
            f'{project_data_path}/{request_file.name}',
            s3_key_suffix,
            on_complete,
            task_label=f'S3 Upload: {s3_key_suffix}',
        )
    elif audit_params:
        # S3 not configured – write the log immediately (no file size available).
        # Fetch sample_count live so it reflects what _create_project just wrote.
        try:
            _proj = collection_handle.find_one({'_id': ObjectId(str(project_id))})
            _sample_count = (
                (_proj['sample_count'] if 'sample_count' in _proj
                         else project_samples.sample_count(_proj))
                if _proj else 0
            )
        except Exception:
            _sample_count = 0
            _proj = None
        _aa, _ac, _asp = _resolved_tool_versions(_proj, audit_params)
        log_project_audit_event(
            user=audit_params['user'],
            project_uuid=str(project_id),
            project_name=audit_params.get('project_name', ''),
            is_new_version=True,
            aa_version=_aa,
            ac_version=_ac,
            asp_version=_asp,
            s3_uri=None,
            event_type=audit_params.get('event_type'),
            sample_count=_sample_count,
        )

    # Return success (True) for placeholder updates, or the new_id for new projects
    return True if placeholder_project_id else new_id


## make a create_project_helper for project creation code
def create_project_helper(form, user, request_file, save = True, tmp_id = uuid.uuid4().hex, from_api = False, previous_versions = [], previous_views = [0, 0], old_subscribers = None):
    """
    Creates a project dictionary from

    """
    form_dict = form_to_dict(form)
    project_name = form_dict['project_name']
    publication_link = form_dict['publication_link']
    project = dict()
    # download_file(project_name, form_dict['file'])
    # runs = samples_to_dict(form_dict['file'])

    # file download

    if request_file:
        project_data_path = f"tmp/{tmp_id}"
        # create a new instance of FileSystemStorage
        if save:
            # Ensure the directory exists
            os.makedirs(project_data_path, exist_ok=True)
            
            # Save the file manually instead of using fs.save() to avoid temp file issues in Docker
            file_path = os.path.join(project_data_path, request_file.name)
            try:
                with open(file_path, 'wb') as destination:
                    # If file is in memory, it has chunks()
                    if hasattr(request_file, 'chunks'):
                        for chunk in request_file.chunks():
                            destination.write(chunk)
                    # Otherwise read the file directly
                    else:
                        destination.write(request_file.read())
                logging.info(f"Successfully saved file to {file_path}")
                file = request_file.name
            except Exception as e:
                logging.error(f"Error saving file to {file_path}: {e}")
                raise
            finally:
                # Close the request_file now that it's been saved to disk
                # All subsequent operations use the file on disk, not this file object
                try:
                    request_file.close()
                except Exception as e:
                    logging.error(f"Error closing request_file {getattr(request_file, 'name', repr(request_file))}: {e}", exc_info=True)
            #file_exists = os.path.exists(project_data_path+ "/" + request_file.name)
            #if settings.USE_S3_DOWNLOADS and file_exists:
            #    # we need to upload it to S3, we use the same path as here in the bucket to keep things simple
            #    session = boto3.Session(profile_name=settings.AWS_PROFILE_NAME)
            #    s3client = session.client('s3')
            #    print(f'==== XXX STARTING uploaded to {project_data_path}/{request_file.name}')
            #    s3client.upload_file(f'{project_data_path}/{request_file.name}', settings.S3_DOWNLOADS_BUCKET, f'{settings.S3_DOWNLOADS_BUCKET_PATH}{project_data_path}/{request_file.name}')
            #    print('==== XXX uploaded to bucket')

    # extract contents of file
    if from_api:
        file_location = request_file.name
    else:
        file_location = f'{project_data_path}/{request_file.name}'

    # extract only run.json now because we will need it for project creation.
    # defer the rest to another thread to keep this faster
    # with tarfile.open(file_location, "r:gz") as tar_file:
    #     #tar_file.extractall(path=project_data_path)
    #     files_i_want = ['./results/run.json']
    #     tar_file.extractall(members=[x for x in tar_file.getmembers() if x.name in files_i_want],
    #                         path=project_data_path)

    failed = False
    # print(f'{file_location}')
    logging.debug("FILE LOCATION EXISTS: " + str(os.path.exists(file_location)))
    logging.debug("PROJECT LOCATION EXISTS: " + str(os.path.exists(project_data_path)))
    with tarfile.open(file_location, 'r') as tar:
        try:
            # run_location = [run for run in tar.getnames() if 'run.json' in run]
            # Literal name, so not a traversal vector by itself — but a symlink
            # member of that exact name would be, hence the safe extract.
            if not safe_extract_member(tar, 'results/run.json', project_data_path):
                raise ValueError('Refused unsafe results/run.json member')
        except:
            logging.error(str(file_location) + " had an issue. could not place ./results/run.json into " + project_data_path)
            failed = True
            # return None, None

    if failed:
        logging.debug("Deleting " + str(file_location))
        # os.remove(file_location)
        return None, None


    with open(file_location, "rb") as tar_file:
        # tmp_id is the real project id on the placeholder path (an edit, and
        # every create that goes through _process_and_aggregate_files); on a
        # direct create it is still a uuid, which as_object_id() rejects, so the
        # row is stored unlabelled and the backfill completes it from the
        # document. Writing the intended id when it is known is what makes a
        # crashed ingestion leave a file that says what it was for.
        project_tar_id = put_with_backlink(
            fs_handle, tar_file, project_id=tmp_id, feature_key='tarfile')


    #get run.json
    run_path = f'{project_data_path}/results/run.json'

    # Create a file at the run.json path to
    # serve as a flag to tell whether or not the file extraction process has finished.
    # if not finished and the user tries to go to the project, then render a loading screen.

    finish_flag = f"{project_data_path}/results/finished_project_creation.txt"
    with open(finish_flag, 'w') as finish_flag_file:
        finish_flag_file.write("NOT_FINISHED")
    
    with open(run_path, 'r') as run_json:
        runs = samples_to_dict(run_json)

    print('creating project now')
    build_project_document(project, form, form_dict, user, runs, project_tar_id,
                           previous_versions, previous_views, old_subscribers)
    return project, tmp_id


def build_project_document(project, form, form_dict, user, runs, project_tar_id,
                           previous_versions, previous_views, old_subscribers):
    """Fill in every field of a project document that does not come from the
    payload -- name, description, visibility, members, versions, counters.

    Split out of create_project_helper() so that a version with no samples can
    be written by the same code as a version with samples. An empty version
    passes runs={} and project_tar_id=None; nothing else about the document
    differs, and nothing here reads the archive. Keeping it one function is the
    point: two writers of the same document shape is how most of the divergence
    in this area started.
    """
    current_user = user
    project['creator'] = current_user
    project['project_name'] = form_dict['project_name']
    project['publication_link'] = form_dict['publication_link']
    project['description'] = form_dict['description']
    project['tarfile'] = project_tar_id
    project['date_created'] = get_date()
    project['date'] = get_date()
    project['private'] = normalize_visibility_field(form_dict['private'])
    project.update(status_flags(LIVE))  # the new document is the chain head
    project['previous_versions'] = previous_versions
    project['update_date'] = get_date()
    user_list = create_user_list(form_dict['project_members'], current_user)
    project['project_members'] = user_list
    project_samples.set_rows(project, replace_underscore_keys(runs))
    project['Oncogenes'] = get_project_oncogenes(runs)
    project['Classification'] = get_project_classifications(runs)
    project['FINISHED?'] = False
    # Version-level emptiness, derived from what this version actually holds.
    # Not the chain-level EMPTY of the spec's model -- that one is every member
    # being a tombstone, stays derived, and is a different question.
    project['EMPTY?'] = not runs
    # A new version starts both counters at zero. Nothing is carried forward,
    # which is the whole reason the project's number can be a sum: seeding a
    # version from its predecessor makes the two overlap by an amount nobody
    # records, and no later arithmetic recovers the split. The counts the older
    # versions earned are not lost -- they stay on those versions, and the
    # project's total is the sum across the chain.
    project['views'] = 0
    project['downloads'] = 0
    project['alias_name'] = form_dict['alias']
    project['keep_current'] = bool(form_dict.get('keep_current'))
    project['sample_count'] = len(runs)

    # Preserve subscribers from previous version if provided
    if old_subscribers is not None:
        project['subscribers'] = old_subscribers
    else:
        project['subscribers'] = []

    # Pre-seed version fields from form data (user-provided values on the edit form).
    # form_to_dict() only captures model fields via model_to_dict(), so AA_version /
    # AC_version / ASP_version — which are extra CharField fields on UpdateForm, not
    # model fields — must be read directly from form.cleaned_data.
    # get_tool_versions() will then merge these with any versions detected inside the
    # uploaded feature data, producing the correct union.
    #
    # Important: treat blank and the default placeholder 'NA' (any case) as "not
    # provided".  When the user leaves a version field at 'NA', we want the versions
    # that the aggregation detected from the actual sample data to win, not the
    # placeholder.  Only pre-seed when the user has typed a real version string.
    if hasattr(form, 'cleaned_data'):
        for ver_key in ('AA_version', 'AC_version', 'ASP_version'):
            form_val = str(form.cleaned_data.get(ver_key, '') or '').strip()
            if form_val and form_val.upper() != 'NA':
                project[ver_key] = form_val

    # iterate over project['runs'] and get the unique values across all runs
    # of AA_version, AC_version and 'AS-P_version'. Then add them to the project dict
    #substutiting ASP_version for AS-P_version
    get_tool_versions(project, runs)

    return project


def get_tool_versions(project, runs):
    def get_existing_versions(key):
        val = project.get(key)
        if val and isinstance(val, str) and val != 'NA':
            return set(map(str.strip, val.split(',')))
        return set()

    aa_versions = get_existing_versions('AA_version')
    ac_versions = get_existing_versions('AC_version')
    asp_versions = get_existing_versions('ASP_version')
    reconstruction_tools = get_existing_versions('Reconstruction_tools')
    coral_versions = get_existing_versions('CoRAL_version')

    def add_feature_version(version_set, feature, *keys):
        for key in keys:
            version = feature.get(key)
            if version and version != 'Not Provided':
                version_set.add(version)
                return
    
    for sample, features in runs.items():
        for feature in features:
            # Aggregator <=6 used abbreviated version keys. Aggregator 7
            # writes the tools' full names; accept both archive schemas.
            add_feature_version(
                aa_versions, feature,
                'AmpliconArchitect version', 'AA version')
            add_feature_version(
                ac_versions, feature,
                'AmpliconClassifier version', 'AC version')
            add_feature_version(
                asp_versions, feature,
                'AmpliconSuite-pipeline version', 'AS-p version')
            reconstruction_tool = feature.get(
                'Reconstruction tool', feature.get('Reconstruction_tool'))
            reconstruction_version = feature.get(
                'Reconstruction version', feature.get('Reconstruction_version'))
            if reconstruction_tool and reconstruction_tool != 'Not Provided':
                reconstruction_tools.add(reconstruction_tool)
            if reconstruction_tool == 'CoRAL' and reconstruction_version:
                coral_versions.add(reconstruction_version)
    project['AA_version'] = process_version_set(aa_versions)
    project['AC_version'] = process_version_set(ac_versions)
    project['ASP_version'] = process_version_set(asp_versions)
    project['Reconstruction_tools'] = process_version_set(reconstruction_tools)
    project['CoRAL_version'] = process_version_set(coral_versions)


def process_version_set(version_set):
    """Return 'NA' if only None, the value if one, or comma-separated if multiple."""
    version_list = [v for v in version_set if v is not None]
    if not version_list:
        return 'NA'
    elif len(version_list) == 1:
        return str(version_list[0])
    else:
        return ', '.join(str(v) for v in version_list)


def llms_txt(request):
    """
    Serve /llms.txt -- the agent-facing description of this site.

    Same file-resolution reasoning as robots() below, and for the same reasons:
    the project's own static directory is what git deploys and what the
    container bind-mounts, while STATIC_ROOT can be a stale collectstatic copy
    that a source-only deploy never refreshes.

    Why this file exists at all: an AI assistant asked about ecDNA in some gene
    has no way to know this site has primary data, or that the cheap way to read
    it is the REST API rather than the rendered pages.  robots.txt can only say
    what is permitted; this says what is *useful*, and points at
    /api/v1/openapi.json for the exact contract.
    """
    project_static = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static')
    path = os.path.join(project_static, 'llms.txt')

    if not os.path.exists(path):
        candidate = os.path.join(settings.STATIC_ROOT or '', 'llms.txt')
        path = candidate if os.path.exists(candidate) else None

    if not path:
        logging.warning("llms.txt not found in %s or STATIC_ROOT", project_static)
        raise Http404("llms.txt not found")

    with open(path, 'r', encoding='utf-8') as handle:
        return HttpResponse(handle.read(), content_type='text/plain; charset=utf-8')


def mezzanine_search(request):
    """
    Answer Mezzanine's /search/ with a 404.

    ``mezzanine.urls`` mounts a search over CMS pages and blog posts there. The
    blog app is not installed, so every request raised ImproperlyConfigured
    and returned a 500 (two on prod 2026-10-20, both from a path scanner).
    This site's search is /search_results/, which takes form POSTs, so there
    is nothing to redirect to.
    """
    raise Http404("No such page")


def robots(request):
    """
    View for robots.txt.

    Read from this project's own static directory, which is what git deploys and
    what the container bind-mounts.  Two traps this avoids:

    * settings.STATIC_ROOT resolves to a collectstatic output directory that the
      runtime bind-mount shadows and that a source-only deploy never refreshes.
      On prod that copy was dated Apr 2024, so edits to the tracked
      robots.txt silently had no effect.
    * staticfiles finders cannot be used here: other installed apps (Mezzanine)
      ship their own permissive robots.txt, and whichever sorts first in
      INSTALLED_APPS wins -- which would serve "Disallow:" and open the whole
      site to crawlers.
    """
    # The development server can serve a Disallow-everything variant instead.
    # This is the second stage of removing dev from search results and is off
    # by default -- see robots-dev.txt for why the order matters.
    filename = ('robots-dev.txt'
                if getattr(settings, 'DEV_ROBOTS_DISALLOW_ALL', False)
                else 'robots.txt')

    project_static = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static')
    robots_path = os.path.join(project_static, filename)

    if not os.path.exists(robots_path):
        # Fall back to the collected static root for any deployment that serves
        # only from STATIC_ROOT.
        candidate = os.path.join(settings.STATIC_ROOT or '', filename)
        robots_path = candidate if os.path.exists(candidate) else None

    if not robots_path:
        logging.warning(
            "%s not found in %s or STATIC_ROOT", filename, project_static)
        raise Http404("robots.txt not found")

    with open(robots_path, 'r') as fh:
        return HttpResponse(fh.read(), content_type="text/plain")


@login_required(login_url='/accounts/login/')
def url_timing_test(request):
    """
    View for the URL timing test tool page.
    Admin only.
    """
    if not request.user.is_staff:
        messages.error(request, "You do not have permission to access the URL timing test tool. This page is restricted to administrators.")
        return redirect('index')
    
    return render(request, "pages/url_timing_test.html")



def get_reference_class(ref_genome):
    """
    Map reference genome to its compatibility class
    Returns: 'hg19' or 'hg38' or None
    """
    ref_equivalence = {
        'hg19': 'hg19',
        'GRCh37': 'hg19',
        'hg38': 'hg38',
        'GRCh38': 'hg38',
        'GRCh38_viral': 'hg38',
    }
    return ref_equivalence.get(ref_genome)


def validate_reference_compatibility(project_list):
    """
    Check that all selected projects have compatible reference genomes
    Returns: dict with 'valid' (bool) and 'error' (str) keys
    """
    if not project_list:
        return {'valid': True, 'error': ''}

    ref_classes = set()
    ref_genomes_by_class = {}

    # From the manifest summary, not the documents: this runs on every
    # selection POST, and read every selected project in full before.
    for project_name, (project, summary) in _coamp_projects_by_name(project_list).items():
        if project is None:
            continue

        ref_genome = summary['reference_genome']
        ref_class = get_reference_class(ref_genome)

        if not ref_class:
            return {
                'valid': False,
                'error': f'Project "{project["project_name"]}" has unsupported reference genome: {ref_genome}'
            }

        ref_classes.add(ref_class)
        if ref_class not in ref_genomes_by_class:
            ref_genomes_by_class[ref_class] = []
        ref_genomes_by_class[ref_class].append(ref_genome)

    # Check if multiple reference classes selected
    if len(ref_classes) > 1:
        hg19_refs = ', '.join(set(ref_genomes_by_class.get('hg19', [])))
        hg38_refs = ', '.join(set(ref_genomes_by_class.get('hg38', [])))
        return {
            'valid': False,
            'error': f'Incompatible reference genomes selected. Please select projects from only one reference class: either hg19/GRCh37 '
                     f'({hg19_refs}) OR GRCh38/GRCh38_viral ({hg38_refs}), but not both.'
        }

    return {'valid': True, 'error': ''}


# redirect to visualizer upon project selection
@login_required(login_url='/accounts/login/')
def coamplification_graph(request):
    if request.method == 'POST':
        # get list of selected projects
        selected_projects = request.POST.getlist('selected_projects')

        # Validate reference genome compatibility
        if selected_projects:
            ref_validation = validate_reference_compatibility(selected_projects)
            if not ref_validation['valid']:
                messages.error(request, ref_validation['error'])
                return redirect('coamplification_graph')

        # store in session
        request.session['selected_projects'] = selected_projects
        return redirect('visualizer')

    # Get projects the same way profile.html does
    username = request.user.username
    try:
        useremail = request.user.email
    except:
        useremail = ""
        return redirect('account_login')

    if not useremail:
        useremail = username

    # Get all projects user has access to.  Without their payload: the two
    # facts this page needs from ``runs`` are on the index manifest, and
    # reading them from the documents cost 71 MiB and 3.4 s per page view on
    # prod (43 projects, 2026-09-19) for a page that renders 0.5 MiB of them.
    #
    # LIVE, not merely not-deleted: NOT_DELETED_QUERY also matches documents
    # with delete=False, current=False -- old versions from before the version
    # chain existed, which the index does not cover and which listed as a
    # second row with the same name.  On prod 2026-09-19 all 43 rows a public
    # user sees are LIVE, so this changes nothing there; on dev 18 of a
    # superuser's 70 rows were those leftovers, each costing a runs read.
    all_projects = get_projects_close_cursor(status_query(LIVE, **{"$or": [
        {"project_members": username},
        {"project_members": useremail},
        {"private": {"$in": [False, "public", "hidden_public"]}}
    ]}), COAMP_LISTING_PROJECTION)
    summaries = _coamp_summaries_for(all_projects)

    # Filter out mm10, Unknown, and Multiple reference genome projects
    # AND add reference_class
    # AND exclude projects with no ecDNA samples
    filtered_projects = []
    for proj in all_projects:
        prepare_project_linkid(proj)
        summary = summaries[proj['_id']]
        ref_genome = summary['reference_genome']
        if ref_genome not in ['mm10', 'Unknown', 'Multiple']:
            # Check if the project has at least one ecDNA amplicon
            if not summary['ecdna_sample_count']:
                continue
            # Add reference genome and class to project object
            proj['reference_genome'] = ref_genome
            proj['reference_class'] = get_reference_class(ref_genome)
            # Add formatted visibility
            proj['visibility_display'] = format_visibility_for_display(proj.get('private', True))
            filtered_projects.append(proj)

    return render(request, 'pages/coamplification_graph.html', {'all_projects': filtered_projects})


# What the co-amplification pages read off a project document: the picker's
# columns, plus what get_one_project_sans_runs's lookup chain touches.  An
# inclusion list rather than "everything but the payload": measured on dev
# 2026-09-19, excluding runs and sample_data still returned 7.4 MB for a
# superuser's 46 rows in 340 ms, against 9.8 KB in 100 ms for these.
COAMP_LISTING_PROJECTION = {
    'project_name': 1, 'description': 1, 'private': 1, 'sample_count': 1,
    'project_members': 1, 'alias_name': 1,
    'delete': 1, 'current': 1, 'linkid': 1, 'redirect_to_project': 1,
}


def _coamp_summaries_for(projects):
    """One co-amplification summary per project, by ``_id``.

    From the manifest where it has one, and computed from the document's
    ``runs`` where it does not -- a project indexed before the summary existed,
    or one the index has not caught up with.  The fallback reads only ``runs``
    and only for those projects, so a fully indexed deployment never reads a
    payload here, and a partially indexed one reads exactly the shortfall.
    """
    from .feature_index import coamp_summaries, coamp_summary_for_project, coamp_summary_of_rows
    ids = [proj['_id'] for proj in projects]
    summaries = coamp_summaries(ids)
    missing = [pid for pid in ids if pid not in summaries]
    if missing:
        logging.info("[PERF] co-amplification summary read from runs for %d of %d projects",
                     len(missing), len(ids))
        for doc in collection_handle.find({'_id': {'$in': missing}}, project_samples.WITH_ROWS):
            summaries[doc['_id']] = coamp_summary_for_project(doc)
        for pid in missing:
            summaries.setdefault(pid, coamp_summary_of_rows({}))
    return summaries


def get_projects_metadata(project_list):
    """
    Get lightweight metadata about projects without loading full dataframes.
    Returns sample counts per project for display purposes.
    
    Returns:
        dict: {project_name: [total_samples, ecdna_samples]}
    """
    samples_per_project = {}
    for selected, (project, summary) in _coamp_projects_by_name(project_list).items():
        # Keyed by display name: the visualizer lists these.  The selection
        # itself holds ids (or, from older sessions and bookmarks, names).
        label = project['project_name'] if project is not None else selected
        samples_per_project[label] = [summary['sample_count'], summary['ecdna_sample_count']]
    return samples_per_project


def _coamp_summaries_by_name(project_list):
    """``{selected: summary}`` for each entry of a selection."""
    return {selected: summary for selected, (_, summary) in _coamp_projects_by_name(project_list).items()}


def _coamp_projects_by_name(project_list):
    """``{selected: (project or None, summary)}`` for each entry of a selection.

    ``get_one_project_sans_runs`` resolves an id or a name, and the selection
    has held both -- ids since the picker was changed to submit them, names
    from sessions and bookmarks before that.  Each is resolved without the
    payload and summarised through the manifest.  A selection that resolves
    to nothing gets ``(None, empty summary)``, which is what the callers
    reported for it before (``[0, 0]``, ``Unknown``).
    """
    # Not through validate_project: it respells the whole runs in memory, which
    # needs the payload and which a summary built from the manifest does not.
    # The concat path still runs it on a cache miss.
    from .feature_index import coamp_summary_of_rows
    resolved = {}
    for selected in project_list:
        try:
            project = get_one_project_sans_runs(selected, COAMP_LISTING_PROJECTION)
        except Exception as e:
            logging.warning(f"Could not get metadata for project {selected}: {e}")
            project = None
        resolved[selected] = project
    summaries = _coamp_summaries_for([p for p in resolved.values() if p is not None])
    empty = coamp_summary_of_rows({})
    return {selected: (project, summaries.get(project['_id'], empty) if project is not None else empty)
            for selected, project in resolved.items()}


def get_reference_genomes(project_list):
    """
    Get reference genomes from projects without loading full dataframes.
    
    Returns:
        list: Unique reference genome names
    """
    ref_genomes = set()
    for summary in _coamp_summaries_by_name(project_list).values():
        ref_genome = summary['reference_genome']
        if ref_genome and ref_genome not in ['Unknown', 'Multiple']:
            ref_genomes.add(ref_genome)
    return list(ref_genomes) if ref_genomes else ["Unknown"]


# concatenate projects specified by project_list into a single data frame
def concat_projects(project_list):
    # Pre-allocate lists for efficiency
    all_samples = []
    sample_count = 0
    samples_per_project = {}

    for project_name in project_list:
        project = validate_project(get_one_project(project_name), project_name)
        if is_tombstone(project):
            # Deleted since it was selected.  Its rows are gone, not empty: a
            # graph drawn without it would be cached as the graph of the
            # selection.  This used to fail on the missing field; now it says so.
            raise LookupError(f'project {project_name} was deleted')

        # Get reference genome for this project - do this once per project
        ref_genome = reference_genome_from_project(project_samples.rows(project))

        # Get the project ID once
        project_id = project['_id']

        # Process all samples for this project in one batch
        sample_frames = []
        samples_per_project[project_name] = [0, 0]

        for sample_data in project_samples.rows(project).values():
            # Convert to DataFrame once for each sample
            sample_df = pd.DataFrame(sample_data)

            # Add project_id and Reference_version columns efficiently
            sample_df['project_id'] = project_id

            # Only set Reference_version if it's missing
            if 'Reference_version' not in sample_df.columns:
                sample_df['Reference_version'] = ref_genome

            sample_frames.append(sample_df)
            sample_count += 1
            samples_per_project[project_name][0] += 1
            if 'Classification' in sample_df.columns:
                ecdna_count = int(sample_df['Classification'].astype(str).str.lower().eq('ecdna').sum())
                samples_per_project[project_name][1] += ecdna_count

        # Batch concatenate all samples for this project
        if sample_frames:
            project_df = pd.concat(sample_frames, ignore_index=True)
            all_samples.append(project_df)

        logging.debug(
            f"Processed project {project_name} with {len(sample_frames)} samples")

    # If no valid projects, return empty DataFrame
    if not all_samples:
        logging.debug("No samples found in selected projects")
        return pd.DataFrame(), {}

    # Final concatenation of all project DataFrames
    df = pd.concat(all_samples, ignore_index=True)

    logging.debug(
        f"Concatenated {sample_count} samples from {len(project_list)} projects into DataFrame with {len(df)} rows")

    return df, samples_per_project


def visualizer(request):
    selected_projects = request.session.get('selected_projects', [])

    # If no projects selected, redirect back
    if not selected_projects:
        messages.error(request, "No projects selected for visualization.")
        return redirect('coamplification_graph')

    # Import check_cached_graph here to avoid circular imports
    from .neo4j_utils import check_cached_graph, generate_cache_key
    
    # Store the cache_key in session for use by fetch_graph
    cache_key = generate_cache_key(selected_projects)
    request.session['active_cache_key'] = cache_key
    
    # Check if graph is already cached - if so, skip expensive concatenation
    is_cached = check_cached_graph(selected_projects)
    
    if is_cached:
        logging.info("Graph cache hit! Skipping concat_projects")
        # Get lightweight metadata without full concatenation
        projects_info = get_projects_metadata(selected_projects)
        ref_genomes = get_reference_genomes(selected_projects)
        total_samples = sum(info[0] for info in projects_info.values())
        
        # No need to call load_graph - graph already exists in Neo4j
        # Just set the session flag
        request.session['graph_available'] = True
        IMPORT_END = time.time()
        
        return render(request, 'pages/visualizer.html', {
            'test_size': total_samples,
            'diff': 0,
            'import_time': 0,
            'reference_genomes': ref_genomes,
            'projects_stats': projects_info,
            'cached': True
        })
    else:
        # Not built here.  The build runs on a background thread, once per
        # graph and at most a few site-wide (coamp_build.py); this request
        # renders a page that polls until it is done and then reloads into
        # the cache-hit branch above.
        from .coamp_build import request_build
        logging.info("Graph cache miss. Queueing a build for %s", cache_key)
        build = request_build(selected_projects, cache_key=cache_key)
        projects_info = get_projects_metadata(selected_projects)
        request.session['graph_available'] = False
        return render(request, 'pages/visualizer_building.html', {
            'build_state': build['state'],
            'project_count': len(selected_projects),
            'sample_count': sum(info[0] for info in projects_info.values()),
            'ecdna_sample_count': sum(info[1] for info in projects_info.values()),
        })


def coamp_build_status(request):
    """The waiting page's poll: the state of the build for the session's
    selection.  ``done`` tells the page to reload; ``failed`` carries the
    reason."""
    from .coamp_build import build_status
    cache_key = request.session.get('active_cache_key')
    if not cache_key:
        return JsonResponse({'error': 'No graph selected.'}, status=400)
    status = build_status(cache_key)
    if status is None:
        return JsonResponse({'error': 'No build recorded for this selection.'}, status=404)
    return JsonResponse(status)


@login_required
def clear_cache(request):
    """
    Clear the Neo4j graph cache and/or Django chart caches for selected projects or all projects.
    Every clear is a POST: selected_projects for some, clear_graphs / clear_charts for all.
    A GET only shows the page.
    Restricted to administrators only.
    """
    from .neo4j_utils import clear_graph_cache
    
    # Check if user is staff/admin
    if not request.user.is_staff:
        messages.error(request, "You do not have permission to clear the cache. This action is restricted to administrators.")
        return redirect('index')
    
    if request.method == 'POST':
        selected_projects = request.POST.getlist('selected_projects')
        clear_charts = request.POST.get('clear_charts', 'false').lower() == 'true'
        clear_graphs = request.POST.get('clear_graphs', 'false').lower() == 'true'

        if selected_projects:
            # Clear graph cache
            graph_count = clear_graph_cache(project_ids=selected_projects)
            
            # Clear chart caches if requested
            chart_count = 0
            if clear_charts:
                for project_id in selected_projects:
                    invalidate_project_charts(project_id)
                    chart_count += 2  # stackedbar + piechart per project
            
            msg = f"Cleared graph cache for {len(selected_projects)} selected project(s)."
            if clear_charts:
                msg += f" Also cleared {chart_count} chart cache(s)."
            messages.success(request, msg)
            logging.info(f"User {request.user.username} cleared cache for projects: {selected_projects}, charts: {clear_charts}")
        elif clear_graphs or clear_charts:
            msgs = []

            if clear_graphs:
                # Clear Neo4j graph cache only
                try:
                    graph_count = clear_graph_cache()
                    msgs.append(f"Cleared all Neo4j graph caches ({graph_count} entries removed).")
                    logging.info(f"User {request.user.username} cleared all Neo4j graph caches ({graph_count} entries)")
                except Exception as e:
                    logging.warning(f"Error clearing graph caches: {e}")
                    msgs.append(f"Error clearing Neo4j graph caches: {e}")

            if clear_charts:
                # Clear Django chart caches only
                chart_count = 0
                try:
                    projects = list(collection_handle.find({}, {'_id': 1}))
                    for project in projects:
                        invalidate_project_charts(project['_id'])
                        chart_count += 2  # stackedbar + piechart per project
                    msgs.append(f"Cleared {chart_count} Django chart cache(s).")
                    logging.info(f"User {request.user.username} cleared {chart_count} Django chart caches")
                except Exception as e:
                    logging.warning(f"Error clearing chart caches: {e}")
                    msgs.append(f"Error clearing chart caches: {e}")

            messages.success(request, " ".join(msgs))
        else:
            messages.warning(request, "No projects selected to clear cache.")

        return redirect('clear_cache')

    if request.GET.get('clear_graphs') or request.GET.get('clear_charts'):
        # Until #808 these query strings cleared every cache on a GET, so a
        # followed or prefetched link did it. Clearing is now a POST, which
        # shutdown mode can refuse; an old link only gets this message.
        messages.info(request, 'Nothing was cleared. Use the buttons on this page.')
        return redirect('clear_cache')

    # Show confirmation page
    from .neo4j_utils import list_cached_graphs
    neo4j_error = None
    cached_graphs = []
    try:
        cached_graphs = list_cached_graphs()
    except Exception as e:
        logging.warning(f"Could not connect to Neo4j when loading clear_cache page: {e}")
        neo4j_error = f"Could not connect to Neo4j: {e}"
    
    # Count actual chart caches
    actual_chart_count = count_chart_caches()
    
    # If count is -1, it means we couldn't determine exact count, estimate instead
    if actual_chart_count == -1:
        try:
            projects = list(collection_handle.find({}, {'_id': 1}))
            total_chart_caches = len(projects) * 2  # stackedbar + piechart per project
            is_estimate = True
        except Exception as e:
            logging.warning(f"Error counting projects: {e}")
            total_chart_caches = 0
            is_estimate = True
    else:
        total_chart_caches = actual_chart_count
        is_estimate = False
    
    return render(request, 'pages/clear_cache_confirm.html', {
        'cached_graphs': cached_graphs,
        'total_caches': len(cached_graphs),
        'total_graph_bytes': sum(g.get('size_bytes') or 0 for g in cached_graphs),
        'total_graph_nodes': sum(g.get('node_count') or 0 for g in cached_graphs),
        'total_graph_edges': sum(g.get('edge_count') or 0 for g in cached_graphs),
        'orphaned_caches': sum(1 for g in cached_graphs if g.get('orphaned')),
        'total_chart_caches': total_chart_caches,
        'chart_count_is_estimate': is_estimate,
        'neo4j_error': neo4j_error,
    })


def _graph_threshold(value, default):
    """One edge-filter threshold from the query string, as a number.

    The thresholds are bound into the Cypher rather than formatted into it, so
    a non-numeric value is a bad request rather than something the database
    should be asked about. Absent means "no threshold" -- the visualizer always
    sends both, but a hand-built URL need not.
    """
    if value is None or value == "":
        return default
    return float(value)


def fetch_graph(request, gene_name):
    try:
        min_weight = _graph_threshold(request.GET.get('min_weight'), 0)
        min_samples = _graph_threshold(request.GET.get('min_samples'), 0)
    except (TypeError, ValueError):
        return JsonResponse(
            {'error': 'min_weight and min_samples must be numbers.'},
            status=400)
    oncogenes = request.GET.get('oncogenes', 'false').lower() == 'true'
    all_edges = request.GET.get('all_edges', 'false').lower() == 'true'
    
    # Get the active cache_key from session for multi-graph support
    cache_key = request.session.get('active_cache_key')
    if not cache_key:
        logging.warning("No active_cache_key in session for fetch_graph")

    try:
        nodes, edges = fetch_subgraph(gene_name, min_weight, min_samples, oncogenes, all_edges, cache_key)
        # print(f"\nNumber of nodes: {len(nodes)}\nNumber of edges: {len(edges)}\n")
        return JsonResponse({
            'nodes': nodes,
            'edges': edges
        })

    except NEO4J_UNAVAILABLE as e:
        # neo4j is gone or overloaded rather than the request being wrong. It
        # comes back on its own, so tell the user to retry instead of showing
        # them a driver exception. 503 so this is distinguishable in the logs.
        logging.warning("neo4j unavailable serving subgraph for %s: %s",
                        gene_name, e)
        return JsonResponse({'error': NEO4J_BUSY_MESSAGE}, status=503)

    except Exception:
        # Caught here means it never reaches Django's handler, so without this
        # line the detail goes to the requester and nowhere else -- not to
        # stdout.log, not to the error log.
        logging.exception("subgraph query failed for %s", gene_name)
        return JsonResponse({'error': 'Could not build the subgraph for this '
                                      'gene.'}, status=500)


def coamp_overview(request):
    """
    Genes ranked by how many samples carry them on ecDNA, for the landing view.

    Independent of the edge filters: amplification counts are a property of a
    gene, not of an edge, so this is fetched once and re-ranked in the browser.
    """
    cache_key = request.session.get('active_cache_key')
    if not cache_key:
        logging.warning("No active_cache_key in session for coamp_overview")

    try:
        return JsonResponse(fetch_overview(cache_key))
    except NEO4J_UNAVAILABLE as e:
        logging.warning("neo4j unavailable serving overview: %s", e)
        return JsonResponse({'error': NEO4J_BUSY_MESSAGE}, status=503)
    except Exception:
        logging.exception("co-amplification overview failed")
        return JsonResponse({'error': 'Could not build the gene overview.'},
                            status=500)


def download_coamp_edges(request):
    """
    Download the complete co-amplification graph edges as a CSV file.
    Uses the already-constructed graph to avoid regenerating it.
    """
    from .coamp_graph import Graph

    # Check if graph was already constructed
    graph_available = request.session.get('graph_available', False)
    selected_projects = request.session.get('selected_projects', [])
    
    if not selected_projects:
        messages.error(request, "No projects selected. Please create a graph first.")
        return redirect('coamplification_graph')
    
    if not graph_available:
        messages.error(request, "Please generate the graph visualization first before downloading.")
        return redirect('visualizer')
    
    try:
        from .coamp_edges import open_edges
        from .neo4j_utils import generate_cache_key
        include_sample_ids = request.GET.get('include_samples', 'false').lower() == 'true'
        cache_key = generate_cache_key(selected_projects)

        file_handle = open_edges(cache_key, include_sample_ids)
        if file_handle is None:
            # The graph predates the saved CSV (or the files were lost).  Build
            # it once more, the old way, and save what this should have found.
            logging.info(f"[PERF] co-amplification edges not saved for {cache_key}; "
                         f"reconstructing graph from {len(selected_projects)} projects for CSV download")
            projects_df, _ = concat_projects(selected_projects)
            if projects_df.empty:
                messages.error(request, "No valid data found in selected projects.")
                return redirect('coamplification_graph')
            graph = Graph(projects_df)
            if _save_coamp_edges(cache_key, graph) is None:
                messages.error(request, "No edges found in the graph.")
                return redirect('visualizer')
            file_handle = open_edges(cache_key, include_sample_ids)

        def file_iterator(file_obj, chunk_size=64 * 1024):
            try:
                while True:
                    chunk = file_obj.read(chunk_size)
                    if not chunk:
                        break
                    yield chunk
            finally:
                file_obj.close()

        response = StreamingHttpResponse(file_iterator(file_handle), content_type='text/csv')
        timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f'coamplification_edges_{timestamp}.csv'
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        logging.info(f"Starting CSV download: {filename}")
        return response

    except Exception as e:
        logging.exception(f"Error generating co-amplification edges CSV: {e}")
        messages.error(request, f"Error generating CSV file: {str(e)}")
        return redirect('visualizer')


def _save_coamp_edges(cache_key, graph):
    """Save the edge CSV for a freshly built graph.  Never fails the build:
    a graph without its CSV is served by the download's rebuild fallback,
    where a build that failed because of the CSV would serve nothing."""
    from .coamp_edges import save_edges
    try:
        return save_edges(cache_key, graph)
    except Exception:
        logging.exception("could not save co-amplification edges for %s", cache_key)
        return None


def _search_field(value):
    # Every search field ends up in a MongoDB $regex, and the server rejects a
    # pattern containing a NUL byte -- an unhandled 500 per request. No real
    # query has one (scanners send them), so drop it and search the rest.
    return value.replace("\x00", "").strip()


def _harmonized_search_request(post):
    """The standardized filters of a search form: ``(parsed, note)``.

    Under the API's parameter names, parsed by the same code. Text typed in the
    cancer-type picker and not picked from its list is posted as
    ``cancer_type_text``: it is searched when it names one type exactly, and
    otherwise the search is not run and the note lists what it could mean.

    The note carries what the results page reports: the filters in words, a
    refused value, and the typed text's reading. ``blocking`` is set when no
    search should run.
    """
    note = {'filters': [], 'typed': None, 'candidates': [], 'error': None, 'blocking': False}
    values = {name: post.getlist(name) for name in harmonized_query.PARAMS}
    typed = _search_field(post.get('cancer_type_text', ''))[:128]
    if typed:
        entry, candidates = harmonized_query.resolve_typed(typed)
        note['typed'] = {'text': typed, 'entry': entry}
        if entry:
            values[entry['param']] = values[entry['param']] + [entry['value']]
        else:
            note['candidates'] = candidates
            note['blocking'] = True
    note['params'] = [(name, values[name]) for name in harmonized_query.PARAMS if values.get(name)]
    builds = [_search_field(b)[:32] for b in post.getlist(harmonized_query.REFERENCE_BUILD)[:8]]
    try:
        parsed = harmonized_query.parse(lambda name: values.get(name, []))
        # The API's parser, so the page and the API fold GRCh38 the same way.
        # Several builds are an OR: hg19 and hg38 without mm10.
        builds = parse_reference_builds(builds)
        if builds:
            parsed[harmonized_query.REFERENCE_BUILD] = builds
            note['params'].append((harmonized_query.REFERENCE_BUILD, builds))
    except (harmonized_query.HarmonizedFilterError, FeatureQueryError) as error:
        note['error'] = error.message
        note['blocking'] = True
        return {}, note
    note['filters'] = harmonized_query.describe(parsed)
    return parsed, note


# What a search request may carry. A GET holding any of these is a search link
# and runs the search; a GET holding none is the Advanced search page, empty.
SEARCH_PARAMS = frozenset({
    'gene', 'genequery', 'gene_match', 'gene_scope', 'project_name', 'project_id', 'scope',
    'classquery', 'metadata_sample_name', 'metadata_sample_type', 'metadata_cancer_tissue',
    'cancer_type_text', harmonized_query.REFERENCE_BUILD, *harmonized_query.PARAMS,
})


def _search_data(request):
    """The search a request asks for: the form's POST, or a link's query string; None for neither."""
    if request.method == "POST":
        return request.POST
    if any(key in request.GET for key in SEARCH_PARAMS):
        return request.GET
    return None


def _project_choices(user):
    """The projects the search page's project box offers *user*: every one they may search.

    ``[{'id', 'name', 'n', 'restricted'}]``, the most samples first. The same
    projects as the home page's project search, by the same function.
    """
    return sorted(({'id': str(p['_id']), 'name': p.get('project_name') or '', 'n': p.get('sample_count_display') or 0,
                    'restricted': normalize_visibility_field(p.get('private')) != 'public'}
                   for p in find_projects_by_name(None, user)),
                  key=lambda p: (-p['n'], p['name'].lower()))


def _results_table(sample_data, unknown_features=False):
    """The feature rows of a search, as the page's script draws them.

    The rows go to the page as JSON and DataTables draws only the page shown.
    Rendered as HTML, the 39,067 public feature rows an empty search lists on
    prod (measured 2026-12-10) made a page of about 27 MB that the browser
    stopped responding on; dev's 15,615 were 10.9 MB. Each project's name and
    link are sent once; a row names its project by position. A row is
    [project, sample, feature id, genes, classification, sample type, cancer
    type, tissue, raw, reference build, oncogenes]: bit 1, 2 or 4 of raw marks
    the sample type, cancer type or tissue as the project recorded it, with no
    standardized value. The build is folded as the index folds it (GRCh38 is
    hg38); the oncogenes are the ones among the genes, for the table to bold.

    With *unknown_features* (a gene search), a row whose amplicon has a
    neighboring unknown amplification mode region (#805) also carries its
    genes and whether the search matched only there: two elements more,
    for the region's row the table opens under it.  Only then: on an empty
    search they would add a fifth to the genes the page sends (dev's public
    rows, 2026-12-23: 347 KB against 1.69 MB).
    """
    def text(v):
        return '' if v is None else str(v)

    projects, where, rows = [], {}, []
    for s in sample_data:
        pid = s.get('project_linkid')
        if pid not in where:
            where[pid] = len(projects)
            projects.append([text(pid), text(s.get('project_name')), text(s.get('project_url'))])
        genes = s.get('All_genes') or []
        raw, shown = 0, []
        for bit, std, recorded in ((1, 'Sample_type_std', 'Sample_type'),
                                   (2, 'Cancer_type_std', 'Cancer_type'),
                                   (4, 'Tissue_std', 'Tissue_of_origin')):
            if s.get(std):
                shown.append(text(s.get(std)))
            else:
                raw |= bit
                shown.append(text(s.get(recorded)))
        oncogenes = s.get('Oncogenes') or []
        rows.append([where[pid], text(s.get('Sample_name')), text(s.get('Feature_ID')),
                     genes if isinstance(genes, str) else ', '.join(text(g) for g in genes),
                     text(s.get('Classification'))] + shown + [
                     raw,
                     normalize_reference(s.get('Reference_version') or s.get('Reference version')),
                     oncogenes if isinstance(oncogenes, str) else ', '.join(text(g) for g in oncogenes)])
        unknown = s.get('unknown_amp_mode_genes') if unknown_features else None
        if unknown:
            rows[-1] += [', '.join(text(g) for g in unknown),
                         1 if s.get('matched_in') == 'unknown-amp-mode' else 0]
    return {'projects': projects, 'rows': rows}


def _project_chips(project_ids, project_name, choices):
    """The chips the project box opens with: each project searched, and the name text if any."""
    names = {choice['id']: choice['name'] for choice in choices}
    found = [{'id': str(i), 'name': names.get(str(i), str(i))} for i in project_ids]
    return found, project_name or ''


def _api_call(request, *, gene_request, gene_notes, harmonized_note, no_filter, amp_classes,
              include_no_amp, project_ids, project_name, sample_name, sample_type,
              cancer_tissue, sample_data, include_unknown_amp_mode=False):
    """The search just run as an ``/api/v1/features/`` call, for the page's API panel.

    None when the page ran no search (a gene term or filter value it refused):
    there is no call to show for a question that was not asked.
    """
    if (harmonized_note.get('blocking')
            or any(note['outcome'] in BLOCKING_OUTCOMES or note['outcome'] == 'too_broad'
                   for note in gene_notes)):
        return None
    name_ids = ([p['_id'] for p in find_projects_by_name(project_name, request.user)]
                if project_name else None)
    legacy = [label for label, value in (('sample type', sample_type),
                                         ('cancer type / tissue', cancer_tissue)) if value]
    call = search_api_call.build(
        gene_request=gene_request,
        classifications=search_api_call.classification_params(no_filter, amp_classes, include_no_amp),
        project_ids=project_ids, project_name=project_name, name_matched_ids=name_ids,
        sample_name=sample_name, legacy_fields=legacy,
        harmonized_params=harmonized_note.get('params') or [],
        result_sample_names={s.get('Sample_name') for s in sample_data},
        include_unknown_amp_mode=include_unknown_amp_mode)
    if call['params'] is not None:
        call.update(search_api_call.urls(request, call['params']))
    return call


def _unknown_feature_note(results, gene_request):
    """What the page says about neighboring unknown amplification mode regions
    (#805): with them included, how the samples split; without, how many more
    including them would add.  None when there is nothing to say."""
    found = results.get('unknown_amp_mode') if results else None
    terms = list(gene_request.get('terms') or [])
    if not found or not terms:
        return None
    more = found.get('unknown_feature_only_samples')
    if not found.get('included') and not more:
        return None
    return {
        'included': found.get('included'),
        'feature_samples': found.get('feature_samples'),
        'unknown_feature_only_samples': more,
        'genes': terms[0] if len(terms) == 1 else (
            'all of these genes' if gene_request.get('match') == 'all' else 'these genes'),
    }


def search_results(request):
    """The Advanced search page: the search form, and under it the results of a search.

    A search arrives as the form's POST (the home page's box) or as a link's
    query string (the Advanced search form, which submits by GET so that the
    address bar holds a link to the search). Without either, the page shows
    the form alone.
    """
    data = _search_data(request)
    if data is None:
        choices = _project_choices(request.user)
        return render(request, "pages/gene_search.html", {
            "llms_url": search_api_call.absolute(request, reverse('llms.txt')),
            "landing": True,
            "user_query": {},
            "project_choices": choices,
            "project_chips": [],
            "project_contains": "",
        })

    # Genes arrive as text from the home box and as one ``gene`` per chip
    # from the Advanced search; gene_search_request reads both into one request.
    gene_request = gene_search_request(
        genes=[_search_field(g) for g in data.getlist("gene")],
        genequery=_search_field(data.get("genequery", "")),
        match=data.get("gene_match"), scope=data.get("gene_scope"))
    gene_search = gene_request["query"]
    project_name = _search_field(data.get("project_name", ""))

    # The home page's Cohort scope asks which projects match, so it gets
    # projects back (caper/cohorts.py: name, description, acronym). It used
    # to get every feature row of every matching project, which both buried
    # the answer and was the most expensive way to compute it. Only that form
    # sends scope; the advanced form never does, so it still searches samples
    # by project.
    if _search_field(data.get("scope", "")) == "project_name":
        return render(request, "pages/project_search_results.html", {
            "project_query": project_name,
            "projects": cohorts.results(project_name, request.user),
        })

    classifications_list = [_search_field(c) for c in data.getlist("classquery")]  # Get multiple selections
    # Separate the "no-amp" pseudo-classification from the real amplicon classes
    include_no_amp = "no-amp" in classifications_list
    amp_classifications_list = [c for c in classifications_list if c.lower() != "no-amp"]

    # Preserve the original user selections before any internal processing so the
    # template can faithfully repopulate the checkboxes on the result page.
    original_amp_classifications = "|".join(amp_classifications_list)
    original_include_no_amp = include_no_amp

    ALL_AMP_TYPES = {'ecdna', 'fan', 'linear amplification', 'bfb', 'complex non-cyclic'}
    checked_amp_set = {c.lower() for c in amp_classifications_list}
    none_checked = len(classifications_list) == 0
    all_types_checked = include_no_amp and checked_amp_set >= ALL_AMP_TYPES

    # "No filter" mode: no boxes checked, or every classification plus No-Amp.
    # Both cases return every sample (all feature types + zero-feature samples).
    no_filter = none_checked or all_types_checked

    if no_filter:
        include_no_amp = True   # always include zero-feature in no-filter mode
        classifications = ""
    elif checked_amp_set >= ALL_AMP_TYPES:
        # All amp types checked but no-amp is NOT checked:
        # no amp-type filter, but zero-feature samples are excluded.
        classifications = ""
    else:
        # Partial amp selection (or only no-amp): join selected amp types.
        # Empty string when only no-amp is checked; search.py handles that case.
        classifications = "|".join(amp_classifications_list)
    sample_name = _search_field(data.get("metadata_sample_name", ""))
    sample_type = _search_field(data.get("metadata_sample_type", ""))
    cancer_tissue = _search_field(data.get("metadata_cancer_tissue", ""))
    harmonized, harmonized_note = _harmonized_search_request(data)
    # Also match genes in neighboring unknown amplification mode regions (#805);
    # off unless asked for, so a gene search means on the amplification.
    include_unknown_features = bool(gene_search) and _search_field(
        data.get("include_unknown_amp_mode", "")).lower() in ("1", "on", "true")
    # Projects chosen by id, several at once, each searched as its current
    # version. An id naming no project stops the search and is said, as a
    # refused filter value is.
    try:
        project_ids = current_project_ids(data.getlist("project_id"))
    except ProjectIdError as error:
        project_ids = []
        harmonized_note['error'] = error.message
        harmonized_note['blocking'] = True

    # Build user_query dict so the template can re-populate the search form.
    # Use the ORIGINAL user selections (not the internally-processed values) so
    # the checkboxes are restored exactly as submitted.
    user_query = {
        "genequery": gene_search,
        "gene_terms": gene_request["terms"],
        "gene_chips": [{"term": term, "title": gene_chip_title(term)}
                       for term in gene_request["terms"]],
        "gene_match": gene_request["match"],
        "gene_scope": gene_request["scope"],
        "project_name": project_name,
        "project_ids": [str(project_id) for project_id in project_ids],
        "classquery": original_amp_classifications,
        "include_no_amp": original_include_no_amp,
        "metadata_sample_name": sample_name,
        "metadata_sample_type": sample_type,
        "metadata_cancer_tissue": cancer_tissue,
        "harmonized": harmonized or {},
        "include_unknown_amp_mode": include_unknown_features,
        "search_submitted": True,
    }

    # What each gene term means (gene_ids.resolve_gene_term). A term that
    # names several genes, or nothing AmpliconSuite annotates, is not
    # searched: the page says which genes it could mean, and the visitor
    # picks one (Jens, 2026-10-29). The others are searched by Gene ID.
    gene_notes = gene_resolution_notes(
        gene_search, resolve=lambda term: gene_term_clause(term)[1])
    if (any(note['outcome'] in BLOCKING_OUTCOMES for note in gene_notes)
            or harmonized_note['blocking']):
        results = {'public_projects': [], 'private_projects': [],
                   'public_sample_data': [], 'private_sample_data': []}
    else:
        results = None

    # Delegate to the shared search helper
    try:
        results = results or perform_search(
            gene_same_sample=gene_request["same_sample"],
            genequery=gene_search.upper() if gene_search else None,
            project_name=project_name.upper() if project_name else None,
            project_ids=project_ids,
            classquery=classifications.upper() if classifications else None,
            metadata_sample_name=sample_name.upper() if sample_name else None,
            metadata_sample_type=sample_type.upper() if sample_type else None,
            metadata_cancer_type=cancer_tissue.upper() if cancer_tissue else None,
            include_no_amp=include_no_amp,
            no_filter=no_filter,
            user=request.user,
            harmonized=harmonized,
            include_unknown_amp_mode=include_unknown_features,
        )
    except (HarmonizedSearchUnavailable, UnknownFeatureSearchUnavailable) as error:
        harmonized_note['error'] = error.message
        harmonized_note['blocking'] = True
        results = {'public_projects': [], 'private_projects': [],
                   'public_sample_data': [], 'private_sample_data': []}
    except FeatureQueryError as error:
        # The same-sample pass refuses a gene combination that matches more
        # samples than it will intersect (api_features.MAX_AND_SAMPLE_KEYS).
        gene_notes.append({'outcome': 'too_broad', 'message': error.message})
        results = {'public_projects': [], 'private_projects': [],
                   'public_sample_data': [], 'private_sample_data': []}

    public_projects = results["public_projects"]
    private_projects = results["private_projects"]
    public_sample_data = results["public_sample_data"]
    private_sample_data = results["private_sample_data"]

    # Calculate project filter data with counts
    def get_project_filters(sample_data):
        """Generate a list of projects with sample counts for filtering"""
        project_counts = {}
        for sample in sample_data:
            project_id = sample['project_linkid']
            pname = sample['project_name']
            sname = sample.get('Sample_name')

            if project_id not in project_counts:
                project_counts[project_id] = {
                    'id': project_id,
                    'name': pname,
                    'count': 0,
                    'unique_samples': set()
                }

            if sname:
                project_counts[project_id]['unique_samples'].add(sname)

        for project_id in project_counts:
            project_counts[project_id]['count'] = len(project_counts[project_id]['unique_samples'])
            del project_counts[project_id]['unique_samples']

        return sorted(project_counts.values(), key=lambda x: x['name'])

    public_project_filters = get_project_filters(public_sample_data)
    private_project_filters = get_project_filters(private_sample_data)

    public_projects_count = len(public_projects)
    private_projects_count = len(private_projects)
    public_samples_count = len({s.get('Sample_name') for s in public_sample_data})
    private_samples_count = len({s.get('Sample_name') for s in private_sample_data})

    query_info = {
        "Gene Name": describe_gene_request(gene_request),
        "Project Name": project_name,
        "Classification": classifications,
        "Sample Name": sample_name,
        "Sample Type": sample_type,
        "Cancer Type or Tissue": cancer_tissue,
    }

    api_call = _api_call(request, gene_request=gene_request, gene_notes=gene_notes,
                         harmonized_note=harmonized_note, no_filter=no_filter,
                         amp_classes=amp_classifications_list, include_no_amp=include_no_amp,
                         project_ids=project_ids, project_name=project_name,
                         sample_name=sample_name, sample_type=sample_type,
                         cancer_tissue=cancer_tissue,
                         sample_data=public_sample_data + private_sample_data,
                         include_unknown_amp_mode=include_unknown_features)

    choices = _project_choices(request.user)
    project_chips, project_contains = _project_chips(project_ids, project_name, choices)
    return render(request, "pages/gene_search.html", {
        "api_call": api_call,
        "llms_url": search_api_call.absolute(request, reverse('llms.txt')),
        "public_table": _results_table(public_sample_data, unknown_features=bool(gene_search)),
        # The plots' colours, so a classification reads the same in the table.
        "class_colours": fa_cmap,
        "private_table": _results_table(private_sample_data, unknown_features=bool(gene_search)),
        "project_choices": choices,
        "project_chips": project_chips,
        "project_contains": project_contains,
        "query_info": {k: v for k, v in query_info.items() if v},
        "user_query": user_query,
        "public_projects": public_projects,
        "private_projects": private_projects,
        "public_sample_data": public_sample_data,
        "private_sample_data": private_sample_data,
        "public_project_filters": public_project_filters,
        "private_project_filters": private_project_filters,
        "public_projects_count": public_projects_count,
        "private_projects_count": private_projects_count,
        "public_samples_count": public_samples_count,
        "private_samples_count": private_samples_count,
        "gene_notes": gene_notes,
        "harmonized_note": harmonized_note,
        "gene_highlight": highlight_names(gene_search) if gene_search else [],
        "unknown_amp_mode": _unknown_feature_note(results, gene_request),
    })



def ec3d_visualization(request, sample_name):
    """
    Serve ec3D visualization HTML files for specific samples.
    """
    # Construct the file path
    ec3d_filename = f"{sample_name}_5k_ec3d.html"
    ec3d_path = os.path.join(settings.STATIC_ROOT or 'static', 'ec3d', ec3d_filename)

    # Check if file exists
    if not os.path.exists(ec3d_path):
        raise Http404(f"ec3D visualization not found for sample {sample_name}")

    # Read and serve the HTML file
    try:
        with open(ec3d_path, 'r', encoding='utf-8') as f:
            html_content = f.read()
        return HttpResponse(html_content, content_type='text/html')
    except Exception as e:
        logging.error(f"Error serving ec3D file for {sample_name}: {e}")
        raise Http404("Error loading ec3D visualization")


def check_ec3d_available(project_name, sample_name):
    """
    Check if ec3D visualization is available for a given project and sample.
    Returns True if the project name starts with 'ec3D' and the HTML file exists.
    """
    # Check if project name starts with 'ec3D'
    if not project_name.lower().startswith('ec3d'):
        logging.debug(f"{project_name} is not an ec3D project")
        return False

    # Check if ec3D HTML file exists
    ec3d_filename = f"{sample_name}_5k_ec3d.html"
    ec3d_path = os.path.join(settings.STATIC_ROOT or 'static', 'ec3d', ec3d_filename)
    logging.debug(f"ec3d_path is {ec3d_path}")

    return os.path.exists(ec3d_path)


def gene_suggest(request):
    """Autocomplete for the gene search boxes: ``GET ?q=`` -> up to 10 genes, and how many more matched.

    Answered from the gene map held in memory (gene_ids.gene_suggestions), so it
    costs no database query. Suggestions begin at 3 characters; below that only
    an exact name is offered (AR, ALK). Public: gene names are not private.
    """
    query = request.GET.get('q', '')[:64]
    return JsonResponse({'query': query, **gene_suggestions(query)})


def cancer_type_suggest(request):
    """The search form's cancer-type picker: ``GET ?q=`` -> every matching OncoTree node and grouping.

    From the vocabulary held in memory (harmonize.query.suggest_cancer_types),
    each with its public samples from a count kept for an hour
    (harmonize.query.picker_counts): nothing private, like gene_suggest.
    """
    query = request.GET.get('q', '')[:64]
    return JsonResponse({'query': query,
                         'suggestions': harmonized_query.suggest_cancer_types(query)})


def cancer_type_tree(request):
    """The Advanced page's browse list: ``GET`` -> every type with public samples, by tissue.

    Fetched when a visitor first opens a tissue, so the page does not carry it.
    From the vocabulary in memory and the hour-long public count
    (harmonize.query.cancer_type_tree): nothing private, like cancer_type_suggest.
    """
    return JsonResponse(harmonized_query.cancer_type_tree())


def gene_resolve(request):
    """The project page's filter box: ``GET ?q=&universe=`` -> what the name means.

    Asked only for a name the project's own rows do not hold. ``names`` is what
    AC calls the gene in that build (``universe`` from gene_ids.filter_universe),
    so the page can match its rows on them. In memory like gene_suggest, and
    public for the same reason.
    """
    term = request.GET.get('q', '')[:64]
    universe = request.GET.get('universe', 'any')
    return JsonResponse(filter_resolution(term, universe))


@login_required
def username_autocomplete(request):
    """
    Returns a JSON list of usernames matching the query term.
    Only returns usernames (never email addresses) to avoid privacy leaks.
    Requires the user to be logged in.
    """
    q = request.GET.get('q', '').strip()
    if len(q) < 2:
        return JsonResponse([], safe=False)

    # Query by username only, exclude the requesting user, limit to 10
    users = (
        User.objects
        .filter(username__icontains=q)
        .exclude(username=request.user.username)
        .values_list('username', flat=True)
        .order_by('username')[:10]
    )
    return JsonResponse(list(users), safe=False)
