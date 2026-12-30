"""Pinned Linux owner invocation and bounded structured receipts.

This module does not admit commands. The host journal must commit executing
under a live collector claim before calling it. Uncertainty never retries.
"""
import hashlib
import json
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import sys
import threading
import time

from . import action_protocol as wire

MAX_OWNER_BYTES = 65536
# describe() is pure for one verified inode: its validated contract is reused for
# this long instead of spawning an interpreter every owner report (idle CPU).
DESCRIBE_TTL_SECONDS = 300
_DESCRIBED = {}
_DESCRIBED_LOCK = threading.Lock()
MAX_CODE_BYTES = 512*1024


class OwnerUncertain(RuntimeError):
    pass


STOP_SECONDS = 2


def stop_group(process):
    """Kill and reap our own child, started as the leader of its own process group.

    macOS answers EPERM, not success, for a group whose processes have all exited and
    wait to be reaped. So a refusal counts as stopped only once the child is reaped and
    nothing is left in its group. Anything else may still run, and is uncertain.
    """
    refused=None
    try:os.killpg(process.pid,signal.SIGKILL)
    except ProcessLookupError:pass
    except PermissionError as error:
        if process.returncode is not None:raise  # already reaped: the group may be another's by now
        refused=error
    try:process.wait(timeout=STOP_SECONDS)
    except subprocess.TimeoutExpired as error:
        raise OwnerUncertain('owner process was not stopped and may still run') from (refused or error)
    if refused is None:return
    try:os.killpg(process.pid,0)
    except ProcessLookupError:return
    except PermissionError:pass
    raise OwnerUncertain('owner process group was not stopped and may still run') from refused


def bounded_process(argv,*,pass_fds=(),timeout=180,maximum=MAX_OWNER_BYTES):
    process = subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                               pass_fds=pass_fds,start_new_session=True)
    output=bytearray(); deadline=time.monotonic()+timeout
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout,selectors.EVENT_READ)
            while selector.get_map():
                remaining=deadline-time.monotonic()
                if remaining<=0:raise OwnerUncertain('owner response deadline exceeded')
                for key,events in selector.select(min(0.2,remaining)):
                    chunk=os.read(key.fileobj.fileno(),4096)
                    if not chunk:selector.unregister(key.fileobj); continue
                    output.extend(chunk)
                    if len(output)>maximum:raise OwnerUncertain('owner response exceeds byte bound')
        return process.wait(timeout=max(0.01,deadline-time.monotonic())),bytes(output)
    except BaseException:
        stop_group(process)
        raise
    finally:
        if process.stdout is not None:process.stdout.close()


# The native owner (contract 3) runs on Linux (systemd) and macOS (launchd, Lima). macOS has no
# /proc and keeps /var under /private, so the descriptor path and the physical lock differ.
NATIVE_PLATFORMS = ('linux', 'darwin')


def fd_dir():
    return '/dev/fd/' if sys.platform == 'darwin' else '/proc/self/fd/'


def native_operations():
    # macOS also starts Lima VMs (start_vm + lima, cifleet/action_protocol.runtime_operation).
    return {'linux': ['start_service'], 'darwin': ['start_service', 'start_vm']}.get(sys.platform, [])


def native_lock():
    return ('/private/var/lib/ci-fleet-native-owner/admission.lock' if sys.platform == 'darwin'
            else '/var/lib/ci-fleet-native-owner/admission.lock')


def _validate_contract(value, version=2, operation=None):
    if version == 3:
        wire.fields(value, ('version','operations','identity_admission','shared_admission_lock',
                            'monotonic_authorization','durable_inflight','code_hash_guard'))
        if (type(value['version']) is not int or value['version'] != 3
                or value['operations'] != native_operations()
                or operation is not None and operation not in value['operations']
                or type(value['identity_admission']) is not int or value['identity_admission'] != 1
                or value['shared_admission_lock'] != native_lock()
                or any(value[k] is not True for k in ('monotonic_authorization','durable_inflight','code_hash_guard'))):
            raise OwnerUncertain('installed native owner contract is unsupported')
        return value
    wire.fields(value,('version','operation','identity_admission','shared_admission_lock','monotonic_authorization',
                       'durable_inflight','code_hash_guard'))
    if (value['version']!=2 or value['operation']!='start_vm' or value['identity_admission']!=1
            or value['shared_admission_lock']!='/var/lib/plurx-runner-watchdog/admission.lock'
            or value['monotonic_authorization'] is not True or value['durable_inflight'] is not True
            or value['code_hash_guard'] is not True):
        raise OwnerUncertain('installed owner contract is unsupported')
    return value


class PinnedWatchdog:
    def __init__(self,path,expected_hash,expected_member,*,capture=bounded_process,contract_version=2):
        if contract_version not in (2,3):raise OwnerUncertain('unsupported owner version')
        self.contract_version=contract_version
        self.expected_hash=wire.fingerprint(expected_hash); self.expected_member=wire.label(expected_member,'physical Incus member'); self.capture=capture; self.fd=None
        fd=os.open(str(path),os.O_RDONLY | os.O_NONBLOCK | getattr(os,'O_NOFOLLOW',0))
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode & 0o022:
                raise OwnerUncertain('installed owner must be an owned non-writable regular file')
            source=os.read(fd,MAX_CODE_BYTES+1)
            if len(source)>MAX_CODE_BYTES or hashlib.sha256(source).hexdigest()!=self.expected_hash:
                raise OwnerUncertain('installed owner code differs from reviewed qualification')
            os.lseek(fd,0,os.SEEK_SET)
            self.fd=fd
        except BaseException:
            os.close(fd); raise

    def close(self):
        if self.fd is not None:os.close(self.fd); self.fd=None

    def __enter__(self):return self
    def __exit__(self,*args):self.close()

    def invoke(self,args,*,timeout=180):
        native=self.contract_version==3 and sys.platform in NATIVE_PLATFORMS
        if not (sys.platform=='linux' or native) or self.fd is None:
            raise OwnerUncertain('guarded execution requires a pinned owner descriptor on a supported platform')
        # Execute exactly the inherited inode already checked above, even if
        # a cooperating installer atomically replaces the published pathname.
        os.lseek(self.fd,0,os.SEEK_SET)
        return self.capture([sys.executable,*(['-I'] if self.contract_version==3 else []),fd_dir()+str(self.fd),*args],pass_fds=(self.fd,),timeout=timeout)

    def _describe_key(self):
        if self.fd is None:return None
        info=os.fstat(self.fd)
        return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,self.expected_hash,sys.executable,self.capture,self.contract_version)

    def describe(self,*,reuse=False,spawn=True):
        # Fresh by default: admission always re-proves the owner. Only an idle
        # periodic report may pass reuse=True to adopt a prior *successful* proof
        # for this exact re-hashed inode/interpreter within the TTL; a failure is
        # never cached and an old success is never consulted without reuse.
        key=self._describe_key(); now=time.monotonic()
        if reuse and key is not None:
            with _DESCRIBED_LOCK:
                cached=_DESCRIBED.get(key)
                if cached is not None and 0<=now-cached[0]<DESCRIBE_TTL_SECONDS:return dict(cached[1])
        if not spawn:raise OwnerUncertain('owner proof deferred during live admission')
        try:
            code,raw=self.invoke(['--describe-owner-contract'],timeout=5)
            value=wire.decoded(raw,16384)
            if code:raise OwnerUncertain('installed owner contract is unsupported')
            _validate_contract(value,self.contract_version)
        except BaseException:
            # Any fresh failure also withdraws a prior success, so idle reports
            # cannot keep advertising an owner that admission just failed to prove.
            with _DESCRIBED_LOCK:_DESCRIBED.clear()
            raise
        if key is not None:
            with _DESCRIBED_LOCK:
                _DESCRIBED.clear(); _DESCRIBED[key]=(now,dict(value))
        return value

    def invalidate_description(self):
        # A new child proof failure withdraws idle evidence just like describe().
        with _DESCRIBED_LOCK:_DESCRIBED.clear()

    def prepare(self,command):
        from .prepared_owner import PreparedOwner
        return PreparedOwner(self,command)

    def _arguments(self,command):
        native='physical_host_id' in command
        if native != (self.contract_version==3):
            raise OwnerUncertain('owner version differs from command')
        if native:
            if command['owner_code_hash']!=self.expected_hash or wire.physical_member(command)!=self.expected_member:
                raise OwnerUncertain('native owner differs from command')
            return ['--resource',command['resource']['name'],'--expected-resource-uuid',command['resource']['uuid'],
                    '--expected-resource-generation',command['resource']['generation'],'--expected-owner-sha256',self.expected_hash,
                    '--guarded-command-id',command['command_id'],'--guarded-command-hash',wire.digest(command),
                    '--operation',command['operation'],'--runtime-kind',command['runtime_kind'],
                    '--physical-host-id',command['physical_host_id'],'--contract-hash',command['contract_hash']]
        return ['--vm',command['resource']['name'],'--expected-instance-uuid',command['resource']['uuid'],
                '--expected-instance-generation',command['resource']['generation'],
                '--expected-owner-sha256',self.expected_hash,
                '--guarded-command-id',command['command_id'],'--guarded-command-hash',wire.digest(command)]

    def _result(self,code,raw,command):
        result=owner_result(wire.decoded(raw,MAX_OWNER_BYTES),command,self.expected_hash,self.expected_member)
        if code and result['outcome'] not in ('rejected','unknown'):
            raise OwnerUncertain('owner exit status contradicts its structured outcome')
        return result

    def execute(self,command,deadline):
        command=wire.command(command)
        if self.contract_version==3:_validate_contract(self.describe(),3,command['operation'])
        if time.monotonic()>=deadline:raise OwnerUncertain('live claim elapsed before owner invocation')
        code,raw=self.invoke(self._arguments(command)+['--authorization-deadline-monotonic',str(deadline)])
        return self._result(code,raw,command)


def owner_result(value,command,expected_hash,expected_member):
    native='physical_host_id' in command
    wire.fields(value,('finished','host','recovered','errors','deferred','owner_contract','operation','outcome',
                       'expected_resource','observed_resource','command_id','command_hash','owner_code_hash',
                       'external_submission_started') + (('physical_host_id','runtime_kind') if native else ()))
    wire.integer(value['finished'],'owner observation time',minimum=0)
    wire.require(wire.label(value['host'],'owner host')==expected_member,'owner result physical member differs from qualification')
    wire.require(type(value['owner_contract']) is int and value['owner_contract']==(3 if native else 2) and value['operation']==(command['operation'] if native else 'start_vm'),'unsupported owner result')
    wire.require(value['command_id']==command['command_id'] and value['command_hash']==wire.digest(command)
                 and value['owner_code_hash']==expected_hash,'owner result differs from approved command')
    expected=wire.resource(value['expected_resource'])
    observed=None if value['observed_resource'] is None else wire.resource(value['observed_resource'])
    wire.require(expected==command['resource'],'owner expected identity differs from command')
    outcome=value['outcome']; submitted=value['external_submission_started']
    wire.require(outcome in ('started','already_running','deferred','rejected','unknown') and type(submitted) is bool,'invalid owner outcome')
    detail={}
    for key in ('recovered','errors','deferred'):
        wire.require(type(value[key]) is list and len(value[key])<=8 and all(type(v) is str for v in value[key]),'invalid bounded owner detail')
        detail[key]=[v[:300] for v in value[key]]
    if outcome in ('started','already_running'):
        wire.require(observed==expected and not detail['errors'],'owner success identity or error conflict')
        wire.require(submitted==(outcome=='started'),'owner outcome and external submission conflict')
    if outcome in ('deferred','rejected','already_running'):
        wire.require(not submitted and not detail['recovered'],'non-execution result contains external effect')
    if outcome=='deferred':wire.require(bool(detail['deferred']) and not detail['errors'],'invalid deferred outcome')
    if outcome=='rejected':wire.require(bool(detail['errors']),'missing owner rejection')
    result={'host':expected_member,'owner_contract':value['owner_contract'],'operation':value['operation'],'outcome':outcome,'resource':expected,'observed_resource':observed,
            'command_id':command['command_id'],'command_hash':wire.digest(command),'owner_code_hash':expected_hash,
            'external_submission_started':submitted,'detail':detail}
    if native:result.update(physical_host_id=value['physical_host_id'],runtime_kind=value['runtime_kind'])
    return wire.owner_outcome(result,command,expected_hash,expected_member)
