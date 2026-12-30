'use strict';
/* Fleet destination (docs/web/DESIGN.md; renderings S2,S2b in docs/web/renderings/png; styles in page-<dest>.css).
 *
 * Page-module contract (see app.js renderRoute):
 *   window.CIFleetPages.fleet = {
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
 * Fleet owns hosts, runners, runner VMs, drift findings and every service-state action
 * (DESIGN.md §2.3–2.4). Four pages:
 *   #fleet[/host/<name>]   Hosts: the host list and the one canonical host page
 *   #fleet/runners         Runners: every registration, its service state, recovery cover and hygiene
 *   #fleet/runner/<id>     the one canonical runner page (name, Forgejo id or guarded resource id);
 *                          it absorbs the guarded-recovery drill-in (ui/recovery.js sections)
 *   #fleet/drift[/<id>]    Drift: findings, stale registrations, runner hygiene
 * Service state has two verbs, Cordon and Drain, and Resume undoes either, at runner and host scope.
 * Start is one button: the guarded start when the runner is covered by guarded recovery, the plain
 * start otherwise; the review sheet says which. Every mutation goes through h.sheet. */
(() => {
const enc = encodeURIComponent;
const GIB = 2 ** 30;
const list = v => Array.isArray(v) ? v : [];
const known = v => typeof v === 'number' && Number.isFinite(v);
const plural = (n, w, ws = w + 's') => `${n} ${n === 1 ? w : ws}`;
const gibs = (b, d = 0) => known(b) ? (b / GIB).toFixed(d) : '—';
const pct = (v, t) => t > 0 ? Math.max(0, Math.min(100, v / t * 100)) : 0;
const clockFmt = new Intl.DateTimeFormat([], {hourCycle: 'h23', hour: '2-digit', minute: '2-digit'});
const clock = ts => known(ts) ? clockFmt.format(new Date(ts * 1000)) : '—';
/* Durations the way the renderings say them: "11 min", "2 min 12 s", "1 h 12 min". */
function span(s, precise = false) {
  if (!known(s)) return '—';
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  if (s < 3600) return precise && s % 60 ? `${Math.floor(s / 60)} min ${s % 60} s` : `${Math.floor(s / 60)} min`;
  const m = Math.floor(s % 3600 / 60);
  return `${Math.floor(s / 3600)} h${m ? ` ${m} min` : ''}`;
}
const shortId = id => id ? 'a-' + String(id).slice(0, 6) : '';
const holdId = (kind, id) => `${kind === 'host' ? 'c' : 'i'}-${String(id).slice(0, 4)}`;
const runnerHref = name => '#fleet/runner/' + enc(name);
const hostHref = name => '#fleet/host/' + enc(name);
/* Glyphs (DESIGN.md §5): shape first, tone second, always beside a word. */
const G = {dot: '●', ring: '○', dashed_ring: '', diamond: '◆', triangle: '△', pause: '‖', check: '✓', dash: '–', cross: '×'};
const TEXT_G = {...G, dashed_ring: '◌'};
const glyph = (g, tone = '') => g === 'dashed_ring' ? '<span class="dr" aria-hidden="true"></span>' : `<span class="fl-g ${tone}" aria-hidden="true">${G[g] || ''}</span>`;
const stateWord = (st, esc) => `${glyph(st.glyph, st.tone)}<span class="fl-w ${st.tone}">${esc(st.word)}</span>`;

/* ------------------------------ page-local state ------------------------------ */
const ui = {expanded: new Set(), collapsed: new Set(), timer: null, actions: null, actionsAt: 0};

/* Reads the shared controllers only poll on their own tabs; the Fleet pages need them too. */
function refresh(h) {
  const route = h.state.route;
  if (route.dest !== 'fleet') { clearInterval(ui.timer); ui.timer = null; return; }
  const done = () => { if (h.state.route.dest === 'fleet') h.renderRoute(); };
  // Coordination, supervisor, inventory and scheduler data are kept fresh by app.js (pollShared).
  h.getJSON('/api/actions?limit=100').then(d => { ui.actions = list(d?.actions); ui.actionsAt = Date.now(); done(); }, () => { ui.actions = ui.actions || null; });
  if (route.sub === 'runners' && route.id) syncRecovery(h, route);
}

/* ------------------------------ the data, joined ------------------------------ */
function model(h) {
  const s = h.snap(), d = h.d();
  if (!s || !d) return null;
  const now = known(s.generated) ? s.generated : Date.now() / 1000;
  const att = h.state.attention;
  const attHost = new Map(list(att?.hosts).map(x => [x.name, x]));
  const brief = h.coordination.res('brief').data;
  const briefHost = new Map(list(brief?.hosts).map(x => [x.host, x]));
  const intents = h.coordination.res('intents').data;
  const inbox = h.coordination.res('inbox').data;
  const access = h.coordination.res('access').data;
  const guarded = window.CIFleetRecovery.runners(h.supervisor.state.data, h.capacity.state.inventory, s, {now: Date.now() / 1000, inventoryNote: h.capacity.state.inventoryError});
  const guardedByName = new Map();
  for (const g of guarded) for (const n of [g.registration?.name, g.registrationName, g.name]) if (n) guardedByName.set(n, g);
  const poolOf = new Map();
  const poolsOf = new Map();
  for (const p of list(s.pools)) for (const r of list(p.runners)) { if (!poolOf.has(r)) poolOf.set(r, p); poolsOf.set(r, [...(poolsOf.get(r) || []), p.name]); }
  const hosts = list(s.hosts).map(host => {
    const rs = list(host.runners).map(n => d.runnerBy.get(n)).filter(Boolean).sort((a, b) => a.name.localeCompare(b.name));
    return {host, name: host.name, rs, att: attHost.get(host.name), brief: briefHost.get(host.name) || briefHost.get(host.alias)};
  }).sort((a, b) => (a.host.cloud ? 1 : 0) - (b.host.cloud ? 1 : 0) || a.name.localeCompare(b.name));
  const hostOfRunner = r => hosts.find(x => x.rs.includes(r)) || null;
  return {s, d, now, att, hosts, hostOfRunner, brief, intents, inbox, access, guarded, guardedByName, poolOf, poolsOf};
}

/* A host's state word: the collector's (/api/attention, shared with the mobile apps), or a local reading. */
function hostState(x, m) {
  if (x.att) return {glyph: x.att.glyph, tone: x.att.tone === 'neutral' ? 'grey' : x.att.tone, word: x.att.label, detail: list(x.att.detail), rank: x.att.rank};
  if (x.host.cloud) return {glyph: 'ring', tone: 'blue', word: 'scaler-owned', detail: [], rank: 4};
  const fresh = known(x.host.agent_age) && x.host.agent_age <= 60;
  if (x.rs.some(r => r.draining)) return {glyph: 'dashed_ring', tone: 'violet', word: 'drain requested', detail: [], rank: 1};
  if (!fresh) return {glyph: 'triangle', tone: 'orange', word: x.host.agent_known === false ? 'no agent' : 'not observed', detail: [], rank: 2};
  if (x.rs.some(r => r.online === false && !r.paused)) return {glyph: 'triangle', tone: 'orange', word: 'runners offline', detail: [], rank: 2};
  return {glyph: 'dot', tone: 'blue', word: 'online', detail: [], rank: 3};
}
function memShare(x) {
  const mt = x.host.metrics?.mem_total, mu = x.host.metrics?.mem_used || {};
  const used = (mu.ci || 0) + (mu.plurx || 0) + (mu.other || 0) + (x.brief?.mem_claimed || 0);
  return known(mt) && mt > 0 ? Math.round(used / mt * 100) : null;
}

/* A runner's service state (DESIGN.md §2.3): In service · Drain requested · Drained, plus what is observed. */
function runnerService(r) {
  const p = r.pause || null;
  if (r.draining && !p?.confirmed_at) return {glyph: 'dashed_ring', tone: 'violet', word: 'drain requested', key: 'requested'};
  if (r.paused) return {glyph: 'pause', tone: 'grey', word: `drained${p && (p.confirmed_at || p.at) ? ' ' + clock(p.confirmed_at || p.at) : ''}`, key: 'drained'};
  if (r.online === true) return Number(r.busy) > 0 ? {glyph: 'dot', tone: 'blue', word: 'in service, busy', key: 'in'} : {glyph: 'ring', tone: 'blue', word: 'in service, idle', key: 'in'};
  if (r.online === false && r.expected_offline) return {glyph: 'pause', tone: 'grey', word: 'expected offline', key: 'off'};
  if (r.online === false) return {glyph: 'diamond', tone: 'orange', word: 'offline', key: 'off'};
  return {glyph: 'triangle', tone: 'orange', word: 'not observed', key: 'unknown'};
}
function recoveryWord(r, m) {
  const g = m.guardedByName.get(r.name);
  if (!g) return {word: 'not covered', tone: '', g: null};
  if (g.resource.breaker) return {word: 'breaker open', tone: 'orange', g};
  return g.allowlisted ? {word: 'covered', tone: 'blue', g} : {word: 'paused', tone: 'grey', g};
}
const jobsOn = (r, m) => { const t = new Set(list(r.tasks)); return m.d.running.filter(j => t.has(j.task_id) || j.runner === r.name); };
const vmOf = (r, x) => list(x?.host.vms).find(v => v.name === r.vm) || null;

function prChip(h, j) {
  const n = String(j.pr || '').replace(/^#/, '');
  return n && j.repo ? h.chip('pr', `${j.repo}#${n}`, '#' + n) : '';
}
function jobLink(h, j) {
  return /^\d+$/.test(String(j.task_id ?? '')) ? `<a href="#jobs/task/${h.esc(j.task_id)}">${h.esc(j.name)}</a>` : `<a href="#jobs">${h.esc(j.name)}</a>`;
}
function nowText(r, m, h) {
  const jobs = jobsOn(r, m);
  if (jobs.length) return jobs.map(j => `${jobLink(h, j)} ${prChip(h, j)}<br><span class="mono">${h.esc(span(j.elapsed))}${j.p50 ? `, p50 ${h.esc(span(j.p50).replace(' min', ''))}` : ''}</span>`).join('<br>');
  const p = r.pause;
  if (r.paused && p) return `paused by ${h.esc(p.by || 'someone')}${p.reason ? `: ${h.esc(p.reason)}` : ''}`;
  if (r.start_deferred) return `start deferred: ${h.esc(r.start_deferred.reason || '')}`;
  if (r.online === false) return h.esc(r.offline_reason || 'offline');
  if (Number(r.busy) > 0) return 'busy · job not attributed';
  if (known(r.idle_since)) return `no job since <span class="mono">${h.esc(clock(r.idle_since))}</span>`;
  return r.online === true ? 'idle' : 'occupancy unknown';
}

/* ------------------------------ mutations: one review sheet ------------------------------ */
/* Every Fleet mutation opens the shell's review sheet; the reason is recorded in the Journal. */
const sheet = (h, spec) => h.sheet({reasonLabel: `Reason · recorded in the Journal${spec.reasonRequired ? ' (required)' : ''}`, ...spec});
const signedAs = h => h.state.who ? `${h.state.who.login} · human · ${h.coordination.state.session}` : `not signed in · human · ${h.coordination.state.session}`;
async function control(h, body, token) {
  const r = await h.post('/api/control', body, token);
  const ok = r.data && r.data.ok === true;
  return {ok, action_id: r.data?.action_id, message: ok ? r.data.result : (r.data && r.data.error) || `HTTP ${r.status}`};
}
async function coordPost(h, spec, body, token) {
  const r = await h.post(spec.path, body, token);
  return h.coordination.outcome(spec, r);
}
/* What draining a runner leaves its pool with, in the sheet's After row. */
function drainAfter(r, m) {
  const p = m.poolOf.get(r.name);
  if (!p) return 'no pool lists this runner';
  const online = list(p.runners).map(n => m.d.runnerBy.get(n)).filter(x => x && x.online && !x.paused && !x.cloud);
  const left = online.filter(x => x.name !== r.name).length;
  const local = list(p.runners).map(n => m.d.runnerBy.get(n)).filter(x => x && !x.cloud).length;
  const over = list(m.brief?.overflow?.pools).find(o => list(p.runners).some(n => m.d.runnerBy.get(n)?.cloud) || o.name === p.name);
  const waiting = m.d.waiting.filter(j => j.pool === p.name);
  return `pool ${p.name} ${left} of ${local} online on hosts${over ? ', overflow still covers it' : ''}; ${waiting.length ? `${plural(waiting.length, 'job')} already waiting there` : 'nothing waiting there now'}`;
}
function drainSheet(h, r, m) {
  const x = m.hostOfRunner(r), st = runnerService(r), jobs = jobsOn(r, m);
  sheet(h, {
    title: `Drain ${r.name}?`, confirm: 'Request drain',
    desc: `Writes the pause marker now, so the watchdog leaves the VM alone. The unit is stopped once the guest has no ACTIONS-TASK container and no runner child process. ${jobs.length ? `Its running job (${jobs.map(j => j.name).join(', ')}) is not interrupted.` : 'Nothing running is interrupted.'}`,
    facts: [['Target', [r.name, x?.name, r.vm].filter(Boolean).join(' · ')], ['Now', `${TEXT_G[st.glyph]} ${st.word}${x && known(x.host.agent_age) ? ` · probe ${span(x.host.agent_age)} ago` : ''}`],
      ['After', drainAfter(r, m)], ['Path', `/api/control drain via the ${x?.name || r.agent || 'owning'} agent`], ['Signed as', signedAs(h)]],
    run: (reason, token) => control(h, {action: 'drain', target: r.name, reason}, token),
  });
}
function resumeSheet(h, r, m) {
  const x = m.hostOfRunner(r), st = runnerService(r), cancel = st.key === 'requested';
  sheet(h, {
    title: cancel ? `Cancel the drain of ${r.name}?` : `Resume ${r.name}?`, confirm: cancel ? 'Cancel drain' : 'Resume',
    desc: `Removes the pause marker, so the runner takes new jobs again and the watchdog looks after its VM. ${cancel ? 'The drain has not stopped it yet, so it simply stays in service.' : 'Nothing else on the host changes.'}`,
    facts: [['Target', [r.name, x?.name, r.vm].filter(Boolean).join(' · ')], ['Now', `${TEXT_G[st.glyph]} ${st.word}${r.pause?.by ? ` · paused by ${r.pause.by}${r.pause.reason ? `: ${r.pause.reason}` : ''}` : ''}`],
      ['After', 'in service; it accepts jobs from its pool again'], ['Path', `/api/control resume via the ${x?.name || r.agent || 'owning'} agent`], ['Signed as', signedAs(h)]],
    run: (reason, token) => control(h, {action: 'resume', target: r.name, reason}, token),
  });
}
/* One Start: guarded (/api/recovery/start) when guarded recovery covers the runner, plain (/api/control start_vm) otherwise. */
function startSheet(h, r, m) {
  const x = m.hostOfRunner(r), g = m.guardedByName.get(r.name), vm = vmOf(r, x), st = runnerService(r);
  const facts = [['Target', [r.name, x?.name, r.vm].filter(Boolean).join(' · ')], ['Now', `${TEXT_G[st.glyph]} ${st.word}${r.offline_reason ? ` · ${r.offline_reason}` : ''}`]];
  if (g) {
    const plan = h.recovery.state.plan?.resource_id === g.id ? h.recovery.state.plan : null;
    const checks = window.CIFleetRecovery.checklist(g.resource.decision?.refusals, g.operation);
    if (!plan) { h.toast(`The guarded start review for ${r.name} is still loading; try again in a moment.`, 'err'); syncRecovery(h, {id: r.name}); return; }
    sheet(h, {
      title: `Start ${r.name}?`, confirm: 'Request guarded start', reasonRequired: true,
      desc: `${plan.effect || `Asks the owner agent on ${x?.name || g.host} to start ${g.operation === 'start_service' ? 'the failed service' : 'the stopped VM'}.`} ${plan.verification || ''}`.trim(),
      facts: [...facts, ['Path', `/api/recovery/start (guarded) via the ${g.host} owner agent`],
        ['Checklist', checks.map(c => `${c.pass ? '✓' : c.problem || c.neutral ? '–' : '×'} ${c.label}${c.pass ? '' : `: ${c.detail}`}`).join(' · ')],
        ['Review expires', clock(plan.valid_until)], ['Signed as', signedAs(h)]],
      diff: list(plan.refusals).length ? `Not possible right now: ${plan.refusals.map(window.CIFleetRecovery.sentence).join(' · ')}` : undefined,
      run: async (reason, token) => {
        let reviewed;
        try { reviewed = h.recovery.review(); } catch (e) { return {ok: false, message: e.message}; }
        await h.recovery.submit(reason, token, h.state.who?.login, reviewed);
        const s = h.recovery.state;
        return s.result ? {ok: true, action_id: s.result.action_id, message: `start recorded: ${String(s.result.state || '').replace(/_/g, ' ')}`} : {ok: false, message: s.error || 'no recorded result'};
      },
    });
    return;
  }
  if (!vm) return;
  sheet(h, {
    title: `Start ${r.name}?`, confirm: 'Request start',
    desc: `Starts the stopped runner VM ${vm.name} on ${x?.name}. Guarded recovery does not cover this runner, so this is the plain start: no supervisor checklist runs first.${r.start_deferred ? ` The watchdog deferred its own start: ${r.start_deferred.reason}.` : ''}`,
    facts: [...facts, ['After', `${vm.name} boots and registers; ${m.poolOf.get(r.name) ? `pool ${m.poolOf.get(r.name).name} gains a runner once it is online` : 'it takes jobs once online'}`],
      ['Path', `/api/control start_vm via the ${x?.name || 'owning'} agent`], ['Signed as', signedAs(h)]],
    run: (reason, token) => control(h, {action: 'start_vm', target: vm.name, reason}, token),
  });
}
function deleteSheet(h, name) {
  sheet(h, {
    title: `Delete the registration ${name}?`, confirm: 'Delete registration',
    desc: `Removes the stale registration ${name} from Forgejo, so its labels stop looking like capacity. Only an offline runner that is not in the roster and has no agent can be deleted; nothing running is touched.`,
    facts: [['Target', `registration ${name}`], ['Path', '/api/control delete_runner via the collector'], ['Signed as', signedAs(h)]],
    run: (reason, token) => control(h, {action: 'delete_runner', target: name, reason}, token),
  });
}
/* Cordon: a disruptive intent on host:<name> whose summary reads "Cordon: …" (docs/OPERATIONS.md). */
const CORDON = /^cordon:/i;
function hostHolds(x, m) {
  const res = `host:${x.name}`;
  const active = list(m.intents?.active);
  const intents = active.filter(c => list(c.resources).includes(res));
  const cordon = intents.find(c => c.disruptive && CORDON.test(String(c.purpose ?? c.summary ?? ''))) || null;
  const change = intents.find(c => c.disruptive && c !== cordon) || null;
  const open = list(m.inbox?.open).filter(q => list(q.resources).includes(res));
  const queued = open.find(q => q.kind === 'intent' && q.state === 'pending' && CORDON.test(String(q.summary || ''))) || null;
  const claims = list(m.brief?.claims).filter(c => list(c.resources).includes(res));
  const waiting = open.filter(q => q.kind === 'intent' && q.state === 'pending' && q !== queued);
  return {cordon, change, queued, claims, waiting, intents};
}
function cordonSheet(h, x, m) {
  const holds = hostHolds(x, m), ttl = 4 * 3600;
  const behind = [...holds.claims, ...holds.intents];
  const spec = {path: '/api/intents', done: d => d && d.claim ? `cordon admitted until ${clock(d.claim.expires_at)}` : 'Declared.'};
  const requestId = h.coordination.requestId(), holder = h.coordination.holder();
  sheet(h, {
    title: `Cordon ${x.name}?`, confirm: 'Cordon', reasonRequired: true, reasonLabel: 'Reason · recorded in the Journal (the cordon reads “Cordon: <reason>”)',
    desc: `Closes ${x.name} to new holds for ${span(ttl)}. CI jobs keep running and its runners keep taking jobs: drain them separately to stop them.${behind.length ? ` ${plural(behind.length, 'hold')} there conflict with it, so it waits in the controller inbox (Cordon queued) and is admitted once they end.` : ' Nothing conflicts, so it is admitted at once.'}`,
    facts: [['Target', `host:${x.name}`], ['Now', holds.change ? 'change in progress' : 'in service · accepts holds'],
      ['After', behind.length ? `cordon queued behind ${behind.map(c => holdId(c.kind, c.id)).join(', ')}` : 'cordoned · accepts no new holds'],
      ['Path', '/api/intents (disruptive intent) via the fleet ledger'], ['Signed as', signedAs(h)]],
    run: (reason, token) => coordPost(h, spec, {request_id: requestId, holder, ttl, summary: `Cordon: ${reason}`.slice(0, 500), resources: [`host:${x.name}`], disruptive: true, wait: 12 * 3600}, token),
  });
}
/* Who may lift a cordon, as the ledger decides: its holder's login (another of that login's sessions
   only with force and a reason, claims.py _own), and only the requesting session may withdraw a queued
   one (controller.py withdraw). */
function liftable(h, holds) {
  const login = h.state.who?.login, session = h.coordination.state.session;
  if (holds.cordon) return !!login && holds.cordon.holder?.login === login;
  if (holds.queued) return !!login && holds.queued.requester?.login === login && holds.queued.requester?.session === session;
  return false;
}
function uncordonSheet(h, x, m) {
  const holds = hostHolds(x, m), c = holds.cordon, q = holds.queued;
  if ((!c && !q) || !liftable(h, holds)) return;
  const session = h.coordination.state.session;
  const own = c ? c.holder?.session === session : true;
  const spec = c ? {path: `/api/intents/${c.id}/close`, done: () => `cordon on ${x.name} lifted`} : {path: `/api/requests/${q.id}/withdraw`, done: () => `queued cordon on ${x.name} withdrawn`};
  sheet(h, {
    title: c ? `Resume ${x.name}?` : `Withdraw the queued cordon on ${x.name}?`, confirm: c ? 'Lift cordon' : 'Withdraw', reasonRequired: !own,
    desc: c ? `Closes the cordon (intent ${String(c.id).slice(0, 8)}), so ${x.name} accepts new holds again.${own ? '' : ' Another session holds it, so this is a forced close.'} Drained runners stay drained until resumed one by one.` : `Withdraws the waiting cordon request ${String(q.id).slice(0, 8)}; it will not be admitted.`,
    facts: [['Target', `host:${x.name}`], ['Now', c ? `cordoned · ${c.purpose || c.summary || ''}` : 'cordon queued'], ['After', 'in service · accepts holds'],
      ['Path', `${spec.path} via the fleet ledger`], ['Signed as', signedAs(h)]],
    run: (reason, token) => coordPost(h, spec, {session, ...(reason ? {reason} : {}), ...(c && !own ? {force: true} : {})}, token),
  });
}
/* Drain at host scope: every runner here that can still take a job. */
function drainHostSheet(h, x, m) {
  const targets = x.rs.filter(r => list(r.controls).includes('drain'));
  if (!targets.length) return;
  sheet(h, {
    title: `Drain every runner on ${x.name}?`, confirm: `Request ${plural(targets.length, 'drain')}`,
    desc: `Writes the pause marker on ${targets.map(r => r.name).join(', ')}. Each unit stops once it has no job; nothing running is interrupted. Holds on ${x.name} are not affected: cordon the host to close it to new holds.`,
    facts: [['Target', `${x.name} · ${targets.map(r => r.name).join(', ')}`], ['After', targets.map(r => drainAfter(r, m)).filter((v, i, a) => a.indexOf(v) === i).join(' · ')],
      ['Path', `/api/control drain ×${targets.length} via the ${x.name} agent`], ['Signed as', signedAs(h)]],
    run: async (reason, token) => {
      const out = [];
      for (const r of targets) out.push([r.name, await control(h, {action: 'drain', target: r.name, reason}, token)]);
      const failed = out.filter(([, o]) => !o.ok);
      return {ok: !failed.length, action_id: out.find(([, o]) => o.action_id)?.[1].action_id,
        message: out.map(([n, o]) => `${n}: ${o.message}`).join(' · ')};
    },
  });
}
/* Pause or resume automatic recovery for one runner: a reviewed policy change (the allowlist diff). */
function recoveryPolicySheet(h, g) {
  const sup = h.supervisor.state.data;
  if (!sup) return;
  // What the person reviews is fixed here: the generation, mode and allowlist the diff is drawn from.
  const generation = sup.generation, mode = sup.policy.mode;
  const pause = g.allowlisted, before = list(sup.policy.resources).map(r => r.resource_id);
  const after = pause ? before.filter(v => v !== g.id) : [...before, g.id];
  const name = id => (list(sup.resources).find(r => r.resource_id === id) || {}).name || id.slice(0, 8);
  sheet(h, {
    title: `${pause ? 'Pause' : 'Resume'} automatic recovery for ${g.name}?`, confirm: pause ? 'Pause recovery' : 'Resume recovery', reasonRequired: true,
    desc: `${pause ? 'Removes' : 'Adds'} ${g.name} ${pause ? 'from' : 'to'} the guarded-recovery allowlist, so the supervisor ${pause ? 'no longer starts it on its own' : 'may start it once every check holds'}. Its service state does not change.${sup.policy.mode === 'guarded' ? '' : ` Automatic starts are paused fleet-wide (${sup.policy.mode}); this only changes the allowlist.`}`,
    facts: [['Target', `${g.name} · ${g.host}`], ['Now', pause ? 'covered' : 'paused'], ['After', pause ? 'paused' : 'covered'], ['Path', '/api/supervisor/policy (reviewed policy change)'], ['Signed as', signedAs(h)]],
    diff: `allowlist, policy generation ${sup.generation} → ${sup.generation + 1}\n${before.map(id => `${after.includes(id) ? ' ' : '-'} ${name(id)}`).join('\n')}${pause ? '' : `\n+ ${g.name}`}`,
    run: async (reason, token) => {
      let reviewed;
      try { h.supervisor.prepare(mode, after, reason, generation); reviewed = h.supervisor.review(); await h.supervisor.confirm(reviewed, token); }
      catch (e) { return {ok: false, refused: !!e.stale, message: e.message}; }
      const s = h.supervisor.state;
      // The id this request records its change under (confirm checks the server echoes it), not the
      // change the page showed before it.
      return s.error ? {ok: false, message: s.error} : {ok: true, message: s.message || 'policy change recorded', action_id: reviewed.body.request_id};
    },
  });
}
function breakerSheet(h, g) {
  const b = g.resource.breaker;
  if (!b) return;
  sheet(h, {
    title: `Reset the recovery breaker on ${g.name}?`, confirm: 'Reset breaker', reasonRequired: true, reasonLabel: 'Evidence for the reset · recorded in the Journal',
    desc: 'Closes this runner’s recovery breaker so the supervisor may consider it again. Start budgets, cooldowns and maintenance markers are kept.',
    facts: [['Target', `${g.name} · ${g.host}`], ['Now', `breaker open: ${String(b.reason).replace(/_/g, ' ')}`], ['After', 'breaker closed; counters preserved'], ['Path', '/api/supervisor/reset'], ['Signed as', signedAs(h)]],
    run: async (reason, token) => {
      try { h.supervisor.prepareReset(g.id, g.resource.version, reason); await h.supervisor.confirm(h.supervisor.review(), token); }
      catch (e) { return {ok: false, message: e.message}; }
      const s = h.supervisor.state;
      return s.error ? {ok: false, message: s.error} : {ok: true, message: s.message || 'breaker reset recorded'};
    },
  });
}

/* ------------------------------ shared pieces ------------------------------ */
function header(h, m, sub, actions = '') {
  const c = m ? m.s.counts || {} : {};
  const hosts = m ? m.hosts.filter(x => !x.host.cloud).length : 0, cloud = m && m.hosts.some(x => x.host.cloud);
  const inFlight = m ? m.d.runners.filter(r => r.draining && !r.pause?.confirmed_at).length + m.hosts.filter(x => { const q = hostHolds(x, m); return q.cordon || q.queued; }).length : 0;
  const findings = m ? list(m.s.drift).filter(f => f.severity !== 'info' && f.kind !== 'stale').length : 0;
  const line = m ? `${plural(hosts, 'host')}${cloud ? ' + overflow' : ''} · ${plural(c.registered ?? m.d.runners.length, 'runner')}, ${c.online ?? m.d.runners.filter(r => r.online).length} online · ${inFlight ? `${inFlight} cordon/drain in progress` : 'no cordon or drain in progress'}` : '';
  return h.shell.header({dest: 'fleet', sub, title: 'Fleet', line: h.esc(line), actions, counts: findings ? {drift: findings} : {}});
}
const section = (label, right = '', cls = '') => `<div class="fl-sec ${cls}"><h2 class="lbl">${label}</h2>${right ? `<span class="fl-sec-r">${right}</span>` : ''}</div>`;
const actBtn = (act, label, data = {}, cls = 'sm') => `<button type="button" class="btn ${cls}" data-act="${act}"${Object.entries(data).map(([k, v]) => ` data-${k}="${String(v).replace(/"/g, '&quot;')}"`).join('')}>${label}</button>`;
function runnerAction(r, m, h) {
  const st = runnerService(r), ctl = list(r.controls);
  if (st.key === 'requested' && ctl.includes('resume')) return actBtn('fleet-resume', 'Cancel drain', {runner: r.name});
  if (ctl.includes('resume')) return actBtn('fleet-resume', 'Resume', {runner: r.name});
  if (ctl.includes('drain')) return actBtn('fleet-drain', 'Drain', {runner: r.name});
  const x = m.hostOfRunner(r);
  if (st.key === 'off' && (m.guardedByName.get(r.name) || list(vmOf(r, x)?.controls).includes('start_vm'))) return actBtn('fleet-start', 'Start', {runner: r.name});
  return '';
}

/* Actions recorded against a host or a runner, newest first: the Journal filtered to that entity. */
function actionsFor(m, {host, runners = []}) {
  const names = new Set(runners);
  return list(ui.actions).filter(a => {
    const t = a.target || {};
    if (typeof t.target === 'string' && names.has(t.target)) return true;
    if (host && list(t.target).includes(`host:${host}`)) return true;
    return host && a.evidence?.owner === host && !t.target;
  }).sort((a, b) => b.created_at - a.created_at);
}
function actionRow(a, m, h) {
  const t = a.target || {};
  const runner = typeof t.target === 'string' ? m.d.runnerBy.get(t.target) : null;
  const confirmed = runner?.pause?.action_id === a.action_id && runner.pause.confirmed_at;
  const verified = a.verification?.level && a.verification.level !== 'unverified';
  const done = confirmed || verified || /verified|confirmed|completed|succeeded/.test(a.state || '');
  const ended = /ended|closed|withdrawn|expired|refused|denied|failed/.test(a.state || '');
  const verb = {drain: 'Drain', resume: 'Resume', start_vm: 'Start VM', delete_runner: 'Delete', cancel_run: 'Cancel run', host_claim: 'Claim', controller_request: 'Request', intent: 'Change'}[a.action] || String(a.action || 'action').replace(/_/g, ' ');
  const what = a.action === 'host_claim' ? `Claim ${holdId('host', a.action_id)} ${a.state === 'claim_active' ? 'granted' : String(a.state || '').replace(/^claim_/, '')}`
    : a.action === 'controller_request' ? `Request “${t.purpose || ''}” ${String(a.state || '').replace(/^request_/, '')}`
    : `${verb} ${typeof t.target === 'string' ? t.target : ''} ${done ? 'confirmed' : ended ? String(a.state).replace(/_/g, ' ') : 'requested'}`;
  return `<div class="fl-jrow"><span class="mono t">${h.esc(clock(confirmed || a.created_at))}</span>${glyph(done ? 'check' : ended ? 'dash' : 'dashed_ring', done ? 'blue' : 'grey')}<span>${h.esc(what.replace(/\s+/g, ' ').trim())} · ${h.chip('action', a.action_id, shortId(a.action_id))}</span></div>`;
}
function journalSection(h, m, rows, filterHref) {
  const body = ui.actions === null ? '<p class="fl-dim">Loading the Journal…</p>' : rows.length ? rows.slice(0, 8).map(a => actionRow(a, m, h)).join('') : '<p class="fl-dim">No recorded actions.</p>';
  return `<section class="fl-block">${section('Journal · this ' + (filterHref.includes('runner') ? 'runner' : 'host'), '<a href="#journal">Open</a>')}${body}</section>`;
}

/* ------------------------------ Hosts ------------------------------ */
/* The Hosts list (#fleet) answers "where is work running": hosts are grouped by what they are, and each
   lab host shows its runner slots and the jobs on them. One item per host feeds the shared filter bar. */
const F = window.CIFleetFilters;
const LIST = '#fleet';
const VM_NAME = /^ci-vm-[0-9a-f]{32}$/;
const SERVICE = [['in', 'In service'], ['cordoned', 'Cordoned or cordon queued'], ['requested', 'Drain requested'], ['drained', 'Drained or expected offline'], ['off', 'Runner offline'], ['unknown', 'Not observed']];
/* The shape alone (keys, no snapshot) is enough to read and write the address. */
const SHAPE = {scopes: ['all', 'running', 'idle', 'attention'].map(key => ({key})), facets: ['pool', 'svc'].map(key => ({key}))};
const st = {f: F.blank(SHAPE), fui: {open: ''}, vms: false};
const listHref = () => F.href(LIST, st.f, SHAPE);
function kindOf(x) {
  if (x.host.cloud) return 'cloud';
  if (VM_NAME.test(x.name) || (x.rs.length === 1 && VM_NAME.test(x.rs[0].name))) return 'vm';
  /* A runner whose name places it on no machine: the collector lists it under its own name. It is not a host:
     no agent has ever reported from it (a silent agent's host keeps its card). */
  if (x.host.agent_known === false && x.rs.length === 1 && x.rs[0].name === x.name) return 'unplaced';
  return x.rs.length ? 'lab' : 'bare';
}
const drainedOrExpected = r => (r.paused && !r.draining) || (r.online === false && r.expected_offline);
/* One runner slot as a square: b busy, f free, p held back on purpose (drained, expected offline), o offline. */
function slotCells(rs) {
  const out = [];
  for (const r of rs) {
    const cap = Math.max(1, Number(r.capacity) || 1), busy = r.online === true ? Math.min(cap, Math.max(0, Number(r.busy) || 0)) : 0;
    for (let i = 0; i < cap; i++) out.push({c: drainedOrExpected(r) ? 'p' : r.online !== true ? 'o' : i < busy ? 'b' : 'f', t: r.name});
  }
  const order = {b: 0, f: 1, p: 2, o: 3};
  return out.sort((a, b) => order[a.c] - order[b.c]);
}
const SLOT_CAP = 64;
function slotStrip(h, cells, text) {
  const cut = cells.length > SLOT_CAP;
  return `<span class="fl-slots" role="img" aria-label="${h.esc(text)}">${cells.slice(0, SLOT_CAP).map(c => `<i class="${c.c}" title="${h.esc(c.t)}"></i>`).join('')}${cut ? `<span class="mono fl-dim"> +${cells.length - SLOT_CAP}</span>` : ''}</span>`;
}
function hostItem(x, m) {
  const kind = kindOf(x), state = hostState(x, m), seen = new Set(), jobs = [];
  const add = (j, r) => { if (!seen.has(j)) { seen.add(j); jobs.push({j, r}); } };
  for (const r of x.rs) for (const j of jobsOn(r, m)) add(j, r);
  const names = new Set([x.name, x.host.alias, ...list(x.host.host_names)].filter(Boolean));
  for (const j of m.d.running) if (j.host && names.has(j.host)) add(j, m.d.runnerBy.get(j.runner) || null);
  jobs.sort((a, b) => (b.j.elapsed || 0) - (a.j.elapsed || 0));
  const svc = new Set();
  if (kind === 'lab' || kind === 'bare') {
    const holds = hostHolds(x, m);
    if (holds.cordon || holds.queued) svc.add('cordoned');
    if (state.word === 'not observed' || state.word === 'no agent') svc.add('unknown');
  }
  if (kind === 'vm' && !x.rs.length) svc.add('unknown');
  if (kind !== 'cloud') for (const r of x.rs) { const k = runnerService(r).key; if (k !== 'in') svc.add(k === 'off' && r.expected_offline ? 'drained' : k); }
  if (!svc.size) svc.add('in');
  const busyRunners = x.rs.filter(r => Number(r.busy) > 0).length;
  const working = jobs.length > 0 || busyRunners > 0;
  /* An ephemeral VM's runner is offline while it boots and after its job: that is its life, not a fault. */
  const needs = kind === 'vm' ? svc.has('requested') : kind === 'cloud' ? false
    : kind === 'unplaced' ? [...svc].some(v => v !== 'in' && v !== 'drained')
    : ['orange', 'violet'].includes(state.tone) || [...svc].some(v => v !== 'in' && v !== 'drained');
  const pools = [...new Set(x.rs.flatMap(r => m.poolsOf.get(r.name) || []))];
  return {x, name: x.name, kind, state, jobs, svc: [...svc], pools, working, needs, busyRunners, idle: x.rs.length > 0 && !working};
}
function hostItems(m) {
  const items = m.hosts.map(x => hostItem(x, m));
  /* A VM runner the collector lists under no host still has a square. */
  const placed = new Set(m.hosts.flatMap(x => x.rs));
  for (const r of m.d.runners) if (VM_NAME.test(r.name) && !placed.has(r) && !m.hosts.some(x => x.name === r.name)) items.push(hostItem({host: {name: r.name}, name: r.name, rs: [r]}, m));
  return items;
}
function filterSpec() {
  return {noun: 'hosts',
    scopes: [{key: 'all', label: 'All'}, {key: 'running', label: 'Running work', test: it => it.working},
      {key: 'idle', label: 'Idle', test: it => it.idle}, {key: 'attention', label: 'Needs attention', test: it => it.needs}],
    facets: [{key: 'pool', label: 'Pool', help: 'The pools a host’s runners serve.', value: it => it.pools},
      {key: 'svc', label: 'Service state', help: 'A host matches when it or any of its runners is in the state.', options: SERVICE, value: it => it.svc}]};
}
const labOrder = (a, b) => (b.needs ? 1 : 0) - (a.needs ? 1 : 0) || (a.needs && b.needs ? a.state.rank - b.state.rank : 0) || b.jobs.length - a.jobs.length || b.busyRunners - a.busyRunners || a.name.localeCompare(b.name);
function jobPr(h, j) {
  const n = String(j.pr || '').replace(/^#/, '');
  return prChip(h, j) || (n ? `<span class="mono fl-dim">#${h.esc(n)}</span>` : '');
}
function runnersText(x) {
  const busy = x.rs.filter(r => Number(r.busy) > 0).length, held = x.rs.filter(drainedOrExpected).length, off = x.rs.filter(r => r.online !== true && !drainedOrExpected(r)).length;
  return `${busy} of ${plural(x.rs.length, 'runner')} busy${off ? ` · ${off} offline` : ''}${held ? ` · ${held} drained or expected offline` : ''}`;
}
function usageText(x) {
  const mem = memShare(x), mt = x.host.metrics, cu = mt?.cpu_used || {};
  const cpu = !mt || !known(mt.cpu_cores) ? null : known(mt.cpu_busy) ? mt.cpu_busy : Object.keys(cu).length ? (cu.ci || 0) + (cu.plurx || 0) + (cu.other || 0) : null;
  return [mem === null ? '' : `mem ${mem}%`, cpu === null ? '' : `cpu ${Math.round(cpu)} of ${mt.cpu_cores}`].filter(Boolean).join(' · ') || '–';
}
/* A lab host: where its work is. The name is the link; the whole card is its target. */
function labCard(h, it, m) {
  const {x, state} = it, esc = h.esc, compact = !it.needs && !it.working;
  const detail = x.att ? state.detail.filter(t => !/^\d+ of \d+ runners? busy$/.test(t)) : (n => n ? [plural(n, 'claim')] : [])(hostHolds(x, m).claims.length);
  const shown = it.jobs.slice(0, 3), more = it.jobs.length - shown.length;
  const jobs = shown.map(({j, r}) => `<li>${glyph('dot', 'blue')}<span class="fl-cjob">${jobLink(h, j)} ${jobPr(h, j)}</span><span class="mono fl-dim">${esc(span(j.elapsed))}${r || j.runner ? ` · ${esc(r?.name || j.runner)}` : ''}</span></li>`).join('') +
    (more > 0 ? `<li class="fl-dim"><a href="${esc(hostHref(x.name))}">+${more} more</a></li>` : '') +
    (!it.jobs.length && it.busyRunners ? '<li class="fl-dim">busy · job not attributed</li>' : '');
  const text = runnersText(x);
  return `<article class="fl-card${compact ? ' compact' : ''}${it.needs ? ' attn' : ''}" data-key="host-${esc(x.name)}">` +
    `<div class="fl-ctop"><span class="fl-hg">${glyph(state.glyph, state.tone)}</span><a class="fl-cname" href="${esc(hostHref(x.name))}"><strong class="mono">${esc(x.name)}</strong></a><span class="fl-w ${state.tone}">${esc(state.word)}</span><span class="fl-grow"></span><span class="fl-cuse mono">${esc(usageText(x))}</span></div>` +
    `${detail.length ? `<p class="fl-cline">${esc(detail.join(' · '))}</p>` : ''}` +
    `<div class="fl-crun">${slotStrip(h, slotCells(x.rs), text)}<span class="fl-ctext">${esc(text)}</span></div>` +
    `${jobs ? `<ul class="fl-cjobs">${jobs}</ul>` : ''}</article>`;
}
function vmCell(it) {
  const r = it.x.rs[0];
  return !r ? 'o' : drainedOrExpected(r) ? 'p' : r.online !== true ? 'o' : it.working ? 'b' : 'f';
}
/* Every Firecracker VM in one card: a square each, the pools they serve, and the list on request. */
function vmCard(h, vms, total, m) {
  const esc = h.esc, order = {b: 0, f: 1, p: 2, o: 3};
  const rows = vms.map(it => ({it, c: vmCell(it)})).sort((a, b) => order[a.c] - order[b.c] || a.it.name.localeCompare(b.it.name));
  const n = c => rows.filter(v => v.c === c).length, off = n('o') + n('p');
  const text = `${n('b')} busy · ${n('f')} free${off ? ` · ${off} offline` : ''}`;
  const pools = new Map(); let unpooled = 0;
  for (const {it} of rows) { if (!it.pools.length) unpooled++; for (const p of it.pools) pools.set(p, (pools.get(p) || 0) + 1); }
  const serving = [...pools].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([p, c]) => `<span class="fl-vpool"><a class="mono" href="${esc(window.CIFleetShell.entityHref('pool', p))}">${esc(p)}</a> <span class="mono fl-dim">${c}</span></span>`).join('') +
    (unpooled ? `<span class="fl-vpool fl-dim">${unpooled} in no pool</span>` : '');
  const list_ = st.vms ? `<div class="fl-vmlist">${rows.map(({it}) => {
    const r = it.x.rs[0], sv = r ? runnerService(r) : {glyph: 'triangle', tone: 'orange', word: 'no registration'};
    const now = it.jobs.length ? it.jobs.map(({j}) => `${jobLink(h, j)} ${jobPr(h, j)} <span class="mono fl-dim">${esc(span(j.elapsed))}</span>`).join(' · ') : `<span class="fl-dim">${it.working ? 'busy · job not attributed' : 'no job'}</span>`;
    return `<div class="fl-vmrow" data-key="host-${esc(it.name)}"><a class="mono" href="${esc(hostHref(it.name))}">${esc(it.name)}</a><span class="fl-vmst">${stateWord(sv, esc)}</span><span class="fl-vmnow">${now}</span></div>`;
  }).join('')}</div>` : '';
  return `<article class="fl-card fl-vm" data-key="vms"><div class="fl-crun">${slotStrip(h, rows.map(v => ({c: v.c, t: v.it.name})), text)}<span class="fl-ctext">${esc(text)}${rows.length < total ? ` · ${rows.length} of ${total} VMs match` : ''}</span></div>` +
    `<div class="fl-vpools"><span class="fl-dim">Serving</span>${serving || '<span class="fl-dim">no pool</span>'}</div>` +
    `<button type="button" class="fl-toggle" data-act="fleet-vms" aria-expanded="${st.vms}">${st.vms ? 'Hide' : 'Show'} the ${plural(rows.length, 'VM')} and their jobs</button>${list_}</article>`;
}
function hostRow(h, x, m, selected) {
  const state = hostState(x, m), mem = memShare(x);
  const line = x.host.cloud ? overflowLine(m) : hostLine(x, m, state.detail);
  return `<a class="fl-hrow${x === selected ? ' sel' : ''}" href="${h.esc(hostHref(x.name))}"${x === selected ? ' aria-current="page"' : ''} data-key="host-${h.esc(x.name)}">` +
    `<span class="fl-hg">${glyph(state.glyph, state.tone)}</span><span class="fl-hmain"><span class="fl-hname"><strong class="mono">${h.esc(x.host.cloud ? 'AWS overflow' : x.name)}</strong> <span class="fl-w ${state.tone}">${h.esc(state.word)}</span></span><span class="fl-hline">${h.esc(line)}</span></span>` +
    `<span class="fl-hmem mono">${mem === null ? '–' : mem + '%'}</span></a>`;
}
/* A runner on no known machine: its own state, the pools it serves, where it is registered. */
function unplacedRows(h, it) {
  return it.x.rs.map(r => {
    const s = runnerService(r), line = [it.pools.length ? `serves ${it.pools.join(', ')}` : 'serves no pool', r.scope_repo ? `registered to ${r.scope_repo}` : '', r.online === false ? r.offline_reason || '' : ''].filter(Boolean).join(' · ');
    return `<a class="fl-hrow" href="${h.esc(runnerHref(r.name))}" data-key="unplaced-${h.esc(r.name)}"><span class="fl-hg">${glyph(s.glyph, s.tone)}</span><span class="fl-hmain"><span class="fl-hname"><strong class="mono">${h.esc(r.name)}</strong> <span class="fl-w ${s.tone}">${h.esc(s.word)}</span></span><span class="fl-hline">${h.esc(line)}</span></span><span class="fl-hmem mono"></span></a>`;
  }).join('');
}
const UNPLACED = 'Runners with no known host';
function stateKey(h, slots) {
  const cell = (c, word) => `<span class="fl-slots"><i class="${c}"></i></span> ${word}`;
  return `<section class="fl-key">${section('State key')}<ul>
    <li>${glyph('dot', 'blue')} online or busy &nbsp; ${glyph('ring', 'blue')} idle or scaler-owned</li>
    <li>${glyph('dashed_ring')} requested, not yet verified</li>
    <li>${glyph('diamond', 'orange')} needs a person &nbsp; ${glyph('triangle', 'orange')} stale, not observed or no agent</li>
    <li>${glyph('pause', 'grey')} drained, paused, cordoned</li>${slots ? `
    <li>Runner slots: ${cell('b', 'busy')} &nbsp; ${cell('f', 'free')} &nbsp; ${cell('o', 'offline')} &nbsp; ${cell('p', 'drained or expected offline')}</li>` : ''}</ul></section>`;
}
const groupOf = (items, kind) => items.filter(it => it.kind === kind);
const vmSummary = vms => { const c = vms.map(vmCell); return `${plural(vms.length, 'VM')} · ${c.filter(v => v === 'b').length} busy · ${c.filter(v => v === 'f').length} free`; };
/* #fleet: the filter bar, then the groups. */
function hostGroups(h, m) {
  const items = hostItems(m), sp = filterSpec(), fm = F.model(items, sp, st.f);
  const bar = F.render(h.esc, sp, st.f, fm, st.fui);
  if (!fm.shown.length) return `<div class="fl-page fl-fleet">${bar}${F.emptyState(h.esc, sp, fm, 'No hosts reported.')}</div>`;
  const lab = groupOf(fm.shown, 'lab').sort(labOrder), vms = groupOf(fm.shown, 'vm'), cloud = groupOf(fm.shown, 'cloud'), bare = groupOf(fm.shown, 'bare').sort(labOrder), loose = groupOf(fm.shown, 'unplaced').sort(labOrder);
  const group = (key, label, summary, body) => `<section class="fl-group" data-group="${key}" aria-label="${h.esc(label)}">${section(label, h.esc(summary))}${body}</section>`;
  const labRunners = lab.flatMap(it => it.x.rs);
  return `<div class="fl-page fl-fleet">${bar}` +
    (lab.length ? group('lab', 'Lab hosts', `${plural(lab.length, 'host')} · ${plural(labRunners.length, 'runner')} · ${labRunners.filter(r => Number(r.busy) > 0).length} running a job`, `<div class="fl-cards">${lab.map(it => labCard(h, it, m)).join('')}</div>`) : '') +
    (vms.length ? group('vm', 'Firecracker VMs', vmSummary(vms), vmCard(h, vms, groupOf(items, 'vm').length, m)) : '') +
    (cloud.length ? group('cloud', 'AWS overflow', overflowLine(m), `<div class="fl-rows">${cloud.map(it => hostRow(h, it.x, m, null)).join('')}</div>`) : '') +
    (bare.length ? group('bare', 'Hosts without runners', plural(bare.length, 'host'), `<div class="fl-rows">${bare.map(it => hostRow(h, it.x, m, null)).join('')}</div>`) : '') +
    (loose.length ? group('unplaced', UNPLACED, `${plural(loose.flatMap(it => it.x.rs).length, 'runner')} · the name does not say which machine it runs on`, `<div class="fl-rows">${loose.map(it => unplacedRows(h, it)).join('')}</div>`) : '') +
    `${stateKey(h, true)}</div>`;
}
/* Beside a selected host: the same groups as plain rows, with the VMs folded into one line. */
function hostList(h, m, selected) {
  const items = hostItems(m), rows = kind => groupOf(items, kind).sort(labOrder).map(it => hostRow(h, it.x, m, selected)).join('');
  const vms = groupOf(items, 'vm'), picked = vms.find(it => it.x === selected);
  const sub = label => `<h3 class="fl-hsub lbl">${label}</h3>`;
  const part = (label, body) => body ? sub(label) + body : '';
  const vmRow = vms.length ? `<a class="fl-hrow" href="${h.esc(LIST)}" data-key="vms"><span class="fl-hg">${glyph('ring', 'blue')}</span><span class="fl-hmain"><span class="fl-hname"><strong>${plural(vms.length, 'VM')}</strong></span><span class="fl-hline">${h.esc(vmSummary(vms).replace(/^[^·]*· /, ''))}</span></span><span class="fl-hmem"></span></a>${picked ? hostRow(h, picked.x, m, selected) : ''}` : '';
  const body = part('Lab hosts', rows('lab')) + part('Firecracker VMs', vmRow) + part('AWS overflow', rows('cloud')) + part('Hosts without runners', rows('bare')) + part(UNPLACED, groupOf(items, 'unplaced').sort(labOrder).map(it => unplacedRows(h, it)).join(''));
  return `<aside class="fl-hosts" aria-label="Hosts">${section('Hosts', `<a href="${h.esc(listHref())}">All hosts</a>`)}${body || '<p class="fl-dim">No hosts reported.</p>'}${stateKey(h, false)}</aside>`;
}
function hostLine(x, m, detail) {
  const parts = [];
  const holds = hostHolds(x, m);
  if (x.att) return detail.join(' · ');
  if (holds.claims.length) parts.push(plural(holds.claims.length, 'claim'));
  const busy = x.rs.filter(r => Number(r.busy) > 0).length;
  if (x.rs.length) parts.push(`${busy} of ${plural(x.rs.length, 'runner')} busy`);
  return parts.join(' · ') || 'no runners';
}
function overflowLine(m) {
  const pools = list(m.brief?.overflow?.pools);
  const live = m.d.runners.filter(r => r.cloud && r.online).length;
  return pools.length ? pools.map(p => `${p.live_vms ?? live} of ${p.max_vms ?? '?'} VMs${pools.length > 1 ? ` (${p.name})` : ''}`).join(' · ') : `${plural(live, 'VM')} online`;
}

function memoryMeter(h, x) {
  const mt = x.host.metrics?.mem_total, mu = x.host.metrics?.mem_used || {}, claimed = x.brief?.mem_claimed || 0;
  if (!known(mt)) return `<div class="fl-meter"><div class="fl-mtop"><span>Memory</span><span class="fl-dim">not reported</span></div></div>`;
  const ci = mu.ci || 0, other = (mu.plurx || 0) + (mu.other || 0), used = ci + other + claimed;
  const seg = (cls, v, t) => v > 0 ? `<span class="fl-seg ${cls}" style="width:${pct(v, mt).toFixed(2)}%" title="${h.esc(t)}"></span>` : '';
  const left = x.brief?.left_memory;
  return `<div class="fl-meter"><div class="fl-mtop"><span>Memory</span><span class="mono"><b>${gibs(used)}</b> of ${gibs(mt)} GiB · ${Math.round(pct(used, mt))}%</span></div>` +
    `<div class="fl-bar" role="img" aria-label="${h.esc(`Memory: CI jobs ${gibs(ci)} GiB, claims ${gibs(claimed)} GiB, other ${gibs(other)} GiB of ${gibs(mt)} GiB`)}">${seg('ci', ci, `CI jobs ${gibs(ci)} GiB`)}${seg('claim', claimed, `claims ${gibs(claimed)} GiB`)}${seg('other', other, `other ${gibs(other)} GiB`)}</div>` +
    `<div class="fl-legend"><span><i class="ci"></i>CI jobs ${gibs(ci)}</span><span><i class="claim"></i>claims ${gibs(claimed)}</span><span><i class="other"></i>other ${gibs(other)}</span></div>` +
    `${x.brief?.reserved ? `<div class="fl-dim fl-left">left for claims <span class="mono">none</span> · reserved for ${h.esc(x.brief.reserved)}</div>` : known(left) ? `<div class="fl-dim fl-left">left for claims <span class="mono">${gibs(left, left < 10 * GIB ? 1 : 0)} GiB</span></div>` : ''}</div>`;
}
function resources(h, x) {
  const m = x.host.metrics;
  if (x.host.cloud) return `<section class="fl-block">${section('Resources')}<p class="fl-dim">AWS capacity: each VM starts fresh and the overflow scaler ends it. <a href="#capacity/overflow">Capacity › Overflow</a></p></section>`;
  if (!m) return `<section class="fl-block">${section('Resources')}<p class="fl-dim">No agent reports from this host, so its memory, CPU and disk are unknown.</p></section>`;
  const cu = m.cpu_used || {}, cores = m.cpu_cores, cpuUsed = (cu.ci || 0) + (cu.plurx || 0) + (cu.other || 0);
  const claimedCpus = known(x.brief?.cpus) && known(x.brief?.left_cpus) ? x.brief.cpus - x.brief.left_cpus : null;
  const cpuVal = known(m.cpu_busy) ? m.cpu_busy : cpuUsed;
  const cpu = Object.keys(cu).length || known(m.cpu_busy)
    ? `<div class="fl-meter"><div class="fl-mtop"><span>CPU</span><span class="mono"><b>${h.esc(Math.round(cpuVal))}</b> of ${h.esc(cores)}</span></div><div class="fl-bar"><span class="fl-seg ci" style="width:${pct(cpuVal, cores).toFixed(2)}%"></span></div><div class="fl-dim fl-left">CI ${(cu.ci || 0).toFixed(1)} · plurx ${(cu.plurx || 0).toFixed(1)} · other ${(cu.other || 0).toFixed(1)} cores${claimedCpus ? ` · ${claimedCpus} promised to claims` : ''}</div></div>`
    : `<div class="fl-meter"><div class="fl-mtop"><span>CPU</span><span class="mono">${claimedCpus !== null ? `<b>${claimedCpus}</b> of ${h.esc(cores)} promised` : `${h.esc(cores)} cores`}</span></div>${claimedCpus !== null ? `<div class="fl-bar"><span class="fl-seg claim" style="width:${pct(claimedCpus, cores).toFixed(2)}%"></span></div>` : ''}<div class="fl-dim fl-left">use not reported by this agent</div></div>`;
  const disks = list(m.disks).map(dk => {
    const usedP = Math.round(pct(dk.used, dk.total)), resP = Math.round(pct(dk.reserve, dk.total));
    const below = known(dk.free) && known(dk.reserve) && dk.free < dk.reserve;
    return `<div class="fl-meter"><div class="fl-mtop"><span>Disk${dk.path && dk.path !== '/' ? ' ' + h.esc(dk.path) : ''}</span><span class="mono ${below ? 'fl-o' : ''}"><b>${usedP}%</b> used · reserve ${resP}% free</span></div><div class="fl-bar"><span class="fl-seg ${below ? 'full' : 'ci'}" style="width:${usedP}%"></span><i class="fl-tick" style="left:${100 - resP}%"></i></div>${below ? '<div class="fl-o fl-left">below its reserve</div>' : ''}</div>`;
  }).join('') || `<div class="fl-meter"><div class="fl-mtop"><span>Disk</span><span class="fl-dim">not reported</span></div></div>`;
  const gpus = list(m.gpus).map(g => `<span class="mono">${h.esc(g.name)} ${h.esc(g.util)}% · ${gibs(g.mem_used, 1)} / ${gibs(g.mem_total, 1)} GiB</span>`).join('<br>') || '<span class="fl-dim">none</span>';
  return `<section class="fl-block">${section('Resources')}${memoryMeter(h, x)}${cpu}${disks}<div class="fl-gpu"><span>GPU</span>${gpus}</div></section>`;
}
function holdsSection(h, x, m) {
  const holds = hostHolds(x, m);
  const rows = [
    ...holds.claims.map(c => `<div class="fl-hold">${glyph('dot', 'blue')}<div><div class="fl-hold-top"><span>Claim ${h.chip('hold', c.id, holdId('host', c.id))}</span><span class="mono">${h.esc(span(c.expires_at - m.now))} left</span></div><div class="fl-dim">${h.esc([c.purpose, `${c.holder?.harness || ''} ${String(c.holder?.session || '').slice(0, 8)}`.trim(), c.need ? `${gibs((c.need.memory_mib || 0) * 2 ** 20)} GiB, ${c.need.cpus} CPU` : ''].filter(Boolean).join(' · '))}</div></div></div>`),
    ...holds.intents.map(c => `<div class="fl-hold">${glyph(CORDON.test(c.purpose || '') ? 'pause' : 'dot', CORDON.test(c.purpose || '') ? 'grey' : 'blue')}<div><div class="fl-hold-top"><span>${CORDON.test(c.purpose || '') ? 'Cordon' : 'Change'} ${h.chip('hold', c.id, holdId('intent', c.id))}${c.disruptive ? ' · <span class="fl-v">disruptive</span>' : ''}</span><span class="mono">${h.esc(span(c.expires_at - m.now))} left</span></div><div class="fl-dim">${h.esc([c.purpose, `${c.holder?.harness || ''} ${String(c.holder?.session || '').slice(0, 4)}`.trim()].filter(Boolean).join(' · '))}</div></div></div>`),
    ...[holds.queued, ...holds.waiting].filter(Boolean).map(q => `<div class="fl-hold">${glyph('dashed_ring')}<div><div class="fl-hold-top"><span>${CORDON.test(q.summary || '') ? 'Cordon queued' : 'Change waiting'}${q.detail?.intent?.disruptive ? ' · <span class="fl-v">disruptive</span>' : ''}</span></div><div class="fl-dim">${h.esc([q.summary, `${q.requester?.harness || ''} ${String(q.requester?.session || '').slice(0, 4)}`.trim()].filter(Boolean).join(' · '))} · pending ${h.chip('request', q.id, `request #${q.seq ?? String(q.id).slice(0, 6)}`)}</div></div></div>`),
  ];
  const src = h.coordination.res('brief');
  const note = !src.data && !src.error && !src.absent ? '<p class="fl-dim">Loading holds…</p>' : src.absent ? '<p class="fl-dim">This collector does not serve holds yet.</p>' : src.error ? `<p class="fl-o">Holds unavailable: ${h.esc(src.error)}</p>` : '';
  return `<section class="fl-block">${section(`Holds${rows.length ? ` <span class="mono">${rows.length}</span>` : ''}`, `<a href="#coordination/holds/${h.esc(enc(x.name))}">All holds</a>`)}${note || rows.join('') || '<p class="fl-dim">No holds on this host.</p>'}</section>`;
}
function runnersTable(h, x, m) {
  if (!x.rs.length) return `<section class="fl-block">${section('Runners')}<p class="fl-dim">No runners registered on this host.</p></section>`;
  const rows = x.rs.map(r => {
    const st = runnerService(r), rec = recoveryWord(r, m), p = m.poolOf.get(r.name);
    const open = (st.key === 'requested' && !ui.collapsed.has(r.name)) || ui.expanded.has(r.name);
    const vm = vmOf(r, x);
    const detail = open ? `<tr class="fl-xrow"><td colspan="6"><div class="fl-expand">${runnerDetail(h, r, x, m, vm)}</div></td></tr>` : '';
    return `<tr data-key="r-${h.esc(r.name)}" class="${open ? 'open' : ''}"><td><a class="mono" href="${h.esc(runnerHref(r.name))}">${h.esc(r.name)}</a>${r.cloud ? ' <span class="fl-dim">cloud</span>' : ''}</td>` +
      `<td class="mono fl-pool">${p ? `<a href="#capacity/pools/${h.esc(enc(p.name))}">${h.esc(p.name)}</a>` : h.esc(list(r.labels).filter(l => l !== 'self-hosted').join('·'))}</td>` +
      `<td><button type="button" class="fl-svc" data-act="fleet-expand" data-runner="${h.esc(r.name)}" aria-expanded="${open}">${stateWord(st, h.esc)}</button></td>` +
      `<td class="fl-${rec.tone || 'dim'}">${h.esc(rec.word)}</td><td class="fl-now">${nowText(r, m, h)}</td><td class="fl-act">${runnerAction(r, m, h)}</td></tr>${detail}`;
  }).join('');
  return `<section class="fl-block">${section('Runners')}<table class="fl-tbl fl-runners"><thead><tr><th>Runner</th><th>Pool</th><th>Service</th><th>Recovery</th><th>Now</th><th></th></tr></thead><tbody>${rows}</tbody></table></section>`;
}
function runnerDetail(h, r, x, m, vm) {
  const st = runnerService(r), p = r.pause, out = [];
  if (st.key === 'requested') out.push(`Not confirmed stopped. Marker written ${clock(p?.at)}. It can still accept a job until the unit stops.`);
  else if (st.key === 'drained' && p) out.push(`Drained${p.confirmed_at ? `, confirmed ${clock(p.confirmed_at)}` : ''}${p.receipt ? ` · ${h.esc(p.receipt)}` : ''}.`);
  if (r.start_deferred) out.push(`The watchdog deferred its start at ${clock(r.start_deferred.at)}: ${h.esc(r.start_deferred.reason)}.`);
  const pills = [r.reconfiguring ? 'reconfiguring: waits for idle to apply its shutdown policy' : '', list(r.restart_pending).length ? `restart pending: ${list(r.restart_pending).join(', ')}` : '',
    String(r.shutdown?.state || '').startsWith('error') ? `shutdown policy ${r.shutdown.state}` : ''].filter(Boolean);
  if (pills.length) out.push(h.esc(pills.join(' · ')));
  const usage = jobsOn(r, m).length && r.usage ? [known(r.usage.cpu) ? `cpu ${r.usage.cpu.toFixed(1)}` : '', known(r.usage.rss) ? `rss ${gibs(r.usage.rss, 1)}${known(r.usage.mem_cap) ? ` / ${gibs(r.usage.mem_cap, 1)}` : ''} GiB` : '', r.usage.oom_kills ? `${r.usage.oom_kills} OOM` : ''].filter(Boolean).join(' · ') : '';
  const vmText = vm ? `VM <span class="mono">${h.esc(vm.name)}</span> ${h.esc(String(vm.status || 'unknown').toLowerCase())}${vm.memory_limit ? `, ${h.esc(vm.memory_limit)}` : known(r.usage?.mem_cap) ? `, ${gibs(r.usage.mem_cap)} GiB` : ''}${vm.paused ? ' · watchdog paused' : ''}` : r.cloud ? 'AWS overflow VM' : 'no VM reported';
  const act = p?.action_id ? ` · ${h.chip('action', p.action_id, shortId(p.action_id))}` : '';
  out.push(`${vmText}${usage ? ` · ${h.esc(usage)}` : ''} · <a href="${h.esc(runnerHref(r.name))}">Evidence</a>${act}`);
  return out.map(t => `<p>${t}</p>`).join('');
}
function runningHere(h, x, m) {
  const jobs = x.rs.flatMap(r => jobsOn(r, m).map(j => ({j, r})));
  const rows = jobs.map(({j, r}) => {
    const scale = Math.max(j.p50 || 0, j.elapsed || 0, 1);
    return `<div class="fl-jobrow">${glyph('dot', 'blue')}${jobLink(h, j)} ${prChip(h, j)} <span class="mono fl-dim">${h.esc(r.name)}</span><span class="fl-mini"><span style="width:${pct(j.elapsed, scale).toFixed(1)}%"></span></span><span class="mono fl-dim">${h.esc(span(j.elapsed).replace(' min', ''))}${j.p50 ? ` of ${h.esc(span(j.p50))}` : ''}</span></div>`;
  }).join('');
  return `<section class="fl-block">${section('Running here', `<span class="mono">${jobs.length}</span>`)}${rows || '<p class="fl-dim">No job is running here.</p>'}</section>`;
}
function waitingHere(h, x, m) {
  const want = list(x.brief?.waiting_jobs);
  const rows = want.map(w => {
    const j = m.d.waiting.find(v => v.job_id === w.job_id && v.repo === w.repo) || m.d.blocked.find(v => v.job_id === w.job_id) || {...w};
    return `<div class="fl-jobrow">${glyph('triangle', 'blue')}${jobLink(h, j)} ${prChip(h, j)}<span class="fl-grow"></span><span class="mono fl-dim">${h.esc(span(w.waited))}</span></div>`;
  }).join('');
  return `<section class="fl-block">${section('Waiting for this host', `<span class="mono">${want.length}</span>`)}${rows || `<p class="fl-dim">${x.brief ? 'No job is waiting for this host.' : 'Waiting jobs are read from the coordination brief, not loaded yet.'}</p>`}</section>`;
}
/* A drained runner takes jobs until its agent has told it to stop (intake_closed). */
function acceptsJobs(r) { return Boolean(r.online && !r.intake_closed && !(r.paused && !r.draining)); }
function serviceState(h, x, m) {
  const holds = hostHolds(x, m);
  const draining = x.rs.some(r => r.draining);
  const hostSt = holds.cordon ? (draining ? ['pause', 'grey', 'Draining'] : ['pause', 'grey', 'Cordoned']) : holds.queued ? ['dashed_ring', '', 'Cordon queued'] : holds.change ? ['dashed_ring', '', 'Change in progress'] : x.brief?.reserved ? ['pause', 'grey', `Reserved for ${x.brief.reserved}`] : ['ring', 'blue', 'In service'];
  const accepts = x.rs.some(acceptsJobs);
  const acceptsHolds = !holds.cordon && !holds.change && !x.brief?.blocked;
  const counts = {};
  for (const r of x.rs) { const k = runnerService(r).word.replace(/ \d\d:\d\d$/, ''); counts[k] = (counts[k] || 0) + 1; }
  const accepting = x.rs.filter(acceptsJobs).length;
  const fc = (h.scheduler.state.view?.controller?.hosts || []).find(v => v.name === x.name || v.name === x.host.alias);
  // The collector's word (service.firecracker): null is unknown (a Dispatcher is configured but its
  // inventory is stale or unread, or this host's offer lapsed), never admitting or not enrolled. Without a service block (an older
  // collector) the Dispatcher's own report, where an entry past its valid_until is unknown too.
  const svc = x.host.service, fcWord = svc && 'firecracker' in svc ? svc.firecracker
    : !h.scheduler.state.view ? undefined : !fc || !fc.enrolled ? 'not_enrolled'
    : !(Number.isInteger(fc.valid_until) && fc.valid_until > m.now) ? null
    : fc.drain && fc.drain !== 'none' ? 'draining' : fc.enabled === false ? 'cordoned' : 'admitting';
  const fcSt = {not_enrolled: ['dash', 'grey', 'Not enrolled'], draining: ['dashed_ring', '', 'Draining'], cordoned: ['pause', 'grey', 'Cordoned'], admitting: ['ring', 'blue', 'Admitting']}[fcWord]
    || (fcWord === null ? ['triangle', 'orange', 'Unknown: the Dispatcher report is stale or lapsed'] : ['dash', 'grey', 'Not reported']);
  const acc = list(m.access?.hosts).find(v => v.host === x.name);
  const mode = acc ? (acc.mode?.override && acc.mode.override !== 'follow' ? acc.mode.override : acc.mode?.wanted || m.access?.fleet?.mode || 'off') : null;
  const modeWord = {off: 'Off', detect: 'Detect', enforce: 'Enforce'}[mode] || (mode || 'Unknown');
  const row = (scope, state, accepts) => `<tr><td>${scope}</td><td>${state}</td><td class="fl-dim">${accepts}</td></tr>`;
  return `<section class="fl-block">${section('Service state')}<table class="fl-tbl fl-svc-tbl"><thead><tr><th>Scope</th><th>State</th><th>Accepts</th></tr></thead><tbody>` +
    row('Host', `${glyph(hostSt[0], hostSt[1])} ${h.esc(hostSt[2])}${holds.cordon ? ` · ${h.chip('hold', holds.cordon.id, holdId('intent', holds.cordon.id))}` : ''}`, `jobs ${accepts ? 'yes' : 'no'}, holds ${acceptsHolds ? 'yes' : 'no'}`) +
    row('Runners', h.esc(Object.entries(counts).map(([k, v]) => `${v} ${k}`).join(', ') || 'none'), `${accepting} of ${x.rs.length}`) +
    row('Firecracker slots', `${glyph(fcSt[0], fcSt[1])} ${h.esc(fcSt[2])}${fc ? ' · <a href="#capacity/firecracker/hosts">Capacity › Firecracker</a>' : ''}`, fcWord === 'admitting' ? 'jobs yes' : fcWord ? 'jobs no' : '–') +
    row('Access mode', `${h.esc(modeWord)} <span class="fl-dim">(read-only)</span> · <a href="#settings/access">Settings</a>`, mode ? (mode === 'off' ? 'SSH not governed' : 'SSH governed') : '–') +
    `</tbody></table></section>`;
}
function hostNotices(h, x, m) {
  const out = [];
  const mt = x.host.metrics;
  if (mt) {
    const cu = mt.cpu_used || {}, foreign = mt.cpu_cores ? ((cu.plurx || 0) + (cu.other || 0)) / mt.cpu_cores : 0;
    if (foreign > 0.4) out.push(`Non-CI load at ${Math.round(foreign * 100)}% of CPU (plurx + other). Jobs placed here run slower than on an idle host.`);
    const rp = Object.entries(mt.restart_pending || {});
    if (rp.length) out.push(`Restart pending: ${rp.map(([u, l]) => `${u} is on replaced libraries (${list(l).join(', ')})`).join('; ')}. Package maintenance never restarts it; restart it when the host is idle.`);
  }
  for (const d of list(x.host.watchdog?.deferred)) out.push(`Watchdog deferred: ${d}`);
  for (const e of list(x.host.watchdog?.errors)) out.push(`Watchdog error: ${e}`);
  if (x.host.cloud) { const note = window.CIFleetOverflow?.cloudHostNote?.(m.s.overflow); if (note) return `<div class="fl-notices">${note}</div>`; }
  return out.length ? `<div class="fl-notices">${out.map(t => `<p>${glyph('triangle', 'orange')} ${h.esc(t)}</p>`).join('')}</div>` : '';
}
function hostPage(h, x, m) {
  const st = hostState(x, m), holds = hostHolds(x, m), mt = x.host.metrics;
  const facts = [x.host.cloud ? 'AWS cloud capacity, scaler-owned' : known(x.host.agent_age) ? `Agent reported ${span(x.host.agent_age)} ago` : 'No agent report',
    mt ? `${mt.cpu_cores} CPU` : '', mt ? `${gibs(mt.mem_total)} GiB` : '', plural(x.rs.length, 'runner'),
    x.host.alias && x.host.alias !== x.name ? `alias ${x.host.alias}` : '', x.host.voter ? 'Raft voter' : ''].filter(Boolean).join(' · ');
  const drainable = x.rs.filter(r => list(r.controls).includes('drain')).length;
  const holder = holds.cordon ? holds.cordon.holder : holds.queued?.requester;
  const primary = x.host.cloud ? '' : holds.cordon || holds.queued
    ? (liftable(h, holds) ? actBtn('fleet-uncordon', holds.cordon ? `Resume ${h.esc(x.name)}` : 'Withdraw cordon', {host: x.name}, '')
      : `<span class="fl-dim">${holds.cordon ? 'Cordoned' : 'Cordon queued'} by ${h.esc(holder?.login || 'another session')}${holds.queued && !holds.cordon ? ` (${h.esc(holder?.session || '')})` : ''}</span>`)
    : actBtn('fleet-cordon', `Cordon ${h.esc(x.name)}`, {host: x.name}, '');
  const menu = `<details class="fl-menu"><summary class="btn" aria-label="More actions for ${h.esc(x.name)}">⋯</summary><div class="fl-menu-list">` +
    (drainable ? actBtn('fleet-drain-host', `Drain all runners (${drainable})`, {host: x.name}, 'fl-mi') : '') +
    (x.rs.some(r => list(r.controls).includes('resume')) ? x.rs.filter(r => list(r.controls).includes('resume')).map(r => actBtn('fleet-resume', `Resume ${h.esc(r.name)}`, {runner: r.name}, 'fl-mi')).join('') : '') +
    `<a class="fl-mi" href="#journal">Journal</a><a class="fl-mi" href="#coordination/occupancy/${h.esc(enc(x.name))}">Occupancy</a><a class="fl-mi" href="#capacity/matrix">Pool matrix</a></div></details>`;
  const actions = x.host.cloud ? `<a class="btn" href="#capacity/overflow">Open Capacity › Overflow</a>` : `${primary}<a class="btn" href="#coordination/holds/${h.esc(enc(x.name))}">New hold on ${h.esc(x.name)}</a>${menu}`;
  const head = `<header class="fl-ehead"><div><h2 class="fl-ename"><span class="mono">${h.esc(x.host.cloud ? 'AWS overflow' : x.name)}</span> ${stateWord(st, h.esc)}</h2><p class="fl-dim">${h.esc(facts)}</p></div><div class="fl-eact">${actions}</div></header>`;
  const journal = journalSection(h, m, actionsFor(m, {host: x.name, runners: x.rs.map(r => r.name)}), 'host');
  return `<article class="fl-host" aria-label="Host ${h.esc(x.name)}">${head}${hostNotices(h, x, m)}<div class="fl-cols"><div class="fl-main">${runnersTable(h, x, m)}${runningHere(h, x, m)}${waitingHere(h, x, m)}${serviceState(h, x, m)}${journal}</div><div class="fl-side">${resources(h, x)}${holdsSection(h, x, m)}</div></div></article>`;
}
function renderHosts(route, h, m) {
  const want = route.id || ''; // shell.resolve decoded it
  if (!want) return `${header(h, m, 'hosts')}${hostGroups(h, m)}`;
  const pick = m.hosts.find(v => v.name === want || v.host.alias === want || list(v.host.host_names).includes(want)) || null;
  const page = pick ? hostPage(h, pick, m) : `<p class="fl-dim fl-pad">No host named <span class="mono">${h.esc(want)}</span> is reported. <a href="#fleet">All hosts</a></p>`;
  return `${header(h, m, 'hosts')}<div class="fl-split">${hostList(h, m, pick)}${page}</div>`;
}

/* ------------------------------ Runners ------------------------------ */
function renderRunners(h, m) {
  const covered = m.d.runners.filter(r => m.guardedByName.get(r.name)?.allowlisted).length;
  const counts = {};
  for (const r of m.d.runners) { const k = runnerService(r).key; counts[k] = (counts[k] || 0) + 1; }
  const diskOf = r => { const x = m.hostOfRunner(r), ds = list(x?.host.metrics?.disks); return ds.find(v => v.path === '/') || ds[0] || null; };
  const common = (() => { const c = {}; m.d.runners.filter(r => r.online && !r.cloud).forEach(r => { c[r.version] = (c[r.version] || 0) + 1; }); return Object.keys(c).sort((a, b) => c[b] - c[a])[0]; })();
  const rows = [...m.d.runners].sort((a, b) => (m.hostOfRunner(a)?.name || '').localeCompare(m.hostOfRunner(b)?.name || '') || a.name.localeCompare(b.name)).map(r => {
    const x = m.hostOfRunner(r), st = runnerService(r), rec = recoveryWord(r, m), p = m.poolOf.get(r.name), hy = r.hygiene || {}, dk = r.cloud ? null : diskOf(r);
    const below = dk && known(dk.free) && known(dk.reserve) && dk.free < dk.reserve;
    const jan = hy.janitor_status || 'missing receipt';
    return `<tr data-key="rr-${h.esc(r.name)}"><td><a class="mono" href="${h.esc(runnerHref(r.name))}">${h.esc(r.name)}</a></td><td>${x ? `<a class="mono" href="${h.esc(hostHref(x.name))}">${h.esc(x.host.cloud ? 'AWS' : x.name)}</a>` : '<span class="fl-dim">—</span>'}</td>` +
      `<td class="mono fl-pool">${p ? `<a href="#capacity/pools/${h.esc(enc(p.name))}">${h.esc(p.name)}</a>` : '—'}</td><td>${stateWord(st, h.esc)}</td><td class="fl-${rec.tone || 'dim'}">${h.esc(rec.word)}</td><td class="fl-now">${nowText(r, m, h)}</td>` +
      `<td class="mono ${r.version && common && r.version !== common ? 'fl-o' : ''}">${h.esc(String(r.version || '—').replace(/^v/, ''))}</td>` +
      `<td class="mono ${r.cloud ? 'fl-dim' : jan !== 'current' ? 'fl-o' : ''}">${r.cloud ? 'n/a' : known(hy.janitor_age) ? `${h.esc(span(hy.janitor_age))} ago${jan !== 'current' ? ` (${h.esc(jan)})` : ''}` : h.esc(jan)}</td>` +
      `<td class="mono ${below ? 'fl-o' : ''}">${r.cloud ? '<span class="fl-dim">n/a</span>' : dk ? `${gibs(dk.free)} GiB vs ${gibs(dk.reserve)}` : '<span class="fl-dim">—</span>'}</td><td class="fl-act">${runnerAction(r, m, h)}</td></tr>`;
  }).join('');
  const sum = [counts.in ? `${counts.in} in service` : '', counts.requested ? `${counts.requested} drain requested` : '', counts.drained ? `${counts.drained} drained` : '', counts.off ? `${counts.off} offline` : '', counts.unknown ? `${counts.unknown} not observed` : ''].filter(Boolean).join(' · ');
  const rec = h.recovery.state;
  const pending = rec.request ? `<p class="fl-notice">${glyph('dashed_ring')} A guarded start (request <span class="mono">${h.esc(rec.request.request_id)}</span>) awaits a recorded result. ${actBtn('recovery-lookup', 'Look up request')}</p>` : '';
  return `${header(h, m, 'runners')}<div class="fl-page">${pending}${section(`Runners <span class="mono">${m.d.runners.length}</span>`, h.esc(`${sum} · ${covered} recovery-covered`))}` +
    `<table class="fl-tbl fl-roster"><thead><tr><th>Runner</th><th>Host</th><th>Pool</th><th>Service</th><th>Recovery</th><th>Now</th><th>Version</th><th>Janitor last run</th><th>Disk free vs reserve</th><th></th></tr></thead><tbody>${rows}</tbody></table>` +
    `<p class="fl-dim fl-foot">Recovery is the guarded-recovery cover (<a href="#settings/recovery">Settings › Recovery policy</a>): an automation switch, not a service state. Registration alone does not qualify a runner.</p></div>`;
}

/* ------------------------------ Runner page ------------------------------ */
function findRunner(m, id) {
  const want = String(id || ''); // route.id, which shell.resolve decoded
  const byGuard = m.guarded.find(g => g.id === want);
  if (byGuard) return {r: byGuard.registration || m.d.runnerBy.get(byGuard.registrationName) || null, g: byGuard};
  const r = m.d.runnerBy.get(want) || m.d.runners.find(v => String(v.id) === want || v.uuid === want) || null;
  return {r, g: r ? m.guardedByName.get(r.name) || null : m.guarded.find(g => g.name === want) || null};
}
/* The recovery controller follows the guarded runner this page shows. */
function syncRecovery(h, route) {
  const m = model(h);
  if (!m) return;
  const {g} = findRunner(m, route.id);
  if (g && h.recovery.state.selected !== g.id) h.recovery.select(g.id);
}
function evidenceList(h, r, m) {
  if (r.cloud) return window.CIFleetOverflow.runnerEvidence(r, m.s.overflow?.runners?.[r.name]);
  const hy = r.hygiene || {}, sd = r.shutdown || {};
  const rows = [['Activity', runnerService(r).word], ['Slots / busy', `${r.capacity ?? 'unknown'} / ${r.busy ?? 'unknown'}`], ['Version', r.version], ['Labels', list(r.labels).join(', ')], ['Agent', r.agent],
    ['Janitor', hy.janitor_status], ['Cache / _work', [hy.cache_bytes, hy.work_bytes].map(v => known(v) ? gibs(v, 1) + ' GiB' : 'unknown').join(' / ')], ['cache.dir', hy.cache_dir],
    ['Shutdown policy', sd.state || (sd.applied ? 'applied' : '')], ['Configured / expected timeout', `${sd.configured ?? 'unknown'} / ${sd.expected ?? 'unknown'}`],
    ['Libraries awaiting restart', list(r.restart_pending).join(', ')], ['Forgejo id', r.id], ['Scope', r.scope_repo || r.scope], ['Labels state', r.labels_state]];
  return `<dl class="fl-dl">${rows.map(([k, v]) => `<dt>${h.esc(k)}</dt><dd class="mono">${h.esc(v ?? '') || '—'}</dd>`).join('')}</dl>`;
}
function renderRunner(route, h, m) {
  const {r, g} = findRunner(m, route.id);
  const name = r?.name || g?.name || String(route.id || '');
  if (!r && !g) return `${header(h, m, 'runners')}<p class="fl-dim fl-pad">No runner named <span class="mono">${h.esc(name)}</span> is registered or enrolled. <a href="#fleet/runners">All runners</a></p>`;
  const x = r ? m.hostOfRunner(r) : null, st = r ? runnerService(r) : {glyph: 'triangle', tone: 'orange', word: 'registration not matched', key: 'unknown'};
  const rec = r ? recoveryWord(r, m) : {word: g.allowlisted ? 'covered' : 'paused', tone: '', g};
  const p = r ? m.poolOf.get(r.name) : null, vm = r ? vmOf(r, x) : null;
  const stale = r && m.d.stale.has(r.name);
  const facts = [x ? `on <a class="mono" href="${h.esc(hostHref(x.name))}">${h.esc(x.host.cloud ? 'AWS overflow' : x.name)}</a>` : g ? `on ${h.esc(g.host)}` : '', p ? `pool ${h.chip('pool', p.name)}` : '',
    r?.vm ? `VM <span class="mono">${h.esc(r.vm)}</span>` : '', r?.id != null ? `Forgejo runner <span class="mono">${h.esc(r.id)}</span>` : '', g ? `guarded ${g.operation === 'start_service' ? 'service' : 'VM'} <span class="mono">${h.esc(g.id.slice(0, 8))}</span>` : ''].filter(Boolean).join(' · ');
  const acts = [r ? runnerAction(r, m, h).replace(/ sm"/, '"') : '', stale ? actBtn('fleet-delete', `Delete ${h.esc(r.name)}`, {runner: r.name}, 'danger') : ''].join('');
  const head = `<header class="fl-ehead"><div><h2 class="fl-ename"><span class="mono">${h.esc(name)}</span> ${stateWord(st, h.esc)}</h2><p class="fl-dim">${facts}</p></div><div class="fl-eact">${acts}</div></header>`;
  const svc = r ? `<section class="fl-block">${section('Service state')}<table class="fl-tbl"><tbody>
    <tr><td>Runner</td><td>${stateWord(st, h.esc)}</td><td class="fl-dim">${acceptsJobs(r) ? 'accepts jobs' : 'accepts no jobs'}</td></tr>
    <tr><td>Now</td><td colspan="2">${nowText(r, m, h)}</td></tr>
    <tr><td>VM</td><td colspan="2">${vm ? `<span class="mono">${h.esc(vm.name)}</span> ${h.esc(String(vm.status || '').toLowerCase())}${vm.memory_limit ? ` · ${h.esc(vm.memory_limit)}` : ''}${vm.paused ? ' · watchdog paused' : ''}` : r.cloud ? 'AWS overflow VM, scaler-owned' : '<span class="fl-dim">none reported</span>'}</td></tr>
    ${r.pause ? `<tr><td>Pause marker</td><td colspan="2">by ${h.esc(r.pause.by)} at <span class="mono">${h.esc(clock(r.pause.at))}</span>${r.pause.reason ? `: ${h.esc(r.pause.reason)}` : ''}${r.pause.confirmed_at ? ` · confirmed stopped ${h.esc(clock(r.pause.confirmed_at))}` : ' · not confirmed stopped'}${r.pause.action_id ? ` · ${h.chip('action', r.pause.action_id, shortId(r.pause.action_id))}` : ''}</td></tr>` : ''}
    ${r.start_deferred ? `<tr><td>Watchdog</td><td colspan="2">start deferred at ${h.esc(clock(r.start_deferred.at))}: ${h.esc(r.start_deferred.reason)}</td></tr>` : ''}
    </tbody></table></section>` : '';
  const recovery = recoverySection(h, r, g, m, rec);
  const evidence = r ? `<section class="fl-block">${section('Evidence')}${evidenceList(h, r, m)}${stale ? `<p class="fl-o">${glyph('triangle', 'orange')} Stale registration: offline and not in the roster. <a href="#fleet/drift">Fleet › Drift</a></p>` : ''}</section>` : '';
  const journal = journalSection(h, m, r ? actionsFor(m, {runners: [r.name]}) : [], 'runner');
  return `${header(h, m, 'runners')}<div class="fl-page fl-runner">${head}<div class="fl-cols"><div class="fl-main">${svc}${recovery}${journal}</div><div class="fl-side">${evidence}</div></div></div>`;
}
function recoverySection(h, r, g, m, rec) {
  const sup = h.supervisor.state.data;
  if (!g) return `<section class="fl-block">${section('Automatic recovery', '<a href="#settings/recovery">Recovery policy</a>')}<p>${glyph('dash', 'grey')} Not covered. Guarded recovery has no reviewed binding for this runner, so nothing starts it on its own; Start uses the plain path. ${sup ? '' : h.supervisor.state.error ? `<span class="fl-o">Recovery policy unavailable: ${h.esc(h.supervisor.state.error)}</span>` : '<span class="fl-dim">Loading the recovery policy…</span>'}</p></section>`;
  const R = window.CIFleetRecovery, s = h.recovery.state, now = Date.now() / 1000;
  const ctx = {runners: m.guarded, supervisor: sup, snapshot: m.s};
  const parts = R.sections(s, g, now, ctx);
  const acts = `${sup ? actBtn('fleet-recovery-policy', g.allowlisted ? 'Pause recovery for this runner' : 'Resume recovery for this runner', {runner: g.id}) : ''}${g.resource.breaker ? actBtn('fleet-breaker', 'Reset breaker', {runner: g.id}, 'sm danger') : ''}`;
  return `<section class="fl-block fl-recovery">${section(`Automatic recovery · <span class="fl-${rec.tone || 'dim'}">${h.esc(rec.word)}</span>`, acts)}${parts.status}${parts.decision}${parts.chain}${parts.limits}${parts.history}</section>`;
}

/* ------------------------------ Drift ------------------------------ */
const SEV = {blocking: ['Blocking', 'diamond', 'orange'], critical: ['Blocking', 'diamond', 'orange'], warn: ['Warning', 'triangle', 'orange'], warning: ['Warning', 'triangle', 'orange'], info: ['Info', 'dash', 'grey']};
/* The same wording as Now and Jobs (DESIGN.md §2.3, "Why waiting"). */
function driftTitle(f, h) {
  const code = v => `<span class="mono">${h.esc(v)}</span>`;
  const m = /^Pool (.+) has (\d+) of (\d+) runners online$/.exec(f.title || '');
  if (f.kind === 'pool_offline' && m) return `Offline pool ${code(m[1])}`;
  if (f.kind === 'pool_degraded' && m) return `Pool under pressure ${code(m[1])}`;
  if (f.kind === 'unsatisfiable') return `Unsatisfiable: no registered runner has ${list(f.labels).map(code).join(', ') || 'these labels'}`;
  if (f.kind === 'single_host_pool' || f.kind === 'single_host') return `Single-host pool ${code(list(f.pools)[0] || '')}`;
  return h.esc(f.title || String(f.kind || '').replace(/_/g, ' '));
}
const KNOWN = new Set(['severity', 'kind', 'title', 'fix']);
function driftFacts(f, h, m) {
  const out = [];
  const name = v => typeof v === 'string' ? v : v?.runner || v?.host || JSON.stringify(v);
  const runnerRef = n => m.d.runnerBy.get(n) ? `<a class="mono" href="${h.esc(runnerHref(n))}">${h.esc(n)}</a>` : `<span class="mono">${h.esc(n)}</span>`;
  const hostRef = n => { const x = m.hosts.find(v => v.name === n || v.host.alias === n || list(v.host.host_names).includes(n)); return x ? `<a class="mono" href="${h.esc(hostHref(x.name))}">${h.esc(n)}</a>` : `<span class="mono">${h.esc(n)}</span>`; };
  for (const [k, v] of Object.entries(f)) {
    if (KNOWN.has(k) || v === null || v === undefined || (Array.isArray(v) && !v.length)) continue;
    let val;
    if (k === 'runners') val = v.map(r => { const n = name(r); const rs = m.d.runnerBy.get(n); const x = rs && m.hostOfRunner(rs);
      const extra = typeof r === 'object' ? [list(r.roster_only).length ? `in roster only: ${r.roster_only.join(', ')}` : '', list(r.live_only).length ? `registered only: ${r.live_only.join(', ')}` : ''].filter(Boolean).join('; ') : f.reasons?.[n] || '';
      return `${runnerRef(n)}${x ? ` on ${hostRef(x.name)}` : ''}${rs ? `, ${h.esc(rs.offline_reason || runnerService(rs).word)}` : ''}${extra ? ` (${h.esc(extra)})` : ''}`; }).join('; ');
    else if (k === 'hosts') val = v.map(x => typeof x === 'string' ? hostRef(x) : `${hostRef(x.host)} ${h.esc([String(x.coverage || '').replace(/_/g, ' '), x.reason].filter(Boolean).join(': '))}`).join('; ');
    else if (k === 'jobs') val = v.map(j => `<a href="#jobs/job/${h.esc(j)}" class="mono">job ${h.esc(j)}</a>`).join(', ');
    else if (k === 'reasons' && f.runners) continue;
    else if (k === 'offline_since' || k === 'next_schedule') val = h.esc(h.fmtStamp(v));
    else if (k === 'mem_total') val = `${gibs(f.committed, 1)} of ${gibs(v, 1)} GiB promised`;
    else if (k === 'committed') continue;
    else if (k === 'versions' && typeof v === 'object') val = Object.entries(v).map(([ver, ns]) => `${h.esc(ver)}: ${h.esc([].concat(ns).join(', '))}`).join('; ') + (f.common ? ` (most runners: ${h.esc(f.common)})` : '');
    else if (k === 'common') continue;
    else if (k === 'last_hold') val = v ? h.esc(`${v.kind} ${String(v.id || '').slice(0, 8)} by ${v.holder} · ${v.purpose || ''} · ${v.state} ${h.fmtStamp(v.ended_at)}`) : 'none in the ledger’s history';
    else if (k === 'holds' && typeof v === 'object') val = Object.entries(v).flatMap(([r, hs]) => [].concat(hs).map(x => `${h.esc(r)}: ${h.esc(`${x.kind} ${String(x.id || '').slice(0, 8)} by ${x.holder} until ${h.fmtStamp(x.expires_at)}`)}`)).join('; ');
    else val = h.esc(Array.isArray(v) ? v.map(e => typeof e === 'object' ? JSON.stringify(e) : e).join(', ') : typeof v === 'object' ? JSON.stringify(v) : v);
    out.push(`<span class="fl-fk">${h.esc(k.replace(/_/g, ' '))}</span> ${val}`);
  }
  return out.length ? `<p class="fl-ffacts">${out.join('<span class="sep"> · </span>')}</p>` : '';
}
function driftActions(f, h, m) {
  const out = [];
  const pool = /^Pool (.+) has/.exec(f.title || '')?.[1] || list(f.pools)[0];
  const incident = pool ? list(m.att?.items).find(i => i.pool === pool && i.target?.route === 'incident') : null;
  if (incident) out.push(`<a class="btn" href="#now/incident/${h.esc(enc(incident.id))}">Open incident</a>`);
  else if (pool) out.push(`<a class="btn" href="#capacity/pools/${h.esc(enc(pool))}">Open pool</a>`);
  if (f.kind === 'unsatisfiable') out.push('<a class="btn" href="#jobs?state=waiting&amp;why=unsatisfiable">Open waiting jobs</a>');
  for (const r of list(f.runners)) {
    const n = typeof r === 'string' ? r : r.runner, rs = m.d.runnerBy.get(n);
    if (f.kind === 'stale') out.push(actBtn('fleet-delete', `Delete runner`, {runner: n}, 'danger'));
    else if (rs && runnerService(rs).key === 'off' && (m.guardedByName.get(n) || list(vmOf(rs, m.hostOfRunner(rs))?.controls).includes('start_vm'))) out.push(actBtn('fleet-start', `Start ${h.esc(n)}`, {runner: n}, ''));
  }
  return out.join('');
}
function findingRow(f, id, h, m, routeId) {
  const [word, g, tone] = SEV[f.severity] || [String(f.severity || 'info'), 'dash', 'grey'];
  return `<article class="fl-finding${routeId === id ? ' sel' : ''}" id="drift-${h.esc(id)}" data-key="f-${h.esc(id)}"><span class="fl-fg">${glyph(g, tone)}</span><div class="fl-fbody">` +
    `<h3><span class="tag ${tone}">${h.esc(f.kind === 'stale' ? 'Stale' : word)}</span> ${driftTitle(f, h)} <a class="fl-anchor mono" href="#fleet/drift/${h.esc(id)}" aria-label="Link to this finding">#</a></h3>${driftFacts(f, h, m)}` +
    `${f.fix ? `<p class="fl-fix"><span class="fl-dim">Fix</span> ${h.esc(f.fix)}</p>` : ''}</div><div class="fl-fact">${driftActions(f, h, m)}</div></article>`;
}
function hygiene(h, m) {
  const online = m.d.runners.filter(r => !r.cloud && (r.online || m.d.stale.has(r.name)));
  const cloud = m.d.runners.filter(r => r.online && r.cloud).length;
  const c = {}; online.filter(r => r.online).forEach(r => { c[r.version] = (c[r.version] || 0) + 1; });
  const common = Object.keys(c).sort((a, b) => c[b] - c[a])[0];
  let attn = 0;
  const rows = online.map(r => {
    const hy = r.hygiene || {}, x = m.hostOfRunner(r), ds = list(x?.host.metrics?.disks), dk = ds.find(v => v.path === '/') || ds[0];
    const odd = r.version && r.version !== common, jan = hy.janitor_status || 'missing receipt', janBad = jan !== 'current';
    const below = dk && known(dk.free) && known(dk.reserve) && dk.free < dk.reserve;
    if (odd || janBad || below) attn++;
    return `<tr data-key="hy-${h.esc(r.name)}"><td><a class="mono" href="${h.esc(runnerHref(r.name))}">${h.esc(r.name)}</a></td><td class="mono">${x ? h.esc(x.name) : '—'}</td>` +
      `<td class="mono ${odd ? 'fl-o' : ''}">${h.esc(String(r.version || '—').replace(/^v/, ''))}${odd ? ' (differs)' : ''}</td>` +
      `<td class="mono ${janBad ? 'fl-o' : ''}">${known(hy.janitor_age) ? `${h.esc(span(hy.janitor_age))} ago${janBad ? ` (${h.esc(jan)})` : ''}` : h.esc(jan)}</td>` +
      `<td class="mono">${hy.cache_dir ? h.esc(hy.cache_dir) : known(hy.cache_bytes) ? `${gibs(hy.cache_bytes, 1)} GiB` : '—'}${hy.cache_dir && known(hy.cache_bytes) ? ` <span class="fl-dim">${gibs(hy.cache_bytes, 1)} GiB</span>` : ''}</td>` +
      `<td class="mono">${known(hy.work_bytes) ? `${gibs(hy.work_bytes, 1)} GiB` : hy.work_state ? h.esc(hy.work_state) : '—'}</td>` +
      `<td class="mono ${below ? 'fl-o' : ''}">${dk ? `${gibs(dk.free)} GiB vs ${gibs(dk.reserve)}${below ? ' · below reserve' : ''}` : `<span class="fl-dim">${x?.host.metrics ? 'not reported' : 'no agent'}</span>`}</td></tr>`;
  }).join('');
  const note = cloud ? `${plural(cloud, 'AWS overflow runner')} not listed: each VM starts fresh and the scaler ends it (<a href="#capacity/overflow">Capacity › Overflow</a>).` : '';
  return {attn, count: online.length, html: `<table class="fl-tbl fl-hygiene"><thead><tr><th>Runner</th><th>Host</th><th>Version</th><th>Janitor last run</th><th>cache.dir</th><th>_work</th><th>Disk free vs reserve</th></tr></thead><tbody>${rows}</tbody></table>${note ? `<p class="fl-dim fl-foot">${note}</p>` : ''}`};
}
/* A finding's anchor: its kind and what it is about (a pool, one runner or one host), so a link keeps
   naming the same finding when others appear or clear. Same kind and subject twice: told apart by title. */
const slug = v => String(v).toLowerCase().replace(/[^a-z0-9._-]+/g, '_').replace(/^_+|_+$/g, '');
function titleHash(t) { let x = 5381; for (const c of String(t || '')) x = (x * 33 + c.codePointAt(0)) >>> 0; return x.toString(36); }
function driftKeys(findings) {
  const base = findings.map(f => {
    const one = v => (list(v).length === 1 ? (typeof v[0] === 'string' ? v[0] : v[0]?.runner || v[0]?.host || '') : '');
    const subject = f.pool || one(f.runners) || one(f.hosts) || '';
    return subject ? `${f.kind}-${slug(subject)}` : String(f.kind);
  });
  return base.map((k, i) => base.indexOf(k) === base.lastIndexOf(k) ? k : `${k}-${titleHash(findings[i].title)}`);
}
function renderDrift(route, h, m) {
  const keys = driftKeys(list(m.s.drift));
  const all = list(m.s.drift).map((f, i) => ({f, i: keys[i]}));
  const stale = all.filter(({f}) => f.kind === 'stale');
  const findings = all.filter(({f}) => f.kind !== 'stale');
  const by = k => findings.filter(({f}) => SEV[f.severity]?.[0] === k).length;
  const kpi = (n, label, g = '', tone = '') => `<div class="fl-kpi"><span class="mono n">${n}</span><span class="${n && tone ? 'fl-o' : ''}">${n && g ? glyph(g, tone) + ' ' : ''}${label}</span></div>`;
  const staleCount = stale.reduce((n, {f}) => n + Math.max(1, list(f.runners).length), 0);
  const hy = hygiene(h, m);
  const rid = route.id || ''; // shell.resolve decoded it
  return `${header(h, m, 'drift')}<div class="fl-page fl-drift"><div class="fl-kpis">${kpi(findings.length, 'Findings')}${kpi(by('Blocking'), 'Blocking', 'diamond', 'orange')}${kpi(by('Warning'), 'Warnings', 'triangle', 'orange')}${kpi(by('Info'), 'Info')}${kpi(staleCount, 'Stale registrations', 'triangle', 'orange')}</div>` +
    `${section('Findings', 'Same wording as Now and Jobs · <a href="#journal">Recent control actions are in the Journal</a>')}${findings.length ? findings.map(({f, i}) => findingRow(f, i, h, m, rid)).join('') : '<p class="fl-dim">No drift: the roster, the registrations and the agents agree.</p>'}` +
    `${section('Stale registrations', `<span class="mono">${staleCount} · not counted in the ${plural(findings.length, 'finding')}</span>`)}${stale.length ? stale.map(({f, i}) => findingRow(f, i, h, m, rid)).join('') : '<p class="fl-dim">No stale registrations.</p>'}` +
    `${section('Runner hygiene', h.esc(`${plural(hy.count, 'runner')}${stale.length ? ` and ${plural(staleCount, 'stale registration')}` : ''} · janitor, cache and disk reserve · ${hy.attn} need attention`))}${hy.count ? hy.html : '<p class="fl-dim">No online runners.</p>'}</div>`;
}

/* ------------------------------ the module ------------------------------ */
const withModel = (h, fn) => { const m = model(h); if (m) fn(m); };
const byRunner = (m, el) => m.d.runnerBy.get(el.dataset.runner);
/* The Hosts list, with no host selected: the only Fleet page whose address carries a selection. */
const isList = route => !route.id && route.sub !== 'runners' && route.sub !== 'drift';
/* The selection changed: record it in the address and draw again. */
function changed(h) { h.setQuery?.(LIST, F.format(st.f, SHAPE)); h.renderRoute(); F.syncSearch(st.f); }
window.CIFleetPages.fleet = {
  render(route, h) {
    const m = model(h);
    if (!m) return `${header(h, null, route.sub)}<p class="fl-dim fl-pad">${h.state.error ? 'Collector unreachable; retrying.' : 'Loading the fleet…'}</p>`;
    if (route.sub === 'drift') return renderDrift(route, h, m);
    if (route.sub === 'runners') return route.id ? renderRunner(route, h, m) : renderRunners(h, m);
    return renderHosts(route, h, m);
  },
  act: {
    ...Object.fromEntries(F.ACTS.map(name => [name, (el, h) => { if (F.handle(name, el.dataset, SHAPE, st.f, st.fui)) changed(h); }])),
    'fleet-vms'(el, h) { st.vms = !st.vms; h.renderRoute(); },
    'fleet-expand'(el, h) {
      const n = el.dataset.runner, open = el.getAttribute('aria-expanded') === 'true';
      if (open) { ui.expanded.delete(n); ui.collapsed.add(n); } else { ui.collapsed.delete(n); ui.expanded.add(n); }
      h.renderRoute();
    },
    'fleet-drain'(el, h) { withModel(h, m => { const r = byRunner(m, el); if (r) drainSheet(h, r, m); }); },
    'fleet-resume'(el, h) { withModel(h, m => { const r = byRunner(m, el); if (r) resumeSheet(h, r, m); }); },
    'fleet-start'(el, h) { withModel(h, m => { const r = byRunner(m, el); if (r) startSheet(h, r, m); }); },
    'fleet-delete'(el, h) { deleteSheet(h, el.dataset.runner); },
    'fleet-cordon'(el, h) { withModel(h, m => { const x = m.hosts.find(v => v.name === el.dataset.host); if (x) cordonSheet(h, x, m); }); },
    'fleet-uncordon'(el, h) { withModel(h, m => { const x = m.hosts.find(v => v.name === el.dataset.host); if (x) uncordonSheet(h, x, m); }); },
    'fleet-drain-host'(el, h) { el.closest('details')?.removeAttribute('open'); withModel(h, m => { const x = m.hosts.find(v => v.name === el.dataset.host); if (x) drainHostSheet(h, x, m); }); },
    'fleet-recovery-policy'(el, h) { withModel(h, m => { const g = m.guarded.find(v => v.id === el.dataset.runner); if (g) recoveryPolicySheet(h, g); }); },
    'fleet-breaker'(el, h) { withModel(h, m => { const g = m.guarded.find(v => v.id === el.dataset.runner); if (g) breakerSheet(h, g); }); },
    'recovery-lookup'(el, h) { Promise.resolve(h.recovery.lookup()).finally(() => h.renderRoute()); },
  },
  onRoute(route, h) {
    if (isList(route)) { st.f = F.parse(route.query, SHAPE); st.fui.open = ''; }
    if (route.sub === 'runners' && route.id) syncRecovery(h, route);
    if (!ui.timer) ui.timer = setInterval(() => { if (!document.hidden) refresh(h); }, 5000);
    refresh(h);
  },
};
/* For tests: the pure readings behind the pages. */
window.CIFleetPages.fleet.internals = {ui, st, hostItems,runnerService, hostState, hostHolds, drainAfter, span, findRunner, model, hygiene, recoveryPolicySheet};
})();
