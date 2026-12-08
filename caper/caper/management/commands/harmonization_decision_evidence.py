"""Record, on decisions made before it was kept, the evidence each was made on.

A decision now keeps the evidence it was made on (``harmonization_decide``),
so that a later edit to the sample's metadata shows the decision as made on
other text. Decisions recorded before then have no such record and cannot be
checked. This fills it in from the sample's metadata as it stands, which is
the text the decision was made on only if nothing changed in between, so a
decision is filled in only when both hold:

- it was made on this version of the project (its ``project_id`` is this
  project), not on an earlier version of the lineage; and
- the project was last changed (``date``, which a metadata edit sets) before
  the decision was made.

Any other decision is listed and left without a record. Nothing else in a
decision is changed, and the decisions digest hashes only decision ids, so the
project does not become stale and is not reindexed.

    manage.py harmonization_decision_evidence <project id> --expect-db caper-dev
    manage.py harmonization_decision_evidence <project id> --expect-db caper-dev --apply --undo-file undo.tsv

Without ``--apply`` nothing is written. With it, the decisions filled in are
written to ``--undo-file`` (one decision id per line); the inverse is an
``$unset`` of ``evidence``, ``evidence_recorded_at`` and
``evidence_recorded_by`` on those ids.
"""

import datetime
import os

from django.core.management.base import BaseCommand, CommandError

from bson import ObjectId
from bson.errors import InvalidId

from caper import feature_index, ops_lock
from caper.harmonize import indexing, store
from caper.harmonize.evidence import sample_columns
from caper.harmonize.resolve import sample_decisions
from caper.utils import collection_handle_primary


def project_changed_at(project):
    """The project's ``date`` as a datetime, or None when it cannot be read.

    ``utils.get_date`` writes it as ``%Y-%m-%dT%H:%M:%S.%f`` in the server's
    local time; the servers run in UTC, the time ``decided_at`` is kept in.
    """
    text = str(project.get('date') or '')
    for pattern in ('%Y-%m-%dT%H:%M:%S.%f', '%Y-%m-%dT%H:%M:%S'):
        try:
            return datetime.datetime.strptime(text, pattern)
        except ValueError:
            continue
    return None


class Command(BaseCommand):
    help = 'Record, on decisions made before it was kept, the evidence each was made on.'

    def add_arguments(self, parser):
        parser.add_argument('project_id')
        parser.add_argument('--expect-db', required=True,
                            help='The database name this must be connected to (caper or caper-dev).')
        parser.add_argument('--apply', action='store_true', help='Write; without it nothing is written.')
        parser.add_argument('--undo-file', help='Where --apply lists the decision ids it filled in.')
        ops_lock.add_no_lock_argument(parser)

    def handle(self, *args, **options):
        db = collection_handle_primary.database
        if db.name != options['expect_db']:
            raise CommandError(f"connected to {db.name!r}, expected {options['expect_db']!r}")
        if options['apply'] and not options['undo_file']:
            raise CommandError('--apply needs --undo-file')
        try:
            project_id = ObjectId(options['project_id'])
        except (InvalidId, TypeError):
            raise CommandError(f"not a project id: {options['project_id']!r}")
        query = dict(feature_index.indexable_projects_query(), _id=project_id)
        project = collection_handle_primary.find_one(
            query, dict(feature_index.INDEX_SOURCE_PROJECTION, date=1))
        if project is None:
            raise CommandError(f'{project_id} is not an indexable project')

        changed_at = project_changed_at(project)
        resolver = feature_index.harmonization_resolver()
        chain = indexing.chain_of(project)
        standing = store.current_decisions(chain)
        samples = indexing.samples_of_project(project)
        build = indexing.project_build(project)

        fill, skipped = [], []
        for name in sorted(standing):
            lacking = {field: doc for field, doc in standing[name].items() if 'evidence' not in doc}
            if not lacking:
                continue
            if name not in samples:
                skipped.extend((name, field, 'not a sample of this version') for field in lacking)
                continue
            columns = sample_columns(samples[name], build, name, resolver.rules.sample_identities)
            records = resolver.resolve(columns, sample_decisions(standing, name))
            for field, doc in sorted(lacking.items()):
                if doc.get('project_id') != project_id:
                    skipped.append((name, field, 'made on an earlier version'))
                elif changed_at is None or changed_at >= doc['decided_at']:
                    skipped.append((name, field, f"project changed {project.get('date')!r}, "
                                                 f"decided {doc['decided_at'].isoformat()}"))
                else:
                    fill.append((doc['_id'], name, field, records[field].get('evidence') or []))

        self.stdout.write(f"{project.get('project_name')} ({project_id}), lineage {chain}, database {db.name}; "
                          f"project last changed {project.get('date')}")
        self.stdout.write(f'{len(fill)} decision(s) to fill in, {len(skipped)} left without')
        for decision_id, name, field, evidence in fill:
            shown = '; '.join(f"{e['column']}={e['raw_value']!r}" for e in evidence) or '(no evidence)'
            self.stdout.write(f'  fill {decision_id} {name} {field}: {shown}')
        for name, field, why in skipped:
            self.stdout.write(f'  skip {name} {field}: {why}')

        if not options['apply']:
            self.stdout.write('dry run: nothing written (add --apply)')
            return
        ops_lock.require(db, 'manage.py harmonization_decision_evidence', options['no_lock'])
        now = datetime.datetime.utcnow()
        recorded_by = os.environ.get('OPS_LOCK_HOLDER') or 'manage.py harmonization_decision_evidence'
        written = 0
        with open(options['undo_file'], 'a', encoding='utf-8') as undo:
            for decision_id, _, _, evidence in fill:
                result = store.decisions_handle.update_one(
                    {'_id': decision_id, 'evidence': {'$exists': False}},
                    {'$set': {'evidence': evidence, 'evidence_recorded_at': now,
                              'evidence_recorded_by': recorded_by}})
                if result.modified_count:
                    undo.write(f'{decision_id}\n')
                    written += result.modified_count
        self.stdout.write(f'{written} decision(s) filled in; ids appended to {options["undo_file"]}')
