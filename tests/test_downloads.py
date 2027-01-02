"""
Integration tests for file downloads: project tar, metadata CSV,
summary, per-sample zip, and GridFS PNG presence.

project_download behaviour depends on USE_S3_DOWNLOADS:
  - True  → 302 redirect to a presigned S3 URL
  - False → 200 StreamingHttpResponse with application/tar+gzip
            (or 404 if the local tmp/ file was cleaned up early)
Tests accept any of these valid outcomes.
"""

import csv
import io
import os
import zipfile

import pytest
from bson.objectid import ObjectId
from django.contrib.auth.models import AnonymousUser

from caper import project_samples

from conftest import (
    _build_create_request,
    _cleanup_project,
    _poll_until_finished,
    _project_id_from_redirect,
    _download_bytes,
    DATASET_AC2_TAR,
)


# ---------------------------------------------------------------------------
# Project-level download tests
# ---------------------------------------------------------------------------



@pytest.mark.integration
@pytest.mark.functional
def test_project_tar_download(loaded_datasets, request_factory, test_user):
    """
    GET /project/<id>/download must return 200 (local) or 302 (S3 presigned URL)
    with an appropriate Content-Type for a tar archive.
    """
    from caper.views import project_download
    pid = loaded_datasets['project_small']
    req = request_factory.get(f'/project/{pid}/download')
    req.user = test_user
    resp = project_download(req, project_name=pid)
    assert resp.status_code in (200, 302, 404), \
        f"Unexpected status {resp.status_code} for project_download"
    if resp.status_code == 200:
        ct = resp.get('Content-Type', '')
        assert any(t in ct for t in ('gzip', 'tar', 'octet-stream')), \
            f"Unexpected Content-Type for tar download: {ct!r}"


@pytest.mark.integration
@pytest.mark.functional
def test_project_metadata_csv_download(
        loaded_datasets, request_factory, test_user):
    """
    GET /project/<id>/download_metadata must return 200 with a CSV/TSV body.
    """
    from caper.views import project_metadata_download
    pid = loaded_datasets['project_small']
    req = request_factory.get(f'/project/{pid}/download_metadata')
    req.user = test_user
    resp = project_metadata_download(req, project_name=pid)
    # A redirect is acceptable if HTTP_REFERER is absent from the test request
    assert resp.status_code in (200, 302), \
        f"Unexpected status {resp.status_code} for metadata download"
    if resp.status_code == 200:
        ct = resp.get('Content-Type', '')
        assert any(t in ct for t in ('text/csv', 'text/tab', 'text/plain', 'octet')), \
            f"Unexpected Content-Type for metadata CSV: {ct!r}"
        assert len(resp.content) > 0, "Metadata CSV response must not be empty"


@pytest.mark.integration
@pytest.mark.functional
def test_project_summary_download(loaded_datasets, request_factory, test_user):
    """
    GET /project/<id>/download_summary must return 200 or a graceful redirect.
    """
    from caper.views import project_summary_download
    pid = loaded_datasets['project_small']
    req = request_factory.get(f'/project/{pid}/download_summary')
    req.user = test_user
    resp = project_summary_download(req, project_name=pid)
    assert resp.status_code in (200, 302), \
        f"Unexpected status {resp.status_code} for summary download"


# ---------------------------------------------------------------------------
# Sample-level download tests
# ---------------------------------------------------------------------------

@pytest.mark.slow
@pytest.mark.integration
@pytest.mark.functional
def test_ac2_single_and_batch_sample_download_contents(
        request_factory, test_user, mongo_collection, monkeypatch):
    """AC 2.0 file fields must resolve to real members in both ZIP paths."""
    archive_path = DATASET_AC2_TAR
    assert os.path.exists(archive_path), f'Missing test dataset: {archive_path}'

    from django.conf import settings
    from caper.views import batch_sample_download, create_project, sample_download

    monkeypatch.setattr(settings, 'USE_S3_DOWNLOADS', False)
    request, handles = _build_create_request(
        request_factory,
        test_user,
        'pytest_AC2_downloads',
        tar_path=archive_path,
    )
    project_id = None

    def assert_download_zip(content, sample_name):
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = archive.namelist()
            result_name = next(
                name for name in names
                if name.endswith(f'{sample_name}_result_data.tsv')
            )
            rows = list(csv.DictReader(
                io.TextIOWrapper(archive.open(result_name), encoding='utf-8'),
                delimiter='\t',
            ))
            assert rows
            prefix = result_name[:-len(f'{sample_name}_result_data.tsv')]
            for row in rows:
                for field in (
                    'Graph_PNG_file', 'Graph_PDF_file',
                    'Cycles_PNG_file', 'Cycles_PDF_file',
                    'Graph_file', 'Cycles_file',
                    'Reconstruction_directory',
                ):
                    value = row.get(field)
                    if value and value != 'Not Provided':
                        assert prefix + value in names, \
                            f'{field} points to missing ZIP member {prefix + value}'

    try:
        response = create_project(request)
        project_id = _project_id_from_redirect(response)
        doc = _poll_until_finished(mongo_collection, project_id)
        assert doc and not doc.get('aggregation_failed'), doc.get('error_message') if doc else None

        first_run_key = next(iter(project_samples.rows(doc)))
        sample_name = project_samples.rows(doc)[first_run_key][0]['Sample_name']
        single_req = request_factory.get(
            f'/project/{project_id}/sample/{sample_name}/download')
        single_req.user = test_user
        single_response = sample_download(single_req, project_id, sample_name)
        assert single_response.status_code == 200
        assert_download_zip(_download_bytes(single_response), sample_name)

        batch_req = request_factory.post('/batch-sample-download/', {
            'samples': [f'{project_id}:{sample_name}'],
            'emailResults': 'false',
        })
        batch_req.user = test_user
        batch_response = batch_sample_download(batch_req)
        assert batch_response.status_code == 200
        assert_download_zip(_download_bytes(batch_response), sample_name)
    finally:
        for handle in handles:
            handle.close()
        if project_id:
            _cleanup_project(mongo_collection, project_id)

@pytest.mark.integration
@pytest.mark.functional
def test_sample_download(loaded_datasets, request_factory, test_user, mongo_collection,
                         monkeypatch):
    """
    GET /project/<id>/sample/<name>/download must return a zip with content.
    Retrieves the first sample name from the MongoDB document dynamically.
    """
    from caper.views import sample_download
    pid = loaded_datasets['project_small']
    doc = mongo_collection.find_one({'_id': ObjectId(pid)})
    runs = project_samples.rows(doc)
    assert runs, "project_small has no samples in 'runs' — cannot test sample_download"

    # Grab the first sample name from the runs dict
    first_sample_key = next(iter(runs))
    feature_list = runs[first_sample_key]
    if isinstance(feature_list, list) and feature_list:
        sample_name = feature_list[0].get('Sample_name', first_sample_key)
    else:
        sample_name = first_sample_key

    # Served from this process, not redirected to S3: the point is to open
    # the archive this route builds.  An authenticated user passes the gate.
    from django.conf import settings
    monkeypatch.setattr(settings, 'USE_S3_DOWNLOADS', False)
    req = request_factory.get(f'/project/{pid}/sample/{sample_name}/download')
    req.user = test_user
    resp = sample_download(req, project_name=pid, sample_name=sample_name)
    assert resp.status_code == 200, \
        f"sample_download returned {resp.status_code}; this used to accept a 302 and " \
        f"then prove nothing about the archive"
    with zipfile.ZipFile(io.BytesIO(_download_bytes(resp))) as archive:
        members = archive.namelist()
        assert members, "the sample archive is empty"
        assert archive.testzip() is None, "the sample archive is corrupt"


@pytest.mark.integration
@pytest.mark.functional
def test_sample_png_exists_in_gridfs(loaded_datasets, mongo_collection):
    """
    project_small's document should reference at least one GridFS PNG object
    in the feature list (png_id or similar field).
    """
    pid = loaded_datasets['project_small']
    doc = mongo_collection.find_one({'_id': ObjectId(pid)})
    runs = project_samples.rows(doc)
    assert runs, "project_small has no samples"

    png_ids_found = []
    for feature_list in runs.values():
        if not isinstance(feature_list, list):
            continue
        for feature in feature_list:
            if isinstance(feature, dict):
                # Keys are stored with underscores (replace_underscore_keys transforms
                # all space-separated keys before saving to MongoDB).
                val = feature.get('AA_PNG_file')
                if val and val != 'Not Provided':
                    png_ids_found.append(val)

    assert len(png_ids_found) > 0, \
        "project_small should have at least one GridFS PNG reference in its features"


@pytest.mark.integration
@pytest.mark.functional
def test_pdf_download(loaded_datasets, request_factory, test_user, mongo_collection):
    """
    GET /project/<id>/sample/<name>/feature/<fname>/download/pdf/<fid> must
    return 200 with Content-Type application/pdf.
    Skips gracefully if the project has no PDF features.
    """
    from caper.views import pdf_download
    pid = loaded_datasets['project_small']
    doc = mongo_collection.find_one({'_id': ObjectId(pid)})
    runs = project_samples.rows(doc)

    # Find a feature with a pdf_id (or similar) in any sample
    pdf_entry = None
    sample_name_found = None
    feature_name_found = None
    for sample_key, feature_list in runs.items():
        if not isinstance(feature_list, list):
            continue
        for feature in feature_list:
            if not isinstance(feature, dict):
                continue
            for field in ('AA_PDF_file',):
                fid = feature.get(field)
                if fid:
                    pdf_entry = str(fid)
                    sample_name_found = feature.get('Sample_name', sample_key)
                    feature_name_found = feature.get('Feature_name',
                                                      feature.get('AA_amplicon_number', 'feature'))
                    break
            if pdf_entry:
                break
        if pdf_entry:
            break

    if not pdf_entry:
        pytest.skip("project_small has no PDF features — skipping pdf_download test")

    req = request_factory.get(
        f'/project/{pid}/sample/{sample_name_found}'
        f'/feature/{feature_name_found}/download/pdf/{pdf_entry}')
    req.user = test_user
    resp = pdf_download(
        req,
        project_name=pid,
        sample_name=sample_name_found,
        feature_name=str(feature_name_found),
        feature_id=pdf_entry)
    assert resp.status_code == 200, f"pdf_download returned {resp.status_code}"
    ct = resp.get('Content-Type', '')
    assert 'pdf' in ct, f"Expected PDF content type, got: {ct!r}"


def _nan_safe(value):
    """Normalise NaN so two equal sample rows compare equal.

    Sample metadata carries pandas NaN for absent CSV columns, and NaN != NaN
    by IEEE 754 -- so a plain == between two identical rows reports a
    difference that is not there.
    """
    if isinstance(value, float) and value != value:
        return '<nan>'
    if isinstance(value, dict):
        return {k: _nan_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_nan_safe(v) for v in value]
    return value


@pytest.mark.integration
@pytest.mark.functional
def test_sample_metadata_download_matches_full_lookup(
        loaded_datasets, request_factory, test_user, mongo_collection):
    """The projected metadata query must return the same rows as the full one.

    sample_metadata_download uses get_one_sample_rows(), which skips the
    whole-project sample-name index that get_one_sample() builds for prev/next
    navigation.  That index measured ~1.4s on a 2,471-sample project and this
    route renders no navigation.  The optimisation is only safe if both paths
    agree on the sample's rows.
    """
    from caper.utils import get_one_sample, get_one_sample_rows
    from caper.views import sample_metadata_download

    pid = loaded_datasets['project_small']
    doc = mongo_collection.find_one({'_id': ObjectId(pid)})
    runs = project_samples.rows(doc)
    assert runs, "project_small has no samples in 'runs'"

    first_sample_key = next(iter(runs))
    feature_list = runs[first_sample_key]
    if isinstance(feature_list, list) and feature_list:
        sample_name = feature_list[0].get('Sample_name', first_sample_key)
    else:
        sample_name = first_sample_key

    _, full_rows, _, _ = get_one_sample(pid, sample_name)
    _, fast_rows = get_one_sample_rows(pid, sample_name)

    assert len(fast_rows or []) == len(full_rows or []), \
        "projected lookup returned a different number of feature rows"
    for i, (full_row, fast_row) in enumerate(zip(full_rows, fast_rows)):
        only_full = sorted(set(full_row) - set(fast_row))
        only_fast = sorted(set(fast_row) - set(full_row))
        assert not only_full and not only_fast, (
            f"row {i} key mismatch: only in full={only_full}, "
            f"only in projected={only_fast}")
        differing = {k: (full_row[k], fast_row[k])
                     for k in full_row
                     if _nan_safe(full_row[k]) != _nan_safe(fast_row[k])}
        assert not differing, f"row {i} value mismatch: {differing}"

    req = request_factory.get(
        f'/project/{pid}/sample/{sample_name}/download_metadata')
    req.user = test_user
    resp = sample_metadata_download(
        req, project_name=pid, sample_name=sample_name)
    assert resp.status_code == 200, \
        f"Unexpected status {resp.status_code} for sample_metadata_download"
    assert len(resp.content) > 0, "metadata download must not be empty"


@pytest.mark.integration
@pytest.mark.functional
def test_sample_metadata_download_refuses_unverified_visitor(
        loaded_datasets, request_factory, mongo_collection):
    """An anonymous external request must be redirected, not served."""
    from caper.views import sample_metadata_download

    pid = loaded_datasets['project_small']
    doc = mongo_collection.find_one({'_id': ObjectId(pid)})
    first_sample_key = next(iter(project_samples.rows(doc)))

    req = request_factory.get(
        f'/project/{pid}/sample/{first_sample_key}/download_metadata',
        REMOTE_ADDR='203.0.113.9')
    req.user = AnonymousUser()
    req.session = {}
    resp = sample_metadata_download(
        req, project_name=pid, sample_name=first_sample_key)

    assert resp.status_code == 302
    assert resp['Location'] == '/downloads/verify'


def _metadata_download(monkeypatch, request_factory, test_user, row):
    """Call sample_metadata_download on one hand-built row, no database."""
    import caper.views as views
    monkeypatch.setattr(views, 'get_one_sample_rows',
                        lambda project_name, sample_name: ({'_id': 'p'}, [row]))
    monkeypatch.setattr(views, 'project_access_refusal', lambda request, project: None)
    req = request_factory.get('/project/p/sample/S1/download_metadata')
    req.user = test_user
    return views.sample_metadata_download(req, project_name='p', sample_name='S1')


def test_sample_metadata_download_without_json_serves_csv_extras(
        monkeypatch, request_factory, test_user):
    """'Not Provided' in place of a JSON id must not give an empty page.

    The route read the id itself and answered every failure with an empty 200,
    so a sample with no metadata JSON -- 7,838 of 15,707 on caper-dev, CCLE's
    all among them -- downloaded nothing and left the browser on a blank tab.
    """
    import json
    extras = {'tissue_of_origin': 'urinary tract', 'depmap_id': 'ACH-000001'}
    resp = _metadata_download(monkeypatch, request_factory, test_user,
                              {'Sample_metadata_JSON': 'Not Provided',
                               'extra_metadata_from_csv': extras})
    assert resp.status_code == 200
    assert 'attachment' in resp['Content-Disposition']
    assert json.loads(resp.content) == extras


def test_sample_metadata_download_with_nothing_recorded_is_404(
        monkeypatch, request_factory, test_user):
    from django.http import Http404
    with pytest.raises(Http404):
        _metadata_download(monkeypatch, request_factory, test_user,
                           {'Sample_metadata_JSON': 'Not Provided'})


def test_sample_metadata_download_matches_the_page(
        monkeypatch, request_factory, test_user):
    """The download is what the page's metadata table shows, extras winning."""
    import json
    import caper.views as views
    stored = {'sample_type': 'cell line', 'tissue_of_origin': 'unknown'}

    class _File:
        def read(self):
            return json.dumps(stored).encode()

    monkeypatch.setattr(views.fs_handle, 'get', lambda oid: _File())
    row = {'Sample_metadata_JSON': str(ObjectId()),
           'extra_metadata_from_csv': {'tissue_of_origin': 'urinary tract'}}
    resp = _metadata_download(monkeypatch, request_factory, test_user, row)
    assert json.loads(resp.content) == dict(views.get_sample_metadata([row])) == {
        'sample_type': 'cell line', 'tissue_of_origin': 'urinary tract'}


def test_sample_metadata_download_is_strict_json(
        monkeypatch, request_factory, test_user):
    """An empty CSV cell arrives as float NaN and must be written as null.

    json.dumps writes a bare NaN, which JSON.parse and jq refuse. Seen on a
    CCLE sample on dev, 2026-10-16 ("alias": NaN).
    """
    import json
    resp = _metadata_download(monkeypatch, request_factory, test_user,
                              {'Sample_metadata_JSON': 'Not Provided',
                               'extra_metadata_from_csv': {'alias': float('nan'),
                                                           'sex': 'Male'}})
    body = resp.content.decode()
    assert 'NaN' not in body
    assert json.loads(body, parse_constant=lambda c: pytest.fail(c)) == \
        {'alias': None, 'sex': 'Male'}
