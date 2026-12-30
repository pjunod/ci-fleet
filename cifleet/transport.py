"""Verified TLS only; private credentials never use proxy/redirect fallbacks."""
import grp
import os
from pathlib import Path
import ssl
import stat
import sys
import tempfile
import threading
import time
import urllib.parse


OPERATOR_KEY_GROUP='ci-fleet-operator-https'


def checked_file(path,*,private=False,group=None,maximum=1024*1024):
    """``private`` is True for a file only its owner reads. With ``group`` (a group's name, or its ID) the
    file may also be read, never written, by that one group and by no other: the operator_https key, which
    root hands to the collector's group so a collector that is not root reads it in place
    (docs/mobile/ACCESS.md)."""
    if not isinstance(path,str) or not path:raise ValueError('TLS file path is required')
    expanded=os.path.expandvars(os.path.expanduser(path))
    if not Path(expanded).is_absolute():raise ValueError('TLS file path must be absolute')
    fd=os.open(expanded,os.O_RDONLY|os.O_NONBLOCK|getattr(os,'O_NOFOLLOW',0))
    with os.fdopen(fd,'rb') as source:
        info=os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0,os.geteuid())
                or info.st_mode & (0o027 if group is not None else 0o077 if private else 0o022)
                or group is not None and info.st_mode & 0o040 and info.st_gid!=_group_id(group)):
            raise ValueError('TLS file must be owned, regular and protected')
        data=source.read(maximum+1)
    if not data or len(data)>maximum:raise ValueError('TLS file exceeds bound or is empty')
    return expanded,data


def _group_id(group):
    """The ID of the group a key may be read by; None, which no file's group equals, when the host has no such group."""
    if type(group) is int:return group
    try:return grp.getgrnam(group).gr_gid
    except KeyError:return None


def shipped_file(path,*,maximum=64*1024):
    """A bounded regular file from the install bundle (no owner or mode rule: see sync_tls_dropin)."""
    fd=os.open(path,os.O_RDONLY|os.O_NONBLOCK|getattr(os,'O_NOFOLLOW',0))
    with os.fdopen(fd,'rb') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):raise ValueError('install template must be a regular file')
        data=source.read(maximum+1)
    if not data or len(data)>maximum:raise ValueError('install template exceeds bound or is empty')
    return data


def client_context(ca_file=None):
    if ca_file is None:return ssl.create_default_context()
    _,data=checked_file(ca_file)
    return ssl.create_default_context(cadata=data.decode('ascii'))


def _server_files(config,key_group=None):
    if type(config) is not dict or set(config)!={'certificate_file','private_key_file','client_url'}:
        raise ValueError('TLS config requires certificate_file, private_key_file and client_url')
    url=urllib.parse.urlsplit(config['client_url'])
    if (url.scheme!='https' or not url.hostname or url.username or url.password or url.query or url.fragment or url.path not in ('','/')):
        raise ValueError('TLS client URL must be an HTTPS origin matching the certificate')
    certificate,pem=checked_file(config['certificate_file'])
    key,_=checked_file(config['private_key_file'],private=True,group=key_group)
    return certificate,key,pem


def server_context(config,*,key_group=None):
    if config is None:return None
    certificate,key,_=_server_files(config,key_group)
    return _loaded(certificate,key)


def _loaded(certificate,key):
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version=ssl.TLSVersion.TLSv1_2
    def reject_password():raise ValueError('TLS key must be supplied unencrypted through private credentials')
    context.load_cert_chain(certificate,key,password=reject_password)
    return context


class ReloadingServerContext:
    """A listener's TLS context, loaded again when its certificate or key file is replaced.

    ``current()`` is asked for each new connection. It stats the two files; when either is another
    file than the one loaded (inode, size or times), the pair is loaded into a fresh context that
    replaces the old one in a single assignment. Connections already open keep the context they were
    accepted on. A pair that does not load (a key that is not the certificate's, a file missing or
    unprotected) leaves the context being served in place and is said by ``status()``, which
    ``/healthz`` carries; it is tried again when the files next change. Nothing restarts.

    ``/healthz`` is read without a credential, so ``status()`` says only that the pair was refused and
    since when. Why (a path, what OpenSSL made of the file) goes to the collector's log, once for each
    refused pair."""

    NOT_LOADED='the certificate and key on disk were refused; the reason is in the collector log'

    def __init__(self,config,*,key_group=None,clock=time.time,log=None):
        self._config,self._key_group,self._clock=config,key_group,clock
        self._log=log or (lambda line:print(line,file=sys.stderr,flush=True))
        self._lock=threading.Lock()
        self._paths=_server_files(config,key_group)[:2]  # validates the config; raises as server_context does
        seen=self._signature()
        certificate,key,pem=_server_files(config,key_group)
        self._context=_loaded(certificate,key)
        # Replaced while it was read: not known to be the pair now on disk, so look again at the next connection.
        self._seen=seen if seen==self._signature() else None
        self._serving={'sha256':_fingerprint(pem),'loaded_at':int(clock())}
        self._error=None

    def _signature(self):
        found=[]
        for path in self._paths:
            try:info=os.stat(path,follow_symlinks=False)
            except OSError as error:found.append((path,type(error).__name__))
            else:found.append((info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns))
        return tuple(found)

    def current(self):
        if self._signature()!=self._seen:self._reload()
        return self._context

    def _reload(self):
        with self._lock:
            before=self._signature()
            if before==self._seen:return
            try:
                certificate,key,pem=_server_files(self._config,self._key_group)
                context,error=_loaded(certificate,key),None
            except (ValueError,OSError) as failure:  # ssl.SSLError is an OSError
                context,error=None,f'{type(failure).__name__}: {failure}'
            if self._signature()!=before:return  # mid-replacement: judge the pair once it is still
            self._seen=before
            if context is None:
                self._error={'error':self.NOT_LOADED,'since':int(self._clock())}
                self._log(f'operator_https: the certificate and key on disk were not loaded; still serving {self._serving["sha256"]}: {error}')
            else:
                self._context=context
                self._serving={'sha256':_fingerprint(pem),'loaded_at':int(self._clock())}
                self._error=None

    def status(self):
        """What is served, and why the pair on disk is not it when it is not."""
        self.current()
        with self._lock:
            if self._error is None:return {'certificate':'current',**self._serving}
            return {'certificate':'stale',**self._serving,'not_loaded':dict(self._error)}


def _fingerprint(pem):
    """SHA-256 of the leaf certificate, as ``openssl x509 -noout -fingerprint -sha256`` prints it without colons."""
    import hashlib
    text=pem.decode('ascii')
    end=text.index('-----END CERTIFICATE-----')+len('-----END CERTIFICATE-----')
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(text[text.index('-----BEGIN CERTIFICATE-----'):end])).hexdigest()


def sync_tls_dropin(target,template,enabled,*,apply=False):
    """Converge only exact installer-managed content; preserve custom files.

    The template is shipped code in the install bundle, which root already
    executes from wherever it was unpacked (a user-owned temp directory on a
    remote install), so it is read as code. Ownership and mode are enforced on
    the installed drop-in, where they protect something."""
    target=Path(target);managed=shipped_file(str(template))
    if target.exists() or target.is_symlink():
        _,current=checked_file(str(target))
        if current!=managed:raise ValueError('custom TLS drop-in requires operator reconciliation before installation')
    if not apply:return
    if not enabled:
        if target.exists():target.unlink()
        return
    target.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.tls-',dir=str(target.parent))
    try:
        with os.fdopen(fd,'wb') as output:
            os.fchmod(output.fileno(),0o644);output.write(managed);output.flush();os.fsync(output.fileno())
        os.replace(name,target)
    finally:
        if os.path.exists(name):os.unlink(name)


def operator_post(base,path,body,token,*,ca_file=None,maximum=65536):
    """One bounded authenticated request. Caller owns uncertainty/shape semantics."""
    import urllib.error
    import urllib.request
    from . import action_protocol as wire
    from .agent_actions import owner_url
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs):return None
    base=owner_url(base)
    request=urllib.request.Request(base+path,data=wire.encoded(body,maximum).encode(),method='POST',
        headers={'Content-Type':'application/json','Authorization':'token '+token})
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect(),urllib.request.HTTPSHandler(context=client_context(ca_file)))
    try:
        with opener.open(request,timeout=10) as response:raw=response.read(maximum+1)
    except urllib.error.HTTPError as error:
        error.close();raise
    if len(raw)>maximum:raise ValueError('operator response exceeds bound')
    value=wire.decoded(raw,maximum)
    if type(value) is not dict:raise ValueError('operator response must be an object')
    return value
