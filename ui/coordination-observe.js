'use strict';
// The Coordination Observability surface (registered with ui/coordination.js): what holds and what runs on
// each host. Four counts from the brief and the activity view; a six-hour occupancy timeline per host
// (GET /api/occupancy); the unclaimed-activity list (GET /api/activity, cifleet/activity_match.py): activity no
// claim accounts for, holds held but idle, and hosts whose agent cannot observe. page-coordination.js renders
// these parts; every section degrades on its own when its read is absent.
(() => {
const GIB = 2 ** 30;
const ROW_PX = 12;
const list = v => Array.isArray(v) ? v : [];
const num = v => typeof v === 'number' && Number.isFinite(v) ? v : null;
const KIND_WORD = {session: 'LOGIN', service: 'SERVICE', container: 'CONTAINER', user: 'USER PROCESSES', process: 'PROCESS'};

// -- lookups across reads ------------------------------------------------------------
const data = (ctx, key) => ctx.res(key).data;
const briefHolds = ctx => [...list(data(ctx, 'brief')?.claims), ...list(data(ctx, 'brief')?.intents)];
const briefHosts = ctx => list(data(ctx, 'brief')?.hosts);
// The brief host an activity or occupancy host name means: activity names hosts by alias, occupancy by name.
const briefHost = (ctx, name) => briefHosts(ctx).find(x => x.alias === name) || briefHosts(ctx).find(x => x.host === name) || null;
const scoped = (ctx, name) => {
  if (ctx.inScope(name)) return true;
  const b = briefHost(ctx, name);
  return !!b && (ctx.inScope(b.host) || ctx.inScope(b.alias));
};
const holdHosts = hold => list(hold.resources).filter(r => typeof r === 'string' && r.startsWith('host:')).map(r => r.slice(5));
const holdInScope = (ctx, hold) => !ctx.route.host || holdHosts(hold).some(x => scoped(ctx, x));
const hostLabel = (ctx, name) => {
  const b = briefHost(ctx, name);
  const other = b ? (b.alias === name ? b.host : b.alias) : null;
  return `<span class="mono">${ctx.h.esc(name)}</span>${other && other !== name ? ` <span class="dim small">(${ctx.h.esc(other)})</span>` : ''}`;
};
const hostLink = (ctx, name) => ctx.route.host ? ''
  : ` <a class="small" href="#coordination/occupancy/${encodeURIComponent(name)}" aria-label="Show ${ctx.h.esc(name)} only">this host only</a>`;
const size = (ctx, hold) => !hold ? 'size not in the brief' : hold.kind === 'intent' ? 'intent · reserves no size'
  : `${ctx.mib(hold.need?.memory_mib)} memory · ${num(hold.need?.cpus) ?? '—'} CPU`;
const cores = v => num(v) === null ? '— CPU' : `${+v.toFixed(1)} CPU`;
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

// -- 1. summary counts ---------------------------------------------------------------
function kpi(ctx, label, value, sub, tone = '') {
  return `<div class="kpi"><span class="eyebrow">${ctx.h.esc(label)}</span><span class="kpi-v mono ${tone}">${ctx.h.esc(value)}</span>${sub.startsWith('<span') ? sub : `<span class="dim small">${sub}</span>`}</div>`;
}
function readGap(ctx, key, what) {
  const r = ctx.res(key);
  return ctx.h.esc(`${what} ${r.absent ? 'not served by this collector yet' : r.error && !r.data ? 'unavailable' : 'loading…'}`);
}
function kpis(ctx) {
  const {esc} = ctx.h, b = data(ctx, 'brief'), a = data(ctx, 'activity');
  const where = ctx.route.host ? ` on ${esc(ctx.route.host)}` : '';
  const tiles = [];
  if (b) {
    const claims = list(b.claims).filter(c => holdInScope(ctx, c)), intents = list(b.intents).filter(c => holdInScope(ctx, c));
    const claimHosts = new Set(claims.flatMap(holdHosts));
    tiles.push(kpi(ctx, 'Active claims', claims.length, claims.length ? `on ${plural(claimHosts.size, 'host')}${where}` : `no host is claimed${where}`));
    tiles.push(kpi(ctx, 'Open intents', intents.length, intents.length ? `changes declared${where}` : `no change declared${where}`));
  } else {
    tiles.push(kpi(ctx, 'Active claims', '—', readGap(ctx, 'brief', 'brief')));
    tiles.push(kpi(ctx, 'Open intents', '—', readGap(ctx, 'brief', 'brief')));
  }
  if (a && Array.isArray(a.unattributed)) {
    const items = a.unattributed.filter(x => scoped(ctx, x.host));
    const contended = items.filter(x => x.contended).length;
    tiles.push(kpi(ctx, 'Unclaimed activity', items.length, items.length ? `${contended} competing with waiting or slowed CI` : `none on observed hosts${where}`, items.length ? 'coral' : ''));
  } else tiles.push(kpi(ctx, 'Unclaimed activity', '—', readGap(ctx, 'activity', 'host activity')));
  if (b) {
    const claimed = list(b.hosts).filter(x => list(x.claims).length && (scoped(ctx, x.host) || scoped(ctx, x.alias)));
    if (claimed.some(x => !Array.isArray(x.waiting_jobs))) tiles.push(kpi(ctx, 'Jobs waiting on claimed hosts', '—', ctx.notServed('waiting jobs per host')));
    else {
      const waiting = claimed.reduce((sum, x) => sum + x.waiting_jobs.length, 0);
      tiles.push(kpi(ctx, 'Jobs waiting on claimed hosts', waiting, claimed.length
        ? `a runner on ${plural(claimed.length, 'claimed host')} could take them` : `no host is claimed${where}`, waiting ? 'amber' : ''));
    }
  } else tiles.push(kpi(ctx, 'Jobs waiting on claimed hosts', '—', readGap(ctx, 'brief', 'brief')));
  return `<div class="kpis obs-kpis" data-key="obs-kpis">${tiles.join('')}</div>`;
}

// -- 2. occupancy timeline -----------------------------------------------------------
// Greedy rows so bars of one kind never overlap: {placed: [{item, row}], rows}.
function pack(items, now) {
  const ends = [];
  const placed = items.slice().sort((x, y) => x.start - y.start).map(item => {
    const end = item.end ?? now;
    let row = ends.findIndex(e => e <= item.start);
    if (row < 0) { row = ends.length; ends.push(end); } else ends[row] = end;
    return {item, row};
  });
  return {placed, rows: Math.max(1, ends.length)};
}
function bar(ctx, o, cls, item, row, label) {
  const span = Math.max(1, o.now - o.since), open = item.end == null;
  const s = Math.max(o.since, Math.min(o.now, item.start)), e = Math.max(s, Math.min(o.now, open ? o.now : item.end));
  const left = (s - o.since) / span * 100, width = Math.min(100 - left, Math.max(0.4, (e - s) / span * 100));
  const text = `${label} · ${ctx.h.fmtClock(item.start)} to ${open ? 'now, still open' : ctx.h.fmtClock(item.end)}`;
  return `<span class="obs-bar ${cls}${open ? ' open' : ''}" role="img" tabindex="0" aria-label="${ctx.h.esc(text)}" title="${ctx.h.esc(text)}" style="left:${left.toFixed(2)}%;width:${width.toFixed(2)}%;top:${row * ROW_PX + 3}px"></span>`;
}
function lane(ctx, o, name, items, cls, label, empty) {
  const {placed, rows} = pack(items, o.now);
  const bars = placed.map(({item, row}) => bar(ctx, o, typeof cls === 'function' ? cls(item) : cls, item, row, label(item))).join('');
  return `<div class="obs-lane" role="group" aria-label="${ctx.h.esc(`${name}: ${items.length ? `${items.length} in the window` : empty}`)}"><span class="obs-lane-name dim small">${ctx.h.esc(name)}</span>
    <div class="obs-track" style="height:${rows * ROW_PX + 6}px">${bars}${items.length ? '' : `<span class="obs-none dim small">${ctx.h.esc(empty)}</span>`}</div></div>`;
}
function ticks(ctx, o) {
  const span = Math.max(1, o.now - o.since), step = o.hours > 8 ? 7200 : 3600;
  const out = [];
  for (let t = Math.ceil(o.since / step) * step; t < o.now - span * 0.06; t += step) {
    out.push(`<span class="obs-tick" style="left:${((t - o.since) / span * 100).toFixed(2)}%">${ctx.h.esc(ctx.h.fmtClock(t))}</span>`);
  }
  out.push('<span class="obs-tick now" style="left:100%">now</span>');
  return out.join('');
}
function occupancy(ctx) {
  const {esc} = ctx.h, o = data(ctx, 'occupancy');
  const head = `<div class="sechead"><h2 id="obs-occ-h">Host occupancy, last ${esc(o?.hours ?? 6)} hours</h2>${o ? `
    <div class="legend" aria-label="Legend"><span><i class="sw obs-sw-job"></i>CI job</span><span><i class="sw obs-sw-fail"></i>CI job, failed</span><span><i class="sw obs-sw-claim"></i>Claim</span><span><i class="sw obs-sw-intent"></i>Intent</span><span><i class="sw obs-sw-act"></i>Unclaimed activity</span><span><i class="sw obs-sw-open"></i>Still open, runs to now</span></div>` : ''}</div>`;
  const src = ctx.source('occupancy', 'Host occupancy');
  if (!o) return `<section class="coord-section" aria-labelledby="obs-occ-h" data-key="obs-occ">${head}${src}</section>`;
  const hosts = list(o.hosts).filter(x => scoped(ctx, x.host));
  const notes = list(o.incomplete).map((t, i) => `<li data-key="obs-inc-${i}">${esc(t)}</li>`).join('');
  const holdLabel = word => hd => `${word} ${ctx.short(hd.id)} · ${ctx.holderText(hd.holder)} · ${hd.purpose || 'no purpose'} · ${hd.state}${hd.end == null ? `, expires ${ctx.h.fmtClock(hd.expires_at)}` : ''}`;
  const rows = hosts.map(x => {
    const cov = x.coverage, observed = !!cov && cov.state === 'observed', excluded = !!cov && cov.state === 'excluded';
    const holds = list(x.holds), claims = holds.filter(hd => hd.kind !== 'intent'), intents = holds.filter(hd => hd.kind === 'intent');
    const actLane = observed
      ? lane(ctx, o, 'Unclaimed', list(x.activity), 'act', a => `Unclaimed ${(KIND_WORD[a.kind] || a.kind || '').toLowerCase()} · ${a.user || 'no user'} · ${a.command || ''} · from first seen`, 'none ongoing')
      : excluded ? `<div class="obs-lane" role="group" aria-label="Unclaimed activity: excluded"><span class="obs-lane-name dim small">Unclaimed</span><div class="obs-track"><span class="obs-none small dim">${esc(cov.reason || 'excluded from activity detection')}</span></div></div>`
      : `<div class="obs-lane" role="group" aria-label="Unclaimed activity: not observed"><span class="obs-lane-name dim small">Unclaimed</span><div class="obs-track unobserved"><span class="obs-none small">Not observed: ${esc(cov ? cov.reason || cov.state : 'no coverage reported for this host')}. No bars here is not no activity.</span></div></div>`;
    return `<div class="obs-host${observed || excluded ? '' : ' unobserved'}" data-key="obs-host-${esc(x.host)}">
      <div class="obs-hosthead"><strong>${hostLabel(ctx, x.host)}</strong>${observed ? '' : excluded ? ' <span class="badge">EXCLUDED</span>' : ' <span class="badge amber">NOT OBSERVED</span>'}${hostLink(ctx, x.host)}</div>
      ${lane(ctx, o, 'CI jobs', list(x.jobs), j => j.status === 'failure' ? 'job fail' : 'job', j => `CI job ${j.name || j.job_id} (${j.repo || 'repo unknown'}) · runner ${j.runner || '—'} · ${j.status}`, 'no job ran')}
      ${lane(ctx, o, 'Claims', claims, 'claim', holdLabel('Claim'), 'no claim')}
      ${lane(ctx, o, 'Intents', intents, 'intent', holdLabel('Intent'), 'no intent')}
      ${actLane}</div>`;
  }).join('');
  const axis = `<div class="obs-axis" aria-hidden="true"><span></span><div class="obs-ticks">${ticks(ctx, o)}</div></div>`;
  return `<section class="coord-section" aria-labelledby="obs-occ-h" data-key="obs-occ">${head}${src}
    ${notes ? `<div class="warnbox" role="note"><strong>Where this history is incomplete</strong><ul class="obs-notes">${notes}</ul></div>` : ''}
    ${hosts.length ? `<div class="obs-timeline card">${rows}${axis}<p class="dim small">${esc(ctx.h.fmtStamp(o.since))} to ${esc(ctx.h.fmtStamp(o.now))}. Hover or focus a bar for what it is.</p></div>`
      : `<p class="empty">${ctx.route.host ? `No physical host named ${esc(ctx.route.host)} in the occupancy view.` : 'No physical hosts in the occupancy view.'}</p>`}</section>`;
}

// -- 3. unclaimed activity -------------------------------------------------------------
function competing(ctx, jobs) {
  const {esc, dur} = ctx.h;
  return list(jobs).map(j => {
    const name = `<span class="mono">${esc(j.name || `job ${j.job_id}`)}</span> <span class="dim">${esc(j.repo || '')}</span>`;
    if (j.state === 'waiting') return `<li>${name} · <span class="amber">waiting ${esc(dur(j.waited))}</span>${j.pool ? ` for ${esc(j.pool)}` : ''}</li>`;
    const ratio = num(j.elapsed) !== null && num(j.p50) ? j.elapsed / j.p50 : null;
    const how = ratio === null ? 'its usual duration is not known'
      : j.slowed ? `<span class="coral-t">${esc((j.elapsed_exact === false ? '≥ ' : '') + ratio.toFixed(1))}× its usual ${esc(dur(j.p50))}: slowed</span>` : `${esc((j.elapsed_exact === false ? '≥ ' : '') + ratio.toFixed(1))}× its usual ${esc(dur(j.p50))}`;
    return `<li>${name} · running ${esc(dur(j.elapsed, j.elapsed_exact))} · ${how}</li>`;
  }).join('');
}
function unclaimedRow(ctx, x) {
  const {esc} = ctx.h, target = briefHost(ctx, x.host);
  const who = [x.user ? `user <span class="mono">${esc(x.user)}</span>` : 'no user', x.source ? `from <span class="mono">${esc(x.source)}</span>${x.kind === 'session' ? ' over SSH' : ''}` : ''].filter(Boolean).join(' ');
  const held = list(x.host_held_by).length ? `<p class="small">The host is held by <span class="mono">${esc(x.host_held_by.join(', '))}</span>, not by this activity's user.</p>` : '';
  const shared = x.shared_key ? '<p class="small coral-t">Logged in with the shared deploy key, not through the access broker: no hold covers it, whoever holds the host.</p>' : '';
  const jobs = competing(ctx, x.competing);
  const why = !data(ctx, 'brief') ? 'The brief is not available, so the host to claim is not known'
    : !target ? `No physical host ${x.host} in the brief` : '';
  return `<div class="obs-item unclaimed" data-key="obs-un-${esc(x.key)}">
    <div class="row-head"><span><span class="badge coral">UNCLAIMED ${esc(KIND_WORD[x.kind] || String(x.kind || '').toUpperCase())}</span> on ${hostLabel(ctx, x.host)}${x.contended ? ' <span class="badge amber">COMPETES WITH CI</span>' : ''}</span>
      <span class="small dim">unclaimed since ${esc(ctx.h.fmtClock(x.unattributed_since))} · ${esc(ctx.ago(x.unattributed_since))}</span></div>
    <p class="small">${who}</p>
    ${x.command || x.name ? `<code class="obs-cmd">${esc(x.command || x.name)}</code>` : ''}
    <p class="small mono">${esc(ctx.gib(x.memory))} memory · ${esc(cores(x.cpu))}${num(x.pids) !== null ? ` · ${esc(x.pids)} processes` : ''}</p>
    ${held}${shared}
    ${jobs ? `<div class="small"><span class="dim">Competes with</span><ul class="obs-jobs">${jobs}</ul></div>` : '<p class="small dim">No CI job runs or waits on this host now.</p>'}
    <div class="btnrow">${ctx.btn('adopt', 'Adopt as claim', {key: x.key}, 'sm primary', why)}</div></div>`;
}
function idleRow(ctx, c) {
  const {esc} = ctx.h, hold = briefHolds(ctx).find(x => x.id === c.id), mine = !!c.holder && c.holder.session === ctx.session;
  const login = ctx.h.who && ctx.h.who.login;
  const why = login && c.holder && c.holder.login && c.holder.login !== login
    ? `Held by ${c.holder.login}; only that login may end it (with force and a reason)` : '';
  const verb = c.kind === 'intent' ? 'Close' : 'Release';
  return `<div class="obs-item idle" data-key="obs-idle-${esc(c.id)}">
    <div class="row-head"><span><span class="badge amber">${c.kind === 'intent' ? 'INTENT' : 'CLAIM'} HELD, IDLE</span> on ${hostLabel(ctx, c.host)} <span class="mono dim small">${esc(ctx.short(c.id))}</span></span>
      <span class="small dim">expires ${esc(ctx.h.fmtClock(c.expires_at))} · ${esc(ctx.left(c.expires_at))}</span></div>
    <p class="small">Held by <span class="mono">${esc(ctx.holderText(c.holder))}</span>${mine ? ' (this console)' : ''} · ${esc(c.purpose || 'no purpose given')}</p>
    <p class="small mono">${esc(size(ctx, hold))}</p>
    <p class="small dim">No attributed process: the host's agent observes it and sees nothing of this holder's running there.</p>
    <div class="btnrow">${ctx.btn('release', `${verb}…`, {claim: c.id}, 'sm danger', why)}</div></div>`;
}
function coverageRow(ctx, x) {
  const {esc} = ctx.h, partial = x.coverage === 'observed';
  return `<div class="obs-item unobserved" data-key="obs-cov-${esc(x.host)}">
    <div class="row-head"><span><span class="badge amber">${partial ? 'PARTLY OBSERVED' : 'NOT OBSERVED'}</span> ${hostLabel(ctx, x.host)}</span>${x.agent && x.agent !== x.host ? `<span class="small dim">agent ${esc(x.agent)}</span>` : ''}</div>
    <p class="small">${esc(partial ? list(x.gaps).join('; ') : x.reason || x.coverage)}</p>
    <p class="small dim">Coverage is incomplete here: no rows for this host is not no activity.</p></div>`;
}
function unclaimed(ctx) {
  const {esc} = ctx.h, a = data(ctx, 'activity');
  const head = '<div class="sechead"><h2 id="obs-un-h">Unclaimed activity</h2><span class="dim small">what no claim or CI job accounts for, holds nobody is using, and hosts the agents cannot see</span></div>';
  const src = ctx.source('activity', 'Host activity');
  if (!a) return `<section class="coord-section" aria-labelledby="obs-un-h" data-key="obs-un">${head}${src}</section>`;
  const items = list(a.unattributed).filter(x => scoped(ctx, x.host));
  const idle = list(a.claims).filter(c => c.state === 'idle' && scoped(ctx, c.host));
  // An excluded host (a workstation the operator keeps out of detection) is no coverage gap.
  const cov = list(a.hosts).filter(x => scoped(ctx, x.host) && x.coverage !== 'excluded' && (x.coverage !== 'observed' || list(x.gaps).length));
  const ledger = a.ledger === 'unavailable' ? '<p class="warnbox" role="status">The claims ledger could not be read: nothing is attributed to a hold, so held work shows as unclaimed.</p>' : '';
  const rows = [...items.map(x => unclaimedRow(ctx, x)), ...idle.map(c => idleRow(ctx, c)), ...cov.map(x => coverageRow(ctx, x))].join('');
  const empty = `<p class="empty">No unclaimed activity and no idle holds${ctx.route.host ? ` on ${esc(ctx.route.host)}` : ' on observed hosts'}.</p>`;
  return `<section class="coord-section" aria-labelledby="obs-un-h" data-key="obs-un">${head}${src}${ledger}
    ${rows ? `<div class="obs-items">${rows}</div>` : empty}
    <p class="dim small">The agents see Unix users and SSH sources, not agent sessions, so no likely session is named. A hold whose host is not observed is not judged idle.</p></section>`;
}

// -- actions -----------------------------------------------------------------------------
// Adopt as claim: hand the Control surface's request form a claim sized for what is running (prefill contract).
function adopt(dataset, ctx) {
  const a = data(ctx, 'activity');
  const x = a && list(a.unattributed).find(item => item.key === dataset.key);
  const target = x && briefHost(ctx, x.host);
  if (!target) return;
  const what = String(x.command || x.name || `${x.kind} by ${x.user || 'no user'}`);
  ctx.ui.prefill = {
    host: target.host,
    memory_mib: num(x.memory) !== null ? Math.max(1, Math.ceil(x.memory / GIB)) * 1024 : undefined,
    cpus: num(x.cpu) !== null ? Math.max(1, Math.ceil(x.cpu)) : undefined,
    purpose: `adopt unclaimed ${x.kind}${x.user ? ` by ${x.user}` : ''}: ${what}`.slice(0, 200),
  };
  ctx.ui.newHold = 'claim';  // the New hold panel on Holds opens on a claim, prefilled
  if (globalThis.location) globalThis.location.hash = '#coordination/holds';
}
// Release an idle claim (or close an idle intent). Someone else's session needs force and a reason (claims.py _own).
function release(dataset, ctx) {
  const a = data(ctx, 'activity');
  const c = a && list(a.claims).find(row => row.id === dataset.claim);
  if (!c) return;
  const intent = c.kind === 'intent', mine = !!c.holder && c.holder.session === ctx.session;
  const verb = intent ? 'Close' : 'Release';
  return {
    title: `${verb} ${intent ? 'intent' : 'claim'} ${ctx.short(c.id)}`,
    desc: `${verb} the idle hold of ${ctx.holderText(c.holder)} on ${c.host} (${c.purpose || 'no purpose given'}). ` +
      (mine ? 'It is this console\'s own hold.' : 'It is not this console\'s session, so it ends with force; the reason goes in the journal with who ended it.'),
    confirm: verb,
    path: `/api/${intent ? 'intents' : 'claims'}/${c.id}/${intent ? 'close' : 'release'}`,
    body: reason => Object.assign({session: ctx.session}, reason ? {reason} : {}, mine ? {} : {force: true}),
    reasonRequired: !mine,
    reasonLabel: mine ? 'Reason (optional, recorded in the journal)' : 'Why end someone else\'s hold (required, recorded in the journal)',
    done: () => intent ? 'intent closed.' : 'claim released.',
  };
}

window.CIFleetCoordination.register('observe', {
  reads: ['brief', 'activity', 'occupancy', 'journal'],
  actions: {adopt, release},
  parts: {kpis, occupancy, unclaimed},
});
})();
