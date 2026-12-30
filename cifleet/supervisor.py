"""Deterministic bounded supervision; all effects use Recovery's owner executor.

Only reviewed private policy or an authenticated policy update supplies authority.
Counters, breakers and consideration state survive action retention and restarts.
"""
import json
import secrets

from . import action_protocol as wire, operations
from .action_delivery import row
from .operations_api import APIError
from .operations_journal import ActionConflict
from .operations_store import OperationsCapacityError
from .recovery import ready_jobs, source_fresh
from .recovery_contracts import command_binding

DEFAULTS={'mode':'observe','policy_version':1,'allowed_actions':['start_vm'],'resources':[],
          'max_inflight_global':1,'max_inflight_per_host':1,'recovery_attempts_per_resource_hour':1,
          'cooldown_seconds':900,'require_agent_max_age_seconds':15,'require_forge_max_age_seconds':15}
SLOT_BYTES=4096
MAX_POLICY_CHANGES=1024


def parse_policy(value,registry=None):
    if type(value) is not dict or set(value)-set(DEFAULTS):raise ValueError('unknown supervisor policy keys')
    p=dict(DEFAULTS);p.update(value)
    wire.require(p['mode'] in ('observe','manual','guarded'),'unknown supervisor mode')
    wire.require(type(p['policy_version']) is int and p['policy_version']==1,'unsupported policy version')
    wire.require(type(p['allowed_actions']) is list and all(type(v) is str for v in p['allowed_actions'])
                 and p['allowed_actions']==sorted(set(p['allowed_actions']))
                 and set(p['allowed_actions'])<={'start_vm','start_service'}, 'unsupported or duplicate supervisor action')
    wire.integer(p['max_inflight_global'],'global in-flight bound',maximum=4)
    wire.require(type(p['max_inflight_per_host']) is int and p['max_inflight_per_host']==1,'one action per physical host is required')
    wire.require(type(p['recovery_attempts_per_resource_hour']) is int and p['recovery_attempts_per_resource_hour']==1,'one attempt per resource/hour is required')
    wire.integer(p['cooldown_seconds'],'cooldown',minimum=900,maximum=86400)
    for name in ('require_agent_max_age_seconds','require_forge_max_age_seconds'):wire.integer(p[name],name,maximum=15)
    wire.require(type(p['resources']) is list and len(p['resources'])<=wire.MAX_RESOURCES,'invalid explicit recovery allowlist')
    resources=[];seen=set()
    for item in p['resources']:
        wire.fields(item,('resource_id','revision'))
        identity=wire.identifier(item['resource_id']);revision=wire.fingerprint(item['revision'])
        wire.require(identity not in seen,'duplicate policy resource');seen.add(identity)
        if registry is not None:
            contract=registry.resources.get(identity)
            wire.require(contract is not None and contract.revision==revision,'policy binding is absent or changed')
            wire.require(contract.qualification['decision']=='qualified','automatic policy requires qualified live evidence')
        resources.append({'resource_id':identity,'revision':revision})
    p['resources']=sorted(resources,key=lambda item:item['resource_id'])
    return wire.decoded(wire.encoded(p,32768).encode(),32768)


def bootstrap_policy(value,registry,db):
    # Existing durable policy is authoritative. Stale bootstrap references must
    # not prevent an observer restart after reviewed qualification rotation.
    exists=db.execute('SELECT 1 FROM delivery_supervisor_policy WHERE id=1').fetchone()
    return parse_policy(value,None if exists else registry)


def evaluate(policy,inputs):
    """Pure decision, including boundaries; never reserves or issues an effect."""
    reasons=set(inputs.get('base_refusals',()))
    now=inputs['now'];state=inputs.get('state',{})
    if policy['mode']!='guarded':reasons.add('mode_'+policy['mode'])
    operation=inputs.get('operation','start_vm')
    if operation not in policy['allowed_actions']:reasons.add('action_not_allowlisted')
    if not inputs['allowlisted']:reasons.add('resource_not_allowlisted')
    if not inputs['qualified']:reasons.add('automatic_qualification_missing')
    if not inputs['incident']:reasons.add('no_current_bound_offline_episode')
    if not inputs['ready_demand']:reasons.add('no_eligible_ready_demand')
    if inputs.get('global_hold'):reasons.add('global_breaker_open')
    if state.get('breaker'):reasons.add('resource_breaker_open')
    if now<state.get('last_clock',0):reasons.add('clock_regressed')
    if inputs['inflight_global']>=policy['max_inflight_global']:reasons.add('global_inflight_limit')
    if inputs['inflight_host']>=policy['max_inflight_per_host']:reasons.add('physical_host_inflight_limit')
    if not inputs.get('own_command'):
        attempt=state.get('last_attempt_at')
        if attempt is not None and now-attempt<3600:reasons.add('resource_hourly_attempt_limit')
        if now<state.get('cooldown_until',0):reasons.add('resource_cooldown')
        if inputs['incident'] and state.get('last_episode')==inputs['episode_key']:reasons.add('episode_already_attempted')
    blocked=sorted(reasons)
    hypothetical=[v for v in blocked if v not in ('mode_observe','mode_manual')]
    return {'decision':operation if not blocked else 'refused','would_start':not hypothetical,'refusals':blocked}



def _forge_version(value):
    """`<collector generation>:<counter>` as a pair of ints, or None when it is not that shape."""
    if type(value) is not str:return None
    generation,sep,counter=value.partition(':')
    if not sep or not generation.isdigit() or not counter.isdigit():return None
    return int(generation),int(counter)


def proof_not_newer(pair,owner_sequence,forge_version):
    """The proof pair was observed in this owner and Forge session and is not ahead of current evidence.

    Reset already requires the current evidence itself to be healthy. Its proof needs
    two fresh, advancing observations, not a match with the owner's latest report,
    because owners report every few seconds and the proof only advances when both
    the owner sequence and the Forge version move. Requiring equality made a global
    reset race every enrolled owner at once. Unparsable versions still need equality.
    """
    sequence=pair.get('owner_sequence')
    if type(sequence) is not int or type(owner_sequence) is not int or not 0<sequence<=owner_sequence:return False
    proof,current=_forge_version(pair.get('forge_version')),_forge_version(forge_version)
    if proof is None or current is None:return pair.get('forge_version')==forge_version
    return proof[0]==current[0] and proof[1]<=current[1]

class Supervisor:
    def __init__(self,collector,initial):
        self.c=collector;self.r=collector.recovery;self.s=collector.store.operations;self.d=collector.store.delivery
        self.error=None
        with self.s._transaction():
            if not self.s.db.execute('SELECT 1 FROM delivery_supervisor_global WHERE id=1').fetchone():
                self.d._charge(SLOT_BYTES,admission=True)
                self.s.db.execute('INSERT INTO delivery_supervisor_global VALUES (1,?)',(operations.json_text({'hold':None,'version':1}).ljust(SLOT_BYTES),))
            found=row(self.s.db,'SELECT payload_json FROM delivery_supervisor_policy WHERE id=1')
            if found is None:
                value={'generation':1,'policy':initial,'hash':wire.digest(initial),'actor':'configuration',
                       'changed_at':int(self.c.clock()),'reason':'initial reviewed configuration'}
                encoded=operations.json_text(value,limit=65536);self.d._charge(len(encoded.encode()),admission=True)
                self.s.db.execute('INSERT INTO delivery_supervisor_policy VALUES (1,?)',(encoded,))
            else:
                value=json.loads(found['payload_json']);parse_policy(value['policy'])
                if value['hash']!=wire.digest(value['policy']):raise ValueError('persisted policy hash mismatch')
            # The durable reviewed policy is authoritative after its first boot.
            self.c.config['supervisor']=value['policy']

    def _policy(self):
        value=json.loads(self.s.db.execute('SELECT payload_json FROM delivery_supervisor_policy WHERE id=1').fetchone()[0])
        global_state=self._global()
        value.update(global_hold=global_state['hold'],global_hold_version=global_state['version'])
        return value

    def _global(self):
        return json.loads(self.s.db.execute('SELECT payload_json FROM delivery_supervisor_global WHERE id=1').fetchone()[0])

    def _save_global_hold(self,value):
        encoded=operations.json_text({'hold':value,'version':self._global()['version']+1})
        if len(encoded.encode())>SLOT_BYTES:raise OperationsCapacityError('global safety hold exceeds reserved slot')
        self.s.db.execute('UPDATE delivery_supervisor_global SET payload_json=? WHERE id=1',(encoded.ljust(SLOT_BYTES),))

    def _unhealthy_signals(self):
        """The storage/observation conditions that open the global hold, each named with its bounded cause."""
        found={}
        if self.s.payload_bytes()>=self.s.limits.payload_bytes-self.s.limits.reserve_bytes:found['payload_pressure']=True
        if self.s.db.execute('SELECT COUNT(*) FROM delivery_supervisor_changes').fetchone()[0]>=MAX_POLICY_CHANGES:found['policy_changes_full']=True
        for name,value in (('supervisor_error',self.error),('recovery_error',self.r.error),('operations_error',self.c.operations_error),
                           ('operations_control_error',self.c.operations_control_error),
                           ('operations_maintenance_error',self.c.store.operations_maintenance_error)):
            if value:found[name]=str(value)[:120]
        return found

    def _state(self,uuid):
        found=row(self.s.db,'SELECT payload_json FROM delivery_supervisor_resources WHERE resource_uuid=?',(uuid,))
        return json.loads(found['payload_json']) if found else None

    def _save_state(self,uuid,value):
        encoded=operations.json_text(value)
        if len(encoded.encode())>SLOT_BYTES:raise OperationsCapacityError('supervisor safety state exceeds reserved slot')
        self.s.db.execute('UPDATE delivery_supervisor_resources SET payload_json=? WHERE resource_uuid=?',(encoded.ljust(SLOT_BYTES),uuid))

    def _ensure_state(self,uuid):
        value=self._state(uuid)
        if value is not None:return value
        if self.s.db.execute('SELECT COUNT(*) FROM delivery_supervisor_resources').fetchone()[0]>=4096:
            raise OperationsCapacityError('supervisor resource state capacity reached')
        value={'version':1,'last_clock':0,'last_attempt_at':None,'last_episode':None,'cooldown_until':0,
               'breaker':None,'next_consider_at':0,'consideration_window':0,'consideration_count':0,'decision':None}
        self.d._charge(SLOT_BYTES,admission=True)
        self.s.db.execute('INSERT INTO delivery_supervisor_resources VALUES (?,?)',(uuid,operations.json_text(value).ljust(SLOT_BYTES)))
        return value

    def _save_policy(self,value):
        old=self.s.db.execute('SELECT payload_json FROM delivery_supervisor_policy WHERE id=1').fetchone()[0]
        stored=dict(value);stored.pop('global_hold',None);stored.pop('global_hold_version',None)
        encoded=operations.json_text(stored,limit=65536)
        if len(encoded.encode())>65536:raise OperationsCapacityError('supervisor policy exceeds bound')
        self.d._charge(len(encoded.encode())-len(old.encode()),admission=True)
        self.s.db.execute('UPDATE delivery_supervisor_policy SET payload_json=? WHERE id=1',(encoded,))

    def _incident(self,contract,now):
        mapping=contract.mapping
        for values in self.s.db.execute("SELECT incident_id,episode,scope_json,resource_json,last_confirmed_at,confirmed_generation,evidence_quality FROM ops_incidents WHERE lifecycle='open' AND kind='pool_offline' ORDER BY first_seen_at,incident_id"):
            identity,episode,scope_json,resource_json,confirmed,generation,quality=values
            scope=json.loads(scope_json);resource=json.loads(resource_json);labels=resource.get('labels',[])
            if (quality=='fresh' and generation==self.c.operations_generation and type(confirmed) is int and 0<=now-confirmed<=15
                    and scope.get('repo') in mapping['repositories'] and labels and set(labels)<=set(mapping['labels'])):
                return {'incident_id':identity,'episode':episode}
        return None

    def _inputs(self,contract,policy,now,*,command=None):
        plan,context=self.r._plan_locked(contract,now,exclude_action=command['action_id'] if command else None)
        reasons=[v for v in plan['refusals'] if v!='policy_mode_does_not_allow_manual_execution']
        mapping=contract.mapping;state=self._state(mapping['resource']['uuid']) or {}
        incident=self._incident(contract,now)
        identity=(command or {}).get('command_id')
        count=host_count=0
        for payload in self.s.db.execute("SELECT c.envelope_json FROM delivery_commands c JOIN ops_actions a USING(action_id) WHERE a.protection='potentially_active'"):
            envelope=json.loads(payload[0])
            if envelope['command_id']==identity:continue
            count+=1
            if envelope['owner']['host_id']==mapping['owner_binding']['host_id']:host_count+=1
        current=context['current']
        owner_facts=json.loads(context['owner_row']['facts_json']) if context['owner_row'] is not None else {}
        if 'supervisor_commands_v1' not in owner_facts.get('capabilities',[]):reasons.append('supervisor_owner_protocol_unavailable')
        if current and now-current['received_at']>policy['policy']['require_agent_max_age_seconds']:reasons.append('policy_owner_age_exceeded')
        if context['envelope']:
            for key in ('forge:runners','forge:queue','forge:poll'):
                source=context['envelope'].source_versions.get(key,{})
                if type(source.get('received_at')) is not int or now-source['received_at']>policy['policy']['require_forge_max_age_seconds']:
                    reasons.append('policy_forge_age_exceeded')
        if (('resource_identity_changed' in reasons and current is not None)
                or ('registration_name_ambiguous' in reasons and source_fresh(context['envelope'],'forge:runners',now,complete=True))
                or (source_fresh(context['envelope'],'forge:runners',now,complete=True)
                    and sum(v.get('uuid')==mapping['runner_uuid'] for v in context['facts'].get('runners',[]))>1)):
            reasons.append('contradictory_identity_requires_global_hold')
        if self.s.payload_bytes()>=self.s.limits.payload_bytes-self.s.limits.reserve_bytes:reasons.append('ordinary_storage_capacity_unavailable')
        if self.s.db.execute('SELECT COUNT(*) FROM delivery_supervisor_changes').fetchone()[0]>=MAX_POLICY_CHANGES:reasons.append('policy_audit_capacity_unavailable')
        if self.error:reasons.append('supervisor_storage_or_authority_unhealthy')
        episode_key=wire.digest({'generation':policy['generation'],'resource_uuid':mapping['resource']['uuid'],'incident':incident}) if incident else None
        return {'now':now,'operation':contract.operation,'state':state,'base_refusals':reasons,'allowlisted':{'resource_id':contract.resource_id,'revision':contract.revision} in policy['policy']['resources'],
                'qualified':contract.eligible(now,automatic=True),'incident':incident,'ready_demand':len(ready_jobs(context['envelope'],mapping,now)),
                'global_hold':policy.get('global_hold'),'inflight_global':count,'inflight_host':host_count,
                'own_command':command is not None,'episode_key':episode_key,'plan':plan,'context':context}

    def _refresh_breaker(self,contract,state,now):
        command=row(self.s.db,'SELECT c.*,a.state AS action_state,a.protection FROM delivery_commands c JOIN ops_actions a USING(action_id) WHERE c.resource_uuid=? ORDER BY c.created_at DESC,c.command_id DESC LIMIT 1',(contract.mapping['resource']['uuid'],))
        reason=None
        if now<state.get('last_clock',0):reason='clock_regressed'
        if command and command['command_id']!=state.get('resolved_command_id'):
            if command['action_state'] in ('held','delivery_unknown'):reason='unresolved_owner_work'
            envelope=json.loads(command['envelope_json']);proof=self.r._terminal_proof(envelope)
            if proof and proof['outcome'] in ('rejected','deferred'):reason='owner_execution_'+proof['outcome']
        if reason and (not state.get('breaker') or state['breaker']['reason']!=reason or state['breaker'].get('command_id')!=(command['command_id'] if command else None)):
            state['breaker']={'reason':reason,'opened_at':now,'command_id':command['command_id'] if command else None}
            state['version']+=1
        state['last_clock']=max(now,state.get('last_clock',0))

    def _observe_service(self,contract,state,context,now):
        current=context['current'];service=context['service'] or {};registration=context['registration'] or {}
        healthy=(not context['reasons'] and current is not None and current['resource']['state']=='running'
                 and not current['resource']['paused'] and service.get('service_state')=='active'
                 and service.get('registration_matches') is True and service.get('capacity')==contract.mapping['capacity']
                 and registration.get('status') in ('idle','active'))
        previous=state.get('service_proof') or {}
        if not healthy:state['service_proof']={'count':0};return
        pair={'owner_sequence':current['sequence'],'forge_version':context['envelope'].source_versions['forge:runners']['source_version'],
              'collector_generation':context['envelope'].collector_generation,'revision':contract.revision}
        old=previous.get('pair') or {}
        first=(not old or old.get('collector_generation')!=pair['collector_generation'] or old.get('revision')!=pair['revision']
               or now-previous.get('at',0)>15)
        advancing=pair['owner_sequence']>old.get('owner_sequence',0) and pair['forge_version']!=old.get('forge_version')
        if first or advancing:state['service_proof']={'pair':pair,'at':now,'count':1 if first else min(2,previous.get('count',0)+1)}

    def _audit_optional(self,kind,payload,now):
        self.s.db.execute('SAVEPOINT optional_supervisor_audit')
        try:
            self.s.journal._event(kind,None,now,source_kind='supervisor',payload=payload,mandatory=False)
            self.s.db.execute('RELEASE optional_supervisor_audit');return True
        except OperationsCapacityError:
            self.s.db.execute('ROLLBACK TO optional_supervisor_audit');self.s.db.execute('RELEASE optional_supervisor_audit');return False

    def tick(self):
        try:
            with self.c.lock:
                candidate=None;now=int(self.c.clock())
                with self.s._transaction():
                    policy=self._policy()
                    if self.r.registry.resources:
                        try:self.d._current_authority()
                        except ActionConflict:
                            if policy.get('global_hold') is None:
                                policy['global_hold']={'reason':'collector_authority_unavailable','opened_at':now};self._save_global_hold(policy['global_hold'])
                            return  # normal transaction exit commits the safety hold
                    signals=self._unhealthy_signals()
                    if signals and policy.get('global_hold') is None:
                        # Name what tripped the latch: the hold outlives a transient
                        # cause, and the operator reset needs to know what to check.
                        policy['global_hold']={'reason':'storage_or_observation_unhealthy','opened_at':now,'signals':signals};self._save_global_hold(policy['global_hold'])
                # Commit reserved global safety independently of any later
                # ordinary resource allocation, optional audit or evaluation.
                with self.s._transaction():
                    policy=self._policy()
                    for contract in self.r.registry.resources.values():
                        uuid=contract.mapping['resource']['uuid'];state=self._ensure_state(uuid)
                        self._refresh_breaker(contract,state,now)
                        inputs=self._inputs(contract,policy,now);inputs['state']=state
                        self._observe_service(contract,state,inputs['context'],now)
                        if 'contradictory_identity_requires_global_hold' in inputs['base_refusals'] and not policy.get('global_hold'):
                            policy['global_hold']={'reason':'contradictory_identity','opened_at':now};self._save_global_hold(policy['global_hold']);inputs['global_hold']=policy['global_hold']
                        decision=evaluate(policy['policy'],inputs)
                        if now-state['consideration_window']>=3600:
                            state.update(consideration_window=now,consideration_count=0)
                        if now<state['next_consider_at'] or state['consideration_count']>=60:
                            self._save_state(uuid,state);continue
                        state.update(next_consider_at=now+60,consideration_count=state['consideration_count']+1)
                        material={'policy_generation':policy['generation'],'incident':inputs['incident'],'decision':decision['decision'],
                                  'would_start':decision['would_start'],'refusals':decision['refusals'][:32]}
                        # The saved decision always carries the latest check. The journal gets an event only when
                        # the outcome differs from the last one written there, so one it had no room for is tried again.
                        state['decision']={'at':now,'observation_id':self.s._get('observation_id'),**material}
                        outcome=wire.digest(material)
                        if state.get('journaled_decision')!=outcome and self._audit_optional(
                                'supervisor_considered',{'resource_id':contract.resource_id,**state['decision']},now):
                            state['journaled_decision']=outcome
                        self._save_state(uuid,state)
                        if candidate is None and decision['decision']==contract.operation:candidate=(contract,inputs['incident'])
                if candidate:self._start_locked(*candidate)
            self.error=None
        except ActionConflict:
            # A changed source/intent between consideration and admission is a
            # refusal, not authority to retry another plan in this tick.
            pass
        except Exception as error:
            self.error=type(error).__name__
            try:
                with self.c.lock,self.s._transaction():
                    if self._policy().get('global_hold') is None:
                        self._save_global_hold({'reason':'supervisor_evaluation_failed','opened_at':int(self.c.clock()),'error_type':self.error})
            except Exception:pass

    def _start_locked(self,contract,incident):
        now=int(self.c.clock())
        with self.s._transaction(write=False):
            policy=self._policy();inputs=self._inputs(contract,policy,now);decision=evaluate(policy['policy'],inputs)
        if decision['decision']!=contract.operation:raise ActionConflict('automatic plan refused: '+', '.join(decision['refusals']))
        mapping=contract.mapping;owner=self.c.owner_registry.owners[mapping['owner']]
        context={'generation':policy['generation'],'hash':policy['hash'],**incident}
        request={'operation':contract.operation,'owner':mapping['owner'],'resource':mapping['resource'],**command_binding(contract),
                 'precondition':inputs['plan']['precondition'],'authorization_seconds':30,'reason':'Restore qualified capacity for a current offline episode'}
        canonical={'origin':'supervisor','policy':context,'resource_id':contract.resource_id,'revision':contract.revision}
        def validate(_):
            current=self._policy()
            if current['generation']!=context['generation'] or current['hash']!=context['hash']:raise ActionConflict('policy generation changed')
            fresh=self._inputs(contract,current,int(self.c.clock()));decision=evaluate(current['policy'],fresh)
            if decision['decision']!=contract.operation or fresh['incident']!=incident:raise ActionConflict('automatic admission changed')
        def admitted(command):
            state=self._state(mapping['resource']['uuid']);now=int(self.c.clock())
            state.update(last_attempt_at=now,last_episode=inputs['episode_key'],last_command_id=command['command_id'],last_action_id=command['action_id'],
                         cooldown_until=now+policy['policy']['cooldown_seconds'],version=state['version']+1)
            self._save_state(mapping['resource']['uuid'],state);self.r._reserve_safety(contract,command,now)
            self.s.db.execute('UPDATE ops_actions SET incident_id=? WHERE action_id=?',(incident['incident_id'],command['action_id']))
            self.s.db.execute('UPDATE ops_events SET incident_id=? WHERE action_id=?',(incident['incident_id'],command['action_id']))
            action=self.s.journal._row(command['action_id'])
            self.s.journal._event('supervisor_attempt_admitted',action,now,source_kind='supervisor',payload=context)
        return self.d.persist_policy_intent(owner,'guarded-supervisor',request,inputs['episode_key'],now,self.c.operations_generation,
            policy=context,validator=validate,request_scope=['guarded_supervisor',contract.resource_id],canonical_request=canonical,on_created=admitted)

    def validate_command_locked(self,command):
        contract=self.r.registry.resources.get(command.get('resource_id'))
        if contract is None:raise ActionConflict('automatic resource is no longer enrolled')
        policy=self._policy();context=command.get('policy',{})
        if context.get('generation')!=policy['generation'] or context.get('hash')!=policy['hash']:raise ActionConflict('automatic policy generation is no longer current')
        inputs=self._inputs(contract,policy,int(self.c.clock()),command=command);decision=evaluate(policy['policy'],inputs)
        state=inputs['state']
        if state.get('last_command_id')!=command['command_id']:raise ActionConflict('automatic attempt identity differs from durable budget')
        if inputs['incident']!={k:context[k] for k in ('incident_id','episode')}:raise ActionConflict('automatic incident episode is no longer current')
        if decision['decision']!=contract.operation:raise ActionConflict('automatic claim refused: '+', '.join(decision['refusals']))

    def view(self):
        with self.c.lock,self.s._transaction(write=False):
            policy=self._policy();resources=[]
            for contract in self.r.registry.resources.values():
                value=self._state(contract.mapping['resource']['uuid']) or {}
                resources.append({'resource_id':contract.resource_id,'name':contract.mapping['resource']['name'],'operation':contract.operation,
                                  'physical_host_id':contract.mapping['owner_binding']['host_id'],'revision':contract.revision,
                                  'qualification':contract.qualification['decision'],'qualification_current':contract.eligible(int(self.c.clock()),automatic=True),**value})
            return {'schema_version':1,**policy,'resources':resources,'error':self.error,'live_qualification':'not_established_by_policy'}

    def coverage(self):
        """Which runners guarded recovery covers and whether the supervisor may act on each now
        (cifleet/service_state.py): the policy mode, the fleet safety hold, and per covered runner uuid its
        resource, whether the policy's allowlist names it and its open recovery breaker."""
        with self.c.lock,self.s._transaction(write=False):
            policy=self._policy();listed=policy['policy']['resources']
            runners={}
            for contract in self.r.registry.resources.values():
                state=self._state(contract.mapping['resource']['uuid']) or {}
                runners[contract.mapping['runner_uuid']]={'resource_id':contract.resource_id,'in_policy':{'resource_id':contract.resource_id,'revision':contract.revision} in listed,
                                                          'breaker':state.get('breaker')}
            return {'mode':policy['policy']['mode'],'global_hold':policy.get('global_hold'),'runners':runners}

    def change(self,change_id):
        wire.identifier(change_id)
        with self.c.lock,self.s._transaction(write=False):
            found=row(self.s.db,'SELECT payload_json FROM delivery_supervisor_changes WHERE change_id=?',(change_id,))
            if found is None:raise APIError(404,'policy change is not recorded')
            return {'schema_version':1,**json.loads(found['payload_json'])}

    def _prune_changes(self,now,current_generation):
        expired=self.s.db.execute('SELECT change_id,length(CAST(payload_json AS BLOB)) FROM delivery_supervisor_changes WHERE changed_at<? AND generation!=? ORDER BY changed_at LIMIT 128',
                                 (now-self.s.limits.history_days*86400,current_generation)).fetchall()
        if expired:
            self.d._charge(-sum(item[1] for item in expired))
            self.s.db.executemany('DELETE FROM delivery_supervisor_changes WHERE change_id=?',((item[0],) for item in expired))

    def update(self,actor,body):
        wire.fields(body,('expected_generation','policy','reason'),('request_id',))
        generation=wire.integer(body['expected_generation'],'expected policy generation');reason=wire.text(body['reason'],'policy reason',512)
        parsed=parse_policy(body['policy'])
        change_id=wire.identifier(body['request_id']) if 'request_id' in body else secrets.token_hex(16)
        try:
            with self.c.lock,self.s._transaction():
                old=self._policy();now=int(self.c.clock());self.d._current_authority()
                if old['generation']!=generation:raise ActionConflict('policy generation changed; review current policy')
                if parsed['mode']=='guarded' or parsed['resources']!=old['policy']['resources']:parse_policy(parsed,self.r.registry)
                value=dict(old,generation=wire.integer(generation+1,'next policy generation'),policy=parsed,hash=wire.digest(parsed),actor=wire.label(actor,'actor'),reason=reason,changed_at=now,change_id=change_id)
                self._prune_changes(now,old['generation'])
                self._save_policy(value)
                for values in self.s.db.execute("SELECT command_id FROM delivery_commands WHERE claimed_at IS NULL AND state NOT IN ('terminal_pending_ack','released')").fetchall():
                    command=row(self.s.db,'SELECT * FROM delivery_commands WHERE command_id=?',values)
                    if json.loads(command['envelope_json'])['origin']=='supervisor':
                        self.d._terminal_locked(command,'policy_cancelled_unclaimed','policy generation changed before claim','not_executed',now)
                if self.s.db.execute('SELECT COUNT(*) FROM delivery_supervisor_changes').fetchone()[0]>=MAX_POLICY_CHANGES:raise OperationsCapacityError('policy audit capacity reached')
                payload=operations.json_text({'change_id':change_id,'generation':value['generation'],'actor':actor,'at':now,'before':old,'after':value},limit=65536)
                self.d._charge(len(payload.encode()),admission=True)
                self.s.db.execute('INSERT INTO delivery_supervisor_changes VALUES (?,?,?,?)',(change_id,value['generation'],now,payload))
                self.s.journal._event('supervisor_policy_changed',None,now,actor=actor,payload={'change_id':change_id,'before_hash':old['hash'],
                    'after_hash':value['hash'],'generation':value['generation'],'mode':parsed['mode'],'reason':reason},mandatory=False)
            self.c.config['supervisor']=parsed;self.error=None
            return {'ok':True,'generation':value['generation'],'hash':value['hash'],'mode':parsed['mode'],'change_id':change_id}
        except (ActionConflict,ValueError):raise
        except Exception as error:
            self.error=type(error).__name__
            try:
                with self.c.lock,self.s._transaction():
                    self._save_global_hold({'reason':'operator_policy_persistence_failed','opened_at':int(self.c.clock()),'actor':actor,'request_id':change_id})
            except Exception:pass
            raise APIError(503,'policy persistence unavailable; new automatic claims held') from error

    def reset(self,actor,body):
        wire.fields(body,('expected_generation','resource_id','expected_version','reason'))
        reason=wire.text(body['reason'],'reset reason',512);generation=wire.integer(body['expected_generation'],'expected generation')
        with self.c.lock,self.s._transaction():
            policy=self._policy();self.d._current_authority();now=int(self.c.clock())
            if policy['generation']!=generation:raise ActionConflict('policy generation changed')
            if (self.r.error or self.c.operations_error or self.c.operations_control_error or self.c.store.operations_maintenance_error
                    or self.s.payload_bytes()>=self.s.limits.payload_bytes-self.s.limits.reserve_bytes
                    or self.s.db.execute('SELECT COUNT(*) FROM delivery_supervisor_changes').fetchone()[0]>=MAX_POLICY_CHANGES):raise ActionConflict('storage or observations remain unhealthy')
            contracts=list(self.r.registry.resources.values()) if body['resource_id'] is None else [self.r.registry.resources.get(wire.identifier(body['resource_id']))]
            if any(c is None for c in contracts):raise ActionConflict('reset resource is not enrolled')
            if body['resource_id'] is None:
                if wire.integer(body['expected_version'],'expected global hold version')!=policy['global_hold_version']:raise ActionConflict('global hold version changed')
                if self.s.db.execute("SELECT 1 FROM ops_actions WHERE transport='guarded_v2' AND protection='potentially_active' LIMIT 1").fetchone():
                    raise ActionConflict('unresolved guarded work still protects the global hold')
                if not all(source_fresh(self.c.operations_envelope,key,now,complete=key!='forge:poll') for key in ('forge:runners','forge:queue','forge:poll')):
                    raise ActionConflict('global reset requires fresh complete Forge evidence')
            states=[]
            for contract in contracts:
                uuid=contract.mapping['resource']['uuid'];state=self._ensure_state(uuid);context=self.r._evidence_locked(contract,now)
                if body['resource_id'] is not None and state['version']!=wire.integer(body['expected_version'],'expected breaker version'):raise ActionConflict('breaker version changed')
                service=context['service'] or {};current=context['current']
                pending=self.s.db.execute("SELECT 1 FROM delivery_commands c JOIN ops_actions a USING(action_id) WHERE c.resource_uuid=? AND a.protection='potentially_active' LIMIT 1",(uuid,)).fetchone()
                proof=state.get('service_proof') or {}
                if (context['reasons'] or current is None or current['resource']['state']!='running' or current['resource']['paused'] or pending
                        or service.get('service_state')!='active' or not service.get('registration_matches') or service.get('capacity')!=contract.mapping['capacity']
                        or not context['registration'] or context['registration'].get('status') not in ('idle','active')
                        or proof.get('count',0)<2 or not 0<=now-proof.get('at',0)<=15
                        or (proof.get('pair') or {}).get('revision')!=contract.revision
                        or (proof.get('pair') or {}).get('collector_generation')!=context['envelope'].collector_generation
                        or not proof_not_newer(proof.get('pair') or {},current['sequence'],context['envelope'].source_versions['forge:runners']['source_version'])
                        or self.r._hold(uuid).get('active') or now<state['last_clock']):
                    raise ActionConflict('breaker reset requires fresh reconciled service evidence; no counters or markers are cleared')
                states.append((uuid,state,current['sequence'],proof.get('pair')))
            for uuid,state,sequence,pair in states:
                latest=row(self.s.db,'SELECT command_id FROM delivery_commands WHERE resource_uuid=? ORDER BY created_at DESC,command_id DESC LIMIT 1',(uuid,))
                state.update(breaker=None,resolved_command_id=latest['command_id'] if latest else None,version=state['version']+1,reset={'actor':actor,'at':now,'reason':reason,'owner_sequence':sequence,'source_pair':pair})
                self._save_state(uuid,state)
            if body['resource_id'] is None:self._save_global_hold(None)
            self.s.journal._event('supervisor_breaker_reset',None,now,actor=actor,payload={'resource_id':body['resource_id'],'reason':reason,'policy_generation':generation},mandatory=False)
        self.error=None
        return {'ok':True,'counters_preserved':True,'generation':generation}
