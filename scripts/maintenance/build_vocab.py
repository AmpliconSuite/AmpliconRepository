#!/usr/bin/env python3
"""Build the pinned vocabulary files that sample-metadata harmonization reads.

Harmonized cancer types are OncoTree nodes, and a release is pinned so that a
stored value always names a node that exists in the release recorded beside it.
The site never calls ``oncotree.mskcc.org`` or the NCI Thesaurus at request
time: the release and the definitions it needs are committed files, built by
this script and loaded once per process, the way ``caper/gene_map/`` is.

Outputs, in ``caper/vocab/``:

``<release>.json.gz``        the release's tumour types exactly as the OncoTree
                             API returns them (``externalReferences``,
                             ``history``, ``precursors``, ``revocations``
                             included), sorted by code
``ncit_definitions.tsv.gz``  code, preferred name, definition -- for every NCIt
                             code the release references, and those of the
                             extension nodes in ``seed_rules.json``; the
                             definition is what a reviewer is shown as a
                             node's criteria
``SOURCES.json``             where each came from, when, its sha256, counts,
                             and ``version``: a hash of both files

Moving to a newer release is a new file beside the old one plus an explicit
migration, never an in-place refresh: values already stored name the release
they were made under.

Usage::

    python scripts/maintenance/build_vocab.py                         # the pinned release
    python scripts/maintenance/build_vocab.py --release oncotree_YYYY_MM_DD
    python scripts/maintenance/build_vocab.py --offline               # rebuild from the cache only
    python scripts/maintenance/build_vocab.py --ipv4                  # where IPv6 routes hang

Reads public web services only; writes nothing but ``caper/vocab/`` and its
cache directory.
"""

import argparse
import datetime
import gzip
import hashlib
import io
import json
import os
import socket
import sys
import time
import urllib.parse
import urllib.request

DEFAULT_RELEASE = 'oncotree_2026_11_20'
ONCOTREE_URL = 'https://oncotree.mskcc.org/api/tumorTypes?version={release}'
NCIT_URL = 'https://api-evsrest.nci.nih.gov/api/v1/concept/ncit?list={codes}&include=definitions'
NCIT_BATCH = 50
USER_AGENT = 'amprepo-vocab-builder'

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'caper', 'vocab')

# Preferred definition source, most preferred first. NCI's own definition is
# written for clinicians; the glossary one for patients.
DEFINITION_SOURCES = ('NCI', 'NCI-GLOSS')


def fetch(url, cache_path, offline):
    """The body at *url*, cached at *cache_path* so a rebuild can run offline."""
    if os.path.exists(cache_path):
        with open(cache_path, 'rb') as handle:
            return handle.read()
    if offline:
        sys.exit(f'--offline and no cached copy at {cache_path}')
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                body = response.read()
            break
        except OSError as exc:
            if attempt == 3:
                raise
            print(f'  retry after {exc}', file=sys.stderr)
            time.sleep(2 ** attempt)
    with open(cache_path, 'wb') as handle:
        handle.write(body)
    return body


def prefer_ipv4():
    """Resolve names to IPv4 addresses only.

    urllib tries a host's addresses in order and waits out the timeout on each,
    with no fallback race. On 2026-12-03, from a laptop whose IPv6 route to
    ``api-evsrest.nci.nih.gov`` timed out, every request waited the full timeout
    before trying IPv4; curl, which races the two, answered in a second.
    """
    resolve = socket.getaddrinfo

    def ipv4_only(host, port, family=0, *args, **kwargs):
        return resolve(host, port, socket.AF_INET, *args, **kwargs)

    socket.getaddrinfo = ipv4_only


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def gzip_bytes(data):
    """Gzip with a zero timestamp, so an unchanged input rebuilds byte-identical."""
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode='wb', mtime=0) as handle:
        handle.write(data)
    return buffer.getvalue()


def ncit_codes(tumor_types, extension_nodes=()):
    codes = set()
    for node in tumor_types:
        codes.update((node.get('externalReferences') or {}).get('NCI') or [])
    codes.update(node['ncit'] for node in extension_nodes if node.get('ncit'))
    return sorted(codes, key=lambda c: (len(c), c))


def seed_extension_nodes():
    with open(os.path.join(OUT_DIR, 'seed_rules.json')) as handle:
        return [node for node in json.load(handle).get('extension_nodes', [])
                if not node.get('code', '').startswith('_')]


def definition_of(concept):
    by_source = {}
    for item in concept.get('definitions') or []:
        by_source.setdefault(item.get('source'), item.get('definition', ''))
    for source in DEFINITION_SOURCES:
        if by_source.get(source):
            return by_source[source]
    return next(iter(by_source.values()), '')


def clean(text):
    return ' '.join(str(text).split())


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--release', default=DEFAULT_RELEASE)
    parser.add_argument('--cache', default=os.path.join(OUT_DIR, '.cache'),
                        help='Where raw responses are kept between runs (not committed).')
    parser.add_argument('--offline', action='store_true',
                        help='Never call a web service; fail if the cache lacks something.')
    parser.add_argument('--ipv4', action='store_true',
                        help='Connect over IPv4 only, for hosts whose IPv6 route hangs.')
    args = parser.parse_args()
    if args.ipv4:
        prefer_ipv4()

    os.makedirs(args.cache, exist_ok=True)
    today = datetime.date.today().isoformat()

    url = ONCOTREE_URL.format(release=urllib.parse.quote(args.release))
    raw = fetch(url, os.path.join(args.cache, f'{args.release}.json'), args.offline)
    tumor_types = sorted(json.loads(raw), key=lambda node: node['code'])
    if not tumor_types:
        sys.exit(f'OncoTree returned no tumour types for {args.release}')

    extension_nodes = seed_extension_nodes()
    codes = ncit_codes(tumor_types, extension_nodes)
    concepts = {}
    for start in range(0, len(codes), NCIT_BATCH):
        batch = codes[start:start + NCIT_BATCH]
        body = fetch(NCIT_URL.format(codes=','.join(batch)),
                     os.path.join(args.cache, f'ncit_{sha256(",".join(batch).encode())[:16]}.json'),
                     args.offline)
        for concept in json.loads(body):
            concepts[concept['code']] = concept
    missing = [code for code in codes if code not in concepts]

    release_bytes = json.dumps(tumor_types, sort_keys=True, indent=1).encode()
    lines = ['code\tname\tdefinition']
    for code in codes:
        concept = concepts.get(code)
        if concept:
            lines.append(f"{code}\t{clean(concept.get('name', ''))}\t{clean(definition_of(concept))}")
    ncit_bytes = ('\n'.join(lines) + '\n').encode()

    release_gz = gzip_bytes(release_bytes)
    ncit_gz = gzip_bytes(ncit_bytes)
    with open(os.path.join(OUT_DIR, f'{args.release}.json.gz'), 'wb') as handle:
        handle.write(release_gz)
    with open(os.path.join(OUT_DIR, 'ncit_definitions.tsv.gz'), 'wb') as handle:
        handle.write(ncit_gz)

    sources = {
        'generator': 'scripts/maintenance/build_vocab.py',
        'generated': today,
        'oncotree': {
            'release': args.release,
            'url': url,
            'sha256': sha256(release_bytes),
            'tumor_types': len(tumor_types),
            'levels': {str(level): sum(1 for n in tumor_types if n['level'] == level)
                       for level in sorted({n['level'] for n in tumor_types})},
        },
        'ncit': {
            'url': NCIT_URL.format(codes='...'),
            'sha256': sha256(ncit_bytes),
            'codes_referenced': len(codes),
            'codes_from_extension_nodes': sorted(n['ncit'] for n in extension_nodes if n.get('ncit')),
            'codes_defined': sum(1 for line in lines[1:] if line.split('\t')[2]),
            'codes_not_found': missing,
        },
        'version': sha256(release_bytes + ncit_bytes)[:16],
    }
    with open(os.path.join(OUT_DIR, 'SOURCES.json'), 'w') as handle:
        json.dump(sources, handle, indent=2, sort_keys=True)
        handle.write('\n')

    print(f"{args.release}: {len(tumor_types)} tumour types; "
          f"{len(codes)} NCIt codes, {sources['ncit']['codes_defined']} with a definition, "
          f"{len(missing)} not found; version {sources['version']}")


if __name__ == '__main__':
    main()
