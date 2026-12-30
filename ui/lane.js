'use strict';
// The Lane: requested heavy-lane runs and the shadow batching controller (cifleet/lane.py), shown as
// PRs › Lane, the Lane panel on a PR page and Settings › Lane. Every screen reads GET /api/lane;
// controls go through the review sheet and POST to /api/lane/* with the signed-in token.
(() => {
const STATE_WORD = {requested: 'QUEUED', running: 'RUNNING SOLO', queued: 'QUEUED FOR A BATCH', boarded: 'BOARDED', passed: 'PASSED',
  failed: 'FAILED', stale: 'STALE', lost: 'LOST', conflicts: 'CONFLICTS', left: 'LEFT', closed: 'CLOSED'};
const NODE_TAG = {pending: ['', 'WAITING FOR A SLOT'], running: ['blue', 'RUNNING'], green: ['green', 'GREEN'], red: ['coral', 'RED'],
  eliminated: ['', 'RED BY ELIMINATION · NOT RUN'], dissolved: ['amber', 'DISSOLVED'], empty: ['', 'NO SEATS LEFT']};
const liveBatches = v => (v.batches || []).filter(b => b && b.id);
const inFlightBatches = v => liveBatches(v).filter(function busy(b) { return ['pending', 'running'].includes(b.state) || (b.children || []).some(busy); });
const SETTING_GROUPS = [
  ['Auto engage', [['min_requests_per_hour', 'Min requests per hour'], ['engage_wait_factor', 'Engage at queue wait > × lane p50'],
    ['engage_checks', 'Consecutive checks'], ['disengage_wait_factor', 'Disengage at queue wait < × lane p50'],
    ['disengage_minutes', '…for minutes'], ['min_dwell_minutes', 'Minimum dwell, minutes'], ['stale_minutes', 'Stale inputs after, minutes']]],
  ['Sizing, trips and flakes', [['size_cap', 'Size cap (default 4)'], ['p_window', 'p̂ window, finished requests'],
    ['evidence_hours', 'p̂ and flake rate use outcomes from the last, hours'],
    ['min_outcomes', 'p̂ needs at least'], ['size_p_cap', 'Cap while p̂ ≤'], ['size_p_4', 'Size 4 while p̂ ≤'], ['size_p_2', 'Size 2 while p̂ ≤'],
    ['trip_p', 'Trip at p̂ ≥'], ['trip_flake', 'Trip at flake rate ≥'], ['rearm_minutes', 'Re-arm after clear for, minutes'],
    ['ledger_flakes', 'Ledger: flakes in 30 days']]],
  ['Capacity', [['reserved_slots', 'Reserved batch slots'], ['borrow_slots', 'Halves may borrow a free slot'],
    ['use_overflow', 'Use AWS overflow for batches'], ['redispatches', 'Re-dispatches before dissolve'], ['shadow', 'Shadow while Off'],
    ['lane_p50_default_minutes', 'Lane p50 until measured, minutes']]],
];

function parse(hash) {
  const match = /^#lane(?:\/(overview|batches|queue|sessions|history|flakes|controller|settings))?$/.exec(hash);
  return match ? {name: 'lane', tab: match[1] || 'overview'} : null;
}

function create(get, onChange) {
  const state = {view: null, error: null, at: 0, pending: false};
  return {
    state,
    async poll() {
      if (state.pending) return;
      state.pending = true;
      try {
        const view = await get('/api/lane');
        if (!view || view.schema_version !== 1) throw new Error('Incompatible lane data');
        state.view = view; state.error = null; state.at = Date.now();
      } catch (err) { state.error = err.message || String(err); }
      finally { state.pending = false; onChange(); }
    },
  };
}

// -- small helpers ---------------------------------------------------------------
const pct = v => v === null || v === undefined ? '—' : `${Math.round(v * 100)} %`;
const num2 = v => v === null || v === undefined ? '—' : Number(v).toFixed(2);
const clampPct = v => Math.max(0, Math.min(100, v));
function effortFor(h, repo, pr) { return h.effortForPr?.(repo, pr) || ''; }
function sha(v) { return String(v || '').slice(0, 7); }

// -- batch split trees, drawn by the Lane page and its batch page ---------------------
function treeNode(node, members, h, repo) {
  const tone = !node.run ? 'skip' : node.red ? 'red' : 'grn';
  const prs = node.prs.map(pr => {
    const m = members[pr] || {};
    const cls = m.state === 'passed' ? 'g' : m.state === 'failed' ? 'c' : ['stale', 'left', 'closed'].includes(m.state) ? 'x' : '';
    return `<span class="lane-pr ${cls}">#${h.esc(pr)}${effortFor(h, repo, pr)}</span>`;
  }).join('');
  const label = node.label === 'root' ? `Root · ${node.prs.length} PRs` : `${node.label} · ${node.prs.length} PR${node.prs.length === 1 ? '' : 's'}`;
  const tag = !node.run ? '<span class="badge">RED BY ELIMINATION · NOT RUN</span>' : node.red ? `<span class="badge coral">RED</span>` : `<span class="badge green">GREEN${node.prs.length > 1 || node.label !== 'root' ? ` · ${node.prs.length} receipt${node.prs.length === 1 ? '' : 's'}` : ''}</span>`;
  const kids = node.children.length ? `<div class="lane-kids">${node.children.map(c => treeNode(c, members, h, repo)).join('')}</div>` : '';
  const wasted = (node.wasted || []).map(pr => `<span class="lane-pr x" title="head moved, left or closed: rode in the root run only">#${h.esc(pr)}${effortFor(h, repo, pr)}</span>`).join('');
  return `<div class="lane-node ${tone}"><div><b>${h.esc(label)}</b><div class="lane-prs">${prs}${wasted}</div></div>${tag}</div>${kids}`;
}

function liveNode(node, h, repo = node.repo) {
  const [tone, word] = NODE_TAG[node.state] || ['', String(node.state).toUpperCase()];
  const cls = node.state === 'running' ? 'run' : node.state === 'green' ? 'grn' : node.state === 'red' ? 'red' : 'skip';
  const prs = (node.seats || []).map(m => {
    const c = m.state === 'passed' ? 'g' : m.state === 'failed' ? 'c' : ['stale', 'left', 'closed', 'conflicts'].includes(m.state) ? 'x' : '';
    return `<span class="lane-pr ${c}" title="${h.esc(m.state)}${m.session ? ' · ' + h.esc(m.session) : ''}">#${h.esc(m.pr)}${effortFor(h, m.repo || repo, m.pr)}</span>`;
  }).join('');
  const label = node.label === 'root' ? `Root · ${node.prs.length} PRs` : `${node.label} · ${node.prs.length} PR${node.prs.length === 1 ? '' : 's'}`;
  const run = node.run_index || node.run_id;
  const meta = [node.pr ? `PR #${h.esc(node.pr)}` : '', run ? `run ${h.esc(run)}` : '', node.failed_jobs?.length ? h.esc(node.failed_jobs.join(', ')) : '']
    .filter(Boolean).join(' · ');
  const kids = node.children?.length ? `<div class="lane-kids">${node.children.map(c => liveNode(c, h, repo)).join('')}</div>` : '';
  return `<div class="lane-node ${cls}"><div><b>${h.esc(label)}</b> <span class="small dim">${meta}</span>${node.pr ? effortFor(h, repo, node.pr) : ''}<div class="lane-prs">${prs}</div></div>
    <span class="badge ${tone}">${h.esc(word)}</span></div>${kids}`;
}

function stateFromTree(tree, pr) {
  // The deepest node holding the PR: a green node passed it, a red single PR failed it.
  let node = tree;
  for (;;) {
    const child = node.children.find(c => c.prs.includes(pr));
    if (!child) break;
    node = child;
  }
  return {state: !node.red ? 'passed' : node.prs.length === 1 ? 'failed' : ''};
}


/* ============================ the console ============================
 * PRs › Lane (docs/web/DESIGN.md S9; renderings/png/Lane.png), the Lane panel on a PR
 * page (S6) and Settings › Lane. Every mutation opens the review sheet (h.sheet); the
 * sheet's `run` posts with the signed-in token. Tones: orange only for real trouble (a
 * trip, a stale input, a signal past its trip mark), blue for a signal that is engaging
 * batching, grey otherwise. Settings › Lane is owned by the Settings page, which calls
 * CIFleetLane.console.settings(h) and delegates CIFleetLane.console.act / input. */
const enc = encodeURIComponent;
const C = {draft: null, preview: null, previewing: false};
const minsW = s => !Number.isFinite(s) ? '—' : `${Math.max(Math.round(s / 60), s > 0 ? 1 : 0)} min`;
const one = v => v === null || v === undefined ? '—' : Number(v).toFixed(1);
const clk = (h, t) => !Number.isFinite(t) ? '—' : h.fmtClock ? String(h.fmtClock(t)).slice(0, 5) : h.fmtStamp(t);
const prHash = (repo, n) => `#prs/${String(repo).split('/').map(enc).join('/')}/${enc(n)}`;
const batchHash = id => `#prs/lane/batch/${enc(id)}`;
const signedAs = h => h.state?.who ? `${h.state.who.login} · human` : 'sign in to continue';
/* An effort chip only where an effort is linked (the PR page says when one is not). */
const linkedEffort = (h, repo, n) => (h.snap?.()?.prs || []).some(p => p.repo === repo && String(p.number) === String(n) && (p.efforts || []).length)
  ? `<span class="pp-effort">${effortFor(h, repo, n)}</span>` : '';
const tagC = (h, text, tone = '') => `<span class="chip ln-tag ${tone}">${h.esc(text)}</span>`;

function word(v) {
  if (!v) return '';
  const c = v.controller?.state;
  if (c === 'tripped' || c === 'stale') return c;
  if (v.mode?.paused) return 'paused';
  if (v.mode?.mode === 'off') return 'off';
  return c === 'engaged' ? 'engaged' : 'idle';
}
function requestWord(r) {
  if (r.state === 'boarded' || (r.batch_id && ['running', 'queued'].includes(r.state))) return `${r.state === 'running' ? 'RUNNING' : 'BOARDED'} B-${r.batch_id}`;
  return STATE_WORD[r.state] || String(r.state || '').toUpperCase();
}
const requestTone = st => st === 'boarded' ? 'blue' : ['failed', 'stale', 'lost', 'conflicts'].includes(st) ? 'orange' : st === 'passed' ? 'blue' : ['left', 'closed'].includes(st) ? '' : 'violet';
const EVENT = {requested: 'Lane requested', running: 'Lane batcher: departed solo', queued: 'Queued for a batch', boarded: 'Boarded a batch',
  passed: 'Lane verdict: passed', failed: 'Lane verdict: failed', stale: 'Head moved: the seat went stale', lost: 'Lost: no run; requested again',
  left: 'Left the lane', closed: 'PR closed', landed: 'Landed', flake: 'Flake recorded', duplicate_request: 'Duplicate request',
  deferred: 'Deferred', conflicts: 'Conflicts with main'};
function eventText(e) {
  const who = e.session || e.actor;
  let t = EVENT[e.kind] || String(e.kind || '').replace(/_/g, ' ');
  if (e.kind === 'boarded' && e.payload?.batch) t += ` b-${e.payload.batch}`;
  if (e.kind === 'failed' && e.payload?.jobs?.length) t += ` (${e.payload.jobs.join(', ')})`;
  if (['requested', 'left', 'duplicate_request'].includes(e.kind) && who) t += ` by ${who}`;
  if (e.payload?.reason) t += `: ${e.payload.reason}`;
  return t;
}

/* -------- sheets -------- */
async function lanePost(h, path, body, done) {
  const r = await h.post(path, body, h.state.token);
  await h.lane.poll();
  return r.ok ? {ok: true, message: done(r.data || {})} : {ok: false, message: (r.data && r.data.error) || `HTTP ${r.status}`};
}
const LANE_NOTE = 'It is recorded in the batcher log with your name; the Lane page shows the new state on its next poll.';
const MODE_WORD = {off: 'Off', auto: 'Auto', on: 'On'};
const MODE_WHAT = {off: 'Every request runs solo, once; shadow batches still record what Auto would have done.',
  auto: 'The batcher engages when a signal passes its engage mark and disengages when the lane is quiet again.',
  on: 'Requests are batched whenever two or more wait, whatever the signals say.'};
function modeSheet(h, mode) {
  const v = h.lane.state.view, now = v?.mode?.mode;
  h.sheet({note: LANE_NOTE, title: `Set batching to ${MODE_WORD[mode]}?`, confirm: `Set ${MODE_WORD[mode]}`,
    desc: `${MODE_WHAT[mode]} Requests already running keep running; nothing is cancelled.`,
    get facts() { return [['Target', 'Lane batcher'], ['Now', `${MODE_WORD[now] || '—'} · ${word(v) || '—'}`], ['After', MODE_WORD[mode]], ['Path', 'POST /api/lane/mode'], ['Signed as', signedAs(h)]]; },
    reasonLabel: 'Reason (optional, recorded in the batcher log)',
    run: reason => lanePost(h, '/api/lane/mode', reason ? {mode, reason} : {mode}, d => `Batching ${d.mode || mode}.`)});
}
function pauseSheet(h, paused) {
  h.sheet({note: LANE_NOTE, title: paused ? 'Pause after the current batch?' : 'Resume departures?', confirm: paused ? 'Pause departures' : 'Resume departures',
    desc: paused ? 'Nothing new departs; what is in flight finishes and keeps its receipts. Requests keep queueing in order.' : 'The queue departs again in order, solo or batched as the mode says.',
    get facts() { return [['Target', 'Lane batcher departures'], ['Now', paused ? 'departing' : 'paused'], ['After', paused ? 'paused: nothing new departs' : 'departing'], ['Path', 'POST /api/lane/mode'], ['Signed as', signedAs(h)]]; },
    reasonLabel: 'Reason (optional, recorded in the batcher log)',
    run: reason => lanePost(h, '/api/lane/mode', reason ? {paused, reason} : {paused}, d => d.paused ? 'Paused: nothing new departs.' : 'Departures resumed.')});
}
function dissolveSheet(h) {
  const flying = inFlightBatches(h.lane.state.view || {});
  h.sheet({note: LANE_NOTE, title: 'Dissolve the in-flight batch?', confirm: 'Dissolve and run solo',
    desc: 'Cancels its runs. Every member goes back to the front of the solo queue with its place kept; PRs that already passed keep their receipts.',
    get facts() { return [['Target', flying.map(b => `b-${b.id} · ${b.prs.length} PRs`).join(', ') || 'no batch in flight'], ['After', 'each member runs solo, once'],
      ['Path', 'POST /api/lane/dissolve'], ['Signed as', signedAs(h)]]; },
    reasonLabel: 'Note (not recorded: the batcher log notes who dissolved, not why)',
    run: reason => lanePost(h, '/api/lane/dissolve', {reason: reason || 'console'}, d => `Dissolved: ${d.seats} seat(s) run solo.`)});
}
function rearmSheet(h) {
  const v = h.lane.state.view;
  h.sheet({note: LANE_NOTE, title: 'Re-arm batching?', confirm: 'Re-arm', reasonRequired: true, reasonLabel: 'What fixed it (required, recorded in the batcher log)',
    desc: `It tripped on: ${v?.controller?.trip || 'unknown'}. Do this once the cause is fixed. Every outcome up to now stops counting toward p̂, the flake rate and suspect main, so new failures have to trip it again on their own.`,
    get facts() { return [['Target', 'Lane trip'], ['Now', 'tripped: requests run solo'], ['After', 'armed; Auto may engage again'], ['Path', 'POST /api/lane/rearm'], ['Signed as', signedAs(h)]]; },
    run: reason => lanePost(h, '/api/lane/rearm', {reason}, d => `Re-armed (was ${d.trip}); earlier outcomes no longer count.`)});
}
function leaveSheet(h, repo, pr) {
  const r = [...(h.lane.state.view?.queue || []), ...(h.lane.state.view?.active || [])].find(x => x.repo === repo && String(x.pr) === String(pr));
  h.sheet({note: LANE_NOTE, title: `Leave the lane with #${pr}?`, confirm: 'Leave lane',
    desc: `Takes #${pr} out of the lane queue${r?.batch_id ? ` and off batch b-${r.batch_id}` : ''}. Its own CI keeps running; nothing is cancelled. Request again with ci-fleet lane request when it is ready.`,
    get facts() { return [['Target', `${repo} #${pr}`], ['Now', r ? requestWord(r) : '—'], ['After', 'LEFT; the PR runs on its own'], ['Path', 'POST /api/lane/leave'], ['Signed as', signedAs(h)]]; },
    reasonLabel: 'Note (not sent: leaving records no reason)',
    run: () => lanePost(h, '/api/lane/leave', {repo, pr: Number(pr)}, d => `Left #${d.pr ?? pr}.`)});
}
function changedSettings(v) {
  const current = v?.settings || {};
  return Object.fromEntries(Object.entries(C.draft || {}).filter(([k, x]) => current[k] !== x));
}
function replayText(p) {
  return p && !p.error ? `Replaying ${p.samples} recorded minutes: engages ${p.engages} times (${p.engaged_minutes} min), trips ${p.trips} times, about ${p.predicted_runs} runs for ${p.requests} requests (${num2(p.runs_per_verdict)} per verdict) at size ${p.size}.` : '';
}
async function preview(h) {
  C.previewing = true; h.renderRoute();
  try {
    const r = await h.post('/api/lane/replay', {settings: changedSettings(h.lane.state.view)}, h.state.token || '');
    C.preview = r.ok ? r.data : {error: (r.data && r.data.error) || `HTTP ${r.status}`};
  } catch (err) { C.preview = {error: err.message}; }
  C.previewing = false; h.renderRoute();
  return C.preview;
}
async function saveSheet(h) {
  const v = h.lane.state.view, changed = changedSettings(v);
  if (!Object.keys(changed).length) { h.toast('No setting changed.'); return; }
  const p = C.preview && !C.preview.error ? C.preview : await preview(h);
  const diff = Object.entries(changed).map(([k, x]) => `- ${k}: ${JSON.stringify(v.settings[k])}\n+ ${k}: ${JSON.stringify(x)}`).join('\n');
  h.sheet({note: LANE_NOTE, title: `Save ${Object.keys(changed).length} lane setting${Object.keys(changed).length === 1 ? '' : 's'}?`, confirm: 'Save and journal', diff,
    desc: 'The batcher uses the new values from its next evaluation. The change is journalled in the batcher log with your name.',
    get facts() { return [['Target', 'Lane batcher settings'], ['7-day replay', replayText(p) || (p?.error ? `unavailable: ${p.error}` : 'unavailable')], ['Path', 'POST /api/lane/settings'], ['Signed as', signedAs(h)]]; },
    reasonLabel: 'Note (not sent: the settings change is journalled without a reason)',
    run: () => lanePost(h, '/api/lane/settings', {settings: changed}, () => { C.draft = null; C.preview = null; return 'Settings saved and journalled.'; })});
}

const act = {
  'ln-mode': (el, h) => modeSheet(h, el.dataset.mode),
  'ln-pause': (el, h) => pauseSheet(h, el.dataset.paused === 'true'),
  'ln-dissolve': (el, h) => dissolveSheet(h),
  'ln-rearm': (el, h) => rearmSheet(h),
  'ln-leave': (el, h) => leaveSheet(h, el.dataset.repo, el.dataset.pr),
  'ln-preview': (el, h) => { preview(h); },
  'ln-save': (el, h) => { saveSheet(h); },
  'ln-discard': (el, h) => { C.draft = null; C.preview = null; h.renderRoute(); },
};
function input(e, h) {
  const el = e.target;
  if (!el.hasAttribute || !el.hasAttribute('data-ln-setting')) return false;
  C.draft = C.draft || {...(h.lane.state.view?.settings || {})};
  C.draft[el.dataset.lnSetting] = el.type === 'checkbox' ? el.checked : Number(el.value);
  C.preview = null;
  return true;
}

/* -------- Lane page (S9) -------- */
function modeBand(v, h) {
  const mode = v.mode || {}, c = v.controller || {};
  const segs = ['off', 'auto', 'on'].map(m => `<button type="button" data-act="ln-mode" data-mode="${m}" aria-pressed="${mode.mode === m}"${mode.mode === m ? ' disabled' : ''}>${MODE_WORD[m]}</button>`).join('');
  const w = word(v);
  const state = w === 'tripped' ? tagC(h, '◆ Tripped', 'orange') : w === 'stale' ? tagC(h, '△ Stale', 'orange') : w === 'engaged' ? tagC(h, '● Engaged', 'blue') : tagC(h, `○ ${w || 'idle'}`, '');
  const flying = inFlightBatches(v).length, built = v.built?.batch_execution;
  const why = !built ? 'Batch execution is not configured: batching is shadow only' : 'No batch is in flight';
  return `<div class="ln-modebar"><span class="ln-k">Batching</span><span class="seg ln-seg" role="group" aria-label="Batching mode">${segs}</span>${state}${mode.paused ? tagC(h, '‖ Paused', '') : ''}
    <span class="ln-spacer"></span>
    <button type="button" class="btn" data-act="ln-pause" data-paused="${!mode.paused}">${mode.paused ? 'Resume departures' : 'Pause after current batch'}</button>
    <button type="button" class="btn danger" data-act="ln-dissolve"${built && flying ? '' : ` disabled title="${h.esc(why)}"`}>Dissolve now</button>
    <button type="button" class="btn" data-act="ln-rearm"${c.state === 'tripped' ? '' : ' disabled title="Batching has not tripped"'}>Re-arm</button>
    <a class="ln-settings" href="#settings/lane">Settings</a></div>
    <p class="ln-explain${['tripped', 'stale'].includes(c.state) ? ' orange' : ''}">${h.esc(c.explanation || '')}${c.trip && !(c.explanation || '').includes(c.trip) ? ` · tripped on ${h.esc(c.trip)}` : ''}${mode.by ? ` · mode set by <span class="mono">${h.esc(mode.by)}</span> ${h.esc(h.fmtStamp(mode.at))}` : ''}</p>
    ${built ? '' : `<p class="ln-note">Shadow only: every request runs solo, once. ${h.esc(v.built?.why || '')}. Shadow batches are what Auto would have run, replayed on each request's real result.</p>`}
    ${v.error ? `<p class="ln-note orange">△ ${h.esc(v.error)}</p>` : ''}`;
}

function kpiRow(v, h) {
  const k = v.kpis || {};
  const tiles = [
    [one(k.runs_per_merged_pr), 'Heavy runs / landed PR', 'was about 4.3 · 7 days · SLO ≤ 1.5', ''],
    [one(k.batch_runs ? k.runs_per_passed_pr : k.shadow_runs_per_verdict), 'Runs / verdict', `${k.batch_runs ? 'batches' : 'shadow'} · 24 h · ${k.shadow_runs || 0} runs for ${k.shadow_solo || 0} · SLO ≤ 0.75`, ''],
    [minsW(k.verdict_p90), 'Request → verdict p90', '7 days', ''],
    [String(k.wasted_24h ?? '—'), 'Wasted seats, 24 h', `${k.wasted_24h || 0} of ${k.requests_24h || 0} requests · SLO < 10 %`, ''],
    [String(k.needs_you ?? 0), 'Needs you', k.needs_you ? 'see Now' : 'nothing waits on an operator', k.needs_you ? 'orange' : ''],
  ];
  return `<div class="ln-kpis">${tiles.map(([value, label, sub, tone]) => `<div class="ln-kpi" title="${h.esc(sub)}"><span class="mono ${tone}">${h.esc(value)}</span><span>${h.esc(label)}</span></div>`).join('')}</div>`;
}

function signals(v, h) {
  const i = v.inputs, st = v.settings || {};
  if (!i || !Object.keys(i).length) return `<section class="ln-sec"><h2 class="lbl">Signals against thresholds</h2><p class="dim">No evaluation yet: the batcher reads its inputs on its next tick.</p></section>`;
  const p50 = Math.max(60, i.lane_p50 || 0), rows = [];
  // tone: trouble (past a trip or stale mark) orange; engaging (past an engage mark) blue; otherwise grey.
  const add = (label, value, max, text, marks, tone) => rows.push(`<div class="ln-sig"><div class="ln-sig-h"><span>${h.esc(label)} <span class="mono dim">${h.esc(marks.map(m => m.word).filter(Boolean).join(' · '))}</span></span><span class="mono ${tone}">${h.esc(text)}</span></div>
    <span class="ln-track"><i class="${tone}" style="width:${clampPct((value || 0) / max * 100)}%"></i>${marks.map(m => `<b class="${m.cls}" style="left:${clampPct(m.at / max * 100)}%"></b>`).join('')}</span></div>`);
  const engage = st.engage_wait_factor * p50, quiet = st.disengage_wait_factor * p50;
  add('Requests, last hour', i.demand, Math.max(st.min_requests_per_hour * 2, i.demand || 0, 1), String(i.demand ?? '—'),
    [{at: st.min_requests_per_hour, cls: 'on', word: `on ${st.min_requests_per_hour}`}], (i.demand || 0) >= st.min_requests_per_hour ? 'blue' : '');
  add('Queue wait (slots)', i.queue_wait, Math.max(engage * 1.6, i.queue_wait || 0, 1), minsW(i.queue_wait),
    [{at: engage, cls: 'on', word: `on ${minsW(engage)}`}, {at: quiet, cls: 'off', word: `off ${minsW(quiet)}`}], i.queue_wait > engage ? 'blue' : '');
  add('p̂, failed share', i.p_hat, Math.max(st.trip_p * 1.25, i.p_hat || 0), `${num2(i.p_hat)} · n ${i.outcomes ?? 0}`,
    [{at: st.trip_p, cls: 'trip', word: `trip ${num2(st.trip_p)}`}], i.p_hat >= st.trip_p ? 'orange' : i.p_hat >= st.size_p_2 ? 'blue' : '');
  add('Flake rate, 7 d', i.flake_rate, Math.max(st.trip_flake * 1.25, i.flake_rate || 0), pct(i.flake_rate),
    [{at: st.trip_flake, cls: 'trip', word: `trip ${pct(st.trip_flake)}`}], i.flake_rate >= st.trip_flake ? 'orange' : '');
  add('Lane p50, 7 d', p50, Math.max(p50, 3600), minsW(p50), [], '');
  add('Input age', i.input_age, st.stale_minutes * 60 * 1.5, `${i.input_age ?? '—'} s`,
    [{at: st.stale_minutes * 60, cls: 'trip', word: `stale ${st.stale_minutes} min`}], i.input_age > st.stale_minutes * 60 ? 'orange' : '');
  return `<section class="ln-sec"><h2 class="lbl">Signals against thresholds</h2>${rows.join('')}
    <p class="ln-foot"><b class="ln-mk on"></b> engage mark · <b class="ln-mk off"></b> disengage mark · <b class="ln-mk trip"></b> trip or stale mark · the lane engages when a signal passes its engage mark${i.suspect_main ? ` · <span class="orange">suspect main: ${h.esc(i.suspect_main)}</span>` : ''}</p></section>`;
}

function runOf(h, r) {
  const jobs = h.snap?.()?.jobs?.running || [];
  return jobs.find(j => j.repo === r.repo && String(j.pr).replace('#', '') === String(r.pr) && (!r.run_id || j.run_id === r.run_id)) || null;
}
function batchesSec(v, h) {
  const rows = [];
  for (const r of (v.active || []).filter(r => r.state === 'running' && !r.batch_id)) {
    const j = runOf(h, r);
    const what = j ? `${j.name} on ${j.runner || j.host || 'a runner'}${j.p50 ? ` · ${Math.round(j.elapsed / 60)} of ${Math.round(j.p50 / 60)} min` : ''}` : r.run_index ? `run ${r.run_index}` : 'waiting for its run to start';
    rows.push(`<div class="ln-brow"><span class="mono">solo <a href="${h.esc(prHash(r.repo, r.pr))}">#${h.esc(r.pr)}</a></span>${tagC(h, 'Running', 'violet')}<span class="dim">${h.esc(what)}</span></div>`);
  }
  for (const b of liveBatches(v)) {
    const [tone, w] = NODE_TAG[b.state] || ['', String(b.state).toUpperCase()];
    const seats = (b.seats || b.prs.map(pr => ({pr}))).map((m, i, all) => `<div class="ln-seat mono">${i === all.length - 1 ? '└' : '├'} <a href="${h.esc(prHash(m.repo || b.repo, m.pr))}">#${h.esc(m.pr)}</a> ${h.esc(m.state || 'boarded')}</div>`).join('');
    rows.push(`<div class="ln-brow"><span class="mono">batch <a href="${h.esc(batchHash(b.id))}">b-${h.esc(b.id)}</a></span>${tagC(h, w, tone === 'coral' ? 'orange' : tone === 'green' ? 'blue' : tone === 'amber' ? 'orange' : b.state === 'running' ? 'violet' : 'blue')}<span class="dim">${h.esc(b.departed ? `departed ${clk(h, b.departed)}` : `${b.prs.length} PRs`)}</span></div><div class="ln-seats">${seats}</div>`);
  }
  const shadow = [...(v.shadow_open || []), ...((v.history?.batches || []).filter(b => !(v.shadow_open || []).some(o => o.id === b.id)))].slice(0, 8);
  const shadowRows = shadow.map(b => `<div class="ln-brow"><span class="mono">shadow <a href="${h.esc(batchHash(b.id))}">b-${h.esc(b.id)}</a></span>${tagC(h, b.settled ? 'Settled' : 'Waiting for results', b.settled ? '' : 'violet')}<span class="dim">${h.esc(`${b.members.length} PRs${b.settled ? ` · ${b.runs} runs, solo would be ${b.solo}` : ''}`)}</span></div>`).join('');
  const active = v.active || [], running = active.filter(r => r.state === 'running').length;
  return `<section class="ln-sec"><h2 class="lbl">Batches</h2>${rows.join('') || '<p class="dim ln-pad">Nothing departed: no solo run or batch is in flight.</p>'}
    ${shadow.length ? `<details class="ln-shadow"><summary>Shadow batches · ${shadow.length} collapsed</summary>${shadowRows}</details>` : ''}
    <h2 class="lbl ln-gap">In flight</h2><p class="ln-inflight">${running} heavy run${running === 1 ? '' : 's'} · ${active.length} request${active.length === 1 ? '' : 's'} active · ${inFlightBatches(v).length} batch${inFlightBatches(v).length === 1 ? '' : 'es'}${v.built?.batch_execution ? '' : ` · ${(v.shadow_open || []).length} shadow`}</p></section>`;
}

function queueSec(v, h) {
  const q = v.queue || [];
  const rows = q.map(r => `<tr><td class="mono"><a href="${h.esc(prHash(r.repo, r.pr))}">#${h.esc(r.pr)}</a>${linkedEffort(h, r.repo, r.pr)}</td>
    <td>${h.esc(r.title || '')}<div class="ln-meta mono">${h.esc(r.session || r.actor || '—')}</div></td><td>${tagC(h, requestWord(r), requestTone(r.state))}</td>
    <td class="mono">${h.esc(sha(r.head))}${r.attempts > 1 ? ` <span class="dim">· try ${h.esc(r.attempts)}</span>` : ''}</td><td class="mono">${h.esc(minsW(v.now - r.requested_at))}</td>
    <td>${h.esc(r.reason || '')}</td><td class="r"><button type="button" class="btn sm" data-act="ln-leave" data-repo="${h.esc(r.repo)}" data-pr="${h.esc(r.pr)}">Leave</button></td></tr>`).join('');
  return `<section class="ln-sec ln-wide"><div class="ln-sechead"><h2 class="lbl">Queue</h2><span class="mono dim">${q.length}</span></div>
    ${rows ? `<table class="ln-table"><thead><tr><th style="width:80px">PR</th><th>Title</th><th style="width:150px">State</th><th style="width:150px">Head</th><th style="width:80px">Age</th><th>Reason</th><th style="width:80px"></th></tr></thead><tbody>${rows}</tbody></table>`
      : '<p class="dim">Nothing is waiting. Sessions request with <code>ci-fleet lane request --pr N --head SHA</code>.</p>'}</section>`;
}

function chartSec(v, h) {
  const hours = v.last24h || [];
  if (!hours.length) return '';
  const max = Math.max(4, ...hours.map(x => x.requests + x.saved));
  const engaged = hours.reduce((a, x) => a + x.engaged, 0), total = hours.reduce((a, x) => a + x.requests, 0);
  const bars = hours.map(x => `<span class="ln-bc${x.engaged ? ' eng' : ''}" title="${h.esc(`${clk(h, x.hour)} · ${x.requests} requests · ${x.saved} shadow runs saved · engaged ${x.engaged} min`)}"><i style="height:${(x.saved / max * 100).toFixed(1)}%"></i><b style="height:${(x.requests / max * 100).toFixed(1)}%"></b></span>`).join('');
  const ticks = [0, 6, 12, 18].map(i => `<span>${h.esc(clk(h, hours[i]?.hour))}</span>`).join('') + `<span>${h.esc(clk(h, hours[hours.length - 1].hour + 3599))}</span>`;
  return `<section class="ln-sec ln-wide"><div class="ln-sechead"><h2 class="lbl">Last 24 h</h2><span class="dim">${total} requests · <i class="ln-sw req"></i> requests · <i class="ln-sw saved"></i> shadow runs saved · <i class="ln-sw eng"></i> engaged ${Math.round(engaged / 60)} h</span></div>
    <div class="ln-chart" role="img" aria-label="Requests per hour, shadow runs saved and engaged periods over 24 hours">${bars}</div><div class="ln-ticks mono">${ticks}</div></section>`;
}

const TRENDS = [['history', 'Runs per day'], ['sessions', 'Sessions churn'], ['flakes', 'Flakes'], ['controller', 'Batcher log']];
function trendBody(t, v, h) {
  if (t === 'sessions') {
    const rows = (v.sessions || []).map(r => `<tr><td class="mono">${h.esc(r.session)}</td><td>${h.esc(r.actor || '')}</td><td class="mono">${r.prs}</td><td class="mono">${r.requests}</td>
      <td class="mono ${r.attempts_per_pr > 2 ? 'orange' : ''}">${num2(r.attempts_per_pr)}</td><td class="mono ${r.stale >= 3 ? 'orange' : ''}">${r.stale}</td><td class="mono">${r.duplicates}</td><td class="mono">${num2(r.runs_per_passed_pr)}</td></tr>`).join('');
    return rows ? `<table class="ln-table"><thead><tr><th>Session</th><th>Account</th><th>PRs</th><th>Requests</th><th>Attempts / PR</th><th>Stale seats</th><th>Duplicates</th><th>Runs / passed PR</th></tr></thead><tbody>${rows}</tbody></table>
      <p class="ln-foot">7 days. Sessions with three or more stale seats in a day appear on Now. Nothing is throttled: the numbers are there to fix the habit.</p>` : '<p class="dim">No requests in the last 7 days.</p>';
  }
  if (t === 'flakes') {
    const rows = (v.flakes || []).map(f => `<tr><td class="mono"><a href="#jobs/failures">${h.esc(f.job)}</a></td><td class="mono">${f.count}</td><td class="mono">${h.esc(h.fmtStamp(f.last))}</td>
      <td class="mono">${f.prs.map(pr => `#${h.esc(pr)}`).join(' ')}</td><td>${f.eligible ? tagC(h, 'In ledger', 'orange') : `<span class="dim">below ${h.esc(v.settings?.ledger_flakes)}</span>`}</td></tr>`).join('');
    return rows ? `<table class="ln-table"><thead><tr><th>Failed job</th><th>Flakes</th><th>Last</th><th>PRs</th><th></th></tr></thead><tbody>${rows}</tbody></table>
      <p class="ln-foot">30 days · a head that failed and then passed unchanged. Each job links to its failures in Jobs › Failures.</p>` : '<p class="dim">No flakes recorded.</p>';
  }
  if (t === 'controller') {
    const tone = k => k.startsWith('TRIP') || k === 'STALE' ? 'orange' : k.startsWith('ENGAGE') ? 'blue' : k === 'MODE' || k === 'SETTINGS' ? 'violet' : '';
    const sig = x => Object.entries(x.signals || {}).filter(([, y]) => y !== null && y !== undefined).map(([k, y]) => `${k} ${typeof y === 'number' && !Number.isInteger(y) ? y.toFixed(2) : y}`).join(' · ');
    const rows = (v.controller_log || []).map(x => `<tr><td class="mono">${h.esc(h.fmtStamp(x.at))}</td><td>${tagC(h, x.kind, tone(x.kind))}</td><td>${h.esc(x.reason || '')}${x.actor ? ` <span class="dim">by ${h.esc(x.actor)}</span>` : ''}</td><td class="mono dim">${h.esc(sig(x))}</td></tr>`).join('');
    return rows ? `<table class="ln-table"><thead><tr><th style="width:200px">Time</th><th style="width:120px">Transition</th><th>Reason</th><th>Signals</th></tr></thead><tbody>${rows}</tbody></table>` : '<p class="dim">No transitions yet.</p>';
  }
  const days = (v.history?.days || []).slice().reverse();
  const rows = days.map(d => `<tr><td class="mono">${h.esc(new Date(d.day * 1000).toLocaleDateString([], {weekday: 'short', day: 'numeric', month: 'short'}))}</td><td class="mono">${d.runs}</td><td class="mono">${d.verdicts}</td><td class="mono">${d.passed}</td>
    <td class="mono">${d.verdicts ? num2(d.runs / d.verdicts) : '—'}</td><td class="mono">${d.shadow_solo ? `${d.shadow_runs} / ${d.shadow_solo}` : '—'}</td><td class="mono">${Math.round(d.engaged_minutes / 6) / 10} h</td></tr>`).join('');
  const shadow = (v.history?.batches || []).map(b => {
    const o = b.outcome ? (typeof b.outcome === 'string' ? JSON.parse(b.outcome) : b.outcome) : null;
    const saved = b.settled ? (b.solo || 0) - (b.runs || 0) : null;
    return `<tr><td class="mono"><a href="${h.esc(batchHash(b.id))}">b-${h.esc(b.id)}</a></td><td class="mono">${h.esc(h.fmtStamp(b.formed))}</td><td class="mono">${b.members.length}</td>
      <td>${o ? `${o.passed} passed${o.failed ? ` · ${o.failed} failed` : ''}${o.wasted ? ` · <span class="orange">${o.wasted} wasted</span>` : ''}` : tagC(h, 'Waiting', 'violet')}</td>
      <td class="mono">${b.settled ? b.runs : '—'}</td><td class="mono">${b.settled ? b.solo : '—'}</td><td class="mono">${saved === null ? '—' : saved}</td><td class="mono">${b.wall ? `${b.wall} rounds` : '—'}</td></tr>`;
  }).join('');
  return `<table class="ln-table"><thead><tr><th>Day</th><th>Heavy runs</th><th>Verdicts</th><th>Passed</th><th>Runs / verdict</th><th>Shadow runs / solo</th><th>Engaged</th></tr></thead><tbody>${rows}</tbody></table>
    <h2 class="lbl ln-gap">Shadow batches</h2>${shadow ? `<table class="ln-table"><thead><tr><th>Batch</th><th>Formed</th><th>Size</th><th>Outcome</th><th>Runs</th><th>Solo</th><th>Saved</th><th>Wall</th></tr></thead><tbody>${shadow}</tbody></table>` : '<p class="dim">No shadow batches yet.</p>'}`;
}
function trendsSec(route, v, h) {
  const t = TRENDS.some(([k]) => k === route.tab) ? route.tab : 'history';
  return `<section class="ln-sec ln-wide" id="ln-trends"><div class="ln-sechead"><nav class="seg" aria-label="Lane trends">${TRENDS.map(([k, label]) =>
    `<a href="#prs/lane/${k}"${k === t ? ' aria-current="page"' : ''}>${h.esc(label)}</a>`).join('')}</nav><a href="#prs/lane/controller">Batcher log</a></div>${trendBody(t, v, h)}</section>`;
}

function seg(h) {
  const w = word(h.lane.state.view);
  return `<nav class="seg" aria-label="PRs views"><a href="#prs">Open PRs</a><a href="#prs/lane" aria-current="page">Lane${w ? ` · ${h.esc(w)}` : ''}</a></nav>`;
}
function pageHead(v, h, crumb = '') {
  const line = v ? `<span class="mono">${h.esc(v.config?.workflow || '')}</span> merge lane` : '';
  return `${crumb}<header class="page-head pp-head"><div class="page-title"><h1>Lane</h1>${line ? `<span class="page-line">${line}</span>` : ''}</div>${seg(h)}</header>`;
}

function batchPage(route, v, h) {
  const id = String(route.id || '').replace(/^b-/i, '');
  const live = liveBatches(v).find(b => String(b.id) === id);
  const shadow = [...(v.shadow_open || []), ...(v.history?.batches || [])].find(b => String(b.id) === id);
  const crumb = `<div class="pp-crumb"><a href="#prs">PRs</a> / <a href="#prs/lane">Lane</a> / <span class="mono">b-${h.esc(id)}</span></div>`;
  if (live) {
    return `<div class="ln-page">${crumb}<div class="pp-prhead"><h1 class="mono">b-${h.esc(live.id)}</h1>${tagC(h, (NODE_TAG[live.state] || ['', live.state])[1], 'violet')}</div>
      <p class="pp-facts">departed ${h.esc(h.fmtStamp(live.departed))} · base <span class="mono">main@${h.esc(sha(live.base))}</span> · ${live.prs.length} PRs</p>
      <div class="ln-tree">${liveNode(live, h)}</div></div>`;
  }
  if (shadow) {
    const tree = shadow.tree ? `<div class="ln-tree">${treeNode(shadow.tree, Object.fromEntries(shadow.tree.prs.map(pr => [pr, stateFromTree(shadow.tree, pr)])), h, shadow.repo)}</div>` : '<p class="dim">The split tree appears when every member has its real verdict.</p>';
    return `<div class="ln-page">${crumb}<div class="pp-prhead"><h1 class="mono">shadow b-${h.esc(shadow.id)}</h1>${tagC(h, shadow.settled ? 'Settled' : 'Waiting for results', shadow.settled ? '' : 'violet')}</div>
      <p class="pp-facts">formed ${h.esc(h.fmtStamp(shadow.formed))} · ${shadow.members.length} PRs${shadow.settled ? ` · ${shadow.runs} runs, solo would be ${shadow.solo}` : ''}</p>${tree}</div>`;
  }
  return `<div class="ln-page">${crumb}<p class="pp-empty">Batch b-${h.esc(id)} is not among the recent batches.</p></div>`;
}

function page(route, h) {
  const s = h.lane.state, v = s.view;
  if (!v) return `<div class="ln-page">${pageHead(null, h)}<p class="dim pad">${s.error ? h.esc(`Lane data unavailable: ${s.error}`) : 'Loading…'}</p></div>`;
  if (route.id) return batchPage(route, v, h);
  return `<div class="ln-page">${pageHead(v, h)}${modeBand(v, h)}${s.error ? `<p class="ln-note orange">△ Refresh failed: ${h.esc(s.error)}. Showing the last data.</p>` : ''}
    ${kpiRow(v, h)}<div class="ln-cols">${signals(v, h)}${batchesSec(v, h)}</div>${queueSec(v, h)}${chartSec(v, h)}${trendsSec(route, v, h)}</div>`;
}

/* -------- the PR page's Lane panel (S6) -------- */
function prPanel(lane, h, pr) {
  const headRow = `<div class="pp-sechead"><h2 class="lbl">Lane</h2><a href="#prs/lane">Open Lane</a></div>`;
  if (!lane) return `<section class="pp-sec ln-pr">${headRow}<p class="dim">Loading the lane request…</p></section>`;
  const st = lane.state;
  const queued = h.lane.state.view && [...(h.lane.state.view.queue || []), ...(h.lane.state.view.active || [])].find(r => r.repo === lane.repo && String(r.pr) === String(lane.pr));
  const active = ['requested', 'running', 'queued', 'boarded'].includes(st);
  if (st === 'none') {
    return `<section class="pp-sec ln-pr">${headRow}<p>${tagC(h, 'Not requested')} <span class="dim">a session requests it when the PR is ready</span></p>
      <details class="ln-cli"><summary>Command line</summary><code>ci-fleet lane request --pr ${h.esc(lane.pr)} --head &lt;sha&gt;</code></details></section>`;
  }
  const timeline = (lane.events || []).slice().sort((a, b) => a.at - b.at).map(e => {
    const g = e.kind === 'failed' || e.kind === 'stale' || e.kind === 'lost' ? '<span class="g-stuck">◆</span>' : '<span class="g-ok">✓</span>';
    return `<li><span class="mono dim">${h.esc(clk(h, e.at))}</span>${g}<span>${h.esc(eventText(e))}</span></li>`;
  }).join('') + (active ? `<li><span class="mono dim">–</span><span class="dr"></span><span>Verdict: not yet</span></li>` : '');
  const times = [lane.requested_at ? `requested ${clk(h, lane.requested_at)}` : '', lane.started_at ? `departed ${clk(h, lane.started_at)}` : '', lane.finished_at ? `finished ${clk(h, lane.finished_at)}` : ''].filter(Boolean).join(' · ');
  // A runner with a drain requested finishes the lane job first: say so where the lane is shown.
  const snap = h.snap?.();
  const notes = [];
  for (const run of pr?.runs || []) for (const j of run.jobs || []) {
    const r = j.status === 'running' && (snap?.runners || []).find(x => x.name === j.runner);
    if (r && (r.draining || r.pause)) notes.push(`<p class="ln-prnote"><span class="dr"></span> ${h.esc(`${r.name} has a drain requested; it finishes this job first.`)}</p>`);
  }
  const failed = st === 'failed' ? `<p class="ln-prnote">${tagC(h, 'Failed', 'orange')} ${lane.run_index ? `run ${h.esc(lane.run_index)} · ` : ''}${h.esc((lane.failed_jobs || []).join(', ') || 'see the run')}. Fix it, then <code>ci-fleet lane rerun-failed --pr ${h.esc(lane.pr)} --head ${h.esc(sha(lane.head))}…</code>: passed tests and crates are adopted, only the rest reruns.</p>` : '';
  const leave = active || queued ? `<div class="ln-pract"><button type="button" class="btn danger" data-act="ln-leave" data-repo="${h.esc(lane.repo)}" data-pr="${h.esc(lane.pr)}">Leave lane</button><span class="dim">opens a review; the PR runs on its own</span></div>` : '';
  const cli = active ? `ci-fleet lane wait --pr ${lane.pr} --head ${sha(lane.head)}…` : `ci-fleet lane request --pr ${lane.pr} --head <sha>`;
  return `<section class="pp-sec ln-pr">${headRow}<p class="ln-prstate">${tagC(h, queued ? requestWord(queued) : STATE_WORD[st] || String(st).toUpperCase(), requestTone(st))} <span class="dim">${h.esc(times)}${lane.attempt > 1 ? ` · attempt ${h.esc(lane.attempt)}` : ''}</span></p>
    ${timeline ? `<ul class="ln-tl">${timeline}</ul>` : ''}${notes.join('')}${failed}${leave}
    <details class="ln-cli"><summary>Command line</summary><p class="mono dim">${h.esc(lane.line || '')}</p><code>${h.esc(cli)}</code></details></section>`;
}

/* -------- Settings › Lane (rendered by the Settings page) -------- */
function settingsPanel(h) {
  const s = h.lane.state, v = s.view;
  if (!v) return `<p class="dim pad">${s.error ? h.esc(`Lane data unavailable: ${s.error}`) : 'Loading…'}</p>`;
  const current = v.settings || {}, draft = C.draft || current, changed = changedSettings(v);
  const field = ([name, label]) => {
    const dirty = name in changed ? ' dirty' : '';
    return typeof current[name] === 'boolean'
      ? `<label class="ln-field${dirty}"><span>${h.esc(label)}</span><input type="checkbox" id="lane-set-${name}" data-ln-setting="${name}"${draft[name] ? ' checked' : ''}></label>`
      : `<label class="ln-field${dirty}"><span>${h.esc(label)}</span><input type="number" step="any" id="lane-set-${name}" data-ln-setting="${name}" value="${h.esc(draft[name])}"></label>`;
  };
  const groups = SETTING_GROUPS.map(([title, fields]) => `<section class="ln-sec"><h2 class="lbl">${h.esc(title)}</h2>${fields.map(field).join('')}</section>`).join('');
  const p = C.preview;
  const n = Object.keys(changed).length;
  return `<div class="ln-settings-grid">${groups}</div>
    ${C.previewing ? '<p class="dim">Replaying the last 7 days…</p>' : p ? (p.error ? `<p class="ln-note orange">△ ${h.esc(p.error)}</p>` : `<p class="ln-note">${h.esc(replayText(p))}</p>`) : ''}
    <div class="page-actions"><button type="button" class="btn" data-act="ln-preview"${n ? '' : ' disabled'}>Preview against the last 7 days</button>
    <button type="button" class="btn primary" data-act="ln-save"${n ? '' : ' disabled'}>Save…</button><button type="button" class="btn" data-act="ln-discard"${n ? '' : ' disabled'}>Discard changes</button></div>
    <p class="ln-foot">Save opens a review with the diff and the 7-day replay; it is journalled in the batcher log. The replay reuses p̂ as it was measured, so a new evidence_hours shows only on live data.</p>`;
}

function onRoute() { /* app.js polls /api/lane on every Lane route. */ }

window.CIFleetLane = {parse, create, page, onRoute,
  console: {word, requestWord, eventText, prPanel, settings: settingsPanel, act, input}};
})();
