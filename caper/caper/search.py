import math
import re

from pymongo import MongoClient
from .utils import *
from . import project_samples
from .project_status import LIVE, status_query
from .sample_suggestions import MIN_QUERY, MAX_QUERY, match_rank, normalize_name
from .sample_metadata_rows import with_metadata_on_every_row


# ---------------------------------------------------------------------------
# The query language
# ---------------------------------------------------------------------------
#
# A query is one or more terms joined by '&' (AND) or '|' (OR).  Mixing the two
# is not supported: if any unquoted '&' is present it is the operator and '|'
# stays literal text inside a term.  That has always been the behaviour here.
#
# Wrapping a term in double quotes makes it EXACT and LITERAL: the whole field
# must equal the text, and '&', '|' and '*' inside the quotes are just
# characters.  Quoting is the only way to search for a value that contains an
# operator, so it is what generated links use -- see quote_search_term.
#
# Unquoted, '*' is an anchor rather than a wildcard-for-everything: 'FLO*' is
# starts-with, '*FLO' is ends-with, '*FLO*' is contains.  With no '*' the term
# is a plain substring match, which is what people expect when they type half a
# sample name.  Every text field works this way; only quoting narrows it.

# The result fields the page renders as text. Anything missing from a row has
# to reach the template as an empty string rather than as NaN or None, both of
# which Django renders as their repr.
_TEXT_RESULT_FIELDS = (
    'Sample_name', 'Feature_ID', 'Classification',
    'Sample_type', 'Cancer_type', 'Tissue_of_origin',
)

QUOTE_CHAR = '"'
OPERATOR_CHARS = '&|'

# How an unquoted, wildcard-free term is matched.  Every field uses SUBSTRING
# today; EXACT exists because quoted terms need it and because the MongoDB
# project-name path builds anchored regexes from the same tokens.
SUBSTRING = 'substring'
EXACT = 'exact'


def is_literal_search_term(value):
    """
    True when ``value`` can be carried through a generated query intact.

    Quoting neutralises every operator, so the only character that cannot
    survive is the quote itself -- there is no escape for it.  Callers building
    a query on the user's behalf should skip values that fail this rather than
    emit a query that quietly means something else.
    """
    return bool(value) and QUOTE_CHAR not in value


def quote_search_term(value):
    """Wrap ``value`` so perform_search reads it as one exact, literal term."""
    return '{0}{1}{0}'.format(QUOTE_CHAR, value)


def _scan(pattern):
    """
    Yield ``(char, quoted)`` for each character, dropping the quote marks.

    An unterminated quote simply runs to the end of the input, so a half-typed
    query still searches for something sensible instead of failing.
    """
    in_quote = False
    for char in pattern or '':
        if char == QUOTE_CHAR:
            in_quote = not in_quote
            continue
        yield char, in_quote


def tokenize_query(pattern):
    """
    Split a query into ``(terms, operator)``.

    Each term is a ``(text, quoted)`` pair; operator is 'and', 'or' or None.
    Splitting happens only outside quotes, so '"Head & Neck"|Lung' is two terms
    rather than three.  A term counts as quoted if any part of it was quoted.
    """
    scanned = list(_scan(pattern))

    # '&' wins over '|' regardless of position, matching the original
    # if-'&'-elif-'|' behaviour.  The loser stays literal inside its term.
    if any(char == '&' and not quoted for char, quoted in scanned):
        operator, splitter = 'and', '&'
    elif any(char == '|' and not quoted for char, quoted in scanned):
        operator, splitter = 'or', '|'
    else:
        operator, splitter = None, None

    terms = []
    chars = []
    quoted = False
    for char, char_quoted in scanned:
        if splitter and char == splitter and not char_quoted:
            terms.append((''.join(chars).strip(), quoted))
            chars, quoted = [], False
        else:
            chars.append(char)
            quoted = quoted or char_quoted
    terms.append((''.join(chars).strip(), quoted))

    return [(text, was_quoted) for text, was_quoted in terms if text], operator


def _term_mask(series, text, quoted, default_mode=SUBSTRING):
    """
    Boolean mask for a single term.

    Values are stripped before comparison because that is how they are
    displayed -- a stored 'Lung ' shows as 'Lung', and an exact search for what
    is on screen has to find the row it came from.
    """
    values = series.astype(str).str.strip()

    if quoted:
        return values.str.lower() == text.lower()

    wc_regex = wildcard_to_regex(text)
    if wc_regex:
        return values.str.contains(wc_regex, case=False, na=False, regex=True)

    if default_mode == EXACT:
        return values.str.lower() == text.lower()

    return values.str.contains(re.escape(text), case=False, na=False, regex=True)


def _field_filter(series, pattern, default_mode=SUBSTRING):
    """
    Filter a pandas Series with a full query: quotes, '&', '|' and '*'.

    A pattern that tokenizes to nothing (say a lone '&') filters nothing out,
    so a malformed query behaves like an empty one rather than hiding every row.
    """
    terms, operator = tokenize_query(pattern)
    if not terms:
        return pd.Series(True, index=series.index)

    if operator == 'and':
        mask = pd.Series(True, index=series.index)
        for text, quoted in terms:
            mask = mask & _term_mask(series, text, quoted, default_mode)
        return mask

    if operator == 'or':
        mask = pd.Series(False, index=series.index)
        for text, quoted in terms:
            mask = mask | _term_mask(series, text, quoted, default_mode)
        return mask

    text, quoted = terms[0]
    return _term_mask(series, text, quoted, default_mode)


def wildcard_to_regex(pattern):
    """
    Converts a glob-style wildcard pattern (using * as wildcard) to a regex pattern.
    If the pattern contains no *, returns None (caller should use exact matching).

    Examples:
        FLO*  ->  ^FLO.*$       (starts with FLO)
        *LO*  ->  ^.*LO.*$      (contains LO)
        F*H   ->  ^F.*H$        (starts with F, ends with H)
        EGFR  ->  None          (no wildcard, exact match)
    """
    if '*' not in pattern:
        return None
    parts = pattern.split('*')
    escaped_parts = [re.escape(p) for p in parts]
    return '^' + '.*'.join(escaped_parts) + '$'


def _text_field_filter(series, pattern):
    """Keep literal substring results and include autocomplete matches for plain sample names."""
    literal = _field_filter(series, pattern, SUBSTRING)
    if not pattern or len(pattern) > MAX_QUERY or any(ch in pattern for ch in '"*&|'):
        return literal
    query = normalize_name(pattern)
    if len(query) < MIN_QUERY:
        return literal
    matches = [name for name in series[~literal].dropna().unique()
               if isinstance(name, str) and match_rank(query, name) is not None]
    return literal | series.isin(matches)


def _substring_field_filter(series, pattern):
    """Filter a metadata field -- Sample Type, Cancer Type / Tissue of Origin."""
    return _field_filter(series, pattern, SUBSTRING)


def _term_regex(text, quoted):
    """
    Anchored-or-not regex for one term, for the MongoDB project-name query.

    Mirrors _term_mask: quoted is exact, '*' anchors, everything else is an
    unanchored substring.  The two have to agree, or a project would pass the
    name filter and then vanish when its samples were filtered.
    """
    if quoted:
        return '^' + re.escape(text) + '$'
    wc_regex = wildcard_to_regex(text)
    if wc_regex:
        return wc_regex
    return re.escape(text)


def build_project_name_query(pattern):
    """
    Translate a project-name query into MongoDB filter clauses.

    Returns a dict to merge into the query object, or None when there is nothing
    to filter on.  AND needs each term checked independently, so it comes back
    under '$and' rather than as a single 'project_name' clause.
    """
    terms, operator = tokenize_query(pattern)
    if not terms:
        return None

    regexes = [_term_regex(text, quoted) for text, quoted in terms]

    if operator == 'and' and len(regexes) > 1:
        return {'$and': [{'project_name': {'$regex': regex, '$options': 'i'}}
                         for regex in regexes]}

    combined = regexes[0] if len(regexes) == 1 else '(' + '|'.join(regexes) + ')'
    return {'project_name': {'$regex': combined, '$options': 'i'}}


def _apply_project_name_query(query_obj, name_query):
    """Merge build_project_name_query output into a query, preserving any $and."""
    if not name_query:
        return
    for key, value in name_query.items():
        if key == '$and':
            query_obj['$and'] = query_obj.get('$and', []) + value
        else:
            query_obj[key] = value


def _gene_matches(query_gene, gene_list):
    """
    Check whether query_gene (which may contain a * wildcard) matches
    any entry in gene_list (already normalised to upper-case strings).
    """
    regex_pat = wildcard_to_regex(query_gene.upper())
    if regex_pat:
        compiled = re.compile(regex_pat, re.IGNORECASE)
        return any(compiled.match(g) for g in gene_list)
    else:
        return query_gene.upper() in gene_list

def _samples_carrying_all(rows, genes):
    """The rows of samples whose features, between them, carry every one of ``genes``."""
    found = {}
    for row in rows:
        names = [g.replace("'", "").strip().upper() for g in row.get('All_genes') or []]
        carried = found.setdefault((row.get('project_linkid'), row.get('Sample_name')), set())
        carried.update(gene for gene in genes if _gene_matches(gene, names))
    return [row for row in rows
            if len(found[(row.get("project_linkid"), row.get("Sample_name"))]) == len(set(genes))]


class ProjectIdError(ValueError):
    """A search named a project id that is not one, or that no project has."""

    def __init__(self, values):
        self.values = values
        said = ', '.join(repr(v[:40]) for v in values[:3]) + (f' and {len(values) - 3} more' if len(values) > 3 else '')
        self.message = (f"No project has the id {said}. It may have been deleted, "
                        "or the link it came from is mistyped.")
        super().__init__(self.message)


def current_project_ids(values):
    """The projects a search names by id, each as its current version's id.

    A search link keeps the id it was made with, and a project updated since
    has a new current version: the link should still find the project. An id
    that is not one, or that no document has, raises ProjectIdError rather than
    search nothing and say nothing. Who may see a project is decided by the
    search, not here.
    """
    from . import lineage

    wanted = list(dict.fromkeys(str(v).strip() for v in values or () if str(v).strip()))
    ids = {value: lineage.resolve_id(value) for value in wanted}
    found = {doc['_id']: doc for doc in collection_handle.find(
        {'_id': {'$in': [i for i in ids.values() if i is not None]}}, lineage.POINTER_PROJECTION)}
    unknown = [value for value, i in ids.items() if i not in found]
    if unknown:
        raise ProjectIdError(unknown)
    chains = lineage.chains_for(collection_handle, list(found.values()), lineage.POINTER_PROJECTION)
    current = []
    for value in wanted:
        doc = found[ids[value]]
        members = chains.get(doc.get('version_chain_id'))
        head = lineage.head(members) if members else doc
        if head['_id'] not in current:
            current.append(head['_id'])
    return current


def feature_index_search_enabled():
    """Whether searches are served from the feature index on this deployment.

    Read at call time rather than captured at import, so the switch can be
    flipped by restarting a worker instead of by a release.
    """
    from django.conf import settings

    return bool(getattr(settings, 'USE_FEATURE_INDEX_SEARCH', False))


class UnknownFeatureSearchUnavailable(Exception):
    """A search asked to include neighboring unknown amplification mode regions,
    which only the feature index holds, and it cannot serve the search now."""

    message = ("Genes in neighboring unknown amplification mode regions are found through the "
               "search index, which is not available right now. Try again in a few minutes, "
               "or search without them.")


def perform_search(genequery=None,
                   project_name=None,
                   project_ids=None,
                   classquery=None,
                   metadata_sample_name=None,
                   metadata_sample_type=None,
                   metadata_cancer_type=None,
                   metadata_tissue_origin=None,
                   extra_metadata=None,
                   include_no_amp=True,
                   no_filter=False,
                   user=None,
                   gene_same_sample=False,
                   harmonized=None,
                   include_unknown_amp_mode=False):
    """*harmonized*: filters as ``harmonize.query.parse`` returns them.

    Those are answered by the feature index only: the harmonized values exist
    on its rows and nowhere a project document can be filtered on. When the
    index cannot serve the search, it raises HarmonizedSearchUnavailable rather
    than return results the filters were silently left out of.

    *include_unknown_amp_mode*: also match genes in neighboring unknown
    amplification mode regions (#805), which only the index holds; refused
    the same way, with UnknownFeatureSearchUnavailable.
    """
    if harmonized or include_unknown_amp_mode:
        from .feature_index import index_is_usable
        from .harmonize.query import HarmonizedSearchUnavailable
        from .search_index import can_serve, search_from_index

        if not (feature_index_search_enabled() and can_serve(extra_metadata=extra_metadata)
                and index_is_usable()):
            if harmonized:
                raise HarmonizedSearchUnavailable()
            raise UnknownFeatureSearchUnavailable()
        return search_from_index(
            genequery=genequery, project_name=project_name, project_ids=project_ids,
            classquery=classquery, metadata_sample_name=metadata_sample_name,
            metadata_sample_type=metadata_sample_type,
            metadata_cancer_type=metadata_cancer_type,
            metadata_tissue_origin=metadata_tissue_origin,
            extra_metadata=extra_metadata, include_no_amp=include_no_amp,
            no_filter=no_filter, user=user, gene_same_sample=gene_same_sample,
            harmonized=harmonized, include_unknown_amp_mode=include_unknown_amp_mode)

    # The indexed path answers the same question by reading rows that were
    # copied out of these documents, instead of reading the documents. It is
    # off unless a deployment turns it on, and it declines anything it cannot
    # reproduce exactly rather than approximating it -- see search_index.
    if feature_index_search_enabled():
        from .feature_index import index_is_usable
        from .search_index import can_serve, search_from_index

        # Checked per search, not once at boot: an index that falls behind
        # mid-run would otherwise keep serving short answers until a restart.
        # Two counted queries against indexed fields, and the failure it
        # prevents -- a result that is quietly incomplete -- is worse than the
        # slow path it falls back to.
        if can_serve(extra_metadata=extra_metadata) and index_is_usable():
            return search_from_index(
                genequery=genequery, project_name=project_name, project_ids=project_ids,
                classquery=classquery, metadata_sample_name=metadata_sample_name,
                metadata_sample_type=metadata_sample_type,
                metadata_cancer_type=metadata_cancer_type,
                metadata_tissue_origin=metadata_tissue_origin,
                extra_metadata=extra_metadata, include_no_amp=include_no_amp,
                no_filter=no_filter, user=user, gene_same_sample=gene_same_sample)

    # "All of these genes in one sample": search for any of them, then keep the
    # samples that carry every one (search_index does the same against the index).
    from .gene_ids import query_terms
    same_sample_terms = query_terms(genequery) if gene_same_sample and genequery else []
    if len(same_sample_terms) > 1:
        genequery = '|'.join(same_sample_terms)

    gen_query = {'$regex': genequery } if genequery else None

    # Build the project-name MongoDB filter: quotes, * anchors, | / & operators
    name_query = build_project_name_query(project_name) if project_name else None
    # Projects chosen by id, as current_project_ids gives them: ANDed with the name.
    if project_ids:
        id_query = {'_id': {'$in': list(project_ids)}}
        name_query = {'$and': [name_query, id_query]} if name_query else id_query

    # Gene Search
    # Use $in to handle both legacy boolean values (True/False) and current string values
    # ('private'/'hidden_public' for restricted, 'public' for open access)
    if user.is_authenticated:
        username = user.username
        useremail = user.email
        query_obj = status_query(
            LIVE,
            private={'$in': RESTRICTED_QUERY_VALUES},
            **{"$or": [{"project_members": username}, {"project_members": useremail}]})

        _apply_project_name_query(query_obj, name_query)

        private_projects = list(collection_handle.find(query_obj, project_samples.WHOLE_DOCUMENT))
    else:
        private_projects = []

    public_query = status_query(LIVE, private={'$in': PUBLIC_QUERY_VALUES})

    _apply_project_name_query(public_query, name_query)

    public_projects = list(collection_handle.find(public_query, project_samples.WHOLE_DOCUMENT))

    # visibility_display drives the Private/Unlisted tag on the results table.  The
    # private list holds both 'private' and 'hidden_public' projects, so the tag is
    # what tells them apart; defaults match the query each list came from.
    # sample_count_display is the sample count the results table prints. It is
    # len(runs) here and comes off the feature index on the indexed path, and it
    # is set explicitly on both rather than left to the template to derive,
    # because deriving it means the template reads 'runs' -- and 'runs' is
    # essentially all of the bytes a search transfers. The stored 'sample_count'
    # field is not a substitute: on caper-dev, measured 2026-09-07, one of 52
    # LIVE projects has none and three disagree with len(runs).
    for proj in private_projects:
        prepare_project_linkid(proj)
        proj['visibility_display'] = format_visibility_for_display(proj.get('private', True))
        proj['sample_count_display'] = project_samples.sample_count(proj)
    for proj in public_projects:
        prepare_project_linkid(proj)
        proj['visibility_display'] = format_visibility_for_display(proj.get('private', False))
        proj['sample_count_display'] = project_samples.sample_count(proj)

    # Fetch sample data based on new metadata fields
    public_sample_data = get_samples_from_features(
        public_projects, genequery=genequery, classquery=classquery,
        metadata_sample_name=metadata_sample_name, metadata_sample_type=metadata_sample_type, metadata_cancer_type=metadata_cancer_type,
        metadata_tissue_origin=metadata_tissue_origin, extra_metadata=extra_metadata,
        include_no_amp=include_no_amp, no_filter=no_filter
    )

    private_sample_data = get_samples_from_features(
        private_projects, genequery=genequery, classquery=classquery,
        metadata_sample_name=metadata_sample_name, metadata_sample_type=metadata_sample_type, metadata_cancer_type=metadata_cancer_type,
        metadata_tissue_origin=metadata_tissue_origin, extra_metadata=extra_metadata,
        include_no_amp=include_no_amp, no_filter=no_filter
    )

    # Which projects actually contributed a row, by id.
    #
    # This used to match on project_name, and a name is not an identity: two
    # LIVE projects may carry the same one. Measured on caper-dev 2026-09-07,
    # four names are held by more than one LIVE project -- two private projects
    # are both called 'test', with 118 samples and 7. A search matching a sample
    # in one of them listed *both* in the results table, with the description,
    # date and sample count of a project that contributed nothing to the search.
    if len(same_sample_terms) > 1:
        public_sample_data = _samples_carrying_all(public_sample_data, same_sample_terms)
        private_sample_data = _samples_carrying_all(private_sample_data, same_sample_terms)

    public_project_ids = {sample["project_linkid"] for sample in public_sample_data}
    private_project_ids = {sample["project_linkid"] for sample in private_sample_data}

    public_projects = [proj for proj in public_projects if proj["_id"] in public_project_ids]
    private_projects = [proj for proj in private_projects if proj["_id"] in private_project_ids]

    return {
        "public_projects": public_projects,
        "private_projects": private_projects,
        "public_sample_data": public_sample_data,
        "private_sample_data": private_sample_data
    }


# The fields a project list shows. Counting samples is done by the server off
# sample_data, which holds one entry per sample, so neither runs nor sample_data
# leaves the database: those two are nearly all of a project document's bytes.
# On caper-dev, measured 2026-10-28, len(sample_data) equals len(runs) and the
# stored sample_count on all 35 current documents, except one empty project
# that has no stored count.
PROJECT_LIST_PROJECTION = {
    'project_name': 1,
    'description': 1,
    'date': 1,
    'private': 1,
    'publication_link': 1,
    'Reconstruction_tools': 1,
    'stored_sample_count': '$sample_count',
    'listed_sample_count': {'$cond': [{'$isArray': '$sample_data'},
                                      {'$size': '$sample_data'}, None]},
}


def accessible_project_queries(user):
    """The project lists ``user`` may see: every LIVE public project, then the
    restricted ones ``user`` is a member of. Fresh dicts each call, so a caller
    may add to them."""
    queries = [status_query(LIVE, private={'$in': PUBLIC_QUERY_VALUES})]
    if user.is_authenticated:
        queries.append(status_query(
            LIVE,
            private={'$in': RESTRICTED_QUERY_VALUES},
            **{"$or": [{"project_members": user.username},
                       {"project_members": user.email or user.username}]}))
    return queries


def find_projects_by_name(project_name, user):
    """The projects a name search matches, without any of their samples.

    Same visibility as ``perform_search``: every LIVE public project, plus the
    restricted ones ``user`` is a member of. An empty name matches every one of
    them. Returns one list, sorted by name, each project carrying
    ``visibility_display`` and ``sample_count_display``.
    """
    name_query = build_project_name_query(project_name) if project_name else None

    projects = []
    for query in accessible_project_queries(user):
        _apply_project_name_query(query, name_query)
        projects.extend(collection_handle.aggregate([
            {'$match': query},
            {'$project': PROJECT_LIST_PROJECTION},
        ]))

    for proj in projects:
        prepare_project_linkid(proj)
        proj['visibility_display'] = format_visibility_for_display(proj.get('private', True))
        count = proj.pop('listed_sample_count', None)
        if count is None:
            count = proj.get('stored_sample_count') or 0
        proj.pop('stored_sample_count', None)
        proj['sample_count_display'] = count

    projects.sort(key=lambda proj: (str(proj.get('project_name') or '').lower(), str(proj['_id'])))
    return projects

    
def collect_metadata_samples(sample_data, metadata_to_find):
    """
    collects the samples with matching metadata to find
    """
    samples_to_return = []
    fields_to_search_in = ['Sample_type', 'Cancer_type', 'Tissue_of_origin']
    for sample in sample_data:
        for field in fields_to_search_in:
            if metadata_to_find.lower() == sample[field].lower():
                samples_to_return.append(sample)
        if metadata_to_find.lower() in [val.lower() for val in sample.get('extra_metadata_from_csv', {}).values()]:
            samples_to_return.append(sample)
    return samples_to_return


# Metadata keys that have a dedicated search field, and the run-row column each
# one is filtered on.  A run row normally carries these already, denormalised
# from the sample's metadata when it was uploaded -- but not always: a project
# re-uploaded without a fresh metadata sheet before mid-2026 carried
# extra_metadata_from_csv forward without rewriting them, so the row has the
# metadata and no Cancer_type at all.  Lifting the values back out at search
# time is what keeps a cancer-type search agreeing with the project page.
METADATA_COLUMN_FOR_KEY = {
    'sample_type': 'Sample_type',
    'cancer_type': 'Cancer_type',
    'tissue_of_origin': 'Tissue_of_origin',
}

# Identity, not searchable metadata.  Which name a sample carries is decided at
# upload (see extra_metadata._apply_metadata_to_runs); renaming one here would
# only make results disagree with the project page.
IDENTITY_METADATA_KEYS = frozenset(
    ('sample_name', 'original_sample_name', 'sample_name_alias'))


def _metadata_key_map(metadata_rows):
    """Map lower-cased metadata key -> the key as actually stored.

    Rows normally share one sheet's columns, but a project whose metadata was
    uploaded more than once can hold a union of them, so every row is consulted.
    First spelling seen wins.
    """
    key_map = {}
    for metadata in metadata_rows:
        for key in metadata:
            key_map.setdefault(str(key).lower(), key)
    return key_map


def _metadata_column_values(metadata_rows, key):
    """Values stored under ``key``, as stripped strings, blanks dropped.

    Blank and NaN are dropped rather than written through: a sheet that leaves
    cancer_type empty for a sample must not erase the value the run row already
    carries from the AmpliconSuite run.
    """
    def clean(metadata):
        value = metadata.get(key)
        if value is None:
            return ''
        try:
            if bool(pd.isna(value)):
                return ''
        except (TypeError, ValueError):
            pass
        return str(value).strip()

    values = metadata_rows.map(clean)
    return values[values != '']


def add_extra_metadata(df, lift_all_fields=False):
    """Lift each row's uploaded metadata into columns the filters can read.

    Returns ``(df, extra_columns)``, where extra_columns names the metadata
    fields that have no dedicated search field -- only populated, and only
    meaningful, when ``lift_all_fields`` is set.

    Every row is handled, not just the first one with metadata: the whole
    project shares one DataFrame here, so doing otherwise left every sample but
    one unsearchable by cancer type.  Only the dedicated fields are lifted by
    default, because lifting a wide clinical sheet costs a pass per column and
    nothing reads those columns unless a free-text metadata query was given.
    """
    if 'extra_metadata_from_csv' not in df.columns:
        return df, None

    metadata_rows = df['extra_metadata_from_csv']
    present = metadata_rows.map(lambda value: isinstance(value, dict) and bool(value))
    if not present.any():
        return df, None

    metadata_rows = metadata_rows[present]
    key_map = _metadata_key_map(metadata_rows)

    extra_columns = [
        key for lower, key in key_map.items()
        if lower not in METADATA_COLUMN_FOR_KEY and lower not in IDENTITY_METADATA_KEYS
    ]

    targets = [(key_map[lower], column)
               for lower, column in METADATA_COLUMN_FOR_KEY.items()
               if lower in key_map]
    if lift_all_fields:
        targets += [(key, key) for key in extra_columns]

    for key, column in targets:
        values = _metadata_column_values(metadata_rows, key)
        if values.empty:
            continue
        if column not in df.columns:
            df[column] = ''
        elif df[column].dtype != object:
            # An all-NaN column comes back as float64; assigning strings into it
            # is a dtype change pandas will not make in place.
            df[column] = df[column].astype(object)
        df.loc[values.index, column] = values

    return df, extra_columns


def _zero_feature_mask(df):
    """Return a boolean Series that is True for 'no-amp' rows.

    Four independent signals are combined with OR:
      1. The explicit is_zero_feature sentinel flag (set on zero-feature placeholder dicts).
      2. A blank Feature_ID (placeholders always have Feature_ID='').
      3. Classification == 'No FSCNA' — real database rows from AmpliconClassifier for
         samples analyzed and found to have no focal somatic copy-number amplification.
      4. Classification == 'NA' — AmpliconSuiteAggregator convention for samples where
         the classifier produced no amplification result (stored with Feature_ID ending
         in '_NA' and Classification='NA').  This is the primary real-data case.
    """
    mask = pd.Series(False, index=df.index)
    if 'is_zero_feature' in df.columns:
        mask = mask | df['is_zero_feature'].fillna(False).astype(bool)
    if 'Feature_ID' in df.columns:
        mask = mask | (df['Feature_ID'].fillna('').astype(str) == '')
    if 'Classification' in df.columns:
        upper_cls = df['Classification'].fillna('').str.upper()
        mask = mask | (upper_cls == 'NO FSCNA') | (upper_cls == 'NA')
    return mask


def get_samples_from_features(projects, genequery, classquery, metadata_sample_name, metadata_sample_type,
                              metadata_cancer_type, metadata_tissue_origin, extra_metadata,
                              include_no_amp=True, no_filter=False):
    """
    Takes in a features_list dict, and finds matches for samples for some: 

    genequery: str
    classquery: str
    metadata: str

    returns a list of samples and feature_ids
    """

    from django.urls import reverse

    sample_data = []
    for project in projects:
        project_name = project['project_name']
        project_linkid = project['_id']
        # The results table links each row back to its project, and the shared
        # template reads sample.project_url to do it. gene_search_page set it
        # and this path did not, so every project link on the search results
        # page rendered href="" -- one reverse() per project, not per row.
        project_url = reverse('project_page',
                              kwargs={'project_name': str(project_linkid)})
        features = project_samples.rows(project)
        features_list = replace_space_to_underscore(with_metadata_on_every_row(features))

        # Collect zero-feature samples from the runs dict.
        # These are samples where runs[key] is an empty list.
        # Only included when include_no_amp=True (the "No-Amp (sample)" checkbox is checked).
        zero_feature_placeholders = []
        if include_no_amp and isinstance(features, dict):
            # Build a lookup of sample-level metadata from the project's cached
            # sample_data (if available) so zero-feature samples can inherit
            # Sample_type, Cancer_type, Tissue_of_origin when present.
            cached_sample_meta = {}
            for sd in project.get('sample_data', []) or []:
                sn = sd.get('Sample_name')
                if sn:
                    cached_sample_meta[sn] = sd

            for run_key, feature_list in features.items():
                if not feature_list:  # empty list — zero features
                    # Use the run key as the sample name
                    # Try to recover metadata from cached sample_data
                    cached = cached_sample_meta.get(run_key, {})
                    placeholder = {
                        'Sample_name': run_key,
                        'Feature_ID': '',
                        'Classification': 'NA',
                        'is_zero_feature': True,
                        'All_genes': [],
                        'Oncogenes': [],
                        'Sample_type': cached.get('Sample_type', ''),
                        'Cancer_type': cached.get('Cancer_type', ''),
                        'Tissue_of_origin': cached.get('Tissue_of_origin', ''),
                    }
                    zero_feature_placeholders.append(placeholder)

        # Append placeholders to features_list so they appear in the DataFrame
        features_list = features_list + zero_feature_placeholders

        if not features_list:
            continue

        df = pd.DataFrame(features_list)
        df, extra_metadata_columns = add_extra_metadata(
            df, lift_all_fields=bool(extra_metadata))

        if genequery and 'All_genes' in df.columns:
            # Parse gene query for multi-gene search with | (OR) and & (AND) operators
            if '&' in genequery:
                # AND logic: sample must have ALL genes (each may contain a wildcard)
                genes_to_find = [g.strip().upper() for g in genequery.split('&') if g.strip()]
                df = df[df['All_genes'].apply(lambda x: bool(x) and all(
                    _gene_matches(gene, [g.replace("'", "").strip().upper() for g in x])
                    for gene in genes_to_find
                ))]
            elif '|' in genequery:
                # OR logic: sample must have ANY of the genes (each may contain a wildcard)
                genes_to_find = [g.strip().upper() for g in genequery.split('|') if g.strip()]
                df = df[df['All_genes'].apply(lambda x: bool(x) and any(
                    _gene_matches(gene, [g.replace("'", "").strip().upper() for g in x])
                    for gene in genes_to_find
                ))]
            else:
                # Single gene — support wildcard or fall back to exact match
                gq_upper = genequery.upper()
                wc_regex = wildcard_to_regex(gq_upper)
                if wc_regex:
                    compiled_gene = re.compile(wc_regex, re.IGNORECASE)
                    df = df[df['All_genes'].apply(lambda x: bool(x) and any(
                        compiled_gene.match(gene.replace("'", "").strip().upper()) for gene in x
                    ))]
                else:
                    df = df[df['All_genes'].apply(lambda x: bool(x) and gq_upper in [gene.replace("'", "").strip().upper() for gene in x])]

        if classquery:
            # Split multiple classifications (joined by |) and build OR pattern
            class_queries = [cq.strip() for cq in classquery.split('|') if cq.strip()]
            regex_patterns = []

            for cq in class_queries:
                cq_upper = cq.upper()
                # Special case: if searching for "LINEAR AMPLIFICATION", also match just "Linear"
                if cq_upper == "LINEAR AMPLIFICATION":
                    regex_patterns.append('LINEAR AMPLIFICATION|LINEAR')
                # Special case: if searching for "COMPLEX NON-CYCLIC", match with any character (or none) between words
                elif cq_upper == "COMPLEX NON-CYCLIC":
                    regex_patterns.append(r'COMPLEX.?NON.?CYCLIC')
                else:
                    # Escape special regex characters for literal matching
                    regex_patterns.append(re.escape(cq))

            # Combine all patterns with OR logic
            if regex_patterns and 'Classification' in df.columns:
                combined_pattern = '|'.join(regex_patterns)
                class_match = df['Classification'].str.contains(combined_pattern, case=False, na=False, regex=True)
                if include_no_amp:
                    # Keep zero-feature placeholder rows alongside amp-type matches.
                    no_amp_mask = _zero_feature_mask(df)
                    df = df[class_match | no_amp_mask]
                else:
                    df = df[class_match]
        elif not no_filter and include_no_amp:
            # Only the 'no-amp' checkbox was checked (no amp types selected).
            # Keep only zero-feature rows; exclude all rows that have actual features.
            df = df[_zero_feature_mask(df)]
        elif not no_filter and not include_no_amp:
            # All 4 amp-type checkboxes are checked but 'No-Amp (sample)' is NOT.
            # classquery is None (no amp filter needed), but we must still exclude
            # NA/'No FSCNA' rows — those are no-amp features and should only appear
            # when the no-amp checkbox is explicitly checked.
            df = df[~_zero_feature_mask(df)]

        if metadata_sample_name and 'Sample_name' in df.columns:
            df['Sample_name'] = df['Sample_name'].astype(str)
            df = df[_text_field_filter(df['Sample_name'], metadata_sample_name)]

        if metadata_sample_type and 'Sample_type' in df.columns:
            # Metadata fields use substring matching: 'cell line' matches 'cell line derived'
            df = df[_substring_field_filter(df['Sample_type'], metadata_sample_type)]

        # Combined search for Cancer Type or Tissue — uses substring matching
        if metadata_cancer_type:
            # Create a mask for Cancer_type matches (if column exists)
            cancer_mask = pd.Series(False, index=df.index)
            if 'Cancer_type' in df.columns:
                cancer_mask = _substring_field_filter(df['Cancer_type'], metadata_cancer_type)

            # Create a mask for Tissue_of_origin matches
            tissue_mask = pd.Series(False, index=df.index)
            if 'Tissue_of_origin' in df.columns:
                tissue_mask = _substring_field_filter(df['Tissue_of_origin'], metadata_cancer_type)

            # Combine both masks with OR logic
            combined_mask = cancer_mask | tissue_mask
            df = df[combined_mask]

        # The original tissue_origin filter is not needed since we combined it above
        # Only keep this if you need backward compatibility with existing code
        if metadata_tissue_origin and 'Tissue_of_origin' in df.columns:
            df = df[_substring_field_filter(df['Tissue_of_origin'], metadata_tissue_origin)]

        if extra_metadata and extra_metadata_columns:
            # Fields with their own search box are excluded: they are reachable
            # through it, and add_extra_metadata leaves them out of this list.
            for key in extra_metadata_columns:
                if key not in df.columns:
                    continue
                query = df[df[key].str.contains(extra_metadata, case=False, na=False)]
                if len(query) > 0:
                    df = query

        for _, row in df.iterrows():
            sample_dict = row.to_dict()
            # A DataFrame fills an absent column with NaN, and a NaN reaches the
            # template as the literal text 'nan' -- which is what the Cancer Type
            # column has been showing for every sample that has no cancer type.
            # None renders as 'None' the same way. Both become '', which is what
            # the column is meant to show when there is nothing to show.
            for field in _TEXT_RESULT_FIELDS:
                value = sample_dict.get(field)
                if value is None or (isinstance(value, float) and math.isnan(value)):
                    sample_dict[field] = ''
            sample_dict['project_name'] = project_name
            sample_dict['project_linkid'] = project_linkid
            sample_dict['project_url'] = project_url
            # Only process All_genes if it exists in the row
            # Both gene lists, not just one. All_genes was stripped here and
            # Oncogenes was not, so a project whose genes are stored as the repr
            # of a Python list returned Oncogenes as ["'ARID2'"] -- quote
            # characters and all. 51 rows of the dev corpus show it.
            for field in ('All_genes', 'Oncogenes'):
                if sample_dict.get(field) is not None:
                    sample_dict[field] = [str(i).replace("'", "").strip()
                                          for i in sample_dict[field]]

            sample_data.append(sample_dict)

    return sample_data

