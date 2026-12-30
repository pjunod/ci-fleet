"""One-shot pinned owner, initialized before the short live claim begins."""
import json
import os
import selectors
import subprocess
import sys
import time

from . import action_protocol as wire
from .agent_executor import MAX_OWNER_BYTES, NATIVE_PLATFORMS, OwnerUncertain, _validate_contract, stop_group

# This child loads only the already pinned, reviewed owner. The describe path
# performs no resource reads. All native admission work stays after the frame.
BOOTSTRAP = r'''import contextlib,hashlib,io,json,os,signal,sys,time
fd=int(sys.argv[1]);expected_hash=sys.argv[2];fixed=json.loads(sys.argv[3]);path=('/proc/self/fd/' if sys.platform=='linux' else '/dev/fd/')+str(fd)
with os.fdopen(os.dup(fd),'rb') as source:code=source.read(524289)
if len(code)>524288 or hashlib.sha256(code).hexdigest()!=expected_hash:raise RuntimeError('prepared owner hash mismatch')
namespace={'__name__':'prepared_pinned_owner','__file__':path}
exec(compile(code,path,'exec'),namespace)
sys.argv=[path,'--describe-owner-contract'];output=io.StringIO()
with contextlib.redirect_stdout(output):result=namespace['main']()
if result!=0 or len(output.getvalue())>16384:raise RuntimeError('prepared owner contract failed')
contract=json.loads(output.getvalue())
def expired(*_):raise TimeoutError('prepared owner handoff expired')
signal.signal(signal.SIGALRM,expired);signal.setitimer(signal.ITIMER_REAL,15)
print(json.dumps({'prepared':contract}),flush=True)
raw=sys.stdin.buffer.readline(257)
if not raw.endswith(b'\n') or len(raw)>256 or sys.stdin.buffer.read(1)!=b'':raise RuntimeError('expected exactly one bounded handoff')
def unique(pairs):
 value={}
 for key,item in pairs:
  if key in value:raise ValueError('duplicate handoff key')
  value[key]=item
 return value
frame=json.loads(raw,object_pairs_hook=unique)
if type(frame) is not dict or set(frame)!={'deadline'}:raise RuntimeError('invalid handoff fields')
deadline=frame['deadline']
now=time.monotonic()
if type(deadline) not in (int,float) or not now<deadline<=now+5:raise RuntimeError('expired or overlong handoff')
signal.setitimer(signal.ITIMER_REAL,0)
sys.argv=[path,*fixed,'--authorization-deadline-monotonic',str(deadline)]
raise SystemExit(namespace['main']())
'''


class PreparedOwner:
    def __init__(self,owner,command):
        self.owner=owner; self.command=wire.command(command); self.used=False; self.process=None
        if (self.command['owner_code_hash']!=owner.expected_hash or wire.physical_member(self.command)!=owner.expected_member):
            raise OwnerUncertain('prepared owner differs from command')
        native=owner.contract_version==3 and sys.platform in NATIVE_PLATFORMS
        if not (sys.platform=='linux' or native) or owner.fd is None:
            raise OwnerUncertain('prepared execution requires a pinned owner on a supported platform')
        fixed=owner._arguments(self.command)
        os.lseek(owner.fd,0,os.SEEK_SET)
        try:
            self.process=subprocess.Popen([sys.executable,'-I','-c',BOOTSTRAP,str(owner.fd),owner.expected_hash,json.dumps(fixed)],
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,pass_fds=(owner.fd,),start_new_session=True)
            ready=bytearray();deadline=time.monotonic()+5
            with selectors.DefaultSelector() as selector:
                selector.register(self.process.stdout,selectors.EVENT_READ)
                while not ready.endswith(b'\n'):
                    remaining=deadline-time.monotonic()
                    if remaining<=0:raise OwnerUncertain('prepared owner readiness deadline exceeded')
                    if not selector.select(remaining):continue
                    chunk=os.read(self.process.stdout.fileno(),16385-len(ready))
                    if not chunk:raise OwnerUncertain('prepared owner exited before readiness')
                    ready.extend(chunk)
                    if len(ready)>16384 or b'\n' in ready[:-1]:raise OwnerUncertain('prepared owner readiness exceeds bound')
            value=wire.decoded(bytes(ready),16384);wire.fields(value,('prepared',));_validate_contract(value['prepared'],owner.contract_version,self.command['operation'])
        except BaseException as error:
            owner.invalidate_description();self.close()
            if isinstance(error,Exception):raise OwnerUncertain('prepared owner readiness failed') from error
            raise

    def __enter__(self):return self
    def __exit__(self,*args):self.close()

    def close(self):
        process=self.process
        if process is None:return
        self.process=None
        try:
            if process.poll() is None:stop_group(process)
        finally:
            for stream in (process.stdin,process.stdout):
                if stream is not None and not stream.closed:stream.close()

    def execute(self,command,deadline):
        if wire.command(command)!=self.command:raise OwnerUncertain('prepared command changed before handoff')
        if self.used or self.process is None:raise OwnerUncertain('prepared owner is single use')
        self.used=True
        now=time.monotonic()
        if type(deadline) not in (int,float) or not now<deadline<=now+5:raise OwnerUncertain('live claim expired or overlong before prepared handoff')
        frame=json.dumps({'deadline':deadline},allow_nan=False).encode()+b'\n'
        self.process.stdin.write(frame);self.process.stdin.close()
        output=bytearray();end=time.monotonic()+180
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout,selectors.EVENT_READ)
            while selector.get_map():
                remaining=end-time.monotonic()
                if remaining<=0:raise OwnerUncertain('prepared owner response deadline exceeded')
                for key,_ in selector.select(min(.2,remaining)):
                    chunk=os.read(key.fileobj.fileno(),4096)
                    if not chunk:selector.unregister(key.fileobj);continue
                    output.extend(chunk)
                    if len(output)>MAX_OWNER_BYTES:raise OwnerUncertain('prepared owner response exceeds byte bound')
        code=self.process.wait(timeout=max(.01,end-time.monotonic()))
        return self.owner._result(code,bytes(output),self.command)
