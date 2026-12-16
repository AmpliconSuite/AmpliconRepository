"""The breakdowns in the project page's metadata summary: what is counted, and which search a row opens."""

from caper.project_summary import standardized_breakdowns, uploaded_breakdowns


def _flat(**values):
    """Flat harmonized values of one sample, human WGS unless told otherwise."""
    flat = {'cancer_type': None, 'cancer_type_path': [], 'tissue': None, 'specimen_kind': 'tumor_tissue',
            'specimen_site': None, 'disease_state': 'primary', 'species': 9606, 'sex': None,
            'age_years': None, 'pediatric': None, 'has_os': False, 'assay_strategy': 'wgs',
            'assay_analyte': 'genomic_dna', 'assay_resolution': 'bulk', 'assay_read_type': 'short_read',
            'idh_status': None, 'h3_status': None, 'codel_1p19q': None,
            'absent': ['idh_status:not_applicable', 'h3_status:not_applicable', 'codel_1p19q:not_applicable']}
    flat.update(values)
    return flat


def _card(summary, key):
    return next(card for card in summary['breakdowns'] if card['key'] == key)


def _rows(card):
    return [(row['label'], row['count'], row['params']) for row in card['rows']]


def test_a_field_with_one_value_is_a_fact_and_one_with_none_is_named():
    summary = standardized_breakdowns([_flat(sex='male', has_os=True), _flat(sex='female')])
    facts = {fact['label']: fact for fact in summary['facts']}
    assert (facts['Species']['value'], facts['Species']['count'], facts['Species']['of']) == ('Homo sapiens', 2, 2)
    # One value that not every sample has says how many do.
    assert (facts['Overall survival']['count'], facts['Overall survival']['of']) == (1, 2)
    assert 'Age' in summary['unstated'] and 'Tissue' in summary['unstated']
    assert 'IDH status' not in summary['unstated']
    assert [card['key'] for card in summary['breakdowns']] == ['sex']


def test_a_project_of_genomic_and_cell_free_dna_shows_the_mix_beside_the_specimen():
    plasma = _flat(specimen_kind='biofluid', assay_analyte='cell_free_dna')
    summary = standardized_breakdowns([_flat(sex='male'), _flat(sex='female'), plasma])
    assert [card['key'] for card in summary['breakdowns']] == ['specimen_kind', 'assay_analyte', 'sex']
    assert _rows(_card(summary, 'assay_analyte')) == [
        ('Genomic DNA', 2, {'assay_analyte': 'genomic_dna'}),
        ('Cell-free DNA', 1, {'assay_analyte': 'cell_free_dna'}),
    ]
    assert 'Analyte' not in [fact['label'] for fact in summary['facts']]


def test_not_stated_links_to_a_search_only_when_the_search_would_agree():
    male, female, missing = _flat(sex='male'), _flat(sex='female'), _flat(absent=['sex:missing'])
    card = _card(standardized_breakdowns([male, female, missing]), 'sex')
    assert (card['stated'], card['of'], card['absent_params']) == (2, 3, {'sex': 'not_stated'})
    # A sample the field does not apply to is out of the count, and the search would find it.
    outside = _flat(absent=['sex:not_applicable'])
    card = _card(standardized_breakdowns([male, female, missing, outside]), 'sex')
    assert (card['of'], card['absent_params']) == (3, None)
    assert _card(standardized_breakdowns([male, female]), 'sex')['absent_params'] is None


def test_ages_are_grouped_in_order_and_each_group_finds_its_samples():
    samples = [_flat(age_years=years, pediatric=years < 18) for years in (81, 39.5, 18, 4)]
    samples += [_flat(pediatric=True), _flat(pediatric=False)]
    card = _card(standardized_breakdowns(samples), 'age')
    assert _rows(card) == [
        ('Under 18', 2, {'pediatric': 'true'}),
        ('18–39', 2, {'age_min': '18', 'age_max': '39.99'}),
        ('80 or older', 1, {'age_min': '80'}),
        ('18 or older, age not given', 1, None),
    ]
    assert card['note'] == 'Median 28.8 years, range 4–81'


def test_a_mostly_pediatric_project_has_its_children_in_finer_groups():
    samples = [_flat(age_years=years, pediatric=years < 18) for years in (0.5, 4.9, 12, 17.5, 20)]
    samples.append(_flat(pediatric=True))
    card = _card(standardized_breakdowns(samples), 'age')
    assert _rows(card) == [
        ('0–4', 2, {'age_min': '0', 'age_max': '4.99'}),
        ('10–14', 1, {'age_min': '10', 'age_max': '14'}),
        ('15–17', 1, {'age_min': '15', 'age_max': '17.99'}),
        ('Under 18, age not given', 1, None),
        ('18–39', 1, {'age_min': '18', 'age_max': '39'}),
    ]


def test_a_tissue_links_only_when_its_samples_all_have_a_cancer_type_under_it():
    lung = _flat(tissue='LUNG', cancer_type='LUAD', cancer_type_path=['LUNG', 'NSCLC', 'LUAD'])
    card = _card(standardized_breakdowns([lung, _flat(tissue='BRAIN')]), 'tissue')
    assert {row['label']: row['params'] for row in card['rows']} == {'Lung': {'oncotree': 'LUNG'}, 'CNS/Brain': None}


def test_uploaded_columns_that_repeat_are_broken_down_and_identifiers_are_not():
    samples = [{'cancer_type': 'Lung', 'barcode': f'id{i}', 'patient_sex': 'male' if i % 2 else 'female',
                'weight': str(50 + i % 15), 'center': 'A', 'stage': ('II', 'III')[i % 2] if i < 10 else float('nan')}
               for i in range(60)]
    cards, facts = uploaded_breakdowns(samples)
    assert [card['label'] for card in cards] == ['Patient sex', 'Stage']
    assert _rows(cards[0]) == [('female', 30, None), ('male', 30, None)]
    assert _rows(cards[1]) == [('II', 5, None), ('III', 5, None)]
    assert (cards[1]['stated'], cards[1]['of']) == (10, 60)
    assert facts == [{'label': 'Center', 'value': 'A', 'count': 60, 'of': 60, 'params': None}]
    # With one sample every column has one value, identifiers included.
    assert uploaded_breakdowns(samples[:1]) == ([], [])
