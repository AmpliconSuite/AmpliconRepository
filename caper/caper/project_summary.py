"""The breakdowns in the project page's metadata summary.

Everything here is pure and counts samples, never amplicons. A breakdown is

    {'key', 'label', 'help', 'note', 'of', 'stated', 'rows', 'absent_params'}

``of`` is how many samples the field applies to and ``stated`` how many of
them have a value. Each row is ``{'label', 'count', 'params'}``: ``params``
are the search-page parameters that find exactly those samples within the
project, None where no search does. ``absent_params`` are the same for the
samples with no value.

A field with a single value says nothing as a chart, so it is returned as a
*fact* instead: ``{'label', 'value', 'count', 'of', 'params'}``.
"""

from collections import Counter
from statistics import median

import pandas as pd

# An uploaded column is a breakdown when its values repeat. These bounds keep
# identifiers, dates and measurements out.
MAX_UPLOADED_VALUES = 40
FEW_VALUES = 12
MAX_NUMERIC_VALUES = 10
MAX_UPLOADED_BREAKDOWNS = 12
MAX_VALUE_LENGTH = 120
MAX_FACT_LENGTH = 60

# (label, first year, last year).
ADULT_AGES = (('18–39', 18, 39), ('40–59', 40, 59), ('60–79', 60, 79), ('80 or older', 80, None))
# For a project whose samples are mostly under 18; any other has one group for them.
CHILD_AGES = (('0–4', 0, 4), ('5–9', 5, 9), ('10–14', 10, 14), ('15–17', 15, 17))


def _row(label, count, params=None):
    return {'label': label, 'count': count, 'params': params}


def _fact(label, row, of):
    return {'label': label, 'value': row['label'], 'count': row['count'], 'of': of, 'params': row['params']}


# ── Standardized fields ─────────────────────────────────────────────────────

# Fields in the order shown. The assay parts come right after the specimen:
# they vary in few projects, and where they do (genomic and cell-free DNA,
# short and long reads) it is what a reader most needs to know. Survival and
# age are handled on their own.
STANDARD_FIELDS = ('species', 'tissue', 'specimen_kind', 'assay_analyte', 'assay_strategy', 'assay_read_type',
                   'assay_resolution', 'disease_state', 'specimen_site', 'sex', 'age', 'overall_survival',
                   'idh_status', 'h3_status', 'codel_1p19q')


def _years(value):
    return f'{round(value, 1):g}'


def _age_rows(samples):
    """``(rows, note)``: samples per age group, youngest first.

    Under 18 is the ``pediatric`` value, which a sheet can state without an age.
    """
    ages, minors, adults = [], [], []
    for flat in samples:
        years, pediatric = flat.get('age_years'), flat.get('pediatric')
        if years is not None:
            ages.append(years)
        if pediatric or (years is not None and years < 18):
            minors.append(years)
        elif years is not None or pediatric is False:
            adults.append(years)

    rows = []

    def add(label, group, params):
        if group:
            rows.append(_row(label, len(group), params))

    def add_bins(bins, people):
        for label, low, high in bins:
            group = [years for years in people
                     if years is not None and low <= years and (high is None or years < high + 1)]
            params = {'age_min': str(low)}
            if group and high is not None:
                # Ages can be fractional: 39.5 is in 18-39, and the filter's bound is inclusive.
                params['age_max'] = str(high) if max(group) <= high else f'{high}.99'
            add(label, group, params)

    if len(minors) > len(adults) and any(years is not None for years in minors):
        add_bins(CHILD_AGES, minors)
        add('Under 18, age not given', [years for years in minors if years is None], None)
    else:
        add('Under 18', minors, {'pediatric': 'true'})
    add_bins(ADULT_AGES, adults)
    add('18 or older, age not given', [years for years in adults if years is None], None)
    note = ''
    if len(ages) > 1:
        note = f'Median {_years(median(ages))} years, range {_years(min(ages))}–{_years(max(ages))}'
    return rows, note


def standardized_breakdowns(samples):
    """``{'breakdowns', 'facts', 'unstated'}`` of a project's harmonized samples.

    *samples* are flat values as ``indexing.flat_values`` stores them.
    ``unstated`` names the fields no sample has a value for; the glioma
    markers are left out of it, since most projects never record them.
    """
    from .harmonize import query
    from .harmonize.vocab import MARKERS, SPECIES

    breakdowns, facts, unstated = [], [], []
    for field in STANDARD_FIELDS:
        missing_reason = f'{field}:not_applicable'
        applies = [flat for flat in samples if missing_reason not in (flat.get('absent') or ())]
        if not applies:
            continue
        label, note = query.FIELD_LABELS[field], ''
        if field == 'age':
            rows, note = _age_rows(applies)
        else:
            counts = Counter()
            for flat in applies:
                value = (True if flat.get('has_os') else None) if field == 'overall_survival' else flat.get(field)
                if value is not None:
                    counts[value] += 1
            rows = []
            for value, n in sorted(counts.items(), key=lambda vc: (-vc[1], str(vc[0]))):
                if field == 'overall_survival':
                    text, params = 'Recorded', {'has_os': 'true'}
                elif field == 'tissue':
                    text = query.site_label(value)
                    # The search matches the cancer type's path, so it finds these
                    # samples only when the tissue came with a cancer type.
                    in_path = sum(value in (flat.get('cancer_type_path') or ()) for flat in samples)
                    params = {'oncotree': value} if in_path == n else None
                elif field == 'species':
                    text, params = SPECIES.get(value, str(value)), {'species': str(value)}
                elif field == 'specimen_site':
                    text, params = query.site_label(value), {field: value}
                else:
                    text, params = query.field_value_label(field, value), {field: value}
                rows.append(_row(text, n, params))
        stated = sum(row['count'] for row in rows)
        if not stated:
            if field not in MARKERS:
                unstated.append(label)
            continue
        if len(rows) == 1 and not note:
            facts.append(_fact(label, rows[0], len(applies)))
            continue
        # "Not stated" finds not-applicable samples too, so it finds these
        # samples only when there are none.
        exact = field in query.NOT_STATED_FILTERS and len(applies) == len(samples)
        breakdowns.append({'key': field, 'label': label, 'help': query.FIELD_HELP.get(field, ''),
                           'note': note, 'of': len(applies), 'stated': stated, 'rows': rows,
                           'absent_params': {field: query.NOT_STATED} if exact and stated < len(applies) else None})
    return {'breakdowns': breakdowns, 'facts': facts, 'unstated': unstated}


# ── Uploaded columns ────────────────────────────────────────────────────────

def _cell_text(value):
    """A cell as text, blank for NaN; text skips pandas, which is most of the cost on a large sheet."""
    if not isinstance(value, str):
        if value is None:
            return ''
        try:
            if bool(pd.isna(value)):
                return ''
        except (TypeError, ValueError):
            pass
        value = str(value)
    value = value.strip()
    return '' if value.lower() == 'nan' else value


def _is_number(text):
    try:
        float(text)
    except ValueError:
        return False
    return True


def _column_label(column):
    text = str(column).replace('_', ' ').strip()
    return text[:1].upper() + text[1:]


def uploaded_breakdowns(samples, skip=('cancer_type',)):
    """``(breakdowns, facts)`` of the uploaded metadata, as written.

    *samples* are the metadata dicts of the samples that have any. A column is
    counted when its values repeat; identifiers, dates and measurements are
    left out, as are the columns in *skip*. No row has ``params``: the search
    page has no filter on arbitrary columns.
    """
    columns = {}
    for metadata in samples:
        for column, value in metadata.items():
            values = columns.setdefault(column, {})
            if values is None:
                continue
            text = _cell_text(value)
            if not text:
                continue
            values[text] = values.get(text, 0) + 1
            if len(values) > MAX_UPLOADED_VALUES:
                columns[column] = None
    breakdowns, facts = [], []
    total = len(samples)
    for column, values in columns.items():
        if not values or str(column).strip().lower() in skip:
            continue
        stated = sum(values.values())
        distinct = len(values)
        if distinct == 1:
            text = next(iter(values))
            # With one sample every column has one value, its identifiers included.
            if stated > 1 and len(text) <= MAX_FACT_LENGTH:
                facts.append(_fact(_column_label(column), _row(text, stated), total))
            continue
        repeats = distinct * 2 <= stated or (distinct <= FEW_VALUES and distinct < stated)
        if not repeats or (distinct > MAX_NUMERIC_VALUES and all(map(_is_number, values))):
            continue
        if len(breakdowns) == MAX_UPLOADED_BREAKDOWNS:
            continue
        rows = [_row(text[:MAX_VALUE_LENGTH], n)
                for text, n in sorted(values.items(), key=lambda item: (-item[1], item[0]))]
        breakdowns.append({'key': str(column), 'label': _column_label(column), 'help': '', 'note': '',
                           'of': total, 'stated': stated, 'rows': rows, 'absent_params': None})
    return breakdowns, facts
