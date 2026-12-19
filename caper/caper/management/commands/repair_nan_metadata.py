"""Replace float NaN in projects' feature rows and ``sample_data`` with null.

NaN is what a blank spreadsheet cell becomes in pandas. Two writers stored it:
metadata sheets copied blank cells into the feature rows' Cancer_type,
Tissue_of_origin and Sample_type until 2026-12-08 (commit e318848), and
``sample_data_from_feature_list`` filled a sample's missing field with NaN on
purpose, to match the pandas code it replaced. Re-aggregation then carried the
feature rows' NaN into every later version. NaN is not JSON, pages print it as
"nan", site_statistics counts it as a cancer type called "nan", and schema.json
rejects it. Measured on prod 2026-12-17: 7 live projects, all in those fields.

    manage.py repair_nan_metadata --expect-db caper
    manage.py repair_nan_metadata --expect-db caper --apply --undo-file <path> [--limit N]
    manage.py repair_nan_metadata --expect-db caper --all-versions ...
    manage.py repair_nan_metadata --expect-db caper --project <id> [--project <id> ...] ...

Without ``--apply`` nothing is written: each document holding NaN is listed with
its count by field. A NaN nested deeper -- inside a row's
``extra_metadata_from_csv`` -- is reported but left alone. With ``--apply``,
under the operator lock, the undo file is written first (one JSON line per
document: its id, its ``date`` and the paths that held NaN; undoing sets them
back), then each document's NaN fields are set to null, only if its ``date`` is
still the one read, so an edit made meanwhile is never overwritten. A live
project is then taken out of site_statistics as it was and counted back as it
is, the way an edit does, which removes the "nan" buckets, and reindexed.

By default only live projects are repaired; ``--all-versions`` includes every
other document too (they are not counted or indexed, so only the write happens).
"""

import math

from bson import ObjectId, json_util
from bson.errors import InvalidId
from django.core.management.base import BaseCommand, CommandError

from caper import ops_lock, project_samples
from caper.project_events import project_changed, project_removed
from caper.project_status import LIVE, classify, status_query
from caper.utils import collection_handle_primary, normalize_visibility_field


def _is_nan(value):
    return isinstance(value, float) and math.isnan(value)


def _has_nested_nan(value):
    if _is_nan(value):
        return True
    if isinstance(value, dict):
        return any(_has_nested_nan(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_nested_nan(v) for v in value)
    return False


def nan_paths(document):
    """(paths to set to null, {field: count}, nested NaN left alone: {field: count})."""
    paths, counts, nested = [], {}, {}

    def note(table, field):
        table[field] = table.get(field, 0) + 1

    # Counted under 'runs.<field>', as the report has always labelled them.
    for sample_key, features in project_samples.rows(document).items():
        for index, feature in enumerate(features or []):
            if not isinstance(feature, dict):
                continue
            for field, value in feature.items():
                if _is_nan(value):
                    paths.append(project_samples.row_path(sample_key, index, field))
                    note(counts, f'{project_samples.RUNS}.{field}')
                elif isinstance(value, (dict, list)) and _has_nested_nan(value):
                    note(nested, f'{project_samples.RUNS}.{field}')
    for index, row in enumerate(document.get('sample_data') or []):
        if not isinstance(row, dict):
            continue
        for field, value in row.items():
            if _is_nan(value):
                paths.append(f'sample_data.{index}.{field}')
                note(counts, f'sample_data.{field}')
            elif isinstance(value, (dict, list)) and _has_nested_nan(value):
                note(nested, f'sample_data.{field}')
    return paths, counts, nested


class Command(BaseCommand):
    help = "Set float NaN in feature rows and sample_data to null (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument('--expect-db', required=True,
                            help='The database name this must be connected to (caper, caper-dev).')
        parser.add_argument('--all-versions', action='store_true',
                            help='Every document, not only live projects.')
        parser.add_argument('--project', action='append', metavar='ID',
                            help='Only this document; repeatable.')
        parser.add_argument('--apply', action='store_true',
                            help='Write. Without it, report only.')
        parser.add_argument('--undo-file', help='Where --apply records what it changes (required with --apply).')
        parser.add_argument('--limit', type=int, metavar='N',
                            help='Repair at most N documents (for a staged run).')
        ops_lock.add_no_lock_argument(parser)

    def handle(self, *args, **options):
        projects = collection_handle_primary
        db = projects.database
        if db.name != options['expect_db']:
            raise CommandError(f"connected to {db.name!r}, expected {options['expect_db']!r}")
        if options['apply'] and not options['undo_file']:
            raise CommandError('--apply needs --undo-file')

        query = {} if options['all_versions'] else status_query(LIVE)
        if options['project']:
            try:
                query = dict(query, _id={'$in': [ObjectId(p) for p in options['project']]})
            except (InvalidId, TypeError):
                raise CommandError(f"not a project id among {options['project']!r}")
        found, nested_total = [], {}
        for document in projects.find(query):
            paths, counts, nested = nan_paths(document)
            for field, n in nested.items():
                nested_total[field] = nested_total.get(field, 0) + n
            if paths:
                found.append(({'_id': document['_id'], 'date': document.get('date'),
                               'project_name': document.get('project_name'),
                               'live': classify(document) == LIVE}, paths))
                self.stdout.write(f"{document['_id']}  {classify(document)}  "
                                  f"{document.get('project_name')!r}: {len(paths)} NaN {counts}")
        self.stdout.write(f'{len(found)} document(s), {sum(len(p) for _, p in found)} NaN value(s)')
        if nested_total:
            self.stdout.write(f'left alone, NaN nested inside these fields (rows): {nested_total}')

        if options['limit'] is not None:
            found = found[:options['limit']]
        if not options['apply']:
            self.stdout.write('dry run: nothing written (add --apply --undo-file <path>)')
            return
        if not found:
            return
        ops_lock.require(db, 'manage.py repair_nan_metadata', options['no_lock'])

        with open(options['undo_file'], 'x') as undo:   # never overwrite an earlier undo record
            for document, paths in found:
                undo.write(json_util.dumps({'_id': document['_id'], 'date': document.get('date'),
                                            'set_to_nan': paths}) + '\n')
        self.stdout.write(f"undo record: {options['undo_file']} ({len(found)} line(s))")

        for document, paths in found:
            # Read again, whole, for the statistics; the scan kept only ids.
            before = projects.find_one({'_id': document['_id'], 'date': document['date']})
            if before is not None:
                # Its rows now, while they are still the ones it was counted
                # with: read after the save below they would be the new ones.
                project_samples.rows(before)
            # Every edit stamps `date`; an unchanged date means nothing rewrote the document since it was read.
            result = project_samples.update_version(
                projects, {'_id': document['_id'], 'date': document['date']},
                {path: None for path in paths})
            if before is None or result.modified_count != 1:
                self.stdout.write(f"{document['_id']}: changed since it was read; left alone")
                continue
            note = ''
            if document['live']:
                visibility = normalize_visibility_field(before.get('private'))
                project_removed(before, visibility)
                project_changed(projects.find_one({'_id': document['_id']}), visibility)
                note = '; recounted and reindexed'
            self.stdout.write(f"{document['_id']}  {document.get('project_name')!r}: "
                              f"{len(paths)} NaN set to null{note}")
