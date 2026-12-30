/* The PR view's pure helpers: how a PR's jobs, path to merge and headline are drawn.
 * Loaded before app.js; tests/test_prs.py runs them under node. */
(function (root) {
  'use strict';
  // Forgejo job status -> the cell drawn for it. Each kind has its own icon, not only a colour.
  const KIND = { success: 'ok', running: 'run', waiting: 'wait', failure: 'fail', cancelled: 'fail', skipped: 'skip', blocked: 'todo' };
  const WORD = { ok: 'passed', run: 'running', wait: 'waiting for a runner', fail: 'failed', skip: 'skipped', todo: 'not started (needs pending)' };
  const ICON = {
    ok: 'M2.5 6.3l2.3 2.3 4.7-5', run: 'M4.2 2.8l4.6 3.2-4.6 3.2z', fail: 'M3.4 3.4l5.2 5.2M8.6 3.4l-5.2 5.2', skip: 'M3.5 6h5',
    wait: 'M6 3.4V6l1.7 1.1M6 1.6a4.4 4.4 0 1 0 0 8.8a4.4 4.4 0 1 0 0-8.8', todo: '',
    hold: 'M6 3v3.5', done: 'M2.5 6.3l2.3 2.3 4.7-5', now: 'M4.2 2.8l4.6 3.2-4.6 3.2z', bad: 'M3.4 3.4l5.2 5.2M8.6 3.4l-5.2 5.2',
  };
  const kindOf = status => KIND[status] || 'todo';

  // One column per stage of `needs`, jobs in the forge's order within a stage.
  function stripColumns(run) {
    const cols = [];
    for (const job of (run && run.jobs) || []) {
      const k = kindOf(job.status);
      (cols[job.stage] = cols[job.stage] || []).push({ name: job.name, kind: k, title: `${job.name} — ${WORD[k]}`, job });
    }
    return cols.filter(Boolean);
  }

  // Where a job's box goes: a job that ran (or runs) has a task, and ci-fleet's job page
  // (placement, resources, "Open logs in Forgejo"); one that has not started yet has
  // only its run, on the forge. `base` is the repository's forge URL, or '' if unknown.
  function jobLink(job, run, base) {
    if (job && job.task_id) return { href: `#jobs/task/${encodeURIComponent(job.task_id)}`, external: false };
    if (base && run && run.index) return { href: `${base}/actions/runs/${encodeURIComponent(run.index)}`, external: true };
    return null;
  }

  const COUNT_ORDER = [['ok', 'passed'], ['fail', 'failed'], ['run', 'running'], ['wait', 'waiting'], ['skip', 'skipped'], ['todo', 'to go']];
  function countsText(pr) {
    const n = {};
    for (const run of pr.runs || []) for (const job of run.jobs || []) { const k = kindOf(job.status); n[k] = (n[k] || 0) + 1; }
    return COUNT_ORDER.filter(([k]) => n[k]).map(([k, w]) => `${n[k]} ${w}`).join(' · ') || 'no jobs on the head commit';
  }

  // The four steps to merge, each done / now / bad / hold / todo.
  function rail(pr) {
    const st = pr.state, checks = pr.checks || {};
    const checksStep = checks.green ? 'done' : ['failed', 'unsatisfiable', 'offline', 'missing'].includes(st) ? 'bad' : 'now';
    // conflict: true / false / null (unknown — Forgejo reports every WIP: PR as unmergeable)
    const conflict = pr.conflict === true ? 'hold' : pr.conflict === false ? 'done' : 'todo';
    return [
      { label: 'Out of draft', k: pr.draft ? 'hold' : 'done' },
      { label: 'Required checks', k: checksStep },
      { label: 'No conflicts', k: conflict },
      { label: 'Merged', k: st === 'ready' ? 'now' : 'todo' },
    ];
  }

  function etaText(s) {
    if (s === null || s === undefined || !Number.isFinite(Number(s))) return '—';
    if (Number(s) < 60) return '< 1 min';
    const m = Math.round(Number(s) / 60);
    if (m < 90) return `~${m} min`;
    return `~${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
  }

  // The big words on the right of a PR card: {label, value, tone}.
  function headline(pr) {
    const f = (pr.focus && pr.focus.name) || '';
    switch (pr.state) {
      case 'running': return { label: pr.eta === null || pr.eta === undefined ? 'In CI' : 'Checks green in', value: pr.eta === null || pr.eta === undefined ? 'running' : etaText(pr.eta), tone: 'blue' };
      case 'no_checks': return { label: 'Waiting for', value: 'no runs', tone: 'dim' };
      case 'ready': return { label: 'Ready', value: 'mergeable', tone: 'green' };
      case 'draft_green': return { label: 'Checks', value: 'green', tone: 'green' };
      case 'conflict': return { label: 'Blocked by', value: 'conflict', tone: 'amber' };
      case 'review': return { label: 'Waiting on', value: 'review', tone: 'amber' };
      case 'failed': return { label: 'Stopped at', value: f || 'a check', tone: 'coral' };
      case 'unsatisfiable': return { label: 'Can’t run', value: f || 'a job', tone: 'coral' };
      case 'offline': return { label: 'No runner for', value: f || 'a job', tone: 'amber' };
      case 'missing': return { label: 'Never reported', value: ((pr.missing || [])[0] || 'a check').split(' / ').pop(), tone: 'coral' };
      default: return { label: 'State', value: 'unknown', tone: 'dim' };
    }
  }

  const BADGE = {
    failed: ['FAILED', 'coral'], unsatisfiable: ['UNSATISFIABLE', 'coral'], offline: ['OFFLINE ONLY', 'amber'],
    conflict: ['CONFLICT', 'amber'], review: ['NEEDS REVIEW', 'amber'], ready: ['MERGEABLE', 'green'],
    running: ['IN CI', 'blue'], missing: ['MISSING CHECK', 'coral'], no_checks: ['NO CHECKS', ''], draft_green: ['GREEN', 'green'], unknown: ['UNKNOWN', ''],
  };
  const GROUPS = [
    ['attention', 'Needs attention', 'will not get to mergeable on its own'],
    ['ci', 'In CI', 'moving · soonest green first'],
    ['ready', 'Green', 'required checks passed on the head commit'],
  ];

  function matchesPr(pr, text) {
    const terms = String(text || '').toLowerCase().split(/\s+/).filter(Boolean);
    if (!terms.length) return true;
    const hay = [pr.repo, `#${pr.number}`, pr.title, pr.head_ref, pr.owner, pr.author, pr.state, pr.sha, ...(pr.efforts || []).map(item => item.id)].join(' ').toLowerCase();
    return terms.every(t => hay.includes(t));
  }

  // The checklist on the PR page: what stands between it and merge, in order.
  function checklist(pr) {
    const checks = pr.checks || {}, appr = pr.approvals || {};
    const failed = (checks.required || []).filter(c => c.state === 'failed').map(c => c.context);
    const items = [];
    items.push({ k: checks.green ? 'done' : failed.length || ['unsatisfiable', 'offline', 'missing', 'failed'].includes(pr.state) ? 'bad' : 'now',
      label: `Required checks · ${checks.passed || 0} of ${checks.total || 0} passed`,
      detail: checks.source === 'branch protection'
        ? `${pr.base_ref} requires ${(checks.required || []).map(c => `“${c.context}”`).join(', ')}.${failed.length ? ` Failed: ${failed.join(', ')}.` : ''}`
        : `Branch protection gives no required checks (${checks.source}), so every job on the head commit counts.` });
    items.push(pr.draft ? { k: 'hold', label: 'Still a draft', detail: 'The title starts with WIP: — Forgejo refuses the merge until it is removed.' }
      : { k: 'done', label: 'Not a draft', detail: 'The title has no WIP: prefix.' });
    items.push(pr.conflict === true ? { k: 'hold', label: 'Conflicts with ' + pr.base_ref, detail: 'Forgejo reported a merge conflict on two reads of this head commit; update the branch.' }
      : pr.conflict === false ? { k: 'done', label: 'No conflicts with ' + pr.base_ref, detail: 'Forgejo reports it merges cleanly.' }
      : pr.draft ? { k: 'todo', label: 'Conflicts: not known while a draft', detail: 'Forgejo reports every WIP: PR as unmergeable, so its conflict check says nothing until WIP: is dropped.' }
      : { k: 'todo', label: 'Conflict check pending', detail: 'Forgejo is (re)checking mergeability after the last push.' });
    items.push(appr.required ? { k: appr.given === null || appr.given === undefined ? 'todo' : appr.given >= appr.required ? 'done' : 'hold', label: `Reviews · ${appr.given || 0} of ${appr.required} approvals`, detail: 'Required by branch protection.' }
      : { k: 'done', label: 'Reviews', detail: 'None required by branch protection.' });
    items.push({ k: pr.state === 'ready' ? 'now' : 'todo', label: 'Merged', detail: pr.state === 'ready' ? 'Everything above is met.' : 'Mergeable once everything above is met.' });
    return items;
  }

  function mergeGates(pr) {
    const checks = pr.checks || {}, review = pr.approvals || {};
    const checked = Number.isFinite(checks.total) && Number.isFinite(checks.passed);
    const reviewKnown = Number.isFinite(review.required);
    return [
      { label: 'Checks', value: checks.green && checks.total === 0 ? 'None required' : checked ? `${checks.passed} of ${checks.total} passed` : 'Unknown',
        tone: checks.green ? 'gate-pass' : checks.failed || ['failed', 'missing', 'unsatisfiable', 'offline'].includes(pr.state) ? 'gate-fail' : 'gate-pending' },
      { label: 'Draft', value: pr.draft === true ? 'Draft' : pr.draft === false ? 'Out of draft' : 'Unknown',
        tone: pr.draft === false ? 'gate-pass' : pr.draft === true ? 'gate-fail' : 'gate-pending' },
      { label: 'Conflicts', value: pr.conflict === true ? 'Conflict' : pr.conflict === false ? 'Clear' : 'Unknown',
        tone: pr.conflict === false ? 'gate-pass' : pr.conflict === true ? 'gate-fail' : 'gate-pending' },
      { label: 'Review', value: !reviewKnown ? 'Unknown' : review.required === 0 ? 'None required' : `${review.given ?? 'Unknown'} of ${review.required} approvals`,
        tone: reviewKnown && (review.required === 0 || review.given >= review.required) ? 'gate-pass' : 'gate-pending' },
    ];
  }

  function mergeGo(pr) {
    return pr.state === 'ready' && mergeGates(pr).every(g => g.tone === 'gate-pass');
  }

  /* ---- the redesigned console (docs/web/DESIGN.md S5, S6) ---- */
  const STUCK = new Set(['offline_only', 'unsatisfiable', 'not_picked_up']);
  const minutes = s => `${Math.max(1, Math.round(Number(s) / 60))} min`;

  // One stage-strip cell: ok (filled), run (dashed ring), stuck (diamond: needs a person),
  // fail (cross), skip (dash), todo (hollow: not started or waiting its turn).
  // `live` is the snapshot's waiting/running entry for the job, when it has one.
  function cellKind(job, live) {
    const k = kindOf(job && job.status);
    if (k === 'wait') return live && STUCK.has(live.class) ? 'stuck' : 'todo';
    return k;
  }

  // GO only when every merge gate passed; NO-GO when it will not get there on its own.
  function verdictOf(pr) {
    if (mergeGo(pr)) return { word: 'GO', tone: 'blue' };
    if (pr.group === 'attention') return { word: 'NO-GO', tone: 'orange' };
    return { word: 'PENDING', tone: 'violet' };
  }

  // The list's group chips: attention, running (a job is running), waiting (in CI, nothing running), ready.
  function listGroup(pr) {
    if (pr.group === 'attention' || pr.group === 'ready') return pr.group;
    if (pr.group !== 'ci') return '';
    return (pr.runs || []).some(r => (r.jobs || []).some(j => j.status === 'running')) ? 'running' : 'waiting';
  }
  const LIST_GROUPS = [['attention', 'Needs attention'], ['running', 'Running'], ['waiting', 'Waiting'], ['ready', 'Green']];

  // Where the PR is, one clause per job that is not done: [{name, text}], in stage order.
  function whereItIs(pr, live) {
    const out = [];
    const jobs = (pr.runs || []).flatMap(r => r.jobs || []).slice().sort((a, b) => (a.stage || 0) - (b.stage || 0));
    for (const job of jobs) {
      const k = kindOf(job.status), l = live ? live(job) : null;
      if (k === 'run') {
        const left = l && Number.isFinite(l.p50) && Number.isFinite(l.elapsed) && l.p50 > l.elapsed ? `, about ${minutes(l.p50 - l.elapsed)} left` : '';
        out.push({ name: job.name, text: `running${left}` });
      } else if (k === 'wait') {
        const age = l && Number.isFinite(l.waited) ? ` ${minutes(l.waited)}` : '';
        const why = !l ? '' : l.class === 'offline_only' ? ' on an offline pool' : l.class === 'unsatisfiable' ? ', no runner fits'
          : l.class === 'not_picked_up' ? ', not picked up'
          : l.class === 'busy' ? ', pool busy' : '';
        out.push({ name: job.name, text: `waiting${age}${why}` });
      } else if (k === 'fail') out.push({ name: job.name, text: job.status === 'cancelled' ? 'cancelled' : 'failed' });
      else if (k === 'todo') out.push({ name: job.name, text: 'blocked' });
    }
    // One running job carries its time left; with several clauses the times are on the PR page.
    if (out.length > 1) for (const c of out) c.text = c.text.replace(/, about .* left$/, '');
    return out;
  }

  // The PR page's verdict band: {glyph, lead, rest}.
  function verdictBand(pr) {
    const checks = pr.checks || {};
    if (mergeGo(pr)) return { glyph: 'ok', lead: 'Mergeable:', rest: 'every merge gate passed.' };
    if (pr.group === 'attention') return { glyph: 'stuck', lead: 'Not mergeable:', rest: pr.summary || 'it will not get there on its own.' };
    const running = (checks.required || []).filter(c => c.state === 'pending').length || (checks.total || 0) - (checks.passed || 0);
    if (checks.green) return { glyph: 'run', lead: 'Not mergeable yet:', rest: pr.summary || 'checks passed; a gate is still open.' };
    return { glyph: 'run', lead: 'Not mergeable yet:',
      rest: `${running} required check${running === 1 ? '' : 's'} ${running === 1 ? 'is' : 'are'} not done.${Number.isFinite(pr.eta) ? ` About ${minutes(pr.eta)}.` : ''}` };
  }

  const api = { cellKind, verdictOf, listGroup, LIST_GROUPS, whereItIs, verdictBand, KIND, WORD, ICON, kindOf, jobLink, stripColumns, countsText, rail, etaText, headline, BADGE, GROUPS, matchesPr, checklist, mergeGates, mergeGo };
  root.CIFleetPRs = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
