"""The fleet controller role and its inbox, beside the coordination ledger in the collector database.

"Fleet controller" is a role, not a session: one agent session at a time
holds a lease on it in ``ci-fleetd``. The holder takes it, heartbeats it,
hands it to a named session or releases it; it frees itself when heartbeats
stop for longer than the collector's ``coordination.controller_timeout``.
A person signed in with the forge token (declaring harness ``human``) may
revoke it.

The inbox holds requests to the controller: approve a change intent that
overlaps active holds, preempt or shorten someone else's hold, an exception
to policy, or a question. Each has a requester, the resources it concerns,
its conflicts and a state:

    pending -> approved | queued | denied | expired | withdrawn
    queued  -> approved | denied | expired | withdrawn

Routine claims and non-conflicting intents never come here. A pending or
queued intent is admitted on its own once nothing it conflicts with is
active, so with no live controller conflicting intents wait rather than fail.
The live controller or a person decides; deciding an intent or a preemption
acts through ``ClaimsLedger``, in the same ``BEGIN IMMEDIATE`` transaction
that reads the holds, so a decision cannot race a hold's expiry.

Every transition is an operations-journal action (transport
``coordination``): one action per controller tenure and one per request.
Heartbeats only move the lease's clock and are not journaled.
See docs/OPERATIONS.md.
"""
from __future__ import annotations

import json
import re
import secrets

from . import action_protocol as wire
from . import claims
from .claims import ClaimError, _check
from .operations_store import OperationsError

KINDS = ("intent", "preempt", "exception", "question")
STATES = ("pending", "approved", "queued", "denied", "expired", "withdrawn")
OPEN = ("pending", "queued")
DECISIONS = {"approve": "approved", "queue": "queued", "deny": "denied"}
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
DEFAULT_TIMEOUT = 900     # every heartbeat is a model turn for an agent controller; due at a third of it
MIN_TIMEOUT, MAX_TIMEOUT = 60, 3600
MAX_OPEN = 32             # open requests are potentially-active journal actions, like holds
HISTORY_ROWS = 500
MAX_TEXT = 500

DDL = (
    """CREATE TABLE IF NOT EXISTS fleet_controller (
      role TEXT PRIMARY KEY CHECK(role='controller'),
      holder_json TEXT, taken_at INTEGER, heartbeat_at INTEGER, beats INTEGER NOT NULL DEFAULT 0, action_id TEXT,
      epoch INTEGER NOT NULL, version INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS fleet_requests (
      seq INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL UNIQUE,
      kind TEXT NOT NULL CHECK(kind IN ('intent','preempt','exception','question')),
      state TEXT NOT NULL CHECK(state IN ('pending','approved','queued','denied','expired','withdrawn')),
      requester_json TEXT NOT NULL, resources_json TEXT NOT NULL, summary TEXT NOT NULL,
      detail_json TEXT NOT NULL, conflicts_json TEXT NOT NULL, outcome_json TEXT NOT NULL,
      reason TEXT, decided_by_json TEXT, request_key TEXT NOT NULL UNIQUE, request_hash TEXT NOT NULL,
      action_id TEXT, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, decided_at INTEGER,
      version INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS fleet_requests_open ON fleet_requests(state, expires_at)",
)


def ensure_schema(db) -> None:
    for sql in DDL:
        db.execute(sql)


def valid_timeout(value) -> int:
    if type(value) is not int or not MIN_TIMEOUT <= value <= MAX_TIMEOUT:
        raise ValueError(f"coordination.controller_timeout is {MIN_TIMEOUT}..{MAX_TIMEOUT} seconds")
    return value


def _lease_of(row) -> dict:
    if row is None:
        return {"holder": None, "taken_at": None, "heartbeat_at": None, "action_id": None, "epoch": 0, "beats": 0}
    holder, taken, beat, action_id, epoch, beats = row
    return {"holder": json.loads(holder) if holder else None, "taken_at": taken, "heartbeat_at": beat,
            "action_id": action_id, "epoch": epoch, "beats": beats}


def _who(holder: dict) -> str:
    return f"{holder['login']}/{holder['harness']}/{holder['session']}"


def _conflict(claim: dict) -> dict:
    return {"id": claim["id"], "kind": claim["kind"], "resources": claim["resources"],
            "holder": {k: claim["holder"].get(k) for k in ("login", "harness", "session", "effort")},
            "expires_at": claim["expires_at"], "text": claims._holder_text(claim)}


class Controller:
    """The role lease and the inbox over the collector database, the ledger and the operations journal."""

    def __init__(self, operations, ledger, timeout: int = DEFAULT_TIMEOUT):
        self.ops = operations
        self.db = operations.db
        self.journal = operations.journal
        self.ledger = ledger
        self.timeout = timeout
        ledger.inbox = self

    # -- journal ---------------------------------------------------------------

    def _open_action(self, actor, action, public, state, now, request_id=None):
        """A journal action. A request's takes its ``request_id`` in the scope holds use, so an ID names one
        hold or one request for as long as the journal remembers it, after the ledger rows are pruned."""
        try:
            row, created = self.journal._request_locked(
                actor, {"action": action}, now, self.ops._get("collector_generation"), scope="coordination",
                request_key=request_id, public_request=public, transport=claims.TRANSPORT, state=state,
                origin="operator")
        except claims.ActionConflict:
            created = False
        if not created:
            raise ClaimError(409, "request_id was already used; send a new one")
        return row

    def _step(self, action_id, state, kind, now, detail, *, ended=False):
        row = self.journal._row(action_id) if action_id else None
        if row is not None:
            self.journal._transition(row, state, kind, now, detail=detail,
                                     protection="history_only" if ended else None, source_kind="operator")

    def _tenure(self, actor, holder, now, detail):
        """Open a tenure's journal action. The lease row, not the journal, is what holds the role, so the
        action is history-only from the start and never pins the journal's mandatory-fact reserve."""
        action = self._open_action(actor, "controller_role", {"action": "controller_role", "target": ["controller"],
                                                              "holder": holder}, "role_held", now)
        self.journal._transition(action, "role_held", "controller_taken", now, detail=detail,
                                 protection="history_only", source_kind="operator")
        return action["action_id"]

    def _closing(self, lease, now, detail):
        return {"last_heartbeat": lease["heartbeat_at"], "heartbeats": lease["beats"]} | detail

    # -- the role --------------------------------------------------------------

    def _lease(self):
        row = self.db.execute("SELECT holder_json,taken_at,heartbeat_at,action_id,epoch,beats FROM fleet_controller "
                              "WHERE role='controller'").fetchone()
        if row is None:
            self.db.execute("INSERT OR IGNORE INTO fleet_controller (role,epoch,version) VALUES ('controller',0,0)")
        return _lease_of(row)

    def _live(self, lease, now) -> bool:
        return lease["holder"] is not None and now < lease["heartbeat_at"] + self.timeout

    def _role_view(self, lease, now) -> dict:
        if not self._live(lease, now):
            return {"state": "vacant", "holder": None, "timeout": self.timeout, "epoch": lease["epoch"]}
        beat = lease["heartbeat_at"]
        return {"state": "held", "holder": lease["holder"], "taken_at": lease["taken_at"], "heartbeat_at": beat,
                "heartbeat_due_at": beat + self.timeout // 3, "lapses_at": beat + self.timeout,
                "held_for": now - lease["taken_at"], "timeout": self.timeout, "epoch": lease["epoch"]}

    def _beat(self, now):
        self.db.execute("UPDATE fleet_controller SET heartbeat_at=?,beats=beats+1,version=version+1 "
                        "WHERE role='controller'", (now,))

    def _set(self, holder, now, action_id, *, new_epoch):
        self.db.execute("UPDATE fleet_controller SET holder_json=?,taken_at=?,heartbeat_at=?,action_id=?,beats=0,"
                        "epoch=epoch+?,version=version+1 WHERE role='controller'",
                        (json.dumps(holder) if holder else None, now if holder else None,
                         now if holder else None, action_id, 1 if new_epoch else 0))

    def _lapse(self, lease, now):
        """Journal a tenure whose heartbeats stopped. Caller holds the transaction."""
        if lease["holder"] is None or self._live(lease, now):
            return lease
        lapsed = lease["heartbeat_at"] + self.timeout
        self._step(lease["action_id"], "role_lapsed", "controller_lapsed", now,
                   self._closing(lease, now, {"lapsed_at": lapsed}), ended=True)
        self._set(None, now, None, new_epoch=False)
        return self._lease()

    def _session_body(self, body, fields):
        _check(type(body) is dict and set(body) <= fields,
               "unexpected fields: " + ", ".join(sorted(set(body) - fields)) if type(body) is dict else "send an object")
        session = body.get("session")
        _check(type(session) is str and claims.SESSION.fullmatch(session), "session names the calling session")
        return session

    def _reason(self, body, required=False):
        reason = body.get("reason")
        if reason is None:
            _check(not required, "a reason is required")
            return None
        return claims.valid_purpose(reason, "reason")

    def _holds(self, lease, actor, session, now) -> bool:
        return self._live(lease, now) and lease["holder"]["login"] == actor and lease["holder"]["session"] == session

    def role(self, now: int) -> dict:
        with self.ops._transaction(write=False):
            row = self.db.execute("SELECT holder_json,taken_at,heartbeat_at,action_id,epoch,beats FROM fleet_controller "
                                  "WHERE role='controller'").fetchone()
            counts = dict(self.db.execute("SELECT state,COUNT(*) FROM fleet_requests WHERE state IN ('pending','queued') "
                                          "AND expires_at>? GROUP BY state", (now,)).fetchall())
            latest = self.db.execute("SELECT MAX(seq) FROM fleet_requests").fetchone()[0] or 0
        lease = _lease_of(row)
        return {"schema_version": 1, "now": now, "role": self._role_view(lease, now),
                "inbox": {"pending": counts.get("pending", 0), "queued": counts.get("queued", 0), "latest_seq": latest}}

    def take(self, actor: str, body: dict, now: int) -> dict:
        """Take the role, or refuse naming its live holder. The holder taking it again is a heartbeat."""
        _check(type(body) is dict and set(body) <= {"holder"}, "a take is {holder}")
        holder = claims.valid_holder(body.get("holder"), actor)
        with self.ops._transaction():
            lease = self._lapse(self._lease(), now)
            if self._holds(lease, actor, holder["session"], now):
                self._beat(now)
                return {"ok": True, "role": self._role_view(self._lease(), now)}
            if self._live(lease, now):
                raise ClaimError(409, f"the controller role is held by {_who(lease['holder'])} since "
                                      f"{lease['taken_at']} (last heartbeat {lease['heartbeat_at']}); "
                                      "ask it to hand over, or wait for it to lapse")
            self._set(holder, now, self._tenure(actor, holder, now, {"epoch": lease["epoch"] + 1}), new_epoch=True)
            return {"ok": True, "role": self._role_view(self._lease(), now)}

    def heartbeat(self, actor: str, body: dict, now: int) -> dict:
        session = self._session_body(body, {"session"})
        with self.ops._transaction():
            lease = self._lapse(self._lease(), now)
            if not self._holds(lease, actor, session, now):
                held = f"held by {_who(lease['holder'])}" if lease["holder"] else "vacant"
                raise ClaimError(409, f"{actor}/{session} does not hold the controller role (it is {held}); take it again")
            self._beat(now)
            return {"ok": True, "role": self._role_view(self._lease(), now)}

    def handover(self, actor: str, body: dict, now: int) -> dict:
        """The holder, or a person, hands the role to a named session; the new holder must heartbeat within the timeout."""
        session = self._session_body(body, {"session", "harness", "to", "reason"})
        reason = self._reason(body)
        target = body.get("to")
        _check(type(target) is dict and set(target) <= {"login", "harness", "session", "effort"},
               "to is {login?, harness, session, effort?}")
        login = target.get("login", actor)
        _check(type(login) is str and LOGIN.fullmatch(login), "invalid login")
        to = claims.valid_holder({k: v for k, v in target.items() if k != "login"}, login)
        with self.ops._transaction():
            lease = self._lapse(self._lease(), now)
            _check(self._live(lease, now), "the controller role is vacant; the new holder takes it", 409)
            person = body.get("harness") == "human"
            _check(self._holds(lease, actor, session, now) or person,
                   f"only the holder ({_who(lease['holder'])}) or a person (harness human) may hand the role over", 403)
            _check(_who(to) != _who(lease["holder"]), "that session already holds the role", 409)
            by = f"{actor}/{body.get('harness') or lease['holder']['harness']}/{session}"
            self._step(lease["action_id"], "role_handed_over", "controller_handed_over", now,
                       self._closing(lease, now, {"to": to, "by": by, "reason": reason}), ended=True)
            action_id = self._tenure(actor, to, now, {"epoch": lease["epoch"] + 1, "from": lease["holder"], "by": by})
            self._set(to, now, action_id, new_epoch=True)
            return {"ok": True, "role": self._role_view(self._lease(), now)}

    def release(self, actor: str, body: dict, now: int) -> dict:
        session = self._session_body(body, {"session", "reason"})
        reason = self._reason(body)
        with self.ops._transaction():
            lease = self._lapse(self._lease(), now)
            _check(self._holds(lease, actor, session, now), f"{actor}/{session} does not hold the controller role", 409)
            self._step(lease["action_id"], "role_released", "controller_released", now,
                       self._closing(lease, now, {"reason": reason}), ended=True)
            self._set(None, now, None, new_epoch=False)
            return {"ok": True, "role": self._role_view(self._lease(), now)}

    def revoke(self, actor: str, body: dict, now: int) -> dict:
        """A person ends the current tenure."""
        session = self._session_body(body, {"session", "harness", "reason"})
        _check(body.get("harness") == "human", "only a person (harness human) may revoke the controller role", 403)
        reason = self._reason(body, required=True)
        with self.ops._transaction():
            lease = self._lapse(self._lease(), now)
            _check(self._live(lease, now), "the controller role is already vacant", 409)
            self._step(lease["action_id"], "role_revoked", "controller_revoked", now,
                       self._closing(lease, now, {"by": f"{actor}/human/{session}", "reason": reason}), ended=True)
            self._set(None, now, None, new_epoch=False)
            return {"ok": True, "role": self._role_view(self._lease(), now), "revoked": lease["holder"]}

    # -- the inbox -------------------------------------------------------------

    def _select(self, where, args=()):
        cursor = self.db.execute("SELECT * FROM fleet_requests WHERE " + where, args)
        columns = [d[0] for d in cursor.description]
        return [self._public(dict(zip(columns, row))) for row in cursor.fetchall()]

    @staticmethod
    def _public(row) -> dict:
        return {"id": row["request_id"], "seq": row["seq"], "kind": row["kind"], "state": row["state"],
                "requester": json.loads(row["requester_json"]), "resources": json.loads(row["resources_json"]),
                "summary": row["summary"], "detail": json.loads(row["detail_json"]),
                "conflicts": json.loads(row["conflicts_json"]), "outcome": json.loads(row["outcome_json"]),
                "reason": row["reason"], "decided_by": json.loads(row["decided_by_json"] or "null"),
                "action_id": row["action_id"], "created_at": row["created_at"], "expires_at": row["expires_at"],
                "decided_at": row["decided_at"]}

    def _get(self, request_id):
        _check(type(request_id) is str and wire.ID.fullmatch(request_id), "request ID is 32 lowercase hex")
        found = self._select("request_id=?", (request_id,))
        _check(found, "no such request", 404)
        return found[0]

    def replay(self, actor, request_id, digest) -> dict | None:
        """An intent this request ID already filed. Caller holds the transaction."""
        row = self.db.execute("SELECT request_hash,request_id FROM fleet_requests WHERE request_key=?",
                              (f"{actor}:{request_id}",)).fetchone()
        if row is None:
            return None
        if row[0] != digest:
            raise ClaimError(409, "request_id already names a different request")
        request = self._select("request_id=?", (row[1],))[0]
        return {"granted": False, "pending": request["state"] in OPEN, "request": request, "replayed": True,
                "reason": f"filed as request {request['id']}, now {request['state']}", "holders": []}

    def waiting_locked(self, now, before_seq=None, *, overtaking=None) -> list[dict]:
        """Waiting intents as the holds they will become, so a later intent on their resources queues behind
        them instead of overtaking them. Caller holds the transaction.

        ``overtaking`` (``{"disruptive", "ends_at"}``) is the later intent being judged. A waiting intent
        cannot start before the active holds in its own way end, so a later non-disruptive intent that will
        have ended by then is not held behind it: it never delays the waiting one past what already blocks
        it, and a waiting one nothing active blocks (it is admitted at the next poll) still holds everything.
        """
        clause, args = ("AND seq<? ", (before_seq,)) if before_seq is not None else ("", ())
        waiting = [{"id": r["id"], "kind": "intent", "resources": r["detail"]["intent"]["resources"],
                    "disruptive": r["detail"]["intent"]["disruptive"], "holder": r["requester"],
                    "expires_at": r["expires_at"], "waiting": True}
                   for r in self._select("kind='intent' AND state IN ('pending','queued') AND expires_at>? " + clause +
                                         "ORDER BY seq", (now, *args))]
        if not overtaking or overtaking["disruptive"]:
            return waiting
        active = self.ledger._active(now)
        return [entry for entry in waiting if overtaking["ends_at"] > self._ready_at(entry, active, now)]

    def overtake_cap_locked(self, intent, now, before_seq=None) -> dict | None:
        """The renewal cap of a non-disruptive intent admitted ahead of waiting intents it overlaps: it may not
        run past the earliest of their starts, or it would delay them after all. None when it overtakes none.
        Caller holds the transaction."""
        if intent["disruptive"]:
            return None
        passed = [entry for entry in self.waiting_locked(now, before_seq)
                  if entry not in self.waiting_locked(now, before_seq, overtaking={
                      "disruptive": False, "ends_at": now + intent["ttl"]})
                  and claims.conflicts([entry], intent["resources"], True)]
        if not passed:
            return None
        active = self.ledger._active(now)
        first = min(passed, key=lambda entry: self._ready_at(entry, active, now))
        return {"until": self._ready_at(first, active, now), "by": "ci-fleetd", "verb": "capped",
                "reason": f"admitted ahead of waiting request {first['id'][:8]}, which may start then"}

    @staticmethod
    def _ready_at(entry, active, now) -> int:
        """The earliest a waiting intent could start: when the last active hold in its way is due to end."""
        blocking = claims.conflicts(active, entry["resources"], entry["disruptive"])
        return max((hold["expires_at"] for hold in blocking), default=now)

    def _intent_conflicts(self, request, now):
        intent = request["detail"]["intent"]
        waiting = self.waiting_locked(now, request["seq"], overtaking={"disruptive": intent["disruptive"],
                                                                       "ends_at": now + intent["ttl"]})
        return claims.conflicts(self.ledger._active(now) + waiting, intent["resources"], intent["disruptive"])

    def file_locked(self, actor, request_id, digest, holder, kind, summary, resources, detail, found, wait, now) -> dict:
        """File a request. Caller holds the transaction (the ledger's, for an intent)."""
        self._expire_locked(now)  # an expired request must not hold an open slot until the next poll
        open_count = self.db.execute("SELECT COUNT(*) FROM fleet_requests WHERE state IN ('pending','queued') "
                                     "AND expires_at>?", (now,)).fetchone()[0]
        _check(open_count < MAX_OPEN, f"the inbox holds its limit of {MAX_OPEN} open requests", 503)
        public_id = secrets.token_hex(16)
        conflicts = [_conflict(c) for c in found][:16]
        action = self._open_action(actor, "controller_request", {
            "action": "controller_request", "target": resources, "kind": kind, "holder": holder,
            "purpose": summary, "request": public_id}, "request_pending", now, request_id)
        self.db.execute(
            "INSERT INTO fleet_requests (request_id,kind,state,requester_json,resources_json,summary,detail_json,"
            "conflicts_json,outcome_json,request_key,request_hash,action_id,created_at,expires_at,version) "
            "VALUES (?,?,'pending',?,?,?,?,?,'{}',?,?,?,?,?,1)",
            (public_id, kind, json.dumps(holder), json.dumps(resources), summary, json.dumps(detail),
             json.dumps(conflicts), f"{actor}:{request_id}", digest, action["action_id"], now, now + wait))
        self._step(action["action_id"], "request_pending", "controller_request_filed", now,
                   {"request_id": public_id, "kind": kind, "conflicts": [c["id"] for c in conflicts],
                    "expires_at": now + wait})
        return self._select("request_id=?", (public_id,))[0]

    def file(self, actor: str, body: dict, now: int) -> dict:
        """Post a preemption, a policy exception or a question. (A conflicting intent is filed by declaring it.)"""
        _check(type(body) is dict and set(body) <= {"request_id", "holder", "kind", "summary", "ttl", "resources",
                                                    "claim", "shorten_to"},
               "a request is {request_id, holder, kind, summary, ttl, resources?, claim?, shorten_to?}")
        request_id = body.get("request_id")
        _check(type(request_id) is str and wire.ID.fullmatch(request_id), "request_id is 32 lowercase hex")
        holder = claims.valid_holder(body.get("holder"), actor)
        kind = body.get("kind")
        _check(kind in KINDS[1:], "kind is preempt, exception or question (declare an intent to file one)")
        try:
            summary = wire.text(body.get("summary"), "summary", MAX_TEXT)
        except ValueError:
            raise ClaimError(400, f"summary is 1-{MAX_TEXT} printable characters with no secrets") from None
        wait = claims.valid_ttl(body.get("ttl"))
        digest = wire.digest({k: body.get(k) for k in ("holder", "kind", "summary", "ttl", "resources", "claim",
                                                       "shorten_to")})
        shorten = body.get("shorten_to")
        if kind == "preempt":
            _check(type(body.get("claim")) is str and wire.ID.fullmatch(body["claim"]), "claim is a hold's 32-hex ID")
            _check("resources" not in body, "a preemption concerns its hold's resources")
            _check(shorten is None or (type(shorten) is int and claims.MIN_TTL <= shorten <= claims.MAX_TTL),
                   f"shorten_to is {claims.MIN_TTL}..{claims.MAX_TTL} seconds")
        else:
            _check("claim" not in body and shorten is None, "claim and shorten_to belong to a preemption")
        with self.ops._transaction():
            replay = self.db.execute("SELECT request_hash,request_id FROM fleet_requests WHERE request_key=?",
                                     (f"{actor}:{request_id}",)).fetchone()
            if replay:
                _check(replay[0] == digest, "request_id already names a different request", 409)
                return {"filed": True, "replayed": True, "request": self._select("request_id=?", (replay[1],))[0]}
            self.ledger._replay(request_id, actor, digest)  # refuses an ID a hold already took
            active = self.ledger.active_locked(now)
            if kind == "preempt":
                target = self.ledger.get_locked(body["claim"])
                _check(target is not None and target["state"] == "active" and target["expires_at"] > now,
                       "that hold is not active", 409)
                _check(_who(target["holder"]) != _who(holder), "that is your own hold: renew or release it", 409)
                resources, found = target["resources"], [c for c in active if c["id"] == target["id"]]
                detail = {"claim": target["id"], "shorten_to": shorten}
            else:
                resources = claims.valid_resources(body["resources"]) if "resources" in body else []
                found = claims.conflicts(active, resources, True) if resources else []
                detail = {}
            request = self.file_locked(actor, request_id, digest, holder, kind, summary, resources, detail, found,
                                       wait, now)
            return {"filed": True, "request": request}

    def show(self, request_id: str, now: int) -> dict:
        with self.ops._transaction(write=False):
            request = self._get(request_id)
            return {"schema_version": 1, "now": now, "request": self._current(request, now)}

    def _current(self, request, now):
        """An open request as it stands at ``now``: an unjournaled expiry shown, conflicts read live."""
        if request["state"] in OPEN:
            if request["expires_at"] <= now:
                return dict(request, state="expired", reason="nobody decided it before it expired")
            active = self.ledger._active(now)
            if request["kind"] == "intent":
                live = self._intent_conflicts(request, now)
            elif request["kind"] == "preempt":
                live = [c for c in active if c["id"] == request["detail"]["claim"]]
            else:
                live = claims.conflicts(active, request["resources"], True) if request["resources"] else []
            return dict(request, conflicts=[_conflict(c) for c in live])
        return request

    def inbox(self, now: int, history: int = 0) -> dict:
        _check(type(history) is int and 0 <= history <= 100, "history is 0..100")
        with self.ops._transaction(write=False):
            opened = [self._current(r, now) for r in self._select("state IN ('pending','queued') ORDER BY seq")]
            ended = self._select("state NOT IN ('pending','queued') ORDER BY decided_at DESC,seq DESC LIMIT ?",
                                 (history,)) if history else []
        live = [r for r in opened if r["state"] in OPEN]
        ended = sorted([r for r in opened if r["state"] not in OPEN] + ended,
                       key=lambda r: -(r["decided_at"] or r["expires_at"]))[:history] if history else []
        return dict(self.role(now), open=live, ended=ended)

    def _authority(self, actor, body, now) -> dict:
        """Who decides: the live controller, or a person. Caller holds the transaction."""
        session = body.get("session")
        _check(type(session) is str and claims.SESSION.fullmatch(session), "session names the deciding session")
        harness = body.get("harness")
        lease = self._lapse(self._lease(), now)
        if self._holds(lease, actor, session, now):
            self._beat(now)  # a decision is as good a sign of life as a heartbeat
            return dict(lease["holder"], **{"as": "controller", "epoch": lease["epoch"]})
        _check(harness in claims.HARNESSES, "harness is one of " + ", ".join(claims.HARNESSES))
        if harness == "human":
            effort = body.get("effort")
            _check(effort is None or (type(effort) is str and claims.EFFORT.fullmatch(effort)), "invalid effort")
            return {"login": actor, "harness": "human", "session": session, "effort": effort, "as": "human"}
        held = (f"it is held by {_who(lease['holder'])}" if self._live(lease, now)
                else "no session holds it now")
        raise ClaimError(403, f"only the controller or a person (harness human) decides requests; {held}")

    def _end(self, request, state, reason, by, now, outcome=None, conflicts=None):
        self.db.execute("UPDATE fleet_requests SET state=?,reason=?,decided_by_json=?,decided_at=?,outcome_json=?,"
                        "conflicts_json=COALESCE(?,conflicts_json),version=version+1 WHERE request_id=?",
                        (state, reason, json.dumps(by), now, json.dumps(outcome or {}),
                         json.dumps(conflicts) if conflicts is not None else None, request["id"]))
        detail = {"decided_by": by, "reason": reason} | ({"outcome": outcome} if outcome else {})
        requester = request["requester"]
        if by.get("login") == requester["login"] and by.get("session") == requester["session"] and by["as"] != "requester":
            detail["self_decided"] = True  # the requester decided its own request (as controller or as a person)
        self._step(request["action_id"], f"request_{state}", f"controller_request_{state}", now, detail,
                   ended=state not in OPEN)
        return self._select("request_id=?", (request["id"],))[0]

    def _admit(self, request, by, reason, now, plan=None):
        """Act on an approved intent, claim or preemption through the ledger. Caller holds the transaction."""
        wanted = request["detail"].get("host_claim")
        if wanted:
            _check(plan is not None, "the claim it asks for could not be judged; try again", 503)
            key = self.db.execute("SELECT request_key,request_hash FROM fleet_requests WHERE request_id=?",
                                  (request["id"],)).fetchone()
            claim = self.ledger.admit_host_locked(request["requester"]["login"], key[0].split(":", 1)[1], key[1],
                                                  request["requester"], wanted, plan, now, request["id"])
            return self._end(request, "approved", reason, by, now,
                             {"claim": claim["id"], "pauses": claim["pause"] and claim["pause"]["runner"]})
        if request["kind"] == "intent":
            login, key = request["requester"]["login"], self.db.execute(
                "SELECT request_key,request_hash FROM fleet_requests WHERE request_id=?", (request["id"],)).fetchone()
            original = key[0].split(":", 1)[1]
            intent = request["detail"]["intent"]
            overrode = [_conflict(c) for c in claims.conflicts(self.ledger._active(now), intent["resources"],
                                                               intent["disruptive"])][:16]
            # Admitted on its own (not by a decider), it may have passed older waiting intents: cap it there.
            cap = self.overtake_cap_locked(intent, now, request["seq"]) if by.get("as") == "policy" else None
            claim = self.ledger.admit_intent_locked(login, original, key[1], request["requester"], intent, now,
                                                    approved_by=request["id"], cap=cap)  # its journal key is its own
            return self._end(request, "approved", reason, by, now,
                             {"claim": claim["id"], "overrode": [c["id"] for c in overrode]}, conflicts=overrode)
        if request["kind"] == "preempt":
            target = request["detail"]["claim"]
            done = self.ledger.preempt_locked(target, f"{by['login']}/{by['harness']}/{by['session']}",
                                              f"request {request['id'][:8]}: {reason}"[:200], now,
                                              request["detail"].get("shorten_to"))
            if done is None:
                return self._end(request, "expired", "the hold ended before the decision", by, now,
                                 {"claim": target, "ended": "before the decision"})
            return self._end(request, "approved", reason, by, now, {"claim": target, "state": done["state"],
                                                                    "expires_at": done["expires_at"]})
        return self._end(request, "approved", reason, by, now)

    def decide(self, request_id: str, verb: str, actor: str, body: dict, now: int, plan: dict | None = None) -> dict:
        """``plan``: how the host stands now for a request that asks for a claim with a pause (claim_pauses.plan)."""
        _check(verb in DECISIONS, "decide with approve, queue or deny")
        _check(type(body) is dict and set(body) <= {"session", "harness", "effort", "reason"},
               "a decision is {session, harness, effort?, reason}")
        reason = self._reason(body, required=True)
        with self.ops._transaction():
            self.ledger._expire(now)
            self._expire_locked(now)
            request = self._get(request_id)
            _check(request["state"] in OPEN, f"it is already {request['state']}", 409)
            by = self._authority(actor, body, now)
            requester = request["requester"]
            _check(not (by["as"] == "controller" and by.get("login") == requester["login"]
                        and by.get("session") == requester["session"]),
                   "a controller does not decide its own session's request: withdraw it, or leave it to a person "
                   "or another session's controller", 403)
            if verb == "deny":
                result = self._end(request, "denied", reason, by, now)
            elif verb == "queue":
                _check(request["state"] == "pending", "it is already queued", 409)
                result = self._end(request, "queued", reason, by, now)
            else:
                result = self._admit(request, by, reason, now, plan)
            return {"ok": True, "request": result}

    def withdraw(self, request_id: str, actor: str, body: dict, now: int) -> dict:
        session = self._session_body(body, {"session", "reason"})
        reason = self._reason(body) or "withdrawn by its requester"
        with self.ops._transaction():
            self._expire_locked(now)
            request = self._get(request_id)
            _check(request["state"] in OPEN, f"it is already {request['state']}", 409)
            _check(request["requester"]["login"] == actor and request["requester"]["session"] == session,
                   f"only its requester ({_who(request['requester'])}) may withdraw it", 403)
            by = {"login": actor, "harness": request["requester"]["harness"], "session": session, "as": "requester"}
            return {"ok": True, "request": self._end(request, "withdrawn", reason, by, now)}

    # -- the poll's pass -------------------------------------------------------

    def _expire_locked(self, now):
        for request in self._select("state IN ('pending','queued') AND expires_at<=? ORDER BY seq LIMIT 64", (now,)):
            self._end(request, "expired", "nobody decided it before it expired", {"as": "ttl"}, now)
        ended = self.db.execute("SELECT COUNT(*) FROM fleet_requests WHERE state NOT IN ('pending','queued')").fetchone()[0]
        if ended > HISTORY_ROWS:
            self.db.execute("DELETE FROM fleet_requests WHERE seq IN (SELECT seq FROM fleet_requests WHERE state NOT IN "
                            "('pending','queued') ORDER BY decided_at,seq LIMIT ?)", (ended - HISTORY_ROWS,))

    def _admissible(self, now) -> list[str]:
        """Waiting intents nothing active or older conflicts with, oldest first; none while the ledger is full."""
        if len(self.ledger._active(now)) >= claims.MAX_ACTIVE:
            return []
        return [r["id"] for r in self._select("kind='intent' AND state IN ('pending','queued') AND expires_at>? "
                                               "ORDER BY seq", (now,)) if not self._intent_conflicts(r, now)]

    def _admit_waiting(self, request_id, now) -> None:
        """Admit one waiting intent in its own transaction. If the ledger or the journal cannot take it now, it
        keeps waiting, the refusal is shown on it, and the rest of the poll goes on."""
        try:
            with self.ops._transaction():
                self.ledger._expire(now)
                request = self._select("request_id=?", (request_id,))
                if not request or request[0]["state"] not in OPEN or self._intent_conflicts(request[0], now):
                    return
                self._admit(request[0], {"as": "policy"}, "nothing it conflicts with is active any more", now)
        except (ClaimError, OperationsError) as error:
            with self.ops._transaction():
                self.db.execute("UPDATE fleet_requests SET outcome_json=? WHERE request_id=? AND state IN "
                                "('pending','queued')", (json.dumps({"not_admitted": str(error)[:200], "at": now}),
                                                         request_id))

    def tick(self, now: int) -> None:
        """Journal a lapsed tenure, expire requests, then admit intents whose conflicts ended; write only when due.

        Expiry and lapse commit on their own first, so an admission the journal
        refuses can neither undo them nor stop the poll.
        """
        with self.ops._transaction(write=False):
            lapsed = self.db.execute("SELECT holder_json IS NOT NULL AND heartbeat_at+?<=? FROM fleet_controller",
                                     (self.timeout, now)).fetchone()
            expired = self.db.execute("SELECT 1 FROM fleet_requests WHERE state IN ('pending','queued') AND "
                                      "expires_at<=? LIMIT 1", (now,)).fetchone()
            admissible = self._admissible(now)
        if (lapsed and lapsed[0]) or expired:
            with self.ops._transaction():
                self.ledger._expire(now)
                self._lapse(self._lease(), now)
                self._expire_locked(now)
        for request_id in admissible:
            self._admit_waiting(request_id, now)
