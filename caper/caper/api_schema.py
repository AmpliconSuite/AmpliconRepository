"""
Schema-generation support for the OpenAPI document at /api/v1/openapi.json.

Two things live here: the preprocessing hook that limits the document to the
public read API, and the reusable response components the view annotations
refer to.
"""

from drf_spectacular.utils import OpenApiExample, OpenApiResponse, inline_serializer
from rest_framework import serializers

from .api_errors import API_V1_PREFIX


def only_api_v1(endpoints, **kwargs):
    """
    drf-spectacular PREPROCESSING_HOOKS: keep only `/api/v1/` paths.

    Django's URLconf also carries `/upload_api/` and
    `/add_samples_to_project_api/`.  Those are DRF views, so the generator finds
    them, but they are write endpoints whose contract belongs to
    AmpliconSuiteAggregator rather than to this document.  Publishing them here
    would advertise a mutation surface the public API deliberately does not
    have -- the API is documented as read-only, and the document must not
    contradict that.
    """
    return [(path, path_regex, method, callback)
            for path, path_regex, method, callback in endpoints
            if path.startswith(API_V1_PREFIX)]


# ── Reusable error component ────────────────────────────────────────────────

ErrorSerializer = inline_serializer(
    name='Error',
    fields={
        'error': serializers.CharField(
            help_text='Human-readable message. Not a contract; do not parse.'),
        'code': serializers.CharField(
            help_text='Stable machine-readable slug. Branch on this.'),
        'retry_after': serializers.IntegerField(
            required=False,
            help_text='Seconds to wait before retrying. Present on 429.'),
    },
)


def _err(description, code, message, status_code=None):
    return OpenApiResponse(
        response=ErrorSerializer,
        description=description,
        examples=[OpenApiExample('example', value={'error': message, 'code': code})],
    )


NOT_FOUND = _err(
    'No project resolves to this id, or it has been deleted.',
    'not_found', 'Project not found')

AUTH_REQUIRED = _err(
    'The project is private and the caller is anonymous. Retry with a token.',
    'authentication_required', 'Authentication required')

FORBIDDEN = _err(
    'The caller is authenticated but is not a member of this private project. '
    'Retrying with the same token will not help.',
    'permission_denied', 'You do not have access to this project')

RATE_LIMITED = OpenApiResponse(
    response=ErrorSerializer,
    description='Rate limit exceeded. Wait `retry_after` seconds and retry.',
    examples=[OpenApiExample('example', value={
        'error': 'Request was throttled. Expected available in 30 seconds.',
        'code': 'rate_limited', 'retry_after': 30})],
)

NO_ARCHIVE = _err(
    'The project exists and is readable, but has no downloadable archive.',
    'no_archive', 'No archive available for this project')

DOWNLOAD_UNAVAILABLE = _err(
    'The archive exists but could not be served right now. Transient; retry.',
    'service_unavailable', 'Download temporarily unavailable')


# ── Response components ─────────────────────────────────────────────────────
#
# These describe what the views already return; they are documentation, not
# validation, and no view runs data through them.  Keep them in step with
# _project_to_dict() and _sample_to_dict() in views_apis.py.

class PreviousVersionSerializer(serializers.Serializer):
    date = serializers.CharField()
    linkid = serializers.CharField(help_text='Use as the `id` path parameter to fetch this version.')
    AA_version = serializers.CharField(required=False)
    AC_version = serializers.CharField(required=False)
    ASP_version = serializers.CharField(required=False)
    aggregator_version = serializers.CharField(required=False)
    Reconstruction_tools = serializers.CharField(required=False)
    CoRAL_version = serializers.CharField(required=False)


class MetadataCoverageSerializer(serializers.Serializer):
    """What fraction of this project's rows carry each metadata field.

    0.0 means the field is empty for the whole project, so no filter on it can
    ever reach this project -- a query that looks like it returned "no matches"
    actually returned "nothing to match against". Measured on prod on
    2026-09-12, 22 of 34 public projects recorded no cancer type at all.

    The denominator is rows, which is what a `/features/` filter returns.
    Recomputed at most every five minutes, so a metadata backfill shows up
    here almost immediately.
    """
    cancer_type = serializers.FloatField()
    sample_type = serializers.FloatField()
    tissue_of_origin = serializers.FloatField()


class ProjectSerializer(serializers.Serializer):
    """One project's metadata. Sample-level data is at `.../samples/`."""

    id = serializers.CharField(
        help_text='Stable project identifier. Use it in every other path.')
    project_name = serializers.CharField()
    description = serializers.CharField()
    sample_count = serializers.IntegerField()
    visibility = serializers.ChoiceField(
        choices=['public', 'private', 'hidden_public'],
        help_text='`public` is listed and world-readable; `hidden_public` is '
                  'readable by link but unlisted; `private` needs membership.')
    date = serializers.CharField(help_text='ISO-8601 timestamp.')
    publication_link = serializers.CharField(allow_blank=True)
    creator = serializers.CharField()
    reference_genome = serializers.CharField(
        allow_blank=True, help_text='e.g. GRCh38, hg19.')
    AA_version = serializers.CharField(allow_blank=True)
    AC_version = serializers.CharField(allow_blank=True)
    ASP_version = serializers.CharField(allow_blank=True)
    aggregator_version = serializers.CharField(allow_blank=True)
    reconstruction_tools = serializers.CharField(allow_blank=True)
    CoRAL_version = serializers.CharField(allow_blank=True)
    oncogenes = serializers.ListField(
        child=serializers.CharField(),
        help_text='Gene symbols amplified somewhere in this project.')
    classifications = serializers.ListField(
        child=serializers.CharField(),
        help_text='Amplicon classes present anywhere in this project, in the '
                  'same spelling the sample rows use: ecDNA, BFB, Linear, '
                  'Complex-non-cyclic, FAN. Filter on this to find projects '
                  'with ecDNA.')
    version = serializers.IntegerField(
        help_text='Which version of this project the response describes, '
                  'counting from 1. Resolving a project by name always returns '
                  'its current version; cite this number alongside the id when '
                  'reporting results.')
    version_count = serializers.IntegerField(
        help_text='How many versions this project has in total.')
    is_latest_version = serializers.BooleanField(
        help_text='False when this id names a superseded version, which still '
                  'resolves so that published results stay reachable.')
    metadata_coverage = MetadataCoverageSerializer(
        allow_null=True,
        help_text='Per-field metadata coverage, 0.0 to 1.0. Read it before '
                  'filtering this project on cancer_type, sample_type or '
                  'tissue_of_origin: a 0.0 means the filter cannot reach this '
                  'project at all. Null when the project has no indexed rows.')
    previous_versions = PreviousVersionSerializer(
        many=True,
        help_text='Superseded versions, oldest first. Each still resolves.')


HARMONIZED_HELP = (
    'The sample\'s harmonized metadata: per field (cancer_type, tissue, '
    'specimen_kind, disease_state, species, sex, age, pediatric, '
    'overall_survival, the assay parts, the glioma markers idh_status, '
    'h3_status and codel_1p19q, ...), a record of `value` or, when '
    'there is none, `absence_reason` (missing, unmappable, not_applicable, '
    'conflicting; a glioma marker nothing states is not_applicable outside '
    'the gliomas); `source` (human, id_lookup, column, synonym, '
    'site_default for an assay part no column states: every sample is bulk '
    'WGS of genomic DNA); '
    '`confidence` (high, medium, low; none when a person decided); '
    '`evidence`, the columns and raw values it was read from; `rule`; and '
    '`vocab_version`. A value a person decided also carries `decided_at`, '
    '`basis` and `note`. Private projects are harmonized too, and their '
    'members see these records. Null for a version that is not the current '
    'one and for a project whose harmonization failed. The raw metadata keys '
    'keep the submitter\'s text unchanged.')


VOCABULARY = 'The vocabulary release the harmonized values and filters use, to cite.'


class VocabularySerializer(serializers.Serializer):
    oncotree = serializers.CharField(help_text='The pinned OncoTree release.')
    vocab_version = serializers.CharField(
        help_text='The vocabulary build: the release plus the NCIt definitions read with it.')


class SampleSerializer(serializers.Serializer):
    """
    One sample row: one line of AmpliconClassifier's results table, with the
    column names' spaces replaced by underscores (`Feature_maximum_copy_number`
    for "Feature maximum copy number"). The columns are defined in the
    AmpliconClassifier README under "Results table":
    https://github.com/AmpliconSuite/AmpliconClassifier#3-outputs

    Only `run` is guaranteed. The remaining keys vary with the pipeline
    version that produced the project, so a client must tolerate unknown keys
    and absent ones. Fields holding server-side file references are removed
    before serialization. Everything on this row that describes the
    amplification itself is also on `/api/v1/features/` rows under stable
    names, which is the better place to read it from.
    """

    run = serializers.CharField(help_text='Run this sample belongs to.')
    Sample_name = serializers.CharField(required=False)
    harmonized = serializers.DictField(
        required=False, allow_null=True, help_text=HARMONIZED_HELP
        + ' On the one-sample endpoint only; the project list leaves it out, '
          'since it repeats per row.')


class BatchDownloadRequestSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.CharField(),
        help_text='Project ids to resolve. Required; an absent or misspelled '
                  'key is a 400, not an empty result.')


class BatchDownloadItemSerializer(serializers.Serializer):
    id = serializers.CharField()
    project_name = serializers.CharField()
    download_url = serializers.URLField(
        help_text='Absolute URL of this project\'s download endpoint.')


class BatchDownloadResponseSerializer(serializers.Serializer):
    downloads = BatchDownloadItemSerializer(many=True)
    skipped = serializers.ListField(
        child=serializers.CharField(),
        help_text='Ids that resolved to nothing downloadable: unknown, not '
                  'readable by this caller, or with no archive. The reasons '
                  'are not distinguished; fetch the project individually to '
                  'find out which applies.')


BAD_REQUEST = _err(
    'The request body was missing, malformed, or the wrong shape.',
    'ids_required',
    "Request body must be a JSON object with an 'ids' key")


class TokenStatusSerializer(serializers.Serializer):
    has_token = serializers.BooleanField()
    token_suffix = serializers.CharField(
        allow_null=True,
        help_text='Last 8 characters, for confirming which token is stored.')


class TokenSerializer(serializers.Serializer):
    token = serializers.CharField(
        help_text='The full token. Shown once, at creation. Store it securely.')


class TokenRevokedSerializer(serializers.Serializer):
    detail = serializers.CharField()


LOGIN_REQUIRED = _err(
    'No logged-in browser session. An API token cannot authenticate here.',
    'login_required', 'Login required')

NO_TOKEN = _err('The caller has no token to revoke.', 'no_token',
                'No active token to revoke')


INDEX_UNAVAILABLE = _err(
    'The search index is rebuilding and cannot answer accurately yet.',
    'index_unavailable',
    'The search index is rebuilding and cannot answer accurately yet. Retry shortly.',
    status_code=503)


# Measured on prod 2026-09-16: of 27,045 rows holding a real amplicon, five
# carry 'NA' for these numbers.  "Null means no amplicon" would be a lie for
# those five, so the wording is the measured one.
_NULL_NUMBER = ('Null where the pipeline recorded no value, which is almost '
                'always a row that carries no amplicon.')


SUBMITTED_TEXT = ('The submitter\'s text, as written: not unified across projects. '
                  '`harmonized_values` has the same sample in controlled vocabularies.')

HARMONIZED_VALUES_HELP = (
    'The sample\'s harmonized values, as the harmonized filters match them: '
    '`cancer_type` (OncoTree code) and `cancer_type_name`, `tissue` and '
    '`tissue_name`, `groupings`, `specimen_kind`, `specimen_site`, '
    '`disease_state`, `species` (NCBI taxon id), `sex`, `age_years`, '
    '`pediatric`, `has_os`, the four assay parts, the glioma markers '
    '`idh_status`, `h3_status` and `codel_1p19q`, and `confidence`, the level '
    'of the sample\'s least certain value (`human` when a person decided '
    'every one). Null where a field has no value. The provenance of each value '
    'is on the sample from /features/samples/. Null for a row with no '
    'harmonized values.')


class FeatureRowSerializer(serializers.Serializer):
    """One focal amplification, as a search result.

    `genes` and `oncogenes` are reported in the spelling the source data uses,
    not the upper-cased form the index matches on -- 1,083 symbols in the corpus
    are not upper-case, and reporting C17ORF37 for C17orf37 would be reporting a
    name that does not exist.
    """
    project_id = serializers.CharField()
    project_name = serializers.CharField()
    sample_name = serializers.CharField()
    feature_id = serializers.CharField()
    classification = serializers.CharField(
        help_text='Amplicon class in the same spelling the sample rows use: '
                  'ecDNA, BFB, Linear, Complex-non-cyclic, FAN, Virus.')
    genes = serializers.ListField(child=serializers.CharField())
    gene_ids = serializers.ListField(
        child=serializers.IntegerField(),
        help_text='NCBI Gene IDs of `genes`, so the gene a name was taken to '
                  'mean is explicit: C17orf37 (hg19) and MIEN1 (hg38) are both '
                  '84299. Empty on non-human rows (mm10), which have no gene map '
                  'yet.')
    oncogenes = serializers.ListField(child=serializers.CharField())
    locations = serializers.ListField(child=serializers.CharField())
    reference_build = serializers.CharField()
    feature_max_copy_number = serializers.FloatField(
        allow_null=True,
        help_text='Highest copy number of any segment of this feature, as '
                  'AmpliconArchitect estimated it. This is the amplification\'s '
                  'copy number, not any one gene\'s: a feature spans segments '
                  'at different copy numbers, and a gene on one of the lower '
                  'ones has a lower copy number than this. Per-gene copy '
                  'number is in the project archive (gene_list.tsv, column '
                  'gene_cn), not in the API. ' + _NULL_NUMBER)
    feature_median_copy_number = serializers.FloatField(
        allow_null=True,
        help_text='Median copy number across this feature\'s segments. '
                  + _NULL_NUMBER)
    complexity_score = serializers.FloatField(
        allow_null=True,
        help_text='AmpliconClassifier\'s feature complexity score: higher means '
                  'more segments and more copy-number diversity among them. '
                  + _NULL_NUMBER)
    captured_interval_length = serializers.FloatField(
        allow_null=True,
        help_text='Total length in bp of the genomic intervals this feature '
                  'covers. ' + _NULL_NUMBER)
    sample_type = serializers.CharField(allow_null=True, help_text=SUBMITTED_TEXT)
    cancer_type = serializers.CharField(allow_null=True, help_text=SUBMITTED_TEXT)
    tissue_of_origin = serializers.CharField(allow_null=True, help_text=SUBMITTED_TEXT)
    harmonized_values = serializers.DictField(allow_null=True, help_text=HARMONIZED_VALUES_HELP)
    project_url = serializers.CharField()
    sample_url = serializers.CharField(
        help_text='Fetch this to get this sample\'s rows. Search returns '
                  'rows, never payload; every row carries the URL to fetch '
                  'its data.')
    sample_page_url = serializers.CharField(
        help_text='The human-readable page for this sample -- what to cite, '
                  'and what to give a person. It is an HTML page, not part of '
                  'the API: read the data through sample_url instead of '
                  'fetching it.')
    unknown_amp_mode_genes = serializers.ListField(
        child=serializers.CharField(),
        help_text='Genes of this feature\'s adjacent unknown amplification mode '
                  'region: the amplicon\'s other amplified segments, outside the '
                  'ecDNA or BFB, whose mode AmpliconClassifier could not '
                  'determine. Not part of `genes`. Empty when the feature has no '
                  'such region, or when its project\'s regions are not known '
                  '(see unknown_amp_mode_known).')
    unknown_amp_mode_known = serializers.BooleanField(
        help_text='Whether this project version\'s adjacent unknown amplification '
                  'mode regions are known. False for versions built before '
                  'AmpliconSuiteAggregator reported them and not backfilled: '
                  'an empty unknown_amp_mode_genes there means unknown, not none.')
    matched_in = serializers.CharField(
        help_text='`feature` when the row is returned without '
                  'include_unknown_amp_mode, `unknown-amp-mode` when only that '
                  'parameter returns it.')


class UnknownAmpModeSerializer(serializers.Serializer):
    """What matching genes in adjacent unknown amplification mode regions adds."""

    included = serializers.BooleanField(
        help_text='Whether the request asked for it (include_unknown_amp_mode).')
    count = serializers.IntegerField(
        allow_null=True,
        help_text='Rows matched only in a region: among the results when '
                  'included, left out otherwise. Null when a gene_all query the '
                  'regions widen is too broad to count.')
    sample_count = serializers.IntegerField(
        allow_null=True,
        help_text='Samples that only those rows reach.')


class GeneTermSerializer(serializers.Serializer):
    """What one gene term in the request was taken to mean."""

    term = serializers.CharField()
    outcome = serializers.CharField(
        help_text='`gene` (resolved to one NCBI gene), `name_only` (an '
                  'AmpliconSuite gene name with no NCBI Gene ID, matched by '
                  'name) or `non_human_name` (found only in non-human results, '
                  'matched by name).')
    gene_id = serializers.IntegerField(required=False)
    symbol = serializers.CharField(required=False, help_text='Current NCBI symbol.')
    status = serializers.CharField(
        required=False, help_text='`current`, or `withdrawn` for a gene NCBI '
                                  'retired with no successor.')
    annotated_in = serializers.ListField(
        child=serializers.CharField(), required=False,
        help_text='Human builds whose AmpliconSuite gene annotation includes '
                  'this gene: `hg19`, `hg38` or both. Results on a build not '
                  'listed can never contain it.')
    matched_as = serializers.CharField(
        required=False, help_text='How the term matched when it is not the '
                                  'symbol: `ac_name`, `alias`, `retired_symbol` '
                                  'or `withdrawn_symbol`.')
    also_alias_of = serializers.ListField(
        child=serializers.DictField(), required=False,
        help_text='Other genes this symbol is also an alias of; they were not '
                  'searched. Ask for them by name to include them.')


class FeatureSearchSerializer(serializers.Serializer):
    count = serializers.IntegerField(
        help_text='Total matching rows, not the number on this page.')
    sample_count = serializers.IntegerField(
        help_text='Distinct samples those rows cover. One sample carries a '
                  'mean of 1.97 rows and up to 161, so this is the '
                  'denominator for any "what fraction of samples" question -- '
                  '`count` answers a question about amplicons, not about '
                  'samples. A sample is identified by project and name '
                  'together, never by name alone.')
    results = FeatureRowSerializer(many=True)
    next_cursor = serializers.CharField(
        allow_null=True,
        help_text='Pass as ?cursor= for the next page. Null on the last page.')
    reference_builds = serializers.DictField(
        child=serializers.IntegerField(),
        help_text='How the whole result set splits by reference build.')
    unknown_amp_mode = UnknownAmpModeSerializer()
    vocabulary = VocabularySerializer(help_text=VOCABULARY)
    gene_terms = GeneTermSerializer(
        many=True, required=False,
        help_text='Present when the request names genes: what each term was '
                  'taken to mean.')


class FeatureSampleSerializer(serializers.Serializer):
    """One sample, as a search result."""

    project_id = serializers.CharField()
    project_name = serializers.CharField()
    sample_name = serializers.CharField(
        help_text='Unique only within its project: 2,324 names in the public '
                  'corpus occur in more than one (prod, 2026-09-12). Key on '
                  '(project_id, sample_name).')
    reference_build = serializers.CharField()
    row_count = serializers.IntegerField(
        help_text='Matching rows for this sample.')
    amplicon_count = serializers.IntegerField(
        help_text='How many of those rows are amplicons. Zero means the '
                  'sample was analysed and nothing focal was found -- a '
                  'result, not a gap.')
    classifications = serializers.ListField(
        child=serializers.CharField(),
        help_text='The amplicon classes this sample carries among the '
                  'matching rows.')
    project_url = serializers.CharField()
    sample_url = serializers.CharField()
    sample_page_url = serializers.CharField()
    harmonized = serializers.DictField(allow_null=True, help_text=HARMONIZED_HELP)
    matched_in = serializers.CharField(
        help_text='`feature` when the sample is returned without '
                  'include_unknown_amp_mode, `unknown-amp-mode` when only that '
                  'parameter returns it.')


class FeatureSampleSearchSerializer(serializers.Serializer):
    count = serializers.IntegerField(
        help_text='Total matching samples, not the number on this page.')
    results = FeatureSampleSerializer(many=True)
    next_cursor = serializers.CharField(
        allow_null=True,
        help_text='Pass as ?cursor= for the next page. Null on the last page.')
    unknown_amp_mode = UnknownAmpModeSerializer()
    vocabulary = VocabularySerializer(help_text=VOCABULARY)
    gene_terms = GeneTermSerializer(
        many=True, required=False,
        help_text='Present when the request names genes: what each term was '
                  'taken to mean.')


class FacetValueSerializer(serializers.Serializer):
    value = serializers.CharField()
    count = serializers.IntegerField()
    label = serializers.CharField(
        required=False, help_text='The name of an OncoTree code or a taxon id.')


class FacetSetSerializer(serializers.Serializer):
    classification = FacetValueSerializer(many=True)
    sample_type = FacetValueSerializer(many=True)
    cancer_type = FacetValueSerializer(many=True)
    tissue_of_origin = FacetValueSerializer(many=True)
    reference_build = FacetValueSerializer(many=True)
    oncotree = FacetValueSerializer(many=True)
    grouping = FacetValueSerializer(many=True)
    species = FacetValueSerializer(many=True)
    specimen_site = FacetValueSerializer(many=True)
    specimen_kind = FacetValueSerializer(many=True)
    disease_state = FacetValueSerializer(many=True)
    sex = FacetValueSerializer(many=True)
    assay_strategy = FacetValueSerializer(many=True)
    assay_analyte = FacetValueSerializer(many=True)
    assay_resolution = FacetValueSerializer(many=True)
    assay_read_type = FacetValueSerializer(many=True)
    idh_status = FacetValueSerializer(many=True)
    h3_status = FacetValueSerializer(many=True)
    codel_1p19q = FacetValueSerializer(many=True)
    pediatric = FacetValueSerializer(many=True)
    has_os = FacetValueSerializer(many=True)


class FeatureFacetsSerializer(serializers.Serializer):
    """Facet values, plus the total they should be read against.

    Each key under ``facets`` is also the query parameter that filters on it.
    A facet's counts summing to less than ``total_rows`` means the remaining
    rows carry no value for that field at all, so a filter on it can never
    reach them -- the filtered count is a floor, not an answer.
    """
    total_rows = serializers.IntegerField()
    facets = FacetSetSerializer()
    vocabulary = VocabularySerializer(help_text=VOCABULARY)


class ApiIndexSerializer(serializers.Serializer):
    """What ``GET /api/v1/`` answers: pointers, no data."""
    name = serializers.CharField()
    version = serializers.CharField(help_text='The API version this prefix serves.')
    openapi = serializers.URLField(help_text='This document.')
    llms_txt = serializers.URLField(
        help_text='The prose companion: what the corpus holds and how to read it cheaply.')
    documentation = serializers.URLField()
    start_here = serializers.URLField(
        help_text='The endpoint that answers most questions in one call.')
    endpoints = serializers.ListField(
        child=serializers.CharField(),
        help_text='Every path under /api/v1/, as URL templates.')
