"""Record human decisions on harmonized values, then reindex the project.

A decision sets one sample's value for a field by hand and outranks every
source, without changing the sample's metadata: the source's own text stays as
it was uploaded, and the decision records who made it, on what basis and why.
It is the way to settle a sample whose sources disagree -- an HMF biopsy whose
recorded primary site and published curation name different cancers, say --
where no rule could choose without guessing. Decisions are kept per lineage, so
they carry to the project's later versions.

    manage.py harmonization_decide <project id> --decided-by <username> --file decisions.tsv
    manage.py harmonization_decide <project id> --decided-by <username> --file decisions.tsv --apply

The file is tab-separated with a header: ``sample_name``, ``value``, ``basis``
(shown_evidence, publication, lab_records or other), ``note`` (required for
other) and, optionally, ``confidence`` (high, medium or low; blank for a plain
human value). ``--field`` names the field decided: ``cancer_type`` (the
default; the value is an OncoTree code), ``specimen_kind`` (one of the specimen
kinds), ``disease_state`` (one of the disease states), ``assay_analyte`` (one
of the analytes), or a glioma marker: ``idh_status`` (mutant, wildtype),
``h3_status`` (k27_altered, g34_mutant, wildtype) or ``codel_1p19q``
(codeleted, non_codeleted). The cancer type reads a decided IDH status as it
reads a stated one, so a decision can move a legacy GBM to GB or ASTR. A row whose sample_name is ``*`` is a decision about every
sample of the project: it fills the field wherever a sample's own metadata gives
no value, and a sample's own decision outranks it. Without ``--apply`` nothing is written: every
row is checked and each sample's value now and after the decision is printed.
``--revert`` ends the listed samples' standing decisions instead; their
evidence decides again. With ``--apply`` the decisions are appended and the
project is reindexed, under the operator lock. Each decision keeps the
evidence it was made on, so that the sample page can show a decision whose
sample's metadata was edited afterwards.
"""

import csv
import datetime
import os

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.test import RequestFactory

from bson import ObjectId
from bson.errors import InvalidId

from caper import feature_index, ops_lock
from caper.harmonize import indexing, store
from caper.harmonize.evidence import sample_columns
from caper.harmonize.normalize import fold
from caper.harmonize.resolve import (DECIDABLE_FIELDS, DECISION_CONFIDENCES, PROJECT_WIDE,
                                     sample_decisions)
from caper.utils import collection_handle_primary


def _code_of(record):
    value = record.get('value')
    if isinstance(value, dict):
        return value.get('code')
    return value if value is not None else f"({record.get('absence_reason')})"


class Command(BaseCommand):
    help = 'Record human decisions on harmonized values for one project, then reindex it.'

    def add_arguments(self, parser):
        parser.add_argument('project_id', help='The project the decisions are made on.')
        parser.add_argument('--file', required=True,
                            help='Tab-separated decisions: sample_name, value, basis, note, '
                                 'and optionally confidence.')
        parser.add_argument('--field', default='cancer_type', choices=DECIDABLE_FIELDS)
        parser.add_argument('--decided-by', required=True,
                            help='Username of the person accountable for the decisions: '
                                 'an admin, or a member of the project.')
        parser.add_argument('--revert', action='store_true',
                            help='End the listed samples\' standing decisions instead.')
        parser.add_argument('--expect-db', required=True,
                            help='The database name this must run against (caper, caper-dev).')
        parser.add_argument('--apply', action='store_true',
                            help='Write the decisions and reindex. Without it, check and report only.')
        ops_lock.add_no_lock_argument(parser)

    def handle(self, *args, **options):
        db = collection_handle_primary.database
        if db.name != options['expect_db']:
            raise CommandError(f"connected to {db.name!r}, expected {options['expect_db']!r}")
        try:
            project_id = ObjectId(options['project_id'])
        except (InvalidId, TypeError):
            raise CommandError(f"not a project id: {options['project_id']!r}")
        query = dict(feature_index.indexable_projects_query(), _id=project_id)
        project = collection_handle_primary.find_one(query, feature_index.INDEX_SOURCE_PROJECTION)
        if project is None:
            raise CommandError(f'{project_id} is not an indexable project')
        # A private project is harmonized for its members, and a decision on
        # it applies like any other; it only stays out of review.
        user = self._decider(project, options['decided_by'])

        field = options['field']
        rows = self._read(options['file'], options['revert'])
        samples = indexing.samples_of_project(project)
        resolver = feature_index.harmonization_resolver()
        chain = indexing.chain_of(project)
        standing = store.current_decisions(chain)
        build = indexing.project_build(project)

        problems = []
        if PROJECT_WIDE in samples:
            problems.append(f'a sample is named {PROJECT_WIDE!r}, which marks a decision about the whole project')
        for row in rows:
            name = row['sample_name']
            if name != PROJECT_WIDE and name not in samples:
                problems.append(f'{name}: not a sample of this project')
                continue
            if options['revert']:
                if field not in standing.get(name, {}):
                    problems.append(f'{name}: has no standing {field} decision to revert')
                continue
            _, error = resolver.decision_value(field, row['value'])
            if error:
                problems.append(f'{name}: {error}')
            if row['confidence'] and row['confidence'] not in DECISION_CONFIDENCES:
                problems.append(f"{name}: confidence {row['confidence']!r} is not one of "
                                f"{', '.join(DECISION_CONFIDENCES)}")
            if row['basis'] not in store.DECISION_BASES:
                problems.append(f"{name}: basis {row['basis']!r} is not one of {', '.join(store.DECISION_BASES)}")
            elif row['basis'] == 'other' and not row['note']:
                problems.append(f'{name}: basis other needs a note')
        names = [row['sample_name'] for row in rows]
        repeated = sorted({n for n in names if names.count(n) > 1})
        if repeated:
            problems.append(f"listed more than once: {', '.join(repeated)}")
        if problems:
            for problem in problems:
                self.stderr.write(problem)
            raise CommandError(f'{len(problems)} problem(s); nothing written')

        now = datetime.datetime.utcnow()
        recorded_by = os.environ.get('OPS_LOCK_HOLDER') or 'manage.py harmonization_decide'
        # A whole-project row is shown against every sample; a sample row against its own.
        whole = any(row['sample_name'] == PROJECT_WIDE for row in rows)
        shown = sorted(samples) if whole else [row['sample_name'] for row in rows]
        columns_of = {name: sample_columns(samples[name], build, name, resolver.rules.sample_identities)
                      for name in shown}
        before_of = {name: resolver.resolve(columns, sample_decisions(standing, name))
                     for name, columns in columns_of.items()}
        decisions = []
        for row in rows:
            decision = {
                'version_chain_id': chain,
                'project_id': project_id,
                'sample_name': row['sample_name'],
                'field': field,
                'action': 'revert' if options['revert'] else 'correct',
                'value': None if options['revert'] else self._stored_value(resolver, field, row['value']),
                'basis': None if options['revert'] else row['basis'],
                'confidence': None if options['revert'] else (row['confidence'] or None),
                'note': row['note'] or None,
                'decided_by': user.username,
                'recorded_by': recorded_by,
                'decided_at': now,
            }
            if row['sample_name'] == PROJECT_WIDE:
                decision['scope'] = 'project'
                if not options['revert']:
                    decision['evidence'] = []
            elif not options['revert']:
                # The text the decision was made on, so that a later edit to
                # the sample's metadata shows the decision as made on other text.
                decision['evidence'] = before_of[row['sample_name']][field].get('evidence') or []
            decisions.append(decision)

        self.stdout.write(f"{project.get('project_name')} ({project_id}), lineage {chain}, database {db.name}")
        self.stdout.write(f"{len(decisions)} {'revert' if options['revert'] else 'decision'}(s) on {field}, "
                          f"decided by {user.username}")
        after_standing = {name: dict(fields) for name, fields in standing.items()}
        for decision in decisions:
            fields = after_standing.setdefault(decision['sample_name'], {})
            fields.pop(field, None)
            if decision['action'] == 'correct':
                fields[field] = decision
        moves = {}
        for name in shown:
            before = before_of[name]
            after = resolver.resolve(columns_of[name], sample_decisions(after_standing, name))
            if field == 'cancer_type':
                tissue = f", tissue {_code_of(before['tissue'])} -> {_code_of(after['tissue'])}"
            elif field == 'idh_status':
                tissue = (f", cancer_type {_code_of(before['cancer_type'])} -> "
                          f"{_code_of(after['cancer_type'])}")
            else:
                tissue = ''
            line = (f"{field} {_code_of(before[field])} -> {_code_of(after[field])}{tissue}"
                    + (f"  [{after[field]['decision_error']}]" if after[field].get('decision_error') else ''))
            moves.setdefault(line, []).append(name)
        if whole:
            # Every sample is shown: one line per outcome, with its count.
            for line, names in sorted(moves.items(), key=lambda item: -len(item[1])):
                self.stdout.write(f"  {len(names)} sample(s): {line}  (e.g. {', '.join(names[:3])})")
        else:
            for line, names in moves.items():
                for name in names:
                    self.stdout.write(f'  {name}: {line}')

        if not options['apply']:
            self.stdout.write('dry run: nothing written (add --apply)')
            return
        ops_lock.require(db, 'manage.py harmonization_decide', options['no_lock'])
        written = store.record_decisions(decisions)
        self.stdout.write(f'{written} decision(s) recorded')
        rows_written = feature_index.reindex_from_source(project_id)
        self.stdout.write(f'reindexed: {rows_written} rows')

    @staticmethod
    def _decider(project, username):
        """The user accountable for the decisions: an admin, or a member of the project."""
        from caper.views import is_user_a_project_member

        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            raise CommandError(f'no user {username!r}')
        request = RequestFactory().get('/')
        request.user = user
        if not (user.is_staff or is_user_a_project_member(project, request)):
            raise CommandError(f'{username!r} is neither an admin nor a member of this project')
        return user

    @staticmethod
    def _stored_value(resolver, field, stated):
        """What a decision stores: the release's own spelling of a code, or the disease state."""
        if field == 'cancer_type':
            return resolver.tree.by_code[fold(stated)]
        return stated

    @staticmethod
    def _read(path, revert):
        wanted = ('sample_name',) if revert else ('sample_name', 'value', 'basis')
        with open(path, newline='', encoding='utf-8') as handle:
            reader = csv.DictReader(handle, delimiter='\t')
            missing = [c for c in wanted if c not in (reader.fieldnames or [])]
            if missing:
                raise CommandError(f"{path}: missing column(s) {', '.join(missing)}")
            rows = [{key: (row.get(key) or '').strip()
                     for key in ('sample_name', 'value', 'basis', 'note', 'confidence')}
                    for row in reader]
        rows = [row for row in rows if row['sample_name']]
        if not rows:
            raise CommandError(f'{path}: no decisions')
        return rows
