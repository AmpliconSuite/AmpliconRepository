"""``GET /api/v1/features/`` -- search amplicons, and count them, from the index.

The project endpoints answer "what is in this project". This answers "which
samples, anywhere, look like *this*" -- and it is the question an agent actually
arrives with. Until now the only way to ask it was to list every project, fetch
every project's samples, and filter client-side, which transfers the whole
corpus to answer a question about a handful of rows.

## Why this is built on the feature index and never on ``perform_search``

``perform_search`` loads every candidate project document, ``runs`` payload and
all, and filters in pandas. Measured on prod on 2026-09-07 that is 61.5 MiB and
2.73 s for a single gene, and the cost does not depend on the query: an absent
gene costs the same as ``MYC``. A published contract built on that would bake in
a limit that could not be paginated out of, because the rows are materialised
before anything can slice them. Cursor pagination, ``count_only`` and field
selection are all in from the first commit for that reason -- they are cheap
now, and they are impossible to add later without changing what the endpoint
means.

## What the parameters guarantee

Every clause is internally one operator, so no query's meaning depends on
precedence. ``gene_any`` is an OR, ``gene_all`` is an AND, and supplying both
ANDs the two clauses together -- which is unambiguous and is the kind of query
an agent composes ("MYC and CDK4, plus at least one receptor"). There is no
syntax for a mixed expression, so a mixed expression is not rejected by a
validator, it is unexpressible. That is worth more than a check: today's UI
query language accepts ``MYC|EGFR&CDK4``, gives ``&`` precedence, leaves ``|``
as literal text inside the term, and returns zero rows for a gene literally
named ``MYC|EGFR`` -- with no error.

## The one place a wrong answer is possible, and what is done about it

The index is derived from ``runs``, so a project written around the lifecycle
hooks would leave it stale, and a search would report fewer rows than the site
holds. Rather than serve that silently, every request checks
``index_is_usable()`` and a stale index is a 503 with a ``code`` a client can
back off on -- not an empty result set that reads like an answer. The search
page can fall back to the slow path; an API contract cannot, because the caller
has no way to tell a real zero from a broken index.
"""

import base64
import binascii
import logging
import re
from urllib.parse import quote

from bson.objectid import ObjectId
from bson.errors import InvalidId

from .classifications import (
    ACCEPTED_CLASSIFICATION_INPUTS, CANONICAL_CLASSIFICATIONS,
    NO_AMPLICON_CANONICAL, canonical_classification,
)
from .harmonize import query as harmonized_query
from .request_url import absolute_url
from .gene_ids import ambiguous_message, not_tracked_message
from .feature_index import (
    FEATURE_ONLY, IN_UNKNOWN_FEATURE, REFERENCE_EQUIVALENCE, UNKNOWN_FEATURE_GENES_DISPLAY, UNKNOWN_FEATURES_KNOWN,
    WITH_UNKNOWN_FEATURES, feature_index_handle, gene_term_clause, index_access_filter,
    index_is_usable, normalize_gene, sample_index_handle,
)

# Where a gene term matches: on the feature, as always, or with this also in
# the feature's neighboring unknown amplification mode region (#805,
# feature_index.UNKNOWN_FEATURE_GENES).
INCLUDE_UNKNOWN_FEATURES_PARAM = 'include_unknown_amp_mode'

# A page is capped so that one request cannot ask for the corpus.  500 is not a
# performance limit -- it is the point past which a caller should be using the
# cursor, which costs them nothing and keeps each response bounded.
DEFAULT_LIMIT = 50
MAX_LIMIT = 500

# A gene AND query has to intersect samples, and the intersection is done by
# reading the matching rows' sample keys.  That read is bounded so a two-gene
# query against a very common pair cannot pull an unbounded key list into
# memory; past the bound the request is refused with a code that says to narrow
# it, rather than being served slowly or partially.
MAX_AND_SAMPLE_KEYS = 200_000

# A substring match over sample names resolves to an $in of exact names, so the
# list it produces is the query.  Bounded for the same reason as the AND
# intersection above: 's' matches most of the corpus, and an $in of seventeen
# thousand names is not a query anyone meant to write.  Past the bound the
# caller is told to narrow it rather than served a scan.
MAX_SAMPLE_NAME_MATCHES = 500

# What a row reports.  Field selection picks from exactly this set: a client
# asking for a field that does not exist is told, rather than silently getting a
# response missing the column it was counting on.
ROW_FIELDS = (
    'project_id', 'project_name', 'sample_name', 'feature_id',
    'classification', 'genes', 'gene_ids', 'oncogenes', 'locations', 'reference_build',
    'feature_max_copy_number', 'feature_median_copy_number',
    'complexity_score', 'captured_interval_length',
    'sample_type', 'cancer_type', 'tissue_of_origin', 'harmonized_values', 'project_url',
    'sample_url', 'sample_page_url',
    'unknown_amp_mode_genes', 'unknown_amp_mode_known', 'matched_in',
)
DEFAULT_FIELDS = ROW_FIELDS

# Every query parameter ``/api/v1/features/`` accepts.  Anything else is a 400
# rather than silence.  Silence is the dangerous answer here: an unrecognised
# filter that is ignored does not narrow the query, so the caller gets the whole
# corpus back and reads it as the answer to the question they thought they
# asked.  That is exactly how ``tissue_of_origin`` went unnoticed -- see below.
ACCEPTED_PARAMS = frozenset({
    'gene_any', 'gene_all', 'same_amp', 'classification', 'oncogenes_only',
    'project_id', 'project_name', 'sample_name', 'sample_name_contains',
    'sample_type', 'cancer_type',
    'tissue_of_origin', 'reference_build', 'fields', 'limit', 'cursor',
    'count_only', INCLUDE_UNKNOWN_FEATURES_PARAM,
    # DRF's own content negotiation reads this one; it is not ours to refuse.
    'format',
    # Harmonized sample metadata (harmonize/query.py): filters on the values
    # resolved against OncoTree and the closed vocabularies, beside the raw
    # free-text ones above, which keep their meaning.
    *harmonized_query.PARAMS,
})

# ``/features/facets/`` keys its tissue facet ``tissue_of_origin``, and a row
# reports the field under that name too, but the filter originally accepted only
# ``tissue``.  So a client that read the facets response and filtered on the name
# it found there had its parameter silently dropped and got every row back.
# Measured on prod 2026-09-08: ``?tissue_of_origin=lung`` returned 37,795 -- the
# whole corpus -- where ``?tissue=lung`` returned 467.  The facet name is now the
# parameter name; ``tissue`` stays accepted so existing callers keep working.
#
# ``page_size`` is DRF's name for a page length, and agents guess it: prod's ALB
# logs carry 15 ``page_size`` requests refused between 2026-10-01 and 10-10,
# from 12 addresses in Google's agent-fetcher ranges.  A page length can only
# shorten an answer, never widen it, so it is an alias of ``limit``.
PARAM_ALIASES = {'tissue': 'tissue_of_origin', 'page_size': 'limit'}

# The filters that take several values, as OR (?classification=ecDNA&classification=BFB).
# Every other parameter takes one, and a repeat of it with a different value is a 400.
# Before that check the last value won silently, and since these four do repeat, a
# client reasonably repeats the rest too: measured on prod 2026-10-21,
# ?gene_any=MYC&gene_any=EGFR counted 429 samples, EGFR's alone, where
# ?gene_any=MYC,EGFR counts 816.
#
# ``project_id`` joined them on 2026-12-10, so that a search on the Advanced
# search page that names several projects (a Cohort pick names every project
# of a paper) can be written as one API call.  An id cannot contain a comma, so
# comma-joined ids are read as several too.
#
# ``reference_build`` joined them on 2026-12-11, for the same reason: the
# Advanced search page ticks builds in any combination (hg19 and hg38 without
# mm10), and its "as an API call" link must say the same thing.
REPEATABLE_PARAMS = frozenset({'classification', 'sample_type', 'cancer_type',
                               'tissue_of_origin', 'project_id', 'reference_build',
                               *harmonized_query.REPEATABLE})

# How to ask for several values of a parameter that takes one.
_ONE_VALUE_HINTS = {
    'gene_any': "join the genes with commas: ?gene_any=MYC,EGFR",
    'gene_all': "join the genes with commas: ?gene_all=MYC,PVT1",
}

# ``/features/samples/`` takes every filter ``/features/`` takes and answers at
# a different granularity, so its parameter set is derived from that one rather
# than written out again -- a second list here is a list that falls behind.
# ``fields`` and ``count_only`` are row-shaped and have no meaning on a sample.
SAMPLE_ACCEPTED_PARAMS = (ACCEPTED_PARAMS - {'fields', 'count_only'})

# Campaign tags a referrer appends to every link it hands out.  ChatGPT adds
# ``utm_source=chatgpt.com``: prod's ALB logs carry 15 such API requests
# between 2026-09-15 and 2026-10-02, all to /projects/ routes, which ignore
# unknown parameters.  The first one sent to /features/ was refused with a 400.
# A tag never narrows a query, so ignoring it cannot widen an answer, which is
# what the refusal above exists to prevent.
IGNORED_PARAM_PREFIXES = ('utm_',)

# A whole query string percent-encoded into one value: ChatGPT handed out
# ``?gene_any=EGFR%26classification%3DecDNA%26cancer_type%3DGlioblastoma`` on
# 2026-10-16, which decodes to one gene named "EGFR&classification=ecDNA&..."
# and answered 200 with count 0 -- a confident "none" for a question that was
# never asked.  A bare ``&`` is not the signal: a real project is named
# "COLO320 DM & HSR hg38" (9 requests 2026-09-15..10-15).  Nor is ``=``:
# cursors are base64 and end in it (all 48 encoded ``=`` in that month).  An
# ``&`` followed by one of this API's own parameter names and ``=`` is.
_PACKED_PARAM = re.compile(r'&\s*([A-Za-z_]+)=')


def _reject_packed_value(name, value):
    for match in _PACKED_PARAM.finditer(str(value)):
        packed = match.group(1)
        if (packed in ACCEPTED_PARAMS or packed in PARAM_ALIASES
                or packed.startswith(IGNORED_PARAM_PREFIXES)):
            raise FeatureQueryError(
                f"'{name}' is {value!r}, which is several parameters encoded "
                "into one value: the '&' and '=' between them arrived as %26 "
                "and %3D. Send them unencoded: "
                f"?{name}={value}.", 'invalid_parameter')


def reject_unknown_params(params, accepted=None):
    """400 on any parameter this endpoint does not implement.

    Also 400 on a value that carries further parameters inside it
    (_PACKED_PARAM), which would otherwise filter on a name nothing matches.

    Returns the parameter names folded through PARAM_ALIASES, so the caller of
    this function reads canonical names only.  Referrer tracking tags
    (IGNORED_PARAM_PREFIXES) are neither refused nor returned.
    """
    accepted = ACCEPTED_PARAMS if accepted is None else accepted
    seen = {}
    unknown = []
    for name in params.keys():
        if name.startswith(IGNORED_PARAM_PREFIXES):
            continue
        canonical = PARAM_ALIASES.get(name, name)
        if canonical not in accepted:
            unknown.append(name)
        else:
            seen[canonical] = name
    if unknown:
        raise FeatureQueryError(
            '%s is not a parameter of this endpoint. Accepted: %s.'
            % (', '.join(repr(u) for u in sorted(unknown)),
               ', '.join(sorted(accepted))),
            'invalid_parameter')
    for name in params.keys():
        canonical = PARAM_ALIASES.get(name, name)
        if canonical not in seen:
            continue
        values = params.getlist(name) if hasattr(params, 'getlist') else [params[name]]
        for value in values:
            _reject_packed_value(name, value)
        # 'format' is DRF's, read before this runs, so it is not ours to refuse.
        if canonical not in REPEATABLE_PARAMS and canonical != 'format' and len(set(values)) > 1:
            hint = _ONE_VALUE_HINTS.get(canonical, 'send one value, or one query per value')
            raise FeatureQueryError(
                f"{name!r} takes one value and was sent {len(values)} "
                f"({', '.join(repr(v) for v in values)}); {hint}.",
                'invalid_parameter')
    return seen


class FeatureQueryError(Exception):
    """A caller's request cannot be answered as asked.

    Carries the stable ``code`` the v1 error contract promises, because the
    prose is not what a program should branch on.
    """

    def __init__(self, message, code='bad_request', status_code=400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Parameters
# ---------------------------------------------------------------------------

_TRUE = {'true', '1', 'yes', 'on'}
_FALSE = {'false', '0', 'no', 'off', ''}


def parse_bool(value, name, default=False):
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise FeatureQueryError(
        f"'{name}' must be true or false, not {value!r}.", 'invalid_parameter')


def parse_csv(value):
    """A comma-delimited list, the OpenAPI ``style: form, explode: false`` shape.

    Comma rather than a repeated parameter or ``&``: ``&`` cannot survive a URL
    (``?gene=MYC&EGFR`` parses as ``gene=MYC`` plus a valueless parameter, and
    would silently return MYC-only results), ``+`` decodes to a space, and ``;``
    is split as a query separator by some servers.  Comma needs no encoding,
    which matters because agents write these URLs by hand.
    """
    if not value:
        return []
    return [part.strip() for part in str(value).split(',') if part.strip()]


def parse_limit(value, name='limit'):
    if value is None or str(value).strip() == '':
        return DEFAULT_LIMIT
    try:
        limit = int(value)
    except (TypeError, ValueError):
        raise FeatureQueryError(
            f"'{name}' must be a whole number, not {value!r}.", 'invalid_parameter')
    if limit < 1:
        raise FeatureQueryError(f"'{name}' must be at least 1.", 'invalid_parameter')
    if limit > MAX_LIMIT:
        raise FeatureQueryError(
            f"'{name}' may not exceed {MAX_LIMIT}; use 'cursor' to page.",
            'invalid_parameter')
    return limit


def limit_from_params(params):
    """The page length, from ``limit`` or its alias ``page_size``.

    Both at once with different values is a 400: either reading of it would be
    a guess about which one the caller meant.
    """
    given = {name: params.get(name) for name in ('limit', 'page_size')
             if params.get(name) is not None}
    if len(set(given.values())) > 1:
        raise FeatureQueryError(
            "'limit' and 'page_size' are the same parameter and disagree "
            f"({given['limit']!r} against {given['page_size']!r}); send one.",
            'invalid_parameter')
    if not given:
        return parse_limit(None)
    name = 'limit' if 'limit' in given else 'page_size'
    return parse_limit(given[name], name)


def encode_cursor(object_id):
    """An opaque cursor.

    It is the id of the last row of the page, base64'd so that it reads as
    opaque and a client is not tempted to compute one.  Deliberately not an
    offset: ``skip`` degrades linearly with depth and invites a client to walk
    the whole corpus a page at a time.
    """
    return base64.urlsafe_b64encode(str(object_id).encode()).decode()


def decode_cursor(value):
    if not value:
        return None
    try:
        raw = base64.urlsafe_b64decode(str(value).encode()).decode()
        return ObjectId(raw)
    except (binascii.Error, InvalidId, UnicodeDecodeError, ValueError):
        raise FeatureQueryError(
            "'cursor' is not a cursor this endpoint issued.", 'invalid_cursor')


def parse_fields(value):
    if not value:
        return list(DEFAULT_FIELDS)
    requested = parse_csv(value)
    unknown = [name for name in requested if name not in ROW_FIELDS]
    if unknown:
        raise FeatureQueryError(
            f"Unknown field(s): {', '.join(sorted(unknown))}. "
            f"Valid fields are: {', '.join(ROW_FIELDS)}.", 'invalid_parameter')
    return requested


def parse_classifications(values):
    """Validate against the vocabulary, and fold aliases onto one spelling.

    An unknown classification is a 400 and not an empty result, because an empty
    result is indistinguishable from a real answer and a typo would read as
    'this repository holds no ecDNA'.
    """
    wanted = []
    for raw in values:
        for value in parse_csv(raw):
            if value.upper() not in ACCEPTED_CLASSIFICATION_INPUTS:
                raise FeatureQueryError(
                    f"Unknown classification {value!r}. Valid values are: "
                    f"{', '.join(CANONICAL_CLASSIFICATIONS)}.",
                    'invalid_classification')
            canonical = canonical_classification(value)
            if canonical not in wanted:
                wanted.append(canonical)
    return wanted


def parse_reference_build(value):
    """Fold an equivalent build name, but never reject one the corpus contains.

    REFERENCE_EQUIVALENCE folds the names that mean the same assembly (GRCh38 ->
    hg38). It is not the list of builds that exist. Prod carries **mm10**, which
    neither the local corpus nor dev had, so a static allowlist advertised mm10
    through /facets/ and then answered ?reference_build=mm10 with a 400 -- the
    same facets-versus-filter break this endpoint had for classification, found
    the same way, on the first real query after it shipped.

    So an unrecognised name is checked against the index before it is called a
    typo. The distinct() runs only for a name outside the fold map, so the
    common builds cost nothing.
    """
    if not value:
        return None
    build = str(value).strip()
    normalized = REFERENCE_EQUIVALENCE.get(build, REFERENCE_EQUIVALENCE.get(build.lower()))
    if normalized:
        return normalized

    present = set(feature_index_handle.distinct('reference_build'))
    for candidate in (build, build.lower()):
        if candidate in present:
            return candidate
    known = sorted(set(REFERENCE_EQUIVALENCE.values()) | {p for p in present if p})
    raise FeatureQueryError(
        f"Unknown reference build {build!r}. Valid values are: "
        f"{', '.join(known)}.", 'invalid_parameter')


def parse_reference_builds(values):
    """Each of *values* through ``parse_reference_build``, folded and de-duplicated, in order.

    The parameter repeats, or joins with commas, as the harmonized filters do:
    ?reference_build=hg19&reference_build=hg38 is hg19 OR hg38, so a search can
    leave mm10 out without naming only one human build. None when nothing was
    asked for.
    """
    builds = []
    for value in (part for v in values or () for part in str(v).split(',')):
        build = parse_reference_build(value)
        if build and build not in builds:
            builds.append(build)
    return builds or None


# ---------------------------------------------------------------------------
# The query
# ---------------------------------------------------------------------------

def _and(clauses):
    if not clauses:
        return {}
    if len(clauses) == 1:
        return clauses[0]
    return {'$and': clauses}


def _classification_clause(classifications):
    """Match the canonical spellings *and* the aliases that fold onto them.

    The rows carry whatever spelling the classifier wrote, so filtering on the
    canonical value alone would miss ``LINEAR AMPLIFICATION`` when the caller
    asked for ``Linear``.  Matching is case-insensitive on an exact value rather
    than by regex so the classification index is still usable.
    """
    if not classifications:
        return None

    branches = []
    wanted = set()
    for canonical in classifications:
        if canonical == NO_AMPLICON_CANONICAL:
            # 'None' is not a spelling in the rows -- it is the absence of an
            # amplicon, which the index already carries as a flag.  Matching the
            # flag rather than the sentinel strings means a project written by a
            # classifier version that spells it differently is still found.
            #
            # The blank is matched as well, because rows indexed before
            # is_no_amplicon() learned about a null Classification carry
            # has_amplicon: True with an empty classification -- 1,002 rows on
            # prod and 4,117 on dev when this was measured, 2026-09-08.  A
            # reindex rewrites them to 'NA' and the flag becomes sufficient; the
            # clause stays correct either way, and costs one extra branch.
            branches.append({'$or': [{'has_amplicon': False},
                                     {'classification': ''}]})
            continue
        wanted.add(canonical)
        for alias, _folds_to in _ALIAS_BY_CANONICAL.get(canonical, ()):
            wanted.add(alias)

    if wanted:
        # Take the spellings from the rows themselves and fold each through the
        # same function /facets/ uses, so the two cannot disagree.  Enumerating
        # case variants of the alias table instead -- which is what this did --
        # left any spelling the table did not anticipate reachable through
        # /facets/ and unreachable through the filter: 'Linear' was advertised
        # with 1,420 rows locally and returned 1,417.  Deriving both sides from
        # one source is the only version of this that stays true as the
        # classifier's spellings change.
        spellings = sorted(
            raw for raw in feature_index_handle.distinct('classification')
            if isinstance(raw, str)
            and canonical_classification(raw) in wanted)
        if spellings:
            branches.append({'classification': {'$in': spellings}})

    if len(branches) == 1:
        return branches[0]
    return {'$or': branches}


def _build_alias_index():
    from .classifications import _CANONICAL_CLASSIFICATION
    out = {}
    for alias, canonical in _CANONICAL_CLASSIFICATION.items():
        out.setdefault(canonical, []).append((alias, canonical))
    return out


_ALIAS_BY_CANONICAL = _build_alias_index()


def _gene_term(term, where=FEATURE_ONLY):
    """The row clause for one gene term, or a 400 when it names no single gene.

    *where*: ``FEATURE_ONLY`` or ``WITH_UNKNOWN_FEATURES`` (``gene_term_clause``).

    A term is resolved to an NCBI Gene ID (``feature_index.gene_term_clause``),
    so MIEN1 also finds the hg19 rows that call it C17orf37.  The preferred
    meaning of a name is the gene it is the current NCBI symbol of (PDK1 is
    PDK1, not the PDPK1 it is also an alias of); every result carries
    ``gene_ids`` so a caller can see what was matched.  A name with no single
    preferred meaning (NEU) is a 400 naming the candidates, and a name
    AmpliconSuite does not annotate is a 400 saying so -- an unrecognised value
    is an error here, never an empty result.
    """
    clause, resolution = gene_term_clause(term, where)
    if clause is not None:
        return clause
    if resolution['outcome'] == 'ambiguous':
        raise FeatureQueryError(ambiguous_message(resolution), 'ambiguous_gene')
    if resolution['outcome'] == 'wildcard':
        raise FeatureQueryError(
            f"{resolution['term']}: gene terms are exact names; '*' is not a wildcard here.",
            'invalid_parameter')
    raise FeatureQueryError(not_tracked_message(resolution['term']) + '.', 'gene_not_tracked')


def _any(clauses):
    return clauses[0] if len(clauses) == 1 else {'$or': clauses}


def _gene_clauses(gene_any, gene_all, same_amp, where=FEATURE_ONLY):
    """The gene half of the query, as clauses on a single row.

    ``gene_any`` is one OR over the terms.  ``gene_all`` with ``same_amp`` is
    an AND on one row -- both genes on the same focal amplification.  Without
    ``same_amp`` the AND spans a whole sample and cannot be answered by a
    single-row clause at all; ``sample_keys_for_and`` does that pass and this
    returns only the cheap prefilter for it.
    """
    clauses = []
    if gene_any:
        clauses.append(_any([_gene_term(g, where) for g in gene_any]))
    if gene_all:
        terms = [_gene_term(g, where) for g in gene_all]
        if same_amp:
            clauses.append(_and(terms))
        else:
            # Not the answer -- just the rows the sample-level pass has to look
            # at.  Narrowing here keeps that pass off the whole collection.
            clauses.append(_any(terms))
    return clauses


def gene_terms_report(params):
    """What each gene term in a request was taken to mean, for the response."""
    report = []
    for term in parse_csv(params.get('gene_any')) + parse_csv(params.get('gene_all')):
        _clause, resolution = gene_term_clause(term)
        entry = {'term': term, 'outcome': resolution['outcome']}
        if resolution['outcome'] == 'gene':
            gene = resolution['gene']
            entry.update(gene_id=gene['gene_id'], symbol=gene['symbol'], status=gene['status'],
                         annotated_in=gene['annotated_in'])
            if gene.get('matched_as'):
                entry['matched_as'] = gene['matched_as']
            if resolution.get('also_alias_of'):
                entry['also_alias_of'] = [{'gene_id': c['gene_id'], 'symbol': c['symbol']}
                                          for c in resolution['also_alias_of']]
        report.append(entry)
    return report


def sample_keys_for_and(genes, base_clauses, where=FEATURE_ONLY):
    """Samples carrying every one of ``genes`` across any of their features.

    A sample's genes are spread over its amplicons, so "MYC and CDK4 in the same
    sample" is not a predicate on any single row.  This asks the indexed
    collection once per gene for the sample keys carrying it and intersects the
    sets, which is why ``sample_key`` is stored on the row: intersecting keys is
    cheap, and the result feeds back as one indexed ``$in`` rather than a large
    ``$or`` over (project, sample) pairs.

    Returns None when there is nothing to do, or a set -- possibly empty, which
    means the query is answerable and the answer is no rows.
    """
    if not genes:
        return None

    keys = None
    for gene in genes:
        clause = _and(list(base_clauses) + [_gene_term(gene, where)])
        found = set()
        cursor = feature_index_handle.find(clause, {'sample_key': 1, '_id': 0})
        for row in cursor:
            found.add(row.get('sample_key'))
            if len(found) > MAX_AND_SAMPLE_KEYS:
                raise FeatureQueryError(
                    'That gene combination matches too many samples to '
                    'intersect. Add a project_id, classification or metadata '
                    'filter to narrow it.', 'query_too_broad')
        keys = found if keys is None else (keys & found)
        # Nothing survives; no later gene can add anything back.
        if not keys:
            return set()
    return keys


def sample_names_containing(text, access):
    """The exact sample names that contain ``text``, case-insensitively.

    Substring name search cannot be served from an index on DocumentDB -- an
    anchored prefix regex was measured as a COLLSCAN on dev on 2026-09-07 -- so
    the match is made over the distinct names and handed back to the index as
    an ``$in`` of exact names, which is indexed.  ``distinct('sample_name')``
    over the access-filtered collection returned 19,602 names in 0.10 s on prod
    on 2026-09-12.

    Deliberately not read from the ``search_names`` collection, which exists for
    exactly this shape and is a second copy: it is rebuilt only by
    ``rebuild_feature_index``, never by an incremental reindex, and on prod on
    2026-09-12 it was missing 468 of the index's names ('143B', '253J' and
    friends).  A filter that quietly cannot see a sample is the failure this
    endpoint is supposed to not have.

    Matching is plain casefolded containment, not a regex: these values reach
    the query from a URL, and the site's other query language -- where ``*``,
    ``&`` and ``|`` are operators with no way to escape them -- is not a
    contract to repeat in an API.
    """
    needle = str(text).strip().lower()
    if not needle:
        return None

    matches = sorted(
        name for name in feature_index_handle.distinct('sample_name', access)
        if isinstance(name, str) and needle in name.lower())
    if len(matches) > MAX_SAMPLE_NAME_MATCHES:
        raise FeatureQueryError(
            f'{len(matches)} sample names contain {text!r}, more than the '
            f'{MAX_SAMPLE_NAME_MATCHES} this endpoint will expand. Use a '
            'longer fragment, or add a project_id.', 'query_too_broad')
    return matches


def parse_project_ids(value):
    """``project_id`` as ObjectIds: one id, several (repeated or comma-joined), or none."""
    values = value if isinstance(value, (list, tuple)) else [value]
    values = [v for raw in values for v in (raw if isinstance(raw, (list, tuple)) else [raw])]
    ids = []
    for raw in values:
        for part in str(raw or '').split(','):
            part = part.strip()
            if not part:
                continue
            try:
                oid = ObjectId(part)
            except (InvalidId, TypeError):
                raise FeatureQueryError(
                    f"'project_id' is not a valid project id: {part!r}.",
                    'invalid_parameter')
            if oid not in ids:
                ids.append(oid)
    return ids


def non_gene_clauses(*, user, classifications=(), project_id=None,
                     sample_name=None, sample_name_contains=None,
                     project_name=None, sample_type=None,
                     cancer_type=None, tissue_of_origin=None,
                     reference_build=None,
                     oncogenes_only=False, harmonized=None):
    """Every filter except the gene ones, as a list of clauses.

    Kept separate because the sample-level gene AND needs exactly these and must
    not see the row-level gene clauses.  Deciding whether a sample carries MYC
    *and* EGFR means looking at its rows one gene at a time; carrying a
    ``gene_any`` clause into that pass would require both genes on the same row,
    which is ``same_amp`` -- a different question, and the one the caller did not
    ask.  That is not hypothetical: ``gene_all=MYC,EGFR&gene_any=EGFR`` returned
    0 instead of 1 until these were split.
    """
    clauses = [index_access_filter(user)]

    classification_clause = _classification_clause(classifications)
    if classification_clause:
        clauses.append(classification_clause)

    project_ids = parse_project_ids(project_id)
    if project_ids:
        clauses.append({'project_id': project_ids[0]} if len(project_ids) == 1
                       else {'project_id': {'$in': project_ids}})

    if sample_name:
        clauses.append({'sample_name_lower': str(sample_name).strip().lower()})
    if sample_name_contains:
        # An empty match list is a clause that matches nothing, never a clause
        # left off: dropping it would answer a narrowed question with the
        # unfiltered corpus, which is the failure mode ACCEPTED_PARAMS exists
        # to prevent one parameter earlier.
        matches = sample_names_containing(sample_name_contains,
                                          index_access_filter(user))
        if matches is not None:
            clauses.append({'sample_name': {'$in': matches}})
    if project_name:
        clauses.append({'project_name_lower': str(project_name).strip().lower()})
    if reference_build:
        builds = [reference_build] if isinstance(reference_build, str) else list(reference_build)
        clauses.append({'reference_build': builds[0]} if len(builds) == 1
                       else {'reference_build': {'$in': builds}})
    if oncogenes_only:
        clauses.append({'oncogenes.0': {'$exists': True}})

    for field, value in (('Sample_type', sample_type),
                         ('Cancer_type', cancer_type),
                         ('Tissue_of_origin', tissue_of_origin)):
        # Deliberately NOT comma-split.  These values are free text written by
        # whoever submitted the project, and real ones contain commas: the index
        # carries 'BRAIN, & CRANIAL NERVES, & SPINAL CORD, (EXCL. VENTRICLE,
        # CEREBELLUM)' and 'UTERUS, NOS'.  Splitting on commas turned each of
        # those into fragments that match nothing -- /facets/ advertised the
        # first with 316 rows and filtering on it returned 1.  Repeat the
        # parameter to pass several values; that is unambiguous whatever the
        # value contains.
        values = [str(v).strip() for v in (value or []) if str(v).strip()]
        if values:
            # Take the spellings from the rows themselves and fold each the same
            # way /facets/ groups them, so the two cannot disagree.  Enumerating
            # case variants of what the caller typed -- (v, v.upper(), v.lower(),
            # v.title()), which is what this did -- matched 'Lung' and 'lung'
            # while /facets/ counted them separately, so the endpoint advertised
            # 'Lung' at 88 and returned 467 for it.  Measured on prod 2026-09-08:
            # 16 such collision groups across the three metadata fields, and
            # every one of the 27 facets-versus-filter disagreements was one.
            # It also missed spellings the four variants do not generate, which
            # is the same reason this pattern was already removed from the
            # classification clause.
            wanted = {v.strip().lower() for v in values}
            spellings = sorted(
                raw for raw in feature_index_handle.distinct(f'metadata.{field}')
                if isinstance(raw, str) and raw.strip().lower() in wanted)
            if not spellings:
                # No row carries the value.  Match nothing rather than dropping
                # the clause, which would return the unfiltered corpus.
                spellings = list(values)
            clauses.append({f'metadata.{field}': {'$in': spellings}})

    # Harmonized filters, already parsed: harmonize/query.py owns their
    # meaning, so the search page reads the same clauses.
    clauses.extend(harmonized_query.clauses(harmonized or {}))
    return clauses


def build_query(*, gene_any=(), gene_all=(), same_amp=False, **filters):
    """The whole request as one Mongo query over single rows."""
    return _and(non_gene_clauses(**filters)
                + _gene_clauses(gene_any, gene_all, same_amp))


# ---------------------------------------------------------------------------
# Rows out
# ---------------------------------------------------------------------------

def row_to_dict(row, fields, request=None):
    """One index row as the API reports it.

    Gene lists come from the ``*_display`` arrays, not the matched ones: the
    matched arrays are upper-cased so that an equality match is indexable, and
    1,083 of the corpus's symbols are not upper-case.  Reporting ``C17ORF37``
    for ``C17orf37`` would be reporting a name that does not exist.
    """
    project_id = row.get('project_id')
    linkid = str(project_id) if project_id is not None else None
    sample_name = row.get('sample_name')

    metadata = row.get('metadata') or {}
    available = {
        'project_id': linkid,
        'project_name': row.get('project_name'),
        'sample_name': sample_name,
        'feature_id': row.get('feature_id'),
        'classification': canonical_classification(row.get('classification'))
                          if row.get('classification') else row.get('classification'),
        'genes': row.get('genes_display') or [],
        # NCBI Gene IDs of 'genes', so a caller can see which gene a name was
        # taken to mean (C17orf37 and MIEN1 are both 84299).  Empty on rows
        # with no human gene map (mm10).
        'gene_ids': row.get('gene_ids') or [],
        'oncogenes': row.get('oncogenes_display') or [],
        'locations': row.get('locations') or [],
        'reference_build': row.get('reference_build'),
        # The feature's numbers, as the index stored them: a float, or None
        # where the aggregator wrote 'NA'.  They describe the amplification,
        # not any one gene on it -- see FeatureRowSerializer for what that
        # distinction costs a caller who ignores it.
        'feature_max_copy_number': row.get('feature_max_copy_number'),
        'feature_median_copy_number': row.get('feature_median_copy_number'),
        'complexity_score': row.get('complexity_score'),
        'captured_interval_length': row.get('captured_interval_length'),
        'sample_type': metadata.get('Sample_type'),
        'cancer_type': metadata.get('Cancer_type'),
        'tissue_of_origin': metadata.get('Tissue_of_origin'),
        # The same sample in the controlled vocabularies: what the harmonized
        # filters match and the search page shows. The three above are the
        # submitter's text, kept as written for callers that filter on it.
        'harmonized_values': harmonized_query.row_values(row.get('harmonized')),
        # Every row carries the URLs to fetch its data, so a search result is
        # directly actionable: find the samples, then pull exactly those.  The
        # search itself never returns payload -- a result set has no natural
        # size bound and download authorisation is per project, not per row.
        'project_url': _absolute(request, f'/api/v1/projects/{linkid}/') if linkid else None,
        'sample_url': _sample_url(request, linkid, sample_name),
        'sample_page_url': _sample_page_url(request, linkid, sample_name),
        # The genes of this feature's neighboring unknown amplification mode
        # unknown feature (#805), in their source spelling; a gene search matches them
        # only with include_unknown_amp_mode.  Empty when the feature is no
        # unknown feature's parent, or when the version's unknown features are not known --
        # which unknown_amp_mode_known says.
        'unknown_amp_mode_genes': row.get(UNKNOWN_FEATURE_GENES_DISPLAY) or [],
        'unknown_amp_mode_known': bool(row.get(UNKNOWN_FEATURES_KNOWN)),
        # 'feature' when the row is returned without include_unknown_amp_mode.
        'matched_in': row.get('matched_in', 'feature'),
    }
    return {field: available[field] for field in fields}


def _absolute(request, path):
    """Absolute URL for a row's links.

    Via request_url, not build_absolute_uri: behind the TLS-terminating ELB the
    container's own scheme is http, and prod handed out
    http://ampliconrepository.org/... on the first request after this shipped.
    """
    return absolute_url(request, path)


def _sample_url(request, linkid, sample_name):
    """The API resource for this row's sample.

    Until 2026-09-12 this was the project's whole sample list, which is the
    granularity that existed rather than the one the field promises: an agent
    following it for one HMF row was handed 9,090 rows.  The per-sample
    endpoint is what a row can honestly point at.
    """
    if not linkid or not sample_name:
        return None
    return _absolute(request, '/api/v1/projects/%s/samples/%s/'
                     % (linkid, quote(str(sample_name), safe='')))


def _sample_page_url(request, linkid, sample_name):
    """The human-readable page for the same sample.

    Reported because a row is evidence somebody will cite, and a citation is a
    page, not a JSON document.  Without it the route has to be reverse
    engineered off the HTML -- which an agent evaluating this API in September
    2026 did, and then hit the WAF fetching it.
    """
    if not linkid or not sample_name:
        return None
    return _absolute(request, '/project/%s/sample/%s'
                     % (quote(str(linkid), safe=''),
                        quote(str(sample_name), safe='')))


def distinct_sample_count(query):
    """How many distinct samples the result set covers, not how many rows.

    The load-bearing number for any "what fraction of samples" question, and
    the one a caller cannot compute from a paged response without walking every
    page.  Measured on prod 2026-09-12: 39,114 public rows over 19,897 samples,
    a mean of 1.97 rows each and a maximum of 161, so ecDNA is 11.5% of rows and
    15.7% of samples -- an answer taken from the row count is off by a third.

    The identity is ``sample_key`` (project id and sample name), never the name
    alone: 2,324 names occur in more than one project on prod -- COLO320DM is in
    four -- so counting distinct names undercounts samples by 11.7%.

    Two ``$group`` stages rather than ``distinct()``: it is not capped by the
    16 MB reply limit, and it measured faster on the whole public corpus
    (0.16 s against 0.28 s, prod, 2026-09-12).
    """
    pipeline = [{'$match': query},
                {'$group': {'_id': '$sample_key'}},
                {'$group': {'_id': None, 'n': {'$sum': 1}}}]
    for row in feature_index_handle.aggregate(pipeline):
        return row['n']
    return 0


def reference_build_facet(query):
    """How the result set splits across reference builds.

    On every result set, not only on the facets endpoint, and that is
    deliberate.  Gene symbols are build-dependent -- the corpus carries both
    vocabularies, and measured on prod on 2026-09-07 no project mixes them: 7
    projects are hg19-era, 17 hg38-era.  So ``C17ORF37`` and ``MIEN1`` are the
    same gene under two names, and no single query reaches both.  A result of
    ``{"hg38": 56, "hg19": 0}`` is the caller's only signal that the other name
    exists on the other side of the fence.  It is not a fix; it is the evidence
    that a fix is needed for that query.
    """
    pipeline = [{'$match': query},
                {'$group': {'_id': '$reference_build', 'count': {'$sum': 1}}}]
    counts = {}
    for row in feature_index_handle.aggregate(pipeline):
        counts[row['_id'] or 'unknown'] = row['count']
    return counts


# ---------------------------------------------------------------------------
# Running one search
# ---------------------------------------------------------------------------

def _values(params, name, *aliases):
    """Repeatable parameter values, read from the canonical name or an alias.

    A QueryDict repeats; a plain dict does not.  Both are passed in by tests and
    by the view, so both are handled here rather than at each call site.  Values
    sent under both spellings are all kept: ?tissue_of_origin=Lung&tissue=Breast
    is Lung OR Breast, where it used to drop Breast.
    """
    found = []
    for candidate in (name,) + aliases:
        if hasattr(params, 'getlist'):
            found.extend(params.getlist(candidate))
        else:
            value = params.get(candidate)
            if value is not None:
                found.append(value)
    return found


def filters_from_params(params, user):
    """Every non-gene filter, read off the query string once.

    Shared by ``/features/`` and ``/features/samples/``: the two endpoints
    differ in what they return, not in what they filter on, and a second copy
    of this is the shape of defect this codebase keeps producing -- the two
    would answer differently for the same query and nothing would say so.
    """
    return dict(
        user=user,
        classifications=parse_classifications(params.getlist('classification')
                                              if hasattr(params, 'getlist')
                                              else params.get('classification') or []),
        project_id=_values(params, 'project_id'),
        sample_name=params.get('sample_name'),
        sample_name_contains=params.get('sample_name_contains'),
        project_name=params.get('project_name'),
        sample_type=(params.getlist('sample_type') if hasattr(params, 'getlist')
                     else params.get('sample_type')),
        cancer_type=(params.getlist('cancer_type') if hasattr(params, 'getlist')
                     else params.get('cancer_type')),
        tissue_of_origin=_values(params, 'tissue_of_origin', 'tissue'),
        reference_build=parse_reference_builds(_values(params, 'reference_build')),
        oncogenes_only=parse_bool(params.get('oncogenes_only'), 'oncogenes_only'),
        harmonized=harmonized_filters(params),
    )


def harmonized_filters(params):
    """The request's harmonized filters, parsed; a value they cannot honour is a 400."""
    try:
        return harmonized_query.parse(lambda name: _values(params, name))
    except harmonized_query.HarmonizedFilterError as error:
        raise FeatureQueryError(error.message, error.code)


def _require_usable_index():
    """A stale index is a 503, never an empty result.

    A caller cannot tell a real zero from a broken index, and an API that
    answers "no ecDNA anywhere" when it means "ask again later" is worse than
    one that is briefly unavailable.
    """
    if not index_is_usable():
        raise FeatureQueryError(
            'The search index is rebuilding and cannot answer accurately yet. '
            'Retry shortly.', 'index_unavailable', status_code=503)


def encode_key_cursor(sample_key):
    """Cursor for a page of samples, which are ordered by ``sample_key``."""
    return base64.urlsafe_b64encode(str(sample_key).encode()).decode()


def decode_key_cursor(value):
    if not value:
        return None
    try:
        return base64.urlsafe_b64decode(str(value).encode()).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise FeatureQueryError(
            "'cursor' is not a cursor this endpoint issued.", 'invalid_cursor')


def _gene_query(base, gene_any, gene_all, same_amp, where):
    """The query for these gene parameters over *base*, or None when nothing
    can match (a same-sample AND no sample satisfies)."""
    query = _and(base + _gene_clauses(gene_any, gene_all, same_amp, where))
    # A gene AND that is not confined to one amplification is a question about a
    # sample, not about a row, so it needs a second pass.  It runs against the
    # non-gene filters only -- narrowed by project, classification and metadata,
    # but not by the row-level gene clauses, which would silently turn it into
    # same_amp.
    if gene_all and not same_amp:
        keys = sample_keys_for_and(gene_all, base, where)
        if not keys:
            return None
        query = _and(base + _gene_clauses(gene_any, gene_all, same_amp, where)
                     + [{'sample_key': {'$in': sorted(keys)}}])
    return query


class GeneQueries:
    """A request's query with and without the unknown feature genes (#805).

    ``feature`` is the query as it always was; ``with_unknown_features`` also matches
    a gene in a feature's neighboring unknown amplification mode region.  Either
    is None when nothing can match.  ``query`` is the one the request asked
    for (``include_unknown_amp_mode``).

    A row is ``matched_in: feature`` when ``feature`` returns it, so the rows
    labelled ``unknown-amp-mode`` are exactly what leaving the parameter off
    leaves out -- for a same-sample AND that includes a row matching on the
    feature whose sample has the other gene only in an unknown feature.  The unknown feature
    match only widens each term, so ``feature`` is a subset of
    ``with_unknown_features`` and what the unknown features add is a difference of two counts.
    """

    def __init__(self, params, base, gene_any, gene_all, same_amp):
        self.included = parse_bool(params.get(INCLUDE_UNKNOWN_FEATURES_PARAM), INCLUDE_UNKNOWN_FEATURES_PARAM)
        self.has_genes = bool(gene_any or gene_all)
        self.feature = _gene_query(base, gene_any, gene_all, same_amp, FEATURE_ONLY)
        self.with_unknown_features = self.feature
        self.widened = True
        if self.has_genes:
            try:
                self.with_unknown_features = _gene_query(base, gene_any, gene_all, same_amp, WITH_UNKNOWN_FEATURES)
            except FeatureQueryError:
                # A same-sample AND the unknown features widen past MAX_AND_SAMPLE_KEYS.
                # Refused when asked for; otherwise the request is answered as
                # it was before unknown features, and the report says it could not count.
                if self.included:
                    raise
                self.widened = False
        self.query = self.with_unknown_features if self.included else self.feature

    def report(self, count_of):
        """``{included, count, sample_count}``: what the unknown features add (or would)."""
        if not self.widened:
            return {'included': self.included, 'count': None, 'sample_count': None}
        if not self.has_genes or self.with_unknown_features is None:
            return {'included': self.included, 'count': 0, 'sample_count': 0}
        counted = {}

        def count(query, what):
            key = (id(query), what)
            if key not in counted:
                counted[key] = count_of(query, what) if query is not None else 0
            return counted[key]

        return {'included': self.included,
                'count': count(self.with_unknown_features, 'rows') - count(self.feature, 'rows'),
                'sample_count': (count(self.with_unknown_features, 'samples')
                                 - count(self.feature, 'samples'))}

    def on_feature(self, field, values):
        """Which of *values* of *field* (``_id`` or ``sample_key``) the
        feature-only query returns."""
        if not self.included or not values:
            return set(values)
        if self.feature is None:
            return set()
        return set(feature_index_handle.distinct(
            field, _and([self.feature, {field: {'$in': list(values)}}])))


def _matched_in(on_feature):
    return 'feature' if on_feature else IN_UNKNOWN_FEATURE


def _count_of(counts):
    """A ``count_of(query, what)`` that reuses the counts already taken."""
    def count_of(query, what):
        for known, rows, samples in counts:
            found = rows if what == 'rows' else samples
            if known is query and found is not None:
                return found
        if what == 'rows':
            return feature_index_handle.count_documents(query)
        return distinct_sample_count(query)
    return count_of


def search_feature_samples(params, user, request=None):
    """``GET /api/v1/features/samples/`` -- the same search, one row per sample.

    Why this exists rather than a note in the docs: sample identity is the
    thing the row-shaped endpoint cannot express, and every attempt to recover
    it client-side gets it wrong in a specific way.  An agent evaluating the
    API in September 2026 deduplicated on ``sample_name``, which merges the
    2,324 names that occur in more than one project; and it resolved cell lines
    by prefix, which merged HOS with a line the corpus does not even hold
    (HOS-MNNG; the name went into llms.txt as if it were data and was caught
    on prod 2026-09-16).  Prefix conflation is not a one-off: 315 of the
    corpus's normalised names are a strict prefix of another (COLO320 of five,
    BT474 of two), measured on prod 2026-09-12.

    So this endpoint answers with the samples themselves -- identified by
    project *and* name, each with its row and amplicon counts -- and a caller
    resolving a fuzzy name sees the candidates and chooses between them
    instead of summing them by accident.
    """
    _require_usable_index()
    reject_unknown_params(params, SAMPLE_ACCEPTED_PARAMS)

    gene_any = parse_csv(params.get('gene_any'))
    gene_all = parse_csv(params.get('gene_all'))
    same_amp = parse_bool(params.get('same_amp'), 'same_amp')
    if same_amp and not gene_all:
        raise FeatureQueryError(
            "'same_amp' narrows an AND gene query and only means something "
            "with 'gene_all'.", 'invalid_parameter')

    limit = limit_from_params(params)
    after = decode_key_cursor(params.get('cursor'))

    base = non_gene_clauses(**filters_from_params(params, user))
    genes = GeneQueries(params, base, gene_any, gene_all, same_amp)
    query = genes.query
    if query is None:
        return {'count': 0, 'results': [], 'next_cursor': None,
                'unknown_amp_mode': genes.report(_count_of([])),
                'vocabulary': harmonized_query.release()}

    total = distinct_sample_count(query)

    # ``sample_key`` is a stored field, so the cursor is applied before the
    # grouping rather than after it -- which keeps the page boundary an indexed
    # comparison and means a walk cannot repeat or skip a sample.
    page = _and([query, {'sample_key': {'$gt': after}}]) if after else query
    pipeline = [
        {'$match': page},
        # $max over values that are equal within the group, rather than $first,
        # which would need a $sort before the $group to be defined.
        {'$group': {'_id': '$sample_key',
                    'project_id': {'$max': '$project_id'},
                    'project_name': {'$max': '$project_name'},
                    'sample_name': {'$max': '$sample_name'},
                    'reference_build': {'$max': '$reference_build'},
                    'row_count': {'$sum': 1},
                    'amplicon_count': {'$sum': {'$cond': ['$has_amplicon', 1, 0]}},
                    'classifications': {'$addToSet': '$classification'}}},
        {'$sort': {'_id': 1}},
        {'$limit': limit + 1},
    ]
    groups = list(feature_index_handle.aggregate(pipeline))
    has_more = len(groups) > limit
    groups = groups[:limit]

    records = harmonized_records([g['_id'] for g in groups])
    on_feature = genes.on_feature('sample_key', [g['_id'] for g in groups])
    return {
        'count': total,
        'results': [dict(_sample_to_row(g, request), harmonized=records.get(g['_id']),
                         matched_in=_matched_in(g['_id'] in on_feature))
                    for g in groups],
        'unknown_amp_mode': genes.report(_count_of([(query, None, total)])),
        'next_cursor': (encode_key_cursor(groups[-1]['_id'])
                        if (has_more and groups) else None),
        'vocabulary': harmonized_query.release(),
    }


def harmonized_records(sample_keys):
    """``{sample_key: records}`` for a page of samples, from the sample index.

    The records are the provenance of each harmonized value (source,
    confidence, the evidence it was read from), which feature rows do not
    carry. A sample whose project's harmonization failed has none, and is
    absent from the result.
    """
    if not sample_keys:
        return {}
    found = {}
    for doc in sample_index_handle.find({'sample_key': {'$in': list(sample_keys)},
                                         'harmonized.records': {'$exists': True}},
                                        {'sample_key': 1, 'harmonized.records': 1}):
        if doc['sample_key'] not in found:
            found[doc['sample_key']] = harmonized_query.public_records(
                (doc.get('harmonized') or {}).get('records'))
    return found


def _sample_to_row(group, request):
    """One grouped sample as the API reports it."""
    linkid = (str(group['project_id'])
              if group.get('project_id') is not None else None)
    sample_name = group.get('sample_name')
    classifications = sorted(
        {canonical_classification(value)
         for value in (group.get('classifications') or [])})
    return {
        'project_id': linkid,
        'project_name': group.get('project_name'),
        'sample_name': sample_name,
        'reference_build': group.get('reference_build'),
        'row_count': group.get('row_count', 0),
        'amplicon_count': group.get('amplicon_count', 0),
        'classifications': classifications,
        'project_url': (_absolute(request, f'/api/v1/projects/{linkid}/')
                        if linkid else None),
        'sample_url': _sample_url(request, linkid, sample_name),
        'sample_page_url': _sample_page_url(request, linkid, sample_name),
    }


def search_features(params, user, request=None):
    """Answer one ``/api/v1/features/`` request.

    Raises FeatureQueryError for anything the caller can fix; the view turns
    that into the v1 error body.
    """
    # Deliberately not a fallback to the slow path and deliberately not an
    # empty result -- see _require_usable_index().
    _require_usable_index()
    reject_unknown_params(params)

    gene_any = parse_csv(params.get('gene_any'))
    gene_all = parse_csv(params.get('gene_all'))
    same_amp = parse_bool(params.get('same_amp'), 'same_amp')
    if same_amp and not gene_all:
        raise FeatureQueryError(
            "'same_amp' narrows an AND gene query and only means something "
            "with 'gene_all'.", 'invalid_parameter')

    limit = limit_from_params(params)
    fields = parse_fields(params.get('fields'))
    count_only = parse_bool(params.get('count_only'), 'count_only')
    after = decode_cursor(params.get('cursor'))

    base = non_gene_clauses(**filters_from_params(params, user))
    genes = GeneQueries(params, base, gene_any, gene_all, same_amp)
    query = genes.query
    if query is None:
        return dict(_empty_response(fields, count_only),
                    unknown_amp_mode=genes.report(_count_of([])))

    total = feature_index_handle.count_documents(query)
    samples = distinct_sample_count(query)
    unknown_features = genes.report(_count_of([(query, total, samples)]))
    if count_only:
        return {
            'count': total,
            'sample_count': samples,
            'reference_builds': reference_build_facet(query),
            'unknown_amp_mode': unknown_features,
            'vocabulary': harmonized_query.release(),
        }

    # Sort by _id so the cursor is a position in a stable order.  Any sort the
    # caller could choose would need its own index and would make the cursor
    # ambiguous across ties; _id is unique, so a page boundary can never repeat
    # or skip a row.
    page_query = {'$and': [query, {'_id': {'$gt': after}}]} if after else query
    rows = list(feature_index_handle.find(page_query).sort('_id', 1).limit(limit + 1))

    has_more = len(rows) > limit
    rows = rows[:limit]
    on_feature = genes.on_feature('_id', [row['_id'] for row in rows])
    for row in rows:
        row['matched_in'] = _matched_in(row['_id'] in on_feature)

    return {
        'count': total,
        'sample_count': samples,
        'results': [row_to_dict(row, fields, request) for row in rows],
        'next_cursor': encode_cursor(rows[-1]['_id']) if (has_more and rows) else None,
        'reference_builds': reference_build_facet(query),
        'unknown_amp_mode': unknown_features,
        'vocabulary': harmonized_query.release(),
    }


def _empty_response(fields, count_only):
    if count_only:
        return {'count': 0, 'sample_count': 0, 'reference_builds': {},
                'vocabulary': harmonized_query.release()}
    return {'count': 0, 'sample_count': 0, 'results': [], 'next_cursor': None,
            'reference_builds': {}, 'vocabulary': harmonized_query.release()}


# ---------------------------------------------------------------------------
# The vocabulary a caller can filter on
# ---------------------------------------------------------------------------

FACET_FIELDS = {
    'classification': 'classification',
    'sample_type': 'metadata.Sample_type',
    'cancer_type': 'metadata.Cancer_type',
    'tissue_of_origin': 'metadata.Tissue_of_origin',
    'reference_build': 'reference_build',
}


def feature_facets(user):
    """The values that actually appear, with counts, for the rows a user may see.

    So a client discovers the vocabulary instead of guessing at it and getting a
    silent empty result -- which, for metadata that is not unified across
    projects, is otherwise the normal outcome of a reasonable guess.

    ``total_rows`` is reported alongside because the facet counts alone cannot
    show what is *missing*.  A row whose project never recorded a cancer type
    carries no value to group on, so it appears in no facet entry; measured on
    prod 2026-09-08, the cancer_type entries summed to 17,122 against 37,795
    rows visible anonymously.  A client comparing those two numbers can tell
    that filtering on cancer type reaches at most 45% of the corpus.  Without
    the total there is nothing to compare against, and a filtered count reads
    as complete when it is a floor.

    Reporting the total rather than a coverage percentage is deliberate: the
    percentage moves whenever metadata is backfilled, and anything that quotes
    a percentage goes stale silently.  Two counts computed per request cannot.
    """
    _require_usable_index()

    access = index_access_filter(user)
    facets = {}
    for name, path in FACET_FIELDS.items():
        pipeline = [{'$match': access},
                    {'$group': {'_id': f'${path}', 'count': {'$sum': 1}}},
                    {'$sort': {'count': -1}}]
        values = []
        for row in feature_index_handle.aggregate(pipeline):
            value = row['_id']
            if name == 'classification':
                # A blank is not an absence here, it is a classification: rows
                # indexed before is_no_amplicon() learned about a null
                # Classification carry '' and mean "no amplicon found".  Folding
                # before the skip puts them in the 'None' entry, which is where
                # ?classification=None now finds them.  Skipping first dropped
                # them from the facet while the filter still returned them --
                # the same facets-versus-filter break in the other direction.
                value = canonical_classification(value)
            if value in (None, '', 'Not Provided'):
                continue
            values.append({'value': value, 'count': row['count']})
        # Every value advertised here must be one the filter accepts, and must
        # return the count advertised -- see test_facet_values_are_all_filterable.
        # A facet a client cannot then use is worse than no facet: it reads as a
        # supported query.
        #
        # Grouping is case-insensitive because the filter is.  Grouping on the
        # exact stored value while the filter folded case is what made /facets/
        # advertise 'Lung' at 88 and 'lung' at 379 when filtering on either
        # returned 467 -- prod, 2026-09-08, 16 collision groups and 27
        # disagreements, none of them visible on dev, whose tissue values are
        # all one case.  The entry is shown under the commonest spelling, which
        # is also the one most likely to be what a client already has.
        # The aggregate is sorted by count descending, so the first spelling
        # seen for a group is its commonest and is the one shown.
        merged = {}
        for entry in values:
            value = entry['value']
            key = value.strip().lower() if isinstance(value, str) else value
            spelling, total = merged.get(key, (value, 0))
            merged[key] = (spelling, total + entry['count'])
        facets[name] = [{'value': v, 'count': c} for v, c in
                        sorted(merged.values(), key=lambda vc: -vc[1])]
    # Harmonized values, under the names their filters take. Values here are
    # resolved, not free text, so there is no spelling to fold.
    facets.update(harmonized_query.facets(feature_index_handle, access))
    return {'total_rows': feature_index_handle.count_documents(access),
            'facets': facets,
            'vocabulary': harmonized_query.release()}
