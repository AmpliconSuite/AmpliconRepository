# AmpliconClassifier "unknown" regions: plan

Status: design settled 2026-12-11 (Jens); storage decided 2026-12-14 and changed
2026-12-23 (regions go on the per-sample documents, see "Storage (2026-12-23)");
phase 0 measured; aggregator done (8.4.0, on prod since 2026-12-14). Issue #805.

## The gap

When AmpliconClassifier (AC) finds ecDNA or BFB in an amplicon, it puts the
amplicon's other copy-number-filtered segments in a feature called `unknown_1`
(`ampclasslib/ac_annotation.py`, the `else` branch that sets
`feature_dict["unknown_1"]`). Those are amplified segments of the same amplicon
that are not part of the ecDNA or BFB structure. **They exist only because an
ecDNA or BFB was found.** AC already treats them as second-class:

| AC output | `unknown_1` included? |
|---|---|
| `*_classification_bed_files/*_unknown_1_intervals.bed` | yes |
| `*_gene_list.tsv` (gene, `gene_cn`, truncation, oncogene flag) | yes |
| `*_features_to_graph.txt` | no (`ac_io.py`, `if not feat_name.startswith("unknown")`) |
| `*_feature_basic_properties.tsv` (size, median/max CN) | no (`amplicon_len_and_cn` skips it) |
| `*_result_table.tsv` / `.json` | no (`discover_feature_specs` never makes the row) |

The site builds its feature rows from the aggregator's `run.json`, which comes
from the result table, so the site never sees them. The aggregator keeps the BED
files and `gene_list.tsv` in the project archive, so the data is stored but
nothing shows it. AC 1.5.2 has the same exclusion.

## Design principle

**An unknown region is not a feature.** It belongs to the ecDNA/BFB feature(s)
of its amplicon. That means:

- No classification value, no class filter, no "search for unknown". Nothing
  counts it: not summary bars, project/sample classifications, `site_statistics`,
  or feature counts.
- With the region toggle on (off by default), a gene search that hits a gene in an unknown region returns the **parent
  ecDNA/BFB feature row**, and the row shows that the gene was found in the
  amplicon's other amplified segments, not in the ecDNA/BFB itself.
- On the sample page it is shown **nested under each parent feature**, not as a
  row of its own.
- An unknown region whose amplicon has no ecDNA/BFB feature left is dropped
  (see "Orphan regions" below).

## Measurements

**On prod (read-only, 2026-12-11, database `caper`):** 0 of 159,915 feature rows
across all 258 project documents (heads and old versions) mention `unknown`;
`feature_index` (48,043 rows) has 0 too. No past AC or aggregator version ever
put these regions on the site.

**What the site doesn't show (from the lab's internal AC 2.0.1 reruns of the pancancer
cohorts, 2026-12-11; the prod scan below shows prod holds the same run).**
An *unknown-only* gene appears in a sample's unknown regions and in none of that
sample's ecDNA/BFB/other features. A search for that gene in that sample finds
nothing today.

| Cohort | unknown regions | unknown-only (sample, gene) | of which CN >= 8 | oncogenes | oncogenes CN >= 8 | samples with an unknown-only oncogene |
|---|---:|---:|---:|---:|---:|---:|
| TCGA full | 389 | 8,047 | 2,945 | 649 | 274 | 211 |
| PCAWG full | 327 | 5,806 | 2,067 | 469 | 216 | 147 |
| HMF | 710 | 12,947 | 2,991 | 1,028 | 319 | 344 |
| CCLE | 141 | 2,451 | 972 | 155 | 67 | 51 |
| DepMap | 128 | 1,973 | 579 | 119 | 43 | 44 |
| GLASS | 18 | 141 | 104 | 18 | 15 | 9 |

(Regions counted here are those with at least one gene; the BED counts below
include gene-free regions too.)

The most frequent unknown-only oncogenes are CCND1, FGF3, FGF4 and CTTN, each
20 to 43 times in TCGA, PCAWG and HMF. Others include MYC, ERBB2, CDK4 and
PDGFRA. The CN >= 8 cut-off is only for illustration.

**How many parents a region has (same reruns, counted from BED files):**

| Cohort | amplicons with an unknown BED | one ecDNA or one BFB | several ecDNA/BFB | none (orphan) |
|---|---:|---:|---:|---:|
| TCGA full | 450 | 417 (93%) | 33 | 0 |
| HMF | 884 | 797 (90%) | 87 | 0 |
| PCAWG full | 396 | 360 (91%) | 36 | 0 |
| CCLE | 160 | 141 (88%) | 16 | 3 |

So nesting under one parent is the common case, but 7-12% of amplicons have
several (mostly ecDNA x2; a few ecDNA + BFB). Some of these amplicons also have
a FAN feature, which spans the whole amplicon. Every gene in the region is then
already in FAN's gene list, but FAN is not a parent.

**Orphan regions.** The 3 CCLE orphans (PANC1005_PANCREAS amplicon1,
OVCAR4_OVARY amplicon2, NCIH1876_LUNG amplicon3) are classified No-FSCNA. AC
removed their ecDNA/BFB after annotation, but the `unknown_1` BED (and, it
seems, its gene-list rows) remained. AC's own test
`test_unknown_remainder_does_not_keep_amplicon` confirms the amplicon status
correctly ignores it. The output files don't. The site should drop orphans.
Whether AC should stop writing them is an AC question.

**Prod's stored archives, phase 0 (read-only, 2026-12-11).** These are all 87 live
heads with an archive (11.7 GiB). The scan streams each archive from GridFS and reads every
`*_gene_list.tsv` and `*_classification_bed_files/*_intervals.bed` name. It ran in two parts:
archives under 200 MiB before that evening's deploy, the 12 larger ones after it.

| Scope | projects | with unknown gene rows | regions (with genes) | unknown-only (sample, gene) | unknown-only oncogene pairs | samples with one | unknown BEDs | orphan BEDs |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| All scanned (1 failed) | 86 | 63 | 3,373 | 71,099 | 4,891 | 1,531 | 4,168 | 0 |
| Public | 31 | 28 | 2,844 | 57,408 | 4,127 | 1,303 | 3,707 | 0 |

- **Prod's large cohorts are the same AC run as the local reruns above.** TCGA
  unfiltered (8,047 / 649 / 211), PCAWG unfiltered, HMF, CCLE and DepMap match
  the local table exactly.
- **Most affected public projects:** HMF (1,028 oncogene pairs, 344 samples),
  TCGA unfiltered (649, 211), PCAWG unfiltered (469, 147), PCAWG (392, 125),
  Human Cancer Models Initiative (329, 94), CUGA (326, 109), Pediatric
  Pancancer (325, 76).
- **An archive with genes but no BEDs:** one private project with an old
  archive layout (per-sample gene lists) has unknown gene rows but no
  `_intervals.bed` files. The backfill can give it region genes but no BED
  download.
- **Old AC versions wrote them too.** Projects with unknown rows by recorded
  `AC_version`: 1.3.3 (3 of 3), 1.4.2 (2 of 3), 1.5.1 (2 of 7), 2.0.0 (4 of 5),
  2.0.1 (20 of 24), unrecorded (20 of 31). Zero rows usually means no ecDNA/BFB,
  not a missing file. So a backfill from stored archives covers old projects
  as well; it is not limited to AC 2.x.
- **No orphans on prod.** The 3 orphans came from the newer local
  AC rerun of CCLE, so the backfill still drops orphans, but prod may have none.
- **Parser hazard:** one project's archive failed with `line contains NUL` in a
  gene list. The backfill must handle a malformed gene list (skip that
  file and report it). It must not stop the run or drop the project silently.
- 3 private test projects have no gene list at all.

## What to store

A region is per **amplicon**, so store it once per amplicon and point to it
from the parent features. The BED file must not be copied onto each parent.
That repeats the per-feature-copies defect, where sample-level files were
stored once per feature.

Decided 2026-12-14 (Jens):

- **The region BED is a GridFS file, handled like other feature BEDs.** There is one per amplicon,
  and its id is referenced from each parent, never copied. It joins the file-key lists
  (`GRIDFS_FILE_KEYS` and the delete/purge paths).
- **Backfill every stored version**, not only current ones. Old versions are citable and
  served by the API.
- ~~On the project document first.~~ Replaced 2026-12-23: on the per-sample documents
  (see "Storage (2026-12-23)").

Record sketch: per sample, per amplicon, `{amplicon_number, genes: [{gene, gene_cn,
truncated, is_canonical_oncogene, ncbi_id}], unknown_amp_mode_BED_file (GridFS id),
size_bp}`. `size_bp` comes from the BED. Median/max CN would need the graph file, which AC
skips for these regions. Each parent ecDNA/BFB row carries only what search and listing
need: the region's gene and oncogene names, and the BED id.

**Index fields.** On each parent's `feature_index` row, add region gene names, oncogene names and
**gene IDs**, kept separate from `All_genes`/`Oncogenes`. Human gene search matches NCBI
Gene IDs (`gene_term_clause` queries `gene_ids`); its non-human branch matches names.

### Storage and the 16 MiB limit (measured 2026-12-14)

This is the stop condition, and it is met. Added BSON bytes, estimated from the AC 2.0.1
pancancer runs that prod's large cohorts hold (they match prod exactly, per phase 0). Gene
rows are deduplicated, and orphans dropped:

| Cohort | regions with a parent | parent rows | region gene rows | per-amplicon record + names on parents | names only on parents |
|---|---:|---:|---:|---:|---:|
| HMF | 710 | 800 | 16,256 | 2.26 MB | 0.40 MB |
| TCGA unfiltered | 389 | 424 | 10,207 | 1.39 MB | 0.23 MB |
| PCAWG unfiltered | 327 | 366 | 8,100 | 1.13 MB | 0.20 MB |
| CCLE | 138 | 158 | 3,185 | 0.44 MB | 0.08 MB |

HMF was 15.11 MiB on prod on 2026-11-07 (#735). That leaves about 0.8 MB under `LIMIT_BYTES`
(16 MiB − 128 KiB), less any sample metadata added since. The full record does not fit.
Names only might fit today, but it would use up half or more of the room #735 needs for
HMF's metadata. HMF's current size has not been re-measured.

### Order of work (Jens, 2026-12-14)

- **#735 comes first.** Site storage waits until feature rows have moved out of the project
  document. HMF's head measured 15.27 MiB on prod on 2026-12-14, 96.2% of `LIMIT_BYTES`,
  leaving 0.63 MB. The next largest project is at 60%.
- **The aggregator goes ahead now** (8.4.0, below).
- **Backfilling old versions is lower priority.** A version without region data gets a
  warning flag, like the existing pre-AC-2.0 one (`AC_VERSION_OUTDATED` / `has_outdated_ac`).
  The backfill doesn't need re-aggregation: it runs the same function on the files already
  in each stored archive. Old archive layouts vary, and some hold more than one AC
  generation, so a backfill must check that a region's files come from the same AC run
  as the version's feature rows.

## Storage (2026-12-23)

Jens, 2026-12-23: regions go on the per-sample documents that #735 created, not on the
project document. While `runs` is still written (in every `PROJECT_SAMPLES` mode but
`samples_only`, saves write both layouts) the feature rows stay on the project document, so
region data must not go on the rows either: it would put HMF back at the 16 MiB limit.

- **Sample document:** an optional `unknown_amp_mode` list beside `features`, one record
  per region of that sample: `{amplicon_number, feature, parent_feature_ids, genes,
  size_bp, unknown_amp_mode_BED_file}`. `genes` and the rest are the aggregator's record
  unchanged; `bed_file` (a path in the archive) is replaced by the GridFS id, or
  `Not Provided` without a usable BED.
- **Every save carries them forward.** A save writes a complete new revision of a
  version's samples, so the store copies each sample's `unknown_amp_mode` from the
  revision it replaces, matched by run key and sample name. Only an upload and the
  backfill set them.
- **Project document:** `unknown_amp_mode` = `{format, regions, samples, source}` says
  regions are known for this version (absent: built before aggregator 8.4.0 and not
  backfilled yet, which is what the warning flag reads). `unknown_amp_mode_files` =
  `[{Sample_name, unknown_amp_mode_BED_file}]` names every region BED the version
  holds, written in the same update as the samples. File ownership stays on the
  project document, where every file-in-use check already looks (`version_file_ids`,
  `iter_backlinks`, `version_file_sharing`, the purge and orphan scripts), so region
  BEDs are protected, deleted with their version and reused by a successor by those
  checks unchanged. About 45 bytes a region: HMF's 710 regions add about 32 KB.
- **`runs` mode stores no regions.** Its saves drop the sample documents' marker, so
  there is nowhere to read them from. The status counts the samples with regions and
  the marker counts those its revision holds; `project_samples.regions()` reads them
  as not known whenever the two differ (after a `runs`-mode save, or sample documents
  built again from `runs`). The file list stays, so no file is orphaned, and the
  backfill restores the regions, reusing the listed files.

## Where to build it

There's no result-table row to add any more, so AC doesn't have to change.
The aggregator already reads AC's output to build `run.json`.

- **Aggregator (done in 8.4.0, branch `unknown-amp-mode`, not yet released):** `unknown_amp_mode_regions()` in `asa_unknown_amp_mode.py`, that reads
  `gene_list.tsv` and the `unknown_N` BEDs, drops orphans, and writes a
  per-amplicon `unknown_amp_mode` block into `run.json`. New uploads get it from
  the next aggregator release.
- **Site, existing projects:** a management command that opens each stored
  archive, calls **the same aggregator function**, and adds the block. No
  re-aggregation, so no new version and no change to download counts.
- **AC, optional:** stop writing orphan BEDs/genes; optionally report size and
  median/max CN for the region in its own small table. Neither is needed to
  start.

## Decisions (Jens, 2026-12-11)

- **Several parents:** the region is shown under **each** parent on the sample
  page, and a gene search returns **each** parent row.
- **Home page:** the only number this could touch is "other fsCNA". Unknown
  regions are not counted there. Because a region has no classification, that
  holds as long as nothing gives it one. (Which classes "other fsCNA" sums is
  being changed separately; it is not part of this plan.)
- **API:** gene search (`gene_any` / `gene_all`) can match region genes and
  return the parent rows; off by default (see the third round).
- **Name:** no spaces; settled as `unknown-amp-mode` (see the third round).
- **Not first-class:** no class, no filter, no search for the region itself.

## Where gene counts are affected

Checked against the code on 2026-12-11. Region genes are kept in their own
fields (not added to `All_genes` / `Oncogenes`), so only the places that are
deliberately taught to read those fields change:

| Place | Reads | Effect |
|---|---|---|
| Search results, row count and "N samples" header | `feature_index` gene match | None with the toggle off (the default). With it on, region matches are added and counted separately. |
| API `/features/` `count`, `sample_count`, `reference_builds` | same query | Same as the UI: unchanged unless the region parameter is set. |
| Search with a class filter, e.g. ecDNA + CCND1 | same | The risk of misreading. With the toggle on, ecDNA rows where CCND1 is only in the amplicon's unknown region would count as "ecDNA + CCND1". This is handled by the toggle being off by default and a split count when it is on (next section). |
| Home "other fsCNA" | classification counts | None (regions have no class). |
| Co-amplification graph (`coamp_graph.py`) | each feature's `All_genes` | None, and it should stay that way: an edge means "on the same ecDNA". |
| `gene_catalog` (`rebuild_gene_catalog`) | index `genes` / `oncogenes` | None. It has no reader apart from `compare_search_paths`. A gene seen only in regions would be absent from it; that's a hazard only if something starts reading it. |
| Gene autocomplete (`gene_ids.gene_suggestions`) | the refGene gene map | None: it does not depend on the corpus. |
| Planned frequency explorer (#791) | not built yet | Must decide when built; default: on-feature only. |

## Search and download behaviour (Jens, 2026-12-11, second round)

- **Opt-in toggle, default off:** "Include adjacent unknown amplification mode
  regions" on gene search. Off: a gene search matches only genes on the
  features themselves, exactly as today. On: parents whose amplicon carries the
  gene in its unknown region are returned too.
- **Split count when on**, with region matches presented as separate but
  related, e.g. "95 samples with CCND1 on an ecDNA, plus 25 where it is in an
  adjacent unknown region of an ecDNA amplicon". Because the toggle is off by
  default, the default count still means what it says. This answers the
  class-filter misreading risk.
- **Hidden until asked for:** region genes are not shown inline on the parent's
  row. They appear in the expandable sub-row, on the search results and on the
  sample page.
- **Downloads:** today the sample and batch downloads write one BED per feature row
  (`Feature_BED_file`) plus the CNV BED (`views.py`, the per-feature loop).
  **Unknown-region BEDs are not included.** Only the full project download,
  which is the stored archive, carries them. Plan: add each amplicon's region
  BED to the sample/batch downloads once per amplicon, and offer it for single
  download from the expandable sub-row.

## Settled in the third round (Jens, 2026-12-11)

- **Token: `unknown-amp-mode`.** Use it as the API value and the stored marker. Field names use
  underscores (`unknown_amp_mode_genes`, `unknown_amp_mode_bed`).
- **Hint line when the toggle is off:** if region matches exist, show one line,
  e.g. "25 more samples have CCND1 in an adjacent unknown amplification mode
  region — include them", which turns the toggle on. Costs one extra count query per
  gene search.
- **API:** the region parameter (e.g. `include_unknown_amp_mode=true`) is off by default,
  like the UI. The response always reports the region-only match count, so a
  client can see what it skipped. Each returned row carries
  `matched_in: feature | unknown-amp-mode`.

## Open questions

1. The remaining UI details (sub-row layout, wording on the sample page) are
   best settled on a local prototype.

## What must not change (the test of any implementation)

- Every reportable count: summary bars, project and sample classifications,
  `site_statistics`, feature counts, classification facets. On dev and prod
  backfills, the probe must show 0 change in these.
- The set of feature rows: none added, none removed.
- What changes: parent rows gain region fields, and `feature_index` gains
  region-gene fields. With the toggle off, gene search results are
  identical to today's; diff a set of searches before and after to prove it.

## Phases

0. **Measure prod's archives** (read-only). Done 2026-12-11 (see Measurements).
1. **Decide.** Done 2026-12-11; sub-row layout is left to the local prototype.
2. **Aggregator** function + `run.json` block, released, with tests on a
   multi-parent amplicon, an orphan and an archive without regions.
3. **Site:** storage, index schema bump, search, sample page, API, downloads,
   docs (llms.txt, API docs, user docs). Local first. In parts:
   1. Storage and the upload (2026-12-23): uploads since aggregator 8.4.0 store
      their regions. Known gap: the in-place sample removal fallback (a "replace
      entire project" with no file) leaves the version's regions "not known",
      as the status and the marker then count different samples; it never
      reads as wrong data, and every listed BED stays named.
   2. Backfill command for stored versions (every version, chain order, so a
      successor reuses its predecessor's BEDs), with an undo record.
   3. Index, search toggle and API.
   4. Sample page sub-row, downloads, the "no region data" warning flag, docs.
4. **Dev:** deploy, run the backfill, rebuild `feature_index`/`sample_index`,
   and check the probe (reportable counts and feature-row count unchanged).
5. **Prod:** the backfill is a prod write, so it needs its own ask. Use a state
   probe, a staged run and an undo record, then rebuild the indexes.
