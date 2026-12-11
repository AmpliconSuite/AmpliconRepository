"""The deterministic harmonization stages: vocabulary, rules, evidence, resolver.

Hermetic: the committed OncoTree release and seed rule set, small fixtures
shaped like the public corpus's real columns, no database. What these pin is
what the site will rely on once values are stored: that a value is never more
specific than its evidence, that disagreeing evidence is reported rather than
settled, and that absence says why.
"""

import gzip
import hashlib
import json
import os

import pytest

from caper.harmonize import normalize
from caper.harmonize.evidence import extract, group_key, sample_columns
from caper.harmonize.resolve import Resolver
from caper.harmonize.rules import RuleSet, RuleSetError, seed_rules
from caper.harmonize.vocab import RELEASE, VOCAB_DIR, OncoTree, oncotree


@pytest.fixture(scope='module')
def resolver():
    return Resolver(oncotree(), seed_rules())


def cancer(resolver, **columns):
    return resolver.resolve(columns)['cancer_type']


def code_of(record):
    return record['value']['code'] if record['value'] else None


# ── vocabulary files ────────────────────────────────────────────────────────

def test_vocabulary_files_are_the_ones_the_generator_wrote():
    with open(os.path.join(VOCAB_DIR, 'SOURCES.json')) as handle:
        sources = json.load(handle)
    assert sources['oncotree']['release'] == RELEASE
    with gzip.open(os.path.join(VOCAB_DIR, f'{RELEASE}.json.gz'), 'rb') as handle:
        assert hashlib.sha256(handle.read()).hexdigest() == sources['oncotree']['sha256']
    with gzip.open(os.path.join(VOCAB_DIR, 'ncit_definitions.tsv.gz'), 'rb') as handle:
        assert hashlib.sha256(handle.read()).hexdigest() == sources['ncit']['sha256']


def test_tree_paths_and_common_nodes():
    tree = oncotree()
    assert tree.path('GB') == ('BRAIN', 'DIFG', 'ADIFG', 'GB')
    assert tree.tissue_of('LUAD') == 'LUNG'
    assert tree.lowest_common_node(['BLCA', 'UTUC']) == 'BLADDER'
    # A name used in several tissues supports only what they share.
    assert tree.by_name['choriocarcinoma'] is None
    # An NCIt code on several nodes supports only what they share: the release
    # attaches plain "Glioblastoma" to GB (IDH-wildtype) and GIDH (IDH-mutant).
    assert tree.by_ncit['C3058'] == 'ADIFG'
    # The trap the rule set's IDH requirement exists for: plain "Astrocytoma" on ASTR.
    assert tree.by_ncit['C60781'] == 'ASTR'


# ── rules ───────────────────────────────────────────────────────────────────

def test_seed_rules_name_only_nodes_of_the_release():
    assert seed_rules().check_against(oncotree()) == []
    # A resolver's tree already holds the extension nodes; they are not duplicates of themselves.
    assert seed_rules().check_against(Resolver(oncotree(), seed_rules()).tree) == []


def test_extension_nodes_are_checked_against_the_release():
    def problems(*nodes):
        return RuleSet({'extension_nodes': list(nodes)}).check_against(oncotree())
    assert problems({'code': 'AR:X', 'name': 'X Lesion', 'parent': 'BONE'}) == []
    assert 'prefix' in problems({'code': 'XL', 'name': 'X Lesion', 'parent': 'BONE'})[0]
    # A parent must exist before its child is listed.
    assert problems({'code': 'AR:Y', 'name': 'Y', 'parent': 'AR:X'},
                    {'code': 'AR:X', 'name': 'X', 'parent': 'BONE'})
    # A lesion the release already has a node for uses that node.
    assert 'use that node' in problems({'code': 'AR:D', 'name': 'D', 'parent': 'BREAST',
                                        'ncit': 'C2924'})[0]
    assert problems({'code': 'AR:D', 'name': 'Breast Ductal Carcinoma In Situ', 'parent': 'BREAST'})


# ── extension nodes: lesions the release lacks ──────────────────────────────

@pytest.mark.parametrize('columns, code', [
    ({'cancer_type': "Barrett's esophagus"}, 'AR:BE'),
    ({'cancer_type': 'Barrett Esophagus with High Grade Dysplasia'}, 'AR:BEHGD'),
    ({'cancer_type': 'NDBE'}, 'AR:NDBE'),
    ({'cancer_type': 'Enchondroma'}, 'AR:ENCH'),
    ({'cancer_type': 'Cartilaginous neoplasm, benign, bone'}, 'AR:BCHN'),
    ({'cellosaurus_ncit_id': 'C2891'}, 'AR:BE'),
    ({'cancer_type': 'Tubulovillous Adenoma', 'primary_site': 'small intestine'}, 'AR:TVA'),
    ({'cancer_type': 'STIC'}, 'AR:STIC'),
    ({'cancer_type': 'CIN 3'}, 'AR:CINHG'),
    ({'cancer_type': 'PanIN-1'}, 'AR:PANINLG'),
    ({'cancer_type': 'Oral Leukoplakia'}, 'AR:OLK'),
    ({'cancer_type': 'Smoldering Myeloma'}, 'AR:SMM'),
    ({'cancer_type': 'Villous Adenoma'}, 'AR:VA'),
])
def test_extension_nodes_resolve_under_their_tissue(resolver, columns, code):
    record = cancer(resolver, **columns)
    assert record['value']['code'] == code
    assert record['value']['extension'] is True
    assert record['rule'].endswith('@' + seed_rules().version)


def test_extension_nodes_sit_in_the_tree():
    tree = Resolver(oncotree(), seed_rules()).tree
    assert tree.path('AR:BELGD') == ('STOMACH', 'AR:BE', 'AR:BED', 'AR:BELGD')
    assert tree.tissue_of('AR:ENCH') == 'BONE'
    assert tree.describe('ESCA')['extension'] is False
    # Smoldering myeloma is myeloma, as NCIt has it: a PCM code beside it agrees.
    assert tree.is_ancestor_or_self('PCM', 'AR:SMM')
    # The release object itself is untouched.
    assert 'AR:BE' not in oncotree().nodes


def test_bare_cin_is_not_a_lesion(resolver):
    """CIN also means chromosomal instability, so only graded forms are synonyms."""
    assert cancer(resolver, cancer_type='CIN')['absence_reason'] == 'unmappable'


def test_barrett_text_beside_an_adenocarcinoma_code_is_conflicting(resolver):
    """An adenocarcinoma arising in Barrett esophagus is ESCA; the two labels are not one lesion."""
    assert cancer(resolver, cancer_type='Barrett esophagus',
                  cellosaurus_ncit_id='C4025')['absence_reason'] == 'conflicting'


def test_tcga_studies_whose_codes_are_also_oncotree_codes_are_crosswalked():
    """TCGA TGCT is testicular germ cell tumour; OncoTree TGCT is tenosynovial giant cell tumour."""
    rules = seed_rules()
    for study in ('CESC', 'ESCA', 'TGCT'):
        assert study in rules.crosswalk['tcga_study']
    assert rules.crosswalk_entry('tcga_study', 'TGCT')['code'] == 'TESTIS'


def test_rule_keys_that_fold_together_are_refused():
    with pytest.raises(RuleSetError):
        RuleSet({'synonyms': {'cancer_type': {'Lung Cancer': 'LUNG', 'lung-cancer': 'LUNG'}}})


def test_rule_set_version_changes_with_content():
    a = RuleSet({'synonyms': {'cancer_type': {'Lung Cancer': 'LUNG'}}})
    b = RuleSet({'synonyms': {'cancer_type': {'Lung Cancer': 'NSCLC'}}})
    assert a.version != b.version


# ── normalization ───────────────────────────────────────────────────────────

def test_folding_ignores_case_and_punctuation_but_not_letters():
    assert normalize.fold('Non-Small Cell Lung Cancer (NSCLC), Adenocarcinoma') == \
        'non small cell lung cancer nsclc adenocarcinoma'
    assert normalize.fold('colorectal_adenocarcinoma') == 'colorectal adenocarcinoma'
    assert normalize.fold('Treatment Naïve') != normalize.fold('Treatment Naive')


@pytest.mark.parametrize('value', [None, '', '  ', 'NA', 'n/a', 'None', 'Unknown', 'Not Reported',
                                   'Data Not Available', 'Not Provided', float('nan')])
def test_blank_equivalents(value):
    assert normalize.is_blank(value)


def test_a_cell_holding_several_values_is_split():
    assert normalize.parts('Metastatic | Primary') == ['metastatic', 'primary']


# ── evidence ────────────────────────────────────────────────────────────────

def test_sheet_column_wins_over_the_per_row_copy():
    columns = sample_columns({'metadata': {'Cancer_Type': 'Lung'}, 'Cancer_type': 'Breast',
                              'Sample_type': 'Tumor', 'Reference_version': 'GRCh38'})
    assert columns == {'cancer_type': 'Lung', 'sample_type': 'Tumor', 'reference_build': 'GRCh38'}


def test_a_cell_line_group_is_keyed_on_having_an_rrid_not_on_which():
    a = extract({'rrid': 'CVCL_0001', 'sample_type': 'cell line'})['specimen_kind']
    b = extract({'rrid': 'CVCL_0002', 'sample_type': 'cell line'})['specimen_kind']
    assert group_key('chain', a) == group_key('chain', b)
    assert extract({'rrid': 'CVCL_0001'})['model'].key != extract({'rrid': 'CVCL_0002'})['model'].key


def test_context_columns_split_groups():
    """Same histology, different organ: two groups."""
    lung = extract({'cancer_type': 'Squamous cell carcinoma', 'primary_site': 'Lung'})['cancer_type']
    head = extract({'cancer_type': 'Squamous cell carcinoma', 'primary_site': 'Head and neck'})['cancer_type']
    assert lung.key != head.key


# ── cancer type ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize('columns', [
    {'cancer_type': 'Pancreas Adenocarcinoma'},
    {'cancer_type': 'Pancreatic Adenocarcinoma'},
    {'diagnosis_tcga_code': 'PAAD'},
])
def test_spellings_of_one_type_resolve_alike(resolver, columns):
    assert code_of(resolver.resolve(columns)['cancer_type']) == 'PAAD'


def test_value_is_the_most_specific_node_the_evidence_supports(resolver):
    record = cancer(resolver, cancer_type='Lung', cancer_subtype='Lung adenocarcinoma')
    assert code_of(record) == 'LUAD'
    assert record['value']['path'] == ['LUNG', 'NSCLC', 'LUAD']
    assert code_of(cancer(resolver, cancer_type='Lung')) == 'LUNG'


def test_disagreeing_columns_are_conflicting_not_settled(resolver):
    record = cancer(resolver, cancer_type='Lung', cancer_subtype='Breast carcinoma')
    assert record['value'] is None
    assert record['absence_reason'] == 'conflicting'
    assert {e['column'] for e in record['evidence']} == {'cancer_type', 'cancer_subtype'}


def test_former_codes_match_only_in_a_code_column():
    # oncotree_2025_10_03 listed BLOOD as a former code of MYELOID; "blood" in a
    # lineage column is a word, not that code.
    nodes = [dict(node) for node in oncotree().nodes.values()]
    for node in nodes:
        if node['code'] == 'MYELOID':
            node['history'] = ['BLOOD']
    with_history = Resolver(OncoTree('with_history', nodes), seed_rules())
    assert with_history.resolve({'lineage': 'blood'})['tissue']['value'] is None
    assert code_of(with_history.resolve({'oncotree_code': 'BLOOD'})['cancer_type']) == 'MYELOID'


def test_identifier_and_text_on_one_path_agree(resolver):
    record = cancer(resolver, cellosaurus_ncit_id='C3512', cancer_type='Lung')
    assert code_of(record) == 'LUAD'
    assert record['source'] == 'id_lookup' and record['confidence'] == 'high'


def test_glioblastoma_without_idh_status_stays_on_the_legacy_parent(resolver):
    for columns in ({'cellosaurus_ncit_id': 'C3058'}, {'cancer_type': 'Glioblastoma'},
                    {'cancer_type': 'Glioblastoma Multiforme'}, {'diagnosis_tcga_code': 'GBM'}):
        record = resolver.resolve(columns)['cancer_type']
        assert code_of(record) == 'ADIFG', columns
        assert record['value']['legacy_label'] == 'GBM', columns


def test_stated_idh_status_upgrades_a_legacy_glioblastoma(resolver):
    wildtype = cancer(resolver, cancer_type='Glioblastoma', idh_status='IDH-wildtype')
    mutant = cancer(resolver, cancer_type='GBM', idh_status='IDH mutant')
    assert code_of(wildtype) == 'GB' and wildtype['value']['legacy_label'] == 'GBM'
    assert code_of(mutant) == 'ASTR' and mutant['value']['legacy_label'] == 'GBM'
    assert code_of(cancer(resolver, cancer_type='Glioblastoma, IDH-wildtype')) == 'GB'


def test_plain_astrocytoma_is_not_idh_mutant(resolver):
    assert code_of(cancer(resolver, cellosaurus_ncit_id='C60781')) == 'DIFG'


def test_tcga_codes_are_read_through_the_crosswalk(resolver):
    assert code_of(cancer(resolver, diagnosis_tcga_code='TGCT')) == 'TESTIS'
    assert code_of(cancer(resolver, diagnosis_tcga_code='LIHC')) == 'HCC'
    misc = cancer(resolver, diagnosis_tcga_code='MISC')
    assert misc['value'] is None and misc['absence_reason'] == 'unmappable'


def test_a_main_type_label_is_not_a_node(resolver):
    """OncoTree's main type "Leukemia" is on myeloid nodes only; the word is not."""
    assert cancer(resolver, primary_disease='Leukemia')['absence_reason'] == 'unmappable'


def test_histology_without_an_organ_is_unmappable(resolver):
    assert cancer(resolver, cancer_type='Adenocarcinoma')['absence_reason'] == 'unmappable'


def test_context_alone_is_missing_not_unmappable(resolver):
    assert cancer(resolver, primary_site='Lung')['absence_reason'] == 'missing'
    assert cancer(resolver)['absence_reason'] == 'missing'


def test_records_carry_their_provenance(resolver):
    record = cancer(resolver, cancer_type='Pancreas Adenocarcinoma')
    assert record['source'] == 'synonym' and record['confidence'] == 'medium'
    assert record['rule'].startswith('synonyms.cancer_type:pancreas adenocarcinoma@')
    assert record['vocab_version'] == RELEASE
    assert record['criteria_version'] == seed_rules().criteria_version
    assert record['review_status'] == 'unreviewed'
    assert record['evidence'] == [{'column': 'cancer_type', 'raw_value': 'Pancreas Adenocarcinoma'}]
    exact = cancer(resolver, cancer_type='Lung Adenocarcinoma')
    assert exact['source'] == 'synonym' and exact['confidence'] == 'high'


def test_tissue_follows_the_cancer_type(resolver):
    assert resolver.resolve({'cancer_type': 'Lung Adenocarcinoma'})['tissue']['value'] == 'LUNG'
    assert resolver.resolve({'primary_tumor_site': 'Esophagus'})['tissue']['value'] == 'STOMACH'


# ── specimen ────────────────────────────────────────────────────────────────

def test_a_model_identity_makes_a_cell_line_and_keeps_its_name(resolver):
    out = resolver.resolve({'rrid': 'CVCL_1045', 'depmap_id': 'ACH-000956',
                            'cell_line_name': '22Rv1', 'sample_type': 'cell line'})
    assert out['specimen_kind']['value'] == 'cell_line'
    assert out['model']['value'] == {'name': '22Rv1', 'cellosaurus_id': 'CVCL_1045',
                                     'depmap_id': 'ACH-000956', 'other_ids': {}}
    assert out['overall_survival']['absence_reason'] == 'not_applicable'


def test_a_stated_form_refines_a_model_but_never_makes_tissue_a_model(resolver):
    def kind(**columns):
        return resolver.resolve(columns)['specimen_kind']
    assert kind(sample_type='Patient-derived model', growth_pattern='3D Organoid')['value'] == 'organoid'
    assert kind(sample_type='Patient-derived model', growth_pattern='3D Spheroid')['value'] == \
        'patient_derived_other'
    # HCMI writes the case's model growth pattern on its tumour samples too.
    assert kind(sample_type='Tumor', growth_pattern='3D Organoid')['value'] == 'tumor_tissue'
    assert kind(sample_type='Patient-derived model',
                growth_pattern='2D Cell Line | 3D Spheroid')['absence_reason'] == 'conflicting'


def test_patient_tissue_has_no_model(resolver):
    assert resolver.resolve({'sample_type': 'Tumor'})['model']['absence_reason'] == 'not_applicable'
    assert resolver.resolve({'sample_type': 'Urine'})['model']['absence_reason'] == 'not_applicable'


def test_plain_blood_is_the_normal_only_for_a_solid_cancer(resolver):
    # CUGA: peripheral-blood DNA as the germline control of a urothelial carcinoma.
    out = resolver.resolve({'sample_type': 'Blood', 'cancer_type': 'Urothelial carcinoma'})
    assert out['specimen_kind']['value'] == 'normal_tissue'
    assert out['specimen_kind']['rule'].startswith('by_cancer_tissue.specimen_kind:blood@')
    assert out['specimen_site']['value'] == 'blood'
    # A haematological cancer's blood may be the tumour; an unknown cancer's too.
    leukaemia = resolver.resolve({'sample_type': 'Blood', 'cancer_type': 'Acute Myeloid Leukemia'})
    assert leukaemia['specimen_kind']['absence_reason'] == 'unmappable'
    assert resolver.resolve({'sample_type': 'Blood'})['specimen_kind']['absence_reason'] == 'unmappable'
    # Stated tumour blood is unaffected.
    assert resolver.resolve({'sample_type': 'Primary Blood Derived Cancer - Peripheral Blood',
                             'cancer_type': 'Acute Myeloid Leukemia'})['specimen_kind']['value'] == 'tumor_tissue'


def test_a_fluid_is_a_biofluid_and_its_own_site(resolver):
    out = resolver.resolve({'sample_type': 'Urine', 'cancer_type': 'Urothelial carcinoma'})
    assert out['specimen_kind']['value'] == 'biofluid'
    assert out['specimen_site']['value'] == 'urine'
    # A cell line grown from a fluid stays a cell line; the fluid is its site.
    line = resolver.resolve({'rrid': 'CVCL_1430', 'sample_type': 'cell line',
                             'sample_collection_site': 'pleural_effusion'})
    assert line['specimen_kind']['value'] == 'cell_line'
    assert line['specimen_site']['value'] == 'pleural_effusion'
    assert resolver.resolve({'biopsy_site': 'Pleural fluid'})['specimen_site']['value'] == 'pleural_effusion'
    assert resolver.resolve({'sample_collection_site': 'ascites'})['specimen_site']['value'] == 'ascites'


# ── disease state ───────────────────────────────────────────────────────────

def test_disease_state(resolver):
    def state(**columns):
        return resolver.resolve(columns)['disease_state']
    assert state(sample_type='Metastasis')['value'] == 'metastatic'
    assert state(tm_sample_type_original='R1')['value'] == 'recurrent'
    assert state(tumor_status='Metastatic | Primary')['absence_reason'] == 'conflicting'
    assert state(primary_or_metastasis='Primary', sample_type='Metastasis')['absence_reason'] == 'conflicting'
    # "Tumor" says nothing about disease state: missing, not unmappable.
    assert state(sample_type='Tumor')['absence_reason'] == 'missing'
    assert state(tumor_status='Synchronous')['absence_reason'] == 'unmappable'


def test_a_second_separate_cancer_is_its_own_disease_state(resolver):
    # HCMI writes GDC's "Additional Primary" for a new, unrelated primary tumour.
    for raw in ('Additional Primary', 'Additional - New Primary', 'Second malignancy'):
        assert resolver.resolve({'tumor_status': raw})['disease_state']['value'] == 'second_malignancy'


@pytest.mark.parametrize('name, state', [
    ('TCGA-3B-A9HI-01A-11D-A810-36', 'primary'),
    ('TCGA-02-2483-01A-01D-1494-08_MN_10A-01D-1494', 'primary'),  # tumour first, its normal after
    ('TCGA-AB-1234-02A', 'recurrent'),
    ('TCGA-AB-1234-03A', 'primary'),
    ('TCGA-AB-1234-05A', 'second_malignancy'),
    ('TCGA-AB-1234-06B', 'metastatic'),
    ('tcga-ab-1234-11a', 'non_malignant'),
])
def test_a_tcga_barcode_states_the_disease_state(resolver, name, state):
    record = resolver.resolve(sample_columns({'metadata': {}}, name=name))['disease_state']
    assert (record['value'], record['confidence'], record['source']) == (state, 'high', 'id_lookup')


def test_a_tcga_barcode_is_read_from_a_barcode_column_and_keys_groups_by_its_digits():
    def key(name, **metadata):
        return group_key('c', extract(sample_columns({'metadata': metadata}, name=name))['disease_state'])
    assert key('S1', original_sample_name='TCGA-AB-1234-06A') == key('S2', provider_sample_name='TCGA-CD-5678-06B')
    assert key('TCGA-AB-1234-01A') != key('TCGA-AB-1234-06A')
    # Cell lines (50), xenografts (60) and names that only look alike say nothing.
    assert sample_columns({'metadata': {}}, name='TCGA-AB-1234-50A').get('tcga_barcode_sample_type') == '50'
    assert sample_columns({'metadata': {}}, name='TARGET-10-PAKHZT-03A') == {}
    assert sample_columns({'metadata': {}}, name='MYTCGA-AB-1234-01A') == {}


def test_a_tcga_barcode_disagreeing_with_the_sheet_is_conflicting(resolver):
    columns = sample_columns({'metadata': {'sample_type': 'Primary Tumor'}}, name='TCGA-AB-1234-06A')
    assert resolver.resolve(columns)['disease_state']['absence_reason'] == 'conflicting'
    unknown = resolver.resolve(sample_columns({'metadata': {}}, name='TCGA-AB-1234-50A'))['disease_state']
    assert unknown['value'] is None


# ── species, sex, age, survival ─────────────────────────────────────────────

def test_species_from_the_build_unless_the_sheet_says_otherwise(resolver):
    assert resolver.resolve({'reference_build': 'mm10'})['species']['value'] == \
        {'taxon_id': 10090, 'name': 'Mus musculus'}
    stated = resolver.resolve({'reference_build': 'mm10', 'species': 'Homo sapiens'})['species']
    assert stated['value']['taxon_id'] == 9606


def test_sex(resolver):
    assert resolver.resolve({'patient_sex': 'female'})['sex']['value'] == 'female'
    # "Male" is mapped to a term, so it is a synonym, not a column read.
    assert resolver.resolve({'sex': 'Male'})['sex']['source'] == 'synonym'
    assert resolver.resolve({'sex': 'Male', 'patient_sex': 'female'})['sex']['absence_reason'] == \
        'conflicting'


def test_age_and_the_pediatric_flag(resolver):
    teen = resolver.resolve({'age': '16'})
    assert teen['age']['value'] == {'years': 16.0, 'source_group': None}
    assert teen['pediatric']['value'] is True
    adult = resolver.resolve({'age': 'Adult'})
    assert adult['age']['value'] == {'years': None, 'source_group': 'Adult'}
    assert adult['pediatric']['value'] is False
    assert resolver.resolve({'age_group': 'Pediatrics'})['pediatric']['value'] is True
    assert resolver.resolve({'age_group': 'AYA'})['pediatric']['value'] is None
    # A stated age decides, whatever the group label says.
    assert resolver.resolve({'age': '36', 'age_group': 'AYA'})['pediatric']['value'] is False


def test_age_is_a_column_read_and_a_mapped_group_label_is_a_synonym(resolver):
    out = resolver.resolve({'age': '81', 'age_group': 'Adults'})
    assert (out['age']['source'], out['age']['confidence']) == ('column', 'high')
    assert out['age']['rule'] == ['column:age', 'column:age_group']
    # The flag from a stated age is a threshold on the column; from a label it is a synonym.
    assert out['pediatric']['source'] == 'column'
    labelled = resolver.resolve({'age_group': 'Pediatrics'})
    assert labelled['age']['source'] == 'column'
    assert (labelled['pediatric']['source'], labelled['pediatric']['confidence']) == ('synonym', 'medium')
    assert labelled['pediatric']['rule'].startswith('synonyms.pediatric:pediatrics@')


def test_overall_survival(resolver):
    def os_(**columns):
        return resolver.resolve(columns)['overall_survival']
    assert os_(days_to_death='480', days_to_last_follow_up='12')['value'] == {'days': 480.0, 'event': True}
    assert os_(days_to_last_follow_up='31')['value'] == {'days': 31.0, 'event': False}
    assert os_(vital_status='Dead')['absence_reason'] == 'unmappable'
    # HCMI: dead, with only a last follow-up. That is not the date of death.
    assert os_(vital_status='Dead', days_to_last_followup='400')['absence_reason'] == 'unmappable'
    assert os_(vital_status='Alive', days_to_death='100')['absence_reason'] == 'conflicting'
    assert os_()['absence_reason'] == 'missing'
    record = os_(days_to_last_followup='1189', vital_status='Alive')
    assert (record['source'], record['confidence']) == ('column', 'high')
    assert record['rule'][0] == 'column:days_to_last_followup'
    assert record['rule'][1].startswith('synonyms.vital_status:alive@')


# ── sequencing assay ────────────────────────────────────────────────────────

ASSAY = ('assay_strategy', 'assay_analyte', 'assay_resolution', 'assay_read_type')


def assay(resolver, sample):
    out = resolver.resolve(sample_columns(sample))
    return {part: out[part]['value'] or out[part]['absence_reason'] for part in ASSAY}


SITE = {'assay_strategy': 'wgs', 'assay_analyte': 'genomic_dna', 'assay_resolution': 'bulk'}


def test_an_unstated_assay_part_takes_the_value_every_sample_has(resolver):
    # Nothing stated, no tool recorded: an aggregation from before the tool was
    # recorded, all of them AmpliconArchitect runs, so short reads.
    out = resolver.resolve(sample_columns({'metadata': {}, 'Cancer_type': 'Lung'}))
    assert assay(resolver, {'metadata': {}, 'Cancer_type': 'Lung'}) == {**SITE, 'assay_read_type': 'short_read'}
    assert out['assay_read_type']['rule'] == 'site_assay.no_tool_recorded'
    record = out['assay_analyte']
    assert (record['source'], record['confidence'], record['rule']) == (
        'site_default', 'high', 'site_assay.assay_analyte')
    # Rodriguez-Fos 2023's columns: one cell states a strategy and a read type.
    stated = resolver.resolve(sample_columns({'metadata': {'library_strategy': 'WGS',
                                                           'technology': 'Short-read WGS (tumor/normal)'}}))
    assert stated['assay_strategy']['source'] == 'synonym'
    assert stated['assay_analyte']['source'] == 'site_default'
    assert stated['assay_read_type']['value'] == 'short_read'


def test_a_stated_assay_part_beats_the_site_value(resolver):
    assert assay(resolver, {'metadata': {'assay': 'scWGS'}})['assay_resolution'] == 'single_cell'
    assert assay(resolver, {'metadata': {'library_strategy': 'WXS'}})['assay_strategy'] == 'wes'
    assert assay(resolver, {'metadata': {}, 'Sample_type': 'cfDNA'})['assay_analyte'] == 'cell_free_dna'


def test_words_that_name_no_assay_part_leave_the_site_value(resolver):
    # SAVANA's and Valle-Inclan's columns: the platform names no analyte or resolution.
    parts = assay(resolver, {'metadata': {'library_strategy': 'WGS', 'instrument_model': 'PromethION',
                                          'sequencing_platform': 'OXFORD_NANOPORE'}})
    assert parts == {**SITE, 'assay_read_type': 'long_read'}
    # SRA's AMPLICON strategy names nothing; read type comes from the tool, not from it.
    parts = assay(resolver, {'metadata': {'library_strategy': 'AMPLICON'},
                             'Reconstruction tool': 'AmpliconArchitect'})
    assert parts == {**SITE, 'assay_read_type': 'short_read'}


def test_assay_values_that_disagree_stay_conflicting(resolver):
    parts = assay(resolver, {'metadata': {'library_strategy': 'WGS', 'assay': 'WXS'}})
    assert parts['assay_strategy'] == 'conflicting'


def test_the_reconstruction_tool_states_the_read_type(resolver):
    coral = resolver.resolve(sample_columns({'metadata': {}, 'Reconstruction tool': 'CoRAL'}))
    record = coral['assay_read_type']
    assert (record['value'], record['source'], record['rule']) == ('long_read', 'id_lookup',
                                                                    'reconstruction_tool')
    assert coral['assay_strategy']['source'] == 'site_default'
    assert assay(resolver, {'metadata': {}, 'Reconstruction tool': 'AmpliconArchitect'})[
        'assay_read_type'] == 'short_read'
    # The aggregator's placeholder is no tool: short reads, as for an aggregation
    # that predates the tool.
    placeholder = resolver.resolve(sample_columns({'metadata': {}, 'Reconstruction tool': 'Not Provided'}))
    assert (placeholder['assay_read_type']['value'], placeholder['assay_read_type']['rule']) == (
        'short_read', 'site_assay.no_tool_recorded')
    # A sheet that disagrees with the tool is a conflict, not a tie-break.
    assert assay(resolver, {'metadata': {'platform': 'ILLUMINA'}, 'Reconstruction tool': 'CoRAL'})[
        'assay_read_type'] == 'conflicting'


def test_mesothelioma_takes_its_node_from_the_stated_primary_site(resolver):
    hmf = {'cancer_type': 'Mesothelium', 'cancer_subtype': 'Mesothelioma',
           'tumor_type': 'Malignant mesothelioma'}
    assert code_of(cancer(resolver, **hmf, primary_sublocation='Pleura')) == 'PLMESO'
    assert code_of(cancer(resolver, **hmf, primary_tumor_site='Peritoneum')) == 'PEMESO'
    # No primary site, or only where a metastasis was biopsied: mesothelioma,
    # site not stated (AR:MESO), never the biopsy site's node.
    assert code_of(cancer(resolver, **hmf)) == 'AR:MESO'
    assert code_of(cancer(resolver, **hmf, biopsy_site='Pleura')) == 'AR:MESO'
    assert code_of(cancer(resolver, cancer_type='Mesothelioma', lineage='lung')) == 'AR:MESO'
    # A stated site-specific node refines "site not stated"; it does not conflict.
    assert code_of(cancer(resolver, cancer_type='Mesothelioma', lineage='lung',
                          oncotree_code='PLEMESO')) == 'PLEMESO'
    assert code_of(cancer(resolver, **hmf, oncotree_code='PEMESO')) == 'PEMESO'
    # Anything else beside it still conflicts.
    assert cancer(resolver, **hmf, oncotree_code='LUAD')['absence_reason'] == 'conflicting'


def test_urothelial_carcinoma_takes_its_node_from_the_stated_primary_site(resolver):
    # CUGA writes the site in tumor_site, HMF in primary_sublocation.
    assert code_of(cancer(resolver, cancer_type='Urothelial carcinoma', tumor_site='Bladder')) == 'BLCA'
    assert code_of(cancer(resolver, cancer_type='Urothelial carcinoma', tumor_site='Pelvis')) == 'UTUC'
    assert code_of(cancer(resolver, cancer_type='Urothelial carcinoma', tumor_site='Ureter')) == 'UTUC'
    hmf = {'cancer_type': 'Urothelial tract', 'cancer_subtype': 'Urothelial carcinoma, other'}
    assert code_of(cancer(resolver, **hmf, primary_sublocation='Pyelum')) == 'UTUC'
    assert code_of(cancer(resolver, **hmf, primary_sublocation='Urethra')) == 'UCU'
    # No site, or two that name different nodes: the tissue-level node, as before.
    assert code_of(cancer(resolver, cancer_type='Urothelial carcinoma')) == 'BLADDER'
    assert code_of(cancer(resolver, **hmf, primary_sublocation='Pyelum and Urethra')) == 'BLADDER'
    # Where a metastasis was biopsied is not the primary site.
    assert code_of(cancer(resolver, cancer_type='Urothelial carcinoma', biopsy_site='Ureter')) == 'BLADDER'


def test_progression_is_read_as_recurrent_or_progressive(resolver):
    for raw in ('Progressive', 'Progression', 'Relapse'):
        assert resolver.resolve({'tumor_status': raw})['disease_state']['value'] == 'recurrent'


def test_cup_as_a_primary_site_states_no_tissue(resolver):
    tissue = resolver.resolve({'primary_sublocation': 'CUP'})['tissue']
    assert tissue['value'] is None and tissue['absence_reason'] == 'unmappable'
    assert resolver.resolve({'primary_sublocation': 'Cervix'})['tissue']['value'] == 'CERVIX'


def test_hmf_primary_sublocations_name_their_tissue(resolver):
    # HMF primary_sublocation values that name an organ but no OncoTree name.
    for raw, tissue in (('Rectum', 'BOWEL'), ('Colon sigmoideum', 'BOWEL'), ('Duodenum', 'BOWEL'),
                        ('Pyelum', 'BLADDER'), ('Urachus', 'BLADDER'), ('Salivary gland', 'HEAD_NECK'),
                        ('Larynx', 'HEAD_NECK'), ('Nasal cavity and paranasal sinus', 'HEAD_NECK'),
                        ('Choroid plexus', 'BRAIN')):
        assert resolver.resolve({'primary_sublocation': raw})['tissue']['value'] == tissue, raw
    # Perianal is anal canal or perianal skin; it is left unmapped on purpose.
    assert resolver.resolve({'primary_sublocation': 'Perianal'})['tissue']['value'] is None


def test_uterus_with_a_stated_cervix_is_the_cervix(resolver):
    # HMF files cervical cancers as location Uterus, sub-location Cervix; the
    # curated label beside it then agrees instead of conflicting.
    out = resolver.resolve({'cancer_type': 'Uterus', 'primary_sublocation': 'Cervix',
                            'cancer_subtype': 'Cervical carcinoma'})
    assert out['cancer_type']['value'] is not None
    assert out['tissue']['value'] == 'CERVIX'
    # Without a stated cervix, Uterus is still Uterus: the rule refines, it does not erase.
    assert code_of(cancer(resolver, cancer_type='Uterus')) == 'UTERUS'
    assert code_of(cancer(resolver, cancer_type='Uterus', primary_sublocation='Endometrium')) == 'UTERUS'


def _decision(value, **extra):
    return dict({'_id': 1, 'value': value, 'basis': 'publication', 'decided_by': 'pytest',
                 'decided_at': '2026-12-04', 'note': 'curated label', 'action': 'correct'}, **extra)


def test_a_human_decision_outranks_disagreeing_text(resolver):
    # HMF000823's shape: recorded primary head and neck, curated label breast.
    columns = {'cancer_type': 'Head and neck', 'cancer_subtype': 'Breast carcinoma'}
    assert cancer(resolver, **columns)['absence_reason'] == 'conflicting'
    out = resolver.resolve(columns, {'cancer_type': _decision('BREAST')})
    assert out['cancer_type']['value']['code'] == 'BREAST'
    assert out['cancer_type']['source'] == 'human'
    assert out['cancer_type']['review_status'] == 'corrected'
    assert out['cancer_type']['rule'] == 'decision:publication'
    assert out['cancer_type']['decision']['decided_by'] == 'pytest'
    # The evidence the decision was made against stays on the record.
    assert {e['raw_value'] for e in out['cancer_type']['evidence']} == {'Head and neck', 'Breast carcinoma'}
    # Tissue follows the decided cancer type, as it follows a resolved one.
    assert out['tissue']['value'] == 'BREAST' and out['tissue']['source'] == 'human'


def test_a_decision_naming_no_code_of_the_release_does_not_apply(resolver):
    columns = {'cancer_type': 'Lung Adenocarcinoma'}
    out = resolver.resolve(columns, {'cancer_type': _decision('NOT_A_CODE')})
    assert code_of(out['cancer_type']) == 'LUAD'
    assert out['cancer_type']['source'] != 'human'
    assert 'NOT_A_CODE' in out['cancer_type']['decision_error']


def test_a_disease_state_decision_outranks_the_sheet(resolver):
    # HCMI's shape: the sheet says metastatic, GDC's sample type says recurrent.
    columns = {'tumor_status': 'Metastatic'}
    assert resolver.resolve(columns)['disease_state']['value'] == 'metastatic'
    out = resolver.resolve(columns, {'disease_state': _decision('recurrent')})
    assert out['disease_state']['value'] == 'recurrent'
    assert out['disease_state']['source'] == 'human'
    assert out['disease_state']['confidence'] is None
    assert {e['raw_value'] for e in out['disease_state']['evidence']} == {'Metastatic'}
    # Deciding one field leaves the others to their evidence.
    assert out['cancer_type'] == resolver.resolve(columns)['cancer_type']


def test_a_decision_naming_no_disease_state_does_not_apply(resolver):
    out = resolver.resolve({'tumor_status': 'Primary'}, {'disease_state': _decision('relapsed')})
    assert out['disease_state']['value'] == 'primary'
    assert 'relapsed' in out['disease_state']['decision_error']
    # A cancer-type code is not a disease state, nor the reverse.
    out = resolver.resolve({'cancer_type': 'Lung Adenocarcinoma'}, {'cancer_type': _decision('primary')})
    assert code_of(out['cancer_type']) == 'LUAD' and out['cancer_type']['decision_error']


def test_an_analyte_decision_replaces_the_site_value(resolver):
    # A name-only sample of DNA isolated from exosomes: the site value says
    # genomic DNA until someone who knows the study decides otherwise.
    assert resolver.resolve({})['assay_analyte']['value'] == 'genomic_dna'
    out = resolver.resolve({}, {'assay_analyte': _decision('cell_free_dna')})
    assert (out['assay_analyte']['value'], out['assay_analyte']['source']) == ('cell_free_dna', 'human')
    assert out['assay_strategy']['source'] == 'site_default'
    bad = resolver.resolve({}, {'assay_analyte': _decision('plasma')})
    assert bad['assay_analyte']['value'] == 'genomic_dna' and 'plasma' in bad['assay_analyte']['decision_error']
    # Only the analyte is decidable among the assay parts.
    out = resolver.resolve({}, {'assay_strategy': _decision('wes')})
    assert out['assay_strategy']['value'] == 'wgs'


def test_vesicle_dna_is_cell_free_dna(resolver):
    # DNA isolated from exosomes or microvesicles is a kind of cell-free DNA,
    # not a value of its own.
    assert assay(resolver, {'metadata': {'analyte': 'Exosomal DNA'}})['assay_analyte'] == 'cell_free_dna'
    assert assay(resolver, {'metadata': {}, 'Sample_type': 'ccfDNA'})['assay_analyte'] == 'cell_free_dna'


def test_a_decision_that_states_its_confidence_ranks_as_that_confidence(resolver):
    from caper.harmonize.indexing import HUMAN_RANK, flat_values

    columns = {'cancer_type': 'Lung Adenocarcinoma', 'sex': 'female'}
    plain = resolver.resolve(columns, {'disease_state': _decision('primary')})
    assert flat_values(plain, resolver.rules)['min_confidence_rank'] > 2
    medium = resolver.resolve(columns, {'disease_state': _decision('primary', confidence='medium')})
    assert medium['disease_state']['value'] == 'primary'
    assert medium['disease_state']['source'] == 'human'
    assert medium['disease_state']['confidence'] == 'medium'
    assert flat_values(medium, resolver.rules)['min_confidence_rank'] == 2
    assert HUMAN_RANK > 3
    unknown = resolver.resolve(columns, {'disease_state': _decision('primary', confidence='sure')})
    assert unknown['disease_state']['decision_error']


def test_qualified_rules_are_checked():
    problems = RuleSet({
        'by_tissue': {'cancer_type': {'Mesothelioma': {'PLEURA': 'NOPE', 'PLMESO': 'PLMESO'}}},
        'by_cancer_tissue': {'specimen_kind': {'Blood': {'solid': 'plasma', 'liquid': 'biofluid'}}},
    }).check_against(oncotree())
    assert len(problems) == 4, problems
    # ``otherwise`` is not a tissue, but its code is checked like any other.
    problems = RuleSet({
        'by_tissue': {'cancer_type': {'Uterus': {'CERVIX': 'CERVIX', 'otherwise': 'NOPE'}}},
    }).check_against(oncotree())
    assert len(problems) == 1 and 'NOPE' in problems[0], problems


def test_enumerated_synonyms_must_name_a_value_of_their_enumeration():
    problems = RuleSet({'synonyms': {'assay_strategy': {'RNA-Seq': 'rna_seq'},
                                     'specimen_kind': {'Tumor': 'tumor_tissue'}}}
                       ).check_against(oncotree())
    assert len(problems) == 1 and 'rna_seq' in problems[0]


# ── purity ──────────────────────────────────────────────────────────────────

def test_resolving_is_pure(resolver):
    columns = {'cancer_type': 'Glioblastoma', 'cellosaurus_ncit_id': 'C3058', 'sample_type': 'cell line'}
    before = dict(columns)
    assert resolver.resolve(columns) == resolver.resolve(columns)
    assert columns == before


# ── the baseline script's reading of the API ────────────────────────────────

def test_baseline_reads_metadata_whether_on_the_first_row_or_on_every_row():
    from harmonization_baseline import samples_from_rows
    first_only = [
        {'Sample_name': 'S1', 'run': 'r', 'Cancer_type': 'Lung', 'extra_metadata_from_csv': {'sex': 'male'}},
        {'Sample_name': 'S1', 'run': 'r', 'Cancer_type': 'Lung'},
    ]
    every = [dict(row, extra_metadata_from_csv={'sex': 'male'}) for row in first_only]
    expected = {'S1': {'run': 'r', 'Cancer_type': 'Lung', 'metadata': {'sex': 'male'}}}
    assert samples_from_rows(first_only) == expected
    assert samples_from_rows(every) == expected


def test_baseline_keeps_the_reconstruction_tool():
    from harmonization_baseline import samples_from_rows
    # The site stores the aggregator's "Reconstruction tool" as Reconstruction_tool.
    rows = [{'Sample_name': 'S1', 'run': 'r', 'Reconstruction_tool': 'CoRAL'}]
    sample = samples_from_rows(rows)['S1']
    assert sample['Reconstruction_tool'] == 'CoRAL'
    assert sample_columns(sample)['reconstruction_tool'] == 'CoRAL'


# ── values that name no organ ───────────────────────────────────────────────

@pytest.mark.parametrize('columns', [
    {'cancer_type': 'Squamous cell carcinoma'},
    {'cancer_type': 'Neuroendocrine tumor'},
    {'cancer_type': 'Sarcoma'},
    {'tumor_type': 'Undifferentiated sarcoma'},
])
def test_a_histology_that_names_no_organ_is_not_filed_under_one(resolver, columns):
    """OncoTree's NOS histologies sit under Cancer of Unknown Primary, and Sarcoma, NOS
    under Soft Tissue: a label that says neither is unmappable, not a guess."""
    assert cancer(resolver, **columns)['absence_reason'] == 'unmappable'


def test_an_oncotree_code_column_settles_an_organless_label(resolver):
    """The way such samples get a value: their sheet gains an oncotree_code column."""
    record = cancer(resolver, cancer_type='Squamous cell carcinoma', oncotree_code='LUSC')
    assert code_of(record) == 'LUSC' and record['source'] == 'id_lookup'


def test_a_pleomorphic_subtype_makes_an_undifferentiated_sarcoma_ups(resolver):
    record = cancer(resolver, cancer_type='Bone/Soft tissue', cancer_subtype='Sarcoma various',
                    tumor_type='Undifferentiated sarcoma', tumor_subtype='Pleomorphic sarcoma')
    assert code_of(record) == 'MFH'


@pytest.mark.parametrize('sample_type', ['Primary', 'Recurrent', 'Metastatic tumor biopsy'])
def test_tumour_sample_types(resolver, sample_type):
    assert resolver.resolve({'sample_type': sample_type})['specimen_kind']['value'] == 'tumor_tissue'


def test_plain_tissue_is_not_assumed_to_be_tumour(resolver):
    assert resolver.resolve({'sample_type': 'Tissue'})['specimen_kind']['absence_reason'] == 'unmappable'
    assert resolver.resolve({'sample_type': 'Tumor tissue'})['specimen_kind']['value'] == 'tumor_tissue'


def test_mesothelioma_without_a_site_has_mesothelium_as_its_tissue(resolver):
    record = resolver.resolve({'cancer_type': 'Mesothelium', 'tumor_type': 'Malignant mesothelioma'})
    assert code_of(record['cancer_type']) == 'AR:MESO'
    assert record['cancer_type']['value']['tissue'] == 'Mesothelium'
    assert record['tissue']['value'] == 'AR:MESOTHELIUM'


@pytest.mark.parametrize('label, code', [
    ('Breast/BM', 'BREAST'), ('Lung/BM', 'LUNG'), ('Colon/BM', 'BOWEL'),
    ('Kidney/BM', 'KIDNEY'), ('Melanoma/BM', 'MEL'), ('CNS', 'BRAIN'),
    ('Bone neoplasm, epithelioid', 'BONE'), ('Skin Squamous cell carcinoma', 'CSCC'),
])
def test_labels_added_2026_12_05(resolver, label, code):
    """Turner 2017's 'Organ/BM' is a brain metastasis of that organ's cancer."""
    assert code_of(cancer(resolver, cancer_type=label)) == code


def test_a_cohort_group_label_is_context_not_a_type(resolver):
    """SAVANA files chondrosarcomas under the group "Osteosarcoma"."""
    assert code_of(cancer(resolver, cancer_type='Chondrosarcoma',
                          cancer_type_group='Osteosarcoma')) == 'CHS'


# ── reviewed sample identities ──────────────────────────────────────────────

def _identity_resolver(*rows):
    base = dict(seed_rules().document)
    base['sample_identities'] = list(rows)
    return Resolver(oncotree(), RuleSet(base))


def _identity(name, **fields):
    row = {'sample_name': name, 'cellosaurus_id': '', 'line_name': '', 'specimen_kind': '',
           'oncotree_code': '', 'disease_state': '', 'sex': '', 'confidence': 'high', 'source': 'test'}
    row.update(fields)
    return row


def test_a_named_sample_takes_its_reviewed_identity():
    resolver = _identity_resolver(_identity('PC3DM_mono', cellosaurus_id='CVCL_0035', line_name='PC-3',
                                            specimen_kind='cell_line', oncotree_code='PRAD',
                                            disease_state='metastatic', sex='male'))
    columns = sample_columns({'metadata': {}}, None, 'PC3DM_mono', resolver.rules.sample_identities)
    out = resolver.resolve(columns)
    assert code_of(out['cancer_type']) == 'PRAD'
    assert out['tissue']['value'] == 'PROSTATE'
    assert out['specimen_kind']['value'] == 'cell_line'
    assert out['disease_state']['value'] == 'metastatic'
    assert out['sex']['value'] == 'male'
    assert out['model']['value']['cellosaurus_id'] == 'CVCL_0035'
    assert out['model']['value']['name'] == 'PC-3'
    # The value records the identity row it came from.
    assert out['cancer_type']['rule'].startswith('sample_identities:pc3dm mono@')


def test_a_name_the_table_lacks_adds_no_evidence():
    resolver = _identity_resolver(_identity('GBM39', specimen_kind='cell_line'))
    columns = sample_columns({'metadata': {}}, None, 'GBM39_other', resolver.rules.sample_identities)
    assert 'sample_identity' not in columns
    assert resolver.resolve(columns)['specimen_kind']['absence_reason'] == 'missing'


def test_an_identity_keeps_its_confidence_and_the_idh_rule():
    resolver = _identity_resolver(_identity('T001_primary_DNA', oncotree_code='OPHSC', confidence='medium'),
                                  _identity('GBM39', oncotree_code='GB', line_name='GBM39',
                                            specimen_kind='cell_line'))
    ids = resolver.rules.sample_identities
    t = resolver.resolve(sample_columns({'metadata': {}}, None, 'T001_primary_DNA', ids))
    assert code_of(t['cancer_type']) == 'OPHSC' and t['cancer_type']['confidence'] == 'medium'
    # Glioblastoma with no IDH status stated goes where every other one does.
    g = resolver.resolve(sample_columns({'metadata': {}}, None, 'GBM39', ids))
    assert code_of(g['cancer_type']) == 'ADIFG'
    assert g['model']['value'] == {'name': 'GBM39', 'cellosaurus_id': None, 'depmap_id': None, 'other_ids': {}}


def test_an_identity_that_disagrees_with_the_sheet_is_conflicting():
    resolver = _identity_resolver(_identity('SF268', sex='female', specimen_kind='cell_line'))
    columns = sample_columns({'metadata': {'sex': 'Male'}}, None, 'SF268', resolver.rules.sample_identities)
    assert resolver.resolve(columns)['sex']['absence_reason'] == 'conflicting'


def test_identity_rows_are_checked_against_the_release():
    problems = RuleSet({'sample_identities': [
        _identity('a', oncotree_code='NOTACODE'),
        _identity('b', specimen_kind='cell line'),
        _identity('c', cellosaurus_id='CVCL_12'),
        _identity('d'),
    ]}).check_against(oncotree())
    assert any('NOTACODE' in p for p in problems)
    assert any("'cell line'" in p for p in problems)
    assert any('CVCL_12' in p for p in problems)
    assert any('[d]: states nothing' in p for p in problems)


def test_the_identity_table_is_part_of_the_rule_set_version():
    base = dict(seed_rules().document)
    changed = dict(base, sample_identities=base['sample_identities'][:-1])
    assert RuleSet(changed).version != seed_rules().version


def test_an_identity_silent_on_a_field_leaves_it_missing():
    # GBM39's shape: a known line whose patient was treated before resection, so no disease state.
    resolver = _identity_resolver(_identity('GBM39', line_name='GBM39', specimen_kind='cell_line',
                                            oncotree_code='GB'))
    columns = sample_columns({'metadata': {}}, None, 'GBM39', resolver.rules.sample_identities)
    out = resolver.resolve(columns)
    assert out['specimen_kind']['value'] == 'cell_line'
    for field in ('disease_state', 'sex'):
        assert out[field]['absence_reason'] == 'missing', field
        assert out[field]['evidence'] == [], field
    # A non-cancer line has no cancer type to state: it does not apply, rather than missing or unmappable.
    resolver = _identity_resolver(_identity('HEK293T', line_name='HEK293T', specimen_kind='cell_line',
                                            disease_state='non_malignant'))
    columns = sample_columns({'metadata': {}}, None, 'HEK293T', resolver.rules.sample_identities)
    assert resolver.resolve(columns)['cancer_type']['absence_reason'] == 'not_applicable'


def test_a_non_malignant_sample_keeps_a_cancer_type_it_names(resolver):
    # A matched normal carrying its patient's cancer keeps it; one naming nothing has none to name.
    normal = 'TCGA-AB-1234-11A'   # a TCGA normal: the barcode states non_malignant
    out = resolver.resolve(sample_columns({'metadata': {'cancer_type': 'Lung Adenocarcinoma'}}, name=normal))
    assert out['disease_state']['value'] == 'non_malignant'
    assert code_of(out['cancer_type']) == 'LUAD'
    out = resolver.resolve(sample_columns({'metadata': {}}, name=normal))
    assert out['cancer_type']['absence_reason'] == 'not_applicable'
    # Unstated disease state: the cancer type is missing, as before.
    assert resolver.resolve({'sex': 'female'})['cancer_type']['absence_reason'] == 'missing'


def test_a_lineage_label_gives_way_to_a_stated_mesothelioma(resolver):
    # DepMap files its mesothelioma lines under primary_disease "Lung Cancer".
    out = cancer(resolver, primary_disease='Lung Cancer', cancer_type='Mesothelioma', tissue_of_origin='pleura')
    assert code_of(out) == 'PLMESO'
    assert code_of(cancer(resolver, primary_disease='Lung Cancer', cancer_type='Mesothelioma')) == 'AR:MESO'
    # It still disagrees with a cancer outside the nodes it names.
    out = cancer(resolver, primary_disease='Lung Cancer', cancer_type='Breast Invasive Ductal Carcinoma')
    assert out['absence_reason'] == 'conflicting'
    assert code_of(cancer(resolver, primary_disease='Lung Cancer')) == 'LUNG'


def test_a_cellosaurus_pleural_mesothelioma_is_pleural(resolver):
    # DepMap NCI-H28's shape: Cellosaurus names the pleural subtype; DepMap's lineage says lung.
    out = cancer(resolver, cellosaurus_ncit_id='C45663', cancer_type='Mesothelioma',
                 primary_disease='Lung Cancer', lineage='lung')
    assert code_of(out) == 'PLMESO'


# ── standard columns (docs/metadata-sheet-contract.md §2) ───────────────────

@pytest.mark.parametrize('column, written, field, value', [
    ('specimen_kind', 'tumor_tissue', 'specimen_kind', 'tumor_tissue'),
    ('specimen_kind', 'Cell line', 'specimen_kind', 'cell_line'),
    ('specimen_site', 'bone_marrow', 'specimen_site', 'bone_marrow'),
    ('disease_state', 'Metastatic', 'disease_state', 'metastatic'),
    ('assay_strategy', 'wes', 'assay_strategy', 'wes'),
    ('assay_analyte', 'cell_free_dna', 'assay_analyte', 'cell_free_dna'),
    ('assay_resolution', 'single_cell', 'assay_resolution', 'single_cell'),
    ('assay_read_type', 'long_read', 'assay_read_type', 'long_read'),
])
def test_a_standard_column_spelled_as_a_value_is_read_as_it_stands(resolver, column, written, field, value):
    record = resolver.resolve({column: written})[field]
    assert record['value'] == value
    assert (record['source'], record['confidence'], record['rule']) == ('column', 'high', f'column:{column}')


def test_other_wording_in_a_standard_column_goes_through_the_synonyms(resolver):
    record = resolver.resolve({'specimen_kind': 'Tumor'})['specimen_kind']
    assert (record['value'], record['source']) == ('tumor_tissue', 'synonym')
    # An organ in the specimen-site column is a tissue node, as in biopsy_site.
    assert resolver.resolve({'specimen_site': 'Lung'})['specimen_site']['value'] == 'LUNG'


def test_two_values_in_a_standard_column_are_conflicting(resolver):
    assert resolver.resolve({'disease_state': 'primary | metastatic'})['disease_state']['absence_reason'] == 'conflicting'


def test_a_stated_analyte_beats_the_site_value_and_an_unreadable_one_does_not_fall_back(resolver):
    # Before the contract the column was not read, and the site value hid the statement.
    assert resolver.resolve({'assay_analyte': 'cell_free_dna'})['assay_analyte']['value'] == 'cell_free_dna'
    record = resolver.resolve({'assay_analyte': 'plasma'})['assay_analyte']
    assert (record['value'], record['absence_reason']) == (None, 'unmappable')
    # A part's own column is no evidence for another part.
    assert resolver.resolve({'assay_analyte': 'cell_free_dna'})['assay_strategy']['source'] == 'site_default'


def test_column_synonyms_for_sex_and_age(resolver):
    assert resolver.resolve({'biological_sex': 'female'})['sex']['value'] == 'female'
    assert resolver.resolve({'age_in_years': '48'})['age']['value']['years'] == 48
    assert resolver.resolve({'age_years': '7'})['pediatric']['value'] is True


def test_an_age_in_days_is_converted_and_a_column_in_years_wins(resolver):
    record = resolver.resolve({'age_in_days': '6500'})['age']
    assert record['value']['years'] == 17
    assert record['rule'] == 'column:age_in_days/365.25'
    # 17,520 days is 47.97 years; the sheet's own years column stands.
    both = resolver.resolve({'age_in_years': '48', 'age_in_days': '17520'})['age']
    assert both['value']['years'] == 48 and both['absence_reason'] is None


def test_one_letter_sex_abbreviations(resolver):
    assert resolver.resolve({'sex': 'F'})['sex']['value'] == 'female'
    assert resolver.resolve({'patient_sex': 'm'})['sex']['value'] == 'male'


# ── Labels added 2026-12-10 (#708 tail) ─────────────────────────────────────

@pytest.mark.parametrize('columns, code', [
    ({'tumor_type': 'Desmoid type fibromatosis'}, 'DES'),
    ({'tumor_type': 'Myoepithelial carcinoma of soft tissue or bone'}, 'STMYEC'),
    ({'tumor_type': 'Uterine stromal sarcoma'}, 'ESS'),
    ({'tumor_type': 'Epithelioid inflammatory myofibroblastic sarcoma'}, 'IMT'),
    ({'tumor_type': 'Undifferentiated sarcoma', 'tumor_subtype': 'Pleomorphic dermal sarcoma'}, 'MFH'),
    ({'cancer_type': 'Gastroesophageal'}, 'STOMACH'),
    ({'cancer_type': 'Small Intestine Atypical Carcinoid'}, 'SBWDNET'),
    ({'cancer_type': 'IPMN, invasive'}, 'PAAD'),
    ({'cellosaurus_ncit_id': 'C8715'}, 'MRT'),
])
def test_labels_that_name_their_type(resolver, columns, code):
    assert cancer(resolver, **columns)['value']['code'] == code


def test_an_invasive_ipmn_is_not_a_precursor(resolver):
    """IPMN is the precursor node; a carcinoma invasive from one is pancreatic adenocarcinoma."""
    assert cancer(resolver, cancer_type='IPMN, non-invasive')['value']['code'] == 'IPMN'
    assert cancer(resolver, cancer_type='IPMN, invasive')['value']['code'] == 'PAAD'


def test_the_nci60_blood_lines_in_turner_are_identified(resolver):
    from caper.harmonize.normalize import fold
    expected = {'CCRF-CEM': 'TLL', 'MOLT-4': 'TLL', 'K562': 'CML', 'RPMI-8226': 'PCM', 'SR': 'ALCLALKP'}
    for name, code in expected.items():
        row = resolver.rules.identity(fold(name))
        assert row and row['oncotree_code'] == code and row['specimen_kind'] == 'cell_line', name


# ── glioma markers (spec §6.11) ─────────────────────────────────────────────

def markers(resolver, decisions=None, **columns):
    out = resolver.resolve(columns, decisions)
    return out, {field: out[field] for field in ('idh_status', 'h3_status', 'codel_1p19q')}


@pytest.mark.parametrize('field,column,raw,value', [
    ('idh_status', 'idh_status', 'mutant', 'mutant'),
    ('idh_status', 'idh_status', 'Mutated', 'mutant'),
    ('idh_status', 'idh', 'mut', 'mutant'),
    ('idh_status', 'idh1', 'R132H', 'mutant'),
    ('idh_status', 'idh1', 'IDH1 R132C', 'mutant'),
    ('idh_status', 'idh_mutation', 'R132x', 'mutant'),
    ('idh_status', 'idh', 'positive', 'mutant'),
    ('idh_status', 'idh_status', 'IDHmut', 'mutant'),
    ('idh_status', 'idh_status', 'IDH-mutant', 'mutant'),
    ('idh_status', 'idh_status', 'wildtype', 'wildtype'),
    ('idh_status', 'idh_status', 'Wild type', 'wildtype'),
    ('idh_status', 'idh', 'WT', 'wildtype'),
    ('idh_status', 'idh', 'negative', 'wildtype'),
    ('idh_status', 'idh1', 'IDHwt', 'wildtype'),
    ('idh_status', 'idh_status', 'IDH-wildtype', 'wildtype'),
    ('codel_1p19q', 'codel_1p19q', 'codel', 'codeleted'),
    ('codel_1p19q', '1p19q', 'Codeleted', 'codeleted'),
    ('codel_1p19q', '1p_19q', 'co-deleted', 'codeleted'),
    ('codel_1p19q', '1p19q_codeletion', 'yes', 'codeleted'),
    ('codel_1p19q', '1p19q', '1p/19q codeleted', 'codeleted'),
    ('codel_1p19q', 'codel_1p19q', 'non-codel', 'non_codeleted'),
    ('codel_1p19q', '1p19q', 'non-codeleted', 'non_codeleted'),
    ('codel_1p19q', 'codel_1p19q', 'non_codeleted', 'non_codeleted'),
    ('codel_1p19q', '1p_19q', 'intact', 'non_codeleted'),
    ('codel_1p19q', '1p19q_codeletion', 'No', 'non_codeleted'),
    ('h3_status', 'h3', 'K27M', 'k27_altered'),
    ('h3_status', 'h3k27m', 'H3K27M', 'k27_altered'),
    ('h3_status', 'h3_status', 'H3 K27-altered', 'k27_altered'),
    ('h3_status', 'h3f3a', 'K27-altered', 'k27_altered'),
    ('h3_status', 'h3_status', 'k27_altered', 'k27_altered'),
    ('h3_status', 'h3', 'G34R', 'g34_mutant'),
    ('h3_status', 'h3f3a', 'G34V', 'g34_mutant'),
    ('h3_status', 'h3', 'G34R/V', 'g34_mutant'),
    ('h3_status', 'h3_status', 'H3 wildtype', 'wildtype'),
    ('h3_status', 'h3', 'H3-wildtype', 'wildtype'),
])
def test_marker_columns_read_their_synonyms(resolver, field, column, raw, value):
    record = resolver.resolve({column: raw})[field]
    assert record['value'] == value, (column, raw, record)
    assert record['evidence'] == [{'column': column, 'raw_value': raw}]
    # The marker's own column, with the value spelled as the field spells it,
    # is read as it stands.
    if column == field and normalize.fold(raw).replace(' ', '_') == value:
        assert (record['source'], record['rule']) == ('column', f'column:{field}')


@pytest.mark.parametrize('field,column,raw', [
    ('idh_status', 'idh_status', 'pending'),
    ('idh_status', 'idh', 'not mutated'),
    ('h3_status', 'h3', 'mutant'),          # K27 or G34: the cell does not say
    ('codel_1p19q', '1p19q', 'deleted'),
])
def test_marker_wording_that_names_no_value_is_unmappable(resolver, field, column, raw):
    record = resolver.resolve({column: raw, 'cancer_type': 'Diffuse Glioma'})[field]
    assert (record['value'], record['absence_reason']) == (None, 'unmappable')


@pytest.mark.parametrize('text,field,value', [
    ('Astrocytoma, IDH-mutant, grade 3', 'idh_status', 'mutant'),
    ('Glioblastoma, IDH wild type', 'idh_status', 'wildtype'),
    ('Oligodendroglioma, IDH-mutant and 1p/19q-codeleted', 'codel_1p19q', 'codeleted'),
    ('Astrocytoma, 1p/19q non-codeleted', 'codel_1p19q', 'non_codeleted'),
    ('Diffuse midline glioma, H3 K27-altered', 'h3_status', 'k27_altered'),
    ('DIPG, H3 K27M-mutant', 'h3_status', 'k27_altered'),
    ('Diffuse hemispheric glioma, H3 G34-mutant', 'h3_status', 'g34_mutant'),
])
def test_a_diagnosis_states_a_marker_in_words(resolver, text, field, value):
    record = resolver.resolve({'cancer_type': text})[field]
    assert record['value'] == value
    assert record['rule'].startswith(f'marker_text.{field}:')


def test_text_that_names_no_marker_says_nothing_about_it(resolver):
    # "H3K27me3 loss" is a histone mark, not the H3 K27M mutation; a cancer
    # type alone is no statement of IDH status.
    _, found = markers(resolver, cancer_type='Diffuse Glioma', cancer_subtype='H3K27me3 loss')
    assert all(record['absence_reason'] == 'missing' for record in found.values())


# GB and ASTR themselves are reached only with IDH status stated (the rule
# set's ``requires``), so for them the status is the stated one; their
# implication shows on a decided cancer type, below.
@pytest.mark.parametrize('code,implied', [
    ('GSARC', {'idh_status': 'wildtype'}),
    ('SCGBM', {'idh_status': 'wildtype'}),
    ('ASTR4', {'idh_status': 'mutant'}),
    ('GIDH', {'idh_status': 'mutant'}),
    ('ODG', {'idh_status': 'mutant', 'codel_1p19q': 'codeleted'}),
    ('ODG2', {'idh_status': 'mutant', 'codel_1p19q': 'codeleted'}),
    ('DMG', {'h3_status': 'k27_altered'}),
    ('DHG', {'h3_status': 'g34_mutant'}),
    ('DPHGG', {'idh_status': 'wildtype', 'h3_status': 'wildtype'}),
])
def test_a_cancer_type_implies_the_markers_its_name_states(resolver, code, implied):
    out, found = markers(resolver, oncotree_code=code)
    assert out['cancer_type']['value']['code'] == code
    for field, record in found.items():
        if field in implied:
            assert record['value'] == implied[field], (code, field)
            # At the cancer type's own source and confidence.
            assert (record['source'], record['confidence']) == ('id_lookup', 'high')
            assert record['rule'].startswith('cancer_type:') and record['rule'].endswith('@' + RELEASE)
        else:
            # A glioma whose name says nothing of a marker leaves it to be stated.
            assert record['absence_reason'] == 'missing', (code, field)


def test_a_decided_cancer_type_implies_its_markers_as_a_decision(resolver):
    out, found = markers(resolver, {'cancer_type': _decision('GB')}, cancer_type='Glioblastoma')
    assert out['cancer_type']['value']['code'] == 'GB'
    assert (found['idh_status']['value'], found['idh_status']['source']) == ('wildtype', 'human')
    assert found['idh_status']['rule'] == f'cancer_type:GB@{RELEASE}'


def test_the_implications_are_what_the_release_names_state():
    """Every implication is in an OncoTree name, and every name that states a marker implies it.

    Read with the marker parser itself, over every node of the pinned release:
    a node implies what its own name or an ancestor's states.
    """
    from caper.harmonize.resolve import marker_text
    from caper.harmonize.vocab import MARKER_IMPLICATIONS, MARKERS
    tree = oncotree()
    for code in tree.nodes:
        named, implied = {}, {}
        for node in tree.path(code):
            for field in MARKERS:
                for value, _ in marker_text(field, tree.nodes[node]['name']):
                    named[field] = value
            implied.update(MARKER_IMPLICATIONS.get(node, {}))
        assert named == implied, (code, tree.nodes[code]['name'])
    assert set(MARKER_IMPLICATIONS) <= set(tree.nodes)


def test_the_marker_subtrees_are_the_gliomas():
    from caper.harmonize.vocab import MARKER_IMPLICATIONS, MARKER_ROOTS
    tree = oncotree()
    assert all(tree.path(root)[:-1] == ('BRAIN',) for root in MARKER_ROOTS)
    # Glioma, NOS and High-Grade Glioma, NOS sit under Diffuse Glioma.
    assert {'GNOS', 'HGGNOS'} <= {code for code in tree.nodes if 'DIFG' in tree.path(code)}
    assert all(set(tree.path(code)) & set(MARKER_ROOTS) for code in MARKER_IMPLICATIONS)


def test_a_stated_marker_that_disagrees_with_the_cancer_type_is_conflicting(resolver):
    out, found = markers(resolver, oncotree_code='ODG', idh_status='wildtype')
    assert out['cancer_type']['value']['code'] == 'ODG'
    idh = found['idh_status']
    assert (idh['value'], idh['absence_reason']) == (None, 'conflicting')
    assert {'column': 'idh_status', 'raw_value': 'wildtype'} in idh['evidence']
    assert {'column': 'oncotree_code', 'raw_value': 'ODG'} in idh['evidence']
    assert idh['rule'].startswith('cancer_type:ODG@')
    # The other marker the name states is unaffected.
    assert found['codel_1p19q']['value'] == 'codeleted'
    # Stated and implied agreeing is the stated value, at its own source.
    _, found = markers(resolver, oncotree_code='ODG', idh_status='mutant')
    assert (found['idh_status']['value'], found['idh_status']['source']) == ('mutant', 'column')


def test_markers_outside_the_gliomas_do_not_apply(resolver):
    for columns in ({'cancer_type': 'Lung Adenocarcinoma'}, {'cancer_type': 'Medulloblastoma'}, {}):
        _, found = markers(resolver, **columns)
        assert all(r['absence_reason'] == 'not_applicable' for r in found.values()), columns
    for code in ('DIFG', 'GNOS', 'ADIFG', 'PAST'):
        _, found = markers(resolver, oncotree_code=code)
        assert all(r['absence_reason'] == 'missing' for r in found.values()), code
    # A brain tumour of no stated type may be a glioma: its gap is a gap.
    _, found = markers(resolver, cancer_type='Glioma')
    assert all(r['absence_reason'] == 'missing' for r in found.values())
    # Applicability decides missing against not_applicable, nothing else:
    # wording that names no value is unmappable for any cancer.
    _, found = markers(resolver, cancer_type='Lung Adenocarcinoma', idh_status='pending')
    assert found['idh_status']['absence_reason'] == 'unmappable'


def test_a_stated_marker_is_kept_outside_the_gliomas(resolver):
    out, found = markers(resolver, cancer_type='Acute Myeloid Leukemia', idh_status='R132H')
    assert out['cancer_type']['value']['code'] == 'AML'
    assert found['idh_status']['value'] == 'mutant'
    assert found['h3_status']['absence_reason'] == 'not_applicable'
    _, found = markers(resolver, cancer_type='Intrahepatic Cholangiocarcinoma', idh1='IDH1 R132C')
    assert found['idh_status']['value'] == 'mutant'


def test_the_cancer_type_reads_idh_through_the_markers_parser(resolver, monkeypatch):
    """One parser: whatever the idh_status field reads, GB, ASTR and the GBM upgrade read too."""
    from caper.harmonize import resolve as resolve_module

    # A legacy GBM whose sheet states IDH-mutant is ASTR, keeping its label.
    out, found = markers(resolver, cancer_type='Glioblastoma', idh_status='mutant')
    assert out['cancer_type']['value']['code'] == 'ASTR'
    assert out['cancer_type']['value']['legacy_label'] == 'GBM'
    assert found['idh_status']['value'] == 'mutant'
    # The new column names move it too, and enter the cancer type's group key.
    out, _ = markers(resolver, diagnosis_tcga_code='GBM', idh1='R132H')
    assert out['cancer_type']['value']['code'] == 'ASTR'
    key = extract(sample_columns({'metadata': {'cancer_type': 'GBM', 'idh1': 'R132H'}}))['cancer_type'].key
    assert ('idh1', 'r132h') in key
    # Every spelling: the cancer type and the field agree on what the sample states.
    for raw in ('wildtype', 'WT', 'IDHwt', 'mutant', 'R132G', 'IDHmut', 'positive', 'pending',
                'mutant | wildtype'):
        out, found = markers(resolver, cancer_type='Glioblastoma', idh=raw)
        expected = {'wildtype': 'GB', 'mutant': 'ASTR', None: 'ADIFG'}[found['idh_status']['value']]
        assert out['cancer_type']['value']['code'] == expected, raw
    # Stated in a column and in text, disagreeing: neither, and GBM stays on its parent.
    out, found = markers(resolver, cancer_type='Glioblastoma, IDH-wildtype', idh_status='mutant')
    assert found['idh_status']['absence_reason'] == 'conflicting'
    assert out['cancer_type']['value']['code'] == 'ADIFG'
    # The cancer type has no IDH reading of its own: extend the parser, and it follows.
    monkeypatch.setitem(resolve_module.MARKER_SYNONYMS['idh_status'], 'pending', 'mutant')
    out, found = markers(resolver, cancer_type='Glioblastoma', idh='pending')
    assert (out['cancer_type']['value']['code'], found['idh_status']['value']) == ('ASTR', 'mutant')


def test_a_decision_sets_each_marker(resolver):
    # IDH: the cancer type reads the decided status as it reads a stated one.
    out, found = markers(resolver, {'idh_status': _decision('mutant')}, cancer_type='Glioblastoma')
    assert (found['idh_status']['value'], found['idh_status']['source']) == ('mutant', 'human')
    assert out['cancer_type']['value']['code'] == 'ASTR'
    assert out['cancer_type']['value']['legacy_label'] == 'GBM'
    out, found = markers(resolver, {'idh_status': _decision('wildtype')},
                         cancer_type='Glioblastoma', idh_status='mutant')
    assert found['idh_status']['value'] == 'wildtype' and out['cancer_type']['value']['code'] == 'GB'
    # H3 and 1p/19q.
    _, found = markers(resolver, {'h3_status': _decision('k27_altered')}, oncotree_code='DIFG')
    assert (found['h3_status']['value'], found['h3_status']['rule']) == ('k27_altered', 'decision:publication')
    _, found = markers(resolver, {'codel_1p19q': _decision('non_codeleted')}, oncotree_code='ODG')
    assert (found['codel_1p19q']['value'], found['codel_1p19q']['source']) == ('non_codeleted', 'human')
    # A value the marker does not take does not apply, and says so.
    _, found = markers(resolver, {'h3_status': _decision('mutant')}, oncotree_code='DIFG')
    assert found['h3_status']['value'] is None and 'mutant' in found['h3_status']['decision_error']
    # A whole-project decision fills only what the sample leaves without a value.
    project = {'idh_status': _decision('wildtype', scope='project')}
    _, found = markers(resolver, project, oncotree_code='ODG')
    assert (found['idh_status']['value'], found['idh_status']['source']) == ('mutant', 'id_lookup')
    _, found = markers(resolver, project, oncotree_code='DIFG')
    assert (found['idh_status']['value'], found['idh_status']['source']) == ('wildtype', 'human')
