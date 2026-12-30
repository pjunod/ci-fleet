"""The collector's side of the coordination ledger: budgets from live state, routes, and the brief.

``cifleet/claims.py`` holds the ledger and the pure admission rules; this
module feeds them the collector's snapshot and the Firecracker controller's
last exchange, and answers ``/api/claims``, ``/api/intents`` and
``/api/brief``. See docs/OPERATIONS.md.
"""
from __future__ import annotations

import re
import sqlite3
import threading
import urllib.parse

from . import activity_match, claim_pauses, claims, controller_api, fleet, operations_detectors
from . import action_protocol as wire
from .operations_store import OperationsError
from .scheduler_plane import PLACE_LIMIT

CLAIM_ROUTE = re.compile(r"/api/(claims|intents)(?:/([0-9a-f]{32})/(renew|release|close))?")
VERBS = {"claims": ("renew", "release"), "intents": ("renew", "close")}
WORKER = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _coordination(config: dict) -> dict:
    section = config.get("coordination") or {}
    if not isinstance(section, dict) or set(section) - {"worker_hosts", "controller_timeout", "incus_reservations"}:
        raise ValueError("coordination takes worker_hosts, controller_timeout and incus_reservations")
    return section


def worker_hosts(config: dict) -> dict:
    """``coordination.worker_hosts``: Firecracker worker name -> the host it runs on (default: same name)."""
    mapping = _coordination(config).get("worker_hosts") or {}
    if (not isinstance(mapping, dict) or len(mapping) > 64
            or any(not isinstance(k, str) or not WORKER.fullmatch(k) or not isinstance(v, str)
                   or not claims.HOST.fullmatch(v) for k, v in mapping.items())):
        raise ValueError("coordination.worker_hosts maps worker names to host names")
    return dict(mapping)


def incus_reservations(config: dict) -> dict:
    """Load opted-in Incus promises by canonical host, independently of agent reports."""
    rows = _coordination(config).get("incus_reservations", [])
    if type(rows) is not list or len(rows) > 64:
        raise ValueError("coordination.incus_reservations must list at most 64 reservations")
    names = ("host", "agent", "project", "vm", "location", "runner")
    keys = set(names) | {"uuid", "memory_mib", "cpus"}
    aliases = config.get("hosts", {})
    result, guests, runners, instances = {}, set(), set(), set()
    for row in rows:
        if (type(row) is not dict or set(row) != keys
                or any(type(row[key]) is not str or not claims.HOST.fullmatch(row[key]) for key in names)
                or type(row["uuid"]) is not str or not claims.VM_UUID.fullmatch(row["uuid"])
                or type(row["memory_mib"]) is not int or not 1 <= row["memory_mib"] <= claims.MAX_MEMORY_MIB
                or type(row["cpus"]) is not int or not 1 <= row["cpus"] <= claims.MAX_CPUS):
            raise ValueError("invalid coordination.incus_reservations entry")
        if aliases.get(row["host"], {}).get("alias", row["host"]) != row["host"]:
            raise ValueError("coordination.incus_reservations requires the canonical physical host alias")
        guest = (row["host"], row["project"], row["vm"])
        if guest in guests or row["runner"] in runners or row["uuid"] in instances:
            raise ValueError("duplicate coordination.incus_reservations identity")
        guests.add(guest)
        runners.add(row["runner"])
        instances.add(row["uuid"])
        result.setdefault(row["host"], []).append(dict(row))
    return result


RESERVED_KEY = "reserved"  # a hosts-config entry's purpose for a host that takes no other work


def reserved_hosts(config: dict) -> dict[str, str]:
    """Every configured name of a host the operator reserves -> what for (``hosts.<name>.reserved``).

    A reservation is the physical host's, so it covers the entry's alias and every other entry with
    that alias. A value under the key that is not a purpose raises."""
    hosts = {name: entry for name, entry in (config.get("hosts") or {}).items() if isinstance(entry, dict)}
    purposes = {}
    for name, entry in hosts.items():
        if RESERVED_KEY not in entry:
            continue
        try:
            purposes[fleet.host_alias(name, hosts)] = wire.text(entry[RESERVED_KEY], RESERVED_KEY, 100).strip()
        except ValueError:
            raise ValueError(f"hosts.{name}.{RESERVED_KEY} must be a purpose of 1-100 characters") from None
    names = {name: fleet.host_alias(name, hosts) for name in hosts}
    return purposes | {name: purposes[alias] for name, alias in names.items() if alias in purposes}


def reserved_names(collector, snapshot: dict | None) -> dict[str, str]:
    """Lower-case spelling -> purpose, for every way a reserved host is spelled: its configured names, and
    the names its agent reports now or reported before a restart."""
    reserved = {name.lower(): purpose for name, purpose in collector.reserved_hosts.items()}
    if not reserved:
        return {}
    groups = [[alias, *names] for alias, names in (collector.host_names or {}).items()]
    groups += [[host["name"], host.get("alias") or host["name"], *(host.get("host_names") or ())]
               for host in (snapshot or {}).get("hosts") or []]
    for group in groups:
        purpose = next((reserved[name.lower()] for name in group if name.lower() in reserved), None)
        if purpose:
            reserved.update(dict.fromkeys((name.lower() for name in group), purpose))
    return reserved


def scheduler_view(collector, now: int) -> dict | None:
    if not collector.scheduler:
        return None
    return collector.scheduler.view(now)


def budgets(collector, now: int, snapshot: dict | None = None) -> dict:
    """Host budgets as of ``now``; an agent's age counts from the snapshot's build time."""
    snapshot = snapshot or collector.snapshot or collector.rebuild(now)
    if any(claim_pauses.ACTOR.fullmatch((r.get("pause") or {}).get("by") or "") for r in snapshot.get("runners") or []):
        snapshot = claim_pauses.returning(snapshot, collector.store.claims.view(now, kind="host")["active"])
    lag = max(0, now - int(snapshot.get("generated") or now))
    hosts = [dict(host, agent_age=None if host.get("agent_age") is None else host["agent_age"] + lag)
             for host in snapshot.get("hosts") or []]
    return claims.host_budgets(dict(snapshot, hosts=hosts), scheduler_view(collector, now),
                               collector.worker_hosts, now, incus_reservations=collector.incus_reservations,
                               reserved=reserved_names(collector, snapshot))


def priority_branches(config: dict) -> tuple[str, ...]:
    """``priority_branches``: the branches whose CI jobs the operator puts before all others."""
    value = config.get("priority_branches", [])
    if (not isinstance(value, list) or len(value) > PLACE_LIMIT or len(set(map(str, value))) != len(value)
            or any(not isinstance(name, str) or not 1 <= len(name) <= 255 or name != name.strip() for name in value)):
        raise ValueError(f"priority_branches must be a list of at most {PLACE_LIMIT} distinct branch names")
    return tuple(value)


def priority_runs(collector) -> list[int]:
    """The home-repository runs of a priority branch that have a job waiting, oldest first: of a pull request
    from it or into it, and those started on it."""
    branches = set(collector.priority_branches)
    if not branches:
        return []
    pulls = [pull for pull in collector.pulls if pull.get("repo") == collector.home
             and {pull.get("head_ref"), pull.get("base_ref")} & branches]
    refs = branches | {f"#{pull['number']}" for pull in pulls}
    jobs = (collector.snapshot or {}).get("jobs") or {}
    return sorted({job["run_id"] for job in jobs.get("waiting") or []
                   if job.get("repo") == collector.home and job.get("pr") in refs and job.get("run_id")})


def priority_jobs(config: dict) -> tuple[tuple[str, str], ...]:
    """``priority_jobs``: ``workflow.yml/job name`` of the jobs that go before all others while they wait."""
    value = config.get("priority_jobs", [])
    jobs = [tuple(name.split("/", 1)) if isinstance(name, str) else () for name in value] if isinstance(value, list) else [()]
    if (len(jobs) > PLACE_LIMIT or len(set(jobs)) != len(jobs)
            or any(len(job) != 2 or not job[0].endswith((".yml", ".yaml")) or not 1 <= len(job[1]) <= 255
                   or any(part != part.strip() for part in job) for job in jobs)):
        raise ValueError(f"priority_jobs must be a list of at most {PLACE_LIMIT} distinct workflow.yml/job name entries")
    return tuple(jobs)


PRIORITY_JOB_RUNS = PLACE_LIMIT // 2  # the rest of the list stays for priority branches and kept places


def priority_job_runs(collector) -> list[int]:
    """The home-repository runs whose priority job waits, oldest first. A run leaves the list when that job
    starts, so its later jobs take their usual turn; an old snapshot cannot show the start, so it names none."""
    wanted = set(collector.priority_jobs)
    if not wanted or not collector.fresh():
        return []
    jobs = (collector.snapshot or {}).get("jobs") or {}
    return sorted({job["run_id"] for job in jobs.get("waiting") or []
                   if job.get("repo") == collector.home and job.get("run_id")
                   and (job.get("workflow"), job.get("name")) in wanted})[:PRIORITY_JOB_RUNS]


def places(collector, now: int) -> dict[int, int]:
    """{run_id: place_run}: the runs of a waiting priority job and of the priority branches first of all, then
    the kept places while the list has room."""
    first = dict.fromkeys(list(dict.fromkeys(priority_job_runs(collector) + priority_runs(collector)))[:PLACE_LIMIT], 1)
    for run_id, place_run in collector.lane.places(now).items():
        if len(first) < PLACE_LIMIT:
            first.setdefault(run_id, place_run)
    return first


def exchange(collector, body: dict, now: int) -> dict:
    """The controller exchange, with every host claim charged to the workers on its host.

    When the ledger cannot be read the reply carries no ``claims``, and the
    controller keeps charging the ones it last recorded. The same holds for
    ``cordons`` when silence cannot be judged. A worker on a reserved host is
    cordoned too: the controller places VMs (CI jobs and compile leases) from
    its own offers, so its budget alone would not keep them off. ``places`` are the lane runs
    that keep an earlier run's place in the queue, and the runs of ``priority_branches`` and ``priority_jobs``; without
    them the controller orders by job ID.
    """
    reply = collector.scheduler.exchange(body, now)
    hosts = body["snapshot"]["hosts"]
    workers = [host["name"] for host in hosts]
    held = reserved_cordons(collector, hosts, now)
    # Judged for silence without the reservations: a lifted one leaves no cordon of its own behind.
    judged = [dict(host, cordon=None) if _reserved_cordon(host) else host for host in hosts
              if host["name"] not in {cordon["worker"] for cordon in held}]
    try:
        cordons = agent_cordons(collector, judged, now)
    except Exception:  # noqa: BLE001 - silence evidence must never cost the controller its exchange
        cordons = None
    if held:
        if cordons is None:  # what the controller would keep on its own, had the reply not named the reserved ones
            cordons = [{"worker": host["name"], "since": host["cordon"]["since"], "reason": host["cordon"]["reason"]}
                       for host in judged if isinstance(host.get("cordon"), dict)]
        cordons = cordons + held
    if cordons is not None:
        reply["cordons"] = cordons
    try:
        kept = places(collector, now)
    except Exception:  # noqa: BLE001 - an order must never cost the controller its exchange
        kept = {}
    if kept:
        reply["places"] = [{"run_id": run_id, "place_run": place_run} for run_id, place_run in kept.items()]
    try:
        active = collector.store.claims.view(now, kind="host")["active"]
    except (OperationsError, sqlite3.Error):
        return reply
    reply["claims"] = claims.firecracker_charges(active, collector.worker_hosts, workers)
    return reply


def _reserved_cordon(host: dict) -> bool:
    """Whether the cordon the controller reports for this worker is a reservation's, not a silent agent's."""
    cordon = host.get("cordon")
    return isinstance(cordon, dict) and str(cordon.get("reason")).startswith(claims.RESERVED)


def reserved_cordons(collector, hosts: list[dict], now: int) -> list[dict]:
    """A cordon for each worker whose host is reserved, dated when the controller first recorded one."""
    reserved = reserved_names(collector, getattr(collector, "snapshot", None))
    cordons = []
    for host in hosts if reserved else ():
        purpose = reserved.get(collector.worker_hosts.get(host["name"], host["name"]).lower())
        if purpose:
            cordons.append({"worker": host["name"], "since": host["cordon"]["since"] if _reserved_cordon(host) else now,
                            "reason": claims.RESERVED + purpose})
    return cordons


def cordon_summary(collector, hosts: list[dict], now: int) -> dict:
    """For the brief: workers the controller reports cordoned for a silent host agent, enrolled workers
    on a host with no known host agent (whose silence nothing would notice), and how many cordons the
    collector last withheld because they would have covered most of the watched fleet."""
    cordoned = [{"worker": h["name"], "since": h["cordon"]["since"], "reason": h["cordon"]["reason"]}
                for h in hosts if isinstance(h.get("cordon"), dict)]
    enrolled = [h["name"] for h in hosts if h.get("enrolled")]
    try:
        heard = agent_heard(collector, enrolled, now) or {}
    except Exception:  # noqa: BLE001 - the brief must not fail for one missing source
        heard = {}
    return {"cordoned": cordoned, "unwatched": sorted(w for w, last in heard.items() if last is None),
            "cordons_withheld": getattr(collector, "agent_cordons_withheld", 0)}


# A cordoned worker's host agents must report this long without a gap before the cordon lifts.
CORDON_LIFT_SECONDS = 60


def _spelling(names: dict, host: str) -> str:
    """``host`` as the collector's host name, compared without case."""
    return names.get(host.lower(), host).lower()


def agent_heard(collector, workers, now: int) -> dict | None:
    """Worker -> when a host agent of its host last reported, or None when no host agent is known for it.

    Agents are read from the durable source tracker that ``agent_silent`` uses, which also keeps the host
    each agent last reported under, so a collector restart keeps both. That host is spelled through the
    snapshot's names and aliases. None for the whole answer when the collector has no snapshot or source
    tracker to judge from.
    """
    sources = getattr(collector, "operations_sources", None)
    snapshot = getattr(collector, "snapshot", None)
    if sources is None or not snapshot:
        return None
    names = host_names(snapshot)
    with collector.lock:
        reported = {name: report.get("host") for name, report in collector.agents.items()}
    last = agent_last(sources, reported, getattr(collector, "retired_agents", frozenset()), names, now)
    return {worker: last.get(_spelling(names, collector.worker_hosts.get(worker, worker))) for worker in workers}


def agent_last(sources, reported: dict, retired, names: dict, now: int) -> dict:
    """Host (the collector's name for it, lower case) -> when a host agent there last reported, for every host
    a host agent has ever reported from. ``reported`` is agent -> the host in its latest report this run."""
    last = {}
    for key, source in sources.snapshot(now)[0].items():
        coverage = source.get("coverage") or {}
        if not key.startswith("agent:") or coverage.get("role") != "host":
            continue
        agent = key.removeprefix("agent:")
        received = source.get("received_at")
        if agent in retired or type(received) is not int:
            continue
        host = next((h for h in (coverage.get("host"), reported.get(agent), agent) if isinstance(h, str) and h), None)
        if host is None:
            continue
        host = _spelling(names, host)
        last[host] = max(last.get(host, received), received)
    return last


def agent_cordons(collector, hosts: list[dict], now: int) -> list[dict] | None:
    """The workers the controller must stop placing on: ``[{worker, since, reason}]``, or None (keep the last).

    A worker is cordoned once every host agent of its host has been silent for
    ``operations.agent_cordon_seconds``, counted from no earlier than this collector's start, so a
    collector outage does not cordon the fleet. A host with no known agent gives no evidence and is never
    newly cordoned. ``hosts`` is the controller's snapshot: a worker it already reports cordoned stays so,
    with the same ``since``, until its agents have reported for CORDON_LIFT_SECONDS without a gap, even
    across a collector restart.

    When new cordons would leave more than half of the watched workers cordoned, the silence is more
    likely the collector's (a partition, a rotated agent credential) than the hosts': no new cordon is
    sent, existing ones stay, and ``agent_silent`` incidents still report every silent agent.
    """
    try:
        config = operations_detectors.DetectorConfig.parse(collector.config.get("operations", {}))
    except ValueError:
        return None
    heard = agent_heard(collector, [host["name"] for host in hosts], now)
    if heard is None:
        return None
    watched = getattr(collector, "agent_watch_since", 0)
    reason = f"host agent silent for more than {config.agent_cordon_seconds} s"
    with collector.__dict__.setdefault("agent_cordon_lock", threading.Lock()):
        resumed = collector.__dict__.setdefault("agent_cordon_resumed", {})
        kept, new = [], []
        for host in hosts:
            worker, last, current = host["name"], heard[host["name"]], host.get("cordon")
            if isinstance(current, dict) and type(current.get("since")) is int:
                since = current["since"]
                if last is not None and last > since and now - last <= config.agent_stale_seconds:
                    if now - resumed.setdefault(worker, now) >= CORDON_LIFT_SECONDS:
                        resumed.pop(worker)
                        continue
                else:
                    resumed.pop(worker, None)
                kept.append({"worker": worker, "since": since, "reason": current.get("reason") or reason})
            else:
                resumed.pop(worker, None)
                if last is not None and now - max(last, watched) > config.agent_cordon_seconds:
                    new.append({"worker": worker, "since": last, "reason": reason})
        evidence = sum(last is not None for last in heard.values())
        withhold = bool(new) and evidence >= 2 and 2 * (len(kept) + len(new)) > evidence
        collector.agent_cordons_withheld = len(new) if withhold else 0
        return kept if withhold else kept + new


def host_names(snapshot: dict) -> dict:
    """Every way a host is spelled (its name, alias, reported host names; any case) -> its name."""
    names = {}
    for host in snapshot.get("hosts") or []:
        for spelling in (host.get("alias"), *(host.get("host_names") or ()), host["name"]):
            if spelling:
                names[spelling.lower()] = host["name"]
    return names


def canonical(body: dict, snapshot: dict) -> dict:
    """The request with every host it names spelled as the collector's host name, so holds on one host meet."""
    if not isinstance(body, dict):
        return body
    names = host_names(snapshot)
    body = dict(body)
    if isinstance(body.get("host"), str):
        body["host"] = names.get(body["host"].lower(), body["host"])
    if isinstance(body.get("resources"), list):
        body["resources"] = [f"host:{names.get(item[5:].lower(), item[5:])}"
                             if isinstance(item, str) and item.startswith("host:") else item
                             for item in body["resources"]]
    return body


def resume_refusal(collector, snapshot: dict, target: str, now: int) -> str | None:
    """Why resuming runner ``target`` would break a host claim's admission, or None.

    A claim admitted while a runner was paused relied on that runner's bound
    being free. Resuming it is refused while the host would then be over its
    promises; releasing the claim first is the way through.
    """
    runner = next((r for r in snapshot.get("runners") or [] if r["name"] == target), None)
    if runner is None or not runner.get("paused"):
        return None
    active = collector.store.claims.view(now, kind="host")["active"]
    if not active:
        return None
    resumed = dict(snapshot, runners=[dict(r, paused=False) if r["name"] == target else r
                                      for r in snapshot.get("runners") or []])
    for name, budget in budgets(collector, now, resumed).items():
        if f"host:{name}" not in {res for c in active for res in c["resources"]}:
            continue
        if not any(c["holder"] == target for c in budget["commitments"]):
            continue
        room = claims.headroom(budget, active)
        if room["memory"] < 0:
            holders = ", ".join(claims._holder_text(c) for c in room["claims"])
            return (f"resuming {target} would promise {name} {claims._gib(-room['memory'])} more than it has "
                    f"while {holders}; release the claim first")
    return None


def intent_refusal(snapshot: dict, runner: dict, intents: list[dict]) -> str | None:
    """Why ``runner`` must not start by itself while one of the active ``intents`` holds, or None.

    A disruptive intent that covers a runner (fleet.hold_covers) says that work there is about to be cut off,
    so the fleet's own automation brings nothing back into it. A person may still resume the runner: the
    intent's holder has to be able to.
    """
    host = {f"host:{runner.get('alias')}"}
    for row in snapshot.get("hosts") or []:
        if row.get("alias") == runner.get("alias"):
            host.update(f"host:{name}" for name in (row["name"], *(row.get("host_names") or ())))
    for intent in intents:
        if intent["disruptive"] and fleet.hold_covers(intent, runner, host):
            return (f"a disruptive change intent on {', '.join(intent['resources'])} covers it: "
                    f"{claims._holder_text(intent)}")
    return None


def get(collector, path: str, query: str, now: int) -> tuple[int, dict]:
    if path.startswith(controller_api.PREFIXES):
        return controller_api.get(collector, path, query, now)
    params = urllib.parse.parse_qs(query, keep_blank_values=True)
    try:
        if any(len(v) != 1 for v in params.values()):
            raise claims.ClaimError(400, "each parameter is given once")
        params = {key: value[0] for key, value in params.items()}
        if path == "/api/claims/preview":
            return 200, preview(collector, params, now)
        if path == "/api/occupancy":
            return 200, occupancy(collector, params, now)
        params = {key: [value] for key, value in params.items()}
        if set(params) - {"history"}:
            raise claims.ClaimError(400, "the only parameter is history")
        history = params.get("history", ["0"])[0]
        history = int(history) if history.isascii() and history.isdigit() and len(history) <= 3 else -1
        if path == "/api/brief":
            return 200, brief(collector, now)
        kind = "host" if path == "/api/claims" else "intent"
        return 200, collector.store.claims.view(now, kind=kind, history=history)
    except claims.ClaimError as error:
        return error.status, {"error": str(error)}


def post(collector, path: str, actor: str, body: dict, now: int) -> tuple[int, dict]:
    if path.startswith(controller_api.PREFIXES):
        if path == "/api/requests":
            body = canonical(body, collector.snapshot or collector.rebuild(now))
        return controller_api.post(collector, path, actor, body, now)
    match = CLAIM_ROUTE.fullmatch(path)
    if not match:
        return 404, {"error": "unknown coordination route"}
    collection, claim_id, verb = match.groups()
    ledger = collector.store.claims
    try:
        if claim_id is None:
            snapshot = collector.snapshot or collector.rebuild(now)
            body = canonical(body, snapshot)
            if collection == "claims":
                if not snapshot.get("runners"):  # their memory is not charged yet: a claim could over-commit a host
                    raise claims.ClaimError(503, "the collector has just started and has not read the runners yet; "
                                                 "ask again in a minute")
                if isinstance(body, dict) and body.get("pause") is not None:
                    plan = claim_pauses.plan(collector, snapshot, body["pause"], body.get("host"), now)
                    result = ledger.request_host(actor, dict(body, host=plan["host"]), plan["budgets"], now, plan)
                else:
                    result = ledger.request_host(actor, body, budgets(collector, now, snapshot), now)
            else:
                result = ledger.declare_intent(actor, body, now)
            return (200 if result["granted"] else 202 if result.get("pending") else 409), result
        if verb not in VERBS[collection]:
            return 400, {"error": "claims are renewed and released; intents are renewed and closed"}
        if ledger.kind_of(claim_id) not in (None, "host" if collection == "claims" else "intent"):
            return 404, {"error": f"{claim_id} is not one of the {collection}"}
        if verb == "renew":
            return 200, ledger.renew(claim_id, actor, body, now, reserved=reserved_names(collector, collector.snapshot))
        return 200, ledger.end(claim_id, actor, body, now)
    except claims.ClaimError as error:
        return error.status, {"error": str(error)}


def brief(collector, now: int) -> dict:
    """The fleet picture an agent session needs before it asks for a host or changes anything."""
    snapshot = collector.snapshot or collector.rebuild(now)
    host_budgets = budgets(collector, now, snapshot)
    reserved = reserved_names(collector, snapshot)
    holds = collector.store.claims.view(now)["active"]
    waiting_on = waiting_jobs(snapshot)
    measured = {host["name"]: {key: int(value or 0) for key, value in ((host.get("metrics") or {}).get("mem_used") or {}).items()}
                for host in snapshot.get("hosts") or []}
    hosts = []
    for name, budget in sorted(host_budgets.items()):
        room = claims.headroom(budget, holds)
        if budget["reserved"]:  # it offers nothing, whatever is free
            room.update(memory=min(0, room["memory"]), cpus=min(0, room["cpus"]))
        paused = [c["holder"] for c in budget["commitments"] if c["kind"] == "runner" and c["state"] == "paused"]
        hosts.append({"host": name, "alias": budget["alias"], "waiting_jobs": waiting_on.get(budget["alias"] or name, []),
                      "mem_total": budget["mem_total"], "cpus": budget["cpus"],
                      # Measured use (what the host's agent reports, by owner) and what claims hold there:
                      # together the memory spoken for, which every client shows the same way.
                      "mem_used": measured[name], "mem_claimed": sum(c["need"]["memory_mib"] for c in room["claims"]) * 2 ** 20,
                      "left_memory": room["memory"], "left_cpus": room["cpus"], "blocked": budget["blocked"],
                      "reserved": budget["reserved"],
                      "busy_runners": [c["holder"] for c in budget["commitments"]
                                       if c["kind"] == "runner" and c["state"] == "busy"],
                      "paused_runners": paused, "claims": [c["id"] for c in room["claims"]],
                      "over_claim": bool(room["claims"]) and budget["outside"] >
                      sum(c["need"]["memory_mib"] for c in room["claims"]) * 2 ** 20})
    # A host the budgets leave out (its agent reports no memory) takes no claim; say so rather than omit it.
    for host in snapshot.get("hosts") or []:
        if host["name"] not in host_budgets and not host.get("cloud"):
            purpose = reserved.get(host["name"].lower())
            hosts.append({"host": host["name"], "alias": host.get("alias"), "waiting_jobs": [], "mem_total": None,
                          "cpus": None, "mem_used": None, "mem_claimed": None, "left_memory": None, "left_cpus": None,
                          "blocked": claims.RESERVED + purpose if purpose else "no fresh agent report",
                          "reserved": purpose, "busy_runners": [], "paused_runners": [], "claims": [],
                          "over_claim": False})
    hosts.sort(key=lambda row: row["host"])
    waiting = [{"job": job.get("name"), "repo": job.get("repo"), "class": job.get("class"),
                "reason": job.get("reason"), "waited": job.get("waited"), "runs_on": job.get("runs_on")}
               for job in (snapshot.get("jobs") or {}).get("waiting", [])][:50]
    scheduler = scheduler_view(collector, now) or {}
    controller = scheduler.get("controller") or {}
    decision = controller.get("decision") or {}
    host_claims = [c for c in holds if c["kind"] == "host"]
    received = scheduler.get("received")
    fresh = received is not None and 0 <= now - received <= claims.CONTROLLER_FRESH
    # As in admission: a stale controller's acknowledgements say nothing about what it charges now.
    acknowledged = set(controller.get("claims_charged") or ()) if fresh else set()
    charges = claims.firecracker_charges(
        host_claims, collector.worker_hosts, [w["name"] for w in controller.get("hosts") or []])
    charged = {c["worker"] for c in charges}
    firecracker = {"configured": bool(collector.scheduler), "decision": decision.get("status"),
                   "charges_claims": "claims_charged" in controller,
                   # Only a claim on a host with a worker needs the controller to charge it.
                   "unacknowledged_claims": sorted({c["claim"] for c in charges} - acknowledged),
                   "workers_charged_by_claims": sorted(charged),
                   # A heuristic: the last decision found no room while claims hold worker hosts.
                   "no_capacity_with_claims": decision.get("status") == "no_capacity" and bool(charged),
                   # The placement tiers and which are open, as a controller that has them last judged them.
                   **({"tiers": controller["tiers"]} if fresh and controller.get("tiers") else {}),
                   **cordon_summary(collector, controller.get("hosts") or [] if fresh else [], now)}
    try:
        overflow = collector.overflow(now)
        overflow = {"state": overflow.get("state"), "reason": overflow.get("reason"), "paused": overflow.get("paused"),
                    "pools": [{"name": p["name"], "live_vms": p.get("live_vms"), "max_vms": p.get("max_vms"),
                               **{k: (p.get("outlook") or {}).get(k) for k in ("waiting", "old", "held")}}
                              for p in overflow.get("pools") or []]}
    except Exception as error:  # noqa: BLE001 - the brief must not fail for one missing source
        overflow = {"state": "unavailable", "reason": type(error).__name__}
    return {"schema_version": 1, "now": now, "snapshot_age": now - int(snapshot.get("generated") or now),
            "hosts": hosts, "pools": pool_capacity(snapshot), "claims": [c for c in holds if c["kind"] == "host"],
            # The static runners' tiers and what each holds, as the collector last judged them (runner_tiers).
            **({"runner_tiers": snapshot["runner_tiers"]} if snapshot.get("runner_tiers") else {}),
            "intents": [c for c in holds if c["kind"] == "intent"],
            "controller": controller_api.summary(collector, now), "waiting": waiting, "waiting_total": len((snapshot.get("jobs") or {}).get("waiting", [])),
            "firecracker": firecracker, "overflow": overflow}


def pool_capacity(snapshot: dict) -> list[dict]:
    """Effective against registered capacity for each pool with waiting jobs or a runner out of service
    (cifleet/fleet.py `_pool_capacity`): how much of a pool can take a job now, and why the rest cannot.

    A pool no workflow requests is left out. A paused runner that no listed pool explains is on a last
    row of its own, so every pause reaches the brief with its reason."""
    rows = []
    for pool in snapshot.get("pools") or []:
        if "effective" not in pool:
            continue  # a snapshot from before effective capacity
        degraded = pool.get("requested") and pool["effective"] < pool["registered"]
        if pool.get("waiting") or degraded:
            rows.append({"name": pool["name"], "effective": pool["effective"], "registered": pool["registered"],
                         "waiting": pool.get("waiting", 0), "out": pool.get("out", [])})
    explained = {entry["runner"] for row in rows for entry in row["out"]}
    rest = [runner for runner in snapshot.get("runners") or []
            if runner.get("paused") and runner["name"] not in explained]
    if rest:
        out = []
        for runner in rest:
            pause = runner.get("pause") or {}
            entry = {"runner": runner["name"], "where": runner["name"], "state": "paused", "by": pause.get("by")}
            if pause.get("reason"):
                entry["reason"] = pause["reason"]
            out.append(entry)
        rows.append({"name": "in no requested pool", "effective": 0, "registered": len(rest), "waiting": 0, "out": out})
    return rows


def waiting_jobs(snapshot: dict) -> dict[str, list[dict]]:
    """Host alias -> the waiting CI jobs a runner there could take, as the brief and the preview show them."""
    jobs = activity_match.waiting_by_host(snapshot.get("runners") or [], (snapshot.get("jobs") or {}).get("waiting", []),
                                          snapshot.get("pools") or [])
    return {host: [{"job_id": job.get("job_id"), "name": job.get("name"), "repo": job.get("repo"),
                    "pool": job.get("pool"), "waited": job.get("waited")} for job in found[:20]]
            for host, found in jobs.items()}


def _int_param(params: dict, name: str, low: int, high: int, default=None) -> int | None:
    value = params.get(name)
    if value is None:
        return default
    if not (value.isascii() and value.isdigit()) or len(value) > 7 or not low <= int(value) <= high:
        raise claims.ClaimError(400, f"{name} is {low}..{high}")
    return int(value)


def preview(collector, params: dict, now: int) -> dict:
    """Where a host claim of this size would be placed now, or why it would be refused. Writes nothing.

    The same admission ``POST /api/claims`` runs (``claims.admit`` over the
    same budgets and active holds), so a grant can still differ if the fleet
    changes before the request is made.
    """
    if set(params) - {"memory_mib", "cpus", "host"}:
        raise claims.ClaimError(400, "the parameters are memory_mib, cpus and host")
    memory = _int_param(params, "memory_mib", 1, claims.MAX_MEMORY_MIB)
    if memory is None:
        raise claims.ClaimError(400, "memory_mib is required")
    need = {"memory_mib": memory, "cpus": _int_param(params, "cpus", 0, claims.MAX_CPUS, 0)}
    host = params.get("host") or None
    if host is not None and not claims.HOST.fullmatch(host):
        raise claims.ClaimError(400, "invalid host name")
    snapshot = collector.snapshot or collector.rebuild(now)
    if host is not None:
        host = host_names(snapshot).get(host.lower(), host)
    host_budgets = budgets(collector, now, snapshot)
    active = collector.store.claims.view(now)["active"]
    if len(active) >= claims.MAX_ACTIVE:  # POST /api/claims answers 503 then, whatever the room
        outcome = {"granted": False, "reason": f"the ledger holds its limit of {claims.MAX_ACTIVE} active claims and "
                                                "intents", "holders": []}
    else:
        outcome = claims.admit(host_budgets, active, need, host)
    placed = outcome.get("host") if outcome["granted"] else None
    alias = (host_budgets[placed]["alias"] or placed) if placed else None
    return {"schema_version": 1, "now": now, "need": need, "asked_host": host, **outcome,
            "waiting_jobs": waiting_jobs(snapshot).get(alias, []) if placed else []}


OCCUPANCY_JOBS = 2000


def occupancy(collector, params: dict, now: int) -> dict:
    """Per host over the last ``hours``: CI jobs, holds, and unclaimed activity, for the console's timeline.

    Jobs come from the task table (finished in the window, and running now),
    holds from the claims ledger with its history, and unclaimed activity from
    the current activity view, which keeps only what is ongoing (from its
    first sighting). ``incomplete`` says plainly what the window does not hold.
    """
    if set(params) - {"hours"}:
        raise claims.ClaimError(400, "the only parameter is hours")
    hours = _int_param(params, "hours", 1, 24, 6)
    since = now - hours * 3600
    snapshot = collector.snapshot or collector.rebuild(now)
    names = {host.get("alias") or host["name"]: host["name"] for host in snapshot.get("hosts") or [] if not host.get("cloud")}
    hosts = {name: {"host": name, "jobs": [], "holds": [], "activity": [], "coverage": None} for name in names.values()}
    by_runner = {runner["name"]: names.get(runner.get("alias")) for runner in snapshot.get("runners") or []}
    incomplete = []

    def job_row(job, stopped, status):
        host = by_runner.get(job.get("runner") or "")
        if host in hosts and job.get("started"):
            hosts[host]["jobs"].append({"job_id": job.get("job_id"), "name": job.get("name"), "repo": job.get("repo"),
                                        "runner": job.get("runner"), "start": max(since, int(job["started"])),
                                        "end": None if stopped is None else int(stopped), "status": status})

    finished = collector.store.tasks_since(since, OCCUPANCY_JOBS)
    if len(finished) >= OCCUPANCY_JOBS:
        incomplete.append(f"more than {OCCUPANCY_JOBS} jobs finished in the window; the oldest are left out")
    for task in finished:
        job_row(task, task.get("stopped"), task.get("status"))
    for job in (snapshot.get("jobs") or {}).get("running", []):
        job_row(job, None, "running")

    holds = collector.store.claims.overlapping(since, now)
    if len(holds) >= 500:
        incomplete.append("more than 500 holds overlap the window; the newest are left out")
    for hold in holds:
        end = hold.get("ended_at") if hold["state"] != "active" else None
        row = {"id": hold["id"], "kind": hold["kind"], "state": hold["state"], "holder": hold["holder"],
               "purpose": hold.get("purpose"), "start": max(since, hold["created_at"]), "end": end,
               "expires_at": hold["expires_at"]}
        for resource in hold["resources"]:
            name = names.get(resource[5:], resource[5:]) if resource.startswith("host:") else None
            if name in hosts:
                hosts[name]["holds"].append(row)

    activity = snapshot.get("activity") or {}
    for item in activity.get("unattributed") or []:
        name = names.get(item.get("host"))
        if name in hosts:
            hosts[name]["activity"].append({"key": item.get("key"), "kind": item.get("kind"), "user": item.get("user"),
                                            "command": item.get("command") or item.get("name"),
                                            "start": max(since, int(item.get("unattributed_since") or now)), "end": None})
    for row in activity.get("hosts") or []:
        name = names.get(row.get("host"))
        if name in hosts:
            hosts[name]["coverage"] = {"state": row.get("coverage"), "reason": row.get("reason")}
    incomplete.append("unclaimed activity is kept only while it lasts: bars show what is ongoing now, "
                      "from when it was first seen; activity that ended earlier is not retained")
    states = {name: (host["coverage"] or {}).get("state") for name, host in hosts.items()}
    unobserved = sorted(name for name, state in states.items() if state not in ("observed", "excluded"))
    excluded = sorted(name for name, state in states.items() if state == "excluded")
    if excluded:
        incomplete.append("excluded from activity detection by the operator: " + ", ".join(excluded))
    if unobserved:
        incomplete.append("activity not observed on " + ", ".join(unobserved) + ": no bars there is not no activity")
    return {"schema_version": 1, "now": now, "since": since, "hours": hours,
            "hosts": [hosts[name] for name in sorted(hosts)], "incomplete": incomplete}
