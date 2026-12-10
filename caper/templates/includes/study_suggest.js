// The Study scope's candidates, from /api/study-suggest/ (caper/studies.py):
// each paper with its first and last authors, journal, year and PMID, and the
// projects citing it; or a project citing no paper, under its own name.
// Picking one opens the Advanced search with those projects as chips and their
// feature rows listed: the projects whose names the text matched, else every
// project of the study. Enter without a pick submits the form, which lists
// every match. Needs SearchAutocomplete (gene_autocomplete.html).
var StudySuggest = (function () {
    var esc = SearchAutocomplete.escapeHtml;
    var suggestUrl = "{% url 'study_suggest' %}";
    var searchUrl = "{% url 'search_results' %}";

    function projectsLine(s) {
        var shown = s.projects.slice(0, 3).map(esc).join(', ');
        var more = s.projects.length > 3 ? ' +' + (s.projects.length - 3) + ' more' : '';
        return (s.projects.length === 1 ? 'Project: ' : 'Projects: ') + shown + more;
    }
    function label(s) {
        var meta = [];
        if (s.kind === 'paper') {
            if (s.authors) { meta.push(esc(s.authors)); }
            if (s.journal || s.year) { meta.push(esc([s.journal, s.year].filter(Boolean).join(' '))); }
            if (s.pmid) { meta.push('PMID ' + esc(s.pmid)); }
        } else {
            meta.push(s.kind === 'project' ? 'Project; cites no publication' : 'Publication details not available yet');
        }
        return '<span class="study-ac"><span class="study-ac-title">' + esc(s.title) + '</span>'
            + '<span class="study-ac-meta">' + meta.join(' &middot; ') + '</span>'
            + (s.kind === 'project' ? '' : '<span class="study-ac-meta">' + projectsLine(s) + '</span>')
            + '</span>';
    }
    function open(entry) {
        var params = new URLSearchParams();
        entry.project_ids.forEach(function (id) { params.append('project_id', id); });
        window.location.assign(searchUrl + '?' + params.toString());
    }
    function attach(input, when) {
        return SearchAutocomplete.attach(input, {suggestUrl: suggestUrl, when: when, label: label, onChoose: open});
    }
    return {attach: attach, label: label};
})();
