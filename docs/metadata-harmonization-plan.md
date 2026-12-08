# Sample Metadata Harmonization — Implementation Plan

**Status:** agreed in outline, 2026-12-03 (phase order accepted; dev is the
test venue). Phase 0 built 2026-12-03. Phase 1 built and on dev 2026-12-03, where
its three dev criteria hold; not on prod. Written against
[metadata-harmonization-spec.md](metadata-harmonization-spec.md) as merged in
#709 (2026-10-31). Tracking issue: #708.

The spec says what the system must do. This document says in what order it is
built, where each piece lives, what each phase ships, and how each phase is
shown to work. Section references (§n) are to the spec.

---

## 1 · Shape of the plan

Six phases. Each one ships on its own, leaves the site in a consistent state if
the next is never built, and ends with a measurement rather than a claim.

**Dev is where every phase is tested.** Each phase goes local → dev → check in
→ prod. Its "done when" measurements are taken on dev, and prod gets the phase
only after the check-in. Dev's corpus is smaller than prod's, so a measurement
that has to hold across the whole corpus (coverage, the baseline) is also taken
read-only against prod before the phase is called done.

| Phase | Ships | User-visible? | Prod write it needs |
| --- | --- | --- | --- |
| 0 | Vocabulary files and a deterministic resolver, run offline against the public corpus | No | None |
| 1 | Harmonized values computed during indexing and stored on index rows | Admins only (coverage page) | `rebuild_feature_index` after the schema bump; seeding the rule store |
| 2 | Search filters, API fields, filters and facets, site statistics, sample and project pages, TSV columns | Yes | None beyond a deploy |
| 3 | Review interface, decision log, admin rule editing and publication | Owners and admins | None beyond a deploy |
| 4 | Curator interface, worker, stub backend, project inference; then a real backend | Values marked `curator` / `project_inference` | Enabling the backend |
| 5 | Email notifications | Owners and admins, by email | None beyond a deploy |

Why this order:

- **Phase 0 answers whether the deterministic stages are worth building as
  specified**, before anything is stored. Acceptance criterion 10 asks for a
  per-field baseline from those stages alone; producing it first means every
  later number has something to be compared against.
- **Consumers (2) before review (3).** Deterministic values are `high` or
  `medium` confidence by definition (§7.2), so they can be exposed before
  anyone reviews them. Exposing them first also shows reviewers what their
  decisions will change.
- **Review (3) before the curator (4).** The curator only produces values
  that need review, and its backend is the spec's one open question (§19).
  Building it last gives that decision the most time and the most evidence:
  by phase 4 the residue the curator must handle is a measured list, not an
  estimate.
- **Email (5) last**, because it needs both the worker and review. The *seen
  set* it depends on is not deferred: see §4.4 below.

---

## 2 · Where the code lives

A package, because the spec describes about ten separable concerns and
`views.py` is already 7,766 lines.

```
caper/caper/harmonize/
  __init__.py
  vocab.py        # pinned OncoTree release, NCIt definitions, enumerations; read-only, loaded once
  rules.py        # synonyms, crosswalk, search groupings, criteria notes: published versions
  normalize.py    # blank-equivalence, case/punctuation folding (§6, §9.1)
  evidence.py     # which sheet columns are evidence for which field; the group key
  resolve.py      # PURE: project + rules + decisions + curator answers -> per-sample §7 records
  decisions.py    # the append-only decision log and "most recent wins" (§10)
  seen.py         # the append-only seen set (§14)
  curator/
    contract.py   # request/response types, validation (§11.1–11.2)
    stub.py       # deterministic test backend
    <backend>.py  # the real one, once chosen
  worker.py       # the queue and the run loop (§12)
  notify.py       # the four email events (§16.1)
caper/vocab/
  oncotree_2026_11_20.json.gz   # the pinned release, as fetched
  ncit_definitions.tsv.gz        # definitions for every NCIt code the release references
  SOURCES.json                   # what was fetched, from where, when, with checksums
  seed_rules.json                # initial synonyms, crosswalk, groupings, criteria notes
scripts/maintenance/build_vocab.py   # fetches and writes caper/vocab/
caper/caper/management/commands/harmonize.py   # the worker entry point
```

`caper/vocab/` follows the precedent of `caper/gene_map/` and `gene_ids.py`:
the pinned vocabulary is a committed file built by a script, loaded once per
process, so the site never calls `oncotree.mskcc.org` or the NCIt service at
request time (§5.1), and a release upgrade is a commit plus an admin-triggered
migration (§5.1, last bullet).

`resolve.py` is pure — no database handle, no clock, no network. Everything
the resolver needs is passed in. That is what lets phase 0 run it offline
against a JSON snapshot, lets the tests be hermetic, and lets the drift check
recompute exactly what indexing computed.

---

## 3 · Storage

The spec fixes roles and authority (§14) and leaves names to this plan.

| Spec role | Collection or file | Authority | Notes |
| --- | --- | --- | --- |
| Vocabulary store: OncoTree, NCIt definitions | `caper/vocab/*` (committed) | yes, versioned by git | Read-only at runtime. |
| Vocabulary store: synonyms, crosswalk, groupings, criteria notes | `caper/vocab/seed_rules.json` through phase 2; `harmonization_rules` from phase 3 | yes, versioned | Phases 1–2 read the committed file: a change is a reviewed PR, and the rule-set version is the file's content hash. Phase 3, which brings admin editing, moves it into `harmonization_rules` (one document per published version, plus a `#current` pointer), seeded from the file. Small (about 150 entries, 2026-12-03), so a whole version is one document. |
| Vocabulary store: Cellosaurus cache | `harmonization_cellosaurus` | yes (cache with fetch date) | Filled by the worker only, never at request time. |
| Decision log | `harmonization_decisions` | yes, append-only | Keyed by `version_chain_id`; indexed on `(version_chain_id, field, group_key, decided_at)` and `(version_chain_id, sample_name, field, decided_at)`. |
| Curator answers | `harmonization_curator_answers` | yes, append-only | Keyed by request hash (§11.5), with `version_chain_id`, `field`, `group_key`. |
| Seen set | `harmonization_seen` | yes, append-only | `(version_chain_id, kind, key)` unique; `kind` is `sample` or `group`. |
| Work queue | `harmonization_jobs` | operational | Same lease-and-slot shape as `coamp_builds`. |
| Group registry | `harmonization_groups` | derived | Per chain, per field, per group key: current value, status, sample count. What the review interface pages over. |
| Harmonized sample values | on `sample_index` documents | derived | A `harmonized` sub-document per run. |
| Feature-index rows | on `feature_index` rows | derived | A `harmonized` sub-document, flattened enough to index (§3.2 below). |

Every derived store above goes into `feature_index.DERIVED_COLLECTIONS` and
`DERIVED_DRIFT_CHECKS`, so the existing guard test refuses a derived
collection with no drift check.

### 3.1 How harmonization joins indexing

Stages 2–3 run "as part of indexing" (§8), so `index_project` calls the
resolver and writes its output onto the rows it already writes:

```
index_project(project)
  rows    = feature_rows_for_project(project)
  samples = sample_documents_for_project(project)
  h       = harmonize_for_index(project)        # never raises; every project, private included
  attach h to rows and samples; upsert this chain's harmonization_groups
  record new samples and group keys in harmonization_seen   # both: reviewable (public/hidden) only
```

Four consequences, each of which the plan has to carry:

1. **The digest gains inputs.** A row now depends on more than the project
   document: on the published rule-set version, and on the chain's decisions
   and curator answers. `project_digest` folds in the rule-set version and a
   per-chain *harmonization stamp* (the latest `decided_at` and answer id for
   the chain). Without that, a decision would change what the rows should hold
   while `--check` kept reporting the project as current — the same
   unmeasured-derived-store failure `DERIVED_DRIFT_CHECKS` exists to prevent.
2. **`SCHEMA_VERSION` 7 → 8**, so deploying phase 1 is a two-step deploy:
   restart, then `manage.py rebuild_feature_index` (on prod a separate ask).
   `/api/v1/features/` returns 503 in between, by design.
3. **`INDEX_SOURCE_PROJECTION` gains** `version_chain_id`, and the
   project-level build (`Genome_build`, `reference_genome`) for a sample whose
   rows name none (a sample with no features). The per-run build is already
   there as `Reference_version` in `runs`. `description` joins them in phase
   4: only project inference reads it, and adding it earlier would make every
   description edit a reindex for nothing.
4. **Failure isolation (I5).** `harmonize_for_index` catches everything,
   logs, and returns no harmonized values; the manifest records
   `harmonization: failed` so the drift check names the project. A
   harmonization bug can therefore take values out of harmonized search but
   never take a project out of gene search.

**Visibility comes almost for free.** A visibility change already reindexes
the project (`project_events.project_visibility_changed`). Rows carry their
project's visibility, and every reader filters by access, so making a project
private takes its harmonized values out of everyone else's results in the same
operation, and drops its review groups (§13) — I2 holds by construction, and
acceptance criterion 8 tests it. (Until 2026-12-05 private projects were not
harmonized at all.)
Decisions are keyed by chain and live outside the project, so they survive
the round trip and return when the project becomes public again.

### 3.2 What the row stores

Filters need indexable scalar or array fields; the full §7 record is for
display. So each row's `harmonized` holds both:

```
harmonized: {
  cancer_type: 'GB',
  cancer_type_path: ['BRAIN', 'DIFG', 'ADIFG', 'GB'],  # ancestors + self; one equality match = subtree filter
  groupings: ['GBM'],                                    # search groupings the value falls in (§5.3)
  tissue: 'BRAIN',                                       # set even when the cancer type is not
  specimen_kind: 'tumor_tissue', disease_state: 'primary', species: 9606, sex: 'female',
  age_years: 54.0, pediatric: false, has_os: true,
  assay_strategy: 'wgs', assay_analyte: null, assay_resolution: null, assay_read_type: 'short_read',
  min_confidence_rank: 2,                                # lowest confidence across fields: low 1, medium 2, high 3, human 4
  absent: ['age:missing', 'model:not_applicable', …],    # field:reason, so absence is filterable (§7.3)
}
```

`harmonized` is `null` on every row of a project whose harmonization failed.

The full §7 records are on the **sample document** (`sample_index`) only, as
`harmonized.records` beside the same flat fields: a feature row would carry
one copy per feature (Hartwig: 9,090 rows, 4,170 samples), and the records are
about 4–5 KB per sample (local corpus, 2026-12-03). A consumer that shows
provenance for search results reads them for one page of samples, by
`sample_key`.

`cancer_type_path` is what makes the descendant match of §15.1 a single
indexed equality on a multikey array (`{'harmonized.cancer_type_path': 'LUNG'}`).
DocumentDB rejects a compound index with two array fields, and `genes` is
already an array on these rows, so `cancer_type_path` gets its own index and
is never compounded with `genes`; this is the same constraint that put oncogene
status in the gene catalog.

Group membership is not stored on rows. A decision on a group finds its
samples through `harmonization_groups`, which lists them.

### 3.3 A decision reindexes the project

A review decision changes harmonized values, and the simplest correct way to
put them on the rows is to reindex the chain's head through the existing
`reindex_project`, which already serializes writers per project and re-reads
the source. That costs one full index build per decision request (a bulk
action is one request).

**Gate before phase 3:** measure `index_project` on the largest project
(Hartwig, 4,170 samples) on dev. If it is a few seconds, keep this design and
run the reindex off the request (enqueue a job). If it is too slow to give a
reviewer prompt feedback, fall back to a targeted `update_many` on the rows of
the affected samples, with the full rebuild and the drift check still the
authority. The choice is made on the measurement, not now.

---

## 4 · Phases

### Phase 0 — Vocabulary and the deterministic baseline (offline)

**Build:**

- `scripts/maintenance/build_vocab.py`: fetch `oncotree_2026_11_20` (tumour
  types with `externalReferences`, `history`, `precursors`, `revocations`),
  the NCIt definitions for every NCIt code it references, and write
  `caper/vocab/` with `SOURCES.json` checksums.
- `vocab.py`, `normalize.py`, `evidence.py`, `resolve.py` (stages 2–3 only).
- `seed_rules.json`: the crosswalk of §5.2 (TCGA study codes, legacy GBM, DOID),
  the GBM and precursor-lesion groupings of §5.3, the extension nodes of §5.8
  (Barrett esophagus, chondroma and others the release lacks), the criteria
  notes of §5.7, and a first synonym list.
- `scripts/diagnostics/harmonization_baseline.py`: pulls the public corpus
  from the read API (as the spec's §2 measurement did), runs the resolver, and
  writes a report: per field, samples resolved by `id_lookup`, by `synonym`,
  `conflicting`, `unmappable`, `missing`; plus every distinct unmappable value
  with its sample count, largest first.

**Done when:**

- The baseline report exists and is dated, and becomes the number the curator
  is later measured against (acceptance 10).
- Acceptance 1, 3, 4, 6, 7 and 11 hold on the snapshot (these need only the
  deterministic stages).
- The unmappable list has been read by a person. Each entry is either a new
  synonym (site-wide meaning), a crosswalk entry, or left for the curator.
  This is where the seed synonyms come from; they are not written by guessing
  ahead of the measurement.

No site code changes, no database writes. The output decides whether the
synonym table is worth an admin editing UI (phase 3) or is small enough that a
reviewed file is sufficient for a while.

### Phase 1 — Stored, indexed, measured

**Built 2026-12-03:** `harmonize/indexing.py` (pure: which samples, their
flat values, their groups, per-field coverage), `harmonize/store.py` (the
group registry and the seen set), `harmonize/coverage.py` and
`/admin-harmonization/` (corpus and per-project pages). The manifest records,
per project, `harmonization.status` (`ok`, `failed` with the stage that failed,
or `not_harmonizable`), the rule-set version, per-field counts by outcome,
and a digest of its groups. `rebuild_feature_index --check` reports three
new findings: `harmonization_failed`, `groups_changed` and `seen_missing`;
stray groups are counted with the other stray rows. The digest gains the
rule-set version, the vocabulary version, `RESOLVER_VERSION`, the lineage and
the project build, for harmonizable projects only: a private project's rows do
not read them. Decision and curator-answer stamps join it when those stores
exist (phases 3 and 4).

A group can hold samples that came out differently: a field that reads
another field's value (survival reads the specimen kind) can split one
evidence tuple. Each group therefore stores its outcomes with a count each,
rather than one value.

**Build:**

- `rules.py` reading `seed_rules.json` (P3: the file until phase 3; no
  collection and no seeding write in this phase).
- The indexing hook of §3.1, the row shape of §3.2, `SCHEMA_VERSION` 8, the
  digest inputs, the derived-collection registrations and their drift checks.
- `harmonization_groups` populated during indexing.
- `harmonization_seen` written during indexing, **from this phase on** (§4.4).
- An admin page: per project, share of samples harmonized per field and by
  source, the unmappable values, conflicting groups. This is §12's
  *Observable* for the deterministic stages, and the first place the data can
  be checked on dev against prod's shapes.

**Done when:**

- `rebuild_feature_index --check` reports the corpus current on dev after the
  rebuild, then reports a project stale after a change to `seed_rules.json`, and
  current again after its reindex.
- Dev's coverage page agrees with phase 0's baseline for the projects dev
  shares with prod. (Dev's corpus is not proof of an invariant; prod is
  measured read-only after its rebuild.)
- Making a dev project private removes its harmonized values from every row in
  the same reindex (acceptance 8, first half).

### Phase 2 — Consumers

In this order, because each is cheaper to test than the next:

1. **API** (`api_features.py`, `api_schema.py`): a `harmonized` object on
   sample responses (the §7 record minus `decided_by`); filters
   `oncotree` (descendant match), `grouping`, `specimen_kind`,
   `disease_state`, `species`, `sex`, `age_min`/`age_max`, `pediatric`,
   `has_os`, the four assay parts, `min_confidence`; harmonized facets on `/features/facets/`; the
   vocabulary release reported on every response. Existing parameters keep
   their meaning. `test_facet_values_are_all_filterable` must walk the new
   facets too — the facets-versus-filter break has reached prod before, through a facet
   the test did not walk.

   **Built 2026-12-05:** `harmonize/query.py` parses and checks the filters and
   turns them into clauses, and counts the facets in one pass. The search page
   will read the same module. `/features/samples/` results and the one-sample
   endpoint carry the records (`decision.decided_by` removed), and search and
   facets responses carry `vocabulary`. The project-wide sample list does not
   carry records: they average 4.6 KB per sample on prod and would repeat on
   every row (HMF has 9,090 rows). `tests/test_api_harmonized.py` walks every
   harmonized facet against its filter.
2. **Search UI** (`/search_results/`): the same filters, plus a node picker
   that shows what typed text resolved to (§15.1). Harmonized filters are
   served **by the feature-index path only**, which §15.1 permits; the pandas
   path must not silently ignore them. If the index is unusable, a search that
   asked for a harmonized filter says so rather than returning unfiltered
   results.

   **Built 2026-12-05:** a Standardized Metadata section in the search form
   (header modal and results panel) posts the API's parameter names, parsed by
   `harmonize/query.py`; its options are built from the enumerations by a
   template tag. The cancer-type picker (`/api/cancer-type-suggest/`, in
   memory) matches codes, names, the rule set's synonyms and legacy labels,
   and the groupings; text not picked is searched only when it names one type
   exactly, and otherwise the page lists the choices. `perform_search` sends a
   harmonized search to the index and raises `HarmonizedSearchUnavailable`
   when the index cannot serve it. `tests/test_search_harmonized.py` checks the
   page against the API filter by filter.
3. **Site statistics** (`site_stats.py`): the harmonized cancer-type chart at a
   chosen OncoTree level with a "Not harmonized" slice. The existing raw chart
   stays until the harmonized one is accepted.
4. **Sample and project pages, TSV**: values with source and confidence beside
   the raw metadata; the coverage summary; prefixed columns in
   `project_metadata_download`.
5. **`llms.txt` and the OpenAPI description** of the new fields, and the
   user documentation (`AmpliconRepository-docs`: search and API pages) for
   the filters, facets and per-sample records. Done last, once the shapes
   above have stopped moving (Jens, 2026-12-05).

**Done when:** acceptance 2, 3 and 8 pass against the API on dev; search UI
and API return the same samples for the same harmonized filter on dev; the
search smoke test (POST `/search_results/`) passes on dev.

### Phase 3 — Review

**Build:**

- `decisions.py`: append-only log; confirm / correct / flag / revert (§10.5);
  most-recent-wins between group and sample decisions (§10.3); `basis` and
  `note` validation; `confirmed_from` recorded on confirm.
- Rule publication with the §9.4 table: a publication re-resolves affected
  groups; corrected groups untouched; confirmed groups whose source rule
  changed go to `rule_changed`.
- The review interface (§16, properties 1–12): grouped, tabbed per field,
  server-side paging, bulk actions, drill-down, value picker with criteria,
  confirm/correct dialogs that show criteria beside evidence, numeric fields as
  distributions and outliers, history, CSV round-trip with preview.
- The rule store moves from `seed_rules.json` into `harmonization_rules`
  (a management command; the file's current content is publication version 1).
- Admin rule editing (synonyms, crosswalk, groupings, criteria notes), and
  promoting a project decision to a synonym (§9.3).
- Groups shown nested under the value of the field's main column (for cancer
  type, the submitter's own cancer-type column): Hartwig's 312 cancer-type
  groups sit under 38 headings, unresolved first. The group key stays the
  decision unit; confirming a heading confirms each group under it that
  resolved to the same value.
- Permission: `is_staff` or `is_user_a_project_member`, one check for viewing
  and writing (§10.1).

**Done when:** acceptance 9, 14 and 15 pass; a reviewer can work through
Hartwig's cancer-type groups on dev without the page loading the project's
samples; the gate of §3.3 has been measured and decided.

### Phase 4 — Curator

**Build:**

- `curator/contract.py`: the request of §11.1 (including criteria at a stated
  version), the response, and validation against the pinned release (§11.2).
  An invalid answer is discarded and logged, never stored as a value.
- `curator/stub.py`: a deterministic backend for tests and for exercising the
  worker end to end.
- `worker.py` and `manage.py harmonize`: the queue, triggers from
  `project_events` (one new consumer in that file, which is what it is for),
  per-run cap and site-wide rate limit, idempotence by request hash, failures
  logged and left unresolved. Launched as a detached process the way
  `coamp_build` is, not as a thread of a web worker: a curator batch is
  network-bound and long, and a thread would hold a gunicorn worker.
- Project inference (stage 5) for cancer type and tissue (§2.3, D2).
- The flag round-trip (§11.3).
- Cellosaurus lookups into the cache (§5.4), worker-only.
- Then the real backend, once chosen (§6 below).

**Done when:** acceptance 5 and 13 pass with the stub; with a real backend,
the phase 0 residue is re-measured and the share the curator resolved is
reported against the baseline, by confidence; acceptance 8's second half holds
(the stub records no request containing a private project's data, before or
after it goes private).

### Phase 5 — Email

**Build:** `notify.py` for the four events of §16.1, sent by the worker when
the event's work is finished; a new `user_preferences` key beside
`onProjectUpdate`, default on, with the settings form updated; the existing
`EmailMessage` / `reply_to()` path.

**Done when:** acceptance 12 and 13 pass; no email body contains a metadata
value (asserted in tests by scanning rendered bodies for the fixtures'
values).

### 4.4 The seen set starts in phase 1, not phase 5

The seen set is authoritative because it cannot be rebuilt once samples are
removed (§14). If it started with email in phase 5, every existing project
would look new on the first run and every owner would be emailed at once. So
indexing writes it from phase 1, and phase 5 also needs an explicit rule for
the first email run: a project already present in the seen set when email
launches is treated as already announced.

---

## 5 · Testing

- **Hermetic unit tests** for `resolve.py`, `decisions.py`, `rules.py` (§9.4
  table) and the curator contract: small fixtures shaped like the corpus's
  real columns. Most acceptance criteria are expressible here.
- **Index tests** beside the existing feature-index tests: harmonized fields
  on rows, digest changes on publication and on decision, privacy removal.
- **The acceptance run** against the public snapshot is a script
  (`harmonization_baseline.py --acceptance`), not a test: the snapshot is
  20,000 samples and changes whenever a project is uploaded.
- New test files only where the subsystem is new (`tests/test_harmonize_*.py`);
  index-side tests extend the existing feature-index test file.

---

## 6 · Decisions needed

| # | Question | Recommendation | Needed by |
| --- | --- | --- | --- |
| P1 | Curator backend and model (spec §19) | Decide after phase 0 and phase 3, on the measured residue: its size and the kind of values in it set what a backend must be good at, and the cost per run. | Phase 4 |
| P2 | Is the phase order right — in particular, consumers before review, review before curator? | Agreed 2026-12-03. | — |
| P3 | Rule store: Mongo collection seeded from a committed file (as planned), or committed file only, edited by PR? | Agreed 2026-12-03: the committed file through phase 2; `harmonization_rules` from phase 3, when admin editing starts. | — |
| P4 | Decision → full reindex, or targeted row update? | Measure first (§3.3). | Phase 3 |
| P5 | Keep the raw cancer-type chart on the home page after the harmonized one ships, or replace it? | Run both until the harmonized one is accepted, then replace. | Phase 2 |

---

## 7 · Production writes this plan will ask for

Each is its own ask when it comes, with a state probe, predicted numbers, a
staged run and an undo record, as AGENTS.md requires.

1. Phase 1: `rebuild_feature_index` after the schema bump (staged with
   `--limit`; the undo is the rebuild at the previous schema, which the derived
   nature of the index permits).
2. Phase 3: seeding `harmonization_rules` from `seed_rules.json` (one insert;
   the undo is deleting it).
3. Phase 4: enabling the real curator backend on prod (configuration; the
   first run staged on one project).
