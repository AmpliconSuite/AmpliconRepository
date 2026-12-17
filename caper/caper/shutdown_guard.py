"""
Refuse requests that change project data while shutdown mode is on.

Shutdown mode (`system_settings/{_id: system_flags}.shutdown_pending`, toggled
from /admin-prepare-shutdown/ or caper/caper/shutdown_mode.py) is how a deploy stops new
background work before the restart that would kill it, and how project data is
held still for a maintenance window.  Until this middleware it reached only the
templates: the banner greys out the create and edit links, and nothing refused
the request itself.  Measured on dev 2026-11-02 with the flag on: a form POST
to /create-project/ and three run_uploader.py calls to
/add_samples_to_project_api/ were all accepted and aggregated.

What is refused, all as POSTs:

- uploads: /create-project/, /create-empty-project/, a project's edit form, and
  the API routes the AmpliconSuite pipeline and the admins' replace tool call;
- deletes: a whole project, one version of it, and the admins' delete page
  (permanent delete, bulk delete and un-delete);
- the data-QC tools that write project documents: applying schema repairs,
  rewriting sample counts or dates, and making a version current;
- deleting an account, from the account's own settings, the admins' page or
  Django's /admin/.  account_signals.py deletes or hands over the account's
  projects when that happens.

What is not refused: reading pages and downloading, which still write view and
download counters and the cached fields a project page stores on first view;
signing in; the preview of schema repairs and of a user deletion; the
shutdown toggle itself; and the smaller per-project settings that do not touch
samples, status or versions -- the featured flag, a version's publication tag,
the project key, subscriptions, and the member-list rewrite when someone
changes their email address.  Management commands and maintenance scripts are
outside the web server and are coordinated by the operator lock instead.

Only POSTs are refused; the pages themselves still load, and every route listed
writes only on POST.  The flag is read only for a POST to one of these routes,
so no other request pays for the lookup.

A browser is sent back with the banner's own message.  An API client, or the
project page's script that deletes a version, gets a 503 with Retry-After and
the message as JSON; run_uploader.py reports the response body, and the
project page shows the message.

One refusal is not here: batch_sample_download in views.py refuses its emailed
link path, which runs in the background, but still streams a batch small enough
to answer in the request.  Which path a batch takes is decided inside the view,
after access filtering, so this middleware cannot tell the two apart.
"""

import json
import re

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme

from .context_processor import get_shutdown_pending

SHUTDOWN_MESSAGE = ('That feature is not available currently, server shutdown is pending. '
                    'Please try again later.')

# Seconds.  A deploy's shutdown window is normally a few minutes.
RETRY_AFTER = '600'

_API_UPLOAD_RE = re.compile(r'^/(?:upload_api(?:/replace/[^/]+)?|add_samples_to_project_api)/?$')
_PAGE_UPLOAD_RE = re.compile(r'^/(?:create-project|create-empty-project|project/[^/]+/edit)/?$')

# Answered in JSON: the project page deletes a version by XHR and shows the error.
_VERSION_DELETE_RE = re.compile(r'^/project/[^/]+/delete_version/[^/]+/?$')

# Page routes: (path, the POST 'action' values that write or None for every POST,
# where to send the browser back to when there is no usable Referer).
_PAGE_WRITES = [
    (re.compile(r'^/project/[^/]+/delete/?$'), None, '/accounts/profile/'),
    (re.compile(r'^/admin-delete-project/?$'), None, '/admin-delete-project/'),
    (re.compile(r'^/data-qc/(?:update_sample_counts|change-database-dates'
                r'|make-project-current/[^/]+)/?$'), None, '/data-qc/'),
    (re.compile(r'^/data-qc/fix-schema/?$'), {'apply'}, '/data-qc/'),
    (re.compile(r'^/accounts/delete/?$'), None, '/accounts/delete/'),
    (re.compile(r'^/admin-delete-user/?$'), {'delete_user'}, '/admin-delete-user/'),
    # Django's own admin: a user's delete page, and the changelist's bulk delete.
    (re.compile(r'^/admin/auth/user/[^/]+/delete/?$'), None, '/admin/auth/user/'),
    (re.compile(r'^/admin/auth/user/?$'), {'delete_selected'}, '/admin/auth/user/'),
]


class ShutdownUploadGuardMiddleware:

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method == 'POST':
            refusal = self._refusal(request)
            if refusal is not None:
                return refusal
        return self.get_response(request)

    def _refusal(self, request):
        path = request.path
        if _API_UPLOAD_RE.match(path) or _VERSION_DELETE_RE.match(path):
            if get_shutdown_pending():
                return self._api_refusal()
            return None
        if _PAGE_UPLOAD_RE.match(path):
            if get_shutdown_pending():
                messages.error(request, SHUTDOWN_MESSAGE)
                if path.rstrip('/') == '/create-empty-project':
                    return redirect('profile')
                return redirect(path)
            return None
        for pattern, actions, fallback in _PAGE_WRITES:
            if not pattern.match(path):
                continue
            # These forms are small and urlencoded, so reading the action here is cheap.
            if actions is not None and request.POST.get('action') not in actions:
                return None
            if get_shutdown_pending():
                messages.error(request, SHUTDOWN_MESSAGE)
                return redirect(self._back(request, fallback))
            return None
        return None

    @staticmethod
    def _back(request, fallback):
        """The page the form was on, if it was on this site; otherwise *fallback*."""
        referer = request.META.get('HTTP_REFERER')
        if referer and url_has_allowed_host_and_scheme(
                referer, allowed_hosts={request.get_host()},
                require_https=request.is_secure()):
            return referer
        return fallback

    @staticmethod
    def _api_refusal():
        response = HttpResponse(json.dumps({'error': SHUTDOWN_MESSAGE}),
                                content_type='application/json', status=503)
        response['Retry-After'] = RETRY_AFTER
        response['Cache-Control'] = 'no-store'
        return response
