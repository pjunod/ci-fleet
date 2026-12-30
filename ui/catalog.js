/* Job definitions and image inventory, separate from scheduler attempts. */
(() => {
  const fields = [
    ['vcpus', 'vCPUs', 1, 256],
    ['memory_mib', 'Memory (MiB)', 1, 1048576],
    ['swap_mib', 'Swap (MiB)', 0, 1048576],
    ['disk_gib', 'Disk (GiB)', 1, 16384],
  ];
  // The canonical route: Settings › Catalog (#settings/catalog/<jobs|images>/<key>); #catalog redirects there.
  const href = (tab, key = '') => '#settings/catalog/' + tab + (key ? '/' + encodeURIComponent(key) : '');
  function parse(hash) {
    const match = /^#(?:settings\/)?catalog(?:\/(jobs|images)(?:\/([^/]+))?)?$/.exec(hash);
    if (!match) return null;
    let key = '';
    try { key = decodeURIComponent(match[2] || ''); } catch { /* Open the list. */ }
    return {name: 'catalog', tab: match[1] || 'jobs', key};
  }
  const number = (form, key) => form.get(key) === '' ? null : Number(form.get(key));
  const short = digest => digest?.replace(/^sha256:/, '').slice(0, 12) || '—';
  const mib = bytes => Number.isFinite(bytes) ? `${(bytes / 2 ** 20).toLocaleString(undefined,{maximumFractionDigits:1})} MiB` : '—';
  const title = (job, id) => job?.name || job?.definition?.name || job?.job_id || id;
  const triggerLabels = {
    automatic:'Triggered by Forgejo', called_automatically:'Called by an automatic workflow',
    manual:'Manual dispatch', reusable:'Reusable workflow job', workflow_call:'Workflow call',
    other_forge:'GitHub-only condition', unknown:'Trigger unclassified',
  };

  function create(load, submit, refresh) {
    const state = {data:null, repo:'', error:'', info:'', edit:false, busy:false, search:'', scope:'all', packageSearch:new Map()};
    let call = 0, auth = 0, refreshAfterChange = false;
    const url = repo => '/api/catalog' + (repo ? '?' + new URLSearchParams({repo}) : '');
    async function poll() {
      if (state.busy) { refreshAfterChange = true; return; }
      const request = ++call;
      try {
        const data = await load(url(state.repo));
        if (request === call) { state.data = data; state.repo = data.repo; state.error = ''; }
      } catch (error) {
        if (request === call) state.error = error.message;
      }
      refresh();
    }
    // Returns {ok, message} for the review sheet that ran it.
    async function change(action, body = {}) {
      if (state.busy || !state.data?.editable) return {ok: false, message: 'The catalog is not editable from this sign-in.'};
      ++call;
      state.busy = true;
      state.error = ''; state.info = '';
      refresh();
      const repo = state.repo;
      const authorization = auth;
      try {
        const data = await submit(url(repo), {action, revision:state.data.revision, ...body});
        if (repo !== state.repo || authorization !== auth) return {ok: true, message: 'recorded; the view moved on since.'};
        state.data = data;
        state.edit = false;
        const tab = action.endsWith('image') ? 'images' : 'jobs';
        if (action.startsWith('save')) {
          const key = tab === 'images' ? body.digest : [data.branch, body.workflow, body.job_id].join(':');
          location.hash = href(tab, key);
        } else if (action.startsWith('remove')) {
          location.hash = href(tab);
        }
        state.info = action === 'sync' ? 'Synced from Forgejo.' :
          action.startsWith('remove') ? 'Removed from the catalog.' : 'Saved.';
        return {ok: true, message: state.info};
      } catch (error) { if (authorization === auth) state.error = error.message; return {ok: false, message: error.message}; }
      finally {
        state.busy = false;
        if (refreshAfterChange) { refreshAfterChange = false; await poll(); }
        else refresh();
      }
    }
    // A submitted edit form as the change it asks for: [action, body].
    function formChange(target) {
      const kind = target.dataset.catalogForm;
      const values = new FormData(target);
      if (kind === 'job') {
        return ['save_job', {
          workflow:values.get('workflow'), job_id:values.get('job_id'), name:values.get('name'),
          profile:Object.fromEntries(fields.map(([key]) => [key, number(values, key)])),
          evidence:values.get('evidence'), image_digests:values.getAll('image'),
        }];
      }
      return ['save_image', {
          digest:values.get('digest'), name:values.get('name'), kind:values.get('kind'),
          architecture:values.get('architecture'), size_bytes:number(values, 'size_bytes'),
          created:values.get('created'), build_source:values.get('build_source'),
          sbom:values.get('sbom'), inventory:values.get('inventory'),
      }];
    }
    return {state, poll, formChange, change, forgetAuthorization() {
      ++auth; ++call;
      if (state.data) state.data = {...state.data, editable:false};
      state.edit = false;
    }, select(repo) {
      ++call;
      state.packageSearch.clear();
      state.repo = repo; state.data = null; state.edit = false; state.search = ''; state.info = ''; state.error = '';
      if (location.hash !== href(parse(location.hash)?.tab || 'jobs')) {
        location.hash = href(parse(location.hash)?.tab || 'jobs');
      } else poll();
      refresh();
    }};
  }

  function observed(jobs, repo, snapshot) {
    const basename = path => path?.split('/').at(-1);
    const candidates = new Map();
    for (const [key, item] of Object.entries(jobs)) {
      const source = item.definition;
      if (!source || item.missing_from_source || !source.forge_name ||
          source.forge_name.includes('${{') || !source.runner_labels?.length) continue;
      for (const workflow of new Set([source.workflow, ...(source.entrypoints || [])].map(basename))) {
        const identity = JSON.stringify([workflow, source.forge_name]);
        candidates.set(identity, candidates.has(identity) ? null : key);
      }
    }
    const results = new Map();
    const groups = snapshot?.jobs || {};
    for (const [group, list] of Object.entries({
      running:groups.running, waiting:groups.waiting, blocked:groups.blocked, finished:snapshot?.finished,
    })) {
      for (const attempt of Array.isArray(list) ? list : []) {
        if (attempt.repo !== repo) continue;
        const key = candidates.get(JSON.stringify([basename(attempt.workflow), attempt.name]));
        if (key && !results.has(key)) results.set(key, {attempt, group});
      }
    }
    return results;
  }

  window.CIFleetCatalog = {parse, create, href, title, short, mib, fields, triggerLabels, observed};
})();
