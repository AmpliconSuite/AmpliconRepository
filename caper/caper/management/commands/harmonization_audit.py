"""Print the harmonization coverage report, for a person or an agent deciding what to work on.

Read-only: the same report the admin harmonization page shows, from the same
code. Per project, the samples, the unreviewed samples (added or renamed since
the project was last marked reviewed) and, per field, the share of samples
resolved and how many are missing, unmappable or conflicting, and the known
sources not fetched (fields whose better metadata is at a known place we have
chosen not to get for now), so a gap with a known, deferred source reads apart
from a gap nobody has looked into. Projects marked
not maintained are listed apart with the note saying why; other private
projects are counted, not named.

    manage.py harmonization_audit
    manage.py harmonization_audit --json

Text mode is compact tables; ``--json`` is the whole report. The command
writes nothing, so it needs no operator lock. Starting Django is another
matter: on a server, run it the way any manage.py command is run there.
"""

import datetime
import json

from django.core.management.base import BaseCommand

from caper.harmonize import coverage

ABSENCES = ('missing', 'unmappable', 'conflicting')

# Short column labels for the text table, same order as coverage.FIELDS.
SHORT = {'cancer_type': 'ct', 'tissue': 'tis', 'idh_status': 'IDH', 'h3_status': 'H3',
         'codel_1p19q': '1p19q', 'specimen_site': 'site', 'specimen_kind': 'kind', 'model': 'model',
         'disease_state': 'dis', 'species': 'spec', 'sex': 'sex', 'age': 'age', 'pediatric': 'ped',
         'overall_survival': 'OS', 'progression_free_survival': 'PFS', 'assay_strategy': 'strat',
         'assay_analyte': 'anal', 'assay_resolution': 'res', 'assay_read_type': 'read'}


def _default(value):
    if isinstance(value, datetime.datetime):
        return value.isoformat() + 'Z' if value.tzinfo is None else value.isoformat()
    return str(value)


def _when(value):
    return f'{value:%Y-%m-%d}' if value else 'never'


class Command(BaseCommand):
    help = 'Print the harmonization coverage report (read-only).'

    def add_arguments(self, parser):
        parser.add_argument('--json', action='store_true', help='Print the whole report as JSON.')

    def handle(self, *args, **options):
        report = coverage.corpus_report()
        if options['json']:
            self.stdout.write(json.dumps(report, default=_default, indent=1, sort_keys=True))
            return
        self._text(report)

    def _text(self, report):
        out = self.stdout.write
        fields = report['fields']
        projects = report['projects']
        out(f"{report['samples']} samples in {len(projects)} projects, {report['unreviewed']} unreviewed; "
            f"{len(report['not_maintained'])} not maintained; {report['not_harmonizable']} other private "
            f"projects not counted; {len(report['failed'])} not harmonized.")

        out('\nBy field, all counted samples:')
        outcomes = list(report['outcomes'])
        out(f"  {'field':<26} {'resolved':>8} " + ' '.join(f'{a:>11}' for a in ABSENCES))
        for row in report['field_rows']:
            counts = dict(zip(outcomes, row['counts']))
            share = '-' if row['share'] is None else f"{row['share']}%"
            out(f"  {row['field']:<26} {share:>8} " + ' '.join(f'{counts[a]:>11}' for a in ABSENCES))

        out('\nBy project, percent of samples resolved per field:')
        name_width = max([len(str(p['project_name'])) for p in projects] + [7])
        name_width = min(name_width, 40)
        out(f"  {'project':<{name_width}} {'id':<24} {'samples':>7} {'unrev':>6} {'reviewed':>10} "
            + ' '.join(f'{SHORT[f]:>5}' for f in fields))
        for p in projects:
            shares = ' '.join(f"{'-' if s is None else round(s):>5}" for s in p['shares'])
            out(f"  {str(p['project_name'])[:name_width]:<{name_width}} {p['project_id']:<24} "
                f"{p['samples']:>7} {p['unreviewed']:>6} {_when(p['reviewed_at']):>10} {shares}")

        out('\nAbsences per project (missing/unmappable/conflicting), fields with any; '
            '[not used] marks a field whose better metadata we have chosen not to use:')
        for p in projects:
            known = {field for k in p['unused_sources'] for field in k['fields']}
            parts = []
            for field in fields:
                counts = p['coverage'].get(field) or {}
                if any(counts.get(a) for a in ABSENCES):
                    parts.append(f"{field} {'/'.join(str(counts.get(a, 0)) for a in ABSENCES)}"
                                 + (' [not used]' if field in known else ''))
            out(f"  {p['project_name']} ({p['project_id']}): {', '.join(parts) or 'none'}")

        listed = [(p, k) for p in projects + report['not_maintained'] for k in p['unused_sources']]
        if listed:
            out('\nBetter metadata we are not using:')
            for p, k in listed:
                out(f"  {p['project_name']} ({p['project_id']}): {', '.join(k['fields'])} at {k['source']}"
                    + (f"; {k['note']}" if k['note'] else '') + f" ({k['by']}, {_when(k['at'])}, mark {k['mark_id']})")

        if report['not_maintained']:
            out('\nNot maintained (left out of everything above):')
            for p in report['not_maintained']:
                out(f"  {p['project_name']} ({p['project_id']}), {p['visibility']}, {p['samples']} samples: "
                    f"{p['note']} ({p['by']}, {_when(p['at'])})")
        if report['failed']:
            out('\nNot harmonized:')
            for p in report['failed']:
                out(f"  {p['project_name']} ({p['project_id']}): {p['status']}"
                    + (f" at {p['stage']}" if p.get('stage') else ''))
