'use strict';
/* The console shell (docs/web/DESIGN.md §2): eight destinations and Settings, one
 * canonical route per entity, and the components every page shares (segmented
 * control, entity chip, page header, review-sheet anatomy, command palette).
 *
 * Routes. A new hash (#fleet/host/host2) is translated to the legacy hash the
 * existing panels parse (#fleet/host2), so every panel keeps working while pages
 * move into their own modules (window.CIFleetPages.<dest>). A legacy hash typed
 * or linked anywhere is redirected to its new form. Both directions are pure
 * functions so the redirect table can be tested without a browser. */
(() => {
const DESTS = [
  {id: 'now', label: 'Now', subs: []},
  {id: 'fleet', label: 'Fleet', subs: [['hosts', 'Hosts'], ['runners', 'Runners'], ['drift', 'Drift']]},
  {id: 'capacity', label: 'Capacity', subs: [['pools', 'Pools'], ['matrix', 'Matrix'], ['overflow', 'Overflow'], ['firecracker', 'Firecracker'], ['planner', 'Planner']]},
  {id: 'jobs', label: 'Jobs', subs: [['active', 'Active'], ['finished', 'Finished'], ['failures', 'Failures'], ['stats', 'Stats'], ['firecracker', 'Firecracker']]},
  {id: 'prs', label: 'PRs', subs: [['open', 'Open PRs'], ['lane', 'Lane']]},
  {id: 'releases', label: 'Releases', subs: []},
  {id: 'coordination', label: 'Coordination', subs: [['inbox', 'Inbox'], ['holds', 'Holds'], ['occupancy', 'Occupancy'], ['access', 'Access']]},
  {id: 'journal', label: 'Journal', subs: []},
  {id: 'settings', label: 'Settings', subs: [['recovery', 'Recovery policy'], ['lane', 'Lane'], ['access', 'Access'], ['catalog', 'Catalog'], ['storage', 'Storage'], ['sources', 'Sources'], ['appearance', 'Appearance']]},
];
const DEST = Object.fromEntries(DESTS.map(d => [d.id, d]));
const enc = encodeURIComponent;
const dec = s => { try { return decodeURIComponent(s); } catch { return s; } };
const LANE_TABS = 'overview|batches|queue|sessions|history|flakes|controller';

/* New hash -> {dest, sub, legacy}: `legacy` is the hash the existing panels parse,
 * or null for a shell-owned page (Settings › Sources, Appearance). */
function resolve(hash) {
  const h = String(hash || '').replace(/^#/, '');
  const p = h.split('/');
  const r = (dest, sub, legacy, extra = {}) => ({dest, sub, legacy: legacy === null ? null : '#' + legacy, ...extra});
  switch (p[0]) {
    case '': case 'now':
      if (p[1] === 'incident' && p[2]) return r('now', '', 'incident/' + p[2], {id: p[2]});
      return r('now', '', 'operations');
    case 'fleet':
      if (p[1] === 'host' && p[2]) return r('fleet', 'hosts', 'fleet/' + p[2] + (p[3] === 'runner' && p[4] ? '/' + p[4] : ''), {id: dec(p[2])});
      if (p[1] === 'runner' && p[2]) return r('fleet', 'runners', 'runner/' + p[2], {id: dec(p[2])});
      if (p[1] === 'runners') return r('fleet', 'runners', 'runner');
      if (p[1] === 'drift') return r('fleet', 'drift', 'drift', {id: dec(p[2] || '')});
      return r('fleet', 'hosts', 'fleet');
    case 'capacity':
      if (p[1] === 'pool' && p[2]) return r('capacity', 'pools', 'capacity/pool/' + p[2], {id: p[2]});
      if (p[1] === 'plan' && p[2]) return r('capacity', 'planner', p.slice(0, 4).join('/'), {id: p[2]});
      if (p[1] === 'matrix') return r('capacity', 'matrix', 'capacity/matrix' + (p[2] ? '/' + p[2] : ''));
      if (p[1] === 'utilisation') return r('capacity', 'matrix', 'capacity/heat' + (p[2] ? '/' + p[2] : ''), {view: 'heat'});
      if (p[1] === 'overflow') return r('capacity', 'overflow', 'capacity/overflow', {id: p[2] || ''});
      if (p[1] === 'firecracker') return r('capacity', 'firecracker', 'scheduler/' + (['overview', 'hosts', 'operations'].includes(p[2]) ? p[2] : 'overview') + (p[3] ? '/' + p[3] : ''));
      if (p[1] === 'planner') return r('capacity', 'planner', 'capacity/planner');
      return r('capacity', 'pools', 'capacity/pressure' + (p[1] === 'pools' && p[2] ? '/' + p[2] : ''));
    case 'jobs':
      // A job that ran is addressed by its task id (#jobs/task/<id>; a bare #jobs/<id> is a task id too);
      // a job that has not started has no task yet, so it is addressed by its job id (#jobs/job/<id>).
      if (p[1] === 'task' && /^\d+$/.test(p[2] || '')) return r('jobs', 'active', 'job/' + p[2], {id: p[2], idKind: 'task'});
      if (/^\d+$/.test(p[1] || '')) return r('jobs', 'active', 'job/' + p[1], {id: p[1], idKind: 'task'});
      if (p[1] === 'job' && /^\d+$/.test(p[2] || '')) return r('jobs', 'active', 'queue', {id: p[2], idKind: 'job'});
      if (p[1] === 'finished') return r('jobs', 'finished', 'queue/finished');
      if (p[1] === 'failures') return r('jobs', 'failures', 'failures' + (p[2] ? '/' + p[2] : ''));
      if (p[1] === 'stats') return r('jobs', 'stats', 'stats' + (p[2] ? '/' + p[2] : ''));
      if (p[1] === 'firecracker') return r('jobs', 'firecracker', 'scheduler/jobs' + (p[2] ? '/' + p[2] : ''));
      return r('jobs', 'active', 'queue' + (['running', 'waiting', 'blocked'].includes(p[1]) ? '/' + p[1] : ''));
    case 'prs':
      if (p[1] === 'lane') {
        if (p[2] === 'batch' && p[3]) return r('prs', 'lane', 'lane/batches', {id: p[3]});
        return r('prs', 'lane', 'lane' + (new RegExp(`^(${LANE_TABS})$`).test(p[2] || '') ? '/' + p[2] : ''));
      }
      if (p[1] && p[2] && /^[1-9]\d{0,8}$/.test(p[3] || '')) return r('prs', 'open', `pr/${enc(dec(p[1]) + '/' + dec(p[2]))}/${p[3]}`, {id: `${dec(p[1])}/${dec(p[2])}#${p[3]}`});
      if (p[1] && p[2]) return r('prs', 'open', 'prs/' + enc(dec(p[1]) + '/' + dec(p[2])), {repo: dec(p[1]) + '/' + dec(p[2])});
      return r('prs', 'open', 'prs');
    case 'releases': return r('releases', '', 'releases' + (p[1] ? '/' + p[1] : ''), {id: dec(p[1] || '')});
    case 'coordination': {
      const host = p[2] && !['hold', 'request'].includes(p[1]) ? '/' + p[2] : '';
      if (p[1] === 'hold' || p[1] === 'request') return r('coordination', p[1] === 'hold' ? 'holds' : 'inbox', 'coordination/' + (p[1] === 'hold' ? 'maintenance' : 'control'), {id: p[2] || ''});
      if (p[1] === 'holds') return r('coordination', 'holds', 'coordination/maintenance' + host);
      if (p[1] === 'occupancy') return r('coordination', 'occupancy', 'coordination/observe' + host);
      if (p[1] === 'access') return r('coordination', 'access', 'coordination/access' + host);
      return r('coordination', 'inbox', 'coordination/control' + host);
    }
    case 'pr': // only a short-name legacy PR link upgrade() could not place yet
      if (p[1] && !dec(p[1]).includes('/') && /^[1-9]\d{0,8}$/.test(p[2] || '')) return r('prs', 'open', `pr/${enc(dec(p[1]))}/${p[2]}`, {id: `${dec(p[1])}#${p[2]}`});
      return null;
    case 'journal':
      if (p[1] === 'action' && p[2]) return r('journal', '', 'action/' + p[2], {id: p[2]});
      if (p[1] === 'incident' && p[2]) return r('journal', '', 'journal/incident/' + p[2], {id: p[2]});
      return r('journal', '', 'journal');
    case 'settings':
      switch (p[1]) {
        case 'lane': return r('settings', 'lane', 'lane/settings');
        case 'access': return r('settings', 'access', 'coordination/access');
        case 'catalog': return r('settings', 'catalog', 'catalog' + catalogTail(p.slice(2)));
        case 'storage': return r('settings', 'storage', 'capacity/artifacts');
        case 'sources': return r('settings', 'sources', null);
        case 'appearance': return r('settings', 'appearance', null);
        default: return r('settings', 'recovery', 'policy');
      }
    default: return null;
  }
}

/* The rest of a catalog path after its tab: one key, however many segments it arrived in. */
function catalogTail(rest) {
  if (!rest[0]) return '';
  return '/' + rest[0] + (rest.length > 1 && rest.slice(1).join('') ? '/' + enc(rest.slice(1).map(dec).join('/')) : '');
}
/* Legacy hash -> new hash, or null when the hash is already new (or a short-name PR link that no
   watched repository places yet). repos: the watched repositories' full names. */
function upgrade(hash, repos = []) {
  const h = String(hash || '').replace(/^#/, '');
  const p = h.split('/');
  switch (p[0]) {
    case 'operations': return '#now';
    case 'incident': return p[1] ? '#now/incident/' + p[1] : '#now';
    case 'action': return p[1] ? '#journal/action/' + p[1] : '#journal';
    case 'policy': case 'supervisor': return '#settings/recovery';
    case 'runner': case 'recovery': return p[1] ? '#fleet/runner/' + p[1] : '#fleet/runners';
    case 'drift': return '#fleet/drift' + (p[1] ? '/' + p.slice(1).join('/') : ''); // keeps the finding
    case 'queue': return p[1] === 'finished' ? '#jobs/finished' : '#jobs' + (p[1] ? '/' + p[1] : '');
    case 'job': return p[1] ? '#jobs/task/' + p[1] : '#jobs'; // the legacy job page took a task id
    case 'failures': return '#jobs/failures' + (p[1] ? '/' + p[1] : '');
    case 'pr': {
      let repo = dec(p[1] || '');
      if (!/^[1-9]\d{0,8}$/.test(p[2] || '')) return '#prs';
      // A short name (#pr/plurx/12) names the watched repository with that name, when exactly one does;
      // otherwise the legacy route stays and keeps its number (resolve below, the PR loader finds the repo).
      if (!repo.includes('/')) { const m = [...new Set(repos)].filter(x => x.split('/').pop() === repo); if (m.length !== 1) return null; repo = m[0]; }
      return `#prs/${repo.split('/').map(enc).join('/')}/${p[2]}`;
    }
    case 'prs': { const repo = dec(p[1] || ''); return repo.includes('/') ? '#prs/' + repo.split('/').map(enc).join('/') : null; }
    case 'lane': return p[1] === 'settings' ? '#settings/lane' : '#prs/lane' + (p[1] ? '/' + p[1] : '');
    case 'pools': return '#capacity' + (p[1] ? '/pools/' + p[1] : '');
    case 'scheduler': return p[1] === 'jobs' ? '#jobs/firecracker' + (p[2] ? '/' + p[2] : '') : '#capacity/firecracker' + (p[1] ? '/' + p[1] : '') + (p[2] ? '/' + p[2] : '');
    case 'catalog': return '#settings/catalog' + catalogTail(p.slice(1));
    case 'capacity':
      if (p[1] === 'artifacts') return '#settings/storage';
      if (p[1] === 'heat') return '#capacity/utilisation' + (p[2] ? '/' + p[2] : '');
      if (p[1] === 'pressure') return '#capacity' + (p[2] ? '/pools/' + p[2] : '');
      return null;
    case 'coordination': {
      const map = {control: 'inbox', observe: 'occupancy', maintenance: 'holds', access: 'access'};
      return map[p[1]] ? `#coordination/${map[p[1]]}${p[2] ? '/' + p[2] : ''}` : null;
    }
    case 'fleet':
      if (p[1] && !['host', 'runner', 'runners', 'drift', 'hosts'].includes(p[1])) return `#fleet/host/${p[1]}${p[2] ? '/runner/' + p[2] : ''}`;
      return null;
    default: return null;
  }
}

/* ---------------------------- components ---------------------------- */
function make(esc) {
  /* The segmented control under a destination's title. counts: {sub: n}. */
  const seg = (dest, active, counts = {}) => {
    const d = DEST[dest];
    if (!d || !d.subs.length) return '';
    return `<nav class="seg" aria-label="${esc(d.label)} views">${d.subs.map(([id, label]) =>
      `<a href="${esc(href(dest, id))}"${id === active ? ' aria-current="page"' : ''}>${esc(label)}${counts[id] ? ` <span class="mono">(${esc(counts[id])})</span>` : ''}</a>`).join('')}</nav>`;
  };
  /* A page header: title, one sub-line, the segmented control, optional actions. */
  const header = ({dest, sub, title, line = '', actions = '', counts}) =>
    `<header class="page-head"><div class="page-title"><h1>${esc(title)}</h1>${line ? `<p class="page-line">${line}</p>` : ''}</div>${seg(dest, sub, counts)}${actions ? `<div class="page-actions">${actions}</div>` : ''}</header>`;
  /* An entity chip: glyph, name, optional state word; links to the entity's one page. */
  const chip = (kind, id, label = id, glyph = '', word = '') =>
    `<a class="echip mono" href="${esc(entityHref(kind, id))}" data-entity="${esc(kind)}:${esc(id)}">${glyph ? `<span class="g">${glyph}</span>` : ''}${esc(label)}${word ? ` <span class="w">${esc(word)}</span>` : ''}</a>`;
  return {seg, header, chip};
}
function href(dest, sub) {
  const base = {now: '#now', fleet: '#fleet', capacity: '#capacity', jobs: '#jobs', prs: '#prs', releases: '#releases', coordination: '#coordination', journal: '#journal', settings: '#settings'}[dest];
  const first = DEST[dest]?.subs[0]?.[0];
  if (!sub || sub === first) return base === '#settings' && sub ? '#settings/recovery' : base;
  return `${base}/${sub}`;
}
function entityHref(kind, id) {
  const s = String(id);
  switch (kind) {
    case 'host': return '#fleet/host/' + enc(s);
    case 'runner': return '#fleet/runner/' + enc(s); // name, Forgejo id or guarded resource id
    case 'pool': return '#capacity/pools/' + enc(s);
    case 'vm': return '#capacity/overflow/' + enc(s);
    case 'task': return '#jobs/task/' + enc(s);
    case 'job': return '#jobs/job/' + enc(s); // a Forgejo job id, which is what the journal's job entities carry
    case 'pr': { const m = /^(.+)#(\d+)$/.exec(s); return m ? `#prs/${m[1].split('/').map(enc).join('/')}/${m[2]}` : '#prs'; }
    case 'incident': return '#now/incident/' + enc(s);
    case 'hold': return '#coordination/hold/' + enc(s);
    case 'request': return '#coordination/request/' + enc(s);
    case 'action': return '#journal/action/' + enc(s);
    case 'app': return '#releases/' + enc(s);
    case 'batch': return '#prs/lane/batch/' + enc(s);
    default: return '#now';
  }
}

/* The ⌘K palette's index: destinations and every entity the snapshot names. */
function paletteIndex(snap) {
  const out = [];
  for (const d of DESTS) {
    out.push({label: d.label, hint: 'destination', href: href(d.id)});
    for (const [id, label] of d.subs.slice(1)) out.push({label: `${d.label} › ${label}`, hint: 'view', href: href(d.id, id)});
  }
  if (!snap) return out;
  const hosts = new Set();
  for (const r of snap.runners || []) { if (r.host) hosts.add(r.host); out.push({label: r.name || String(r.id), hint: `runner · ${r.host || ''}`, href: r.host ? `#fleet/host/${enc(r.host)}` : '#fleet'}); }
  for (const h of hosts) out.push({label: h, hint: 'host', href: `#fleet/host/${enc(h)}`});
  for (const p of snap.pools || []) out.push({label: p.name || p.key, hint: 'pool', href: '#capacity/pools/' + enc(p.name || p.key || '')});
  const jobs = snap.jobs || {};
  for (const j of [...(jobs.running || []), ...(jobs.waiting || []), ...(jobs.blocked || [])]) if (j.task_id || j.job_id) out.push({label: j.name || j.job || String(j.job_id), hint: `job · ${j.repo || ''}${j.pr ? ' #' + j.pr : ''}`, href: j.task_id ? entityHref('task', j.task_id) : entityHref('job', j.job_id)});
  for (const pr of snap.prs || []) out.push({label: `#${pr.number} ${pr.title || ''}`, hint: `PR · ${pr.repo}`, href: entityHref('pr', `${pr.repo}#${pr.number}`)});
  return out;
}
function paletteMatch(index, text, limit = 12) {
  const q = String(text || '').toLowerCase().trim();
  if (!q) return index.slice(0, limit);
  const scored = [];
  for (const it of index) {
    const l = it.label.toLowerCase(), i = l.indexOf(q);
    if (i >= 0) scored.push([i === 0 ? 0 : 1, l.length, it]);
    else if (it.hint.toLowerCase().includes(q)) scored.push([2, l.length, it]);
  }
  return scored.sort((a, b) => a[0] - b[0] || a[1] - b[1]).slice(0, limit).map(s => s[2]);
}

window.CIFleetShell = {DESTS, DEST, resolve, upgrade, href, entityHref, make, paletteIndex, paletteMatch};
window.CIFleetPages = window.CIFleetPages || {};
})();
