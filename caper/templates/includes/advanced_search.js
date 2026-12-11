// The Advanced search form (advanced_search.html). Genes, cancer types and the
// sample box are wired by gene_autocomplete.html; this adds the project and
// specimen-site pickers, the tissue list, the pills and All filters, and says
// in words what is set.
(function () {
  var form = document.getElementById('searchForm');
  if (!form || !form.classList.contains('adv-search')) { return; }
  var ov = form.querySelector('.adv-ov');
  function $(s, r) { return (r || form).querySelector(s); }
  function $$(s, r) { return Array.prototype.slice.call((r || form).querySelectorAll(s)); }
  function esc(t) { var d = document.createElement('div'); d.textContent = t == null ? '' : String(t); return d.innerHTML; }
  function fold(t) { return String(t || '').toLowerCase(); }
  function data(id) { var el = document.getElementById(id); return el ? JSON.parse(el.textContent) : []; }
  var PROJECTS = data('adv-projects'), SITES = data('adv-sites'), GLIOMA = data('adv-glioma-codes');

  // ---- chips that carry a hidden input; removed with their x ----
  function makeChip(cls, name, value, text, label) {
    var c = document.createElement('span');
    c.className = 'adv-chip ' + cls;
    c.dataset.value = value;
    c.dataset.text = text;
    var hidden = document.createElement('input');
    hidden.type = 'hidden'; hidden.name = name; hidden.value = value;
    var remove = document.createElement('button');
    remove.type = 'button'; remove.innerHTML = '&times;';
    remove.setAttribute('aria-label', 'Remove ' + text);
    c.appendChild(hidden);
    c.appendChild(document.createTextNode(label || text));
    c.appendChild(remove);
    return c;
  }
  form.addEventListener('click', function (ev) {
    var b = ev.target.closest('.adv-chip > button');
    if (b) { ev.stopPropagation(); b.parentNode.remove(); sync(); }
  });

  // A list under a text box: every match, the list scrolls; Enter takes the first.
  function picker(input, list, rows, choose, onEmpty) {
    function show() {
      var r = rows(input.value.trim());
      list.innerHTML = r.head + r.items.join('');
      list.hidden = false;
    }
    input.addEventListener('input', show);
    input.addEventListener('focus', show);
    input.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && !list.hidden) { list.hidden = true; ev.stopPropagation(); }
      else if (ev.key === 'Enter') {
        var first = !list.hidden && $('.adv-sug', list);
        if (first) { ev.preventDefault(); first.click(); }
        else if (onEmpty) { onEmpty(ev); }
      } else if (ev.key === 'ArrowDown' && !list.hidden) {
        var f = $('.adv-sug', list); if (f) { ev.preventDefault(); f.focus(); }
      }
    });
    list.addEventListener('keydown', function (ev) {
      var cur = ev.target.closest('.adv-sug'); if (!cur) { return; }
      if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
        ev.preventDefault();
        var all = $$('.adv-sug', list), i = all.indexOf(cur) + (ev.key === 'ArrowDown' ? 1 : -1);
        if (i < 0) { input.focus(); } else if (all[i]) { all[i].focus(); }
      } else if (ev.key === 'Escape') { list.hidden = true; input.focus(); }
    });
    list.addEventListener('mousedown', function (ev) { if (ev.target.closest('.adv-sug')) { ev.preventDefault(); } });
    list.addEventListener('click', function (ev) {
      ev.stopPropagation();
      var b = ev.target.closest('.adv-sug'); if (!b) { return; }
      choose(b); input.value = ''; list.hidden = true; input.focus();
    });
    input.addEventListener('click', function () { if (list.hidden) { show(); } });
    document.addEventListener('mousedown', function (ev) {
      if (ev.target !== input && !list.contains(ev.target)) { list.hidden = true; }
    }, true);
    return show;
  }

  // ---- projects: picked from the list, each a chip; or one "name contains" chip ----
  var pbox = $('[data-project-chips]'), pIn = $('.adv-proj-in'), psug = $('.adv-psug');
  function pchips() { return $$('.adv-chip', pbox); }
  picker(pIn, psug, function (text) {
    var t = fold(text), taken = pchips().map(function (c) { return c.dataset.value; });
    var hits = PROJECTS.filter(function (p) { return taken.indexOf(p.id) < 0 && (!t || fold(p.name).indexOf(t) >= 0); });
    if (t) {
      hits.sort(function (a, b) { return (fold(a.name).indexOf(t) === 0 ? 0 : 1) - (fold(b.name).indexOf(t) === 0 ? 0 : 1) || b.n - a.n; });
    }
    var head = '<div class="adv-sug-head">' + (hits.length
      ? hits.length + ' project' + (hits.length > 1 ? 's' : '') + (t ? ' match' : '') + ' &middot; samples in each'
      : (t ? 'No project name contains &ldquo;' + esc(text) + '&rdquo;' : 'No more projects')) + '</div>';
    var items = hits.map(function (p) {
      return '<button type="button" class="adv-sug" data-id="' + esc(p.id) + '" data-name="' + esc(p.name) + '"><b>' + esc(p.name) + '</b>'
        + (p.restricted ? '<span>private</span>' : '') + '<span class="adv-n">' + Number(p.n).toLocaleString('en-US') + '</span></button>';
    });
    if (t) {
      items.push('<button type="button" class="adv-sug adv-sug-any" data-any="' + esc(text) + '"><span>Every project whose name contains &ldquo;<b>' + esc(text) + '</b>&rdquo;</span></button>');
    }
    return {head: head, items: items};
  }, function (b) {
    if (b.dataset.any !== undefined) {
      pchips().forEach(function (c) { if (c.dataset.value === '~') { c.remove(); } });
      // One: the name search reads | and & as operators, so two texts cannot be joined safely.
      var c = makeChip('adv-chip-p', 'project_name', b.dataset.any, 'name contains ' + b.dataset.any,
                       'name contains “' + b.dataset.any + '”');
      c.dataset.value = '~';
      pbox.insertBefore(c, pIn);
    } else {
      pbox.insertBefore(makeChip('adv-chip-p', 'project_id', b.dataset.id, b.dataset.name), pIn);
    }
    sync();
  });
  pIn.addEventListener('keydown', function (ev) {
    if (ev.key === 'Backspace' && !pIn.value) { var l = pchips().pop(); if (l) { l.remove(); sync(); } }
  });
  pbox.addEventListener('click', function () { pIn.focus(); });

  // ---- specimen site: every site listed with its samples ----
  var sbox = $('[data-site-chips]'), sIn = $('.adv-site-in'), ssug = $('.adv-ssug');
  function schips() { return $$('.adv-chip', sbox); }
  picker(sIn, ssug, function (text) {
    var t = fold(text), taken = schips().map(function (c) { return c.dataset.value; });
    var hits = SITES.filter(function (r) {
      return taken.indexOf(r.value) < 0 && (!t || fold(r.name).indexOf(t) >= 0 || fold(r.value.replace(/_/g, ' ')).indexOf(t) >= 0);
    });
    var head = '<div class="adv-sug-head">' + (hits.length
      ? hits.length + ' site' + (hits.length > 1 ? 's' : '') + (t ? ' match' : '') + ' &middot; public samples'
      : 'No site matches &ldquo;' + esc(text) + '&rdquo;') + '</div>';
    return {head: head, items: hits.map(function (r) {
      return '<button type="button" class="adv-sug' + (r.n ? '' : ' is-zero') + '" data-v="' + esc(r.value) + '" data-t="' + esc(r.name) + '"><b>'
        + esc(r.name) + '</b><span>' + esc(r.kind) + '</span><span class="adv-n">' + Number(r.n).toLocaleString('en-US') + '</span></button>';
    })};
  }, function (b) {
    sbox.appendChild(makeChip('', 'specimen_site', b.dataset.v, b.dataset.t));
    sync();
  });
  sIn.addEventListener('keydown', function (ev) {
    if (ev.key === 'Backspace' && !sIn.value) { var l = schips().pop(); if (l) { l.remove(); sync(); } }
  });

  // ---- the tissue list and the cancer-type chips say the same thing ----
  var cbox = $('[data-cancer-chips]'), cIn = $('.cancer-chip-input');
  function cchips() { return $$('.cancer-chip', cbox); }
  function cancerChip(param, value) {
    return cchips().filter(function (c) { return c.dataset.param === param && c.dataset.value === value; })[0];
  }
  // A type under a chosen one is already searched: it shows ticked and greyed,
  // and unticking it is left to its chosen parent.
  function tickTissues() {
    var chosen = {};
    cchips().forEach(function (c) { if (c.dataset.param === 'oncotree') { chosen[c.dataset.value] = true; } });
    $$('[data-tissue],[data-group]').forEach(function (i) {
      var own = !!cancerChip(i.dataset.group ? 'grouping' : 'oncotree', i.dataset.group || i.dataset.tissue);
      var by = own ? null : (i.dataset.up || '').split(' ').filter(function (c) { return chosen[c]; })[0];
      i.checked = own || !!by; i.disabled = !!by;
      var row = i.closest('label');
      row.classList.toggle('is-inc', !!by);
      row.title = by ? 'Included: ' + by + ' is chosen' : '';
    });
  }
  function onTick(i) {
    var param = i.dataset.group ? 'grouping' : 'oncotree', value = i.dataset.group || i.dataset.tissue;
    var have = cancerChip(param, value);
    if (i.checked && !have) {
      var c = document.createElement('span');
      c.className = 'cancer-chip'; c.dataset.param = param; c.dataset.value = value;
      c.innerHTML = '<input type="hidden" name="' + param + '" value="' + esc(value) + '">' + esc(i.dataset.name)
        + '<button type="button" class="cancer-chip-remove" aria-label="Remove ' + esc(i.dataset.name) + '">&times;</button>';
      cbox.insertBefore(c, cIn);
    } else if (!i.checked && have) {
      have.remove();
    }
  }
  // Delegated: a tissue's types are drawn when it is opened. On the body, which
  // moves between its pop and All filters, as the pop stops clicks going further.
  var cbody = $('[data-body="cancer"]');
  cbody.addEventListener('change', function (ev) {
    if (ev.target.matches('[data-tissue],[data-group]')) { onTick(ev.target); }
  });

  // ---- a tissue's types, fetched once when the first tissue is opened ----
  var browse = $('[data-ct-browse]'), pane = $('[data-ct-pane]'), tree = null;
  function count(n) { return Number(n).toLocaleString('en-US'); }
  function drawTissue(code, name, n) {
    var rows = (tree && tree.tissues[code]) || [];
    var html = '<div class="adv-drillhead"><button type="button" class="adv-back">&lsaquo; All tissues</button><span><b>'
      + esc(name) + '</b> &middot; ' + rows.length + ' cancer type' + (rows.length === 1 ? '' : 's') + '</span></div>'
      + '<label class="adv-ck adv-tt adv-tt-all"><input type="checkbox" data-tissue="' + esc(code) + '" data-name="' + esc(name)
      + '"><span><b>All of ' + esc(name) + '</b></span><span class="adv-n">' + esc(n) + '</span></label><div class="adv-ttlist">'
      + rows.map(function (r) {
        return '<label class="adv-ck adv-tt" style="padding-left:' + (4 + 16 * (r.depth - 1)) + 'px"><input type="checkbox" data-tissue="'
          + esc(r.code) + '" data-name="' + esc(r.name + ' (' + r.code + ')') + '" data-up="' + esc([code].concat(r.up).join(' '))
          + '"><span><b>' + esc(r.name) + '</b><span class="adv-code">' + esc(r.code) + '</span></span><span class="adv-n">'
          + count(r.n) + '</span></label>';
      }).join('') + '</div>';
    pane.innerHTML = html;
    tickTissues();
  }
  function openTissue(b) {
    browse.hidden = true; pane.hidden = false;
    if (tree) { drawTissue(b.dataset.drill, b.dataset.name, b.dataset.n); return; }
    pane.innerHTML = '<div class="adv-drillmsg">Loading the types in ' + esc(b.dataset.name) + '&hellip;</div>';
    fetch("{% url 'cancer_type_tree' %}").then(function (r) {
      if (!r.ok) { throw new Error(r.status); }
      return r.json();
    }).then(function (d) {
      tree = d;
      if (!pane.hidden) { drawTissue(b.dataset.drill, b.dataset.name, b.dataset.n); }
    }).catch(function () {
      pane.innerHTML = '<div class="adv-drillhead"><button type="button" class="adv-back">&lsaquo; All tissues</button></div>'
        + '<div class="adv-drillmsg">The types could not be loaded. Type a name in the box to find one.</div>';
    });
  }
  function closeTissue() { pane.hidden = true; pane.innerHTML = ''; browse.hidden = false; }
  // The groups box opens with a short slide, so the tissue list visibly moves
  // down rather than jumping. Only when a person opened it, not on page load.
  var grpbox = $('.adv-grpbox', cbody), slideNext = false;
  function slideOpen() {
    var list = $('.adv-grplist', grpbox);
    if (!list || !list.animate) { return; }
    list.style.overflow = 'hidden';
    list.animate([{height: '0px', opacity: 0}, {height: list.scrollHeight + 'px', opacity: 1}],
                 {duration: 280, easing: 'ease-out'}).onfinish = function () { list.style.overflow = ''; };
  }
  if (grpbox) {
    $('summary', grpbox).addEventListener('click', function () { slideNext = !grpbox.open; });
    grpbox.addEventListener('toggle', function () { if (grpbox.open && slideNext) { slideOpen(); } slideNext = false; });
  }
  function flash(el) { el.classList.remove('adv-flash'); void el.offsetWidth; el.classList.add('adv-flash'); }
  cbody.addEventListener('click', function (ev) {
    // A group's name in the closed box's summary picks that group, and opens the box to show it.
    var pick = ev.target.closest('.adv-grpname');
    if (pick) {
      ev.preventDefault(); ev.stopPropagation();
      var box = $('[data-group="' + pick.dataset.pick + '"]', cbody);
      if (!grpbox.open) { grpbox.open = true; slideOpen(); }
      if (box && !box.checked && !box.disabled) { box.checked = true; onTick(box); }
      if (box) { flash(box.closest('label')); }
      return;
    }
    var drill = ev.target.closest('.adv-drill');
    if (drill) { ev.preventDefault(); ev.stopPropagation(); openTissue(drill); return; }
    if (ev.target.closest('.adv-back')) { ev.preventDefault(); closeTissue(); }
  });

  // ---- how many are picked, and one click to drop them all ----
  var ctBar = $('[data-ct-bar]');
  function countPicked() {
    var n = cchips().length;
    ctBar.hidden = !n;
    cIn.placeholder = n ? 'Add a type' : (cIn.dataset.emptyPlaceholder || cIn.placeholder);
    $('[data-ct-count]', ctBar).textContent = n + ' picked';
  }
  $('.adv-ctclear', ctBar).addEventListener('click', function (ev) {
    ev.preventDefault();
    cchips().forEach(function (c) { c.remove(); });
  });
  new MutationObserver(function () { tickTissues(); countPicked(); sync(); }).observe(cbox, {childList: true});

  // ---- pills open their filter; All filters shows every filter at once ----
  function closePops() {
    var open = $$('.adv-pop').some(function (p) { return !p.hidden; });
    $$('.adv-pop').forEach(function (p) { p.hidden = true; });
    $$('.adv-pill').forEach(function (b) { b.classList.remove('is-open'); b.setAttribute('aria-expanded', 'false'); });
    if (open) { sync(); }
  }
  $$('.adv-f').forEach(function (f) {
    var pill = $('.adv-pill', f), pop = $('.adv-pop', f);
    pill.addEventListener('click', function (ev) {
      ev.stopPropagation();
      var open = pop.hidden; closePops();
      if (open) {
        pop.hidden = false; pill.classList.add('is-open'); pill.setAttribute('aria-expanded', 'true');
        if (f.dataset.f === 'cancer') { cIn.focus(); }
      }
    });
    pop.addEventListener('click', function (ev) { ev.stopPropagation(); });
    $('.adv-pdone', f).addEventListener('click', closePops);
    $('.adv-pclear', f).addEventListener('click', function (ev) {
      ev.preventDefault(); clearBody(document.querySelector('[data-body="' + f.dataset.f + '"]'));
    });
  });
  document.addEventListener('click', function (ev) {
    // The autocomplete lists hang off <body>: a pick there is a click inside the filter.
    if (!ev.target.closest('.adv-ov') && !ev.target.closest('.gene-ac-list')) { closePops(); }
  });
  document.addEventListener('keydown', function (ev) { if (ev.key === 'Escape') { closePops(); closeAll(); } });

  var TITLES = {};
  $$('.adv-f').forEach(function (f) { TITLES[f.dataset.f] = $('.adv-pill', f).dataset.title; });
  function openAll() {
    closePops();
    $$('[data-slots]', ov).forEach(function (col) {
      col.innerHTML = '';
      col.dataset.slots.split(' ').forEach(function (k) {
        var h = document.createElement('h3'); h.textContent = TITLES[k]; h.dataset.for = k; col.appendChild(h);
        col.appendChild(document.querySelector('[data-body="' + k + '"]'));
      });
    });
    ov.hidden = false; sync();
    $('.adv-x', ov).focus();
  }
  function closeAll() {
    if (ov.hidden) { return; }
    $$('.adv-f').forEach(function (f) {
      var b = document.querySelector('[data-body="' + f.dataset.f + '"]');
      $('.adv-pop', f).insertBefore(b, $('.adv-pop-foot', f));
    });
    ov.hidden = true; sync();
  }
  $('.adv-allbtn').addEventListener('click', function (ev) { ev.stopPropagation(); openAll(); });
  $('.adv-x', ov).addEventListener('click', closeAll);
  ov.addEventListener('click', function (ev) { if (ev.target === ov) { closeAll(); } });
  $('.adv-clear2', ov).addEventListener('click', function (ev) { ev.preventDefault(); clearAll(); });

  // ---- what is set, in words; the pills say their values ----
  function ticked(name) { return $$('input[name="' + name + '"]:checked').map(function (i) { return i.dataset.label; }); }
  function val(name) { var i = $('input[name="' + name + '"]'); return i ? i.value.trim() : ''; }
  function chipText(c) {
    return c.dataset.text || Array.prototype.filter.call(c.childNodes, function (n) { return n.nodeType === 3; })
      .map(function (n) { return n.textContent; }).join('').trim();
  }
  function short(list) { return list.length ? list[0] + (list.length > 1 ? ' +' + (list.length - 1) : '') : ''; }
  function state() {
    var lo = val('age_min'), hi = val('age_max');
    var age = lo || hi ? 'age ' + (lo && hi ? lo + '–' + hi : lo ? lo + '+' : 'up to ' + hi) : '';
    var species = $('input[name="species"]:checked');
    var build = $('input[name="reference_build"]:checked');
    return {
      cancer: cchips().map(chipText),
      specimen: ticked('specimen_kind').concat(schips().map(function (c) { return 'from ' + c.dataset.text; })),
      disease: ticked('disease_state'),
      glioma: ticked('idh_status').concat(ticked('h3_status'), ticked('codel_1p19q')),
      patient: ticked('sex').concat([age, species && species.value ? species.dataset.label : ''].filter(Boolean), ticked('has_os')),
      seq: ticked('assay_read_type').concat(ticked('assay_analyte'), build && build.value ? [build.dataset.label] : []),
      conf: ticked('confidence')
    };
  }
  function snapshot() {
    var params = new URLSearchParams(new FormData(form));
    var kept = [];
    params.forEach(function (v, k) { if (v.trim()) { kept.push(k + '=' + v.trim()); } });
    return kept.sort().join('&');
  }
  // The form as the results below were searched with; set once the other
  // scripts (gene_autocomplete.html, on DOMContentLoaded) have set up its boxes.
  var searched = null;
  function sync() {
    var s = state(), any = false, words = [];
    $$('.adv-f').forEach(function (f) {
      var pill = $('.adv-pill', f), v = s[f.dataset.f];
      pill.classList.toggle('is-set', v.length > 0);
      pill.innerHTML = (v.length ? esc(pill.dataset.title) + ': <b>' + esc(short(v)) + '</b>' : esc(pill.dataset.title)) + ' <i class="fas fa-caret-down" aria-hidden="true"></i>';
      pill.title = v.join(', ');
      if (v.length) { any = true; words.push(esc(pill.dataset.title) + ' <b>' + esc(v.join(' or ')) + '</b>'); }
    });
    var amps = ticked('classquery').length;
    var genes = $$('.gene-chip').length;
    $('.adv-clear').hidden = !(any || genes || pchips().length || val('metadata_sample_name') || amps < 6 || $$('.adv-chip-x').length);
    $('.adv-amphint').textContent = amps === 6 ? 'All types: click one to leave it out' : amps === 0 ? 'None ticked: all types are searched' : '';
    // Glioma markers only mean something for a CNS/Brain type: offered once
    // one (or the GBM or Glioma group) is chosen, and never hidden while one is set.
    var cns = cchips().some(function (c) {
      return c.dataset.param === 'oncotree' ? (GLIOMA.codes || []).indexOf(c.dataset.value) >= 0
                                            : (GLIOMA.groups || []).indexOf(c.dataset.value) >= 0;
    });
    var showGlioma = !GLIOMA.codes || cns || s.glioma.length > 0;
    var gbody = $('[data-body="glioma"]');
    if (showGlioma && gbody.hidden && !ov.hidden) { flash(gbody); }
    $('.adv-f[data-f="glioma"]').hidden = !showGlioma;
    $$('[data-for="glioma"],[data-body="glioma"]').forEach(function (el) { el.hidden = !showGlioma; });
    var setCount = ['cancer', 'specimen', 'disease', 'glioma', 'patient', 'seq', 'conf']
      .filter(function (k) { return (s[k] || []).length; }).length;
    $('.adv-samphint').textContent = setCount > 1 ? 'A sample must match every filter set'
      : setCount ? '' : 'None set: every sample is searched';
    $('.adv-dlg-sum', ov).innerHTML = words.length ? words.join(' &middot; ') : 'No sample filters set: every sample is searched.';
    // Once results are shown, a change waits for Update search: classification
    // types and filters are often set several at a time, and a search is slow.
    var stale = searched !== null && snapshot() !== searched;
    $('.adv-stale').hidden = !stale;
    $$('.adv-go').forEach(function (b) {
      b.classList.toggle('is-stale', stale);
      b.textContent = stale ? 'Update search' : 'Search';
    });
  }
  form.addEventListener('change', sync);
  form.addEventListener('input', function (ev) { if (ev.target !== pIn && ev.target !== sIn) { sync(); } });
  new MutationObserver(sync).observe($('[data-gene-chips]'), {childList: true});

  function clearBody(b) {
    if (!b) { return; }
    $$('input[type=checkbox]', b).forEach(function (i) { i.checked = false; });
    $$('.adv-seg', b).forEach(function (s) { s.querySelector('input').checked = true; });
    $$('input[type=number],input[type=text]', b).forEach(function (i) { i.value = ''; });
    $$('.cancer-chip,.adv-chip', b).forEach(function (c) { c.remove(); });
    sync();
  }
  function clearAll() {
    $$('.gene-chip,.cancer-chip,.adv-chip').forEach(function (c) { c.remove(); });
    $$('input[type=checkbox]').forEach(function (i) { i.checked = i.name === 'classquery'; });
    $$('.adv-seg').forEach(function (s) { s.querySelector('input').checked = true; });
    $$('input[type=number],input[type=text]').forEach(function (i) { i.value = ''; });
    $('.gene-match').hidden = true;
    sync();
  }
  $('.adv-clear').addEventListener('click', function (ev) { ev.preventDefault(); clearAll(); });

  // Empty boxes stay out of the link: it holds what the search was made with.
  form.addEventListener('submit', function () {
    if (searched !== null) { document.body.classList.add('adv-updating'); }
    closeAll();
    $$('input[name]').forEach(function (i) {
      var empty = (i.type === 'text' || i.type === 'number' || i.type === 'radio' || i.type === 'hidden') && !i.value.trim();
      var oneGene = (i.name === 'gene_match' || i.name === 'gene_scope') && $$('.gene-chip').length < 2;
      if (empty || oneGene) { i.disabled = true; }
    });
  });
  // Back to a page whose fields were disabled on the way out: enable them again.
  window.addEventListener('pageshow', function () {
    document.body.classList.remove('adv-updating');
    $$('input[disabled]').forEach(function (i) { i.disabled = false; });
  });

  tickTissues();
  sync();
  function remember() { if ('searched' in form.dataset) { searched = snapshot(); sync(); } }
  if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', remember); } else { remember(); }
})();
