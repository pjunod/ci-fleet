"""Versioned operations persistence over Store's connection and lock.

All multi-table writes are one transaction. No network, collector lock, or
Store._x() call is allowed inside this module's transactions. The collector
provides dated detector batches; API reads and reconciliation share these
transaction and accounting boundaries.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import secrets

from .operations import IncidentObservation, MAX_JSON_BYTES, MAX_RECORD_BYTES, json_text, thaw

SCHEMA_VERSION = 1
JSON_COLUMNS = {
    "ops_incidents": ("scope_json", "resource_json", "evidence_json", "impact_json"),
    "ops_actions": ("target_json", "evidence_json", "verification_json", "resolution_json"),
    "ops_events": ("payload_json",),
    "ops_source_state": ("coverage_json",),
}
DDL = (
    "CREATE TABLE ops_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE ops_incidents (
      incident_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
      episode INTEGER NOT NULL, previous_incident_id TEXT,
      kind TEXT NOT NULL, scope_json TEXT NOT NULL, resource_json TEXT NOT NULL,
      lifecycle TEXT NOT NULL CHECK(lifecycle IN ('open','cleared','retired')),
      severity TEXT NOT NULL, evidence_quality TEXT NOT NULL, detector_version TEXT NOT NULL,
      confirmed_generation INTEGER NOT NULL,
      first_seen_at INTEGER NOT NULL, last_confirmed_at INTEGER, last_evaluated_at INTEGER NOT NULL,
      cleared_at INTEGER, clear_reason TEXT, version INTEGER NOT NULL,
      evidence_hash TEXT NOT NULL, evidence_json TEXT NOT NULL, impact_json TEXT NOT NULL)""",
    "CREATE UNIQUE INDEX ops_one_open ON ops_incidents(fingerprint) WHERE lifecycle='open'",
    """CREATE TABLE ops_actions (
      action_id TEXT PRIMARY KEY, incident_id TEXT, command_id TEXT UNIQUE,
      request_key TEXT UNIQUE, request_hash TEXT NOT NULL, actor TEXT NOT NULL,
      origin TEXT NOT NULL, action TEXT NOT NULL, target_json TEXT NOT NULL,
      transport TEXT NOT NULL, state TEXT NOT NULL, version INTEGER NOT NULL,
      protection TEXT NOT NULL CHECK(protection IN ('potentially_active','history_only')),
      created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, evidence_json TEXT NOT NULL,
      verification_json TEXT NOT NULL, resolution_json TEXT NOT NULL)""",
    """CREATE TABLE ops_events (
      seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
      incident_id TEXT, action_id TEXT, command_id TEXT, kind TEXT NOT NULL,
      observed_at INTEGER NOT NULL, source_at INTEGER, source_kind TEXT NOT NULL,
      source_id TEXT, actor TEXT, payload_version INTEGER NOT NULL, payload_json TEXT NOT NULL)""",
    "CREATE INDEX ops_events_incident ON ops_events(incident_id, seq)",
    "CREATE INDEX ops_events_action ON ops_events(action_id, seq)",
    """CREATE TABLE ops_source_state (
      source_key TEXT PRIMARY KEY, received_at INTEGER, source_version TEXT,
      quality TEXT NOT NULL, coverage_json TEXT NOT NULL)""",
)


class OperationsError(RuntimeError):
    pass


class OperationsSchemaError(OperationsError):
    pass


class StaleObservation(OperationsError):
    pass


class OperationsCapacityError(OperationsError):
    pass


class _HistoryPressure(OperationsCapacityError):
    """An observation may retry after bounded independent retention progress."""


@dataclass(frozen=True)
class Limits:
    open_incidents: int = 1000
    events: int = 100_000
    sources: int = 256
    payload_bytes: int = 128 * 1024 * 1024
    reserve_bytes: int = 16 * 1024 * 1024
    history_days: int = 90
    closed_rows: int = 10_000
    prune_batch: int = 500

    def __post_init__(self):
        if any(type(v) is not int or v < 1 for v in vars(self).values()):
            raise ValueError("operations bounds must be positive integers")
        if self.reserve_bytes >= self.payload_bytes:
            raise ValueError("operations reserve must be below the payload bound")


def check_schema(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'ops_*'")}
    if not tables:
        return 0
    if "ops_meta" not in tables:
        raise OperationsSchemaError("operations schema is incomplete")
    row = db.execute("SELECT value FROM ops_meta WHERE key='schema_version'").fetchone()
    try:
        version = json.loads(row[0]) if row else None
    except (ValueError, TypeError):
        version = None
    if type(version) is not int or version != SCHEMA_VERSION:
        raise OperationsSchemaError("unsupported operations schema version")
    if not set(JSON_COLUMNS) <= tables:
        raise OperationsSchemaError("operations schema is incomplete")
    return version


class OperationsStore:
    def __init__(self, db, lock, *, limits=None):
        self.db, self.lock, self.limits = db, lock, limits or Limits()
        from .operations_journal import ActionJournal
        self.journal = ActionJournal(self)
        with self._transaction():
            if check_schema(db) == 0:
                for sql in DDL:
                    db.execute(sql)
                for key, value in (("schema_version", SCHEMA_VERSION), ("logical_bytes", 0),
                                   ("collector_generation", 0), ("sequence", 0), ("retention_generation", 0)):
                    self._set(key, value)
            db.execute("CREATE INDEX IF NOT EXISTS ops_actions_state ON ops_actions(protection,updated_at)")
            # The unified journal (cifleet/journal_view.py) walks actions and events newest first.
            db.execute("CREATE INDEX IF NOT EXISTS ops_actions_created ON ops_actions(created_at,action_id)")
            db.execute("CREATE INDEX IF NOT EXISTS ops_events_time ON ops_events(observed_at,seq)")
            # Retention asks of every closed incident whether an action refers to it, inside the transaction that
            # every agent report waits for: without this it read all actions once per incident.
            db.execute("CREATE INDEX IF NOT EXISTS ops_actions_incident ON ops_actions(incident_id)")
            if self._get("logical_bytes") != self._measure():
                raise OperationsSchemaError("operations payload accounting mismatch")

    @contextmanager
    def _transaction(self, *, write=True):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield
                self.db.execute("COMMIT")
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise

    def _get(self, key, default=None):
        row = self.db.execute("SELECT value FROM ops_meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def _set(self, key, value):
        self.db.execute("INSERT INTO ops_meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, json.dumps(value, separators=(",", ":"))))

    def _measure(self):
        coverage = self.db.execute("SELECT value FROM ops_meta WHERE key='coverage'").fetchone()
        return (len(coverage[0].encode()) if coverage else 0) + sum(self.db.execute("SELECT COALESCE(SUM(" + "+".join(
            f"length(CAST({c} AS BLOB))" for c in columns) + f"),0) FROM {table}").fetchone()[0]
                   for table, columns in JSON_COLUMNS.items())

    def _set_coverage(self, value, *, critical=False):
        encoded = json_text(value)
        old = self.db.execute("SELECT value FROM ops_meta WHERE key='coverage'").fetchone()
        self.db.execute("INSERT INTO ops_meta VALUES ('coverage',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (encoded,))
        self._account(len(encoded.encode()) - (len(old[0].encode()) if old else 0), critical=critical)

    def payload_bytes(self):
        return self._get("logical_bytes") + self._get("delivery_bytes", 0) + self._get("capacity_bytes", 0)

    def action_reserve(self, active, *, guarded_extra=0):
        guarded = self.db.execute("SELECT COUNT(*) FROM ops_actions WHERE protection='potentially_active' AND transport='guarded_v2'").fetchone()[0]
        return active * 16 * 1024 + (guarded + guarded_extra) * 48 * 1024

    def _account(self, delta, *, new_incident=False, protect_incident=None, replacement_pending=False,
                 protect_event=None, critical=False):
        protected = self.db.execute("SELECT 1 FROM ops_actions WHERE protection='potentially_active' LIMIT 1").fetchone()
        use_reserve = new_incident or (not critical and protected and delta > 0)
        bound = self.limits.payload_bytes - (self.limits.reserve_bytes if use_reserve else 0)
        if self.payload_bytes() + delta > bound:
            self._prune_closed(protect_incident=protect_incident)
        if self.payload_bytes() + delta > bound:
            self._compact_observations(protect_incident, replacement_pending=replacement_pending,
                                       protect_event=protect_event)
        total = self._get("logical_bytes") + delta
        if total < 0 or total + self._get("delivery_bytes", 0) + self._get("capacity_bytes", 0) > bound:
            raise _HistoryPressure("operations payload limit reached")
        self._set("logical_bytes", total)

    def _deleted_history(self, payload_bytes):
        self._set("logical_bytes", self._get("logical_bytes") - payload_bytes)
        self._set("retention_generation", self._get("retention_generation") + 1)

    def _delete_events(self, rows):
        if not rows:
            return
        self.db.execute("DELETE FROM ops_events WHERE seq IN (" + ",".join("?" for _ in rows) + ")",
                        [row[0] for row in rows])
        self._deleted_history(sum(len(row[1].encode()) for row in rows))

    def _prune_closed(self, *, protect_incident=None, ids=None, max_incidents=None):
        # No command/action facts are pruned by this observation-only milestone.
        # A later action-retention implementation must preserve its own boundary.
        if ids is None:
            ids = [r[0] for r in self.db.execute(
                "SELECT incident_id FROM ops_incidents i WHERE lifecycle!='open' AND incident_id!=? "
                "AND NOT EXISTS (SELECT 1 FROM ops_actions a WHERE a.incident_id=i.incident_id) "
                "AND NOT EXISTS (SELECT 1 FROM ops_events e WHERE e.incident_id=i.incident_id "
                "AND (e.action_id IS NOT NULL OR e.command_id IS NOT NULL)) "
                "ORDER BY cleared_at,incident_id LIMIT ?", (protect_incident or "", min(self.limits.prune_batch, max_incidents or self.limits.prune_batch)))]
        event_budget = self.limits.prune_batch
        for incident_id in ids:
            row = self.db.execute("SELECT scope_json,resource_json,evidence_json,impact_json "
                                  "FROM ops_incidents WHERE incident_id=?", (incident_id,)).fetchone()
            if row is None:
                continue
            events = self.db.execute("SELECT seq,payload_json FROM ops_events WHERE incident_id=? LIMIT ?",
                                     (incident_id, event_budget)).fetchall()
            self._delete_events(events)
            event_budget -= len(events)
            if not self.db.execute("SELECT 1 FROM ops_events WHERE incident_id=? LIMIT 1", (incident_id,)).fetchone():
                self.db.execute("DELETE FROM ops_incidents WHERE incident_id=?", (incident_id,))
                self._deleted_history(sum(len(v.encode()) for v in row))
            if event_budget == 0:
                break

    def _compact_observations(self, incident_id=None, *, replacement_pending=False, protect_event=None):
        clauses = ["action_id IS NULL", "command_id IS NULL", "source_kind='observation'",
                   "NOT EXISTS (SELECT 1 FROM ops_actions a WHERE a.incident_id=e.incident_id)"]
        args = []
        if incident_id is not None:
            clauses.append("incident_id=?")
            args.append(incident_id)
        if protect_event is not None:
            clauses.append("seq!=?")
            args.append(protect_event)
        elif not replacement_pending:
            # Without a replacement in this transaction, keep the latest fact
            # for every episode whose old observation history we compact.
            clauses.append("seq<(SELECT MAX(x.seq) FROM ops_events x WHERE x.incident_id=e.incident_id)")
        rows = self.db.execute("SELECT seq,payload_json FROM ops_events e WHERE " + " AND ".join(clauses) +
                               " ORDER BY seq LIMIT ?", (*args, self.limits.prune_batch)).fetchall()
        self._delete_events(rows)

    def _event_room(self, incident_id):
        if self.db.execute("SELECT COUNT(*) FROM ops_events").fetchone()[0] < self.limits.events:
            return
        # First discard closed history under pressure, regardless of its age.
        self._prune_closed(protect_incident=incident_id)
        if self.db.execute("SELECT COUNT(*) FROM ops_events").fetchone()[0] < self.limits.events:
            return
        # Compact only this episode's superseded observation facts. Its summary
        # and the replacement fact commit atomically; action evidence is protected.
        self._compact_observations(incident_id, replacement_pending=True)
        if self.db.execute("SELECT COUNT(*) FROM ops_events").fetchone()[0] >= self.limits.events:
            raise _HistoryPressure("operations event limit reached")

    def begin_session(self, boot_id, now=0):
        if not isinstance(boot_id, str) or not 1 <= len(boot_id) <= 128:
            raise ValueError("invalid collector boot identity")
        with self._transaction():
            generation = self._get("collector_generation", 0) + 1
            self._set("collector_generation", generation)
            self._set("collector_boot_id", boot_id)
            self._set("sequence", 0)
            self._set("observation_id", None)
            self._set("committed_at", None)
            self._set_coverage({"complete": False, "reason": "collector_restart"}, critical=True)
            # Preserve prior receive/confirmation times, but not prior authority.
            for key, payload in self.db.execute("SELECT source_key,coverage_json FROM ops_source_state").fetchall():
                old = json.loads(payload)
                old.update(quality="unknown", status="unknown", ordering="unknown", communication_fresh=False)
                encoded = json_text(old)
                self.db.execute("UPDATE ops_source_state SET quality='unknown',coverage_json=? WHERE source_key=?",
                                (encoded, key))
                self._account(len(encoded.encode()) - len(payload.encode()), critical=True)
            self.journal.restart(now)
            return generation

    def detector_state(self):
        with self._transaction(write=False):
            c = self.db.execute("SELECT * FROM ops_incidents WHERE lifecycle='open' ORDER BY incident_id")
            names = [d[0] for d in c.description]
            rows = [dict(zip(names, r)) for r in c.fetchall()]
            for row in rows:
                row["scope"] = json.loads(row["scope_json"])
                row["resource"] = json.loads(row["resource_json"])
            return rows

    def reconcile(self, envelope, observations=()):
        observations = tuple(observations)
        if len(observations) > self.limits.open_incidents:
            raise OperationsCapacityError("too many incident observations")
        if any(not isinstance(o, IncidentObservation) for o in observations):
            raise ValueError("expected incident observations")
        if len({o.fingerprint for o in observations}) != len(observations):
            raise ValueError("duplicate incident subject in observation")
        try:
            self._reconcile(envelope, observations)
        except _HistoryPressure:
            # The failed observation rolled back completely. Keep one bounded
            # retention step durable instead of rolling that progress back on
            # every retry. Never perform this cleanup for an obsolete session.
            with self._transaction():
                self._check_envelope(envelope)
                self._prune_closed()
            raise

    def _check_envelope(self, envelope):
        if (envelope.collector_generation != self._get("collector_generation")
                or envelope.collector_boot_id != self._get("collector_boot_id")
                or envelope.sequence <= self._get("sequence", 0)):
            raise StaleObservation("observation is from an old session or sequence")
        if envelope.received_at < (self._get("committed_at") or 0):
            raise StaleObservation("observation clock moved backwards")

    def _reconcile(self, envelope, observations):
        with self._transaction():
            self._check_envelope(envelope)
            retired = envelope.coverage.get("retired_sources", ())
            if len(retired) > self.limits.sources:
                raise ValueError("too many retired sources")
            retired_agents = {f"agent:{agent}" for agent in envelope.coverage.get("retired_agents", ())}
            for key in retired:
                if (not isinstance(key, str) or key in envelope.source_versions
                        or not (key.startswith("forge:jobs:") or key in retired_agents)):
                    raise ValueError("invalid source retirement")
                row = self.db.execute("SELECT coverage_json FROM ops_source_state WHERE source_key=?", (key,)).fetchone()
                if row:
                    self.db.execute("DELETE FROM ops_source_state WHERE source_key=?", (key,))
                    self._account(-len(row[0].encode()))
            for key, source in envelope.source_versions.items():
                if not isinstance(key, str) or not 1 <= len(key) <= 256:
                    raise ValueError("invalid operations source key")
                if source.get("quality") not in ("fresh", "stale", "unknown"):
                    raise ValueError("invalid source quality")
                encoded = json_text(source)
                old = self.db.execute("SELECT coverage_json FROM ops_source_state WHERE source_key=?", (key,)).fetchone()
                self.db.execute("INSERT INTO ops_source_state VALUES (?,?,?,?,?) ON CONFLICT(source_key) DO UPDATE SET "
                                "received_at=excluded.received_at,source_version=excluded.source_version,"
                                "quality=excluded.quality,coverage_json=excluded.coverage_json",
                                (key, source.get("received_at"), str(source.get("source_version", "")),
                                 source["quality"], encoded))
                self._account(len(encoded.encode()) - (len(old[0].encode()) if old else 0))
            if self.db.execute("SELECT COUNT(*) FROM ops_source_state").fetchone()[0] > self.limits.sources:
                raise OperationsCapacityError("operations source limit reached")
            for observation in observations:
                self._incident(envelope, observation)
            closed = self.db.execute("SELECT COUNT(*) FROM ops_incidents WHERE lifecycle!='open'").fetchone()[0]
            if closed > self.limits.closed_rows:
                self._prune_closed(max_incidents=closed - self.limits.closed_rows)
                if self.db.execute("SELECT COUNT(*) FROM ops_incidents WHERE lifecycle!='open'").fetchone()[0] > self.limits.closed_rows:
                    raise _HistoryPressure("closed history limit reached")
            self._set("sequence", envelope.sequence)
            self._set("observation_id", envelope.observation_id)
            self._set("committed_at", envelope.received_at)
            self._set_coverage(envelope.coverage)

    def _incident(self, envelope, o):
        cursor = self.db.execute("SELECT * FROM ops_incidents WHERE fingerprint=? AND lifecycle='open'", (o.fingerprint,))
        row = cursor.fetchone()
        old = dict(zip((d[0] for d in cursor.description), row)) if row else None
        confirmed = o.condition == "present" and o.quality == "fresh"
        if old is None and not confirmed:
            return
        now = envelope.received_at
        lifecycle = ("retired" if o.condition == "retired" else "cleared"
                     if o.condition == "absent" and o.quality == "fresh" else "open")
        record = {
            "kind": o.kind, "scope_json": o._encoded["scope"], "resource_json": o._encoded["resource"],
            "lifecycle": lifecycle, "severity": o.severity, "evidence_quality": o.quality,
            "detector_version": o.detector_version, "last_evaluated_at": now,
            "confirmed_generation": envelope.collector_generation if confirmed else old["confirmed_generation"],
            "cleared_at": now if lifecycle != "open" else None,
            "clear_reason": o.clear_reason if lifecycle != "open" else None,
            "evidence_json": o._encoded["evidence"], "impact_json": o._encoded["impact"],
        }
        if old and o.quality != "fresh":
            for key in ("scope_json", "resource_json", "severity", "detector_version", "evidence_json", "impact_json"):
                record[key] = old[key]
        material = {k: v for k, v in record.items() if k not in ("last_evaluated_at", "cleared_at")}
        digest = hashlib.sha256(json_text(material, MAX_RECORD_BYTES).encode()).hexdigest()
        if old:
            record.update(incident_id=old["incident_id"], fingerprint=o.fingerprint,
                          episode=old["episode"], previous_incident_id=old["previous_incident_id"],
                          first_seen_at=old["first_seen_at"],
                          last_confirmed_at=now if confirmed else old["last_confirmed_at"],
                          evidence_hash=digest, version=old["version"] + int(digest != old["evidence_hash"]))
        else:
            if self.db.execute("SELECT COUNT(*) FROM ops_incidents WHERE lifecycle='open'").fetchone()[0] >= self.limits.open_incidents:
                raise OperationsCapacityError("open incident limit reached")
            prior = self.db.execute("SELECT incident_id,episode FROM ops_incidents WHERE fingerprint=? "
                                    "ORDER BY episode DESC LIMIT 1", (o.fingerprint,)).fetchone()
            record.update(incident_id=secrets.token_hex(16), fingerprint=o.fingerprint,
                          episode=prior[1] + 1 if prior else 1, previous_incident_id=prior[0] if prior else None,
                          first_seen_at=now, last_confirmed_at=now, evidence_hash=digest, version=1)
        if old and digest == old["evidence_hash"]:
            self.db.execute("UPDATE ops_incidents SET last_evaluated_at=?,last_confirmed_at=? WHERE incident_id=?",
                            (now, record["last_confirmed_at"], old["incident_id"]))
            return
        payload_size = sum(len(record[c].encode()) for c in JSON_COLUMNS["ops_incidents"])
        if payload_size > MAX_RECORD_BYTES:
            raise ValueError("incident record exceeds its byte limit")
        old_size = sum(len(old[c].encode()) for c in JSON_COLUMNS["ops_incidents"]) if old else 0
        columns = tuple(record)
        self.db.execute("INSERT INTO ops_incidents (" + ",".join(columns) + ") VALUES (" +
                        ",".join("?" for _ in columns) + ") ON CONFLICT(incident_id) DO UPDATE SET " +
                        ",".join(f"{c}=excluded.{c}" for c in columns if c != "incident_id"), tuple(record.values()))
        self._account(payload_size - old_size, new_incident=not old, protect_incident=record["incident_id"],
                      replacement_pending=not old or digest != old["evidence_hash"])
        if not old or digest != old["evidence_hash"]:
            kind = ("incident_opened" if not old else "incident_" + lifecycle if lifecycle != "open"
                    else "evidence_changed")
            payload = {"version": record["version"], "evidence_hash": digest, "evidence": json.loads(record["evidence_json"]),
                       "impact": json.loads(record["impact_json"]), "quality": o.quality, "clear_reason": record["clear_reason"]}
            self._event(record["incident_id"], kind, envelope, payload, new_incident=not old)

    def _event(self, incident_id, kind, envelope, payload, *, new_incident):
        self._event_room(incident_id)
        encoded = json_text(payload)
        inserted = self.db.execute("INSERT INTO ops_events(event_id,incident_id,kind,observed_at,source_kind,source_id,"
                        "payload_version,payload_json) VALUES (?,?,?,?,?,?,?,?)",
                        (secrets.token_hex(16), incident_id, kind, envelope.received_at, "observation",
                         envelope.observation_id, 1, encoded))
        self._account(len(encoded.encode()), new_incident=new_incident, protect_incident=incident_id,
                      protect_event=inserted.lastrowid)

    def view(self, limit=50):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("operations limit must be between 1 and 100")
        with self._transaction(write=False):
            sources = {r[0]: json.loads(r[1]) for r in self.db.execute("SELECT source_key,coverage_json FROM ops_source_state")}
            cursor = self.db.execute("SELECT * FROM ops_incidents ORDER BY first_seen_at DESC,incident_id LIMIT ?", (limit,))
            names = [d[0] for d in cursor.description]
            incidents = [dict(zip(names, row)) for row in cursor.fetchall()]
            generation = self._get("collector_generation")
            for incident in incidents:
                if incident["confirmed_generation"] != generation:
                    incident["evidence_quality"] = "unknown"
            events = [{"seq": r[0], "incident_id": r[1], "kind": r[2], "payload": json.loads(r[3])}
                      for r in self.db.execute("SELECT seq,incident_id,kind,payload_json FROM ops_events ORDER BY seq DESC LIMIT ?", (limit,))]
            return {"schema_version": SCHEMA_VERSION, "collector_generation": self._get("collector_generation"),
                    "collector_boot_id": self._get("collector_boot_id"), "sequence": self._get("sequence", 0),
                    "observation_id": self._get("observation_id"), "committed_at": self._get("committed_at"),
                    "coverage": self._get("coverage", {"complete": False}), "sources": sources,
                    "logical_bytes": self._get("logical_bytes"), "retention_generation": self._get("retention_generation"),
                    "incidents": incidents, "events": events,
                    "pending_journal_events": sum(len(json.loads(r[0]).get("pending_events", [])) for r in
                        self.db.execute("SELECT resolution_json FROM ops_actions WHERE resolution_json!='{}'")),
                    "counts": {"incidents": self.db.execute("SELECT COUNT(*) FROM ops_incidents").fetchone()[0],
                               "events": self.db.execute("SELECT COUNT(*) FROM ops_events").fetchone()[0]}}

    def maintain(self, now):
        """Age/count pruning with the same protected-evidence boundary as pressure."""
        with self._transaction():
            self.journal.prune(now)
            self.journal.flush_pending(now)
            eligible = [r[0] for r in self.db.execute(
                "SELECT incident_id FROM ops_incidents i WHERE lifecycle!='open' "
                "AND NOT EXISTS (SELECT 1 FROM ops_actions a WHERE a.incident_id=i.incident_id) "
                "AND NOT EXISTS (SELECT 1 FROM ops_events e WHERE e.incident_id=i.incident_id "
                "AND (e.action_id IS NOT NULL OR e.command_id IS NOT NULL)) "
                "ORDER BY cleared_at DESC,incident_id")]
            old = {r[0] for r in self.db.execute("SELECT incident_id FROM ops_incidents WHERE lifecycle!='open' "
                      "AND cleared_at<?", (now - self.limits.history_days * 86400,))}
            ids = [i for index, i in enumerate(eligible) if index >= self.limits.closed_rows or i in old]
            self._prune_closed(ids=ids[:self.limits.prune_batch])
