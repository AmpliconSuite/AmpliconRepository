"""Which sheet columns are evidence for which harmonized field, and the group key.

Submitters name their own columns, so the evidence for a field is a list of
column names seen in the corpus, each with the kind of value it holds. A kind
says how the resolver reads the value: an identifier is looked up, text is
matched, a number is parsed. Columns are listed strongest first.

The group -- the unit of review -- is the samples of one project lineage that
share the same evidence for a field (``group_key``). Every column below is part
of the key, including the context columns the deterministic stages do not
resolve: two samples with "Squamous cell carcinoma" are one group if both say
lung, two groups if one says head and neck.

Sheet column names are compared lower-cased, as ``extra_metadata`` compares
them. The three per-row fields every project document carries (``Cancer_type``,
``Sample_type``, ``Tissue_of_origin``) are copies of sheet columns of those
names, so they count as those columns, not as further evidence.
"""

from collections import namedtuple

from .normalize import as_text, fold
from .vocab import TCGA_BARCODE

# Not a sheet column: the sample-type digits of the sample's TCGA barcode. Only
# the digits enter the group key, so a TCGA project is a handful of groups, not
# one per sample.
TCGA_SAMPLE_TYPE_COLUMN = 'tcga_barcode_sample_type'
# Sheet columns that carry a TCGA barcode when the sample name does not.
TCGA_BARCODE_COLUMNS = ('tcga_sample_name', 'original_sample_name', 'provider_sample_name',
                        'sample_name_alias')

# Not a sheet column: the sample's own name, present only when the rule set's
# reviewed identity table has a row for it (an established line's name, a
# study's sample barcode). Each such sample is a group of its own.
SAMPLE_IDENTITY_COLUMN = 'sample_identity'

# Sheet columns that state a glioma marker, the marker's standard column first
# (docs/metadata-sheet-contract.md). The IDH columns are also cancer-type
# evidence: the cancer type reads the IDH status the sample states.
MARKER_COLUMNS = {
    'idh_status': ('idh_status', 'idh', 'idh1', 'idh_mutation'),
    'h3_status': ('h3_status', 'h3', 'h3k27m', 'h3f3a'),
    'codel_1p19q': ('codel_1p19q', '1p19q', '1p_19q', '1p19q_codeletion'),
}

Column = namedtuple('Column', 'name kind')

# Kinds:
#   oncotree_code  an OncoTree code
#   ncit           an NCI Thesaurus concept code (C3058)
#   tcga_study     a TCGA study code (GBM, LIHC); read through the crosswalk only
#   doid           a Disease Ontology ID (DOID:769)
#   text           free text, matched by name, synonym or crosswalk label
#   idh            a stated IDH status, in a cancer-type group key: the IDH a sample
#                  states moves its cancer type (GB needs IDH-wildtype)
#   marker         a glioma marker stated in a column other than the marker's
#                  own standard column (``enum``): ``idh1``, ``h3k27m``, ``1p19q``
#   context        part of the group key, read by reviewers and the curator only
#   model_id       an identity of an established line (RRID, DepMap, Sanger)
#   model_present  the same columns where only their presence is evidence: the
#                  group key records that a sample has an RRID, not which one,
#                  or every cell line would be a review group of its own
#   hint           a conflated column (``sample_type``) read for this field only
#                  when it names something; a value that does not is no evidence
#                  for the field, so the field is missing rather than unmappable
#   model_name     the submitter's name for the line
#   model_form     the form of a model ("3D Organoid"); refines a model kind but
#                  never makes a sample a model. HCMI writes its case's model
#                  growth pattern on the case's tumour samples too: 372 of its
#                  "Tumor" samples carry one (public corpus, 2026-12-03).
#   group_label    a categorical age ("Adults", "Pediatrics")
#   number         a number, in the unit the column name states
#   reference      the reference genome build
#   tool           the reconstruction tool the aggregator recorded for the sample
#   tcga_sample_type  the sample-type digits of a TCGA barcode (01, 06), derived
#                  from the sample name or a barcode column, not a sheet column
#   identity       the sample's name, read through the rule set's reviewed
#                  sample identity table; not a sheet column
#   enum           the field's own standard column (docs/metadata-sheet-contract.md):
#                  a value spelled as one of the field's values is read as it
#                  stands (source ``column``); other wording goes through the
#                  synonyms like text, and wording that names nothing is
#                  unmappable, never a site value
#   number_days    a number of days, converted to years
FIELD_COLUMNS = {
    'cancer_type': (
        Column(SAMPLE_IDENTITY_COLUMN, 'identity'),
        Column('oncotree_code', 'oncotree_code'),
        Column('cellosaurus_ncit_id', 'ncit'),
        Column('ncit_id', 'ncit'),
        Column('diagnosis_tcga_code', 'tcga_study'),
        Column('tcga_study', 'tcga_study'),
        Column('phenotype_doid', 'doid'),
        Column('cancer_type', 'text'),
        Column('cancer_subtype', 'text'),
        Column('primary_disease', 'text'),
        Column('ccle_disease_subtype', 'text'),
        Column('lineage_subtype', 'text'),
        Column('lineage_sub_subtype', 'text'),
        Column('diagnosis_tcga_name', 'text'),
        Column('diagnosis_hcmi_name', 'text'),
        Column('tissue_source_site', 'text'),
        Column('cellosaurus_ncit_disease', 'text'),
        Column('tumor_type', 'text'),
        Column('tumor_subtype', 'text'),
        Column('ovary_histology', 'text'),
        # A cohort's coarse grouping ("Osteosarcoma" for every bone tumour in
        # SAVANA and Valle-Inclan 2025): it names a node that a chondrosarcoma
        # beside it contradicts, so it is read as context, never as a type.
        Column('cancer_type_group', 'context'),
        *(Column(name, 'idh') for name in MARKER_COLUMNS['idh_status']),
        Column('primary_tumor_site', 'context'),
        Column('primary_site', 'context'),
        Column('tumor_site', 'context'),
        Column('primary_sublocation', 'context'),
        Column('organ_of_origin', 'context'),
        Column('tissue_of_origin', 'context'),
        Column('lineage', 'context'),
    ),
    'tissue': (
        Column('primary_tumor_site', 'text'),
        Column('organ_of_origin', 'text'),
        Column('primary_site', 'text'),
        Column('tissue_of_origin', 'text'),
        Column('lineage', 'text'),
        Column('cancer_type_category', 'text'),
        Column('primary_sublocation', 'text'),
    ),
    'specimen_site': (
        Column('specimen_site', 'enum'),
        Column('biopsy_site', 'text'),
        Column('site_of_resection_or_biopsy', 'text'),
        Column('sample_collection_site', 'text'),
        Column('sample_type', 'hint'),
    ),
    'specimen_kind': (
        Column(SAMPLE_IDENTITY_COLUMN, 'identity'),
        Column('specimen_kind', 'enum'),
        Column('rrid', 'model_present'),
        Column('depmap_id', 'model_present'),
        Column('sanger_model_id', 'model_present'),
        Column('sample_type', 'text'),
        Column('model_manipulation', 'text'),
        Column('growth_pattern', 'model_form'),
    ),
    'model': (
        Column(SAMPLE_IDENTITY_COLUMN, 'identity'),
        Column('rrid', 'model_id'),
        Column('depmap_id', 'model_id'),
        Column('sanger_model_id', 'model_id'),
        Column('cell_line_name', 'model_name'),
        Column('stripped_cell_line_name', 'model_name'),
    ),
    'disease_state': (
        Column(SAMPLE_IDENTITY_COLUMN, 'identity'),
        Column(TCGA_SAMPLE_TYPE_COLUMN, 'tcga_sample_type'),
        Column('disease_state', 'enum'),
        Column('primary_or_metastasis', 'text'),
        Column('tumor_status', 'text'),
        Column('tm_sample_type_original', 'text'),
        Column('sample_type', 'hint'),
    ),
    'species': (
        Column('species', 'text'),
        Column('organism', 'text'),
        Column('reference_build', 'reference'),
    ),
    'sex': (
        Column(SAMPLE_IDENTITY_COLUMN, 'identity'),
        Column('sex', 'text'),
        Column('patient_sex', 'text'),
        Column('gender', 'text'),
        Column('biological_sex', 'text'),
    ),
    'age': (
        Column('age', 'number'),
        Column('age_years', 'number'),
        Column('age_in_years', 'number'),
        Column('age_at_diagnosis', 'number'),
        Column('age_at_biopsy', 'number'),
        Column('age_in_days', 'number_days'),
        Column('age_group', 'group_label'),
    ),
    'overall_survival': (
        Column('vital_status', 'text'),
        Column('days_to_death', 'number'),
        Column('days_to_last_follow_up', 'number'),
        Column('days_to_last_followup', 'number'),
    ),
    'progression_free_survival': (),
}

# Columns that describe the sequencing assay. One cell can state several parts
# ("Short-read WGS (tumor/normal)" is a strategy and a read type), so every part
# reads all of them, each through its own synonyms. ``sample_type`` is a hint:
# only a value naming an assay ("cfDNA") counts.
_ASSAY_TEXT = (
    Column('library_strategy', 'text'),
    Column('experimental_strategy', 'text'),
    Column('assay', 'text'),
    Column('assay_type', 'text'),
    Column('sequencing_type', 'text'),
    Column('sequencing_strategy', 'text'),
    Column('technology', 'text'),
    Column('library_source', 'text'),
    Column('analyte', 'text'),
    Column('analyte_type', 'text'),
    Column('platform', 'text'),
    Column('sequencing_platform', 'text'),
    Column('instrument_model', 'text'),
    Column('sample_type', 'hint'),
)
# Each part's own standard column comes first, and only that part reads it.
FIELD_COLUMNS['assay_strategy'] = (Column('assay_strategy', 'enum'),) + _ASSAY_TEXT
FIELD_COLUMNS['assay_analyte'] = (Column('assay_analyte', 'enum'),) + _ASSAY_TEXT
FIELD_COLUMNS['assay_resolution'] = (Column('assay_resolution', 'enum'),) + _ASSAY_TEXT
FIELD_COLUMNS['assay_read_type'] = ((Column('assay_read_type', 'enum'), Column('reconstruction_tool', 'tool'))
                                    + _ASSAY_TEXT)

# A glioma marker reads its own columns, then the cancer-type text, where a
# diagnosis can state it ("Astrocytoma, IDH-mutant"): the same text columns the
# cancer type reads, so the two read one statement alike.
_CANCER_TEXT = tuple(column for column in FIELD_COLUMNS['cancer_type'] if column.kind == 'text')
FIELD_COLUMNS.update({
    marker: ((Column(names[0], 'enum'),) + tuple(Column(name, 'marker') for name in names[1:])
             + _CANCER_TEXT)
    for marker, names in MARKER_COLUMNS.items()
})

FIELDS = tuple(FIELD_COLUMNS)

# Project-document per-row fields that are copies of sheet columns.
ROW_FIELD_COLUMNS = {
    'Cancer_type': 'cancer_type',
    'Sample_type': 'sample_type',
    'Tissue_of_origin': 'tissue_of_origin',
}


class Evidence(namedtuple('Evidence', 'field items')):
    """A field's evidence for one sample: ``((column, raw value, kind), ...)``, non-blank only."""

    @property
    def key(self):
        """The normalized evidence tuple: what makes two samples one group."""
        return tuple((column, 'present' if kind == 'model_present' else fold(raw))
                     for column, raw, kind in self.items)

    @property
    def resolvable(self):
        """Whether any item is evidence the deterministic stages read for this field."""
        return any(kind not in ('context', 'hint', 'model_form') for _, _, kind in self.items)

    def of_kind(self, *kinds):
        return [(column, raw) for column, raw, kind in self.items if kind in kinds]


def sample_columns(sample, reference_build=None, name=None, identities=()):
    """A sample's evidence columns, lower-cased, blank values dropped.

    *sample* is ``{'metadata': {sheet column: value}, 'Cancer_type': ..., ...}``:
    one sample's sheet row plus its per-row fields, however the caller read
    them. A sheet column wins over the per-row copy of it. The reconstruction
    tool comes from the sample's feature rows, which all name the same one.
    *name* is the sample's name on the site, read for a TCGA barcode and, when
    *identities* (folded names, ``RuleSet.sample_identities``) holds it, as the
    sample's reviewed identity.
    """
    columns = {}
    for column, value in (sample.get('metadata') or {}).items():
        text = as_text(value)
        if text is not None:
            columns.setdefault(str(column).strip().lower(), text)
    for field, column in ROW_FIELD_COLUMNS.items():
        text = as_text(sample.get(field))
        if text is not None:
            columns.setdefault(column, text)
    build = as_text(sample.get('Reference_version')) or as_text(reference_build)
    if build is not None:
        columns.setdefault('reference_build', build)
    # Aggregator 7 writes "Reconstruction tool" on each of a sample's feature
    # rows; the project document stores it as Reconstruction_tool.
    tool = as_text(sample.get('Reconstruction_tool') or sample.get('Reconstruction tool'))
    if tool is not None and fold(tool) != 'not provided':
        columns.setdefault('reconstruction_tool', tool)
    code = tcga_sample_type(name, columns)
    if code is not None:
        columns[TCGA_SAMPLE_TYPE_COLUMN] = code
    if name is not None and fold(name) in identities:
        columns[SAMPLE_IDENTITY_COLUMN] = str(name)
    return columns


def tcga_sample_type(name, columns):
    """The sample-type digits of the sample's TCGA barcode, from its name or a barcode column."""
    for text in (as_text(name),) + tuple(columns.get(c) for c in TCGA_BARCODE_COLUMNS):
        match = TCGA_BARCODE.match(text or '')
        if match:
            return match.group(1)
    return None


def extract(columns):
    """``{field: Evidence}`` for every harmonized field, from ``sample_columns`` output."""
    evidence = {}
    for field, wanted in FIELD_COLUMNS.items():
        items = tuple((column.name, columns[column.name], column.kind)
                      for column in wanted if column.name in columns)
        evidence[field] = Evidence(field, items)
    return evidence


def group_key(chain_id, evidence):
    """The review group a sample's evidence for one field puts it in."""
    return (chain_id, evidence.field, evidence.key)
