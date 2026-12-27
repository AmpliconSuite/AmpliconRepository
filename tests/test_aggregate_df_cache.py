"""
The project page's chart data, read back from its cache file, matches what was built.

create_aggregate_df() writes the frame to tmp/<id>/<id>_aggregated_df.csv and
later renders read it back. Read with inferred types, a project whose sample
names all look like numbers showed "053" as 53 on every render after the first
(#820, measured on dev 2026-12-20), and a name such as "NA" became a missing
value, which drops the sample from the chart.
"""

from bson.objectid import ObjectId

from caper.StackedBarChart import StackedBarChart
from caper.views import create_aggregate_df, read_aggregate_df


def _samples():
    def row(name, feature, classification, amplicon):
        return {'Sample name': name, 'Feature ID': feature,
                'Classification': classification, 'AA amplicon number': amplicon}
    return {
        'sample_1': [row('053', '053_amplicon1_ecDNA_1', 'ecDNA', 1),
                     row('053', '053_amplicon2_BFB_1', 'BFB', 2)],
        'sample_2': [row('007', '007_amplicon1_Linear_1', 'Linear', 1)],
        'sample_3': [row('NA', 'NA_NA', 'NA', None)],
    }


def test_the_cache_reads_back_the_names_it_was_built_with(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fresh, path = create_aggregate_df({'_id': ObjectId()}, _samples())

    cached = read_aggregate_df(path)

    for column in ('Sample_name', 'Feature_ID'):
        assert list(cached[column]) == list(fresh[column]), column
    assert list(cached['Sample_name']) == ['053', '053', '007', 'NA']


def test_the_chart_names_the_same_samples_either_way(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fresh, path = create_aggregate_df({'_id': ObjectId()}, _samples())

    for frame in (fresh, read_aggregate_df(path)):
        html = StackedBarChart(frame, {})
        assert '"053"' in html and '"007"' in html
