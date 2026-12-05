from urllib.parse import urlencode

from allauth.account.views import PasswordChangeView
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme


class LocalPasswordChangeView(PasswordChangeView):
    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request.user.has_usable_password():
            messages.info(
                request,
                "This account uses Google or Globus sign-in and does not have "
                "a local password to change.",
            )
            return redirect('user_settings')
        return super().dispatch(request, *args, **kwargs)


password_change = login_required(LocalPasswordChangeView.as_view())


@login_required
def password_set_unavailable(request):
    messages.info(
        request,
        "This account uses Google or Globus sign-in and does not need a "
        "local password.",
    )
    return redirect('user_settings')


def admin_login(request):
    """Stand-in for the Django admin's own login page.

    The admin's login form checks passwords without allauth's failed-login
    limit (5 per username per 5 minutes), so a staff password could be guessed
    there at any rate: measured locally 2026-12-04, 20 wrong passwords then the
    right one logged in. This view never checks a password. Anyone signed out
    is sent to allauth's login page, and its ``next`` brings them back to the
    admin.

    A signed-in user who is not staff gets a 403. Redirecting them to the login
    page would loop: allauth sends a signed-in user straight on to ``next``, the
    admin sends them back here.
    """
    next_url = request.GET.get('next', '')
    if not url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()},
            require_https=request.is_secure()):
        next_url = reverse('admin:index')

    if request.user.is_authenticated:
        if request.user.is_staff:
            return redirect(next_url)
        raise PermissionDenied

    return redirect(f"{reverse('account_login')}?{urlencode({'next': next_url})}")
