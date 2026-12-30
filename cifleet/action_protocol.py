"""Strict v2 owner/command wire contract, shared with Python 3.9 host agents.

Parsing grants no execution authority. Owner identity comes from a separately
configured credential binding; no legacy name, shared bearer or capability claim
can supply it. Only qualified existing-workload start operations are representable.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import json
import re
import uuid

VERSION = 2
MAX_OWNERS = 128
MAX_RESOURCES = 128
MAX_RECEIPTS = 32
MAX_REPORT_BYTES = 128 * 1024
MAX_COMMAND_BYTES = 16 * 1024
MAX_RECEIPT_BYTES = 8 * 1024
MAX_AUTH_SECONDS = 60
MAX_COUNTER = 2 ** 63 - 1
ID = re.compile(r"[0-9a-f]{32}")
HASH = re.compile(r"[0-9a-f]{64}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
SECRET = re.compile(r"(?i)(authorization\s*:|bearer\s+|(?:token|password|secret|api[-_]key)\s*[=:]|BEGIN .*PRIVATE KEY)")


class ProtocolError(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise ProtocolError(message)


def fields(value, required, optional=()):
    require(type(value) is dict and set(required) <= value.keys() <= set(required) | set(optional), "invalid protocol fields")
    return value


def integer(value, name, minimum=1, maximum=MAX_COUNTER):
    require(type(value) is int and minimum <= value <= maximum, "invalid " + name)
    return value


def text(value, name, maximum=512):
    require(type(value) is str, 'invalid ' + name)
    try:
        size = len(value.encode('utf-8'))
    except UnicodeError:
        raise ProtocolError('invalid ' + name) from None
    require(bool(value.strip()) and size <= maximum
            and not any(ord(c) < 32 or ord(c) == 127 for c in value) and not SECRET.search(value), "invalid " + name)
    return value


def label(value, name):
    require(type(value) is str and LABEL.fullmatch(value) is not None, "invalid " + name)
    return value


def identifier(value, name="ID"):
    require(type(value) is str and ID.fullmatch(value) is not None, "invalid " + name)
    return value


def fingerprint(value, name="hash"):
    require(type(value) is str and HASH.fullmatch(value) is not None, "invalid " + name)
    return value


def instance_uuid(value):
    require(type(value) is str, "invalid instance UUID")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise ProtocolError("invalid instance UUID") from None
    require(str(parsed) == value and parsed.int != 0, "instance UUID must be canonical and nonzero")
    return value


def encoded(value, maximum=MAX_REPORT_BYTES):
    try:
        result = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ProtocolError("invalid protocol JSON") from None
    try:
        size = len(result.encode('utf-8'))
    except UnicodeError:
        raise ProtocolError('invalid protocol Unicode') from None
    require(size <= maximum, "protocol byte bound exceeded")
    return result


def digest(value):
    return hashlib.sha256(encoded(value).encode('utf-8')).hexdigest()


def resource(value, *, named=True):
    fields(value, ('uuid', 'generation', 'name') if named else ('uuid', 'generation'))
    result = {'uuid': instance_uuid(value['uuid']), 'generation': instance_uuid(value['generation'])}
    if named:
        name = value['name']
        require(type(name) is str and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,62}', name) is not None, 'invalid local VM name')
        result['name'] = name
    return result


def runtime_operation(operation, kind):
    require((operation, kind) in (('start_service', 'systemd'), ('start_service', 'launchd'),
                                  ('start_vm', 'lima')), 'unsupported operation/runtime pair')
    return operation


def physical_member(value):
    return value['physical_host_id'] if 'physical_host_id' in value else value['incus_member']


def reviewed_binding(value):
    """Keep v2 bytes unchanged; v3 cannot mix or omit binding fields."""
    common = ('resource_id', 'contract_hash', 'owner_code_hash')
    native = 'physical_host_id' in value or 'runtime_kind' in value
    names = common + (('physical_host_id', 'runtime_kind') if native else ('incus_member',))
    if any(k in value for k in names):
        require(all(k in value for k in names), 'incomplete reviewed resource binding')
        require(not native or 'incus_member' not in value, 'mixed native owner bindings')
        result = {k: identifier(value[k]) if k == 'resource_id' else fingerprint(value[k]) for k in common}
        if native:
            runtime_operation(value['operation'], value['runtime_kind'])
            result.update(physical_host_id=label(value['physical_host_id'], 'physical host ID'), runtime_kind=value['runtime_kind'])
        else:
            require(value['operation'] == 'start_vm', 'service action requires native owner binding')
            result['incus_member'] = label(value['incus_member'], 'physical Incus member')
        return result
    require(value['operation'] == 'start_vm', 'service action requires reviewed binding')
    return {}


def service_runtime(value, operation):
    fields(value, ('kind', 'selector', 'identity_sha256', 'budget_sha256'))
    kind = value['kind']; runtime_operation(operation, kind); selector = value['selector']
    if kind == 'systemd':
        fields(selector, ('unit',))
        require(type(selector['unit']) is str and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@-]{0,199}\.service', selector['unit']) is not None,
                'invalid pinned systemd unit')
    elif kind == 'launchd':
        fields(selector, ('domain', 'label', 'plist'))
        require(type(selector['domain']) is str and re.fullmatch(r'(?:system|(?:user|gui)/[0-9]+)', selector['domain']) is not None,
                'invalid launchd domain')
        label(selector['label'], 'launchd label')
        require(type(selector['plist']) is str and selector['plist'].startswith('/') and '..' not in selector['plist'].split('/'),
                'invalid pinned plist')
    else:
        fields(selector, ('uid', 'home', 'instance'))
        integer(selector['uid'], 'Lima owner UID', minimum=0)
        require(type(selector['home']) is str and selector['home'].startswith('/') and '..' not in selector['home'].split('/'), 'invalid Lima home')
        label(selector['instance'], 'Lima instance')
    return {'kind': kind, 'selector': dict(selector), 'identity_sha256': fingerprint(value['identity_sha256']),
            'budget_sha256': fingerprint(value['budget_sha256'])}


@dataclass(frozen=True)
class OwnerBinding:
    principal: str
    agent_id: str
    host_id: str
    generation: int
    resources: tuple

    @classmethod
    def parse(cls, value):
        fields(value, ('principal', 'agent_id', 'host_id', 'generation', 'resources'))
        require(type(value['resources']) is list and 0 < len(value['resources']) <= MAX_RESOURCES, 'invalid owner resources')
        resources = [resource(r, named=False) for r in value['resources']]
        require(len({r['uuid'] for r in resources}) == len(resources), 'duplicate owner resource')
        return cls(label(value['principal'], 'owner principal'), label(value['agent_id'], 'agent ID'),
                   label(value['host_id'], 'physical host ID'), integer(value['generation'], 'owner generation'),
                   tuple(sorted((r['uuid'], r['generation']) for r in resources)))

    def wire(self):
        return {'principal': self.principal, 'agent_id': self.agent_id, 'host_id': self.host_id,
                'generation': self.generation, 'resources': [{'uuid': u, 'generation': g} for u, g in self.resources]}

    def permits(self, value):
        return (value['uuid'], value['generation']) in self.resources


@dataclass(frozen=True)
class AuthenticatedOwner:
    binding: OwnerBinding
    credential_fingerprint: str = field(repr=False)


class OwnerRegistry:
    def __init__(self, bindings=(), *, forbidden_tokens=()):
        require(type(bindings) in (tuple, list) and len(bindings) <= MAX_OWNERS, 'owner registry capacity exceeded')
        forbidden = {hashlib.sha256(t.encode()).hexdigest() for t in forbidden_tokens if t}
        self.owners = {}
        self._credentials = []
        agents, hosts, resources, credentials = set(), set(), set(), set()
        for value, token in bindings:
            binding = OwnerBinding.parse(value)
            require(type(token) is str and re.fullmatch(r'[A-Za-z0-9_-]{32,256}', token) is not None, 'invalid owner credential')
            hashed = hashlib.sha256(token.encode()).hexdigest()
            require(binding.principal not in self.owners and binding.agent_id not in agents and binding.host_id not in hosts,
                    'ambiguous owner binding')
            require(hashed not in forbidden and hashed not in credentials, 'owner credential must be unique and separate from legacy')
            require(not resources.intersection(u for u, g in binding.resources), 'resource has multiple owners')
            owner = AuthenticatedOwner(binding, hashed)
            self.owners[binding.principal] = owner
            self._credentials.append(owner)
            agents.add(binding.agent_id); hosts.add(binding.host_id)
            resources.update(u for u, g in binding.resources); credentials.add(hashed)

    @classmethod
    def from_config(cls, entries, loader, *, forbidden_tokens=()):
        require(type(entries) is list and len(entries) <= MAX_OWNERS, 'invalid owner configuration')
        bindings = []
        for entry in entries:
            fields(entry, ('principal', 'agent_id', 'host_id', 'generation', 'resources', 'token_file'))
            token_file = text(entry['token_file'], 'owner credential path', 4096)
            public = {k: entry[k] for k in ('principal', 'agent_id', 'host_id', 'generation', 'resources')}
            OwnerBinding.parse(public)
            bindings.append((public, loader(token_file)))
        return cls(bindings, forbidden_tokens=forbidden_tokens)

    def authenticate(self, token):
        if type(token) is not str or re.fullmatch(r'[A-Za-z0-9_-]{32,256}', token) is None:
            return None
        hashed = hashlib.sha256(token.encode()).hexdigest()
        found = None
        for owner in self._credentials:
            if hmac.compare_digest(hashed, owner.credential_fingerprint):
                found = owner
        return found


def intent(value):
    fields(value, ('operation', 'owner', 'resource', 'precondition', 'authorization_seconds', 'reason'), ('incident_id', 'resource_id', 'contract_hash', 'owner_code_hash', 'incus_member', 'physical_host_id', 'runtime_kind'))
    require(value['operation'] in ('start_vm', 'start_service'), 'unsupported guarded operation')
    fields(value['precondition'], ('version', 'hash'))
    incident = value.get('incident_id')
    if incident is not None:
        identifier(incident, 'incident ID')
    result = {'operation': value['operation'], 'owner': label(value['owner'], 'owner principal'),
              'resource': resource(value['resource']),
              'precondition': {'version': integer(value['precondition']['version'], 'precondition version'),
                               'hash': fingerprint(value['precondition']['hash'], 'precondition hash')},
              'authorization_seconds': integer(value['authorization_seconds'], 'authorization window', maximum=MAX_AUTH_SECONDS),
              'reason': text(value['reason'], 'reason'), 'incident_id': incident}
    binding = reviewed_binding(value)
    result.update(binding)
    encoded(result, MAX_COMMAND_BYTES)
    return result


def command(value):
    fields(value, ('protocol_version', 'action_id', 'command_id', 'request_hash', 'operator', 'origin', 'authority',
                   'owner', 'resource', 'resource_fence', 'precondition', 'operation', 'created_at', 'expires_at'), ('resource_id', 'contract_hash', 'owner_code_hash', 'incus_member', 'physical_host_id', 'runtime_kind', 'policy'))
    require(type(value['protocol_version']) is int and value['protocol_version'] == VERSION, 'unsupported action protocol')
    require(value['operation'] in ('start_vm', 'start_service') and value['origin'] in ('manual','supervisor'), 'unsupported command origin or operation')
    fields(value['authority'], ('id', 'epoch', 'session'))
    fields(value['owner'], ('principal', 'agent_id', 'host_id', 'generation'))
    fields(value['precondition'], ('version', 'hash'))
    created = integer(value['created_at'], 'created time', minimum=0)
    expires = integer(value['expires_at'], 'expiry time', minimum=0)
    require(0 < expires - created <= MAX_AUTH_SECONDS, 'invalid command authorization window')
    result = {'protocol_version': VERSION, 'action_id': identifier(value['action_id']), 'command_id': identifier(value['command_id']),
              'request_hash': fingerprint(value['request_hash']), 'operator': label(value['operator'], 'operator'), 'origin': value['origin'],
              'authority': {'id': identifier(value['authority']['id']), 'epoch': integer(value['authority']['epoch'], 'authority epoch'),
                            'session': identifier(value['authority']['session'])},
              'owner': {'principal': label(value['owner']['principal'], 'owner principal'), 'agent_id': label(value['owner']['agent_id'], 'agent ID'),
                        'host_id': label(value['owner']['host_id'], 'physical host ID'), 'generation': integer(value['owner']['generation'], 'owner generation')},
              'resource': resource(value['resource']), 'resource_fence': integer(value['resource_fence'], 'resource fence'),
              'precondition': {'version': integer(value['precondition']['version'], 'precondition version'),
                               'hash': fingerprint(value['precondition']['hash'], 'precondition hash')},
              'operation': value['operation'], 'created_at': created, 'expires_at': expires}
    binding = reviewed_binding(value)
    result.update(binding)
    if 'physical_host_id' in binding:
        require(binding['physical_host_id']==result['owner']['host_id'], 'command physical host differs from owner')
    if value['origin']=='supervisor':
        require(bool(binding),'automatic command requires reviewed binding')
        fields(value.get('policy'),('generation','hash','incident_id','episode'))
        result['policy']={'generation':integer(value['policy']['generation'],'policy generation'),
                          'hash':fingerprint(value['policy']['hash']),'incident_id':identifier(value['policy']['incident_id']),
                          'episode':integer(value['policy']['episode'],'incident episode')}
    else:require('policy' not in value,'manual command cannot carry policy authority')
    encoded(result, MAX_COMMAND_BYTES)
    return result


def no_secrets(value, depth=0):
    require(depth <= 16, 'receipt result nesting limit exceeded')
    if type(value) is dict:
        for key, child in value.items():
            require(type(key) is str and key.casefold() not in {'authorization', 'token', 'password', 'secret', 'credential', 'agent_token', 'owner_token'}, 'remove credentials from receipt')
            no_secrets(child, depth + 1)
    elif type(value) is list:
        for child in value:
            no_secrets(child, depth + 1)
    elif type(value) is str:
        require(not SECRET.search(value), 'remove credentials from receipt')


def receipt(value):
    fields(value, ('event_id', 'command_id', 'action_id', 'request_hash', 'authority', 'owner_generation',
                   'resource', 'resource_fence', 'state', 'result'))
    fields(value['authority'], ('id', 'epoch', 'session'))
    require(value['state'] in ('received', 'executing', 'owner_reported', 'held', 'rejected'), 'invalid owner receipt state')
    require(type(value['result']) is dict, 'invalid owner result')
    # The owner contract validates full result semantics before it can authorize
    # execution or verification. Receipt storage alone never grants either.
    no_secrets(value['result'])
    encoded(value['result'], MAX_RECEIPT_BYTES)
    result = {'event_id': identifier(value['event_id']), 'command_id': identifier(value['command_id']), 'action_id': identifier(value['action_id']),
              'request_hash': fingerprint(value['request_hash']), 'authority': {'id': identifier(value['authority']['id']),
              'epoch': integer(value['authority']['epoch'], 'authority epoch'), 'session': identifier(value['authority']['session'])},
              'owner_generation': integer(value['owner_generation'], 'owner generation'), 'resource': resource(value['resource']),
              'resource_fence': integer(value['resource_fence'], 'resource fence'), 'state': value['state'],
              'result': json.loads(encoded(value['result'], MAX_RECEIPT_BYTES))}
    encoded(result, MAX_RECEIPT_BYTES)
    return result


def owner_report(value, binding):
    fields(value, ('protocol_version', 'agent_id', 'host_id', 'role', 'owner_generation', 'boot_id', 'sequence',
                   'complete', 'resources', 'capabilities', 'receipts', 'ack_seen'), ('executor', 'disposition_seen'))
    require(type(value['protocol_version']) is int and value['protocol_version'] == VERSION, 'unsupported report protocol')
    require(value['agent_id'] == binding.agent_id and value['host_id'] == binding.host_id and value['role'] == 'host'
            and type(value['owner_generation']) is int and value['owner_generation'] == binding.generation, 'owner identity does not match authenticated binding')
    require(type(value['complete']) is bool and type(value['resources']) is list and len(value['resources']) <= MAX_RESOURCES, 'invalid owner coverage')
    require(type(value['receipts']) is list and len(value['receipts']) <= MAX_RECEIPTS, 'owner receipt capacity exceeded')
    capabilities = value['capabilities']
    require(type(capabilities) is list and len(capabilities) <= 16 and all(type(v) is str for v in capabilities) and len(set(capabilities)) == len(capabilities), 'invalid owner capabilities')
    capabilities = sorted(label(v, 'capability') for v in capabilities)
    resources = []
    for row in value['resources']:
        fields(row, ('uuid', 'generation', 'name', 'state', 'paused', 'intent_version'), ('operation', 'runtime_kind'))
        identity = resource({k: row[k] for k in ('uuid', 'generation', 'name')})
        require(binding.permits(identity), 'resource does not match authenticated owner allowlist')
        require(row['state'] in ('stopped', 'running', 'unknown') and type(row['paused']) is bool, 'invalid owner resource state')
        resources.append(dict(identity, state=row['state'], paused=row['paused'], intent_version=integer(row['intent_version'], 'intent version', minimum=0)))
        if 'operation' in row or 'runtime_kind' in row:
            require('operation' in row and 'runtime_kind' in row, 'incomplete typed resource observation')
            runtime_operation(row['operation'], row['runtime_kind'])
            resources[-1].update(operation=row['operation'], runtime_kind=row['runtime_kind'])
    require(len({r['uuid'] for r in resources}) == len(resources), 'duplicate owner resource observation')
    if value['complete']:
        require({r['uuid'] for r in resources} == {u for u, g in binding.resources}, 'complete owner report omits resources')
    receipts = [receipt(r) for r in value['receipts']]
    require(all(r['owner_generation'] == binding.generation and binding.permits(r['resource']) for r in receipts), 'receipt does not match authenticated owner')
    require(type(value['ack_seen']) is list and len(value['ack_seen']) <= MAX_RECEIPTS, 'invalid receipt acknowledgement confirmation')
    ack_seen = [identifier(v, 'acknowledged receipt ID') for v in value['ack_seen']]
    require(len(set(ack_seen)) == len(ack_seen), 'duplicate acknowledgement confirmation')
    require(not set(ack_seen).intersection(r['event_id'] for r in receipts), 'receipt and acknowledgement confirmation overlap')
    require(len({r['event_id'] for r in receipts}) == len(receipts), 'duplicate receipt event ID')
    result = {'protocol_version': VERSION, 'agent_id': binding.agent_id, 'host_id': binding.host_id, 'role': 'host',
              'owner_generation': binding.generation, 'boot_id': instance_uuid(value['boot_id']), 'sequence': integer(value['sequence'], 'report sequence'),
              'complete': value['complete'], 'resources': sorted(resources, key=lambda r: r['uuid']), 'capabilities': capabilities, 'receipts': receipts, 'ack_seen': ack_seen}
    if 'executor' in value:result['executor'] = executor_evidence(value['executor'],binding)
    if 'disposition_seen' in value:result['disposition_seen'] = disposition_confirmations(value['disposition_seen'])
    encoded(result, MAX_REPORT_BYTES)
    return result


def decoded(raw, maximum=MAX_REPORT_BYTES):
    require(type(raw) is bytes and len(raw) <= maximum, 'protocol byte bound exceeded')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, 'duplicate protocol key')
            result[key] = value
        return result
    def invalid_constant(value):
        raise ProtocolError('non-finite protocol number')
    try:
        result = json.loads(raw.decode('utf-8'), object_pairs_hook=unique, parse_constant=invalid_constant)
    except (UnicodeError, ValueError, RecursionError):
        raise ProtocolError('invalid protocol JSON') from None
    encoded(result, maximum)
    return result


def report_ack(value):
    fields(value, ('protocol_version', 'authority', 'owner_generation', 'accepted_sequence', 'duplicate',
                   'acknowledged_event_ids', 'acknowledged_ack_seen', 'resource_evidence_updated', 'resource_evidence_error', 'commands'), ('dispositions','acknowledged_dispositions'))
    require(type(value['protocol_version']) is int and value['protocol_version'] == VERSION, 'unsupported acknowledgement protocol')
    require(type(value['duplicate']) is bool and type(value['resource_evidence_updated']) is bool
            and not (value['duplicate'] and value['resource_evidence_updated']), 'inconsistent report acknowledgement')
    require(value['resource_evidence_error'] in (None, 'storage_pressure'), 'invalid resource evidence error')
    require(not value['resource_evidence_updated'] or value['resource_evidence_error'] is None, 'inconsistent resource evidence error')
    require(value['duplicate'] or value['resource_evidence_updated'] or value['resource_evidence_error'] == 'storage_pressure', 'missing resource evidence error')
    fields(value['authority'], ('id', 'epoch', 'session'))
    ids = {}
    for name in ('acknowledged_event_ids', 'acknowledged_ack_seen'):
        require(type(value[name]) is list and len(value[name]) <= MAX_RECEIPTS, 'invalid receipt acknowledgement')
        ids[name] = [identifier(v, 'acknowledged event ID') for v in value[name]]
        require(len(set(ids[name])) == len(ids[name]), 'duplicate receipt acknowledgement')
    require(type(value['commands']) is list and len(value['commands']) <= 4, 'command offer bound exceeded')
    result = {'protocol_version': VERSION, 'authority': {'id':identifier(value['authority']['id']),
              'epoch':integer(value['authority']['epoch'], 'authority epoch'), 'session':identifier(value['authority']['session'])},
              'owner_generation':integer(value['owner_generation'], 'owner generation'),
              'accepted_sequence':integer(value['accepted_sequence'], 'report sequence'),
              'duplicate':value['duplicate'], 'resource_evidence_updated':value['resource_evidence_updated'],
              'resource_evidence_error':value['resource_evidence_error'],
              'commands':[command(c) for c in value['commands']]}
    result.update(ids)
    if 'dispositions' in value:
        require(type(value['dispositions']) is list and len(value['dispositions']) <= MAX_RECEIPTS, 'invalid terminal dispositions')
        result['dispositions'] = [terminal_disposition(v) for v in value['dispositions']]
        require(len({v['disposition_id'] for v in result['dispositions']}) == len(result['dispositions']), 'duplicate terminal disposition')
        require(not {v['command_id'] for v in result['dispositions']}.intersection(v['command_id'] for v in result['commands']), 'contradictory offer and disposition')
    if 'acknowledged_dispositions' in value:result['acknowledged_dispositions'] = disposition_confirmations(value['acknowledged_dispositions'])
    encoded(result, MAX_REPORT_BYTES)
    return result


def authority(value):
    fields(value,('id','epoch','session'))
    return {'id':identifier(value['id']),'epoch':integer(value['epoch'],'authority epoch'),'session':identifier(value['session'])}


def disposition_confirmations(value):
    require(type(value) is list and len(value)<=MAX_RECEIPTS,'invalid disposition confirmations')
    result=[]
    for item in value:
        fields(item,('disposition_id','command_id','version'))
        result.append({'disposition_id':identifier(item['disposition_id']),'command_id':identifier(item['command_id']),
                       'version':integer(item['version'],'disposition version')})
    require(len({v['disposition_id'] for v in result})==len(result),'duplicate disposition confirmation')
    return result


def terminal_disposition(value):
    fields(value,('disposition_id','command_id','command_hash','action_id','owner_generation','resource_fence',
                  'version','resource','execution','verification','cause','reason'))
    require(value['execution'] in ('not_executed','completed'),'uncertain execution cannot be released')
    require(value['verification'] in ('unverified','service_restored','pickup_verified'),'invalid verification level')
    require(value['cause'] in ('owner_completed','independent_observation','unverified'),'invalid recovery cause')
    result={key:identifier(value[key]) for key in ('disposition_id','command_id','action_id')}
    result.update(command_hash=fingerprint(value['command_hash']),owner_generation=integer(value['owner_generation'],'owner generation'),
                  resource_fence=integer(value['resource_fence'],'resource fence'),version=integer(value['version'],'disposition version'),
                  resource=resource(value['resource']),execution=value['execution'],verification=value['verification'],
                  cause=value['cause'],reason=text(value['reason'],'terminal disposition reason'))
    encoded(result,MAX_RECEIPT_BYTES)
    return result


def executor_evidence(value,binding):
    if type(value) is dict and value.get('owner_contract_version') == 3:
        return native_executor_evidence(value,binding)
    fields(value,('watchdog_sha256','owner_contract_version','identity_admission','durable_inflight','code_hash_guard','services'))
    require(type(value['owner_contract_version']) is int and value['owner_contract_version']==2
            and type(value['identity_admission']) is int and value['identity_admission']==1
            and value['durable_inflight'] is True and value['code_hash_guard'] is True,'unsupported installed owner contract')
    require(type(value['services']) is list and len(value['services'])<=MAX_RESOURCES,'invalid owner service evidence')
    services=[]
    for row in value['services']:
        fields(row,('resource_id','contract_hash','resource_uuid','service_unit','runner_uuid','service_state',
                    'registration_matches','capacity','backoff_until','owner_record'))
        require(any(u==row['resource_uuid'] for u,g in binding.resources),'service evidence is not bound to owner')
        require(row['service_state'] in ('active','inactive','unknown','not_running') and type(row['registration_matches']) is bool,'invalid service observation')
        require(row['owner_record'] is None or type(row['owner_record']) is dict,'invalid owner execution record')
        if row['owner_record'] is not None:
            no_secrets(row['owner_record']); encoded(row['owner_record'],MAX_RECEIPT_BYTES)
        services.append({'resource_id':identifier(row['resource_id']),'contract_hash':fingerprint(row['contract_hash']),
                         'resource_uuid':instance_uuid(row['resource_uuid']),'service_unit':text(row['service_unit'],'service unit',256),
                         'runner_uuid':instance_uuid(row['runner_uuid']),'service_state':row['service_state'],
                         'registration_matches':row['registration_matches'],
                         'capacity':None if row['capacity'] is None else integer(row['capacity'],'observed service capacity',maximum=128),
                         'backoff_until':integer(row['backoff_until'],'owner backoff',minimum=0),
                         'owner_record':json.loads(encoded(row['owner_record'],MAX_RECEIPT_BYTES))})
    require(len({v['resource_id'] for v in services})==len(services) and len({v['resource_uuid'] for v in services})==len(services),'duplicate owner service observation')
    result=dict(value,watchdog_sha256=fingerprint(value['watchdog_sha256']),services=services)
    encoded(result,MAX_REPORT_BYTES)
    return result


def native_executor_evidence(value, binding):
    fields(value, ('watchdog_sha256', 'owner_contract_version', 'identity_admission', 'durable_inflight', 'code_hash_guard', 'services'))
    require(type(value['owner_contract_version']) is int and value['owner_contract_version'] == 3
            and type(value['identity_admission']) is int and value['identity_admission'] == 1
            and value['durable_inflight'] is True and value['code_hash_guard'] is True, 'unsupported native owner contract')
    require(type(value['services']) is list and len(value['services']) <= MAX_RESOURCES, 'invalid native service evidence')
    services = []
    for row in value['services']:
        fields(row, ('resource_id', 'contract_hash', 'resource_uuid', 'runner_uuid', 'service_state',
                     'registration_matches', 'capacity', 'backoff_until', 'owner_record', 'operation', 'runtime_kind'))
        runtime_operation(row['operation'], row['runtime_kind'])
        require(any(u == row['resource_uuid'] for u, g in binding.resources), 'native service is not bound to owner')
        require(row['service_state'] in ('active', 'inactive', 'unknown', 'not_running') and type(row['registration_matches']) is bool,
                'invalid native service observation')
        require(row['owner_record'] is None or type(row['owner_record']) is dict, 'invalid native execution record')
        if row['owner_record'] is not None:
            no_secrets(row['owner_record']); encoded(row['owner_record'], MAX_RECEIPT_BYTES)
        services.append(dict(row, resource_id=identifier(row['resource_id']), contract_hash=fingerprint(row['contract_hash']),
                             resource_uuid=instance_uuid(row['resource_uuid']), runner_uuid=instance_uuid(row['runner_uuid']),
                             capacity=None if row['capacity'] is None else integer(row['capacity'], 'service capacity', maximum=128),
                             backoff_until=integer(row['backoff_until'], 'native backoff', minimum=0)))
    require(len({v['resource_id'] for v in services}) == len(services) and len({v['resource_uuid'] for v in services}) == len(services),
            'duplicate native service observation')
    result = dict(value, watchdog_sha256=fingerprint(value['watchdog_sha256']), services=services)
    encoded(result, MAX_REPORT_BYTES)
    return result


def native_owner_outcome(value, command, expected_hash, expected_member):
    fields(value, ('host', 'owner_contract', 'operation', 'outcome', 'resource', 'observed_resource', 'command_id',
                   'command_hash', 'owner_code_hash', 'external_submission_started', 'detail', 'physical_host_id', 'runtime_kind'))
    runtime_operation(value['operation'], value['runtime_kind'])
    require(value['host'] == value['physical_host_id'] == expected_member == command['physical_host_id']
            and type(value['owner_contract']) is int and value['owner_contract'] == 3
            and value['operation'] == command['operation'] and value['runtime_kind'] == command['runtime_kind'],
            'native outcome host or actuator differs from command')
    require(value['command_id'] == command['command_id'] and value['command_hash'] == digest(command)
            and value['owner_code_hash'] == expected_hash, 'native outcome differs from immutable command')
    target = resource(value['resource']); observed = None if value['observed_resource'] is None else resource(value['observed_resource'])
    require(target == command['resource'], 'native outcome resource differs from command')
    outcome = value['outcome']; submitted = value['external_submission_started']
    require(outcome in ('started', 'already_running', 'deferred', 'rejected', 'unknown') and type(submitted) is bool, 'invalid native outcome')
    fields(value['detail'], ('recovered', 'errors', 'deferred'))
    for items in value['detail'].values():
        require(type(items) is list and len(items) <= 8, 'invalid native outcome details')
        for item in items: text(item, 'native detail', 300)
    if outcome in ('started', 'already_running'):
        require(observed == target and not value['detail']['errors'] and submitted == (outcome == 'started'), 'native success contradicts identity/effect')
    if outcome in ('already_running', 'deferred', 'rejected'):
        require(not submitted and not value['detail']['recovered'], 'native non-execution contains an effect')
    if outcome == 'deferred': require(bool(value['detail']['deferred']) and not value['detail']['errors'], 'missing native defer reason')
    if outcome == 'rejected': require(bool(value['detail']['errors']), 'missing native rejection reason')
    no_secrets(value)
    return json.loads(encoded(value, MAX_RECEIPT_BYTES))


def claim_request(value):
    fields(value,('protocol_version','request_id','command_id','command_hash','authority','owner_generation',
                  'boot_id','sequence','resource_fence','precondition'))
    require(type(value['protocol_version']) is int and value['protocol_version']==VERSION,'unsupported claim protocol')
    fields(value['precondition'],('version','hash'))
    return {'protocol_version':VERSION,'request_id':identifier(value['request_id']),'command_id':identifier(value['command_id']),
            'command_hash':fingerprint(value['command_hash']),'authority':authority(value['authority']),
            'owner_generation':integer(value['owner_generation'],'owner generation'),'boot_id':instance_uuid(value['boot_id']),
            'sequence':integer(value['sequence'],'owner sequence'),'resource_fence':integer(value['resource_fence'],'resource fence'),
            'precondition':{'version':integer(value['precondition']['version'],'precondition version'),
                            'hash':fingerprint(value['precondition']['hash'])}}


def claim_grant(value):
    fields(value,('protocol_version','command_id','command_hash','claim_id','authority','owner_generation','resource_fence',
                  'granted_at','expires_at','remaining_milliseconds'))
    require(type(value['protocol_version']) is int and value['protocol_version']==VERSION,'unsupported claim protocol')
    start=integer(value['granted_at'],'claim time',minimum=0); end=integer(value['expires_at'],'claim expiry',minimum=0)
    require(0<end-start<=5,'invalid live claim window')
    return {'protocol_version':VERSION,'command_id':identifier(value['command_id']),'command_hash':fingerprint(value['command_hash']),
            'claim_id':identifier(value['claim_id']),'authority':authority(value['authority']),
            'owner_generation':integer(value['owner_generation'],'owner generation'),'resource_fence':integer(value['resource_fence'],'resource fence'),
            'granted_at':start,'expires_at':end,'remaining_milliseconds':integer(value['remaining_milliseconds'],'remaining claim window',minimum=0,maximum=5000)}


def owner_outcome(value,command,expected_hash,expected_member):
    """Normalize the same terminal proof at host and collector boundaries."""
    if 'physical_host_id' in command:
        return native_owner_outcome(value,command,expected_hash,expected_member)
    fields(value,('host','owner_contract','operation','outcome','resource','observed_resource','command_id',
                  'command_hash','owner_code_hash','external_submission_started','detail'))
    require(value['host']==expected_member and type(value['owner_contract']) is int and value['owner_contract']==2
            and value['operation']=='start_vm','owner result host or contract differs from qualification')
    require(value['command_id']==command['command_id'] and value['command_hash']==digest(command)
            and value['owner_code_hash']==expected_hash,'owner result differs from immutable command')
    target=resource(value['resource']); observed=None if value['observed_resource'] is None else resource(value['observed_resource'])
    require(target==command['resource'],'owner outcome identity differs from command')
    outcome=value['outcome']; submitted=value['external_submission_started']
    require(outcome in ('started','already_running','deferred','rejected','unknown') and type(submitted) is bool,'invalid owner outcome')
    fields(value['detail'],('recovered','errors','deferred'))
    for key,items in value['detail'].items():
        require(type(items) is list and len(items)<=8,'invalid owner outcome details')
        for item in items:text(item,'owner detail',300)
    if outcome in ('started','already_running'):
        require(observed==target and not value['detail']['errors'] and submitted==(outcome=='started'),'owner success conflicts with identity or effect')
    if outcome in ('already_running','deferred','rejected'):
        require(not submitted and not value['detail']['recovered'],'owner non-execution contradicts its effect')
    if outcome=='deferred':require(bool(value['detail']['deferred']) and not value['detail']['errors'],'missing or contradictory defer reason')
    if outcome=='rejected':require(bool(value['detail']['errors']),'missing rejection reason')
    no_secrets(value)
    return json.loads(encoded(value,MAX_RECEIPT_BYTES))
