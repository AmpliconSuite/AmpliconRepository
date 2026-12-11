"""Record review marks on projects' harmonized metadata.

A mark is about a whole project lineage and is kept with it, so it carries to
the project's later versions. ``reviewed`` says an admin has looked at the
project's harmonized metadata as it stands: samples first seen after it are
the project's unreviewed samples on the admin harmonization page.
``not_maintained`` records that we have chosen not to keep the project's
metadata up to date, and why (``--note`` is required); the page and
``harmonization_audit`` list it apart. ``maintained`` ends that.
``unused_source`` records that better metadata for some fields (``--fields``,
standardized names) is at a known place (``--source``) we are not fetching for
now; ``unused_source_cleared --mark <id>`` ends one, by the id the dry run and
the audit print.

    manage.py harmonization_mark --project <id> --kind reviewed --by <username> --expect-db caper
    manage.py harmonization_mark --all-reviewable --kind reviewed --by <username> --expect-db caper --apply
    manage.py harmonization_mark --project <id> --kind not_maintained --note "..." --by <username> \\
        --expect-db caper --apply
    manage.py harmonization_mark --project <id> --kind unused_source --fields specimen_site,sex \\
        --source "dbGaP phs... controlled tables" --by <username> --expect-db caper --apply
    manage.py harmonization_mark --project <id> --kind unused_source_cleared --mark <mark id> \\
        --by <username> --expect-db caper --apply

``--all-reviewable`` marks every project the coverage report's table counts:
public and public-unlisted current projects that are harmonized and not marked
not maintained. It sets a baseline ``reviewed`` mark and takes no other kind.

Without ``--apply`` nothing is written: each project is printed with its state
now and the mark it would get. With ``--apply`` the marks are appended under the
operator lock. Marks are not an indexing input, so nothing is reindexed.
"""

import datetime

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from bson import ObjectId
from bson.errors import InvalidId

from caper import feature_index, ops_lock
from caper.harmonize import coverage, store
from caper.harmonize.indexing import chain_of
from caper.utils import collection_handle_primary


class Command(BaseCommand):
    help = ('Record a review mark (reviewed, not_maintained, maintained, unused_source, '
            'unused_source_cleared) on projects.')

    def add_arguments(self, parser):
        which = parser.add_mutually_exclusive_group(required=True)
        which.add_argument('--project', action='append', metavar='ID',
                           help='A live project to mark; repeat for several.')
        which.add_argument('--all-reviewable', action='store_true',
                           help="Every project the coverage report's table counts (with --kind reviewed).")
        parser.add_argument('--kind', required=True, choices=store.MARK_KINDS)
        parser.add_argument('--by', required=True,
                            help='Username of the admin accountable for the mark.')
        parser.add_argument('--note', default='',
                            help='Why; required for not_maintained.')
        parser.add_argument('--fields', default='',
                            help='unused_source: comma-separated standardized field names.')
        parser.add_argument('--source', default='',
                            help='unused_source: where the better metadata is.')
        parser.add_argument('--mark', default=None, metavar='ID',
                            help='unused_source_cleared: the id of the unused_source mark it ends.')
        parser.add_argument('--expect-db', required=True,
                            help='The database name this must run against (caper, caper-dev).')
        parser.add_argument('--apply', action='store_true',
                            help='Write the marks. Without it, report only.')
        ops_lock.add_no_lock_argument(parser)

    def handle(self, *args, **options):
        db = collection_handle_primary.database
        if db.name != options['expect_db']:
            raise CommandError(f"connected to {db.name!r}, expected {options['expect_db']!r}")
        kind, note = options['kind'], (options['note'] or '').strip()
        fields = [f for f in (options['fields'] or '').split(',') if f.strip()]
        source, cleared = options['source'], options['mark']
        if options['all_reviewable'] and kind != 'reviewed':
            raise CommandError('--all-reviewable sets a baseline reviewed mark; use --project for other kinds')
        by = self._admin(options['by'])

        targets = self._targets(options)
        # Every mark is checked before anything is printed or written.
        for project_id, _, chain in targets:
            try:
                extra = store.mark_fields(chain, kind, note, fields, source, cleared)
            except ValueError as error:
                raise CommandError(f'{project_id}: {error}; nothing written')
        marks = store.current_marks({chain for _, _, chain in targets})
        detail = ', '.join(f'{key} {value!r}' for key, value in extra.items() if value)
        self.stdout.write(f"database {db.name}: {len(targets)} project(s), kind {kind}, by {by}"
                          + (f", {detail}" if detail else ''))
        for project_id, name, chain in targets:
            mark = marks[chain]
            reviewed = (f"reviewed {mark['reviewed_at']:%Y-%m-%d %H:%M} UTC by {mark['reviewed_by']}"
                        if mark['reviewed_at'] else 'never reviewed')
            maintained = 'maintained' if mark['maintained'] else f"not maintained ({mark['maintained_note']})"
            self.stdout.write(f"  {name} ({project_id}), lineage {chain}: {reviewed}; {maintained}")
            for known in mark['unused_sources']:
                self.stdout.write(f"    unused source {known['mark_id']}: {', '.join(known['fields'])} "
                                  f"at {known['source']}")

        if not options['apply']:
            self.stdout.write(f'dry run: nothing written; {len(targets)} {kind} mark(s) would be recorded '
                              '(add --apply)')
            return
        ops_lock.require(db, 'manage.py harmonization_mark', options['no_lock'])
        at = datetime.datetime.utcnow()
        for project_id, _, chain in targets:
            store.record_mark(chain, project_id, kind, by, note, at=at, fields=fields, source=source,
                              cleared=cleared)
        self.stdout.write(f'{len(targets)} {kind} mark(s) recorded')

    @staticmethod
    def _admin(username):
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            raise CommandError(f'no user {username!r}')
        if not user.is_staff:
            raise CommandError(f'{username!r} is not an admin')
        return user.username

    @staticmethod
    def _targets(options):
        """``[(project id, name, chain id)]`` for the projects named or, with --all-reviewable, counted."""
        if options['all_reviewable']:
            ids = [ObjectId(row['project_id']) for row in coverage.corpus_report()['projects']]
        else:
            ids = []
            for text in options['project']:
                try:
                    ids.append(ObjectId(text))
                except (InvalidId, TypeError):
                    raise CommandError(f'not a project id: {text!r}')
            if len(set(ids)) != len(ids):
                raise CommandError('a project is named more than once')
        found = {doc['_id']: doc for doc in collection_handle_primary.find(
            dict(feature_index.indexable_projects_query(), _id={'$in': ids}),
            {'project_name': 1, 'version_chain_id': 1})}
        missing = [str(pid) for pid in ids if pid not in found]
        if missing:
            raise CommandError(f"not a live project: {', '.join(missing)}; nothing written")
        targets = [(pid, found[pid].get('project_name'), chain_of(found[pid])) for pid in ids]
        if not targets:
            raise CommandError('no projects to mark')
        return targets
