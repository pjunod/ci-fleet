'use strict';
/* Releases destination: the mobile apps' test builds (docs/OPERATIONS.md; styles in page-releases.css).
 * Page-module contract: see page-journal.js.
 *
 * #releases lists every app; #releases/<app> is one app: what waits for a build, what went into each
 * build, who has it, and the controls. A build under way is on both: how far it is, its step, its jobs
 * (their pages under #jobs) and its run on the forge. Everything shown comes from GET /api/releases, which app.js
 * keeps in h.state.releases on every page (the sidebar counts it); the three writes are
 * POST /api/releases/request, /cancel and /pause, each through the shared review sheet. */
(() => {
const NAMES = {ios: 'iPhone, iPad', tvos: 'Apple TV', android: 'Android'};
const COLUMNS = [['ios', 'iPhone and iPad'], ['tvos', 'Apple TV'], ['android', 'Android']];
const BUILDS_SHOWN = 6;
const TESTERS = {external: 'with testers', review: 'waiting for Apple', approved: 'approved by Apple', submitting: 'being sent to Apple',
  not_checked: 'uploaded; testers not checked', play_internal: 'Play internal'};
const TESTERS_LONG = {external: 'Internal and external testers', review: 'Internal testers; Apple is reviewing it for external testers',
  approved: 'Approved by Apple, going to external testers', submitting: 'Internal testers; being sent to Apple for external testers',
  not_checked: 'Uploaded. Apple has not been asked about this build yet.', play_internal: 'Play internal testers'};
const list = v => Array.isArray(v) ? v : [];
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
const named = ps => ps.map(p => NAMES[p] || p).join(', ');
const G = {warn: '<span class="g g-orange" aria-hidden="true">△</span>', ok: '<span class="g g-blue" aria-hidden="true">✓</span>',
  bad: '<span class="g g-orange" aria-hidden="true">◆</span>', none: '<span class="g g-grey" aria-hidden="true">○</span>',
  on: '<span class="g g-blue" aria-hidden="true">●</span>'};
const V = {all: ''};  // the app whose whole build list is open

const clock = t => new Date(t * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
function when(t, now) {
  if (!t) return '—';
  const d = new Date(t * 1000), today = new Date(now * 1000), days = Math.round((new Date(today.toDateString()) - new Date(d.toDateString())) / 86400000);
  const word = {'0': 'today', '1': 'yesterday', '-1': 'tomorrow'}[days] || d.toLocaleDateString([], {month: 'short', day: 'numeric'});
  return `${word} ${clock(t)}`;
}
const upper = s => s.charAt(0).toUpperCase() + s.slice(1);
const ago = (h, t, now) => h.dur(Math.max(0, now - t));
const version = p => p.build ? `${p.version} (${p.build})` : '';

function signing(h, d) {
  const s = d.signing, now = d.generated;
  if (s.state === 'never') return {glyph: G.none, word: 'Signing Mac not connected', free: false};
  if (s.state === 'silent') return {glyph: G.none, word: `Signing Mac silent for ${ago(h, s.seen_at, now)}`, free: false};
  const busy = list(s.lane).find(r => r.state === 'running');
  return {glyph: G.on, word: 'Signing Mac online', busy, doing: busy ? `building ${busy.name}` : 'building nothing', free: !busy,
    doingHtml: busy ? `building <a href="#releases/${h.esc(busy.app)}">${h.esc(busy.name)}</a>` : 'building nothing'};
}

/* Built before, and nobody knows what was merged since. A failed platform can be this too. */
const unsure = p => !!p.build && !p.waiting && (p.known === false || p.state === 'unknown');
/* What a build of this app would be: which platforms, whether it repeats an unchanged one, or why it cannot start. */
function plan(app, only) {
  const chosen = app.platforms.filter(p => only ? only.includes(p.id) : p.waiting || !p.build);
  const unchanged = chosen.filter(p => p.build && !p.waiting);
  return {platforms: chosen, rebuild: unchanged.length > 0, unknown: unchanged.some(unsure)};
}

/* ---------------------------------------------------------------- overview */
function cell(h, app, id) {
  const p = app.platforms.find(x => x.id === id);
  if (!p) return '<td class="re-none">No app</td>';
  const word = p.state === 'waiting' ? `${G.warn} <b class="re-o">${plural(p.waiting, 'change')} waiting</b>`
    : p.state === 'failed' ? `${G.bad} <b class="re-o">Build failed</b>`
    : p.state === 'current' ? `${G.ok} <b class="re-b">Up to date</b>` : `${G.none} <b>Unknown</b>`;
  return `<td><div>${word}</div><div class="mono re-ver">${h.esc(version(p) || 'no upload record')}</div>${p.testers ? `<div class="re-dim">${h.esc(TESTERS[p.testers] || '')}</div>` : ''}</td>`;
}
const PAUSED = {paused: 'Automatic builds paused', pausing: 'Pausing automatic builds'};
function progress(app, now) {
  const q = app.request;
  if (q && !(q.state === 'confirming' && app.building)) return q.state === 'queued' ? `Build requested by ${q.actor}` : q.state === 'running' ? `Building since ${clock(q.state_at)}` : 'Run finished, waiting for the upload record';
  return app.building ? `Building since ${clock(app.building.started || app.building.created || now)}`
    : ['waiting', 'blocked'].includes(app.build?.status) ? 'Build queued' : '';
}
/* The build under way (app.build). A job that ran has a page here; one still queued has only the forge's. */
const jobLink = (h, j, word) => j.task_id ? `<a href="#jobs/task/${h.esc(j.task_id)}">${h.esc(word)}</a>`
  : j.url ? `<a href="${h.esc(j.url)}" target="_blank" rel="noopener">${h.esc(word)}</a>` : h.esc(word);
const runLink = (h, b) => b.url ? `<a href="${h.esc(b.url)}" target="_blank" rel="noopener">Run ${h.esc(b.number ?? b.id)} on the forge</a>` : '';
const stepNow = b => list(b.jobs).flatMap(j => j.status === 'running' ? list(j.steps) : []).filter(s => s.seconds === null).pop();
/* How far a running build is, against how long the last ones that uploaded something took. */
function bar(h, b, now) {
  if (b.status !== 'running' || !b.started) return '';
  const took = Math.max(0, now - b.started), whole = b.typical;
  if (!whole) return `<div class="re-dim">${h.esc(h.dur(took))} so far</div>`;
  const over = took > whole;
  return `<div class="re-bar" aria-hidden="true"><i${over ? ' class="over"' : ''} style="width:${Math.min(100, took / whole * 100).toFixed(1)}%"></i></div>
    <div class="re-dim">${h.esc(h.dur(took))} so far, usually ${h.esc(h.dur(whole))}${over ? '' : `. Done about ${h.esc(clock(b.started + whole))}`}</div>`;
}
/* Why a build that was asked for has not started. */
const held = (d, app, b) => {
  if (b.status && !['waiting', 'blocked'].includes(b.status)) return '';
  if (d.signing.state !== 'online') return 'Waiting for the signing Mac to come back';
  const first = list(d.signing.lane).find(r => r.state === 'running' && r.app !== app.id);
  return first ? `Starts after ${first.name}` : 'Waiting for the signing Mac to take it';
};
function next(h, app, d) {
  const busy = progress(app, d.generated), b = app.build;
  if (busy) {
    const step = b && stepNow(b), wait = b && held(d, app, b), jobs = b ? list(b.jobs).filter(j => j.task_id) : [];
    const links = [`<a href="#releases/${h.esc(app.id)}">Progress</a>`, jobs.length === 1 ? jobLink(h, jobs[0], 'Job') : '', b ? runLink(h, b) : ''].filter(Boolean);
    return `<span class="dr" aria-hidden="true"></span> ${h.esc(busy)}${b ? bar(h, b, d.generated) : ''}${step ? `<div class="re-dim">${h.esc(step.name)}</div>` : wait ? `<div class="re-dim">${h.esc(wait)}</div>` : ''}<div class="re-links">${links.join('')}</div>`;
  }
  if (app.failure) return `<button type="button" class="btn primary" data-act="releases-build" data-app="${h.esc(app.id)}" data-platforms="${h.esc(app.failure.platforms.join(' '))}">Review retry</button>`;
  if (!plan(app).platforms.length || !app.buildable && !app.platforms.some(p => p.waiting)) return !app.platforms.some(p => p.build) ? 'Needs connecting'
    : app.platforms.some(unsure) ? `Not known${app.next_at ? `<div class="re-dim">${h.esc(PAUSED[app.pauses.automatic?.state] || `Next check ${when(app.next_at, d.generated)}`)}</div>` : ''}` : 'Nothing to build';
  const at = PAUSED[app.pauses.automatic?.state] || (app.next_at ? upper(when(app.next_at, d.generated)) : '');
  const act = app.buildable ? `<button type="button" class="btn primary" data-act="releases-build" data-app="${h.esc(app.id)}">Review build</button>`
    : `<span class="re-dim">${h.esc(app.blocked)}</span>`;
  return `${at ? `<div>${h.esc(at)}</div>` : ''}${act}`;
}
function overview(h, d) {
  const s = signing(h, d), c = d.counts;
  const line = `${s.glyph} <b class="re-b">${h.esc(s.word)}</b>${s.doing ? ` <span>${s.doingHtml}</span>` : ''}${d.signing.seen_at ? ` <span>upload records read ${h.esc(ago(h, d.signing.seen_at, d.generated))} ago</span>` : ''}`;
  const stat = (n, glyph, tone, word) => `<div class="re-stat"><strong class="mono">${n}</strong><span class="${tone}">${glyph} ${word}</span></div>`;
  return `<div class="re-page">${h.shell.header({dest: 'releases', sub: '', title: 'Releases', line})}
  <div class="re-stats">
    ${stat(c.waiting, c.waiting ? G.warn : G.ok, c.waiting ? 're-o' : 're-b', c.waiting === 1 ? 'app with changes waiting' : 'apps with changes waiting')}
    ${stat(c.current, G.ok, 're-b', c.current === 1 ? 'app up to date' : 'apps up to date')}
    ${stat(c.failed, c.failed ? G.bad : G.ok, c.failed ? 're-o' : 're-b', c.failed === 1 ? 'app with a failed build' : 'failed builds')}
    ${stat(c.unknown, G.none, '', c.unknown === 1 ? 'app not reporting' : 'apps not reporting')}
  </div>
  <div class="re-scroll"><table class="re-table"><thead><tr><th>App</th>${COLUMNS.map(([, w]) => `<th>${w}</th>`).join('')}<th>Next build</th></tr></thead>
  <tbody>${d.apps.map(app => `<tr><td><a class="re-app" href="#releases/${h.esc(app.id)}">${h.esc(app.name)}</a><div class="re-dim">${h.esc(app.cadence)}</div>${app.error ? `<div class="re-o">${h.esc(app.error)}</div>` : ''}</td>${COLUMNS.map(([id]) => cell(h, app, id)).join('')}<td>${next(h, app, d)}</td></tr>`).join('')}</tbody></table></div></div>`;
}

/* ---------------------------------------------------------------- one app */
const pr = (h, c) => c.pr ? (c.url ? `<a class="mono" href="${h.esc(c.url)}" target="_blank" rel="noopener">#${h.esc(c.pr)}</a>` : `<span class="mono">#${h.esc(c.pr)}</span>`) : `<span class="mono">${h.esc(c.sha.slice(0, 7))}</span>`;
const reach = (app, ps) => ps.length === app.platforms.length && ps.length > 1 ? 'All platforms' : named(ps);
function buildRow(h, app, b, now) {
  const ps = app.platforms.map(p => p.id).filter(p => p in b.platforms);
  const since = [...new Set(ps.map(p => b.platforms[p]).filter(Boolean))];
  const n = b.change_count ?? b.changes.length;
  const touched = app.platforms.map(p => p.id).filter(p => b.touched ? b.touched.includes(p) : b.changes.some(c => c.platforms.includes(p)));
  const said = !since.length ? '<p class="re-dim">First build on record here</p>'
    : !n ? `<p class="re-o">${G.warn} <b>No app change since the build before it</b></p>`
    : `<p class="re-dim">${plural(n, 'change')}${touched.length < ps.length ? `, ${h.esc(named(touched))} only` : since.length === 1 ? ` since ${since[0]}` : ''}</p>`;
  return `<li class="re-build"><div class="re-row"><span><b class="mono">${b.build}</b> ${h.esc(named(ps))}</span><span class="re-dim">${h.esc(when(b.at, now))}</span></div>${said}${n ? `<ul>${b.changes.map(c => `<li>${h.esc(c.title)} ${pr(h, c)}</li>`).join('')}</ul>` : ''}</li>`;
}
const JOB = {running: 'running', waiting: 'queued', blocked: 'waiting for another job', success: 'done', failure: 'failed', cancelled: 'cancelled', skipped: 'skipped'};
const jobGlyph = s => s === 'running' ? '<span class="dr" aria-hidden="true"></span>' : s === 'success' ? G.ok : s === 'failure' ? G.bad : G.none;
function underWay(h, d, app, busy) {
  const b = app.build, now = d.generated;
  if (!b || !busy) return '';
  const q = app.request && app.request.run_id === b.id ? app.request : null; // not a later run beside one that awaits its record
  const wait = held(d, app, b);
  const about = [q ? `Asked for by ${h.esc(q.actor)}` : b.event === 'workflow_dispatch' ? 'Started by hand' : 'Automatic', q ? h.esc(named(q.platforms)) : '', runLink(h, b)].filter(Boolean).join(' · ');
  const job = j => {
    const steps = list(j.steps);
    return `<li><div class="re-row"><span>${jobGlyph(j.status)} <b>${jobLink(h, j, j.name || `job ${j.id}`)}</b></span><span class="re-dim">${h.esc(JOB[j.status] || j.status || '')}</span></div>${steps.length ? `<ol class="re-steps">${steps.map(s => `<li${s.seconds === null ? ' aria-current="step"' : ''}><span>${s.seconds === null ? '<span class="dr" aria-hidden="true"></span>' : G.ok} ${h.esc(s.name)}</span><span class="re-dim">${s.seconds === null ? `${h.esc(ago(h, s.at, now))} so far` : h.esc(h.dur(s.seconds))}</span></li>`).join('')}</ol>` : ''}</li>`;
  };
  const jobs = list(b.jobs);
  return `<section class="re-live" aria-label="Build under way"><h2><span class="dr" aria-hidden="true"></span> ${h.esc(busy)}</h2><p class="re-dim">${about}</p>${bar(h, b, now)}${wait ? `<p>${h.esc(wait)}.</p>` : ''}
    ${jobs.length ? `<ul class="re-jobs">${jobs.map(job).join('')}</ul>` : `<p class="re-dim">${b.id ? 'Its jobs have not been read yet.' : 'Looking for its run on the forge.'}</p>`}</section>`;
}
function detail(h, d, app) {
  const now = d.generated, w = list(app.waiting), s = signing(h, d), busy = progress(app, now);
  const reported = app.platforms.some(p => p.build);
  const count = app.waiting_count ?? w.length, current = app.platforms.every(p => p.build && !p.waiting && !unsure(p)), some = plan(app).platforms.length > 0;
  const line = count ? `${plural(count, 'change')} ${count === 1 ? 'is' : 'are'} merged but not in any build. The oldest has waited ${h.esc(ago(h, app.oldest_at ?? now, now))}.`
    : current ? 'Every merged change is in a build.' : reported ? `Not every platform is known. Last read ${app.read_at ? h.esc(ago(h, app.read_at, now)) + ' ago' : 'never'}.` : 'No upload record yet, so what is waiting is unknown.';
  const auto = app.pauses.automatic, ext = app.pauses.external;
  const nextWord = PAUSED[auto?.state]?.toLowerCase() || (app.next_at ? `next automatic build ${clock(app.next_at)}` : '');
  const waiting = w.length ? `<ul class="re-list">${w.map(c => `<li class="re-change"><span>${pr(h, c)}</span><div><b>${h.esc(c.title)}</b><p class="re-dim">${h.esc(reach(app, c.platforms))} · merged ${h.esc(when(c.at, now))}</p></div></li>`).join('')}</ul>` : `<p class="re-empty">${current ? 'Nothing is waiting.' : reported ? 'Not known for every platform.' : 'Unknown until the first upload is recorded.'}</p>`;
  const all = V.all === app.id, builds = list(app.builds);
  const history = builds.length ? `<ul class="re-list">${(all ? builds : builds.slice(0, BUILDS_SHOWN)).map(b => buildRow(h, app, b, now)).join('')}</ul>` : '<p class="re-empty">No upload record.</p>';
  const fact = (k, v) => `<dt>${k}</dt><dd>${v}</dd>`;
  const who = app.platforms.map(p => fact(h.esc(NAMES[p.id]), p.build ? `<b class="mono">${p.build}</b><p class="re-dim">${h.esc(TESTERS_LONG[p.testers] || '')}</p>` : '<span class="re-dim">No upload record</span>')).join('');
  const f = app.failure;
  const failed = f ? `<section class="re-failed"><h2>${G.bad} ${h.esc(named(f.platforms))} did not go out</h2><p>${h.esc(upper(when(f.at, now)))}. ${f.platforms.length < app.platforms.length ? 'Only this has to go again.' : 'Nothing from this run is recorded as uploaded.'}</p>${f.line ? `<pre class="mono">${h.esc(f.line)}</pre>` : ''}
    <div class="re-btns">${busy ? '' : `<button type="button" class="btn primary" data-act="releases-build" data-app="${h.esc(app.id)}" data-platforms="${h.esc(f.platforms.join(' '))}">Review retry</button>`}${f.url ? `<a class="btn re-link" href="${h.esc(f.url)}" target="_blank" rel="noopener">Open log</a>` : ''}</div></section>` : '';
  const q = app.request, last = app.last_request;
  const pause = (kind, off, on) => app.pauses[kind] ? `<button type="button" class="btn" data-act="releases-pause" data-app="${h.esc(app.id)}" data-kind="${kind}">${['paused', 'pausing'].includes(app.pauses[kind].state) ? on : off}</button>` : '';
  const said = busy ? `<span class="dr" aria-hidden="true"></span> ${h.esc(busy)}` : !app.buildable ? h.esc(app.blocked || 'This app cannot be built from here.')
    : some ? `${count && app.next_at && !PAUSED[auto?.state] ? `Skips the wait until ${h.esc(clock(app.next_at))}. ` : ''}You review what goes out first.` : current ? 'Nothing has changed, so a build would be identical.' : 'It is not known whether anything has changed since the last build.';
  const start = busy || !app.buildable ? '' : some ? `<button type="button" class="btn primary" data-act="releases-build" data-app="${h.esc(app.id)}">Review build</button>`
    : app.can_rebuild ? `<button type="button" class="btn" data-act="releases-build" data-app="${h.esc(app.id)}" data-platforms="${app.platforms.map(p => p.id).join(' ')}">Build anyway</button>` : '';
  const stop = q?.state === 'queued' ? `<button type="button" class="btn" data-act="releases-cancel" data-app="${h.esc(app.id)}" data-id="${q.id}">Cancel request</button>` : '';
  const ended = !q && last && ['expired', 'unconfirmed', 'cancelled'].includes(last.state) ? `<p class="re-dim">Last request, ${h.esc(when(last.state_at, now))}: ${h.esc(last.state)}. ${h.esc(last.detail)}</p>` : '';
  const applied = [['automatic', auto, 'Automatic builds'], ['external', ext, 'Sending to external testers']].filter(([, p]) => p && p.state !== 'on')
    .map(([, p, word]) => `<p class="re-o">${h.esc(word)}: ${h.esc({paused: 'paused', pausing: 'pausing, waiting for the signing Mac', resuming: 'resuming, waiting for the signing Mac'}[p.state])}${p.actor ? ` by ${h.esc(p.actor)}` : ''}${p.reason ? `. ${h.esc(p.reason)}` : ''}</p>`).join('');
  const m = app.main, tests = !m ? `${G.none} Not read yet` : m.state === 'success' ? `${G.ok} <b class="re-b">Passing</b>` : m.state === 'failure' ? `${G.bad} <b class="re-o">Failing</b><p class="re-dim">${h.esc(m.failing.join(', '))}</p>`
    : m.state === 'pending' ? `${G.none} Still running` : `${G.none} None recorded for this commit`;
  const sec = (title, right, body) => `<section class="re-sec"><div class="re-sechead"><h2 class="lbl">${title}</h2><span class="re-dim">${right}</span></div>${body}</section>`;
  return `<div class="re-page"><a class="re-back" href="#releases">Releases</a>${h.shell.header({dest: 'releases', sub: '', title: app.name, line})}${app.error ? `<p class="re-o re-error">${h.esc(app.error)}${app.read_at ? ` Upload records were last read ${h.esc(ago(h, app.read_at, now))} ago.` : ''}</p>` : ''}${underWay(h, d, app, busy)}${failed}
  <div class="re-split"><div>
    ${sec('Waiting for a build', h.esc(nextWord), waiting)}
    ${sec('Builds and what went in', builds.length > BUILDS_SHOWN ? `<button type="button" class="re-text" data-act="releases-all" data-app="${h.esc(app.id)}">${all ? 'newest only' : 'all builds'}</button>` : '', history)}
  </div><div>
    ${sec('Who has it', d.testers.checked && ext ? `checked with Apple ${h.esc(ago(h, d.testers.checked, now))} ago` : '', `<dl class="re-facts">${who}</dl>`)}
    ${sec('Build now', '', `<p>${said}</p>${ended}${applied}<div class="re-btns">${start}${stop}${pause('automatic', 'Pause automatic builds', 'Resume automatic builds')}${pause('external', 'Pause external testers', 'Resume external testers')}</div>`)}
    ${app.buildable ? sec('Before you build', '', `<dl class="re-facts">${fact('Tests on main', tests)}${fact('Signing Mac', `${s.glyph} <b>${h.esc(d.signing.state === 'online' ? s.busy ? `Online, ${s.doing}` : 'Online, free' : s.word)}</b>`)}</dl>`) : ''}
  </div></div></div>`;
}

/* ---------------------------------------------------------------- the review sheets */
async function send(h, path, body, token, done) {
  const r = await h.post('/api/releases/' + path, body, token);
  await h.pollReleases();
  return r.ok ? {ok: true, message: done} : {ok: false, message: r.data?.error || `HTTP ${r.status}`, refused: r.status === 409 || r.status === 403};
}
function reviewBuild(h, d, app, only) {
  const {platforms, rebuild, unknown} = plan(app, only), s = signing(h, d), silent = d.signing.state !== 'online', now = d.generated;
  const rows = platforms.map(p => [NAMES[p.id], p.build ? p.waiting ? `${plural(p.waiting, 'change')} since ${p.build}` : unsure(p) ? `Not known since ${p.build}` : `No change since ${p.build}` : 'First recorded build']);
  const ext = app.pauses.external, apple = platforms.some(p => p.id !== 'android'), play = platforms.some(p => p.id === 'android');
  const goes = [apple && 'TestFlight', play && 'Play internal testers'].filter(Boolean).join(' and ')
    + (apple && ext ? ['paused', 'pausing'].includes(ext.state) ? '; sending to external testers is paused' : ', then external TestFlight testers automatically' : '');
  const lead = unknown ? `It is not known whether anything has changed, so a new build may be identical.${app.can_rebuild ? ' To build without knowing, give a reason.' : ''}`
    : rebuild ? 'A new build would be identical. Testers would be told to update for nothing. To replace a broken build, give a reason.'
    : silent ? 'Your request can wait for the signing Mac. If it is not back within 2 hours, the request expires and nothing is built.' : '';
  h.sheet({title: `Build ${app.name} now`, desc: lead,
    facts: [...rows, ['From', `main at ${(app.main?.sha || app.head || 'its newest commit').slice(0, 10)}`], ['Goes to', goes],
      ['Wait', silent ? s.word : s.busy ? `The signing Mac is ${s.doing}. Yours starts after it.` : 'The signing Mac is free. Starts within a minute.'], ['Signed as', '']],
    note: 'Shows as requested until the upload is recorded. The Journal records who asked.',
    blocked: app.main?.state === 'failure' ? `Tests on main are failing: ${app.main.failing.slice(0, 3).join(', ')}.` : rebuild && !app.can_rebuild ? `${app.name} cannot be rebuilt unchanged.` : '',
    reasonRequired: rebuild, confirm: silent ? 'Wait for it' : rebuild ? 'Build anyway' : `Build ${plural(platforms.length, 'platform')}`,
    run: (reason, token) => send(h, 'request', {app: app.id, platforms: platforms.map(p => p.id), rebuild, reason, session: h.coordination?.state?.session || '', wait: silent}, token, 'requested')});
}
const find = (h, el) => list(h.state.releases?.apps).find(a => a.id === el.dataset.app);

window.CIFleetPages = window.CIFleetPages || {};
window.CIFleetPages.releases = {
  render(route, h) {
    const d = h.state.releases;
    const head = line => h.shell.header({dest: 'releases', sub: '', title: 'Releases', line});
    if (!d) return head(h.state.releasesError ? `Releases could not be read: ${h.esc(h.state.releasesError)}` : 'Reading…');
    if (!d.configured) return head('No apps are set up on this collector yet.');
    if (!route.id) return overview(h, d);
    const app = d.apps.find(a => a.id === route.id);
    return app ? detail(h, d, app) : `${head('')}<p>No app called ${h.esc(route.id)}. <a href="#releases">All apps</a></p>`;
  },
  act: {
    'releases-build': (el, h) => { const app = find(h, el); if (app) reviewBuild(h, h.state.releases, app, el.dataset.platforms?.split(' ')); },
    'releases-cancel': (el, h) => { const app = find(h, el); if (app) h.sheet({title: `Cancel the ${app.name} build request`, desc: 'It has not started, so nothing has been built.', note: false, confirm: 'Cancel request',
      run: (reason, token) => send(h, 'cancel', {id: Number(el.dataset.id), reason}, token, 'cancelled')}); },
    'releases-pause': (el, h) => {
      const app = find(h, el), kind = el.dataset.kind; if (!app) return;
      const resume = ['paused', 'pausing'].includes(app.pauses[kind].state), what = kind === 'automatic' ? 'automatic builds' : 'sending to external testers';
      h.sheet({title: `${resume ? 'Resume' : 'Pause'} ${what} for ${app.name}`,
        desc: resume ? 'What waited goes out on the next normal run.' : kind === 'automatic' ? 'Nothing is built on its own until you resume. You can still build from here.' : 'New builds still reach internal testers. A build Apple is already reviewing is not withdrawn.',
        note: 'Applies once the signing Mac confirms it, usually within a minute.', confirm: resume ? 'Resume' : 'Pause',
        run: (reason, token) => send(h, 'pause', {app: app.id, kind, paused: !resume, reason}, token, resume ? 'resuming' : 'pausing')});
    },
    'releases-all': (el, h) => { V.all = V.all === el.dataset.app ? '' : el.dataset.app; h.renderRoute(); },
  },
};
})();
