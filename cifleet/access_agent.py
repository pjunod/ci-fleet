"""Brokered SSH access on a host (the agent's half; docs/OPERATIONS.md).

The installer (``deploy/install agent --access``) places, once, under the
access directory (``/etc/ssh/ci-fleet`` on Linux and macOS: sshd opens these files as the login user,
so they live under ``/etc/ssh``, which every user may traverse, not under the 0750 ``/etc/ci-fleet``
that holds the tokens):

* ``access.json``: ``{"schema": 1, "users": ["operator"]}``, the login users it manages;
* ``ca.pub``: the coordinator's CA, sshd's ``TrustedUserCAKeys``;
* ``shared-keys.pub``: the shared deploy key, moved out of the users' ``~/.ssh/authorized_keys``;
* ``break-glass.pub``: the break-glass key, which stays in ``~/.ssh/authorized_keys``;
* an sshd fragment pointing ``AuthorizedKeysFile`` at the users' own files plus
  ``users/%u/shared_keys``, and ``AuthorizedPrincipalsFile`` at ``users/%u/principals``.

This module rewrites only those two per-user files, from the collector's reply
to each report: ``shared_keys`` holds the shared key in ``off`` and
``detect`` and nothing in ``enforce``; ``principals`` lists the active grants'
principals. sshd reads both on every login, so a mode change needs no reload.
Every write is atomic (a temporary file, fsync, rename) and root-owned.

What keeps a host reachable:

* the break-glass key and every other key in the users' own files are never
  touched, under any mode;
* enforce is applied only while this host's break-glass check passes; otherwise
  the shared key stays and the report says enforce is held, and why;
* ``<dir>/local-off`` (``ci-fleet-agent --access-off``) holds the host at off
  whatever the collector says, until it is removed;
* with the collector unreachable the last applied state stays, and expired
  principals are still pruned on the host's own clock.

Two processes apply it: the agent, every report cycle, and the access sync
(``ci-fleet-agent --access-sync``, run by ``ci-fleet-access-sync.timer``), which
asks the collector on its own so that grants are installed and revoked while
the agent is stopped or failing (docs/OPERATIONS.md, "Access sync without the
agent"). The state file (``access.json`` in the agent's state directory) is the
one source of the wanted state: each process takes ``access.lock`` beside it,
re-reads the file when it changed since it last looked, and writes what it
received. So the last reply received wins, whichever process received it, and a
running agent whose own report fails never rewrites the sync's newer list from
memory. The sync writes only the wanted state; the login cursor and host name
are the agent's.

It also reads sshd's own "Accepted publickey" log lines (journald on Linux,
the unified log on macOS) to report which key each login used, and which
logins are still open.

Python 3.9, standard library only: macOS hosts have only the system python3.
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import os
from pathlib import Path
import platform
import pwd
import re
import secrets
import signal
import stat
import subprocess
import threading
import time

from .access import FINGERPRINT, KEY_ID_PREFIX, MODES, PRINCIPAL_PREFIX, USER, AccessError, parse_public_key
from .action_protocol import ID

SCHEMA = 1
CHECK_EVERY = 600            # break-glass and CA checks; also after every change of wanted mode
LOGINS_EVERY = 15
MAX_PRINCIPALS = 64
MAX_PENDING = 200            # logins waiting for a successful report
MAX_LIVE = 256
JOURNAL_LINES = 2000
SYNC_TIMEOUT = 10            # seconds for the access sync's one request (its unit stops it at 60)
LOG_OVERLAP = 5              # seconds re-read on macOS; duplicates are dropped by (pid, port, time)
PRINCIPAL = re.compile(re.escape(PRINCIPAL_PREFIX) + r"[0-9a-f]{32}")
# The whole message, anchored: sshd logs a client-chosen user name in other lines ("Invalid user ..."),
# so a search inside a message could be fed a forged "Accepted" line by anyone who can connect.
ACCEPTED = re.compile(
    r"Accepted publickey for (?P<user>\S+) from (?P<source>\S+) port (?P<port>\d+) ssh2: (?P<type>\S+) "
    r"(?P<fp>SHA256:[A-Za-z0-9+/]{43})(?: ID (?P<id>.+?) \(serial (?P<serial>\d+)\) CA \S+ "
    r"(?P<ca>SHA256:[A-Za-z0-9+/]{43}))?$")
MAC_SSHD_IMAGES = frozenset({"/usr/sbin/sshd", "/usr/libexec/sshd-session"})  # set by the kernel, not the sender
MAC_PREDICATE = 'process BEGINSWITH "sshd" AND eventMessage BEGINSWITH "Accepted publickey"'
OWNER = (0, 0)               # the managed files' owner: sshd's StrictModes accepts root
ENFORCE_LINE = "# ci-fleet access: enforce. The shared deploy key is refused on this host (docs/OPERATIONS.md).\n"


ACCESS_DIR = Path("/etc/ssh/ci-fleet")  # /private/etc/ssh on macOS; /etc/ssh is 0755 root on both


def key_lines(text: str) -> list[dict]:
    """Every public key in an authorized_keys-style text, options allowed: ``{"fingerprint", "options", "line"}``."""
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        words = line.split()
        for index in range(len(words) - 1):
            try:
                key = parse_public_key(words[index] + " " + words[index + 1])
            except AccessError:
                continue
            out.append({"fingerprint": key["fingerprint"], "options": " ".join(words[:index]), "line": key["line"]})
            break
    return out


def parse_accepted(message: str) -> dict | None:
    match = ACCEPTED.match((message or "").strip())
    if not match:
        return None
    out = {"user": match["user"][:64], "source": match["source"][:45], "port": int(match["port"]),
           "type": match["type"], "fingerprint": match["fp"]}
    if match["id"] is not None:
        out.update(key_id=match["id"][:200], serial=int(match["serial"]), ca=match["ca"])
    return out


def classify(login: dict, *, shared: set, break_glass: set, cas: set) -> dict:
    """Which kind of key a login used: a grant's certificate, another certificate, the shared key, break-glass, other."""
    out = {k: login[k] for k in ("user", "source", "port", "fingerprint") if k in login}
    if login.get("key_id") is not None:
        grant = None
        if login.get("ca") in cas and login["key_id"].startswith(KEY_ID_PREFIX):
            candidate = login["key_id"][len(KEY_ID_PREFIX):].split(":", 1)[0]
            grant = candidate if ID.fullmatch(candidate) else None
        if grant:
            out.update(key="grant", grant=grant)
        else:
            out["key"] = "certificate"
    elif login["fingerprint"] in shared:
        out["key"] = "shared"
    elif login["fingerprint"] in break_glass:
        out["key"] = "break_glass"
    else:
        out["key"] = "other"
    return out


def valid_desired(value) -> dict | None:
    """The collector's ``access`` reply section, checked; None when it is not one."""
    if not isinstance(value, dict) or value.get("schema") != 1 or value.get("mode") not in MODES:
        return None
    if type(value.get("generation")) is not int or value["generation"] < 0:
        return None
    principals = value.get("principals")
    if not isinstance(principals, list) or len(principals) > MAX_PRINCIPALS:
        return None
    clean = []
    for item in principals:
        if (not isinstance(item, dict) or type(item.get("principal")) is not str
                or not PRINCIPAL.fullmatch(item["principal"]) or type(item.get("user")) is not str
                or not USER.fullmatch(item["user"]) or type(item.get("expires_at")) is not int):
            return None
        clean.append({"principal": item["principal"], "user": item["user"], "expires_at": item["expires_at"]})
    return {"mode": value["mode"], "generation": value["generation"], "principals": clean}


def expand(path: str, user: str, home: str, uid: int) -> str:
    """sshd's tokens in an AuthorizedKeysFile path, and a relative path taken from the user's home."""
    out = re.sub(r"%[%hUu]", lambda m: {"%%": "%", "%h": home, "%u": user, "%U": str(uid)}[m[0]], path)
    return out if out.startswith("/") else os.path.join(home, out)


class HostAccess:
    def __init__(self, config: dict, *, execute=None, is_mac: bool | None = None, clock=time.time,
                 euid=os.geteuid, alive=None, kill=None, users=pwd.getpwnam, state_dir: Path | None = None,
                 sync: bool = False):
        self.is_mac = platform.system() == "Darwin" if is_mac is None else is_mac
        self.dir = Path(config.get("access_dir") or ACCESS_DIR)
        # A host whose sshd reads another configuration names it: the checks must read what sshd reads.
        self.sshd = [config.get("sshd", "/usr/sbin/sshd")] + (["-f", config["sshd_config"]]
                                                               if config.get("sshd_config") else [])
        self.execute = execute or (lambda argv, timeout: subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL))
        self.clock, self.euid, self.users = clock, euid, users
        self.alive = alive or _alive
        self.kill = kill or (lambda pid: os.kill(pid, signal.SIGTERM))
        self.ended = []             # grant connections this agent ended, not yet delivered
        self.state_path = (state_dir or Path("/var/lib/ci-fleet-agent")) / "access.json"
        self.sync = sync            # the access sync: it writes only the wanted state, never the cursor or host
        self.host = None            # the agent's name for this host, kept for the access sync
        self.state_seen = None      # (inode, size, mtime) of the state file when this process last read or wrote it
        self.rev = 0                # the state file's wanted-state revision this process holds (bumped per received list)
        self.lock = threading.RLock()
        self.desired = {"mode": "off", "generation": None, "principals": []}
        self.applied = {"mode": None, "generation": None, "at": None, "held": None, "error": None}
        self.checks = {"at": None, "break_glass": None, "break_glass_detail": None, "ca_fingerprints": [],
                       "managed": False, "shared_elsewhere": [], "denied_fingerprints": []}
        self.checked_mono = None
        self.cursor = None          # journald cursor of the last login line read
        self.mac_since = None       # epoch of the last unified-log login read
        self.pending = []           # logins not yet delivered in a successful report
        self.live = {}              # sshd pid -> its login, while the pid lives
        self.seen = {}              # (pid, port, at) -> at: duplicate suppression for overlapping reads
        self.delivered_upto = self.ended_upto = 0
        self.invalid_reply = None
        self._load()

    # -- persisted state ----------------------------------------------------------
    def _stat(self):
        try:
            info = self.state_path.stat()
        except OSError:
            return None
        return (info.st_ino, info.st_size, info.st_mtime_ns)

    def _read_state(self) -> dict:
        try:
            state = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    def _load(self):
        seen = self._stat()
        state = self._read_state()
        self.state_seen = seen
        if not state:
            return
        self._take_desired(state)
        if isinstance(state.get("cursor"), str) and len(state["cursor"]) < 512:
            self.cursor = state["cursor"]
        if type(state.get("mac_since")) in (int, float):
            self.mac_since = state["mac_since"]
        if isinstance(state.get("host"), str) and 0 < len(state["host"]) <= 128:
            self.host = state["host"]

    def _take_desired(self, state: dict) -> None:
        if type(state.get("rev")) is int:
            self.rev = state["rev"]
        desired = valid_desired(dict(state.get("desired") or {}, schema=1))
        if desired:
            if desired["mode"] != self.desired["mode"]:
                self.checked_mono = None  # check break-glass again before a new mode is applied
            self.desired = desired

    def _refresh(self):
        """Take the wanted state the other process wrote since this one last read or wrote the file."""
        seen = self._stat()
        if seen is not None and seen != self.state_seen:
            state = self._read_state()
            self.state_seen = seen
            self._take_desired(state)

    @contextlib.contextmanager
    def _state_lock(self):
        """``access.lock`` beside the state file, shared by the agent and the access sync; best effort.

        Without it (the state directory cannot be made) each process still writes atomically; only the
        ordering of two replies received in the same instant is lost.
        """
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.state_path.with_name("access.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError:
            yield
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _save(self):
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            state = self._read_state()
            state.update(desired=self.desired, rev=self.rev)
            if not self.sync:
                state.update(cursor=self.cursor, mac_since=self.mac_since, host=self.host)
            elif self.host and not state.get("host"):
                state["host"] = self.host  # a name the sync discovered before the agent ever reported
            # One name, written under access.lock: a run killed mid-write leaves no file behind to pile up.
            partial = self.state_path.with_name("access.json.partial")
            partial.write_text(json.dumps(state))
            partial.replace(self.state_path)
            self.state_seen = self._stat()
            return True
        except OSError:
            return False  # the files on disk still say what was applied; only the next restart's start state is lost

    def _persist(self):
        """Save the cursor and host without writing back a wanted state older than the file's."""
        with self.lock, self._state_lock():
            self._refresh()
            self._save()

    def note_host(self, host) -> None:
        """The agent's name for this host: the access sync asks the collector under it."""
        if self.sync or not isinstance(host, str) or not 0 < len(host) <= 128:
            return
        with self.lock:
            if host != self.host:
                self.host = host
                self._persist()

    # -- installation facts ---------------------------------------------------------
    def manifest(self) -> dict | None:
        try:
            value = json.loads((self.dir / "access.json").read_text())
        except (OSError, ValueError):
            return None
        users = value.get("users") if isinstance(value, dict) and value.get("schema") == 1 else None
        if not isinstance(users, list) or not users or len(users) > 8 or any(
                type(u) is not str or not USER.fullmatch(u) for u in users):
            return None
        return {"users": list(users)}

    def _fingerprints(self, name: str) -> set:
        try:
            return {k["fingerprint"] for k in key_lines((self.dir / name).read_text())}
        except OSError:
            return set()

    def _shared_text(self) -> str:
        try:
            lines = key_lines((self.dir / "shared-keys.pub").read_text())
        except OSError:
            return ""
        return "".join(item["line"] + " ci-fleet-shared-deploy-key\n" for item in lines)

    # -- the collector's reply -------------------------------------------------------
    def stamp(self) -> int:
        """The wanted-state revision now: pass it to ``receive`` with the reply to a request sent after this."""
        with self.lock, self._state_lock():
            self._refresh()
            return self.rev

    def receive(self, value, since: int | None = None) -> bool:
        """Take the reply's access section. True when what should be applied changed.

        ``since`` is the ``stamp()`` taken before the request. If the other process stored a list while this
        reply was in flight, this reply may be the older one, so it is dropped: the next request asks again.
        """
        if value is None:
            return False  # a collector without brokering (or an older one): keep the last state
        desired = valid_desired(value)
        with self.lock, self._state_lock():
            if desired is None:
                self.invalid_reply = "the collector sent an access section this agent cannot read; kept the last one"
                return False
            self.invalid_reply = None
            self._refresh()
            if since is not None and self.rev != since:
                return False
            if desired == self.desired:
                return False
            moved = desired["mode"] != self.desired["mode"]
            self.desired = desired
            if moved:
                self.checked_mono = None  # check break-glass again before a new mode is applied
            self.rev += 1
            if not self._save():
                self.rev -= 1  # the file keeps its revision: another writer's next list must still look new here
            return True

    # -- applying -----------------------------------------------------------------
    def apply(self) -> None:
        """Write the per-user files for the wanted state; never raises."""
        with self.lock, self._state_lock():
            try:
                self._refresh()
                self._apply()
            except Exception as error:  # noqa: BLE001 - the report says so; the files keep their last content
                self.applied.update(error=f"{type(error).__name__}: {error}"[:300])

    def _apply(self):
        now = int(self.clock())
        manifest = self.manifest()
        wanted = self.desired["mode"]
        if manifest is None:
            self.applied.update(mode=None, held=None, error=None)
            return
        if self.euid() != 0:
            self.applied.update(error="the agent does not run as root, so it cannot manage the access files")
            return
        if self.checked_mono is None or time.monotonic() - self.checked_mono >= CHECK_EVERY:
            self.check(manifest)
        mode, held = wanted, None
        if (self.dir / "local-off").exists():
            mode, held = "off", f"the local override {self.dir / 'local-off'} keeps this host off"
        elif wanted == "enforce" and self.checks["break_glass"] != "verified":
            mode = "detect"
            held = ("the break-glass key is not verified here (" + (self.checks["break_glass_detail"] or
                                                                    self.checks["break_glass"] or "not checked")
                    + "), so the shared key stays")
        elif wanted == "enforce" and self.checks["shared_elsewhere"]:
            held = "the shared key is also in " + ", ".join(self.checks["shared_elsewhere"])
        shared = ENFORCE_LINE if mode == "enforce" else self._shared_text()
        changed = False
        for user in manifest["users"]:
            folder = self.dir / "users" / user
            _ensure_dir(folder)
            principals = sorted(p["principal"] for p in self.desired["principals"]
                                if p["user"] == user and p["expires_at"] > now)
            listing = (f"# ci-fleet access: grants for {user}, rewritten by ci-fleet-agent (docs/OPERATIONS.md)\n"
                       + "".join(p + "\n" for p in principals))
            changed |= _write(folder / "shared_keys", shared)
            changed |= _write(folder / "principals", listing)
        if self.desired["generation"] is not None:  # only on a list the collector sent, never on the default
            self._end_connections({p["principal"][len(PRINCIPAL_PREFIX):] for p in self.desired["principals"]
                                   if p["expires_at"] > now}, now)
        if changed or self.applied["mode"] != mode or self.applied["generation"] != self.desired["generation"]:
            self.applied.update(at=now)
        self.applied.update(mode=mode, generation=self.desired["generation"], held=held, error=None)

    def _end_connections(self, granted: set, now: int) -> None:
        """End the sshd connections of grants that are no longer listed (revoked, claim ended, expired).

        Removing a principal refuses new logins only; an open connection, and one multiplexed through it
        (ControlMaster), would outlive the grant. Its sshd process is the one that logged the login.
        """
        for pid, login in list(self.live.items()):
            if login["key"] != "grant" or login.get("grant") in granted:
                continue
            try:
                self.kill(pid)
            except ProcessLookupError:
                pass
            except OSError as error:
                self.applied.update(error=f"cannot end grant connection {pid}: {error.strerror}"[:300])
                continue
            del self.live[pid]
            self.ended.append({"at": now, "pid": pid, "key": "grant", "grant": login.get("grant")})
        del self.ended[:-MAX_PENDING]

    def local_off(self, on: bool) -> None:
        """``ci-fleet-agent --access-off`` / ``--access-follow``: the manual recovery switch."""
        path = self.dir / "local-off"
        if on:
            _write(path, "Set by ci-fleet-agent --access-off. Remove with --access-follow (docs/OPERATIONS.md).\n")
        elif path.exists():
            path.unlink()
        self.checked_mono = None
        self.apply()

    # -- checks -------------------------------------------------------------------
    def check(self, manifest: dict | None = None) -> None:
        """Is the break-glass key in a file sshd reads for every managed user, does sshd trust the CA, and is the
        shared key anywhere the modes do not control?"""
        manifest = manifest or self.manifest()
        self.checked_mono = time.monotonic()
        result = {"at": int(self.clock()), "break_glass": "unverifiable", "break_glass_detail": None,
                  "ca_fingerprints": [], "managed": False, "shared_elsewhere": [], "denied_fingerprints": []}
        try:
            break_glass, shared = self._fingerprints("break-glass.pub"), self._fingerprints("shared-keys.pub")
            result["denied_fingerprints"] = sorted(break_glass | shared)[:16]
            if not break_glass:
                result["break_glass_detail"] = f"no key in {self.dir / 'break-glass.pub'}"
                return
            if break_glass & shared:
                result["break_glass"], result["break_glass_detail"] = "missing", "the break-glass key is the shared key"
                return
            problems, managed, cas = [], True, set()
            for user in (manifest or {}).get("users", []):
                found = self._check_user(user, break_glass, shared, result)
                if found["problem"]:
                    problems.append(f"{user}: {found['problem']}")
                managed &= found["managed"]
                cas |= found["cas"]
            result["managed"] = managed
            result["ca_fingerprints"] = sorted(cas)[:8]
            if problems:
                state = "unverifiable" if any("sshd -T" in p for p in problems) else "missing"
                result["break_glass"], result["break_glass_detail"] = state, "; ".join(problems)[:300]
            else:
                result["break_glass"] = "verified"
        finally:
            self.checks = result

    def _check_user(self, user, break_glass, shared, result) -> dict:
        out = {"problem": None, "managed": False, "cas": set()}
        try:
            entry = self.users(user)
        except KeyError:
            out["problem"] = "no such user"
            return out
        done = self.execute(self.sshd + ["-T", "-C", f"user={user},host=localhost,addr=127.0.0.1"], 20)
        if done.returncode != 0:
            out["problem"] = f"sshd -T failed ({(done.stderr or '').strip()[:120]})"
            return out
        conf = {}
        for line in done.stdout.splitlines():
            key, _, value = line.partition(" ")
            conf.setdefault(key.lower(), value.strip())
        managed_keys = str(self.dir / "users" / user / "shared_keys")
        managed_principals = str(self.dir / "users" / user / "principals")
        paths = [expand(p, user, entry.pw_dir, entry.pw_uid) for p in conf.get("authorizedkeysfile", "").split()]
        out["managed"] = (managed_keys in paths and expand(conf.get("authorizedprincipalsfile", ""), user,
                                                           entry.pw_dir, entry.pw_uid) == managed_principals)
        for ca in conf.get("trustedusercakeys", "none").split():
            if ca != "none":
                try:
                    out["cas"] |= {k["fingerprint"] for k in key_lines(Path(ca).read_text())}
                except OSError:
                    pass
        if conf.get("pubkeyauthentication", "yes") != "yes":
            out["problem"] = "sshd has public-key authentication off"
            return out
        strict = conf.get("strictmodes", "yes") == "yes"
        holders = []
        for path in paths:
            if path == managed_keys:
                continue
            try:
                lines = key_lines(Path(path).read_text())
            except OSError:
                continue
            found = [k for k in lines if k["fingerprint"] in break_glass]
            if found and strict:
                why = _strict_problem(Path(path), entry)
                if why:
                    out["problem"] = f"StrictModes would ignore {path}: {why}"
                    continue
            if found:
                holders.append((path, found[0]["options"]))
            if any(k["fingerprint"] in shared for k in lines):
                result["shared_elsewhere"].append(path)
        if not holders and not out["problem"]:
            out["problem"] = "the break-glass key is in none of " + (", ".join(p for p in paths if p != managed_keys)
                                                                     or "its authorized keys files")
        elif holders and holders[0][1] and not out["problem"]:
            result["break_glass_detail"] = f"{holders[0][0]} restricts it: {holders[0][1][:120]}"
        if holders:
            out["problem"] = None
        return out

    # -- logins -------------------------------------------------------------------
    def read_logins(self) -> None:
        """Read sshd's accepted logins since the last read; never raises."""
        try:
            records = self._mac_records() if self.is_mac else self._journal_records()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return
        cas = set(self.checks["ca_fingerprints"])
        shared, break_glass = self._fingerprints("shared-keys.pub"), self._fingerprints("break-glass.pub")
        with self.lock:
            for at, pid, message in records:
                login = parse_accepted(message)
                if login is None:
                    continue
                key = (pid, login["port"], at)
                if key in self.seen:
                    continue
                self.seen[key] = at
                item = dict(classify(login, shared=shared, break_glass=break_glass, cas=cas), at=at, pid=pid)
                self.pending.append(item)
                self.live[pid] = item
            del self.pending[:-MAX_PENDING]
            horizon = int(self.clock()) - 3600
            self.seen = {k: v for k, v in self.seen.items() if v >= horizon}
            for pid in [p for p in self.live if not self.alive(p)]:
                del self.live[pid]
            while len(self.live) > MAX_LIVE:
                self.live.pop(next(iter(self.live)))
        self._persist()

    def _journal_records(self):
        # Fields journald records itself (_COMM, _UID), not the identifier a sender chooses: `logger -t sshd`
        # cannot pass for sshd.
        argv = ["journalctl", "-q", "--no-pager", "-o", "json", "-n", str(JOURNAL_LINES), "_COMM=sshd",
                "_COMM=sshd-session", "_UID=0"]
        argv += ["--after-cursor", self.cursor] if self.cursor else ["--since", "-10min"]
        done = self.execute(argv, 20)
        if done.returncode not in (0, 1):
            raise OSError(f"journalctl exited {done.returncode}")
        out = []
        for line in done.stdout.splitlines()[-JOURNAL_LINES:]:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry.get("__CURSOR"), str):
                self.cursor = entry["__CURSOR"][:500]
            message, pid, stamp = entry.get("MESSAGE"), entry.get("_PID"), entry.get("__REALTIME_TIMESTAMP")
            if isinstance(message, str) and str(pid).isdigit() and str(stamp).isdigit():
                out.append((int(stamp) // 1_000_000, int(pid), message))
        return out

    def _mac_records(self):
        now = self.clock()
        since = max(self.mac_since or now - 600, now - 3600) - LOG_OVERLAP
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since))
        done = self.execute(["log", "show", "--info", "--style", "ndjson", "--start", start, "--predicate",
                             MAC_PREDICATE], 60)
        if done.returncode != 0:
            raise OSError(f"log show exited {done.returncode}")
        out, latest = [], self.mac_since or since
        for line in done.stdout.splitlines()[-JOURNAL_LINES:]:
            try:
                entry = json.loads(line)
                at = datetime.datetime.strptime(entry["timestamp"], "%Y-%m-%d %H:%M:%S.%f%z").timestamp()
            except (ValueError, KeyError, TypeError):
                continue
            if (entry.get("processImagePath") in MAC_SSHD_IMAGES and type(entry.get("processID")) is int
                    and isinstance(entry.get("eventMessage"), str)):
                out.append((int(at), entry["processID"], entry["eventMessage"]))
                latest = max(latest, at)
        self.mac_since = latest
        return out

    def annotate(self, observed, sessions: Path = Path("/run/systemd/sessions")):
        """The activity observation (cifleet/activity.py) with each login session's key attached.

        A session is matched to the sshd login that opened it by pid: on Linux its systemd-logind
        record's leader, on macOS the root of its process tree. Failing that, by a unique live login of the
        same user from the same address within a minute of the session's start. ``access`` is
        ``{"key": shared|break_glass|grant|certificate|other, "grant"?}``.
        """
        if not isinstance(observed, dict) or not isinstance(observed.get("items"), list):
            return observed
        with self.lock:
            live = dict(self.live)
        if not live:
            return observed
        items = []
        for item in observed["items"]:
            if isinstance(item, dict) and item.get("kind") == "session":
                login = live.get(_session_pid(item, sessions))
                if login is None:
                    near = [x for x in live.values() if x.get("user") == item.get("user")
                            and x.get("source") == item.get("source") and type(item.get("since")) is int
                            and abs(x["at"] - item["since"]) <= 60]
                    login = near[0] if len(near) == 1 else None
                if login is not None:
                    item = dict(item, access={"key": login["key"], **({"grant": login["grant"]}
                                                                      if login.get("grant") else {})})
            items.append(item)
        return dict(observed, items=items)

    # -- reporting ------------------------------------------------------------------
    def report(self) -> dict:
        with self.lock:
            manifest = self.manifest()
            self.delivered_upto = len(self.pending)
            self.ended_upto = len(self.ended)
            error = self.applied["error"] or self.invalid_reply
            return {"schema": SCHEMA, "installed": manifest is not None, "wanted": self.desired["mode"],
                    "applied": self.applied["mode"], "generation": self.applied["generation"],
                    "applied_at": self.applied["at"], "held": self.applied["held"], "error": error,
                    "checks": dict(self.checks), "logins": list(self.pending), "ended": list(self.ended),
                    "sessions": list(self.live.values())[-64:]}

    def delivered(self) -> None:
        """The report carrying the pending logins reached the collector."""
        with self.lock:
            del self.pending[:self.delivered_upto]
            del self.ended[:self.ended_upto]
            self.delivered_upto = self.ended_upto = 0


def _fetch(url: str, body: dict, config: dict) -> dict:
    """POST the access read to the collector with the shared agent token, as the agent's report goes."""
    import urllib.request
    token = config.get("token") or Path(config.get("token_file") or "/etc/ci-fleet/agent.token").read_text().strip()
    request = urllib.request.Request(url.rstrip("/") + "/api/agent/access", data=json.dumps(body).encode(),
                                     method="POST")
    request.add_header("Authorization", "Bearer " + token)
    request.add_header("Content-Type", "application/json")
    options = {}
    if config.get("collector_ca_file"):
        from .transport import client_context
        options["context"] = client_context(config["collector_ca_file"])
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=SYNC_TIMEOUT, **options) as response:
        value = json.loads(response.read(65536) or b"{}")
    if not isinstance(value, dict):
        raise ValueError("the collector's access answer is not a JSON object")
    return value


def sync_url(config: dict) -> str:
    """Where the access sync asks: ``access_collector`` if set, else ``collector``.

    A guarded owner's ``collector`` is the loopback end of its owner tunnel; ``access_collector`` lets its
    access sync reach the collector directly, so a lost tunnel does not stop grants either.
    """
    url = config.get("access_collector") or config.get("collector")
    if type(url) is not str or not url.startswith(("http://", "https://")):
        raise ValueError("access_collector (or collector) must be an http:// or https:// URL")
    return url


def sync_once(access: HostAccess, config: dict, *, fetch=None, discover_host=None) -> tuple:
    """One access sync: prune expired grants on this host's clock, then take and apply the collector's list.

    ``(exit code, message)``. Exit 1 when the collector could not be asked or the files could not be written;
    expired grants are pruned even then. Never constructs the agent or its guarded owner, so neither a stopped
    agent nor a broken owner configuration stops it.
    """
    if config.get("role", "host") != "host":
        return 0, "access sync: not a host (a guest has no brokered access)"
    if access.manifest() is None:
        return 0, f"access sync: brokered access is not installed in {access.dir}"
    access.apply()
    host = config.get("host") or config.get("agent") or access.host
    if (type(host) is not str or not host) and discover_host is not None:
        # The agent has never reported under its discovered name (it may be failing since its upgrade): find
        # the name as it would, once, and keep it. discover_host returns None for an incomplete discovery, whose
        # name may be the bare hostname: asked under a name the collector does not use, the answer would list no
        # grants and revoke them all here.
        try:
            host = discover_host()
        except Exception as error:  # noqa: BLE001 - discovery probes the host; any failure is reported
            return 1, f"access sync: no host name and discovery failed ({error}); expired grants pruned"
        if type(host) is str and 0 < len(host) <= 128:
            access.host = host
            access._persist()
    if type(host) is not str or not host:
        return 1, ("access sync: no host name yet (set \"host\" in the agent config, or let the agent report once); "
                   "expired grants pruned")
    since = access.stamp()
    try:
        url = sync_url(config)
        reply = (fetch or _fetch)(url, {"agent": config.get("agent") or host, "host": host}, config)
    except (OSError, ValueError) as error:
        return 1, f"access sync: cannot ask the collector ({error}); kept the last list, expired grants pruned"
    if access.receive(reply.get("access"), since):
        access.apply()
    state = access.report()
    summary = (f"access sync: {host} applied {state['applied']} generation {state['generation']}"
               + (f" ({state['held']})" if state["held"] else ""))
    if state["error"]:
        return 1, summary + f"; error: {state['error']}"
    return 0, summary


def _session_pid(item: dict, sessions: Path) -> int | None:
    """The sshd process behind an activity session item (its logind leader, or its macOS tree root)."""
    ident = str(item.get("id") or "")
    found = re.fullmatch(r"pid:(\d+):\d+", ident)
    if found:
        return int(found[1])
    found = re.search(r"session-([\w-]+)\.scope$", ident)
    if not found:
        return None
    try:
        text = (sessions / found[1]).read_text(errors="replace")
    except OSError:
        return None
    leader = re.search(r"^LEADER=(\d+)$", text, re.M)
    return int(leader[1]) if leader else None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _strict_problem(path: Path, entry) -> str | None:
    """What sshd's StrictModes would object to in this file or the directories above it, up to the home."""
    current = path
    while True:
        try:
            info = current.stat()
        except OSError as error:
            return f"cannot stat {current} ({error.strerror})"
        if info.st_uid not in (0, entry.pw_uid):
            return f"{current} is owned by uid {info.st_uid}"
        if info.st_mode & 0o022:
            return f"{current} is writable by group or others"
        if str(current) in (entry.pw_dir, "/") or current.parent == current:
            return None
        current = current.parent


def _ensure_dir(folder: Path) -> None:
    """``users/<u>`` under the access directory, made root-owned 0755; refused if anything on the way is not.

    A directory another user owns or can write could hold planted links or files: it is refused, never
    taken over by a chown.
    """
    for path in (folder.parent.parent, folder.parent, folder):
        try:
            os.mkdir(path, 0o755)
        except FileExistsError:
            pass
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != OWNER[0] or info.st_mode & 0o022:
            raise PermissionError(f"{path} is not a directory owned by root and writable only by it")


def _write(path: Path, text: str) -> bool:
    """Atomically replace ``path`` with ``text`` (root-owned, 0644); False when it already says that."""
    try:
        if path.read_text() == text and path.stat().st_uid == OWNER[0] and not stat.S_IMODE(path.stat().st_mode) & 0o022:
            return False
    except OSError:
        pass
    # A new name each time, created exclusively and never through a link: the daemon and --access-off
    # can write at once, and nothing planted in the directory can redirect root's write.
    partial = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.partial")
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        try:
            os.write(fd, text.encode())
            os.fchmod(fd, 0o644)
            os.fchown(fd, *OWNER)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(partial, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(partial)
        raise
    return True
