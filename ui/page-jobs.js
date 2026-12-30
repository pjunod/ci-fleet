'use strict';
/* Jobs destination (docs/web/DESIGN.md; renderings S3,S4 in docs/web/renderings/png; styles in page-<dest>.css).
 *
 * Page-module contract (see app.js renderRoute):
 *   window.CIFleetPages.jobs = {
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
 * capacity, overflow, artifacts, lane, coordination, scheduler, catalog, failures, jobStats,
 * shellPage(route): the shell-owned Settings › Sources and Appearance pages).
 *
 * Views. Active (#jobs, #jobs/running|waiting|blocked): a filter bar, the Waiting table
 * (needs a person first, then oldest) and the Running table, with a 400 px peek pane for
 * the selected row. Finished (#jobs/finished): the collector's paged 30-minute window.
 * Failures (#jobs/failures[/days]): ui/failures.js. Stats (#jobs/stats[/days]): ui/job-stats.js. Firecracker placement (#jobs/firecracker):
 * the scheduler's job tables, read-only. Job page (#jobs/<id>): a waiting or blocked job is
 * addressed by its job id (it has no task yet, as /api/attention's `why` link does); a job
 * that has run is addressed by its task id.
 *
 * Why a job waits is said in one vocabulary (DESIGN.md §2.3): the class chip names the class,
 * the sentence is /api/attention's `why` for that job, falling back to the snapshot's reason. */
(() => {
const R = window.CIFleetRepos;
const enc = encodeURIComponent;
const GIB = 2 ** 30;

/* The why-waiting classes, in the order the filter bar lists them. glyph + tone (§5). */
const WHY = [
  ['offline_only', 'Offline only', 'orange', '◆'], ['busy', 'Busy', 'blue', ''], ['blocked', 'Blocked', 'grey', ''],
  ['unsatisfiable', 'Unsatisfiable', 'orange', '◆'], ['not_picked_up', 'Not picked up', 'orange', '△'],
  ['on_demand', 'On demand', 'blue', ''], ['queued', 'Queued', 'grey', ''], ['held', 'Held', 'grey', '‖'],
];
const WHY_BY = Object.fromEntries(WHY.map(w => [w[0], w]));
const NEEDS_PERSON = new Set(['unsatisfiable', 'offline_only', 'not_picked_up']);
const TERMINAL = new Set(['success', 'failure', 'cancelled', 'skipped']);
const HIDE_LABELS = /^(self-hosted|lab|Linux|X64|ARM64|macOS|incus|ubuntu-[\d.]+)$/;

/* Module state: the Active view's own filters and selection, and the job page's lazy reads. */
const st = {f: null, ui: {open: ''}, exp: null, sel: '', closed: false, recent: new Map(), journal: new Map(), schedAt: 0, prefer: ''};

/* ------------------------------ small helpers ------------------------------ */
const n0 = v => (v === null || v === undefined || v === '' || !Number.isFinite(Number(v))) ? null : Number(v);
/* Durations as the renderings write them: "14 min", "45 s", "1 h 12 min". */
function mins(s) {
  s = n0(s);
  if (s === null) return '—';
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min`;
  const m = Math.floor(s % 3600 / 60);
  return `${Math.floor(s / 3600)} h${m ? ` ${m} min` : ''}`;
}
const clockFmt = new Intl.DateTimeFormat([], {hourCycle: 'h23', hour: '2-digit', minute: '2-digit'});
const dayFmt = new Intl.DateTimeFormat([], {weekday: 'short', day: 'numeric', month: 'short'});
const wdFmt = new Intl.DateTimeFormat([], {weekday: 'short'});
const hhmm = ts => n0(ts) === null ? '—' : clockFmt.format(new Date(ts * 1000));
const dayClock = ts => n0(ts) === null ? '—' : `${hhmm(ts)} · ${dayFmt.format(new Date(ts * 1000))}`;
const wdClock = ts => n0(ts) === null ? '—' : `${wdFmt.format(new Date(ts * 1000))} ${hhmm(ts)}`;
const median = a => { const s = a.filter(v => n0(v) !== null).map(Number).sort((x, y) => x - y); return s.length ? s[Math.floor(s.length / 2)] : null; };
const shortRunner = name => String(name || '').replace(/^runner /, '');
const prNumber = j => { const m = /^#?([1-9]\d{0,8})$/.exec(String(j?.pr ?? '')); return m ? m[1] : ''; };
const jobKey = j => `${j.repo}|${j.job_id}`;
const whyOf = c => WHY_BY[c] || [c, String(c || 'unknown').replace(/_/g, ' '), 'grey', ''];
const eligibleFor = (r, need) => (need || []).every(l => (r.labels || []).includes(l)) && (r.scope !== 'repo' || !r.scope_repo);
const niceLabels = ls => (ls || []).filter(l => !HIDE_LABELS.test(l));

/* A class chip: glyph + word in its tone (renderings: "◆ OFFLINE ONLY", "BUSY", "BLOCKED"). */
function classChip(h, c, extra = '') {
  const [, label, tone, glyph] = whyOf(c);
  return `<span class="jchip ${tone}">${glyph ? `<span class="g">${glyph}</span> ` : ''}${h.esc(label)}${extra ? ' ' + h.esc(extra) : ''}</span>`;
}
const plainChip = (h, text, tone = 'grey', glyph = '') => `<span class="jchip ${tone}">${glyph ? `<span class="g">${glyph}</span> ` : ''}${h.esc(text)}</span>`;

/* Links to each entity's one page (§2.2). */
const hostHref = host => '#fleet/host/' + enc(host);
const runnerHref = (host, runner) => host ? `#fleet/host/${enc(host)}/runner/${enc(runner)}` : '#fleet';
const hostOf = (d, runner) => d?.hostBy?.get(runner)?.name || d?.runnerBy?.get(runner)?.alias || '';
function homeRepo(h) { return h.snap()?.forge?.repo || ''; }
function prLabel(h, j) {
  const n = prNumber(j);
  if (!n) return '';
  return j.repo && j.repo !== homeRepo(h) ? `${R.shortRepo(j.repo)} #${n}` : `#${n}`;
}
function prLink(h, j, label = prLabel(h, j)) {
  const n = prNumber(j);
  if (!n) return '<span class="dim">—</span>';
  return `<a class="mono" href="${h.esc(window.CIFleetShell.entityHref('pr', `${j.repo}#${n}`))}">${h.esc(label)}</a>`;
}
const poolLink = (h, pool) => pool ? `<a class="mono" href="${h.esc(window.CIFleetShell.entityHref('pool', pool))}">${h.esc(pool)}</a>` : '<span class="dim">—</span>';
function runnerLink(h, d, name, label = shortRunner(name)) {
  if (!name) return '<span class="dim">—</span>';
  return `<a class="mono" href="${h.esc(runnerHref(hostOf(d, name), name))}">${h.esc(label)}</a>`;
}
const hostLink = (h, host, label = host) => host ? `<a class="mono" href="${h.esc(hostHref(host))}">${h.esc(label)}</a>` : '<span class="dim">—</span>';
/* A waiting job has no task; its page is addressed by the job id. A job that ran by its task. */
const taskHref = id => window.CIFleetShell.entityHref('task', id);
const waitHref = id => window.CIFleetShell.entityHref('job', id);
function forgeHref(h, j) {
  const base = h.repoUrl(j.repo);
  return base && n0(j.run_index) !== null ? `${base}/actions/runs/${enc(j.run_index)}` : '';
}
function forgeBtn(h, j, label = 'Open in Forgejo', cls = 'btn') {
  const url = forgeHref(h, j);
  return url ? `<a class="${cls}" href="${h.esc(url)}" target="_blank" rel="noopener noreferrer">${h.esc(label)}</a>`
    : `<button type="button" class="${cls}" disabled title="The collector does not publish this repository's Forgejo address">${h.esc(label)}</button>`;
}
const facts = (h, rows) => `<dl class="jfacts">${rows.filter(Boolean).map(([k, v]) => `<dt>${h.esc(k)}</dt><dd>${v}</dd>`).join('')}</dl>`;
const lbl = (h, text, right = '') => `<div class="jlbl"><span>${h.esc(text)}</span>${right ? `<span>${right}</span>` : ''}</div>`;
const empty = (h, text) => `<p class="jempty">${h.esc(text)}</p>`;

/* ------------------------------ snapshot reading ------------------------------ */
function attention(h) { return h.state.attention || null; }
function attentionJob(h, j) { return (attention(h)?.waiting?.jobs || []).find(x => x.job_id === j.job_id && x.repo === j.repo) || null; }
/* The attention item (incident) that holds this job, if any. */
function incidentOf(h, j) {
  const items = attention(h)?.items || [];
  const item = items.find(i => (i.incident_ids || []).length && (i.job_ids || []).includes(j.job_id) && (!i.pool || i.pool === j.pool));
  return item ? {id: item.incident_ids[0], item} : null;
}
/* Actions in flight against any of these runners (or their VMs), from /api/attention. */
function inflightFor(h, d, runners) {
  const names = new Set(runners.flatMap(name => [name, d?.runnerBy?.get(name)?.vm].filter(Boolean)));
  return (attention(h)?.in_flight || []).filter(a => names.has(a.target));
}
function needsPerson(h, j) { const a = attentionJob(h, j); return a ? !!a.needs_person : NEEDS_PERSON.has(j.class); }
function whySentence(h, j) {
  const a = attentionJob(h, j);
  if (a?.why) return a.why;
  if (j.class === 'blocked') return (j.needs || []).length ? `needs ${j.needs.join(', ')}` : j.reason || 'waits for prerequisites';
  return j.reason || '';
}
function placementOf(h, d, j) {
  const fc = h.scheduler?.state?.view;
  if (/^ci-vm-[0-9a-f]{32}$/.test(j.runner || '')) return 'firecracker'; // a leased Firecracker VM registers under its reservation id
  if (fc?.repo && j.repo === fc.repo && j.runner && /firecracker|^fc-/i.test(j.runner)) return 'firecracker';
  if (j.runner) return d?.runnerBy?.get(j.runner)?.cloud ? 'overflow' : 'runner';
  return h.snap()?.overflow?.jobs?.[String(j.job_id)]?.cloud ? 'overflow' : 'runner';
}
function allJobs(d) { return {running: d?.running || [], waiting: [...(d?.waiting || []), ...(d?.blocked || [])]}; }
function textMatch(j, text) {
  const terms = String(text || '').toLowerCase().split(/\s+/).filter(Boolean);
  if (!terms.length) return true;
  const hay = [j.repo, j.name, j.pr, `#${j.run_index}`, `run ${j.run_index}`, j.title, j.workflow, j.pool, j.runner, j.host, j.reason,
    j.class, whyOf(j.class)[1], ...(j.runs_on || [])].join(' ').toLowerCase();
  return terms.every(t => hay.includes(t));
}
/* idKind 'job': a Forgejo job id, waiting or since started; anything else is a task id. The two
   number spaces overlap, so a job id is never looked up as a task (nor sent to /api/job/). */
function findJob(h, d, id, idKind = 'task') {
  const num = Number(id);
  const {running, waiting} = allJobs(d);
  if (idKind !== 'job') return {kind: 'task', live: running.find(j => j.task_id === num) || null};
  const wait = waiting.find(j => j.job_id === num && !j.task_id);
  if (wait) return {kind: 'waiting', job: wait};
  const started = running.find(j => j.job_id === num && j.task_id)
    || (attention(h)?.waiting?.jobs || []).find(j => j.job_id === num && j.task_id) || null;
  return started ? {kind: 'started', started} : {kind: 'gone'};
}

/* ------------------------------ the why, in words ------------------------------ */
function explain(h, d, j) {
  const esc = h.esc, m = v => `<span class="mono">${esc(v)}</span>`;
  const where = name => { const host = hostOf(d, name); return host && host !== name ? ` on ${hostLink(h, host)}` : ''; };
  const runnerA = name => runnerLink(h, d, name, name);
  let text;
  if (j.class === 'offline_only') {
    const off = j.offline || [];
    if (off.length === 1) text = `The only runner that can take this job, ${runnerA(off[0].runner)}${where(off[0].runner)}, is offline: ${esc(String(off[0].reason || 'offline').replace(/^VM/, 'its VM is').replace(/^its VM is stopped$/, 'its VM is stopped'))}. The forge has no other runner to offer it to.`;
    else text = `All ${off.length} runners that can take this job are offline: ${off.map(o => `${runnerA(o.runner)} (${esc(o.reason || 'offline')})`).join(', ')}. The forge has no other runner to offer it to.`;
  } else if (j.class === 'busy') {
    const busy = j.busy || [];
    text = `Every usable runner for this job is busy: ${busy.map(b => `${runnerA(b.runner)} running ${m(b.job || 'a job')}${n0(b.eta) !== null ? ` (free about ${esc(hhmm(b.eta))})` : ''}`).join(', ') || 'none reported'}. It starts when one is free.`;
  } else if (j.class === 'unsatisfiable') {
    text = `No registered runner has all of these labels${(j.missing_labels || []).length ? `; missing ${j.missing_labels.map(m).join(', ')}` : ''}. It can never start until one is registered or the job's labels change.`;
  } else if (j.class === 'not_picked_up') {
    text = `Eligible runners are idle but have not taken it for 60 s or more: ${(j.idle || []).map(runnerA).join(', ') || 'none reported'}.`;
  } else if (j.class === 'blocked') {
    text = `It waits for the jobs it needs (${(j.needs || []).map(m).join(', ') || 'prerequisites'}) and becomes ready when they pass.`;
  } else {
    text = esc(attentionJob(h, j)?.headline || j.reason || 'The collector gives no further reason.');
  }
  const runners = [...(j.offline || []).map(o => o.runner), ...(j.eligible || [])];
  const flight = inflightFor(h, d, runners).map(a => ` ${esc(a.title)} was requested at ${esc(hhmm(a.requested_at))} and is not observed yet.`).join('');
  return text + flight;
}
/* The diagnosis as plain text (Copy why). */
function whyText(h, j) {
  const L = [`${j.name} — ${j.repo ? j.repo + ' ' : ''}${j.pr ? 'PR ' + j.pr : 'no PR'} — run #${j.run_index} (${j.workflow || 'workflow ?'})`,
    j.title ? `title: ${j.title}` : '', `why: ${whyOf(j.class)[1]} — ${whySentence(h, j)}`, `reason: ${j.reason}`, `requires: ${(j.runs_on || []).join(', ')}`];
  if ((j.missing_labels || []).length) L.push(`missing labels: ${j.missing_labels.join(', ')}`);
  if (n0(j.waited) !== null) L.push(`waited: ${mins(j.waited)}`);
  if ((j.needs || []).length) L.push(`needs: ${j.needs.join(', ')}`);
  if ((j.flags || []).length) L.push(`flags: ${j.flags.join(', ')}`);
  for (const n of j.notes || []) L.push(`note: ${n}`);
  for (const c of j.closest || []) L.push(`closest: ${c.runner} (${c.has} labels, missing ${(c.missing || []).join(', ') || 'none'})`);
  for (const o of j.offline || []) L.push(`offline: ${o.runner} — ${o.reason}`);
  for (const b of j.busy || []) L.push(`busy: ${b.runner} running ${b.job || '?'}${n0(b.eta) !== null ? ` until ${hhmm(b.eta)}` : ''}`);
  if ((j.idle || []).length) L.push(`idle but not taking it: ${j.idle.join(', ')}`);
  const hint = h.snap()?.overflow?.jobs?.[String(j.job_id)]?.text;
  if (hint) L.push(`overflow: ${hint}`);
  L.push(`run id (API): ${j.run_id}`);
  return L.filter(Boolean).join('\n');
}

/* ------------------------------ mutations: the review sheet ------------------------------ */
function signedAs(h) { const w = h.state.who; return w ? `${w.login} · human` : 'not signed in (sign-in opens first)'; }
function cancelSheet(h, j) {
  const others = [...allJobs(h.d()).running, ...allJobs(h.d()).waiting].filter(x => x.run_id === j.run_id && x.repo === j.repo && x !== j);
  h.sheet({
    title: `${R.cancelLabel(j)}?`,
    desc: `Cancels the whole Forgejo ${R.runName(j)}, every job in it, not just "${j.name}". Forgejo cannot cancel a single job; nothing on other runs is touched.`,
    facts: [['Target', `${j.repo} ${R.runName(j)}${j.pr ? ' · PR ' + j.pr : ''}`], ['Now', `${j.name}: ${j.task_id ? 'running' : whyOf(j.class)[1].toLowerCase()}`],
      ['After', others.length ? `also cancels ${others.map(x => x.name).join(', ')}` : 'no other live job in this run'],
      ['Path', '/api/control cancel_run via the forge'], ['Signed as', signedAs(h)]],
    action: 'cancel_run', target: j.run_id, repo: j.repo, confirm: 'Cancel run',
  });
}
function drainSheet(h, runner, job) {
  h.sheet({
    title: `Drain ${runner.name} after this job?`,
    desc: `Writes the pause marker now, so ${runner.name} takes no new job. The unit stops once "${job.name}" ends; the running job is not interrupted.`,
    facts: [['Target', `${runner.name}${runner.alias ? ' · ' + runner.alias : ''}${runner.vm ? ' · ' + runner.vm : ''}`], ['Now', `busy · ${job.name}`],
      ['After', `pool ${(runner.labels || []).filter(l => !HIDE_LABELS.test(l)).join(', ') || '—'} loses this runner`], ['Path', '/api/control drain via the host agent'], ['Signed as', signedAs(h)]],
    action: 'drain', target: runner.name, confirm: 'Request drain',
  });
}
function startSheet(h, d, runnerName, control) {
  const r = d.runnerBy.get(runnerName) || {name: runnerName};
  h.sheet({
    title: `Start VM ${runnerName}?`,
    desc: `Asks the ${hostOf(d, runnerName) || 'host'} agent to boot ${control.target}. Nothing else on the host is changed; the job is picked up once the runner reports online.`,
    facts: [['Target', `${runnerName} · ${hostOf(d, runnerName) || '—'} · ${control.target}`], ['Now', `offline · ${r.offline_reason || 'stopped'}`],
      ['After', 'the runner registers and can take waiting jobs'], ['Path', '/api/control start_vm via the host agent'], ['Signed as', signedAs(h)]],
    action: 'start_vm', target: control.target, confirm: 'Request start',
  });
}
/* Prefer a host / Clear preference for an exact queued Firecracker attempt (§3 Scheduler). */
function schedulerSheet(h, action, job, host) {
  const S = window.CIFleetScheduler, sched = h.scheduler.state;
  const attempt = S.exact(job), generation = sched.view?.controller?.generation;
  const draft = {generation, action, attempt, ...(host ? {host} : {})};
  if (!S.commandReady(sched, draft)) { h.toast('The Firecracker dispatcher has no current report or offer; try again shortly.', 'err'); return; }
  const id = [...crypto.getRandomValues(new Uint8Array(16))].map(x => x.toString(16).padStart(2, '0')).join('');
  const command = {id, ...draft};
  h.sheet({
    title: action === 'prefer' ? `Prefer ${host} for ${job.name}?` : `Clear the host preference for ${job.name}?`,
    desc: action === 'prefer' ? `Asks the dispatcher to place this exact attempt on ${host}. The dispatcher rechecks the offer before it acts; no other job is moved.`
      : 'Removes the preferred host for this attempt; the dispatcher places it on any admissible host.',
    facts: [['Target', `${job.repo} run #${job.run_index || job.run_id} · attempt ${job.attempt}`], ['Now', sched.view?.controller?.preference ? `preferred ${sched.view.controller.preference.host}` : 'no preference'],
      ['After', action === 'prefer' ? `preferred ${host}` : 'no preference'], ['Path', '/api/scheduler/request (dispatcher)'], ['Signed as', signedAs(h)]],
    diff: JSON.stringify(command, null, 2), confirm: action === 'prefer' ? 'Request host' : 'Clear preference',
    reasonLabel: 'Note (not sent: the Dispatcher records the operation and who asked, not a reason)',
    run: async (reason, token) => {
      const r = await h.post('/api/scheduler/request', command, token);
      h.scheduler.poll('overview').then(h.renderRoute);
      return {ok: r.ok, message: r.ok ? 'recorded; awaiting the dispatcher' : (r.data?.error || `HTTP ${r.status}`)};
    },
  });
}

/* ------------------------------ Active ------------------------------ */
/* The list is filtered by the shared bar (ui/filters.js). Its selection lives in the address
   (#jobs?state=waiting&why=busy&pool=…); #jobs/running|waiting|blocked are the older forms of the state.
   Firecracker placement (#jobs/firecracker) is a view of its own, a tab beside Active. */
const F = window.CIFleetFilters;
const isFirecracker = route => route.name === 'scheduler';
/* Not waiting on a runner: waiting on earlier jobs of its own run, or held. The snapshot lists both under jobs.blocked. */
const isBlocked = j => j.class === 'blocked' || j.class === 'held';
const ON = [['runner', 'Lab runner'], ['firecracker', 'Firecracker VM'], ['overflow', 'AWS overflow']];
const GROUPS = [['none', 'None'], ['pool', 'Pool'], ['pr', 'PR']];
const LIST = '#jobs';
/* The shape alone (keys, no snapshot) is enough to read and write the address. */
const SHAPE = {scopes: ['all', 'running', 'waiting', 'blocked'].map(key => ({key})),
  facets: ['why', 'pool', 'on', 'wf', 'repo'].map(key => ({key})), groups: GROUPS};
function spec(h, d) {
  const {running, waiting} = allJobs(d), runSet = new Set(running);
  const repos = [...new Set([...running, ...waiting].map(j => j.repo).filter(Boolean))].sort();
  const ready = j => !runSet.has(j) && !isBlocked(j);
  return {noun: 'jobs', runSet, groups: GROUPS,
    scopes: [{key: 'all', label: 'All'}, {key: 'running', label: 'Running', test: j => runSet.has(j)},
      {key: 'waiting', label: 'Waiting for a runner', test: ready}, {key: 'blocked', label: 'Blocked upstream', test: j => !runSet.has(j) && isBlocked(j)}],
    facets: [
      {key: 'why', label: 'Why waiting', help: 'For jobs waiting for a runner. Pick several: any of them matches.',
        options: WHY.filter(([k]) => k !== 'blocked' && k !== 'held').map(([k, l]) => [k, l]), value: j => ready(j) ? j.class : null,
        only: {scope: 'waiting', text: 'Only a job waiting for a runner has a wait reason.'}},
      {key: 'pool', label: 'Pool', help: 'The runner pool a job asks for.', value: j => j.pool || null},
      {key: 'on', label: 'Running on', help: 'Where a job is executing. A waiting job has no place yet.', options: ON,
        value: j => runSet.has(j) ? placementOf(h, d, j) : null, only: {scope: 'running', text: 'Only a running job has a place; a waiting job has none yet.'}},
      {key: 'wf', label: 'Workflow', help: 'The workflow file that defines the job.', value: j => j.workflow || null},
      ...(repos.length > 1 || st.f.pick?.repo?.length ? [{key: 'repo', label: 'Repository', value: j => j.repo || null, options: repos.map(r => [r, R.shortRepo(r)])}] : []),
    ],
    search: {label: 'Search jobs', placeholder: 'Search jobs, PRs, runners', match: textMatch}};
}
const listHref = () => F.href(LIST, st.f, SHAPE);
function readAddress(route) {
  st.f = F.parse(route.query, SHAPE);
  if (!/(^|&)state=/.test(route.query || '') && ['running', 'waiting', 'blocked'].includes(route.status)) st.f.scope = route.status;
  st.ui.open = ''; st.exp = null;
}
const waitOrder = h => (a, b) => needsPerson(h, b) - needsPerson(h, a) || isBlocked(a) - isBlocked(b) || (n0(b.waited) || 0) - (n0(a.waited) || 0);
function waitingTable(h, d, list) {
  const esc = h.esc;
  const rows = list.map(j => {
    const key = 'w:' + jobKey(j), sel = st.sel === key;
    const menu = `<details class="jmenu"><summary aria-label="Actions for ${esc(j.name)}">⋯</summary><div class="jmenu-list">
      ${n0(j.run_id) !== null ? `<button type="button" class="btn sm danger" data-act="jobs-cancel" data-repo="${esc(j.repo)}" data-job="${esc(j.job_id)}">${esc(R.cancelLabel(j))}</button>` : ''}
      <button type="button" class="btn sm" data-act="jobs-copy-why" data-repo="${esc(j.repo)}" data-job="${esc(j.job_id)}">Copy why</button>${forgeBtn(h, j, 'Open in Forgejo', 'btn sm')}</div></details>`;
    return `<tr data-key="${esc(key)}" data-act="jobs-select" data-sel="${esc(key)}"${sel ? ' class="sel" aria-selected="true"' : ''}>
      <td class="mono"><a href="${esc(waitHref(j.job_id))}">${esc(j.name)}</a></td><td>${prLink(h, j)}</td><td class="mono dim">${esc(j.pool || '—')}</td>
      <td>${classChip(h, j.class)} ${esc(whySentence(h, j))}</td><td class="mono nowrap">${isBlocked(j) ? '—' : esc(mins(j.waited))}</td><td class="mono">${menu}</td></tr>`;
  }).join('');
  return `<table class="jt jt-wait"><colgroup><col style="width:152px"><col style="width:98px"><col style="width:118px"><col><col style="width:64px"><col style="width:30px"></colgroup>
    <thead><tr><th>Job</th><th>PR</th><th>Pool</th><th>Why</th><th>Waiting</th><th><span class="sr">Actions</span></th></tr></thead><tbody>${rows}</tbody></table>`;
}
function usageOf(j) { return j.usage?.usage || j.usage || {}; }
function runningTable(h, d, list) {
  const esc = h.esc;
  const ov = h.snap()?.overflow?.runners || {};
  const rows = list.map(j => {
    const key = 'r:' + jobKey(j), sel = st.sel === key;
    const r = d.runnerBy.get(j.runner), host = hostOf(d, j.runner);
    const cloud = r?.cloud || ov[j.runner]?.cloud;
    const label = cloud ? (ov[j.runner]?.instance_id || j.runner) : shortRunner(j.runner);
    const p50 = n0(j.p50), el = n0(j.elapsed), est = j.elapsed_exact === false ? '≥ ' : ''; // ≥: an estimate
    const frac = p50 ? Math.min(1, (el || 0) / p50) : 0;
    const u = usageOf(j);
    return `<tr data-key="${esc(key)}" data-act="jobs-select" data-sel="${esc(key)}"${sel ? ' class="sel" aria-selected="true"' : ''}>
      <td class="mono">${j.task_id ? `<a href="${esc(taskHref(j.task_id))}">${esc(j.name)}</a>` : esc(j.name)}</td><td>${prLink(h, j)}</td>
      <td>${runnerLink(h, d, j.runner, label)}</td><td class="mono">${cloud ? 'AWS' : hostLink(h, host)}</td>
      <td><span class="mono small">${esc(el === null ? '—' : est + String(Math.floor(el / 60)))} / ${esc(p50 ? mins(p50) : '— min')}</span> <span class="jbar" role="img" aria-label="${esc(`${est}${mins(el)} elapsed of a ${mins(p50)} median`)}"><i style="width:${(frac * 100).toFixed(1)}%"${el > p50 && p50 ? ' class="over"' : ''}></i></span></td>
      <td class="mono">${n0(u.cpu) !== null ? esc(Number(u.cpu).toFixed(1)) + ' cpu' : '—'}</td><td class="mono">${n0(u.rss) !== null ? esc((u.rss / GIB).toFixed(1)) + ' GiB' : '—'}</td></tr>`;
  }).join('');
  return `<table class="jt jt-run"><colgroup><col style="width:132px"><col style="width:76px"><col style="width:78px"><col style="width:56px"><col><col style="width:72px"><col style="width:84px"></colgroup>
    <thead><tr><th>Job</th><th>PR</th><th>Runner</th><th>Host</th><th>Elapsed vs p50</th><th>CPU</th><th>Mem</th></tr></thead><tbody>${rows}</tbody></table>`;
}
function peekWaiting(h, s, d, j) {
  const esc = h.esc;
  const runners = d.runners || [];
  const elig = runners.filter(r => eligibleFor(r, j.runs_on));
  const inc = incidentOf(h, j);
  const pr = (s.prs || []).find(p => p.repo === j.repo && String(p.number) === prNumber(j));
  const hint = s.overflow?.jobs?.[String(j.job_id)]?.text;
  const eligText = elig.length ? `<span class="mono">${elig.length} of ${runners.length}</span>: ${elig.slice(0, 4).map(r => `${runnerLink(h, d, r.name, r.name)}, ${esc(r.online ? (r.busy ? 'busy' : 'idle') : 'offline')}`).join('; ')}${elig.length > 4 ? ' …' : ''}`
    : `<span class="mono">0 of ${runners.length}</span>`;
  const others = inc ? allJobs(d).waiting.filter(x => (inc.item.job_ids || []).includes(x.job_id) && x !== j) : [];
  return `<div class="jlbl"><span>Selected job</span><a href="${esc(waitHref(j.job_id))}">Open job</a></div>
    <h2 class="mono">${esc(j.name)}</h2><div class="chips">${classChip(h, j.class)}${j.class !== 'blocked' ? plainChip(h, `Waiting ${mins(j.waited)}`) : ''}</div>
    ${facts(h, [
      ['PR', prNumber(j) ? `${prLink(h, j, `${j.repo} #${prNumber(j)}`)}${pr?.title || j.title ? ' · ' + esc(pr?.title || j.title) : ''}` : '<span class="dim">no PR</span>'],
      ['Run', `<span class="mono">${esc(j.run_index ?? '—')}${n0(j.attempt) !== null ? ' · attempt ' + esc(j.attempt) : ''} · ${esc(j.workflow || '—')}</span>`],
      ['Pool', poolLink(h, j.pool)],
      ['Requested labels', (j.runs_on || []).map(l => `<span class="mono">${esc(l)}</span>`).join(' ') || '—'],
      ['Eligible runners', eligText],
      inc ? ['Incident', `<a class="mono" href="${esc(window.CIFleetShell.entityHref('incident', inc.id))}">${esc(inc.item.title || inc.id).replace(/`/g, '')}</a>${inc.item.since ? ` · open ${esc(mins(s.generated - inc.item.since))}` : ''}`] : null,
      hint ? ['Overflow', esc(hint.charAt(0).toUpperCase() + hint.slice(1)) + '.'] : null,
    ])}
    ${lbl(h, 'Why it is waiting')}<p class="jprose">${explain(h, d, j)}</p>
    <div class="jbtns"><a class="btn primary" href="${esc(waitHref(j.job_id))}">Open job</a>
      ${n0(j.run_id) !== null ? `<button type="button" class="btn" data-act="jobs-cancel" data-repo="${esc(j.repo)}" data-job="${esc(j.job_id)}">Cancel run</button>` : ''}
      <button type="button" class="btn" data-act="jobs-copy-why" data-repo="${esc(j.repo)}" data-job="${esc(j.job_id)}">Copy why</button></div>
    ${others.length ? `${lbl(h, 'Also held by this incident')}<div class="jlist">${others.map(x => `<a href="${esc(waitHref(x.job_id))}"><span class="mono">${esc(x.name)}</span><span class="mono dim">${esc(prLabel(h, x) || '—')} · ${esc(mins(x.waited))}</span></a>`).join('')}</div>` : ''}`;
}
function peekRunning(h, s, d, j) {
  const esc = h.esc, u = usageOf(j);
  const r = d.runnerBy.get(j.runner);
  return `<div class="jlbl"><span>Selected job</span>${j.task_id ? `<a href="${esc(taskHref(j.task_id))}">Open job</a>` : ''}</div>
    <h2 class="mono">${esc(j.name)}</h2><div class="chips">${plainChip(h, 'Running', 'blue', '●')}${plainChip(h, `${j.elapsed_exact === false ? '≥ ' : ''}${mins(j.elapsed)} of ${n0(j.p50) ? mins(j.p50) : '—'}`)}</div>
    ${facts(h, [
      ['PR', prNumber(j) ? `${prLink(h, j, `${j.repo} #${prNumber(j)}`)}${j.title ? ' · ' + esc(j.title) : ''}` : '<span class="dim">no PR</span>'],
      ['Run', `<span class="mono">${esc(j.run_index ?? '—')} · ${esc(j.workflow || '—')}</span>`],
      ['Runner', runnerLink(h, d, j.runner, j.runner)], ['Host', r?.cloud ? 'AWS overflow' : hostLink(h, hostOf(d, j.runner))],
      ['Pool', poolLink(h, j.pool)], ['Started', esc(dayClock(j.started))],
      ['Resources', esc([n0(u.cpu) !== null ? `${Number(u.cpu).toFixed(1)} cores` : '', n0(u.rss) !== null ? `${(u.rss / GIB).toFixed(1)}${n0(u.mem_cap) ? ' of ' + (u.mem_cap / GIB).toFixed(1) : ''} GiB` : ''].filter(Boolean).join(' · ') || 'no sample yet')],
    ])}
    <div class="jbtns">${j.task_id ? `<a class="btn primary" href="${esc(taskHref(j.task_id))}">Open job</a>` : ''}
      ${n0(j.run_id) !== null ? `<button type="button" class="btn" data-act="jobs-cancel" data-repo="${esc(j.repo)}" data-job="${esc(j.job_id)}">Cancel run</button>` : ''}${forgeBtn(h, j)}</div>`;
}
/* ---- grouped by pool: one row per queue, with the runners that serve it ---- */
const SLOT_CAP = 24;
function slotStrip(h, busy, free, off) {
  const cell = (cls, n) => `<i class="${cls}"></i>`.repeat(Math.max(0, n));
  const total = busy + free + off, cut = total > SLOT_CAP;
  const b = Math.min(busy, SLOT_CAP), f = Math.min(free, SLOT_CAP - b), o = Math.min(off, SLOT_CAP - b - f);
  const text = total ? `${busy} of ${busy + free} busy${off ? ` · ${off} offline` : ''}` : 'no runner registered';
  return `<div class="jslots" role="img" aria-label="${h.esc(text)}">${cell('b', b)}${cell('f', f)}${cell('o', o)}${cut ? `<span class="mono dim"> +${total - SLOT_CAP}</span>` : ''}</div><div class="jgsub">${h.esc(text)}</div>`;
}
function poolGroups(h, s, wait, run) {
  const by = new Map();
  const at = name => by.get(name) || by.set(name, {name, wait: [], run: []}).get(name);
  for (const j of wait) if (!isBlocked(j)) at(j.pool || '—').wait.push(j);
  for (const j of run) at(j.pool || '—').run.push(j);
  const now = n0(s.generated);
  return [...by.values()].map(g => {
    const p = (s.pools || []).find(x => x.name === g.name) || null;
    g.wait.sort((a, b) => (n0(b.waited) || 0) - (n0(a.waited) || 0));
    const online = p ? n0(p.online_slots) ?? n0(p.online) ?? 0 : 0, busy = p ? Math.min(online, n0(p.busy_slots) ?? n0(p.busy) ?? 0) : 0;
    const etas = g.wait.map(j => n0(j.eta)).filter(v => v !== null);
    const classes = new Set(g.wait.map(j => j.class));
    const next = !g.wait.length ? '—' : classes.has('unsatisfiable') && classes.size === 1 ? 'never' : (p && n0(p.free) !== null ? n0(p.free) > 0 : online > busy) ? 'now'
      : etas.length && now !== null ? (Math.min(...etas) <= now ? 'due now' : '~' + mins(Math.max(60, Math.min(...etas) - now))) : 'unknown';
    return {...g, pool: p, busy, free: Math.max(0, online - busy), off: p ? Math.max(0, (n0(p.registered) || 0) - (n0(p.online) || 0)) : 0,
      oldest: Math.max(0, ...g.wait.map(j => n0(j.waited) || 0)), next, prs: new Set(g.wait.map(j => `${j.repo}|${j.pr}`)).size,
      flag: classes.has('unsatisfiable') ? 'unsatisfiable' : classes.has('offline_only') ? 'offline_only' : classes.has('not_picked_up') ? 'not_picked_up' : classes.has('on_demand') ? 'on_demand' : ''};
  }).sort((a, b) => b.oldest - a.oldest || b.wait.length - a.wait.length || b.run.length - a.run.length || a.name.localeCompare(b.name));
}
const GROUP_ROWS = 8;
function byPool(h, s, d, wait, run) {
  const esc = h.esc, groups = poolGroups(h, s, wait, run), blocked = wait.filter(isBlocked);
  const most = Math.max(1, ...groups.map(g => g.wait.length));
  if (st.exp === null) st.exp = new Set(groups.filter(g => g.wait.length).slice(0, 1).map(g => g.name));
  const rows = groups.map(g => {
    const open = st.exp.has(g.name);
    const inner = !open ? '' : `<div class="jgbody">${g.wait.length ? `<table class="jt jgt"><thead><tr><th>Turn</th><th>Job</th><th>PR</th><th>Why</th><th>Waiting</th></tr></thead><tbody>${g.wait.slice(0, GROUP_ROWS).map((j, i) =>
        `<tr><td class="mono dim">${i + 1}</td><td class="mono"><a href="${esc(waitHref(j.job_id))}">${esc(j.name)}</a></td><td>${prLink(h, j)}</td><td>${esc(whySentence(h, j))}</td><td class="mono nowrap">${esc(mins(j.waited))}</td></tr>`).join('')}</tbody></table>` : ''}
      ${g.run.length ? `<p class="jgsub">Running now: ${g.run.slice(0, GROUP_ROWS).map(j => `${j.task_id ? `<a class="mono" href="${esc(taskHref(j.task_id))}">${esc(j.name)}</a>` : `<span class="mono">${esc(j.name)}</span>`} on ${runnerLink(h, d, j.runner)}`).join(' · ')}${g.run.length > GROUP_ROWS ? ` · ${g.run.length - GROUP_ROWS} more` : ''}</p>` : ''}
      <button type="button" class="flink" data-act="jobs-only-pool" data-v="${esc(g.name)}">Show this pool as a list</button></div>`;
    return `<div class="jgroup${open ? ' open' : ''}" data-key="g:${esc(g.name)}"><div class="jgrow">
      <div class="jgname"><button type="button" class="jgtoggle mono" data-act="jobs-expand" data-v="${esc(g.name)}" aria-expanded="${open}">${esc(g.name)}</button>${g.flag ? ' ' + classChip(h, g.flag) : ''}
        <div class="jgsub">${g.pool ? `<a href="${esc(window.CIFleetShell.entityHref('pool', g.name))}">Open pool</a>` : 'not a pool the fleet knows'}${g.run.length ? ` · ${g.run.length} running` : ''}</div></div>
      <div class="jgslots">${slotStrip(h, g.busy, g.free, g.off)}</div>
      <div class="jgqueue"><div class="jqbar"><i style="width:${(g.wait.length / most * 100).toFixed(1)}%"></i></div><div class="jgsub"><span class="mono jqn">${g.wait.length}</span> waiting${g.wait.length ? ` from ${g.prs} ${g.prs === 1 ? 'PR' : 'PRs'}` : ''}</div></div>
      <div class="jgnum mono">${g.wait.length ? esc(mins(g.oldest)) : '—'}<div class="jgsub">oldest</div></div>
      <div class="jgnum mono">${esc(g.next)}<div class="jgsub">next runner free</div></div></div>${inner}</div>`;
  }).join('');
  const queued = groups.filter(g => g.wait.length).length;
  const legend = '<span class="jlegend"><span class="jslots"><i class="b"></i></span> runner busy <span class="jslots"><i class="f"></i></span> free <span class="jslots"><i class="o"></i></span> offline</span>';
  const idle = (s.pools || []).filter(p => !groups.some(g => g.name === p.name)).length;
  return `<div class="jsec"><span class="jlbl-inline">${queued ? `${queued} ${queued === 1 ? 'pool has' : 'pools have'} a queue, longest wait first` : 'Pools with running jobs'}</span>${legend}</div>
    ${groups.length ? `<div class="jgroups">${rows}</div>` : empty(h, 'No job here is waiting for a runner or running.')}
    ${idle ? `<p class="jgsub jgfoot">${idle} more ${idle === 1 ? 'pool has' : 'pools have'} no queue and no running job. <a href="#capacity">See them in Capacity</a></p>` : ''}
    ${blocked.length ? `<div class="jblocked"><div><strong>Blocked upstream</strong> <span class="mono dim">${(n => `${n} ${n === 1 ? 'job' : 'jobs'}`)(blocked.length)} in ${(n => `${n} ${n === 1 ? 'run' : 'runs'}`)(new Set(blocked.map(j => `${j.repo}|${j.run_id}`)).size)}</span>
      <p class="jgsub">Not in any queue. Each starts when the earlier jobs in its own run finish.</p></div><button type="button" class="btn sm" data-act="filter-group" data-v="pr">See them by PR</button></div>` : ''}`;
}

/* ---- grouped by PR: one row per run, how far along it is and what holds it ---- */
const RUN_ROWS = 200;
function runGroups(h, s, sp, shown) {
  const by = new Map();
  for (const j of shown) { const k = `${j.repo}|${j.run_id ?? j.pr}`; (by.get(k) || by.set(k, []).get(k)).push(j); }
  return [...by.entries()].map(([key, jobs]) => {
    const j0 = jobs[0], n = prNumber(j0);
    const pr = n ? (s.prs || []).find(p => p.repo === j0.repo && String(p.number) === n) : null;
    const prRun = (pr?.runs || []).find(r => r.run_id === j0.run_id);
    const run = jobs.filter(j => sp.runSet.has(j)), ready = jobs.filter(j => !sp.runSet.has(j) && !isBlocked(j)), blocked = jobs.filter(j => !sp.runSet.has(j) && isBlocked(j));
    ready.sort((a, b) => (n0(b.waited) || 0) - (n0(a.waited) || 0));
    return {key, j0, pr, run, ready, blocked, done: prRun ? (prRun.jobs || []).filter(x => TERMINAL.has(x.status)).length : null,
      held: Math.max(0, ...ready.map(j => n0(j.waited) || 0))};
  }).sort((a, b) => b.held - a.held || b.ready.length - a.ready.length || b.run.length - a.run.length || b.blocked.length - a.blocked.length);
}
function byRun(h, s, d, sp, shown) {
  const esc = h.esc, groups = runGroups(h, s, sp, shown);
  const rows = groups.slice(0, RUN_ROWS).map(g => {
    const j = g.j0, lead = g.ready[0];
    const parts = [[g.done, 'done', 'd'], [g.run.length, 'running', 'r'], [g.ready.length, 'waiting for a runner', 'w'], [g.blocked.length, 'blocked', 'k']].filter(p => p[0] !== null);
    const text = parts.map(([n, word]) => `${n} ${word}`).join(' · ');
    const hold = lead ? `<span class="dim">Held up by</span> ${poolLink(h, lead.pool)}<div class="jgsub"><a class="mono" href="${esc(waitHref(lead.job_id))}">${esc(lead.name)}</a>: ${esc(whySentence(h, lead))}</div>`
      : g.run.length ? `<span class="dim">Running</span><div class="jgsub">${g.run.slice(0, 2).map(x => `${x.task_id ? `<a class="mono" href="${esc(taskHref(x.task_id))}">${esc(x.name)}</a>` : esc(x.name)} on ${runnerLink(h, d, x.runner)}`).join(' · ')}${g.run.length > 2 ? ` · ${g.run.length - 2} more` : ''}</div>`
      : '<span class="dim">Nothing in this run is running or queued for a runner</span>';
    const forge = forgeHref(h, j);
    return `<div class="jgrow" data-key="p:${esc(g.key)}">
      <div class="jgname">${prNumber(j) ? prLink(h, j) : `<span class="mono">${esc(j.pr || 'no PR')}</span>`} <span>${esc(g.pr?.title || j.title || '')}</span>
        <div class="jgsub">${esc([g.pr?.owner, j.workflow].filter(Boolean).join(' · '))}${forge ? ` · <a href="${esc(forge)}" target="_blank" rel="noopener noreferrer">${esc(R.runName(j))}</a>` : ''}</div></div>
      <div class="jgprog"><div class="jpbar" role="img" aria-label="${esc(text)}">${parts.map(([n, , c]) => n ? `<i class="${c}" style="flex:${n} 0 0"></i>` : '').join('')}</div><div class="jgsub mono">${esc(text)}</div></div>
      <div class="jghold">${hold}</div>
      <div class="jgnum mono">${g.held ? esc(mins(g.held)) : '—'}<div class="jgsub">held so far</div></div></div>`;
  }).join('');
  const legend = '<span class="jlegend"><span class="jpbar k1"><i class="d"></i></span> done <span class="jpbar k1"><i class="r"></i></span> running <span class="jpbar k1"><i class="w"></i></span> waiting for a runner <span class="jpbar k1"><i class="k"></i></span> blocked upstream</span>';
  return `<div class="jsec"><span class="jlbl-inline">${groups.length} ${groups.length === 1 ? 'run holds' : 'runs hold'} these ${shown.length} jobs, longest held first</span>${legend}</div>
    <div class="jgroups">${rows}</div>${groups.length > RUN_ROWS ? `<p class="jgsub jgfoot">${groups.length - RUN_ROWS} more runs; narrow the filters to see them.</p>` : ''}`;
}

function renderActive(route, h) {
  const s = h.snap(), d = h.d(), esc = h.esc;
  const {running, waiting} = allJobs(d);
  const readyN = waiting.filter(j => !isBlocked(j)).length, blockedN = waiting.length - readyN;
  const oldest = Math.max(0, ...waiting.filter(j => !isBlocked(j)).map(j => n0(j.waited) || 0));
  const head = h.shell.header({dest: 'jobs', sub: isFirecracker(route) ? 'firecracker' : 'active', title: 'Jobs', counts: {active: running.length + waiting.length},
    line: `${running.length} running · ${readyN} waiting for a runner${oldest ? `, oldest <span class="mono">${esc(mins(oldest))}</span>` : ''} · ${blockedN} blocked on earlier jobs in their own run`});
  if (isFirecracker(route)) return `<div class="jobs">${head}${firecracker(route, h)}</div>`;
  const sp = spec(h, d), sel = st.f, m = F.model([...waiting, ...running], sp, sel);
  const bar = F.render(esc, sp, sel, m, st.ui);
  const wait = m.shown.filter(j => !sp.runSet.has(j)).sort(waitOrder(h));
  const run = m.shown.filter(j => sp.runSet.has(j)).sort((a, b) => (n0(b.elapsed) || 0) - (n0(a.elapsed) || 0));
  if (!m.shown.length) return `<div class="jobs"><div class="jmain">${head}${bar}${F.emptyState(esc, sp, m, 'No job is running or waiting.')}</div></div>`;
  if (sel.group === 'pool') return `<div class="jobs"><div class="jmain">${head}${bar}${byPool(h, s, d, wait, run)}</div></div>`;
  if (sel.group === 'pr') return `<div class="jobs"><div class="jmain">${head}${bar}${byRun(h, s, d, sp, m.shown)}</div></div>`;
  /* The peek pane: the selected row, else the first waiting job that needs a person. */
  const visible = [...wait.map(j => ['w:' + jobKey(j), j]), ...run.map(j => ['r:' + jobKey(j), j])];
  let pick = visible.find(([k]) => k === st.sel);
  if (!pick && !st.closed) pick = visible.find(([k, j]) => k.startsWith('w:') && needsPerson(h, j)) || null;
  if (pick) st.sel = pick[0];
  const peek = pick ? `<aside class="jpeek" aria-label="Selected job"><button type="button" class="jclose" data-act="jobs-close" aria-label="Close the selected job">×</button>${pick[0].startsWith('w:') ? peekWaiting(h, s, d, pick[1]) : peekRunning(h, s, d, pick[1])}</aside>` : '';
  const body = (wait.length ? `<div class="jsec"><span class="jlbl-inline">Waiting</span><span class="mono dim">${wait.length}</span></div>${waitingTable(h, d, wait)}` : '') +
    (run.length ? `<div class="jsec"><span class="jlbl-inline">Running</span><span class="mono dim">${run.length}</span></div>${runningTable(h, d, run)}` : '');
  return `<div class="jobs jsplit${peek ? ' has-peek' : ''}"><div class="jmain">${head}${bar}${body}</div>${peek}</div>`;
}

/* Firecracker placement (#jobs/firecracker): the scheduler's job tables, read-only, without its own heading. */
function firecracker(route, h) {
  const html = window.CIFleetScheduler.render({...route, tab: 'jobs'}, h.scheduler.state, h.snap(),
    {esc: h.esc, dur: h.dur, fmtStamp: h.fmtStamp, hostMeters: h.hostMeters, repoUrl: h.repoUrl, effortForPr: h.effortForPr});
  const body = html.replace(/<header class="scheduler-heading">[\s\S]*?<\/header>\s*<nav class="scheduler-tabs[\s\S]*?<\/nav>/, '');
  return `<div class="jfc"><p class="jnote">Jobs the Firecracker dispatcher places. Host offers and admission live on Capacity › Firecracker; a queued attempt's preferred host is set on its job page.</p>${body}</div>`;
}

/* ------------------------------ Finished ------------------------------ */
function resultMark(h, status) {
  if (status === 'success') return '<span class="ok">✓</span> ok';
  if (status === 'failure') return '<span class="bad">×</span> failed';
  if (status === 'cancelled') return '<span class="dim">–</span> cancelled';
  return `<span class="dim">–</span> ${h.esc(status || '—')}`;
}
function renderFinished(route, h) {
  const s = h.snap(), esc = h.esc, F = h.state.finished, page = F.data;
  const head = h.shell.header({dest: 'jobs', sub: 'finished', title: 'Jobs',
    line: `Completed jobs · ${F.cursor ? `30 min ending ${esc(h.fmtStamp(page ? page.until : F.until))}` : 'last 30 min, live'}`});
  const range = page ? (page.items.length ? `Jobs ${page.start}–${page.end} of ${page.total}` : page.total ? `No jobs on this page · ${page.total} in window` : '0 jobs') : 'Loading completed jobs…';
  const pager = `<nav class="jpager" aria-label="Completed jobs pages">
    <button type="button" class="btn sm" data-act="finished-previous"${F.loading || !F.previous.length ? ' disabled' : ''}>Previous</button>
    <span class="mono small" role="status" aria-live="polite">${esc(range)}${F.loading && page ? ' · refreshing…' : ''}</span>
    <button type="button" class="btn sm" data-act="finished-next"${F.loading || !page || !page.next_cursor ? ' disabled' : ''}>Next</button>
    <button type="button" class="btn sm" data-act="finished-newest"${!F.cursor && !F.previous.length ? ' disabled' : ''}>Newest</button></nav>`;
  const bar = `<div class="jfilters jfilters-one"><span>Search</span><span class="jrow"><input id="queue-filter" type="search" value="${esc(h.state.q.text)}" placeholder="Search jobs, PRs, runners, labels" aria-label="Search completed jobs" autocomplete="off" spellcheck="false" maxlength="256">${pager}</span></div>`;
  const error = F.error ? `<p class="jwarn">Completed jobs could not be refreshed: ${esc(F.error)} <button type="button" class="btn sm" data-act="finished-retry">Retry</button></p>` : '';
  const d = h.d(), items = page?.items || [];
  // Run and PR numbers are per repository: name the repository whenever the jobs shown mix them.
  const multi = !!d?.multi || new Set(items.map(f => f.repo).filter(Boolean)).size > 1;
  const prCell = f => !multi || !f.repo ? prLink(h, f)
    : `<span class="mono" title="${esc(f.repo)}">${esc(R.shortRepo(f.repo))}</span> ${prNumber(f) ? prLink(h, f, `#${prNumber(f)}`) : '<span class="dim">—</span>'}`;
  const rows = items.map(f => {
    const waited = n0(f.started) !== null && n0(f.ready) !== null ? f.started - f.ready : null;
    const ran = n0(f.started) !== null && n0(f.stopped) !== null ? f.stopped - f.started : null;
    return `<tr data-key="f-${esc(f.task_id)}"><td>${resultMark(h, f.status)}</td><td class="mono"><a href="${esc(taskHref(f.task_id))}">${esc(f.name)}</a></td>
      <td>${prCell(f)}</td><td>${runnerLink(h, d, f.runner, f.runner || '—')}</td>
      <td class="mono${waited > 120 ? ' warn' : ''}">${esc(waited === null ? '—' : waited < 5 ? '≤ 5 s' : mins(waited))}</td><td class="mono">${esc(mins(ran))}</td>
      <td class="mono dim">${esc(hhmm(f.stopped))} · ${esc(mins(s.generated - (n0(f.stopped) || s.generated)))} ago</td></tr>`;
  }).join('');
  const table = !page ? empty(h, 'Loading completed jobs…') : !page.items.length
    ? empty(h, page.total ? 'No completed jobs on this page. Choose Previous or Newest.' : h.state.q.text ? 'No completed jobs match the search in this window.' : 'Nothing finished in this window.')
    : `<table class="jt"><thead><tr><th>Result</th><th>Job</th><th>${multi ? 'Repository · PR' : 'PR'}</th><th>Runner</th><th>Waited</th><th>Ran</th><th>Ended</th></tr></thead><tbody>${rows}</tbody></table>`;
  return `<div class="jobs">${head}${bar}${error}${table}<p class="jnote">25 jobs per page. Older pages keep their window while the fleet refreshes; Newest returns to live results. Waited is started minus ready; under 5 s reads ≤ 5 s. Older history: Capacity › Firecracker and each job's page.</p></div>`;
}

/* ------------------------------ Failures ------------------------------ */
function renderFailures(route, h) {
  const head = h.shell.header({dest: 'jobs', sub: 'failures', title: 'Jobs', line: 'Why jobs failed, by cause and by which side broke'});
  return `<div class="jobs">${head}${window.CIFleetFailures.render(route, h.failures.state, h)}</div>`;
}

/* ------------------------------ Stats ------------------------------ */
function renderStats(route, h) {
  const head = h.shell.header({dest: 'jobs', sub: 'stats', title: 'Jobs', line: 'How finished jobs ended, over time'});
  return `<div class="jobs">${head}${window.CIFleetJobStats.render(route, h.jobStats.state, h)}</div>`;
}

/* ------------------------------ Job page ------------------------------ */
function ensureRecent(h, j) {
  const key = jobKey(j);
  const have = st.recent.get(key);
  if (have && (have.loading || Date.now() - have.at < 60000)) return have;
  const entry = {loading: true, at: Date.now(), items: have?.items || null, error: null};
  st.recent.set(key, entry);
  const q = new URLSearchParams({limit: '25', window: 'history', q: `${j.name} ${R.shortRepo(j.repo)}`});
  h.getJSON('/api/finished?' + q).then(page => {
    entry.items = (page.items || []).filter(x => x.name === j.name && x.repo === j.repo).slice(0, 6);
  }).catch(err => { entry.error = err.message; }).finally(() => { entry.loading = false; h.renderRoute(); });
  return entry;
}
function ensureJournal(h, incidentId) {
  const have = st.journal.get(incidentId);
  if (have && (have.loading || Date.now() - have.at < 30000)) return have;
  const entry = {loading: true, at: Date.now(), events: have?.events || null, error: null};
  st.journal.set(incidentId, entry);
  h.getJSON('/api/journal?' + new URLSearchParams({incident_id: incidentId, limit: '12'})).then(v => { entry.events = v.events || []; })
    .catch(err => { entry.error = err.message; }).finally(() => { entry.loading = false; h.renderRoute(); });
  return entry;
}
function ensureScheduler(h) {
  if (!h.scheduler || Date.now() - st.schedAt < 10000) return;
  st.schedAt = Date.now();
  h.scheduler.poll('overview').then(h.renderRoute);
}
const EVENT_WORDS = {
  incident_opened: 'Incident opened', incident_cleared: 'Incident cleared', evidence_changed: 'Evidence changed',
  control_request_observed: 'Control requested', control_queued_volatile: 'Control queued', control_offered_unacknowledged: 'Control offered to the agent',
  agent_result_observed: 'Agent reported a result', automatic_recovery_refused: 'Automatic recovery refused',
};
function journalRows(h, s, d, j, inc) {
  const esc = h.esc, rows = [];
  for (const a of inflightFor(h, d, [...(j.offline || []).map(o => o.runner), ...(j.eligible || []), j.runner].filter(Boolean))) {
    rows.push([a.requested_at, `<span class="dr" aria-hidden="true"></span> ${esc(a.title)} by ${esc(a.actor || '—')} · <a class="mono" href="${esc(window.CIFleetShell.entityHref('action', a.action_id))}">${esc(a.short_id || a.action_id)}</a><div class="pend">${esc(a.state_text || 'outcome not observed')}</div>`]);
  }
  if (inc) {
    const J = ensureJournal(h, inc.id);
    for (const e of J.events || []) {
      if (e.action_id && rows.some(r => r[1].includes(esc(e.action_id)))) continue;
      const words = EVENT_WORDS[e.kind] || String(e.kind || '').replace(/_/g, ' ');
      rows.push([e.observed_at, `${esc(words.charAt(0).toUpperCase() + words.slice(1))}${e.actor ? ` · ${esc(e.actor)}` : ''}${e.action_id ? ` · <a class="mono" href="${esc(window.CIFleetShell.entityHref('action', e.action_id))}">a-${esc(e.action_id.slice(0, 6))}</a>` : ''}`]);
    }
  }
  const queued = j.wait_from ?? j.ready;
  if (n0(queued) !== null) rows.push([queued, `Job queued${j.class === 'offline_only' ? '; no runner online for its labels' : ''}${j.wait_exact === false || j.ready_exact === false ? ' (at the latest)' : ''}`]);
  if (n0(j.started) !== null) rows.push([j.started, `Started on ${esc(j.runner || 'a runner')}`]);
  if (n0(j.stopped) !== null) rows.push([j.stopped, `Ended: ${esc(j.status || '—')}`]);
  rows.sort((a, b) => (n0(b[0]) || 0) - (n0(a[0]) || 0));
  return rows.length ? `<div class="jjournal">${rows.map(([t, html]) => `<div><span class="mono dim">${esc(hhmm(t))}</span><span>${html}</span></div>`).join('')}</div>` : empty(h, 'Nothing recorded for this job yet.');
}
function labelTable(h, d, j) {
  const runners = d.runners || [];
  const rows = (j.runs_on || []).map(l => {
    const has = runners.filter(r => (r.labels || []).includes(l));
    const status = !has.length ? '<span class="bad">×</span> missing: no runner carries it'
      : has.length === 1 ? `<span class="ok">✓</span> matched by ${h.esc(has[0].name)} only` : '<span class="ok">✓</span> matched';
    return `<tr><td class="mono">${h.esc(l)}</td><td class="mono">${has.length} of ${runners.length} runners</td><td>${status}</td></tr>`;
  }).join('');
  return rows ? `<table class="jt"><thead><tr><th>Requested label</th><th>Matched by</th><th>Status</th></tr></thead><tbody>${rows}</tbody></table>` : empty(h, 'No labels recorded for this job.');
}
function startControl(h, d, s, runner) {
  const item = (attention(h)?.items || []).find(i => i.control?.action === 'start_vm' && i.control.runner === runner.name);
  if (item) return item.control;
  const host = (s.hosts || []).find(x => x.name === hostOf(d, runner.name));
  const vm = (host?.vms || []).find(v => v.name === runner.vm && (v.controls || []).includes('start_vm'));
  return vm ? {action: 'start_vm', target: vm.name, runner: runner.name} : null;
}
function runnerStateCell(h, d, s, r, j) {
  const esc = h.esc;
  let word, glyph, tone;
  if (!r.online) { glyph = '◆'; tone = 'orange'; word = `offline${r.offline_reason ? ', ' + r.offline_reason : ''}`; }
  else if (r.draining || r.paused) { glyph = '‖'; tone = 'grey'; word = r.busy ? 'busy, drain requested' : 'drained'; }
  else if (r.busy) { glyph = '●'; tone = 'blue'; const b = (j.busy || []).find(x => x.runner === r.name); word = `busy${b?.job ? ' · ' + b.job : ''}${n0(b?.eta) !== null ? ` · free about ${hhmm(b.eta)}` : ''}`; }
  else { glyph = '○'; tone = 'blue'; word = 'online, idle'; }
  const flight = inflightFor(h, d, [r.name]).map(a => `<div class="pend"><span class="dr" aria-hidden="true"></span> ${esc(a.action === 'start_vm' ? 'start' : a.action)} requested ${esc(hhmm(a.requested_at))} <a class="mono" href="${esc(window.CIFleetShell.entityHref('action', a.action_id))}">${esc(a.short_id || '')}</a></div>`).join('');
  return `<span class="${tone}">${glyph}</span> ${esc(word)}${flight}`;
}
function eligibleTable(h, d, s, j, runnersHere) {
  const esc = h.esc;
  const rows = runnersHere.map(r => {
    const ctl = !r.online ? startControl(h, d, s, r) : null;
    const pending = inflightFor(h, d, [r.name]).length;
    const action = ctl && !pending ? `<button type="button" class="btn primary sm" data-act="jobs-start" data-runner="${esc(r.name)}">Review start</button>`
      : !r.online ? `<a class="btn sm" href="${esc(runnerHref(hostOf(d, r.name), r.name))}">Open runner</a>` : '';
    const have = (r.labels || []).filter(l => (j.runs_on || []).includes(l)).length;
    return `<tr data-key="el-${esc(r.name)}"><td>${runnerLink(h, d, r.name, r.name)}</td><td>${r.cloud ? 'AWS' : hostLink(h, hostOf(d, r.name))}</td><td>${runnerStateCell(h, d, s, r, j)}</td>
      <td class="mono">${have} of ${(j.runs_on || []).length}</td><td class="r">${action}</td></tr>`;
  }).join('');
  return `<table class="jt"><thead><tr><th>Runner</th><th>Host</th><th>State</th><th>Labels</th><th><span class="sr">Action</span></th></tr></thead><tbody>${rows}</tbody></table>`;
}
function closest(h, d, j) {
  const need = j.runs_on || [];
  const esc = h.esc, m = v => `<span class="mono">${esc(v)}</span>`;
  if ((j.closest || []).length) return j.closest.map(c => `${m(c.runner)} has ${esc(c.has)} of ${need.length}, missing ${(c.missing || []).map(m).join(', ') || 'none'}`).join('; ') + '.';
  const rest = (d.runners || []).filter(r => !eligibleFor(r, need));
  if (!rest.length) return 'Every registered runner is eligible.';
  const best = Math.max(0, ...rest.map(r => need.filter(l => (r.labels || []).includes(l)).length));
  const top = rest.filter(r => need.filter(l => (r.labels || []).includes(l)).length === best);
  const missing = need.filter(l => !top.some(r => (r.labels || []).includes(l)));
  const matched = need.filter(l => top.every(r => (r.labels || []).includes(l)));
  return `None carry ${missing.map(m).join(', ') || 'all of them'}. ${best ? `${top.length === 1 ? 'Runner' : 'Runners'} ${top.map(r => m(shortRunner(r.name))).join(', ')} match only ${matched.map(m).join(', ')}.` : 'No other runner matches any requested label.'}`;
}
function blockedBehind(h, s, d, j) {
  const esc = h.esc;
  const pr = (s.prs || []).find(p => p.repo === j.repo && String(p.number) === prNumber(j));
  const parts = [];
  if (pr) {
    const c = pr.checks || {};
    parts.push(`${prLink(h, j, `${pr.repo} #${pr.number}`)} ${esc(pr.title || '')} · ${c.green ? 'GO' : 'NO-GO'}${n0(c.total) ? ` · required checks <span class="mono">${esc(c.passed ?? 0)} of ${esc(c.total)}</span>` : ''}.`);
  }
  const deps = (d.blocked || []).filter(x => x.repo === j.repo && x.run_id === j.run_id && (x.needs || []).includes(j.name));
  if (deps.length) parts.push(`Waits on it: ${deps.map(x => `<a class="mono" href="${esc(waitHref(x.job_id))}">${esc(x.name)}</a>`).join(', ')}.`);
  const same = allJobs(d).waiting.filter(x => x !== j && x.pool && x.pool === j.pool && x.class !== 'blocked');
  if (same.length) parts.push(`Also waiting for this pool: ${same.map(x => `<a class="mono" href="${esc(waitHref(x.job_id))}">${esc(x.name)}</a> ${prLink(h, x)}`).join(', ')}.`);
  return parts.length ? `<p class="jline">${parts.join(' ')}</p>` : empty(h, 'Nothing else is waiting on this job.');
}
function recentTable(h, d, items, ranOf) {
  const esc = h.esc;
  if (!items.length) return null;
  return `<table class="jt"><thead><tr><th>Result</th><th>Run</th><th>Runner</th><th>Waited</th><th>Ran</th><th>Ended</th></tr></thead><tbody>${items.map(r => {
    const waited = n0(r.started) !== null && n0(r.ready) !== null ? r.started - r.ready : null;
    return `<tr data-key="rr-${esc(r.task_id)}"><td>${resultMark(h, r.status)}</td><td class="mono"><a href="${esc(taskHref(r.task_id))}">${esc(r.run_index ?? '—')}</a></td><td>${runnerLink(h, d, r.runner, r.runner || '—')}</td>
      <td class="mono">${esc(waited === null ? '—' : waited < 5 ? '≤ 5 s' : mins(waited))}</td><td class="mono">${esc(mins(ranOf(r)))}</td><td class="mono dim">${esc(wdClock(r.stopped))}</td></tr>`;
  }).join('')}</tbody></table>`;
}
const ranOf = r => n0(r.started) !== null && n0(r.stopped) !== null ? r.stopped - r.started : null;
/* The Firecracker action: "Prefer a host" (an exact queued attempt) or "Clear preference". */
function preferControl(h, j) {
  const S = window.CIFleetScheduler, sched = h.scheduler?.state;
  const data = sched?.view?.controller;
  const fc = !!(S.exact(j) && sched?.view?.repo === j.repo && !j.task_id);
  if (!fc) return `<button type="button" class="btn" disabled title="Not a Firecracker job: the dispatcher places only exact queued attempts in ${h.esc(sched?.view?.repo || 'its configured repository')}">⋯ Prefer a host</button>`;
  const pref = data?.preference && S.exact(j) && ['repo', 'repo_id', 'job_id', 'run_id', 'attempt'].every(k => data.preference[k] === j[k]);
  if (pref) return `<button type="button" class="btn" data-act="jobs-clear-pref" data-repo="${h.esc(j.repo)}" data-job="${h.esc(j.job_id)}">Clear preference (${h.esc(data.preference.host)})</button>`;
  const hosts = (data?.hosts || []).filter(x => x.enrolled && x.enabled && x.drain === 'none');
  if (!hosts.length) return '<button type="button" class="btn" disabled title="No enrolled Firecracker host admits new placements">⋯ Prefer a host</button>';
  return `<span class="jprefer"><select id="jobs-prefer-host" aria-label="Preferred host">${hosts.map(x => `<option value="${h.esc(x.name)}"${st.prefer === x.name ? ' selected' : ''}>${h.esc(x.name)}</option>`).join('')}</select><button type="button" class="btn" data-act="jobs-prefer" data-repo="${h.esc(j.repo)}" data-job="${h.esc(j.job_id)}">Prefer a host</button></span>`;
}
function renderWaitingPage(h, s, d, j) {
  const esc = h.esc;
  ensureScheduler(h);
  const inc = incidentOf(h, j);
  const runners = d.runners || [];
  const elig = runners.filter(r => eligibleFor(r, j.runs_on)).sort((a, b) => (a.online - b.online) || a.name.localeCompare(b.name));
  const hint = s.overflow?.jobs?.[String(j.job_id)]?.text;
  const pool = (s.pools || []).find(p => p.name === j.pool);
  const poolWait = pool?.stats?.wait?.p50;
  const recent = ensureRecent(h, j);
  const p50 = median((recent.items || []).map(ranOf));
  const placement = placementOf(h, d, j);
  const head = `<div class="jcrumb"><a href="${esc(listHref())}">Jobs</a> / <span class="mono">${esc(j.name)}</span></div>
    <div class="jtitle"><h1 class="mono">${esc(j.name)}</h1>${classChip(h, j.class)}</div>
    <div class="jhead"><div class="jmeta">${j.class === 'blocked' ? 'blocked' : `waiting <span class="mono">${esc(mins(j.waited))}</span>`} · ${esc(j.repo || '')} ${prLink(h, j, prNumber(j) ? '#' + prNumber(j) : '')} · run <span class="mono">${esc(j.run_index ?? '—')}</span>${n0(j.attempt) !== null ? ` · attempt <span class="mono">${esc(j.attempt)}</span>` : ''} · workflow <span class="mono">${esc(j.workflow || '—')}</span></div>
      <div class="jbtns">${n0(j.run_id) !== null ? `<button type="button" class="btn danger" data-act="jobs-cancel" data-repo="${esc(j.repo)}" data-job="${esc(j.job_id)}">${esc(R.cancelLabel(j))}</button>` : ''}
        <button type="button" class="btn" data-act="jobs-copy-why" data-repo="${esc(j.repo)}" data-job="${esc(j.job_id)}">Copy why</button>${forgeBtn(h, j)}${preferControl(h, j)}</div></div>`;
  const incLine = (inc || hint) ? `<div class="jinline">${inc ? `<span class="dim">Incident</span><a class="jchip orange" href="${esc(window.CIFleetShell.entityHref('incident', inc.id))}"><span class="g">◆</span> ${esc(String(inc.item.title || 'incident').replace(/`/g, ''))}</a>` : ''}${hint ? `<span class="dim">Overflow</span><span>${esc(hint.charAt(0).toUpperCase() + hint.slice(1))}.</span>` : ''}</div>` : '';
  const left = `${lbl(h, j.class === 'blocked' ? 'Why it is blocked' : 'Why it is waiting')}<p class="jlead">${explain(h, d, j)}</p>${labelTable(h, d, j)}
    ${lbl(h, `Eligible runners · ${elig.length} of ${runners.length}`)}${elig.length ? eligibleTable(h, d, s, j, elig) : empty(h, 'No registered runner has all of these labels.')}
    ${lbl(h, 'Closest other runners')}<p class="jline">${closest(h, d, j)}</p>${incLine}
    ${lbl(h, 'Blocked behind this job')}${blockedBehind(h, s, d, j)}
    ${lbl(h, 'Recent runs of this job', p50 ? `<span class="mono">p50 ${esc(mins(p50))}</span>` : '')}${recentTable(h, d, recent.items || [], ranOf) || empty(h, recent.loading ? 'Loading recent runs…' : recent.error ? `Recent runs unavailable: ${recent.error}` : 'No earlier run of this job is recorded.')}`;
  const right = `${lbl(h, 'Facts')}${facts(h, [
    ['Pool', poolLink(h, j.pool)], ['Class', esc(whyOf(j.class)[1])],
    ['Catalog definition', `<a class="mono" href="#settings/catalog" title="Opens the catalog of job definitions">${esc(`${j.pool || '—'} / ${j.name}`)}</a>`],
    ['Placement', placement === 'overflow' ? 'Overflow (AWS)' : placement === 'firecracker' ? 'Firecracker' : 'Runner (not Firecracker)'],
    ['Repository', esc(j.repo || '—')],
    ['Queued', esc(dayClock(j.wait_from ?? j.ready)) + (j.wait_exact === false ? ' <span class="dim">(at the latest)</span>' : '')],
    j.class !== 'blocked' ? ['Waited', `<span class="mono">${esc(mins(j.waited))}</span> so far${n0(poolWait) !== null ? `; p50 wait for this pool ${esc(mins(poolWait))}` : ''}`] : ['Needs', (j.needs || []).map(x => `<span class="mono">${esc(x)}</span>`).join(', ') || '—'],
    (j.flags || []).length ? ['Flags', esc(j.flags.join(', ').replace(/_/g, ' '))] : null,
    (j.notes || []).length ? ['Notes', esc(j.notes.join(' · '))] : null,
  ])}
    ${lbl(h, 'Journal · this job', `<a href="${esc(inc ? '#journal/incident/' + enc(inc.id) : '#journal')}">Open</a>`)}${journalRows(h, s, d, j, inc)}`;
  return `<div class="jobs jpage">${head}<div class="jcols"><div>${left}</div><div>${right}</div></div></div>`;
}

/* Charts: the job's cgroup CPU and memory, and its host's CPU by source (§3 Jobs: "cgroup charts, host CPU"). */
const CH = {x0: 44, x1: 548, y0: 150, hh: 132};
function niceMax(v) { if (!(v > 0)) return 1; const p = 10 ** Math.floor(Math.log10(v)); for (const m of [1, 2, 3, 4, 6, 8, 10]) if (v <= m * p) return m * p; return 10 * p; }
const tick = v => String(+v.toFixed(2));
function chart(h, o, body) {
  const T = Math.max(1, o.T), X = t => CH.x0 + (t / T) * (CH.x1 - CH.x0), Y = v => CH.y0 - Math.min(1.05, Math.max(0, v / o.yMax)) * CH.hh;
  let g = '';
  for (let i = 0; i <= 4; i++) g += `<line class="${i ? 'grid' : 'axis'}" x1="${CH.x0}" y1="${CH.y0 - CH.hh * i / 4}" x2="${CH.x1}" y2="${CH.y0 - CH.hh * i / 4}"/><text x="${CH.x0 - 6}" y="${CH.y0 - CH.hh * i / 4 + 4}" text-anchor="end">${tick(o.yMax * i / 4)}</text>`;
  const step = [30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 14400, 43200].find(sz => T / sz <= 6) || 86400;
  for (let t = 0; t <= T + 0.1; t += step) g += `<text x="${X(t).toFixed(1)}" y="${CH.y0 + 16}" text-anchor="middle">${esc0(mins(t))}</text>`;
  const caps = (o.caps || []).map(c => `<line class="cap" x1="${CH.x0}" y1="${Y(c.v).toFixed(1)}" x2="${CH.x1}" y2="${Y(c.v).toFixed(1)}"/><text class="capt" x="${CH.x1}" y="${(Y(c.v) - 5).toFixed(1)}" text-anchor="end">${h.esc(c.label)}</text>`).join('');
  return `<svg class="jchart" role="img" aria-label="${h.esc(o.aria)}" viewBox="0 0 560 172" preserveAspectRatio="xMidYMid meet">${g}${body(X, Y)}${caps}</svg>`;
}
const esc0 = s => String(s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const pts = (xs, vs, X, Y) => xs.map((t, i) => `${X(t).toFixed(1)},${Y(vs[i]).toFixed(1)}`).join(' ');
function usageCharts(h, usage) {
  const series = (key, scale = 1) => { const u = usage.filter(x => n0(x.ts) !== null && n0(x[key]) !== null); return {xs: u.map(x => x.ts), vs: u.map(x => x[key] / scale), last: u[u.length - 1]}; };
  const one = (title, key, scale, unit, capKey) => {
    const S = series(key, scale);
    if (S.xs.length < 2) return `<div class="jchartbox">${lbl(h, title)}${empty(h, S.xs.length ? 'One sample so far; the chart needs two.' : `No ${title.toLowerCase()} samples recorded for this job.`)}</div>`;
    const t0 = S.xs[0], xs = S.xs.map(t => t - t0), T = xs[xs.length - 1];
    const cap = n0(S.last?.[capKey]) ? S.last[capKey] / scale : 0;
    const yMax = niceMax(Math.max(...S.vs, cap) * 1.05);
    const svg = chart(h, {T, yMax, caps: cap ? [{v: cap, label: `cap ${tick(cap)} ${unit}`}] : [], aria: `${title} over ${mins(T)}: peak ${tick(Math.max(...S.vs))} ${unit}${cap ? ` of a ${tick(cap)} ${unit} cap` : ''}.`},
      (X, Y) => `<polygon class="area" points="${X(0).toFixed(1)},${CH.y0} ${pts(xs, S.vs, X, Y)} ${X(T).toFixed(1)},${CH.y0}"/><polyline class="line" points="${pts(xs, S.vs, X, Y)}"/>`);
    return `<div class="jchartbox">${lbl(h, title, `<span class="mono">peak ${esc0(tick(Math.max(...S.vs)))} ${unit}</span>`)}${svg}</div>`;
  };
  const oom = Math.max(0, ...usage.map(u => n0(u.oom_kills) || 0)), thr = Math.max(0, ...usage.map(u => n0(u.throttled_pct) || 0)), swap = Math.max(0, ...usage.map(u => n0(u.swap) || 0));
  const extra = usage.length ? `<p class="jline mono small">${usage.length} samples · max throttling ${Math.round(thr)}% · peak swap ${(swap / GIB).toFixed(1)} GiB · ${oom ? `<span class="bad">× ${oom} OOM kill${oom === 1 ? '' : 's'}</span>` : 'no OOM kills'}</p>` : '';
  return `<div class="jcharts">${one('CPU cores', 'cpu', 1, 'cores', 'cpu_cap')}${one('Memory', 'mem', GIB, 'GiB', 'mem_cap')}</div>${extra}`;
}
function hostChart(h, hu, host) {
  const u = hu.filter(x => n0(x.ts) !== null && x.cpu_by);
  if (u.length < 2) return empty(h, `No load samples from ${host || 'the host'} around this job.`);
  const t0 = u[0].ts, xs = u.map(x => x.ts - t0), T = xs[xs.length - 1];
  const ci = u.map(x => n0(x.cpu_by.ci) || 0), px = u.map(x => n0(x.cpu_by.plurx) || 0), ot = u.map(x => n0(x.cpu_by.other) || 0);
  const l2 = ci.map((v, i) => v + px[i]), l3 = l2.map((v, i) => v + ot[i]), zero = ci.map(() => 0);
  const band = (X, Y, lo, hi, cls) => `<polygon class="${cls}" points="${pts(xs, hi, X, Y)} ${xs.map((t, i) => `${X(xs[xs.length - 1 - i]).toFixed(1)},${Y(lo[lo.length - 1 - i]).toFixed(1)}`).join(' ')}"/>`;
  const last = u.length - 1;
  const svg = chart(h, {T, yMax: niceMax(Math.max(...l3, 1) * 1.05), aria: `${host} CPU in cores by source: CI ${ci[last].toFixed(1)}, plurx ${px[last].toFixed(1)}, other ${ot[last].toFixed(1)} at the last sample.`},
    (X, Y) => band(X, Y, zero, ci, 'b-ci') + band(X, Y, ci, l2, 'b-px') + band(X, Y, l2, l3, 'b-ot'));
  return `<div class="jchartbox">${svg}<p class="jlegend small"><span><i class="b-ci"></i>CI jobs ${ci[last].toFixed(1)}</span><span><i class="b-px"></i>plurx ${px[last].toFixed(1)}</span><span><i class="b-ot"></i>other ${ot[last].toFixed(1)}</span><span class="mono">total ${l3[last].toFixed(1)} cores</span></p></div>`;
}
function renderTaskPage(route, h, s, d, found) {
  const esc = h.esc, J = h.state.job;
  const back = `<div class="jcrumb"><a href="${esc(listHref())}">Jobs</a> / <span class="mono">${esc(route.id)}</span></div>`;
  if (!J || (!J.data && !J.error)) return `<div class="jobs jpage">${back}${empty(h, 'Loading job…')}</div>`;
  const task = J.data?.task || {};
  if (!task.task_id) {
    const seen = found.live;
    return `<div class="jobs jpage">${back}${empty(h, J.error ? `Could not load job ${route.id}: ${J.error}` : seen ? `${seen.name}: the collector has not recorded task ${route.id} yet; it appears here within a few seconds.` : `Job ${route.id} is not known to the collector: not waiting, running or recorded.`)}</div>`;
  }
  const {recent = [], usage = [], host_usage = []} = J.data;
  const terminal = TERMINAL.has(task.status);
  const live = terminal ? null : d.runningByTask.get(task.task_id);
  const j = {...task, ...(live || {}), status: task.status, run_index: task.run_index ?? live?.run_index, pr: task.pr || live?.pr, workflow: task.workflow || live?.workflow};
  const runner = d.runnerBy.get(task.runner);
  const host = hostOf(d, task.runner);
  const waited = n0(task.started) !== null && n0(task.ready) !== null ? task.started - task.ready : null;
  const end = terminal ? (task.stop_exact ? task.stopped : null) : s.generated;
  const measured = n0(task.started) !== null && n0(end) !== null;
  const elapsed = measured ? Math.max(0, end - task.started) : n0(live?.elapsed);
  // The snapshot's elapsed is a lower bound when it could not see the start exactly.
  const elapsedText = (!measured && elapsed !== null && live?.elapsed_exact === false ? '≥ ' : '') + mins(elapsed);
  const p50 = n0(live?.p50) || median(recent.map(ranOf));
  const chip = task.status === 'running' ? plainChip(h, 'Running', 'blue', '●') : task.status === 'success' ? plainChip(h, 'Succeeded', 'blue', '✓')
    : task.status === 'failure' ? plainChip(h, 'Failed', 'orange', '×') : plainChip(h, task.status || 'unknown', 'grey', '–');
  const drainable = !terminal && runner && (runner.controls || []).includes('drain');
  const head = `<div class="jcrumb"><a href="#jobs${terminal ? '/finished' : ''}">Jobs</a> / <span class="mono">${esc(task.name)}</span></div>
    <div class="jtitle"><h1 class="mono">${esc(task.name)}</h1>${chip}</div>
    <div class="jhead"><div class="jmeta">${terminal ? `ran <span class="mono">${esc(elapsedText)}</span>` : `running <span class="mono">${esc(elapsedText)}</span>`} · ${esc(task.repo || '')} ${prLink(h, j, prNumber(j) ? '#' + prNumber(j) : '')} · run <span class="mono">${esc(j.run_index ?? '—')}</span>${n0(task.attempt) !== null ? ` · attempt <span class="mono">${esc(task.attempt)}</span>` : ''} · workflow <span class="mono">${esc(j.workflow || '—')}</span></div>
      <div class="jbtns">${!terminal && n0(task.run_id) !== null ? `<button type="button" class="btn danger" data-act="jobs-cancel-task" data-task="${esc(task.task_id)}">${esc(R.cancelLabel(j, ' (all jobs)'))}</button>` : ''}
        ${drainable ? `<button type="button" class="btn" data-act="jobs-drain" data-task="${esc(task.task_id)}">Drain ${esc(shortRunner(runner.name))} after this job</button>` : ''}${forgeBtn(h, j, 'Open logs in Forgejo')}</div></div>`;
  const scale = Math.max((p50 || 0) * 1.25, (elapsed || 0) * 1.05, 1);
  const progress = `${lbl(h, terminal ? 'Run' : 'Progress')}<div class="jprog"><div><span class="dim small">${terminal ? 'Ran' : 'Elapsed'}</span><b class="mono">${esc(elapsedText)}</b></div><div><span class="dim small">p50</span><b class="mono">${esc(p50 ? mins(p50) : '—')}</b></div>${!terminal && p50 && n0(task.started) !== null ? `<div><span class="dim small">ETA</span><b class="mono">≈ ${esc(hhmm(task.started + p50))}</b></div>` : ''}<div><span class="dim small">Waited</span><b class="mono">${esc(waited === null ? '—' : waited < 5 ? '≤ 5 s' : mins(waited))}</b></div></div>
    ${p50 && !terminal ? `<div class="jprogbar" role="img" aria-label="${esc(`${elapsedText} elapsed, p50 ${mins(p50)}`)}"><i style="width:${Math.min(100, (elapsed || 0) / scale * 100).toFixed(1)}%"></i><b style="left:${(p50 / scale * 100).toFixed(1)}%" title="p50"></b></div>` : ''}`;
  const labels = task.runs_on?.length ? task.runs_on : live?.runs_on || [];
  const elig = labels.length ? (d.runners || []).filter(r => eligibleFor(r, labels)) : [];
  elig.sort((a, b) => (b.name === task.runner) - (a.name === task.runner) || (b.online - a.online) || a.name.localeCompare(b.name));
  const ranHere = `${lbl(h, 'Why it ran here')}<p class="jlead">${runner ? `${runnerLink(h, d, task.runner, task.runner)}${host && !runner.cloud ? ` on ${hostLink(h, host)}` : runner.cloud ? ' (AWS overflow)' : ''}` : esc(task.runner || 'An unrecorded runner')} took it${waited === null ? '' : waited < 5 ? ' ≤ 5 s after it was ready' : ` after it waited ${esc(mins(waited))}`}. Forgejo assigns a job to an eligible runner that polls for work.</p>
    ${labels.length ? labelTable(h, d, {runs_on: labels}) : empty(h, 'The collector recorded no requested labels for this task.')}
    ${elig.length ? `<table class="jt"><thead><tr><th>Eligible runner</th><th>Host</th><th>Now</th></tr></thead><tbody>${elig.map(r => `<tr data-key="er-${esc(r.name)}"><td>${runnerLink(h, d, r.name, r.name)}${r.name === task.runner ? ' <span class="dim small">ran this job</span>' : ''}</td><td>${r.cloud ? 'AWS' : hostLink(h, hostOf(d, r.name))}</td><td>${r.online ? (r.busy ? '<span class="blue">●</span> busy' : '<span class="blue">○</span> idle') : `<span class="orange">◆</span> offline${r.offline_reason ? ', ' + esc(r.offline_reason) : ''}`}</td></tr>`).join('')}</tbody></table>` : ''}`;
  const left = `${progress}${ranHere}${lbl(h, "Resources · this job's cgroup")}${usageCharts(h, usage)}
    ${lbl(h, `Host CPU while it ran · ${host || task.runner || '—'}`)}${hostChart(h, host_usage, host)}
    ${lbl(h, 'Recent runs of this job', p50 ? `<span class="mono">p50 ${esc(mins(p50))}</span>` : '')}${recentTable(h, d, recent.slice(0, 10), ranOf) || empty(h, 'No earlier run of this job is recorded.')}`;
  const u = usageOf(live || {});
  const right = `${lbl(h, 'Facts')}${facts(h, [
    ['Pool', poolLink(h, live?.pool)], ['Runner', runnerLink(h, d, task.runner, task.runner || '—')], ['Host', runner?.cloud ? 'AWS overflow' : hostLink(h, host)],
    ['Placement', runner?.cloud ? 'Overflow (AWS)' : 'Runner'], ['Repository', esc(task.repo || '—')],
    ['Queued', esc(dayClock(task.ready))], ['Started', esc(dayClock(task.started))], terminal ? ['Ended', esc(dayClock(task.stopped))] : null,
    ['Task · job', `<span class="mono">${esc(task.task_id)} · ${esc(task.job_id ?? '—')}</span>`],
    !terminal && (n0(u.cpu) !== null || n0(u.rss) !== null) ? ['Now', esc([n0(u.cpu) !== null ? `${Number(u.cpu).toFixed(1)} cores` : '', n0(u.rss) !== null ? `${(u.rss / GIB).toFixed(1)} GiB` : ''].filter(Boolean).join(' · '))] : null,
  ])}${lbl(h, 'Journal · this job', '<a href="#journal">Open</a>')}${journalRows(h, s, d, {...j, runner: task.runner}, null)}`;
  return `<div class="jobs jpage">${head}<div class="jcols"><div>${left}</div><div>${right}</div></div></div>`;
}
function renderJobPage(route, h) {
  const s = h.snap(), d = h.d();
  if (!s || !d) return `<div class="jobs jpage"><div class="jcrumb"><a href="#jobs">Jobs</a></div>${empty(h, 'Loading…')}</div>`;
  const found = findJob(h, d, route.id, route.idKind);
  if (found.kind === 'waiting') return renderWaitingPage(h, s, d, found.job);
  const back = `<div class="jcrumb"><a href="${h.esc(listHref())}">Jobs</a> / <span class="mono">job ${h.esc(route.id)}</span></div>`;
  if (found.kind === 'started') {
    // It started while this page was open (or the link was to a waiting job): go to its task.
    const href = taskHref(found.started.task_id);
    if (typeof location !== 'undefined' && location.hash === waitHref(route.id)) location.replace(href);
    return `<div class="jobs jpage">${back}<p class="jlead">${h.esc(found.started.name || 'This job')} has started. <a href="${h.esc(href)}">Open its run${found.started.runner ? ' on ' + h.esc(found.started.runner) : ''}</a>.</p></div>`;
  }
  if (found.kind === 'gone') return `<div class="jobs jpage">${back}${empty(h, `Job ${route.id} is not waiting or running now; it may have finished.`)}<p><a href="#jobs/finished">Finished jobs</a></p></div>`;
  return renderTaskPage(route, h, s, d, found);
}

/* ------------------------------ the module ------------------------------ */
function liveJob(h, el) {
  const {running, waiting} = allJobs(h.d());
  return [...waiting, ...running].find(j => String(j.job_id) === el.dataset.job && j.repo === el.dataset.repo) || null;
}
function taskJob(h, el) {
  const t = h.state.job?.data?.task;
  if (!t || String(t.task_id) !== el.dataset.task) return null;
  const live = h.d()?.runningByTask.get(t.task_id);
  return {...t, ...(live || {}), run_index: t.run_index ?? live?.run_index};
}
function render(route, h) {
  if (route.sub === 'failures') return renderFailures(route, h);
  if (route.sub === 'stats') return renderStats(route, h);
  if (route.sub === 'finished') return renderFinished(route, h);
  if (!h.snap() || !h.d()) return `<div class="jobs">${h.shell.header({dest: 'jobs', sub: 'active', title: 'Jobs'})}${empty(h, 'Loading…')}</div>`;
  if (route.id) return renderJobPage(route, h);
  return renderActive(route, h);
}
/* The selection changed: record it in the address and draw again. */
function changed(h) { h.setQuery?.(LIST, F.format(st.f, SHAPE)); h.renderRoute(); F.syncSearch(st.f); }
st.f = F.blank(SHAPE);
window.CIFleetPages.jobs = {
  render,
  onRoute(route, h) {
    st.closed = false;
    if (route.id) st.schedAt = 0; // a job page keeps the list's selection for its way back
    else if (!route.sub || route.sub === 'active') readAddress(route);
  },
  act: {
    ...Object.fromEntries(F.ACTS.map(name => [name, (el, h) => { if (F.handle(name, el.dataset, SHAPE, st.f, st.ui)) changed(h); }])),
    'jobs-expand'(el, h) { if (!st.exp) st.exp = new Set(); if (!st.exp.delete(el.dataset.v)) st.exp.add(el.dataset.v); h.renderRoute(); },
    'jobs-only-pool'(el, h) { st.f.pick.pool = [el.dataset.v]; st.f.group = 'none'; changed(h); },
    'jobs-select'(el, h, e) {
      if (e.target.closest('a, button, summary, details, select, input')) return; // a link or menu inside the row keeps its own meaning
      st.sel = el.dataset.sel; st.closed = false; h.renderRoute();
    },
    'jobs-close'(el, h) { st.sel = ''; st.closed = true; h.renderRoute(); },
    'jobs-cancel'(el, h) { const j = liveJob(h, el); if (j) cancelSheet(h, j); else h.toast('That job is no longer live.', 'err'); },
    'jobs-cancel-task'(el, h) { const j = taskJob(h, el); if (j) cancelSheet(h, j); },
    'jobs-drain'(el, h) {
      const j = taskJob(h, el), r = j && h.d()?.runnerBy.get(j.runner);
      if (r) drainSheet(h, r, j);
    },
    'jobs-start'(el, h) {
      const d = h.d(), r = d?.runnerBy.get(el.dataset.runner), ctl = r && startControl(h, d, h.snap(), r);
      if (ctl) startSheet(h, d, r.name, ctl); else h.toast('This runner has no start control right now.', 'err');
    },
    'jobs-copy-why'(el, h) {
      const j = liveJob(h, el);
      if (j) h.copyText(whyText(h, j)).then(ok => h.toast(ok ? 'Copied the diagnosis to the clipboard.' : 'Could not copy; select the text manually.', ok ? 'ok' : 'err'));
    },
    'jobs-prefer'(el, h) {
      const j = liveJob(h, el), host = document.getElementById('jobs-prefer-host')?.value;
      if (j && host) schedulerSheet(h, 'prefer', j, host);
    },
    'jobs-clear-pref'(el, h) { const j = liveJob(h, el); if (j) schedulerSheet(h, 'clear', j); },
  },
  input(e, h) {
    if (e.target.id === 'filter-search') { st.f.text = e.target.value.slice(0, 256); changed(h); return true; }
    return false;
  },
  change(e, h) {
    if (e.target.id === 'jobs-prefer-host') { st.prefer = e.target.value; return true; }
    return false;
  },
};
/* Pure pieces, for tests. */
window.CIFleetPages.jobs.pure = {mins, whyOf, WHY, explain, whyText, findJob, placementOf, poolGroups, runGroups, spec};
})();
