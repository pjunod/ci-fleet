"""Guarded manual planning and independent postcondition observation.

All eligibility decisions consume committed Forge facts plus durable bound-owner
facts under Collector -> Store locks. No function here contacts an external API.
"""
import hashlib
import json

from . import action_protocol as wire, operations
from .action_delivery import row
from .recovery_contracts import command_binding, service_matches, resource_matches
from .operations_api import APIError
from .operations_journal import ActionConflict
from .operations_store import OperationsCapacityError

FRESH_SECONDS=15
PICKUP_KIND="recovery_pickup_missing"


def source_fresh(envelope,key,now,*,complete=False):
    source=envelope.source_versions.get(key,{}) if envelope is not None else {}
    when=source.get('received_at')
    return (source.get('quality')=='fresh' and source.get('ordering')=='collector' and type(when) is int
            and 0<=now-when<=FRESH_SECONDS and (not complete or source.get('coverage',{}).get('complete') is True))


def ready_jobs(envelope,mapping,now):
    if envelope is None:return []
    facts=envelope.fleet_snapshot; result=[]
    for job in facts.get('classified',{}).get('jobs',{}).get('waiting',()):
        if job.get('repo') not in mapping['repositories'] or not job.get('runs_on') or not set(job['runs_on'])<=set(mapping['labels']):continue
        flags=set(job.get('flags',())) & {'superseded','dead_on_pickup'}
        if flags and source_fresh(envelope,'forge:jobs:'+str(job.get('run_id')),now,complete=True) and source_fresh(envelope,'forge:workflows:'+job['repo'],now,complete=True):
            if 'superseded' not in flags or source_fresh(envelope,'forge:runs:'+job['repo'],now,complete=True):continue
        result.append(job)
    return result


class Recovery:
    def __init__(self,collector,registry):
        self.c=collector; self.registry=registry; self.d=collector.store.delivery; self.s=collector.store.operations
        self.error=None; self.verification_error=None

    def capture_locked(self,now):
        """Detach bounded qualified owner facts at the poll capture boundary."""
        if not self.registry.resources:return []
        result=[]
        with self.s._transaction(write=False):
            for contract in self.registry.resources.values():
                m=contract.mapping
                item={'resource_id':contract.resource_id,'revision':contract.revision,'resource':m['resource'],
                      'runner_uuid':m['runner_uuid'],'labels':m['labels'],'repositories':m['repositories'],'scope':m['scope'],
                      'capacity':m['capacity'],'physical_host_id':m['owner_binding']['host_id'],
                      'owner_agent_id':m['owner_binding']['agent_id'],'qualified':contract.eligible(now,automatic=True),
                      'manual_qualified':contract.eligible(now),'qualification_valid_until':contract.qualification['valid_until'],
                      'qualification_reviewed_at':contract.qualification['reviewed_at'],'known':False,'service':None,'verification':{},'last_action':None}
                try:
                    owner=self.c.owner_registry.owners[m['owner']]; current=self.d._resource(owner,m['resource']['uuid'],now)
                    facts=json.loads(self.d._owner(owner)['facts_json']); executor=facts.get('executor') or {}
                    service=next((v for v in executor.get('services',[]) if v.get('resource_id')==contract.resource_id),None)
                    known=(resource_matches(m,current['resource']) and executor.get('watchdog_sha256')==m['watchdog_sha256']
                           and executor.get('durable_inflight') is True and executor.get('code_hash_guard') is True
                           and service is not None and service.get('contract_hash')==contract.revision
                           and service_matches(m,service))
                    item.update(known=known,owner_sequence=current['sequence'],received_at=current['received_at'],
                                state=current['resource']['state'],paused=current['resource']['paused'],precondition=current['precondition'],service=service)
                except (ActionConflict,KeyError):pass
                action=row(self.s.db,'SELECT a.*,c.claimed_at FROM delivery_commands c JOIN ops_actions a USING(action_id) WHERE c.resource_uuid=? ORDER BY c.created_at DESC,c.command_id DESC LIMIT 1',(m['resource']['uuid'],))
                if action:
                    v=json.loads(action['verification_json'])
                    item['verification']={k:v[k] for k in ('level','pickup_status','last_checked_at','last_pair','pickup','demand_since','qualification_revision','current_evidence') if k in v}
                    item['last_action']={k:action[k] for k in ('action_id','origin','state','protection','created_at','claimed_at')}
                hold=self._hold(m['resource']['uuid'])
                monitor=hold.get('monitor',{}).get('value',{})
                if monitor:item['verification']={k:monitor[k] for k in ('level','pickup_status','last_checked_at','last_pair','pickup','demand_since','qualification_revision','current_evidence') if k in monitor}
                item['recovery_hold']={k:hold[k] for k in ('active','reason','opened_at','action_id','resolution','resolved_at') if k in hold}
                result.append(item)
        return result

    def incident_observations(self,envelope,previous):
        from .operations_detectors import _impact
        rows={v['resource_id']:v for v in envelope.fleet_snapshot.get('guarded_resources',())}
        output={}; now=envelope.received_at
        for resource_id,item in rows.items():
            verification=item.get('verification',{})
            old=next((v for v in previous if v['resource'].get('resource_id')==resource_id),None)
            hold=item.get('recovery_hold',{})
            if not old and not hold.get('active'):continue
            scope={'forge':envelope.fleet_snapshot.get('forge_identity','unknown'),'repositories':list(item['repositories'])}
            if len(item['repositories'])==1:scope['repo']=item['repositories'][0]
            mapping={'repositories':item['repositories'],'labels':item['labels']}
            jobs=ready_jobs(envelope,mapping,now); service=item.get('service') or {}
            current=(type(verification.get('last_checked_at')) is int and 0<=now-verification['last_checked_at']<=FRESH_SECONDS
                     and verification.get('qualification_revision')==item['revision'] and verification.get('current_evidence')=='fresh'
                     and (verification.get('last_pair') or {}).get('collector_generation')==envelope.collector_generation
                     and (verification.get('last_pair') or {}).get('owner_sequence',0)<=item.get('owner_sequence',0)
                     and item.get('known') and item.get('manual_qualified') and not item.get('paused') and item.get('state')=='running'
                     and service.get('service_state')=='active' and service.get('registration_matches') is True
                     and service.get('capacity')==item['capacity']
                     and all(source_fresh(envelope,k,now,complete=k!='forge:poll') for k in ('forge:runners','forge:queue','forge:poll')))
            condition='unknown'; reason=None
            if current:
                if hold.get('active') and jobs:condition='present'
                elif hold.get('active') is False and hold.get('resolution') in ('eligible_pickup_observed','demand_withdrawn'):
                    condition='absent';reason=hold['resolution']
            resource={'subject':resource_id,'resource_id':resource_id,'runner_uuid':item['runner_uuid'],
                      'vm':item['resource']['name'],'labels':list(item['labels']),'owning_tool':'runner_watchdog'}
            observation=operations.IncidentObservation(PICKUP_KIND,scope,resource_id,resource,condition,
                quality='unknown' if condition=='unknown' else 'fresh',severity='blocking',detector_version='guarded-postcondition-1',
                evidence={'qualification_revision':item['revision'],'owner_sequence':item.get('owner_sequence'),
                          'action_id':(item.get('last_action') or {}).get('action_id'),'demand_since':verification.get('demand_since'),
                          'meaning':'service availability did not establish eligible pickup','no_automatic_restart':True},
                impact=_impact(jobs,envelope.fleet_snapshot.get('ready_since',{})),clear_reason=reason)
            if old or condition=='present':output[observation.fingerprint]=observation
        for old in previous:
            if old['fingerprint'] not in output:
                output[old['fingerprint']]=operations.IncidentObservation(PICKUP_KIND,old['scope'],old['resource']['subject'],old['resource'],
                    'unknown',quality='unknown',severity='blocking',detector_version='guarded-postcondition-1')
        return list(output.values())

    def resources(self):
        return {'schema_version':1,'resources':[{'resource_id':c.resource_id,'name':c.mapping['resource']['name'],
            'qualification':c.qualification['decision'],'revision':c.revision,'operation':c.operation} for c in self.registry.resources.values()],
            'verification_error':self.verification_error,'recovery_error':self.error}

    def _evidence_locked(self,contract,now):
        mapping=contract.mapping; reasons=[]; envelope=self.c.operations_envelope
        if (envelope is None or envelope.observation_id!=self.s._get('observation_id')
                or envelope.collector_generation!=self.s._get('collector_generation') or not 0<=now-envelope.received_at<=FRESH_SECONDS):
            reasons.append('committed_observation_unavailable')
        for key in ('forge:runners','forge:queue','forge:poll'):
            if not source_fresh(envelope,key,now,complete=key!='forge:poll'):reasons.append(key.replace(':','_')+'_stale_or_incomplete')
        if not contract.eligible(now):reasons.append('reviewed_qualification_expired')
        facts=operations.thaw(envelope.fleet_snapshot) if envelope is not None else {}
        registrations=[r for r in facts.get('runners',[]) if r.get('uuid')==mapping['runner_uuid']]
        registration=registrations[0] if len(registrations)==1 else None
        if registration is None:reasons.append('registration_missing_or_ambiguous')
        else:
            if sum(r.get('name')==registration.get('name') for r in facts.get('runners',[]))!=1:reasons.append('registration_name_ambiguous')
            labels=[v if isinstance(v,str) else v.get('name') if isinstance(v,dict) else None for v in registration.get('labels',[])]
            if not all(isinstance(v,str) for v in labels) or sorted(labels)!=mapping['labels']:reasons.append('registration_labels_changed')
            scope=mapping['scope']
            if (registration.get('scope','org')!=scope['kind'] or
                    (scope['kind']=='repo' and registration.get('scope_repo')!=scope['value']) or
                    (scope['kind']=='org' and self.c.forge.org!=scope['value'])):reasons.append('registration_scope_changed')
        owner=self.c.owner_registry.owners.get(mapping['owner']); current=None; service=None; owner_row=None
        try:
            if owner is None:raise ActionConflict('owner is no longer enrolled')
            owner_row=self.d._owner(owner)
            current=self.d._resource(owner,mapping['resource']['uuid'],now)
            if not resource_matches(mapping,current['resource']):reasons.append('resource_identity_changed')
            owner_facts=json.loads(owner_row['facts_json']); executor=owner_facts.get('executor') or {}
            if (executor.get('watchdog_sha256')!=mapping['watchdog_sha256'] or executor.get('owner_contract_version')!=mapping['owner_contract_version']
                    or executor.get('identity_admission')!=1 or executor.get('durable_inflight') is not True
                    or executor.get('code_hash_guard') is not True or 'commands_v2' not in owner_facts.get('capabilities',())
                    or 'terminal_disposition_v1' not in owner_facts.get('capabilities',())):
                reasons.append('installed_owner_contract_unqualified')
            services=[v for v in executor.get('services',[]) if v.get('resource_id')==contract.resource_id]
            service=services[0] if len(services)==1 else None
            if (service is None or service.get('contract_hash')!=contract.revision or service.get('resource_uuid')!=mapping['resource']['uuid']
                    or not service_matches(mapping,service)):
                reasons.append('owner_service_binding_unqualified')
        except ActionConflict:reasons.append('bound_owner_evidence_stale_or_incomplete')
        return {'mapping':mapping,'envelope':envelope,'facts':facts,'registration':registration,'owner':owner,
                'owner_row':owner_row,'current':current,'service':service,'reasons':sorted(set(reasons))}

    def _plan_locked(self,contract,now,*,exclude_action=None,precondition=None,valid_until=None):
        context=self._evidence_locked(contract,now); mapping=context['mapping']; reasons=list(context['reasons'])
        current=context['current']; service=context['service']; registration=context['registration']
        supervisor=getattr(self.c,'supervisor',None)
        mode=supervisor._policy()['policy']['mode'] if supervisor is not None else self.c.config.get('supervisor',{}).get('mode','observe')
        if mode not in ('manual','guarded'):reasons.append('policy_mode_does_not_allow_manual_execution')
        if getattr(self.c,'operations_inflight',set()):reasons.append('legacy_control_admission_in_progress')
        if self.error or self.c.operations_error or self.c.operations_control_error or self.c.store.operations_maintenance_error:
            reasons.append('operations_or_recovery_storage_unhealthy')
        if current:
            if current['resource']['state']!='stopped':reasons.append('service_is_not_explicitly_failed' if contract.operation=='start_service' else 'vm_is_not_explicitly_stopped')
            if current['resource']['paused']:reasons.append('owner_maintenance_intent')
        if registration and registration.get('status')!='offline':reasons.append('registration_is_not_offline_for_failed_service' if contract.operation=='start_service' else 'registration_is_not_offline_for_stopped_vm')
        if service and service.get('backoff_until',0)>now:reasons.append('owning_watchdog_backoff')
        if mapping['owner']:
            pending=self.s.db.execute("SELECT 1 FROM delivery_commands c JOIN ops_actions a USING(action_id) WHERE c.principal=? AND a.protection='potentially_active' AND c.action_id!=? LIMIT 1",
                                      (mapping['owner'],exclude_action or '')).fetchone()
            if pending:reasons.append('host_has_unresolved_guarded_work')
        for target_json,evidence_json in self.s.db.execute("SELECT target_json,evidence_json FROM ops_actions WHERE transport='legacy_volatile' AND protection='potentially_active'"):
            target=json.loads(target_json); evidence=json.loads(evidence_json)
            if evidence.get('owner')==mapping['owner_binding']['agent_id'] or evidence.get('uuid')==mapping['runner_uuid'] or (target.get('target') and target.get('target') in (mapping['resource']['name'],(registration or {}).get('name'))):
                reasons.append('legacy_owning_tool_work_unresolved'); break
        hold=self._hold(mapping['resource']['uuid'])
        if hold.get('active'):reasons.append('eligible_pickup_unresolved')
        if contract.qualification['decision']=='manual_validation':
            used=row(self.s.db,'SELECT payload_json FROM delivery_validation_uses WHERE resource_uuid=? AND qualification_revision=?',
                     (mapping['resource']['uuid'],contract.revision))
            if used and json.loads(used['payload_json'])['action_id']!=exclude_action:
                reasons.append('one_manual_qualification_action_already_consumed')
        name=registration.get('name') if registration else None
        for job in context['facts'].get('classified',{}).get('jobs',{}).get('running',[]):
            if job.get('runner')==name and name:reasons.append('registered_resource_has_active_job')
            elif not job.get('runner') and job.get('repo') in mapping['repositories'] and set(job.get('runs_on',()))<=set(mapping['labels']):
                reasons.append('eligible_running_job_placement_uncertain')
        if current and precondition is not None:
            if precondition['hash']!=current['precondition']['hash'] or precondition['version']>current['sequence']:
                reasons.append('reviewed_precondition_changed')
        selected=precondition or (current['precondition'] if current else {'version':1,'hash':'0'*64})
        expiry=min(valid_until if valid_until is not None else now+FRESH_SECONDS,contract.qualification['valid_until'])
        if valid_until is not None and not now<valid_until<=now+FRESH_SECONDS:reasons.append('reviewed_plan_expired')
        if current:expiry=min(expiry,current['received_at']+FRESH_SECONDS)
        envelope=context['envelope']
        if envelope:
            for key in ('forge:runners','forge:queue','forge:poll'):
                timestamp=envelope.source_versions.get(key,{}).get('received_at')
                if type(timestamp) is int:expiry=min(expiry,timestamp+FRESH_SECONDS)
        if valid_until is not None and expiry<valid_until:reasons.append('reviewed_source_window_expired')
        basis={'resource_id':contract.resource_id,'revision':contract.revision,'resource':mapping['resource'],
               'registration':{'uuid':mapping['runner_uuid'],'scope':mapping['scope'],'labels':mapping['labels']},
               'authority':self.d._current_authority(),'precondition':selected,'valid_until':expiry}
        plan_hash=wire.digest(basis)
        public={'schema_version':1,'resource_id':contract.resource_id,'resource':mapping['resource'],
                'operation':contract.operation,'owner_tool':'native_owner' if 'service_runtime' in mapping else 'runner_watchdog','qualification':contract.qualification['decision'],
                'qualification_revision':contract.revision,'eligible':not reasons,'refusals':sorted(set(reasons)),
                'precondition':selected,'valid_until':expiry,'plan_hash':plan_hash,'mode':mode,
                'effect':('Start the exact existing failed service through its qualified owner; preserve maintenance and budgets.' if contract.operation=='start_service' else 'Start the existing stopped VM through its owner; preserve pauses, labels and allocations.'),
                'verification':'Execution, service availability and eligible pickup are separate observations.'}
        return public,context

    def plan(self,resource_id):
        wire.identifier(resource_id)
        contract=self.registry.resources.get(resource_id)
        if contract is None:raise APIError(404,'resource is not enrolled for guarded recovery')
        with self.c.lock,self.s._transaction(write=False):return self._plan_locked(contract,int(self.c.clock()))[0]

    @staticmethod
    def public_action(value):
        command=value['command']
        return {'ok':True,'action_id':command['action_id'],'command_id':command['command_id'],'state':value['state'],
                'created':value['created'],'transport':'guarded_v2','journal':'/api/journal?action_id='+command['action_id']}

    def request_status(self,actor,resource_id,request_id):
        with self.c.lock:value=self.d.lookup_request(actor,resource_id,request_id)
        if value is None:raise APIError(404,'request is not recorded at this read; an earlier request may still be in flight')
        return self.public_action(value)

    def start(self,actor,body):
        wire.fields(body,('resource_id','plan_hash','precondition','valid_until','authorization_seconds','request_id','reason'))
        resource_id=wire.identifier(body['resource_id']); wire.fingerprint(body['plan_hash'])
        wire.fields(body['precondition'],('version','hash')); wire.integer(body['precondition']['version'],'precondition version'); wire.fingerprint(body['precondition']['hash'])
        wire.integer(body['valid_until'],'plan validity',minimum=0); wire.integer(body['authorization_seconds'],'authorization window',maximum=wire.MAX_AUTH_SECONDS)
        request_id=wire.text(body['request_id'],'request ID',128); reason=wire.text(body['reason'],'operator reason')
        canonical={'operator':wire.label(actor,'operator'),'request':body}
        with self.c.lock:
            previous=self.d.lookup_request(actor,resource_id,request_id,canonical=canonical)
            if previous:return self.public_action(previous)
            contract=self.registry.resources.get(resource_id)
            if contract is None:raise ActionConflict('resource is no longer enrolled')
            mapping=contract.mapping; owner=self.c.owner_registry.owners[mapping['owner']]
            def validate(request):
                plan,context=self._plan_locked(contract,int(self.c.clock()),precondition=body['precondition'],valid_until=body['valid_until'])
                if not plan['eligible'] or plan['plan_hash']!=body['plan_hash']:raise ActionConflict('reviewed plan changed: '+', '.join(plan['refusals'] or ['plan_hash']))
            request={'operation':contract.operation,'owner':mapping['owner'],'resource':mapping['resource'],**command_binding(contract),
                     'precondition':body['precondition'],'authorization_seconds':body['authorization_seconds'],'reason':reason}
            value=self.d.persist_manual_intent(owner,actor,request,request_id,int(self.c.clock()),self.c.operations_generation,
                validator=validate,request_scope=['guarded_manual',resource_id],canonical_request=canonical,
                on_created=lambda command:self._reserve_safety(contract,command,int(self.c.clock())))
            return self.public_action(value)

    def _hold(self,uuid):
        found=row(self.s.db,'SELECT payload_json FROM delivery_recovery_holds WHERE resource_uuid=?',(uuid,))
        return json.loads(found['payload_json']) if found else {}

    def _reserve_safety(self,contract,command,now):
        uuid=command['resource']['uuid']
        if not self._hold(uuid):
            if self.s.db.execute('SELECT COUNT(*) FROM delivery_recovery_holds').fetchone()[0]>=4096:
                raise OperationsCapacityError('recovery safety capacity reached')
            self.d._charge(4096,admission=True)
            self.s.db.execute('INSERT INTO delivery_recovery_holds VALUES (?,?)',(uuid,operations.json_text({'active':False}).ljust(4096)))
        if contract.qualification['decision']=='manual_validation':
            if self.s.db.execute('SELECT COUNT(*) FROM delivery_validation_uses').fetchone()[0]>=4096:
                raise OperationsCapacityError('manual validation consumption capacity reached')
            payload=operations.json_text({'resource_id':contract.resource_id,'command_id':command['command_id'],
                'action_id':command['action_id'],'consumed_at':now})
            self.d._charge(len(payload.encode()),admission=True)
            self.s.db.execute('INSERT INTO delivery_validation_uses VALUES (?,?,?)',(uuid,contract.revision,payload))

    def _sync_pickup_hold(self,contract,command,value,now):
        uuid=command['resource']['uuid']; hold=self._hold(uuid)
        if not hold:return  # old foundation commands cannot execute
        if value.get('pickup_status')=='pickup_deadline_missed' and not hold.get('active'):
            hold={'active':True,'version':hold.get('version',0)+1,'resource':command['resource'],
                  'runner_uuid':contract.mapping['runner_uuid'],'qualification_revision':contract.revision,
                  'action_id':command['action_id'],'opened_at':now,'boundary':value['recovery_boundary_at'],
                  'reason':'eligible_pickup_unresolved','opening_pair':value['last_pair'],'absence_pair':None,
                  'eligibility_hash':wire.digest({k:contract.mapping[k] for k in ('labels','repositories')})}
        elif hold.get('active'):
            same=(all(hold['resource'][k]==contract.mapping['resource'][k] for k in ('uuid','generation'))
                  and hold['runner_uuid']==contract.mapping['runner_uuid']
                  and hold.get('eligibility_hash')==wire.digest({k:contract.mapping[k] for k in ('labels','repositories')}))
            fresh=value.get('current_evidence')=='fresh'
            pickup=value.get('pickup') or {}
            witness=(same and fresh and value.get('pickup_status')=='eligible_pickup_observed'
                     and pickup.get('runner_uuid')==hold['runner_uuid'] and pickup.get('started_at',0)>hold['boundary'])
            no_demand=same and fresh and value.get('pickup_status')=='no_ready_demand'
            pair=value.get('last_pair') or {}; previous=hold.get('absence_pair') or {}
            absent=(no_demand and pair.get('collector_generation')==previous.get('collector_generation')
                    and pair.get('owner_sequence',0)>previous.get('owner_sequence',0)
                    and pair.get('forge_version')!=previous.get('forge_version')
                    and 0<=now-hold.get('absence_at',0)<=FRESH_SECONDS)
            if witness or absent:
                hold.update(active=False,resolved_at=now,resolution='eligible_pickup_observed' if witness else 'demand_withdrawn',
                            resolution_pair=pair,pickup=pickup if witness else None)
            elif no_demand:
                if pair!=previous:hold.update(absence_pair=pair,absence_at=now)
            else:hold.update(absence_pair=None,absence_at=None)
        encoded=operations.json_text(hold)
        if len(encoded.encode())>4096:raise OperationsCapacityError('recovery hold evidence exceeds reserved slot')
        self.s.db.execute('UPDATE delivery_recovery_holds SET payload_json=? WHERE resource_uuid=?',(encoded.ljust(4096),uuid))

    def _reevaluate_hold(self,contract,now):
        # A protected hold outlives its originating action and qualification
        # revision. Current evidence can resolve it without retained history.
        hold=self._hold(contract.mapping['resource']['uuid'])
        if not hold.get('active'):return
        context=self._evidence_locked(contract,now); current=context['current']; service=context['service']; registration=context['registration']
        healthy=(not context['reasons'] and current is not None and current['resource']['state']=='running'
                 and not current['resource']['paused'] and service is not None and service.get('service_state')=='active'
                 and service.get('registration_matches') is True and service.get('capacity')==contract.mapping['capacity']
                 and registration is not None and registration.get('status') in ('idle','active'))
        value=dict(hold.get('monitor',{}).get('value',{}))
        value.update(current_evidence='unknown',pickup_status='unknown',last_checked_at=now,qualification_revision=contract.revision)
        if healthy:
            envelope=context['envelope']; pair={'owner_sequence':current['sequence'],
                'forge_version':envelope.source_versions['forge:runners']['source_version'],'collector_generation':envelope.collector_generation}
            value.update(current_evidence='fresh',last_pair=pair,pickup_status='awaiting_eligible_pickup')
            if not ready_jobs(envelope,contract.mapping,now):value['pickup_status']='no_ready_demand'
            for job in context['facts'].get('classified',{}).get('jobs',{}).get('running',[]):
                if (job.get('runner_uuid')==hold['runner_uuid'] and job.get('repo') in contract.mapping['repositories']
                        and job.get('runs_on') and set(job['runs_on'])<=set(contract.mapping['labels'])
                        and job.get('started_exact') is True and type(job.get('started')) is int and job['started']>hold['boundary']
                        and source_fresh(envelope,'forge:jobs:'+str(job.get('run_id')),now,complete=True)):
                    value.update(pickup_status='eligible_pickup_observed',pickup={'runner_uuid':job['runner_uuid'],
                        'task_id':job.get('task_id'),'run_id':job.get('run_id'),'started_at':job['started'],'observed_at':now});break
        self._sync_pickup_hold(contract,{'resource':hold['resource'],'action_id':hold['action_id']},value,now)
        self._save_monitor(hold['resource']['uuid'],hold['action_id'],value)

    def validate_command_locked(self,command):
        if command.get('origin')=='supervisor':
            supervisor=getattr(self.c,'supervisor',None)
            if supervisor is None:raise ActionConflict('automatic policy authority is unavailable')
            supervisor.validate_command_locked(command)
        contract=self.registry.resources.get(command.get('resource_id'))
        if contract is None or command.get('contract_hash')!=contract.revision:raise ActionConflict('reviewed qualification revision changed')
        mapping=contract.mapping; now=int(self.c.clock())
        if wire.reviewed_binding(command)!=command_binding(contract) or command['operation']!=contract.operation or command['expires_at']<=now:
            raise ActionConflict('approved owner code or authorization changed')
        plan,context=self._plan_locked(contract,now,exclude_action=command['action_id'],precondition=command['precondition'])
        if not plan['eligible']:raise ActionConflict('guarded admission refused: '+', '.join(plan['refusals']))
        return contract.qualification['valid_until']

    def _terminal_proof(self,command):
        if 'owner_code_hash' not in command:return None
        receipt=row(self.s.db,"SELECT payload_json FROM delivery_receipts WHERE command_id=? AND state='owner_reported'",(command['command_id'],))
        if receipt is None:return None
        try:
            value=json.loads(receipt['payload_json'])['result']['owner_result']
            parsed=wire.owner_outcome(value,command,command['owner_code_hash'],wire.physical_member(command))
            return parsed if parsed['outcome']!='unknown' else None
        except (ValueError,KeyError,TypeError):return None

    def reconcile(self,action_id,actor,body):
        wire.fields(body,('expected_version','reason')); version=wire.integer(body['expected_version'],'action version'); reason=wire.text(body['reason'],'reconciliation reason')
        with self.c.lock,self.s._transaction():
            self.d._current_authority()
            if getattr(self.c,'operations_inflight',set()):raise ActionConflict('a legacy control request is in flight')
            c=row(self.s.db,'SELECT * FROM delivery_commands WHERE action_id=?',(wire.identifier(action_id),))
            action=self.s.journal._row(action_id)
            if c is None or action is None:raise APIError(404,'guarded action not found')
            if action['version']!=version:raise ActionConflict('action version changed')
            command=json.loads(c['envelope_json']); proof=self._terminal_proof(command)
            if proof:
                execution='completed' if proof['external_submission_started'] else 'not_executed'
            else:
                held=row(self.s.db,"SELECT payload_json FROM delivery_receipts WHERE command_id=? AND state='held'",(c['command_id'],))
                payload=json.loads(held['payload_json']) if held else {}
                if payload.get('result',{}).get('execution_started') is not False:
                    raise ActionConflict('owner execution is unknown; concrete terminal/non-execution proof is missing')
                execution='not_executed'
            owner=self.c.owner_registry.owners.get(c['principal'])
            if owner is None:raise ActionConflict('bound owner receipt reader is not enrolled')
            current=self.d._owner(owner)
            if current['received_at'] is None or not 0<=int(self.c.clock())-current['received_at']<=FRESH_SECONDS:
                raise ActionConflict('fresh bound-owner reconciliation evidence is required')
            self.d._terminal_locked(c,'reconciled_unverified',reason,execution,int(self.c.clock()))
            self.s.journal._event('guarded_reconciliation_requested',self.s.journal._row(action_id),int(self.c.clock()),
                                  actor=actor,payload={'execution':execution,'reason':reason})
            return {'ok':True,'action_id':action_id,'state':'awaiting_owner_terminal_ack','execution':execution,'verification':'unverified'}

    def guard_legacy(self,action,agent,now):
        principals=[v.binding.principal for v in self.c.owner_registry.owners.values() if v.binding.agent_id==agent]
        if not principals:return
        with self.s._transaction():
            try:self.d._current_authority()
            except ActionConflict:raise PermissionError('guarded authority is unavailable') from None
            for principal in principals:
                pending=self.s.db.execute("SELECT 1 FROM delivery_commands c JOIN ops_actions a USING(action_id) WHERE c.principal=? AND a.protection='potentially_active' LIMIT 1",(principal,)).fetchone()
                if pending and action in ('start_vm','resume'):raise PermissionError('host has unresolved guarded work; legacy start/resume is excluded')
                if pending and action=='drain':self.d._hold_owner(principal,now,'manual_drain_requested')

    def tick(self):
        try:
            with self.c.lock,self.s._transaction():
                if self.d.lease is None:return
                self.d._current_authority()
                now=int(self.c.clock())
                active=self.s.db.execute("SELECT c.* FROM delivery_commands c JOIN ops_actions a USING(action_id) WHERE a.protection='potentially_active' AND c.state NOT IN ('terminal_pending_ack','released')").fetchall()
                columns=[d[0] for d in self.s.db.execute('SELECT * FROM delivery_commands LIMIT 0').description]
                for values in active:
                    c=dict(zip(columns,values)); command=json.loads(c['envelope_json']); action=self.s.journal._row(c['action_id'])
                    if c['claimed_at'] is None and c['expires_at']<=now:
                        self.d._terminal_locked(c,'expired_unclaimed','authorization expired before claim','not_executed',now)
                    elif c['claimed_at'] is not None and now-c['claimed_at']>195 and c['state'] in ('claimed','executing'):
                        self.s.journal._transition(action,'held','guarded_owner_outcome_timeout',now,detail={'reason':'owner_outcome_missing'},source_kind='collector')
                        self.s.db.execute("UPDATE delivery_commands SET state='held' WHERE command_id=?",(c['command_id'],))
                    elif action['state']=='owner_reported':
                        proof=self._terminal_proof(command)
                        if proof:self.d._terminal_locked(c,'owner_reported',proof['outcome'],'completed' if proof['external_submission_started'] else 'not_executed',now)
            for contract in self.registry.resources.values():
                with self.c.lock,self.s._transaction():
                    c=row(self.s.db,'SELECT * FROM delivery_commands WHERE resource_uuid=? ORDER BY created_at DESC,command_id DESC LIMIT 1',(contract.mapping['resource']['uuid'],))
                    if c and ('contract_hash' in json.loads(c['envelope_json'])):self._verify_locked(contract,c,now)
                    if not c or json.loads(c['envelope_json']).get('contract_hash')!=contract.revision:self._reevaluate_hold(contract,now)
            self.error=None
        except Exception as error:
            self.error=type(error).__name__

    def _verify_locked(self,contract,c,now):
        command=json.loads(c['envelope_json'])
        if command.get('contract_hash')!=contract.revision:return
        action=self.s.journal._row(c['action_id']); presented=json.loads(action['verification_json'])
        monitor=self._hold(command['resource']['uuid']).get('monitor',{})
        previous=monitor['value'] if monitor.get('action_id')==command['action_id'] else presented
        value=dict(previous); value.setdefault('level','unverified'); value['qualification_revision']=contract.revision
        context=self._evidence_locked(contract,now); current=context['current']; service=context['service']; registration=context['registration']
        healthy=(not context['reasons'] and current is not None and current['resource']['state']=='running'
                 and not current['resource']['paused'] and service is not None and service.get('service_state')=='active'
                 and service.get('registration_matches') is True and service.get('capacity')==contract.mapping['capacity']
                 and registration is not None and registration.get('status') in ('idle','active'))
        if not healthy:
            value.update(consecutive=0,last_pair=None,current_evidence='unknown' if context['reasons'] else 'not_available',
                         current_refusals=context['reasons'][:16],last_checked_at=now,demand_since=None)
        else:
            source=context['envelope'].source_versions['forge:runners']
            pair={'owner_sequence':current['sequence'],'forge_version':source['source_version'],
                  'collector_generation':context['envelope'].collector_generation}
            last=previous.get('last_pair') or {}
            advancing=(pair['collector_generation']==last.get('collector_generation') and
                       pair['owner_sequence']>last.get('owner_sequence',0) and pair['forge_version']!=last.get('forge_version'))
            first=not last or pair['collector_generation']!=last.get('collector_generation') or now-previous.get('last_checked_at',0)>FRESH_SECONDS
            if first or advancing:
                consecutive=1 if first else min(2,previous.get('consecutive',0)+1)
                value.update(last_pair=pair,consecutive=consecutive,last_checked_at=now,current_refusals=[],
                             current_evidence='fresh' if consecutive>=2 else 'awaiting_second_observation')
                if first:value['demand_since']=None
                if consecutive>=2:
                    proof=self._terminal_proof(command)
                    value.setdefault('service_observed_at',now)
                    if value['level']=='unverified':value['level']='service_restored'
                    value['cause']='owner_start_observed' if proof and proof['outcome']=='started' else 'independent_observation'
                    # This is a lower-bound recovery admission, not the exact
                    # instant service became available. Pickup must be genuinely
                    # after that stopped-resource admission and exact UUID-bound.
                    boundary=c['claimed_at'] if c['claimed_at'] is not None else c['created_at']
                    value.setdefault('recovery_boundary_at',boundary)
                    demand=ready_jobs(context['envelope'],contract.mapping,now)
                    value['ready_demand']=len(demand)
                    if demand:
                        if previous.get('last_checked_at') is None or now-previous['last_checked_at']>FRESH_SECONDS:
                            value['demand_since']=now
                        else:value['demand_since']=previous.get('demand_since') or now
                    else:value['demand_since']=None
                    pickup=None
                    for job in context['facts'].get('classified',{}).get('jobs',{}).get('running',[]):
                        if (job.get('runner_uuid')==contract.mapping['runner_uuid'] and job.get('repo') in contract.mapping['repositories']
                                and job.get('runs_on') and set(job['runs_on'])<=set(contract.mapping['labels'])
                                and job.get('started_exact') is True and type(job.get('started')) is int and job['started']>boundary
                                and source_fresh(context['envelope'],'forge:jobs:'+str(job.get('run_id')),now,complete=True)):
                            pickup=job; break
                    if pickup:
                        value.update(level='pickup_verified',pickup={'task_id':pickup.get('task_id'),'run_id':pickup.get('run_id'),
                            'repo':pickup['repo'],'runner_uuid':pickup['runner_uuid'],'started_at':pickup['started'],'observed_at':now},
                            pickup_status='eligible_pickup_observed')
                    elif value['level']!='pickup_verified':
                        value['pickup_status']='no_ready_demand' if not demand else 'awaiting_eligible_pickup'
                        if demand and now-value['demand_since']>=120:value['pickup_status']='pickup_deadline_missed'
        self._sync_pickup_hold(contract,command,value,now)
        self._save_monitor(command['resource']['uuid'],command['action_id'],value)
        if value==presented:return
        # Safety state above has preallocated storage; optional views/events use
        # ordinary capacity and cannot borrow the receipt/terminal reserve.
        self.s.db.execute('SAVEPOINT optional_verification')
        try:
            self._persist_verification(action,presented,value,now)
            self.s.db.execute('RELEASE optional_verification'); self.verification_error=None
        except OperationsCapacityError as error:
            self.s.db.execute('ROLLBACK TO optional_verification'); self.s.db.execute('RELEASE optional_verification')
            self.verification_error=type(error).__name__

    def _save_monitor(self,uuid,action_id,value):
        hold=self._hold(uuid)
        if not hold:return
        hold['monitor']={'action_id':action_id,'value':value}
        encoded=operations.json_text(hold)
        if len(encoded.encode())>4096:raise OperationsCapacityError('recovery monitor exceeds reserved slot')
        self.s.db.execute('UPDATE delivery_recovery_holds SET payload_json=? WHERE resource_uuid=?',(encoded.ljust(4096),uuid))

    def _persist_verification(self,action,previous,value,now):
        encoded=operations.json_text(value)
        semantic=any(value.get(k)!=previous.get(k) for k in ('level','current_evidence','pickup_status'))
        self.s.db.execute('UPDATE ops_actions SET verification_json=?,version=version+?,updated_at=? WHERE action_id=?',
                          (encoded,1 if semantic else 0,now if semantic else action['updated_at'],action['action_id']))
        self.s.journal._account(len(encoded.encode())-len(action['verification_json'].encode()),action['action_id'],admission=True)
        if semantic:self.s.journal._event('guarded_postcondition_observed',self.s.journal._row(action['action_id']),now,source_kind='collector',mandatory=False,
            payload={k:value.get(k) for k in ('level','current_evidence','pickup_status','cause','service_observed_at')})
