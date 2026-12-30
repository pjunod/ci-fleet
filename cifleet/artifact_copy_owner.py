"""Durable pause/resume for a cooperative, already approved artifact copier.

The owner supplies an immutable plan digest and a replay-safe copy_one(index)
callback. A callback may be repeated after interruption before the checkpoint.
It must conditionally copy or verify the exact object and never overwrite it.
"""

from __future__ import annotations

import fcntl
import http.server
import json
import os
from pathlib import Path
import re
import socketserver
import stat
import sqlite3
import threading
import time
import uuid

from .artifact_storage import DOCUMENT_LIMIT, StorageError, TRANSITIONS, _count
from .action_protocol import decoded


class CopyJournal:
    """Single provider process, single worker, and a durable checkpoint per object."""

    def __init__(self, path, *, clock=time.time):
        self.clock = clock
        self.lock = threading.Condition()
        self.worker_stop = None
        self.working = False
        path = Path(path)
        self.lease = path.with_name(path.name + ".lock").open("a")
        try:
            fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.db = sqlite3.connect(path, check_same_thread=False)
            with self.db:
                self.db.execute("CREATE TABLE IF NOT EXISTS copy_operation (id INTEGER PRIMARY KEY, state TEXT)")
                state = self._load()
                if state and state["state"] in ("running", "pausing"):
                    with self.lock:
                        self._save(state, state="paused" if state["state"] == "pausing" else "interrupted",
                                   revision=state["revision"] + 1)
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            self.lease.close()
            raise

    def close(self):
        with self.lock:
            if self.worker_stop is not None:
                raise RuntimeError("copy worker is still active")
            self.db.close()
            self.lease.close()

    def _load(self):
        row = self.db.execute("SELECT state FROM copy_operation WHERE id=1").fetchone()
        return json.loads(row[0]) if row else None

    def _save(self, previous, **changes):
        state = dict(previous, **changes)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO copy_operation VALUES (1, ?)", (json.dumps(state),))
        self.lock.notify_all()
        return state

    def _public(self, state):
        public = {key: value for key, value in (state or {}).items()
                  if key not in ("plan", "cursor", "last_control")}
        return dict(public, schema_version=1, observed_at=self.clock(), worker_attached=self._worker_available())

    def _worker_available(self):
        return self.worker_stop is not None and not self.worker_stop.is_set()

    def view(self):
        with self.lock:
            return self._public(self._load())

    def enroll(self, plan, total_objects, total_bytes, *, through_id=None):
        """Called locally by the copy owner after approval. The console cannot enroll a copy."""
        if (not isinstance(plan, str) or not re.fullmatch(r"[a-f0-9]{64}", plan)
                or not _count(total_objects) or _count(total_bytes) is None
                or (through_id is not None and not _count(through_id))):
            raise ValueError("invalid immutable copy plan")
        with self.lock:
            state = self._load()
            if self.worker_stop is not None or (state and state["state"] not in ("complete", "failed")):
                raise StorageError(409, "Another operation owns the copier.")
            return self._public(self._save(
                {}, operation_id=uuid.uuid4().hex, plan=plan, state="running", revision=1, cursor=0,
                copied=0, already_verified=0, issues=0, verified_bytes=0,
                total_objects=total_objects, total_bytes=total_bytes, through_id=through_id,
            ))

    def control(self, command):
        if not isinstance(command, dict) or set(command) != {"action", "actor", "reason", "operation_id", "revision"}:
            raise StorageError(400, "Invalid copy command.")
        action, actor, reason = command["action"], command["actor"], command["reason"]
        if (not isinstance(action, str) or action not in TRANSITIONS or _count(command["revision"]) is None
                or any(not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > 512
                       for value in (actor, reason))):
            raise StorageError(400, "Invalid copy command.")
        with self.lock:
            state = self._load()
            if (state is None or state["operation_id"] != command["operation_id"]
                    or state["revision"] != command["revision"] or state["state"] not in TRANSITIONS[action]):
                raise StorageError(409, "Copy operation changed.")
            if action == "pause":
                next_state = "pausing" if self.working else "paused"
            else:
                if not self._worker_available():
                    raise StorageError(409, "The exact copy worker is unavailable.")
                next_state = "running"
            return self._public(self._save(state, state=next_state, revision=state["revision"] + 1,
                                            last_control={"actor": actor, "action": action, "reason": reason}))

    def work(self, operation_id, plan, copy_one, stop):
        """Keep the exact worker attached across pauses and recoverable copy I/O errors."""
        with self.lock:
            state = self._load()
            if (self.worker_stop is not None or not state or state["operation_id"] != operation_id
                    or state["plan"] != plan):
                raise StorageError(409, "Copy worker does not own the operation or plan.")
            self.worker_stop = stop
        try:
            while not stop.is_set():
                with self.lock:
                    state = self._load()
                    if state["state"] in ("complete", "failed"):
                        return self._public(state)
                    if state["state"] != "running":
                        self.lock.wait(timeout=1)
                        continue
                    self.working = True

                try:
                    outcome, size = copy_one(state["cursor"])
                except OSError:
                    with self.lock:
                        self._suspend()
                    continue

                if outcome not in ("copied", "already_verified", "issues") or _count(size) is None:
                    raise ValueError("invalid copy worker result")
                if outcome == "issues" and size:
                    raise ValueError("an unverified object has no verified bytes")
                with self.lock:
                    state = self._load()  # a pause may have arrived while copying
                    cursor = state["cursor"] + 1
                    verified = state["verified_bytes"] + size
                    issues = state["issues"] + int(outcome == "issues")
                    if verified > state["total_bytes"]:
                        raise ValueError("copy exceeds the approved byte scope")
                    changes = {outcome: state[outcome] + 1}
                    if cursor == state["total_objects"]:
                        complete = not issues and verified == state["total_bytes"]
                        changes.update(state="complete" if complete else "failed", revision=state["revision"] + 1)
                    elif state["state"] == "pausing":
                        changes.update(state="paused", revision=state["revision"] + 1)
                    self._save(state, cursor=cursor, verified_bytes=verified, **changes)
                    self.working = False
        finally:
            with self.lock:
                self.worker_stop = None
                self._suspend()
        return self.view()

    def _suspend(self):
        """Record the durable boundary after a failed attempt or worker exit."""
        state = self._load()
        if state["state"] in ("running", "pausing"):
            self._save(state, state="paused" if state["state"] == "pausing" else "interrupted",
                       revision=state["revision"] + 1)
        self.working = False


def make_owner_server(path, journal, *, collector_gid=None):
    """Bind once in an owner-controlled directory. The socket's group is the collector alone."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(2)
            super().setup()

        def log_message(self, *args):
            pass

        def reply(self, status, value):
            raw = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path != "/migration":
                return self.reply(404, {})
            self.reply(200, journal.view())

        def do_POST(self):
            if self.path != "/migration":
                return self.reply(404, {})
            lengths = self.headers.get_all("Content-Length", [])
            if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,5}", lengths[0])
                    or not 0 < int(lengths[0]) <= DOCUMENT_LIMIT or self.headers.get("Transfer-Encoding")):
                return self.reply(400, {})
            try:
                result = journal.control(decoded(self.rfile.read(int(lengths[0])), DOCUMENT_LIMIT))
            except StorageError as error:
                return self.reply(error.status, {})
            except (OSError, ValueError, RecursionError):
                return self.reply(400, {})
            self.reply(200, result)

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True
        bound_inode = None

        def server_bind(self):
            super().server_bind()
            info = os.lstat(path)
            self.bound_inode = info.st_dev, info.st_ino

        def server_close(self):
            super().server_close()
            if self.bound_inode is not None:
                try:
                    info = os.lstat(path)
                    if stat.S_ISSOCK(info.st_mode) and (info.st_dev, info.st_ino) == self.bound_inode:
                        os.unlink(path)
                except FileNotFoundError:
                    pass

    server = Server(str(path), Handler, bind_and_activate=False)
    try:
        server.server_bind()
        if collector_gid is not None:
            os.chown(path, -1, collector_gid)
        os.chmod(path, 0o660 if collector_gid is not None else 0o600)
        server.server_activate()
    except BaseException:
        server.server_close()
        raise
    return server
