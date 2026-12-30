"""Reviewed private resource bindings; declarations/capabilities grant no authority.

The enrollment configuration pins an owned review receipt by content hash.
That trusted operator receipt distinguishes one non-production manual validation
from completed live qualification. This module never creates either receipt.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import action_protocol as wire


class QualificationError(ValueError):
    pass


def private_bytes(path,maximum=32768):
    fd = os.open(os.path.expandvars(path),os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise QualificationError('qualification evidence must be a private owned regular file')
        data = source.read(maximum+1)
    if len(data)>maximum:raise QualificationError('qualification evidence exceeds byte bound')
    return data


def string_list(value,name,maximum=64):
    wire.require(type(value) is list and 0 < len(value) <= maximum,'invalid '+name)
    result = sorted(wire.text(item,name,128) for item in value)
    wire.require(len(set(result))==len(result),'duplicate '+name)
    return result


def evidence_ref(value):
    wire.fields(value,('id','sha256'))
    return {'id':wire.identifier(value['id']),'sha256':wire.fingerprint(value['sha256'])}


def command_binding(contract):
    mapping = contract.mapping
    result = {'resource_id': contract.resource_id, 'contract_hash': contract.revision,
              'owner_code_hash': mapping['watchdog_sha256']}
    if 'service_runtime' in mapping:
        result.update(physical_host_id=mapping['physical_host_id'], runtime_kind=mapping['service_runtime']['kind'])
    else:
        result['incus_member'] = mapping['incus_member']
    return result


def service_matches(mapping, service):
    if service is None or service.get('runner_uuid') != mapping['runner_uuid']: return False
    if 'service_runtime' in mapping:
        return (service.get('operation') == mapping['operation']
                and service.get('runtime_kind') == mapping['service_runtime']['kind'])
    return service.get('service_unit') == mapping['service_unit']


def resource_matches(mapping, observed):
    if observed is None: return False
    if any(observed.get(k) != mapping['resource'][k] for k in ('uuid', 'generation', 'name')): return False
    if 'service_runtime' in mapping:
        return (observed.get('operation') == mapping['operation']
                and observed.get('runtime_kind') == mapping['service_runtime']['kind'])
    return 'operation' not in observed and 'runtime_kind' not in observed


@dataclass(frozen=True)
class ResourceContract:
    mapping_json: str
    mapping_hash: str
    qualification_json: str
    qualification_hash: str

    @property
    def mapping(self):return json.loads(self.mapping_json)

    @property
    def qualification(self):return json.loads(self.qualification_json)

    @property
    def resource_id(self):return self.mapping['resource_id']

    @property
    def operation(self):return self.mapping.get('operation', 'start_vm')

    @property
    def revision(self):return wire.digest({'mapping':self.mapping_hash,'qualification':self.qualification_hash})

    def eligible(self,now,*,automatic=False):
        value = self.qualification
        if not value['reviewed_at'] <= now < value['valid_until']:return False
        return value['decision']=='qualified' if automatic else value['decision'] in ('manual_validation','qualified')


class RecoveryRegistry:
    def __init__(self,entries,owners,*,loader=private_bytes):
        wire.require(type(entries) is list and len(entries)<=wire.MAX_RESOURCES,'invalid recovery resource registry')
        self.resources = {}; bound = set(); registrations = set()
        for value in entries:
            native = 'service_runtime' in value
            target_fields = ('operation','service_runtime','physical_host_id') if native else ('service_unit','incus_member')
            wire.fields(value,('resource_id','owner','resource','runner_uuid','registration_file','runner_config_file','capacity','scope','labels',
                               'repositories','watchdog_sha256','qualification_file','qualification_sha256') + target_fields)
            principal = wire.label(value['owner'],'owner principal')
            owner = owners.owners.get(principal)
            wire.require(owner is not None,'recovery resource owner is not enrolled')
            resource = wire.resource(value['resource'])
            wire.require(owner.binding.permits(resource),'recovery resource is not in enrolled owner allowlist')
            if not native:
                wire.require(type(value['service_unit']) is str and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@-]{0,199}\.service',value['service_unit']) is not None,'invalid pinned runner service')
            registration_file=wire.text(value['registration_file'],'guest registration path',512)
            wire.require(registration_file.startswith('/') and '..' not in Path(registration_file).parts,'invalid guest registration path')
            runner_config_file=wire.text(value['runner_config_file'],'guest runner configuration path',512)
            wire.require(runner_config_file.startswith('/') and '..' not in Path(runner_config_file).parts,'invalid guest runner configuration path')
            capacity=wire.integer(value['capacity'],'qualified service capacity',maximum=128)
            wire.fields(value['scope'],('kind','value'))
            wire.require(value['scope']['kind'] in ('org','repo'),'invalid registration scope')
            scope = {'kind':value['scope']['kind'],'value':wire.text(value['scope']['value'],'registration scope',128)}
            repositories = string_list(value['repositories'],'repository')
            wire.require(all(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',r) for r in repositories),'invalid repository scope')
            wire.require(repositories == [scope['value']] if scope['kind']=='repo' else all(r.split('/')[0]==scope['value'] for r in repositories),'repository differs from registration scope')
            mapping = {'resource_id':wire.identifier(value['resource_id']),'owner':principal,'owner_binding':owner.binding.wire(),
                       'resource':resource,'runner_uuid':wire.instance_uuid(value['runner_uuid']),
                       'registration_file':registration_file,'runner_config_file':runner_config_file,'capacity':capacity,'scope':scope,'labels':string_list(value['labels'],'runner label'),
                       'repositories':repositories,'watchdog_sha256':wire.fingerprint(value['watchdog_sha256']),
                       'owner_contract_version':3 if native else 2,'mutator_contract_version':1}
            if native:
                physical = wire.label(value['physical_host_id'], 'physical host ID')
                wire.require(physical == owner.binding.host_id, 'native physical host differs from authenticated owner')
                mapping.update(operation=value['operation'], physical_host_id=physical,
                               service_runtime=wire.service_runtime(value['service_runtime'], value['operation']))
            else:
                mapping.update(service_unit=value['service_unit'], incus_member=wire.label(value['incus_member'], 'physical Incus member'))
            mapping_hash = wire.digest(mapping)
            expected = wire.fingerprint(value['qualification_sha256'])
            data = loader(wire.text(value['qualification_file'],'qualification evidence path',4096))
            if hashlib.sha256(data).hexdigest()!=expected:raise QualificationError('qualification evidence hash differs from enrollment')
            proof = wire.decoded(data,32768)
            wire.fields(proof,('schema_version','mapping_hash','decision','non_production','reviewed_by','reviewed_at',
                               'valid_until','deployment_evidence','live_evidence'))
            wire.require(type(proof['schema_version']) is int and proof['schema_version']==1 and proof['mapping_hash']==mapping_hash,'qualification evidence mapping/schema mismatch')
            wire.require(proof['decision'] in ('manual_validation','qualified') and type(proof['non_production']) is bool,'invalid qualification decision')
            wire.label(proof['reviewed_by'],'qualification reviewer')
            start = wire.integer(proof['reviewed_at'],'review time',minimum=0)
            end = wire.integer(proof['valid_until'],'qualification expiry',minimum=0)
            wire.require(end>start,'invalid qualification validity')
            evidence_ref(proof['deployment_evidence'])
            if proof['decision']=='manual_validation':
                wire.require(proof['non_production'] and proof['live_evidence'] is None,'manual validation requires an explicit non-production resource')
            else:evidence_ref(proof['live_evidence'])
            contract = ResourceContract(wire.encoded(mapping),mapping_hash,wire.encoded(proof),expected)
            wire.require(contract.resource_id not in self.resources and resource['uuid'] not in bound and mapping['runner_uuid'] not in registrations,'duplicate recovery resource or registration')
            self.resources[contract.resource_id]=contract; bound.add(resource['uuid']); registrations.add(mapping['runner_uuid'])
