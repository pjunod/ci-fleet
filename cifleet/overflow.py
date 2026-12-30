"""AWS overflow scaler: cloud VMs for plurx CI queues, only while jobs wait.

The design and its reasons are in docs/OPERATIONS.md. The shape of this module:

* `decide()` is pure. Given the ledger, the AWS fleet, the forge runners and the
  waiting jobs, it returns the actions for one tick. Every rule (launch, drain,
  delete, terminate, ceiling, breaker, reconcile) lives there and is unit-tested.
* `Ledger` is the durable record on host3: one row per VM with its launch and
  terminate times, plus the pause flag and first-seen times of waiting jobs.
  The monthly VM-hour ceiling is counted from it, never from AWS, because
  DescribeInstances forgets terminated instances within an hour.
* `Scaler` gathers inputs, calls `decide()`, and carries the actions out
  through the forge API, EC2 and SSH over the tunnel. It heartbeats every VM
  first, before anything that can fail or block, so a forge or AWS outage
  never starves the VMs' dead-man timers while the scaler is alive.

Nothing here retries jobs. Heavy and archive run on demand, so spot cannot end
their jobs. A general job lost to a spot interruption fails, and is rerun the
way any failed job is (docs/OPERATIONS.md, non-goals).
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

NAME_PREFIX = "gha-cloud-overflow-"
INTERRUPT_CODES = ("marked-for-termination", "marked-for-stop", "instance-terminated-by-price",
                   "instance-terminated-by-service", "instance-terminated-no-capacity")
GONE_STATES = ("shutting-down", "terminated", "stopping", "stopped")
IMMEDIATE_DRAINS = ("drain --now", "orphan")
SPOT_DRAIN_S = 180          # AWS gives two minutes; after that the instance is gone anyway
MISSING_GRACE_S = 180       # EC2 is eventually consistent: a fresh instance can be absent from a describe
MAX_PREPARE_FAILURES = 3
BREAKER_FAILED_VMS = 3      # this many VMs closed without ever becoming ready ...
BREAKER_WINDOW_S = 7200     # ... within this window stops launches until it passes
LAUNCH_BACKOFF_S = 600      # after every market refused
LAUNCH_ERROR_RETRY_S = 180  # after a launch call failed any other way, whatever the pool's own spacing
EVENT_DEDUPE_S = 600

# The heavy ladder is on demand only, by type preference. Heavy jobs run for a long time, so a spot
# reclaim costs the whole job: 3 of 3 heavy spot VMs were reclaimed 11-17 min in (2026-11-23/24,
# docs/OPERATIONS.md, "Markets"). All three shapes have 4 physical cores and >= 32 GiB; none is a
# 4-vCPU SMT type (docs/OPERATIONS.md, "Contract").
MARKETS = (("r7a.xlarge", False), ("r6a.xlarge", False), ("m7a.2xlarge", False))
# The general pool: 4 vCPU / 16 GiB. General jobs set their own --memory 7g --cpus 3 container bounds;
# 8 GiB would leave too little for the OS, Docker and the runner beside a 7 GiB job.
GENERAL_MARKETS = (("m7a.xlarge", True), ("m7a.xlarge", False))  # 4 physical cores; no SMT fallback
# The archive pool builds plurx's Rust unit test archive: one 16-core, 64 GiB VM per build, on demand for
# the same reason as heavy (a reclaim costs the whole build, and every test of the run waits on it).
# Measured with 16 Cargo jobs: 10 to 11.5 min cold, 23 to 25.4 GiB of anonymous memory
# (docs/OPERATIONS.md, "Pools").
ARCHIVE_MARKETS = (("m7a.4xlarge", False),)
DEFAULT_MARKETS = {"heavy": MARKETS, "general": GENERAL_MARKETS, "archive": ARCHIVE_MARKETS}
# What a pool's name fixes besides its shapes. An archive VM exists for one job that is already queued:
# it launches without the wait, takes that job, and is drained as soon as it has it (`one_job`), so it
# ends with the job. One that never gets a job (its job was cancelled) goes after a short idle limit.
POOL_RULES = {"archive": {"wait_threshold_s": 0, "launch_spacing_s": 0, "idle_limit_s": 300, "one_job": True}}
ONE_JOB_DRAIN = "one job"
# Every type the IAM policy allows (deploy/overflow/iam-policy.json); a pool may use no other.
ALLOWED_TYPES = frozenset(t for markets in DEFAULT_MARKETS.values() for t, _ in markets)


@dataclass(frozen=True)
class Pool:
    """One kind of overflow slot: the labels its runners carry, the shapes it launches, how many at once.

    The VM side picks its runner config by pool name (deploy/overflow/vm/config*.yml.template), so only
    the names in DEFAULT_MARKETS exist. Pools must not overlap: a job belongs to the first pool whose
    labels cover every label it asks for.
    """
    name: str
    labels: tuple[str, ...]
    markets: tuple[tuple[str, bool], ...]
    max_vms: int
    # exact: a job must ask for exactly these labels. General's labels are generic (self-hosted, lab, ...),
    # so a subset such as [self-hosted] must not be sent to AWS; heavy's are specific, so a subset is fine.
    exact: bool = False
    # Heavy and general take the config's three timings; POOL_RULES sets the archive pool's.
    wait_threshold_s: int = 600
    launch_spacing_s: int = 180
    idle_limit_s: int = 1200
    # one_job: the VM is drained once its runner has a job, so it runs that job and is terminated. Its
    # draining VMs still count against max_vms, because each one is a build in progress.
    one_job: bool = False
    # A pool's own monthly VM-hour ceiling (config `monthly_ceiling_vm_hours` on the pool). With one, the
    # pool's hours count against it and not against the shared ceiling, so neither side can spend the
    # other's budget. None: the pool shares the config's ceiling, as heavy and general do.
    ceiling_vm_hours: float | None = None


@dataclass(frozen=True)
class Config:
    forge_url: str = ""
    repo: str = ""
    labels: tuple[str, ...] = ("ci-nonvoter-heavy-amd64", "ci-nonvoter-compile-amd64")
    region: str = "us-east-1"
    launch_template_id: str = ""
    # One template version per zone (each names its own subnet). Every rung of a pool's market ladder
    # tries each zone before the next rung: spot capacity runs out per zone, not per region.
    launch_template_versions: tuple[str, ...] = ("$Default",)
    max_vms: int = 4
    wait_threshold_s: int = 600
    launch_spacing_s: int = 180
    idle_limit_s: int = 1200
    prepare_deadline_s: int = 900
    max_lifetime_s: int = 8 * 3600
    # A drain waits for the running job: up to the runner's 3 h job timeout plus margin. Spot
    # interruptions use SPOT_DRAIN_S instead. The VM's own hard lifetime (11 h 10 min) still applies.
    drain_wait_s: int = 3 * 3600 + 900
    monthly_ceiling_vm_hours: float = 400.0
    ledger: str = "/var/lib/ci-overflow/overflow.db"
    ssh_key: str = "/etc/ci-overflow/ssh-key"
    ssh_user: str = "scaler"
    known_hosts_dir: str = "/var/lib/ci-overflow/known-hosts"
    runner_binary: str = "/usr/local/bin/forgejo-runner-13.2.0"
    images: tuple[str, ...] = ()
    mirror: str = ""
    mirror_ready: str = "/var/lib/ci-overflow/mirror/ready"
    tick_s: int = 30
    # The console's read-only view (status_document): a systemd RuntimeDirectory, so a stopped scaler leaves none.
    status_path: str = "/run/ci-fleet-overflow/status.json"
    # Extra pools beside heavy, e.g. [{"name": "general", "labels": [...], "max_vms": 3}]. The heavy pool is
    # always `labels` / `max_vms` above, so an existing config keeps its meaning.
    pools: tuple = ()

    def pool_list(self) -> list[Pool]:
        timing = {"wait_threshold_s": self.wait_threshold_s, "launch_spacing_s": self.launch_spacing_s,
                  "idle_limit_s": self.idle_limit_s}
        pools = [Pool("heavy", tuple(self.labels), MARKETS, self.max_vms, **timing)]
        for raw in self.pools:
            pools.append(Pool(raw["name"], tuple(raw["labels"]),
                              tuple((t, bool(spot)) for t, spot in raw.get("markets", DEFAULT_MARKETS[raw["name"]])),
                              int(raw.get("max_vms", 2)), exact=True, ceiling_vm_hours=raw.get("monthly_ceiling_vm_hours"),
                              **{**timing, **POOL_RULES.get(raw["name"], {})}))
        return pools

    def pool(self, name: str) -> Pool:
        for pool in self.pool_list():
            if pool.name == name:
                return pool
        raise KeyError(name)

    def pool_of_type(self, instance_type: str) -> str:
        """The pool an instance the ledger never recorded belongs to: the only one that launches its
        type, else heavy. Its hours then count against the right ceiling."""
        names = [pool.name for pool in self.pool_list() if any(t == instance_type for t, _ in pool.markets)]
        return names[0] if len(names) == 1 else "heavy"

    @classmethod
    def load(cls, path: str) -> "Config":
        raw = json.loads(Path(path).read_text())
        unknown = sorted(set(raw) - set(cls.__dataclass_fields__))
        if unknown:
            raise ValueError(f"unknown overflow config keys: {unknown}")
        for key in ("labels", "images", "launch_template_versions"):
            if key in raw:
                raw[key] = tuple(raw[key])
        config = cls(**raw)
        if not config.forge_url or not config.repo:
            raise ValueError("forge_url and repo are required")
        if not config.launch_template_id:
            raise ValueError("launch_template_id is required")
        versions = config.launch_template_versions
        if not versions or len(set(versions)) != len(versions) or not all(
                v == "$Default" or (isinstance(v, str) and v.isascii() and v.isdecimal() and v != "0")
                for v in versions):
            raise ValueError("launch_template_versions: a non-empty list of version numbers (or \"$Default\")")
        if not 1 <= config.max_vms <= 8:
            raise ValueError("max_vms must be 1..8")
        if not config.images or any("@sha256:" not in image for image in config.images):
            raise ValueError("images must be a non-empty list of digest references (name@sha256:...)")
        if not re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3}){3}:[0-9]{2,5}", config.mirror):
            raise ValueError("mirror must be the edge mirror's VPC ip:port")
        config = cls(**{**config.__dict__, "pools": tuple(dict(p) for p in config.pools)})
        names, seen = set(), set()
        for extra in config.pools:
            if not isinstance(extra, dict) or set(extra) - {"name", "labels", "markets", "max_vms",
                                                            "monthly_ceiling_vm_hours"}:
                raise ValueError("a pool is {name, labels, markets?, max_vms?, monthly_ceiling_vm_hours?}")
            if extra.get("name") not in DEFAULT_MARKETS or extra["name"] == "heavy" or extra["name"] in names:
                raise ValueError(f"extra pools must be unique and one of {sorted(set(DEFAULT_MARKETS) - {'heavy'})}")
            labels = extra.get("labels")
            if not isinstance(labels, list) or not labels or not all(isinstance(x, str) and x for x in labels):
                raise ValueError(f"pool {extra['name']}: labels must be a non-empty list of names")
            markets = extra.get("markets", [])
            if not isinstance(markets, list) or not all(
                    isinstance(m, list) and len(m) == 2 and isinstance(m[0], str) and isinstance(m[1], bool)
                    for m in markets):
                raise ValueError(f"pool {extra['name']}: markets must be [[type, spot], ...]")
            if POOL_RULES.get(extra["name"], {}).get("one_job") and not (
                    {tuple(m) for m in markets} <= set(DEFAULT_MARKETS[extra["name"]])):
                # Its VM-side slice and the job's container bounds are sized for this one shape.
                raise ValueError(f"pool {extra['name']}: markets are fixed at "
                                 f"{[list(m) for m in DEFAULT_MARKETS[extra['name']]]}")
            if "max_vms" in extra and (not isinstance(extra["max_vms"], int) or isinstance(extra["max_vms"], bool)):
                raise ValueError(f"pool {extra['name']}: max_vms must be an integer")
            own = extra.get("monthly_ceiling_vm_hours", 1)
            if isinstance(own, bool) or not isinstance(own, (int, float)) or not 0 < own <= 2000:
                raise ValueError(f"pool {extra['name']}: monthly_ceiling_vm_hours must be a number in (0, 2000]")
            names.add(extra["name"])
        for pool in config.pool_list():
            if not pool.labels or not 1 <= pool.max_vms <= 8:
                raise ValueError(f"pool {pool.name}: labels required, max_vms 1..8")
            if set(pool.labels) & seen:
                raise ValueError(f"pool {pool.name}: labels overlap another pool")
            seen |= set(pool.labels)
            bad = {t for t, _ in pool.markets} - ALLOWED_TYPES
            if bad:
                raise ValueError(f"pool {pool.name}: instance types {sorted(bad)} are not in the IAM policy")
        return config


# -- ledger ------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS vms (
  instance_id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL, spot INTEGER NOT NULL,
  launched REAL NOT NULL, terminated REAL, phase TEXT NOT NULL, private_ip TEXT,
  runner_id INTEGER, prepared REAL, idle_since REAL, drain_reason TEXT, drain_started REAL,
  missing_since REAL, prepare_failures INTEGER NOT NULL DEFAULT 0, pool TEXT NOT NULL DEFAULT 'heavy',
  zone TEXT);
CREATE TABLE IF NOT EXISTS events (at REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS waiting (job_id INTEGER PRIMARY KEY, first_seen REAL NOT NULL);
"""
VM_FIELDS = {"phase", "private_ip", "runner_id", "prepared", "idle_since", "drain_reason", "drain_started",
             "terminated", "missing_since", "prepare_failures", "zone"}


class Ledger:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        # A ledger from before pools: vms gains a pool column. Older code names its vms columns on insert,
        # so a rollback still works; `waiting` keeps its two columns for the same reason (the pool of a
        # waiting job is worked out afresh every tick).
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(vms)")}
        if "pool" not in columns:
            self.db.execute("ALTER TABLE vms ADD COLUMN pool TEXT NOT NULL DEFAULT 'heavy'")
        if "zone" not in columns:  # a ledger from before zones were recorded: its rows keep an unknown zone
            self.db.execute("ALTER TABLE vms ADD COLUMN zone TEXT")

    def close(self) -> None:
        self.db.close()

    def open_vms(self) -> list[dict]:
        return [dict(row) for row in self.db.execute("SELECT * FROM vms WHERE phase != 'closed' ORDER BY launched")]

    def vm(self, instance_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM vms WHERE instance_id = ?", (instance_id,)).fetchone()
        return dict(row) if row else None

    def known(self) -> set[str]:
        return {row[0] for row in self.db.execute("SELECT instance_id FROM vms")}

    def closed(self) -> set[str]:
        return {row[0] for row in self.db.execute("SELECT instance_id FROM vms WHERE phase = 'closed'")}

    def add(self, *, instance_id: str, name: str, type_: str, spot: bool, now: float, pool: str = "heavy",
            zone: str | None = None) -> None:
        self.db.execute("INSERT INTO vms (instance_id, name, type, spot, launched, phase, pool, zone) "
                        "VALUES (?,?,?,?,?,?,?,?)", (instance_id, name, type_, int(spot), now, "launched", pool, zone))

    def adopt(self, *, instance_id: str, type_: str, spot: bool, launched: float, now: float,
              pool: str = "heavy") -> None:
        """An instance AWS runs that the ledger lacks or closed: count it from its real launch and end it."""
        if self.vm(instance_id):
            self.update(instance_id, phase="draining", terminated=None, drain_reason="orphan", drain_started=now)
        else:
            self.db.execute("INSERT INTO vms (instance_id, name, type, spot, launched, phase, drain_reason, "
                            "drain_started, pool) VALUES (?,?,?,?,?,?,?,?,?)",
                            (instance_id, NAME_PREFIX + instance_id, type_, int(spot), launched, "draining",
                             "orphan", now, pool))

    def update(self, instance_id: str, **fields) -> None:
        if not fields:
            return
        bad = set(fields) - VM_FIELDS
        if bad:
            raise ValueError(f"not ledger fields: {sorted(bad)}")
        sets = ", ".join(f"{name} = ?" for name in fields)
        self.db.execute(f"UPDATE vms SET {sets} WHERE instance_id = ?", (*fields.values(), instance_id))

    def month_hours(self, now: float) -> float:
        start = month_start(now)
        total = 0.0
        for launched, terminated in self.db.execute(
                "SELECT launched, terminated FROM vms WHERE terminated IS NULL OR terminated > ?", (start,)):
            total += max(0.0, (terminated or now) - max(launched, start))
        return total / 3600

    def month_by_shape(self, now: float) -> list[dict]:
        """This month's VM-hours split by pool and shape, the inputs of a cost estimate; sums to month_hours()."""
        start, shapes = month_start(now), {}
        for row in self.db.execute("SELECT pool, type, spot, launched, terminated FROM vms "
                                   "WHERE terminated IS NULL OR terminated > ?", (start,)):
            key = (row["pool"], row["type"], bool(row["spot"]))
            shapes[key] = shapes.get(key, 0.0) + max(0.0, (row["terminated"] or now) - max(row["launched"], start))
        return [{"pool": pool, "type": type_, "spot": spot, "vm_hours": seconds / 3600}
                for (pool, type_, spot), seconds in sorted(shapes.items())]

    def month_by_pool(self, now: float) -> dict[str, float]:
        """This month's VM-hours per pool: what a pool with its own ceiling is held to."""
        pools: dict[str, float] = {}
        for shape in self.month_by_shape(now):
            pools[shape["pool"]] = pools.get(shape["pool"], 0.0) + shape["vm_hours"]
        return pools

    def closed_since(self, since: float, limit: int) -> list[dict]:
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM vms WHERE phase = 'closed' AND terminated >= ? ORDER BY terminated DESC LIMIT ?",
            (since, limit))]

    def recent_failed(self, now: float) -> int:
        """VMs that closed without ever becoming ready, recently: the launch breaker's input."""
        return self.db.execute("SELECT COUNT(*) FROM vms WHERE phase = 'closed' AND prepared IS NULL "
                               "AND launched >= ? AND (drain_reason IS NULL OR drain_reason LIKE 'not prepared%' "
                               "OR drain_reason LIKE 'prepare failed%')", (now - BREAKER_WINDOW_S,)).fetchone()[0]

    def last_launch(self, pool: str = "heavy") -> float:
        row = self.db.execute("SELECT MAX(launched) FROM vms WHERE pool = ?", (pool,)).fetchone()
        legacy = float(self.get("last_launch_attempt") or 0.0) if pool == "heavy" else 0.0  # before pools
        return max(row[0] or 0.0, float(self.get(f"last_launch_attempt:{pool}") or 0.0), legacy)

    def get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def put(self, key: str, value: str | None) -> None:
        if value is None:
            self.db.execute("DELETE FROM meta WHERE key = ?", (key,))
        else:
            self.db.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (key, value))

    def waiting(self, jobs: dict[int, str], now: float) -> dict[int, tuple[float, str]]:
        """Waiting job id -> (first seen, pool). First-seen times survive a restart, so a restart never
        adds another full wait. `jobs` maps each eligible waiting job to its pool, as of this tick."""
        self.db.execute("BEGIN")
        if jobs:
            marks = ",".join("?" * len(jobs))
            self.db.execute(f"DELETE FROM waiting WHERE job_id NOT IN ({marks})", list(jobs))
        else:
            self.db.execute("DELETE FROM waiting")
        self.db.executemany("INSERT OR IGNORE INTO waiting (job_id, first_seen) VALUES (?, ?)",
                            [(job, now) for job in jobs])
        self.db.execute("COMMIT")
        return {row[0]: (row[1], jobs[row[0]]) for row in self.db.execute("SELECT job_id, first_seen FROM waiting")
                if row[0] in jobs}

    def event(self, now: float, kind: str, detail: str, *, dedupe: bool = False) -> None:
        if dedupe:
            seen = self.db.execute("SELECT 1 FROM events WHERE kind = ? AND detail = ? AND at > ? LIMIT 1",
                                   (kind, detail, now - EVENT_DEDUPE_S)).fetchone()
            if seen:
                return
        self.db.execute("INSERT INTO events VALUES (?,?,?)", (now, kind, detail))
        self.db.execute("DELETE FROM events WHERE at < ?", (now - 30 * 86400,))

    def events(self, limit: int = 20) -> list[dict]:
        return [dict(row) for row in self.db.execute("SELECT * FROM events ORDER BY at DESC LIMIT ?", (limit,))]


def month_start(now: float) -> float:
    moment = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    return moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()


def launch_epoch(text: str, default: float) -> float:
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return default


# -- the pure decision -------------------------------------------------------

@dataclass
class Inputs:
    now: float
    vms: list[dict]                     # ledger rows not closed
    known: set[str]                     # every instance id the ledger has ever recorded
    closed: set[str]                    # ... of which these are closed
    fleet: dict[str, dict]              # tagged template instances by id, terminated ones while EC2 lists them
    spot: dict[str, str]                # instance id -> spot request status code
    runners: dict[int, dict]            # forge runners named NAME_PREFIX* by runner id
    waiting: dict[int, tuple]           # eligible waiting job id -> (first seen epoch s, pool name)
    vm_state: dict[str, tuple]          # VM -> (runner unit active?, job running?); None where unknown
    month_hours: float                  # every pool's VM-hours this month
    last_launch: dict                   # pool name -> last launch (or attempt) epoch s
    pool_hours: dict = field(default_factory=dict)  # pool name -> its VM-hours this month
    recent_failed: int = 0
    paused: bool = False
    mirror_ready: bool = True


@dataclass
class Action:
    kind: str       # launch prepare mark drain delete_runner terminate adopt close event
    instance_id: str = ""
    runner_id: int | None = None
    reason: str = ""
    fields: dict = field(default_factory=dict)


def pool_for(runs_on, pools) -> str | None:
    """The first pool whose labels cover every label the job asks for, or None."""
    for pool in pools:
        if (set(runs_on or []) == set(pool.labels)) if pool.exact else eligible(runs_on, pool.labels):
            return pool.name
    return None


def eligible(runs_on, labels) -> bool:
    """A cloud runner can take a job only if every label the job asks for is one it carries."""
    wanted = set(runs_on or [])
    return bool(wanted) and wanted <= set(labels)


def decide(config: Config, inputs: Inputs) -> list[Action]:
    now, out = inputs.now, []
    owned = set()  # runner ids that belong to an open VM
    pools = {pool.name: pool for pool in config.pool_list()}

    # Reconcile: instances AWS runs that the ledger never recorded, or recorded as closed.
    for instance_id, inst in inputs.fleet.items():
        if inst["state"] in GONE_STATES:
            continue
        if instance_id not in inputs.known or instance_id in inputs.closed:
            out.append(Action("adopt", instance_id, reason="orphan instance", fields={"inst": inst}))
            out.append(Action("terminate", instance_id, reason="orphan instance"))

    for vm in inputs.vms:
        iid = vm["instance_id"]
        inst = inputs.fleet.get(iid)
        runner = inputs.runners.get(vm["runner_id"]) if vm["runner_id"] is not None else None
        if runner:
            owned.add(runner["id"])
        if inst is None or inst["state"] in GONE_STATES:
            if inst is None:
                missing = vm["missing_since"] if vm["missing_since"] is not None else now
                if now - vm["launched"] < MISSING_GRACE_S or now - missing < MISSING_GRACE_S:
                    if vm["missing_since"] is None:
                        out.append(Action("mark", iid, fields={"missing_since": now}))
                    continue
            if runner:
                out.append(Action("delete_runner", iid, runner_id=runner["id"], reason="instance gone"))
            out.append(Action("close", iid, reason=f"instance {inst['state'] if inst else 'absent'}"))
            continue
        if vm["missing_since"] is not None:
            out.append(Action("mark", iid, fields={"missing_since": None}))
        interrupted = inputs.spot.get(iid) in INTERRUPT_CODES
        unit_active, job_running = inputs.vm_state.get(iid, (None, None))
        phase = vm["phase"]
        pool = pools.get(vm.get("pool") or "heavy") or pools["heavy"]  # a pool since removed from the config
        if phase == "launched":
            if inputs.paused:
                out.append(Action("terminate", iid, reason="drain"))
            elif now - vm["launched"] >= config.prepare_deadline_s:
                out.append(Action("terminate", iid, reason="not prepared within deadline"))
            elif vm["prepare_failures"] >= MAX_PREPARE_FAILURES:
                out.append(Action("terminate", iid, reason=f"prepare failed {vm['prepare_failures']} times"))
            elif interrupted:
                out.append(Action("terminate", iid, reason="spot interruption before prepare"))
            elif inst["state"] == "running" and inst.get("private_ip"):
                out.append(Action("prepare", iid, fields={"private_ip": inst["private_ip"]}))
        elif phase == "ready":
            if interrupted:
                out.append(Action("drain", iid, reason="spot interruption"))
            elif now - vm["launched"] >= config.max_lifetime_s:
                out.append(Action("drain", iid, reason="maximum lifetime"))
            elif inputs.paused:
                out.append(Action("drain", iid, reason="drain"))
            elif pool.one_job and (job_running is True or bool(runner and runner.get("status") == "active")):
                # It has its job. The stop makes the runner finish that job and take no other; the
                # draining rule below then deletes the runner and terminates the VM when the job ends.
                out.append(Action("drain", iid, reason=ONE_JOB_DRAIN))
            else:
                # Busy unless both say idle: the forge's "active" lasts only seconds after a task
                # update, so the VM's own view (a job container or job process) is the main signal,
                # and an unreachable VM is never called idle (its dead-man timer covers it).
                busy = bool(runner and runner.get("status") == "active") or job_running is not False
                idle_since = None if busy else (vm["idle_since"] or now)
                if idle_since != vm["idle_since"]:
                    out.append(Action("mark", iid, fields={"idle_since": idle_since}))
                if idle_since is not None and now - idle_since >= pool.idle_limit_s:
                    out.append(Action("drain", iid, reason="idle"))
        elif phase == "draining":
            reason = vm["drain_reason"] or ""
            busy = bool(runner and runner.get("status") == "active") or job_running is True
            stopped = unit_active is False
            limit = SPOT_DRAIN_S if reason == "spot interruption" else config.drain_wait_s
            waited = now - (vm["drain_started"] or now)
            if reason in IMMEDIATE_DRAINS or (stopped and not busy) or waited >= limit:
                if runner:
                    out.append(Action("delete_runner", iid, runner_id=runner["id"], reason=reason))
                out.append(Action("terminate", iid, reason=f"drained ({reason})"))
            elif unit_active is True:
                # The stop did not take (a dropped SSH, say): ask again, or the runner keeps taking jobs.
                out.append(Action("stop", iid, reason=reason))

    # Runners with no open VM behind them: stale or leaked registrations.
    for runner_id in sorted(set(inputs.runners) - owned):
        out.append(Action("delete_runner", runner_id=runner_id, reason="runner without an open VM"))

    # Launch, per pool: only for jobs that have waited past the threshold that no VM is already coming for.
    for pool in pools.values():
        gate = launch_outlook(config, inputs, pool)
        if gate["held"] == "ceiling":
            whose = f"{pool.name}'s own ceiling" if pool.ceiling_vm_hours is not None else "ceiling"
            out.append(Action("event", reason=f"{whose} reached: {gate['ceiling_used']:.1f} of "
                                              f"{gate['ceiling']:.0f} VM-h this month; not launching",
                              fields={"kind": "ceiling"}))
        elif gate["held"] == "breaker":
            out.append(Action("event", reason=f"{inputs.recent_failed} VMs failed to become ready in "
                                              f"{BREAKER_WINDOW_S // 3600} h; not launching",
                              fields={"kind": "breaker"}))
        elif gate["held"] == "mirror":
            out.append(Action("event", reason="the mirror does not hold every pinned digest; not launching",
                              fields={"kind": "mirror"}))
        elif gate["held"] is None:
            out.append(Action("launch", reason=f"{pool.name}: {gate['old']} job(s) waiting >= {pool.wait_threshold_s}s",
                              fields={"pool": pool.name}))
    return out


# Why a pool is not launching this tick, in the order decide() tests them. The first four mean "nothing to
# launch for yet"; the last three are shared limits that stop a launch that would otherwise happen.
HOLDS = ("paused", "covered", "max_vms", "spacing", "ceiling", "breaker", "mirror")


def launch_outlook(config: Config, inputs: Inputs, pool: Pool) -> dict:
    """One pool's launch gate: what decide() will do for it this tick, and why.

    decide() acts on `held`; the console shows the same dict, so the explanation of a waiting job and the
    scaler's actual decision come from one rule. `held` is None when this tick launches.
    """
    now = inputs.now
    firsts = [first for first, name in inputs.waiting.values() if name == pool.name]
    old = sum(1 for first in firsts if now - first >= pool.wait_threshold_s)
    mine = [vm for vm in inputs.vms if vm.get("pool", "heavy") == pool.name]
    coming = sum(1 for vm in mine if vm["phase"] == "launched"
                 or (vm["phase"] == "ready" and vm["idle_since"] is not None))
    # A one-job VM is draining for the whole of its job, so it still holds one of the pool's places.
    serving = sum(1 for vm in mine if vm["phase"] in ("launched", "ready")
                  or (pool.one_job and vm["phase"] == "draining" and vm["drain_reason"] == ONE_JOB_DRAIN))
    last = inputs.last_launch.get(pool.name, 0.0)
    used, ceiling = ceiling_use(config, inputs, pool)
    if inputs.paused:
        held = "paused"
    elif old <= coming:
        held = "covered"
    elif serving >= pool.max_vms:
        held = "max_vms"
    elif now - last < pool.launch_spacing_s:
        held = "spacing"
    elif used >= ceiling:
        held = "ceiling"
    elif inputs.recent_failed >= BREAKER_FAILED_VMS:
        held = "breaker"
    elif not inputs.mirror_ready:
        held = "mirror"
    else:
        held = None
    pending = sorted(first + pool.wait_threshold_s for first in firsts if now - first < pool.wait_threshold_s)
    return {"pool": pool.name, "waiting": len(firsts), "old": old, "coming": coming, "serving": serving,
            "max_vms": pool.max_vms, "spacing_until": last + pool.launch_spacing_s,
            "next_threshold": pending[0] if pending else None, "wait_threshold_s": pool.wait_threshold_s,
            "ceiling_used": used, "ceiling": ceiling, "own_ceiling": pool.ceiling_vm_hours is not None,
            "held": held}


def ceiling_use(config: Config, inputs: Inputs, pool: Pool) -> tuple[float, float]:
    """(VM-hours used, ceiling) for the ceiling that governs this pool: its own, or the shared one.

    The shared count leaves out every pool that has its own ceiling, in both directions: an archive pool
    with its own budget keeps building after heavy and general have used the shared one, and cannot use
    theirs up. The archive label has no local runner to fall back to, which is why it may have its own.
    """
    if pool.ceiling_vm_hours is not None:
        return inputs.pool_hours.get(pool.name, 0.0), pool.ceiling_vm_hours
    apart = sum(inputs.pool_hours.get(other.name, 0.0) for other in config.pool_list()
                if other.ceiling_vm_hours is not None)
    return max(0.0, inputs.month_hours - apart), config.monthly_ceiling_vm_hours


# -- carrying actions out ----------------------------------------------------

def register_stdin(forge_url: str, token: str, name: str, labels) -> str:
    """The answers `forgejo-runner register` reads on stdin: the token never appears in argv."""
    return "\n".join([forge_url.rstrip("/") + "/", token, name, ",".join(f"{label}:host" for label in labels)]) + "\n"


def digest_of(image: str) -> str:
    return image.split("@", 1)[1]


class Scaler:
    def __init__(self, config: Config, *, ledger: Ledger, ec2, forge, forge_token: str, registration_token: str,
                 run=subprocess.run, clock=time.time):
        self.config, self.ledger, self.ec2, self.forge = config, ledger, ec2, forge
        self.forge_token, self.registration_token = forge_token, registration_token
        self.run, self.clock = run, clock
        self.last_inputs: Inputs | None = None  # the latest tick's gather, for the status document

    # inputs
    def mirror_ready(self) -> bool:
        try:
            have = set(Path(self.config.mirror_ready).read_text().split())
        except OSError:
            return False
        return all(digest_of(image) in have for image in self.config.images)

    def gather(self) -> Inputs:
        now = self.clock()
        fleet = {inst["id"]: inst for inst in self.ec2.fleet()}
        try:
            spot = self.ec2.spot_status([iid for iid, inst in fleet.items() if inst.get("lifecycle") == "spot"])
        except Exception as error:  # an interruption read failing must not stop the rest of the tick
            self.ledger.event(now, "error", f"spot status: {error}", dedupe=True)
            spot = {}
        runners = {}
        for row in self.forge._pages(self.forge.repo_path("/actions/runners", self.config.repo)):
            if row.get("name", "").startswith(NAME_PREFIX):
                runners[int(row["id"])] = row
        jobs = self.forge.get(self.forge.repo_path("/actions/runners/jobs", self.config.repo)) or []
        pools = self.config.pool_list()
        eligible_jobs = {}
        for job in jobs:
            name = pool_for(job.get("runs_on"), pools) if job.get("status") == "waiting" else None
            if name:
                eligible_jobs[int(job["id"])] = name
        vms = self.ledger.open_vms()
        vm_state = {vm["instance_id"]: self.vm_state(vm) for vm in vms
                    if vm["phase"] in ("ready", "draining") and vm["private_ip"]
                    and fleet.get(vm["instance_id"], {}).get("state", "terminated") not in GONE_STATES}
        return Inputs(now=now, vms=vms, known=self.ledger.known(), closed=self.ledger.closed(), fleet=fleet,
                      spot=spot, runners=runners, waiting=self.ledger.waiting(eligible_jobs, now), vm_state=vm_state,
                      month_hours=self.ledger.month_hours(now), pool_hours=self.ledger.month_by_pool(now),
                      last_launch={pool.name: self.ledger.last_launch(pool.name) for pool in pools},
                      recent_failed=self.ledger.recent_failed(now), paused=self.ledger.get("paused") == "1",
                      mirror_ready=self.mirror_ready())

    def tick(self) -> list[Action]:
        self.heartbeat()  # first, and independent of AWS and the forge
        self.last_inputs = None
        inputs = self.gather()
        self.last_inputs = inputs
        actions = decide(self.config, inputs)
        for action in actions:
            try:
                self.apply(action, inputs.now)
            except Exception as error:  # one VM's failure must not stop the others' teardown
                self.ledger.event(inputs.now, "error", f"{action.kind} {action.instance_id}: {error}", dedupe=True)
            if action.kind == "prepare":
                self.heartbeat()  # a prepare can take minutes; keep the other VMs' dead-man timers fed
        return actions

    def apply(self, action: Action, now: float) -> None:
        kind, iid = action.kind, action.instance_id
        if kind == "launch":
            self.launch(now, action.fields.get("pool", "heavy"))
        elif kind == "prepare":
            try:
                self.prepare(iid, action.fields["private_ip"], now)
            except Exception:
                vm = self.ledger.vm(iid) or {}
                self.ledger.update(iid, prepare_failures=int(vm.get("prepare_failures") or 0) + 1)
                raise
        elif kind == "mark":
            self.ledger.update(iid, **action.fields)
        elif kind == "drain":
            # The ledger first: if the VM cannot be reached, drain_wait_s (or SPOT_DRAIN_S) still bounds it.
            self.ledger.update(iid, phase="draining", drain_reason=action.reason, drain_started=now)
            self.ledger.event(now, "drain", f"{iid}: {action.reason}")
            vm = self.ledger.vm(iid) or {}
            if vm.get("private_ip"):
                try:
                    self.ssh(iid, vm["private_ip"], "stop", timeout=60)
                except Exception as error:
                    self.ledger.event(now, "error", f"stop {iid}: {error}", dedupe=True)
        elif kind == "stop":
            vm = self.ledger.vm(iid) or {}
            self.ssh(iid, vm["private_ip"], "stop", timeout=60)
        elif kind == "delete_runner":
            self.delete_runner(action.runner_id)
            self.ledger.event(now, "delete_runner", f"{action.runner_id}: {action.reason}")
        elif kind == "adopt":
            inst = action.fields["inst"]
            self.ledger.adopt(instance_id=iid, type_=inst.get("type", ""), spot=inst.get("lifecycle") == "spot",
                              launched=launch_epoch(inst.get("launch_time", ""), now), now=now,
                              pool=self.config.pool_of_type(inst.get("type", "")))
        elif kind == "terminate":
            vm = self.ledger.vm(iid)
            if vm and vm["phase"] == "launched":
                self.ledger.update(iid, drain_reason=action.reason)  # the breaker reads why it never became ready
            self.ec2.terminate([iid])
            self.ledger.event(now, "terminate", f"{iid}: {action.reason}", dedupe=True)
        elif kind == "close":
            self.ledger.update(iid, phase="closed", terminated=now)
            self.ledger.event(now, "close", f"{iid}: {action.reason}")
            if action.reason == "instance absent":
                # Not terminated, not shutting down: it left the scaler's view (its template tag gone, or
                # EC2 dropped it). Nobody here will terminate it, so say so loudly.
                self.ledger.event(now, "vanished", f"{iid} left the fleet view without terminating; "
                                                   "check it in the EC2 console and terminate it by hand")
            self.known_hosts(iid).unlink(missing_ok=True)
        elif kind == "event":
            self.ledger.event(now, action.fields.get("kind", "event"), action.reason, dedupe=True)
        else:
            raise ValueError(f"unknown action {kind}")

    def delete_runner(self, runner_id: int) -> None:
        self.forge.delete_runner({"id": runner_id, "scope": "repo", "scope_repo": self.config.repo}, self.forge_token)

    def launch(self, now: float, pool_name: str = "heavy") -> None:
        pool = self.config.pool(pool_name)
        self.ledger.put(f"last_launch_attempt:{pool.name}", str(now))
        errors = []
        for instance_type, spot, version in ((t, s, v) for t, s in pool.markets
                                             for v in self.config.launch_template_versions):
            try:
                inst = self.ec2.launch(name=f"{NAME_PREFIX}pending-{int(now)}", instance_type=instance_type, spot=spot,
                                       version=version)
            except Exception as error:
                if getattr(error, "capacity", False):
                    errors.append(f"{instance_type}/{'spot' if spot else 'on-demand'}/{version}: {error}")
                    continue
                # A refusal (IAM) or no answer: a pool without spacing would ask again every tick, and a
                # request AWS accepted without answering leaves an instance each time (adopted as an
                # orphan and terminated on the next tick).
                self.ledger.put(f"last_launch_attempt:{pool.name}",
                                str(now + max(0, LAUNCH_ERROR_RETRY_S - pool.launch_spacing_s)))
                raise
            self.ledger.add(instance_id=inst["id"], name=NAME_PREFIX + inst["id"], type_=instance_type, spot=spot,
                            now=now, pool=pool.name, zone=inst.get("zone"))
            self.ledger.event(now, "launch", f"{inst['id']} {pool.name} {instance_type} "
                                             f"{'spot' if spot else 'on-demand'} (template {version})")
            return
        # Every market refused: back off rather than ask AWS four times every tick.
        self.ledger.put(f"last_launch_attempt:{pool.name}", str(now + LAUNCH_BACKOFF_S - pool.launch_spacing_s))
        self.ledger.event(now, "launch_failed", "; ".join(errors), dedupe=True)

    def prepare(self, iid: str, private_ip: str, now: float) -> None:
        """Register the runner here (the registration token never leaves host3), then hand the VM its credential."""
        name = NAME_PREFIX + iid
        pool = self.config.pool((self.ledger.vm(iid) or {}).get("pool") or "heavy")
        state = self.ssh(iid, private_ip, "state", timeout=30)  # reachable before anything is registered
        if pool.name != "heavy" and f"pools=" not in state:
            # An image from before pools would render the heavy config for a general registration.
            raise RuntimeError(f"{iid}: its image does not know pools; rebuild the AMI before enabling {pool.name}")
        if pool.name != "heavy" and pool.name not in state.split("pools=", 1)[1].split(","):
            raise RuntimeError(f"{iid}: its image has no {pool.name} runner config")
        with tempfile.TemporaryDirectory(prefix="overflow-reg-") as tmp:
            os.chmod(tmp, 0o700)
            Path(tmp, "reg.yml").write_text("runner:\n  file: .runner\n")
            self.run([self.config.runner_binary, "register", "--config", "reg.yml"], cwd=tmp, check=True,
                     input=register_stdin(self.config.forge_url, self.registration_token, name, pool.labels),
                     text=True, capture_output=True, timeout=60)
            registration = json.loads(Path(tmp, ".runner").read_text())
        runner_id = registration.get("id")
        if registration.get("name") != name or not runner_id:
            raise RuntimeError(f"registration came back as {registration.get('name')!r} id {runner_id!r}")
        self.ledger.update(iid, runner_id=int(runner_id))  # recorded before the handoff, so it is never leaked
        handoff = {"name": name, "uuid": registration["uuid"], "token": registration["token"],
                   "forge_url": self.config.forge_url.rstrip("/") + "/", "images": list(self.config.images),
                   "mirror": self.config.mirror, "pool": pool.name}
        try:
            self.ssh(iid, private_ip, "prepare", stdin=json.dumps(handoff), timeout=300)
        except Exception:
            try:
                self.delete_runner(int(runner_id))
                self.ledger.update(iid, runner_id=None)
            except Exception:
                pass  # the reconcile pass deletes it once the VM closes
            raise
        self.ledger.update(iid, phase="ready", private_ip=private_ip, prepared=now, idle_since=now)
        self.ledger.event(now, "ready", f"{iid} registered as {name} (runner {runner_id})")

    def known_hosts(self, iid: str) -> Path:
        """One known-hosts file per instance: private IPs are reused, host keys change with every AMI."""
        return Path(self.config.known_hosts_dir, iid)

    def ssh(self, iid: str, ip: str, verb: str, *, stdin: str | None = None, timeout: int = 60) -> str:
        """Run one allowed verb of /usr/local/sbin/overflow-ctl on a VM (its sudoers allows nothing else)."""
        if verb not in ("prepare", "stop", "state", "heartbeat") or not ip:
            raise ValueError(verb)
        self.known_hosts(iid).parent.mkdir(parents=True, exist_ok=True)
        command = ["ssh", "-i", self.config.ssh_key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                   "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={self.known_hosts(iid)}",
                   f"{self.config.ssh_user}@{ip}", "sudo", "/usr/local/sbin/overflow-ctl", verb]
        result = self.run(command, input=stdin, text=True, capture_output=True, timeout=timeout, check=True)
        return result.stdout.strip()

    def vm_state(self, vm: dict) -> tuple:
        """(runner unit active, job running) from `overflow-ctl state`; (None, None) if unreachable.

        The unit is True while it runs, None while it is `deactivating`, and False for every other word
        (`inactive`, `failed`, and a crash-looping `activating`): a stopped runner that is finishing its
        job is `deactivating` until it has reported the job's result to the forge.
        Reading that as stopped let a teardown delete the runner in the moment between the job container
        ending and that report.
        """
        try:
            words = self.ssh(vm["instance_id"], vm["private_ip"], "state", timeout=30).split()
        except Exception:
            return (None, None)
        unit = {"active": True, "deactivating": None}.get(words[0], False) if words else None
        job = {"busy": True, "idle": False}.get(words[1]) if len(words) > 1 else None
        return (unit, job)

    def heartbeat(self) -> None:
        now = self.clock()
        for vm in self.ledger.open_vms():
            if vm["phase"] in ("ready", "draining") and vm.get("private_ip"):
                try:
                    self.ssh(vm["instance_id"], vm["private_ip"], "heartbeat", timeout=20)
                except Exception as error:
                    self.ledger.event(now, "heartbeat_failed", f"{vm['instance_id']}: {error}", dedupe=True)

    def drain_all(self, *, now_flag: bool) -> None:
        """Pause launches and mark every VM; the ticks that follow wait for jobs, delete runners, terminate."""
        now = self.clock()
        reason = "drain --now" if now_flag else "drain"
        self.ledger.put("paused", "1")
        for vm in self.ledger.open_vms():
            iid = vm["instance_id"]
            try:
                if vm["phase"] == "ready":
                    self.apply(Action("drain", iid, reason=reason), now)
                elif vm["phase"] == "launched":
                    self.apply(Action("terminate", iid, reason=reason), now)
                elif vm["phase"] == "draining" and now_flag:
                    self.ledger.update(iid, drain_reason=reason)
            except Exception as error:  # one unreachable VM must not stop the others' drain
                self.ledger.event(now, "error", f"drain {iid}: {error}")


# -- entry point -------------------------------------------------------------

def status(ledger: Ledger, config: Config) -> str:
    now = time.time()
    month = month_ceilings(config, ledger, now)
    lines = [f"VM-hours this month: {month['shared_vm_hours']:.1f} of {config.monthly_ceiling_vm_hours:.0f}"
             + ("   (paused: launches stopped by drain; `resume` to restart)" if ledger.get("paused") == "1" else "")]
    lines += [f"  {own['pool']} (its own ceiling): {own['vm_hours']:.1f} of {own['ceiling']:.0f}" for own in month["own_ceilings"]]
    for vm in ledger.open_vms():
        lines.append(f"{vm['instance_id']} {vm['pool']} {vm['type']} {'spot' if vm['spot'] else 'on-demand'} {vm['phase']} "
                     f"up {(now - vm['launched']) / 60:.0f} min {vm['drain_reason'] or ''}".rstrip())
    lines += [f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(e['at']))}Z {e['kind']}: {e['detail']}"
              for e in ledger.events(10)]
    return "\n".join(lines)


# The status document the console reads (docs/OPERATIONS.md, "Status for the console"). It is bounded, and it
# carries nothing secret: no tokens, no private IPs, no SSH paths beyond what event details already say.
STATUS_VERSION = 1
STATUS_EVENTS = 200
STATUS_CLOSED = 200
STATUS_WAITING = 200
STATUS_DETAIL = 300
VM_STATUS_FIELDS = ("instance_id", "name", "pool", "type", "spot", "zone", "phase", "launched", "prepared",
                    "terminated", "idle_since", "drain_reason", "drain_started", "missing_since", "prepare_failures",
                    "runner_id")


IPV4 = re.compile(r"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b")
COMMAND = re.compile(r"Command '\[.*?\]'", re.S)


def public_detail(text: str) -> str:
    """An event detail fit for the world-readable status file: a failed SSH call's recorded error carries its
    whole command line (key path, user, the VM's private IP); the console needs only what failed and why."""
    text = COMMAND.sub("ssh command", text or "")
    return IPV4.sub("<address>", text)[:STATUS_DETAIL]


def status_document(config: Config, ledger: Ledger, now: float, inputs: Inputs | None = None,
                    error: str | None = None) -> dict:
    """What the scaler knows, for the console: the ledger always, this tick's view of AWS and the forge if it got one.

    `inputs` is None when the tick failed before it gathered (an AWS or forge outage); the document then says so
    and leaves out what only a gather knows (the launch outlook, each VM's live state), rather than guess it.
    """
    def vm_row(vm):
        row = {key: vm.get(key) for key in VM_STATUS_FIELDS}
        row["spot"] = bool(row["spot"])
        if inputs is not None:
            inst = inputs.fleet.get(vm["instance_id"])
            row["zone"] = row["zone"] or (inst or {}).get("zone")
            row["aws_state"] = inst["state"] if inst else None
            row["spot_status"] = inputs.spot.get(vm["instance_id"])
            unit, job = inputs.vm_state.get(vm["instance_id"], (None, None))
            row["runner_active"], row["job_running"] = unit, job
            runner = inputs.runners.get(vm["runner_id"]) if vm["runner_id"] is not None else None
            row["forge_status"] = runner.get("status") if runner else None
        return row

    pools = config.pool_list()
    hours = ledger.month_hours(now)
    failed = ledger.recent_failed(now)
    document = {
        "version": STATUS_VERSION,
        "generated_at": now,
        # Where this scaler runs, as the host names itself: the console shows which host carries it.
        "host": socket.gethostname(),
        "tick": {"ok": error is None, "error": public_detail(error or "") or None, "gathered": inputs is not None},
        "config": {
            "repo": config.repo, "region": config.region, "tick_s": config.tick_s, "wait_threshold_s": config.wait_threshold_s,
            "launch_spacing_s": config.launch_spacing_s, "idle_limit_s": config.idle_limit_s,
            "prepare_deadline_s": config.prepare_deadline_s, "max_lifetime_s": config.max_lifetime_s,
            "monthly_ceiling_vm_hours": config.monthly_ceiling_vm_hours,
            "launch_template_versions": list(config.launch_template_versions),
            "pools": [{"name": pool.name, "labels": list(pool.labels), "exact": pool.exact, "max_vms": pool.max_vms,
                       "markets": [[type_, spot] for type_, spot in pool.markets],
                       "wait_threshold_s": pool.wait_threshold_s, "launch_spacing_s": pool.launch_spacing_s,
                       "idle_limit_s": pool.idle_limit_s, "one_job": pool.one_job,
                       "monthly_ceiling_vm_hours": pool.ceiling_vm_hours} for pool in pools],
        },
        "paused": ledger.get("paused") == "1",
        "month": {"start": month_start(now), "vm_hours": hours, "by_shape": ledger.month_by_shape(now),
                  **month_ceilings(config, ledger, now)},
        "breaker": {"failed": failed, "threshold": BREAKER_FAILED_VMS, "window_s": BREAKER_WINDOW_S,
                    "tripped": failed >= BREAKER_FAILED_VMS},
        "mirror": {"ready": inputs.mirror_ready if inputs is not None else None},
        "last_launch": {pool.name: ledger.last_launch(pool.name) or None for pool in pools},
        "vms": [vm_row(vm) for vm in ledger.open_vms()],
        "closed": [vm_row(vm) for vm in ledger.closed_since(now - 30 * 86400, STATUS_CLOSED)],
        "events": [{"at": event["at"], "kind": event["kind"], "detail": public_detail(event["detail"])}
                   for event in ledger.events(STATUS_EVENTS)],
    }
    if inputs is not None:
        document["outlook"] = [launch_outlook(config, inputs, pool) for pool in pools]
        document["waiting"] = sorted(({"job_id": job, "pool": pool, "first_seen": first}
                                      for job, (first, pool) in inputs.waiting.items()),
                                     key=lambda row: row["first_seen"])[:STATUS_WAITING]
    return document


def month_ceilings(config: Config, ledger: Ledger, now: float) -> dict:
    """This month's hours as the ceilings count them (ceiling_use): the shared count, and each own ceiling."""
    by_pool = ledger.month_by_pool(now)
    own = [{"pool": pool.name, "vm_hours": by_pool.get(pool.name, 0.0), "ceiling": pool.ceiling_vm_hours}
           for pool in config.pool_list() if pool.ceiling_vm_hours is not None]
    return {"shared_vm_hours": max(0.0, ledger.month_hours(now) - sum(row["vm_hours"] for row in own)),
            "own_ceilings": own}


def publish_status(path: str, document: dict) -> None:
    """Replace the status file atomically, world-readable: the console's collector runs as another user."""
    target = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=".status-", dir=target.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(document, handle, separators=(",", ":"))
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def build(config: Config) -> Scaler:
    from cifleet.forgejo import Forgejo
    from cifleet.overflow_aws import Ec2

    env = dict(os.environ)
    creds = env.get("CREDENTIALS_DIRECTORY")  # systemd LoadCredential= (deploy/overflow/host3/ci-fleet-overflow.service)
    if creds:
        for item in Path(creds).iterdir():
            env.setdefault(item.name, item.read_text().strip())
    for name in ("FORGEJO_TOKEN", "FORGEJO_REG", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        if not env.get(name):
            raise SystemExit(f"{name} is not set (start through `effort secret run` or the unit's credentials)")
    ec2 = Ec2(region=config.region, access_key=env["AWS_ACCESS_KEY_ID"], secret_key=env["AWS_SECRET_ACCESS_KEY"],
              launch_template_id=config.launch_template_id)
    forge = Forgejo(config.forge_url, config.repo, env["FORGEJO_TOKEN"])
    return Scaler(config, ledger=Ledger(config.ledger), ec2=ec2, forge=forge, forge_token=env["FORGEJO_TOKEN"],
                  registration_token=env["FORGEJO_REG"])


def service_lock(config: Config):
    """`run` and `tick` hold this lock; `drain` ticks in the foreground only when no service holds it."""
    Path(config.ledger).parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(config.ledger + ".lock", os.O_RDWR | os.O_CREAT, 0o660)  # never truncate, never 0644-root
    handle = os.fdopen(fd, "r+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def loop(scaler: Scaler, config: Config, *, until_empty: bool = False, deadline: float | None = None) -> None:
    while True:
        started = time.time()
        failure = None
        try:
            scaler.tick()
        except Exception as error:  # a forge or AWS outage: log, keep ticking; the VMs' timers cover us
            failure = str(error)
            print(f"tick failed: {error}", file=sys.stderr, flush=True)
        if not until_empty:  # a foreground drain runs while the service (and its RuntimeDirectory) is stopped
            try:
                publish_status(config.status_path, status_document(config, scaler.ledger, scaler.clock(),
                                                                   scaler.last_inputs, failure))
            except Exception as error:  # the console's view must never stop the scaler
                print(f"status not published: {error}", file=sys.stderr, flush=True)
        if until_empty and not scaler.ledger.open_vms():
            return
        if deadline is not None and time.time() >= deadline:
            print("drain deadline reached; VMs still open (see `status`)", file=sys.stderr)
            return
        time.sleep(max(1.0, config.tick_s - (time.time() - started)))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="ci-fleet-overflow", description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="/etc/ci-overflow/overflow.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="tick forever (the systemd service)")
    sub.add_parser("tick", help="one tick, print the actions")
    sub.add_parser("status", help="ledger, VM-hours and recent events")
    sub.add_parser("resume", help="allow launches again after a drain")
    drain = sub.add_parser("drain", help="stop launching; stop every runner, wait for jobs, terminate")
    drain.add_argument("--now", action="store_true", help="do not wait for running jobs")
    args = parser.parse_args(argv)
    config = Config.load(args.config)
    if args.command in ("status", "resume"):
        ledger = Ledger(config.ledger)
        try:
            if args.command == "resume":
                ledger.put("paused", None)
                print("launches allowed again")
            else:
                print(status(ledger, config))
        finally:
            ledger.close()
        return 0
    scaler = build(config)
    if args.command == "drain":
        scaler.drain_all(now_flag=args.now)
        lock = service_lock(config)
        if lock is None:
            print("paused and marked; the running service finishes the drain (watch `status`)")
            return 0
        with lock:
            print("no service is running: ticking here until every VM is gone")
            loop(scaler, config, until_empty=True, deadline=time.time() + config.drain_wait_s + 900)
        return 0
    lock = service_lock(config)
    if lock is None:
        print("another ci-fleet-overflow run or drain holds the lock", file=sys.stderr)
        return 1
    with lock:
        if args.command == "tick":
            for action in scaler.tick():
                print(action.kind, action.instance_id, action.reason)
            return 0
        loop(scaler, config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
