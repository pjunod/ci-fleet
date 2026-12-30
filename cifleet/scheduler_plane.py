"""Bounded, durable operations and evidence exchange for the Firecracker controller."""

from contextlib import closing
from hashlib import sha256
from http.client import HTTPException
import json
import re
import sqlite3
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .firecracker_registry import MAX_WORKERS

HOST_ACTIONS = {"enable", "disable", "drain", "resume", "enroll", "remove"}
JOB_ACTIONS = {"prefer", "clear"}
REQUEST_LIMIT = 64
REASON_LIMIT = 160  # characters of an operation result the collector accepts
MAX_BODY = 65536
NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
HOST_FIELDS = {"name", "enabled", "drain", "health", "available", "valid_until", "enrolled"}
ATTEMPT_FIELDS = {"repo", "repo_id", "job_id", "run_id", "attempt"}
CONTENT_DECISIONS = ("content_changed", "content_stale")
# Statuses of placements that run in their own executor unit.
EXECUTOR_DECISIONS = ("launched", "already_launched", "launch_failed", "executor_error")
CONTENT_KIND = "scheduler_content_untrusted"
SNAPSHOT_FRESH_SECONDS = 180
QUEUE_STATUS_LIMIT = 16
QUEUE_COVERAGE_LIMIT = 16
QUEUE_PENDING_SECONDS = 60
COVERAGE_FIELDS = ("repo", "repo_id", "workflow", "job_name", "label")
QUEUE_STATUS_REFRESH_SECONDS = 30
QUEUE_STATUS_FRESH_SECONDS = 90
QUEUE_WAIT_STATES = {"waiting", "no_capacity", "yielded"}
ATTEMPT_ORDER = ("repo", "repo_id", "run_id", "job_id", "attempt")
DIGEST = re.compile(r"[0-9a-f]{64}")
LAUNCH_DECISIONS = ("reserving", "launched", "already_launched")
# vm_placement.MAX_CATALOG_MISSES and vm_placement._miss give these.
CATALOG_MISS_LIMIT = 16
CATALOG_MISS_FIELDS = ATTEMPT_FIELDS | {"workflow", "job_name", "label", "reason"}
# A collector that accepts ``catalog_miss_sizes`` also takes ``kind`` on each miss
# and, for an oversized job, what it needs and the class maximum.
CATALOG_MISS_KINDS = ("unsized", "oversize")
SIZE_FIELDS = ("vcpus", "memory_mib", "disk_bytes")
# Published label classes (``label_classes``): drift compares them with the roster.
LABEL_CLASS_LIMIT = 64
LABEL_CLASS_FIELDS = {"repo", "label", "max"}
# A class policy's runner label, as vm_placement.PlacementPolicy accepts it.
CLASS_LABEL = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
# Placement tiers and whether each is open (``tiers``), as tiers.judge gives them.
TIER_LIMIT = 8
TIER_WORKER_LIMIT = 32
TIER_FIELDS = {"name", "workers", "open", "open_when", "waiting", "oldest_wait_seconds", "reason"}
TIER_SIGNALS = {"waiting", "oldest_wait_seconds"}


class SchedulerConflict(ValueError):
    pass


def attempt_key(value):
    if (not isinstance(value, dict) or set(value) != ATTEMPT_FIELDS
            or not isinstance(value["repo"], str) or not REPO.fullmatch(value["repo"])
            or any(type(value[key]) is not int or not 1 <= value[key] < 2**63
                   for key in ATTEMPT_FIELDS - {"repo"})):
        raise ValueError("an exact repository, run, job and attempt is required")
    return json.dumps(value, sort_keys=True)


def _launch_attempt(snapshot):
    decision = snapshot.get("decision")
    if decision and decision["host"] and decision["status"] in LAUNCH_DECISIONS:
        return tuple(decision[key] for key in ATTEMPT_ORDER)


def validate_command(command):
    if not isinstance(command, dict):
        raise ValueError("command must be an object")
    action = command.get("action")
    if not isinstance(action, str) or action not in HOST_ACTIONS | JOB_ACTIONS:
        raise ValueError("unknown scheduler operation")
    fields = {"id", "action", "generation"}
    if action != "clear":
        fields.add("host")
    if action in JOB_ACTIONS:
        fields.add("attempt")
    if (set(command) != fields or not isinstance(command["id"], str)
            or not REQUEST_ID.fullmatch(command["id"]) or type(command["generation"]) is not int
            or not 0 <= command["generation"] < 2**63):
        raise ValueError("invalid operation identity or generation")
    if "host" in fields and (not isinstance(command["host"], str) or not NAME.fullmatch(command["host"])):
        raise ValueError("invalid host name")
    if "attempt" in fields:
        attempt_key(command["attempt"])
    return command


def validate_catalog_misses(misses):
    """Jobs the controller left waiting because the catalog cannot size them or hold their container."""
    if not isinstance(misses, list) or len(misses) > CATALOG_MISS_LIMIT:
        raise ValueError("invalid catalog misses")
    for miss in misses:
        if isinstance(miss, dict) and "kind" in miss:
            sizes = {"needed", "maximum"} if miss["kind"] == "oversize" else set()
            if (miss["kind"] not in CATALOG_MISS_KINDS or set(miss) != CATALOG_MISS_FIELDS | {"kind"} | sizes
                    or any(not _size(miss[key]) for key in sizes)):
                raise ValueError("invalid catalog miss")
            miss = {key: miss[key] for key in CATALOG_MISS_FIELDS}
        if (not isinstance(miss, dict) or set(miss) != CATALOG_MISS_FIELDS
                or not isinstance(miss["label"], str) or not CLASS_LABEL.fullmatch(miss["label"])
                or any(not isinstance(miss[key], str) or len(miss[key]) > limit
                       for key, limit in (("workflow", 128), ("job_name", 256), ("reason", 300)))):
            raise ValueError("invalid catalog miss")
        attempt_key({key: miss[key] for key in ATTEMPT_FIELDS})


def _size(value) -> bool:
    return (isinstance(value, dict) and set(value) == set(SIZE_FIELDS)
            and all(type(value[key]) is int and 0 < value[key] < 2**53 for key in SIZE_FIELDS))


def validate_label_classes(classes):
    """The label classes a controller serves: repository, label and ``max_profile``."""
    if not isinstance(classes, list) or len(classes) > LABEL_CLASS_LIMIT:
        raise ValueError("invalid label classes")
    for item in classes:
        if (not isinstance(item, dict) or set(item) != LABEL_CLASS_FIELDS
                or not isinstance(item["repo"], str) or not REPO.fullmatch(item["repo"])
                or not isinstance(item["label"], str) or not CLASS_LABEL.fullmatch(item["label"])
                or not _size(item["max"])):
            raise ValueError("invalid label class")


def validate_tiers(tiers):
    """The controller's placement tiers: which are open, and the queue each was judged on."""
    if not isinstance(tiers, list) or not 1 <= len(tiers) <= TIER_LIMIT:
        raise ValueError("invalid placement tiers")
    for tier in tiers:
        if (not isinstance(tier, dict) or set(tier) != TIER_FIELDS
                or not isinstance(tier["name"], str) or not NAME.fullmatch(tier["name"])
                or not isinstance(tier["workers"], list) or not 1 <= len(tier["workers"]) <= TIER_WORKER_LIMIT
                or any(not isinstance(worker, str) or not NAME.fullmatch(worker) for worker in tier["workers"])
                or type(tier["open"]) is not bool
                or not isinstance(tier["reason"], str) or len(tier["reason"]) > REASON_LIMIT
                or any(type(tier[key]) is not int or not 0 <= tier[key] < 2**53
                       for key in ("waiting", "oldest_wait_seconds"))):
            raise ValueError("invalid placement tier")
        gate = tier["open_when"]
        if gate is not None and (not isinstance(gate, dict) or not gate or set(gate) - TIER_SIGNALS
                                 or any(type(value) is not int or not 0 < value < 2**53 for value in gate.values())):
            raise ValueError("invalid placement tier")


def validate_snapshot(view):
    base = {"generation", "hosts", "mode", "lease", "decision", "preference", "manual_outcome"}
    if not isinstance(view, dict) or not base <= set(view) <= base | {"trust", "claims_charged", "queue_status",
                                                                      "catalog_misses", "label_classes", "tiers"}:
        raise ValueError("invalid scheduler snapshot")
    if "tiers" in view:
        validate_tiers(view["tiers"])
    if "label_classes" in view:
        validate_label_classes(view["label_classes"])
    if "catalog_misses" in view:
        validate_catalog_misses(view["catalog_misses"])
    if "claims_charged" in view and (
            not isinstance(view["claims_charged"], list) or len(view["claims_charged"]) > CLAIM_LIMIT
            or any(not isinstance(item, str) or not CLAIM_ID.fullmatch(item) for item in view["claims_charged"])):
        raise ValueError("invalid claims acknowledgement")
    if "queue_status" in view:
        observation = view["queue_status"]
        if (not isinstance(observation, dict) or not {"observed_at", "attempts"} <= set(observation) <= {"observed_at", "attempts", "coverage"}
                or type(observation["observed_at"]) is not int or not 0 < observation["observed_at"] < 2**63
                or not isinstance(observation["attempts"], list) or len(observation["attempts"]) > QUEUE_STATUS_LIMIT):
            raise ValueError("invalid scheduler queue evidence")
        coverage = observation.get("coverage", [])
        if not isinstance(coverage, list) or len(coverage) > QUEUE_COVERAGE_LIMIT:
            raise ValueError("invalid scheduler queue coverage")
        covered = set()
        for scope in coverage:
            if (not isinstance(scope, dict) or set(scope) != set(COVERAGE_FIELDS) | {"scanned_at"}
                    or not isinstance(scope["repo"], str) or not REPO.fullmatch(scope["repo"])
                    or type(scope["repo_id"]) is not int or not 0 < scope["repo_id"] < 2**63
                    or type(scope["scanned_at"]) is not int
                    or not observation["observed_at"] <= scope["scanned_at"] < 2**63
                    or any(not isinstance(scope[key], str) or not 1 <= len(scope[key]) <= 128
                           for key in ("workflow", "job_name", "label"))):
                raise ValueError("invalid scheduler queue coverage scope")
            key = tuple(scope[field] for field in COVERAGE_FIELDS)
            if key in covered:
                raise ValueError("duplicate scheduler queue coverage scope")
            covered.add(key)
        seen = set()
        for row in observation["attempts"]:
            if (not isinstance(row, dict) or set(row) != ATTEMPT_FIELDS | {"state"}
                    or not isinstance(row["state"], str) or row["state"] not in QUEUE_WAIT_STATES):
                raise ValueError("invalid scheduler queue observation")
            key = attempt_key({field: row[field] for field in ATTEMPT_FIELDS})
            if key in seen:
                raise ValueError("duplicate scheduler queue observation")
            seen.add(key)
    if "trust" in view:
        trust = view["trust"]
        if (not isinstance(trust, dict) or set(trust) != {"version", "hash", "content"}
                or not isinstance(trust["version"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", trust["version"])
                or not isinstance(trust["hash"], str) or not DIGEST.fullmatch(trust["hash"])
                or not isinstance(trust["content"], dict) or not 1 <= len(trust["content"]) <= 16
                or any(not isinstance(path, str) or not 1 <= len(path) <= 256
                       or not isinstance(digest, str) or not DIGEST.fullmatch(digest)
                       for path, digest in trust["content"].items())):
            raise ValueError("invalid trusted content report")
    if (type(view["generation"]) is not int or not 0 <= view["generation"] < 2**63
            or view["mode"] not in ("enabled", "disabled") or not isinstance(view["hosts"], list)
            or len(view["hosts"]) > MAX_WORKERS):
        raise ValueError("invalid scheduler inventory")
    for host in view["hosts"]:
        if (not isinstance(host, dict) or set(host) - {"reserved", "cordon"} != HOST_FIELDS
                or not isinstance(host["name"], str)
                or not NAME.fullmatch(host["name"]) or type(host["enabled"]) is not bool
                or type(host["enrolled"]) is not bool
                or host["drain"] not in ("none", "draining", "drained")
                or host["health"] not in ("reachable", "unavailable", "unverified", "busy")
                or type(host["valid_until"]) is not int or not 0 <= host["valid_until"] < 2**63):
            raise ValueError("invalid host observation")
        if host.get("cordon") is not None and (
                not isinstance(host["cordon"], dict) or set(host["cordon"]) != {"since", "reason"}
                or type(host["cordon"]["since"]) is not int or not 0 <= host["cordon"]["since"] < 2**63
                or not isinstance(host["cordon"]["reason"], str) or not 1 <= len(host["cordon"]["reason"]) <= 160):
            raise ValueError("invalid host cordon")
        for field in ("available", "reserved"):
            if host.get(field) is not None:
                if not isinstance(host[field], dict) or set(host[field]) != {"vcpus", "memory_mib", "disk_bytes"}:
                    raise ValueError("invalid capacity vector")
                if any(type(quantity) is not int or not 0 <= quantity < 2**63
                       for quantity in host[field].values()):
                    raise ValueError("invalid capacity quantity")
        if "reserved" in host and host["reserved"] is None:
            raise ValueError("invalid capacity vector")
    if len({host["name"] for host in view["hosts"]}) != len(view["hosts"]):
        raise ValueError("duplicate scheduler host")
    extras = {"lease": {"phase"}, "decision": {"status"}, "preference": {"request_id"},
              "manual_outcome": {"request_id", "status"}}
    for field, additional in extras.items():
        entry = view[field]
        if entry is None:
            continue
        content = field == "decision" and isinstance(entry, dict) and entry.get("status") in CONTENT_DECISIONS
        if not isinstance(entry, dict) or set(entry) != ATTEMPT_FIELDS | {"host"} | additional | (
                {"paths"} if content else set()):
            raise ValueError("invalid scheduler attempt evidence")
        if content and (entry["host"] is not None or not isinstance(entry["paths"], list)
                        or not 1 <= len(entry["paths"]) <= 16
                        or any(not isinstance(path, str) or not 1 <= len(path) <= 300 for path in entry["paths"])):
            raise ValueError("invalid content refusal evidence")
        attempt_key({key: entry[key] for key in ATTEMPT_FIELDS})
        if entry["host"] is not None and (not isinstance(entry["host"], str) or not NAME.fullmatch(entry["host"])):
            raise ValueError("invalid evidence host")
        if "request_id" in additional and (not isinstance(entry["request_id"], str)
                                             or not REQUEST_ID.fullmatch(entry["request_id"])):
            raise ValueError("invalid preference request identity")
        if field == "lease" and entry["phase"] not in ("reserved", "reclaiming"):
            raise ValueError("invalid lease phase")
        decisions = ("no_capacity", "would_dispatch", "completed", "reserving",
                     "preferred_unavailable", "preferred_ineligible", *CONTENT_DECISIONS, *EXECUTOR_DECISIONS)
        if field == "decision" and entry["status"] not in decisions:
            raise ValueError("invalid decision")
        if field == "manual_outcome" and entry["status"] not in (
            "completed", "preferred_unavailable", "preferred_ineligible", "preference_cleared"
        ):
            raise ValueError("invalid host request outcome")
    return view


def validate_cordons(cordons):
    """The workers the collector found silent past its threshold: ``[{worker, since, reason}]``."""
    if not isinstance(cordons, list) or len(cordons) > MAX_WORKERS:
        raise ValueError("invalid agent cordons")
    for cordon in cordons:
        if (not isinstance(cordon, dict) or set(cordon) != {"worker", "since", "reason"}
                or not isinstance(cordon["worker"], str) or not NAME.fullmatch(cordon["worker"])
                or type(cordon["since"]) is not int or not 0 <= cordon["since"] < 2**63
                or not isinstance(cordon["reason"], str) or not 1 <= len(cordon["reason"]) <= 160):
            raise ValueError("invalid agent cordon")
    if len({cordon["worker"] for cordon in cordons}) != len(cordons):
        raise ValueError("duplicate agent cordon")
    return cordons


CLAIM_LIMIT = MAX_WORKERS * 64  # every worker charged for every active hold (64)
CLAIM_ID = re.compile(r"[0-9a-f]{32}")


def validate_claim_charges(charges):
    """The collector's host claims each worker's offer is charged for: ``[{worker, claim, vcpus, memory_mib}]``."""
    if not isinstance(charges, list) or len(charges) > CLAIM_LIMIT:
        raise ValueError("invalid claim charges")
    for charge in charges:
        if (not isinstance(charge, dict) or set(charge) != {"worker", "claim", "vcpus", "memory_mib"}
                or not isinstance(charge["worker"], str) or not NAME.fullmatch(charge["worker"])
                or not isinstance(charge["claim"], str) or not CLAIM_ID.fullmatch(charge["claim"])
                or any(type(charge[key]) is not int or not 0 <= charge[key] < 2**31 for key in ("vcpus", "memory_mib"))):
            raise ValueError("invalid claim charge")
    return charges


PLACE_LIMIT = 16  # lane.MAX_PLACES


def validate_places(places) -> dict:
    """``{run_id: place_run}`` from the collector's ``[{run_id, place_run}]``: runs whose jobs count from an earlier run."""
    if not isinstance(places, list) or len(places) > PLACE_LIMIT:
        raise ValueError("invalid places")
    for place in places:
        if (not isinstance(place, dict) or set(place) != {"run_id", "place_run"}
                or any(type(value) is not int for value in place.values())
                or not 0 < place["place_run"] <= place["run_id"] < 2**63):
            raise ValueError("invalid place")
    found = {place["run_id"]: place["place_run"] for place in places}
    if len(found) != len(places):
        raise ValueError("duplicate place")
    return found


class SchedulerInbox:
    """Collector mailbox. The controller is the only writer of execution evidence."""

    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS scheduler_snapshot (
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
                    received INTEGER NOT NULL, body TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scheduler_queue_history (
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
                    binding TEXT, observed INTEGER NOT NULL, future_exclusion INTEGER NOT NULL,
                    sequence INTEGER NOT NULL,
                    attempts TEXT NOT NULL, scans TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS scheduler_snapshot_invalidates_queue_history
                AFTER INSERT ON scheduler_snapshot BEGIN
                    UPDATE scheduler_queue_history SET binding=NULL WHERE singleton=1;
                END;
                CREATE TABLE IF NOT EXISTS scheduler_queue_refresh (
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1), granted_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scheduler_requests (
                    id TEXT PRIMARY KEY, created INTEGER NOT NULL, actor TEXT NOT NULL,
                    command TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'requested',
                    reason TEXT, placement TEXT
                );
                CREATE INDEX IF NOT EXISTS scheduler_pending ON scheduler_requests(status, created, id);
                CREATE INDEX IF NOT EXISTS scheduler_created ON scheduler_requests(created, id);
                CREATE TABLE IF NOT EXISTS scheduler_placements (
                    repo TEXT NOT NULL, repo_id INTEGER NOT NULL, run_id INTEGER NOT NULL,
                    job_id INTEGER NOT NULL, attempt INTEGER NOT NULL, host TEXT NOT NULL,
                    updated INTEGER NOT NULL, PRIMARY KEY (repo,repo_id,run_id,job_id,attempt)
                );
                CREATE TABLE IF NOT EXISTS scheduler_launch_observations (
                    identity TEXT PRIMARY KEY, first_seen INTEGER NOT NULL,
                    reclaimed INTEGER NOT NULL DEFAULT 0 CHECK (reclaimed IN (0, 1))
                );
            """)

    def connect(self):
        return sqlite3.connect(self.path)

    def submit(self, command, actor, now):
        encoded = json.dumps(validate_command(command), sort_keys=True)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT actor,command,status,reason FROM scheduler_requests WHERE id=?",
                             (command["id"],)).fetchone()
            if old:
                if old[:2] != (actor, encoded):
                    raise SchedulerConflict("request ID already belongs to a different operation")
                return {"id": command["id"], "status": old[2], "reason": old[3]}
            pending = db.execute("SELECT COUNT(*) FROM scheduler_requests WHERE status='requested'").fetchone()[0]
            if pending >= REQUEST_LIMIT:
                raise SchedulerConflict("scheduler command inbox is full")
            db.execute("INSERT INTO scheduler_requests (id,created,actor,command) VALUES (?,?,?,?)",
                       (command["id"], now, actor, encoded))
        return {"id": command["id"], "status": "requested"}

    @staticmethod
    def _queue_binding(row):
        return sha256(json.dumps(row).encode()).hexdigest()

    @classmethod
    def _queue_exchange(cls, db, snapshot, previous, old, now):
        continuous = (previous is not None and snapshot["generation"] == previous["generation"]
                      and snapshot.get("trust") == previous.get("trust")
                      and snapshot["mode"] == previous["mode"] == "enabled")
        saved = db.execute("SELECT binding,observed,future_exclusion,sequence,attempts,scans FROM scheduler_queue_history").fetchone()
        history = saved if continuous and saved and saved[0] == cls._queue_binding(old) else None
        observed, future_exclusion, sequence = history[1:4] if history else (0, 0, 0)
        attempts = {tuple(key): (at, seq) for key, at, seq in json.loads(history[4])} if history else {}
        scans = cls._queue_scans(history[5]) if history else {}

        def record(observation, *, positives=None, advance=True):
            nonlocal observed, sequence
            source_time = observation["observed_at"]
            if advance:
                observed = source_time
            sequence += 1
            stamp = source_time, sequence
            included = {tuple(row[field] for field in ATTEMPT_ORDER) for row in observation["attempts"]}
            for identity in included if positives is None else positives:
                attempts[identity] = stamp
            for scope in observation.get("coverage", []):
                key = tuple(scope[field] for field in COVERAGE_FIELDS)
                prior_stamp, prior_included = scans.get(key, ((0, 0), set()))
                if stamp <= prior_stamp:
                    continue
                # A quarantined packet can preserve a proof that this scope
                # still covers. Only an accepted positive can restore excluded proof.
                preserved = {identity for identity in included & attempts.keys()
                             if prior_stamp <= attempts[identity] or identity in prior_included}
                scans[key] = stamp, preserved

        old_queue = previous.get("queue_status") if continuous else None
        # A missing row on first upgrade can inherit the already accepted snapshot.
        # An invalidated binding from a downgrade cannot inherit that provenance.
        if saved is None and old_queue and old[0] <= now and old_queue["observed_at"] <= now:
            record(old_queue)
        elif saved and not history and continuous:
            # Keep only the ordering floor after older code rewrites the snapshot.
            observed = max(saved[1], (old_queue or {}).get("observed_at", 0))
            future_exclusion = saved[2]

        queue = snapshot.pop("queue_status", None)
        if snapshot["mode"] == "enabled":
            trusted_old = old_queue if history or (saved is None and observed > 0) else None
            if queue is None or queue["observed_at"] < observed:
                queue = trusted_old
            elif queue["observed_at"] > now or queue["observed_at"] <= future_exclusion:
                if queue.get("coverage"):
                    # Block positives within this future boundary, while still
                    # retaining complete exclusions from other covered scopes.
                    future_exclusion = max(future_exclusion, *(scope["scanned_at"] for scope in queue["coverage"]))
                    record(queue, positives=(), advance=False)
                queue = None
            elif queue["observed_at"] == observed:
                if queue != trusted_old:
                    # Conflicting reports in one source second cannot establish
                    # a new positive. An exact completed exclusion can still apply.
                    prior_keys = {key for key, stamp in attempts.items() if stamp == (observed, sequence)}
                    agreed = [item for item in queue["attempts"]
                              if tuple(item[key] for key in ATTEMPT_ORDER) in prior_keys]
                    record(queue, positives={tuple(item[key] for key in ATTEMPT_ORDER) for item in agreed})
                    live = trusted_old["attempts"] if trusted_old else []
                    queue = dict(queue, attempts=[item for item in agreed if item in live])
            else:
                record(queue)
            if queue is not None:
                snapshot["queue_status"] = queue

        newest_scans = sorted(scans.items(), key=lambda item: item[1][0], reverse=True)
        if len(newest_scans) > QUEUE_COVERAGE_LIMIT:
            # Discard proof that could depend on an exclusion we are about to lose.
            _, (dropped, _) = newest_scans[QUEUE_COVERAGE_LIMIT]
            attempts = {key: stamp for key, stamp in attempts.items() if stamp > dropped}
        newest_attempts = sorted(attempts.items(), key=lambda item: item[1], reverse=True)
        return (observed, future_exclusion, sequence,
                json.dumps([(key, *stamp) for key, stamp in newest_attempts[:QUEUE_STATUS_LIMIT]]),
                json.dumps([(key, *stamp, sorted(included))
                            for key, (stamp, included) in newest_scans[:QUEUE_COVERAGE_LIMIT]]))

    @staticmethod
    def _queue_scans(data):
        return {tuple(scope): ((at, seq), {tuple(identity) for identity in included})
                for scope, at, seq, included in json.loads(data)}

    def exchange(self, body, now):
        if not isinstance(body, dict) or set(body) != {"snapshot", "results"}:
            raise ValueError("invalid scheduler exchange")
        snapshot = dict(validate_snapshot(body["snapshot"]))
        results = body["results"]
        if not isinstance(results, list) or len(results) > REQUEST_LIMIT:
            raise ValueError("invalid scheduler results")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT received,body FROM scheduler_snapshot WHERE singleton=1").fetchone()
            previous_snapshot = json.loads(old[1]) if old else None
            if previous_snapshot and snapshot["generation"] < previous_snapshot["generation"]:
                raise SchedulerConflict("scheduler generation regressed")
            queue_history = self._queue_exchange(db, snapshot, previous_snapshot, old, now)
            for item in results:
                if (not isinstance(item, dict) or set(item) != {"id", "status", "reason"}
                        or not isinstance(item["id"], str) or not REQUEST_ID.fullmatch(item["id"])
                        or item["status"] not in ("acknowledged", "rejected")
                        or not isinstance(item["reason"], str) or len(item["reason"]) > REASON_LIMIT):
                    raise ValueError("invalid scheduler result")
                previous = db.execute("SELECT status,reason FROM scheduler_requests WHERE id=?",
                                      (item["id"],)).fetchone()
                if previous is None or (previous[0] != "requested" and previous != (item["status"], item["reason"])):
                    raise SchedulerConflict("operation acknowledgement differs from durable request")
                db.execute("UPDATE scheduler_requests SET status=?,reason=? WHERE id=?",
                           (item["status"], item["reason"], item["id"]))
            manual = snapshot["manual_outcome"]
            if manual:
                prior = db.execute("SELECT command,status,placement FROM scheduler_requests WHERE id=?",
                                   (manual["request_id"],)).fetchone()
                if prior is None or prior[1] != "acknowledged":
                    raise SchedulerConflict("manual placement result has no acknowledged request")
                command = json.loads(prior[0])
                identity = {key: manual[key] for key in ATTEMPT_FIELDS}
                if (command["action"] != "prefer" or command["attempt"] != identity
                        or command["host"] != manual["host"] or prior[2] not in (None, manual["status"])):
                    raise SchedulerConflict("manual placement result differs from its requested attempt")
                db.execute("UPDATE scheduler_requests SET placement=? WHERE id=?", (manual["status"], manual["request_id"]))
            decision = snapshot["decision"]
            if decision and decision["status"] == "completed" and decision["host"]:
                db.execute("""INSERT INTO scheduler_placements VALUES (?,?,?,?,?,?,?)
                              ON CONFLICT DO NOTHING""",
                           tuple(decision[key] for key in ("repo", "repo_id", "run_id", "job_id", "attempt", "host")) + (now,))
            db.execute("DELETE FROM scheduler_placements WHERE updated<?", (now - 90 * 86400,))
            launched = _launch_attempt(snapshot) if snapshot["mode"] == "enabled" else None
            if launched:
                launch_key = json.dumps(launched)
                inserted = db.execute("INSERT OR IGNORE INTO scheduler_launch_observations (identity,first_seen) "
                                      "VALUES (?,?)",
                                      (launch_key, now))
                if inserted.rowcount:
                    db.execute("DELETE FROM scheduler_launch_observations WHERE first_seen<?", (now - 90 * 86400,))
            lease = snapshot["lease"]
            if lease and lease["host"] and lease["phase"] == "reclaiming":
                identity = json.dumps(tuple(lease[key] for key in ATTEMPT_ORDER))
                db.execute("""INSERT INTO scheduler_launch_observations VALUES (?,?,1)
                              ON CONFLICT(identity) DO UPDATE SET reclaimed=1 WHERE reclaimed=0""",
                           (identity, now))
            stored = (now, json.dumps(snapshot))
            db.execute("INSERT OR REPLACE INTO scheduler_snapshot VALUES (1,?,?)", stored)
            db.execute("INSERT OR REPLACE INTO scheduler_queue_history VALUES (1,?,?,?,?,?,?)",
                       (self._queue_binding(stored), *queue_history))
            requests = db.execute(
                "SELECT command FROM scheduler_requests WHERE status='requested' ORDER BY created,rowid LIMIT ?",
                (REQUEST_LIMIT,)).fetchall()
            grant = db.execute("SELECT granted_at FROM scheduler_queue_refresh WHERE singleton=1").fetchone()
            observed_at = (snapshot.get("queue_status") or {}).get("observed_at", 0)
            refresh = (snapshot["mode"] == "enabled"
                       and (grant is None or now - grant[0] >= QUEUE_STATUS_REFRESH_SECONDS)
                       and not 0 <= now - observed_at < QUEUE_STATUS_REFRESH_SECONDS)
            if refresh:
                db.execute("INSERT OR REPLACE INTO scheduler_queue_refresh VALUES (1,?)", (now,))
        return {"requests": [json.loads(row[0]) for row in requests], "refresh_queue_status": refresh, "accepts_queue_coverage": True}

    def on_demand_status(self, clock):
        return self.on_demand_evidence(clock)[0]

    def on_demand_evidence(self, clock):
        attempts, coverage, _, _ = self.queue_projection(clock)
        return attempts, coverage

    def queue_projection(self, clock):
        """Read current telemetry and prior positive waiting evidence atomically."""
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT received,body FROM scheduler_snapshot WHERE singleton=1").fetchone()
            if not row:
                return {}, {}, {}, {}
            snapshot = json.loads(row[1])
            history = db.execute("SELECT binding,attempts,scans FROM scheduler_queue_history").fetchone()
            launched = _launch_attempt(snapshot)
            first_seen = db.execute("SELECT first_seen FROM scheduler_launch_observations "
                                    "WHERE identity=? AND reclaimed=0",
                                    (json.dumps(launched),)).fetchone() if launched else None
        # The exchange can commit during a fleet poll or the SQLite read. Age the
        # row against the collector clock after reading it, not the poll start.
        now = int(clock())
        if snapshot["mode"] != "enabled":
            return {}, {}, {}, {}
        evidence = snapshot.get("queue_status")
        known, scans = {}, {}
        if history and history[0] == self._queue_binding(row) and row[0] <= now:
            known = {tuple(key): (at, seq) for key, at, seq in json.loads(history[1]) if at <= now}
            scans = self._queue_scans(history[2])
        if not 0 <= now - row[0] <= QUEUE_STATUS_FRESH_SECONDS:
            return {}, {}, known, scans
        attempts, coverage = {}, {}
        if evidence and 0 <= now - evidence["observed_at"] <= QUEUE_STATUS_FRESH_SECONDS:
            attempts = {tuple(item[key] for key in ATTEMPT_ORDER): item["state"] for item in evidence["attempts"]}
            coverage = {tuple(scope[key] for key in COVERAGE_FIELDS): scope["scanned_at"]
                        for scope in evidence.get("coverage", [])
                        if 0 <= now - scope["scanned_at"] <= QUEUE_STATUS_FRESH_SECONDS}

        # The controller may repeat its last decision after the executor exits.
        # A launch without a positive lease only covers the first observation window.
        lease = snapshot["lease"]
        leased = tuple(lease[key] for key in ATTEMPT_ORDER) if lease and lease["host"] else None
        if first_seen and launched != leased and 0 <= now - first_seen[0] <= QUEUE_STATUS_FRESH_SECONDS:
            attempts.setdefault(launched, "starting")
        if leased and lease["phase"] == "reserved":
            attempts[leased] = "starting"
        return attempts, coverage, {key: known[key] for key in known.keys() - attempts.keys()}, scans

    def dispatcher_hosts(self, now):
        """The dispatcher's host inventory from its latest snapshot (name, enrolled, enabled, drain,
        valid_until), or None before it has sent one or once that is older than SNAPSHOT_FRESH_SECONDS:
        then no host's Firecracker admission is known."""
        with closing(self.connect()) as db:
            row = db.execute("SELECT received,body FROM scheduler_snapshot WHERE singleton=1").fetchone()
        if row is None or not 0 <= now - row[0] <= SNAPSHOT_FRESH_SECONDS:
            return None
        return list((json.loads(row[1]) or {}).get("hosts") or [])

    def label_classes(self, now):
        """The label classes the dispatcher's latest snapshot says it serves, or None before
        it has sent one, once that is older than SNAPSHOT_FRESH_SECONDS, or from a
        controller that does not publish them (or an unreadable store): then no class can be compared."""
        try:
            with closing(self.connect()) as db:
                row = db.execute("SELECT received,body FROM scheduler_snapshot WHERE singleton=1").fetchone()
            if row is None or not 0 <= now - row[0] <= SNAPSHOT_FRESH_SECONDS:
                return None
            classes = (json.loads(row[1]) or {}).get("label_classes")
            validate_label_classes(classes)
            return list(classes)
        except (sqlite3.Error, ValueError):
            return None

    def view(self, now):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT received,body FROM scheduler_snapshot WHERE singleton=1").fetchone()
            requests = db.execute(
                """SELECT created,actor,command,status,reason,placement FROM scheduler_requests
                   ORDER BY (status='requested') DESC, created DESC,rowid DESC LIMIT 100""").fetchall()
        return {"received": row[0] if row else None, "now": now, "controller": json.loads(row[1]) if row else None,
                # Controllers check this before placing under a content policy.
                "accepts": ["content_decisions", "executor_decisions", "claims", "queue_status", "agent_cordons",
                            "catalog_misses", "catalog_miss_sizes", "label_classes", "tiers"],
                "operations": [dict(json.loads(command), created=created, actor=actor, status=status, reason=reason, placement=placement)
                               for created, actor, command, status, reason, placement in requests]}


    def incident_observations(self, previous, now, forge_identity="unknown"):
        """A visible incident while reviewed content refuses a queued attempt.

        Present while the controller's fresh snapshot reports a content
        refusal; cleared when a fresh snapshot no longer does; unknown when
        the snapshot is stale. The controller never cancels the attempt.
        """
        from .operations import IncidentObservation

        try:
            with closing(self.connect()) as db:
                row = db.execute("SELECT received,body FROM scheduler_snapshot WHERE singleton=1").fetchone()
        except sqlite3.Error:
            # A busy inbox must not abort the whole reduce: report what we cannot see.
            return [IncidentObservation(CONTENT_KIND, old["scope"], old["resource"]["subject"], old["resource"],
                                        "unknown", quality="unknown", severity=old.get("severity", "warn"),
                                        detector_version="scheduler-content-1")
                    for old in previous if old["kind"] == CONTENT_KIND]
        fresh = row is not None and 0 <= now - row[0] <= SNAPSHOT_FRESH_SECONDS
        snapshot = json.loads(row[1]) if row else {}
        decision = snapshot.get("decision") if isinstance(snapshot, dict) else None
        output = {}
        if fresh and isinstance(decision, dict) and decision.get("status") in CONTENT_DECISIONS:
            subject = f"{decision['repo']}#{decision['run_id']}/{decision['job_id']}.{decision['attempt']}"
            trust = snapshot.get("trust") or {}
            observation = IncidentObservation(
                CONTENT_KIND, {"forge": forge_identity, "repo": decision["repo"]}, subject,
                {"subject": subject, "run_id": decision["run_id"], "job_id": decision["job_id"],
                 "attempt": decision["attempt"], "owning_tool": "firecracker_scheduler"},
                "present", severity="blocking" if decision["status"] == "content_stale" else "warn",
                detector_version="scheduler-content-1",
                evidence={"status": decision["status"], "paths": list(decision["paths"]),
                          "content_version": trust.get("version"), "content_hash": trust.get("hash"),
                          "meaning": "reviewed content differs at the run commit; the attempt stays queued",
                          "no_automatic_cancel": True})
            output[observation.fingerprint] = observation
        for old in previous:
            if old["kind"] != CONTENT_KIND or old["fingerprint"] in output:
                continue
            output[old["fingerprint"]] = IncidentObservation(
                CONTENT_KIND, old["scope"], old["resource"]["subject"], old["resource"],
                "absent" if fresh else "unknown", quality="fresh" if fresh else "unknown",
                severity=old.get("severity", "warn"), detector_version="scheduler-content-1",
                clear_reason="content_trusted_or_withdrawn" if fresh else None)
        return list(output.values())


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


MAX_CATALOG_BODY = 4 * 1024 * 1024
WORKFLOW_DIRS = (".forgejo/workflows/", ".github/workflows/")
GIB = 2**30


class NoProfile(ValueError):
    """The job has no complete catalog profile, so it cannot be placed."""


class Oversize(NoProfile):
    """A class job needs more than its class's ``max_profile``: it is refused, never shrunk.

    ``needed`` is the larger of the job's catalog profile and the guest its
    workflow's declared container needs, in each dimension; ``maximum`` is the
    class's ``max_profile``. The message leads with the fix, so the 300
    characters a catalog miss keeps never cut it; the catalog key comes last.
    """

    def __init__(self, key, needed, maximum, source):
        self.key, self.needed, self.maximum = key, needed, maximum
        over = ", ".join(f"{name} {need}>{limit}" for name, need, limit in
                         zip(SIZE_FIELDS, needed.amounts, maximum.amounts) if need > limit)
        super().__init__(f"oversize ({over}; by its {source}): shrink the job, move it to a larger class, or "
                         f"raise the class max_profile (ci-fleet config, then the plurx roster row). Entry {key}")


def judge_size(key, profile, declared, ceiling, source):
    """Raise ``Oversize`` when a class job's saved ``profile``, or the guest its
    ``declared`` container needs (``source`` says where it was read), exceeds
    ``ceiling``. Disk is judged on the profile alone: the cargo cache's
    ``disk-gb`` is the free space it prefers, and it builds in the workspace
    without it."""
    from .vm_leases import Resources

    needed = Resources(*map(max, profile.amounts, declared.amounts))
    if not profile.fits(ceiling):
        raise Oversize(key, needed, ceiling, "saved catalog profile")
    if not declared.fits(ceiling):
        raise Oversize(key, needed, ceiling, source)


MAX_GUEST_VCPUS = 32
MIN_GUEST_MIB = 128


EXPRESSION = re.compile(r"\$\{\{.*?\}\}")


def job_name_matches(template: str, name: str, has_matrix: bool) -> bool:
    """Whether a queued job's name is this catalog job's name.

    The catalog keeps the workflow's raw ``name:``. Forgejo queues it with
    expressions such as ``${{ matrix.shard }}`` filled in, and adds
    `` (value, ...)`` to an unnamed matrix variant.
    """
    if not isinstance(template, str):
        return False
    if template == name:
        return True
    if "${{" in template:
        return _fills(EXPRESSION.split(template), name)
    return has_matrix and name.startswith(template + " (") and name.endswith(")") and len(name) > len(template) + 3


def _fills(literals: list, name: str) -> bool:
    """Whether ``name`` is the literals in order, each gap at least one character.

    A linear scan, not a regex: a workflow name with many expressions must not
    make placement backtrack. Taking each middle literal at its leftmost place
    leaves the most room for the rest, so this finds a fill when one exists.
    """
    first, *middle, last = literals
    if not name.startswith(first):
        return False
    position = len(first)
    for literal in middle:
        found = name.find(literal, position + 1) if literal else position + 1
        if found < 0:
            return False
        position = found + len(literal)
    end = len(name) - len(last)
    return name.endswith(last) and end >= position + 1


def catalog_profile(view, workflow: str, job_name: str, branch: str, *, cap=None, image_bytes=None):
    """The one catalog entry for this job and its Resources.

    A job is matched by workflow file, branch and Forgejo job name. It must
    match exactly one live entry whose profile states vCPUs, memory and disk.
    The size must be bootable (1-32 vCPUs, at least 128 MiB, a disk at least
    the pinned image) and within ``cap``, the reviewed controller's maximum,
    so a catalog edit can resize the job only inside what was reviewed.
    """
    from .vm_leases import Resources

    jobs = view.get("jobs") if isinstance(view, dict) else None
    if not isinstance(jobs, dict):
        raise ValueError("the collector catalog is invalid")
    paths = {directory + workflow for directory in WORKFLOW_DIRS}
    matches = [(key, job) for key, job in jobs.items()
               if isinstance(job, dict) and isinstance(job.get("definition"), dict)
               and not job.get("missing_from_source")
               and job["definition"].get("branch") == branch
               and job["definition"].get("workflow") in paths
               and job_name_matches(job["definition"].get("forge_name"), job_name,
                                    bool(job["definition"].get("matrix")))]
    if len(matches) != 1:
        raise NoProfile(f"the catalog has {len(matches)} entries for {workflow} / {job_name}; it needs exactly one")
    key, job = matches[0]
    return key, _catalog_resources(key, job, cap=cap, image_bytes=image_bytes)


# Forgejo and GitHub nest reusable workflows at most four deep.
MAX_CALL_DEPTH = 4


def _called_paths(jobs: dict, branch: str, roots: set) -> set:
    """Workflow paths ``roots`` reach through their jobs' ``uses: ./…`` calls on
    ``branch``: the same call edges ``catalog._called_workflows`` follows, from
    the run's own workflow instead of every automatic one."""
    reached, frontier = set(roots), set(roots)
    for _ in range(MAX_CALL_DEPTH):
        frontier = {definition["uses"].removeprefix("./") for definition in
                    (job.get("definition") for job in jobs.values() if isinstance(job, dict))
                    if isinstance(definition, dict) and definition.get("branch") == branch
                    and definition.get("workflow") in frontier and definition.get("trigger") == "workflow_call"
                    and isinstance(definition.get("uses"), str) and definition["uses"].startswith("./")} - reached
        if not frontier:
            break
        reached |= frontier
    return reached


def run_job_profile(view, workflow: str, job_name: str, branch: str, *, ceiling, image_bytes=None):
    """``(key, Resources, workflow file, declared guest)`` for one queued job of a label class.

    The job is found by its run's ``workflow`` (the file Forgejo names, such as
    ``ci.yml``) and its queued name, on the catalog ``branch``. A job of a
    reusable workflow runs under its caller's workflow, so its entry is looked
    for in every workflow the caller reaches through ``uses: ./…`` as well;
    the calling job itself is never queued and is not a candidate. Exactly one
    live entry with a complete profile must match, as for ``catalog_profile``;
    an entry whose name is exactly the queued name outranks templated ones.

    A saved profile above ``ceiling`` (the class's ``max_profile``) raises
    ``Oversize``. The declared guest (``declared_guest``, from the catalog
    branch's workflow) is returned for the caller to judge, since a
    same-repository attempt's own commit may declare a different container: a
    pull request that shrinks an oversized job must be able to run it. A
    smaller VM than the job needs would fail it partway, so it is refused and
    reported, never shrunk. plurx's roster check refuses the workflow change
    that outgrows a class before it lands.
    """
    from .vm_leases import Resources

    jobs = view.get("jobs") if isinstance(view, dict) else None
    if not isinstance(jobs, dict):
        raise ValueError("the collector catalog is invalid")
    paths = _called_paths(jobs, branch, {directory + workflow for directory in WORKFLOW_DIRS})
    matches = [(key, job) for key, job in jobs.items()
               if isinstance(job, dict) and isinstance(job.get("definition"), dict)
               and not job.get("missing_from_source")
               and job["definition"].get("branch") == branch
               and job["definition"].get("workflow") in paths
               and job["definition"].get("trigger") != "workflow_call"
               and job_name_matches(job["definition"].get("forge_name"), job_name,
                                    bool(job["definition"].get("matrix")))]
    # A job named exactly outranks one whose templated or matrix name only
    # admits it: a sibling named by an expression alone (``${{ matrix.name }}``)
    # would otherwise make every other job of the workflow ambiguous.
    exact = [(key, job) for key, job in matches if job["definition"].get("forge_name") == job_name]
    matches = exact or matches
    if len(matches) != 1:
        raise NoProfile(f"the catalog has {len(matches)} entries for {workflow} / {job_name} "
                        f"(with the workflows it calls); it needs exactly one")
    key, job = matches[0]
    found = _catalog_resources(key, job, image_bytes=image_bytes)
    declared = declared_guest(job["definition"])
    if not found.fits(ceiling):
        judge_size(key, found, declared, ceiling, f"container on {branch}")
    return key, found, job["definition"]["workflow"].rsplit("/", 1)[-1], declared


def declared_guest(definition):
    """The smallest guest a catalog job's declared container fits: whole vCPUs for
    ``--cpus`` and ``--memory`` plus the guest overhead; disk is not declared
    (0), and so is any dimension the workflow leaves out. plurx's roster check
    applies the same arithmetic to a pull request's own workflow."""
    from math import ceil
    from .catalog import container_floor_mib
    from .vm_leases import Resources

    declared = (definition or {}).get("declared_limits") or {}
    vcpus = declared.get("vcpus")
    return Resources(ceil(vcpus) if isinstance(vcpus, (int, float)) and vcpus > 0 else 0,
                     container_floor_mib(definition) or 0, 0)


def _catalog_resources(key, job, *, cap=None, image_bytes=None):
    from .vm_leases import Resources

    profile = job.get("profile")
    if not isinstance(profile, dict) or any(type(profile.get(field)) is not int or profile[field] <= 0
                                            for field in ("vcpus", "memory_mib", "disk_gib")):
        raise NoProfile(f"catalog entry {key} has no complete profile (vcpus, memory_mib, disk_gib)")
    if profile.get("swap_mib", 0):
        raise NoProfile(f"catalog entry {key} asks for swap, which Firecracker guests do not have")
    resources = Resources(profile["vcpus"], profile["memory_mib"], profile["disk_gib"] * GIB)
    if resources.vcpus > MAX_GUEST_VCPUS or resources.memory_mib < MIN_GUEST_MIB:
        raise NoProfile(f"catalog entry {key} is not a bootable guest: 1-{MAX_GUEST_VCPUS} vCPUs and "
                        f"at least {MIN_GUEST_MIB} MiB")
    if image_bytes is not None and resources.disk_bytes < image_bytes:
        raise NoProfile(f"catalog entry {key} gives less disk than the {image_bytes}-byte image")
    if cap is not None and not resources.fits(cap):
        raise NoProfile(f"catalog entry {key} exceeds this controller's reviewed maximum")
    return resources


class SchedulerClient:
    def __init__(self, origin, token):
        parsed = urlsplit(origin)
        if (not parsed.hostname or parsed.username is not None or parsed.path or parsed.query or parsed.fragment
                or parsed.scheme != "https"):
            raise ValueError("scheduler controller endpoint must use verified HTTPS")
        if not re.fullmatch(r"[!-~]{32,256}", token):
            raise ValueError("invalid scheduler channel credential")
        self.url = origin + "/api/scheduler/exchange"
        self.view_url = origin + "/api/scheduler"
        self.catalog_url = origin + "/api/catalog"
        self.token = token
        self.claims = None
        self.cordons = None
        self.places = {}
        self.refresh_queue_status = False
        self.accepts_queue_coverage = False
        self.opener = build_opener(ProxyHandler({}), _NoRedirect)
        self._catalogs = {}

    def job_profile(self, repo: str, workflow: str, job_name: str, branch: str, *, cap=None, image_bytes=None):
        """(catalog key, Resources) for one job, from the collector's catalog.

        Raises ``NoProfile`` when the job cannot be sized, and ``OSError`` or
        ``ValueError`` when the catalog cannot be read.
        """
        # One client serves one tick or one executor, so the catalog is read
        # once per repository there instead of once per policy.
        return catalog_profile(self._catalog(repo), workflow, job_name, branch, cap=cap, image_bytes=image_bytes)

    def run_job_profile(self, repo: str, workflow: str, job_name: str, branch: str, *, ceiling, image_bytes=None):
        """``run_job_profile`` for one queued class job, from the collector's catalog (read once per client)."""
        return run_job_profile(self._catalog(repo), workflow, job_name, branch, ceiling=ceiling,
                               image_bytes=image_bytes)

    def _catalog(self, repo: str):
        view = self._catalogs.get(repo)
        if view is None:
            try:
                with self.opener.open(Request(self.catalog_url + "?" + urlencode({"repo": repo})), timeout=5) as response:
                    raw = response.read(MAX_CATALOG_BODY + 1)
            except HTTPException as error:
                raise OSError(f"collector catalog read failed: {type(error).__name__}") from None
            if len(raw) > MAX_CATALOG_BODY:
                raise ValueError("collector catalog exceeds its limit")
            view = json.loads(raw)
            if not isinstance(view, dict) or view.get("repo") != repo:
                raise ValueError("the collector answered for another repository")
            self._catalogs[repo] = view
        return view

    def declared_size(self, repo: str, commit: str, workflow: str, job_name: str):
        """(vCPUs, container MiB) the job declares at ``commit``, or None, from the collector.

        Raises ``OSError`` or ``ValueError`` when the collector cannot answer.
        """
        declared = self._job_size(repo, commit, workflow, job_name)["declared"]
        if declared is None:
            return None
        if (not isinstance(declared, dict) or any(type(declared.get(field)) is not int or declared[field] <= 0
                                                 for field in ("vcpus", "memory_mib"))):
            raise ValueError("the collector's job size answer is invalid")
        return declared["vcpus"], declared["memory_mib"]

    def declared_guest(self, repo: str, commit: str, workflow: str, job_name: str):
        """``(vCPUs, MiB)`` of the guest the job's container needs at ``commit``
        (``catalog.declared_job``; 0 for an undeclared dimension), or None when
        the job is not one job of its workflow there. Raises ``OSError`` or
        ``ValueError`` when the collector cannot answer, or predates it."""
        guest = self._job_size(repo, commit, workflow, job_name).get("guest", ...)
        if guest is ...:
            raise ValueError("the collector does not report a job's guest")
        if guest is None:
            return None
        if (not isinstance(guest, dict) or set(guest) != {"vcpus", "memory_mib"}
                or any(type(guest[field]) is not int or guest[field] < 0 for field in guest)):
            raise ValueError("the collector's job size answer is invalid")
        return guest["vcpus"], guest["memory_mib"]

    def _job_size(self, repo: str, commit: str, workflow: str, job_name: str) -> dict:
        """The collector's job-size answer, read once per client for each job."""
        key = (repo, commit, workflow, job_name)
        answers = self.__dict__.setdefault("_job_sizes", {})
        if key in answers:
            return answers[key]
        query = urlencode({"repo": repo, "commit": commit, "workflow": workflow, "job": job_name})
        request = Request(self.view_url + "/job-size?" + query, headers={"Authorization": "Bearer " + self.token})
        try:
            with self.opener.open(request, timeout=5) as response:
                raw = response.read(MAX_BODY + 1)
        except HTTPException as error:
            raise OSError(f"collector job size read failed: {type(error).__name__}") from None
        answer = json.loads(raw) if len(raw) <= MAX_BODY else None
        if not isinstance(answer, dict) or "declared" not in answer:
            raise ValueError("the collector's job size answer is invalid")
        answers[key] = answer
        return answer

    def supports_executor_decisions(self) -> bool:
        """Whether the collector accepts executor placement statuses."""
        if getattr(self, "_executor", None) is None:
            with self.opener.open(Request(self.view_url), timeout=5) as response:
                raw = response.read(MAX_BODY + 1)
            view = json.loads(raw) if len(raw) <= MAX_BODY else {}
            self._executor = isinstance(view, dict) and "executor_decisions" in (view.get("accepts") or [])
        return self._executor

    def supports_content(self) -> bool:
        """Whether the collector accepts and shows content refusals."""
        if getattr(self, "_content", None) is None:
            with self.opener.open(Request(self.view_url), timeout=5) as response:
                raw = response.read(MAX_BODY + 1)
            view = json.loads(raw) if len(raw) <= MAX_BODY else {}
            self._content = isinstance(view, dict) and "content_decisions" in (view.get("accepts") or [])
        return self._content

    def supports_catalog_misses(self) -> bool:
        """Whether the collector accepts and shows jobs the catalog cannot size or hold."""
        return "catalog_misses" in self._accepts()

    def supports_catalog_miss_sizes(self) -> bool:
        """Whether the collector takes each miss's ``kind`` and an oversized job's sizes."""
        return "catalog_miss_sizes" in self._accepts()

    def supports_label_classes(self) -> bool:
        """Whether the collector takes the label classes this controller serves."""
        return "label_classes" in self._accepts()

    def supports_tiers(self) -> bool:
        """Whether the collector takes the placement tiers and which of them are open."""
        return "tiers" in self._accepts()

    def _accepts(self) -> list:
        """What the collector's snapshot channel accepts, read once per client."""
        if getattr(self, "_accepted", None) is None:
            with self.opener.open(Request(self.view_url), timeout=5) as response:
                raw = response.read(MAX_BODY + 1)
            view = json.loads(raw) if len(raw) <= MAX_BODY else {}
            accepts = view.get("accepts") if isinstance(view, dict) else None
            self._accepted = [item for item in accepts if isinstance(item, str)] if isinstance(accepts, list) else []
        return self._accepted

    def supports_claims(self) -> bool:
        """Whether the collector sends host claims for the controller to charge."""
        if getattr(self, "_claims", None) is None:
            with self.opener.open(Request(self.view_url), timeout=5) as response:
                raw = response.read(MAX_BODY + 1)
            view = json.loads(raw) if len(raw) <= MAX_BODY else {}
            self._claims = isinstance(view, dict) and "claims" in (view.get("accepts") or [])
        return self._claims

    def supports_cordons(self) -> bool:
        """Whether the collector sends agent cordons and accepts them back in host rows."""
        if getattr(self, "_cordons", None) is None:
            with self.opener.open(Request(self.view_url), timeout=5) as response:
                raw = response.read(MAX_BODY + 1)
            view = json.loads(raw) if len(raw) <= MAX_BODY else {}
            self._cordons = isinstance(view, dict) and "agent_cordons" in (view.get("accepts") or [])
        return self._cordons

    def collector_generation(self, *, require_controller=False) -> int:
        """The last controller generation the collector recorded, 0 if none.

        A replacement ledger after a pinned-policy cutover starts here: the
        collector refuses an exchange whose generation regresses.
        """
        with self.opener.open(Request(self.view_url), timeout=5) as response:
            raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise ValueError("scheduler view exceeds its limit")
        view = json.loads(raw)
        if not isinstance(view, dict) or view.get("configured") is False:
            raise ValueError("the collector's scheduler channel is not configured")
        controller = view.get("controller")
        if controller is None:
            if require_controller:
                raise ValueError("collector has no existing controller generation")
            return 0
        generation = controller.get("generation") if isinstance(controller, dict) else None
        if type(generation) is not int or not 0 <= generation < 2**63 - 1:
            raise ValueError("the collector reported an invalid scheduler generation")
        return generation

    def exchange(self, snapshot, results=()):
        self.places = {}
        data = json.dumps({"snapshot": snapshot, "results": list(results)}).encode()
        request = Request(self.url, data=data, headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + self.token})
        with self.opener.open(request, timeout=5) as response:
            raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise ValueError("scheduler response exceeds its limit")
        reply = json.loads(raw)
        if not isinstance(reply, dict) or not isinstance(reply.get("requests"), list) or len(reply["requests"]) > REQUEST_LIMIT:
            raise ValueError("invalid scheduler response")
        commands = [validate_command(command) for command in reply["requests"]]
        # None: this reply says nothing about claims, so the controller keeps what it recorded.
        self.claims = validate_claim_charges(reply["claims"]) if "claims" in reply else None
        # None: this reply says nothing about cordons, so the controller keeps what it recorded.
        self.cordons = validate_cordons(reply["cordons"]) if "cordons" in reply else None
        try:
            self.places = validate_places(reply.get("places", []))
        except ValueError:
            pass  # places only reorder: without a valid map the order is by job ID, and the exchange still counts
        self.refresh_queue_status |= reply.get("refresh_queue_status") is True
        self.accepts_queue_coverage = reply.get("accepts_queue_coverage") is True
        return commands
