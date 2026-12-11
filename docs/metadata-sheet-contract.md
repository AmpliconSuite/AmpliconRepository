# Metadata Sheet Contract

**Status:** agreed with the maintainer 2026-12-08 (PST): calls C1–C7 of §7, plus
instructions listing each standard column's accepted values and a check of the
sheet's content when an upload begins (§4.2–4.3). It answers three questions left
open during harmonization (#708): what an uploaded metadata sheet means and which
columns it needs; what the downloads serve; and what happens to columns the site
has no use for.
**Companion to** [metadata-harmonization-spec.md](metadata-harmonization-spec.md),
whose invariant I1 (raw metadata is never modified by harmonization) this contract
keeps. It narrows one item that spec put out of scope, upload validation (§4.2).
**Implemented:** on production since 2026-12-08 (main `ca213d9`, with a full
reindex). Where this document says what the site did *before* the contract, it
is marked as such.

---

## 1 · What a sheet is

A metadata sheet is **what the submitter states about each sample**, one row per
sample. The site stores every cell as written and derives its standardized values
from them. It never rewrites a stated cell to agree with a standardized value.

- **Formats:** `.csv`, `.tsv`, `.xlsx` (first worksheet). Every cell is read as
  text, so `053` stays `053`.
- **Required:** one column, `sample_name`, holding the sample's name on the site.
  A row may instead match on `original_sample_name` or `sample_name_alias` (§3.1).
  Column order does not matter. (Before the contract the create page said the
  second column must be `cancer_type`. Nothing enforced that, and many cohorts have
  no cancer type to give: cell-line panels, normals, models.)
- **Everything else is optional.** A sheet with only `sample_name` and one column is
  a valid sheet.

### 1.1 A first sheet and a later sheet

| | Effect |
| --- | --- |
| Sheet given when the project is **created** | The samples' metadata is the sheet. |
| Sheet given later, on the **edit** page | A patch. For each sample the sheet lists, each column the sheet has replaces that column's value. A **blank cell clears** it. Columns the sheet leaves out, and samples it leaves out, are unchanged. |

The patch behaviour is how the edit path works today (measured 2026-12-04 by
simulating uploads on copies of live documents); the contract makes it the
documented meaning. Its consequence: to fix a few values, upload a minimal sheet
(`sample_name` plus the columns being fixed, for the samples being fixed). There
is no way to delete a column outright other than blanking it on every row.

## 2 · Standard columns

The harmonizer reads a fixed list of column names for each standardized field
(`caper/caper/harmonize/evidence.py`), compared lower-cased. A column it does not
list is kept and shown, but no standardized value is derived from it. Sheets on
the site today use such columns for facts the site standardizes: `biological_sex`
and `age_in_years` are on the site and unread, so those samples have no
standardized sex or age although their sheets state both (measured on production,
2026-12-08).

The contract therefore names **one recommended column per fact**. A value written
in the field's own vocabulary is read at high confidence. Any other wording goes
through the same synonyms as every other column. A value that names nothing is
`unmappable` and waits for review. The upload is never refused for content.

| Column | What to write | Standardized field | Read |
| --- | --- | --- | --- |
| `sample_name` | the sample's name on the site | — | required |
| `oncotree_code` | an OncoTree code (`LUAD`) | `cancer_type`, `tissue` | read |
| `cancer_type` | the diagnosis in words | `cancer_type` | read |
| `tissue_of_origin` | organ of the primary tumour | `tissue` | read |
| `idh_status` | `mutant`, `wildtype` | `idh_status` (and `cancer_type`: GB, ASTR) | read |
| `h3_status` | `k27_altered`, `g34_mutant`, `wildtype` | `h3_status` | read |
| `codel_1p19q` | `codeleted`, `non_codeleted` | `codel_1p19q` | read |
| `specimen_kind` | `tumor_tissue`, `normal_tissue`, `biofluid`, `cell_line`, `pdx`, `organoid`, `patient_derived_other`, `engineered_model`, `other` | `specimen_kind` | read, since the contract |
| `specimen_site` | an organ, or `blood`, `bone_marrow`, `lymph_node`, `urine`, `ascites`, `pleural_effusion`, `pericardial_effusion` | `specimen_site` | read, since the contract |
| `disease_state` | `primary`, `metastatic`, `recurrent`, `second_malignancy`, `non_malignant` | `disease_state` | read, since the contract |
| `cell_line_name` | the line's name as you use it | `model` | read |
| `rrid` | a Cellosaurus accession (`CVCL_0023`) | `model`, `specimen_kind` | read |
| `species` | `Homo sapiens`, `Mus musculus` | `species` | read |
| `sex` | `female`, `male` | `sex` | read |
| `age` | age in years, a number | `age`, `pediatric` | read |
| `vital_status`, `days_to_death`, `days_to_last_follow_up` | `Alive`/`Dead`; days | `overall_survival` | read |
| `assay_strategy` | `wgs`, `wes`, `targeted_panel`, `other` | `assay_strategy` | read, since the contract |
| `assay_analyte` | `genomic_dna`, `cell_free_dna` | `assay_analyte` | read, since the contract |
| `assay_resolution` | `bulk`, `single_cell` | `assay_resolution` | read, since the contract |
| `assay_read_type` | `short_read`, `long_read` | `assay_read_type` | read, since the contract |

The new names are the field names the site already uses in its API, its search
form and, with a `std_` prefix, its TSV download. A submitter who reads one can
write the other.

Before the contract, the seven columns marked "since the contract" were not
read, and that mattered most for the assay: a sheet whose `assay_analyte`
column said `cell_free_dna` got `genomic_dna` from the site default, because the
column was invisible to the harmonizer (checked locally against rules at
`a62be38`, 2026-12-08; the same held for `specimen_kind` and `disease_state`).

In a standard column, wording that names no value is `unmappable`. For the
assay parts this differs from the site value of D18: an `assay_analyte` cell
reading "plasma" is a statement the site could not read, so the sample does not
fall back to `genomic_dna`.

Further spellings of existing facts are added as column synonyms, not as more
recommended names: `biological_sex` → `sex`; `age_in_years`, `age_years` →
`age`; `age_in_days` → `age`, converted, with years winning when both are
given. An age in days becomes completed years (days / 365.25, rounded down),
and the rule records the conversion (`column:age_in_days/365.25`).

The glioma markers have column synonyms of their own: `idh`, `idh1`,
`idh_mutation` → `idh_status`; `h3`, `h3k27m`, `h3f3a` → `h3_status`; `1p19q`,
`1p_19q`, `1p19q_codeletion` → `codel_1p19q`. Their cells take the spellings
pathology reports use (`R132H`, `K27M`, `codel`, `intact`; the full list is in
metadata-harmonization-spec.md §6.11). A marker is worth stating for a glioma;
for another cancer it is kept when stated, and otherwise does not apply.

No sheet on the site used any of the new names (production, 2026-12-08), so
adding them changed no value on the site. It changed the rule set, so it shipped
with a full reindex.

## 3 · Reserved columns

### 3.1 Identity

`sample_name`, `original_sample_name` and `sample_name_alias` identify the sample
and are not stored as metadata values. `sample_name_alias` offers renaming samples
to the alias (unchanged).

### 3.2 Derived columns are dropped

The TSV download appends the site's standardized values as `std_<field>` and
`std_<field>_source` columns (`amprepo_std_` when the sheet already used such a
name). On upload, a column with exactly one of those generated names
(`harmonize.display.export_columns()` under either prefix) is **dropped**, and the
upload says so.

Why: those cells are the site's output. Stored back as the submitter's statement,
a `site_default` value would come back as stated evidence, and a correction made
later by rule or by a reviewer would then meet a "stated" value and turn
conflicting. To state a value, write it in the standard column (`specimen_kind`,
not `std_specimen_kind`).

No sheet on the site has a column with a `std_` prefix (production,
2026-12-08), so the rule drops nothing anyone uploaded.

## 4 · Checks at upload

### 4.1 Structure: refused

Before the contract, a sheet with no `sample_name` column, or none of whose rows
named a sample of the project, was accepted and applied no metadata: the upload
preview warned in the browser, but the server took the sheet regardless. The
server now refuses both, with the preview's wording:

- no `sample_name` column;
- on the edit page, no row matching a sample of the project.

Duplicate `sample_name` rows stay a warning (the last row wins, as now).

### 4.2 Content: checked when the upload begins, never refused

The spec's rule that uploads accept any sheet stands for content. What changes is
that the submitter sees how the site will read the sheet as soon as the file is
chosen, before submitting it. The upload preview already parses the sheet in the
browser for its structural warnings; it now also sends the columns the site reads
to the server, which answers with `harmonize.sheet.check(rows)`, per standardized
field:

- which column(s) it will read, and which recognised-looking columns it will not
  (a `Sex` column read; a `biological_sex` column flagged if still unread);
- how many cells resolve, at which confidence;
- the distinct values that resolve to nothing (`unmappable`), with counts;
- samples whose columns disagree (`conflicting`).

It runs the resolver used by indexing, with no database or network, so the
report is what the site will store, short of human decisions and of what the
project's reference build says about species. Rows with the same evidence are
resolved once, so a sheet of thousands of samples costs a few hundred
resolutions. Only columns the site reads leave the browser. The same function
backs a command-line check (`scripts/diagnostics/check_metadata_sheet.py
<sheet>`), for checking a sheet before any upload.

### 4.3 Instructions

The create and edit pages list every standard column of §2 with its accepted
values, generated from the vocabulary the resolver uses (`harmonize.vocab`), so
the instructions cannot drift from what the site accepts. OncoTree codes are too
many to list; the instructions link to the pinned release's tree and say which
release it is. A template sheet with the standard columns as headers is offered
for download beside them.

## 5 · Downloads

| Download | Uploaded columns | Standardized values |
| --- | --- | --- |
| Project metadata TSV | every column, verbatim | `std_` columns after them (live since 2026-12-08) |
| Per-sample metadata JSON | every key, verbatim | the same `std_` keys as the sample's TSV row (since the contract) |
| API (`/api/v1/features/samples/`, one-sample endpoint) | `extra_metadata` | `harmonized` records (live) |

The per-sample JSON getting the TSV's keys keeps one naming across both files: a
script written against one reads the other.

### 5.1 Round trip

The promise: **download the project's sheet, edit cells, upload it on the edit
page, and only the edited cells change.** It is made for the **sheet download**
(`project/<id>/download_sheet`): `sample_name`, the identity columns and every
uploaded column, each cell as stored. It is not made for the metadata TSV,
which is an export. Uploading an unedited TSV back adds, as sheet columns, the
analysis's own values the TSV merges in: `reference_genome`,
`number_of_AA_amplicons`, `run_metadata_file`, `sample_description` and the
rest of the aggregator's per-sample record (measured locally on PCAWG and
GBM39, 2026-12-08). That record's keys are whatever the pipeline was given, so
the upload cannot tell them from a submitter's columns without reading every
sample's record. Sheets on the site do state some of these names themselves
(`reference_genome`, `sample_description`; production, 2026-12-08), so they
cannot simply be reserved.

Two things broke even the sheet's round trip (measured 2026-12-04, simulating
uploads on copies of live documents), and both are fixed:

1. Older uploads stored some numbers as numbers. The download writes `64.0`,
   the upload reads the text `"64.0"`, and the stored value changed type.
   Review groups are keyed on the text, so they re-keyed. Now a cell whose text
   equals the stored value's text keeps the stored value.
2. A blank cell in a `cancer_type`, `sample_type` or `tissue_of_origin` column
   wrote NaN onto every feature row's copy of that field, over the value the
   aggregator wrote. Now a blank cell clears what an earlier sheet put there
   (the row goes back to the aggregator's `Not Provided`) and leaves a value
   the aggregator wrote alone.

A third came up on dev: older uploads stored a blank cell as NaN, and the
upload dropped such keys. Blank over a stored blank is now no change, and the
download writes it as an empty cell.

A test downloads a sheet, uploads it back and asserts the project is unchanged.
Measured against production (2026-12-08 PST; a read-only copy of the sheet
fields of all 17 current projects with a sheet, run through the download and
the upload locally): 16 come back with every sample's metadata and every
feature row unchanged. In one, 140 samples that never had an
`original_sample_name` get one, from their current name. The upload records
that identity whenever a sheet names a sample, so it is a one-time fill.
A second round trip changes nothing anywhere. A project still in the older
storage form, with the metadata copied onto every feature row, is converted to
one copy per sample by any upload; its samples read the same.

## 6 · Columns the site has no use for

Kept, all of them: stored verbatim under the name the submitter typed, shown on
the sample page, written to every download, served by the API. There is no limit
on their number beyond the project's 16 MB record, which the upload already
checks. A column the harmonizer does not read today may become evidence later:
adding a name to `evidence.py` is a rule change, which reindexes. The stored cells
do not change.

Harmonization never writes to them (I1), and the site never removes one except
when the submitter blanks it (§1.1).

## 7 · Decisions

All seven agreed 2026-12-08 (PST).

| # | Call | Recommendation |
| --- | --- | --- |
| C1 | Only `sample_name` is required; nothing else, including `cancer_type` | yes |
| C2 | The standard columns of §2, including the seven new names, plus the column synonyms (`biological_sex`, `age_in_years`, `age_years`, `age_in_days`) | yes; prod rollout is code plus a full reindex, its own ask |
| C3 | Generated `std_` / `amprepo_std_` columns are dropped on upload (§3.2) | yes |
| C4 | The server refuses a sheet with no `sample_name` column, or one matching no sample on edit (§4.1) | yes |
| C5 | The per-sample JSON gains the TSV's `std_` keys (§5) | yes |
| C6 | The two round-trip fixes (§5.1) | yes |
| C7 | The create page's instructions and example table are rewritten to §1–2. The example puts the organ in `tissue_source_site`, which the site reads as cancer-type text; the organ is read from `tissue_of_origin`. | yes, as plain copy; layout left to the UI work |

Build order: C2 in `evidence.py`; `harmonize.sheet.check` and its command-line
script; C3, C4 and C6 in `extra_metadata` and the upload views; C5; the
instructions and the upload-time check (§4.2–4.3, C7); tests throughout; dev; then
prod, with the reindex C2 needs, as one ask.
