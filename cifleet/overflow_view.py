"""The AWS overflow scaler as the console sees it (docs/OPERATIONS.md, "Status for the console").

The scaler publishes a bounded status document every tick (cifleet.overflow.status_document) into its systemd
RuntimeDirectory, world-readable. The collector only reads that file: it holds no AWS credentials and gains no
access to the scaler's ledger. Everything here is a pure function of that document, the fleet snapshot and the
clock, so the tests drive it with captured documents.

Unknown is never zero: a missing, unreadable or stale document, or a tick that could not reach AWS and the
forge, makes every live quantity None, and the console says why.
"""

from __future__ import annotations

import json
from pathlib import Path

from .overflow import NAME_PREFIX, STATUS_VERSION, Pool, pool_for

STATUS_PATH = "/run/ci-fleet-overflow/status.json"
MAX_BYTES = 1 << 20
MIN_STALE_S = 120  # or three scaler ticks, whichever is longer
LOST_STATUSES = ("failure", "cancelled")

# USD per instance-hour in us-east-1, an estimate: the cost study's snapshot for r7a.xlarge and m7a.2xlarge
# (historical price sample), Vantage on 2026-11-24 for the rest.
# Spot prices move; the collector config's overflow.rates overrides any of them.
DEFAULT_RATES = {
    "r7a.xlarge": {"spot": 0.126, "on_demand": 0.304},
    "r6a.xlarge": {"spot": 0.095, "on_demand": 0.2268},
    "m7a.2xlarge": {"spot": 0.254, "on_demand": 0.464},
    "m7a.xlarge": {"spot": 0.095, "on_demand": 0.23184},
    "m7a.4xlarge": {"on_demand": 0.92736},  # four m7a.xlarge; the archive pool never asks for spot
}

# What an operator should know about a pool beyond its numbers (docs/OPERATIONS.md, "Pools").
POOL_NOTES = {
    "general": "General jobs bring more secrets to AWS than heavy ones: FOLD_BOT_TOKEN, RELEASE_TAG_TOKEN, "
               "MEDIA_RUNTIME_SOURCE_TOKEN and LOCAL_REGISTRY_TOKEN (accepted under decision B).",
    "archive": "One 16-core VM per build job: launched as soon as the job is queued, drained when it has the job, "
               "terminated when the job ends. A VM-hour here costs about three times a heavy one.",
}

HOLD_TEXT = {
    "paused": "launches are paused by a drain (`ci-fleet-overflow resume` restarts them)",
    "max_vms": "the pool is at its maximum of {max_vms} VMs; the job waits for one to free",
    "ceiling": "the monthly VM-hour ceiling is reached; nothing launches until next month",
    "own_ceiling": "the pool's own monthly VM-hour ceiling is reached; it launches nothing until next month",
    "breaker": "the breaker is open: {failed} VMs failed to become ready in {window} h",
    "mirror": "the mirror does not hold every pinned image yet",
}


def read_status(path: str, now: float) -> dict:
    """{state: ok|stale|missing|invalid, reason, age, document}; document is None unless it parsed."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return {"state": "missing", "reason": "no status from the scaler: it is stopped, or predates the status "
                                              "export", "age": None, "document": None}
    except OSError as error:
        return {"state": "invalid", "reason": f"status unreadable: {error.strerror or error}", "age": None,
                "document": None}
    if len(raw) > MAX_BYTES:
        return {"state": "invalid", "reason": "status larger than 1 MiB; ignored", "age": None, "document": None}
    try:
        document = json.loads(raw)
    except ValueError:
        return {"state": "invalid", "reason": "status is not JSON", "age": None, "document": None}
    if not isinstance(document, dict) or document.get("version") != STATUS_VERSION:
        return {"state": "invalid", "reason": f"status version {document.get('version') if isinstance(document, dict) else '?'}"
                                              f" is not {STATUS_VERSION}", "age": None, "document": None}
    problem = _shape_problem(document)
    if problem:
        return {"state": "invalid", "reason": f"status malformed: {problem}", "age": None, "document": None}
    age = now - document["generated_at"]
    limit = max(MIN_STALE_S, 3 * float(document["config"].get("tick_s") or 30))
    if age > limit:
        return {"state": "stale", "reason": f"the scaler's last status is {int(age)} s old (limit {int(limit)} s)",
                "age": age, "document": document}
    return {"state": "ok", "reason": "", "age": age, "document": document}


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _shape_problem(document: dict) -> str:
    """What makes a version-1 document unusable, or "" — so a malformed file reads as invalid, not as a crash."""
    config = document.get("config")
    if not _number(document.get("generated_at")) or not isinstance(config, dict):
        return "generated_at and config are required"
    for key in ("wait_threshold_s", "launch_spacing_s", "monthly_ceiling_vm_hours"):
        if not _number(config.get(key)):
            return f"config.{key} must be a number"
    pools = config.get("pools")
    if not isinstance(pools, list) or not all(
            isinstance(p, dict) and isinstance(p.get("name"), str) and isinstance(p.get("labels"), list)
            and all(isinstance(label, str) for label in p["labels"]) and isinstance(p.get("max_vms"), int)
            and isinstance(p.get("markets", []), list) for p in pools):
        return "config.pools must be [{name, labels, max_vms}]"
    for key in ("vms", "closed", "events", "outlook", "waiting"):
        if key in document and not (isinstance(document[key], list) and all(isinstance(r, dict) for r in document[key])):
            return f"{key} must be a list of objects"
    if not all(isinstance(e.get("detail"), str) and _number(e.get("at")) for e in document.get("events", [])):
        return "events need at and detail"
    if not all(isinstance(o.get("pool"), str) and "held" in o and (o["held"] is None or isinstance(o["held"], str))
               and all(_number(o.get(key)) for key in ("serving", "max_vms", "spacing_until"))
               for o in document.get("outlook", [])):
        return "outlook rows need pool, held, serving, max_vms and spacing_until"
    if not all(_number(w.get("job_id")) and _number(w.get("first_seen")) for w in document.get("waiting", [])):
        return "waiting rows need job_id and first_seen"
    return ""


def _pools(document: dict) -> list[Pool]:
    return [Pool(p["name"], tuple(p["labels"]), tuple((t, bool(s)) for t, s in p.get("markets", [])),
                 int(p["max_vms"]), exact=bool(p.get("exact"))) for p in document["config"].get("pools", [])]


def live(status: dict) -> bool:
    """True when the scaler's latest tick saw AWS and the forge and is recent: live quantities are known."""
    document = status.get("document")
    return status["state"] == "ok" and bool(document and (document.get("tick") or {}).get("gathered"))


def phase_of(vm: dict) -> str:
    """The console's phase: launching, preparing, ready, busy, draining or closed."""
    phase = vm.get("phase")
    if phase == "launched":
        return "preparing" if vm.get("aws_state") == "running" else "launching"
    if phase == "ready":
        return "busy" if vm.get("job_running") is True or vm.get("forge_status") == "active" else "ready"
    return phase if phase in ("draining", "closed") else "unknown"


def _vm(vm: dict, now: float, known: bool) -> dict:
    row = dict(vm)
    row["state"] = phase_of(vm) if known or vm.get("phase") == "closed" else "unknown"
    row["uptime"] = (vm.get("terminated") or now) - vm["launched"] if vm.get("launched") else None
    return row


def rates_from(config: dict | None) -> dict:
    rates = {name: dict(value) for name, value in DEFAULT_RATES.items()}
    for name, value in ((config or {}).get("rates") or {}).items():
        if isinstance(value, dict):
            rates.setdefault(name, {}).update({k: float(v) for k, v in value.items()
                                               if k in ("spot", "on_demand") and isinstance(v, (int, float))})
    return rates


def spend(document: dict, rates: dict) -> dict:
    month = document.get("month") or {}
    shapes, cost, uncosted = [], 0.0, 0.0
    for shape in month.get("by_shape", []):
        rate = (rates.get(shape["type"]) or {}).get("spot" if shape["spot"] else "on_demand")
        row = dict(shape, rate=rate, cost=shape["vm_hours"] * rate if rate is not None else None)
        if rate is None:
            uncosted += shape["vm_hours"]
        else:
            cost += row["cost"]
        shapes.append(row)
    ceiling = document["config"].get("monthly_ceiling_vm_hours")
    # `vm_hours` is what `ceiling` is held against: every pool's hours, less those of a pool with its own
    # ceiling (listed in `own_ceilings`). A document from before own ceilings has only the total.
    return {"month_start": month.get("start"), "vm_hours": month.get("shared_vm_hours", month.get("vm_hours")),
            "ceiling": ceiling, "total_vm_hours": month.get("vm_hours"),
            "own_ceilings": list(month.get("own_ceilings") or []),
            "by_shape": shapes, "cost": cost, "uncosted_hours": uncosted, "estimate": True}


def spend_stop(document: dict) -> dict:
    """Whether the scaler has stopped launching for the whole fleet, and why: its launch breaker (VMs that
    failed to become ready) or the shared monthly VM-hour ceiling. The console calls this the spend stop.
    A pool's own ceiling stops only that pool and is not a fleet stop. ``since`` is None: the status file
    does not say when the stop began."""
    breaker = document.get("breaker") or {}
    if breaker.get("tripped"):
        hours = int((breaker.get("window_s") or 7200) // 3600)
        cause = f"{breaker.get('failed')} VMs failed to become ready in {hours} h"
    else:
        month = document.get("month") or {}
        ceiling = (document.get("config") or {}).get("monthly_ceiling_vm_hours")
        used = month.get("shared_vm_hours", month.get("vm_hours")) or 0
        cause = "VM-hour ceiling reached" if ceiling is not None and used >= ceiling else None
    return {"stopped": cause is not None, "cause": cause, "since": None}


def lost_jobs(vm: dict, tasks: list[dict]) -> list[dict]:
    """Tasks a spot interruption killed: on this VM's runner, running when the drain began, then failed."""
    started = vm.get("drain_started")
    if vm.get("drain_reason") != "spot interruption" or started is None:
        return []
    return [task for task in tasks if task.get("runner") == vm.get("name") and task.get("status") in LOST_STATUSES
            and (task.get("started") or 0) <= started and (task.get("stopped") is None or task["stopped"] >= started - 120)]


def spot_lost(document: dict | None, task: dict) -> dict | None:
    """The VM whose spot interruption killed this task, from the scaler's status, or None.

    Stricter than `lost_jobs`, which lists candidates for a person: the task must have ended
    at or after the drain began, so one that failed by itself just before is not blamed on AWS.
    A row whose drain time is not a plain timestamp is passed over, never raised on.
    """
    stopped = task.get("stopped")
    for vm in [*(document or {}).get("vms", []), *(document or {}).get("closed", [])]:
        started = vm.get("drain_started") if isinstance(vm, dict) else None
        if type(started) not in (int, float) or not 0 < started < 1e11:
            continue
        if type(stopped) in (int, float) and stopped >= started and lost_jobs(vm, [task]):
            return vm
    return None


def job_hint(job: dict, document: dict | None, known: bool, now: float) -> dict:
    """Will this waiting job get a cloud VM, and when; or why it stays local."""
    if document is None:
        return {"cloud": None, "text": "overflow state unknown"}
    config, pools = document["config"], _pools(document)
    labels = list(job.get("runs_on") or [])
    if config.get("repo") and not job.get("repo"):
        return {"cloud": None, "text": "overflow eligibility unknown: the job's repository is not known"}
    if config.get("repo") and job["repo"] != config["repo"]:
        return {"cloud": False, "text": f"stays local: the overflow scaler serves only {config['repo']}"}
    name = pool_for(labels, pools)
    if name is None:
        carried = set().union(*(set(p.labels) for p in pools)) if pools else set()
        extra = sorted(set(labels) - carried)
        if extra:
            text = f"stays local: no overflow pool carries {', '.join(extra)}"
        elif any(p.exact and set(labels) < set(p.labels) for p in pools):
            exact = next(p for p in pools if p.exact and set(labels) < set(p.labels))
            text = f"stays local: the {exact.name} pool takes only jobs asking for exactly {', '.join(exact.labels)}"
        else:
            text = "stays local: its labels span more than one overflow pool"
        return {"cloud": False, "text": text}
    if not known:
        return {"cloud": True, "pool": name, "eta": None, "text": f"{name} overflow pool; launch timing unknown"}
    outlook = next((o for o in document.get("outlook", []) if o["pool"] == name), None)
    first = next((w["first_seen"] for w in document.get("waiting", []) if w["job_id"] == job.get("job_id")), None)
    if outlook is None:
        return {"cloud": True, "pool": name, "eta": None, "text": f"{name} overflow pool; launch timing unknown"}
    # A pool may set its own wait (the archive's is 0); a document from before that carries only the config's.
    held, threshold = outlook["held"], outlook.get("wait_threshold_s", config["wait_threshold_s"])
    old = first is not None and now - first >= threshold
    # The outlook is the gate as this tick saw it: a launch it made serves the jobs already past the wait.
    if held is None and old:
        return {"cloud": True, "pool": name, "eta": document["generated_at"], "text": f"{name}: a VM is launching for it"}
    blocker = _shared_block(document, outlook)
    if not blocker and outlook["serving"] >= outlook["max_vms"]:
        blocker = HOLD_TEXT["max_vms"].format(max_vms=outlook["max_vms"])
    if held in ("paused", "max_vms", "ceiling", "breaker", "mirror"):
        return {"cloud": True, "pool": name, "eta": None, "held": held, "text": f"{name}: no launch, {_hold(held, outlook, document)}"}
    if held == "covered" and old:
        return {"cloud": True, "pool": name, "eta": None, "held": held,
                "text": f"{name}: a VM already booting or idle covers it"}
    eta = max(first + threshold if first is not None else now + threshold, outlook["spacing_until"])
    if first is None and not threshold:
        text = f"{name}: the scaler has not seen it yet; a VM launches on its next tick"
    elif first is None:
        text = f"{name}: the scaler has not seen it yet; a VM after {threshold // 60} min of waiting"
    else:
        text = f"{name}: a VM launches if it still waits"
    if blocker:
        text += f", but {blocker}"
    return {"cloud": True, "pool": name, "eta": None if blocker else eta, "held": held, "text": text}


def _hold(held: str, outlook: dict, document: dict) -> str:
    breaker = document.get("breaker") or {}
    if held == "ceiling" and outlook.get("own_ceiling"):
        held = "own_ceiling"
    return HOLD_TEXT[held].format(max_vms=outlook.get("max_vms"), failed=breaker.get("failed"),
                                  window=int((breaker.get("window_s") or 7200) // 3600))


def _shared_block(document: dict, outlook: dict) -> str:
    """A limit that would stop the launch once the job is old enough: pause, the pool's ceiling, breaker, mirror."""
    month, config = document.get("month") or {}, document["config"]
    if document.get("paused"):
        return HOLD_TEXT["paused"]
    if "ceiling" in outlook:  # the scaler's own count for the ceiling that governs this pool
        if outlook["ceiling_used"] >= outlook["ceiling"]:
            return HOLD_TEXT["own_ceiling" if outlook.get("own_ceiling") else "ceiling"]
    elif (month.get("vm_hours") or 0) >= config.get("monthly_ceiling_vm_hours", float("inf")):
        return HOLD_TEXT["ceiling"]
    if (document.get("breaker") or {}).get("tripped"):
        return _hold("breaker", {}, document)
    if (document.get("mirror") or {}).get("ready") is False:
        return HOLD_TEXT["mirror"]
    return ""


def runner_mark(runner: dict, document: dict | None, known: bool) -> dict | None:
    """What a forge runner is in AWS terms, or None for a local runner. The name is the scaler's contract."""
    name = runner.get("name") or ""
    if not name.startswith(NAME_PREFIX):
        return None
    mark = {"cloud": True, "instance_id": name[len(NAME_PREFIX):], "provider": "aws", "pool": None, "type": None,
            "spot": None, "zone": None, "state": "unknown", "in_ledger": None}
    if document is not None:
        vm = next((v for v in document.get("vms", []) if v.get("name") == name or (
            v.get("runner_id") is not None and v.get("runner_id") == runner.get("id"))), None)
        if vm:
            mark.update(pool=vm.get("pool"), type=vm.get("type"), spot=vm.get("spot"), zone=vm.get("zone"),
                        state=phase_of(vm) if known else "unknown", in_ledger=True)
        elif known:
            mark["in_ledger"] = False  # a registration with no open VM: the scaler deletes it on its next tick
        if mark["pool"] is None:
            mark["pool"] = pool_for(runner.get("labels") or [], _pools(document))
    return mark


def marks(status: dict, snapshot: dict, now: float) -> dict:
    """The compact overflow facts the Runners and Queue views need, carried in /api/snapshot."""
    document, known = status.get("document"), live(status)
    runners = {}
    for runner in snapshot.get("runners", []):
        mark = runner_mark(runner, document, known)
        if mark:
            runners[runner["name"]] = mark
    jobs = {str(job["job_id"]): job_hint(job, document, known, now) for job in snapshot.get("jobs", {}).get("waiting", [])
            if job.get("job_id") is not None}
    return {"state": status["state"], "live": known, "reason": status["reason"] or _tick_reason(document),
            "age": status["age"], "host": scaler_host(document), "runners": runners, "jobs": jobs}


def scaler_host(document: dict | None) -> str | None:
    """The host the scaler says it runs on (its own status document), or None from one that predates saying."""
    host = (document or {}).get("host")
    return host[:64] if isinstance(host, str) and host else None


def _tick_reason(document: dict | None) -> str:
    tick = (document or {}).get("tick") or {}
    if document and not tick.get("gathered"):
        return f"the scaler's last tick could not read AWS and the forge: {tick.get('error') or 'unknown error'}"
    return ""


def view(status: dict, snapshot: dict, rates: dict, now: float, tasks: list[dict], tasks_complete: bool = True) -> dict:
    """/api/overflow: pools, VMs, limits, spend and history. Live quantities are None when not known."""
    document, known = status.get("document"), live(status)
    body = {"schema_version": 1, "state": status["state"], "live": known,
            "reason": status["reason"] or _tick_reason(document), "age": status["age"], "now": now,
            "host": scaler_host(document)}
    if document is None:
        return body
    config = document["config"]
    vms = [_vm(vm, now, known) for vm in document.get("vms", [])]
    outlook = {o["pool"]: o for o in document.get("outlook", [])} if known else {}
    pools = []
    for pool in config.get("pools", []):
        mine = [vm for vm in vms if vm.get("pool") == pool["name"]]
        pools.append(dict(pool, vms=[vm["instance_id"] for vm in mine], note=POOL_NOTES.get(pool["name"], ""),
                          live_vms=sum(vm["phase"] in ("launched", "ready") for vm in mine) if known else None,
                          draining=sum(vm["phase"] == "draining" for vm in mine) if known else None,
                          outlook=outlook.get(pool["name"]),
                          hold=_hold(outlook[pool["name"]]["held"], outlook[pool["name"]], document)
                          if pool["name"] in outlook and outlook[pool["name"]]["held"] in HOLD_TEXT else ""))
    closed = []
    for vm in document.get("closed", []):
        row = _vm(vm, now, True)
        row["lost"] = [{key: task.get(key) for key in ("task_id", "job_id", "run_id", "run_index", "repo", "name",
                                                       "status", "started", "stopped")} for task in lost_jobs(vm, tasks)]
        closed.append(row)
    owned = {vm.get("name") for vm in vms}
    stray = sorted(r["name"] for r in snapshot.get("runners", [])
                   if (r.get("name") or "").startswith(NAME_PREFIX) and r["name"] not in owned) if known else None
    body.update({
        "generated_at": document["generated_at"],
        "tick": document.get("tick"),
        "config": {key: config.get(key) for key in ("repo", "region", "wait_threshold_s", "launch_spacing_s",
                                                    "idle_limit_s", "max_lifetime_s", "monthly_ceiling_vm_hours",
                                                    "launch_template_versions")},
        "paused": document.get("paused"),
        "breaker": document.get("breaker"),
        "mirror": document.get("mirror") if known else {"ready": None},
        "pools": pools,
        "vms": vms if known else None,
        "last_known_vms": vms,
        "waiting": document.get("waiting") if known else None,
        "spend": spend(document, rates),
        "closed": closed,
        "lost_complete": tasks_complete,  # False: older lost jobs exist that the links leave out
        "events": document.get("events", []),
        "stray_runners": stray,
    })
    return body


def tasks_for(store, document: dict | None, limit: int = 500) -> tuple[list[dict], bool]:
    """The failed tasks on the runners of VMs a spot interruption ended, and whether that list is complete."""
    names = sorted({vm["name"] for vm in (document or {}).get("closed", [])
                    if vm.get("name") and vm.get("drain_reason") == "spot interruption"})
    tasks = store.tasks_on_runners(names, LOST_STATUSES, limit) if names else []
    return tasks, len(tasks) < limit


def status_path(config: dict) -> str:
    return str(Path(((config.get("overflow") or {}).get("status")) or STATUS_PATH))
