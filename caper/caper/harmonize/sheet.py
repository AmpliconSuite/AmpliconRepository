"""How the site will read a metadata sheet, before it is uploaded.

``docs/metadata-sheet-contract.md`` is the contract. This module holds the two
parts of it the site shows a submitter: the standard columns with their accepted
values (``standard_columns``), and the check of a parsed sheet (``check``), which
runs the resolver indexing runs, on the sheet's rows alone. Like the rest of the
package it touches no database, clock or network. What it cannot know before
upload: the project's human decisions, and the species its reference build
implies.
"""

from collections import Counter, OrderedDict

from . import vocab
from .display import export_columns
from .evidence import (FIELD_COLUMNS, SAMPLE_IDENTITY_COLUMN, TCGA_BARCODE_COLUMNS,
                       TCGA_SAMPLE_TYPE_COLUMN, sample_columns)
from .normalize import as_text, is_blank
from .query import FIELD_LABELS

IDENTITY_COLUMNS = ('sample_name', 'original_sample_name', 'sample_name_alias')

# The columns the TSV download appends (``display.export_columns``), under
# either prefix. They are the site's output, so an upload drops them (contract §3.2).
DERIVED_COLUMNS = frozenset(column.lower() for prefix in ('std_', 'amprepo_std_')
                            for column in export_columns(prefix))

# Not sheet columns: the evidence module derives them from the sample's name, the
# project's build and the aggregator's output.
_NOT_SHEET_COLUMNS = frozenset({SAMPLE_IDENTITY_COLUMN, TCGA_SAMPLE_TYPE_COLUMN,
                                'reference_build', 'reconstruction_tool'})

# Every sheet column some field reads, lower-cased. Shared with the upload page,
# which sends the server only these.
READ_COLUMNS = frozenset(
    {column.name for columns in FIELD_COLUMNS.values() for column in columns} - _NOT_SHEET_COLUMNS
    | set(TCGA_BARCODE_COLUMNS))

# The fields the check reports, in the order the site lists them. ``pediatric``
# is read from age and needs no line of its own.
REPORTED_FIELDS = ('cancer_type', 'tissue', 'idh_status', 'h3_status', 'codel_1p19q',
                   'specimen_kind', 'specimen_site', 'disease_state',
                   'model', 'species', 'sex', 'age', 'overall_survival',
                   'assay_strategy', 'assay_analyte', 'assay_resolution', 'assay_read_type')

# Column kinds that are evidence for a field only when they name something.
_HINT_KINDS = ('hint', 'context', 'model_form')

# A glioma marker reads the cancer-type text too, but a diagnosis rarely states
# one: its text columns put it in the report only when they gave some sample a value.
_MARKER_HINT_KINDS = _HINT_KINDS + ('text',)

# How many distinct unreadable or disagreeing evidence tuples a field lists.
MAX_LISTED = 25


def _organs():
    tree = vocab.oncotree()
    return tuple(node['name'] for node in sorted(tree.nodes.values(), key=lambda n: n['name'])
                 if node.get('parent') == vocab.ROOT)


def standard_columns():
    """The contract's standard columns: ``[{column, field, what, values}]``.

    *values* lists what may be written, spelled as the site spells it; None
    where the column takes free text or a number (*what* says which).
    """
    return [
        {'column': 'sample_name', 'field': None, 'values': None,
         'what': "Required. The sample's name on the site."},
        {'column': 'oncotree_code', 'field': 'cancer_type', 'values': None,
         'what': f'An OncoTree code ({vocab.RELEASE}), such as LUAD.'},
        {'column': 'cancer_type', 'field': 'cancer_type', 'values': None,
         'what': 'The diagnosis in words, such as "Lung adenocarcinoma".'},
        {'column': 'tissue_of_origin', 'field': 'tissue', 'values': _organs(),
         'what': 'The organ of the primary tumour.'},
        {'column': 'idh_status', 'field': 'idh_status', 'values': tuple(vocab.MARKERS['idh_status']),
         'what': 'For a glioma, or any tumour where it was tested: IDH1/2 mutation status.'},
        {'column': 'h3_status', 'field': 'h3_status', 'values': tuple(vocab.MARKERS['h3_status']),
         'what': 'For a diffuse glioma: histone H3 status.'},
        {'column': 'codel_1p19q', 'field': 'codel_1p19q', 'values': tuple(vocab.MARKERS['codel_1p19q']),
         'what': 'For a glioma: whether 1p and 19q are codeleted.'},
        {'column': 'specimen_kind', 'field': 'specimen_kind', 'values': tuple(vocab.SPECIMEN_KINDS),
         'what': 'What was sequenced.'},
        {'column': 'specimen_site', 'field': 'specimen_site',
         'values': tuple(vocab.SPECIMEN_SITES_EXTRA) + _organs(),
         'what': 'Where the specimen was taken: a body fluid or site, or an organ.'},
        {'column': 'disease_state', 'field': 'disease_state', 'values': tuple(vocab.DISEASE_STATES),
         'what': 'Which tumour the sample was taken from.'},
        {'column': 'cell_line_name', 'field': 'model', 'values': None,
         'what': 'For a cell line or model: its name, as you use it.'},
        {'column': 'rrid', 'field': 'model', 'values': None,
         'what': 'For a cell line: its Cellosaurus accession, such as CVCL_0023.'},
        {'column': 'species', 'field': 'species', 'values': tuple(sorted(vocab.SPECIES.values())),
         'what': 'Only when it is not what the reference genome implies.'},
        {'column': 'sex', 'field': 'sex', 'values': tuple(vocab.SEXES),
         'what': 'Of the donor, for models too.'},
        {'column': 'age', 'field': 'age', 'values': None,
         'what': 'Age in years at diagnosis or sampling, a number.'},
        {'column': 'vital_status', 'field': 'overall_survival', 'values': ('Alive', 'Dead'),
         'what': 'With days_to_death or days_to_last_follow_up, in days.'},
        {'column': 'assay_strategy', 'field': 'assay_strategy',
         'values': tuple(vocab.ASSAY_PARTS['assay_strategy']),
         'what': 'Only when not whole-genome sequencing.'},
        {'column': 'assay_analyte', 'field': 'assay_analyte',
         'values': tuple(vocab.ASSAY_PARTS['assay_analyte']),
         'what': 'Only when not genomic DNA from cells.'},
        {'column': 'assay_resolution', 'field': 'assay_resolution',
         'values': tuple(vocab.ASSAY_PARTS['assay_resolution']),
         'what': 'Only when not bulk sequencing.'},
        {'column': 'assay_read_type', 'field': 'assay_read_type',
         'values': tuple(vocab.ASSAY_PARTS['assay_read_type']),
         'what': 'Usually known from the analysis; state it only to override.'},
    ]


def template_header():
    """The header row of the template sheet: every standard column, in order."""
    columns = [row['column'] for row in standard_columns()]
    return columns[:columns.index('vital_status') + 1] + ['days_to_death', 'days_to_last_follow_up'] \
        + columns[columns.index('vital_status') + 1:]


def _outcome(record):
    if record.get('value') is None:
        return record.get('absence_reason') or 'missing'
    source, confidence = record.get('source') or '', record.get('confidence')
    return f'{source}/{confidence}' if confidence else source


def check(rows, resolver, headers=None):
    """The report of how *resolver* reads *rows*, a parsed sheet: ``[{column: cell}]``.

    Rows with the same evidence are resolved once. Columns are matched
    lower-cased, as the site matches them. *headers*, when given, are all the
    sheet's columns, for a caller that sends only the columns the site reads
    (``READ_COLUMNS``). Returns a JSON-ready dict:

    ``has_sample_name``        whether the sheet has the required column
    ``rows``, ``samples``      data rows, and rows with a sample name
    ``blank_names``            rows with no sample name, which the upload ignores
    ``dropped``                derived columns the upload drops (contract §3.2)
    ``unread``                 columns kept as metadata that no field reads
    ``fields``                 per field with at least one column in the sheet:
                               ``label``, ``columns`` read, ``outcomes``
                               (``{'column/high': n, 'unmappable': n, ...}``),
                               ``unmappable`` and ``conflicting`` as
                               ``[{evidence: {column: cell}, samples: n}]``,
                               most samples first, at most ``MAX_LISTED``
    ``not_stated``             fields no column of the sheet states
    """
    names = list(headers or ())
    for row in rows:
        names.extend(row)
    headers = OrderedDict()
    for column in names:
        headers.setdefault(str(column).strip().lower(), str(column))
    dropped = [name for low, name in headers.items() if low in DERIVED_COLUMNS]
    unread = [name for low, name in headers.items()
              if low not in READ_COLUMNS and low not in DERIVED_COLUMNS and low not in IDENTITY_COLUMNS]
    present = set(headers)
    stated = {field: [c.name for c in FIELD_COLUMNS[field] if c.name in present]
              for field in REPORTED_FIELDS}
    # A conflated column (``sample_type``) is a hint: it counts for a field only
    # when it gave some sample a value. Tissue also follows from the cancer type.
    direct = {field: any(c.name in present
                         and c.kind not in (_MARKER_HINT_KINDS if field in vocab.MARKERS else _HINT_KINDS)
                         for c in FIELD_COLUMNS[field])
              for field in REPORTED_FIELDS}
    candidates = [f for f in REPORTED_FIELDS
                  if stated[f] or (f == 'tissue' and stated['cancer_type'])]

    identities = resolver.rules.sample_identities
    blank_names, unique = 0, Counter()
    for row in rows:
        lowered = {str(k).strip().lower(): v for k, v in row.items()}
        name = as_text(lowered.get('sample_name'))
        if name is None:
            blank_names += 1
            continue
        metadata = {k: v for k, v in lowered.items()
                    if k in READ_COLUMNS and not is_blank(v)}
        columns = sample_columns({'metadata': metadata}, None, name, identities)
        unique[tuple(sorted(columns.items()))] += 1

    fields = {f: {'label': FIELD_LABELS.get(f, f), 'columns': stated[f], 'outcomes': Counter(),
                  'unmappable': Counter(), 'conflicting': Counter()} for f in candidates}
    valued = set()
    for key, count in unique.items():
        records = resolver.resolve(dict(key))
        for field in candidates:
            record = records[field]
            outcome = _outcome(record)
            if record.get('value') is not None and record.get('source') != 'site_default':
                valued.add(field)
            fields[field]['outcomes'][outcome] += count
            if outcome in ('unmappable', 'conflicting'):
                evidence = tuple((e['column'], e['raw_value']) for e in record.get('evidence') or ()
                                 if e['column'] in present)
                fields[field][outcome][evidence] += count

    reported = [f for f in candidates
                if direct[f] or f in valued or (f == 'tissue' and direct['cancer_type'])]

    def listed(counter):
        return [{'evidence': dict(evidence), 'samples': n}
                for evidence, n in sorted(counter.items(), key=lambda item: (-item[1], item[0]))[:MAX_LISTED]]

    return {
        'has_sample_name': 'sample_name' in present,
        'rows': len(rows),
        'samples': len(rows) - blank_names,
        'blank_names': blank_names,
        'dropped': dropped,
        'unread': unread,
        'fields': {f: {'label': v['label'], 'columns': v['columns'], 'outcomes': dict(v['outcomes']),
                       'unmappable': listed(v['unmappable']), 'conflicting': listed(v['conflicting'])}
                   for f, v in fields.items() if f in reported},
        'not_stated': [f for f in REPORTED_FIELDS if f not in reported],
    }
