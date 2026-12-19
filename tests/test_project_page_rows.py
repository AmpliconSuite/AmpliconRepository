"""The project page reads its rows cut down to the fields it uses.

A field the page uses and ``PROJECT_PAGE_ROW_FIELDS`` lacks would not fail: it
would read as blank for every sample.  So the page is rendered with rows that
note each field asked of them.
"""

from types import SimpleNamespace

import pytest

from caper import utils, views
from caper.utils import PROJECT_PAGE_ROW_FIELDS, project_page_rows


class _Noting(dict):
    """A feature row that notes the fields asked of it, '*' for all of them."""
    asked = set()

    def get(self, key, default=None):
        self.asked.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.asked.add(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self.asked.add(key)
        return super().__contains__(key)

    def _all(self, name):
        self.asked.add('*')
        return getattr(super(), name)()

    def __iter__(self):
        return self._all('__iter__')

    def keys(self):
        return self._all('keys')

    def items(self):
        return self._all('items')

    def values(self):
        return self._all('values')


def _feature(**more):
    return {'Sample_name': 'S1', 'Feature_ID': 'S1_1', 'Classification': 'ecDNA',
            'All_genes': ['MYC', 'PVT1'], 'Oncogenes': ['MYC'], 'Reference_version': 'GRCh38',
            'extra_metadata_from_csv': {'cancer_type': 'Glioma'}, 'AA_amplicon_number': 1, **more}


@pytest.fixture
def page(monkeypatch, request_factory, tmp_path):
    """Renders the project page of a version whose stored summary is complete."""
    chart_file = tmp_path / 'aggregate.csv'
    chart_file.write_text('Sample_name,Classification\nS1,ecDNA\n')
    project_id = '64b0000000000000000000a5'

    def render(sample_rows, **stored):
        project = {
            '_id': project_id, 'linkid': project_id, 'project_name': 'page-rows', 'private': 'public',
            'delete': False, 'current': True, 'FINISHED?': True, 'project_members': [],
            'metadata_stored': 'Yes', 'ecDNA_context': {}, 'aggregate_df': str(chart_file),
            'reference_genome': '', 'runs': sample_rows,
            'sample_data': [{'Sample_name': 'S1', 'Features': 1, 'Oncogenes': ['MYC'],
                             'Classifications': ['ecDNA'], 'Classifications_counted': ['ecDNA']}],
            **stored}
        for name, value in {
                'get_one_project': lambda _id: project,
                'previous_versions': lambda _project: ([], None),
                'set_project_edit_OK_flag': lambda *_a: None,
                'get_cached_chart': lambda *_a: '',
                'session_visit': lambda *_a: None,
                'add_standardized_summary': lambda *_a: None,
                'project_canonical_url': lambda *_a: '',
                'download_totals': SimpleNamespace(total=lambda _t: 0, chain_totals=lambda *_a: {
                    'project_downloads': 0}),
                'render': lambda _request, _template, context: context}.items():
            monkeypatch.setattr(views, name, value)
        return views.project_page(request_factory.get(f'/project/{project_id}'), project_id)
    return render


def test_the_page_asks_for_no_field_it_does_not_load(page, monkeypatch):
    _Noting.asked = set()
    monkeypatch.setattr(views, 'project_page_rows',
                        lambda project: {'S1': [_Noting(_feature())]})
    context = page({'S1': [_feature()]})

    assert context['sample_table_rows'][0]['g'] == 'MYC PVT1'
    assert context['gene_filter_universe'] == 'hg38'
    assert context['metadata_summary']['cancer_types'] == [
        {'name': 'Glioma', 'count': 1, 'searchable': True, 'search_term': '"Glioma"'}]
    assert {'Sample_name', 'All_genes', 'Oncogenes', 'Reference_version',
            'extra_metadata_from_csv'} <= _Noting.asked
    assert _Noting.asked <= set(PROJECT_PAGE_ROW_FIELDS)


def test_a_missing_chart_file_is_made_from_whole_rows(page, monkeypatch, tmp_path):
    cut = {key: value for key, value in _feature().items() if key in PROJECT_PAGE_ROW_FIELDS}
    given = []
    monkeypatch.setattr(views, 'project_page_rows', lambda project: {'S1': [cut]})
    monkeypatch.setattr(views, 'create_aggregate_df',
                        lambda project, rows: (given.append(rows), (None, ''))[1])
    page({'S1': [_feature()]}, aggregate_df=str(tmp_path / 'gone.csv'))
    assert given == [{'S1': [_feature()]}]


def test_rows_spelled_the_old_way_are_respelled(monkeypatch):
    old = {'S1': [{'Sample name': 7, 'All genes': ['MYC'], 'Reference version': 'hg19'}]}
    monkeypatch.setattr(utils.project_samples, 'rows_cut_to', lambda project, fields: old)
    [row] = project_page_rows({})['S1']
    assert row['All_genes'] == ['MYC'] and row['Reference_version'] == 'hg19'
    assert str(row['Sample_name']) == '7'
