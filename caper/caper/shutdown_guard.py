"""
Refuse requests that change data while shutdown mode is on.

Shutdown mode (`system_settings/{_id: system_flags}.shutdown_pending`, toggled
from /admin-prepare-shutdown/ or caper/caper/shutdown_mode.py) is how a deploy stops new
background work before the restart that would kill it, and how data is held
still for a maintenance window.  Every page carries a maintenance banner while
it is on (templates/includes/header.html).

The rule: while the flag is on, every POST, PUT, PATCH or DELETE is refused
unless this module lists it as allowed.  It used to be the other way round, a
list of refused routes, and that list fell behind: on dev, 2026-12-17, with the
flag on, deleting a saved audit report, clearing chart caches and marking a
project featured all went through, because none of the three was on it.  A new
form is now refused in shutdown mode until someone decides it should not be.

Allowed, because they only read or only touch the visitor's own session:

- searching, choosing projects for a co-amplification graph, downloads and the
  download check, and the upload page's metadata-sheet check;
- signing in and out, and the rest of /accounts/ (password reset, e-mail
  confirmation, sign-up -- which the registration toggle governs), except
  closing an account and changing an e-mail address, which rewrite projects'
  member lists (account_signals.py);
- the Django admin's sign-in and sign-out, the language switcher, and the API
  token on the settings page;
- the two admin-token reads the replace tool and the reclassifier make by POST
  (replace-status, keep-current), because a deploy waits for those jobs;
- the shutdown toggle itself;
- the two previews that are POSTs: schema repairs (any action but 'apply') and
  deleting a user (any action but 'delete_user').

What is not covered here: writes made by a GET.  Reading a page or downloading
still writes view and download counters and the cached fields a project page
stores on first view; those are allowed on purpose.  The admin tools that used
to write on a GET (the data-QC repairs, clearing caches, regenerating site
statistics) are POST forms now, and Project Auditing skips saving its report
while the flag is on.  Management commands and maintenance scripts are outside
the web server and are coordinated by the operator lock instead.

The flag is read only for an unsafe request that is not allowed, so pages,
searches and downloads never pay for the lookup.

A browser form is sent back to the page it came from with SHUTDOWN_MESSAGE.  An
API client, or a page's script (jQuery marks it with X-Requested-With), gets a
503 with Retry-After and the message as JSON; run_uploader.py reports the
response body, and the project page shows the message.  The create and edit
pages' XHR submit is handed its form page's URL instead, and goes there.

One refusal is not here: batch_sample_download in views.py refuses its emailed
link path, which runs in the background, but still streams a batch small enough
to answer in the request.  Which path a batch takes is decided inside the view,
after access filtering, so this middleware cannot tell the two apart.
"""

import json
import re

from django.contrib import messages
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

from .context_processor import get_shutdown_pending

SHUTDOWN_MESSAGE = ('That feature is not available currently, server shutdown is pending. '
                    'Please try again later.')

# Seconds.  A deploy's shutdown window is normally a few minutes.
RETRY_AFTER = '600'

_UNSAFE_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})

# (path, the POST 'action' values that are refused, or None to allow every request).
_ALLOWED = [
    (re.compile(r'^/(?:search|search_results)/?$'), None),
    (re.compile(r'^/coamplification-graph/?$'), None),
    (re.compile(r'^/batch-sample-download/?$'), None),
    (re.compile(r'^/downloads/verify/?$'), None),
    (re.compile(r'^/api/metadata-sheet-check/?$'), None),
    (re.compile(r'^/api/v1/projects/download/?$'), None),
    (re.compile(r'^/api/v1/token/?$'), None),
    (re.compile(r'^/upload_api/(?:replace-status/[^/]+|keep-current)/?$'), None),
    (re.compile(r'^/accounts/(?!delete/?$|email/?$)'), None),
    (re.compile(r'^/admin/log(?:in|out)/?$'), None),
    (re.compile(r'^/i18n/?$'), None),
    (re.compile(r'^/admin-prepare-shutdown/?$'), None),
    (re.compile(r'^/data-qc/fix-schema/?$'), {'apply'}),
    (re.compile(r'^/admin-delete-user/?$'), {'delete_user'}),
]

# Answered in JSON whether or not the client says it is a script.
_JSON_RE = re.compile(r'^/(?:api/|upload_api(?:/|$)|add_samples_to_project_api/?$'
                      r'|project/[^/]+/delete_version/)')

# Where a refused form goes back to when the request has no usable Referer: the
# page the form is on.  Anything else goes to the home page.
_FALLBACKS = [
    (re.compile(r'^/project/[^/]+/delete/?$'), '/accounts/profile/'),
    (re.compile(r'^/data-qc/'), '/data-qc/'),
    (re.compile(r'^/admin/auth/user/'), '/admin/auth/user/'),
    (re.compile(r'^/(admin-[^/]+|accounts/delete)/?$'), None),  # None: the path itself
]

# The upload forms keep their own way back: the form page itself.
_PAGE_UPLOAD_RE = re.compile(r'^/(?:create-project|create-empty-project|project/[^/]+/edit)/?$')


def is_allowed(request):
    """True if *request* may run in shutdown mode."""
    if request.method not in _UNSAFE_METHODS:
        return True
    path = request.path
    for pattern, refused_actions in _ALLOWED:
        if pattern.match(path):
            # These forms are small and urlencoded, so reading the action here is cheap.
            return refused_actions is None or request.POST.get('action') not in refused_actions
    return False


class ShutdownUploadGuardMiddleware:

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not is_allowed(request) and get_shutdown_pending():
            return self._refusal(request)
        return self.get_response(request)

    def _refusal(self, request):
        path = request.path
        if _JSON_RE.match(path):
            return self._api_refusal()
        script = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        if _PAGE_UPLOAD_RE.match(path):
            messages.error(request, SHUTDOWN_MESSAGE)
            target = (reverse('profile') if path.rstrip('/') == '/create-empty-project'
                      else path)
            if script:
                # The upload pages submit by XHR and navigate to the URL they are
                # handed (project_upload_submit.html), where the message shows.
                return JsonResponse({'redirect': target})
            return redirect(target)
        if script:
            return self._api_refusal()
        messages.error(request, SHUTDOWN_MESSAGE)
        return redirect(self._back(request, self._fallback(path)))

    @staticmethod
    def _fallback(path):
        for pattern, page in _FALLBACKS:
            if pattern.match(path):
                return page or path.rstrip('/') + '/'
        return '/'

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
