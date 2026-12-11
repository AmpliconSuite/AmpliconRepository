"""Standardized values as the site shows and exports them: the sample page and the metadata TSV.

The records shown are the ones the sample index stores (``indexing``), after
``query.public_records`` has taken out who decided. Nothing here resolves
anything; it only words what resolution recorded. The uploader's own metadata
is shown and exported unchanged beside these values, never replaced by them.
"""

from . import query

# The fields in the order the page lists and the TSV exports them. Their words
# are the search page's (``query.FIELD_LABELS``), so the two pages name a field
# alike.
FIELDS = tuple((field, query.FIELD_LABELS[field]) for field in (
    'cancer_type', 'tissue', 'idh_status', 'h3_status', 'codel_1p19q',
    'specimen_kind', 'specimen_site', 'disease_state', 'model',
    'species', 'sex', 'age', 'pediatric', 'overall_survival', 'progression_free_survival',
    'assay_strategy', 'assay_analyte', 'assay_resolution', 'assay_read_type'))

# What a value true of every sample on the site rests on, by the resolver's
# rule (``vocab.SITE_ASSAY``, ``vocab.READ_TYPE_WITHOUT_TOOL``). These are facts
# about what the site holds, not guesses, so the page says so.
_SITE_FACT_WORDS = {
    'site_assay.assay_strategy': 'Every sample on AmpliconRepository was whole-genome sequenced, '
                                 'unless its metadata or a reviewer says otherwise',
    'site_assay.assay_analyte': 'Every sample on AmpliconRepository is genomic DNA, '
                                'unless its metadata or a reviewer records cell-free DNA',
    'site_assay.assay_resolution': 'Every sample on AmpliconRepository was bulk-sequenced, '
                                   'unless its metadata or a reviewer says otherwise',
    'site_assay.no_tool_recorded': 'Analysed by AmpliconArchitect, which reads short reads '
                                   '(the project was aggregated before the tool was recorded)',
}

_BASIS_WORDS = {
    'shown_evidence': 'the metadata shown',
    'publication': 'the publication',
    'lab_records': 'lab records',
    'other': 'other information',
}

_ABSENCE_WORDS = {
    'missing': 'Not stated',
    'unmappable': 'Not recognised',
    'conflicting': 'The metadata disagrees',
    'not_applicable': 'Does not apply',
}


def _number(value):
    return f'{value:,.0f}' if float(value).is_integer() else f'{value:,}'


def value_text(field, value):
    """A field's value in words, as the sample page shows it."""
    if value is None:
        return ''
    if field == 'cancer_type':
        text = f"{value.get('name')} ({value.get('code')})"
        if value.get('legacy_label'):
            text += f", recorded as {value['legacy_label']}"
        return text
    if field == 'tissue':
        return query.node_text(value)
    if field in query.MARKER_WORDS:
        return query.field_value_label(field, value)
    if field == 'species':
        return value.get('name') or str(value.get('taxon_id'))
    if field == 'model':
        ids = [value.get('cellosaurus_id'), value.get('depmap_id'),
               *(value.get('other_ids') or {}).values()]
        ids = [i for i in ids if i]
        name = value.get('name') or 'Unnamed model'
        return f"{name} ({', '.join(ids)})" if ids else name
    if field == 'age':
        if value.get('years') is not None:
            return f"{_number(value['years'])} years"
        return str(value.get('source_group') or '')
    if field == 'pediatric':
        return 'Under 18' if value else '18 or older'
    if field in ('overall_survival', 'progression_free_survival'):
        text = f"{_number(value['days'])} days" if value.get('days') is not None else ''
        event = value.get('event')
        if event is not None:
            words = (('died', 'alive at last follow-up') if field == 'overall_survival'
                     else ('progressed', 'no progression recorded'))
            text = f"{text} ({words[0] if event else words[1]})".strip()
        return text
    return query.value_label(value)


def _quoted(evidence):
    return '; '.join(f"{item.get('column')}: “{item.get('raw_value')}”" for item in evidence or [])


def source_text(record):
    """Where the value came from, in a sentence."""
    source = record.get('source')
    evidence = record.get('evidence') or []
    rule = str(record.get('rule') or '')
    if source == 'human':
        scope = ' for every sample in this project' if rule.startswith('project_decision:') else ''
        text = f"Decided by a reviewer{scope} from {_BASIS_WORDS.get(record.get('basis'), 'other information')}"
        if record.get('decided_at'):
            text += f" on {record['decided_at']:%Y-%m-%d}" if hasattr(record['decided_at'], 'strftime') \
                else f" on {str(record['decided_at'])[:10]}"
        return text
    if rule.startswith('cancer_type@'):
        return 'Follows from the cancer type'
    if rule.startswith('cancer_type:'):
        return "Follows from the cancer type, whose name states it"
    if rule.startswith('sample_identities'):
        # The evidence names the sample itself; its column is internal.
        names = ', '.join(str(item.get('raw_value')) for item in evidence)
        return f"From the site's reviewed list of named samples ({names})"
    if source == 'site_default':
        return _SITE_FACT_WORDS.get(rule, 'True of every sample on AmpliconRepository, '
                                          'unless its metadata or a reviewer says otherwise')
    if source == 'project_inference':
        return 'Guessed from the project name and description'
    if source == 'curator':
        return 'Suggested by the automated curator'
    if not evidence:
        return ''
    if source == 'column':
        return f'Read from {_quoted(evidence)}'
    if source == 'id_lookup':
        return f'From the identifier {_quoted(evidence)}'
    return f'Matched from {_quoted(evidence)}'


def sample_rows(records):
    """``(rows, not_stated)`` for the sample page.

    ``rows`` holds one entry per field with a value, and per field whose
    metadata said something that could not be used (not recognised, or
    disagreeing), so that an owner sees what did not match. Fields nothing
    stated are named together in ``not_stated`` instead of taking a row each;
    a field that does not apply to the sample (a model for patient tissue) is
    left out.
    """
    rows, not_stated = [], []
    for field, label in FIELDS:
        record = (records or {}).get(field)
        if not record:
            continue
        value = record.get('value')
        if value is None:
            reason = record.get('absence_reason')
            if reason == 'not_applicable' and field == 'cancer_type':
                # Only a non-malignant sample naming no cancer has no cancer type.
                rows.append({'field': field, 'label': label, 'help': query.FIELD_HELP.get(field, ''),
                             'value': None, 'absent': 'Does not apply: a non-malignant sample',
                             'source': ''})
                continue
            if reason == 'not_applicable':
                continue
            if reason == 'missing' or not record.get('evidence'):
                not_stated.append(label)
                continue
            rows.append({'field': field, 'label': label, 'help': query.FIELD_HELP.get(field, ''),
                         'value': None,
                         'absent': _ABSENCE_WORDS.get(reason, 'Not standardized'),
                         'source': _quoted(record.get('evidence'))})
            continue
        confidence = record.get('confidence')
        rows.append({
            'field': field,
            'label': label,
            'help': query.FIELD_HELP.get(field, ''),
            'value': value_text(field, value),
            'source': source_text(record),
            'confidence': confidence,
            'decided': record.get('source') == 'human',
            'note': record.get('note') if record.get('source') == 'human' else None,
            'tentative': confidence == 'low' or record.get('source') == 'project_inference',
            'evidence_changed': bool(record.get('evidence_changed')),
            'decided_on': _quoted(record.get('decided_on')),
            'now': _quoted(record.get('evidence')),
        })
    return rows, not_stated


# ── The metadata TSV ─────────────────────────────────────────────────────────
#
# Values in the form the API reports and filters on (codes, enumeration
# values), one ``_source`` column per field. A source cell is the source and
# its confidence: ``synonym/medium``, ``id_lookup/high``, ``human`` (a person
# decided, stating no confidence) and so on; for a field with no value it is
# why (``missing``, ``unmappable``, ``conflicting``, ``not_applicable``).

def _bool(value):
    return '' if value is None else ('true' if value else 'false')


def _export_values(field, value):
    """``[(column suffix, cell)]`` for one field's value; suffix '' is the field's own column."""
    if field == 'cancer_type':
        value = value or {}
        return [('', value.get('code') or ''), ('_name', value.get('name') or '')]
    if field == 'species':
        return [('', (value or {}).get('name') or '')]
    if field == 'model':
        value = value or {}
        return [('_name', value.get('name') or ''), ('_cellosaurus_id', value.get('cellosaurus_id') or ''),
                ('_depmap_id', value.get('depmap_id') or '')]
    if field == 'age':
        value = value or {}
        years = value.get('years')
        return [('_years', '' if years is None else f'{years:g}'), ('_group', value.get('source_group') or '')]
    if field == 'pediatric':
        return [('', _bool(value))]
    if field in ('overall_survival', 'progression_free_survival'):
        value = value or {}
        days = value.get('days')
        return [('_days', '' if days is None else f'{days:g}'), ('_event', _bool(value.get('event')))]
    return [('', '' if value is None else str(value))]


def export_columns(prefix='std_'):
    """The TSV's standardized columns, in order."""
    columns = []
    for field, _ in FIELDS:
        columns += [f'{prefix}{field}{suffix}' for suffix, _ in _export_values(field, None)]
        columns.append(f'{prefix}{field}_source')
    return columns


def _source_cell(record):
    if record.get('value') is None:
        return record.get('absence_reason') or ''
    source, confidence = record.get('source') or '', record.get('confidence')
    return f'{source}/{confidence}' if confidence else source


def export_cells(records, prefix='std_'):
    """``{column: cell}`` for one sample's records; empty cells for a sample without them."""
    cells = {}
    for field, _ in FIELDS:
        record = (records or {}).get(field) or {}
        for suffix, cell in _export_values(field, record.get('value')):
            cells[f'{prefix}{field}{suffix}'] = cell
        cells[f'{prefix}{field}_source'] = _source_cell(record) if record else ''
    return cells


# ── The project page's metadata summary ─────────────────────────────────────

# The fields whose share standardized the summary lists, in this order.
SUMMARY_FIELDS = ('cancer_type', 'specimen_kind', 'disease_state', 'sex', 'age',
                  'overall_survival', 'assay_analyte', 'assay_read_type')

NOT_STANDARDIZED = 'No standardized cancer type'

# The cancer-type count reads every sample-index document of the project,
# features included, so it is kept per index state: the key carries the
# manifest's digest, which every reindex replaces.
SUMMARY_TTL = 24 * 3600
_SUMMARY_KEY = 'harmonize:project-summary:v1:{}:{}:{}'


def standardized_summary(project_id, max_types):
    """The standardized half of the project page's metadata summary, or None when there is none.

    Counts, never sample rows: the share of samples standardized for each of
    ``SUMMARY_FIELDS``, from the project's manifest, and the samples per
    standardized cancer type, counted on the sample index. None for a
    project the index does not hold or whose harmonization failed.
    """
    from django.core.cache import cache
    from ..feature_index import manifest_handle

    manifest = manifest_handle.find_one({'project_id': project_id}, {'harmonization': 1, 'digest': 1}) or {}
    record = manifest.get('harmonization') or {}
    if record.get('status') != 'ok':
        return None
    digest = manifest.get('digest')
    if not digest:
        # Mid-reindex: count, but do not keep what may be half a project.
        return _standardized_summary(project_id, record, max_types)
    key = _SUMMARY_KEY.format(project_id, digest, max_types)
    summary = cache.get(key)
    if summary is None:
        summary = _standardized_summary(project_id, record, max_types)
        # None is kept as an empty dict, so a project without values is not recounted.
        cache.set(key, summary or {}, SUMMARY_TTL)
    return summary or None


def _standardized_summary(project_id, record, max_types):
    from ..feature_index import project_harmonized_counts
    from .coverage import VALUE_OUTCOMES

    counts = project_harmonized_counts(project_id)
    harmonized = counts['harmonized']
    if not harmonized:
        return None
    coverage = record.get('coverage') or {}
    samples = record.get('samples') or harmonized
    labels = dict(FIELDS)
    fields = []
    for field in SUMMARY_FIELDS:
        outcomes = coverage.get(field) or {}
        valued = sum(n for outcome, n in outcomes.items() if outcome in VALUE_OUTCOMES)
        fields.append({'label': labels[field], 'samples': valued,
                       'share': round(100.0 * valued / samples, 1) if samples else 0.0})
    tree = query._resolver().tree
    types = []
    for code, n in counts['cancer_types'].items():
        if code is None:
            continue
        node = tree.nodes.get(code)
        types.append({'name': f"{node['name']} ({code})" if node else code, 'code': code, 'count': n,
                      'searchable': True})
    types.sort(key=lambda entry: (-entry['count'], entry['name']))
    total_types = len(types)
    truncated = total_types > max_types
    types = types[:max_types]
    unknown = counts['cancer_types'].get(None, 0)
    if unknown:
        types.append({'name': NOT_STANDARDIZED, 'code': None, 'count': unknown, 'searchable': False})
    return {
        'samples': counts['samples'],
        'harmonized': harmonized,
        'fields': fields,
        'cancer_types': types,
        'cancer_types_total': total_types,
        'cancer_types_truncated': truncated,
        'has_cancer_type': total_types > 0,
        'release': tree.release,
    }
