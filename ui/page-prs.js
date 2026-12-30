'use strict';
/* PRs destination (docs/web/DESIGN.md; renderings S5,S6,S9 in docs/web/renderings/png; styles in page-<dest>.css).
 *
 * Page-module contract (see app.js renderRoute):
 *   window.CIFleetPages.prs = {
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
 * Open PRs (S5): one table row per PR with its verdict, one sentence on where it is,
 * the stage strip and its lane state. PR page (S6): verdict band, merge gates, jobs per
 * workflow (job table, stages, timing), checks counted toward merge (paged), recent
 * runs; right column the PR's Lane panel (ui/lane.js) and its Journal. Lane (S9) is
 * drawn by window.CIFleetLane.page (ui/lane.js). */
(() => {
const P = window.CIFleetPRs;
const L = () => window.CIFleetLane;
const enc = encodeURIComponent;
const CHECK_PAGE = 24;
const ui = {group: '', text: '', checkPage: 0, panels: new Map(), prKey: '', actions: null, actionsAt: 0, repo: undefined};

/* ---------------------------- small pieces ---------------------------- */
const prHref = (repo, n) => `#prs/${String(repo).split('/').map(enc).join('/')}/${enc(n)}`;
const repoHref = repo => repo ? '#prs/' + String(repo).split('/').map(enc).join('/') : '#prs';
const short = repo => String(repo || '').split('/').pop();
const mins = s => `${Math.max(1, Math.round(Number(s) / 60))} min`;
function age(s) {
  if (!Number.isFinite(s) || s < 0) return '—';
  if (s < 90 * 60) return mins(s);
  if (s < 48 * 3600) return `${Math.round(s / 3600)} h`;
  return `${Math.round(s / 86400)} d`;
}
const clock = (h, t) => Number.isFinite(t) ? String(h.fmtClock(t)).slice(0, 5) : '—';
/* A glyph, always beside a word (DESIGN.md §5). */
const GLYPH = {ok: '<span class="g-ok" aria-hidden="true">✓</span>', run: '<span class="dr" aria-hidden="true"></span>',
  stuck: '<span class="g-stuck" aria-hidden="true">◆</span>', fail: '<span class="g-fail" aria-hidden="true">×</span>',
  todo: '<span class="g-todo" aria-hidden="true">○</span>', skip: '<span class="g-skip" aria-hidden="true">–</span>',
  warn: '<span class="g-stuck" aria-hidden="true">△</span>'};
const tag = (h, text, tone = '') => `<span class="chip pp-tag ${tone}">${h.esc(text)}</span>`;

/* The snapshot's live entry for a PR job: waiting (age, class) or running (elapsed, p50, runner). */
function liveIndex(snap) {
  const by = new Map();
  const jobs = (snap && snap.jobs) || {};
  for (const [kind, list] of [['waiting', jobs.waiting], ['running', jobs.running], ['blocked', jobs.blocked]])
    for (const j of list || []) by.set(`${j.repo}|${j.job_id}`, {...j, kind});
  return repo => job => by.get(`${repo}|${job.job_id}`) || null;
}

function runnerOf(snap, name) {
  return (snap?.runners || []).find(r => r.name === name || String(r.id) === String(name)) || null;
}
function runnerChips(h, snap, name) {
  if (!name) return '';
  const r = runnerOf(snap, name), host = r?.alias || '';
  const runner = host ? `<a class="echip mono" href="#fleet/host/${enc(host)}/runner/${enc(r.name)}">${h.esc(name)}</a>` : `<span class="mono">${h.esc(name)}</span>`;
  return host ? `${runner} · ${h.chip('host', host)}` : runner;
}

/* The effort chip, once per row (S5): linked efforts only; the PR page also says when it is unlinked. */
function effortChip(h, pr, always = false) {
  if (!pr) return '';
  const linked = (pr.efforts || []).length > 0;
  if (!linked && !always && (!pr.effort_state || pr.effort_state === 'unlinked')) return '';
  return `<span class="pp-effort">${h.effortForPr(pr.repo, pr.number)}</span>`;
}

function laneEntry(h, repo, n) {
  const v = h.lane.state.view;
  if (!v) return null;
  return [...(v.queue || []), ...(v.active || [])].find(r => r.repo === repo && String(r.pr) === String(n)) || null;
}
function laneTag(h, r) {
  if (!r) return '<span class="dim">–</span>';
  const word = L().console.requestWord(r);
  return tag(h, word, r.state === 'boarded' ? 'blue' : ['stale', 'lost', 'conflicts', 'failed'].includes(r.state) ? 'orange' : 'violet');
}

function cells(h, pr, live, size = '') {
  const jobs = (pr.runs || []).flatMap(r => (r.jobs || []).map(j => ({j, r}))).sort((a, b) => (a.j.stage || 0) - (b.j.stage || 0));
  return `<span class="pp-strip ${size}">${jobs.map(({j, r}) => {
    const k = P.cellKind(j, live(j)), word = {ok: 'passed', run: 'running', stuck: 'stuck', fail: 'failed', todo: 'not started', skip: 'skipped'}[k];
    const link = P.jobLink(j, r, h.repoUrl(pr.repo));
    const inner = k === 'stuck' ? '◆' : k === 'fail' ? '×' : k === 'skip' ? '–' : '';
    const attrs = `class="sc ${k}" title="${h.esc(`${j.name} — ${word}`)}"`;
    return link ? `<a ${attrs} href="${h.esc(link.href)}"${link.external ? ' target="_blank" rel="noopener noreferrer"' : ''}>${inner}<span class="sr">${h.esc(`${j.name} ${word}`)}</span></a>`
      : `<span ${attrs}>${inner}<span class="sr">${h.esc(`${j.name} ${word}`)}</span></span>`;
  }).join('')}</span>`;
}

function where(h, pr, live) {
  const parts = P.whereItIs(pr, live);
  if (!parts.length) return h.esc(pr.summary || (P.mergeGo(pr) ? 'every merge gate passed' : ''));
  return parts.map(p => `<span class="mono">${h.esc(p.name)}</span> ${h.esc(p.text)}`).join('; ');
}

function seg(h, active) {
  const word = L().console.word(h.lane.state.view);
  return `<nav class="seg" aria-label="PRs views"><a href="#prs"${active === 'open' ? ' aria-current="page"' : ''}>Open PRs</a><a href="#prs/lane"${active === 'lane' ? ' aria-current="page"' : ''}>Lane${word ? ` · ${h.esc(word)}` : ''}</a></nav>`;
}
function head(h, title, line, active) {
  return `<header class="page-head pp-head"><div class="page-title"><h1>${h.esc(title)}</h1>${line ? `<span class="page-line">${line}</span>` : ''}</div>${seg(h, active)}</header>`;
}

function effortLine(h, snap) {
  const c = snap.effort_connection;
  if (!c) return '';
  const words = {connecting: 'Connecting to Effort…', disconnected: 'Effort disconnected · click an effort ID to copy it',
    unavailable: 'Effort unreachable · click an effort ID to copy it', unauthorized: 'Effort key or network access refused · click an effort ID to copy it'};
  const text = h.state.error ? words.unavailable : words[c.state] || 'Effort connected';
  return `<span title="${h.esc(c.last_success ? `Last successful Effort sync ${h.fmtStamp(c.last_success)}` : '')}">${h.esc(text)}</span>`;
}

/* ---------------------------- Open PRs (S5) ---------------------------- */
function renderList(route, h) {
  const snap = h.snap();
  if (!snap) return head(h, 'PRs', '', 'open') + '<p class="dim pad">Loading…</p>';
  const all = snap.prs || [], selected = route.repo || '';
  const watched = (snap.forge?.repos || []).filter(r => r.watched !== false);
  const repos = [...new Set([...watched.map(r => r.name), ...all.map(p => p.repo)])].sort();
  const unavailable = watched.filter(r => r.pulls_error || /(?:^|; )pulls:/.test(r.error || ''));
  const loading = watched.filter(r => r.pulls_loaded === false && !unavailable.includes(r));
  const inRepo = all.filter(p => !selected || p.repo === selected);
  const count = g => inRepo.filter(p => P.listGroup(p) === g).length;
  const attention = count('attention');
  const repoChips = [['', 'All', all.length], ...repos.map(r => [r, r, all.filter(p => p.repo === r).length])].map(([repo, label, n]) => {
    const bad = unavailable.some(r => r.name === repo), wait = loading.some(r => r.name === repo);
    return `<a class="pp-chip" href="${repoHref(repo)}"${repo === selected ? ' aria-current="page"' : ''}>${h.esc(label)} <span class="mono">${bad || wait ? '—' : n}</span>${bad ? '<span class="sr"> · PR list unavailable</span>' : wait ? '<span class="sr"> · loading</span>' : ''}</a>`;
  }).join('');
  const groupChips = P.LIST_GROUPS.filter(([g]) => count(g) || ui.group === g).map(([g, label]) =>
    `<button type="button" class="pp-chip" data-act="pp-group" data-v="${g}" aria-pressed="${ui.group === g}">${h.esc(label)} <span class="mono">${count(g)}</span></button>`).join('');
  const rank = {attention: 0, running: 1, waiting: 2, ready: 3};
  const rows = inRepo.filter(p => p.group in {attention: 1, ci: 1, ready: 1} && (!ui.group || P.listGroup(p) === ui.group) && P.matchesPr(p, ui.text))
    .sort((a, b) => (rank[P.listGroup(a)] ?? 9) - (rank[P.listGroup(b)] ?? 9) || (a.created_ts || Infinity) - (b.created_ts || Infinity) || a.number - b.number);
  const liveFor = liveIndex(snap), home = snap.forge?.repo;
  const body = rows.map(pr => {
    const v = P.verdictOf(pr), live = liveFor(pr.repo);
    const name = pr.repo === home ? `#${h.esc(pr.number)}` : `${h.esc(short(pr.repo))}<br>#${h.esc(pr.number)}`;
    return `<tr data-key="pr-${h.esc(pr.repo)}-${h.esc(pr.number)}"><td class="mono"><a href="${h.esc(prHref(pr.repo, pr.number))}">${name}</a></td>
      <td><a class="pp-title" href="${h.esc(prHref(pr.repo, pr.number))}">${h.esc(pr.title)}</a><div class="pp-owner">${h.esc(pr.owner || pr.author || '—')}${pr.draft ? ' · draft' : ''} ${effortChip(h, pr)}</div></td>
      <td>${tag(h, v.word, v.tone)}</td><td class="pp-where">${where(h, pr, live)}</td>
      <td>${cells(h, pr, live)}</td><td>${laneTag(h, laneEntry(h, pr.repo, pr.number))}</td>
      <td class="mono pp-age">${h.esc(age(snap.generated - pr.created_ts))}</td></tr>`;
  }).join('');
  const failures = unavailable.filter(r => !selected || r.name === selected);
  const retained = (snap.cachedPrRepos || []).filter(r => !selected || r === selected);
  const empty = failures.length ? 'No pull requests available in this view.' : loading.some(r => !selected || r.name === selected)
    ? 'Loading pull requests from Forgejo…' : inRepo.length ? 'No open PRs match the filters.' : 'No open pull requests in this view.';
  const line = `<span class="mono">${inRepo.length}</span> open · <span class="mono${attention ? ' orange' : ''}">${attention}</span> need attention${retained.length ? ` · showing last known PRs for ${h.esc(retained.join(', '))}` : ''}`;
  return `<div class="pp-page">${head(h, 'PRs', line, 'open')}
    ${failures.length ? `<p class="pp-warn" role="status">${GLYPH.warn} PR refresh incomplete for ${h.esc(failures.map(r => r.name).join(', '))}.</p>` : ''}
    <div class="pp-filters"><nav class="pp-chips" aria-label="Repositories">${repoChips}</nav><span class="pp-rule" aria-hidden="true"></span>
      <div class="pp-chips" role="group" aria-label="Where it is">${groupChips}</div>
      <label class="sr" for="pp-filter">Search PRs, titles, owners</label><input id="pp-filter" type="search" value="${h.esc(ui.text)}" placeholder="Search PRs, titles, owners" autocomplete="off" spellcheck="false" maxlength="256"></div>
    ${rows.length ? `<table class="pp-table"><thead><tr><th style="width:84px">PR</th><th style="width:210px">Title / owner</th><th style="width:80px">Verdict</th><th>Where it is</th><th style="width:124px">Stages</th><th style="width:124px">Lane</th><th style="width:60px">Open for</th></tr></thead><tbody>${body}</tbody></table>`
      : `<p class="pp-empty">${h.esc(empty)}</p>`}
    <footer class="pp-legend"><span class="lbl">Stages</span><span><i class="sc ok"></i>passed</span><span><i class="sc run"></i>running</span><span><i class="sc stuck">◆</i>stuck</span><span><i class="sc fail">×</i>failed</span><span><i class="sc todo"></i>not started</span>
      <span class="pp-legend-r">${effortLine(h, snap)}${effortLine(h, snap) ? ' · ' : ''}Hover a cell for the job name. Details and timing are on each PR page.</span></footer></div>`;
}

/* ---------------------------- PR page (S6) ---------------------------- */
function prFromState(h) {
  const R = h.state.pr, snap = h.snap();
  if (!R || !snap) return {R, listed: null, pr: null};
  const listed = (snap.prs || []).find(p => (R.repo.includes('/') ? p.repo === R.repo : short(p.repo) === R.repo) && String(p.number) === String(R.number)) || null;
  const d = R.data?.pr;
  const pr = d && listed && d.repo === listed.repo && String(d.number) === String(listed.number) && d.sha === listed.sha ? d : null;
  return {R, listed, pr};
}

function gatesSection(h, pr) {
  const c = pr.checks || {}, a = pr.approvals || {};
  const pending = (c.required || []).filter(x => x.state === 'pending').length, failed = (c.required || []).filter(x => x.state === 'failed').map(x => x.context);
  const frac = c.total ? (c.passed || 0) / c.total : 0;
  const checkNote = c.green ? `${GLYPH.ok} ${c.total ? 'every required check passed' : 'none required'}`
    : failed.length ? `${GLYPH.fail} failed: ${h.esc(failed.join(', '))}` : pending ? `${pending} running or waiting` : h.esc(c.source || '');
  const review = !Number.isFinite(a.required) ? ['unknown', `${GLYPH.todo} not read yet`]
    : a.required === 0 ? ['none required', `${GLYPH.ok} branch protection asks for none`]
    : [`${a.given ?? '—'} of ${a.required}`, a.given >= a.required ? `${GLYPH.ok} approved` : `${GLYPH.todo} waiting on review`];
  const conflict = pr.conflict === false ? ['none', `${GLYPH.ok} merges cleanly into ${h.esc(pr.base_ref)}`]
    : pr.conflict === true ? ['conflict', `${GLYPH.stuck} update the branch from ${h.esc(pr.base_ref)}`]
    : ['unknown', `${GLYPH.todo} ${pr.draft ? 'not known while a draft (WIP:)' : 'Forgejo is rechecking after the last push'}`];
  const rows = [
    ['Required checks', c.total ? `${c.passed || 0} of ${c.total}` : '—', `${c.total ? `<span class="pp-bar"><i style="width:${Math.round(frac * 100)}%"></i></span>` : ''}${checkNote}`],
    ['Reviews', review[0], review[1]],
    ['Conflicts', conflict[0], conflict[1]],
  ];
  if (pr.draft !== false) rows.push(['Draft', pr.draft ? 'draft' : 'unknown', pr.draft ? `${GLYPH.stuck} the title starts with WIP:; Forgejo refuses the merge` : `${GLYPH.todo} not read yet`]);
  return `<section class="pp-sec"><h2 class="lbl">Merge gates</h2><table class="pp-gates"><tbody>${rows.map(([k, v, n]) =>
    `<tr><td>${h.esc(k)}</td><td class="mono">${h.esc(v)}</td><td>${n}</td></tr>`).join('')}</tbody></table></section>`;
}

function jobState(h, snap, job, live, now) {
  const k = P.cellKind(job, live), l = live || {};
  const runner = runnerChips(h, snap, job.runner || l.runner);
  if (k === 'run') {
    const elapsed = Number.isFinite(job.started) ? now - job.started : l.elapsed, p50 = job.p50 || l.p50;
    const bar = Number.isFinite(elapsed) && p50 ? `<div class="pp-prog mono">${h.esc(`${Math.round(elapsed / 60)} of ${Math.round(p50 / 60)} min`)} <span class="pp-bar sm"><i style="width:${Math.min(100, Math.round(elapsed / p50 * 100))}%"></i></span></div>` : '';
    return [`running${runner ? ' on ' + runner : ''}${bar}`, Number.isFinite(elapsed) ? mins(elapsed) : '—'];
  }
  if (k === 'ok') return [`ok${runner ? ' on ' + runner : ''}`, Number.isFinite(job.started) && Number.isFinite(job.stopped) ? mins(job.stopped - job.started) : '—'];
  if (k === 'fail') return [`${job.status === 'cancelled' ? 'cancelled' : 'failed'}${runner ? ' on ' + runner : ''}`, Number.isFinite(job.started) && Number.isFinite(job.stopped) ? mins(job.stopped - job.started) : '—'];
  if (k === 'skip') return ['skipped', '—'];
  const waited = Number.isFinite(l.waited) ? l.waited : Number.isFinite(job.wait_from) ? now - job.wait_from : null;
  if (job.status === 'waiting') return [`waiting${waited !== null ? ' ' + mins(waited) : ''}${job.reason || l.reason ? ` · ${h.esc(job.reason || l.reason)}` : ''}`, waited !== null ? mins(waited) : '—'];
  return [`not started${(job.needs || []).length ? ' · needs an earlier stage' : ''}`, '—'];
}

function jobsTable(h, snap, pr, run, live, now) {
  const jobs = [...(run.jobs || [])].sort((a, b) => (a.stage || 0) - (b.stage || 0));
  return `<table class="pp-jobs"><thead><tr><th>Job</th><th class="pp-g"></th><th>State</th><th style="width:96px">Time</th></tr></thead><tbody>${jobs.map(j => {
    const lj = live(j), k = P.cellKind(j, lj), [state, time] = jobState(h, snap, j, lj, now);
    const link = P.jobLink(j, run, h.repoUrl(pr.repo));
    const name = link ? `<a class="mono" href="${h.esc(link.href)}"${link.external ? ' target="_blank" rel="noopener noreferrer"' : ''}>${h.esc(j.name)}</a>` : `<span class="mono">${h.esc(j.name)}</span>`;
    return `<tr><td>${name}</td><td class="pp-g">${GLYPH[k]}</td><td>${state}</td><td class="mono">${h.esc(time)}</td></tr>`;
  }).join('')}</tbody></table>`;
}

function stagesView(h, pr, run, live) {
  const cols = P.stripColumns(run);
  return `<div class="pp-stages">${cols.map((col, i) => `<div class="pp-stage"><span class="lbl">Stage ${i + 1}</span>${col.map(c => {
    const k = P.cellKind(c.job, live(c.job)), link = P.jobLink(c.job, run, h.repoUrl(pr.repo));
    const inner = `${GLYPH[k]} <span class="mono">${h.esc(c.name)}</span>`;
    return link ? `<a class="pp-node" href="${h.esc(link.href)}"${link.external ? ' target="_blank" rel="noopener noreferrer"' : ''}>${inner}</a>` : `<span class="pp-node">${inner}</span>`;
  }).join('')}</div>`).join('<span class="pp-chev" aria-hidden="true">›</span>')}</div>`;
}

function timingView(h, run, now) {
  const jobs = run.jobs || [];
  const nums = v => v.filter(Number.isFinite);
  const t0 = Math.min(...nums([run.started, ...jobs.map(j => j.ready), ...jobs.map(j => j.wait_from), ...jobs.map(j => j.started)]));
  if (!Number.isFinite(t0)) return '<p class="dim">No job of this run has started yet.</p>';
  const t1 = Math.max(now, ...nums(jobs.map(j => j.est_end)), ...nums(jobs.map(j => j.stopped))) + 1;
  const x = t => ((t - t0) / (t1 - t0) * 100).toFixed(2);
  const seg = (a, b, cls) => Number.isFinite(a) && Number.isFinite(b) && b > a ? `<i class="${cls}" style="left:${x(a)}%;width:${Math.max(0.4, (b - a) / (t1 - t0) * 100).toFixed(2)}%"></i>` : '';
  const rows = jobs.map(j => {
    const k = P.kindOf(j.status), end = Number.isFinite(j.stopped) ? j.stopped : k === 'run' ? now : null;
    const from = j.waiting_observed ?? j.wait_from ?? j.ready;
    const bars = seg(from, Number.isFinite(j.started) ? j.started : k === 'wait' ? now : null, 'w') + seg(j.started, end, k)
      + (['run', 'wait', 'todo'].includes(k) ? seg(Math.max(now, Number.isFinite(j.started) ? j.started : now), j.est_end, 'proj') : '');
    return `<div class="pp-trow"><span class="mono">${h.esc(j.name)}</span><span class="pp-track"><b style="left:${x(now)}%"></b>${bars}</span><span class="mono dim">${h.esc(Number.isFinite(j.started) ? mins((end || now) - j.started) : '—')}</span></div>`;
  }).join('');
  return `<div class="pp-timing">${rows}<div class="pp-trow"><span></span><span class="pp-ticks mono"><span>${h.esc(clock(h, t0))}</span><span>${h.esc(clock(h, t1))}</span></span><span></span></div>
    <p class="pp-legend sm"><span><i class="tw"></i>waiting</span><span><i class="tok"></i>passed</span><span><i class="trun"></i>running</span><span><i class="tfail"></i>failed</span><span><i class="tproj"></i>projected (p50)</span></p></div>`;
}

function jobsSection(h, snap, pr, now) {
  const live = liveIndex(snap)(pr.repo);
  const runs = pr.runs || [];
  if (!runs.length) return `<section class="pp-sec"><h2 class="lbl">Jobs</h2><p class="dim">No workflow ran on the head commit yet.</p></section>`;
  const blocks = runs.map((run, i) => {
    const done = (run.jobs || []).every(j => ['success', 'skipped'].includes(j.status));
    const view = ui.panels.get(String(run.run_id)) || (done ? 'summary' : 'jobs');
    const tabs = ['jobs', 'stages', 'timing'].map(v => `<button type="button" class="pp-mini" data-act="pp-panel" data-run="${h.esc(run.run_id)}" data-view="${v}" aria-pressed="${view === v}">${{jobs: 'Jobs', stages: 'Stages', timing: 'Timing'}[v]}</button>`).join('');
    const meta = `workflow <span class="mono">${h.esc(run.workflow || '')}</span> · run <span class="mono">${h.esc(run.index ?? run.run_id)}</span>`;
    if (view === 'summary') {
      const n = (run.jobs || []).length;
      return `<p class="pp-runsum">${meta}: ${GLYPH.ok} ${n} of ${n} jobs passed. <span class="pp-minis">${tabs}</span></p>`;
    }
    const body = view === 'stages' ? stagesView(h, pr, run, live) : view === 'timing' ? timingView(h, run, now) : jobsTable(h, snap, pr, run, live, now);
    return `<div class="pp-run${i ? ' next' : ''}"><div class="pp-runhead"><span class="pp-minis">${tabs}</span><span class="dim">${meta}</span></div>
      <div class="pp-runstrip">${cells(h, {...pr, runs: [run]}, live, 'lg')}</div>${body}</div>`;
  }).join('');
  return `<section class="pp-sec"><h2 class="lbl">Jobs</h2>${blocks}</section>`;
}

function checksSection(h, pr) {
  const checks = pr.checks?.required || [];
  if (!checks.length) return '';
  const order = {failed: 0, passed: 1};
  const sorted = [...checks].sort((a, b) => (order[a.state] ?? 2) - (order[b.state] ?? 2));
  const pages = Math.ceil(sorted.length / CHECK_PAGE), page = Math.min(ui.checkPage, pages - 1);
  const glyph = s => s === 'passed' ? GLYPH.ok : s === 'failed' ? GLYPH.fail : GLYPH.run;
  const pager = pages > 1 ? `<div class="pp-pager"><button type="button" class="btn sm" data-act="pp-checks" data-page="${page - 1}"${page ? '' : ' disabled'}>Previous</button><span class="dim">Page ${page + 1} of ${pages}</span><button type="button" class="btn sm" data-act="pp-checks" data-page="${page + 1}"${page + 1 < pages ? '' : ' disabled'}>Next</button></div>` : '';
  return `<section class="pp-sec"><h2 class="lbl">Checks counted toward merge <span class="dim mono">${checks.length}</span></h2>
    <p class="pp-note">${h.esc(pr.checks.source === 'branch protection' ? `${pr.base_ref} requires these contexts.` : `Branch protection gives no required checks (${pr.checks.source}), so every job on the head commit counts.`)}</p>
    <ul class="pp-checks">${sorted.slice(page * CHECK_PAGE, (page + 1) * CHECK_PAGE).map(c => `<li title="${h.esc(c.state || 'unknown')}">${glyph(c.state)} <span class="mono">${h.esc(c.context)}</span></li>`).join('')}</ul>${pager}</section>`;
}

function runsSection(h, pr, hist, now) {
  if (!hist) return '';
  const heads = new Set((pr?.runs || []).map(r => r.run_id));
  const result = r => {
    const st = (r.jobs || []).map(j => j.status);
    return !st.length ? ['todo', 'unknown'] : st.includes('failure') ? ['fail', 'failed'] : st.includes('cancelled') ? ['skip', 'cancelled']
      : st.every(x => ['success', 'skipped'].includes(x)) ? ['ok', 'ok'] : ['run', 'running'];
  };
  const today = new Date(now * 1000).toDateString();
  const when = t => !Number.isFinite(t) ? '—' : new Date(t * 1000).toDateString() === today ? clock(h, t) : `${new Date(t * 1000).toLocaleDateString([], {weekday: 'short'})} ${clock(h, t)}`;
  const rows = hist.map(r => {
    const [g, word] = result(r), running = g === 'run';
    return `<tr><td>${GLYPH[g]} ${h.esc(word)}</td><td class="mono">${h.esc(r.run_index)}${heads.has(r.run_id) ? ' <span class="chip pp-tag">head</span>' : ''}</td><td class="mono">${h.esc(r.workflow || '')}</td>
      <td class="mono">${Number.isFinite(r.started) ? h.esc(mins((Number.isFinite(r.stopped) ? r.stopped : now) - r.started)) : '—'}</td>
      <td class="mono dim">${running ? `started ${h.esc(when(r.started))}` : `ended ${h.esc(when(r.stopped))}`}</td></tr>`;
  }).join('');
  return `<section class="pp-sec"><h2 class="lbl">Recent workflow runs</h2>${rows ? `<table class="pp-runs"><thead><tr><th>Result</th><th>Run</th><th>Workflow</th><th>Took</th><th>When</th></tr></thead><tbody>${rows}</tbody></table>
    <p class="pp-note">Up to 12 runs recorded by the collector, newest first; “head” marks runs on the current head commit.</p>` : '<p class="dim">No runs of this PR recorded yet.</p>'}</section>`;
}

/* The PR's journal: its lane events and the actions taken on its runs and the runners running it. */
function journalSection(h, pr, lane) {
  const runners = new Set((pr.runs || []).flatMap(r => (r.jobs || []).map(j => j.runner)).filter(Boolean));
  const runs = new Set((pr.runs || []).map(r => String(r.run_id)));
  const rows = [];
  for (const a of ui.actions || []) {
    const target = String(a.target?.target ?? '');
    if (!(runners.has(target) || runs.has(target))) continue;
    const verified = a.verification?.level === 'verified';
    rows.push({at: a.created_at, html: `${verified ? GLYPH.ok : GLYPH.run} ${h.esc(`${a.action.replace(/_/g, ' ')} ${target}`)} ${verified ? '' : 'requested'} <a class="mono" href="#journal/action/${enc(a.action_id)}">a-${h.esc(String(a.action_id).slice(0, 6))}</a>`});
  }
  for (const e of lane?.events || []) rows.push({at: e.at, html: h.esc(L().console.eventText(e))});
  if (Number.isFinite(pr.created_ts)) rows.push({at: pr.created_ts, html: `Opened by ${h.esc(pr.author || '—')}`});
  rows.sort((a, b) => b.at - a.at);
  return `<section class="pp-sec"><div class="pp-sechead"><h2 class="lbl">Journal · this PR</h2><a href="#journal">Open</a></div>
    <ul class="pp-journal">${rows.slice(0, 12).map(r => `<li><span class="mono dim">${h.esc(clock(h, r.at))}</span><span>${r.html}</span></li>`).join('') || '<li class="dim">Nothing recorded yet.</li>'}</ul></section>`;
}

function statusText(pr) {
  return `${pr.repo} #${pr.number} (${pr.head_ref} @ ${String(pr.sha).slice(0, 7)}): ${P.verdictOf(pr).word} — ${pr.summary}` +
    `${Number.isFinite(pr.eta) ? ` · checks green in ${P.etaText(pr.eta)}` : ''} · ${P.countsText(pr)}`;
}

// Run numbers are per repository, so a cancel always names it (repos.js).
const runOf = (pr, run) => ({repo: pr.repo, run_index: run.index ?? run.run_id});
function cancelSheet(h, pr, run) {
  const name = window.CIFleetRepos.runName(runOf(pr, run));
  const jobs = (run.jobs || []).filter(j => ['running', 'waiting', 'blocked'].includes(j.status));
  h.sheet({title: `${window.CIFleetRepos.cancelLabel(runOf(pr, run))}?`, confirm: window.CIFleetRepos.cancelLabel(runOf(pr, run)),
    desc: `Cancels the whole Forgejo ${name} of PR #${pr.number} (${run.workflow || 'workflow'}), every job in it: Forgejo cannot cancel a single job. Finished jobs keep their results; nothing is re-run.`,
    get facts() { return [['Target', `${pr.repo} · ${name} · ${run.workflow || ''}`], ['Now', `${jobs.length} job${jobs.length === 1 ? '' : 's'} not finished: ${jobs.map(j => j.name).join(', ') || 'none'}`],
      ['After', 'the run reads cancelled; the PR needs a new push or a re-run to get its checks'], ['Path', '/api/control cancel_run via the forge'],
      ['Signed as', h.state.who ? `${h.state.who.login} · human` : 'sign in to continue']]; },
    action: 'cancel_run', target: run.run_id, repo: pr.repo});
}

function renderPr(route, h) {
  const snap = h.snap();
  if (!snap) return '<p class="dim pad">Loading…</p>';
  const {R, listed, pr} = prFromState(h);
  const crumb = `<div class="pp-crumb"><a href="#prs">PRs</a> / <a class="mono" href="${h.esc(repoHref(R?.repo))}">${h.esc(R?.repo || '')}</a> <span class="mono">#${h.esc(R?.number || '')}</span></div>`;
  if (!R) return crumb;
  if (!pr) {
    if (listed) return `<div class="pp-page">${crumb}<p class="dim pad">${R.error ? h.esc(`Could not load ${R.repo} #${R.number}: ${R.error}`) : 'Loading PR…'}</p></div>`;
    const hist = R.data?.history;
    return `<div class="pp-page">${crumb}<p class="pp-empty">${h.esc(`${R.repo} #${R.number} is not an open PR in the watched repositories.`)}</p>
      ${R.data?.effort ? `<p>${effortChip(h, {...R.data.effort, repo: R.repo, number: R.number}, true)}</p>` : ''}
      <div class="pp-cols"><div>${hist ? runsSection(h, null, hist, snap.generated) : ''}</div><div>${R.data?.lane ? L().console.prPanel(R.data.lane, h, {repo: R.repo, number: R.number}) : ''}</div></div></div>`;
  }
  const now = snap.generated, retained = snap.cachedPrRepos?.includes(pr.repo);
  const band = P.verdictBand(pr);
  const cancels = (retained ? [] : pr.runs || []).filter(r => ['running', 'waiting', 'blocked'].includes(r.status)).map(r =>
    `<button type="button" class="btn danger" data-act="pp-cancel" data-run="${h.esc(r.run_id)}">${h.esc(window.CIFleetRepos.cancelLabel(runOf(pr, r)))}</button>`).join('');
  const forge = h.repoUrl(pr.repo);
  const facts = [`<span class="mono">${h.esc(pr.head_ref)} → ${h.esc(pr.base_ref)}</span>`, `<span class="mono">${h.esc(String(pr.sha).slice(0, 7))}</span>`,
    h.esc(pr.owner && pr.owner !== pr.author ? `${pr.owner} · by ${pr.author}` : pr.author || pr.owner || '—'), `open ${h.esc(age(now - pr.created_ts))}`].join(' · ');
  return `<div class="pp-page pp-prpage">${crumb}
    <div class="pp-prhead"><h1><span class="mono">#${h.esc(pr.number)}</span> ${h.esc(pr.title)}</h1>${pr.draft ? tag(h, 'draft') : ''}${effortChip(h, pr, true)}</div>
    <p class="pp-facts">${facts}</p>
    <div class="pp-band"><p>${GLYPH[band.glyph]} <b>${h.esc(band.lead)}</b> ${h.esc(band.rest)}</p><div class="page-actions">
      ${forge ? `<a class="btn" href="${h.esc(`${forge}/pulls/${enc(pr.number)}`)}" target="_blank" rel="noopener noreferrer">Open in Forgejo</a>` : '<button type="button" class="btn" disabled title="The collector does not publish the Forgejo repository URL.">Open in Forgejo</button>'}
      <button type="button" class="btn" data-act="pp-copy">Copy status</button>${cancels}</div></div>
    ${retained ? '<p class="pp-note" role="status">Showing the last retrieved PR while Forgejo refreshes.</p>' : ''}${R.error ? `<p class="pp-warn" role="status">${GLYPH.warn} PR detail refresh failed: ${h.esc(R.error)}. Showing the last retrieved details.</p>` : ''}
    <div class="pp-cols"><div>${gatesSection(h, pr)}${jobsSection(h, snap, pr, now)}${checksSection(h, pr)}${runsSection(h, pr, R.data?.history, now)}</div>
      <aside>${L().console.prPanel(R.data?.lane, h, pr)}${journalSection(h, pr, R.data?.lane)}</aside></div></div>`;
}

/* ---------------------------- module ---------------------------- */
async function loadActions(h) {
  if (Date.now() - ui.actionsAt < 15000) return;
  ui.actionsAt = Date.now();
  try { ui.actions = (await h.getJSON('/api/actions?limit=100')).actions || []; } catch { /* the journal section shows lane events only */ }
  h.renderRoute();
}

window.CIFleetPages.prs = {
  render(route, h) {
    if (route.sub === 'lane') return L().page(route, h);
    if (route.name === 'pr') {
      const key = route.id || '';
      if (ui.prKey !== key) { ui.prKey = key; ui.checkPage = 0; ui.panels.clear(); }
      loadActions(h);
      return renderPr(route, h);
    }
    return renderList(route, h);
  },
  onRoute(route, h) {
    if (route.dest !== 'prs') return;
    if (route.sub === 'lane') L().onRoute?.(route, h);
    // /api/lane (the Lane column, the PR page, the segment label) is polled by app.js for all of PRs.
    if (route.name === 'prs' && ui.repo !== route.repo) { ui.repo = route.repo; ui.group = ''; ui.text = ''; }
  },
  act: {
    'pp-group': (el, h) => { ui.group = ui.group === el.dataset.v ? '' : el.dataset.v; h.renderRoute(); },
    'pp-checks': (el, h) => { ui.checkPage = Math.max(0, Number(el.dataset.page) || 0); h.renderRoute(); },
    'pp-panel': (el, h) => {
      const run = el.dataset.run;
      if (ui.panels.get(run) === el.dataset.view) ui.panels.set(run, el.dataset.view === 'jobs' ? 'summary' : 'jobs'); else ui.panels.set(run, el.dataset.view);
      h.renderRoute();
    },
    'pp-copy': (el, h) => {
      const {pr} = prFromState(h);
      if (pr) h.copyText(statusText(pr)).then(ok => h.toast(ok ? 'Copied where this PR stands to the clipboard.' : 'Could not copy; select the text manually.', ok ? 'ok' : 'err'));
    },
    'pp-cancel': (el, h) => {
      const {pr} = prFromState(h), run = (pr?.runs || []).find(r => String(r.run_id) === el.dataset.run);
      if (pr && run) cancelSheet(h, pr, run);
    },
    ...Object.fromEntries(Object.entries(window.CIFleetLane.console.act)),
  },
  input(e, h) {
    if (e.target.id === 'pp-filter') { ui.text = e.target.value; h.renderRoute(); return true; }
    return !!window.CIFleetLane.console.input?.(e, h);
  },
};
})();
