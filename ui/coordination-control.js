'use strict';
// The Coordination control surface (registered with ui/coordination.js): the fleet controller role, the holds on
// each host, the host request form, and the controller's inbox decisions, as parts and actions page-coordination.js uses.
// Reads GET /api/brief and GET /api/controller/inbox; the fleet snapshot (ctx.h.snap) maps running CI jobs to hosts.
// Writes are specs for the console's sign-in and confirmation flow; their bodies follow cifleet/claims.py
// (request_host, renew, end) and cifleet/controller.py (handover, revoke, decide).
(() => {
const SESSION = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;   // claims.SESSION
const LOGIN = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$/;       // controller.LOGIN
const HARNESSES = ['claude', 'codex', 'human', 'other'];  // claims.HARNESSES
const MIN_TTL = 60, MAX_TTL = 12 * 3600, MAX_LIFETIME = 72 * 3600;
const PREVIEW_REFRESH_MS = 15000;
const DEFAULT_REQ = {memory: '8', cpus: '2', minutes: '60', host: '', purpose: ''};
let previewTimer = null;

const sec = (id, title, sub, body) => `<section class="coord-section ctl" aria-labelledby="${id}" data-key="${id}">
  <div class="sechead"><h2 id="${id}">${title}</h2>${sub ? `<span class="dim small">${sub}</span>` : ''}</div>${body}</section>`;
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
const brief = ctx => ctx.res('brief').data;
const inbox = ctx => ctx.res('inbox').data;
// The role: from the inbox read, or from the brief's controller summary while that read is loading or failing
// (never when the collector does not serve the controller route at all).
const roleOf = ctx => {
  const ib = inbox(ctx), b = brief(ctx);
  if (ib && ib.role) return ib.role;
  return !ctx.res('inbox').absent && b && b.controller && b.controller.role || null;
};
const req = ctx => (ctx.ui.ctlReq = ctx.ui.ctlReq || {...DEFAULT_REQ, gen: 0});
const holds = ctx => { const b = brief(ctx) || {}; return [...(b.claims || []), ...(b.intents || [])]; };
const findHold = (ctx, id) => holds(ctx).find(c => c.id === id);
const pathOf = hold => `/api/${hold.kind === 'intent' ? 'intents' : 'claims'}/${encodeURIComponent(hold.id)}`;
const noun = hold => hold.kind === 'intent' ? 'intent' : 'claim';
const withReason = (body, reason) => reason ? {...body, reason} : body;

// The brief host a runner sits on: the fleet snapshot names its alias; the brief lists busy and paused runners.
function runnerHost(ctx, hosts, name) {
  const snap = ctx.h.snap;
  const runner = snap && (snap.runners || []).find(r => r.name === name);
  if (runner) { const h = hosts.find(x => (x.alias || x.host) === runner.alias || x.host === runner.alias); if (h) return h.host; }
  const h = hosts.find(x => (x.busy_runners || []).includes(name) || (x.paused_runners || []).includes(name));
  return h ? h.host : null;
}
// Every brief host a hold or request names (host:<name>, or runner:<name> on that host).
function holdHosts(ctx, hosts, hold) {
  const out = new Set();
  for (const r of hold.resources || []) {
    const host = ctx.hostOf(r);
    if (host) {
      const low = host.toLowerCase();
      const h = hosts.find(x => x.host.toLowerCase() === low || (x.alias || '').toLowerCase() === low);
      out.add(h ? h.host : host);
    } else if (typeof r === 'string' && r.startsWith('runner:')) { const h = runnerHost(ctx, hosts, r.slice(7)); if (h) out.add(h); }
  }
  return out;
}

// -- 3. request a host -----------------------------------------------------------
function needOf(r) {
  const gib = Number(r.memory), cpus = String(r.cpus).trim() === '' ? 0 : Number(r.cpus), minutes = Number(r.minutes);
  if (String(r.memory).trim() === '' || !(gib > 0) || gib > 1024) return {error: 'Memory is more than 0 and at most 1024 GiB.'};
  if (!Number.isInteger(cpus) || cpus < 0 || cpus > 256) return {error: 'CPUs is a whole number from 0 to 256.'};
  if (!Number.isFinite(minutes) || minutes * 60 < MIN_TTL || minutes * 60 > MAX_TTL) return {error: 'Duration is 1 minute to 12 hours (720 minutes).'};
  return {memory_mib: Math.max(1, Math.round(gib * 1024)), cpus, ttl: Math.round(minutes * 60)};
}
const previewUrl = (need, host) => `/api/claims/preview?memory_mib=${need.memory_mib}&cpus=${need.cpus}${host ? `&host=${encodeURIComponent(host)}` : ''}`;
// Debounced: one preview ~300 ms after the last change, and again when the shown one is old.
function schedulePreview(ctx) {
  const r = req(ctx), need = needOf(r);
  if (need.error) { clearTimeout(previewTimer); ctx.ui.ctlPreviewWant = null; return; }
  const url = previewUrl(need, r.host);
  if (url === ctx.ui.ctlPreviewWant && Date.now() - (ctx.ui.ctlPreviewAt || 0) < PREVIEW_REFRESH_MS) return;
  ctx.ui.ctlPreviewWant = url; ctx.ui.ctlPreviewAt = Date.now();
  clearTimeout(previewTimer);
  const api = ctx.api, ui = ctx.ui;
  previewTimer = setTimeout(() => { ui.ctlPreviewFor = url; api.fetchOnce('preview', url); }, 300);
}

function previewLine(ctx) {
  const {esc} = ctx.h;
  const r = req(ctx), need = needOf(r);
  if (need.error) return `<p class="coord-live" role="status">${esc(need.error)}</p>`;
  const p = ctx.ui.preview;
  if (!p || ctx.ui.ctlPreviewFor !== previewUrl(need, r.host)) return '<p class="coord-live" role="status">Checking where it would go…</p>';
  if (p.absent) return `<p class="coord-live" role="status">${ctx.notServed('the placement preview')} · the collector decides where it goes when you request.</p>`;
  if (p.error) return `<p class="coord-live refused" role="status">Preview unavailable: ${esc(p.error)}</p>`;
  const d = p.data || {};
  if (d.granted) {
    const jobs = d.waiting_jobs || [];
    const wait = jobs.length ? ` <span class="amber">· ${plural(jobs.length, 'CI job')} wait${jobs.length === 1 ? 's' : ''} for that host (${esc(jobs.slice(0, 2).map(j => j.name).join(', '))}); the claim takes room it could use.</span>`
      : ' · no CI job waits for that host.';
    return `<p class="coord-live ok" role="status">Would go on <span class="mono">${esc(d.host)}</span>, leaving <span class="mono">${esc(ctx.gib(d.left_memory))}</span> and <span class="mono">${esc(d.left_cpus)} CPU</span> there for further claims${wait}</p>`;
  }
  const holders = (d.holders || []).length ? `<br><span class="small">In the way: ${esc(d.holders.join('; '))}</span>` : '';
  const hosts = (d.hosts || []).length ? `<ul class="ctl-refusals small">${d.hosts.map(x => `<li><span class="mono">${esc(x.host)}</span>: ${esc(x.reason)}${(x.holders || []).length ? ` <span class="dim">(${esc(x.holders.join('; '))})</span>` : ''}</li>`).join('')}</ul>` : '';
  return `<div class="coord-live refused" role="status">Would be refused: ${esc(d.reason || 'no reason given')}${holders}${hosts}</div>`;
}

function requestForm(ctx) {
  const {esc} = ctx.h;
  if (ctx.ui.prefill) { // the cross-surface prefill contract: take it once, then clear
    const p = ctx.ui.prefill, r = req(ctx);
    ctx.ui.prefill = null;
    if (p.host != null) r.host = String(p.host);
    if (Number(p.memory_mib) > 0) r.memory = String(+(p.memory_mib / 1024).toFixed(2));
    if (p.cpus != null) r.cpus = String(p.cpus);
    if (p.purpose != null) r.purpose = String(p.purpose).slice(0, 200);
    r.gen++; // a new form key, so the fields show the prefill rather than what was typed before
  }
  const r = req(ctx), b = brief(ctx);
  schedulePreview(ctx);
  const hosts = (b && b.hosts) || [];
  const names = hosts.map(h => h.host);
  if (r.host && !names.includes(r.host)) names.push(r.host);
  const opts = [`<option value=""${r.host ? '' : ' selected'}>Any host that fits</option>`, ...names.map(n => {
    const h = hosts.find(x => x.host === n);
    const note = !h ? ' (not in the brief)' : ctx.refusal(h) ? ' (refuses claims)' : ` (${ctx.gib(h.left_memory)} · ${h.left_cpus} CPU left)`;
    return `<option value="${esc(n)}"${r.host === n ? ' selected' : ''}>${esc(n + note)}</option>`;
  })].join('');
  const body = `${b ? '' : ctx.source('brief', 'Hosts for the form')}<form class="coord-form ctl-request" data-coord-form="request" data-key="ctl-request-${r.gen}">
    <label><span class="small dim">Memory, GiB</span><input type="number" name="memory" id="ctl-req-memory" min="0.5" max="1024" step="0.5" required value="${esc(r.memory)}"></label>
    <label><span class="small dim">CPUs</span><input type="number" name="cpus" min="0" max="256" step="1" value="${esc(r.cpus)}"></label>
    <label><span class="small dim">Duration, minutes (1–720)</span><input type="number" name="minutes" min="1" max="720" step="1" required value="${esc(r.minutes)}"></label>
    <label><span class="small dim">Host</span><select name="host">${opts}</select></label>
    <label class="ctl-span"><span class="small dim">Purpose (recorded in the ledger)</span><input type="text" name="purpose" maxlength="200" required autocomplete="off" placeholder="what the host is for, e.g. a release build" value="${esc(r.purpose)}"></label>
    <div class="ctl-span" aria-live="polite">${previewLine(ctx)}</div>
    <div class="btnrow ctl-span"><button type="submit" class="btn">Request claim</button><span class="dim small">Held by <span class="mono">human · ${esc(ctx.session)}</span>; it ends at its TTL unless this console extends it.</span></div>
    ${ctx.formError('request')}</form>`;
  return sec('ctl-request', 'Request a host', 'a claim reserves memory and CPUs on one host', body);
}

// -- actions and forms -----------------------------------------------------------
const DECIDE = {
  approve: ['Approve', rq => rq.kind === 'intent' ? 'Admits the change intent now, over the holds it conflicts with.'
    : rq.kind === 'preempt' ? 'Ends or shortens the hold it names.' : 'Answers yes; the requester sees the reason.'],
  queue: ['Queue', rq => rq.kind === 'intent' ? 'Keeps it waiting; it is admitted when nothing it conflicts with is active.' : 'Keeps it waiting for a later decision.'],
  deny: ['Deny', () => 'Refuses it; the requester sees the reason.'],
};
const readReq = (el, ctx) => Object.assign(req(ctx), {memory: el.memory.value, cpus: el.cpus.value, minutes: el.minutes.value,
  host: el.host.value, purpose: el.purpose.value});

window.CIFleetCoordination.register('control', {
  reads: ['brief', 'inbox', 'activity'],
  parts: {requestForm, roleOf, holds, holdHosts, runnerHost, findHold, DECIDE},
  actions: {
    revoke(d, ctx) {
      const role = roleOf(ctx);
      if (!role || role.state !== 'held') return;
      return {title: 'Revoke the controller role', confirm: 'Revoke',
        desc: `Ends the tenure of ${ctx.holderText(role.holder)} now. The role stays vacant until a session takes it; open requests wait for a person.`,
        path: '/api/controller/revoke', reasonRequired: true, reasonLabel: 'Reason (required, recorded in the journal)',
        body: reason => ({session: ctx.session, harness: 'human', reason}), done: () => 'the role is vacant.'};
    },
    extend(d, ctx) {
      const hold = findHold(ctx, d.hold), ttl = Number(d.ttl);
      if (!hold || !(ttl >= MIN_TTL)) return;
      return {title: `Extend ${noun(hold)} ${ctx.short(hold.id)}`, confirm: 'Extend',
        desc: `Renews "${hold.purpose}" to end ${ctx.h.dur(ttl)} from now (it has ${ctx.left(hold.expires_at)}).`,
        path: `${pathOf(hold)}/renew`, reasonLabel: 'Note (not sent; a renewal records no reason)',
        body: () => ({session: ctx.session, ttl}), done: data => `it now ends ${ctx.h.fmtStamp(data.claim && data.claim.expires_at)}.`};
    },
    release(d, ctx) {
      const hold = findHold(ctx, d.hold);
      if (!hold) return;
      const forced = !hold.holder || hold.holder.session !== ctx.session;
      const verb = hold.kind === 'intent' ? 'Close' : 'Release';
      return {title: `${forced ? `Force-${verb.toLowerCase()}` : verb} ${noun(hold)} ${ctx.short(hold.id)}`, confirm: verb,
        desc: `${hold.kind === 'intent' ? 'Closes the change intent' : 'Releases the claim'} "${hold.purpose}" held by ${ctx.holderText(hold.holder)}.${forced ? ' Another session holds it, so this ends it with force: that needs the same forge login and a reason.' : ''}`,
        path: `${pathOf(hold)}/${hold.kind === 'intent' ? 'close' : 'release'}`, reasonRequired: forced,
        reasonLabel: forced ? 'Reason (required with force, recorded in the journal)' : 'Reason (optional, recorded in the journal)',
        body: reason => withReason(forced ? {session: ctx.session, force: true} : {session: ctx.session}, reason),
        done: () => hold.kind === 'intent' ? 'closed.' : 'released; its room is free for others.'};
    },
    decide(d, ctx) {
      const rq = ((inbox(ctx) || {}).open || []).find(x => x.id === d.req), spec = DECIDE[d.verb];
      if (!rq || !spec) return;
      return {title: `${spec[0]} request ${ctx.short(rq.id)}`, confirm: spec[0],
        desc: `${rq.kind} from ${ctx.holderText(rq.requester)}: "${rq.summary}". ${spec[1](rq)}`,
        path: `/api/requests/${encodeURIComponent(rq.id)}/${d.verb}`, reasonRequired: true,
        reasonLabel: 'Reason (required; the requester sees it)',
        body: reason => ({session: ctx.session, harness: 'human', reason}),
        done: data => `it is ${data.request ? data.request.state : 'decided'}.`};
    },
  },
  forms: {
    handover(el, ctx) {
      const role = roleOf(ctx);
      if (!role || role.state !== 'held') return {error: 'The role is not held, so there is nothing to hand over.'};
      const session = el.session.value.trim(), harness = el.harness.value, login = el.login.value.trim();
      if (!SESSION.test(session)) return {error: 'The receiving session is 1–128 letters, digits, _ . : or -, starting with a letter or digit.'};
      if (!HARNESSES.includes(harness)) return {error: `The harness is one of ${HARNESSES.join(', ')}.`};
      if (login && !LOGIN.test(login)) return {error: 'That is not a forge login.'};
      const h = role.holder || {};
      if (h.session === session && h.harness === harness && (login || (ctx.h.who && ctx.h.who.login) || h.login) === h.login) return {error: 'That session already holds the role.'};
      const to = login ? {harness, session, login} : {harness, session};
      const target = [login || 'your login', harness, session].join(' · ');
      return {title: 'Hand over the controller role', confirm: 'Hand over',
        desc: `Moves the role from ${ctx.holderText(h)} to ${target}. It must heartbeat within ${ctx.h.dur(role.timeout || 0)} or the role lapses.`,
        path: '/api/controller/handover', reasonLabel: 'Reason (optional, recorded in the journal)',
        body: reason => withReason({session: ctx.session, harness: 'human', to}, reason),
        done: () => { ctx.ui.ctlHandover = false; return `the role is now held by ${target}.`; }};
    },
    request(el, ctx) {
      const r = readReq(el, ctx), need = needOf(r);
      if (need.error) return {error: need.error};
      const purpose = r.purpose.trim();
      if (!purpose) return {error: 'Say what the host is for; the purpose is recorded in the ledger.'};
      const host = r.host || null;
      // One request_id per submit, so a retried POST of this spec replays rather than claiming twice.
      const body = {request_id: ctx.requestId(), holder: ctx.holder(), ttl: need.ttl, purpose, need: {memory_mib: need.memory_mib, cpus: need.cpus}};
      if (host) body.host = host;
      return {title: 'Request a host claim', confirm: 'Request claim',
        desc: `${ctx.mib(need.memory_mib)} and ${need.cpus} CPUs for ${ctx.h.dur(need.ttl)} on ${host || 'whichever host fits best'}: "${purpose}".`,
        path: '/api/claims', reasonLabel: 'Note (not sent; the purpose is what the ledger records)',
        body: () => body,
        done: data => { r.purpose = ''; r.gen++; return `granted on ${data.host}${data.left_memory_mib != null ? `, ${ctx.mib(data.left_memory_mib)} left there` : ''}.`; }};
    },
  },
  inputs: {
    request(el, ctx) { readReq(el, ctx); schedulePreview(ctx); },
  },
});
})();
