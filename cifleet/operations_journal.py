"""Observed legacy control history, not reliable delivery or recovery evidence.

Collector->Store is the lock order. A journal failure precedes the matching
external effect. Results use exact command/owner/action/target correlation;
legacy shared-token claims remain agent-reported, never host attestations.
"""
from __future__ import annotations

import hashlib
import json
import secrets

from .operations import MAX_RECORD_BYTES, json_text
from .operations_store import OperationsCapacityError, OperationsError

ACTION_RESERVE_BYTES = 16 * 1024
PENDING_BYTES = 8 * 1024
MAX_UNRESOLVED = 256  # potentially active actions; at the limit every new control, claim and intent is refused
UNRESOLVED_HIGH = MAX_UNRESOLVED * 4 // 5 + 1  # logged from here on (Collector._close_finished_controls)

UNRESOLVED = frozenset({"requested", "queued_volatile", "offered_unacknowledged"})


# Seconds after a control returned before the forge's "online" counts as contact made since: Forgejo calls a
# runner online for up to a minute after it last heard from it.
ONLINE_LAG = 90


def control_finished(action, seen, result_at):
    """Whether this observation shows the control's work over, not merely accepted.

    ``seen`` is the owner agent's report of the runner beside the forge's
    reading of it (Collector._control_observations), each taken after the
    agent returned the control. It proves no causation and no recovery.
    """
    if min(seen["reported_at"], seen["forge_at"]) <= result_at:
        return False
    kind = seen["kind"]
    if action == "drain":  # stopped, and no job left on it
        # A runner in a VM reads draining until its stop is verified; a launchd runner reads paused only once
        # launchd no longer has its job.
        stopped = {"systemd": seen["state"] in ("inactive", "failed"), "standby": not seen["online"],
                   "incus": True, "lima": True, "launchd": True}.get(kind, False)
        # Only an explicit "not draining" counts. A standby's report has no such field: the forge's offline decides.
        settled = seen["draining"] is False or kind == "standby" and seen["draining"] is None
        return seen["paused"] is True and settled and seen["busy"] == 0 and stopped
    if seen["forge_at"] < result_at + ONLINE_LAG:
        return False
    up = (seen["online"] and (kind != "systemd" or seen["state"] == "active")
          and (kind != "incus" or seen["vm"] == "Running"))
    if action == "resume":  # a standby its controller has parked is resumed though it stays offline
        return (seen["paused"] is False and seen["draining"] is not True
                and bool(up or kind == "standby" and seen["parked"]))
    return action == "start_vm" and seen["vm"] == "Running" and bool(up)


class ActionConflict(OperationsError):
    pass


class ActionJournal:
    def __init__(self, storage):
        self.s = storage
        self.db = storage.db

    def _row(self, action_id):
        c = self.db.execute("SELECT * FROM ops_actions WHERE action_id=?", (action_id,))
        row = c.fetchone()
        return dict(zip((d[0] for d in c.description), row)) if row else None

    def _account(self, delta, protect_action=None, *, admission=False, protect_event=None):
        bound = self.s.limits.payload_bytes - (self.s.limits.reserve_bytes if admission else 0)
        if self.s.payload_bytes() + delta > bound:
            self.prune(0, pressure=True, protect_action=protect_action, protect_event=protect_event)
        self.s._account(delta, new_incident=admission, critical=not admission)

    def _event(self, kind, row, now, *, source_kind="operator", source_id=None, payload=None, event_id=None, actor=None, mandatory=True):
        if self.db.execute("SELECT COUNT(*) FROM ops_events").fetchone()[0] >= self.s.limits.events:
            self.prune(now, pressure=True, protect_action=row["action_id"] if row else None)
        if self.db.execute("SELECT COUNT(*) FROM ops_events").fetchone()[0] >= self.s.limits.events:
            self.s._compact_observations()
        if self.db.execute("SELECT COUNT(*) FROM ops_events").fetchone()[0] >= self.s.limits.events:
            if mandatory and row is not None and kind != "control_request_observed":
                self._pending_fact(row, kind, now, source_kind, source_id, payload or {}, event_id, actor)
                return
            raise OperationsCapacityError("journal event capacity reached")
        encoded = json_text(payload or {})
        inserted = self.db.execute("INSERT INTO ops_events(event_id,incident_id,action_id,command_id,kind,observed_at,"
            "source_kind,source_id,actor,payload_version,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (event_id or secrets.token_hex(16), row.get("incident_id") if row else None,
             row["action_id"] if row else None, row.get("command_id") if row else None, kind, now,
             source_kind, source_id, actor if actor is not None else row["actor"] if row else None, 1, encoded))
        self._account(len(encoded.encode()), row["action_id"] if row else None,
                      admission=not mandatory or row is None or kind == "control_request_observed", protect_event=inserted.lastrowid)

    def _pending_fact(self, row, kind, now, source_kind, source_id, payload, event_id, actor=None):
        current = self._row(row["action_id"])
        resolution = json.loads(current["resolution_json"])
        facts = resolution.setdefault("pending_events", [])
        fact = {"event_id": event_id or secrets.token_hex(16), "kind": kind, "observed_at": now,
                "source_kind": source_kind, "source_id": source_id, "payload": payload,
                "actor": actor if actor is not None else row["actor"]}
        if any(f["event_id"] == fact["event_id"] for f in facts):
            return
        if len(facts) >= 8:
            raise OperationsCapacityError("mandatory fact reserve exhausted")
        facts.append(fact)
        json_text(facts, PENDING_BYTES)
        encoded = json_text(resolution)
        if sum(len(v.encode()) for v in (current["target_json"], current["evidence_json"], current["verification_json"], encoded)) > MAX_RECORD_BYTES:
            raise OperationsCapacityError("action record byte capacity reached")
        self.db.execute("UPDATE ops_actions SET resolution_json=? WHERE action_id=?", (encoded, row["action_id"]))
        self._account(len(encoded.encode()) - len(current["resolution_json"].encode()), row["action_id"])

    def request(self, actor, request, now, generation, *, scope, request_key=None):
        with self.s._transaction():
            return self._request_locked(actor, request, now, generation, scope=scope, request_key=request_key)

    def _request_locked(self, actor, request, now, generation, *, scope, request_key=None,
                        canonical_request=None, public_request=None, transport=None, command_id=None, state="requested", origin="operator"):
        """Shared admission boundary; caller owns the transaction for an atomic outbox."""
        if not self.db.in_transaction:
            raise RuntimeError("action admission requires a transaction")
        body = public_request if public_request is not None else {k: request.get(k) for k in ("action", "target", "repo", "reason")}
        encoded = json_text(body)
        digest = hashlib.sha256(json_text(canonical_request if canonical_request is not None else body).encode()).hexdigest()
        key = hashlib.sha256(json_text([scope, actor, request_key]).encode()).hexdigest() if request_key else None
        if generation != self.s._get("collector_generation"):
            raise ActionConflict("collector generation is no longer current")
        if key:
            found = self.db.execute("SELECT action_id,request_hash FROM ops_actions WHERE request_key=?", (key,)).fetchone()
            if found:
                if found[1] != digest:
                    raise ActionConflict("idempotency key is already used for another request")
                return self._row(found[0]), False
        active = self.db.execute("SELECT COUNT(*) FROM ops_actions WHERE protection='potentially_active'").fetchone()[0]
        if active >= MAX_UNRESOLVED:
            raise OperationsCapacityError("unresolved action capacity reached")
        if self.s.action_reserve(active + 1, guarded_extra=1 if transport == "guarded_v2" else 0) > self.s.limits.reserve_bytes:
            raise OperationsCapacityError("mandatory action facts lack reserved byte capacity")
        self.prune(now)
        if self.db.execute("SELECT COUNT(*) FROM ops_actions").fetchone()[0] >= self.s.limits.closed_rows + 256:
            raise OperationsCapacityError("action history/idempotency capacity reached")
        row = {"action_id": secrets.token_hex(16), "incident_id": None, "command_id": command_id,
               "request_key": key, "request_hash": digest, "actor": actor, "origin": origin,
               "action": str(request.get("action", ""))[:64], "target_json": encoded,
               "transport": transport or ("legacy_volatile" if request.get("action") in ("drain", "resume", "start_vm") else "forge_request"),
               "state": state, "version": 1, "protection": "potentially_active",
               "created_at": now, "updated_at": now,
               "evidence_json": json_text({"collector_generation": generation}),
               "verification_json": json_text({"level": "unverified"}), "resolution_json": "{}"}
        self.db.execute("INSERT INTO ops_actions (" + ",".join(row) + ") VALUES (" +
                        ",".join("?" for _ in row) + ")", tuple(row.values()))
        self._account(sum(len(row[c].encode()) for c in ("target_json", "evidence_json", "verification_json", "resolution_json")),
                      row["action_id"], admission=True)
        self._event("control_request_observed", row, now, payload={"transport": row["transport"]})
        return row, True


    def _transition(self, row, state, kind, now, *, detail=None, protection=None, source_kind="operator", source_id=None):
        if row["state"] == state and not detail:
            return row
        old_evidence = row["evidence_json"]
        evidence = json.loads(old_evidence)
        evidence.update(detail or {})
        encoded = json_text(evidence, 4096)
        self.db.execute("UPDATE ops_actions SET state=?,version=version+1,updated_at=?,evidence_json=?,protection=? "
                        "WHERE action_id=?", (state, now, encoded, protection or row["protection"], row["action_id"]))
        self._account(len(encoded.encode()) - len(old_evidence.encode()), row["action_id"])
        row = self._row(row["action_id"])
        self._event(kind, row, now, source_kind=source_kind, source_id=source_id,
                    payload={"state": state, "version": row["version"], "verification": "unverified"})
        return row

    def queued(self, action_id, command, owner, now):
        with self.s._transaction():
            row = self._row(action_id)
            if (row is None or row["state"] != "requested" or
                    json.loads(row["evidence_json"])["collector_generation"] != self.s._get("collector_generation")):
                raise ActionConflict("action is not awaiting its first enqueue")
            self.db.execute("UPDATE ops_actions SET command_id=? WHERE action_id=?", (command["id"], action_id))
            row["command_id"] = command["id"]
            return self._transition(row, "queued_volatile", "control_queued_volatile", now,
                detail={"owner": owner, "owner_role": "host", "queued_at": now, "expires_at": now + 60,
                        "target": command["target"], "uuid": command.get("uuid")})

    def refused(self, action_id, now, code="validation_refused"):
        with self.s._transaction():
            return self._transition(self._row(action_id), "refused", "control_refused", now,
                                    detail={"reason_code": code}, protection="history_only")

    def uncertain(self, action_id, now):
        with self.s._transaction():
            return self._transition(self._row(action_id), "delivery_unknown", "control_delivery_unknown", now,
                                    source_kind="collector")

    def forge_returned(self, action_id, now):
        with self.s._transaction():
            return self._transition(self._row(action_id), "forge_request_returned", "forge_result_observed", now,
                                    protection="history_only", source_kind="forge")

    def offer(self, owner, commands, now):
        """Commit all offered/expired facts before caller removes queue entries."""
        live, expired = [], []
        with self.s._transaction():
            for command in commands:
                found = self.db.execute("SELECT action_id FROM ops_actions WHERE command_id=?", (command["id"],)).fetchone()
                if not found:
                    raise ActionConflict("pending command has no journaled intent")
                row = self._row(found[0]); evidence = json.loads(row["evidence_json"])
                if row["state"] != "queued_volatile" or evidence.get("owner") != owner:
                    continue
                if now > evidence["expires_at"]:
                    self._transition(row, "expired_undelivered", "control_expired_undelivered", now,
                                     protection="history_only", source_kind="collector")
                    expired.append(command)
                else:
                    self._transition(row, "offered_unacknowledged", "control_offered_unacknowledged", now,
                                     detail={"offered_at": now}, source_kind="collector", source_id=owner)
                    live.append(command)
        return live, expired

    def expire(self, commands, now):
        """Only still-queued, never-offered commands can expire as undelivered."""
        expired = []
        with self.s._transaction():
            for command in commands:
                found = self.db.execute("SELECT action_id FROM ops_actions WHERE command_id=?", (command["id"],)).fetchone()
                if not found:
                    continue
                row = self._row(found[0]); evidence = json.loads(row["evidence_json"])
                if row["state"] == "queued_volatile" and now > evidence["expires_at"]:
                    self._transition(row, "expired_undelivered", "control_expired_undelivered", now,
                                     protection="history_only", source_kind="collector")
                    expired.append(command["id"])
        return expired

    def restart(self, now):
        # Called in the same transaction as the new collector generation.
        rows = self.db.execute("SELECT action_id FROM ops_actions WHERE state IN "
                               "('requested','queued_volatile','offered_unacknowledged')").fetchall()
        for (action_id,) in rows:
            self._transition(self._row(action_id), "delivery_unknown", "control_delivery_unknown", now,
                             source_kind="collector")

    def result(self, agent, role, result, now):
        if not isinstance(result, dict):
            raise ValueError("agent result must be an object")
        raw = result.get("result", "")
        text = raw if isinstance(raw, str) else "invalid"
        valid_claim = all(isinstance(result.get(k, ""), str) and len(result.get(k, "")) <= 256
                          for k in ("id", "action", "target"))
        claim = {k: result.get(k, "") if valid_claim else "invalid" for k in ("id", "action", "target")}
        claim["result_digest"] = hashlib.sha256(text.encode()).hexdigest()
        event_id = hashlib.sha256(json_text([agent, role, claim]).encode()).hexdigest()
        with self.s._transaction():
            if self.db.execute("SELECT 1 FROM ops_events WHERE event_id=?", (event_id,)).fetchone():
                return
            found = self.db.execute("SELECT action_id FROM ops_actions WHERE command_id=?", (claim["id"],)).fetchone()
            row = self._row(found[0]) if found else None
            if row and any(f["event_id"] == event_id for f in json.loads(row["resolution_json"]).get("pending_events", [])):
                return
            evidence = json.loads(row["evidence_json"]) if row else {}
            exact = (valid_claim and row is not None and role == "host" and evidence.get("owner") == agent
                     and row["action"] == claim["action"] and evidence.get("target") == claim["target"])
            matched = exact and row["state"] in ("offered_unacknowledged", "delivery_unknown")
            if (exact and row["state"] == "agent_reported" and row["protection"] == "potentially_active"
                    and not evidence.get("result_conflict")):
                # A second, different result for this very command: only a person can say which one holds.
                encoded = json_text(dict(evidence, result_conflict=True))
                self.db.execute("UPDATE ops_actions SET evidence_json=? WHERE action_id=?", (encoded, row["action_id"]))
                self._account(len(encoded.encode()) - len(row["evidence_json"].encode()), row["action_id"])
            if matched and evidence.get("result_digest"):
                # Different repeated results are conflicts, not another completion.
                matched = False
            payload = {"reported": claim, "provenance": "shared_token_agent_claim",
                       "correlation": "exact" if matched else "unmatched", "resource_outcome": "unverified"}
            if matched:
                kind = next((k for k in ("failed", "held") if text.startswith(k + ":")), None)  # the agent's own words
                encoded = json_text(dict(evidence, result_digest=claim["result_digest"],
                                         **({"result_kind": kind} if kind else {})))
                self.db.execute("UPDATE ops_actions SET state='agent_reported',version=version+1,updated_at=?,"
                                "evidence_json=? WHERE action_id=?", (now, encoded, row["action_id"]))
                self._account(len(encoded.encode()) - len(row["evidence_json"].encode()), row["action_id"])
            self._event("agent_result_observed", row if matched else None, now, source_kind="agent_reported",
                        source_id=agent, payload=payload, event_id=event_id)

    def unresolved(self):
        with self.s.lock:
            return self.db.execute(
                "SELECT COUNT(*) FROM ops_actions WHERE protection='potentially_active'").fetchone()[0]

    def close_finished(self, observed, now, limit=50):
        """Release the admission slot of legacy controls whose work is over; return how many closed.

        Only a control whose owner returned an exactly matched, unconflicted
        result, on a recorded runner UUID. It is over when ``observed`` (by
        UUID) shows the state it asked for (``control_finished``), or when a
        later control on that runner, offered after this one returned, was
        returned too: that one replaced whatever was still under way, and holds
        the slot until it is seen to finish. A later control the agent says
        failed or was held replaced nothing; a result stored before
        ``result_kind`` was kept cannot say so, and counts as carried out.
        Never by age, and never a control
        with no result, whose handler may still be running.
        """
        usable = lambda e: e.get("uuid") and e.get("result_digest") and not e.get("result_conflict")
        closed = 0
        with self.s._transaction():
            rows = [self._row(r[0]) for r in self.db.execute(
                "SELECT action_id FROM ops_actions WHERE protection='potentially_active' AND "
                "transport='legacy_volatile' AND state='agent_reported' ORDER BY created_at,action_id").fetchall()]
            waiting = [(row, evidence) for row in rows if usable(evidence := json.loads(row["evidence_json"]))]
            if not waiting:
                return 0
            last = {}
            for action_id, action, encoded in self.db.execute(
                    "SELECT action_id,action,evidence_json FROM ops_actions WHERE created_at>=? AND "
                    "transport='legacy_volatile' AND state IN ('agent_reported','closed_unverified') "
                    "ORDER BY created_at,action_id", (waiting[0][0]["created_at"],)):
                evidence = json.loads(encoded)
                if usable(evidence) and not evidence.get("result_kind"):
                    # A VM start leaves a drain or a resume standing, so it replaces only another start.
                    for replaced in ("start_vm",) if action == "start_vm" else ("drain", "resume", "start_vm"):
                        key = (evidence.get("owner"), evidence["uuid"], replaced)
                        last[key] = max(last.get(key, (0, "")), (evidence.get("offered_at", 0), action_id))
            for row, evidence in waiting:
                offered, later = last.get((evidence.get("owner"), evidence["uuid"], row["action"]), (0, row["action_id"]))
                seen = observed.get(evidence["uuid"])
                if later != row["action_id"] and offered >= row["updated_at"]:
                    state, kind = "closed_unverified", "control_superseded"
                    finished = {"basis": "superseded", "by": later}
                elif (seen and seen["owner"] == evidence.get("owner")
                        and control_finished(row["action"], seen, row["updated_at"])):
                    state, kind = "agent_reported", "control_finished_observed"
                    finished = dict(seen, basis="observed_state")
                else:
                    continue
                self._transition(row, state, kind, now, detail={"finished": dict(finished, at=now)},
                                 protection="history_only", source_kind="collector")
                closed += 1
                if closed == limit:
                    break
        return closed

    def prune(self, now, pressure=False, protect_action=None, protect_event=None):
        """Bounded terminal/orphan retention. Potentially active history survives."""
        cutoff = now - self.s.limits.history_days * 86400
        delivery_guard = ("AND NOT EXISTS (SELECT 1 FROM delivery_receipts d WHERE d.action_id=a.action_id AND d.acknowledged=0) "
                          if self.s._get("delivery_schema_version", 0) else "")
        terminal = self.db.execute("SELECT action_id,target_json,evidence_json,verification_json,resolution_json "
            "FROM ops_actions a WHERE protection='history_only' AND (request_key IS NULL OR updated_at<? "
            "OR EXISTS (SELECT 1 FROM ops_events e WHERE e.action_id=a.action_id)) "
            + delivery_guard + "ORDER BY updated_at,action_id", (cutoff,)).fetchall()
        excess = max(0, len(terminal) - self.s.limits.closed_rows)
        selected = [r for i, r in enumerate(terminal) if r[0] != protect_action and
                    (pressure or i < excess or self._row(r[0])["updated_at"] < cutoff)][:self.s.limits.prune_batch]
        budget = self.s.limits.prune_batch
        for row in selected:
            events = self.db.execute("SELECT seq,payload_json FROM ops_events WHERE action_id=? LIMIT ?",
                                    (row[0], budget)).fetchall()
            self.s._delete_events(events)
            budget -= len(events)
            action = self._row(row[0])
            keep_key = action["request_key"] is not None and action["updated_at"] >= cutoff
            keep_pending = bool(json.loads(action["resolution_json"]).get("pending_events"))
            if not keep_key and not keep_pending and not self.db.execute("SELECT 1 FROM ops_events WHERE action_id=? LIMIT 1", (row[0],)).fetchone():
                self.db.execute("DELETE FROM ops_actions WHERE action_id=?", (row[0],))
                # The newest request any pruned action was placed at: the unified journal shows the audit log's
                # record of controls up to it that no retained action matches (cifleet/journal_view.py).
                self.s._set("actions_pruned_through", max(self.s._get("actions_pruned_through", 0) or 0,
                                                          action["created_at"]))
                self.s._deleted_history(sum(len(v.encode()) for v in row[1:]))
            if budget == 0:
                break
        orphan = self.db.execute("SELECT seq,payload_json FROM ops_events WHERE action_id IS NULL AND incident_id IS NULL "
            "AND (observed_at<? OR ?) AND seq!=? ORDER BY seq LIMIT ?", (cutoff, int(pressure), protect_event or -1, budget)).fetchall()
        self.s._delete_events(orphan)

    def flush_pending(self, now):
        """Publish deferred facts atomically, without issuing or replaying a control.

        Caller holds the operations transaction. Pending facts remain visible
        through the action summary and incomplete-journal count until published.
        """
        budget = self.s.limits.prune_batch
        for (action_id,) in self.db.execute("SELECT action_id FROM ops_actions WHERE resolution_json!='{}'").fetchall():
            row = self._row(action_id)
            resolution = json.loads(row["resolution_json"])
            pending = resolution.get("pending_events", [])
            while pending and budget and self.db.execute("SELECT COUNT(*) FROM ops_events").fetchone()[0] < self.s.limits.events:
                fact = pending[0]
                encoded = json_text(fact["payload"])
                inserted = self.db.execute("INSERT OR IGNORE INTO ops_events(event_id,incident_id,action_id,command_id,"
                    "kind,observed_at,source_kind,source_id,actor,payload_version,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (fact["event_id"], row["incident_id"], action_id, row["command_id"], fact["kind"], fact["observed_at"],
                     fact["source_kind"], fact["source_id"], fact.get("actor", row["actor"]), 1, encoded))
                event_bytes = len(encoded.encode()) if inserted.rowcount else 0
                pending.pop(0)
                if not pending:
                    resolution.pop("pending_events", None)
                updated = json_text(resolution)
                self.db.execute("UPDATE ops_actions SET resolution_json=? WHERE action_id=?", (updated, action_id))
                self._account(event_bytes + len(updated.encode()) - len(row["resolution_json"].encode()),
                              action_id, protect_event=inserted.lastrowid if inserted.rowcount else None)
                row["resolution_json"] = updated
                budget -= 1
            if not budget:
                break
