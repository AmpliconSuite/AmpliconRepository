#!/usr/bin/env python3
"""What the deterministic harmonization stages resolve on the public corpus.

Read-only. Two steps, so the measurement can be repeated on one fixed input:

    python scripts/diagnostics/harmonization_baseline.py fetch --out SNAPSHOT.json
    python scripts/diagnostics/harmonization_baseline.py report SNAPSHOT.json [--acceptance]

``fetch`` reads the public read API (GET only; nothing it calls records a view
or a download) and keeps, per sample, only what the resolver reads: the three
per-row fields, the reference build, the reconstruction tool and the uploaded
sheet's columns. The
anonymous API limit is 60 requests a minute, so a 429 is waited out; the whole
public corpus is one listing plus one request per project.

``report`` runs the resolver's identifier and synonym stages -- no human
decisions, no curator, no project inference -- over the snapshot, and prints
per field how many samples each stage resolved and why the rest were not,
then every distinct unresolved evidence tuple with its sample count, largest
first. That list is what a person reads to decide which values are site-wide
synonyms, which are crosswalk entries and which are left for the curator.
``--acceptance`` also checks the spec's acceptance criteria that need only
these stages, and exits non-zero if one fails.

The snapshot holds public sample metadata. Keep it, and the report, out of the
repository.
"""

import argparse
import collections
import datetime
import json
import os
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'caper'))

DEFAULT_BASE_URL = 'https://ampliconrepository.org'
USER_AGENT = 'amprepo-harmonization-baseline'

# Per-row fields the resolver reads, besides the sheet columns.
ROW_FIELDS = ('Cancer_type', 'Sample_type', 'Tissue_of_origin', 'Reference_version',
              'Reconstruction_tool')
METADATA_KEY = 'extra_metadata_from_csv'


# ── fetch ───────────────────────────────────────────────────────────────────

def _get(base, path):
    request = Request(base.rstrip('/') + path,
                      headers={'Accept': 'application/json', 'User-Agent': USER_AGENT})
    while True:
        try:
            with urlopen(request, timeout=600) as response:
                return json.loads(response.read())
        except HTTPError as error:
            if error.code != 429:
                raise
            try:
                wait = float(json.loads(error.read()).get('retry_after') or 30)
            except ValueError:
                wait = 30
            time.sleep(wait + 1)


def samples_from_rows(rows):
    """One entry per sample from the API's per-feature rows.

    A sample's sheet metadata may sit on its first row only (uploads since
    2026-11) or on every row (earlier versions); either way it is one dict.
    """
    samples = {}
    for row in rows:
        name = row.get('Sample_name')
        if name is None:
            continue
        sample = samples.setdefault(str(name), {'run': row.get('run'), 'metadata': {}})
        for field in ROW_FIELDS:
            if field not in sample and row.get(field) is not None:
                sample[field] = row[field]
        metadata = row.get(METADATA_KEY)
        if isinstance(metadata, dict) and metadata and not sample['metadata']:
            sample['metadata'] = metadata
    return samples


def fetch(base, out):
    projects = _get(base, '/api/v1/projects/')
    snapshot = {
        'fetched_at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
        'source': base,
        'projects': [],
    }
    for number, project in enumerate(sorted(projects, key=lambda p: p['project_name']), 1):
        rows = _get(base, f"/api/v1/projects/{quote(project['id'])}/samples/")
        samples = samples_from_rows(rows)
        snapshot['projects'].append({
            'id': project['id'],
            'project_name': project['project_name'],
            'description': project.get('description', ''),
            'reference_genome': project.get('reference_genome', ''),
            'visibility': project.get('visibility'),
            'samples': samples,
        })
        print(f"  [{number:>3}/{len(projects)}] {len(samples):>5} samples  {project['project_name']}",
              file=sys.stderr)
    with open(out, 'w') as handle:
        json.dump(snapshot, handle, sort_keys=True)
    total = sum(len(p['samples']) for p in snapshot['projects'])
    print(f"{len(snapshot['projects'])} projects, {total} samples -> {out}")


# ── report ──────────────────────────────────────────────────────────────────

OUTCOMES = ('id_lookup', 'column', 'synonym/high', 'synonym/medium', 'conflicting', 'unmappable',
            'missing', 'not_applicable')
ABSENCES = ('conflicting', 'unmappable', 'missing', 'not_applicable')


def outcome(record):
    if record['value'] is None:
        return record['absence_reason']
    if record['source'] == 'synonym':
        return f"synonym/{record['confidence']}"
    return record['source']


def resolve_snapshot(snapshot, resolver):
    """``[(project, sample name, columns, {field: record})]``, resolving each distinct evidence set once."""
    from caper.harmonize.evidence import sample_columns
    cache, out = {}, []
    for project in snapshot['projects']:
        for name, sample in sorted(project['samples'].items()):
            columns = sample_columns(sample, project.get('reference_genome'))
            key = tuple(sorted(columns.items()))
            if key not in cache:
                cache[key] = resolver.resolve(columns)
            out.append((project, name, columns, cache[key]))
    return out


def summarize(resolved, fields):
    from caper.harmonize.evidence import extract
    counts = {field: collections.Counter() for field in fields}
    unresolved = {field: collections.defaultdict(lambda: [0, set()]) for field in fields}
    groups = collections.defaultdict(set)
    for project, name, columns, records in resolved:
        evidence = extract(columns)
        for field in fields:
            record = records[field]
            result = outcome(record)
            counts[field][result] += 1
            ev = evidence.get(field)
            key = ev.key if ev is not None else ()
            if field in evidence:
                groups[(project['project_name'], field)].add(key)
            if result in ('unmappable', 'conflicting'):
                entry = unresolved[field][(result, key)]
                entry[0] += 1
                entry[1].add(project['project_name'])
    return counts, unresolved, groups


def print_report(snapshot, resolved, resolver, fields, top):
    counts, unresolved, groups = summarize(resolved, fields)
    total = len(resolved)
    print(f"Harmonization baseline: deterministic stages only (identifier, exact name, synonym, crosswalk)")
    print(f"snapshot {snapshot['source']} fetched {snapshot['fetched_at']}: "
          f"{len(snapshot['projects'])} projects, {total} samples")
    print(f"OncoTree {resolver.tree.release}; rule set {resolver.rules.label} {resolver.rules.version}")
    print()
    width = max(len(f) for f in fields)
    print(f"{'field':<{width}}  " + '  '.join(f'{o:>14}' for o in OUTCOMES) + '   resolved')
    for field in fields:
        c = counts[field]
        resolved_n = sum(c[o] for o in OUTCOMES if o not in ABSENCES)
        print(f"{field:<{width}}  " + '  '.join(f'{c[o]:>14,}' for o in OUTCOMES)
              + f"   {resolved_n / total:>7.1%}")
    print()
    print('Review groups per project (distinct evidence tuples), cancer_type / specimen_kind / disease_state:')
    for project in sorted(snapshot['projects'], key=lambda p: -len(p['samples'])):
        name = project['project_name']
        print(f"  {len(project['samples']):>5} samples  "
              f"{len(groups[(name, 'cancer_type')]):>4} / {len(groups[(name, 'specimen_kind')]):>3} / "
              f"{len(groups[(name, 'disease_state')]):>3}  {name}")
    for field in fields:
        entries = sorted(unresolved[field].items(), key=lambda kv: -kv[1][0])
        if not entries:
            continue
        shown = entries if top is None else entries[:top]
        print()
        print(f"## {field}: {len(entries)} unresolved evidence tuples, "
              f"{sum(e[1][0] for e in entries):,} samples")
        for (result, key), (count, projects) in shown:
            evidence = '; '.join(f'{column}={value}' for column, value in key) or '(none)'
            print(f"  {count:>6}  {result:<11}  [{len(projects)}p] {evidence[:200]}")
        if len(shown) < len(entries):
            print(f"  ... and {len(entries) - len(shown)} more")


# ── acceptance ──────────────────────────────────────────────────────────────

def acceptance_checks(resolved, resolver):
    """The spec's acceptance criteria that need only the deterministic stages."""
    from caper.harmonize.normalize import fold
    failures = []

    def check(label, ok, detail=''):
        print(f"  {'PASS' if ok else 'FAIL'}  {label}{(': ' + detail) if detail and not ok else ''}")
        if not ok:
            failures.append(label)

    def code(records):
        value = records['cancer_type']['value']
        return value['code'] if value else None

    def project(prefix):
        return [r for r in resolved if r[0]['project_name'].startswith(prefix)]

    print()
    print('Acceptance (deterministic stages):')
    # 1. Three spellings of pancreatic adenocarcinoma, one of them a TCGA code.
    for columns in ({'cancer_type': 'Pancreas Adenocarcinoma'},
                    {'cancer_type': 'Pancreatic Adenocarcinoma'},
                    {'diagnosis_tcga_code': 'PAAD'}):
        got = code(resolver.resolve(columns))
        check(f"1  {columns} -> PAAD", got == 'PAAD', f'got {got}')

    # 3. The LUNG node finds every spelling of a lung cancer.
    lung = {fold(v) for v in ('Lung', 'Lung Adenocarcinoma', 'Lung Squamous Cell Carcinoma',
                              'Non-Small Cell Lung Cancer (NSCLC), Adenocarcinoma')}
    # A sample whose other columns name a different cancer is conflicting, not
    # lung: it goes to review, and the check counts it apart.
    labelled = [r for r in resolved if fold(r[2].get('cancer_type', '')) in lung]
    conflicting = [r for r in labelled if r[3]['cancer_type']['absence_reason'] == 'conflicting']
    missed = [r for r in labelled if r not in conflicting
              and (not r[3]['cancer_type']['value'] or 'LUNG' not in r[3]['cancer_type']['value']['path'])]
    check(f"3  {len(labelled) - len(conflicting)} samples labelled as lung are under LUNG "
          f"({len(conflicting)} more conflict with another column)", labelled and not missed,
          f"{len(missed)} are not, e.g. {[(r[1], r[2].get('cancer_type')) for r in missed[:3]]}")

    # 4. Cell lines with an RRID keep their identity and are cell lines.
    lines = [r for r in project('DepMap') + project('CCLE') if 'rrid' in r[2]]
    bad = [r for r in lines
           if not r[3]['model']['value'] or not r[3]['model']['value']['cellosaurus_id']
           or r[3]['model']['value']['name'] != r[2].get('cell_line_name', r[2].get('stripped_cell_line_name'))
           or r[3]['specimen_kind']['value'] != 'cell_line']
    check(f"4  {len(lines)} DepMap/CCLE samples with an RRID", lines and not bad,
          f"{len(bad)} fail, e.g. {[r[1] for r in bad[:3]]}")

    # 6. Disease state.
    hartwig = project('Hartwig')
    bad = [r for r in hartwig if r[3]['disease_state']['value'] != 'metastatic']
    check(f"6  {len(hartwig)} Hartwig samples are metastatic", hartwig and not bad, f'{len(bad)} are not')
    glass = [r for r in project('GLASS') if r[2].get('tm_sample_type_original') in ('R1', 'R2')]
    bad = [r for r in glass if r[3]['disease_state']['value'] != 'recurrent']
    check(f"6  {len(glass)} GLASS R1/R2 samples are recurrent", glass and not bad, f'{len(bad)} are not')
    both = [r for r in project('Human Cancer Models') if r[2].get('tumor_status') == 'Metastatic | Primary']
    bad = [r for r in both if r[3]['disease_state']['absence_reason'] != 'conflicting']
    check(f"6  {len(both)} HCMI 'Metastatic | Primary' samples are conflicting", both and not bad,
          f'{len(bad)} are not')

    # 7. Overall survival.
    tcga = [r for r in project('TCGA')]
    died = [r for r in tcga if r[2].get('days_to_death')]
    bad = [r for r in died if not r[3]['overall_survival']['value']
           or r[3]['overall_survival']['value']['event'] is not True]
    check(f"7  {len(died)} TCGA samples with days_to_death have event true", died and not bad,
          f'{len(bad)} do not')
    followed = [r for r in tcga if not r[2].get('days_to_death')
                and (r[2].get('days_to_last_follow_up') or r[2].get('days_to_last_followup'))
                and fold(r[2].get('vital_status', '')) != 'dead']
    bad = [r for r in followed if not r[3]['overall_survival']['value']
           or r[3]['overall_survival']['value']['event'] is not False]
    check(f"7  {len(followed)} TCGA samples with only follow-up have event false", followed and not bad,
          f'{len(bad)} do not')
    cell = [r for r in resolved if r[3]['specimen_kind']['value'] == 'cell_line']
    bad = [r for r in cell if r[3]['overall_survival']['absence_reason'] != 'not_applicable']
    check(f"7  {len(cell)} cell lines have survival not_applicable", cell and not bad, f'{len(bad)} do not')

    # 11. Pediatric.
    got = resolver.resolve({'age': '16'})['pediatric']['value']
    check('11 age 16 is pediatric', got is True, f'got {got}')
    # A stated age decides the flag; the group label only when there is no age.
    for group, want in (('Pediatrics', True), ('Adults', False), ('AYA', None)):
        got = resolver.resolve({'age_group': group})['pediatric']['value']
        check(f"11 age_group {group} alone gives pediatric {want}", got is want, f'got {got}')
    hcmi = [r for r in project('Human Cancer Models') if r[3]['age']['value']]
    bad = [r for r in hcmi if r[3]['age']['value']['years'] is not None
           and r[3]['pediatric']['value'] is not (r[3]['age']['value']['years'] < 18)]
    check(f"11 {len(hcmi)} HCMI samples with an age: pediatric follows years", hcmi and not bad,
          f'{len(bad)} do not')

    # 16. Sequencing assay: only what is stated, never a default.
    rodriguez = project('Rodriguez-Fos')
    bad = [r for r in rodriguez if (r[3]['assay_strategy']['value'], r[3]['assay_read_type']['value'])
           != ('wgs', 'short_read')]
    check(f"16 {len(rodriguez)} Rodriguez-Fos samples are WGS, short read", rodriguez and not bad,
          f'{len(bad)} are not')
    coral = [r for r in resolved if fold(r[2].get('reconstruction_tool', '')) == 'coral']
    bad = [r for r in coral if r[3]['assay_read_type']['value'] != 'long_read']
    check(f"16 {len(coral)} CoRAL samples are long read", coral and not bad, f'{len(bad)} are not')
    from caper.harmonize.vocab import ASSAY_PARTS
    unstated = resolver.resolve({'cancer_type': 'Lung'})
    got = {part: unstated[part]['absence_reason'] for part in ASSAY_PARTS}
    check('16 a sample with no assay evidence has every part missing',
          set(got.values()) == {'missing'}, f'got {got}')

    # Invariants: every value is in the release or the rule set's extension nodes;
    # IDH-defined nodes only on stated IDH.
    tree = resolver.tree
    bad = [r for r in resolved if r[3]['cancer_type']['value']
           and r[3]['cancer_type']['value']['code'] not in tree.nodes]
    check('I4 every cancer type is a node of the release or an extension node', not bad, f'{len(bad)} are not')
    idh_nodes = set(resolver.rules.requires)
    bad = [r for r in resolved if code(r[3]) in idh_nodes
           and not any('idh' in fold(v) for v in r[2].values())]
    check('I8 no GB/ASTR without stated IDH status', not bad,
          f"{len(bad)}, e.g. {[(r[1], code(r[3])) for r in bad[:3]]}")
    return failures


def report(path, acceptance, top):
    from caper.harmonize.resolve import Resolver
    from caper.harmonize.rules import seed_rules
    from caper.harmonize.vocab import oncotree
    from caper.harmonize.evidence import FIELDS

    with open(path) as handle:
        snapshot = json.load(handle)
    resolver = Resolver(oncotree(), seed_rules())
    problems = resolver.rules.check_against(resolver.tree)
    if problems:
        print('rule set names nodes the release does not have:', *problems, sep='\n  ')
        return 2
    # ``pediatric`` is derived from ``age``, so it has a record but no evidence columns.
    at = FIELDS.index('age') + 1
    fields = FIELDS[:at] + ('pediatric',) + FIELDS[at:]
    resolved = resolve_snapshot(snapshot, resolver)
    print_report(snapshot, resolved, resolver, fields, top)
    if acceptance:
        failures = acceptance_checks(resolved, resolver)
        print(f"\n{len(failures)} acceptance check(s) failed" if failures else '\nall acceptance checks pass')
        return 1 if failures else 0
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    fetch_parser = commands.add_parser('fetch', help='Save the public corpus to a snapshot file.')
    fetch_parser.add_argument('--base-url', default=DEFAULT_BASE_URL)
    fetch_parser.add_argument('--out', required=True)
    report_parser = commands.add_parser('report', help='Run the deterministic stages over a snapshot.')
    report_parser.add_argument('snapshot')
    report_parser.add_argument('--acceptance', action='store_true')
    report_parser.add_argument('--top', type=int, default=40,
                               help='Unresolved evidence tuples to list per field (0 for all).')
    args = parser.parse_args()
    if args.command == 'fetch':
        fetch(args.base_url, args.out)
    else:
        sys.exit(report(args.snapshot, args.acceptance, args.top or None))


if __name__ == '__main__':
    main()
