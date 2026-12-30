"""Private host-side v2 journal. No external execution authority in this layer.

Receipt durability and resource-intent exclusion are independent of telemetry.
Lost state requires explicit enrollment; a process restart holds uncertain work.
Python 3.9 / stdlib only, deliberately independent of the collector Store.
"""
from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
import re
from pathlib import Path
import secrets
import sqlite3
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import action_protocol as wire

MAX_COMMANDS = 256
MAX_BYTES = 16 * 1024 * 1024
COMMAND_RESERVE = 64 * 1024


class HostConflict(RuntimeError):
    pass


class IntentBusy(HostConflict):
    pass


def private_file(path, flags=os.O_RDONLY):
    fd = os.open(str(path), flags | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise HostConflict('owner state and credentials require private owned regular files')
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_token(path):
    with os.fdopen(private_file(os.path.expandvars(path)), 'rb') as source:
        value = source.read(1025)
    wire.require(len(value) <= 1024, 'owner credential file exceeds bound')
    try:token = value.decode('ascii').strip()
    except UnicodeError:raise HostConflict('invalid owner credential') from None
    wire.require(re.fullmatch(r'[A-Za-z0-9_-]{32,256}',token) is not None,'invalid owner credential')
    return token


class HostJournal:
    @classmethod
    def enroll(cls, path, binding, authority_id):
        """Explicit operator enrollment, never called by ordinary agent startup."""
        binding = wire.OwnerBinding.parse(binding) if isinstance(binding, dict) else binding
        authority_id = wire.identifier(authority_id, 'pinned collector authority')
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive creation refuses silently replacing an existing/lost journal.
        fd = os.open(str(path),os.O_CREAT | os.O_EXCL | os.O_WRONLY,0o600); os.close(fd)
        db = sqlite3.connect(str(path))
        try:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=FULL;
                CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE commands(id TEXT PRIMARY KEY,resource TEXT NOT NULL,name TEXT NOT NULL,
                  state TEXT NOT NULL,envelope TEXT NOT NULL,hash TEXT NOT NULL,
                  execution_started INTEGER NOT NULL,claim_json TEXT NOT NULL,result_json TEXT NOT NULL,
                  disposition_json TEXT NOT NULL,disposition_confirmed INTEGER NOT NULL);
                CREATE TABLE fences(resource TEXT PRIMARY KEY,value INTEGER NOT NULL);
                CREATE TABLE terminal_tombstones(command_id TEXT PRIMARY KEY,disposition_id TEXT UNIQUE NOT NULL,
                  payload_json TEXT NOT NULL);
                CREATE TABLE outbox(seq INTEGER PRIMARY KEY AUTOINCREMENT,event_id TEXT UNIQUE NOT NULL,
                  command_id TEXT NOT NULL,state TEXT NOT NULL,payload TEXT NOT NULL,acked INTEGER NOT NULL,
                  UNIQUE(command_id,state));
            ''')
            with db:
                for key,value in {'schema':3,'binding':binding.wire(),'authority_id':authority_id,
                                  'epoch':0,'session':None,'sequence':0,'intent_version':0}.items():
                    db.execute('INSERT INTO meta VALUES (?,?)',(key,wire.encoded(value)))
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally:db.close()

    def __init__(self,path,binding,authority_id,*,command_validator=None):
        self.path = Path(path); self.binding = binding
        self.authority_id = wire.identifier(authority_id,'pinned collector authority')
        self.command_validator=command_validator
        self.lock = threading.RLock(); self.intent_lock = threading.RLock(); self.intent_local = threading.local(); self.pid = os.getpid()
        self.lease = None; self.db = None
        # Validate before SQLite can create a missing journal.
        fd = private_file(self.path); os.close(fd)
        lock_path = str(self.path)+'.lock'
        try:
            fd = os.open(lock_path,os.O_CREAT | os.O_RDWR | getattr(os,'O_NOFOLLOW',0),0o600)
            self.lease = fd
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                raise HostConflict('owner process lock is not private')
            try:fcntl.flock(fd,fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:raise HostConflict('another agent owns this journal') from None
            self.db = sqlite3.connect(str(self.path),check_same_thread=False,isolation_level=None)
            self.db.execute('PRAGMA synchronous=FULL'); self.db.execute('PRAGMA busy_timeout=5000')
            with self.transaction():
                version=self.get('schema')
                if version not in (1,2,3) or self.get('binding') != binding.wire() or self.get('authority_id') != self.authority_id:
                    raise HostConflict('owner journal identity changed; explicit re-enrollment required')
                if version==1:
                    for sql in ("execution_started INTEGER NOT NULL DEFAULT 1","claim_json TEXT NOT NULL DEFAULT '{}'",
                                "result_json TEXT NOT NULL DEFAULT '{}'","disposition_json TEXT NOT NULL DEFAULT '{}'",
                                "disposition_confirmed INTEGER NOT NULL DEFAULT 0"):
                        self.db.execute('ALTER TABLE commands ADD COLUMN '+sql)
                    self.db.execute("UPDATE commands SET execution_started=0 WHERE state='received'")
                    self.set('schema',2)
                if version<3:
                    self.db.execute('CREATE TABLE terminal_tombstones(command_id TEXT PRIMARY KEY,disposition_id TEXT UNIQUE NOT NULL,payload_json TEXT NOT NULL)')
                    self.set('schema',3)
                self._bounds()
                for command in self._commands("state IN ('received','claim_pending','claimed','executing')"):
                    self._hold(command,'agent_restarted')
            self.boot_id = str(uuid.uuid4())
        except BaseException:
            self.close(); raise

    def close(self):
        if self.db is not None:self.db.close(); self.db = None
        if self.lease is not None:os.close(self.lease); self.lease = None

    @contextmanager
    def transaction(self):
        with self.lock:
            if self.pid != os.getpid() or self.lease is None:raise HostConflict('owner process authority lost')
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield
                self._bounds()
                self.db.execute('COMMIT')
            except BaseException:
                self.db.execute('ROLLBACK'); raise

    def get(self,key):
        found = self.db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
        if found is None:raise HostConflict('owner journal metadata missing')
        return json.loads(found[0])

    def set(self,key,value):
        self.db.execute('UPDATE meta SET value=? WHERE key=?',(wire.encoded(value),key))

    def _commands(self,where='1',args=()):
        return [(json.loads(value),state) for value,state in self.db.execute('SELECT envelope,state FROM commands WHERE '+where,args).fetchall()]

    def _bounds(self,admission=False):
        count,size = self.db.execute('SELECT COUNT(*),COALESCE(SUM(length(CAST(envelope AS BLOB))+length(CAST(claim_json AS BLOB))+length(CAST(result_json AS BLOB))+length(CAST(disposition_json AS BLOB))),0) FROM commands').fetchone()
        tombstones,tombstone_bytes=self.db.execute('SELECT COUNT(*),COALESCE(SUM(length(CAST(payload_json AS BLOB))),0) FROM terminal_tombstones').fetchone()
        count+=tombstones; size+=tombstone_bytes
        events,payload = self.db.execute('SELECT COUNT(*),COALESCE(SUM(length(CAST(payload AS BLOB))),0) FROM outbox').fetchone()
        # Each admitted command reserves room for all five bounded receipt phases.
        reserve = count*COMMAND_RESERVE if admission else 0
        if count > MAX_COMMANDS or events > MAX_COMMANDS*5 or size+payload+reserve > MAX_BYTES:
            raise HostConflict('owner journal capacity reached')

    def _event(self,command,state,result):
        previous = self.db.execute('SELECT payload FROM outbox WHERE command_id=? AND state=?',(command['command_id'],state)).fetchone()
        if previous:return json.loads(previous[0])
        event = {k:command[k] for k in ('command_id','action_id','request_hash','authority','resource','resource_fence')}
        event.update(event_id=secrets.token_hex(16),owner_generation=self.binding.generation,state=state,result=result)
        event = wire.receipt(event)
        self.db.execute('INSERT INTO outbox(event_id,command_id,state,payload,acked) VALUES (?,?,?,?,0)',
                        (event['event_id'],command['command_id'],state,wire.encoded(event)))
        return event

    def _hold(self,entry,reason):
        command,state = entry
        if state == 'held':return
        started=self.db.execute('SELECT execution_started FROM commands WHERE id=?',(command['command_id'],)).fetchone()[0]
        self._event(command,'held',{'reason':reason,'execution_started':bool(started)})
        self.db.execute("UPDATE commands SET state='held' WHERE id=?",(command['command_id'],))

    def build_report(self,resources,complete,capabilities=(),*,executor=None):
        """Call only with newly observed facts, never a buffered telemetry frame."""
        with self.transaction():
            sequence = wire.integer(self.get('sequence')+1,'owner report sequence')
            body = {'protocol_version':wire.VERSION,'agent_id':self.binding.agent_id,'host_id':self.binding.host_id,
                    'role':'host','owner_generation':self.binding.generation,'boot_id':self.boot_id,'sequence':sequence,
                    'complete':complete,'resources':resources,'capabilities':sorted(set(capabilities)|{'terminal_disposition_v1'}),'receipts':[],'ack_seen':[],
                    'disposition_seen':self._disposition_seen()}
            if executor is not None:body['executor']=executor
            # Validate facts before allowing them to consume a sequence.
            wire.owner_report(body,self.binding)
            for event_id,payload,acked in self.db.execute('SELECT event_id,payload,acked FROM outbox ORDER BY seq'):
                key = 'ack_seen' if acked else 'receipts'
                if len(body[key]) >= wire.MAX_RECEIPTS:continue
                value = event_id if acked else json.loads(payload)
                body[key].append(value)
                try:wire.encoded(body,wire.MAX_REPORT_BYTES)
                except wire.ProtocolError:body[key].pop(); break
            body = wire.owner_report(body,self.binding)
            self.set('sequence',sequence)
            return body

    def accept_ack(self,sent,value):
        sent = wire.owner_report(sent,self.binding); ack = wire.report_ack(value)
        if ack['accepted_sequence'] != sent['sequence'] or ack['owner_generation'] != self.binding.generation:
            raise HostConflict('collector response does not match sent owner report')
        if set(ack['acknowledged_event_ids']) != {r['event_id'] for r in sent['receipts']} or set(ack['acknowledged_ack_seen']) != set(sent['ack_seen']):
            raise HostConflict('collector response does not match sent receipt batch')
        with self.transaction():
            if sent['sequence'] != self.get('sequence'):raise HostConflict('response is for an superseded report')
            authority = ack['authority']; epoch = self.get('epoch'); session = self.get('session')
            if authority['id'] != self.authority_id or authority['epoch'] < epoch or (authority['epoch'] == epoch and session != authority['session']):
                raise HostConflict('collector authority is not current or pinned')
            if authority['epoch'] > epoch:
                for entry in self._commands("state IN ('received','claim_pending','claimed','executing')"):self._hold(entry,'collector_authority_changed')
                self.set('epoch',authority['epoch']); self.set('session',authority['session'])
            for event in sent['receipts']:
                stored = self.db.execute('SELECT payload FROM outbox WHERE event_id=?',(event['event_id'],)).fetchone()
                if stored is None or wire.digest(json.loads(stored[0])) != wire.digest(event):raise HostConflict('receipt acknowledgement identity conflict')
                self.db.execute('UPDATE outbox SET acked=1 WHERE event_id=?',(event['event_id'],))
            for event_id in sent['ack_seen']:
                self.db.execute('DELETE FROM outbox WHERE event_id=? AND acked=1',(event_id,))
            self._accept_dispositions(ack.get('dispositions',[]))
            if ack.get('acknowledged_dispositions',[])!=sent.get('disposition_seen',[]):raise HostConflict('disposition confirmation does not match sent batch')
            for item in sent.get('disposition_seen',[]):
                self.db.execute('UPDATE commands SET disposition_confirmed=1 WHERE id=?',(item['command_id'],))
                self.db.execute('DELETE FROM terminal_tombstones WHERE command_id=? AND disposition_id=?',(item['command_id'],item['disposition_id']))
            self.db.execute("DELETE FROM commands WHERE state='released' AND disposition_confirmed=1 AND NOT EXISTS (SELECT 1 FROM outbox WHERE command_id=commands.id)")
            for command in ack['commands']:self._receive(command,authority)
        return ack

    def _receive(self,command,authority):
        command = wire.command(command); identity = self.binding.wire(); identity.pop('resources')
        if command['owner'] != identity or command['authority'] != authority or not self.binding.permits(command['resource']):
            raise HostConflict('offered command does not match current owner authority')
        if self.command_validator is not None:self.command_validator(command)
        hashed = wire.digest(command)
        old = self.db.execute('SELECT hash FROM commands WHERE id=?',(command['command_id'],)).fetchone()
        if old:
            if old[0] != hashed:raise HostConflict('command ID reused with changed identity or content')
            return
        if self.db.execute('SELECT 1 FROM terminal_tombstones WHERE command_id=?',(command['command_id'],)).fetchone():
            raise HostConflict('command ID already has a terminal tombstone')
        resource = command['resource']['uuid']
        fence = self.db.execute('SELECT value FROM fences WHERE resource=?',(resource,)).fetchone()
        if fence and command['resource_fence'] <= fence[0]:raise HostConflict('resource command fence regressed')
        if self.db.execute("SELECT 1 FROM commands WHERE resource=? AND state IN ('received','claim_pending','claimed','executing','owner_reported','held')",(resource,)).fetchone():
            raise HostConflict('resource has unresolved owner work')
        self.db.execute("INSERT INTO commands VALUES (?,?,?,?,?,?,0,'{}','{}','{}',0)",(command['command_id'],resource,command['resource']['name'],'received',wire.encoded(command),hashed))
        self.db.execute('INSERT INTO fences VALUES (?,?) ON CONFLICT(resource) DO UPDATE SET value=excluded.value',(resource,command['resource_fence']))
        self._event(command,'received',{})
        self._bounds(admission=True)

    @contextmanager
    def intent_exclusion(self,*,blocking=True):
        """Advisory exclusion; a busy agent observation emits incomplete facts instead (the native owner's own
        observation no longer needs its physical lock).

        Reentrant within one thread. No SQLite transaction spans a subprocess.
        """
        if not self.intent_lock.acquire(blocking=blocking):raise IntentBusy('owner resource intent is active')
        try:
            if getattr(self.intent_local,'active',False):
                yield
                return
            fd=os.open(str(self.path)+'.intent.lock',os.O_CREAT | os.O_RDWR | getattr(os,'O_NOFOLLOW',0),0o600)
            try:
                info=os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode & 0o077 or info.st_nlink!=1:
                    raise HostConflict('owner intent lock is not private')
                try:fcntl.flock(fd,fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
                except BlockingIOError:raise IntentBusy('owner resource intent is active') from None
                self.intent_local.active=True
                try:yield
                finally:self.intent_local.active=False
            finally:os.close(fd)
        finally:self.intent_lock.release()

    @contextmanager
    def resource_intent(self,name,action):
        """Host-wide conservative exclusion; a mutable VM name grants no bypass.

        A later identity-resolving executor may narrow this to verified UUIDs.
        Until then, any unresolved guarded work blocks legacy start/resume and
        a manual drain holds all unexecuted/uncertain guarded work on this host.
        """
        with self.intent_exclusion():
            with self.transaction():
                entries = self._commands("state IN ('received','claim_pending','claimed','executing','owner_reported','held')")
                if entries and action != 'drain':raise HostConflict('resource has unresolved guarded intent')
                if action == 'drain':
                    for entry in entries:self._hold(entry,'operator_drain')
                self.set('intent_version',wire.integer(self.get('intent_version')+1,'intent version',minimum=0))
            yield


    def command_row(self,command_id):
        cursor=self.db.execute('SELECT * FROM commands WHERE id=?',(command_id,)); value=cursor.fetchone()
        if value is None:raise HostConflict('owner command history is unavailable')
        return dict(zip((d[0] for d in cursor.description),value))

    def pending(self):
        with self.lock:
            return self._commands("state IN ('received','claim_pending','claimed','executing','owner_reported','held')")

    def _disposition_seen(self):
        result=[]
        for (payload,) in self.db.execute("SELECT disposition_json FROM commands WHERE state='released' AND disposition_confirmed=0 ORDER BY id LIMIT ?",(wire.MAX_RECEIPTS,)):
            value=json.loads(payload)
            result.append({k:value[k] for k in ('disposition_id','command_id','version')})
        for (payload,) in self.db.execute('SELECT payload_json FROM terminal_tombstones ORDER BY command_id LIMIT ?',(wire.MAX_RECEIPTS-len(result),)):
            value=json.loads(payload); result.append({k:value[k] for k in ('disposition_id','command_id','version')})
        return result

    def _unseen_disposition(self,disposition):
        # Within this intact enrollment generation, a fence strictly above the
        # durable high-water mark proves this command was never received here.
        # Persist its terminal identity before acknowledging; no execution path.
        if (disposition['owner_generation']!=self.binding.generation or not self.binding.permits(disposition['resource'])
                or disposition['execution']!='not_executed'):
            raise HostConflict('unseen terminal disposition lacks non-execution identity proof')
        old=self.db.execute('SELECT payload_json FROM terminal_tombstones WHERE command_id=?',(disposition['command_id'],)).fetchone()
        if old:
            if json.loads(old[0])!=disposition:raise HostConflict('unseen terminal disposition changed')
            return
        resource=disposition['resource']['uuid']
        fence=self.db.execute('SELECT value FROM fences WHERE resource=?',(resource,)).fetchone()
        if fence and disposition['resource_fence']<=fence[0]:raise HostConflict('unseen terminal fence conflicts with local history')
        if self.db.execute("SELECT 1 FROM commands WHERE resource=? AND state!='released'",(resource,)).fetchone():
            raise HostConflict('unseen terminal disposition conflicts with unresolved local work')
        self.db.execute('INSERT INTO terminal_tombstones VALUES (?,?,?)',
                        (disposition['command_id'],disposition['disposition_id'],wire.encoded(disposition)))
        self.db.execute('INSERT INTO fences VALUES (?,?) ON CONFLICT(resource) DO UPDATE SET value=excluded.value',
                        (resource,disposition['resource_fence']))

    def _accept_dispositions(self,values):
        for value in values:
            disposition=wire.terminal_disposition(value)
            if not self.db.execute('SELECT 1 FROM commands WHERE id=?',(disposition['command_id'],)).fetchone():
                self._unseen_disposition(disposition); continue
            local=self.command_row(disposition['command_id'])
            command=json.loads(local['envelope'])
            if (disposition['command_hash']!=local['hash'] or disposition['action_id']!=command['action_id']
                    or disposition['owner_generation']!=self.binding.generation
                    or disposition['resource']!=command['resource'] or disposition['resource_fence']!=command['resource_fence']):
                raise HostConflict('terminal disposition differs from local immutable command')
            if local['disposition_json']!='{}':
                if wire.digest(json.loads(local['disposition_json']))!=wire.digest(disposition):raise HostConflict('terminal disposition changed')
                continue
            outcome=json.loads(local['result_json'])
            known=bool(outcome) and outcome.get('outcome') in ('started','already_running','deferred','rejected')
            if disposition['execution']=='not_executed':
                if local['execution_started'] and (not known or outcome.get('external_submission_started') is not False):
                    raise HostConflict('local execution uncertainty cannot be released as non-execution')
            elif not known:raise HostConflict('terminal execution disposition lacks local owner outcome')
            self.db.execute("UPDATE commands SET state='released',disposition_json=?,disposition_confirmed=0 WHERE id=?",
                            (wire.encoded(disposition),command['command_id']))

    def prepare_claim(self,command_id,sent):
        sent=wire.owner_report(sent,self.binding)
        with self.transaction():
            local=self.command_row(command_id); command=json.loads(local['envelope'])
            if local['state'] not in ('received','claim_pending') or local['execution_started']:
                raise HostConflict('command is not eligible for a first live claim')
            if self.command_validator is None:raise HostConflict('no reviewed executor contract is configured')
            self.command_validator(command)
            current=next((r for r in sent['resources'] if r['uuid']==command['resource']['uuid']),None)
            if (not sent['complete'] or current is None or current['paused'] or current['state']!='stopped'
                    or any(current[k]!=command['resource'][k] for k in ('uuid','generation','name'))
                    or sent['sequence']!=self.get('sequence') or command['authority']!={'id':self.authority_id,'epoch':self.get('epoch'),'session':self.get('session')}):
                raise HostConflict('fresh local claim preconditions changed')
            precondition={'version':sent['sequence'],'hash':wire.digest({'owner_agent_id':self.binding.agent_id,
                          'owner_generation':self.binding.generation,'resource':current})}
            if precondition['hash']!=command['precondition']['hash']:raise HostConflict('fresh owner precondition differs from reviewed plan')
            previous=json.loads(local['claim_json'])
            if previous:return previous['request']
            request=wire.claim_request({'protocol_version':wire.VERSION,'request_id':secrets.token_hex(16),'command_id':command_id,
                'command_hash':local['hash'],'authority':command['authority'],'owner_generation':self.binding.generation,
                'boot_id':self.boot_id,'sequence':sent['sequence'],'resource_fence':command['resource_fence'],'precondition':precondition})
            self.db.execute("UPDATE commands SET state='claim_pending',claim_json=? WHERE id=?",
                            (wire.encoded({'request':request,'grant':None,'deadline_monotonic':None,'boot_id':self.boot_id}),command_id))
            return request

    def record_claim(self,command_id,request,value,request_started,now_monotonic):
        grant=wire.claim_grant(value)
        with self.transaction():
            local=self.command_row(command_id); command=json.loads(local['envelope']); pending=json.loads(local['claim_json'])
            if (local['state']!='claim_pending' or local['execution_started'] or pending.get('request')!=request
                    or grant['command_id']!=command_id or grant['command_hash']!=local['hash']
                    or grant['authority']!=command['authority'] or grant['owner_generation']!=self.binding.generation
                    or grant['resource_fence']!=command['resource_fence'] or pending['boot_id']!=self.boot_id):
                raise HostConflict('live claim response differs from pending command')
            deadline=request_started+grant['remaining_milliseconds']/1000
            if not request_started<=now_monotonic<deadline:raise HostConflict('live claim elapsed in transport')
            pending.update(grant=grant,deadline_monotonic=deadline)
            self.db.execute("UPDATE commands SET state='claimed',claim_json=? WHERE id=?",(wire.encoded(pending),command_id))
            return deadline

    def mark_executing(self,command_id,now_monotonic):
        with self.transaction():
            local=self.command_row(command_id); command=json.loads(local['envelope']); claim=json.loads(local['claim_json'])
            if (local['state']!='claimed' or local['execution_started'] or claim.get('boot_id')!=self.boot_id
                    or not now_monotonic<claim.get('deadline_monotonic',0)):
                raise HostConflict('command has no current unused live claim')
            self._event(command,'executing',{'claim_id':claim['grant']['claim_id']})
            self.db.execute("UPDATE commands SET execution_started=1,state='executing' WHERE id=?",(command_id,))
            return command

    def hold(self,command_id,reason):
        with self.transaction():
            local=self.command_row(command_id)
            if local['state'] in ('released','owner_reported'):return
            self._hold((json.loads(local['envelope']),local['state']),reason)

    def record_result(self,command_id,value):
        with self.transaction():
            local=self.command_row(command_id); command=json.loads(local['envelope'])
            outcome=wire.owner_outcome(value,command,command['owner_code_hash'],wire.physical_member(command))
            previous=json.loads(local['result_json'])
            if previous and previous.get('outcome')!='unknown':
                if wire.digest(previous)!=wire.digest(outcome):raise HostConflict('terminal owner outcome changed')
                return
            if local['state']=='released':raise HostConflict('released execution cannot move backwards')
            self.db.execute('UPDATE commands SET result_json=? WHERE id=?',(wire.encoded(outcome),command_id))
            if outcome['outcome']=='unknown':
                self._hold((command,local['state']),'owner_submission_unknown')
            else:
                self._event(command,'owner_reported',{'owner_result':outcome})
                self.db.execute("UPDATE commands SET state='owner_reported' WHERE id=?",(command_id,))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise HostConflict('owner transport redirects are forbidden')


def owner_url(base):
    parsed = urllib.parse.urlsplit(base)
    try:loopback = ipaddress.ip_address(parsed.hostname or '').is_loopback
    except ValueError:loopback = False
    if parsed.scheme not in ('https','http') or (parsed.scheme == 'http' and not loopback) or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('','/'):
        raise HostConflict('owner transport requires verified TLS or literal loopback')
    return base.rstrip('/')


def reviewed_owner_config(config):
    """Validate the host identity and local qualification before opening a journal."""
    value=config['guarded_owner']
    native='physical_host_id' in value
    if native:
        if config.get('role')!='host' or not isinstance(config.get('native_owner'),str) or not Path(config['native_owner']).is_absolute():
            raise HostConflict('native owners require an explicit host role and absolute executable')
    elif config.get('native_owner') is not None or config.get('role','host')!='host' or not config.get('incus_project'):
        raise HostConflict('guarded owners require an Incus host; guests receive no owner credentials')
    wire.fields(value,('binding','authority_id','journal','token_file','physical_host_id' if native else 'incus_member'))
    binding=wire.OwnerBinding.parse(value['binding'])
    if config.get('agent')!=binding.agent_id or config.get('host',config.get('agent'))!=binding.host_id:
        raise HostConflict('guarded owner binding does not match this host agent')
    wire.require(type(value['journal']) is str and Path(value['journal']).is_absolute(),'owner journal path must be absolute')
    member=wire.label(wire.physical_member(value),'physical member')
    if native and member!=binding.host_id:
        raise HostConflict('native physical host differs from authenticated owner')
    url=owner_url(config['collector'])
    token=read_token(value['token_file'])
    from .recovery_contracts import RecoveryRegistry
    registry=RecoveryRegistry(config.get('recovery_resources',[]),wire.OwnerRegistry([(binding.wire(),token)]))
    if (native and not registry.resources or any(('service_runtime' in c.mapping)!=native or wire.physical_member(c.mapping)!=member
            for c in registry.resources.values())):
        raise HostConflict('reviewed resource physical member differs from configured owner')
    return binding,member,url,token,registry


class HostActions:
    def __init__(self,config):
        value=config['guarded_owner']
        self.binding,self.member,self.url,self.token,self.registry=reviewed_owner_config(config)
        self.contract_version=3 if 'physical_host_id' in value else 2
        self.native_intent_local=threading.local() if self.contract_version==3 else None
        self.report_mutex=threading.RLock(); self.worker_mutex=threading.Lock()
        self.last_sent=None
        from .transport import client_context
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect(),
            urllib.request.HTTPSHandler(context=client_context(config.get('collector_ca_file'))))
        self.journal = HostJournal(value['journal'],self.binding,value['authority_id'],command_validator=self.validate_command)

    @contextmanager
    def native_resource_intent(self,name,action):
        """Serialize local controls with both prepared handoff and standalone owner."""
        with self.journal.intent_exclusion():
            if getattr(self.native_intent_local,'active',False):
                with self.journal.resource_intent(name,action):yield
                return
            from .agent_executor import native_lock
            fd=private_file(native_lock(),os.O_RDWR)
            try:
                if os.fstat(fd).st_uid!=0:raise HostConflict('native physical lock must be owned by root')
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:raise IntentBusy('native physical admission is active') from None
                self.native_intent_local.active=True
                try:
                    with self.journal.resource_intent(name,action):yield
                finally:self.native_intent_local.active=False
            finally:os.close(fd)

    def validate_command(self,command):
        contract=self.registry.resources.get(command.get('resource_id'))
        if contract is None or not contract.eligible(int(time.time()),automatic=command.get('origin')=='supervisor'):raise HostConflict('command has no current reviewed manual qualification')
        mapping=contract.mapping
        from .recovery_contracts import command_binding
        if (wire.reviewed_binding(command)!=command_binding(contract) or command['operation']!=mapping.get('operation','start_vm')
                or command['resource']!=mapping['resource']):
            raise HostConflict('command differs from reviewed resource binding')
        return contract

    def push(self,resources,complete,*,executor=None):
        capabilities=['commands_v2','supervisor_commands_v1'] if executor is not None else []
        sent = self.journal.build_report(resources,complete,capabilities,executor=executor)
        request = urllib.request.Request(self.url+'/api/owner/report',data=wire.encoded(sent).encode(),
            headers={'Authorization':'Bearer '+self.token,'Content-Type':'application/json'},method='POST')
        try:
            with self.opener.open(request,timeout=5) as response:
                raw = response.read(wire.MAX_REPORT_BYTES+1)
        except urllib.error.HTTPError as error:
            error.close()
            raise
        accepted=self.journal.accept_ack(sent,wire.decoded(raw))
        self.last_sent=sent
        return accepted

    def claim(self,request):
        message=urllib.request.Request(self.url+'/api/owner/claim',data=wire.encoded(request).encode(),
            headers={'Authorization':'Bearer '+self.token,'Content-Type':'application/json'},method='POST')
        try:
            with self.opener.open(message,timeout=2) as response:raw=response.read(wire.MAX_REPORT_BYTES+1)
        except urllib.error.HTTPError as error:
            error.close(); raise
        return wire.claim_grant(wire.decoded(raw))
