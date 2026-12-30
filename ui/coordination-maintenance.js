'use strict';
// The Coordination maintenance surface (registered with ui/coordination.js): declare a change intent with what it
// touches right now, and the rules for the open and waiting changes page-coordination.js shows.
// Words and rules follow cifleet/claims.py (declare_intent, conflicts, renew, end) and cifleet/controller.py (file,
// withdraw, the inbox's oldest-first admission). The API has no scheduled start: an intent is admitted at once when
// it conflicts with nothing, otherwise it waits in the controller inbox and is admitted once its conflicts end.
(() => {
const RESOURCE = /^(host|runner|firecracker|overflow|forge|pool):[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,99}$/;
const MIN_TTL = 60, MAX_TTL = 12 * 3600, MAX_LIFETIME = 72 * 3600, MAX_RESOURCES = 16, MAX_SUMMARY = 200;
const WAITS = [[600, '10 min'], [1800, '30 min'], [3600, '1 h'], [7200, '2 h'], [14400, '4 h'], [28800, '8 h'], [43200, '12 h']];

// -- reads --------------------------------------------------------------------------
const data = (ctx, key) => ctx.res(key).data;
const legacy = ctx => ctx.res('inbox').absent;
const briefHosts = ctx => (data(ctx, 'brief')?.hosts || []).filter(h => h && h.host);
const hostClaims = ctx => (data(ctx, 'brief')?.claims || []).filter(c => c && c.kind === 'host');
const activeIntents = ctx => data(ctx, 'brief')?.intents || data(ctx, 'intents')?.active || [];
// Waiting intent requests as the holds they will become (controller.waiting_locked), the request kept.
function waiting(ctx) {
  return (data(ctx, 'inbox')?.open || []).filter(r => r && r.kind === 'intent' && ['pending', 'queued'].includes(r.state))
    .map(r => {
      const intent = (r.detail && r.detail.intent) || {};
      return {id: r.id, kind: 'intent', waiting: true, request: r, resources: intent.resources || r.resources || [],
        disruptive: intent.disruptive !== false, holder: r.requester, expires_at: r.expires_at,
        summary: intent.summary || r.summary, ttl: intent.ttl};
    });
}
const runners = ctx => (ctx.h.snap && Array.isArray(ctx.h.snap.runners)) ? ctx.h.snap.runners : [];
// A runner is on a brief host when its alias is that host's alias.
const runnersOn = (ctx, host) => runners(ctx).filter(r => r.alias && r.alias === (host.alias || host.host));
const hostForRunner = (ctx, runner) => briefHosts(ctx).find(h => (h.alias || h.host) === runner.alias);
// The host names a list of resources reaches: host:X directly, runner:Y through its alias.
function hostsOf(ctx, resources) {
  const out = new Set();
  for (const r of resources || []) {
    const host = ctx.hostOf(r);
    if (host) out.add(host);
    else if (typeof r === 'string' && r.startsWith('runner:')) {
      const runner = runners(ctx).find(x => x.name === r.slice(7));
      const h = runner && hostForRunner(ctx, runner);
      if (h) out.add(h.host);
    }
  }
  return [...out];
}
const shares = (a, b) => { const s = new Set(a || []); return (b || []).some(x => s.has(x)); };
// claims.conflicts: a shared resource, and the change disruptive or the other hold a disruptive intent.
const conflicting = (holds, resources, disruptive) =>
  holds.filter(c => shares(c.resources, resources) && (disruptive || (c.kind === 'intent' && c.disruptive)));
const allHolds = ctx => [...hostClaims(ctx), ...activeIntents(ctx), ...waiting(ctx)];
const whoLogin = ctx => ctx.h.who && ctx.h.who.login;
const ownSession = (ctx, holder) => !!holder && holder.session === ctx.session && (!whoLogin(ctx) || holder.login === whoLogin(ctx));
const sameLogin = (ctx, holder) => !whoLogin(ctx) || !holder || holder.login === whoLogin(ctx);
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

// -- the declare draft ----------------------------------------------------------------
function draft(ctx) {
  if (!ctx.ui.mtDraft) {
    ctx.ui.mtDraft = {hosts: ctx.route.host ? briefHosts(ctx).filter(h => ctx.inScope(h.host)).map(h => h.host) : [],
      extra: '', start: 'clear', ttlMin: '60', wait: MAX_TTL, summary: '', disruptive: true};
  }
  return ctx.ui.mtDraft;
}
function readDraft(el, d) {
  const get = name => (el && (el[name] || (typeof el.namedItem === 'function' && el.namedItem(name)))) || null;
  const hosts = get('host');
  if (hosts) d.hosts = (hosts.tagName ? [hosts] : Array.from(hosts)).filter(x => x.checked).map(x => x.value);
  for (const [field, key] of [['extra', 'extra'], ['summary', 'summary'], ['ttl', 'ttlMin'], ['start', 'start']]) {
    const x = get(field);
    if (x) d[key] = String(x.value ?? '');
  }
  const wait = get('wait');
  if (wait && Number.isFinite(Number(wait.value))) d.wait = Number(wait.value);
  const disruptive = get('disruptive');
  if (disruptive) d.disruptive = !!disruptive.checked;
  return d;
}
function draftResources(d) {
  const extra = String(d.extra || '').split(/[\s,]+/).filter(Boolean);
  const all = [...(d.hosts || []).map(h => `host:${h}`), ...extra];
  return {resources: [...new Set(all)], invalid: extra.filter(x => !RESOURCE.test(x))};
}

// What a change on these resources touches right now, from the brief, the inbox and the fleet snapshot.
function impact(ctx, resources, disruptive) {
  const queued = waiting(ctx);
  const blockers = conflicting(allHolds(ctx), resources, disruptive);
  const blocks = new Set(blockers.map(c => c.id));
  const named = resources.map(ctx.hostOf).filter(Boolean);
  const known = briefHosts(ctx);
  const hosts = named.map(name => known.find(h => h.host === name)).filter(Boolean);
  const unknown = named.filter(name => !known.some(h => h.host === name));
  const holds = [...hostClaims(ctx), ...activeIntents(ctx), ...queued].filter(c => shares(c.resources, resources))
    .map(c => ({...c, blocks: blocks.has(c.id)}));
  const snap = ctx.h.snap;
  const touched = new Set();
  for (const h of hosts) for (const r of runnersOn(ctx, h)) touched.add(r.name);
  for (const r of resources) if (r.startsWith('runner:')) touched.add(r.slice(7));
  const jobs = snap ? ((snap.jobs && snap.jobs.running) || []).filter(j => touched.has(j.runner)) : null;
  // A pool's hosts: each runner's brief host, else its alias (a cloud pool), else the runner itself.
  const hostKey = name => {
    const runner = runners(ctx).find(x => x.name === name);
    if (!runner) return name;
    const h = hostForRunner(ctx, runner);
    return h ? h.host : (runner.alias || runner.name);
  };
  const pools = snap ? (snap.pools || []).map(p => {
    const members = p.runners || [];
    const before = new Set(members.map(hostKey));
    const after = new Set(members.filter(name => !touched.has(name)).map(hostKey));
    return {name: p.name, before: [...before], after: [...after]};
  }).filter(p => p.after.length < p.before.length && p.after.length <= 1) : null;
  const active = blockers.filter(c => !c.waiting);
  const earliest = active.length ? Math.max(...active.map(c => Number(c.expires_at) || 0)) : null;
  return {blockers, active, holds, jobs, pools, earliest, ahead: blockers.filter(c => c.waiting), unknown, touched};
}

function holdLine(ctx, c) {
  const {esc} = ctx.h;
  const kind = c.waiting ? 'waiting intent' : c.kind === 'host' ? 'host claim' : c.disruptive ? 'disruptive intent' : 'intent';
  const what = c.purpose ?? c.summary ?? '';
  return `<span class="mono">${esc(kind)} ${esc(ctx.short(c.id))}</span> · ${esc(ctx.holderText(c.holder))}${what ? ` · ${esc(what)}` : ''}`;
}

function preemptBtn(ctx, c) {
  const why = ctx.res('inbox').absent ? 'This collector has no controller inbox (/api/requests)'
    : ownSession(ctx, c.holder) ? 'This console session holds it: close or release it instead' : '';
  return ctx.btn('mt-preempt', 'Ask controller to preempt', {claim: c.id}, 'sm', why);
}

function impactHtml(ctx) {
  const {esc} = ctx.h;
  const head = '<h3 class="eyebrow">What this touches right now</h3>';
  const d = draft(ctx);
  const {resources, invalid} = draftResources(d);
  if (!data(ctx, 'brief')) return head + (ctx.source('brief', 'Coordination brief') || '<p class="dim small">The brief is not loaded.</p>');
  if (!resources.length) return `${head}<div class="empty">Pick a host or name a resource to see what this change touches.</div>`;
  const im = impact(ctx, resources.filter(r => RESOURCE.test(r)), d.disruptive);
  const out = [head];
  if (invalid.length) out.push(`<p class="warnbox">Not a resource: <span class="mono">${esc(invalid.join(', '))}</span>. A resource is <span class="mono">type:name</span>, type one of host, runner, pool, firecracker, overflow, forge.</p>`);
  if (im.unknown.length) out.push(`<p class="warnbox">The brief knows no host <span class="mono">${esc(im.unknown.join(', '))}</span>.</p>`);
  const inbox = ctx.res('inbox');
  const inboxNote = inbox.error && !inbox.data ? `<p class="dim small">Waiting intents unknown: ${esc(inbox.error)}.</p>` : '';
  const rows = im.holds.map(c => `<li data-key="mt-im-${esc(c.id)}">${holdLine(ctx, c)} · <span class="dim">${c.waiting ? `gives up ${esc(ctx.left(c.expires_at))}` : `expires ${esc(ctx.h.fmtClock(c.expires_at))} (${esc(ctx.left(c.expires_at))})`}</span>
      ${c.blocks ? '<span class="badge amber">Blocks start</span>' : '<span class="badge">Does not block</span>'}${c.blocks && !c.waiting ? ` ${preemptBtn(ctx, c)}` : ''}</li>`).join('');
  out.push(`<div class="mt-im-block"><strong class="small">Claims and intents</strong>${rows ? `<ul class="mt-list">${rows}</ul>` : '<p class="dim small">No claim or intent holds these resources.</p>'}${inboxNote}</div>`);
  if (im.jobs === null) out.push('<div class="mt-im-block"><strong class="small">Running CI jobs</strong><p class="dim small">The fleet snapshot is not loaded, so running jobs are unknown.</p></div>');
  else {
    const jobs = im.jobs.map(j => `<li data-key="mt-job-${esc(j.task_id ?? j.job_id)}"><span class="mono">${esc(j.runner)}</span> · ${/^\d+$/.test(String(j.task_id)) ? `<a href="#jobs/task/${esc(j.task_id)}">${esc(j.name)}</a>` : esc(j.name)} · <span class="dim">${esc(j.repo || '')} · running ${esc(ctx.h.dur(j.elapsed, j.elapsed_exact))}</span></li>`).join('');
    out.push(`<div class="mt-im-block"><strong class="small">Running CI jobs on these runners <span class="dim">· ${esc(plural(im.touched.size, 'runner'))}</span></strong>${jobs ? `<ul class="mt-list">${jobs}</ul><p class="dim small">A change intent does not stop jobs; drain the runners first if the change needs them idle.</p>` : '<p class="dim small">No CI job is running on them.</p>'}</div>`);
    const pools = im.pools.map(p => `<li data-key="mt-pool-${esc(p.name)}"><span class="mono">${esc(p.name)}</span> · ${esc(plural(p.before.length, 'host'))} → ${p.after.length ? `only <span class="mono">${esc(p.after[0])}</span>` : '<strong>none</strong>'}</li>`).join('');
    out.push(`<div class="mt-im-block"><strong class="small">Label pools left with one host or none</strong>${pools ? `<ul class="mt-list">${pools}</ul>` : '<p class="dim small">No label pool is left with fewer than two hosts.</p>'}</div>`);
  }
  let start;
  if (!im.blockers.length) start = '<strong>Now</strong> · nothing conflicts, so it is admitted at once.';
  else {
    const parts = [];
    if (im.earliest) parts.push(`<strong>${esc(ctx.h.fmtClock(im.earliest))}</strong> (${esc(ctx.left(im.earliest))}) if no one renews: the latest expiry among ${esc(plural(im.active.length, 'conflicting hold'))}`);
    if (im.ahead.length) parts.push(`behind ${esc(plural(im.ahead.length, 'earlier waiting intent'))}, admitted first and then running up to its own duration`);
    start = `${parts.join('; ')}. The collector admits it on its next poll after that.`;
  }
  out.push(`<div class="mt-im-block mt-clear"><strong class="small">Earliest clear start</strong><p class="small">${start}</p></div>`);
  return out.join('');
}

const submitLabel = (d, old) => old ? 'Declare (only when nothing conflicts)' : d.start === 'now' ? 'Declare now' : 'Declare, start when clear';
const startHint = (d, old) => old ? '' : d.start === 'now'
  ? 'Declared now, it is admitted at once; if a conflict appears first, it waits only 1 min in the inbox and then lapses.'
  : 'Preempting a conflicting hold is a separate request to the controller, one per hold, in the panel.';

function declareSection(ctx) {
  const {esc} = ctx.h;
  const d = draft(ctx), old = legacy(ctx);
  const hosts = briefHosts(ctx);
  const boxes = hosts.length ? hosts.map(h => `<label class="mt-check" data-key="mt-host-${esc(h.host)}"><input type="checkbox" name="host" value="${esc(h.host)}"${d.hosts.includes(h.host) ? ' checked' : ''}><span class="mono">${esc(h.host)}</span>${h.alias && h.alias !== h.host ? `<span class="dim small">${esc(h.alias)}</span>` : ''}</label>`).join('')
    : `<span class="dim small">${data(ctx, 'brief') ? 'The brief lists no hosts.' : 'Hosts load with the brief.'}</span>`;
  const start = old ? 'now' : d.start;
  const waitOpts = WAITS.map(([v, l]) => `<option value="${v}"${Number(d.wait) === v ? ' selected' : ''}>${esc(l)}</option>`).join('');
  const legacyNote = old ? '<div class="flat-warn" role="status">This collector has no controller inbox, so it refuses a conflicting intent (409) instead of filing it: a change cannot wait to start when clear. Declare one only when nothing conflicts.</div>' : '';
  return `<section class="coord-section" aria-labelledby="mt-declare-h" data-key="mt-declare">
    <div class="sechead"><h2 id="mt-declare-h">Declare a change</h2><span class="dim small">${old ? 'There is no scheduled start: a change is admitted at once when nothing conflicts, and refused when something does.' : 'There is no scheduled start: a change is admitted at once when nothing conflicts, otherwise it waits in the controller inbox and is admitted, oldest first, once its conflicts end.'}</span></div>
    ${ctx.source('brief', 'Coordination brief')}${legacyNote}
    <div class="mt-declare">
      <form class="card mt-form" data-coord-form="mt-declare" aria-label="Declare a change">
        <fieldset class="mt-field"><legend class="eyebrow">Resources</legend>
          <div class="mt-checks">${boxes}</div>
          <label class="small mt-text">Other resources <span class="dim">(runner:, pool:, firecracker:, overflow:, forge:, comma separated)</span>
            <input type="text" name="extra" value="${esc(d.extra)}" placeholder="runner:g-02, pool:ci-heavy" autocomplete="off" spellcheck="false"></label>
        </fieldset>
        <div class="coord-form">
          <label class="small">Start<select name="start">
            <option value="clear"${start === 'clear' ? ' selected' : ''}${old ? ' disabled' : ''}>When clear (wait in the inbox)</option>
            <option value="now"${start === 'now' ? ' selected' : ''}>Now, only if nothing conflicts</option></select></label>
          <label class="small">Give up if not clear within<select name="wait"${start === 'now' ? ' disabled' : ''}>${waitOpts}</select></label>
          <label class="small">Duration, minutes (1–720)<input type="number" name="ttl" min="1" max="720" step="1" value="${esc(d.ttlMin)}" required></label>
          <label class="small mt-inline"><input type="checkbox" name="disruptive"${d.disruptive ? ' checked' : ''}><span>Disruptive <span class="dim">(conflicts with every hold on these resources)</span></span></label>
        </div>
        <label class="small mt-text">Summary<input type="text" name="summary" maxlength="${MAX_SUMMARY}" value="${esc(d.summary)}" placeholder="kernel update and reboot" autocomplete="off" required></label>
        ${ctx.formError('mt-declare')}
        <div class="btnrow"><button type="submit" class="btn primary">${esc(submitLabel(d, old))}</button>
          <span class="dim small mt-hint">${esc(startHint(d, old))}</span></div>
      </form>
      <aside class="card mt-impact" data-key="mt-impact" aria-live="polite" aria-label="What this touches right now">${impactHtml(ctx)}</aside>
    </div></section>`;
}

function extendWhy(ctx, intent, ttl) {
  if (!ownSession(ctx, intent.holder)) return `Held by ${ctx.holderText(intent.holder)}; only that session can renew it`;
  const until = ctx.now + ttl;
  if (intent.capped && until > intent.capped.until) return `${intent.capped.by} shortened it to end by ${ctx.h.fmtStamp(intent.capped.until)}; it cannot be renewed past that`;
  if (until - intent.created_at > MAX_LIFETIME) return 'A hold lives at most 72 h; close it and declare a new one';
  return '';
}
const closeWhy = (ctx, intent) => sameLogin(ctx, intent.holder) ? ''
  : `Held by another forge login (${intent.holder.login}); only that login can close it`;
const withdrawWhy = (ctx, holder) => ownSession(ctx, holder) ? '' : `Only its requester (${ctx.holderText(holder)}) can withdraw it`;

function closeSpec(ctx, c, title) {
  const own = ownSession(ctx, c.holder);
  return {
    title, confirm: 'Close',
    desc: `Closes intent ${ctx.short(c.id)} (“${c.purpose ?? ''}”) on ${(c.resources || []).join(', ')}, held by ${ctx.holderText(c.holder)}.${own ? '' : ' Another session holds it, so this is a forced close and needs a reason.'}`,
    reasonRequired: !own, reasonLabel: own ? 'Reason (optional, recorded on the intent)' : 'Reason (required for a forced close, recorded on the intent)',
    path: `/api/intents/${c.id}/close`,
    body: reason => ({session: ctx.session, ...(reason ? {reason} : {}), ...(own ? {} : {force: true})}),
    done: () => `intent ${ctx.short(c.id)} closed.`,
  };
}

// One declare: the request ID is fixed when the spec is made, so a retried confirm replays rather than duplicates.
function declareSpec(ctx, {resources, ttl, summary, disruptive, wait, title, desc, reasonLabel, reasonRequired, toSummary}) {
  const requestId = ctx.requestId(), holder = ctx.holder(), old = legacy(ctx);
  return {
    title, desc, confirm: 'Declare', reasonRequired: !!reasonRequired,
    reasonLabel: reasonLabel || 'Note (not sent: the intent records its summary)',
    path: '/api/intents',
    body: reason => ({request_id: requestId, holder, ttl, summary: toSummary ? toSummary(reason) : summary, resources, disruptive,
      ...(old ? {} : {wait})}),
    done: d => d && d.claim ? `intent ${ctx.short(d.claim.id)} admitted; in progress until ${ctx.h.fmtClock(d.claim.expires_at)}.` : 'Declared.',
  };
}

window.CIFleetCoordination.register('maintenance', {
  reads: ['brief', 'inbox', 'intents', 'grants', 'activity'],
  parts: {declareSection, waiting, activeIntents, hostsOf, closeSpec, extendWhy, closeWhy, withdrawWhy, ownSession},
  inputs: {
    'mt-declare'(elements, ctx, form) {
      readDraft(elements, draft(ctx));
      // The shell re-renders after this, from the draft.
    },
  },
  forms: {
    'mt-declare'(elements, ctx) {
      const d = readDraft(elements, draft(ctx));
      const {resources, invalid} = draftResources(d);
      if (!resources.length) return {error: 'Pick at least one host or name a resource.'};
      if (invalid.length) return {error: `Not a resource: ${invalid.join(', ')}. A resource is type:name, type one of host, runner, pool, firecracker, overflow, forge.`};
      if (resources.length > MAX_RESOURCES) return {error: `An intent names at most ${MAX_RESOURCES} resources.`};
      const minutes = Number(d.ttlMin);
      if (!Number.isInteger(minutes) || minutes < 1 || minutes > 720) return {error: 'Duration is a whole number of minutes, 1 to 720 (12 h).'};
      const summary = String(d.summary || '').trim();
      if (!summary || summary.length > MAX_SUMMARY) return {error: `Summary is 1 to ${MAX_SUMMARY} characters: what you are changing.`};
      const old = legacy(ctx), now = old || d.start === 'now';
      const im = impact(ctx, resources, d.disruptive);
      if (now && im.blockers.length) {
        const names = im.blockers.map(c => `${c.waiting ? 'waiting intent' : c.kind === 'host' ? 'host claim' : 'intent'} ${ctx.short(c.id)}`).join(', ');
        return {error: `It conflicts with ${names}. ${old ? 'This collector would refuse it; wait for those to end' : 'Start it when clear to wait in the inbox'}, or ask the controller to preempt.`};
      }
      const ttl = minutes * 60;
      const wait = now ? MIN_TTL : Math.min(MAX_TTL, Math.max(MIN_TTL, Number(d.wait) || MAX_TTL));
      const startText = !im.blockers.length ? 'Nothing conflicts now, so it is admitted at once.'
        : `It conflicts with ${plural(im.blockers.length, 'hold')}, so it waits in the controller inbox and is admitted once they end${im.earliest ? ` (earliest ${ctx.h.fmtClock(im.earliest)} if no one renews)` : ''}; it gives up after ${ctx.h.dur(wait)}.`;
      return declareSpec(ctx, {resources, ttl, summary, disruptive: d.disruptive, wait, title: 'Declare a change',
        desc: `“${summary}” on ${resources.join(', ')}, ${d.disruptive ? 'disruptive' : 'not disruptive'}, for ${ctx.h.dur(ttl)} from when it is admitted. ${startText}`});
    },
  },
  actions: {
    'mt-preempt'(ds, ctx) {
      const c = [...hostClaims(ctx), ...activeIntents(ctx)].find(x => x.id === ds.claim);
      if (!c || legacy(ctx) || ownSession(ctx, c.holder)) return;
      const d = draft(ctx);
      const base = String(d.summary || '').trim() || `a change on ${draftResources(d).resources.join(', ')}`;
      const requestId = ctx.requestId(), holder = ctx.holder();
      const wait = Math.min(MAX_TTL, Math.max(MIN_TTL, Number(d.wait) || MAX_TTL));
      const what = c.kind === 'host' ? 'host claim' : 'intent';
      return {title: `Ask controller to preempt ${what} ${ctx.short(c.id)}`, confirm: 'File request', path: '/api/requests',
        desc: `Files a preemption request for ${what} ${ctx.short(c.id)} (“${c.purpose ?? ''}”) held by ${ctx.holderText(c.holder)}, ending ${ctx.h.fmtClock(c.expires_at)}. The controller or a person decides; nothing ends until then. Undecided, the request expires in ${ctx.h.dur(wait)}.`,
        reasonLabel: 'Why (optional, added to the request’s summary)',
        body: reason => ({request_id: requestId, holder, kind: 'preempt', claim: c.id,
          summary: (`Preempt for: ${base}${reason ? ` · ${reason}` : ''}`).slice(0, 500), ttl: wait}),
        done: r => `preemption request ${ctx.short(r?.request?.id)} filed; the controller decides.`};
    },
  },
});
})();
