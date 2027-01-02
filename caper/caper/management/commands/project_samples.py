"""Build, compare or undo the ``project_samples`` collection (#735).

    manage.py project_samples build   --expect-db caper-dev [--project ID ...] [--limit N] [--apply]
    manage.py project_samples compare --expect-db caper-dev [--project ID ...]
    manage.py project_samples digest  --expect-db caper-dev [--without-rows] > before.txt
    manage.py project_samples undo    --expect-db caper-dev [--apply]
    manage.py project_samples strip-runs   --expect-db caper-dev [--project ID ...] [--limit N]
                                           [--apply --export FILE]
    manage.py project_samples restore-runs --expect-db caper-dev [--project ID ...] [--limit N]
                                           [--from-export FILE] [--apply]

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
Taken before a build and after an undo, the two lists are identical -- unless
versions were stripped and restored in between: ``restore-runs`` puts ``runs``
back as the document's last field, so those hash differently with the same
contents.  Compare those with ``digest --without-rows`` and ``compare``.

``undo`` removes the markers and drops the collection.  Only once the site has
been restarted in the default mode, so that nothing writes sample documents, and
a few minutes have passed, for writes the old process had already sent.  It is
refused while any version has no ``runs``.

``strip-runs`` removes ``runs`` from versions whose sample documents match it
exactly, writing each one's ``runs`` to ``--export`` first (BSON, one
``{_id, revision, runs}`` per version; the file must not exist).  The site must
read rows from the sample documents: ``PROJECT_SAMPLES=samples_only``, or
``samples``.  The command can only check its own ``PROJECT_SAMPLES``, not the
running site's: run it in the environment the site runs in.  A site started in
``both`` or ``runs`` while versions have no ``runs`` logs an error and refuses
them.  ``compare`` then reports those versions as "samples only".
``digest --without-rows`` is the same before and after.

``restore-runs`` puts ``runs`` back into versions that have none, from their
sample documents or ``--from-export``, for going back to ``samples`` or an
earlier mode.  Run it with the site in ``samples``: in ``samples_only`` every
save would remove it again.  A version too large to hold its rows is reported
and left alone; it can only be read in the modes that read sample documents.

``build``, ``undo``, ``strip-runs`` and ``restore-runs`` write nothing without
``--apply``, and take the operator lock with it.  ``--expect-host`` also checks the server: a restored copy of
prod holds a database with the same name.
"""

import collections
import os
import time

import bson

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
        parser.add_argument('action', choices=['build', 'compare', 'digest', 'undo',
                                               'strip-runs', 'restore-runs'])
        parser.add_argument('--expect-db', required=True,
                            help='The database name this must be connected to (caper, caper-dev).')
        parser.add_argument('--expect-host',
                            help='The database server this must be connected to.')
        parser.add_argument('--project', action='append', metavar='ID',
                            help='Only this version; repeatable.')
        parser.add_argument('--limit', type=int, metavar='N',
                            help='build, strip-runs, restore-runs: at most N versions '
                                 '(for a staged run).')
        parser.add_argument('--apply', action='store_true',
                            help='build, undo, strip-runs, restore-runs: write. '
                                 'Without it, report only.')
        parser.add_argument('--export', metavar='FILE',
                            help="strip-runs: where each version's runs is written first "
                                 '(must not exist).')
        parser.add_argument('--from-export', metavar='FILE',
                            help='restore-runs: put runs back from this export, not from '
                                 'the sample documents.')
        parser.add_argument('--without-rows', action='store_true',
                            help='digest: leave runs out as well.')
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
        getattr(self, options['action'].replace('-', '_'))(projects, options)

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
                if verdict in self._fine():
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
        wrong = sum(n for verdict, n in verdicts.items() if verdict not in self._fine())
        if wrong:
            raise CommandError(f'{wrong} version(s) do not match')

    @staticmethod
    def _fine():
        """Verdicts that are not a fault.  A version without ``runs`` is one
        only while rows are read from the sample documents."""
        if project_samples.reads_samples():
            return (build.SAME, build.NO_ROWS, build.SAMPLES_ONLY)
        return (build.SAME, build.NO_ROWS)

    def digest(self, projects, options):
        for project_id, digest in build.digests(projects, options['without_rows']):
            self.stdout.write(f'{project_id} {digest}')

    def strip_runs(self, projects, options):
        ids = self._ids(projects, options)
        todo = [doc['_id'] for doc in projects.find(
            {'_id': {'$in': ids}, store.MARKER: {'$exists': True},
             project_samples.RUNS: {'$exists': True}}, {'_id': 1}).sort('_id', 1)]
        self.stdout.write(f'{len(ids)} version(s), {len(todo)} with a marker and runs')
        if options['limit'] is not None:
            todo = todo[:options['limit']]
        if not options['apply']:
            self.stdout.write(f'dry run: would look at {len(todo)} version(s) (add --apply --export FILE)')
            return
        if not project_samples.reads_samples():
            raise CommandError(f'PROJECT_SAMPLES={project_samples.MODE} here, which reads rows '
                               f'from runs. Strip it only with samples_only (or samples), '
                               f'set as the running site has it.')
        if not options['export']:
            raise CommandError('--export FILE is required with --apply: it is the undo record')
        ops_lock.require(projects.database, 'manage.py project_samples strip-runs', options['no_lock'])
        outcomes, started = collections.Counter(), time.monotonic()
        # 'xb': never overwrite an earlier run's record.
        with open(options['export'], 'xb') as export:
            for number, project_id in enumerate(todo, 1):
                outcome, why = build.strip_runs(projects, project_id, export)
                outcomes[outcome] += 1
                self.stdout.write(f"[{number}/{len(todo)}] {project_id} {outcome}"
                                  f"{': ' if why else ''}{'; '.join(why)}")
        self.stdout.write(f'{dict(outcomes)} in {time.monotonic() - started:.0f} s; '
                          f"record: {options['export']} ({os.path.getsize(options['export'])} bytes)")
        if outcomes[build.SKIPPED]:
            raise CommandError(f'{outcomes[build.SKIPPED]} version(s) skipped')

    def restore_runs(self, projects, options):
        ids = self._ids(projects, options)
        todo = [doc['_id'] for doc in projects.find(
            {'_id': {'$in': ids}, **build.WITHOUT_RUNS}, {'_id': 1}).sort('_id', 1)]
        exported = None
        if options['from_export']:
            # Only the records of versions still to restore stay in memory: the
            # file holds every stripped version's rows.
            wanted = set(todo)
            with open(options['from_export'], 'rb') as f:
                exported = {record['_id']: record for record in bson.decode_file_iter(f)
                            if record['_id'] in wanted}
        if exported is not None:
            missing = [i for i in todo if i not in exported]
            todo = [i for i in todo if i in exported]
            if missing:
                self.stdout.write(f'{len(missing)} version(s) without runs are not in the export')
        self.stdout.write(f'{len(ids)} version(s), {len(todo)} without runs to restore')
        if options['limit'] is not None:
            todo = todo[:options['limit']]
        if not options['apply']:
            self.stdout.write(f'dry run: would look at {len(todo)} version(s) (add --apply)')
            return
        if project_samples.MODE != project_samples.SAMPLES:
            raise CommandError(f'PROJECT_SAMPLES={project_samples.MODE}: restore runs with the '
                               f'site in samples, which writes it on every save and reads '
                               f'from the sample documents meanwhile.')
        ops_lock.require(projects.database, 'manage.py project_samples restore-runs', options['no_lock'])
        outcomes, started = collections.Counter(), time.monotonic()
        for number, project_id in enumerate(todo, 1):
            outcome, why = build.restore_runs(
                projects, project_id, None if exported is None else exported[project_id])
            outcomes[outcome] += 1
            self.stdout.write(f"[{number}/{len(todo)}] {project_id} {outcome}"
                              f"{': ' if why else ''}{'; '.join(why)}")
        self.stdout.write(f'{dict(outcomes)} in {time.monotonic() - started:.0f} s; '
                          f'{build.without_runs(projects)} version(s) still without runs')
        if set(outcomes) - {build.RESTORED}:
            raise CommandError('not every version was restored')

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
        if build.without_runs(projects):
            raise CommandError(f'{build.without_runs(projects)} version(s) have no runs: their '
                               f'sample documents are their only rows. Run restore-runs first '
                               f'(with PROJECT_SAMPLES=samples).')
        ops_lock.require(projects.database, 'manage.py project_samples undo', options['no_lock'])
        self.stdout.write(f'removed {build.undo(projects)} marker(s) and the collection')
