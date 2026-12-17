import os
import sys
from django.utils.translation import gettext_lazy as _
import logging
default_log_level_name = os.getenv("DEFAULT_LOG_LEVEL", "INFO").upper()
caper_log_level_name = os.getenv("CAPER_LOG_LEVEL", "DEBUG").upper()

try:
    default_log_level = getattr(logging, default_log_level_name)
except AttributeError:
    print(f"Warning: Invalid default log level '{default_log_level_name}' specified. Defaulting to INFO.")
    default_log_level = logging.INFO

logging.basicConfig(format='%(asctime)s %(levelname)-8s %(message)s',
                    level=default_log_level, datefmt='%Y-%m-%d %H:%M:%S')

try:
    caper_log_level = getattr(logging, caper_log_level_name)
except AttributeError:
    print(f"Warning: Invalid caper log level '{caper_log_level_name}' specified. Defaulting to DEBUG.")
    caper_log_level = logging.DEBUG

logger = logging.getLogger(__name__) 
logger.setLevel(caper_log_level)

######################
# MEZZANINE SETTINGS #
######################

# The following settings are already defined with default values in
# the ``defaults.py`` module within each of Mezzanine's apps, but are
# common enough to be put here, commented out, for conveniently
# overriding. Please consult the settings documentation for a full list
# of settings Mezzanine implements:
# http://mezzanine.jupo.org/docs/configuration.html#default-settings

# Controls the ordering and grouping of the admin menu.
#
# ADMIN_MENU_ORDER = (
#     ("Content", ("pages.Page", "blog.BlogPost",
#        "generic.ThreadedComment", (_("Media Library"), "media-library"),)),
#     ("Site", ("sites.Site", "redirects.Redirect", "conf.Setting")),
#     ("Users", ("auth.User", "auth.Group",)),
# )

# A three item sequence, each containing a sequence of template tags
# used to render the admin dashboard.
#
# DASHBOARD_TAGS = (
#     ("blog_tags.quick_blog", "mezzanine_tags.app_list"),
#     ("comment_tags.recent_comments",),
#     ("mezzanine_tags.recent_actions",),
# )

# A sequence of templates used by the ``page_menu`` template tag. Each
# item in the sequence is a three item sequence, containing a unique ID
# for the template, a label for the template, and the template path.
# These templates are then available for selection when editing which
# menus a page should appear in. Note that if a menu template is used
# that doesn't appear in this setting, all pages will appear in it.

# PAGE_MENU_TEMPLATES = (
#     (1, _("Top navigation bar"), "pages/menus/dropdown.html"),
#     (2, _("Left-hand tree"), "pages/menus/tree.html"),
#     (3, _("Footer"), "pages/menus/footer.html"),
# )

# A sequence of fields that will be injected into Mezzanine's (or any
# library's) models. Each item in the sequence is a four item sequence.
# The first two items are the dotted path to the model and its field
# name to be added, and the dotted path to the field class to use for
# the field. The third and fourth items are a sequence of positional
# args and a dictionary of keyword args, to use when creating the
# field instance. When specifying the field class, the path
# ``django.models.db.`` can be omitted for regular Django model fields.
#
# EXTRA_MODEL_FIELDS = (
#     (
#         # Dotted path to field.
#         "mezzanine.blog.models.BlogPost.image",
#         # Dotted path to field class.
#         "somelib.fields.ImageField",
#         # Positional args for field class.
#         (_("Image"),),
#         # Keyword args for field class.
#         {"blank": True, "upload_to": "blog"},
#     ),
#     # Example of adding a field to *all* of Mezzanine's content types:
#     (
#         "mezzanine.pages.models.Page.another_field",
#         "IntegerField", # 'django.db.models.' is implied if path is omitted.
#         (_("Another name"),),
#         {"blank": True, "default": 1},
#     ),
# )

# Setting to turn on featured images for blog posts. Defaults to False.
#
# BLOG_USE_FEATURED_IMAGE = True

# If True, the django-modeltranslation will be added to the
# INSTALLED_APPS setting.
USE_MODELTRANSLATION = False

########################
# MAIN DJANGO SETTINGS #
########################

# Hosts/domain names that are valid for this site; required if DEBUG is False
# See https://docs.djangoproject.com/en/dev/ref/settings/#allowed-hosts
ALLOWED_HOSTS = ["localhost", '127.0.0.1','www.ampliconrepository.org', 'ampliconrepository.org','dev.ampliconrepository.org','172.31.29.144','50.19.227.137', 'host.docker.internal', '172.31.85.178','3.92.238.157','172.31.40.50','54.164.111.51', '172.31.39.87','172.31.2.150']

# Add CSRF trusted origins
CSRF_TRUSTED_ORIGINS = ['https://ampliconrepository.org','https://www.ampliconrepository.org','https://dev.ampliconrepository.org', 'http://127.0.0.1:8888/']
# skip intermediate sign-out page
ACCOUNT_LOGOUT_ON_GET = True
# SSL Redirect

SECURE_SSL_REDIRECT_ENVVAR=os.getenv('SECURE_SSL_REDIRECT', default="True")
SECURE_SSL_REDIRECT=(SECURE_SSL_REDIRECT_ENVVAR == 'True')

# Local time zone for this installation. Choices can be found here:
# http://en.wikipedia.org/wiki/List_of_tz_zones_by_name
# although not all choices may be available on all operating systems.
# On Unix systems, a value of None will cause Django to use the same
# timezone as the operating system.
# If running in a Windows environment this must be set to the same as your
# system time zone.
TIME_ZONE = "UTC"

# If you set this to True, Django will use timezone-aware datetimes.
USE_TZ = True

# Language code for this installation. All choices can be found here:
# http://www.i18nguy.com/unicode/language-identifiers.html
LANGUAGE_CODE = "en"

# Supported languages
LANGUAGES = (("en", _("English")),)

# A boolean that turns on/off debug mode. When set to ``True``, stack traces
# are displayed for error pages. Should always be set to ``False`` in
# production. Best set to ``True`` in local_settings.py
DEBUG = False

# Whether a user's session cookie expires when the Web browser is closed.
SESSION_EXPIRE_AT_BROWSER_CLOSE = True

SITE_ID = 1
SITE_TITLE = 'AmpliconRepository'

# Who inherits a publicly reachable project when the only member closes their
# account. Deleting it would break links that may already be in print, so it is
# handed over instead -- see caper/account_deletion.py. Falls back to the
# lowest-numbered staff account if this one does not exist on the deployment.
ORPHANED_PROJECT_OWNER = os.getenv('ORPHANED_PROJECT_OWNER', 'jluebeck')

# If you set this to False, Django will make some optimizations so as not
# to load the internationalization machinery.
USE_I18N = False

AUTHENTICATION_BACKENDS = [
    "mezzanine.core.auth_backends.MezzanineBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
        'OPTIONS': {'min_length': 8},
    },
]

# turn off email authentication when a user registers an account
ACCOUNT_EMAIL_VERIFICATION = 'none'
ACCOUNT_EMAIL_REQUIRED = False

EMAIL_BACKEND = 'caper.email_backend.SSLCompatEmailBackend'
#ACCOUNT_AUTHENTICATED_LOGIN_REDIRECTS = os.environ['ACCOUNT_AUTHENTICATED_LOGIN_REDIRECTS']

EMAIL_HOST = 'smtp.gmail.com' #new
EMAIL_PORT = 587 #new
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', default="")  #new
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', default="")
EMAIL_HOST_USER_SECRET = EMAIL_HOST_USER
EMAIL_USE_TLS = True #new

# Who the site's mail comes from.
#
# The project's own notifications pass EMAIL_HOST_USER_SECRET explicitly, but
# allauth does not: password resets, email confirmations and email-change
# notices are sent by its adapter, which uses DEFAULT_FROM_EMAIL.  That was left
# at Django's default, so every one of them went out as webmaster@localhost --
# an address that fails SPF for this domain, which is how a password reset ends
# up in a spam folder or refused outright.
DEFAULT_FROM_EMAIL = EMAIL_HOST_USER or 'webmaster@localhost'
SERVER_EMAIL = DEFAULT_FROM_EMAIL

# Where a reply to the site's mail, or a question about it, should go.  The
# sending account is not one anybody answers from, so the notifications set
# Reply-To to this address and close with it and the issue tracker
# (caper/email_contact.py).
SITE_CONTACT_EMAIL = os.getenv('SITE_CONTACT_EMAIL', default='jluebeck@ucsd.edu')
SITE_ISSUES_URL = 'https://github.com/AmpliconSuite/AmpliconRepository/issues'
SITE_URL = os.environ.get("SITE_URL", default="http://127.0.0.1:8000/")

SERVER_IDENTIFICATION_BANNER=os.getenv('SERVER_IDENTIFICATION_BANNER', default=None)

# ---------------------------------------------------------------------------
# Development-server landing gate.  See caper/caper/dev_gate.py.
#
# Off unless a deployment turns it on, so production and an ordinary local
# checkout are untouched.  Keyed on this setting rather than on the dev
# hostname: a hostname test cannot be exercised on a laptop, and it would put a
# domain name in the source where a deployment setting belongs.
#
# The passphrase is deliberately not a secret -- it is published in README.md,
# AGENTS.md and the developer wiki.  It keeps wanderers and crawlers out; it is
# not a security boundary, and the dev server holds no sensitive data.
DEV_GATE_ENABLED = (os.getenv('DEV_GATE_ENABLED', default='False') == 'True')
DEV_GATE_PASSPHRASE = os.getenv('DEV_GATE_PASSPHRASE', default='amprepodev')
DEV_GATE_MAX_AGE_SECONDS = int(os.getenv('DEV_GATE_MAX_AGE_SECONDS', default=str(7 * 24 * 3600)))

# Second stage of getting dev out of search results, and OFF until the first
# stage has done its work.  DEV_GATE_ENABLED already stamps
# `X-Robots-Tag: noindex` on every response; a `Disallow: /` now would stop
# Google re-fetching those pages and therefore stop it ever seeing the noindex,
# leaving the indexed URLs in place indefinitely.  Turn this on once a
# `site:dev.ampliconrepository.org` search comes back empty.
DEV_ROBOTS_DISALLOW_ALL = (os.getenv('DEV_ROBOTS_DISALLOW_ALL', default='False') == 'True')

# Serve searches from the feature index rather than by reading every project
# document. Off by default: the index has to be built (manage.py
# rebuild_feature_index) and shown current (--check) before anything reads it,
# and a deployment that turned this on without a built index would report an
# empty site rather than an error. Turn it on only after
# `manage.py compare_search_paths` reports every query identical on that
# deployment's own data.
USE_FEATURE_INDEX_SEARCH = (os.getenv('USE_FEATURE_INDEX_SEARCH', default='False') == 'True')
AGGREGATOR_DEV_PATH=os.getenv('AGGREGATOR_DEV_PATH', default='')

# Insert the dev path as early as possible (settings.py is loaded before any
# AppConfig or views), so AmpliconSuiteAggregator is always resolved from the
# local source tree rather than the pip-installed copy.
if AGGREGATOR_DEV_PATH and AGGREGATOR_DEV_PATH not in sys.path:
    sys.path.insert(0, AGGREGATOR_DEV_PATH)
    logging.debug(f"AGGREGATOR_DEV_PATH inserted into sys.path: {AGGREGATOR_DEV_PATH}")

logging.debug(f"SERVER_IDENTIFICATION_BANNER: {SERVER_IDENTIFICATION_BANNER}")

#ACCOUNT_AUTHENTICATED_LOGIN_REDIRECTS = os.environ['ACCOUNT_AUTHENTICATED_LOGIN_REDIRECTS']

SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY', 'change-me')


# Cache configuration - File-based cache that works across Gunicorn workers
# This allows chart caching and GridFS caching to work properly
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.filebased.FileBasedCache',
        'LOCATION': '/tmp/django_cache',  # Use /tmp for cache storage
        'TIMEOUT': 3600,  # Default timeout: 1 hour
        'OPTIONS': {
            'MAX_ENTRIES': 1000,  # Maximum number of cache entries
        }
    },
    # Separate cache for API rate-limit counters (caper/throttles.py).
    # It is deliberately NOT the 'default' cache: throttling stores one key per
    # client per scope, so sharing 'default' would let a burst of API traffic
    # evict every cached chart and GridFS entry (MAX_ENTRIES is 1000 there), and
    # equally would let ordinary page caching evict throttle counters mid-window.
    #
    # FileBasedCache is used because it is shared across all 9 Gunicorn workers,
    # which LocMemCache is not -- a per-worker cache would make the effective
    # limit a multiple of the configured one, and vary with worker count.
    # The tradeoff: FileBasedCache lists its cache directory on every write, so
    # MAX_ENTRIES is kept modest. 10k distinct clients per window is far above
    # legitimate API traffic, and traffic beyond that is the edge WAF rate
    # rule's job, not this one's.
    'throttle': {
        'BACKEND': 'django.core.cache.backends.filebased.FileBasedCache',
        'LOCATION': '/tmp/django_cache_throttle',
        'TIMEOUT': 3600,  # unused in practice: DRF sets a per-key timeout
        'OPTIONS': {
            'MAX_ENTRIES': 10000,
            'CULL_FREQUENCY': 4,
        }
    },
}

# ── Django REST Framework ───────────────────────────────────────────────────
#
# Only throttling is configured here. Authentication is intentionally left at
# DRF's defaults: the /api/v1/ views authenticate manually (see
# _authenticate_api_request in views_apis.py) so they can return their own JSON
# error bodies, and routing them through DEFAULT_AUTHENTICATION_CLASSES would
# replace those with DRF's stock 401 shape.
#
# NUM_PROXIES is the security-relevant setting here. With it unset, DRF derives
# the throttle identity from the whole X-Forwarded-For chain, which the client
# controls -- anyone could mint unlimited identities by prepending fake entries
# and bypass throttling entirely. The application load balancer *appends* the
# real client IP to XFF, so with exactly one proxy in front (the ALB; there is
# no CloudFront on the app domains) the last entry is the trustworthy one, and
# NUM_PROXIES = 1 makes DRF use it.
REST_FRAMEWORK = {
    'NUM_PROXIES': 1,
    # One error shape for /api/v1/, and only for /api/v1/.  See caper/api_errors.py:
    # the legacy upload endpoints keep the bodies AmpliconSuiteAggregator parses.
    'EXCEPTION_HANDLER': 'caper.api_errors.normalize_api_v1_errors',
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'DEFAULT_THROTTLE_CLASSES': [],  # opt-in per view via throttle_scope
    'DEFAULT_THROTTLE_RATES': {
        # Read endpoints returning metadata.
        'sample_suggest': '120/min',
        'cohort_suggest': '120/min',
        'api_read': '60/min',
        'api_read_auth': '180/min',
        # Archive downloads: heavier per request, and the endpoint crawlers
        # hit hardest.
        'api_download': '20/min',
        'api_download_auth': '60/min',
        # Batch resolve: one request fans out into N project lookups.
        'api_batch': '10/min',
        'api_batch_auth': '30/min',
        # Token create/revoke, from a logged-in browser session.
        'api_token': '10/min',
        # Replacing a project's results: admins only, one archive at a time.
        'api_replace': '10/min',
        'api_replace_auth': '30/min',
    },
}

# ---------------------------------------------------------------------------
# OpenAPI document for /api/v1/  (drf-spectacular)
#
# Served at /api/v1/openapi.json.  That URL is deliberately *inside* the
# /api/v1/ prefix: the WAF's AllowApiV1 rule is keyed on that prefix, so the
# spec is reachable by the same non-browser clients as the endpoints it
# describes.  A spec behind the bot filter would document an API to callers who
# could not then call it.
#
# SERVE_INCLUDE_SCHEMA=False keeps the schema endpoint itself out of the
# document.  PREPROCESSING_HOOKS restricts the document to /api/v1/ -- without
# it the generator would also enumerate the legacy upload endpoints, which are
# not part of the public read API and whose contract is with the aggregator.
# ---------------------------------------------------------------------------
SPECTACULAR_SETTINGS = {
    'TITLE': 'AmpliconRepository API',
    'DESCRIPTION': (
        'Read-only programmatic access to AmpliconRepository: the projects, '
        'their samples, and their result archives.\n\n'
        'Public projects need no authentication. A personal token (Profile -> '
        'Developer API Token) additionally reaches private projects you are a '
        'member of, and raises your rate limits. Send it as '
        '`Authorization: Token <your-token>`.\n\n'
        'Every error response has the shape `{"error": "...", "code": "..."}`. '
        'Branch on `code`, not on the prose in `error`.\n\n'
        'Rate limits are per client. On 429 the response carries a '
        '`Retry-After` header and a `retry_after` field, in seconds.'
    ),
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
    'PREPROCESSING_HOOKS': ['caper.api_schema.only_api_v1'],
    'SCHEMA_PATH_PREFIX': '/api/v1',
    'COMPONENT_SPLIT_REQUEST': True,
    'SORT_OPERATIONS': False,
}

# The numeric mode to set newly-uploaded files to. The value should be
# a mode you'd pass directly to os.chmod.
FILE_UPLOAD_PERMISSIONS = 0o644

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Provider specific settings
GOOGLE_SECRET_KEY = os.environ['GOOGLE_SECRET_KEY']
GLOBUS_SECRET_KEY = os.environ['GLOBUS_SECRET_KEY']
ACCOUNT_DEFAULT_HTTP_PROTOCOL = os.getenv('ACCOUNT_DEFAULT_HTTP_PROTOCOL', default='https')

RECAPTCHA_PRIVATE_KEY = os.environ['RECAPTCHA_PRIVATE_KEY']
RECAPTCHA_PUBLIC_KEY =  os.environ['RECAPTCHA_PUBLIC_KEY']

# How long one solved download challenge is honoured, in seconds.  Set this
# short (e.g. 60) in a dev config.sh to exercise the challenge and its expiry
# without waiting out the production window.  Clamped to [30, 86400] and
# validated in caper/download_gate.py; the challenge page states whatever value
# is actually in force.
DOWNLOAD_PASS_SECONDS = os.getenv('DOWNLOAD_PASS_SECONDS', default='3600')

# add a custom account adaptor to prevent having a username match an email in another user
# account
ACCOUNT_ADAPTER = "caper.utils.CustomAccountAdapter"
SOCIALACCOUNT_ADAPTER = 'caper.utils.SocialAccountAdapter'

SOCIALACCOUNT_EMAIL_REQUIRED=True
SOCIALACCOUNT_PROVIDERS = {
    'google': {
        # For each OAuth based provider, either add a ``SocialApp``
        # (``socialaccount`` app) containing the required client
        # credentials, or list them here:
        'SCOPE': [
            'https://www.googleapis.com/auth/userinfo.profile',
            'https://www.googleapis.com/auth/userinfo.email',
            'profile',
            'email'
        ],
        'AUTH_PARAMS': {'access_type': 'online'},
        'APP': {
            #'client_id': '789453891819-hk9q466oq5ba8i2ur4pk8d0of2f056sc.apps.googleusercontent.com',
            'client_id': '715102420712-3c11l0918iers60ca8eifnnpuihu88sm.apps.googleusercontent.com',
            'secret': GOOGLE_SECRET_KEY,
        }
    },
    'globus': {
        # For each OAuth based provider, either add a ``SocialApp``
        # (``socialaccount`` app) containing the required client
        # credentials, or list them here:
        # Authentication and profile only.  The Globus Transfer scope
        # (urn:globus:auth:scope:transfer.api.globus.org:all) was requested here
        # historically but nothing in the site ever called the Transfer API, so
        # it was dropped: it grants full access to the user's Globus endpoints
        # and collections, which is far more than a login button needs.  Add it
        # back only alongside code that actually performs transfers.
        'SCOPE': [
            'openid',
            'profile',
            'email',
        ],
        'APP': {
            'client_id': '61af67c2-8697-4afd-a5df-2a46a8ef17df',
            'secret': GLOBUS_SECRET_KEY,
        }
    }
}
SOCIAL_AUTH_GOOGLE_OAUTH2_SCOPE = [
    'https://www.googleapis.com/auth/userinfo.email',
    'https://www.googleapis.com/auth/userinfo.profile'
]

ACCOUNT_FORMS = {
    'signup': 'caper.forms.MySignUpForm',
    'reset_password': 'caper.forms.LocalAccountResetPasswordForm',
}

#############
# DATABASES #
#############

DATABASE_ROUTERS = {
    'caper.dbrouters.RunsDBRouter'
}

DATABASES = {
    "default": {
        # Add "postgresql_psycopg2", "mysql", "sqlite3" or "oracle".
        "ENGINE": "django.db.backends.sqlite3",
        # DB name or path to database file if using sqlite3.
        "NAME": "caper.sqlite3",
    }
#     'mongo': {
#         'ENGINE': 'djongo',
#         'NAME': 'caper',
#         'ENFORCE_SCHEMA': False
#     }
}

# Formatting of numeric content on site (add commas in thousands places)
USE_THOUSAND_SEPARATOR = True

#########
# PATHS #
#########

# Full filesystem path to the project.
PROJECT_APP_PATH = os.path.dirname(os.path.abspath(__file__))
PROJECT_APP = os.path.basename(PROJECT_APP_PATH)
PROJECT_ROOT = BASE_DIR = os.path.dirname(PROJECT_APP_PATH)

# Every cache key will get prefixed with this value - here we set it to
# the name of the directory the project is in to try and use something
# project specific.
CACHE_MIDDLEWARE_KEY_PREFIX = PROJECT_APP


USE_S3 = os.getenv('S3_STATIC_FILES') == 'TRUE'
logging.debug(f"=============================  USE_S3: {USE_S3}")
if USE_S3:
    # s3 static settings
    # URL prefix for static files.
    # Example: "http://media.lawrence.com/static/"

    # issue 331, make sure dev/prod don't use the same static files. Have it default to the current shared location 
    # of https://amprepobucket.s3.amazonaws.com/static/ but move them now to be set based on the AMPLICON_ENV as 
    # defined in config.sh so like this https://amprepobucket.s3.amazonaws.com/dev/static/
    AMPLICON_ENV = os.getenv('AMPLICON_ENV', default='')
    S3_DEFAULT_STATIC_PATH = f"{AMPLICON_ENV}/static/"
    # it has to end with a '/' so lets make sure it does
    S3_STATIC_PATH = f"{os.getenv('S3_STATIC_PATH', default=S3_DEFAULT_STATIC_PATH).rstrip('/')}/"


    STATIC_URL = f"https://amprepobucket.s3.amazonaws.com/{S3_STATIC_PATH}"
    
    logging.debug(f"=============================  STATIC_URL: {STATIC_URL}")
    # Absolute path to the directory static files should be collected to.
    # Don't put anything in this directory yourself; store your static files
    # in apps' "static/" subdirectories and in STATICFILES_DIRS.
    # Example: "/home/media/media.lawrence.com/static/"
    #STATIC_ROOT = os.path.join(PROJECT_ROOT, STATIC_URL.strip("/"))
    STATIC_ROOT = "/srv/static"
else:
    STATIC_URL = '/static/'
    STATIC_ROOT = os.path.join(PROJECT_ROOT, STATIC_URL.strip("/"))





# URL that handles the media served from MEDIA_ROOT. Make sure to use a
# trailing slash.
# Examples: "http://media.lawrence.com/media/", "http://example.com/media/"
MEDIA_URL = "/tmp/"

# Absolute filesystem path to the directory that will hold user-uploaded files.
# Example: "/home/media/media.lawrence.com/media/"
MEDIA_ROOT = os.path.join(PROJECT_ROOT, MEDIA_URL.strip("/"))

# Package/module name to import the root urlpatterns from for the project.
ROOT_URLCONF = "%s.urls" % PROJECT_APP

# config for uploading/downloading files directly to S3

USE_S3_DOWNLOADS = os.getenv('S3_FILE_DOWNLOADS') == 'TRUE'
if USE_S3_DOWNLOADS:
    # config for BOTO, bucket etc here but not credentials
    if os.getenv("AWS_PROFILE_NAME") is not None:
        AWS_PROFILE_NAME=os.getenv("AWS_PROFILE_NAME")
    else:
        AWS_PROFILE_NAME = 'default'

    # assume UUIDs are unique across servers so we can all use the same bucket
    S3_DOWNLOADS_BUCKET='amprepo-private'
    _raw_bucket_path = os.getenv('S3_DOWNLOADS_BUCKET_PATH', default="")
    S3_DOWNLOADS_BUCKET_PATH = (_raw_bucket_path.rstrip('/') + '/') if _raw_bucket_path else ""



TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [os.path.join(PROJECT_ROOT, "templates")],
        # "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "django.template.context_processors.debug",
                "django.template.context_processors.i18n",
                "django.template.context_processors.static",
                "django.template.context_processors.media",
                "django.template.context_processors.request",
                "django.template.context_processors.tz",
                "mezzanine.conf.context_processors.settings",
                "mezzanine.pages.context_processors.page",
                # 'caper.context_processors.get_files'
                "caper.context_processor.context_processor",
                "caper.context_processor.server_identification_banner",
                "caper.context_processor.shutdown_mode",
                "caper.context_processor.ops_lock_notice",
                "caper.context_processor.registration_mode",
                # <link rel="canonical"> on every page; see caper/canonical.py.
                "caper.canonical.canonical_url_context",

            ],
            "loaders": [
                "mezzanine.template.loaders.host_themes.Loader",
                "django.template.loaders.filesystem.Loader",
                "django.template.loaders.app_directories.Loader",
            ],
        },
    },
]

################
# APPLICATIONS #
################

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.redirects",
    "django.contrib.sessions",
    "django.contrib.sites",
    "django.contrib.sitemaps",
    "django.contrib.messages",
    "django_recaptcha",
    # "django_extensions",
    # "sslserver",
    "django.contrib.staticfiles",
    'crispy_forms',
    'bootstrap4',
    "mezzanine.boot",
    "mezzanine.conf",
    "mezzanine.core",
    "mezzanine.generic",
    "mezzanine.pages",
    "mezzanine.forms",
    "mezzanine.galleries",
    "caper.apps.CaperConfig",
    # "mezzanine.twitter",
    # 'mezzanine.accounts',
    'allauth',
    'allauth.account',
    'allauth.socialaccount',
    'allauth.socialaccount.providers.globus',
    'allauth.socialaccount.providers.google',
    'rest_framework',
    'rest_framework.authtoken',
    # Generates the OpenAPI document served at /api/v1/openapi.json.  Schema
    # generation only -- it adds no middleware, no models and no runtime cost
    # to any other request.
    'drf_spectacular',
    ]

CRISPY_TEMPLATE_PACK = 'bootstrap4'
# List of middleware classes to use. Order is important; in the request phase,
# these middleware classes will be applied in the order given, and in the
# response phase the middleware will be applied in reverse order.
MIDDLEWARE = (
    # First on purpose: the health check must not touch sessions, the DB or a
    # template, and a request the load shedder is about to reject should not
    # cost a worker any of that work either.  See caper/middleware.py.
    "caper.middleware.HealthCheckMiddleware",
    # Third-party to this pair but the same reasoning: a visitor the dev gate is
    # about to turn away should not cost a session read, a MongoDB query or a
    # template context processor.  No-op unless DEV_GATE_ENABLED is set, which
    # only the dev server does.  See caper/dev_gate.py.
    "caper.dev_gate.DevGateMiddleware",
    "caper.middleware.LoadShedMiddleware",
    # Above UpdateCacheMiddleware on purpose: response middleware runs bottom-up,
    # so listing gzip here means the cache stores the *uncompressed* body and
    # compression happens last -- otherwise clients that did not send
    # Accept-Encoding could be served compressed bytes from the cache.  Sample
    # pages are ~75% inline JSON and compress ~5x.
    "django.middleware.gzip.GZipMiddleware",
    "mezzanine.core.middleware.UpdateCacheMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    # Uncomment if using internationalisation or localisation
    # 'django.middleware.locale.LocaleMiddleware',
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    # Below MessageMiddleware so a refused browser POST can carry its message
    # back to the page.  Reads the flag only for POSTs to the routes it guards.
    # See caper/shutdown_guard.py.
    "caper.shutdown_guard.ShutdownUploadGuardMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "mezzanine.core.request.CurrentRequestMiddleware",
    "mezzanine.core.middleware.RedirectFallbackMiddleware",
    "mezzanine.core.middleware.AdminLoginInterfaceSelectorMiddleware",
    "mezzanine.core.middleware.SitePermissionMiddleware",
    "mezzanine.pages.middleware.PageMiddleware",
    "mezzanine.core.middleware.FetchFromCacheMiddleware",
)

# Store these package names here as they may change in the future since
# at the moment we are using custom forks of them.
PACKAGE_NAME_FILEBROWSER = "filebrowser_safe"
PACKAGE_NAME_GRAPPELLI = "grappelli_safe"

#########################
# OPTIONAL APPLICATIONS #
#########################

# These will be added to ``INSTALLED_APPS``, only if available.
OPTIONAL_APPS = (
    "debug_toolbar",
    "django_extensions",
    "compressor",
    PACKAGE_NAME_FILEBROWSER,
    PACKAGE_NAME_GRAPPELLI,
)

##################
# LOCAL SETTINGS #
##################

# Allow any settings to be defined in local_settings.py which should be
# ignored in your version control system allowing for settings to be
# defined per machine.

# Instead of doing "from .local_settings import *", we use exec so that
# local_settings has full access to everything defined in this module.
# Also force into sys.modules so it's visible to Django's autoreload.

f = os.path.join(PROJECT_APP_PATH, "local_settings.py")
if os.path.exists(f):
    import sys
    import importlib.util

    module_name = "%s.local_settings" % PROJECT_APP

    # Load the module from file
    spec = importlib.util.spec_from_file_location(module_name, f)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)

PROJECT_DATA_URL='/project_data/'
PROJECT_DATA_ROOT=os.path.join(BASE_DIR,'project_data')

ACCOUNT_FORMS = {
    'signup': 'caper.forms.MySignUpForm',
    'reset_password': 'caper.forms.LocalAccountResetPasswordForm',
}
SOCIALACCOUNT_FORMS =  {'signup': 'caper.forms.MySocialSignUpForm'}
SOCIALACCOUNT_LOGIN_ON_GET = True

####################
# DYNAMIC SETTINGS #
####################

# set_dynamic_settings() will rewrite globals based on what has been defined so far, in
# order to provide some better defaults where applicable.
try:
    from mezzanine.utils.conf import set_dynamic_settings
except ImportError:
    pass
else:
    set_dynamic_settings(globals())

DATA_UPLOAD_MAX_MEMORY_SIZE = 524288000

# Django refuses a request carrying more form fields than this, with a 400,
# before any view runs -- parsing cost grows with the field count, so one
# request with a million of them is a cheap way to spend server CPU.  The
# default is 1000.  This was set to None -- the check disabled entirely -- in
# 2023 alongside the 500 MB body limit above, for the upload API; a tarball
# upload needs the larger body but is a single field, so losing the field
# guard looks like collateral rather than intent.
#
# Measured on dev 2026-09-06: unauthenticated, with a CSRF token obtained by one
# GET, a POST of 200,000 fields (1.9 MB) was accepted and cost 1.45 s of server
# time; 50,000 fields cost 0.71 s.  Django's default would have rejected each in
# about a millisecond.  Nothing in production is doing this -- a sample of 120
# ALB log files from 2026-09-05 (16,541 requests) held 20 POSTs, none with a
# body over 100 KB -- so this closes a latent hazard, not an active one.
#
# The bound has to clear the largest honest submission, which is a "Select All"
# batch sample download: one field per selected sample, and the unfiltered gene
# search offers 16,950 of them (production, 2026-09-06).  50,000 leaves room for
# that corpus to grow severalfold before anyone notices a limit.
DATA_UPLOAD_MAX_NUMBER_FIELDS = 50000

###########################
# version info for footer #
###########################

SERVER_VERSION = "unversioned"
# Anchored to this file, not the working directory: tests run from the repo root,
# the containers from /srv/caper, and both must read caper/version.txt (the file
# the release workflow rewrites).
with open(os.path.join(BASE_DIR, "version.txt"), 'r') as version_file:
    comment_char = "#"
    sep = "="
    for line in version_file:
        l = line.strip()
        if l and not l.startswith(comment_char):
            key_value = l.split(sep)
            key = key_value[0].strip()
            value = sep.join(key_value[1:]).strip().strip('"')
            if "version" == key.lower():
                SERVER_VERSION = value
                break
