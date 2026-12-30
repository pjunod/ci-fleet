/* Forgejo artifact storage (Settings › Storage). Operations go through the console's review sheet. */
(function(root){
  'use strict';

  const path = '/api/artifact-storage';
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]
  ));
  const known = value => typeof value === 'number' && Number.isFinite(value);
  const count = value => known(value) ? value.toLocaleString() : 'Unknown';
  const money = value => known(value) ? value.toLocaleString([], {style:'currency', currency:'USD'}) : 'Unavailable';
  const month = value => known(value) ? new Date(value * 1000).toLocaleDateString([], {year:'numeric', month:'long', timeZone:'UTC'}) : '';
  const timestamp = value => known(value) ? new Date(value * 1000).toLocaleString() : 'Unknown';
  const bytes = value => {
    if (!known(value)) return 'Unknown';
    if (value < 1024) return `${count(value)} B`;
    const unit = Math.min(Math.floor(Math.log(value) / Math.log(1024)), 5);
    return `${(value / 1024 ** unit).toLocaleString([], {maximumFractionDigits:2})} ${['B','KiB','MiB','GiB','TiB','PiB'][unit]}`;
  };
  const freshness = evidence => !known(evidence?.observed_at) ? 'No observation' :
    `${evidence.freshness === 'fresh' ? 'Observed' : 'Stale · observed'} ${timestamp(evidence.observed_at)}`;
  const row = (label, value) => `<dt>${esc(label)}</dt><dd>${esc(value)}</dd>`;
  const facts = rows => `<dl class="st-facts">${rows}</dl>`;
  const note = (text, warn) => `<p class="st-note${warn ? ' st-o' : ''}">${text}</p>`;
  const section = (label, title, body) => `<section class="st-sec" aria-label="${label}"><div class="st-sechead"><h2 class="lbl">${title}</h2></div>${body}</section>`;
  const labels = {verify:'Verify S3 inventory', pause:'Pause copy', resume:'Resume copy'};
  const checkStates = {ok:'Reachable', error:'Check failed', interrupted:'Check interrupted',
    running:'Checking S3…', 'never checked':'Awaiting first check'};
  const migrationStates = {running:'Copying', pausing:'Pausing after the current object', paused:'Paused',
    interrupted:'Interrupted at the last checkpoint', complete:'Copy complete', failed:'Copy incomplete'};

  const receiptIssues = {
    receipt_incomplete:'The copy receipt reports incomplete verification.',
    totals_unavailable:'Expected copy totals are unavailable.',
    totals_mismatch:'Verified objects or bytes differ from the expected copy totals.',
    totals_conflict:'The owner supplied conflicting expected totals for this copy receipt.',
    duplicate_destination:'The copy receipt includes a duplicate S3 destination.',
  };

  function createController(get, changed) {
    const state = {data:null, error:null, loading:false};
    async function poll() {
      if (state.loading) return;
      state.loading = true;
      const controller = new root.AbortController();
      const timer = setTimeout(() => controller.abort(), 8000);
      try {
        const data = await get(path, {signal:controller.signal});
        if (data?.schema_version !== 1 || !data.verification || !data.cost) throw Error('Incompatible artifact storage data');
        state.data = data;
        state.error = null;
      } catch (error) {
        state.error = error.message;
      } finally {
        clearTimeout(timer);
        state.loading = false;
        changed();
      }
    }
    return {state, poll};
  }

  function control(state, action) {
    if (state.error || !state.data) return null;
    const migration = state.data.migration;
    if (action === 'verify') {
      if (!state.data.verification.available || state.data.verification.state === 'running') return null;
      return {
        title:labels.verify, confirm:'Request verification', path:`${path}/verify`, reasonRequired:true,
        reasonLabel:'Reason (required, recorded in the audit log)',
        desc:'List objects in the dedicated S3 artifact prefix and total their sizes.',
        body:reason => ({reason}), done:() => 'Verification requested.',
      };
    }
    if (!['pause','resume'].includes(action) || !migration?.actions?.includes(action)) return null;
    const {operation_id, revision} = migration;
    return {
      title:labels[action], confirm:labels[action], path:`${path}/${action}`, reasonRequired:true,
      reasonLabel:'Reason (required, recorded in the audit log)',
      desc: action === 'pause'
        ? `Pause copy ${operation_id} at the next durable object boundary.`
        : `Resume the approved copy ${operation_id} from its durable checkpoint.`,
      body:reason => ({operation_id, revision, reason}),
      done:result => migrationStates[result.state] || 'Accepted by the copy owner.',
    };
  }

  function button(state, action, restricted) {
    if (!control(state, action)) return '';
    return `<button type="button" class="btn" data-act="artifact-storage-control" data-action="${action}"${restricted ? ' disabled' : ''}>${labels[action]}</button>`;
  }

  function migrationSection(state, restricted) {
    const {migration, owner_error:ownerError} = state.data;
    if (!migration) return section('Copy migration', 'Copy migration', note(esc(ownerError || 'No copy status published.')));
    const {copied, already_verified:verified, issues, total_objects:total} = migration;
    const done = known(copied) && known(verified) ? copied + verified : null;
    const progress = known(done) && known(total) && total > 0
      ? `<progress class="artifact-copy-progress" aria-label="Verified objects" value="${Math.min(done,total)}" max="${total}"></progress>` : '';
    const owner = migration.ownership === 'managed' ? 'Managed copy' : 'Coordinator-owned copy · observation only';
    const awaitingWorker = migration.ownership === 'managed' && migration.state === 'running' && !migration.worker_attached;
    const status = awaitingWorker ? 'Awaiting copy worker' : migrationStates[migration.state] || 'Unknown';
    return section('Copy migration', 'Copy migration', `
      ${note(`${esc(freshness(migration))} · ${esc(owner)}`, migration.freshness !== 'fresh')}
      ${facts(`${row('State', status)}${row('Verified objects', `${count(done)}${known(total) ? ` of ${count(total)}` : ''}`)}
      ${row('Verified bytes', `${bytes(migration.verified_bytes)}${known(migration.total_bytes) ? ` of ${bytes(migration.total_bytes)}` : ''}`)}
      ${row('Copied', count(copied))}${row('Already verified', count(verified))}${row('Issues', count(issues))}
      ${migration.operation_id ? row('Operation', migration.operation_id) : ''}`)}
      ${progress}
      ${Object.hasOwn(receiptIssues, migration.receipt_issue) ? note(receiptIssues[migration.receipt_issue], true) : ''}
      ${migration.ownership === 'managed' && ['paused','interrupted'].includes(migration.state) && !migration.worker_attached
        ? note('The copy owner must reconnect the exact worker before an operator can resume.', true) : ''}
      ${ownerError ? note(esc(ownerError), true) : ''}
      <div class="btnrow">${button(state,'pause',restricted)}${button(state,'resume',restricted)}</div>`);
  }

  function render(state, who) {
    const data = state.data;
    if (!data) return `<div class="artifact-storage">${note(state.error ? esc(state.error) : 'Loading storage status…', !!state.error)}</div>`;
    const {active_backend:active, backend_evidence:backend, verification, cost} = data;
    const restricted = who && (!who.can_write || who.address_allowed === false);
    const billing = cost.billing || {}, estimate = cost.estimate;
    const health = verification.state === 'ok' && verification.freshness !== 'fresh' ? 'Last check succeeded' :
      checkStates[verification.state] || 'Unknown';
    const lastSuccess = timestamp(verification.observed_at);
    const backendName = {local:'Forgejo local disk', s3:'Amazon S3'}[active] || 'Unknown';
    const warning = state.error ? note(`Refresh failed. Showing the last response. ${esc(state.error)}`, true) :
      restricted ? note('This operator connection has read-only access.') : '';
    return `<div class="artifact-storage">${warning}
      ${section('Storage health', 'Storage health', `
        ${facts(`${row('Active Forgejo backend', backendName)}${row('Target S3 bucket', data.bucket)}${row('Region', data.region)}
        ${row('S3 prefix check', health)}
        ${row('Last successful check', verification.freshness === 'stale' ? `Stale · ${lastSuccess}` : lastSuccess)}
        ${row('Last attempt', timestamp(verification.last_attempt_at))}
        ${row('S3 objects', count(verification.objects))}${row('S3 bytes', bytes(verification.bytes))}`)}
        ${note(esc(freshness(backend)), backend?.freshness === 'stale')}
        ${verification.error ? `<p class="st-note st-o" role="status">${esc(verification.error)}</p>` : ''}
        ${verification.available ? '' : note('The read-only S3 inventory provider is unavailable on this collector.')}
        <div class="btnrow">${button(state,'verify',restricted)}</div>`)}
      ${migrationSection(state,restricted)}
      ${section('Overflow budget', 'Overflow budget', `
        ${facts(`${row('Monthly budget', money(cost.monthly_budget_usd))}${row('AWS allocation tag', cost.allocation_tag)}
        ${row('AWS Budgets actual', money(billing.actual))}${row('AWS Budgets forecast', money(billing.forecast))}
        ${row('CI Fleet VM-only estimate', money(estimate?.cost))}`)}
        ${note(`${esc(billing.period || '')} · ${esc(freshness(billing))}. AWS billing can lag usage.`, billing.freshness === 'stale')}
        ${note(`${esc([month(estimate?.month_start), freshness(estimate)].filter(Boolean).join(' · '))}. Uses VM-hours and configured rates. Storage and transfer are excluded.${estimate?.uncosted_hours > 0 ? ` ${esc(count(estimate.uncosted_hours))} VM-hours lack a rate.` : ''}`, estimate?.freshness === 'stale')}
        <p class="st-note">VM spend and its ceiling: <a href="#capacity/overflow">Capacity › Overflow</a>.</p>`)}
    </div>`;
  }

  root.CIFleetArtifactStorage = {createController, control, render, labels};
})(typeof window !== 'undefined' ? window : globalThis);
