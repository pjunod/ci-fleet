/* Guarded runners: the runner page's recovery sections, explicit reviewed manual starts, one POST, read-only uncertainty lookup. */
(function(root) {
  'use strict';
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const validId=v=>typeof v==='string'&&/^[a-f0-9]{32}$/.test(v);
  const known=v=>typeof v==='number'&&Number.isFinite(v);
  const list=v=>Array.isArray(v)?v:[];
  const when=v=>known(v)&&v>0?new Date(v*1000).toLocaleString([], {month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}):'unknown';
  const age=(now,t)=>!known(t)?'unknown':now<t?'just now':now-t<90?`${Math.round(now-t)} s ago`:now-t<5400?`${Math.round((now-t)/60)} min ago`:now-t<172800?`${Math.round((now-t)/3600)} h ago`:`${Math.round((now-t)/86400)} days ago`;
  const span=s=>!known(s)?'unknown':s%3600===0?`${s/3600} h`:s%60===0?`${s/60} min`:`${s} s`;

  /* Each supervisor refusal code in plain language, grouped by the condition it fails. */
  const CHECKS=[
    {key:'stopped',problem:true,label:op=>op==='start_service'?'The service has failed':'The VM is stopped',ok:'It is stopped and Forgejo shows it offline',codes:{
      vm_is_not_explicitly_stopped:'It is running',service_is_not_explicitly_failed:'The service is running',
      registration_is_not_offline_for_stopped_vm:'Forgejo shows the runner online',registration_is_not_offline_for_failed_service:'Forgejo shows the runner online',
      no_current_bound_offline_episode:'No current offline incident is bound to this runner'}},
    {key:'demand',problem:true,label:()=>'Jobs are waiting that it can take',ok:'Eligible jobs are waiting for it',codes:{no_eligible_ready_demand:'No waiting job needs it'}},
    {key:'busy',neutral:true,label:()=>'Not busy with a job',ok:'It is not running a job',codes:{registered_resource_has_active_job:'It is running a job'}},
    {key:'fresh',label:()=>'Evidence is fresh',ok:'Owner agent and Forgejo evidence are within the policy limit',codes:{
      policy_owner_age_exceeded:'The owner agent’s last report is older than the policy limit',policy_forge_age_exceeded:'Forgejo evidence is older than the policy limit',
      committed_observation_unavailable:'The collector has no current committed observation',forge_runners_stale_or_incomplete:'The Forgejo runner list is stale or incomplete',
      forge_queue_stale_or_incomplete:'The Forgejo job queue is stale or incomplete',forge_poll_stale_or_incomplete:'The Forgejo poll is stale',
      bound_owner_evidence_stale_or_incomplete:'The owner agent’s evidence is stale or incomplete',clock_regressed:'The collector clock moved backwards'}},
    {key:'qualified',label:()=>'Qualification is current',ok:'Reviewed mapping and owner software match',codes:{
      automatic_qualification_missing:'It is not qualified for automatic starts',reviewed_qualification_expired:'Its reviewed qualification has expired',
      installed_owner_contract_unqualified:'The installed owner software is not the reviewed version',owner_service_binding_unqualified:'The owner does not report the reviewed service binding',
      resource_identity_changed:'The VM identity differs from the reviewed one',registration_missing_or_ambiguous:'Its Forgejo registration is missing or ambiguous',
      registration_name_ambiguous:'Another Forgejo registration has the same name',registration_labels_changed:'Its Forgejo labels differ from the reviewed ones',
      registration_scope_changed:'Its Forgejo scope differs from the reviewed one',supervisor_owner_protocol_unavailable:'The owner agent does not accept supervisor commands',
      action_not_allowlisted:'The policy does not allow this kind of start',reviewed_precondition_changed:'The reviewed owner state changed; review again',
      reviewed_plan_expired:'The reviewed plan expired; review again',reviewed_source_window_expired:'The evidence window closed; review again'}},
    {key:'budget',label:()=>'Budget allows a start',ok:'No start used this hour and no cooldown',codes:{
      resource_hourly_attempt_limit:'It already had its start this hour',resource_cooldown:'It is cooling down after a start',
      episode_already_attempted:'This incident already had its one attempt',one_manual_qualification_action_already_consumed:'Its single qualification start is already used'}},
    {key:'inflight',label:()=>'Nothing else is in flight',ok:'No other start on this host or anywhere in the fleet',codes:{
      global_inflight_limit:'Another start is in flight in the fleet',physical_host_inflight_limit:'Another start is in flight on this host',
      host_has_unresolved_guarded_work:'Earlier recovery work on this host is unresolved',legacy_owning_tool_work_unresolved:'An earlier manual control on it is unresolved',
      legacy_control_admission_in_progress:'A manual control is being admitted right now',eligible_pickup_unresolved:'An earlier recovery is still waiting for a job pickup',
      eligible_running_job_placement_uncertain:'A running job’s placement is uncertain',
      owning_watchdog_backoff:'Its watchdog is backing off'}},
    {key:'paused',label:()=>'Not paused or in maintenance',ok:'No operator marker on this runner',codes:{
      owner_maintenance_intent:'The owner marked it for maintenance',mode_observe:'The policy only observes; it never starts anything',
      mode_manual:'Automatic starts are paused fleet-wide (manual mode)',resource_not_allowlisted:'Guarded recovery is paused for this runner'}},
    {key:'hold',label:()=>'No safety hold',ok:'Fleet-wide hold clear · this runner’s breaker closed',codes:{
      global_breaker_open:'The fleet-wide safety hold is on',resource_breaker_open:'This runner’s breaker is open',
      contradictory_identity_requires_global_hold:'Contradictory identity evidence requires the safety hold',
      supervisor_storage_or_authority_unhealthy:'The supervisor’s storage or authority is unhealthy',operations_or_recovery_storage_unhealthy:'Operations or recovery storage is unhealthy',
      ordinary_storage_capacity_unavailable:'Operations storage is nearly full',policy_audit_capacity_unavailable:'The policy change log is full'}},
  ];
  const SENTENCES=Object.assign({},...CHECKS.map(c=>c.codes),{policy_mode_does_not_allow_manual_execution:'The policy mode does not allow manual starts'});
  const sentence=code=>Object.hasOwn(SENTENCES,code)?SENTENCES[code]:String(code);
  function checklist(refusals,operation){
    const codes=new Set(list(refusals)),claimed=new Set();
    const rows=CHECKS.map(c=>{const hit=Object.keys(c.codes).filter(k=>codes.has(k));hit.forEach(k=>claimed.add(k));
      return {key:c.key,problem:!!c.problem,neutral:!!c.neutral,label:c.label(operation),pass:!hit.length,detail:hit.length?hit.map(k=>c.codes[k]).join(' · '):c.ok};});
    const unknown=[...codes].filter(k=>!claimed.has(k));
    if(unknown.length)rows.push({key:'other',problem:false,label:'Other recorded reasons',pass:false,detail:unknown.join(' · ')});
    return rows;
  }
  function verdict(decision,rows,now,res={}){
    if(!decision)return {tone:'',text:'Not yet checked'};
    // A consideration older than two check intervals no longer describes the runner.
    if(known(now)&&known(decision.at)&&now-decision.at>150)return {tone:'amber',text:`Unknown — the last check is ${age(now,decision.at)}${known(res.next_consider_at)&&res.next_consider_at<now-30?'; the supervisor has not checked since':''}`};
    if(decision.decision!=='refused')return {tone:'amber',text:'Yes — it is starting it now'};
    const [stopped,demand]=rows,blocking=rows.filter(r=>!r.pass&&!r.problem&&!r.neutral);
    if(!stopped.pass)return {tone:'green',text:'No — nothing is wrong'};
    if(!demand.pass)return {tone:'',text:'No — no job is waiting for it'};
    if(decision.would_start)return {tone:'amber',text:'Not automatically — automatic starts are paused'};
    return {tone:'amber',text:'No — '+(blocking[0]?blocking[0].detail.split(' · ')[0].replace(/^./,c=>c.toLowerCase()):'it is held back')};
  }

  /* One row per enrolled guarded runner, joined to its Forgejo registration through the capacity inventory. */
  function runners(supervisor,inventory,snapshot,{now=Date.now()/1000,inventoryNote=null}={}){
    const snapAge=known(snapshot?.generated)?now-snapshot.generated:null,snapFresh=snapshot&&snapshot.fresh!==false&&snapAge!=null&&snapAge>=-5&&snapAge<=20;
    const policy=supervisor?.policy||{},allow=new Set(list(policy.resources).map(r=>r.resource_id));
    const inv=new Map(list(inventory).filter(v=>validId(v.resource_id)).map(v=>[v.resource_id,v]));
    const regs=list(snapshot?.runners),byUuid=new Map(regs.filter(r=>r.uuid).map(r=>[r.uuid,r])),byName=new Map(regs.map(r=>[r.name,r]));
    return list(supervisor?.resources).map(r=>{
      const item=inv.get(r.resource_id),reg=item?(byUuid.get(item.uuid)||byName.get(item.name)||null):null;
      const refusals=new Set(list(r.decision?.refusals));
      // Healthy needs a fresh fleet view and the runner's own fresh paired owner/Forgejo proof, not registration alone.
      const proof=r.service_proof||{},proofAge=known(proof.at)?now-proof.at:null,proofFresh=(proof.count||0)>=2&&proofAge!=null&&proofAge>=0&&proofAge<=15;
      const evidenceAge=Math.max(snapAge??Infinity,proofAge??Infinity);
      const uncertain=`Status uncertain — evidence ${Number.isFinite(evidenceAge)?Math.round(evidenceAge)+' s old':'age unknown'}`;
      let word='Status unknown',tone='';
      if(r.breaker){word='Breaker open';tone='coral';}
      else if(reg&&reg.online===true){if(snapFresh&&proofFresh){word=Number(reg.busy)>0?'Healthy · running a job':'Healthy · idle';tone='green';}else word=uncertain;}
      else if(reg&&reg.online===false){if(snapFresh){word=r.decision?.would_start?'Offline · would recover':'Offline';tone='amber';}else word=uncertain;}
      else word=`Forgejo registration not matched${inventoryNote?` (${inventoryNote})`:''}${refusals.has('vm_is_not_explicitly_stopped')||refusals.has('service_is_not_explicitly_failed')?' · owner reports it running':''}`;
      return {id:r.resource_id,name:r.name,host:r.physical_host_id||item?.physical_host_id||'unknown host',operation:r.operation||'start_vm',
        allowlisted:allow.has(r.resource_id),registration:reg,registrationName:item?.name||reg?.name||null,word,tone,resource:r};
    });
  }

  function createController(get,post,changed,clock=()=>Date.now()/1000,storage=null,timeout=10000) {
    const s={resources:[],selected:null,plan:null,error:null,loading:false,submitting:false,request:null,result:null,
      historyId:null,history:null};
    let generation=0,busy=false;
    async function bounded(call){
      const controller=new root.AbortController();let timer;
      try{return await Promise.race([call({signal:controller.signal}),new Promise((_,reject)=>{
        timer=setTimeout(()=>{controller.abort();reject(Error('Request deadline exceeded'));},timeout);
      })]);}finally{clearTimeout(timer);}
    }
    function review(){
      if(!s.plan?.eligible||s.plan.valid_until<=clock())throw Error('Plan expired or refused; refresh before reviewing');
      return JSON.parse(JSON.stringify(s.plan));
    }
    try { const saved=JSON.parse(storage?.getItem('cifleet.recovery.request')||'null');
      if(saved&&validId(saved.resource_id)&&validId(saved.request_id)&&typeof saved.actor==='string')s.request=saved;
    } catch (_) { /* absent or corrupt storage grants no authority */ }
    function save(){try { storage?.setItem('cifleet.recovery.request',JSON.stringify(s.request)); }catch(_){} }
    async function loadHistory(g){
      const id=s.historyId;if(!validId(id))return;
      try{
        const [detail,journal]=await Promise.all([bounded(o=>get('/api/actions/'+id,o)),bounded(o=>get('/api/journal?'+new URLSearchParams({action_id:id,limit:'10'}),o))]);
        if(g===generation&&s.historyId===id&&detail?.action?.action_id===id)s.history={action:detail.action,events:list(journal?.events)};
      }catch(_){if(g===generation&&s.historyId===id)s.history={error:'Recovery history unavailable right now.'};}
    }
    async function poll() {
      if(busy)return;busy=true;const g=generation;
      try {
        const data=await bounded(options=>get('/api/recovery/resources',options));
        if(data?.schema_version!==1||!Array.isArray(data.resources))throw Error('Incompatible recovery metadata');
        if(g!==generation)return;
        s.resources=data.resources;s.error=data.recovery_error||data.verification_error||null;
        if(s.selected&&!s.submitting&&!s.request){
          const plan=await bounded(options=>get('/api/recovery/plan?resource_id='+s.selected,options));
          if(g===generation){if(plan?.schema_version!==1||plan.resource_id!==s.selected)throw Error('Incompatible recovery plan');s.plan=plan;}
        }
        if(s.selected)await loadHistory(g);
      } catch(e){if(g===generation){s.error=e.message;s.plan=null;}}
      finally {busy=false;s.loading=false;changed();}
    }
    function select(resourceId){
      const next=validId(resourceId)?resourceId:null;
      if(s.selected===next)return next?poll():undefined;
      // Switch the displayed runner even while a submission is in flight; that submission keeps its own
      // request identity and is resolved from its stored record, not from the selected plan.
      generation++;s.selected=next;s.plan=null;s.history=null;s.loading=!!next;changed();
      if(next&&!s.submitting)poll();
    }
    function track(actionId){const id=validId(actionId)?actionId:null;if(id!==s.historyId){s.historyId=id;s.history=null;}}
    async function lookup(){
      if(!s.request||s.submitting)return;
      const request=s.request;s.submitting=true;changed();
      try { const data=await bounded(options=>get('/api/recovery/request?'+new URLSearchParams(request),options));
        if(!validId(data?.action_id))throw Error('No recorded action identity');
        s.result=data;s.request=null;save();s.error=null;
      }catch(e){s.error='Submission unresolved: '+e.message+'. Keep this request ID; absence is not proof of no action.';}
      finally{s.submitting=false;changed();}
    }
    async function submit(reason,token,actor,reviewedPlan=s.plan){
      if(s.submitting||s.request)throw Error('An earlier submission must be resolved first');
      const p=reviewedPlan;
      if(!p?.eligible||p.valid_until<=clock())throw Error('Plan expired or refused; refresh before reviewing');
      if(!reason.trim()||!token||!actor)throw Error('Sign in and supply a recovery reason');
      const requestId=Array.from(root.crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');
      const body={resource_id:p.resource_id,plan_hash:p.plan_hash,precondition:p.precondition,valid_until:p.valid_until,
        authorization_seconds:15,request_id:requestId,reason:reason.trim()};
      s.request={actor,resource_id:p.resource_id,request_id:requestId};save();s.submitting=true;s.result=null;changed();
      try {
        const response=await bounded(options=>post('/api/recovery/start',body,token,options));
        if(!response.ok){
          if([400,401,403,404,409].includes(response.status)&&typeof response.data?.error==='string'){
            s.request=null;save();s.plan=null;s.error='Request refused: '+response.data.error;return;
          }
          throw Error(response.data?.error||'HTTP '+response.status);
        }
        if(!validId(response.data?.action_id))throw Error('Response lacks recorded action identity');
        s.result=response.data;s.request=null;save();s.plan=null;s.error=null;
      }catch(e){s.error='Submission unresolved: '+e.message+'. Check the recorded request; this console will not resubmit.';}
      finally{s.submitting=false;changed();}
    }
    return {state:s,poll,select,track,review,submit,lookup};
  }

  function requestStatus(s,rows=[]){
    const request=s.request,who=request&&(rows.find(r=>r.id===request.resource_id)?.name||'a guarded runner');
    return `${s.error?`<p class="flat-warn" role="status">${esc(s.error)}</p>`:''}${request?`<div class="flat-warn" data-key="recovery-request"><strong>Submission awaiting a recorded result</strong><p>Start of ${esc(who)} · request <code>${esc(request.request_id)}</code> · ${esc(request.actor)}. This console will not resubmit it.</p><p><button type="button" class="btn" data-act="recovery-lookup" ${s.submitting?'disabled':''}>Look up request</button></p></div>`:''}${s.result?`<p role="status">Start recorded: ${esc(String(s.result.state||'').replace(/_/g,' '))} · <a href="#journal/action/${esc(s.result.action_id)}">Inspect action and verification</a>. A recorded start is not yet a recovery.</p>`:''}`;
  }
  function eventText(e){
    const p=e.payload||{};
    if(e.kind==='guarded_postcondition_observed')return p.level==='pickup_verified'?'job picked up, recovery verified':p.level==='service_restored'?'service back up, waiting for a job pickup':'evidence '+String(p.current_evidence||'unknown').replace(/_/g,' ');
    if(e.kind==='guarded_owner_receipt')return 'owner received the start request';
    if(e.kind==='supervisor_attempt_admitted')return 'supervisor asked the owner to start it';
    return String(e.kind||'event').replace(/_/g,' ')+(p.state?' ('+String(p.state).replace(/_/g,' ')+')':'');
  }
  function history(s,r,now){
    const h=s.history,res=r.resource,rows=[];
    if(h?.action){const a=h.action,v=a.verification||{};
      const outcome=v.level==='pickup_verified'?['Recovered','green']:v.level==='service_restored'?['Service up · pickup pending','amber']:a.protection==='potentially_active'?['In progress','amber']:['Not verified',''];
      rows.push(`<div class="row hist" data-key="h-action"><span class="mono dim">${esc(when(a.created_at))}</span><span><strong>${a.actor==='supervisor'||a.origin==='supervisor'?'Automatic start':'Start requested by '+esc(a.actor||'an operator')}</strong>${a.target?.reason?` — “${esc(a.target.reason)}”`:''}: ${list(h.events).slice(0,4).reverse().map(e=>esc(eventText(e))).join('; ')||'no journal entries retained'}. <a href="#journal/action/${esc(a.action_id)}">Details</a></span><span class="${outcome[1]}">${outcome[0]}</span></div>`);
    }
    if(res.reset)rows.push(`<div class="row hist" data-key="h-reset"><span class="mono dim">${esc(when(res.reset.at))}</span><span><strong>Breaker reset by ${esc(res.reset.actor)}</strong> — “${esc(res.reset.reason)}”. Counters and cooldowns were kept.</span><span class="dim">Reset</span></div>`);
    const note=h?.error?`<p class="flat-warn">${esc(h.error)}</p>`:!validId(res.last_action_id)?'<p class="dim small">No automatic start is recorded for this runner. Manual starts appear in the action journal.</p>':!h?'<p class="dim small">Loading recovery history…</p>':'';
    return `<section class="flat" aria-label="Recovery history" data-key="runner-history"><h2>Recovery history</h2>${note}<div class="rows">${rows.join('')}</div><p class="dim small">Last automatic attempt: ${esc(res.last_attempt_at==null?'none':when(res.last_attempt_at))}${known(res.cooldown_until)&&res.cooldown_until>now?` · cooling down until ${esc(when(res.cooldown_until))}`:''}. <a href="#journal">Full Journal</a></p></section>`;
  }
  /* The drill-in for one guarded runner as sections, so the runner page (ui/page-fleet.js) composes them
   * under its own header and actions. Every mutation they imply goes through the review sheet there. */
  function sections(s,r,now=Date.now()/1000,ctx={}){
    const rows=list(ctx.runners),sup=ctx.supervisor||null;
    const res=r.resource,policy=sup?.policy||{},reg=r.registration;
    const checks=checklist(res.decision?.refusals,r.operation),v=verdict(res.decision,checks,now,res);
    const proof=res.service_proof||{},pair=proof.pair||{},snapAt=ctx.snapshot?.generated;
    const isVm=r.operation!=='start_service';
    const decision=`<section class="flat" aria-label="Current decision" data-key="runner-decision"><div class="sechead"><h2>Would the supervisor ${isVm?'start this VM':'start this service'} right now?</h2><span class="verdict ${v.tone}">${esc(v.text)}</span><span class="dim small">${res.decision?`Checked ${esc(age(now,res.decision.at))}${known(res.next_consider_at)&&res.next_consider_at>now?` · next check in ${esc(Math.round(res.next_consider_at-now))} s`:''}`:'Not checked yet'}</span></div>
      <p>It acts only when <strong>all</strong> of these hold. The first two describe a problem worth fixing; the rest make sure acting is safe. “—” marks a normal state, not a fault.</p>
      <ul class="checklist">${checks.map(c=>`<li class="${c.pass?'pass':c.problem||c.neutral?'quiet':'fail'}" data-key="check-${c.key}"><span class="mark" aria-hidden="true">${c.pass?'✓':c.problem||c.neutral?'—':'✕'}</span><div><div>${esc(c.label)}<span class="sr">${c.pass?' — holds':' — does not hold'}</span></div><div class="dim small">${esc(c.detail)}</div></div></li>`).join('')}</ul>
      <details><summary>Raw refusal codes (for debugging)</summary><p class="mono small">${esc(list(res.decision?.refusals).join(' · ')||'none')}</p><p class="dim small">Policy generation ${esc(res.decision?.policy_generation??'unknown')} · ${esc(res.consideration_count??'unknown')} checks recorded this hour (the hourly check limit is not published by the API)</p></details></section>`;
    const chain=`<section class="flat" aria-label="Evidence chain"><h2>Where the evidence comes from</h2><div class="chain">
      <div><div class="eyebrow">Owner agent on ${esc(r.host)}</div><div>${pair.owner_sequence?`Report #${esc(Number(pair.owner_sequence).toLocaleString())}`:'No healthy report paired'}</div><div class="dim small">${known(proof.at)?`Last advanced ${esc(age(now,proof.at))}`:'Owner evidence not yet paired'}</div></div>
      <div class="arrow" aria-hidden="true">→</div>
      <div><div class="eyebrow">Forgejo</div><div>${reg?`Runner ${esc(reg.id??'')} ${reg.online===true?(Number(reg.busy)>0?'busy · online':'idle · online'):reg.online===false?'offline':'state unknown'}`:'Registration not matched'}</div><div class="dim small">${known(snapAt)?`Fleet view ${esc(age(now,snapAt))}`:'Fleet view unavailable'}${pair.forge_version?` · version ${esc(pair.forge_version)}`:''}</div></div>
      <div class="arrow" aria-hidden="true">→</div>
      <div><div class="eyebrow">Collector</div><div>Healthy proof count ${esc(known(proof.count)?proof.count:'unknown')}</div><div class="dim small">${(proof.count||0)>=2?'Both sources advanced twice':'Owner and Forgejo have not yet both advanced twice'}</div></div></div>
      <p class="dim small">${known(policy.require_agent_max_age_seconds)&&known(policy.require_forge_max_age_seconds)?`If the owner report is older than ${esc(policy.require_agent_max_age_seconds)} s or Forgejo evidence older than ${esc(policy.require_forge_max_age_seconds)} s`:'If evidence is older than the policy limit (not reported in this policy read)'}, the supervisor stops acting on this runner and says so above instead of guessing.</p></section>`;
    const limits=`<section class="flat" aria-label="Limits"><h2>Limits on this runner</h2><dl class="facts">
      <div><dt>Starts per hour</dt><dd>${esc(policy.recovery_attempts_per_resource_hour??'unknown')}</dd></div>
      <div><dt>Cooldown after a start</dt><dd>${esc(span(policy.cooldown_seconds))}</dd></div>
      <div><dt>Allowed action</dt><dd>${isVm?'Start the stopped VM':'Start the failed service'}${r.allowlisted?'':' · paused for this runner'}</dd></div>
      <div><dt>At a time</dt><dd>${esc(policy.max_inflight_global??'unknown')} fleet-wide · ${esc(policy.max_inflight_per_host??'unknown')} per physical host</dd></div>
      <div><dt>Qualification</dt><dd>${esc(String(res.qualification||'unknown').replace(/_/g,' '))}${res.qualification_current===false?' · not current':''}</dd></div>
      <div><dt>Owner agent budget</dt><dd class="dim">Not published by the collector</dd></div></dl>
      ${res.breaker?`<div class="flat-warn" data-key="breaker"><strong>Breaker open:</strong> ${esc(String(res.breaker.reason).replace(/_/g,' '))} since ${esc(when(res.breaker.opened_at))}. ${ctx.breakerControl||''}</div>`:''}</section>`;
    return {status:requestStatus(s,rows),decision,chain,limits,history:history(s,r,now),verdict:v,checks};
  }
  root.CIFleetRecovery={createController,sections,runners,checklist,verdict,sentence};
})(typeof window!=='undefined'?window:globalThis);
