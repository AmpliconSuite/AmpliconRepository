#!/usr/bin/env python3
"""Report how AmpliconRepository will read a metadata sheet, before uploading it.

    python scripts/diagnostics/check_metadata_sheet.py SHEET [--json]

SHEET is a .csv, .tsv or .xlsx file, read as the upload reads it: every cell as
text, the first worksheet of a workbook. For each standardized field the sheet
states, the report gives the columns read, how many samples resolve and how
confidently, and the values that resolve to nothing or disagree. It also lists
the columns kept but not read, and the derived ``std_`` columns an upload
drops. The rules are the ones in this checkout (``caper/caper/harmonize``);
the contract is ``docs/metadata-sheet-contract.md``.

Read-only: no database, no network.
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'caper'))

import pandas as pd  # noqa: E402

from caper.harmonize.resolve import Resolver  # noqa: E402
from caper.harmonize.rules import seed_rules  # noqa: E402
from caper.harmonize.sheet import check  # noqa: E402
from caper.harmonize.vocab import oncotree  # noqa: E402


def read_rows(path):
    lower = path.lower()
    if lower.endswith('.xlsx'):
        frame = pd.read_excel(path, dtype=str)
    elif lower.endswith('.csv') or lower.endswith('.tsv'):
        frame = pd.read_csv(path, sep='\t' if lower.endswith('.tsv') else ',', dtype=str)
    else:
        raise SystemExit('The sheet must be a .csv, .tsv or .xlsx file.')
    return frame.to_dict(orient='records')


def print_report(report):
    print(f"{report['rows']:,} rows, {report['samples']:,} with a sample_name")
    if report['blank_names']:
        print(f"  {report['blank_names']:,} rows have no sample_name and will be ignored")
    if not report['has_sample_name']:
        print('  no sample_name column: the upload will be refused')
    if report['dropped']:
        print(f"Dropped on upload (the site's own derived columns): {', '.join(report['dropped'])}")
    for field, info in report['fields'].items():
        columns = ', '.join(info['columns'])
        source = f'read from: {columns}' if columns else 'follows the cancer type'
        print(f"\n{info['label']} ({field}) -- {source}")
        for outcome, n in sorted(info['outcomes'].items(), key=lambda item: -item[1]):
            print(f'  {n:7,}  {outcome}')
        for kind in ('unmappable', 'conflicting'):
            for entry in info[kind]:
                cells = '; '.join(f'{c}={v!r}' for c, v in entry['evidence'].items())
                print(f"           {kind}: {cells}  ({entry['samples']:,})")
    if report['not_stated']:
        print(f"\nNot stated by any column: {', '.join(report['not_stated'])}")
    if report['unread']:
        print(f"Kept as metadata, not read for any standardized field: {', '.join(report['unread'])}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('sheet')
    parser.add_argument('--json', action='store_true', help='print the report as JSON')
    args = parser.parse_args()
    rows = read_rows(args.sheet)
    report = check(rows, Resolver(oncotree(), seed_rules()))
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print_report(report)


if __name__ == '__main__':
    main()
