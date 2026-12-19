import csv
import time
import os
from collections import Counter

import pandas as pd

from .utils import *
from . import project_samples
from .project_summary import uploaded_breakdowns
from .sample_metadata_rows import METADATA_KEY, sample_metadata_of

# Columns that carry sample identity rather than a metadata value. They are
# indexed for lookup (see _build_metadata_lookup_from_dataframe) and are not
# copied verbatim into extra_metadata_from_csv.
IDENTITY_COLUMNS = ('sample_name', 'original_sample_name', 'sample_name_alias')

# Per-row copies of three sheet columns, read per row by search among others.
PROMOTED_COLUMNS = {'cancer_type': 'Cancer_type', 'sample_type': 'Sample_type',
                    'tissue_of_origin': 'Tissue_of_origin'}

# What the aggregator writes in a per-row field nothing stated.
NOT_PROVIDED = 'Not Provided'

# Bucket for samples that have metadata but no usable cancer_type value.
UNSPECIFIED_CATEGORY = 'Not specified'

# Ceiling on distinct cancer types embedded in the project page. The summary
# popup collapses the long tail into a single "Other" slice, so categories past
# this point cannot be drawn individually anyway; the cap stops one pathological
# project from inflating every page load with thousands of one-sample types.
MAX_SUMMARY_CATEGORIES = 200

# Preview dimensions. Wide clinical sheets (PCAWG has ~70 columns) are truncated
# horizontally rather than rendered in full, and the panel says so.
PREVIEW_MAX_ROWS = 15
PREVIEW_MAX_COLUMNS = 25


def _has_metadata_value(value):
    """Return True for usable metadata identifiers, excluding blanks and NaN."""
    if value is None:
        return False
    try:
        if bool(pd.isna(value)):
            return False
    except (TypeError, ValueError):
        pass
    return bool(str(value).strip())


def _same_cell(stored, value):
    """Whether an uploaded cell restates a stored value. Uploads read every cell
    as text, while older uploads stored numbers as numbers: 64.0 comes back from
    the download as "64.0", and storing that would change the value's type."""
    return str(stored).strip() == str(value).strip()


def drop_derived_columns(df):
    """*df* without the ``std_`` columns the site's own TSV download appends, and their names.

    They are the site's output, not the submitter's statement
    (docs/metadata-sheet-contract.md §3.2).
    """
    from .harmonize.sheet import DERIVED_COLUMNS
    dropped = [c for c in df.columns if str(c).strip().lower() in DERIVED_COLUMNS]
    return df.drop(columns=dropped), dropped


def _metadata_value(row, key):
    """Get a metadata value from a row using a case-insensitive column name."""
    for row_key, value in row.items():
        if str(row_key).lower() == key.lower():
            return value
    return None


def _build_metadata_lookup_from_dataframe(df):
    """
    Helper function to build a metadata lookup dictionary from a DataFrame.

    Args:
        df (pd.DataFrame): DataFrame containing metadata with 'sample_name' column

    Returns:
        dict: Dictionary mapping sample_name -> metadata row dict
    """
    records = df.to_dict(orient='records')
    metadata_lookup = {}
    for row in records:
        # Index every stable sample identity. ``original_sample_name`` is added
        # by AmpRepo when metadata is first applied so that a future replacement
        # can still match fresh canonical sample names after an earlier remap.
        for identity_column in (
                'sample_name', 'original_sample_name', 'sample_name_alias'):
            identity = _metadata_value(row, identity_column)
            if _has_metadata_value(identity):
                metadata_lookup[str(identity)] = row

    return metadata_lookup


def _build_retained_metadata_lookup(old_extra_metadata):
    """Index retained MongoDB metadata by current, original, and alias names."""
    metadata_lookup = {}
    for current_name, metadata in (old_extra_metadata or {}).items():
        if not isinstance(metadata, dict):
            continue

        row = dict(metadata)
        alias = _metadata_value(row, 'sample_name_alias')
        original_name = _metadata_value(row, 'original_sample_name')

        # Backward-compatible recovery for projects that were never remapped:
        # their current name is still the original. If current == alias, the
        # original identity was already lost and must not be guessed.
        if (
                not _has_metadata_value(original_name)
                and _has_metadata_value(current_name)
                and str(current_name) != str(alias)):
            original_name = current_name
            row['original_sample_name'] = str(current_name)

        for identity in (current_name, original_name, alias):
            if _has_metadata_value(identity):
                metadata_lookup[str(identity)] = row

    return metadata_lookup


def get_retained_name_map_rows(old_extra_metadata):
    """Return validated ``(original_name, alias)`` rows from stored metadata.

    Older, non-remapped projects can use their current sample name as the
    original identity. Older projects that already replaced it with the alias
    cannot be recovered safely and intentionally produce no row.
    """
    mappings = {}
    aliases = {}
    for current_name, metadata in (old_extra_metadata or {}).items():
        if not isinstance(metadata, dict):
            continue

        alias = _metadata_value(metadata, 'sample_name_alias')
        original_name = _metadata_value(metadata, 'original_sample_name')
        if (
                not _has_metadata_value(original_name)
                and _has_metadata_value(current_name)
                and str(current_name) != str(alias)):
            original_name = current_name

        if not (_has_metadata_value(original_name) and _has_metadata_value(alias)):
            continue

        original_name = str(original_name)
        alias = str(alias)
        if original_name == alias:
            continue

        # Ambiguous maps are unsafe for Aggregator. Return no mapping so the UI
        # can require a fresh metadata upload instead of silently misnaming data.
        if original_name in mappings and mappings[original_name] != alias:
            logging.warning("Conflicting aliases found for original sample %s", original_name)
            return []
        if alias in aliases and aliases[alias] != original_name:
            logging.warning("Alias %s refers to multiple original samples", alias)
            return []
        mappings[original_name] = alias
        aliases[alias] = original_name

    return list(mappings.items())


def has_retained_alias_metadata(old_extra_metadata):
    """Return whether retained metadata contains at least one usable alias."""
    return any(
        isinstance(metadata, dict)
        and _has_metadata_value(_metadata_value(metadata, 'sample_name_alias'))
        for metadata in (old_extra_metadata or {}).values()
    )


def infer_metadata_remap_enabled(project, old_extra_metadata=None):
    """Read the persisted remap preference, with a legacy-project fallback."""
    if 'sample_name_remap_enabled' in project:
        return bool(project['sample_name_remap_enabled'])

    old_extra_metadata = old_extra_metadata or get_extra_metadata_from_project(project)
    for current_name, metadata in old_extra_metadata.items():
        if not isinstance(metadata, dict):
            continue
        alias = _metadata_value(metadata, 'sample_name_alias')
        if _has_metadata_value(alias) and str(current_name) == str(alias):
            return True
    return False


def _read_metadata_file(metadata_file=None, file_path=None):
    """
    Helper function to read metadata from either an uploaded file or file path.

    Args:
        metadata_file (UploadedFile, optional): Uploaded file object
        file_path (str, optional): Path to metadata file on disk

    Returns:
        pd.DataFrame: DataFrame containing the metadata

    Raises:
        ValueError: If file type is unsupported or neither argument is provided
    """
    # Always read every column as str to prevent pandas from inferring numeric
    # dtypes (e.g. int64/float64) for all-numeric sample_name values.
    # Without this, lookup keys become integers (123) while MongoDB Sample_name
    # values are always strings ("123"), so no metadata gets applied.
    # Reading as str also preserves leading-zero names like "053"; a naive
    # post-hoc str(int(v)) fix would silently corrupt those to "53".
    dtype_str = str

    if metadata_file:
        file_name = metadata_file.name
        if file_name.endswith('.xlsx'):
            return pd.read_excel(metadata_file.open(), dtype=dtype_str)
        elif file_name.endswith('.csv') or file_name.endswith('.tsv'):
            delimiter = '\t' if file_name.endswith('.tsv') else ','
            return pd.read_csv(metadata_file, delimiter=delimiter, dtype=dtype_str)
        else:
            raise ValueError("Unsupported file type. Please upload a .csv, .tsv, or .xlsx file.")
    elif file_path:
        if file_path.endswith('.xlsx'):
            return pd.read_excel(file_path, dtype=dtype_str)
        elif file_path.endswith('.csv') or file_path.endswith('.tsv'):
            delimiter = '\t' if file_path.endswith('.tsv') else ','
            return pd.read_csv(file_path, delimiter=delimiter, dtype=dtype_str)
        else:
            raise ValueError("Unsupported file type. Please provide a .csv, .tsv, or .xlsx file.")
    else:
        raise ValueError("Invalid file source. Provide either 'metadata_file' or 'file_path'.")


def _apply_metadata_to_runs(project_runs, metadata_lookup, old_extra_metadata=None, remap_name_to_alias=False):
    """
    Helper function to apply metadata to project runs.

    Args:
        project_runs (dict): The 'runs' field of the project
        metadata_lookup (dict): Dictionary mapping sample_name -> metadata row
        old_extra_metadata (dict, optional): Existing metadata to preserve

    Returns:
        int: Number of samples updated
    """
    samples_updated = 0

    old_metadata_lookup = _build_retained_metadata_lookup(old_extra_metadata)

    for sample_key, sample_list in project_runs.items():
        # The first matched row of each sample holds its metadata, and the rest
        # hold none: see sample_metadata_rows for why, and for how they read it.
        holders = {}
        for sample in sample_list:
            sample_name = sample.get('Sample_name')
            if not sample_name:
                continue
            # Normalise to str: lookup keys are always strings (see
            # _build_metadata_lookup_from_dataframe) and MongoDB values are
            # strings too, but be defensive in case either side is numeric.
            sample_name = str(sample_name)

            # O(1) lookup instead of O(n) nested iteration
            row = metadata_lookup.get(sample_name)
            if not row:
                # If no metadata found for this sample, keep existing metadata if it exists in sample['Sample_metadata_JSON']
                
                continue

            samples_updated += 1

            # The sheet's previous value of each promoted column, before this one applies.
            previous = old_metadata_lookup.get(sample_name) or {}
            holder = holders.get(sample_name)
            if holder is None:
                holders[sample_name] = sample
                metadata = sample.setdefault(METADATA_KEY, {})

                # If there is old metadata for this sample, preserve it
                old_metadata = old_metadata_lookup.get(sample_name)
                if old_metadata:
                    metadata.update(old_metadata)

                original_name = _metadata_value(row, 'original_sample_name')
                if not _has_metadata_value(original_name):
                    original_name = _metadata_value(row, 'sample_name')
                if _has_metadata_value(original_name):
                    metadata["original_sample_name"] = str(original_name)

                sample_name_alias = _metadata_value(row, 'sample_name_alias')
                if _has_metadata_value(sample_name_alias):
                    metadata["sample_name_alias"] = str(sample_name_alias)

                # Update with new metadata
                # A blank cell stores nothing, and clears any value carried over.
                for key, value in row.items():
                    if str(key).lower() in IDENTITY_COLUMNS:
                        continue
                    if _has_metadata_value(value):
                        if key in metadata and _same_cell(metadata[key], value):
                            continue
                        metadata[key] = value
                    elif key in metadata and not _has_metadata_value(metadata[key]):
                        # Older uploads stored a blank cell as NaN. Blank over
                        # blank is no change; dropping the key would be one.
                        continue
                    else:
                        metadata.pop(key, None)
            else:
                # A row from a version that stored a copy per row. Anything only
                # it knows moves to the holder; what was just applied stands.
                copy = sample.pop(METADATA_KEY, None)
                if isinstance(copy, dict):
                    for key, value in copy.items():
                        holder[METADATA_KEY].setdefault(key, value)

            # These three are read per row, by search among others, so every row
            # keeps them.
            # A blank cell clears what an earlier sheet put there, and leaves a
            # value the aggregator wrote alone; it never writes a blank.
            for key, value in row.items():
                field = PROMOTED_COLUMNS.get(str(key).lower())
                if field is None:
                    continue
                if _has_metadata_value(value):
                    if not _same_cell(sample.get(field), value):
                        sample[field] = value
                else:
                    earlier = _metadata_value(previous, key)
                    if _has_metadata_value(earlier) and _same_cell(sample.get(field), earlier):
                        sample[field] = NOT_PROVIDED

            # Metadata attachment and sample renaming are separate operations.
            # When remapping is declined, retain the name supplied by the new
            # project archive instead of silently restoring metadata['sample_name'].
            sample_name_alias = _metadata_value(row, 'sample_name_alias')
            if remap_name_to_alias and _has_metadata_value(sample_name_alias):
                sample["Sample_name"] = str(sample_name_alias)

    return samples_updated


def process_metadata_no_request(project_runs, metadata_file=None, old_extra_metadata=None, file_path=None, remap_name_to_alias=False):
    """
    Updates the 'runs' field of a project dictionary with metadata from an uploaded file or a file path.

    Args:
        project_runs (dict): The 'runs' field of the project as a dictionary.
        metadata_file (UploadedFile, optional): The metadata file uploaded by the user.
        old_extra_metadata (dict, optional): Existing extra metadata to be preserved.
        file_path (str, optional): The path to the metadata file on disk.

    Returns:
        dict: The updated 'runs' dictionary with appended metadata.

    Raises:
        ValueError: If neither `metadata_file` nor `file_path` is provided or there is an error in processing.
    """
    start_time = time.time()

    if not metadata_file and not file_path and not old_extra_metadata:
        logging.info(f"process_metadata_no_request: No metadata to process - took {time.time() - start_time:.4f}s")
        return project_runs

    if not metadata_file and not file_path and old_extra_metadata:
        metadata_lookup = _build_retained_metadata_lookup(old_extra_metadata)
        _apply_metadata_to_runs(
            project_runs,
            metadata_lookup,
            remap_name_to_alias=remap_name_to_alias,
        )
        logging.info(f"process_metadata_no_request: Applied old metadata - took {time.time() - start_time:.4f}s")
        return project_runs

    try:
        # Read metadata file
        df = _read_metadata_file(metadata_file=metadata_file, file_path=file_path)
        df, dropped = drop_derived_columns(df)
        if dropped:
            logging.info(f"process_metadata_no_request: dropped derived columns {dropped}")

        file_read_time = time.time()
        logging.info(f"process_metadata_no_request: File read took {file_read_time - start_time:.4f}s")

        # Build metadata lookup dictionary
        metadata_lookup = _build_metadata_lookup_from_dataframe(df)

        dict_build_time = time.time()
        logging.info(
            f"process_metadata_no_request: Metadata dict built in {dict_build_time - file_read_time:.4f}s ({len(metadata_lookup)} samples)")

        # Apply metadata to runs
        samples_updated = _apply_metadata_to_runs(project_runs, metadata_lookup, old_extra_metadata, remap_name_to_alias=remap_name_to_alias)

        end_time = time.time()
        logging.info(
            f"process_metadata_no_request: Updated {samples_updated} samples in {end_time - dict_build_time:.4f}s")
        logging.info(
            f"process_metadata_no_request: Metadata processing complete - total time {end_time - start_time:.4f}s")

        return project_runs

    except Exception as e:
        logging.exception("Error processing metadata")
        raise ValueError(f"Error processing file: {str(e)}")


def metadata_sheet_refusal(metadata_file, project=None):
    """Why an uploaded sheet is refused, or None (docs/metadata-sheet-contract.md §4.1).

    Content is never a reason: only a sheet that cannot be read, one without a
    ``sample_name`` column, and -- when *project* is given, its samples being
    the ones the sheet applies to -- one none of whose rows names one of them.
    Each of these would otherwise be accepted and apply nothing. The file is
    left rewound for the caller.
    """
    try:
        df = _read_metadata_file(metadata_file=metadata_file)
    except Exception as e:
        return f'The metadata sheet could not be read: {e}'
    finally:
        if hasattr(metadata_file, 'seek'):
            metadata_file.seek(0)
    if not any(str(c).strip().lower() == 'sample_name' for c in df.columns):
        return ('The metadata sheet has no "sample_name" column. Without it no metadata '
                'can be matched to samples, so nothing was changed.')
    if project is None or not project_samples.rows(project):
        return None
    known = set(_build_retained_metadata_lookup(get_extra_metadata_from_project(project)))
    known.update(str(row.get('Sample_name'))
                 for rows in project_samples.rows(project).values()
                 for row in rows or () if row.get('Sample_name'))
    if not set(_build_metadata_lookup_from_dataframe(df)) & known:
        return ('No row of the metadata sheet names a sample of this project, so nothing '
                'was changed. Check that sample_name holds the names the project uses.')
    return None


def get_metadata_file_from_request(request):
    """
    Gets the metadata file from request
    expecting the field in the form to be "metadataFile"
    """
    if request.method == "POST":
        try:
            metadata_file = request.FILES.get("metadataFile")
            return metadata_file
        except Exception as e:
            logging.error(f'Failed to get the metadata file from the form: {e}')
            return None
    return None


def save_metadata_file(request, project_data_path, old_project_extra_metadata=None):
    """
    Saves the 'metadataFile' from the request to the specified project data path.

    Args:
        request (HttpRequest): The incoming HTTP request containing the 'metadataFile'.
        project_data_path (str): The directory path where the file should be saved.

    Returns:
        str: The full file path to the saved metadata file.

    Raises:
        ValueError: If the file is not present or there are issues saving it.
    """
    # Get the 'metadataFile' from the request
    metadata_file = request.FILES.get("metadataFile")
    if not metadata_file:
        logging.info("No 'metadataFile' found in the request.")
        return None

    # Ensure the target directory exists
    os.makedirs(project_data_path, exist_ok=True)

    # Construct the full file path
    file_path = os.path.join(project_data_path, metadata_file.name)

    try:
        # Save the file
        with open(file_path, "wb+") as destination:
            for chunk in metadata_file.chunks():
                destination.write(chunk)

        return file_path

    except Exception as e:
        raise IOError(f"Failed to save metadata file: {str(e)}")


def get_extra_metadata_from_project(project):
    """
    Retrieves the extra metadata from the project's runs.

    Args:
        project (dict): The project dictionary.

    Returns:
        dict: A dictionary containing the extra metadata from the project's runs.
    """
    return {
        sample['Sample_name']: sample['extra_metadata_from_csv']
        for sample_list in project_samples.rows(project).values()
        for sample in sample_list
        if 'extra_metadata_from_csv' in sample
    }


def has_sample_metadata(project):
    """
    Checks if there is any sample metadata in the project's runs.

    Args:
        project_id (str): The ID of the project to check.

    Returns:
        bool: True if sample metadata exists, False otherwise.
    """
    if not project:
        return False
    return project_samples.any_row_has(project, 'extra_metadata_from_csv')


def _clean_display_value(value):
    """Render a metadata cell as a display string, treating NaN as blank."""
    if value is None:
        return ''
    try:
        if bool(pd.isna(value)):
            return ''
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def project_sample_names(project):
    """Return the sample identities of a project, in ``runs`` order.

    A sample's identity is the ``Sample_name`` carried on its feature rows. The
    ``runs`` key is used as a fallback for samples stored with an empty feature
    list: those cannot carry metadata (see ``_apply_metadata_to_runs``) but they
    are still samples and belong in a coverage denominator.
    """
    names = []
    for run_key, sample_list in project_samples.rows(project).items():
        name = None
        for feature in sample_list or []:
            if isinstance(feature, dict) and feature.get('Sample_name'):
                name = str(feature['Sample_name'])
                break
        names.append(name if name is not None else str(run_key))

    # dict.fromkeys de-duplicates while preserving order.
    return list(dict.fromkeys(names))


def _sample_metadata_rows(sample_rows):
    """Yield ``(sample_name, metadata_or_None)`` once per sample of a version's rows.

    A sample's metadata is on one of its feature rows, or on all of them in a
    version written before sample_metadata_rows.
    """
    for run_key, sample_list in sample_rows.items():
        name = str(run_key)
        for feature in sample_list or []:
            if not isinstance(feature, dict):
                continue
            if feature.get('Sample_name'):
                name = str(feature['Sample_name'])
            break
        yield name, sample_metadata_of(sample_list)


def metadata_coverage(project):
    """Count how many of a project's samples currently carry uploaded metadata."""
    total = 0
    covered = 0
    for _, metadata in _sample_metadata_rows(project_samples.rows(project)):
        total += 1
        if metadata:
            covered += 1
    return {'total': total, 'covered': covered}


def summarize_project_metadata(project, sample_rows=None):
    """Build the aggregate payload behind the project page's metadata summary.

    *sample_rows* are the project's rows where the caller has them; only
    ``Sample_name`` and ``extra_metadata_from_csv`` are read from them.

    The unit is the sample, not the amplicon feature. Only counts are returned —
    never per-sample rows — so the payload stays small enough to embed in the
    page regardless of project size. ``uploaded_breakdowns`` and
    ``uploaded_facts`` are described in ``project_summary``.
    """
    total = 0
    cancer_counts = Counter()
    described = []
    if sample_rows is None:
        sample_rows = project_samples.rows(project)

    for _, metadata in _sample_metadata_rows(sample_rows):
        total += 1
        if not metadata:
            continue
        described.append(metadata)
        cancer_counts[
            _clean_display_value(_metadata_value(metadata, 'cancer_type'))
            or UNSPECIFIED_CATEGORY
        ] += 1
    covered = len(described)
    breakdowns, facts = uploaded_breakdowns(described)

    # Largest first, then alphabetically so equal-sized categories have a stable
    # order across page loads.
    ordered = sorted(cancer_counts.items(), key=lambda item: (-item[1], item[0]))
    truncated = len(ordered) > MAX_SUMMARY_CATEGORIES

    return {
        'available': covered > 0,
        'total_samples': total,
        'samples_with_metadata': covered,
        'has_cancer_type': any(
            name != UNSPECIFIED_CATEGORY for name, _ in ordered),
        'cancer_types': [
            {'name': name, 'count': count}
            for name, count in ordered[:MAX_SUMMARY_CATEGORIES]
        ],
        'cancer_types_truncated': truncated,
        'cancer_types_total': len(ordered),
        'uploaded_breakdowns': breakdowns,
        'uploaded_facts': facts,
    }


def existing_metadata_preview(project, max_rows=PREVIEW_MAX_ROWS,
                              max_columns=PREVIEW_MAX_COLUMNS):
    """Build a truncated table preview of the metadata already stored on a project.

    Mirrors what the browser renders for a freshly selected file, so the edit
    page can show the current state before any new upload. Stored rows have no
    ``sample_name`` key — identity lives in the sample itself — so the column is
    synthesised here.
    """
    rows = []
    columns = ['sample_name']
    seen_columns = {'sample_name'}
    row_count = 0

    for sample_name, metadata in _sample_metadata_rows(project_samples.rows(project)):
        if not metadata:
            continue
        row_count += 1
        for key in metadata:
            if key not in seen_columns:
                seen_columns.add(key)
                columns.append(key)
        if len(rows) < max_rows:
            rows.append((sample_name, metadata))

    if not rows:
        return None

    # sample_name is pinned first; the identity columns follow so a reader can
    # confirm an alias remap at a glance, then everything else in first-seen
    # order. The seen-order index is captured up front because CPython empties a
    # list while list.sort() runs, so columns.index() inside the key would fail.
    priority = ['sample_name', 'original_sample_name', 'sample_name_alias', 'cancer_type']
    seen_order = {name: index for index, name in enumerate(columns)}
    columns.sort(key=lambda name: (
        priority.index(name.lower()) if name.lower() in priority else len(priority),
        seen_order[name],
    ))

    shown_columns = columns[:max_columns]
    return {
        'columns': shown_columns,
        'rows': [
            [
                sample_name if column == 'sample_name'
                else _clean_display_value(_metadata_value(metadata, column))
                for column in shown_columns
            ]
            for sample_name, metadata in rows
        ],
        'row_count': row_count,
        'column_count': len(columns),
        'truncated_rows': row_count > len(rows),
        'truncated_columns': len(columns) > len(shown_columns),
    }
