'use strict';
// The Coordination access surface (registered with ui/coordination.js, shown by Settings › Access): brokered SSH access and its
// switchable enforcement (docs/OPERATIONS.md). Reads GET /api/access (modes, overrides, readiness per host) and
// GET /api/access/grants?history=10; writes POST /api/access/mode and POST /api/access/grants/<id>/revoke
// through the console's sign-in and confirmation flow. Readiness is advisory: nothing here is gated by it.
(() => {
const FLEET_MODES = ['off', 'detect', 'enforce'];
const HOST_MODES = ['follow', 'detect', 'enforce', 'off'];
const LABEL = {off: 'Off', detect: 'Detect only', enforce: 'Enforce', follow: 'Follow fleet'};
const EXPLAIN = {
  off: 'hosts accept the shared key and nothing is checked against claims',
  detect: 'hosts accept the shared key and access with no matching claim is listed as unclaimed activity',
  enforce: 'sessions get SSH access only through a claim and direct use of the shared deploy key is refused',
};
const TONE = {off: '', detect: 'blue', enforce: 'violet'};
const GRANT_ID = /^[0-9a-f]{32}$/;
const HOST = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;
const SEE_WHO = 'access:seeWho';
const DRAFT = host => `access:draft:${host}`;

const data = (ctx, key) => ctx.res(key).data;
const esc = (ctx, v) => ctx.h.esc(v);
// effective() in cifleet/access.py: the fleet's mode when the host follows, else its override.
const effective = (fleet, override) => !override || override === 'follow' ? fleet : override;
const overrideOf = (access, host) => (access.overrides || {})[host] || null;
const currentOverride = (access, row, host) => (row?.mode || {}).override || overrideOf(access, host)?.override || 'follow';
// A host whose shared-key logins a fleet Enforce would refuse: it follows the fleet or enforces itself.
const enforceReaches = r => ['follow', 'enforce'].includes((r.mode || {}).override || 'follow');
const modeBadge = (ctx, mode) => mode
  ? `<span class="badge ${TONE[mode] ?? ''}">${esc(ctx, (LABEL[mode] || mode).toUpperCase())}</span>` : '<span class="dim">—</span>';
const when = (ctx, ts) => ts ? `<span title="${esc(ctx, ctx.h.fmtStamp(ts))}">${esc(ctx, ctx.ago(ts))}</span>` : '<span class="dim">—</span>';
const hostLink = (ctx, host) => `<a class="mono" href="#coordination/access/${encodeURIComponent(host)}">${esc(ctx, host)}</a>`;
const hostList = (ctx, rows) => rows.map(r => hostLink(ctx, r.host)).join(', ');
const plural = (n, one, many = one + 's') => `${n} ${n === 1 ? one : many}`;

// The hosts this view shows (host scoping from #coordination/access/<host>).
const scopedHosts = (ctx, access) => (Array.isArray(access?.hosts) ? access.hosts : []).filter(r => ctx.inScope(r.host));

// -- 2. advisory readiness -------------------------------------------------------------
function check(ctx, key, tone, word, title, detail) {
  return `<li class="acc-check" data-key="acc-check-${key}"><span class="badge ${tone}">${esc(ctx, word)}</span><div><div>${title}</div>${detail ? `<div class="small dim">${detail}</div>` : ''}</div></li>`;
}
// One verdict per check: attention if a reporting host fails it, partly known if some hosts do not report.
const verdict = (bad, unknown) => bad ? ['amber', 'ATTENTION'] : unknown ? ['', 'PARTLY KNOWN'] : ['green', 'READY'];

function loginTest(ctx, r) {
  const t = r.break_glass_login_check;
  if (!t) return ' · no login test recorded (<span class="mono">ci-fleet access verify-break-glass</span>)';
  return ` · login test ${t.ok ? 'passed' : '<strong class="acc-bad">failed</strong>'} ${when(ctx, t.at)}${t.by ? ` by <span class="mono">${esc(ctx, t.by)}</span>` : ''}${t.detail ? ` (${esc(ctx, t.detail)})` : ''}`;
}

function whoTable(ctx, users) {
  const body = users.map(r => {
    const sources = r.shared_key_sources_24h || [];
    return `<tr data-key="acc-who-${esc(ctx, r.host)}"><td>${hostLink(ctx, r.host)}</td><td class="r mono">${esc(ctx, r.shared_key_sessions_24h)}</td>
    <td class="mono">${sources.map(s => esc(ctx, s)).join(', ') || '—'}${sources.length >= 16 ? ' <span class="dim">(first 16)</span>' : ''}</td>
    <td>${modeBadge(ctx, (r.mode || {}).wanted)}</td><td>${enforceReaches(r) ? 'yes' : `<span class="dim">no: override ${esc(ctx, LABEL[r.mode.override] || r.mode.override)}</span>`}</td></tr>`;
  }).join('');
  return `<div class="tablewrap acc-who"><table class="tbl"><thead><tr><th>Host</th><th class="r">Shared-key sessions, 24 h</th><th>From</th><th>Effective mode</th><th>Refused under fleet Enforce</th></tr></thead><tbody>${body}</tbody></table></div>
    <p class="small dim">The collector reports the source addresses per host, not which session each login came from. Move those sessions to <span class="mono">ci-fleet access grant --claim ID</span> before enforcing.</p>`;
}

function readiness(ctx, access) {
  const rows = scopedHosts(ctx, access);
  if (!rows.length) return `<p class="empty">${ctx.route.host ? `The collector reports no access readiness for ${esc(ctx, ctx.route.host)}.` : 'The collector knows no hosts, so there is no readiness to show.'}</p>`;
  const reporting = rows.filter(r => r.agent === 'reporting');
  const unknown = rows.filter(r => r.agent !== 'reporting');
  const unknownText = unknown.length
    ? ` · readiness unknown on ${hostList(ctx, unknown)}: ${unknown.length === 1 ? 'its agent does' : 'their agents do'} not report access` : '';
  const out = [];

  // The coordinator's signing key, trusted by every host's sshd.
  const ca = access.ca || {};
  const trusted = reporting.filter(r => r.ca_trusted === true);
  const untrusted = reporting.filter(r => r.ca_trusted !== true);
  const signing = ca.signing && ca.signing !== 'available' ? ` · the coordinator cannot sign certificates now: ${esc(ctx, ca.signing)}` : '';
  out.push(check(ctx, 'ca', ...verdict(untrusted.length || signing, unknown.length),
    reporting.length ? `${trusted.length} of ${plural(reporting.length, 'reporting host')} trust the coordinator's signing key` : 'No host reports whether it trusts the coordinator\'s signing key',
    `${ca.fingerprint ? `CA <span class="mono">${esc(ctx, ca.fingerprint)}</span>` : 'no CA key on the collector'}${signing}${untrusted.length ? ` · not trusted on ${hostList(ctx, untrusted)}` : ''}${unknownText}`));

  // The break-glass key, checked on every host.
  const verified = reporting.filter(r => r.break_glass === 'verified');
  const failedTest = rows.filter(r => r.break_glass_login_check && !r.break_glass_login_check.ok);
  const bgLines = rows.map(r => r.agent !== 'reporting'
    ? `${hostLink(ctx, r.host)}: unknown (no access report)${loginTest(ctx, r)}`
    : `${hostLink(ctx, r.host)}: ${r.break_glass ? `${esc(ctx, r.break_glass)}${r.break_glass_detail ? ` (${esc(ctx, r.break_glass_detail)})` : ''}, checked ${when(ctx, r.break_glass_checked_at)}` : 'not checked yet by its agent'}${loginTest(ctx, r)}`);
  out.push(check(ctx, 'break-glass', ...verdict(reporting.length - verified.length + failedTest.length, unknown.length),
    reporting.length ? `Break-glass key verified on ${verified.length} of ${plural(reporting.length, 'reporting host')}` : 'No host reports a break-glass check',
    `${bgLines.join('<br>')}<br>Enforce is held, not applied, on a host whose break-glass check fails.`));

  // Who uses the shared key directly: the sessions Enforce refuses.
  const users = reporting.filter(r => Number(r.shared_key_sessions_24h) > 0);
  const total = users.filter(enforceReaches).reduce((s, r) => s + Number(r.shared_key_sessions_24h), 0);
  const exempt = users.filter(r => !enforceReaches(r));
  const seeWho = !!ctx.ui[SEE_WHO];
  const toggle = users.length ? ' ' + ctx.btn('see-who', seeWho ? 'Hide who' : 'See who', {}, 'sm') : '';
  const sharedDetail = (exempt.length ? `Not counted: ${exempt.map(r => `${hostLink(ctx, r.host)} (${plural(r.shared_key_sessions_24h, 'session')})`).join(', ')}, whose override keeps them from enforcing. ` : '')
    + (unknown.length ? `Unknown on ${hostList(ctx, unknown)}: no access report, so no logins are counted there.` : '');
  out.push(check(ctx, 'shared', ...verdict(total, unknown.length),
    `${plural(total, 'session')} used the shared key directly in the last 24 hours and would be refused under Enforce${toggle}`,
    sharedDetail + (seeWho && users.length ? whoTable(ctx, users) : '')));

  // The collector down.
  out.push(check(ctx, 'down', '', 'IF CI-FLEETD IS DOWN', esc(ctx, access.collector_down || ''), ''));
  return `<ul class="acc-checks">${out.join('')}</ul>`;
}

// What readiness says right now, in words for the confirmation dialog (plain text: the dialog sets textContent).
function readinessSummary(access) {
  const rows = Array.isArray(access.hosts) ? access.hosts : [];
  const reporting = rows.filter(r => r.agent === 'reporting');
  const unknown = rows.length - reporting.length;
  const untrusted = reporting.filter(r => r.ca_trusted !== true).length;
  const bg = reporting.filter(r => r.break_glass !== 'verified').length;
  const shared = reporting.filter(enforceReaches).reduce((s, r) => s + (Number(r.shared_key_sessions_24h) || 0), 0);
  const parts = [];
  if (unknown) parts.push(`${unknown} of ${rows.length} hosts do not report access, so their readiness is unknown`);
  if (untrusted) parts.push(`${untrusted} reporting ${untrusted === 1 ? 'host does' : 'hosts do'} not trust the coordinator's signing key`);
  if (bg) parts.push(`the break-glass key is not verified on ${bg} reporting ${bg === 1 ? 'host' : 'hosts'}`);
  if (shared) parts.push(`${shared} ${shared === 1 ? 'session' : 'sessions'} used the shared key directly in the last 24 h`);
  return parts.length ? parts.join('; ') : 'nothing flagged';
}

window.CIFleetCoordination.register('access', {
  reads: ['access', 'grants', 'brief'],
  parts: {readiness, readinessSummary, effective, currentOverride, enforceReaches, LABEL, EXPLAIN, HOST_MODES, FLEET_MODES},
  actions: {
    'see-who'(dataset, ctx) { ctx.ui[SEE_WHO] = !ctx.ui[SEE_WHO]; },
    'fleet-mode'(dataset, ctx) {
      const access = data(ctx, 'access');
      const mode = dataset.mode;
      if (!access || !FLEET_MODES.includes(mode)) return null;
      const from = access.fleet?.mode || 'off';
      const kept = Object.entries(access.overrides || {}).filter(([, v]) => v && v.override && v.override !== 'follow')
        .map(([h, v]) => `${h} stays ${LABEL[v.override] || v.override}`);
      return {
        title: `Fleet access: ${LABEL[mode]}`,
        desc: `Sets brokered access fleet-wide from ${LABEL[from] || from} to ${LABEL[mode]}: ${EXPLAIN[mode]}. Hosts apply it at their next report (about 5 s).`
          + (kept.length ? ` Host overrides win over this: ${kept.join(', ')}.` : '')
          + ` Readiness (advisory, it does not block this): ${readinessSummary(access)}. Recorded as an access_mode action in the journal.`,
        confirm: `Set ${LABEL[mode]}`,
        path: '/api/access/mode',
        body: reason => ({scope: 'fleet', mode, reason}),
        reasonRequired: true,
        reasonLabel: 'Reason (required, recorded in the journal)',
        done: d => `fleet ${LABEL[d.changed?.from] || d.changed?.from || from} → ${LABEL[d.changed?.to] || d.changed?.to || mode} (generation ${d.generation ?? '—'})`
          + (d.overridden && Object.keys(d.overridden).length ? `; overrides kept: ${Object.entries(d.overridden).map(([h, m]) => `${h} ${m}`).join(', ')}` : ''),
      };
    },
    'revoke-grant'(dataset, ctx) {
      const id = dataset.grant;
      const value = data(ctx, 'grants');
      const g = value && (value.active || []).find(x => x.id === id);
      if (!GRANT_ID.test(id || '') || !g) return null;
      return {
        title: `Revoke access grant ${ctx.short(id)}`,
        desc: `Ends the SSH certificate of ${ctx.holderText(g.holder)} on ${g.host} (user ${g.user || '—'}, hold ${ctx.short(g.claim_id)}) before its expiry. The host's agent removes its principal at its next report and ends its open connections; the hold itself stays. You revoke as a person (harness human), which needs a reason.`,
        confirm: 'Revoke grant',
        path: `/api/access/grants/${id}/revoke`,
        body: reason => ({session: ctx.session, harness: 'human', reason}),
        reasonRequired: true,
        reasonLabel: 'Reason (required, recorded in the journal)',
        done: d => `revoked${d.as ? ` as ${d.as}` : ''}; the host drops it at its next report`,
      };
    },
  },
  inputs: {
    'access-host'(elements, ctx) {
      const host = elements.host && elements.host.value;
      if (host && HOST.test(host) && elements.mode) ctx.ui[DRAFT(host)] = elements.mode.value;
    },
  },
  forms: {
    'access-host'(elements, ctx) {
      const host = elements.host && elements.host.value;
      const mode = elements.mode && elements.mode.value;
      const access = data(ctx, 'access');
      if (!access) return {error: 'Access modes are not loaded yet.'};
      if (!host || !HOST.test(host)) return {error: 'No host named.'};
      if (!HOST_MODES.includes(mode)) return {error: 'Pick follow fleet, detect only, enforce or off.'};
      const row = (access.hosts || []).find(r => r.host === host);
      const current = currentOverride(access, row, host);
      if (mode === current) return {error: `${host} is already set to ${LABEL[mode]}.`};
      const fleet = access.fleet?.mode || 'off';
      const after = effective(fleet, mode);
      const unknown = row && row.agent !== 'reporting' ? ` Its readiness is unknown: ${(row.problems || [])[0] || 'the agent does not report access'}.` : '';
      return {
        title: `Access on ${host}: ${LABEL[mode]}`,
        desc: `${mode === 'follow' ? `Removes the override on ${host}, so it follows the fleet (${LABEL[fleet] || fleet})` : `Overrides the fleet mode on ${host} with ${LABEL[mode]}`}: its effective mode becomes ${LABEL[after] || after} (${EXPLAIN[after] || ''}). The host applies it at its next report.`
          + (mode === 'enforce' ? ' Enforce is held, not applied, if its break-glass check fails.' : '') + unknown
          + ' Readiness is advisory and does not block this. Recorded as an access_mode action in the journal.',
        confirm: `Set ${LABEL[mode]}`,
        path: '/api/access/mode',
        body: reason => ({scope: host, mode, reason}),
        reasonRequired: true,
        reasonLabel: 'Reason (required, recorded in the journal)',
        done: d => { delete ctx.ui[DRAFT(host)]; return `${host} ${LABEL[d.changed?.from] || d.changed?.from || current} → ${LABEL[d.changed?.to] || d.changed?.to || mode}`; },
      };
    },
  },
});
})();
