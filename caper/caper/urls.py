from django.conf.urls.i18n import i18n_patterns
from django.contrib import admin
from django.urls import include, path, re_path
from django.views.static import serve as serve_static
from django.views.generic import TemplateView
from django.views.i18n import set_language
import mezzanine
from mezzanine.conf import settings
from . import account_views, views
from .views_apis import SampleSuggestView, CohortSuggestView
from .sitemaps import HttpsDisplayableSitemap
from django.contrib.sitemaps.views import sitemap as sitemap_view
from django.conf.urls.static import static
from django.shortcuts import render, redirect


from rest_framework import routers

# Uncomment to use blog as home page. See also urlpatterns section below.
# from mezzanine.blog import views as blog_views

admin.autodiscover()


# Add the urlpatterns for any custom Django applications here.
# You can also change the ``home`` view to add your own functionality
# to the project's homepage.

urlpatterns = i18n_patterns(
    # Change the admin prefix here to use an alternate URL for the
    # admin interface, which would be marginally more secure.
    
    # Sends the admin's own login form to allauth's, so that every password
    # login gets allauth's failed-login limit. Must come before the include.
    path("admin/login/", account_views.admin_login, name="admin_login_redirect"),
    path("admin/", include(admin.site.urls)),
)


if settings.USE_MODELTRANSLATION:
    urlpatterns += [
        path("i18n", set_language, name="set_language"),
    ]

urlpatterns += [
    # path('single-run/', views.single_run, name='single-run'),
    path('', views.index, name='index'),
    # path('runs/', views.run_list, name='run_list'),
    path('coamplification-graph/visualizer/<gene_name>/', views.fetch_graph, name='fetch_graph'),
    path('coamplification-graph/', views.coamplification_graph, name='coamplification_graph'),
    path('coamplification-graph/visualizer/', views.visualizer, name='visualizer'),
    path('coamplification-graph/overview/', views.coamp_overview, name='coamp_overview'),
    path('coamplification-graph/build-status/', views.coamp_build_status, name='coamp_build_status'),
    path('coamplification-graph/download-edges/', views.download_coamp_edges, name='download_coamp_edges'),
    path('create-project/', views.create_project, name='create_project'),
    path('create-empty-project/', views.create_empty_project, name='create_empty_project'),

    path(
        'accounts/password/change/',
        account_views.password_change,
        name='account_change_password',
    ),
    path(
        'accounts/password/set/',
        account_views.password_set_unavailable,
        name='account_set_password',
    ),
    path('accounts/', include('allauth.urls')),
    path("accounts/profile/", views.profile, name="profile"),
    path("accounts/settings/", views.user_settings, name="user_settings"),
    path("accounts/delete/", views.delete_account, name="delete_account"),
    path("profile-update-notification-preferences/", views.update_notification_preferences , name="profile-update-notification-preferences"),
    path("accounts/login/", views.login, name="login"),
    path("project/<project_name>", views.project_page, name="project_page"),

    # Human-verification challenge for the gated download routes.  Must resolve
    # by the name 'download_verify' -- download_gate.py reverses it.
    path("downloads/verify", views.download_verify, name="download_verify"),

    path("project/<project_name>/download", views.project_download, name="project_download"),
    path("project/<project_name>/download_summary", views.project_summary_download, name="project_summary_download"),
    path("project/<project_name>/download_metadata", views.project_metadata_download, name="project_metadata_download"),
    path("project/<project_name>/download_metadata/", views.project_metadata_download, name="project_metadata_download_slash"),
    path("project/<project_name>/download_sheet", views.project_sheet_download, name="project_sheet_download"),
    path("project/<project_name>/delete", views.delete_whole_project, name="project_delete"),
    path("project/<project_name>/delete_version/<version_id>", views.delete_project_version, name="delete_project_version"),
    path("project/<project_name>/publication_tag/<version_id>", views.tag_publication_version, name="tag_publication_version"),
    path("project/<project_name>/regenerate_project_key", views.regenerate_project_key, name="regenerate_project_key"),
    path("project/<project_name>/toggle_subscription", views.toggle_project_subscription, name="toggle_project_subscription"),

    path("project/<project_name>/sample/<sample_name>", views.sample_page, name="sample_page"),
    path("project/<project_name>/sample/<sample_name>/download", views.sample_download, name="sample_download"),
    path("project/<project_name>/sample/<sample_name>/download_metadata", views.sample_metadata_download, name="sample_metadata_download"),
    path("project/<project_name>/sample/<sample_name>/feature/<feature_name>", views.feature_page, name="feature_page"),
    path("project/<project_name>/sample/<sample_name>/feature/<feature_name>/download/<feature_id>", views.feature_download, name="feature_download"),
    path("project/<project_name>/sample/<sample_name>/unknown_amp_mode/download/<file_id>", views.unknown_feature_download, name="unknown_feature_download"),
    path("project/<project_name>/sample/<sample_name>/feature/<feature_name>/download/png/<feature_id>", views.png_download, name="pdf_download"),
    path("project/<project_name>/sample/<sample_name>/feature/<feature_name>/download/pdf/<feature_id>", views.pdf_download, name="pdf_download"),
    path("project/<project_name>/edit", views.edit_project_page, name="edit_project_page"),
    path('gene-search/', views.gene_search_page, name='gene_search_page'),
    path("batch-sample-download/", views.batch_sample_download, name="batch_sample_download"),
    # path('gene-search/download', views.gene_search_download, name='gene_search_download'),
    # path('class-search/', views.class_search_page, name='class_search_page'),
    # Static prose, so they are TemplateViews rather than functions in views.py.
    # CommonMiddleware's APPEND_SLASH redirects /privacy and /terms here, so the
    # slashless forms people type by hand resolve too.
    path('privacy/', TemplateView.as_view(template_name='pages/privacy.html'), name='privacy'),
    path('terms/', TemplateView.as_view(template_name='pages/terms.html'), name='terms'),

    path('admin-featured-projects/', views.admin_featured_projects, name='admin_featured_projects'),
    path('admin-all-projects/', views.admin_all_projects, name='admin_all_projects'),
    path('admin-stats/', views.admin_stats, name='admin_stats'),
    path('admin-stats/download/user/',views.user_stats_download,name="user_stats_download"),
    path('admin-stats/download/project/',views.project_stats_download,name="project_stats_download"),
    path('admin-stats/site_statistics/regenerate/', views.site_stats_regenerate, name="site_stats_regenerate"),
    path('admin-sendemail/', views.admin_sendemail, name='admin_sendemail'),
    path('admin-clear-cache/', views.clear_cache, name='clear_cache'),
    path('admin-version-details/', views.admin_version_details, name='admin_version_details'),
    path('admin-delete-project/', views.admin_delete_project, name='admin_delete_project'),
    path('admin-delete-user/', views.admin_delete_user, name='admin_delete_user'),
    path('admin-prepare-shutdown/', views.admin_prepare_shutdown, name='admin_prepare_shutdown'),
    path('admin-project-files-report/', views.admin_project_files_report, name='admin_project_files_report'),
    path('admin-file-ownership/', views.admin_file_ownership, name='admin_file_ownership'),
    path('admin-cnv-coverage/', views.admin_cnv_coverage, name='admin_cnv_coverage'),
    path('admin-harmonization/', views.admin_harmonization, name='admin_harmonization'),
    path('admin-backups/', views.admin_backups, name='admin_backups'),
    path('admin-backups/download/<str:kind>/', views.admin_backup_download,
         name='admin_backup_download'),
    path('admin-audit-log/', views.admin_audit_log, name='admin_audit_log'),
    path('admin-audit-log/validate/', views.admin_audit_log_validate, name='admin_audit_log_validate'),

    path('data-qc/', views.data_qc, name='data_qc'),
    path('data-qc/change-database-dates', views.change_database_dates, name='change_database_dates'),
    path('data-qc/update_sample_counts', views.update_sample_counts, name='update_sample_counts'),
    path('data-qc/fix-schema', views.fix_schema, name='fix_schema'),
    path('data-qc/make-project-current/<str:project_id>/', views.make_project_current, name='make_project_current'),
    path('upload_api/', views.FileUploadView.as_view(), name = 'Document'),
    path('add_samples_to_project_api/', views.ProjectFileAddView.as_view(), name='addSamplesToProject'),
    # Outside /api/v1/, which is documented as read-only, and under upload_api/ because the
    # WAF lets POSTs through there. A new top-level path would meet Bot Control.
    path('upload_api/replace/<str:project_id>/', views.ProjectReplaceView.as_view(), name='project_replace'),
    path('upload_api/replace-status/<str:job_id>/', views.ProjectReplaceStatusView.as_view(), name='project_replace_status'),
    path('upload_api/replace-prepare/<str:version_id>/', views.ProjectReplacePrepareView.as_view(), name='project_replace_prepare'),
    path('upload_api/keep-current/', views.KeepCurrentListView.as_view(), name='keep_current_list'),
    path('api/background-task-status/', views.BackgroundTaskStatusView.as_view(), name='background_task_status'),

    # REST API v1
    # The index first: a client that knows only the prefix should land on the
    # pointers to the spec and the endpoints, not on the JSON 404.
    path('api/v1/', views.ApiIndexView.as_view(), name='api_index'),
    path('api/v1/projects/', views.ProjectListView.as_view(), name='api_project_list'),
    path('api/v1/projects/download/', views.ProjectBatchDownloadView.as_view(), name='api_project_batch_download'),
    path('api/v1/projects/<str:project_id>/', views.ProjectDetailView.as_view(), name='api_project_detail'),
    path('api/v1/projects/<str:project_id>/download/', views.ProjectDownloadView.as_view(), name='api_project_download'),
    path('api/v1/projects/<str:project_id>/samples/', views.ProjectSamplesView.as_view(), name='api_project_samples'),
    # What a search result's sample_url points at.  No sample name on prod
    # contains '/', '?', '#', '%' or whitespace (measured 2026-09-12), so a
    # single percent-encoded path segment holds every name the corpus has.
    path('api/v1/projects/<str:project_id>/samples/<str:sample_name>/',
         views.ProjectSampleDetailView.as_view(), name='api_project_sample'),
    # Search across every project, from the feature index.  Placed before the
    # token route only for readability; the paths do not overlap.
    path('api/v1/features/', views.FeatureSearchView.as_view(), name='api_feature_search'),
    path('api/v1/features/facets/', views.FeatureFacetsView.as_view(), name='api_feature_facets'),
    path('api/v1/features/samples/', views.FeatureSamplesView.as_view(), name='api_feature_samples'),
    path('api/v1/token/', views.ApiTokenView.as_view(), name='api_token'),
    # The machine-readable description of everything above.  Inside /api/v1/ on
    # purpose -- that prefix is what the WAF's AllowApiV1 rule lets through, so
    # the spec is reachable by the same clients as the endpoints it documents.
    path('api/v1/openapi.json', views.ApiSchemaView.as_view(), name='api_openapi'),

    path('robots.txt', views.robots, name = "robots.txt"),
    # The agent-facing companion to robots.txt: what this site holds and how to
    # read it cheaply.  robots.txt says what is allowed; this says what is useful.
    path('llms.txt', views.llms_txt, name = "llms.txt"),
    # Mezzanine registers its own sitemap.xml inside ``mezzanine.urls``, which
    # must stay last because of its catch-all; registering ours here means ours
    # is matched first.  The only difference is the scheme -- see sitemaps.py.
    path('sitemap.xml', sitemap_view,
         {'sitemaps': {'all': HttpsDisplayableSitemap}}, name='sitemap'),
    path('loading/', views.loading),
    # Shadows Mezzanine's CMS search, which crashes here; see the view.
    path('search/', views.mezzanine_search, name='search'),
    path('search_results/', views.search_results, name='search_results'),
    path('ec3d/<str:sample_name>/', views.ec3d_visualization, name='ec3d_visualization'),
    path('url-timing-test/', views.url_timing_test, name='url_timing_test'),
    path('api/username-autocomplete/', views.username_autocomplete, name='username_autocomplete'),
    path('api/sample-suggest/', SampleSuggestView.as_view(), name='sample_suggest'),
    path('api/gene-suggest/', views.gene_suggest, name='gene_suggest'),
    path('api/cancer-type-suggest/', views.cancer_type_suggest, name='cancer_type_suggest'),
    path('api/cancer-type-tree/', views.cancer_type_tree, name='cancer_type_tree'),
    path('api/cohort-suggest/', CohortSuggestView.as_view(), name='cohort_suggest'),
    path('api/metadata-sheet-check/', views.metadata_sheet_check, name='metadata_sheet_check'),
    path('metadata-sheet-template.tsv', views.metadata_sheet_template, name='metadata_sheet_template'),
    path('api/gene-resolve/', views.gene_resolve, name='gene_resolve'),
    path('api/gene-info/', views.gene_info, name='gene_info'),

]

urlpatterns += static(settings.PROJECT_DATA_URL, document_root=settings.PROJECT_DATA_ROOT)

# With S3_STATIC_FILES off -- every local run -- nothing served caper/static:
# DEBUG is False, so runserver serves no static files and static() returns no
# pattern, and every /static/ request was a 404 (measured locally 2026-10-29:
# the logo, style.css and jQuery among them). Dev and prod serve static files
# from S3 and never reach this.
if not getattr(settings, 'USE_S3', False):
    urlpatterns += [
        re_path(r'^static/(?P<path>.*)$', serve_static, {'document_root': settings.STATIC_ROOT}),
    ]

urlpatterns += [
    #path(r'^accounts/', include('allauth.urls')),

    # We don't want to presume how your homepage works, so here are a
    # few patterns you can use to set it up.
    # HOMEPAGE AS STATIC TEMPLATE
    # ---------------------------
    # This pattern simply loads the index.html template. It isn't
    # commented out like the others, so it's the default. You only need
    # one homepage pattern, so if you use a different one, comment this
    # one out.
    # path("", TemplateView.as_view(template_name="index.html"), name="home"),
    # HOMEPAGE AS AN EDITABLE PAGE IN THE PAGE TREE
    # ---------------------------------------------
    # This pattern gives us a normal ``Page`` object, so that your
    # homepage can be managed via the page tree in the admin. If you
    # use this pattern, you'll need to create a page in the page tree,
    # and specify its URL (in the Meta Data section) as "/", which
    # is the value used below in the ``{"slug": "/"}`` part.
    # Also note that the normal rule of adding a custom
    # template per page with the template name using the page's slug
    # doesn't apply here, since we can't have a template called
    # "/.html" - so for this case, the template "pages/index.html"
    # should be used if you want to customize the homepage's template.
    # NOTE: Don't forget to import the view function too!
    path("", mezzanine.pages.views.page, {"slug": "/"}, name="home"),
    # HOMEPAGE FOR A BLOG-ONLY SITE
    # -----------------------------
    # This pattern points the homepage to the blog post listing page,
    # and is useful for sites that are primarily blogs. If you use this
    # pattern, you'll also need to set BLOG_SLUG = "" in your
    # ``settings.py`` module, and delete the blog page object from the
    # page tree in the admin if it was installed.
    # NOTE: Don't forget to import the view function too!
    # path("", blog_views.blog_post_list, name="home"),
    # MEZZANINE'S URLS
    # ----------------
    # ADD YOUR OWN URLPATTERNS *ABOVE* THE LINE BELOW.
    # ``mezzanine.urls`` INCLUDES A *CATCH ALL* PATTERN
    # FOR PAGES, SO URLPATTERNS ADDED BELOW ``mezzanine.urls``
    # WILL NEVER BE MATCHED!
    # If you'd like more granular control over the patterns in
    # ``mezzanine.urls``, go right ahead and take the parts you want
    # from it, and use them directly below instead of using
    # ``mezzanine.urls``.
    path("", include("mezzanine.urls")),
    # MOUNTING MEZZANINE UNDER A PREFIX
    # ---------------------------------
    # You can also mount all of Mezzanine's urlpatterns under a
    # URL prefix if desired. When doing this, you need to define the
    # ``SITE_PREFIX`` setting, which will contain the prefix. Eg:
    # SITE_PREFIX = "my/site/prefix"
    # For convenience, and to avoid repeating the prefix, use the
    # commented out pattern below (commenting out the one above of course)
    # which will make use of the ``SITE_PREFIX`` setting. Make sure to
    # add the import ``from django.conf import settings`` to the top
    # of this file as well.
    # Note that for any of the various homepage patterns above, you'll
    # need to use the ``SITE_PREFIX`` setting as well.
    # ("^%s/" % settings.SITE_PREFIX, include("mezzanine.urls"))
]



# Adds ``STATIC_URL`` to the context of error pages, so that error
# pages can use JS, CSS and images.
# JSON under /api/v1/, Mezzanine's HTML pages everywhere else.  A programmatic
# client that asks for a path this deployment does not have should be told so in
# the format the rest of the API speaks, not handed an error page.
handler404 = "caper.api_errors.api_aware_page_not_found"
handler500 = "caper.api_errors.api_aware_server_error"
