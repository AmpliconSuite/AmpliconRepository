"""Standardized values as the sample page words them and the metadata TSV exports them.

Hermetic: records are built by the resolver from the committed vocabulary and
rule set, or written out by hand in the stored shape; no database.
"""

import datetime

import pytest

from caper.harmonize import display
from caper.harmonize.evidence import sample_columns
from caper.harmonize.query import public_records
from caper.harmonize.resolve import Resolver
from caper.harmonize.rules import seed_rules
from caper.harmonize.vocab import oncotree


@pytest.fixture(scope='module')
def resolver():
    return Resolver(oncotree(), seed_rules())


def _decision(value, **extra):
    return dict({'_id': 1, 'value': value, 'basis': 'publication', 'decided_by': 'pytest',
                 'decided_at': datetime.datetime(2026, 12, 8), 'note': 'GDC sample type',
                 'action': 'correct'}, **extra)


def _rows_by_field(records):
    rows, not_stated = display.sample_rows(public_records(records))
    return {row['field']: row for row in rows}, not_stated


def test_values_are_worded_with_their_source(resolver):
    records = resolver.resolve({'cancer_type': 'Lung Adenocarcinoma', 'sex': 'Female',
                                'days_to_death': '1011'})
    rows, not_stated = _rows_by_field(records)
    assert rows['cancer_type']['value'] == 'Lung Adenocarcinoma (LUAD)'
    assert rows['cancer_type']['source'] == 'Matched from cancer_type: “Lung Adenocarcinoma”'
    assert rows['tissue']['source'] == 'Follows from the cancer type'
    assert rows['sex']['value'] == 'Female'
    assert rows['overall_survival']['value'] == '1,011 days (died)'
    # A value true of every sample on the site says so, not that it is a default.
    assert rows['assay_strategy']['source'].startswith('Every sample on AmpliconRepository was whole-genome sequenced')
    assert rows['assay_analyte']['source'].startswith('Every sample on AmpliconRepository is genomic DNA')
    assert rows['assay_resolution']['source'].startswith('Every sample on AmpliconRepository was bulk-sequenced')
    assert rows['assay_read_type']['source'].startswith('Analysed by AmpliconArchitect')
    # Fields a reader may not know carry what they mean.
    assert rows['cancer_type']['help'] and rows['assay_strategy']['help']
    # Nothing stated is one line, not a row per field; age is among it.
    assert 'Age' in not_stated and 'age' not in rows


def test_a_non_malignant_sample_says_why_it_has_no_cancer_type(resolver):
    records = resolver.resolve(sample_columns({'metadata': {}}, name='TCGA-AB-1234-11A'))
    rows, not_stated = _rows_by_field(records)
    assert rows['cancer_type']['absent'] == 'Does not apply: a non-malignant sample'
    assert 'Cancer type' not in not_stated
    assert rows['disease_state']['value']


def test_a_field_that_does_not_apply_is_left_out(resolver):
    # A patient tumour has no model: neither a row nor "not stated".
    records = resolver.resolve({'cancer_type': 'Lung Adenocarcinoma', 'sample_type': 'Primary tumour - solid tissue'})
    rows, not_stated = _rows_by_field(records)
    assert records['model']['absence_reason'] == 'not_applicable'
    assert 'model' not in rows and 'Model' not in not_stated
    # Nor do the glioma markers outside the gliomas.
    assert 'idh_status' not in rows and 'IDH status' not in not_stated


def test_glioma_markers_are_worded_as_pathology_words_them(resolver):
    rows, not_stated = _rows_by_field(resolver.resolve({'oncotree_code': 'ODG', 'h3': 'H3 wildtype'}))
    assert rows['idh_status']['value'] == 'IDH-mutant'
    assert rows['idh_status']['source'] == 'Follows from the cancer type, whose name states it'
    assert rows['codel_1p19q']['value'] == '1p/19q-codeleted'
    assert rows['h3_status']['value'] == 'H3-wildtype'
    assert rows['h3_status']['source'] == 'Matched from h3: “H3 wildtype”'
    # Inside the gliomas a marker nothing states is said to be not stated.
    rows, not_stated = _rows_by_field(resolver.resolve({'cancer_type': 'Diffuse Glioma'}))
    assert {'IDH status', 'H3 status', '1p/19q codeletion'} <= set(not_stated)
    cells = display.export_cells(resolver.resolve({'oncotree_code': 'ODG'}))
    assert (cells['std_idh_status'], cells['std_idh_status_source']) == ('mutant', 'id_lookup/high')
    assert cells['std_h3_status_source'] == 'missing'


def test_text_that_did_not_match_is_shown_rather_than_hidden(resolver):
    records = resolver.resolve({'cancer_type': 'zzz not a cancer'})
    rows, _ = _rows_by_field(records)
    assert rows['cancer_type']['value'] is None
    assert rows['cancer_type']['absent'] == 'Not recognised'
    assert 'zzz not a cancer' in rows['cancer_type']['source']


def test_a_decision_shows_its_basis_and_note_but_not_who(resolver):
    records = resolver.resolve({'tumor_status': 'Metastatic'}, {'disease_state': _decision('recurrent')})
    rows, _ = _rows_by_field(records)
    row = rows['disease_state']
    assert row['value'] == 'Recurrent or progressive'
    assert row['decided'] and row['note'] == 'GDC sample type'
    assert row['source'] == 'Decided by a reviewer from the publication on 2026-12-08'
    assert 'pytest' not in str(rows)
    assert not row['evidence_changed']


def test_a_decision_made_on_other_text_is_shown_as_such(resolver):
    made_on = [{'column': 'tumor_status', 'raw_value': 'Primary'}]
    records = resolver.resolve({'tumor_status': 'Metastatic'},
                               {'disease_state': _decision('recurrent', evidence=made_on)})
    row = _rows_by_field(records)[0]['disease_state']
    assert row['value'] == 'Recurrent or progressive', 'the decision still applies'
    assert row['evidence_changed']
    assert row['decided_on'] == 'tumor_status: “Primary”'
    assert row['now'] == 'tumor_status: “Metastatic”'


def test_low_confidence_is_marked_tentative():
    record = {'value': 'primary', 'source': 'curator', 'confidence': 'low', 'evidence': [],
              'absence_reason': None}
    rows, _ = display.sample_rows({'disease_state': record})
    assert rows[0]['tentative']


def test_export_columns_are_unique_and_prefixed():
    columns = display.export_columns()
    assert len(columns) == len(set(columns))
    assert all(column.startswith('std_') for column in columns)
    assert columns[:3] == ['std_cancer_type', 'std_cancer_type_name', 'std_cancer_type_source']
    assert all(column.startswith('amprepo_std_') for column in display.export_columns('amprepo_std_'))


def test_export_cells_use_api_values_and_say_why_a_value_is_absent(resolver):
    records = resolver.resolve({'cancer_type': 'Lung Adenocarcinoma', 'sex': 'Female', 'age': '7'},
                               {'disease_state': _decision('primary', confidence='medium')})
    cells = display.export_cells(records)
    assert set(cells) == set(display.export_columns())
    assert (cells['std_cancer_type'], cells['std_cancer_type_name']) == ('LUAD', 'Lung Adenocarcinoma')
    assert cells['std_cancer_type_source'] == 'synonym/high'
    assert cells['std_sex'] == 'female'
    assert (cells['std_age_years'], cells['std_pediatric']) == ('7', 'true')
    assert cells['std_disease_state'] == 'primary'
    assert cells['std_disease_state_source'] == 'human/medium'
    assert cells['std_assay_analyte'] == 'genomic_dna'
    assert cells['std_model_source'] in ('missing', 'not_applicable')
    assert cells['std_overall_survival_days'] == '' and cells['std_overall_survival_source'] == 'missing'


def test_a_sample_without_records_exports_empty_cells():
    cells = display.export_cells(None)
    assert set(cells) == set(display.export_columns())
    assert set(cells.values()) == {''}


def test_every_field_has_a_shared_label():
    # The sample page, the project summary and the search page name a field alike.
    from caper.harmonize import query
    assert all(label == query.FIELD_LABELS[field] for field, label in display.FIELDS)
    assert dict(display.FIELDS)['specimen_kind'] == 'Specimen'
    assert set(query.FIELD_HELP) <= set(dict(display.FIELDS))


def test_a_whole_project_decision_fills_only_what_the_sample_leaves_empty(resolver):
    from caper.harmonize.resolve import PROJECT_WIDE, sample_decisions
    project_wide = _decision('tumor_tissue', scope='project')
    standing = {PROJECT_WIDE: {'specimen_kind': project_wide}}
    # Nothing stated: the project's statement fills it, and is worded as one.
    records = resolver.resolve({'cancer_type': 'Lung Adenocarcinoma'}, sample_decisions(standing, 's1'))
    assert records['specimen_kind']['value'] == 'tumor_tissue'
    assert records['specimen_kind']['rule'] == 'project_decision:publication'
    # Patient tissue: no model, and the model reads the decided kind.
    assert records['model']['absence_reason'] == 'not_applicable'
    rows, _ = _rows_by_field(records)
    assert rows['specimen_kind']['source'].startswith(
        'Decided by a reviewer for every sample in this project from the publication')
    assert not rows['specimen_kind']['evidence_changed']
    # Stated in the sample's own metadata: the sample keeps it.
    records = resolver.resolve({'cancer_type': 'Lung Adenocarcinoma', 'sample_type': 'Cell line'},
                               sample_decisions(standing, 's2'))
    assert records['specimen_kind']['value'] == 'cell_line'
    assert records['specimen_kind']['source'] != 'human'
    # A sample's own decision outranks the project's.
    standing['s3'] = {'specimen_kind': _decision('organoid')}
    records = resolver.resolve({'cancer_type': 'Lung Adenocarcinoma'}, sample_decisions(standing, 's3'))
    assert records['specimen_kind']['value'] == 'organoid'
    assert records['specimen_kind']['rule'] == 'decision:publication'


def test_tumour_sampled_names_the_lesion():
    from caper.harmonize import query
    assert query.FIELD_LABELS['disease_state'] == 'Tumour sampled'
    assert query.value_label('metastatic') == 'Metastasis'
    assert query.value_label('primary') == 'Primary tumour'
