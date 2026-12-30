'use strict';
/* The one filter bar every list page uses (window.CIFleetFilters).
 *
 * A page describes its list once, as a spec, and keeps one selection object:
 *
 *   spec = {noun: 'jobs',
 *     scopes: [{key, label, test(item)}],          // one of these at a time; the first means "all"
 *     facets: [{key, label, help, value(item),      // value: a string, a list of strings, or null when the facet does not apply
 *               options: [[value, label]],          // optional fixed list; otherwise the values the items carry
 *               only: {scope, text}}],              // optional: the facet only has values in this scope
 *     groups: [[key, label]],                       // optional "Group by" choices; the first means no grouping
 *     search: {label, placeholder, match(item, text)}}
 *   sel = {scope, pick: {facetKey: [values]}, group, text}
 *
 * Rules the bar keeps, so a count can be trusted before it is clicked:
 *   - values picked in one facet are alternatives (any matches); facets, scope and search all have to hold;
 *   - a scope's count applies every facet and the search; an option's count applies the scope, the search
 *     and every other facet, so it is the number of rows the list would show for that option alone;
 *   - the selection is a query string (parse/format), so a filtered list can be linked and reloaded;
 *   - an empty result says which single filter, taken away, would show rows again. */
(() => {
const list = v => Array.isArray(v) ? v : [];
const first = spec => spec.scopes[0].key;

function blank(spec) {
  return {scope: first(spec), pick: Object.fromEntries(spec.facets.map(f => [f.key, []])), group: list(spec.groups)[0]?.[0] || '', text: ''};
}
function parse(query, spec) {
  const p = new URLSearchParams(String(query || '').replace(/^\?/, '')), sel = blank(spec);
  const scope = p.get('state');
  if (spec.scopes.some(s => s.key === scope)) sel.scope = scope;
  for (const f of spec.facets) sel.pick[f.key] = [...new Set(p.getAll(f.key).filter(Boolean))].slice(0, 64);
  const group = p.get('group');
  if (list(spec.groups).some(([k]) => k === group)) sel.group = group;
  sel.text = (p.get('q') || '').slice(0, 256);
  return sel;
}
function format(sel, spec) {
  const p = new URLSearchParams();
  if (sel.scope !== first(spec)) p.set('state', sel.scope);
  for (const f of spec.facets) for (const v of list(sel.pick[f.key])) p.append(f.key, v);
  if (sel.group && sel.group !== list(spec.groups)[0]?.[0]) p.set('group', sel.group);
  if (sel.text) p.set('q', sel.text);
  return p.toString();
}
const href = (base, sel, spec) => { const q = format(sel, spec); return q ? `${base}?${q}` : base; };

function valuesOf(f, item) {
  const v = f.value(item);
  if (v === null || v === undefined || v === '') return [];
  return Array.isArray(v) ? v.map(String) : [String(v)];
}
/* Does the item pass every constraint but `skip` ('scope', 'text' or a facet key)? */
function keep(item, spec, sel, skip = '') {
  if (skip !== 'scope') { const s = spec.scopes.find(x => x.key === sel.scope); if (s && s.test && !s.test(item)) return false; }
  for (const f of spec.facets) {
    const picked = list(sel.pick[f.key]);
    if (f.key === skip || !picked.length) continue;
    if (!valuesOf(f, item).some(v => picked.includes(v))) return false;
  }
  return skip === 'text' || !sel.text || !spec.search || spec.search.match(item, sel.text);
}
const apply = (items, spec, sel) => items.filter(item => keep(item, spec, sel));

/* Everything the bar draws, computed from the items: counts, options, tokens, the empty-result reasons. */
function model(items, spec, sel) {
  const shown = apply(items, spec, sel);
  const scopes = spec.scopes.map(s => ({key: s.key, label: s.label, on: s.key === sel.scope,
    count: items.filter(item => keep(item, spec, {...sel, scope: s.key})).length}));
  const facets = spec.facets.map(f => {
    const picked = list(sel.pick[f.key]), pool = items.filter(item => keep(item, spec, sel, f.key)), counts = new Map();
    for (const item of pool) for (const v of valuesOf(f, item)) counts.set(v, (counts.get(v) || 0) + 1);
    let options;
    if (f.options) options = f.options.map(([value, label]) => ({value, label}));
    else {
      const seen = new Set(picked);
      for (const item of items) for (const v of valuesOf(f, item)) seen.add(v);
      options = [...seen].map(value => ({value, label: value}));
    }
    options = options.map(o => ({...o, count: counts.get(o.value) || 0, on: picked.includes(o.value)}));
    if (!f.options) options.sort((a, b) => b.count - a.count || a.label.localeCompare(b.label));
    return {key: f.key, label: f.label, help: f.help || '', picked, options};
  });
  const tokens = [];
  for (const f of facets) for (const v of f.picked) tokens.push({key: f.key, value: v, label: `${f.label}: ${shortLabel(f.options.find(o => o.value === v)?.label || v)}`});
  if (sel.text) tokens.push({key: 'text', value: '', label: `Search: ${sel.text}`});
  const active = tokens.length > 0 || sel.scope !== first(spec);
  const reasons = [];
  if (!shown.length && active) {
    for (const f of spec.facets) {
      if (f.only && list(sel.pick[f.key]).length && sel.scope !== f.only.scope && sel.scope !== first(spec)) reasons.push({text: f.only.text});
    }
    const without = (skip, label, key, value = '') => { const n = items.filter(item => keep(item, spec, sel, skip)).length; if (n) reasons.push({text: `Without ${label}, ${n} ${plural(n, spec.noun)} ${n === 1 ? 'matches' : 'match'}.`, key, value, label}); };
    if (sel.scope !== first(spec)) without('scope', `the ${spec.scopes.find(s => s.key === sel.scope)?.label} state`, 'scope');
    for (const f of facets) if (f.picked.length) without(f.key, `the ${f.label} filter`, f.key);
    if (sel.text) without('text', 'the search', 'text');
  }
  return {shown, total: items.length, scopes, facets, tokens, active, reasons};
}
const shortLabel = label => String(label).split(':')[0];
const plural = (n, noun = 'rows') => n === 1 ? noun.replace(/s$/, '') : noun;

/* The bar. ui = {open: the facet whose menu is open, or ''}. */
function render(esc, spec, sel, m, ui = {}) {
  const scopes = `<div class="seg fseg" role="group" aria-label="State">${m.scopes.map(s =>
    `<button type="button" data-act="filter-scope" data-v="${esc(s.key)}" aria-pressed="${s.on}">${esc(s.label)} <span class="mono">${esc(s.count)}</span></button>`).join('')}</div>`;
  const groups = list(spec.groups).length ? `<span class="fgroup"><span class="lbl">Group by</span><div class="seg fseg" role="group" aria-label="Group by">${spec.groups.map(([k, label]) =>
    `<button type="button" data-act="filter-group" data-v="${esc(k)}" aria-pressed="${k === sel.group}">${esc(label)}</button>`).join('')}</div></span>` : '';
  const facets = m.facets.map(f => {
    const open = ui.open === f.key;
    const menu = open ? `<div class="fmenu" role="group" aria-label="${esc(f.label)}">${f.help ? `<p class="fhelp">${esc(f.help)}</p>` : ''}${f.options.length ? f.options.map(o =>
      `<button type="button" class="fopt${o.count || o.on ? '' : ' none'}" data-act="filter-pick" data-k="${esc(f.key)}" data-v="${esc(o.value)}" aria-pressed="${o.on}"><span class="fbox" aria-hidden="true">${o.on ? '✓' : ''}</span><span class="fol">${esc(o.label)}</span><span class="mono">${esc(o.count)}</span></button>`).join('')
      : '<p class="fhelp">Nothing to choose from right now.</p>'}</div>` : '';
    return `<div class="ffacet"><button type="button" class="fchip${f.picked.length ? ' on' : ''}" data-act="filter-open" data-v="${esc(f.key)}" aria-expanded="${open}">${esc(f.label)}${f.picked.length ? ` <span class="mono fn">${f.picked.length}</span>` : ''}<span class="fcaret" aria-hidden="true">▾</span></button>${menu}</div>`;
  }).join('');
  const search = spec.search ? `<input class="fsearch" id="filter-search" type="search" value="${esc(sel.text)}" placeholder="${esc(spec.search.placeholder || 'Search')}" aria-label="${esc(spec.search.label || 'Search')}" autocomplete="off" spellcheck="false" maxlength="256">` : '';
  const tokens = m.tokens.map(t => `<span class="ftok">${esc(t.label)}<button type="button" data-act="filter-remove" data-k="${esc(t.key)}" data-v="${esc(t.value)}" aria-label="Remove ${esc(t.label)}">×</button></span>`).join('');
  const sum = `<div class="frow fsum" role="status"><span>Showing <strong class="mono">${m.shown.length}</strong> of <span class="mono">${m.total}</span> ${esc(spec.noun || '')}</span>${tokens}${m.active ? '<button type="button" class="flink" data-act="filter-clear">Clear all</button>' : ''}</div>`;
  const back = ui.open ? '<button type="button" class="fback" data-act="filter-open" data-v="" aria-label="Close the filter menu"></button>' : '';
  return `<div class="fbar">${back}<div class="frow">${scopes}<span class="fspace"></span>${groups}</div><div class="frow">${facets}${search}</div>${sum}</div>`;
}
/* The empty result, in place of the list: why nothing matches and the one click that fixes it. */
function emptyState(esc, spec, m, fallback) {
  if (!m.active || m.shown.length) return `<p class="fempty">${esc(fallback)}</p>`;
  const rows = m.reasons.map(r => `<li>${esc(r.text)}${r.key ? ` <button type="button" class="flink" data-act="filter-drop" data-k="${esc(r.key)}">Remove ${esc(r.label.replace(/^the /, ''))}</button>` : ''}</li>`).join('');
  return `<div class="fempty"><strong>No ${esc(spec.noun || 'rows')} match all of these at once.</strong>${rows ? `<ul>${rows}</ul>` : ''}<button type="button" class="btn sm" data-act="filter-clear">Clear all filters</button></div>`;
}

/* One click on the bar. Returns true when it changed the selection or the open menu. */
const ACTS = ['filter-scope', 'filter-group', 'filter-open', 'filter-pick', 'filter-remove', 'filter-drop', 'filter-clear'];
/* A re-render leaves a text box's typed value alone; after a click that changed the search, set it. */
function syncSearch(sel) {
  const box = globalThis.document?.getElementById?.('filter-search');
  if (box && box !== globalThis.document.activeElement && box.value !== (sel.text || '')) box.value = sel.text || '';
}
function handle(name, data, spec, sel, ui) {
  const drop = (key, value) => {
    if (key === 'scope') sel.scope = first(spec);
    else if (key === 'text') sel.text = '';
    else if (sel.pick[key]) sel.pick[key] = value === undefined ? [] : sel.pick[key].filter(v => v !== value);
  };
  switch (name) {
    case 'filter-scope': if (spec.scopes.some(s => s.key === data.v)) sel.scope = data.v; ui.open = ''; return true;
    case 'filter-group': if (list(spec.groups).some(([k]) => k === data.v)) sel.group = data.v; ui.open = ''; return true;
    case 'filter-open': ui.open = ui.open === data.v ? '' : (data.v || ''); return true;
    case 'filter-pick': {
      const picked = sel.pick[data.k];
      if (!picked) return false;
      sel.pick[data.k] = picked.includes(data.v) ? picked.filter(v => v !== data.v) : [...picked, data.v];
      return true;
    }
    case 'filter-remove': drop(data.k, data.k === 'text' ? '' : data.v); return true;
    case 'filter-drop': drop(data.k); ui.open = ''; return true;
    case 'filter-clear': { const group = sel.group; Object.assign(sel, blank(spec), {group}); ui.open = ''; return true; }
    default: return false;
  }
}

/* Escape closes an open menu, as its backdrop does. */
globalThis.document?.addEventListener?.('keydown', e => { if (e.key === 'Escape') globalThis.document.querySelector('.fback')?.click(); });
window.CIFleetFilters = {syncSearch, blank, parse, format, href, keep, apply, model, render, emptyState, handle, ACTS};
})();
