"""The pre-upload check of a metadata sheet (docs/metadata-sheet-contract.md §4.2)."""

import pytest

from caper.harmonize.display import export_columns
from caper.harmonize.resolve import Resolver
from caper.harmonize.rules import seed_rules
from caper.harmonize.sheet import (DERIVED_COLUMNS, READ_COLUMNS, check, standard_columns,
                                   template_header)
from caper.harmonize.vocab import oncotree


@pytest.fixture(scope='module')
def resolver():
    return Resolver(oncotree(), seed_rules())


def test_the_check_reads_what_indexing_reads(resolver):
    rows = [{'sample_name': f'S{i}', 'Cancer_Type': 'Lung adenocarcinoma', 'specimen_kind': 'tumor_tissue',
             'sex': 'x' if i == 0 else 'female', 'notes': 'x'} for i in range(3)]
    report = check(rows, resolver)
    assert report['has_sample_name'] and report['samples'] == 3
    assert report['fields']['cancer_type']['outcomes'] == {'synonym/high': 3}
    assert report['fields']['specimen_kind']['outcomes'] == {'column/high': 3}
    sex = report['fields']['sex']
    assert sex['outcomes'] == {'synonym/high': 2, 'unmappable': 1}
    assert sex['unmappable'] == [{'evidence': {'sex': 'x'}, 'samples': 1}]
    assert report['unread'] == ['notes']
    assert 'assay_analyte' in report['not_stated']
    # A diagnosis that states no glioma marker does not put the markers in the report.
    assert 'idh_status' in report['not_stated'] and 'idh_status' not in report['fields']


def test_a_marker_column_puts_its_marker_in_the_report(resolver):
    report = check([{'sample_name': 'S1', 'cancer_type': 'Glioblastoma', 'idh1': 'R132H'},
                    {'sample_name': 'S2', 'cancer_type': 'Glioblastoma', 'idh1': 'pending'}], resolver)
    idh = report['fields']['idh_status']
    assert idh['outcomes'] == {'synonym/medium': 1, 'unmappable': 1}
    assert idh['unmappable'] == [{'evidence': {'idh1': 'pending', 'cancer_type': 'Glioblastoma'},
                                  'samples': 1}]
    assert 'idh1' in idh['columns'] and 'h3_status' in report['not_stated']


def test_a_hint_column_that_names_nothing_does_not_state_a_field(resolver):
    report = check([{'sample_name': 'S1', 'sample_type': 'Tumor'}], resolver)
    assert 'specimen_kind' in report['fields']
    assert 'assay_strategy' not in report['fields'] and 'assay_strategy' in report['not_stated']


def test_derived_columns_are_reported_as_dropped_and_not_read(resolver):
    rows = [{'sample_name': 'S1', 'std_specimen_kind': 'cell_line', 'std_sex_source': 'synonym/high'}]
    report = check(rows, resolver)
    assert report['dropped'] == ['std_specimen_kind', 'std_sex_source']
    assert 'specimen_kind' not in report['fields'] and report['unread'] == []
    assert set(export_columns()) <= DERIVED_COLUMNS
    assert 'amprepo_std_sex' in DERIVED_COLUMNS and 'std_dev' not in DERIVED_COLUMNS


def test_rows_without_a_name_are_counted_not_read(resolver):
    report = check([{'sample_name': '', 'sex': 'male'}, {'sex': 'female'}], resolver)
    assert (report['samples'], report['blank_names']) == (0, 2)
    assert check([{'name': 'S1'}], resolver)['has_sample_name'] is False


def test_every_standard_column_is_read_and_listed_in_the_template():
    columns = [row['column'] for row in standard_columns()]
    assert set(columns) - {'sample_name'} <= READ_COLUMNS
    assert template_header()[0] == 'sample_name' and set(columns) <= set(template_header())
    assert {'days_to_death', 'days_to_last_follow_up'} <= READ_COLUMNS
