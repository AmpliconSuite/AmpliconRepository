"""Uploading a metadata sheet, as docs/metadata-sheet-contract.md defines it."""

import pandas as pd

from caper.extra_metadata import (
    NOT_PROVIDED,
    get_extra_metadata_from_project,
    process_metadata_no_request,
)
from caper.sample_metadata_rows import METADATA_KEY


def _rows(name, count, tissue=NOT_PROVIDED):
    return [{'Sample_name': name, 'Feature_ID': f'{name}_{i}', 'Classification': 'ecDNA',
             'Sample_type': NOT_PROVIDED, 'Cancer_type': NOT_PROVIDED, 'Tissue_of_origin': tissue}
            for i in range(count)]


def _upload(runs, rows, tmp_path):
    """Apply *rows* as an edit-page upload does: the stored metadata is the old metadata."""
    path = tmp_path / 'sheet.tsv'
    pd.DataFrame(rows).to_csv(path, sep='\t', index=False)
    old = get_extra_metadata_from_project({'runs': runs})
    return process_metadata_no_request(runs, file_path=str(path), old_extra_metadata=old)


def test_derived_columns_from_the_download_are_not_stored(tmp_path):
    runs = _upload({'s1': _rows('S1', 1)}, [{'sample_name': 'S1', 'sex': 'female',
                                            'std_sex': 'female', 'std_sex_source': 'synonym/high',
                                            'amprepo_std_tissue': 'LUNG', 'std_dev': '0.3'}], tmp_path)
    stored = runs['s1'][0][METADATA_KEY]
    assert stored['sex'] == 'female' and stored['std_dev'] == '0.3'
    assert not {'std_sex', 'std_sex_source', 'amprepo_std_tissue'} & set(stored)


def test_a_restated_number_keeps_its_stored_type(tmp_path):
    runs = {'s1': _rows('S1', 1)}
    runs['s1'][0][METADATA_KEY] = {'age': 64.0, 'sex': 'male', 'original_sample_name': 'S1'}
    _upload(runs, [{'sample_name': 'S1', 'age': '64.0', 'sex': 'female'}], tmp_path)
    stored = runs['s1'][0][METADATA_KEY]
    assert stored['age'] == 64.0 and isinstance(stored['age'], float)
    assert stored['sex'] == 'female'


def test_a_blank_promoted_cell_never_writes_a_blank_onto_the_rows(tmp_path):
    runs = _upload({'s1': _rows('S1', 2, tissue='Lung')},
                   [{'sample_name': 'S1', 'cancer_type': 'Glioma', 'tissue_of_origin': ''}], tmp_path)
    # The aggregator's value stands; nothing was stated over it.
    assert [r['Tissue_of_origin'] for r in runs['s1']] == ['Lung', 'Lung']
    assert [r['Cancer_type'] for r in runs['s1']] == ['Glioma', 'Glioma']


def test_a_blank_promoted_cell_clears_what_an_earlier_sheet_put_there(tmp_path):
    runs = _upload({'s1': _rows('S1', 2)}, [{'sample_name': 'S1', 'cancer_type': 'Glioma'}], tmp_path)
    runs = _upload(runs, [{'sample_name': 'S1', 'cancer_type': ''}], tmp_path)
    assert [r['Cancer_type'] for r in runs['s1']] == [NOT_PROVIDED, NOT_PROVIDED]
    assert 'cancer_type' not in runs['s1'][0][METADATA_KEY]


# --- structural refusal (contract §4.1) ------------------------------------

def _file(text, name='sheet.csv'):
    from django.core.files.uploadedfile import SimpleUploadedFile
    return SimpleUploadedFile(name, text.encode())


def test_a_sheet_without_sample_name_is_refused():
    from caper.extra_metadata import metadata_sheet_refusal
    assert 'no "sample_name" column' in metadata_sheet_refusal(_file('name,sex\nS1,female\n'))
    assert metadata_sheet_refusal(_file('Sample_Name,sex\nS1,female\n')) is None


def test_on_edit_a_sheet_must_name_a_sample_of_the_project():
    from caper.extra_metadata import metadata_sheet_refusal
    project = {'runs': {'s1': _rows('S1', 1)}}
    project['runs']['s1'][0][METADATA_KEY] = {'original_sample_name': 'orig-1'}
    assert 'No row' in metadata_sheet_refusal(_file('sample_name,sex\nS9,female\n'), project)
    assert metadata_sheet_refusal(_file('sample_name,sex\nS1,female\n'), project) is None
    # A sheet written against the names before a remap still matches.
    assert metadata_sheet_refusal(_file('sample_name,sex\norig-1,female\n'), project) is None


def test_the_refusal_leaves_the_file_rewound():
    from caper.extra_metadata import metadata_sheet_refusal
    sheet = _file('sample_name,sex\nS1,female\n')
    metadata_sheet_refusal(sheet)
    assert sheet.read().startswith(b'sample_name')


def test_an_unreadable_sheet_is_refused():
    from caper.extra_metadata import metadata_sheet_refusal
    assert 'could not be read' in metadata_sheet_refusal(_file('x', name='sheet.pdf'))


# --- the per-sample JSON carries the TSV's std_ keys (contract §5) ----------

def _sample_json(monkeypatch, metadata, records):
    import json
    from django.contrib.auth.models import User
    from django.test import RequestFactory
    from caper import views
    monkeypatch.setattr(views, 'get_one_sample_rows', lambda *a: ({'_id': 'P'}, [{'Sample_name': 'S1'}]))
    monkeypatch.setattr(views, 'project_access_refusal', lambda *a: None)
    monkeypatch.setattr(views, 'get_sample_metadata', lambda rows: dict(metadata))
    monkeypatch.setattr(views, 'sample_harmonized_records', lambda *a: records)
    request = RequestFactory().get('/')
    request.user = User(username='probe')
    request.session = {}
    response = views.sample_metadata_download(request, project_name='P', sample_name='S1')
    assert response.status_code == 200
    return json.loads(response.content)


RECORDS = {'sex': {'value': 'female', 'source': 'synonym', 'confidence': 'high'},
           'specimen_kind': {'value': None, 'absence_reason': 'missing'}}


def test_the_sample_json_adds_the_standardized_keys(monkeypatch):
    data = _sample_json(monkeypatch, {'sex': 'F'}, RECORDS)
    assert data['sex'] == 'F'
    assert (data['std_sex'], data['std_sex_source']) == ('female', 'synonym/high')
    assert (data['std_specimen_kind'], data['std_specimen_kind_source']) == ('', 'missing')


def test_the_sample_json_keeps_an_uploaded_std_key_and_moves_its_own(monkeypatch):
    data = _sample_json(monkeypatch, {'std_sex': 'mine'}, RECORDS)
    assert data['std_sex'] == 'mine' and data['amprepo_std_sex'] == 'female'


def test_the_sample_json_without_records_is_as_before(monkeypatch):
    assert _sample_json(monkeypatch, {'sex': 'F'}, None) == {'sex': 'F'}


# --- the upload-time check, the template and the sheet download -------------

def _post_check(body, user=True):
    import json
    from django.contrib.auth.models import AnonymousUser, User
    from django.test import RequestFactory
    from caper import views
    request = RequestFactory().post('/api/metadata-sheet-check/', data=json.dumps(body),
                                    content_type='application/json')
    request.user = User(username='probe') if user else AnonymousUser()
    response = views.metadata_sheet_check(request)
    return response.status_code, json.loads(response.content)


def test_the_check_endpoint_reports_how_the_sheet_is_read():
    status, report = _post_check({'headers': ['sample_name', 'specimen_kind', 'notes', 'std_sex'],
                                  'rows': [{'sample_name': 'S1', 'specimen_kind': 'cell_line'}]})
    assert status == 200
    assert report['fields']['specimen_kind']['outcomes'] == {'column/high': 1}
    assert report['unread'] == ['notes'] and report['dropped'] == ['std_sex']


def test_the_check_endpoint_is_for_signed_in_users_and_refuses_junk():
    assert _post_check({'rows': []}, user=False)[0] == 403
    assert _post_check({'rows': 'nope'})[0] == 400


def test_the_template_has_the_standard_columns():
    from django.test import RequestFactory
    from caper import views
    from caper.harmonize.sheet import template_header
    response = views.metadata_sheet_template(RequestFactory().get('/'))
    assert response.content.decode().rstrip('\n').split('\t') == template_header()


def test_the_sheet_download_holds_only_the_stored_sheet_and_round_trips(monkeypatch, tmp_path):
    from django.contrib.auth.models import User
    from django.test import RequestFactory
    from caper import views
    runs = {'s1': _rows('S1', 2), 's2': _rows('S2', 1)}
    runs['s1'][0][METADATA_KEY] = {'original_sample_name': 'S1', 'age': 64.0, 'sex': 'male'}
    project = {'_id': 'P', 'project_name': 'My project', 'runs': runs}
    monkeypatch.setattr(views, 'get_one_project', lambda name: project)
    monkeypatch.setattr(views, 'project_access_refusal', lambda *a: None)
    request = RequestFactory().get('/')
    request.user = User(username='probe')
    request.session = {}
    response = views.project_sheet_download(request, project_name='P')
    assert response.status_code == 200
    text = response.content.decode()
    assert text == 'sample_name\toriginal_sample_name\tage\tsex\nS1\tS1\t64.0\tmale\n'
    # Uploaded back unedited, it changes nothing.
    before = repr(runs)
    path = tmp_path / 'back.tsv'
    path.write_text(text)
    process_metadata_no_request(runs, file_path=str(path), old_extra_metadata=get_extra_metadata_from_project(project))
    assert repr(runs) == before


def test_a_blank_stored_by_an_older_upload_survives_the_round_trip(monkeypatch, tmp_path):
    """Older uploads stored blank cells as NaN (CCLE on dev, 2026-12-08)."""
    from django.contrib.auth.models import User
    from django.test import RequestFactory
    from caper import views
    runs = {'s1': _rows('S1', 1)}
    runs['s1'][0][METADATA_KEY] = {'original_sample_name': 'S1', 'alias': float('nan'), 'sex': 'male'}
    project = {'_id': 'P', 'project_name': 'P', 'runs': runs}
    monkeypatch.setattr(views, 'get_one_project', lambda name: project)
    monkeypatch.setattr(views, 'project_access_refusal', lambda *a: None)
    request = RequestFactory().get('/')
    request.user = User(username='probe')
    request.session = {}
    text = views.project_sheet_download(request, project_name='P').content.decode()
    assert text == 'sample_name\toriginal_sample_name\talias\tsex\nS1\tS1\t\tmale\n'
    before = repr(runs)
    path = tmp_path / 'back.tsv'
    path.write_text(text)
    process_metadata_no_request(runs, file_path=str(path), old_extra_metadata=get_extra_metadata_from_project(project))
    assert repr(runs) == before
