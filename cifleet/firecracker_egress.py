"""Allowlisted outbound HTTP(S) for a Firecracker guest without a NIC.

The guest has no network interface. A job that must fetch from the internet
reaches a host-side proxy over one fixed vsock port, through the guest's
loopback listener on ``GUEST_PROXY``. The proxy accepts only

- ``CONNECT host:port`` for HTTPS, and
- absolute-URI ``http://host[:port]/...`` requests for plain HTTP,

to hosts on the owner's pinned allowlist, and refuses everything else with a
403. Refusals are logged with the requested host and port only, never request
bytes. The host resolves and connects; the guest never sees an address.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import ipaddress
from itertools import zip_longest
import os
from pathlib import Path
import re
import selectors
import socket
from threading import BoundedSemaphore, Lock, Thread
import time

from socketserver import BaseRequestHandler, UnixStreamServer

from .firecracker_vsock import VSOCK_NAME, _BoundedThreads, _GuestRelay, forward

EGRESS_PORT = 7626
GUEST_PROXY = ("127.0.0.1", 3128)
MAX_HEAD = 8192
HOST = re.compile(r"(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*")


def parse_allowlist(entries) -> frozenset:
    """``host:port`` pairs; a host may start with ``*.`` to allow its subdomains."""
    if not isinstance(entries, (list, tuple)) or len(entries) > 64:
        raise ValueError("egress allowlist must be a list of at most 64 host:port entries")
    allowed = set()
    for entry in entries:
        host, _, port = str(entry).rpartition(":")
        wildcard = host.startswith("*.")
        name = host[2:] if wildcard else host
        if (not HOST.fullmatch(name) or not port.isdigit() or not 1 <= int(port) <= 65535
                or "." not in name or name.rsplit(".", 1)[1].isdigit()):
            # A name needs a dot and a non-numeric TLD; *.tld never matches.
            raise ValueError(f"invalid egress allowlist entry {entry!r}")
        allowed.add((("*." + name) if wildcard else name).lower() + ":" + port)
    return frozenset(allowed)


def allowed(allowlist: frozenset, host: str, port: int) -> bool:
    host = host.lower().rstrip(".")
    if not HOST.fullmatch(host):
        return False
    try:
        ipaddress.ip_address(host)
        return False  # names only: the allowlist never covers a raw address
    except ValueError:
        pass
    if f"{host}:{port}" in allowlist:
        return True
    labels = host.split(".")
    return any(f"*.{'.'.join(labels[index:])}:{port}" in allowlist for index in range(1, len(labels) - 1))


def parse_request(head: bytes):
    """(kind, host, port, rewritten head) for one proxy request, or None.

    ``kind`` is ``connect`` or ``http``. A plain HTTP request is rewritten to
    origin form so the upstream server sees a normal request.
    """
    line, sep, rest = head.partition(b"\r\n")
    if not sep:
        return None
    try:
        method, target, version = line.decode("ascii").split(" ")
    except (UnicodeDecodeError, ValueError):
        return None
    if not version.startswith("HTTP/1."):
        return None
    if method == "CONNECT":
        host, _, port = target.rpartition(":")
        if not port.isdigit():
            return None
        return "connect", host.strip("[]"), int(port), b""
    match = re.fullmatch(r"http://([^/:?#]+)(?::(\d{1,5}))?(/[!-~]*)?", target)
    if not match or not re.fullmatch(r"[A-Z]{3,10}", method):
        return None
    host, port, path = match[1], int(match[2] or 80), match[3] or "/"
    return "http", host, port, f"{method} {path} {version}\r\n".encode() + rest


def connect_public(host: str, port: int):
    """Connect only to a globally routable address the name resolves to.

    An allowlisted name that resolves to loopback, a private LAN, the tailnet
    or link-local space must not let a guest reach host-local services.
    """
    try:
        answers = socket.getaddrinfo(host.rstrip(".") + ".", port, type=socket.SOCK_STREAM)
    except OSError:
        return None
    public = []
    for family, kind, protocol, _, address in answers:
        ip = ipaddress.ip_address(address[0])
        if ip.is_global and ip not in TAILNET and ip not in NAT64:
            public.append((family, kind, protocol, address))
    return _first_to_answer(_alternate_families(public))


def _alternate_families(addresses: list) -> list:
    """Take IPv6 and IPv4 in turn, each in the resolver's order, so a host whose
    IPv6 goes nowhere reaches IPv4 second however many IPv6 answers there are."""
    families = {}
    for address in addresses:
        families.setdefault(address[0], []).append(address)
    return [one for turn in zip_longest(*families.values()) for one in turn if one is not None]


def _first_to_answer(addresses: list):
    """The first connection to succeed, or None.

    Addresses are tried in order. The next one starts when an attempt fails, or
    after ``CONNECT_STAGGER_SECONDS`` without an answer, while the earlier ones
    keep their full ``CONNECT_SECONDS``. A client such as curl allows about 5 s
    for the whole connect, so one silent address must not hold up the rest.
    """
    waiting = list(addresses)
    deadlines = {}  # open attempt -> when it is given up
    next_start = 0.0
    with selectors.DefaultSelector() as ready:
        def drop(candidate):
            ready.unregister(candidate)
            del deadlines[candidate]
            candidate.close()

        try:
            while waiting or deadlines:
                now = time.monotonic()
                for candidate in [one for one, deadline in deadlines.items() if deadline <= now]:
                    drop(candidate)
                if waiting and len(deadlines) < CONNECT_ATTEMPTS and (not deadlines or now >= next_start):
                    family, kind, protocol, address = waiting.pop(0)
                    try:
                        candidate = socket.socket(family, kind, protocol)
                    except OSError as error:
                        if error.errno in (errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT):
                            continue  # this host has no such address family
                        raise  # out of descriptors or memory: not the address's fault
                    try:
                        candidate.setblocking(False)
                        if candidate.connect_ex(address) not in (0, errno.EINPROGRESS):
                            candidate.close()
                            continue
                        ready.register(candidate, selectors.EVENT_WRITE)
                    except BaseException:
                        candidate.close()
                        raise
                    deadlines[candidate] = now + CONNECT_SECONDS
                    next_start = now + CONNECT_STAGGER_SECONDS
                if not deadlines:
                    continue
                wake = min(deadlines.values())
                if waiting and len(deadlines) < CONNECT_ATTEMPTS:
                    wake = min(wake, next_start)
                for key, _ in ready.select(max(0, wake - time.monotonic())):
                    candidate = key.fileobj
                    if candidate.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                        drop(candidate)
                        next_start = 0.0
                        continue
                    ready.unregister(candidate)
                    del deadlines[candidate]
                    candidate.settimeout(CONNECT_SECONDS)
                    return candidate
        finally:
            for candidate in deadlines:
                candidate.close()
    return None


# How long one address may take to answer; also the connected socket's timeout.
CONNECT_SECONDS = 10
# Eight addresses (static.crates.io has had four IPv4 and four IPv6) all start within 2 s.
CONNECT_STAGGER_SECONDS = 0.25
# Attempts open at once for one stream, so 64 streams stay under 1024 descriptors.
# A ninth address waits for one of them to fail or run out of time.
CONNECT_ATTEMPTS = 8
TAILNET = ipaddress.ip_network("100.64.0.0/10")
NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _refuse(stream: socket.socket, status: str):
    try:
        stream.sendall(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
    except OSError:
        pass


class _EgressRequest(BaseRequestHandler):
    def handle(self):
        stream = self.request
        try:
            stream.settimeout(20)
            head = b""
            while b"\r\n\r\n" not in head and len(head) <= MAX_HEAD:
                chunk = stream.recv(MAX_HEAD + 1 - len(head))
                if not chunk:
                    return
                head += chunk
            request = parse_request(head) if len(head) <= MAX_HEAD else None
            if request is None:
                _refuse(stream, "400 Bad Request")
                return
            kind, host, port, rewritten = request
            if not allowed(self.server.allowlist, host, port):
                # Only well-formed names are recorded, never guest bytes.
                self.server.note_refusal(f"{host.lower()}:{port}" if HOST.fullmatch(host) else f"<invalid>:{port}")
                _refuse(stream, "403 Forbidden")
                return
            upstream = connect_public(host, port)
            if upstream is None:
                self.server.note_refusal(f"{host.lower()}:{port} (not public)")
                _refuse(stream, "502 Bad Gateway")
                return
            with upstream:
                if kind == "connect":
                    stream.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    tail = head.partition(b"\r\n\r\n")[2]
                    if tail:
                        upstream.sendall(tail)
                else:
                    upstream.sendall(rewritten)
                forward(stream, upstream)
        except OSError:
            pass


MAX_REFUSALS = 10


EGRESS_CONNECTIONS = 64


class _HostEgress(_BoundedThreads, UnixStreamServer):
    def __init__(self, address, allowlist, refusals: list):
        self.allowlist = allowlist
        self.refusals = refusals
        self.refusal_lock = Lock()
        super().__init__(address, None)
        self.RequestHandlerClass = _EgressRequest
        # Image pulls and dependency fetches open many streams at once.
        self.connections = BoundedSemaphore(EGRESS_CONNECTIONS)

    def handle_no_slot(self):
        super().handle_no_slot()
        marker = f"<all {EGRESS_CONNECTIONS} streams in use>"
        with self.refusal_lock:
            if marker not in self.refusals:  # kept even when the list of names is full
                self.refusals.append(marker)

    def note_refusal(self, target: str):
        # The receipt names refused destinations; never request bytes.
        with self.refusal_lock:
            if target not in self.refusals and len(self.refusals) < MAX_REFUSALS and len(target) <= 160:
                self.refusals.append(target)


@contextmanager
def host_egress(jail_root: Path, allowlist: frozenset, *, uid: int, gid: int):
    """Serve the guest's egress port inside this lease's jail; a no-op without an allowlist.

    Yields the list of refused ``host:port`` destinations, for the receipt.
    """
    refusals: list = []
    if not allowlist:
        yield refusals
        return
    path = jail_root / f"{VSOCK_NAME}_{EGRESS_PORT}"
    if len(os.fsencode(path)) > 107:
        raise ValueError("Firecracker socket path is too long")
    with _HostEgress(str(path), allowlist, refusals) as server:
        try:
            os.chown(path, uid, gid)
            os.chmod(path, 0o600)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                yield refusals
            finally:
                server.shutdown()
                thread.join()
        finally:
            path.unlink()


def guest_egress():
    """The guest's loopback proxy listener, joined to the host's egress port."""
    def connect():
        upstream = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        try:
            upstream.settimeout(10)
            upstream.connect((socket.VMADDR_CID_HOST, EGRESS_PORT))
            return upstream
        except BaseException:
            upstream.close()
            raise

    relay = _GuestRelay(GUEST_PROXY, connect)
    relay.connections = BoundedSemaphore(EGRESS_CONNECTIONS)
    return relay
