'use strict';
/* Coordination destination (docs/web/DESIGN.md; renderings S8,S8b in docs/web/renderings/png; styles in page-<dest>.css).
 *
 * Page-module contract (see app.js renderRoute):
 *   window.CIFleetPages.coordination = {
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
 * Views: Inbox (the fleet controller, requests that need a decision, a holds summary), Holds (one row per
 * host with its claims and changes, access grants, unclaimed activity, New hold), Occupancy, Access (grants),
 * and the two entity pages, #coordination/hold/<id> and #coordination/request/<id>. Data comes from the
 * coordination controller (ui/coordination.js) and its surfaces, whose action and form builders make every
 * POST; this module adds the review sheet's facts, exact change and wording. `lib` is shared with Settings. */
(() => {
const C = () => window.CIFleetCoordination;
const part = (surface, name) => C().surface(surface)?.parts?.[name];
const list = v => Array.isArray(v) ? v : [];
const n = v => Number.isFinite(Number(v)) && v !== null && v !== '' ? Number(v) : null;
const GIB = 2 ** 30;
// Clock times as people read them in this console: 10:30.
const HM = new Intl.DateTimeFormat([], {hourCycle: 'h23', hour: '2-digit', minute: '2-digit'});
const hm = ts => n(ts) === null ? '—' : HM.format(new Date(ts * 1000));
const plural = (k, word, many = word + 's') => `${k} ${k === 1 ? word : many}`;

/* ------------------------------------------------------------------ shared plumbing */
// The helper object the coordination surfaces expect (app.js coordHelpers), built from the page helpers.
const coordH = h => ({esc: h.esc, dur: h.dur, fmtStamp: h.fmtStamp, fmtClock: h.fmtClock, runnerControl: h.runnerControl,
  snap: h.snap(), snapError: h.state.error, who: h.state.who});
const ctxFor = (route, h) => h.coordination.context(route, coordH(h));
// A session ID as people read it: its leading hex ID ("7f3a91c2-claude-session" -> 7f3a91c2), else the ID.
const sid = s => { s = String(s || ''); const m = /^([0-9a-f]{4,})(?:[-_.:]|$)/i.exec(s); return m ? m[1].slice(0, 8) : s.length > 20 ? s.slice(0, 18) + '…' : s; };
const holderShort = hd => hd && typeof hd === 'object' ? [hd.harness, sid(hd.session)].filter(Boolean).join(' ') || '—' : '—';
const signedAs = (h, ctx) => `${h.state.who ? h.state.who.login + ' · ' : ''}human · ${ctx.session}`;
const gib = b => n(b) === null ? '—' : `${+(b / GIB).toFixed(b % GIB ? 1 : 0)} GiB`;
const mibGib = m => n(m) === null ? '—' : m >= 1024 ? `${+(m / 1024).toFixed(m % 1024 ? 1 : 0)} GiB` : `${m} MiB`;
// Glyphs (DESIGN.md §5), always next to a word.
const G = {live: '<span class="g g-blue" aria-hidden="true">●</span>', ring: '<span class="g g-blue" aria-hidden="true">○</span>',
  dr: '<span class="dr" aria-hidden="true"></span>', need: '<span class="g g-orange" aria-hidden="true">◆</span>',
  warn: '<span class="g g-orange" aria-hidden="true">△</span>', pause: '<span class="g g-grey" aria-hidden="true">‖</span>',
  ok: '<span class="g g-blue" aria-hidden="true">✓</span>', dash: '<span class="g g-grey" aria-hidden="true">–</span>'};
const tag = (esc, text, tone = '') => `<span class="chip${tone ? ' ' + tone : ''}">${esc(text)}</span>`;
const sec = (title, right, body, cls = '') => `<section class="co-sec ${cls}"><div class="co-sechead"><h2 class="lbl">${title}</h2>${right ? `<span class="co-right">${right}</span>` : ''}</div>${body}</section>`;
// A hold's short name: c-81d2 for a claim, i-3f9c for a change intent.
const holdTag = hold => `${hold.kind === 'intent' ? 'i' : 'c'}-${String(hold.id || '').slice(0, 4)}`;
const holdHref = id => '#coordination/hold/' + encodeURIComponent(id);
const reqHref = id => '#coordination/request/' + encodeURIComponent(id);
const holdLink = (esc, hold) => `<a class="mono" href="${holdHref(hold.id)}" title="${esc(hold.id)}">${esc(holdTag(hold))}</a>`;
const kindWord = rq => ({intent: 'Change', preempt: 'Preempt', exception: 'Exception', question: 'Question'})[rq.kind] || String(rq.kind || 'request');
const reqName = rq => `${rq.kind === 'question' ? 'Question' : 'Request'} #${rq.seq}`;

// Review-sheet spec from a surface spec: the shared facts every coordination mutation states.
function enrich(spec, ctx, h, extra = {}) {
  const facts = extra.facts || spec.facts || [];
  if (!facts.some(([k]) => k === 'Path')) facts.push(['Path', `POST ${spec.path}`]);
  if (!facts.some(([k]) => k === 'Signed as')) facts.push(['Signed as', signedAs(h, ctx)]);
  const title = extra.title || (/[?]$/.test(spec.title) ? spec.title : spec.title + '?');
  return {...spec, ...extra, title, facts,
    reasonLabel: extra.reasonLabel || (spec.reasonLabel || '').replace(/^Reason \((required|optional)[^)]*\)$/, m => `Reason · ${m.includes('required') ? 'required' : 'optional'}, recorded in the Journal`) || undefined,
    note: extra.note || spec.note || 'You get an action ID and a Journal entry.'};
}
// Run a surface action (the buttons ctx.btn makes: data-act="coord" data-op=...) through the review sheet.
const ORDER = ['control', 'maintenance', 'observe', 'access'];
function runOp(op, dataset, el, route, h, prefer) {
  const ctx = ctxFor(route, h);
  for (const name of [prefer || route.surface, ...ORDER]) {
    const fn = C().surface(name)?.actions?.[op];
    if (!fn) continue;
    const spec = fn(dataset, ctx, el);
    if (spec && spec.path) h.sheet(enrich(spec, ctx, h));
    h.renderRoute();
    return true;
  }
  return false;
}
// A surface form (data-coord-form) submitted: its builder makes the POST spec, the sheet reviews it.
function runForm(name, form, route, h, decorate) {
  const ctx = ctxFor(route, h);
  for (const s of [route.surface, ...ORDER]) {
    const fn = C().surface(s)?.forms?.[name];
    if (!fn) continue;
    const spec = fn(form.elements, ctx, form);
    if (spec && spec.error) ctx.ui.formError = {form: name, text: spec.error};
    else {
      ctx.ui.formError = null;
      if (spec && spec.path) h.sheet(enrich(spec, ctx, h, decorate ? decorate(spec, ctx) : {}));
    }
    h.renderRoute();
    return true;
  }
  return false;
}
function runInput(name, form, route, h) {
  const ctx = ctxFor(route, h);
  for (const s of [route.surface, ...ORDER]) {
    const fn = C().surface(s)?.inputs?.[name];
    if (fn) { fn(form.elements, ctx, form); h.renderRoute(); return true; }
  }
  return false;
}

/* ------------------------------------------------------------------ the model */
const data = (ctx, key) => ctx.res(key).data;
const briefHosts = ctx => list(data(ctx, 'brief')?.hosts);
// Every live hold: claims and change intents from the brief, and changes waiting in the inbox.
function liveHolds(ctx) {
  const b = data(ctx, 'brief') || {};
  const waiting = (part('maintenance', 'waiting') || (() => []))(ctx);
  return [...list(b.claims), ...list(b.intents), ...waiting];
}
// The brief hosts a hold names; a hold that names none is placed by the host whose claim list carries it.
function hostsOfHold(ctx, hold) {
  const hosts = briefHosts(ctx);
  const on = [...(part('control', 'holdHosts')(ctx, hosts, hold))].filter(x => hosts.some(h => h.host === x));
  if (!on.length) { const h = hosts.find(x => list(x.claims).includes(hold.id)); if (h) on.push(h.host); }
  return on;
}
const runnersOn = (ctx, host) => list(ctx.h.snap?.runners).filter(r => r.alias === host);
const jobsOn = (ctx, host) => { const names = new Set(runnersOn(ctx, host).map(r => r.name)); return list(ctx.h.snap?.jobs?.running).filter(j => names.has(j.runner)); };
const unclaimedOn = (ctx, host) => list(data(ctx, 'activity')?.unattributed).filter(x => x.host === host);
const grantsOf = (ctx, holdId) => list(data(ctx, 'grants')?.active).filter(g => g.claim_id === holdId);
const counts = ctx => {
  const ib = data(ctx, 'inbox');
  const pending = list(ib?.open).filter(r => r.state === 'pending').length;
  return {inbox: pending || '', holds: liveHolds(ctx).length || ''};
};
function header(h, ctx, sub, actions = '') {
  return h.shell.header({dest: 'coordination', sub, title: 'Coordination', counts: counts(ctx), actions});
}
// "c-81d2 release build until 10:30 (1 h 12 min left)"
const untilText = (ctx, ts) => n(ts) === null ? '' : ts <= ctx.now ? 'ended' : `until <span class="mono">${ctx.h.esc(hm(ts))}</span>`;
const leftText = (ctx, ts) => n(ts) === null || ts <= ctx.now ? '' : `${ctx.h.dur(ts - ctx.now)} left`;
// A running CI job as a conflict line: "heavy-test #1352 running on runner 60, about 6 min".
function jobLine(ctx, j) {
  const {esc} = ctx.h, prn = /#?(\d+)$/.exec(String(j.pr || ''));
  const pr = prn && j.repo ? ` <a class="mono" href="${esc(window.CIFleetShell.entityHref('pr', `${j.repo}#${prn[1]}`))}">#${esc(prn[1])}</a>` : '';
  const left = n(j.p50) !== null && n(j.elapsed) !== null ? (j.p50 > j.elapsed ? `about ${esc(ctx.h.dur(j.p50 - j.elapsed))}` : `past its usual ${esc(ctx.h.dur(j.p50))}`) : `running ${esc(ctx.h.dur(j.elapsed))}`;
  const name = /^\d+$/.test(String(j.task_id ?? '')) ? `<a href="#jobs/task/${esc(j.task_id)}">${esc(j.name)}</a>` : esc(j.name);
  return `${name}${pr} running on <span class="mono">${esc(j.runner)}</span>, ${left}`;
}

/* ------------------------------------------------------------------ Inbox */
function controllerBand(ctx, h) {
  const {esc, dur} = h;
  const role = part('control', 'roleOf')(ctx), src = ctx.source('inbox', 'Fleet controller');
  if (!role) return sec('Fleet controller', '', src || `<p class="dim">${ctx.notServed('the controller role')}</p>`);
  const live = role.state === 'held' && ctx.now < role.lapses_at;
  const hd = role.holder || {};
  const who = `${esc(hd.harness || '')} session <span class="mono">${esc(sid(hd.session))}</span>`;
  const line = live ? `${G.live} Live · held by ${who}`
    : role.state === 'held' ? `${G.warn} Lapsed · held by ${who}, no heartbeat since ${esc(ctx.ago(role.heartbeat_at))}`
    : `${G.dash} Vacant · nobody holds the role; requests wait for a person`;
  const facts = [];
  if (role.state === 'held') {
    facts.push(`heartbeat <span class="mono">${esc(ctx.ago(role.heartbeat_at))}</span>`, `held <span class="mono">${esc(dur(Math.max(0, ctx.now - role.taken_at)))}</span>`);
    if (role.timeout) facts.push(`lease renews every <span class="mono">${esc(dur(Math.floor(role.timeout / 3)))}</span>`);
  }
  if (Number.isFinite(role.epoch)) facts.push(`tenure <span class="mono">#${esc(role.epoch)}</span>`);
  const vacant = live ? '' : ' disabled title="Nobody holds the role live; a session takes it with ci-fleet controller take."';
  const open = !!ctx.ui.coHandover && live;
  const body = `<div class="co-ctl"><div><div class="co-ctl-line" title="${esc(ctx.holderText(hd))}">${line}</div><div class="co-meta">${facts.join(' · ')}</div></div>
    <div class="co-btns"><button type="button" class="btn" data-act="co-handover"${vacant}>${open ? 'Cancel hand over' : 'Hand over'}</button><button type="button" class="btn danger" data-act="co-revoke"${vacant}>Revoke</button></div></div>
    ${open ? handoverForm(ctx, h, role) : ''}`;
  return sec('Fleet controller', '', src + body);
}
function handoverForm(ctx, h, role) {
  const {esc} = h;
  const opts = ['claude', 'codex', 'human', 'other'].map(x => `<option value="${x}"${x === 'claude' ? ' selected' : ''}>${x}</option>`).join('');
  return `<form class="co-form" data-coord-form="handover" data-key="co-handover">
    <label><span class="lbl">To session</span><input type="text" name="session" required maxlength="128" autocomplete="off" placeholder="the receiving session's ID"></label>
    <label><span class="lbl">Harness</span><select name="harness">${opts}</select></label>
    <label><span class="lbl">Login, optional</span><input type="text" name="login" maxlength="40" autocomplete="off" placeholder="${esc(role.holder?.login || 'your login')}"></label>
    <button type="submit" class="btn">Review hand over</button>
    <p class="co-note">The receiving session must heartbeat within ${esc(h.dur(role.timeout || 0))} or the role lapses. Without a login, the role goes to the login you signed in with.</p>
    ${ctx.formError('handover')}</form>`;
}
// What a request conflicts with: the holds it names, and CI jobs running on the hosts it wants.
function conflictLines(ctx, rq) {
  const {esc} = ctx.h, holds = liveHolds(ctx);
  const out = list(rq.conflicts).map(c => {
    const hold = holds.find(x => x.id === c.id) || c;
    const what = c.kind === 'intent' ? 'change' : 'claim';
    const left = leftText(ctx, c.expires_at);
    return `${G.need} ${what} ${holdLink(esc, {...hold, kind: c.kind})} ${esc(hold.purpose || hold.summary || '')} ${untilText(ctx, c.expires_at)}${left ? ` (${esc(left)})` : ''}`;
  });
  if (rq.kind === 'intent' || rq.kind === 'preempt') {
    const hosts = new Set([...part('control', 'holdHosts')(ctx, briefHosts(ctx), rq)]);
    for (const host of hosts) for (const j of jobsOn(ctx, host)) out.push(`${G.need} ${jobLine(ctx, j)}`);
  }
  return out;
}
function decideButtons(ctx, rq, primary = true) {
  const queued = rq.state === 'queued';
  return `<button type="button" class="btn${primary ? ' primary' : ''}" data-act="co-decide" data-req="${ctx.h.esc(rq.id)}" data-verb="approve">Approve</button>${
    rq.kind === 'question' && queued ? '' : `<button type="button" class="btn" data-act="co-decide" data-req="${ctx.h.esc(rq.id)}" data-verb="queue"${queued ? ' disabled title="It is already queued."' : ''}>Queue</button>`}<button type="button" class="btn" data-act="co-decide" data-req="${ctx.h.esc(rq.id)}" data-verb="deny">Deny</button>`;
}
function wants(ctx, rq) {
  const res = list(rq.resources);
  return res.length ? ` · wants ${res.map(r => `<span class="mono co-res">${ctx.h.esc(r)}</span>`).join(', ')}` : '';
}
function pendingCard(ctx, rq) {
  const {esc} = ctx.h;
  const intent = rq.detail?.intent || {};
  const lines = conflictLines(ctx, rq);
  const late = rq.outcome?.not_admitted ? `<p class="co-warn">${G.warn} Not admitted at the last poll: ${esc(rq.outcome.not_admitted)}</p>` : '';
  return `<article class="co-req" data-key="co-req-${esc(rq.id)}">
    <div class="co-req-top"><span class="co-tags">${tag(esc, kindWord(rq))}${intent.disruptive ? tag(esc, 'Disruptive', 'o') : ''}</span><span class="co-meta">age <span class="mono">${esc(ctx.h.dur(Math.max(0, ctx.now - rq.created_at)))}</span></span></div>
    <h3 class="co-req-title"><a class="mono" href="${reqHref(rq.id)}">${esc(reqName(rq))}</a> · ${esc(rq.summary)}</h3>
    <p class="co-meta">requester ${esc(holderShort(rq.requester))}${wants(ctx, rq)}</p>${late}
    ${lines.length ? `<h4 class="lbl co-conf-h">Conflicts</h4><ul class="co-lines">${lines.map(l => `<li>${l}</li>`).join('')}</ul>` : '<p class="co-meta">No conflicts: nothing else holds what it names.</p>'}
    <div class="co-req-actions"><div class="co-btns">${decideButtons(ctx, rq)}</div><a href="${reqHref(rq.id)}">Open request</a></div></article>`;
}
function queuedRow(ctx, rq) {
  const {esc} = ctx.h;
  return `<div class="co-qrow" data-key="co-q-${esc(rq.id)}">${G.dr}<div><div class="co-qtitle"><a class="mono" href="${reqHref(rq.id)}">${esc(reqName(rq))}</a> · ${esc(rq.summary)}</div>
    <div class="co-meta">asked by ${esc(holderShort(rq.requester))} · queued${rq.reason ? ` · “${esc(rq.reason)}”` : ''}</div></div>
    <div class="co-btns">${decideButtons(ctx, rq)}</div></div>`;
}
function holdsSummary(ctx, h) {
  const {esc} = h, b = data(ctx, 'brief');
  const head = `<div class="co-sechead"><h2 class="lbl">Holds</h2><a href="#coordination/holds">All holds</a></div>`;
  if (!b) return `<aside class="co-aside">${head}${ctx.source('brief', 'Coordination brief')}</aside>`;
  const holds = liveHolds(ctx);
  const blocks = briefHosts(ctx).map(host => {
    const mine = holds.filter(x => hostsOfHold(ctx, x).includes(host.host));
    const act = unclaimedOn(ctx, host.host);
    const since = act.length ? Math.min(...act.map(x => x.unattributed_since || ctx.now)) : null;
    const right = act.length ? `<span class="co-o">${G.warn} unclaimed activity ${esc(h.dur(ctx.now - since))}</span>` : '';
    const lines = mine.map(x => x.waiting
      ? `${G.dr} <a href="${reqHref(x.id)}">Change waiting</a>: ${esc(x.summary)}`
      : x.kind === 'intent' ? `${G.live} Change ${holdLink(esc, x)} ${esc(x.purpose || '')} ${untilText(ctx, x.expires_at)}`
      : `${G.live} Claim ${holdLink(esc, x)} <span class="mono">${esc(mibGib(x.need?.memory_mib))} / ${esc(x.need?.cpus ?? '—')} CPU</span> ${untilText(ctx, x.expires_at)}`);
    const refuses = ctx.refusal(host);
    if (!lines.length) lines.push(refuses ? `${G.warn} refuses holds: ${esc(refuses)}` : '<span class="dim">unclaimed</span>');
    return `<div class="co-hostblock" data-key="co-hb-${esc(host.host)}"><div class="co-hb-top"><a class="mono co-host" href="#fleet/host/${encodeURIComponent(host.host)}">${esc(host.host)}</a>${right}</div>${lines.map(l => `<div class="co-hb-line">${l}</div>`).join('')}</div>`;
  });
  const ov = b.overflow;
  if (ov && Array.isArray(ov.pools) && ov.pools.length) blocks.push(`<div class="co-hostblock"><div class="co-hb-top"><a class="mono co-host" href="#capacity/overflow">AWS overflow</a></div><div class="co-hb-line">${G.ring} scaler-owned</div></div>`);
  const loose = holds.filter(x => !hostsOfHold(ctx, x).length);
  if (loose.length) blocks.push(`<div class="co-hostblock"><div class="co-hb-top"><span class="co-host">No listed host</span></div>${loose.map(x => `<div class="co-hb-line">${x.waiting ? G.dr : G.live} ${x.waiting ? `<a href="${reqHref(x.id)}">Change waiting</a>` : `${x.kind === 'intent' ? 'Change' : 'Claim'} ${holdLink(esc, x)}`} <span class="mono dim">${esc(list(x.resources).join(', '))}</span></div>`).join('')}</div>`);
  return `<aside class="co-aside">${head}${blocks.join('')}
    <button type="button" class="btn primary co-newbtn" data-act="co-newhold">New hold</button>
    <p class="co-note">Claims and change intents are both holds. Grants live on their hold.</p></aside>`;
}
function inboxView(route, h, ctx) {
  const ib = data(ctx, 'inbox'), open = list(ib?.open).slice().sort((x, y) => x.seq - y.seq);
  const pending = open.filter(r => r.state === 'pending'), queued = open.filter(r => r.state === 'queued');
  const src = ctx.source('inbox', 'Controller inbox');
  const decide = sec('Needs a decision', `<span class="mono">${pending.length}</span>`,
    ib ? (pending.length ? pending.map(rq => pendingCard(ctx, rq)).join('') : '<p class="co-empty">Nothing needs a decision.</p>') : src);
  const waits = ib ? sec('Queued', `<span class="mono">${queued.length}</span>`, queued.length ? queued.map(rq => queuedRow(ctx, rq)).join('') : '<p class="co-empty">Nothing is queued.</p>') : '';
  return `<div class="co-page co-split"><div class="co-main">${header(h, ctx, 'inbox')}${controllerBand(ctx, h)}${decide}${waits}
    <p class="co-note">Every decision opens the review sheet and is recorded in the <a href="#journal">Journal</a>.</p></div>${holdsSummary(ctx, h)}</div>`;
}

/* The review sheet for a decision (ReviewApprove): what happens, Target · Now · After · Path · Signed as,
 * and for an approval that grants or ends a hold, the exact change. A person decides as a person
 * (harness human); the fleet controller is a separate role this does not go through. */
function decideSheet(rq, verb, ctx, h) {
  const base = C().surface('control').actions.decide({req: rq.id, verb}, ctx);
  if (!base) return null;
  const holds = liveHolds(ctx), intent = rq.detail?.intent || {}, role = part('control', 'roleOf')(ctx);
  const who = holderShort(rq.requester), res = list(rq.resources).join(', ') || 'no resource';
  const conflicts = list(rq.conflicts).map(c => ({c, hold: holds.find(x => x.id === c.id) || c}));
  const confText = conflicts.map(({c, hold}) => `${c.kind === 'intent' ? 'change' : 'claim'} ${holdTag({...hold, kind: c.kind})} ${hold.purpose || hold.summary || ''}${leftText(ctx, c.expires_at) ? `, ${leftText(ctx, c.expires_at)}` : ''}`.trim());
  const hosts = [...part('control', 'holdHosts')(ctx, briefHosts(ctx), rq)];
  const jobs = hosts.flatMap(host => jobsOn(ctx, host)).map(j => `${j.name}${j.pr ? ' ' + j.pr : ''} on ${j.runner}${n(j.p50) !== null && j.p50 > j.elapsed ? `, about ${h.dur(j.p50 - j.elapsed)}` : ''}`);
  const kept = [...confText, ...jobs];
  const verbWord = {approve: 'Approve', queue: 'Queue', deny: 'Deny'}[verb];
  const name = reqName(rq);
  let desc, after, diff = '', note;
  if (verb === 'deny') {
    desc = `Refuses ${rq.kind === 'question' ? 'the question' : 'it'}. ${who} sees it denied, with your reason; nothing is held or changed.`;
    after = 'denied; nothing held';
    note = 'You get an action ID and a Journal entry. The request leaves the inbox.';
  } else if (verb === 'queue') {
    desc = rq.kind === 'intent' ? 'Keeps it waiting. The collector admits it on its own, oldest first, once nothing it conflicts with is active.' : 'Keeps it waiting for a later decision; nothing changes now.';
    const ends = conflicts.map(({c}) => n(c.expires_at)).filter(x => x !== null);
    after = rq.kind === 'intent' && ends.length ? `queued; admitted once its conflicts end (earliest ${hm(Math.max(...ends))} if no one renews)` : 'queued';
    note = 'You get an action ID and a Journal entry. The request stays in the inbox as queued.';
  } else if (rq.kind === 'intent') {
    const ttl = n(intent.ttl);
    const keptHolds = conflicts.map(({c, hold}) => `${c.kind === 'intent' ? 'change' : 'claim'} ${holdTag({...hold, kind: c.kind})}`);
    const keptJobs = hosts.flatMap(host => jobsOn(ctx, host)).map(j => `${j.name}${j.pr ? ' ' + j.pr : ''}`);
    const stays = [keptHolds.length ? `${keptHolds.join(' and ')} keep${keptHolds.length === 1 ? 's' : ''} ${keptHolds.length === 1 ? 'its' : 'their'} time` : '',
      keptJobs.length ? `${keptJobs.join(' and ')} keep${keptJobs.length === 1 ? 's' : ''} running` : ''].filter(Boolean).join(', and ');
    desc = `Grants ${who} a Change hold on ${res}, in progress from now${keptHolds.length ? ` while ${keptHolds.join(' and ')} still hold${keptHolds.length === 1 ? 's' : ''} it` : ''}. Nothing is stopped by the approval itself${stays ? `: ${stays}` : ''}. ${who} is expected to wait for ${kept.length ? 'them' : 'nothing'}${kept.length ? ' or coordinate' : ''}.`.replace(' is expected to wait for nothing.', ' can start at once.');
    after = `Change hold in progress${ttl ? ` until ${hm(ctx.now + ttl)} (${h.dur(ttl)})` : ''}${kept.length ? `. Still there: ${kept.join('; ')}` : ''}`;
    diff = [`hold on ${res}`, `+ kind      Change`, `+ holder    ${who}`, `+ purpose   ${intent.summary || rq.summary}`,
      `+ impact    ${intent.disruptive === false ? 'routine' : 'disruptive'}`, ttl ? `+ lasts     ${h.dur(ttl)}, until ${hm(ctx.now + ttl)}` : null,
      ...conflicts.map(({c, hold}) => `  ahead of  ${c.kind === 'intent' ? 'change' : 'claim'} ${holdTag({...hold, kind: c.kind})}${n(c.expires_at) !== null ? ` (until ${hm(c.expires_at)})` : ''}`),
      ...conflicts.filter(({c}) => c.kind !== 'intent').map(({hold}) => `  claim ${holdTag({...hold, kind: 'host'})} is not revoked or shortened`)].filter(Boolean).join('\n');
    note = `You get an action ID and a Journal entry. ${who} sees the request approved and holds the change from now.`;
  } else if (rq.kind === 'preempt') {
    const target = holds.find(x => x.id === rq.detail?.claim) || {id: rq.detail?.claim || '', kind: 'host'};
    const to = n(rq.detail?.shorten_to);
    desc = to ? `Shortens ${holdTag(target)} to end at ${hm(to)}. Its holder sees your reason.` : `Ends ${holdTag(target)} now. Its holder (${holderShort(target.holder)}) sees your reason; anything it runs is not stopped by this.`;
    after = to ? `${holdTag(target)} ends ${hm(to)}` : `${holdTag(target)} ended`;
    diff = [`${target.kind === 'intent' ? 'change' : 'claim'} ${holdTag(target)} on ${list(target.resources).join(', ')}`,
      n(target.expires_at) !== null ? `- ends      ${hm(target.expires_at)}` : null, `+ ends      ${to ? hm(to) : 'now'}`].filter(Boolean).join('\n');
    note = 'You get an action ID and a Journal entry. The hold reads ended once the ledger records it.';
  } else {
    desc = `Answers yes to “${rq.summary}”. ${who} sees your reason; nothing else changes.`;
    after = 'approved';
    note = 'You get an action ID and a Journal entry.';
  }
  const path = `you, as a person (human); the fleet controller${role && role.state === 'held' ? ` (${holderShort(role.holder)})` : ''} is not asked`;
  const shortPath = base.path.replace(/[0-9a-f]{32}/, m => m.slice(0, 8) + '…');
  return enrich(base, ctx, h, {
    title: `${verbWord} ${name.toLowerCase().replace(/^question/, 'question').replace(/^request/, 'request')}?`,
    confirm: `${verbWord} ${rq.kind === 'question' ? 'question' : 'request'}`,
    desc, diff: diff || undefined, note,
    reasonLabel: 'Reason · required, recorded in the Journal; the requester sees it',
    facts: [['Target', `${name.toLowerCase()} · ${who} · ${res}`],
      ['Now', `${rq.state} ${h.dur(Math.max(0, ctx.now - rq.created_at))}${intent.disruptive ? ' · disruptive' : ''}`],
      ['After', after], ['Path', `${path} · POST ${shortPath}`], ['Signed as', signedAs(h, ctx)]],
  });
}

/* ------------------------------------------------------------------ Holds */
const KINDS = [['all', 'All'], ['claim', 'Claim'], ['change', 'Change']], STATES = [['live', 'Live'], ['ended', 'Ended']];
const filterSeg = (esc, key, pairs, value, label) => `<span class="co-flabel">${esc(label)}</span><div class="seg co-fseg" role="group" aria-label="${esc(label)}">${pairs.map(([v, l]) =>
  `<button type="button" data-act="co-filter" data-k="${key}" data-v="${v}"${v === value ? ' aria-current="page"' : ''}>${esc(l)}</button>`).join('')}</div>`;
const kindOk = (kind, hold) => kind === 'all' || (kind === 'claim' ? hold.kind !== 'intent' : hold.kind === 'intent');
function holdCellLine(ctx, x) {
  const {esc} = ctx.h, grants = grantsOf(ctx, x.id).length;
  if (x.waiting) return `${G.dr} <a href="${reqHref(x.id)}">Change waiting</a> · ${esc(x.summary)} · ${esc(holderShort(x.holder))}`;
  const what = x.kind === 'intent' ? `Change ${holdLink(esc, x)}${x.disruptive ? ' <span class="co-o">disruptive</span>' : ''}` : `Claim ${holdLink(esc, x)}`;
  return `${G.live} ${what} ${esc(x.purpose || '')} · ${esc(holderShort(x.holder))} · ${untilText(ctx, x.expires_at)}${grants ? ` · ${plural(grants, 'grant')}` : ''}${x.capped ? ` · <span class="co-o">capped by ${esc(x.capped.by)}</span>` : ''}`;
}
function ciCell(ctx, host) {
  const {esc} = ctx.h, rs = runnersOn(ctx, host.host);
  if (!ctx.h.snap) return list(host.busy_runners).length ? `${esc(host.busy_runners.join(', '))} busy` : '<span class="dim">—</span>';
  if (!rs.length) return '<span class="dim">no runners</span>';
  const word = r => r.paused ? (Number(r.busy) ? 'busy (draining)' : 'drained') : r.online === false ? 'offline' : Number(r.busy) ? 'busy' : 'idle';
  return rs.map(r => `<span class="mono">${esc(r.name)}</span> ${esc(word(r))}`).join(', ');
}
function waitingCell(ctx, host) {
  const {esc} = ctx.h, w = host.waiting_jobs;
  if (w === undefined) return ctx.notServed('waiting jobs');
  if (!w.length) return '<span class="dim">—</span>';
  return w.slice(0, 3).map(j => `<span class="mono">${esc(j.name)}</span>`).join(', ') + (w.length > 3 ? ` +${w.length - 3}` : '');
}
function holdsTable(ctx, h, kind) {
  const {esc} = h, b = data(ctx, 'brief');
  if (!b) return ctx.source('brief', 'Coordination brief');
  const holds = liveHolds(ctx).filter(x => kindOk(kind, x));
  const hosts = briefHosts(ctx).filter(x => ctx.inScope(x.host) || (x.alias && ctx.inScope(x.alias)));
  const rows = hosts.map(host => {
    const mine = holds.filter(x => hostsOfHold(ctx, x).includes(host.host));
    const refuses = ctx.refusal(host), act = unclaimedOn(ctx, host.host);
    const lines = mine.map(x => holdCellLine(ctx, x));
    if (!lines.length) {
      const since = act.length ? Math.min(...act.map(x => x.unattributed_since || ctx.now)) : null;
      lines.push(refuses ? `${G.warn} refuses holds: ${esc(refuses)}` : act.length ? `${G.warn} none · unclaimed activity ${esc(h.dur(ctx.now - since))}` : 'none');
    }
    if (host.over_claim) lines.push(`${G.warn} outside use exceeds what its claims declared`);
    const size = host.mem_total ? `${gib(host.mem_total)} / ${esc(host.cpus)} CPU` : 'not reported';
    const left = !host.mem_total || refuses ? '–' : host.left_memory < 0 || host.left_cpus < 0 ? '<span class="co-o">none</span>' : `${gib(host.left_memory)}`;
    const btn = refuses ? '' : `<button type="button" class="btn sm" data-act="co-newhold" data-host="${esc(host.host)}">New hold</button>`;
    return `<tr data-key="co-h-${esc(host.host)}"><td><a class="mono co-host" href="#fleet/host/${encodeURIComponent(host.host)}">${esc(host.host)}</a></td><td class="mono">${size}</td>
      <td>${lines.map(l => `<div>${l}</div>`).join('')}</td><td>${refuses ? '–' : ciCell(ctx, host)}</td><td>${refuses ? '–' : waitingCell(ctx, host)}</td><td class="mono">${left}</td><td class="r">${btn}</td></tr>`;
  });
  const ov = b.overflow;
  if (!ctx.route.host && ov && Array.isArray(ov.pools)) for (const p of ov.pools) rows.push(overflowRow(ctx, p, ov));
  const loose = ctx.route.host ? [] : holds.filter(x => !hostsOfHold(ctx, x).length);
  if (loose.length) rows.push(`<tr><td><span class="co-host">No listed host</span></td><td></td><td colspan="5">${loose.map(x => `<div>${holdCellLine(ctx, x)} <span class="mono dim">${esc(list(x.resources).join(', '))}</span></div>`).join('')}</td></tr>`);
  const scope = ctx.route.host ? `<p class="co-note">Host <span class="mono">${esc(ctx.route.host)}</span> only · <a href="#coordination/holds">all hosts</a></p>` : '';
  const notes = !ov ? '' : ov.state === 'unavailable' ? `<p class="co-note">AWS overflow pools unavailable: ${esc(ov.reason || 'no reason given')}.</p>` : ov.paused ? '<p class="co-note">The AWS overflow scaler is paused.</p>' : '';
  return `${ctx.source('brief', 'Coordination brief')}${scope}<div class="tablewrap"><table class="co-tbl co-holds"><thead><tr><th>Host</th><th>Size</th><th>Holds</th><th>CI on it</th><th>Waiting for it</th><th>Left for holds</th><th><span class="sr">Actions</span></th></tr></thead>
    <tbody>${rows.join('') || `<tr><td colspan="7" class="dim">${ctx.route.host ? `No host named ${esc(ctx.route.host)} in the brief.` : 'The brief lists no host ci-fleet keeps a budget for.'}</td></tr>`}</tbody></table></div>${notes}`;
}
// An AWS overflow pool: scaler-owned, so it takes no holds. Its VMs and the jobs bound for it come from the snapshot.
function overflowRow(ctx, p, ov) {
  const {esc} = ctx.h, so = ctx.h.snap?.overflow || {};
  const vms = Object.values(so.runners || {}).filter(v => v.pool === p.name);
  const types = [...new Set(vms.map(v => v.type).filter(Boolean))];
  const waitingIds = Object.entries(so.jobs || {}).filter(([, j]) => j.cloud && j.pool === p.name).map(([id]) => id);
  const waitingJobs = list(ctx.h.snap?.jobs?.waiting).filter(j => waitingIds.includes(String(j.job_id)));
  const size = `${types.length ? `${esc(types.join(', '))} × ${vms.length}` : `${esc(p.live_vms ?? vms.length)} VMs`} <span class="co-meta">of ${esc(p.max_vms ?? '—')}</span>`;
  const on = vms.length ? vms.map(v => `<span class="mono">${esc(v.instance_id || '')}</span> ${esc(v.state || '')}`).join(', ') : '<span class="dim">no VMs</span>';
  const wait = waitingJobs.length ? waitingJobs.slice(0, 3).map(j => `<span class="mono">${esc(j.name)}</span>`).join(', ') : waitingIds.length ? `${plural(waitingIds.length, 'job')}` : '<span class="dim">—</span>';
  const stale = ov.state && ov.state !== 'live' && ov.reason ? `<div class="co-meta">${G.warn} ${esc(ov.state)}: ${esc(ov.reason)}</div>` : '';
  return `<tr data-key="co-ov-${esc(p.name)}"><td><a class="mono co-host" href="#capacity/overflow">AWS overflow</a><div class="co-meta mono">${esc(p.name)} pool</div></td><td class="mono">${size}</td>
    <td>${G.ring} scaler-owned${stale}</td><td>${on}</td><td>${wait}</td><td>–</td><td></td></tr>`;
}
// Grants: the table Holds and Access share (one row shape, Revoke through the sheet).
function grantsTable(ctx, h, {hold = null, ended = false} = {}) {
  const {esc} = h, g = data(ctx, 'grants');
  if (!g) return ctx.source('grants', 'Access grants');
  const access = data(ctx, 'access');
  const rowsOf = ended ? list(g.ended) : list(g.active);
  const shown = rowsOf.filter(x => (!hold || x.claim_id === hold) && ctx.inScope(x.host));
  const conn = x => {
    const row = list(access?.hosts).find(r => r.host === x.host);
    if (!('open_connections' in x)) return '<span class="dim">not served</span>';
    return access && (!row || row.agent !== 'reporting') ? `<span class="dim" title="The host does not report access, so open connections are not known.">unknown</span>` : esc(x.open_connections);
  };
  const holdCell = x => { const hd = liveHolds(ctx).find(c => c.id === x.claim_id); return hd ? holdLink(esc, hd) : `<span class="mono" title="${esc(x.claim_id)}">${esc(String(x.claim_id || '').slice(0, 8))}</span>`; };
  if (ended) return shown.length ? `<div class="tablewrap"><table class="co-tbl"><thead><tr><th>Holder</th><th>Host</th><th>Hold</th><th>State</th><th>Ended</th><th>By</th><th>Uses</th></tr></thead><tbody>${shown.map(x =>
    `<tr data-key="co-ge-${esc(x.id)}"><td class="mono">${esc(holderShort(x.holder))}</td><td class="mono">${esc(x.host)}</td><td>${holdCell(x)}</td><td>${G.dash} ${esc(x.state || 'ended')}</td><td class="mono">${esc(hm(x.ended_at))}</td><td>${esc(x.ended_by || '—')}${x.end_reason ? ` · “${esc(x.end_reason)}”` : ''}</td><td class="mono">${esc(x.uses || 0)}</td></tr>`).join('')}</tbody></table></div>`
    : '<p class="co-empty">No recently ended grants.</p>';
  if (!shown.length) return `<p class="co-empty">No active access grants${hold ? ' on this hold' : ''}: no session holds a certificate now. A session holding a claim asks with <span class="mono">ci-fleet access grant --claim ID</span>.</p>`;
  return `<div class="tablewrap"><table class="co-tbl"><thead><tr><th>Holder</th><th>Host</th>${hold ? '' : '<th>Hold</th>'}<th>Issued</th><th>Expires</th><th>Open connections</th><th>Uses</th><th><span class="sr">Actions</span></th></tr></thead><tbody>${shown.map(x =>
    `<tr data-key="co-g-${esc(x.id)}"><td class="mono" title="${esc(ctx.holderText(x.holder))}">${esc(holderShort(x.holder))}</td><td class="mono">${esc(x.host)}${x.user ? `<div class="co-meta">${esc(x.user)}</div>` : ''}</td>${hold ? '' : `<td>${holdCell(x)}</td>`}
      <td class="mono">${esc(hm(x.issued_at))}</td><td class="mono" title="${esc(leftText(ctx, x.expires_at))}">${esc(hm(x.expires_at))}</td><td class="mono">${conn(x)}</td><td class="mono">${x.uses ? esc(x.uses) : '<span class="dim">never</span>'}</td>
      <td class="r"><button type="button" class="btn sm danger" data-act="co-op" data-surface="access" data-op="revoke-grant" data-grant="${esc(x.id)}">Revoke…</button></td></tr>`).join('')}</tbody></table></div>`;
}
function unclaimedSection(ctx, h) {
  const {esc} = h, a = data(ctx, 'activity');
  if (!a) return sec('Unclaimed activity', '', ctx.source('activity', 'Host activity'));
  const items = list(a.unattributed).filter(x => ctx.inScope(x.host));
  const idle = list(a.claims).filter(c => c.state === 'idle' && ctx.inScope(c.host));
  const blind = list(a.hosts).filter(x => ctx.inScope(x.host) && x.coverage !== 'observed' && x.coverage !== 'excluded');
  const rows = items.map(x => {
    const since = x.unattributed_since || ctx.now;
    return `<div class="co-urow" data-key="co-un-${esc(x.key)}">${G.warn}<div><div class="co-qtitle">Activity on <a class="mono" href="#fleet/host/${encodeURIComponent(x.host)}">${esc(x.host)}</a> with no hold</div>
      <div class="co-meta">Seen for ${esc(h.dur(ctx.now - since))}, since <span class="mono">${esc(hm(since))}</span>${x.user ? ` · user <span class="mono">${esc(x.user)}</span>` : ''}${x.command ? ` · <span class="mono">${esc(String(x.command).slice(0, 80))}</span>` : ''}. Adopting opens New hold sized for it, held by this console; nothing is stopped.</div></div>
      <button type="button" class="btn primary" data-act="co-op" data-surface="observe" data-op="adopt" data-key="${esc(x.key)}">Adopt as hold</button></div>`;
  });
  for (const c of idle) {
    const verb = c.kind === 'intent' ? 'Close' : 'Release';
    rows.push(`<div class="co-urow" data-key="co-idle-${esc(c.id)}">${G.pause}<div><div class="co-qtitle">${c.kind === 'intent' ? 'Change' : 'Claim'} ${holdLink(esc, c)} on <span class="mono">${esc(c.host)}</span> is held but idle</div>
      <div class="co-meta">${esc(holderShort(c.holder))} · ${esc(c.purpose || 'no purpose given')} · ${untilText(ctx, c.expires_at)}. The host's agent sees nothing of this holder running there.</div></div>
      <button type="button" class="btn danger" data-act="co-op" data-surface="observe" data-op="release" data-claim="${esc(c.id)}">${verb}…</button></div>`);
  }
  const blindNote = blind.length ? `<p class="co-note">${G.warn} Not observed: ${blind.map(x => `<span class="mono">${esc(x.host)}</span>`).join(', ')}. No rows for a host here is not no activity · <a href="#coordination/occupancy">Occupancy</a></p>` : '';
  const total = items.length + idle.length;
  return sec('Unclaimed activity', total ? `<span class="co-o">${G.warn} ${total}</span>` : '',
    `${a.ledger === 'unavailable' ? '<p class="co-warn">The claims ledger could not be read: held work shows as unclaimed.</p>' : ''}${rows.join('') || '<p class="co-empty">No unclaimed activity and no idle holds on observed hosts.</p>'}${blindNote}`);
}
function endedHolds(ctx, h, kind) {
  const {esc} = h;
  const intents = kind === 'claim' ? [] : list(data(ctx, 'intents')?.ended);
  const reqs = list(data(ctx, 'inbox')?.ended).filter(r => kind === 'all' || (kind === 'change' && r.kind === 'intent'));
  const rows = [...intents.map(c => ({at: c.ended_at ?? c.expires_at, html: `<tr data-key="co-ei-${esc(c.id)}"><td>${G.dash} Change <a class="mono" href="${holdHref(c.id)}">${esc(holdTag({...c, kind: 'intent'}))}</a></td><td>${esc(c.purpose || '')}</td><td class="mono">${esc(list(c.resources).join(', '))}</td><td class="mono">${esc(holderShort(c.holder))}</td><td>${esc(c.state)}${c.ended_by ? ` by ${esc(c.ended_by)}` : ''}${c.end_reason ? ` · “${esc(c.end_reason)}”` : ''}</td><td class="mono">${esc(hm(c.ended_at ?? c.expires_at))}</td></tr>`})),
    ...reqs.map(r => ({at: r.decided_at ?? r.expires_at, html: `<tr data-key="co-er-${esc(r.id)}"><td>${G.dash} <a class="mono" href="${reqHref(r.id)}">${esc(reqName(r))}</a></td><td>${esc(r.summary)}</td><td class="mono">${esc(list(r.resources).join(', '))}</td><td class="mono">${esc(holderShort(r.requester))}</td><td>${esc(r.state)}${r.decided_by ? ` by ${esc(holderShort(r.decided_by))}` : ''}${r.reason ? ` · “${esc(r.reason)}”` : ''}</td><td class="mono">${esc(hm(r.decided_at ?? r.expires_at))}</td></tr>`}))]
    .sort((x, y) => (y.at || 0) - (x.at || 0)).map(x => x.html);
  const claimsNote = kind === 'change' ? '' : '<p class="co-note">Ended claims are not served by the collector: the brief lists live claims only. Each one ended is in the <a href="#journal">Journal</a>.</p>';
  return `${rows.length ? `<div class="tablewrap"><table class="co-tbl"><thead><tr><th>Hold</th><th>Purpose</th><th>Resources</th><th>Holder</th><th>How it ended</th><th>Ended</th></tr></thead><tbody>${rows.join('')}</tbody></table></div>` : '<p class="co-empty">Nothing ended recently.</p>'}${claimsNote}`;
}
function newHoldPanel(ctx, h) {
  const k = ctx.ui.newHold;
  if (!k) return '';
  const {esc} = h;
  const seg = `<div class="seg co-fseg" role="group" aria-label="Kind of hold">${[['claim', 'Claim · reserve memory and CPUs'], ['change', 'Change · declare work on a resource']].map(([v, l]) =>
    `<button type="button" data-act="co-newhold-kind" data-v="${v}"${v === k ? ' aria-current="page"' : ''}>${esc(l)}</button>`).join('')}</div>`;
  const form = k === 'change' ? part('maintenance', 'declareSection')(ctx) : part('control', 'requestForm')(ctx);
  return `<section class="co-sec co-new" data-key="co-new"><div class="co-sechead"><h2 class="lbl">New hold</h2><button type="button" class="btn sm" data-act="co-newhold-close">Close</button></div>
    ${seg}<div class="co-newform">${form}</div><p class="co-note">Reviewing opens the sheet with what it will hold; nothing is filed until you confirm there.</p></section>`;
}
function holdsView(route, h, ctx) {
  const {esc} = h;
  const kind = ctx.ui.coKind || 'all', state = ctx.ui.coState || 'live';
  const actions = `${filterSeg(esc, 'kind', KINDS, kind, 'Kind')}${filterSeg(esc, 'state', STATES, state, 'State')}<button type="button" class="btn primary co-push" data-act="co-newhold">New hold</button>`;
  const body = state === 'ended'
    ? sec('Ended holds', '', endedHolds(ctx, h, kind)) + (kind === 'change' ? '' : sec('Ended access grants', '', grantsTable(ctx, h, {ended: true})))
    : sec('Holds by host', '', holdsTable(ctx, h, kind) + '<p class="co-note">Showing live holds. Ended holds appear under the Ended filter, not in the Journal.</p>')
      + (kind === 'change' ? '' : sec('Access grants', 'on their hold', grantsTable(ctx, h)))
      + unclaimedSection(ctx, h);
  return `<div class="co-page">${header(h, ctx, 'holds', actions)}${newHoldPanel(ctx, h)}${body}</div>`;
}

/* ------------------------------------------------------------------ Occupancy and Access */
function occupancyView(route, h, ctx) {
  const P = k => part('observe', k);
  return `<div class="co-page co-legacy">${header(h, ctx, 'occupancy')}${ctx.source('brief', 'Coordination brief')}${P('kpis')(ctx)}${P('occupancy')(ctx)}${P('unclaimed')(ctx)}
    <p class="co-note">Claims, intents, refusals, the controller and access changes are recorded in the <a href="#journal">Journal</a> (source Coordination).</p></div>`;
}
function accessView(route, h, ctx) {
  const {esc} = h, access = data(ctx, 'access'), L = part('access', 'LABEL') || {};
  const mode = access?.fleet?.mode;
  const line = access ? `Enforcement: <strong>${esc(L[mode] || mode || '—')}</strong> fleet-wide${Object.values(access.overrides || {}).some(v => v && v.override && v.override !== 'follow') ? ', with host overrides' : ''} · set in <a href="#settings/access">Settings › Access</a>` : '';
  const g = data(ctx, 'grants');
  const scope = ctx.route.host ? `<p class="co-note">Host <span class="mono">${esc(ctx.route.host)}</span> only · <a href="#coordination/access">all hosts</a></p>` : '';
  return `<div class="co-page">${header(h, ctx, 'access')}${ctx.source('access', 'Brokered access')}${line ? `<p class="co-lead">${line}</p>` : ''}${scope}
    ${sec('Active access grants', g ? `<span class="mono">${list(g.active).filter(x => ctx.inScope(x.host)).length}</span>` : '', grantsTable(ctx, h))}
    ${sec('Break-glass key', 'standing · never handed to sessions', `<p class="co-meta">Not tied to a hold and never expires; no mode removes it. Each break-glass login is journaled as a <span class="mono">break_glass_login</span> action in the <a href="#journal">Journal</a>. Its check per host is under <a href="#settings/access">Settings › Access</a>.</p>`)}
    ${sec('Recently ended', '', grantsTable(ctx, h, {ended: true}))}
    <p class="co-note">Revoking takes the grant's principal off its host at the agent's next report (about 5 s) and ends its open connections. The hold itself stays.</p></div>`;
}

/* ------------------------------------------------------------------ entity pages */
/* An exact id, else (for requests) the sequence number, else a short id prefix that names exactly one row. */
function findBy(rows, id, {seq = false} = {}) {
  const exact = rows.find(x => x.id === id);
  if (exact) return exact;
  if (seq && /^\d+$/.test(id)) { const bySeq = rows.find(x => String(x.seq) === id); if (bySeq) return bySeq; }
  const prefixed = id.length >= 4 ? rows.filter(x => String(x.id).startsWith(id)) : [];
  return prefixed.length === 1 ? prefixed[0] : null;
}
function entityHead(h, back, backLabel, title, chips, line, actions = '') {
  return `<div class="co-ehead"><div><p class="co-crumb"><a href="${back}">${h.esc(backLabel)}</a> ›</p><h2 class="co-etitle">${title} ${chips}</h2>${line ? `<p class="co-meta">${line}</p>` : ''}</div>${actions ? `<div class="co-btns">${actions}</div>` : ''}</div>`;
}
const dl = rows => `<dl class="co-facts">${rows.filter(Boolean).map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('')}</dl>`;
function journalLink(h, actionId) {
  return actionId ? `<p class="co-meta">This record's journal entries: <a class="mono" href="#journal/action/${encodeURIComponent(actionId)}">action ${h.esc(String(actionId).slice(0, 8))}</a> · <a href="#journal">Journal</a></p>`
    : '<p class="co-meta">No journal action is recorded for it.</p>';
}
function requestView(route, h, ctx) {
  const {esc} = h, ib = data(ctx, 'inbox');
  const head = header(h, ctx, 'inbox');
  if (!ib) return `<div class="co-page">${head}${ctx.source('inbox', 'Controller inbox')}</div>`;
  const id = String(route.id || '');
  const all = [...list(ib.open), ...list(ib.ended)];
  const rq = findBy(all, id, {seq: true});
  if (!rq) return `<div class="co-page">${head}<p class="co-empty">No request ${esc(id)} in the inbox or its recent history. Older decisions are in the <a href="#journal">Journal</a>.</p></div>`;
  const open = ['pending', 'queued'].includes(rq.state), intent = rq.detail?.intent || {};
  const glyph = rq.state === 'pending' ? G.need : rq.state === 'queued' ? G.dr : rq.state === 'approved' ? G.ok : G.dash;
  const own = rq.requester && rq.requester.session === ctx.session;
  const actions = open ? decideButtons(ctx, rq) + (own ? '<button type="button" class="btn" data-act="co-withdraw" data-req="' + esc(rq.id) + '">Withdraw</button>' : '') : '';
  const lines = conflictLines(ctx, rq);
  const by = rq.decided_by;
  return `<div class="co-page">${head}${entityHead(h, '#coordination', 'Inbox', `<span class="mono">${esc(reqName(rq))}</span>`, `${tag(esc, kindWord(rq))}${intent.disruptive ? tag(esc, 'Disruptive', 'o') : ''}`,
      `${glyph} ${esc(rq.state)} · ${esc(rq.summary)} · from ${esc(holderShort(rq.requester))}`, actions)}
    ${sec('What it asks', '', dl([['Summary', esc(rq.summary)], ['Kind', esc(kindWord(rq))], ['Requester', `<span class="mono">${esc(ctx.holderText(rq.requester))}</span>${rq.requester?.effort ? ` · effort <span class="mono">${esc(rq.requester.effort)}</span>` : ''}`],
      list(rq.resources).length ? ['Resources', list(rq.resources).map(r => `<span class="mono co-res">${esc(r)}</span>`).join(', ')] : null,
      rq.kind === 'intent' ? ['Impact', intent.disruptive === false ? 'routine' : 'disruptive'] : null,
      n(intent.ttl) !== null ? ['Lasts', `${esc(h.dur(intent.ttl))} once admitted`] : null,
      rq.kind === 'preempt' && rq.detail?.claim ? ['Hold to end', `<a class="mono" href="${holdHref(rq.detail.claim)}">${esc(String(rq.detail.claim).slice(0, 8))}</a>${n(rq.detail.shorten_to) !== null ? ` · shorten to ${esc(hm(rq.detail.shorten_to))}` : ''}`] : null,
      ['Filed', `<span class="mono">${esc(h.fmtStamp(rq.created_at))}</span> · ${esc(ctx.ago(rq.created_at))}`],
      open ? ['Gives up', `<span class="mono">${esc(hm(rq.expires_at))}</span> · ${esc(ctx.left(rq.expires_at))}`] : null,
      ['ID', `<span class="mono">${esc(rq.id)}</span>`]]))}
    ${sec('Conflicts', '', lines.length ? `<ul class="co-lines">${lines.map(l => `<li>${l}</li>`).join('')}</ul>` : '<p class="co-empty">None: nothing else holds what it names.</p>')}
    ${sec('Decision', '', by || rq.reason ? dl([by ? ['Decided by', `<span class="mono">${esc(ctx.holderText(by))}</span>${by.as ? ` as ${esc(by.as === 'controller' ? 'the fleet controller' : by.as === 'human' ? 'a person' : by.as)}` : ''}`] : null,
      rq.decided_at ? ['When', `<span class="mono">${esc(h.fmtStamp(rq.decided_at))}</span>`] : null, rq.reason ? ['Reason', `“${esc(rq.reason)}”`] : null,
      rq.outcome && Object.keys(rq.outcome).length ? ['Outcome', `<span class="mono">${esc(JSON.stringify(rq.outcome))}</span>`] : null]) : '<p class="co-empty">Undecided. The fleet controller or a person decides; a change is also admitted on its own once its conflicts end.</p>')}
    ${sec('Journal', '', journalLink(h, rq.action_id))}</div>`;
}
function holdView(route, h, ctx) {
  const {esc} = h, b = data(ctx, 'brief');
  const head = header(h, ctx, 'holds');
  if (!b) return `<div class="co-page">${head}${ctx.source('brief', 'Coordination brief')}</div>`;
  const id = String(route.id || '');
  const live = [...list(b.claims), ...list(b.intents)];
  const hold = findBy(live, id);
  const ended = !hold && findBy(list(data(ctx, 'intents')?.ended), id);
  if (!hold && !ended) {
    const waiting = findBy(list(data(ctx, 'inbox')?.open), id);
    if (waiting) return `<div class="co-page">${head}<p class="co-empty">${esc(id)} is a request waiting in the inbox, not a hold yet: <a href="${reqHref(waiting.id)}">${esc(reqName(waiting))}</a>.</p></div>`;
    return `<div class="co-page">${head}<p class="co-empty">No live hold ${esc(id)}. A claim that ended is in the <a href="#journal">Journal</a>; ended changes are under Holds › Ended.</p></div>`;
  }
  const x = hold || {...ended, kind: 'intent'};
  const word = x.kind === 'intent' ? 'Change' : 'Claim';
  const act = list(data(ctx, 'activity')?.claims).find(c => c.id === x.id);
  const glyph = ended ? G.dash : act?.state === 'idle' ? G.pause : G.live;
  const state = ended ? x.state : act?.state === 'idle' ? 'held, idle' : 'held';
  let actions = '';
  if (hold) {
    const mine = hold.holder && hold.holder.session === ctx.session, login = h.state.who?.login;
    const term = Math.max(60, Math.min(43200, (hold.expires_at - (hold.renewed_at || hold.created_at)) || 3600));
    const ttl = Math.floor(Math.min(term, hold.capped ? hold.capped.until - ctx.now : 43200, hold.created_at + 72 * 3600 - ctx.now));
    const extendWhy = !mine ? `Held by session ${hold.holder?.session}; only that session may extend it (this console is ${ctx.session}).` : ttl < 60 ? 'It cannot be renewed further; release it and make a new one.' : '';
    const endWhy = login && hold.holder?.login && hold.holder.login !== login ? `Held by login ${hold.holder.login}; only that login may end it.` : '';
    actions = `<button type="button" class="btn" data-act="co-op" data-surface="control" data-op="extend" data-hold="${esc(hold.id)}" data-ttl="${esc(ttl)}"${extendWhy ? ` disabled title="${esc(extendWhy)}"` : ''}>Extend</button>`
      + `<button type="button" class="btn danger" data-act="co-op" data-surface="control" data-op="release" data-hold="${esc(hold.id)}"${endWhy ? ` disabled title="${esc(endWhy)}"` : ''}>${hold.kind === 'intent' ? 'Close' : 'Release'}…</button>`;
  }
  const hosts = hold ? hostsOfHold(ctx, hold) : [];
  return `<div class="co-page">${head}${entityHead(h, '#coordination/holds', 'Holds', `${esc(word)} <span class="mono">${esc(holdTag(x))}</span>`, x.disruptive ? tag(esc, 'Disruptive', 'o') : '',
      `${glyph} ${esc(state)} · ${esc(x.purpose || '')} · ${esc(holderShort(x.holder))}${hold ? ` · ${untilText(ctx, x.expires_at)}` : ''}`, actions)}
    ${sec('What it holds', '', dl([['Purpose', esc(x.purpose || '—')], ['Resources', list(x.resources).map(r => `<span class="mono co-res">${esc(r)}</span>`).join(', ') || '—'],
      hosts.length ? ['Host', hosts.map(hh => `<a class="mono" href="#fleet/host/${encodeURIComponent(hh)}">${esc(hh)}</a>`).join(', ')] : null,
      x.kind !== 'intent' ? ['Size', `<span class="mono">${esc(mibGib(x.need?.memory_mib))} · ${esc(x.need?.cpus ?? '—')} CPU</span>`] : ['Impact', x.disruptive ? 'disruptive: conflicts with every hold on these resources' : 'routine'],
      ['Holder', `<span class="mono">${esc(ctx.holderText(x.holder))}</span>${x.holder?.effort ? ` · effort <span class="mono">${esc(x.holder.effort)}</span>` : ''}`],
      ['Taken', `<span class="mono">${esc(h.fmtStamp(x.created_at))}</span> · ${esc(ctx.ago(x.created_at))}`],
      hold ? ['Ends', `<span class="mono">${esc(h.fmtStamp(x.expires_at))}</span> · ${esc(ctx.left(x.expires_at))}${x.capped ? ` · <span class="co-o">capped by ${esc(x.capped.by)}</span>` : ''}`]
        : ['Ended', `<span class="mono">${esc(h.fmtStamp(x.ended_at ?? x.expires_at))}</span>${x.ended_by ? ` by ${esc(x.ended_by)}` : ''}${x.end_reason ? ` · “${esc(x.end_reason)}”` : ''}`],
      act ? ['Activity', act.state === 'idle' ? `${G.pause} idle: the host's agent sees nothing of this holder running there` : esc(act.state)] : null,
      // approval is "not_required" for a routine hold, else "approved:<request id>" (cifleet/claims.py approval_of)
      typeof x.approval === 'string' ? ['Approval', x.approval.startsWith('approved:')
        ? `approved by request <a class="mono" href="${reqHref(x.approval.slice(9))}">${esc(x.approval.slice(9, 17))}</a>`
        : x.approval === 'not_required' ? 'not needed: a routine hold' : esc(x.approval)] : null,
      ['ID', `<span class="mono">${esc(x.id)}</span> · CLI/MCP: ${x.kind === 'intent' ? 'intent' : 'claim'}`]]))}
    ${sec('Access grants', '', grantsTable(ctx, h, {hold: x.id}))}
    ${sec('Journal', '', journalLink(h, x.action_id))}</div>`;
}

/* ------------------------------------------------------------------ the module */
const VIEWS = {inbox: inboxView, holds: holdsView, occupancy: occupancyView, access: accessView};
function render(route, h) {
  const ctx = ctxFor(route, h);
  if (route.id && route.legacyHash === '#coordination/maintenance') return holdView(route, h, ctx);
  if (route.id && route.legacyHash === '#coordination/control') return requestView(route, h, ctx);
  const view = VIEWS[route.sub];
  return view ? view(route, h, ctx) : null;
}
function newHold(ctx, host, kind) {
  ctx.ui.newHold = kind || ctx.ui.newHold || 'claim';
  if (host) {
    ctx.ui.prefill = {host};
    ctx.ui.mtDraft = {hosts: [host], extra: '', start: 'clear', ttlMin: '60', wait: 43200, summary: '', disruptive: true};
  }
}
const act = {
  coord(el, h) { runOp(el.dataset.op, el.dataset, el, h.state.route, h); },
  'co-op'(el, h) { runOp(el.dataset.op, el.dataset, el, h.state.route, h, el.dataset.surface); },
  'co-decide'(el, h) {
    const ctx = ctxFor(h.state.route, h);
    const rq = list(data(ctx, 'inbox')?.open).find(x => x.id === el.dataset.req);
    const spec = rq && decideSheet(rq, el.dataset.verb, ctx, h);
    if (spec) h.sheet(spec);
  },
  'co-handover'(el, h) { const ctx = ctxFor(h.state.route, h); ctx.ui.coHandover = !ctx.ui.coHandover; ctx.ui.formError = null; h.renderRoute(); },
  'co-revoke'(el, h) {
    const ctx = ctxFor(h.state.route, h), role = part('control', 'roleOf')(ctx);
    const spec = C().surface('control').actions.revoke({}, ctx);
    if (spec) h.sheet(enrich(spec, ctx, h, {title: 'Revoke the fleet controller role?', confirm: 'Revoke role',
      facts: [['Target', `fleet controller · ${holderShort(role.holder)}`], ['Now', `held ${h.dur(Math.max(0, ctx.now - role.taken_at))} · tenure #${role.epoch}`],
        ['After', 'vacant until a session takes it; open requests wait for a person']],
      note: 'You get an action ID and a Journal entry. The holding session learns at its next heartbeat that the role is gone.'}));
  },
  'co-withdraw'(el, h) {
    const ctx = ctxFor(h.state.route, h);
    const rq = list(data(ctx, 'inbox')?.open).find(x => x.id === el.dataset.req);
    if (!rq) return;
    h.sheet(enrich({title: `Withdraw ${reqName(rq).toLowerCase()}`, confirm: 'Withdraw', path: `/api/requests/${encodeURIComponent(rq.id)}/withdraw`,
      desc: `Takes “${rq.summary}” out of the controller inbox; it will not be decided or admitted.`, reasonLabel: 'Reason · optional, recorded on the request',
      body: reason => ({session: ctx.session, ...(reason ? {reason} : {})}), done: () => 'withdrawn.'}, ctx, h,
    {facts: [['Target', `${reqName(rq).toLowerCase()} · ${holderShort(rq.requester)}`], ['Now', rq.state], ['After', 'withdrawn']]}));
  },
  'co-newhold'(el, h) {
    const ctx = ctxFor(h.state.route, h);
    newHold(ctx, el.dataset.host || '', null);
    if (h.state.route.sub !== 'holds' || h.state.route.id) location.hash = '#coordination/holds';
    else { h.renderRoute(); window.scrollTo({top: 0}); }
  },
  'co-newhold-kind'(el, h) { const ctx = ctxFor(h.state.route, h); ctx.ui.newHold = el.dataset.v; ctx.ui.formError = null; h.renderRoute(); },
  'co-newhold-close'(el, h) { const ctx = ctxFor(h.state.route, h); ctx.ui.newHold = null; ctx.ui.formError = null; h.renderRoute(); },
  'co-filter'(el, h) { const ctx = ctxFor(h.state.route, h); ctx.ui[el.dataset.k === 'kind' ? 'coKind' : 'coState'] = el.dataset.v; h.renderRoute(); },
};
// Decorate the forms' sheets: a new claim or change states what it will hold.
function decorateForm(name, h) {
  return (spec, ctx) => {
    if (name === 'request') {
      const b = spec.body(''), p = ctx.ui.preview?.data;
      return {title: 'Request a claim?', facts: [['Target', b.host ? `host:${b.host}` : 'whichever host fits best'],
        ['After', p && p.granted ? `claim on ${p.host}, leaving ${gib(p.left_memory)} and ${p.left_cpus} CPU there${list(p.waiting_jobs).length ? `; ${plural(p.waiting_jobs.length, 'CI job')} wait for that host` : ''}` : p && p.granted === false ? `would be refused now: ${p.reason || 'no reason given'}` : 'the collector places it when you confirm'],
        ['Holder', `human · ${ctx.session}`]],
        diff: [`hold on ${b.host ? 'host:' + b.host : 'a fleet host'}`, '+ kind      Claim', `+ size      ${mibGib(b.need.memory_mib)} · ${b.need.cpus} CPU`, `+ purpose   ${b.purpose}`, `+ lasts     ${h.dur(b.ttl)}`].join('\n'),
        note: 'You get an action ID and a Journal entry. The claim ends at its time unless this console extends it.'};
    }
    if (name === 'mt-declare') {
      const b = spec.body('');
      return {title: 'Declare a change?', facts: [['Target', b.resources.join(', ')], ['Holder', `human · ${ctx.session}`]],
        diff: [`hold on ${b.resources.join(', ')}`, '+ kind      Change', `+ purpose   ${b.summary}`, `+ impact    ${b.disruptive ? 'disruptive' : 'routine'}`, `+ lasts     ${h.dur(b.ttl)} once admitted`, b.wait ? `  gives up  after ${h.dur(b.wait)} if not clear` : null].filter(Boolean).join('\n'),
        note: 'You get an action ID and a Journal entry. A change that conflicts reads waiting until it is admitted.'};
    }
    if (name === 'handover') return {title: 'Hand over the fleet controller role?', note: 'You get an action ID and a Journal entry. The role reads handed over once the receiving session heartbeats.'};
    return {};
  };
}
function submit(e, h) {
  const form = e.target.closest && e.target.closest('[data-coord-form]');
  if (!form) return false;
  e.preventDefault();
  const name = form.dataset.coordForm;
  if (name === 'request' || name === 'mt-declare') { const ctx = ctxFor(h.state.route, h); ctx.ui.newHold = ctx.ui.newHold || (name === 'request' ? 'claim' : 'change'); }
  return runForm(name, form, h.state.route, h, decorateForm(name, h));
}
function input(e, h) {
  const form = e.target.closest && e.target.closest('[data-coord-form]');
  return form ? runInput(form.dataset.coordForm, form, h.state.route, h) : false;
}

window.CIFleetPages = window.CIFleetPages || {};
window.CIFleetPages.coordination = {render, act, submit, input, change: input,
  lib: {ctxFor, enrich, runOp, runForm, runInput, holderShort, signedAs, sec, tag, G, sid, findBy}};
})();
