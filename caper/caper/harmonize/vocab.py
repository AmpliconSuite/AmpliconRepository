"""The pinned OncoTree release and the closed enumerations.

The release is the committed file ``caper/vocab/<release>.json.gz``, built by
``scripts/maintenance/build_vocab.py``; loaded once per process and never
fetched at request time. Every harmonized cancer type is a node of the release
recorded beside it, or one of the rule set's extension nodes: lesions the
release has no node for (Barrett esophagus, chondroma), each placed under a
release node and coded ``AR:...``.

Every node is a valid answer at every level: the 32 level-1 nodes are tissues,
so an organ-only value ("Lung") has a node (``LUNG``) without inventing a
histology. A value is the most specific node its evidence supports and no more
specific, which is why ``lowest_common_node`` exists: a name OncoTree uses for
several nodes ("Choriocarcinoma" in three tissues) supports only what those
nodes share.
"""

import csv
import gzip
import json
import os
import re
from functools import lru_cache

from .normalize import fold

VOCAB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'vocab')
RELEASE = 'oncotree_2026_11_20'

# The release's root. Not a node a sample can be given.
ROOT = 'TISSUE'

# Closed enumerations. Adding a value is a spec change, not an admin edit.
SPECIMEN_KINDS = ('tumor_tissue', 'normal_tissue', 'biofluid', 'cell_line', 'pdx', 'organoid',
                  'patient_derived_other', 'engineered_model', 'other')
DISEASE_STATES = ('primary', 'metastatic', 'recurrent', 'second_malignancy', 'non_malignant')

# A TCGA aliquot barcode (TCGA-02-2483-01A-...) states its sample type in the
# two digits after the participant (GDC "Sample Type Codes"). TCGA's barcoding
# is reliable enough to read at high confidence. Codes not listed here (cell
# lines, xenografts, controls) say nothing about the disease state.
TCGA_BARCODE = re.compile(r'^TCGA-[A-Z0-9]{2}-[A-Z0-9]{4}-(\d{2})', re.IGNORECASE)
TCGA_SAMPLE_TYPE_STATES = {
    '01': 'primary',            # Primary Solid Tumor
    '02': 'recurrent',          # Recurrent Solid Tumor
    '03': 'primary',            # Primary Blood Derived Cancer - Peripheral Blood
    '04': 'recurrent',          # Recurrent Blood Derived Cancer - Bone Marrow
    '05': 'second_malignancy',  # Additional - New Primary
    '06': 'metastatic',         # Metastatic
    '07': 'metastatic',         # Additional Metastatic
    '09': 'primary',            # Primary Blood Derived Cancer - Bone Marrow
    '10': 'non_malignant',      # Blood Derived Normal
    '11': 'non_malignant',      # Solid Tissue Normal
    '12': 'non_malignant',      # Buccal Cell Normal
    '13': 'non_malignant',      # EBV Immortalized Normal
    '14': 'non_malignant',      # Bone Marrow Normal
    '40': 'recurrent',          # Recurrent Blood Derived Cancer - Peripheral Blood
}
SEXES = ('female', 'male')
SPECIMEN_SITES_EXTRA = ('blood', 'bone_marrow', 'lymph_node',
                        'urine', 'ascites', 'pleural_effusion', 'pericardial_effusion')

# Patient material, not a model: such a sample has no model identity.
PATIENT_SPECIMEN_KINDS = ('tumor_tissue', 'normal_tissue', 'biofluid')

# OncoTree level-1 tissues of the haematological cancers. Plain "Blood" from a
# patient with a solid tumour is normal tissue; from a patient with one of
# these it may be the tumour or the normal, so it is left unresolved.
HAEMATOLOGICAL_TISSUES = ('MYELOID', 'LYMPH')
ABSENCE_REASONS = ('missing', 'unmappable', 'not_applicable', 'conflicting')

# The sequencing assay, in four independent parts: a cfDNA exome or a
# single-cell genome is a combination, not a further value.
ASSAY_PARTS = {
    'assay_strategy': ('wgs', 'wes', 'targeted_panel', 'other'),
    'assay_analyte': ('genomic_dna', 'cell_free_dna'),
    'assay_resolution': ('bulk', 'single_cell'),
    'assay_read_type': ('short_read', 'long_read'),
}

# The read type a reconstruction tool implies, keyed by the folded tool name
# the aggregator writes per feature ("Reconstruction tool"). AmpliconArchitect
# reads paired-end short reads; CoRAL reads long reads. The aggregator writes
# CoRAL only on a CoRAL signal in the sample's files and AmpliconArchitect
# otherwise, and aggregations before 2026-07-15 write neither.
READ_TYPE_OF_TOOL = {'ampliconarchitect': 'short_read', 'coral': 'long_read'}

# The assay a sample has unless something says otherwise: AmpliconSuite
# analyses bulk whole-genome sequencing, of genomic DNA in nearly every case.
# A part that no column states takes this value; a stated value or a curator's
# decision wins. Read type is not here, because the site hosts both short and
# long reads. A cell-free DNA study whose sheet does not say so takes
# genomic DNA here until a curator records a decision for its samples.
SITE_ASSAY = {'assay_strategy': 'wgs', 'assay_analyte': 'genomic_dna', 'assay_resolution': 'bulk'}

# The read type of a sample whose aggregation recorded no reconstruction tool.
# Aggregations before 2026-07-15 record none, and every such sample on the site
# was reconstructed by AmpliconArchitect from short reads (confirmed
# 2026-12-07: 4,319 public samples in 10 projects). The placeholder "Not
# Provided" counts as no tool: no public sample has it (prod, 2026-12-05).
READ_TYPE_WITHOUT_TOOL = 'short_read'

# A stated form refines "a patient-derived model of unstated form": they are
# the same claim at two levels of detail, not a disagreement.
SPECIMEN_KIND_REFINES = {
    'cell_line': 'patient_derived_other',
    'organoid': 'patient_derived_other',
    'pdx': 'patient_derived_other',
}

# Glioma molecular markers, each a field of its own (spec §6.11). WHO 2021
# defines the adult and paediatric diffuse gliomas by them, and OncoTree names
# its glioma nodes after them.
MARKERS = {
    'idh_status': ('mutant', 'wildtype'),
    'h3_status': ('k27_altered', 'g34_mutant', 'wildtype'),
    'codel_1p19q': ('codeleted', 'non_codeleted'),
}

# Where a marker applies: samples whose cancer type lies in these subtrees of
# the release. Glioma, NOS (GNOS) and High-Grade Glioma, NOS sit under DIFG in
# oncotree_2026_11_20. For any other sample a marker nothing states is
# ``not_applicable``, not ``missing``; a stated one is kept whatever the cancer
# (IDH in AML or cholangiocarcinoma means something).
MARKER_ROOTS = ('DIFG', 'ENCG')

# A cancer type known only to the organ: the brain (the text "Glioma" maps here,
# by a seed rule, because it names no diffuse or circumscribed family). Such a
# sample may well be a glioma, so a marker nothing states is ``missing`` there,
# not ``not_applicable``: 327 prod samples sat at BRAIN on 2026-12-10.
MARKER_ORGANS = ('BRAIN',)

# What a cancer type states about the markers, by node: each value is in the
# node's OncoTree name ("Oligodendroglioma, IDH-mutant, and 1p/19q-Codeleted"),
# and holds for the nodes under it (GB's Gliosarcoma and Small Cell
# Glioblastoma are IDH-wildtype glioblastomas). A test reads every name of the
# release with the marker parser and checks this table against it.
MARKER_IMPLICATIONS = {
    'GB': {'idh_status': 'wildtype'},
    'ASTR': {'idh_status': 'mutant'},
    'GIDH': {'idh_status': 'mutant'},
    'ODG': {'idh_status': 'mutant', 'codel_1p19q': 'codeleted'},
    'DMG': {'h3_status': 'k27_altered'},
    'DHG': {'h3_status': 'g34_mutant'},
    'DPHGG': {'idh_status': 'wildtype', 'h3_status': 'wildtype'},
}

# NCBI Taxonomy.
SPECIES = {9606: 'Homo sapiens', 10090: 'Mus musculus'}

# The species a reference build implies. Grouped as feature_index groups builds.
SPECIES_OF_BUILD = {
    'hg19': 9606, 'grch37': 9606, 'hg38': 9606, 'grch38': 9606, 'grch38_viral': 9606,
    'mm10': 10090, 'grcm38': 10090, 'mm39': 10090, 'grcm39': 10090,
}

# Under 18 is pediatric (spec decision D15).
PEDIATRIC_BELOW_YEARS = 18


class OncoTree:
    """One release, indexed for lookup by code, name and NCIt code."""

    def __init__(self, release, nodes, extension_codes=frozenset()):
        self.release = release
        self.nodes = {node['code']: node for node in nodes}
        self.extension_codes = frozenset(extension_codes)
        self._paths = {}
        self.by_code = {fold(code): code for code in self.nodes}
        # Codes a node used to have under the same meaning. Revoked codes are
        # deliberately absent: a revocation says the old meaning is gone.
        self.by_former_code = {}
        for code, node in self.nodes.items():
            for former in node.get('history') or []:
                self.by_former_code[fold(former)] = code
        by_name, by_main_type, by_ncit = {}, {}, {}
        for code, node in self.nodes.items():
            by_name.setdefault(fold(node['name']), []).append(code)
            if node.get('mainType'):
                by_main_type.setdefault(fold(node['mainType']), []).append(code)
            for ncit in (node.get('externalReferences') or {}).get('NCI') or []:
                by_ncit.setdefault(ncit.upper(), []).append(code)
        self.by_name = {name: self.lowest_common_node(codes) for name, codes in by_name.items()}
        self.by_main_type = {name: self.lowest_common_node(codes) for name, codes in by_main_type.items()}
        self.by_ncit = {ncit: self.lowest_common_node(codes) for ncit, codes in by_ncit.items()}

    def extended(self, extension_nodes):
        """This release plus *extension_nodes* (rule-set entries), each under its parent.

        An entry gives ``code``, ``name``, ``parent`` and optionally ``ncit`` and
        ``main_type``; level and tissue come from the parent. Parents must come
        first, which ``RuleSet.check_against`` verifies. An entry whose parent
        is the root is a tissue of its own (level 1, its name the tissue), for a
        lesion no release tissue holds: mesothelioma with the site not stated
        is mesothelium, but neither pleura nor peritoneum.
        """
        if not extension_nodes:
            return self
        nodes = dict(self.nodes)
        for entry in extension_nodes:
            parent = nodes.get(entry['parent'])
            if parent is None and entry['parent'] == ROOT:
                parent = {'level': 0, 'tissue': entry['name']}
            nodes[entry['code']] = {
                'code': entry['code'],
                'name': entry['name'],
                'parent': entry['parent'],
                'level': parent['level'] + 1,
                'tissue': parent.get('tissue'),
                'mainType': entry.get('main_type') or entry['name'],
                'externalReferences': {'NCI': [entry['ncit']] if entry.get('ncit') else []},
                'history': [],
            }
        return OncoTree(self.release, nodes.values(),
                        self.extension_codes | {e['code'] for e in extension_nodes})

    def path(self, code):
        """Root-first codes from the level-1 tissue down to *code* itself."""
        if code not in self._paths:
            path, current = [], code
            while current in self.nodes:
                path.append(current)
                current = self.nodes[current].get('parent')
            self._paths[code] = tuple(reversed(path))
        return self._paths[code]

    def tissue_of(self, code):
        path = self.path(code)
        return path[0] if path else None

    def is_ancestor_or_self(self, ancestor, code):
        return ancestor in self.path(code)

    def lowest_common_node(self, codes):
        """The deepest node every code descends from, or None if only the root is shared."""
        paths = [self.path(code) for code in codes if code in self.nodes]
        if not paths:
            return None
        common = None
        for level in zip(*paths):
            if len(set(level)) != 1:
                break
            common = level[0]
        return common

    def describe(self, code):
        node = self.nodes[code]
        ncit = (node.get('externalReferences') or {}).get('NCI') or []
        return {
            'code': code,
            'name': node['name'],
            'main_type': node.get('mainType'),
            'tissue': node.get('tissue'),
            'level': node['level'],
            'ncit': ncit[0] if ncit else None,
            'extension': code in self.extension_codes,
        }


@lru_cache(maxsize=None)
def oncotree(release=RELEASE):
    with gzip.open(os.path.join(VOCAB_DIR, f'{release}.json.gz'), 'rt', encoding='utf-8') as handle:
        return OncoTree(release, json.load(handle))


@lru_cache(maxsize=1)
def ncit_definitions():
    """``{ncit code: (preferred name, definition)}`` for the codes the release references."""
    with gzip.open(os.path.join(VOCAB_DIR, 'ncit_definitions.tsv.gz'), 'rt', encoding='utf-8') as handle:
        return {row['code']: (row['name'], row['definition'])
                for row in csv.DictReader(handle, delimiter='\t', quoting=csv.QUOTE_NONE)}


@lru_cache(maxsize=1)
def vocab_version():
    with open(os.path.join(VOCAB_DIR, 'SOURCES.json')) as handle:
        return json.load(handle)['version']
