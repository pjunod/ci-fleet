"""Fleet coordination ledger: host claims and infrastructure change intents.

State lives in the collector's database, beside the operations journal, so
every agent session on every harness sees the same holds through the CLI and
HTTP API. The design and its reasons are in docs/OPERATIONS.md.

* ``active_claims(store, now)`` is the read contract other collector parts use
  (the unclaimed-activity detector and drift among them). Its shape is fixed;
  change it only together with every reader. ``ended_holds(store, now)`` is
  the same shape for the ledger's recent history, with how each hold ended.
* ``host_budgets()`` and ``admit()`` are pure: given the collector's snapshot
  and the controller's Firecracker offers, what each host has promised and
  whether a need fits. The grant, the refusal and ``ci-fleet brief`` all come
  from the same two functions.
* ``ClaimsLedger`` carries out requests. Every admission reads the active holds
  and writes the new one in one ``BEGIN IMMEDIATE`` transaction, so two
  sessions asking for the last room cannot both win, and every transition is an
  operations-journal action with its events.

A claim admits or refuses. One that names a runner to pause, once approved,
has the collector pause and resume it: cifleet/claim_pauses.py.
"""
from __future__ import annotations

import json
import re
import secrets

from . import action_protocol as wire
from .operations_journal import ActionConflict

KINDS = ("host", "intent")
STATES = ("active", "released", "expired", "closed")
HARNESSES = ("claude", "codex", "human", "other")
RESOURCE_TYPES = ("host", "runner", "firecracker", "overflow", "forge", "pool")
RESOURCE = re.compile(r"(host|runner|firecracker|overflow|forge|pool):[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,99}")
SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
EFFORT = re.compile(r"E-[0-9A-F]{10}")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
MIN_TTL = 60
MAX_TTL = 12 * 3600
MAX_LIFETIME = 72 * 3600  # renewals stop here; a longer hold is a new claim, so stale holders cannot pin a host
START_LIMIT = 4 * 3600    # an approved claim whose runner has not finished and stopped by then ends unstarted
MAX_ACTIVE = 64           # every active hold is a potentially-active journal action (16 KiB reserve each)
MAX_INTENT_RESOURCES = 16
MAX_MEMORY_MIB = 1024 * 1024
MAX_CPUS = 256
VM_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
MAX_BODY = 8192
DEFAULT_WAIT = MAX_TTL    # a conflicting intent waits in the inbox this long unless it asks otherwise
GIB = 2 ** 30
AGENT_FRESH = 180         # an agent report older than this cannot vouch for a host's budget
INCUS_RESERVATION_FRESH = 60  # cached inventory must age from its actual collection, not report receipt
CLAIM_MEMORY_FRESH = 30   # new cache evidence also needs a recent sample on the sender's clock
CONTROLLER_FRESH = 180    # nor a Firecracker exchange older than this for its workers
MARGIN_FRACTION = 0.05    # the OS, the agent and page cache keep this much (at least MARGIN_MIN) free
MARGIN_MIN = 2 * GIB
RESERVED = "reserved for "  # + the purpose: why a host the operator reserved takes no work (hosts.<name>.reserved)
TRANSPORT = "coordination"

DDL = (
    """CREATE TABLE IF NOT EXISTS fleet_claims (
      claim_id TEXT PRIMARY KEY,
      kind TEXT NOT NULL CHECK(kind IN ('host','intent')),
      state TEXT NOT NULL CHECK(state IN ('active','released','expired','closed')),
      resources_json TEXT NOT NULL, need_json TEXT NOT NULL, holder_json TEXT NOT NULL,
      purpose TEXT NOT NULL, disruptive INTEGER NOT NULL, outside_bytes INTEGER NOT NULL,
      approval TEXT NOT NULL, action_id TEXT, request_key TEXT UNIQUE, request_hash TEXT NOT NULL,
      created_at INTEGER NOT NULL, renewed_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
      ended_at INTEGER, ended_by TEXT, end_reason TEXT, version INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS fleet_claims_live ON fleet_claims(state, expires_at)",
)
HISTORY_ROWS = 2000       # ended holds kept for listings; their journal history is retained by the journal


class ClaimError(ValueError):
    """A request the ledger refuses outright (HTTP status attached)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def ensure_schema(db) -> None:
    for sql in DDL:
        db.execute(sql)
    if "capped_json" not in [row[1] for row in db.execute("PRAGMA table_info(fleet_claims)")]:
        # Added with the controller: a hold an approved request shortened may not be renewed past it.
        db.execute("ALTER TABLE fleet_claims ADD COLUMN capped_json TEXT")
    if "pause_json" not in [row[1] for row in db.execute("PRAGMA table_info(fleet_claims)")]:
        # {runner, uuid, ttl, started_at, note}: the runner this claim has paused (cifleet/claim_pauses.py).
        db.execute("ALTER TABLE fleet_claims ADD COLUMN pause_json TEXT")


# -- the read contract --------------------------------------------------------

def _public(row) -> dict:
    claim_id, kind, resources, holder, purpose, expires_at, need, pause = row[:8]
    pause = json.loads(pause or "null")
    holder = json.loads(holder)
    need = json.loads(need or "{}")
    memory = need.get("memory_mib") if isinstance(need, dict) else None
    return {"id": claim_id, "kind": kind, "resources": json.loads(resources),
            "holder": {key: holder.get(key) for key in ("login", "harness", "session", "effort")},
            "purpose": purpose, "expires_at": expires_at,
            "memory_mib": memory if kind == "host" and type(memory) is int else None,
            "waits_for": pause["runner"] if pause and not pause["started_at"] else None}


_PUBLIC_COLUMNS = "claim_id,kind,resources_json,holder_json,purpose,expires_at,need_json,pause_json"


def active_claims(store, now: int) -> list[dict]:
    """Every host claim and change intent holding resources at ``now``.

    Each item is ``{"id", "kind" ("host"|"intent"), "resources" (["host:host2",
    ...]), "holder" {"login", "harness", "session", "effort"}, "purpose",
    "expires_at", "memory_mib", "waits_for"}``, ordered by expiry then ID;
    ``memory_mib`` is a host claim's memory need, None for an intent;
    ``waits_for`` the runner a claim that has not started has paused, else None. A hold whose TTL has
    passed is not active, whether or not its expiry has been journaled yet.
    """
    with store.lock:
        rows = store.db.execute(
            f"SELECT {_PUBLIC_COLUMNS} FROM fleet_claims "
            "WHERE state='active' AND expires_at>? ORDER BY expires_at,claim_id", (int(now),)).fetchall()
    return [_public(row) for row in rows]


def ended_holds(store, now: int, limit: int = 500) -> list[dict]:
    """The most recently ended holds, newest first: ``active_claims``'s shape plus ``state``
    ("released"|"expired"|"closed"), ``ended_at`` and ``ended_by``.

    A hold whose TTL has passed but whose expiry is not journaled yet reads as
    expired at its expiry. The ledger keeps HISTORY_ROWS ended holds, so an
    older one is gone from this list.
    """
    with store.lock:
        rows = store.db.execute(
            f"SELECT {_PUBLIC_COLUMNS},state,COALESCE(ended_at,expires_at),ended_by FROM fleet_claims "
            "WHERE NOT (state='active' AND expires_at>?) "
            "ORDER BY COALESCE(ended_at,expires_at) DESC,claim_id LIMIT ?", (int(now), int(limit))).fetchall()
    held = []
    for row in rows:
        state, ended_at, ended_by = row[8:]
        held.append(dict(_public(row), state="expired" if state == "active" else state, ended_at=ended_at,
                         ended_by="ttl" if state == "active" else ended_by))
    return held


# -- request shapes -------------------------------------------------------------

def _check(condition, message, status=400):
    if not condition:
        raise ClaimError(status, message)


def parse_need(text: str) -> dict:
    """``mem=32G,cpu=8`` (mem in M/G/T or bare GiB) as ``{"memory_mib", "cpus"}``."""
    need, seen = {}, set()
    for part in (text or "").split(","):
        key, _, value = part.strip().partition("=")
        match = re.fullmatch(r"(\d{1,7})([MGT]?)i?B?", value.strip(), re.I)
        _check(key in ("mem", "cpu") and key not in seen and match, f"need {part!r}: use mem=32G,cpu=8")
        seen.add(key)
        amount, unit = int(match[1]), match[2].upper()
        if key == "mem":
            need["memory_mib"] = amount * {"M": 1, "G": 1024, "T": 1024 * 1024, "": 1024}[unit]
        else:
            _check(unit == "", "cpu takes a whole number of cores")
            need["cpus"] = amount
    return valid_need(need)


def valid_need(need) -> dict:
    _check(type(need) is dict and set(need) <= {"memory_mib", "cpus"} and "memory_mib" in need,
           "need is {memory_mib, cpus}")
    _check(type(need["memory_mib"]) is int and 1 <= need["memory_mib"] <= MAX_MEMORY_MIB, "need memory_mib out of range")
    cpus = need.get("cpus", 0)
    _check(type(cpus) is int and 0 <= cpus <= MAX_CPUS, "need cpus out of range")
    return {"memory_mib": need["memory_mib"], "cpus": cpus}


def valid_holder(holder, login: str) -> dict:
    _check(type(holder) is dict and {"harness", "session"} <= set(holder) <= {"harness", "session", "effort"},
           "holder is {harness, session, effort?}")
    _check(holder["harness"] in HARNESSES, "holder harness is one of " + ", ".join(HARNESSES))
    _check(type(holder["session"]) is str and SESSION.fullmatch(holder["session"]), "invalid holder session")
    effort = holder.get("effort")
    _check(effort is None or (type(effort) is str and EFFORT.fullmatch(effort)), "invalid holder effort")
    return {"login": login, "harness": holder["harness"], "session": holder["session"], "effort": effort}


def valid_ttl(ttl) -> int:
    _check(type(ttl) is int and MIN_TTL <= ttl <= MAX_TTL, f"ttl is {MIN_TTL}..{MAX_TTL} seconds")
    return ttl


def valid_purpose(purpose, name="purpose") -> str:
    try:
        return wire.text(purpose, name, 200)
    except ValueError:
        raise ClaimError(400, f"{name} is 1-200 printable characters with no secrets") from None


def valid_resources(resources) -> list[str]:
    _check(type(resources) is list and 1 <= len(resources) <= MAX_INTENT_RESOURCES,
           f"resources is a list of 1..{MAX_INTENT_RESOURCES}")
    _check(all(type(item) is str and RESOURCE.fullmatch(item) for item in resources),
           "a resource is <type>:<name>, type one of " + ", ".join(RESOURCE_TYPES))
    _check(len(set(resources)) == len(resources), "a resource is named twice")
    return sorted(resources)


def parse_duration(text: str) -> int:
    """``45m``, ``2h``, ``90s`` or bare seconds."""
    match = re.fullmatch(r"(\d{1,6})([smh]?)", (text or "").strip())
    _check(match, f"duration {text!r}: use 45m, 2h or seconds")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[match[2]]


# -- what each host has promised ------------------------------------------------

def _limit_bytes(text) -> int | None:
    """Incus ``limits.memory`` (``24GiB``, ``8192MB``, bytes) in bytes."""
    match = re.fullmatch(r"(\d+)\s*([KMGT]?)(i?)B?", str(text or "").strip(), re.I)
    if not match:
        return None
    power = "KMGT".find(match[2].upper()) + 1 if match[2] else 0
    return int(match[1]) * ((1024 if match[3] or not match[2] else 1000) ** power)


def _runner_commitment(runner: dict, vms: dict, mem_total: int) -> dict:
    """What a runner can take from its host: its job's bound, or its use when it cannot take a job.

    A runner that can be handed a job (online or able to come back, not
    paused) is charged its memory bound, the most a job there may grow to.
    A paused runner still running a job is charged the same, since the job
    can still grow; only an idle paused runner is charged what it uses now.
    A paused Lima runner keeps its VM's size: only the runner unit inside is
    stopped, the VM stays up, and nothing measures what it holds.
    """
    usage = runner.get("usage") or {}
    vm = vms.get(runner["name"])
    configured = runner.get("vm_bound") or {}  # a Lima VM's size, as its agent read it
    bound = usage.get("mem_cap")
    if not bound and type(configured.get("memory_bytes")) is int:
        bound = configured["memory_bytes"]
    if not bound and vm:
        bound = _limit_bytes(vm.get("memory_limit"))
    if bound and bound >= mem_total:
        bound = None  # memory.max "max" reads as the host's memory: no bound at all
    rss = max(usage.get("rss") or 0, (vm or {}).get("host_rss") or 0)
    busy = bool(runner.get("busy"))
    capped = usage.get("slice") if isinstance(usage.get("slice"), dict) else None
    if runner.get("paused") and not busy:
        held = max(bound or 0, rss) if runner.get("kind") == "lima" else rss
        return {"kind": "runner", "holder": runner["name"], "memory": held, "cpus": 0,
                "state": "paused", "bounded": True, "rss": rss, "slice": capped}
    return {"kind": "runner", "holder": runner["name"], "memory": max(bound or 0, rss),
            "cpus": usage.get("cpu_cap") or configured.get("cpus") or 0, "state": "busy" if busy else "schedulable",
            "bounded": bound is not None, "rss": rss, "slice": capped}


def slice_credits(commitments: list[dict]) -> list[dict]:
    """What a capped slice takes back from the runners under it.

    The kernel holds every runner unit under one slice to that slice's memory.max and
    cpu.max together, so its members can never take more than the cap, whatever their own
    bounds add up to. Each slice whose members' charges exceed its cap yields one credit
    (negative memory and CPUs) that brings their total down to the cap. Measured use is
    the floor: members already holding more than the cap are charged what they hold.
    Measured peaks are never used: only a bound the kernel enforces can be charged.
    """
    groups: dict[str, list] = {}
    for c in commitments:
        capped = c.get("slice") if c.get("kind") == "runner" else None
        if isinstance(capped, dict) and capped.get("path") and type(capped.get("mem_cap")) is int:
            groups.setdefault(capped["path"], []).append(c)
    credits = []
    for path, members in sorted(groups.items()):
        # Each member read the cap on its own, so a cap raised between two reads is seen both
        # ways in one report: the largest reading is the one the kernel may already allow.
        mem_cap = max(c["slice"]["mem_cap"] for c in members)
        cpu_caps = [c["slice"].get("cpu_cap") for c in members]
        cpu_cap = (max(cpu_caps) if all(isinstance(v, (int, float)) for v in cpu_caps) else None)
        memory = sum(c["memory"] for c in members)
        held = sum(c.get("rss") or 0 for c in members)
        memory_credit = max(0, memory - max(mem_cap, held))
        cpus = sum(c["cpus"] or 0 for c in members)
        cpu_credit = max(0, cpus - cpu_cap) if cpu_cap is not None else 0
        if memory_credit or cpu_credit:
            credits.append({"kind": "slice_cap", "holder": path, "memory": -memory_credit, "cpus": -cpu_credit,
                            "cap": mem_cap, "cpu_cap": cpu_cap, "members": sorted(c["holder"] for c in members)})
    return credits


def _linux_memory_charges(host, mem_total, plurx, outside, now) -> tuple[int, int, str | None]:
    """Preserve physical use and credit only demonstrated overlap with production anon."""
    evidence = host.get("_claim_memory") or {}
    age = host.get("agent_age")
    source_at = evidence.get("source_at")
    sample = evidence.get("sample")
    if not isinstance(sample, dict):
        return plurx, outside, None
    if sample.get("production_unreadable") is True:
        return plurx, outside, "the Linux agent could not measure production memory"
    total, available = sample.get("total"), sample.get("available")
    if type(total) is not int or total != mem_total or type(available) is not int or not 0 <= available <= total:
        return plurx, outside, None
    physical_used = total - available
    production = sample.get("production")
    fresh = (type(age) is int and 0 <= age <= CLAIM_MEMORY_FRESH
             and type(source_at) is int and 0 <= now - source_at <= CLAIM_MEMORY_FRESH)
    if fresh and isinstance(production, dict):
        current, charged, anon = (production.get(key) for key in ("current", "charged", "anon_overlap"))
        if (all(type(value) is int for value in (current, charged, anon))
                and current == plurx and 0 <= anon <= charged <= current <= total and anon <= physical_used):
            return charged, max(outside, physical_used - anon), None
    # Incomplete or aged production evidence cannot grant credit. Retain
    # the physical-use floor so evidence expiring cannot create headroom.
    return plurx, max(outside, physical_used), None


def _incus_reservation_size(host: dict, expected: dict, now: int) -> tuple[int, int, str | None] | None:
    proof = host.get("_incus_reservations") or {}
    source_at, samples = proof.get("source_at"), proof.get("samples")
    age = host.get("agent_age")
    if (host.get("metrics_agent") != expected["agent"] or type(samples) is not list
            or type(age) is not int or not 0 <= age <= INCUS_RESERVATION_FRESH
            or type(source_at) is not int or not 0 <= now - source_at <= INCUS_RESERVATION_FRESH
            or any(not isinstance(sample, dict) for sample in samples)):
        return None
    identity = ("project", "vm", "location", "runner", "uuid")
    candidates = [sample for sample in samples if any(sample.get(key) == expected[key]
                                                     for key in ("vm", "runner", "uuid"))]
    if len(candidates) != 1:
        return None
    sample = candidates[0]
    if sample.get("type") != "virtual-machine" or any(sample.get(key) != expected[key] for key in identity):
        return None
    sampled_at = sample.get("sampled_at")
    rss, status = sample.get("host_rss"), sample.get("status")
    if (type(sampled_at) is not int or not now - INCUS_RESERVATION_FRESH <= sampled_at <= now
            or status not in ("Running", "Stopped") or type(rss) is not int or rss < 0
            or (status == "Stopped" and rss != 0)):
        return None
    memory_limit, cpu_limit = sample.get("memory_limit"), sample.get("cpu_limit")
    memory = _limit_bytes(memory_limit) if type(memory_limit) is str and len(memory_limit) <= 32 else None
    cpus = int(cpu_limit) if type(cpu_limit) is str and re.fullmatch(r"[0-9]{1,3}", cpu_limit) else 0
    if not memory or memory > MAX_MEMORY_MIB * 2 ** 20 or not 0 < cpus <= MAX_CPUS:
        return None
    runner_uuid = sample.get("runner_uuid")
    if runner_uuid is not None and (type(runner_uuid) is not str or not VM_UUID.fullmatch(runner_uuid)):
        return None
    return max(expected["memory_mib"] * 2 ** 20, memory, rss), max(expected["cpus"], cpus), runner_uuid


def _apply_incus_reservations(host, expected, all_runners, commitments, now) -> str | None:
    blocked = None
    by_runner = {c["holder"]: c for c in commitments}
    alias = host.get("alias")
    for vm in expected:
        size = _incus_reservation_size(host, vm, now)
        if size is None:
            blocked = blocked or f"no fresh, exact bounded Incus proof for {vm['vm']}"
            continue
        memory, cpus, runner_uuid = size
        matches = [
            runner for runner in all_runners
            if (runner["name"] == vm["runner"] or (runner_uuid is not None and runner.get("uuid") == runner_uuid)
                or (runner.get("vm") == vm["vm"] and
                    (runner.get("agent") == vm["agent"] or runner.get("alias") == alias)))
        ]
        if not matches:
            commitments.append({"kind": "incus_reservation", "holder": vm["vm"], "memory": memory,
                                "cpus": cpus, "rss": 0})
            continue
        runner = matches[0]
        if (len(matches) != 1 or runner_uuid is None or runner.get("uuid") != runner_uuid
                or runner.get("alias") != alias or runner.get("agent") != vm["agent"]
                or runner.get("kind") != "incus" or runner.get("vm") != vm["vm"]):
            blocked = blocked or f"conflicting registered runner identity for Incus VM {vm['vm']}"
            continue
        # Merge only a verified registration of this VM. An idle/paused runner
        # still consumes the independent promise and draining it cannot release it.
        commitment = by_runner[runner["name"]]
        commitment.update(memory=max(memory, commitment["memory"]), cpus=max(cpus, commitment["cpus"]),
                          bounded=True, reserved=True)
    return blocked


def host_budgets(snapshot: dict, scheduler: dict | None, worker_hosts: dict, now: int, *,
                 incus_reservations: dict | None = None, reserved: dict | None = None) -> dict:
    """``{host name: budget}`` for every host an agent reports, cloud runners excluded.

    A budget lists what is promised on the host: each runner's commitment,
    measured use outside runners (production containers, other processes),
    and each Firecracker worker there (its leased VMs and its open offer;
    ``headroom`` takes out of the offer the claims the controller has
    acknowledged charging). ``blocked`` names why nothing can be admitted.
    ``reserved`` maps a host name to the purpose the operator reserved that
    host for: it is blocked whatever room it has.
    """
    runners_by_alias: dict[str, list] = {}
    runners = [runner for runner in snapshot.get("runners") or [] if not runner.get("cloud")]
    for runner in runners:
        runners_by_alias.setdefault(runner.get("alias"), []).append(runner)
    incus_reservations = incus_reservations or {}
    controller = (scheduler or {}).get("controller") or {}
    received = (scheduler or {}).get("received")
    fresh = received is not None and 0 <= now - received <= CONTROLLER_FRESH
    acknowledged = frozenset(controller.get("claims_charged") or ()) if fresh else frozenset()
    workers: dict[str, list] = {}
    for worker in controller.get("hosts") or []:
        if worker.get("enrolled") and worker.get("enabled"):
            workers.setdefault(worker_hosts.get(worker["name"], worker["name"]), []).append(worker)
    budgets = {}
    for host in snapshot.get("hosts") or []:
        metrics = host.get("metrics") or {}
        if host.get("cloud") or not metrics.get("mem_total"):
            continue
        name = host["name"]
        mem_total = int(metrics["mem_total"])
        vms = {vm.get("name"): vm for vm in host.get("vms") or []}
        commitments = [_runner_commitment(r, vms, mem_total) for r in runners_by_alias.get(host.get("alias"), [])]
        expected = incus_reservations.get(host.get("alias", name))
        reserved_block = _apply_incus_reservations(host, expected, runners, commitments, now) if expected else None
        commitments += slice_credits(commitments)
        used = metrics.get("mem_used") or {}
        runner_rss = sum(c.get("rss") or 0 for c in commitments)
        plurx = int(used.get("plurx") or 0)
        outside = max(0, int(sum(used.values())) - runner_rss - plurx)
        plurx, outside, blocked = _linux_memory_charges(host, mem_total, plurx, outside, now)
        if plurx:
            commitments.append({"kind": "production", "holder": "plurx production", "memory": plurx, "cpus": 0})
        firecracker = []
        for worker in workers.get(name, []):
            leased, offer = worker.get("reserved"), worker.get("available") or {}
            if leased is None and not worker.get("available"):
                # An older controller reports no lease sizes, and offers nothing while a VM runs.
                blocked = blocked or f"firecracker worker {worker['name']} may run a VM ci-fleet cannot size"
            leased = leased or {"vcpus": 0, "memory_mib": 0}
            firecracker.append({"worker": worker["name"], "reserved": leased["memory_mib"] * 2 ** 20,
                                "reserved_cpus": leased["vcpus"], "offer": offer.get("memory_mib", 0) * 2 ** 20,
                                "offer_cpus": offer.get("vcpus", 0)})
        if workers.get(name) and not fresh:
            # The controller keeps placing from its own state while it cannot reach the collector.
            blocked = blocked or ("the Firecracker controller has not exchanged for "
                                  + (f"{now - received} s" if received is not None else "ever"))
        unbounded = sorted(c["holder"] for c in commitments if c["kind"] == "runner" and not c["bounded"])
        age = host.get("agent_age")
        if age is None or not 0 <= age <= AGENT_FRESH:
            blocked = "no fresh agent report" + (f" ({age} s old)" if age is not None else "")
        elif reserved_block:
            blocked = reserved_block
        elif unbounded:
            blocked = f"runner {unbounded[0]} has no memory bound, so ci-fleet cannot tell what a job there may take"
        purpose = (reserved or {}).get(name.lower())
        if purpose:
            blocked = RESERVED + purpose
        budgets[name] = {"host": name, "alias": host.get("alias"), "mem_total": mem_total,
                         "cpus": int(metrics.get("cpu_cores") or 0),
                         "margin": max(MARGIN_MIN, int(mem_total * MARGIN_FRACTION)),
                         "outside": outside, "commitments": commitments, "firecracker": firecracker,
                         "acknowledged": acknowledged, "blocked": blocked, "reserved": purpose}
    return budgets


def headroom(budget: dict, claims: list[dict]) -> dict:
    """Memory and CPU left on a host after its commitments and the active host claims on it.

    A claimed build's own processes land in measured use outside runners. So
    outside use is charged as the larger of what is measured now and what was
    measured before the first of these claims plus every claim: unrelated use
    is never hidden behind a claim, and a running build is not counted twice.
    A Firecracker worker's open offer is reduced by the claims its controller
    has acknowledged charging; a claim it has not yet seen leaves the whole
    offer promised.
    """
    mine = [c for c in claims if c["kind"] == "host" and f"host:{budget['host']}" in c["resources"]]
    claimed = sum(c["need"]["memory_mib"] for c in mine) * 2 ** 20
    outside = max(budget["outside"], min(c["outside_bytes"] for c in mine) + claimed) if mine else budget["outside"]
    acked = [c for c in mine if c["id"] in budget["acknowledged"]]
    acked_memory = sum(c["need"]["memory_mib"] for c in acked) * 2 ** 20
    acked_cpus = sum(c["need"]["cpus"] for c in acked)
    firecracker = sum(w["reserved"] + max(0, w["offer"] - acked_memory) for w in budget["firecracker"])
    firecracker_cpus = sum(w["reserved_cpus"] + max(0, w["offer_cpus"] - acked_cpus) for w in budget["firecracker"])
    committed = sum(c["memory"] for c in budget["commitments"]) + firecracker + outside
    cpus = (sum(c["cpus"] or 0 for c in budget["commitments"]) + firecracker_cpus
            + sum(c["need"]["cpus"] for c in mine))
    return {"memory": budget["mem_total"] - budget["margin"] - committed, "cpus": budget["cpus"] - cpus,
            "claims": mine, "committed": committed, "firecracker": firecracker}


def _gib(value: int) -> str:
    return f"{value / GIB:.1f}G"


def _holder_text(claim: dict) -> str:
    holder = claim["holder"]
    who = f"{holder['login']}/{holder['harness']}/{holder['session']}"
    return f"{claim['kind']} {claim['id'][:8]} held by {who} until {claim['expires_at']}"


def admit(budgets: dict, claims: list[dict], need: dict, host: str | None = None) -> dict:
    """Grant the fitting host with the most memory left, or a refusal naming what is in the way."""
    if host and host not in budgets:
        return {"granted": False, "reason": f"{host} is not a host ci-fleet has a budget for", "holders": []}
    candidates = [budgets[host]] if host else sorted(budgets.values(), key=lambda b: b["host"])
    wanted = need["memory_mib"] * 2 ** 20
    fits, refusals = [], []
    for budget in candidates:
        name = budget["host"]
        if budget["reserved"]:  # first: an intent there ends, the reservation stays
            refusals.append({"host": name, "reason": f"{name} is {budget['blocked']}" if host else budget["blocked"],
                             "holders": []})
            continue
        intents = [c for c in claims if c["kind"] == "intent" and c["disruptive"]
                   and f"host:{name}" in c["resources"]]
        if intents:
            refusals.append({"host": name, "reason": "a disruptive change intent holds it",
                             "holders": [_holder_text(c) for c in intents]})
            continue
        if budget["blocked"]:
            refusals.append({"host": name, "reason": budget["blocked"], "holders": []})
            continue
        room = headroom(budget, claims)
        if wanted <= room["memory"] and need["cpus"] <= room["cpus"]:
            fits.append((room["memory"], name, room))
            continue
        promised = budget["commitments"] + ([{"kind": "firecracker", "holder": "firecracker workers",
                                              "memory": room["firecracker"]}] if room["firecracker"] else [])
        largest = sorted((c for c in promised if c["memory"] > 0), key=lambda c: -c["memory"])[:3]
        holders = [f"{c['holder']} ({c['kind']}, {_gib(c['memory'])})" for c in largest]
        holders += [_holder_text(c) for c in room["claims"]]
        short = "memory" if wanted > room["memory"] else "CPU"
        advice = ""
        # Draining one runner under a slice that already caps its members frees little or nothing.
        capped = {name for c in budget["commitments"] if c["kind"] == "slice_cap" for name in c["members"]}
        schedulable = [c for c in largest if c["kind"] == "runner" and c["state"] == "schedulable"
                       and not c.get("reserved") and c["holder"] not in capped]
        if short == "memory" and schedulable:
            advice = f"; draining {schedulable[0]['holder']} would free {_gib(schedulable[0]['memory'])}"
        refusals.append({"host": name, "reason": f"{_gib(max(0, room['memory']))} memory and "
                                                 f"{max(0, room['cpus'])} CPUs left after its promises; "
                                                 f"short of {short}{advice}", "holders": holders})
    if fits:
        memory, name, room = max(fits, key=lambda item: (item[0], item[1]))
        return {"granted": True, "host": name, "left_memory": memory - wanted, "left_cpus": room["cpus"] - need["cpus"]}
    if host:
        return {"granted": False, **refusals[0]}
    return {"granted": False, "reason": "no host can carry it", "holders": [], "hosts": refusals}


def conflicts(claims: list[dict], resources: list[str], disruptive: bool) -> list[dict]:
    """Active holds a new change intent may not overlap.

    Two intents on a shared resource conflict unless neither is disruptive; a
    disruptive intent on a host conflicts with host claims there. (A host claim
    on a host a disruptive intent holds is refused by ``admit``.)
    """
    wanted = set(resources)
    return [claim for claim in claims if wanted & set(claim["resources"])
            and (disruptive or (claim["kind"] == "intent" and claim["disruptive"]))]


def approval_of(request_id: str | None) -> str:
    """The ``approval`` a hold records: ``not_required`` for a routine hold, else the inbox request that approved it.

    Routine claims and non-conflicting intents never need the controller. An
    intent that overlaps active holds is admitted only through an approved
    inbox request (see cifleet/controller.py and docs/OPERATIONS.md).
    """
    return f"approved:{request_id}" if request_id else "not_required"


# -- the ledger ----------------------------------------------------------------

def _row(columns, row) -> dict:
    value = dict(zip(columns, row))
    value["resources"] = json.loads(value.pop("resources_json"))
    value["need"] = json.loads(value.pop("need_json"))
    value["holder"] = json.loads(value.pop("holder_json"))
    value["id"] = value.pop("claim_id")
    value["disruptive"] = bool(value["disruptive"])
    value["capped"] = json.loads(value.pop("capped_json", None) or "null")
    value["pause"] = json.loads(value.pop("pause_json", None) or "null")
    value.pop("request_key", None)
    value.pop("request_hash", None)
    return value


class ClaimsLedger:
    """Admission and lifecycle over the collector database and its operations journal."""

    def __init__(self, operations):
        self.ops = operations
        self.db = operations.db
        self.journal = operations.journal
        self.inbox = None  # the controller's inbox (cifleet/controller.py); Store wires it

    def _select(self, where, args=()):
        cursor = self.db.execute("SELECT * FROM fleet_claims WHERE " + where, args)
        columns = [d[0] for d in cursor.description]
        return [_row(columns, row) for row in cursor.fetchall()]

    def _active(self, now):
        return self._select("state='active' AND expires_at>? ORDER BY expires_at,claim_id", (now,))

    def _journal(self, row, state, kind, now, detail, *, ended=False):
        action = self.journal._row(row["action_id"]) if row.get("action_id") else None
        if action is not None:
            self.journal._transition(action, state, kind, now, detail=detail,
                                     protection="history_only" if ended else None, source_kind="operator")

    def _expire(self, now):
        """Journal every hold whose TTL has passed. Caller holds the transaction."""
        for row in self._select("state='active' AND expires_at<=? ORDER BY expires_at LIMIT 256", (now,)):
            self.db.execute("UPDATE fleet_claims SET state='expired',ended_at=?,ended_by='ttl',end_reason='ttl passed',"
                            "version=version+1 WHERE claim_id=?", (row["expires_at"], row["id"]))
            self._journal(row, "claim_expired", "coordination_expired", now,
                          {"expired_at": row["expires_at"]}, ended=True)
        ended = self.db.execute("SELECT COUNT(*) FROM fleet_claims WHERE state!='active'").fetchone()[0]
        if ended > HISTORY_ROWS:
            self.db.execute("DELETE FROM fleet_claims WHERE claim_id IN (SELECT claim_id FROM fleet_claims "
                            "WHERE state!='active' ORDER BY ended_at,claim_id LIMIT ?)", (ended - HISTORY_ROWS,))

    def kind_of(self, claim_id: str) -> str | None:
        with self.ops._transaction(write=False):
            row = self.db.execute("SELECT kind FROM fleet_claims WHERE claim_id=?", (claim_id,)).fetchone()
        return row[0] if row else None

    def expire_due(self, now: int) -> None:
        """The poll's expiry pass: a read, and a write only when a TTL has passed or history is over its bound."""
        with self.ops._transaction(write=False):
            due = self.db.execute("SELECT 1 FROM fleet_claims WHERE state='active' AND expires_at<=? LIMIT 1",
                                  (now,)).fetchone() or self.db.execute(
                "SELECT COUNT(*)>? FROM fleet_claims WHERE state!='active'", (HISTORY_ROWS,)).fetchone()[0]
        if due:
            with self.ops._transaction():
                self._expire(now)

    def view(self, now: int, *, kind: str | None = None, history: int = 0) -> dict:
        _check(kind in (None, *KINDS), "kind is host or intent")
        _check(type(history) is int and 0 <= history <= 100, "history is 0..100")
        with self.ops._transaction(write=False):
            clause, args = ("AND kind=? ", (kind,)) if kind else ("", ())
            active = self._select("state='active' AND expires_at>? " + clause + "ORDER BY expires_at,claim_id",
                                  (now, *args))
            ended = self._select("NOT (state='active' AND expires_at>?) " + clause +
                                 "ORDER BY COALESCE(ended_at,expires_at) DESC,claim_id LIMIT ?",
                                 (now, *args, history)) if history else []
        for row in ended:
            if row["state"] == "active":  # TTL passed; the next write journals it
                row.update(state="expired", ended_at=row["expires_at"], ended_by="ttl")
        return {"schema_version": 1, "now": now, "active": active, "ended": ended}

    def overlapping(self, since: int, now: int, limit: int = 500) -> list[dict]:
        """Holds active at some moment in [since, now], oldest first, at most ``limit``.

        Ended holds come from the ledger's history (the latest HISTORY_ROWS), so
        a window reaching past it is short of the oldest ones.
        """
        with self.ops._transaction(write=False):
            rows = self._select("created_at<=? AND COALESCE(ended_at,expires_at)>=? "
                                "ORDER BY created_at,claim_id LIMIT ?", (now, since, limit))
        for row in rows:
            if row["state"] == "active" and row["expires_at"] <= now:  # TTL passed; the next write journals it
                row.update(state="expired", ended_at=row["expires_at"], ended_by="ttl")
        return rows

    def _admit_common(self, actor, body, now):
        request_id = body.get("request_id")
        _check(type(request_id) is str and wire.ID.fullmatch(request_id), "request_id is 32 lowercase hex")
        holder = valid_holder(body.get("holder"), actor)
        ttl = valid_ttl(body.get("ttl"))
        return request_id, holder, ttl

    def _replay(self, request_id, actor, digest):
        """The outcome an earlier identical request recorded, or None."""
        found = self._select("request_key=?", (f"{actor}:{request_id}",))
        if found:
            if self.db.execute("SELECT request_hash FROM fleet_claims WHERE claim_id=?",
                               (found[0]["id"],)).fetchone()[0] != digest:
                raise ClaimError(409, "request_id already names a different request")
            return {"granted": True, "claim": found[0], "replayed": True}
        return None

    def _record(self, kind, actor, request_id, digest, holder, resources, need, purpose, disruptive, ttl, now, extra,
                outside=0, approval="not_required", journal_key=None):
        generation = self.ops._get("collector_generation")
        public = {"action": f"{kind}_claim" if kind == "host" else "change_intent", "target": resources,
                  "holder": holder, "purpose": purpose, "need": need, "disruptive": disruptive,
                  "ttl": ttl} | extra
        try:
            action, created = self.journal._request_locked(
                actor, {"action": public["action"]}, now, generation, scope="coordination",
                request_key=journal_key or request_id, public_request=public, transport=TRANSPORT,
                state="claim_active", origin="operator")
        except ActionConflict:
            created = False  # the journal holds this request_id for another request, its ledger row pruned
        if not created:
            # Its ledger row was pruned from history, but the journal still holds the request: never reopen it.
            raise ClaimError(409, "request_id was already used; send a new one")
        claim_id = secrets.token_hex(16)
        self.db.execute(
            "INSERT INTO fleet_claims (claim_id,kind,state,resources_json,need_json,holder_json,purpose,disruptive,"
            "outside_bytes,approval,action_id,request_key,request_hash,created_at,renewed_at,expires_at,version) "
            "VALUES (?,?,'active',?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
            (claim_id, kind, json.dumps(resources), json.dumps(need), json.dumps(holder), purpose, int(disruptive),
             outside, approval, action["action_id"], f"{actor}:{request_id}", digest,
             now, now, now + ttl))
        self.journal._transition(action, "claim_active", "coordination_granted", now,
                                 detail={"claim_id": claim_id, "expires_at": now + ttl} | extra)
        return self._select("claim_id=?", (claim_id,))[0]

    def _refuse(self, actor, request_id, holder, public, now, outcome):
        """A refusal is journaled as a refused action. A retry with the same request_id is admitted afresh."""
        generation = self.ops._get("collector_generation")
        action, created = self.journal._request_locked(
            actor, {"action": public["action"]}, now, generation, scope="coordination-refused",
            request_key=request_id, public_request=public | {"holder": holder}, transport=TRANSPORT,
            state="claim_requested", origin="operator")
        if created:
            detail = {"reason": outcome["reason"][:300], "holders": [h[:200] for h in outcome.get("holders", [])][:8]}
            self.journal._transition(action, "refused", "coordination_refused", now, detail=detail,
                                     protection="history_only")
        return outcome

    def request_host(self, actor: str, body: dict, budgets: dict, now: int, plan: dict | None = None) -> dict:
        """Admit a host claim by need, optionally on a named host.

        One with ``pause`` (a runner's name, judged by ``plan``: claim_pauses.plan) that has no room as things
        stand, and would have it with that runner stopped, is filed in the controller's inbox.
        """
        _check(type(body) is dict and set(body) <= {"request_id", "holder", "ttl", "purpose", "need", "host", "pause"},
               "a claim is {request_id, holder, ttl, purpose, need, host?, pause?}")
        request_id, holder, ttl = self._admit_common(actor, body, now)
        purpose = valid_purpose(body.get("purpose"))
        need = valid_need(body.get("need"))
        host = body.get("host")
        _check(host is None or (type(host) is str and HOST.fullmatch(host)), "invalid host name")
        pause = body.get("pause")
        _check((pause is None) == (plan is None), "pause names a runner")
        digest = wire.digest({k: body.get(k) for k in ("holder", "ttl", "purpose", "need", "host")}
                             | ({"pause": pause} if pause else {}))
        with self.ops._transaction():
            self._expire(now)
            replay = self._replay(request_id, actor, digest) or self.inbox.replay(actor, request_id, digest)
            if replay:
                return replay
            active = self._active(now)
            _check(len(active) < MAX_ACTIVE, f"the ledger holds its limit of {MAX_ACTIVE} active claims and intents", 503)
            outcome = admit(budgets, active, need, host)
            public = {"action": "host_claim", "target": [f"host:{host}"] if host else [], "need": need,
                      "purpose": purpose, "ttl": ttl}
            if not outcome["granted"] and plan:
                paused = self._with_pause(plan, active, need)
                if paused["granted"]:
                    wanted = {"purpose": purpose, "need": need, "ttl": ttl, "host": plan["host"], "pause": plan["runner"]}
                    request = self.inbox.file_locked(
                        actor, request_id, digest, holder, "exception",
                        f"Pause {plan['runner']} for a claim on {plan['host']} "
                        f"({need['memory_mib'] / 1024:g}G, {need['cpus']} CPUs, {ttl // 60} min): {purpose}",
                        [f"host:{plan['host']}", f"runner:{plan['runner']}"], {"host_claim": wanted}, [], DEFAULT_WAIT, now)
                    return {"granted": False, "pending": True, "request": request, "holders": outcome["holders"],
                            "reason": f"it has room only once {plan['runner']} is paused, which needs approval"}
                outcome = dict(paused, reason=f"{outcome['reason']}; {paused['reason']}")
            if not outcome["granted"]:
                return self._refuse(actor, request_id, holder, public, now, outcome)
            resources = [f"host:{outcome['host']}"]
            claim = self._record("host", actor, request_id, digest, holder, resources, need, purpose, True, ttl, now,
                                 {"left_memory_mib": outcome["left_memory"] // 2 ** 20},
                                 outside=budgets[outcome["host"]]["outside"])
            return {"granted": True, "claim": claim, "host": outcome["host"],
                    "left_memory_mib": outcome["left_memory"] // 2 ** 20}

    def _with_pause(self, plan, active, need) -> dict:
        """``admit`` with the plan's runner stopped, or why it may not be paused."""
        refusal = plan["refusal"]
        other = next((c for c in active if c["pause"] and c["pause"]["uuid"] == plan["uuid"]), None)
        if other:
            refusal = f"{plan['runner']} is already being paused for {_holder_text(other)}"
        if refusal:
            return {"granted": False, "reason": refusal, "holders": []}
        outcome = admit(plan["paused"], active, need, plan["host"])
        return outcome if outcome["granted"] else dict(
            outcome, reason=f"with {plan['runner']} paused: {outcome['reason']}")

    def admit_host_locked(self, actor, request_id, digest, holder, wanted, plan, now, approved_by) -> dict:
        """Record the claim an approved request asked for. Caller holds the transaction.

        With room as things stand it starts at once and pauses nothing. Otherwise it is recorded unstarted:
        its room is promised from now, and ``start`` begins its TTL once the runner has stopped.
        """
        active = self._active(now)
        _check(len(active) < MAX_ACTIVE, f"the ledger holds its limit of {MAX_ACTIVE} active claims and intents", 503)
        need, host, pause, ttl = wanted["need"], wanted["host"], None, wanted["ttl"]
        outcome = admit(plan["budgets"], active, need, host)
        if not outcome["granted"]:
            outcome = self._with_pause(plan, active, need)
            if not outcome["granted"]:
                raise ClaimError(409, f"it cannot be admitted now: {outcome['reason']}")
            pause = {"runner": plan["runner"], "uuid": plan["uuid"], "ttl": ttl, "started_at": None,
                     "note": f"approved; {plan['runner']} is about to be paused"}
            ttl = START_LIMIT
        claim = self._record("host", actor, request_id, digest, holder, [f"host:{host}"], need, wanted["purpose"], True,
                             ttl, now, {"approval": approval_of(approved_by)}
                             | ({"pause": plan["runner"], "starts_by": now + ttl} if pause else {}),
                             outside=plan["budgets"][host]["outside"], approval=approval_of(approved_by),
                             journal_key=f"{request_id}:admitted")
        if pause:
            self.db.execute("UPDATE fleet_claims SET pause_json=? WHERE claim_id=?", (json.dumps(pause), claim["id"]))
        return self.get_locked(claim["id"])

    def pause_note(self, claim_id: str, note: str | None, now: int) -> None:
        """What an active claim's pause waits for, shown with the claim; written only when it changes."""
        with self.ops._transaction(write=False):
            row = self.get_locked(claim_id)
        if row is None or not row["pause"] or row["pause"].get("note") == note:
            return
        with self.ops._transaction():
            row = self.get_locked(claim_id)
            if row["state"] == "active" and row["expires_at"] > now:
                self.db.execute("UPDATE fleet_claims SET pause_json=?,version=version+1 WHERE claim_id=?",
                                (json.dumps(row["pause"] | {"note": note}), claim_id))

    def start(self, claim_id: str, budget: dict | None, now: int) -> str | None:
        """Begin an approved claim whose runner has stopped: its TTL counts from now. Why it cannot yet, or None."""
        if budget is None or budget["blocked"]:
            return "waiting for its host: " + (budget["blocked"] if budget else "no agent reports it")
        with self.ops._transaction():
            self._expire(now)
            row = self.get_locked(claim_id)
            if row is None or row["state"] != "active" or not row["pause"] or row["pause"]["started_at"]:
                return None
            # Nothing of the claim runs yet, so all that is measured outside runners now was there before it.
            active = [dict(c, outside_bytes=budget["outside"]) if c["id"] == claim_id else c for c in self._active(now)]
            room = headroom(budget, active)
            if room["memory"] < 0 or room["cpus"] < 0:
                short = f"{_gib(-room['memory'])} memory" if room["memory"] < 0 else f"{-room['cpus']:g} CPUs"
                return f"waiting for {short} more on {budget['host']}"
            expires = now + row["pause"]["ttl"]
            if row["capped"]:  # shortened before it started
                expires = min(expires, row["capped"]["until"])
            self.db.execute("UPDATE fleet_claims SET expires_at=?,renewed_at=?,outside_bytes=?,pause_json=?,"
                            "version=version+1 WHERE claim_id=?",
                            (expires, now, budget["outside"],
                             json.dumps(row["pause"] | {"started_at": now, "note": None}), claim_id))
            self._journal(row, "claim_active", "coordination_started", now,
                          {"expires_at": expires, "paused": row["pause"]["runner"]})
        return None

    def declare_intent(self, actor: str, body: dict, now: int) -> dict:
        """Declare an infrastructure change on named resources.

        One that overlaps active holds is not refused: it is filed in the
        controller's inbox as a pending request, and admitted when the
        controller or a person approves it or when its conflicts end.
        """
        _check(type(body) is dict and set(body) <= {"request_id", "holder", "ttl", "summary", "resources", "disruptive",
                                                    "wait"},
               "an intent is {request_id, holder, ttl, summary, resources, disruptive, wait?}")
        request_id, holder, ttl = self._admit_common(actor, body, now)
        summary = valid_purpose(body.get("summary"), "summary")
        resources = valid_resources(body.get("resources"))
        disruptive = body.get("disruptive", True)
        _check(type(disruptive) is bool, "disruptive is true or false")
        wait = body.get("wait", DEFAULT_WAIT)
        _check(type(wait) is int and MIN_TTL <= wait <= MAX_TTL, f"wait is {MIN_TTL}..{MAX_TTL} seconds")
        digest = wire.digest({k: body.get(k) for k in ("holder", "ttl", "summary", "resources", "disruptive", "wait")})
        intent = {"summary": summary, "resources": resources, "disruptive": disruptive, "ttl": ttl}
        with self.ops._transaction():
            self._expire(now)
            replay = self._replay(request_id, actor, digest) or self.inbox.replay(actor, request_id, digest)
            if replay:
                return replay
            active = self._active(now)
            waiting = self.inbox.waiting_locked(now, overtaking={"disruptive": disruptive, "ends_at": now + ttl})
            found = conflicts(active + waiting, resources, disruptive)
            if found:
                request = self.inbox.file_locked(actor, request_id, digest, holder, "intent", summary, resources,
                                                 {"intent": intent}, found, wait, now)
                return {"granted": False, "pending": True, "request": request,
                        "reason": "it overlaps active holds" + ("" if disruptive else " that are disruptive"),
                        "holders": [_holder_text(c) for c in found]}
            return {"granted": True, "claim": self.admit_intent_locked(actor, request_id, digest, holder, intent, now,
                                                                       cap=self.inbox.overtake_cap_locked(intent, now))}

    def admit_intent_locked(self, actor, request_id, digest, holder, intent, now, approved_by=None, cap=None) -> dict:
        """Record an intent: a routine one, or one an inbox request approved. Caller holds the transaction.

        ``cap`` (``{"until", "by", "verb", "reason"}``) bounds its renewals: an intent admitted ahead of waiting
        intents may not be renewed past the earliest of their starts."""
        _check(len(self._active(now)) < MAX_ACTIVE,
               f"the ledger holds its limit of {MAX_ACTIVE} active claims and intents", 503)
        claim = self._record("intent", actor, request_id, digest, holder, intent["resources"],
                             {"memory_mib": 0, "cpus": 0}, intent["summary"], intent["disruptive"], intent["ttl"], now,
                             ({"approval": approval_of(approved_by)} if approved_by else {})
                             | ({"capped_until": cap["until"]} if cap else {}),
                             approval=approval_of(approved_by),
                             # the inbox request's own journal action holds request_id
                             journal_key=f"{request_id}:admitted" if approved_by else None)
        if not cap:
            return claim
        self.db.execute("UPDATE fleet_claims SET capped_json=? WHERE claim_id=?", (json.dumps(cap), claim["id"]))
        return self._select("claim_id=?", (claim["id"],))[0]

    def active_locked(self, now) -> list[dict]:
        """The active holds, TTLs journaled first. Caller holds the transaction."""
        self._expire(now)
        return self._active(now)

    def get_locked(self, claim_id) -> dict | None:
        found = self._select("claim_id=?", (claim_id,))
        return found[0] if found else None

    def preempt_locked(self, claim_id: str, by: str, reason: str, now: int, shorten_to: int | None = None) -> dict | None:
        """End or shorten another session's hold on an approved inbox request. Caller holds the transaction.

        Returns the hold as it now is, or None when it had already ended (its
        TTL passed or its holder released it before the decision).
        """
        self._expire(now)
        row = self.get_locked(claim_id)
        if row is None or row["state"] != "active":
            return None
        if shorten_to is not None:
            expires = min(row["expires_at"], now + shorten_to)
            self.db.execute("UPDATE fleet_claims SET expires_at=?,capped_json=?,version=version+1 WHERE claim_id=?",
                            (expires, json.dumps({"until": expires, "by": by, "reason": reason}), claim_id))
            self._journal(row, "claim_active", "coordination_shortened", now,
                          {"expires_at": expires, "shortened_by": by, "reason": reason})
        else:
            state = "released" if row["kind"] == "host" else "closed"
            self.db.execute("UPDATE fleet_claims SET state=?,ended_at=?,ended_by=?,end_reason=?,version=version+1 "
                            "WHERE claim_id=?", (state, now, by, reason, claim_id))
            self._journal(row, f"claim_{state}", "coordination_preempted", now,
                          {"ended_by": by, "forced": True, "reason": reason}, ended=True)
        return self.get_locked(claim_id)

    def _own(self, claim_id, actor, body, now, fields):
        _check(type(claim_id) is str and wire.ID.fullmatch(claim_id), "claim ID is 32 lowercase hex")
        _check(type(body) is dict and set(body) <= fields, "unexpected fields: " + ", ".join(sorted(set(body) - fields)))
        self._expire(now)
        found = self._select("claim_id=?", (claim_id,))
        _check(found, "no such claim or intent", 404)
        row = found[0]
        _check(row["state"] == "active", f"it is already {row['state']}" + (
            f" by {row['ended_by']}" + (f" ({row['end_reason']})" if row.get("end_reason") else "")
            if row.get("ended_by") else ""), 409)
        session = body.get("session")
        _check(type(session) is str and SESSION.fullmatch(session), "session names the holding session")
        if row["holder"]["login"] != actor or row["holder"]["session"] != session:
            _check(body.get("force") is True and row["holder"]["login"] == actor,
                   f"held by {row['holder']['login']}/{row['holder']['session']}; only that session, or the same login "
                   "with force and a reason, may change it", 403)
        return row

    def renew(self, claim_id: str, actor: str, body: dict, now: int, *, reserved: dict | None = None) -> dict:
        """Move a hold's expiry. A host claim on a ``reserved`` host (name -> purpose) runs on to the end it has."""
        with self.ops._transaction():
            row = self._own(claim_id, actor, body, now, {"session", "ttl"})
            ttl = valid_ttl(body.get("ttl"))
            _check(not row["pause"] or row["pause"]["started_at"],
                   "it has not started: its time begins once its runner has stopped", 409)
            expires = now + ttl
            capped = row["capped"]
            _check(not capped or expires <= capped["until"],
                   f"{capped and capped['by']} {capped and capped.get('verb', 'shortened')} it to end by "
                   f"{capped and capped['until']} "
                   f"({capped and capped['reason']}); it cannot be renewed past that", 409)
            for host in (item[5:] for item in row["resources"] if row["kind"] == "host"):
                purpose = (reserved or {}).get(host.lower())
                _check(not purpose or expires <= row["expires_at"],
                       f"{host} is {RESERVED}{purpose}; this claim runs until {row['expires_at']} and cannot be "
                       "renewed past that", 409)
            _check(expires - row["created_at"] <= MAX_LIFETIME,
                   f"a hold lives at most {MAX_LIFETIME // 3600} h; release it and make a new one", 409)
            self.db.execute("UPDATE fleet_claims SET renewed_at=?,expires_at=?,version=version+1 WHERE claim_id=?",
                            (now, expires, claim_id))
            self._journal(row, "claim_active", "coordination_renewed", now, {"expires_at": expires})
            return {"ok": True, "claim": self._select("claim_id=?", (claim_id,))[0]}

    def end(self, claim_id: str, actor: str, body: dict, now: int) -> dict:
        """Release a host claim or close an intent."""
        with self.ops._transaction():
            row = self._own(claim_id, actor, body, now, {"session", "reason", "force"})
            reason = valid_purpose(body["reason"], "reason") if body.get("reason") is not None else None
            forced = row["holder"]["session"] != body["session"]
            _check(not forced or reason, "force needs a reason")
            state = "released" if row["kind"] == "host" else "closed"
            by = f"{actor}/{body['session']}"
            self.db.execute("UPDATE fleet_claims SET state=?,ended_at=?,ended_by=?,end_reason=?,version=version+1 "
                            "WHERE claim_id=?", (state, now, by, reason, claim_id))
            self._journal(row, f"claim_{state}", f"coordination_{state}", now,
                          {"ended_by": by, "forced": forced, "reason": reason}, ended=True)
            return {"ok": True, "claim": self._select("claim_id=?", (claim_id,))[0]}


def firecracker_charges(claims: list[dict], worker_hosts: dict, workers: list[str]) -> list[dict]:
    """What the Firecracker controller must take out of each worker's offer: every host claim on its host.

    Two workers can share one host (their offers are slices of it), so a
    claim is charged in full to each of them.
    """
    charges = []
    for worker in workers:
        host = worker_hosts.get(worker, worker)
        for claim in claims:
            if claim["kind"] == "host" and f"host:{host}" in claim["resources"]:
                charges.append({"worker": worker, "claim": claim["id"], "vcpus": claim["need"]["cpus"],
                                "memory_mib": claim["need"]["memory_mib"]})
    return charges
