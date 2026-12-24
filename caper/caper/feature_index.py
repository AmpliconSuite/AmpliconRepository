"""A queryable copy of what search reads, so a search stops reading every project.

## Why this exists

``perform_search`` issues ``list(collection_handle.find(query))`` with no
projection, pulls every LIVE project document in full, and filters the result
with pandas.  Measured on prod on 2026-09-07, over 33 public LIVE projects and
37,795 feature rows: 61.5 MiB fetched and 2.73 s in the fetch alone, and the
total is the same whatever was asked for -- MYC 3.74 s (365 rows), ecDNA 4.28 s
(4,334 rows), a gene that does not exist 4.39 s (0 rows).  A query that matches
nothing costs more than one that matches thousands, because the cost is the
scan, not the match.

No index can fix that in place.  ``runs`` is a dict keyed by an arbitrary run id
(``sample_365``), so every searchable value sits at
``runs.<arbitrary-key>[].All_genes``.  MongoDB can index
``runs.sample_365.All_genes``; it cannot index ``runs.*.All_genes``.  The shape
of the document, not the query, is what forbids the index.

So the searchable values are copied out into flat rows that *can* be indexed.
On dev on 2026-09-07 a scratch collection of 30,597 such rows from 52 projects
served a page of 50 in 3.1-6.5 ms against ~4,000 ms today.

## This is derived data, and that is the whole safety argument

Every field here is a copy of something in a project document.  Nothing is
authored into this collection and nothing reads it as the truth about a
project.  A drift bug is therefore a *rebuild*, never a loss: drop the
collection and ``rebuild_feature_index()`` reconstructs it from ``projects``.
That is why the sync design below can afford to be simple.

## Keeping it in step with ``projects``

Two prongs, because either alone has a known failure mode:

1. ``index_project`` / ``unindex_project`` run when a project is written, which
   keeps the index current without a delay a user would notice.
2. ``feature_index_drift()`` recomputes each project's digest and reports what
   disagrees.  It is the standing falsifying measurement for "the index is
   current", and it is what makes prong 1 allowed to have gaps.

Both prongs have to cover every collection derived here, not just the rows.
``search_names`` was in neither until 2026-09-14 -- no hook wrote it and the
drift check could not see it -- and prod carried 468 names the index had and a
search could not resolve for three days, answering ``143B`` with 1 row where
the index held 6.  A partial answer is quieter than an empty one, which is why
prong 2 matters more than it looks.

Prong 2 is not belt-and-braces.  A project document is written from 50 call
sites across 30 functions in this codebase (``views.py`` 40 of them, 8 inside
``_do_rollback`` alone), plus standalone scripts that connect to the database
directly and will never call a hook.  An approach that depends on every one of
those sites being found and kept correct is an approach that fails silently the
first time someone adds the 51st.  ``site_statistics`` is the local precedent
and it already carries a regenerate button for exactly this reason.

That denormalized copies drift *here specifically* is measured, not assumed:
``sample_data`` has 100% coverage on prod and 331 real content divergences from
the ``runs`` it was derived from (measured 2026-09-07).

## Reference builds

``reference_build`` is stored per row and normalised through ``ref_equivalence``
in ``coamp_graph``: GRCh37 -> hg19, GRCh38 and GRCh38_viral -> hg38.  It is
stored because gene symbols are build-dependent and the corpus contains both
vocabularies.  Measured on prod 2026-09-07, over 33 public LIVE projects: no
single project mixes spellings (7 hg19-era, 17 hg38-era, 9 with neither), but
the corpus holds both, so one gene reaches users under two names --
``C17ORF37`` on 283 feature rows and ``MIEN1``, the same gene, on 160;
``MYCL1`` on 59 and ``MYCL`` on 56.

Since schema 7 the fence has a gate: every row also carries ``gene_ids``,
NCBI Gene IDs from a committed map of AC's gene names per build
(``gene_ids.py``, built by ``scripts/maintenance/build_gene_map.py``).  The map is built from
fixed sources on a schedule rather than maintained by hand, which was the
objection to an alias map here before: C17orf37 in an hg19 row and MIEN1 in an
hg38 row are both 84299.  ``genes`` is kept as it was, so a name the map
cannot resolve is still found by its spelling.
"""

import datetime
import functools
import hashlib
import json
import logging
import time
import uuid

from django.core.cache import cache
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from . import project_samples
from .classifications import is_no_amplicon
from .harmonize import indexing as harmonize_indexing
from .harmonize import store as harmonize_store
from .gene_ids import gene_id_of, gene_ids_of, gene_map_version, resolve_gene_term, universe_of
from .project_status import LIVE, status_query
from .utils import (
    collection_handle_primary,
    db_handle_primary,
    get_collection_handle,
)
from .search import METADATA_COLUMN_FOR_KEY
from .sample_metadata_rows import with_metadata_on_every_row
from .sample_suggestions import sample_name_groups
from .visibility import (
    PUBLIC_QUERY_VALUES,
    RESTRICTED_QUERY_VALUES,
    normalize_visibility_field,
)

# Bump when feature_rows_for_project or sample_documents_for_project changes
# what it emits.  The version is folded into every digest, so a builder change
# invalidates every stored row and the drift check reports the whole corpus as
# stale -- which is correct: it is stale, against the new builder.
SCHEMA_VERSION = 11  # 7: gene_ids on every row (NCBI Gene IDs from caper/gene_map)
                     # 8: harmonized sample metadata on every row and sample document
                     # 9: specimen_site among the harmonized values filtered on
                     # 10: the glioma markers idh_status, h3_status, codel_1p19q
                     # 11: neighboring unknown amplification mode region genes on parent rows

# A feature row's neighboring unknown amplification mode regions (#805): the genes
# of the copy-number-filtered segments of its amplicon that AmpliconClassifier
# left outside the ecDNA or BFB, on each such feature of the amplicon (its
# parents).  Fields of their own, never merged into 'genes': a search matches
# them only when asked to (``gene_term_clause``'s *where*), so by default
# "CCND1 on this ecDNA" still means on it.  Same three spellings as the
# feature's genes: matched, as Gene IDs, and displayed.
UNKNOWN_FEATURE_GENES = 'unknown_amp_mode_genes'
UNKNOWN_FEATURE_GENE_IDS = 'unknown_amp_mode_gene_ids'
UNKNOWN_FEATURE_GENES_DISPLAY = 'unknown_amp_mode_genes_display'
# Whether the version's unknown features are known at all (project_samples.regions).
# False on a version built before the aggregator reported them and not
# backfilled: its rows carry no unknown feature genes because nothing is known, which
# is not the same as having none.
UNKNOWN_FEATURES_KNOWN = 'unknown_amp_mode_known'

# Where a gene term may match, for ``gene_term_clause``.
ON_FEATURE = 'feature'
IN_UNKNOWN_FEATURE = 'unknown-amp-mode'
_GENE_FIELDS = {
    ON_FEATURE: ('genes', 'gene_ids'),
    IN_UNKNOWN_FEATURE: (UNKNOWN_FEATURE_GENES, UNKNOWN_FEATURE_GENE_IDS),
}
FEATURE_ONLY = (ON_FEATURE,)
WITH_UNKNOWN_FEATURES = (ON_FEATURE, IN_UNKNOWN_FEATURE)

FEATURE_INDEX_COLLECTION = 'feature_index'
SAMPLE_INDEX_COLLECTION = 'sample_index'
GENE_CATALOG_COLLECTION = 'gene_catalog'
SEARCH_NAMES_COLLECTION = 'search_names'

feature_index_handle = get_collection_handle(db_handle_primary, FEATURE_INDEX_COLLECTION)
sample_index_handle = get_collection_handle(db_handle_primary, SAMPLE_INDEX_COLLECTION)
gene_catalog_handle = get_collection_handle(db_handle_primary, GENE_CATALOG_COLLECTION)
search_names_handle = get_collection_handle(db_handle_primary, SEARCH_NAMES_COLLECTION)

# Normalised reference builds.  Same mapping as coamp_graph.preprocess_dataset,
# which is the only other place that has to decide whether two samples are
# comparable.  Unknown values are kept verbatim rather than dropped: a build we
# have not seen is still worth being able to facet on, and silently mapping it
# to one of these two would be a claim we cannot support.
REFERENCE_EQUIVALENCE = {
    'hg19': 'hg19',
    'GRCh37': 'hg19',
    'hg38': 'hg38',
    'GRCh38': 'hg38',
    'GRCh38_viral': 'hg38',
}

# Row fields lifted straight off a feature.  Keys are read after
# replace_space_to_underscore has run, so they are the underscored spellings.
_SAMPLE_METADATA_FIELDS = ('Sample_type', 'Cancer_type', 'Tissue_of_origin')

# Which classifications mean "this sample was analysed and carries no focal
# amplification" is decided by classifications.is_no_amplicon(), imported above.
# This module used to keep its own frozenset of the spellings, and that copy is
# what drifted: it listed 'NO FSCNA' and 'NA' but not the blank a null
# Classification is read as, so 1,002 cleared samples on prod and 4,117 on dev
# were indexed as carrying an amplicon (measured 2026-09-08).  A vocabulary
# written down twice is the defect this codebase keeps producing; there is now
# one copy.


def normalize_gene(value):
    """One canonical spelling for a gene symbol.

    ``All_genes`` is stored as the repr of a Python list in some documents and
    as a real list in others, so members arrive carrying stray quote characters.
    Upper-casing is safe because refGene symbols are upper-case by convention
    and the existing search already compares upper-case.
    """
    return str(value).replace("'", '').replace('"', '').strip().upper()


def normalize_reference(value):
    """Normalise a Reference_version to hg19/hg38, or keep it as given."""
    text = str(value or '').strip()
    if not text:
        return ''
    return REFERENCE_EQUIVALENCE.get(text, text)


# The four per-feature numbers AmpliconClassifier's results table carries, in
# the order (index key, source column).  Measured on prod 2026-09-16 across
# 39,114 live public rows: every row carries all four keys, as a float on
# 27,040 of the 27,045 rows that hold a real amplicon and as the string 'NA'
# (or a null) on the rest -- the same completeness class as Classification and
# All_genes, and unlike the file-path and tool-version keys, whose coverage
# ranges from 0.2% to 87.6% depending on which aggregator wrote the project.
# That measurement is why these four are on the row and the others are not.
_FEATURE_NUMBERS = (
    ('feature_max_copy_number', 'Feature_maximum_copy_number'),
    ('feature_median_copy_number', 'Feature_median_copy_number'),
    ('complexity_score', 'Complexity_score'),
    ('captured_interval_length', 'Captured_interval_length'),
)


def _number(value):
    """A stored number as a float, or None for anything that is not one.

    The aggregator writes 'NA' where AmpliconClassifier had nothing to report,
    and older documents hold numeric strings and ints beside the floats.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _feature_numbers(feature):
    return {key: _number(feature.get(column, feature.get(column.replace('_', ' '))))
            for key, column in _FEATURE_NUMBERS}


def _gene_list(feature, key='All_genes'):
    """Genes on one feature, upper-cased, deduplicated, order preserved.

    This is the array that gets indexed and matched against. Upper-casing is
    what makes an equality match case-insensitive without a regex, and it
    agrees with the existing search, which compares ``genequery.upper()``
    against ``[g.upper() for g in All_genes]``.

    It is emphatically **not** the array to display. Measured on caper-dev
    2026-09-07 over 30,597 feature rows and 325,264 gene mentions, **11,986
    mentions across 1,083 distinct symbols are not upper-case** -- the open
    reading frame names, whose canonical refGene spelling is mixed case
    (``C17orf37``, 514 mentions; ``C19orf2``, 326). Rendering those upper-cased
    would show a symbol that is not the gene's name. See ``_gene_display_list``.
    """
    seen = {}
    for gene in feature.get(key) or []:
        symbol = normalize_gene(gene)
        if symbol:
            seen.setdefault(symbol, None)
    return list(seen)


def _gene_display_list(feature, key='All_genes'):
    """Genes on one feature exactly as a search result reports them today.

    Quote characters stripped and whitespace trimmed, case preserved, and
    **not** deduplicated -- which is precisely what
    ``get_samples_from_features`` returns:
    ``[i.replace("'", "").strip() for i in sample_dict['All_genes']]``.
    Deduplicating here would be an improvement, and an improvement is a
    difference: this array exists so that a result served from the index is
    indistinguishable from one served the old way.
    """
    return [str(gene).replace("'", '').strip()
            for gene in feature.get(key) or []]


def _oncogene_list(feature):
    """Oncogenes on one feature, upper-cased the same way as ``genes``.

    Not indexed: oncogene status is a property of the symbol, not of the row,
    so it lives in the gene catalog. Measured on prod 2026-09-07, 0 of 1,025
    distinct oncogenes appear outside that row's All_genes, which is what
    AmpliconClassifier building both columns from one sorted gene list would
    predict. Stored anyway because it is what the result rows report.
    """
    return _gene_list(feature, 'Oncogenes')


def _location_list(feature):
    """Raw Location strings, untouched.

    Not parsed here.  Region search needs an interval tree keyed by reference
    build and is a separate piece of work; storing the strings now means that
    work can be done against the index rather than against ``runs``.  Some rows
    carry a sentinel Location standing in for a missing feature BED file, so a
    parser must expect entries it cannot read.
    """
    location = feature.get('Location')
    if location is None:
        return []
    if isinstance(location, (list, tuple)):
        return [str(item) for item in location]
    return [str(location)]


def _metadata_key_map(runs):
    """Lower-cased metadata key -> the spelling actually stored, per project.

    Rows normally share one sheet's columns, but a project whose metadata was
    uploaded more than once holds the union of them, so every row is consulted
    and the first spelling seen wins. Mirrors ``search._metadata_key_map``,
    including that tie-break: picking the other spelling would lift a different
    column and the two paths would disagree about a sample's cancer type.
    """
    key_map = {}
    for features in (runs or {}).values():
        for feature in features or []:
            if not isinstance(feature, dict):
                continue
            for key in feature.get('extra_metadata_from_csv') or {}:
                key_map.setdefault(str(key).lower(), key)
    return key_map


def _clean_metadata_value(value):
    """A metadata cell as a stripped string, with blanks and NaN as ''."""
    if value is None:
        return ''
    if isinstance(value, float) and value != value:  # NaN
        return ''
    return str(value).strip()


def _lift_metadata(feature, key_map, fallback):
    """The three dedicated metadata fields, uploaded sheet taking precedence.

    A run row normally carries Sample_type, Cancer_type and Tissue_of_origin
    already, denormalised at upload. Not always: a project re-uploaded without a
    fresh metadata sheet before mid-2026 carried ``extra_metadata_from_csv``
    forward without rewriting them, so the row holds the metadata and no
    Cancer_type at all. ``add_extra_metadata`` lifts the values back out at
    search time, and the index has to do the same or a cancer-type search stops
    agreeing with the project page.

    The sheet **overwrites** the row's own value wherever the sheet has a
    non-blank one -- it is not a fallback for blanks. That is what
    ``df.loc[values.index, column] = values`` does, and it was worth reading
    twice: 3 of the dev corpus's projects differ on this, and the index
    returned '' for samples the old path reports as 'Adenocarcinoma'.
    """
    metadata = feature.get('extra_metadata_from_csv') or {}
    lifted = {}
    for lower, column in METADATA_COLUMN_FOR_KEY.items():
        value = ''
        stored_key = key_map.get(lower)
        if stored_key is not None:
            value = _clean_metadata_value(metadata.get(stored_key))
        lifted[column] = value or fallback(column)
    return lifted


def _sample_metadata_lookup(project):
    """Sample name -> that sample's cached metadata row.

    Zero-feature samples have no feature to carry Sample_type and friends, so
    they inherit them from ``sample_data`` exactly as get_samples_from_features
    does when it builds its placeholders.
    """
    lookup = {}
    for row in project.get('sample_data') or []:
        name = row.get('Sample_name')
        if name:
            lookup[name] = row
    return lookup


def _unknown_feature_genes_by_parent(unknown_features):
    """``{(run key, feature id): [gene name, ...]}`` from a version's unknown features.

    An unknown feature names its parents, the ecDNA/BFB feature rows of its amplicon, and
    every parent gets the unknown feature's genes.  A feature is in one amplicon, so it
    normally has one unknown feature; were there more, their genes are joined in order.
    """
    found = {}
    for run_key, records in (unknown_features or {}).items():
        for record in records or ():
            names = [str((gene or {}).get('gene') or '').replace("'", '').strip()
                     for gene in record.get('genes') or ()]
            for parent in record.get('parent_feature_ids') or ():
                found.setdefault((str(run_key), str(parent)), []).extend(
                    name for name in names if name)
    return found


def _unknown_feature_source(unknown_features):
    """What of *unknown_features* the rows are built from, for the digest: per sample,
    each record's parents and gene names.  A BED re-stored under another id
    changes no row, so it is not drift."""
    if unknown_features is None:
        return None
    return {str(run_key): [[list(map(str, record.get('parent_feature_ids') or ())),
                            [(gene or {}).get('gene') for gene in record.get('genes') or ()]]
                           for record in records or ()]
            for run_key, records in unknown_features.items()}


def feature_rows_for_project(project, harmonized=None, unknown_features=None):
    """Every indexable row for one project document.  Pure; no database access.

    *harmonized* is ``harmonize_for_index``'s ``samples``; a sample it does not
    name, and every sample when it is None, gets ``harmonized: None``.

    *unknown_features* is ``project_samples.regions(project)``, read by the caller so
    that this stays pure: None when the version's unknown features are not known.

    One row per feature, plus one row per zero-feature sample.  The zero-feature
    rows are not padding: a sample that was analysed and found to carry no focal
    amplification is a result, and the search page has a checkbox for it.  They
    are marked with ``has_amplicon: False`` rather than by an absent field, so a
    query can ask for them or exclude them without relying on a field's absence
    -- which this codebase has been bitten by before.
    """
    project_id = project.get('_id')
    project_name = project.get('project_name')
    # Normalised on the way in, so the derived data holds one encoding rather
    # than the two the project documents hold. 'private' is not a boolean --
    # it is a three-valued string, with a handful of pre-change documents
    # holding a boolean instead -- and every bug that field has caused came
    # from reading it raw.
    visibility = normalize_visibility_field(project.get('private'))
    members = list(project.get('project_members') or [])
    runs = project_samples.rows(project)
    if not isinstance(runs, dict):
        return []
    # One row per feature here, each carrying its sample's metadata.
    runs = with_metadata_on_every_row(runs)

    cached_metadata = _sample_metadata_lookup(project)
    # len(runs), carried on every row. The search results table reports a
    # project's sample count, and the stored 'sample_count' field cannot supply
    # it: measured on caper-dev 2026-09-07, of 52 LIVE projects one has no
    # sample_count at all and three disagree with len(runs) (9 vs 8, 1 vs 0,
    # 4 vs 2). Counting the run keys here is exact by construction, and putting
    # it on the row is what lets the results page report it without reading
    # 'runs' back out of the project document -- which is the whole cost this
    # index exists to avoid.
    project_sample_count = len(runs)
    metadata_keys = _metadata_key_map(runs)
    harmonized = harmonized or {}
    unknown_features_known = unknown_features is not None
    unknown_feature_genes_of = _unknown_feature_genes_by_parent(unknown_features)

    def flat(sample_name):
        found = harmonized.get(sample_name)
        return found['flat'] if found else None

    rows = []

    for run_key, features in runs.items():
        if not features:
            # An empty list is a sample AmpliconClassifier found nothing focal
            # in.  The run key is the sample name here; there is no feature to
            # take one from.
            cached = cached_metadata.get(run_key, {})
            rows.append(_row(
                project_id=project_id,
                project_name=project_name,
                project_sample_count=project_sample_count,
                visibility=visibility,
                members=members,
                run_key=run_key,
                sample_name=run_key,
                feature_id='',
                classification='NA',
                genes=[],
                gene_ids=[],
                genes_display=[],
                oncogenes=[],
                oncogenes_display=[],
                locations=[],
                reference_build='',
                numbers={key: None for key, _ in _FEATURE_NUMBERS},
                metadata={field: str(cached.get(field, '') or '').strip()
                          for field in _SAMPLE_METADATA_FIELDS},
                extra_metadata=cached.get('extra_metadata_from_csv') or {},
                has_amplicon=False,
                harmonized=flat(run_key),
                unknown_features_known=unknown_features_known,
            ))
            continue

        for feature in features:
            if not isinstance(feature, dict):
                continue
            # Keys are read in both spellings: the site underscores them before
            # searching, but the stored documents are not all written that way.
            get = lambda *names: next(
                (feature[name] for name in names if feature.get(name) not in (None, '')), '')
            # A cleared sample reaches here spelled two ways: 'NA' from the
            # aggregator, and a JSON null that get() has already turned into ''.
            # Storing both meant /facets/ advertised one and silently dropped the
            # other, so the blank is folded onto the spelling the rest of the
            # corpus uses rather than being written through.
            classification = str(get('Classification') or '')
            if is_no_amplicon(classification):
                classification = 'NA'
            reference_build = normalize_reference(get('Reference_version', 'Reference version'))
            genes = _gene_list(feature)
            sample_name = sample_name_of(feature, run_key)
            feature_id = str(get('Feature_ID', 'Feature ID') or '')
            unknown_feature_display = unknown_feature_genes_of.get((str(run_key), feature_id), [])
            unknown_feature_genes = _gene_list({'genes': unknown_feature_display}, 'genes')
            rows.append(_row(
                project_id=project_id,
                project_name=project_name,
                project_sample_count=project_sample_count,
                visibility=visibility,
                members=members,
                run_key=run_key,
                sample_name=sample_name,
                feature_id=feature_id,
                classification=classification,
                genes=genes,
                # The same genes as NCBI Gene IDs, through the map of AC's
                # gene names for this build (gene_ids.py). A name the map does
                # not know contributes nothing here and stays searchable by
                # name through 'genes'.
                gene_ids=gene_ids_of(reference_build, genes),
                genes_display=_gene_display_list(feature),
                oncogenes=_oncogene_list(feature),
                oncogenes_display=_gene_display_list(feature, 'Oncogenes'),
                locations=_location_list(feature),
                reference_build=reference_build,
                numbers=_feature_numbers(feature),
                # Stripped, because that is how the values are displayed and
                # how the existing filters compare them: _term_mask() calls
                # .str.strip() before matching, so a stored 'Lung ' has to be
                # findable by searching for 'Lung'.
                metadata=_lift_metadata(
                    feature, metadata_keys,
                    lambda column: str(get(column, column.replace('_', ' ')) or '').strip()),
                extra_metadata=feature.get('extra_metadata_from_csv') or {},
                has_amplicon=not is_no_amplicon(classification)
                and bool(str(get('Feature_ID', 'Feature ID') or '')),
                harmonized=flat(sample_name),
                unknown_features_known=unknown_features_known,
                unknown_feature_genes=unknown_feature_genes,
                unknown_feature_gene_ids=gene_ids_of(reference_build, unknown_feature_genes),
                unknown_feature_genes_display=unknown_feature_display,
            ))

    return rows


SAMPLE_NAME_KEYS = ('Sample_name', 'Sample name')


def sample_name_of(feature, run_key=''):
    """What this feature row's sample is called.

    Imported by ``/api/v1/projects/{id}/samples/{name}/`` rather than restated
    there: the index builds a search result's ``sample_url`` out of this value,
    so a second spelling of the rule would produce URLs that 404.  Three things
    it has to get right -- both key spellings, a blank that is not a name, and
    the run key a nameless feature falls back to.
    """
    for key in SAMPLE_NAME_KEYS:
        value = feature.get(key) if isinstance(feature, dict) else None
        if value not in (None, ''):
            return str(value)
    return str(run_key)


def sample_documents_for_project(project, harmonized=None):
    """One document per run, holding that run's feature rows verbatim.  Pure.

    ``harmonized`` on each is the sample's indexable values plus ``records``,
    the full provenance record per field, which only this copy carries: the
    feature rows hold one copy per feature, and Hartwig has 9,090 of them.

    This is the sample page's copy of the project, and it exists because the
    page's cost was the shape of the document it read.  ``get_one_sample``
    asks the server to ``$objectToArray`` the whole ``runs`` dict to return one
    sample's rows, so the work scales with the project and not with the
    request: measured on prod 2026-09-18, 1,033 ms for one 7-row sample of
    Hartwig (4,170 samples) against 1.6 ms for the same rows read from an
    indexed collection, and 75% of prod's 22,408 samples sit in the six
    projects where the scan is slowest.

    The rows are stored as they are in ``runs``, not as the search rows
    reshape them.  The page reads a feature dict -- ``AA_PNG_file``,
    ``CNV_BED_file``, ``Location`` as a string, every metadata column -- and a
    list of "which keys the page needs" kept here would be the second copy of
    something the template already says.  A verbatim copy has no such list,
    and the parity test can then compare both read paths field for field.

    Empty runs are kept, as ``features: []``, because the prev/next links are
    computed over every run key in sorted order and an empty run is a position
    in that order.  ``sample_name`` for one is the run key, which is what the
    search row for it says too.
    """
    project_id = project.get('_id')
    runs = project_samples.rows(project)
    if not isinstance(runs, dict):
        return []
    documents = []
    for run_key, features in runs.items():
        features = list(features or [])
        # The name the aggregation path matches on: ``$$r.v.Sample_name`` is
        # the array of that key over the features that carry it, so it is the
        # first feature *with* a Sample_name, not the first feature.  Same
        # rule here so the two paths find the same run.
        named = next((f for f in features
                      if isinstance(f, dict) and f.get('Sample_name') not in (None, '')),
                     {})
        sample_name = sample_name_of(named, run_key)
        found = (harmonized or {}).get(sample_name)
        documents.append({
            'project_id': project_id,
            'run_key': run_key,
            'sample_name': sample_name,
            'sample_key': f'{project_id}:{sample_name}',
            'feature_count': len(features),
            'features': features,
            'harmonized': dict(found['flat'], records=found['records']) if found else None,
            'schema_version': SCHEMA_VERSION,
        })
    return documents


def sample_slice_from_index(project_id, sample_name, neighbours=True):
    """``(rows, prev_name, next_name)`` for one sample, or ``None`` to fall back.

    This is what ``utils.get_one_sample`` asks before it runs the whole-project
    aggregation, and it answers only when it positively has the sample: a
    project that was never indexed, one indexed by an older builder, or a
    sample the index does not hold all return ``None`` and the caller runs the
    old path.  A genuine 404 therefore costs what it costs today; what it can
    never cost is a page served from a copy that is not there.

    Three indexed point reads.  Where two runs carry the same ``Sample_name``
    the lowest run key wins, and a neighbour that is an empty run is reported
    as ``None`` -- both exactly what ``_fetch_sample_slice`` does, so that the
    two paths are interchangeable and the parity test can say so.
    """
    current = {'sample_key': f'{project_id}:{sample_name}',
               'schema_version': SCHEMA_VERSION}
    doc = sample_index_handle.find_one(current, sort=[('run_key', 1)])
    if doc is None or not doc.get('features'):
        return None

    if not neighbours:
        return doc['features'], None, None

    def neighbour(direction):
        side = {'project_id': project_id, 'schema_version': SCHEMA_VERSION,
                'run_key': {'$lt' if direction < 0 else '$gt': doc['run_key']}}
        found = sample_index_handle.find_one(
            side, {'sample_name': 1, 'feature_count': 1},
            sort=[('run_key', direction)])
        if found is None or not found.get('feature_count'):
            return None
        return found['sample_name']

    return doc['features'], neighbour(-1), neighbour(1)


def sample_harmonized_records(project_id, sample_name):
    """One sample's harmonized records as stored on its sample-index document, or None.

    None for a sample the index does not hold at this schema (a superseded
    version, a project not yet reindexed) and for one whose project's
    harmonization failed; the sample page then shows the uploaded metadata
    alone. Same document ``sample_slice_from_index`` reads: lowest run key wins.
    """
    doc = sample_index_handle.find_one(
        {'sample_key': f'{project_id}:{sample_name}', 'schema_version': SCHEMA_VERSION},
        {'harmonized.records': 1}, sort=[('run_key', 1)])
    return ((doc or {}).get('harmonized') or {}).get('records')


# What the metadata TSV reads of each record: the value and its provenance
# label, not the evidence, which is most of a record's size.
_EXPORT_RECORD_KEYS = ('value', 'source', 'confidence', 'absence_reason')


def project_harmonized_records(project_id, fields):
    """``{sample name: records}`` for a project's indexed samples, each record cut to the TSV's keys.

    Empty for a project the index does not hold at this schema. Where two runs
    carry one sample name the lowest run key wins, as on the sample page.
    """
    projection = {'sample_name': 1, 'run_key': 1}
    projection.update({f'harmonized.records.{field}.{key}': 1
                       for field in fields for key in _EXPORT_RECORD_KEYS})
    found = {}
    for doc in sample_index_handle.find({'project_id': project_id, 'schema_version': SCHEMA_VERSION},
                                        projection).sort([('run_key', 1)]):
        records = (doc.get('harmonized') or {}).get('records')
        if records and doc.get('sample_name') not in found:
            found[doc['sample_name']] = records
    return found


def project_harmonized_samples(project_id, fields):
    """The flat harmonized values of each sample of an indexed project, None for one without.

    *fields* are the values read. A sample has none when its project's
    harmonization failed. One sample-index document per run, read without the
    records and features that are most of its size.
    """
    projection = {'_id': 0, **{f'harmonized.{field}': 1 for field in fields}}
    return [doc.get('harmonized') for doc in sample_index_handle.find(
        {'project_id': project_id, 'schema_version': SCHEMA_VERSION}, projection)]


def _row(*, project_id, project_name, project_sample_count, visibility, members, run_key, sample_name,
         feature_id, classification, genes, gene_ids, genes_display, oncogenes,
         oncogenes_display, locations, reference_build, numbers, metadata,
         extra_metadata, has_amplicon, harmonized=None, unknown_features_known=False,
         unknown_feature_genes=(), unknown_feature_gene_ids=(), unknown_feature_genes_display=()):
    """Assemble one index document.

    ``sample_name_lower`` and ``project_name_lower`` are stored rather than
    derived at query time because DocumentDB will not use an index for a
    case-insensitive match, and will not use one for an anchored prefix regex
    either -- ``/^MY/`` was measured as a COLLSCAN on dev on 2026-09-07, where
    MongoDB would have used the index.  Substring name search is therefore not
    served from this collection at all; it is served from ``search_names``,
    which is small enough to scan.
    """
    return {
        'project_id': project_id,
        'project_name': project_name,
        # One string identifying the sample this feature belongs to.  A gene AND
        # query means "all of these genes in the same sample", and a sample's
        # genes are spread across its feature rows, so answering it needs a
        # second pass keyed on the sample.  Project id and sample name together
        # are that key -- sample names are not unique across projects, which is
        # the same trap that made the results table list the wrong project when
        # it grouped by name.  Stored rather than composed at query time so the
        # second pass is one indexed $in instead of a large $or.
        'sample_key': f'{project_id}:{sample_name}',
        'project_name_lower': str(project_name or '').lower(),
        'project_sample_count': project_sample_count,
        'visibility': visibility,
        'project_members': members,
        'run_key': run_key,
        'sample_name': sample_name,
        'sample_name_lower': str(sample_name or '').lower(),
        'feature_id': feature_id,
        'classification': classification,
        'has_amplicon': has_amplicon,
        # Two arrays for the same genes, and the split is load-bearing: 'genes'
        # is upper-cased so an equality match is case-insensitive and indexable,
        # '*_display' is what a result reports, because 1,083 symbols are not
        # upper-case and showing C17ORF37 for C17orf37 would be showing a name
        # that does not exist.
        'genes': genes,
        # NCBI Gene IDs for 'genes', so one search reaches a gene under every
        # name AC used for it: C17orf37 in hg19 results and MIEN1 in hg38 ones
        # are both 84299. Ints, deduplicated, in the order of 'genes'.
        'gene_ids': gene_ids,
        'genes_display': genes_display,
        'oncogenes': oncogenes,
        'oncogenes_display': oncogenes_display,
        'locations': locations,
        'reference_build': reference_build,
        # The feature's numbers, flat on the row so that a projection can pick
        # them by name.  None where the source held 'NA' or nothing: a cleared
        # sample has no copy number, and storing 0 there would let a
        # "lowest copy number" query rank it first.
        **numbers,
        'metadata': metadata,
        'extra_metadata': extra_metadata,
        # The sample's harmonized values, flat enough to filter on; None when
        # the project's harmonization failed. The
        # provenance records are on the sample document only.
        'harmonized': harmonized,
        # Genes of this feature's neighboring unknown amplification mode region,
        # empty on a feature that is no unknown feature's parent (see UNKNOWN_FEATURE_GENES).
        UNKNOWN_FEATURE_GENES: list(unknown_feature_genes),
        UNKNOWN_FEATURE_GENE_IDS: list(unknown_feature_gene_ids),
        UNKNOWN_FEATURE_GENES_DISPLAY: list(unknown_feature_genes_display),
        UNKNOWN_FEATURES_KNOWN: unknown_features_known,
        'schema_version': SCHEMA_VERSION,
    }


# The reference builds the gene map covers (gene_ids.UNIVERSE_OF_BUILD, as
# normalised on the rows).  Rows on any other build -- mm10 today -- carry no
# gene_ids and are matched on spelling.
HUMAN_BUILDS = ('hg19', 'hg38')


def gene_term_clause(term, where=FEATURE_ONLY):
    """``(clause or None, resolution)`` for one searched gene term.

    One gene: its Gene ID, which reaches every name AC gave it in human
    results, plus the typed spelling on non-human rows, which have no IDs yet
    -- so a MYC search still finds the mouse MYC samples it found before.  An
    AC name with no Gene ID: its spelling.  Text that names nothing human but
    appears in non-human results (a mouse-only gene): its spelling there, and
    the resolution says so.  Otherwise None: the term is ambiguous or names
    nothing AmpliconSuite annotates, and the caller decides what to say.

    *where* is where the gene may be: on the feature (``ON_FEATURE``, the
    default and the only place a search looked before #805), in its neighboring
    unknown amplification mode region (``IN_UNKNOWN_FEATURE``), or either.
    """
    resolution = resolve_gene_term(term)
    upper = normalize_gene(term)

    def each(build):
        clauses = [build(*_GENE_FIELDS[place]) for place in where]
        return clauses[0] if len(clauses) == 1 else {'$or': clauses}

    def non_human(names, _ids):
        return {names: upper, 'reference_build': {'$nin': list(HUMAN_BUILDS)}}

    if resolution['outcome'] == 'gene':
        gene_id = resolution['gene']['gene_id']
        return each(lambda names, ids: {'$or': [{ids: gene_id}, non_human(names, ids)]}), resolution
    if resolution['outcome'] == 'name_only':
        return each(lambda names, _ids: {names: upper}), resolution
    if resolution['outcome'] == 'not_tracked':
        clause = each(non_human)
        if feature_index_handle.find_one(clause, {'_id': 1}):
            return clause, {'outcome': 'non_human_name', 'term': resolution['term'], 'name': upper}
    return None, resolution


def coamp_summary_for_project(project):
    """The three facts the co-amplification pages need per project.  Pure.

    The landing page decides whether to list a project from its reference
    genome and whether any sample carries an ecDNA; the visualizer's cache-hit
    path shows sample and ecDNA-sample counts.  Both read every project in
    full to learn this -- measured on prod 2026-09-19, the landing page pulled
    43 documents and 71 MiB, 3.4 s, for a list that needs 0.5 MiB -- so the
    facts are computed here, once, when the project is indexed.

    Semantics are those of the views this replaces, kept exactly:

    * ``reference_genome``: one value if every feature agrees, ``'Multiple'`` if
      they do not, ``'Unknown'`` for a feature without ``Reference_version`` or
      a project with no features at all.
    * ``sample_count``: run keys, empty runs included -- ``len(runs)``.
    * ``ecdna_sample_count``: runs with at least one feature classified ecDNA,
      compared case-insensitively.  The landing page compared exactly; prod
      holds the one spelling (8,204 rows, all ``ecDNA``, measured 2026-09-19),
      so the two agree on the data.
    """
    return coamp_summary_of_rows(project_samples.rows(project))


def coamp_summary_of_rows(runs):
    """``coamp_summary_for_project`` for rows already in hand; ``{}`` gives
    the summary of a project with no samples."""
    if not isinstance(runs, dict):
        runs = {}
    references = set()
    saw_feature = False
    ecdna_samples = 0
    for features in runs.values():
        has_ecdna = False
        for feature in features or []:
            if not isinstance(feature, dict):
                continue
            saw_feature = True
            references.add(feature['Reference_version'] if 'Reference_version' in feature else 'Unknown')
            if str(feature.get('Classification') or '').lower() == 'ecdna':
                has_ecdna = True
        if has_ecdna:
            ecdna_samples += 1
    if not saw_feature:
        reference = 'Unknown'
    elif len(references) > 1:
        reference = 'Multiple'
    else:
        reference = next(iter(references))
    return {
        'reference_genome': reference,
        'sample_count': len(runs),
        'ecdna_sample_count': ecdna_samples,
    }


def coamp_summaries(project_ids):
    """``{project_id: summary}`` from the manifests, for the ids that have one.

    A project indexed before the summary existed has a manifest without it and
    is simply absent from the result; the caller reads that project the old
    way.  Nothing is dropped from a page because the index is behind.
    """
    found = {}
    for manifest in manifest_handle.find(
            {'project_id': {'$in': list(project_ids)}, 'coamp': {'$exists': True}},
            {'project_id': 1, 'coamp': 1}):
        found[manifest['project_id']] = manifest['coamp']
    return found


# ── Harmonized sample metadata ─────────────────────────────────────────────
#
# Harmonized values are derived from the same project document as the rows,
# plus the pinned vocabulary and the published rule set, so they are written
# with the rows and their inputs are folded into the project's digest. Every
# indexed project is harmonized, private ones included: readers filter rows by
# access, so only members find a private project's samples by these values.
# Review groups and the seen set are written for reviewable projects only
# (public or hidden_public); a project that goes private loses its groups in
# the same reindex that moves its rows.
#
# Failure is isolated: a harmonization error leaves the rows without harmonized
# values and records ``harmonization.status: failed`` on the manifest, where the
# drift check names the project. It never takes a project out of gene search.

@functools.lru_cache(maxsize=1)
def harmonization_resolver():
    """The resolver for the pinned release and the committed rule set, built once per process."""
    from .harmonize.resolve import Resolver
    from .harmonize.rules import seed_rules
    from .harmonize.vocab import oncotree

    return Resolver(oncotree(), seed_rules())


def harmonization_inputs(project):
    """What a project's harmonized values depend on besides its rows.

    Part of the digest. A changed rule set, vocabulary or resolver makes every
    project stale, because it is. So does a new or reverted human decision in
    the project's lineage; a lineage with none adds nothing. Whether the
    project is reviewable is in the digest already, as its visibility.
    """
    from .harmonize.resolve import RESOLVER_VERSION
    from .harmonize.rules import seed_rules
    from .harmonize.vocab import RELEASE, vocab_version

    try:
        rules = seed_rules().version
    except Exception:
        # Unreadable rules make harmonization fail, which the manifest records;
        # the digest must still be computable or the drift check fails too.
        rules = 'unreadable'
    chain = harmonize_indexing.chain_of(project)
    inputs = {
        'release': RELEASE,
        'vocab': vocab_version(),
        'rules': rules,
        'resolver': RESOLVER_VERSION,
        'chain': chain,
        'build': harmonize_indexing.project_build(project),
    }
    decisions = harmonize_store.decisions_digest(harmonize_store.current_decisions(chain))
    if decisions is not None:
        inputs['decisions'] = decisions
    return inputs


def harmonize_for_index(project):
    """``(Harmonized or None, manifest record)`` for one project. Never raises.

    The record's ``reviewable`` says whether the project's groups were kept,
    and whether the corpus coverage report counts it.
    """
    reviewable = harmonize_indexing.reviewable(project)
    try:
        resolver = harmonization_resolver()
        decisions = harmonize_store.current_decisions(harmonize_indexing.chain_of(project))
        harmonized = harmonize_indexing.harmonize_project(project, resolver, decisions)
    except Exception as error:
        logging.exception('harmonization failed for %s', project.get('_id'))
        return None, {'status': 'failed', 'stage': 'resolve', 'error': repr(error)[:500],
                      'reviewable': reviewable}
    groups = harmonized.groups if reviewable else []
    return harmonized, {
        'status': 'ok',
        'reviewable': reviewable,
        'rules_version': resolver.rules.version,
        'release': resolver.tree.release,
        'samples': len(harmonized.samples),
        'groups': len(groups),
        'groups_digest': harmonize_indexing.groups_digest(groups),
        'coverage': harmonized.coverage,
        'decisions': sum(len(fields) for fields in decisions.values()),
    }


def _store_harmonization(project, harmonized, record):
    """Write the project's groups and extend its seen set. Returns the manifest record.

    The groups are replaced even when there are none, so a project that stops
    being reviewable leaves none behind. A private project's samples are not
    added to the seen set: it records what review has had in front of it.
    """
    project_id = project.get('_id')
    now = datetime.datetime.utcnow()
    reviewable = harmonize_indexing.reviewable(project)
    groups = harmonized.groups if harmonized and reviewable else []
    try:
        harmonize_store.replace_groups(project_id, groups, now)
    except Exception as error:
        logging.exception('harmonization groups not written for %s', project_id)
        return dict(record, status='failed', stage='groups', error=repr(error)[:500])
    if harmonized is None or not reviewable:
        return record
    try:
        added = harmonize_store.record_seen(
            harmonize_indexing.chain_of(project), project_id, list(harmonized.samples),
            [group['group_id'] for group in groups], now)
    except Exception as error:
        logging.exception('harmonization seen set not written for %s', project_id)
        return dict(record, status='failed', stage='seen', error=repr(error)[:500])
    return dict(record, seen_added=added)


_READ_UNKNOWN_FEATURES = object()


def project_digest(project, unknown_features=_READ_UNKNOWN_FEATURES):
    """A hash of exactly what feature_rows_for_project reads.

    *unknown_features* as passed to the builder; read from the project when not given.

    The point is that a change which would alter the rows changes this, and a
    change which would not -- a download counter ticking, a new version pointer
    -- does not.  Hashing the whole document would make every counter increment
    look like drift and the drift report would be noise within a day.

    ``SCHEMA_VERSION`` is part of the input so that changing the builder
    invalidates every digest without anyone having to remember to.
    """
    source = {
        'schema_version': SCHEMA_VERSION,
        # A rebuilt gene map can change gene_ids without the project changing,
        # so its version is an input too: after a refresh every project reads
        # as stale until reindexed, which is true.
        'gene_map': gene_map_version(),
        'project_name': project.get('project_name'),
        # The normalised value, not the raw one: a document whose 'private'
        # is rewritten from True to 'private' means the same thing and
        # produces identical rows, so it is not drift and must not be
        # reported as drift.
        'visibility': normalize_visibility_field(project.get('private')),
        'project_members': sorted(str(member) for member in (project.get('project_members') or [])),
        # Keyed 'runs' because every stored digest was taken with that key:
        # spelled any other way, every project would read as stale.
        project_samples.RUNS: project_samples.rows(project),
        'sample_data': project.get('sample_data') or [],
        'harmonization': harmonization_inputs(project),
    }
    if unknown_features is _READ_UNKNOWN_FEATURES:
        unknown_features = project_samples.regions(project)
    if unknown_features is not None:
        # Only when known, so a project without unknown features keeps the digest the
        # same builder gave it before unknown features existed.
        source[project_samples.REGION_STATUS] = _unknown_feature_source(unknown_features)
    encoded = json.dumps(source, sort_keys=True, default=str).encode('utf-8')
    return hashlib.sha1(encoded).hexdigest()


# Fields of a project document that the builder and the digest read.  Every
# read of ``projects`` in this module uses it, so a full rebuild does not pull
# the payload fields that make a project document large.
INDEX_SOURCE_PROJECTION = {
    'project_name': 1,
    'private': 1,
    'project_members': 1,
    # The rows, and the tombstone markers rows() needs to tell a tombstone
    # from a document loaded without them.
    **project_samples.WITH_ROWS,
    # Whether the version's neighboring unknown amplification mode regions are
    # known; project_samples.regions() reads them only then.
    project_samples.REGION_STATUS: 1,
    'sample_data': 1,
    # Read by harmonization only: the lineage its groups are keyed by, and the
    # project's build for a sample whose rows do not name one.
    'version_chain_id': 1,
    'Genome_build': 1,
    'reference_genome': 1,
}


# One document per indexed project, holding the digest of the source it was
# built from.  Kept beside the rows rather than on them: the drift check reads
# one small document per project, where reading a digest off the rows would
# mean touching every row to answer "is this project current".
FEATURE_INDEX_MANIFEST_COLLECTION = 'feature_index_manifest'
manifest_handle = get_collection_handle(db_handle_primary, FEATURE_INDEX_MANIFEST_COLLECTION)

# Who is writing a project's rows right now. Present only while somebody is, or
# after a writer failed; it is coordination, not derived data, so it is not in
# DERIVED_COLLECTIONS and losing it loses nothing.
writer_handle = get_collection_handle(db_handle_primary, 'feature_index_writers')

# Longer than the slowest single project takes to write. A holder that outlives
# it is taken over, and repeats its work when it notices.
WRITER_LEASE_SECONDS = 120
# How long a hook waits for another writer before leaving the change to it.
WRITER_WAIT_SECONDS = 20
WRITER_POLL_SECONDS = 0.1


# Every collection this module owns. Exported so that anything which wipes the
# project documents can wipe what was derived from them by importing this
# rather than re-typing a list -- the divergence that keeps costing this
# codebase. Dropping ``projects`` without dropping these leaves the index
# describing projects that no longer exist, which ``feature_index_drift``
# reports as orphaned and a rebuild fixes, but which a search would report as
# results in the meantime.
DERIVED_COLLECTIONS = (
    FEATURE_INDEX_COLLECTION,
    SAMPLE_INDEX_COLLECTION,
    FEATURE_INDEX_MANIFEST_COLLECTION,
    GENE_CATALOG_COLLECTION,
    SEARCH_NAMES_COLLECTION,
    harmonize_store.GROUPS_COLLECTION,
)


# Which measurement covers which derived collection.  A registry rather than a
# habit, because the habit is what failed: ``search_names`` was derived here,
# written by one command, covered by no check, and nothing in the code said so
# -- prod carried 468 unfindable names for three days and ``--check`` reported
# "index is current" throughout.  Anything in ``DERIVED_COLLECTIONS`` and not
# in here is reported by ``feature_index_drift`` as ``unchecked``, and a test
# asserts that list is empty, so the next collection added here cannot go
# unmeasured quietly.  The values are what the check calls its findings.
DERIVED_DRIFT_CHECKS = {
    FEATURE_INDEX_COLLECTION: 'missing / stale / orphaned',
    SAMPLE_INDEX_COLLECTION: 'sample_pages_changed / stray',
    FEATURE_INDEX_MANIFEST_COLLECTION: 'missing / stale / orphaned',
    GENE_CATALOG_COLLECTION: 'genes_missing / genes_extra / genes_changed',
    SEARCH_NAMES_COLLECTION: 'names_missing / names_extra',
    harmonize_store.GROUPS_COLLECTION: 'groups_changed / stray',
}


def unchecked_derived_collections():
    """Derived collections that no drift measurement covers."""
    return [name for name in DERIVED_COLLECTIONS if name not in DERIVED_DRIFT_CHECKS]


def indexable_projects_query():
    """The projects that belong in the index.

    LIVE only, which is not a narrowing: ``perform_search`` already resolves
    ``status_query(LIVE, ...)`` at the database, and a measurement on prod on
    2026-09-07 confirmed it -- 33 public LIVE projects against 51 public
    SUPERSEDED, and the search query returns exactly the 33.  Superseded
    versions are reachable by URL and are not, and have never been, search
    results.  Indexing them would grow the collection by 2.5x to serve a
    behaviour the site does not have.
    """
    return status_query(LIVE)


def ensure_feature_index_indexes():
    """Create the indexes the search paths need.  Safe to call repeatedly.

    Verified against DocumentDB on dev on 2026-09-07 with a 30,597-row scratch
    collection.  Three findings shaped what is below, and each is a real
    divergence from MongoDB rather than a preference:

    * A multikey index on ``genes`` is used (IXSCAN), and a compound index
      works with the array member in either position.
    * A compound index containing **two** array fields is rejected outright, so
      ``genes`` and ``oncogenes`` can never share one.  This is why oncogene
      status lives in the gene catalog instead of a second array here.
    * A text index on a multikey path is rejected, so there is no full-text
      path to fall back on.
    """
    feature_index_handle.create_index([('genes', 1), ('classification', 1)], name='ix_genes_class')
    feature_index_handle.create_index([('gene_ids', 1), ('classification', 1)], name='ix_gene_ids_class')
    # The unknown feature genes, for a search that includes them and for the count of
    # what one that does not would add.  One array per index, as above.
    feature_index_handle.create_index([(UNKNOWN_FEATURE_GENES, 1), ('classification', 1)],
                                      name='ix_unknown_feature_genes_class')
    feature_index_handle.create_index([(UNKNOWN_FEATURE_GENE_IDS, 1), ('classification', 1)],
                                      name='ix_unknown_feature_gene_ids_class')
    feature_index_handle.create_index([('project_id', 1)], name='ix_project')
    feature_index_handle.create_index([('sample_name', 1)], name='ix_sample_name')
    feature_index_handle.create_index([('sample_key', 1)], name='ix_sample_key')
    feature_index_handle.create_index([('project_name', 1)], name='ix_project_name')
    feature_index_handle.create_index([('classification', 1)], name='ix_class')
    feature_index_handle.create_index([('reference_build', 1)], name='ix_reference_build')
    # The sample page: one point read by sample_key, then the previous and
    # next run key within the project.  Unique on (project, run key) because
    # a run is one document, and a second one would be a builder bug.
    sample_index_handle.create_index([('sample_key', 1)], name='ix_sample_key')
    sample_index_handle.create_index([('project_id', 1), ('run_key', 1)],
                                     name='ix_project_run', unique=True)
    manifest_handle.create_index([('project_id', 1)], name='ix_manifest_project', unique=True)
    gene_catalog_handle.create_index([('symbol', 1)], name='ix_symbol', unique=True)
    search_names_handle.create_index([('kind', 1), ('lower', 1)], name='ix_kind_lower')
    harmonize_store.ensure_indexes()


def index_project(project):
    """Replace one project's rows.  Returns the number of rows written.

    Delete-then-insert rather than a per-row upsert: a re-aggregation can
    rename, merge or drop samples, so the rows that should no longer exist have
    no key to be updated by.  Deleting the project's rows first is the only
    form of this that cannot leave a stale row behind.
    """
    project_id = project.get('_id')
    harmonized, harmonization = harmonize_for_index(project)
    samples_harmonized = harmonized.samples if harmonized else None
    unknown_features = project_samples.regions(project)
    rows = feature_rows_for_project(project, samples_harmonized, unknown_features)
    samples = sample_documents_for_project(project, samples_harmonized)
    # Until the last write below, the rows are not the ones the digest describes.
    # Without this a failure part way leaves the old digest matching the
    # document, and the drift check calls the missing rows current.
    manifest_handle.update_one({'project_id': project_id}, {'$set': {'digest': None}})
    feature_index_handle.delete_many({'project_id': project_id})
    sample_index_handle.delete_many({'project_id': project_id})
    if rows:
        feature_index_handle.insert_many(rows)
        # The rows are searchable the moment they are written; the names they
        # introduce have to be too, or a substring search cannot reach them.
        add_search_names(rows)
    if samples:
        sample_index_handle.insert_many(samples)
    harmonization = _store_harmonization(project, harmonized, harmonization)
    manifest_handle.update_one(
        {'project_id': project_id},
        {'$set': {
            'project_id': project_id,
            'project_name': project.get('project_name'),
            'digest': project_digest(project, unknown_features),
            'row_count': len(rows),
            'coamp': coamp_summary_for_project(project),
            'harmonization': harmonization,
            'schema_version': SCHEMA_VERSION,
            'indexed_at': datetime.datetime.utcnow(),
        }},
        upsert=True,
    )
    _forget_picker_counts()
    return len(rows)


def _forget_picker_counts():
    """Drop the cached per-type sample counts, so the picker counts this project's change.

    The cache is file-based and shared by every process in the container, so a
    management command's reindex clears it for the site too.
    """
    from .harmonize.query import forget_picker_counts

    forget_picker_counts()


def _claim_writer(project_id, owner):
    """The writer document if ``owner`` now holds it, else None."""
    now = datetime.datetime.utcnow()
    return writer_handle.find_one_and_update(
        {'_id': project_id, '$or': [{'owner': None}, {'lease_until': {'$lt': now}}]},
        {'$set': {'owner': owner,
                  'lease_until': now + datetime.timedelta(seconds=WRITER_LEASE_SECONDS)}},
        return_document=ReturnDocument.AFTER)


def _wait_for_writer(project_id, owner):
    """Hold the project's writer document, or None if its work is already done or left to the holder."""
    deadline = time.monotonic() + WRITER_WAIT_SECONDS
    while True:
        held = _claim_writer(project_id, owner)
        if held is not None:
            return held
        if writer_handle.find_one({'_id': project_id}, {'_id': 1}) is None:
            return None      # the holder saw this request, indexed for it, and finished
        if time.monotonic() >= deadline:
            logging.warning('feature index: %s is being written; its writer will repeat', project_id)
            return None
        time.sleep(WRITER_POLL_SECONDS)


def reindex_from_source(project_id, source=None):
    """Index a project from its current document, one writer at a time.

    The source is read after the writer document is held, so a later writer
    reads a later document. Every caller first counts its request; the holder
    reruns until nothing was requested since its last read. Without that a
    slow writer that had read a project before an edit could replace the rows
    the edit's own reindex wrote (#746, reproduced locally 2026-11-24).

    Returns what index_project returned, 0 if the project was removed from the
    index, and None if the work was left to, or done by, another writer.
    """
    source = collection_handle_primary if source is None else source
    owner = uuid.uuid4().hex
    for attempt in range(2):
        try:
            writer_handle.update_one({'_id': project_id}, {'$inc': {'requested': 1}}, upsert=True)
            break
        except DuplicateKeyError:      # two upserts of the first request
            if attempt:
                raise
    written = None
    held = _wait_for_writer(project_id, owner)
    while held is not None:
        try:
            query = dict(indexable_projects_query())
            query['_id'] = project_id
            project = source.find_one(query, INDEX_SOURCE_PROJECTION)
            if project is None:
                unindex_project(project_id)
                written = 0
            else:
                written = index_project(project)
        except Exception:
            # A writer whose lease lapsed may have removed rows its successor
            # had finished writing, under a digest that calls them current.
            manifest_handle.update_one({'project_id': project_id}, {'$set': {'digest': None}})
            writer_handle.update_one({'_id': project_id, 'owner': owner}, {'$set': {'owner': None}})
            raise
        if writer_handle.delete_one({'_id': project_id, 'owner': owner,
                                     'requested': held['requested']}).deleted_count:
            return written
        # Either another request arrived, so go round again, or the lease lapsed
        # and someone took over. Their rows may then be interleaved with the
        # ones just written here, so ask for another pass and wait in line.
        held = writer_handle.find_one_and_update(
            {'_id': project_id, 'owner': owner},
            {'$set': {'lease_until': datetime.datetime.utcnow()
                      + datetime.timedelta(seconds=WRITER_LEASE_SECONDS)}},
            return_document=ReturnDocument.AFTER)
        if held is None:
            return reindex_from_source(project_id, source)
    return written


def unindex_project(project_id):
    """Drop one project's rows, its names and its manifest entry.  Returns rows removed.

    The names were left behind until 2026-10-30: prod then held 2,825
    search_names rows from 9 deleted projects (measured read-only that day),
    each one a name a search could still offer that led nowhere.
    """
    # Cleared first, as in index_project: a failure part way must not leave a
    # digest that calls the missing rows current.
    manifest_handle.update_one({'project_id': project_id}, {'$set': {'digest': None}})
    removed = feature_index_handle.delete_many({'project_id': project_id}).deleted_count
    sample_index_handle.delete_many({'project_id': project_id})
    search_names_handle.delete_many({'project_id': project_id})
    harmonize_store.remove_groups(project_id)
    manifest_handle.delete_one({'project_id': project_id})
    _forget_picker_counts()
    return removed


def _PROJECT_KEYED_COLLECTIONS():
    return (feature_index_handle, sample_index_handle, search_names_handle,
            harmonize_store.groups_handle)


def stray_rows():
    """Rows in the project-keyed derived collections whose project has no manifest entry.

    ``feature_index_drift`` compares projects with the manifest, so a row
    written around ``index_project`` -- a test fixture inserted directly, an
    interrupted run -- is invisible to it, and a search serves it.  This counts
    them; a full rebuild removes them.
    """
    indexed = [entry['project_id'] for entry in manifest_handle.find({}, {'project_id': 1})]
    return {handle.name: handle.count_documents({'project_id': {'$nin': indexed}})
            for handle in _PROJECT_KEYED_COLLECTIONS()}


def remove_stray_rows(indexed_project_ids):
    """Reindex every project with derived rows that is not in ``indexed_project_ids``.

    Asked rather than deleted: one of them may be a project being written for
    the first time right now, whose manifest entry comes last. Returns the ids.
    """
    keep = list(indexed_project_ids)
    stray = set()
    for handle in _PROJECT_KEYED_COLLECTIONS():
        stray.update(handle.distinct('project_id', {'project_id': {'$nin': keep}}))
    for project_id in stray:
        reindex_from_source(project_id)
    return stray


def rebuild_feature_index(limit=None, progress=None):
    """Rebuild every project's rows from ``projects``.

    Not a drop-and-recreate of the collection: projects are reindexed one at a
    time, so a rebuild that fails part way leaves the index serving stale rows
    for the projects it did not reach rather than serving nothing at all.  The
    drift check then names exactly those projects.

    ``limit`` exists so a rebuild can be staged on a handful of projects and
    the result diffed before the rest is run.
    """
    cursor = collection_handle_primary.find(indexable_projects_query(), {'project_name': 1})
    if limit:
        cursor = cursor.limit(limit)

    projects_seen = set()
    rows_written = 0
    for project in cursor:
        # Not the cursor's own copy: a hook may have written this project since.
        rows_written += reindex_from_source(project['_id']) or 0
        projects_seen.add(project['_id'])
        if progress:
            progress(project.get('project_name'), len(projects_seen), rows_written)

    if not limit:
        # Anything indexed that is no longer indexable -- deleted, superseded by
        # a newer version, made private-then-deleted -- goes now.  Only safe on
        # a full pass: with a limit, the projects that were not visited would
        # all look stale.
        for stale in list(manifest_handle.find({'project_id': {'$nin': list(projects_seen)}},
                                               {'project_id': 1})):
            # Asked rather than removed: a project created during this rebuild
            # is not in projects_seen either, and it is not stale.
            reindex_from_source(stale['project_id'])
        # Rows of projects with no manifest entry at all: written around
        # index_project, so nothing above can see them.  On dev 2026-10-29 that
        # was 13 feature rows, 17 sample rows and 14 names left by an
        # interrupted test run, served in dev's public search as a project
        # called 'Pub'.
        remove_stray_rows(projects_seen)

    return {'projects': len(projects_seen), 'rows': rows_written}


def feature_index_drift():
    """What disagrees between ``projects`` and the index.  Reads only.

    This is the standing falsifying measurement for "the index is current", and
    it answers the load-bearing question rather than the adjacent one: not "are
    the write hooks all in place" but "does the index say what the projects
    say".  A clean result means the hooks are working *and* nothing wrote
    around them.

    Returns three lists of project ids:

    ``missing``   indexable, with no rows                (a search under-reports)
    ``stale``     indexed, but the source has changed    (a search reports the old truth)
    ``orphaned``  indexed, but no longer indexable       (a search over-reports)

    two lists of ``(kind, name)`` from ``search_name_drift``:

    ``names_missing``  in the index, not in the name list  (a name search finds nothing)
    ``names_extra``    in the name list, not in the index  (harmless; resolves to no rows)

    four lists of gene symbols from ``gene_catalog_drift``:

    ``genes_missing``     in the index, not in the catalogue  (nothing reads it; a hazard)
    ``genes_extra``       in the catalogue, not in the index  (likewise)
    ``genes_changed``     in both, describing it differently  (likewise)
    ``genes_without_id``  human names the gene map cannot resolve  (found by name only)

    three lists of project ids from ``harmonization_drift``:
    ``harmonization_failed``, ``groups_changed`` and ``seen_missing``;

    and ``unchecked``, the derived collections no measurement above covers,
    which should always be empty.

    Every collection in ``DERIVED_COLLECTIONS`` is covered here, and that is
    the point of the function rather than a detail of it.  Leaving one out is
    what let prod carry 468 unfindable names for three days -- not because the
    hook was missing, which is an ordinary bug, but because the check that
    exists to catch missing hooks did not look at that collection, so the
    verdict read "index is current" while a search under-reported.  The gene
    catalogue has no reader and could be argued out of this list on those
    grounds; it was, once, and that argument is exactly how the names got
    left out, so it is not made again here.  The command grades the two
    differently instead.

    It costs two projected scans of the index, which is why this stays a
    command and is not called on a request path -- ``index_coverage()`` is the
    cheap per-request half and deliberately does not do this.
    """
    live_digests = {}
    expected_names = {}
    for project in collection_handle_primary.find(indexable_projects_query(), INDEX_SOURCE_PROJECTION):
        pid = project['_id']
        live_digests[pid] = project_digest(project)
        expected_names[pid] = {row['sample_name'] for row in sample_documents_for_project(project)
                               if row['feature_count']}
    stored_names = {row['_id']: set(row['names'])
                    for row in sample_name_groups(sample_index_handle, SCHEMA_VERSION, {})}
    changed_pages = sorted((pid for pid in expected_names.keys() | stored_names.keys()
                            if expected_names.get(pid, set()) != stored_names.get(pid, set())), key=str)
    manifests = list(manifest_handle.find({}, {'project_id': 1, 'digest': 1, 'harmonization': 1}))
    indexed = {entry['project_id']: entry.get('digest') for entry in manifests}

    missing = sorted((pid for pid in live_digests if pid not in indexed), key=str)
    orphaned = sorted((pid for pid in indexed if pid not in live_digests), key=str)
    stale = sorted(
        (pid for pid, digest in live_digests.items()
         if pid in indexed and indexed[pid] != digest),
        key=str,
    )
    return {
        'missing': missing,
        'stale': stale,
        'orphaned': orphaned,
        'indexable': len(live_digests),
        'sample_pages_changed': changed_pages,
        'indexed': len(indexed),
        **search_name_drift(),
        **gene_catalog_drift(),
        **harmonization_drift(manifests),
        'stray': stray_rows(),
        'unchecked': unchecked_derived_collections(),
    }


def harmonization_drift(manifests):
    """What disagrees between the manifests and the harmonization stores.  Reads only.

    The digest already says whether a project's harmonized values match its
    document, rule set and vocabulary. These say whether what indexing wrote
    beside the rows is what the manifest recorded:

    ``harmonization_failed``  projects whose harmonization raised; their rows
                              carry no harmonized values
    ``groups_changed``        projects whose stored review groups are not the
                              ones their manifest describes
    ``seen_missing``          projects with a harmonized sample or group the
                              seen set lacks; it decides what is new to an
                              owner, so a gap would announce old samples as new

    Groups of a project with no manifest entry are counted by ``stray_rows``.
    """
    stored = harmonize_store.stored_groups_by_project()
    failed, changed, harmonized = [], [], []
    for manifest in manifests:
        pid = manifest['project_id']
        record = manifest.get('harmonization') or {}
        status = record.get('status')
        if status == 'failed':
            failed.append(pid)
        expected = record.get('groups_digest') if status == 'ok' else None
        groups = stored.get(pid, [])
        if expected is None:
            if groups and status != 'failed':
                changed.append(pid)
        elif harmonize_indexing.groups_digest(groups) != expected:
            changed.append(pid)
        if status == 'ok':
            harmonized.append(pid)

    seen_missing = []
    if harmonized:
        wanted = {}
        for group in harmonize_store.groups_handle.find(
                {'project_id': {'$in': harmonized}},
                {'project_id': 1, 'version_chain_id': 1, 'group_id': 1, 'sample_names': 1}):
            keys = wanted.setdefault(group['project_id'], (group['version_chain_id'], set()))[1]
            keys.add(('group', group['group_id']))
            keys.update(('sample', name) for name in group.get('sample_names') or [])
        chains = {chain for chain, _ in wanted.values()}
        known = {}
        for doc in harmonize_store.seen_handle.find({'version_chain_id': {'$in': list(chains)}},
                                                    {'version_chain_id': 1, 'kind': 1, 'key': 1}):
            known.setdefault(doc['version_chain_id'], set()).add((doc['kind'], doc['key']))
        seen_missing = [pid for pid, (chain, keys) in wanted.items()
                        if keys - known.get(chain, set())]

    return {
        'harmonization_failed': sorted(failed, key=str),
        'groups_changed': sorted(changed, key=str),
        'seen_missing': sorted(seen_missing, key=str),
    }


def rebuild_gene_catalog():
    """One document per distinct gene symbol in the index.

    ``is_oncogene`` is taken from the corpus -- a symbol is an oncogene here
    exactly when AmpliconClassifier put it in some row's ``Oncogenes`` -- rather
    than from a copy of AC's list.  Reading it from the data means the flag
    cannot disagree with the rows it describes, and it means this site is not
    maintaining a second copy of a resource file that belongs upstream.

    ``reference_builds`` records which builds a symbol was seen under.  It is
    the evidence a caller needs to notice that a symbol they searched for is
    build-restricted, which is a real effect: measured on prod on 2026-09-07,
    ``C17ORF37`` and ``MIEN1`` are the same gene under two refGene vocabularies,
    on 283 and 160 feature rows respectively, and no single query reaches both.
    """
    # Rebuild-only, unlike ``search_names``, and that part is deliberate:
    # nothing reads this collection -- repo-wide on 2026-09-14 the only reader
    # is `manage.py compare_search_paths` -- so a stale catalogue is a hazard,
    # not a fault, and maintaining ~24,000 symbols incrementally on every
    # project write would be real cost against no reader.  What is no longer
    # deliberate is going unmeasured: ``gene_catalog_drift`` covers it since
    # 2026-09-14, so drift here is reported rather than discovered by whoever
    # reads the catalogue next.  If something does start reading it, give it
    # the same treatment ``add_search_names`` got.
    catalogue = gene_catalog_documents(
        feature_index_handle.find({}, GENE_SOURCE_PROJECTION))
    gene_catalog_handle.delete_many({})
    if catalogue:
        gene_catalog_handle.insert_many(list(catalogue.values()))
    return len(catalogue)


# The three fields the catalogue is derived from, projected for the reason
# ``NAME_SOURCE_PROJECTION`` is: the derivation runs over every row in the
# corpus and needs none of the payload.
GENE_SOURCE_PROJECTION = {'genes': 1, 'oncogenes': 1, 'reference_build': 1}


def gene_catalog_documents(rows):
    """The catalogue documents a set of index rows implies, keyed by symbol.

    One derivation, shared by the rebuild and the drift check, for the reason
    ``search_name_documents`` is shared: a check that restates the predicate in
    its own words measures its own copy, not the one the rebuild writes, and so
    agrees with the defect.  That has already happened once in this codebase --
    a test restated ``is_no_amplicon`` and could not catch the blank
    classification 1,002 prod rows carried.
    """
    catalogue = {}
    for row in rows:
        build = row.get('reference_build') or ''
        oncogenes = set(row.get('oncogenes') or [])
        for symbol in row.get('genes') or []:
            entry = catalogue.setdefault(symbol, {
                'symbol': symbol,
                'is_oncogene': False,
                'reference_builds': set(),
                # The NCBI Gene ID(s) this name means, one per build it was
                # seen under; empty when the gene map does not know the name.
                'gene_ids': set(),
                # Where the names came from, carried on every document rather
                # than written in a doc page that a caller of the API will not
                # read.
                'source': 'refGene, via AmpliconClassifier',
                'schema_version': SCHEMA_VERSION,
            })
            if symbol in oncogenes:
                entry['is_oncogene'] = True
            if build:
                entry['reference_builds'].add(build)
                gene_id = gene_id_of(build, symbol)
                if gene_id is not None:
                    entry['gene_ids'].add(gene_id)
    for entry in catalogue.values():
        entry['reference_builds'] = sorted(entry['reference_builds'])
        entry['gene_ids'] = sorted(entry['gene_ids'])
    return catalogue


def _gene_signature(document):
    """What has to match for a stored catalogue entry to be current.

    ``schema_version`` is part of it for the same reason it is folded into
    ``project_digest``: a builder change makes every stored entry stale against
    the new builder, and the check should say so rather than compare the old
    shape to the new one and call it agreement.
    """
    return (bool(document.get('is_oncogene')),
            tuple(document.get('reference_builds') or ()),
            tuple(document.get('gene_ids') or ()),
            document.get('source'),
            document.get('schema_version'))


def gene_catalog_drift():
    """What disagrees between the index and the gene catalogue.  Reads only.

    Reported as a hazard rather than a fault, and the command says so: nothing
    reads this collection today, so a stale catalogue cannot give anyone a
    wrong answer.  It is measured anyway.  The recurring defect in this module
    is not "a collection went stale", it is "a collection nothing asked about",
    and the cost of asking is one projected scan of the index.
    """
    live = gene_catalog_documents(feature_index_handle.find({}, GENE_SOURCE_PROJECTION))
    stored = {document['symbol']: document for document in gene_catalog_handle.find(
        {}, {'_id': 0, 'symbol': 1, 'is_oncogene': 1, 'reference_builds': 1,
             'gene_ids': 1, 'source': 1, 'schema_version': 1})}
    return {
        'genes_missing': sorted(set(live) - set(stored)),
        'genes_extra': sorted(set(stored) - set(live)),
        'genes_changed': sorted(
            symbol for symbol in set(live) & set(stored)
            if _gene_signature(live[symbol]) != _gene_signature(stored[symbol])),
        # Names in human results that the gene map cannot turn into a Gene ID:
        # outside AC's gene universe for their build, or one of the few that
        # resolve to no single gene. This is the measurement of "every gene is
        # searchable by ID". Mouse results are not counted: there is no mouse
        # map yet.
        'genes_without_id': sorted(
            symbol for symbol, entry in live.items()
            if not entry['gene_ids']
            and any(universe_of(build) for build in entry['reference_builds'])),
    }


def rebuild_search_names():
    """One document per distinct sample name and project name.

    This collection exists because substring name search cannot be served from
    an index on DocumentDB: an anchored prefix regex was measured as a COLLSCAN
    on dev on 2026-09-07, and an unanchored one is a scan on any engine.  The
    answer is not to make the scan indexable but to make it small.  Measured on
    prod on 2026-09-07: 17,094 distinct sample names and 33 distinct project
    names against 37,795 feature rows.

    So a name search scans names -- a fraction of the corpus, and no payload --
    collects the exact names that matched, and hands them to the feature index
    as ``{'sample_name': {'$in': [...]}}``, which is an indexed lookup.  Two
    indexed steps in place of one scan over everything.
    """
    names = search_name_documents(feature_index_handle.find({}, NAME_SOURCE_PROJECTION))
    search_names_handle.delete_many({})
    if names:
        search_names_handle.insert_many(list(names.values()))
    return len(names)


# The three fields a name document is derived from.  A projection rather than
# whole rows: the derivation runs over every row in the corpus, and the payload
# it does not need is most of the row.
NAME_SOURCE_PROJECTION = {'sample_name': 1, 'project_name': 1, 'project_id': 1}


def search_name_documents(rows):
    """The name documents a set of index rows implies, keyed ``(kind, name)``.

    One derivation, used by the full rebuild, by the per-project hook and by
    the drift check.  Three copies of this loop is how the two collections came
    to disagree in the first place, so there is one.
    """
    names = {}
    for row in rows:
        for kind, value in (('sample', row.get('sample_name')),
                            ('project', row.get('project_name'))):
            text = str(value or '').strip()
            if not text:
                continue
            names[(kind, text)] = {
                'kind': kind,
                'name': text,
                'lower': text.lower(),
                'project_id': row.get('project_id'),
            }
    return names


def add_search_names(rows):
    """Record any name these rows introduce.  Returns the number added.

    Additions only, and ``unindex_project`` deliberately removes nothing,
    because the two failure modes are not symmetric:

    * A name the list is **missing** makes a search silently under-report.
      Measured on prod 2026-09-13, before this hook existed: 468 of one
      project's 476 sample names were absent, and a search for ``143B``
      returned 1 row where the index held 6.  A partial answer, not an empty
      one, so nothing looked wrong for three days.
    * A name the list **keeps** after its rows are gone resolves to an ``$in``
      entry that matches nothing.  It cannot over-report and it cannot widen
      access, because ``index_access_filter``'s clause is ANDed beside it, not
      replaced by it.

    So the cheap, safe direction is done on every write and the expensive one
    is left to ``rebuild_search_names``.  That the expensive one is rarely
    needed is measured, not assumed: the same prod run found 468 missing names
    and **zero** extra.

    Read the stored names once and insert the difference, rather than issuing
    one upsert per name.  That is not a micro-optimisation: this runs inside
    ``reindex_project``, which an ordinary user action fires synchronously, and
    the upsert form was measured on dev on 2026-09-14 at **9.32 s** for HMF's
    4,171 names -- adding nine seconds to a project write while inserting
    nothing, because every name was already there.  Reading the whole
    collection costs one indexed scan of ~20,000 short documents.

    Two callers racing can both decide the same new name is absent and insert
    it twice.  That is tolerated: ``_resolve_names`` hands the names to an
    ``$in``, where a repeat selects the same rows, and ``rebuild_search_names``
    collapses the pair.  A unique index would be the alternative and would make
    a concurrent upload fail rather than a search return the same answer
    slightly less tidily.
    """
    documents = search_name_documents(rows)
    if not documents:
        return 0
    stored = {(row.get('kind'), str(row.get('name') or '').strip())
              for row in search_names_handle.find({}, {'kind': 1, 'name': 1, '_id': 0})}
    new = [document for key, document in documents.items() if key not in stored]
    if new:
        search_names_handle.insert_many(new, ordered=False)
    return len(new)


def search_name_drift():
    """What disagrees between the index and the name list.  Reads only.

    Returns ``(kind, name)`` pairs, not counts, because the useful next
    question is always which name a search cannot find.
    """
    live = set(search_name_documents(
        feature_index_handle.find({}, NAME_SOURCE_PROJECTION)))
    stored = {(row.get('kind'), str(row.get('name') or '').strip())
              for row in search_names_handle.find({}, {'kind': 1, 'name': 1, '_id': 0})}
    return {
        'names_missing': sorted(live - stored),
        'names_extra': sorted(stored - live),
    }


# How long a coverage map is reused.  Coverage moves only when a project is
# re-indexed, which is rare, and the aggregate behind it reads every row (1.03 s
# over 39,114 rows on prod, 2026-09-12) -- too slow to run on /api/v1/projects/,
# which is the entry point every client and crawler hits first.  Five minutes
# bounds that to one aggregate per five minutes while keeping a metadata
# backfill visible in the API almost immediately.
METADATA_COVERAGE_TTL = 300
_COVERAGE_CACHE_KEY = 'feature_index:metadata_coverage:v1'

# The values that are a gap rather than an answer.  'Not Provided' is the
# aggregator's placeholder and is skipped by /features/facets/ for the same
# reason; 'NA' is NOT in this list, because the submitter recorded "not
# applicable" and that is a real, filterable value.
#
# A missing key is folded onto '' with $ifNull rather than compared against
# null: a field path that does not exist does not compare unequal to null the
# way a written null does, so a project that never recorded a field was
# measured at 100% coverage by the first version of this.
_COVERAGE_BLANKS = ('', 'Not Provided')


def metadata_coverage_by_project():
    """What fraction of each project's rows carry each metadata field.

    Why the API reports this rather than leaving a caller to discover it: the
    three metadata fields are free text supplied per project, and a project
    that recorded none of one field is indistinguishable, through a filter,
    from a project whose samples all happen not to match.  Measured on prod on
    2026-09-12, before the backfill of the two unfiltered projects: 22 of 34
    public projects held no cancer type at all, and six held none of the three.
    An agent that queried PCAWG unfiltered by cancer type got an empty result
    that looked like an answer.

    The denominator is rows, not samples, because rows are what a filter on
    ``/features/`` returns -- the number answers "can a filter on this field
    reach this project", which is the question that was being got wrong.

    One aggregate over the whole index, cached: per-project counts cannot be
    read off the project documents, and computing them per request would put a
    second full scan on the listing endpoint.
    """
    cached = cache.get(_COVERAGE_CACHE_KEY)
    if cached is not None:
        return cached

    def counted(path):
        value = {'$ifNull': ['$' + path, '']}
        return {'$sum': {'$cond': [
            {'$and': [{'$ne': [value, blank]} for blank in _COVERAGE_BLANKS]},
            1, 0]}}

    pipeline = [{'$group': {
        '_id': '$project_id',
        'rows': {'$sum': 1},
        'cancer_type': counted('metadata.Cancer_type'),
        'sample_type': counted('metadata.Sample_type'),
        'tissue_of_origin': counted('metadata.Tissue_of_origin'),
    }}]

    coverage = {}
    for row in feature_index_handle.aggregate(pipeline):
        rows = row.get('rows') or 0
        if not rows:
            continue
        coverage[str(row['_id'])] = {
            field: round(row.get(field, 0) / float(rows), 4)
            for field in ('cancer_type', 'sample_type', 'tissue_of_origin')
        }
    cache.set(_COVERAGE_CACHE_KEY, coverage, METADATA_COVERAGE_TTL)
    return coverage


def index_access_filter(user, *, visibility_field='visibility'):
    """The rows ``user`` is allowed to see, as a query fragment.

    This is the access-control boundary of the new search path, so it is
    written once and imported, never restated at a call site. The visibility
    values come from ``visibility.py`` for the same reason: that module records
    that these lists were hand-copied into ten query sites across six modules,
    which is how one of them ended up a value behind.

    The shape mirrors ``perform_search`` exactly -- public projects for
    everyone, plus restricted projects the user is a member of, where
    membership is matched against both username and email because both
    spellings appear in ``project_members``.  ``hidden_public`` projects are
    restricted here, not public: they are unlisted, and unlisted means a
    non-member does not get them from a search.
    """
    public = {visibility_field: {'$in': PUBLIC_QUERY_VALUES}}
    if not getattr(user, 'is_authenticated', False):
        return public

    identities = [value for value in (getattr(user, 'username', None),
                                      getattr(user, 'email', None)) if value]
    if not identities:
        return public

    return {'$or': [
        public,
        {visibility_field: {'$in': RESTRICTED_QUERY_VALUES},
         'project_members': {'$in': identities}},
    ]}


def index_coverage():
    """How many projects should be indexed, and how many are. Two counted queries.

    This is the cheap half of ``feature_index_drift``. That one recomputes every
    project's digest, which means reading ``runs`` for every project -- the very
    scan the index exists to avoid, and far too expensive to do per request.
    This is two ``count_documents`` calls against indexed fields.

    What it catches: a project that was created, deleted, promoted or demoted
    by something that did not go through ``project_events`` -- a migration, a
    backfill, a script, a test fixture inserting straight into the collection.
    That is the common shape of writing around the hooks, and it is the shape
    that makes a search silently return fewer results than the site holds.

    What it does not catch: a project whose *content* changed without its
    indexability changing. Only the digest finds that, so
    ``rebuild_feature_index --check`` is still the standing measurement and
    this does not replace it.
    """
    return {
        'indexable': collection_handle_primary.count_documents(indexable_projects_query()),
        'indexed': manifest_handle.count_documents({}),
        # Rows built by an older builder.  Coverage alone cannot see this: after
        # a SCHEMA_VERSION bump every project is still counted and still
        # indexed, so the counts agree while the rows are the wrong shape and
        # any query touching a new field answers zero.  Caught on the bump to 4,
        # which added sample_key: without this a deploy would have served the
        # sample-level gene AND as an empty result until someone rebuilt.
        'outdated': manifest_handle.count_documents(
            {'schema_version': {'$ne': SCHEMA_VERSION}}),
    }


def index_is_usable():
    """Whether a search may be served from the index right now.

    A stale index does not fail: it quietly answers with fewer rows than the
    site holds, which is worse than being slow, because nothing about the
    result says it is incomplete. So the reads check first, and a deployment
    whose index has fallen behind serves the old way until someone rebuilds.

    The cost of being wrong in each direction is what sets the default: a false
    'unusable' costs one slow search, a false 'usable' costs a wrong answer.

    Three counts, not two: rows written by an older builder are unusable even
    though every project is present, because the query asks for fields those
    rows do not carry.  A deploy that bumps SCHEMA_VERSION therefore serves the
    old way until the rebuild runs, rather than answering from the wrong shape.
    """
    coverage = index_coverage()
    return (coverage['indexable'] == coverage['indexed']
            and coverage['indexed'] > 0
            and coverage['outdated'] == 0)
