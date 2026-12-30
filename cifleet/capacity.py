"""Measured capacity visibility and advisory plans; no provisioning authority.

Measurements use committed immutable observations only. Sampled job-seconds
assume continuity between observed endpoints; they are not exact elapsed wait,
a rigorous lower bound, throughput evidence, or a queue-time forecast.
"""
import json
from collections import Counter
import re
import secrets

from . import action_protocol as wire,operations
from .action_delivery import row
from .operations_api import APIError
from .operations_store import OperationsCapacityError,OperationsSchemaError
from .recovery import source_fresh

MAX_POOLS=256
MAX_SELECTORS=1024
MAX_JOBS=5000
MAX_RUNNERS=1024
MAX_BUCKETS=32768
MAX_PLANS=256
MAX_REVISIONS=4096
WINDOW_DAYS=30
MAX_GAP=15
MAX_STATE_BYTES=2*1024*1024
MAX_CAPACITY_BYTES=32*1024*1024
GLOBAL='__fleet__'
COLUMNS={'capacity_state':('previous_json','snapshot_json','failure_json'),'capacity_selectors':('labels_json',),
         'capacity_plans':('payload_json','configuration_json'),'capacity_plan_revisions':('payload_json',)}
DDL=(
    '''CREATE TABLE capacity_state(id INTEGER PRIMARY KEY CHECK(id=1),observation_id TEXT NOT NULL,generation INTEGER NOT NULL,
       sequence INTEGER NOT NULL,observed_at INTEGER NOT NULL,previous_json TEXT NOT NULL,snapshot_json TEXT NOT NULL,failure_json TEXT NOT NULL)''',
    '''CREATE TABLE capacity_selectors(selector_key TEXT PRIMARY KEY,repo TEXT NOT NULL,labels_json TEXT NOT NULL,
       first_seen INTEGER NOT NULL,last_seen INTEGER NOT NULL)''',
    '''CREATE TABLE capacity_burden(selector_key TEXT NOT NULL,day INTEGER NOT NULL,job_seconds INTEGER NOT NULL,
       covered_seconds INTEGER NOT NULL,samples INTEGER NOT NULL,gaps INTEGER NOT NULL,peak INTEGER NOT NULL,
       PRIMARY KEY(selector_key,day))''',
    '''CREATE TABLE capacity_plans(plan_id TEXT PRIMARY KEY,version INTEGER NOT NULL,status TEXT NOT NULL,selector_key TEXT NOT NULL,base_hash TEXT NOT NULL,owner TEXT NOT NULL,workstream TEXT NOT NULL,
       review_at INTEGER NOT NULL,category TEXT NOT NULL,configuration_json TEXT NOT NULL,
       request_key TEXT UNIQUE NOT NULL,request_hash TEXT NOT NULL,created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL,payload_json TEXT NOT NULL)''',
    '''CREATE TABLE capacity_plan_revisions(plan_id TEXT NOT NULL,version INTEGER NOT NULL,observed_at INTEGER NOT NULL,payload_json TEXT NOT NULL,
       PRIMARY KEY(plan_id,version))''',
    'CREATE INDEX capacity_burden_day ON capacity_burden(day)',
)


def selector_key(repo,labels):return wire.digest({'repo':repo,'labels':sorted(set(labels))})


def definition_fresh(envelope,repo):
    source=envelope.source_versions.get('forge:workflows:'+repo,{})
    return (source.get('quality')=='fresh' and source.get('ordering')=='collector'
            and source.get('coverage',{}).get('missing') is not True and bool(source.get('coverage',{}).get('head')))


def constraints_projection(roster,repo,path,revision):
    if not isinstance(roster,dict):return {'available':False,'reason':'roster_unavailable'}
    try:
        rows=roster.get('runners',[])
        if type(rows) is not list or len(rows)>256:raise ValueError('roster bound')
        for name in ('voter_hosts','host_exclusive_labels'):
            entries=roster.get(name,[])
            if type(entries) is not list or len(entries)>128 or any(not isinstance(v,str) or not v or len(v.encode())>128 for v in entries):raise ValueError('constraint list invalid')
        for r in rows:
            if not isinstance(r,dict) or not isinstance(r.get('name'),str) or not isinstance(r.get('labels'),list) or len(r['labels'])>64 or any(not isinstance(v,str) or not v for v in r['labels']):raise ValueError('invalid roster declaration')
        value={'available':True,'source_repo':repo,'source_path':path,'source_revision':revision,
               'voter_hosts':list(roster.get('voter_hosts',[])),'host_exclusive_labels':list(roster.get('host_exclusive_labels',[])),
               'declarations':[{k:r[k] for k in ('name','host','labels','role','provider','scope','reserved') if k in r} for r in rows],
               'reservation_ownership':'not_established_by_workflow_absence'}
        operations.json_text(value,limit=65536)
        return value
    except (ValueError,TypeError,KeyError):return {'available':False,'reason':'roster_projection_exceeds_bound_or_is_invalid'}


def multiline(value,name,maximum):
    wire.require(type(value) is str and bool(value.strip()) and len(value.encode('utf-8'))<=maximum,'invalid '+name)
    wire.require(not any(ord(c)<32 and c not in ('\n','\r','\t') or ord(c)==127 for c in value),'invalid control in '+name)
    wire.require(re.search(r'\r(?!\n)',value) is None,'bare CR is not permitted in '+name)
    wire.require(not wire.SECRET.search(value),'credential content is not permitted in '+name)
    return value


def _labels(value):
    raw=value.get('labels',[])
    return sorted(v if isinstance(v,str) else v.get('name','') for v in raw)


def _eligible(r,repo,labels):
    return (r.get('scope') in ('org','repo') and (r.get('scope')!='repo' or r.get('scope_repo')==repo)
            and set(labels)<=set(_labels(r)))


def _registration_matches(r,owned,forge_org):
    scope=owned['scope']
    return (r.get('uuid')==owned['runner_uuid'] and _labels(r)==sorted(owned['labels'])
            and r.get('scope')==scope['kind'] and (scope['value']==forge_org if scope['kind']=='org' else r.get('scope_repo')==scope['value']))


def project(envelope):
    """One detached bounded projection; no Store, clock or network side effects."""
    facts=operations.thaw(envelope.fleet_snapshot);now=envelope.received_at
    classified=facts.get('classified',{});runners=classified.get('runners',[]);waiting=classified.get('jobs',{}).get('waiting',[])
    if len(runners)>MAX_RUNNERS or len(waiting)>MAX_JOBS:raise ValueError('capacity observation exceeds runner/job bound')
    deadlines=[now+MAX_GAP+1];source_windows={}
    relevant_jobs={'forge:jobs:'+str(j.get('run_id')) for j in waiting}
    relevant_runs={'forge:runs:'+j['repo'] for j in waiting if isinstance(j.get('repo'),str) and 'superseded' in j.get('flags',[])}
    relevant_workflows={'forge:workflows:'+v['repo'] for v in list(facts.get('selectors',[]))+waiting if isinstance(v.get('repo'),str)}
    constraint_repo=(facts.get('capacity_constraints') or {}).get('source_repo')
    if isinstance(constraint_repo,str):relevant_workflows.add('forge:workflows:'+constraint_repo)
    for key,source in envelope.source_versions.items():
        if source.get('quality')=='fresh' and type(source.get('received_at')) is int and key in ({'forge:runners','forge:queue','forge:poll'}|relevant_jobs|relevant_runs|relevant_workflows):
            ttl=min(MAX_GAP,source.get('ttl',MAX_GAP)) if not key.startswith('forge:workflows:') else source.get('ttl',630)
            deadline=source['received_at']+ttl+1;deadlines.append(deadline);source_windows[key]={'received_at':source['received_at'],'current_before':deadline}
    core=all(source_fresh(envelope,key,now,complete=key!='forge:poll') for key in ('forge:runners','forge:queue','forge:poll'))
    definitions={};selector_cache={}
    def cached_selector(repo,labels):
        identity=(repo,tuple(sorted(set(labels))))
        if identity not in selector_cache:selector_cache[identity]=selector_key(repo,identity[1])
        return selector_cache[identity]
    for value in facts.get('selectors',[]):
        repo=value.get('repo');labels=value.get('labels')
        if isinstance(repo,str) and type(labels) is list and labels:definitions[cached_selector(repo,labels)]={'repo':repo,'labels':sorted(set(labels))}
    for job in waiting:
        if isinstance(job.get('repo'),str) and job.get('runs_on'):definitions.setdefault(cached_selector(job['repo'],job['runs_on']),{'repo':job['repo'],'labels':sorted(set(job['runs_on']))})
    if len(definitions)>MAX_POOLS:raise ValueError('capacity selector bound exceeded')
    groups={key:[] for key in definitions};unknown={key:0 for key in definitions};seen={};ambiguous=set()
    for job in waiting:
        if not job.get('repo') or not job.get('runs_on'):continue
        key=cached_selector(job['repo'],job['runs_on'])
        if key not in groups:continue
        identity=(job['repo'],job.get('run_id'),job.get('job_id'),job.get('task_id'),job.get('ready'))
        if (type(job.get('run_id')) is not int or job['run_id']<1 or type(job.get('job_id')) is not int or job['job_id']<1
                or job.get('task_id') is not None and (type(job['task_id']) is not int or job['task_id']<1)):
            unknown[key]+=1;continue
        logical=(job['repo'],job['run_id'],job['job_id'])
        attempt_hash=wire.digest(identity)
        signature=(key,attempt_hash,tuple(sorted(set(job.get('flags',[]))&{'superseded','dead_on_pickup'})),job.get('ready_exact'))
        if logical in seen and seen[logical]!=signature:ambiguous.add(logical)
        seen[logical]=signature
        flags=set(job.get('flags',[]))&{'superseded','dead_on_pickup'}
        if flags:
            confirmed=(source_fresh(envelope,'forge:jobs:'+str(job['run_id']),now,complete=True) and definition_fresh(envelope,job['repo'])
                       and ('superseded' not in flags or source_fresh(envelope,'forge:runs:'+job['repo'],now,complete=True)))
            if not confirmed:unknown[key]+=1
            continue
        if (job.get('ready_exact') is not True or type(job.get('ready')) is not int or job['ready']>now
                or not definition_fresh(envelope,job['repo']) or not source_fresh(envelope,'forge:jobs:'+str(job['run_id']),now,complete=True)):
            unknown[key]+=1;continue
        groups[key].append((logical,attempt_hash))
    if ambiguous:
        for key in groups:
            removed=[v for v in groups[key] if v[0] in ambiguous];unknown[key]+=len(removed)
            groups[key]=[v for v in groups[key] if v[0] not in ambiguous]
    owned={r['runner_uuid']:r for r in facts.get('guarded_resources',[]) if r.get('runner_uuid')}
    constraints=facts.get('capacity_constraints',{'available':False,'reason':'constraints_not_captured'})
    constraint_known=(constraints.get('available') is True and definition_fresh(envelope,constraints.get('source_repo',''))
                      and envelope.source_versions.get('forge:workflows:'+constraints.get('source_repo',''),{}).get('coverage',{}).get('head')==constraints.get('source_revision'))
    declarations={r['name']:r for r in constraints.get('declarations',[]) if isinstance(r,dict) and r.get('name')}
    inventory=[];by_uuid={};running=classified.get('jobs',{}).get('running',[])
    identities=Counter(r.get('uuid') for r in runners if r.get('uuid'))
    duplicate={uuid for uuid,count in identities.items() if count>1}
    for r in runners:
        uuid=r.get('uuid');o=owned.get(uuid);service=(o or {}).get('service') or {}
        bound=bool(core and uuid and uuid not in duplicate and o and o.get('known')
                   and type(o.get('received_at')) is int and 0<=now-o['received_at']<=MAX_GAP and _registration_matches(r,o,facts.get('forge_org')))
        healthy=bool(bound and o.get('state')=='running' and not o.get('paused') and not r.get('paused') and not r.get('expected_offline')
                     and r.get('online') is True and service.get('service_state')=='active' and service.get('registration_matches') is True
                     and service.get('capacity')==o.get('capacity'))
        if bound:
            owner_deadline=o['received_at']+MAX_GAP+1;deadlines.append(owner_deadline)
            source_windows['owner:'+o['resource_id']]={'received_at':o['received_at'],'current_before':owner_deadline,'qualification_valid_until':o.get('qualification_valid_until')}
            if o.get('qualified') or o.get('manual_qualified'):
                if type(o.get('qualification_valid_until')) is int:deadlines.append(o['qualification_valid_until'])
                else:deadlines.append(now)
        capacity=o['capacity'] if healthy else 0
        proof=facts.get('capacity_proof',{}).get(uuid,{})
        occupancy=bool(healthy and proof.get('quality')=='fresh' and proof.get('owner_sequence')==o.get('owner_sequence')
                       and proof.get('qualification_revision')==o.get('revision') and proof.get('paused') is False
                       and proof.get('slots')==capacity and type(proof.get('busy')) is int and 0<=proof['busy']<=capacity)
        verification=(o or {}).get('verification',{});pickup=verification.get('pickup') or {};pair=verification.get('last_pair') or {}
        pickup_seen=bool(healthy and verification.get('level')=='pickup_verified' and verification.get('current_evidence')=='fresh'
                         and verification.get('qualification_revision')==o.get('revision') and pair.get('collector_generation')==envelope.collector_generation
                         and pickup.get('runner_uuid')==uuid and type(pickup.get('observed_at')) is int and 0<=now-pickup['observed_at']<=86400)
        declaration=declarations.get(r.get('name'),{})
        item={'uuid':uuid,'name':r.get('name'),'scope':r.get('scope'),'scope_repo':r.get('scope_repo'),'labels':_labels(r),
              'online_registration':r.get('online') is True,'parked_standby':r.get('expected_offline') is True,'paused':r.get('paused') is True,
              'resource_id':o.get('resource_id') if o else None,'binding_revision':o.get('revision') if o else None,
              'physical_host_id':o.get('physical_host_id') if bound else None,'declared_host':declaration.get('host') if constraint_known else None,
              'service_slots':capacity,'qualified_service_slots':capacity if healthy and o.get('qualified') else 0,
              'known_busy_slots':proof['busy'] if occupancy else 0,'known_free_slots':capacity-proof['busy'] if occupancy else 0,
              'occupancy_unknown_slots':0 if occupancy else capacity,'pickup_witness':pickup if pickup_seen else None,
              'scoped_running_jobs_seen':len({(j.get('repo'),j.get('run_id'),j.get('task_id')) for j in running if uuid and j.get('runner_uuid')==uuid}),
              'restorable_resource':bool(bound and o.get('qualified') and o.get('state')=='stopped' and not o.get('paused') and not r.get('expected_offline'))}
        inventory.append(item)
        if uuid and uuid not in duplicate:by_uuid[uuid]=item
    def totals(values):
        unique={v['uuid']:v for v in values if v.get('uuid')};values=list(unique.values())
        hosts={v['physical_host_id'] for v in values if v['physical_host_id']}
        qualified_hosts={v['physical_host_id'] for v in values if v['qualified_service_slots'] and v['physical_host_id']}
        return {'registered':len(values),'online_registrations':sum(v['online_registration'] for v in values),
                'observed_service_slots':sum(v['service_slots'] for v in values),'qualified_service_slots':sum(v['qualified_service_slots'] for v in values),
                'known_busy_slots':sum(v['known_busy_slots'] for v in values),'known_free_slots':sum(v['known_free_slots'] for v in values),
                'occupancy_unknown_slots':sum(v['occupancy_unknown_slots'] for v in values),'pickup_witness_runners':sum(bool(v['pickup_witness']) for v in values),
                'known_physical_hosts':len(hosts),'qualified_online_physical_hosts':len(qualified_hosts),
                'unknown_physical_resources':sum(v['physical_host_id'] is None for v in values),'host_excerpt':sorted(hosts)[:16],
                'parked_standby':sum(v['parked_standby'] for v in values),
                'service_capacity_unknown_resources':sum(v['online_registration'] and not v['service_slots'] for v in values)}
    pools=[];previous={};all_eligible={};all_jobs=set()
    label_rows={}
    for index,r in enumerate(runners):
        labels=_labels(r)
        for label in set(labels):label_rows.setdefault(label,set()).add(index)
    for key,definition in sorted(definitions.items()):
        repo,labels=definition['repo'],definition['labels']
        postings=[label_rows.get(label,set()) for label in labels]
        candidates=set.intersection(*postings) if postings else set(range(len(runners)))
        matches=[runners[index] for index in sorted(candidates) if runners[index].get('scope') in ('org','repo') and (runners[index].get('scope')!='repo' or runners[index].get('scope_repo')==repo)]
        values=[by_uuid[r['uuid']] for r in matches if r.get('uuid') in by_uuid]
        for v in values:all_eligible[v['uuid']]=v
        counts=totals(values);counts['ambiguous_eligible_rows']=len(matches)-len(values);jobs=sorted({value[1] for value in groups[key]});all_jobs.update(jobs)
        identity={'definition':definition,'registrations':sorted((r.get('uuid') or '',r.get('scope') or '',r.get('scope_repo') or '',_labels(r)) for r in matches),
                  'qualified_bindings':sorted((v['resource_id'] or '',v['binding_revision'] or '') for v in values),
                  'constraint_source':{k:constraints.get(k) for k in ('source_repo','source_path','source_revision')}}
        base=wire.digest(identity);valid=core and definition_fresh(envelope,repo) and unknown[key]==0
        previous[key]={'jobs':jobs,'valid':valid,'semantics':base}
        gaps=[]
        if not core:gaps.append('core_forge_coverage_unavailable')
        if not definition_fresh(envelope,repo):gaps.append('workflow_definition_evidence_unavailable')
        if unknown[key]:gaps.append('ready_attempt_evidence_incomplete')
        if counts['ambiguous_eligible_rows']:gaps.append('registration_identity_unverified')
        if counts['unknown_physical_resources']:gaps.append('physical_identity_unverified')
        if counts['service_capacity_unknown_resources']:gaps.append('service_capacity_unverified')
        if counts['occupancy_unknown_slots']:gaps.append('owner_admission_occupancy_unknown')
        if not constraint_known:gaps.append('reservation_and_host_constraints_unverified')
        exclusive=bool(constraint_known and set(labels)&set(constraints.get('host_exclusive_labels',[])))
        qualified=[v for v in values if v['qualified_service_slots']]
        voter_hosts=set(constraints.get('voter_hosts',[])) if constraint_known else set()
        usable=[v for v in qualified if not (exclusive and v['physical_host_id'] in voter_hosts)]
        conformant=(len({v['physical_host_id'] for v in usable}) if exclusive else sum(v['qualified_service_slots'] for v in usable)) if constraint_known else None
        if exclusive and conformant<counts['qualified_service_slots']:gaps.append('declared_host_exclusivity_or_voter_conflict')
        row_value={'selector_key':key,**definition,**counts,'base_hash':base,'ready_jobs_observed':len(jobs),'ready_jobs_uncertain':unknown[key],
                   'sample_eligible':valid,'constraint_conformant_slots':conformant,'host_exclusive':exclusive,'gaps':gaps,
                   'critical_path_impact':'not_established','forecast':'not_enough_matched_evidence',
                   'restore_candidates':[v['resource_id'] for v in values if v['restorable_resource']][:16]}
        pools.append(row_value)
    snapshot={'observation_id':envelope.observation_id,'generation':envelope.collector_generation,'sequence':envelope.sequence,'observed_at':now,
              'current_before':min(deadlines),'source_windows':source_windows,
              'coverage':{'core_complete':core,'pool_count':len(pools),'measurable_pools':sum(v['sample_eligible'] for v in pools),'uncertain_ready_jobs':sum(unknown.values()),
                          'max_gap_seconds':MAX_GAP,'metric':'sampled_ready_job_seconds','continuity_assumption':'same ready attempt at adjacent observed endpoints; intermediate transitions unproven'},
              'source_heads':facts.get('source_heads',{}),'source_definition_quality':{repo:definition_fresh(envelope,repo) for repo in facts.get('source_heads',{})},
              'totals':totals(list(all_eligible.values())),'registered_inventory_total':len(runners),'duplicate_registration_identities':len(duplicate),
              'pools':pools,'inventory':inventory,'constraints':dict(constraints,currently_verified=constraint_known),
              'nonadditive':'Pools overlap; fleet totals deduplicate runner and job identities. Pickup witnesses are runner counts, not throughput or slot qualification.'}
    return snapshot,previous


class CapacityStore:
    def __init__(self,operations_store):
        self.s=operations_store;self.db=self.s.db;self.error=None;self.failed_observation=None
        with self.s._transaction():
            version=self.s._get('capacity_schema_version',0)
            existing={r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'capacity_*'")}
            expected=set(COLUMNS)|{'capacity_burden'}
            if type(version) is not int or version not in (0,1) or (version==0 and existing) or (version==1 and existing!=expected):
                raise OperationsSchemaError('unsupported or incomplete capacity schema')
            if version==0:
                for sql in DDL:self.db.execute(sql)
                self.s._set('capacity_schema_version',1);self.s._set('capacity_bytes',0)
            measured=sum(self.db.execute('SELECT COALESCE(SUM('+ '+'.join('length(CAST('+column+' AS BLOB))' for column in columns)+'),0) FROM '+table).fetchone()[0] for table,columns in COLUMNS.items())
            if measured!=self.s._get('capacity_bytes') or measured>MAX_CAPACITY_BYTES or self.s.payload_bytes()>self.s.limits.payload_bytes:raise OperationsSchemaError('capacity payload accounting mismatch')

    def _charge(self,delta):
        total=self.s._get('capacity_bytes')+delta
        if total<0 or (delta>0 and (total>MAX_CAPACITY_BYTES or self.s.payload_bytes()+delta>self.s.limits.payload_bytes-self.s.limits.reserve_bytes)):
            raise OperationsCapacityError('capacity ordinary payload allowance reached')
        self.s._set('capacity_bytes',total)

    def _prune(self,now):
        if now-self.s._get('capacity_last_maintenance',0)<60:return
        self.s._set('capacity_last_maintenance',now)
        cutoff=now//86400-WINDOW_DAYS+1
        self.db.execute('DELETE FROM capacity_burden WHERE rowid IN (SELECT rowid FROM capacity_burden WHERE day<? ORDER BY day LIMIT 512)',(cutoff,))
        selectors=self.db.execute('SELECT selector_key,length(CAST(labels_json AS BLOB)) FROM capacity_selectors WHERE last_seen<? AND NOT EXISTS (SELECT 1 FROM capacity_plans p WHERE p.selector_key=capacity_selectors.selector_key) AND NOT EXISTS (SELECT 1 FROM capacity_burden b WHERE b.selector_key=capacity_selectors.selector_key) LIMIT 128',(cutoff*86400,)).fetchall()
        if selectors:
            self._charge(-sum(v[1] for v in selectors));self.db.executemany('DELETE FROM capacity_selectors WHERE selector_key=?',((v[0],) for v in selectors))

        expiry=now-self.s.limits.history_days*86400
        revisions=self.db.execute("SELECT r.plan_id,r.version,length(CAST(r.payload_json AS BLOB)) FROM capacity_plan_revisions r WHERE r.observed_at<? AND NOT EXISTS (SELECT 1 FROM capacity_plans p WHERE p.plan_id=r.plan_id AND p.version=r.version AND p.status!='closed') ORDER BY r.observed_at LIMIT 128",(expiry,)).fetchall()
        if revisions:
            self._charge(-sum(v[2] for v in revisions));self.db.executemany('DELETE FROM capacity_plan_revisions WHERE plan_id=? AND version=?',((v[0],v[1]) for v in revisions))
        closed=self.db.execute("SELECT plan_id,length(CAST(payload_json AS BLOB))+length(CAST(configuration_json AS BLOB)) FROM capacity_plans p WHERE status='closed' AND updated_at<? AND NOT EXISTS (SELECT 1 FROM capacity_plan_revisions r WHERE r.plan_id=p.plan_id) LIMIT 16",(expiry,)).fetchall()
        if closed:
            self._charge(-sum(v[1] for v in closed));self.db.executemany('DELETE FROM capacity_plans WHERE plan_id=?',((v[0],) for v in closed))

    def ingest(self,envelope):
        """Called after core commit; failure cannot roll back observations/actions."""
        try:
            snapshot,previous=project(envelope);now=envelope.received_at
            with self.s._transaction():
                if self.s._get('observation_id')!=envelope.observation_id or self.s._get('collector_generation')!=envelope.collector_generation or self.s._get('sequence')!=envelope.sequence:raise ValueError('capacity requires current committed observation')
                self._prune(now)
            with self.s._transaction():
                if (self.s._get('observation_id')!=envelope.observation_id or self.s._get('collector_generation')!=envelope.collector_generation
                        or self.s._get('sequence')!=envelope.sequence):raise ValueError('capacity requires the current committed observation')
                if self.s.payload_bytes()>=self.s.limits.payload_bytes-self.s.limits.reserve_bytes:raise OperationsCapacityError('capacity ordinary allowance unavailable')
                old=row(self.db,'SELECT * FROM capacity_state WHERE id=1')
                if old and old['generation']==envelope.collector_generation and old['sequence']==envelope.sequence:
                    if old['observation_id']!=envelope.observation_id:raise ValueError('capacity observation identity conflict')
                    return False
                if old and (envelope.collector_generation<old['generation'] or envelope.collector_generation==old['generation'] and envelope.sequence<old['sequence']):
                    raise ValueError('capacity observation regressed')
                prior_value=json.loads(old['previous_json']) if old else {};prior=prior_value.get('pools',{})
                failure=json.loads(old['failure_json']).get('failed_observation') if old else None
                elapsed=now-old['observed_at'] if old else 0
                continuous=bool(old and old['generation']==envelope.collector_generation and envelope.sequence==old['sequence']+1
                                and 0<elapsed<=MAX_GAP and self.failed_observation is None and failure is None)
                global_jobs=set();global_covered=continuous and snapshot['coverage']['core_complete'] and prior_value.get('core_complete') is True and set(prior)==set(previous)
                for pool in snapshot['pools']:
                    key=pool['selector_key'];found=row(self.db,'SELECT * FROM capacity_selectors WHERE selector_key=?',(key,))
                    if found is None:
                        if self.db.execute('SELECT COUNT(*) FROM capacity_selectors').fetchone()[0]>=MAX_SELECTORS:raise OperationsCapacityError('capacity selector history bound reached')
                        encoded=operations.json_text(pool['labels']);self._charge(len(encoded.encode()))
                        self.db.execute('INSERT INTO capacity_selectors VALUES (?,?,?,?,?)',(key,pool['repo'],encoded,now,now))
                    else:self.db.execute('UPDATE capacity_selectors SET last_seen=MAX(last_seen,?) WHERE selector_key=?',(now,key))
                    before=prior.get(key,{});current=previous[key]
                    valid=bool(continuous and before.get('valid') and current['valid'] and before.get('semantics')==current['semantics'])
                    intersection=set(before.get('jobs',()))&set(current['jobs']) if valid else set();global_jobs.update(intersection)
                    global_covered=global_covered and valid
                    pool['measurement_gap_reason']=(None if valid else 'capacity_write_gap' if failure or self.failed_observation else 'baseline_or_collector_restart' if not old or old['generation']!=envelope.collector_generation else 'skipped_commit_clock_or_excessive_gap' if not continuous else 'source_or_readiness_coverage' if not before.get('valid') or not current['valid'] else 'eligibility_semantics_changed')
                    if valid:self._interval(key,old['observed_at'],now,len(intersection),len(current['jobs']))
                    else:self._bucket(key,now//86400,0,0,0,1,len(current['jobs']))
                if global_covered:self._interval(GLOBAL,old['observed_at'],now,len(global_jobs),sum(v['ready_jobs_observed'] for v in snapshot['pools']))
                elif continuous:self._interval(GLOBAL,old['observed_at'],now,len(global_jobs),sum(v['ready_jobs_observed'] for v in snapshot['pools']),covered=False)
                else:self._bucket(GLOBAL,now//86400,0,0,0,1,sum(v['ready_jobs_observed'] for v in snapshot['pools']))
                snapshot['last_interval']={'from':{k:old[k] for k in ('observation_id','generation','sequence','observed_at')} if old else None,
                    'to':{k:snapshot[k] for k in ('observation_id','generation','sequence','observed_at')},'continuous':continuous,
                    'elapsed_seconds':elapsed if old else None,'gap_reason':None if global_covered else 'partial_selector_coverage_or_semantics_change' if continuous else 'baseline_restart_skipped_commit_clock_or_gap',
                    'failed_observation':self.failed_observation or failure}
                encoded_prev=operations.json_text({'pools':previous,'core_complete':snapshot['coverage']['core_complete']},limit=MAX_STATE_BYTES);encoded_snapshot=operations.json_text(snapshot,limit=MAX_STATE_BYTES)
                old_bytes=sum(len(old[k].encode()) for k in ('previous_json','snapshot_json','failure_json')) if old else 0
                failure_json=operations.json_text({'failed_observation':None}).ljust(2048)
                self._charge(len(encoded_prev.encode())+len(encoded_snapshot.encode())+len(failure_json.encode())-old_bytes)
                self.db.execute('INSERT INTO capacity_state VALUES (1,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET observation_id=excluded.observation_id,generation=excluded.generation,sequence=excluded.sequence,observed_at=excluded.observed_at,previous_json=excluded.previous_json,snapshot_json=excluded.snapshot_json,failure_json=excluded.failure_json',
                    (envelope.observation_id,envelope.collector_generation,envelope.sequence,now,encoded_prev,encoded_snapshot,failure_json))
            self.error=None;self.failed_observation=None;return True
        except Exception as error:
            self.error=type(error).__name__;self.failed_observation=envelope.observation_id
            # A precharged fixed slot records pressure gaps independently of the
            # optional observation transaction and survives component restart.
            try:
                with self.s._transaction():
                    payload=operations.json_text({'failed_observation':wire.digest(envelope.observation_id),'generation':envelope.collector_generation,'sequence':envelope.sequence,'reason':self.error[:64]}).ljust(2048)
                    self.db.execute('UPDATE capacity_state SET failure_json=? WHERE id=1',(payload,))
            except Exception:pass
            return False

    def _bucket(self,key,day,job_seconds,covered,samples,gaps,peak):
        if not self.db.execute('SELECT 1 FROM capacity_burden WHERE selector_key=? AND day=?',(key,day)).fetchone():
            if self.db.execute('SELECT COUNT(*) FROM capacity_burden').fetchone()[0]>=MAX_BUCKETS:raise OperationsCapacityError('capacity burden row bound reached')
        self.db.execute('INSERT INTO capacity_burden VALUES (?,?,?,?,?,?,?) ON CONFLICT(selector_key,day) DO UPDATE SET job_seconds=job_seconds+excluded.job_seconds,covered_seconds=covered_seconds+excluded.covered_seconds,samples=samples+excluded.samples,gaps=gaps+excluded.gaps,peak=MAX(peak,excluded.peak)',
                        (key,day,job_seconds,covered,samples,gaps,peak))

    def _interval(self,key,start,end,count,peak,covered=True):
        while start<end:
            boundary=min(end,(start//86400+1)*86400);seconds=boundary-start
            self._bucket(key,start//86400,count*seconds,seconds if covered else 0,1 if covered and boundary==end else 0,1 if not covered and boundary==end else 0,peak);start=boundary

    def _view_locked(self,now,upstream_error=None):
        state=row(self.db,'SELECT * FROM capacity_state WHERE id=1')
        if state is None:
            return {'schema_version':1,'available':False,'current':False,'error':self.error or 'capacity_sample_not_available',
                    'pools':[],'totals':{},'plans':[],'window_days':WINDOW_DAYS,'forecast':'not_enough_matched_evidence'}
        snapshot=json.loads(state['snapshot_json']);failure=json.loads(state['failure_json']).get('failed_observation')
        current=(snapshot['coverage']['core_complete'] and not self.error and not failure and not upstream_error and state['generation']==self.s._get('collector_generation')
                 and state['observation_id']==self.s._get('observation_id') and 0<=now-state['observed_at']<=MAX_GAP and now<snapshot['current_before'])
        for repo,quality in snapshot.get('source_definition_quality',{}).items():
            window=snapshot.get('source_windows',{}).get('forge:workflows:'+repo,{})
            snapshot['source_definition_quality'][repo]=bool(quality and state['generation']==self.s._get('collector_generation') and now<window.get('current_before',0))
        if snapshot.get('constraints'):
            snapshot['constraints']['currently_verified']=bool(snapshot['constraints'].get('currently_verified') and snapshot.get('source_definition_quality',{}).get(snapshot['constraints'].get('source_repo'),False))
        since=(now//86400-WINDOW_DAYS+1)*86400
        aggregates={key:{'sampled_ready_job_seconds':seconds,'covered_seconds':covered,'sample_intervals':samples,'gap_observations':gaps,'observed_peak_ready':peak}
            for key,seconds,covered,samples,gaps,peak in self.db.execute('SELECT selector_key,SUM(job_seconds),SUM(covered_seconds),SUM(samples),SUM(gaps),MAX(peak) FROM capacity_burden WHERE day>=? GROUP BY selector_key',(since//86400,))}
        selectors={key:(first,last) for key,first,last in self.db.execute('SELECT selector_key,first_seen,last_seen FROM capacity_selectors')}
        recurrence={};fingerprints={}
        for identity,fingerprint,scope_json,resource_json,when in self.db.execute("SELECT incident_id,fingerprint,scope_json,resource_json,last_confirmed_at FROM ops_incidents WHERE kind IN ('pool_offline','pickup_unobserved','pool_saturated','capacity_single_host','recovery_pickup_missing') AND last_confirmed_at>=?",(since,)):
            scope=json.loads(scope_json);resource=json.loads(resource_json)
            if scope.get('repo') and resource.get('labels'):
                incident_key=selector_key(scope['repo'],resource['labels'])
                recurrence.setdefault(incident_key,set()).add(identity)
                fingerprints.setdefault(incident_key,Counter())[fingerprint]+=1
        for pool in snapshot['pools']:
            key=pool['selector_key'];metrics=aggregates.get(key,{'sampled_ready_job_seconds':0,'covered_seconds':0,'sample_intervals':0,'gap_observations':0,'observed_peak_ready':0})
            first,last=selectors.get(key,(state['observed_at'],state['observed_at']))
            span=max(0,last-max(first,since));metrics.update(window_start=max(first,since),window_end=last,monitoring_span_seconds=span,
                uncovered_or_unmonitored_seconds=max(0,span-metrics['covered_seconds']),quality='sampled_estimate' if metrics['covered_seconds'] else 'partial_sampled_estimate' if metrics['sampled_ready_job_seconds'] else 'insufficient_samples',
                interpretation='Endpoint samples assume continuity; this is not exact elapsed wait or a rigorous lower bound.')
            pool['burden']=metrics;pool['retained_incident_episodes']=len(recurrence.get(key,()))
            pool['repeated_incident_fingerprints']=sum(v>1 for v in fingerprints.get(key,{}).values())
            pool['current']=bool(current and snapshot['coverage']['core_complete'])
            if not pool['current']:
                pool['current_capacity']=None
            else:pool['current_capacity']={k:pool[k] for k in ('registered','online_registrations','observed_service_slots','qualified_service_slots','known_busy_slots','known_free_slots','occupancy_unknown_slots','pickup_witness_runners','known_physical_hosts','qualified_online_physical_hosts','unknown_physical_resources','constraint_conformant_slots','parked_standby','service_capacity_unknown_resources')}
            if pool['restore_candidates']:
                category='restore_existing';next_step='Review the bound stopped VM in Recovery; preserve registration, allocation and owner intent.'
            elif pool['parked_standby']:
                category='change_owner_policy';next_step='Ask the standby owner to review outage/overflow eligibility and return-to-standby constraints.'
            elif pool['registered'] or pool['ambiguous_eligible_rows']:
                category='qualify_alternative';next_step='Qualify an existing eligible resource and establish its independent physical host and owner budget.'
            else:
                category='acquire_resources';next_step='Review an exact provisioning change with the infrastructure owner, budget and lane qualification.'
            pool['recommendation']={'category':category,'next_step':next_step,'requires_named_owner':True,'executable':False,
                'budget_status':'not_established','configuration_diff_status':'requires_review','critical_path_impact':'not_established'}
            pool['chronic']=pool['repeated_incident_fingerprints']>0 or metrics['sampled_ready_job_seconds']>=60
        snapshot['pools'].sort(key=lambda value:(value['burden']['sample_intervals']==0,-value['burden']['sampled_ready_job_seconds'],-value['retained_incident_episodes'],value['selector_key']))
        firsts=[v[0] for v in selectors.values()];first=min(firsts) if firsts else state['observed_at']
        metrics=aggregates.get(GLOBAL,{'sampled_ready_job_seconds':0,'covered_seconds':0,'sample_intervals':0,'gap_observations':0,'observed_peak_ready':0})
        span=max(0,state['observed_at']-max(first,since));metrics.update(window_start=max(first,since),window_end=state['observed_at'],monitoring_span_seconds=span,
            uncovered_or_unmonitored_seconds=max(0,span-metrics['covered_seconds']),quality='sampled_estimate' if metrics['covered_seconds'] else 'partial_sampled_estimate' if metrics['sampled_ready_job_seconds'] else 'insufficient_samples')
        return {'schema_version':1,'available':True,'current':current,'error':upstream_error or self.error,
                **snapshot,'burden':metrics,'totals_current':snapshot['totals'] if current and snapshot['coverage']['core_complete'] else None,
                'window_days':WINDOW_DAYS,'pickup_witness_window_seconds':86400,'plans':[],
                'retention':{'selectors':MAX_SELECTORS,'burden_rows':MAX_BUCKETS,'plans':MAX_PLANS,'revisions':MAX_REVISIONS,'ordinary_storage_only':True,'capacity_payload_limit':MAX_CAPACITY_BYTES}}

    def view(self,now,upstream_error=None):
        with self.s._transaction(write=False):
            value=self._view_locked(now,upstream_error)
            pools={p['selector_key']:p for p in value['pools']}
            value['plans']=self._plan_summaries(pools,now,value)
            return value

    def page(self,now,*,section='selectors',after=None,limit=25,repo=None,upstream_error=None):
        wire.require(section in ('selectors','inventory','plans','sources','declarations'),'unknown capacity section')
        wire.integer(limit,'capacity page limit',maximum=100)
        if repo is not None:wire.text(repo,'repository filter',128)
        with self.s._transaction(write=False):
            value=self._view_locked(now,upstream_error);pools={p['selector_key']:p for p in value['pools']}
            plans=self._plan_summaries(pools,now,value)
            constraints=value.get('constraints',{})
            for pool in value['pools']:
                owned=[p for p in plans if p['selector_key']==pool['selector_key'] and p['status']!='closed']
                pool.update(owned_plan_count=len(owned),plan_owner_excerpt=sorted({p['owner'] for p in owned})[:3],review_overdue_plans=sum(p['review_overdue'] for p in owned))
            if section=='selectors':items=[(p['selector_key'],p) for p in value['pools'] if repo is None or p['repo']==repo]
            elif section=='inventory':items=sorted(((wire.digest([r.get('uuid'),r.get('name')]),r) for r in value.get('inventory',[]) if repo is None or r.get('scope')=='org' or r.get('scope_repo')==repo),key=lambda item:item[0])
            elif section=='plans':items=[(p['plan_id'],p) for p in plans if repo is None or (pools.get(p['selector_key']) or {}).get('repo')==repo]
            elif section=='sources':items=sorted((wire.digest(name),{'repo':name,'revision':revision,'current_definition':value.get('source_definition_quality',{}).get(name,False)}) for name,revision in value.get('source_heads',{}).items() if repo is None or name==repo)
            else:items=[(wire.digest(r),r) for r in constraints.get('declarations',[])]
            if section in ('inventory','declarations'):
                # Preserve each observed row, including duplicates, with a bounded
                # occurrence identity in this explicitly live snapshot.
                occurrences=Counter();unique=[]
                for key,item in items:
                    occurrences[key]+=1;unique.append((wire.digest([key,occurrences[key]]),item))
                items=unique
            start=0
            if after is not None:
                matches=[index for index,item in enumerate(items) if item[0]==after]
                if not matches:raise APIError(409,'capacity live-page cursor changed; start a new view')
                start=matches[0]+1
            result={k:value[k] for k in ('schema_version','available','current','error','observation_id','generation','sequence','observed_at','current_before','coverage','totals','totals_current','burden','window_days','pickup_witness_window_seconds','last_interval','nonadditive','retention','registered_inventory_total','duplicate_registration_identities') if k in value}
            result.update(server_now=now,section=section,repo_filter=repo,totals_scope='fleet',items=[],total_matches=len(items),returned=0,next_after=None,truncated=False,
                          pagination_consistency='live snapshots; new observations may reorder ranks; totals are not sums of pages',
                          constraints={k:v for k,v in constraints.items() if k!='declarations'},
                          declaration_count=len(constraints.get('declarations',[])),inventory_total=len(value.get('inventory',[])),plan_total=len(plans))
            budget=1024*1024;used=len(json.dumps(result,allow_nan=False).encode())+512;selected=[]
            for key,item in items[start:start+limit]:
                cost=len(json.dumps(dict(item,page_key=key),allow_nan=False).encode())+2
                if used+cost>budget:break
                selected.append((key,item));used+=cost
            if start<len(items) and not selected:raise APIError(503,'capacity item exceeds bounded page budget')
            result['items']=[dict(item,page_key=key) for key,item in selected]
            result['returned']=len(selected);result['truncated']=start+len(selected)<len(items)
            result['next_after']=selected[-1][0] if result['truncated'] and selected else None
            if len(json.dumps(result,allow_nan=False).encode())>budget:raise APIError(503,'capacity page metadata exceeds byte bound')
            return result

    def pool(self,key,now,upstream_error=None):
        wire.fingerprint(key)
        with self.s._transaction(write=False):
            value=self._view_locked(now,upstream_error)
            pool=next((p for p in value['pools'] if p['selector_key']==key),None)
            if pool is None:raise APIError(404,'selector is not present in the current capacity snapshot')
            return {'schema_version':1,'current':pool['current'],'server_now':now,'current_before':value['current_before'],'observation_id':value['observation_id'],'pool':pool,
                    'constraints':{k:v for k,v in value['constraints'].items() if k!='declarations'},
                    'plans':[p for p in self._plan_summaries({p['selector_key']:p for p in value['pools']},now,value) if p['selector_key']==key],
                    'configuration_sources':{repo:{'revision':revision,'current':value.get('source_definition_quality',{}).get(repo,False)} for repo,revision in value.get('source_heads',{}).items() if repo in (pool['repo'],value['constraints'].get('source_repo'))},
                    'executable':False}

    def request(self,actor,request_id,now):
        wire.label(actor,'actor');wire.identifier(request_id)
        with self.s._transaction(write=False):
            record=row(self.db,'SELECT * FROM capacity_plans WHERE request_key=?',(wire.digest([actor,request_id]),))
            if record is None:raise APIError(404,'plan request is not recorded at this read; an earlier request may remain in flight')
            view=self._view_locked(now);pools={p['selector_key']:p for p in view['pools']}
            return {'schema_version':1,'ok':True,'plan':self._public_plan(record,pools,now,view)}

    def _plan_summaries(self,pools,now,snapshot):
        cursor=self.db.execute('SELECT plan_id,version,status,selector_key,base_hash,owner,workstream,review_at,category,updated_at,configuration_json FROM capacity_plans ORDER BY updated_at DESC,plan_id LIMIT ?',(MAX_PLANS,))
        columns=[v[0] for v in cursor.description];result=[]
        for values in cursor.fetchall():
            value=dict(zip(columns,values));candidate=json.loads(value.pop('configuration_json'));pool=pools.get(value['selector_key'])
            stale=(pool is None or pool['base_hash']!=value['base_hash'] or candidate['configuration_change']['kind']!='unknown' and not self._configuration_base_current(candidate,snapshot,pool))
            value.update(effective_status=value['status'] if value['status'] in ('closed','deferred') else 'stale_base' if stale else 'evidence_unavailable' if not pool or not pool.get('current') else value['status'],
                         review_overdue=now>value['review_at'] and value['status']!='closed',executable=False,detail='/api/capacity/plans/'+value['plan_id'])
            result.append(value)
        return result

    def _public_plan(self,record,pools,now,snapshot):
        value=json.loads(record['payload_json']);pool=pools.get(value['selector_key'])
        gaps=list(value['candidate'].get('gaps',[]))
        base_known=self._configuration_base_current(value['candidate'],snapshot,pool)
        stale=(pool is None or pool['base_hash']!=value['base_hash']
               or value['candidate']['configuration_change']['kind']!='unknown' and not base_known)
        if stale:gaps.append('configuration_or_eligibility_base_changed')
        if not pool or not pool.get('current'):gaps.append('current_capacity_evidence_unavailable')
        if pool:gaps.extend(pool['gaps'])
        if value['candidate']['budget']['cpu_millicores'] is None or value['candidate']['budget']['memory_bytes'] is None:gaps.append('owner_resource_budget_unknown')
        if value['candidate']['configuration_change']['kind']=='unknown':gaps.append('exact_configuration_diff_unknown')
        effective=(value['status'] if value['status'] in ('closed','deferred') else 'stale_base' if stale else 'evidence_unavailable' if not pool or not pool.get('current') else value['status'])
        return {'plan_id':record['plan_id'],'version':record['version'],**value,'effective_status':effective,'gaps':sorted(set(gaps)),
                'review_overdue':now>value['review_at'] and value['status']!='closed','executable':False}

    @staticmethod
    def _configuration_base_current(candidate,snapshot,pool):
        change=candidate['configuration_change'];base=change.get('base')
        if not base:return False
        if base['kind']=='selector_basis':return pool is not None and base['repo']==pool['repo'] and base['revision']==pool['base_hash']
        if base['kind']=='binding_revision':
            return any(v.get('resource_id')==candidate['target']['resource_id'] and v.get('binding_revision')==base['revision'] for v in snapshot.get('inventory',[]))
        return (snapshot.get('source_heads',{}).get(base['repo'])==base['revision']
                and snapshot.get('source_definition_quality',{}).get(base['repo']) is True)

    @staticmethod
    def _candidate(value,category):
        wire.fields(value,('owning_tool','target','configuration_change','budget','qualification_checks','gaps'))
        tool=wire.text(value['owning_tool'],'governing owner tool',128)
        wire.fields(value['target'],('resource_id','runner_uuid','physical_host_id'))
        target={k:(None if value['target'][k] is None else wire.identifier(value['target'][k]) if k=='resource_id' else
                   wire.instance_uuid(value['target'][k]) if k=='runner_uuid' else wire.label(value['target'][k],'physical host ID')) for k in value['target']}
        change=value['configuration_change'];wire.fields(change,('kind','target','base','patch'))
        wire.require(change['kind'] in ('unknown','none','unified_diff'),'invalid configuration change kind')
        base=change['base']
        if base is not None:
            wire.fields(base,('kind','repo','revision'))
            wire.require(base['kind'] in ('git_commit','binding_revision','selector_basis'),'invalid configuration base')
            wire.require(type(base['revision']) is str and re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}',base['revision']) is not None,'configuration base requires exact revision')
            if base['repo'] is not None:wire.text(base['repo'],'configuration repository',128)
        if change['kind']=='unified_diff':
            path=wire.text(change['target'],'configuration target',256)
            wire.require(not path.startswith('/') and '..' not in path.split('/'),'configuration target must be repository-relative')
            patch=multiline(change['patch'],'exact configuration diff',8192)
            wire.require(re.search(r'(?m)^--- a/'+re.escape(path)+r'(?:\t[^\r\n]*)?\r?$',patch) is not None and re.search(r'(?m)^\+\+\+ b/'+re.escape(path)+r'(?:\t[^\r\n]*)?\r?$',patch) is not None and re.search(r'(?m)^@@ -[0-9]+(?:,[0-9]+)? \+[0-9]+(?:,[0-9]+)? @@(?:[^\r\n]*)?\r?$',patch) is not None,'unified diff must name its target and exact hunks')
            wire.require(len(re.findall(r'(?m)^--- ',patch))==1 and len(re.findall(r'(?m)^\+\+\+ ',patch))==1,'a proposal diff must change its single named configuration target')
            wire.require(not re.search(r'(?i)(?:["\']?(?:token|password|secret|private_key)["\']?\s*[:=]|BEGIN .*PRIVATE KEY)',patch),'capacity plans cannot carry credential changes')
            wire.require(base is not None and base['kind']=='git_commit','configuration diff requires governing source commit')
        elif change['kind']=='none':wire.require(change['target'] is None and change['patch']=='','no-change proposal must contain no configuration effect')
        else:wire.require(change['target'] is None and change['patch'] is None,'unknown diff must remain explicitly unknown')
        budget=value['budget'];wire.fields(budget,('kind','cpu_millicores','memory_bytes','storage_bytes','cost_minor_units','currency','evidence'))
        wire.require(budget['kind'] in ('unknown','proposed_limit','retained_allocation'),'invalid budget basis')
        for key in ('cpu_millicores','memory_bytes','storage_bytes','cost_minor_units'):
            if budget[key] is not None:wire.integer(budget[key],key,minimum=0)
        if budget['currency'] is not None:wire.require(type(budget['currency']) is str and re.fullmatch('[A-Z]{3}',budget['currency']) is not None,'currency must be a named three-letter code')
        if budget['cost_minor_units'] is not None:wire.require(budget['currency'] is not None,'cost requires currency')
        if budget['evidence'] is not None:wire.text(budget['evidence'],'budget evidence',512)
        for field in ('qualification_checks','gaps'):
            wire.require(type(value[field]) is list and len(value[field])<=32,'invalid plan '+field)
            for text in value[field]:wire.text(text,'plan '+field,256)
        if category=='restore_existing':wire.require(target['resource_id'] is not None,'restore plan requires a bound resource')
        return {'owning_tool':tool,'target':target,'configuration_change':change,'budget':budget,
                'qualification_checks':list(value['qualification_checks']),'gaps':list(value['gaps'])}

    def _plan_body(self,body,now,pools):
        wire.fields(body,('selector_key','base_hash','category','owner','workstream','next_step','review_at','status','candidate'))
        key=wire.fingerprint(body['selector_key']);base_hash=wire.fingerprint(body['base_hash'])
        wire.require(body['category'] in ('restore_existing','qualify_alternative','change_owner_policy','acquire_resources'),'invalid capacity plan category')
        wire.require(body['status'] in ('draft','review_ready','deferred','closed'),'invalid plan status')
        owner=wire.text(body['owner'],'named plan owner',128);workstream=wire.text(body['workstream'],'named workstream',128)
        next_step=wire.text(body['next_step'],'next step',1024);review=wire.integer(body['review_at'],'review date',minimum=0)
        if body['status']!='closed':wire.require(now<review<=now+366*86400,'review date must be future and within a year')
        candidate=self._candidate(body['candidate'],body['category']);pool=pools.get(key)
        if body['status']=='review_ready':

            if pool is None or not pool.get('current') or base_hash!=pool['base_hash']:raise APIError(409,'review-ready proposal requires a current unchanged base')
            change=candidate['configuration_change'];budget=candidate['budget']
            wire.require(change['kind']!='unknown' and change['base'] is not None,'review-ready proposal needs exact diff/base or pinned no-change')
            wire.require(budget['kind']!='unknown' and budget['cpu_millicores'] is not None and budget['cpu_millicores']>0 and budget['memory_bytes'] is not None and budget['memory_bytes']>0 and budget['evidence'] is not None,'review-ready proposal needs a declared evidenced owner budget')
        return {'selector_key':key,'base_hash':base_hash,'category':body['category'],'owner':owner,'workstream':workstream,
                'next_step':next_step,'review_at':review,'status':body['status'],'candidate':candidate}

    def _save_revision(self,plan_id,version,payload,now):
        if self.db.execute('SELECT COUNT(*) FROM capacity_plan_revisions').fetchone()[0]>=MAX_REVISIONS:raise OperationsCapacityError('capacity revision history bound reached')
        encoded=operations.json_text(payload,limit=32768);self._charge(len(encoded.encode()))
        self.db.execute('INSERT INTO capacity_plan_revisions VALUES (?,?,?,?)',(plan_id,version,now,encoded))

    def create_plan(self,actor,body,now):
        wire.fields(body,('request_id','plan'));request_id=wire.identifier(body['request_id']);actor=wire.label(actor,'authenticated actor')
        canonical=wire.digest(body);request_key=wire.digest([actor,request_id])
        with self.s._transaction():
            existing=row(self.db,'SELECT * FROM capacity_plans WHERE request_key=?',(request_key,))
            view=self._view_locked(now);pools={p['selector_key']:p for p in view['pools']}
            if existing:
                if existing['request_hash']!=canonical:raise APIError(409,'plan request ID already has different content')
                return {'ok':True,'created':False,'plan':self._public_plan(existing,pools,now,view)}
            if self.db.execute('SELECT COUNT(*) FROM capacity_plans').fetchone()[0]>=MAX_PLANS:raise OperationsCapacityError('capacity plan bound reached')
            value=self._plan_body(body['plan'],now,pools)
            pool=pools.get(value['selector_key'])
            if pool is None or pool['base_hash']!=value['base_hash']:raise APIError(409,'capacity base changed; review the current selector evidence')
            if value['status']=='review_ready' and not self._configuration_base_current(value['candidate'],view,pool):raise APIError(409,'configuration source base changed or is not established')
            value.update(created_by=actor,created_at=now,updated_by=actor,updated_at=now,evidence={'observation_id':view['observation_id'],
                'burden':pool['burden'],'retained_incident_episodes':pool['retained_incident_episodes'],'source_constraints':{**{k:view['constraints'].get(k) for k in ('source_repo','source_path','source_revision','currently_verified')},'projection_hash':wire.digest(view['constraints'])},
                'metric':'sampled_estimate_not_forecast'})
            encoded=operations.json_text(value,limit=32768)
            configuration=operations.json_text({'configuration_change':{k:value['candidate']['configuration_change'][k] for k in ('kind','base')},'target':value['candidate']['target']})
            self._charge(len(encoded.encode())+len(configuration.encode()));identity=secrets.token_hex(16)
            self.db.execute('INSERT INTO capacity_plans(plan_id,version,status,selector_key,base_hash,owner,workstream,review_at,category,configuration_json,request_key,request_hash,created_at,updated_at,payload_json) VALUES (?,1,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (identity,value['status'],value['selector_key'],value['base_hash'],value['owner'],value['workstream'],value['review_at'],value['category'],configuration,request_key,canonical,now,now,encoded))
            self._save_revision(identity,1,value,now)
            self.s.journal._event('capacity_plan_created',None,now,actor=actor,source_kind='operator',payload={'plan_id':identity,'version':1,'owner':value['owner'],
                'workstream':value['workstream'],'review_at':value['review_at'],'configuration_hash':wire.digest(value['candidate']['configuration_change'])},mandatory=False)
            record=row(self.db,'SELECT * FROM capacity_plans WHERE plan_id=?',(identity,))
            return {'ok':True,'created':True,'plan':self._public_plan(record,pools,now,view)}

    def update_plan(self,identity,actor,body,now):
        wire.identifier(identity);wire.label(actor,'authenticated actor');wire.fields(body,('expected_version','plan'))
        expected=wire.integer(body['expected_version'],'expected plan version')
        with self.s._transaction():
            record=row(self.db,'SELECT * FROM capacity_plans WHERE plan_id=?',(identity,))
            if record is None:raise APIError(404,'capacity plan not recorded')
            if record['version']!=expected:raise APIError(409,'capacity plan version changed; review current plan')
            view=self._view_locked(now);pools={p['selector_key']:p for p in view['pools']};value=self._plan_body(body['plan'],now,pools)
            pool=pools.get(value['selector_key'])
            if value['status']=='review_ready' and not self._configuration_base_current(value['candidate'],view,pool):raise APIError(409,'configuration source base changed or is not established')
            original=json.loads(record['payload_json'])
            wire.require(value['selector_key']==original['selector_key'],'a plan cannot change selector scope')
            evidence=original['evidence']
            if pool is not None and value['base_hash']==pool['base_hash']:
                evidence={'observation_id':view['observation_id'],'burden':pool['burden'],'retained_incident_episodes':pool['retained_incident_episodes'],
                          'source_constraints':{**{k:view['constraints'].get(k) for k in ('source_repo','source_path','source_revision','currently_verified')},'projection_hash':wire.digest(view['constraints'])},'metric':'sampled_estimate_not_forecast'}
            value.update(created_by=original['created_by'],created_at=original['created_at'],updated_by=actor,updated_at=now,evidence=evidence)
            version=wire.integer(expected+1,'next plan version');encoded=operations.json_text(value,limit=32768)
            configuration=operations.json_text({'configuration_change':{k:value['candidate']['configuration_change'][k] for k in ('kind','base')},'target':value['candidate']['target']})
            self._charge(len(encoded.encode())+len(configuration.encode())-len(record['payload_json'].encode())-len(record['configuration_json'].encode()))
            self.db.execute('UPDATE capacity_plans SET version=?,status=?,base_hash=?,owner=?,workstream=?,review_at=?,category=?,configuration_json=?,updated_at=?,payload_json=? WHERE plan_id=?',
                (version,value['status'],value['base_hash'],value['owner'],value['workstream'],value['review_at'],value['category'],configuration,now,encoded,identity))
            self._save_revision(identity,version,value,now)
            self.s.journal._event('capacity_plan_updated',None,now,actor=actor,source_kind='operator',payload={'plan_id':identity,'version':version,'owner':value['owner'],
                'review_at':value['review_at'],'configuration_hash':wire.digest(value['candidate']['configuration_change'])},mandatory=False)
            return {'ok':True,'plan':self._public_plan(row(self.db,'SELECT * FROM capacity_plans WHERE plan_id=?',(identity,)),pools,now,view)}

    def plan(self,identity,now,version=None):
        wire.identifier(identity)
        with self.s._transaction(write=False):
            record=row(self.db,'SELECT * FROM capacity_plans WHERE plan_id=?',(identity,))
            if record is None:raise APIError(404,'capacity plan not recorded')
            if version is not None:
                wire.integer(version,'plan revision');found=row(self.db,'SELECT payload_json FROM capacity_plan_revisions WHERE plan_id=? AND version=?',(identity,version))
                if found is None:raise APIError(404,'capacity plan revision not retained')
                return {'schema_version':1,'plan_id':identity,'version':version,'plan':json.loads(found['payload_json']),'executable':False}
            view=self._view_locked(now);pools={p['selector_key']:p for p in view['pools']}
            return {'schema_version':1,'server_now':now,'current_before':view.get('current_before',now),'current':view['current'],'plan':self._public_plan(record,pools,now,view)}
