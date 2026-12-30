"""Firecracker pilot entry points for operators and the fleet poller."""

import argparse
from contextlib import closing
import json
import os
import re
import sqlite3
from pathlib import Path
import stat
import subprocess
import sys
from time import time

from . import fairness_migration, vm_tiers
from .tiers import ranks as tier_ranks
from .firecracker import ImageFile
from .firecracker_owner import FirecrackerOwner, MAX_RPC_BYTES
from .firecracker_registry import MAX_WORKERS, WorkerRegistry, validate_row
from .firecracker_remote import OwnerRoute, RemoteOwner
from .firecracker_pilot import FirecrackerPilot
from .firecracker_seed import remove_template, seed_templates, templates
from .firecracker_template import ScratchTemplate
from .firecracker_tunnel import ForgeTunnel
from .forgejo import Forgejo, ForgejoError
from .scheduler_control import SchedulerControl, scheduler_tick_lock
from .scheduler_plane import SchedulerClient
from .vm_canary import reconcile_canary, run_canary
from .vm_jobs import ApprovedJob
from .vm_leases import MAX_ACTIVE_LEASES, HostCapacity, LeaseStore, Resources
from .vm_placement import (
    MAX_ADMIT_SECONDS, MAX_POLICIES, PlacementPolicy, dispatch_concurrently, place_on_hosts, placement_pass,
)



def refuse_unmanaged_hosts(config: dict) -> None:
    """Refuse a policy's ``hosts`` or ``order_group`` in a fleet the Scheduler does not manage.

    Only the managed Scheduler filters workers and orders policies by them;
    elsewhere they would be silently ignored, and ``hosts`` would place on
    every worker.
    """
    policy = config.get("placement", {}).get("policy")
    for key in ("hosts", "order_group"):
        if "scheduler" not in config and isinstance(policy, dict) and policy.get(key) is not None:
            raise ValueError(f"a policy's {key} needs a Scheduler-managed fleet")

def _private_file(path: Path) -> str:
    metadata = path.lstat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o077):
        raise ValueError("pilot file must be private and owned by its operator")
    return path.read_text()


def _image(value: dict) -> ImageFile:
    return ImageFile(Path(value["path"]).resolve(), value["sha256"])


def _last_cache(cache: dict) -> dict:
    """The pilot's fields for ``cache.last``: a last disk of its own size, kept for some jobs."""
    if "last" not in cache:
        return {}
    last = cache["last"]
    if (not isinstance(last, dict) or set(last) != {"gib", "affinities"} or type(last["gib"]) is not int
            or not isinstance(last["affinities"], list) or not last["affinities"]):
        raise ValueError("cache.last needs exactly a whole gib and a list of job affinities")
    return {"last_cache_bytes": last["gib"] << 30, "last_cache_affinities": tuple(last["affinities"])}


def _scratch_templates(rows) -> tuple:
    """The pilot's ``scratch_templates``: disks kept ready with a container image."""
    if not isinstance(rows, list) or any(
            not isinstance(row, dict) or set(row) != {"image", "disk_bytes", "affinities"} for row in rows):
        raise ValueError("scratch_templates lists objects with exactly image, disk_bytes and affinities")
    return tuple(ScratchTemplate(**row) for row in rows)


def _local_pilot(values: dict) -> FirecrackerPilot:
    return FirecrackerPilot(
        host=values["name"], jail_base=Path(values["jail_base"]).resolve(strict=True),
        jailer=Path(values["jailer"]).resolve(), firecracker=Path(values["firecracker"]).resolve(),
        kernel=_image(values["kernel"]), image=_image(values["image"]),
        budget=Resources(**values["budget"]), memory_floor_mib=values["memory_floor_mib"],
        tunnel=ForgeTunnel(Path(values["tunnel_socket"]), values["tunnel_uid"]),
        uid=values["uid"], gid=values["gid"], runtime_seconds=values["runtime_seconds"],
        slice=values.get("slice"),
        shared_admission_lock=(Path(values["shared_admission_lock"])
                               if "shared_admission_lock" in values else None),
        incus_project=values.get("incus_project"), incus_member=values.get("incus_member"),
        egress=tuple(values.get("egress", ())), guest_sized=values.get("guest_sized") is True,
        cache_disk=Path(values["cache"]["path"]) if "cache" in values else None,
        cache_bytes=int(values["cache"]["gib"]) << 30 if "cache" in values else 0,
        cache_count=values["cache"].get("count", 1) if "cache" in values else 1,
        cache_pool=values["cache"].get("pool", "test") if "cache" in values else "test",
        **_last_cache(values.get("cache", {})),
        **({"memory_margin_mib": values["memory_margin_mib"]} if "memory_margin_mib" in values else {}),
        **({"vcpu_overcommit": values["vcpu_overcommit"]} if "vcpu_overcommit" in values else {}),
        **({"memory_overcommit": values["memory_overcommit"]} if "memory_overcommit" in values else {}),
        **({"memory_discount_max_mib": values["memory_discount_max_mib"]}
           if "memory_discount_max_mib" in values else {}),
        turn_unit=values.get("turn_unit"),
        scratch_templates=_scratch_templates(values.get("scratch_templates", [])),
    )


def _policies(config) -> list:
    """``(PlacementPolicy, image_sha256)`` pairs from ``placement.policies``, or the one ``policy``."""
    placement = config["placement"]
    entries = placement.get("policies")
    if entries is None:
        entries = [placement["policy"]]
    elif "policy" in placement:
        raise ValueError("give placement.policies or placement.policy, not both")
    if (not isinstance(entries, list) or not 1 <= len(entries) <= MAX_POLICIES
            or not all(isinstance(e, dict) for e in entries)):
        raise ValueError(f"placement.policies lists one to {MAX_POLICIES} policy objects")
    pairs = []
    for entry in entries:
        entry = dict(entry)
        image = entry.pop("image_sha256", config["image_sha256"])
        # The scheduler reads a policy's own size bounds from the same entry.
        entry.pop("max_profile", None)
        entry.pop("image_bytes", None)
        if not isinstance(image, str) or not re.fullmatch(r"[0-9a-f]{64}", image):
            raise ValueError("a policy image must be a pinned SHA-256")
        pairs.append((PlacementPolicy(repo=config["repo"], **entry), image))
    return pairs


def _worker_images(config, names) -> dict:
    """The one image each worker serves; the fleet image by default.

    An entry for a worker that is not configured or registered any more is
    ignored, so removing an added worker never wedges the fleet.
    """
    images = config.get("worker_images", {})
    if not isinstance(images, dict) or any(not isinstance(key, str) or not isinstance(value, str)
                                           or not re.fullmatch(r"[0-9a-f]{64}", value)
                                           for key, value in images.items()):
        raise ValueError("worker_images maps worker names to pinned SHA-256 images")
    return {name: images.get(name, config["image_sha256"]) for name in names}


def _check_images(policies, worker_images, declared=None):
    """Every policy image has a worker, and every worker serves some policy.

    ``declared`` holds the images added workers declare. One may be the
    worker a policy's image has; one no policy places is not an error: that
    worker serves nothing, and removing a policy never wedges the fleet.
    """
    served = set(worker_images.values())
    wanted = {image for _, image in policies}
    if wanted - served - set((declared or {}).values()):
        raise ValueError("a policy's image is served by no worker")
    if served - wanted:
        raise ValueError("a worker serves an image no policy places")


def _fleet_images(config, pinned, added):
    """Each worker's image, and the images added workers declare.

    A pinned or undeclared added worker serves its ``worker_images`` entry or
    the fleet image; a declared one is built for its declared image, which
    its owner's every offer must then attest.
    """
    declared = {row["host"]: row["image_sha256"] for row in added if "image_sha256" in row}
    names = [row["host"] for row in list(pinned) + list(added) if row["host"] not in declared]
    return _worker_images(config, names) | declared, declared


def _declared_image(config, row):
    """Refuse an added worker's declared image that this fleet cannot place."""
    declared = row.get("image_sha256")
    if declared is None:
        return None
    if declared not in {image for _, image in _policies(config)}:
        raise ValueError("no policy of this fleet places the worker's declared image")
    if config.get("worker_images", {}).get(row["host"], declared) != declared:
        raise ValueError("the pinned worker_images names another image for this worker")
    return declared


def _runtime_limit(config) -> int:
    """The longest a placed job may run, from the managed config (default 900 s)."""
    value = config.get("scheduler", {}).get("max_runtime_seconds", 900)
    if type(value) is not int or not 60 <= value <= 4 * 3600:
        raise ValueError("scheduler.max_runtime_seconds must be an integer from 60 to 14400")
    return value


def _lease_limit(placement: dict, managed: bool = False) -> tuple[int, int]:
    """The fleet lease limit and admission window.

    A managed fleet may give ``placement.max_leases: "offers"``: its workers'
    offers are then the only limit (each tick derives it, ``offered_lease_limit``),
    and this returns the absolute ceiling.
    """
    limit = placement.get("max_leases", 1)
    admit = placement.get("admit_seconds", MAX_ADMIT_SECONDS)
    if limit == "offers" and managed:
        limit = MAX_ACTIVE_LEASES
    if type(limit) is not int or not 1 <= limit <= MAX_ACTIVE_LEASES:
        raise ValueError(f"placement.max_leases must be an integer from 1 to {MAX_ACTIVE_LEASES}"
                         + (' or "offers"' if managed else ""))
    if type(admit) is not int or not 0 < admit <= MAX_ADMIT_SECONDS:
        raise ValueError(f"placement.admit_seconds must be an integer from 1 to {MAX_ADMIT_SECONDS}")
    return limit, admit


def _preference(config) -> dict:
    """Each worker's placement tier from the reviewed ``placement.worker_order`` list.

    The list names workers fastest first. A worker it leaves out shares the
    tier after the last one listed, where free memory still decides. Like a
    policy's ``hosts`` it is not pinned in the binding: reordering it changes
    only which fitting worker is chosen, never what may run where.

    ``placement.tiers`` (``vm_tiers``) groups the workers: a worker's tier is
    its tier's place in that list, and a worker no tier lists belongs to the
    first one, so it is never held back. Here a tier only ranks its workers;
    when a later tier takes jobs is the Scheduler's to decide on each tick.

    With both keys the list orders the workers within each tier. The rank
    stays one number, the tier's place times one more than the list's length
    plus the worker's place in the list, so an earlier tier's worker always
    goes before a later tier's, whatever the list says. With one key alone
    the rank is what that key gives by itself.
    """
    order = config.get("placement", {}).get("worker_order", [])
    if (not isinstance(order, list) or len(order) > 32
            or any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name)
                   for name in order)
            or len(set(order)) != len(order)):
        raise ValueError("placement.worker_order lists distinct worker names, fastest first (at most 32)")
    gated = vm_tiers.settings(config.get("placement", {}))
    if gated is not None:
        if "scheduler" not in config:
            # Only the managed Scheduler opens and closes tiers. Elsewhere they
            # would only order the workers, and every tier would take jobs.
            raise ValueError("placement.tiers needs a Scheduler-managed fleet")
        tiers, stride = tier_ranks(gated), len(order) + 1
        return {name: tiers.get(name, tiers[None]) * stride + (order.index(name) if name in order else len(order))
                for name in [*order, *tiers]}
    return {name: tier for tier, name in enumerate(order)} | {None: len(order)}


def _ranked(owner, tiers: dict):
    owner.tier = tiers.get(owner.host, tiers[None])
    return owner


# The controller's Forgejo requests. The runner queue endpoint has taken 26-60 s
# while Forgejo stalls, and a shorter limit fails the whole tick, so nothing is
# placed; 90 s leaves room above the worst seen. When a slow answer outlasts a
# worker's offer, placement observes the workers again
# (vm_canary.REFRESH_AFTER_SECONDS).
FORGE_TIMEOUT_SECONDS = 90


def _owner(row, image, forge_origin, run_timeout=990):
    return RemoteOwner(row["host"], row["authority"], image, OwnerRoute(
        endpoint=row["endpoint"], known_hosts=Path(row["known_hosts"]),
        identity_file=Path(row["identity_file"]), executable=row["executable"],
        config=row["config"],
    ), forge_origin, run_timeout=run_timeout)


def _pinned_workers(config) -> list:
    workers = config.get("workers")
    if not isinstance(workers, list) or not 1 <= len(workers) <= MAX_WORKERS:
        raise ValueError(f"fleet mode needs one to {MAX_WORKERS} pinned workers")
    return workers


def _workers(config, leases, args):
    """Add, list or remove a worker kept outside the pinned binding."""
    registry = WorkerRegistry(leases.path)
    if args.command == "worker-list":
        return {"workers": registry.rows()}
    if "scheduler" not in config:
        # Only the Scheduler holds a new worker until it is enrolled; an
        # unmanaged fleet would place jobs on it at once.
        raise ValueError("workers are added only to a Scheduler-managed fleet")
    configured = _pinned_workers(config)
    if args.command == "worker-add":
        row = validate_row(json.loads(_private_file(args.worker)))
        declared = _declared_image(config, row)
        owner = _owner(row, declared or config["image_sha256"], config["forge_origin"])
        # The owner confirms its identity over exactly the route being
        # registered, with the bare request a held owner accepts.
        reply = subprocess.run(owner.route.command(), input='{"action":"identity"}\n', text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=False)
        if reply.returncode or len(reply.stdout) > 1024:
            raise RuntimeError("the worker did not answer an identity request over its pinned route")
        proved = json.loads(reply.stdout)
        if declared is not None and proved == {"host": row["host"], "authority": row["authority"]}:
            # A declared image must be the one the owner itself serves: its
            # offer over the same route attests it. Every tick checks again.
            try:
                owner.observe_capacity()
            except (OSError, RuntimeError, KeyError, TypeError, ValueError):
                pass
            if owner.attested_image != declared:
                raise RuntimeError("the worker's offer did not attest its declared image; check the "
                                   "owner's image, or retry if it was busy")
        return {"status": "worker_added", "worker": registry.add(row, configured, proved)}
    host = args.host
    # Exclude Scheduler ticks and executors, then decide and delete in one
    # transaction, so no tick enrolls the worker between the check and removal.
    with scheduler_tick_lock(leases.path), leases.exclusive_execution(wait=False), \
            closing(leases._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM vm_leases WHERE host = ? AND phase != 'released'", (host,)).fetchone():
            raise ValueError("this worker still holds a lease; reconcile it first")
        managed = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='fleet_scheduler'").fetchone()
        flags = json.loads(db.execute("SELECT hosts FROM fleet_scheduler").fetchone()[0]) if managed else {}
        if flags.get(host, {}).get("enrolled"):
            raise ValueError("remove this worker through the Scheduler first, after a verified drain")
        rows = WorkerRegistry.rows_in(db)
        gone = next((row for row in rows if row["host"] == host), {})
        if "image_sha256" in gone:
            # Every tick refuses a policy image no worker serves, so the last
            # worker serving one stays until another serves it.
            _, declared = _fleet_images(config, configured, [row for row in rows if row["host"] != host])
            remaining = set(_worker_images(config, [row["host"] for row in configured]).values())
            if (gone["image_sha256"] in {image for _, image in _policies(config)}
                    and gone["image_sha256"] not in remaining | set(declared.values())):
                raise ValueError("this worker is the only one serving a policy's image; add another first")
        if not registry.remove_in(db, host):
            raise ValueError("no added worker has this name")
        if host in flags:
            # Forget its held flags too, so a later add starts clean.
            del flags[host]
            db.execute("UPDATE fleet_scheduler SET hosts = ? WHERE singleton = 1", (json.dumps(flags),))
    return {"status": "worker_removed", "host": host}


EXECUTOR_MARGIN_SECONDS = 600


def _executor_launcher(config_path: Path, runtime_seconds: int, state_directory: Path):
    """Start one transient executor unit per exact attempt; ``False`` if it exists."""
    source = Path(__file__).resolve().parent.parent

    def launch(job: dict, policy: int = 0) -> bool:
        exact = {key: int(job[key]) for key in ("run_id", "job_id", "attempt")}
        unit = f"ci-fleet-attempt-{exact['job_id']}-{exact['attempt']}"
        command = ["systemd-run", "--quiet", "--collect", "--unit", unit,
                   "--property", f"RuntimeMaxSec={runtime_seconds + EXECUTOR_MARGIN_SECONDS}",
                   "--property", "MemoryMax=128M", "--property", "MemorySwapMax=0",
                   "--property", "CPUQuota=25%", "--property", "UMask=0077",
                   # The poller's sandbox: only the ledger is writable.
                   "--property", "ProtectSystem=strict", "--property", "ProtectHome=yes",
                   "--property", "PrivateTmp=yes", "--property", "NoNewPrivileges=yes",
                   "--property", f"ReadWritePaths={state_directory}",
                   *(("--setenv", "SSL_CERT_FILE=" + os.environ["SSL_CERT_FILE"])
                     if os.environ.get("SSL_CERT_FILE") else ()),
                   sys.executable, "-E", "-s", "-B", str(source / "ci-fleet"), "firecracker",
                   "--config", str(config_path), "execute",
                   "--run-id", str(exact["run_id"]), "--job-id", str(exact["job_id"]),
                   "--attempt", str(exact["attempt"]), "--policy", str(int(policy))]
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True, timeout=30, check=False)
        if result.returncode == 0:
            return True
        if "already" in result.stderr or "exists" in result.stderr:
            return False
        raise RuntimeError("the attempt executor did not start")

    return launch


def _fleet(config, leases, forge, command, args=None):
    if command not in ("plan", "dispatch", "poll", "reconcile", "scheduler-init", "migrate-fairness", "execute"):
        raise ValueError("unsupported fleet command")
    pinned = _pinned_workers(config)
    # Added workers join only a Scheduler-managed fleet, where they start held.
    added = (WorkerRegistry(leases.path).rows()
             if "scheduler" in config and isinstance(leases, LeaseStore) else [])
    rows = list(pinned) + added
    if len(rows) > MAX_WORKERS:
        raise ValueError(f"a fleet has at most {MAX_WORKERS} workers")
    active = leases.active()
    if any(lease.authority is None for lease, *_ in leases.active_leases()):
        raise RuntimeError("reconcile the legacy lease with its original local configuration")
    leases.bind_authority({"mode": "fleet", "machine": Path("/etc/machine-id").read_text().strip(),
                           "forge_origin": config["forge_origin"],
                           "repo": config["repo"], "tunnel_path": config["forge_tunnel"]["path"],
                           "tunnel_uid": config["forge_tunnel"]["uid"]})
    if command == "reconcile" and active is None:
        return
    placement_enabled = config.get("placement", {}).get("enabled") is True
    managed = "scheduler" in config
    max_leases, admit_seconds = _lease_limit(config.get("placement", {}), managed)
    if command == "migrate-fairness" and not managed:
        raise ValueError("migration requires a managed scheduler")
    if command == "execute" and not managed:
        raise ValueError("executors run attempts a managed tick placed")
    if not managed and "policies" in config.get("placement", {}):
        raise ValueError("placement.policies needs a Scheduler-managed fleet")
    refuse_unmanaged_hosts(config)
    # A managed tick never runs a job itself, so it can admit several leases.
    concurrent = not managed and max_leases > 1 and command in ("dispatch", "poll") and placement_enabled
    if command == "dispatch" and managed:
        raise ValueError("managed scheduling uses the scheduler poller")
    if command == "scheduler-init" and (not managed or active is not None or placement_enabled):
        raise ValueError("initialization requires a managed fleet with dispatch disabled and no active lease")
    if command == "dispatch" and not placement_enabled:
        raise ValueError("automatic placement is disabled")
    if command == "poll" and not managed and not placement_enabled and active is None:
        print(json.dumps({"status": "disabled"}))
        return
    if command == "plan" and len(leases.active_leases()) >= max_leases:
        # An opt-in controller can still report its observed wait and handoff
        # state while every lease is occupied. Its plan remains read-only.
        if not managed or all(policy.fair_wait_seconds is None for policy, _ in _policies(config)):
            print(json.dumps({"status": "active_reservation"}))
            return
    image = config["image_sha256"]
    names = [row["host"] for row in rows]
    if len(set(names)) != len(names):
        raise ValueError("duplicate worker name")
    tiers = _preference(config)
    if concurrent:
        placement = config["placement"]
        policy = PlacementPolicy(repo=config["repo"], **placement["policy"])

        def owners():
            return {row["host"]: _ranked(_owner(row, image, config["forge_origin"]), tiers) for row in rows}

        report = dispatch_concurrently(forge, leases, policy, Resources(**config["profile"]), owners,
                                       image, max_active=max_leases, admit_seconds=admit_seconds)
        print(json.dumps(report, sort_keys=True))
        return
    # Planning is read-only. With room under the lease limit it previews the
    # next placement and never reconciles another executor's lease.
    # An added worker may declare its image; the Scheduler counts it only
    # while the owner's offer attests it.
    all_images, declared = _fleet_images(config, pinned, added) if managed else ({}, {})
    if managed and command in ("plan", "poll", "execute", "migrate-fairness"):
        _check_images(_policies(config), {name: image for name, image in all_images.items()
                                          if name not in declared}, declared)
    # A managed tick or executor reconciles only leases whose executor is gone.
    reconciling = command == "reconcile" or (
        active is not None and command != "plan" and not (managed and command in ("poll", "execute", "migrate-fairness")))
    if reconciling:
        hosts = {lease.host for lease, *_ in leases.active_leases()}
        rows = [row for row in rows if row["host"] in hosts]
        if not rows:
            raise RuntimeError("restore the active lease's original worker route before reconciliation")
    worker_images = {row["host"]: all_images[row["host"]] for row in rows if row["host"] in all_images}
    workers = {}
    skipped = []
    for row in rows:
        try:
            worker = _owner(row, worker_images.get(row["host"], image), config["forge_origin"],
                            _runtime_limit(config) + 90)
        except (OSError, ValueError):
            # One broken added route must not stop the pinned workers. An
            # enrolled worker without its route still stops the tick in load.
            if row not in added:
                raise
            skipped.append(row["host"])
            continue
        workers[worker.host] = _ranked(worker, tiers)
    added = [row for row in added if row["host"] not in skipped]
    if reconciling:
        try:
            reconcile_canary(forge, leases, workers, wait=command == "reconcile")
        except BlockingIOError:
            print(json.dumps({"status": "active_reservation"}))
        else:
            if command in ("dispatch", "poll"):
                print(json.dumps({"status": "reconciled"}))
    elif managed and command in ("plan", "poll", "scheduler-init", "migrate-fairness", "execute"):
        policies = _policies(config)
        policy = policies[0][0]
        if "profile" in config:
            raise ValueError("a managed fleet sizes each job from the collector catalog; remove the fixed profile")
        control = SchedulerControl(leases, config, workers, policy, added=added, policies=policies,
                                   worker_images=config.get("worker_images"))
        if command == "scheduler-init":
            # Start one past the collector's last generation. The collector
            # refuses a regression, and a request still pending at that
            # generation was meant for the old ledger, so it must not match.
            channel = config["scheduler"]
            last = SchedulerClient(
                channel["origin"], _private_file(Path(channel["token_file"])).strip()).collector_generation()
            control.initialize(generation=last + 1)
            print(json.dumps({"status": "scheduler_initialized", "generation": control.generation}))
            return
        channel = config["scheduler"]
        client = SchedulerClient(channel["origin"], _private_file(Path(channel["token_file"])).strip())
        if command == "migrate-fairness":
            if skipped:
                raise ValueError("restore all registered owner routes before migration")
            if args.credit_schema:
                if args.config != fairness_migration.BRIX2_CONFIG:
                    raise ValueError("unexpected Brix2 FairWait configuration path")
                manifest = json.loads(_private_file(args.credit_schema))
                result = fairness_migration.migrate_credit(control, client, manifest)
                print(json.dumps(result, sort_keys=True))
                return
            target = json.loads(_private_file(args.to_config))
            policies = _policies(target)
            updated = SchedulerControl(leases, target, workers, policies[0][0], added=added, policies=policies,
                                       worker_images=target.get("worker_images"))
            result = fairness_migration.migrate(control, updated, config, target, client)
            print(json.dumps(result, sort_keys=True))
            return
        if command == "plan":
            print(json.dumps(control.plan(forge, client), sort_keys=True))
            return
        if command == "execute":
            exact = {"repo_id": policy.repo_id, "run_id": args.run_id, "job_id": args.job_id,
                     "attempt": args.attempt}
            print(json.dumps(control.execute(forge, client, exact, args.policy), sort_keys=True))
            return
        control.launch = _executor_launcher(args.config, _runtime_limit(config), Path(config["state_directory"]))
        try:
            result = control.run_idle(forge, client)
        except BlockingIOError:
            result = {"status": "active_reservation"}
        if skipped:
            result["skipped_workers"] = skipped
        print(json.dumps(result, sort_keys=True))
    else:
        placement = config["placement"]
        dispatch = command in ("dispatch", "poll")
        policy = PlacementPolicy(repo=config["repo"], **placement["policy"])
        report = place_on_hosts(forge, leases, policy, Resources(**config["profile"]),
                                workers, image, dispatch=dispatch, max_active=max_leases)
        print(json.dumps(report, sort_keys=True))


def main(argv):
    parser = argparse.ArgumentParser(
        prog="ci-fleet firecracker",
        description="Run or reclaim a reviewed one-job pilot on this provisioned Linux host.",
    )
    parser.add_argument("--config", required=True, type=Path,
                        help="private host config and pinned pilot image")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--approved-job", required=True, type=Path,
                     help="private JSON file identifying one reviewed exact attempt")
    commands.add_parser("reconcile")
    commands.add_parser("owner", help="serve one authenticated worker request on standard input")
    commands.add_parser("wait-turn", help="wait until this worker's VMs are gone: ExecStartPre of its turn_unit")
    seed = commands.add_parser("template-seed", help="fill this worker's configured scratch templates, in a VM without a job")
    seed.add_argument("--registry-auth", type=Path,
                      help="private Docker client config.json, for an image that needs credentials to pull")
    commands.add_parser("template-list", help="list this worker's scratch templates")
    unseed = commands.add_parser("template-remove", help="delete one scratch template; running VMs keep their copies")
    unseed.add_argument("--name", required=True, help="the name template-list shows")
    commands.add_parser("plan", help="report one automatic placement decision")
    commands.add_parser("dispatch", help="run one eligible attempt when explicitly enabled")
    commands.add_parser("scheduler-init", help="initialize a disabled managed fleet ledger")
    migration = commands.add_parser("migrate-fairness", help="migrate only background fairness thresholds on a held fleet")
    change = migration.add_mutually_exclusive_group(required=True)
    change.add_argument("--to-config", type=Path, help="private reviewed target configuration")
    change.add_argument("--credit-schema", type=Path, help="private same-binding credit-schema transaction manifest")
    commands.add_parser("poll", help="run one fleet tick, reconciling active work even when disabled")
    execute = commands.add_parser("execute", help="run one exact attempt a managed tick placed")
    for flag in ("--run-id", "--job-id", "--attempt"):
        execute.add_argument(flag, required=True, type=int)
    execute.add_argument("--policy", type=int, default=0, help="index into placement.policies")
    add = commands.add_parser("worker-add", help="add a provisioned worker to this fleet without a new ledger")
    add.add_argument("--worker", required=True, type=Path,
                     help="JSON worker route printed by tools/ci-fleet-firecracker-add-node")
    commands.add_parser("worker-list", help="list workers added after the ledger was initialized")
    remove = commands.add_parser("worker-remove", help="forget an added worker that is not enrolled")
    remove.add_argument("--host", required=True)
    args = parser.parse_args(argv)

    if sys.platform != "linux" or os.geteuid() != 0:
        parser.error("the pilot must run as root on the provisioned Linux host")
    try:
        config = json.loads(_private_file(args.config))
        if args.command == "owner":
            worker = FirecrackerOwner(_local_pilot(config["host"]), config["owner_slot"],
                                      config["forge_origin"])
            frame = sys.stdin.buffer.read(MAX_RPC_BYTES + 1)
            if len(frame) > MAX_RPC_BYTES:
                raise ValueError("worker request exceeds its byte limit")
            request = json.loads(frame)
            if not isinstance(request, dict):
                raise ValueError("invalid worker request")
            print(json.dumps(worker.handle(request), sort_keys=True))
            return 0
        if args.command == "wait-turn":
            _local_pilot(config["host"]).wait_for_turn()
            return 0
        if args.command.startswith("template-"):
            if "owner_slot" not in config:
                raise ValueError("scratch templates belong to a worker's owner configuration")
            pilot = _local_pilot(config["host"])
            if args.command == "template-seed":
                seed_templates(pilot, config["forge_origin"], lambda: (
                    json.loads(_private_file(args.registry_auth)) if args.registry_auth else None))
            elif args.command == "template-remove":
                remove_template(pilot, args.name)
            print(json.dumps({"templates": templates(pilot)}, sort_keys=True))
            return 0
        fleet = "workers" in config
        if args.command in ("poll", "scheduler-init", "migrate-fairness", "execute") and not fleet:
            raise ValueError("poll requires a fleet controller configuration")
        if fleet:
            tunnel = ForgeTunnel(Path(config["forge_tunnel"]["path"]), config["forge_tunnel"]["uid"])
        else:
            if "owner_slot" in config:
                raise ValueError("the worker slot must be used through its owner endpoint")
            pilot = _local_pilot(config["host"])
            tunnel = pilot.tunnel
        state = Path(config["state_directory"])
        metadata = state.lstat()
        if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o077):
            raise ValueError("pilot state directory must be private and operator-owned")
        forge = Forgejo(config["forge_origin"], config["repo"],
                        _private_file(Path(config["token_file"])).strip(),
                        timeout=FORGE_TIMEOUT_SECONDS, opener=tunnel.open)
        ledger = state / "leases.sqlite"
        leases = LeaseStore(ledger, initialize=args.command not in ("poll", "migrate-fairness"))
        if args.command in ("worker-add", "worker-list", "worker-remove"):
            if not fleet:
                raise ValueError("workers are added to a fleet controller configuration")
            print(json.dumps(_workers(config, leases, args), sort_keys=True))
            return 0
        if fleet:
            _fleet(config, leases, forge, args.command, args)
            return 0
        leases.bind_authority({
            "machine": Path("/etc/machine-id").read_text().strip(),
            "host": pilot.host,
            "jail_path": str(pilot.jail_base),
            "filesystem": os.statvfs(pilot.jail_base).f_fsid,
            "forge_origin": config["forge_origin"],
            "repo": config["repo"],
            "tunnel_path": str(pilot.tunnel.path),
            "tunnel_uid": pilot.tunnel.owner_uid,
        })
        hosts = {pilot.host: pilot}
        if args.command == "reconcile":
            reconcile_canary(forge, leases, hosts)
        elif args.command in ("plan", "dispatch"):
            placement = config["placement"]
            dispatch = args.command == "dispatch"
            if dispatch and placement.get("enabled") is not True:
                raise ValueError("automatic placement is disabled")
            policy = PlacementPolicy(repo=config["repo"], **placement["policy"])
            report = placement_pass(forge, leases, policy, Resources(**config["profile"]),
                                    pilot, dispatch=dispatch)
            print(json.dumps(report, sort_keys=True))
        else:
            job = ApprovedJob(**json.loads(_private_file(args.approved_job)))
            if job.repo != config["repo"]:
                raise ValueError("approved attempt differs from the pilot repository")
            now = int(time())
            report = run_canary(
                forge, leases, job, pilot.image.sha256, Resources(**config["profile"]),
                [HostCapacity(pilot.host, now + 15, pilot.budget)], hosts,
            )
            print(json.dumps(report, sort_keys=True))
    except ForgejoError as error:
        print(f"Forgejo pilot request failed with status {error.status}", file=sys.stderr)
        return 2
    except sqlite3.Error as error:
        print(f"Firecracker lease ledger failed: {error}", file=sys.stderr)
        return 2
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as error:
        print(f"Firecracker pilot failed: {error}", file=sys.stderr)
        return 2
    return 0
