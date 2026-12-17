"""What indexing stores for one project: harmonized values per sample, and the review groups.

Pure, like ``resolve``: a project document and a resolver in, plain data out.
``feature_index`` writes the result; ``store`` keeps the group registry and the
seen set.

Every project the indexer reaches (current, not-deleted versions) is
harmonized, private ones included: the values sit on index rows, which every
reader filters by access, so a private project's members can search their own
samples by them. Only a reviewable project (public or hidden_public) has review
groups and a seen set, the reviewers' material; a project made private loses its
groups in the same reindex that changes its rows' visibility, and keeps its
values.

Samples are read the way the read API presents them, since that is what the
public baseline measured: per sample name, the sheet's columns from the first
row that has them, and each per-row field (``Cancer_type``, the reference
build, the reconstruction tool) from the first row that has it. A sample with
no feature rows reads them from ``sample_data``, which is where the indexer
reads its metadata too; the API lists no rows for such a sample, so the
public baseline does not count it.
"""

import hashlib
import json
from collections import Counter, namedtuple

from .. import project_samples
from ..sample_metadata_rows import METADATA_KEY, sample_metadata_of
from ..visibility import normalize_visibility_field
from .evidence import FIELDS as EVIDENCE_FIELDS, ROW_FIELD_COLUMNS, extract, sample_columns
from .resolve import sample_decisions
from .vocab import ASSAY_PARTS, MARKERS

REVIEWABLE_VISIBILITY = ('public', 'hidden_public')

# Per-row fields the evidence reads, besides the sheet columns. Stored
# documents spell keys with spaces or underscores; both are read.
ROW_FIELDS = tuple(ROW_FIELD_COLUMNS) + ('Reference_version', 'Reconstruction_tool')

# Rank of a value's confidence, highest best, for the confidence filter. A
# human value without a confidence label outranks every source that has one; a
# decision that states its confidence ranks as that confidence.
CONFIDENCE_FILTER_RANK = {'low': 1, 'medium': 2, 'high': 3}
HUMAN_RANK = 4

Harmonized = namedtuple('Harmonized', 'samples groups coverage')


def reviewable(project):
    """Whether a project's samples go to review: public or hidden_public.

    Private projects are harmonized too, but their labels never enter the
    review groups, which reviewers (and, later, the curator) read across projects.
    """
    return normalize_visibility_field(project.get('private')) in REVIEWABLE_VISIBILITY


def chain_of(project):
    """The lineage a project's groups and seen set are keyed by.

    A project written before chains existed has none; its own id stands in,
    which is what its chain id would be had it been assigned.
    """
    return str(project.get('version_chain_id') or project.get('_id'))


def project_build(project):
    return project.get('Genome_build') or project.get('reference_genome') or None


def _row_get(row, field):
    for key in (field, field.replace('_', ' ')):
        value = row.get(key)
        if value not in (None, ''):
            return value
    return None


def samples_of_project(project):
    """``{sample name: {'metadata': {...}, <row field>: value}}``, as ``sample_columns`` reads it."""
    from ..feature_index import sample_name_of

    runs = project_samples.rows(project)
    if not isinstance(runs, dict):
        return {}
    cached = {row.get('Sample_name'): row for row in project.get('sample_data') or []
              if isinstance(row, dict) and row.get('Sample_name')}
    samples = {}
    for run_key in sorted(runs):
        features = [f for f in runs[run_key] or [] if isinstance(f, dict)]
        if features:
            named = next((f for f in features if f.get('Sample_name') not in (None, '')), {})
            name = sample_name_of(named, run_key)
            sources = features
            metadata = sample_metadata_of(features)
        else:
            name = str(run_key)
            row = cached.get(run_key) or {}
            sources = [row]
            metadata = row.get(METADATA_KEY)
        sample = samples.setdefault(name, {'metadata': {}})
        for field in ROW_FIELDS:
            if field in sample:
                continue
            value = next((v for v in (_row_get(s, field) for s in sources) if v is not None), None)
            if value is not None:
                sample[field] = value
        if isinstance(metadata, dict) and metadata and not sample['metadata']:
            sample['metadata'] = metadata
    return samples


def group_id(chain_id, field, key):
    """A stable id for one review group: same lineage, field and evidence, same id."""
    encoded = json.dumps([chain_id, field, [list(item) for item in key]],
                         separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hashlib.sha1(encoded).hexdigest()


def _code(record):
    value = record['value']
    return value.get('code') if isinstance(value, dict) else None


def _groupings(record, rules):
    value = record['value']
    if not isinstance(value, dict):
        return []
    path = set(value.get('path') or [])
    legacy = value.get('legacy_label')
    return [g['name'] for g in rules.groupings
            if path & set(g.get('subtrees') or []) or (legacy and legacy in (g.get('legacy_labels') or []))]


def _confidence_rank(record):
    if record['value'] is None:
        return None
    if record['source'] == 'human' and not record.get('confidence'):
        return HUMAN_RANK
    return CONFIDENCE_FILTER_RANK.get(record['confidence'])


def flat_values(records, rules):
    """The indexable part of one sample's harmonized values: scalars and arrays a filter matches.

    ``None`` wherever the field has no value; ``absent`` names why, as
    ``field:reason``, because absence is a value a search can ask for.
    """
    value = {field: record['value'] for field, record in records.items()}
    species, age, survival = value['species'], value['age'], value['overall_survival']
    ranks = [rank for rank in map(_confidence_rank, records.values()) if rank is not None]
    flat = {
        'cancer_type': _code(records['cancer_type']),
        'cancer_type_path': list((value['cancer_type'] or {}).get('path') or []),
        'groupings': _groupings(records['cancer_type'], rules),
        'tissue': value['tissue'],
        'specimen_kind': value['specimen_kind'],
        'specimen_site': value['specimen_site'],
        'disease_state': value['disease_state'],
        'species': species['taxon_id'] if species else None,
        'sex': value['sex'],
        'age_years': age['years'] if age else None,
        'pediatric': value['pediatric'],
        'has_os': survival is not None,
        **{part: value[part] for part in ASSAY_PARTS},
        **{marker: value[marker] for marker in MARKERS},
        'min_confidence_rank': min(ranks) if ranks else None,
        'absent': sorted(f"{field}:{record['absence_reason']}"
                         for field, record in records.items() if record['value'] is None),
    }
    return flat


def _outcome(record):
    """``(value, absence, source, confidence, rule)``: how a group's sample came out, hashable."""
    rule = record['rule']
    return (json.dumps(record['value'], sort_keys=True, default=str), record['absence_reason'],
            record['source'], record['confidence'],
            tuple(rule) if isinstance(rule, list) else rule)


def coverage_outcome(record):
    """One label per record for the coverage summary: the source, or why there is no value."""
    if record['value'] is None:
        return record['absence_reason']
    if record['source'] == 'synonym':
        return f"synonym/{record['confidence']}"
    return record['source']


def harmonize_project(project, resolver, decisions=None):
    """Harmonized values, review groups and coverage for one project.

    *decisions* is ``store.current_decisions`` for the project's lineage:
    ``{sample name: {field: decision}}``. A decision changes its sample's value,
    not the sample's evidence, so groups are keyed as they would be without it.

    ``samples``   ``{sample name: {'flat': ..., 'records': ...}}``
    ``groups``    one dict per (field, evidence) group, with its samples and
                  how they came out; usually one outcome, but a field that
                  reads another field's value (survival reads the specimen
                  kind) can split a group
    ``coverage``  ``{field: {outcome: samples}}``, outcome as ``coverage_outcome``
    """
    chain_id = chain_of(project)
    build = project_build(project)
    cache, samples = {}, {}
    groups = {}
    coverage = {}
    decisions = decisions or {}
    for name, sample in samples_of_project(project).items():
        columns = sample_columns(sample, build, name, resolver.rules.sample_identities)
        decided = sample_decisions(decisions, name)
        key = (tuple(sorted(columns.items())),
               tuple(sorted((field, json.dumps(d, sort_keys=True, default=str))
                            for field, d in decided.items())))
        if key not in cache:
            records = resolver.resolve(columns, decided)
            cache[key] = (records, flat_values(records, resolver.rules), extract(columns))
        records, flat, evidence = cache[key]
        samples[name] = {'flat': flat, 'records': records}
        for field, record in records.items():
            outcome = coverage_outcome(record)
            counts = coverage.setdefault(field, {})
            counts[outcome] = counts.get(outcome, 0) + 1
        for field in EVIDENCE_FIELDS:
            item = evidence[field]
            gid = group_id(chain_id, field, item.key)
            group = groups.get(gid)
            if group is None:
                group = groups[gid] = {
                    'group_id': gid,
                    'version_chain_id': chain_id,
                    'field': field,
                    'key': [list(part) for part in item.key],
                    'evidence': [{'column': column, 'raw_value': raw} for column, raw, _ in item.items],
                    'sample_names': [],
                    '_outcomes': Counter(),
                    '_records': {},
                }
            group['sample_names'].append(name)
            outcome = _outcome(records[field])
            group['_outcomes'][outcome] += 1
            group['_records'].setdefault(outcome, records[field])
    for group in groups.values():
        outcomes = group.pop('_outcomes')
        first = group.pop('_records')
        group['sample_count'] = len(group['sample_names'])
        group['outcomes'] = [
            {'value': first[outcome]['value'], 'absence_reason': first[outcome]['absence_reason'],
             'source': first[outcome]['source'], 'confidence': first[outcome]['confidence'],
             'rule': first[outcome]['rule'], 'samples': count}
            for outcome, count in outcomes.most_common()]
        group['review_status'] = 'unreviewed'
    return Harmonized(samples, sorted(groups.values(), key=lambda g: (g['field'], g['group_id'])),
                      coverage)


def groups_digest(groups):
    """What the manifest records of a project's groups, for the drift check to compare."""
    encoded = json.dumps(sorted((g['group_id'], g['sample_count']) for g in groups),
                         separators=(',', ':')).encode('utf-8')
    return hashlib.sha1(encoded).hexdigest()
