'use strict';
/* Journal destination (docs/web/DESIGN.md; renderings S10 in docs/web/renderings/png; styles in page-<dest>.css).
 *
 * Page-module contract (see app.js renderRoute):
 *   window.CIFleetPages.journal = {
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
 * One history (DESIGN.md §2.3, S10): GET /api/journal with source=… is the unified journal, one row
 * shape for every store the collector keeps. #journal is the filtered stream; #journal/action/<id>
 * is the action page in the detail pane; #journal/incident/<id> is the stream filtered to that
 * incident. Pages are frozen by the server's cursor: polling refreshes only the newest page. */
(() => {
const O = () => window.CIFleetOperations;
const list = v => Array.isArray(v) ? v : [];
const known = v => typeof v === 'number' && Number.isFinite(v);
const ID = /^[0-9a-f]{32}$/;
const POLL_MS = 5000;
const RANGES = [['1h', 'Last hour', 3600], ['24h', 'Last 24 h', 86400], ['7d', 'Last 7 days', 604800], ['30d', 'Last 30 days', 2592000], ['all', 'All retained', 0]];
const KINDS = ['host', 'runner', 'pool', 'job', 'pr', 'incident', 'hold', 'request', 'action', 'vm', 'run', 'plan', 'app'];
const clock = new Intl.DateTimeFormat([], {hourCycle: 'h23', hour: '2-digit', minute: '2-digit'});
const clockS = new Intl.DateTimeFormat([], {hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit'});
const day = new Intl.DateTimeFormat([], {month: 'short', day: 'numeric'});
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;

const J = {
  f: {sources: [], decisions: false, entity: '', range: '24h', unverified: false},
  entity: null, entityError: '',        // the entity text resolved to a query, or why it could not be
  page: null, key: '', cursor: '', back: [], loading: false,
  picked: '',                           // a non-action row shown in the detail pane
  actions: new Map(), alife: new Map(), around: new Map(),
  timer: null,
};
const serverNow = h => h.state.attention?.generated || h.snap()?.generated || Date.now() / 1000;
const isAction = route => String(route.legacyHash || '').startsWith('#action/') && ID.test(route.id || '');
const incidentFilter = route => String(route.legacyHash || '').startsWith('#journal/incident/') && ID.test(route.id || '') ? route.id : '';
/* Time of day for today's rows, the date for older ones (server clock: the fixture's is pinned). */
const when = (h, t) => !known(t) ? '—' : serverNow(h) - t < 72000 ? clock.format(new Date(t * 1000)) : day.format(new Date(t * 1000));

/* "Host, runner, PR, action id" typed in the filter -> the query that names it. */
function resolveEntity(text, snap) {
  const t = String(text || '').trim();
  if (!t) return {query: null};
  if (ID.test(t)) return {query: {action_id: t}};
  const typed = /^([a-z]+):(.+)$/.exec(t);
  if (typed && KINDS.includes(typed[1])) return {query: {entity: `${typed[1]}:${typed[2].trim()}`}};
  const pr = /^(?:([\w.-]+\/[\w.-]+))?\s*#(\d+)$/.exec(t);
  if (pr) {
    const repo = pr[1] || list(snap?.prs).find(p => String(p.number) === pr[2])?.repo;
    return repo ? {query: {entity: `pr:${repo}#${pr[2]}`}} : {error: `No open PR #${pr[2]} is known; type owner/name#${pr[2]}.`};
  }
  const runner = list(snap?.runners).find(r => r.name === t || r.neutral === t);
  if (runner) return {query: {entity: `runner:${runner.name}`}};
  const host = list(snap?.hosts).find(x => x.name === t || x.alias === t);
  if (host) return {query: {entity: `host:${host.name}`}};
  if (list(snap?.pools).some(p => p.name === t)) return {query: {entity: `pool:${t}`}};
  if (/^i-[0-9a-f]+$/.test(t)) return {query: {entity: `vm:${t}`}};
  return {error: 'Not a known host, runner, pool or PR. Type kind:id, e.g. hold:c-81d2 or vm:plurx-store-01.'};
}
function query(h, route) {
  const f = J.f, now = serverNow(h), range = RANGES.find(r => r[0] === f.range);
  const q = {source: f.sources.length ? f.sources.join(',') : 'all', limit: '50'};
  if (f.decisions) q.decisions = '1';
  if (f.unverified) q.unverified = '1';
  if (range?.[2]) q.since = String(Math.floor(now - range[2]));
  const inc = incidentFilter(route);
  if (inc) q.incident_id = inc;
  Object.assign(q, J.entity || {});
  return q;
}
async function json(url) {
  const r = await fetch(url, {cache: 'no-store'});
  let data = null; try { data = await r.json(); } catch { /* non-JSON */ }
  if (!r.ok) throw Object.assign(new Error(data?.error || `HTTP ${r.status}`), {status: r.status});
  return data;
}
/* The filters, minus the time window's moving edge: a new key starts a fresh, newest page. */
const filterKey = (h, route) => { const q = query(h, route); delete q.since; return JSON.stringify(q) + J.f.range; };
async function loadPage(h, route) {
  const key = filterKey(h, route);
  if (key !== J.key) { J.key = key; J.cursor = ''; J.back = []; J.page = null; }
  if (J.loading) return;
  const cursor = J.cursor, q = query(h, route);
  if (cursor) { delete q.since; q.cursor = cursor; }
  J.loading = true;
  let page;
  try { page = await json('/api/journal?' + new URLSearchParams(q)); page.key = key; }
  catch (e) { page = {error: e.message, key}; }
  finally { J.loading = false; }
  // Older, Newest or a filter changed while this read was out: its page belongs to the old position.
  if (J.key === key && J.cursor === cursor) J.page = page;
  else if (!J.page && h.state.route.dest === 'journal') await loadPage(h, h.state.route);
}
async function loadAction(h, id) {
  const jobs = [json(`/api/actions/${id}`).then(d => J.actions.set(id, {action: d.action}), e => J.actions.set(id, {error: e.message})),
    O().journalRows(json, {source: 'all', action_id: id, limit: '50'}, 50).then(d => J.alife.set(id, d.rows), () => {})];
  await Promise.allSettled(jobs);
  const target = targetEntity(J.alife.get(id), J.actions.get(id)?.action);
  if (target) await O().journalRows(json, {source: 'all', entity: `${target.kind}:${target.id}`, limit: '12'}, 12)
    .then(d => J.around.set(id, d.rows), e => J.around.set(id, {error: e.message}));
}
async function refresh(h) {
  const route = h.state.route;
  if (route.dest !== 'journal') { clearInterval(J.timer); J.timer = null; return; }
  // A page behind the newest is frozen by its cursor; only the newest page is re-read, and an older
  // page is read once, when Older moves the cursor to it.
  const jobs = [];
  if (!J.cursor || !J.page || filterKey(h, route) !== J.key) jobs.push(loadPage(h, route));
  if (isAction(route)) jobs.push(loadAction(h, route.id));
  await Promise.allSettled(jobs);
  if (h.state.route.dest === 'journal') h.renderRoute();
}

/* ------------------------------------------------------------------ the stream */
function chipHref(h, e) {
  if (e.kind === 'runner') {
    const r = list(h.snap()?.runners).find(x => x.name === e.id);
    if (r?.alias) return `#fleet/host/${encodeURIComponent(r.alias)}/runner/${encodeURIComponent(r.name)}`;
  }
  if (e.kind === 'pr') return window.CIFleetShell.entityHref('pr', e.id);
  if (['run', 'plan'].includes(e.kind)) return e.kind === 'plan' ? '#capacity/plan/' + encodeURIComponent(e.id) : '#jobs';
  return window.CIFleetShell.entityHref(e.kind, e.id);
}
const chips = (h, entities, skip = () => false) => list(entities).filter(e => !skip(e)).map(e =>
  `<a class="jn-chip mono" href="${h.esc(chipHref(h, e))}" data-entity="${h.esc(e.kind)}:${h.esc(e.id)}" title="${h.esc(`${e.kind} ${e.id}`)}">${h.esc(O().entityLabel(e))}</a>`).join('');
const vglyph = v => v === 'pending' ? '<span class="dr" title="not yet verified"></span>' : v === 'verified' ? '<span class="jn-g blue" title="verified">✓</span>' : v === 'refused' || v === 'failed' ? `<span class="jn-g orange" title="${v}">×</span>` : '';
function filters(h, route) {
  const f = J.f, inc = incidentFilter(route);
  const src = [['', 'All'], ...O().SOURCES].map(([v, label]) => {
    const on = v ? f.sources.includes(v) : !f.sources.length;
    return `<button type="button" class="chip jn-src${on ? ' on' : ''}" data-act="jn-source" data-v="${h.esc(v)}" aria-pressed="${on}">${h.esc(label)}</button>`;
  }).join('');
  return `<div class="jn-srcs" role="group" aria-label="Sources">${src}</div>
    <form class="jn-controls" data-jn-filter>
      <label><input type="checkbox" name="decisions"${f.decisions ? ' checked' : ''}> Decisions only</label>
      <input type="text" name="entity" class="jn-input" placeholder="Host, runner, PR, action id" value="${h.esc(f.entity)}" aria-label="Entity">
      <select name="range" class="jn-input" aria-label="Time range">${RANGES.map(([v, label]) => `<option value="${v}"${f.range === v ? ' selected' : ''}>${h.esc(label)}</option>`).join('')}</select>
      <label><input type="checkbox" name="unverified"${f.unverified ? ' checked' : ''}> Unverified only</label>
    </form>${J.entityError ? `<p class="jn-warn">${h.esc(J.entityError)}</p>` : ''}${inc ? `<p class="jn-scope">Showing incident <a class="mono" href="#now/incident/${h.esc(inc)}">${h.esc(O().shortIncident(inc))}</a> · <a href="#journal">All history</a></p>` : ''}`;
}
function stream(h, route) {
  const OP = O(), p = J.page;
  if (!p) return '<p class="jn-foot">Loading…</p>';
  if (p.error) return `<p class="jn-warn jn-pad">Journal unavailable: ${h.esc(p.error)}</p>`;
  const selected = isAction(route) ? route.id : '';
  let quiet = 0;
  const rows = list(p.rows).filter(r => { if (!J.f.decisions && OP.routine(r)) { quiet++; return false; } return true; }).map(r => {
    const action = OP.isActionRow(r), on = action ? r.action_id === selected : r.id === J.picked;
    const rest = action ? '' : OP.rowState(r);
    return `<div class="jn-row${on ? ' on' : ''}" data-act="${action ? 'jn-open' : 'jn-pick'}" data-id="${h.esc(action ? r.action_id : r.id)}" tabindex="0" role="button" aria-pressed="${on}" data-key="jr-${h.esc(r.id)}">
      <span class="mono jn-time" title="${h.esc(h.fmtStamp(r.at))}">${h.esc(when(h, r.at))}</span><span class="jn-src-word">${h.esc(OP.SOURCE_LABEL[r.source] || r.source)}</span><span class="mono jn-actor">${h.esc(r.actor || '—')}</span>
      <div class="jn-what"><div>${h.esc(OP.rowTitle(r))}${rest ? ` <span class="jn-rest">· ${h.esc(rest)}</span>` : ''}</div>${list(r.entities).length ? `<div class="jn-chips">${chips(h, r.entities)}</div>` : ''}</div>
      <span class="jn-v">${vglyph(r.verification)}</span></div>`;
  }).join('');
  const notes = [];
  if (quiet) notes.push(`${plural(quiet, 'routine check')} not listed one by one.`);
  if (p.scan_limited) notes.push('Scanned as far as one page allows; Older continues the search.');
  else if (p.truncated) notes.push('This page stopped at its size limit; Older continues from there.');
  for (const i of list(p.incomplete)) notes.push(`${OP.SOURCE_LABEL[i.source] || i.source} history here is partial: ${i.reason}.`);
  if (list(p.withheld).length) notes.push(`Withheld from this sign-in: ${p.withheld.map(s => OP.SOURCE_LABEL[s] || s).join(', ')}.`);
  if (p.journal_complete === false) notes.push(`${plural(p.pending_journal_events || 0, 'journal fact')} await publication; history is not complete yet.`);
  const paging = J.back.length || p.next_cursor ? `<div class="jn-paging"><button type="button" class="btn sm" data-act="jn-newest"${J.back.length ? '' : ' disabled'}>Newest</button><button type="button" class="btn sm" data-act="jn-older"${p.next_cursor ? '' : ' disabled'}>Older</button></div>` : '';
  return `<div class="jn-rows">${rows || `<p class="jn-foot">Nothing recorded${J.f.range !== 'all' ? ' in this time range' : ''} for these filters.</p>`}</div>${notes.map(n => `<p class="jn-foot">${h.esc(n)}</p>`).join('')}${paging}`;
}

/* ------------------------------------------------------------------ the detail pane */
function targetEntity(rows, action) {
  const row = list(rows).find(r => O().isActionRow(r));
  const e = list(row?.entities).find(x => !['action', 'incident'].includes(x.kind));
  return e || (action?.target?.target && typeof action.target.target === 'string' ? {kind: 'runner', id: action.target.target} : null);
}
const STATE_CHIP = {pending: ['Requested', 'violet'], verified: ['Verified', 'blue'], refused: ['Refused', 'orange'], failed: ['Failed', 'orange'], none: ['Recorded', '']};
function transportWords(a) {
  const owner = a.evidence?.owner;
  return {legacy_volatile: `${owner ? owner + ' agent' : 'host agent'}, polled`, forge_request: 'Forgejo request', guarded_v2: `guarded, ${owner || 'the owning tool'}`,
    coordination: 'coordination ledger', access: 'access ledger'}[a.transport] || String(a.transport || 'unknown').replace(/_/g, ' ');
}
function pathWords(a) {
  if (['legacy_volatile', 'forge_request'].includes(a.transport)) return `/api/control ${a.action}`;
  if (a.transport === 'guarded_v2') return '/api/recovery/start';
  return '—';
}
function actionPage(h, id) {
  const OP = O(), got = J.actions.get(id), a = got?.action;
  if (!a) return `<section class="jn-detail">${got?.error ? `<p class="jn-warn">Action unavailable: ${h.esc(got.error)}</p>` : '<p class="jn-foot">Loading the action…</p>'}</section>`;
  const rows = list(J.alife.get(id)), row = rows.find(OP.isActionRow) || {};
  const v = row.verification || (a.protection === 'potentially_active' ? 'pending' : 'none');
  const [word, tone] = STATE_CHIP[v] || STATE_CHIP.none;
  const target = String(a.target?.target ?? '');
  const runner = list(h.snap()?.runners).find(r => r.name === target);
  const life = OP.lifecycle(a, rows, {busy: runner ? Number(runner.busy) > 0 : null});
  const title = OP.rowTitle(row) || `${a.action} ${target}`;
  const titleHtml = target && title.endsWith(target) ? `${h.esc(title.slice(0, -target.length))}<span class="mono">${h.esc(target)}</span>` : h.esc(title);
  const outcome = OP.outcomeWord(a.action, v, String(a.state || '').replace(/_/g, ' '));
  const facts = [['Requester', `${h.esc(a.actor || 'unknown')}${a.origin ? ` · ${h.esc(a.origin)}` : ''}`], ['Command id', a.command_id ? `<span class="mono">${h.esc(a.command_id)}</span>` : 'none recorded'],
    ['Transport', h.esc(transportWords(a))], ['Path', `<span class="mono">${h.esc(pathWords(a))}</span>`],
    ['Protection', h.esc(a.protection === 'potentially_active' ? 'potentially active: it may still take effect; never replayed or dismissed automatically' : a.protection === 'history_only' ? 'history only' : String(a.protection || 'unknown').replace(/_/g, ' '))],
    ['Target', chips(h, row.entities, e => e.kind === 'action') || h.esc(target || '—')]];
  const busyJob = runner && Number(runner.busy) > 0 ? list(h.snap()?.jobs?.running).find(j => j.runner === runner.name) : null;
  const explain = a.action === 'drain' && v === 'pending'
    ? `Cordon is in effect: ${target} takes no new work. It is stopped once idle.${busyJob ? ` Its running job ${busyJob.name}${busyJob.pr ? ' ' + busyJob.pr : ''} is not interrupted.` : ''}`
    : O().delivery[a.state] || '';
  const reconcilable = ['legacy_volatile', 'forge_request'].includes(a.transport) && a.state !== 'closed_unverified' && a.protection === 'potentially_active';
  const cancelDrain = a.action === 'drain' && v === 'pending' && runner && (runner.controls || []).includes('resume');
  const around = J.around.get(id), aroundRows = Array.isArray(around) ? around.filter(r => r.action_id !== id).slice(0, 5) : [];
  const t = targetEntity(rows, a);
  const decision = a.resolution?.reconciliation;
  return `<section class="jn-detail" aria-label="Action" data-key="act-${h.esc(id)}">
    <div class="jn-chiprow"><span class="chip ${tone}">${h.esc(word)}</span><span class="chip">${h.esc(OP.SOURCE_LABEL[row.source] || row.source || a.transport)}</span></div>
    <h2 class="jn-h2">${titleHtml}</h2>
    <p class="jn-sub"><span class="mono blue-t" title="${h.esc(id)}">${h.esc(OP.shortAction(id))}</span> · <span class="${v === 'pending' ? 'violet-t' : v === 'verified' ? '' : 'orange-t'}">${v === 'pending' ? '<span class="dr"></span> requested, ' : ''}${h.esc(outcome)}</span></p>
    <dl class="jn-facts">${facts.map(([k, x]) => `<dt>${h.esc(k)}</dt><dd>${x}</dd>`).join('')}</dl>
    <div class="lbl jn-head">Lifecycle</div>
    <div class="jn-life mono">${life.map(s => `<span class="dim2">${h.esc(s.at ? clockS.format(new Date(s.at * 1000)) : '—')}</span><span class="${s.tone === 'pending' ? 'violet-t' : s.tone === 'refused' ? 'orange-t' : ''}">${s.tone === 'done' ? '<span class="blue">✓</span> ' : s.tone === 'refused' ? '<span class="orange">×</span> ' : '<span class="dr"></span> '}${h.esc(s.text)}</span>`).join('')}</div>
    ${a.target?.reason ? `<div class="lbl jn-head">Reason</div><div class="jn-reason">${h.esc(a.target.reason)}</div>` : ''}
    ${explain ? `<p class="jn-explain">${h.esc(explain)}</p>` : ''}
    ${decision ? `<p class="jn-explain">Reconciled by ${h.esc(decision.actor)} at ${h.esc(h.fmtStamp(decision.at))} · ${h.esc(String(decision.closure_basis || '').replace(/_/g, ' '))} · ${h.esc(decision.reason || '')}</p>` : ''}
    ${reconcilable || cancelDrain ? `<div class="jn-btns">${reconcilable ? `<button type="button" class="btn primary jn-primary" data-act="jn-reconcile" data-id="${h.esc(id)}">Reconcile</button>` : ''}${cancelDrain ? `<button type="button" class="btn danger" data-act="jn-cancel-drain" data-id="${h.esc(id)}">Cancel drain</button>` : ''}</div>` : ''}
    <details class="jn-evidence"><summary>Recorded request, verification and disposition</summary><dl class="jn-facts">${[['Created', h.fmtStamp(a.created_at)], ['Last updated', h.fmtStamp(a.updated_at)], ['Version', a.version], ['State', a.state], ['Recorded owner', a.evidence?.owner || 'unknown'], ['Runner UUID', a.evidence?.uuid || 'unknown'], ['Verification', a.verification?.level || 'unverified'], ['Service evidence', a.verification?.current_evidence || 'unknown'], ['Eligible pickup', a.verification?.pickup_status || 'unverified'], ['Execution causation', a.verification?.cause || a.verification?.execution_causation || 'unverified']].map(([k, x]) => `<dt>${h.esc(k)}</dt><dd class="mono">${h.esc(x ?? '—')}</dd>`).join('')}</dl><pre class="jn-json">${h.esc(JSON.stringify({target: a.target, evidence: a.evidence, verification: a.verification, resolution: a.resolution}, null, 2))}</pre></details>
    ${t ? `<div class="lbl jn-head jn-split"><span>Journal · ${h.esc(t.kind === 'runner' || t.kind === 'host' ? t.id : OP.entityLabel(t))}</span><a href="#journal" data-act="jn-entity" data-entity="${h.esc(t.kind)}:${h.esc(t.id)}">All</a></div>
      <div class="jn-around">${around?.error ? `<p class="jn-warn">${h.esc(around.error)}</p>` : aroundRows.map(r => `<div class="jn-arow"><span class="mono dim2">${h.esc(when(h, r.at))}</span><span>${h.esc(OP.rowTitle(r))}${r.actor ? ` <span class="jn-rest">· ${h.esc(r.actor)}</span>` : ''}</span></div>`).join('') || '<p class="jn-foot0">Nothing else recorded for it.</p>'}</div>` : ''}
  </section>`;
}
function rowPage(h, row) {
  const OP = O(), [word, tone] = STATE_CHIP[row.verification] || STATE_CHIP.none;
  const facts = [['Time', h.esc(h.fmtStamp(row.at))], ['Source', h.esc(OP.SOURCE_LABEL[row.source] || row.source)], ['Actor', h.esc(row.actor || 'not attributed')], ['Kind', `<span class="mono">${h.esc(row.kind || '—')}</span>`],
    ['Entities', chips(h, row.entities) || '—'], ['Decision', row.decision ? 'yes' : 'no, an observation']];
  return `<section class="jn-detail" aria-label="Journal record" data-key="row-${h.esc(row.id)}">
    <div class="jn-chiprow"><span class="chip ${tone}">${h.esc(word)}</span><span class="chip">${h.esc(OP.SOURCE_LABEL[row.source] || row.source)}</span></div>
    <h2 class="jn-h2">${h.esc(OP.rowTitle(row))}</h2>${OP.rowState(row) ? `<p class="jn-sub">${h.esc(OP.rowState(row))}</p>` : ''}
    <dl class="jn-facts">${facts.map(([k, x]) => `<dt>${h.esc(k)}</dt><dd>${x}</dd>`).join('')}</dl>
    ${row.incident_id ? `<div class="jn-btns"><a class="btn" href="#now/incident/${h.esc(row.incident_id)}">Open the incident</a><a class="btn" href="#journal/incident/${h.esc(row.incident_id)}">Its history</a></div>` : ''}
    <details class="jn-evidence" open><summary>Recorded fact</summary><pre class="jn-json">${h.esc(JSON.stringify(row.raw ?? {}, null, 2))}</pre></details></section>`;
}
function detail(h, route) {
  if (isAction(route)) return actionPage(h, route.id);
  const row = J.picked && list(J.page?.rows).find(r => r.id === J.picked);
  if (row) return rowPage(h, row);
  const inc = incidentFilter(route);
  return `<section class="jn-detail jn-quiet"><p>${inc ? `The stream shows incident <span class="mono">${h.esc(O().shortIncident(inc))}</span>'s history. <a href="#now/incident/${h.esc(inc)}">Open the incident</a>.` : 'Select a row to see what was recorded, who asked, and whether it was verified.'}</p></section>`;
}

function render(route, h) {
  return `<div class="jn-page" data-key="jn-root"><section class="jn-stream" aria-label="Journal"><div class="jn-pad"><h1>Journal</h1><p class="jn-line">Everything recorded, newest first.</p>${filters(h, route)}</div>${stream(h, route)}</section>${detail(h, route)}</div>`;
}

/* ------------------------------------------------------------------ actions */
const who = h => h.state.who ? `${h.state.who.login} · human · ${h.coordination.state.session || ''}` : 'not signed in';
function reconcile(el, h) {
  const id = el.dataset.id, a = J.actions.get(id)?.action;
  if (!a) return;
  h.sheet({title: `Close the history of ${O().shortAction(id)}?`,
    desc: `Records that ${a.action} ${a.target?.target ?? ''} is closed without verification. Nothing is stopped, started or undone; use it once the owning tool shows no pending or executing operation.`,
    facts: [['Action', `${a.action} · ${a.target?.target ?? ''} · ${id}`], ['Now', String(a.state).replace(/_/g, ' ')], ['After', 'closed unverified: history only, never a recovery claim'], ['Version', String(a.version)], ['Path', `/api/actions/${id}/reconcile`], ['Signed as', who(h)]],
    reasonRequired: true, confirm: 'Close history', note: false,
    run: async (reason, token) => {
      const r = await h.post(`/api/actions/${id}/reconcile`, {expected_version: a.version, disposition: 'close_history_unverified', reason}, token);
      J.actions.delete(id); setTimeout(() => refresh(h), 0);
      // Closing history resolves the action: it has nothing left in flight, so no tray entry.
      return {ok: r.ok, message: r.ok ? 'history closed, unverified' : (r.data?.error || `HTTP ${r.status}`)};
    }});
}
function cancelDrain(el, h) {
  const id = el.dataset.id, a = J.actions.get(id)?.action, target = a?.target?.target;
  if (!target) return;
  const runner = list(h.snap()?.runners).find(r => r.name === target);
  h.sheet({title: `Cancel the drain of ${target}?`,
    desc: `Resumes ${target}: it takes new work again and is not stopped. A job it is running continues either way.`,
    facts: [['Target', `${target}${runner?.alias ? ' · ' + runner.alias : ''}`], ['Now', 'drain requested, not confirmed stopped'], ['After', 'in service'], ['Path', `/api/control resume via the ${runner?.alias || 'host'} agent`], ['Signed as', who(h)]],
    confirm: 'Resume runner',
    run: async (reason, token) => {
      const r = await h.post('/api/control', {action: 'resume', target, reason}, token);
      const ok = r.data?.ok === true;
      return {ok, message: ok ? r.data.result : (r.data?.error || `HTTP ${r.status}`), action_id: r.data?.action_id};
    }});
}
function applyFilters(form, h) {
  const f = J.f, entity = form.elements.entity.value;
  f.decisions = form.elements.decisions.checked; f.unverified = form.elements.unverified.checked; f.range = form.elements.range.value;
  if (entity !== f.entity || !J.entityError) {
    f.entity = entity;
    const r = resolveEntity(entity, h.snap());
    J.entityError = r.error || ''; if (!r.error) J.entity = r.query;
  }
  J.picked = '';
  refresh(h);
  h.renderRoute();
}

window.CIFleetPages = window.CIFleetPages || {};
window.CIFleetPages.journal = {
  render,
  act: {
    'jn-source': (el, h) => {
      const v = el.dataset.v, s = J.f.sources;
      J.f.sources = !v ? [] : s.includes(v) ? s.filter(x => x !== v) : [...s, v];
      J.picked = ''; refresh(h); h.renderRoute();
    },
    'jn-open': (el, h, e) => { if (!e.target.closest('a')) location.hash = '#journal/action/' + el.dataset.id; },
    'jn-pick': (el, h, e) => {
      if (e.target.closest('a')) return;
      J.picked = el.dataset.id;
      if (isAction(h.state.route)) location.hash = '#journal'; else h.renderRoute();
    },
    'jn-older': (el, h) => { if (!J.page?.next_cursor) return; J.back.push(J.cursor); J.cursor = J.page.next_cursor; J.page = null; refresh(h); h.renderRoute(); },
    'jn-newest': (el, h) => { J.back = []; J.cursor = ''; J.page = null; refresh(h); h.renderRoute(); },
    'jn-entity': (el, h, e) => {
      e.preventDefault();
      J.f.entity = el.dataset.entity; const r = resolveEntity(J.f.entity, h.snap()); J.entity = r.query; J.entityError = r.error || '';
      location.hash = '#journal';
    },
    'jn-reconcile': reconcile,
    'jn-cancel-drain': cancelDrain,
  },
  change(e, h) {
    const form = e.target.closest('[data-jn-filter]');
    if (!form) return false;
    applyFilters(form, h);
    return true;
  },
  input(e) { return !!e.target.closest('[data-jn-filter]'); },   // applied on change / Enter, not per keystroke
  submit(e, h) {
    const form = e.target.closest('[data-jn-filter]');
    if (!form) return false;
    e.preventDefault(); applyFilters(form, h);
    return true;
  },
  onRoute(route, h) {
    if (!isAction(route)) J.picked = J.picked && !incidentFilter(route) ? J.picked : '';
    refresh(h);
    if (!J.timer) J.timer = setInterval(() => { if (!document.hidden) refresh(h); }, POLL_MS);
  },
};
window.CIFleetPages.journal.resolveEntity = resolveEntity;
})();
