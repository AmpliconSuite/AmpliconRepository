"""
Browser end-to-end tests using Playwright.

These tests verify URL routing, template rendering, and JavaScript behaviour
that the view-layer integration tests (Phase 2) cannot cover.

Prerequisites
-------------
    pip install pytest-playwright
    playwright install chromium

The dev server must be running before tests start:
    cd caper && python manage.py runserver

Run with:
    pytest -m browser --base-url http://localhost:8000 -v

Individual markers still apply, so to also run slow tests:
    pytest -m "browser or slow" --base-url http://localhost:8000 -v
"""

import json
import os
from urllib.parse import parse_qs, urlparse

import pytest


# ---------------------------------------------------------------------------
# Module-level guard: skip everything if --base-url is not supplied.
# pytest-playwright provides the `base_url` fixture; its value is None when
# --base-url is not passed on the command line.
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True, scope='module')
def _require_base_url(base_url):
    if not base_url:
        pytest.skip(
            "Browser tests require a running server and --base-url. "
            "Example: pytest -m browser --base-url http://localhost:8000 -v")


@pytest.fixture(autouse=True)
def _through_the_dev_gate(page, base_url):
    """Carry a landing-gate pass when the server under test has the gate on.

    Read from this process's settings, which is the same config.sh the server
    loaded when both run in the container.  Without it every test that starts
    at `/` sees the landing page instead of the site: three did, on dev,
    2026-09-16.  A laptop or production has the gate off and this is a no-op.
    """
    from caper.dev_gate import COOKIE_NAME, gate_enabled, issue_pass
    if gate_enabled():
        page.context.add_cookies([{
            'name': COOKIE_NAME, 'value': issue_pass(), 'url': base_url,
        }])


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope='module')
def public_project_id():
    """
    Return the linkid of the first non-deleted, finished public project
    in MongoDB.  Skips if none exists.
    """
    from caper.utils import collection_handle

    doc = collection_handle.find_one({
        'private': {'$in': [False, 'public']},
        'delete': False,
        'current': True,
        'FINISHED?': True,
    })
    if not doc:
        pytest.skip("No public finished project in database")
    return str(doc.get('linkid') or doc['_id'])


@pytest.fixture(scope='module')
def private_project_id():
    """
    Return the linkid of the first non-deleted, finished private project
    in MongoDB.  Skips if none exists.
    """
    from caper.utils import collection_handle

    doc = collection_handle.find_one({
        'private': {'$in': [True, 'private']},
        'delete': False,
        'current': True,
        'FINISHED?': True,
    })
    if not doc:
        pytest.skip("No private finished project in database")
    return str(doc.get('linkid') or doc['_id'])


@pytest.fixture
def authenticated_page(page, base_url):
    """
    Playwright page pre-authenticated as a test user via Django session injection.

    Creates a real Django User, writes a server-side session directly, and
    injects the session cookie into the browser context.  This bypasses the
    login form entirely, so the fixture is immune to allauth's
    ACCOUNT_AUTHENTICATION_METHOD setting (email vs username) and avoids
    timing races where wait_for_load_state resolves on an intermediate redirect
    before the session cookie is committed.

    Cleans up the user and session after the test.
    """
    from django.conf import settings as dj_settings
    from django.contrib.auth.models import User
    from django.contrib.sessions.backends.db import SessionStore

    username = 'playwright_auth_user'
    email    = 'playwright_auth@test.local'
    password = 'Playwright!Test123'

    os.environ['DJANGO_ALLOW_ASYNC_UNSAFE'] = 'true'

    User.objects.filter(username=username).delete()
    user = User.objects.create_user(
        username=username, email=email, password=password)

    # Write a real Django session and inject it as a browser cookie.
    # Using ModelBackend explicitly so the session hash is valid regardless of
    # which allauth backend is configured as the primary.
    session = SessionStore()
    session['_auth_user_id']      = str(user.pk)
    session['_auth_user_backend'] = 'allauth.account.auth_backends.AuthenticationBackend'
    session['_auth_user_hash']    = user.get_session_auth_hash()
    session.set_expiry(3600)
    session.save()

    server_url  = base_url or 'http://127.0.0.1:8000'
    cookie_name = getattr(dj_settings, 'SESSION_COOKIE_NAME', 'sessionid')

    # Navigate to the homepage first so the browser has a first-party context
    # for 127.0.0.1 before the session cookie is injected.  Playwright requires
    # the origin to be established before cookies can be reliably set for IP
    # addresses; using `url` (rather than `domain`+`path`) is also more
    # reliable for numeric IPs across Chromium versions.
    page.goto(server_url)
    page.wait_for_load_state('domcontentloaded')

    page.context.add_cookies([{
        'name':  cookie_name,
        'value': session.session_key,
        'url':   server_url,
    }])

    try:
        # Validate that the dev server recognised our injected session. If the
        # server uses a different SQLite database, this requested browser run
        # is misconfigured and must fail rather than report a skip.
        page.goto(f'{server_url}/create-project/')
        page.wait_for_load_state('domcontentloaded')
        caper_root = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'caper')
        assert page.locator('#upload-form').count() > 0, (
            "Session injection failed — the dev server appears to be using a "
            "different database from the pytest process (possibly a different "
            "repository clone). "
            f"Start the server from: cd {caper_root} && python manage.py runserver"
        )

        yield page
    finally:
        try:
            session.delete()
        except Exception:
            pass
        try:
            User.objects.filter(username=username).delete()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@pytest.mark.browser
def test_homepage_loads(page):
    """
    Homepage must load and render the unified project DataTable without a 500.
    """
    page.goto('/')
    # DataTables initialises #unifiedProjectTable after DOM + JS load
    page.wait_for_selector('#unifiedProjectTable', timeout=15_000)
    assert page.locator('#unifiedProjectTable').is_visible(), \
        "Project table (#unifiedProjectTable) not visible on homepage"
    title = page.title()
    assert 'error' not in title.lower() and '500' not in title, \
        f"Homepage title suggests an error: {title!r}"


@pytest.mark.browser
def test_homepage_projects_are_ordered_newest_first(page):
    """
    The Updated column must actually sort, within a visibility group.

    This is worth a browser test because it cannot fail server-side: the view
    sends rows in Mongo's natural order and the ordering is entirely the
    client's doing.  It regressed once already, when the date cell went from
    plain text to a span holding a compact date -- DataTables reads a DOM
    cell's innerHTML as its sort data, so the date parser scored every row 0,
    every row tied, and the table silently fell back to the order it was
    served in.  The dates on screen looked fine throughout.
    """
    page.goto('/')
    page.wait_for_selector('#unifiedProjectTable tbody tr', timeout=15_000)

    # Read through the DataTables API rather than the DOM: the table paginates,
    # and the rank column is hidden, so neither is present in tbody.  data-order
    # is the sort key the page sets on each date cell, and reading it rather
    # than the visible text is what pins the defect -- the text was never wrong.
    rows = page.evaluate(
        """() => {
            const dt = jQuery('#unifiedProjectTable').DataTable();
            const ranks = dt.column(0, {order: 'applied'}).data().toArray();
            const cells = dt.column(3, {order: 'applied'}).nodes().toArray();
            return cells.map((cell, i) => ({
                rank: String(ranks[i]).trim(),
                order: cell.getAttribute('data-order'),
            }));
        }""")

    # Skip on too little data, never on a missing sort key -- a key that is not
    # there is the regression, so it has to fail rather than quietly skip.
    if len(rows) < 2:
        pytest.skip('Need at least two projects on the home page')

    missing = [row for row in rows if row['order'] in (None, '')]
    assert not missing, \
        (f'{len(missing)} of {len(rows)} date cells carry no data-order, '
         f'so the column has no sort key to order on')

    dated = rows
    keys = [int(r['order']) for r in dated]
    assert len(set(keys)) > 1, \
        'Every row has the same sort key -- the date column is not sorting'

    for previous, current in zip(dated, dated[1:]):
        if previous['rank'] != current['rank']:
            continue        # a visibility-group boundary restarts the dates
        assert int(previous['order']) >= int(current['order']), \
            (f"Rows out of order within rank {current['rank']}: "
             f"{previous['order']} came before {current['order']}")


@pytest.mark.browser
def test_gene_search_redirects_to_the_home_page(page):
    """
    /gene-search/ was retired; the URL must 301 rather than 404.

    It was the pre-2025 search, superseded by /search_results/ and the home page
    box that posts to it, and it served 34 requests in three days of production
    logs -- almost all crawler and measurement traffic. bingbot has the URL
    indexed and ten internal redirects still name the route, so it stays as a
    permanent redirect rather than being deleted outright.
    """
    response = page.goto('/gene-search/')
    assert response is not None, 'no response for /gene-search/'
    assert response.status == 200, (
        f'expected the redirect to land on a 200, got {response.status}')
    from urllib.parse import urlparse
    assert urlparse(page.url).path == '/', \
        f'expected to land on the home page, got {page.url}'
    assert page.locator('#home-query').count() == 1, \
        'the home page it redirects to should carry the search box'


@pytest.mark.browser
def test_choosing_a_gene_suggestion_searches_for_it(page):
    """
    The home box suggests genes by every name AmpliconSuite used; choosing one
    writes the NCBI symbol and submits. C17orf37 is MIEN1's name in hg19 results
    only, and the entry says so.
    """
    page.goto('/')
    page.locator('#home-query').type('C17orf3', delay=20)
    first = page.locator('.gene-ac-list:not([hidden]) .gene-ac-item').first
    first.wait_for(timeout=10_000)
    assert 'MIEN1' in first.inner_text() and 'C17orf37 (hg19)' in first.inner_text()
    with page.expect_navigation(timeout=120_000):
        first.dispatch_event('mousedown')
    assert '/search_results/' in page.url
    assert page.locator('#searchForm input[name="gene"]').input_value() == 'MIEN1'


@pytest.mark.browser
@pytest.mark.parametrize('advanced', [False, True], ids=['home', 'advanced'])
def test_selecting_a_sample_suggestion_opens_its_project_sample(page, advanced):
    # Stub the lookup so this exercises the browser independently of the local corpus.
    name = 'NCIH1693_LUNG'
    destination = '/project/0123456789abcdef01234567/sample/' + name
    page.route('**/api/sample-suggest/?q=NCI-H1693', lambda route: route.fulfill(
        json={'suggestions': [{'sample_name': name, 'project_name': 'CCLE',
                               'url': destination, 'visibility': 'public'}]}))
    page.route('**' + destination, lambda route: route.fulfill(body='Sample page'))
    if advanced:
        page.goto('/search_results/')
        query = page.locator('#searchForm input[name="metadata_sample_name"]')
    else:
        page.goto('/')
        page.locator('label[for="home-scope-metadata_sample_name"]').click()
        query = page.locator('#home-query')
    broad = {'sample_name': name, 'project_name': 'CCLE', 'url': destination, 'visibility': 'public'}
    page.route('**/api/sample-suggest/?q=NCI-H169', lambda route: route.fulfill(
        json={'suggestions': [broad, dict(broad, sample_name='NCIH1694_LUNG')]}))
    query.fill('NCI-H169')
    option = page.get_by_role('option').filter(has_text=name)
    option.wait_for(timeout=5_000)
    with page.expect_response(lambda response: response.url.endswith('/api/sample-suggest/?q=NCI-H1693')):
        query.fill('NCI-H1693')
        assert option.is_visible()
        assert not page.get_by_role('option').filter(has_text='NCIH1694_LUNG').is_visible()
    assert 'CCLE' in option.inner_text()
    # Separator-only edits keep the visible answer and make no extra request.
    requests = []
    page.on('request', lambda req: requests.append(req.url) if '/api/sample-suggest/' in req.url else None)
    query.fill('NCI-H-1693')
    assert option.is_visible()
    page.wait_for_timeout(300)
    assert not requests
    if advanced:
        # The Advanced search's sample box is a filter: a pick is that name, exactly.
        option.click()
        assert query.input_value() == f'"{name}"'
        assert '/search_results/' in page.url
        return
    query.press('ArrowDown')
    query.press('Enter')
    page.wait_for_url('**' + destination)


@pytest.mark.browser
def test_gene_suggestions_list_every_match_or_say_how_many_more(page):
    page.goto('/search_results/')
    box = page.locator('#searchForm .gene-chip-input, #searchForm input[name="genequery"]').first
    box.type('CASC', delay=20)
    page.locator('ul.gene-ac-list:visible .gene-ac-more', has_text='13 more genes match').wait_for()
    lst = page.locator('ul.gene-ac-list:visible')
    assert lst.evaluate('e => e.scrollHeight <= e.clientHeight')   # ten, unscrolled
    box.type('1', delay=20)
    page.locator('ul.gene-ac-list:visible .gene-ac-item', has_text='CASC19').wait_for()


@pytest.mark.browser
def test_a_sample_reply_that_lands_after_the_next_key_is_shown(page):
    """
    Someone typing faster than the lookup answers still sees matches. The reply
    to an earlier, shorter text shows the names that fit the text now in the
    box; it never replaces a newer reply, and it does not reopen a closed list.
    """
    replies = {
        'HCC8': ['HCC827', 'HCC813', 'NCI-HCC82'],
        'HCC82': ['HCC827', 'HCC828', 'X-HCC82'],
    }
    held = {}
    page.route('**/api/sample-suggest/**', lambda route: held.update({route.request.url.split('q=')[1]: route}))

    def answer(term):
        held.pop(term).fulfill(json={'suggestions': [
            {'sample_name': n, 'project_name': 'P', 'url': '/project/x/sample/' + n, 'visibility': 'public'}
            for n in replies[term]], 'more': 3 if term == 'HCC8' else 0})

    def wait_for_request(term):
        for _ in range(50):
            if term in held:
                return
            page.wait_for_timeout(100)
        raise AssertionError(f'no request for {term}')

    def shown():
        page.wait_for_timeout(200)
        return page.locator('.gene-ac-list:not([hidden]) .gene-ac-symbol').all_inner_texts()

    page.goto('/')
    page.locator('label[for="home-scope-metadata_sample_name"]').click()
    query = page.locator('#home-query')
    query.fill('HCC8')
    wait_for_request('HCC8')
    query.fill('HCC82')
    wait_for_request('HCC82')
    answer('HCC8')
    assert shown() == ['HCC827', 'NCI-HCC82']     # HCC813 does not fit HCC82
    assert not page.locator('.gene-ac-more').is_visible()   # 3 more was for HCC8
    query.press('ArrowDown')
    answer('HCC82')
    assert shown() == ['HCC827', 'HCC828', 'X-HCC82']
    selected = page.locator('.gene-ac-item[aria-selected="true"] .gene-ac-symbol')
    assert selected.all_inner_texts() == ['HCC827']  # kept when the fuller answer landed

    # A selected name the fuller answer lacks is let go of, for a screen reader too.
    page.wait_for_timeout(2100)
    query.fill('HCC8')
    wait_for_request('HCC8')
    query.fill('HCC82')
    wait_for_request('HCC82')
    answer('HCC8')
    assert shown()[1] == 'NCI-HCC82'
    query.press('ArrowDown')
    query.press('ArrowDown')
    assert query.get_attribute('aria-activedescendant')
    answer('HCC82')
    assert shown() == replies['HCC82']
    assert not selected.all_inner_texts()
    assert query.get_attribute('aria-activedescendant') is None

    # An older reply after a newer one changes nothing.
    page.wait_for_timeout(2100)
    query.fill('HCC8')
    wait_for_request('HCC8')
    query.fill('HCC82')
    wait_for_request('HCC82')
    answer('HCC82')
    assert shown() == replies['HCC82']
    answer('HCC8')
    assert shown() == replies['HCC82']

    # Neither does one that lands after the list was closed.
    page.wait_for_timeout(2100)
    query.fill('HCC8')
    wait_for_request('HCC8')
    query.press('Escape')
    answer('HCC8')
    assert shown() == []


@pytest.mark.browser
def test_sample_suggestions_tag_visibility_and_count_the_rest(page):
    """Names that are not public say so, and the last entry runs the search for the rest."""
    def entry(i, visibility):
        return {'sample_name': f'HMF-{i}', 'project_name': 'P', 'url': f'/project/x/sample/HMF-{i}',
                'visibility': visibility}

    seen = ['public', 'private', 'hidden_public'] + ['public'] * 7
    held = {}

    def route_reply(route):
        term = route.request.url.split('q=')[1]
        if term == 'HMF-1':
            held[term] = route
            return
        route.fulfill(json={'suggestions': [entry(i, v) for i, v in enumerate(seen)], 'more': 4160})

    page.route('**/api/sample-suggest/**', route_reply)
    page.goto('/')
    page.locator('label[for="home-scope-metadata_sample_name"]').click()
    query = page.locator('#home-query')
    query.fill('HMF')
    last = page.locator('.gene-ac-list:not([hidden]) .gene-ac-more')
    last.wait_for(timeout=5_000)
    assert last.inner_text() == '4,160 more. Search for the full list'
    assert page.locator('.gene-ac-visibility').all_inner_texts() == ['Private', 'Hidden Public']
    # In view without scrolling, though ten entries are taller than the list.
    box, foot = page.locator('.gene-ac-list:not([hidden])').bounding_box(), last.bounding_box()
    assert foot['y'] + foot['height'] <= box['y'] + box['height'] + 1

    # The count was for HMF; it is not shown against a longer text.
    query.fill('HMF-1')
    page.wait_for_timeout(300)
    assert 'HMF-1' in held
    assert page.locator('.gene-ac-list:not([hidden]) .gene-ac-symbol').all_inner_texts() == ['HMF-1']
    assert not last.is_visible()
    held.pop('HMF-1').fulfill(json={'suggestions': [entry(1, 'private')], 'more': 0})
    page.wait_for_timeout(200)
    assert not last.is_visible()

    # An operator means something else to the search, so the rest is not offered.
    query.fill('HMF&MYC')
    page.locator('.gene-ac-list:not([hidden]) .gene-ac-symbol').first.wait_for(timeout=5_000)
    assert not last.is_visible()

    query.fill('HMF')
    last.wait_for(timeout=5_000)
    for _ in range(12):                # ten names, the last entry, and no further
        query.press('ArrowDown')
    assert last.get_attribute('aria-selected') == 'true'
    assert query.get_attribute('aria-activedescendant') == last.get_attribute('id')
    query.press('Enter')
    page.wait_for_url('**/search_results/**')


@pytest.mark.browser
def test_the_advanced_search_suggests_genes(page):
    """The Advanced search, which the home page's link opens, carries the same autocomplete, drawn on top."""
    page.goto('/')
    with page.expect_navigation():
        page.click('#home-advanced')
    assert '/search_results/' in page.url
    page.locator('#searchForm input[name="genequery"]').type('PDK', delay=20)
    first = page.locator('.gene-ac-list:not([hidden]) .gene-ac-item').first
    first.wait_for(timeout=10_000)
    assert first.inner_text().startswith('PDK1')
    on_top = page.evaluate("""() => {
        const r = document.querySelector('.gene-ac-list:not([hidden]) .gene-ac-item').getBoundingClientRect();
        return Boolean(document.elementFromPoint(r.left + 5, r.top + 5).closest('.gene-ac-item'));
    }""")
    assert on_top, 'the suggestion list is hidden behind the form'


@pytest.mark.browser
def test_the_advanced_search_takes_genes_as_chips(page):
    """
    Each suggestion picked in the Advanced search becomes a chip; with two, the
    any/all controls appear, and "all" offers same amplicon or same sample.
    The results page carries the same choices back.
    """
    page.goto('/search_results/')
    modal = page.locator('#searchForm')
    box = modal.locator('.gene-chip-input')
    for name in ('MYC', 'CDK4'):
        box.type(name, delay=20)
        entry = page.locator('.gene-ac-list:not([hidden]) .gene-ac-item').first
        entry.wait_for(timeout=10_000)
        entry.dispatch_event('mousedown')
    assert [c.get_attribute('data-term') for c in modal.locator('.gene-chip').all()] == ['MYC', 'CDK4']
    assert modal.locator('.gene-match').is_visible()
    assert not modal.locator('.gene-scope').is_visible()
    modal.locator('label[for="adv-gm-all"]').click()
    modal.locator('label[for="adv-gs-sample"]').click()
    # Text left in the box joins the chips on submit.
    box.type('mdm2')
    with page.expect_navigation(timeout=120_000):
        modal.locator('.adv-r1 button[type="submit"]').click()
    # The search is a link: what was set is in the address, and only that.
    assert 'gene=MYC&gene=CDK4' in page.url and 'gene_scope=sample' in page.url
    assert 'metadata_sample_name' not in page.url
    panel = page.locator('#searchForm')
    assert [i.input_value() for i in panel.locator('input[name="gene"]').all()] == ['MYC', 'CDK4', 'mdm2']
    assert panel.locator('input[name="gene_match"][value="all"]').is_checked()
    assert panel.locator('input[name="gene_scope"][value="sample"]').is_checked()
    # Removing a chip down to one hides the controls again.
    panel.locator('.gene-chip-remove').first.click()
    panel.locator('.gene-chip-remove').first.click()
    assert not panel.locator('.gene-match').is_visible()


@pytest.mark.browser
def test_the_advanced_search_browses_a_tissues_types_and_clears_them_at_once(page):
    """
    A tissue's "N types" opens its types in place of the tissue list; one
    ticked there becomes a chip, a type under a chosen one shows as included,
    and Clear all drops every chip. Which tissues have types depends on the
    local index: the first one offered is used.
    """
    page.goto('/search_results/')
    form = page.locator('#searchForm')
    form.locator('[data-f="cancer"] .adv-pill').click()
    drill = form.locator('.adv-drill').first
    drill.wait_for(state='visible', timeout=5_000)
    tissue = drill.get_attribute('data-drill')
    drill.click()
    rows = form.locator('.adv-ttlist input[data-tissue]')
    rows.first.wait_for(state='visible', timeout=10_000)
    assert rows.count() == int(drill.inner_text().split()[0])
    assert not form.locator('[data-ct-browse]').is_visible()
    rows.first.check()
    assert [c.get_attribute('data-value') for c in form.locator('.cancer-chip').all()] == [
        rows.first.get_attribute('data-tissue')]
    form.locator('.adv-tt-all input').check()   # all of the tissue: every other type in it is included
    assert all(r.is_checked() and r.is_disabled() for r in rows.all()[1:])
    assert rows.first.is_checked() and not rows.first.is_disabled()   # its own chip can still go
    assert form.locator('[data-ct-count]').inner_text() == '2 picked'
    form.locator('.adv-back').click()
    assert form.locator(f'.adv-tislist [data-tissue="{tissue}"]').is_checked()
    # The groups start folded away: a summary opens them.
    assert not form.locator('.adv-grplist').is_visible()
    form.locator('.adv-grpbox > summary').click()
    form.locator('.adv-grplist input').first.check()
    form.locator('.adv-ctclear').click()
    assert form.locator('.cancer-chip').count() == 0
    assert not form.locator('[data-ct-bar]').is_visible()
    assert not form.locator(f'.adv-tislist [data-tissue="{tissue}"]').is_checked()


@pytest.mark.browser
def test_the_specimen_site_list_closes_and_its_chips_clear(page):
    """A pick closes the site list, so it never covers the chip it added or
    the pop's Clear; a click elsewhere in the pop closes it too."""
    page.goto('/search_results/')
    form = page.locator('#searchForm')
    form.locator('[data-f="specimen"] .adv-pill').click()
    box, sites = form.locator('.adv-site-in'), form.locator('.adv-ssug')
    box.click()
    assert sites.is_visible()
    sites.locator('.adv-sug').first.click()
    assert not sites.is_visible()
    assert form.locator('[data-site-chips] .adv-chip').count() == 1
    box.click()
    assert sites.is_visible()
    form.locator('[data-body="specimen"] .adv-ck').first.click()   # above the box, not under the list
    assert not sites.is_visible()
    form.locator('[data-f="specimen"] .adv-pclear').click()
    assert form.locator('[data-site-chips] .adv-chip').count() == 0
    assert form.locator('[data-f="specimen"] .adv-pill').inner_text().strip() == 'Specimen'


@pytest.mark.browser
def test_text_left_in_the_cancer_type_box_is_not_searched(page):
    """Typing finds types; leaving the box without picking one drops the text."""
    page.goto('/search_results/')
    form = page.locator('#searchForm')
    form.locator('[data-f="cancer"] .adv-pill').click()
    box = form.locator('.cancer-chip-input')
    box.type('neur', delay=20)
    form.locator('[data-f="cancer"] .adv-note').click()
    assert box.input_value() == ''
    assert form.locator('.cancer-chip').count() == 0


@pytest.mark.browser
def test_results_show_the_class_in_its_plot_colour_where_feature_id_was(page):
    """Classification follows Sample Name; the feature id is its tooltip."""
    page.goto('/search_results/')
    page.locator('#searchForm button[type=submit]').first.click()
    page.wait_for_load_state('networkidle')
    heads = [t.strip() for t in page.locator('#public-samples-table thead th').all_text_contents()]
    assert heads[1:4] == ['Project Name', 'Sample Name', 'Classification']
    assert 'Feature ID' not in heads
    page.locator('#public-samples-table_filter input').fill('ecDNA')
    cls = page.locator('#public-samples-table tbody .gs-cls', has_text='ecDNA').first
    assert cls.evaluate('e => getComputedStyle(e).color') == 'rgb(179, 58, 58)'  # fa_cmap ecDNA
    assert cls.get_attribute('title')
    assert heads[-1] == 'Reference'


@pytest.mark.browser
def test_a_rows_oncogenes_are_bold_and_come_before_its_other_genes(page):
    page.goto('/search_results/?gene=MYC')
    page.wait_for_load_state('networkidle')
    cells = page.locator('#public-samples-table tbody tr td:nth-child(5)')
    assert cells.count() > 0
    bold = cells.first.locator('.gene-content.collapsed b, b').all_text_contents()
    assert 'MYC' in bold   # an oncogene, and the gene searched: marked and bold
    assert page.locator('#public-samples-table tbody tr td:last-child').first.text_content().strip() in ('hg19', 'hg38', 'mm10')


@pytest.mark.browser
def test_the_glioma_markers_are_offered_once_a_cns_type_is_chosen(page):
    """IDH, H3 and 1p/19q only describe CNS tumours: the pill and its All
    filters section appear with a CNS/Brain type and go with it."""
    page.goto('/search_results/')
    form = page.locator('#searchForm')
    pill = form.locator('.adv-f[data-f="glioma"]')
    assert not pill.is_visible()
    assert form.locator('.adv-samphint').inner_text() == 'None set: every sample is searched'
    form.locator('[data-f="cancer"] .adv-pill').click()
    form.locator('.adv-tislist [data-tissue="BRAIN"]').check()
    assert pill.is_visible()
    form.locator('.adv-allbtn').click()
    assert form.locator('.adv-ov h3[data-for="glioma"]').is_visible()
    form.locator('.adv-ov [data-tissue="BRAIN"]').first.uncheck()
    assert not form.locator('.adv-ov h3[data-for="glioma"]').is_visible()
    assert not form.locator('.adv-ov [data-body="glioma"]').is_visible()


@pytest.mark.browser
def test_the_advanced_search_picks_cancer_types_as_chips(page):
    """
    A cancer type picked from the Standardized Metadata list becomes a chip
    posted as its OncoTree code; the results page says what was searched and
    carries the chip and the other choices back. Whether any sample matches
    depends on the local index, so only the round trip is checked.
    """
    page.goto('/search_results/')
    modal = page.locator('#searchForm')
    modal.locator('[data-f="cancer"] .adv-pill').click()
    box = modal.locator('.cancer-chip-input')
    box.wait_for(state='visible', timeout=5_000)
    box.type('lung adeno', delay=20)
    entry = page.locator('.gene-ac-list:not([hidden]) .gene-ac-item:not(.gene-ac-all)').first
    entry.wait_for(timeout=10_000)
    assert 'LUAD' in entry.inner_text()
    entry.dispatch_event('mousedown')
    assert [c.get_attribute('data-value') for c in modal.locator('.cancer-chip').all()] == ['LUAD']
    # The list stays open, the pick ticked, so another can be added; leaving
    # the box drops the text the pick was found with.
    assert page.locator('.gene-ac-list:not([hidden])').count() == 1
    assert '\u2713' in entry.inner_text()
    modal.locator('#metadata_sample_name').focus()
    assert box.input_value() == ''
    # The tissue list says the same as the chips.
    assert modal.locator('[data-tissue="LUNG"]').is_checked() is False
    modal.locator('[data-f="patient"] .adv-pill').click()
    modal.locator('input[name="sex"][value="female"]').check()
    assert 'Female' in modal.locator('[data-f="patient"] .adv-pill').inner_text()
    with page.expect_navigation(timeout=120_000):
        modal.locator('.adv-r1 button[type="submit"]').click()
    panel = page.locator('#searchForm')
    assert [i.input_value() for i in panel.locator('input[name="oncotree"]').all()] == ['LUAD']
    assert panel.locator('input[name="sex"][value="female"]').is_checked()
    # The filters in words, or, where this server's index cannot serve them,
    # the refusal: never results the filters were left out of.
    notes = page.locator('#harmonized-notes').inner_text()
    assert ('Lung Adenocarcinoma (LUAD)' in notes
            or 'not available right now' in notes), notes
    # With results shown, a change waits for Update search: closing the filter,
    # or clicking outside it, does not search.
    assert panel.locator('.adv-r1 .adv-go').inner_text() == 'Search'
    panel.locator('[data-f="cancer"] .adv-pill').click()
    panel.locator('.cancer-chip-remove').click()
    assert panel.locator('input[name="oncotree"]').count() == 0
    panel.locator('[data-f="cancer"] .adv-pdone').click()
    page.locator('body').click(position={'x': 5, 'y': 5})
    page.wait_for_timeout(1_000)
    assert 'oncotree=LUAD' in page.url
    assert not panel.locator('.adv-stale').is_hidden()
    assert panel.locator('.adv-r1 .adv-go').inner_text() == 'Update search'
    with page.expect_navigation(timeout=120_000):
        panel.locator('.adv-r1 .adv-go').click()
    sent = parse_qs(urlparse(page.url).query)
    assert 'oncotree' not in sent and sent['sex'] == ['female']


@pytest.mark.browser
def test_the_advanced_search_picks_projects_and_sites_and_links_the_search(page):
    """
    Projects are picked from a list of every project, each a chip sent as its
    id; a site from every specimen site. All filters shows every filter at once,
    inside the form, so what is set there is submitted. The link holds only
    what was set.
    """
    page.goto('/search_results/')
    form = page.locator('#searchForm')
    form.locator('.adv-proj-in').fill('a')
    first = form.locator('.adv-psug .adv-sug[data-id]').first
    first.wait_for(timeout=5_000)
    picked = first.get_attribute('data-id')
    first.click()
    assert form.locator('input[name="project_id"]').input_value() == picked
    form.locator('.adv-allbtn').click()
    assert page.locator('.adv-ov').is_visible()
    site_box = page.locator('.adv-ov .adv-site-in')
    site_box.fill('liver')
    site = page.locator('.adv-ov .adv-ssug .adv-sug').first
    site.wait_for(timeout=5_000)
    site.click()
    page.locator('.adv-ov input[name="confidence"][value="high"]').check()
    with page.expect_navigation(timeout=120_000):
        page.locator('.adv-ov button[type="submit"]').click()
    sent = parse_qs(urlparse(page.url).query)
    assert sent['project_id'] == [picked]
    assert sent['specimen_site'] == ['LIVER']
    assert sent['confidence'] == ['high']
    assert set(sent) == {'project_id', 'specimen_site', 'confidence', 'classquery'}
    # The page comes back with the same choices, and no "changed" notice.
    assert form.locator('input[name="specimen_site"]').input_value() == 'LIVER'
    assert form.locator('.adv-stale').is_hidden()
    # Classification types are toggled several at a time: nothing is searched
    # until Update search.
    form.locator('label:has(#class-bfb)').click()
    form.locator('label:has(#class-fan)').click()
    page.wait_for_timeout(1_000)
    assert 'BFB' in parse_qs(urlparse(page.url).query)['classquery']
    with page.expect_navigation(timeout=120_000):
        form.locator('.adv-r1 .adv-go').click()
    sent = parse_qs(urlparse(page.url).query)
    assert 'FAN' not in sent['classquery']
    assert 'BFB' not in sent['classquery'] and sent['specimen_site'] == ['LIVER']


@pytest.mark.browser
def test_the_cancer_type_picker_lists_every_match_and_takes_them_all(page):
    """
    "sarcoma" matches 86 OncoTree types. Every one is in the list, which
    scrolls; its first entry adds them all and, once they are all in, takes
    them all out again; ticking one twice removes it.
    """
    page.goto('/search_results/')
    modal = page.locator('#searchForm')
    modal.locator('[data-f="cancer"] .adv-pill').click()
    box = modal.locator('.cancer-chip-input')
    box.wait_for(state='visible', timeout=5_000)
    box.type('sarcoma', delay=20)
    listed = page.locator('.gene-ac-list:not([hidden]) .gene-ac-item:not(.gene-ac-all)')
    listed.first.wait_for(timeout=10_000)
    names = listed.all_inner_texts()
    assert len(names) > 50
    assert any('Osteosarcoma' in name for name in names)
    first = listed.first
    first.dispatch_event('mousedown')
    first.dispatch_event('mousedown')
    assert modal.locator('.cancer-chip').count() == 0
    every = page.locator('.gene-ac-list:not([hidden]) .gene-ac-all')
    assert every.inner_text().startswith(f'Add all {len(names)}')
    every.dispatch_event('mousedown')
    assert modal.locator('.cancer-chip').count() == len(names)
    assert page.locator('.gene-ac-list:not([hidden]) .gene-ac-all').inner_text().startswith('Remove all')
    page.locator('.gene-ac-list:not([hidden]) .gene-ac-all').dispatch_event('mousedown')
    assert modal.locator('.cancer-chip').count() == 0


@pytest.mark.browser
def test_the_home_cancer_type_box_searches_standardized_types(page):
    """
    The home page's Cancer type scope posts the picker's text: one type named
    exactly is searched with everything under it; a word naming several lists
    them to pick from, and runs no search on a guess.
    """
    page.goto('/')
    page.click('label[for="home-scope-cancer_type_text"]')
    box = page.locator('#home-query')
    assert box.get_attribute('name') == 'cancer_type_text'
    box.fill('osteosarcoma')
    with page.expect_navigation(timeout=120_000):
        page.locator('#home-search-form button[type="submit"]').click()
    notes = page.locator('#harmonized-notes').inner_text()
    assert 'Osteosarcoma' in notes and '(OS)' in notes, notes
    assert [i.input_value() for i in page.locator('#searchForm input[name="oncotree"]').all()] == ['OS']

    page.goto('/')
    page.click('label[for="home-scope-cancer_type_text"]')
    page.locator('#home-query').fill('adenocarcinoma')
    with page.expect_navigation(timeout=120_000):
        page.locator('#home-search-form button[type="submit"]').click()
    notes = page.locator('#harmonized-notes')
    assert 'could mean' in notes.inner_text()
    listed = notes.locator('.cancer-pick').count()
    assert listed > 5
    # "Search all" searches every type listed, in place of the text.
    with page.expect_navigation(timeout=120_000):
        notes.locator('.cancer-pick-all').click()
    sent = parse_qs(urlparse(page.url).query)
    assert 'cancer_type_text' not in sent
    assert len(sent.get('oncotree', []) + sent.get('grouping', [])) == listed


def _home_link(page, submit):
    """The query of the link the home box goes to when *submit* runs; the search itself is not run."""
    page.route('**/search_results/?*', lambda route: route.fulfill(status=200, body='stub', content_type='text/html'))
    with page.expect_navigation():
        submit()
    page.unroute('**/search_results/?*')
    url = urlparse(page.url)
    assert url.path == '/search_results/', page.url
    return parse_qs(url.query)


@pytest.mark.browser
def test_the_home_cancer_type_list_offers_every_match_at_once(page):
    """
    The home box's cancer-type list, like the Advanced picker's, is headed by
    an entry for all the matches: picking it lists the samples of every type,
    and typing again drops it. A single pick still sends just that type.
    """
    page.goto('/')
    page.click('label[for="home-scope-cancer_type_text"]')
    box = page.locator('#home-query')
    box.type('sarcoma', delay=20)
    listed = page.locator('.gene-ac-list:not([hidden]) .gene-ac-item:not(.gene-ac-all)')
    listed.first.wait_for(timeout=10_000)
    count = listed.count()
    assert count > 50
    every = page.locator('.gene-ac-list:not([hidden]) .gene-ac-all')
    assert every.inner_text().startswith(f'All {count} matching types')
    every.dispatch_event('mousedown')
    assert box.input_value() == f'sarcoma (all {count} types)'
    sent = _home_link(page, lambda: page.click('#home-go'))
    assert 'cancer_type_text' not in sent
    assert len(sent.get('oncotree', []) + sent.get('grouping', [])) == count

    page.goto('/')
    page.click('label[for="home-scope-cancer_type_text"]')
    box = page.locator('#home-query')
    box.type('osteosarcoma', delay=20)
    one = page.locator('.gene-ac-list:not([hidden]) .gene-ac-item:not(.gene-ac-all)').first
    one.wait_for(timeout=10_000)
    one.dispatch_event('mousedown')
    sent = _home_link(page, lambda: page.click('#home-go'))
    assert len(sent.get('oncotree', []) + sent.get('grouping', [])) == 1, sent


@pytest.mark.browser
def test_the_home_box_searches_by_link_with_only_what_is_set(page):
    """
    The home box goes to a link, like the Advanced page: the box's text under
    its scope's name, and the ticked filters. No scope, no CSRF token, no empty
    names. A Cohort search lists projects, which filters cannot narrow, so
    they are greyed out there and left out of its link.
    """
    page.goto('/')
    page.click('.home-f[data-field="specimen"] .home-fpill')
    page.check('.home-f[data-field="specimen"] input[value="cell_line"]')
    page.click('.home-f[data-field="specimen"] .home-fdone')
    assert page.inner_text('.home-f[data-field="specimen"] .home-fpill') == 'Specimen: Cell line'
    assert page.inner_text('#home-go') == 'List samples'
    page.fill('#home-query', 'MYC')
    assert page.inner_text('#home-go') == 'Search'
    query = _home_link(page, lambda: page.press('#home-query', 'Enter'))
    assert query == {'genequery': ['MYC'], 'specimen_kind': ['cell_line']}, query

    page.goto('/')
    page.click('.home-f[data-field="specimen"] .home-fpill')
    page.check('.home-f[data-field="specimen"] input[value="cell_line"]')
    page.click('label[for="home-scope-project_name"]')
    assert 'is-off' in page.get_attribute('#home-filters', 'class')
    page.fill('#home-query', 'CCLE')
    query = _home_link(page, lambda: page.click('#home-go'))
    assert query == {'project_name': ['CCLE'], 'scope': ['project_name']}, query

    # Filters alone list samples.
    page.goto('/')
    page.click('.home-f[data-field="read"] .home-fpill')
    page.check('.home-f[data-field="read"] input[value="long_read"]')
    query = _home_link(page, lambda: page.click('#home-go'))
    assert query == {'assay_read_type': ['long_read']}, query

    # Nothing set goes nowhere.
    page.goto('/')
    page.click('#home-go')
    assert urlparse(page.url).path == '/'


@pytest.mark.browser
def test_a_cohort_picked_on_home_opens_its_projects_on_the_advanced_page(page):
    """
    The Cohort scope lists matching projects as the text is typed, headed by
    an entry for all of them. A pick, by keyboard or by mouse, opens the
    Advanced search on the projects it names; Enter with no pick lists every
    match.
    """
    reply = {'query': 'tcga', 'more': 0, 'suggestions': [
        {'all': True, 'count': 2, 'query': 'tcga', 'project_ids': ['aaa', 'bbb']},
        {'id': 'aaa', 'name': 'TCGA', 'description': 'Tumours of The Cancer Genome Atlas',
         'restricted': False, 'matched': ['name'], 'project_ids': ['aaa']},
        {'id': 'bbb', 'name': 'Lab samples', 'description': 'Compared with TCGA',
         'restricted': True, 'matched': ['description'], 'project_ids': ['bbb']}]}
    page.route('**/api/cohort-suggest/**', lambda route: route.fulfill(
        status=200, body=json.dumps(reply), content_type='application/json'))

    page.goto('/')
    page.click('label[for="home-scope-project_name"]')
    page.type('#home-query', 'tcga', delay=30)
    page.wait_for_selector('.gene-ac-list:not([hidden]) li')
    entries = page.locator('.gene-ac-list:not([hidden]) li')
    assert entries.count() == 3
    assert 'All 2 projects matching' in entries.nth(0).inner_text()
    assert 'Tumours of The Cancer Genome Atlas' in entries.nth(1).inner_text()
    third = entries.nth(2).inner_text()
    assert 'private' in third and 'Matched in its description' in third

    def pressed():
        page.press('#home-query', 'ArrowDown')
        page.press('#home-query', 'Enter')
    assert _home_link(page, pressed) == {'project_id': ['aaa', 'bbb']}

    page.goto('/')
    page.click('label[for="home-scope-project_name"]')
    page.type('#home-query', 'tcga', delay=30)
    page.wait_for_selector('.gene-ac-list:not([hidden]) li')
    assert _home_link(page, lambda: entries.nth(2).click()) == {'project_id': ['bbb']}

    page.goto('/')
    page.click('label[for="home-scope-project_name"]')
    page.fill('#home-query', 'tcga')
    assert _home_link(page, lambda: page.press('#home-query', 'Enter')) == {'project_name': ['tcga'], 'scope': ['project_name']}


@pytest.mark.browser
def test_a_cohort_search_matching_nothing_says_so(page):
    """
    With no match the Cohort list opens on one line saying so, which no arrow
    key selects; Enter still submits the search.
    """
    page.route('**/api/cohort-suggest/**', lambda route: route.fulfill(
        status=200, body=json.dumps({'query': 'pcaw', 'more': 0, 'suggestions': []}),
        content_type='application/json'))
    page.goto('/')
    page.click('label[for="home-scope-project_name"]')
    page.type('#home-query', 'pcaw', delay=30)
    page.wait_for_selector('.gene-ac-list:not([hidden]) li.gene-ac-empty')
    assert page.inner_text('.gene-ac-list:not([hidden]) li.gene-ac-empty') == 'No cohort matches \u201cpcaw\u201d'
    page.press('#home-query', 'ArrowDown')
    assert page.get_attribute('#home-query', 'aria-activedescendant') is None
    assert _home_link(page, lambda: page.press('#home-query', 'Enter')) == {'project_name': ['pcaw'], 'scope': ['project_name']}


@pytest.mark.browser
def test_typed_text_is_suggested_for_again_after_a_scope_change_or_refocus(page):
    """
    Text typed under the wrong scope is suggested for under the right one as
    soon as it is picked, and text left in the box gets its list back when
    the box is clicked again, without typing more. Each list on the box has
    an id of its own, and the box names the open one.
    """
    reply = {'query': 'tcga', 'more': 0, 'suggestions': [
        {'id': 'aaa', 'name': 'TCGA', 'description': 'Tumours', 'restricted': False,
         'matched': ['name'], 'project_ids': ['aaa']}]}
    page.route('**/api/cohort-suggest/**', lambda route: route.fulfill(
        status=200, body=json.dumps(reply), content_type='application/json'))
    page.goto('/')
    ids = page.eval_on_selector_all('.gene-ac-list', 'lists => lists.map(l => l.id)')
    assert len(ids) == len(set(ids)) >= 3, ids
    page.click('label[for="home-scope-metadata_sample_name"]')
    page.type('#home-query', 'tcga', delay=30)
    page.click('label[for="home-scope-project_name"]')
    page.wait_for_selector('.gene-ac-list:not([hidden]) .cohort-ac-name', timeout=5_000)
    open_list = page.locator('.gene-ac-list:not([hidden])')
    assert open_list.count() == 1 and 'TCGA' in open_list.inner_text()
    assert page.get_attribute('#home-query', 'aria-controls') == open_list.get_attribute('id')

    page.eval_on_selector('#home-query', 'box => box.blur()')   # clicked away
    page.wait_for_function("!document.querySelector('.gene-ac-list:not([hidden])')")
    page.click('#home-query')
    page.wait_for_selector('.gene-ac-list:not([hidden]) .cohort-ac-name', timeout=5_000)
    assert page.input_value('#home-query') == 'tcga'


@pytest.mark.browser
def test_a_cancer_type_picked_on_home_is_searched_by_its_code(page):
    """
    The Cancer type scope lists OncoTree types as the text is typed; a type
    picked from the list is searched by its code, with the other filters, and
    the Cancer type pill (the same filter) steps aside. Typing more drops the pick.
    """
    page.goto('/')
    page.click('label[for="home-scope-cancer_type_text"]')
    assert page.inner_text('#home-go') == 'List samples'
    assert not page.is_visible('.home-f[data-field="cancer"]')
    page.locator('#home-query').type('osteosarcoma', delay=20)
    entry = page.locator('.gene-ac-list:not([hidden]) .gene-ac-item', has_text='(OS)').first
    if not entry.count():
        entry = page.locator('.gene-ac-list:not([hidden]) .gene-ac-item', has_text='Osteosarcoma').first
    entry.wait_for(timeout=10_000)
    entry.dispatch_event('mousedown')
    assert page.input_value('#home-query') == 'Osteosarcoma'
    page.click('.home-f[data-field="disease"] .home-fpill')
    page.check('.home-f[data-field="disease"] input[value="primary"]')
    query = _home_link(page, lambda: page.click('#home-go'))
    assert query == {'oncotree': ['OS'], 'disease_state': ['primary']}, query

    page.goto('/')
    page.click('label[for="home-scope-cancer_type_text"]')
    page.locator('#home-query').type('osteosarcoma', delay=20)
    page.locator('.gene-ac-list:not([hidden]) .gene-ac-item').first.wait_for(timeout=10_000)
    page.locator('.gene-ac-list:not([hidden]) .gene-ac-item').first.dispatch_event('mousedown')
    page.locator('#home-query').type(' x')
    query = _home_link(page, lambda: page.click('#home-go'))
    assert list(query) == ['cancer_type_text'], query


@pytest.mark.browser
def test_the_cancer_types_figure_puts_a_tissue_in_the_box(page):
    """The header's Cancer types figure opens every tissue with public samples; a bar fills the box, and the link searches it."""
    page.goto('/')
    if not page.locator('.home-ct-open').count():
        pytest.skip('No public samples with a cancer type in this database')
    page.click('.home-ct-open')
    bar = page.locator('#home-ct-overlay .home-ct-bar').first
    code, name = bar.get_attribute('data-value'), bar.get_attribute('data-name')
    bar.click()
    assert page.locator('#home-ct-overlay').is_hidden()
    assert page.is_checked('#home-scope-cancer_type_text')
    assert page.input_value('#home-query') == name
    query = _home_link(page, lambda: page.click('#home-go'))
    assert query == {'oncotree': [code]}, query


@pytest.mark.browser
def test_the_project_filter_finds_a_gene_under_another_name(page):
    """
    A name the project's rows don't hold is resolved: the hg19 rows say
    C17orf37, and a filter for MIEN1 (its hg38 name) finds the same samples.
    """
    from caper.utils import collection_handle
    doc = collection_handle.find_one({
        'private': {'$in': [False, 'public']}, 'delete': False, 'current': True,
        'reference_genome': {'$in': ['hg19', 'GRCh37']}, 'FINISHED?': True,
    })
    if not doc:
        pytest.skip('No public hg19 project in the database')
    linkid = str(doc.get('linkid') or doc['_id'])
    page.goto(f'/project/{linkid}')
    page.wait_for_selector('#samples-table-wrap.is-ready', timeout=60_000)
    box = page.locator('#sample-filter-input')
    box.fill('C17orf37')
    page.wait_for_timeout(500)
    by_own_name = page.locator('#myTable1_info').inner_text()
    if 'No samples' in by_own_name:
        pytest.skip('This project has no C17orf37 sample')
    box.fill('MIEN1')
    page.wait_for_function(
        "document.querySelector('#sample-gene-note').textContent.includes('called C17orf37 here')",
        timeout=10_000)
    assert page.locator('#myTable1_info').inner_text() == by_own_name


@pytest.mark.browser
def test_public_project_page_renders(page, public_project_id):
    """
    A public project page must render the sample DataTable (#myTable1)
    with at least one sample row and show the three download buttons.
    """
    page.goto(f'/project/{public_project_id}')
    page.wait_for_selector('#myTable1', timeout=20_000)

    assert page.locator('#myTable1').is_visible(), \
        "Sample table (#myTable1) not visible on project page"
    sample_rows = page.locator('#myTable1 tbody tr')
    assert sample_rows.count() > 0, \
        "Project page must show at least one sample row in #myTable1"

    # All three download buttons should be present
    assert page.get_by_text('Download Project').count() > 0, \
        "Download Project button missing"
    assert page.get_by_text('Download Summary').count() > 0, \
        "Download Summary button missing"
    assert page.get_by_text('Download Metadata').count() > 0, \
        "Download Metadata button missing"


@pytest.mark.browser
def test_the_sample_page_shows_its_metadata_in_one_overlay(page, public_project_id):
    """
    The sample header is the project page's, at a sample's scale: the name
    under a "Sample" label, then the build and the project. Both metadata
    views, standardized and as uploaded, are in one overlay.
    """
    page.goto(f'/project/{public_project_id}')
    page.wait_for_selector('#myTable1 tbody a[href*="/sample/"]', timeout=20_000)
    page.goto(page.locator('#myTable1 tbody a[href*="/sample/"]').first.get_attribute('href'))
    assert page.locator('.sh-eyebrow').inner_text().strip().lower() == 'sample'
    assert page.locator('.sh-meta .sh-ref').is_visible()
    assert page.locator('.sh-meta a[href^="/project/"]').count() == 1
    overlay = page.locator('#sampleMetadataModal')
    assert not overlay.is_visible()
    page.get_by_role('button', name='View Metadata').click()
    overlay.locator('.sm-h').first.wait_for(state='visible', timeout=5_000)
    headings = ' '.join(overlay.locator('.sm-h').all_inner_texts())
    assert 'Standardized' in headings or 'As uploaded' in headings, headings
    overlay.locator('button.close').click()
    overlay.wait_for(state='hidden', timeout=5_000)


@pytest.mark.browser
def test_private_project_redirects_to_login(page, private_project_id):
    """
    Visiting a private project page without an authenticated session must
    redirect to the login page (URL contains 'login' or the login form is visible).
    """
    page.goto(f'/project/{private_project_id}')
    page.wait_for_load_state('domcontentloaded')

    final_url = page.url
    has_login_form = page.locator('#id_login, #id_password').count() > 0
    url_has_login = 'login' in final_url.lower()

    assert url_has_login or has_login_form, \
        f"Expected redirect to login for private project, ended at {final_url!r}"


@pytest.mark.browser
def test_create_project_page_requires_login(page):
    """
    An unauthenticated visitor to /create-project/ is sent to the sign-in
    page, and back after; not shown a 500 error.  (This passed before by
    finding any submit button, which the header's search pop-up supplied on
    every page.)
    """
    page.goto('/create-project/')
    page.wait_for_load_state('domcontentloaded')

    final_url = page.url
    assert 'login' in final_url.lower() and 'next=/create-project/' in final_url.replace('%2F', '/'), \
        f"Expected login redirect for /create-project/, ended at {final_url!r}"
    assert page.locator('#id_login').count() == 1, "No sign-in form on the page it was sent to"
    assert '500' not in page.title(), \
        "create-project caused a 500 error"


@pytest.mark.browser
def test_authenticated_user_sees_create_form(authenticated_page):
    """
    An authenticated user must see the file upload form on /create-project/,
    not a login redirect.  The create button starts disabled (no file chosen).
    """
    authenticated_page.goto('/create-project/')
    authenticated_page.wait_for_selector('#upload-form', timeout=10_000)

    assert authenticated_page.locator('#upload-form').is_visible(), \
        "Upload form (#upload-form) not visible for authenticated user"
    assert authenticated_page.locator('#fileuploadfield').is_visible(), \
        "File input (#fileuploadfield) not visible"

    create_btn = authenticated_page.locator('#createProjectBtn')
    assert create_btn.is_visible(), \
        "Create project button (#createProjectBtn) not visible"
    assert create_btn.is_disabled(), \
        "Create button should be disabled before a file is selected"


@pytest.mark.browser
def test_login_page_renders(page):
    """
    The login page must render both the email/password form and the
    OAuth provider buttons (Google, Globus).
    """
    page.goto('/accounts/login/')
    page.wait_for_load_state('domcontentloaded')

    assert page.locator('#id_login').is_visible(), \
        "Login email field (#id_login) not visible"
    assert page.locator('#id_password').is_visible(), \
        "Password field (#id_password) not visible"
    # OAuth provider buttons — template renders provider.name ("Google", "Globus"),
    # not the full "Login via Google" phrase.  Providers require database SocialApp
    # entries so we do a soft check: skip (not fail) if none are configured.
    has_oauth = (
        page.get_by_text('Google').count() > 0 or
        page.get_by_text('Globus').count() > 0
    )
    if not has_oauth:
        pytest.skip(
            "No OAuth providers (Google/Globus) found on login page — "
            "SocialApp entries may not be configured in this environment"
        )


@pytest.mark.browser
def test_email_password_login_form_works(page, base_url):
    """
    Submitting the login form with valid credentials must redirect away from
    the login page, confirming the form actually authenticates the user.

    allauth 0.51 defaults ACCOUNT_AUTHENTICATION_METHOD to 'username', so this
    test fills #id_login with the username (not the email).  If the project ever
    switches to email-only auth, change the fill value to ``email``.
    """
    from django.contrib.auth.models import User

    os.environ['DJANGO_ALLOW_ASYNC_UNSAFE'] = 'true'

    username = 'playwright_login_form_user'
    email    = 'playwright_login_form@test.local'
    password = 'LoginForm!789'

    User.objects.filter(username=username).delete()
    User.objects.create_user(username=username, email=email, password=password)

    try:
        server_url = base_url.rstrip('/')

        # ?next=/ makes allauth redirect to the homepage on success instead of
        # /accounts/profile/, which in turn redirects anonymous users back to
        # the login page (the profile view guards against unauthenticated access).
        page.goto(f'{server_url}/accounts/login/?next=/')
        page.wait_for_load_state('domcontentloaded')

        # allauth 0.51 default: username-based login
        page.locator('#id_login').fill(username)
        page.locator('#id_password').fill(password)
        page.get_by_role('button', name='Sign In').click()

        # Successful login redirects to /  (via the ?next=/ parameter).
        # Use a predicate so we wait for the exact homepage URL, not the login
        # page itself (which also ends with '/' and would fool '**/' immediately).
        homepage = server_url.rstrip('/')
        try:
            from playwright.sync_api import TimeoutError as PlaywrightTimeout
        except ImportError:
            PlaywrightTimeout = Exception  # fallback — will still catch correctly
        try:
            page.wait_for_url(
                lambda url: url.rstrip('/') == homepage,
                timeout=10_000,
            )
        except PlaywrightTimeout:
            pytest.fail(
                "Login form did not redirect to homepage within 10 s — the dev "
                "server may be using a different database from the pytest process "
                "(user created by pytest not found on the server).  "
                "Ensure --base-url points to the server started from this repo."
            )

        assert '500' not in page.title(), "Login caused a 500 error"
        assert 'login' not in page.url.lower(), \
            f"Login form redirected back to login — still at {page.url!r}. " \
            "Check ACCOUNT_AUTHENTICATION_METHOD in settings.py."
    finally:
        try:
            User.objects.filter(username=username).delete()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Download buttons: click each one as a user would, check what arrives, and
# time it.  Asked for after a sample zip froze Chrome on prod 2026-10-16 while
# the server had sent all 33 MB of it -- a server-side test could not have
# told those apart, a browser can.
#
# Writes download counters on the server under test, so point it at a laptop
# or dev, not production.  Target a particular project with
# BROWSER_DOWNLOAD_PROJECT=<id>; the per-download budget is
# BROWSER_DOWNLOAD_BUDGET_S (default 120).  Run with -s to see the timings.
# ---------------------------------------------------------------------------

def _download_target(public_project_id):
    return os.environ.get('BROWSER_DOWNLOAD_PROJECT') or public_project_id


def _check_payload(name, data):
    """What arrived must be the file, not an error or a challenge page."""
    import io
    import json
    import zipfile
    assert data, f'{name}: empty download'
    head = data[:200].lstrip().lower()
    assert not head.startswith((b'<!doctype', b'<html')), \
        f'{name}: an HTML page arrived instead of the file'
    if name.endswith('.zip') or data[:2] == b'PK':
        bad = zipfile.ZipFile(io.BytesIO(data)).testzip()
        assert bad is None, f'{name}: corrupt member {bad}'
    elif name.endswith('.tar.gz') or data[:2] == b'\x1f\x8b':
        import gzip
        gzip.decompress(data)
    elif name.endswith('.json'):
        json.loads(data)


def _timed_download(page, click, label, timings, budget):
    import time
    seen = []
    record = lambda r: seen.append(f'{r.status} {r.url}')
    page.on('response', record)
    t0 = time.perf_counter()
    try:
        with page.expect_download(timeout=budget * 1000) as info:
            click()
        download = info.value
    except Exception as exc:
        pytest.fail(f'{label}: no download within {budget}s ({type(exc).__name__}); '
                    f'page is at {page.url}; last responses: {seen[-5:]}')
    finally:
        page.remove_listener('response', record)
    path = download.path()            # blocks until the file is complete
    elapsed = time.perf_counter() - t0
    assert download.failure() is None, f'{label}: {download.failure()}'
    with open(path, 'rb') as handle:
        data = handle.read()
    _check_payload(download.suggested_filename, data)
    timings.append((label, download.suggested_filename, len(data), elapsed))
    assert elapsed < budget, f'{label}: {elapsed:.1f}s is over the {budget}s budget'


def _timed_inline(page, base_url, link, label, timings, budget):
    """PNG and PDF links are served inline, not as attachments.

    Fetched through the page's own session instead of clicked: headless
    Chromium has no PDF viewer, so a clicked PDF neither stays in the tab nor
    arrives as a download, and its body cannot be read afterwards.  The URL is
    still the one the page links to.
    """
    import time
    href = link.get_attribute('href')
    t0 = time.perf_counter()
    response = page.request.get(base_url.rstrip('/') + href, timeout=budget * 1000)
    body = response.body()
    elapsed = time.perf_counter() - t0
    assert response.status == 200, f'{label}: HTTP {response.status} for {href}'
    ctype = response.headers.get('content-type', '')
    assert ctype.startswith(('image/', 'application/pdf')), f'{label}: {ctype}'
    assert body, f'{label}: empty body'
    timings.append((label, href.rsplit('/', 4)[-4], len(body), elapsed))


def _report(title, timings):
    print(f'\n{title}')
    for label, name, size, elapsed in timings:
        print(f'  {label:<22} {elapsed:7.2f}s {size / 2**20:9.2f} MiB  {name}')


@pytest.mark.browser
@pytest.mark.slow
def test_sample_page_download_buttons(authenticated_page, base_url, public_project_id):
    page = authenticated_page
    budget = float(os.environ.get('BROWSER_DOWNLOAD_BUDGET_S', '120'))
    project = _download_target(public_project_id)
    sample = os.environ.get('BROWSER_DOWNLOAD_SAMPLE')
    if not sample:
        # The first sample with amplicon features, so the per-feature BED, PDF
        # and PNG links are on its page; column 2 of the table is Features.
        page.goto(f'{base_url}/project/{project}')
        page.wait_for_load_state('domcontentloaded')
        sample = page.evaluate("""() => {
            for (const tr of document.querySelectorAll('tbody tr')) {
                const cells = tr.querySelectorAll('td');
                const link = cells[0] && cells[0].querySelector('a[href*="/sample/"]');
                if (link && parseInt(cells[1].textContent, 10) > 0)
                    return link.textContent.trim();
            }
            return null;
        }""")
        assert sample, 'no sample with features on the project page'
    page.goto(f'{base_url}/project/{project}/sample/{sample}')
    page.wait_for_load_state('domcontentloaded')

    timings = []
    _timed_download(page, lambda: page.get_by_role('link', name='Download Sample Data').click(),
                    'sample zip', timings, budget)
    _timed_download(page, lambda: page.get_by_role('link', name='Download Metadata').click(),
                    'sample metadata', timings, budget)
    bed = page.get_by_role('link', name='BED', exact=True).first
    if bed.count():
        _timed_download(page, bed.click, 'feature BED', timings, budget)
    for kind in ('PDF', 'PNG'):
        link = page.get_by_role('link', name=kind, exact=True).first
        if link.count():
            _timed_inline(page, base_url, link, f'feature {kind}', timings, budget)
    _report(f'sample downloads, {page.url}', timings)
    assert len(timings) >= 2


@pytest.mark.browser
@pytest.mark.slow
def test_project_page_download_buttons(authenticated_page, base_url, public_project_id):
    page = authenticated_page
    budget = float(os.environ.get('BROWSER_DOWNLOAD_BUDGET_S', '120'))
    project = _download_target(public_project_id)
    page.goto(f'{base_url}/project/{project}')
    page.wait_for_load_state('domcontentloaded')

    timings = []
    for handler, label in (('downloadSummaryTable', 'project summary'),
                           ('downloadMetadata', 'project metadata'),
                           ('downloadAndReload', 'project archive')):
        button = page.locator(f'[onclick^="{handler}("]').first
        assert button.count(), f'no {label} button'
        _timed_download(page, button.click, label, timings, budget)
    _report(f'project downloads, {page.url}', timings)


@pytest.mark.browser
def test_a_gene_name_opens_what_it_is_and_where_to_read_more(page):
    page.goto('/search_results/?gene=MYC')
    names = page.locator('.gene-name').filter(visible=True)
    if not names.count():
        pytest.skip('No amplified MYC in the database')
    # No search link per gene until one is opened, for crawlers to follow.
    assert page.locator('a[href*="/search_results/?gene="]').count() == 0
    # Resting the mouse on a name loads it; the click then asks for nothing.
    asked = []
    page.on('request', lambda r: asked.append(r.url) if '/api/gene-info/' in r.url else None)
    with page.expect_response('**/api/gene-info/**'):
        names.first.hover()
    names.first.click()
    popover = page.locator('.gene-pop')
    popover.locator('.gene-pop-search').wait_for()
    assert len(asked) == 1
    assert popover.locator('.gene-pop-symbol').inner_text() == names.first.inner_text()
    assert '/search_results/?gene=' in popover.locator('.gene-pop-search').get_attribute('href')
    page.keyboard.press('Escape')
    assert popover.count() == 0
