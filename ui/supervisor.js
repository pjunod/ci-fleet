/* Recovery policy: versioned policy decisions, explicit reviews and metadata-only breaker reset (Settings › Recovery policy). */
(function(root){
  'use strict';
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const id=v=>typeof v==='string'&&/^[a-f0-9]{32}$/.test(v);
  const hash=v=>typeof v==='string'&&/^[a-f0-9]{64}$/.test(v);
  const copy=v=>JSON.parse(JSON.stringify(v));
  const list=v=>Array.isArray(v)?v:[];
  const known=v=>typeof v==='number'&&Number.isFinite(v);
  const when=v=>known(v)&&v>0?new Date(v*1000).toLocaleString([], {month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}):'unknown time';
  const span=s=>!known(s)?'unknown':s%3600===0?`${s/3600} h`:s%60===0?`${s/60}-min`:`${s} s`;
  function validate(d){
    if(d?.schema_version!==1||!Number.isInteger(d.generation)||d.generation<1||!hash(d.hash)||
       !['observe','manual','guarded'].includes(d.policy?.mode)||d.policy?.policy_version!==1||
       !Number.isInteger(d.global_hold_version)||!Array.isArray(d.resources)||d.resources.length>128||
       !d.resources.every(r=>id(r?.resource_id)&&hash(r.revision)&&typeof r.name==='string'&&(r.operation===undefined||['start_vm','start_service'].includes(r.operation))))throw Error('Incompatible supervisor metadata');
    return d;
  }
  /* The policy a mode and runner set would record, from the current metadata (no reason, no request): what
     prepare() sends and what a review shows as the exact change before anyone types a reason. */
  function proposed(d,mode,resources){
    if(!['observe','manual','guarded'].includes(mode))throw Error('Choose a mode');
    const entries=resources.map(resourceId=>{
      const current=d.resources.find(r=>r.resource_id===resourceId);
      const previous=d.policy.resources.find(r=>r.resource_id===resourceId);
      if(!current&&!previous)throw Error('Unknown policy resource');return {resource_id:resourceId,revision:mode!=='guarded'&&previous?previous.revision:current?.revision||previous.revision};
    }).sort((a,b)=>a.resource_id.localeCompare(b.resource_id));
    const actions=new Set(mode==='guarded'?[]:(d.policy.allowed_actions||[]));
    if(mode==='guarded')for(const entry of entries){
      const resource=d.resources.find(r=>r.resource_id===entry.resource_id);
      if(resource)actions.add(resource.operation||'start_vm');
    }
    return {...copy(d.policy),mode,resources:entries,allowed_actions:[...actions].sort()};
  }
  function createController(get,post,changed,clock=()=>Date.now()/1000,storage=null,timeout=10000){
    const s={data:null,receivedAt:null,error:null,loading:false,submitting:false,review:null,pending:null,message:null,change:null};
    let busy=false;
    try{const saved=JSON.parse(storage?.getItem('cifleet.supervisor.pending')||'null');
      if(saved&&['policy','reset'].includes(saved.kind)&&Number.isInteger(saved.body?.expected_generation))s.pending=saved;
    }catch(_){}
    function save(){try{storage?.setItem('cifleet.supervisor.pending',JSON.stringify(s.pending));}catch(_){}}
    async function bounded(call){const controller=new root.AbortController();let timer;
      try{return await Promise.race([call({signal:controller.signal}),new Promise((_,reject)=>{timer=setTimeout(()=>{controller.abort();reject(Error('Request deadline exceeded'));},timeout);})]);}
      finally{clearTimeout(timer);}
    }
    function reconcilePending(d){
      if(!s.pending)return;const pending=s.pending,b=pending.body;
      if(pending.kind==='policy'&&d.generation>b.expected_generation){
        s.message=d.change_id===b.request_id?'Reviewed policy change recorded.':'A newer policy generation is current. Inspect the journal; the earlier request cannot overwrite it.';
        s.pending=null;save();
      }else if(pending.kind==='reset'){
        const version=b.resource_id===null?d.global_hold_version:d.resources.find(r=>r.resource_id===b.resource_id)?.version;
        if(d.generation>b.expected_generation||version>b.expected_version){s.message='Breaker state advanced. Inspect its current evidence and journal; no budgets or maintenance markers were cleared.';s.pending=null;save();}
      }
    }
    /* The exact recorded change behind the current generation, for the plain-language "last change". */
    async function loadChange(d){
      if(!id(d.change_id)){s.change=null;return;}
      if(s.change?.change_id===d.change_id&&s.change.data)return;
      try{const v=await bounded(o=>get('/api/supervisor/change?change_id='+d.change_id,o));
        if(v?.schema_version!==1||v.change_id!==d.change_id)throw Error('Policy change identity differs');
        s.change={change_id:d.change_id,data:v};
      }catch(e){s.change={change_id:d.change_id,error:e.message};}
    }
    async function poll(){
      if(busy)return;busy=true;s.loading=true;
      try{const data=validate(await bounded(options=>get('/api/supervisor',options)));s.data=data;s.receivedAt=clock();s.error=null;reconcilePending(data);await loadChange(data);}
      catch(e){s.error=e.message;}finally{busy=false;s.loading=false;changed();}
    }
    /* expectedGeneration: the policy generation the person reviewed. A sheet computes its diff when it
       opens and calls this at confirm, so a policy that moved in between is refused, not silently rebased. */
    function prepare(mode,resources,reason,expectedGeneration){
      if(s.pending||s.submitting)throw Error('Inspect the unresolved earlier request first');
      if(!s.data||s.error||clock()-s.receivedAt>15)throw Error('Refresh current policy before reviewing a change');
      if(expectedGeneration!==undefined&&s.data.generation!==expectedGeneration)
        throw Object.assign(Error(`The recovery policy changed since you reviewed it (generation ${expectedGeneration} is now ${s.data.generation}); close this sheet and review the change again.`),{stale:true});
      if(!['observe','manual','guarded'].includes(mode)||!reason.trim())throw Error('Choose a mode and supply a reason');
      const policy=proposed(s.data,mode,resources);
      const requestId=Array.from(root.crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');
      s.review={kind:'policy',before:copy(s.data.policy),body:{expected_generation:s.data.generation,
        policy,reason:reason.trim(),request_id:requestId}};changed();
    }
    function prepareReset(resourceId,version,reason){
      if(s.pending||s.submitting)throw Error('Inspect the unresolved earlier request first');
      if(!s.data||s.error||clock()-s.receivedAt>15||!reason.trim())throw Error('Refresh policy and supply a reset reason');
      if(resourceId!==null&&!id(resourceId))throw Error('Invalid breaker identity');
      if(!Number.isInteger(version)||version<1)throw Error('Invalid breaker version');
      s.review={kind:'reset',body:{expected_generation:s.data.generation,resource_id:resourceId,expected_version:version,reason:reason.trim()}};changed();
    }
    async function confirm(review,token){
      if(s.pending||s.submitting)throw Error('An earlier mutation is unresolved');
      if(!token||!review||!['policy','reset'].includes(review.kind))throw Error('Sign in to confirm the reviewed change');
      const frozen=copy(review);s.pending=frozen;s.review=null;s.submitting=true;s.message=null;save();changed();
      try{const r=await bounded(options=>post('/api/supervisor/'+frozen.kind,frozen.body,token,options));
        if(!r.ok){
          if([400,401,403,404,409].includes(r.status)&&typeof r.data?.error==='string'){s.pending=null;save();s.error='Request refused: '+r.data.error;return;}
          throw Error(r.data?.error||'HTTP '+r.status);
        }
        if(r.data?.ok!==true||!Number.isInteger(r.data.generation))throw Error('Response lacks a recorded policy result');
        if(frozen.kind==='policy'&&(r.data.change_id!==frozen.body.request_id||r.data.generation!==frozen.body.expected_generation+1))throw Error('Policy result identity changed');
        if(frozen.kind==='reset'&&r.data.counters_preserved!==true)throw Error('Reset response lacks preserved-budget proof');
        s.pending=null;save();s.message=frozen.kind==='policy'?'Reviewed policy change recorded.':'Evidence-based breaker reset recorded; budgets and maintenance intent preserved.';
        await poll();
      }catch(e){s.error='Submission unresolved: '+e.message+'. Read current policy and journal before another request.';}
      finally{s.submitting=false;changed();}
    }
    function review(){if(!s.review)throw Error('Prepare a policy review first');return copy(s.review);}
    return {state:s,poll,prepare,prepareReset,confirm,review};
  }

  const names=d=>new Map(list(d?.resources).map(r=>[r.resource_id,r.name]));
  const nameOf=(map,rid)=>map.get(rid)||'a runner that is no longer enrolled';
  const HOLD={collector_authority_unavailable:'the collector lost its action authority',storage_or_observation_unhealthy:'storage or the operations view became unhealthy',
    contradictory_identity:'two sources disagreed about a runner’s identity',operator_policy_persistence_failed:'a policy change could not be saved'};
  /* What opened a storage/observation hold (ci-fleet#84 records it): plain words, then the bounded error type. */
  const SIGNALS={payload_pressure:'storage near its payload limit',policy_changes_full:'policy history full',
    supervisor_error:'supervisor error',recovery_error:'recovery error',operations_error:'operations error',
    operations_control_error:'operations control error',operations_maintenance_error:'operations maintenance error'};
  /* Signals are captured once, when the hold opens; they may have cleared since, so they are labelled as recorded then. */
  const signalText=sig=>sig&&typeof sig==='object'&&!Array.isArray(sig)?Object.entries(sig)
    .filter(([,v])=>v===true||(typeof v==='string'&&v)).slice(0,8).map(([k,v])=>
    (Object.hasOwn(SIGNALS,k)?SIGNALS[k]:String(k).replace(/_/g,' ').trim())+(typeof v==='string'?`: ${v.slice(0,120)}`:'')).join('; '):'';
  const holdText=h=>{if(!h)return '';const base=Object.hasOwn(HOLD,h.reason)?HOLD[h.reason]:String(h.reason??'unknown reason').replace(/_/g,' ');
    const why=signalText(h.signals);return why?`${base} (recorded when it opened: ${why})`:base;};
  const LIMITS=[['recovery_attempts_per_resource_hour',v=>`${v} start per hour`],['cooldown_seconds',v=>`${span(v)} cooldown`],['max_inflight_global',v=>`${v} at a time`],
    ['max_inflight_per_host',v=>`${v} per host`],['require_agent_max_age_seconds',v=>`${v} s owner evidence limit`],['require_forge_max_age_seconds',v=>`${v} s Forgejo evidence limit`],
    ['allowed_actions',v=>list(v).map(a=>a==='start_service'?'start-service':'start-VM').join(' and ')+' only']];
  /* A policy diff in plain language: added/removed runners, mode and limit changes, the unchanged remainder. */
  function diff(before,after,map){
    before=before||{};after=after||{};
    const ids=p=>new Set(list(p.resources).map(r=>r.resource_id)),b=ids(before),a=ids(after);
    const lines=[];
    if(before.mode!==after.mode)lines.push(['~ Mode',`${before.mode||'none'} → ${after.mode}`]);
    for(const rid of a)if(!b.has(rid))lines.push(['+ Added',nameOf(map,rid)]);
    for(const rid of b)if(!a.has(rid))lines.push(['− Removed',nameOf(map,rid)]);
    const unchanged=[];
    for(const [key,text] of LIMITS){
      if(JSON.stringify(before[key])!==JSON.stringify(after[key]))lines.push(['~ Changed',`${text(before[key])} → ${text(after[key])}`]);
      else if(after[key]!==undefined)unchanged.push(text(after[key]));
    }
    const kept=[...a].filter(rid=>b.has(rid)).map(rid=>nameOf(map,rid));
    return {lines,unchanged:[...(kept.length?[kept.join(', ')]:[]),...unchanged]};
  }
  /* Guarded-recovery status strip shown on Operations. */
  function status(s,now=Date.now()/1000,ctx={}){
    const d=s.data,fresh=d&&!s.error&&now-s.receivedAt<=15;
    if(!d)return `<section class="fo-strip" aria-label="Guarded recovery status" data-key="guarded-strip"><span class="mark amber" aria-hidden="true">?</span><div>${s.error?`Guarded recovery status unavailable: ${esc(s.error)}`:'Loading guarded recovery status…'}</div></section>`;
    const runners=list(ctx.runners),covered=runners.filter(r=>r.allowlisted);
    const short=covered.map(r=>r.host!=='unknown host'?r.host:r.name);
    const down=covered.filter(r=>r.tone!=='green');
    const mode=d.policy.mode==='guarded'?`<strong>Guarded recovery on</strong> for ${covered.length} runner${covered.length===1?'':'s'}${short.length?` (${esc(short.join(', '))})`:''}`:d.policy.mode==='manual'?'<strong>Automatic recovery paused</strong> — manual guarded starts only':'<strong>Observe only</strong> — the supervisor records what it would do';
    const health=!covered.length?'':ctx.snapshotStale?' — runner state unknown: the fleet view is stale.':down.length?` — ${down.map(r=>`${esc(r.name)}: ${esc(r.word.charAt(0).toLowerCase()+r.word.slice(1))}`).join('; ')}.`:' — all running, nothing to recover.';
    const hold=d.global_hold?` <span class="coral">Safety hold on since ${esc(when(d.global_hold.opened_at))}: ${esc(holdText(d.global_hold))}.</span>`:' Safety hold clear.';
    const stale=!fresh?' <span class="amber">Unknown / stale policy read.</span>':'';
    const unhealthy=d.error?` <span class="coral">Unhealthy — automatic starts held (${esc(d.error)}).</span>`:'';
    return `<section class="fo-strip" aria-label="Guarded recovery status" data-key="guarded-strip"><span class="mark ${d.global_hold||d.error?'coral':d.policy.mode==='guarded'?'green':'amber'}" aria-hidden="true">⛨</span><div>${mode}${health}${hold}${unhealthy}${stale}</div><a href="#policy">Policy v${esc(d.generation)} · history</a></section>`;
  }
  function readiness(ctx,d,now){
    const sum=ctx.summary,protectedCount=list(sum?.aggregates?.actions).filter(a=>a.protection==='potentially_active').reduce((n,a)=>n+(known(a.count)?a.count:0),0);
    const sources=sum?.sources||{},at=known(ctx.summaryAt)&&ctx.summaryAt>0?ctx.summaryAt:now;
    // Mirrors the server's global reset precondition: forge:runners and forge:queue fresh and complete, forge:poll fresh.
    const required=[['forge:runners',true],['forge:queue',true],['forge:poll',false]];
    const fresh=(key,complete)=>{const v=sources[key];return !!v&&v.quality==='fresh'&&v.ordering==='collector'&&known(v.received_at)&&at-v.received_at>=0&&at-v.received_at<=15&&(!complete||v.coverage?.complete===true);};
    const failing=required.filter(([k,c])=>!fresh(k,c)).map(([k])=>k);
    return [
      ['Operations view healthy',!!sum&&!sum.detector_error&&sum.coverage?.complete===true&&!sum.observation_stale&&!d.error,sum?(sum.detector_error||(!sum.coverage?.complete?'coverage incomplete':sum.observation_stale?'observation stale':d.error||'')):'operations summary unavailable'],
      ['Forgejo runners, queue and poll fresh and complete',!!sum&&!failing.length,!sum?'operations summary unavailable':failing.map(k=>`${k} ${sources[k]?'stale or incomplete':'not reported'}`).join(', ')],
      ['No protected action still in flight',!!sum&&protectedCount===0,sum?`${protectedCount} protected action${protectedCount===1?'':'s'} (any transport; the server refuses while a guarded one is unresolved)`:'unknown'],
    ];
  }
  /* Per enrolled runner, the conditions the server checks before a global reset (supervisor.reset).
     Each comes from the runner's latest consideration and service proof; null means not visible here. */
  const EVIDENCE=['committed_observation_unavailable','forge_runners_stale_or_incomplete','forge_queue_stale_or_incomplete','forge_poll_stale_or_incomplete','reviewed_qualification_expired',
    'registration_missing_or_ambiguous','registration_name_ambiguous','registration_labels_changed','registration_scope_changed','resource_identity_changed',
    'installed_owner_contract_unqualified','owner_service_binding_unqualified','bound_owner_evidence_stale_or_incomplete'];
  function runnerReadiness(r,row,sum,now){
    const refusals=new Set(list(r.decision?.refusals)),proof=r.service_proof||{},pair=proof.pair||{},status=row?.registration?.status;
    const checked=known(r.decision?.at)?` (as of the check ${Math.max(0,Math.round(now-r.decision.at))} s ago)`:'';
    const running=refusals.has('vm_is_not_explicitly_stopped')||refusals.has('service_is_not_explicitly_failed');
    const bad=EVIDENCE.filter(c=>refusals.has(c));
    return [
      ['Owner, Forgejo and qualification evidence current'+checked,r.decision?!bad.length:null,bad.map(c=>c.replace(/_/g,' ')).join(', ')],
      ['Running and not paused for maintenance'+checked,r.decision?running&&!refusals.has('owner_maintenance_intent'):null,!running?'not reported running':'owner maintenance marker set'],
      ['Forgejo registration idle or active',status?['idle','active'].includes(status):null,status?`registration ${status}`:'registration not matched'],
      ['Proved healthy twice within 15 s',(proof.count||0)>=2&&known(proof.at)&&now-proof.at>=0&&now-proof.at<=15,known(proof.at)?`proof count ${proof.count||0}, last advanced ${Math.max(0,Math.round(now-proof.at))} s ago`:'no proof recorded'],
      ['Proof matches its binding and this collector run',!pair.revision?false:pair.revision!==r.revision?false:known(sum?.collector_generation)?pair.collector_generation===sum.collector_generation:null,!pair.revision?'no proof pair':pair.revision!==r.revision?'binding revision changed':'collector generation not reported'],
      ['No pickup hold or unresolved work'+checked,r.decision?!['eligible_pickup_unresolved','host_has_unresolved_guarded_work','legacy_owning_tool_work_unresolved'].some(c=>refusals.has(c)):null,'pickup hold or unresolved work on its host'],
      ['Owner report not behind its proof',null,'checked by the server only; not visible through the API'],
    ];
  }
  root.CIFleetSupervisor={createController,status,validate,diff,holdText,proposed,readiness,runnerReadiness,names,nameOf,LIMITS};
})(typeof window!=='undefined'?window:globalThis);
