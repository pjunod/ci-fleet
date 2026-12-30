/* AWS overflow: the cloud pools beside the local fleet. Read-only: the console never launches or ends a VM.
   Data: /api/overflow (Capacity's AWS overflow view) and snapshot.overflow (Runners and Queue marks).
   Unknown is never zero: when the scaler's status is missing, stale or ungathered, live values read "unknown". */
(function(root){
  'use strict';
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const list=v=>Array.isArray(v)?v:[];
  const known=v=>typeof v==='number'&&Number.isFinite(v);
  function dur(s){
    if(!known(s))return 'unknown';s=Math.max(0,Math.round(s));
    if(s<60)return `${s}s`;if(s<3600)return `${Math.floor(s/60)}m`;
    if(s<86400)return `${Math.floor(s/3600)}h ${Math.floor(s%3600/60)}m`;return `${Math.floor(s/86400)}d ${Math.floor(s%86400/3600)}h`;
  }
  const when=v=>known(v)&&v>0?new Date(v*1000).toLocaleString([],{month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}):'unknown time';
  const hours=v=>known(v)?`${v.toFixed(1)} VM-h`:'unknown';
  const usd=v=>known(v)?`$${v.toFixed(2)}`:'unknown';
  const market=spot=>spot===true?'spot':spot===false?'on demand':'unknown market';
  const PHASE_DOT={launching:'dimdot',preparing:'dimdot',ready:'idle',busy:'busy',draining:'paused',closed:'off',unknown:'dimdot'};
  const dot=k=>`<span class="dot ${esc(k)}" aria-hidden="true"></span>`;
  const EVENT_TONE={launch:'',ready:'',drain:'amber',terminate:'',close:'',delete_runner:'',launch_failed:'coral',ceiling:'coral',
    breaker:'coral',mirror:'amber',heartbeat_failed:'amber',error:'coral',vanished:'coral'};
  const HOLD={covered:'no uncovered job past the wait',
    spacing:'launches are spaced',paused:'launches are paused by a drain',max_vms:'the pool is at its maximum',
    ceiling:'the monthly VM-hour ceiling is reached',breaker:'the breaker is open',mirror:'the mirror lacks a pinned image'};

  function validate(d){
    if(d?.schema_version!==1||!['ok','stale','missing','invalid'].includes(d.state)||typeof d.live!=='boolean')throw Error('Incompatible overflow data');
    return d;
  }

  function createController(get,changed,clock=()=>Date.now()/1000,timeout=10000){
    const s={data:null,receivedAt:null,error:null,loading:false};let busy=false;
    async function poll(){
      if(busy)return;busy=true;s.loading=true;
      const controller=new root.AbortController();let timer;
      try{
        const d=await Promise.race([get('/api/overflow',{signal:controller.signal}),new Promise((_,reject)=>{timer=setTimeout(()=>{controller.abort();reject(Error('Request deadline exceeded'));},timeout);})]);
        s.data=validate(d);s.receivedAt=clock();s.error=null;
      }catch(e){s.error=e.message;}
      finally{clearTimeout(timer);busy=false;s.loading=false;changed();}
    }
    return {state:s,poll};
  }

  /* -- marks for the Runners and Queue views ----------------------------------------------------------------- */
  function runnerPill(mark){
    if(!mark||!mark.cloud)return '';
    const parts=['AWS',mark.pool,mark.type,mark.spot===null||mark.spot===undefined?null:market(mark.spot),mark.zone].filter(Boolean);
    const title=`AWS overflow VM ${mark.instance_id} (${mark.state}). Registered and deleted by the overflow scaler; no ci-fleet agent runs on it, so its usage is not sampled.`+
      (mark.in_ledger===false?' No open VM in the scaler ledger owns this registration: the scaler deletes it on its next tick.':'');
    return `<span class="pill cloud" title="${esc(title)}">${esc(parts.join(' · '))}</span>${mark.in_ledger===false?'<span class="pill coral" title="No open VM in the scaler ledger owns this registration">no VM in ledger</span>':''}`;
  }
  function cloudHostNote(marks){
    const state=marks?.live?'':` Overflow state ${esc(marks?.state||'unknown')}${marks?.reason?`: ${esc(marks.reason)}`:''}.`;
    return `<div class="ovf-host-note">AWS overflow VMs, run by the overflow scaler on host3. They carry no ci-fleet agent, so host and job usage are not sampled.${state} <a href="#capacity/overflow">AWS overflow</a></div>`;
  }
  function jobHint(hint,now){
    if(!hint)return '';
    const tone=hint.cloud===false?'dim':hint.held&&['ceiling','breaker','mirror','paused','max_vms'].includes(hint.held)?'amber':'';
    const eta=known(hint.eta)?(hint.eta<=now?' · now':` · about ${esc(dur(hint.eta-now))}, at ${esc(when(hint.eta))}`):'';
    return `<p class="ovf-hint ${tone}"><span class="eyebrow">AWS overflow</span> ${esc(hint.text)}${eta}</p>`;
  }
  /* The Runners view's evidence panel for an overflow registration: its AWS facts, not local maintenance. */
  function runnerEvidence(r,mark){
    const m=mark||{};
    const values=[['Provider','AWS overflow (cloud capacity)'],['Pool',m.pool],['Instance',m.instance_id],['Shape',[m.type,m.spot===true?'spot':m.spot===false?'on demand':null].filter(Boolean).join(' · ')],
      ['Zone',m.zone],['Phase',m.state],['Version',r.version],['Labels',list(r.labels).join(', ')],
      ['Maintenance','None kept: the VM starts fresh at each launch, has no ci-fleet agent, and the overflow scaler drains and ends it']];
    return `<section class="runner-evidence" aria-label="Cloud capacity"><h3>Cloud capacity</h3><p class="mono">${esc(r.name)}</p><dl>${values.map(([k,v])=>`<div><dt>${esc(k)}</dt><dd>${esc(v||'unknown')}</dd></div>`).join('')}</dl>`+
      `${m.in_ledger===false?'<p class="coral small">No open VM in the scaler ledger owns this registration; the scaler deletes it on its next tick.</p>':''}<div class="btnrow"><a href="#capacity/overflow" class="btn sm">AWS overflow</a></div></section>`;
  }
  function summary(marks){
    if(!marks)return '';
    if(!marks.live)return `<p class="ovf-summary amber">AWS overflow: state ${esc(marks.state)}${marks.reason?` (${esc(marks.reason)})`:''}. <a href="#capacity/overflow">Details</a></p>`;
    const vms=Object.values(marks.runners||{}),cloudJobs=Object.values(marks.jobs||{}).filter(h=>h.cloud);
    return `<p class="ovf-summary">AWS overflow: ${esc(vms.length)} cloud runner${vms.length===1?'':'s'} registered · ${esc(cloudJobs.length)} waiting job${cloudJobs.length===1?'':'s'} a pool covers. <a href="#capacity/overflow">Details</a></p>`;
  }

  /* -- the Capacity view ---------------------------------------------------------------------------------------- */
  function vmRow(vm,now){
    const reason=vm.drain_reason?`<span class="${vm.drain_reason==='spot interruption'?'coral':'dim'}">${esc(vm.drain_reason)}</span>`:'';
    const idle=vm.state==='ready'&&known(vm.idle_since)?`<span class="dim">idle ${esc(dur(now-vm.idle_since))}</span>`:'';
    return `<div class="ovf-row" data-key="ovf-vm-${esc(vm.instance_id)}">${dot(PHASE_DOT[vm.state]||'dimdot')}<span class="mono">${esc(vm.instance_id)}</span>`+
      `<span><strong>${esc(vm.state)}</strong></span><span>${esc(vm.pool)}</span><span class="mono">${esc(vm.type)}</span><span>${esc(market(vm.spot))}</span>`+
      `<span class="mono">${esc(vm.zone||'zone unknown')}</span><span class="dim">up ${esc(dur(vm.uptime))}</span>`+
      `${known(vm.runner_id)?`<span class="dim mono">runner ${esc(vm.runner_id)}</span>`:''}${idle}${reason}</div>`;
  }
  function gateText(pool,d,now){
    const o=pool.outlook;
    if(!d.live||!o)return '<span class="dim">launch gate unknown</span>';
    const wait=known(o.wait_threshold_s)?o.wait_threshold_s:d.config?.wait_threshold_s;  // a pool may set its own
    if(o.held===null)return '<strong>launching</strong> for jobs waiting past the threshold';
    if(o.held==='spacing')return `next launch allowed in ${esc(dur(o.spacing_until-now))}`;
    if(o.held==='covered'){
      if(!o.waiting)return 'no jobs waiting';
      if(o.old)return `${esc(o.coming)} booting or idle VM${o.coming===1?'':'s'} already cover the jobs waiting past ${esc(dur(wait))}`;
      return known(o.next_threshold)?`the oldest job crosses the ${esc(dur(wait))} wait in ${esc(dur(o.next_threshold-now))}`:'no job past the wait yet';
    }
    return pool.hold?esc(pool.hold):esc(HOLD[o.held]||o.held);
  }
  function poolBlock(pool,d,now){
    const ladder=list(pool.markets).map(([t,spot])=>`${t} ${spot?'spot':'on demand'}`).join(' → ');
    const count=d.live&&known(pool.live_vms)?`${pool.live_vms} of ${pool.max_vms} VMs`:`unknown of ${esc(pool.max_vms)} VMs`;
    const waiting=d.live&&pool.outlook?` · ${esc(pool.outlook.waiting)} waiting, ${esc(pool.outlook.old)} past the wait`:'';
    const vms=(d.vms||[]).filter(v=>v.pool===pool.name);
    return `<section class="ovf-pool" aria-label="Overflow pool ${esc(pool.name)}" data-key="ovf-pool-${esc(pool.name)}"><div class="ovf-head"><h3>${esc(pool.name)}</h3><span><strong>${esc(count)}</strong>${known(pool.draining)&&pool.draining?` · ${esc(pool.draining)} draining`:''}${waiting}</span></div>`+
      `<div class="chips">${list(pool.labels).map(l=>`<span class="chip">${esc(l)}</span>`).join('')}${pool.exact?'<span class="dim small">exact labels only</span>':'<span class="dim small">any subset of these labels</span>'}</div>`+
      `<p class="small">${gateText(pool,d,now)}</p><p class="dim small">Shapes in launch order: ${esc(ladder)}; each tried in every zone before the next.</p>`+
      `${pool.note?`<p class="small amber">${esc(pool.note)}</p>`:''}`+
      `${d.live?(vms.length?vms.map(v=>vmRow(v,now)).join(''):'<p class="dim small">No VMs open.</p>'):''}</section>`;
  }
  function limits(d){
    const sp=d.spend||{},br=d.breaker||{},mirror=d.mirror?.ready;
    const share=known(sp.vm_hours)&&known(sp.ceiling)&&sp.ceiling>0?Math.min(100,sp.vm_hours/sp.ceiling*100):null;
    const cost=`${usd(sp.cost)} estimated${sp.uncosted_hours>0?` · ${hours(sp.uncosted_hours)} without a rate, not costed`:''}`;
    const shapes=list(sp.by_shape).map(s=>`<div class="ovf-row"><span>${esc(s.pool)}</span><span class="mono">${esc(s.type)}</span><span>${esc(market(s.spot))}</span><span>${esc(hours(s.vm_hours))}</span><span class="dim">${known(s.rate)?`at $${esc(s.rate)}/h = ${esc(usd(s.cost))}`:'no rate'}</span></div>`).join('');
    return `<section class="ovf-limits" aria-label="Overflow spend and limits"><h3>Spend and limits</h3>`+
      `<div class="kv"><span>VM-hours in ${esc(known(sp.month_start)?new Date(sp.month_start*1000).toLocaleString('en',{month:'long',year:'numeric',timeZone:'UTC'}):'this month')} (UTC)</span><b>${esc(hours(sp.vm_hours))} of ${esc(sp.ceiling)}</b></div>`+
      `${share!==null?`<span class="mini" role="img" aria-label="${esc(`${share.toFixed(0)}% of the monthly ceiling`)}"><span class="${share>=90?'coral':share>=70?'amber':'green'}" style="width:${share.toFixed(2)}%"></span></span>`:''}`+
      list(sp.own_ceilings).map(o=>`<div class="kv"><span>${esc(o.pool)} pool, its own ceiling</span><b class="${known(o.vm_hours)&&known(o.ceiling)&&o.vm_hours>=o.ceiling?'coral':''}">${esc(hours(o.vm_hours))} of ${esc(o.ceiling)}</b></div>`).join('')+
      `<div class="kv"><span>Cost this month</span><b>${esc(cost)}</b></div>`+
      `<div class="kv"><span>Breaker</span><b class="${br.tripped?'coral':''}">${br.tripped?'open':'closed'} · ${esc(br.failed)} of ${esc(br.threshold)} VMs failed to become ready within ${esc(dur(br.window_s))}</b></div>`+
      `<div class="kv"><span>Mirror</span><b class="${mirror===false?'amber':''}">${mirror===true?'holds every pinned image':mirror===false?'missing a pinned image: launches wait':'unknown'}</b></div>`+
      `<div class="kv"><span>Launches</span><b class="${d.paused?'amber':''}">${d.paused?'paused by a drain':'allowed'}</b></div>`+
      `${shapes?`<details><summary>VM-hours by shape</summary>${shapes}<p class="dim small">Rates are estimates (collector overflow.rates); the AWS bill is the authority.</p></details>`:''}</section>`;
  }
  function closedRow(vm){
    const lost=list(vm.lost).map(t=>`<a class="coral" href="#jobs/task/${esc(t.task_id)}">lost ${esc(t.name||'job')} (job ${esc(t.job_id)})</a>`).join(' ');
    return `<div class="ovf-row" data-key="ovf-closed-${esc(vm.instance_id)}">${dot('off')}<span class="mono">${esc(vm.instance_id)}</span><span>${esc(vm.pool)}</span><span class="mono">${esc(vm.type)}</span><span>${esc(market(vm.spot))}</span><span class="mono">${esc(vm.zone||'zone unknown')}</span>`+
      `<span class="dim">${esc(when(vm.launched))} for ${esc(dur(vm.uptime))}</span><span class="${vm.drain_reason==='spot interruption'?'coral':'dim'}">${esc(vm.drain_reason||'ended')}</span>${lost}</div>`;
  }
  function eventRow(e){
    const tone=EVENT_TONE[e.kind]??'';
    return `<div class="ovf-row ovf-event"><span class="mono dim">${esc(when(e.at))}</span><span class="pill ${tone}">${esc(e.kind)}</span><span class="ovf-detail">${esc(e.detail)}</span></div>`;
  }
  function history(d){
    const closed=list(d.closed),events=list(d.events),spot=closed.filter(v=>v.drain_reason==='spot interruption').length;
    return `<section class="ovf-history" aria-label="Overflow history"><h3>History</h3>`+
      `<p class="dim small">${esc(closed.length)} VMs closed in 30 days${closed.length?`, ${esc(spot)} by spot interruption`:''}. The scaler never reruns a job a spot interruption kills; rerun it like any failed job.${d.lost_complete===false?' Only the newest 500 lost jobs are linked.':''}</p>`+
      `${closed.length?closed.map(closedRow).join(''):''}`+
      `<details${events.length<=20?' open':''}><summary>Ledger events (${esc(events.length)})</summary>${events.map(eventRow).join('')||'<p class="dim small">No events.</p>'}</details></section>`;
  }
  function render(st,now){
    const d=st.data;
    if(!d)return `<section class="ovf" aria-label="AWS overflow"><h2>AWS overflow</h2><p class="dim">${st.error?`Overflow view unavailable: ${esc(st.error)}`:'Loading overflow state…'}</p></section>`;
    const banner=d.live?'':`<p class="ovf-banner amber"><strong>Overflow state ${esc(d.state==='ok'?'unknown':d.state)}.</strong> ${esc(d.reason||'')} Live counts are shown as unknown, not zero.</p>`;
    const head=`<div class="ovf-head"><h2>AWS overflow</h2><a href="#capacity/artifacts">Forgejo artifact storage</a><span class="dim small">${d.generated_at?`scaler status ${esc(dur(d.age))} old · ${esc(d.config?.region||'')} · serves ${esc(d.config?.repo||'')}`:''}</span></div>`;
    if(!d.generated_at)return `<section class="ovf" aria-label="AWS overflow">${head}${banner}</section>`;
    const stray=list(d.stray_runners).length?`<p class="amber small">Forge runners with no open VM in the ledger: ${list(d.stray_runners).map(n=>`<span class="mono">${esc(n)}</span>`).join(', ')}. The scaler deletes them on its next tick.</p>`:'';
    const lastKnown=!d.live&&list(d.last_known_vms).length?`<details><summary>Last known VMs (${esc(d.last_known_vms.length)}), as of ${esc(when(d.generated_at))}</summary>${d.last_known_vms.map(v=>vmRow(v,now)).join('')}</details>`:'';
    const cfg=d.config||{};
    const rules=`<p class="dim small">A pool launches one VM after a job has waited ${esc(dur(cfg.wait_threshold_s))}, at least ${esc(dur(cfg.launch_spacing_s))} apart, and ends a VM after ${esc(dur(cfg.idle_limit_s))} idle. Launch template versions, one per zone: ${esc(list(cfg.launch_template_versions).join(', '))}.</p>`;
    return `<section class="ovf" aria-label="AWS overflow">${head}${banner}${rules}${stray}${list(d.pools).map(p=>poolBlock(p,d,now)).join('')}${lastKnown}${limits(d)}${history(d)}</section>`;
  }

  root.CIFleetOverflow={createController,validate,render,runnerPill,runnerEvidence,cloudHostNote,jobHint,summary,dur};
})(typeof window!=='undefined'?window:globalThis);
