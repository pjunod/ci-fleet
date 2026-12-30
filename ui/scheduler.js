'use strict';
(() => {
const tabs = {overview:'Dispatch', jobs:'Jobs', hosts:'Hosts', operations:'Operations'};
// The poller waits 10 seconds after each run. Keep aging reports visible as historical evidence.
const reportMaxAge = 60;
const size = 15;
const actions = {enable:'Enable', disable:'Disable', drain:'Drain', resume:'Resume drain', enroll:'Enroll', remove:'Remove enrollment',
  prefer:'Request host', clear:'Clear host request'};
const outcome = {completed:'Ran on preferred host',preferred_unavailable:'Preferred host lost capacity',
  preferred_ineligible:'Attempt no longer eligible',preference_cleared:'Host request cleared'};
const decisions = {no_capacity:'No admissible capacity', would_dispatch:'Would dispatch',
  completed:'Completed', reserving:'Reserving', preferred_unavailable:'Preferred host unavailable',
  preferred_ineligible:'Preferred attempt ineligible'};
const attemptFields = ['repo', 'repo_id', 'job_id', 'run_id', 'attempt'];

function parse(hash) {
  const match = /^#scheduler(?:\/(overview|jobs|hosts|operations)(?:\/([A-Za-z0-9_.-]{1,64}))?)?$/.exec(hash);
  return match ? {name:'scheduler', tab:match[1] || 'overview', host:match[2] || ''} : null;
}
const exact = job => job && job.repo && attemptFields.slice(1).every(key => Number.isSafeInteger(job[key]) && job[key] > 0)
  ? Object.fromEntries(attemptFields.map(key => [key, job[key]])) : null;
const matchesAttempt = (evidence, job) => evidence && exact(job) && attemptFields.every(key => job[key] === evidence[key]);
const rowId = job => JSON.stringify([job.repo, job.run_id, job.job_id, job.attempt, job.task_id]);
const key = job => encodeURIComponent(rowId(job));
const resources = r => r ? `${r.vcpus} vCPU · ${r.memory_mib} MiB · ${(r.disk_bytes / 2 ** 30).toFixed(1)} GiB` : '—';

const monotonicNow = () => globalThis.performance?.now() ?? Date.now();
const collectorNow = state => {
  if (!Number.isFinite(state.view?.now)) return null;
  const elapsed = Number.isFinite(state.viewStartedAt) ? (monotonicNow() - state.viewStartedAt) / 1000 : 0;
  return state.view.now + Math.max(0, elapsed);
};
const reportAge = state => {
  const now = collectorNow(state);
  return now !== null && Number.isFinite(state.view?.received) ? Math.max(0, now - state.view.received) : null;
};
const freshOffer = (state, host) => host?.health === 'reachable' && host.valid_until > collectorNow(state);
const actionsRequiringOffer = new Set(['enable', 'resume', 'enroll', 'remove', 'prefer']);
function commandReady(state, command) {
  const age = reportAge(state);
  const controller = state.view?.controller;
  if (state.view?.configured !== true || state.error || age === null || age > reportMaxAge ||
      !Number.isSafeInteger(controller?.generation)) return false;
  if (!command) return true;
  if (command.generation !== controller.generation) return false;
  return !actionsRequiringOffer.has(command.action) ||
    freshOffer(state, controller.hosts.find(host => host.name === command.host));
}

function create(get, onChange) {
  const state = {view:null, error:null, query:'', filterHost:'', select:'', running:0, queued:0, blocked:0,
    finished:null, previous:[], cursor:'', finishError:null, finishRequest:0, review:null};
  let viewRequest = 0;
  return {
    state,
    forgetView() {
      ++viewRequest;
      state.view = null;
      state.error = null;
      state.review = null;
      state.unknown = false;
    },
    async poll(tab) {
      const request = ++viewRequest;
      const startedAt = monotonicNow();
      const watch = get('/api/scheduler', tab === 'overview' || tab === 'operations').then(view => {
        if (request === viewRequest) {
          state.view = view;
          state.viewStartedAt = startedAt;
          state.error = null;
        }
      }).catch(() => {
        if (request === viewRequest) state.error = 'Scheduler evidence is unavailable.';
      });
      const history = tab === 'jobs' ? this.history() : Promise.resolve();
      await Promise.all([watch, history]);
    },
    async history() {
      const request = ++state.finishRequest;
      const parameters = new URLSearchParams({limit:String(size), q:state.query.trim(), window:"history"});
      if (state.cursor) parameters.set('cursor', state.cursor);
      if (state.filterHost) parameters.set('host', state.filterHost);
      try {
        const page = await get('/api/finished?' + parameters);
        if (request === state.finishRequest) {state.finished = page; state.finishError = null;}
      } catch (error) {
        if (request === state.finishRequest) state.finishError = 'Finished job history is unavailable.';
      }
    },
    filter(text, host = '') {
      Object.assign(state,{query:text, filterHost:host, running:0, queued:0, blocked:0, cursor:'', previous:[], finished:null});
      onChange();
      return this.history().then(onChange);
    },
    page(group, step) {
      if (group !== 'finished') { state[group] = Math.max(0, state[group] + step); onChange(); return Promise.resolve(); }
      if (step > 0 && state.finished?.next_cursor) {
        state.previous.push(state.finished.cursor);
        state.cursor = state.finished.next_cursor;
      } else if (step < 0 && state.previous.length) {
        state.cursor = state.previous.pop();
      } else return Promise.resolve();
      state.finished = null;
      onChange();
      return this.history().then(onChange);
    }
  };
}

function render(route, state, snapshot, helpers) {
  const {esc, dur, fmtStamp, hostMeters, repoUrl} = helpers;
  const data = state.view?.controller;
  const hosts = data?.hosts || [];
  const measurements = new Map((snapshot?.hosts || []).map(host => [host.name,host]));
  const hostIds = new Set([...hosts.map(host => host.name), ...measurements.keys()]);
  const aliases = new Map();
  for (const row of measurements.values()) {
    for (const name of row.host_names || []) {
      if (!aliases.has(name)) aliases.set(name,row.name);
      else if (aliases.get(name) !== row.name) aliases.set(name,null);
    }
  }
  const hostId = name => hostIds.has(name) ? name : aliases.get(name) || name;
  const hostName = name => {
    const row = measurements.get(name);
    const agent = snapshot?.agents?.[row?.metrics_agent];
    return agent?.role === 'host' && hostId(agent.host) === name ? agent.host : name;
  };
  const age = reportAge(state);
  const stale = age !== null && age > reportMaxAge;
  const openForCommands = commandReady(state);
  const current = openForCommands ? data : null;
  const nav = Object.entries(tabs).map(([tab,label]) => `<a class="btn" href="#scheduler/${tab}" ${route.tab === tab ? 'aria-current="page"' : ''}>${label}</a>`).join('');
  const status = state.error || (!state.view ? 'Connecting to scheduler' : !state.view.configured ? 'Firecracker controller channel is unconfigured'
    : !data || age == null ? 'Awaiting the first authenticated controller report'
    : stale ? `Controller report is stale · received ${dur(age)} ago` : `Controller report received ${dur(age)} ago`);
  const header = `<header class="scheduler-heading"><h1>Dynamic scheduler</h1>
    <p class="dim">${esc(state.view?.repo || 'Firecracker dispatch')}</p></header>
    <nav class="scheduler-tabs scheduler-navigation" aria-label="Scheduler tabs">${nav}</nav>
    <p class="scheduler-status ${state.error || stale ? 'warnbox' : 'dim'}" role="status">${esc(status)}</p>`;
  const table = (title, headers, rows, empty) => rows.length
    ? `<div class="tablewrap"><table class="tbl min620" aria-label="${esc(title)}"><thead><tr>${headers.map(h => `<th scope="col">${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`
    : `<p class="empty">${esc(empty)}</p>`;
  const inHost = job => hostId((matchesAttempt(current?.lease,job) && current.lease.host)
    || (current?.decision?.status === "completed" && matchesAttempt(current.decision,job) && current.decision.host) || job.host
    || snapshot?.runners?.find(r => r.name === job.runner)?.host || '');
  const hostLink = name => hostIds.has(name)
    ? `<a href="#scheduler/hosts/${esc(encodeURIComponent(name))}">${esc(hostName(name))}</a>` : esc(name || '—');
  const pullByRun = new Map();
  for (const pull of snapshot?.prs || []) {
    if (!pull.repo || !Number.isSafeInteger(pull.number) || pull.number <= 0) continue;
    for (const run of pull.runs || []) {
      if (!Number.isSafeInteger(run.run_id) || run.run_id <= 0) continue;
      const id = JSON.stringify([pull.repo, run.run_id]);
      if (!pullByRun.has(id)) pullByRun.set(id, pull.number);
      else if (pullByRun.get(id) !== pull.number) pullByRun.set(id, null);
    }
  }
  const pullNumber = job => {
    const explicit = /^#([1-9][0-9]{0,8})$/.exec(job.pr || '');
    return explicit ? Number(explicit[1]) : pullByRun.get(JSON.stringify([job.repo,job.run_id]));
  };
  const fleetJobs = snapshot?.jobs || {};
  const running = fleetJobs.running || [];
  const queued = fleetJobs.waiting || [];
  const blocked = fleetJobs.blocked || [];
  const verifiedQueued = (fleetJobs.waiting || []).filter(job => exact(job) && job.repo === state.view?.repo && !job.task_id && !matchesAttempt(current?.lease,job));
  const currentOffer = h => openForCommands && freshOffer(state, h);
  const offer = h => {
    if (!h) return '—';
    if (!openForCommands) return 'Current offer unavailable';
    if (!h.enrolled || !h.enabled || h.drain !== 'none' || data.mode !== 'enabled') return 'Admission held';
    if (!currentOffer(h)) return 'Offer unavailable or expired';
    if (data.lease) return h.available ? `Waiting for fleet slot · Offer ${resources(h.available)}` : 'Waiting for fleet slot';
    return h.available ? resources(h.available) : 'No admissible capacity reported';
  };
  const attemptLink = entry => {
    const observed = [...running, ...queued, ...blocked, ...(snapshot?.finished || [])]
      .find(job => matchesAttempt(entry, job) && Number.isSafeInteger(job.run_index));
    const base = observed && repoUrl(entry.repo);
    const run = base ? `<a href="${esc(base + '/actions/runs/' + observed.run_index)}">Run #${esc(observed.run_index)}</a>`
      : `Run ID ${esc(entry.run_id)}`;
    return `${esc(entry.repo)} · ${run} · job #${esc(entry.job_id)} · attempt ${esc(entry.attempt)}${entry.host ? ` · ${hostLink(entry.host)}` : ''}`;
  };
  function renderDispatch() {
    if (!data) return `<section class="scheduler-section"><h2>Dispatch</h2><p class="empty">Dispatch mode, lease, placement decisions and host offers are unavailable.</p></section>`;
    const {lease, decision, preference, manual_outcome:manual} = data;
    const summary = [
      ['Dispatch mode', data.mode === 'enabled' ? 'Enabled' : 'Disabled'],
      ['Controller generation', esc(data.generation)],
      ['Active lease', lease ? `${lease.phase === 'reclaiming' ? 'Reclaiming' : 'Reserved'} · ${attemptLink(lease)}` : 'No active lease reported'],
      ['Latest placement decision', decision ? `${esc(decisions[decision.status] || decision.status)} · ${attemptLink(decision)}` : 'No decision reported'],
      ['Preferred host', preference ? attemptLink(preference) : state.view?.audit_access ? 'No host request recorded' : 'Sign in with scheduler permissions to view host requests'],
    ];
    if (manual) summary.push(['Latest host request outcome', `${esc(outcome[manual.status] || manual.status)} · ${attemptLink(manual)}`]);
    return `<section class="scheduler-section"><h2>Dispatch</h2>
      ${!openForCommands ? '<p class="dim">Last reported controller state.</p>' : ''}
      <dl class="catalog-details">${summary.map(([label,value]) => `<dt>${label}</dt><dd>${value}</dd>`).join('')}</dl></section>`;
  }
  const control = (action, host, disabled = false) => `<button class="btn" type="button" data-act="scheduler-command" data-command="${action}" data-host="${esc(host)}" ${disabled ? 'disabled' : ''}>${esc(actions[action])}</button>`;

  function renderHost() {
    const names = [...hostIds];
    names.sort((left, right) => hostName(left).localeCompare(hostName(right)));
    const requested = hostId(route.host);
    const selected = hostIds.has(requested) ? requested : names[0];
    const sample = measurements.get(selected);
    const owner = hosts.find(h => h.name === selected);
    const rows = names.map(name => {
      const h = hosts.find(worker => worker.name === name);
      return `<tr data-key="scheduler-host-${esc(name)}"><th scope="row">${hostLink(name)}</th>
        <td>${esc(h?.health || 'No Firecracker owner')}</td><td>${h?.enrolled ? (h.enabled ? 'Enabled' : 'Disabled') : '—'}</td>
        <td>${esc(h?.drain || '—')}</td><td>${esc(offer(h))}</td>
        <td>${running.filter(job => inHost(job) === name).length}</td></tr>`;
    });
    const detail = selected ? `<section><h2>${esc(hostName(selected))}</h2>
      ${sample?.metrics ? hostMeters(sample.metrics) : '<p class="dim">No current host measurements.</p>'}
      ${owner ? `<p class="small dim">Pinned owner · offer expiry ${esc(owner.valid_until ? fmtStamp(owner.valid_until) : 'unavailable')}</p>` : ''}
      ${data?.lease?.host === selected ? `<p>Firecracker lease ${esc(data.lease.phase)} for run #${esc(data.lease.run_id)} · attempt ${esc(data.lease.attempt)}</p>` : ''}
      <button type="button" class="btn" data-act="scheduler-host-jobs" data-host="${esc(selected)}">View host jobs</button></section>` : '';
    return `<div class="stack"><h2>Hosts</h2>${table('Scheduler hosts', ['Host','Owner','Admission','Drain','Admissible now','Running jobs'],
      rows,'No hosts have reported.')}${detail}</div>`;
  }

  function renderOperations() {
    const rows = hosts.map(h => {
      const unavailable = !currentOffer(h);
      const active = data.lease?.host === h.name;
      const buttons = h.enrolled
        ? [h.enabled ? control('disable',h.name,!openForCommands) : control('enable',h.name,unavailable),
          h.drain === 'none' ? control('drain',h.name,!openForCommands) : control('resume',h.name,unavailable),
          control('remove',h.name,unavailable || active || h.drain !== 'drained')].join(' ')
        : control('enroll',h.name,unavailable);
      return `<tr data-key="scheduler-offer-${esc(h.name)}"><th scope="row">${hostLink(h.name)}
        <div class="dim small">${esc(h.health)}</div></th>
        <td>${h.enrolled ? (h.enabled ? 'Enabled' : 'Disabled') : 'Preprovisioned'}</td><td>${esc(h.drain)}</td>
        <td>${esc(offer(h))}<div class="dim small">${currentOffer(h) ? 'Expires ' + esc(fmtStamp(h.valid_until)) : ''}</div></td>
        <td><div class="scheduler-host-actions">${buttons}</div></td></tr>`;
    });
    const history = (state.view?.operations || []).map(op => `<tr data-key="scheduler-op-${esc(op.id)}"><td>${esc(actions[op.action])} ${esc(op.host || '')}
      ${op.attempt ? `· ${esc(op.attempt.repo)} run #${esc(op.attempt.run_id)} / attempt ${esc(op.attempt.attempt)}` : ''}
      <div class="small dim mono">${esc(op.id)}</div></td><td>${esc(op.actor)}</td><td>${esc(fmtStamp(op.created))}</td><td>${esc(op.status)}</td><td>${esc(outcome[op.placement] || op.reason || 'Waiting for controller')}</td></tr>`);
    const draft = state.review;
    const reviewCurrent = draft && commandReady(state, draft);
    const placementHosts = hosts.filter(h => h.enrolled && h.enabled && h.drain === 'none' && currentOffer(h));
    return `<div class="stack"><section class="scheduler-section"><h2>Host offers and operations</h2>
      ${table('Host operations',['Host','Admission','Drain','Admissible now','Review operation'],rows,'No controller host inventory.')}
      ${!hosts.length ? '<p><a href="#fleet">Open runner inventory</a></p>' : ''}</section>
    <section><h2>Queued job placement</h2>
    ${openForCommands && verifiedQueued.length && placementHosts.length ? `<form id="scheduler-placement" class="filters">
      <label>Attempt <select name="job">${verifiedQueued.map(job => `<option value="${esc(key(job))}" ${state.select === key(job) ? 'selected' : ''}>${esc(job.repo)} · ${esc(job.name)} · #${esc(job.run_index || job.run_id)} · attempt ${esc(job.attempt)}</option>`).join('')}</select></label>
      <label>Preferred host <select name="host">${placementHosts.map(h => `<option value="${esc(h.name)}">${esc(hostName(h.name))} · ${h.enabled && h.drain === 'none' ? esc(h.health) : 'held'}</option>`).join('')}</select></label>
      <button class="btn" type="submit" ${openForCommands ? '' : 'disabled'}>Review host request</button></form>` : `<p class="empty">${!openForCommands ? 'Placement requests require a current controller report.' :
        !verifiedQueued.length ? 'No exact queued attempts in the configured pool.' : 'No enrolled host has a current offer for new placements.'}</p>`}
      ${data?.preference ? `<p>Requested host ${hostLink(data.preference.host)} for ${esc(data.preference.repo)} run #${esc(data.preference.run_id)} · attempt ${esc(data.preference.attempt)}
      <button type="button" class="btn" data-act="scheduler-clear" ${openForCommands ? '' : 'disabled'}>Clear host request</button></p>` : ''}</section>
      ${draft ? `<section class="panel pad" aria-label="Operation review"><h2>Review ${esc(actions[draft.action])}</h2><p>${esc(draft.host || '')}
        ${draft.attempt ? ` · ${esc(draft.attempt.repo)} #${esc(draft.attempt.run_id)} · attempt ${esc(draft.attempt.attempt)}` : ''}
        · generation ${esc(draft.generation)}</p>
        <p class="dim small">The controller rechecks the request before applying it.</p>
        ${!reviewCurrent && !state.unknown ? '<p class="amber">The controller state or host offer changed. Review the operation again.</p>' : ''}
        <button class="btn" type="button" data-act="scheduler-submit" ${state.submitting || (!reviewCurrent && !state.unknown) ? "disabled" : ""}>${state.unknown ? 'Retry same request' : 'Submit request'}</button>
        <button class="btn" type="button" data-act="scheduler-dismiss">Close review</button>
        ${state.unknown ? '<p class="amber">Submission outcome unknown. Retry uses the same request ID.</p>' : ''}</section>` : ''}
      <section><h2>Operation history</h2>${table('Scheduler operations',['Operation','Actor','Requested','Outcome','Detail'],history,state.error || !state.view?.configured ? 'Scheduler operation history is unavailable.' :
        state.view?.audit_access ? 'No scheduler operations recorded.' : 'Sign in with scheduler permissions to view operation history.')}</section>
    </div>`;
  }
  function jobRows(jobs, group) {
    return jobs.flatMap(job => {
      const rowKey = key(job);
      let phase = group === 'running' ? 'Running' : group === 'queued' ? (job.reason || job.class || 'Queued')
        : group === 'blocked' ? (job.reason || job.class || 'Blocked') : job.status;
      if (group === 'queued' && matchesAttempt(current?.lease,job)) {
        phase = data.lease.phase === 'reclaiming' ? 'Reclaiming a previous allocation' : 'Reserved · awaiting pickup';
      } else if (group === 'queued' && matchesAttempt(current?.decision,job)) {
        phase = {no_capacity:'No admissible capacity',preferred_unavailable:'Preferred host unavailable'}[data.decision.status] || phase;
      }
      if (group === 'finished' && matchesAttempt(current?.lease,job)) phase += ' · cleanup pending';
      if (group === 'queued' && matchesAttempt(current?.manual_outcome,job))
        phase = outcome[data.manual_outcome.status] || phase;
      const base = repoUrl(job.repo);
      const run = job.run_index || job.run_id;
      const pull = pullNumber(job);
      const pullCell = !pull ? '<span class="dim" aria-label="No associated pull request">—</span>'
        : base ? `<a href="${esc(base + '/pulls/' + pull)}">#${esc(pull)}</a>` : `#${esc(pull)}`;
      const timing = group === 'finished' ? `${fmtStamp(job.stopped)} · ${dur(job.started && job.stopped ? job.stopped-job.started : null)}`
        : group === 'running' ? dur(job.elapsed, job.elapsed_exact) : dur(job.waited);
      const row = `<tr data-key="scheduler-job-${esc(rowKey)}"><th scope="row"><button class="link-button btn" type="button" data-act="scheduler-job" data-job="${esc(rowKey)}" aria-expanded="${state.select === rowKey}">${esc(job.name)}</button><div class="dim small">${esc(job.repo)}</div></th>
        <td>${base && Number.isSafeInteger(run) ? `<a href="${esc(base + '/actions/runs/' + run)}">#${esc(run)}</a>` : esc(run || '—')}<div class="dim small">Attempt ${esc(job.attempt || 'unknown')}</div></td>
        <td class="mono">${pullCell}${pull ? (helpers.effortForPr?.(job.repo, pull) || '') : ''}</td><td>${esc(phase)}</td><td>${hostLink(inHost(job))}</td><td>${esc(timing)}</td></tr>`;
      if (state.select !== rowKey) return [row];
      const preference = matchesAttempt(data?.preference,job) ? `Preferred host ${data.preference.host}` : '';
      return [row,`<tr data-key="scheduler-details-${esc(rowKey)}"><td colspan="6"><span class="small dim">${esc([job.workflow, ...(job.runs_on || []), preference].filter(Boolean).join(' · '))}</span>
        ${job.task_id ? ` <a href="#jobs/task/${esc(job.task_id)}">Job details</a>` : ''}
        ${verifiedQueued.includes(job) ? ' <a href="#scheduler/operations">Review placement</a>' : ''}</td></tr>`];
    });
  }
  function renderJobs() {
    const terms = state.query.toLowerCase().trim().split(/\s+/).filter(Boolean);
    const filter = job => {
      const host = inHost(job);
      if (state.filterHost && host !== hostId(state.filterHost)) return false;
      const pull = pullNumber(job);
      const searchable = [job.repo,job.name,job.run_index,job.run_id,'#'+(job.run_index || job.run_id),
        pull && `PR #${pull} ${pull}`,job.workflow,host,hostName(host),job.runner].join(' ').toLowerCase();
      return terms.every(term => searchable.includes(term));
    };
    const section = (group, label, dataRows) => {
      const history = group === 'finished';
      const rows = history ? dataRows : dataRows.filter(filter);
      const total = history ? state.finished?.total : rows.length;
      const page = history ? 0 : Math.max(0,Math.min(state[group] || 0,Math.ceil(rows.length/size)-1));
      const visible = history ? rows : rows.slice(page*size,(page+1)*size);
      const start = history ? state.finished?.start : visible.length ? page*size+1 : 0;
      const end = history ? state.finished?.end : Math.min(rows.length,(page+1)*size);
      const prev = history ? state.previous.length > 0 : page > 0;
      const next = history ? !!state.finished?.next_cursor : end < rows.length;
      return `<section aria-label="${label}"><div class="scheduler-table-header"><h2>${label} <span class="sub">${esc(total ?? '—')}</span></h2>
      <div class="small dim">${total ? esc(`${start}–${end} of ${total}`) : ''}
      <button class="btn" type="button" data-act="scheduler-page" data-group="${group}" data-step="-1" aria-label="Previous ${label.toLowerCase()} jobs" ${prev ? '' : 'disabled'}>‹</button>
      <button class="btn" type="button" data-act="scheduler-page" data-group="${group}" data-step="1" aria-label="Next ${label.toLowerCase()} jobs" ${next ? '' : 'disabled'}>›</button></div></div>
      ${table(label,['Job','Run / attempt','PR',group === 'queued' || group === 'blocked' ? 'Why it is waiting' : 'State','Host',history ? 'Finished / runtime' : group === 'running' ? 'Elapsed' : 'Wait'],
        jobRows(visible,group), history && !state.finished ? state.finishError || 'Loading finished jobs…' : 'No matching jobs.')}</section>`;
    };
    return `<div class="stack"><div class="filters"><label for="scheduler-filter">Filter jobs</label><input id="scheduler-filter" type="search" maxlength="256" placeholder="Job, PR, repository, run or runner" value="${esc(state.query)}">
      ${state.filterHost ? `<button class="btn" type="button" data-act="scheduler-host-jobs" data-host="">Host ${esc(hostName(hostId(state.filterHost)))} ×</button>` : ''}</div>
      ${section('running','Running',running)}${section('queued','Queued',queued)}${section('blocked','Blocked',blocked)}
      ${section('finished','Finished',state.finished?.items || [])}
      <p class="small dim">Finished covers the collector’s retained task history. Firecracker currently has one active lease fleet-wide.</p></div>`;
  }
  let content;
  if (route.tab === 'hosts') content = renderHost();
  else if (route.tab === 'jobs') content = renderJobs();
  else if (route.tab === 'operations') content = renderOperations();
  else content = renderDispatch() + renderOperations();
  return `<div class="scheduler-view">${header}${content}</div>`;
}

window.CIFleetScheduler = {commandReady,create,exact,key,parse,render};
})();
