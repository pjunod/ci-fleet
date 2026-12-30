/* Operations: the incident and journal vocabulary Now and Journal share, and an injected, independent read controller. */
(function (root) {
  'use strict';
  const id = v => typeof v === 'string' && /^[a-f0-9]{32}$/.test(v);
  const list = v => Array.isArray(v) ? v : [];
  /* Incident kinds: label, headline, owning tool, next useful steps (plain guidance; the facts come from data). */
  const definitions = {
    selector_unsatisfiable: ['NO RUNNER FITS', 'amber', 'No matching registration', 'the workflow’s runs-on · fix in the repository',
      ['Compare the job’s runs-on labels with the registered runners (Jobs shows the closest matches).', 'Fix the labels in the workflow, or register a runner that carries them.', 'Nothing here relabels work.']],
    pool_offline: ['RECOVER CAPACITY', 'coral', 'Eligible runners offline', 'the runner’s owning service or VM tool',
      ['Check why the eligible runners are offline: maintenance, a stopped VM or a failed service.', 'If guarded recovery covers one, review its start decision; otherwise use its owning tool from Runners.', 'Confirm it picks up one of the waiting jobs.']],
    pickup_unobserved: ['VERIFY PICKUP', 'amber', 'Pickup not observed', 'runner polling and Forgejo eligibility',
      ['Inspect the idle runner’s polling and the job’s exact eligibility.', 'Do not restart while task ownership is unknown.', 'A free-looking slot is not proof it will take the job.']],
    pool_saturated: ['CAPACITY PRESSURE', 'amber', 'Confirmed capacity pressure', 'capacity and admission owners',
      ['Check how long the lane’s jobs wait and which runners are busy.', 'Compare a capacity change in the planner; a plan changes nothing until reviewed.']],
    agent_silent: ['HOST AGENT SILENT', 'amber', 'Host agent silent', 'the host agent service',
      ['Check the host agent service and its connection to the collector.', 'Silence alone does not mean the runner service is broken.']],
    recovery_pickup_missing: ['PICKUP MISSED', 'coral', 'Recovery pickup missing', 'the runner watchdog and workflow eligibility',
      ['The service came back but no eligible job was picked up before the deadline.', 'Inspect the runner drill-in; another automatic start is refused until this resolves.']],
    scheduler_content_untrusted: ['CONTENT CHANGED', 'amber', 'Reviewed content changed', 'the Firecracker content policy reviewer',
      ['A queued Firecracker attempt runs files whose bytes differ from the reviewed content set.', 'Review the change and update the content policy (a new version and ledger), or turn the workflow switch off.', 'The attempt stays queued; nothing cancels it automatically.']],
    capacity_single_host: ['SINGLE-HOST LANE', 'amber', 'Single physical host', 'fleet capacity and qualification owners',
      ['Bring a second independent host into this lane (see the capacity planner).', 'A spare counts once the lane has passed on it and its host budget is enforced.']],
  };
  const definition = kind => Object.hasOwn(definitions, kind) ? definitions[kind] : [String(kind || 'INCIDENT').toUpperCase().replace(/_/g, ' '), '', 'Unknown incident kind', 'unknown owning tool', ['Inspect the recorded evidence before making a control decision.']];
  const delivery = {
    persisted: 'Guarded intent and immutable command committed; no external execution yet.',
    offered: 'Offer committed; host receipt is still required.',
    received: 'Host durably received the command; a fresh live claim is still required.',
    claimed: 'Short live claim committed; external execution has not been established.',
    executing: 'Host committed execution intent; inspect the owning watchdog outcome.',
    owner_reported: 'Bound owner outcome received. Service availability and pickup are verified independently.',
    held: 'Protected uncertainty or conflicting intent. No automatic replay or unsupported dismissal.',
    expired_unclaimed: 'Authorization expired without a claim; durable host terminal confirmation is required.',
    reconciled_unverified: 'Known terminal/non-execution proof accepted; recovery remains unverified.',
    requested: 'Intent recorded; not proof of enqueue or execution.',
    queued_volatile: 'Volatile queue only; a restart loses delivery. Polling may continue until owner-confirmed stopped.',
    offered_unacknowledged: 'Offered in an agent poll; delivery and execution are unacknowledged.',
    delivery_unknown: 'Delivery outcome unknown; never automatically replayed.',
    agent_reported: 'Shared-token agent handler return; execution and resource recovery remain unverified.',
    forge_request_returned: 'Forgejo request returned; resource recovery and causal execution remain unverified.',
    refused: 'Request refused before an external effect; no recovery claim.',
    expired_undelivered: 'Never offered before expiry; no resource recovery claim.',
    closed_unverified: 'History closed; execution and resource recovery remain unverified.',
  };
  const STOPPED = new Set(['held', 'refused', 'expired_unclaimed', 'expired_undelivered', 'delivery_unknown']);

  function parseRoute(hash) {
    const p = String(hash).replace(/^#/, '').split('/');
    if (!['operations', 'incident', 'action', 'journal'].includes(p[0])) return null;
    if (p[0] === 'operations' && p.length === 1) return {name: 'operations'};
    if (['incident', 'action'].includes(p[0]) && p.length === 2 && id(p[1])) return {name: p[0], arg: p[1]};
    if (p[0] === 'journal' && (p.length === 1 || p.length === 3 && ['incident', 'action'].includes(p[1]) && id(p[2])))
      return {name: 'journal', filter: p.length === 3 ? {[p[1] + '_id']: p[2]} : {}};
    return {name: 'operations', invalid: true};
  }
  function validate(data) {
    if (!data || data.schema_version !== 1) throw new Error('Operations schema incompatible; expected version 1.');
    if (!Number.isSafeInteger(data.total) || data.total < 0 || !Array.isArray(data.incidents) || !data.coverage || !data.sources || !data.storage || !data.aggregates?.impact || !Array.isArray(data.aggregates?.actions) || data.aggregates.actions.some(a => !Number.isSafeInteger(a.count) || a.count < 0)) throw new Error('Incomplete operations response.');
    return data;
  }

  /* The fleet-wide operations summary (GET /api/operations), read by the sidebar count and Settings › Recovery
   * policy. Now and Journal fetch their own incident and journal data. */
  function createController(fetchJSON, changed = () => {}, clock = () => Date.now() / 1000) {
    const s = {summary: {data: null, error: null, loading: false, receivedAt: 0}};
    async function poll() {
      const r = s.summary;
      if (r.loading) return;
      r.loading = true;
      const abort = new AbortController(), timer = setTimeout(() => abort.abort(), 10000);
      changed();
      try {
        r.data = validate(await fetchJSON('/api/operations', {signal: abort.signal})); r.error = null; r.receivedAt = clock();
      } catch (error) {
        r.error = {status: error.status || 0, message: error.message || 'Operations request failed.'};
      } finally {
        clearTimeout(timer); r.loading = false; changed();
      }
    }
    return {state: s, poll};
  }

  const physicalHosts = (i, name = v => v) => [...new Set(list(i.evidence?.physical_hosts).map(name))];
  function headlineOf(i, name) {
    const labels = list(i.resource?.labels).join(', '), lane = labels ? `“${labels}”` : 'this lane', host = physicalHosts(i, name)[0];
    switch (i.kind) {
      case 'capacity_single_host': return `${lane} depends on one host${host ? ` (${host})` : ''}`;
      case 'selector_unsatisfiable': return `A job asks for labels no runner has${labels ? ` (${labels})` : ''}`;
      case 'pool_offline': return `Eligible runners offline for ${lane}`;
      case 'pickup_unobserved': return `An online runner is not picking up ${lane} work`;
      case 'pool_saturated': return `${lane.replace(/^./, c => c.toUpperCase())} is out of free runners`;
      case 'agent_silent': return `Host agent ${i.resource?.agent ? `on ${i.resource.agent} ` : ''}stopped reporting`;
      case 'recovery_pickup_missing': return `${i.resource?.vm || 'A recovered runner'} came back but picked up no job`;
      case 'scheduler_content_untrusted': return `Firecracker attempt ${i.resource?.job_id ?? ''} waits: reviewed content changed`;
      default: return definition(i.kind)[2];
    }
  }
  function eligible(snapshot, labels) {
    const need = list(labels);
    if (!snapshot || !need.length) return null;
    return list(snapshot.runners).filter(r => need.every(l => list(r.labels).includes(l)));
  }
  /* Journal events in plain language. Routine "considered, refused, nothing to do" checks are summarized. */
  function eventLine(e, names = new Map()) {
    const p = e.payload || {}, who = rid => names.get(rid) || 'a guarded runner';
    const out = (tag, tone, title, detail = '') => ({tag, tone, title, detail});
    switch (e.kind) {
      case 'supervisor_considered':
        if (p.decision && p.decision !== 'refused') return out('STARTING', 'amber', `Supervisor decided to start ${who(p.resource_id)}`, '');
        return {...out('CHECKED', '', `Checked ${who(p.resource_id)}: ${p.would_start ? 'would start, but automatic starts are paused' : 'nothing to do'}`, list(p.refusals).slice(0, 3).join(' · ')), routine: !p.would_start};
      case 'supervisor_attempt_admitted': return out('STARTED', 'blue', 'Supervisor asked the owner to start a runner', p.reason || '');
      case 'supervisor_policy_changed': return out('POLICY', 'blue', `Policy v${p.generation ?? '?'} · ${p.mode || 'mode unknown'}`, `${e.actor || 'unattributed'} · “${p.reason || 'no reason recorded'}”`);
      case 'supervisor_breaker_reset': return out('RESET', 'blue', `${e.actor || 'Someone'} ${p.resource_id ? `reset the breaker on ${who(p.resource_id)}` : 'cleared the safety hold'}`, p.reason ? `“${p.reason}” · counters preserved` : 'counters preserved');
      case 'guarded_owner_receipt': return out('ACCEPTED', 'blue', 'Owner received a start request', '');
      case 'guarded_claim_committed': return out('CLAIMED', 'blue', 'Owner claimed the start', '');
      case 'guarded_terminal_acknowledged': return out('FINISHED', '', 'Owner reported its start finished', '');
      case 'guarded_owner_outcome_timeout': return out('HELD', 'amber', 'Owner did not report an outcome in time', 'held; never replayed automatically');
      case 'guarded_reconciliation_requested': return out('REVIEW', 'amber', 'Reconciliation requested for a held start', '');
      case 'guarded_postcondition_observed':
        return p.level === 'pickup_verified' ? out('VERIFIED', 'green', 'Runner back and picked up a job', 'recovery verified')
          : p.level === 'service_restored' ? out('SERVICE UP', 'green', 'Runner service back up', String(p.pickup_status || 'awaiting pickup').replace(/_/g, ' '))
          : out('OBSERVED', '', 'Recovery evidence changed', String(p.current_evidence || 'unknown').replace(/_/g, ' '));
      case 'incident_opened': return out('INCIDENT', 'amber', 'Incident opened', p.quality ? `evidence ${p.quality}` : '');
      case 'incident_cleared': case 'incident_resolved': return out('CLEARED', 'green', 'Incident cleared', p.clear_reason ? String(p.clear_reason).replace(/_/g, ' ') : '');
      case 'evidence_changed': return {...out('EVIDENCE', '', 'Incident evidence changed', ''), routine: true};
      case 'capacity_plan_created': case 'capacity_plan_updated': return out('PLAN', 'blue', `Capacity plan ${e.kind.endsWith('created') ? 'recorded' : 'updated'} · ${p.owner || 'owner unknown'}`, p.version ? `version ${p.version}` : '');
      case 'operator_attested_terminal': case 'action_history_closed': return out('CLOSED', '', 'Action history closed by an operator', p.reason || '');
      default: return out(String(e.kind || 'EVENT').toUpperCase().replace(/_/g, ' '), '', String(p.state || e.kind || 'event').replace(/_/g, ' '), e.source_kind || '');
    }
  }
  /* ------------------------------------------------------------------------------------------
   * The Journal's vocabulary (DESIGN.md §2.3 "History"), shared by Now and Journal. Rows are the
   * unified journal's (GET /api/journal?source=…): {id, at, source, actor, kind, summary, entities,
   * verification, decision, action_id, incident_id, raw}. Pure functions; no DOM, no fetch.
   * ------------------------------------------------------------------------------------------ */
  const SOURCES = [['control', 'Control'], ['recovery', 'Recovery'], ['coordination', 'Coordination'], ['lane', 'Lane'],
    ['overflow', 'Overflow'], ['firecracker', 'Firecracker'], ['policy', 'Policy'], ['access', 'Access'], ['releases', 'Releases']];
  const SOURCE_LABEL = Object.fromEntries(SOURCES);
  /* Incident kinds in the Jobs "why waiting" vocabulary (DESIGN.md §2.3). */
  const KIND_WORD = {selector_unsatisfiable: 'Unsatisfiable', pool_offline: 'Offline pool', pickup_unobserved: 'Not picked up',
    pool_saturated: 'Pool under pressure', agent_silent: 'Agent silent', recovery_pickup_missing: 'Not picked up',
    scheduler_content_untrusted: 'Runner content changed', capacity_single_host: 'Single-host pool'};
  const kindWord = kind => KIND_WORD[kind] || definition(kind)[2];
  const shortAction = v => typeof v === 'string' && v.length >= 6 ? 'a-' + v.slice(0, 6) : String(v ?? '');
  const shortIncident = v => typeof v === 'string' && v.length >= 4 ? 'inc-' + v.slice(0, 4) : String(v ?? '');
  const STARTS = new Set(['start_vm', 'start_service']);
  /* An action row's summary is "<what> · <state>"; the state is carried by the verification glyph. */
  const rowTitle = row => String(row?.summary || '').split(' · ')[0];
  const rowState = row => String(row?.summary || '').split(' · ').slice(1).join(' · ');
  const isActionRow = row => String(row?.id || '').startsWith('action:');
  const seqOf = row => Number(String(row?.id || '').split(':')[1]) || 0;   // event:<seq>: the journal's own order
  /* What is known of an action's outcome, in its own verb's words. */
  function outcomeWord(verb, verification, fallback = '') {
    if (verification === 'refused') return 'refused';
    if (verification === 'failed') return 'did not happen';
    const start = STARTS.has(verb) || String(verb || '').startsWith('guarded');
    if (verification === 'verified') return verb === 'drain' ? 'stopped, confirmed' : verb === 'resume' ? 'back in service, confirmed' : start ? 'online, confirmed' : 'confirmed';
    if (verification === 'pending') return verb === 'drain' ? 'not confirmed stopped' : verb === 'resume' ? 'not confirmed back in service' : start ? 'not observed' : 'not confirmed';
    return fallback;
  }
  /* An entity chip's label: identifiers in their short forms (a-52c9b7, inc-121f, PR #1352). */
  function entityLabel(e) {
    const v = String(e?.id ?? '');
    switch (e?.kind) {
      case 'action': return shortAction(v);
      case 'incident': return 'incident';
      case 'request': return 'request';
      case 'hold': return /^[0-9a-f]{8,}$/.test(v) ? 'c-' + v.slice(0, 4) : v;
      case 'pr': { const m = /^(.+)#(\d+)$/.exec(v); return m ? `PR #${m[2]}` : v; }
      case 'run': return 'run ' + v;
      case 'plan': return 'plan';
      default: return v;
    }
  }
  /* An action's lifecycle: what each recorded step said, then what is still unobserved.
   * `rows` are the unified rows filtered to the action (its lifecycle events and its own row). */
  function lifecycle(action, rows, {busy = null} = {}) {
    const a = action || {}, verb = a.action, owner = a.evidence?.owner || a.evidence?.owner_role || 'the owning';
    const steps = [];
    const mark = (at, text, tone = 'done') => steps.push({at, text, tone});
    for (const r of [...list(rows)].filter(r => !isActionRow(r)).sort((x, y) => (x.at || 0) - (y.at || 0) || seqOf(x) - seqOf(y))) {
      const k = r.kind;
      if (k === 'control_request_observed') mark(r.at, `requested by ${r.actor || a.actor || 'unknown'}`);
      else if (k === 'control_queued_volatile') mark(r.at, `queued for the ${owner} agent`);
      else if (k === 'control_offered_unacknowledged') mark(r.at, `offered to ${owner} agent`);
      else if (k === 'agent_result_observed') mark(r.at, verb === 'drain' ? 'agent acknowledged' : STARTS.has(verb) ? 'agent reported boot' : 'agent reported');
      else if (/refused|denied/.test(k || '')) mark(r.at, rowTitle(r).toLowerCase(), 'refused');
      else if (r.raw && /^(guarded|supervisor)_/.test(k || '')) mark(r.at, eventLine(r.raw).title.replace(/^./, c => c.toLowerCase()));
      else mark(r.at, rowTitle(r).replace(/^./, c => c.toLowerCase()));
    }
    if (!steps.length && a.created_at) mark(a.created_at, `requested by ${a.actor || 'unknown'}`);
    const v = a.verification || {}, level = v.level;
    if (['coordination', 'access'].includes(a.transport)) return steps;
    if (STOPPED.has(a.state) && !['service_restored', 'pickup_verified'].includes(level)) {
      mark(null, Object.hasOwn(delivery, a.state) ? delivery[a.state] : String(a.state || '').replace(/_/g, ' '), 'refused');
      return steps;
    }
    if (STARTS.has(verb) || a.transport === 'guarded_v2') {
      // The journal row is verified when the snapshot already shows the runner online (journal_view's rule).
      const online = ['service_restored', 'pickup_verified'].includes(level) || list(rows).some(r => isActionRow(r) && r.verification === 'verified');
      const pickup = level === 'pickup_verified' || v.pickup_status === 'eligible_pickup_observed';
      mark(null, `runner online: ${online ? 'observed' : 'not observed'}`, online ? 'done' : 'pending');
      mark(null, `independent pickup: ${pickup ? 'observed' : 'not observed'}`, pickup ? 'done' : 'pending');
    } else if (verb === 'drain') {
      const done = list(rows).some(r => isActionRow(r) && r.verification === 'verified');
      mark(null, done ? 'stopped, confirmed' : `not confirmed stopped${busy === true ? ': runner busy at last probe' : busy === false ? ': runner idle at last probe' : ''}`, done ? 'done' : 'pending');
    } else if (verb === 'resume') {
      const done = list(rows).some(r => isActionRow(r) && r.verification === 'verified');
      mark(null, done ? 'back in service, confirmed' : 'not confirmed back in service', done ? 'done' : 'pending');
    }
    return steps;
  }
  /* Routine supervisor checks ("considered, refused, nothing to do") and evidence refreshes are
   * counted, not listed one by one. */
  const routine = row => (row?.kind === 'supervisor_considered' && !!eventLine(row.raw || {kind: row.kind}).routine) || row?.kind === 'evidence_changed';

  /* Up to `want` rows of one unified-journal question. A page can end short (scan_limited, or truncated
     at 1 MiB) with a next_cursor, so a view that needs N rows follows the cursor, at most maxPages times.
     params: the query (repeat entity= by passing [['entity', a], ['entity', b]] or a comma list). */
  async function journalRows(get, params, want, maxPages = 4) {
    const rows = [], incomplete = [];
    let cursor = '', pages = 0;
    do {
      const q = new URLSearchParams(params);
      if (cursor) q.set('cursor', cursor);
      const d = await get('/api/journal?' + q);
      rows.push(...list(d?.rows)); incomplete.push(...list(d?.incomplete));
      cursor = d?.next_cursor || ''; pages += 1;
    } while (cursor && rows.length < want && pages < maxPages);
    return {rows: rows.slice(0, want), incomplete, more: !!cursor || rows.length > want};
  }

  root.CIFleetOperations = {parseRoute, createController, validate, id, eventLine, journalRows,
    definition, delivery, headlineOf, physicalHosts, eligible,
    SOURCES, SOURCE_LABEL, kindWord, shortAction, shortIncident, rowTitle, rowState, isActionRow, outcomeWord, entityLabel, lifecycle, routine};
})(typeof window !== 'undefined' ? window : globalThis);
