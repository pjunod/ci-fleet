'use strict';
/* Now destination (docs/web/DESIGN.md; renderings S1 in docs/web/renderings/png; styles in page-<dest>.css).
 *
 * Page-module contract (see app.js renderRoute):
 *   window.CIFleetPages.now = {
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
 * Now answers "what needs a person, and what did I start that is not finished?" (DESIGN.md S1).
 * The list view (#now, #now?show=<group>) opens with where the work is, from the snapshot: the four
 * stages a job passes through, then the pool that holds the most runner waits.
 * The list is GET /api/attention (app.js polls it for the sidebar; this page reads the same copy).
 * The detail pane is the incident page, #now/incident/<id>: the incident(s) the selected item
 * names (GET /api/incidents/<id>), their linked actions' lifecycles and the journal filtered to
 * the incident (GET /api/journal?source=all&incident_id=…, the unified journal). */
(() => {
const O = () => window.CIFleetOperations;
const list = v => Array.isArray(v) ? v : [];
const known = v => typeof v === 'number' && Number.isFinite(v);
const ID = /^[0-9a-f]{32}$/;
const POLL_MS = 5000;
const clock = new Intl.DateTimeFormat([], {hourCycle: 'h23', hour: '2-digit', minute: '2-digit'});
const clockS = new Intl.DateTimeFormat([], {hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit'});
const hhmm = t => known(t) ? clock.format(new Date(t * 1000)) : '—';
const hms = t => known(t) ? clockS.format(new Date(t * 1000)) : '—';
/* A span of seconds in the words the renderings use: "4 s", "14 min", "2 h", "3 days". */
const span = s => !known(s) ? 'unknown' : s < 90 ? `${Math.max(0, Math.round(s))} s` : s < 5400 ? `${Math.round(s / 60)} min` : s < 172800 ? `${Math.round(s / 3600)} h` : `${Math.round(s / 86400)} days`;
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
const GLYPH = {diamond: '◆', triangle: '△', dot: '●', ring: '○', pause: '‖', check: '✓', cross: '×', dash: '–'};

const S = {
  incidents: new Map(),   // incident id -> {incident, actions} | {error}
  ijournal: new Map(),    // incident id -> {rows} | {error}
  alife: new Map(),       // action id -> rows (its lifecycle events)
  related: new Map(),     // first incident id -> the actions its journal shows (linked, and on its runners)
  recent: null,           // {rows} | {error}
  show: 'all', text: '',  // the group of the Needs you list that is shown, and the search (#now?show=<key>&q=<text>)
  timer: null, busy: false,
};
/* The groups of the Needs you list, in the address as #now?show=<key>. */
const SHOWS = [['all', 'All'], ['stopping', 'Stopping jobs'], ['automation', 'Automation off'], ['housekeeping', 'Housekeeping']];
const STOPS = new Set(['lane_trip', 'safety_hold', 'recovery_breaker', 'spend_stop']);   // automation that stopped itself
const SEVERITY = {blocking: 0, warn: 1, info: 2};
const FIRECRACKER = /^ci-vm-[0-9a-f]{32}$/;   // a leased Firecracker VM registers under its reservation id
const QUEUE = '#jobs?state=waiting&group=pool';
const params = query => new URLSearchParams(String(query || '').replace(/^\?/, ''));
const showOf = query => { const v = params(query).get('show'); return SHOWS.some(([k]) => k === v) ? v : 'all'; };
const textOf = query => (params(query).get('q') || '').slice(0, 256);
/* The list's selection as its query string: the group, then the search. */
function address() { const p = new URLSearchParams(); if (S.show !== 'all') p.set('show', S.show); if (S.text) p.set('q', S.text); return p.toString(); }
/* A wait in the words the Jobs header uses: "45 s", "14 min", "5 h 13 min". */
function wait(s) {
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min`;
  const m = Math.floor(s % 3600 / 60);
  return `${Math.floor(s / 3600)} h${m ? ` ${m} min` : ''}`;
}

/* Text with `code` spans from the attention API, escaped, identifiers in mono. */
const md = (esc, text) => esc(text).replace(/`([^`]+)`/g, '<span class="mono">$1</span>');
const glyph = (g, tone) => g === 'dashed_ring' ? '<span class="dr" aria-hidden="true"></span>' : `<span class="now-g ${tone || ''}" aria-hidden="true">${GLYPH[g] || '·'}</span>`;
const serverNow = h => h.state.attention?.generated || h.snap()?.generated || Date.now() / 1000;

/* A runner name links to its row on its host page; every other entity to its one page. */
function href(h, kind, value) {
  if (kind === 'runner') {
    const r = list(h.snap()?.runners).find(x => x.name === value || x.neutral === value);
    if (r?.alias) return `#fleet/host/${encodeURIComponent(r.alias)}/runner/${encodeURIComponent(r.name)}`;
  }
  return window.CIFleetShell.entityHref(kind, value);
}
const link = (h, kind, value, label = value) => `<a class="mono" href="${h.esc(href(h, kind, value))}">${h.esc(label)}</a>`;

/* ------------------------------------------------------------------ data */
function selectedItem(route, att) {
  const items = list(att?.items);
  if (route.id) return items.find(i => i.id === route.id || list(i.incident_ids).includes(route.id)) || {kind: 'incident', id: route.id, incident_ids: [route.id], target: {route: 'incident', id: route.id}};
  return items.find(i => i.target?.route === 'incident') || null;
}
const incidentIds = item => item ? [...new Set([...(list(item.incident_ids).length ? item.incident_ids : [item.target?.id || item.id])])].filter(v => ID.test(v)) : [];
async function json(h, url) {
  const r = await fetch(url, {cache: 'no-store'});
  let data = null; try { data = await r.json(); } catch { /* non-JSON */ }
  if (!r.ok) throw new Error(data?.error || `HTTP ${r.status}`);
  return data;
}
async function refresh(h) {
  if (h.state.route.dest !== 'now') { clearInterval(S.timer); S.timer = null; return; } // left Now: stop polling
  if (S.busy) return;
  S.busy = true;
  try {
    const now = serverNow(h), ids = incidentIds(selectedItem(h.state.route, h.state.attention));
    const jobs = [json(h, '/api/journal?' + new URLSearchParams({source: 'control,recovery', decisions: '1', since: String(Math.floor(now - 86400)), limit: '25'}))
      .then(d => { S.recent = {rows: list(d.rows), incomplete: list(d.incomplete)}; }, e => { S.recent = {error: e.message}; })];
    for (const id of ids) {
      jobs.push(json(h, `/api/incidents/${id}`).then(d => { S.incidents.set(id, {incident: d.incident, actions: list(d.actions)}); }, e => { S.incidents.set(id, {error: e.message}); }));
      jobs.push(O().journalRows(u => json(h, u), {source: 'all', incident_id: id, limit: '50'}, 50)
        .then(d => { S.ijournal.set(id, {rows: d.rows}); }, e => { S.ijournal.set(id, {error: e.message}); }));
    }
    await Promise.allSettled(jobs);
    // Actions the incident links, and controls on its pool's runners since it opened: a plain start
    // is not linked to the incident it answers, but it is that incident's history all the same.
    const incidents = ids.map(id => S.incidents.get(id)?.incident).filter(Boolean);
    const opened = Math.min(...incidents.map(i => i.first_seen_at).filter(known));
    const runners = list(poolOf(h.snap(), selectedItem(h.state.route, h.state.attention), incidents[0])?.runners).slice(0, 4);
    const related = new Set();
    // One question for every runner of the pool: /api/journal matches a row naming any of the entities.
    if (runners.length) await O().journalRows(u => json(h, u), [['source', 'control,recovery'], ...runners.map(r => ['entity', `runner:${r}`]), ['decisions', '1'],
      ...(known(opened) ? [['since', String(Math.floor(opened))]] : []), ['limit', '40']], 40)
      .then(d => d.rows.filter(row => O().isActionRow(row)).forEach(row => related.add(row.action_id)), () => {});
    const linked = new Map(ids.flatMap(id => list(S.incidents.get(id)?.actions)).filter(a => ID.test(a.action_id || '')).map(a => [a.action_id, a]));
    await Promise.allSettled([...related].filter(id => !linked.has(id)).slice(0, 4).map(id => json(h, `/api/actions/${id}`).then(d => { if (d.action) linked.set(id, d.action); })));
    S.related.set(ids[0], [...linked.values()]);
    await Promise.allSettled([...linked.values()].slice(0, 6).map(a => O().journalRows(u => json(h, u), {source: 'all', action_id: a.action_id, limit: '50'}, 50)
      .then(d => S.alife.set(a.action_id, d.rows))));
  } finally { S.busy = false; }
  if (h.state.route.dest === 'now') h.renderRoute();
}

/* ------------------------------------------------------------------ list column */
/* What /api/attention names in `unavailable`, and what its absence can hide. */
const UNREAD = {operations: ['Operations', 'incidents'], coordination: ['The coordination inbox', 'requests'], journal: ['The action journal', 'in-flight actions'],
  supervisor: ['The recovery supervisor', 'its safety stop'], overflow: ["The overflow scaler's status", 'its spend stop'], lane: ['The lane batcher', 'its trip']};
function head(h, att) {
  const s = h.snap(), stale = !!h.state.error || (s && (s.fresh === false || h.num(s.age) > 20));
  const polled = h.state.fetchedAt ? `polled ${span((Date.now() - h.state.fetchedAt) / 1000)} ago` : 'not polled yet';
  const src = att?.sources, agents = src ? `${src.reporting} of ${src.expected}` : s ? `${Object.keys(s.agents || {}).length}` : '—';
  const agentsShort = src && src.reporting < src.expected;
  // The attention counts that are not jobs (the flow strip carries those): unknown is a dash, never 0.
  const c = att?.counts || {};
  const count = (n, one, many) => `<span class="mono">${h.esc(known(n) ? n : '—')}</span> ${n === 1 ? one : many}`;
  return `<div class="now-pad"><h1>Now</h1>
    <p class="now-line">${stale ? '<span class="orange-t">△ collector stale</span>' : '<span class="blue">●</span> collector live'} · ${h.esc(polled)} · <span class="${agentsShort ? 'orange-t' : ''}">${agentsShort ? '△ ' : ''}agents ${h.esc(agents)}</span>${att ? ` · <span class="${c.incidents ? 'orange-t' : ''}">◆ ${count(c.incidents, 'incident', 'incidents')}</span> · <a class="now-req" href="#coordination"><span class="dr"></span> ${count(c.requests, 'request', 'requests')}</a>` : ''}</p></div>`;
}

/* ------------------------------------------------------------------ where the work is */
const counted = v => Array.isArray(v) ? v.length : null;
const are = n => n === 1 ? 'is' : 'are';
/* The machines the running jobs are on: a Firecracker or AWS VM is its own machine, a lab runner's is its host. */
function machines(snap, running) {
  const by = new Map(list(snap?.runners).map(r => [r.name, r]));
  const fc = new Set(), aws = new Set(), lab = new Set();
  let unplaced = 0;
  for (const j of running) {
    const r = by.get(j.runner);
    if (FIRECRACKER.test(j.runner || '')) fc.add(j.runner);
    else if (r?.cloud) aws.add(j.runner);
    else { const host = r?.alias || j.host || r?.host || j.runner; if (host) lab.add(host); else unplaced++; }
  }
  return {fc: fc.size, aws: aws.size, lab: lab.size, total: fc.size + aws.size + lab.size, unplaced};
}
/* Waiting-for-a-runner jobs by the pool they ask for, the longest queue first (tie: the oldest wait). */
function queues(snap) {
  const by = new Map();
  for (const j of list(snap?.jobs?.waiting)) {
    const name = j.pool || '';
    (by.get(name) || by.set(name, {name, jobs: []}).get(name)).jobs.push(j);
  }
  return [...by.values()].map(g => {
    const waits = g.jobs.map(j => j.waited).filter(known), etas = g.jobs.map(j => j.eta).filter(known);
    return {...g, n: g.jobs.length, oldest: waits.length ? Math.max(...waits) : null, eta: etas.length ? Math.min(...etas) : null,
      pool: g.name ? list(snap?.pools).find(p => p.name === g.name) || null : null};
  }).sort((a, b) => b.n - a.n || (b.oldest || 0) - (a.oldest || 0) || a.name.localeCompare(b.name));
}
/* A pool's runners as the snapshot counts them: slots where a runner takes more than one job at a time. */
function poolLoad(p) {
  if (!p) return null;
  const slots = known(p.online_slots) && known(p.busy_slots) && p.online_slots !== p.online;
  const online = slots ? p.online_slots : p.online, busy = slots ? p.busy_slots : p.busy;
  if (!known(online) || !known(busy)) return null;
  return {online, busy: Math.min(online, busy), word: slots ? 'runner slot' : 'runner',
    off: known(p.registered) && known(p.online) ? Math.max(0, p.registered - p.online) : 0};
}
function flow(h) {
  const s = h.snap(), esc = h.esc;
  if (!s) return '';
  const blocked = counted(s.jobs?.blocked), waiting = counted(s.jobs?.waiting), running = counted(s.jobs?.running);
  const q = queues(s), waits = list(s.jobs?.waiting).map(j => j.waited).filter(known);
  const named = q.filter(g => g.name).length;
  const waitSub = waiting === null ? 'Not in this snapshot.' : !waiting ? 'Nothing is waiting for a runner.'
    : `${waits.length ? `Oldest ${wait(Math.max(...waits))}. ` : ''}${named ? `${plural(named, 'pool')} ${named === 1 ? 'has' : 'have'} a queue.` : 'No pool is recorded for them.'}`;
  const m = machines(s, list(s.jobs?.running));
  const parts = [[m.fc, 'Firecracker VM'], [m.lab, 'lab host'], [m.aws, 'AWS overflow VM']].filter(([n]) => n > 0).map(([n, w]) => plural(n, w));
  const runSub = running === null ? 'Not in this snapshot.' : !running ? 'Nothing is running.'
    : `${m.total ? `On ${plural(m.total, 'machine')}: ${parts.join(', ')}.` : ''}${m.unplaced ? ` ${m.unplaced} with no runner reported.` : ''}`.trim();
  // Finished: the snapshot carries the newest page of the recent window and the window's total.
  const done = Array.isArray(s.finished) ? s.finished : null, fp = s.finished_page || {};
  const total = known(fp.total) ? fp.total : counted(done);
  const mins = known(fp.since) && known(fp.until) && fp.until > fp.since ? Math.round((fp.until - fp.since) / 60) : null;
  const tally = status => list(done).filter(j => j.status === status).length;
  let doneSub = 'Outcomes are not in this snapshot.';
  if (done && !done.length) doneSub = 'Nothing finished in this window.';
  else if (done) {
    const passed = tally('success'), failed = tally('failure'), cancelled = tally('cancelled'), skipped = tally('skipped');
    const other = done.length - passed - failed - cancelled - skipped;
    doneSub = [`${passed} passed`, failed ? `<span class="orange-t">× ${failed} failed</span>` : '0 failed', cancelled ? `${cancelled} cancelled` : '', skipped ? `${skipped} skipped` : '', other > 0 ? `${other} other` : '']
      .filter(Boolean).join(' · ') + (known(total) && total > done.length ? `, of the latest ${done.length}` : '');
  }
  const box = (key, label, n, sub, to, hot) => `<a class="now-flow-box${hot ? ' hot' : ''}" href="${esc(to)}" data-key="flow-${key}"><span class="lbl">${esc(label)}</span><span class="mono now-n">${esc(n === null ? '—' : n)}</span><span class="now-flow-sub">${sub}</span></a>`;
  const sep = '<span class="now-flow-sep" aria-hidden="true">›</span>';
  return `<div class="lbl now-top-sec">Where the work is</div><nav class="now-flow" aria-label="Where the work is">${[
    box('blocked', 'Blocked upstream', blocked, blocked === null ? 'Not in this snapshot.' : 'Start when earlier jobs in their own run finish. Not a capacity problem.', '#jobs?state=blocked&group=pr'),
    box('waiting', 'Waiting for a runner', waiting, esc(waitSub), QUEUE, waiting > 0),
    box('running', 'Running', running, esc(runSub), '#fleet'),
    box('finished', mins ? `Finished, last ${mins} min` : 'Finished recently', total, doneSub, '#jobs/finished'),
  ].join(sep)}</nav>`;
}
/* The pool holding the most runner waits, with what the snapshot says about its runners. */
function bottleneck(h) {
  const s = h.snap(), esc = h.esc, q = queues(s);
  if (!q.length) return '';
  const top = q[0], all = q.reduce((n, g) => n + g.n, 0), load = poolLoad(top.pool);
  const poolA = name => name ? `<a class="mono" href="${esc(href(h, 'pool', name))}">${esc(name)}</a>` : 'no recorded pool';
  const said = [];
  if (top.name && !top.pool) said.push('The snapshot lists no pool by that name.');
  else if (top.pool?.scaler && load && !load.online) said.push('Its runners start on demand; none is online.');
  else if (load) {
    const noun = `online ${load.word}${load.online === 1 ? '' : 's'}`;
    const busy = !load.online ? (known(top.pool.registered) ? `None of its ${plural(top.pool.registered, 'registered runner')} is online` : 'None of its runners is online')
      : load.busy >= load.online ? (load.online === 1 ? `Its 1 ${noun} is busy` : `All ${load.online} ${noun} are busy`) : `${load.busy} of ${load.online} ${noun} ${are(load.busy)} busy`;
    said.push(`${busy}${load.online && load.off ? ` and ${load.off} ${are(load.off)} offline` : ''}.`);
  }
  if (top.eta !== null && known(s.generated)) said.push(top.eta > s.generated ? `The next runner frees in about ${span(top.eta - s.generated)}.` : 'The next runner is due to free now.');
  const lead = top.name ? `${poolA(top.name)} holds` : `Jobs with no recorded pool hold`;
  const rows = q.slice(0, 4).map(g => { const l = poolLoad(g.pool);
    return `<tr><td>${poolA(g.name)}</td><td class="mono">${esc(g.n)}</td><td class="mono">${l ? esc(`${l.busy} of ${l.online} busy`) : '—'}</td><td class="mono">${g.oldest === null ? '—' : esc(wait(g.oldest))}</td></tr>`; }).join('');
  const more = q.length - 4;
  return `<section class="now-bn" aria-label="The bottleneck" data-key="now-bottleneck"><div class="now-bn-say"><div class="lbl">The bottleneck</div>
    <p class="now-bn-lead">${lead} <span class="mono">${esc(top.n)}</span> of the <span class="mono">${esc(all)}</span> runner waits.</p>${said.length ? `<p class="now-d">${esc(said.join(' '))}</p>` : ''}
    <div class="now-btns"><a class="btn primary" href="${esc(top.name ? `${QUEUE}&pool=${encodeURIComponent(top.name)}` : QUEUE)}">Open the queue</a>${top.name ? `<a class="btn" href="${esc(window.CIFleetShell.entityHref('pool', top.name))}">Open the pool</a>` : ''}</div></div>
    <div class="now-bn-t"><table><thead><tr><th>Pool</th><th>Waiting</th><th>Runners</th><th>Oldest</th></tr></thead><tbody>${rows}</tbody></table>${more > 0 ? `<a class="now-meta-link" href="${esc(QUEUE)}">${esc(plural(more, 'more pool'))} with a queue</a>` : ''}</div></section>`;
}
const ROUTE_HREF = {recovery_policy: '#settings/recovery', runner: '#fleet/runners', overflow: '#capacity/overflow', lane: '#prs/lane', operations: '#settings/sources', settings: '#settings'};
function itemHref(h, item) {
  const t = item.target || {};
  if (t.route === 'incident') return '#now/incident/' + encodeURIComponent(t.id || item.id);
  if (t.route === 'request') return window.CIFleetShell.entityHref('request', t.id);
  return ROUTE_HREF[item.route || t.route] || '#now';
}
/* Which group an item belongs to: it holds jobs, it is automation that stopped itself, or it is neither. */
const groupOf = item => list(item.job_ids).length || item.pool || item.kind === 'selector_unsatisfiable' ? 'stopping' : STOPS.has(item.kind) ? 'automation' : 'housekeeping';
/* The list's rows: blocking first, then warnings, then the rest, each in the order the collector gave;
   the unclaimed-activity findings of one host are one row. */
const matches = (item, text) => !text || `${item.title} ${item.detail} ${item.pool || ''}`.toLowerCase().includes(text.toLowerCase());
/* With a search, only the items it matches: a host's row then counts and lists its matching findings. */
function rowsOf(att, text = '') {
  const items = list(att?.items).filter(i => i.kind !== 'caveat' && matches(i, text)).map((item, n) => ({item, n}))
    .sort((a, b) => (SEVERITY[a.item.severity] ?? 3) - (SEVERITY[b.item.severity] ?? 3) || a.n - b.n).map(x => x.item);
  const rows = [], folds = new Map();
  for (const item of items) {
    const group = groupOf(item);
    if (item.kind !== 'unclaimed_activity') { rows.push({group, items: [item]}); continue; }
    const key = `${group}:${String(item.title || '').replace(/`/g, '')}`;   // the title names the host
    let row = folds.get(key);
    if (!row) { row = {group, key, items: []}; folds.set(key, row); rows.push(row); }
    row.items.push(item);
  }
  return rows;
}
function needsYou(h, att, sel) {
  if (!att) return `<div class="lbl now-sec">Needs you</div><p class="now-empty">${h.state.attentionError ? `Attention is unavailable: the collector did not answer /api/attention (${h.esc(h.state.attentionError)}).` : 'Loading…'}</p>`;
  const notices = list(att.items).filter(i => i.kind === 'caveat');
  const unavailable = list(att.unavailable).map(n => { const [name, missing] = UNREAD[n] || [n[0].toUpperCase() + n.slice(1), 'items'];
    return `<div class="now-notice"><span class="now-g orange">△</span> ${h.esc(name)} could not be read; the list below may be missing ${h.esc(missing)}. <a href="#settings/sources">Sources</a></div>`; }).join('');
  const all = rowsOf(att, S.text), shown = S.show === 'all' ? all : all.filter(r => r.group === S.show);
  const quality = i => i.quality && i.quality !== 'fresh' ? `<span class="now-q">evidence ${h.esc(i.quality)}</span>` : '';
  const current = i => sel && i.id === sel.id;
  const rows = shown.map(row => {
    const i = row.items[0], n = row.items.length;
    if (n === 1) return `<a class="now-item${current(i) ? ' on' : ''}" href="${h.esc(itemHref(h, i))}"${current(i) ? ' aria-current="true"' : ''} data-key="att-${h.esc(i.id)}">${glyph(i.glyph, i.tone)}<span><span class="now-t">${md(h.esc, i.title)}</span><span class="now-d">${md(h.esc, i.detail)}</span>${quality(i)}</span></a>`;
    // One row for a host's findings: it leads to the first, and lists each with its own link.
    return `<div class="now-item now-fold${row.items.some(current) ? ' on' : ''}" data-key="att-fold-${h.esc(row.key)}">${glyph(i.glyph, i.tone)}<span class="now-grow"><a class="now-fold-main" href="${h.esc(itemHref(h, i))}"${current(i) ? ' aria-current="true"' : ''}><span class="now-t">${md(h.esc, i.title)} · <span class="mono">${n}</span> findings</span><span class="now-d">${md(h.esc, i.detail)} <span class="now-more">and ${n - 1} more</span></span></a>
      <details class="now-fold-all" data-key="att-fold-all-${h.esc(row.key)}"><summary>Each of the ${n} findings</summary><ul>${row.items.map(x => `<li><a href="${h.esc(itemHref(h, x))}"${current(x) ? ' aria-current="true"' : ''} data-key="att-${h.esc(x.id)}">${md(h.esc, x.detail || x.title)}</a>${quality(x)}</li>`).join('')}</ul></details></span></div>`;
  }).join('');
  const seg = `<div class="now-segrow"><div class="seg fseg" role="group" aria-label="Show">${SHOWS.map(([k, label]) =>
    `<button type="button" data-act="now-show" data-v="${k}" aria-pressed="${S.show === k}">${h.esc(label)} <span class="mono">${k === 'all' ? all.length : all.filter(r => r.group === k).length}</span></button>`).join('')}</div><input class="fsearch" id="now-search" type="search" value="${h.esc(S.text)}" placeholder="Search these items" aria-label="Search attention items" autocomplete="off" spellcheck="false" maxlength="256"></div>`;
  const clear = '<button type="button" class="flink" data-act="now-clear-search">Clear search</button>';
  const empty = S.text && !all.length && rowsOf(att).length ? `No item matches the search. ${clear}`
    : S.text && all.length ? `Nothing in this group matches the search. <button type="button" class="flink" data-act="now-show" data-v="all">Show all ${all.length}</button> ${clear}`
    : all.length ? `Nothing in this group right now. <button type="button" class="flink" data-act="now-show" data-v="all">Show all ${all.length}</button>`
    : list(att.unavailable).length ? 'Nothing listed, but a source could not be read: this is not a clean bill of health.' : 'Nothing needs a person right now.';
  return `${unavailable}${notices.map(n => `<a class="now-notice" href="${h.esc(itemHref(h, n))}">${glyph(n.glyph, n.tone)} <span><strong>${h.esc(n.title)}</strong> ${h.esc(n.detail)}</span></a>`).join('')}
    <div class="lbl now-sec">Needs you</div>${seg}
    <div class="now-list">${rows || `<p class="now-empty">${empty}</p>`}</div>`;
}
function inFlight(h, att) {
  const who = h.state.who?.login;
  const mine = list(att?.in_flight).filter(a => !who || a.actor === who);
  if (!mine.length) return '';
  return `<div class="now-sec now-split"><span class="lbl">In flight</span><span class="now-meta">${who ? 'your actions' : 'all actions'}</span></div><div class="now-list">${mine.map(a =>
    `<div class="now-item flat" data-key="fl-${h.esc(a.action_id)}">${glyph(a.glyph, a.tone)}<span class="now-grow"><span class="now-split"><span class="now-t sm">${h.esc(a.title)}</span><a class="mono now-id" href="${h.esc(window.CIFleetShell.entityHref('action', a.action_id))}">${h.esc(a.short_id || O().shortAction(a.action_id))}</a></span><span class="now-d"><span class="violet-t">${h.esc(a.state_text)}</span>${a.detail ? ' ' + h.esc(a.detail) : ''}</span></span></div>`).join('')}</div>`;
}
function waiting(h, att) {
  const w = att?.waiting;
  if (!w) return '';
  const classes = list(w.by_class).filter(c => c.count > 0);
  const bar = classes.map(c => `<span class="now-bar ${h.esc(c.tone)}" style="flex:${Number(c.count)}" title="${h.esc(`${c.count} ${c.label}`)}"></span>`).join('');
  return `<div class="now-sec now-split"><span class="lbl">Waiting jobs</span><span class="mono now-meta">${h.esc(w.total)}</span></div>
    <div class="now-waiting">${w.total ? `<div class="now-bars">${bar}</div>` : ''}<div class="now-legend">${classes.map(c => `<span><span class="mono now-ink">${h.esc(c.count)}</span> ${h.esc(c.label)}</span>`).join('') || '<span>Nothing is waiting.</span>'}<a href="#jobs/waiting">${w.total ? `All ${h.esc(w.total)} waiting jobs` : 'Jobs'}</a></div></div>`;
}
/* Pools whose runners all sit on one physical host (DESIGN.md "Single-host pool"). */
function singleHostPools(snap) {
  const where = new Map(list(snap?.runners).map(r => [r.name, r.cloud ? 'aws' : r.alias || r.host]));
  return list(snap?.pools).filter(p => !p.scaler && list(p.runners).length && list(p.used_by).length)
    .map(p => ({pool: p.name, hosts: [...new Set(list(p.runners).map(r => where.get(r)).filter(Boolean))]}))
    .filter(p => p.hosts.length === 1);
}
function alsoWorth(h, att) {
  const s = h.snap();
  if (!s) return '';
  const rows = [];
  const covered = new Set(list(att?.items).map(i => i.pool).filter(Boolean));
  for (const p of singleHostPools(s).filter(p => !covered.has(p.pool))) rows.push(`<span class="now-g orange">△</span> Single-host pool <a class="mono" href="${h.esc(href(h, 'pool', p.pool))}">${h.esc(p.pool)}</a>: only ${h.esc(p.hosts[0])} carries it`);
  const unclaimed = h.num(s.counts?.unclaimed_activity) || window.CIFleetCoordination?.attention?.(h.coordination.state) || 0;
  if (unclaimed) rows.push(`<span class="now-g orange">△</span> <a href="#coordination/occupancy">Unclaimed activity on ${h.esc(plural(unclaimed, 'host'))}</a>`);
  const prs = h.num(s.counts?.prs_attention);
  if (prs) rows.push(`<span class="now-g orange">◆</span> <a href="#prs">${h.esc(prs === 1 ? '1 PR needs' : `${prs} PRs need`)} attention</a>`);
  const drift = list(s.drift).filter(f => f.severity !== 'info');
  if (drift.length) rows.push(`<span class="now-g orange">△</span> <a href="#fleet/drift">${h.esc(plural(drift.length, 'drift finding'))}</a>`);
  if (!rows.length) return '';
  return `<div class="lbl now-sec">Also worth a look</div><div class="now-rows">${rows.map(r => `<div class="now-row">${r}</div>`).join('')}</div>`;
}
function recent(h) {
  const r = S.recent, OP = O();
  let body;
  if (!r) body = '<div class="now-row dim">Loading…</div>';
  else if (r.error) body = `<div class="now-row"><span class="now-g orange">△</span> Journal unavailable: ${h.esc(r.error)}</div>`;
  else {
    const rows = r.rows.filter(OP.isActionRow).slice(0, 5);
    body = rows.map(row => `<a class="now-row now-act" href="${h.esc(window.CIFleetShell.entityHref('action', row.action_id))}" data-key="ra-${h.esc(row.id)}"><span class="mono dim2">${h.esc(hhmm(row.at))}</span>${vglyph(row.verification)}<span>${h.esc(OP.rowTitle(row))} · ${h.esc(OP.outcomeWord(row.kind, row.verification, OP.rowState(row)))}</span></a>`).join('') || '<div class="now-row dim">No actions in the last 24 h.</div>';
  }
  return `<div class="now-sec now-split"><span class="lbl">Recent actions · 24 h</span><a class="now-meta-link" href="#journal">Journal</a></div><div class="now-rows">${body}</div>`;
}
const vglyph = v => v === 'pending' ? '<span class="dr" aria-label="not yet verified"></span>' : v === 'verified' ? '<span class="now-g blue" aria-label="verified">✓</span>' : v === 'refused' || v === 'failed' ? `<span class="now-g orange" aria-label="${v}">×</span>` : '<span class="now-g dim2" aria-hidden="true">–</span>';

/* ------------------------------------------------------------------ detail pane: the incident page */
function poolOf(snap, item, incident) {
  const pools = list(snap?.pools);
  if (item?.pool) { const p = pools.find(x => x.name === item.pool); if (p) return p; }
  const labels = list(incident?.resource?.labels).slice().sort().join(',');
  return labels ? pools.find(p => list(p.labels).filter(l => l !== 'self-hosted').sort().join(',') === labels || list(p.labels).slice().sort().join(',') === labels) || null : null;
}
function facts(h, item, incidents, now) {
  const OP = O(), snap = h.snap(), first = incidents[0], pool = poolOf(snap, item, first);
  const rows = [];
  if (pool) rows.push(['Pool', `${link(h, 'pool', pool.name)} · registered ${h.esc(pool.registered)} · online ${h.esc(pool.online)}`]);
  const out = new Map(list(pool?.out).map(o => [o.runner, o]));
  if (pool) for (const name of list(pool.runners).filter(r => !out.has(r)).slice(0, 3)) {
    const r = list(snap?.runners).find(x => x.name === name);
    rows.push(['Runner', `${link(h, 'runner', name)}${r?.alias ? ` on ${link(h, 'host', r.alias)}` : ''}, ${h.esc(!r ? 'not in the snapshot' : r.online ? (Number(r.busy) > 0 ? 'online, busy' : 'online, idle') : 'offline')}`]);
  }
  if (pool) for (const o of list(pool.out).slice(0, 3)) rows.push(['Runner', `${link(h, 'runner', o.runner)}${o.where ? ` on ${link(h, 'host', o.where)}` : ''}, ${h.esc(o.state === 'offline' && list(snap?.runners).find(r => r.name === o.runner)?.kind ? 'VM stopped' : o.state)}${o.known ? `<span class="now-sub">${h.esc(o.known)}</span>` : ''}`]);
  else if (first?.resource?.agent) {
    const agent = first.resource.agent, a = snap?.agents?.[agent];
    rows.push(['Host', `${link(h, 'host', agent)}${a ? ` · last report ${h.esc(span(a.age))} ago` : ''}`]);
  } else if (first?.resource?.vm) rows.push(['Runner', link(h, 'runner', first.resource.vm)]);
  const jobs = list(item?.job_ids).length ? list(item.job_ids) : incidents.flatMap(i => list(i.impact?.jobs).map(j => j[2]));
  const since = incidents.flatMap(i => Object.values(i.impact?.ready_since || {})).filter(known);
  if (jobs.length) rows.push(['Waiting', `<a href="#jobs/waiting">${h.esc(plural(jobs.length, 'job'))}</a>${since.length ? `, oldest ${h.esc(span(now - Math.min(...since)))}` : ''}`]);
  else if (incidents.some(i => known(i.impact?.ready_jobs))) rows.push(['Waiting', h.esc(plural(incidents.reduce((n, i) => n + (i.impact?.ready_jobs || 0), 0), 'ready job'))]);
  const prs = [...new Map(incidents.flatMap(i => list(i.impact?.prs)).map(([repo, n]) => [`${repo}#${String(n).replace(/^#/, '')}`, [repo, String(n).replace(/^#/, '')]])).values()];
  if (prs.length) {
    const main = prs[0][0];
    rows.push(['PRs held', prs.map(([repo, n]) => `<a class="mono" href="${h.esc(window.CIFleetShell.entityHref('pr', `${repo}#${n}`))}">${h.esc(repo === main ? `#${n}` : `${repo.split('/').pop()} #${n}`)}</a>`).join(' · ')]);
  }
  const hostName = window.CIFleetCapacity?.hostNames?.(snap, h.capacity.state.inventory, h.supervisor.state.data);
  const physical = [...new Set(incidents.flatMap(i => OP.physicalHosts(i, v => hostName?.get?.(v) || v)))];
  const hosts = physical.length ? physical : pool ? [...new Set(list(pool.out).map(o => o.where).concat(list(snap?.runners).filter(r => list(pool.runners).includes(r.name)).map(r => r.alias)).filter(Boolean))] : [];
  if (hosts.length) rows.push(['Coverage', hosts.length === 1 ? `<span class="orange-t">△ one physical host</span> · ${link(h, 'host', hosts[0])}` : `${h.esc(hosts.length)} physical hosts`]);
  const sup = h.supervisor.state.data, mode = sup?.policy?.mode;
  const runners = OP.eligible(snap, first?.resource?.labels) || [];
  const guard = coverage(h, item, runners);
  rows.push(['Recovery', sup ? `${h.esc(mode === 'guarded' ? 'Guarded' : mode === 'paused' ? 'Paused' : 'Observe only')}. ${guard ? `Covers ${h.esc(guard.name)}.` : 'Not covered by guarded recovery.'}` : 'Recovery policy unavailable.']);
  rows.push(['Evidence', `${h.esc(first?.evidence_quality || 'unknown')} · evaluated ${h.esc(span(now - first?.last_evaluated_at))} ago`]);
  return `<dl class="now-facts">${rows.map(([k, v]) => `<dt>${h.esc(k)}</dt><dd>${v}</dd>`).join('')}</dl>`;
}
/* The guarded-recovery resource that covers the item's runner, if any (Settings › Recovery policy). */
function coverage(h, item, runners) {
  const resources = list(h.supervisor.state.data?.resources).concat(list(h.recovery.state.resources));
  const names = new Set([item?.control?.runner, item?.control?.target, ...runners.map(r => r.name), ...runners.map(r => r.vm)].filter(Boolean));
  return resources.find(r => names.has(r.name) || names.has(r.vm) || names.has(r.runner)) || null;
}
function nextAction(h, item, incident) {
  const OP = O(), [, , , owner, steps] = OP.definition(incident?.kind);
  const c = item?.control, runners = OP.eligible(h.snap(), incident?.resource?.labels) || [];
  const guard = c ? coverage(h, item, runners) : null;
  const title = c ? (guard ? `Guarded start of ${c.runner || c.target}` : c.title || `${c.action} ${c.target}`) : steps[0];
  // Why it is stopped, when the pool says (the watchdog's deferral), then what the review shows.
  const deferred = list(poolOf(h.snap(), item, incident)?.out).map(o => o.known).find(Boolean);
  const why = deferred ? deferred[0].toUpperCase() + deferred.slice(1) + '. ' : '';
  const plan = c ? why + (guard ? 'The review shows the supervisor\'s checklist before anything is sent.' : 'Start it and watch pickup; the review shows exactly what is sent.') : steps.slice(1).join(' ');
  const second = incident?.kind === 'selector_unsatisfiable' || list(item?.job_ids).length ? '<a class="btn" href="#jobs/waiting">Open waiting jobs</a>' : '';
  const primary = c ? `<button type="button" class="btn primary now-primary" data-act="now-start" data-item="${h.esc(item.id)}">Review ${h.esc(c.action === 'start_vm' || c.action === 'start_service' ? 'start' : c.action.replace(/_/g, ' '))}</button>`
    : ['pool_saturated', 'capacity_single_host'].includes(incident?.kind) ? '<a class="btn primary now-primary" href="#capacity/planner">Compare a capacity change</a>'
    : incident?.kind === 'agent_silent' ? `<a class="btn primary now-primary" href="${h.esc(href(h, 'host', incident.resource?.agent || ''))}">Open ${h.esc(incident.resource?.agent || 'host')}</a>`
    : incident?.kind === 'selector_unsatisfiable' ? '' : '<a class="btn primary now-primary" href="#fleet">Open the fleet</a>';
  return `<div class="lbl now-sub-head">Next useful action</div><div class="now-next"><div class="now-t sm">${h.esc(title)}</div><div class="now-d">${h.esc(plan)}</div><div class="now-owner">Owner: ${h.esc(owner)}.</div></div>${primary || second ? `<div class="now-btns">${primary}${second}</div>` : ''}`;
}
function incidentJournal(h, ids, incidents) {
  const OP = O();
  const actions = new Map([...incidents.flatMap(i => list(S.incidents.get(i.incident_id)?.actions)), ...list(S.related.get(ids[0]))].map(a => [a.action_id, a]));
  const rows = ids.flatMap(id => list(S.ijournal.get(id)?.rows));
  const errors = ids.map(id => S.ijournal.get(id)?.error).filter(Boolean);
  const seen = new Set(), entries = [];
  for (const a of actions.values()) entries.push({at: a.created_at, action: a});
  let quiet = 0;
  for (const r of rows) {
    if (seen.has(r.id)) continue; seen.add(r.id);
    if (r.action_id && actions.has(r.action_id)) continue;   // shown in its action's lifecycle
    if (OP.routine(r)) { quiet++; continue; }
    entries.push({at: r.at, row: r});
  }
  entries.sort((a, b) => (b.at || 0) - (a.at || 0));
  const busyOf = a => { const r = list(h.snap()?.runners).find(x => x.name === a.target?.target); return r ? Number(r.busy) > 0 : null; };
  const body = entries.map(e => {
    if (e.action) {
      const a = e.action, life = OP.lifecycle(a, S.alife.get(a.action_id), {busy: busyOf(a)});
      const pending = life.some(s => s.tone === 'pending');
      return `<div class="now-jr" data-key="ja-${h.esc(a.action_id)}"><div class="now-split"><span>${pending ? '<span class="dr"></span>' : '<span class="now-g blue">✓</span>'} ${h.esc(actionTitle(a))}</span><a class="mono now-id" href="${h.esc(window.CIFleetShell.entityHref('action', a.action_id))}">${h.esc(OP.shortAction(a.action_id))}</a></div>
        <div class="now-life mono">${life.map(s => `<span>${h.esc(s.at ? hms(s.at) : '—')}</span><span class="${s.tone === 'pending' ? 'violet-t' : s.tone === 'refused' ? 'orange-t' : ''}">${s.tone === 'done' ? '<span class="blue">✓</span> ' : s.tone === 'refused' ? '<span class="orange">×</span> ' : ''}${h.esc(s.text)}</span>`).join('')}</div></div>`;
    }
    const r = e.row;
    return `<div class="now-jr now-jrow" data-key="jr-${h.esc(r.id)}"><span class="mono dim2">${h.esc(hhmm(r.at))}</span><span>${h.esc(r.kind === 'incident_opened' ? 'Incident opened by the detector' : OP.rowTitle(r))}</span></div>`;
  }).join('');
  const first = ids[0];
  return `<div class="now-split now-sub-head"><span class="lbl">Journal · this incident</span>${first ? `<a class="now-meta-link" href="#journal/incident/${h.esc(first)}">Open</a>` : ''}</div>
    <div class="now-journal">${errors.length ? `<div class="now-jr"><span class="now-g orange">△</span> Journal unavailable: ${h.esc(errors[0])}</div>` : ''}${body || (errors.length ? '' : '<div class="now-jr dim">Loading…</div>')}${quiet ? `<div class="now-jr dim2">${h.esc(plural(quiet, 'routine evidence update'))} not listed one by one.</div>` : ''}</div>`;
}
function actionTitle(a) {
  const verbs = {drain: 'Drain', resume: 'Resume', start_vm: 'Start VM', start_service: 'Start service', cancel_run: 'Cancel run', delete_runner: 'Delete runner'};
  return `${a.transport === 'guarded_v2' ? 'Guarded start of' : verbs[a.action] || String(a.action || 'Action').replace(/_/g, ' ')} ${a.target?.target ?? ''}`.trim();
}
function detail(h, item, now) {
  const OP = O(), ids = incidentIds(item);
  if (!item) {
    const last = list(S.recent?.rows)[0];
    return `<section class="now-detail" aria-label="Incident"><div class="lbl">Cause and impact</div><h2 class="now-h2">Nothing to act on right now</h2><p class="now-d">No incident is open. An empty list is only as complete as the sources behind it (Settings › Sources).</p>${last ? `<p class="now-d">Most recent: ${h.esc(OP.rowTitle(last))} <span class="mono dim2">${h.esc(hhmm(last.at))}</span></p>` : ''}</section>`;
  }
  const got = ids.map(id => S.incidents.get(id)), incidents = got.map(g => g?.incident).filter(Boolean);
  const failed = got.find(g => g?.error);
  if (!incidents.length) return `<section class="now-detail" aria-label="Incident">${failed ? `<p class="now-notice"><span class="now-g orange">△</span> Incident unavailable: ${h.esc(failed.error)}</p>` : '<p class="now-d">Loading the incident…</p>'}</section>`;
  const i = incidents[0], since = Math.min(...incidents.map(x => x.first_seen_at).filter(known));
  const open = i.lifecycle === 'open';
  const g = item.glyph ? (GLYPH[item.glyph] || '◆') : (i.severity === 'blocking' ? '◆' : '△');
  const repos = [...new Set(incidents.map(x => x.scope?.repo || x.resource?.repo).filter(Boolean))];
  const title = item.headline || OP.headlineOf(i);
  const prior = incidents.map(x => x.previous_incident_id).filter(Boolean);
  return `<section class="now-detail" aria-label="Incident" aria-live="polite" data-key="inc-${h.esc(i.incident_id)}">
    <div class="now-chips"><span class="chip orange">${h.esc(g)} ${h.esc(OP.kindWord(i.kind))}</span><span class="chip">${open ? `Open ${h.esc(span(now - since))}` : h.esc(i.lifecycle)}</span><span class="chip">since ${h.esc(hhmm(since))}</span></div>
    <h2 class="now-h2">${md(h.esc, title)}</h2>
    <p class="now-line">${repos.map(r => h.esc(r)).join(' · ')}${repos.length ? ' · ' : ''}incident ${incidents.map(x => `<span class="mono" title="${h.esc(x.incident_id)}">${h.esc(OP.shortIncident(x.incident_id))}</span>`).join(', ')}${failed ? ' · <span class="orange-t">△ one linked incident could not be read</span>' : ''}</p>
    <div class="now-cols"><div>
      <div class="lbl now-sub-head">Cause and impact</div>${facts(h, item, incidents, now)}
      ${nextAction(h, item, i)}
      <details class="now-evidence"><summary>Recorded evidence</summary><dl class="now-facts">${[['Incident', i.incident_id], ['First seen', h.fmtStamp(i.first_seen_at)], ['Last confirmed', h.fmtStamp(i.last_confirmed_at)], ['Clear reason', i.clear_reason || 'not cleared'], ['Operator intent', i.evidence?.operator_intent || 'unknown'], ['Qualification', i.evidence?.qualification || 'not established']].map(([k, v]) => `<dt>${h.esc(k)}</dt><dd class="mono">${h.esc(v)}</dd>`).join('')}</dl>${prior.length ? `<p class="now-d">Prior episode: ${prior.map(p => `<a class="mono" href="#now/incident/${h.esc(p)}">${h.esc(OP.shortIncident(p))}</a>`).join(', ')}</p>` : ''}<pre class="now-json">${h.esc(JSON.stringify(incidents.map(x => ({resource: x.resource, evidence: x.evidence, impact: x.impact})), null, 2))}</pre></details>
    </div><div>${incidentJournal(h, ids, incidents)}</div></div></section>`;
}

/* ------------------------------------------------------------------ actions */
async function reviewStart(el, h) {
  const att = h.state.attention, item = list(att?.items).find(i => i.id === el.dataset.item), c = item?.control;
  if (!c) return;
  const snap = h.snap(), runner = list(snap?.runners).find(r => r.name === c.runner || r.vm === c.target);
  const host = runner?.alias || runner?.host || '';
  const pool = poolOf(snap, item, null);
  const who = h.state.who ? `${h.state.who.login} · human · ${h.coordination.state.session || ''}` : 'not signed in';
  const waitingN = list(item.job_ids).length;
  let resources = null, unreadable = '';
  try { resources = list((await h.getJSON('/api/recovery/resources')).resources); } catch (e) { unreadable = e.message || 'unavailable'; }
  const guard = list(resources).find(r => [c.runner, c.target].includes(r.name) || [c.runner, c.target].includes(r.vm));
  const base = [['Target', `VM ${c.target} · runner ${c.runner || '?'}${host ? ' · ' + host : ''}`],
    ['Now', `${runner ? (runner.online ? 'online' : 'VM stopped') : 'not in the snapshot'}${pool ? ` · pool ${pool.name} ${pool.online} of ${pool.registered} online` : ''}`],
    ['After', waitingN ? `${plural(waitingN, 'waiting job')} can be picked up once it is online; Forgejo decides which runner takes each.` : 'One more runner online for this pool.']];
  if (guard) {
    let plan;
    try { plan = await h.getJSON('/api/recovery/plan?resource_id=' + encodeURIComponent(guard.resource_id)); } catch (e) { h.toast(`Recovery plan unavailable: ${e.message}`, 'err'); return; }
    const refusals = list(plan.refusals);
    h.sheet({title: `Guarded start of ${c.runner || c.target}?`,
      desc: `The supervisor's owner on ${host || 'the host'} starts the VM only if every check below still holds when it claims the request. Nothing running is touched; a start is not a recovery until the runner is observed online and picks up a job.`,
      facts: [...base, ['Checklist', plan.eligible ? 'every check holds' : refusals.join(' · ') || 'refused'], ['Plan valid until', h.fmtStamp(plan.valid_until)], ['Path', '/api/recovery/start · guarded'], ['Signed as', who]],
      reasonRequired: true, confirm: 'Request guarded start',

      run: async (reason, token) => {
        if (!plan.eligible) return {ok: false, message: 'refused: ' + (refusals.join(', ') || 'the plan is not eligible')};
        await h.recovery.submit(reason, token, h.state.who?.login, plan);
        const r = h.recovery.state;
        return r.result ? {ok: true, message: String(r.result.state || 'recorded').replace(/_/g, ' '), action_id: r.result.action_id} : {ok: false, message: r.error || 'unresolved'};
      }});
    return;
  }
  if (resources === null) {
    // Coverage decides which start is allowed: a guarded start for a covered runner, the plain one only
    // for an uncovered runner. Unread, neither is offered.
    h.sheet({title: `${c.title || 'Start VM ' + c.target}?`,
      desc: `Whether guarded recovery covers ${c.runner || c.target} could not be read, so neither the guarded nor the plain start is offered. Try again once the recovery view answers.`,
      facts: [...base, ['Recovery coverage', `unknown: ${unreadable}`], ['Signed as', who]],
      confirm: 'Request start', blocked: `Recovery coverage is unknown (${unreadable}); the start is disabled.`,
      run: async () => ({ok: false, refused: true, message: 'recovery coverage is unknown; nothing was requested'})});
    return;
  }
  h.sheet({title: `${c.title || 'Start VM ' + c.target}?`,
    desc: `Asks the ${host || 'owning'} agent to start the stopped VM ${c.target}. It is not covered by guarded recovery, so this is a plain start: nothing checks headroom first, and nothing running is touched.`,
    facts: [...base, ['Path', `/api/control ${c.action} via the ${host || 'host'} agent`], ['Signed as', who]],
    confirm: 'Request start',
    run: async (reason, token) => {
      const r = await h.post('/api/control', {action: c.action, target: c.target, reason}, token);
      const ok = r.data?.ok === true;
      return {ok, message: ok ? r.data.result : (r.data?.error || `HTTP ${r.status}`), action_id: r.data?.action_id};
    }});
}

function render(route, h) {
  const att = h.state.attention, sel = selectedItem(route, att), now = serverNow(h);
  // The attention list can arrive after navigation: fetch a newly selected incident at once, not at the next tick.
  if (incidentIds(sel).some(id => !S.incidents.has(id)) && !S.busy) setTimeout(() => refresh(h), 0);
  // The list view opens with where the work is; an incident page keeps its list column as it was.
  const top = route.id ? '' : `<div class="now-top">${head(h, att)}${flow(h)}${bottleneck(h)}</div>`;
  return `<div class="now-page" data-key="now-root">${top}<div class="now-body"><section class="now-listcol" aria-label="Needs a person">${route.id ? head(h, att) : ''}${needsYou(h, att, sel)}${inFlight(h, att)}${waiting(h, att)}${alsoWorth(h, att)}${recent(h)}</section>${detail(h, sel, now)}</div></div>`;
}

window.CIFleetPages = window.CIFleetPages || {};
window.CIFleetPages.now = {
  render,
  act: {
    'now-start': (el, h) => { reviewStart(el, h); },
    // The group shown is part of the list's address, so it can be linked and reloaded; an incident page
    // keeps its own address and only remembers the choice for the way back.
    'now-show': (el, h) => {
      S.show = SHOWS.some(([k]) => k === el.dataset.v) ? el.dataset.v : 'all';
      if (!h.state.route.id) h.setQuery?.('#now', address());
      h.renderRoute();
    },
    'now-clear-search': (el, h) => { S.text = ''; if (!h.state.route.id) h.setQuery?.('#now', address()); h.renderRoute(); const box = globalThis.document?.getElementById?.('now-search'); if (box) box.value = ''; },
  },
  input(e, h) {
    if (e.target.id !== 'now-search') return false;
    S.text = e.target.value.slice(0, 256);
    if (!h.state.route.id) h.setQuery?.('#now', address());
    h.renderRoute();
    return true;
  },
  onRoute(route, h) {
    if (!route.id) { S.show = showOf(route.query); S.text = textOf(route.query); }
    refresh(h);
    if (!S.timer) S.timer = setInterval(() => { if (!document.hidden) refresh(h); }, POLL_MS);
  },
};
})();
