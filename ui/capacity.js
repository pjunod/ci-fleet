/* Capacity controller and lane/plan helpers: host coverage, single-host lanes and owned proposals. Every mutation is advisory and reviewed. */
(function(root){
  'use strict';
  const copy=v=>JSON.parse(JSON.stringify(v));
  const list=v=>Array.isArray(v)?v:[];
  const hash=v=>typeof v==='string'&&/^[a-f0-9]{64}$/.test(v),id=v=>typeof v==='string'&&/^[a-f0-9]{32}$/.test(v);
  const fields=['selector_key','base_hash','category','owner','workstream','next_step','review_at','status','candidate'];
  const VIEWS=['matrix','heat','pressure','planner','overflow','artifacts'];
  function parseRoute(value){
    if(!/^#capacity(?:\/|$)/.test(value))return null;
    const p=value.slice(1).split('/');
    if(p.length===1)return {name:'capacity',kind:'overview'};
    if((p.length===2||p.length===3)&&VIEWS.includes(p[1])){try{return {name:'capacity',kind:'overview',view:p[1],pool:decodeURIComponent(p[2]||'')};}catch(_){return {name:'capacity',kind:'overview',view:p[1],pool:''};}}
    if(p.length===3&&p[1]==='pool'&&hash(p[2]))return {name:'capacity',kind:'pool',key:p[2]};
    if((p.length===3||p.length===4)&&p[1]==='plan'&&id(p[2])&&(p.length===3||/^[1-9]\d{0,5}$/.test(p[3])))return {name:'capacity',kind:'plan',key:p[2],version:p[3]?Number(p[3]):null};
    return {name:'capacity',kind:'invalid'};
  }
  function validate(d,route,section){
    if(d?.schema_version!==1)throw Error('Incompatible capacity metadata');
    if(route.kind==='overview'&&(!Array.isArray(d.items)||d.section!==section||d.returned!==d.items.length||typeof d.current!=='boolean'||typeof d.available!=='boolean'||typeof d.truncated!=='boolean'||!Number.isInteger(d.total_matches)||(d.next_after!==null&&!hash(d.next_after)&&!id(d.next_after))))throw Error('Invalid bounded capacity page');
    if(route.kind==='pool'&&(!d.pool||d.pool.selector_key!==route.key||!hash(d.pool.base_hash)||d.executable!==false||!Array.isArray(d.plans)))throw Error('Capacity selector identity differs');
    if(route.kind==='plan'&&(!d.plan||(route.version?(d.plan_id!==route.key||d.version!==route.version||d.executable!==false):(d.plan.plan_id!==route.key||!Number.isInteger(d.plan.version)||d.plan.executable!==false))))throw Error('Capacity plan identity differs');
    return d;
  }
  const OVERVIEW={name:'capacity',kind:'overview'};
  function createController(get,post,changed,clock=()=>Date.now()/1000,storage=null,timeout=10000){
    const s={route:{name:'capacity',kind:'overview'},data:null,plans:[],inventory:[],inventoryError:null,sectionNotes:[],error:null,loading:false,review:null,pending:null,submitting:false,message:null,editor:null,editorVersion:null,freshBefore:0,candidate:'',draftOnLoad:null};
    let generation=0,serial=0,inventoryBusy=false;
    try{const saved=JSON.parse(storage?.getItem('cifleet.capacity.pending')||'null');if(saved&&['create','update'].includes(saved.kind)&&saved.body&&typeof saved.actor==='string')s.pending=saved;}catch(_){}
    function save(){try{storage?.setItem('cifleet.capacity.pending',JSON.stringify(s.pending));}catch(_) {}}
    async function bounded(call){const controller=new root.AbortController();let timer;try{return await Promise.race([call({signal:controller.signal}),new Promise((_,reject)=>{timer=setTimeout(()=>{controller.abort();reject(Error('Request deadline exceeded'));},timeout);})]);}finally{clearTimeout(timer);}}
    /* Follow next_after through a bounded number of live pages; say so when the bound is reached. */
    const MAX_PAGES=10;
    async function section(name){
      let first=null,items=[],after=null;
      for(let page=0;page<MAX_PAGES;page++){
        const q=new URLSearchParams({section:name,limit:'100'});if(after)q.set('after',after);
        const d=validate(await bounded(o=>get('/api/capacity?'+q,o)),OVERVIEW,name);
        first=first||d;items=items.concat(d.items);after=d.next_after;
        if(!d.truncated||!after)return {...first,items,returned:items.length,truncated:false,next_after:null};
      }
      return {...first,items,returned:items.length,truncated:true,next_after:after};
    }
    const truncation=(name,d)=>d.truncated?`Only the first ${d.items.length} of ${d.total_matches} ${name} were read`:null;
    /* Registration ↔ guarded binding identities; Operations, runners and Policies use these names. */
    async function pollInventory(){
      if(inventoryBusy)return;inventoryBusy=true;
      try{const d=await section('inventory');s.inventory=d.items;s.inventoryError=truncation('registrations',d);}
      catch(e){s.inventoryError='Registration inventory unavailable: '+e.message;}finally{inventoryBusy=false;changed();}
    }
    async function poll(){
      if(s.route.kind==='invalid')return;
      const g=generation,n=++serial,route=copy(s.route),start=clock();s.loading=true;
      try{
        if(route.kind==='overview'){
          const [d,plans,inventory]=await Promise.all([section('selectors'),section('plans').catch(e=>({error:e.message})),section('inventory').catch(e=>({error:e.message}))]);
          if(g!==generation||n!==serial)return;
          s.data=d;s.error=null;
          s.plans=plans.error?s.plans:plans.items;
          if(!inventory.error)s.inventory=inventory.items;
          s.inventoryError=inventory.error?'Registration inventory unavailable: '+inventory.error:truncation('registrations',inventory);
          s.sectionNotes=[truncation('lanes',d),plans.error?'Recorded plans unavailable: '+plans.error:truncation('plans',plans)].filter(Boolean);
          s.freshBefore=d.current===true&&Number.isFinite(d.current_before)&&Number.isFinite(d.server_now)?start+Math.max(0,d.current_before-d.server_now):0;
          return;
        }
        const path=route.kind==='pool'?'/api/capacity/pool?selector_key='+route.key:'/api/capacity/plans/'+route.key+(route.version?'?version='+route.version:'');
        const d=validate(await bounded(o=>get(path,o)),route);if(g!==generation||n!==serial)return;
        s.data=d;s.error=null;s.freshBefore=d.current===true&&Number.isFinite(d.current_before)&&Number.isFinite(d.server_now)?start+Math.max(0,d.current_before-d.server_now):0;
        if(route.kind==='pool'&&s.draftOnLoad===route.key){s.draftOnLoad=null;try{edit();}catch(e){s.message=e.message;}}
      }catch(e){if(g===generation&&n===serial){s.error=e.message;s.freshBefore=0;}}
      finally{if(g===generation&&n===serial){s.loading=false;changed();}}
    }
    function go(route){generation++;s.route=copy(route);s.data=null;s.error=null;s.editor=null;s.review=null;s.freshBefore=0;changed();return poll();}
    function choose(value){s.candidate=String(value||'');changed();}
    function draft(key){if(!hash(key))throw Error('Unknown selector');if(s.pending)throw Error('Resolve the earlier plan request first');s.draftOnLoad=key;}
    function edit(){
      if(s.pending)throw Error('Resolve the earlier plan request first');
      if(s.route.kind==='pool'){
        const p=s.data?.pool;if(!p)throw Error('Read the selector first');
        s.editor={selector_key:p.selector_key,base_hash:p.base_hash,category:p.recommendation?.category||'qualify_alternative',owner:'',workstream:'',next_step:p.recommendation?.next_step||'',review_at:Math.floor(clock()+7*86400),status:'draft',candidate:{owning_tool:'capacity-owner',target:{resource_id:p.restore_candidates?.[0]||null,runner_uuid:null,physical_host_id:null},configuration_change:{kind:'unknown',target:null,base:null,patch:null},budget:{kind:'unknown',cpu_millicores:null,memory_bytes:null,storage_bytes:null,cost_minor_units:null,currency:null,evidence:null},qualification_checks:['Obtain owner budget and admission review','Prove workload qualification and physical host identity','Preserve reserved roles and standby ownership'],gaps:p.gaps||[]}};
      }else if(s.route.kind==='plan'&&!s.route.version&&s.data?.plan)s.editor=Object.fromEntries(fields.map(k=>[k,copy(s.data.plan[k])]));
      else throw Error('Historical revisions are read-only');
      s.editorVersion=s.route.kind==='plan'?s.data.plan.version:null;
      s.review=null;changed();
    }
    function prepare(values){
      if(s.pending||s.submitting)throw Error('Resolve the earlier plan request first');
      if(!s.editor)throw Error('Open a plan editor first');
      const plan={...copy(s.editor),...values};
      if(!plan.owner.trim()||!plan.workstream.trim()||!plan.next_step.trim()||!Number.isInteger(plan.review_at))throw Error('Name an owner, workstream, next step and review date');
      if(plan.status==='review_ready'&&(!s.data?.current||clock()>=s.freshBefore))throw Error('Refresh current evidence before preparing review-ready status');
      const update=s.route.kind==='plan';
      const requestId=Array.from(root.crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');
      s.editor=plan;s.review={kind:update?'update':'create',planId:update?s.route.key:null,body:update?{expected_version:s.editorVersion,plan}: {request_id:requestId,plan}};changed();
    }
    function review(){if(!s.review)throw Error('Prepare the exact plan review first');return copy(s.review);}
    async function confirm(reviewed,token,actor){
      if(s.pending||s.submitting)throw Error('Resolve the earlier plan request first');
      if(!token||!actor||!reviewed||!['create','update'].includes(reviewed.kind))throw Error('Sign in to record the reviewed advisory plan');
      const p={...copy(reviewed),actor};s.pending=p;s.review=null;s.submitting=true;save();changed();
      try{const r=await bounded(o=>post('/api/capacity/plans'+(p.kind==='update'?'/'+p.planId:''),p.body,token,o));
        if(!r.ok){if([400,401,403,404,409].includes(r.status)&&typeof r.data?.error==='string'){s.pending=null;save();throw Error('Request refused: '+r.data.error);}throw Error('HTTP '+r.status);}
        const plan=r.data?.plan;if(r.data?.ok!==true||!id(plan?.plan_id)||!Number.isInteger(plan.version)||plan.executable!==false||(p.kind==='update'&&(plan.plan_id!==p.planId||plan.version!==p.body.expected_version+1)))throw Error('Recorded plan identity missing');
        s.pending=null;save();s.editor=null;s.message='Advisory plan recorded. No runner or configuration was changed.';s.error=null;
        s.route={name:'capacity',kind:'plan',key:plan.plan_id,version:null};generation++;await poll();
        return plan.plan_id;
      }catch(e){s.error=(s.pending?'Submission unresolved; use read-only lookup before another request. ':'')+e.message;}
      finally{s.submitting=false;changed();}
    }
    async function lookup(){
      const p=s.pending;if(!p||s.submitting)return;
      try{const path=p.kind==='create'?'/api/capacity/request?'+new URLSearchParams({actor:p.actor,request_id:p.body.request_id}):'/api/capacity/plans/'+p.planId;
        const d=await bounded(o=>get(path,o)),plan=d?.plan;
        if(d?.schema_version!==1||!id(plan?.plan_id)||!Number.isInteger(plan.version)||plan.executable!==false||(p.kind==='update'&&plan.plan_id!==p.planId))throw Error('Lookup identity missing');
        if(s.pending!==p)return;
        if(p.kind==='update'&&plan.version<=p.body.expected_version)throw Error('Expected version is still current; earlier request may remain in flight');
        s.pending=null;save();s.error=null;s.message=p.kind==='create'?'Plan request is recorded.':'Plan version advanced. Inspect the current revision; the earlier request cannot overwrite it.';
        generation++;s.route={name:'capacity',kind:'plan',key:plan.plan_id,version:null};s.editor=null;await poll();return plan.plan_id;
      }catch(e){s.error='Lookup unresolved: '+e.message;changed();}
    }
    function cancel(){s.review=null;changed();}
    return {state:s,go,poll,pollInventory,choose,draft,edit,prepare,review,confirm,lookup,cancel};
  }

  const CATEGORY={restore_existing:'Restore an existing runner',qualify_alternative:'Qualify an existing runner',change_owner_policy:'Change a standby owner’s policy',acquire_resources:'Add a new host'};
  const GAPS={core_forge_coverage_unavailable:'Forgejo coverage incomplete',workflow_definition_evidence_unavailable:'workflow definitions not current',ready_attempt_evidence_incomplete:'some waiting jobs are uncertain',
    registration_identity_unverified:'registration identity unverified',physical_identity_unverified:'physical host of some runners unknown',service_capacity_unverified:'service capacity unverified',
    owner_admission_occupancy_unknown:'owner admission and occupancy unknown',reservation_and_host_constraints_unverified:'reservations and host constraints unverified',
    declared_host_exclusivity_or_voter_conflict:'conflicts with a host-exclusive or voter declaration',owner_resource_budget_unknown:'owner budget unknown',exact_configuration_diff_unknown:'exact configuration change unknown',
    configuration_or_eligibility_base_changed:'evidence changed since the plan was written',current_capacity_evidence_unavailable:'current capacity evidence unavailable'};
  const gapText=g=>Object.hasOwn(GAPS,g)?GAPS[g]:String(g).replace(/_/g,' ');
  const hostOf=r=>r.physical||r.alias||r.host||'';
  /* One host naming everywhere: the physical host where the collector knows it (guarded bindings, the
     inventory's physical host, VMs a host agent reports), otherwise the roster alias. */
  function hostNames(snap,inventory,supervisor){
    const map=new Map(),regs=list(snap?.runners),byUuid=new Map(regs.filter(r=>r.uuid).map(r=>[r.uuid,r]));
    const set=(alias,physical)=>{if(alias&&physical&&alias!==physical&&!map.has(alias))map.set(alias,physical);};
    for(const v of list(inventory))if(v.physical_host_id){const r=byUuid.get(v.uuid);if(r){set(r.alias,v.physical_host_id);set(r.host,v.physical_host_id);}}
    const physical=new Set([...list(supervisor?.resources).map(r=>r.physical_host_id),...list(inventory).map(v=>v.physical_host_id)].filter(Boolean));
    for(const h of list(snap?.hosts)){
      const vm=list(h.vms).map(v=>v.name),owned=list(supervisor?.resources).find(r=>r.physical_host_id&&vm.includes(r.name));
      if(owned)set(h.alias||h.name,owned.physical_host_id);
      const named=[...list(h.host_names),...list(h.reporting_agents)].find(n=>physical.has(n));
      if(named)set(h.alias||h.name,named);
    }
    return name=>map.get(name)||name;
  }
  const placed=(snap,name=v=>v)=>snap&&{...snap,runners:list(snap.runners).map(r=>({...r,physical:name(r.alias||r.host||'')})),hosts:list(snap.hosts).map(h=>({...h,physical:name(h.alias||h.name)}))};
  const state=r=>r.online!==true?(r.expected_offline?'parked':r.paused?'paused':'offline'):r.paused?'paused':Number(r.busy)>0?'busy':'online';
  const eligibleRunners=(snap,labels)=>list(snap?.runners).filter(r=>list(labels).every(l=>list(r.labels).includes(l)));
  const independent=(runners)=>[...new Set(runners.filter(r=>r.online===true&&!r.paused).map(hostOf).filter(Boolean))];
  /* Lanes × physical hosts from the fleet view; a cell is one eligible host, not additive capacity. */
  function coverage(snap,guardedNames=new Set()){
    if(!snap)return null;
    const lanes=list(snap.pools).filter(p=>p.requested!==false&&list(p.labels).length);
    const order=[...new Set(list(snap.hosts).map(h=>h.physical||h.alias||h.name))];
    const used=new Set();
    const rows=lanes.map(p=>{const rs=eligibleRunners(snap,p.labels);rs.forEach(r=>used.add(hostOf(r)||'unplaced'));
      return {name:p.name||list(p.labels).join(' · '),labels:p.labels,waiting:p.waiting,runners:rs,hosts:independent(rs),guarded:rs.some(r=>guardedNames.has(r.name))};});
    const hosts=[...order.filter(h=>used.has(h)),...[...used].filter(h=>!order.includes(h)).sort()];
    return {rows,hosts};
  }
  const singleHostLanes=(snap,name)=>{const c=coverage(placed(snap,name));return c?c.rows.filter(r=>r.hosts.length<=1&&(r.runners.length||Number(r.waiting)>0)).length:null;};
  root.CIFleetCapacity={parseRoute,validate,createController,coverage,singleHostLanes,hostNames,placed,eligibleRunners,independent,gapText,CATEGORY};
})(typeof window!=='undefined'?window:globalThis);
