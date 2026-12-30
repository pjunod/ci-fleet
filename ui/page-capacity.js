'use strict';
/* Capacity destination (docs/web/DESIGN.md; renderings S7,S7b in docs/web/renderings/png; styles in page-<dest>.css).
 *
 * Page-module contract (see app.js renderRoute):
 *   window.CIFleetPages.capacity = {
 *     render(route, h) -> HTML string, or null to show only the destination header
 *                         (route.dest, route.sub, route.id, route.legacyHash plus the
 *                         fields parseLegacy reads from it, such as route.name),
 *     act:    {name: (el, h, event) => void}  // handles data-act="name" clicks
 *     input / change / submit: (event, h) => true when handled,
 *     onRoute?(route, h)                    // after navigation: start polls, reset state
 *   };
 * h is the shared helper object app.js builds (esc, dur, fmtStamp, num, has, snap(),
 * d(), state, shell: {seg, header, chip}, sheet(spec) [the review sheet], post,
 * getJSON, renderRoute, and the existing controllers: ops, recovery, supervisor,
 * capacity, overflow, artifacts, lane, coordination, scheduler, catalog, failures,
 * shellPage(route): the shell-owned Settings › Sources and Appearance pages).
 *
 * Capacity answers "how much each pool and host has left". Sub-views: Pools (and one
 * page per pool), Matrix (pool x host, then 24 h utilisation), Overflow (the AWS
 * scaler, its VMs and spend; read-only: the console never launches, ends or re-enables
 * overflow), Firecracker (the Dispatcher, its slots and placement requests), Planner
 * (independent host coverage, candidate changes, owned plans and their versions).
 * Every mutation opens the review sheet. */
(() => {
const L = v => Array.isArray(v) ? v : [];
const known = v => typeof v === 'number' && Number.isFinite(v);
const enc = encodeURIComponent;
const plural = (n, w, ws = w + 's') => `${n} ${n === 1 ? w : ws}`;
/* Durations as the renderings write them: "38 min", "2 h 5 min", "11 s". */
function span(s) {
  if (!known(s)) return '–';
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min`;
  if (s < 86400) { const m = Math.floor(s % 3600 / 60); return `${Math.floor(s / 3600)} h${m ? ` ${m} min` : ''}`; }
  return `${Math.floor(s / 86400)} d ${Math.floor(s % 86400 / 3600)} h`;
}
const pct = v => Math.max(0, Math.min(100, v));
/* Glyphs (DESIGN.md §5): shape first, tone second. */
const G = {
  ok: '<span class="cg-blue" aria-hidden="true">●</span>', idle: '<span class="cg-blue" aria-hidden="true">○</span>',
  pend: '<span class="dr" aria-hidden="true"></span>', need: '<span class="cg-orange" aria-hidden="true">◆</span>',
  warn: '<span class="cg-orange" aria-hidden="true">△</span>', pause: '<span class="cg-grey" aria-hidden="true">‖</span>',
  check: '<span class="cg-blue" aria-hidden="true">✓</span>', none: '<span class="cg-grey" aria-hidden="true">–</span>',
  fail: '<span class="cg-orange" aria-hidden="true">×</span>',
};
const bar = (share, tone = 'blue', width = 56, height = 8) =>
  `<span class="cap-bar" style="width:${typeof width === 'number' ? width + 'px' : width};height:${height}px" aria-hidden="true"><span class="${tone}" style="width:${pct(share * 100).toFixed(1)}%"></span></span>`;
const hostHref = name => '#fleet/host/' + enc(name);
const hostOf = r => r.alias || r.host || '';
const runnerHref = r => hostOf(r) ? `#fleet/host/${enc(hostOf(r))}/runner/${enc(r.name)}` : '#fleet/runners';
const poolHref = name => '#capacity/pools/' + enc(name);
const modeWord = mode => mode === 'guarded' ? 'guarded' : mode === 'paused' ? 'paused' : mode ? 'observe only' : 'unknown';

/* Page-local state: survives re-renders, reset on navigation where it should be. */
const ui = {filter: 'all', pick: '', cell: null, hour: null, vms: 'live', editor: null, fcHost: '', fcUnknown: null, placeJob: '', placeHost: ''};

/* ------------------------------ model ------------------------------ */
function runnersBy(snap) { return new Map(L(snap?.runners).map(r => [r.name, r])); }
function runnerWord(r) {
  if (r.online !== true) return r.expected_offline ? ['pause', 'parked'] : r.paused ? ['pause', 'drained'] : ['need', 'offline'];
  if (r.paused) return ['pend', Number(r.busy) > 0 ? 'drain requested · busy' : 'drain requested'];
  return Number(r.busy) > 0 ? ['ok', 'busy'] : ['idle', 'idle'];
}
function poolModel(p, by, att) {
  const rs = L(p.runners).map(n => by.get(n)).filter(Boolean);
  const hosts = [...new Set(rs.map(hostOf).filter(Boolean))];
  const onHosts = [...new Set(rs.filter(r => r.online === true).map(hostOf).filter(Boolean))];
  const reg = Number(p.registered) || 0, on = Number(p.online) || 0, busy = Number(p.busy) || 0, waiting = Number(p.waiting) || 0;
  const free = p.free === null || p.free === undefined || p.free === '' ? null : Number(p.free);
  const offline = reg > 0 && on === 0;
  const glyph = (offline && waiting) || (!reg && waiting) ? 'need' : offline ? 'warn' : busy > 0 ? 'ok' : 'idle';
  const usedBy = [...new Set(L(p.used_by).map(u => u.replace(/\s\([^()]*\)$/, '')))];
  const incident = L(att?.items).find(i => i.pool === p.name && i.target?.route === 'incident');
  return {p, name: p.name, rs, hosts, onHosts, reg, on, busy, free, waiting, offline, glyph, usedBy, incident,
    unused: p.requested === false && !waiting, wait: p.stats?.wait || {}, busyPct: p.stats?.busy_pct};
}
/* "waiting first": demand that cannot start, then demand, then full pools, then the rest. */
function rank(m) { return m.waiting && m.free === 0 ? 0 : m.waiting ? 1 : m.free === 0 ? 2 : m.free === 1 ? 3 : 4; }
function pools(h) {
  const snap = h.snap(), by = runnersBy(snap), att = h.state.attention;
  return L(snap?.pools).map(p => poolModel(p, by, att))
    .sort((a, b) => rank(a) - rank(b) || b.waiting - a.waiting || (Number(b.p.oldest_wait) || 0) - (Number(a.p.oldest_wait) || 0) || a.name.localeCompare(b.name));
}
/* One sentence for a pool's state, worded with the Jobs vocabulary (DESIGN.md §2.3). */
function poolSentence(m) {
  if (!m.reg && m.waiting) return ['need', 'Unsatisfiable: no registered runner has these labels'];
  if (m.offline) return [m.waiting ? 'need' : 'warn', m.hosts.length === 1 ? 'hangs on one host, and it is offline' : `offline on all ${m.hosts.length} hosts`];
  if (m.free === 0 && m.waiting) return ['warn', `under pressure: every slot busy, ${plural(m.waiting, 'job')} waiting`];
  if (m.onHosts.length === 1) return ['idle', `hangs on one host (${m.onHosts[0]})`];
  return [m.busy ? 'ok' : 'idle', `${plural(m.onHosts.length, 'host')} online · ${m.free ?? '–'} free`];
}
function recovers(m, h) {
  const sup = h.supervisor?.state?.data;
  if (!sup) return 'unknown: recovery policy not read yet';
  const guarded = window.CIFleetRecovery ? window.CIFleetRecovery.runners(sup, h.capacity?.state?.inventory, h.snap()) : [];
  const names = new Set(m.rs.map(r => r.name));
  const covered = guarded.filter(g => g.allowlisted && names.has(g.registrationName));
  const mode = sup.policy?.mode;
  if (covered.length && mode === 'guarded') return `yes, guarded recovery covers ${plural(covered.length, 'runner')}`;
  if (covered.length) return `no, ${modeWord(mode)}`;
  return 'no, not covered by guarded recovery';
}
/* Overflow pools that carry a label set (a pool carries a set when its labels cover it, or equal it when exact). */
function overflowFor(m, o) {
  const want = L(m.p.labels).filter(l => l !== 'self-hosted');
  return L(o?.pools).filter(op => op.exact ? JSON.stringify([...L(op.labels)].sort()) === JSON.stringify([...want].sort()) : want.length && want.every(l => L(op.labels).includes(l)));
}
const collectorNow = st => st?.data && known(st.data.now) && known(st.receivedAt) ? st.data.now + Math.max(0, Date.now() / 1000 - st.receivedAt) : Date.now() / 1000;
/* What the scaler is doing, in one word and glyph. Off is stated plainly: no status means no launches. */
function scalerState(st) {
  const d = st?.data;
  if (!d) return {glyph: 'none', word: st?.error ? 'unknown' : 'reading…', off: false, detail: st?.error || ''};
  if (d.state === 'missing') return {glyph: 'pause', word: 'off', off: true, detail: d.reason || 'no status from the scaler'};
  if (d.state === 'invalid') return {glyph: 'warn', word: 'unreadable', off: false, detail: d.reason};
  if (d.state === 'stale') return {glyph: 'warn', word: 'stale', off: false, detail: d.reason};
  if (d.paused) return {glyph: 'pause', word: 'launches paused', off: true, detail: 'launches are paused by a drain'};
  return {glyph: 'ok', word: 'running', off: false, detail: ''};
}
/* Keep a controller's evidence current while a page that shows it is open (the 1 s tick re-renders). */
function refresh(ctrl, maxAge) {
  const s = ctrl?.state;
  if (!s || s.loading) return;
  const at = s.receivedAt ? s.receivedAt * 1000 : s.at;
  if (!at || Date.now() - at > maxAge * 1000) { s.at = Date.now(); ctrl.poll(); }
}

/* ------------------------------ frame ------------------------------ */
function frame(h, sub, line, body) {
  return `<div class="cap">${h.shell.header({dest: 'capacity', sub, title: 'Capacity', line})}${body}</div>`;
}
const lbl = (text, right = '') => `<div class="cap-lbl"><span class="lbl">${text}</span>${right}</div>`;
const facts = rows => `<div class="cap-facts">${rows.filter(Boolean).map(([k, v]) => `<span class="k">${k}</span><span class="v">${v}</span>`).join('')}</div>`;
const empty = (h, text) => `<p class="cap-empty">${h.esc(text)}</p>`;

/* ------------------------------ Pools ------------------------------ */
function headLine(h, all) {
  const {esc} = h, snap = h.snap();
  if (!snap) return h.state.error ? '<span class="cg-orange">△ fleet view unavailable</span>' : 'Reading the fleet…';
  const age = (Number(snap.age) || 0) + (h.state.fetchedAt ? (Date.now() - h.state.fetchedAt) / 1000 : 0);
  const silent = L(h.state.attention?.sources?.silent);
  const shown = all.filter(m => !m.unused);
  return [`Evidence committed ${esc(span(age))} ago`, ...silent.map(s => `<span class="cap-o">${esc(s)} stale</span>`),
    `<span class="mono">${shown.length}</span> pools`, `<span class="mono">${shown.filter(m => m.waiting).length}</span> with waiting jobs`,
    `<span class="mono">${shown.filter(m => m.offline).length}</span> offline`].join(' · ');
}
function poolRow(h, m, selected) {
  const {esc} = h;
  const atCap = m.free === 0 && m.waiting > 0;
  const share = atCap ? 1 : m.on ? m.busy / m.on : 0;
  const nameHtml = esc(m.name).replace(/-(?=[^-]+$)/, '-<wbr>');
  /* Offline on a host whose agent is silent: the console cannot tell offline from unobserved. */
  const silent = new Set(L(h.state.attention?.sources?.silent));
  const unseen = m.offline && m.hosts.length > 0 && m.hosts.every(x => silent.has(x));
  const online = unseen ? '<span class="cap-o">not observed</span>' : esc(m.on);
  const wait = m.waiting ? `${m.waiting} (${span(m.p.oldest_wait)})` : '0';
  const hostWord = m.onHosts.length && m.onHosts.length < m.hosts.length ? `${plural(m.onHosts.length, 'host')} online` : plural(m.hosts.length, 'host');
  return `<tr data-act="cap-pick" data-pool="${esc(m.name)}" data-key="cp-${esc(m.name)}"${selected ? ' class="on" aria-selected="true"' : ''}>
    <td class="c-pool"><span class="cap-gl">${G[m.glyph]}</span><a class="mono" href="${esc(poolHref(m.name))}">${nameHtml}</a></td>
    <td class="dim2">${esc(m.usedBy.join(', ') || (m.unused ? 'no job asks for it' : 'none in 24 h'))}</td>
    <td class="r mono">${esc(m.reg)}</td><td class="r mono">${online}</td>
    <td class="r mono">${unseen ? '–' : esc(m.busy)}</td><td class="r mono">${unseen ? '–' : esc(m.free ?? '–')}</td>
    <td class="mid">${bar(share, atCap ? 'orange' : 'blue')}</td>
    <td class="mono nw${m.waiting && m.offline ? ' cap-o' : ''}">${esc(wait)}</td>
    <td class="mono dim2">${known(m.wait.p50) && m.wait.n ? `${esc(Math.round(m.wait.p50 / 60))} / ${esc(Math.round(m.wait.p95 / 60))} min` : '–'}</td>
    <td class="r mono">${known(m.busyPct) ? esc(m.busyPct) + '%' : '–'}</td>
    <td class="dim2">${esc(hostWord)}</td></tr>`;
}
function overflowSummary(h) {
  const {esc} = h, st = h.overflow?.state, d = st?.data, sc = scalerState(st);
  const rows = [];
  if (d && d.generated_at) {
    for (const op of L(d.pools)) rows.push(`<div class="cap-kv"><span>${esc(op.name)} pool</span><span>${d.live && known(op.live_vms) ? `<span class="mono">${esc(op.live_vms)}</span> of <span class="mono">${esc(op.max_vms)}</span> VMs` : `unknown of <span class="mono">${esc(op.max_vms)}</span> VMs`}</span></div>`);
    const sp = d.spend || {};
    if (known(sp.vm_hours) && known(sp.ceiling)) rows.push(`<div class="cap-kv"><span>VM-hours this month</span><span><span class="mono">${esc(sp.vm_hours.toFixed(1))}</span> of <span class="mono">${esc(sp.ceiling)}</span></span></div><div class="cap-kvbar">${bar(sp.ceiling > 0 ? sp.vm_hours / sp.ceiling : 0, 'blue', '100%', 6)}</div>`);
  }
  rows.push(`<div class="cap-kv last"><span>Scaler</span><span>${G[sc.glyph]} ${esc(sc.word)}</span></div>`);
  const off = sc.off ? `<p class="cap-note">AWS overflow is off: ${esc(sc.detail)}. Nothing launches and no AWS cost accrues.</p>` : '';
  return `<div class="cap-sidehead"><span class="lbl">AWS overflow</span><a href="#capacity/overflow">Overflow</a></div>${off}<div class="cap-kvs">${rows.join('')}</div>`;
}
function selectedPanel(h, m) {
  const {esc} = h;
  if (!m) return `<div class="cap-side"><div class="lbl">Selected pool</div><p class="dim2">Select a pool.</p>${overflowSummary(h)}</div>`;
  const [glyph, text] = poolSentence(m);
  const tone = glyph === 'need' || glyph === 'warn' ? 'cap-o' : 'dim2';
  const reg = m.rs.length ? m.rs.map(r => `<a class="mono" href="${esc(runnerHref(r))}">${esc(r.name)}</a>${hostOf(r) ? ` on <a class="mono" href="${esc(hostHref(hostOf(r)))}">${esc(hostOf(r))}</a>` : ''}`).join(', ') : 'none';
  const sel = L(h.capacity?.state?.data?.items).find(v => sameLabels(v.labels, m.p.labels));
  return `<div class="cap-side"><div class="lbl">Selected pool</div><div class="cap-ptitle mono">${esc(m.name)}</div>
    <div class="${tone} cap-psent">${G[glyph]} ${esc(text)}</div>
    ${facts([['Registered', `<span class="mono">${esc(m.reg)}</span> · ${reg}`], ['Online', `<span class="mono">${esc(m.on)}</span>`],
      ['Waiting', m.waiting ? `<a href="#jobs/waiting">${esc(plural(m.waiting, 'job'))}</a>, oldest ${esc(span(m.p.oldest_wait))}` : '<span class="mono">0</span>'],
      ['Recovers alone', esc(recovers(m, h))]])}
    <div class="cap-btns">${m.incident ? `<a class="btn" href="#now/incident/${esc(m.incident.id)}">Open incident</a>` : ''}<button type="button" class="btn" data-act="cap-compare" data-key="${esc(sel?.selector_key || '')}">Compare a capacity change</button></div>
    <a class="cap-open" href="${esc(poolHref(m.name))}">Open pool</a>
    ${overflowSummary(h)}</div>`;
}
function unusedNote(h, list) {
  const {esc} = h;
  return list.map(m => `<div class="cap-foot">${G.warn} Unused label <span class="mono">${esc(L(m.p.labels).filter(l => l !== 'self-hosted').join(', ') || m.name)}</span> is registered on ${m.rs.length === 1 ? 'runner' : 'runners'} ${m.rs.map(r => `<a class="mono" href="${esc(runnerHref(r))}">${esc(r.name)}</a>`).join(', ') || 'none'} only; no job asks for it. <a href="#fleet/drift">Fleet › Drift</a></div>`).join('');
}
function poolsPage(route, h) {
  const {esc} = h, all = pools(h), snap = h.snap();
  if (route.pool) return poolPage(route, h, all);
  if (!snap) return frame(h, 'pools', headLine(h, all), empty(h, 'Fleet view unavailable; pools return when the collector answers.'));
  const shown = all.filter(m => !m.unused), unused = all.filter(m => m.unused);
  const sets = {all: shown, waiting: shown.filter(m => m.waiting), offline: shown.filter(m => m.offline), unused};
  const rows = sets[ui.filter] || shown;
  const sel = all.find(m => m.name === ui.pick) || rows[0] || shown[0];
  const chip = (key, text) => `<button type="button" class="chip cap-fchip" data-act="cap-filter" data-f="${key}" aria-pressed="${ui.filter === key}">${text} ${sets[key].length}</button>`;
  const head = '<thead><tr><th class="c-pool">Pool</th><th>Used by</th><th class="r">Reg.</th><th class="r">Online</th><th class="r">Busy</th><th class="r">Free</th><th>Capacity</th><th>Waiting<br>(oldest)</th><th>Wait 24 h<br>p50/p95</th><th class="r">Busy<br>% 24 h</th><th>Hosts</th></tr></thead>';
  const left = `<div class="cap-main"><div class="cap-filters">${chip('all', 'All')}${chip('waiting', 'Waiting')}${chip('offline', 'Offline')}${chip('unused', 'Unused labels')}<span class="cap-sort">sort: waiting first</span></div>
    ${rows.length ? `<table class="cap-t cap-pools">${head}<tbody>${rows.map(m => poolRow(h, m, m === sel)).join('')}</tbody></table>` : empty(h, 'No pool in this filter.')}
    ${ui.filter === 'unused' ? '' : unusedNote(h, unused)}<p class="cap-fine">Pool capacities overlap when a runner matches several label sets.</p></div>`;
  return frame(h, 'pools', headLine(h, all), `<div class="cap-split">${left}${selectedPanel(h, sel)}</div>`);
}

/* ------------------------------ Pool page ------------------------------ */
const sameLabels = (a, b) => JSON.stringify([...L(a)].sort()) === JSON.stringify([...L(b)].sort());
function heatRow(h, m, slots, nowHour) {
  const {esc} = h, by = new Map(L(m.p.stats?.hours).map(x => [Number(x.hour), x]));
  const peak = L(m.p.stats?.hours).filter(x => slots.includes(Number(x.hour)) && known(x.busy)).reduce((b, x) => !b || x.busy > b.busy ? x : b, null);
  const cells = slots.map(t => {
    const x = by.get(t), level = known(x?.busy) ? Math.min(4, Math.floor(x.busy * 5 + 1e-9)) : -1;
    const label = `${m.name} · ${h.fmtStamp(t)} · ${known(x?.busy) ? Math.round(x.busy * 100) + '% busy' : 'no data'}${known(x?.max_wait) ? ` · longest wait ${span(x.max_wait)}` : ''}${x ? ` · ${x.waiting ?? 'unknown'} waiting` : ''}`;
    return `<td><button type="button" class="cap-hc h${level}${t === nowHour ? ' now' : ''}${Number(x?.max_wait) > 300 ? ' waited' : ''}" data-act="cap-hour" data-pool="${esc(m.name)}" data-hour="${t}" title="${esc(label)}" aria-label="${esc(label)}" aria-pressed="${ui.hour?.pool === m.name && ui.hour?.t === t}"></button></td>`;
  }).join('');
  return `<tr data-key="heat-${esc(m.name)}"><th scope="row" class="mono">${esc(m.name)}<small>${esc(m.p.online_slots ?? m.on)} online slots now</small></th>${cells}<td class="mono dim2">${peak ? esc(`${Math.round(peak.busy * 100)}% · ${String(new Date(peak.hour * 1000).getHours()).padStart(2, '0')}:00`) : '–'}</td></tr>`;
}
function heatTable(h, list) {
  const {esc} = h, snap = h.snap();
  const nowHour = Math.floor((Number(snap?.generated) || Date.now() / 1000) / 3600) * 3600;
  const slots = Array.from({length: 24}, (_, i) => nowHour - (23 - i) * 3600);
  const reading = ui.hour && list.find(m => m.name === ui.hour.pool);
  const x = reading && L(reading.p.stats?.hours).find(v => Number(v.hour) === ui.hour.t);
  return `<div class="cap-legend"><span class="mono">0%</span>${[0, 1, 2, 3, 4].map(i => `<i class="cap-hc h${i}"></i>`).join('')}<span class="mono">100% busy</span><span><i class="cap-hc h-1 waited"></i> waited over 5 min</span><span><i class="cap-hc h-1"></i> no data</span><span>local time</span></div>
    ${reading ? `<p class="cap-reading" role="status"><span class="mono">${esc(reading.name)}</span> · ${esc(h.fmtStamp(ui.hour.t))} · ${x ? `${known(x.busy) ? Math.round(x.busy * 100) + '% busy' : 'busy share unknown'} · longest wait ${esc(span(x.max_wait))} · ${esc(x.waiting ?? 'unknown')} waiting` : 'no data'}</p>` : ''}
    <div class="cap-scroll"><table class="cap-heat"><thead><tr><th>Pool</th>${slots.map(t => `<th title="${esc(h.fmtStamp(t))}">${String(new Date(t * 1000).getHours()).padStart(2, '0')}</th>`).join('')}<th>Peak</th></tr></thead><tbody>${list.map(m => heatRow(h, m, slots, nowHour)).join('')}</tbody></table></div>`;
}
function poolPage(route, h, all) {
  const {esc} = h, m = all.find(v => v.name === route.pool);
  const back = '<a class="cap-back" href="#capacity">← Pools</a>';
  if (!h.snap()) return frame(h, 'pools', back, empty(h, 'Fleet view unavailable.'));
  if (!m) return frame(h, 'pools', back, empty(h, `No pool named ${route.pool} is in the fleet view.`));
  const [glyph, text] = poolSentence(m), o = h.overflow?.state?.data;
  const ovf = overflowFor(m, o);
  const cap = h.capacity?.state, selectors = L(cap?.data?.items).filter(v => sameLabels(v.labels, m.p.labels));
  const keys = new Set(selectors.map(v => v.selector_key)), plans = L(cap?.plans).filter(p => keys.has(p.selector_key));
  const runners = m.rs.map(r => { const [g, w] = runnerWord(r); return `<tr><td><a class="mono" href="${esc(runnerHref(r))}">${esc(r.name)}</a></td><td>${hostOf(r) ? `<a class="mono" href="${esc(hostHref(hostOf(r)))}">${esc(hostOf(r))}</a>` : '–'}</td><td>${G[g]} ${esc(w)}</td><td class="mono dim2">${esc(L(r.labels).join(', '))}</td></tr>`; }).join('');
  const out = L(m.p.out).map(x => `<li><span class="mono">${esc(x.runner)}</span> on <span class="mono">${esc(x.where || '–')}</span>: ${esc(x.state)}${x.by ? ` by ${esc(x.by)}` : ''}${x.known ? ` · ${esc(x.known)}` : ''}</li>`).join('');
  const w = m.wait;
  const body = `<div class="cap-page">
    <div class="cap-ehead"><div class="cap-etitle mono">${G[m.glyph]} ${esc(m.name)}</div><div class="${glyph === 'need' || glyph === 'warn' ? 'cap-o' : 'dim2'}">${esc(text)}</div>
      <div class="cap-btns">${m.incident ? `<a class="btn" href="#now/incident/${esc(m.incident.id)}">Open incident</a>` : ''}<button type="button" class="btn" data-act="cap-compare" data-key="${esc(selectors[0]?.selector_key || '')}">Compare a capacity change</button></div></div>
    <div class="cap-cols"><section>${lbl('Supply and demand')}${facts([
      ['Labels', `<span class="cap-lchip">${esc(L(m.p.labels).join(', '))}</span>`],
      ['Used by', esc(m.usedBy.join(', ') || 'no job in 24 h')], ['Repositories', esc(L(m.p.repos).join(', ') || '–')],
      ['Registered', `<span class="mono">${esc(m.reg)}</span> · online <span class="mono">${esc(m.on)}</span> · busy <span class="mono">${esc(m.busy)}</span> · free <span class="mono">${esc(m.free ?? '–')}</span>`],
      ['Waiting', m.waiting ? `<a href="#jobs/waiting">${esc(plural(m.waiting, 'job'))}</a>, oldest ${esc(span(m.p.oldest_wait))}` : '0'],
      ['Wait, 24 h', w.n ? `p50 ${esc(span(w.p50))} · p95 ${esc(span(w.p95))} · ${esc(w.n)} jobs` : '–'],
      ['Busy, 24 h', known(m.busyPct) ? esc(m.busyPct) + '%' : '–'],
      ['Next schedule', m.p.next_schedule ? esc(h.fmtStamp(m.p.next_schedule)) : '–'],
      ['Recovers alone', esc(recovers(m, h))],
      ['AWS overflow', ovf.length ? ovf.map(op => `<a href="#capacity/overflow">${esc(op.name)}</a> · ${o?.live && known(op.live_vms) ? `${esc(op.live_vms)} of ${esc(op.max_vms)} VMs` : 'state unknown'}`).join(', ') + (scalerState(h.overflow.state).off ? ' · overflow is off' : '') : 'no overflow pool carries these labels'],
    ])}${out ? `<div class="cap-sub">Out of service</div><ul class="cap-list">${out}</ul>` : ''}</section>
    <section>${lbl('Runners', `<span class="dim2">${esc(plural(m.hosts.length, 'host'))}</span>`)}${runners ? `<table class="cap-t"><thead><tr><th>Runner</th><th>Host</th><th>State</th><th>Labels</th></tr></thead><tbody>${runners}</tbody></table>` : empty(h, 'No registered runner.')}</section></div>
    <section>${lbl('Utilisation, 24 h', '<a href="#capacity/utilisation">All pools</a>')}${heatTable(h, [m])}</section>
    <section>${lbl('Evidence', '<a href="#capacity/planner">Planner</a>')}${cap?.data ? (selectors.length ? `<table class="cap-t"><thead><tr><th>Repository</th><th>Suggested work</th><th>Open questions</th><th></th></tr></thead><tbody>${selectors.map(v => `<tr><td class="mono">${esc(v.repo)}</td><td>${esc(v.recommendation ? (window.CIFleetCapacity.CATEGORY[v.recommendation.category] || v.recommendation.category) + (v.recommendation.next_step ? ': ' + v.recommendation.next_step : '') : 'none recorded')}</td><td class="dim2">${esc(L(v.gaps).map(window.CIFleetCapacity.gapText).join(' · ') || 'none')}</td><td class="nw"><a href="#capacity/pool/${esc(v.selector_key)}">Evidence</a> · <button type="button" class="cap-link" data-act="capacity-draft" data-key="${esc(v.selector_key)}"${cap.pending ? ' disabled' : ''}>Save as plan</button></td></tr>`).join('')}</tbody></table>` : empty(h, 'No capacity evidence recorded for this label set.')) : empty(h, cap?.error || 'Reading capacity evidence…')}</section>
    <section>${lbl('Plans')}${plans.length ? plans.map(p => planLine(h, p)).join('') : empty(h, 'No owner has recorded a plan for this pool.')}</section>
    <p class="cap-fine">The Journal holds every action on this pool's runners. <a href="#journal">Journal</a></p></div>`;
  return frame(h, 'pools', `${back} · pool`, body);
}
function planLine(h, p) {
  const {esc} = h;
  return `<div class="cap-row"><a href="#capacity/plan/${esc(p.plan_id)}">${esc(p.owner)} / ${esc(p.workstream)}</a><span class="dim2">${esc(String(p.effective_status || p.status).replace(/_/g, ' '))} · v${esc(p.version ?? 1)} · review ${esc(h.fmtStamp(p.review_at))}</span>${p.review_overdue ? '<span class="cap-o">△ review overdue</span>' : ''}</div>`;
}

/* ------------------------------ Matrix and utilisation ------------------------------ */
function matrixPage(route, h) {
  const {esc} = h, snap = h.snap(), all = pools(h).filter(m => !m.unused || m.reg);
  if (!snap) return frame(h, 'matrix', 'Pool × host', empty(h, 'Fleet view unavailable.'));
  const by = runnersBy(snap), hosts = L(snap.hosts);
  const cell = (m, host) => {
    const here = L(host.runners).filter(n => L(m.p.runners).includes(n)).map(n => by.get(n)).filter(Boolean);
    if (!here.length) return '<td class="cap-mx-none">–</td>';
    const on = here.filter(r => r.online === true).length, cls = on === here.length ? 'all' : on === 0 ? 'none' : 'some';
    const picked = ui.cell?.pool === m.name && ui.cell?.host === host.name;
    return `<td><button type="button" class="cap-mx ${cls}" data-act="cap-cell" data-pool="${esc(m.name)}" data-host="${esc(host.name)}" aria-pressed="${picked}" aria-label="${esc(`${m.name} on ${host.name}: ${on} of ${here.length} online`)}">${on}/${here.length}</button></td>`;
  };
  let pop = '';
  if (ui.cell) {
    const m = all.find(v => v.name === ui.cell.pool), host = hosts.find(x => x.name === ui.cell.host);
    if (m && host) {
      const here = L(host.runners).filter(n => L(m.p.runners).includes(n)).map(n => by.get(n)).filter(Boolean);
      pop = `<div class="cap-pop" role="status"><div><span class="mono">${esc(m.name)}</span> on <a class="mono" href="${esc(hostHref(host.name))}">${esc(host.name)}</a></div>${here.map(r => { const [g, w] = runnerWord(r); return `<a class="echip mono" href="${esc(runnerHref(r))}"><span class="g">${G[g]}</span>${esc(r.name)} <span class="w">${esc(w)}</span></a>`; }).join('')}<button type="button" class="cap-link" data-act="cap-cell" data-pool="" data-host="">Close</button></div>`;
    }
  }
  const table = `<div class="cap-scroll"><table class="cap-t cap-matrix"><thead><tr><th>Pool</th>${hosts.map(x => `<th class="c"><a class="mono" href="${esc(hostHref(x.name))}">${esc(x.name)}</a>${x.cloud ? '<small>scaler-owned</small>' : ''}</th>`).join('')}</tr></thead><tbody>${all.map(m => `<tr data-key="mx-${esc(m.name)}"><th scope="row"><span class="cap-gl">${G[m.glyph]}</span><a class="mono" href="${esc(poolHref(m.name))}">${esc(m.name)}</a></th>${hosts.map(x => cell(m, x)).join('')}</tr>`).join('')}</tbody></table></div>`;
  const body = `<div class="cap-page"><section>${lbl('Where capacity lives', '<span class="dim2">online / registered runners · select a cell for its runners</span>')}${table}${pop}</section>
    <section id="cap-heat">${lbl('Utilisation, 24 h', '<span class="dim2">busy share per hour</span>')}${heatTable(h, all.filter(m => m.reg))}</section>
    <p class="cap-fine">Pool capacities overlap when a runner matches several label sets.</p></div>`;
  return frame(h, 'matrix', `<span class="mono">${all.length}</span> pools × <span class="mono">${hosts.length}</span> hosts · online / registered`, body);
}

/* ------------------------------ Overflow ------------------------------ */
const market = s => s === true ? 'spot' : s === false ? 'on demand' : 'unknown';
const usd = v => known(v) ? `$${v.toFixed(2)}` : 'unknown';
const HOLD = {covered: 'covered: booting or idle VMs already serve the waiting jobs', spacing: 'launches are spaced', paused: 'paused by a drain',
  max_vms: 'the pool is at its maximum', ceiling: 'Spend stop: the monthly VM-hour ceiling is reached', own_ceiling: "Spend stop: the pool's own ceiling is reached",
  breaker: 'launch failures: VMs failed to become ready', mirror: 'the mirror lacks a pinned image'};
function vmState(vm) {
  switch (vm.state) {
    case 'busy': return ['ok', 'busy'];
    case 'ready': return ['idle', 'idle'];
    case 'launching': case 'preparing': return ['pend', 'booting'];
    case 'draining': return ['pause', 'draining'];
    case 'closed': return ['none', 'ended'];
    default: return ['warn', vm.state || 'unknown'];
  }
}
function gate(op, d, now, esc) {
  const o = op.outlook;
  if (!d.live || !o) return ['launch gate <span class="cap-o">unknown</span>', ''];
  const wait = known(o.wait_threshold_s) ? o.wait_threshold_s : d.config?.wait_threshold_s;
  if (o.held === null) return ['launch gate <span class="cap-b">open</span>', 'launching for jobs waiting past ' + esc(span(wait))];
  if (o.held === 'covered') {
    const why = !o.waiting ? 'no job waiting' : o.old ? `${esc(plural(o.coming, 'booting or idle VM'))} cover the jobs waiting past ${esc(span(wait))}`
      : known(o.next_threshold) ? `the oldest job crosses the ${esc(span(wait))} wait in ${esc(span(o.next_threshold - now))}` : 'no job past the wait yet';
    return ['launch gate <span class="cap-b">open</span>', why];
  }
  if (o.held === 'spacing') return ['launch gate <span class="cap-b">open</span>', `next launch allowed in ${esc(span(o.spacing_until - now))}`];
  return ['launch gate <span class="cap-o">held</span>', esc(op.hold || HOLD[o.held] || o.held)];
}
function vmRow(h, vm, now, open) {
  const {esc} = h, [g, w] = vmState(vm);
  const runner = known(vm.runner_id) || vm.forge_status ? esc(vm.name || vm.runner_id) : 'not registered yet';
  const idle = vm.state === 'ready' && known(vm.idle_since) ? span(now - vm.idle_since) : vm.state === 'busy' ? '0 s' : '–';
  const row = `<tr data-key="vm-${esc(vm.instance_id)}"${open ? ' class="on"' : ''}><td class="mono"><a href="#capacity/overflow${open ? '' : '/' + esc(enc(vm.instance_id))}" aria-expanded="${open}">${esc(vm.instance_id)}</a></td>
    <td>${G[g]} ${esc(w)}</td><td class="mono">${esc(vm.type)}</td><td class="mono">${esc(market(vm.spot))}</td><td class="mono">${esc(vm.zone || 'unknown')}</td>
    <td class="mono">${esc(span(vm.uptime))}</td><td class="mono">${runner}</td><td class="mono dim2">${esc(idle)}</td>
    <td class="${vm.drain_reason === 'spot interruption' ? 'cap-o' : 'dim2'}">${esc(vm.drain_reason || '–')}</td></tr>`;
  if (!open) return row;
  const lost = L(vm.lost).map(t => `<a href="#jobs/task/${esc(t.task_id)}">lost ${esc(t.name || 'job')} (job ${esc(t.job_id)})</a>`).join(', ');
  return row + `<tr class="cap-vmx"><td colspan="9">${facts([['Pool', esc(vm.pool)], ['Launched', esc(h.fmtStamp(vm.launched))], ['Ready', vm.prepared ? esc(h.fmtStamp(vm.prepared)) : 'not yet'],
    vm.terminated ? ['Ended', esc(h.fmtStamp(vm.terminated))] : null, ['AWS state', esc(vm.aws_state || 'unknown')], ['Forgejo runner', `${esc(vm.forge_status || 'not registered')}${known(vm.runner_id) ? ` · id <span class="mono">${esc(vm.runner_id)}</span>` : ''}`],
    vm.prepare_failures ? ['Prepare failures', esc(vm.prepare_failures)] : null, vm.missing_since ? ['Missing since', esc(h.fmtStamp(vm.missing_since))] : null,
    lost ? ['Lost jobs', lost] : null])}<p class="cap-fine">Scaler-owned: the scaler on ${esc(h.overflow.state.data?.host || 'its host')} launches, drains and ends this VM; the console does not.</p></td></tr>`;
}
function overflowPage(route, h) {
  const {esc} = h, st = h.overflow.state, d = st.data, sc = scalerState(st), now = collectorNow(st);
  refresh(h.artifacts, 120);
  if (!d) return frame(h, 'overflow', 'AWS overflow', empty(h, st.error ? `Overflow view unavailable: ${st.error}` : 'Reading the overflow scaler…'));
  const cfg = d.config || {}, sp = d.spend || {};
  const types = [...new Set(L(d.vms).map(v => v.type))];
  const line = ['AWS overflow', 'scaler-owned', ...L(d.pools).map(op => `${esc(op.name)} pool ${d.live && known(op.live_vms) ? `<span class="mono">${esc(op.live_vms)}</span> of <span class="mono">${esc(op.max_vms)}</span> VMs` : 'VMs unknown'}`), ...types.map(t => `<span class="mono">${esc(t)}</span>`)].join(' · ');
  const off = sc.off ? `<div class="cap-off" role="status"><strong>${G.pause} AWS overflow is off.</strong> ${esc(sc.detail)}. No VM launches and no AWS cost accrues while it stays off. This page is read-only: overflow is switched on the scaler's host, not here.</div>`
    : !d.live ? `<div class="cap-off" role="status"><strong>${G.warn} Overflow state ${esc(d.state)}.</strong> ${esc(d.reason || '')} Live counts read unknown, not zero.</div>` : '';
  const scaler = `<div>${lbl('Scaler')}<div class="cap-scaler">${G[sc.glyph]} ${esc(sc.word)} ${d.generated_at ? `<span class="dim3">· last decision ${esc(h.fmtClock(d.generated_at))}${known(d.age) ? ` · status ${esc(span(d.age))} old` : ''}</span>` : ''}</div>
    <p class="cap-fine">Runs on <span class="mono">${esc(d.host || 'its host')}</span>${cfg.region ? ` · <span class="mono">${esc(cfg.region)}</span>` : ''}${cfg.repo ? ` · serves <span class="mono">${esc(cfg.repo)}</span>` : ''}. Read-only here: the scaler alone launches and ends VMs.</p></div>`;
  if (!d.generated_at) return frame(h, 'overflow', line, `<div class="cap-page">${off}${scaler}</div>`);
  const strays = L(d.stray_runners);
  const br = d.breaker || {};
  const rules = `<div>${lbl('Rules')}${facts([
    ['Launch when', `a job waits over ${esc(span(cfg.wait_threshold_s))} and no booting or idle VM covers it · launches at least ${esc(span(cfg.launch_spacing_s))} apart`],
    ['Limits', `${L(d.pools).map(op => `${esc(op.max_vms)} VMs in ${esc(op.name)}`).join(', ') || '–'} · ${esc(cfg.monthly_ceiling_vm_hours ?? sp.ceiling)} VM-hours a month`],
    ['Drain when', `idle ${esc(span(cfg.idle_limit_s))}${known(cfg.max_lifetime_s) ? ` · at most ${esc(span(cfg.max_lifetime_s))} old` : ''}`],
    ['Launch failures', `${br.tripped ? '<span class="cap-o">◆ launches stopped</span> · ' : ''}${esc(br.failed ?? '–')} of ${esc(br.threshold ?? '–')} VMs failed to become ready in ${esc(span(br.window_s))}`],
    ['Mirror', d.mirror?.ready === true ? 'holds every pinned image' : d.mirror?.ready === false ? '<span class="cap-o">△ missing a pinned image: launches wait</span>' : 'unknown'],
    ['Templates', `<span class="mono">${esc(L(cfg.launch_template_versions).join(', ') || '–')}</span>`],
    ['Strays', strays.length ? `<span class="cap-o">△ ${esc(plural(strays.length, 'runner'))} without a ledger entry:</span> ${strays.map(n => `<span class="mono">${esc(n)}</span>`).join(', ')}; the scaler deletes them on its next tick` : '<span class="mono">0</span> instances without a ledger entry'],
  ])}</div>`;
  const perPool = L(d.pools).map(op => {
    const [g, why] = gate(op, d, now, esc);
    const share = d.live && known(op.live_vms) && op.max_vms ? op.live_vms / op.max_vms : 0;
    const ladder = L(op.markets).map(([t, spot]) => `${t} ${spot ? 'spot' : 'on demand'}`).join(' → ');
    return `<div class="cap-ovp" data-key="ovp-${esc(op.name)}"><div class="cap-ovp-main"><span class="mono cap-ovp-name">${esc(op.name)}</span><span>${d.live && known(op.live_vms) ? `<span class="mono">${esc(op.live_vms)}</span>` : 'unknown'} of <span class="mono">${esc(op.max_vms)}</span> VMs${op.draining ? ` · ${esc(op.draining)} draining` : ''}</span>${bar(share, 'blue', 160)}<span class="dim2">${g}</span><span class="dim2 cap-ovp-why">${why}</span></div>
      <div class="cap-ovp-sub">carries <span class="mono">${esc(L(op.labels).join(', '))}</span> (${op.exact ? 'exact labels only' : 'any subset of these labels'})${ladder ? ` · shapes in launch order: <span class="mono">${esc(ladder)}</span>` : ''}${op.outlook ? ` · ${esc(op.outlook.waiting)} waiting, ${esc(op.outlook.old)} past the wait` : ''}${op.note ? `<div class="cap-o">${esc(op.note)}</div>` : ''}</div></div>`;
  }).join('');
  const live = d.live ? L(d.vms) : L(d.last_known_vms), ended = L(d.closed);
  const rows = ui.vms === 'ended' ? ended : live;
  const head = '<thead><tr><th>Instance</th><th>State</th><th>Type</th><th>Spot</th><th>Zone</th><th>Uptime</th><th>Runner</th><th>Idle</th><th>Drain reason</th></tr></thead>';
  const vmTable = `${lbl('VM table', !d.live && live.length ? `<span class="dim2">last known, as of ${esc(h.fmtStamp(d.generated_at))}</span>` : '')}
    <div class="seg cap-vmseg" role="group" aria-label="VM filter"><button type="button" data-act="cap-vms" data-v="live" aria-pressed="${ui.vms !== 'ended'}">${d.live ? 'Live' : 'Last known'} ${live.length}</button><button type="button" data-act="cap-vms" data-v="ended" aria-pressed="${ui.vms === 'ended'}">Ended 30 d ${ended.length}</button></div>
    ${rows.length ? `<table class="cap-t cap-vms">${head}<tbody>${rows.map(vm => vmRow(h, vm, now, route.id === vm.instance_id)).join('')}</tbody></table>` : empty(h, ui.vms === 'ended' ? 'No VM ended in the last 30 days.' : 'No VM open.')}
    ${route.id && !rows.some(v => v.instance_id === route.id) ? `<p class="cap-fine cap-o">VM ${esc(route.id)} is not in this list${ui.vms === 'ended' ? '' : '; it may have ended'}.</p>` : ''}`;
  const share = known(sp.vm_hours) && sp.ceiling > 0 ? sp.vm_hours / sp.ceiling : 0;
  const ceilingHit = known(sp.vm_hours) && known(sp.ceiling) && sp.vm_hours >= sp.ceiling;
  const ownHit = L(sp.own_ceilings).filter(c => known(c.vm_hours) && known(c.ceiling) && c.vm_hours >= c.ceiling);
  const stop = ceilingHit || ownHit.length || br.tripped;
  const spotInt = ended.filter(v => v.drain_reason === 'spot interruption').length, lostJobs = ended.reduce((n, v) => n + L(v.lost).length, 0);
  const month = known(sp.month_start) ? new Date(sp.month_start * 1000).toLocaleString('en', {month: 'long', timeZone: 'UTC'}) : 'this month';
  const spend = `${lbl('Spend and limits', '<a href="#journal">Ledger</a>')}<div class="cap-stats">
    <div><div class="cap-big mono">${esc(known(sp.vm_hours) ? sp.vm_hours.toFixed(1) : '–')} <small>of ${esc(sp.ceiling ?? '–')}</small></div><div class="dim2">VM-hours in ${esc(month)} (UTC)</div>${bar(share, ceilingHit ? 'orange' : 'blue', 140, 6)}</div>
    <div><div class="cap-big mono">${esc(usd(sp.cost))}</div><div class="dim2">estimated cost this month${sp.uncosted_hours > 0 ? ` · ${esc(sp.uncosted_hours.toFixed(1))} VM-h without a rate` : ''}</div></div>
    <div><div class="cap-word">${stop ? G.need : G.idle} ${stop ? 'launches stopped' : 'clear'}</div><div class="dim2">Spend stop · ${stop ? esc(ceilingHit ? 'VM-hour ceiling reached' : ownHit.length ? `${ownHit.map(c => c.pool).join(', ')} at its own ceiling` : 'VMs failed to become ready') : d.paused ? 'launches paused by a drain' : sc.off ? 'overflow is off' : d.live ? 'launches allowed' : 'as last reported'}</div></div>
    <div><div class="cap-big mono">${esc(spotInt)} · ${esc(lostJobs)}</div><div class="dim2">spot interruptions · lost jobs, 30 d</div></div></div>
    ${L(sp.own_ceilings).map(c => `<p class="cap-fine">${esc(c.pool)} pool, its own ceiling: ${esc(known(c.vm_hours) ? c.vm_hours.toFixed(1) : 'unknown')} of ${esc(c.ceiling)} VM-hours.</p>`).join('')}
    ${L(sp.by_shape).length ? `<details class="cap-details"><summary>VM-hours by shape</summary><table class="cap-t"><tbody>${sp.by_shape.map(s => `<tr><td>${esc(s.pool)}</td><td class="mono">${esc(s.type)}</td><td>${esc(market(s.spot))}</td><td class="mono">${esc(known(s.vm_hours) ? s.vm_hours.toFixed(2) : '–')} VM-h</td><td class="dim2">${known(s.rate) ? `at $${esc(s.rate)}/h = ${esc(usd(s.cost))}` : 'no rate'}</td></tr>`).join('')}</tbody></table><p class="cap-fine">Rates are estimates; the AWS bill is the authority.</p></details>` : ''}`;
  const cost = h.artifacts?.state?.data?.cost, billing = cost?.billing || {};
  const budget = `<p class="cap-budget">AWS Budgets overflow budget: ${cost ? `<span class="mono cap-ink">${known(billing.actual) ? usd(billing.actual) : 'not reported'} of ${esc(usd(cost.monthly_budget_usd))}</span> ${esc(billing.period ? 'in ' + billing.period : 'this month')}${billing.freshness && billing.freshness !== 'fresh' ? ` (${esc(billing.freshness)})` : ''}` : 'reading…'} (read-only) · <a href="#settings/storage">Settings › Storage</a></p>`;
  const events = L(d.events);
  const ledger = `<details class="cap-details"><summary>Ledger events, ${esc(events.length)}</summary>${events.length ? `<table class="cap-t"><tbody>${events.map(e => `<tr><td class="mono dim2 nw">${esc(h.fmtStamp(e.at))}</td><td class="mono">${esc(e.kind || '')}</td><td>${esc(e.detail)}</td></tr>`).join('')}</tbody></table>` : empty(h, 'No events.')}<p class="cap-fine">The Journal carries these as source Overflow.</p></details>`;
  const body = `<div class="cap-page">${off}<div class="cap-ovtop">${scaler}${rules}</div>
    <section>${lbl('Per pool')}${perPool || empty(h, 'No overflow pool configured.')}</section>
    <section>${vmTable}</section><section>${spend}${budget}${ledger}</section></div>`;
  return frame(h, 'overflow', line, body);
}

/* ------------------------------ Firecracker ------------------------------ */
const FC_VERB = {disable: 'Cordon', drain: 'Drain', enable: 'Resume', resume: 'Resume', enroll: 'Enroll', remove: 'Remove', prefer: 'Prefer a host', clear: 'Clear preference'};
const DECISION = {no_capacity: 'no admissible capacity', would_dispatch: 'would dispatch', completed: 'completed', reserving: 'reserving',
  preferred_unavailable: 'preferred host unavailable', preferred_ineligible: 'preferred attempt ineligible'};
const OUTCOME = {completed: 'ran on the preferred host', preferred_unavailable: 'preferred host lost capacity', preferred_ineligible: 'attempt no longer eligible', preference_cleared: 'preference cleared'};
/* As the collector's service.firecracker (cifleet/service_state.py): unknown, never admitting or not
   enrolled, while the Dispatcher's host inventory is older than 180 s or this host's offer has lapsed. */
const FC_STALE = 180;
function fcSlotState(x, now, age) {
  if (Number.isFinite(age) && age > FC_STALE) return ['warn', 'unknown'];
  if (!x) return ['none', 'not enrolled'];
  if (!x.enrolled) return ['none', 'not enrolled'];
  if (Number.isFinite(now) && !(Number.isInteger(x.valid_until) && x.valid_until > now)) return ['warn', 'unknown'];
  if (x.drain && x.drain !== 'none') return [x.drain === 'drained' ? 'pause' : 'pend', x.drain === 'drained' ? 'drained' : 'draining'];
  if (!x.enabled) return ['pause', 'cordoned'];
  return ['ok', 'admitting'];
}
const fcResources = r => r ? `${r.vcpus} vCPU · ${r.memory_mib} MiB · ${(r.disk_bytes / 2 ** 30).toFixed(1)} GiB` : '–';
function fcNow(s) { return Number.isFinite(s.view?.now) ? s.view.now + Math.max(0, ((globalThis.performance?.now() ?? Date.now()) - (s.viewStartedAt ?? 0)) / 1000) : Date.now() / 1000; }
function firecrackerPage(route, h) {
  const {esc} = h, S = window.CIFleetScheduler, s = h.scheduler.state, v = s.view, c = v?.controller, now = fcNow(s);
  const ready = S.commandReady(s), age = Number.isFinite(v?.received) ? Math.max(0, now - v.received) : null;
  const status = s.error ? `<span class="cap-o">△ ${esc(s.error)}</span>` : !v ? 'Reading the Dispatcher…'
    : !v.configured ? `${G.none} Firecracker Dispatcher channel is not configured on this collector`
    : !c || age === null ? 'Awaiting the first authenticated Dispatcher report'
    : ready ? `${G.ok} Dispatcher report received ${esc(span(age))} ago` : `<span class="cap-o">△ Dispatcher report is stale · received ${esc(span(age))} ago</span>`;
  const attempt = e => e ? `<span class="mono">${esc(e.repo)}</span> · run ${esc(e.run_id)} · job ${esc(e.job_id)} · attempt ${esc(e.attempt)}${e.host ? ` · <a class="mono" href="${esc(hostHref(e.host))}">${esc(e.host)}</a>` : ''}` : '';
  const dispatcher = c ? facts([['Mode', c.mode === 'enabled' ? `${G.ok} dispatching` : `${G.pause} not dispatching`], ['Dispatcher', `generation <span class="mono">${esc(c.generation)}</span>`],
    ['Active lease', c.lease ? `${c.lease.phase === 'reclaiming' ? 'reclaiming' : 'reserved'} · ${attempt(c.lease)}` : 'none'],
    ['Latest decision', c.decision ? `${esc(DECISION[c.decision.status] || c.decision.status)} · ${attempt(c.decision)}` : 'none reported'],
    ['Preferred host', c.preference ? attempt(c.preference) : v.audit_access ? 'no request recorded' : 'sign in with scheduler permissions to see requests'],
    c.manual_outcome ? ['Last request outcome', `${esc(OUTCOME[c.manual_outcome.status] || c.manual_outcome.status)} · ${attempt(c.manual_outcome)}`] : null])
    : empty(h, 'Dispatch mode, lease, decisions and host offers are unavailable.');
  const snap = h.snap(), hosts = L(c?.hosts), running = L(snap?.jobs?.running);
  const fresh = x => ready && x?.health === 'reachable' && x.valid_until > now;
  const admissible = x => !x || !ready ? 'current offer unavailable' : !x.enrolled || !x.enabled || x.drain !== 'none' || c.mode !== 'enabled' ? 'admission held'
    : !fresh(x) ? 'offer expired' : x.available ? fcResources(x.available) : 'no admissible capacity';
  const btn = (action, x, ok) => `<button type="button" class="btn sm${action === 'remove' ? ' danger' : ''}" data-act="cap-fc" data-command="${action}" data-host="${esc(x.name)}"${ok ? '' : ' disabled'}>${FC_VERB[action]}</button>`;
  const ops = x => x.enrolled ? [x.enabled ? btn('disable', x, ready) : btn('enable', x, fresh(x)),
    x.drain === 'none' ? btn('drain', x, ready) : btn('resume', x, fresh(x)), btn('remove', x, fresh(x) && c.lease?.host !== x.name && x.drain === 'drained')].join('') : btn('enroll', x, fresh(x));
  const pick = route.host || ui.fcHost;
  const slots = hosts.length ? `<table class="cap-t"><thead><tr><th>Host</th><th>Owner</th><th>Slots</th><th>Admissible now</th><th class="r">Running</th><th>Service state</th></tr></thead><tbody>${hosts.map(x => {
    const [g, w] = fcSlotState(x, now, age), n = running.filter(j => (j.host || '') === x.name).length;
    return `<tr data-key="fc-${esc(x.name)}"${pick === x.name ? ' class="on"' : ''}><td><a class="mono" href="#capacity/firecracker/hosts/${esc(enc(x.name))}">${esc(x.name)}</a> <a class="cap-fine" href="${esc(hostHref(x.name))}">host</a></td><td>${esc(x.health || '–')}</td><td>${G[g]} ${esc(w)}</td><td class="dim2">${esc(admissible(x))}${fresh(x) ? `<div class="cap-fine">offer until ${esc(h.fmtClock(x.valid_until))}</div>` : ''}</td><td class="r mono">${esc(n)}</td><td class="nw">${ops(x)}</td></tr>`;
  }).join('')}</tbody></table>` : empty(h, v?.configured ? 'No host has reported a Firecracker owner.' : 'No Firecracker slots: the Dispatcher is not configured.');
  const sel = hosts.find(x => x.name === pick), sample = L(snap?.hosts).find(x => x.name === pick);
  const detail = pick ? `<section>${lbl(`Host ${esc(pick)}`, `<a href="${esc(hostHref(pick))}">Open host page</a>`)}${sample?.metrics && h.hostMeters ? h.hostMeters(sample.metrics) : empty(h, 'No current host measurements.')}
    ${sel ? facts([['Pinned owner', esc(sel.health || '–')], ['Offer expires', sel.valid_until ? esc(h.fmtStamp(sel.valid_until)) : 'unavailable'], c?.lease?.host === pick ? ['Lease', `${esc(c.lease.phase)} · run ${esc(c.lease.run_id)} · attempt ${esc(c.lease.attempt)}`] : null]) : ''}
    <p class="cap-fine"><a href="#jobs/firecracker">Jobs on Firecracker</a></p></section>` : '';
  const queued = L(snap?.jobs?.waiting).filter(j => S.exact(j) && j.repo === v?.repo && !j.task_id);
  const placeHosts = hosts.filter(x => x.enrolled && x.enabled && x.drain === 'none' && fresh(x));
  const placement = `<section id="cap-fc-ops">${lbl('Placement requests')}
    ${c?.preference ? `<div class="cap-row">${G.pend} prefer <a class="mono" href="${esc(hostHref(c.preference.host))}">${esc(c.preference.host)}</a> for ${attempt({...c.preference, host: ''})}<button type="button" class="btn sm" data-act="cap-fc" data-command="clear"${ready ? '' : ' disabled'}>Clear preference</button></div>` : '<p class="cap-fine">No placement request open.</p>'}
    ${ready && queued.length && placeHosts.length ? `<form id="cap-fc-place" class="cap-form"><label>Job <select name="job">${queued.map(j => `<option value="${esc(S.key(j))}"${ui.placeJob === S.key(j) ? ' selected' : ''}>${esc(j.repo)} · ${esc(j.name)} · #${esc(j.run_index || j.run_id)} · attempt ${esc(j.attempt)}</option>`).join('')}</select></label><label>Host <select name="host">${placeHosts.map(x => `<option value="${esc(x.name)}"${ui.placeHost === x.name ? ' selected' : ''}>${esc(x.name)}</option>`).join('')}</select></label><button class="btn" type="submit">Prefer a host</button></form>`
      : `<p class="cap-fine">${!ready ? 'Placement requests need a current Dispatcher report.' : !queued.length ? 'No exact queued attempt in the Firecracker pool.' : 'No enrolled host has a current offer.'}</p>`}
    ${s.fcUnknownNote ? `<p class="cap-o">${esc(s.fcUnknownNote)}</p>` : ''}</section>`;
  const history = L(v?.operations).map(op => `<tr><td>${esc(FC_VERB[op.action] || op.action)} <span class="mono">${esc(op.host || '')}</span>${op.attempt ? ` · run ${esc(op.attempt.run_id)} / attempt ${esc(op.attempt.attempt)}` : ''}<div class="cap-fine mono">${esc(op.id)}</div></td><td>${esc(op.actor)}</td><td class="mono dim2">${esc(h.fmtStamp(op.created))}</td><td>${esc(op.status)}</td><td class="dim2">${esc(OUTCOME[op.placement] || op.reason || 'waiting for the Dispatcher')}</td></tr>`).join('');
  const body = `<div class="cap-page"><p class="cap-status" role="status">${status}</p>
    <section>${lbl('Dispatcher', v?.repo ? `<span class="dim2 mono">${esc(v.repo)}</span>` : '')}${dispatcher}</section>
    <section>${lbl('Slots', '<span class="dim2">Cordon stops new placements; Drain also lets running jobs finish, then stops; Resume undoes either</span>')}${slots}</section>
    ${detail}${placement}
    <section>${lbl('Operations', '<a href="#journal">Journal</a>')}${history ? `<table class="cap-t"><thead><tr><th>Operation</th><th>Actor</th><th>Requested</th><th>Outcome</th><th>Detail</th></tr></thead><tbody>${history}</tbody></table>` : empty(h, !v?.configured || s.error ? 'Operation history is unavailable.' : v?.audit_access ? 'No operation recorded.' : 'Sign in with scheduler permissions to see operation history.')}</section>
    <p class="cap-fine">One Firecracker lease runs at a time fleet-wide. Each guest runs one job and its owner tears it down.</p></div>`;
  const line = c ? `Dispatcher generation <span class="mono">${esc(c.generation)}</span> · ${esc(plural(hosts.length, 'host'))} · ${esc(hosts.filter(x => fcSlotState(x, now, age)[1] === 'admitting').length)} admitting` : 'Firecracker Dispatcher';
  return frame(h, 'firecracker', line, body);
}
/* Read when the sheet opens, which may be after sign-in. */
const signedAs = h => ['Signed as', h.state.who ? `${h.state.who.login} · human${h.coordination?.state?.session ? ' · ' + h.coordination.state.session : ''}` : 'not signed in'];
function fcSheet(h, action, host, attempt) {
  const S = window.CIFleetScheduler, s = h.scheduler.state, c = s.view?.controller;
  const draft = {generation: c?.generation, action};
  if (host) draft.host = host;
  if (attempt) draft.attempt = attempt;
  if (!S.commandReady(s, draft)) { h.toast('The Dispatcher report or host offer changed; read the page again.', 'err'); h.renderRoute(); return; }
  const same = ui.fcUnknown && ui.fcUnknown.action === action && ui.fcUnknown.host === draft.host && ui.fcUnknown.generation === draft.generation && JSON.stringify(ui.fcUnknown.attempt) === JSON.stringify(draft.attempt);
  const id = same ? ui.fcUnknown.id : [...crypto.getRandomValues(new Uint8Array(16))].map(x => x.toString(16).padStart(2, '0')).join('');
  const command = {id, ...draft}, x = L(c?.hosts).find(v => v.name === host);
  const fcAge = Number.isFinite(s.view?.received) ? Math.max(0, fcNow(s) - s.view.received) : null;
  const [, nowWord] = fcSlotState(x, fcNow(s), fcAge);
  const after = {disable: 'cordoned: no new placements; the running job continues', drain: 'draining: no new placements; stops once idle', enable: 'admitting', resume: 'admitting again once the drain is undone',
    enroll: 'enrolled, then admitting once enabled', remove: 'not enrolled', prefer: `the Dispatcher prefers ${host} for this attempt`, clear: 'no host preference'}[action];
  const what = {disable: `Firecracker slots on ${host} stop accepting new jobs. A job already running there continues; nothing is stopped.`,
    drain: `Firecracker slots on ${host} stop accepting new jobs and stop once the running job ends.`, enable: `Firecracker slots on ${host} accept new jobs again.`,
    resume: `The drain on ${host} is undone; its slots accept new jobs again.`, enroll: `${host} is enrolled as a Firecracker host.`, remove: `${host} is removed from the Firecracker hosts. It must be drained first.`,
    prefer: `The Dispatcher is asked to run this queued attempt on ${host}. It rechecks the offer before placing it.`, clear: 'The open host preference is withdrawn. The Dispatcher places the attempt by its own rules.'}[action];
  const title = action === 'prefer' ? `Prefer ${host} for this job?` : action === 'clear' ? 'Clear the host preference?' : `${FC_VERB[action]} Firecracker slots on ${host}?`;
  h.sheet({title, desc: what + ' The Dispatcher rechecks the request against its current state before applying it.',
    get facts() { return [['Target', action === 'prefer' || action === 'clear' ? `${attempt?.repo} run ${attempt?.run_id} · attempt ${attempt?.attempt}${host ? ' → ' + host : ''}` : `Firecracker slots · ${host}`],
      ['Now', action === 'prefer' || action === 'clear' ? (c?.preference ? `prefer ${c.preference.host}` : 'no preference') : nowWord], ['After', after],
      ['Path', `/api/scheduler/request · Dispatcher generation ${draft.generation}`], signedAs(h)]; },
    diff: JSON.stringify(command, null, 2), confirm: action === 'prefer' ? 'Request preference' : `Request ${FC_VERB[action].toLowerCase()}`,
    reasonLabel: 'Note (not sent: the Dispatcher records the operation and who asked, not a reason)',
    note: 'You get an operation ID in Operations and the Journal. The slots read requested until the Dispatcher acknowledges.',
    run: async (_reason, token) => {
      try {
        const r = await h.post('/api/scheduler/request', command, token);
        if (r.ok) { ui.fcUnknown = null; s.fcUnknownNote = ''; h.scheduler.poll(h.state.route.tab); return {ok: true, message: 'request recorded; awaiting the Dispatcher', action_id: r.data?.action_id}; }
        if (r.status >= 500) throw Error('HTTP ' + r.status);
        return {ok: false, message: r.data?.error || `refused (HTTP ${r.status})`};
      } catch (e) {
        ui.fcUnknown = command; s.fcUnknownNote = `${title.replace(/\?$/, '')}: outcome unknown (${e.message}). Requesting the same operation again reuses request ID ${id}.`;
        return {ok: false, message: 'outcome unknown; reopen the same request to retry it with the same ID'};
      }
    }});
}

/* ------------------------------ Planner ------------------------------ */
function plannerCtx(h) {
  const C = window.CIFleetCapacity, cap = h.capacity.state, sup = h.supervisor?.state?.data;
  const runners = window.CIFleetRecovery ? window.CIFleetRecovery.runners(sup, cap.inventory, h.snap()) : [];
  const hostName = C.hostNames(h.snap(), cap.inventory, sup);
  const guarded = new Set(runners.filter(r => r.allowlisted && r.registrationName).map(r => r.registrationName));
  return {snap: C.placed(h.snap(), hostName), guarded};
}
function freshness(h, d) {
  const cap = h.capacity.state, fresh = !!d?.current && !cap.error && Date.now() / 1000 < cap.freshBefore;
  return `<p class="cap-fine">${fresh ? `${G.check} current capacity evidence` : `<span class="cap-o">△ capacity evidence unknown or stale</span>`} · observed ${h.esc(h.fmtStamp(d?.observed_at || d?.pool?.observed_at))}</p>`;
}
function notices(h) {
  const {esc} = h, cap = h.capacity.state;
  return `${cap.error ? `<p class="cap-off">${G.warn} ${esc(cap.error)}</p>` : ''}${cap.message ? `<p class="cap-fine" role="status">${G.check} ${esc(cap.message)}</p>` : ''}${cap.pending ? `<div class="cap-off">${G.pend} An earlier plan ${esc(cap.pending.kind)} request is unresolved. Nothing is retried on its own. <button type="button" class="btn sm" data-act="capacity-lookup"${cap.submitting ? ' disabled' : ''}>Read request result</button></div>` : ''}`;
}
function coverageTable(h, c, guarded) {
  const {esc} = h;
  const cell = (row, host) => {
    const rs = row.runners.filter(r => (r.physical || hostOf(r) || 'unplaced') === host);
    if (!rs.length) return '<td class="cap-mx-none">–</td>';
    const words = [...new Set(rs.map(r => runnerWord(r)[1]))], g = rs.some(r => guarded.has(r.name));
    const glyphs = rs.map(r => runnerWord(r)[0]), glyph = ['ok', 'idle', 'pend', 'need', 'pause'].find(g => glyphs.includes(g));
    return `<td title="${esc(rs.map(r => `${r.name}: ${runnerWord(r)[1]}`).join('\n'))}">${G[glyph]} ${esc(rs.length > 1 ? `${rs.length} · ${words.join(', ')}` : words[0])}${g ? ' <span class="cap-guard" title="guarded recovery">⛨</span>' : ''}</td>`;
  };
  return `<div class="cap-scroll"><table class="cap-t"><thead><tr><th>Pool</th>${c.hosts.map(x => `<th><a class="mono" href="${esc(hostHref(x))}">${esc(x)}</a></th>`).join('')}</tr></thead><tbody>${c.rows.map(r => `<tr><th scope="row"><a class="mono" href="${esc(poolHref(r.name))}">${esc(r.name)}</a></th>${c.hosts.map(x => cell(r, x)).join('')}</tr>`).join('')}</tbody></table></div>`;
}
function compareBlock(h, c, snap) {
  const {esc} = h, C = window.CIFleetCapacity, cap = h.capacity.state, sel = L(cap.data?.items), plans = L(cap.plans);
  const options = [...sel.filter(v => v.recommendation).map(v => ({value: 'sel:' + v.selector_key, label: `${C.CATEGORY[v.recommendation.category] || v.recommendation.category}: ${v.repo} · ${L(v.labels).join(', ')}`})),
    ...plans.map(p => ({value: 'plan:' + p.plan_id, label: `Recorded plan · ${p.owner} / ${p.workstream} (${String(p.effective_status || p.status).replace(/_/g, ' ')})`}))];
  if (!options.length) return empty(h, 'No capacity recommendation or recorded plan is available yet.');
  const current = options.some(o => o.value === cap.candidate) ? cap.candidate : options[0].value;
  let body;
  if (current.startsWith('sel:')) {
    const v = sel.find(x => 'sel:' + x.selector_key === current), rec = v.recommendation;
    const rs = C.eligibleRunners(snap, v.labels), today = C.independent(rs);
    const inv = new Map(L(cap.inventory).filter(x => x.resource_id).map(x => [x.resource_id, x])), byUuid = new Map(L(snap?.runners).map(r => [r.uuid, r]));
    let added = [], withText = null;
    if (rec.category === 'restore_existing') added = L(v.restore_candidates).map(rid => byUuid.get(inv.get(rid)?.uuid)).filter(Boolean);
    else if (rec.category === 'change_owner_policy') added = rs.filter(r => r.expected_offline);
    else if (rec.category === 'acquire_resources') withText = ['not estimated', 'needs a new, qualified host'];
    const after = [...new Set([...today, ...added.map(r => r.physical || hostOf(r)).filter(Boolean)])];
    if (!withText) withText = rec.category === 'qualify_alternative' ? [plural(after.length, 'host'), 'same hosts; adds a qualified, recoverable runner']
      : [plural(after.length, 'host'), after.length > today.length ? `${after.length - today.length} more ${after.length - today.length === 1 ? 'host can' : 'hosts can'} take this pool` : 'no new independent host'];
    body = `<div class="cap-stats two"><div><div class="dim2">Today</div><div class="cap-big mono">${esc(plural(today.length, 'host'))}</div><div class="cap-fine">${today.length ? esc(today.join(', ')) : 'no online eligible runner'}${today.length === 1 ? ' · any outage there stops this pool' : ''}</div></div>
      <div><div class="dim2">With the change</div><div class="cap-big mono">${esc(withText[0])}</div><div class="cap-fine">${esc(withText[1])}</div></div></div>
      <p>Needs: ${esc(rec.next_step)}</p>${L(v.gaps).length ? `<p class="cap-fine">Open questions: ${esc(v.gaps.map(C.gapText).join(' · '))}.</p>` : ''}
      <p class="cap-fine">Queue-time gain: not estimated; there is no calibrated demand model yet.</p>
      <div class="cap-btns"><button type="button" class="btn primary" data-act="capacity-draft" data-key="${esc(v.selector_key)}"${cap.pending ? ' disabled' : ''}>Save as a plan for review</button><a class="btn" href="#capacity/pool/${esc(v.selector_key)}">Pool evidence</a></div>`;
  } else {
    const p = plans.find(x => 'plan:' + x.plan_id === current);
    body = `${planLine(h, p)}<p>${esc(C.CATEGORY[p.category] || p.category)}.</p><p class="cap-fine">Recorded plans are advisory; nothing changes until their owner applies a reviewed change.</p><div class="cap-btns"><a class="btn" href="#capacity/plan/${esc(p.plan_id)}">Open plan</a></div>`;
  }
  return `<label class="cap-select">Candidate change <select id="capacity-candidate">${options.map(o => `<option value="${esc(o.value)}"${o.value === current ? ' selected' : ''}>${esc(o.label)}</option>`).join('')}</select></label>${body}`;
}
function singleHost(h, c) {
  const {esc} = h, sel = L(h.capacity.state.data?.items);
  const rec = labels => sel.find(v => sameLabels(v.labels, labels))?.recommendation;
  const rows = c.rows.filter(r => r.hosts.length <= 1 && (r.runners.length || Number(r.waiting) > 0));
  if (!rows.length) return empty(h, 'Every requested pool has at least two independent online hosts.');
  return `<table class="cap-t"><thead><tr><th>Pool</th><th>Independent hosts</th><th>Next step</th></tr></thead><tbody>${rows.map(r => {
    const off = [...new Set(r.runners.filter(x => x.online !== true).map(x => x.physical || hostOf(x)))].filter(x => x && !r.hosts.includes(x));
    const next = rec(r.labels);
    return `<tr><td><a class="mono" href="${esc(poolHref(r.name))}">${esc(r.name)}</a></td><td>${r.hosts.length ? `${G.idle} 1 online (<span class="mono">${esc(r.hosts[0])}</span>)` : `${G.need} <span class="cap-o">none online</span>`}${off.length ? ` · ${esc(off.join(', '))} offline` : ''}${Number(r.waiting) ? ` · ${esc(r.waiting)} waiting` : ''}</td><td>${next ? esc(next.next_step) : '<span class="dim2">no recommendation recorded</span>'}</td></tr>`;
  }).join('')}</tbody></table>`;
}
function plannerPage(route, h) {
  const {esc} = h, cap = h.capacity.state, d = cap.data, C = window.CIFleetCapacity;
  const {snap, guarded} = plannerCtx(h);
  const c = C.coverage(snap, guarded);
  const plans = L(cap.plans);
  const body = `<div class="cap-page">${notices(h)}${d ? freshness(h, d) : cap.error ? '' : '<p class="cap-fine">Reading capacity evidence…</p>'}
    ${[...L(cap.sectionNotes), ...(cap.inventoryError ? [cap.inventoryError] : [])].map(n => `<p class="cap-fine cap-o">△ ${esc(n)}.</p>`).join('')}
    <section>${lbl('Independent host coverage', '<span class="dim2">a cell is one eligible host, not extra capacity · ⛨ recovers automatically</span>')}${c ? (c.rows.length ? coverageTable(h, c, guarded) : empty(h, 'No requested pool is registered.')) : empty(h, 'Fleet view unavailable; coverage cannot be drawn.')}
      <p class="cap-fine">Columns are physical hosts where the collector knows them (guarded bindings, reported VMs), otherwise the roster alias. Firecracker guests run one job each and are never restarted.</p></section>
    <div class="cap-cols"><section>${lbl('Compare a capacity change')}${d ? compareBlock(h, c || {rows: [], hosts: []}, snap) : ''}</section>
      <section>${lbl('Pools that hang on one host')}${c ? singleHost(h, c) : empty(h, 'Fleet view unavailable.')}<p class="cap-fine">A spare counts once the pool has passed on it and its host budget is enforced. Matching labels alone is not enough.</p></section></div>
    <section>${lbl('Plans', `<span class="dim2">${esc(plural(plans.length, 'plan'))} · advisory, change nothing</span>`)}${plans.length ? plans.map(p => planLine(h, p)).join('') : empty(h, 'No owner has recorded a plan.')}</section>
    ${d ? `<details class="cap-details"><summary>Declared constraints (source-dated)</summary><p class="cap-fine">Reservations and host declarations do not establish free capacity or independent hosts.</p><pre class="cap-json">${esc(JSON.stringify(d.constraints, null, 2))}</pre></details>` : ''}</div>`;
  return frame(h, 'planner', 'Where another job can actually run · planning changes nothing', body);
}

/* The evidence behind one selector (#capacity/pool/<key>) and one owned plan (#capacity/plan/<id>[/<version>]). */
const PLAN_FIELDS = ['category', 'owner', 'workstream', 'next_step', 'review_at', 'status', 'candidate'];
function editorForm(h) {
  const {esc} = h, cap = h.capacity.state, p = {...cap.editor, ...(ui.editor || {})};
  const local = t => new Date(t * 1000 - new Date(t * 1000).getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  const cand = typeof p.candidate === 'string' ? p.candidate : JSON.stringify(p.candidate, null, 2);
  return `<section>${lbl('Own the next step')}<form id="cap-plan-form" class="cap-form cap-form-col">
    <label>Named owner <input name="owner" required maxlength="128" value="${esc(p.owner)}"></label><label>Workstream <input name="workstream" required maxlength="128" value="${esc(p.workstream)}"></label>
    <label>Next step <textarea name="next_step" required maxlength="1024">${esc(p.next_step)}</textarea></label>
    <label>Review date <input name="review_at" type="datetime-local" required value="${esc(typeof p.review_at === 'number' ? local(p.review_at) : p.review_at)}"></label>
    <label>Category <select name="category">${['restore_existing', 'qualify_alternative', 'change_owner_policy', 'acquire_resources'].map(v => `<option value="${v}"${v === p.category ? ' selected' : ''}>${esc(window.CIFleetCapacity.CATEGORY[v])}</option>`).join('')}</select></label>
    <label>Status <select name="status">${['draft', 'review_ready', 'deferred', 'closed'].map(v => `<option value="${v}"${v === p.status ? ' selected' : ''}>${v.replace(/_/g, ' ')}</option>`).join('')}</select></label>
    <label>Exact candidate and owner budget (JSON)<textarea name="candidate" rows="14" required class="mono">${esc(cand)}</textarea></label>
    <p class="cap-fine">Unknown fields are explicit gaps. Review-ready needs an evidenced budget and a current exact configuration base.</p>
    <div class="cap-btns"><button class="btn primary"${cap.pending ? ' disabled' : ''}>Review plan</button><button type="button" class="btn" data-act="cap-plan-close">Discard</button></div></form></section>`;
}
function evidencePage(route, h) {
  const {esc} = h, C = window.CIFleetCapacity, cap = h.capacity.state;
  /* The controller can move to another selector or plan before the hash follows (after a plan is recorded): only its data for this route counts. */
  const mine = cap.route.kind === route.kind && cap.route.key === route.key && (cap.route.version || null) === (route.version || null);
  const d = mine ? cap.data : null;
  const isPlan = route.kind === 'plan', sub = isPlan ? 'planner' : 'pools';
  const back = '<a class="cap-back" href="#capacity/planner">← Planner</a>';
  if (route.kind === 'invalid') return frame(h, sub, back, `<div class="cap-page">${empty(h, 'This capacity link is not valid.')}</div>`);
  if (!d) return frame(h, sub, back, `<div class="cap-page">${notices(h)}${cap.error ? '' : empty(h, 'Reading capacity evidence…')}</div>`);
  const fresh = route.version ? `<p class="cap-off">${G.warn} Historical revision ${esc(route.version)}: immutable; its evidence and readiness are dated, not current.</p>` : freshness(h, d);
  let main;
  if (!isPlan) {
    const p = d.pool, v = p.current_capacity, fcur = !!d.current && Date.now() / 1000 < cap.freshBefore;
    const poolName = L(h.snap()?.pools).find(x => sameLabels(x.labels, p.labels))?.name;
    main = `<div class="cap-ehead"><div class="cap-etitle mono">${esc(p.repo)} · ${esc(L(p.labels).join(', '))}</div><div class="dim2">${poolName ? `pool <a class="mono" href="${esc(poolHref(poolName))}">${esc(poolName)}</a> · ` : ''}evidence and plans · plans do not change infrastructure</div>
      <div class="cap-btns"><button type="button" class="btn" data-act="cap-plan-edit"${cap.pending || cap.editor ? ' disabled' : ''}>Create owned plan</button><button type="button" class="btn" data-act="capacity-refresh">Refresh evidence</button></div></div>
      <section>${lbl('Evidence')}${facts([
        ['Capacity', fcur && v ? `<span class="mono">${esc(v.registered)}</span> registered · ${esc(v.online_registrations)} online · ${esc(v.qualified_service_slots)} qualified slots · ${esc(v.known_free_slots)} known free · ${esc(v.occupancy_unknown_slots)} occupancy unknown` : 'current capacity unavailable; retained observations below are historical'],
        fcur && v ? ['Hosts', `${esc(v.known_physical_hosts)} known physical · ${esc(v.unknown_physical_resources)} unknown identity · ${esc(v.pickup_witness_runners)} pickup witnesses · ${esc(v.parked_standby)} parked standby`] : null,
        ['Waiting burden', `${esc(p.burden?.sampled_ready_job_seconds ?? 0)} sampled ready-job seconds · ${esc(p.burden?.covered_seconds ?? 0)} covered · ${esc(p.burden?.uncovered_or_unmonitored_seconds ?? 0)} uncovered · quality ${esc(String(p.burden?.quality || 'insufficient').replace(/_/g, ' '))}`],
        ['Incidents', `${esc(p.retained_incident_episodes ?? 0)} retained episodes · critical-path impact ${esc(String(p.critical_path_impact || 'unknown').replace(/_/g, ' '))}`],
        ['Suggested work', `${esc(C.CATEGORY[p.recommendation?.category] || p.recommendation?.category || 'none')}${p.recommendation?.next_step ? ': ' + esc(p.recommendation.next_step) : ''}`],
        ['Open questions', esc(L(p.gaps).map(C.gapText).join(' · ') || 'none observed')]])}
        <details class="cap-details"><summary>Recommendation (JSON)</summary><pre class="cap-json">${esc(JSON.stringify(p.recommendation, null, 2))}</pre></details>
        <details class="cap-details"><summary>Configuration sources and owner constraints</summary><pre class="cap-json">${esc(JSON.stringify({sources: d.configuration_sources, constraints: d.constraints}, null, 2))}</pre></details></section>
      <section>${lbl('Plans')}${L(d.plans).length ? d.plans.map(x => planLine(h, x)).join('') : empty(h, 'No owner has recorded a plan.')}</section>`;
  } else {
    const p = d.plan, latest = !route.version, version = route.version || p.version;
    const versions = Array.from({length: Math.max(1, Number(latest ? p.version : version) || 1)}, (_, i) => i + 1);
    main = `<div class="cap-ehead"><div class="cap-etitle mono">${esc(p.owner)} / ${esc(p.workstream)}</div><div class="dim2">${esc(String(p.effective_status || p.status).replace(/_/g, ' '))} · version ${esc(version)} · review ${esc(h.fmtStamp(p.review_at))}${p.review_overdue ? ' · <span class="cap-o">△ overdue</span>' : ''}</div>
      <div class="cap-btns">${latest ? `<button type="button" class="btn" data-act="cap-plan-edit"${cap.pending || cap.editor ? ' disabled' : ''}>Edit plan</button>` : `<a class="btn" href="#capacity/plan/${esc(route.key)}">Latest version</a>`}<a class="btn" href="#capacity/pool/${esc(p.selector_key)}">Pool evidence</a></div></div>
      <section>${lbl('Plan')}${facts([['Category', esc(C.CATEGORY[p.category] || p.category)], ['Next step', esc(p.next_step)], ['Open questions', esc(L(p.gaps).map(C.gapText).join(' · ') || 'none')], ['Executable', 'no: advisory only']])}
        <details class="cap-details"><summary>Exact candidate, budget and qualification checks</summary><pre class="cap-json">${esc(JSON.stringify(p.candidate, null, 2))}</pre></details>
        <details class="cap-details"><summary>Dated evidence and base</summary><pre class="cap-json">${esc(JSON.stringify({base_hash: p.base_hash, evidence: p.evidence, gaps: p.gaps}, null, 2))}</pre></details></section>
      <section>${lbl('Versions')}<div class="cap-versions">${versions.reverse().map(n => `<a class="chip${n === version ? ' on' : ''}" href="#capacity/plan/${esc(route.key)}${latest && n === version ? '' : '/' + n}">v${n}${latest && n === version ? ' · latest' : ''}</a>`).join('')}</div><p class="cap-fine">Each recorded change is a new immutable version.</p></section>`;
  }
  return frame(h, sub, back, `<div class="cap-page">${notices(h)}${fresh}${main}${cap.editor ? editorForm(h) : ''}</div>`);
}
function planDiff(before, after) {
  const show = (k, v) => k === 'review_at' && known(v) ? new Date(v * 1000).toISOString().replace('.000Z', 'Z') : typeof v === 'string' ? v : JSON.stringify(v, null, 2);
  return PLAN_FIELDS.flatMap(k => {
    const a = before ? show(k, before[k]) : undefined, b = show(k, after[k]);
    if (a === b) return [];
    return [...(a === undefined ? [] : String(a).split('\n').map((l, i) => `${i ? ' ' : '-'} ${i ? '' : k + ': '}${l}`)), ...String(b).split('\n').map((l, i) => `${i ? ' ' : '+'} ${i ? '' : k + ': '}${l}`)];
  }).join('\n') || '(no field changes)';
}
function submitPlan(form, h) {
  const cap = h.capacity, f = form.elements;
  let values;
  try {
    values = {owner: f.owner.value, workstream: f.workstream.value, next_step: f.next_step.value, category: f.category.value, status: f.status.value,
      review_at: Math.floor(new Date(f.review_at.value).getTime() / 1000), candidate: JSON.parse(f.candidate.value)};
    cap.prepare(values);
  } catch (e) { h.toast(e.message, 'err'); return; }
  const reviewed = cap.review(), update = reviewed.kind === 'update', before = update ? cap.state.data?.plan : null;
  const target = update ? `plan ${reviewed.planId} · version ${reviewed.body.expected_version}` : `new plan for ${cap.state.data?.pool?.repo || ''} · ${L(cap.state.data?.pool?.labels).join(', ')}`;
  h.sheet({title: update ? `Record version ${reviewed.body.expected_version + 1} of this plan?` : 'Record an advisory capacity plan?',
    desc: 'This records an owner, a next step and the exact proposal. No runner, label, reservation or configuration changes.',
    get facts() { return [['Target', target], ['Now', update ? `version ${reviewed.body.expected_version} · ${String(before?.status || '').replace(/_/g, ' ')}` : 'no plan'],
      ['After', `${update ? 'version ' + (reviewed.body.expected_version + 1) : 'version 1'} · ${values.status.replace(/_/g, ' ')} · owner ${values.owner}`],
      ['Path', update ? `/api/capacity/plans/${reviewed.planId}` : '/api/capacity/plans'], signedAs(h)]; },
    diff: planDiff(before, reviewed.body.plan), confirm: 'Record plan',
    reasonLabel: 'Note (not sent: the plan records its owner, workstream and next step)',
    note: 'You get a plan ID and an immutable version. Plans are advisory: nothing changes until the owner applies a reviewed change.',
    run: async (_reason, token) => {
      const id = await cap.confirm(reviewed, token, h.state.who?.login);
      if (id) { ui.editor = null; location.hash = '#capacity/plan/' + id; return {ok: true, message: 'advisory plan recorded'}; }
      return {ok: false, message: cap.state.error || 'not recorded'};
    }});
}

/* ------------------------------ contract ------------------------------ */
window.CIFleetPages.capacity = {
  render(route, h) {
    if (route.sub === 'firecracker') return firecrackerPage(route, h);
    if (route.name !== 'capacity') return null;
    if (route.kind && route.kind !== 'overview') return evidencePage(route, h);
    if (route.sub === 'overflow') { refresh(h.overflow, 30); return overflowPage(route, h); }
    if (route.sub === 'matrix') return matrixPage(route, h);
    if (route.sub === 'planner') return plannerPage(route, h);
    refresh(h.overflow, 30);
    return poolsPage(route, h);
  },
  onRoute(route, h) {
    ui.cell = null; ui.hour = null;
    if (route.sub === 'pools' || route.sub === 'overflow') { if (h.overflow) { h.overflow.state.at = Date.now(); h.overflow.poll(); } }
    if (route.sub === 'overflow' && h.artifacts) { h.artifacts.state.at = Date.now(); h.artifacts.poll(); }
    if (route.sub !== 'overflow') ui.vms = 'live';
    if (route.sub === 'firecracker') ui.fcHost = route.host || '';
    if (route.kind !== 'pool' && route.kind !== 'plan') ui.editor = null;
    if (route.view === 'heat') setTimeout(() => document.getElementById('cap-heat')?.scrollIntoView({block: 'start'}), 0);
  },
  act: {
    'cap-filter': (el, h) => { ui.filter = el.dataset.f; h.renderRoute(); },
    'cap-pick': (el, h, e) => { if (e.target.closest('a,button')) return; ui.pick = el.dataset.pool; h.renderRoute(); },
    'cap-cell': (el, h) => { ui.cell = el.dataset.pool ? {pool: el.dataset.pool, host: el.dataset.host} : null; h.renderRoute(); },
    'cap-hour': (el, h) => { const t = Number(el.dataset.hour); ui.hour = ui.hour?.pool === el.dataset.pool && ui.hour.t === t ? null : {pool: el.dataset.pool, t}; h.renderRoute(); },
    'cap-vms': (el, h) => { ui.vms = el.dataset.v; h.renderRoute(); },
    'cap-compare': (el, h) => { if (el.dataset.key) h.capacity.choose('sel:' + el.dataset.key); location.hash = '#capacity/planner'; },
    'cap-plan-edit': (el, h) => { try { ui.editor = null; h.capacity.edit(); } catch (e) { h.toast(e.message, 'err'); } h.renderRoute(); },
    'cap-plan-close': (el, h) => { ui.editor = null; h.capacity.state.editor = null; h.capacity.cancel(); },
    'cap-fc': (el, h) => {
      const c = h.scheduler.state.view?.controller, cmd = el.dataset.command;
      if (cmd === 'clear') { if (c?.preference) fcSheet(h, 'clear', '', window.CIFleetScheduler.exact(c.preference)); return; }
      fcSheet(h, cmd, el.dataset.host);
    },
  },
  input(e) {
    const form = e.target.closest('#cap-plan-form');
    if (form && e.target.name) { ui.editor = {...(ui.editor || {}), [e.target.name]: e.target.value}; return true; }
    const place = e.target.closest('#cap-fc-place');
    if (place && e.target.name) { if (e.target.name === 'job') ui.placeJob = e.target.value; else ui.placeHost = e.target.value; return true; }
    return false;
  },
  change(e) {
    const place = e.target.closest('#cap-fc-place');
    if (place && e.target.name) { if (e.target.name === 'job') ui.placeJob = e.target.value; else ui.placeHost = e.target.value; return true; }
    if (e.target.closest('#cap-plan-form') && e.target.name) { ui.editor = {...(ui.editor || {}), [e.target.name]: e.target.value}; return true; }
    return false;
  },
  submit(e, h) {
    if (e.target.id === 'cap-plan-form') { e.preventDefault(); submitPlan(e.target, h); return true; }
    if (e.target.id === 'cap-fc-place') {
      e.preventDefault();
      const S = window.CIFleetScheduler, f = e.target.elements;
      const job = L(h.snap()?.jobs?.waiting).find(j => S.key(j) === f.job.value), attempt = S.exact(job);
      if (attempt) fcSheet(h, 'prefer', f.host.value, attempt);
      return true;
    }
    return false;
  },
};
/* For tests: the pure pieces. */
window.CIFleetPages.capacity._test = {span, poolModel, rank, poolSentence, scalerState, overflowFor, fcSlotState, planDiff, ui};
})();
