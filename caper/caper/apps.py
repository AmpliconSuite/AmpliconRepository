import os
import subprocess
import threading
import logging
from django.apps import AppConfig

logger = logging.getLogger(__name__)


class CaperConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'caper'
    _ready_has_run = False

    def ready(self):
        """
        This method is called when Django starts up.
        It syncs static files to S3 in a background thread and ensures database indexes exist.
        """
        # Only run this once — works correctly under both Gunicorn and manage.py runserver.
        # (The old RUN_MAIN guard only worked with the dev auto-reloader, not Gunicorn.)
        if CaperConfig._ready_has_run:
            return
        CaperConfig._ready_has_run = True

        from . import account_signals  # noqa: F401
        
        # Ensure MongoDB indexes exist for optimal query performance
        try:
            self.ensure_indexes()
            logger.info("Successfully ensured MongoDB indexes exist")
        except Exception as e:
            logger.warning(f"Failed to create MongoDB indexes: {str(e)}")
        
        # Load the gene map once, here. Under gunicorn's preload_app this runs
        # in the master, so the workers fork with it already in memory and
        # share it; loaded lazily instead, each of the nine workers would read
        # it on a visitor's first gene search or keystroke (0.5 s and +81 MiB
        # each on a laptop, measured 2026-10-29; the servers are slower).
        try:
            from .gene_ids import warm
            warm()
        except Exception as e:
            logger.warning(f"Could not preload the gene map: {e}")

        # Verify cache backend is configured and working
        try:
            self.verify_cache_backend()
            logger.info("Cache backend verified and ready for GridFS caching")
        except Exception as e:
            logger.warning(f"Cache backend verification failed: {str(e)}")
        
        # Log AmpliconSuiteAggregator version
        try:
            import AmpliconSuiteAggregator
            version = getattr(AmpliconSuiteAggregator, '__version__', None)
            if version:
                logger.info(f"AmpliconSuiteAggregator version: {version}")
            else:
                logger.info(f"AmpliconSuiteAggregator loaded (no __version__ attribute): {AmpliconSuiteAggregator.__file__}")
        except Exception as e:
            logger.warning(f"Could not determine AmpliconSuiteAggregator version: {e}")

        # Site statistics are stored as snapshots, so a release that adds a
        # counter leaves the newest snapshot without it and the home page reads
        # zero until someone regenerates by hand. Nothing at runtime notices, so
        # it is checked here. The check is one query; the rebuild only runs when
        # the stored shape is behind the code, because rebuilding reads every
        # project document in full. gunicorn preloads the app, so this happens
        # once per restart rather than once per worker.
        try:
            from .site_stats import regenerate_site_statistics_if_stale
            missing = regenerate_site_statistics_if_stale()
            if missing:
                logger.info(
                    "Site statistics rebuilt: stored snapshot was missing %d key(s), e.g. %s",
                    len(missing), ', '.join(sorted(missing)[:3]))
            else:
                logger.info("Site statistics snapshot is current")
        except Exception as e:
            logger.warning(f"Site statistics staleness check failed: {str(e)}")

        # Remove orphaned temp dirs left by any previous run that crashed or
        # was killed before it could clean up after itself.
        try:
            from .background_tasks import cleanup_stale_temp_dirs
            # Use a short min-age (5 min) at startup: no tasks are running yet,
            # so anything older than a few minutes is safely orphaned.
            removed = cleanup_stale_temp_dirs(min_age_seconds=300)
            logger.info(f"Startup temp dir cleanup: removed {removed} orphaned dir(s)")
        except Exception as e:
            logger.warning(f"Startup temp dir cleanup failed: {e}")
       
        # Start the S3 sync in a background thread (only when S3 static files are enabled)
        if os.environ.get('S3_STATIC_FILES') == 'TRUE':
            sync_thread = threading.Thread(target=self.sync_static_to_s3, daemon=True)
            sync_thread.start()
            logger.info("Started background thread for syncing static files to S3")
        else:
            logger.info("S3_STATIC_FILES not enabled; skipping static file sync to S3")

    def ensure_indexes(self):
        """
        Ensure MongoDB indexes exist for optimal query performance.
        Creates indexes if they don't exist, or does nothing if they already exist.
        This is safe to call on every startup.
        
        Note: These indexes are compatible with both MongoDB and Amazon DocumentDB.
        DocumentDB supports compound indexes with the same syntax as MongoDB.
        """
        try:
            from .utils import collection_handle
            
            # Index 1: For public projects query on index page
            # Query pattern: {'delete': False, 'current': True, 'private': 'public'}
            # This speeds up the main index page query for public projects
            try:
                collection_handle.create_index(
                    [
                        ('delete', 1),
                        ('current', 1),
                        ('private', 1),
                        ('featured', 1)
                    ],
                    name='idx_index_public_projects',
                    background=True  # Don't block other operations
                )
                logger.info("✓ Index 'idx_index_public_projects' ensured")
            except Exception as e:
                logger.warning(f"Could not create index 'idx_index_public_projects': {str(e)}")
            
            # Index 2: For private projects query on index page
            # Query pattern: {'delete': False, 'current': True, 'private': {'$in': ['private', 'hidden_public']}, 'project_members': <user>}
            # This speeds up queries for authenticated users' private projects
            try:
                collection_handle.create_index(
                    [
                        ('delete', 1),
                        ('current', 1),
                        ('private', 1),
                        ('project_members', 1)
                    ],
                    name='idx_index_private_projects',
                    background=True
                )
                logger.info("✓ Index 'idx_index_private_projects' ensured")
            except Exception as e:
                logger.warning(f"Could not create index 'idx_index_private_projects': {str(e)}")
            
            # Index 3: For project lookups by _id and delete status
            # This is used throughout the application
            try:
                collection_handle.create_index(
                    [
                        ('_id', 1),
                        ('delete', 1)
                    ],
                    name='idx_project_id_delete',
                    background=True
                )
                logger.info("✓ Index 'idx_project_id_delete' ensured")
            except Exception as e:
                logger.warning(f"Could not create index 'idx_project_id_delete': {str(e)}")
            
            # Index 4: For project lookups by alias_name
            # Used in sample pages and project lookups
            try:
                collection_handle.create_index(
                    [
                        ('alias_name', 1),
                        ('delete', 1)
                    ],
                    name='idx_project_alias_delete',
                    background=True
                )
                logger.info("✓ Index 'idx_project_alias_delete' ensured")
            except Exception as e:
                logger.warning(f"Could not create index 'idx_project_alias_delete': {str(e)}")
            
            # Index 5: For project lookups by project_name (fallback)
            # Used when _id and alias lookups fail
            try:
                collection_handle.create_index(
                    [
                        ('project_name', 1),
                        ('delete', 1)
                    ],
                    name='idx_project_name_delete',
                    background=True
                )
                logger.info("✓ Index 'idx_project_name_delete' ensured")
            except Exception as e:
                logger.warning(f"Could not create index 'idx_project_name_delete': {str(e)}")

            # The chain lookup. Every project page sums its chain's download
            # counters, and without this that lookup is a full scan of the
            # projects collection -- measured at a flat 280 ms per call on prod
            # 2026-08-30, the same for a one-version chain as for an
            # eight-version one, which is the signature of a scan rather than
            # of the work being asked for.
            try:
                collection_handle.create_index(
                    [('version_chain_id', 1), ('version_ordinal', 1)],
                    name='idx_project_version_chain',
                    background=True,
                )
                logger.info("✓ Index 'idx_project_version_chain' ensured")
            except Exception as e:
                logger.warning(f"Could not create index 'idx_project_version_chain': {str(e)}")

            # Deleted versions by the project they redirect to. Every project
            # page asks for those of its chain, and without this that is a full
            # scan of the projects collection: 113 ms, and 1 ms with it
            # (2026-12-18, a restored copy of prod, 258 documents).
            try:
                collection_handle.create_index(
                    [('redirect_to_project', 1)],
                    name='idx_redirect_to_project',
                    background=True,
                )
                logger.info("✓ Index 'idx_redirect_to_project' ensured")
            except Exception as e:
                logger.warning(f"Could not create index 'idx_redirect_to_project': {str(e)}")

            # Finished co-amplification build records expire on their own.
            try:
                from .coamp_build import ensure_indexes as ensure_coamp_build_indexes
                ensure_coamp_build_indexes()
                logger.info("✓ Index 'ix_finished_ttl' on coamp_builds ensured")
            except Exception as e:
                logger.warning(f"Could not create index 'ix_finished_ttl' on coamp_builds: {str(e)}")

        except Exception as e:
            # Log but don't crash the application if index creation fails
            logger.error(f"Error in ensure_indexes: {str(e)}", exc_info=True)
            raise

    def verify_cache_backend(self):
        """
        Verify that Django's cache backend is configured and working.
        Tests basic cache operations needed for GridFS caching.
        """
        try:
            from django.core.cache import cache
            from django.conf import settings
            
            # Get cache configuration
            cache_config = settings.CACHES.get('default', {})
            backend = cache_config.get('BACKEND', 'Not configured')
            
            logger.info(f"Cache backend: {backend}")
            
            # Test cache operations
            test_key = 'amplicon_cache_test'
            test_value = 'cache_working'
            
            # Test SET
            cache.set(test_key, test_value, 10)
            
            # Test GET
            retrieved = cache.get(test_key)
            
            if retrieved == test_value:
                logger.info("✓ Cache backend is working correctly")
                
                # Provide recommendations based on backend type
                if 'locmem' in backend.lower() or 'dummycache' in backend.lower():
                    logger.warning(
                        "⚠️  Using in-memory cache (locmem). "
                        "For production, consider using Redis or Memcached for better performance "
                        "and persistence across server restarts."
                    )
                elif 'redis' in backend.lower():
                    logger.info("✓ Using Redis cache - optimal for production")
                elif 'memcached' in backend.lower():
                    logger.info("✓ Using Memcached - good for production")
                
                # Clean up test key
                cache.delete(test_key)
            else:
                logger.warning(
                    f"⚠️  Cache test failed: expected '{test_value}', got '{retrieved}'. "
                    "GridFS caching may not work correctly."
                )
                
        except Exception as e:
            logger.error(f"Error verifying cache backend: {str(e)}", exc_info=True)
            logger.warning(
                "Cache backend verification failed. GridFS caching will fall back to "
                "direct database reads. Consider configuring Django's CACHES setting."
            )
            raise

    def sync_static_to_s3(self):
        """
        Sync static files to S3 bucket using AWS CLI.
        This runs in a background thread and won't block server startup.
        """
        try:
            # Get environment variables
            amplicon_env = os.environ.get('AMPLICON_ENV', 'dev')
            aws_profile = os.environ.get('AWS_PROFILE_NAME', 'amprepo')
            
            # Determine the local static directory
            # Get the project root (parent of caper app directory)
            current_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            local_static_dir = os.path.join(current_dir, 'static/')
            
            # Define S3 bucket path
            s3_bucket = f"s3://amprepobucket/{amplicon_env}/static/"
            
            logger.info(f"Starting S3 sync from {local_static_dir} to {s3_bucket}")
            
            # Build the AWS CLI command
            aws_cmd = [
                'aws', 's3', 'sync',
                local_static_dir,
                s3_bucket,
                '--profile', aws_profile
            ]
            
            # Execute the sync command
            result = subprocess.run(
                aws_cmd,
                capture_output=True,
                text=True,
                timeout=300  # 5 minute timeout
            )
            
            if result.returncode == 0:
                logger.info(f"Successfully synced static files to S3: {s3_bucket}")
                if result.stdout:
                    logger.debug(f"AWS S3 sync output: {result.stdout}")
            else:
                logger.error(f"Failed to sync static files to S3. Return code: {result.returncode}")
                if result.stderr:
                    logger.error(f"Error output: {result.stderr}")
                    
        except subprocess.TimeoutExpired:
            logger.error("S3 sync timed out after 5 minutes")
        except FileNotFoundError:
            logger.error("AWS CLI not found. Please ensure AWS CLI is installed and in PATH")
        except Exception as e:
            logger.error(f"Unexpected error during S3 sync: {str(e)}", exc_info=True)
