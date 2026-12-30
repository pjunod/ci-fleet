"""Durable reservations for disposable Firecracker runners.

The controller admits at most a configured number of concurrent leases. Each
exact attempt has its own execution lock, so reconciliation only reclaims
leases whose executor has gone away.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
from dataclasses import asdict, dataclass
import fcntl
import json
from pathlib import Path
import re
import sqlite3
from time import time
from uuid import uuid4

from . import ledger_connection, vm_fairness, vm_room
from .firecracker_registry import MAX_WORKERS
from .vm_jobs import QueuedAttempt

# Far beyond the Forgejo client's request timeout (20 s): a registration POST
# sent this long ago has finished, whatever its reply was.
REGISTRATION_SETTLE_SECONDS = 600
REGISTRATION_ATTEMPTS = """CREATE TABLE IF NOT EXISTS vm_registration_attempts (
    resource_id TEXT PRIMARY KEY, attempted_at INTEGER NOT NULL)"""


@dataclass(frozen=True)
class Resources:
    vcpus: int
    memory_mib: int
    disk_bytes: int

    def __post_init__(self):
        if any(type(amount) is not int or amount < 0 for amount in self.amounts):
            raise ValueError("resource quantities must be nonnegative integers")

    @property
    def amounts(self) -> tuple[int, int, int]:
        return self.vcpus, self.memory_mib, self.disk_bytes

    def fits(self, available: Resources) -> bool:
        return all(needed <= free for needed, free in zip(self.amounts, available.amounts))


# A cache affinity names the job a VM runs (its catalog key), so an owner can
# give it the persistent cache disk that last served the same job. It is only
# a hint: a missing or unknown one means no preference.
MAX_CACHE_AFFINITY = 160
CACHE_AFFINITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,%d}" % (MAX_CACHE_AFFINITY - 1))


def validate_cache_affinity(value) -> str | None:
    """Return ``value`` if it is ``None`` or a bounded, plain cache affinity."""
    if value is not None and (type(value) is not str or not CACHE_AFFINITY.fullmatch(value)):
        raise ValueError(f"a cache affinity is 1 to {MAX_CACHE_AFFINITY} of A-Z a-z 0-9 . _ : / @ + -")
    return value


# A cache disk belongs to one pool, and an owner attaches a lease only to a
# disk of the pool the lease's policy names (FIRECRACKER_LABEL_CLASSES.md §4).
# Every writer within a pool has the same trust: "test" holds the cargo caches
# of jobs that run unprivileged or in a job container; "docker" those of jobs
# that are root in the guest (host mode with the guest's Docker daemon), so a
# test-pool job never mounts a disk such a job could have written.
CACHE_POOLS = ("test", "docker")


def validate_cache_pool(value) -> str | None:
    """Return ``value`` if it is ``None`` (no cache disk) or a known pool."""
    if value is not None and (type(value) is not str or value not in CACHE_POOLS):
        raise ValueError(f"a cache pool is one of {', '.join(CACHE_POOLS)}, or none")
    return value


def cache_affinity_hint(*parts) -> str | None:
    """A cache affinity for a job identity, or ``None`` without one.

    Parts are joined with ``:``. An identity outside the plain charset or
    length (a branch or job name with spaces, say) is sent as its digest, so
    it still keeps its own disk.
    """
    if not parts or any(type(part) is not str or not part for part in parts):
        return None
    text = ":".join(parts)
    if CACHE_AFFINITY.fullmatch(text):
        return text
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class HostCapacity:
    host: str
    # A fresh host-owned budget after existing workloads and reservations.
    # A host that lacks the pinned image or KVM is omitted from the candidates.
    valid_until: int
    available: Resources
    authority: str | None = None
    # Lease IDs the host already charged in ``available``. ``None`` means the
    # host did not report them, so every active lease on it is charged again.
    accounted: frozenset[str] | None = None
    # Position in the controller's reviewed ``placement.worker_order`` list:
    # lower goes first. Workers the list leaves out share the last tier.
    # With ``placement.tiers`` the worker's tier comes first, then its
    # position in the list (``firecracker_cli._preference``); a worker no
    # tier lists is in the first tier.
    tier: int = 0


def capacity_rank(host: HostCapacity, background: bool = False):
    """Every lease takes the first fitting worker in the reviewed order.

    Within a tier the most free memory wins, then the name. Background work
    (an agent compile) follows the same order as CI: the operator lists the
    workers to fill first, and a later worker takes only what the earlier
    ones cannot fit. Background leases stay out of CI's way by yielding to
    waiting CI jobs and never taking the fleet's last lease slot, not by
    their host. ``background`` is kept for callers and no longer reorders.
    """
    return host.tier, -host.available.memory_mib, host.host


@dataclass(frozen=True)
class Reservation:
    resource_id: str
    host: str
    phase: str
    authority: str | None = None


class CapacityUnavailable(RuntimeError):
    pass


# A sanity bound on concurrent leases: the most guests the largest fleet's
# offers could hold. Each owner's offer (its budget, slice caps and memory
# floor) is what really limits how many VMs run, so small (light-class)
# leases are never held back by a fixed count below what the workers offer.
MAX_LEASES_PER_WORKER = 16
MAX_ACTIVE_LEASES = MAX_WORKERS * MAX_LEASES_PER_WORKER


def offered_lease_limit(active: int, offers) -> int:
    """The fleet's lease limit from its workers' current offers.

    Every lease takes at least one vCPU, so the leases already held plus one
    per vCPU still free on each fresh offer (at most ``MAX_LEASES_PER_WORKER``
    a worker) is all the offers could admit now. It never falls below one or
    rises above ``MAX_ACTIVE_LEASES``.
    """
    free = sum(min(offer.available.vcpus, MAX_LEASES_PER_WORKER) for offer in offers if offer is not None)
    return max(1, min(MAX_ACTIVE_LEASES, active + free))


def _uncharged(host: HostCapacity, active) -> Resources:
    """Subtract this controller's leases that the host has not yet charged."""
    vcpus, memory, disk = host.available.amounts
    for resource_id, lease_host, request in active:
        if lease_host != host.host or (host.accounted is not None and resource_id in host.accounted):
            continue
        charged = json.loads(request)["resources"]
        vcpus -= charged["vcpus"]
        memory -= charged["memory_mib"]
        disk -= charged["disk_bytes"]
    return Resources(max(0, vcpus), max(0, memory), max(0, disk))


# Host claims from the collector's coordination ledger, as of the controller's last exchange.
# A ledger from before claims has no table until the first exchange records one.
CLAIM_CHARGES = """CREATE TABLE IF NOT EXISTS vm_claim_charges (
    worker TEXT NOT NULL, claim TEXT NOT NULL, vcpus INTEGER NOT NULL, memory_mib INTEGER NOT NULL,
    PRIMARY KEY (worker, claim))"""


def _charges(db) -> list:
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='vm_claim_charges'").fetchone():
        return []
    return db.execute("SELECT worker,claim,vcpus,memory_mib FROM vm_claim_charges ORDER BY worker,claim").fetchall()


# Where each policy's bounded run scan stopped: the next tick reads the queue
# from the job after ``after`` first, then wraps to the older ones, so runs it
# already settled cannot hold the scan's budget tick after tick.
SCAN_CURSORS = """CREATE TABLE IF NOT EXISTS vm_scan_cursors (
    scope TEXT PRIMARY KEY, after INTEGER NOT NULL)"""
# The attempts a policy's deferred scans read ahead of their job IDs, for an
# earlier run's place, and passed over: until the cursor wraps they go by job ID.
SCAN_PASSED = """CREATE TABLE IF NOT EXISTS vm_scan_passed (
    scope TEXT NOT NULL, job_id INTEGER NOT NULL, attempt INTEGER NOT NULL, PRIMARY KEY (scope, job_id, attempt))"""

# Since when a policy's scans offer jobs from a cursor, wherever it has moved to, without wrapping.
SCAN_OFFERS = """CREATE TABLE IF NOT EXISTS vm_scan_offers (
    scope TEXT PRIMARY KEY, since INTEGER NOT NULL)"""


# Workers the collector cordons (a silent host agent, a reserved host), as of the controller's last exchange.
AGENT_CORDONS = """CREATE TABLE IF NOT EXISTS vm_agent_cordons (
    worker TEXT PRIMARY KEY, since INTEGER NOT NULL, reason TEXT NOT NULL)"""


def _cordoned(db) -> dict:
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='vm_agent_cordons'").fetchone():
        return {}
    return {worker: {"since": since, "reason": reason}
            for worker, since, reason in db.execute("SELECT worker,since,reason FROM vm_agent_cordons")}


def _claimed(available: Resources, host: str, charges) -> Resources:
    """Take the collector's host claims on this worker out of its offer."""
    vcpus, memory, disk = available.amounts
    for worker, claim_vcpus, claim_memory in charges:
        if worker == host:
            vcpus -= claim_vcpus
            memory -= claim_memory
    return Resources(max(0, vcpus), max(0, memory), disk)


def group_of(job, group: tuple) -> tuple:
    """A job's key in a placement group's shape: ``(repo, workflow, label)`` for a
    job policy, ``(repo, label)`` for a label class, whose group spans workflows."""
    repo, workflow, label = ((job["repo"], job["workflow"], job["label"]) if isinstance(job, dict)
                             else (job.repo, job.workflow, job.label))
    return (repo, label) if len(group) == 2 else (repo, workflow, label)


def _in_group(request: str, group: tuple) -> bool:
    """Whether a stored reservation belongs to one placement group (see ``group_of``)."""
    return group_of(json.loads(request)["job"], group) == tuple(group)


def _attempt_identity(request: str) -> tuple:
    """The exact Forgejo attempt a stored reservation request names."""
    value = json.loads(request)
    return value["job"], value["repo_id"], value["handle_sha256"]


# More placements for an attempt whose released VM never took it (a runner
# that exited, crashed or timed out before fetching, or an executor that failed
# on its worker). They do not share the one replacement an admission deferral
# allows. The first is due at once, as before; each later one waits
# UNTAKEN_BACKOFF_SECONDS doubled per replacement before it (1, 2, 4 minutes),
# and every one prefers a worker that has not already failed the attempt, so one bad
# worker or a brief forge outage cannot spend them all. With
# MAX_UNTAKEN_REPLACEMENTS spent the attempt stays served: a job no VM can take
# is not placed forever, unless its run had been waiting in its concurrency
# group meanwhile (GROUP_WAITS). Until 2026-12-19 one replacement was allowed, and two
# executor failures in a row on the same small worker left jobs waiting with
# idle capacity for hours.
#
# vm_untaken_replacements is the original one-per-attempt table: its rows still
# count and still make their lease retryable, but nothing writes it now.
# vm_untaken_retries is keyed by the retired lease. Both are created on first
# use, so older ledgers need no migration.
MAX_UNTAKEN_REPLACEMENTS = 4
UNTAKEN_BACKOFF_SECONDS = 60
UNTAKEN = """CREATE TABLE IF NOT EXISTS vm_untaken_replacements (
    repo TEXT NOT NULL, job_id INTEGER NOT NULL, attempt INTEGER NOT NULL,
    retired_resource_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (repo, job_id, attempt))"""
UNTAKEN_RETRIES = """CREATE TABLE IF NOT EXISTS vm_untaken_retries (
    retired_resource_id TEXT PRIMARY KEY, repo TEXT NOT NULL, job_id INTEGER NOT NULL,
    attempt INTEGER NOT NULL, host TEXT NOT NULL, not_before INTEGER NOT NULL)"""

# Placements after the first admission deferral, for an attempt a worker declined again because its
# room had gone since the offer. The attempt did nothing wrong and no VM ran, so these are not
# counted: each only waits CAPACITY_BACKOFF_SECONDS. Until 2026-12-22 a second decline left the
# attempt served, and its job waited for good. Created on first use, keyed by the retired lease.
CAPACITY_BACKOFF_SECONDS = 60
CAPACITY_RETRIES = """CREATE TABLE IF NOT EXISTS vm_capacity_retries (
    retired_resource_id TEXT PRIMARY KEY, repo TEXT NOT NULL, job_id INTEGER NOT NULL,
    attempt INTEGER NOT NULL, not_before INTEGER NOT NULL)"""

# An attempt whose run had to wait in its concurrency group (cifleet/run_groups.py). ``waiting``: no VM
# before ``check_after``. ``free``: its turn had come, as checked until
# ``check_after``. ``renewed``: its turn came after its untaken
# replacements were spent, so ``excused`` earlier VMs no longer count against it. That is kept in every
# later state, and renews an attempt once.
# ``stopped``: they were spent with no such wait, so it stays served. vm_workflow_groups keeps what each
# commit's workflow file says, which never changes. All are created on first use.
GROUP_WAITS = """CREATE TABLE IF NOT EXISTS vm_group_waits (
    repo TEXT NOT NULL, job_id INTEGER NOT NULL, attempt INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('waiting','free','renewed','stopped')),
    check_after INTEGER NOT NULL, excused INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, job_id, attempt))"""
# An attempt placed while Forgejo listed too many unfinished runs to prove its turn had come, or found
# held once its VMs were spent: they may have started too early. Not looked at again before ``until``.
GROUP_EARLY = """CREATE TABLE IF NOT EXISTS vm_group_early (
    repo TEXT NOT NULL, job_id INTEGER NOT NULL, attempt INTEGER NOT NULL, until INTEGER NOT NULL,
    PRIMARY KEY (repo, job_id, attempt))"""
# Why a waiting job was refused, once per reason, so that the tick logs each only once.
REFUSALS = """CREATE TABLE IF NOT EXISTS vm_refusals (
    repo TEXT NOT NULL, job_id INTEGER NOT NULL, reason TEXT NOT NULL,
    PRIMARY KEY (repo, job_id, reason))"""
WORKFLOW_GROUPS = """CREATE TABLE IF NOT EXISTS vm_workflow_groups (
    repo TEXT NOT NULL, commit_sha TEXT NOT NULL, workflow TEXT NOT NULL,
    group_name TEXT, queues INTEGER NOT NULL, PRIMARY KEY (repo, commit_sha, workflow))"""


def _has_table(db, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _replacement_candidates(candidates: list, failed: set, *, holds_turn: bool) -> list:
    """The hosts a replacement may use: those that have not already ended its attempt.

    ``failed`` holds the last worker (a declined admission or an untaken VM) and
    every untaken one before it. When no other worker fits, they stay
    candidates. A fairness turn the attempt holds is used as granted: left
    unconsumed, it would block its worker for every other attempt until it
    expires.
    """
    if holds_turn:
        return candidates
    return [host for host in candidates if host.host not in failed] or candidates


def _untaken_vms(db, repo, job_id, attempt) -> int:
    """How many recorded VMs of this attempt never took it, less those its group wait excuses."""
    key = repo, job_id, attempt
    count = 0
    for table in ("vm_untaken_retries", "vm_untaken_replacements"):
        if _has_table(db, table):
            count += db.execute(f"SELECT COUNT(*) FROM {table} WHERE repo=? AND job_id=? AND attempt=?",
                                key).fetchone()[0]
    if _has_table(db, "vm_group_waits"):
        row = db.execute("SELECT excused FROM vm_group_waits WHERE repo=? AND job_id=? AND attempt=?", key).fetchone()
        count -= row[0] if row else 0
    return count


def _failed_hosts(db, repo, job_id, attempt) -> set:
    """Workers whose VM already ended this attempt without taking it."""
    if not _has_table(db, "vm_untaken_retries"):
        return set()
    return {host for (host,) in db.execute(
        "SELECT host FROM vm_untaken_retries WHERE repo=? AND job_id=? AND attempt=?", (repo, job_id, attempt))}


class LeaseStore:
    """Persistent leases shared by the controller's worker processes.

    Use a controller-owned private directory. A live host must separately
    admit reservations against its own budget immediately before side effects.
    """

    def __init__(self, path: Path, *, initialize: bool = True):
        self.path = path
        self._initialize = initialize
        if not initialize:
            # Probe without creating a substitute for a missing enrolled ledger.
            with closing(self._connect()):
                return
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS vm_leases (
                    repo TEXT NOT NULL,
                    job_id INTEGER NOT NULL,
                    attempt INTEGER NOT NULL,
                    request TEXT NOT NULL,
                    resource_id TEXT NOT NULL UNIQUE,
                    host TEXT NOT NULL,
                    phase TEXT NOT NULL CHECK (phase IN ('reserved','reclaiming','released')),
                    registration_attempted INTEGER NOT NULL DEFAULT 0,
                    runner_id INTEGER,
                    runner_uuid TEXT,
                    PRIMARY KEY (repo, job_id, attempt)
                )
            """)
            # Earlier pilots enforced one active lease with a unique index.
            # The admission limit is now an explicit reservation argument.
            db.execute("DROP INDEX IF EXISTS vm_single_active_slot")
            db.execute("""
                CREATE TABLE IF NOT EXISTS vm_admission_deferrals (
                    repo TEXT NOT NULL,
                    job_id INTEGER NOT NULL,
                    attempt INTEGER NOT NULL,
                    retired_resource_id TEXT NOT NULL UNIQUE,
                    PRIMARY KEY (repo, job_id, attempt)
                )
            """)
            db.execute(REGISTRATION_ATTEMPTS)
            db.execute("""
                CREATE TABLE IF NOT EXISTS vm_executor_authorities (
                    resource_id TEXT PRIMARY KEY,
                    authority TEXT NOT NULL
                )
            """)

    def _connect(self):
        return ledger_connection.connect(self.path)

    def record_claim_charges(self, charges) -> None:
        """Replace the host claims every later reservation is charged for (``[{worker, claim, vcpus, memory_mib}]``)."""
        rows = [(c["worker"], c["claim"], c["vcpus"], c["memory_mib"]) for c in charges]
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(CLAIM_CHARGES)
            db.execute("DELETE FROM vm_claim_charges")
            db.executemany("INSERT OR REPLACE INTO vm_claim_charges VALUES (?,?,?,?)", rows)

    def record_agent_cordons(self, cordons) -> None:
        """Replace the workers no reservation may use while their host agent is silent (``[{worker, since, reason}]``)."""
        rows = sorted((c["worker"], c["since"], c["reason"]) for c in cordons)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(AGENT_CORDONS)
            if rows == sorted((w, c["since"], c["reason"]) for w, c in _cordoned(db).items()):
                return
            db.execute("DELETE FROM vm_agent_cordons")
            db.executemany("INSERT INTO vm_agent_cordons VALUES (?,?,?)", rows)

    def scan_cursor(self, scope: str) -> int | None:
        """The job ID a policy's last deferred run scan stopped after, or ``None``."""
        with closing(self._connect()) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='vm_scan_cursors'").fetchone():
                return None
            row = db.execute("SELECT after FROM vm_scan_cursors WHERE scope=?", (scope,)).fetchone()
        return row[0] if row else None

    def scan_passed(self, scope: str) -> set:
        """``(job_id, attempt)`` of the attempts with an earlier place that this cursor's scans passed over."""
        with closing(self._connect()) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='vm_scan_passed'").fetchone():
                return set()
            return set(db.execute("SELECT job_id, attempt FROM vm_scan_passed WHERE scope=?", (scope,)))

    def record_scan_cursor(self, scope: str, after: int | None, passed=()) -> None:
        """Remember where a deferred scan stopped (``None`` once a scan reads the whole queue) and what it ``passed``."""
        passed, known = set(passed) if after is not None else set(), self.scan_passed(scope)
        if self.scan_cursor(scope) == after and passed == known:
            return
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(SCAN_CURSORS)
            if passed != known:
                db.execute(SCAN_PASSED)
                db.execute("DELETE FROM vm_scan_passed WHERE scope=?", (scope,))
                db.executemany("INSERT INTO vm_scan_passed VALUES (?,?,?)", [(scope, *item) for item in sorted(passed)])
            if after is None:
                db.execute("DELETE FROM vm_scan_cursors WHERE scope=?", (scope,))
                db.execute(SCAN_OFFERS)
                db.execute("DELETE FROM vm_scan_offers WHERE scope=?", (scope,))
            else:
                db.execute("INSERT OR REPLACE INTO vm_scan_cursors VALUES (?,?)", (scope, after))

    def scan_offers_since(self, scope: str) -> int | None:
        """When a scan first offered a job from this policy's cursor, ``None`` before it has."""
        with closing(self._connect()) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='vm_scan_offers'").fetchone():
                return None
            row = db.execute("SELECT since FROM vm_scan_offers WHERE scope=?", (scope,)).fetchone()
        return row[0] if row else None

    def note_scan_offer(self, scope: str, now: int) -> None:
        """Remember when a scan first offered a job from this policy's cursor."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(SCAN_OFFERS)
            db.execute("INSERT OR IGNORE INTO vm_scan_offers VALUES (?,?)", (scope, now))

    def agent_cordons(self) -> dict:
        """``{worker: {since, reason}}`` for every worker the collector cordons."""
        with closing(self._connect()) as db:
            return _cordoned(db)

    def reserved_by_host(self) -> dict:
        """What this controller's active leases hold on each worker: ``{host: Resources as a dict}``."""
        totals = {}
        with closing(self._connect()) as db:
            for host, request in db.execute("SELECT host, request FROM vm_leases WHERE phase != 'released'"):
                charged = json.loads(request)["resources"]
                total = totals.setdefault(host, {"vcpus": 0, "memory_mib": 0, "disk_bytes": 0})
                for key in total:
                    total[key] += charged[key]
        return totals

    def lease_sizes(self) -> list:
        """``[resource_id, job_id, attempt, host, label, workflow, [vcpus, memory_mib, disk_bytes], phase]``
        of every active lease."""
        rows = []
        with closing(self._connect()) as db:
            for resource_id, job_id, attempt, host, phase, request in db.execute(
                    "SELECT resource_id, job_id, attempt, host, phase, request FROM vm_leases WHERE phase != 'released'"):
                request = json.loads(request)
                size = request["resources"]
                rows.append([resource_id, job_id, attempt, host, request["job"].get("label"), request["job"].get("workflow"),
                             [size["vcpus"], size["memory_mib"], size["disk_bytes"]], phase])
        return rows

    def record_run(self, resource_id: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            vm_room.record_run(db, resource_id, int(time()))

    def room(self, now: int, pending=()) -> vm_room.Room:
        """The room planned for waiting jobs, which ``reserve`` keeps other leases out of."""
        with closing(self._connect()) as db:
            return vm_room.load(db, now, pending=pending)

    def clear_room(self) -> None:
        """Drop every plan, once ``placement.plan_ahead`` is gone."""
        with closing(self._connect()) as db, db:
            vm_room.clear(db)

    def yield_room(self, host: str) -> None:
        """Drop the plan on the host an operator requested, before the request is placed."""
        with closing(self._connect()) as db, db:
            if vm_room.load(db, 0).plans.get(host):
                db.execute("DELETE FROM vm_room_plans WHERE host=?", (host,))

    def plan_room(self, rules, blocked: dict, offers: dict, now: int, *, complete: bool, pending=(),
                  launched=(), gone=()) -> dict:
        """Record what this tick plans ahead (``vm_room.update``), leaving hosts with a fairness turn alone."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            fair = db.execute("SELECT 1 FROM sqlite_schema WHERE name='fleet_fair_host'").fetchone()
            busy = vm_fairness.active_turns(db, now) if fair else {}
            return vm_room.update(db, rules, blocked, offers, now, complete=complete, pending=pending,
                                  launched=launched, busy=busy, gone=gone)

    def claim_charges(self) -> list:
        with closing(self._connect()) as db:
            return [dict(zip(("worker", "claim", "vcpus", "memory_mib"), row)) for row in _charges(db)]

    def headroom(self, host: HostCapacity) -> Resources:
        """What ``reserve`` would let a new lease use of this offer right now.

        The offer, less this controller's leases it has not charged and the
        host claims recorded for it: the same arithmetic ``reserve`` applies
        under its lock, so a plan made from it is one admission can keep.
        """
        with closing(self._connect()) as db:
            active = db.execute("SELECT resource_id, host, request FROM vm_leases WHERE phase != 'released'").fetchall()
            charges = [(worker, vcpus, memory) for worker, _, vcpus, memory in _charges(db)]
        return _claimed(_uncharged(host, active), host.host, charges)

    def bind_authority(self, authority: dict):
        """Refuse to use an existing state file with different resource owners."""
        identity = json.dumps(authority, sort_keys=True)
        with closing(self._connect()) as db, db:
            if self._initialize:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS vm_authority (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        identity TEXT NOT NULL
                    )
                """)
                db.execute("INSERT OR IGNORE INTO vm_authority VALUES (1, ?)", (identity,))
            saved = db.execute("SELECT identity FROM vm_authority WHERE singleton = 1").fetchone()
            if saved is None or saved[0] != identity:
                raise RuntimeError("host storage or Forgejo authority differs from this pilot state")

    @contextmanager
    def exclusive_execution(self, *, wait: bool = True):
        """Exclude every executor, for example while initializing the ledger."""
        with self.path.with_suffix(".lock").open("ab") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            yield

    @contextmanager
    def executor_session(self):
        """Fence managed executors from their first binding check through their final outcome."""
        with self.path.with_suffix(".lock").open("ab") as shared:
            fcntl.flock(shared.fileno(), fcntl.LOCK_SH)
            yield

    def _attempt_lock(self, repo: str, job_id: int, attempt: int) -> Path:
        locks = self.path.with_suffix(".locks")
        locks.mkdir(mode=0o700, exist_ok=True)
        name = hashlib.sha256(json.dumps([repo, job_id, attempt]).encode()).hexdigest()
        return locks / f"{name}.lock"

    @contextmanager
    def attempt_execution(self, repo: str, job_id: int, attempt: int, *, wait: bool = True):
        """Own one exact attempt's lease while other attempts run concurrently.

        Executors share the ledger-wide lock, so ``exclusive_execution`` still
        excludes all of them. The per-attempt lock is held from before the
        reservation until after its cleanup, so a reconciler that can take it
        knows the lease has no live executor.
        """
        flags = 0 if wait else fcntl.LOCK_NB
        with self.path.with_suffix(".lock").open("ab") as shared, \
                self._attempt_lock(repo, job_id, attempt).open("ab") as own:
            fcntl.flock(shared.fileno(), fcntl.LOCK_SH | flags)
            fcntl.flock(own.fileno(), fcntl.LOCK_EX | flags)
            yield

    def record_registration_intent(self, resource_id: str, *, now: float | None = None):
        with closing(self._connect()) as db, db:
            result = db.execute("""
                UPDATE vm_leases SET registration_attempted = 1
                WHERE resource_id = ? AND phase = 'reserved' AND registration_attempted = 0
            """, (resource_id,))
            if result.rowcount != 1:
                raise ValueError("registration already attempted or lease inactive")
            # When the POST was sent, so a reclaim can tell when its outcome is settled.
            db.execute(REGISTRATION_ATTEMPTS)
            db.execute("INSERT OR REPLACE INTO vm_registration_attempts VALUES (?, ?)",
                       (resource_id, int(time() if now is None else now)))

    def registration_settled(self, resource_id: str, *, now: float | None = None) -> bool:
        """Whether this lease's registration POST can no longer create a runner.

        Only the executor holding the attempt lock sends the POST, and a reclaim
        holds that lock, so the sender has returned or ended. Forgejo creates the
        runner inside that one request, which the client gives up on after its
        timeout; past ``REGISTRATION_SETTLE_SECONDS`` the request is over and a
        runner that is absent stays absent. A lease with no recorded time was
        attempted before the time was kept, long before this can run.
        """
        with closing(self._connect()) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' "
                              "AND name='vm_registration_attempts'").fetchone():
                return True
            row = db.execute("SELECT attempted_at FROM vm_registration_attempts WHERE resource_id = ?",
                             (resource_id,)).fetchone()
        if row is None:
            return True
        return (time() if now is None else now) - row[0] >= REGISTRATION_SETTLE_SECONDS

    def record_runner(self, resource_id: str, runner_id: int, runner_uuid: str):
        with closing(self._connect()) as db, db:
            result = db.execute("""
                UPDATE vm_leases SET runner_id = ?, runner_uuid = ?
                WHERE resource_id = ? AND phase IN ('reserved', 'reclaiming')
                    AND registration_attempted = 1 AND runner_id IS NULL
            """, (runner_id, runner_uuid, resource_id))
            if result.rowcount != 1:
                raise ValueError("registration identity cannot be recorded")

    _LEASE = """
        SELECT l.resource_id, l.host, l.phase, a.authority, l.request,
               l.registration_attempted, l.runner_id, l.runner_uuid
        FROM vm_leases l LEFT JOIN vm_executor_authorities a USING (resource_id)
    """

    @staticmethod
    def _lease(row):
        request = json.loads(row[4])
        return (Reservation(*row[:4]), request["job"]["repo"], request["repo_id"], *row[5:])

    def group_active(self, group: tuple) -> int:
        """How many leases of one placement group (see ``group_of``) still hold capacity."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT request FROM vm_leases WHERE phase != 'released'").fetchall()
        return sum(_in_group(request, group) for request, in rows)

    def active_leases(self) -> list:
        """Every lease that still holds capacity, oldest first."""
        with closing(self._connect()) as db:
            rows = db.execute(self._LEASE + " WHERE l.phase != 'released' ORDER BY l.rowid").fetchall()
        return [self._lease(row) for row in rows]

    def active(self):
        """The oldest lease that still holds capacity, or ``None``."""
        leases = self.active_leases()
        return leases[0] if leases else None

    def lease(self, resource_id: str):
        """The durable state of one lease that still holds capacity, or ``None``."""
        with closing(self._connect()) as db:
            row = db.execute(self._LEASE + " WHERE l.resource_id = ? AND l.phase != 'released'",
                             (resource_id,)).fetchone()
        return None if row is None else self._lease(row)

    def attempt_identity(self, resource_id: str) -> tuple[str, int, int]:
        """The (repository, job, attempt) whose execution lock guards a lease."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT repo, job_id, attempt FROM vm_leases WHERE resource_id = ?",
                             (resource_id,)).fetchone()
        if row is None:
            raise ValueError("unknown VM reservation")
        return row

    def active_evidence(self):
        with closing(self._connect()) as db:
            row = db.execute("SELECT request,host,phase FROM vm_leases WHERE phase != 'released' "
                             "ORDER BY rowid").fetchone()
        if row is None:
            return None
        request = json.loads(row[0])
        job = request["job"]
        return {key: job[key] for key in ("repo", "run_id", "job_id", "attempt")} | {
            "repo_id": request["repo_id"], "host": row[1], "phase": row[2]}

    def active_by_host(self) -> dict:
        """The resource IDs of this controller's active leases, by host."""
        held = {}
        with closing(self._connect()) as db:
            for resource_id, host in db.execute("SELECT resource_id, host FROM vm_leases WHERE phase != 'released'"):
                held.setdefault(host, set()).add(resource_id)
        return held

    def active_hosts(self) -> set:
        """Every host that holds an active lease, not only the oldest one's."""
        with closing(self._connect()) as db:
            return {host for (host,) in db.execute("SELECT host FROM vm_leases WHERE phase != 'released'")}

    def attempt_host(self, run_id: int, job_id: int, attempt: int) -> str | None:
        """The host of this attempt's active lease, or ``None``."""
        with closing(self._connect()) as db:
            for host, request in db.execute("SELECT host, request FROM vm_leases WHERE phase != 'released'"):
                job = json.loads(request)["job"]
                if (job["run_id"], job["job_id"], job["attempt"]) == (run_id, job_id, attempt):
                    return host
        return None

    def active_attempts(self) -> set:
        """``(repo, job_id, attempt)`` of every attempt whose lease still holds capacity."""
        with closing(self._connect()) as db:
            return set(db.execute("SELECT repo, job_id, attempt FROM vm_leases WHERE phase != 'released'"))

    def attempt_active(self, run_id: int, job_id: int, attempt: int) -> bool:
        return self.attempt_host(run_id, job_id, attempt) is not None

    def seen_attempt(self, repo: str, job_id: int, attempt: int, *, allow_deferral=False,
                     now: int | None = None) -> bool:
        with closing(self._connect()) as db:
            row = self._previous_attempt(db, repo, job_id, attempt, now=now)
            return row is not None and not (allow_deferral and row[4])

    @staticmethod
    def _previous_attempt(db, repo, job_id, attempt, *, now: int | None = None):
        """The attempt's lease row; ``retryable`` once a replacement it earned is due at ``now``."""
        untaken = ("""OR EXISTS (
                SELECT 1 FROM vm_untaken_replacements
                WHERE retired_resource_id = vm_leases.resource_id
            )""" if _has_table(db, "vm_untaken_replacements") else "")
        retries = ("""OR EXISTS (
                SELECT 1 FROM vm_untaken_retries
                WHERE retired_resource_id = vm_leases.resource_id AND not_before <= :now
            )""" if _has_table(db, "vm_untaken_retries") else "")
        declined = ("""OR EXISTS (
                SELECT 1 FROM vm_capacity_retries
                WHERE retired_resource_id = vm_leases.resource_id AND not_before <= :now
            )""" if _has_table(db, "vm_capacity_retries") else "")
        return db.execute(f"""
            SELECT request, resource_id, host, phase, (EXISTS (
                SELECT 1 FROM vm_admission_deferrals
                WHERE retired_resource_id = vm_leases.resource_id
            ) {untaken} {retries} {declined}) AS retryable, (SELECT authority FROM vm_executor_authorities
                              WHERE resource_id = vm_leases.resource_id)
            FROM vm_leases
            WHERE repo = :repo AND job_id = :job_id AND attempt = :attempt
        """, {"repo": repo, "job_id": job_id, "attempt": attempt,
              "now": int(time()) if now is None else now}).fetchone()

    def record_admission_deferral(self, resource_id: str, *, no_room=False, now: int | None = None) -> bool:
        """Return whether this lease's attempt may be placed again.

        One replacement per attempt is due at once. After it, only a worker
        that declined for lack of room (``no_room``) earns more, each after
        CAPACITY_BACKOFF_SECONDS. The retired ID remains recorded, so duplicate
        wakeups cannot create more replacements.
        """
        now = int(time()) if now is None else now
        unregistered = "FROM vm_leases WHERE resource_id = ? AND phase = 'released' AND registration_attempted = 0"
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("INSERT OR IGNORE INTO vm_admission_deferrals "
                          f"SELECT repo, job_id, attempt, resource_id {unregistered}", (resource_id,)).rowcount == 1:
                return True
            if not no_room or db.execute("SELECT 1 FROM vm_admission_deferrals WHERE retired_resource_id = ?",
                                         (resource_id,)).fetchone():
                return False
            db.execute(CAPACITY_RETRIES)
            return db.execute("INSERT OR IGNORE INTO vm_capacity_retries "
                              f"SELECT resource_id, repo, job_id, attempt, ? {unregistered}",
                              (now + CAPACITY_BACKOFF_SECONDS, resource_id)).rowcount == 1

    def record_untaken_attempt(self, resource_id: str, *, now: int | None = None) -> bool:
        """Return whether a released lease's attempt may be placed again: its VM never took it.

        The caller has verified, after the lease's runner registration was
        removed (so it can no longer take the job), that Forgejo still holds
        the exact attempt waiting with no task. The first replacement is due at
        once and each later one after a backoff that doubles; past
        ``MAX_UNTAKEN_REPLACEMENTS`` the attempt stays served. A duplicate call
        for the same retired lease records nothing more.
        """
        now = int(time()) if now is None else now
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(UNTAKEN_RETRIES)
            row = db.execute("SELECT repo, job_id, attempt, host FROM vm_leases "
                             "WHERE resource_id = ? AND phase = 'released'", (resource_id,)).fetchone()
            if row is None:
                return False
            repo, job_id, attempt, host = row
            if db.execute("SELECT 1 FROM vm_untaken_retries WHERE retired_resource_id = ?",
                          (resource_id,)).fetchone() or (
                    _has_table(db, "vm_untaken_replacements") and db.execute(
                        "SELECT 1 FROM vm_untaken_replacements WHERE retired_resource_id = ?",
                        (resource_id,)).fetchone()):
                # Already recorded (here or in the legacy table): nothing more is spent.
                return True
            spent = _untaken_vms(db, repo, job_id, attempt)
            if spent >= MAX_UNTAKEN_REPLACEMENTS:
                return False
            db.execute("INSERT INTO vm_untaken_retries VALUES (?,?,?,?,?,?)",
                       (resource_id, repo, job_id, attempt, host, now + (UNTAKEN_BACKOFF_SECONDS * 2 ** (spent - 1) if spent else 0)))
            return True

    @staticmethod
    def _spent_lease(db, repo, job_id, attempt):
        """``(resource ID, host)`` of the released lease that used the last untaken replacement, or ``None``."""
        if not _has_table(db, "vm_untaken_retries"):
            return None
        row = db.execute("SELECT resource_id, host FROM vm_leases WHERE repo=? AND job_id=? AND attempt=? "
                         "AND phase='released'", (repo, job_id, attempt)).fetchone()
        if row is None or _untaken_vms(db, repo, job_id, attempt) < MAX_UNTAKEN_REPLACEMENTS:
            return None
        for table in ("vm_untaken_retries", "vm_untaken_replacements", "vm_admission_deferrals",
                      "vm_capacity_retries"):
            if _has_table(db, table) and db.execute(
                    f"SELECT 1 FROM {table} WHERE retired_resource_id=?", (row[0],)).fetchone():
                return None  # it earned another placement, due now or later
        return row

    def untaken_spent(self, repo: str, job_id: int, attempt: int) -> bool:
        """Whether the attempt stopped at the untaken limit and may still prove its run was waiting."""
        with closing(self._connect()) as db:
            return (self._spent_lease(db, repo, job_id, attempt) is not None
                    and not self._renewal_used(db, repo, job_id, attempt))

    @staticmethod
    def _renewal_used(db, repo, job_id, attempt) -> bool:
        """Whether the attempt was renewed (``excused`` is then set, whatever its state since) or stopped for good."""
        return _has_table(db, "vm_group_waits") and db.execute(
            "SELECT 1 FROM vm_group_waits WHERE repo=? AND job_id=? AND attempt=? "
            "AND (excused>0 OR state IN ('renewed','stopped'))", (repo, job_id, attempt)).fetchone() is not None

    def renew_untaken(self, repo: str, job_id: int, attempt: int, *, now: int) -> bool:
        """Place a spent attempt again with a whole untaken budget, once: its run had waited in its group.

        The caller has verified that, and that the run waits no more.
        """
        key = repo, job_id, attempt
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(GROUP_WAITS)
            lease = self._spent_lease(db, *key)
            if lease is None or self._renewal_used(db, *key):
                return False
            db.execute("INSERT INTO vm_untaken_retries VALUES (?,?,?,?,?,?)", (lease[0], *key, lease[1], now))
            db.execute("INSERT OR REPLACE INTO vm_group_waits VALUES (?,?,?,'renewed',?,?)",
                       (*key, now, _untaken_vms(db, *key)))
            return True

    def group_wait(self, repo: str, job_id: int, attempt: int) -> tuple[str, int] | None:
        """``(state, check_after)`` of the attempt's concurrency group wait, or ``None``."""
        with closing(self._connect()) as db:
            if not _has_table(db, "vm_group_waits"):
                return None
            return db.execute("SELECT state, check_after FROM vm_group_waits WHERE repo=? AND job_id=? AND attempt=?",
                              (repo, job_id, attempt)).fetchone()

    def record_group_wait(self, repo: str, job_id: int, attempt: int, state: str, check_after: int) -> bool:
        """Record the attempt's state; return whether this is its first one. ``stopped`` is final."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(GROUP_WAITS)
            first = db.execute("INSERT OR IGNORE INTO vm_group_waits VALUES (?,?,?,?,?,0)",
                               (repo, job_id, attempt, state, check_after)).rowcount == 1
            if not first:
                db.execute("UPDATE vm_group_waits SET state=?, check_after=? WHERE repo=? AND job_id=? AND attempt=? "
                           "AND state!='stopped'", (state, check_after, repo, job_id, attempt))
            return first

    def group_early(self, repo: str, job_id: int, attempt: int) -> int | None:
        """``until`` of an attempt whose VMs may have started before its run's turn, or ``None``."""
        with closing(self._connect()) as db:
            if not _has_table(db, "vm_group_early"):
                return None
            row = db.execute("SELECT until FROM vm_group_early WHERE repo=? AND job_id=? AND attempt=?",
                             (repo, job_id, attempt)).fetchone()
        return row and row[0]

    def record_group_early(self, repo: str, job_id: int, attempt: int, until: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute(GROUP_EARLY)
            db.execute("INSERT OR REPLACE INTO vm_group_early VALUES (?,?,?,?)", (repo, job_id, attempt, until))

    def record_refusal(self, repo: str, job_id: int, reason: str) -> bool:
        """Record why a waiting job was refused; return whether this is new."""
        key = repo, job_id, reason
        with closing(self._connect()) as db, db:
            if _has_table(db, "vm_refusals") and db.execute(
                    "SELECT 1 FROM vm_refusals WHERE repo=? AND job_id=? AND reason=?", key).fetchone():
                return False  # every later tick: no write
            db.execute(REFUSALS)
            return db.execute("INSERT OR IGNORE INTO vm_refusals VALUES (?,?,?)", key).rowcount == 1

    def workflow_group(self, repo: str, commit: str, workflow: str) -> tuple[str | None, bool] | None:
        """The concurrency group recorded for one commit's workflow file, or ``None`` when it was not read yet."""
        with closing(self._connect()) as db:
            if not _has_table(db, "vm_workflow_groups"):
                return None
            row = db.execute("SELECT group_name, queues FROM vm_workflow_groups WHERE repo=? AND commit_sha=? "
                             "AND workflow=?", (repo, commit, workflow)).fetchone()
        return None if row is None else (row[0], bool(row[1]))

    def record_workflow_group(self, repo: str, commit: str, workflow: str, group: str | None, queues: bool) -> None:
        with closing(self._connect()) as db, db:
            db.execute(WORKFLOW_GROUPS)
            db.execute("INSERT OR IGNORE INTO vm_workflow_groups VALUES (?,?,?,?,?)",
                       (repo, commit, workflow, group, int(queues)))

    def released_request(self, resource_id: str) -> dict | None:
        """The stored request of a released lease, or ``None``."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT request FROM vm_leases WHERE resource_id = ? AND phase = 'released'",
                             (resource_id,)).fetchone()
        return None if row is None else json.loads(row[0])

    def reserve(self, attempt: QueuedAttempt, image_sha256: str, resources: Resources,
                hosts: list[HostCapacity], *, now: int, allow_deferral=False, managed=False,
                max_active: int = 1, trust: dict | None = None,
                group_limit: tuple[tuple, int] | None = None,
                keep_free: int = 0, host_mode: bool = False, require_turn: bool = False,
                admission_clock=None, uncapped_container: bool = False) -> tuple[Reservation, bool]:
        """Return the reservation and whether this caller won its creation.

        Admission is atomic across controller processes. It stops at
        ``max_active`` concurrent leases and charges each host for this
        controller's leases that its offer did not already account for.
        ``group_limit`` (``(repo, workflow, label), limit``, or ``(repo, label)``
        for a label class) also stops one
        placement group at its own limit, and ``keep_free`` leaves that many
        fleet slots unused (a background lease keeps the last one for CI).
        """
        if type(max_active) is not int or not 1 <= max_active <= MAX_ACTIVE_LEASES:
            raise ValueError(f"the lease limit must be between 1 and {MAX_ACTIVE_LEASES}")
        if keep_free not in (0, 1) or keep_free >= max_active:
            raise ValueError("a reservation keeps at most one slot free, below the fleet limit")
        if group_limit is not None:
            group, group_max = group_limit
            if type(group_max) is not int or not 1 <= group_max <= MAX_ACTIVE_LEASES:
                raise ValueError(f"a group lease limit must be between 1 and {MAX_ACTIVE_LEASES}")
            if len(group) not in (2, 3) or tuple(group) != group_of(attempt.job, group):
                raise ValueError("the group limit belongs to another placement group")
        if not re.fullmatch(r"[0-9a-f]{64}", image_sha256):
            raise ValueError("expected a pinned toolchain image")
        if not all(resources.amounts):
            raise ValueError("reservations must charge CPU, memory and disk")
        job = attempt.job
        request = {
            "job": asdict(job), "repo_id": attempt.repo_id, "handle_sha256": attempt.handle_sha256,
            "image_sha256": image_sha256, "resources": asdict(resources),
        }
        if host_mode:
            request["host_mode"] = True
        if uncapped_container:
            # Bound like host mode, so the attempt cannot come back capped.
            request["uncapped_container"] = True
        if trust is not None:
            # Evidence of which reviewed content map admitted this exact commit.
            request["trust"] = {"version": trust["version"], "hash": trust["hash"], "commit": job.commit}
        request = json.dumps(request, sort_keys=True)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if admission_clock is not None:
                now = int(admission_clock())
            enrolled = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='fleet_scheduler'").fetchone()
            if bool(enrolled) != managed:
                raise CapacityUnavailable("lease admission must use the enrolled controller mode")
            row = self._previous_attempt(db, job.repo, job.job_id, job.attempt, now=now)
            if row:
                if row[0] != request and not (allow_deferral and row[4]
                                              and _attempt_identity(row[0]) == _attempt_identity(request)):
                    # A replaced attempt is placed afresh: it may come back at
                    # a new size, image or reviewed content (all re-checked by
                    # this placement), but never as another Forgejo attempt.
                    raise ValueError("the reviewed attempt already has a different reservation")
                if not allow_deferral or not row[4]:
                    return Reservation(*row[1:4], row[5]), False
            if max_active > 1 and db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='index' AND name='vm_single_active_slot'").fetchone():
                raise ValueError("this ledger still enforces one lease; run reconcile once to migrate it")
            active = db.execute(
                "SELECT resource_id, host, request FROM vm_leases WHERE phase != 'released'").fetchall()
            if len(active) >= max_active:
                raise CapacityUnavailable("the configured lease limit is reached")
            if len(active) + keep_free >= max_active:
                raise CapacityUnavailable("the fleet's last lease slot is kept for CI")
            if group_limit is not None and sum(
                    _in_group(request, group_limit[0]) for _, _, request in active) >= group_limit[1]:
                raise CapacityUnavailable("the placement policy's own lease limit is reached")
            charges = [(worker, vcpus, memory) for worker, _, vcpus, memory in _charges(db)]
            # A worker the collector cordons takes no new lease (its running ones are untouched).
            cordoned = _cordoned(db) if managed else {}
            fair = managed and db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='fleet_fair_host'").fetchone()
            if fair:
                vm_fairness.expire(db, now)
            turns = vm_fairness.active_turns(db, now) if fair else {}
            key = vm_fairness.fingerprint(attempt) if turns or require_turn else None
            candidates = []
            # An occupied host may take a turn too: its offer, less every lease
            # it has not yet charged, must still fit, and the owner re-checks
            # its own headroom under its admission lock before staging.
            for host in hosts:
                holder = turns.get(host.host)
                if require_turn and (not keep_free or holder != key):
                    continue
                if holder is not None and holder != key:
                    continue
                if now >= host.valid_until or host.host in cordoned:
                    continue
                available = _claimed(_uncharged(host, active), host.host, charges)
                if resources.fits(available):
                    candidates.append(HostCapacity(host.host, host.valid_until, available,
                                                   host.authority, host.accounted, host.tier))
            if not candidates:
                raise CapacityUnavailable("no current host budget fits the reviewed profile")
            if managed:
                room = vm_room.load(db, now)
                candidates = [host for host in candidates
                              if room.admits(host.host, job, resources.amounts, host.available.amounts)]
                if not candidates:
                    raise CapacityUnavailable("the only room is planned for a waiting job")
            if row:
                candidates = _replacement_candidates(
                    candidates, _failed_hosts(db, job.repo, job.job_id, job.attempt) | {row[2]},
                    holds_turn=key is not None and key in turns.values())
            selected = min(candidates, key=lambda host: capacity_rank(host, background=bool(keep_free)))
            reservation = Reservation("ci-vm-" + uuid4().hex, selected.host, "reserved",
                                      selected.authority)
            if managed:
                state = db.execute("SELECT hosts FROM fleet_scheduler WHERE singleton=1").fetchone()
                flags = json.loads(state[0]).get(selected.host) if state else None
                if not flags or not flags["enrolled"] or not flags["enabled"] or flags["drain"]:
                    raise CapacityUnavailable("worker admission changed before reservation")
                db.execute("INSERT INTO fleet_scheduler_admission VALUES (?,?)",
                           (reservation.resource_id, reservation.host))
            if row:
                # The request is rewritten too: a deferred attempt may return at
                # an edited size, and every later charge reads the stored one.
                # An attempt whose earlier VM registered a runner but never took
                # it starts again without that runner's (removed) identity.
                db.execute("""
                    UPDATE vm_leases SET resource_id = ?, host = ?, phase = 'reserved', request = ?,
                        registration_attempted = 0, runner_id = NULL, runner_uuid = NULL
                    WHERE repo = ? AND job_id = ? AND attempt = ?
                """, (reservation.resource_id, reservation.host, request, job.repo, job.job_id, job.attempt))
            else:
                db.execute("""
                    INSERT INTO vm_leases (repo, job_id, attempt, request, resource_id, host, phase)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (job.repo, job.job_id, job.attempt, request,
                      reservation.resource_id, reservation.host, reservation.phase))
            if selected.authority is not None:
                db.execute("INSERT INTO vm_executor_authorities VALUES (?, ?)",
                           (reservation.resource_id, selected.authority))
            if fair:
                if selected.host in turns:
                    db.execute("UPDATE fleet_fair_host SET attempt=NULL,outcome='reserved',foreground_due=1 WHERE host=?",
                               (selected.host,))
                elif not keep_free:
                    db.execute("UPDATE fleet_fair_host SET outcome='foreground_served',foreground_due=0 WHERE host=? AND foreground_due=1",
                               (selected.host,))
            if managed:
                db.execute("DELETE FROM fleet_scheduler_admission WHERE resource_id=?", (reservation.resource_id,))
            return reservation, True

    def reclaim(self, resource_id: str) -> Reservation:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                UPDATE vm_leases SET phase = 'reclaiming'
                WHERE resource_id = ? AND phase = 'reserved'
            """, (resource_id,))
            row = db.execute("""
                SELECT l.resource_id, l.host, l.phase, a.authority
                FROM vm_leases l LEFT JOIN vm_executor_authorities a USING (resource_id)
                WHERE l.resource_id = ?
            """, (resource_id,)).fetchone()
            if row is None:
                raise ValueError("unknown VM reservation")
            return Reservation(*row)

    def release(self, resource_id: str, *, host: str, vm_absent: bool, disk_absent: bool,
                relay_absent: bool, registration_absent: bool):
        """Consume cleanup observations from the owning host and Forgejo."""
        if not all(proof is True for proof in (vm_absent, disk_absent, relay_absent, registration_absent)):
            raise ValueError("every per-job resource must be verified absent")
        with closing(self._connect()) as db, db:
            result = db.execute("""
                UPDATE vm_leases SET phase = 'released'
                WHERE resource_id = ? AND host = ? AND phase IN ('reclaiming', 'released')
            """, (resource_id, host))
            if result.rowcount != 1:
                raise ValueError("reservation ownership or cleanup phase differs")
            if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' "
                          "AND name='vm_registration_attempts'").fetchone():
                db.execute("DELETE FROM vm_registration_attempts WHERE resource_id = ?", (resource_id,))
