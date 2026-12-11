"""Harmonized filters and facets over the search index: what a caller may ask, as Mongo clauses.

Every search path that offers a harmonized filter reads it from here, so the
API and the search page cannot answer the same filter differently. The values
filtered on are the flat ones ``indexing.flat_values`` stores under
``harmonized`` on every feature-index row; a row of a project that is not
harmonized carries ``harmonized: None`` and so matches no harmonized filter,
whatever its value would have been.

Parsing refuses what it cannot honour. A value outside a closed enumeration, a
code the pinned release lacks or a grouping that does not exist is an error
naming the accepted values, never a clause that quietly matches nothing: an
empty answer to a mistyped question reads as "no such samples".

Several values of one filter are an OR; different filters are an AND.
"""

import logging

from .normalize import fold
from .vocab import (ABSENCE_REASONS, ASSAY_PARTS, DISEASE_STATES, MARKERS, ROOT, SEXES, SPECIES,
                    SPECIMEN_KINDS, SPECIMEN_SITES_EXTRA)

PREFIX = 'harmonized.'

logger = logging.getLogger(__name__)

def specimen_sites():
    """Every value ``specimen_site`` holds: the body sites, then the organs by tissue code.

    The organs are the level-1 tissues of the tree harmonization resolves
    against, the release with the rule set's additions (Mesothelium).
    """
    tree = _resolver().tree
    return SPECIMEN_SITES_EXTRA + tuple(sorted(code for code, node in tree.nodes.items()
                                               if node.get('parent') == ROOT))


# Filters with a closed set of values: parameter -> (flat field, accepted values).
# The values are a tuple, or a function returning one where they come from the
# OncoTree release: read them through ``accepted``.
ENUM_FILTERS = {
    'specimen_kind': ('specimen_kind', SPECIMEN_KINDS),
    'specimen_site': ('specimen_site', specimen_sites),
    'disease_state': ('disease_state', DISEASE_STATES),
    'sex': ('sex', SEXES),
    **{part: (part, values) for part, values in ASSAY_PARTS.items()},
    **{marker: (marker, values) for marker, values in MARKERS.items()},
}

BOOL_FILTERS = {'pediatric': 'pediatric', 'has_os': 'has_os'}

# The reference genome an amplicon was called against: the index row's
# ``reference_build``, with GRCh37/GRCh38 folded to hg19/hg38. Not sample
# metadata, so not in PARAMS: the API takes it under this name already and
# parses it itself (api_features.parse_reference_builds). The search page parses
# it with that same function and hands the list (several builds are an OR) in
# *parsed* for ``clauses`` and ``describe``; the API's own parse never puts it
# there, so it is not applied twice.
REFERENCE_BUILD = 'reference_build'

# Enum filters that also take ``not_stated``: a sample with no value for the
# field, for whatever reason (nothing stated, unreadable, sources disagreeing).
# It combines with values as an OR, so female + male + not_stated is every
# harmonized sample. The glioma markers do not take it: outside the gliomas
# they are not_applicable, and "not stated" would match every other cancer.
NOT_STATED = 'not_stated'
NOT_STATED_FILTERS = ('sex', 'disease_state', 'specimen_site')

# Several values of these are an OR. The rest take one value.
REPEATABLE = ('oncotree', 'grouping', 'species', 'confidence') + tuple(ENUM_FILTERS)

# The lowest confidence a sample's values may carry, as indexing ranks it: a
# human value outranks every labelled confidence.
CONFIDENCE_RANKS = {'low': 1, 'medium': 2, 'high': 3, 'human': 4}

# ``confidence`` takes levels, any set of them: a sample is at the level of its
# least certain value, and a curator's value counts as high.
CONFIDENCE_LEVELS = {'high': (CONFIDENCE_RANKS['high'], CONFIDENCE_RANKS['human']),
                     'medium': (CONFIDENCE_RANKS['medium'],),
                     'low': (CONFIDENCE_RANKS['low'],)}

PARAMS = (('oncotree', 'grouping', 'species') + tuple(ENUM_FILTERS) + tuple(BOOL_FILTERS)
          + ('age_min', 'age_max', 'min_confidence', 'confidence'))

# What /features/facets/ reports, under the parameter name that filters on it.
# Age and confidence are thresholds, not values, so they have no facet.
FACET_PARAMS = (('oncotree', 'grouping', 'species') + tuple(ENUM_FILTERS) + tuple(BOOL_FILTERS))

SPECIES_BY_NAME = {fold(name): taxon for taxon, name in SPECIES.items()}
SPECIES_BY_NAME.update({'human': 9606, 'mouse': 10090})

_TRUE = {'true', '1', 'yes', 'on'}
_FALSE = {'false', '0', 'no', 'off'}


class HarmonizedFilterError(ValueError):
    def __init__(self, message, code='invalid_parameter'):
        super().__init__(message)
        self.message = message
        self.code = code


def _resolver():
    from ..feature_index import harmonization_resolver
    return harmonization_resolver()


def release():
    """The vocabulary a response's harmonized values are drawn from, for a caller to cite."""
    from .vocab import RELEASE, vocab_version
    return {'oncotree': RELEASE, 'vocab_version': vocab_version()}


def split(values):
    """Values of one parameter, from repeats and from commas within each.

    No accepted value contains a comma: codes, enumeration values, grouping
    names and taxon ids are all comma-free.
    """
    found = []
    for value in values or ():
        found.extend(part.strip() for part in str(value).split(','))
    return [value for value in found if value]


def oncotree_codes(values):
    """The release's codes for *values*, matched case-insensitively."""
    tree = _resolver().tree
    codes, unknown = [], []
    for value in values:
        code = tree.by_code.get(fold(value))
        if code is None or code == ROOT:
            unknown.append(value)
        elif code not in codes:
            codes.append(code)
    if unknown:
        raise HarmonizedFilterError(
            f"'oncotree' takes OncoTree codes of {tree.release} (LUNG, LUAD, GB, ...); "
            f"not codes there: {', '.join(repr(v) for v in unknown)}. "
            "/api/v1/features/facets/ lists the codes that occur.")
    return codes


def grouping_names(values):
    known = {fold(g['name']): g['name'] for g in _resolver().rules.groupings}
    names, unknown = [], []
    for value in values:
        name = known.get(fold(value))
        if name is None:
            unknown.append(value)
        elif name not in names:
            names.append(name)
    if unknown:
        raise HarmonizedFilterError(
            f"'grouping' takes one of {', '.join(sorted(known.values()))}; "
            f"got {', '.join(repr(v) for v in unknown)}.")
    return names


def species_ids(values):
    taxa, unknown = [], []
    for value in values:
        taxon = int(value) if value.isdigit() else SPECIES_BY_NAME.get(fold(value))
        if taxon not in SPECIES:
            unknown.append(value)
        elif taxon not in taxa:
            taxa.append(taxon)
    if unknown:
        accepted = ', '.join(f'{taxon} ({name})' for taxon, name in SPECIES.items())
        raise HarmonizedFilterError(
            f"'species' takes an NCBI Taxonomy id or name: {accepted}; "
            f"got {', '.join(repr(v) for v in unknown)}.")
    return taxa


def accepted(name):
    """The values enumeration filter *name* takes, spelled as the index holds them."""
    values = ENUM_FILTERS[name][1]
    return tuple(values() if callable(values) else values)


def enum_values(name, values):
    """*values* as the index spells them, matched case-insensitively: ``liver`` is ``LIVER``."""
    taken = accepted(name) + ((NOT_STATED,) if name in NOT_STATED_FILTERS else ())
    spelled = {value.lower(): value for value in taken}
    found = [spelled.get(str(value).strip().lower()) for value in values]
    unknown = [value for value, f in zip(values, found) if f is None]
    if unknown:
        raise HarmonizedFilterError(
            f"'{name}' takes one of {', '.join(taken)}; got {', '.join(repr(v) for v in unknown)}.")
    return list(dict.fromkeys(found))


def parse_bool(value, name):
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise HarmonizedFilterError(f"'{name}' takes true or false; got {value!r}.")


def parse_age(value, name):
    try:
        years = float(value)
    except (TypeError, ValueError):
        years = None
    if years is None or years != years or years < 0:
        raise HarmonizedFilterError(f"'{name}' takes a number of years, 0 or more; got {value!r}.")
    return years


def parse(get_values):
    """The harmonized filters in a request, parsed and checked.

    *get_values(name)* returns the list of values given for a parameter, empty
    when it is absent. Returns ``{param: parsed}`` for the filters present.
    """
    parsed = {}
    for name in PARAMS:
        raw = [v for v in get_values(name) if str(v).strip() != '']
        if not raw:
            continue
        if name not in REPEATABLE and len(set(str(v).strip() for v in raw)) > 1:
            raise HarmonizedFilterError(f"'{name}' takes one value; got {len(raw)}.")
        values = split(raw) if name in REPEATABLE else [str(raw[0]).strip()]
        if name == 'oncotree':
            parsed[name] = oncotree_codes(values)
        elif name == 'grouping':
            parsed[name] = grouping_names(values)
        elif name == 'species':
            parsed[name] = species_ids(values)
        elif name in ENUM_FILTERS:
            parsed[name] = enum_values(name, values)
        elif name in BOOL_FILTERS:
            parsed[name] = parse_bool(values[0], name)
        elif name in ('age_min', 'age_max'):
            parsed[name] = parse_age(values[0], name)
        elif name == 'min_confidence':
            rank = CONFIDENCE_RANKS.get(values[0].lower())
            if rank is None:
                raise HarmonizedFilterError(
                    f"'min_confidence' takes one of {', '.join(CONFIDENCE_RANKS)}; got {values[0]!r}.")
            parsed[name] = values[0].lower()
        elif name == 'confidence':
            levels = [value.lower() for value in values]
            unknown = [value for value, level in zip(values, levels) if level not in CONFIDENCE_LEVELS]
            if unknown:
                raise HarmonizedFilterError(
                    f"'confidence' takes one of {', '.join(CONFIDENCE_LEVELS)}; "
                    f"got {', '.join(repr(v) for v in unknown)}.")
            parsed[name] = list(dict.fromkeys(levels))
    if 'age_min' in parsed and 'age_max' in parsed and parsed['age_min'] > parsed['age_max']:
        raise HarmonizedFilterError(
            f"'age_min' ({parsed['age_min']:g}) is above 'age_max' ({parsed['age_max']:g}).")
    return parsed


def clauses(parsed):
    """Mongo clauses over index rows, one per filter, to be ANDed.

    ``oncotree`` matches a node and everything under it: a row's
    ``cancer_type_path`` holds every code from its level-1 tissue down to its
    own code. ``min_confidence`` reads the sample's lowest confidence over all
    its harmonized fields, so it keeps only samples none of whose values is
    below it; ``confidence`` keeps samples whose lowest is one of the levels
    given. A sample with no harmonized value at all has no rank, and neither
    keeps it.
    """
    found = []
    if 'oncotree' in parsed:
        found.append({PREFIX + 'cancer_type_path': {'$in': parsed['oncotree']}})
    if 'grouping' in parsed:
        found.append({PREFIX + 'groupings': {'$in': parsed['grouping']}})
    if 'species' in parsed:
        found.append({PREFIX + 'species': {'$in': parsed['species']}})
    for name, (field, _) in ENUM_FILTERS.items():
        if name not in parsed:
            continue
        stated = [value for value in parsed[name] if value != NOT_STATED]
        either = [{PREFIX + field: {'$in': stated}}] if stated else []
        if NOT_STATED in parsed[name]:
            # ``absent`` rather than a null value: a row with no harmonized
            # values at all has no sex either, but it was never harmonized.
            either.append({PREFIX + 'absent': {'$in': [f'{field}:{reason}' for reason in ABSENCE_REASONS]}})
        found.append(either[0] if len(either) == 1 else {'$or': either})
    for name, field in BOOL_FILTERS.items():
        if name in parsed:
            found.append({PREFIX + field: parsed[name]})
    age = {}
    if 'age_min' in parsed:
        age['$gte'] = parsed['age_min']
    if 'age_max' in parsed:
        age['$lte'] = parsed['age_max']
    if age:
        found.append({PREFIX + 'age_years': age})
    if 'min_confidence' in parsed:
        found.append({PREFIX + 'min_confidence_rank': {'$gte': CONFIDENCE_RANKS[parsed['min_confidence']]}})
    if 'confidence' in parsed:
        ranks = sorted({rank for level in parsed['confidence'] for rank in CONFIDENCE_LEVELS[level]})
        found.append({PREFIX + 'min_confidence_rank': {'$in': ranks}})
    if REFERENCE_BUILD in parsed:
        builds = _builds(parsed)
        found.append({'reference_build': builds[0]} if len(builds) == 1
                     else {'reference_build': {'$in': builds}})
    return found


def _builds(parsed):
    """The reference builds *parsed* asks for, as a list (a lone string is one build)."""
    value = parsed.get(REFERENCE_BUILD) or []
    return [value] if isinstance(value, str) else list(value)


# Facets are counted in one pass: rows grouped by the combination of the values
# faceted on, not a pass per facet. Measured on prod read-only 2026-12-05: 927
# combinations over 39,067 public rows, 0.76 s.
_FACET_FIELDS = {
    'oncotree': 'cancer_type_path',
    'grouping': 'groupings',
    'species': 'species',
    **{name: field for name, (field, _) in ENUM_FILTERS.items()},
    **BOOL_FILTERS,
}


def facets(collection, match):
    """``{param: [{'value', 'count', ['label']}, ...]}``: rows per value, commonest first.

    Counted so that filtering on an entry returns its count: ``oncotree``
    counts a node with everything under it, as the filter matches it.
    Rows without harmonized values are in no entry.
    """
    pipeline = [
        {'$match': {'$and': [match, {'harmonized': {'$ne': None}}]}},
        {'$group': {'_id': {name: f'${PREFIX}{field}' for name, field in _FACET_FIELDS.items()},
                    'count': {'$sum': 1}}},
    ]
    counts = {name: {} for name in FACET_PARAMS}
    for combo in collection.aggregate(pipeline):
        values = combo['_id']
        for name in FACET_PARAMS:
            value = values.get(name)
            items = value if isinstance(value, list) else [value]
            for item in dict.fromkeys(items):
                if item is None and name in NOT_STATED_FILTERS:
                    item = NOT_STATED
                if item is None or item == '':
                    continue
                counts[name][item] = counts[name].get(item, 0) + combo['count']
    tree = _resolver().tree
    result = {}
    for name in FACET_PARAMS:
        entries = []
        for value, count in sorted(counts[name].items(), key=lambda vc: (-vc[1], str(vc[0]))):
            entry = {'value': value, 'count': count}
            if name == 'oncotree' and value in tree.nodes:
                entry['label'] = tree.nodes[value]['name']
            elif name == 'species':
                entry['label'] = SPECIES.get(value)
            elif name == 'specimen_site':
                entry['label'] = site_label(value)
            entries.append(entry)
        result[name] = entries
    return result


def public_records(records):
    """A sample's harmonized records as the API reports them: who decided is left out.

    That a person decided, on what basis and when, is part of the value's
    provenance and is reported; which person is not public.
    """
    if not records:
        return None
    reported = {}
    for field, record in records.items():
        out = {key: value for key, value in record.items() if key not in ('decision', 'decision_error')}
        decision = record.get('decision')
        if decision:
            out['decided_at'] = decision.get('decided_at')
            out['basis'] = decision.get('basis')
            out['note'] = decision.get('note')
        reported[field] = _finite(out)
    return reported


def _finite(value):
    """*value* with NaN and infinities as None: the API's JSON renderer refuses them.

    Evidence holds raw sheet values, and a sheet read through pandas can hold
    NaN. None was found in prod's 20,495 sample documents with records
    (read-only, 2026-12-05); this keeps a future one from turning a sample
    response into a 500.
    """
    if isinstance(value, float) and (value != value or value in (float('inf'), float('-inf'))):
        return None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite(item) for item in value]
    return value


# ── The search page ──────────────────────────────────────────────────────────
#
# The page offers the filters above under the same parameter names, so a search
# there and an API call with the same parameters ask one question. What follows
# is only what the page adds: words for the values, the cancer-type picker, and
# what the results page says it searched for.


class HarmonizedSearchUnavailable(Exception):
    """A search asked for a harmonized filter that only the feature index can answer, and it cannot now."""

    message = ("The standardized filters are answered from the search index, which is not "
               "available right now. Try again in a few minutes, or search without them.")


FIELD_LABELS = {
    'oncotree': 'Cancer type',
    'grouping': 'Cancer type',
    'cancer_type': 'Cancer type',
    'tissue': 'Tissue',
    'specimen_site': 'Specimen site',
    'model': 'Model',
    'age': 'Age',
    'overall_survival': 'Overall survival',
    'progression_free_survival': 'Progression-free survival',
    'species': 'Species',
    'specimen_kind': 'Specimen',
    'disease_state': 'Tumour sampled',
    'sex': 'Sex',
    'assay_strategy': 'Sequencing strategy',
    'assay_analyte': 'Analyte',
    'assay_resolution': 'Resolution',
    'assay_read_type': 'Read type',
    'reference_build': 'Reference genome',
    'idh_status': 'IDH status',
    'h3_status': 'H3 status',
    'codel_1p19q': '1p/19q codeletion',
    'pediatric': 'Age group',
    'has_os': 'Survival data',
    'age_min': 'Age at least',
    'age_max': 'Age at most',
    'min_confidence': 'Confidence',
    'confidence': 'Confidence',
}

# What a field means, for a reader who has not met it: the pages show it beside
# the label. Fields whose label says it all have none.
FIELD_HELP = {
    'cancer_type': 'The diagnosis, as an OncoTree code.',
    'tissue': 'The organ or tissue of origin of the cancer (OncoTree tissue).',
    'specimen_kind': ('What was sequenced: tumour tissue, normal tissue, a body fluid (such as '
                      'urine or ascites), or a model grown from a tumour (cell line, PDX, organoid).'),
    'specimen_site': 'Where in the body the specimen was taken from: for a metastasis, the site of the metastasis.',
    'disease_state': ('Which tumour the sample was taken from: the primary tumour, a metastasis, '
                      'or a recurrence after treatment. This describes the lesion, not the patient: '
                      'a biopsy of the primary tumour of a patient whose cancer has spread is a primary '
                      'tumour sample.'),
    'model': 'The named cell line or other model, with its Cellosaurus and DepMap identifiers.',
    'pediatric': 'Under 18 or not, from the age recorded.',
    'assay_strategy': 'Whole-genome, whole-exome or targeted sequencing.',
    'assay_analyte': 'The DNA sequenced: genomic DNA from cells, or cell-free DNA (e.g. from plasma).',
    'assay_resolution': 'Bulk (many cells together) or single-cell sequencing.',
    'assay_read_type': 'Short reads (e.g. Illumina, analysed by AmpliconArchitect) or long reads (analysed by CoRAL).',
    'idh_status': ('Whether the glioma carries an IDH1 or IDH2 mutation. Stated by the metadata, or by a '
                   'cancer type whose name includes it (Glioblastoma, IDH-wildtype). Gliomas only, '
                   'unless the metadata states it.'),
    'h3_status': ('Histone H3 status of a diffuse glioma: K27-altered, G34-mutant or wildtype. Gliomas only, '
                  'unless the metadata states it.'),
    'codel_1p19q': ('Whether chromosome arms 1p and 19q are both deleted, as in oligodendroglioma. '
                    'Gliomas only, unless the metadata states it.'),
}

# Words for enumeration values whose spelling is not already readable. Display
# only: a value missing here is shown as itself, with underscores as spaces.
_VALUE_WORDS = {
    'pdx': 'PDX', 'wgs': 'WGS', 'wes': 'WES', 'targeted_panel': 'Targeted panel',
    'not_stated': 'Not stated',
    'genomic_dna': 'Genomic DNA', 'cell_free_dna': 'Cell-free DNA',
    'primary': 'Primary tumour', 'metastatic': 'Metastasis',
    'non_malignant': 'Non-malignant', 'second_malignancy': 'Second malignancy', 'recurrent': 'Recurrent or progressive', 'patient_derived_other': 'Other patient-derived',
}

# How a search made with ``min_confidence`` is said. The page itself offers
# ``confidence`` levels; ``min_confidence`` reaches it from the API's names.
PAGE_CONFIDENCES = (('medium', 'Medium or high (leave out low)'),
                    ('high', 'High only'))

# The assay values the page offers. Nearly every sample is bulk WGS
# (``vocab.SITE_ASSAY``), so strategy and resolution are left off; read type
# and analyte tell samples apart. Cell-free DNA is offered to everyone, though
# a visitor may be able to search no sample that has it: an empty result costs
# nothing, and finding out who can see one would cost a query on every load.
# The filters and the API still take every value in ``ASSAY_PARTS``; a part
# with nothing offered here is left off the page unless the search was made
# with it, and a value a search was made with is always shown.
PAGE_ASSAY = {
    'assay_analyte': ('genomic_dna', 'cell_free_dna'),
    'assay_read_type': ('short_read', 'long_read'),
}

# The glioma markers in words, as pathology reports write them. By field,
# because two markers share the value ``wildtype``.
MARKER_WORDS = {
    'idh_status': {'mutant': 'IDH-mutant', 'wildtype': 'IDH-wildtype'},
    'h3_status': {'k27_altered': 'H3 K27-altered', 'g34_mutant': 'H3 G34-mutant', 'wildtype': 'H3-wildtype'},
    'codel_1p19q': {'codeleted': '1p/19q-codeleted', 'non_codeleted': '1p/19q non-codeleted'},
}

_BOOL_WORDS = {
    'pediatric': {True: 'Under 18', False: '18 or older'},
    'has_os': {True: 'Has overall survival', False: 'No overall survival'},
}


def value_label(value):
    text = _VALUE_WORDS.get(value)
    return text if text else str(value).replace('_', ' ').capitalize()


def field_value_label(field, value):
    """A value of *field* in words: a glioma marker as pathology writes it, any other as ``value_label``."""
    words = MARKER_WORDS.get(field, {}).get(value)
    return words if words else value_label(value)


def site_label(value):
    """A specimen site in words: an organ by its OncoTree name, a body site as written."""
    node = _resolver().tree.nodes.get(value)
    return node['name'] if node else value_label(value)


def node_text(code):
    """``Lung (LUNG)``: a node as the page names it."""
    node = _resolver().tree.nodes.get(code)
    return f"{node['name']} ({code})" if node else code


def table_cells(flat):
    """``(sample type, cancer type, tissue)`` in words for a results-table row, None where unknown.

    From a row's flat harmonized values; all None for a row without them (a
    failed harmonization, or the scan path), which the table then shows as the
    uploader wrote it.
    """
    if not flat:
        return None, None, None
    tree = _resolver().tree
    kind, code, tissue = flat.get('specimen_kind'), flat.get('cancer_type'), flat.get('tissue')
    return (value_label(kind) if kind else None,
            node_text(code) if code else None,
            tree.nodes[tissue]['name'] if tissue in tree.nodes else tissue)


def row_values(flat):
    """A feature row's harmonized values as the API reports them, None for a row without them.

    From the row's flat values, as the filters match them and as the results
    table shows them (``table_cells``); the provenance of each is on the
    sample's records, which ``/features/samples/`` reports. ``confidence`` is
    the level of the sample's least certain value, ``human`` when a person
    decided every one.
    """
    if not flat:
        return None
    nodes = _resolver().tree.nodes
    code, tissue = flat.get('cancer_type'), flat.get('tissue')
    rank = flat.get('min_confidence_rank')
    return _finite({
        'cancer_type': code,
        'cancer_type_name': nodes[code]['name'] if code in nodes else None,
        'tissue': tissue,
        'tissue_name': nodes[tissue]['name'] if tissue in nodes else None,
        'groupings': list(flat.get('groupings') or []),
        'specimen_kind': flat.get('specimen_kind'),
        'specimen_site': flat.get('specimen_site'),
        'disease_state': flat.get('disease_state'),
        'species': flat.get('species'),
        'sex': flat.get('sex'),
        'age_years': flat.get('age_years'),
        'pediatric': flat.get('pediatric'),
        'has_os': flat.get('has_os'),
        **{part: flat.get(part) for part in ASSAY_PARTS},
        **{marker: flat.get(marker) for marker in MARKERS},
        'confidence': next((name for name, r in CONFIDENCE_RANKS.items() if r == rank), None),
    })


def _grouping(name):
    return next((g for g in _resolver().rules.groupings if g['name'] == name), None)


def grouping_text(name):
    grouping = _grouping(name)
    return f"{grouping.get('label') or name} ({name})" if grouping else name


def chips(parsed):
    """The cancer types chosen, as the picker shows them: ``[{'param', 'value', 'text'}]``."""
    found = [{'param': 'oncotree', 'value': code, 'text': node_text(code)}
             for code in parsed.get('oncotree', ())]
    found += [{'param': 'grouping', 'value': name, 'text': grouping_text(name)}
              for name in parsed.get('grouping', ())]
    return found


# What the page says under a value, where its name alone does not say enough.
_VALUE_HINTS = {
    'specimen_kind': {'biofluid': 'Urine, plasma, ascites, effusions, CSF',
                      'pdx': 'Patient-derived xenograft',
                      'patient_derived_other': 'Neurospheres, short-term cultures, form not stated'},
    'disease_state': {'primary': 'Includes pre-invasive and in-situ lesions',
                      'non_malignant': 'Normal tissue or normal cells',
                      NOT_STATED: 'No value recorded'},
    'assay_read_type': {'short_read': 'AmpliconArchitect', 'long_read': 'CoRAL'},
    'assay_analyte': {'genomic_dna': 'From cells', 'cell_free_dna': 'E.g. from plasma'},
    'confidence': {'high': 'From an identifier, an exact OncoTree name or a curator',
                   'medium': 'A reviewed synonym',
                   'low': 'Inferred, e.g. from the project description'},
}

# The grouping the home page offers beside the tissues, and its gist.
PAGE_GROUPING = 'PRECURSOR'
PAGE_GROUPING_HINT = 'In-situ carcinomas, adenomas, IPMN, MGUS, Barrett esophagus'
# The tissue whose types the glioma markers describe.
GLIOMA_TISSUE = 'BRAIN'
# Groups whose every code is a CNS/Brain glioma, so they bring the markers too.
GLIOMA_GROUPINGS = ('GBM', 'GLIOMA')

# The gist of each grouping the Advanced page offers beside the tissues: each
# gathers types from more than one tissue. A grouping with no hint here is
# still offered, under its label alone.
GROUPING_HINTS = {
    PAGE_GROUPING: PAGE_GROUPING_HINT,
    'SARCOMA': 'Bone, soft tissue, GIST, and the sarcomas of the uterus, breast and other organs',
    'MESOTHELIOMA': 'Pleural, peritoneal, testicular, or the site not stated',
    'GBM': 'Glioblastoma, and samples labelled GBM before WHO 2021',
    'NEUROENDOCRINE': 'Lung incl. small cell and carcinoid, GI, pancreas, cervix, prostate, Merkel cell',
    'LEUKEMIA': 'AML, ALL, CML, CLL and the rarer leukemias, from both blood tissues',
    'MELANOMA': 'Cutaneous, uveal and mucosal',
    'SQUAMOUS': 'Head and neck, lung, esophagus, cervix, skin, anus and others',
    'GLIOMA': 'Diffuse gliomas, pilocytic astrocytoma, PXA; not ependymoma',
    'RHABDOID': 'AT/RT and rhabdoid tumours of the kidney and liver',
    'GERM_CELL': 'Testis, ovary, brain and extragonadal',
}


def _options(name, values, chosen, words=value_label):
    hints = _VALUE_HINTS.get(name, {})
    return {'name': name, 'label': FIELD_LABELS[name],
            'options': [{'value': value, 'label': words(value), 'hint': hints.get(value, ''),
                         'checked': value in chosen} for value in values]}


def advanced_form(parsed, counts=None):
    """What the search page's filters show, for the search *parsed* was made with.

    Built from the enumerations, so the page cannot offer a value the filter
    refuses or miss one it accepts. Every control is a checkbox, ticked in any
    combination, except species. *counts* is ``picker_counts()``: the tissues
    and specimen sites are listed with their public samples, every one of
    them, those with none last.

    ``extra`` holds the filters a search was made with that the page has no
    control for (from a link, or the API's names): each stays in the form,
    said in words, and can be removed.
    """
    counts = picker_counts() if counts is None else counts
    tree = _resolver().tree
    by_code = counts.get('oncotree') or {}
    chosen_types = set(parsed.get('oncotree') or ())
    types_in = counts.get('types_by_tissue') or {}   # absent from counts cached before it was kept
    tissues = sorted(({'value': code, 'name': node['name'], 'count': by_code.get(code, 0),
                       'types': types_in.get(code, 0), 'checked': code in chosen_types}
                      for code, node in tree.nodes.items() if node.get('parent') == ROOT),
                     key=lambda t: (-t['count'], t['name']))
    by_group = counts.get('grouping') or {}
    chosen_groups = set(parsed.get('grouping') or ())
    groups = sorted(({'value': g['name'], 'name': g.get('label') or g['name'],
                      'short': (g.get('label') or g['name']).split(' (')[0],
                      'hint': GROUPING_HINTS.get(g['name'], ''), 'count': by_group.get(g['name'], 0),
                      'checked': g['name'] in chosen_groups}
                     for g in _resolver().rules.groupings),
                    key=lambda g: (-g['count'], g['name']))
    grouping = _grouping(PAGE_GROUPING)
    precursor = grouping and {
        'value': PAGE_GROUPING, 'name': grouping.get('label') or PAGE_GROUPING,
        'hint': PAGE_GROUPING_HINT, 'count': (counts.get('grouping') or {}).get(PAGE_GROUPING, 0),
        'checked': PAGE_GROUPING in (parsed.get('grouping') or ())}

    by_site = counts.get('specimen_site') or {}
    sites = sorted(({'value': value, 'name': site_label(value), 'n': by_site.get(value, 0),
                     'kind': 'organ' if value in tree.nodes else 'body site'}
                    for value in accepted('specimen_site')),
                   key=lambda r: (-r['n'], r['name']))
    sites.append({'value': NOT_STATED, 'name': value_label(NOT_STATED), 'n': by_site.get(NOT_STATED, 0),
                  'kind': 'no site recorded'})

    species = parsed.get('species') or []
    assay = {part: _options(part, PAGE_ASSAY[part], parsed.get(part) or ()) for part in PAGE_ASSAY}
    extra = []
    for part in ASSAY_PARTS:
        for value in parsed.get(part) or ():
            if value not in PAGE_ASSAY.get(part, ()):
                extra.append({'name': part, 'value': value, 'text': f'{FIELD_LABELS[part]}: {value_label(value)}'})
    for name in BOOL_FILTERS:
        if name in parsed and name != 'has_os':
            extra.append({'name': name, 'value': str(parsed[name]).lower(),
                          'text': f'{FIELD_LABELS[name]}: {_BOOL_WORDS[name][parsed[name]]}'})
    if 'min_confidence' in parsed:
        extra.append({'name': 'min_confidence', 'value': parsed['min_confidence'],
                      'text': f"Every value at least {parsed['min_confidence']}"})
    for taxon in species[1:]:
        extra.append({'name': 'species', 'value': str(taxon), 'text': f'Species: {SPECIES[taxon]}'})

    return {
        'chips': chips(parsed),
        'tissues': tissues,
        'types': counts.get('types', 0),
        'groups': groups,
        'groups_open': any(g['checked'] for g in groups),
        # The glioma markers are offered once a CNS/Brain type (or the GBM or
        # Glioma group) is chosen: the codes under CNS/Brain, for the page to check.
        'glioma_codes': {'codes': sorted(code for code in tree.nodes if tree.tissue_of(code) == GLIOMA_TISSUE),
                         'groups': list(GLIOMA_GROUPINGS)},
        'precursor': precursor,
        'specimen_kind': _options('specimen_kind', accepted('specimen_kind'), parsed.get('specimen_kind') or ()),
        'site_chips': [{'value': v, 'text': site_label(v)} for v in parsed.get('specimen_site') or ()],
        'sites': sites,
        'disease_state': _options('disease_state', accepted('disease_state') + (NOT_STATED,),
                                  parsed.get('disease_state') or ()),
        'sex': _options('sex', SEXES + (NOT_STATED,), parsed.get('sex') or ()),
        'age_min': _age_text(parsed.get('age_min')),
        'age_max': _age_text(parsed.get('age_max')),
        'has_os': parsed.get('has_os') is True,
        'species': [{'value': '', 'label': 'Any', 'checked': not species}] + [
            {'value': str(taxon), 'label': name, 'checked': bool(species) and species[0] == taxon}
            for taxon, name in SPECIES.items()],
        'read_type': assay['assay_read_type'],
        'analyte': assay['assay_analyte'],
        'reference': _options(REFERENCE_BUILD, reference_builds(_builds(parsed)), _builds(parsed), words=str),
        **{marker: _options(marker, accepted(marker), parsed.get(marker) or (),
                            words=lambda value, marker=marker: field_value_label(marker, value))
           for marker in MARKERS},
        'confidence': _options('confidence', tuple(CONFIDENCE_LEVELS), parsed.get('confidence') or (),
                               words=str.capitalize),
        'extra': extra,
        'active': bool(parsed),
    }


# The home page's Cancer types figure draws this many of the largest tissues.
HOME_SPARK_BARS = 12


def home_search(counts=None):
    """What the home page's search row and its Cancer types figure show.

    The filter pills offer the Advanced page's own options (``advanced_form``),
    so the two pages cannot disagree on a value or its words. Tissues are the
    ones with public samples, most first; the rest are on the Advanced page.
    ``spark`` is the figure's bar geometry and ``bars`` the overlay's, as
    percentages of the largest tissue. Empty counts (the index unreadable)
    give no tissues and ``types`` 0, and the page leaves the figure out.
    """
    counts = picker_counts() if counts is None else counts
    form = advanced_form({}, counts)
    tissues = [t for t in form['tissues'] if t['count']]
    top = tissues[0]['count'] if tissues else 1
    for t in tissues:
        t['pct'] = round(100 * t['count'] / top, 1)
        t['n'] = f"{t['count']:,}"
    precursor = form['precursor'] if form['precursor'] and form['precursor']['count'] else None
    if precursor:
        precursor['n'] = f"{precursor['count']:,}"
    groups = [g for g in form['groups'] if g['count']]
    for g in groups:
        g['n'] = f"{g['count']:,}"
    spark = [{'x': 4 * i, 'h': round(28 * t['count'] / top, 1), 'y': round(30 - 28 * t['count'] / top, 1)}
             for i, t in enumerate(tissues[:HOME_SPARK_BARS])]
    return {
        'tissues': tissues,
        'precursor': precursor,
        'groups': groups,
        'specimen_kind': form['specimen_kind'],
        'disease_state': form['disease_state'],
        'read_type': form['read_type'],
        'types': counts.get('types', 0),
        'tissues_n': len(tissues),
        'samples': counts.get('samples', 0),
        'typed': counts.get('typed', 0),
        'samples_n': f"{counts.get('samples', 0):,}",
        'typed_n': f"{counts.get('typed', 0):,}",
        'spark': spark,
        'spark_width': max(len(spark) * 4 - 1, 0),
    }


def cancer_type_tree(counts=None):
    """Every cancer type with public samples, by tissue, for browsing.

    ``{'tissues': {code: [{'code', 'name', 'depth', 'n', 'up'}, ...]}}``: each
    tissue's types in tree order (parents first, siblings most samples first),
    ``depth`` 1 for a child of the tissue, ``up`` the codes between the tissue
    and the type (exclusive), so a page can show a type as included when one of
    those is chosen. ``n`` is public samples at or under the type. Types with
    no public samples are left out; the picker's search still finds them.
    """
    counts = picker_counts() if counts is None else counts
    by_code = counts.get('oncotree') or {}
    tree = _resolver().tree
    children = {}
    for code, node in tree.nodes.items():
        if by_code.get(code):
            children.setdefault(node.get('parent'), []).append(code)
    for codes in children.values():
        codes.sort(key=lambda c: (-by_code[c], tree.nodes[c]['name']))
    out = {}
    for tissue in children.get(ROOT, ()):
        rows, stack = [], [(code, 1, ()) for code in reversed(children.get(tissue, ()))]
        while stack:
            code, depth, up = stack.pop()
            rows.append({'code': code, 'name': tree.nodes[code]['name'], 'depth': depth,
                         'n': by_code[code], 'up': list(up)})
            stack.extend((child, depth + 1, up + (code,)) for child in reversed(children.get(code, ())))
        out[tissue] = rows
    return {'tissues': out}


def _age_text(years):
    return '' if years is None else f'{years:g}'


TYPES_SAID = 5


def describe(parsed):
    """What a search filtered on, in words: ``[{'label', 'text'}]`` in the form's order."""
    lines = []
    types = [node_text(code) for code in parsed.get('oncotree', ())]
    types += [grouping_text(name) for name in parsed.get('grouping', ())]
    if types:
        # All of them are said, the ones past the first few in a list the
        # page folds away: a search for every sarcoma names 86 types.
        shown, more = types[:TYPES_SAID], types[TYPES_SAID:]
        text = ' or '.join(shown) + (f', or one of {len(more)} more' if more else '')
        lines.append({'label': 'Cancer type', 'text': text, 'more': more})
    for name in ('specimen_kind', 'specimen_site', 'disease_state', 'sex'):
        if name in parsed:
            words = site_label if name == 'specimen_site' else value_label
            lines.append({'label': FIELD_LABELS[name],
                          'text': ' or '.join(words(v) for v in parsed[name])})
    if 'species' in parsed:
        lines.append({'label': 'Species', 'text': ' or '.join(SPECIES[t] for t in parsed['species'])})
    if 'age_min' in parsed or 'age_max' in parsed:
        low, high = parsed.get('age_min'), parsed.get('age_max')
        text = (f'{low:g} to {high:g} years' if low is not None and high is not None
                else f'{low:g} years or older' if low is not None else f'{high:g} years or younger')
        lines.append({'label': 'Age', 'text': text})
    for name in BOOL_FILTERS:
        if name in parsed:
            lines.append({'label': FIELD_LABELS[name], 'text': _BOOL_WORDS[name][parsed[name]]})
    for part in ASSAY_PARTS:
        if part in parsed:
            lines.append({'label': FIELD_LABELS[part],
                          'text': ' or '.join(value_label(v) for v in parsed[part])})
    if REFERENCE_BUILD in parsed:
        lines.append({'label': FIELD_LABELS[REFERENCE_BUILD], 'text': ' or '.join(_builds(parsed))})
    for marker in MARKERS:
        if marker in parsed:
            lines.append({'label': FIELD_LABELS[marker],
                          'text': ' or '.join(field_value_label(marker, v) for v in parsed[marker])})
    if 'min_confidence' in parsed:
        words = dict(PAGE_CONFIDENCES).get(parsed['min_confidence'],
                                           f"Every value at least {parsed['min_confidence']}")
        lines.append({'label': 'Confidence', 'text': words})
    if 'confidence' in parsed:
        lines.append({'label': 'Confidence',
                      'text': ' or '.join(level.capitalize() for level in parsed['confidence'])})
    return lines


# Typed text is matched as a prefix from this many characters, and inside
# names from SUBSTRING_FROM; below that only an exact code or name is offered.
SUGGEST_PREFIX_FROM = 2
SUBSTRING_FROM = 4

# How an entry matched, best first. EXACT and READ are what typed text
# resolves to when it is not picked from the list (resolve_typed).
EXACT, READ, CODE_PREFIX, NAME_PREFIX, SYNONYM_PREFIX, INSIDE, MEMBER = range(7)

# Words a visitor may type for a grouping that are neither its name nor one of
# its types. They only bring the grouping into the picker, so they live here
# rather than in the rule set, whose version every harmonized value records.
GROUPING_WORDS = {
    'PRECURSOR': ('precancer', 'precancerous', 'premalignant', 'pre-malignant',
                  'preinvasive', 'pre-invasive'),
}


def _word_prefix(folded_text, folded):
    return folded_text.startswith(folded) or f' {folded}' in f' {folded_text}'


def _read_as_sheet_text(text):
    """What the harmonizer makes of *text* as a cancer-type cell: ``[(code, legacy label)]``."""
    return [(candidate.value, candidate.legacy_label)
            for candidate in _resolver().read_cancer_text(text) if candidate.value]


# Samples per cancer type, for the picker: counted once and kept, since the
# picker asks on every keystroke. Measured on prod read-only 2026-12-05: one
# pass over the 19,901 public samples takes about 1 s. A count that lags an
# upload by up to this long only orders the list; it filters nothing.
PICKER_COUNTS_TTL = 3600
_PICKER_COUNTS_KEY = 'harmonize:picker-counts:v5'   # v5: types are every node below a tissue


def picker_counts():
    """``{'oncotree': {code: samples}, 'grouping': {name: samples}, 'specimen_site': {site: samples}, ...}``.

    Over public samples. Also ``samples`` (public samples with standardized
    values), ``typed`` (those of them with a cancer type) and ``types`` (how
    many distinct cancer types those carry), for the home page's figure. A specimen site no sample states counts under
    ``not_stated``, as the filter matches it.

    A node counts every sample under it, as filtering on it returns them.
    Public samples only, for everyone: one cache entry serves every visitor,
    so it cannot hold a count that a member's private project adds. Empty when
    the index cannot be read, so the picker still answers, without counts.
    Indexing a project drops the cached counts (``forget_picker_counts``).
    """
    from django.core.cache import cache

    cached = cache.get(_PICKER_COUNTS_KEY)
    if cached is not None:
        return cached
    from ..feature_index import feature_index_handle, index_access_filter
    pipeline = [
        {'$match': {'$and': [index_access_filter(None), {'harmonized': {'$ne': None}}]}},
        {'$group': {'_id': '$sample_key',
                    'path': {'$first': f'${PREFIX}cancer_type_path'},
                    'groupings': {'$first': f'${PREFIX}groupings'},
                    'site': {'$first': f'${PREFIX}specimen_site'},
                    'type': {'$first': f'${PREFIX}cancer_type'}}},
        {'$group': {'_id': {'path': '$path', 'groupings': '$groupings', 'site': '$site', 'type': '$type'},
                    'samples': {'$sum': 1}}},
    ]
    counts = {'oncotree': {}, 'grouping': {}, 'specimen_site': {}, 'samples': 0, 'typed': 0, 'types': 0,
              'types_by_tissue': {}}
    try:
        combos = list(feature_index_handle.aggregate(pipeline, allowDiskUse=True))
    except Exception:
        logger.exception('Cancer-type picker counts could not be read')
        return counts
    for combo in combos:
        for param, key in (('oncotree', 'path'), ('grouping', 'groupings')):
            for value in dict.fromkeys(combo['_id'].get(key) or ()):
                counts[param][value] = counts[param].get(value, 0) + combo['samples']
        site = combo['_id'].get('site') or NOT_STATED
        counts['specimen_site'][site] = counts['specimen_site'].get(site, 0) + combo['samples']
        counts['samples'] += combo['samples']
        if combo['_id'].get('type'):
            counts['typed'] += combo['samples']
    # A type is an OncoTree node below the tissue level with public samples at
    # or under it: what a visitor can pick, and what a tissue's browse list
    # shows. Counted per tissue (the path's first code) too, and the tissues'
    # counts add up to the whole.
    by_tissue = {}
    for combo in combos:
        path = combo['_id'].get('path') or []
        if len(path) > 1:
            by_tissue.setdefault(path[0], set()).update(path[1:])
    counts['types_by_tissue'] = {tissue: len(types) for tissue, types in by_tissue.items()}
    counts['types'] = sum(counts['types_by_tissue'].values())
    cache.set(_PICKER_COUNTS_KEY, counts, PICKER_COUNTS_TTL)
    return counts


_REFERENCE_BUILDS_KEY = 'harmonize:reference-builds:v1'
# Newest human build first, then the older one; any other build (mm10 on prod)
# after them, by name.
_BUILD_ORDER = ('hg38', 'hg19')


def reference_builds(chosen=()):
    """The reference builds public rows carry, for the search page to offer.

    Read from the index, not written down: prod carries mm10, which dev and the
    local corpus do not, and a fixed list is how the API once offered a build
    its filter refused. Cached with the picker counts and dropped with them. The
    builds the search was made with (*chosen*) are offered even if no public row
    has them.
    """
    from django.core.cache import cache

    builds = cache.get(_REFERENCE_BUILDS_KEY)
    if builds is None:
        from ..feature_index import feature_index_handle, index_access_filter
        try:
            builds = [b for b in feature_index_handle.distinct('reference_build', index_access_filter(None)) if b]
        except Exception:
            logger.exception('Reference builds could not be read')
            builds = list(_BUILD_ORDER)
        else:
            cache.set(_REFERENCE_BUILDS_KEY, builds, PICKER_COUNTS_TTL)
    builds = set(builds) | set(chosen or ())
    return sorted(builds, key=lambda b: (_BUILD_ORDER.index(b) if b in _BUILD_ORDER else len(_BUILD_ORDER), b))


def forget_picker_counts():
    """Drop the cached counts; the next picker request recounts. Never raises.

    The indexer calls this after it writes or removes a project's rows, so a
    new upload's types are counted at once rather than within the hour.
    """
    from django.core.cache import cache

    try:
        cache.delete_many([_PICKER_COUNTS_KEY, _REFERENCE_BUILDS_KEY])
    except Exception:
        logger.exception('Cancer-type picker counts could not be dropped')


def suggest_cancer_types(text, counts=None):
    """Picker entries for *text*: every match, best first.

    Matched against codes, names, the rule set's synonyms and legacy labels,
    and the search groupings. What the text names exactly comes first: a code
    or name, or text the harmonizer itself would read as a type (``lung
    adenocarcinoma``, ``GBM``). Every other match follows by how many samples
    it holds, so typing "sarcoma" lists Osteosarcoma before Mast Cell Sarcoma
    although only the second has the word at the start. Nothing is left out:
    a type with no samples is listed last, not dropped.

    *counts* is ``picker_counts()`` unless given.
    """
    if counts is None:
        counts = picker_counts()
    resolver = _resolver()
    tree, rules = resolver.tree, resolver.rules
    folded = fold(text or '')
    if not folded:
        return []
    best = {}

    def offer(kind, value, rank, matched=None):
        key = (kind, value)
        if key not in best or rank < best[key][0]:
            best[key] = (rank, matched)

    legacy_groupings = {}
    for grouping in rules.groupings:
        for label in grouping.get('legacy_labels') or ():
            legacy_groupings[label] = grouping['name']
        for name in (grouping['name'], grouping.get('label') or ''):
            fname = fold(name)
            if fname == folded:
                offer('grouping', grouping['name'], EXACT)
            elif len(folded) >= SUGGEST_PREFIX_FROM and _word_prefix(fname, folded):
                offer('grouping', grouping['name'], NAME_PREFIX)
        if len(folded) >= SUGGEST_PREFIX_FROM:
            for word in GROUPING_WORDS.get(grouping['name'], ()):
                if _word_prefix(fold(word), folded):
                    offer('grouping', grouping['name'], SYNONYM_PREFIX, word)

    code = tree.by_code.get(folded)
    if code and code != ROOT:
        offer('oncotree', code, EXACT)
    code = tree.by_name.get(folded)
    if code and code != ROOT:
        offer('oncotree', code, EXACT)
    for code, legacy in _read_as_sheet_text(text):
        if legacy in legacy_groupings:
            offer('grouping', legacy_groupings[legacy], READ, text.strip())
        else:
            offer('oncotree', code, READ, text.strip())

    if len(folded) >= SUGGEST_PREFIX_FROM:
        for code, node in tree.nodes.items():
            if code == ROOT:
                continue
            fname = fold(node['name'])
            if fold(code).startswith(folded):
                offer('oncotree', code, CODE_PREFIX)
            if _word_prefix(fname, folded):
                offer('oncotree', code, NAME_PREFIX)
            elif len(folded) >= SUBSTRING_FROM and folded in fname:
                offer('oncotree', code, INSIDE)
        synonyms = dict(rules.synonyms.get('cancer_type', {}))
        synonyms.update(rules.crosswalk.get('label', {}))
        for key, entry in synonyms.items():
            if entry is None or not _word_prefix(key, folded):
                continue
            target = entry['code'] if isinstance(entry, dict) else entry
            legacy = entry.get('legacy_label') if isinstance(entry, dict) else None
            if legacy in legacy_groupings:
                offer('grouping', legacy_groupings[legacy], SYNONYM_PREFIX, key)
            elif target in tree.nodes:
                offer('oncotree', target, SYNONYM_PREFIX, key)

    # A grouping is offered whenever one of its types is: typing "in situ" or
    # "adenoma" offers Precursor lesions as well as each type. It is ordered
    # like any match, so as a rule it leads the list by holding the most samples.
    under = {code: grouping['name'] for grouping in rules.groupings
             for code in grouping.get('subtrees') or ()}
    for kind, code in list(best):
        if kind == 'oncotree':
            for above in tree.path(code):
                if above in under:
                    offer('grouping', under[above], MEMBER)

    # Exact first; then by samples; then, among equal counts (the types with
    # none, above all), how the text matched, names that start with it, and
    # shorter names, which are the broader types.
    def order(item):
        (kind, value), (rank, _matched) = item
        held = counts.get(kind, {}).get(value, 0)
        if kind == 'grouping':
            return (rank > READ, -held, rank, False, 0, 0, value)
        node = tree.nodes[value]
        name = fold(node['name'])
        return (rank > READ, -held, rank, not name.startswith(folded), len(name), node['level'], value)

    counted = bool(counts.get('oncotree'))
    return [_entry(kind, value, rank, matched,
                   counts.get(kind, {}).get(value, 0) if counted else None)
            for (kind, value), (rank, matched) in sorted(best.items(), key=order)]


def _entry(kind, value, rank, matched, count=None):
    """One picker entry; *count* is its samples, None when they could not be counted."""
    tree = _resolver().tree
    if kind == 'grouping':
        grouping = _grouping(value)
        return {'param': 'grouping', 'value': value, 'name': grouping.get('label') or value,
                'text': grouping_text(value), 'exact': rank <= READ,
                'detail': _group_detail(grouping),
                'matched': matched, 'count': count}
    node = tree.nodes[value]
    above = [tree.nodes[c]['name'] for c in tree.path(value)[:-1]]
    return {'param': 'oncotree', 'value': value, 'name': node['name'], 'text': node_text(value),
            'exact': rank <= READ, 'detail': ' › '.join(above) if above else 'Tissue',
            'matched': matched if matched and fold(matched) != fold(node['name']) else None,
            'count': count}


def _group_detail(grouping, shown=3):
    names = [node_text(code) for code in grouping.get('subtrees') or ()]
    more = f' and {len(names) - shown} more' if len(names) > shown else ''
    return 'Group: ' + ', '.join(names[:shown]) + more


def resolve_typed(text):
    """Text typed in the picker and not picked from its list: ``(entry, candidates)``.

    *entry* is set when the text names one cancer type exactly, as a code, a
    name, or text the harmonizer reads as one; or names a grouping and types
    under it. Otherwise *entry* is None and *candidates* are what the visitor
    can choose from: the search is not run on a guess.
    """
    entries = suggest_cancer_types(text)
    exact = [e for e in entries if e['exact']]
    groupings = [e for e in exact if e['param'] == 'grouping']
    if len(groupings) == 1:
        grouping = _grouping(groupings[0]['value'])
        tree = _resolver().tree
        inside = all(e['param'] == 'grouping' or any(
            tree.is_ancestor_or_self(top, e['value']) for top in grouping.get('subtrees') or ())
            for e in exact)
        if inside:
            return groupings[0], entries
    codes = {e['value'] for e in exact}
    if len(codes) == 1:
        return exact[0], entries
    return None, entries
