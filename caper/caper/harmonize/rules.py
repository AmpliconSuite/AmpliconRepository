"""Synonyms, crosswalk, search groupings and criteria notes: one published version.

A rule set is data. The first one is the committed ``caper/vocab/seed_rules.json``;
later versions are published by admins. Every value a rule produces records the
rule and the version it came from, so a later publication can tell which
confirmed values it changed.

Keys are written as people write them ("Pancreas Adenocarcinoma") and folded on
load, so a seed file stays readable. Two keys of one table that fold to the same
string are an error, not a silent overwrite.

Tables:

``synonyms[field]``       folded text -> value, context-free and site-wide; a
                          null value means the text states none
``crosswalk[namespace]``  labels that are not OncoTree nodes -> the node they
                          safely imply (``tcga_study``, ``doid``, ``ncit``,
                          ``label`` for legacy text such as "glioblastoma
                          multiforme"); a null code means "names no node"
``requires``              nodes that need stated evidence, and where a value
                          without it goes instead (``GB`` needs IDH-wildtype)
``legacy_upgrades``       legacy label + stated evidence -> post-2021 node
``by_tissue[field]``      folded text whose node depends on the tissue the
                          sample's own columns state ("Mesothelioma" + pleura);
                          ``otherwise`` is the node for any other or no stated
                          tissue ("Uterus" is Uterus unless Cervix is stated),
                          and without it the label alone names no node
``by_site[field]``        folded text whose node depends on the primary site
                          a sample's own site columns name, below the tissue
                          level ("Urothelial carcinoma" + renal pelvis is upper
                          tract); a label with no listed site stated, or with
                          two that disagree, falls through to the other tables
``by_cancer_tissue[field]`` folded text whose value holds only for a sample
                          whose cancer is solid ("Blood" is then the normal)
``groupings``             named unions of subtrees and legacy labels (GBM,
                          precursor lesions)
``criteria_notes``        per-node notes shown beside the evidence
``sample_identities``     reviewed identities of samples whose names are their
                          only metadata (an established line's name, a study's
                          sample barcode), one row per exact sample name; the
                          seed keeps them in ``sample_identities.tsv``
``extension_nodes``       lesions the release has no node for (Barrett
                          esophagus, chondroma), each under a release node; codes
                          carry the ``AR:`` prefix, which no OncoTree code uses
"""

import csv
import hashlib
import json
import os
import re
from functools import lru_cache

from .normalize import fold
from .vocab import ASSAY_PARTS, DISEASE_STATES, ROOT, SEXES, SPECIMEN_KINDS, VOCAB_DIR

# by_cancer_tissue keys: the cancer is solid (its tissue is not haematological).
SOLID = 'solid'
# by_tissue: the node for a label when the stated tissue is none the entry lists.
OTHERWISE = 'otherwise'

SEED_PATH = os.path.join(VOCAB_DIR, 'seed_rules.json')
IDENTITIES_PATH = os.path.join(VOCAB_DIR, 'sample_identities.tsv')

# What a sample identity row may state, field by field.
IDENTITY_FIELDS = ('cellosaurus_id', 'line_name', 'specimen_kind', 'oncotree_code', 'disease_state', 'sex')
IDENTITY_CONFIDENCES = ('high', 'medium', 'low')
_CELLOSAURUS_ID = re.compile(r'^CVCL_[A-Z0-9]{4}$')

# Namespaces whose keys are identifiers, compared upper-cased rather than folded.
IDENTIFIER_NAMESPACES = ('tcga_study', 'doid', 'ncit')

# Synonym tables whose values must come from a closed enumeration.
ENUMERATED_SYNONYMS = {'specimen_kind': SPECIMEN_KINDS, 'disease_state': DISEASE_STATES,
                       'sex': SEXES, **ASSAY_PARTS}

# OncoTree codes are upper-case letters, digits, '_', '-' and '/'; a colon
# keeps a site code from ever colliding with a future release's.
EXTENSION_PREFIX = 'AR:'


class RuleSetError(ValueError):
    pass


def _target(entry):
    """``{'code': ..., 'legacy_label': ..., 'refined_by': ...}`` from an entry written either way.

    ``refined_by`` lists nodes under which another candidate is the sample's
    cancer rather than a disagreement with this one: a broad lineage label
    such as DepMap's "Lung Cancer", which also holds its mesotheliomas.
    """
    if isinstance(entry, dict):
        return {'code': entry.get('code'), 'legacy_label': entry.get('legacy_label'),
                'refined_by': frozenset(entry.get('refined_by') or ())}
    return {'code': entry, 'legacy_label': None, 'refined_by': frozenset()}


def _folded_table(name, table, key=fold):
    folded = {}
    for raw_key, entry in table.items():
        if raw_key.startswith('_'):
            continue
        k = key(raw_key)
        if k in folded:
            raise RuleSetError(f'{name}: {raw_key!r} folds to {k!r}, which is already a key')
        folded[k] = entry
    return folded


class RuleSet:
    def __init__(self, document):
        self.document = document
        self.label = document.get('label', '')
        canonical = json.dumps(document, sort_keys=True, separators=(',', ':')).encode()
        self.version = hashlib.sha256(canonical).hexdigest()[:16]
        criteria = {'criteria_notes': document.get('criteria_notes', {}),
                    'requires': document.get('requires', {})}
        self.criteria_version = hashlib.sha256(
            json.dumps(criteria, sort_keys=True).encode()).hexdigest()[:16]

        self.synonyms = {
            field: _folded_table(f'synonyms.{field}', table)
            for field, table in document.get('synonyms', {}).items()
        }
        self.crosswalk = {}
        for namespace, table in document.get('crosswalk', {}).items():
            key = (lambda k: k.strip().upper()) if namespace in IDENTIFIER_NAMESPACES else fold
            self.crosswalk[namespace] = {
                k: _target(entry)
                for k, entry in _folded_table(f'crosswalk.{namespace}', table, key).items()
            }
        self.requires = {code: entry for code, entry in document.get('requires', {}).items()
                         if not code.startswith('_')}
        self.legacy_upgrades = {label: entry for label, entry in document.get('legacy_upgrades', {}).items()
                                if not label.startswith('_')}
        self.by_tissue = {
            field: _folded_table(f'by_tissue.{field}', table)
            for field, table in document.get('by_tissue', {}).items() if not field.startswith('_')
        }
        self.by_site = {
            field: {label: _folded_table(f'by_site.{field}[{label}]', sites)
                    for label, sites in _folded_table(f'by_site.{field}', table).items()}
            for field, table in document.get('by_site', {}).items() if not field.startswith('_')
        }
        self.by_cancer_tissue = {
            field: _folded_table(f'by_cancer_tissue.{field}', table)
            for field, table in document.get('by_cancer_tissue', {}).items()
            if not field.startswith('_')
        }
        self.sample_identities = _folded_table(
            'sample_identities', {row['sample_name']: row for row in document.get('sample_identities', [])})
        self.groupings = document.get('groupings', [])
        self.criteria_notes = document.get('criteria_notes', {})
        self.extension_nodes = [node for node in document.get('extension_nodes', [])
                                if not node.get('code', '').startswith('_')]

    def rule_id(self, table, key):
        return f'{table}:{key}@{self.version}'

    def synonym(self, field, folded):
        return self.synonyms.get(field, {}).get(folded)

    def names_nothing(self, field, folded):
        """True when a synonym table lists *folded* with a null value: the text is
        known and states no value, so it must not be matched any other way."""
        table = self.synonyms.get(field, {})
        return folded in table and table[folded] is None

    def tissue_qualified(self, field, folded, tissue):
        """``(value, True)`` for a label that ``by_tissue`` qualifies, ``(None, True)``
        when it qualifies the label but names no node for *tissue*, ``(None, False)``
        for a label it does not qualify."""
        entry = self.by_tissue.get(field, {}).get(folded)
        if entry is None:
            return None, False
        if tissue and tissue in entry:
            return entry[tissue], True
        return entry.get(OTHERWISE), True

    def site_qualified(self, field, folded, sites):
        """``by_site``'s node for a label given the folded sites a sample states,
        or None when the label has no entry, no listed site is stated, or the
        stated sites name different nodes."""
        entry = self.by_site.get(field, {}).get(folded)
        if not entry:
            return None
        codes = {entry[site] for site in sites if site in entry}
        return codes.pop() if len(codes) == 1 else None

    def identity(self, folded):
        """The reviewed identity row for a folded sample name, or None."""
        return self.sample_identities.get(folded)

    def tissue_alternatives(self, field, folded):
        """The nodes ``by_tissue`` gives a label for a stated tissue: what refines its ``otherwise``."""
        entry = self.by_tissue.get(field, {}).get(folded) or {}
        return frozenset(value for key, value in entry.items()
                         if key != OTHERWISE and not str(key).startswith('_') and value)

    def cancer_qualified(self, field, folded, solid):
        """``by_cancer_tissue``'s value for a label, or None; *solid* is None when
        the sample's cancer tissue is unknown."""
        entry = self.by_cancer_tissue.get(field, {}).get(folded)
        if entry is None or not solid:
            return None
        return entry.get(SOLID)

    def crosswalk_entry(self, namespace, key):
        return self.crosswalk.get(namespace, {}).get(key)

    def check_against(self, tree):
        """Every node a rule names exists in *tree*, and every enumerated synonym
        names a value of its enumeration; returns the problems found.

        *tree* may already carry extension nodes (a resolver's tree does); they
        are compared against the release's own nodes, never against themselves.
        """
        problems = []
        extension_codes = {node['code'] for node in self.extension_nodes}
        release_nodes = {code: node for code, node in tree.nodes.items()
                         if code not in tree.extension_codes}

        def check(where, code):
            if code is not None and code not in release_nodes and code not in extension_codes:
                problems.append(f'{where}: {code} is not in {tree.release}')

        release_ncit = {ncit for node in release_nodes.values()
                        for ncit in (node.get('externalReferences') or {}).get('NCI') or []}
        release_names = {fold(node['name']) for node in release_nodes.values()}
        seen = set()
        for node in self.extension_nodes:
            code = node['code']
            where = f'extension_nodes[{code}]'
            if not code.startswith(EXTENSION_PREFIX):
                problems.append(f'{where}: code lacks the {EXTENSION_PREFIX} prefix')
            if code in seen or code in release_nodes:
                problems.append(f'{where}: code is used twice')
            parent = node.get('parent')
            if parent not in release_nodes and parent not in seen and parent != ROOT:
                problems.append(f'{where}: parent {parent} is neither a node of {tree.release} '
                                'nor an extension node listed before it')
            seen.add(code)
            if node.get('ncit') in release_ncit:
                problems.append(f"{where}: NCIt {node['ncit']} is on a node of {tree.release}; use that node")
            if fold(node['name']) in release_names:
                problems.append(f"{where}: {node['name']!r} is the name of a node of {tree.release}")

        for namespace, table in self.crosswalk.items():
            for key, target in table.items():
                check(f'crosswalk.{namespace}[{key}]', target['code'])
        for key, entry in self.synonyms.get('cancer_type', {}).items():
            check(f'synonyms.cancer_type[{key}]', _target(entry)['code'])
            for node in sorted(_target(entry)['refined_by']):
                check(f'synonyms.cancer_type[{key}].refined_by', node)
        for field, allowed in ENUMERATED_SYNONYMS.items():
            for key, value in self.synonyms.get(field, {}).items():
                if value not in allowed:
                    problems.append(f'synonyms.{field}[{key}]: {value!r} is not one of {allowed}')
        tissues = {code for code, node in release_nodes.items() if node.get('parent') == 'TISSUE'}
        for field, table in self.by_tissue.items():
            for key, entry in table.items():
                for tissue, code in entry.items():
                    if tissue.startswith('_'):
                        continue
                    if tissue != OTHERWISE and tissue not in tissues:
                        problems.append(f'by_tissue.{field}[{key}]: {tissue} is not a tissue of {tree.release}')
                    check(f'by_tissue.{field}[{key}]', code)
        for field, table in self.by_site.items():
            for key, entry in table.items():
                for site, code in entry.items():
                    check(f'by_site.{field}[{key}][{site}]', code)
        for key, row in self.sample_identities.items():
            where = f'sample_identities[{row.get("sample_name")}]'
            check(where, row.get('oncotree_code') or None)
            for field, allowed in (('specimen_kind', SPECIMEN_KINDS), ('disease_state', DISEASE_STATES),
                                   ('sex', SEXES), ('confidence', IDENTITY_CONFIDENCES)):
                if row.get(field) and row[field] not in allowed:
                    problems.append(f'{where}: {field} {row[field]!r} is not one of {allowed}')
            if row.get('cellosaurus_id') and not _CELLOSAURUS_ID.match(row['cellosaurus_id']):
                problems.append(f"{where}: {row['cellosaurus_id']!r} is not a Cellosaurus accession")
            if not row.get('confidence'):
                problems.append(f'{where}: no confidence')
            if not any(row.get(field) for field in IDENTITY_FIELDS):
                problems.append(f'{where}: states nothing')
        for field, table in self.by_cancer_tissue.items():
            allowed = ENUMERATED_SYNONYMS.get(field)
            for key, entry in table.items():
                for when, value in entry.items():
                    if when.startswith('_'):
                        continue
                    if when != SOLID:
                        problems.append(f'by_cancer_tissue.{field}[{key}]: {when!r} is not {SOLID!r}')
                    elif allowed is None or value not in allowed:
                        problems.append(f'by_cancer_tissue.{field}[{key}]: {value!r} is not one of {allowed}')
        for code, entry in self.requires.items():
            check('requires', code)
            check(f'requires.{code}.otherwise', entry.get('otherwise'))
        for label, entry in self.legacy_upgrades.items():
            for code in entry.values():
                check(f'legacy_upgrades.{label}', code)
        for grouping in self.groupings:
            for code in grouping.get('subtrees', []):
                check(f"groupings.{grouping['name']}", code)
        return problems


def read_identities(path=IDENTITIES_PATH):
    """The rows of a sample identity table; '#' lines are comments."""
    with open(path, newline='') as handle:
        lines = [line for line in handle if not line.startswith('#')]
    return [{k: (v or '').strip() for k, v in row.items()}
            for row in csv.DictReader(lines, delimiter='\t')]


@lru_cache(maxsize=1)
def seed_rules():
    """The committed rule set. The identity table is part of its document, so
    the rule-set version changes when a row does."""
    with open(SEED_PATH) as handle:
        document = json.load(handle)
    document['sample_identities'] = read_identities()
    return RuleSet(document)
