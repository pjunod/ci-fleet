'use strict';
/* Settings destination (docs/web/DESIGN.md; renderings S11,S11b in docs/web/renderings/png; styles in page-<dest>.css).
 *
 * Page-module contract (see app.js renderRoute):
 *   window.CIFleetPages.settings = {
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
 * Settings is configuration edited deliberately and reviewed as a diff: Recovery policy (the supervisor),
 * Lane (window.CIFleetLane.console.settings), Access (enforcement mode,
 * readiness, per-host mode), Catalog (job definitions and images), Storage (artifact storage). Sources and
 * Appearance are the shell's own pages (app.js shellPage), shown inside the same sub-nav. Every change goes
 * through the review sheet (h.sheet). */
(() => {
const list = v => Array.isArray(v) ? v : [];
const n = v => Number.isFinite(Number(v)) && v !== null && v !== '' ? Number(v) : null;
const plural = (k, word, many = word + 's') => `${k} ${k === 1 ? word : many}`;
const HM = new Intl.DateTimeFormat([], {hourCycle: 'h23', hour: '2-digit', minute: '2-digit'});
const hm = ts => n(ts) === null ? '—' : HM.format(new Date(ts * 1000));
const DAY = new Intl.DateTimeFormat([], {day: 'numeric', month: 'short'});
const day = ts => n(ts) === null ? '—' : DAY.format(new Date(ts * 1000));
const lib = () => window.CIFleetPages.coordination.lib;
const G = {ok: '<span class="g g-blue" aria-hidden="true">✓</span>', ring: '<span class="g g-blue" aria-hidden="true">○</span>',
  warn: '<span class="g g-orange" aria-hidden="true">△</span>', need: '<span class="g g-orange" aria-hidden="true">◆</span>',
  dash: '<span class="g g-grey" aria-hidden="true">–</span>', unk: '<span class="g g-grey" aria-hidden="true">?</span>'};
const chip = (esc, text, tone = '') => `<span class="chip${tone ? ' ' + tone : ''}">${esc(text)}</span>`;
const sec = (title, right, body, cls = '') => `<section class="st-sec ${cls}"><div class="st-sechead"><h2 class="lbl">${title}</h2>${right ? `<span class="st-right">${right}</span>` : ''}</div>${body}</section>`;
const dl = rows => `<dl class="st-facts">${rows.filter(Boolean).map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('')}</dl>`;
const signed = h => `${h.state.who ? h.state.who.login + ' · ' : ''}human · ${h.coordination.state.session}`;
// The collector's clock, not the browser's: the snapshot says when it was generated.
const nowOf = h => n(h.snap()?.generated) ?? Date.now() / 1000;
const ago = (h, ts, now = nowOf(h)) => n(ts) === null ? '—' : `${h.dur(Math.max(0, now - ts))} ago`;

/* ------------------------------------------------------------------ layout */
function layout(route, h, body) {
  const {esc} = h, S = window.CIFleetShell;
  const items = S.DEST.settings.subs.map(([id, label]) => `<a href="${esc(S.href('settings', id))}"${id === route.sub ? ' aria-current="page"' : ''}>${esc(label)}</a>`).join('');
  return `<div class="st-layout"><nav class="st-nav" aria-label="Settings"><h2 class="lbl">Settings</h2>${items}</nav><div class="st-body">${body}</div></div>`;
}
const head = (title, chips, line, actions = '') => `<header class="st-head"><div class="st-title"><h1>${title}${chips ? ` ${chips}` : ''}</h1>${line ? `<p class="page-line">${line}</p>` : ''}</div>${actions ? `<div class="st-actions">${actions}</div>` : ''}</header>`;

/* ------------------------------------------------------------------ Recovery policy */
const MODE = {observe: ['Observe only', 'the supervisor records what it would do; nothing starts on its own'],
  manual: ['Paused', 'automatic starts are paused; a person can still start a covered runner with a guarded start'],
  guarded: ['Guarded', 'the supervisor starts a stopped, qualified runner on its own, within the limits below']};
const modeWord = m => (MODE[m] || [m])[0];
function guardedRunners(h, d) {
  try { return window.CIFleetRecovery.runners(d, h.capacity.state.inventory, h.snap(), {now: nowOf(h), inventoryNote: h.capacity.state.inventoryError}); }
  catch { return []; }
}
function checkRow(esc, [title, ok, why]) {
  return `<li>${ok === true ? G.ok : ok === false ? G.warn : G.unk} <span>${esc(title)}</span>${ok !== true && why ? `<div class="st-note">${esc(why)}</div>` : ''}</li>`;
}
function diffText(S, before, after, names) {
  const v = S.diff(before, after, names);
  return [...v.lines.map(([k, t]) => `${k.startsWith('+') ? '+' : k.startsWith('−') ? '-' : '~'} ${k.replace(/^[+−~]\s*/, '').toLowerCase().padEnd(9)} ${t}`),
    ...(v.unchanged.length ? [`  unchanged ${v.unchanged.join(' · ')}`] : [])].join('\n') || '  no mode, runner or limit change';
}
function recoveryView(route, h) {
  const {esc} = h, S = window.CIFleetSupervisor, st = h.supervisor.state, d = st.data;
  const notices = `${st.error ? `<p class="st-warn" role="status">${G.warn} ${esc(st.error)}</p>` : ''}${st.message ? `<p class="st-note" role="status">${esc(st.message)}</p>` : ''}${st.pending ? `<p class="st-warn">${G.warn} An earlier ${esc(st.pending.kind)} request is unresolved (expected generation ${esc(st.pending.body.expected_generation)}). This console will not retry it. <button type="button" class="btn sm" data-act="supervisor-read">Read current policy</button></p>` : ''}`;
  if (!d) return head('Recovery policy', '', '') + notices + `<p class="st-note">${st.error ? 'Policy metadata unavailable.' : 'Loading the recovery policy…'}</p>`;
  const now = nowOf(h), p = d.policy, names = S.names(d), locked = !!(st.pending || st.submitting);
  const covered = list(p.resources).map(r => S.nameOf(names, r.resource_id));
  const guarded = p.mode === 'guarded';
  const changed = d.changed_at ? `changed ${esc(ago(h, d.changed_at, now))} by ${esc(d.actor)}` : `set by ${esc(d.actor)}`;
  const actions = `<button type="button" class="btn primary" data-act="st-policy-edit"${locked ? ' disabled' : ''}>${h.coordination.state.ui.stPolicyEdit ? 'Close' : 'Change mode'}</button>`
    + `<button type="button" class="btn" data-act="st-policy-pause"${locked || !guarded ? ` disabled title="${esc(guarded ? 'An earlier request is unresolved.' : `Nothing starts automatically in ${modeWord(p.mode).toLowerCase()} mode.`)}"` : ''}>Pause all automatic recovery</button>`;
  const top = head('Recovery policy', chip(esc, modeWord(p.mode), guarded ? '' : 'b'), `policy v${esc(d.generation)} · ${changed}`, actions);
  // safety hold and its readiness
  const ctx = {summary: h.ops.state.summary.data, summaryAt: h.ops.state.summary.receivedAt, runners: guardedRunners(h, d)};
  const ready = S.readiness(ctx, d, now);
  const perRunner = d.resources.map(r => {
    const items = S.runnerReadiness(r, ctx.runners.find(v => v.id === r.resource_id), ctx.summary, now);
    const fails = items.filter(i => i[1] === false).length, unknown = items.filter(i => i[1] === null).length;
    return `<details class="st-ready"><summary>${fails ? G.warn : unknown ? G.unk : G.ok} ${esc(r.name)} — ${fails ? `${plural(fails, 'condition')} not met` : unknown ? `${unknown} not verifiable here` : 'all conditions met'}</summary><ul class="st-checks">${items.map(i => checkRow(esc, i)).join('')}</ul></details>`;
  }).join('');
  const hold = d.global_hold
    ? `<p class="st-lead">${G.need} <strong>Held</strong> since ${esc(h.fmtStamp(d.global_hold.opened_at))}: ${esc(S.holdText(d.global_hold))}. Clear it once these are true:</p>`
    : `<p class="st-lead">${G.ring} <strong>Clear.</strong> No safety hold on the fleet. Readiness:</p>`;
  const holdBody = `${hold}<ul class="st-checks">${ready.map(i => checkRow(esc, i)).join('')}</ul>${perRunner}
    ${d.global_hold ? `<button type="button" class="btn" data-act="st-reset" data-version="${esc(d.global_hold_version)}"${locked ? ' disabled' : ''}>Clear safety hold</button>` : ''}
    <p class="st-note">The hold stops all automatic recovery whenever the supervisor can't trust its own view, and never clears itself. Clearing keeps every counter, cooldown and pause.</p>`;
  const breakers = d.resources.filter(r => r.breaker);
  const breakerBody = breakers.length ? `<ul class="st-checks">${breakers.map(r => `<li>${G.need} <a class="echip mono" href="#fleet/runner/${esc(r.resource_id)}">${esc(r.name)}</a> ${esc(String(r.breaker.reason || '').replace(/_/g, ' '))} <button type="button" class="btn sm" data-act="st-reset" data-resource="${esc(r.resource_id)}" data-version="${esc(r.version)}"${locked ? ' disabled' : ''}>Reset breaker</button></li>`).join('')}</ul>`
    : `<p class="st-lead">${G.dash} None. A breaker shows as a runner chip with <strong>Reset breaker</strong>.</p>`;
  // success measures: only what the collector measures
  let single = null;
  try { single = window.CIFleetCapacity.singleHostLanes(h.snap(), window.CIFleetCapacity.hostNames(h.snap(), h.capacity.state.inventory, d)); } catch { /* not computable */ }
  const measure = (k, v, href) => `<tr><td>${k}</td><td class="r mono">${href && v !== '—' ? `<a href="${href}">${esc(v)}</a>` : esc(v)}</td></tr>`;
  const measures = `<table class="st-tbl st-measures"><tbody>${measure('Pools that hang on one host', n(single) === null ? '—' : String(single), '#capacity/planner')}
    ${measure('Time from stopped to working again', '—')}${measure('Avoidable queued minutes', '—')}${measure('Hours spent held', '—')}</tbody></table>
    <p class="st-note">Only the single-host pool count is computed today; the others are not yet measured by the collector.</p>`;
  // scope: the rules the policy encodes
  const scopeMode = guarded ? 'Automatic' : p.mode === 'manual' ? 'Paused' : 'Observe';
  const limits = `${p.recovery_attempts_per_resource_hour ?? '—'} start per hour each · ${h.dur(p.cooldown_seconds || 0)} cooldown · ${p.max_inflight_global ?? '—'} at a time, ${p.max_inflight_per_host ?? '—'} per host`;
  const enrolled = d.resources.map(r => r.name);
  const rule = (title, applies, mode, tone, runners) => `<tr><td>${title}</td><td>${applies}</td><td>${chip(esc, mode, tone)}</td><td class="mono">${runners}</td></tr>`;
  const scope = `<table class="st-tbl"><thead><tr><th>Rule</th><th>Applies to</th><th>Mode</th><th>Runners in scope</th></tr></thead><tbody>
    ${rule(`Start a stopped, qualified ${list(p.allowed_actions).includes('start_service') ? 'VM or failed service' : 'VM'}`, `${enrolled.length ? `${plural(enrolled.length, 'enrolled runner')}` : 'no runner enrolled'}<div class="st-note">${esc(limits)}</div>`, scopeMode, guarded ? '' : 'b', covered.length ? esc(covered.join(', ')) : '–')}
    ${rule('Online but not picking up work', 'every runner · collects evidence, never restarts', 'Diagnose', 'v', '–')}
    ${rule('Adding a runner or changing limits', 'this policy · needs a current qualification and a review', 'Review plan', 'v', '–')}
    ${rule('Maintenance, pauses and running jobs', 'every runner · your pauses win, jobs finish, Firecracker guests are never restarted', 'Protected', 'g', '–')}</tbody></table>`;
  const scopeRight = `4 rules · ${esc(modeWord(p.mode).toLowerCase())}, so ${guarded ? covered.length : 0} runner${(guarded ? covered.length : 0) === 1 ? ' is' : 's are'} recovery-covered`;
  // last change and stored policy
  const c = st.change, cd = c?.data;
  const last = cd ? `<p class="st-note">Reason: ${esc(d.reason)}</p><pre class="st-pre">${esc(diffText(S, cd.before?.policy, cd.after?.policy, names))}</pre>`
    : c?.error ? `<p class="st-warn">${G.warn} The recorded change could not be read: ${esc(c.error)}</p>`
    : `<p class="st-note">The current policy is the ${esc(d.reason || 'initial reviewed configuration')}; no change is recorded.</p>`;
  const json = JSON.stringify({hash: d.hash, policy: p}, null, 2);
  const editor = h.coordination.state.ui.stPolicyEdit ? policyEditor(h, d) : '';
  return `${top}${notices}${d.error ? `<p class="st-warn">${G.warn} Decision loop unhealthy: ${esc(d.error)}. Automatic starts are held.</p>` : ''}${editor}
    <div class="st-cols">${sec('Safety hold', '', holdBody)}<div>${sec('Open breakers', '', breakerBody)}${sec('Success measures', '', measures)}</div></div>
    ${sec('Scope', scopeRight, scope)}
    ${sec('Last change', cd ? `v${esc(cd.generation - 1)} to v${esc(cd.generation)} · ${esc(ago(h, d.changed_at, now))} · ${esc(d.actor)}` : '', last)}
    ${sec('Stored policy', '', `<details class="st-json"><summary>Show JSON <span class="mono">(policy v${esc(d.generation)}, ${(json.length / 1024).toFixed(1)} KB)</span></summary><pre class="st-pre">${esc(json)}</pre></details>`)}
    <p class="st-note">What the supervisor did is in the <a href="#journal">Journal</a> (source Recovery).</p>`;
}
function policyEditor(h, d) {
  const {esc} = h, p = d.policy, ui = h.coordination.state.ui;
  const mode = ui.stMode || p.mode;
  const rows = [...d.resources];
  for (const r of p.resources) if (!rows.some(v => v.resource_id === r.resource_id)) rows.push({...r, name: 'Unavailable reviewed binding', qualification: 'unknown'});
  return `<form class="st-editor" id="st-policy-form">
    <div class="seg st-fseg" role="radiogroup" aria-label="Mode">${['observe', 'manual', 'guarded'].map(m => `<label${m === mode ? ' aria-current="page"' : ''}><input type="radio" name="mode" value="${m}"${m === mode ? ' checked' : ''}>${esc(modeWord(m))}</label>`).join('')}</div>
    <p class="st-note">${esc(modeWord(mode))}: ${esc(MODE[mode][1])}.</p>
    <fieldset><legend class="lbl">Runners guarded recovery may start</legend>${rows.map(r => `<label class="st-check"><input type="checkbox" name="resource" value="${esc(r.resource_id)}"${p.resources.some(v => v.resource_id === r.resource_id) ? ' checked' : ''}> <span class="mono">${esc(r.name)}</span> <span class="st-note">${r.operation === 'start_service' ? 'service start' : 'VM start'} · ${esc(String(r.qualification || '').replace(/_/g, ' '))}${r.qualification_current === false ? ' · current evidence unqualified' : ''}</span></label>`).join('') || '<p class="st-note">No enrolled runner. Guarded mode cannot invent capacity or qualification.</p>'}</fieldset>
    <button type="submit" class="btn primary">Review change</button></form>`;
}
// A reviewed policy change: the diff is computed before a reason is typed; the reason arrives with the sheet.
function policySheet(h, mode, resources, title, desc) {
  const S = window.CIFleetSupervisor, sup = h.supervisor, d = sup.state.data, generation = d.generation;
  let after;
  try { after = S.proposed(d, mode, resources); } catch (e) { h.toast(e.message, 'err'); return; }
  const names = S.names(d), count = p => list(p.resources).length;
  h.sheet({title, desc: `${desc} Pauses, maintenance and running jobs are never touched.`, confirm: 'Record change',
    facts: [['Target', `recovery policy v${d.generation}`], ['Now', `${modeWord(d.policy.mode)} · ${plural(count(d.policy), 'runner')} covered`],
      ['After', `${modeWord(mode)} · ${plural(count(after), 'runner')} covered`], ['Path', `POST /api/supervisor/policy · the server rechecks generation ${d.generation} and every runner binding`], ['Signed as', signed(h)]],
    diff: diffText(S, d.policy, after, names), reasonRequired: true, reasonLabel: 'Reason · required, recorded in the Journal',
    note: 'You get a policy change ID and a Journal entry. The new version shows once the supervisor records it.',
    run: async (reason, token) => {
      try { sup.prepare(mode, resources, reason, generation); await sup.confirm(sup.review(), token); }
      catch (e) { return {ok: false, refused: !!e.stale, message: e.message}; }
      const s = sup.state, ok = !s.pending && !/^(Request refused|Submission unresolved)/.test(s.error || '');
      h.coordination.state.ui.stPolicyEdit = false;
      return {ok, message: ok ? s.message || 'recorded.' : s.error || 'unresolved; read the current policy.'};
    }});
}
function resetSheet(h, resourceId, version) {
  const sup = h.supervisor, d = sup.state.data, S = window.CIFleetSupervisor;
  const name = resourceId ? S.nameOf(S.names(d), resourceId) : null;
  h.sheet({title: name ? `Reset the recovery breaker on ${name}?` : 'Clear the safety hold?',
    desc: `${name ? `Lets the supervisor consider ${name} again.` : 'Lets automatic recovery run again fleet-wide.'} The server rechecks every readiness condition first; attempt budgets, cooldowns, protected uncertainty and owner maintenance are kept exactly as they are.`,
    confirm: name ? 'Reset breaker' : 'Clear safety hold',
    facts: [['Target', name ? `breaker · ${name}` : 'fleet safety hold'], ['Now', name ? String(d.resources.find(r => r.resource_id === resourceId)?.breaker?.reason || '').replace(/_/g, ' ') : S.holdText(d.global_hold)],
      ['After', name ? 'breaker closed' : 'clear'], ['Path', `POST /api/supervisor/reset · expected version ${version}`], ['Signed as', signed(h)]],
    reasonRequired: true, reasonLabel: 'Reason · required, recorded in the Journal', note: 'You get a Journal entry; counters are preserved.',
    run: async (reason, token) => {
      try { sup.prepareReset(resourceId || null, Number(version), reason); await sup.confirm(sup.review(), token); }
      catch (e) { return {ok: false, message: e.message}; }
      const s = sup.state, ok = !s.pending && !/^(Request refused|Submission unresolved)/.test(s.error || '');
      return {ok, message: ok ? s.message : s.error};
    }});
}

/* ------------------------------------------------------------------ Lane */
function laneView(route, h) {
  // The lane module owns its settings panel (preview, save via the review sheet).
  return head('Lane', '', 'How the heavy-test merge lane batches, trips and sizes itself. Its mode bar stays on <a href="#prs/lane">PRs › Lane</a>.') + window.CIFleetLane.console.settings(h);
}

/* ------------------------------------------------------------------ Access */
function accessView(route, h) {
  const {esc} = h, C = lib(), ctx = C.ctxFor(route, h), A = ctx.res('access'), access = A.data;
  const P = window.CIFleetCoordination.surface('access').parts;
  const top = head('Access', '', 'Governs SSH to fleet hosts. Hosts show their effective mode read-only; it is set here.');
  if (!access) return top + ctx.source('access', 'Brokered access');
  const fleet = access.fleet || {}, mode = fleet.mode, ui = ctx.ui, draft = P.FLEET_MODES.includes(ui.stFleetMode) ? ui.stFleetMode : mode;
  const set = fleet.set_by ? `fleet default · changed ${esc(ctx.ago(fleet.set_at))} by ${esc(fleet.set_by)}` : 'fleet default · never changed (starts Off)';
  const enforcement = `<div class="st-modebar"><div class="seg st-fseg" role="group" aria-label="Fleet access mode">${P.FLEET_MODES.map(m =>
    `<button type="button" data-act="st-fleet-mode" data-v="${m}"${m === draft ? ' aria-current="page"' : ''}>${esc(P.LABEL[m])}</button>`).join('')}</div>
    <span class="st-explain">${esc(P.LABEL[draft] || draft)} ${esc(P.EXPLAIN[draft] || '')}.</span>
    <button type="button" class="btn primary" data-act="st-fleet-review"${draft === mode ? ' disabled title="Pick a different mode to review a change."' : ''}>Review change</button></div>
    ${fleet.reason ? `<p class="st-note">Last reason: “${esc(fleet.reason)}”</p>` : ''}`;
  // readiness: advisory, never a gate
  const rows = list(access.hosts), reporting = rows.filter(r => r.agent === 'reporting'), silent = rows.filter(r => r.agent !== 'reporting');
  const ca = access.ca || {}, trusted = reporting.filter(r => r.ca_trusted === true);
  const verified = reporting.filter(r => r.break_glass === 'verified');
  const shared = reporting.filter(P.enforceReaches).reduce((s, r) => s + (Number(r.shared_key_sessions_24h) || 0), 0);
  const names = rs => rs.map(r => `<span class="mono">${esc(r.host)}</span>`).join(', ');
  const check = (ok, title, detail) => `<li>${ok === true ? G.ok : ok === false ? G.warn : G.unk}<span>${title}${detail ? ` <span class="st-note">${detail}</span>` : ''}</span>${chip(esc, 'Advisory', 'o')}</li>`;
  const readiness = `<ul class="st-checklist">
    ${check(silent.length ? false : true, 'Hosts reporting access', `${reporting.length} of ${rows.length}${silent.length ? ` · not reporting: ${names(silent)}` : ''}`)}
    ${check(!reporting.length ? null : trusted.length === reporting.length && (!ca.signing || ca.signing === 'available'), "Hosts trusting the coordinator's signing key", `${trusted.length} of ${reporting.length} reporting${ca.signing && ca.signing !== 'available' ? ` · cannot sign now: ${esc(ca.signing)}` : ''}`)}
    ${check(!reporting.length ? null : verified.length === reporting.length, 'Break-glass key verified', `${verified.length} of ${reporting.length} reporting`)}
    ${check(!reporting.length ? null : shared === 0, 'Sessions still on the shared deploy key', `${shared} in the last 24 h${silent.length ? `; unknown on ${silent.length} silent host${silent.length === 1 ? '' : 's'}` : ''}`)}</ul>
    <p class="st-note">${esc(access.collector_down || '')}</p>`;
  const who = `<table class="st-tbl"><thead><tr><th>Host</th><th>Shared-key sessions 24 h</th><th>From</th><th>Effective mode</th><th>Refused under Enforce</th></tr></thead><tbody>${rows.map(r => {
    const on = r.agent === 'reporting', srcs = list(r.shared_key_sources_24h);
    return `<tr><td class="mono"><a href="#fleet/host/${encodeURIComponent(r.host)}">${esc(r.host)}</a></td><td class="mono">${on ? esc(r.shared_key_sessions_24h) : `${G.warn} <span class="st-o">not reported</span>`}</td>
      <td class="mono">${on && srcs.length ? esc(srcs.join(', ')) : '–'}</td><td>${esc(P.LABEL[r.mode?.wanted] || r.mode?.wanted || '—')}</td>
      <td class="mono">${!on ? '<span class="dim">unknown</span>' : P.enforceReaches(r) ? `<span class="${Number(r.shared_key_sessions_24h) ? 'st-o' : ''}">${esc(r.shared_key_sessions_24h)}</span>` : `0 <span class="st-note">override ${esc(P.LABEL[r.mode.override] || r.mode.override)}</span>`}</td></tr>`;
  }).join('')}</tbody></table><p class="st-note">The collector reports source addresses per host, not which session each login came from. Move those sessions to <span class="mono">ci-fleet access grant --claim ID</span> before enforcing.</p>`;
  const perHost = `${ctx.formError('access-host')}<table class="st-tbl st-perhost"><thead><tr><th>Host</th><th>Setting</th><th>Effective</th><th>Applied on the host</th><th>Last change</th><th><span class="sr">Review</span></th></tr></thead><tbody>${rows.map(r => {
    const cur = P.currentOverride(access, r, r.host), ov = (access.overrides || {})[r.host];
    const dr = P.HOST_MODES.includes(ui[`access:draft:${r.host}`]) ? ui[`access:draft:${r.host}`] : cur;
    const applied = r.agent !== 'reporting' ? `${G.unk} <span class="st-note">${esc(list(r.problems)[0] || 'the agent does not report access')}</span>`
      : `${esc(P.LABEL[r.applied] || r.applied || '—')}${r.current === false ? ` ${G.warn} <span class="st-o">not yet at the latest change</span>` : ''}${r.held ? ` ${G.warn} <span class="st-o">held: ${esc(r.held)}</span>` : ''}${r.error ? ` ${G.warn} <span class="st-o">${esc(r.error)}</span>` : ''}`;
    return `<tr><td class="mono">${esc(r.host)}</td><td><form class="st-hostform" data-coord-form="access-host" id="st-acc-${esc(r.host)}"><input type="hidden" name="host" value="${esc(r.host)}"><select name="mode" aria-label="${esc(`Access mode for ${r.host}`)}">${P.HOST_MODES.map(m => `<option value="${m}"${m === dr ? ' selected' : ''}>${esc(P.LABEL[m])}</option>`).join('')}</select></form></td>
      <td>${esc(P.LABEL[r.mode?.wanted] || r.mode?.wanted || '—')}</td><td>${applied}</td><td class="mono">${ov && ov.set_at ? `${esc(day(ov.set_at))}, ${esc(ov.set_by || '—')}` : '–'}</td>
      <td class="r"><button type="submit" form="st-acc-${esc(r.host)}" class="btn sm"${dr === cur ? ' disabled title="Pick a different setting to review a change."' : ''}>Review</button></td></tr>`;
  }).join('')}</tbody></table>`;
  return `${top}${ctx.source('access', 'Brokered access')}
    ${sec('Enforcement mode', set, enforcement)}
    ${sec('Readiness checks', esc(access.advisory ? 'advisory: they never block a mode change' : ''), readiness)}
    ${sec('See who', 'shared-key sessions · last 24 h', who)}
    ${sec('Per-host mode', 'overrides the fleet default', perHost)}
    <p class="st-note">Every change opens the review sheet with the exact diff and is recorded in the <a href="#journal">Journal</a>. Grants are on <a href="#coordination/access">Coordination › Access</a>.</p>`;
}
function accessFacts(h, ctx, P, access, scope, mode) {
  const rows = list(access.hosts), fleet = access.fleet?.mode || 'off';
  if (scope === 'fleet') {
    const kept = Object.entries(access.overrides || {}).filter(([, v]) => v && v.override && v.override !== 'follow');
    const reach = rows.filter(r => (r.mode?.override || 'follow') === 'follow').map(r => r.host);
    return {facts: [['Target', 'fleet default access mode'], ['Now', P.LABEL[fleet] || fleet], ['After', `${P.LABEL[mode]} on ${reach.length ? reach.join(', ') : 'no host'} at their next report (about 5 s)${kept.length ? `; overrides kept: ${kept.map(([k, v]) => `${k} ${P.LABEL[v.override]}`).join(', ')}` : ''}`],
      ['Readiness', `advisory, never blocks: ${P.readinessSummary(access)}`]],
      diff: [`access mode · fleet default`, `- mode      ${P.LABEL[fleet] || fleet}`, `+ mode      ${P.LABEL[mode]}`, ...kept.map(([k, v]) => `  ${k.padEnd(9)} stays ${P.LABEL[v.override] || v.override} (override)`)].join('\n')};
  }
  const r = rows.find(x => x.host === scope), cur = P.currentOverride(access, r, scope);
  const before = P.effective(fleet, cur), after = P.effective(fleet, mode);
  return {facts: [['Target', `access mode on ${scope}`], ['Now', `${P.LABEL[cur]}${cur === 'follow' ? ` (${P.LABEL[fleet]})` : ''}`], ['After', `${P.LABEL[mode]}${mode === 'follow' ? ` (${P.LABEL[fleet]})` : ''}; effective ${P.LABEL[before]} → ${P.LABEL[after]}`]],
    diff: [`access mode · ${scope}`, `- setting   ${P.LABEL[cur]}`, `+ setting   ${P.LABEL[mode]}`, `  effective ${P.LABEL[before]} → ${P.LABEL[after]}`].join('\n')};
}

/* ------------------------------------------------------------------ Catalog */
function catalogView(route, h) {
  const {esc} = h, K = window.CIFleetCatalog, c = h.catalog.state, data = c.data;
  const active = route.tab === 'images' ? 'images' : 'jobs';
  const feedback = c.error ? `<p class="st-warn" role="alert">${G.warn} ${esc(c.error)}</p>` : c.info ? `<p class="st-note" role="status">${esc(c.info)}</p>` : '';
  if (!data) return head('Catalog', '', '', `<button type="button" class="btn" data-act="st-cat-refresh"${c.busy ? ' disabled' : ''}>Refresh</button>`) + (feedback || '<p class="st-note">Loading the catalog…</p>');
  const {jobs, images, editable, branch} = data;
  const entries = active === 'jobs' ? jobs : images;
  const repoSel = `<select id="catalog-repo" class="st-select" aria-label="Repository"${c.busy ? ' disabled' : ''}>${list(data.repos).map(r => `<option value="${esc(r)}"${r === data.repo ? ' selected' : ''}>${esc(r)}</option>`).join('')}</select>`;
  const tabs = `<nav class="seg" aria-label="Catalog">${[['jobs', 'Job definitions'], ['images', 'Images']].map(([t, l]) => `<a href="${esc(K.href(t))}"${t === active ? ' aria-current="page"' : ''}>${l}</a>`).join('')}</nav>`;
  const why = data.edit_address === false ? 'Edits are restricted to operator addresses.' : data.edit_transport === false ? 'Use the HTTPS console or a local SSH forward to edit.' : 'Editing needs a Forgejo sign-in with write access to this repository.';
  const buttons = `<button type="button" class="btn" data-act="st-cat-refresh"${c.busy ? ' disabled' : ''}>Refresh</button>`
    + `<button type="button" class="btn" data-act="st-cat-sync"${!editable || c.busy ? ` disabled title="${esc(why)}"` : ''}>Sync from Forgejo</button>`
    + `<button type="button" class="btn primary" data-act="st-cat-add"${!editable || c.busy ? ` disabled title="${esc(why)}"` : ''}>${active === 'jobs' ? 'Add job' : 'Add image'}</button>`;
  const src = data.source?.[branch] || {};
  const line = `${plural(Object.keys(jobs).length, 'job definition')} · ${plural(Object.keys(images).length, 'image')} · ${esc(branch)}${src.commit ? ` <span class="mono">${esc(src.commit.slice(0, 12))}</span>` : ''}${n(src.updated_at) !== null ? ` · synced from Forgejo <span class="mono">${esc(hm(src.updated_at))}</span>${src.actor ? ` by ${esc(src.actor)}` : ''}` : ''} · reference data that decides which runner and VM profile a job needs${editable ? '' : ` · <span class="st-o">${esc(why)}</span>`}`;
  const top = `<header class="st-head st-cathead"><div class="st-title"><div class="st-catrow"><h1>Catalog</h1>${repoSel}${tabs}</div><p class="page-line">${line}</p></div><div class="st-actions">${buttons}</div></header>`;
  // list
  const terms = c.search.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const items = Object.entries(entries).filter(([id, it]) => {
    const s = it.definition;
    if (active === 'jobs' && c.scope !== 'all') {
      const cur = s && !it.missing_from_source;
      if (c.scope === 'automatic' && !(cur && s.runner_labels?.length && ['automatic', 'called_automatically'].includes(s.trigger))) return false;
      if (c.scope === 'manual' && !(cur && ['manual', 'reusable'].includes(s.trigger))) return false;
    }
    const hay = [id, K.title(it, id), s?.workflow, s?.workflow_name, ...(s?.runner_labels || []), it.kind, it.architecture].join(' ').toLowerCase();
    return terms.every(t => hay.includes(t));
  }).sort(([a, l], [b, r]) => K.title(l, a).localeCompare(K.title(r, b)) || a.localeCompare(b));
  const key = route.key && Object.hasOwn(entries, route.key) ? route.key : items[0]?.[0] || '';
  const sel = key ? entries[key] : null;
  const basename = p => String(p || '').split('/').at(-1);
  const rail = items.map(([id, it]) => {
    const s = it.definition;
    const sub = active === 'jobs' ? [basename(s?.workflow || it.workflow), K.triggerLabels[s?.trigger] || 'catalog entry'].filter(Boolean).join(' · ')
      : [it.architecture, it.kind === 'vm-base' ? 'VM base' : 'toolchain', K.short(id)].filter(Boolean).join(' · ');
    return `<a class="st-pick" href="${esc(K.href(active, id))}"${id === key ? ' aria-current="true"' : ''}><strong class="mono">${esc(K.title(it, id))}</strong><small class="mono">${esc(sub)}</small></a>`;
  }).join('') || '<p class="st-note st-pad">No matching entries.</p>';
  const filters = `<input type="search" id="catalog-search" class="st-search" placeholder="Search ${active === 'jobs' ? 'job definitions' : 'images'}" value="${esc(c.search)}" autocomplete="off" data-key="catalog-search-${esc(data.repo)}-${active}">${active === 'jobs' ? `<select id="catalog-scope" class="st-select" aria-label="Show">${[['all', 'All definitions'], ['automatic', 'Automatic Forgejo jobs'], ['manual', 'Manual and reusable']].map(([v, l]) => `<option value="${v}"${c.scope === v ? ' selected' : ''}>${l}</option>`).join('')}</select>` : ''}`;
  const inspector = c.edit && editable ? catalogForm(h, active, c.editKey ? entries[c.editKey] : null, c.editKey, images)
    : sel ? (active === 'jobs' ? jobInspector(h, data, key, sel) : imageInspector(h, data, key, sel))
    : '<p class="st-note st-pad">No catalog entry selected.</p>';
  return `${top}${feedback}<div class="st-desk"><div class="st-rail"><div class="st-filters">${filters}</div><nav aria-label="Catalog entries">${rail}</nav></div><div class="st-inspector" data-key="st-insp-${esc([data.repo, active, key, c.edit].join('/'))}">${inspector}</div></div>`;
}
const fmtMem = v => v >= 1024 && v % 1024 === 0 ? `${(v / 1024).toLocaleString()} GiB` : `${Number(v).toLocaleString()} MiB`;
function gloss(profile) {
  const f = {vcpus: v => `vCPUs ${v}`, memory_mib: v => `Memory ${fmtMem(v)}`, swap_mib: v => `Swap ${fmtMem(v)}`, disk_gib: v => `Disk ${v} GiB`};
  const out = Object.keys(f).flatMap(k => profile?.[k] == null ? [] : [f[k](profile[k])]);
  return out.join(' · ') || 'Unspecified';
}
function limitsText(l) {
  if (!l || !Object.keys(l).length) return 'Unspecified';
  return [l.vcpus != null ? `${l.vcpus} CPU` : '', l.memory_mib != null ? `${fmtMem(l.memory_mib)} memory` : '', l.swap_mib != null ? `${fmtMem(l.swap_mib)} swap` : ''].filter(Boolean).join(' · ');
}
function jobInspector(h, data, key, job) {
  const {esc} = h, K = window.CIFleetCatalog, s = job.definition || {};
  const forge = h.repoUrl(data.repo);
  const file = s.workflow && forge && s.commit ? `<a class="mono" href="${esc(forge + '/src/commit/' + s.commit + '/' + s.workflow)}">${esc(s.workflow)}</a>` : `<span class="mono">${esc(s.workflow || job.workflow || '—')}</span>`;
  const obs = K.observed(data.jobs, data.repo, h.snap()).get(key);
  const run = obs && (obs.attempt.run_index || obs.attempt.run_id);
  const refs = new Map();
  for (const im of list(s.images)) { const id = im.digest || im.reference; const r = refs.get(id) || {digest: im.digest, refs: new Set(), origin: new Set()}; if (im.reference) r.refs.add(im.reference); r.origin.add('workflow'); refs.set(id, r); }
  for (const dg of list(job.image_digests)) { const r = refs.get(dg) || {digest: dg, refs: new Set(), origin: new Set()}; r.origin.add('assigned'); refs.set(dg, r); }
  const imgRows = [...refs].map(([id, r]) => {
    const im = r.digest && Object.hasOwn(data.images, r.digest) ? data.images[r.digest] : null;
    const label = im ? `<a class="mono" href="${esc(K.href('images', r.digest))}">${esc(im.name)}</a>` : `<span class="mono">${esc([...r.refs][0] || id)}</span>`;
    return `<tr><td>${label}<div class="st-note">${esc([...r.origin].join(' · '))}</div></td><td class="mono">${esc(r.digest ? r.digest.replace(/^sha256:/, 'sha256:').slice(0, 19) : '—')}</td><td class="mono">${esc(im?.created ? String(im.created).slice(0, 10) : '—')}</td></tr>`;
  }).join('');
  const edit = data.editable ? `<button type="button" class="btn" data-act="st-cat-edit" data-entry="${esc(key)}">Edit job</button><button type="button" class="btn danger" data-act="st-cat-remove" data-entry="${esc(key)}">Remove job</button>` : '';
  return `<div class="st-insp-head"><h2 class="mono">${esc(K.title(job, key))} ${chip(esc, data.repo)}</h2><div class="st-actions">${edit}</div></div>
    ${job.missing_from_source ? `<p class="st-warn">${G.warn} Removed from the synced workflow; its catalog edits are kept.</p>` : ''}
    ${dl([['Workflow', (s.workflow_name ? esc(s.workflow_name) + ' · ' : '') + file], ['Forgejo job ID', `<span class="mono">${esc(s.job_id || job.job_id || '—')}</span>`],
      ['Trigger', esc([K.triggerLabels[s.trigger] || 'Unclassified', ...list(s.events)].join(' · '))],
      obs && forge && Number.isInteger(run) ? ['Matching attempt', `<a href="${esc(forge + '/actions/runs/' + run)}">run #${esc(run)}</a> · ${esc(obs.attempt.status || obs.group)}`] : null,
      list(s.runner_labels).length ? ['Runner selector', `<span class="mono">${esc(s.runner_labels.join(', '))}</span>`] : null])}
    <h3 class="lbl st-subhead">Runner requirements</h3>
    ${dl([['Limits', `<span class="mono">${esc(limitsText(s.declared_limits))}</span>`], ['Timeout', esc(s.timeout_minutes ? `${s.timeout_minutes} min` : 'Unspecified')],
      s.uses ? ['Reusable workflow', `<span class="mono">${esc(s.uses)}</span>`] : null, ['Proposed VM profile', `<span class="mono">${esc(gloss(job.profile))}</span>`],
      ['Sizing evidence', esc(job.evidence || 'Unspecified')],
      list(s.variants).length ? ['Runner variants', s.variants.map(v => `<div class="mono">${esc(Object.entries(v.values).filter(([k]) => k !== 'runs_on').map(([k, x]) => `${k}=${x}`).join(', '))} <span class="st-note">${esc(v.runner_labels.join(', '))}</span></div>`).join('')] : null,
      s.matrix && !list(s.variants).length ? ['Matrix', `<pre class="st-pre">${esc(JSON.stringify(s.matrix, null, 2))}</pre>`] : null])}
    <div class="st-sechead st-subhead"><h3 class="lbl">Execution images</h3><span class="st-right">${plural(refs.size, 'image')}</span></div>
    ${imgRows ? `<table class="st-tbl"><thead><tr><th>Image</th><th>Digest</th><th>Built</th></tr></thead><tbody>${imgRows}</tbody></table>` : '<p class="st-note">No execution images recorded.</p>'}
    <p class="st-note">Edit job and Remove job open the review sheet with the exact catalog diff.</p>`;
}
function imageInspector(h, data, key, im) {
  const {esc} = h, K = window.CIFleetCatalog, c = h.catalog.state;
  const tools = [], pkgs = [];
  for (const l of String(im.inventory || '').split(/\r?\n/)) { if (!l.trim()) continue; const i = l.indexOf('\t'); if (i < 0) tools.push(l.trim()); else pkgs.push([l.slice(0, i).trim(), l.slice(i + 1).trim()]); }
  const q = (c.packageSearch?.get(key) || '').trim().toLowerCase(), hits = pkgs.filter(([a, b]) => `${a} ${b}`.toLowerCase().includes(q));
  const edit = data.editable ? `<button type="button" class="btn" data-act="st-cat-edit" data-entry="${esc(key)}">Edit image</button><button type="button" class="btn danger" data-act="st-cat-remove" data-entry="${esc(key)}"${list(im.jobs).length ? ' disabled title="Referenced by a job"' : ''}>Remove image</button>` : '';
  return `<div class="st-insp-head"><h2 class="mono">${esc(im.name)} ${chip(esc, im.kind === 'vm-base' ? 'VM base' : 'Toolchain')}</h2><div class="st-actions">${edit}</div></div>
    ${dl([['Digest', `<span class="mono">${esc(im.digest)}</span>`], ['Architecture', esc(im.architecture || 'Unspecified')], ['Size', `<span class="mono">${esc(K.mib(im.size_bytes))}</span>`],
      ['Built', esc(im.created || 'Unspecified')], ['Build source', esc(im.build_source || 'Unspecified')], ['SBOM', im.sbom ? `<a href="${esc(im.sbom)}" rel="noreferrer">Open SBOM</a>` : 'Unavailable'],
      ['Job definitions', list(im.jobs).map(j => `<a class="mono" href="${esc(K.href('jobs', j))}">${esc(K.title(data.jobs[j], j))}</a>`).join(', ') || 'None']])}
    <h3 class="lbl st-subhead">Installed tools and packages</h3>
    ${tools.length ? `<ul class="st-tools">${tools.map(t => `<li class="mono">${esc(t)}</li>`).join('')}</ul>` : ''}
    ${pkgs.length ? `<input type="search" class="st-search" data-catalog-packages="${esc(key)}" value="${esc(c.packageSearch?.get(key) || '')}" placeholder="Find one of ${pkgs.length} packages" autocomplete="off">
      ${hits.length ? `<table class="st-tbl"><thead><tr><th>Package</th><th>Version</th></tr></thead><tbody>${hits.slice(0, 200).map(([a, b]) => `<tr><td class="mono">${esc(a)}</td><td class="mono">${esc(b)}</td></tr>`).join('')}</tbody></table>${hits.length > 200 ? `<p class="st-note">${hits.length - 200} more; narrow the search.</p>` : ''}` : '<p class="st-note">No matching packages.</p>'}` : ''}
    ${!tools.length && !pkgs.length ? '<p class="st-note">Inventory unavailable.</p>' : ''}`;
}
function catalogForm(h, active, row, key, images) {
  const {esc} = h, K = window.CIFleetCatalog, r = row || {};
  const f = (name, label, value, attrs = '') => `<label><span class="lbl">${label}</span><input name="${name}" value="${esc(value ?? '')}" ${attrs}></label>`;
  const area = (name, label, value, max) => `<label class="st-wide"><span class="lbl">${label}</span><textarea name="${name}" maxlength="${max}" rows="4">${esc(value || '')}</textarea></label>`;
  if (active === 'jobs') return `<form class="st-catform" data-catalog-form="job"><h2>${row ? `Edit ${esc(K.title(row, key))}` : 'Add job'}</h2>
    ${f('workflow', 'Workflow path', r.definition?.workflow || r.workflow, `required maxlength="240"${row ? ' readonly' : ''}`)}${f('job_id', 'Forgejo job ID', r.definition?.job_id || r.job_id, `required maxlength="100"${row ? ' readonly' : ''}`)}
    ${f('name', 'Display name', r.name, 'maxlength="200"')}
    ${K.fields.map(([k, label, min, max]) => f(k, label, r.profile?.[k], `type="number" min="${min}" max="${max}"`)).join('')}
    <label class="st-wide"><span class="lbl">Assign images</span><select name="image" multiple size="4">${Object.entries(images).sort(([, a], [, b]) => a.name.localeCompare(b.name)).map(([id, im]) => `<option value="${esc(id)}"${list(r.image_digests).includes(id) ? ' selected' : ''}>${esc(im.name)} · ${esc(K.short(id))}</option>`).join('')}</select></label>
    ${area('evidence', 'Sizing evidence and qualification runs', r.evidence, 2000)}
    <div class="st-actions st-wide"><button type="button" class="btn" data-act="st-cat-cancel">Cancel</button><button class="btn primary">Review change</button></div></form>`;
  return `<form class="st-catform" data-catalog-form="image"><h2>${row ? `Edit ${esc(r.name)}` : 'Add image'}</h2>
    ${f('name', 'Image name', r.name, 'required maxlength="200"')}${f('digest', 'SHA-256 digest', r.digest, `required pattern="sha256:[a-f0-9]{64}"${row ? ' readonly' : ''}`)}
    <label><span class="lbl">Image type</span><select name="kind"><option value="toolchain">Toolchain</option><option value="vm-base"${r.kind === 'vm-base' ? ' selected' : ''}>VM base</option></select></label>
    ${f('architecture', 'Architecture', r.architecture, 'maxlength="80"')}${f('size_bytes', 'Size (bytes)', r.size_bytes, 'type="number" min="1" max="1125899906842624"')}${f('created', 'Built at', r.created, 'maxlength="64"')}
    ${f('build_source', 'Build source or revision', r.build_source, 'maxlength="500"')}${f('sbom', 'SBOM URL', r.sbom, 'type="url" maxlength="1000"')}
    ${area('inventory', 'Installed tools and packages', r.inventory, 32000)}
    <div class="st-actions st-wide"><button type="button" class="btn" data-act="st-cat-cancel">Cancel</button><button class="btn primary">Review change</button></div></form>`;
}
// The exact catalog change: each field before and after.
function catalogDiff(label, before, after) {
  const lines = [label];
  const show = v => v === undefined || v === null || v === '' ? '—' : Array.isArray(v) ? v.join(', ') || '—' : typeof v === 'object' ? JSON.stringify(v) : String(v);
  for (const [k, v] of Object.entries(after)) {
    const was = before ? before[k] : undefined;
    if (k === 'inventory' && typeof v === 'string') { if ((was || '') !== v) lines.push(`~ ${k.padEnd(13)} ${String(was || '').split('\n').filter(Boolean).length} → ${v.split('\n').filter(Boolean).length} lines`); continue; }
    if (show(was) === show(v)) continue;
    if (before) lines.push(`- ${k.padEnd(13)} ${show(was)}`);
    lines.push(`+ ${k.padEnd(13)} ${show(v)}`);
  }
  return lines.length > 1 ? lines.join('\n') : `${label}\n  no field changes`;
}
function catalogSheet(h, action, body, title, desc, diff) {
  const c = h.catalog;
  h.sheet({title, desc, confirm: {save_job: 'Save job', save_image: 'Save image', remove_job: 'Remove job', remove_image: 'Remove image', sync: 'Sync'}[action] || 'Confirm',
    facts: [['Target', `catalog · ${c.state.data.repo} @ ${c.state.data.branch} · revision ${c.state.data.revision}`], ['Path', `POST /api/catalog · ${action}; refused if the catalog moved past revision ${c.state.data.revision}`], ['Signed as', signed(h)]],
    diff, reasonLabel: 'Note · not sent; the catalog records who changed it',
    note: 'You get a new catalog revision. Placement reads the new definition at its next decision. The collector also writes a revision each time the branch moves; reload if it refuses yours.',
    run: async () => c.change(action, body)});
}

/* ------------------------------------------------------------------ Storage */
function storageView(route, h) {
  return head('Storage', '', 'Where Forgejo keeps CI artifacts, the copy to S3, and what the AWS overflow costs this month.')
    + window.CIFleetArtifactStorage.render(h.artifacts.state, h.state.who);
}

/* ------------------------------------------------------------------ the module */
const VIEWS = {recovery: recoveryView, lane: laneView, access: accessView, catalog: catalogView, storage: storageView};
function render(route, h) {
  const view = VIEWS[route.sub];
  // Sources and Appearance: the shell's own pages, inside the same sub-nav.
  const body = view ? view(route, h) : `<div class="st-shell">${h.shellPage(route)}</div>`;
  return layout(route, h, body);
}
const ui = h => h.coordination.state.ui;
const act = {
  'st-policy-edit'(el, h) { ui(h).stPolicyEdit = !ui(h).stPolicyEdit; ui(h).stMode = null; h.renderRoute(); },
  'st-policy-pause'(el, h) {
    const d = h.supervisor.state.data;
    if (d) policySheet(h, 'manual', d.policy.resources.map(r => r.resource_id), 'Pause all automatic recovery?', 'Automatic starts stop fleet-wide. The covered runners stay listed, so resuming restores them; a person can still start one with a guarded start.');
  },
  'st-reset'(el, h) { resetSheet(h, el.dataset.resource || null, el.dataset.version); },
  'st-fleet-mode'(el, h) { ui(h).stFleetMode = el.dataset.v; h.renderRoute(); },
  'st-fleet-review'(el, h) {
    const C = lib(), route = h.state.route, ctx = C.ctxFor(route, h), access = ctx.res('access').data, P = window.CIFleetCoordination.surface('access').parts;
    const mode = ui(h).stFleetMode;
    const spec = window.CIFleetCoordination.surface('access').actions['fleet-mode']({mode}, ctx);
    if (spec) h.sheet(C.enrich(spec, ctx, h, {title: `Set fleet access to ${P.LABEL[mode]}?`, confirm: `Set ${P.LABEL[mode]}`,
      desc: `Sets brokered SSH access fleet-wide: ${P.EXPLAIN[mode]}. Hosts apply it at their next report, with no redeploy or sshd reload. Readiness is advisory and does not block this.`,
      ...accessFacts(h, ctx, P, access, 'fleet', mode), note: 'You get an action ID and a Journal entry (access_mode). Each host reads the new mode once its agent applies it.'}));
  },
  'st-cat-refresh'(el, h) { h.catalog.poll(); },
  'st-cat-add'(el, h) { Object.assign(h.catalog.state, {edit: true, editKey: ''}); h.renderRoute(); },
  'st-cat-edit'(el, h) { Object.assign(h.catalog.state, {edit: true, editKey: el.dataset.entry || ''}); h.renderRoute(); },
  'st-cat-cancel'(el, h) { h.catalog.state.edit = false; h.renderRoute(); },
  'st-cat-sync'(el, h) {
    const d = h.catalog.state.data;
    catalogSheet(h, 'sync', {}, `Sync ${d.repo} from Forgejo?`, `Reads the workflow files on ${d.branch} and updates each job definition the catalog derives from them. Your edits (profiles, images, evidence) are kept; a job removed upstream is marked, not deleted. The collector also does this by itself whenever ${d.branch} moves.`);
  },
  'st-cat-remove'(el, h) {
    const d = h.catalog.state.data, key = el.dataset.entry, images = h.state.route.tab === 'images';
    const K = window.CIFleetCatalog;
    if (images) { const im = d.images[key]; if (im) catalogSheet(h, 'remove_image', {digest: key}, `Remove image ${im.name}?`, 'Takes the image out of the catalog. No job references it.', `image ${im.name}\n- digest        ${key}`); return; }
    const job = d.jobs[key];
    if (job) catalogSheet(h, 'remove_job', {workflow: job.definition?.workflow || job.workflow, job_id: job.definition?.job_id || job.job_id}, `Remove job ${K.title(job, key)}?`,
      'Takes the definition and its edits out of the catalog. The workflow itself is not touched; a later sync adds the job back from Forgejo.', `job ${K.title(job, key)}\n- workflow      ${job.definition?.workflow || job.workflow}\n- job_id        ${job.definition?.job_id || job.job_id}\n- profile       ${gloss(job.profile)}`);
  },
  'artifact-storage-control'(el, h) {
    const spec = window.CIFleetArtifactStorage.control(h.artifacts.state, el.dataset.action);
    if (!spec) return;
    const d = h.artifacts.state.data;
    h.sheet({...spec, title: spec.title + '?', facts: [['Target', el.dataset.action === 'verify' ? `s3://${d.bucket}/${d.prefix || ''}` : `copy ${d.migration?.operation_id || ''}`],
      ['Now', el.dataset.action === 'verify' ? (d.verification?.state || 'unknown') : (d.migration?.state || 'unknown')], ['Path', `POST ${spec.path}`], ['Signed as', signed(h)]],
      reasonLabel: 'Reason · required, recorded in the audit log', note: 'You get an audit entry. The state below reads requested until the owner reports it.'});
  },
};
function submit(e, h) {
  const form = e.target;
  if (form.id === 'st-policy-form') {
    e.preventDefault();
    const mode = form.elements.mode.value, d = h.supervisor.state.data;
    const resources = [...form.querySelectorAll('input[name=resource]:checked')].map(x => x.value);
    policySheet(h, mode, resources, mode === d.policy.mode ? 'Change which runners recovery covers?' : `Change recovery mode to ${modeWord(mode).toLowerCase()}?`,
      `${modeWord(mode)}: ${MODE[mode][1]}.`);
    return true;
  }
  if (form.dataset && form.dataset.catalogForm) {
    e.preventDefault();
    const c = h.catalog, [action, body] = c.formChange(form), d = c.state.data;
    const before = action === 'save_job' ? Object.values(d.jobs).find(j => (j.definition?.workflow || j.workflow) === body.workflow && (j.definition?.job_id || j.job_id) === body.job_id)
      : d.images[body.digest];
    const flat = before && action === 'save_job' ? {workflow: body.workflow, job_id: body.job_id, name: before.name, profile: before.profile, evidence: before.evidence, image_digests: before.image_digests} : before;
    const name = action === 'save_job' ? (body.name || body.job_id) : body.name;
    catalogSheet(h, action, body, `${before ? 'Save' : 'Add'} ${action === 'save_job' ? 'job' : 'image'} ${name}?`,
      before ? 'Replaces the catalog entry with the values below; fields not shown are unchanged.' : 'Adds a new entry to the catalog.',
      catalogDiff(`${action === 'save_job' ? 'job' : 'image'} ${name}`, flat, body));
    return true;
  }
  const coord = form.closest && form.closest('[data-coord-form]');
  if (coord && coord.dataset.coordForm === 'access-host') {
    e.preventDefault();
    const C = lib(), route = h.state.route, P = window.CIFleetCoordination.surface('access').parts;
    return C.runForm('access-host', coord, route, h, (spec, ctx) => {
      const mode = coord.elements.mode.value, host = coord.elements.host.value;
      return {title: `Set access on ${host} to ${P.LABEL[mode]}?`, ...accessFacts(h, ctx, P, ctx.res('access').data, host, mode),
        note: 'You get an action ID and a Journal entry (access_mode). The host applies it at its next report.'};
    });
  }
  return false;
}
function change(e, h) {
  const coord = e.target.closest && e.target.closest('[data-coord-form]');
  if (coord && coord.dataset.coordForm === 'access-host') return lib().runInput('access-host', coord, h.state.route, h);
  if (e.target.name === 'mode' && e.target.closest('#st-policy-form')) { ui(h).stMode = e.target.value; h.renderRoute(); return true; }
  return false;
}

window.CIFleetPages = window.CIFleetPages || {};
// Settings › Lane delegates its controls to the lane module.
for (const name of ['ln-preview', 'ln-save', 'ln-discard']) act[name] = (el, h, e) => window.CIFleetLane.console.act[name](el, h, e);
const input = (e, h) => h.state.route.sub === 'lane' && window.CIFleetLane.console.input(e, h);
window.CIFleetPages.settings = {render, act, submit, change, input};
})();
