'use strict';
// The fleet coordinator's controller (docs/OPERATIONS.md, docs/OPERATIONS.md), shared by the Coordination and
// Settings › Access pages (page-coordination.js, page-settings.js): routes (#coordination/<surface>[/<host>]),
// the reads each surface asks for, per-route degradation when the collector does not serve a route yet, the
// identity the console acts as, and the plumbing from a button or form to the review sheet.
// Surfaces live in coordination-control.js, -observe.js, -maintenance.js and -access.js and register with
// CIFleetCoordination.register(name, {reads, parts, actions, forms, inputs}); the pages render their parts.
(() => {
const SURFACES = [['control', 'Control'], ['observe', 'Observability'], ['maintenance', 'Maintenance'], ['access', 'Access']];
// Each read names the route it comes from, so a collector without that route is named plainly.
const READS = {
  brief: {url: '/api/brief', route: '/api/brief', what: 'the coordination brief'},
  inbox: {url: '/api/controller/inbox?history=20', route: '/api/controller', what: 'the fleet controller and its inbox'},
  intents: {url: '/api/intents?history=20', route: '/api/intents', what: 'change intents'},
  activity: {url: '/api/activity', route: '/api/activity', what: 'host activity'},
  occupancy: {url: '/api/occupancy?hours=6', route: '/api/occupancy', what: 'host occupancy history'},
  journal: {url: '/api/journal?limit=100', route: '/api/journal', what: 'the action journal'},
  access: {url: '/api/access', route: '/api/access', what: 'brokered access'},
  grants: {url: '/api/access/grants?history=10', route: '/api/access/grants', what: 'access grants'},
};
const STALE_MS = 20000;
const SESSION_KEY = 'cifleet.coord.session';
const HEX = n => Array.from(crypto.getRandomValues(new Uint8Array(n)), b => b.toString(16).padStart(2, '0')).join('');
const surfaces = {};

function register(name, surface) { surfaces[name] = surface; }

function parse(hash) {
  const m = /^#coordination(?:\/(control|observe|maintenance|access))?(?:\/([A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?$/.exec(hash);
  return m ? {name: 'coordination', surface: m[1] || 'control', host: m[2] || ''} : null;
}

// fetchRaw(url) -> Response; control(spec) opens the console's sign-in and confirmation flow.
function create(fetchRaw, onChange, storage, control) {
  let session = storage.getItem(SESSION_KEY);
  if (!/^console-[0-9a-f]{8}$/.test(session || '')) { session = `console-${HEX(4)}`; storage.setItem(SESSION_KEY, session); }
  const state = {reads: {}, ui: {}, session, preview: null, pending: new Set()};
  const res = key => state.reads[key] || (state.reads[key] = {data: null, error: null, absent: false, status: 0, at: 0});

  async function read(key) {
    if (state.pending.has(key)) return;
    state.pending.add(key);
    const r = res(key);
    try {
      const response = await fetchRaw(READS[key].url);
      r.status = response.status;
      if (response.status === 404) { r.absent = true; r.error = null; r.data = null; }
      else if (!response.ok) {
        let body = null; try { body = await response.json(); } catch { /* not JSON */ }
        r.error = (body && body.error) || `HTTP ${response.status}`; r.absent = false;
      } else { r.data = await response.json(); r.error = null; r.absent = false; r.at = Date.now(); }
    } catch (err) { r.error = err.message || String(err); }
    finally { state.pending.delete(key); }
  }

  const api = {
    state, res,
    async poll(surface) {
      const s = surfaces[surface];
      if (!s) return;
      await Promise.all((s.reads || []).map(read));
      onChange();
    },
    // A read a surface wants outside the poll (the claim preview): one in flight per key, the latest wins.
    async fetchOnce(key, url) {
      const seq = (state.ui[`seq:${key}`] = (state.ui[`seq:${key}`] || 0) + 1);
      let out;
      try {
        const response = await fetchRaw(url);
        let body = null; try { body = await response.json(); } catch { /* not JSON */ }
        out = response.status === 404 && !(body && body.schema_version) ? {absent: true}
          : response.ok ? {data: body} : {error: (body && body.error) || `HTTP ${response.status}`};
      } catch (err) { out = {error: err.message || String(err)}; }
      if (seq === state.ui[`seq:${key}`]) { state.ui[key] = out; onChange(); }
      return out;
    },
    holder(effort) { return effort ? {harness: 'human', session, effort} : {harness: 'human', session}; },
    requestId() { return HEX(16); },
    context(route, h) { return makeContext(api, route, h); },
    act(op, el, route, h) {
      const s = surfaces[route.surface], ctx = makeContext(api, route, h);
      const fn = s && s.actions && s.actions[op];
      if (!fn) return;
      const spec = fn(el.dataset, ctx, el);
      if (spec && spec.path) control(spec);
      onChange();
    },
    form(name, form, route, h) {
      const s = surfaces[route.surface], ctx = makeContext(api, route, h);
      const fn = s && s.forms && s.forms[name];
      if (!fn) return;
      const spec = fn(form.elements, ctx, form);
      if (spec && spec.error) { state.ui.formError = {form: name, text: spec.error}; onChange(); return; }
      state.ui.formError = null;
      if (spec && spec.path) control(spec);
      onChange();
    },
    input(name, form, route, h) {
      const s = surfaces[route.surface];
      const fn = s && s.inputs && s.inputs[name];
      if (fn) { fn(form.elements, makeContext(api, route, h), form); onChange(); }
    },
    // What a coordination POST answered, in the receipt's words: {ok, message, action_id}.
    outcome(spec, r) {
      const d = r.data || {};
      const actionId = d.action_id || d.claim?.action_id || d.request?.action_id || d.grant?.action_id || null;
      if (r.ok && d.pending && d.request) {
        return {ok: true, action_id: actionId, message: `Waiting in the controller inbox as request ${short(d.request.id)}: ${d.reason || 'it overlaps active holds'}${holdersText(d.holders)}`};
      }
      if (r.ok && d.granted !== false) return {ok: true, action_id: actionId, message: spec.done ? spec.done(d) : 'Done.'};
      return {ok: false, action_id: actionId, message: refusalText(d, r.status)};
    },
    afterControl(route) { if (route && route.name === 'coordination') api.poll(route.surface); },
  };
  return api;
}

// -- shared helpers for the surfaces ---------------------------------------------
const short = id => String(id || '').slice(0, 8);
const n = v => Number.isFinite(Number(v)) ? Number(v) : null;
const holdersText = holders => Array.isArray(holders) && holders.length ? ` · in the way: ${holders.slice(0, 4).join('; ')}` : '';
function refusalText(d, status) {
  if (d && d.reason) {
    const hosts = Array.isArray(d.hosts) && d.hosts.length ? ` · ${d.hosts.map(x => `${x.host}: ${x.reason}`).join('; ')}` : '';
    return `Refused: ${d.reason}${holdersText(d.holders)}${hosts}`;
  }
  if (d && d.error) return `Refused (${status}): ${d.error}`;
  return status === 404 ? 'Refused: the collector does not serve this route yet' : `Refused: HTTP ${status}`;
}
// "login · harness · session", as the API returns the holder; the forge login is the only authenticated part.
function holderText(holder) {
  if (!holder || typeof holder !== 'object') return '—';
  return [holder.login, holder.harness, holder.session].filter(Boolean).join(' · ') || '—';
}
const mib = m => n(m) === null ? '—' : m >= 1024 ? `${+(m / 1024).toFixed(1)}G` : `${m}M`;
const gib = b => n(b) === null ? '—' : `${(b / 2 ** 30).toFixed(1)}G`;
const hostOf = resource => typeof resource === 'string' && resource.startsWith('host:') ? resource.slice(5) : null;

// The collector's clock: every read answers its own `now`; the freshest one, advanced by the time since it
// arrived, so ages and expiries are the ledger's, not this browser's (whose clock may be off).
function serverNow(state) {
  let best = null;
  for (const r of Object.values(state.reads)) if (r.data && Number.isFinite(r.data.now) && r.at && (!best || r.at > best.at)) best = r;
  return best ? best.data.now + Math.max(0, Date.now() - best.at) / 1000 : Date.now() / 1000;
}

function makeContext(api, route, h) {
  const now = serverNow(api.state);
  const ctx = {
    route, h, now, api, state: api.state, ui: api.state.ui, session: api.state.session,
    res: api.res, holder: e => api.holder(e), requestId: () => api.requestId(),
    short, holderText, mib, gib, hostOf, n,
    ago: ts => n(ts) === null ? '—' : `${h.dur(Math.max(0, now - ts))} ago`,
    left: ts => n(ts) === null ? '—' : ts <= now ? 'ended' : `${h.dur(ts - now)} left`,
    // Host scoping: #coordination/<surface>/<host> keeps rows for that host.
    // Why no claim of any size fits a brief host now: the ledger's own block, or promises past its memory or CPUs.
    refusal(host) {
      if (host.blocked) return host.blocked;
      const over = [host.left_memory < 0 ? `memory by ${gib(-host.left_memory)}` : '', host.left_cpus < 0 ? `CPUs by ${-host.left_cpus}` : ''].filter(Boolean);
      if (over.length) return `over-promised: what it has promised (runners' bounds, outside use, claims) exceeds its ${over.join(' and ')}`;
      // A claim asks for at least 1 MiB, so less than that left refuses every claim too.
      return host.left_memory != null && host.left_memory < 2 ** 20 ? 'no memory left after what it has promised' : '';
    },
    inScope: host => !route.host || String(host || '').toLowerCase() === route.host.toLowerCase(),
    // A section's source line: nothing when fresh, else why the data below is missing or old.
    source(key, label) {
      const r = api.res(key), read = READS[key];
      if (r.absent) return `<div class="flat-warn" role="status" data-key="coord-absent-${key}"><strong>${h.esc(label)}: not served yet</strong> · this collector has no <span class="mono">${h.esc(read.route)}</span>, so it runs a ci-fleetd from before ${h.esc(read.what)}. Deploy current main to the collector to use this.</div>`;
      if (r.error) return `<div class="flat-warn" role="status" data-key="coord-error-${key}"><strong>${h.esc(label)} unavailable</strong> · ${h.esc(r.error)}${r.data ? ` · showing data fetched ${h.esc(h.fmtStamp(r.at / 1000))}; not current.` : ''}</div>`;
      if (!r.data) return `<p class="dim" role="status" data-key="coord-loading-${key}">Loading ${h.esc(read.what)}…</p>`;
      if (Date.now() - r.at > STALE_MS) return `<div class="flat-warn" role="status">${h.esc(label)} connection stale; data fetched ${h.esc(h.fmtStamp(r.at / 1000))}.</div>`;
      return '';
    },
    // A field the merged API returns, missing from an older collector's answer.
    notServed: what => `<span class="dim small">${h.esc(what)}: not served by this collector yet</span>`,
    // A button that runs a surface action; disabledWhy greys it out and says why.
    btn(op, label, data = {}, cls = 'sm', disabledWhy = '') {
      const attrs = Object.entries(data).map(([k, v]) => ` data-${k}="${h.esc(v)}"`).join('');
      return `<button type="button" class="btn ${cls}" data-act="coord" data-op="${h.esc(op)}"${attrs}${disabledWhy ? ` disabled title="${h.esc(disabledWhy)}"` : ''}>${h.esc(label)}</button>`;
    },
    formError(name) {
      const e = api.state.ui.formError;
      return e && e.form === name ? `<p class="warnbox" role="alert">${h.esc(e.text)}</p>` : '';
    },
  };
  return ctx;
}

// The unclaimed-activity count for the nav, from whichever read has it.
function attention(state) {
  const a = state.reads.activity && state.reads.activity.data;
  return a && Array.isArray(a.unattributed) ? a.unattributed.length : 0;
}

// A registered surface: its reads, render, actions, forms, inputs and the parts the console pages reuse.
const surface = name => surfaces[name] || null;

window.CIFleetCoordination = {SURFACES, READS, parse, create, register, surface, attention, util: {short, holderText, mib, gib, hostOf, refusalText}};
})();
