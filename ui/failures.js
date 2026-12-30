'use strict';
// Jobs › Failures: why jobs failed, grouped by cause and by which side broke (GET /api/failures?days=N).
// Read-only. Same module pattern as lane.js: parse / create (poll) / render, with the console's helpers passed in.
(() => {
const WINDOWS = [1, 7, 30, 90];
const DEFAULT_DAYS = 7;
const SIDE_WORD = {runner: 'RUNNER', change: 'CHANGE', echo: 'ECHO', unknown: 'UNKNOWN'};

function parse(hash) {
  const match = /^#failures(?:\/(\d{1,2}))?$/.exec(hash); // the legacy form of #jobs/failures[/days]
  if (!match) return null;
  const days = match[1] === undefined ? DEFAULT_DAYS : Number(match[1]);
  return {name: 'failures', days: WINDOWS.includes(days) ? days : DEFAULT_DAYS};
}

function create(get, onChange) {
  const state = {view: null, days: DEFAULT_DAYS, error: null, at: 0, pending: false, wanted: DEFAULT_DAYS};
  return {
    state,
    async poll(days) {
      state.wanted = days || DEFAULT_DAYS;
      if (state.pending) return;
      state.pending = true;
      const asked = state.wanted;
      try {
        const view = await get(`/api/failures?days=${asked}`);
        if (!view || !Array.isArray(view.causes) || !Array.isArray(view.recent)) throw new Error('Incompatible failures data');
        state.view = view; state.days = asked; state.error = null; state.at = Date.now();
      } catch (err) { state.error = err.message || String(err); }
      finally {
        state.pending = false; onChange();
        if (state.wanted !== asked) this.poll(state.wanted); // the window changed while this request was in flight
      }
    },
  };
}

// Which side broke, as a chip in the console's tones (DESIGN.md §5: no red or green; a failure is an orange ×).
const SIDE_CHIP = {runner: ['orange', '◆'], unknown: ['orange', '△'], change: ['grey', ''], echo: ['grey', '']};
const side = (s, h) => {
  const [tone, glyph] = SIDE_CHIP[s] || ['grey', ''];
  return `<span class="jchip ${tone}">${glyph ? `<span class="g">${glyph}</span> ` : ''}${h.esc(SIDE_WORD[s] || String(s || '—').toUpperCase())}</span>`;
};
const n = v => Number.isFinite(Number(v)) ? Number(v) : 0;
const jobLink = (r, h) => /^\d+$/.test(String(r.task_id))
  ? `<a class="mono" href="#jobs/task/${encodeURIComponent(r.task_id)}">${h.esc(r.name || `job ${r.task_id}`)}</a>` : `<span class="mono">${h.esc(r.name || '—')}</span>`;

/* The window selector: 1 / 7 / 30 / 90 days, each its own route (#jobs/failures/<days>). */
function windows(route, h) {
  return `<nav class="jwindow" aria-label="Failure window"><span>Window</span>${WINDOWS.map(d =>
    `<a class="fbtn" href="#jobs/failures/${d}"${route.days === d ? ' aria-current="true"' : ''}>${h.esc(d)} ${d === 1 ? 'day' : 'days'}</a>`).join('')}</nav>`;
}

function totals(v, h) {
  const b = v.by_side || {};
  const notes = [];
  if (n(v.pending) > 0) notes.push(`△ ${n(v.pending)} failed ${n(v.pending) === 1 ? 'job' : 'jobs'} not read yet`);
  const from = n(v.generated) - n(v.days) * 86400;
  if (v.oldest && n(v.oldest) > from + 3600) notes.push(`△ the ledger starts ${h.fmtStamp(v.oldest)}; earlier failures in this window are not counted`);
  if (v.truncated) notes.push('△ more failures than one read holds; counts cover the newest only');
  const cell = (label, value, tone) => `<div><b class="mono${value && tone ? ' ' + tone : ''}">${h.esc(value)}</b><span>${h.esc(label)}</span></div>`;
  return `<div class="jtotals">${cell('runner side', n(b.runner), 'orange')}${cell('change', n(b.change))}${cell('echo', n(b.echo))}${cell('unknown', n(b.unknown), 'orange')}</div>` +
    (notes.length ? `<p class="jwarn">${h.esc(notes.join(' · '))}</p>` : '');
}

function example(ex, h) {
  if (!ex) return '<span class="dim">—</span>';
  return `<div class="failures-line mono">${ex.step ? `<span class="dim">${h.esc(ex.step)}</span>` : ''}${ex.line ? `<div>${h.esc(ex.line)}</div>` : ''}</div>`;
}

function causesTable(v, h) {
  const rows = v.causes.map(c => {
    const runners = (c.runners || []).map(r => `${h.esc(r.runner)} × ${h.esc(n(r.count))}`).join(', ');
    return `<tr data-key="fc-${h.esc(c.cause)}"><td>${side(c.side, h)}</td><td>${h.esc(c.title || c.cause)}<div class="small dim mono">${h.esc(c.cause)}</div></td>
      <td class="r mono">${h.esc(n(c.count))}</td><td class="mono small failures-wrap">${runners || '—'}</td>
      <td class="mono small dim">${h.esc(h.fmtStamp(c.first))}</td><td class="mono small dim">${h.esc(h.fmtStamp(c.last))}</td><td>${example(c.example, h)}</td></tr>`;
  }).join('');
  return `<div class="jsec"><span class="jlbl-inline">Causes</span><span class="small dim">runner-side causes first, then by count</span></div>
    ${rows ? `<table class="jt"><thead><tr><th>Side</th><th>Cause</th><th class="r">Count</th><th>Runners</th><th>First seen</th><th>Last seen</th><th>Example step and deciding line</th></tr></thead><tbody>${rows}</tbody></table>`
      : '<p class="jempty">No causes in this window.</p>'}`;
}

function recentTable(v, titles, h) {
  const rows = v.recent.map(r => `<tr data-key="fr-${h.esc(r.task_id)}"><td class="mono small dim">${h.esc(h.fmtStamp(r.stopped))}</td><td class="mono small">${h.esc(r.repo || '—')}</td><td>${jobLink(r, h)}</td>
      <td class="mono small">${h.esc(r.runner || '—')}</td><td><span class="bad">×</span> ${side(r.side, h)} ${h.esc(titles[r.cause] || r.cause || '—')}</td>
      <td><div class="failures-line mono">${h.esc(r.line || '')}</div></td></tr>`).join('');
  return `<div class="jsec"><span class="jlbl-inline">Recent failed jobs</span><span class="small dim">newest first, up to 100</span></div>
    ${rows ? `<table class="jt"><thead><tr><th>Stopped</th><th>Repo</th><th>Job</th><th>Runner</th><th>Cause</th><th>Deciding line</th></tr></thead><tbody>${rows}</tbody></table>`
      : '<p class="jempty">No recent failed jobs.</p>'}`;
}

/* The Failures view body, under the Jobs header (ui/page-jobs.js). Read-only. */
function render(route, s, h) {
  const v = s.view && s.days === route.days ? s.view : null; // never show another window's numbers under this window's name
  const head = windows(route, h);
  if (!v) return `<div class="failures-view">${head}<p class="${s.error ? 'jwarn' : 'jempty'}" role="status">${s.error ? h.esc(`Failure data unavailable: ${s.error}`) : 'Loading…'}</p></div>`;
  const titles = Object.fromEntries(v.causes.map(c => [c.cause, c.title]));
  const body = !v.causes.length && !v.recent.length ? '<p class="jempty" role="status">No failed jobs in this window.</p>' : `${causesTable(v, h)}${recentTable(v, titles, h)}`;
  const err = s.error ? `<p class="jwarn" role="status">△ Refresh failed: ${h.esc(s.error)}. Showing the last data.</p>` : '';
  return `<div class="failures-view">${head}${err}${totals(v, h)}${body}</div>`;
}

window.CIFleetFailures = {parse, create, render, WINDOWS};
})();
