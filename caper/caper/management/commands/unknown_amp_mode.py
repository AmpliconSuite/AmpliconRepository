"""Adjacent unknown amplification mode regions of stored versions (#805).

    manage.py unknown_amp_mode report   --expect-db caper-dev
    manage.py unknown_amp_mode backfill --expect-db caper-dev [--project ID ...] [--limit N]
                                        [--apply --undo-log PATH]
    manage.py unknown_amp_mode undo     --expect-db caper-dev --undo-log PATH [--apply]

``report`` counts versions by whether their regions are known.

``backfill`` reads each version's stored archive and saves the regions it
holds, as an upload since aggregator 8.4.0 does: every version, superseded
ones included, oldest first, skipping those already known.  Nothing is
aggregated again and no version is made.  Without ``--apply`` it reads the
archives and says what it would save; with it, it takes the operator lock and
appends one line per saved version to ``--undo-log``.  ``--limit`` counts the
versions looked at, for a staged run.

``undo`` reads an undo log, newest line first, and puts each version back as
it was, removing the BEDs the backfill wrote that nothing names any more.

The site must be in ``PROJECT_SAMPLES=both`` or ``samples``: regions live on
the sample documents.
"""

import collections
import json
import time

from bson import ObjectId
from bson.errors import InvalidId
from django.core.management.base import BaseCommand, CommandError

from caper import ops_lock, project_samples
from caper.project_status import TOMBSTONE_MARKER_FIELDS
from caper import unknown_amp_mode_backfill as backfill
from caper.utils import collection_handle_primary, db_handle_primary, delete_gridfs_file, fs_handle


class Command(BaseCommand):
    help = "Backfill, report or undo AC's adjacent unknown amplification mode regions (#805)."

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['report', 'backfill', 'undo'])
        parser.add_argument('--expect-db', required=True,
                            help='The database name this must be connected to (caper, caper-dev).')
        parser.add_argument('--expect-host', help='The database server this must be connected to.')
        parser.add_argument('--project', action='append', metavar='ID',
                            help='backfill: only this version; repeatable.')
        parser.add_argument('--limit', type=int, metavar='N',
                            help='backfill: look at most at N versions not yet known.')
        parser.add_argument('--apply', action='store_true', help='Write. Without it, report only.')
        parser.add_argument('--undo-log', metavar='PATH',
                            help='backfill --apply: append the undo record here. undo: read it.')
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
        if not project_samples.stores_regions():
            raise CommandError('PROJECT_SAMPLES is not set: regions live on the sample documents. '
                               'Run this with the setting the site runs with (both or samples).')
        if options['apply']:
            if not options['undo_log']:
                raise CommandError('--apply needs --undo-log')
            ops_lock.require(database, f"manage.py unknown_amp_mode {options['action']}",
                             options['no_lock'])
        getattr(self, options['action'])(projects, options)

    def _ids(self, projects, options):
        if not options['project']:
            return backfill.candidates(projects)
        try:
            wanted = [ObjectId(p) for p in options['project']]
        except (InvalidId, TypeError):
            raise CommandError(f"not a project id among {options['project']!r}")
        ids = backfill.candidates(projects, wanted)
        if len(ids) != len(set(wanted)):
            raise CommandError('no document for some of the --project ids')
        return ids

    def report(self, projects, options):
        counts, regions, to_read = collections.Counter(), 0, 0
        for project_id in self._ids(projects, options):
            doc = projects.find_one({'_id': project_id}, {
                project_samples.MARKER: 1, project_samples.REGION_STATUS: 1, 'tarfile': 1,
                **dict.fromkeys(TOMBSTONE_MARKER_FIELDS, 1)})
            if doc is None:
                continue        # deleted while this ran
            if backfill.is_tombstone(doc):
                counts[backfill.TOMBSTONE] += 1
            elif project_samples.MARKER not in doc:
                counts[backfill.NOT_CONVERTED] += 1
            elif project_samples.regions(doc) is not None:
                counts['known'] += 1
                regions += doc[project_samples.REGION_STATUS].get('regions', 0)
            else:
                counts['not known'] += 1
                archive = doc.get('tarfile')
                if archive is not None:
                    found = db_handle_primary['fs.files'].find_one({'_id': archive}, {'length': 1})
                    to_read += (found or {}).get('length', 0)
        self.stdout.write(f'{dict(counts)}; {regions} region(s) in the versions known; '
                          f'{to_read / 2**30:.2f} GiB of archives to read for those not known')

    def backfill(self, projects, options):
        undo_log = open(options['undo_log'], 'a') if options['apply'] else None
        fs_files = db_handle_primary['fs.files']
        outcomes, totals, started, looked = collections.Counter(), collections.Counter(), time.monotonic(), 0
        try:
            for project_id in self._ids(projects, options):
                doc = backfill.load(projects, project_id)
                if doc is None:
                    continue
                if options['limit'] is not None and looked >= options['limit']:
                    break
                before = time.monotonic()
                try:
                    outcome, report = backfill.backfill_version(
                        projects, fs_handle, fs_files, doc, apply=options['apply'],
                        undo_log=undo_log, delete_file=delete_gridfs_file)
                except Exception as error:
                    outcome, report = backfill.FAILED, {}
                    self.stderr.write(f'{project_id}: {type(error).__name__}: {error}')
                if outcome in (backfill.TOMBSTONE, backfill.KNOWN, backfill.NOT_CONVERTED,
                               backfill.NOT_FINISHED):
                    outcomes[outcome] += 1
                    continue
                looked += 1
                outcomes[outcome] += 1
                totals.update({k: v for k, v in report.items() if isinstance(v, int)})
                self.stdout.write(f'{project_id} {outcome}: '
                                  f'{json.dumps(report, sort_keys=True)} {time.monotonic() - before:.1f} s')
        finally:
            if undo_log is not None:
                undo_log.close()
        self.stdout.write(f'{dict(outcomes)}; {dict(totals)} in {time.monotonic() - started:.0f} s')
        if not options['apply']:
            self.stdout.write('dry run: nothing written (add --apply --undo-log PATH)')
        if outcomes[backfill.FAILED]:
            raise CommandError(f'{outcomes[backfill.FAILED]} version(s) failed')

    def undo(self, projects, options):
        if not options['undo_log']:
            raise CommandError('undo needs --undo-log')
        with open(options['undo_log']) as handle:
            entries = [json.loads(line) for line in handle if line.strip()]
        self.stdout.write(f'{len(entries)} version(s) in {options["undo_log"]}')
        if not options['apply']:
            self.stdout.write('dry run: nothing written (add --apply)')
            return
        outcomes = collections.Counter()
        for entry in reversed(entries):
            outcome = backfill.undo_version(projects, entry, delete_gridfs_file)
            outcomes[outcome] += 1
            self.stdout.write(f"{entry['project_id']} {outcome}")
        self.stdout.write(str(dict(outcomes)))
