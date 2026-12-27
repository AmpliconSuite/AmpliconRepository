from re import sub
from django import template

from caper.publications import publication_url as resolve_publication_url

register = template.Library()

# The resolver itself lives in caper.publications: the site statistics count
# distinct publications with the same logic, and they cannot import a template
# library to get at it.
register.filter('publication_url', resolve_publication_url)

@register.filter
def replace_urls(content):
    if not content:
        return content

    url_regex = r'(((https?://)|(www\.))[^\s]+)'
    return sub(url_regex, lambda x: '<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>'.format(x.group(), x.group()), content)

@register.filter
def sort_dict_by_value_desc(dictionary):
    """
    Sort a dictionary by its values in descending order.
    Returns a list of tuples (key, value) sorted by value.
    """
    if not dictionary:
        return []
    return sorted(dictionary.items(), key=lambda x: x[1], reverse=True)

@register.filter
def lookup(dictionary, key):
    """
    Look up a value in a dictionary by key.
    Returns empty string if key not found.
    """
    if not dictionary:
        return ''
    return dictionary.get(key, '')



def bp_text(value):
    """A length in base pairs as the sample page shows it: ``174 bp``,
    ``19.7 kbp``, ``32.42 Mbp``; ``''`` for anything that is not a length."""
    try:
        bp = float(value)
    except (TypeError, ValueError):
        return ''
    if bp != bp or bp < 0:
        return ''
    if bp < 1e3:
        return f'{int(bp)} bp'
    return f'{bp / 1e3:.1f} kbp' if bp < 1e6 else f'{bp / 1e6:.2f} Mbp'


@register.filter
def bp_size(value):
    return bp_text(value)


# A feature's genes as the sample page lists them.  Up to this many, every gene
# is shown; past it, the oncogenes are, and the rest are a click away.  The
# search results' Genes column folds at the same count.
GENES_SHOWN = 5


def _gene_names(value):
    if isinstance(value, str):
        value = value.split(',')
    return [str(g).strip() for g in value or [] if str(g).strip()]


@register.filter
def feature_genes(feature):
    """The Genes cell of a feature row: oncogenes in bold and first, then the
    rest; with more than ``GENES_SHOWN`` genes, the oncogenes and an "All N
    genes" list."""
    from django.utils.html import format_html, format_html_join
    from django.utils.safestring import mark_safe
    oncogenes = _gene_names(feature.get('Oncogenes'))
    onco = {g.upper() for g in oncogenes}
    genes = _gene_names(feature.get('All_genes'))
    # Every oncogene, even one All_genes does not name.
    seen = {g.upper() for g in genes}
    genes += [g for g in oncogenes if g.upper() not in seen]
    ordered = ([g for g in genes if g.upper() in onco] + [g for g in genes if g.upper() not in onco])

    # As GenePopover.html (includes/gene_popover.html) writes them.
    def name(g):
        if g.upper() in onco:
            return format_html('<span class="gene-name is-onco" role="button" tabindex="0"><b>{}</b></span>', g)
        return format_html('<span class="gene-name" role="button" tabindex="0">{}</span>', g)

    def names(gs):
        return format_html_join(', ', '{}', ((name(g),) for g in gs))

    if len(ordered) <= GENES_SHOWN:
        return names(ordered)
    shown = [g for g in ordered if g.upper() in onco]
    items = format_html_join('', '<li>{}</li>', ((name(g),) for g in ordered))
    return format_html(
        '{}<button type="button" class="uf-more" aria-expanded="false">All {} genes</button>'
        '<ul class="uf-genes" hidden><li class="uf-genes-head">All {} genes, oncogenes in bold</li>{}</ul>',
        format_html('<div>{}</div>', names(shown)) if shown else mark_safe(''), len(ordered), len(ordered), items)
