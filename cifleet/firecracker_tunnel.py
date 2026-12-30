"""HTTP transport through a local Unix socket owned by the approved SSH account."""

from dataclasses import dataclass
import http.client
from pathlib import Path
import socket
import stat
import struct
import urllib.error
import urllib.parse


@dataclass(frozen=True)
class ForgeTunnel:
    path: Path
    owner_uid: int

    def connect(self, timeout: float) -> socket.socket:
        # The peer UID check verifies the actual connected listener, including
        # when a tunnel is replaced between stat() and connect().
        metadata = self.path.lstat()
        if (not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != self.owner_uid
                or metadata.st_mode & 0o077):
            raise OSError("Forgejo tunnel must be a private socket owned by its SSH account")
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(timeout)
            connection.connect(str(self.path))
            credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            _, uid, _ = struct.unpack("3i", credentials)
            if uid != self.owner_uid:
                raise OSError("Forgejo tunnel peer has the wrong UID")
            return connection
        except BaseException:
            connection.close()
            raise

    def open(self, request, *, timeout):
        """Forgejo opener interface. Send one request with no redirect following."""
        parts = urllib.parse.urlsplit(request.full_url)
        if parts.scheme != "http":
            raise ValueError("the Firecracker pilot tunnel expects Forgejo HTTP over SSH")

        tunnel = self

        class HTTPConnection(http.client.HTTPConnection):
            def connect(self):
                self.sock = tunnel.connect(timeout)

        path = urllib.parse.urlunsplit(("", "", parts.path, parts.query, ""))
        with_connection = HTTPConnection(parts.netloc, timeout=timeout)
        try:
            headers = dict(request.header_items(), Connection="close")
            with_connection.request(request.get_method(), path, body=request.data, headers=headers)
            response = with_connection.getresponse()
        except BaseException:
            with_connection.close()
            raise
        if 200 <= response.status < 300:
            return response
        raise urllib.error.HTTPError(
            request.full_url, response.status, response.reason, response.headers, response,
        )
