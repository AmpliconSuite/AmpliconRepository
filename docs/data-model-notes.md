# Data model notes

Conventions to keep in mind when editing search, classification or version
deletion. The data lifecycle and the stores are described in
[backend-architecture.md](backend-architecture.md); the field list is in
[AGENTS.md](../AGENTS.md).

## AC 2.0 / no-amp conventions

Search treats no-amplification samples explicitly. The search UI has four real amplicon class filters (`ecDNA`, `linear amplification`, `BFB`, `complex non-cyclic`) plus the `no-amp` pseudo-filter. Backend no-amp matching uses `search._zero_feature_mask()` and includes:
- empty `runs[sample]` lists, converted to placeholder rows with `Classification='NA'`
- blank `Feature_ID`
- `Classification == 'No FSCNA'`
- `Classification == 'NA'`, the current AmpliconSuiteAggregator convention for samples with no amplification result

When editing search/classification logic, keep `views.search_results()` and `search.perform_search()` semantics aligned: no boxes checked and all five boxes checked both mean no filter; all four amp types checked without `no-amp` excludes no-amp rows.

## Deleted version tombstones

Deleting an old project version purges its heavy GridFS payload but keeps a lightweight MongoDB tombstone with:
- `version_deleted_from_history: True`
- `payload_purged: True`
- `redirect_to_project: <current_project_id>`

`utils.get_one_project()` resolves these tombstones to the surviving project. Cleanup code must preserve them. Use `caper/caper/project_version_cleanup.py` helpers when changing version deletion behavior, especially `iter_gridfs_file_ids()`, `delete_gridfs_payload_for_project()`, and `build_deleted_version_tombstone()`.

Versions of one project share files, so every payload deleter must be told what to protect: pass what `version_file_sharing.still_needed_here()` returns. A version tagged as used in a publication (`publication_versions`) takes a typed project name to delete, and any path with nobody to ask must refuse it.

Files (tarballs from AmpliconSuiteAggregator) are stored in **GridFS** and referenced by ObjectId within the project document. Use `tar_utils.extract_from_project_tarfile()` to stream-extract specific paths without writing the full tar to disk.

## Harmonization review marks

`harmonization_marks` holds what an admin has said about a whole project's harmonized metadata. Like `harmonization_decisions` and `harmonization_seen` it is authoritative and append-only: nothing deletes from it, it is not in `feature_index.DERIVED_COLLECTIONS`, and no rebuild or wipe of derived data touches it. Each document is:

```
{version_chain_id, project_id, kind, at, by, note}
```

- `version_chain_id` is the lineage, as a string, exactly as `harmonize.indexing.chain_of()` gives it and the seen set stores it; `project_id` is the version the mark was set on. A mark carries to the lineage's later versions.
- `kind` is `reviewed`, `not_maintained`, `maintained`, `unused_source` or `unused_source_cleared`. `at` is a UTC datetime, `by` a username, `note` a string (required for `not_maintained`).
- An `unused_source` mark also holds `fields` (standardized field names, checked against `harmonize.coverage.FIELDS`) and `source` (free text naming where better metadata for those fields is, such as a dbGaP study's controlled tables). It records that we know where the metadata is and are not getting it for now, so a gap with a known, deferred source reads apart from a gap nobody has looked into. A lineage may have several. A `unused_source_cleared` mark holds `cleared`, the `_id` of the `unused_source` mark it ends.
- Indexed on `(version_chain_id, at)`. `harmonize.store.current_marks()` reads the state in force: the last `reviewed` mark, the latest of `not_maintained` / `maintained` (a lineage with neither is maintained), and the `unused_source` marks no `unused_source_cleared` mark has ended.

A project's **unreviewed samples** are its current sample names (from its `cancer_type` review groups in `harmonization_groups`) whose `harmonization_seen` entry `('sample', name)` has a `first_seen_at` later than the lineage's last `reviewed` mark; with no such mark, or no seen entry, a sample is unreviewed. The seen set is append-only, so a rebuild or reindex unreviews nothing, an added or renamed sample is unreviewed, and a deleted sample drops out. Changed group ids or evidence do not unreview a sample. Only reviewable projects (public, hidden_public) have review groups, so only they have unreviewed samples.

A project whose lineage is marked `not_maintained` is left out of the coverage report's table and totals and listed apart with its note, private projects included; other private projects are only counted. Each project in the report carries its open known sources. Marks are not an indexing input: no digest reads them, so recording one does not make a project stale. They are set on the admin harmonization page or with `manage.py harmonization_mark` (dry run by default, operator lock with `--apply`); `manage.py harmonization_audit [--json]` prints the report and writes nothing.

The per-group `review_status` field that indexing writes on `harmonization_groups` is always `unreviewed` and is not read by any of this.
