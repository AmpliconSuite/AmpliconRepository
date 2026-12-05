"""Every password login must go through allauth's failed-login limit.

allauth locks a username for 5 minutes after 5 wrong passwords, but only on its
own login page. The Django admin's login form checked passwords with no limit at
all, so a staff password could be guessed there at any rate (measured locally
2026-12-04: 20 wrong passwords, then the right one logged in). /admin/login/ now
sends everyone to allauth's page and never checks a password itself.
"""
import uuid
from urllib.parse import parse_qs, urlparse

import pytest
from allauth.account import app_settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse


pytestmark = pytest.mark.integration

PASSWORD = 'Correct-Horse-Battery-9!'


def _client():
    # A fresh address per test, so counters an earlier run left in the shared
    # file cache cannot change the count.
    n = uuid.uuid4().int
    return Client(HTTP_HOST='localhost',
                  REMOTE_ADDR=f'10.{n % 250}.{(n >> 8) % 250}.{(n >> 16) % 250}')


def _make_user(is_staff):
    suffix = uuid.uuid4().hex[:12]
    return get_user_model().objects.create_user(
        username=f'lockout_test_{suffix}',
        email=f'lockout_test_{suffix}@example.com',
        password=PASSWORD, is_staff=is_staff, is_superuser=is_staff)


@pytest.fixture
def staff_user():
    # A superuser: Mezzanine logs out a staff user who lacks a SitePermission
    # on every /admin/ path, before any view runs.
    user = _make_user(is_staff=True)
    try:
        yield user
    finally:
        user.delete()


@pytest.fixture
def plain_user():
    user = _make_user(is_staff=False)
    try:
        yield user
    finally:
        user.delete()


def _logged_in(client):
    return '_auth_user_id' in client.session


def _next_of(response):
    return parse_qs(urlparse(response['Location']).query).get('next', [None])[0]


def test_admin_login_post_never_checks_a_password(staff_user):
    client = _client()

    response = client.post('/admin/login/', {
        'username': staff_user.username, 'password': PASSWORD,
        'mezzanine_login_interface': 'admin', 'next': '/admin/'})

    assert response.status_code == 302
    assert urlparse(response['Location']).path == reverse('account_login')
    assert not _logged_in(client)


def test_admin_login_sends_anonymous_users_to_allauth_with_next():
    response = _client().get('/admin/login/', {'next': '/admin/auth/user/'})

    assert response.status_code == 302
    assert urlparse(response['Location']).path == reverse('account_login')
    assert _next_of(response) == '/admin/auth/user/'


def test_admin_index_reaches_allauth_login():
    client = _client()

    response = client.get('/admin/', follow=True)

    assert response.redirect_chain[-1][0].startswith(reverse('account_login'))
    assert response.status_code == 200


def test_admin_login_drops_an_offsite_next():
    response = _client().get('/admin/login/', {'next': 'https://evil.example/'})

    assert _next_of(response) == reverse('admin:index')


def test_signed_in_staff_go_on_to_next(staff_user):
    client = _client()
    client.force_login(staff_user)

    response = client.get('/admin/login/', {'next': '/admin/auth/user/'})

    assert response.status_code == 302
    assert response['Location'] == '/admin/auth/user/'


def test_signed_in_non_staff_get_403_not_a_loop(plain_user):
    client = _client()
    client.force_login(plain_user)

    response = client.get('/admin/login/', {'next': '/admin/'})

    assert response.status_code == 403


def test_allauth_login_locks_the_username_after_the_limit(staff_user):
    limit = app_settings.LOGIN_ATTEMPTS_LIMIT
    url = reverse('account_login')
    assert limit, 'the failed-login limit must stay on'

    for i in range(limit):
        client = _client()
        client.post(url, {'login': staff_user.username, 'password': f'wrong{i}'})
        assert not _logged_in(client)

    # Locked: the right password from yet another address is refused too.
    client = _client()
    response = client.post(url, {'login': staff_user.username, 'password': PASSWORD})
    assert not _logged_in(client)
    assert b'Too many failed login attempts' in response.content


def test_staff_can_sign_in_through_allauth_and_reach_the_admin(staff_user):
    client = _client()

    response = client.post(reverse('account_login'), {
        'login': staff_user.username, 'password': PASSWORD, 'next': '/admin/'})

    assert _logged_in(client)
    assert response['Location'] == '/admin/'
    admin_index = client.get('/admin/')
    assert admin_index.status_code == 200
    assert _logged_in(client)
    assert b'name="password"' not in admin_index.content
