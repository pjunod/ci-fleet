"""One journal: every history the collector keeps, in one row shape, newest first.

``GET /api/journal`` with ``source=``, ``entity=``, ``decisions=1``,
``unverified=1``, ``since=`` or ``until=`` (or a cursor this module issued)
answers from here; without them it keeps its original action-journal event
shape (cifleet/operations_api.py), which the old console and the mobile apps
read.

Each store the collector already keeps is a *feed*; nothing is copied:

========  ==========================================  ==========================
feed      store                                       sources
========  ==========================================  ==========================
action    ``ops_actions``: one row per journal        control, recovery,
          action, at its request, its verification    coordination, access
          read from its current state
event     ``ops_events`` that belong to no action     recovery (incidents,
          (and, with ``action_id=``, that action's    supervisor), policy,
          lifecycle events)                           control
audit     the audit log's controls the action         control
          journal does not record (artifact storage,
          and controls older than its retention)
lane      ``lane_events`` (per-PR lane history)       lane
batcher   ``lane_transitions`` (the batcher log)      lane
dispatch  the Firecracker dispatcher's operations     firecracker
overflow  the scaler's ledger events in its status    overflow
========  ==========================================  ==========================

Every row is ``{id, at, source, actor, kind, summary, entities, verification,
decision, action_id, incident_id, state, updated_at, raw}``; ``raw`` is the store's own record.
Rows are ordered by ``(at, feed rank, feed key)`` descending, a total order,
so a page is a k-way merge of the feeds read past the previous page's last
key. The first page freezes each feed's high-water mark; the cursor carries it,
so rows written after the first page never shift a later one. A filter the
stores cannot answer in SQL is applied while merging, within a scan budget:
when the budget runs out first the page is short, ``scan_limited`` is true and
``next_cursor`` continues after the last row examined.

What the collector does not hold is said, not invented: ``sources`` gives each
source's state and ``incomplete`` lists the ones whose history here is partial.
"""
from __future__ import annotations

import base64
import heapq
import json
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs

from .fleet import pool_name
from .operations import json_text
from .action_protocol import SECRET
from .operations_api import APIError, decode, identifier

SOURCES = ("control", "recovery", "coordination", "lane", "overflow", "firecracker", "policy", "access", "releases")
# Entity kinds a row names. ``run`` (a workflow run a control cancelled) and ``plan`` (a capacity plan) are the
# two the stores name that are not in the console's chip list; they are kept rather than dropped.
ENTITY_KINDS = ("host", "runner", "pool", "job", "pr", "incident", "hold", "request", "action", "vm", "run", "plan", "app")
VERIFICATION = ("verified", "pending", "refused", "failed", "none")
UNIFIED = ("source", "entity", "decisions", "unverified", "since", "until")
ALLOWED = {"limit", "cursor", "incident_id", "action_id", *UNIFIED}
BATCH = 100
# Rows a page may examine, matched or not, before it ends short with ``scan_limited``.
SCAN_LIMIT = 5000
CURSOR_VERSION = 2
MAX_ENTITIES = 20
MAX_FIELDS = 40
PAGE_BYTES = 1024 * 1024  # as operations_api: a page stops before it serializes past 1 MiB
# Each feed by its rank in the merge, and the type of its own key (a cursor is checked against it).
RANK_FEED = {7: "release", 6: "action", 5: "event", 4: "audit", 3: "lane", 2: "batcher", 1: "dispatch", 0: "overflow"}
KEY_TYPE = {"release": int, "action": str, "event": int, "audit": int, "lane": int, "batcher": int, "dispatch": str, "overflow": str}

TRANSPORT_SOURCE = {"legacy_volatile": "control", "forge_request": "control", "guarded_v2": "recovery",
                    "coordination": "coordination", "access": "access"}
# Controls the audit log records that the action journal also records: the audit feed leaves them out, so each
# control is one row (the action's), not two.
JOURNALED_CONTROLS = frozenset({"drain", "resume", "start_vm", "cancel_run", "delete_runner"})
VERB = {"drain": "Drain", "resume": "Resume", "start_vm": "Start VM", "start_service": "Start service",
        "cancel_run": "Cancel run", "delete_runner": "Delete runner", "host_claim": "Claim",
        "change_intent": "Change", "controller_role": "Fleet controller role", "controller_request": "Request",
        "access_grant": "Access grant", "access_mode": "Access mode", "break_glass_login": "Break-glass login",
        "break_glass_check": "Break-glass check"}
STATE_WORD = {"requested": "requested", "queued_volatile": "queued for the host agent",
              "offered_unacknowledged": "offered, not acknowledged", "delivery_unknown": "delivery unknown",
              "expired_undelivered": "never collected", "agent_reported": "agent reported",
              "forge_request_returned": "forge returned", "refused": "refused", "closed_unverified": "closed unverified",
              "persisted": "persisted", "offered": "offered", "received": "received", "claimed": "claimed",
              "executing": "executing", "owner_reported": "owner reported", "held": "held by its owner",
              "claim_active": "active", "released": "released", "closed": "closed", "expired": "expired",
              "request_pending": "waiting for a decision", "approved": "approved", "queued": "queued",
              "denied": "denied", "withdrawn": "withdrawn", "role_held": "held", "grant_active": "active",
              "revoked": "revoked", "ended": "ended", "mode_requested": "requested", "mode_recorded": "recorded",
              "observed": "observed", "claim_released": "released", "claim_closed": "closed",
              "claim_expired": "expired", "request_queued": "queued", "request_approved": "approved",
              "request_denied": "denied", "request_expired": "expired undecided", "request_withdrawn": "withdrawn",
              "role_released": "released", "role_lapsed": "lapsed", "role_revoked": "revoked",
              "role_handed_over": "handed over"}
VERIFIED_LEVELS = frozenset({"independently_observed_pickup", "service_restored", "pickup_verified"})
FAILED_STATES = frozenset({"expired_undelivered", "rejected"})
REFUSED_STATES = frozenset({"refused", "request_denied"})
# Lifecycle events that are a choice someone (a person or the automation) made, not an observation.
DECISION_EVENTS = frozenset({"supervisor_policy_changed", "supervisor_breaker_reset", "supervisor_attempt_admitted",
                             "supervisor_considered", "capacity_plan_created", "capacity_plan_updated",
                             "guarded_reconciliation_requested", "action_history_closed", "operator_attested_terminal",
                             "control_request_observed", "control_refused"})
LANE_DECISIONS = frozenset({"requested", "left", "departed", "dissolved", "rearmed", "settings_changed", "solo",
                            "split", "deferred", "redispatched"})
OVERFLOW_DECISIONS = frozenset({"launch", "terminate", "drain", "delete_runner", "close"})
INSTANCE = re.compile(r"\bi-[0-9a-f]{4,}\b")


# -- the request ---------------------------------------------------------------------------------

def unified(query: str) -> bool:
    """True when a ``/api/journal`` query asks for the unified rows rather than the action-journal events."""
    try:
        values = parse_qs(query, keep_blank_values=True, max_num_fields=MAX_FIELDS)
    except ValueError:
        return False
    if any(k in values for k in UNIFIED):
        return True
    cursor = (values.get("cursor") or [""])[0]
    try:
        return json.loads(base64.urlsafe_b64decode(cursor.encode() + b"=" * (-len(cursor) % 4))).get("v") == CURSOR_VERSION
    except (ValueError, TypeError, AttributeError, UnicodeError):
        return False


def _entity(text: str) -> tuple[str, str]:
    kind, _, ident = text.partition(":")
    # An id is what the stores name: runner names hold spaces ("runner 60"), pool names a middle dot
    # ("general · incus"). It is never empty, padded, longer than 200 characters or holding a control character.
    if (kind not in ENTITY_KINDS or not ident or ident != ident.strip() or len(ident) > 200
            or not ident.isprintable()):
        raise APIError(400, "entity is <kind>:<id>, kind one of: " + ", ".join(ENTITY_KINDS))
    return kind, ident


def parse(query: str) -> dict:
    """The validated filters: ``sources`` (a tuple), ``entity`` (a tuple of (kind, id), empty for none: a row
    naming any of them matches), ``action_id``, ``incident_id``, ``decisions``, ``unverified``, ``since``,
    ``until``, ``limit``, ``cursor``. ``entity`` may be repeated, or a comma-separated list, up to
    ``MAX_ENTITIES``."""
    try:
        values = parse_qs(query, keep_blank_values=True, strict_parsing=bool(query), max_num_fields=MAX_FIELDS)
    except ValueError as error:
        raise APIError(400, "invalid query") from error
    if set(values) - ALLOWED or any(len(v) != 1 for k, v in values.items() if k != "entity"):
        raise APIError(400, "unknown or repeated query parameter")
    q = {k: v[0] for k, v in values.items() if k != "entity"}
    if any(len(v) > (2048 if k == "cursor" else 256) for k, v in q.items()):
        raise APIError(400, "query parameter is too long")
    limit = q.get("limit", "25")
    if not re.fullmatch(r"[1-9][0-9]{0,2}", limit) or int(limit) > 100:
        raise APIError(400, "limit must be 1–100")
    names = [s for s in q.get("source", "all").split(",") if s]
    if names == ["all"]:
        names = list(SOURCES)
    if not names or set(names) - set(SOURCES):
        raise APIError(400, "source is all or a comma-separated list of: " + ", ".join(SOURCES))
    entities = []
    for text in values.get("entity", ()):
        if len(text) > 4096:
            raise APIError(400, "query parameter is too long")
        for one in text.split(","):
            entity = _entity(one)
            if entity not in entities:
                entities.append(entity)
    if len(entities) > MAX_ENTITIES:
        raise APIError(400, f"at most {MAX_ENTITIES} entities")
    for k in ("action_id", "incident_id"):
        if k in q:
            identifier(q[k])
    flags = {}
    for k in ("decisions", "unverified"):
        if q.get(k, "0") not in ("0", "1"):
            raise APIError(400, f"{k} is 0 or 1")
        flags[k] = q.get(k) == "1"
    bounds = {}
    for k in ("since", "until"):
        if k in q:
            if not re.fullmatch(r"[0-9]{1,12}", q[k]):
                raise APIError(400, f"{k} must be a time in seconds")
            bounds[k] = int(q[k])
    return {"sources": tuple(s for s in SOURCES if s in names), "entity": tuple(entities),
            "action_id": q.get("action_id"), "incident_id": q.get("incident_id"), **flags,
            "since": bounds.get("since"), "until": bounds.get("until"), "limit": int(limit), "cursor": q.get("cursor")}


def _filters(f: dict) -> dict:
    """What a cursor is bound to: every filter, so a cursor cannot page a different question. ``entity`` is
    a list of ``[kind, id]`` pairs, or None."""
    return {"sources": list(f["sources"]), "entity": [list(e) for e in f["entity"]] or None,
            **{k: f[k] for k in ("action_id", "incident_id", "decisions", "unverified", "since", "until")}}


def _encode(value: dict) -> str:
    return base64.urlsafe_b64encode(json_text(value).encode()).decode().rstrip("=")


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _decode_cursor(text: str, filters: dict, generation) -> dict:
    """The cursor, checked to the type of every part a feed reads: a forged one is a 400, never an error in
    a feed's comparison."""
    try:
        c = json.loads(base64.urlsafe_b64decode(text.encode() + b"=" * (-len(text) % 4)))
        if (not isinstance(c, dict) or set(c) != {"v", "w", "g", "f", "k"} or c["v"] != CURSOR_VERSION
                or not isinstance(c["w"], dict) or not set(c["w"]) <= set(KEY_TYPE)
                or not all(_number(v) for v in c["w"].values())
                or not isinstance(c["k"], list) or len(c["k"]) != 3):
            raise ValueError()
        at, rank, key = c["k"]
        if (not _number(at) or type(rank) is not int or rank not in RANK_FEED
                or not isinstance(key, KEY_TYPE[RANK_FEED[rank]]) or isinstance(key, bool)):
            raise ValueError()
        if c["f"] != filters:
            raise ValueError()
    except (ValueError, TypeError, KeyError, UnicodeError) as error:
        raise APIError(400, "invalid journal cursor or filters") from error
    if c["g"] != generation:
        raise APIError(410, "journal retention changed; start again from the newest page")
    return c


# -- what rows name ------------------------------------------------------------------------------

@dataclass
class Names:
    """Who is where, from the current snapshot: a runner's host, a VM's runner. Used only to add the host
    a row's runner or VM is on, so an entity filter on a host finds the controls on its runners."""
    runner_host: dict = field(default_factory=dict)
    vm_runner: dict = field(default_factory=dict)
    uuid_runner: dict = field(default_factory=dict)
    resource_runner: dict = field(default_factory=dict)
    # Actions the snapshot shows done: the newest drain, resume or VM start on a runner whose state is what
    # it asked for (cifleet/attention.py ``_observed``, the rule the in-flight tray uses).
    observed: frozenset = frozenset()

    @classmethod
    def of(cls, snapshot: dict | None, coverage: dict | None = None) -> "Names":
        """``coverage`` is the supervisor's (cifleet/supervisor.py ``coverage``): recovery resource -> runner."""
        snapshot = snapshot or {}
        hosts = {(h.get("alias") or h["name"]): h["name"] for h in snapshot.get("hosts") or ()}
        names = cls()
        for r in snapshot.get("runners") or ():
            names.runner_host[r["name"]] = hosts.get(r.get("alias"), r.get("host") or r.get("alias"))
            if r.get("vm"):
                names.vm_runner[r["vm"]] = r["name"]
            if r.get("uuid"):
                names.uuid_runner[r["uuid"]] = r["name"]
        for uuid, entry in ((coverage or {}).get("runners") or {}).items():
            if uuid in names.uuid_runner:
                names.resource_runner[entry.get("resource_id")] = names.uuid_runner[uuid]
        return names

    def runner(self, name) -> list[dict]:
        out = [{"kind": "runner", "id": str(name)}]
        host = self.runner_host.get(name)
        return out + ([{"kind": "host", "id": host}] if host else [])

    def vm(self, name) -> list[dict]:
        runner = self.vm_runner.get(name)
        return [{"kind": "vm", "id": str(name)}] + (self.runner(runner) if runner else [])

    def needles(self, kind: str, ident: str) -> list[str]:
        """What a store's JSON text holds where a row names this entity: the id, and for a runner its VM,
        uuid and recovery resource, for a host its runners'. Matching any is a superset of the row naming
        it (the row's entities decide); each is JSON-escaped as the stores write it."""
        found = [ident]
        if kind == "host":
            for runner, host in self.runner_host.items():
                if host == ident:
                    found += self.needles("runner", runner)
        elif kind == "runner":
            found += [vm for vm, runner in self.vm_runner.items() if runner == ident]
            found += [uuid for uuid, runner in self.uuid_runner.items() if runner == ident]
            found += [str(rid) for rid, runner in self.resource_runner.items() if runner == ident and rid]
        return [json.dumps(str(x))[1:-1] for x in dict.fromkeys(found)]

    def resource(self, text) -> list[dict]:
        """``host:host2``, ``runner:x``, ``pool:…`` as a ledger names a resource."""
        kind, _, ident = str(text).partition(":")
        if kind == "runner":
            return self.runner(ident)
        return [{"kind": kind, "id": ident}] if kind in ENTITY_KINDS and ident else []


def _unique(entities: list[dict]) -> list[dict]:
    seen, out = set(), []
    for e in entities:
        key = (e["kind"], e["id"])
        if key not in seen:
            seen.add(key)
            out.append(e)
    return out


# -- feeds ---------------------------------------------------------------------------------------
#
# A feed reads its store newest first in windows of ``BATCH`` rows along an index on its time, a lock taken
# per window. A filter a window cannot use an index for is computed per row in SQL (``_m``) or after; a row
# it rules out comes back as a hidden key, so the scan budget counts every row examined and no query walks
# a table looking for matches.

def _after(before, rank: int, at_column: str, key_column: str) -> tuple[str, list]:
    """The SQL keeping only rows ordered after ``before`` = (at, rank, key) in the descending merge."""
    if before is None:
        return "", []
    at, other, key = before
    if rank < other:
        return f" AND {at_column}<=?", [at]
    if rank > other:
        return f" AND {at_column}<?", [at]
    return f" AND ({at_column}<? OR ({at_column}=? AND {key_column}<?))", [at, at, key]


def _bounds(f, column: str) -> tuple[str, list]:
    sql, args = "", []
    if f["since"] is not None:
        sql += f" AND {column}>=?"; args.append(f["since"])
    if f["until"] is not None:
        sql += f" AND {column}<=?"; args.append(f["until"])
    return sql, args


def _rows(db, sql, args):
    c = db.execute(sql, args)
    names = [d[0] for d in c.description]
    return [dict(zip(names, r)) for r in c.fetchall()]


def _any(terms: list[tuple[str, list]]) -> tuple[str, list]:
    """SQL true when any term is; false for none."""
    if not terms:
        return "0", []
    return "(" + " OR ".join(t for t, _ in terms) + ")", [a for _, more in terms for a in more]


def _scrub(value):
    """Audit text with a credential's value cut: what the audit log took from a request is not republished."""
    if not isinstance(value, str):
        return value
    found = SECRET.search(value) or re.search(r"(?i)--(?:token|password|secret|api[-_]key)[=\s]", value)
    return value[:found.end()] + "<redacted>" if found else value


class Feed:
    name: str = ""
    rank: int = 0
    sources: frozenset = frozenset()
    entity_kinds: frozenset = frozenset()  # what this feed's rows can name: an entity filter on others skips it

    def wanted(self, f) -> bool:
        if not self.sources & set(f["sources"]):
            return False
        return self.can(f)

    def can(self, f) -> bool:
        """Whether a row of this feed could match the filters a store cannot answer by source alone: an
        action or incident id (only the journal's actions and events carry one), unverified (only actions
        are verified), an entity (only the kinds a feed names)."""
        if (f["action_id"] or f["incident_id"]) and self.name not in ("action", "event"):
            return False
        if f["unverified"] and self.name != "action":
            return False
        return not f["entity"] or any(kind in self.entity_kinds for kind, _ in f["entity"])

    def watermark(self):
        return None

    def batches(self, frozen, before, f):
        """Rows newer-first after ``before``, in batches; each a row dict with ``_key``, or a hidden key."""
        raise NotImplementedError

    def scan(self, frozen, before, f):
        while True:
            batch = self.batches(frozen, before, f)
            yield from batch
            if len(batch) < BATCH:
                return
            before = batch[-1]["_key"]


class ActionFeed(Feed):
    """One row per journal action (``ops_actions``), placed at its request."""
    name, rank = "action", 6
    sources = frozenset({"control", "recovery", "coordination", "access"})
    entity_kinds = frozenset(ENTITY_KINDS) - {"pr", "plan"}

    def __init__(self, storage, names: Names):
        self.s, self.names = storage, names

    def watermark(self):
        # By rowid, not time: an action written later in the newest second is not on a later page.
        with self.s._transaction(write=False):
            return self.s.db.execute("SELECT COALESCE(MAX(rowid),0) FROM ops_actions").fetchone()[0]

    def wanted(self, f):
        if f["action_id"] or f["incident_id"]:
            return self.can(f)
        return super().wanted(f)

    def _match(self, f) -> tuple[str, list]:
        """SQL for a row this page could show: its transport is a wanted source, and it names an entity
        asked for (a superset; the row's entities decide)."""
        terms, args = [], []
        if not (f["action_id"] or f["incident_id"]):
            transports = [t for t, s in TRANSPORT_SOURCE.items() if s in f["sources"]]
            terms.append("transport IN (%s)" % ",".join("?" * len(transports))); args += transports
        if f["entity"]:
            tables = {r[0] for r in self.s.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('fleet_claims','fleet_requests')")}
            named = []
            for kind, ident in f["entity"]:
                if kind in ("action", "incident"):
                    named.append((f"{kind}_id=?", [ident]))
                    continue
                if kind == "hold" and "fleet_claims" in tables:
                    named.append(("action_id IN (SELECT action_id FROM fleet_claims WHERE claim_id=?)", [ident]))
                if kind == "request" and "fleet_requests" in tables:
                    named.append(("action_id IN (SELECT action_id FROM fleet_requests WHERE request_id=?)", [ident]))
                named += [("instr(target_json,?)>0", [needle]) for needle in self.names.needles(kind, ident)]
            sql, more = _any(named)
            terms.append(sql); args += more
        return (" AND ".join(terms) or "1"), args

    def batches(self, frozen, before, f):
        with self.s._transaction(write=False):
            match, args = self._match(f)
            sql = f"SELECT *, ({match}) AS _m FROM ops_actions WHERE rowid<=?"
            args.append(frozen)
            for k in ("action_id", "incident_id"):
                if f[k]:
                    sql += f" AND {k}=?"; args.append(f[k])
            extra, more = _bounds(f, "created_at"); sql += extra; args += more
            extra, more = _after(before, self.rank, "created_at", "action_id"); sql += extra; args += more
            sql += " ORDER BY created_at DESC, action_id DESC LIMIT ?"; args.append(BATCH)
            rows = _rows(self.s.db, sql, args)
            shown = [r for r in rows if r["_m"]]
            holds = self._lookup("fleet_claims", "claim_id", [r["action_id"] for r in shown])
            requests = self._lookup("fleet_requests", "request_id", [r["action_id"] for r in shown])
        out = []
        for r in rows:
            if not r.pop("_m"):
                out.append({"_key": (r["created_at"], self.rank, r["action_id"]), "_hidden": True})
            else:
                out.append(self.row(decode(r), holds, requests))
        return out

    def _lookup(self, table, column, action_ids):
        if not action_ids:
            return {}
        try:
            found = self.s.db.execute(f"SELECT action_id,{column} FROM {table} WHERE action_id IN (%s)"
                                      % ",".join("?" * len(action_ids)), action_ids).fetchall()
        except Exception:  # a store from before the table: nothing to name
            return {}
        return dict(found)

    def row(self, a, holds, requests):
        target = a.get("target") or {}
        source = TRANSPORT_SOURCE.get(a.get("transport"), "control")
        name = a.get("action")
        what = target.get("target")
        entities = [{"kind": "action", "id": a["action_id"]}]
        if a.get("incident_id"):
            entities.append({"kind": "incident", "id": a["incident_id"]})
        if isinstance(what, list):
            for resource in what:
                entities += self.names.resource(resource)
        elif name in ("drain", "resume", "delete_runner"):
            entities += self.names.runner(what)
        elif name in ("start_vm", "start_service") or a.get("transport") == "guarded_v2":
            entities += self.names.vm(what)
            uuid = (target.get("resource") or {}).get("runner_uuid")
            if uuid and uuid in self.names.uuid_runner:
                entities += self.names.runner(self.names.uuid_runner[uuid])
        elif name == "cancel_run" and what is not None:
            entities.append({"kind": "run", "id": str(what)})
        if a["action_id"] in holds:
            entities.append({"kind": "hold", "id": holds[a["action_id"]]})
        if target.get("claim"):
            entities.append({"kind": "hold", "id": str(target["claim"])})
        if a["action_id"] in requests or target.get("request"):
            entities.append({"kind": "request", "id": requests.get(a["action_id"]) or str(target["request"])})
        verb = VERB.get(name, str(name or "action").replace("_", " ").capitalize())
        if a.get("transport") == "guarded_v2":
            verb = "Guarded " + verb[:1].lower() + verb[1:]
        shown = ", ".join(str(x) for x in what) if isinstance(what, list) else (what if what is not None else "")
        if name == "access_mode":
            shown = f"{shown} → {target.get('mode')}"
        elif name == "controller_request" and target.get("purpose"):
            shown = f"{shown}: {target['purpose']}" if shown else target["purpose"]
        state = a.get("state")
        summary = f"{verb} {shown}".strip() + f" · {STATE_WORD.get(state, str(state).replace('_', ' '))}"
        return {"_key": (a["created_at"], self.rank, a["action_id"]), "id": "action:" + a["action_id"],
                "at": a["created_at"], "source": source, "actor": a.get("actor"), "kind": name, "summary": summary,
                "entities": _unique(entities),
                "verification": "verified" if a["action_id"] in self.names.observed else verification(a),
                "decision": True,
                "action_id": a["action_id"], "incident_id": a.get("incident_id"),
                # Where the action stands now and when it last moved: an outcome that comes hours later is seen
                # on the row placed at its request.
                "state": state, "updated_at": a.get("updated_at"), "raw": a}


def verification(action: dict) -> str:
    """What is known of an action's outcome now: verified (an observation or the forge confirmed it), pending
    (it may still take effect), refused, failed (it is known not to have happened) or none (closed, or a
    record such as a hold or grant, with nothing to confirm)."""
    state = action.get("state")
    level = (action.get("verification") or {}).get("level")
    if state in REFUSED_STATES:
        return "refused"
    if level in VERIFIED_LEVELS or (state == "forge_request_returned"
                                    and action.get("action") in ("cancel_run", "delete_runner")):
        return "verified"
    if state in FAILED_STATES or (action.get("evidence") or {}).get("execution") == "not_executed":
        return "failed"
    if action.get("transport") in ("coordination", "access"):
        return "none"
    if action.get("protection") == "potentially_active":
        return "pending"
    return "none"


def event_source(event: dict, transport: str | None = None) -> str:
    kind = event.get("kind") or ""
    if transport:
        return TRANSPORT_SOURCE.get(transport, "control")
    if kind.startswith(("coordination_", "controller_")):
        return "coordination"
    if kind.startswith("access_"):
        return "access"
    if kind in ("supervisor_policy_changed",) or kind.startswith("capacity_plan_"):
        return "policy"
    if (kind.startswith(("supervisor_", "guarded_", "incident_")) or kind == "evidence_changed"
            or event.get("incident_id")):
        return "recovery"
    return "control"


class EventFeed(Feed):
    """``ops_events`` that no action owns: incidents' history, the supervisor's considerations and policy
    changes, capacity plans, unmatched agent results. With ``action_id=`` (or an action entity) also that
    action's own lifecycle, and with an incident, the incident's evidence changes (left out of the stream
    otherwise: they repeat)."""
    name, rank = "event", 5
    sources = frozenset({"control", "recovery", "policy", "coordination", "access"})
    entity_kinds = frozenset({"action", "incident", "pool", "host", "vm", "runner", "plan"})

    def __init__(self, storage, names: Names):
        self.s, self.names = storage, names
        self._incidents = None

    def wanted(self, f):
        if f["action_id"] or f["incident_id"]:
            return self.can(f)
        return super().wanted(f)

    def watermark(self):
        with self.s._transaction(write=False):
            return self.s.db.execute("SELECT COALESCE(MAX(seq),0) FROM ops_events").fetchone()[0]

    def _named_incidents(self, f) -> list[str]:
        """The incidents whose resource names an entity asked for, read once per page."""
        if self._incidents is None:
            wanted = set(f["entity"])
            self._incidents = []
            for ident, kind, resource in self.s.db.execute(
                    "SELECT incident_id,kind,resource_json FROM ops_incidents"):
                entities = self._resource_entities(json.loads(resource) or {})
                if (("incident", ident) in wanted
                        or any((e["kind"], e["id"]) in wanted for e in entities)):
                    self._incidents.append(ident)
        return self._incidents

    def _resource_entities(self, resource: dict) -> list[dict]:
        entities = []
        if resource.get("labels"):
            entities.append({"kind": "pool", "id": pool_name(tuple(resource["labels"]))})
        if resource.get("host"):
            entities.append({"kind": "host", "id": resource["host"]})
        if resource.get("vm"):
            entities += self.names.vm(resource["vm"])
        return entities

    def _match(self, f) -> tuple[str, list]:
        actions = [ident for kind, ident in f["entity"] if kind == "action"]
        incidents = [ident for kind, ident in f["entity"] if kind == "incident"]
        if f["action_id"]:
            base, args = "1", []
        elif f["incident_id"]:
            base, args = "action_id IS NULL", []
        else:
            base = ("((action_id IS NULL AND (kind!='evidence_changed' OR incident_id IN (SELECT value FROM json_each(?))))"
                    " OR action_id IN (SELECT value FROM json_each(?)))")
            args = [json.dumps(incidents), json.dumps(actions)]
        if not f["entity"]:
            return base, args
        named = [("action_id IN (SELECT value FROM json_each(?))", [json.dumps(actions)]),
                 ("incident_id IN (SELECT value FROM json_each(?))", [json.dumps(self._named_incidents(f))])]
        for kind, ident in f["entity"]:
            if kind in ("plan", "runner", "host"):
                named += [("instr(payload_json,?)>0", [needle]) for needle in self.names.needles(kind, ident)]
        sql, more = _any(named)
        return f"{base} AND {sql}", args + more

    def batches(self, frozen, before, f):
        with self.s._transaction(write=False):
            match, args = self._match(f)
            sql = f"SELECT *, ({match}) AS _m FROM ops_events WHERE seq<=?"
            args.append(frozen)
            if f["action_id"]:
                sql += " AND action_id=?"; args.append(f["action_id"])
            if f["incident_id"]:
                sql += " AND incident_id=?"; args.append(f["incident_id"])
            extra, more = _bounds(f, "observed_at"); sql += extra; args += more
            extra, more = _after(before, self.rank, "observed_at", "seq"); sql += extra; args += more
            sql += " ORDER BY observed_at DESC, seq DESC LIMIT ?"; args.append(BATCH)
            rows = _rows(self.s.db, sql, args)
            shown = [r for r in rows if r["_m"]]
            owners = sorted({r["action_id"] for r in shown if r["action_id"]})
            transports = dict(self.s.db.execute(
                "SELECT action_id,transport FROM ops_actions WHERE action_id IN (SELECT value FROM json_each(?))",
                (json.dumps(owners),)).fetchall()) if owners else {}
            kinds = self._incident_kinds(sorted({r["incident_id"] for r in shown if r["incident_id"]}))
        out = []
        for r in rows:
            if not r.pop("_m"):
                out.append({"_key": (r["observed_at"], self.rank, r["seq"]), "_hidden": True})
            else:
                out.append(self.row(decode(r), transports.get(r["action_id"]), kinds))
        return out

    def _incident_kinds(self, ids):
        if not ids:
            return {}
        return {r[0]: (r[1], json.loads(r[2])) for r in self.s.db.execute(
            "SELECT incident_id,kind,resource_json FROM ops_incidents WHERE incident_id IN (%s)"
            % ",".join("?" * len(ids)), ids)}

    def row(self, e, transport, kinds):
        kind = e.get("kind")
        payload = e.get("payload") or {}
        entities = []
        if e.get("action_id"):
            entities.append({"kind": "action", "id": e["action_id"]})
        incident = kinds.get(e.get("incident_id"))
        if e.get("incident_id"):
            entities.append({"kind": "incident", "id": e["incident_id"]})
        if incident:
            entities += self._resource_entities(incident[1] or {})
        if payload.get("plan_id"):
            entities.append({"kind": "plan", "id": str(payload["plan_id"])})
        runner = self.names.resource_runner.get(payload.get("resource_id"))
        if runner:
            entities += self.names.runner(runner)
        what = (incident[0] if incident else "").replace("_", " ")
        summary = {"incident_opened": f"Incident opened: {what}", "evidence_changed": f"Evidence changed: {what}",
                   "supervisor_policy_changed": "Recovery policy changed",
                   "supervisor_breaker_reset": "Recovery breaker reset" if payload.get("resource_id")
                   else "Safety hold cleared",
                   "supervisor_considered": "Supervisor considered a start: " + str(payload.get("decision") or ""),
                   "capacity_plan_created": "Capacity plan created", "capacity_plan_updated": "Capacity plan updated",
                   }.get(kind) or (f"Incident {kind[9:]}: {what}" if str(kind).startswith("incident_")
                                   else str(kind).replace("_", " ").capitalize())
        actor = e.get("actor") or e.get("source_id") if e.get("source_kind") != "observation" else "detector"
        if e.get("source_kind") == "supervisor":
            actor = "supervisor"
        refused = kind in ("control_refused", "coordination_refused", "controller_request_denied")
        return {"_key": (e["observed_at"], self.rank, e["seq"]), "id": f"event:{e['seq']}", "at": e["observed_at"],
                "source": event_source(e, transport), "actor": actor, "kind": kind, "summary": summary.strip(),
                "entities": _unique(entities), "verification": "refused" if refused else "none",
                "decision": kind in DECISION_EVENTS or str(kind).startswith(("controller_request_", "coordination_granted")),
                "action_id": e.get("action_id"), "incident_id": e.get("incident_id"),
                "state": None, "updated_at": None, "raw": e}


class AuditFeed(Feed):
    """The audit log's controls the action journal does not record: artifact storage's verify and copy, and
    runner controls the journal no longer holds: those older than its oldest retained action, and those up
    to the newest it pruned that no action it kept accounts for (so each control is one row). Its rows name
    no entity. Credentials in the text the audit log took from a request are cut."""
    name, rank, sources = "audit", 4, frozenset({"control"})

    def __init__(self, store, journal_floor: dict | None = None):
        """``journal_floor`` (cifleet/collector.py ``_journal_floor``): ``oldest``, when the oldest action
        the journal holds was requested, None when it holds none; ``pruned_through``, the newest request
        among those it pruned; ``retained``, the (action, target, created_at, updated_at) of the actions
        it holds requested up to then."""
        floor = journal_floor or {}
        self.store = store
        oldest = floor.get("oldest")
        self.through = 2 ** 62 if oldest is None else max(oldest - 1, floor.get("pruned_through") or 0)
        self.retained = {}
        for action, target, created, updated in floor.get("retained") or ():
            self.retained.setdefault((action, str(target)), []).append((created, updated))

    def watermark(self):
        with self.store.lock:
            return self.store.db.execute("SELECT COALESCE(MAX(rowid),0) FROM audit").fetchone()[0]

    def _journaled(self, r) -> bool:
        """Whether an action the journal holds is this control (requested within 5 s of it, or this is its
        result while it was open)."""
        return any(created - 5 <= r["ts"] <= updated + 5
                   for created, updated in self.retained.get((r.get("action"), str(r.get("target"))), ()))

    def batches(self, frozen, before, f):
        marks = ",".join("?" * len(JOURNALED_CONTROLS))
        sql, args = (f"SELECT rowid AS seq,*, (action NOT IN ({marks}) OR ts<=?) AS _m FROM audit WHERE rowid<=?",
                     [*sorted(JOURNALED_CONTROLS), self.through, frozen])
        extra, more = _bounds(f, "ts"); sql += extra; args += more
        extra, more = _after(before, self.rank, "ts", "rowid"); sql += extra; args += more
        sql += " ORDER BY ts DESC, rowid DESC LIMIT ?"; args.append(BATCH)
        with self.store.lock:
            rows = _rows(self.store.db, sql, args)
        out = []
        for r in rows:
            key = (r["ts"], self.rank, r["seq"])
            if not r.pop("_m") or (r.get("action") in JOURNALED_CONTROLS and self._journaled(r)):
                out.append({"_key": key, "_hidden": True})
                continue
            r = {k: _scrub(v) for k, v in r.items()}
            result = str(r.get("result") or "")
            out.append({"_key": key, "id": f"audit:{r['seq']}", "at": r["ts"],
                        "source": "control", "actor": r.get("actor"), "kind": r.get("action"),
                        "summary": f"{str(r.get('action') or '').replace('.', ' ').replace('_', ' ').capitalize()} "
                                   f"{r.get('target') or ''} · {result}".strip(),
                        "entities": [], "verification": "refused" if result.startswith("refused") else "none",
                        "decision": True, "action_id": None, "incident_id": None,
                        "state": None, "updated_at": None, "raw": r})
        return out


def _pr(repo, number):
    return [{"kind": "pr", "id": f"{repo}#{number}"}] if repo and number else []


class LaneFeed(Feed):
    """Lane history per PR (``lane_events``)."""
    name, rank, sources = "lane", 3, frozenset({"lane"})
    entity_kinds = frozenset({"pr"})

    def __init__(self, lane_store):
        self.store = lane_store

    def watermark(self):
        return (self.store.one("SELECT COALESCE(MAX(seq),0) AS m FROM lane_events") or {}).get("m", 0)

    def batches(self, frozen, before, f):
        sql, args = "SELECT * FROM lane_events WHERE seq<=?", [frozen]
        prs = [ident.rpartition("#") for kind, ident in f["entity"] if kind == "pr"]
        if f["entity"]:  # only a PR names a lane row: the others cannot match one
            sql += " AND (%s)" % (" OR ".join("(repo=? AND pr=?)" for _ in prs) or "0")
            for repo, _, number in prs:
                args += [repo, int(number) if number.isdigit() else -1]
        extra, more = _bounds(f, "at"); sql += extra; args += more
        extra, more = _after(before, self.rank, "at", "seq"); sql += extra; args += more
        sql += " ORDER BY at DESC, seq DESC LIMIT ?"; args.append(BATCH)
        out = []
        for r in self.store.rows(sql, args):
            r["payload"] = json.loads(r.get("payload") or "{}")
            pr = f"{r['repo']}#{r['pr']}" if r.get("repo") and r.get("pr") else "the lane"
            out.append({"_key": (r["at"], self.rank, r["seq"]), "id": f"lane:{r['seq']}", "at": r["at"],
                        "source": "lane", "actor": r.get("actor") or "batcher", "kind": r["kind"],
                        "summary": f"{pr} {str(r['kind']).replace('_', ' ')}",
                        "entities": _pr(r.get("repo"), r.get("pr")), "verification": "none",
                        "decision": r["kind"] in LANE_DECISIONS, "action_id": None, "incident_id": None,
                        "state": None, "updated_at": None, "raw": r})
        return out


RELEASE_WORDS = {"build_requested": "build requested", "build_uploaded": "build uploaded", "build_failed": "build failed",
                 "build_expired": "build request expired", "build_cancelled": "build cancelled",
                 "build_unconfirmed": "build finished without an upload record",
                 "automatic_paused": "automatic builds paused", "automatic_resumed": "automatic builds resumed",
                 "external_paused": "external testers paused", "external_resumed": "external testers resumed"}
RELEASE_VERIFICATION = {"build_requested": "pending", "build_uploaded": "verified", "build_failed": "failed",
                        "build_expired": "failed", "build_unconfirmed": "failed"}


class ReleaseFeed(Feed):
    """Mobile builds asked for, how each ended, and pauses (``release_events``)."""
    name, rank, sources = "release", 7, frozenset({"releases"})
    entity_kinds = frozenset({"app"})

    def __init__(self, releases):
        self.releases = releases

    def watermark(self):
        return (self.releases.one("SELECT COALESCE(MAX(seq),0) AS m FROM release_events") or {}).get("m", 0)

    def batches(self, frozen, before, f):
        sql, args = "SELECT * FROM release_events WHERE seq<=?", [frozen]
        if f["entity"]:
            apps = [ident for kind, ident in f["entity"] if kind == "app"]
            sql += " AND (%s)" % (" OR ".join("app=?" for _ in apps) or "0")
            args += apps
        extra, more = _bounds(f, "at"); sql += extra; args += more
        extra, more = _after(before, self.rank, "at", "seq"); sql += extra; args += more
        sql += " ORDER BY at DESC, seq DESC LIMIT ?"; args.append(BATCH)
        out = []
        for r in self.releases.rows(sql, args):
            r["payload"] = json.loads(r["payload"])
            name = (self.releases.by_id.get(r["app"]) or {}).get("name", r["app"])
            verdict = RELEASE_VERIFICATION.get(r["kind"], "none")
            if r["kind"] == "build_requested" and self.releases.one(
                    "SELECT 1 FROM release_events WHERE request_id=? AND kind!='build_requested'", (r["request_id"],)):
                verdict = "none"  # its own later row says how it ended
            why = r["payload"].get("reason") or r["payload"].get("detail")
            out.append({"_key": (r["at"], self.rank, r["seq"]), "id": f"release:{r['seq']}", "at": r["at"],
                        "source": "releases", "actor": r["actor"], "kind": r["kind"],
                        "summary": f"{name} {RELEASE_WORDS.get(r['kind'], r['kind'])}" + (f": {why}" if why else ""),
                        "entities": [{"kind": "app", "id": r["app"]}], "verification": verdict,
                        "decision": r["actor"] != "ci-fleet", "action_id": None, "incident_id": None,
                        "state": None, "updated_at": None, "raw": r})
        return out


class BatcherFeed(Feed):
    """The lane batcher's log (``lane_transitions``): every mode transition with the numbers behind it."""
    name, rank, sources = "batcher", 2, frozenset({"lane"})

    def __init__(self, lane_store):
        self.store = lane_store

    def watermark(self):
        return (self.store.one("SELECT COALESCE(MAX(seq),0) AS m FROM lane_transitions") or {}).get("m", 0)

    def batches(self, frozen, before, f):
        sql, args = "SELECT * FROM lane_transitions WHERE seq<=?", [frozen]
        extra, more = _bounds(f, "at"); sql += extra; args += more
        extra, more = _after(before, self.rank, "at", "seq"); sql += extra; args += more
        sql += " ORDER BY at DESC, seq DESC LIMIT ?"; args.append(BATCH)
        out = []
        for r in self.store.rows(sql, args):
            r["signals"] = json.loads(r.get("signals") or "{}")
            reason = f": {r['reason']}" if r.get("reason") else ""
            out.append({"_key": (r["at"], self.rank, r["seq"]), "id": f"batcher:{r['seq']}", "at": r["at"],
                        "source": "lane", "actor": r.get("actor") or "batcher", "kind": "batcher_" + str(r["kind"]).lower(),
                        "summary": f"Lane batcher {r['kind']}{reason}", "entities": [], "verification": "none",
                        "decision": True, "action_id": None, "incident_id": None,
                        "state": None, "updated_at": None, "raw": r})
        return out


class DispatchFeed(Feed):
    """The Firecracker dispatcher's operations (``scheduler_requests``), as ``/api/scheduler`` lists them."""
    name, rank, sources = "dispatch", 1, frozenset({"firecracker"})
    entity_kinds = frozenset({"host", "job"})

    def __init__(self, inbox, job_actions_only: bool):
        self.inbox, self.jobs_only = inbox, job_actions_only

    def watermark(self):
        from contextlib import closing
        with closing(self.inbox.connect()) as db:
            return db.execute("SELECT COALESCE(MAX(rowid),0) FROM scheduler_requests").fetchone()[0]

    def batches(self, frozen, before, f):
        from contextlib import closing
        from .scheduler_plane import JOB_ACTIONS
        named = [("instr(command,?)>0", [json.dumps(ident)[1:-1]]) for kind, ident in f["entity"] if kind in self.entity_kinds]
        match, args = _any(named) if f["entity"] else ("1", [])
        sql = f"SELECT *, ({match}) AS _m FROM scheduler_requests WHERE rowid<=?"
        args.append(frozen)
        extra, more = _bounds(f, "created"); sql += extra; args += more
        extra, more = _after(before, self.rank, "created", "id"); sql += extra; args += more
        sql += " ORDER BY created DESC, id DESC LIMIT ?"; args.append(BATCH)
        with closing(self.inbox.connect()) as db:
            rows = _rows(db, sql, args)
        out = []
        for r in rows:
            command = json.loads(r["command"])
            key = (r["created"], self.rank, r["id"])
            if not r.pop("_m") or (self.jobs_only and command.get("action") not in JOB_ACTIONS):
                out.append({"_key": key, "_hidden": True})  # read but not this caller's to see
                continue
            entities = [{"kind": "host", "id": command["host"]}] if command.get("host") else []
            attempt = command.get("attempt") or {}
            if attempt.get("job_id") is not None:
                entities.append({"kind": "job", "id": str(attempt["job_id"])})
            status = r["status"]
            out.append({"_key": key, "id": f"firecracker:{r['id']}", "at": r["created"], "source": "firecracker",
                        "actor": r["actor"], "kind": command.get("action"),
                        "summary": f"Dispatcher {command.get('action')} {command.get('host') or ''}".strip()
                                   + f" · {r.get('placement') or status}",
                        "entities": entities,
                        "verification": {"requested": "pending", "acknowledged": "verified",
                                         "rejected": "refused"}.get(status, "none"),
                        "decision": True, "action_id": None, "incident_id": None,
                        "state": status, "updated_at": None,
                        "raw": dict(command, created=r["created"], actor=r["actor"], status=status,
                                    reason=r["reason"], placement=r["placement"])})
        return out


class OverflowFeed(Feed):
    """The scaler's ledger events, as far as its status report carries them (its newest few)."""
    name, rank, sources = "overflow", 0, frozenset({"overflow"})
    entity_kinds = frozenset({"vm"})

    def __init__(self, events: list[dict]):
        rows, seen = [], {}
        for e in events:
            at = e.get("at")
            if not _number(at):
                continue
            # The ledger keeps no id: the event's text and time are its identity in the scaler's report, and
            # the same event twice in one report is told apart by its occurrence.
            key = f"{at:.6f}:{e.get('kind')}:{e.get('detail')}"
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > 1:
                key += f":{seen[key]}"
            entities = [{"kind": "vm", "id": iid} for iid in INSTANCE.findall(str(e.get("detail") or ""))]
            rows.append({"_key": (at, self.rank, key), "id": "overflow:" + key, "at": at, "source": "overflow",
                         "actor": "scaler", "kind": e.get("kind"), "summary": str(e.get("detail") or ""),
                         "entities": _unique(entities), "verification": "none",
                         "decision": e.get("kind") in OVERFLOW_DECISIONS, "action_id": None, "incident_id": None,
                         "state": None, "updated_at": None, "raw": e})
        self.rows = sorted(rows, key=lambda r: r["_key"], reverse=True)

    def watermark(self):
        return max((r["at"] for r in self.rows), default=0)

    def scan(self, frozen, before, f):
        for r in self.rows:
            if r["at"] > frozen or (before is not None and not r["_key"] < tuple(before)):
                continue
            if (f["since"] is not None and r["at"] < f["since"]) or (f["until"] is not None and r["at"] > f["until"]):
                continue
            yield r


# -- the read ------------------------------------------------------------------------------------

def matches(row: dict, f: dict) -> bool:
    if row["source"] not in f["sources"]:
        return False
    if f["entity"] and not any((e["kind"], e["id"]) in f["entity"] for e in row["entities"]):
        return False
    if f["incident_id"] and row.get("incident_id") != f["incident_id"]:
        return False
    if f["action_id"] and row.get("action_id") != f["action_id"]:
        return False
    if f["decisions"] and not row["decision"]:
        return False
    if f["unverified"] and not (row["action_id"] and row["source"] in ("control", "recovery")
                                and row["verification"] in ("pending", "none")):
        return False
    return True


def read(f: dict, feeds: list[Feed], status: dict, boundary: dict) -> dict:
    """One page. ``feeds`` are the feeds that could be read; ``status`` says per source what the collector
    holds (``complete``, ``partial`` with a reason, ``unavailable``, ``withheld``, ``not_configured``);
    ``boundary`` is the action journal's (its retention generation and completeness)."""
    filters = _filters(f)
    feeds = [feed for feed in feeds if feed.wanted(f)]
    if f["cursor"]:
        c = _decode_cursor(f["cursor"], filters, boundary["retention_generation"])
        frozen, before = c["w"], tuple(c["k"])
    else:
        frozen, before = {feed.name: feed.watermark() for feed in feeds}, None
    streams = [feed.scan(frozen[feed.name], before, f) for feed in feeds if feed.name in frozen]
    rows, scanned, last, exhausted = [], 0, None, True
    for row in heapq.merge(*streams, key=lambda r: r["_key"], reverse=True):
        scanned += 1
        last = row["_key"]
        if not row.get("_hidden") and matches(row, f):
            rows.append(row)
            if len(rows) > f["limit"]:
                break
        if scanned >= SCAN_LIMIT:
            exhausted = False
            break
    more = len(rows) > f["limit"]
    rows = rows[:f["limit"]]
    # A page stops before it serializes past PAGE_BYTES; a single row past it alone keeps its row but not its
    # store record (``raw`` says so).
    size, kept = 4096, []
    for row in rows:
        one = len(json.dumps(row, default=str, ensure_ascii=True))
        if kept and size + one > PAGE_BYTES:
            break
        if one > PAGE_BYTES - 4096:
            row["raw"] = {"omitted": "the store's record is larger than a page"}
            one = len(json.dumps(row, default=str, ensure_ascii=True))
        size += one
        kept.append(row)
    truncated = len(kept) < len(rows)
    rows = kept
    if more or truncated:
        resume = rows[-1]["_key"]
    elif not exhausted:
        resume = last
    else:
        resume = None
    for row in rows:
        row.pop("_key", None)
    wanted = set(f["sources"])
    incomplete = [{"source": name, "reason": state["reason"]} for name, state in status.items()
                  if name in wanted and state["state"] in ("partial", "unavailable")]
    return {"schema_version": 1, "rows": rows,
            "next_cursor": _encode({"v": CURSOR_VERSION, "w": frozen, "g": boundary["retention_generation"],
                                    "f": filters, "k": list(resume)}) if resume else None,
            "scan_limited": not exhausted and not more and not truncated, "truncated": truncated,
            "filters": filters,
            "sources": {name: status[name] for name in SOURCES if name in wanted},
            "incomplete": incomplete,
            "withheld": [name for name, state in status.items() if name in wanted and state["state"] == "withheld"],
            "journal_complete": boundary.get("journal_complete"),
            "pending_journal_events": boundary.get("pending_journal_events")}
