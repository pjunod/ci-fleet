'use strict';
/* ci-fleet console. Static, no build step, no libraries.
 * Every data string reaches the page through esc() (template strings) or textContent. */
(() => {

/* ============================== helpers ============================== */
const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ESC[c]);
const $ = (sel, root = document) => root.querySelector(sel);
const num = (v, d = 0) => (v === null || v === undefined || v === '' || !Number.isFinite(Number(v))) ? d : Number(v);
const has = v => v !== null && v !== undefined && Number.isFinite(Number(v));
const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
const pad2 = n => String(n).padStart(2, '0');
const GIB = 2 ** 30;
const gib = (b, d = 1) => (num(b) / GIB).toFixed(d);
const f1 = v => num(v).toFixed(1);
const pctOf = (v, t) => t > 0 ? clamp(v / t * 100, 0, 100).toFixed(2) : '0';

function dur(s, exact) {
  if (!has(s)) return '—';
  if (exact === false) return '≥ ' + dur(s);
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${pad2(s % 60)}s`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${pad2(Math.floor(s % 3600 / 60))}m`;
  return `${Math.floor(s / 86400)}d ${Math.floor(s % 86400 / 3600)}h`;
}
/* Times are shown in the viewer's local zone. */
const clockFmt = new Intl.DateTimeFormat([], { hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit' });
const stampFmt = new Intl.DateTimeFormat([], { hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit', timeZoneName: 'short' });
const dayFmt = new Intl.DateTimeFormat([], { weekday: 'short', day: 'numeric', month: 'short' });
const fmtClock = ts => has(ts) ? clockFmt.format(new Date(ts * 1000)) : '—';
const fmtDay = ts => has(ts) ? dayFmt.format(new Date(ts * 1000)) : '—';
const fmtStamp = ts => has(ts) ? `${fmtDay(ts)} · ${stampFmt.format(new Date(ts * 1000))}` : '—';

const safeUrl = u => /^https?:\/\/[^\s"'<>]+$/i.test(u || '') ? u.replace(/\/+$/, '') : '';
const store = {
  get(k) { try { return sessionStorage.getItem(k) || ''; } catch (e) { return ''; } },
  set(k, v) { try { v ? sessionStorage.setItem(k, v) : sessionStorage.removeItem(k); } catch (e) { /* harmless */ } },
};

const TOKEN_KEY = 'cifleet.token';
const POLL_MS = 5000;
const newFinishedState = () => ({ cursor: '', previous: [], data: null, until: null, query: '', loading: false, error: null, request: 0 });
const state = {
  inflight: [],      // this console's unresolved actions, shown on the tray
  attention: null,   // GET /api/attention; null until the first answer
  releases: null, releasesError: null, // GET /api/releases, kept as attention is
  attentionError: null, // why the last /api/attention read failed; null while loading or once it answers
  snap: null, d: null, fetchedAt: 0, error: null,
  route: { name: 'operations' }, job: null,
  q: { status: 'all', why: '', text: '' },
  pr: null,
  pools: { view: 'matrix' }, // the last Capacity view named by a route (overflow, artifacts): which controller repaints
  finished: newFinishedState(),
  token: '', who: null,
  forgeParam: safeUrl(new URLSearchParams(location.search).get('forge')) || safeUrl(store.get('cifleet.forge')),
};
if (state.forgeParam) store.set('cifleet.forge', state.forgeParam);

/* ============================== DOM patching ============================== */
/* Re-render by diffing the new markup into the live DOM, so focused elements,
 * the filter input and the scroll position survive a refresh. */
const skipAttr = (el, name) => (name === 'value' && /^(INPUT|TEXTAREA)$/.test(el.tagName)) || (name === 'open' && el.tagName === 'DETAILS');
const sameKind = (a, b) => a.nodeType === b.nodeType && (a.nodeType !== 1 || (a.localName === b.localName && a.namespaceURI === b.namespaceURI));
// An element's identity across renders: its data-key, else its id, else the id of a form control inside
// it, so a container holding the focused filter is moved into place, not rebuilt or morphed from an
// unkeyed sibling that was removed before it.
const keyOf = n => {
  if (n.nodeType !== 1 || !n.dataset) return '';
  if (n.dataset.key) return n.dataset.key;
  if (n.id) return '#' + n.id;
  const control = n.querySelector?.('input[id], textarea[id], select[id]');
  return control ? '~' + control.id : '';
};

function patchNode(o, n) {
  if (o.nodeType !== 1) { if (o.nodeValue !== n.nodeValue) o.nodeValue = n.nodeValue; return; }
  for (const a of [...o.attributes]) if (!n.hasAttribute(a.name) && !skipAttr(o, a.name)) o.removeAttribute(a.name);
  for (const a of n.attributes) if (!skipAttr(o, a.name) && o.getAttribute(a.name) !== a.value) o.setAttribute(a.name, a.value);
  if (o.tagName !== 'INPUT' && o.tagName !== 'TEXTAREA') patchChildren(o, n);
}
function patchChildren(o, n) {
  const next = [...n.childNodes];
  const keyed = new Map();
  for (const c of o.childNodes) { const k = keyOf(c); if (k) keyed.set(k, c); }
  next.forEach((nc, i) => {
    let cur = o.childNodes[i] || null;
    const key = keyOf(nc);
    if (key && keyed.has(key)) {
      const found = keyed.get(key);
      if (found !== cur) o.insertBefore(found, cur);
      cur = found;
    }
    if (cur && sameKind(cur, nc) && keyOf(cur) === key) patchNode(cur, nc);
    else o.insertBefore(document.importNode(nc, true), cur);
  });
  while (o.childNodes.length > next.length) o.lastChild.remove();
}
function patchInto(root, html) {
  const tpl = document.createElement('template');
  tpl.innerHTML = html; // html is built only from esc()-ed data
  const active = document.activeElement;
  patchChildren(root, tpl.content);
  if (active && active.isConnected && document.activeElement !== active && typeof active.focus === 'function') active.focus({preventScroll: true});
}

/* ============================== shared fragments ============================== */
function controlBtn(o) {
  return `<button type="button" class="btn ${o.cls || ''}" data-act="control" data-action="${esc(o.action)}" data-target="${esc(o.target)}" data-repo="${esc(o.repo || '')}" data-title="${esc(o.title || o.label)}" data-desc="${esc(o.desc || '')}" data-confirm="${esc(o.confirm || o.label)}">${esc(o.label)}</button>`;
}
// Runs, PRs and logs live in each job's own repository; the runners are the org's.
const repoUrl = repo => {
  const f = (state.snap && state.snap.forge) || {};
  const home = safeUrl(f.repo_url || (f.url && f.repo ? `${String(f.url).replace(/\/+$/, '')}/${f.repo}` : '')) || state.forgeParam;
  if (!repo || repo === f.repo) return home;
  const forge = f.url || (f.repo_url && f.repo && String(f.repo_url).endsWith('/' + f.repo) ? String(f.repo_url).slice(0, -(f.repo.length + 1)) : '');
  return forge ? safeUrl(`${String(forge).replace(/\/+$/, '')}/${repo}`) : null;
};
const { shortRepo } = window.CIFleetRepos;

function derive(s) {
  const d = {};
  d.multi = window.CIFleetRepos.multiRepo(s);
  d.runners = s.runners || [];
  d.runnerBy = new Map(d.runners.map(r => [r.name, r]));
  d.hostBy = new Map();
  for (const h of s.hosts || []) {
    for (const name of new Set([h.name, h.alias, ...(h.host_names || [])])) d.hostBy.set(name, h);
  }
  d.stale = new Set((s.drift || []).filter(f => f.kind === 'stale').flatMap(f => (f.runners || []).map(r => typeof r === 'string' ? r : r.runner)));
  const jobs = s.jobs || {};
  d.running = jobs.running || []; d.waiting = jobs.waiting || []; d.blocked = jobs.blocked || [];
  d.runningByTask = new Map(d.running.filter(j => j.task_id).map(j => [j.task_id, j]));
  const online = d.runners.filter(r => r.online);
  d.slots = online.reduce((n, r) => n + num(r.capacity, 1), 0);
  d.busySlots = online.reduce((n, r) => n + Math.min(num(r.busy), num(r.capacity, 1)), 0);
  return d;
}

/* ============================== shared fleet fragments ============================== */
/* Host meters and the runner drain/resume control: page modules reach them through helpers(). */
function meterHtml(label, valueText, parts, total, note, reserveFrac) {
  const segs = parts.map(p => `<span class="seg ${p.cls}" style="width:${pctOf(p.v, total)}%" title="${esc(`${p.name}: ${p.text}`)}"></span>`).join('');
  const tick = reserveFrac == null ? '' : `<span class="tick" style="left:${pctOf(reserveFrac, 1)}%" title="disk reserve"></span>`;
  return `<div class="meter"><div class="meter-top"><span class="dim">${esc(label)}</span><span class="mono">${esc(valueText)}</span></div>` +
    `<div class="bar" role="img" aria-label="${esc(`${label}: ${valueText}. ${note}`)}">${segs}${tick}</div><div class="note">${esc(note)}</div></div>`;
}

function hostMeters(m) {
  const cu = m.cpu_used || {}, mu = m.mem_used || {};
  const cores = num(m.cpu_cores), cpuSum = num(cu.ci) + num(cu.plurx) + num(cu.other);
  const out = [meterHtml('CPU', `${f1(has(m.cpu_busy) ? m.cpu_busy : cpuSum)} / ${cores} cores`,
    [{ cls: 'ci', name: 'CI', v: num(cu.ci), text: f1(cu.ci) + ' cores' }, { cls: 'plurx', name: 'plurx', v: num(cu.plurx), text: f1(cu.plurx) + ' cores' }, { cls: 'other', name: 'other', v: num(cu.other), text: f1(cu.other) + ' cores' }],
    cores, `CI ${f1(cu.ci)} · plurx ${f1(cu.plurx)} · other ${f1(cu.other)} · free ${f1(Math.max(0, cores - cpuSum))}`)];
  const mt = num(m.mem_total), memSum = num(mu.ci) + num(mu.plurx) + num(mu.other);
  out.push(meterHtml('Memory', `${gib(memSum)} / ${gib(mt)} GiB`,
    [{ cls: 'ci', name: 'CI', v: num(mu.ci), text: gib(mu.ci) + ' GiB' }, { cls: 'plurx', name: 'plurx', v: num(mu.plurx), text: gib(mu.plurx) + ' GiB' }, { cls: 'other', name: 'other', v: num(mu.other), text: gib(mu.other) + ' GiB' }],
    mt, `CI ${gib(mu.ci)} · plurx ${gib(mu.plurx)} · other ${gib(mu.other)} · free ${gib(Math.max(0, mt - memSum))} GiB${num(m.swap_used) ? ` · swap ${gib(m.swap_used)} GiB` : ''}`));
  for (const dk of m.disks || []) {
    const total = num(dk.total), used = num(dk.used);
    const ci = num(dk.ci), px = num(dk.plurx), other = has(dk.other) ? num(dk.other) : Math.max(0, used - ci - px);
    const below = has(dk.free) && has(dk.reserve) && num(dk.free) < num(dk.reserve);
    out.push(meterHtml(`Disk ${dk.path || '/'}`, `${gib(used, 0)} / ${gib(total, 0)} GiB`,
      [{ cls: 'ci', name: 'CI', v: ci, text: gib(ci, 0) + ' GiB' }, { cls: 'plurx', name: 'plurx', v: px, text: gib(px, 0) + ' GiB' }, { cls: 'other', name: ci || px ? 'other' : 'used', v: other, text: gib(other, 0) + ' GiB' }],
      total, `free ${gib(dk.free, 0)} GiB · reserve ${gib(dk.reserve, 0)} GiB${below ? ' · BELOW RESERVE' : ''}`,
      total > 0 && has(dk.reserve) ? 1 - num(dk.reserve) / total : null));
  }
  for (const g of m.gpus || []) out.push(`<div class="meter-top"><span class="dim">GPU ${esc(g.name)}</span><span class="mono">${esc(g.util)}% · ${esc(gib(g.mem_used))} / ${esc(gib(g.mem_total))} GiB</span></div>`);
  return out.join('');
}

// Drain or resume through the existing control endpoint, wherever a runner registration is shown.
function runnerControl(r, cls = '', drainLabel = 'Drain') {
  return (r.controls || []).includes('drain') ? controlBtn({ action: 'drain', target: r.name, label: drainLabel, cls, title: `Drain ${r.name}`, desc: 'Requests drain intent. Polling may continue until the owning tool confirms this runner is stopped; a queued command does not quarantine capacity.', confirm: 'Drain' })
    : (r.controls || []).includes('resume') ? controlBtn({ action: 'resume', target: r.name, label: 'Resume', cls, title: `Resume ${r.name}`, desc: 'Lets this runner take new jobs again.', confirm: 'Resume' }) : '';
}

/* ============================== PRS ============================== */
/* PR identity, the effort chip every page shows beside a PR, and the PR rows kept while Forgejo refreshes. */
const prKey = pr => `${pr.repo}#${pr.number}`;
const EFFORT_ID = /^E-[0-9A-F]{10}$/;
function effortControl(pr, snapshot = state.snap) {
  const items = (pr?.efforts || []).filter(item => EFFORT_ID.test(item.id));
  if (!items.length) {
    const labels = {ambiguous: 'Multiple possible efforts', automated: 'Automated PR', 'source-only': 'Source PR'};
    return `<span class="pr-effort dim">Effort · ${labels[pr?.effort_state] || 'Unlinked'}</span>`;
  }
  const connected = !state.error && snapshot?.effort_connection?.state === 'connected';
  return `<span class="pr-effort"><span class="dim">${items.length === 1 ? 'Effort' : 'Efforts'}</span>${items.map(({id, url}) => {
    let link = null;
    try {
      const target = new URL(url);
      if (connected && ['http:', 'https:'].includes(target.protocol) && !target.username && !target.password &&
          target.pathname === '/' && !target.search && target.hash === `#${id}`) link = target.href;
    } catch (_) { /* No direct link is available. */ }
    return link
      ? `<a class="effort-action mono" href="${esc(link)}" target="_blank" rel="noopener noreferrer" title="Open Effort" aria-label="Open effort ${id}">${id} <span aria-hidden="true">↗</span></a>`
      : `<button type="button" class="effort-action mono" data-act="copy-effort" data-effort="${id}" title="Copy effort ID" aria-label="Copy effort ID ${id}">${id} <span aria-hidden="true">⧉</span></button>`;
  }).join('')}</span>`;
}

function effortForPr(repo, number) {
  const n = String(number ?? '').replace(/^#/, '');
  if (typeof repo !== 'string' || !/^[1-9][0-9]{0,8}$/.test(n)) return '';
  const pr = state.snap?.prs?.find(p => p.repo === repo && String(p.number) === n);
  return effortControl(pr || state.snap?.pr_efforts?.[`${repo.toLowerCase()}#${n}`]);
}

function retainPendingPrs(next, previous) {
  const pending = new Set((next.forge?.repos || []).filter(r => r.watched !== false &&
    (r.pulls_loaded === false || r.pulls_error || /(?:^|; )pulls:/.test(r.error || ''))).map(r => r.name));
  if (!pending.size || !previous?.prs?.length) return next;
  const rows = next.prs || [], present = new Set(rows.map(prKey));
  const cached = previous.prs.filter(pr => pending.has(pr.repo) && !present.has(prKey(pr)));
  return cached.length ? {...next, prs: [...rows, ...cached], cachedPrRepos: [...new Set(cached.map(p => p.repo))]} : next;
}

const matchesPrRoute = (p, route) => (route.repo.includes('/') ? p.repo === route.repo : shortRepo(p.repo) === route.repo) && String(p.number) === String(route.number);

/* ============================== controls, sign-in, toasts ============================== */
const els = {};
let pendingControl = null, afterSignin = null;

function toast(text, kind = 'ok') {
  const t = document.createElement('div');
  t.className = `toast ${kind}`; t.textContent = text; // text only
  t.addEventListener('click', () => t.remove());
  els.toasts.append(t);
  setTimeout(() => t.remove(), kind === 'err' ? 12000 : 6000);
}
function openDialog(dlg) { if (typeof dlg.showModal === 'function') dlg.showModal(); else dlg.setAttribute('open', ''); }
function closeDialog(dlg) { if (typeof dlg.close === 'function') dlg.close(); else dlg.removeAttribute('open'); }
// While a review sheet's own executor runs, the statuses its writes get back: onConfirm reads a 401
// (sign out) or a 403/409 refusal from them whichever page or controller made the request.
let runStatuses = null;
async function post(url, body, token, options = {}) {
  const r = await fetch(url, { ...options, method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: `token ${token}` }, body: JSON.stringify(body) });
  let data = null; try { data = await r.json(); } catch (e) { /* non-JSON body */ }
  runStatuses?.push(r.status);
  return { ok: r.ok, status: r.status, data };
}
async function whoami(token) {
  const r = await post('/api/whoami', {}, token);
  if (!r.ok) throw new Error((r.data && r.data.error) || `HTTP ${r.status}`);
  return r.data;
}
function setMsg(text, cls = '') { els.signinMsg.textContent = text; els.signinMsg.className = `msg ${cls}`; }
function signOut() {
  // The collector forgets what the forge said about the token, so deleting it there takes effect at once.
  if (state.token) post('/api/signout', {}, state.token).catch(() => {});
  state.token = ''; state.who = null; store.set(TOKEN_KEY, ''); renderChrome();
  scheduler.forgetView();
  catalog.forgetAuthorization();
  if (state.route.name === 'scheduler') {
    renderRoute();
    scheduler.poll(state.route.tab).then(renderRoute);
  }
  if (state.route.name === 'catalog') { renderRoute(); catalog.poll(); }
}

function openSignin(after) {
  afterSignin = after || null;
  els.signinToken.value = '';
  els.signinSignout.hidden = !state.token;
  setMsg(state.who ? `Signed in as ${state.who.login}${state.who.can_write ? '' : ` (read-only: cannot write in ${state.who.org || 'the org'})`}.` : '');
  openDialog(els.dlgSignin);
  els.signinToken.focus();
}
async function onSignin(e) {
  e.preventDefault();
  const token = els.signinToken.value.trim();
  if (!token) return;
  els.signinSubmit.disabled = true; setMsg('Checking token…');
  try {
    const who = await whoami(token);
    if (state.token && state.token !== token) {
      scheduler.forgetView();
      catalog.forgetAuthorization();
    }
    state.token = token; state.who = who; store.set(TOKEN_KEY, token);
    closeDialog(els.dlgSignin); renderChrome();
    if (state.route.name === 'catalog') { renderRoute(); catalog.poll(); }
    toast(`Signed in as ${who.login}${who.can_write ? '' : ` — this account cannot write in ${who.org || 'the org'}, controls will be refused`}${who.address_allowed === false ? ' — controls are not accepted from this address' : ''}.`, who.can_write && who.address_allowed !== false ? 'ok' : 'err');
    const next = afterSignin; afterSignin = null;
    if (state.route.name === 'scheduler') {
      renderRoute();
      await scheduler.poll(state.route.tab);
      renderRoute();
    }
    if (next) next();
  } catch (err) { setMsg(`Sign-in failed: ${err.message}`, 'err'); }
  finally { els.signinSubmit.disabled = false; }
}

let DEFAULT_SHEET_NOTE = '';
function startControl(spec) {
  DEFAULT_SHEET_NOTE ||= els.cNoteText.innerHTML;
  if (!state.token) { openSignin(() => startControl(spec)); return; }
  pendingControl = spec;
  els.cTitle.textContent = spec.title; els.cDesc.textContent = spec.desc || '';
  const facts = spec.facts || [];
  els.cFacts.hidden = !facts.length;
  // "Signed as" is whoever is signed in when the sheet opens (a page may build its
  // spec before a mid-flow sign-in), so the sheet fills it, not the page.
  els.cFacts.replaceChildren(...facts.map(([k, v]) => [k, k === 'Signed as' && state.who ? `${state.who.login} · human · ${coordination.state.session}` : v]).flatMap(([k, v]) => { const dt = document.createElement('dt'), dd = document.createElement('dd'); dt.textContent = k; dd.textContent = v; return [dt, dd]; }));
  els.cDiff.hidden = !spec.diff; els.cDiff.querySelector('pre').textContent = spec.diff || '';
  // What you get: the page's own sentence, or the default (restored for every sheet).
  els.cNote.hidden = spec.note === false;
  if (typeof spec.note === 'string') els.cNoteText.textContent = spec.note;
  else els.cNoteText.innerHTML = DEFAULT_SHEET_NOTE;
  const warns = [];
  if (state.who && !state.who.can_write) warns.push(`${state.who.login} cannot write in ${state.who.org || 'the org'}; the collector will refuse.`);
  if (state.who && state.who.address_allowed === false) warns.push('Controls are not accepted from this address.');
  // blocked: the page could not establish what the change would do; the sheet shows why and cannot be confirmed.
  if (spec.blocked) warns.unshift(spec.blocked);
  els.cWarn.hidden = !warns.length; els.cWarn.textContent = warns.join(' ');
  els.cReason.value = ''; els.cReason.required = !!spec.reasonRequired;
  if (spec.reasonRequired) els.cReason.pattern = '.*\\S.*'; else els.cReason.removeAttribute('pattern');
  els.cReasonLabel.textContent = spec.reasonLabel || (spec.reasonRequired ? 'Reason (required, recorded in the journal)' : 'Reason (optional, recorded in the audit log)');
  els.cSubmit.textContent = spec.confirm; els.cSubmit.disabled = !!spec.blocked;
  openDialog(els.dlgConfirm);
}
async function onConfirm(e) {
  e.preventDefault();
  const spec = pendingControl; if (!spec || spec.blocked) return;
  els.cSubmit.disabled = true;
  let refused = false, refusal = '';
  try {
    let ok, message, actionId, status;
    if (spec.run) { // a page's own executor: returns {ok, message, action_id, refused?}
      runStatuses = [];
      let o;
      try { o = await spec.run(els.cReason.value.trim(), state.token); } finally { status = runStatuses.find(v => [401, 403, 409].includes(v)); runStatuses = null; }
      ok = !!o.ok; message = `${spec.title}: ${o.message || (ok ? 'done' : 'refused')}`; actionId = o.action_id;
      refused = !ok && (o.refused || status === 403 || status === 409); refusal = o.message || 'refused';
    } else if (spec.path) { // a coordination route (ui/coordination.js): its own body, the reason inside it
      const r = await post(spec.path, spec.body(els.cReason.value.trim()), state.token);
      const o = coordination.outcome(spec, r);
      ok = o.ok; message = `${spec.title}: ${o.message}`; actionId = o.action_id; status = r.status;
      refused = !ok && [403, 409].includes(r.status); refusal = o.message;
    } else {
      const r = await post('/api/control', { action: spec.action, target: spec.target, repo: spec.repo || undefined, reason: els.cReason.value.trim() }, state.token);
      ok = r.data && r.data.ok === true;
      message = ok ? `${spec.title}: ${r.data.result}` : `${spec.title} failed: ${(r.data && r.data.error) || 'HTTP ' + r.status}`;
      actionId = r.data?.action_id; status = r.status;
      refused = !ok && [403, 409].includes(r.status); refusal = (r.data && r.data.error) || `HTTP ${r.status}`;
    }
    if (status === 401) { signOut(); refused = false; }
    if (ok && actionId) state.inflight = [{id: actionId, title: spec.title, at: Date.now()}, ...state.inflight.filter(a => a.id !== actionId)].slice(0, 12);
    if (!refused) toast(message, ok ? 'ok' : 'err');
  } catch (err) {
    const message = `${spec.title}: response unavailable; inspect history before retrying. ${err.message}`;
    toast(message, 'err');
  }
  if (refused) {
    // DESIGN §2.5: a refusal keeps the sheet open with the reason, so the person can read it, change the
    // reason or cancel; nothing was recorded.
    els.cWarn.hidden = false; els.cWarn.textContent = `Refused: ${refusal}`;
    els.cSubmit.disabled = false;
    renderRoute();
    return;
  }
  renderRoute();
  pendingControl = null; closeDialog(els.dlgConfirm); poll(); coordination.afterControl(state.route);
  if (spec.path?.startsWith('/api/artifact-storage/')) artifactView.poll();
}
async function copyText(t) {
  try { await navigator.clipboard.writeText(t); return true; } catch (e) { /* fall back */ }
  try {
    const ta = document.createElement('textarea'); ta.value = t; ta.setAttribute('readonly', ''); ta.className = 'offscreen';
    document.body.append(ta); ta.select(); const ok = document.execCommand('copy'); ta.remove(); return ok;
  } catch (e) { return false; }
}

/* ============================== chrome, routing, polling ============================== */
const OPS_ROUTES = ['operations', 'incident', 'action', 'journal'];
// Routes whose shared controllers (supervisor, capacity inventory) are polled on arrival.
const CONSOLE_ROUTES = ['operations', 'incident', 'runner', 'policy', 'capacity'];
const storage = {getItem:key=>store.get(key),setItem:(key,value)=>store.set(key,value)};
const ops = window.CIFleetOperations.createController(async (url, options) => {
  const r = await fetch(url, {...options, cache: 'no-store'});
  if (!r.ok) { const error = new Error(`Operations request → HTTP ${r.status}`); error.status = r.status; throw error; }
  return r.json();
}, () => { if ([...OPS_ROUTES, 'policy'].includes(state.route.name)) renderRoute(); });
const recovery = window.CIFleetRecovery.createController(getJSON, post, () => { if(state.route.name==='runner') renderRoute(); }, undefined, storage);
const supervisor = window.CIFleetSupervisor.createController(getJSON, post, () => { if(CONSOLE_ROUTES.includes(state.route.name)) { trackRunnerHistory(); renderRoute(); } }, undefined, storage);
const viewingArtifacts = () => state.route.name === 'capacity' && state.route.kind === 'overview' && state.pools.view === 'artifacts';
const artifactView = window.CIFleetArtifactStorage.createController(getJSON, () => { if (viewingArtifacts()) renderRoute(); });
const overflowView = window.CIFleetOverflow.createController(getJSON, () => { if (state.route.name === 'capacity' && state.pools.view === 'overflow') renderRoute(); });
const capacity = window.CIFleetCapacity.createController(getJSON, post, () => { if(CONSOLE_ROUTES.includes(state.route.name)) renderRoute(); }, undefined, storage);
function trackRunnerHistory() {
  const r = (supervisor.state.data?.resources || []).find(v => v.resource_id === recovery.state.selected);
  recovery.track(r?.last_action_id);
}
const scheduler = window.CIFleetScheduler.create((url, authenticated) => getJSON(url, authenticated && state.token
  ? {headers:{Authorization:`token ${state.token}`}} : {}), () => { if (state.route.name === 'scheduler') renderRoute(); });
const catalog = window.CIFleetCatalog?.create(url => getJSON(url, state.token
  ? {headers:{Authorization:`token ${state.token}`}} : {}), async (url, body) => {
  const response = await post(url, body, state.token);
  if (!response.ok) throw new Error(response.data?.error || `HTTP ${response.status}`);
  return response.data;
}, () => { if (state.route.name === 'catalog') renderRoute(); });
const laneView = window.CIFleetLane.create(url => getJSON(url), () => { if (state.route.name === 'lane') renderRoute(); renderChrome(); });
const coordination = window.CIFleetCoordination.create(url => fetch(url, {cache: 'no-store'}), () => { if (state.route.name === 'coordination') renderRoute(); renderChrome(); }, storage, spec => startControl(spec));
const coordHelpers = () => ({esc, dur, fmtStamp, fmtClock, runnerControl, snap: state.snap, snapError: state.error, who: state.who});
const failuresView = window.CIFleetFailures.create(url => getJSON(url), () => { if (state.route.name === 'failures') renderRoute(); renderChrome(); });
const jobStats = window.CIFleetJobStats.create(url => getJSON(url), () => { if (state.route.name === 'stats') renderRoute(); renderChrome(); });
let lastHtml = null, timer = null, polling = false, again = false;

function setText(el, t) { if (el.textContent !== t) el.textContent = t; }
// n: a count; null when the collector says it could not count (shown as an unknown marker, never 0);
// undefined while nothing has answered yet (nothing shown).
function setCount(el, n) {
  const unknown = n === null;
  el.hidden = !n && !unknown; setText(el, unknown ? '?' : n ? String(n) : '');
  if (unknown) el.title = 'Unknown: the collector could not read every source this count needs'; else el.removeAttribute?.('title');
}

function renderChrome() {
  const s = state.snap, c = (s && s.counts) || {};
  // Sidebar counts (DESIGN.md §2.1), from /api/attention. Now = what Now lists (incidents, pending
  // requests, safety stops; the operator's own in-flight actions are on the tray); Coordination = pending
  // requests plus contended unclaimed activity. Either is null when a source it needs was not read, and
  // unknown when /api/attention itself did not answer.
  const att = state.attention?.counts || {};
  const attCount = k => state.attention ? (has(att[k]) ? att[k] : null) : state.attentionError ? null : undefined;
  // Jobs counts what is waiting for a runner. A job blocked on earlier jobs of its own run is not in any queue.
  setCount($('#nav-jobs'), s ? num(c.waiting) : has(att.jobs) ? att.jobs : 0);
  setCount($('#nav-prs'), has(att.prs) ? att.prs : s ? num(c.prs_attention) : 0);
  setCount($('#nav-now'), attCount('now'));
  setCount($('#nav-coord'), attCount('coordination'));
  // Releases = apps a person can act on: changes waiting for a build, or an upload that failed.
  setCount($('#nav-releases'), (state.releases?.apps || []).filter(a => a.platforms.some(p => ['waiting', 'failed'].includes(p.state))).length);
  document.querySelectorAll('.primary-nav a[data-dest]').forEach(a => {
    if (a.dataset.dest === state.route.dest) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  });
  const mode = supervisor.state.data?.policy?.mode;
  setText($('#st-recovery'), `‖ Recovery: ${mode === 'guarded' ? 'guarded' : mode === 'paused' ? 'paused' : mode ? 'observe only' : '—'}`);
  setText($('#st-who'), state.who ? `Signed in as ${state.who.login}` : 'Not signed in');
  setText($('#st-acting'), state.who ? `human · ${coordination.state.session || ''}` : '');
  renderTray();
  // Stale when the fetch failed, or the collector says its own snapshot is old
  // (its poll stopped, or the forge stopped answering) — not by this browser's clock.
  const stale = !!state.error || (s && (s.fresh === false || num(s.age) > 20)) || (state.fetchedAt && Date.now() - state.fetchedAt > 20000);
  $('#st-live').className = `live ${stale ? 'bad' : ''}`;
  $('#st-dot').className = `dot ${stale ? 'bad' : 'ok'}`;
  setText($('#st-live-word'), !state.fetchedAt && !state.error ? 'connecting' : stale ? 'stale' : 'live');
  setText($('#st-time'), s ? fmtStamp(s.generated) : '—');
  const f = (s && s.forge) || {};
  setText($('#st-forge'), !s ? 'Forgejo —' : f.ok === false ? 'Forgejo unreachable' : f.version ? `Forgejo ${f.version}` : 'Forgejo');
  const scope = $('#st-scope'), org = window.CIFleetRepos.scopeStatus(f);
  setText(scope, s ? org.text : '');
  scope.className = s && org.warn ? 'amber' : '';
  scope.title = s ? org.title : '';
  setText($('#st-agents'), s ? `agents ${Object.keys(s.agents || {}).length} reporting` : 'agents —');
  $('#st-agents').className = s && s.agents_expected && Object.keys(s.agents || {}).length < s.agents_expected ? 'amber' : '';
  setText($('#st-poll'), state.fetchedAt ? `polled ${Math.max(0, Math.round((Date.now() - state.fetchedAt) / 1000))} s ago` : 'not polled yet');
  $('#offline-bar').hidden = !state.error;
  setText($('#offline-bar'), 'collector unreachable — retrying');
  const b = $('#signin-btn');
  setText(b, state.who ? 'Sign out or change' : 'Sign in');
  b.title = state.who ? 'Click to sign out or change token' : 'Sign in with a Forgejo token to use controls';
}

const shellUi = window.CIFleetShell.make(esc);
const pageFor = route => window.CIFleetPages[route.dest];
/* Shell-owned pages: Settings › Sources and Settings › Appearance (page-settings shows them in its sub-nav). */
function shellPage(route) {
  const head = shellUi.header({dest: 'settings', sub: route.sub, title: route.sub === 'sources' ? 'Sources' : 'Appearance'});
  if (route.sub === 'appearance') {
    const t = document.documentElement.dataset.theme;
    return head + `<section class="settings-block"><h2 class="lbl">Theme</h2><div class="seg" role="group" aria-label="Theme"><button type="button" class="btn${t !== 'light' ? ' primary' : ''}" data-act="theme" data-theme="dark">Dark</button> <button type="button" class="btn${t === 'light' ? ' primary' : ''}" data-act="theme" data-theme="light">Light</button></div></section>`;
  }
  const s = state.snap, f = (s && s.forge) || {}, org = window.CIFleetRepos.scopeStatus(f);
  const stale = !!state.error || (s && (s.fresh === false || num(s.age) > 20));
  const row = (k, v) => `<dt>${esc(k)}</dt><dd>${v}</dd>`;
  return head + `<dl class="sheet-facts">${row('Collector', stale ? '<span class="amber">△ stale or unreachable</span>' : '<span class="blue">● live</span>')}${row('Snapshot', esc(s ? fmtStamp(s.generated) : '—'))}${row('Polled', esc(state.fetchedAt ? `${Math.round((Date.now() - state.fetchedAt) / 1000)} s ago` : 'not yet'))}${row('Forgejo', esc(!s ? '—' : f.ok === false ? 'unreachable' : f.version || 'reachable'))}${row('Scope', `<span title="${esc(org.title || '')}">${esc(s ? org.text : '—')}</span>`)}${row('Agents reporting', esc(s ? Object.keys(s.agents || {}).sort().join(', ') || 'none' : '—'))}</dl>`;
}
function renderRoute() {
  let html;
  try {
    const page = pageFor(state.route);
    html = page?.render ? page.render(state.route, helpers()) : null;
    if (html === null || html === undefined) {
      const d = window.CIFleetShell.DEST[state.route.dest];
      html = shellUi.header({dest: state.route.dest, sub: state.route.sub, title: d ? d.label : 'ci-fleet'}) + '<p class="dim pad">Nothing to show at this address.</p>';
    }
  }
  catch (err) { console.error(err); html = `<div class="empty">This screen failed to render: ${esc(err && err.message)}</div>`; }
  if (html === lastHtml) return;
  lastHtml = html;
  patchInto($('#view'), html);
}

function parseHash() {
  const s = state.snap, repos = [...(s?.forge?.repos || []).map(r => r.name || r), ...(s?.prs || []).map(p => p.repo),
    ...window.CIFleetRepos.reposIn(s)].filter(r => typeof r === 'string' && r.includes('/'));
  // A list page keeps its filter selection after a "?" (#jobs?state=waiting&why=busy); the path alone names the page.
  const mark = location.hash.indexOf('?'), path = mark < 0 ? location.hash : location.hash.slice(0, mark), query = mark < 0 ? '' : location.hash.slice(mark + 1);
  const upgraded = window.CIFleetShell.upgrade(path, repos);
  if (upgraded) history.replaceState(null, '', upgraded + (query ? '?' + query : ''));
  const res = window.CIFleetShell.resolve(upgraded || path) || window.CIFleetShell.resolve('#now');
  const legacy = res.legacy ? parseLegacy(res.legacy) : {name: 'shell'};
  return {...legacy, dest: res.dest, sub: res.sub, id: res.id, idKind: res.idKind, legacyHash: res.legacy, query};
}
/* The legacy panels' own parser, fed the legacy form of the current route. */
function parseLegacy(hash) {
  const coordinationRoute = window.CIFleetCoordination.parse(hash);
  if (coordinationRoute) return coordinationRoute;
  const catalogRoute = window.CIFleetCatalog?.parse(hash);
  if (catalogRoute) return catalogRoute;
  const laneRoute = window.CIFleetLane.parse(hash);
  if (laneRoute) return laneRoute;
  const failuresRoute = window.CIFleetFailures.parse(hash);
  if (failuresRoute) return failuresRoute;
  const statsRoute = window.CIFleetJobStats.parse(hash);
  if (statsRoute) return statsRoute;
  const schedulerRoute = window.CIFleetScheduler.parse(hash);
  if (schedulerRoute) return schedulerRoute;
  const capacityRoute = window.CIFleetCapacity.parseRoute(hash);
  if(capacityRoute)return capacityRoute;
  const operations = window.CIFleetOperations.parseRoute(hash);
  if (operations) return operations;
  const [name, arg] = hash.replace(/^#/, '').split('/');
  if (name === 'prs') {
    try {
      const repo = decodeURIComponent(arg || '');
      if (/^[\w.-]+\/[\w.-]+$/.test(repo)) return {name, repo};
    } catch { /* Open all repositories. */ }
    return {name};
  }
  if (name === 'releases') return {name};
  if (name === 'queue' && ['running','waiting','blocked','finished'].includes(arg)) return {name, status: arg};
  if (name === 'job' && /^\d+$/.test(arg || '')) return { name: 'job', arg };
  const [, , number] = hash.replace(/^#/, '').split('/');
  if (name === 'pr') {
    let repo = '';
    try { repo = decodeURIComponent(arg || ''); } catch (e) { return { name: 'prs' }; } // a malformed link falls back to the list
    if (/^[\w.-]+(?:\/[\w.-]+)?$/.test(repo) && /^[1-9]\d{0,8}$/.test(number || '')) return { name: 'pr', arg: repo, number };
    return { name: 'prs' };
  }
  // #pools and #pools/<name> are aliases for the Capacity page with that pool selected.
  if (name === 'pools') {
    try { return {name: 'capacity', kind: 'overview', pool: decodeURIComponent(arg || '')}; }
    catch { return {name: 'capacity', kind: 'overview', pool: ''}; }
  }
  if (name === 'fleet') {
    try { return {name, host: decodeURIComponent(arg || ''), runner: decodeURIComponent(number || '')}; }
    catch { return {name}; }
  }
  // Earlier Supervisor and Recovery links land on their replacements.
  if (name === 'runner' || name === 'recovery') return {name: 'runner', arg: /^[a-f0-9]{32}$/.test(arg || '') ? arg : null};
  if (name === 'policy' || name === 'supervisor') return {name: 'policy'};
  return { name: ['queue', 'prs', 'drift'].includes(name) ? name : 'operations' };
}
function applyRoute(initial) {
  const previous = state.route;
  state.route = parseHash();
  const keepCatalogList = (previous.name === 'catalog' && state.route.name === 'catalog' &&
    previous.tab === state.route.tab) || (['operations', 'incident'].includes(previous.name) && ['operations', 'incident'].includes(state.route.name));
  if (state.route.name === 'capacity' && state.route.view) state.pools.view = state.route.view;
  if (state.route.name === 'catalog') {
    catalog.state.edit = false;
    if (previous.name !== 'catalog' || previous.tab !== state.route.tab) catalog.state.search = '';
    if (!catalog.state.data || previous.name !== 'catalog') catalog.poll();
  }
  if(state.route.name==='capacity') capacity.go(state.route);
  if(state.route.name==='capacity' && state.pools.view==='overflow') overflowView.poll();
  if (viewingArtifacts()) artifactView.poll();
  if(state.route.name==='runner') { recovery.select(state.route.arg); if (!state.route.arg) recovery.poll(); trackRunnerHistory(); }
  if(CONSOLE_ROUTES.includes(state.route.name)) { supervisor.poll(); capacity.pollInventory(); }
  if (state.route.name === 'queue') state.q.status = state.route.status || 'all';
  state.job = state.route.name === 'job' ? { id: state.route.arg, data: null, error: null } : null;
  state.pr = state.route.name === 'pr' ? { repo: state.route.arg, number: state.route.number, data: null, error: null } : null;
  document.title = `ci-fleet — ${window.CIFleetShell.DEST[state.route.dest]?.label || ''}${state.job ? ' · job ' + state.job.id : ''}${state.pr ? ` · ${state.pr.repo} #${state.pr.number}` : ''}`;
  pageFor(state.route)?.onRoute?.(state.route, helpers());
  if (!keepCatalogList) {
    $('#view').replaceChildren(); lastHtml = null;
    window.scrollTo(0, 0);
  }
  renderChrome(); renderRoute();
  if (!initial && !keepCatalogList) $('#main').focus({ preventScroll: true });
  if ([...OPS_ROUTES, 'policy'].includes(state.route.name)) ops.poll();
  if (!initial && ['job', 'queue', 'pr', 'prs', 'scheduler'].includes(state.route.name)) poll();
  if (state.route.name === 'lane') laneView.poll();
  if (state.route.name === 'failures') failuresView.poll(state.route.days);
  if (state.route.name === 'stats') jobStats.poll(state.route.days);
  if (state.route.name === 'coordination') coordination.state.ui.formError = null;
  pollShared();
}

async function getJSON(url, options = {}) {
  const r = await fetch(url, { ...options, cache: 'no-store' });
  if (!r.ok) throw new Error(`${url} → HTTP ${r.status}`);
  return r.json();
}
const finishedQuery = text => String(text || '').toLowerCase().split(/\s+/).filter(Boolean).join(' ');
async function loadFinished() {
  if (state.route.name !== 'queue' || state.q.status !== 'finished') return;
  const query = finishedQuery(state.q.text);
  if (state.finished.query !== query) state.finished = { ...newFinishedState(), query };
  const F = state.finished, request = ++F.request;
  F.loading = true;
  const parameters = new URLSearchParams({ limit: '25', q: query });
  if (F.cursor) parameters.set('cursor', F.cursor);
  try {
    const page = await getJSON(`/api/finished?${parameters}`);
    if (state.finished === F && F.request === request) { F.data = page; F.until = page.until; F.error = null; }
  } catch (error) {
    if (state.finished === F && F.request === request) F.error = error.message;
  } finally {
    if (state.finished === F && F.request === request) F.loading = false;
  }
}
function selectFinishedPage(action) {
  const F = state.finished;
  if (action === 'newest') state.finished = { ...newFinishedState(), query: finishedQuery(state.q.text) };
  else if (F.loading) return Promise.resolve();
  else if (action === 'next' && F.data && F.data.next_cursor) {
    F.previous.push(F.data.cursor); F.cursor = F.data.next_cursor; F.data = null;
  } else if (action === 'previous' && F.previous.length) {
    F.cursor = F.previous.pop(); F.data = null;
  } else if (action !== 'retry') return Promise.resolve();
  return loadFinished();
}
function setQueueText(text) {
  state.q.text = text;
  state.finished = { ...newFinishedState(), query: finishedQuery(text) };
  return loadFinished();
}
async function loadJob() {
  const J = state.job; if (!J) return;
  if (J.data && J.data.task && ['success', 'failure', 'cancelled', 'skipped'].includes(J.data.task.status)) return;
  try { const data = await getJSON(`/api/job/${encodeURIComponent(J.id)}`); if (state.job === J) { J.data = data; J.error = null; } }
  catch (err) { if (state.job === J) { J.error = err.message; state.error = err; } }
}
async function loadPr() {
  const R = state.pr; if (!R || !state.snap) return;
  const pr = (state.snap.prs || []).find(p => matchesPrRoute(p, R));
  const repo = R.repo.includes('/') ? R.repo : pr ? pr.repo : `${(state.snap.forge || {}).org || ''}/${R.repo}`;
  try {
    const data = await getJSON(`/api/pr?${new URLSearchParams({ repo, number: R.number })}`);
    if (state.pr === R && (data.pr || !state.snap?.cachedPrRepos?.includes(repo))) { R.data = data; R.error = null; }
  } catch (err) { if (state.pr === R) R.error = err.message; }
}
async function poll() {
  if (polling) { again = true; return; }
  polling = true; again = false; clearTimeout(timer);
  try {
    if (!document.hidden || !state.snap) {
      state.error = null;
      try {
        const next = await getJSON('/api/snapshot');
        state.snap = retainPendingPrs(next, state.snap);
        state.d = derive(state.snap);
        state.fetchedAt = Date.now();
      }
      catch (err) { state.error = err; } // keep the last data on screen
      if (state.route.name === 'scheduler') await scheduler.poll(state.route.tab);
      if (state.route.name === 'lane') await laneView.poll();
      if (state.route.name === 'failures') await failuresView.poll(state.route.days);
      if (state.route.name === 'stats') await jobStats.poll(state.route.days);
      await loadJob();
      await loadPr();
      await loadFinished();
    }
  } finally { polling = false; }
  renderChrome(); renderRoute();
  if (again) { poll(); return; }
  timer = setTimeout(poll, POLL_MS);
}

function reviewScheduler(action, host, attempt) {
  const draft = {generation: scheduler.state.view?.controller?.generation, action};
  if (host) draft.host = host;
  if (attempt) draft.attempt = attempt;
  if (!window.CIFleetScheduler.commandReady(scheduler.state, draft)) { renderRoute(); return; }
  const id = [...crypto.getRandomValues(new Uint8Array(16))].map(x => x.toString(16).padStart(2,'0')).join('');
  scheduler.state.review = {id, ...draft};
  scheduler.state.unknown = false;
  renderRoute();
}
async function submitScheduler(command) {
  if (scheduler.state.submitting || scheduler.state.review !== command) return;
  if (!scheduler.state.unknown && !window.CIFleetScheduler.commandReady(scheduler.state, command)) {
    renderRoute();
    return;
  }
  if (!state.token) { openSignin(() => submitScheduler(command)); return; }
  scheduler.state.submitting = true;
  renderRoute();
  try {
    const result = await post('/api/scheduler/request', command, state.token);
    if (!result.ok) {
      if (result.status >= 500) throw new Error('submission outcome unknown');
      toast(result.data?.error || 'Scheduler request rejected', 'err');
      return;
    }
    if (scheduler.state.review === command) scheduler.state.review = null;
    toast('Scheduler request recorded. Awaiting controller acknowledgement.');
    await scheduler.poll(state.route.tab);
  } catch (error) {
    if (scheduler.state.review === command) scheduler.state.unknown = true;
  } finally {
    scheduler.state.submitting = false;
    renderRoute();
  }
}
function onClick(e) {
  const close = e.target.closest('[data-close]');
  if (close) { closeDialog(close.closest('dialog')); return; }
  const el = e.target.closest('[data-act]');
  if (!el) return;
  const a = el.dataset.act, pageAct = pageFor(state.route)?.act?.[a];
  if (pageAct) { pageAct(el, helpers(), e); return; }
  if (a === 'theme') { setTheme(el.dataset.theme || (document.documentElement.dataset.theme === 'light' ? 'dark' : 'light')); renderRoute(); }
  else if (a === 'palette') openPalette();
  else if (a === 'tray') { const list = $('#tray-list'); list.hidden = !list.hidden; $('#tray-pill').setAttribute('aria-expanded', String(!list.hidden)); }
  else if (a === 'scheduler-page') scheduler.page(el.dataset.group, Number(el.dataset.step));
  else if (a === 'scheduler-job') {
    scheduler.state.select = scheduler.state.select === el.dataset.job ? '' : el.dataset.job;
    renderRoute();
  }
  else if (a === 'scheduler-host-jobs') {
    scheduler.filter('', el.dataset.host);
    if (state.route.tab !== 'jobs') location.hash = '#scheduler/jobs';
  }
  else if (a === 'scheduler-command') reviewScheduler(el.dataset.command, el.dataset.host);
  else if (a === 'scheduler-clear') {
    const job = scheduler.state.view?.controller?.preference;
    if (job) reviewScheduler('clear', '', window.CIFleetScheduler.exact(job));
  }
  else if (a === 'scheduler-submit' && scheduler.state.review) submitScheduler(scheduler.state.review);
  else if (a === 'scheduler-dismiss') { scheduler.state.review = null; renderRoute(); }
  else if(a === 'capacity-refresh') capacity.poll();
  else if(a === 'capacity-draft') {
    try { capacity.draft(el.dataset.key); location.hash = '#capacity/pool/' + el.dataset.key; }
    catch (error) { toast(error.message, 'err'); }
  }
  else if(a === 'capacity-lookup') capacity.lookup().then(id=>{if(id)location.hash='#capacity/plan/'+id;});
  else if(a === 'supervisor-read') supervisor.poll();
  else if (a === 'copy-effort') {
    const id = el.dataset.effort;
    if (EFFORT_ID.test(id)) copyText(id).then(ok => {
      if (ok) toast(`Copied ${id}.`, 'ok');
      else window.prompt('Copy this effort ID', id);
    });
  }
  else if (a.startsWith('finished-')) { selectFinishedPage(a.slice('finished-'.length)).then(renderRoute); renderRoute(); }
  else if (a === 'signin') openSignin();
  else if (a === 'coord') coordination.act(el.dataset.op, el, state.route, coordHelpers());
  else if (a === 'control') startControl({ action: el.dataset.action, target: el.dataset.target, repo: el.dataset.repo, title: el.dataset.title, desc: el.dataset.desc, confirm: el.dataset.confirm });
}

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  store.set('cifleet.theme', theme);
}

/* ------------------------------ shell glue ------------------------------ */
/* The shared controllers each destination reads, polled while it is shown.
 * Pages poll only their own data; this is the one place shared data is kept fresh. */
function pollShared() {
  const r = state.route, sub = r.sub;
  pollReleases();
  supervisor.poll(); // the sidebar's Recovery line reads it on every page
  switch (r.dest) {
    case 'now': ops.poll(); coordination.poll('control'); break;
    case 'journal': ops.poll(); break;
    case 'fleet':
      coordination.poll('maintenance'); coordination.poll('access');
      if (sub === 'hosts') scheduler.poll('hosts');
      if (sub === 'runners' && r.id) recovery.poll();
      break;
    case 'capacity':
      if (sub === 'pools' || sub === 'overflow') overflowView.poll();
      if (sub === 'planner' && !capacity.state.editor && !capacity.state.review) capacity.poll();
      break;
    case 'prs': laneView.poll(); break;
    case 'coordination': coordination.poll(r.surface); break;
    case 'settings':
      if (sub === 'recovery') ops.poll();
      if (sub === 'lane') laneView.poll();
      if (sub === 'access') coordination.poll('access');
      if (sub === 'storage') artifactView.poll();
      break;
  }
}
/* Read on every page: the sidebar counts it. Rendered by ui/page-releases.js. */
async function pollReleases() {
  try { state.releases = await getJSON('/api/releases'); state.releasesError = null; }
  catch (err) { state.releases = null; state.releasesError = err.message || 'unavailable'; }
  renderChrome();
  if (state.route.dest === 'releases') renderRoute();
}
async function pollAttention() {
  try { state.attention = await getJSON('/api/attention'); state.attentionError = null; }
  catch (err) { state.attention = null; state.attentionError = err.message || 'unavailable'; }
  await settleTray(state.attention);
  renderChrome();
}
/* The tray drops an action once it is resolved: no longer in /api/attention's in_flight, and its own
   record (/api/actions/<id>) says history only, or nothing is in flight for its target any more (the
   outcome was observed). An id the collector does not know as an action has nothing to wait for. */
async function settleTray(att) {
  if (!att || !state.inflight.length) return;
  const rows = Array.isArray(att.in_flight) ? att.in_flight : null;
  if (!rows) return;
  const listed = new Set(rows.map(a => a.action_id)), targets = new Set(rows.map(a => a.target));
  const keep = await Promise.all(state.inflight.map(async a => {
    if (listed.has(a.id)) return true;
    if (Number(att.generated) * 1000 < a.at) return true; // read before this action was requested
    try {
      const action = (await getJSON(`/api/actions/${encodeURIComponent(a.id)}`))?.action;
      if (!action || action.protection !== 'potentially_active') return false;
      const target = typeof action.target === 'object' ? action.target?.target ?? action.target?.name : action.target;
      return targets.has(String(target ?? ''));
    } catch (err) { return !/HTTP (400|404)$/.test(err.message); }
  }));
  const gone = new Set(state.inflight.filter((a, i) => !keep[i]).map(a => a.id));
  if (gone.size) state.inflight = state.inflight.filter(a => !gone.has(a.id));
}
let paletteItems = [], paletteAt = 0;
function openPalette() {
  const dlg = $('#dlg-palette'), input = $('#palette-input');
  input.value = ''; renderPalette();
  if (!dlg.open) openDialog(dlg);
  input.focus();
}
function renderPalette() {
  paletteItems = window.CIFleetShell.paletteMatch(window.CIFleetShell.paletteIndex(state.snap), $('#palette-input').value);
  paletteAt = 0; drawPalette();
}
function drawPalette() {
  $('#palette-list').innerHTML = paletteItems.map((it, i) => `<li role="option"><a href="${esc(it.href)}" data-palette-go${i === paletteAt ? ' aria-selected="true"' : ''}>${esc(it.label)} <span>${esc(it.hint)}</span></a></li>`).join('') || '<li class="dim pad">No match</li>';
}
function paletteKey(e) {
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); paletteAt = clamp(paletteAt + (e.key === 'ArrowDown' ? 1 : -1), 0, Math.max(0, paletteItems.length - 1)); drawPalette(); }
  else if (e.key === 'Enter' && paletteItems[paletteAt]) { e.preventDefault(); location.hash = paletteItems[paletteAt].href; closeDialog($('#dlg-palette')); }
}
/* The in-flight tray: this console's actions not yet resolved (DESIGN.md §2.1). */
function renderTray() {
  const fresh = state.inflight.filter(a => Date.now() - a.at < 30 * 60 * 1000);
  $('#tray').hidden = !fresh.length;
  setText($('#tray-count'), `${fresh.length} action${fresh.length === 1 ? '' : 's'} in flight`);
  const html = fresh.map(a => `<a href="#journal/action/${esc(a.id)}">${esc(a.title)}<span class="mono">${esc(a.id)} · requested ${esc(dur((Date.now() - a.at) / 1000))} ago</span></a>`).join('');
  if ($('#tray-list').innerHTML !== html) $('#tray-list').innerHTML = html;
}
/* The one helper object every page module receives. */
/* A list page records its filter selection in the address without a route change: the link can be
   copied and reloaded, and the page is not rebuilt (an open menu and the scroll position stay). */
function setQuery(base, query) {
  state.route.query = query;
  history.replaceState(null, '', base + (query ? '?' + query : ''));
}
function helpers() {
  return {esc, dur, fmtStamp, fmtClock, num, has, clamp, state, snap: () => state.snap, d: () => state.d,
    shell: shellUi, chip: shellUi.chip, sheet: spec => startControl(spec), post, getJSON, pollReleases, renderRoute, renderChrome, toast, copyText,
    repoUrl, hostMeters, runnerControl, effortForPr, shellPage, setQuery,
    ops, recovery, supervisor, capacity, overflow: overflowView, artifacts: artifactView, lane: laneView, coordination, scheduler, catalog, failures: failuresView, jobStats};
}

function init() {
  const savedTheme = store.get('cifleet.theme');
  setTheme(savedTheme === 'light' || savedTheme === 'dark' ? savedTheme : window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
  Object.assign(els, {
    toasts: $('#toasts'), dlgSignin: $('#dlg-signin'), signinToken: $('#signin-token'), signinMsg: $('#signin-msg'), signinSubmit: $('#signin-submit'), signinSignout: $('#signin-signout'),
    dlgConfirm: $('#dlg-confirm'), cTitle: $('#confirm-title'), cDesc: $('#confirm-desc'), cFacts: $('#confirm-facts'), cDiff: $('#confirm-diff'), cNote: $('#confirm-note'), cNoteText: $('#confirm-note-text'), cWarn: $('#confirm-warn'), cReason: $('#confirm-reason'), cReasonLabel: $('#confirm-reason-label'), cSubmit: $('#confirm-submit'),
  });
  document.addEventListener('click', onClick);
  for (const type of ['input', 'change', 'submit']) $('#view').addEventListener(type, e => {
    const page = pageFor(state.route);
    if (page?.[type] && page[type](e, helpers())) e.stopImmediatePropagation();
  }, true);
  document.addEventListener('keydown', e => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); openPalette(); }
  });
  $('#palette-list').addEventListener('click', e => { if (e.target.closest('[data-palette-go]')) closeDialog($('#dlg-palette')); });
  $('#palette-input').addEventListener('input', renderPalette);
  $('#palette-input').addEventListener('keydown', paletteKey);
  pollAttention(); setInterval(() => { if (!document.hidden) pollAttention(); }, POLL_MS);
  $('#signin-form').addEventListener('submit', onSignin);
  $('#confirm-form').addEventListener('submit', onConfirm);
  els.signinSignout.addEventListener('click', () => { signOut(); closeDialog(els.dlgSignin); toast('Signed out.'); });
  $('#view').addEventListener('input', e => {
    const coordForm = e.target.closest('[data-coord-form]');
    if (coordForm) coordination.input(coordForm.dataset.coordForm, coordForm, state.route, coordHelpers());
    else if (e.target.id === 'scheduler-filter') scheduler.filter(e.target.value,scheduler.state.filterHost);
    else if (e.target.id === 'catalog-search') { catalog.state.search = e.target.value; renderRoute(); }
    else if (e.target.hasAttribute('data-catalog-packages')) {
      catalog.state.packageSearch.set(e.target.dataset.catalogPackages, e.target.value);
      renderRoute();
    }
    else if (e.target.id === 'queue-filter') { setQueueText(e.target.value).then(renderRoute); renderRoute(); }
  });
  $('#view').addEventListener('change', e => {
    if (e.target.id === 'catalog-repo') catalog.select(e.target.value);
    if (e.target.id === 'catalog-scope') { catalog.state.scope = e.target.value; renderRoute(); }
    if (e.target.id === 'capacity-candidate') capacity.choose(e.target.value);
  });
  $('#view').addEventListener('submit', e => {
    if (e.target.dataset.coordForm) { e.preventDefault(); coordination.form(e.target.dataset.coordForm, e.target, state.route, coordHelpers()); return; }
    if (e.target.id === 'scheduler-placement') {
      e.preventDefault();
      const {key, exact} = window.CIFleetScheduler;
      const form = e.target.elements;
      const job = (state.snap?.jobs?.waiting || []).find(item => key(item) === form.job.value);
      const attempt = exact(job);
      if (attempt) {
        scheduler.state.select = form.job.value;
        reviewScheduler('prefer', form.host.value, attempt);
      }
    }
  });
  setInterval(() => { if (!document.hidden) pollShared(); }, POLL_MS);
  setInterval(() => { if (!document.hidden && ['now', 'fleet', 'capacity'].includes(state.route.dest)) capacity.pollInventory(); }, 3 * POLL_MS);
  window.addEventListener('hashchange', () => {
    // A review sheet belongs to the page it was opened on.
    if (els.dlgConfirm.open) { pendingControl = null; closeDialog(els.dlgConfirm); }
    if ($('#dlg-palette').open) closeDialog($('#dlg-palette'));
    applyRoute(false);
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { poll(); pollShared(); } });
  setInterval(() => {
    renderChrome();
    // Age time-based views even if either network request is still pending.
    // Every page re-renders on the tick: ages move, and shared controllers that
    // finished a poll show up within a second (renderRoute skips unchanged HTML).
    renderRoute();
  }, 1000);
  const saved = store.get(TOKEN_KEY);
  if (saved) whoami(saved).then(who => { state.token = saved; state.who = who; renderChrome(); if (state.route.name === 'catalog') catalog.poll(); }).catch(() => store.set(TOKEN_KEY, ''));
  applyRoute(true);
  poll();
}
init();

})();
