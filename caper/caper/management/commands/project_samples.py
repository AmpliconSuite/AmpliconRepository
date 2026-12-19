"""Build, compare or undo the ``project_samples`` collection (#735).

    manage.py project_samples build   --expect-db caper-dev [--project ID ...] [--limit N] [--apply]
    manage.py project_samples compare --expect-db caper-dev [--project ID ...]
    manage.py project_samples digest  --expect-db caper-dev > before.txt
    manage.py project_samples undo    --expect-db caper-dev [--apply]

``build`` writes one document per sample for every stored version, old versions
included, beside the ``runs`` it copies them from.  ``runs`` is not touched.
Versions already built are skipped, so an interrupted build is resumed by
running it again.  The site must be running with ``PROJECT_SAMPLES=both``
first, for a few minutes: in the default mode its saves do not write sample
documents, and one made during the build could be missed.

``compare`` checks every version: the rows as stored, their order, and the set
of files they name.  It exits 1 if anything differs or is not built.  Run it
after a build, and again with writes frozen before the site is switched to
``PROJECT_SAMPLES=samples``.

``digest`` prints a hash of every project document without the fields this adds.
Taken before a build and after an undo, the two lists are identical.

``undo`` removes the markers and drops the collection.  Only once the site has
been restarted in the default mode, so that nothing writes sample documents, and
a few minutes have passed, for writes the old process had already sent.

``build`` and ``undo`` write nothing without ``--apply``, and take the operator
lock with it.  ``--expect-host`` also checks the server: a restored copy of
prod holds a database with the same name.
"""

import collections
import time

from bson import ObjectId
from bson.errors import InvalidId
from django.core.management.base import BaseCommand, CommandError

from caper import (
    ops_lock, project_sample_build as build, project_sample_store as store, project_samples,
)
from caper.utils import collection_handle_primary


class Command(BaseCommand):
    help = 'Build, compare or undo the project_samples collection (#735).'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['build', 'compare', 'digest', 'undo'])
        parser.add_argument('--expect-db', required=True,
                            help='The database name this must be connected to (caper, caper-dev).')
        parser.add_argument('--expect-host',
                            help='The database server this must be connected to.')
        parser.add_argument('--project', action='append', metavar='ID',
                            help='Only this version; repeatable.')
        parser.add_argument('--limit', type=int, metavar='N',
                            help='build: at most N versions (for a staged run).')
        parser.add_argument('--apply', action='store_true',
                            help='build, undo: write. Without it, report only.')
        ops_lock.add_no_lock_argument(parser)

    def handle(self, *args, **options):
        projects = collection_handle_primary
        database = projects.database
        if database.name != options['expect_db']:
            raise CommandError(f"connected to {database.name!r}, expected {options['expect_db']!r}")
        if options['expect_host']:
            host = (database.client.address or ('nowhere',))[0]
            if host != options['expect_host']:
                raise CommandError(f"connected to {host!r}, expected {options['expect_host']!r}")
        if options['project'] and options['action'] in ('undo', 'digest'):
            raise CommandError(f"{options['action']} takes no --project: it is all or nothing")
        getattr(self, options['action'])(projects, options)

    def _ids(self, projects, options):
        query = {}
        if options['project']:
            try:
                query = {'_id': {'$in': [ObjectId(p) for p in options['project']]}}
            except (InvalidId, TypeError):
                raise CommandError(f"not a project id among {options['project']!r}")
        ids = [doc['_id'] for doc in projects.find(query, {'_id': 1}).sort('_id', 1)]
        if options['project'] and len(ids) != len(set(options['project'])):
            raise CommandError('no document for some of the --project ids')
        return ids

    def build(self, projects, options):
        ids = self._ids(projects, options)
        built = {doc['_id'] for doc in projects.find(
            {store.MARKER: {'$exists': True}}, {'_id': 1})}
        todo = [i for i in ids if i not in built]
        self.stdout.write(f'{len(ids)} version(s), {len(ids) - len(todo)} already built')
        if options['limit'] is not None:
            todo = todo[:options['limit']]
        if not options['apply']:
            self.stdout.write(f'dry run: would look at {len(todo)} version(s) (add --apply)')
            return
        if project_samples.MODE == project_samples.ONLY_RUNS:
            raise CommandError('PROJECT_SAMPLES is not set: the site would change projects without '
                               'writing their sample documents. Start it with PROJECT_SAMPLES=both '
                               'first, and run this with the same setting.')
        ops_lock.require(projects.database, 'manage.py project_samples build', options['no_lock'])
        store.ensure_indexes(projects)

        outcomes, failed, started = collections.Counter(), [], time.monotonic()
        for number, project_id in enumerate(todo, 1):
            before = time.monotonic()
            try:
                outcome = build.convert(projects, project_id)
            except Exception as error:
                outcome = 'failed'
                self.stderr.write(f'{project_id}: {type(error).__name__}: {error}')
            if outcome in ('failed', build.CHANGING):
                failed.append(project_id)
            outcomes[outcome] += 1
            marker = (projects.find_one({'_id': project_id}, {store.MARKER: 1}) or {}).get(
                store.MARKER) or {}
            self.stdout.write(
                f"[{number}/{len(todo)}] {project_id} {outcome}: "
                f"{marker.get('sample_count', 0)} samples, "
                f"{marker.get('feature_count', 0)} rows, {time.monotonic() - before:.1f} s")
        self.stdout.write(f'{dict(outcomes)} in {time.monotonic() - started:.0f} s')
        if failed:
            raise CommandError(f'{len(failed)} version(s) not built: '
                               f'{", ".join(map(str, failed[:10]))}')

    def compare(self, projects, options):
        verdicts, started, checked = collections.Counter(), time.monotonic(), set()
        # Asked again for versions added while this runs.
        for _ in range(3):
            for project_id in [i for i in self._ids(projects, options) if i not in checked]:
                checked.add(project_id)
                verdict, differ = build.compare(projects, project_id)
                verdicts[verdict] += 1
                if verdict in (build.SAME, build.NO_ROWS):
                    continue
                self.stdout.write(f"{project_id} {verdict}{': ' if differ else ''}{'; '.join(differ)}")
        if not options['project']:
            left = store.leftovers(projects)
            samples = store.samples_of(projects).estimated_document_count()
            for project_id, revision, why in left:
                self.stdout.write(f'leftover: {project_id} revision {revision}, {why} '
                                  f'(harmless; removed when a worker starts)')
            self.stdout.write(f'{samples} sample document(s), {len(left)} leftover set(s)')
        self.stdout.write(f'{dict(verdicts)} in {time.monotonic() - started:.0f} s')
        wrong = sum(n for verdict, n in verdicts.items()
                    if verdict not in (build.SAME, build.NO_ROWS))
        if wrong:
            raise CommandError(f'{wrong} version(s) do not match')

    def digest(self, projects, options):
        for project_id, digest in build.digests(projects):
            self.stdout.write(f'{project_id} {digest}')

    def undo(self, projects, options):
        marked = projects.count_documents({store.MARKER: {'$exists': True}})
        samples = store.samples_of(projects).estimated_document_count()
        self.stdout.write(f'{marked} version(s) have a marker; {samples} sample document(s)')
        if not options['apply']:
            self.stdout.write('dry run: nothing removed (add --apply)')
            return
        if project_samples.MODE != project_samples.ONLY_RUNS:
            raise CommandError(f'PROJECT_SAMPLES={project_samples.MODE}: the site is still writing '
                               f'sample documents. Put it back in the default mode and restart it '
                               f'first.')
        ops_lock.require(projects.database, 'manage.py project_samples undo', options['no_lock'])
        self.stdout.write(f'removed {build.undo(projects)} marker(s) and the collection')
