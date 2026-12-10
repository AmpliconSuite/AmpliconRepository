"""Backfill, refresh and check the stored metadata of the papers projects cite.

    manage.py refresh_publications --expect-db caper-dev            # report only
    manage.py refresh_publications --expect-db caper-dev --apply    # resolve what is missing
    manage.py refresh_publications --expect-db caper-dev --apply --all --limit 3

The site resolves a reference it has no record for on its own, in the
background, the first time a study search meets it (caper/studies.py). This
command does the same on purpose: for a first backfill, to refresh records
(``--all``), or to list the references that name no paper so a project's
owner can correct them. It reads every LIVE project, public or not, since a
record serves whoever may see the project.

Without ``--apply`` nothing is fetched or written. With it, each write is
under the operator lock, and ``--undo`` names a file that receives every
record as it was before (None for one that did not exist), one JSON line each.
"""

import json

from django.core.management.base import BaseCommand, CommandError

from caper import ops_lock, studies
from caper.project_status import LIVE, status_query
from caper.utils import collection_handle_primary


class Command(BaseCommand):
    help = 'Backfill, refresh and check the stored metadata of cited papers.'

    def add_arguments(self, parser):
        parser.add_argument('--expect-db', required=True,
                            help='The database name this must run against (caper, caper-dev).')
        parser.add_argument('--apply', action='store_true',
                            help='Fetch and store. Without it, report only.')
        parser.add_argument('--all', action='store_true',
                            help='Refresh every reference, not only those missing or due.')
        parser.add_argument('--limit', type=int, default=None,
                            help='Resolve at most this many references (a staged run).')
        parser.add_argument('--undo', default=None,
                            help='With --apply: write each record as it was before to this file.')
        ops_lock.add_no_lock_argument(parser)

    def handle(self, *args, **options):
        db = collection_handle_primary.database
        if db.name != options['expect_db']:
            raise CommandError(f"connected to {db.name!r}, expected {options['expect_db']!r}")
        self.stdout.write(f'database {db.name}')

        projects = list(collection_handle_primary.find(status_query(LIVE), studies.PROJECT_FIELDS))
        cites = {}
        no_link = []
        for project in projects:
            for reference in studies.project_references(project):
                key = studies.reference_key(reference)
                if key:
                    cites.setdefault(key, (reference, []))[1].append(project.get('project_name') or '')
                else:
                    no_link.append((project.get('project_name') or '', reference))
        records = studies.stored(cites.keys())
        resolved = sum(1 for key in cites if (records.get(key) or {}).get('status') == 'resolved')
        unresolved = [key for key in cites if (records.get(key) or {}).get('status') == 'unresolved']
        missing = [key for key in cites if key not in records]
        self.stdout.write(f'{len(projects)} live projects; {len(cites)} references: '
                          f'{resolved} resolved, {len(unresolved)} unresolved, {len(missing)} not yet looked up')
        for key in unresolved:
            self.stdout.write(f"  unresolved: {key} ({records[key].get('error')}) "
                              f"cited by {', '.join(sorted(cites[key][1]))}")
        for name, reference in no_link:
            self.stdout.write(f'  not a link: {reference!r} cited by {name}')

        references = [reference for reference, _ in cites.values()]
        todo = studies.due(references, records, force=options['all'])
        if options['limit'] is not None:
            todo = todo[:options['limit']]
        self.stdout.write(f'{len(todo)} reference(s) to look up')
        if not options['apply']:
            for reference in todo:
                self.stdout.write(f'  would look up {reference}')
            return

        ops_lock.require(db, 'manage.py refresh_publications', options['no_lock'])
        if options['undo']:
            with open(options['undo'], 'a') as undo:
                for reference in todo:
                    key = studies.reference_key(reference)
                    undo.write(json.dumps({'_id': key, 'before': records.get(key)}, default=str) + '\n')
        for reference, key, outcome in studies.refresh(todo):
            self.stdout.write(f'  {outcome}: {key}')
