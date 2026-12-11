"""The admin coverage report: what the deterministic stages resolved, per project and field.

Read from what indexing recorded -- each project's manifest carries its
per-field counts and the group registry its review groups -- so the page reads
one small document per project and, for one project's detail, that project's
groups. Nothing is recomputed here and nothing is written.
"""

from ..feature_index import manifest_handle
from .store import groups_handle

# Record fields in the order the resolver produces them.
FIELDS = ('cancer_type', 'tissue', 'idh_status', 'h3_status', 'codel_1p19q',
          'specimen_site', 'specimen_kind', 'model', 'disease_state',
          'species', 'sex', 'age', 'pediatric', 'overall_survival', 'progression_free_survival',
          'assay_strategy', 'assay_analyte', 'assay_resolution', 'assay_read_type')

# Outcomes as indexing.coverage_outcome labels them: values first, then absences.
VALUE_OUTCOMES = ('id_lookup', 'column', 'synonym/high', 'synonym/medium', 'site_default',
                  'human', 'curator', 'project_inference')
ABSENCE_OUTCOMES = ('conflicting', 'unmappable', 'missing', 'not_applicable')
OUTCOMES = VALUE_OUTCOMES + ABSENCE_OUTCOMES

# Column headings for the by-project table, which has a column per field: the
# specimen, survival and assay fields sit under a shared heading with short
# labels, so nineteen columns fit a screen. Same order as FIELDS.
FIELD_GROUPS = (
    (None, (('cancer_type', 'cancer type'), ('tissue', 'tissue'))),
    ('glioma', (('idh_status', 'IDH'), ('h3_status', 'H3'), ('codel_1p19q', '1p/19q'))),
    ('specimen', (('specimen_site', 'site'), ('specimen_kind', 'kind'))),
    (None, (('model', 'model'), ('disease_state', 'disease state'), ('species', 'species'),
            ('sex', 'sex'), ('age', 'age'), ('pediatric', 'pediatric'))),
    ('survival', (('overall_survival', 'OS'), ('progression_free_survival', 'PFS'))),
    ('assay', (('assay_strategy', 'strategy'), ('assay_analyte', 'analyte'),
               ('assay_resolution', 'resolution'), ('assay_read_type', 'read type'))),
)


def _field_headers():
    """The two header rows: ungrouped fields span both, a group's name spans its fields."""
    top, sub = [], []
    for group, members in FIELD_GROUPS:
        if group is None:
            top.extend({'field': field, 'label': label, 'rowspan': 2} for field, label in members)
        else:
            top.append({'label': group, 'colspan': len(members)})
            sub.extend({'field': field, 'label': label} for field, label in members)
    return top, sub


def _share(count, total):
    return round(100.0 * count / total, 1) if total else None


def _resolved(counts):
    return sum(counts.get(outcome, 0) for outcome in VALUE_OUTCOMES)


def corpus_report():
    """Every indexed project's harmonization status and per-field share resolved, plus corpus totals."""
    projects, failed, totals = [], [], {field: {} for field in FIELDS}
    not_harmonizable = 0
    for manifest in manifest_handle.find({}, {'project_id': 1, 'project_name': 1, 'harmonization': 1}):
        record = manifest.get('harmonization') or {}
        status = record.get('status')
        # Private projects are harmonized, but this report is the public
        # corpus's, and it names projects. Before private projects were
        # harmonized their record said not_harmonizable.
        if status == 'not_harmonizable' or record.get('reviewable') is False:
            not_harmonizable += 1
            continue
        if status != 'ok':
            failed.append({'project_id': str(manifest['project_id']),
                           'project_name': manifest.get('project_name'),
                           'status': status or 'not indexed under this schema',
                           'stage': record.get('stage'), 'error': record.get('error')})
            continue
        samples = record.get('samples') or 0
        coverage = record.get('coverage') or {}
        for field in FIELDS:
            for outcome, count in (coverage.get(field) or {}).items():
                totals[field][outcome] = totals[field].get(outcome, 0) + count
        projects.append({
            'project_id': str(manifest['project_id']),
            'project_name': manifest.get('project_name'),
            'samples': samples,
            'groups': record.get('groups'),
            'shares': [_share(_resolved(coverage.get(field) or {}), samples) for field in FIELDS],
        })
    samples = sum(p['samples'] for p in projects)
    field_rows = [{
        'field': field,
        'counts': [totals[field].get(outcome, 0) for outcome in OUTCOMES],
        'share': _share(_resolved(totals[field]), samples),
    } for field in FIELDS]
    header_top, header_sub = _field_headers()
    return {
        'fields': FIELDS,
        'header_top': header_top,
        'header_sub': header_sub,
        'outcomes': OUTCOMES,
        'first_absence': len(VALUE_OUTCOMES),
        'projects': sorted(projects, key=lambda p: (-p['samples'], str(p['project_name']))),
        'failed': failed,
        'not_harmonizable': not_harmonizable,
        'samples': samples,
        'field_rows': field_rows,
    }


def _evidence_text(group):
    return '; '.join(f"{e['column']}: {e['raw_value']}" for e in group.get('evidence') or []) or '(none)'


def project_report(project_id, limit=200):
    """One project's per-field outcomes, its unmappable evidence and its conflicting groups.

    Unmappable and conflicting groups are listed largest first, up to *limit*
    each, with the evidence that put them there.
    """
    manifest = manifest_handle.find_one({'project_id': project_id},
                                        {'project_name': 1, 'harmonization': 1}) or {}
    record = manifest.get('harmonization') or {}
    coverage = record.get('coverage') or {}
    samples = record.get('samples') or 0
    fields = [{'field': field,
               'counts': [(coverage.get(field) or {}).get(outcome, 0) for outcome in OUTCOMES],
               'share': _share(_resolved(coverage.get(field) or {}), samples)}
              for field in FIELDS]

    def listed(reason):
        found = []
        for group in groups_handle.find({'project_id': project_id, 'outcomes.absence_reason': reason},
                                        {'field': 1, 'evidence': 1, 'outcomes': 1, 'sample_count': 1}):
            count = sum(o['samples'] for o in group['outcomes'] if o.get('absence_reason') == reason)
            found.append({'field': group['field'], 'evidence': _evidence_text(group), 'samples': count})
        found.sort(key=lambda g: (-g['samples'], g['field'], g['evidence']))
        return found[:limit], len(found)

    unmappable, unmappable_total = listed('unmappable')
    conflicting, conflicting_total = listed('conflicting')
    return {
        'project_id': str(project_id),
        'project_name': manifest.get('project_name'),
        'status': record.get('status'),
        'rules_version': record.get('rules_version'),
        'release': record.get('release'),
        'samples': samples,
        'groups': record.get('groups'),
        'outcomes': OUTCOMES,
        'first_absence': len(VALUE_OUTCOMES),
        'field_rows': fields,
        'unmappable': unmappable,
        'unmappable_total': unmappable_total,
        'conflicting': conflicting,
        'conflicting_total': conflicting_total,
        'limit': limit,
    }
