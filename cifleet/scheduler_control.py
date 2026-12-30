"""Controller-side scheduler state. Never consult the collector during teardown."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict
import fcntl
import hashlib
from http.client import HTTPException
import json
import sqlite3
import subprocess
import sys
from time import monotonic, time
from traceback import walk_tb
from urllib.error import HTTPError

from . import tick_history, tiers as tier_rules, vm_fairness, vm_room, vm_tiers
from .forgejo import REQUEST_DEADLINE
from .firecracker import SCRATCH_MINIMUM
from .firecracker_guest import CONTAINER_OVERHEAD_MIB
from .firecracker_registry import WorkerRegistry
from .ledger_connection import NestedLedgerWrite
from .scheduler_plane import EXECUTOR_DECISIONS, HOST_ACTIONS, QUEUE_STATUS_LIMIT, QUEUE_COVERAGE_LIMIT, COVERAGE_FIELDS, CATALOG_MISS_FIELDS, REASON_LIMIT, NoProfile, Oversize, judge_size
from .vm_content import CONTENT_STATUSES, ContentCache
from .vm_leases import MAX_ACTIVE_LEASES, LeaseStore, Resources, cache_affinity_hint, offered_lease_limit
from .vm_canary import OwnerRouteChanged, reconcile_canary
from .vm_placement import (
    _scan_scope,
    MAX_CATALOG_MISSES, MAX_POLICIES, AttemptSize, TickPlan, TickReads, container_margins, eligible_attempts,
    policy_name_matches,
    pool_capable, queue_order, report_refusals, select_attempt, place_on_hosts,
)


def identity(job, repo_id):
    return {key: getattr(job, key) for key in ("repo", "run_id", "job_id", "attempt")} | {"repo_id": repo_id}


@contextmanager
def scheduler_tick_lock(ledger_path):
    """Exclude every Scheduler tick on this ledger without waiting."""
    with ledger_path.with_suffix(".scheduler.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


IDLE_STATUSES = ("no_eligible_job", "no_capacity", "active_reservation", "yielded")
# A tick launches at most this many executors unless the config names another
# bound (``scheduler.max_launches_per_tick``, outside the pinned binding).
DEFAULT_LAUNCHES_PER_TICK = 8
# A host request's policy index, kept privately and never sent to the collector.
POLICY_KEY = "_policy"


def public(preference):
    return {key: value for key, value in preference.items() if not key.startswith("_")} if preference else preference


def _size_cap(cap) -> Resources:
    if not isinstance(cap, dict) or set(cap) != {"vcpus", "memory_mib", "disk_bytes"}:
        raise ValueError("a catalog-sized fleet needs max_profile {vcpus, memory_mib, disk_bytes}")
    return Resources(**cap)


def _image_bytes(value) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("a catalog-sized fleet needs the pinned image's size in image_bytes")
    return value


class SchedulerControl:
    def __init__(self, ledger, config, workers, policy, profile=None, added=(), policies=None,
                 worker_images=None):
        """``profile`` None sizes every job from the collector's catalog.

        ``policies`` lists ``(PlacementPolicy, image_sha256)`` pairs, tried in
        order each tick; by default the one ``policy`` with the fleet image.
        ``worker_images`` names the one image each worker serves.
        An added worker may instead declare its image in its registry row;
        it serves that image only while its owner's offer attests it.
        """
        self.ledger = ledger
        self.workers = workers
        self.policies = list(policies) if policies else [(policy, config["image_sha256"])]
        if not 1 <= len(self.policies) <= MAX_POLICIES:
            raise ValueError(f"a fleet places one to {MAX_POLICIES} policies")
        # A class is keyed by its repository and label: it takes every job with
        # that label, so no other policy may share the label.
        keys = [(item.repo, item.label) if item.is_class else (item.workflow, item.job_name, item.label)
                for item, _ in self.policies]
        if len(set(keys)) != len(keys):
            raise ValueError("two policies place the same job")
        for i, (first, _) in enumerate(self.policies):
            for second, _ in self.policies[i + 1:]:
                if (first.is_class or second.is_class) and first.label == second.label:
                    raise ValueError("a class policy's label belongs to it alone")
                # A templated name can match another policy's name: one job
                # would then belong to whichever policy comes first.
                if (first.workflow == second.workflow and first.label == second.label
                        and (policy_name_matches(first.job_name, second.job_name)
                             or policy_name_matches(second.job_name, first.job_name))):
                    raise ValueError("two policies place the same job")
        self.fair_policies = [i for i, (p, _) in enumerate(self.policies) if p.fair_wait_seconds is not None]
        # The policies that share an ``order_group``, by the first one's index; the
        # others' own places are empty. The list itself never moves: an index
        # names its policy to executors, host requests and the fairness tables.
        members = {}
        for index, (item, _) in enumerate(self.policies):
            if item.order_group is not None:
                members.setdefault(item.order_group, []).append(index)
        self.order_groups = {index: tuple(group) if index == group[0] else ()
                             for group in members.values() for index in group}
        self.plan_ahead = vm_room.settings(config["placement"])
        self.container_margins = container_margins(config["placement"])
        self.blocked = {}  # place -> the jobs the last scan found no room for
        self.tiers = vm_tiers.settings(config["placement"])
        kinds = [item[0].background for item in self.policies]
        if kinds != sorted(kinds):
            # A background policy yields to the policies before it, so every one of them must be first.
            raise ValueError("background policies come after every other policy")
        limit = config["placement"].get("max_leases", 1)
        if any(kinds) and limit != "offers" and (type(limit) is not int or limit < 2):
            # A background lease never takes the fleet's last slot, so it needs at least two.
            raise ValueError("background policies need placement.max_leases of at least 2")
        self.worker_images = {name: (worker_images or {}).get(name, config["image_sha256"]) for name in workers}
        policy = self.policies[0][0]
        self.policy = policy
        self.profile = profile
        self.from_catalog = profile is None
        if not self.from_catalog and any(item.host_mode for item, _ in self.policies):
            raise ValueError("host mode needs catalog sizing")
        if not self.from_catalog and any(item.is_class for item, _ in self.policies):
            raise ValueError("a class policy needs catalog sizing")
        self.profile_key = None
        self.profile_error = None
        # The reviewed maximum and the pinned image size bound catalog sizes.
        self.max_profile = self.image_bytes = None
        # Each policy may bound its own sizes, for its own image; by default
        # the fleet's reviewed maximum and image size apply.
        self.limits = [(None, None)] * len(self.policies)
        own_limits = False
        if self.from_catalog:
            entries = config["placement"].get("policies")
            if entries is None:
                # A single-policy config may bound its one policy itself.
                single = config["placement"].get("policy") if len(self.policies) == 1 else None
                entries = [single if isinstance(single, dict) else {}] * len(self.policies)
            if len(entries) != len(self.policies):
                raise ValueError("policy size bounds must align with the configured policies")
            self.limits = []
            sizes = {config["image_sha256"]: _image_bytes(config.get("image_bytes"))}
            for entry, (_, image) in zip(entries, self.policies):
                own_limits = own_limits or "max_profile" in entry or "image_bytes" in entry
                size = _image_bytes(entry.get("image_bytes", sizes.get(image, config.get("image_bytes"))))
                # The size belongs to the image: every policy on one image agrees on it.
                if sizes.setdefault(image, size) != size:
                    raise ValueError("policies on one image must give it one image_bytes")
                self.limits.append((_size_cap(entry.get("max_profile", config.get("max_profile"))), size))
            # The fleet values stay required: they bound the binding and any
            # policy that does not name its own.
            self.max_profile = _size_cap(config.get("max_profile"))
            self.image_bytes = _image_bytes(config.get("image_bytes"))
        self.image = config["image_sha256"]
        self.enabled = config["placement"].get("enabled") is True
        # Each placed attempt runs in its own executor; the tick only decides.
        # "offers" leaves the workers' offers as the only limit: each tick
        # derives it from them (offered_lease_limit), and an executor, whose
        # reservation charges its host's offer atomically, uses the ceiling.
        self.offered_leases = config["placement"].get("max_leases") == "offers"
        self.max_leases = MAX_ACTIVE_LEASES if self.offered_leases else config["placement"].get("max_leases", 1)
        if type(self.max_leases) is not int or not 1 <= self.max_leases <= MAX_ACTIVE_LEASES:
            raise ValueError(f'placement.max_leases must be an integer from 1 to {MAX_ACTIVE_LEASES} or "offers"')
        # Class jobs the catalog could not size this tick, by name (/api/scheduler).
        self.catalog_misses = []
        self.launch = None
        # ``{run_id: place_run}`` for this tick only: runs whose jobs count from an earlier run (queue_order).
        self.places = {}
        self.refusals = {}  # policy index -> the waiting jobs it refused this tick
        # How many executors one tick may launch. Not pinned: it bounds only
        # how fast the tick fills room the leases and offers already allow.
        self.launches_per_tick = config["scheduler"].get("max_launches_per_tick", DEFAULT_LAUNCHES_PER_TICK)
        if type(self.launches_per_tick) is not int or not 1 <= self.launches_per_tick <= MAX_ACTIVE_LEASES:
            raise ValueError(f"scheduler.max_launches_per_tick must be an integer from 1 to {MAX_ACTIVE_LEASES}")
        self.candidates = config["scheduler"].get("candidates", [])
        if (not isinstance(self.candidates, list) or any(not isinstance(name, str) for name in self.candidates)
                or len(set(self.candidates)) != len(self.candidates) or set(self.candidates) - workers.keys()):
            raise ValueError("scheduler candidates must be distinct, preprovisioned worker names")
        # Workers an operator added later are candidates too. They are not in
        # the binding, so adding one never needs a new ledger.
        # ``added`` holds their registry rows as read before this tick.
        self.added_rows = {row["host"]: row for row in added}
        self.added = tuple(self.added_rows)
        if set(self.added) - workers.keys() or set(self.added) & {row["host"] for row in config["workers"]}:
            raise ValueError("added workers must be registered and outside the pinned configuration")
        # The image each added worker declares, outside the binding like the
        # worker itself. A pinned worker_images entry for the same name must
        # agree; otherwise the worker serves nothing (None), never the fleet
        # image. ``attested`` holds the image each declared worker's offer
        # attested this tick, None if it attested none.
        self.declared_images = {}
        for name, row in self.added_rows.items():
            if "image_sha256" in row:
                declared = row["image_sha256"]
                self.declared_images[name] = declared if (worker_images or {}).get(name, declared) == declared else None
        self.attested = {}
        # ``placement.tiers`` (tiers, vm_tiers), outside the binding like ``worker_order``.
        # A worker no tier lists is in the first tier, so it is never gated.
        # A tier is judged on the jobs of the foreground policies that could
        # place on one of its workers, by the configuration alone
        # (``tier_users``). It is open or closed to each policy over the tiers
        # where that policy has a worker admitted now (``open_hosts``).
        self.tier_users, self.tier_usable = [], {}
        # This tick's judgment: the view, whether each tier's own ``open_when`` holds, the workers
        # admitted, the waiting jobs it counts and the repositories whose queue it could not read.
        # Then the view last sent to the collector.
        self.tier_view = self.tier_held = self.tier_admitted = self.tier_waits = self.tier_sent = None
        self.tier_unread = []
        if self.tiers is not None:
            ranks = tier_rules.ranks(self.tiers)
            self.tier_rank = lambda name: ranks.get(name, ranks[None])
            self.tier_users = [set() for _ in self.tiers]
            for index, (item, image) in enumerate(self.policies):
                self.tier_usable[index] = {
                    name for name in workers if (item.hosts is None or name in item.hosts)
                    and (self.declared_images[name] if name in self.declared_images
                         else self.worker_images[name]) == image}
                for at in () if item.background else {self.tier_rank(name) for name in self.tier_usable[index]}:
                    self.tier_users[at].add(index)
        # Unset content fields are left out, so commit-pinned ledgers keep the
        # binding they were initialized with.
        def pin(item):
            # Unset optional fields are left out, so older ledgers keep their binding.
            # ``hosts`` is never pinned: like an added worker it changes as
            # slots join, and every lease keeps the host it was reserved on.
            # So editing or removing the list changes where the policy may
            # place without a new ledger, within the workers its image allows:
            # review such an edit like a worker change.
            # Nor is ``order_group``: it only picks which policy a tick asks
            # first. No index moves, an executor runs the exact attempt it was
            # given, and nothing in the ledger records the order.
            # Nor is ``use_cache_disk``: it only withholds the disk of the
            # pinned ``cache_pool``, and turning it back gives no other.
            return {key: value for key, value in asdict(item).items()
                    if key not in ("hosts", "order_group", "use_cache_disk")
                    and not ((key in ("content", "content_version", "catalog_workflow", "max_leases", "fair_wait_seconds",
                                      "events", "refs")
                             and value is None)
                            or (key in ("same_repository", "background", "host_mode", "uncapped_container")
                                and value is False)
                            or (key == "scope" and value == "job")
                            # A class always names its pool, so it is always pinned.
                            or (key == "cache_pool" and value == "test" and item.scope == "job"))}

        pinned = pin(policy)
        if len(self.policies) > 1 or self.policies[0][1] != self.image or worker_images or own_limits:
            pinned = [[pin(item), image] for item, image in self.policies] + [
                {"worker_images": dict(sorted((worker_images or {}).items()))}]
            if own_limits:
                # Only a config that bounds a policy itself pins the list, so
                # existing ledgers keep their binding.
                pinned.append({"limits": [[asdict(cap), size] for cap, size in self.limits]})
        self.binding = hashlib.sha256(json.dumps(
            [config["workers"], self.candidates, config["forge_origin"], self.image, pinned,
             asdict(profile) if profile is not None else {
                 "source": "catalog", "max": asdict(self.max_profile), "image_bytes": self.image_bytes},
             config["scheduler"]["origin"]], sort_keys=True).encode()).hexdigest()
        if self.from_catalog:
            # The first policy's bounds are current until a tick picks another.
            self.max_profile, self.image_bytes = self.limits[0]

    def tick_lock(self):
        return scheduler_tick_lock(self.ledger.path)

    def initialize(self, generation: int = 0):
        """Create the enrollment, starting at ``generation`` for a replacement ledger."""
        if type(generation) is not int or not 0 <= generation < 2**63:
            raise ValueError("invalid starting scheduler generation")
        with self.tick_lock(), self.ledger.exclusive_execution(wait=False), closing(self.ledger._connect()) as db, db:
            if self.ledger.active() is not None:
                raise RuntimeError("scheduler enrollment requires an idle lease ledger")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS fleet_scheduler (
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
                    binding TEXT NOT NULL, generation INTEGER NOT NULL,
                    hosts TEXT NOT NULL, preference TEXT, decision TEXT, manual_outcome TEXT
                );
                CREATE TABLE IF NOT EXISTS fleet_scheduler_admission (
                    resource_id TEXT PRIMARY KEY, host TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS fleet_scheduler_guard_insert
                BEFORE INSERT ON vm_leases
                WHEN NOT EXISTS (SELECT 1 FROM fleet_scheduler_admission
                                 WHERE resource_id=NEW.resource_id AND host=NEW.host)
                BEGIN
                    SELECT RAISE(ABORT, 'managed scheduler admission required');
                END;
                CREATE TRIGGER IF NOT EXISTS fleet_scheduler_guard_replace
                BEFORE UPDATE OF resource_id,host ON vm_leases
                WHEN NOT EXISTS (SELECT 1 FROM fleet_scheduler_admission
                                 WHERE resource_id=NEW.resource_id AND host=NEW.host)
                BEGIN
                    SELECT RAISE(ABORT, 'managed scheduler admission required');
                END;
                CREATE TABLE IF NOT EXISTS fleet_scheduler_results (
                    id TEXT PRIMARY KEY, command TEXT NOT NULL, result TEXT NOT NULL
                );
            """)
            if self.fair_policies:
                vm_fairness.initialize(db)
            # Candidates and added workers start held until the Scheduler enrolls them.
            held = set(self.candidates) | set(self.added)
            flags = {name: {"enabled": name not in held, "drain": False,
                            "enrolled": name not in held} for name in self.workers}
            db.execute("INSERT OR IGNORE INTO fleet_scheduler VALUES (1,?,?,?,NULL,NULL,NULL)",
                       (self.binding, generation, json.dumps(flags)))
            self.load(db)

    def load(self, db):
        row = db.execute("SELECT binding,generation,hosts,preference,decision,manual_outcome FROM fleet_scheduler").fetchone()
        if row is None or row[0] != self.binding:
            raise RuntimeError("scheduler enrollment is missing or differs from its pinned controller configuration")
        _, self.generation, hosts, preference, decision, manual = row
        self.flags = json.loads(hosts)
        # The registry was read before this tick took its lock. If a worker
        # was removed or re-added since, this tick's routes are stale; stop
        # before acting on them, and the next tick reads the registry again.
        registered = {row["host"]: row for row in WorkerRegistry.rows_in(db)}
        if any(registered.get(name) != row for name, row in self.added_rows.items()):
            raise RuntimeError("the added worker registry changed during this tick; retry")
        for name in list(self.flags):
            if name not in self.workers:
                if self.flags[name]["enrolled"]:
                    raise RuntimeError(f"restore the owner route of enrolled worker {name}")
                del self.flags[name]
        for name in self.added:
            # A newly added worker starts held: enroll, enable and resume it.
            self.flags.setdefault(name, {"enabled": False, "drain": False, "enrolled": False})
        self.preference = json.loads(preference) if preference else None
        self.decision = json.loads(decision) if decision else None
        self.manual_outcome = json.loads(manual) if manual else None

    def save(self, db):
        db.execute("UPDATE fleet_scheduler SET generation=?,hosts=?,preference=?,decision=?,manual_outcome=? WHERE singleton=1",
                   (self.generation, json.dumps(self.flags), json.dumps(self.preference),
                    json.dumps(self.decision), json.dumps(self.manual_outcome)))

    def _observe(self, worker):
        declared = worker.host in self.declared_images
        if declared:
            self.attested[worker.host] = None
        try:
            capacity = worker.observe_capacity()
            if capacity.host != worker.host or capacity.authority != worker.authority:
                return worker.host, "unverified", None
            if declared:
                # Only an offer the owner validated carries an attested image.
                attested = getattr(worker, "attested_image", None)
                self.attested[worker.host] = attested if isinstance(attested, str) else None
            return worker.host, "reachable" if worker.fresh_offer else "busy", capacity
        except (OSError, RuntimeError, KeyError, TypeError, ValueError):
            return worker.host, "unavailable", None

    def serves(self, name) -> bool:
        """Whether worker ``name`` serves the current policy's image.

        A pinned or undeclared worker serves its configured image, as before.
        A worker that declares its image serves it only once its owner's
        offer attests that same image; an executor, which observed nothing
        yet, asks the owner first. A mismatch or no attestation serves no
        policy, and never falls back to the fleet image.
        """
        if name not in self.declared_images:
            return self.worker_images.get(name) == self.image
        declared = self.declared_images[name]
        if declared is None or declared != self.image:
            return False
        if name not in self.attested:
            self._observe(self.workers[name])
        return self.attested.get(name) == declared

    def observe(self):
        with ThreadPoolExecutor(max_workers=len(self.workers)) as pool:
            return {name: (health, capacity) for name, health, capacity in pool.map(self._observe, self.workers.values())}

    def collector_decision(self, client):
        """The decision in the collector's vocabulary.

        An older collector does not know executor statuses: a launched attempt
        is shown as reserving, and an executor error stays in the ledger only.
        """
        decision = self.decision
        if decision and decision["status"] in EXECUTOR_DECISIONS:
            try:
                supported = client is not None and client.supports_executor_decisions()
            except (OSError, ValueError, HTTPException):
                supported = False
            if not supported:
                if decision["status"] in ("launched", "already_launched"):
                    return dict(decision, status="reserving")
                return None
        return decision

    def snapshot(self, observations):
        lease = self.ledger.active_evidence()
        busy = self.ledger.active_hosts()
        cordons = self.ledger.agent_cordons()
        rows = []
        for name, flags in self.flags.items():
            health, offer = observations[name]
            occupied = name in busy
            free = (asdict(offer.available) if self.enabled and flags["enabled"] and flags["enrolled"]
                    and not flags["drain"] and health == "reachable" and not occupied
                    and name not in cordons else None)
            fresh = self.verified(name, observations)
            if not fresh:
                free = None
            drain = ("draining" if occupied or not fresh or not self.workers[name].empty_verified
                     else "drained") if flags["drain"] else "none"
            rows.append({"name": name, "health": health, "enabled": flags["enabled"], "enrolled": flags["enrolled"],
                         "drain": drain, "available": free, "valid_until": offer.valid_until if offer else 0})
        if self.cordons_supported():
            for row in rows:
                row["cordon"] = cordons.get(row["name"])
        claims = self.claims_supported()
        if claims:
            # The collector charges claims against these: what leases hold, and which claims this controller charges.
            reserved = self.ledger.reserved_by_host()
            for row in rows:
                row["reserved"] = reserved.get(row["name"], {"vcpus": 0, "memory_mib": 0, "disk_bytes": 0})
        view = {"generation": self.generation, "mode": "enabled" if self.enabled else "disabled",
                "hosts": rows, "lease": lease, "decision": self.collector_decision(getattr(self, "client", None)),
                "preference": public(self.preference),
                "manual_outcome": self.manual_outcome if self.manual_outcome is None
                or self.manual_outcome["request_id"] not in self.unacknowledged() else None}
        if getattr(self, "queue_observations", None) is not None:
            view["queue_status"] = self.queue_observations
        if self.catalog_misses and self.catalog_misses_supported():
            # Class jobs left waiting because the catalog cannot size them, by name.
            unique = {(miss["run_id"], miss["job_id"], miss["attempt"]): miss for miss in self.catalog_misses}
            sizes = self.client_supports("supports_catalog_miss_sizes")
            view["catalog_misses"] = [miss if sizes else {key: miss[key] for key in CATALOG_MISS_FIELDS}
                                      for miss in list(unique.values())[:MAX_CATALOG_MISSES]]
        classes = [{"repo": item.repo, "label": item.label, "max": asdict(cap)}
                   for (item, _), (cap, _) in zip(self.policies, self.limits) if item.is_class and cap is not None]
        if classes and self.client_supports("supports_label_classes"):
            # The classes this controller serves and their ceilings: drift compares them with the roster.
            view["label_classes"] = classes
        if self.tiers is not None and self.client_supports("supports_tiers"):
            # Before this tick has judged, the last tick's judgment still stands.
            tiers = self.tier_view or vm_tiers.last_view(self.ledger, self.tiers, int(time()))
            if tiers:
                view["tiers"] = self.tier_sent = tiers
        trusted = next((item for item, _ in self.policies if item.trust is not None), None)
        if trusted is not None:
            view["trust"] = trusted.trust
        if claims:
            view["claims_charged"] = sorted({charge["claim"] for charge in self.ledger.claim_charges()})
        return view

    def cordons_supported(self) -> bool:
        """Whether this tick's collector sends agent cordons and accepts them back in host rows."""
        client = getattr(self, "client", None)
        try:
            return client is not None and getattr(client, "supports_cordons", lambda: False)() is True
        except (OSError, ValueError, HTTPException):
            return False

    def client_supports(self, capability: str) -> bool:
        """Whether this tick's collector accepts one more snapshot field (a ``supports_…`` call)."""
        client = getattr(self, "client", None)
        try:
            return client is not None and getattr(client, capability, lambda: False)() is True
        except (OSError, ValueError, HTTPException):
            return False

    def catalog_misses_supported(self) -> bool:
        """Whether this tick's collector accepts and shows jobs the catalog cannot size or hold."""
        return self.client_supports("supports_catalog_misses")

    def claims_supported(self) -> bool:
        """Whether this tick's collector sends host claims; reservations are then charged for them."""
        client = getattr(self, "client", None)
        try:
            return client is not None and client.supports_claims() is True
        except (OSError, ValueError, HTTPException):
            return False

    # The host requests the collector still sent in its last reply: it has not taken their results yet.
    # Kept in the ledger, since each tick is a new process. An older release ignores the table.
    UNACKNOWLEDGED = "CREATE TABLE IF NOT EXISTS fleet_scheduler_unacknowledged (id TEXT PRIMARY KEY)"

    def unacknowledged(self) -> set:
        with closing(self.ledger._connect()) as db:
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='fleet_scheduler_unacknowledged'").fetchone() is None:
                return set()
            return {item for item, in db.execute("SELECT id FROM fleet_scheduler_unacknowledged")}

    def exchange(self, client, observations, results=()):
        """Send this tick's state, and return the operations the collector still waits on.

        The collector refuses a snapshot whose ``manual_outcome`` names a
        request it holds no acknowledgement of. Only its own reply shows that
        it does: a reply lists every operation still pending. So each reply is
        recorded before anything in it is applied, and ``snapshot`` holds back
        the outcome of a request listed there. A lost exchange changes
        nothing, and the next reply settles it.
        """
        view = self.snapshot(observations)
        commands = client.exchange(view, results) if results else client.exchange(view)
        pending = {command["id"] for command in commands if command["action"] == "prefer"}
        if pending != self.unacknowledged():
            with closing(self.ledger._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(self.UNACKNOWLEDGED)
                db.execute("DELETE FROM fleet_scheduler_unacknowledged")
                db.executemany("INSERT INTO fleet_scheduler_unacknowledged VALUES (?)", [(item,) for item in pending])
        return commands

    def finish_served(self):
        """End the host request whose attempt now holds a lease: it has nothing left to decide.

        The generation stays, so an operation sent meanwhile still applies.
        """
        wanted = self.preference
        host = wanted and self.ledger.attempt_host(wanted["run_id"], wanted["job_id"], wanted["attempt"])
        if host:
            self.finish_preference("completed" if host == wanted["host"] else "preferred_unavailable")
            with closing(self.ledger._connect()) as db, db:
                self.save(db)

    def apply(self, forge, command, observations):
        """Apply one operation once, and return its result; the same ID returns the recorded one.

        Whether a host request can be honored takes Forgejo and collector
        reads, and those record what they learn in the ledger. So it is
        decided before the ledger is locked, and kept only if the generation
        is still the one it was decided for.
        """
        encoded = json.dumps(command, sort_keys=True)

        def answered(db):
            self.load(db)
            return db.execute("SELECT command,result FROM fleet_scheduler_results WHERE id=?",
                              (command["id"],)).fetchone()

        decided = None
        if command["action"] not in HOST_ACTIONS:
            with closing(self.ledger._connect()) as db:
                fresh = answered(db) is None and command["generation"] == self.generation
            if fresh:
                accepted, reason = self._checked_preference(forge, command, observations)
                decided = accepted, reason, self.preference, self.manual_outcome
        with closing(self.ledger._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = answered(db)
            if old:
                if old[0] != encoded:
                    return {"id": command["id"], "status": "rejected",
                            "reason": "request ID was replayed with different content"}
                result = json.loads(old[1])
                return result | {"reason": result["reason"][:REASON_LIMIT]}
            if command["generation"] != self.generation:
                reason = "scheduler state changed; review the current generation"
                accepted = False
            elif command["action"] in HOST_ACTIONS:
                accepted, reason = self.change_host(command, observations)
            else:
                accepted, reason, preference, manual = decided
                if accepted:
                    self.preference, self.manual_outcome = preference, manual
            result = {"id": command["id"], "status": "acknowledged" if accepted else "rejected",
                      "reason": reason[:REASON_LIMIT]}
            if accepted:
                if self.fair_policies:
                    vm_fairness.revoke(db)
                self.generation += 1
                self.save(db)
            db.execute("INSERT INTO fleet_scheduler_results VALUES (?,?,?)", (command["id"], encoded, json.dumps(result)))
            return result

    def verified(self, name, observations):
        health, offer = observations[name]
        return (health == "reachable" and offer is not None and int(time()) < offer.valid_until
                and self.workers[name].fresh_offer)

    def change_host(self, command, observations):
        name, action = command["host"], command["action"]
        row = self.flags.get(name)
        if row is None:
            return False, "host has no pinned owner route"
        if action == "enroll":
            if row["enrolled"] or not self.verified(name, observations) or not self.workers[name].empty_verified:
                return False, "enrollment requires a fresh verified, empty preprovisioned owner"
            row.update(enrolled=True, enabled=False, drain=True)
            return True, "owner verified and enrolled with admission held"
        if not row["enrolled"]:
            return False, "host is not enrolled"
        if action in ("enable", "resume") and not self.verified(name, observations):
            return False, "host has no current authenticated admission offer"
        if action == "enable":
            row["enabled"] = True
        elif action == "disable":
            row["enabled"] = False
        elif action == "drain":
            row["drain"] = True
        elif action == "resume":
            row["drain"] = False
        elif action == "remove":
            # apply holds the ledger write transaction and the controller tick fence.
            if (not row["drain"] or name in self.ledger.active_hosts() or not self.verified(name, observations)
                    or not self.workers[name].empty_verified):
                return False, "removal requires verified drain, empty owner storage and no active lease"
            row.update(enrolled=False, enabled=False)
        if action in ("disable", "drain", "remove") and self.preference and self.preference["host"] == name:
            self.finish_preference("preference_cleared")
        return True, "controller applied the operation before any new reservation"

    def _checked_preference(self, forge, command, observations):
        """``change_preference``; one that cannot be decided is refused, so it does not stop every tick.

        The operator can send it again. A ledger fault is not the request's: it still ends the tick.
        """
        try:
            return self.change_preference(forge, command, observations)
        except (sqlite3.Error, NestedLedgerWrite):
            raise
        except Exception as error:
            if any(isinstance(frame.f_locals.get("self"), (LeaseStore, ContentCache))
                   for frame, _ in walk_tb(error.__traceback__)):
                raise  # the ledger's own code failed, on a row it cannot read for example
            print(f"ci-fleet: scheduler operation {command['id']} was refused: {type(error).__name__}: "
                  f"{str(error)[:300]}", file=sys.stderr)
            return False, f"the request could not be checked ({type(error).__name__}); try again"

    def change_preference(self, forge, command, observations):
        requested = command["attempt"]
        if self.preference and all(self.preference[key] == value for key, value in requested.items()) and command["action"] == "clear":
            self.finish_preference("preference_cleared")
            return True, "returned attempt to automatic placement"
        if command["action"] == "clear":
            return False, "attempt has no active host request"
        name = command["host"]
        row = self.flags.get(name)
        if requested["repo"] != self.policy.repo or requested["repo_id"] != self.policy.repo_id:
            return False, "attempt is outside the configured repository pool"
        if not row or not row["enrolled"] or not row["enabled"] or row["drain"]:
            return False, "host does not accept new placements"
        # The request belongs to the one policy whose queued job it is.
        index = next((index for index in range(len(self.policies)) if self._selects(forge, index, requested)), None)
        if index is None:
            return False, "exact attempt is no longer eligible and unreserved"
        self.use_policy(index)
        if not self.serves(name):
            return False, "host does not serve this job's image"
        if self.policy.hosts is not None and name not in self.policy.hosts:
            return False, "host is not one this job's policy may place on"
        if self.resolve_profile(getattr(self, "client", None)) is None:
            return False, "the job has no catalog profile: " + (self.profile_error or "unknown")
        size = self.profile
        if self.policy.is_class:
            # A class attempt is sized from its own catalog entry, not the class ceiling.
            attempt = select_attempt(forge, self.ledger, self.policy, exact=requested)
            try:
                size = self.attempt_sizer(getattr(self, "client", None))(attempt).resources if attempt else None
            except Oversize as error:
                return False, str(error)[:300]
            except NoProfile as error:
                return False, "the job has no catalog profile: " + str(error)[:300]
            if size is None:
                return False, "exact attempt is no longer eligible and unreserved"
        if not self.verified(name, observations) or not size.fits(observations[name][1].available):
            return False, "host has no current capacity for the job's profile"
        if self.preference and any(self.preference[key] != value for key, value in requested.items()):
            return False, "one queued preference is already pending"
        if self.preference:
            self.finish_preference("preference_cleared")
        self.preference = requested | {"host": name, "request_id": command["id"], POLICY_KEY: index}
        return True, "queued host request accepted, subject to fresh admission"

    def _selects(self, forge, index, requested) -> bool:
        policy, _ = self.policies[index]
        return select_attempt(forge, self.ledger, policy, exact=requested) is not None

    def resolve_profile(self, client):
        """Size the job from the catalog for this tick; ``None`` refuses it."""
        if not self.from_catalog:
            return self.profile
        if client is None:
            self.profile, self.profile_error = None, "no collector channel"
            return None
        self.profile = self.profile_key = self.profile_error = None
        if self.policy.is_class:
            # A class sizes each attempt from its own catalog entry
            # (attempt_sizer); its profile here is only that size's ceiling.
            self.profile = self.max_profile
            return self.profile
        branch = self.policy.ref.removeprefix("refs/heads/")
        try:
            key, profile = client.job_profile(
                self.policy.repo, self.policy.catalog_workflow or self.policy.workflow, self.policy.job_name, branch,
                cap=self.max_profile, image_bytes=self.image_bytes)
            if self.policy.host_mode and (
                    profile.memory_mib <= CONTAINER_OVERHEAD_MIB
                    or profile.disk_bytes - self.image_bytes < SCRATCH_MINIMUM):
                raise NoProfile("host mode needs a guest memory margin and a scratch disk")
            self.profile_key, self.profile = key, profile
        except (OSError, ValueError) as error:
            self.profile_error = str(error)[:300] if isinstance(error, NoProfile) else type(error).__name__
        return self.profile

    def attempt_sizer(self, client):
        """For a class policy, the sizer ``place_on_hosts`` calls for each attempt; else ``None``.

        It sizes an attempt from the catalog entry for its own run's workflow
        and queued job name (a reusable workflow's job through its caller), on
        the class's catalog branch; one that needs more than the class
        ``max_profile`` raises ``Oversize`` and is refused, never shrunk. The
        container is judged as the attempt's own commit declares it (the
        collector reads it, as for head sizing), so a pull request that shrinks
        an oversized job runs; the catalog branch's declaration stands in when
        the commit's cannot be read. A
        host-mode job also needs a guest memory margin and a scratch disk. Any
        miss raises ``NoProfile`` naming the job; ``place_on_hosts`` reports it.
        """
        if not self.policy.is_class:
            return None
        repo, host_mode = self.policy.repo, self.policy.host_mode
        branch = self.policy.ref.removeprefix("refs/heads/")
        ceiling, image_bytes = self.max_profile, self.image_bytes

        def size(attempt) -> AttemptSize:
            if client is None:
                raise NoProfile("no collector channel")
            if not attempt.job_name:
                raise NoProfile("the queued job has no name to find its catalog entry by")
            try:
                key, resources, workflow, declared = client.run_job_profile(
                    repo, attempt.job.workflow, attempt.job_name, branch, ceiling=ceiling, image_bytes=image_bytes)
            except NoProfile:
                raise
            except (OSError, ValueError) as error:
                raise NoProfile(f"the catalog could not be read: {type(error).__name__}") from None
            source = f"container on {branch}"
            try:
                head = client.declared_guest(repo, attempt.job.commit, workflow, attempt.job_name)
            except (OSError, ValueError, HTTPException):
                head = None  # unreadable (or an older collector): the catalog branch's declaration stands in
            if (isinstance(head, tuple) and len(head) == 2
                    and all(type(value) is int and value >= 0 for value in head)):
                declared = Resources(head[0], head[1], 0)
                source = f"container at {attempt.job.commit[:12]}"
            judge_size(key, resources, declared, ceiling, source)
            if host_mode and (resources.memory_mib <= CONTAINER_OVERHEAD_MIB
                              or resources.disk_bytes - image_bytes < SCRATCH_MINIMUM):
                raise NoProfile(f"catalog entry {key}: host mode needs a guest memory margin and a scratch disk")
            prefix = branch + ":"
            affinity = cache_affinity_hint(repo, key[len(prefix):]) if key.startswith(prefix) else None
            return AttemptSize(resources, "catalog", workflow, affinity)

        return size

    def cache_affinity(self) -> str | None:
        """The job the catalog sized, without its branch, so the owner can give it
        its warm cache disk: ``<repo>:<workflow path>:<job ID>``.

        The catalog key is ``<branch>:<workflow path>:<job ID>``. Leaving the
        branch out lets a branch or pull-request build of a job share main's
        warm disk for the same job. Without a catalog key, placement uses the
        job's own repository, workflow and name.
        """
        key = self.profile_key if self.from_catalog else None
        branch = self.policy.ref.removeprefix("refs/heads/") + ":"
        if not isinstance(key, str) or not key.startswith(branch):
            return None
        return cache_affinity_hint(self.policy.repo, key[len(branch):])

    def _no_profile(self):
        return {"status": "no_profile", "reason": self.profile_error or "unknown"}

    def plan(self, forge, client=None):
        with self.tick_lock(), closing(self.ledger._connect()) as db:
            self.load(db)
            hosts = self.admissible_hosts()
            if not self.enabled or not hosts:
                report = {"status": "disabled" if not self.enabled else "no_admissible_hosts"}
            else:
                report = self.placement(forge, client, hosts, self.preference, record=False)[0]
            if self.fair_policies:
                now = int(time())
                report = dict(report, fairness={"hosts": vm_fairness.status(self.ledger, now),
                                                "waiting": vm_fairness.waiting_status(self.ledger, now)})
            return report

    def admissible_hosts(self):
        """Workers the operator admits, less those the collector cordons (a silent host agent, a reserved host).

        A cordon never changes the operator's flags: it lifts by itself once the collector sees the
        host's agents report again or its reservation is gone, and an operator's drain stays in place across it."""
        cordoned = self.ledger.agent_cordons()
        return {name: self.workers[name] for name, state in self.flags.items()
                if state["enrolled"] and state["enabled"] and not state["drain"] and name not in cordoned}

    def run_idle(self, forge, client):
        """One managed tick. Every result names a refused or lost exchange."""
        self.exchange_error = None
        result = self._tick(forge, client)
        if self.exchange_error and "exchange_error" not in result:
            result = dict(result, exchange_error=self.exchange_error)
        return result

    def _tick(self, forge, client):
        self.client = client
        client.refresh_queue_status = False
        self.queue_observations = None
        self.places = {}
        self.refusals = {}
        with self.tick_lock(), ExitStack() as tick_cleanup:
            with closing(self.ledger._connect()) as db:
                self.load(db)
            unobserved = set(self.fair_policies)
            def freeze_unobserved():
                for index in unobserved:
                    threshold = self.policies[index][0].fair_wait_seconds
                    vm_fairness.observations(self.ledger, index, [], int(time()), threshold,
                                             record=True, complete=False)
            tick_cleanup.callback(freeze_unobserved)
            tick_cleanup.callback(lambda: report_refusals(self.ledger, [item for item, _ in self.policies],
                                                          self.refusals))
            held = self.ledger.active_by_host()  # before the offers, which may charge these leases
            observations = self.observe()
            try:
                commands = self.exchange(client, observations)
            except (OSError, ValueError) as error:
                # A refused or lost exchange must not wedge the tick. Operations
                # wait for the next accepted exchange; placement still follows
                # the durable host flags and the last recorded claims.
                commands, self.exchange_error = [], type(error).__name__
                if isinstance(error, HTTPError):
                    error.close()  # a refusal carries the collector's response; only its kind is kept
            else:
                if isinstance(getattr(client, "places", None), dict):
                    self.places = dict(client.places)
                if not self.claims_supported():
                    if self.ledger.claim_charges():
                        self.ledger.record_claim_charges([])  # a collector without claims: none to charge
                elif isinstance(getattr(client, "claims", None), list):
                    self.ledger.record_claim_charges(client.claims)
                if not self.cordons_supported():
                    if self.ledger.agent_cordons():
                        self.ledger.record_agent_cordons([])  # a collector without cordons: none to honour
                elif isinstance(getattr(client, "cordons", None), list):
                    self.ledger.record_agent_cordons(client.cordons)
            self.finish_served()  # so that the next request is not refused for one that already runs
            results = [self.apply(forge, command, observations) for command in commands]
            if results:
                try:
                    pending = self.exchange(client, observations, results)
                except (OSError, ValueError) as error:
                    # As above. The results are recorded, so the next tick sends them again.
                    pending, self.exchange_error = [], type(error).__name__
                    if isinstance(error, HTTPError):
                        error.close()
                if pending:  # prioritize newer operations before a new reservation
                    return {"status": "operations_pending"}
            reads = TickReads(forge)  # planning only; executors read Forgejo anew

            def publish_queue(index):
                if client.refresh_queue_status is not True:
                    return
                try:
                    self.observe_queue(reads.sharing_runs(), client, index)
                    self.exchange(client, observations)
                except (OSError, ValueError, HTTPException, sqlite3.Error):
                    pass  # Queue visibility is advisory and cannot interrupt admission.

            def publish_tiers():
                """Send the tick's last judgment of its tiers, when a launch changed it after the last exchange."""
                if (self.tier_view is not None and self.tier_view != self.tier_sent
                        and self.client_supports("supports_tiers")):
                    try:
                        self.exchange(client, observations)
                    except (OSError, ValueError, HTTPException, sqlite3.Error):
                        pass  # the next tick's first snapshot repeats it

            hosts, started = self.admissible_hosts(), int(time())
            states = {name: health for name, (health, _) in observations.items()}
            if self.fair_policies and (not self.enabled or not hosts):
                vm_fairness.issue(self.ledger, None, None, int(time()))
            if not self.enabled:
                self.keep_history({"status": "disabled"}, started, health=states)
                return {"status": "disabled"}
            if not hosts:
                self.keep_history({"status": "no_admissible_hosts"}, started, health=states)
                self.resolved = {}
                self.background_queue = {index: "no_capacity" for index in range(len(self.policies))}
                publish_queue(0)
                return {"status": "no_admissible_hosts"}

            if self.offered_leases:
                # This tick admits no more leases than the admitted workers' fresh offers could hold.
                self.max_leases = offered_lease_limit(
                    len(self.ledger.active_leases()),
                    [observations[name][1] for name in hosts if self.verified(name, observations)])

            def record(report):
                self.record_decision(report)
                try:
                    self.exchange(client, observations)
                except (OSError, ValueError):
                    pass  # next accepted heartbeat can report the durable phase

            # A lease whose executor died before its own cleanup is reclaimed
            # here; a live executor holds its attempt lock, so it is skipped.
            cleanup = []
            try:
                reconcile_canary(forge, self.ledger, self.workers, wait=False, failures=cleanup)
            except BlockingIOError:
                pass
            except (OwnerRouteChanged, RuntimeError) as error:
                # A lease whose owner route is gone stays charged and visible;
                # the tick still reports and places within the lease limit.
                cleanup.append((self.ledger.active(), error))
            # Finished executors' outcomes become decisions here, just before the
            # next placement, so an early return only delays one.
            reported = self.report_outcomes()
            # An executor may have reserved the requested attempt since. An executor refuses a fairness
            # turn while a request is recorded, so end it before this placement can grant one.
            self.finish_served()
            preference = self.preference
            if preference:
                self.ledger.yield_room(preference["host"])
            planned = TickPlan()
            for name in hosts:
                health, offer = observations[name]
                if health in ("reachable", "unavailable"):
                    planned.note_offer(self.workers[name], offer, held.get(name, set()))
            report, index = self.placement(forge, client, hosts, preference, record=True, unobserved=unobserved,
                                           planned=planned, reads=reads)
            # The decision belongs to the policy that made it, not the last one visited.
            self.use_policy(index)
            self.profile_key, self.profile = self.resolved.get(index, (None, None))

            def with_plans(report):
                """Plan ahead from what this tick saw. The launches stand whatever happens here."""
                try:
                    plans = self.plan_room(hosts, planned)
                except (OSError, ValueError, sqlite3.Error) as error:
                    plans = type(error).__name__  # the plans in force end on their own
                report = dict(report, planned_room=plans) if plans else report
                self.keep_history(report, started, hosts, planned, states)
                return report

            pending_cleanup = [
                {"resource_id": getattr(lease, "resource_id", None), "host": getattr(lease, "host", None),
                 "error": type(error).__name__} for lease, error in cleanup]
            if cleanup:
                report = dict(report, cleanup_pending=pending_cleanup)
            if reported and report["status"] in IDLE_STATUSES:
                # Keep the finished attempt as the visible decision this tick.
                try:
                    self.exchange(client, observations)
                except (OSError, ValueError):
                    pass
                report = with_plans(report)
                publish_tiers()
                publish_queue(index)
                return report
            # Fill the room this tick sees: launch one executor per placement,
            # charge it to the plan, and resume the policy scan where it stopped.
            # Every policy before that one already found no job, no room or a
            # refusal, which launching more cannot change within this tick.
            launches = []
            while True:
                if report["status"] == "would_dispatch":
                    if planned.has(report["job"]) or (
                            self.policy.background and any(not self.policies[at][0].background
                                                           for _, at in launches)):
                        # Never launch one attempt twice in a tick. Background
                        # work waits for the next tick after a CI launch: its
                        # executor yields to any CI attempt still without a
                        # lease, which this tick's CI executors are for a moment.
                        report = launches[-1][0]
                        break
                    # The executor reserves, runs and reclaims this exact attempt
                    # under its own attempt lock, so the tick never waits for a job.
                    try:
                        launched = self.launch(report["job"], index)
                        status = "launched" if launched else "already_launched"
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                        status = "launch_failed"
                    if status != "launch_failed":
                        size = report.get("size")
                        planned.add(report["job"], report["host"],
                                    Resources(**size) if isinstance(size, dict) else self.profile, self.policy.group)
                    report = {"status": status, "job": report["job"], "host": report["host"],
                              **{key: report[key] for key in ("sized_by", "size") if key in report}}
                    if self.from_catalog and self.profile is not None and not self.policy.is_class:
                        # "size" (with "sized_by") is what the attempt runs at when its own commit shrank it.
                        # A class's attempt has its own catalog size, already in "size".
                        report["profile"] = {"catalog": self.profile_key, **asdict(self.profile)}
                    if cleanup:
                        report["cleanup_pending"] = pending_cleanup
                    record(report)
                    launches.append((report, index))
                    if preference and all(report["job"].get(key) == preference[key]
                                          for key in ("run_id", "job_id", "attempt")):
                        preference = None  # the host request is served; the rest place freely
                    resume = self.scan_stopped
                    if status == "launch_failed" or len(launches) >= self.launches_per_tick or resume is None:
                        break
                    try:
                        report, index = self.decide(reads, client, hosts, preference, planned=planned,
                                                    resume=resume, record=True)
                    except (OSError, ValueError, RuntimeError, HTTPException, sqlite3.Error) as error:
                        # A later policy's failure must not lose the launches already made;
                        # the next tick meets it first and reports it as before.
                        report = dict(launches[-1][0], fill_error=type(error).__name__)
                        launches[-1] = (report, launches[-1][1])
                        self.scan_partial = True
                        break
                    self.use_policy(index)
                    self.profile_key, self.profile = self.resolved.get(index, (None, None))
                    continue
                if launches:
                    # The scan's final word only says why the tick stopped filling.
                    report = launches[-1][0]
                break
            if not launches:
                record(report)
                if self.from_catalog and self.profile is not None and not self.policy.is_class:
                    report = dict(report, profile={"catalog": self.profile_key, **asdict(self.profile)})
            else:
                index = launches[-1][1]
                self.use_policy(index)
                report = dict(report, launched=[dict(item, policy=at) for item, at in launches]) \
                    if len(launches) > 1 else report
                if self.group_errors and "fill_error" not in report:
                    # The tick filled up before the scan reached the failed member's place.
                    report = dict(report, fill_error=type(next(iter(self.group_errors.values()))).__name__)
            report = with_plans(report)
            publish_tiers()
            publish_queue(index)
            return report

    def observe_queue(self, forge, client, selected_index):
        """Report exact background attempts checked against the same placement policy."""
        observed_at, rows, coverage = int(time()), [], {}
        profile_state = self.profile_key, self.profile, self.profile_error
        try:
            for index, (policy, _) in enumerate(self.policies):
                state = self.background_queue.get(index, "waiting")
                if not policy.background or state is None:
                    continue
                self.use_policy(index)
                try:
                    if index not in self.resolved and self.resolve_profile(client) is None:
                        continue
                    if policy.content is not None and not client.supports_content():
                        continue
                    # Fairness only samples the oldest eligible attempts. Queue
                    # coverage needs its own complete scan and read boundary.
                    # A run created while validating this inventory may be absent
                    # from the queue response. Publish this conservative read
                    # boundary only after the complete scan succeeds.
                    queue_started_at = int(time())
                    for attempt in eligible_attempts(forge, self.ledger, policy, require_complete=True):
                        rows.append(identity(attempt.job, policy.repo_id) | {"state": state})
                        if len(rows) == QUEUE_STATUS_LIMIT:
                            break
                    else:
                        # Only policies whose complete scan and provenance checks are reproducible
                        # from the collector's minimal Forgejo dispatch metadata.
                        if (getattr(client, "accepts_queue_coverage", False) is True
                                and policy.allows_queue_coverage
                                and len(coverage) < QUEUE_COVERAGE_LIMIT):
                            scope = {key: getattr(policy, key) for key in COVERAGE_FIELDS}
                            coverage[tuple(scope.values())] = dict(scope, scanned_at=queue_started_at)
                except (OSError, RuntimeError, ValueError, HTTPException):
                    # A failed inventory read establishes no eligibility for unread attempts.
                    continue
                if len(rows) == QUEUE_STATUS_LIMIT:
                    break
        finally:
            self.use_policy(selected_index)
            self.profile_key, self.profile, self.profile_error = profile_state
        self.queue_observations = {"observed_at": observed_at, "attempts": rows}
        if getattr(client, "accepts_queue_coverage", False) is True:
            self.queue_observations["coverage"] = list(coverage.values())

    def use_policy(self, index: int):
        """Make one configured policy, and its image, the current one."""
        self.policy, self.image = self.policies[index]
        if self.from_catalog:
            self.max_profile, self.image_bytes = self.limits[index]

    def plan_room(self, hosts, planned) -> list:
        """Plan room for the jobs this tick found none for, once its launches are known (``vm_room``)."""
        if self.plan_ahead is None:
            self.ledger.clear_room()
            return []
        waiting = [{"id": job["job_id"], "run_id": job["run_id"], "place": place, "found": (job, size.amounts, names)}
                   for place, members in self.blocked.items() for job, size, names in members.values()]
        # The oldest job goes first, within a place and between places, whatever the policy order.
        blocked = {}
        for item in queue_order(waiting, self.places):
            blocked.setdefault(item["place"], []).append(item["found"])
        wanted = self.preference["host"] if self.preference else None  # an operator's request takes that host
        offers = {name: self.ledger.headroom(offer).amounts for name, (offer, _) in planned.offers.items()
                  if name in hosts and name != wanted}
        now = int(time())
        pending = [(host, size.amounts, vm_room.DEFAULT_SECONDS) for host, size, _ in planned.pending(self.ledger)]
        plans = self.ledger.plan_room(self.plan_ahead, blocked, offers, now, pending=pending,
                                      launched=planned.attempts, gone=self._gone(planned, now),
                                      complete=self.scan_stopped is None and not self.scan_partial
                                      and not planned.partial and not self.group_errors)
        return [{"host": host, "job_id": plan["job_id"], "attempt": plan["attempt"],
                 "expected_in": max(0, plan["starts"] - now), "ends_in": plan["until"] - now}
                for host, plan in sorted(plans.items())]

    def keep_history(self, report, started, hosts=(), planned=None, health=None) -> None:
        """Keep this tick for later replays (``tick_history``). It never changes or stops a tick."""
        try:
            now, seen = int(time()), {}
            if planned is not None:
                seen = {"scopes": {_scan_scope(policy): policy.label for policy, _ in self.policies},
                        "read_all": self.scan_stopped is None and not self.scan_partial and not self.group_errors,
                        "room": {host: list(self.ledger.headroom(offer).amounts)
                                 for host, (offer, _) in planned.offers.items()},
                        "leases": self.ledger.lease_sizes(), "claims": self.ledger.claim_charges(),
                        "plans": [dict(plan, host=host) for host, plan in sorted(self.ledger.room(now).plans.items())]}
            tick_history.append(tick_history.path_for(self.ledger.path), started, tick_history.snapshot(
                report, planned, self.blocked, ended=now, hosts=sorted(hosts), health=health or {},
                tiers=self.tier_view, max_leases=self.max_leases, **seen))
        except Exception as error:  # history is advisory: a defect here must not cost a tick its launches
            print(f"scheduler: this tick's history was not kept: {type(error).__name__}", file=sys.stderr)

    def _gone(self, planned, now) -> set:
        """The jobs with planned room that the queues of all their place's policies, read this tick, no longer hold."""
        gone = set()
        for plan in self.ledger.room(now).plans.values():
            queues = [planned.queued.get(_scan_scope(self.policies[index][0]))
                      for index in self.order_groups.get(plan["place"], (plan["place"],)) if index < len(self.policies)]
            attempt = plan["job_id"], plan["attempt"]
            if queues and None not in queues and not any(attempt in queue for queue in queues):
                gone.add(attempt)
        return gone

    def policy_hosts(self, hosts: dict) -> dict:
        """The current policy's workers: those serving its image, within its ``hosts`` allowlist."""
        allowed = self.policy.hosts
        return {name: worker for name, worker in hosts.items()
                if (allowed is None or name in allowed) and self.serves(name)}

    def open_hosts(self, index: int, allowed: dict) -> dict:
        """Policy ``index``'s workers ``allowed``, less those whose tier is closed now (``placement.tiers``).

        The policy's chain runs over the tiers where it has a worker admitted
        now: one the operator admits and the collector does not cordon, that
        serves its image by configuration and is within its ``hosts``. The
        first of them is always open to it, so a policy whose ``hosts`` lie in
        later tiers still runs, and so do its jobs while every worker of its
        earlier tiers is drained or cordoned. A worker that is only full, or
        whose owner did not answer this tick, is still admitted and opens
        nothing. Each later tier is open to the policy while its own
        ``open_when`` holds and the one before it is open to it. A tier where
        it has no admitted worker is skipped, so a tier only another policy
        can use never holds it back (``tiers.open_to``).

        A tick gates what it chooses: its placements and fairness turns, and
        with them the hosts a waiting job contends for and room planned ahead.
        A background executor's yield check judges the tiers again and gates
        the CI policies the same way (``waiting_hosts``), so CI waits only on
        workers it may use. An executor's own placement is not gated
        (``_execute``): it runs the attempt its tick chose, the tier may have
        closed since, and it still takes the earliest tier that fits.
        """
        if self.tiers is None:
            return allowed
        held = self.tier_held or [not at for at in range(len(self.tiers))]
        admitted = self.tier_usable[index] if self.tier_admitted is None \
            else self.tier_usable[index] & self.tier_admitted
        opened = tier_rules.open_to(self.tiers, held, admitted)
        return {name: worker for name, worker in allowed.items() if self.tier_rank(name) in opened}

    def judge_tiers(self, forge, planned, hosts, *, fresh: bool, record: bool) -> None:
        """Decide which tiers are open, from the queue as this tick read it and the workers ``hosts`` admitted.

        A job counts while it waits in the forge queue for a foreground policy,
        holds no active lease and was not launched earlier in this tick, so each
        launch lowers the count and a tier closes again within the tick once
        its backlog is placed. ``fresh`` reads the queue; later calls of one
        tick only take off what was launched or leased since. ``record`` keeps
        when each job was first seen, and the judgment for the next snapshot.
        """
        if self.tiers is None:
            return
        now = int(time())
        if fresh or self.tier_waits is None:
            self.tier_waits = self._queued(forge, now, record)
        leased = self.ledger.active_attempts()
        launched = planned.attempts if planned is not None else set()
        jobs = [found for (repo, job_id, attempt), found in self.tier_waits.items()
                if (repo, job_id, attempt) not in leased and (job_id, attempt) not in launched]
        queues = vm_tiers.queues(self.tier_users, jobs, now)
        self.tier_held, self.tier_admitted = tier_rules.holds(self.tiers, queues), set(hosts)
        # The view says a tier is open when it is open to some foreground policy.
        self.tier_view = tier_rules.judge(self.tiers, queues, {
            index: usable & self.tier_admitted for index, usable in self.tier_usable.items()
            if not self.policies[index][0].background})
        for users, tier in zip(self.tier_users, self.tier_view):
            unread = [repo for repo in self.tier_unread if any(self.policies[index][0].repo == repo for index in users)]
            if unread:
                # Its count leaves out those repositories' jobs this tick.
                tier["reason"] = (f"queue of {', '.join(unread)} not read; " + tier["reason"])[:REASON_LIMIT]
        if record:
            vm_tiers.save_view(self.ledger, self.tier_view, now)

    def _queued(self, forge, now: int, record: bool) -> dict:
        """``{(repo, job_id, attempt): (policy index, first seen)}`` of the queued jobs foreground policies take.

        One whole queue listing for each repository, the one a tick's policy
        scans share (``TickReads``), and no read for any job: a job counts by
        its row's label, name and waiting status alone (``vm_tiers.takes``).
        So the count is an upper bound. It includes a job its policy would
        refuse on reading its run, and one whose run waits in a concurrency group.

        A repository whose listing fails is left out (``tier_unread``): its jobs
        are not counted this tick, and what is known of them is kept. Its own
        policies meet the failure in their turn, as they would without tiers,
        and the policies of other repositories still place.
        """
        foreground = [(index, item) for index, (item, _) in enumerate(self.policies) if not item.background]
        found, self.tier_unread = {}, []
        for repo in dict.fromkeys(item.repo for _, item in foreground):
            try:
                queue = forge.get(forge.repo_path("/actions/runners/jobs", repo))
            except (OSError, ValueError, RuntimeError, HTTPException):
                queue = False
            if queue is not None and not isinstance(queue, list):
                self.tier_unread.append(repo)
                continue
            for row in queue or ():
                index = next((index for index, item in foreground if item.repo == repo and vm_tiers.takes(item, row)),
                             None)
                if index is not None:
                    found[repo, row["id"], row["attempt"]] = index
        seen = vm_tiers.first_seen(self.ledger, set(found), now, record=record, unread=self.tier_unread)
        return {key: (index, seen[key]) for key, index in found.items()}

    def decide(self, forge, client, hosts, preference, *, planned=None, resume=None, record=False):
        """The first policy, in order, that places something.

        A refusal (content, host request, missing profile) is remembered while
        later policies still get their turn, and is the visible result only
        when nothing is placed. A host request goes only to its own policy.

        A background policy never places on a host where an earlier policy's
        job waits for capacity: that room goes to the waiting job when it frees.

        Policies with one ``order_group`` take their turn together, at the
        place of the first of them (``_oldest_first``).

        ``resume`` continues this tick's scan at the place that last placed,
        keeping what the policies before it found; ``planned`` is what this
        tick already launched. ``scan_stopped`` is where the scan stopped to
        place, or ``None`` once it ran through every policy.

        With ``placement.tiers`` each call first judges which tiers are open
        (``judge_tiers``); ``record`` lets it write what it saw to the ledger.
        """
        if resume is None:
            self.scan_state = {"notable": None, "first_idle": None, "served": False}
            self.contended = set()  # hosts an earlier policy's waiting job could use
            self.resolved = {}
            self.background_queue = {}
            self.catalog_misses = []
            self.group_turns, self.group_errors = {}, {}
            self.scan_partial = False
            self.blocked = {}  # place -> its waiting jobs that no host has room for
        self.scan_stopped = None
        self.judge_tiers(forge, planned, hosts, fresh=resume is None, record=record)

        def visit(index, head=None):
            return self._visit(index, forge, client, hosts, preference, planned, head)

        for place in range(resume or 0, len(self.policies)):
            members = self.order_groups.get(place, (place,))
            index = place
            if len(members) == 1:
                report = visit(place)
            elif members:
                index, report = self._oldest_first(place, members, visit, preference)
            else:
                report = None  # it had its turn at its group's place
            if report is not None:
                self.use_policy(index)
                if not self.policy.background:
                    self.contended.add(report["host"])
                self.scan_stopped = place
                return report, index
            if place in self.group_errors:
                # A member's failure stops the scan where it would alone.
                raise self.group_errors[place]
        if not self.scan_state["served"]:
            return {"status": "no_admissible_hosts"}, 0
        return self.scan_state["notable"] or self.scan_state["first_idle"] or ({"status": "no_eligible_job"}, 0)

    def _oldest_first(self, place, members, visit, preference):
        """``(policy index, report)`` of the group's next placement; the report is ``None`` for none.

        Each member offers the attempt it would place alone. The lowest job ID
        goes first: one forge numbers every job of the fleet's repository in
        the order its runs were created, and a policy already orders its own
        attempts by it. A rerun keeps its job's ID, so its place. A lane run
        that replaced an earlier one goes by that one's place (``queue_order``).
        A host request goes first, as it does within its policy.

        A member with no job, no room or a refusal leaves the rest their turn,
        and is not asked again this tick: a launch only takes room. A member
        passed over keeps its attempt (``head``), so after a launch only the
        member that launched reads the queue again, as a lone policy does; the
        others' attempts are checked against the room left, without a read.

        A member whose read failed leaves the others their turn too. Its error
        (``group_errors``) ends the scan at its own place in the list.
        """
        turn = self.group_turns.setdefault(place, {
            "ranks": dict.fromkeys(members), "heads": {index: {} for index in members}})
        ranks, reports = turn["ranks"], {}  # a rank of None: the member's next attempt is not known

        def ask(index):
            try:
                report = visit(index, turn["heads"][index])
            except (OSError, ValueError, RuntimeError, HTTPException, sqlite3.Error) as error:
                self.group_errors[index], report = error, None
            if report is None:
                del ranks[index]
                return
            job = report["job"]
            requested = bool(preference) and preference.get(POLICY_KEY, 0) == index and all(
                job[key] == preference[key] for key in ("run_id", "job_id", "attempt"))
            ranks[index] = {"requested": requested, "id": job["job_id"], "run_id": job["run_id"], "index": index}
            reports[index] = report

        for index in members:
            if index in ranks and ranks[index] is None:
                ask(index)
        while ranks:
            heads = [ranks[index] for index in members if index in ranks]
            first = next((head for head in heads if head["requested"]), None) or queue_order(heads, self.places)[0]
            index = first["index"]
            if index in reports:
                ranks[index] = None  # placed now, so its next attempt is read next time
                return index, reports[index]
            ask(index)  # its room was checked before the last launch
        return place, None

    def _pass_planned(self, index, report, candidates, planned, place, *, requested):
        """This policy's placement, or ``None``, noting its jobs that no host has room for (``blocked``).

        ``report`` is about its oldest job. One whose room an earlier tick planned lets the job behind it have
        its turn too: that room is kept, so nothing behind it can delay it. A job without a plan holds back
        those behind it, except the ones with a plan: they are still read, so that their plans stand and they
        start when their room is there. That takes at most ``max_hosts`` reads more.
        """
        at = next((at for at, group in self.order_groups.items() if index in group), index)
        plans, extra = None, 0
        while report["status"] in ("no_capacity", "would_dispatch"):
            job = report["job"]
            attempt = job["job_id"], job["attempt"]
            held = planned is not None and index in planned.held
            if report["status"] == "would_dispatch" and (requested or not held):
                return report
            if plans is None:
                plans = {(plan["job_id"], plan["attempt"]) for plan in self.ledger.room(int(time())).plans.values()
                         if plan["place"] == at} if self.plan_ahead is not None else set()
            if report["status"] == "would_dispatch":
                if attempt in plans:
                    return report
            else:
                # A queued job that fits no host now keeps every host it could use.
                self.contended.update(candidates)
                if "size" in report and (attempt in plans or not held):
                    self.blocked.setdefault(at, {})[index, job["job_id"]] = job, Resources(**report["size"]), [
                        name for name, worker in candidates.items() if pool_capable(worker, self.policy.lease_pool)]
            if requested:
                self.scan_partial = True  # the request took this policy's turn, so its plans were not read
            if requested or planned is None or not candidates:
                return None
            if attempt not in plans:
                if extra >= self.plan_ahead.max_hosts if plans else True:
                    return None
                if not plans - planned.passed - planned.attempts:
                    return None
                planned.held.add(index)
            extra += index in planned.held
            planned.passed.add(attempt)
            report = place(candidates)
        return None

    def _visit(self, index, forge, client, hosts, preference, planned, head):
        """What policy ``index`` would place now, or ``None`` with the reason kept in ``scan_state``."""
        state, waiting = self.scan_state, self.contended
        self.use_policy(index)
        mine = preference if preference and preference.get(POLICY_KEY, 0) == index else None
        allowed = self.policy_hosts(hosts)
        candidates = self.open_hosts(index, allowed)
        # An operator's host request outranks a closed tier: its one attempt is
        # tried on that worker alone, and nothing else is placed there.
        requested = ({mine["host"]: allowed[mine["host"]]}
                     if mine and mine["host"] in allowed and mine["host"] not in candidates else {})
        if self.policy.background:
            candidates = {name: worker for name, worker in candidates.items() if name not in waiting}
            requested = {name: worker for name, worker in requested.items() if name not in waiting}
            if not candidates and not requested and allowed:
                state["served"] = True
                self.background_queue[index] = "yielded"
                state["first_idle"] = state["first_idle"] or ({"status": "yielded", "hosts": sorted(waiting)}, index)
                return None
        if not candidates and not requested:
            if self.policy.background:
                self.background_queue[index] = "no_capacity"
            return None
        state["served"] = True
        try:
            content_supported = self.policy.content is None or client.supports_content()
        except HTTPException as error:
            raise OSError(f"collector view read failed: {type(error).__name__}") from None
        if not content_supported:
            # Content refusals must be visible; never place where they would be dropped.
            self.background_queue[index] = None
            state["notable"] = state["notable"] or ({"status": "collector_lacks_content_support"}, index)
            return None
        # Each job is sized from the catalog. Without a profile, nothing of
        # this policy is placed; the other policies still are.
        if index in self.resolved:
            self.profile_key, self.profile = self.resolved[index]  # sized once per tick
        elif self.resolve_profile(client) is None:
            self.background_queue[index] = None
            state["notable"] = state["notable"] or (self._no_profile(), index)
            return None
        self.resolved[index] = (self.profile_key, self.profile)

        def place(workers):
            return place_on_hosts(forge, self.ledger, self.policy, self.profile, workers, self.image,
                                  preference=mine, managed=True, max_active=self.max_leases, sizer=client,
                                  container_margin_mib=self.container_margins.get(self.image),
                                  size_attempt=self.attempt_sizer(client), misses=self.catalog_misses,
                                  refusals=self.refusals.setdefault(index, {}),
                                  **({"places": self.places} if self.places and not self.policy.background else {}),
                                  **({"planned": planned} if planned is not None else {}),
                                  **({"head": head} if head is not None else {}))

        report = place(requested or candidates)
        if requested and candidates and report["status"] == "preferred_unavailable":
            # The requested worker has no room for it: as on any other worker,
            # the policy's next job still takes its turn, on the open tiers.
            report = place(candidates)
        if self.policy.background:
            if report["status"] in ("no_capacity", "active_reservation"):
                self.background_queue[index] = "no_capacity"
            elif (report["status"] == "no_eligible_job"
                  and not (self.policy.allows_queue_coverage
                           and getattr(client, "accepts_queue_coverage", False) is True)):
                self.background_queue[index] = None
        if self.policy.background:
            if report["status"] == "would_dispatch":
                return report
        else:
            found = self._pass_planned(index, report, candidates, planned, place, requested=bool(mine))
            if found is not None or report["status"] == "would_dispatch":
                return found  # ``None`` for a job held back: it is no decision of this tick
        kind = "first_idle" if report["status"] in IDLE_STATUSES else "notable"
        state[kind] = state[kind] or (report, index)
        return None

    def placement(self, forge, client, hosts, preference, *, record, unobserved=None, planned=None, reads=None):
        ordinary, winner = self.decide(reads or forge, client, hosts, preference, planned=planned, record=record)
        if not self.fair_policies:
            return ordinary, winner
        choices = []
        if reads is not None:
            # A turn needs the queue as it is now, so only this tick's run records are reused.
            forge = reads.sharing_runs()
        for index in self.fair_policies:
            self.use_policy(index)
            attempts, inventory, complete = [], {}, False
            observed_at = int(time())
            if not getattr(self, "exchange_error", None) and self.resolve_profile(client) is not None:
                deadline = monotonic() + vm_fairness.QUEUE_STATUS_FRESH_SECONDS
                existing = REQUEST_DEADLINE.get()
                deadline = deadline if existing is None else min(existing, deadline)
                deadline_token = REQUEST_DEADLINE.set(deadline)
                try:
                    if self.policy.content is None or client.supports_content():
                        scan = eligible_attempts(forge, self.ledger, self.policy, require_complete=True,
                                                 inventory=inventory)
                        for attempt in scan:
                            attempts.append(attempt)
                            if len(attempts) == QUEUE_STATUS_LIMIT:
                                break
                        else:
                            complete = not inventory.get("uncertain")
                except (OSError, ValueError, RuntimeError, HTTPException):
                    pass  # Earlier positive rows were checked, unread candidates were not.
                finally:
                    REQUEST_DEADLINE.reset(deadline_token)
            if not 0 <= int(time()) - observed_at <= vm_fairness.QUEUE_STATUS_FRESH_SECONDS:
                attempts, inventory, complete = [], {}, False
            aged = vm_fairness.observations(self.ledger, index, attempts, observed_at,
                                            self.policy.fair_wait_seconds, record=record, complete=complete,
                                            inventory=inventory.get("waiting"))
            if unobserved is not None:
                unobserved.discard(index)
            if aged:
                first, attempt = min(aged, key=lambda item: (item[0], item[1].job.job_id))
                choices.append((first, attempt.job.job_id, index, attempt))

        for _, _, index, attempt in sorted(choices):
            self.use_policy(index)
            if preference:  # Do not override an operator's manual preference.
                break
            candidates = {name: worker for name, worker in self.open_hosts(index, self.policy_hosts(hosts)).items()
                          if name in self.contended}
            candidates = vm_fairness.available_hosts(self.ledger, candidates, attempt, int(time()))
            if not candidates or self.resolve_profile(client) is None:
                continue
            exact = identity(attempt.job, attempt.repo_id)
            report = place_on_hosts(forge, self.ledger, self.policy, self.profile, candidates, self.image,
                                    managed=True, max_active=self.max_leases, exact=exact, require_turn=True,
                                    sizer=client, container_margin_mib=self.container_margins.get(self.image),
                                    **({"planned": planned} if planned is not None else {}))
            if report["status"] == "would_dispatch":
                accounted = getattr(candidates.get(report["host"]), "accounted", None)
                if not record or vm_fairness.issue(self.ledger, report["host"], attempt, int(time()),
                                                  policy=index, threshold=self.policy.fair_wait_seconds, clock=time,
                                                  accounted=accounted if isinstance(accounted, frozenset) else None):
                    self.resolved[index] = self.profile_key, self.profile
                    return report, index
        if record and (preference or getattr(self, "exchange_error", None)):
            vm_fairness.issue(self.ledger, None, None, int(time()))
        self.use_policy(winner)
        return ordinary, winner

    def waiting_hosts(self, forge, client, hosts, before: int) -> set:
        """Hosts that a job of a policy before ``before`` waits on for capacity, decided afresh.

        With ``placement.tiers`` the tiers are judged afresh too, and a policy
        waits only on the workers open to it, as in a tick (``open_hosts``):
        a CI job does not wait on a worker whose tier is closed to it.
        """
        waiting = set()
        forge = TickReads(forge)  # new reads, each made once for all of these policies
        self.judge_tiers(forge, None, hosts, fresh=True, record=False)
        for index in range(before):
            self.use_policy(index)
            candidates = self.open_hosts(index, self.policy_hosts(hosts))
            if self.policy.background or not candidates:
                continue
            if self.policy.content is not None and not client.supports_content():
                continue
            if self.resolve_profile(client) is None:
                continue
            report = place_on_hosts(forge, self.ledger, self.policy, self.profile, candidates, self.image,
                                    managed=True, max_active=self.max_leases, sizer=client,
                                    container_margin_mib=self.container_margins.get(self.image),
                                    size_attempt=self.attempt_sizer(client))
            if report["status"] in ("no_capacity", "would_dispatch"):
                # A job that could start now is waiting too: the tick will place it next.
                waiting.update(candidates)
        return waiting

    def execute(self, forge, client, exact: dict, index: int = 0) -> dict:
        """Check enrollment and finish this executor in the same ledger generation."""
        with self.ledger.executor_session():
            return self._execute(forge, client, exact, index)

    def _execute(self, forge, client, exact, index):
        if not 0 <= index < len(self.policies):
            raise ValueError("unknown placement policy")
        self.use_policy(index)
        job = {"repo": self.policy.repo, **{key: exact[key] for key in ("run_id", "job_id", "attempt")}}
        # A stale invocation has no authority to record even a failure in this ledger.
        with closing(self.ledger._connect()) as db:
            self.load(db)
        try:
            hosts = self.policy_hosts(self.admissible_hosts())
            if self.offered_leases and self.policy.background:
                # A background lease keeps the fleet's last slot for CI, which
                # needs the limit the offers set now, not the ceiling.
                admitted = self.admissible_hosts()
                observed = self.observe()
                self.max_leases = offered_lease_limit(
                    len(self.ledger.active_leases()),
                    [observed[name][1] for name in admitted if self.verified(name, observed)])
                self.use_policy(index)
            require_turn = False
            if self.policy.fair_wait_seconds is not None and hosts and not self.preference:
                attempt = select_attempt(forge, self.ledger, self.policy, exact=exact)
                if attempt is not None:
                    nominated = vm_fairness.turn_hosts(self.ledger, attempt, hosts, int(time()))
                    if nominated:
                        hosts, require_turn = nominated, True
            if self.policy.background and hosts and not require_turn:
                # The tick's view is old by now: yield again to any CI job waiting at this moment.
                waiting = self.waiting_hosts(forge, client, self.admissible_hosts(), index)
                self.use_policy(index)
                hosts = {name: worker for name, worker in hosts.items() if name not in waiting}
                if not hosts:
                    report = {"status": "no_capacity", "job": job, "yielded_to": sorted(waiting)}
                    self.save_outcome(exact, report)
                    return report
            # A host request for this attempt still narrows its placement here.
            preference = (self.preference if self.preference and self.preference_policy() == index and all(
                self.preference[key] == exact[key] for key in ("run_id", "job_id", "attempt")) else None)
            if not self.enabled or not hosts:
                report = {"status": "disabled" if not self.enabled else "no_admissible_hosts", "job": job}
            elif self.resolve_profile(client) is None:
                report = self._no_profile() | {"job": job}
            else:
                report = place_on_hosts(forge, self.ledger, self.policy, self.profile, hosts, self.image,
                                        dispatch=True, managed=True, max_active=self.max_leases,
                                        exact=exact, preference=preference, require_turn=require_turn,
                                        sizer=client, cache_affinity=self.cache_affinity(),
                                        container_margin_mib=self.container_margins.get(self.image),
                                        size_attempt=self.attempt_sizer(client))
        except Exception as error:
            # A failed executor still leaves a visible decision for the tick to report.
            self.save_outcome(exact, {"status": "executor_error", "job": job, "error": type(error).__name__})
            raise
        self.save_outcome(exact, report)
        return report

    OUTCOMES = """CREATE TABLE IF NOT EXISTS fleet_outcomes (
        run_id INTEGER NOT NULL, job_id INTEGER NOT NULL, attempt INTEGER NOT NULL,
        report TEXT NOT NULL, created INTEGER NOT NULL, reported INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (run_id, job_id, attempt))"""

    OUTCOME_DAYS = 14

    def save_outcome(self, exact: dict, report: dict):
        with closing(self.ledger._connect()) as db, db:
            db.execute(self.OUTCOMES)
            db.execute("DELETE FROM fleet_outcomes WHERE reported = 1 AND created < ?",
                       (int(time()) - self.OUTCOME_DAYS * 86400,))
            db.execute("INSERT OR REPLACE INTO fleet_outcomes VALUES (?,?,?,?,?,0)",
                       (exact["run_id"], exact["job_id"], exact["attempt"],
                        json.dumps(report, sort_keys=True)[:16384], int(time())))

    def report_outcomes(self) -> int:
        """Record each finished executor's report as the latest decision, once."""
        with closing(self.ledger._connect()) as db:
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='fleet_outcomes'").fetchone() is None:
                return 0
            rows = db.execute("SELECT run_id, job_id, attempt, report FROM fleet_outcomes "
                              "WHERE reported = 0 ORDER BY created").fetchall()
        for run_id, job_id, attempt, report in rows:
            try:
                value = json.loads(report)
                if value.get("job"):
                    self.record_decision(value)
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
            with closing(self.ledger._connect()) as db, db:
                db.execute("UPDATE fleet_outcomes SET reported = 1 WHERE run_id=? AND job_id=? AND attempt=?",
                           (run_id, job_id, attempt))
        return len(rows)

    def record_decision(self, report):
        job = report.get("job")
        if job:
            fields = {key: job[key] for key in ("repo", "run_id", "job_id", "attempt")}
            self.decision = fields | {"repo_id": self.policy.repo_id, "status": report["status"],
                                      "host": report.get("host") or report.get("receipt", {}).get("host")}
            if report["status"] in CONTENT_STATUSES:
                self.decision |= {"host": None, "paths": list(report["paths"])}
        else:
            self.decision = None
        if (self.preference and job and report["status"] in ("completed", "preferred_ineligible", "preferred_unavailable")
                and all(job[key] == self.preference[key] for key in ("repo", "run_id", "job_id", "attempt"))):
            self.finish_preference(report["status"])
            self.generation += 1
        with closing(self.ledger._connect()) as db, db:
            self.save(db)

    def finish_preference(self, status):
        self.manual_outcome = public(self.preference) | {"status": status}
        self.preference = None

    def preference_policy(self) -> int | None:
        return self.preference.get(POLICY_KEY, 0) if self.preference else None
