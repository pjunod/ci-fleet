"""Bounded metadata-only operations queries and reconciliation.

Every response/evidence decision uses one SQLite transaction. No Forgejo or
owner calls, queue mutation or read-side writes are permitted here.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from urllib.parse import parse_qs

from .operations import MAX_RECORD_BYTES, json_text
from .operations_store import SCHEMA_VERSION, OperationsSchemaError, check_schema
from . import why_class

PAGE_BYTES = 1024 * 1024
ID = re.compile(r"[0-9a-f]{32}")


class APIError(ValueError):
    def __init__(self, status, message, **metadata):
        super().__init__(message)
        self.status, self.body = status, {"error": message, **metadata}


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise APIError(400, "invalid operations ID")
    return value


def parameters(query, allowed):
    try:
        values = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=12)
    except ValueError as error:
        raise APIError(400, "invalid query") from error
    if set(values) - set(allowed) or any(len(v) != 1 for v in values.values()):
        raise APIError(400, "unknown or repeated query parameter")
    result = {k: v[0] for k, v in values.items()}
    for k, v in result.items():
        if len(v) > (2048 if k == "cursor" else 256):
            raise APIError(400, "query parameter is too long")
    if "limit" in result and not re.fullmatch(r"[1-9][0-9]{0,2}", result["limit"]):
        raise APIError(400, "limit must be 1–100")
    if int(result.get("limit", 25)) > 100:
        raise APIError(400, "limit must be 1–100")
    for k in ("incident_id", "action_id", "after"):
        if k in result:
            identifier(result[k])
    if "since" in result and not re.fullmatch(r"[0-9]{1,12}", result["since"]):
        raise APIError(400, "since must be a time in seconds")
    if "repo" in result and not re.fullmatch(r"[\w.-]+/[\w.-]+", result["repo"]):
        raise APIError(400, "repo must be owner/name")
    return result


def _rows(db, sql, args=()):
    c = db.execute(sql, args)
    names = [d[0] for d in c.description]
    return [dict(zip(names, r)) for r in c.fetchall()]


def decode(row, generation=None, now=None):
    row = dict(row)
    for key in list(row):
        if key.endswith("_json"):
            row[key[:-5]] = json.loads(row.pop(key))
    if "incident_id" in row and "lifecycle" in row and row["lifecycle"] == "open":
        if row["confirmed_generation"] != generation:
            row["evidence_quality"] = "unknown"
        elif now is not None and now - row["last_evaluated_at"] > 90:
            row["evidence_quality"] = "stale"
    if "incident_id" in row and "lifecycle" in row:
        # The why-waiting class the incident explains (cifleet/why_class.py), or None.
        row["why_class"] = why_class.incident(row.get("kind"))
    # Idempotency identifiers/hashes are internal, not presentation facts.
    row.pop("request_key", None)
    row.pop("request_hash", None)
    return row


def _source(value, now):
    value = dict(value)
    ttl = value.get("ttl", 90)
    at, received = value.get("succeeded_at"), value.get("received_at")
    time_known = type(at) is int and 0 <= now - at <= ttl
    received_known = type(received) is int and 0 <= now - received <= ttl
    # Reads can degrade persisted authority, never renew it after restart.
    value["communication_fresh"] = bool(value.get("communication_fresh") and received_known
                                         and value.get("status", "ok") == "ok")
    if value.get("quality") == "fresh" and (not time_known or value.get("status", "ok") != "ok"):
        value["quality"] = "stale" if type(at) is int and now > at + ttl else "unknown"
    return value


def _size(value):
    return len(json.dumps(value, ensure_ascii=True).encode())


class OperationsAPI:
    def __init__(self, storage):
        self.s, self.db = storage, storage.db

    def _boundary(self):
        if check_schema(self.db) != SCHEMA_VERSION:
            raise OperationsSchemaError("unsupported operations schema")
        low, high = self.db.execute("SELECT MIN(seq),MAX(seq) FROM ops_events").fetchone()
        pending = sum(len(json.loads(r[0]).get("pending_events", [])) for r in
                      self.db.execute("SELECT resolution_json FROM ops_actions WHERE resolution_json!='{}'"))
        return {"schema_version": SCHEMA_VERSION, "journal_watermark": high or 0,
                "oldest_available_seq": low,
                "oldest_available_at": (self.db.execute("SELECT observed_at FROM ops_events ORDER BY seq LIMIT 1").fetchone() or (None,))[0],
                "retention_generation": self.s._get("retention_generation"),
                "pending_journal_events": pending, "journal_complete": pending == 0,
                "retention_days": self.s.limits.history_days}

    def _aggregates(self, now):
        incidents = _rows(self.db, "SELECT kind,severity,evidence_quality,confirmed_generation,last_evaluated_at,"
                          "impact_json FROM ops_incidents WHERE lifecycle='open'")
        groups = {}
        jobs, prs = set(), set()
        unknown = False
        for row in incidents:
            quality = ("unknown" if row["confirmed_generation"] != self.s._get("collector_generation") else
                       "stale" if now - row["last_evaluated_at"] > 90 else row["evidence_quality"])
            key = (row["kind"], row["severity"], quality)
            groups[key] = groups.get(key, 0) + 1
            impact = json.loads(row["impact_json"])
            jobs.update(tuple(j) for j in impact.get("jobs", []))
            prs.update(tuple(j) for j in impact.get("prs", []))
            unknown |= bool(impact.get("truncated")) or not impact.get("total_known", False)
        return {"scope": "fleet", "incidents": [dict(kind=k[0], severity=k[1], quality=k[2], count=v) for k, v in sorted(groups.items())],
                "actions": _rows(self.db, "SELECT state,protection,COUNT(*) AS count FROM ops_actions GROUP BY state,protection"),
                "impact": {"ready_jobs": len(jobs), "prs": len(prs), "count_is_lower_bound": unknown}}

    def get(self, path, query, now):
        allowed = {"/api/operations": {"repo"}, "/api/incidents": {"limit", "after", "repo"},
                   "/api/journal": {"limit", "cursor", "incident_id", "action_id"},
                   "/api/actions": {"limit", "since"}}
        detail = re.fullmatch(r"/api/(incidents|actions)/([^/]+)", path)
        if path not in allowed and not detail:
            raise APIError(404, "not found")
        q = parameters(query, allowed.get(path, set()))
        if detail:
            identifier(detail[2])
        with self.s._transaction(write=False):
            boundary = self._boundary()
            gen = self.s._get("collector_generation")
            if path == "/api/operations":
                rows = _rows(self.db, "SELECT * FROM ops_incidents WHERE lifecycle='open' ORDER BY incident_id")
                if q.get("repo"):
                    rows = [r for r in rows if _scope_repo(json.loads(r["scope_json"]),q["repo"])]
                sources = {r[0]: _source(json.loads(r[1]), now) for r in self.db.execute(
                    "SELECT source_key,coverage_json FROM ops_source_state ORDER BY source_key")}
                size = self.s.payload_bytes()
                at = self.s._get("committed_at")
                result = dict(boundary, observation_id=self.s._get("observation_id"), committed_at=at,
                    collector_generation=gen, observation_stale=at is None or now - at > 90,
                    coverage=self.s._get("coverage", {"complete": False}), sources=sources, sources_total=len(sources),
                    sources_truncated=False, incidents=[decode(r, gen, now) for r in rows[:50]],
                    total=len(rows), truncated=len(rows) > 50, current_evidence_changes=True,
                    aggregates=self._aggregates(now), counts={"open_incidents": len(rows),
                    "retained_events": self.db.execute("SELECT COUNT(*) FROM ops_events").fetchone()[0],
                    "retained_actions": self.db.execute("SELECT COUNT(*) FROM ops_actions").fetchone()[0]},
                    storage={"available": True, "logical_bytes": size, "payload_limit": self.s.limits.payload_bytes,
                             "warning": size >= self.s.limits.payload_bytes * .75,
                             "reserve_bytes": self.s.limits.reserve_bytes})
                while _size(result) + 256 > PAGE_BYTES and result["incidents"]:
                    result["incidents"].pop(); result["truncated"] = True
                while _size(result) + 256 > PAGE_BYTES and sources:
                    sources.pop(next(reversed(sources))); result["sources_truncated"] = True
                return result
            if path == "/api/incidents":
                rows = _rows(self.db, "SELECT * FROM ops_incidents WHERE lifecycle='open' AND incident_id>? ORDER BY incident_id",
                             (q.get("after", ""),))
                if q.get("repo"):
                    rows = [r for r in rows if _scope_repo(json.loads(r["scope_json"]),q["repo"])]
                return self._page(boundary, rows, int(q.get("limit", 25)), gen, now, incidents=True)
            if path == "/api/actions":
                # The actions the journal holds, newest first: what a client lists as recent actions.
                limit = int(q.get("limit", 25))
                rows = _rows(self.db, "SELECT * FROM ops_actions WHERE created_at>=? ORDER BY created_at DESC,action_id "
                             "LIMIT ?", (int(q.get("since", 0)), limit + 1))
                result = dict(boundary, actions=[decode(r) for r in rows[:limit]], truncated=len(rows) > limit)
                while _size(result) + 256 > PAGE_BYTES and result["actions"]:
                    result["actions"].pop(); result["truncated"] = True
                return result
            if detail:
                table, key = ("ops_incidents", "incident_id") if detail[1] == "incidents" else ("ops_actions", "action_id")
                rows = _rows(self.db, f"SELECT * FROM {table} WHERE {key}=?", (detail[2],))
                if not rows:
                    raise APIError(404, "not found")
                result = dict(boundary, **{detail[1][:-1]: decode(rows[0], gen, now)})
                if detail[1] == "incidents":
                    actions = _rows(self.db, "SELECT * FROM ops_actions WHERE incident_id=? ORDER BY action_id LIMIT 26", (detail[2],))
                    result.update(actions=[decode(r) for r in actions[:25]], actions_truncated=len(actions) > 25,
                                  plans=[], journal_url="/api/journal?incident_id=" + detail[2])
                while _size(result) + 256 > PAGE_BYTES and result.get("actions"):
                    result["actions"].pop(); result["actions_truncated"] = True
                return result
            return self._journal(q, boundary)

    def unresolved(self, transports, limit=100):
        """Actions the journal still calls potentially active on these transports, newest first."""
        marks = ",".join("?" for _ in transports)
        with self.s._transaction(write=False):
            if check_schema(self.db) != SCHEMA_VERSION:
                raise OperationsSchemaError("unsupported operations schema")
            rows = _rows(self.db, "SELECT * FROM ops_actions WHERE protection='potentially_active' "
                         f"AND transport IN ({marks}) ORDER BY created_at DESC,action_id LIMIT ?",
                         (*transports, limit))
        return [decode(row) for row in rows]

    def guarded_actions(self, resource_ids, since, limit=25):
        """The guarded actions on these recovery resources created at or after ``since``, oldest first."""
        if not resource_ids:
            return []
        with self.s._transaction(write=False):
            if check_schema(self.db) != SCHEMA_VERSION:
                raise OperationsSchemaError("unsupported operations schema")
            rows = _rows(self.db, "SELECT * FROM ops_actions WHERE transport='guarded_v2' AND created_at>=? "
                         "ORDER BY created_at,action_id LIMIT 400", (since,))
        actions = (decode(row) for row in rows)
        return [action for action in actions if (action.get("target") or {}).get("resource_id") in resource_ids][:limit]

    def last_controls(self, targets, names=("drain", "resume"), limit=400):
        """Target -> the newest of these controls the journal holds for it, whatever its outcome."""
        marks = ",".join("?" for _ in names)
        with self.s._transaction(write=False):
            if check_schema(self.db) != SCHEMA_VERSION:
                raise OperationsSchemaError("unsupported operations schema")
            rows = _rows(self.db, f"SELECT * FROM ops_actions WHERE action IN ({marks}) "
                         "ORDER BY created_at DESC,rowid DESC LIMIT ?", (*names, limit))
        found = {}
        for row in rows:
            action = decode(row)
            target = (action.get("target") or {}).get("target")
            if target in targets and target not in found:
                found[target] = action
        return found

    def _page(self, boundary, rows, limit, gen, now, *, incidents=False, cursor_factory=None):
        name = "incidents" if incidents else "events"
        result = dict(boundary, **{name: []}, truncated=False)
        for r in rows[:limit]:
            result[name].append(decode(r, gen, now))
            if _size(result) + 4096 > PAGE_BYTES:
                result[name].pop(); break
        more = len(rows) > len(result[name])
        result["truncated"] = more
        last = result[name][-1] if result[name] else None
        result["next_after" if incidents else "next_cursor"] = (
            last["incident_id"] if incidents else cursor_factory(last["seq"])) if more and last else None
        if incidents:
            result["current_evidence_changes"] = True
        return result

    def _journal(self, q, boundary):
        filters = {k: q[k] for k in ("action_id", "incident_id") if k in q}
        max_seq, before = boundary["journal_watermark"], boundary["journal_watermark"] + 1
        if "cursor" in q:
            try:
                c = json.loads(base64.b64decode(q["cursor"].encode(), altchars=b"-_", validate=True))
                if set(c) != {"v", "max", "before", "generation", "filters"} or type(c["v"]) is not int or c["v"] != 1 or c["filters"] != filters:
                    raise ValueError()
                if any(type(c[k]) is not int or c[k] < 0 for k in ("max", "before", "generation")) or not 0 < c["before"] <= c["max"]:
                    raise ValueError()
                if c["generation"] != boundary["retention_generation"]:
                    raise APIError(410, "journal retention changed", **boundary)
                max_seq, before = c["max"], c["before"]
                if max_seq > boundary["journal_watermark"]:
                    raise ValueError()
            except (ValueError, TypeError, KeyError, UnicodeError) as error:
                if isinstance(error, APIError):
                    raise
                raise APIError(400, "invalid journal cursor or filters") from error
        sql = "SELECT * FROM ops_events WHERE seq<=? AND seq<?"
        args = [max_seq, before]
        for k, v in filters.items():
            sql += f" AND {k}=?"; args.append(v)
        sql += " ORDER BY seq DESC LIMIT ?"; args.append(int(q.get("limit", 25)) + 1)
        rows = _rows(self.db, sql, args)
        def cursor(seq):
            return base64.urlsafe_b64encode(json_text({"v": 1, "max": max_seq, "before": seq,
                "generation": boundary["retention_generation"], "filters": filters}).encode()).decode()
        result = self._page(boundary, rows, int(q.get("limit", 25)), None, None, cursor_factory=cursor)
        result["frozen_max_seq"] = max_seq
        return result


def _text(value, name, maximum=256, *, multiline=False):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > maximum or any(ord(c) < 32 and not (multiline and c in "\n\t") for c in value):
        raise APIError(409, "missing or invalid " + name)
    if re.search(r"(?i)(authorization\s*:|bearer\s+|(?:token|password|secret|api[-_]key)\s*[=:]|--(?:token|password|secret|api[-_]key)[=\s]|BEGIN .*PRIVATE KEY)", value):
        raise APIError(409, "remove credentials from " + name)
    return value


def reconcile(storage, action_id, actor, body, now):
    identifier(action_id)
    if not isinstance(body, dict) or set(body) - {"expected_version", "disposition", "reason", "evidence_refs", "operator_attestation"}:
        raise APIError(400, "invalid reconciliation body")
    if type(body.get("expected_version")) is not int or body["expected_version"] < 1:
        raise APIError(400, "expected_version must be a positive integer")
    if len(json.dumps(body, ensure_ascii=False).encode()) > 32768:
        raise APIError(413, "reconciliation body limit is 32 KiB")
    disposition = body.get("disposition")
    if disposition not in ("close_history_unverified", "record_observed_postcondition"):
        raise APIError(400, "invalid disposition")
    reason = _text(body.get("reason"), "reason", 300)
    refs = body.get("evidence_refs", [])
    if not isinstance(refs, list) or len(refs) > 16:
        raise APIError(400, "evidence_refs must be a bounded list")
    with storage._transaction():
        if check_schema(storage.db) != SCHEMA_VERSION:
            raise OperationsSchemaError("unsupported operations schema")
        j = storage.journal
        row = j._row(action_id)
        if row is None:
            raise APIError(404, "not found")
        if row["transport"] == "guarded_v2":
            raise APIError(409, "guarded actions require their dedicated reconciliation contract")
        if row["version"] != body["expected_version"]:
            raise APIError(409, "action version changed", current_version=row["version"])
        if row["state"] == "closed_unverified":
            raise APIError(409, "history is already closed")
        evidence = json.loads(row["evidence_json"])
        target = json.loads(row["target_json"])
        resolution = json.loads(row["resolution_json"])
        witness = None
        for ref in refs:
            if not isinstance(ref, dict):
                raise APIError(409, "invalid evidence reference")
            if set(ref) == {"source_key", "source_version"}:
                _text(ref["source_key"], "source key")
                _text(ref["source_version"], "source version", 128)
                found = storage.db.execute("SELECT coverage_json FROM ops_source_state WHERE source_key=?", (ref["source_key"],)).fetchone()
                source = _source(json.loads(found[0]), now) if found else {}
                if source.get("quality") != "fresh" or source.get("source_version") != ref["source_version"]:
                    raise APIError(409, "source reference is missing, stale or changed")
            elif set(ref) == {"incident_id", "version"}:
                identifier(ref["incident_id"])
                found = _rows(storage.db, "SELECT * FROM ops_incidents WHERE incident_id=?", (ref["incident_id"],))
                if not found or type(ref["version"]) is not int or found[0]["version"] != ref["version"]:
                    raise APIError(409, "incident reference is missing or changed")
                incident = found[0]
                candidate = json.loads(incident["evidence_json"]).get("postcondition", {})
                if (incident["lifecycle"] == "cleared" and incident["evidence_quality"] == "fresh"
                        and candidate.get("kind") == "eligible_pickup_observed"
                        and candidate.get("collector_generation") == storage._get("collector_generation")
                        and evidence.get("uuid") and candidate.get("runner_uuid") == evidence["uuid"]
                        and 0 <= now - candidate.get("observed_at", -1000) <= 300):
                    witness = candidate
            else:
                raise APIError(409, "unsupported evidence reference")
        if witness:
            supplied = {r["source_key"]: r["source_version"] for r in refs if "source_key" in r}
            if not witness.get("sources") or any(supplied.get(k) != v for k, v in witness["sources"].items()):
                raise APIError(409, "postcondition requires its retained current source references")
        if disposition == "record_observed_postcondition" and not witness:
            raise APIError(409, "fresh exact-resource pickup witness and current source references required")
        never_dispatched = (row["transport"] == "legacy_volatile" and row["command_id"] is None
                            and row["state"] in ("requested", "delivery_unknown")
                            and not any(k in evidence for k in ("queued_at", "offered_at", "owner")))
        attestation = body.get("operator_attestation")
        if attestation is not None:
            required = {"resource", "owner", "runner_uuid", "observed_at", "owning_tool", "checks", "execution_state",
                        "resource_state", "task_state", "no_pending_or_executing", "excerpt"}
            if not isinstance(attestation, dict) or set(attestation) != required:
                raise APIError(409, "incomplete operator attestation")
            effect_boundary = max(row["created_at"], row["updated_at"], evidence.get("queued_at", 0), evidence.get("offered_at", 0))
            if (attestation["resource"] != target["target"] or attestation["owner"] != (evidence.get("owner") if row["transport"] == "legacy_volatile" else "forge")
                    or attestation["runner_uuid"] != evidence.get("uuid")
                    or attestation["no_pending_or_executing"] is not True
                    or attestation["execution_state"] not in ("terminal", "quiescent")
                    or type(attestation["observed_at"]) is not int or not 0 <= now - attestation["observed_at"] <= 300
                    or attestation["observed_at"] < effect_boundary):
                raise APIError(409, "attestation identity, freshness or quiescence is insufficient")
            for k in ("resource", "owner", "owning_tool", "resource_state", "task_state"):
                _text(attestation[k], k)
            if not isinstance(attestation["checks"], list) or not 1 <= len(attestation["checks"]) <= 16:
                raise APIError(409, "read-only checks required")
            for check in attestation["checks"]:
                _text(check, "read-only check")
            _text(attestation["excerpt"], "sanitized excerpt", 8192, multiline=True)
        if row["protection"] == "potentially_active" and disposition == "close_history_unverified" and attestation is None and not never_dispatched:
            raise APIError(409, "owning-tool terminal/quiescent attestation required; live uncertainty cannot be dismissed")
        if disposition == "record_observed_postcondition":
            verification = json_text({"level": "independently_observed_pickup", "witness": witness,
                                      "execution_causation": "unverified", "qualification": "unverified"})
        else:
            verification = row["verification_json"]
        if (disposition == "record_observed_postcondition" and attestation is None
                and verification == row["verification_json"]):
            return {"schema_version": SCHEMA_VERSION, "action": decode(row), "idempotent": True}
        close = disposition == "close_history_unverified" or attestation is not None
        decision = {"actor": actor, "at": now, "reason": reason, "disposition": disposition, "evidence_refs": refs}
        decision["closure_basis"] = ("operator_attested_terminal" if attestation else
                                     "never_journaled_for_dispatch" if never_dispatched else
                                     "known_terminal_history" if close else "resource_observation_only")
        if attestation:
            decision["operator_attestation"] = attestation
        resolution["reconciliation"] = decision
        encoded = json_text(resolution)
        combined = sum(len(x.encode()) for x in (row["target_json"], row["evidence_json"], verification, encoded))
        if combined > MAX_RECORD_BYTES:
            raise APIError(409, "reconciliation record exceeds its byte bound")
        storage.db.execute("UPDATE ops_actions SET state=?,protection=?,version=version+1,updated_at=?,verification_json=?,resolution_json=? WHERE action_id=?",
            ("closed_unverified" if close else row["state"], "history_only" if close else row["protection"], now,
             verification, encoded, action_id))
        j._account(len(encoded.encode()) + len(verification.encode()) - len(row["resolution_json"].encode()) - len(row["verification_json"].encode()), action_id, admission=not close)
        updated = j._row(action_id)
        kind = "operator_attested_terminal" if attestation else "action_history_closed" if close else "postcondition_observed"
        j._event(kind, updated, now, source_kind="operator_attestation" if attestation else "operator",
                 source_id=actor, actor=actor, mandatory=close, payload={"disposition": disposition, "version": updated["version"],
                 "reason": reason, "evidence_refs": refs, "postcondition": witness, "closure_basis": decision["closure_basis"],
                 "decision_digest": hashlib.sha256(json_text(decision).encode()).hexdigest(),
                 "execution_recovery": "unverified", "evidence_location": "action.resolution.reconciliation"})
        return {"schema_version": SCHEMA_VERSION, "action": decode(j._row(action_id))}


def _scope_repo(scope,repo):
    return scope.get('repo')==repo or (isinstance(scope.get('repositories'),list) and repo in scope['repositories'])
