"""The metadata sheet's standard columns, for the upload instructions on the create and edit pages.

Built from the vocabulary the resolver reads (``harmonize.sheet``), so the
accepted values a page lists are the ones the site accepts.
"""
from django import template

from ..harmonize import sheet, vocab

register = template.Library()


@register.simple_tag
def metadata_sheet_columns():
    """``harmonize.sheet.standard_columns`` and the OncoTree release, for the guide."""
    return {'columns': sheet.standard_columns(), 'release': vocab.RELEASE,
            'read_columns': sorted(sheet.READ_COLUMNS)}
