"""Durable collector-side v2 identity and outbox, with no executor or offer API.

All state changes share OperationsStore's transaction/lock and payload bound.
A new authority session holds prior work; neither restart nor receipt loss is a
reason to execute another command. Private credential bindings stay out of the
public operations journal.
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:  # read-only clients may import Store on non-POSIX systems
    fcntl = None
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import stat

from . import action_protocol as wire
from .operations_journal import ActionConflict
from .operations_store import OperationsCapacityError, OperationsSchemaError

SCHEMA_VERSION = 4
OWNER_TTL = 15
MAX_FENCES = 4096
MAX_RECEIPT_ROWS = 4096
DELIVERY_COLUMNS = {'delivery_owners': ('binding_json', 'facts_json'),
                    'delivery_commands': ('envelope_json',), 'delivery_receipts': ('payload_json',),
                    'delivery_claims': ('payload_json',), 'delivery_dispositions': ('payload_json',),
                    'delivery_validation_uses': ('payload_json',), 'delivery_recovery_holds': ('payload_json',),
                    'delivery_supervisor_policy': ('payload_json',), 'delivery_supervisor_resources': ('payload_json',),
                    'delivery_supervisor_global': ('payload_json',),'delivery_supervisor_changes': ('payload_json',)}
DDL = (
    """CREATE TABLE IF NOT EXISTS delivery_owners (
      principal TEXT PRIMARY KEY, agent_id TEXT NOT NULL, host_id TEXT NOT NULL,
      generation INTEGER NOT NULL, binding_hash TEXT NOT NULL, credential_fingerprint TEXT NOT NULL,
      enabled INTEGER NOT NULL, boot_id TEXT, sequence INTEGER NOT NULL, report_hash TEXT,
      received_at INTEGER, facts_sequence INTEGER NOT NULL, report_facts_applied INTEGER NOT NULL,
      binding_json TEXT NOT NULL, facts_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS delivery_fences (
      principal TEXT NOT NULL, resource_uuid TEXT NOT NULL, fence INTEGER NOT NULL,
      PRIMARY KEY(principal,resource_uuid))""",
    """CREATE TABLE IF NOT EXISTS delivery_commands (
      command_id TEXT PRIMARY KEY, action_id TEXT NOT NULL UNIQUE, principal TEXT NOT NULL,
      resource_uuid TEXT NOT NULL, state TEXT NOT NULL, created_at INTEGER NOT NULL,
      expires_at INTEGER NOT NULL, offered_at INTEGER, claimed_at INTEGER,
      envelope_json TEXT NOT NULL, envelope_hash TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS delivery_supervisor_changes (
      change_id TEXT PRIMARY KEY,generation INTEGER UNIQUE NOT NULL,changed_at INTEGER NOT NULL,payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS delivery_supervisor_global (
      id INTEGER PRIMARY KEY CHECK(id=1),payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS delivery_supervisor_policy (
      id INTEGER PRIMARY KEY CHECK(id=1),payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS delivery_supervisor_resources (
      resource_uuid TEXT PRIMARY KEY,payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS delivery_validation_uses (
      resource_uuid TEXT NOT NULL,qualification_revision TEXT NOT NULL,payload_json TEXT NOT NULL,
      PRIMARY KEY(resource_uuid,qualification_revision))""",
    """CREATE TABLE IF NOT EXISTS delivery_recovery_holds (
      resource_uuid TEXT PRIMARY KEY,payload_json TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS delivery_commands_resource ON delivery_commands(resource_uuid,created_at DESC,command_id DESC)",
    "CREATE INDEX IF NOT EXISTS delivery_commands_owner ON delivery_commands(principal,state)",
    """CREATE TABLE IF NOT EXISTS delivery_receipts (
      event_id TEXT PRIMARY KEY, command_id TEXT NOT NULL, action_id TEXT NOT NULL,
      principal TEXT NOT NULL, state TEXT NOT NULL, observed_at INTEGER NOT NULL,
      acknowledged INTEGER NOT NULL, payload_hash TEXT NOT NULL, payload_json TEXT NOT NULL,
      UNIQUE(command_id,state))""",
    """CREATE TABLE IF NOT EXISTS delivery_claims (
      command_id TEXT PRIMARY KEY, action_id TEXT NOT NULL, request_hash TEXT NOT NULL,
      granted_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS delivery_dispositions (
      disposition_id TEXT PRIMARY KEY, command_id TEXT NOT NULL UNIQUE, action_id TEXT NOT NULL,
      version INTEGER NOT NULL, acknowledged INTEGER NOT NULL, payload_json TEXT NOT NULL)""",
    """CREATE TRIGGER IF NOT EXISTS delivery_action_cleanup AFTER DELETE ON ops_actions BEGIN
      UPDATE ops_meta SET value=CAST(value AS INTEGER)
        - COALESCE((SELECT SUM(length(CAST(envelope_json AS BLOB))) FROM delivery_commands WHERE action_id=OLD.action_id),0)
        - COALESCE((SELECT SUM(length(CAST(payload_json AS BLOB))) FROM delivery_receipts WHERE action_id=OLD.action_id),0)
        - COALESCE((SELECT SUM(length(CAST(payload_json AS BLOB))) FROM delivery_claims WHERE action_id=OLD.action_id),0)
        - COALESCE((SELECT SUM(length(CAST(payload_json AS BLOB))) FROM delivery_dispositions WHERE action_id=OLD.action_id),0)
        WHERE key='delivery_bytes';
      DELETE FROM delivery_claims WHERE action_id=OLD.action_id;
      DELETE FROM delivery_dispositions WHERE action_id=OLD.action_id;
      DELETE FROM delivery_receipts WHERE action_id=OLD.action_id;
      DELETE FROM delivery_commands WHERE action_id=OLD.action_id;
    END""",
)


class AuthorityLease:
    def __init__(self, path):
        if fcntl is None:
            raise ActionConflict('collector action authority requires POSIX file locking')
        self.path = Path(path)
        self.fd = None
        self.pid = os.getpid()
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                raise ActionConflict('authority lock must be a private owned regular file')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise ActionConflict('another collector holds the action authority') from None
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd

    @property
    def active(self):
        return self.fd is not None and self.pid == os.getpid()

    def close(self):
        if self.fd is not None:
            try:
                if self.pid == os.getpid():
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


def row(db, sql, args=()):
    cursor = db.execute(sql, args)
    value = cursor.fetchone()
    return dict(zip((d[0] for d in cursor.description), value)) if value is not None else None


class ActionDelivery:
    def __init__(self, operations, database_path=None):
        self.s, self.db = operations, operations.db
        self.database_path = Path(database_path).resolve() if database_path is not None else None
        self.lease = None
        self._authority = None
        with self.s._transaction():
            version = self.s._get('delivery_schema_version', 0)
            if type(version) is not int or version not in (0, 1, 2, 3, SCHEMA_VERSION):
                raise OperationsSchemaError('unsupported action delivery schema')
            existing = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'delivery_*'")}
            expected = set(DELIVERY_COLUMNS) | {'delivery_fences'}
            v3=expected - {'delivery_supervisor_policy','delivery_supervisor_resources','delivery_supervisor_global','delivery_supervisor_changes'}
            v2 = v3 - {'delivery_validation_uses','delivery_recovery_holds'}
            legacy = v2 - {'delivery_claims','delivery_dispositions'}
            if ((version == 0 and existing) or (version == 1 and existing != legacy) or (version == 2 and existing != v2) or (version == 3 and existing != v3)
                    or (version == SCHEMA_VERSION and not expected <= existing)):
                raise OperationsSchemaError('action delivery schema is incomplete')
            if version < SCHEMA_VERSION:self.db.execute('DROP TRIGGER IF EXISTS delivery_action_cleanup')
            for sql in DDL:
                self.db.execute(sql)
            if version == 0:self.s._set('delivery_bytes', 0)
            if version < SCHEMA_VERSION:self.s._set('delivery_schema_version', SCHEMA_VERSION)
            owner_columns = {r[1] for r in self.db.execute('PRAGMA table_info(delivery_owners)')}
            if not {'facts_sequence', 'report_facts_applied'} <= owner_columns:
                raise OperationsSchemaError('action delivery owner schema is incomplete')
            measured = sum(self.db.execute('SELECT COALESCE(SUM(' + '+'.join(
                'length(CAST(' + c + ' AS BLOB))' for c in columns) + '),0) FROM ' + table).fetchone()[0]
                           for table, columns in DELIVERY_COLUMNS.items())
            if self.s._get('delivery_bytes') != measured or self.s.payload_bytes() > self.s.limits.payload_bytes:
                raise OperationsSchemaError('action delivery payload accounting mismatch')

    def close(self):
        if self.lease is not None:
            self.lease.close()
        self._authority = None

    def _charge(self, delta, *, admission=False):
        total = self.s._get('delivery_bytes') + delta
        bound = self.s.limits.payload_bytes - (self.s.limits.reserve_bytes if admission else 0)
        if total < 0 or self.s.payload_bytes() + delta > bound:
            raise OperationsCapacityError('action delivery payload limit reached')
        self.s._set('delivery_bytes', total)

    def _current_authority(self):
        if self.lease is None or not self.lease.active or self._authority is None:
            raise ActionConflict('collector action authority is not held')
        value = {'id': self.s._get('delivery_authority_id'), 'epoch': self.s._get('delivery_authority_epoch'),
                 'session': self.s._get('delivery_authority_session')}
        if value != self._authority:
            raise ActionConflict('collector action authority is fenced')
        return dict(value)

    def acquire_authority(self, now):
        now = wire.integer(now, 'authority time', minimum=0)
        if self.lease is not None and self.lease.active:
            with self.s._transaction(write=False):
                return self._current_authority()
        if self.database_path is None:
            raise ActionConflict('guarded authority requires a durable file-backed database')
        lease = AuthorityLease(str(self.database_path) + '.actions.lock')
        try:
            with self.s._transaction():
                authority_id = self.s._get('delivery_authority_id') or secrets.token_hex(16)
                epoch = wire.integer(self.s._get('delivery_authority_epoch', 0) + 1, 'authority epoch')
                authority = {'id': wire.identifier(authority_id), 'epoch': epoch, 'session': secrets.token_hex(16)}
                self.s._set('delivery_authority_id', authority['id'])
                self.s._set('delivery_authority_epoch', epoch)
                self.s._set('delivery_authority_session', authority['session'])
                for (principal,) in self.db.execute('SELECT DISTINCT principal FROM delivery_commands').fetchall():
                    self._hold_owner(principal, now, 'collector_authority_changed')
                # Keep ordering/ACK history but require a fresh owner observation
                # for this collector session before admitting any new plan.
                self.db.execute('UPDATE delivery_owners SET received_at=NULL')
        except BaseException:
            lease.close()
            raise
        self.lease, self._authority = lease, authority
        return dict(authority)

    def _hold_owner(self, principal, now, reason):
        for (action_id,) in self.db.execute("SELECT c.action_id FROM delivery_commands c JOIN ops_actions a USING(action_id) "
                "WHERE c.principal=? AND a.protection='potentially_active' AND NOT EXISTS (SELECT 1 FROM delivery_dispositions d WHERE d.command_id=c.command_id)", (principal,)).fetchall():
            action = self.s.journal._row(action_id)
            if action['state'] == 'held' and json.loads(action['evidence_json']).get('reason') == reason:
                continue
            self.s.journal._transition(action, 'held', 'guarded_authority_invalidated', now,
                                      detail={'reason': reason}, source_kind='collector')
            self.db.execute("UPDATE delivery_commands SET state='held' WHERE action_id=?", (action_id,))

    def enroll(self, registry, now):
        """Private configuration is the enrollment authority, never an HTTP body."""
        now = wire.integer(now, 'enrollment time', minimum=0)
        with self.s._transaction():
            self._current_authority()
            enabled = set(registry.owners)
            for (principal,) in self.db.execute('SELECT principal FROM delivery_owners WHERE enabled=1').fetchall():
                if principal not in enabled:
                    self._hold_owner(principal, now, 'owner_binding_removed')
                    self.db.execute('UPDATE delivery_owners SET enabled=0,received_at=NULL WHERE principal=?', (principal,))
            for authenticated in registry.owners.values():
                binding = authenticated.binding
                encoded = wire.encoded(binding.wire())
                hashed = wire.digest(binding.wire())
                old = row(self.db, 'SELECT * FROM delivery_owners WHERE principal=?', (binding.principal,))
                if self.db.execute('SELECT 1 FROM delivery_owners WHERE credential_fingerprint=? AND principal!=?',
                                   (authenticated.credential_fingerprint,binding.principal)).fetchone():
                    raise ActionConflict('owner credential was previously bound to a different principal')
                previous_agent = self.db.execute('SELECT MAX(generation) FROM delivery_owners WHERE agent_id=? AND principal!=?',
                                                  (binding.agent_id,binding.principal)).fetchone()[0]
                if previous_agent is not None and binding.generation <= previous_agent:
                    raise ActionConflict('stable agent identity requires a newer enrollment generation')
                if old is not None:
                    if binding.generation < old['generation']:
                        raise ActionConflict('owner enrollment generation regressed')
                    same = old['binding_hash'] == hashed and hmac.compare_digest(old['credential_fingerprint'], authenticated.credential_fingerprint)
                    if binding.generation == old['generation']:
                        if not same:
                            raise ActionConflict('changed owner binding requires a newer enrollment generation')
                        self.db.execute('UPDATE delivery_owners SET enabled=1 WHERE principal=?', (binding.principal,))
                        continue
                    self._hold_owner(binding.principal, now, 'owner_generation_changed')
                    self._charge(len(encoded.encode()) + 2 - len(old['binding_json'].encode()) - len(old['facts_json'].encode()), admission=True)
                    self.db.execute('UPDATE delivery_owners SET agent_id=?,host_id=?,generation=?,binding_hash=?,credential_fingerprint=?,'
                                    'enabled=1,boot_id=NULL,sequence=0,report_hash=NULL,received_at=NULL,facts_sequence=0,report_facts_applied=0,binding_json=?,facts_json=\'{}\' WHERE principal=?',
                                    (binding.agent_id,binding.host_id,binding.generation,hashed,authenticated.credential_fingerprint,encoded,binding.principal))
                else:
                    if self.db.execute('SELECT COUNT(*) FROM delivery_owners').fetchone()[0] >= wire.MAX_OWNERS:
                        raise OperationsCapacityError('owner history capacity reached')
                    self._charge(len(encoded.encode()) + 2, admission=True)
                    self.db.execute('INSERT INTO delivery_owners VALUES (?,?,?,?,?,?,1,NULL,0,NULL,NULL,0,0,?,?)',
                                    (binding.principal,binding.agent_id,binding.host_id,binding.generation,hashed,authenticated.credential_fingerprint,encoded,'{}'))

    def _owner(self, authenticated):
        binding = authenticated.binding
        owner = row(self.db, 'SELECT * FROM delivery_owners WHERE principal=?', (binding.principal,))
        if (owner is None or not owner['enabled'] or owner['generation'] != binding.generation
                or owner['binding_hash'] != wire.digest(binding.wire())
                or not hmac.compare_digest(owner['credential_fingerprint'], authenticated.credential_fingerprint)):
            raise ActionConflict('authenticated owner enrollment is not current')
        return owner

    @staticmethod
    def _ack(report, authority, *, duplicate, facts_applied):
        return {'protocol_version': wire.VERSION, 'authority':authority, 'owner_generation':report['owner_generation'], 'accepted_sequence': report['sequence'], 'duplicate': duplicate,
                'acknowledged_event_ids': [r['event_id'] for r in report['receipts']],
                'acknowledged_ack_seen': report['ack_seen'], 'resource_evidence_updated': facts_applied and not duplicate,
                'resource_evidence_error': None if facts_applied else 'storage_pressure',
                'commands': []}

    def accept_report(self, authenticated, value, now, *, offer_validator=None):
        report = wire.owner_report(value, authenticated.binding)
        now = wire.integer(now, 'receive time', minimum=0)
        hashed = wire.digest(report)
        with self.s._transaction():
            authority = self._current_authority()
            owner = self._owner(authenticated)
            if report['sequence'] < owner['sequence']:
                raise ActionConflict('owner report sequence regressed')
            if report['sequence'] == owner['sequence']:
                if hashed != owner['report_hash']:
                    raise ActionConflict('owner report sequence reused with different content')
                # The exact report committed atomically. ACK it even if confirmed,
                # terminal receipt history was subsequently retained away.
                return self._report_response(report,authenticated,authority,now,duplicate=True,facts_applied=bool(owner['report_facts_applied']),offer_validator=offer_validator)
            self._confirm_dispositions(authenticated,report.get('disposition_seen',[]),now)
            for event_id in report['ack_seen']:
                self.db.execute('UPDATE delivery_receipts SET acknowledged=1 WHERE event_id=? AND principal=?',
                                (event_id, authenticated.binding.principal))
            for receipt in report['receipts']:
                self._receipt(authenticated, receipt, now)
            facts = wire.encoded({k: report[k] for k in ('complete', 'resources', 'capabilities', 'executor') if k in report})
            delta = len(facts.encode()) - len(owner['facts_json'].encode())
            try:
                # Routine telemetry cannot spend the mandatory receipt reserve.
                self._charge(delta, admission=delta > 0)
            except OperationsCapacityError:
                self.db.execute('UPDATE delivery_owners SET boot_id=?,sequence=?,report_hash=?,received_at=NULL,report_facts_applied=0 WHERE principal=?',
                                (report['boot_id'],report['sequence'],hashed,authenticated.binding.principal))
                return self._report_response(report,authenticated,authority,now,duplicate=False,facts_applied=False,offer_validator=offer_validator)
            self.db.execute('UPDATE delivery_owners SET boot_id=?,sequence=?,report_hash=?,received_at=?,facts_sequence=?,report_facts_applied=1,facts_json=? WHERE principal=?',
                            (report['boot_id'],report['sequence'],hashed,now,report['sequence'],facts,authenticated.binding.principal))
            return self._report_response(report,authenticated,authority,now,duplicate=False,facts_applied=True,offer_validator=offer_validator)

    def _receipt(self, authenticated, receipt, now):
        principal = authenticated.binding.principal
        existing = row(self.db, 'SELECT * FROM delivery_receipts WHERE event_id=?', (receipt['event_id'],))
        hashed = wire.digest(receipt)
        if existing is not None:
            if existing['principal'] != principal or existing['payload_hash'] != hashed:
                raise ActionConflict('receipt event ID reused with different identity or content')
            return
        command = row(self.db, 'SELECT * FROM delivery_commands WHERE command_id=?', (receipt['command_id'],))
        if command is None or command['principal'] != principal:
            raise ActionConflict('receipt has no command for the authenticated owner')
        envelope = json.loads(command['envelope_json'])
        if any(receipt[k] != envelope[k] for k in ('command_id','action_id','request_hash','authority','resource','resource_fence')) or receipt['owner_generation'] != envelope['owner']['generation']:
            raise ActionConflict('receipt does not match immutable command identity')
        if command['offered_at'] is None:
            raise ActionConflict('receipt refers to a command that was never offered')
        if receipt['state'] in ('executing', 'owner_reported') and command['claimed_at'] is None:
            raise ActionConflict('execution receipt has no persisted live claim')
        if self.db.execute('SELECT 1 FROM delivery_receipts WHERE command_id=? AND state=?', (receipt['command_id'],receipt['state'])).fetchone():
            raise ActionConflict('owner phase already has an immutable receipt')
        if self.db.execute('SELECT COUNT(*) FROM delivery_receipts').fetchone()[0] >= MAX_RECEIPT_ROWS:
            self.s.journal.prune(now, pressure=True)
        if self.db.execute('SELECT COUNT(*) FROM delivery_receipts').fetchone()[0] >= MAX_RECEIPT_ROWS:
            raise OperationsCapacityError('unacknowledged receipt capacity reached')
        encoded = wire.encoded(receipt, wire.MAX_RECEIPT_BYTES)
        self._charge(len(encoded.encode()))
        self.db.execute('INSERT INTO delivery_receipts VALUES (?,?,?,?,?,?,0,?,?)',
                        (receipt['event_id'],receipt['command_id'],receipt['action_id'],principal,receipt['state'],now,hashed,encoded))
        action = self.s.journal._row(receipt['action_id'])
        # A late receipt is an immutable fact, not authority to move a held or
        # terminal command backwards or to claim a verified recovery.
        state = action['state']
        order = {'persisted':0, 'offered':1, 'received':2, 'claimed':3, 'executing':4, 'owner_reported':5}
        if (receipt['state'] in ('held', 'rejected') and action['protection'] == 'potentially_active'
                and not self.db.execute('SELECT 1 FROM delivery_dispositions WHERE command_id=?',(receipt['command_id'],)).fetchone()):
            self.s.journal._transition(action, 'held', 'guarded_owner_stopped', now,
                detail={'event_id':receipt['event_id'],'state':receipt['state'],'receipt_hash':hashed},
                source_kind='owner', source_id=authenticated.binding.agent_id)
            self.db.execute("UPDATE delivery_commands SET state='held' WHERE command_id=?", (receipt['command_id'],))
        elif state in order and receipt['state'] in order and order[receipt['state']] > order[state]:
            action = self.s.journal._transition(action, receipt['state'], 'guarded_owner_receipt', now,
                detail={'event_id':receipt['event_id'],'receipt_hash':hashed}, source_kind='owner', source_id=authenticated.binding.agent_id)
            self.db.execute('UPDATE delivery_commands SET state=? WHERE command_id=?', (receipt['state'],receipt['command_id']))
        else:
            self.s.journal._event('guarded_owner_receipt', action, now, source_kind='owner', source_id=authenticated.binding.agent_id,
                                  payload={'event_id':receipt['event_id'],'state':receipt['state'],'receipt_hash':hashed})

    def resource_state(self, authenticated, resource_uuid, now):
        with self.s._transaction(write=False):
            return self._resource(authenticated, resource_uuid, now)

    def _resource(self, authenticated, resource_uuid, now):
        owner = self._owner(authenticated)
        if owner['received_at'] is None or not 0 <= now - owner['received_at'] <= OWNER_TTL:
            raise ActionConflict('authenticated owner evidence is stale or absent')
        facts = json.loads(owner['facts_json'])
        if not facts.get('complete'):
            raise ActionConflict('authenticated owner resource coverage is incomplete')
        resource = next((r for r in facts['resources'] if r['uuid'] == resource_uuid), None)
        if resource is None:
            raise ActionConflict('resource is not in the current owner observation')
        precondition = {'owner_agent_id':owner['agent_id'], 'owner_generation':owner['generation'], 'resource':resource}
        return {'owner_agent_id':owner['agent_id'],'owner_generation':owner['generation'],'sequence':owner['facts_sequence'],
                'received_at':owner['received_at'],'resource':resource,
                'precondition':{'version':owner['facts_sequence'],'hash':wire.digest(precondition)}}

    def persist_manual_intent(self, *args, **kwargs):
        return self._persist_intent(*args,**kwargs)

    def persist_policy_intent(self, *args, policy, **kwargs):
        return self._persist_intent(*args,origin='supervisor',policy=policy,**kwargs)

    def _persist_intent(self, authenticated, operator, value, request_key, now, observation_generation, *, validator=None, request_scope=None, canonical_request=None, on_created=None, origin='manual',policy=None):
        """Internal plan persistence only. No HTTP command/claim or offer is exposed."""
        wire.require(origin in ('manual','supervisor'),'invalid internal command origin')
        request = wire.intent(value)
        observation_generation = wire.integer(observation_generation, 'observation generation')
        operator = wire.label(operator, 'authenticated operator')
        wire.text(request_key, 'idempotency key', 128)
        now = wire.integer(now, 'request time', minimum=0)
        if request['owner'] != authenticated.binding.principal or not authenticated.binding.permits(request['resource']):
            raise ActionConflict('request does not match the pinned authenticated owner')
        canonical = canonical_request if canonical_request is not None else {'operator':operator, 'origin':origin, 'request':request}
        public = {'action':request['operation'],'target':request['resource']['name'],'reason':request['reason'],
                  'resource':request['resource'],'repo':None}
        if 'resource_id' in request:public['resource_id']=request['resource_id']
        scope = request_scope if request_scope is not None else ['guarded_v2',authenticated.binding.principal,request['resource']['uuid']]
        with self.s._transaction():
            authority = self._current_authority()
            self._owner(authenticated)
            if request['incident_id'] is not None:
                raise ActionConflict('incident-bound plan admission requires the guarded planner')
            # Idempotency precedes refreshed preconditions. A retry returns its
            # original command, including after expiry/restart; it never reissues.
            key = hashlib.sha256(wire.encoded([scope,operator,request_key]).encode()).hexdigest()
            existing = row(self.db, 'SELECT * FROM ops_actions WHERE request_key=?', (key,))
            if existing is not None:
                if existing['request_hash'] != wire.digest(canonical) or existing['transport'] != 'guarded_v2':
                    raise ActionConflict('idempotency key is already used for another request')
                command = row(self.db, 'SELECT * FROM delivery_commands WHERE action_id=?', (existing['action_id'],))
                if command is None:
                    raise ActionConflict('original guarded command history is unavailable')
                return {'command':json.loads(command['envelope_json']),'state':command['state'],'created':False}
            if validator is not None:validator(request)
            current = self._resource(authenticated, request['resource']['uuid'], now)
            if (current['resource']['state'] != 'stopped' or current['resource']['paused']
                    or any(current['resource'][k] != request['resource'][k] for k in ('uuid','generation','name'))
                    or request['precondition']['version'] > current['sequence']
                    or request['precondition']['hash'] != current['precondition']['hash']):
                raise ActionConflict('guarded resource precondition changed or is ineligible')
            if self.db.execute("SELECT 1 FROM delivery_commands c JOIN ops_actions a USING(action_id) "
                    "WHERE c.resource_uuid=? AND a.protection='potentially_active' LIMIT 1", (request['resource']['uuid'],)).fetchone():
                raise ActionConflict('resource already has potentially active guarded work')
            fence = row(self.db, 'SELECT fence FROM delivery_fences WHERE principal=? AND resource_uuid=?',
                        (authenticated.binding.principal,request['resource']['uuid']))
            if fence is None and self.db.execute('SELECT COUNT(*) FROM delivery_fences').fetchone()[0] >= MAX_FENCES:
                raise OperationsCapacityError('resource fence history capacity reached')
            next_fence = wire.integer((fence['fence'] if fence else 0) + 1, 'resource fence')
            command_id = secrets.token_hex(16)
            action, created = self.s.journal._request_locked(operator, public, now, observation_generation, scope=scope,
                request_key=request_key, canonical_request=canonical, public_request=public,
                transport='guarded_v2', command_id=command_id, state='persisted',origin='supervisor' if origin=='supervisor' else 'operator')
            if not created:
                raise ActionConflict('guarded intent changed during admission')
            command = wire.command({'protocol_version':wire.VERSION,'action_id':action['action_id'],'command_id':command_id,
                'request_hash':action['request_hash'],'operator':operator,'origin':origin,'authority':authority,
                **({'policy':policy} if origin=='supervisor' else {}),
                'owner':{'principal':authenticated.binding.principal,'agent_id':authenticated.binding.agent_id,
                         'host_id':authenticated.binding.host_id,'generation':authenticated.binding.generation},
                'resource':request['resource'],'resource_fence':next_fence,'precondition':request['precondition'],
                'operation':request['operation'],'created_at':now,'expires_at':now + request['authorization_seconds'],
                **{k:request[k] for k in ('resource_id','contract_hash','owner_code_hash','incus_member','physical_host_id','runtime_kind') if k in request}})
            encoded = wire.encoded(command, wire.MAX_COMMAND_BYTES)
            self._charge(len(encoded.encode()), admission=True)
            self.db.execute('INSERT INTO delivery_fences VALUES (?,?,?) ON CONFLICT(principal,resource_uuid) DO UPDATE SET fence=excluded.fence',
                            (authenticated.binding.principal,request['resource']['uuid'],next_fence))
            self.db.execute("INSERT INTO delivery_commands VALUES (?,?,?,?,'persisted',?,?,NULL,NULL,?,?)",
                            (command_id,action['action_id'],authenticated.binding.principal,request['resource']['uuid'],now,command['expires_at'],encoded,wire.digest(command)))
            if on_created is not None:on_created(command)
            return {'command':command,'state':'persisted','created':True}

    def _confirm_dispositions(self,authenticated,confirmations,now):
        for confirmation in confirmations:
            found=row(self.db,'SELECT d.*,c.principal FROM delivery_dispositions d JOIN delivery_commands c USING(command_id) WHERE d.disposition_id=?',
                      (confirmation['disposition_id'],))
            if found is None:continue  # already acknowledged retained history may be gone
            if found['principal']!=authenticated.binding.principal or found['command_id']!=confirmation['command_id'] or found['version']!=confirmation['version']:
                raise ActionConflict('terminal disposition confirmation identity conflict')
            if found['acknowledged']:continue
            payload=json.loads(found['payload_json'])
            if payload['owner_generation']!=authenticated.binding.generation:
                raise ActionConflict('terminal disposition owner generation changed')
            self.db.execute('UPDATE delivery_dispositions SET acknowledged=1 WHERE disposition_id=?',(found['disposition_id'],))
            self.db.execute("UPDATE delivery_commands SET state='released' WHERE command_id=?",(found['command_id'],))
            action=self.s.journal._row(found['action_id'])
            self.s.journal._transition(action,action['state'],'guarded_terminal_acknowledged',now,
                detail={'disposition_id':found['disposition_id'],'execution':payload['execution']},
                protection='history_only',source_kind='owner',source_id=authenticated.binding.agent_id)

    def _report_response(self,report,authenticated,authority,now,*,duplicate,facts_applied,offer_validator):
        response=self._ack(report,authority,duplicate=duplicate,facts_applied=facts_applied)
        if 'terminal_disposition_v1' in report['capabilities']:
            response['acknowledged_dispositions']=report.get('disposition_seen',[])
            response['dispositions']=[json.loads(r[0]) for r in self.db.execute(
                'SELECT d.payload_json FROM delivery_dispositions d JOIN delivery_commands c USING(command_id) '
                'WHERE c.principal=? AND d.acknowledged=0 ORDER BY d.disposition_id LIMIT ?',
                (authenticated.binding.principal,wire.MAX_RECEIPTS))]
        if (facts_applied and offer_validator is not None and 'commands_v2' in report['capabilities']
                and 'terminal_disposition_v1' in report['capabilities'] and report.get('executor')):
            for item in self.db.execute("SELECT command_id FROM delivery_commands WHERE principal=? AND state IN ('persisted','offered') ORDER BY created_at,command_id",
                                        (authenticated.binding.principal,)).fetchall():
                c=row(self.db,'SELECT * FROM delivery_commands WHERE command_id=?',item)
                if json.loads(c['envelope_json'])['origin']=='supervisor' and 'supervisor_commands_v1' not in report['capabilities']:continue
                envelope=json.loads(c['envelope_json'])
                if c['expires_at']<=now:
                    self._terminal_locked(c,'expired_unclaimed','authorization expired before claim','not_executed',now)
                    continue
                if envelope['authority']!=authority or 'contract_hash' not in envelope:continue
                try:offer_validator(envelope)
                except ActionConflict:continue
                if c['offered_at'] is None:
                    self.db.execute("UPDATE delivery_commands SET state='offered',offered_at=? WHERE command_id=?",(now,c['command_id']))
                    self.s.journal._transition(self.s.journal._row(c['action_id']),'offered','guarded_offer_committed',now,
                                               detail={'command_hash':c['envelope_hash']},source_kind='collector')
                response['commands'].append(envelope)
                if len(response['commands'])==4:break
            # Include newly expired dispositions without requiring another poll.
            response['dispositions']=[json.loads(r[0]) for r in self.db.execute(
                'SELECT d.payload_json FROM delivery_dispositions d JOIN delivery_commands c USING(command_id) '
                'WHERE c.principal=? AND d.acknowledged=0 ORDER BY d.disposition_id LIMIT ?',
                (authenticated.binding.principal,wire.MAX_RECEIPTS))]
        return wire.report_ack(response)

    def _terminal_locked(self,command,state,reason,execution,now):
        existing=row(self.db,'SELECT * FROM delivery_dispositions WHERE command_id=?',(command['command_id'],))
        if existing:return json.loads(existing['payload_json'])
        envelope=json.loads(command['envelope_json'])
        if execution=='not_executed' and command['claimed_at'] is not None:
            # A caller with a claim must supply concrete terminal owner proof.
            if state not in ('owner_reported','reconciled_unverified'):
                raise ActionConflict('claimed work cannot expire as undelivered')
        payload=wire.terminal_disposition({'disposition_id':secrets.token_hex(16),'command_id':command['command_id'],
            'command_hash':command['envelope_hash'],'action_id':command['action_id'],'owner_generation':envelope['owner']['generation'],
            'resource_fence':envelope['resource_fence'],'version':1,'resource':envelope['resource'],'execution':execution,
            'verification':'unverified','cause':'unverified','reason':reason})
        encoded=wire.encoded(payload)
        self._charge(len(encoded.encode()))
        self.db.execute('INSERT INTO delivery_dispositions VALUES (?,?,?,?,0,?)',
                        (payload['disposition_id'],command['command_id'],command['action_id'],1,encoded))
        self.db.execute("UPDATE delivery_commands SET state='terminal_pending_ack' WHERE command_id=?",(command['command_id'],))
        self.s.journal._transition(self.s.journal._row(command['action_id']),state,'guarded_terminal_disposition',now,
            detail={'disposition_id':payload['disposition_id'],'execution':execution,'reason':reason},source_kind='collector')
        # Protected until the host has durably accepted this exact disposition.
        return payload

    def claim(self,authenticated,value,now,*,validator,now_milliseconds=None):
        request=wire.claim_request(value); now=wire.integer(now,'claim time',minimum=0)
        milliseconds=now*1000 if now_milliseconds is None else wire.integer(now_milliseconds,'claim receive time',minimum=0)
        if not now*1000<=milliseconds<(now+1)*1000:raise ValueError('inconsistent claim clock')
        with self.s._transaction():
            authority=self._current_authority(); owner=self._owner(authenticated)
            c=row(self.db,'SELECT * FROM delivery_commands WHERE command_id=?',(request['command_id'],))
            if c is None or c['principal']!=authenticated.binding.principal:raise ActionConflict('command is not owned by this principal')
            envelope=json.loads(c['envelope_json']); action=self.s.journal._row(c['action_id'])
            if (request['authority']!=authority or envelope['authority']!=authority or request['command_hash']!=c['envelope_hash']
                    or request['owner_generation']!=owner['generation'] or request['resource_fence']!=envelope['resource_fence']
                    or c['state'] not in ('received','claimed') or action['protection']!='potentially_active' or c['expires_at']<=now):
                raise ActionConflict('command authority, expiry or admission state changed')
            if (request['boot_id']!=owner['boot_id'] or request['sequence']!=owner['facts_sequence']
                    or request['precondition']['version']!=request['sequence']
                    or request['precondition']['hash']!=envelope['precondition']['hash']):
                raise ActionConflict('claim is not bound to the current fresh owner observation')
            current=self._resource(authenticated,envelope['resource']['uuid'],now)
            if (current['precondition']['hash']!=request['precondition']['hash'] or current['resource']['paused']
                    or current['resource']['state']!='stopped'):
                raise ActionConflict('owner resource precondition changed before claim')
            fence=row(self.db,'SELECT fence FROM delivery_fences WHERE principal=? AND resource_uuid=?',
                      (c['principal'],c['resource_uuid']))
            if fence is None or fence['fence']!=envelope['resource_fence']:raise ActionConflict('resource fence is not current')
            qualification_until=validator(envelope)
            limit=qualification_until if type(qualification_until) is int else c['expires_at']
            claim_end=min(now+5,c['expires_at'],limit)
            if claim_end<=now:raise ActionConflict('qualification expires before live claim')
            previous=row(self.db,'SELECT * FROM delivery_claims WHERE command_id=?',(c['command_id'],))
            if previous:
                if previous['request_hash']!=wire.digest(request) or now<previous['granted_at'] or previous['expires_at']*1000<=milliseconds:
                    raise ActionConflict('original claim changed or expired; authorization is not renewed')
                grant=json.loads(previous['payload_json'])
            else:
                if c['claimed_at'] is not None:raise ActionConflict('original claim record is unavailable')
                grant=wire.claim_grant({'protocol_version':wire.VERSION,'command_id':c['command_id'],'command_hash':c['envelope_hash'],
                    'claim_id':secrets.token_hex(16),'authority':authority,'owner_generation':owner['generation'],
                    'resource_fence':envelope['resource_fence'],'granted_at':now,'expires_at':claim_end,
                    'remaining_milliseconds':min(5000,(claim_end*1000)-milliseconds)})
                encoded=wire.encoded(grant); self._charge(len(encoded.encode()))
                self.db.execute('INSERT INTO delivery_claims VALUES (?,?,?,?,?,?)',
                                (c['command_id'],c['action_id'],wire.digest(request),now,grant['expires_at'],encoded))
                self.db.execute("UPDATE delivery_commands SET state='claimed',claimed_at=? WHERE command_id=?",(now,c['command_id']))
                self.s.journal._transition(action,'claimed','guarded_claim_committed',now,
                    detail={'claim_hash':wire.digest(grant),'expires_at':grant['expires_at']},source_kind='collector')
            grant['remaining_milliseconds']=max(0,min(5000,grant['expires_at']*1000-milliseconds))
            return wire.claim_grant(grant)

    def lookup_request(self,actor,resource_id,request_key,*,canonical=None):
        scope=['guarded_manual',wire.identifier(resource_id)]
        key=hashlib.sha256(wire.encoded([scope,wire.label(actor,'operator'),wire.text(request_key,'request ID',128)]).encode()).hexdigest()
        with self.s._transaction(write=False):
            action=row(self.db,'SELECT * FROM ops_actions WHERE request_key=?',(key,))
            if action is None:return None
            if canonical is not None and action['request_hash']!=wire.digest(canonical):raise ActionConflict('request ID already names a different reviewed recovery')
            c=row(self.db,'SELECT * FROM delivery_commands WHERE action_id=?',(action['action_id'],))
            if c is None:raise ActionConflict('original recovery history is unavailable')
            return {'command':json.loads(c['envelope_json']),'state':action['state'],'created':False}
