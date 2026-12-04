"""When two raw values are the same evidence.

Folding is case-insensitive and ignores punctuation and runs of whitespace, and
nothing else: it never merges strings that differ in a letter, so "Naïve" and
"Naive" stay apart. Blank-equivalent values are dropped before anything else
sees them, so a blank cell and an absent column are the same evidence.
"""

import math
import re
import unicodedata

# What a submitter writes when they mean "nothing here". Compared after folding.
# 'not provided' is also the aggregator's placeholder for a sample-table column
# the submitter left empty.
BLANK_VALUES = frozenset({
    '', 'nan', 'none', 'null', 'na', 'n a', 'unknown', 'not available',
    'not reported', 'data not available', 'not provided',
})

_NON_WORD = re.compile(r'[\W_]+', re.UNICODE)

# A cell holding several values, as HCMI writes them ("Metastatic | Primary").
MULTI_VALUE_SEPARATOR = '|'


def fold(value):
    """Lower-cased, punctuation and whitespace collapsed to single spaces."""
    text = unicodedata.normalize('NFKC', str(value)).casefold()
    return _NON_WORD.sub(' ', text).strip()


def is_blank(value):
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    return fold(value) in BLANK_VALUES


def as_text(value):
    """The raw value as the string evidence records it, or None when blank."""
    if is_blank(value):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return ' '.join(str(value).split())


def parts(value):
    """The non-blank values of a cell that may hold several, folded."""
    pieces = str(value).split(MULTI_VALUE_SEPARATOR)
    return [fold(piece) for piece in pieces if not is_blank(piece)]


def as_number(value):
    """A finite float from a numeric cell, or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).strip())
    except ValueError:
        return None
    return number if math.isfinite(number) else None
