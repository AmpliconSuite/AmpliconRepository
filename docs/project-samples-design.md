# Project samples: one document per sample (#735)

Status, 2026-12-18: step 1 is merged (#817): every reader and writer of the rows
goes through the accessor `caper/caper/project_samples.py`. The code for the new
shape is written (branch `project-samples-store`) and is off by default. It has
run on local data only, and no data on dev or prod has changed. The shape and rollout were agreed on
[#735](https://github.com/AmpliconSuite/AmpliconRepository/issues/735#issuecomment-7794870845);
this document restates them as a standalone design and adds the inventory of
code that has to change. Where the agreed design looks incomplete, the point is
raised under "Open questions" rather than changed here.

The inventory was taken by reading the code at `6a0f467` (origin/main,
2026-12-15) on 2026-12-16. No database was queried for it.

---

## 1. Why

Each project version is one document in `projects`, and that document holds
every feature row of the version in `runs` (`{run key: [feature row, ...]}`).
DocumentDB caps a document at 16 MiB, and the site refuses a version over
`LIMIT_BYTES` (16 MiB − 128 KiB, `project_record_size.py`) before writing it.
So the number of features a project can hold has a hard ceiling, and the
largest project cannot take more metadata.

Measured on prod, read-only, 2026-12-16, over all 258 project documents:

| | Measured |
|---|---|
| HMF's current version | 16.01 MB of the 16.65 MB the site allows (96%) |
| Largest single sample in any project | 0.19 MB (161 feature rows), about 1% of the cap |
| HMF's document without `runs` | 1.18 MB for 4,170 samples |
| Every version, one document per sample | 266 MB in 74,772 documents |
| Every version, one document per feature | 272 MB in 159,915 documents |
| Every version, per sample, repeated row values stored once | 211 MB |
| Sample payloads that are exact duplicates between stored versions | 3.5% |

Sizes are encoded BSON, before indexes and storage overhead.

Per sample rather than per feature: uploaded metadata, tool versions and the
reference build describe a sample; `sample_index` already stores one document
per sample and serves the sample pages; and per-sample documents let samples be
read without their project, which synthetic projects (#697) need.

---

## 2. The shape

### `project_samples` (new, authoritative)

One document per sample, per project version:

```
{
  project_id,    // the project version (projects._id) that owns this sample
  revision,      // which save of that version these rows belong to
  run_key,       // today's key in `runs`, e.g. sample_365
  position,      // the key's place in `runs`, from 0
  sample_name,   // the first row's Sample_name, or null
  features: [...]  // the rows exactly as `runs` holds them today
}
unique index: (project_id, revision, run_key)
index:        (project_id, revision, sample_name)
```

- Rows move **verbatim**, so old and new can be compared field by field.
  Storing repeated values once is a later, separate step.
- `run_key` is whatever key `runs` uses today. It is not always `sample_N`:
  `samples_to_dict()` keys `runs` by run.json's own keys, and tests use keys
  such as `r` and `run1`.
- `sample_name` is not unique within a version. Two run keys can carry the same
  `Sample_name`; today's readers take the first in stored order. The name index
  is therefore not unique.
- `position` was added on 2026-12-18. Pages list samples in the order `runs`
  stores them, and sorting by `run_key` is another order (`sample_10` before
  `sample_2`).
- A run with no feature rows (`runs[key] == []`) is still a sample. Its
  document has `features: []`, and its `sample_name` is null: what
  today's name lookups find for it. (Planned as the run key, which would have
  made such a sample findable by a name nothing shows.)

### The project document

Keeps its project fields, `sample_data` and the other summaries. It gets a
marker, which replaces `runs` once the rollout is finished:

```
samples: { format: 1, revision, sample_count, feature_count }
```

and two numbers: `samples_revision_counter`, which saves take their revision
numbers from, and `samples_revision_floor`, the highest revision that can no
longer be switched to. Every version saved in the new shape has a marker, an empty one
too (`sample_count: 0`, no sample documents).

### Derived copies

`sample_index` and `feature_index` stay as they are: rebuildable copies,
covering current versions only, listed in `feature_index.DERIVED_COLLECTIONS`.
`project_samples` is **not** derived and must never be added to that list.

---

## 3. Rules

1. **Missing is never empty.** If the marker is there and the sample documents
   are missing, or their count does not match the marker, reading raises. This
   matters most for file deletion: the code that decides which GridFS files are
   still in use walks the project document, so a reader that misses the move
   would see no files in use and could delete live ones.
2. **A save switches over in one update.** Write the sample documents under a
   new `revision`, check their count, then point the project document at the
   new revision. Readers see the old set or the new one, never a mixture. The
   old revision is removed after a delay, so a request already reading it can
   finish. A failed save leaves only unreferenced sample documents to clean up.
   A single transaction is not enough: DocumentDB limits a transaction's log to
   32 MB and its run time to one minute, and HMF's rows alone are about 15 MB.
3. **A sample document has one owner,** the project version named in it.
   Deleting a version deletes its sample documents, after the existing
   file-protection checks.

---

## 4. Save protocol

In code: `caper/caper/project_sample_store.py`. For a save of version `P` (a new version, or an in-place edit of an existing
one):

1. Take `new_rev` from a counter on `P` with an atomic `$inc`, and note the
   revision the marker names now (`old_rev`). The number is never computed as
   "current + 1": see question 3.
2. Insert one sample document per run key, `{project_id: P, revision: new_rev, ...}`.
3. Count `{project_id: P, revision: new_rev}` **on the primary**; it must equal
   the number of run keys written. If not, stop: nothing points at `new_rev`.
4. One `update_one` on `P`, **conditional on `new_rev` being above the floor
   and `P` not being a tombstone** (and, for an edit, on the marker still naming
   the revision the edit read), sets `samples: {format: 1, revision: new_rev,
   sample_count, feature_count}` together with the derived project fields that
   are written from the rows today (`Oncogenes`, `Classification`,
   `sample_data`, `sample_count`, ...), and raises the floor to `new_rev`. If it
   matches nothing, another save got there first: remove `new_rev`, then
   - an **edit** (rows worked out from stored ones) is refused, and the edit
     page says so. This closes the lost-edit hazard of #809: two people editing
     one project no longer silently undo each other;
   - an **upload** (rows that owe nothing to the stored ones) is saved again
     under a new number. Refused, it would throw away the files it has stored.
5. Remove `{project_id: P, revision: {$lt: old_rev}}`. `old_rev` itself stays
   until the next save or the next start of the site, for a page that loaded
   the project document a moment ago. Never `$ne: new_rev`: by then a later save
   may have switched, and that would remove its live rows (reproduced
   2026-12-18, question 1).
6. A save that fails before step 4 removes its own `new_rev` first, and only
   then the files it stored.
7. A save that gets no answer *to* step 4 (a timeout, a dropped connection)
   removes nothing: the update may have been made, or may still be. The sweep
   removes whichever revision turns out to be unreferenced, and raises the
   floor to it first, so that an update arriving later still cannot name it.

The floor is separate from the marker because the marker can go: a save in the
default mode removes it, and a save still under way would then find "no marker"
again, as it did when it began.

During the "build beside" and soak phases (rollout steps 3 and 6), step 4 also
sets `runs` in the same update, so the two shapes cannot disagree about which
rows are current.

## 5. How readers find a project's samples

- **All rows of a version:** read the project document's marker, then
  `find({project_id, revision})`. Compare the count with
  `marker.sample_count`; raise on a mismatch (rule 1).
- **One sample by name:** `(project_id, revision, sample_name)` index; on
  duplicates, the first in stored order, as today. A name is compared as plain
  text; the pipelines on `runs` read a name starting with `$` as a field path.
- **One sample by run key:** the unique index.
- **Previous/next navigation:** `find({project_id, revision}, {run_key: 1,
  sample_name: 1})` sorted by `position`. This
  replaces the `$objectToArray` name index `_fetch_sample_slice()` builds today.
- **Projected reads** (CNV coverage, file ids only): a projection on
  `features.<field>`, which a per-sample document allows and `runs` did not.
- **Access** is always decided on the owning project document, which every
  reader above has to load anyway to find the revision.

**Cost.** Measured 2026-12-18 on a laptop against a local MongoDB, one process
per shape taking turns, on the local copy of PCAWG (2,095 samples) and a
synthetic project the size of HMF (4,170 samples, 9,023 rows, 11.4 MB). Medians
of 9 requests each:

| Request | `runs`, PCAWG / HMF-sized | sample documents |
|---|---|---|
| Project page | 111 / 185 ms | 119 / 202 ms |
| Sample page | 31 / 27 ms | 31 / 27 ms |
| Edit page | 116 / 240 ms | 95 / 161 ms |
| API, all samples | 95 / 161 ms | 98 / 173 ms |
| API, one sample | 41 / 73 ms | 10 / 19 ms |
| Gene search (MYC) | 208 ms | 223 ms |
| Admin statistics page | 117 ms | 33 ms |

Reading a whole set is slower by the decoding of many small documents instead
of one large one; code that needs one sample, or one fact about the rows, asks
for just that (`rows_chosen`, `any_row_has`), and the project page for the few
fields it shows (`rows_cut_to`). DocumentDB was measured in the rehearsal,
below.

## 6. Old versions, deletion and tombstones

- Every stored version has its own sample documents and its own marker. Old
  versions are load-bearing (they back published results), so every version is
  converted, not only current ones.
- A tombstone (`version_deleted_from_history` + `payload_purged`) has no
  marker and no sample documents. That is the one legitimate "no samples"
  state besides an empty version and an upload placeholder, and the accessor
  has to tell these apart from "marker present, documents missing".
- Deleting a version: the existing order stays (provenance, tombstone written
  synchronously with the payload ids under `pending_payload_file_ids`, purge
  off the request thread, protection from `version_file_sharing`). The sample
  documents go right after the tombstone is written (rule 3, question 5).
- The project document always goes first. Interrupted in between, the sample
  documents belong to nothing and the sweep removes them; the other order would
  leave a marker with nothing behind it.
- The sweep runs in the first worker at start. Revisions below the marker's go
  at once; a higher one, or one whose version is gone, after 24 hours, because
  it may be a save in progress.
- Permanent delete of a project removes every version's sample documents with
  the version documents.

## 7. Synthetic projects (#697)

`docs/initiatives-design.md` describes an initiative as references to samples
in other projects, with no data copied. With this shape:

- Samples can be read on their own, without loading the project that owns them.
- Old versions can be read too: a tagged initiative version names exact project
  versions, and `project_samples` covers every version where `sample_index`
  covers only current ones.
- References name the project version and the sample (`project_id` + `run_key`),
  never the sample document's `_id`, which changes with each revision.
- Access is still checked on the owning project, and files are still served
  through it.

Sharing one sample document between several owners is not proposed: only 3.5%
of sample payloads are exact duplicates between stored versions, so it would
save about 5% and make deletion much harder.

## 8. Rollout

The environment variable `PROJECT_SAMPLES` selects the shape:

| Value | Saves write | Reads come from |
|---|---|---|
| `runs` (default) | `runs` | `runs` |
| `both` (steps 3 and 4) | both | `runs` |
| `samples` (steps 5 and 6) | both | sample documents |
| `samples_only` (step 7) | sample documents, and `runs` is removed from the version saved | sample documents |

In `runs` a save of rows also removes the marker, so going back and forward
again cannot read out-of-date samples. Releases older than this code do not do
that, so before a build every process of the older release must have ended a few
minutes ago, background uploads included, and after running one again the build has to be
undone and repeated. The command refuses to build while its own setting is
`runs` and to undo while it is not. `manage.py project_samples
build | compare | digest | undo` does the conversion. `build` can be stopped and
run again; `undo` restored every local document byte for byte (2026-12-18).

Build beside, compare, switch, then remove. The new collection lives in the same
database (sample rows are about 0.27 GB of a roughly 700 GB cluster); rows are
converted from the stored documents, not re-ingested, so file ids and site-side
edits survive.

1. **One accessor** for every read and write of `runs`, with no data change.
   File-deletion code first, including `scripts/maintenance`. (The inventory
   below is the work list.)
2. **Rehearse** on a cluster restored from a prod snapshot: convert everything,
   test timings, edits and deletes. The copy must not write to or delete from
   S3, because deployments share a bucket.
3. **Build on prod** for every stored version while the site keeps reading
   `runs`. This only adds data; dropping the collection undoes it. From here
   saves write both shapes: sample documents first, then `runs` and the marker
   in one update.
4. **Compare.** Every row, and the set of GridFS files each version references,
   must match exactly.
5. **Cut over.** Freeze every write that can change `runs`, catch up, compare
   again, switch reads, unfreeze. Shutdown mode does not freeze deletes or the
   `data-qc` tools today (#808), and opening a project page can rewrite `runs`
   (`validate_project`, #809; 0 of 258 prod documents would trigger it,
   measured 2026-12-16).
6. **Soak about two weeks.** Saves still write both shapes. Deleting files
   requires both shapes to give the same answer about what is in use; if they
   differ, it stops.
7. **Remove `runs`** in stages, with a fresh snapshot, an export of `runs` and
   its own approval. The code that writes `runs` goes first:
   `PROJECT_SAMPLES=samples_only`. Then `manage.py project_samples strip-runs
   --limit N --apply --export FILE` removes it from stored versions whose
   sample documents match it exactly, writing each one's `runs` to the export
   first; `compare` reports those versions as "samples only", and `digest
   --without-rows` is unchanged. Going back is `restore-runs` with the site in
   `samples`, from the sample documents or `--from-export`; `undo` is refused
   until no version lacks `runs`. `samples` reads a version without `runs`
   from its sample documents; `both` and `runs` refuse it (`MissingSampleRows`
   on its pages and saves, and an error logged at start), so only switch to
   them once `restore-runs` has finished. A version saved in `samples_only` that
   outgrows 16 MiB can no longer be restored: from its first such save, going
   back is over.

   The Data Repair page's schema fix had added a missing `runs` as `{}`, which
   saves the version with no samples (reproduced locally 2027-01-02: marker
   `sample_count` 3 became 0). `runs` is no longer in the schema's top-level
   `required` list, and the validator and the fix are handed the rows through
   the accessor, from wherever they are kept.

While `runs` is stored, the 16 MiB limit still applies: HMF's full metadata
sheet and #805's storage wait for step 7. DocumentDB 8.0 (#776) is kept
separate and should follow this work.

---

### 8.1 The rehearsal (2026-12-18)

Step 2, on a cluster restored from that day's prod snapshot (258 project
documents, 74,772 samples, 159,915 rows), one `db.r8g.large`, no access to S3 or
to the live cluster.

| Question | Result |
|---|---|
| Does every version convert? | 242 converted, 16 tombstones left alone, 0 failures, 85 s in all |
| Is the copy exact? | 0 differences, by `compare` and by a separate check sharing no code with it |
| Are saves fast enough? | Editing a project of 4,170 samples: 18 s (22 and 28 s from `runs`, before the index below) |
| Do deletes remove the right things? | An old version, a current version and a whole project of 4: none of their samples or own files left, no file lost that another version uses |
| Do interrupted or competing saves do harm? | 27 saves killed partway and 16 pairs at once: 291 whole reads meanwhile, none mixed or short; in each pair one saved and one was refused |
| Are leftovers cleaned up? | 7,966 left-over sample documents removed at the next start, none of the 74,772 current ones |
| How long is the freeze? | Catch-up 6 s and compare 48 s, plus two restarts and a few minutes' wait for writes already sent |
| Does undo work? | 11 s; every field of every document as before the build, except in the projects changed on purpose |

Warm medians, one client, `runs` against sample documents taking turns:

| Request | Samples | `runs` | Sample documents |
|---|---|---|---|
| Project page | 4,170 | 1,105 ms | 943 ms |
| | 3,796 | 388 ms | 403 ms |
| | 329 | 179 ms | 150 ms |
| | 11 | 45 ms | 45 ms |
| Edit page | 4,170 | 1,231 ms | 949 ms |
| API, all samples | 4,170 | 1,061 ms | 1,230 ms |
| | 3,796 | 356 ms | 425 ms |
| API, one sample (n=7, an earlier run) | 4,170 | 468 ms | 108 ms |
| Gene search (MYC), indexed | all | 453 ms | 464 ms |
| Admin statistics page | all | 2,333 ms | 619 ms |

Both shapes had an index on `redirect_to_project`, which prod did not have on
that day; without it every project page took about 110 ms longer. The first
round had the 3,796-sample page 21% slower, over the limit of 20%; reading only
the fields the page shows fixed that. Larger read batches made no difference.

**Still the slowest:** the API for all samples of a large project, 16-19% slower,
because it returns nearly every field.

Not covered: a replica (the live cluster has none), co-amplification graphs, S3
downloads, and real traffic.

For the prod build: `--expect-host` wants the name of the instance connected to,
not of the cluster.

## 9. Inventory

Every place found that reads or writes `runs`, or a field inside feature rows
through the project document. "Versions" says which documents the code can be
handed: **any** (every status, including superseded versions and tombstones),
**live** (current heads only), or **new** (the version being written).

Entries marked **DELETES** decide whether GridFS files (or the documents that
name them) are deleted. A missed reader there sees "no files in use". Entries
marked **decides use** decide whether a file is in use for reporting, reuse or
serving, without deleting.

The single most important finding: **`iter_gridfs_file_ids()` never names
`runs`.** It walks the whole document recursively and picks values under any
key in `GRIDFS_FILE_KEYS`. A grep for `runs` does not find it or any of its
callers, and it will silently return fewer ids the moment rows leave the
document. Every caller below hands it a whole document today (checked), except
`validate_project_lineage` (A23), whose projection keeps `runs` and `tarfile`,
and one fallback dict in `delete_project_version` (A9).

### 9.1 File-in-use deciders

| # | Location | R/W | What it reads | Decides | Versions | Conversion note |
|---|---|---|---|---|---|---|
| A1 | `caper/caper/project_version_cleanup.py:132` `iter_gridfs_file_ids` | R | file ids anywhere in the document, rows included, by recursion | core walker for every row below | any | Needs care. Split into "project-level ids" (`tarfile`) plus "row ids" from the accessor. Keep the recursive walk as a check during the soak (both must agree). |
| A2 | `project_version_cleanup.py:191` `delete_payload_within_deadline` (and `:164` `delete_gridfs_payload_for_project`) | R | the victim's ids via A1 | **DELETES** | any | Easy once A1 takes rows from the accessor; the victim must be a whole document, never a projection. |
| A3 | `caper/caper/gridfs_backlinks.py:202` `iter_backlinks` | R | `document.get('runs') or {}`, then every other field | core walker (with sample name and key) | any | Needs care: `or {}` is "missing is empty". Rows from the accessor; tombstone/placeholder handled explicitly. `tests/test_gridfs_backlinks.py` holds A1 and A3 equal and must keep doing so. |
| A4 | `caper/caper/version_file_sharing.py:230` `files_still_needed` (`:290` `still_needed_here`) | R | `find_one` whole document of every chain member, writer and reuser, then A1 | **DELETES** (the protection set every app deleter uses) | any | Needs care: one `find_one` per document becomes document + its sample documents. Must also count in-flight revisions (see Open questions). |
| A5 | `version_file_sharing.py:116` `PredecessorFiles` (`_load` :138, `of_version` :152, `_index_files` :167) | R | predecessor's rows via A3 | decides use (which existing file a new version reuses; writes `reused_by`) | any (the predecessor) | Easy. A miss here stores duplicates rather than losing files. |
| A6 | `caper/caper/version_purge.py:62` `payload_ids_to_purge` | R | victim's ids via A1, read before the tombstone replaces it | **DELETES** | any | Easy after A1. The tombstone write must stay after this read. |
| A7 | `version_purge.py:154` `_files_others_need`, `:171` `_run`, `:246` `resume_pending` | R | tombstone's pending ids; protection via A4 | **DELETES** | tombstones | No direct `runs` read; correct once A4 is. |
| A8 | `caper/caper/views.py:3516` `_files_others_need` | R | victim's ids via A1, protection via A4 | **DELETES** | any | Easy after A1/A4. |
| A9 | `views.py:3533` `delete_project_version` (ids at :3718, :3722, :3782, :3838–3839; tombstone `replace_one` at :3732, :3792, :3849) | R+W | victim, promoted and latest documents via A1; the `replace_one` drops `runs` | **DELETES** | any | Needs care. The promoted-version fallback at :3714 is a dict with no rows; protection there also comes from A8, which reads the primary. Sample documents of the victim must go only after the purge's checks. |
| A10 | `caper/caper/views_admin.py:1015` `admin_permanent_delete_project` (:1058–1059, document `delete_one` :1106) | R+W | whole document via A1, protection via A4 | **DELETES** files and document | any | Easy after A1/A4; add deletion of the version's sample documents after the payload. |
| A11 | `views_admin.py:1286` `_permanent_delete_targets`, `:1318` `permanent_delete_size`, `:1377` `permanently_delete_with_history` | R | every version of the chain via A1 | **DELETES** (via A10); size shown before an irreversible action | any | Easy after A1. |
| A12 | `caper/caper/account_deletion.py:99` `plan_account_deletion`, `:142` `dispose_of_projects` | R | whole head documents from `find`, passed to A10 | **DELETES** | head versions | No direct read; follows A10. |
| A13 | `caper/caper/upload_cleanup.py:54` `discard_failed_upload_payload` (`:51` `_named_by`); called from `views.py:5898` `_discard_failed_upload` | R | placeholder and rollback documents via A1 | **DELETES** a failed upload's files not named by either | new + the rollback version | Needs care: with sample documents, a failed save's unreferenced revision also names files; decide whether it counts (Open questions). |
| A14 | `views.py:5188` `extract_project_files` (failure path :5549, `uploaded_file_ids` cleared after the `runs` write at :5510) | R+W | ids held in memory; "named by the document" means the `runs` write | **DELETES** files not yet named | new | Needs care: the moment the files become "named" moves to the sample-document write plus the marker switch. |
| A15 | `caper/caper/gridfs_ownership.py:83` `survey` (whole `find({})`, A3); wrappers `caper/caper/ownership_survey.py`, `management/commands/ownership_survey.py`, `scripts/diagnostics/report_gridfs_orphans.py` | R | every document's ids | decides use (owned vs residue; admin page has no delete) | any | Easy after A3. Its numbers are what operators act on. |
| A16 | `caper/caper/storage_stats.py:56` `measure` (via `scripts/maintenance/snapshot_storage.py`) | R | every document's ids via A1 | decides use (bytes per status) | any | Easy after A1. |
| A17 | `scripts/maintenance/sweep_gridfs_unreferenced.py:80` `owned_file_ids`, `:100` `absorb_new_documents` | R | every document via A3 | **DELETES** | any | Needs care: must read sample documents of every document, and `absorb_new_documents` must also catch sample documents written since the survey. |
| A18 | `scripts/maintenance/cleanup_failed_upload_residue.py:141` `Ownership.refresh` (+ `classify_file` :177) | R | every document via A3 | **DELETES** | any | As A17. |
| A19 | `scripts/maintenance/cleanup_orphaned_projects.py:316` `collect_retained_file_ids`, `:347` `delete_gridfs_files_for_project`, `main` :526 (`find({})`), document delete :640 | R+W | every document via A1 | **DELETES** files and documents | any | As A17, plus delete the orphan's sample documents. |
| A20 | `scripts/maintenance/clear_stale_uploads.py:96` `reasons_to_keep` (`runs` at :114; own walker `gridfs_ids_anywhere` :55), document delete :158 | R+W | `doc.get('runs') or {}`; any GridFS key anywhere | **DELETES** placeholder documents (a deleted document that named files strands them) | upload placeholders | Needs care: "holds N samples in runs" must also check sample documents; its own walker is a second traversal. |
| A21 | `scripts/maintenance/purge-local-db.py:162` `collect_project_referenced_ids`, `:188` `smart_purge_gridfs`, reports `:239`, `:246`, `:284`, `:339`, collection drop `:410` | R+W | every document, by three walkers of its own (`collect_object_id_strings`, `collect_app_gridfs_ids`, `collect_gridfs_references_by_path`) | **DELETES** (local databases only) | any | Needs care: three private walkers; and `purge_project_data` must drop `project_samples` too, or stale sample documents outlive their projects. |
| A22 | `scripts/maintenance/recover_deleted_version.py:104` `describe` | R | file count via A1 | decides use (report before restoring a tombstone) | tombstones | Easy. |
| A23 | `scripts/diagnostics/validate_project_lineage.py:150` (GridFS pass; `_HEAVY_FIELDS` :76 projects `runs` back in) | R | ids via A1 for invariants I12–I14 | decides use (report) | any | Easy, but its projection names `runs` explicitly. |
| A24 | `caper/caper/project_replace.py:234` `_predict_files`, `:366` `_stored_files` | R | current version's rows via A5; new version and predecessor via A3 | decides use (dry-run prediction and report) | any | Easy after A3/A5. |
| A25 | `views.py:1010` `sample_file_or_refusal` (via `get_one_sample_rows`) | R | one sample's rows, file-id fields | decides use (whether a file may be served) | any | Follows C4. A miss here refuses a download; it cannot delete or leak. |

### 9.2 Writers

| # | Location | R/W | What it writes | Versions | Conversion note |
|---|---|---|---|---|---|
| B1 | `views.py:6853` `build_project_document` (from `create_project_helper` :6733; inserted by `_create_project` :6586 or `$set` onto the placeholder :6625; by `views_apis.py:141` `FileUploadView.api_helper` :156; and by `_finalize_empty_version` :5798 with `runs={}`) | W | whole `runs`, **holding archive-relative paths, not file ids**, plus `Oncogenes`, `Classification`, `EMPTY?`, `sample_count` | new | Needs care: the create path writes `runs` twice. The first write carries paths; `project_changed()` counts statistics from it. |
| B2 | `views.py:5188` `extract_project_files` (`$set runs` :5495–5510; tool versions via `get_tool_versions` :6930) | W | whole `runs` with GridFS ids, `Oncogenes`, `Classification` | new | Needs care: the main save. Becomes the revision protocol. |
| B3 | `views.py:4124` `edit_project_without_reversioning` (`$set` :4188, :4217) | R+W | whole `runs`: merges rows from an uploaded run file, applies a metadata sheet, removes samples in place; also `sample_data`, counts | any the edit page opens (live) | Needs care: read-modify-write of the whole set; the in-place removal leaves the removed samples' files named by nothing (hazard, unmeasured). |
| B4 | `views.py:4512` `insert_new_version_placeholder` | W | `runs: {}` | new | Easy: a placeholder has no marker. |
| B5 | `views.py:5677` `create_empty_project` (:5722, insert :5744) | W | `runs: {}` | new | Easy. |
| B6 | `views.py:6356` `create_project` (:6466, insert :6477) | W | `runs: {}` placeholder | new | Easy. |
| B7 | `caper/caper/utils.py:1585` `validate_project` (`update_one` :1638) | R+W | rewrites whole `runs` when keys have spaces or a numeric `Sample_name`. Callers: `views.project_page` :1088, `views.concat_projects` :7325, `utils._get_one_sample_full_scan` :640, `project_replace._store_page_fields` :360 (and `get_one_sample*` with `None`) | any | Remove the write first (#809). |
| B8 | `caper/caper/schema_validate.py:572` `run_fix_schema` (`$set` dotted paths such as `runs.sample_1.0.Feature_ID` :646), from `views_admin.py:1683` `fix_schema` | R+W | individual row fields | every non-deleted document | Needs care: dotted writes into rows become writes to sample documents; the schema's `runs` node needs a per-sample equivalent. |
| B9 | Document deletes that take `runs` with them: `views_admin.py:1106` (A10), `cleanup_orphaned_projects.py:640` (A19), `clear_stale_uploads.py:158` (A20), `purge-local-db.py:422` (A21), `views.py:4731` `edit_project_into_new_version` (temp placeholder), `views_apis.py:301` `ProjectFileAddView.post` (temp placeholder) | W | whole document | any | Each must also delete that document's sample documents (rule 3). |
| B10 | `views.py:1036` `store_page_fields` (`update_one` :1059); also from `project_replace._store_page_fields` :356 | R+W | reads whole `runs`; writes `sample_data`, `reference_genome`, `aggregate_df` | any | Reader of rows, writer of derived fields. |
| B11 | `caper/caper/management/commands/refresh_sample_data.py:83` `handle` (projection with `runs` :100, write :123), `:36` `rebuilt_sample_data` | R+W | reads `runs`; writes `sample_data`, then reindexes | any | Easy. |
| B12 | `views.py:354` `update_sample_counts` (`len(project['runs'])` :363, write :366) | R+W | writes `sample_count` from `len(runs)`, on GET (#808) | every non-deleted | Easy; or retire it. |
| B13 | In-memory helpers used by B1–B3: `extra_metadata.py:349` `process_metadata_no_request`, `:240` `_apply_metadata_to_runs`; `views.py:3916` `remove_samples_from_runs`; `utils.py:1648` `replace_underscore_keys`, `:353` `replace_space_to_underscore`; `views.py:245` `samples_to_dict`; `views.py:254` `get_project_oncogenes`, `:265` `get_project_classifications` | — | a `runs` dict passed in | — | No change: they take and return a dict. Callers change. |
| B15 | `caper/caper/management/commands/repair_nan_metadata.py` `nan_paths` (#816, merged 2026-12-17, after the inventory) | R+W | dotted `$set` of `runs.<key>.<i>.<field>` to null | any | As B8: dotted writes into rows become writes to sample documents. |
| B14 | `views_apis.py:312` `ProjectFileAddView.process_file_in_background` | R+W | reads metadata via `get_extra_metadata_from_project`; writes through `_process_and_aggregate_files` → B1/B2 | live | Follows B1/B2. |

Checked and found not to write `runs`: the rollback branches of
`views.py:5910` `_process_and_aggregate_files` (they restore status flags),
`views.py:4560` `restore_superseded_version`, `views.py:4825`
`edit_old_version`, `views.py:3460` `project_delete`, `views.py:3869`
`project_update`, `views_admin.py:1810` `make_project_current`, and
`scripts/maintenance/recover_deleted_version.py` (which refuses purged
tombstones, and a tombstone holds no `runs`).

### 9.3 Readers in the application

| # | Location | What it reads | Versions | Conversion note |
|---|---|---|---|---|
| C1 | `caper/caper/project_status.py:172` `project_runs` | `doc.get('runs') or {}`. Used by `site_stats`, `validate_project`, `removes_every_sample` | any | The existing accessor, but with the opposite of rule 1: missing reads as empty. The natural place for the new accessor, with tombstone/placeholder/empty told apart. |
| C2 | `project_status.py:189` `is_empty_project` (from `views.project_page` :1099, `_render_edit_project_page` :5156) | `not doc.get('runs')` | any | Needs care: should read the marker's `sample_count`, not load rows. |
| C3 | `utils.py:431` `_fetch_sample_slice` | server-side `$objectToArray: '$runs'`: one sample plus a run key → name index | any | Needs care: becomes two queries on `project_samples` (section 5). |
| C4 | `utils.py:516` `get_one_sample_rows` (from `sample_file_or_refusal` :1010, `sample_metadata_download` :2185) | `sample_index` first, then `$objectToArray` | any | As C3. |
| C5 | `utils.py:576` `fetch_sample_rows_by_name` (from `_gather_batch_samples` :2929 for `batch_sample_download` :2999) | `$objectToArray` filtered by many names | any | Easy on the name index. |
| C6 | `utils.py:633` `_get_one_sample_full_scan` | whole document; fallback when the aggregation fails | any | Easy; may become unnecessary. |
| C7 | `utils.py:671` `get_one_sample` (from `get_one_feature` :228, `sample_page` :2281, `sample_download` :2756) | `sample_index`, then C3, then C6 | any | Follows C3. |
| C8 | `views.py:1064` `project_page`, with `create_aggregate_df` :719, `reference_genome_from_project` :631, `sample_table.py:40` `sample_table_rows`, `gene_ids.py:466` `filter_universe`, `extra_metadata.summarize_project_metadata` :595 | whole `runs` | any | Needs care: the largest whole-set reader. Timing on HMF is an open item on #735. |
| C9 | `views.py:1798` `project_metadata_download` | whole `runs`, including `Sample_metadata_JSON` ids it reads from GridFS | any | Easy. |
| C10 | `views.py:1906` `project_sheet_download` | `extra_metadata_from_csv` via `get_extra_metadata_from_project` | any | Easy. |
| C11 | `views.py:488` `profile` (`find` with no projection :505) | `len(runs)`, metadata flags, for the user's live projects | live | Easy: `sample_count` from the marker; metadata flag needs a cheap query. |
| C12 | `views.py:3978` `get_metadata_remap_edit_context`, `:4904` `edit_project_page`, `:5138` `_render_edit_project_page`, `:4580` `edit_project_into_new_version` | metadata, sample names, `project.get('runs')` truthiness, size check | live (and old versions via the old-version form) | Easy. |
| C13 | `views.py:5777` `removes_every_sample` (from `_process_edit_and_notify` :4289); `_process_edit_and_notify` `len(runs)` fallback :4455; `edit_old_version` `len(runs)` :4879; `_create_project` callbacks `len(runs)` :6673, :6708 | run keys, sample names, counts | any | Easy: counts from the marker. |
| C14 | `views.py:7229` `_coamp_summaries_for` (`find(..., {'runs': 1})` :7245) | whole `runs` where the manifest lacks a summary | live | Easy. |
| C15 | `views.py:7318` `concat_projects` (from `coamp_build.py:253` and `views.py:7671`) | whole `runs` of each selected project | live | Easy; large reads stay large. |
| C16 | `caper/caper/project_events.py` `project_changed` / `project_removed` / `project_visibility_changed` → `site_stats.py:270` `_apply_project_to_site_statistics`, `:61` `count_ecdna_positive_samples`, `:362` / `:401` / `:434` `get_project_*_counts`, `:345` `edit_proj_privacy`. Callers pass documents they already hold: `views.project_delete` :3488, `delete_project_version` :3745/:3799, `edit_project_without_reversioning` :4244–4252, `_finalize_empty_version` :5872, `_create_project` :6587/:6645, `views_admin.admin_delete_project` :1588, `make_project_current` :1840 | every row's classification, tissue, cancer type; `len(runs)` | live | Needs care: the counts are subtracted on removal from the document the caller holds. A caller holding a projected document would under-subtract silently today; the accessor must make that impossible. |
| C17 | `site_stats.py:204` `regenerate_site_statistics` → `:162` `_sum_projects_into_bucket` (whole `find` :207) | as C16, over every live project | live | Easy. |
| C18 | `caper/caper/search.py:322` `perform_search` (whole `find` :413, :421; `len(runs)` :436, :440) → `:691` `get_samples_from_features` (`project['runs']` :716). Callers: `views.search_results` :7872, `management/commands/compare_search_paths.py:167` | every row of every candidate project (the slow path when the index is unusable) | live | Needs care: keep it equal to the indexed path (`compare_search_paths`). |
| C19 | `caper/caper/feature_index.py:1160` `reindex_from_source` (`INDEX_SOURCE_PROJECTION` :956) → `:1079` `index_project` → `:351` `feature_rows_for_project`, `:502` `sample_documents_for_project`, `:740` `coamp_summary_for_project`, `:921` `project_digest`, `:864` `harmonize_for_index` → `harmonize/indexing.py:79` `samples_of_project`; also `:1267` `rebuild_feature_index`, `:1311` `feature_index_drift` | whole `runs` | live | Needs care: `project_digest` hashes `runs` as stored. If the assembled rows differ in any byte (order, types), every project reads as stale and needs a reindex. |
| C20 | Harmonization commands: `management/commands/harmonization_decide.py:90/99`, `harmonization_decision_evidence.py:80/89` | `INDEX_SOURCE_PROJECTION` + `samples_of_project` | live | Follows C19. |
| C21 | `extra_metadata.py`: `:414` `metadata_sheet_refusal`, `:497` `get_extra_metadata_from_project`, `:515` `has_sample_metadata`, `:546` `project_sample_names`, `:567` `_sample_metadata_rows` (→ `metadata_coverage` :584, `summarize_project_metadata` :595, `existing_metadata_preview` :641), `:182` `infer_metadata_remap_enabled` | `extra_metadata_from_csv`, `Sample_name` per row | any | Easy, but each defaults to empty when `runs` is absent (`has_sample_metadata` returns False on a document without the key). |
| C22 | `caper/caper/project_record_size.py:58` `_size_with_derived_fields`, `:67` `size_after_metadata_edit` (`size_of_new_version` :110 reads the archive, not the document) | whole `runs` to size the document | any | Needs care: after step 7 the check applies to the smaller project document plus a per-sample-document check. |
| C23 | `project_replace.py:187` `_run_dry_run` → `:201` `predict` (whole `find_one`), `:309` `_replacement_status` (feature count), `:356` `_store_page_fields` | metadata, counts, rows | live | Easy. |
| C24 | `caper/caper/views_apis.py:971` `ProjectSamplesView`, `:1030` `ProjectSampleDetailView` (`find_one(..., {'runs': 1})` :1018, :1078) | whole `runs` of one version, for the public API | any | Easy; the API can then page samples. |
| C25 | `views_admin.py:208` `_run_audit_checks` (:322), `:551` `admin_stats` (`has_sample_metadata` :600, :638), `:1708` `data_qc` (`len(proj['runs'])` :1735) | counts and metadata flags | live / any | Easy. |
| C26 | `caper/caper/cnv_coverage.py:60` `_pipeline` (`$objectToArray` with `$ifNull` :72), `:188` `build_report`; page `views_admin.py:708` `admin_cnv_coverage` | the CNV fields of every row of every live project, projected server-side | live | Needs care: an aggregation over `runs`; becomes a projection on `project_samples` joined to live project ids. |
| C27 | `caper/caper/sample_metadata_rows.py:35` `with_metadata_on_every_row` (from C18, C19) | a `runs` dict passed in | — | No change. |

### 9.4 Readers in scripts (not deciders)

| # | Location | What it reads | Note |
|---|---|---|---|
| D1 | `scripts/memory_auditing/leak_repro.py:168` `pick_projects` (`{'runs': 1}` :179), `:197` `scenario_project_page` | `len(runs)` | Diagnostic; easy. |

### 9.5 Projections that exclude `runs`

These become no-ops when `runs` is removed. They matter now only if the
projected document reaches a reader in 9.1 or 9.3, which would then see no rows.
None was found to do so.

| Location | Note |
|---|---|
| `utils.py:489` `SAMPLE_ROUTE_PROJECTION`; `utils.py:1460` `get_one_project_sans_runs` (callers: `project_replace.current_head` :67, `utils.get_one_sample_rows` :532, `utils.get_one_sample` :698, `views.batch_sample_download` :3055, `views.project_update` :3875, `views._coamp_projects_by_name` :7291, `views_apis` :955, :1011, :1072, :1179, :1309) | none of these documents is passed to a row reader |
| `views.py:374` `index` | |
| `views_apis.py:648` `_PROJECT_METADATA_PROJECTION` | |
| `caper/caper/publication_versions.py:85` `tagged_versions_in_chain` | |
| `scripts/diagnostics/validate_project_lineage.py:127` (`_HEAVY_FIELDS` excluded for the lineage pass) | its GridFS pass (A23) projects them back in |
| `search.py:489` `PROJECT_LIST_PROJECTION` (inclusion, no `runs`) | |

### 9.6 Dead code

- `utils.py:120` `create_run_display`: reads `project['runs']`; no caller.
- `caper/templates/pages/run_list.html`: iterates `runs`; its route is commented
  out (`urls.py:48`).

### 9.7 Checked, not affected

- `scripts/maintenance/sweep_s3_unreferenced.py`: decides by project ids, not
  file ids.
- `caper/caper/url_manifest.py`, `provenance.py` (the snapshot deliberately
  leaves `runs` out), `scripts/maintenance/backfill_project_status.py`,
  `scripts/dev/local_upload_project.py`: load project documents, never read rows.
- `caper/caper/dump_metadata.py`: dumps every collection except `fs.chunks`,
  discovered at run time, so `project_samples` is included without a change.
- `scripts/diagnostics/harmonization_baseline.py`: reads through the public API.
- `amprepo_reclassify/`: reads `runs` from `run.json` inside archives and the
  site's API, never from project documents.
- Templates and site JavaScript: no access to `runs`; they render context the
  views build.
- `feature_index.sample_slice_from_index` (`:559`), `search_index.py`,
  `api_features.py`: read the derived index only.

Not code that reads `runs`, but code that has to learn about the new
collection: `caper/caper/apps.py:102` `ensure_indexes` (the two new indexes),
`scripts/diagnostics/verify_indexes.py`, `caper/schema/schema.json` (the `runs`
node), and `feature_index.DERIVED_COLLECTIONS` (must **not** gain it;
`tests/test_derived_collection_coverage.py` reads that list).

### 9.8 Tests

71 files under `tests/` reference the field by the pattern in section 12. By
what they protect:

- **File deletion and file use (must pass against both shapes during the
  soak):** `test_admin_delete_payload`, `test_delete_deadline`,
  `test_delete_whole_project`, `test_project_version_cleanup`,
  `test_version_purge`, `test_version_file_sharing`, `test_gridfs_backlinks`,
  `test_gridfs_ownership`, `test_admin_file_ownership`,
  `test_sweep_gridfs_unreferenced`, `test_cleanup_failed_upload_residue`,
  `test_cleanup_orphaned_projects`, `test_clear_stale_uploads`,
  `test_purge_local_db`, `test_upload_cleanup`,
  `test_upload_stores_once_per_sample`, `test_project_replace`,
  `test_download_access`.
- **Writers (create, edit, ingest, repair):** `test_create_edit_project`,
  `test_edit_refreshes_sample_data`, `test_failed_edit_rollback`,
  `test_edit_old_version`, `test_metadata_once_per_sample`,
  `test_metadata_sheet_contract`, `test_ingest_not_provided`,
  `test_api_add_samples`, `test_lineage_writes` (asserts `validate_project`'s
  write and `project_runs`'s `{}` contract, both of which change),
  `test_schema_validate`, `test_refresh_sample_data`, `test_project_record_size`,
  `test_keep_current`, `test_project_form_validation`, `test_error_handling`,
  `test_sample_removal_versions`, `test_removing_every_sample`,
  `test_tar_extraction_safety`.
- **Readers (pages, API, search, index, statistics):** `test_search`,
  `test_gene_search_cost`, `test_project_search`, `test_search_harmonized`,
  `test_search_names_sync`, `test_search_null_byte`, `test_feature_index`,
  `test_feature_index_sync`, `test_sample_index`, `test_coamp_summary` (asserts
  the fallback projection is exactly `{'runs': 1}`), `test_harmonize_index`,
  `test_site_stats`, `test_api`, `test_api_v1`, `test_api_read_amplification`,
  `test_api_features`, `test_api_harmonized`, `test_sample_page_read_amplification`,
  `test_downloads`, `test_batch_download_delivery`, `test_uncovered_downloads`,
  `test_canonical_links`, `test_private_link_login`, `test_page_render_matrix`,
  `test_project_sample_table`, `test_project_feature_count`,
  `test_metadata_summary`, `test_admin_cnv_coverage`, `test_gene_ids`,
  `test_cohorts`, `test_old_version_metadata_cache`, `test_publication_versions`,
  `test_provenance`, `test_project_fields`, `test_derived_collection_coverage`.
- **Meta-tests that read the source:** `test_index_event_coverage.py` (finds
  every write to `projects` that touches an indexed field, `runs` among them,
  by AST) and `test_project_status_guard.py` (a grep guard). Both are models for
  the step-1 guard below.

Most fixtures build documents with a literal `'runs': {...}`. A helper that
writes fixtures in either shape would let the deletion tests run against both.

---

## 10. Conversion order for step 1

Step 1 changes no data. Each piece below keeps reading and writing `runs`,
through one module, and lands with its tests unchanged in outcome.

**PR 1: the accessor and the file walkers (file deletion first).**
- New module (proposed `caper/caper/project_samples.py`) with:
  `rows(doc)` (the `runs` dict today), `sample_count(doc)`,
  `version_file_ids(doc)` and `version_backlinks(doc)` (project-level keys
  plus rows), and `has_rows_or_raise(doc)`: a document that is not a
  tombstone, not an upload placeholder and not an empty version, but has no
  `runs` key, raises instead of reading as empty. Before turning the raise on,
  measure how many such documents exist on dev and prod (unmeasured; a
  read-only count). Until then, log instead of raising.
- `project_status.project_runs` and `is_empty_project` delegate to it.
- Switch A1–A4, A6, A8–A11, A13 to `version_file_ids` / `version_backlinks`.
  `iter_gridfs_file_ids` stays as the generic walker for non-project values.
- A guard test, built like `test_index_event_coverage.py`: no `'runs'` literal,
  `$runs`, or `iter_gridfs_file_ids(<project document>)` outside the accessor,
  except an allowlist of the remaining inventory entries. Each later PR shrinks
  the allowlist; step 1 is done when it is empty.

**PR 2: maintenance scripts that delete.** A15–A23 and B9's script deletes:
`sweep_gridfs_unreferenced`, `cleanup_failed_upload_residue`,
`cleanup_orphaned_projects`, `clear_stale_uploads` (including its own walker),
`purge-local-db` (its three walkers and the drop list), `gridfs_ownership`,
`storage_stats`, `recover_deleted_version`, `validate_project_lineage`.

Done on the branch (2026-12-17), with two changes to the plan:

- *B9's document deletes are not in it.* Rule 3 says a document's sample
  documents go with it, but in step 1 there are none, so a delete written now
  would delete nothing and could not be tested against real data. They have
  to land before step 3 writes the first sample document, or every project
  document deleted after that leaves its sample documents behind.
  `purge-local-db`'s drop list does name the new collection already, since
  dropping an absent collection is harmless.
- *`validate_project_lineage` gained I22:* every document that is not a
  tombstone carries its rows. The accessor's refusal is safe only while that
  holds, and the validator is where it can be checked on dev and prod. A
  document that fails it is reported, and its other fields still feed the
  GridFS invariants, rather than one malformed document stopping the run.

The accessor gained `ROW_FIELDS`, the fields a projection needs for `rows()`
to answer: the rows plus the tombstone markers. The rows alone are not enough.
A tombstone has none, and without its markers it cannot be told from a
document whose rows were left out. The validator's GridFS pass had exactly
that projection. It also gained `with_rows(doc)`, the version as one value,
for the scripts that walk documents with walkers of their own
(`purge-local-db`).

**PR 3: one save path.** B1–B8, B10–B14 write through `save_rows(project_id,
runs, derived_fields)`, still as `$set runs`. Lands after #809 has removed
`validate_project`'s write. A14 (when ingested files count as named) is decided
here.

Done on the branch (2026-12-17). The accessor's writers are `save_rows`
(rows and the fields derived from them, one update: B2, B3), `insert_version`
(a new document with its rows, set in memory by `set_rows`: B1, B4–B6, the API
upload), `update_version` (an update whose `$set` may reach into rows by
`row_path`: B1's placeholder `$set`, B8, B15), and `set_rows` for in-memory
copies (B3's statistics snapshot, `validate_project`). Each is today the one
pymongo call it replaced. `update_version` refuses to `$unset` rows, and
`insert_version` refuses a document without them. B11 and B12 read through
`rows()`/`sample_count()`. A14 is unchanged: uploaded files count as named
when `save_rows` returns, and the test that pins that ordering now anchors on
it. `test_index_event_coverage` counts the three writers as writes to the
projects collection; it found every write it found before, plus `_create_project`'s
placeholder `$set`, which it had missed.

Notes for PR 4: `feature_index` loads with `INDEX_SOURCE_PROJECTION`, which
names the rows but not the tombstone markers; once it reads through `rows()`
that projection needs `ROW_FIELDS`. And `views.py` reads `'runs'` as a key of
the aggregator's run-file JSON (the uploaded run file, the CSV export), which
is a file format, not the document field; those uses need a name of their own
rather than the accessor.

**PR 4: whole-set readers.** C1–C2, C8–C17, C19–C25, D1: page, downloads,
edit pages, statistics, feature index and digest, harmonization, coamp, admin
pages, API sample endpoints. Mechanical once PR 1 exists, but large; it can be
split by module (views, admin/API, index/statistics).

Done on the branch (2026-12-17). Every reader in `extra_metadata`,
`feature_index`, `harmonize/indexing`, `project_record_size`, `project_replace`,
`publication_versions`, `views_admin`, `views_apis` and `views` reads through
`rows()`, `sample_count()` or the new `feature_count()`. Each site's document
was traced to its load: all are whole documents (`get_one_project`, an
unprojected `find`) or loaded with `WITH_ROWS`, the rows plus the tombstone
markers; `INDEX_SOURCE_PROJECTION` now includes the markers. Exclusion
projections use `WITHOUT_ROWS`. The run file's own `runs` key is
`RUN_FILE_KEY`. Three places that relied on missing reading as empty were
made explicit instead: the admin audit reports rows it was not given as
missing (as it meant to); the co-amplification fallback's "no project"
summary is `coamp_summary_of_rows({})`; and the API sample list endpoint
returns not-found when the project disappears between the access check and
the read, where it returned an empty list (the detail endpoint already
returned 404, now project-not-found rather than sample-not-found). After
review, two tombstone cases keep their old outcome explicitly: the admin
audit reports a tombstone's sample count as missing, not 0, and
`concat_projects` refuses a selected project deleted since selection, which
it used to do by failing on the missing field. `project_digest` still hashes the
rows under the key `runs`, so no stored digest moves; a test recomputes one
the old way. Also from the PR 3 review: `_finalize_empty_version` wrote rows
with a plain `update_one` and now uses `update_version`.

**PR 5: server-side queries.** C3–C7, C18, C26: the `$objectToArray`
aggregations and the search slow path. These cannot be wrapped; they need the
accessor's query methods (one sample, many samples by name, the name index,
projected fields), implemented against `runs` now and against
`project_samples` at the switch.

Done on the branch (2026-12-17). The accessor's server-side reads are
`sample_index_and_match` (the name index and one sample's rows, one round
trip), `samples_named` (one or many samples by first-row name) and
`row_fields_by_sample` (a few fields of every row, for the CNV report). Each
builds the pipeline it replaced; `tests/test_project_samples_queries.py` runs
the old pipelines beside them on the same documents and compares results.
The one-sample route keeps `$eq` (`sample_named`): a first version asked `$in`
of a one-name list, and review found the two differ when the name starts with
`$`, which the server reads as a field path. That reading is itself a hazard
older than this work, in every one of these pipelines: a requested sample name
beginning with `$` is not compared as a string. Unmeasured; `$literal` would
fix it, as a change of its own. The search slow path and the
whole-document fallback read through `rows()`. `create_run_display` (dead,
9.6) is deleted.

**Step 1 is complete on the branch.** The guard's allowlist is empty: no
application or script file names the rows outside the accessor. What it cannot
see is listed in its docstring. Before step 3 writes the first sample
document, B9's document deletes have to delete sample documents too, and
open questions 1–5 need answers.

---

## 11. Open questions

Questions 1–5 were put to Jens on 2026-12-18; his answers follow each one.

A note on words, since question 2 was read this way: a **revision** here is
not a project version (a row of the history table, its own project
document). It is one save of one version's sample documents. A version gets a
new revision whenever its rows are rewritten in place (an edit without
reversioning, metadata applied to samples, a NaN repair), and the previous
revision's sample documents become leftovers of that same version.

1. **Do unreferenced revisions name files?** During a save, the new revision's
   sample documents name files before the marker points at them; after a save,
   the old revision lingers for the delay. The agreed design does not say
   whether the file-in-use walkers count those documents. If they do not, a
   reused file (`reused_by` claim) or a newly stored one is unprotected between
   the sample write and the marker switch: the window `version_file_sharing`'s
   claim protocol was written to close. Proposal: any sample document whose
   `project_id` names an existing document counts, referenced or not; only
   removing the sample document releases its files. Then failed-save cleanup
   (A13, A14, A18) must remove unreferenced revisions explicitly.

   **Answered 2026-12-18 (Jens asked for it to be explored): no. Only the
   revision the marker names counts.** The proposal above is withdrawn.

   Run locally against the site's own `files_still_needed` and
   `discard_failed_upload_payload`, with the sample-document storage modelled
   in a scratch database:

   - *A new version reusing its predecessor's file, the predecessor deleted at
     each moment of the save:* the file is kept every time under either rule.
     What protects it is the claim (`reused_by`) on a version whose
     `FINISHED?` is False, not what the version names. The control shows the
     dependency: with `FINISHED?` set before the switch, the file is lost. So
     **the marker switch must come before `FINISHED?` becomes True**, the
     order `extract_project_files` has today for `runs`.
   - *An in-place save that never switches:* the old revision still names the
     files. By reading, no in-place save stores or claims a file; only the
     creation of a new version does. One that did would need its own claim.
   - *A failed upload:* counting every revision is worse. The failed save's
     own sample documents protect its files, and the clean-up removed 0 of 1.
     Counting only the marker's revision, it removed 1 of 1 and kept the
     reused file.
   - *A reader holding a marker whose revision has been removed:* with the
     count check it raises; without it, it reads "no files in use". The retry
     must re-read the marker too, not only the sample documents.

   By reasoning, not run: a permanent delete removes the project document
   before its sample documents. The other order, interrupted, leaves a marker
   with nothing behind it, and every later attempt to delete would raise.
2. **Who removes old and failed revisions, and when?** A delay is agreed; the
   remover is not named. Options: the save itself after a sleep (lost on a
   restart), a sweep in `resume_pending`'s style at worker start, or the weekly
   residue sweep. It needs the operator lock and an undo record like the other
   sweepers.

   *Jens, 2026-12-18:* people delete versions from the history table, and the
   site must clean up after them, safely. Taken to cover revisions too: no
   operator sweep. The site removes a version's superseded and failed revisions
   itself, as the save that superseded them finishes, with a sweep at worker
   start for anything a restart interrupted (the `resume_pending` pattern).
   The sweep may remove revisions below the marker's at any time. One above it
   may be a save in progress, so it needs an age limit.
3. **`revision` type and the switch condition.** An increasing integer per
   `project_id`, or an ObjectId? If the switch is conditional on the revision it
   replaces (`update_one({_id, 'samples.revision': old}, ...)`), a concurrent
   save fails instead of overwriting, which also closes the lost-edit hazard
   #809 describes.

   *Jens, 2026-12-18:* unsure; project versions are ordered. Proposal, to
   match: an increasing integer per `project_id`, with the switch conditional
   on the revision it replaces. The number comes from a counter incremented
   with `$inc`, so gaps are normal. "Current + 1" fails after a save that died
   before its switch (reproduced locally the same day): the next save takes the
   same number, and either hits the unique index, as would every save after
   it, or, with different run keys, mixes two saves' rows in one revision.
4. **Replica reads.** Reads go to a replica by default (`secondaryPreferred`),
   and `docs/backend-architecture.md` records 40 of 40 write-then-read trials on
   dev missing on the default preference.
   A reader that sees the new marker on one read and queries sample documents
   on a replica that lacks them would raise under rule 1. Whether DocumentDB
   replicas can expose the marker update before the earlier sample inserts is
   not known; test it on the rehearsal cluster, and decide whether a count
   mismatch retries once on the primary before raising.

   *Jens, 2026-12-18:* a short delay between the primary and replicas is
   fine; it is how the site reads today. So a stale read of the old revision
   is acceptable. A reader that sees the new marker but not yet its sample
   documents retries once on the primary before raising: stale is fine, a
   500 is not.

   *Checked 2026-12-18:* today every read already goes to the primary. Dev and
   prod both connect with `readPreference=primary`, and the cluster has had no
   replica since 2026-12-07, so the first paragraph describes the earlier
   setup. The retry stays, for the day a replica is added; the lag test is the
   last item of the rehearsal, not a condition for going on.
5. **When does a deleted version's sample documents go?** At the tombstone
   write, or after its purge? Keeping them until the purge makes the purge's
   protection check see them as naming the files it is about to delete, unless
   the walkers skip sample documents whose owner is a tombstone. Deleting them
   at the tombstone write is simpler, since the tombstone already carries the
   pending ids.

   *Jens, 2026-12-18:* delete them at the tombstone write. ("The purge" is the
   second half of deleting a version from history: the tombstone replaces the
   document, already marked `payload_purged`, and lists the GridFS files to
   remove in `pending_payload_file_ids`; `version_purge` then deletes those
   files in the background, taking each batch off the list, and
   `resume_pending` restarts one a worker restart interrupted.)
6. **States with no marker.** Tombstones, upload placeholders (`FINISHED?:
   False`), failed aggregations and empty versions legitimately have no
   samples. The accessor's test for each needs to come from `project_status`,
   not be re-derived. *Answered for today's shape:* measured read-only on the
   primary 2026-12-17, every project document without a `runs` key is a
   tombstone (prod 16 of 258, dev 14 of 187, local 3 of 18). Empty versions,
   failed aggregations and placeholders all carry `runs: {}` (13 on prod). So
   `rows()` raises for a non-tombstone without the key from the start, with
   no log-only phase.
7. **Feature index digest.** `project_digest` hashes `runs` as stored. The
   accessor has to give back rows that serialize identically, or the switch
   makes every project read as stale and needs a full reindex. Best paired with
   the next `SCHEMA_VERSION` change, as #771 already plans.
8. **A reverse lookup for one file.** `sweep_gridfs_unreferenced.still_unreferenced`
   notes no query can find the documents naming one file id, because ids sit
   under `runs.<sample>.<key>`. Per-sample documents would allow an index on
   the file-id fields (about 17 keys in two spellings). Worth it, or keep
   ownership a walk? The walk stays the authority either way.
9. **The project-level ceiling that remains.** `sample_data` grows with the
   number of samples, so the size check stays (C22), applied to the smaller
   document; a per-sample-document size check is new.
10. **References from synthetic projects to current versions.** An initiative
    shows each linked project's *current* version, but references name a
    version and a positional run key (`sample_365`), which can change between
    versions. Re-pointing references when a linked project gets a new version
    needs a rule (by `sample_name`?).
11. **Schema validation.** `caper/schema/schema.json` validates rows under
    `runs` (`^(sample_[0-9]+)$`). `fix_schema` (B8) needs a schema for sample
    documents, and the pattern already does not match every run key in use.

---

## 12. How the inventory was made

From the repository root, at `6a0f467`:

```bash
# 1. Every word-boundary use, then read each hit in context (most of the
#    hits are prose: "runs" is a common English word).
git grep -nw runs -- caper/caper caper/templates scripts conftest.py

# 2. Code-shaped uses: string keys, dotted paths, $runs, projections.
git grep -nE "[\"'f]runs\.|\\\$runs|'runs'\s*:|\"runs\"\s*:" -- caper scripts tests
git grep -nE "get\(['\"]runs['\"]|\[['\"]runs['\"]\]|project_runs\(" -- caper scripts

# 3. The GridFS id walkers and everything that calls them.
git grep -nE "iter_gridfs_file_ids|iter_backlinks|GRIDFS_FILE_KEYS|FEATURE_FILE_KEYS|still_needed_here|files_still_needed|payload_ids_to_purge|discard_failed_upload_payload|discard_unrecorded_gridfs_files|classify_file\(" -- caper scripts

# 4. Every write and delete, to find writers that never spell "runs".
git grep -nE "\.(insert_one|insert_many|replace_one|update_one|update_many|find_one_and_update|bulk_write|delete_one|delete_many|drop)\(" -- caper/caper scripts

# 5. Callers of helpers that take a project document and walk its rows.
git grep -nE "\b(validate_project|project_runs|is_empty_project|get_extra_metadata_from_project|has_sample_metadata|project_sample_names|_sample_metadata_rows|metadata_coverage|summarize_project_metadata|existing_metadata_preview|metadata_sheet_refusal|size_after_metadata_edit|feature_rows_for_project|sample_documents_for_project|coamp_summary_for_project|project_digest|samples_of_project|reindex_from_source|project_changed|project_removed|project_visibility_changed|get_project_amplicon_counts|count_ecdna_positive_samples|get_one_sample|get_one_sample_rows|fetch_sample_rows_by_name|reference_genome_from_project|create_aggregate_df|sample_table_rows|filter_universe|concat_projects|get_one_project_sans_runs)\(" -- caper scripts

# 6. Tests.
git grep -cE "['\"]runs['\"]|project_runs\(|\\\$runs|['\"]runs\.[a-z_0-9]" -- tests
```

Plus an AST pass listing every `find`, `find_one` and `aggregate` on a
projects handle with no projection, since a whole-document read whose result
is later handed to a row reader never spells `runs`:

```python
import ast, sys
HANDLES = ('collection_handle', 'collection_handle_primary', 'projects',
           'collection', 'projects_collection', 'source', "database['projects']")
for path in sys.argv[1:]:
    tree = ast.parse(open(path).read())
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ('find', 'find_one', 'aggregate')):
            receiver = ast.unparse(node.func.value)
            if not any(h in receiver for h in HANDLES):
                continue
            projected = len(node.args) >= 2 or any(k.arg == 'projection' for k in node.keywords)
            if node.func.attr == 'aggregate' or not projected:
                print(f'{path}:{node.lineno}: {receiver}.{node.func.attr}')
```

Run as `git ls-files 'caper/*.py' 'scripts/*.py' | grep -v /tests/ | xargs python3 scan.py`.
Each hit was followed to see whether its documents reach a row reader.

### What these searches can miss

- **Recursive walks** that never name the field: `iter_gridfs_file_ids`,
  `clear_stale_uploads.gridfs_ids_anywhere`, and `purge-local-db`'s three
  collectors were found by search 3 and by reading, not by searching for
  `runs`. Another walker over `dict.items()` would be missed the same way.
- **Whole-document copies**: `_finalize_empty_version` and the placeholder path
  of `_create_project` `$set` every key of a dict that contains `runs`. A
  similar copy elsewhere would be missed by searches 1–2; search 4 lists every
  write, but each was classified by reading only the lines around it.
- **String-built field names**: `cnv_coverage._pipeline` builds `$$row.<key>`
  from `_FIELD_KEYS`; `schema_validate._build_set_updates` builds dotted
  `runs.` paths from a change log. Both were found; others built the same way
  would not be.
- **Rows handed on in a variable** (`samples`, `features`, `sample_data`) were
  followed one or two calls deep, not exhaustively.
- **Receivers with other names** (for example a handle called `db[...]`) are
  not in the AST pass's list.
- **Tests that pass a rows dict through a variable** without the literal key
  are not counted in 9.8.

Nothing was left unclassified, but `edit_project_without_reversioning`'s merge
of an uploaded run file (`samples_to_dict(form_dict['file'])`) was not traced to
a form that sends it; #809 lists it as a path to check.
