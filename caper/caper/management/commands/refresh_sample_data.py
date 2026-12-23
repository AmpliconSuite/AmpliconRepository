"""Rebuild projects' cached ``sample_data`` from their runs, where the cache has fallen behind.

``sample_data`` is a per-sample summary derived from ``runs``: the project
page's sample table reads its counts, and the zero-feature search placeholders
and the feature index read its metadata fields. Until the in-place edit path
learned to rebuild it, an edit that changed the runs -- a metadata sheet, above
all -- wrote the old copy back (prod 2026-12-10: the cached cancer type of 2,397
samples in 5 public projects was blank while their feature rows had one, CUGA
the largest). This command repairs what that left behind.

    manage.py refresh_sample_data --expect-db caper --all-stale
    manage.py refresh_sample_data --expect-db caper --project <id> [--project <id> ...]
    manage.py refresh_sample_data --expect-db caper --all-stale --apply --undo-file <path>

Without ``--apply`` nothing is written: each project whose rebuilt table
differs from the stored one is listed with the number of cells that would
change, by field. With ``--apply``, under the operator lock, the undo file is
written first (one JSON line per project: its id and the ``sample_data`` it
had), then each table is replaced -- only if the project's ``date`` is still the
one read, so an edit made meanwhile is never overwritten -- and the project is
reindexed. The rebuild is the one ``store_page_fields`` does on a first page
view, so a project whose cache is current is left exactly as it is.
"""

import json

from bson import ObjectId, json_util
from bson.errors import InvalidId
from django.core.management.base import BaseCommand, CommandError

from caper import feature_index, ops_lock, project_samples
from caper.project_status import LIVE, status_query
from caper.utils import (collection_handle_primary, replace_space_to_underscore,
                         sample_data_from_feature_list)

def rebuilt_sample_data(runs):
    """What ``store_page_fields`` would store for these runs; the runs are not touched."""
    return sample_data_from_feature_list(replace_space_to_underscore(
        {key: [dict(feature) for feature in features or [] if isinstance(feature, dict)]
         for key, features in (runs or {}).items()}))


def _same(a, b):
    if isinstance(a, float) and isinstance(b, float) and a != a and b != b:
        return True   # NaN marks an absent value in stored tables
    if isinstance(a, list) and isinstance(b, list):
        return sorted(map(str, a)) == sorted(map(str, b))   # set-derived lists have no stable order
    return a == b


def changed_cells(old, new):
    """{field: number of samples whose value differs}, plus rows only one side has."""
    old_rows = {row.get('Sample_name'): row for row in old or [] if isinstance(row, dict)}
    new_rows = {row.get('Sample_name'): row for row in new}
    counts = {}
    for name in set(old_rows) | set(new_rows):
        if name not in old_rows or name not in new_rows:
            key = 'row only in stored' if name in old_rows else 'row only in rebuilt'
            counts[key] = counts.get(key, 0) + 1
            continue
        for field in set(old_rows[name]) | set(new_rows[name]):
            if not _same(old_rows[name].get(field), new_rows[name].get(field)):
                counts[field] = counts.get(field, 0) + 1
    return counts


class Command(BaseCommand):
    help = "Rebuild stale cached sample_data from projects' runs (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument('--expect-db', required=True,
                            help='The database name this must be connected to (caper, caper-dev).')
        which = parser.add_mutually_exclusive_group(required=True)
        which.add_argument('--project', action='append', metavar='ID',
                           help='A project to check; repeatable.')
        which.add_argument('--all-stale', action='store_true',
                           help='Every live project whose stored table differs from its rebuild.')
        parser.add_argument('--apply', action='store_true',
                            help='Replace the stale tables and reindex. Without it, report only.')
        parser.add_argument('--undo-file', help='Where --apply records the tables it replaces (required with --apply).')
        ops_lock.add_no_lock_argument(parser)

    def handle(self, *args, **options):
        projects = collection_handle_primary
        db = projects.database
        if db.name != options['expect_db']:
            raise CommandError(f"connected to {db.name!r}, expected {options['expect_db']!r}")
        if options['apply'] and not options['undo_file']:
            raise CommandError('--apply needs --undo-file')

        fields = {'sample_data': {'$exists': True}}
        if options['project']:
            try:
                fields['_id'] = {'$in': [ObjectId(p) for p in options['project']]}
            except (InvalidId, TypeError):
                raise CommandError(f"not a project id among {options['project']!r}")
        query = status_query(LIVE, **fields)

        stale = []
        projection = {'project_name': 1, 'sample_data': 1, 'date': 1,
                      **{field: 1 for field in project_samples.ROW_FIELDS}}
        for project in projects.find(query, projection):
            new = rebuilt_sample_data(project_samples.rows(project))
            counts = changed_cells(project.get('sample_data'), new)
            if counts:
                stale.append((project, new, counts))
                self.stdout.write(f"{project['_id']}  {project.get('project_name')!r}: "
                                  f"{len(project.get('sample_data') or [])} rows; would change {counts}")
        self.stdout.write(f'{len(stale)} project(s) with a stale sample_data')

        if not options['apply']:
            self.stdout.write('dry run: nothing written (add --apply --undo-file <path>)')
            return
        if not stale:
            return
        ops_lock.require(db, 'manage.py refresh_sample_data', options['no_lock'])

        with open(options['undo_file'], 'x') as undo:   # never overwrite an earlier undo record
            for project, _, _ in stale:
                undo.write(json_util.dumps({'_id': project['_id'], 'sample_data': project.get('sample_data')}) + '\n')
        self.stdout.write(f"undo record: {options['undo_file']}")

        for project, new, _ in stale:
            # Every edit stamps `date`; an unchanged date means nothing rewrote the runs since they were read.
            result = projects.update_one({'_id': project['_id'], 'date': project.get('date')},
                                         {'$set': {'sample_data': new}})
            if result.modified_count != 1:
                self.stdout.write(f"{project['_id']}: changed since it was read; left alone")
                continue
            rows = feature_index.reindex_from_source(project['_id'])
            self.stdout.write(f"{project['_id']}  {project.get('project_name')!r}: sample_data rebuilt; reindexed {rows} rows")
