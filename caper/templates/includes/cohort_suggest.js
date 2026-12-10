// The Cohort scope's candidates, from /api/cohort-suggest/ (caper/cohorts.py):
// the projects whose name, description or acronym match, best first, headed by
// an entry for all of them when there are several. Picking one opens the
// Advanced search with those projects as chips and their feature rows listed.
// Enter without a pick submits the form, which lists every match. When
// nothing matches, the list says so instead of not opening.
// Needs SearchAutocomplete (gene_autocomplete.html).
var CohortSuggest = (function () {
    var esc = SearchAutocomplete.escapeHtml;
    var suggestUrl = "{% url 'cohort_suggest' %}";
    var searchUrl = "{% url 'search_results' %}";

    function label(s) {
        if (s.all) {
            return '<span class="cohort-ac"><span class="cohort-ac-name">All ' + s.count
                + ' projects matching &ldquo;' + esc(s.query) + '&rdquo;</span></span>';
        }
        var meta = s.matched.indexOf('name') < 0 ? 'Matched in its description: ' : '';
        return '<span class="cohort-ac"><span class="cohort-ac-name">' + esc(s.name)
            + (s.restricted ? '<span class="cohort-ac-tag">private</span>' : '') + '</span>'
            + (s.description ? '<span class="cohort-ac-meta">' + meta + esc(s.description) + '</span>' : '')
            + '</span>';
    }
    function empty(text) {
        return 'No cohort matches &ldquo;' + esc(text) + '&rdquo;';
    }
    function open(entry) {
        var params = new URLSearchParams();
        entry.project_ids.forEach(function (id) { params.append('project_id', id); });
        window.location.assign(searchUrl + '?' + params.toString());
    }
    function attach(input, when) {
        return SearchAutocomplete.attach(input, {suggestUrl: suggestUrl, when: when, label: label, onChoose: open, empty: empty});
    }
    return {attach: attach, label: label};
})();
