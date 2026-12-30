"""A host's shared cache of immutable Forgejo downloads for its Firecracker guests.

Every one-job VM starts empty, so each one downloads the same CI image and the
same run archive. On a host with a slow path to Forgejo that download, not CPU
or memory, limits the slot. This service takes the place of the ``ssh -L``
socket the guests' relays connect to, and talks to Forgejo through a second
tunnel socket.

It keeps only two kinds of immutable download:

- registry blobs, keyed by their sha256 and stored only once that is verified;
- run artifacts, keyed by what Forgejo reports for this very request (its ID
  and name, modification time and size), because Forgejo looks an artifact up
  by run and name, not by the ID in the URL.

Every use is first authorised by Forgejo with the caller's own request, so a
guest reads nothing here that it could not read there. The cache is filled
only from Forgejo's responses, never from a guest's upload. Anything else, and
anything unexpected, is relayed to Forgejo unchanged.
"""

from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
import hashlib
import http.client
import os
from pathlib import Path
import re
import shutil
import socket
from socketserver import BaseRequestHandler, ThreadingMixIn, UnixStreamServer
import sys
from threading import Condition, Lock, Thread
import time
import urllib.parse

from .firecracker_tunnel import ForgeTunnel
from .firecracker_vsock import forward

BLOB = re.compile(r"/v2/[a-z0-9._/-]+/blobs/sha256:([0-9a-f]{64})")
# Only a query every parser reads alike: Python ends one at "#", and Go drops
# a pair holding ";" or a bad escape, so either could name another artifact here.
ARTIFACT = re.compile(r"/twirp/github\.actions\.results\.api\.v1\.ArtifactService/DownloadArtifact"
                      r"\?(?:[A-Za-z0-9._~=&+-]|%[0-9A-Fa-f]{2})+")
CONTENT_RANGE = re.compile(r"bytes 0-0/([0-9]+)")
MAX_HEAD = 64 * 1024
CHUNK = 1024 * 1024
UPSTREAM_SECONDS = 120
CLIENT_SECONDS = 120
HOP_HEADERS = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "trailer", "upgrade"}


@dataclass(frozen=True)
class Request:
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]
    raw: bytes

    def has(self, name: str) -> bool:
        return any(key.lower() == name for key, _ in self.headers)

    def keep_alive(self) -> bool:
        return not any(key.lower() == "connection" and "close" in value.lower() for key, value in self.headers)

    def closing(self) -> bytes:
        """This request's head, asking Forgejo to close after its response.

        The client then opens a new connection for its next request, so no
        request reaches Forgejo inside a stream this service no longer reads."""
        lines = [line for line in self.raw[:-4].split(b"\r\n")
                 if line.split(b":", 1)[0].strip().lower() not in (b"connection", b"keep-alive", b"proxy-connection")]
        return b"\r\n".join([*lines, b"Connection: close"]) + b"\r\n\r\n"


def parse_head(raw: bytes) -> Request | None:
    """The request in ``raw``, or ``None`` for anything but plain HTTP/1.1."""
    try:
        first, *lines = raw[:-4].decode("ascii").split("\r\n")
        method, target, version = first.split(" ")
    except ValueError:
        return None
    if version != "HTTP/1.1":
        return None
    headers = []
    for line in lines:
        name, colon, value = line.partition(":")
        if not colon or not name or name != name.strip():
            return None
        headers.append((name, value.strip()))
    return Request(method, target, tuple(headers), raw)


@dataclass(frozen=True)
class Item:
    """One authorised download: its cache name, size and response headers."""
    name: str
    size: int
    headers: tuple[tuple[str, str], ...]
    digest: str | None
    modified: str | None


class Fill:
    """One download in progress. Readers follow the file as it grows."""

    def __init__(self, path: Path):
        self.path = path
        self.changed = Condition()
        self.written = 0
        self.state = "starting"  # then streaming, then done or failed

    def update(self, *, written: int | None = None, state: str | None = None):
        with self.changed:
            self.written = self.written if written is None else written
            self.state = state or self.state
            self.changed.notify_all()

    def started(self) -> bool:
        with self.changed:
            self.changed.wait_for(lambda: self.state != "starting")
            return self.state != "failed"

    def beyond(self, position: int) -> int:
        """Bytes readable past ``position``; 0 once the fill failed."""
        with self.changed:
            self.changed.wait_for(lambda: self.written > position or self.state in ("done", "failed"))
            return max(0, self.written - position)


class ForgeCache:
    def __init__(self, directory: Path, connect, *, max_bytes: int, min_free_bytes: int, log=None):
        self.directory = directory
        self.connect = connect
        self.max_bytes = max_bytes
        self.min_free_bytes = min_free_bytes
        self.log = log or (lambda message: None)
        self.lock = Lock()
        self.fills: dict[str, tuple[Fill, int]] = {}
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        for leftover in directory.glob("*.part"):
            leftover.unlink()

    def _ask(self, method: str, request: Request, extra: dict[str, str]):
        """Send the caller's own request upstream; returns the connection and response."""
        connection = http.client.HTTPConnection("forge", timeout=UPSTREAM_SECONDS)
        connection.sock = self.connect()
        try:
            connection.sock.settimeout(UPSTREAM_SECONDS)
            connection.putrequest(method, request.target, skip_host=True, skip_accept_encoding=True)
            for name, value in request.headers:
                if name.lower() not in HOP_HEADERS | {"accept-encoding", "range", "if-range"}:
                    connection.putheader(name, value)
            for name, value in {"Accept-Encoding": "identity", "Connection": "close", **extra}.items():
                connection.putheader(name, value)
            connection.endheaders()
            return connection, connection.getresponse()
        except BaseException:
            connection.close()
            raise

    def authorise(self, request: Request) -> Item | None:
        """What Forgejo says this caller may download now, or ``None`` to relay it."""
        if request.method != "GET" or any(request.has(name) for name in (
                "range", "content-length", "transfer-encoding", "upgrade", "expect",
                "if-none-match", "if-modified-since", "if-match", "if-unmodified-since")):
            return None
        blob = BLOB.fullmatch(request.target)
        if blob:
            connection, response = self._ask("HEAD", request, {})
            with closing(connection):
                length = response.getheader("Content-Length", "")
                if response.status != 200 or not length.isdecimal() or response.getheader("Content-Encoding"):
                    return None
                return Item("blob-" + blob[1], int(length), self._headers(response), blob[1], None)
        if not ARTIFACT.fullmatch(request.target):
            return None
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.target).query, keep_blank_values=True)
        identity = [query.get(name, []) for name in ("artifactID", "artifactName")]
        if any(len(values) != 1 for values in identity):
            return None
        connection, response = self._ask("GET", request, {"Range": "bytes=0-0"})
        with closing(connection):
            total = CONTENT_RANGE.fullmatch(response.getheader("Content-Range", ""))
            modified = response.getheader("Last-Modified")
            if response.status != 206 or not total or not modified or response.getheader("Content-Encoding"):
                return None
            key = "\0".join([identity[0][0], identity[1][0], modified, total[1]])
            return Item("artifact-" + hashlib.sha256(key.encode()).hexdigest(), int(total[1]),
                        self._headers(response), None, modified)

    @staticmethod
    def _headers(response) -> tuple[tuple[str, str], ...]:
        return tuple((name, value) for name, value in response.getheaders()
                     if name.lower() not in HOP_HEADERS | {"content-length", "content-range", "set-cookie", "date"})

    def open(self, item: Item, request: Request):
        """``(file, fill)`` for ``item``; ``fill`` is ``None`` once it is complete.

        Returns ``None`` when it is not cached and there is no room for it."""
        path = self.directory / item.name
        with self.lock:
            try:
                file = path.open("rb")
                if os.fstat(file.fileno()).st_size == item.size:
                    os.utime(path)
                    self.log(f"hit {item.name[:24]} {item.size}")
                    return file, None
                file.close()
                path.unlink()
            except FileNotFoundError:
                pass
            if item.name in self.fills:
                fill, _ = self.fills[item.name]
                self.log(f"join {item.name[:24]} {item.size}")
                return fill.path.open("rb"), fill
            if not self._make_room(item.size):
                self.log(f"no room {item.name[:24]} {item.size}")
                return None
            part = path.with_name(item.name + ".part")
            part.touch(mode=0o600)
            file = part.open("rb")
            fill = Fill(part)
            self.fills[item.name] = fill, item.size
            try:
                Thread(target=self._fill, args=(item, request, fill, path), daemon=True).start()
            except RuntimeError:  # no thread to be had: nobody may wait on this fill
                del self.fills[item.name]
                file.close()
                part.unlink()
                self.log(f"no thread {item.name[:24]}")
                return None
            return file, fill

    def _make_room(self, size: int) -> bool:
        """Evict the least recently used files until ``size`` more bytes fit."""
        pending = sum(expected for _, expected in self.fills.values())
        unwritten = sum(max(0, expected - fill.written) for fill, expected in self.fills.values())
        kept = sorted((entry.stat().st_mtime, entry.stat().st_size, entry)
                      for entry in self.directory.iterdir() if entry.suffix != ".part")
        used = pending + sum(length for _, length, _ in kept)
        free = shutil.disk_usage(self.directory).free - unwritten
        doomed = []
        while used + size > self.max_bytes or free - size < self.min_free_bytes:
            if not kept:
                return False
            _, length, entry = kept.pop(0)
            doomed.append(entry)
            used, free = used - length, free + length
        for entry in doomed:
            entry.unlink()
        return True

    def _fill(self, item: Item, request: Request, fill: Fill, path: Path):
        """Download ``item`` whole, whatever its first reader does, and keep it if it is right."""
        began = time.monotonic()
        result = "failed"
        try:
            connection, response = self._ask("GET", request, {})
            with closing(connection), fill.path.open("wb") as out:
                if (response.status != 200 or response.getheader("Content-Length") != str(item.size)
                        or response.getheader("Content-Encoding")
                        or (item.modified and response.getheader("Last-Modified") != item.modified)):
                    raise ValueError("Forgejo's download differs from the one it authorised")
                fill.update(state="streaming")
                digest, written = hashlib.sha256(), 0
                while data := response.read1(CHUNK):
                    out.write(data)
                    out.flush()
                    digest.update(data)
                    written += len(data)
                    if written == item.size and item.digest and digest.hexdigest() != item.digest:
                        raise ValueError("the blob does not match its digest")
                    fill.update(written=written)
                if written != item.size:
                    raise ValueError("the download was cut short")
            os.replace(fill.path, path)
            result = "done"
        except Exception as error:  # noqa: BLE001 - readers see a cut stream and retry
            self.log(f"fill failed {item.name[:24]}: {type(error).__name__}")
            fill.path.unlink(missing_ok=True)
        finally:
            with self.lock:
                self.fills.pop(item.name, None)
            fill.update(state=result)
        if result == "done":
            self.log(f"filled {item.name[:24]} {item.size} in {time.monotonic() - began:.1f}s")


class _Stream(BaseRequestHandler):
    def handle(self):
        try:
            self._serve()
        except OSError:
            pass  # a failed stream closes both ends; never log request bytes

    def _serve(self):
        self.pending = b""
        self.request.settimeout(CLIENT_SECONDS)
        while True:
            while b"\r\n\r\n" not in self.pending and len(self.pending) <= MAX_HEAD:
                data = self.request.recv(65536)
                if not data:
                    if self.pending:
                        self._relay(self.pending)
                    return
                self.pending += data
            head, blank, rest = self.pending.partition(b"\r\n\r\n")
            request = parse_head(head + blank) if blank else None
            if request is None or request.has("upgrade"):
                return self._relay(self.pending)
            if not self._cached(request):
                return self._relay(request.closing() + rest)
            if not request.keep_alive():
                return
            self.pending = rest

    def _relay(self, sent: bytes):
        with self.server.cache.connect() as upstream:
            upstream.settimeout(20)
            upstream.sendall(sent)
            forward(self.request, upstream)

    def _cached(self, request: Request) -> bool:
        """Answer ``request`` from the cache; ``False`` leaves it to be relayed."""
        cache = self.server.cache
        try:
            item = cache.authorise(request)
            found = item and cache.open(item, request)
        except (OSError, ValueError, http.client.HTTPException) as error:
            cache.log(f"relayed after {type(error).__name__}")
            return False
        if not found:
            return False
        file, fill = found
        with file:
            if fill is not None and not fill.started():
                return False
            head = "".join(f"{name}: {value}\r\n" for name, value in item.headers)
            self.request.sendall(f"HTTP/1.1 200 OK\r\n{head}Content-Length: {item.size}\r\n\r\n".encode("latin-1"))
            position = 0
            while position < item.size:
                ready = item.size - position if fill is None else fill.beyond(position)
                if not ready:
                    raise OSError("the download failed part way")
                sent = self.request.sendfile(file, position, ready)
                if not sent:
                    raise OSError("the cached file ended early")
                position += sent
        return True


class ForgeCacheServer(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, path: Path, cache: ForgeCache):
        self.cache = cache
        # Bind beside the public name and rename over it: a guest's relay finds
        # either the old listener or this one, and streams the old one already
        # accepted go on until they end.
        staged = path.with_name(path.name + ".new")
        staged.unlink(missing_ok=True)
        previous = os.umask(0o177)
        try:
            super().__init__(str(staged), _Stream)
        finally:
            os.umask(previous)
        os.replace(staged, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--listen", type=Path, required=True, help="the socket the guests' relays connect to")
    parser.add_argument("--upstream", type=Path, required=True, help="the ssh -L socket to Forgejo")
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--max-gib", type=int, required=True)
    parser.add_argument("--min-free-gib", type=int, required=True, help="disk space to leave free")
    args = parser.parse_args(argv)
    tunnel = ForgeTunnel(args.upstream, os.getuid())
    cache = ForgeCache(args.directory, lambda: tunnel.connect(5), max_bytes=args.max_gib << 30,
                       min_free_bytes=args.min_free_gib << 30,
                       log=lambda message: print(message, file=sys.stderr, flush=True))
    with ForgeCacheServer(args.listen, cache) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
