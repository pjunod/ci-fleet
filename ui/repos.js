/* Repository labels and the org status line: pure functions of the snapshot.
 * Loaded before app.js; tests/test_ci_fleet.py runs them under node. */
(function (root) {
  'use strict';
  const shortRepo = r => String(r || '').split('/').pop();

  // The repositories the console is showing jobs of: running, waiting, blocked, finished.
  function reposIn(s) {
    const jobs = (s && s.jobs) || {};
    const all = [].concat(jobs.running || [], jobs.waiting || [], jobs.blocked || [], (s && s.finished) || []);
    return new Set(all.map(j => j && j.repo).filter(Boolean));
  }
  // Tag rows with their repository whenever the data mixes repositories, however many are watched.
  const multiRepo = s => reposIn(s).size > 1;

  // A cancel always names the repository: run numbers are per repository.
  const runName = j => `${j && j.repo ? shortRepo(j.repo) + ' ' : ''}run #${j ? j.run_index : '?'}`;
  const cancelLabel = (j, suffix) => `Cancel ${runName(j)}${suffix || ''}`;

  // The status bar's org segment: what is watched, and anything degraded, said in words.
  function scopeStatus(f) {
    f = f || {};
    const watched = (f.repos || []).filter(r => r.watched !== false);
    const failing = (f.repos || []).filter(r => r.error);
    const parts = [`${f.org || 'org'} · ${watched.length} repo${watched.length === 1 ? '' : 's'}`];
    if (f.org_error) parts.push(`org listing refused · watching ${watched.map(r => shortRepo(r.name)).join(', ') || 'nothing'} only`);
    if (f.runner_scope === 'repo') parts.push('runners from the home repo (org refused)');
    if (f.queue_scope === 'repo') parts.push('queue per repo (org refused)');
    if (failing.length) parts.push(`${failing.length} repo${failing.length === 1 ? '' : 's'} failing`);
    const warn = parts.length > 1;
    const title = [`Watched: ${watched.map(r => r.name).join(', ') || 'none'}`, f.org_error ? `Org listing: ${f.org_error}` : '',
      ...failing.map(r => `${r.name}: ${r.error}`)].filter(Boolean).join('\n');
    return { text: parts.join(' · '), warn, title };
  }

  const api = { shortRepo, reposIn, multiRepo, runName, cancelLabel, scopeStatus };
  root.CIFleetRepos = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
