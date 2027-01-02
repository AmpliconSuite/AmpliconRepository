"""
Integration tests for project creation and editing.

Uses test_datasets/one_amprepo_sample.tar.gz and test_datasets/one_amprepo_sample.xlsx.

All projects created during a test are fully cleaned up in a finally block
regardless of whether the test passed or failed:
  - MongoDB document is hard-deleted
  - tmp/{project_id}/ directory is removed from disk
  - S3 object is deleted when USE_S3_DOWNLOADS is True
"""

import io
import os
import zipfile
from collections import Counter

import pytest

from caper import project_samples
from conftest import (
    _build_create_request,
    _build_edit_request,
    _cleanup_project,
    _download_bytes,
    _poll_until_finished,
    _project_id_from_redirect,
    DATASET_AC2_FAN_TAR,
    DATASET_AC2_HG38_TAR,
    DATASET_AC2_TAR,
    DATASET_CORAL_TAR,
    DATASET_SMALL_TAR,
    DATASET_SMALL_XLSX,
    POLL_TIMEOUT,
)


# ---------------------------------------------------------------------------
# AmpliconClassifier 2.0 / AmpliconSuiteAggregator 7 compatibility
# ---------------------------------------------------------------------------

@pytest.mark.slow
@pytest.mark.integration
def test_create_ac2_project(
        request_factory, test_user, mongo_collection, monkeypatch):
    """An AC 2.0 unaggregated archive must complete normal project creation.

    Nine GRCh37 glioma samples, committed as test_data/ac2_nine_samples.tar.gz.
    See test_data/README.md for what is in it and how to rebuild it.
    """
    from django.conf import settings
    from caper.views import create_project, fs_handle

    archive_path = DATASET_AC2_TAR
    assert os.path.exists(archive_path), f'Missing test dataset: {archive_path}'

    monkeypatch.setattr(settings, 'USE_S3_DOWNLOADS', False)
    project_name = 'pytest_AC2_compatibility'
    request, handles = _build_create_request(
        request_factory,
        test_user,
        project_name,
        tar_path=archive_path,
    )
    project_id = None

    try:
        response = create_project(request)
        project_id = _project_id_from_redirect(response)
        assert project_id, f'No project ID in redirect: {response!r}'

        doc = _poll_until_finished(mongo_collection, project_id)
        assert doc is not None, 'AC 2.0 project did not finish before timeout'
        assert not doc.get('aggregation_failed'), doc.get('error_message')
        assert doc.get('sample_count') == 9
        assert len(project_samples.rows(doc)) == 9

        features = [
            feature
            for sample_features in project_samples.rows(doc).values()
            for feature in sample_features
        ]
        assert len(features) == 11
        assert {feature['Classification'] for feature in features} == {'ecDNA', 'FAN'}
        assert {feature['Reference_version'] for feature in features} == {'GRCh37'}
        assert all('Sample_name' in feature for feature in features)
        assert all('Feature_ID' in feature for feature in features)

        reconstruction_features = [
            feature for feature in features
            if feature.get('Reconstruction_directory') != 'Not Provided'
        ]
        assert reconstruction_features
        assert all(
            feature['AA_directory'] == feature['Reconstruction_directory']
            for feature in reconstruction_features
        )
        assert all(
            fs_handle.exists(feature['Reconstruction_directory'])
            for feature in reconstruction_features
        )

        graph_image_features = [
            feature for feature in features
            if feature.get('Graph_PNG_file') != 'Not Provided'
        ]
        assert graph_image_features
        assert all(
            feature['AA_PNG_file'] == feature['Graph_PNG_file']
            for feature in graph_image_features
        )
    finally:
        for handle in handles:
            handle.close()
        if project_id:
            _cleanup_project(mongo_collection, project_id)


@pytest.mark.slow
@pytest.mark.integration
def test_create_ac2_fan_project(
        request_factory, test_user, mongo_collection, monkeypatch):
    """FAN feature rows from AC 2.0 must survive normal project creation.

    FAN is the classification AC 2.0 added, so it is the one most likely to be
    dropped by code that predates it. Five GLASS tumour/normal pairs, one FAN
    feature each, committed as test_data/ac2_five_fan_samples.tar.gz. It is the
    only fixture carrying a full AmpliconSuite-pipeline sample directory --
    cnvkit output and the run/sample metadata JSONs -- so it is also what pins
    the tool versions read out of those files.
    """
    from django.conf import settings
    from caper.views import create_project

    archive_path = DATASET_AC2_FAN_TAR
    assert os.path.exists(archive_path), f'Missing test dataset: {archive_path}'

    monkeypatch.setattr(settings, 'USE_S3_DOWNLOADS', False)
    request, handles = _build_create_request(
        request_factory,
        test_user,
        'pytest_AC2_FAN_compatibility',
        tar_path=archive_path,
    )
    project_id = None

    try:
        response = create_project(request)
        project_id = _project_id_from_redirect(response)
        assert project_id, f'No project ID in redirect: {response!r}'

        doc = _poll_until_finished(mongo_collection, project_id)
        assert doc is not None, 'AC 2.0 FAN project did not finish before timeout'
        assert not doc.get('aggregation_failed'), doc.get('error_message')
        assert doc.get('sample_count') == 5
        assert len(project_samples.rows(doc)) == 5

        features = [
            feature
            for sample_features in project_samples.rows(doc).values()
            for feature in sample_features
        ]
        assert len(features) == 13
        fan_features = [
            feature for feature in features
            if feature.get('Classification') == 'FAN'
        ]
        assert len(fan_features) == 5
        assert len({feature['Sample_name'] for feature in fan_features}) == 5
        assert 'FAN' in doc.get('Classification', [])

        # Read out of the per-sample metadata JSONs, which only this fixture has.
        assert doc.get('AC_version') == '2.0.0'
        assert doc.get('AA_version') == '1.3.r2'
    finally:
        for handle in handles:
            handle.close()
        if project_id:
            _cleanup_project(mongo_collection, project_id)


@pytest.mark.slow
@pytest.mark.integration
def test_create_ac2_hg38_project(
        request_factory, test_user, mongo_collection, monkeypatch):
    """A mixed-classification AC 2.0 hg38 archive must remain ingestible.

    Four breast and neuroblastoma cell lines chosen because between them they
    carry every classification AC 2.0 emits -- ecDNA, BFB, FAN, Linear and
    Complex-non-cyclic -- against GRCh38. Committed as
    test_data/ac2_four_samples_hg38.tar.gz; see test_data/README.md.
    """
    from django.conf import settings
    from caper.views import create_project

    archive_path = DATASET_AC2_HG38_TAR
    assert os.path.exists(archive_path), f'Missing test dataset: {archive_path}'

    monkeypatch.setattr(settings, 'USE_S3_DOWNLOADS', False)
    request, handles = _build_create_request(
        request_factory,
        test_user,
        'pytest_AC2_hg38_compatibility',
        tar_path=archive_path,
    )
    project_id = None

    try:
        response = create_project(request)
        project_id = _project_id_from_redirect(response)
        assert project_id, f'No project ID in redirect: {response!r}'

        doc = _poll_until_finished(mongo_collection, project_id)
        assert doc is not None, 'AC 2.0 hg38 project did not finish before timeout'
        assert not doc.get('aggregation_failed'), doc.get('error_message')
        assert doc.get('sample_count') == 4
        assert len(project_samples.rows(doc)) == 4

        features = [
            feature
            for sample_features in project_samples.rows(doc).values()
            for feature in sample_features
        ]
        assert len(features) == 33
        classification_counts = {
            classification: sum(
                feature.get('Classification') == classification
                for feature in features
            )
            for classification in {'ecDNA', 'FAN', 'BFB', 'Linear', 'Complex-non-cyclic'}
        }
        assert classification_counts == {
            'ecDNA': 9,
            'FAN': 3,
            'BFB': 5,
            'Linear': 13,
            'Complex-non-cyclic': 3,
        }
        assert {feature['Reference_version'] for feature in features} == {'GRCh38'}
    finally:
        for handle in handles:
            handle.close()
        if project_id:
            _cleanup_project(mongo_collection, project_id)


@pytest.mark.slow
@pytest.mark.integration
def test_create_coral_ac2_project(
        request_factory, test_user, mongo_collection, monkeypatch):
    """CoRAL reconstructions must be identified and versioned distinctly from AA.

    Runs against test_data/coral_four_samples.tar.gz, which is committed with the
    repository -- four cell lines, seven amplicons, and the AmpliconClassifier 2.0
    run over them. It used to need a 250 MB archive named by an environment
    variable, which meant the test skipped for everyone who did not have that
    archive, which was everyone but its author. See test_data/README.md for how
    the fixture was cut down and how to rebuild it.
    """
    from django.conf import settings
    from caper.views import create_project, sample_download

    assert os.path.exists(DATASET_CORAL_TAR), f'Missing test dataset: {DATASET_CORAL_TAR}'

    monkeypatch.setattr(settings, 'USE_S3_DOWNLOADS', False)
    request, handles = _build_create_request(
        request_factory,
        test_user,
        'pytest_CoRAL_compatibility',
        tar_path=DATASET_CORAL_TAR,
    )
    project_id = None

    try:
        response = create_project(request)
        project_id = _project_id_from_redirect(response)
        doc = _poll_until_finished(mongo_collection, project_id)

        assert doc and not doc.get('aggregation_failed'), doc.get('error_message') if doc else None
        assert doc.get('sample_count') == 4
        assert doc.get('Reconstruction_tools') == 'CoRAL'
        assert doc.get('CoRAL_version') == '2.2.0'
        # No AA anywhere in this project, so nothing should claim an AA version.
        assert doc.get('AA_version') in (None, 'NA', '')

        features = [
            feature
            for sample_features in project_samples.rows(doc).values()
            for feature in sample_features
        ]
        assert len(features) == 7
        assert {feature.get('Sample_name') for feature in features} == {
            'GBM39EC', 'H2009', 'HCC1395', 'TR14'}
        assert {feature.get('Reconstruction_tool') for feature in features} == {'CoRAL'}
        assert {feature.get('Reconstruction_version') for feature in features} == {'2.2.0'}
        assert {feature.get('Reference_version') for feature in features} == {'GRCh38'}
        assert Counter(f.get('Classification') for f in features) == {
            'ecDNA': 6, 'Linear': 1}
        assert all(feature.get('Graph_PNG_file') != 'Not Provided' for feature in features)
        assert all(feature.get('Cycles_PNG_file') != 'Not Provided' for feature in features)
        # The cnvkit output travels with a CoRAL run and is what these come from.
        assert all(feature.get('CNV_BED_file') != 'Not Provided' for feature in features)

        first_run = next(iter(project_samples.rows(doc).values()))
        sample_name = first_run[0]['Sample_name']
        download_request = request_factory.get(
            f'/project/{project_id}/sample/{sample_name}/download')
        download_request.user = test_user
        download_response = sample_download(download_request, project_id, sample_name)
        assert download_response.status_code == 200
        with zipfile.ZipFile(io.BytesIO(_download_bytes(download_response))) as archive:
            names = archive.namelist()
            assert any(name.endswith('_cycles.png') for name in names)
            assert any(
                name.endswith('.png') and not name.endswith('_cycles.png')
                for name in names
            )
            assert any(name.endswith('_reconstruction_results.tar.gz') for name in names)
    finally:
        for handle in handles:
            handle.close()
        if project_id:
            _cleanup_project(mongo_collection, project_id)


# ---------------------------------------------------------------------------
# Issue #561 — numeric sample names in metadata sheet never matched
# ---------------------------------------------------------------------------

@pytest.mark.integration
def test_numeric_sample_names_metadata_lookup():
    """
    Issue #561: _build_metadata_lookup_from_dataframe must produce string keys
    even when pandas infers the sample_name column as int64/float64.
    """
    import pandas as pd
    from caper.extra_metadata import _build_metadata_lookup_from_dataframe, _apply_metadata_to_runs

    # Simulate what pandas does when it reads an all-numeric sample_name column
    # without dtype=str — infers int64.
    df = pd.DataFrame({
        'sample_name': pd.array([123, 456], dtype='int64'),
        'Cancer_type': ['GBM', 'Lung'],
    })

    lookup = _build_metadata_lookup_from_dataframe(df)

    assert '123' in lookup, "String key '123' must be present in lookup"
    assert '456' in lookup, "String key '456' must be present in lookup"
    assert 123 not in lookup, "Integer key 123 must not appear (would never match MongoDB)"

    # Also verify the lookup correctly applies to a sample stored with a string name
    runs = {'run1': [{'Sample_name': '123', 'Features': []}]}
    n_updated = _apply_metadata_to_runs(runs, lookup)
    assert n_updated == 1, "Exactly one sample should be updated"
    assert runs['run1'][0].get('Cancer_type') == 'GBM'


@pytest.mark.integration
def test_leading_zero_sample_names_preserved_via_dtype_str():
    """
    Issue #561 edge case: _read_metadata_file must use dtype=str so that
    sample names like '053' are not coerced to 53 by pandas.
    """
    from django.core.files.uploadedfile import SimpleUploadedFile
    from caper.extra_metadata import _read_metadata_file, _build_metadata_lookup_from_dataframe

    csv_bytes = b"sample_name,Cancer_type\n053,GBM\n007,Lung\n"
    metadata_file = SimpleUploadedFile("metadata.csv", csv_bytes, content_type="text/csv")

    df = _read_metadata_file(metadata_file=metadata_file)
    lookup = _build_metadata_lookup_from_dataframe(df)

    assert '053' in lookup, "Leading-zero name '053' must be preserved by dtype=str read"
    assert '007' in lookup, "Leading-zero name '007' must be preserved by dtype=str read"
    assert '53' not in lookup, "'53' must not appear — would mean int coercion happened"
    assert '7' not in lookup, "'7' must not appear — would mean int coercion happened"


# ---------------------------------------------------------------------------
# Issue #510 — adding metadata must not create a new project version
# ---------------------------------------------------------------------------

def _post_metadata_sheet(request_factory, user, collection, project_id, csv_bytes):
    """Submit only a metadata sheet through the project edit page, as its form does."""
    from unittest.mock import patch
    from bson.objectid import ObjectId
    from django.core.files.uploadedfile import SimpleUploadedFile
    from caper.views import edit_project_page

    project = collection.find_one({'_id': ObjectId(project_id)})
    req = request_factory.post(f'/project/{project_id}/edit', data={
        'project_name': project['project_name'], 'description': project.get('description', ''),
        'private': project['private'], 'publication_link': project.get('publication_link', ''),
        'project_members': ', '.join(project.get('project_members', [])), 'alias': '',
        'accept_license': 'on',
        'metadataFile': SimpleUploadedFile('metadata.csv', csv_bytes, content_type='text/csv')})
    req.user = user
    with patch('caper.views.get_one_project', return_value=project):
        return edit_project_page(req, project_name=project_id)


def _metadata_test_project(collection, user, name, runs):
    doc = {
        'project_name': name,
        'creator': user.username,
        'project_members': [user.username],
        'description': 'metadata test',
        'publication_link': '',
        'private': 'private',
        'delete': False,
        'current': True,
        'FINISHED?': True,
        'previous_versions': [],
        'runs': runs,
    }
    # The edit page derives the project's oncogenes and classes from its rows.
    for rows in runs.values():
        for i, row in enumerate(rows):
            row.setdefault('Feature_ID', f"{row['Sample_name']}_amplicon{i + 1}_ecDNA_1")
            row.setdefault('Oncogenes', ['MYC'])
            row.setdefault('Classification', 'ecDNA')
    oid = collection.insert_one(doc).inserted_id
    collection.update_one({'_id': oid}, {'$set': {'linkid': str(oid)}})
    return str(oid)


@pytest.mark.integration
def test_metadata_upload_does_not_create_new_version(request_factory, test_user, mongo_collection):
    """
    Issue #510: a metadata sheet uploaded on the edit page updates 'runs' in
    place -- 'previous_versions' must remain unchanged.
    """
    from bson.objectid import ObjectId

    project_id = _metadata_test_project(
        mongo_collection, test_user, 'Issue510_MetaVersionTest',
        {'run1': [{'Sample_name': 'TestSample', 'Features': []}]})
    try:
        response = _post_metadata_sheet(request_factory, test_user, mongo_collection, project_id,
                                        b"sample_name,Cancer_type\nTestSample,GBM\n")
        assert response.status_code == 302, response.status_code

        updated = mongo_collection.find_one({'_id': ObjectId(project_id)})
        assert updated is not None
        assert updated.get('previous_versions', []) == [], \
            "a metadata upload must not add entries to previous_versions (Issue #510)"
        assert mongo_collection.count_documents({'project_name': 'Issue510_MetaVersionTest'}) == 1, \
            "a metadata upload must not create another project document (Issue #510)"

        sample = project_samples.rows(updated)['run1'][0]
        assert sample.get('Cancer_type') == 'GBM', \
            "Cancer_type from metadata sheet must be applied to the matching sample"
    finally:
        # Not a bare delete_one: the edit reindexes the project, and a
        # document deleted around the lifecycle hooks leaves its index rows
        # behind -- six orphans per full run, and /features/ answering 503
        # on dev after the 2026-09-16 deploy until someone rebuilt the index.
        _cleanup_project(mongo_collection, project_id)


@pytest.mark.parametrize('route', ['add_metadata', 'process_metadata'])
def test_legacy_metadata_routes_are_gone(route):
    """Metadata is uploaded on the project edit page only; the old standalone page is removed."""
    from django.urls import Resolver404, resolve
    with pytest.raises(Resolver404):
        resolve(f'/project/0123456789abcdef01234567/{route}')


# ---------------------------------------------------------------------------
# Issue #551 — reaggregating a project destroys previously loaded metadata
# ---------------------------------------------------------------------------

@pytest.mark.integration
def test_reaggregation_reapplies_old_metadata():
    """
    Issue #551: process_metadata_no_request called with only old_extra_metadata
    (no new file) must reapply stored metadata to samples in clean post-aggregation runs.

    This is the core of the fix: after the aggregator produces fresh, metadata-free
    runs, the stored metadata dict must be merged back in.
    """
    from caper.extra_metadata import process_metadata_no_request

    # Simulate fresh runs produced by the aggregator — no metadata attached
    clean_runs = {
        'run1': [{'Sample_name': 'Sample_001', 'Features': []}]
    }

    # Metadata that was on the project before reaggregation
    old_extra_metadata = {
        'Sample_001': {
            'Cancer_type': 'GBM',
            'custom_field': 'keep_me',
        }
    }

    updated_runs = process_metadata_no_request(
        clean_runs, old_extra_metadata=old_extra_metadata
    )

    sample = updated_runs['run1'][0]
    assert sample.get('extra_metadata_from_csv', {}).get('Cancer_type') == 'GBM', \
        "Cancer_type must be reapplied after reaggregation (Issue #551)"
    assert sample.get('extra_metadata_from_csv', {}).get('custom_field') == 'keep_me', \
        "Custom fields must survive reaggregation (Issue #551)"


@pytest.mark.integration
def test_reaggregation_does_not_affect_samples_missing_from_old_metadata():
    """
    Issue #551 edge case: samples that had NO metadata before reaggregation
    must not have metadata injected onto them.
    """
    from caper.extra_metadata import process_metadata_no_request

    clean_runs = {
        'run1': [
            {'Sample_name': 'Sample_with_meta',    'Features': []},
            {'Sample_name': 'Sample_without_meta', 'Features': []},
        ]
    }

    old_extra_metadata = {
        'Sample_with_meta': {'Cancer_type': 'Lung'}
    }

    updated_runs = process_metadata_no_request(
        clean_runs, old_extra_metadata=old_extra_metadata
    )

    samples = updated_runs['run1']
    with_meta    = next(s for s in samples if s['Sample_name'] == 'Sample_with_meta')
    without_meta = next(s for s in samples if s['Sample_name'] == 'Sample_without_meta')

    assert with_meta.get('extra_metadata_from_csv', {}).get('Cancer_type') == 'Lung'
    assert 'extra_metadata_from_csv' not in without_meta, \
        "Samples absent from old_extra_metadata must not have metadata added"


# ---------------------------------------------------------------------------
# Issue #519 — metadata matching fails when sample_name_alias column is present
# ---------------------------------------------------------------------------

@pytest.mark.integration
def test_alias_lookup_built_from_metadata_sheet():
    """
    Issue #519: _build_metadata_lookup_from_dataframe must index rows by BOTH
    sample_name and sample_name_alias so that metadata can be matched by either name.
    """
    import pandas as pd
    from caper.extra_metadata import _build_metadata_lookup_from_dataframe

    df = pd.DataFrame({
        'sample_name':       ['Sample_001'],
        'sample_name_alias': ['Renamed_001'],
        'Cancer_type':       ['GBM'],
    })

    lookup = _build_metadata_lookup_from_dataframe(df)

    assert 'Sample_001' in lookup,  "Original sample_name must be a lookup key"
    assert 'Renamed_001' in lookup, "sample_name_alias must also be a lookup key"
    assert lookup['Sample_001']['Cancer_type'] == 'GBM'
    assert lookup['Renamed_001']['Cancer_type'] == 'GBM'


@pytest.mark.integration
def test_metadata_applied_to_already_renamed_sample():
    """
    Issue #519: if a sample has already been renamed to its alias (e.g. after a
    previous metadata upload), a subsequent apply using the SAME sheet must still
    match the sample by its current (alias) name.
    """
    import pandas as pd
    from caper.extra_metadata import (
        _build_metadata_lookup_from_dataframe, _apply_metadata_to_runs
    )

    # Sample is already stored under the alias name (post-rename state)
    runs = {'run1': [{'Sample_name': 'Renamed_001', 'Features': []}]}

    df = pd.DataFrame({
        'sample_name':       ['Sample_001'],
        'sample_name_alias': ['Renamed_001'],
        'Cancer_type':       ['GBM'],
    })
    lookup = _build_metadata_lookup_from_dataframe(df)

    n_updated = _apply_metadata_to_runs(runs, lookup)

    assert n_updated == 1, "Sample should be matched via its alias name"
    sample = runs['run1'][0]
    assert sample['Sample_name'] == 'Renamed_001', \
        "Applying metadata without remapping must not change the current sample name"
    assert sample.get('Cancer_type') == 'GBM', \
        "Cancer_type must be applied when matching by alias (Issue #519)"
    assert sample['extra_metadata_from_csv'].get('original_sample_name') == 'Sample_001', \
        "The source sample_name must be retained for future project replacements"


@pytest.mark.integration
def test_rename_via_alias_and_metadata_applied_together():
    """
    Issue #519: when remap_name_to_alias=True, the sample must be renamed to the
    alias AND all other metadata columns must be applied in the same pass.
    """
    from caper.extra_metadata import (
        _build_metadata_lookup_from_dataframe, _apply_metadata_to_runs
    )
    import pandas as pd

    runs = {'run1': [{'Sample_name': 'Sample_001', 'Features': []}]}

    df = pd.DataFrame({
        'sample_name':       ['Sample_001'],
        'sample_name_alias': ['New_Name'],
        'Cancer_type':       ['Lung'],
        'custom_col':        ['value_x'],
    })
    lookup = _build_metadata_lookup_from_dataframe(df)

    n_updated = _apply_metadata_to_runs(runs, lookup, remap_name_to_alias=True)

    sample = runs['run1'][0]
    assert n_updated == 1
    assert sample['Sample_name'] == 'New_Name', \
        "Sample must be renamed to sample_name_alias when remap=True"
    assert sample.get('Cancer_type') == 'Lung', \
        "Cancer_type must be applied in the same pass as the rename"
    assert sample['extra_metadata_from_csv'].get('custom_col') == 'value_x', \
        "Custom columns must survive alongside the rename (Issue #519)"
    assert sample['extra_metadata_from_csv'].get('original_sample_name') == 'Sample_001', \
        "Remapping must preserve the original sample identity"


@pytest.mark.integration
def test_retained_metadata_matches_replacement_by_original_name_without_remap():
    """Retained metadata must attach to fresh canonical names without renaming them."""
    from caper.extra_metadata import process_metadata_no_request

    replacement_runs = {
        'run1': [{'Sample_name': 'Sample_001', 'Features': []}]
    }
    retained_metadata = {
        # The previous project was remapped, so its current-name key is the alias.
        'Renamed_001': {
            'original_sample_name': 'Sample_001',
            'sample_name_alias': 'Renamed_001',
            'Cancer_type': 'GBM',
        }
    }

    updated_runs = process_metadata_no_request(
        replacement_runs,
        old_extra_metadata=retained_metadata,
        remap_name_to_alias=False,
    )

    sample = updated_runs['run1'][0]
    assert sample['Sample_name'] == 'Sample_001'
    assert sample['Cancer_type'] == 'GBM'
    assert sample['extra_metadata_from_csv']['sample_name_alias'] == 'Renamed_001'


@pytest.mark.integration
def test_retained_metadata_can_remap_replacement_from_original_name():
    """The retained original-to-alias identity must support an explicit re-remap."""
    from caper.extra_metadata import process_metadata_no_request

    replacement_runs = {
        'run1': [{'Sample_name': 'Sample_001', 'Features': []}]
    }
    retained_metadata = {
        'Renamed_001': {
            'original_sample_name': 'Sample_001',
            'sample_name_alias': 'Renamed_001',
            'Cancer_type': 'GBM',
        }
    }

    updated_runs = process_metadata_no_request(
        replacement_runs,
        old_extra_metadata=retained_metadata,
        remap_name_to_alias=True,
    )

    sample = updated_runs['run1'][0]
    assert sample['Sample_name'] == 'Renamed_001'
    assert sample['Cancer_type'] == 'GBM'


@pytest.mark.integration
def test_retained_name_map_uses_original_sample_name(tmp_path):
    """A replacement name map must be original -> alias, never alias -> alias."""
    from caper.views import create_name_map_from_old_metadata

    retained_metadata = {
        'Renamed_001': {
            'original_sample_name': 'Sample_001',
            'sample_name_alias': 'Renamed_001',
        }
    }

    name_map_path = create_name_map_from_old_metadata(
        retained_metadata, str(tmp_path)
    )

    assert name_map_path is not None
    with open(name_map_path) as name_map:
        assert name_map.read() == 'Sample_001\tRenamed_001\n'


@pytest.mark.integration
def test_legacy_alias_only_metadata_does_not_create_identity_name_map(tmp_path):
    """Legacy alias-only state cannot safely reconstruct the original identity."""
    from caper.views import create_name_map_from_old_metadata

    retained_metadata = {
        'Renamed_001': {'sample_name_alias': 'Renamed_001'}
    }

    assert create_name_map_from_old_metadata(
        retained_metadata, str(tmp_path)
    ) is None


@pytest.mark.integration
def test_downloaded_metadata_name_map_prefers_original_sample_name(tmp_path):
    """A round-tripped metadata table must not turn alias -> alias into a map."""
    from django.core.files.uploadedfile import SimpleUploadedFile
    from caper.views import create_name_map_from_metadata

    metadata_file = SimpleUploadedFile(
        'metadata.csv',
        (
            b'sample_name,original_sample_name,sample_name_alias,cancer_type\n'
            b'Renamed_001,Sample_001,Renamed_001,GBM\n'
        ),
        content_type='text/csv',
    )

    name_map_path = create_name_map_from_metadata(
        metadata_file, str(tmp_path)
    )

    assert name_map_path is not None
    with open(name_map_path) as name_map:
        assert name_map.read() == 'Sample_001\tRenamed_001\n'


@pytest.mark.integration
def test_edit_context_reoffers_previously_enabled_retained_remap():
    from caper.views import get_metadata_remap_edit_context

    project = {
        'sample_name_remap_enabled': True,
        'runs': {
            'run1': [{
                'Sample_name': 'Renamed_001',
                'extra_metadata_from_csv': {
                    'original_sample_name': 'Sample_001',
                    'sample_name_alias': 'Renamed_001',
                },
            }],
        },
    }

    context = get_metadata_remap_edit_context(project)

    assert context['old_metadata_has_alias'] is True
    assert context['sample_name_remap_enabled'] is True
    assert context['old_metadata_alias_requires_reupload'] is False


@pytest.mark.integration
def test_edit_context_flags_legacy_alias_metadata_for_reupload():
    from caper.views import get_metadata_remap_edit_context

    project = {
        'runs': {
            'run1': [{
                'Sample_name': 'Renamed_001',
                'extra_metadata_from_csv': {
                    'sample_name_alias': 'Renamed_001',
                },
            }],
        },
    }

    context = get_metadata_remap_edit_context(project)

    assert context['old_metadata_has_alias'] is False
    assert context['sample_name_remap_enabled'] is False
    assert context['old_metadata_alias_requires_reupload'] is True


# ---------------------------------------------------------------------------
# Issue #508 — samples absent from a new metadata sheet lose existing metadata
# ---------------------------------------------------------------------------

@pytest.mark.integration
def test_unlisted_sample_keeps_existing_metadata():
    """
    Issue #508: _apply_metadata_to_runs must leave the existing extra_metadata_from_csv
    of samples that are NOT in the new metadata sheet completely untouched.
    """
    import pandas as pd
    from caper.extra_metadata import (
        _build_metadata_lookup_from_dataframe, _apply_metadata_to_runs
    )

    # Two samples; Sample_A already has metadata from a previous upload
    runs = {
        'run1': [
            {
                'Sample_name': 'Sample_A',
                'Features': [],
                'extra_metadata_from_csv': {
                    'Cancer_type': 'Lung',
                    'custom_field': 'do_not_delete',
                },
                'Cancer_type': 'Lung',
            },
            {'Sample_name': 'Sample_B', 'Features': []},
        ]
    }

    # New sheet only covers Sample_B
    df = pd.DataFrame({
        'sample_name': ['Sample_B'],
        'Cancer_type': ['GBM'],
    })
    lookup = _build_metadata_lookup_from_dataframe(df)

    n_updated = _apply_metadata_to_runs(runs, lookup)

    sample_a = next(s for s in runs['run1'] if s['Sample_name'] == 'Sample_A')
    sample_b = next(s for s in runs['run1'] if s['Sample_name'] == 'Sample_B')

    # Sample_B got the new metadata
    assert n_updated == 1
    assert sample_b.get('Cancer_type') == 'GBM'

    # Sample_A's existing metadata must be untouched (Issue #508)
    assert sample_a.get('Cancer_type') == 'Lung', \
        "Sample_A top-level Cancer_type must not be cleared"
    assert sample_a['extra_metadata_from_csv'].get('Cancer_type') == 'Lung', \
        "Sample_A Cancer_type in extra_metadata_from_csv must not be cleared (Issue #508)"
    assert sample_a['extra_metadata_from_csv'].get('custom_field') == 'do_not_delete', \
        "Sample_A custom_field must not be cleared (Issue #508)"


@pytest.mark.integration
def test_metadata_upload_preserves_unlisted_samples_via_mongodb(
        request_factory, test_user, mongo_collection):
    """
    Issue #508 integration: after an edit-page metadata upload that only lists
    one of two samples, the other sample's metadata must survive in MongoDB.
    """
    from bson.objectid import ObjectId

    project_id = _metadata_test_project(
        mongo_collection, test_user, 'Issue508_UnlistedSampleTest',
        {'run1': [
            {'Sample_name': 'Sample_A', 'Features': [],
             'extra_metadata_from_csv': {'Cancer_type': 'Lung'}, 'Cancer_type': 'Lung'},
            {'Sample_name': 'Sample_B', 'Features': []},
        ]})
    try:
        # Sheet only lists Sample_B
        response = _post_metadata_sheet(request_factory, test_user, mongo_collection, project_id,
                                        b"sample_name,Cancer_type\nSample_B,GBM\n")
        assert response.status_code == 302, response.status_code

        updated = mongo_collection.find_one({'_id': ObjectId(project_id)})
        samples = project_samples.rows(updated)['run1']
        sample_a = next(s for s in samples if s['Sample_name'] == 'Sample_A')
        sample_b = next(s for s in samples if s['Sample_name'] == 'Sample_B')

        assert sample_b.get('Cancer_type') == 'GBM'
        assert sample_a.get('extra_metadata_from_csv', {}).get('Cancer_type') == 'Lung', \
            "Sample_A Cancer_type must survive a partial metadata upload (Issue #508)"
    finally:
        # Not a bare delete_one: the edit reindexes the project; see above.
        _cleanup_project(mongo_collection, project_id)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@pytest.mark.slow
@pytest.mark.integration
def test_create_tar_only(request_factory, test_user, mongo_collection, tar_file):
    """Create a project with the tar.gz only — expects aggregation to succeed."""
    from caper.views import create_project
    created_ids = []

    request, handles = _build_create_request(
        request_factory, test_user, 'PyTest1_TarOnly', tar_path=tar_file)
    try:
        response = create_project(request)
    finally:
        for h in handles:
            h.close()

    assert response.status_code in (301, 302), \
        f"Expected redirect, got {response.status_code}"

    project_id = _project_id_from_redirect(response)
    assert project_id, "Could not parse project_id from redirect"
    created_ids.append(project_id)

    try:
        doc = _poll_until_finished(mongo_collection, project_id)
        assert doc is not None, f"Timed out waiting for aggregation ({POLL_TIMEOUT}s)"
        assert not doc.get('aggregation_failed'), \
            f"Aggregation failed: {doc.get('error_message', '(no message)')}"
        assert doc.get('FINISHED?'), "Project did not set FINISHED?=True"
        assert doc.get('sample_count', 0) > 0, "Project has no samples"
    finally:
        for pid in created_ids:
            _cleanup_project(mongo_collection, pid)


@pytest.mark.slow
@pytest.mark.integration
def test_create_tar_and_metadata_no_remap(
        request_factory, test_user, mongo_collection, tar_file, xlsx_file):
    """Create with tar + metadata xlsx, remap_sample_names=False — expects success."""
    from caper.views import create_project
    created_ids = []

    request, handles = _build_create_request(
        request_factory, test_user, 'PyTest2_TarMetadataNoRemap',
        tar_path=tar_file, xlsx_path=xlsx_file, remap=False)
    try:
        response = create_project(request)
    finally:
        for h in handles:
            h.close()

    assert response.status_code in (301, 302), \
        f"Expected redirect, got {response.status_code}"

    project_id = _project_id_from_redirect(response)
    assert project_id, "Could not parse project_id from redirect"
    created_ids.append(project_id)

    try:
        doc = _poll_until_finished(mongo_collection, project_id)
        assert doc is not None, f"Timed out waiting for aggregation ({POLL_TIMEOUT}s)"
        assert not doc.get('aggregation_failed'), \
            f"Aggregation failed: {doc.get('error_message', '(no message)')}"
        assert doc.get('FINISHED?'), "Project did not set FINISHED?=True"
        assert doc.get('sample_count', 0) > 0, "Project has no samples"
    finally:
        for pid in created_ids:
            _cleanup_project(mongo_collection, pid)


@pytest.mark.slow
@pytest.mark.integration
def test_create_tar_and_metadata_with_remap(
        request_factory, test_user, mongo_collection, tar_file, xlsx_file):
    """
    Create with tar + metadata xlsx, remap_sample_names=True.

    Aggregation must succeed. A failure reports both the aggregator error and
    the configured AGGREGATOR_DEV_PATH so environment problems are visible.
    """
    from caper.views import create_project
    created_ids = []

    request, handles = _build_create_request(
        request_factory, test_user, 'PyTest3_TarMetadataWithRemap',
        tar_path=tar_file, xlsx_path=xlsx_file, remap=True)
    try:
        response = create_project(request)
    finally:
        for h in handles:
            h.close()

    assert response.status_code in (301, 302), \
        f"Expected redirect, got {response.status_code}"

    project_id = _project_id_from_redirect(response)
    assert project_id, "Could not parse project_id from redirect"
    created_ids.append(project_id)

    try:
        doc = _poll_until_finished(mongo_collection, project_id)
        assert doc is not None, f"Timed out waiting for aggregation ({POLL_TIMEOUT}s)"

        assert not doc.get('aggregation_failed'), (
            f"Aggregation failed: {doc.get('error_message', '(none)')} "
            f"(AGGREGATOR_DEV_PATH="
            f"{os.environ.get('AGGREGATOR_DEV_PATH', '(not set)')})"
        )

        assert doc.get('FINISHED?'), "Project did not set FINISHED?=True"
        assert doc.get('sample_count', 0) > 0, "Project has no samples"
    finally:
        for pid in created_ids:
            _cleanup_project(mongo_collection, pid)


@pytest.mark.slow
@pytest.mark.integration
def test_create_then_edit_with_remap(
        request_factory, test_user, mongo_collection, tar_file, xlsx_file):
    """
    Create a project (tar only), then edit it adding metadata + remap=True.

    Both steps must succeed. A reaggregation failure is a real failure: the
    error message and the aggregator in use are reported so it can be told
    apart from an environment problem.
    """
    from caper.views import create_project, edit_project_page
    created_ids = []

    # --- Step A: create ---
    request, handles = _build_create_request(
        request_factory, test_user, 'PyTest4_CreateThenEdit', tar_path=tar_file)
    try:
        response = create_project(request)
    finally:
        for h in handles:
            h.close()

    assert response.status_code in (301, 302), \
        f"[Create] Expected redirect, got {response.status_code}"

    project_id = _project_id_from_redirect(response)
    assert project_id, "[Create] Could not parse project_id from redirect"
    created_ids.append(project_id)

    doc = _poll_until_finished(mongo_collection, project_id)
    assert doc is not None, f"[Create] Timed out waiting for aggregation ({POLL_TIMEOUT}s)"
    assert not doc.get('aggregation_failed'), \
        f"[Create] Aggregation failed: {doc.get('error_message', '(no message)')}"
    assert doc.get('FINISHED?'), "[Create] Project did not set FINISHED?=True"

    # --- Step B: edit ---
    edit_request, edit_handles = _build_edit_request(
        request_factory, test_user, project_id, xlsx_path=xlsx_file, remap=True)
    try:
        edit_response = edit_project_page(edit_request, project_name=project_id)
    finally:
        for h in edit_handles:
            h.close()

    assert edit_response.status_code in (301, 302), \
        f"[Edit] Expected redirect, got {edit_response.status_code}"

    edit_target_id = _project_id_from_redirect(edit_response)
    poll_id = edit_target_id if (edit_target_id and edit_target_id != project_id) else project_id
    if edit_target_id and edit_target_id != project_id:
        created_ids.append(edit_target_id)

    try:
        edited_doc = _poll_until_finished(mongo_collection, poll_id)
        assert edited_doc is not None, \
            f"[Edit] Timed out waiting for aggregation ({POLL_TIMEOUT}s)"

        assert not edited_doc.get('aggregation_failed'), (
            f"[Edit] Reaggregation failed: {edited_doc.get('error_message', '(none)')} "
            f"(AGGREGATOR_DEV_PATH="
            f"{os.environ.get('AGGREGATOR_DEV_PATH', '(not set)')})"
        )

        assert edited_doc.get('FINISHED?'), "[Edit] Project did not set FINISHED?=True"
        assert edited_doc.get('sample_count', 0) > 0, "[Edit] Project has no samples"
    finally:
        for pid in created_ids:
            _cleanup_project(mongo_collection, pid)


# ---------------------------------------------------------------------------
# Issue #509 — metadata xlsx submitted with create form must be applied
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Alias propagation when a project is versioned / reaggregated
# ---------------------------------------------------------------------------

@pytest.mark.integration
def test_alias_propagates_to_new_version_on_reaggregate(
        request_factory, test_user, mongo_collection):
    """
    Bug: when a project with an alias_name is versioned (reaggregated) and the
    user leaves the alias field blank in the edit form, the alias must be carried
    over to the new version.

    Root cause: edit_project_into_new_version() built form_data from request.POST,
    which was never updated with the alias that edit_project_page() transferred
    into form.data.  The fix syncs form_data['alias'] from form_dict explicitly
    after form_data is constructed.
    """
    import shutil
    from unittest.mock import MagicMock, patch
    from bson.objectid import ObjectId
    from caper.views import edit_project_page

    ALIAS = 'pytest-alias-propagation-test'

    doc = {
        'project_name': 'AliasPropagationTest',
        'alias_name': ALIAS,
        'creator': test_user.username,
        'private': 'private',
        'delete': False,
        'current': True,
        'FINISHED?': True,
        'previous_versions': [],
        'runs': {'run1': [{'Sample_name': 'Sample_001', 'Classification': 'No amp/Del', 'Features': []}]},
        'project_members': [test_user.username, test_user.email],
        'views': 0,
        'downloads': 0,
        'date': '2024-01-01',
        'sample_count': 1,
    }
    result = mongo_collection.insert_one(doc)
    project_id = str(result.inserted_id)
    mongo_collection.update_one(
        {'_id': result.inserted_id},
        {'$set': {'linkid': project_id}}
    )

    captured = {}
    placeholder_ids = []

    def _fake_submit(fn, *args, **kwargs):
        # submit(fn, file_fps, temp_proj_id, project_data_path, temp_directory, form_data, ...)
        captured['form_data'] = args[4]
        placeholder_ids.append(args[1])   # temp_proj_id
        return MagicMock()                # mimic a concurrent.futures.Future

    try:
        data = {
            'project_name': 'AliasPropagationTest',
            'description': 'Versioning alias propagation test',
            'private': 'private',
            'publication_link': '',
            'project_members': '',
            'alias': '',              # intentionally blank — alias must carry over
            'remap_sample_names': 'false',
            'project_mode': 'reaggregate',
            'accept_license': 'on',
        }
        request = request_factory.post(f'/project/{project_id}/edit', data=data)
        request.user = test_user

        with patch('caper.views._thread_executor') as mock_executor:
            mock_executor.submit.side_effect = _fake_submit
            edit_project_page(request, project_name=project_id)

        assert 'form_data' in captured, (
            "Background thread (submit) was never called — edit did not trigger versioning"
        )
        assert captured['form_data'].get('alias') == ALIAS, (
            f"Alias must be propagated to form_data for the new version. "
            f"Got {captured['form_data'].get('alias')!r}, expected {ALIAS!r}"
        )

    finally:
        # edit_project_page reindexes both documents; a bare delete_one would
        # leave their index rows behind (see the Issue #510 test above).
        # _cleanup_project also removes tmp/<pid>.
        for pid in [project_id] + placeholder_ids:
            _cleanup_project(mongo_collection, pid)


@pytest.mark.integration
@pytest.mark.parametrize('mode, expected_ac', [('replace', 'NA'), ('append', '1.3.3')])
def test_prefilled_versions_dropped_only_on_replace(
        request_factory, test_user, mongo_collection, mode, expected_ac):
    """
    The edit page pre-fills the version fields with the old version's values.
    Submitted unchanged with a replacement archive, they must not reach the new
    version, or it lists tool versions its data does not contain. Append keeps
    the old samples, so it keeps the value.
    """
    from django.core.files.uploadedfile import SimpleUploadedFile
    from unittest.mock import MagicMock, patch
    from caper.views import edit_project_page

    doc = {
        'project_name': 'PrefilledVersionTest',
        'creator': test_user.username,
        'private': 'private',
        'delete': False,
        'current': True,
        'FINISHED?': True,
        'previous_versions': [],
        'runs': {'run1': [{'Sample_name': 'Sample_001', 'Classification': 'No amp/Del', 'Features': []}]},
        'project_members': [test_user.username, test_user.email],
        'views': 0,
        'downloads': 0,
        'date': '2024-01-01',
        'sample_count': 1,
        'AA_version': '1.5.r2',
        'AC_version': '1.3.3',
        'ASP_version': '1.3.9',
    }
    result = mongo_collection.insert_one(doc)
    project_id = str(result.inserted_id)
    mongo_collection.update_one(
        {'_id': result.inserted_id},
        {'$set': {'linkid': project_id}}
    )

    captured = {}
    placeholder_ids = []

    def _fake_submit(fn, *args, **kwargs):
        captured['form_data'] = args[4]
        placeholder_ids.append(args[1])
        return MagicMock()

    try:
        data = {
            'project_name': 'PrefilledVersionTest',
            'description': 'Pre-filled version test',
            'private': 'private',
            'publication_link': '',
            'project_members': '',
            'alias': '',
            'remap_sample_names': 'false',
            'project_mode': mode,
            'accept_license': 'on',
            # Exactly what the edit page pre-fills, except AA, which the user edited.
            'AA_version': '1.6.0',
            'AC_version': '1.3.3',
            'ASP_version': '1.3.9',
            'document': SimpleUploadedFile('new.tar.gz', b'not aggregated in this test'),
        }
        request = request_factory.post(f'/project/{project_id}/edit', data=data)
        request.user = test_user

        with patch('caper.views._thread_executor') as mock_executor:
            mock_executor.submit.side_effect = _fake_submit
            edit_project_page(request, project_name=project_id)

        assert 'form_data' in captured, 'the edit did not start a new version'
        form_data = captured['form_data']
        assert form_data.get('AC_version') == expected_ac
        assert form_data.get('ASP_version') == ('NA' if mode == 'replace' else '1.3.9')
        assert form_data.get('AA_version') == '1.6.0', 'a value the user changed must survive'

    finally:
        for pid in [project_id] + placeholder_ids:
            _cleanup_project(mongo_collection, pid)


@pytest.mark.slow
@pytest.mark.integration
def test_metadata_xlsx_applied_on_create(
        request_factory, test_user, mongo_collection):
    """
    Issue #509: a metadata XLSX submitted together with the tar.gz at project
    creation time must be applied to samples by the end of aggregation.

    The xlsx fixture (one_amprepo_sample.xlsx) maps sample GBM39 to:
      cancer_type = 'Uterine Corpus Endometrial Carcinoma'
      sample_name_alias = 'GBM_93'

    After aggregation with remap_sample_names=False the sample must be named
    GBM39 and must carry the cancer_type from the metadata sheet.
    """
    from caper.views import create_project

    req, handles = _build_create_request(
        request_factory, test_user, 'CreateMeta_Issue509',
        tar_path=DATASET_SMALL_TAR, xlsx_path=DATASET_SMALL_XLSX, remap=False)
    try:
        resp = create_project(req)
    finally:
        for h in handles:
            h.close()

    project_id = _project_id_from_redirect(resp)
    assert project_id, "Could not parse project_id from create redirect"

    try:
        doc = _poll_until_finished(mongo_collection, project_id)
        assert doc and not doc.get('aggregation_failed'), \
            f"Aggregation failed: {doc.get('error_message') if doc else 'timeout'}"

        # Locate sample GBM39 (or its alias GBM_93 if remap happened anyway)
        sample = None
        for run in project_samples.rows(doc).values():
            for s in run:
                if s.get('Sample_name') in ('GBM39', 'GBM_93'):
                    sample = s
                    break
            if sample:
                break

        assert sample is not None, \
            "Sample GBM39 (or alias GBM_93) not found in aggregated project runs"

        # The xlsx cancer_type column value for GBM39
        expected_cancer = 'Uterine Corpus Endometrial Carcinoma'
        cancer = (
            sample.get('cancer_type') or
            sample.get('Cancer_type') or
            (sample.get('extra_metadata_from_csv') or {}).get('cancer_type') or
            (sample.get('extra_metadata_from_csv') or {}).get('Cancer_type')
        )
        assert cancer == expected_cancer, \
            f"cancer_type from xlsx must be applied during create, got {cancer!r} (Issue #509)"

    finally:
        _cleanup_project(mongo_collection, project_id)
