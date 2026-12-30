"""Brokered SSH access to the fleet's hosts, with switchable enforcement (the collector's half).

The design and its reasons are in docs/OPERATIONS.md. In short:

* A session that holds an active host claim or change intent asks for access
  to that host. The collector signs the session's own public key with its SSH
  certificate authority. The certificate carries one principal, unique to the
  grant (``ci-fleet-grant-<id>``), and is valid no longer than the claim.
* A host accepts that certificate only while its agent lists the grant's
  principal in the root-owned ``AuthorizedPrincipalsFile`` it rewrites from the
  collector's reply to every report. Revoking a grant, or the claim ending,
  takes the principal out. There is no KRL: sshd refuses every public key,
  the break-glass key included, when its ``RevokedKeys`` file is missing or
  unreadable, and a principals file fails closed only for certificates.
* Enforcement is a mode: fleet-wide ``off``, ``detect`` or ``enforce``, and a
  per-host override (``follow``, ``off``, ``detect``, ``enforce``). The agent fills (off,
  detect) or empties (enforce) a root-owned ``AuthorizedKeysFile`` that holds
  the shared deploy key. The break-glass key stays in the user's own
  ``~/.ssh/authorized_keys``, which no mode touches.
* Readiness (CA trust, break-glass checks, shared-key use in the last 24 hours)
  is reported, never enforced: a mode change is always recorded.

Every grant, observed use, expiry, revocation, mode change, host application
and break-glass login is an operations-journal action or event
(transport ``access``). The CA private key is read by ``ssh-keygen`` from its
file; it never passes through this process's memory, arguments or logs.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile

from . import action_protocol as wire

MODES = ("off", "detect", "enforce")
OVERRIDES = ("follow", "detect", "off", "enforce")
KEY_CLASSES = ("shared", "break_glass", "grant", "certificate", "other")
TRANSPORT = "access"
PRINCIPAL_PREFIX = "ci-fleet-grant-"
KEY_ID_PREFIX = "ci-fleet:"
MAX_ACTIVE_GRANTS = 64       # each active grant is a potentially-active journal action
MAX_GRANTS_PER_CLAIM = 8
MAX_PUBLIC_KEY = 4096
MIN_GRANT = 60
MAX_GRANT = 12 * 3600        # a claim's own TTL bound; a grant never outlives its claim either
SKEW = 60                    # a certificate is valid from a minute before it is signed (host clock skew)
LOGIN_WINDOW = 24 * 3600     # readiness counts shared-key use over this window
LOGIN_RETENTION = 48 * 3600
LOGIN_ROWS = 20000
USES_JOURNALED = 16          # per grant; later uses are counted, not journaled
BREAK_GLASS_JOURNALED = 8    # break-glass login actions per host and hour; all are kept in access_logins
MAX_REPORT_LOGINS = 200
MAX_REPORT_SESSIONS = 64
HISTORY_ROWS = 2000
SIGN_TIMEOUT = 15
USER = re.compile(r"[a-z_][a-z0-9_.-]{0,31}")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
ADDRESS = re.compile(r"[0-9A-Fa-f.:]{2,45}")
KEY_TYPES = frozenset({"ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
                       "ssh-rsa", "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com"})
MIN_RSA_BITS = 3072
DEFAULTS = {"login_user": None, "host_users": {}, "ca_key_file": None, "ssh_keygen": "ssh-keygen",
            "max_grant_seconds": MAX_GRANT}

DDL = (
    """CREATE TABLE IF NOT EXISTS access_grants (
      grant_id TEXT PRIMARY KEY, claim_id TEXT NOT NULL, host TEXT NOT NULL, user TEXT NOT NULL,
      principal TEXT NOT NULL UNIQUE, serial INTEGER NOT NULL, fingerprint TEXT NOT NULL, holder_json TEXT NOT NULL,
      state TEXT NOT NULL CHECK(state IN ('active','revoked','expired','ended')),
      issued_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, ended_at INTEGER, ended_by TEXT, end_reason TEXT,
      uses INTEGER NOT NULL DEFAULT 0, first_used_at INTEGER, last_used_at INTEGER,
      action_id TEXT, request_key TEXT UNIQUE, request_hash TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS access_grants_live ON access_grants(state, host, expires_at)",
    """CREATE TABLE IF NOT EXISTS access_modes (
      scope TEXT PRIMARY KEY, value TEXT NOT NULL, set_by TEXT NOT NULL, reason TEXT NOT NULL,
      set_at INTEGER NOT NULL, action_id TEXT)""",
    """CREATE TABLE IF NOT EXISTS access_hosts (
      host TEXT PRIMARY KEY, report_json TEXT NOT NULL, received_at INTEGER NOT NULL,
      generation INTEGER, applied_json TEXT)""",
    """CREATE TABLE IF NOT EXISTS access_logins (
      host TEXT NOT NULL, at INTEGER NOT NULL, pid INTEGER NOT NULL, user TEXT, source TEXT, port INTEGER,
      key_class TEXT NOT NULL, fingerprint TEXT, grant_id TEXT, PRIMARY KEY(host, at, pid))""",
    "CREATE INDEX IF NOT EXISTS access_logins_at ON access_logins(at)",
    """CREATE TABLE IF NOT EXISTS access_break_glass (
      host TEXT PRIMARY KEY, ok INTEGER NOT NULL, checked_at INTEGER NOT NULL, checked_by TEXT NOT NULL,
      detail TEXT NOT NULL)""",
)


class AccessError(ValueError):
    """A request the broker refuses outright (HTTP status attached)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _check(condition, message, status=400):
    if not condition:
        raise AccessError(status, message)


def ensure_schema(db) -> None:
    for sql in DDL:
        db.execute(sql)


# -- configuration ----------------------------------------------------------------

def settings(config: dict) -> dict:
    """The collector config's ``access`` section over the defaults; a bad value stops the collector at start.

    ``login_user`` is the Unix user agent sessions log in as; ``host_users`` overrides it per host.
    ``ca_key_file`` is the CA's private key (default: the systemd credential ``ssh-ca.key``).
    """
    value = config.get("access") or {}
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError("access takes only " + ", ".join(sorted(DEFAULTS)))
    out = dict(DEFAULTS, **value)
    if out["login_user"] is not None and (type(out["login_user"]) is not str or not USER.fullmatch(out["login_user"])):
        raise ValueError("access.login_user is a Unix user name")
    users = out["host_users"]
    if (not isinstance(users, dict) or len(users) > 256
            or any(type(k) is not str or not HOST.fullmatch(k) or type(v) is not str or not USER.fullmatch(v)
                   for k, v in users.items())):
        raise ValueError("access.host_users maps host names to Unix user names")
    if out["ca_key_file"] is not None and (type(out["ca_key_file"]) is not str
                                           or not out["ca_key_file"].startswith("/")):
        raise ValueError("access.ca_key_file is an absolute path")
    if type(out["ssh_keygen"]) is not str or not out["ssh_keygen"]:
        raise ValueError("access.ssh_keygen names the ssh-keygen program")
    grant = out["max_grant_seconds"]
    if type(grant) is not int or not MIN_GRANT <= grant <= MAX_GRANT:
        raise ValueError(f"access.max_grant_seconds is {MIN_GRANT}..{MAX_GRANT}")
    out["host_users"] = dict(users)
    return out


def users_for(conf: dict, host: str) -> list[str]:
    user = conf["host_users"].get(host) or conf["login_user"]
    return [user] if user else []


def effective(fleet_mode: str, override: str) -> str:
    """A host's mode: the fleet's when it follows, else its override (so one host can enforce while the fleet detects)."""
    return fleet_mode if override == "follow" else override


# -- SSH wire formats (pure) -------------------------------------------------------

def _read_string(blob: bytes, at: int) -> tuple[bytes, int]:
    _check(at + 4 <= len(blob), "truncated key")
    size = int.from_bytes(blob[at:at + 4], "big")
    _check(at + 4 + size <= len(blob), "truncated key")
    return blob[at + 4:at + 4 + size], at + 4 + size


def _read_uint64(blob: bytes, at: int) -> tuple[int, int]:
    _check(at + 8 <= len(blob), "truncated certificate")
    return int.from_bytes(blob[at:at + 8], "big"), at + 8


def fingerprint_of(blob: bytes) -> str:
    """OpenSSH's SHA256 fingerprint of a key blob (what ``ssh-keygen -l`` and sshd's logs print)."""
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def parse_public_key(text) -> dict:
    """One OpenSSH public key line, checked: ``{"type", "blob", "line", "fingerprint"}`` (the comment is dropped).

    Certificates, unknown types, malformed blobs and RSA keys under 3072 bits are refused.
    """
    _check(type(text) is str and 0 < len(text) <= MAX_PUBLIC_KEY, f"public_key is one OpenSSH public key line "
                                                                    f"of at most {MAX_PUBLIC_KEY} characters")
    _check("\n" not in text.strip() and "\r" not in text, "public_key is one line")
    _check(not wire.SECRET.search(text), "that is a private key; send the public half (the .pub file)")
    parts = text.strip().split()
    _check(len(parts) >= 2, "public_key is '<type> <base64> [comment]'")
    kind, encoded = parts[0], parts[1]
    _check(kind in KEY_TYPES, "public key type is one of " + ", ".join(sorted(KEY_TYPES)))
    try:
        blob = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise AccessError(400, "public key base64 is malformed") from None
    embedded, at = _read_string(blob, 0)
    _check(embedded == kind.encode(), "public key type does not match its blob")
    if kind == "ssh-rsa":
        _, at = _read_string(blob, at)
        modulus, at = _read_string(blob, at)
        bits = (len(modulus.lstrip(b"\0")) * 8)
        _check(bits >= MIN_RSA_BITS, f"an RSA key needs at least {MIN_RSA_BITS} bits")
    return {"type": kind, "blob": blob, "line": f"{kind} {encoded}", "fingerprint": fingerprint_of(blob)}


# Public key fields of each certified key type, between the nonce and the serial.
_CERT_FIELDS = {"ssh-ed25519": ("string",), "ssh-rsa": ("string", "string"),
                "ecdsa-sha2-nistp256": ("string", "string"), "ecdsa-sha2-nistp384": ("string", "string"),
                "ecdsa-sha2-nistp521": ("string", "string"), "sk-ssh-ed25519@openssh.com": ("string", "string"),
                "sk-ecdsa-sha2-nistp256@openssh.com": ("string", "string", "string")}
_CERT_SUFFIX = "-cert-v01@openssh.com"


def parse_certificate(text: str) -> dict:
    """The fields of an OpenSSH user certificate line that a grant depends on (PROTOCOL.certkeys)."""
    parts = text.strip().split()
    _check(len(parts) >= 2 and parts[0].endswith(_CERT_SUFFIX), "not an OpenSSH certificate", 500)
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError):
        raise AccessError(500, "the signed certificate is malformed") from None
    kind, at = _read_string(blob, 0)
    _check(kind == parts[0].encode(), "certificate type does not match its blob", 500)
    base = kind.decode()
    base = base[:-len(_CERT_SUFFIX)] if base.endswith(_CERT_SUFFIX) else base
    if base.startswith("sk-ssh-ed25519"):
        base = "sk-ssh-ed25519@openssh.com"
    elif base.startswith("sk-ecdsa-sha2-nistp256"):
        base = "sk-ecdsa-sha2-nistp256@openssh.com"
    _check(base in _CERT_FIELDS, "unknown certificate key type", 500)
    _, at = _read_string(blob, at)                     # nonce
    if base == "ssh-rsa":
        e, at = _read_string(blob, at)
        n, at = _read_string(blob, at)
        public = b"".join(len(x).to_bytes(4, "big") + x for x in (b"ssh-rsa", e, n))
    else:
        fields = []
        for _ in _CERT_FIELDS[base]:
            value, at = _read_string(blob, at)
            fields.append(value)
        public = b"".join(len(x).to_bytes(4, "big") + x for x in (base.encode(), *fields))
    serial, at = _read_uint64(blob, at)
    _check(at + 4 <= len(blob), "truncated certificate", 500)
    cert_type = int.from_bytes(blob[at:at + 4], "big")
    at += 4
    key_id, at = _read_string(blob, at)
    principals_blob, at = _read_string(blob, at)
    principals, p = [], 0
    while p < len(principals_blob):
        value, p = _read_string(principals_blob, p)
        principals.append(value.decode())
    valid_after, at = _read_uint64(blob, at)
    valid_before, at = _read_uint64(blob, at)
    _, at = _read_string(blob, at)                     # critical options
    _, at = _read_string(blob, at)                     # extensions
    _, at = _read_string(blob, at)                     # reserved
    ca, at = _read_string(blob, at)
    return {"type": cert_type, "serial": serial, "key_id": key_id.decode(), "principals": principals,
            "valid_after": valid_after, "valid_before": valid_before, "ca_fingerprint": fingerprint_of(ca),
            "key_fingerprint": fingerprint_of(public)}


# -- the certificate authority -----------------------------------------------------

def key_file_problem(info, euid: int) -> str | None:
    """Why a CA key file with this stat is not private, or None.

    It is owned by root or by this process (anyone else could replace it), and nobody but its owner and the
    root group may reach it. systemd hands the key to ci-fleetd as a credential that is root:root 0440 with an
    ACL for the service's dynamic user (deploy/install --ssh-ca), so read by the root group is private: members
    of gid 0 are administrators already. Any access by others, write by any group, or read by a group other
    than root, is not.
    """
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, euid) or mode & 0o007 or mode & 0o020
            or (mode & 0o070 and info.st_gid != 0)):
        return "the CA key file is not private (owned by root or ci-fleetd; only its owner and the root group may read it)"
    return None


class Signer:
    """The collector's SSH CA: ``ssh-keygen -s`` over the CA key file, which this process never reads."""

    def __init__(self, conf: dict, run=subprocess.run, environ=os.environ):
        path = conf.get("ca_key_file")
        if path is None and environ.get("CREDENTIALS_DIRECTORY"):
            path = str(Path(environ["CREDENTIALS_DIRECTORY"]) / "ssh-ca.key")
        self.key_file = path
        self.keygen = conf.get("ssh_keygen", "ssh-keygen")
        self.run = run
        self._public = None

    def unavailable(self) -> str | None:
        """Why no certificate can be signed now, or None."""
        if not self.key_file:
            return "no CA key: install the collector with --ssh-ca (docs/OPERATIONS.md)"
        try:
            info = os.stat(self.key_file)
        except OSError as error:
            return f"the CA key cannot be read ({error.strerror})"
        return key_file_problem(info, os.geteuid())

    def public_key(self) -> str | None:
        """The CA's public key line (``ssh-keygen -y``), cached; None when the key is unavailable."""
        if self._public is None and self.unavailable() is None:
            done = self.run([self.keygen, "-y", "-f", self.key_file], capture_output=True, text=True,
                            timeout=SIGN_TIMEOUT, check=False, stdin=subprocess.DEVNULL)
            if done.returncode == 0:
                try:
                    self._public = parse_public_key(done.stdout.strip())
                except AccessError:
                    return None
        return self._public["line"] if self._public else None

    def fingerprint(self) -> str | None:
        return self._public["fingerprint"] if self.public_key() else None

    def sign(self, public_line: str, *, key_id: str, principal: str, valid_after: int, valid_before: int,
             serial: int) -> str:
        """The certificate line for ``public_line``, checked field by field before it is returned."""
        reason = self.unavailable()
        _check(reason is None, f"brokering is unavailable: {reason}", 503)
        ca = self.fingerprint()
        _check(ca is not None, "brokering is unavailable: ssh-keygen cannot read the CA key", 503)
        with tempfile.TemporaryDirectory(prefix="ci-fleet-sign-") as scratch:
            key = Path(scratch) / "session.pub"
            key.write_text(public_line + "\n")
            # A session needs a shell and port forwarding; it never needs to hand the host its agent or X11.
            done = self.run([self.keygen, "-q", "-s", self.key_file, "-I", key_id, "-n", principal,
                             "-V", f"0x{valid_after:x}:0x{valid_before:x}", "-z", str(serial),
                             "-O", "no-agent-forwarding", "-O", "no-x11-forwarding", str(key)],
                            capture_output=True, text=True, timeout=SIGN_TIMEOUT, check=False,
                            stdin=subprocess.DEVNULL)
            cert_path = Path(scratch) / "session-cert.pub"
            _check(done.returncode == 0 and cert_path.exists(),
                   f"ssh-keygen could not sign ({(done.stderr or '').strip()[:160] or done.returncode})", 503)
            line = cert_path.read_text().strip()
        cert = parse_certificate(line)
        _check(cert["type"] == 1 and cert["principals"] == [principal] and cert["serial"] == serial
               and cert["key_id"] == key_id and cert["valid_after"] == valid_after
               and cert["valid_before"] == valid_before and cert["ca_fingerprint"] == ca
               and cert["key_fingerprint"] == parse_public_key(public_line)["fingerprint"],
               "the signed certificate does not say what was asked; nothing was issued", 500)
        return line


# -- the ledger --------------------------------------------------------------------

def _grant_row(columns, row) -> dict:
    value = dict(zip(columns, row))
    value["id"] = value.pop("grant_id")
    value["holder"] = json.loads(value.pop("holder_json"))
    value.pop("request_key", None)
    value.pop("request_hash", None)
    return value


def _text(value, name, limit=200):
    try:
        return wire.text(value, name, limit)
    except ValueError:
        raise AccessError(400, f"{name} is 1-{limit} printable characters with no secrets") from None


class AccessLedger:
    """Grants, modes, host applications and observed logins over the collector database and its journal."""

    def __init__(self, operations):
        self.ops = operations
        self.db = operations.db
        self.journal = operations.journal
        self.reports = {}  # host -> its latest access report, as received (held in memory: one per report cycle)

    # -- reads -------------------------------------------------------------------
    def _grants(self, where, args=()):
        cursor = self.db.execute("SELECT * FROM access_grants WHERE " + where, args)
        columns = [d[0] for d in cursor.description]
        return [_grant_row(columns, row) for row in cursor.fetchall()]

    def _claim(self, claim_id, now):
        """The ledger row of an active hold (read inside this ledger's transaction: the store lock is held)."""
        row = self.db.execute("SELECT claim_id,kind,resources_json,holder_json,expires_at,pause_json FROM fleet_claims "
                              "WHERE claim_id=? AND state='active' AND expires_at>?", (claim_id, now)).fetchone()
        if not row:
            return None
        return {"id": row[0], "kind": row[1], "resources": json.loads(row[2]), "holder": json.loads(row[3]),
                "expires_at": row[4], "pause": json.loads(row[5] or "null")}

    def _modes_locked(self):
        rows = self.db.execute("SELECT scope,value,set_by,reason,set_at,action_id FROM access_modes").fetchall()
        fleet = {"mode": "off", "set_by": None, "reason": None, "set_at": None}
        hosts = {}
        for scope, value, by, reason, at, _ in rows:
            entry = {"set_by": by, "reason": reason, "set_at": at}
            if scope == "fleet":
                fleet = dict(entry, mode=value)
            elif scope.startswith("host:"):
                hosts[scope[5:]] = dict(entry, override=value)
        return {"fleet": fleet, "hosts": hosts, "generation": self.ops._get("access_generation", 0)}

    def modes(self) -> dict:
        with self.ops._transaction(write=False):
            return self._modes_locked()

    def mode_for(self, host: str, modes: dict) -> str:
        override = (modes["hosts"].get(host) or {}).get("override", "follow")
        return effective(modes["fleet"]["mode"], override)

    def view(self, now: int, *, history: int = 0, host: str | None = None) -> dict:
        _check(type(history) is int and 0 <= history <= 100, "history is 0..100")
        with self.ops._transaction(write=False):
            clause, args = ("AND host=? ", (host,)) if host else ("", ())
            active = self._grants("state='active' AND expires_at>? " + clause + "ORDER BY expires_at,grant_id",
                                  (now, *args))
            ended = self._grants("NOT (state='active' AND expires_at>?) " + clause +
                                 "ORDER BY COALESCE(ended_at,expires_at) DESC,grant_id LIMIT ?",
                                 (now, *args, history)) if history else []
        for row in ended:
            if row["state"] == "active":  # its expiry is journaled by the next write
                row.update(state="expired", ended_at=row["expires_at"], ended_by="ttl")
        return {"schema_version": 1, "now": now, "active": active, "ended": ended}

    def principals_for(self, host: str, now: int) -> list[dict]:
        """What the host's agent writes into its principals files: active grants on it whose claim is live."""
        with self.ops._transaction(write=False):
            rows = self.db.execute(
                "SELECT g.principal,g.user,g.expires_at FROM access_grants g JOIN fleet_claims c "
                "ON c.claim_id=g.claim_id WHERE g.host=? AND g.state='active' AND g.expires_at>? "
                "AND c.state='active' AND c.expires_at>? ORDER BY g.expires_at,g.principal LIMIT ?",
                (host, now, now, MAX_ACTIVE_GRANTS)).fetchall()
        return [{"principal": p, "user": u, "expires_at": e} for p, u, e in rows]

    # -- journal helpers -----------------------------------------------------------
    def _action(self, actor, action, public, now, *, scope, request_key=None, state):
        generation = self.ops._get("collector_generation")
        row, created = self.journal._request_locked(
            actor, {"action": action}, now, generation, scope=scope, request_key=request_key,
            public_request=public, transport=TRANSPORT, state=state, origin="operator")
        return row, created

    def _transition(self, action_id, state, kind, now, detail, *, ended=False):
        row = self.journal._row(action_id) if action_id else None
        if row is not None:
            self.journal._transition(row, state, kind, now, detail=detail,
                                     protection="history_only" if ended else None, source_kind="operator")

    def _event(self, action_id, kind, now, payload):
        row = self.journal._row(action_id) if action_id else None
        if row is not None:
            self.journal._event(kind, row, now, payload=payload)

    # -- expiry --------------------------------------------------------------------
    def _expire(self, now):
        """End every grant past its TTL or whose claim has ended. Caller holds the transaction."""
        due = self._grants("state='active' AND (expires_at<=? OR claim_id NOT IN (SELECT claim_id FROM fleet_claims "
                           "WHERE state='active' AND expires_at>?)) ORDER BY expires_at LIMIT 256", (now, now))
        for row in due:
            expired = row["expires_at"] <= now
            state, reason = ("expired", "ttl passed") if expired else ("ended", "its claim or intent ended")
            self.db.execute("UPDATE access_grants SET state=?,ended_at=?,ended_by=?,end_reason=? WHERE grant_id=?",
                            (state, min(now, row["expires_at"]), "ttl" if expired else "claim", reason, row["id"]))
            self._transition(row["action_id"], f"grant_{state}", f"access_{state}", now,
                             {"ended_at": min(now, row["expires_at"]), "reason": reason}, ended=True)
        ended = self.db.execute("SELECT COUNT(*) FROM access_grants WHERE state!='active'").fetchone()[0]
        if ended > HISTORY_ROWS:
            self.db.execute("DELETE FROM access_grants WHERE grant_id IN (SELECT grant_id FROM access_grants "
                            "WHERE state!='active' ORDER BY ended_at,grant_id LIMIT ?)", (ended - HISTORY_ROWS,))
        self.db.execute("DELETE FROM access_logins WHERE at<?", (now - LOGIN_RETENTION,))
        rows = self.db.execute("SELECT COUNT(*) FROM access_logins").fetchone()[0]
        if rows > LOGIN_ROWS:
            self.db.execute("DELETE FROM access_logins WHERE rowid IN (SELECT rowid FROM access_logins "
                            "ORDER BY at LIMIT ?)", (rows - LOGIN_ROWS,))

    def expire_due(self, now: int) -> None:
        """The poll's pass: a read, and a write only when a grant is due to end."""
        with self.ops._transaction(write=False):
            due = self.db.execute(
                "SELECT 1 FROM access_grants WHERE state='active' AND (expires_at<=? OR claim_id NOT IN "
                "(SELECT claim_id FROM fleet_claims WHERE state='active' AND expires_at>?)) LIMIT 1",
                (now, now)).fetchone() or self.db.execute(
                "SELECT 1 FROM access_logins WHERE at<? LIMIT 1", (now - LOGIN_RETENTION,)).fetchone() or self.db.execute(
                "SELECT COUNT(*)>? FROM access_logins", (LOGIN_ROWS,)).fetchone()[0]
        if due:
            with self.ops._transaction():
                self._expire(now)

    # -- grants --------------------------------------------------------------------
    def grant(self, actor: str, body: dict, conf: dict, signer: Signer, now: int, *, denied=frozenset(),
              host_ready=lambda host: "") -> dict:
        """Sign the holder's public key for one host of its active claim or intent.

        ``denied`` holds fingerprints that may never be certified (the shared and break-glass keys a host
        reported), so a grant cannot launder a key the modes decide on.
        """
        fields = {"request_id", "holder", "claim", "public_key", "host", "user", "ttl"}
        _check(type(body) is dict and set(body) <= fields,
               "a grant is {request_id, holder, claim, public_key, host?, user?, ttl?}")
        request_id = body.get("request_id")
        _check(type(request_id) is str and wire.ID.fullmatch(request_id), "request_id is 32 lowercase hex")
        holder = body.get("holder")
        _check(type(holder) is dict and set(holder) <= {"harness", "session", "effort"}
               and type(holder.get("session")) is str and SESSION.fullmatch(holder["session"]),
               "holder is {harness, session, effort?}")
        claim_id = body.get("claim")
        _check(type(claim_id) is str and wire.ID.fullmatch(claim_id), "claim is a claim or intent ID (32 hex)")
        key = parse_public_key(body.get("public_key"))
        _check(key["fingerprint"] not in denied,
               "that key is the shared deploy key or the break-glass key; generate a session key (ssh-keygen -t ed25519)")
        ttl = body.get("ttl")
        _check(ttl is None or (type(ttl) is int and MIN_GRANT <= ttl <= MAX_GRANT), f"ttl is {MIN_GRANT}..{MAX_GRANT}")
        digest = wire.digest({k: body.get(k) for k in ("holder", "claim", "public_key", "host", "user", "ttl")})
        request_key = f"{actor}:{request_id}"
        with self.ops._transaction():
            self._expire(now)
            found = self._grants("request_key=?", (request_key,))
            if found:
                _check(self.db.execute("SELECT request_hash FROM access_grants WHERE grant_id=?",
                                       (found[0]["id"],)).fetchone()[0] == digest,
                       "request_id already names a different grant", 409)
                return {"granted": True, "grant": found[0], "replayed": True,
                        "certificate": None, "note": "a replay returns the record; the certificate was returned once"}
            claim = self._claim(claim_id, now)
            _check(claim is not None, "no active claim or intent with that ID", 404)
            who = claim["holder"]
            _check(who.get("login") == actor and who.get("session") == holder["session"],
                   f"held by {who.get('login')}/{who.get('session')}; only the holding session may ask for access", 403)
            _check(not claim["pause"] or claim["pause"]["started_at"],
                   "that claim has not started: its runner has yet to finish and stop (ci-fleet claim wait)", 409)
            hosts = sorted({r[5:] for r in claim["resources"] if r.startswith("host:")})
            _check(hosts, "that intent names no host; access is granted to a host:… resource")
            host = body.get("host")
            if host is None:
                _check(len(hosts) == 1, "the intent names several hosts; say which with host")
                host = hosts[0]
            _check(type(host) is str and host in hosts, f"the hold covers {', '.join(hosts)}, not {host}", 403)
            # A certificate the host's sshd would refuse is not issued: the session would only find out at login.
            why = host_ready(host)
            _check(not why, f"{host} cannot take a brokered certificate now: {why} (docs/OPERATIONS.md)", 409)
            allowed = users_for(conf, host)
            _check(allowed, "access.login_user is not configured on the collector", 503)
            user = body.get("user") or allowed[0]
            _check(type(user) is str and user in allowed, f"access to {host} is as {', '.join(allowed)}", 403)
            live = self.db.execute("SELECT COUNT(*) FROM access_grants WHERE state='active'").fetchone()[0]
            _check(live < MAX_ACTIVE_GRANTS, f"the broker holds its limit of {MAX_ACTIVE_GRANTS} active grants", 503)
            mine = self.db.execute("SELECT COUNT(*) FROM access_grants WHERE state='active' AND claim_id=?",
                                   (claim_id,)).fetchone()[0]
            _check(mine < MAX_GRANTS_PER_CLAIM, f"a hold has at most {MAX_GRANTS_PER_CLAIM} active grants; revoke one", 409)
            expires = min(claim["expires_at"], now + conf["max_grant_seconds"], now + (ttl or MAX_GRANT))
            grant_id = secrets.token_hex(16)
            principal = PRINCIPAL_PREFIX + grant_id
            serial = secrets.randbits(63)
            key_id = f"{KEY_ID_PREFIX}{grant_id}:{actor}:{holder['session']}"[:200]
            # Sign before recording: a signing failure leaves no grant behind; the record and the
            # journal entry are written in the same transaction as the check that admitted it.
            cert = signer.sign(key["line"], key_id=key_id, principal=principal, valid_after=now - SKEW,
                               valid_before=expires, serial=serial)
            public = {"action": "access_grant", "target": [f"host:{host}"], "claim": claim_id, "user": user,
                      "principal": principal, "serial": serial, "fingerprint": key["fingerprint"],
                      "holder": {"login": actor, **{k: holder.get(k) for k in ("harness", "session", "effort")}},
                      "expires_at": expires, "ca": signer.fingerprint()}
            action, created = self._action(actor, "access_grant", public, now, scope="access", request_key=request_id,
                                           state="grant_requested")
            _check(created, "request_id was already used; send a new one", 409)
            self.db.execute(
                "INSERT INTO access_grants (grant_id,claim_id,host,user,principal,serial,fingerprint,holder_json,state,"
                "issued_at,expires_at,action_id,request_key,request_hash) VALUES (?,?,?,?,?,?,?,?,'active',?,?,?,?,?)",
                (grant_id, claim_id, host, user, principal, serial, key["fingerprint"], json.dumps(public["holder"]),
                 now, expires, action["action_id"], request_key, digest))
            self.journal._transition(action, "grant_active", "access_granted", now,
                                     detail={"grant_id": grant_id, "expires_at": expires})
            grant = self._grants("grant_id=?", (grant_id,))[0]
        result = {"granted": True, "grant": grant, "certificate": cert, "host": host, "user": user}
        if why is None:
            result["warning"] = (f"{host}'s agent has not reported whether it accepts brokered certificates; "
                                 "if ssh refuses this one, access is not installed there yet")
        return result

    def revoke(self, grant_id: str, actor: str, body: dict, now: int, *, controller=None) -> dict:
        """End a grant before its expiry: its holder session, the same login with force and a reason, the live
        controller, or a human operator (harness ``human``) with a reason."""
        _check(type(grant_id) is str and wire.ID.fullmatch(grant_id), "grant ID is 32 lowercase hex")
        _check(type(body) is dict and set(body) <= {"session", "harness", "reason", "force"},
               "revoke takes session, harness, reason and force")
        session = body.get("session")
        _check(type(session) is str and SESSION.fullmatch(session), "session names the revoking session")
        reason = _text(body["reason"], "reason") if body.get("reason") is not None else None
        with self.ops._transaction():
            self._expire(now)
            found = self._grants("grant_id=?", (grant_id,))
            _check(found, "no such grant", 404)
            row = found[0]
            _check(row["state"] == "active", f"it is already {row['state']}", 409)
            holder = row["holder"]
            if holder.get("login") == actor and holder.get("session") == session:
                role = "holder"
            elif controller and controller.get("login") == actor and controller.get("session") == session:
                role = "controller"
            elif body.get("harness") == "human" and reason:
                role = "human"
            elif body.get("force") is True and holder.get("login") == actor and reason:
                role = "forced"
            else:
                raise AccessError(403, f"held by {holder.get('login')}/{holder.get('session')}; the holder, the "
                                       "controller, or a human operator with a reason may revoke it")
            by = f"{actor}/{session}"
            self.db.execute("UPDATE access_grants SET state='revoked',ended_at=?,ended_by=?,end_reason=? "
                            "WHERE grant_id=?", (now, by, reason, grant_id))
            self._transition(row["action_id"], "grant_revoked", "access_revoked", now,
                             {"ended_by": by, "as": role, "reason": reason}, ended=True)
            return {"ok": True, "grant": self._grants("grant_id=?", (grant_id,))[0], "as": role}

    # -- modes ---------------------------------------------------------------------
    def set_mode(self, actor: str, body: dict, now: int, known_hosts=None) -> dict:
        """Change the fleet mode or one host's override. Always recorded; readiness never refuses it."""
        _check(type(body) is dict and set(body) <= {"scope", "mode", "reason"} and {"scope", "mode", "reason"} <= set(body),
               "a mode change is {scope: fleet|<host>, mode, reason}")
        scope, mode = body["scope"], body["mode"]
        reason = _text(body["reason"], "reason")
        if scope == "fleet":
            _check(mode in MODES, "the fleet mode is one of " + ", ".join(MODES))
            key = "fleet"
        else:
            _check(type(scope) is str and HOST.fullmatch(scope), "scope is fleet or a host name")
            _check(known_hosts is None or scope in known_hosts, f"{scope} is not a host the collector knows", 404)
            _check(mode in OVERRIDES, "a host override is one of " + ", ".join(OVERRIDES))
            key = "host:" + scope
        with self.ops._transaction():
            before = self._modes_locked()
            previous = (before["fleet"]["mode"] if key == "fleet"
                        else (before["hosts"].get(scope) or {}).get("override", "follow"))
            generation = before["generation"] + 1
            action, _ = self._action(actor, "access_mode", {"action": "access_mode", "target": [key], "mode": mode,
                                                            "previous": previous, "reason": reason}, now,
                                     scope="access-mode", state="mode_requested")
            if key != "fleet" and mode == "follow":
                self.db.execute("DELETE FROM access_modes WHERE scope=?", (key,))
            else:
                self.db.execute("INSERT INTO access_modes VALUES (?,?,?,?,?,?) ON CONFLICT(scope) DO UPDATE SET "
                                "value=excluded.value,set_by=excluded.set_by,reason=excluded.reason,"
                                "set_at=excluded.set_at,action_id=excluded.action_id",
                                (key, mode, actor, reason, now, action["action_id"]))
            self.ops._set("access_generation", generation)
            self.ops._set("access_mode_action", action["action_id"])
            self.journal._transition(action, "mode_recorded", "access_mode_changed", now,
                                     detail={"scope": key, "from": previous, "to": mode, "generation": generation},
                                     protection="history_only")
            after = self._modes_locked()
            # A host override wins over the fleet mode, so a fleet change leaves these hosts as they are.
            overridden = sorted(h for h, v in after["hosts"].items() if v["override"] != "follow")
            return after | {"changed": {"scope": key, "from": previous, "to": mode},
                            "overridden": {h: after["hosts"][h]["override"] for h in overridden}}

    # -- what hosts report -----------------------------------------------------------
    def ingest(self, host: str, report, now: int) -> None:
        """A host agent's ``access`` section: its applied mode, checks, logins and live sessions.

        Logins are kept for readiness (shared-key use in the last 24 hours) and journaled as grant uses and
        break-glass logins. A host's first application of a new mode generation is journaled on that mode
        change; so is a failure or a hold.
        """
        report = clean_report(report)
        if report is None:
            return
        applied = {k: report.get(k) for k in ("wanted", "applied", "held", "error")}
        generation = report.get("generation")
        self.reports[host] = dict(report, received_at=now)  # every report; the database only on a change
        with self.ops._transaction(write=False):
            previous = self.db.execute("SELECT generation,applied_json,report_json FROM access_hosts WHERE host=?",
                                       (host,)).fetchone()
        stored = dict(report, logins=[], sessions=[], ended=[])
        changed = previous is None or previous[0] != generation or json.loads(previous[1] or "{}") != applied
        if not changed and not report["logins"] and not report["ended"] and json.loads(previous[2]) == stored:
            return
        with self.ops._transaction():
            self.db.execute("INSERT INTO access_hosts VALUES (?,?,?,?,?) ON CONFLICT(host) DO UPDATE SET "
                            "report_json=excluded.report_json,received_at=excluded.received_at,"
                            "generation=excluded.generation,applied_json=excluded.applied_json",
                            (host, json.dumps(stored), now, generation, json.dumps(applied)))
            if changed and generation is not None:
                kind = ("access_mode_failed" if applied["error"] else "access_mode_held" if applied["held"]
                        else "access_mode_applied")
                self._event(self.ops._get("access_mode_action"), kind, now,
                            {"host": host, "generation": generation, **applied})
            for item in report["ended"]:
                found = self._grants("grant_id=? AND host=?", (item["grant"], host))
                if found:
                    self._event(found[0]["action_id"], "access_connection_ended", now,
                                {"host": host, "pid": item["pid"], "at": item["at"]})
            for login in report["logins"]:
                inserted = self.db.execute(
                    "INSERT OR IGNORE INTO access_logins VALUES (?,?,?,?,?,?,?,?,?)",
                    (host, login["at"], login["pid"], login.get("user"), login.get("source"), login.get("port"),
                     login["key"], login.get("fingerprint"), login.get("grant"))).rowcount
                if not inserted:
                    continue
                if login["key"] == "grant" and login.get("grant"):
                    self._note_use(host, login, now)
                elif login["key"] == "break_glass" and self.db.execute(
                        "SELECT COUNT(*) FROM access_logins WHERE host=? AND key_class='break_glass' AND at>?",
                        (host, login["at"] - 3600)).fetchone()[0] <= BREAK_GLASS_JOURNALED:
                    # Every break-glass login is kept in access_logins; the first few per host and hour are actions.
                    action, _ = self._action("ci-fleet-agent", "break_glass_login",
                                             {"action": "break_glass_login", "target": [f"host:{host}"],
                                              "user": login.get("user"), "source": login.get("source"),
                                              "at": login["at"]}, now, scope="access-break-glass",
                                             request_key=hashlib.sha256(
                                                 f"{host}:{login['at']}:{login['pid']}".encode()).hexdigest()[:32],
                                             state="observed")
                    self.journal._transition(action, "observed", "access_break_glass_used", now,
                                             detail={"host": host, "at": login["at"]}, protection="history_only")

    def _note_use(self, host, login, now):
        found = self._grants("grant_id=?", (login["grant"],))
        if not found:
            return
        grant = found[0]
        if grant["host"] != host:
            return  # a certificate used on a host it was not granted for never matches its principal there
        self.db.execute("UPDATE access_grants SET uses=uses+1,first_used_at=COALESCE(first_used_at,?),last_used_at=? "
                        "WHERE grant_id=?", (login["at"], login["at"], grant["id"]))
        if grant["uses"] < USES_JOURNALED:
            self._event(grant["action_id"], "access_used", now,
                        {"host": host, "at": login["at"], "source": login.get("source"), "use": grant["uses"] + 1})

    def host_states(self) -> dict:
        """Each host's latest access report: this process's, else the last one stored (after a restart)."""
        with self.ops._transaction(write=False):
            rows = self.db.execute("SELECT host,report_json,received_at FROM access_hosts").fetchall()
        states = {host: dict(json.loads(report), received_at=at) for host, report, at in rows}
        states.update(self.reports)
        return states

    def logins_since(self, since: int) -> list[dict]:
        with self.ops._transaction(write=False):
            rows = self.db.execute("SELECT host,at,pid,user,source,port,key_class,fingerprint,grant_id "
                                   "FROM access_logins WHERE at>=? ORDER BY at", (since,)).fetchall()
        return [{"host": h, "at": a, "pid": p, "user": u, "source": s, "port": port, "key": k, "fingerprint": f,
                 "grant": g} for h, a, p, u, s, port, k, f, g in rows]

    def record_break_glass(self, actor: str, body: dict, now: int, known_hosts=None) -> dict:
        """End-to-end break-glass results from ``ci-fleet access verify-break-glass``, journaled."""
        _check(type(body) is dict and set(body) == {"results"} and type(body["results"]) is list
               and 1 <= len(body["results"]) <= 64, "send {results: [{host, ok, detail}]} for 1..64 hosts")
        results = []
        for item in body["results"]:
            _check(type(item) is dict and set(item) <= {"host", "ok", "detail"} and type(item.get("host")) is str
                   and HOST.fullmatch(item["host"]) and type(item.get("ok")) is bool, "a result is {host, ok, detail}")
            _check(known_hosts is None or item["host"] in known_hosts, f"{item['host']} is not a host the collector knows", 404)
            detail = _text(item.get("detail") or ("login succeeded" if item["ok"] else "login failed"), "detail")
            results.append((item["host"], item["ok"], detail))
        with self.ops._transaction():
            action, _ = self._action(actor, "break_glass_check", {"action": "break_glass_check",
                                                                  "target": [f"host:{h}" for h, _, _ in results],
                                                                  "results": [[h, ok] for h, ok, _ in results]},
                                     now, scope="access-break-glass-check", state="observed")
            for host, ok, detail in results:
                self.db.execute("INSERT INTO access_break_glass VALUES (?,?,?,?,?) ON CONFLICT(host) DO UPDATE SET "
                                "ok=excluded.ok,checked_at=excluded.checked_at,checked_by=excluded.checked_by,"
                                "detail=excluded.detail", (host, int(ok), now, actor, detail))
            self.journal._transition(action, "observed", "access_break_glass_checked", now,
                                     detail={"failed": [h for h, ok, _ in results if not ok]}, protection="history_only")
        return {"ok": True, "recorded": len(results)}

    def break_glass_checks(self) -> dict:
        with self.ops._transaction(write=False):
            rows = self.db.execute("SELECT host,ok,checked_at,checked_by,detail FROM access_break_glass").fetchall()
        return {h: {"ok": bool(ok), "at": at, "by": by, "detail": d} for h, ok, at, by, d in rows}


# -- the agent's report, bounded ---------------------------------------------------

def _int(value, low=0, high=2 ** 63):
    return value if type(value) is int and low <= value <= high else None


def _str(value, pattern=None, limit=200):
    if type(value) is not str or not value or len(value) > limit:
        return None
    if pattern is not None and not pattern.fullmatch(value):
        return None
    return value


def clean_login(item) -> dict | None:
    if not isinstance(item, dict):
        return None
    at, pid, key = _int(item.get("at"), 1), _int(item.get("pid"), 1, 2 ** 31), item.get("key")
    if at is None or pid is None or key not in KEY_CLASSES:
        return None
    out = {"at": at, "pid": pid, "key": key}
    for name, pattern in (("user", USER), ("source", ADDRESS), ("fingerprint", FINGERPRINT), ("grant", wire.ID)):
        value = _str(item.get(name), pattern, 64)
        if value:
            out[name] = value
    if _int(item.get("port"), 1, 65535):
        out["port"] = item["port"]
    if key == "grant" and "grant" not in out:
        out["key"] = "certificate"
    return out


def clean_report(report) -> dict | None:
    """The agent's ``access`` section with only well-typed, bounded fields; None when it is not one."""
    if not isinstance(report, dict) or report.get("schema") != 1:
        return None
    out = {"schema": 1, "installed": report.get("installed") is True}
    for name in ("wanted", "applied"):
        out[name] = report.get(name) if report.get(name) in MODES else None
    out["generation"] = _int(report.get("generation"))
    out["applied_at"] = _int(report.get("applied_at"))
    for name in ("held", "error"):
        out[name] = _str(report.get(name), None, 300)
    checks = report.get("checks") if isinstance(report.get("checks"), dict) else {}
    out["checks"] = {
        "at": _int(checks.get("at")),
        "ca_fingerprints": [f for f in (checks.get("ca_fingerprints") or [])[:8] if _str(f, FINGERPRINT)]
        if isinstance(checks.get("ca_fingerprints"), list) else [],
        "break_glass": checks.get("break_glass") if checks.get("break_glass") in ("verified", "missing", "unverifiable")
        else None,
        "break_glass_detail": _str(checks.get("break_glass_detail"), None, 300),
        "managed": checks.get("managed") is True,
        "shared_elsewhere": [p for p in (checks.get("shared_elsewhere") or [])[:8] if _str(p, None, 200)]
        if isinstance(checks.get("shared_elsewhere"), list) else [],
        "denied_fingerprints": [f for f in (checks.get("denied_fingerprints") or [])[:16] if _str(f, FINGERPRINT)]
        if isinstance(checks.get("denied_fingerprints"), list) else [],
    }
    logins = report.get("logins") if isinstance(report.get("logins"), list) else []
    out["logins"] = [x for x in (clean_login(i) for i in logins[:MAX_REPORT_LOGINS]) if x]
    ended = report.get("ended") if isinstance(report.get("ended"), list) else []
    out["ended"] = [x for x in (clean_login(i) for i in ended[:MAX_REPORT_LOGINS]) if x and x.get("grant")]
    sessions = report.get("sessions") if isinstance(report.get("sessions"), list) else []
    out["sessions"] = [x for x in (clean_login(i) for i in sessions[:MAX_REPORT_SESSIONS]) if x]
    return out


def desired(modes: dict, host: str, principals: list[dict]) -> dict:
    """The ``access`` section of the collector's reply to a host agent's report."""
    return {"schema": 1, "mode": effective(modes["fleet"]["mode"],
                                           (modes["hosts"].get(host) or {}).get("override", "follow")),
            "generation": modes["generation"], "principals": principals}


# -- readiness ---------------------------------------------------------------------

COLLECTOR_DOWN = ("If ci-fleetd is down or unreachable: certificates already issued stay valid until they expire; "
                  "no new grants are issued; each host keeps the mode it last applied; the break-glass key reaches "
                  "every host under every mode, because it lives in the user's own authorized_keys, which no mode "
                  "touches.")


def readiness(*, modes: dict, hosts: list[str], states: dict, logins: list[dict], checks: dict, grants: list[dict],
              ca_fingerprint: str | None, signing: str | None, now: int, stale: int = 120) -> dict:
    """Per host: what it trusts, what it applied, what its break-glass checks say, and who would be refused.

    Advisory only: nothing here gates a mode change.
    """
    rows = []
    since = now - LOGIN_WINDOW
    for host in sorted(set(hosts) | set(states)):
        state = states.get(host)
        wanted = effective(modes["fleet"]["mode"], (modes["hosts"].get(host) or {}).get("override", "follow"))
        mine = [x for x in logins if x["host"] == host and x["at"] >= since]
        shared = {(x["at"], x["pid"]) for x in mine if x["key"] == "shared"}
        other = {(x["at"], x["pid"]) for x in mine if x["key"] in ("other", "certificate")}
        sources = sorted({x.get("source") or "?" for x in mine if x["key"] == "shared"})
        row = {"host": host, "mode": {"wanted": wanted, "override": (modes["hosts"].get(host) or {}).get("override",
                                                                                                         "follow")},
               "shared_key_sessions_24h": len(shared), "shared_key_sources_24h": sources[:16],
               "other_key_sessions_24h": len(other),
               "grants": len([g for g in grants if g["host"] == host]),
               "break_glass_login_check": checks.get(host)}
        if state is None:
            row.update(agent="not_reported", ca_trusted=None, problems=[
                "the agent does not report access: it predates brokering, or the host is not installed with --access"])
            rows.append(row)
            continue
        c = state["checks"]
        problems = []
        current = state.get("generation") == modes["generation"]
        age = now - state["received_at"]
        if age > stale:
            problems.append(f"the agent's last access report is {age} s old")
        if not state["installed"]:
            problems.append("access files are not installed on this host (deploy/install agent --access)")
        if state.get("error"):
            problems.append(f"the agent cannot apply the mode: {state['error']}")
        if state.get("held"):
            problems.append(f"enforce is held on this host: {state['held']}")
        if not current:
            problems.append("the agent has not applied the latest mode change yet")
        elif state.get("applied") != wanted and not state.get("held"):
            problems.append(f"the agent applied {state.get('applied')}, not {wanted}")
        trusted = bool(ca_fingerprint) and ca_fingerprint in c["ca_fingerprints"]
        if not trusted:
            problems.append("sshd here does not trust the coordinator's CA")
        if c["break_glass"] != "verified":
            problems.append("the break-glass key is not verified here" + (
                f" ({c['break_glass_detail']})" if c.get("break_glass_detail") else ""))
        if c["shared_elsewhere"]:
            problems.append("the shared key is also in " + ", ".join(c["shared_elsewhere"]) +
                            ", so enforce cannot refuse it")
        if shared:
            problems.append(f"{len(shared)} sessions used the shared key directly in the last 24 h; enforce "
                            + ("refuses them now" if state.get("applied") == "enforce" else "would refuse them"))
        row.update(agent="reporting", reported_at=state["received_at"], installed=state["installed"],
                   applied=state.get("applied"), applied_at=state.get("applied_at"), current=current,
                   held=state.get("held"), error=state.get("error"), ca_trusted=trusted,
                   ca_fingerprints=c["ca_fingerprints"], break_glass=c["break_glass"],
                   break_glass_detail=c.get("break_glass_detail"), break_glass_checked_at=c.get("at"),
                   shared_elsewhere=c["shared_elsewhere"], open_sessions=len(state["sessions"]), problems=problems)
        rows.append(row)
    return {"schema_version": 1, "now": now, "fleet": modes["fleet"], "generation": modes["generation"],
            "overrides": modes["hosts"], "ca": {"fingerprint": ca_fingerprint, "signing": signing or "available"},
            "hosts": rows, "collector_down": COLLECTOR_DOWN,
            "advisory": "Readiness never blocks a mode change; it says what would break."}


def open_connections(states: dict, grant: dict) -> int:
    state = states.get(grant["host"]) or {}
    return len([s for s in state.get("sessions") or () if s.get("grant") == grant["id"]])
