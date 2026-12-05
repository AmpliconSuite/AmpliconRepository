"""The search form's standardized filters, built from the vocabulary rather than written into the template.

The form is on every page (the header's Advanced search), so its options come
from a tag instead of each view's context.
"""
from django import template

from ..harmonize import query

register = template.Library()


@register.simple_tag
def harmonized_search_form(user_query=None):
    """``harmonize.query.form_fields`` for the filters a search was made with."""
    parsed = user_query.get('harmonized') if isinstance(user_query, dict) else None
    return query.form_fields(parsed or {})
