"""The search page's standardized filters, built from the vocabulary rather than written into the template."""
from django import template

from ..harmonize import query

register = template.Library()


@register.simple_tag
def harmonized_search_form(user_query=None):
    """``harmonize.query.advanced_form`` for the filters a search was made with."""
    parsed = user_query.get('harmonized') if isinstance(user_query, dict) else None
    return query.advanced_form(parsed or {})
