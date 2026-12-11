"""Evidence -> one provenance record per harmonized field. Pure.

This module runs the deterministic stages of the resolution order: identifier
lookup, then exact name / synonym / crosswalk. A human decision comes first in
the order: the caller reads it from its store and passes it in, and it replaces
the field's value for that sample. Curator answers are not applied here yet.
Nothing here reads a database, the clock or the network.

Rules that decide what a value may be, beyond the vocabulary itself:

* **Most specific, no more.** Every candidate a sample's evidence yields must lie
  on one root-to-leaf path of the tree; the value is the deepest of them. "Lung"
  beside "Lung Adenocarcinoma" is ``LUAD``. Candidates on different paths are
  ``conflicting``, and neither is preferred.
* **Stated evidence for IDH-defined nodes.** ``GB`` and ``ASTR`` mean
  IDH-wildtype and IDH-mutant. A route that reaches them without that status
  stated -- the NCIt code for "Glioblastoma", say, which OncoTree attaches to
  ``GB`` -- stops at the node the rule set names instead, keeping the legacy
  label. Stated status upgrades a legacy GBM label the other way. The status
  is read by ``stated_marker``, the one parser the ``idh_status`` field reads
  it with too, so the field and the cancer type cannot disagree about what a
  sample states.
* **Absence is a value.** ``missing`` (no evidence), ``unmappable`` (evidence
  that names nothing), ``not_applicable``, ``conflicting``.

Values read as they stand -- a number from an age or survival-days column, an
age-group label kept verbatim -- are source ``column``, with the column as their
rule. A sex column's "Male" is a ``synonym``: it is mapped to a term.
"""

import math
import re

from . import vocab
from .evidence import extract
from .normalize import as_number, fold, parts

# Bump when the resolver's output for the same columns and rules changes. The
# indexer folds it into each harmonized project's digest, as it folds in the
# rule-set version, so the drift check reports every such project stale until
# it is reindexed under the new code.
RESOLVER_VERSION = 6   # 6: a non-malignant sample naming no cancer: cancer type not_applicable

# Fields a human decision can set. Tissue and every field read from cancer type
# follow a decided cancer type, as they follow a resolved one; the cancer type
# reads a decided IDH status as it reads a stated one.
DECIDABLE_FIELDS = ('cancer_type', 'specimen_kind', 'disease_state', 'assay_analyte', *vocab.MARKERS)

# Decidable fields whose value is one of a closed set.
DECIDED_ENUMS = {'specimen_kind': vocab.SPECIMEN_KINDS,
                 'disease_state': vocab.DISEASE_STATES,
                 'assay_analyte': vocab.ASSAY_PARTS['assay_analyte'],
                 **vocab.MARKERS}

# How sure a decision may say its person is. A decision that states none is a
# plain human value; one that states a confidence carries it, so a filter on
# confidence treats it as that confidence rather than above every source.
DECISION_CONFIDENCES = ('high', 'medium', 'low')

# The sample name a decision about every sample of a project is stored under.
# Such a decision carries ``scope: 'project'`` and fills a field the sample's own
# metadata leaves without a value; a sample's own decision outranks it. No
# sample is named this: the decide command refuses a project that has one.
PROJECT_WIDE = '*'


def sample_decisions(current, sample_name):
    """``{field: decision}`` standing for one sample: the project's, then the sample's own over them."""
    return {**current.get(PROJECT_WIDE, {}), **current.get(sample_name, {})}


# Cancer-type context columns that name the primary site, read by ``by_site``.
SITE_CONTEXT_COLUMNS = ('primary_tumor_site', 'primary_site', 'organ_of_origin', 'tissue_of_origin',
                        'tumor_site', 'primary_sublocation')

# What an identity-table row must state to be evidence for a field. A row
# silent on a field -- a line treated before resection has no disease state --
# is no evidence for it, so the field is missing rather than unmappable.
IDENTITY_STATES = {
    'cancer_type': ('oncotree_code',),
    'specimen_kind': ('specimen_kind',),
    'model': ('line_name', 'cellosaurus_id'),
    'disease_state': ('disease_state',),
    'sex': ('sex',),
}

SOURCE_RANK = {'id_lookup': 0, 'column': 1, 'synonym': 2}
CONFIDENCE_RANK = {'high': 0, 'medium': 1, 'low': 2}

CELLOSAURUS_ID = re.compile(r'^CVCL_[A-Z0-9]{4}$')
DEPMAP_ID = re.compile(r'^ACH-\d{6}$')

MAX_AGE_YEARS = 130
# Days in a year, for an age stated in days.
DAYS_PER_YEAR = 365.25

# ── glioma markers ──────────────────────────────────────────────────────────
#
# One parser per marker: ``Resolver.stated_marker`` reads a marker with these
# tables, for the marker's own field and, for IDH, for the cancer type's
# ``requires`` and ``legacy_upgrades``. Nothing else reads a marker from a cell.

# Words naming the marker itself, taken off the front of a marker column's cell
# before it is read: "IDH1 R132H" is "r132h", "1p/19q codeleted" is "codeleted".
_MARKER_NAMES = {
    'idh_status': ('idh', 'idh1', 'idh2'),
    'h3_status': ('h3', 'h3f3a'),
    'codel_1p19q': ('1p', '19q', '1p19q'),
}

# What a marker column's cell says, folded, its marker's name taken off. A value
# spelled as the field's own (``mutant``, ``k27_altered``) needs no entry.
MARKER_SYNONYMS = {
    'idh_status': {
        'mutated': 'mutant', 'mut': 'mutant', 'positive': 'mutant', 'idhmut': 'mutant',
        'wild type': 'wildtype', 'wt': 'wildtype', 'negative': 'wildtype', 'idhwt': 'wildtype',
    },
    'h3_status': {
        'k27m': 'k27_altered', 'h3k27m': 'k27_altered',
        'g34r': 'g34_mutant', 'g34v': 'g34_mutant', 'g34r v': 'g34_mutant',
        'wild type': 'wildtype', 'wt': 'wildtype',
    },
    'codel_1p19q': {
        'codel': 'codeleted', 'co deleted': 'codeleted', 'yes': 'codeleted',
        'non codel': 'non_codeleted', 'non co deleted': 'non_codeleted', 'intact': 'non_codeleted',
        'no': 'non_codeleted',
    },
}
# Any IDH1 codon-132 substitution: R132H, R132C, ... ("R132x" as people write it).
_IDH_R132 = re.compile(r'^r132[a-z]$')

# Phrases in a diagnosis that state a marker, folded, matched as whole words.
# The IDH phrases are the ones the cancer type has read since it first read IDH.
# Within a marker the phrases are tried in this order, and a phrase found is
# taken out of the text: "non-codeleted" contains "codeleted".
MARKER_TEXT = {
    'idh_status': {'idh wildtype': 'wildtype', 'idh wild type': 'wildtype',
                   'idh mutant': 'mutant', 'idh mutated': 'mutant'},
    'h3_status': {'h3 k27 altered': 'k27_altered', 'h3 k27m': 'k27_altered', 'h3k27m': 'k27_altered',
                  'h3 g34 mutant': 'g34_mutant',
                  'h3 wildtype': 'wildtype', 'h3 wild type': 'wildtype'},
    'codel_1p19q': {'non codeleted': 'non_codeleted', 'non co deleted': 'non_codeleted',
                    'not codeleted': 'non_codeleted', '1p 19q intact': 'non_codeleted',
                    'codeleted': 'codeleted', 'co deleted': 'codeleted'},
}

# How the rule set names a stated IDH status (``requires``, ``legacy_upgrades``).
IDH_RULE_EVIDENCE = {'wildtype': 'idh_wildtype', 'mutant': 'idh_mutant'}


def _whole_words(phrase):
    return re.compile(rf'(?<!\w){re.escape(phrase)}(?!\w)')


def marker_cell(field, raw):
    """``(value, wording)`` a marker column's cell states, or None when it states none.

    *wording* is the folded text the value was read from, its marker's name
    taken off; the record's rule names it.
    """
    words = fold(raw).split()
    while words and words[0] in _MARKER_NAMES[field]:
        words = words[1:]
    said = ' '.join(words)
    if said.replace(' ', '_') in vocab.MARKERS[field]:
        return said.replace(' ', '_'), said
    if said in MARKER_SYNONYMS[field]:
        return MARKER_SYNONYMS[field][said], said
    if field == 'idh_status' and _IDH_R132.match(said):
        return 'mutant', said
    return None


def marker_text(field, raw):
    """``[(value, phrase)]``: each phrase of ``MARKER_TEXT`` a text cell uses for *field*."""
    folded, found = fold(raw), []
    for phrase, value in MARKER_TEXT[field].items():
        pattern = _whole_words(phrase)
        if pattern.search(folded):
            found.append((value, phrase))
            folded = pattern.sub(' ', folded)
    return found


class Candidate:
    __slots__ = ('value', 'source', 'confidence', 'column', 'raw', 'rule', 'legacy_label', 'refined_by')

    def __init__(self, value, source, confidence, column, raw, rule, legacy_label=None,
                 refined_by=frozenset()):
        self.value = value
        self.source = source
        self.confidence = confidence
        self.column = column
        self.raw = raw
        self.rule = rule
        self.legacy_label = legacy_label
        # A by_tissue ``otherwise`` value stands for "this label, site not
        # stated"; a candidate under one of the label's site-specific nodes
        # refines it rather than contradicting it.
        self.refined_by = refined_by

    def rank(self):
        return (SOURCE_RANK[self.source], CONFIDENCE_RANK[self.confidence])


def _code_of(record):
    value = record.get('value')
    return value.get('code') if isinstance(value, dict) else None


def _evidence_list(items):
    return [{'column': column, 'raw_value': raw} for column, raw, *_ in items]


def evidence_key(evidence):
    """An evidence list as a comparable value: its (column, raw value) pairs, order ignored."""
    return sorted((str(item.get('column')), str(item.get('raw_value')))
                  for item in evidence or [])


class Resolver:
    """One OncoTree release and one rule set, applied to any number of samples."""

    def __init__(self, tree, rules):
        self.tree = tree.extended(rules.extension_nodes)
        self.rules = rules

    # ── records ─────────────────────────────────────────────────────────────

    def _record(self, value=None, absence=None, candidates=(), items=(), vocab_version=None):
        record = {
            'value': value,
            'absence_reason': absence,
            'source': None,
            'confidence': None,
            'evidence': _evidence_list(items),
            'rule': None,
            'vocab_version': vocab_version,
            'criteria_version': self.rules.criteria_version,
            'review_status': 'unreviewed',
        }
        if value is not None and candidates:
            best = min(candidates, key=Candidate.rank)
            record['source'] = best.source
            record['confidence'] = best.confidence
            record['evidence'] = [{'column': c.column, 'raw_value': c.raw} for c in candidates]
            rules = sorted({c.rule for c in candidates if c.rule})
            record['rule'] = rules[0] if len(rules) == 1 else rules
        return record

    def _absent(self, items, resolvable, reason_if_present='unmappable', vocab_version=None):
        reason = reason_if_present if resolvable else 'missing'
        return self._record(absence=reason, items=items, vocab_version=vocab_version)

    # ── cancer type ─────────────────────────────────────────────────────────

    def _tree_match(self, folded, former_codes=False):
        """An exact OncoTree name, code or (for an identifier column) former code, or None.

        Main types are not matched: they are grouping labels, and the nodes
        carrying one can be narrower than the label's ordinary meaning. OncoTree
        gives the main type "Leukemia" to myeloid nodes only, so matching it
        made every lymphoblastic leukaemia line myeloid. Main types that are
        safe as text are synonyms in the rule set instead.

        Former codes are matched only in a column that holds OncoTree codes.
        In text they are ordinary words: under ``oncotree_2025_10_03``, whose
        ``history`` lists BLOOD for MYELOID, a lineage of "blood" made two
        lymphoid-or-myeloid cell lines myeloid (public corpus, 2026-12-03).
        """
        tree = self.tree
        tables = [(tree.by_name, 'oncotree:name'), (tree.by_code, 'oncotree:code')]
        if former_codes:
            tables.append((tree.by_former_code, 'oncotree:history'))
        for table, rule in tables:
            if folded in table:
                return table[folded], self._tree_rule(rule, table[folded])
        return None, None

    def _tree_rule(self, rule, code):
        """The rule a tree match records: an extension node is rule-set data, versioned with it."""
        if code in self.tree.extension_codes:
            return self.rules.rule_id('extension_nodes', code)
        return f'{rule}@{self.tree.release}'

    def _cancer_text(self, column, raw, tissue, sites=frozenset()):
        for folded in parts(raw):
            code = self.rules.site_qualified('cancer_type', folded, sites)
            if code is not None:
                yield Candidate(code, 'synonym', 'medium', column, raw,
                                self.rules.rule_id('by_site.cancer_type', folded))
                continue
            code, qualified = self.rules.tissue_qualified('cancer_type', folded, tissue)
            if qualified:
                if code is not None:
                    alternatives = self.rules.tissue_alternatives('cancer_type', folded)
                    yield Candidate(code, 'synonym', 'medium', column, raw,
                                    self.rules.rule_id('by_tissue.cancer_type', folded),
                                    refined_by=alternatives - {code})
                continue
            target = self.rules.crosswalk_entry('label', folded)
            if target is not None:
                yield Candidate(target['code'], 'synonym', 'medium', column, raw,
                                self.rules.rule_id('crosswalk.label', folded), target['legacy_label'])
                continue
            entry = self.rules.synonym('cancer_type', folded)
            if entry is not None:
                code = entry['code'] if isinstance(entry, dict) else entry
                legacy = entry.get('legacy_label') if isinstance(entry, dict) else None
                refined_by = frozenset(entry.get('refined_by') or ()) if isinstance(entry, dict) else frozenset()
                yield Candidate(code, 'synonym', 'medium', column, raw,
                                self.rules.rule_id('synonyms.cancer_type', folded), legacy,
                                refined_by=refined_by)
                continue
            code, rule = self._tree_match(folded)
            if code is not None:
                yield Candidate(code, 'synonym', 'high', column, raw, rule)

    def read_cancer_text(self, text):
        """What a cancer-type text cell holding *text* yields, with no tissue stated.

        For the search page's picker, so typed text resolves the way the same
        text in a sheet would.
        """
        return list(self._cancer_text('search', text, None))

    def _cancer_identifier(self, column, raw, kind):
        key = raw.strip().upper()
        if kind == 'oncotree_code':
            code, rule = self._tree_match(fold(raw), former_codes=True)
            if code is not None:
                return Candidate(code, 'id_lookup', 'high', column, raw, rule)
            return None
        namespace = kind
        target = self.rules.crosswalk_entry(namespace, key)
        if target is not None:
            return Candidate(target['code'], 'id_lookup', 'high', column, raw,
                             self.rules.rule_id(f'crosswalk.{namespace}', key), target['legacy_label'])
        if kind == 'ncit' and self.tree.by_ncit.get(key):
            code = self.tree.by_ncit[key]
            return Candidate(code, 'id_lookup', 'high', column, raw,
                             self._tree_rule('oncotree:ncit', code))
        return None

    def _stated_tissue(self, evidence):
        """The one tissue a sample's tissue columns state, or None."""
        stated = {c.value for column, raw, _ in evidence.items
                  for c in self._tissue_candidates('tissue', column, raw)}
        return stated.pop() if len(stated) == 1 else None

    @staticmethod
    def _stated_sites(evidence, tissue_evidence):
        """Every primary site a sample's site columns state, folded: the cancer-type
        context columns that name a site, and the tissue columns."""
        items = [(column, raw) for column, raw, kind in evidence.items
                 if kind == 'context' and column in SITE_CONTEXT_COLUMNS]
        if tissue_evidence is not None:
            items += [(column, raw) for column, raw, _ in tissue_evidence.items]
        return frozenset(folded for _, raw in items for folded in parts(raw))

    def _without_silent_identity(self, evidence):
        """*evidence* less an identity-table item whose row states nothing for its field."""
        wanted = IDENTITY_STATES.get(evidence.field)
        if not any(kind == 'identity' for _, _, kind in evidence.items):
            return evidence
        items = tuple(item for item in evidence.items
                      if item[2] != 'identity' or (wanted and any(
                          (self.rules.identity(fold(item[1])) or {}).get(key) for key in wanted)))
        return evidence._replace(items=items)

    def _identity_candidates(self, field, items):
        """Candidates from the reviewed identity row of a sample named in the rule set's table."""
        for column, raw, kind in items:
            if kind != 'identity':
                continue
            row = self.rules.identity(fold(raw))
            if row and row.get(field):
                yield Candidate(row[field], 'id_lookup', row.get('confidence') or 'high', column, raw,
                                self.rules.rule_id('sample_identities', fold(raw)))

    def cancer_type(self, evidence, tissue_evidence=None, idh=None):
        """*idh* is the sample's IDH status, ``mutant`` or ``wildtype``, as
        ``stated_marker`` read it (or a decision set it); None when unknown."""
        items = evidence.items
        resolvable = [i for i in items if i[2] not in ('context', 'idh')]
        idh = IDH_RULE_EVIDENCE.get(idh)
        tissue = self._stated_tissue(tissue_evidence) if tissue_evidence is not None else None
        sites = self._stated_sites(evidence, tissue_evidence)
        candidates, named_nothing = [], False
        for column, raw, kind in resolvable:
            if kind == 'identity':
                found = list(self._identity_candidates('oncotree_code', [(column, raw, kind)]))
            elif kind == 'text':
                found = list(self._cancer_text(column, raw, tissue, sites))
            else:
                found = [c for c in [self._cancer_identifier(column, raw, kind)] if c]
            for candidate in found:
                if candidate.value is None:
                    named_nothing = True
                    continue
                candidates.append(self._requires(candidate, idh))
        release = self.tree.release
        if not candidates:
            reason = 'unmappable' if (resolvable or named_nothing) else 'missing'
            return self._record(absence=reason, items=items, vocab_version=release)

        candidates = [c for c in candidates if not self._refined(c, candidates)] or candidates
        deepest = max(candidates, key=lambda c: len(self.tree.path(c.value)))
        if any(not self.tree.is_ancestor_or_self(c.value, deepest.value) for c in candidates):
            return self._record(absence='conflicting', items=items, vocab_version=release)

        code = deepest.value
        legacy = sorted({c.legacy_label for c in candidates if c.legacy_label})
        supporting = [c for c in candidates if c.value == code]
        upgrade = self.rules.legacy_upgrades.get(legacy[0]) if legacy else None
        if upgrade and idh in upgrade and code == upgrade.get('from'):
            code = upgrade[idh]
            for c in supporting:
                c.rule = self.rules.rule_id('legacy_upgrades', legacy[0])
        value = self.tree.describe(code)
        value['path'] = list(self.tree.path(code))
        if legacy:
            value['legacy_label'] = legacy[0]
        return self._record(value=value, candidates=supporting, vocab_version=release)

    def _refined(self, candidate, candidates):
        """Whether another candidate lies under one of the nodes that refine *candidate*."""
        if not candidate.refined_by:
            return False
        return any(other is not candidate and candidate.refined_by & set(self.tree.path(other.value))
                   for other in candidates)

    def decided(self, field, decision, computed):
        """The record a human decision makes of *computed*, the field's own record.

        The decision replaces the value and keeps the evidence it was made
        against. A decision naming a value the field cannot take -- a code the
        release has since dropped, say -- does not apply: the computed record
        stands, carrying ``decision_error`` so the decision is seen to need
        redoing rather than silently ignored.
        """
        if field not in DECIDABLE_FIELDS:
            return dict(computed, decision_error=f'{field} cannot be decided')
        project_wide = decision.get('scope') == 'project'
        if project_wide and computed.get('value') is not None:
            # A statement about the whole project fills what the sample's own
            # metadata leaves empty; what the sample states, it keeps.
            return computed
        value, error = self.decision_value(field, decision.get('value'))
        if error:
            return dict(computed, decision_error=error)
        confidence = decision.get('confidence') or None
        if confidence is not None and confidence not in DECISION_CONFIDENCES:
            return dict(computed, decision_error=f'{confidence!r} is not a confidence')
        record = dict(computed)
        record.update({
            'value': value,
            'absence_reason': None,
            'source': 'human',
            'confidence': confidence,
            'rule': f"{'project_decision' if project_wide else 'decision'}:{decision.get('basis')}",
            'vocab_version': self.tree.release if field == 'cancer_type' else computed.get('vocab_version'),
            'review_status': 'corrected',
            'decision': {key: decision.get(key)
                         for key in ('decided_by', 'decided_at', 'basis', 'note')},
        })
        # A decision that recorded the evidence it was made on is checked
        # against the evidence now: an owner who edits the metadata after a
        # decision may have corrected what the decision corrected, or said
        # something it overrides. Either way it keeps applying, but is shown
        # as made on different text. A decision without that record (every
        # one recorded before the record was kept) cannot be checked.
        made_on = None if project_wide else decision.get('evidence')
        if made_on is not None and evidence_key(made_on) != evidence_key(computed.get('evidence')):
            record['evidence_changed'] = True
            record['decided_on'] = [dict(item) for item in made_on]
        return record

    def decision_value(self, field, stated):
        """``(value, None)`` for a decided *field*, or ``(None, why)`` when *stated* is not one it takes."""
        stated = str(stated or '')
        if field == 'cancer_type':
            code = self.tree.by_code.get(fold(stated))
            if code is None:
                return None, f'{stated!r} is not a code of {self.tree.release}'
            value = self.tree.describe(code)
            value['path'] = list(self.tree.path(code))
            return value, None
        if field in DECIDED_ENUMS:
            if stated not in DECIDED_ENUMS[field]:
                return None, f"{stated!r} is not one of {', '.join(DECIDED_ENUMS[field])}"
            return stated, None
        return None, f'{field} cannot be decided'

    def _requires(self, candidate, idh):
        rule = self.rules.requires.get(candidate.value)
        if rule is None or rule.get('evidence') == idh:
            return candidate
        return Candidate(rule.get('otherwise'), candidate.source, candidate.confidence,
                         candidate.column, candidate.raw,
                         self.rules.rule_id('requires', candidate.value),
                         rule.get('legacy_label') or candidate.legacy_label)

    # ── tissue and site ─────────────────────────────────────────────────────

    def _tissue_candidates(self, field, column, raw, tree_match=True):
        for folded in parts(raw):
            if self.rules.names_nothing(field, folded):
                continue
            entry = self.rules.synonym(field, folded)
            if entry is not None:
                yield Candidate(entry, 'synonym', 'medium', column, raw,
                                self.rules.rule_id(f'synonyms.{field}', folded))
                continue
            if not tree_match:
                continue
            code, rule = self._tree_match(folded)
            if code is not None:
                yield Candidate(self.tree.tissue_of(code), 'synonym', 'high', column, raw, rule)

    def tissue(self, evidence, cancer_type):
        release = self.tree.release
        if cancer_type['value'] is not None:
            record = dict(cancer_type)
            record['value'] = self.tree.tissue_of(cancer_type['value']['code'])
            record['rule'] = f'cancer_type@{release}'
            return record
        candidates = [c for column, raw, _ in evidence.items
                      for c in self._tissue_candidates('tissue', column, raw)]
        return self._single_valued(evidence, candidates, vocab_version=release)

    def specimen_site(self, evidence):
        candidates = []
        for column, raw, kind in evidence.items:
            stated = self._as_stated(column, raw, vocab.SPECIMEN_SITES_EXTRA) if kind == 'enum' else None
            if stated is not None:
                candidates.append(stated)
                continue
            candidates.extend(self._tissue_candidates('specimen_site', column, raw,
                                                      tree_match=kind != 'hint'))
        return self._single_valued(evidence, candidates, vocab_version=self.tree.release)

    # ── enumerations ────────────────────────────────────────────────────────

    @staticmethod
    def _as_stated(column, raw, allowed):
        """A standard column's cell spelled as one of the field's values, as a candidate, or None."""
        value = fold(raw).replace(' ', '_')
        if value in allowed:
            return Candidate(value, 'column', 'high', column, raw, f'column:{column}')
        return None

    def _stated_candidates(self, field, column, raw, kind, allowed):
        """Candidates from a text or ``enum`` cell: the stated value first, else the synonyms."""
        if kind == 'enum':
            stated = self._as_stated(column, raw, allowed)
            if stated is not None:
                return [stated]
        return list(self._enum_candidates(field, column, raw, allowed))

    def _enum_candidates(self, field, column, raw, allowed):
        for folded in parts(raw):
            entry = self.rules.synonym(field, folded)
            if entry is not None:
                yield Candidate(entry, 'synonym', 'medium', column, raw,
                                self.rules.rule_id(f'synonyms.{field}', folded))
            elif folded.replace(' ', '_') in allowed:
                yield Candidate(folded.replace(' ', '_'), 'synonym', 'high', column, raw,
                                f'enumeration:{field}')

    def _cancer_qualified(self, field, column, raw, solid):
        found = []
        for folded in parts(raw):
            if self.rules.synonym(field, folded) is not None:
                continue
            value = self.rules.cancer_qualified(field, folded, solid)
            if value is not None:
                found.append(Candidate(value, 'synonym', 'medium', column, raw,
                                       self.rules.rule_id(f'by_cancer_tissue.{field}', folded)))
        return found

    def _single_valued(self, evidence, candidates, vocab_version=None, refines=None):
        """One value from candidates that must agree; ``refines`` lets a detail beat its summary."""
        items = evidence.items
        if not candidates:
            return self._absent(items, evidence.resolvable, vocab_version=vocab_version)
        # One cell naming two different values ("2D Cell Line | 3D Spheroid") is
        # ambiguous however the two relate, as "Metastatic | Primary" is.
        per_cell = {}
        for c in candidates:
            per_cell.setdefault((c.column, c.raw), set()).add(c.value)
        if any(len(values) > 1 for values in per_cell.values()):
            return self._record(absence='conflicting', items=items, vocab_version=vocab_version)
        refines = refines or {}
        values = {c.value for c in candidates}
        specific = values - {refines.get(v) for v in values}
        if len(specific) != 1:
            return self._record(absence='conflicting', items=items, vocab_version=vocab_version)
        value = next(iter(specific))
        if values - {value, refines.get(value)}:
            return self._record(absence='conflicting', items=items, vocab_version=vocab_version)
        supporting = [c for c in candidates if c.value == value]
        return self._record(value=value, candidates=supporting, vocab_version=vocab_version)

    def specimen_kind(self, evidence, tissue=None):
        """*tissue* is the sample's resolved tissue record, for labels such as
        plain "Blood" whose kind depends on whether the cancer is solid."""
        code = (tissue or {}).get('value')
        solid = None if code is None else code not in vocab.HAEMATOLOGICAL_TISSUES
        candidates, forms = [], []
        for column, raw, kind in evidence.items:
            if kind == 'identity':
                candidates.extend(self._identity_candidates('specimen_kind', [(column, raw, kind)]))
            elif kind == 'model_present':
                candidates.append(Candidate('cell_line', 'id_lookup', 'high', column, raw,
                                            'model_identity'))
            else:
                found = self._stated_candidates('specimen_kind', column, raw, kind, vocab.SPECIMEN_KINDS)
                if kind == 'text' or (kind == 'enum' and not any(c.source == 'column' for c in found)):
                    found += self._cancer_qualified('specimen_kind', column, raw, solid)
                (forms if kind == 'model_form' else candidates).extend(found)
        # A stated form counts only once something else says the sample is a model.
        models = set(vocab.SPECIMEN_KIND_REFINES) | set(vocab.SPECIMEN_KIND_REFINES.values())
        if any(c.value in models for c in candidates):
            candidates.extend(forms)
        return self._single_valued(evidence, candidates, refines=vocab.SPECIMEN_KIND_REFINES)

    def disease_state(self, evidence):
        candidates = []
        for column, raw, kind in evidence.items:
            if kind == 'identity':
                candidates.extend(self._identity_candidates('disease_state', [(column, raw, kind)]))
                continue
            if kind == 'tcga_sample_type':
                state = vocab.TCGA_SAMPLE_TYPE_STATES.get(raw)
                if state is not None:
                    candidates.append(Candidate(state, 'id_lookup', 'high', column, raw,
                                                f'tcga_barcode:{raw}'))
                continue
            candidates.extend(self._stated_candidates('disease_state', column, raw, kind,
                                                      vocab.DISEASE_STATES))
        return self._single_valued(evidence, candidates)

    def sex(self, evidence):
        candidates = list(self._identity_candidates('sex', evidence.items))
        candidates += [c for column, raw, kind in evidence.items if kind != 'identity'
                       for c in self._enum_candidates('sex', column, raw, vocab.SEXES)]
        return self._single_valued(evidence, candidates)

    def assay_part(self, part, evidence):
        """One part of the sequencing assay (``vocab.ASSAY_PARTS``).

        What a column states, and otherwise what is true of every sample on the
        site (``vocab.SITE_ASSAY``): a part no column states, or states only in
        words that name no value ("PromethION"), takes the site's value. Values
        that disagree stay ``conflicting``. Read type has no site value: the
        site hosts short and long reads. A read type nothing states is short
        reads when the aggregation recorded no tool (``vocab.READ_TYPE_WITHOUT_TOOL``);
        a recorded tool that is neither AmpliconArchitect nor CoRAL leaves it ``unmappable``.
        """
        candidates, names_nothing, stated_unread = [], False, False
        for column, raw, kind in evidence.items:
            if kind == 'tool':
                read_type = vocab.READ_TYPE_OF_TOOL.get(fold(raw))
                if read_type is None:
                    names_nothing = True
                elif part == 'assay_read_type':
                    candidates.append(Candidate(read_type, 'id_lookup', 'high', column, raw,
                                                'reconstruction_tool'))
                continue
            found = self._stated_candidates(part, column, raw, kind, vocab.ASSAY_PARTS[part])
            candidates.extend(found)
            if not found and kind == 'enum':
                # The part's own column states it: wording that names no value
                # is unreadable, not a reason to fall back on the site's value.
                stated_unread = True
            elif not found and kind == 'text' and not self._names_an_assay_part(column, raw):
                names_nothing = True
        if not candidates and stated_unread:
            return self._record(absence='unmappable', items=evidence.items)
        if not candidates:
            if part in vocab.SITE_ASSAY:
                return self._site_value(part, evidence.items, vocab.SITE_ASSAY[part],
                                        f'site_assay.{part}')
            if part == 'assay_read_type' and not any(kind == 'tool' for *_, kind in evidence.items):
                return self._site_value(part, evidence.items, vocab.READ_TYPE_WITHOUT_TOOL,
                                        'site_assay.no_tool_recorded')
            # The columns are shared by the four parts: "WGS" says nothing about
            # the analyte, so for the analyte it is no evidence, not unmappable.
            reason = 'unmappable' if names_nothing else 'missing'
            return self._record(absence=reason, items=evidence.items)
        return self._single_valued(evidence, candidates)

    def _site_value(self, part, items, value, rule):
        record = self._record(value=value, items=items)
        record.update(source='site_default', confidence='high', rule=rule)
        return record

    def _names_an_assay_part(self, column, raw):
        return any(next(self._enum_candidates(part, column, raw, allowed), None)
                   for part, allowed in vocab.ASSAY_PARTS.items())

    # ── glioma markers ──────────────────────────────────────────────────────

    def stated_marker(self, field, evidence):
        """The record of what a sample's own metadata states about a glioma marker.

        The one parser of a marker (``vocab.MARKERS``): the marker's field is
        built on it, and the cancer type reads the IDH status from it. A marker
        column's cell is read through ``marker_cell``; a diagnosis states one
        only in the phrases of ``MARKER_TEXT``. Text that names no marker says
        nothing about it, so a sample is ``missing`` unless a marker column
        holds words naming no value (``unmappable``). Disagreeing cells are
        ``conflicting``.
        """
        candidates, unread = [], False
        for column, raw, kind in evidence.items:
            if kind in ('enum', 'marker'):
                found = []
                for cell in parts(raw):
                    read = marker_cell(field, cell)
                    if read is None:
                        continue
                    value, wording = read
                    if kind == 'enum' and wording.replace(' ', '_') == value:
                        found.append(Candidate(value, 'column', 'high', column, raw, f'column:{column}'))
                    elif wording.replace(' ', '_') == value:
                        found.append(Candidate(value, 'synonym', 'high', column, raw, f'enumeration:{field}'))
                    else:
                        found.append(Candidate(value, 'synonym', 'medium', column, raw,
                                               f'marker_synonyms.{field}:{wording}'))
                unread = unread or not found
                candidates += found
            elif kind == 'text':
                candidates += [Candidate(value, 'synonym', 'medium', column, raw, f'marker_text.{field}:{phrase}')
                               for value, phrase in marker_text(field, raw)]
        if not candidates:
            return self._record(absence='unmappable' if unread else 'missing', items=evidence.items)
        return self._single_valued(evidence, candidates)

    def marker(self, field, stated, cancer_type):
        """A glioma marker's record: what the sample states, else what its cancer type's name states.

        *stated* is ``stated_marker``'s record. A cancer type whose OncoTree
        name states the marker (``vocab.MARKER_IMPLICATIONS``) gives its value,
        at the cancer type's source and confidence, when the sample states
        none; a stated value that disagrees with it is ``conflicting``, and the
        cancer type stays as its own rules made it. With nothing stated or
        implied, the marker is ``missing`` inside the glioma subtrees
        (``vocab.MARKER_ROOTS``) and for a brain tumour of no stated type
        (``vocab.MARKER_ORGANS``), and ``not_applicable`` everywhere else.
        """
        code = _code_of(cancer_type)
        implied, rule = None, None
        if code is not None:
            for node in self.tree.path(code):
                value = vocab.MARKER_IMPLICATIONS.get(node, {}).get(field)
                if value is not None:
                    implied, rule = value, f'cancer_type:{node}@{self.tree.release}'
        if stated['value'] is not None:
            if implied is None or implied == stated['value']:
                return stated
            record = self._record(absence='conflicting', vocab_version=self.tree.release)
            record['evidence'] = stated['evidence'] + [e for e in cancer_type['evidence']
                                                       if e not in stated['evidence']]
            record['rule'] = rule
            return record
        if stated['absence_reason'] == 'conflicting':
            return stated
        if implied is not None:
            record = dict(cancer_type)
            record['value'] = implied
            record['rule'] = rule
            return record
        if stated['absence_reason'] == 'missing' and not (
                code is not None and (set(self.tree.path(code)) & set(vocab.MARKER_ROOTS)
                                      or code in vocab.MARKER_ORGANS)):
            return dict(stated, absence_reason='not_applicable')
        return stated

    # ── identity, species ───────────────────────────────────────────────────

    def model(self, evidence, specimen_kind):
        ids = dict(evidence.of_kind('model_id'))
        names = evidence.of_kind('model_name')
        value = {'name': names[0][1] if names else None, 'cellosaurus_id': None,
                 'depmap_id': None, 'other_ids': {}}
        used, identified = [], []
        for column, raw in evidence.of_kind('identity'):
            # A reviewed identity names the line, and its Cellosaurus record when it has one.
            row = self.rules.identity(fold(raw)) or {}
            if row.get('line_name') or row.get('cellosaurus_id'):
                value['name'] = value['name'] or row.get('line_name') or None
                if row.get('cellosaurus_id'):
                    ids.setdefault('rrid', row['cellosaurus_id'])
                identified.append(Candidate('model', 'id_lookup', row.get('confidence') or 'high', column, raw,
                                            self.rules.rule_id('sample_identities', fold(raw))))
        rrid = ids.get('rrid', '').strip().upper()
        if CELLOSAURUS_ID.match(rrid):
            value['cellosaurus_id'] = rrid
            if 'rrid' in dict(evidence.of_kind('model_id')):
                used.append(('rrid', ids['rrid']))
        depmap = ids.get('depmap_id', '').strip().upper()
        if DEPMAP_ID.match(depmap):
            value['depmap_id'] = depmap
            used.append(('depmap_id', ids['depmap_id']))
        if ids.get('sanger_model_id'):
            value['other_ids']['sanger_model_id'] = ids['sanger_model_id']
            used.append(('sanger_model_id', ids['sanger_model_id']))
        if used or identified:
            candidates = identified + [Candidate('model', 'id_lookup', 'high', column, raw, 'model_identity')
                                       for column, raw in used + names[:1]]
            return self._record(value=value, candidates=candidates)
        if specimen_kind['value'] in vocab.PATIENT_SPECIMEN_KINDS:
            return self._record(absence='not_applicable', items=evidence.items)
        return self._absent(evidence.items, bool(evidence.items))

    def species(self, evidence):
        stated = []
        for column, raw, kind in evidence.items:
            if kind == 'text':
                for folded in parts(raw):
                    taxon = self.rules.synonym('species', folded)
                    if taxon is not None:
                        stated.append(Candidate(int(taxon), 'synonym', 'medium', column, raw,
                                                self.rules.rule_id('synonyms.species', folded)))
        if not stated:
            stated = [Candidate(vocab.SPECIES_OF_BUILD[raw.strip().lower()], 'id_lookup', 'high',
                                column, raw, 'reference_build')
                      for column, raw in evidence.of_kind('reference')
                      if raw.strip().lower() in vocab.SPECIES_OF_BUILD]
        record = self._single_valued(evidence, stated)
        if record['value'] is not None:
            record['value'] = {'taxon_id': record['value'],
                               'name': vocab.SPECIES.get(record['value'])}
        return record

    # ── age, survival ───────────────────────────────────────────────────────

    def age(self, evidence):
        years, from_days, groups = [], [], []
        for column, raw, kind in evidence.items:
            number = as_number(raw) if kind in ('number', 'number_days') else None
            if number is not None and kind == 'number_days':
                # Completed years, as an age is stated. A column in years wins.
                number = math.floor(number / DAYS_PER_YEAR) if number >= 0 else None
                if number is not None and number <= MAX_AGE_YEARS:
                    from_days.append(Candidate(number, 'column', 'high', column, raw,
                                               f'column:{column}/{DAYS_PER_YEAR}'))
            elif number is not None and 0 <= number <= MAX_AGE_YEARS:
                years.append(Candidate(number, 'column', 'high', column, raw, f'column:{column}'))
            elif kind in ('number', 'group_label') and as_number(raw) is None:
                groups.append(Candidate(raw, 'column', 'high', column, raw, f'column:{column}'))
        years = years or from_days
        if len({c.value for c in years}) > 1:
            return self._record(absence='conflicting', items=evidence.items)
        if not years and not groups:
            return self._absent(evidence.items, bool(evidence.items))
        value = {'years': years[0].value if years else None,
                 'source_group': groups[0].value if groups else None}
        return self._record(value=value, candidates=years[:1] + groups[:1])

    def pediatric(self, age):
        record = dict(age)
        value = age['value']
        if value is None:
            return record
        if value['years'] is not None:
            record['value'] = value['years'] < vocab.PEDIATRIC_BELOW_YEARS
            return record
        flag = self.rules.synonym('pediatric', fold(value['source_group']))
        if flag is None:
            return self._record(absence='unmappable', items=[(e['column'], e['raw_value'])
                                                            for e in age['evidence']])
        record['value'] = flag
        record['source'], record['confidence'] = 'synonym', 'medium'
        record['rule'] = self.rules.rule_id('synonyms.pediatric', fold(value['source_group']))
        return record

    def overall_survival(self, evidence, specimen_kind):
        if specimen_kind['value'] == 'cell_line':
            return self._record(absence='not_applicable', items=evidence.items)
        numbers = {column: (as_number(raw), raw) for column, raw, kind in evidence.items
                   if kind == 'number'}
        vital = [(column, raw, self.rules.synonym('vital_status', fold(raw)))
                 for column, raw, kind in evidence.items if kind == 'text']
        dead = {flag for _, _, flag in vital if flag is not None}
        if len(dead) > 1:
            return self._record(absence='conflicting', items=evidence.items)
        death = numbers.get('days_to_death', (None, None))
        follow = next(((column, number, raw) for column, (number, raw) in numbers.items()
                       if column.startswith('days_to_last_follow') and number is not None), None)
        support = [Candidate('os', 'synonym', 'medium', column, raw,
                             self.rules.rule_id('synonyms.vital_status', fold(raw)))
                   for column, raw, flag in vital if flag is not None]
        if death[0] is not None:
            if dead == {False} or death[0] < 0:
                return self._record(absence='conflicting', items=evidence.items)
            value, days = {'days': death[0], 'event': True}, ('days_to_death', death[1])
        elif dead == {True} or follow is None or follow[1] < 0:
            return self._absent(evidence.items, bool(evidence.items))
        else:
            value, days = {'days': follow[1], 'event': False}, (follow[0], follow[2])
        candidates = [Candidate('os', 'column', 'high', days[0], days[1], f'column:{days[0]}')]
        return self._record(value=value, candidates=candidates + support)

    def progression_free_survival(self, evidence, specimen_kind):
        if specimen_kind['value'] == 'cell_line':
            return self._record(absence='not_applicable', items=evidence.items)
        return self._absent(evidence.items, False)

    # ── one sample ──────────────────────────────────────────────────────────

    def resolve(self, columns, decisions=None):
        """``{field: record}`` for one sample, from ``evidence.sample_columns`` output.

        *decisions* is ``{field: decision}``, the sample's standing human
        decisions; each replaces its field's value before any field that reads
        it is resolved.
        """
        evidence = {field: self._without_silent_identity(item) for field, item in extract(columns).items()}
        decisions = decisions or {}
        out = {}
        # What the sample states about each marker, before its cancer type is
        # known. The cancer type reads IDH from it, or from a decision on IDH
        # that applies to it, so a person correcting the IDH status moves a
        # legacy GBM the way a sheet stating it would.
        stated = {field: self.stated_marker(field, evidence[field]) for field in vocab.MARKERS}
        idh = stated['idh_status']
        if 'idh_status' in decisions:
            idh = self.decided('idh_status', decisions['idh_status'], idh)
        out['cancer_type'] = self.cancer_type(evidence['cancer_type'], evidence['tissue'], idh['value'])
        if 'cancer_type' in decisions:
            out['cancer_type'] = self.decided('cancer_type', decisions['cancer_type'], out['cancer_type'])
        out['tissue'] = self.tissue(evidence['tissue'], out['cancer_type'])
        for field in vocab.MARKERS:
            out[field] = self.marker(field, stated[field], out['cancer_type'])
            if field in decisions:
                out[field] = self.decided(field, decisions[field], out[field])
        out['specimen_site'] = self.specimen_site(evidence['specimen_site'])
        out['specimen_kind'] = self.specimen_kind(evidence['specimen_kind'], out['tissue'])
        if 'specimen_kind' in decisions:
            # Before the model and survival, which read the specimen kind.
            out['specimen_kind'] = self.decided('specimen_kind', decisions['specimen_kind'],
                                                out['specimen_kind'])
        out['model'] = self.model(evidence['model'], out['specimen_kind'])
        out['disease_state'] = self.disease_state(evidence['disease_state'])
        if 'disease_state' in decisions:
            out['disease_state'] = self.decided('disease_state', decisions['disease_state'],
                                                out['disease_state'])
        # A sample stated non-malignant that names no cancer has no cancer type
        # to state: it does not apply, rather than going unstated. A cancer type
        # it does name (a matched normal carrying its patient's) is kept, and so
        # is one that could not be read or that disagrees.
        if (out['cancer_type']['value'] is None and out['cancer_type']['absence_reason'] == 'missing'
                and out['disease_state']['value'] == 'non_malignant'):
            out['cancer_type'] = dict(out['cancer_type'], absence_reason='not_applicable')
        out['species'] = self.species(evidence['species'])
        out['sex'] = self.sex(evidence['sex'])
        out['age'] = self.age(evidence['age'])
        out['pediatric'] = self.pediatric(out['age'])
        out['overall_survival'] = self.overall_survival(evidence['overall_survival'],
                                                        out['specimen_kind'])
        out['progression_free_survival'] = self.progression_free_survival(
            evidence['progression_free_survival'], out['specimen_kind'])
        for part in vocab.ASSAY_PARTS:
            out[part] = self.assay_part(part, evidence[part])
            if part in decisions and part in DECIDABLE_FIELDS:
                out[part] = self.decided(part, decisions[part], out[part])
        return out
