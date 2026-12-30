'use strict';
// Jobs › Stats: how finished jobs ended over time (GET /api/job-stats?days=N&tz=Zone).
// Read-only. Same module pattern as failures.js: parse / create (poll) / render, with the console's helpers passed in.
(() => {
const WINDOWS = [1, 7, 30, 90];
const DEFAULT_DAYS = 7;
const OUTCOMES = [['success', 'Succeeded'], ['failure', 'Failed'], ['cancelled', 'Cancelled'], ['skipped', 'Skipped']];
const RATE_MIN = 10; // fewer succeeded plus failed jobs than this in a bucket say nothing about a rate

function parse(hash) {
  const match = /^#stats(?:\/(.*))?$/.exec(hash); // the panel form of #jobs/stats[/days]; an unknown window is the default one
  if (!match) return null;
  const days = Number(match[1]);
  return {name: 'stats', days: WINDOWS.includes(days) ? days : DEFAULT_DAYS};
}

const browserZone = () => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'; } catch { return 'UTC'; } };

function create(get, onChange, zone = browserZone()) {
  const state = {view: null, days: DEFAULT_DAYS, error: null, pending: false, wanted: DEFAULT_DAYS};
  return {
    state,
    async poll(days) {
      state.wanted = days || DEFAULT_DAYS;
      if (state.pending) return;
      state.pending = true;
      const asked = state.wanted;
      try {
        const read = () => get(`/api/job-stats?days=${asked}&tz=${encodeURIComponent(zone)}`);
        let view;
        try { view = await read(); }
        catch (err) { // the collector's host does not know this browser's zone name: read UTC days, which the page names
          if (zone === 'UTC' || !/HTTP 400$/.test(err.message)) throw err;
          zone = 'UTC'; view = await read();
        }
        if (!view || !view.totals || !Array.isArray(view.buckets) || !Array.isArray(view.jobs)) throw new Error('Incompatible job stats data');
        state.view = view; state.days = asked; state.error = null;
      } catch (err) { state.error = err.message || String(err); }
      finally {
        state.pending = false; onChange();
        if (state.wanted !== asked) this.poll(state.wanted); // the window changed while this request was in flight
      }
    },
  };
}

const n = v => Number.isFinite(Number(v)) ? Number(v) : 0;
const count = v => n(v).toLocaleString('en-US');
const total = c => OUTCOMES.reduce((sum, [id]) => sum + n(c[id]), 0);
const share = (part, whole) => whole ? `${(part / whole * 100).toFixed(1)}%` : '—';
const ended = c => n(c.success) + n(c.failure); // what a failure rate is out of
const key = i => `<i class="js-key s${i}" aria-hidden="true"></i>`;
const mix = c => `<div class="js-mix" aria-hidden="true">${OUTCOMES.map(([id], i) => n(c[id]) ? `<i class="s${i}" style="flex:${n(c[id])}"></i>` : '').join('')}</div>`;
const duration = (s, h) => s === undefined || s === null ? '—' : s < 5 ? '≤ 5 s' : h.esc(h.dur(s));

/* A round number at or above `max`, a multiple of four: the axis has four steps, and a job is whole. */
function ceiling(max) {
  if (!(max > 0)) return 4;
  const power = 10 ** Math.floor(Math.log10(max));
  const top = [1, 1.2, 1.6, 2, 2.4, 2.8, 3.2, 4, 6, 8, 10].map(x => x * power).find(x => x >= max * (1 - 1e-9));
  return Math.ceil(Math.round(top * 10) / 40) * 4;
}

/* Bucket names in the zone the collector cut the buckets in. */
function names(v) {
  const format = options => new Intl.DateTimeFormat('en-US', {timeZone: v.tz, ...options});
  const day = format({month: 'short', day: 'numeric'}), hour = format({hour: '2-digit', hourCycle: 'h23'});
  const zone = start => format({timeZoneName: 'short'}).formatToParts(at(start)).find(p => p.type === 'timeZoneName').value; // tells a repeated hour apart
  const at = start => new Date(start * 1000);
  return v.days === 1 ? {axis: start => `${hour.format(at(start))}h`, full: start => `${day.format(at(start))}, ${hour.format(at(start))}h ${zone(start)}`}
    : {axis: start => day.format(at(start)), full: start => day.format(at(start))};
}

/* What a bucket's tip says: every count. */
const bucketFacts = b => [['Total', count(total(b))], ...OUTCOMES.map(([id, word], j) => [word, count(b[id]), j]), ['Failure rate', share(n(b.failure), ended(b))]];

/* One bar per bucket, drawn for the eye and pointer; dataTable() says the same numbers in text.
   `stack` gives a bucket's segments as [tone, value]; the tip says `facts`. `points` are the buckets,
   or the finer pieces of flow(), whose axis names the first piece of each day. */
function plot(v, label, height, stack, tick, h, points = v.buckets, facts = bucketFacts) {
  const name = names(v), size = points.length, fine = size > v.buckets.length;
  const days = new Set(v.buckets.map(b => b.start)), title = fine ? pieceName(v) : p => name.full(p.start);
  const labelled = (p, i) => fine ? days.has(p.start) : !((size - 1 - i) % every);
  const top = ceiling(Math.max(0, ...points.map(b => stack(b).reduce((sum, [, value]) => sum + value, 0))));
  const steps = [0, .25, .5, .75, 1], every = size > 45 ? 14 : size > 24 ? 5 : size > 12 ? 4 : 1;
  const columns = points.map((b, i) => {
    const parts = stack(b).filter(([, value]) => value), sum = parts.reduce((a, [, value]) => a + value, 0);
    return `<div class="js-col${i >= size / 2 ? ' js-late' : ''}">
      <span class="js-stack" style="height:${sum / top * 100}%">${parts.map(([tone, value]) => `<i class="s${tone}" style="flex:${value}"></i>`).join('')}</span>
      <span class="js-tip"><strong>${h.esc(title(b) + (i === size - 1 ? ' (so far)' : ''))}</strong>${facts(b).map(([word, value, tone]) => `<span>${tone === undefined ? '' : key(tone)}${word}<b>${value}</b></span>`).join('')}</span></div>`;
  }).join('');
  return `<div class="js-plot${size > 12 ? ' js-dense' : ''}" role="img" aria-label="${h.esc(label)}, as a chart; the numbers are in the table below" style="--h:${height}px"><div class="js-axis">${steps.map(s => `<span style="bottom:${s * 100}%">${h.esc(tick(top * s))}</span>`).join('')}</div>
    <div class="js-bars">${steps.map(s => `<i class="js-grid" style="bottom:${s * 100}%"></i>`).join('')}${columns}</div>
    <div class="js-days">${points.map((b, i) => `<span${!fine && every > 1 && (size - 1 - i) / every % 2 ? ' class="js-alt"' : ''}>${labelled(b, i) ? h.esc(name.axis(b.start)) : ''}</span>`).join('')}</div></div>`;
}

/* "Dec 26, 18h–21h EST": a piece of a day, in the collector's zone. */
function pieceName(v) {
  const hours = names({...v, days: 1}), end = p => p.end ?? p.start + 3 * 3600;
  return p => { const [day, rest] = hours.full(p.start).split(/, (?=\d)/); return `${day}, ${rest.replace(' ', `–${hours.axis(end(p))} `)}`; };
}

/* How fast jobs finished, and how many waited (view.flow; an older collector sends none). */
function flow(v, h) {
  const points = Array.isArray(v.flow) ? v.flow : [];
  if (!points.length) return '';
  const known = x => x !== null && x !== undefined;
  const rate = x => known(x) ? (+n(x)).toLocaleString('en-US', {maximumFractionDigits: 1}) : '—', whole = x => known(x) ? count(Math.round(n(x))) : '—';
  const name = names(v), gaps = points.some(p => !known(p.waiting)) ? '; no bar where no count was kept (counts are kept 30 days)' : '';
  const facts = p => [['Finished per hour', rate(p.finished)], ['Waiting, average', whole(p.waiting)], ['Waiting, most', whole(p.peak)]];
  const waits = points.some(p => known(p.waiting));
  const each = v.days === 7 ? '3-hour step' : v.days === 1 ? 'hour' : 'day';
  const section = (title, about, id, tone) => `<div class="jsec"><span class="jlbl-inline">${title}</span><span class="small dim">${about}</span></div>${plot(v, title, 130, p => [[tone, n(p[id])]], count, h, points, facts)}`;
  const title = points.length > v.buckets.length ? pieceName(v) : p => name.full(p.start);
  const rows = points.map((p, i) => `<tr><td class="mono">${h.esc(title(p))}${i === points.length - 1 ? ' (so far)' : ''}</td>${facts(p).map(([, value]) => `<td class="r mono">${value}</td>`).join('')}</tr>`).reverse().join('');
  return `${section('Finished per hour', `succeeded and failed jobs, average over each ${each}`, 'finished', 0)}
    ${waits ? section('Jobs waiting', `every pool, average over each ${each}${gaps}`, 'waiting', 4) : ''}
    <details class="js-data"><summary>Rate and waiting numbers</summary><div class="js-scroll"><table class="jt"><thead><tr><th>Time</th><th class="r">Finished per hour</th><th class="r">Waiting, average</th><th class="r">Waiting, most</th></tr></thead><tbody>${rows}</tbody></table></div></details>`;
}

/* Every bucket in text, newest first: what the charts draw, for a keyboard or a screen reader. */
function dataTable(v, unit, h) {
  const name = names(v);
  const rows = v.buckets.map((b, i) => `<tr><td class="mono">${h.esc(name.full(b.start))}${i === v.buckets.length - 1 ? ' (so far)' : ''}</td><td class="r mono">${count(total(b))}</td>${OUTCOMES.map(([id]) => `<td class="r mono">${count(b[id])}</td>`).join('')}<td class="r mono">${share(n(b.failure), ended(b))}</td></tr>`).reverse().join('');
  return `<details class="js-data"><summary>Numbers per ${unit}</summary><div class="js-scroll"><table class="jt"><thead><tr><th>${unit === 'hour' ? 'Hour' : 'Day'}</th><th class="r">Total</th>${OUTCOMES.map(([, word]) => `<th class="r">${word}</th>`).join('')}<th class="r">Failure rate</th></tr></thead><tbody>${rows}</tbody></table></div></details>`;
}

/* The window selector: each window its own route (#jobs/stats/<days>), as on Failures. */
function windows(route, h) {
  return `<nav class="jwindow" aria-label="Stats window"><span>Window</span>${WINDOWS.map(d =>
    `<a class="fbtn" href="#jobs/stats/${d}"${route.days === d ? ' aria-current="true"' : ''}>${h.esc(d)} ${d === 1 ? 'day' : 'days'}</a>`).join('')}</nav>`;
}

function totals(v) {
  const all = total(v.totals);
  return `<div class="js-totals"><div><div class="k">Total finished</div><b>${count(all)}</b><span class="of">every outcome</span></div>${OUTCOMES.map(([id, word], i) =>
    `<div><div class="k">${key(i)}${word}</div><b>${count(v.totals[id])}</b><span class="of">${share(n(v.totals[id]), all)}</span></div>`).join('')}</div>${mix(v.totals)}`;
}

function timing(v, h) {
  const row = (label, p) => `<tr><td>${label}</td><td class="r mono">${duration(p?.p50, h)}</td><td class="r mono">${duration(p?.p95, h)}</td><td class="r mono dim">${count(p?.n)}</td></tr>`;
  return `<table class="jt"><thead><tr><th>Time</th><th class="r">Median</th><th class="r">p95</th><th class="r">Jobs measured</th></tr></thead><tbody>${row('Waited to start', v.wait)}${row('Ran, succeeded only', v.run)}</tbody></table>`;
}

function worst(v, h) {
  if (!v.jobs.length) return '<p class="jempty">No failed jobs in this window.</p>';
  const multi = new Set(v.jobs.map(j => j.repo)).size > 1; // a job name is per repository
  const rows = v.jobs.map(j => `<tr data-key="js-${h.esc(j.repo)}|${h.esc(j.name)}"><td class="mono">${multi ? `<span class="dim">${h.esc(j.repo || '—')}</span> ` : ''}${h.esc(j.name || '—')}</td><td>${mix(j)}</td><td class="r mono">${count(total(j))}</td>
      ${OUTCOMES.map(([id]) => `<td class="r mono${n(j[id]) ? '' : ' dim'}">${count(j[id])}</td>`).join('')}<td class="r mono">${share(n(j.failure), ended(j))}</td></tr>`).join('');
  return `<div class="js-scroll"><table class="jt"><thead><tr><th>Job</th><th style="width:24%">Mix</th><th class="r">Total</th>${OUTCOMES.map(([, word]) => `<th class="r">${word}</th>`).join('')}<th class="r">Failure rate</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

/* The Stats view body, under the Jobs header (ui/page-jobs.js). */
function render(route, s, h) {
  const v = s.view && s.days === route.days ? s.view : null; // never show another window's numbers under this window's name
  const head = windows(route, h);
  if (!v) return `<div class="jstats">${head}<p class="${s.error ? 'jwarn' : 'jempty'}" role="status">${s.error ? h.esc(`Job stats unavailable: ${s.error}`) : 'Loading…'}</p></div>`;
  const unit = v.days === 1 ? 'hour' : 'day', first = v.buckets[0]?.start;
  const error = s.error ? `<p class="jwarn" role="status">△ Refresh failed: ${h.esc(s.error)}. Showing the last data.</p>` : '';
  const short = v.oldest && first && v.oldest > first + 86400 ? `<p class="jwarn">△ The records start ${h.esc(h.fmtStamp(v.oldest))}; earlier jobs in this window are not counted.</p>` : '';
  const note = `<p class="jnote">A retry counts as its own job. Failure rate is failed out of succeeded plus failed; the chart leaves out a${unit === 'hour' ? 'n hour' : ' day'} with fewer than ${RATE_MIN} of those. The last ${unit} is still filling. Jobs cancelled or skipped before the forge gave them a task are not recorded, so those counts can be low.${n(v.estimated) ? ` ${count(v.estimated)} ${n(v.estimated) === 1 ? 'job' : 'jobs'} had no measured finish and ${n(v.estimated) === 1 ? 'is' : 'are'} placed at an estimated one, which can be late.` : ''} Times are ${h.esc(v.tz)}.</p>`;
  if (!total(v.totals)) return `<div class="jstats">${head}${error}${short}<p class="jempty" role="status">No jobs finished in this window.</p>${note}</div>`;
  const legend = `<span class="legend">${OUTCOMES.map(([, word], i) => `<span>${key(i)}${word}</span>`).join('')}</span>`;
  const rate = b => [[1, ended(b) >= RATE_MIN ? n(b.failure) / ended(b) * 100 : 0]];
  return `<div class="jstats">${head}${error}${short}${totals(v)}
    <div class="jsec"><span class="jlbl-inline">Finished jobs per ${unit}</span>${legend}</div>${plot(v, `Finished jobs per ${unit}`, 220, b => OUTCOMES.map(([id], i) => [i, n(b[id])]), count, h)}
    ${flow(v, h)}
    <div class="js-two"><div><div class="jsec"><span class="jlbl-inline">Failure rate per ${unit}</span><span class="small dim">${share(n(v.totals.failure), ended(v.totals))} overall</span></div>${plot(v, `Failure rate per ${unit}`, 110, rate, x => `${+x.toFixed(1)}%`, h)}</div>
    <div><div class="jsec"><span class="jlbl-inline">Timing</span></div>${timing(v, h)}</div></div>${dataTable(v, unit, h)}
    <div class="jsec"><span class="jlbl-inline">Jobs that failed most</span><span class="small"><a href="#jobs/failures/${v.days}">Why they failed</a></span></div>${worst(v, h)}${note}</div>`;
}

window.CIFleetJobStats = {parse, create, render, WINDOWS};
})();
