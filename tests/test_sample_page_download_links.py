"""The sample page's per-feature download links.

The BED link was shown whatever the row held: its test read ``feature.BED_file``,
a key no row has (rows carry ``Feature_BED_file``), so the test always passed. On
prod on 2026-12-26 that put 987 BED links that 404 on 118 sample pages of current
project versions, one for every rendered feature whose ``Feature_BED_file`` is
'Not Provided'. A link is shown only for a file the row holds, and a bar only
between two links.
"""
import re

import pytest
from django.contrib.auth.models import AnonymousUser
from django.template.loader import render_to_string

PDF = '0123456789ab0123456789ab'
PNG = '0123456789ab0123456789ac'
BED = '0123456789ab0123456789ad'


def _downloads(request_factory, bed, pdf, png):
    row = {'Feature_ID': 'S1_amplicon1_ecDNA_1', 'AA_amplicon_number': '1',
           'Classification': 'ecDNA', 'Location': ['chr1:1-2'], 'Oncogenes': [],
           'Feature_BED_file': bed, 'AA_PDF_file': pdf, 'AA_PNG_file': png}
    req = request_factory.get('/')
    req.user = AnonymousUser()
    req.session = {}
    html = render_to_string('pages/sample.html', {
        'project': {'linkid': 'P', 'project_name': 'x'},
        'sample_name': 'S1', 'sample_data': [row]}, request=req)
    # The feature row's last cell: only download links and the bars between them.
    cells = re.findall(r'<td>((?:\s|<br>|<a href="[^"]*/download/[^"]*">(?:BED|PDF|PNG)</a>| ?\| ?)*)</td>', html)
    cells = [c for c in cells if c.strip()]
    assert len(cells) == 1, cells
    text = ' '.join(re.sub(r'<[^>]+>', '', cells[0]).split())
    hrefs = re.findall(r'href="([^"]*)"', cells[0])
    return text, hrefs


@pytest.mark.parametrize('bed, pdf, png, shown', [
    (BED, PDF, PNG, 'BED | PDF | PNG'),
    ('Not Provided', PDF, PNG, 'PDF | PNG'),
    ('', PDF, PNG, 'PDF | PNG'),
    (BED, 'Not Provided', PNG, 'BED | PNG'),
    ('Not Provided', 'Not Provided', PNG, 'PNG'),
    (BED, 'Not Provided', 'Not Provided', 'BED'),
])
def test_a_link_only_for_a_file_the_row_holds(request_factory, bed, pdf, png, shown):
    text, hrefs = _downloads(request_factory, bed, pdf, png)
    assert text == shown
    assert not any('Not Provided' in h for h in hrefs)
    if 'BED' in shown:
        assert f'/project/P/sample/S1/feature/S1_amplicon1_ecDNA_1/download/{BED}' in hrefs
