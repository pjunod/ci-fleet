"""Fixed-endpoint Forgejo transport for a Firecracker guest without a NIC."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import selectors
import socket
from socketserver import BaseRequestHandler, TCPServer, ThreadingMixIn, UnixStreamServer
from threading import BoundedSemaphore, Event, Thread
import time

from .firecracker_tunnel import ForgeTunnel


FORGE_PORT = 7624
CONTROL_PORT = 7625
VSOCK_NAME = "vs"
# Concurrent streams per relay. docker fetches every layer of an image at
# once (plurx-ci has 20), so a relay must hold more than one image's worth.
MAX_CONNECTIONS = 64
# A stream beyond the limit waits this long for a slot before it is closed;
# closing at once made docker abandon a whole pull on one EOF.
SLOT_WAIT_SECONDS = 15
# An open stream may be quiet this long: a keep-alive client, or a slow answer.
IDLE_SECONDS = 120
# Once one side has closed, the stream ends after this much quiet. Firecracker
# never passes a guest's half-close to the host (it closes the host's socket
# only when the guest closes the whole stream), so waiting for the other side
# to finish would hold a slot in both relays for IDLE_SECONDS per closed client.
HALF_CLOSED_SECONDS = 2


def forward(source: socket.socket, destination: socket.socket):
    """Relay byte streams until both sides close, or the stream goes quiet.

    A client that closes only its sending side still gets an answer, as long as
    the answer never pauses for ``HALF_CLOSED_SECONDS``."""
    with selectors.DefaultSelector() as ready:
        for reader, writer in ((source, destination), (destination, source)):
            writer.settimeout(20)
            ready.register(reader, selectors.EVENT_READ, writer)
        while ready.get_map():
            both_open = len(ready.get_map()) == 2
            events = ready.select(timeout=IDLE_SECONDS if both_open else HALF_CLOSED_SECONDS)
            if not events:
                return
            for key, _ in events:
                data = key.fileobj.recv(65536)
                if data:
                    key.data.sendall(data)
                else:
                    ready.unregister(key.fileobj)
                    key.data.shutdown(socket.SHUT_WR)


class _ForwardRequest(BaseRequestHandler):
    def handle(self):
        try:
            with self.server.connect_upstream() as upstream:
                forward(self.request, upstream)
        except OSError:
            # A failed stream closes both ends. Never log request bytes.
            pass


class _BoundedThreads(ThreadingMixIn):
    daemon_threads = True
    # Streams that wait for a slot queue in the kernel, not in a thread.
    request_queue_size = MAX_CONNECTIONS

    def __init__(self, address, connect_upstream):
        self.connections = BoundedSemaphore(MAX_CONNECTIONS)
        self.connect_upstream = connect_upstream
        self.closing = Event()
        # Streams closed unserved because no slot came free, for the receipt.
        self.refused = 0
        super().__init__(address, _ForwardRequest)

    def shutdown(self):
        # A stream waiting for a slot holds the accept loop; release it first.
        self.closing.set()
        super().shutdown()

    def _wait_for_slot(self) -> bool:
        deadline = time.monotonic() + SLOT_WAIT_SECONDS
        while not self.closing.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            if self.connections.acquire(timeout=min(0.1, left)):
                return True
        return False

    def handle_no_slot(self):
        """Record a stream that is closed unserved. Runs only in the accept loop."""
        self.refused += 1

    def process_request(self, request, client_address):
        if not self._wait_for_slot():
            if not self.closing.is_set():
                self.handle_no_slot()
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()


class _HostRelay(_BoundedThreads, UnixStreamServer):
    pass


class _GuestRelay(_BoundedThreads, TCPServer):
    pass


@contextmanager
def host_relay(jail_root: Path, tunnel: ForgeTunnel, *, uid: int, gid: int):
    """Listen only inside this lease's jail, with one fixed upstream. Yields the relay."""
    path = jail_root / f"{VSOCK_NAME}_{FORGE_PORT}"
    if len(os.fsencode(path)) > 107:
        raise ValueError("Firecracker socket path is too long")
    with _HostRelay(str(path), lambda: tunnel.connect(5)) as server:
        try:
            os.chown(path, uid, gid)
            os.chmod(path, 0o600)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                yield server
            finally:
                server.shutdown()
                thread.join()
        finally:
            path.unlink()


def guest_relay(endpoint: tuple[str, int]):
    """Bind the guest's loopback alias for Forgejo to a single host vsock port."""
    def connect():
        upstream = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        try:
            upstream.settimeout(5)
            upstream.connect((socket.VMADDR_CID_HOST, FORGE_PORT))
            return upstream
        except BaseException:
            upstream.close()
            raise

    return _GuestRelay(endpoint, connect)
