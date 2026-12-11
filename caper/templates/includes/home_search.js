// The home search row (home_search.html) and the Cancer types overlay
// (home_cancer_types.html). SearchAutocomplete comes from gene_autocomplete.html.
(function () {
    var form = document.getElementById('home-search-form');
    if (!form) { return; }
    var input = document.getElementById('home-query');
    var pick = document.getElementById('home-cancer-pick');
    var go = document.getElementById('home-go');
    var filters = document.getElementById('home-filters');
    var scopes = Array.prototype.slice.call(form.querySelectorAll('.home-scope-option'));
    var CANCER = 'cancer_type_text', PROJECTS = 'project_name';
    var esc = SearchAutocomplete.escapeHtml;

    function $$(sel, root) { return Array.prototype.slice.call((root || form).querySelectorAll(sel)); }
    function scope() {
        var chosen = form.querySelector('.home-scope-option:checked');
        return chosen ? chosen.value : 'genequery';
    }

    // ---- the box: genes and samples complete as everywhere else; the
    // Cancer type scope lists OncoTree types and groups with their samples ----
    var plain = SearchAutocomplete.attach(input);
    var picked = '';   // the text a pick wrote; typing anything else drops the pick
    var picks = [];    // the types that pick stands for: one, or every match

    function samples(count) {
        if (count === null || count === undefined) { return ''; }
        return count ? count.toLocaleString('en-US') + (count === 1 ? ' sample' : ' samples') : 'no samples';
    }
    // The hidden input keeps the pick across the back button.
    function setPick(entries, name) {
        picks = entries.map(function (e) { return {param: e.param, value: e.value}; });
        pick.value = JSON.stringify(picks);
        pick.disabled = false;
        input.value = picked = name;
        update();
    }
    function dropPick() {
        pick.disabled = true;
        pick.value = '';
        picks = [];
        picked = '';
    }
    var types = SearchAutocomplete.attach(input, {
        suggestUrl: "{% url 'cancer_type_suggest' %}",
        when: function () { return scope() === CANCER; },
        // An entry for all of them heads a list of more than one, as in the
        // Advanced search's picker: the list never hides a match.
        prepare: function (found) {
            return found.length > 1 ? [{all: true, entries: found}].concat(found) : found;
        },
        label: function (s) {
            if (s.all) {
                return '<span class="gene-ac-symbol">All ' + s.entries.length + ' matching types</span>'
                    + '<div class="gene-ac-meta">List the samples of every type below</div>';
            }
            var count = samples(s.count);
            var matched = s.matched ? ' &middot; matched &ldquo;' + esc(s.matched) + '&rdquo;' : '';
            return (count ? '<span class="gene-ac-count">' + count + '</span>' : '')
                + '<span class="gene-ac-symbol">' + esc(s.name) + '</span> '
                + '<span class="gene-ac-full">' + esc(s.value) + '</span>'
                + '<div class="gene-ac-meta">' + esc(s.detail) + matched + '</div>';
        },
        onChoose: function (entry) {
            if (entry.all) {
                setPick(entry.entries, input.value.trim() + ' (all ' + entry.entries.length + ' types)');
            } else {
                setPick([entry], entry.name);
            }
            input.focus();
        }
    });
    // The Cohort scope lists matching projects (cohort_suggest.js); a pick opens them.
    var cohortList = CohortSuggest.attach(input, function () { return scope() === PROJECTS; });
    input.addEventListener('input', function () {
        if (picked && input.value !== picked) { dropPick(); }
        update();
    });

    // ---- scopes ----
    function applyScope(fromScopeChange) {
        plain.close();
        types.close();
        cohortList.close();
        var chosen = form.querySelector('.home-scope-option:checked');
        if (!chosen) { return; }
        var was = input.name;
        input.name = chosen.value;
        input.placeholder = chosen.getAttribute('data-placeholder');
        // A cancer type is not a gene name, nor a gene a type: the text goes.
        if (fromScopeChange && (was === CANCER) !== (chosen.value === CANCER)) {
            input.value = '';
            dropPick();
        }
        if (filters) {
            filters.classList.toggle('is-off', chosen.value === PROJECTS);
            filters.classList.toggle('is-cancer', chosen.value === CANCER);
        }
        closeMenus(null);
        update();
    }
    // A scope picked with the mouse hands the box back its focus, so text
    // already typed is suggested for under the new scope at once. Arrow keys
    // moving through the scopes keep the focus on them.
    var byKey = false;
    form.addEventListener('pointerdown', function () { byKey = false; });
    scopes.forEach(function (option) {
        option.addEventListener('keydown', function () { byKey = true; });
        // Every radio, not the group: `change` fires only on the one turned on.
        option.addEventListener('change', function () {
            applyScope(true);
            if (!byKey && input.value.trim()) { input.focus(); }
            byKey = false;
        });
    });

    // ---- the filter pills ----
    function activeBoxes() {
        if (!filters || scope() === PROJECTS) { return []; }
        return $$('.home-f', filters).filter(function (f) {
            return !(scope() === CANCER && f.dataset.field === 'cancer');
        }).reduce(function (all, f) { return all.concat($$('input[type=checkbox]:checked', f)); }, []);
    }
    function nameOf(box) {
        var name = box.closest('label').querySelector('.home-fname');
        return name.firstChild ? name.firstChild.textContent.trim() : box.value;
    }
    function pillText(f) {
        var pill = f.querySelector('.home-fpill');
        var label = pill.dataset.label;
        var on = $$('input[type=checkbox]:checked', f).map(nameOf);
        pill.classList.toggle('is-set', on.length > 0);
        pill.innerHTML = on.length
            ? esc(label + ': ' + on[0] + (on.length > 1 ? ' +' + (on.length - 1) : ''))
            : esc(label) + ' <i class="fas fa-caret-down" aria-hidden="true"></i>';
    }
    function closeMenus(except) {
        $$('.home-fmenu').forEach(function (menu) {
            if (menu === except) { return; }
            menu.hidden = true;
            menu.parentNode.querySelector('.home-fpill').setAttribute('aria-expanded', 'false');
        });
    }
    $$('.home-f').forEach(function (f) {
        var pill = f.querySelector('.home-fpill');
        var menu = f.querySelector('.home-fmenu');
        pill.addEventListener('click', function (event) {
            event.stopPropagation();
            var opening = menu.hidden;
            closeMenus(menu);
            menu.hidden = !opening;
            pill.setAttribute('aria-expanded', opening ? 'true' : 'false');
            if (opening) {
                var find = menu.querySelector('.home-ffind');
                (find || menu.querySelector('input')).focus();
            }
        });
        menu.addEventListener('click', function (event) { event.stopPropagation(); });
        $$('input[type=checkbox]', menu).forEach(function (box) {
            box.addEventListener('change', function () { pillText(f); update(); });
        });
        menu.querySelector('.home-fclear').addEventListener('click', function (event) {
            event.preventDefault();
            $$('input[type=checkbox]', menu).forEach(function (box) { box.checked = false; });
            pillText(f);
            update();
        });
        menu.querySelector('.home-fdone').addEventListener('click', function () {
            closeMenus(null);
            pill.focus();
        });
        var find = menu.querySelector('.home-ffind');
        if (find) {
            find.addEventListener('input', function () {
                var q = find.value.trim().toLowerCase();
                $$('.home-fscroll label', menu).forEach(function (label) {
                    label.hidden = !!q && label.textContent.toLowerCase().indexOf(q) < 0;
                });
            });
        }
    });
    document.addEventListener('click', function () { closeMenus(null); });
    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') { closeMenus(null); }
    });

    // "List samples" when what runs is a listing: a cancer type, or filters alone.
    function update() {
        var listing = scope() === CANCER
            || (!input.value.trim() && scope() !== PROJECTS && activeBoxes().length > 0);
        go.textContent = listing ? 'List samples' : 'Search';
    }

    // ---- the link: only what is set goes into it ----
    form.addEventListener('submit', function (event) {
        event.preventDefault();
        var params = new URLSearchParams();
        var text = input.value.trim();
        var s = scope();
        if (s === CANCER && !pick.disabled && picks.length) {
            picks.forEach(function (p) { params.append(p.param, p.value); });
        } else if (text) {
            params.append(s, text);
        }
        if (s === PROJECTS) {
            if (!text) { input.focus(); return; }
            params.append('scope', PROJECTS);
        }
        activeBoxes().forEach(function (box) { params.append(box.name, box.value); });
        if (!params.toString()) { input.focus(); return; }
        window.location.assign(form.action + '?' + params.toString());
    });

    // ---- the Advanced search button matches the bar's height ----
    var bar = form.querySelector('.home-search');
    function sizeAdvanced() {
        if (bar.offsetHeight) { form.style.setProperty('--home-bar-h', bar.offsetHeight + 'px'); }
    }
    window.addEventListener('resize', sizeAdvanced);
    sizeAdvanced();

    // The back button restores the radios and boxes the markup did not set.
    function restore() {
        $$('.home-f').forEach(pillText);
        if (scope() === CANCER && !pick.disabled && pick.value && input.value) {
            try { picks = JSON.parse(pick.value); picked = input.value; } catch (e) { picks = []; }
        }
        if (!(scope() === CANCER && !pick.disabled && picked && input.value === picked && picks.length)) { dropPick(); }
        applyScope(false);
        sizeAdvanced();
    }
    window.addEventListener('pageshow', restore);
    restore();

    // ---- the Cancer types figure and its overlay ----
    var overlay = document.getElementById('home-ct-overlay');
    var opener = document.querySelector('.home-ct-open');
    if (overlay && opener) {
        var closeX = overlay.querySelector('.home-ct-x');
        var open = function () { overlay.hidden = false; closeX.focus(); };
        var shut = function () { if (!overlay.hidden) { overlay.hidden = true; opener.focus(); } };
        opener.addEventListener('click', function (event) { event.stopPropagation(); open(); });
        overlay.addEventListener('click', function (event) { if (event.target === overlay) { shut(); } });
        closeX.addEventListener('click', shut);
        document.addEventListener('keydown', function (event) { if (event.key === 'Escape') { shut(); } });
        $$('.home-ct-bar', overlay).forEach(function (barButton) {
            barButton.addEventListener('click', function () {
                overlay.hidden = true;
                var tab = document.getElementById('home-scope-' + CANCER);
                if (!tab.checked) { tab.checked = true; applyScope(true); }
                setPick([{param: barButton.dataset.param, value: barButton.dataset.value}], barButton.dataset.name);
                form.scrollIntoView({block: 'center'});
                input.focus();
            });
        });
    }
})();
