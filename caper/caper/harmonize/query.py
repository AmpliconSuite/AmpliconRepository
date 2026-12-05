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

from .normalize import fold
from .vocab import ASSAY_PARTS, DISEASE_STATES, ROOT, SEXES, SPECIES, SPECIMEN_KINDS

PREFIX = 'harmonized.'

# Filters with a closed set of values: parameter -> (flat field, accepted values).
ENUM_FILTERS = {
    'specimen_kind': ('specimen_kind', SPECIMEN_KINDS),
    'disease_state': ('disease_state', DISEASE_STATES),
    'sex': ('sex', SEXES),
    **{part: (part, values) for part, values in ASSAY_PARTS.items()},
}

BOOL_FILTERS = {'pediatric': 'pediatric', 'has_os': 'has_os'}

# Several values of these are an OR. The rest take one value.
REPEATABLE = ('oncotree', 'grouping', 'species') + tuple(ENUM_FILTERS)

# The lowest confidence a sample's values may carry, as indexing ranks it: a
# human value outranks every labelled confidence.
CONFIDENCE_RANKS = {'low': 1, 'medium': 2, 'high': 3, 'human': 4}

PARAMS = (('oncotree', 'grouping', 'species') + tuple(ENUM_FILTERS) + tuple(BOOL_FILTERS)
          + ('age_min', 'age_max', 'min_confidence'))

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


def enum_values(name, values):
    accepted = ENUM_FILTERS[name][1]
    folded = [str(value).strip().lower() for value in values]
    unknown = [value for value, f in zip(values, folded) if f not in accepted]
    if unknown:
        raise HarmonizedFilterError(
            f"'{name}' takes one of {', '.join(accepted)}; got {', '.join(repr(v) for v in unknown)}.")
    return list(dict.fromkeys(folded))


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
    below it; a sample with no harmonized value at all has no rank and is not
    kept.
    """
    found = []
    if 'oncotree' in parsed:
        found.append({PREFIX + 'cancer_type_path': {'$in': parsed['oncotree']}})
    if 'grouping' in parsed:
        found.append({PREFIX + 'groupings': {'$in': parsed['grouping']}})
    if 'species' in parsed:
        found.append({PREFIX + 'species': {'$in': parsed['species']}})
    for name, (field, _) in ENUM_FILTERS.items():
        if name in parsed:
            found.append({PREFIX + field: {'$in': parsed[name]}})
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
    return found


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
