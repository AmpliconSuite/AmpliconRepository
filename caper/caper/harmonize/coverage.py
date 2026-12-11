"""The admin coverage report: what the deterministic stages resolved, per project and field.

Read from what indexing recorded -- each project's manifest carries its
per-field counts and the group registry its review groups -- so the page reads
one small document per project and, for one project's detail, that project's
groups. Nothing is recomputed here and nothing is written.

Review state comes from the review marks and the seen set (``store``): a
project's unreviewed samples are its current samples first seen after its
lineage's last ``reviewed`` mark, and a project marked ``not_maintained`` is
listed apart, outside the table and the totals. Each project also carries its
open ``unused_source`` marks: fields whose better metadata is at a known source
we are not fetching now. The lineage and visibility of each project are read
from its document, which the manifest does not carry.
"""

import datetime

from ..feature_index import manifest_handle
from ..utils import collection_handle
from ..visibility import normalize_visibility_field
from . import store
from .indexing import EVIDENCE_FIELDS, chain_of
from .store import groups_handle

# A project's current sample names are read from its review groups for this
# field. Every harmonized sample is in exactly one group per evidence field,
# and indexing writes the groups and extends the seen set from the same
# samples in the same call, so these are the names the seen set was given. A
# field has at most one group per sample, and samples sharing evidence share
# one, where the sample index holds a document per sample. Groups exist for reviewable projects only, which are the only
# projects whose samples are reviewed.
SAMPLES_FIELD = 'cancer_type'
assert SAMPLES_FIELD in EVIDENCE_FIELDS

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


def _lineages(project_ids):
    """``{project id: (chain id, visibility)}`` read from the project documents.

    A project whose document is gone keeps its own id as its chain, as
    ``chain_of`` would give it, and no visibility.
    """
    found = {pid: (str(pid), None) for pid in project_ids}
    if found:
        for doc in collection_handle.find({'_id': {'$in': list(found)}}, {'version_chain_id': 1, 'private': 1}):
            found[doc['_id']] = (chain_of(doc), normalize_visibility_field(doc.get('private')))
    return found


def _current_samples(project_ids):
    """``{project id: set of sample names}`` from each project's review groups for SAMPLES_FIELD."""
    found = {pid: set() for pid in project_ids}
    if found:
        for group in groups_handle.find({'project_id': {'$in': list(found)}, 'field': SAMPLES_FIELD},
                                        {'project_id': 1, 'sample_names': 1}):
            found[group['project_id']].update(group.get('sample_names') or [])
    return found


def _unreviewed(names, first_seen, reviewed_at):
    """``[(name, first_seen_at)]`` of *names* first seen after *reviewed_at*.

    Without a reviewed mark every sample is unreviewed, and so is a sample the
    seen set lacks (the drift check reports that gap as ``seen_missing``).
    """
    found = []
    for name in names:
        seen_at = first_seen.get(name)
        if reviewed_at is None or seen_at is None or seen_at > reviewed_at:
            found.append((name, seen_at))
    return found


def corpus_report():
    """Every indexed project's harmonization status and per-field share resolved, plus corpus totals.

    Each project row carries its unreviewed sample count and its last review.
    Projects marked not maintained are listed in ``not_maintained`` instead,
    private ones included, and count toward nothing else.
    """
    projects, failed, totals = [], [], {field: {} for field in FIELDS}
    not_maintained = []
    not_harmonizable = 0
    manifests = list(manifest_handle.find({}, {'project_id': 1, 'project_name': 1, 'harmonization': 1}))
    lineages = _lineages([manifest['project_id'] for manifest in manifests])
    marks = store.current_marks({chain for chain, _ in lineages.values()})
    for manifest in manifests:
        record = manifest.get('harmonization') or {}
        status = record.get('status')
        chain, visibility = lineages[manifest['project_id']]
        mark = marks[chain]
        if not mark['maintained']:
            not_maintained.append({'project_id': str(manifest['project_id']),
                                   'project_name': manifest.get('project_name'),
                                   'visibility': visibility,
                                   'samples': record.get('samples') or 0,
                                   'note': mark['maintained_note'],
                                   'by': mark['maintained_by'],
                                   'at': mark['maintained_at'],
                                   'unused_sources': mark['unused_sources']})
            continue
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
            '_id': manifest['project_id'],
            'project_name': manifest.get('project_name'),
            'version_chain_id': chain,
            'visibility': visibility,
            'samples': samples,
            'groups': record.get('groups'),
            'shares': [_share(_resolved(coverage.get(field) or {}), samples) for field in FIELDS],
            'coverage': {field: dict(coverage.get(field) or {}) for field in FIELDS},
            'reviewed_at': mark['reviewed_at'],
            'reviewed_by': mark['reviewed_by'],
            'unused_sources': mark['unused_sources'],
        })

    # Only lineages with a reviewed mark need the seen set: without one every
    # current sample is unreviewed.
    names = _current_samples([p['_id'] for p in projects])
    first_seen = store.sample_first_seen({p['version_chain_id'] for p in projects if p['reviewed_at']})
    for project in projects:
        project['unreviewed'] = len(_unreviewed(names[project.pop('_id')],
                                                first_seen.get(project['version_chain_id'], {}),
                                                project['reviewed_at']))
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
        'not_maintained': sorted(not_maintained, key=lambda p: str(p['project_name'])),
        'not_harmonizable': not_harmonizable,
        'samples': samples,
        'unreviewed': sum(p['unreviewed'] for p in projects),
        'field_rows': field_rows,
    }


def _evidence_text(group):
    return '; '.join(f"{e['column']}: {e['raw_value']}" for e in group.get('evidence') or []) or '(none)'


def project_report(project_id, limit=200):
    """One project's per-field outcomes, its unmappable evidence and its conflicting groups.

    Unmappable and conflicting groups are listed largest first, up to *limit*
    each, with the evidence that put them there. Also the project's review
    state: its last review, whether it is maintained, and its unreviewed
    samples, most recently first seen first (a sample the seen set lacks
    first of all), up to *limit*.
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

    chain, visibility = _lineages([project_id])[project_id]
    mark = store.current_marks([chain])[chain]
    names = _current_samples([project_id])[project_id]
    first_seen = store.sample_first_seen([chain])[chain] if names and mark['reviewed_at'] else {}
    unreviewed = sorted(_unreviewed(names, first_seen, mark['reviewed_at']))
    # Stable, so names stay in order within one first-seen time.
    unreviewed.sort(key=lambda u: (u[1] is None, u[1] or datetime.datetime.min), reverse=True)
    return {
        'project_id': str(project_id),
        'project_name': manifest.get('project_name'),
        'version_chain_id': chain,
        'visibility': visibility,
        'reviewable': record.get('reviewable'),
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
        'reviewed_at': mark['reviewed_at'],
        'reviewed_by': mark['reviewed_by'],
        'maintained': mark['maintained'],
        'maintained_note': mark['maintained_note'],
        'maintained_by': mark['maintained_by'],
        'maintained_at': mark['maintained_at'],
        'unused_sources': mark['unused_sources'],
        'all_fields': FIELDS,
        'unreviewed': [{'name': name, 'first_seen_at': seen_at} for name, seen_at in unreviewed[:limit]],
        'unreviewed_total': len(unreviewed),
        'limit': limit,
    }
