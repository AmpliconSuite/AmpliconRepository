"""A search on the Advanced search page, written as an API call.

The page and ``/api/v1/features/`` answer the same question over the same
index -- one row per feature -- and the page's standardized filters already
carry the API's parameter names. This writes the rest of a page search in the
API's terms, so the page can show a visitor (or an agent reading it) the call
that returns the same rows as JSON.

Where the page asks something the API cannot, the call is not bent to look
equivalent: each difference is returned as a note, and the page shows it
beside the URL.
"""
from urllib.parse import urlencode

from django.core.exceptions import DisallowedHost

from .classifications import canonical_classification

FEATURES_PATH = '/api/v1/features/'
SAMPLES_PATH = '/api/v1/features/samples/'


def classification_params(no_filter, amp_classes, include_no_amp):
    """The page's amplification-type boxes as API ``classification`` values.

    Every box ticked, or none, is no filter on either side: the API, like the
    page, then returns the samples with no amplicon too, as rows classified
    ``None``. Otherwise the ticked types, and ``None`` for No-Amp.
    """
    if no_filter:
        return []
    values = [canonical_classification(c) for c in amp_classes]
    if include_no_amp:
        values.append(canonical_classification('none'))
    return list(dict.fromkeys(values))


def build(*, gene_request, classifications, project_ids, project_name,
          name_matched_ids, sample_name, legacy_fields, harmonized_params,
          result_sample_names, include_unknown_amp_mode=False):
    """``{'params', 'notes'}`` for a search the page ran, or ``{'params': None, 'notes'}``.

    ``name_matched_ids`` are the ids of the projects the typed project-name
    text matched, as the page's search matched them (``find_projects_by_name``);
    None when no name was typed. ``result_sample_names`` are the sample names in
    the page's results, used to say when the page's sample-name match reached
    names that do not contain the text.
    """
    params, notes = [], []

    terms = list(gene_request.get('terms') or [])
    if any('*' in term for term in terms):
        notes.append('Gene wildcards (*) are a feature of this page only; the API '
                     'takes gene names and Gene IDs.')
    if terms:
        joined = ','.join(terms)
        if gene_request.get('match') == 'all' and len(terms) > 1:
            params.append(('gene_all', joined))
            if gene_request.get('scope') != 'sample':
                params.append(('same_amp', 'true'))
        else:
            params.append(('gene_any', joined))
        if include_unknown_amp_mode:
            params.append(('include_unknown_amp_mode', 'true'))

    params.extend(('classification', value) for value in classifications)

    ids = [str(i) for i in project_ids]
    if name_matched_ids is not None:
        matched = [str(i) for i in name_matched_ids]
        ids = [i for i in ids if i in matched] if ids else matched
        if not ids:
            what = (f'None of the chosen projects has a name matching "{project_name}"'
                    if project_ids else f'No project has a name matching "{project_name}"')
            notes.append(what + ', so this page searched nothing; an API call without '
                         'a project would search every project.')
            return {'params': None, 'notes': notes}
    if ids:
        params.append(('project_id', ','.join(ids)))

    if sample_name:
        if any(ch in sample_name for ch in '"*&|'):
            notes.append('The sample box reads " * & | as operators; the API\'s '
                         'sample_name_contains takes plain text, so that part is '
                         'left out of this call.')
        else:
            params.append(('sample_name_contains', sample_name))
            needle = sample_name.strip().lower()
            other = sorted({n for n in result_sample_names
                            if isinstance(n, str) and needle not in n.lower()})
            if other:
                shown = ', '.join(other[:3]) + (f' and {len(other) - 3} more' if len(other) > 3 else '')
                notes.append(f'This page also matched sample names spelled differently '
                             f'({shown}); sample_name_contains matches the text as typed. '
                             'Use sample_name for one exact name.')

    for label in legacy_fields:
        notes.append(f'The old free-text {label} filter has no API equivalent and is '
                     'left out; the standardized filters on this page have one.')

    for name, values in harmonized_params:
        params.extend((name, value) for value in values)

    return {'params': params, 'notes': notes}


def urls(request, params):
    """The features and samples URLs for ``params``: absolute, so a copy works anywhere.

    Relative when the request's host is not one this site answers to: the page
    still renders, as it did before it showed a call.
    """
    query = urlencode(params, safe=',')
    suffix = ('?' + query) if query else ''
    return {'features': absolute(request, FEATURES_PATH + suffix),
            'samples': absolute(request, SAMPLES_PATH + suffix)}


def absolute(request, path):
    """``path`` as a full URL on this site; the path itself for a host the site does not answer to."""
    try:
        return request.build_absolute_uri(path)
    except DisallowedHost:
        return path
