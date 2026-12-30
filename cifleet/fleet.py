"""Join the forge, the roster, the workflows and agent reports into one snapshot.

Everything here is a pure function of its inputs: the collector feeds it live
data every poll, `./ci-fleet --direct` feeds it one fetch, and the tests
feed it captured responses. One snapshot is the only source of every count the
console, the CLI and `/metrics` show, so no two of them can disagree.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import re

from . import activity_match, claims as claims_ledger, label_contract, overflow_view, prs, runner_tiers, why_class
from .scheduler_plane import QUEUE_PENDING_SECONDS
from .runner_fleet import (
    IMPLICIT,
    Workflow,
    eligible,
    next_cron,
    requested_pools,
    label_classes,
    rostered_runners,
    scaler_pools,
)

# Labels every Linux lab job carries; a pool's short name leaves them out.
QUIET_LABELS = {IMPLICIT, "lab", "Linux", "X64"}
# Labels that describe how a runner is hosted rather than select work for it.
# They never count as "unused" just because no workflow asks for them.
DESCRIPTIVE = re.compile(r"^(incus|baremetal|laptop-vm|ubuntu-[0-9.]+|macOS|Linux|X64|ARM64|lab|self-hosted)$")
NAME = re.compile(r"^gha-(?P<host>[a-z0-9]+)-(?P<role>.+)$")
# AWS overflow runners (cifleet.overflow.NAME_PREFIX): the scaler registers and deletes them, they have no
# ci-fleet agent and belong in no roster. The name is the scaler's contract.
CLOUD_PREFIX = "gha-cloud-overflow-"
POLL_SECONDS = 5
LATE_REPORT_SECONDS = 60  # a report may arrive while a snapshot is being built
NOT_PICKED_UP_POLLS = 12  # an idle eligible runner for 60 s
LOADED_HOST = 0.40  # non-CI share of a host's cores
JANITOR_STALE_SECONDS = 86400

CLASS_ORDER = ("blocked", "held", "unsatisfiable", "offline_only", "busy", "not_picked_up", "on_demand", "queued")
ON_DEMAND_REASONS = {
    "starting": "The scheduler is starting an on-demand runner for this attempt",
    "waiting": "Waiting for an on-demand runner for this attempt",
    "no_capacity": "The scheduler has no on-demand capacity for this attempt",
    "yielded": "The scheduler yielded on-demand capacity to other work",
}


def scaler_label_sets(roster) -> frozenset:
    """Label sets the roster says only a scaler-launched VM carries (its `scaler_pools`)."""
    try:
        return frozenset(frozenset(pool["labels"]) for pool in scaler_pools(roster or {}))
    except (ValueError, TypeError, AttributeError):
        return frozenset()  # a roster this reader cannot parse grants no exemption


def _scaler_verdict(job: dict, repo, inputs: "Inputs") -> tuple[bool, str] | None:
    """(the scaler will serve it, what it says) for a waiting job no registered runner can take; None
    when its labels are not a scaler pool's.

    The roster names label sets that no machine carries until a job asks: the AWS overflow scaler
    launches a VM for each such job. The scaler's own status says what it is doing about this one,
    including a limit that holds it; the overflow page shows the same hold. A job the scaler will not
    serve (it is stopped, it has no such pool, the job is another repository's) is as stuck as any
    job no runner can take, and is reported as one.
    """
    if frozenset(job.get("runs_on") or ()) not in scaler_label_sets(inputs.roster):
        return None
    status = inputs.overflow or {}
    document = status.get("document")
    if document is None or status.get("state") != "ok":
        return False, status.get("reason") or "the scaler's state is not known"
    try:
        hint = overflow_view.job_hint({"runs_on": job.get("runs_on"), "repo": repo, "job_id": job["id"]},
                                      document, overflow_view.live(status), inputs.now)
    except (KeyError, TypeError, ValueError):
        return False, "the scaler's status cannot be read"
    if hint.get("cloud") is not True:
        return False, hint["text"]
    return True, f"only a VM the AWS overflow scaler launches takes it; {hint['text']}"


def pool_name(labels) -> str:
    rest = set(labels) - QUIET_LABELS
    if "macOS" in rest:
        rest -= {"macOS", "ARM64"}
    rest = sorted(rest)
    return " · ".join(rest) if rest else "lab"


def iso_seconds(value: str | None) -> int | None:
    """Forgejo timestamps; the zero time it uses for 'not yet' becomes None."""
    if not value or value.startswith("0001") or value.startswith("1970"):
        return None
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


@dataclass
class Inputs:
    now: int
    runners: list[dict]
    queue: list[dict]
    runs: dict[int, dict]  # run id -> run record (with its `repo`; run ids are forge-wide)
    run_jobs: dict[int, list[dict]]  # run id -> its jobs
    workflows: list[Workflow] | dict[str, list[Workflow]]  # one repository's, or {repo: its workflows}
    roster: dict | None
    hosts: dict[str, dict] = field(default_factory=dict)  # forge host token -> {"alias": ...}
    placements: dict[int, dict] = field(default_factory=dict)  # task id -> {"runner", "started", "stopped"}
    tasks: dict[int, dict] = field(default_factory=dict)  # task id -> {"stopped", "status", ...}
    agents: dict[str, dict] = field(default_factory=dict)  # agent id -> latest report
    # Host agent id -> the host name it last reported under, for every agent heard from, fresh or
    # not: a host keeps its name while its agent is silent.
    agent_hosts: dict[str, str] = field(default_factory=dict)
    # Alias -> the host names an earlier collector process knew, for hosts this one does not know fully
    # yet: a host's name depends on the runners registered on the forge and on its agent's report.
    known_host_names: dict[str, list[str]] = field(default_factory=dict)
    first_seen: dict[int, int] = field(default_factory=dict)  # job id -> first poll it was waiting or blocked
    waiting_since: dict[int, int] = field(default_factory=dict)  # job id -> first poll it was ready (waiting)
    idle_since: dict[str, int] = field(default_factory=dict)  # runner -> first poll it was idle
    offline_since: dict[str, int] = field(default_factory=dict)  # runner -> first poll the collector saw it offline
    durations: dict = field(default_factory=dict)  # (repo, job name) or job name -> {"p50", "p95", "n"}
    pool_stats: dict[str, dict] = field(default_factory=dict)  # pool -> 24 h stats
    forge: dict = field(default_factory=dict)
    pulls: list[dict] = field(default_factory=list)  # open PRs, each with its head runs, their jobs, statuses
    protections: dict = field(default_factory=dict)  # repo -> branch protection rules, or None if unreadable
    # The operator's declared Raft cluster members, as real host names (collector config
    # `raft_members`). The roster's voter_hosts must name exactly these hosts' aliases.
    raft_members: list[str] | None = None
    # Active claims and change intents (cifleet/claims.py `active_claims`); None when the ledger
    # could not be read, so no activity is attributed to a claim and coverage says so.
    claims: list[dict] | None = None
    # The ledger's recently ended holds (cifleet/claims.py `ended_holds`), newest first; None when unread.
    ended_claims: list[dict] | None = None
    activity_seen: dict[str, int] = field(default_factory=dict)  # unattributed activity key -> first sighting
    # Brokered access (cifleet/access.py): {"fleet": mode, "hosts": {host: override}} and active grant -> claim.
    access_modes: dict | None = None
    access_grants: dict[str, str] | None = None
    # Fresh scheduler observations by (repo, repo_id, run_id, job_id, attempt).
    on_demand: dict[tuple[str, int, int, int, int], str] = field(default_factory=dict)
    stale_scheduler_attempts: dict[tuple[str, int, int, int, int], tuple[int, int]] = field(default_factory=dict)
    scheduler_scans: dict[
        tuple[str, int, str, str, str], tuple[tuple[int, int], set[tuple[str, int, int, int, int]]]
    ] = field(default_factory=dict)
    scheduler_coverage: dict[tuple[str, int, str, str, str], int] = field(default_factory=dict)
    running_observations: dict[int, tuple[int, int]] = field(default_factory=dict)  # task id -> first and last running polls
    scheduler_pending_window: tuple[int, int] | None = None  # complete queue receipt and projection time
    # The AWS overflow scaler's status as overflow_view.read_status returns it; None when it was not read.
    overflow: dict | None = None
    # Each watched repository's job catalog (cifleet/catalog.py `Catalog.view`); None when it was not read.
    catalogs: dict[str, dict] | None = None
    # The label classes the controller's fresh snapshot serves (repo, label, max); None when unknown.
    label_classes: list[dict] | None = None


def workflow_map(workflows) -> dict[str | None, list[Workflow]]:
    """{repo: workflows}; a bare list is one repository's, filed under None."""
    if isinstance(workflows, dict):
        return workflows
    return {None: list(workflows or [])}


def short_repo(repo: str | None) -> str:
    return (repo or "").rsplit("/", 1)[-1]


def p50_of(durations: dict, repo: str | None, name: str | None):
    stats = durations.get((repo, name)) or durations.get(name) or {}
    return stats.get("p50")


def host_of(name: str) -> str:
    match = NAME.match(name)
    return match.group("host") if match else name


def report_host(report: dict, by_uuid: dict[str, str]) -> str | None:
    """The host a host agent's runners say it is, once their forge names are known.

    A Mac's agent knows its runners only by uuid and a fallback name
    (`gha-mba-apple-01` for the forge's `gha-maca-apple-01`), so the host it
    derives can differ from the one the forge names imply.
    """
    runners = report.get("runners") if isinstance(report.get("runners"), list) else []
    counts: dict[str, list[int]] = {}
    for runner in runners:
        if not isinstance(runner, dict):
            continue
        uuid = runner.get("uuid") if isinstance(runner.get("uuid"), str) else None
        name = by_uuid.get(uuid, runner.get("name")) if uuid else runner.get("name")
        match = NAME.match(name) if isinstance(name, str) else None
        if match:
            # A Mac can carry runners registered under two names (the M3's
            # standby `gha-macb-…` and its Lima VM `gha-mbp-…`): the machine's
            # own runners outrank a VM's, then the more numerous prefix wins.
            entry = counts.setdefault(match.group("host"), [0, 0])
            entry[0 if runner.get("kind") != "lima" else 1] += 1
    if not counts:
        return None
    ranked = sorted(counts.items(), key=lambda item: (-item[1][0], -item[1][1], item[0]))
    return ranked[0][0]


def neutral_name(name: str, hosts: dict[str, dict]) -> str:
    match = NAME.match(name)
    if not match:
        return name
    alias = hosts.get(match.group("host"), {}).get("alias", match.group("host"))
    return f"gha-{alias}-{match.group('role')}"


def host_alias(name: str, hosts: dict[str, dict]) -> str:
    return hosts.get(name, {}).get("alias", name)


def host_name(alias: str, names: list[str]) -> str:
    """What a host with these (sorted) host names is called."""
    return alias if alias in names else names[0]


def _host_reports(inputs: Inputs) -> dict[str, list[tuple[str, dict]]]:
    """Host reports by physical alias, freshest first; guest metrics stay out."""
    reports: dict[str, list[tuple[str, dict]]] = {}
    for agent, report in inputs.agents.items():
        if report.get("role", "host") != "host":
            continue
        name = report.get("host") or agent
        if not isinstance(name, str):
            continue
        reports.setdefault(host_alias(name, inputs.hosts), []).append((agent, report))
    for group in reports.values():
        group.sort(key=lambda item: (int(item[1].get("received", item[1].get("ts", inputs.now))),
                                     item[0]), reverse=True)
    return reports


def hygiene_status(hygiene: dict, now: int) -> dict:
    """Normalize current ISO8601 receipts and legacy Unix-second receipts."""
    out = dict(hygiene)
    receipt = out.get("janitor")
    state = out.get("janitor_error")
    if not state and receipt is None:
        state = "missing receipt"
    if not state:
        value = receipt.get("finished") if isinstance(receipt, dict) else None
        try:
            if isinstance(value, bool) or value is None or value == "":
                raise ValueError("missing timestamp")
            if isinstance(value, (int, float)):
                finished = float(value)
            else:
                stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    raise ValueError("timestamp requires timezone")
                finished = stamp.timestamp()
            if not math.isfinite(finished) or finished <= 0:
                raise ValueError("invalid epoch")
            age = now - finished
            out["janitor_finished"] = finished
            out["janitor_age"] = max(0, age)
            state = "future receipt" if age < -300 else "stale receipt" if age > JANITOR_STALE_SECONDS else "current"
            if state == "current":
                counts = [receipt.get(key, 0) for key in ("failures", "short_after")]
                if any(isinstance(count, bool) or not isinstance(count, (int, float))
                       or not math.isfinite(count) or count < 0 or int(count) != count for count in counts):
                    raise ValueError("invalid result counters")
                outcome = receipt.get("state")
                if counts[0] > 0 or receipt.get("error") or outcome == "error":
                    state = "janitor failed"
                elif outcome in ("waiting_for_idle", "waiting_for_exit"):
                    state = outcome.replace("_", " ")
                elif outcome == "below_reserve_small_cache":
                    state = "below reserve (cache too small)"
                elif counts[1] > 0:
                    state = "below reserve after cleanup"
                elif outcome not in (None, "", "healthy", "reset"):
                    state = "unknown janitor state"
        except (ValueError, TypeError, AttributeError, OverflowError, OSError):
            state = "invalid receipt"
    out["janitor_status"] = state
    return out


OWNER_KEYS = ("controls", "paused", "draining", "paused_by", "paused_reason", "paused_at", "paused_hold",
              "offline_reason", "kind", "launchd_intake_closed", "launchd_graceful_stop", "intake_closed",
              "standby_ready", "shutdown",
              "restart_pending", "reconfiguring", "disk_reserve", "tier_hold", "waiting_turn")


def _agent_runners(agents: dict[str, dict], by_uuid: dict[str, str] | None = None, *, identity_keys=False) -> dict:
    """One entry per runner, merged across agents.

    An Incus runner is reported twice: by its host's agent (VM state, pause,
    controls) and by the agent inside the guest (usage, hygiene). Control and
    pause facts come only from the host report, so the answer never depends on
    which agent reported last; usage comes from whichever has it. Guest hygiene
    takes precedence because its janitor receipt belongs to the runner's guest.
    A runner the agent knows by uuid (macOS runners have no name on disk) takes
    the forge's name for that uuid.
    """
    by_uuid = by_uuid or {}
    uuids_by_name = {}
    for uuid, name in by_uuid.items():
        uuids_by_name.setdefault(name, []).append(uuid)
    # An Incus runner's uuid is read inside its guest, which a job can rewrite: a uuid two host reports claim
    # names neither, and each falls back to its own name rather than taking another runner's facts.
    claimed: dict = {}
    for report in agents.values():
        if report.get("role", "host") == "host":
            for runner in report.get("runners", []):
                if isinstance(runner, dict) and runner.get("uuid"):
                    claimed[runner["uuid"]] = claimed.get(runner["uuid"], 0) + 1
    found: dict[str, dict] = {}
    for report in sorted(agents.values(), key=lambda r: r.get("role", "host") == "host"):
        host_role = report.get("role", "host") == "host"
        for runner in report.get("runners", []):
            if not isinstance(runner, dict) or not runner.get("name"):
                continue
            if host_role and runner.get("kind") == "incus" and claimed.get(runner.get("uuid"), 0) > 1:
                runner = {key: value for key, value in runner.items() if key != "uuid"}
            name = by_uuid.get(runner.get("uuid"), runner["name"])
            key = name
            if identity_keys:
                uuid = runner.get('uuid')
                if uuid is not None:
                    if uuid not in by_uuid: continue
                    key = ('uuid', uuid)
                else:
                    matches = uuids_by_name.get(name, [])
                    key = ('uuid', matches[0]) if len(matches) == 1 else ('name', name)
            entry = found.setdefault(key, {"controls": [], "agents": []})
            for key, value in runner.items():
                if key == "hygiene" and host_role and entry.get("hygiene"):
                    continue
                if key in OWNER_KEYS:
                    if host_role:
                        entry[key] = value
                elif value not in (None, "", {}, []) or key not in entry:
                    entry[key] = value
            entry["name"] = name
            entry["agents"].append(report.get("agent"))
            if host_role:
                entry["agent"] = report.get("agent")
                entry.setdefault("host_agents", []).append(report.get("agent"))
    return found


def expected_standby(agent: dict, now: int) -> bool:
    proof = agent.get("standby_ready")
    owners = agent.get("host_agents", [])
    if (agent.get("kind") != "standby" or agent.get("paused") or not isinstance(proof, dict)
            or len(owners) != 1 or not isinstance(owners[0], str) or not owners[0]):
        return False
    checked, pid = proof.get("checked"), proof.get("controller_pid")
    return (type(checked) is int and 0 <= now - checked <= 60 and type(pid) is int and pid > 0
            and all(proof.get(key) is True for key in ("controller_running", "primary_healthy", "daemon_absent")))


def _agent_tasks(agents: dict[str, dict]) -> dict[int, dict]:
    found: dict[int, dict] = {}
    for report in agents.values():
        for task in report.get("tasks", []):
            found[int(task["task_id"])] = task
    return found


def _deferred_starts(agents: dict[str, dict]) -> dict[str, dict]:
    """VM -> why the host's watchdog last declined to start it, and when that run finished.

    The watchdog's state file lists each deferral as ``"<vm>: <reason>"`` (plurx
    deploy/runner-recovery); the agent reports its ``last_run`` whole. A run that deferred nothing
    clears it, so this is the current refusal, not a history."""
    found = {}
    for report in agents.values():
        last = report.get("watchdog")
        if report.get("role", "host") != "host" or not isinstance(last, dict):
            continue
        at = last.get("finished")
        for entry in last.get("deferred") or ():
            if isinstance(entry, str) and ":" in entry:
                vm, reason = entry.split(":", 1)
                found[vm.strip()] = {"at": int(at) if isinstance(at, (int, float)) else None, "reason": reason.strip()[:200]}
    return found


def _classified(inputs: Inputs):
    hosts_cfg = inputs.hosts
    roster = inputs.roster or {"runners": [], "voter_hosts": []}
    voters = set(roster.get("voter_hosts", []))
    names_by_uuid = {}
    for runner in inputs.runners:
        names_by_uuid.setdefault(runner["uuid"], []).append(runner["name"])
    by_uuid = {uuid: names[0] for uuid, names in names_by_uuid.items() if len(names) == 1}
    # Task placements can outlive a runner rename in the collector cache. A
    # present UUID is authoritative, including when its old name is reused by
    # another runner. Unknown/ambiguous UUIDs must not fall back to that name.
    placements = {}
    for task_id, placement in inputs.placements.items():
        if placement.get('runner_uuid') is not None:
            uuid = placement['runner_uuid']
            placements[task_id] = dict(placement, runner=by_uuid.get(uuid) if isinstance(uuid, str) else None)
        else:
            placements[task_id] = placement
    name_counts = {}
    for runner in inputs.runners:
        name_counts[runner['name']] = name_counts.get(runner['name'], 0) + 1
    agent_runners = _agent_runners(inputs.agents, by_uuid, identity_keys=True)
    deferred_starts = _deferred_starts(inputs.agents)
    agent_tasks = _agent_tasks(inputs.agents)

    # -- runners --------------------------------------------------------------
    running_on: dict[str, list[dict]] = {}
    jobs_by_task: dict[int, dict] = {}
    for run_id, jobs in inputs.run_jobs.items():
        for job in jobs:
            if job.get("task_id"):
                jobs_by_task[job["task_id"]] = dict(job, run_id=run_id)
    for job in inputs.queue:
        if job["status"] == "running" and job.get("task_id"):
            placement = placements.get(job["task_id"])
            if placement and placement.get("runner"):
                uuid = placement.get('runner_uuid')
                if uuid is not None:
                    key = ('uuid', uuid)
                elif name_counts.get(placement['runner']) == 1:
                    key = ('name', placement['runner'])
                else:
                    continue
                running_on.setdefault(key, []).append(job)

    runners = []
    for live in sorted(inputs.runners, key=lambda r: r["name"]):
        labels = [label if isinstance(label, str) else label["name"] for label in live["labels"]]
        host = host_of(live["name"])
        alias = hosts_cfg.get(host, {}).get("alias", host)
        agent = agent_runners.get(('uuid', live['uuid']),
            agent_runners.get(('name', live['name']), {}) if name_counts[live['name']] == 1 else {})
        capacity = int(agent.get("capacity") or 1)
        busy = running_on.get(('uuid', live['uuid']), [])
        if name_counts[live['name']] == 1:
            busy = busy + running_on.get(('name', live['name']), [])
        paused = bool(agent.get("paused"))
        status = live["status"]
        controls = agent.get("controls", [])
        if len(agent.get("host_agents", [])) > 1:
            paused = False
            controls = []
        if agent.get("kind") == "launchd":
            paused = paused and agent.get("launchd_intake_closed") is True
            # A drain only from an agent that says launchd lets the runner finish its job (its plist's
            # ExitTimeOut): an older agent's drain of a launchd runner could cut one.
            controls = [action for action in controls
                        if action != "drain" or agent.get("launchd_graceful_stop") is True]
        planned_standby = status == "offline" and expected_standby(agent, inputs.now)
        runners.append({
            "id": live["id"],
            "name": live["name"],
            "scope": live.get("scope", "org"),
            "scope_repo": live.get("scope_repo"),
            "neutral": neutral_name(live["name"], hosts_cfg),
            "cloud": live["name"].startswith(CLOUD_PREFIX),
            "uuid": live.get("uuid"),
            "host": host,
            "alias": alias,
            "voter": alias in voters,
            "labels": labels,
            "labels_state": live.get("labels_state", "declared"),
            "status": status,
            "online": status != "offline",
            "expected_offline": planned_standby,
            "paused": paused,
            # The owner's pause marker still reads draining: the runner has not been confirmed stopped.
            "draining": paused and bool(agent.get("draining")),
            # A draining runner that was told to stop: it finishes its job and accepts no other.
            "intake_closed": paused and agent.get("intake_closed") is True,
            # Who the owner's marker names. The collector adds what its journal and its own observation
            # know of the pause (Collector._pause_facts): why, when, which action, when it saw the stop.
            # A marker written on the host itself (the agent's disk or tier hold) carries its own reason and
            # time, and `hold` names which of the agent's own holds it is.
            "pause": {"by": agent.get("paused_by") or None,
                      "reason": agent["paused_reason"] if isinstance(agent.get("paused_reason"), str) else None,
                      "at": agent["paused_at"] if type(agent.get("paused_at")) is int else None,
                      "hold": agent["paused_hold"] if isinstance(agent.get("paused_hold"), str) else None}
            if paused else None,
            # How the runner is run, and the VM it is when it is one: what a person looks for on the host.
            "kind": agent.get("kind") if isinstance(agent.get("kind"), str) else None,
            "vm": agent.get("vm") if isinstance(agent.get("vm"), str) else None,
            # The watchdog's last refusal to start this runner's stopped VM: {at, reason}, or None.
            "start_deferred": deferred_starts.get(agent.get("vm")) if status == "offline" else None,
            "version": live.get("version", ""),
            "capacity": capacity,
            "busy": len(busy) if busy else (1 if status == "active" else 0),
            "tasks": [job["task_id"] for job in busy],
            "idle_since": inputs.idle_since.get(live["name"]),
            "offline_reason": ("standby parked: primary verified healthy" if planned_standby else
                               f"paused by {agent.get('paused_by') or 'an operator'}" if paused else
                               agent.get("offline_reason") or ("" if status != "offline" else "not reporting to the forge")),
            "agent": agent.get("agent"),
            "controls": controls,
            "hygiene": hygiene_status(agent.get("hygiene", {}), inputs.now),
            "execution": agent.get("execution") if isinstance(agent.get("execution"), dict) else None,
            "usage": agent.get("usage"),
            # A VM runner's configured size (Lima), the bound claims admission charges it.
            "vm_bound": agent.get("vm_bound") if isinstance(agent.get("vm_bound"), dict) else None,
            "shutdown": agent.get("shutdown"),
            "restart_pending": agent.get("restart_pending"),
            "reconfiguring": bool(agent.get("reconfiguring")),
            # The host agent's reading of the runner's work filesystem against its job disk reserve.
            "disk_reserve": agent.get("disk_reserve") if isinstance(agent.get("disk_reserve"), dict) else None,
            # What the host agent does about the runner's tier (cifleet/runner_tiers.py), when the collector has any.
            "tier_hold": agent.get("tier_hold") if isinstance(agent.get("tier_hold"), dict) else None,
            # Since when it has been waiting for the host's VMs to finish (docs/OPERATIONS.md, "Take turns
            # with a static runner"). Left out once that has taken longer than TURN_SECONDS: then it is offline
            # like any other, and someone should look.
            **({"waiting_turn": agent["waiting_turn"]} if status == "offline" and not paused
               and type(agent.get("waiting_turn")) is int
               # The agent's clock may run a little ahead of this one.
               and -60 <= inputs.now - agent["waiting_turn"] <= runner_tiers.TURN_SECONDS else {}),
        })
    runner_by_name = {runner["name"]: runner for runner in runners if name_counts[runner['name']] == 1}
    runner_by_uuid = {runner['uuid']: runner for runner in runners if runner['uuid'] in by_uuid}

    definition = Needs(inputs.workflows)
    selection_cache = {}  # One build only: runner state and repository scope are fixed.

    newest_run: dict[tuple, int] = {}
    for run in inputs.runs.values():
        if run.get("trigger_event") == "workflow_dispatch":
            continue  # A manually dispatched run can carry independent inputs.
        key = (run.get("repo"), run.get("workflow_id"), run.get("prettyref"))
        newest_run[key] = max(newest_run.get(key, 0), run["id"])

    def p50(job: dict):
        return p50_of(inputs.durations, job.get("repo"), job.get("name"))

    # -- jobs -------------------------------------------------------------------
    waiting, running, blocked = [], [], []
    seen_jobs = set()
    candidates = list(inputs.queue)
    for run_id, jobs in inputs.run_jobs.items():
        for job in jobs:
            if job["status"] == "blocked":
                candidates.append(dict(job, run_id=run_id))
    for job in candidates:
        if job["id"] in seen_jobs:
            continue
        seen_jobs.add(job["id"])
        run = inputs.runs.get(job["run_id"], {})
        base = {
            "repo": job.get("repo") or run.get("repo"),
            "job_id": job["id"],
            "repo_id": job.get("repo_id") or (run.get("repository") or {}).get("id"),
            "attempt": job.get("attempt"),
            "task_id": job.get("task_id") or None,
            "name": job["name"],
            "runs_on": job.get("runs_on") or [],
            "pool": pool_name(job.get("runs_on") or []),
            "run_id": job["run_id"],
            "run_index": run.get("index_in_repo"),
            "run_status": run.get("status"),
            "workflow": run.get("workflow_id"),
            "pr": run.get("prettyref"),
            "title": run.get("title"),
            "needs": [definition.label(run, key, job["name"]) for key in job.get("needs") or []],
        }
        if job["status"] == "running":
            placement = placements.get(job.get("task_id") or 0, {})
            started = placement.get("started")
            observed = inputs.running_observations.get(job.get("task_id"))
            elapsed = None
            if started is not None:
                elapsed = max(0, inputs.now - started)
            elif observed:
                first, last = observed
                elapsed = max(0, last - first)
            task = jobs_by_task.get(job.get("task_id") or 0)
            uuid = placement.get('runner_uuid')
            assigned = ((runner_by_uuid.get(uuid, {}) if isinstance(uuid, str) else {}) if uuid is not None
                        else runner_by_name.get(placement.get('runner'), {}))
            usage = agent_tasks.get(job.get("task_id") or 0) or (assigned or {}).get("usage")
            running.append(dict(base,
                                runner=placement.get("runner"),
                                host=host_of(placement.get("runner") or ""),
                                started=started,
                                elapsed=elapsed,
                                elapsed_exact=started is not None,
                                p50=p50(dict(job, repo=base["repo"])),
                                usage=usage,
                                attributed=bool(task),
                                **({'runner_uuid':placement['runner_uuid']} if placement.get('runner_uuid') else {})))
            continue
        ready, exact = _ready_at(job, run, inputs, definition)
        wait_from, wait_exact = _ready_at(job, run, inputs, definition, live=True)
        observed = inputs.waiting_since.get(job["id"]) if job["status"] == "waiting" and not wait_exact else None
        if observed is not None:
            wait_from = observed
        verdict = classify(job, run, inputs, runners, definition, newest_run, wait_from, p50, selection_cache,
                           exact=wait_exact)
        entry = dict(base, ready=ready, ready_exact=exact, waiting_observed=observed,
                     wait_from=wait_from, wait_exact=wait_exact,
                     waited=max(0, inputs.now - wait_from) if wait_from is not None else None, **verdict)
        (blocked if verdict["class"] in ("blocked", "held") else waiting).append(entry)

    waiting.sort(key=lambda job: -(job["waited"] or 0))
    blocked.sort(key=lambda job: job["run_id"])
    running.sort(key=lambda job: job.get("started") or 0)

    pools = _pools(inputs, runners, waiting)
    _pool_capacity(pools, runners, _holds(inputs, runners))
    return runners, waiting, running, blocked, pools, definition, p50, roster, voters


def observation_inputs(inputs: Inputs) -> dict:
    """Derive current runner/job/pool facts without discarded console decoration."""
    runners, waiting, running, blocked, pools, *_ = _classified(inputs)
    return {"runners": runners, "jobs": {"running": running, "waiting": waiting, "blocked": blocked}, "pools": pools}


def activity_of(inputs: Inputs, classified: dict) -> dict:
    """The activity view (cifleet/activity_match.py) for facts observation_inputs already derived."""
    jobs = classified["jobs"]
    return _activity(inputs, classified["runners"], jobs["running"], jobs["waiting"], classified["pools"])


def _activity(inputs: Inputs, runners, running, waiting, pools) -> dict:
    """Host activity held against the claims and the placements (cifleet/activity_match.py)."""
    return activity_match.match(
        {alias: reports[0][1] for alias, reports in _host_reports(inputs).items()}, inputs.claims,
        runners=runners, running=running, waiting=waiting, pools=pools, now=inputs.now,
        previous=inputs.activity_seen, alias=lambda name: host_alias(name, inputs.hosts),
        cloud=frozenset(runner["alias"] for runner in runners if runner.get("cloud")),
        access_mode=_access_mode(inputs), grants=inputs.access_grants,
        # A runner names a host by its gha-<host>-<role> name, or by an entry the hosts config gives it.
        hosted=lambda runner: bool(NAME.match(runner["name"])) or runner["host"] in inputs.hosts,
        excluded=activity_match.excluded_hosts(inputs.hosts, lambda name: host_alias(name, inputs.hosts)))


def _access_mode(inputs: Inputs):
    """A host alias -> its brokered-access mode (the ledger keys hosts by collector name)."""
    modes = inputs.access_modes or {"fleet": "off", "hosts": {}}
    by_alias = {host_alias(name, inputs.hosts): value for name, value in (modes.get("hosts") or {}).items()}
    fleet = modes.get("fleet") or "off"
    return lambda host: fleet if by_alias.get(host, "follow") == "follow" else by_alias[host]


def build(inputs: Inputs) -> dict:
    runners, waiting, running, blocked, pools, definition, p50, roster, voters = _classified(inputs)
    activity = _activity(inputs, runners, running, waiting, pools)
    hosts = _hosts(inputs, runners, voters)
    holds = _holds(inputs, runners)
    drift = _drift(inputs, runners, roster, pools, waiting, activity, holds=holds, hosts=hosts)
    alerts = _alerts(waiting, pools, inputs.now)
    for finding in drift + alerts:  # the why-waiting class each explains (cifleet/why_class.py), or None
        finding["why_class"] = why_class.finding(finding["kind"])
    pulls = prs.build(inputs.pulls, inputs.protections, now=inputs.now, needs=definition, tasks=inputs.tasks,
                      p50=p50, classes={job["job_id"]: job for job in waiting + blocked},
                      running={job["job_id"]: job for job in running},
                      live_jobs=inputs.run_jobs, live_runs=inputs.runs)
    counts = {
        "registered": len(runners),
        "online": sum(runner["online"] for runner in runners),
        "offline": sum(not runner["online"] for runner in runners),
        "busy": sum(1 for runner in runners if runner["busy"]),
        "running": len(running),
        "waiting": len(waiting),
        "blocked": len(blocked),
        "unsatisfiable": sum(job["class"] == "unsatisfiable" for job in waiting),
        "drift": len(drift),
        "stale": sum(1 for finding in drift if finding["kind"] == "stale"
                     for _ in finding.get("runners", [])),
        "agents": len(inputs.agents),
        "prs": len(pulls),
        "prs_attention": sum(pr["group"] == "attention" for pr in pulls),
        "unclaimed_activity": len(activity["unattributed"]),
    }
    by_class = {name: sum(job["class"] == name for job in waiting + blocked) for name in CLASS_ORDER}
    return {
        "generated": inputs.now,
        "forge": inputs.forge,
        "counts": counts,
        "classes": by_class,
        "oldest_wait": max((job["waited"] or 0 for job in waiting), default=0),
        "alerts": alerts,
        "hosts": hosts,
        "runners": runners,
        "jobs": {"running": running, "waiting": waiting, "blocked": blocked},
        "pools": pools,
        "drift": drift,
        "activity": activity,
        "prs": pulls,
    }


NAMESPACE = "__namespace."
FINISHED = ("success", "failure", "cancelled", "skipped")


class Needs:
    """Resolves a job's `needs` keys to the run's actual jobs.

    `needs` names workflow job keys; the forge's job records carry only display
    names, which for a matrix job are expanded (`package and smoke (amd64)`) and
    for a reusable workflow's jobs are the called workflow's names. Resolution
    goes through the parsed workflows.

    A reusable call's needs come in two spellings. The older one is
    `caller.inner`. Forgejo's expanded calls instead run the called jobs inside
    the caller's run and namespace them: a called job names its siblings bare
    (`select`) and the jobs outside the call as `__namespace.<outer>.<key>`, and
    the caller job waits on its called jobs as `__namespace.<instance>.<key>`.
    `<outer>` is empty for the run's own workflow; `<instance>` is an opaque
    hash, so the job carrying it (the caller) names which call it is.
    """

    def __init__(self, workflows):
        # (repo, file) -> {job key: job}: two repositories can each have a ci.yml.
        self.by_file = {(repo, wf.file.rsplit("/", 1)[-1]): {job.key: job for job in wf.jobs}
                        for repo, flows in workflow_map(workflows).items() for wf in flows}
        # WorkflowJob is immutable; this cache dies with this workflow snapshot.
        self.name_patterns = {job: job.name_pattern() for jobs in self.by_file.values() for job in jobs.values()}
        literal_names = {scope: {job.name for job in jobs.values() if "${{" not in job.name}
                         for scope, jobs in self.by_file.items()}
        self.job_matchers = {(scope[0], job): (self.name_patterns[job], job.name, literal_names[scope])
                             for scope, jobs in self.by_file.items() for job in jobs.values()}
        self.definitions_by_file = {scope: tuple(job for job in jobs.values() if not job.uses)
                                    for scope, jobs in self.by_file.items()}
        self.concurrency = {(repo, wf.file.rsplit("/", 1)[-1]): wf.concurrency
                            for repo, flows in workflow_map(workflows).items() for wf in flows}
        self.definitions = {}
        self.homes = {}

    def ref_keyed_concurrency(self, run: dict) -> bool:
        """Whether the run's workflow queues runs by ref alone: its concurrency group's
        only expressions are `github.ref` and `github.workflow`, as plurx's `ci-${{ github.ref }}`."""
        repo, workflow = self._scope(run)
        group = self.concurrency.get((repo, workflow))
        if not group or "github.ref" not in group:
            return False
        rest = re.sub(r"\$\{\{\s*github\.(?:ref|workflow)\s*\}\}", "", group)
        return "${{" not in rest

    def _scope(self, run: dict) -> tuple[str | None, str]:
        """(the repository key the run's workflows are filed under, the run's workflow file).

        Workflows given as one bare list are filed under None and serve any run.
        """
        workflow = (run or {}).get("workflow_id") or ""
        repo = (run or {}).get("repo")
        return (repo if (repo, workflow) in self.by_file else None), workflow

    def _origin(self, run: dict, name: str | None) -> tuple:
        """(the calling job, the called file) a job shown as `name` comes from: (caller, None) for a
        reusable call's caller, (None, file) for a called job, (None, None) for the run's own job.

        A name can fit more than one definition (`${{ matrix.x }}` fits anything): a literal
        name beats a templated one and the run's own workflow beats a called one.
        """
        if not name:
            return None, None
        repo, workflow = self._scope(run)
        key = (repo, workflow, name)
        if key not in self.homes:
            root = self.by_file.get((repo, workflow), {})
            candidates = [(job, None) for job in root.values() if self.name_patterns[job].match(name)]
            for file in sorted({job.uses for job in root.values() if job.uses}):
                candidates += [(job, file) for job in self.by_file.get((repo, file), {}).values()
                               if not job.uses and self.name_patterns[job].match(name)]
            exact = [candidate for candidate in candidates if candidate[0].name == name]
            untemplated = [candidate for candidate in candidates if "${{" not in candidate[0].name]
            job, file = (exact or untemplated or candidates or [(None, None)])[0]
            origin = (job, None) if job is not None and job.uses and file is None else (None, file)
            if len(self.homes) >= 4096:
                self.homes.clear()
            self.homes[key] = origin  # Never survives this workflow snapshot.
        return self.homes[key]

    def _caller(self, run: dict, name: str | None):
        """The run's workflow job that calls a reusable workflow and shows as `name`."""
        return self._origin(run, name)[0]

    def _home(self, run: dict, name: str | None) -> str | None:
        """The reusable workflow file a job shown as `name` was called from, if it is a called job."""
        return self._origin(run, name)[1]

    def _namespaced(self, run: dict, key: str, name: str | None) -> tuple[str | None, str | None, str]:
        """(the caller key or None for the run's workflow, the called file, the job key) of a namespaced need.

        Not namespaced: (None, None, key).
        """
        if not key.startswith(NAMESPACE):
            return None, None, key
        space, _, inner = key[len(NAMESPACE):].partition(".")
        if not space:
            return None, None, inner
        caller = self._caller(run, name)
        if caller is not None:
            return caller.key, caller.uses, inner
        repo, workflow = self._scope(run)
        callers = [job for job in self.by_file.get((repo, workflow), {}).values()
                   if job.uses and inner in self.by_file.get((repo, job.uses), {})]
        return (callers[0].key, callers[0].uses, inner) if len(callers) == 1 else ("", None, inner)

    def label(self, run: dict, key: str, name: str | None = None) -> str:
        """A need key as a person reads it: `scope`, `rust_units.select`."""
        if key.startswith(NAMESPACE):
            caller, _, inner = self._namespaced(run, key, name)
            return f"{caller}.{inner}" if caller else inner
        home = self._home(run, name)
        if home is None:
            return key
        repo, workflow = self._scope(run)
        owners = [job.key for job in self.by_file.get((repo, workflow), {}).values() if job.uses == home]
        return f"{owners[0]}.{key}" if len(owners) == 1 else key  # two calls of one file: the name cannot tell which

    def _targets(self, run: dict, key: str, name: str | None = None) -> list:
        repo, workflow = self._scope(run)
        jobs = self.by_file.get((repo, workflow), {})
        caller_key, called, inner = self._namespaced(run, key, name)
        if key.startswith(NAMESPACE):
            if caller_key is None:  # a job of the run's own workflow
                definition = jobs.get(inner)
                return [definition] if definition else []
            files = [called] if called else sorted({job.uses for job in jobs.values() if job.uses})
            targets = [self.by_file.get((repo, file), {}).get(inner) for file in files]
            return [job for job in targets if job]
        home = self._home(run, name)
        if home is not None:  # a called job's sibling, named bare
            sibling = self.by_file.get((repo, home), {}).get(key)
            return [sibling] if sibling else []
        caller, _, inner = key.partition(".")
        definition = jobs.get(caller)
        if definition is None:
            return []
        if definition.uses:
            called = self.by_file.get((repo, definition.uses), {})
            return [called[inner]] if inner else list(called.values())
        return [definition] if not inner else []

    @staticmethod
    def _matches(matcher, name: str) -> bool:
        pattern, literal, reserved = matcher
        # A matrix expansion cannot claim a literal sibling in its own workflow.
        return (name == literal or name not in reserved) and bool(pattern.match(name))

    def resolve(self, run: dict, siblings: list[dict], needs, name: str | None = None) -> tuple[dict[str, list[dict]], list[str]]:
        """({need key: its jobs in this run}, [keys that could not be resolved]) for the job shown as `name`."""
        found, unresolved = {}, []
        repo, _ = self._scope(run)
        for key in needs or []:
            matchers = [self.job_matchers[repo, target] for target in self._targets(run, key, name)]
            jobs = [job for job in siblings if any(self._matches(matcher, job["name"]) for matcher in matchers)]
            if jobs:
                found[key] = jobs
            else:
                unresolved.append(key)
        return found, unresolved

    def definition(self, run: dict, name: str):
        """The workflow job a run's job record came from, if it can be told."""
        repo, workflow = self._scope(run)
        key = (repo, workflow, name)
        if key in self.definitions:
            return self.definitions[key]
        file = self._home(run, name) or workflow
        found = next((job for job in self.definitions_by_file.get((repo, file), ())
                      if self._matches(self.job_matchers[repo, job], name)), None)
        if found is None:
            found = next((job for (owner, _), jobs in self.definitions_by_file.items() if owner == repo
                          for job in jobs if self._matches(self.job_matchers[repo, job], name)), None)
        if len(self.definitions) >= 4096:
            self.definitions.clear()
        self.definitions[key] = found  # Cache misses too; never survives this workflow snapshot.
        return found


def need_state(jobs: list[dict]) -> str:
    statuses = {job["status"] for job in jobs}
    if not statuses <= set(FINISHED):
        return "unfinished"
    if statuses & {"failure", "cancelled"}:
        return "failed"
    return "done"


def ready_time(job: dict, run: dict, siblings: list[dict], needs: Needs, tasks, fallback=None, *,
               live=False) -> tuple[int | None, bool]:
    """(when the job's needs had all finished, whether that is exact).

    Until the needs' tasks are recorded, the run's start is the earliest the
    job could have been ready, so a wait measured from it is an upper bound.
    """
    started = iso_seconds((run or {}).get("started"))
    if live and job.get("attempt") != 1:
        # A rerun can become ready long after its parent run started or its prerequisites ended.
        return started or fallback, False
    keys = job.get("needs") or []
    if not keys:
        return started or fallback, bool(started)
    found, unresolved = needs.resolve(run, siblings, keys, job.get("name"))
    stops = []
    if not unresolved:
        for jobs in found.values():
            for need in jobs:
                task = tasks.get(need.get("task_id") or 0) if need.get("task_id") else None
                if task and task.get("stopped") and (not live or (
                        task.get("stop_exact") == 1 and need["status"] in FINISHED)):
                    stops.append(task["stopped"])
                elif live or need["status"] != "skipped" or need.get("task_id"):
                    stops = None
                    break
            if stops is None:
                break
        if stops:
            return max(stops), True
    return started or fallback, False


def _ready_at(job: dict, run: dict, inputs: Inputs, needs: Needs, *, live=False) -> tuple[int | None, bool]:
    return ready_time(job, run, inputs.run_jobs.get(job["run_id"], []), needs, inputs.tasks,
                      inputs.first_seen.get(job["id"]), live=live)


def classify(job: dict, run: dict, inputs: Inputs, runners: list[dict], definition, newest_run, ready, p50,
             selection_cache=None, *, exact=None) -> dict:
    """One class per waiting job — the first rule that matches wins."""
    flags: list[str] = []
    notes: list[str] = []
    needs = job.get("needs") or []
    found, unresolved = definition.resolve(run, inputs.run_jobs.get(job["run_id"], []), needs, job["name"])
    label = lambda key: definition.label(run, key, job["name"])
    need_status = {key: need_state(jobs) for key, jobs in found.items()}
    failed = sorted(key for key, status in need_status.items() if status == "failed")
    own = definition.definition(run, job["name"])
    if failed and not (own and own.runs_after_failure):
        flags.append("dead_on_pickup")
        notes.append(f"needed job(s) {', '.join(map(label, failed))} did not succeed, so a runner would only skip this")
    newest = newest_run.get((run.get("repo"), run.get("workflow_id"), run.get("prettyref")))
    if run.get("trigger_event") != "workflow_dispatch" and newest and newest > job["run_id"]:
        newer = inputs.runs.get(newest, {})
        flags.append("superseded")
        notes.append(f"superseded by run #{newer.get('index_in_repo', newest)}")

    if job["status"] == "blocked":
        unfinished = [key for key, status in need_status.items() if status == "unfinished"]
        if unfinished:
            return _verdict("blocked", f"waiting for {', '.join(map(label, unfinished))}", flags, notes)
        if unresolved:
            return _verdict("blocked", f"needs {', '.join(map(label, unresolved))} could not be matched to this run's jobs; "
                                       "treating it as waiting for them", flags, notes, unresolved=unresolved)
        return _verdict("held", "its needs have finished; a concurrency group is holding it", flags, notes)

    requested = set(job.get("runs_on") or [])
    repo = job.get("repo") or run.get("repo")
    selection_key = (repo, frozenset(requested))
    selected = selection_cache.get(selection_key) if selection_cache is not None else None
    if selected is None:
        runners = [r for r in runners if r.get("scope") != "repo" or (repo and r.get("scope_repo") == repo)]
        eligible_runners = [runner for runner in runners if eligible(runner["labels"], requested)]
        if selection_cache is not None and len(selection_cache) < 4096:
            selection_cache[selection_key] = (runners, eligible_runners)
    else:
        runners, eligible_runners = selected
    loaded = {host for host, share in _foreign_share(inputs).items() if share > LOADED_HOST}
    if any(runner["alias"] in loaded for runner in eligible_runners if runner["online"]):
        flags.append("loaded_host")

    if not eligible_runners:
        identity = (repo, job.get("repo_id"), job["run_id"], job["id"], job.get("attempt"))
        if (job["status"] == "waiting" and repo
                and all(type(value) is int and value > 0 for value in identity[1:])):
            status = inputs.on_demand.get(identity)
            if status in ON_DEMAND_REASONS:
                return _verdict("on_demand", ON_DEMAND_REASONS[status], flags, notes, on_demand_status=status)
            if _stale_scheduler_eligible(job, run, inputs, identity):
                return _verdict("queued", "scheduler eligibility observed; current status unknown", flags, notes,
                                stale_scheduler_eligibility=True)
            if _awaiting_scheduler(job, run, inputs, repo):
                return _verdict("queued", "awaiting the scheduler’s first observation", flags, notes,
                                awaiting_scheduler=True)
        scaler = _scaler_verdict(job, repo, inputs) if job["status"] == "waiting" else None
        if scaler and scaler[0]:
            return _verdict("on_demand", scaler[1], flags, notes, on_demand_status="scaler")
        closest = sorted(
            ({"runner": runner["name"], "missing": sorted(requested - set(runner["labels"])),
              "has": len(requested & set(runner["labels"]))} for runner in runners),
            key=lambda item: (-item["has"], item["runner"]))
        closest = [item for item in closest if len(item["missing"]) <= max(1, len(closest[0]["missing"]) if closest else 1)][:3]
        absent = sorted(label for label in requested if not any(label in r["labels"] for r in runners))
        reason = f"no registered runner has all {len(requested)} labels"
        if absent:
            reason += f"; none carries {', '.join(absent)}"
        if scaler:
            reason += f". Only a VM the AWS overflow scaler launches takes it, and it will not: {scaler[1]}"
        return _verdict("unsatisfiable", reason, flags, notes, closest=closest, missing_labels=absent)

    usable = [runner for runner in eligible_runners if runner["online"] and not runner["paused"]]
    names = [runner["name"] for runner in eligible_runners]
    if not usable:
        reasons = [{"runner": runner["name"],
                    "reason": "paused" if runner["paused"] else runner["offline_reason"],
                    # Only while its wait is a known state (TURN_SECONDS), not for as long as the reason says so.
                    **({"turn": True} if runner.get("waiting_turn") else {})}
                   for runner in eligible_runners]
        return _verdict("offline_only", f"all {len(eligible_runners)} eligible runners are offline or paused",
                        flags, notes, eligible=names, offline=reasons)

    free = [runner for runner in usable if runner["busy"] < runner["capacity"]]
    if not free:
        etas = []
        for runner in usable:
            for task_id in runner["tasks"]:
                placement = inputs.placements.get(task_id, {})
                running_job = next((q for q in inputs.queue if q.get("task_id") == task_id), {})
                expected = p50(running_job)
                start = placement.get("started")
                etas.append({"runner": runner["name"], "job": running_job.get("name"),
                             "eta": (start + expected) if start and expected else None})
        soonest = min((item["eta"] for item in etas if item["eta"]), default=None)
        return _verdict("busy", f"all {len(usable)} usable eligible runners are busy", flags, notes,
                        eligible=names, busy=etas, eta=soonest)

    # Exact ready time when known; otherwise only the time the forge has shown
    # it as waiting (a run's start would make a just-ready job look stuck).
    if exact is None:
        ready, exact = _ready_at(job, run, inputs, definition, live=True)
    since = ready if exact and ready else inputs.waiting_since.get(job["id"], inputs.now)
    waited = inputs.now - since
    idle_long = [runner["name"] for runner in free
                 if runner.get("idle_since") and inputs.now - runner["idle_since"] >= NOT_PICKED_UP_POLLS * POLL_SECONDS]
    if idle_long and waited >= NOT_PICKED_UP_POLLS * POLL_SECONDS:
        ahead = _run_ahead(run, inputs, definition)
        if ahead is not None:
            # Idle runners skip it because the forge has not started its run: a
            # concurrency group queues the run behind an earlier unfinished run of
            # the same workflow and ref. That is policy, not a runner fault.
            return _verdict("held", f"its run is queued behind run #{ahead.get('index_in_repo', ahead['id'])} "
                                    "of the same workflow and ref (concurrency group)",
                            flags, notes, eligible=names, ahead_run=ahead["id"])
        return _verdict("not_picked_up", f"{len(idle_long)} eligible runner(s) idle for 60 s+ without taking it",
                        flags, notes, eligible=names, idle=idle_long)
    return _verdict("queued", "just queued; a free eligible runner should take it on its next poll",
                    flags, notes, eligible=names)


def _run_ahead(run, inputs, definition):
    """The earliest live run this run is queued behind, or None.

    Only when all of these hold: the workflow's concurrency group is keyed by the
    ref alone; this run has not started (no job of it running or finished); and
    the earlier run of the same workflow and ref still has a job in the live
    queue (the run cache can keep a finished run's last status).
    """
    if not run or run.get("status") != "waiting" or not run.get("prettyref"):
        return None
    if not definition.ref_keyed_concurrency(run):
        return None
    own = inputs.run_jobs.get(run["id"], [])
    if any(job.get("status") not in ("waiting", "blocked") for job in own):
        return None
    live = {job.get("run_id") for job in inputs.queue}
    key = (run.get("repo"), run.get("workflow_id"), run["prettyref"])
    ahead = [other for other in inputs.runs.values()
             if other.get("id", 0) < run["id"] and other["id"] in live
             and (other.get("repo"), other.get("workflow_id"), other.get("prettyref")) == key]
    return min(ahead, key=lambda other: other["id"], default=None)


def _stale_scheduler_eligible(job, run, inputs, identity):
    witnessed = inputs.stale_scheduler_attempts.get(identity)
    if witnessed is None or type(job.get("task_id")) is not int or job["task_id"] != 0:
        return False
    labels = job.get("runs_on")
    if not labels or len(labels) != 1 or not run or run.get("scheduler_dispatch_repo_id") != identity[1]:
        return False
    scope = (identity[0], identity[1], run.get("workflow_id"), job.get("name"), labels[0])
    scan = inputs.scheduler_scans.get(scope)
    if scan is None:
        return True
    scanned, preserved = scan
    return scanned <= witnessed or identity in preserved


def _awaiting_scheduler(job, run, inputs, repo):
    labels = job.get("runs_on")
    handle = job.get("handle")
    if (not inputs.scheduler_pending_window or not inputs.scheduler_coverage
            or job.get("attempt") != 1 or type(job.get("task_id")) is not int
            or job["task_id"] != 0 or not isinstance(handle, str) or not re.fullmatch(r"[!-~]{1,256}", handle)
            or not isinstance(labels, list) or len(labels) != 1 or not isinstance(labels[0], str)
            or not run or run.get("id") != job["run_id"] or run.get("repo") != repo
            or run.get("scheduler_dispatch_repo_id") != job["repo_id"]
            or not isinstance(run.get("workflow_id"), str) or not isinstance(job.get("name"), str)):
        return False
    scope = (repo, job["repo_id"], run.get("workflow_id"), job.get("name"), labels[0])
    queue_started_at = inputs.scheduler_coverage.get(scope)
    if queue_started_at is None:
        return False
    created = run.get("created")
    if isinstance(created, str):
        try:
            created = iso_seconds(created)
        except (ValueError, OverflowError, OSError):
            return False
    queue_received_at, projected_at = inputs.scheduler_pending_window
    return (type(created) is int and queue_started_at < created <= queue_received_at <= projected_at
            and projected_at - created < QUEUE_PENDING_SECONDS)


def _verdict(kind: str, reason: str, flags, notes, **extra) -> dict:
    return {"class": kind, "reason": reason, "flags": list(flags), "notes": list(notes), **extra}


def _foreign_share(inputs: Inputs) -> dict[str, float]:
    shares = {}
    for alias, reports in _host_reports(inputs).items():
        _, report = reports[0]
        metrics = report.get("host_metrics") or {}
        cores = metrics.get("cpu_cores") or 0
        used = metrics.get("cpu_used") or {}
        if cores:
            shares[alias] = (used.get("plurx", 0) + used.get("other", 0)) / cores
    return shares


def _scheduler_covers(job):
    return (job["class"] == "on_demand" or job.get("awaiting_scheduler")
            or job.get("stale_scheduler_eligibility"))


def _pools(inputs: Inputs, runners: list[dict], waiting: list[dict]) -> list[dict]:
    """Pools are the shared fleet's: one per label set any watched repository requests."""
    flows = workflow_map(inputs.workflows)
    requested: dict[frozenset, list[tuple]] = {}
    scheduler_labels = {frozenset(job["runs_on"]) for job in waiting
                        if _scheduler_covers(job)}
    for repo, workflows in flows.items():
        for labels, jobs in requested_pools(workflows).items():
            requested.setdefault(labels, []).extend((repo, job) for job in jobs)
        if scheduler_labels:
            # A scheduler selector can be a bare role label. Account for every
            # literal consumer of that label, including another job or repository.
            for workflow in workflows:
                for job in workflow.jobs:
                    for labels in set(map(frozenset, job.literal_label_sets)) & scheduler_labels:
                        if (repo, job) not in requested.setdefault(labels, []):
                            requested[labels].append((repo, job))
    waiting_by_labels = {}
    for job in waiting:  # a live job may ask for a set no current workflow does
        labels = frozenset(job["runs_on"])
        requested.setdefault(labels, [])
        waiting_by_labels.setdefault(labels, []).append(job)
    schedules = {(repo, wf.file.rsplit("/", 1)[-1]): wf.schedules
                 for repo, workflows in flows.items() for wf in workflows}
    several = sum(1 for workflows in flows.values() if workflows) > 1
    scaler_sets = scaler_label_sets(inputs.roster)

    def used_by(repo, job) -> str:
        where = job.workflow.rsplit("/", 1)[-1]
        return f"{job.name} ({short_repo(repo) + ': ' if several and repo else ''}{where})"

    now = datetime.fromtimestamp(inputs.now, timezone.utc)
    pools = []
    groups = []
    for labels, jobs in requested.items():
        matching = [runner for runner in runners if eligible(runner["labels"], labels)]
        queued = waiting_by_labels.get(labels, [])
        repos = {repo for repo, _ in jobs} | {job.get("repo") for job in queued}
        private = {runner.get("scope_repo") for runner in matching if runner.get("scope") == "repo"}
        if len(repos) > 1 and private & repos:
            # Identical labels can select different runners in different repositories.
            for repo in sorted(repos, key=lambda value: value or ""):
                groups.append((labels, [pair for pair in jobs if pair[0] == repo],
                               [job for job in queued if job.get("repo") == repo], {repo}, matching,
                               f"{pool_name(labels)} ({repo or 'unknown repository'})"))
        else:
            groups.append((labels, jobs, queued, repos, matching, pool_name(labels)))

    for labels, jobs, queued, repos, matching, name in groups:
        members = [runner for runner in matching if runner.get("scope") != "repo"
                   or (runner.get("scope_repo") and runner["scope_repo"] in repos)]
        covered = set()
        on_demand_repos = []
        awaiting_scheduler_repos = []
        if not members:
            for repo in sorted(repo for repo in repos if repo):
                repo_jobs = [job for job in queued if job["repo"] == repo]
                if not repo_jobs or not all(map(_scheduler_covers, repo_jobs)):
                    continue
                # A validated attempt can cover its own definition, not another consumer of the label.
                definitions = {pair for pair in jobs if pair[0] == repo}
                for job in repo_jobs:
                    matches = [pair for pair in definitions if pair[1].workflow.rsplit("/", 1)[-1] == job["workflow"]
                               and pair[1].name_pattern().match(job["name"])]
                    if len(matches) == 1:
                        covered.add(matches[0])
                if definitions <= covered:
                    if any(job["class"] != "on_demand" for job in repo_jobs):
                        awaiting_scheduler_repos.append(repo)
                    else:
                        on_demand_repos.append(repo)
        next_runs = []
        for repo, job in jobs:
            for expression in schedules.get((repo, job.workflow.rsplit("/", 1)[-1]), []):
                moment = next_cron(expression, now)
                if moment:
                    next_runs.append(int(moment.timestamp()))
        pools.append({
            "name": name,
            "labels": sorted(labels),
            "used_by": sorted({used_by(repo, job) for repo, job in jobs}),
            "repos": sorted(repo for repo in repos if repo),
            "runners": [runner["name"] for runner in members],
            "registered": len(members),
            "online": sum(runner["online"] for runner in members),
            "online_slots": sum(runner["capacity"] for runner in members if runner["online"]),
            "busy_slots": sum(min(runner["capacity"], runner["busy"]) for runner in members if runner["online"]),
            "busy": sum(1 for runner in members if runner["busy"]),
            "free": sum(max(0, runner["capacity"] - runner["busy"]) for runner in members
                        if runner["online"] and not runner["paused"]),
            "waiting": len(queued),
            "oldest_wait": max((job["waited"] or 0 for job in queued), default=0),
            "next_schedule": min(next_runs) if next_runs else None,
            "requested": bool(jobs),
            # A scaler pool has no runner until a job asks for one: that is its design, not a fault.
            "unsatisfiable": bool(set(jobs) - covered) and not members and labels not in scaler_sets,
            "scaler": labels in scaler_sets,
            "on_demand_repos": on_demand_repos,
            "awaiting_scheduler_repos": awaiting_scheduler_repos,
            "stats": inputs.pool_stats.get(name, {}),
        })
    pools.sort(key=lambda pool: (pool["online"] > 0, -pool["waiting"], pool["name"]))
    in_use = {label for labels in requested for label in labels}
    unused = sorted(label for label in {label for runner in runners for label in runner["labels"]} - in_use
                    if not DESCRIPTIVE.match(label))
    for label in unused:
        holders = [runner for runner in runners if label in runner["labels"]]
        pools.append({"name": label, "labels": [label], "used_by": [], "runners": [r["name"] for r in holders],
                      "registered": len(holders), "online": sum(r["online"] for r in holders),
                      "busy": sum(1 for r in holders if r["busy"]), "free": 0, "waiting": 0, "oldest_wait": 0,
                      "next_schedule": None, "requested": False, "unsatisfiable": False, "stats": {}})
    return pools


def _when(moment: int) -> str:
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _span(seconds: int) -> str:
    days, rest = divmod(max(0, int(seconds)), 86400)
    hours, rest = divmod(rest, 3600)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {rest // 60:02d}m" if hours else f"{rest // 60}m"


def _gib(value: int) -> str:
    return f"{value / 2 ** 30:.1f} GiB"


def hold_who(claim: dict) -> str:
    holder = claim.get("holder") or {}
    return "/".join(str(holder[key]) for key in ("login", "harness", "session") if holder.get(key)) or "an unknown holder"


def _hold_text(claim: dict) -> str:
    return f"{claim['kind']} {claim['id'][:8]} by {hold_who(claim)}"


def _host_resources(inputs: Inputs, alias: str, names=()) -> set[str]:
    """Every `host:<name>` a hold may use for the physical host `alias`: the alias, the forge tokens the
    hosts config gives it, and the names its agents report under (the ledger keys hosts by those)."""
    found = {alias, *names}
    found.update(token for token, entry in inputs.hosts.items() if entry.get("alias", token) == alias)
    found.update(name for name in inputs.agent_hosts.values() if host_alias(name, inputs.hosts) == alias)
    return {f"host:{name}" for name in found}


def hold_covers(hold: dict, runner: dict, host_resources: set[str]) -> bool:
    """Whether a claim or intent covers `runner`, whose host the ledger may name as `host_resources`.

    It does when it names `runner:<name>` (forge or neutral name), `host:<name>` of its host, `pool:<label>`
    for a label the runner carries, or any `forge:<name>`: the collector watches one forge, and a change to
    it takes every runner. `firecracker:` and `overflow:` hold no rostered runner: a Firecracker worker's VMs
    and the scaler's AWS runners are not in the roster.
    """
    names = ({f"runner:{runner['name']}", f"runner:{runner.get('neutral') or runner['name']}"} | host_resources
             | {f"pool:{label}" for label in runner.get("labels") or ()})
    resources = set(hold.get("resources") or ())
    return bool(names & resources) or any(resource.startswith("forge:") for resource in resources)


def _holds(inputs: Inputs, runners: list[dict]) -> dict[str, dict] | None:
    """Runner name -> {"active": the live claims and intents holding it (hold_covers), "last": the most
    recently ended one that did, or None}. None when the ledger was not read: then no runner is known to be
    held or unheld."""
    if inputs.claims is None:
        return None
    by_alias: dict[str, set[str]] = {}
    holds = {}

    for runner in runners:
        if runner.get("cloud"):
            continue
        if runner["alias"] not in by_alias:
            by_alias[runner["alias"]] = _host_resources(inputs, runner["alias"])
        host = by_alias[runner["alias"]]
        active = [claim for claim in inputs.claims if hold_covers(claim, runner, host)]
        ended = [claim for claim in inputs.ended_claims or () if hold_covers(claim, runner, host)]
        holds[runner["name"]] = {"active": active,
                                 "last": max(ended, key=lambda claim: claim.get("ended_at") or 0, default=None)}
    return holds


def _pause_text(runner: dict) -> str:
    """`paused by operator (disk swap) since 2026-11-29 10:00 UTC`: what the owner's marker and the journal say."""
    pause = runner.get("pause") or {}
    text = f"paused by {pause.get('by') or 'an operator'}"
    if pause.get("reason"):
        text += f" ({pause['reason']})"
    if type(pause.get("at")) is int:
        text += f" since {_when(pause['at'])}"
    return text


def _known_state(runner: dict) -> str | None:
    """Why an offline runner is down when its own owner says so: it is drained, or between states. None
    when nothing explains it. These are explicit states the agent reports, never a time allowance."""
    if runner.get("paused"):
        return _pause_text(runner)
    if runner.get("reconfiguring"):
        return "its agent is reconfiguring it"
    if runner.get("restart_pending"):
        return "its agent has a restart pending"
    if runner.get("waiting_turn"):
        return "it starts once the VMs on its host have finished"
    deferred = runner.get("start_deferred")
    if isinstance(deferred, dict):
        return "the watchdog deferred its start" + (f": {deferred['reason']}" if deferred.get("reason") else "")
    if runner.get("kind") == "standby":
        return "a standby backup whose parking is not verified"
    return None


def _pool_capacity(pools: list[dict], runners: list[dict], holds: dict | None) -> None:
    """Each pool's effective capacity: `effective`, its runners that can be handed a job now (online, not
    paused), and `out`, each one that cannot and why: paused (and by whom) whether or not it is also
    stopped, otherwise offline and who holds it, if anyone."""
    by_name = {runner["name"]: runner for runner in runners}
    for pool in pools:
        members = [by_name[name] for name in pool["runners"] if name in by_name]
        aliases = [runner["alias"] for runner in members]
        out = []
        for runner in members:
            entry = {"runner": runner["name"],
                     "where": runner["alias"] if aliases.count(runner["alias"]) == 1 else runner["name"]}
            if runner["paused"]:
                pause = runner.get("pause") or {}
                entry.update(state="paused", by=pause.get("by"))
                if pause.get("reason"):
                    entry["reason"] = pause["reason"]
                if runner_tiers.held(runner):
                    entry["hold"] = runner_tiers.HOLD
            elif not runner["online"]:
                entry["state"] = "standby" if runner.get("expected_offline") else "offline"
                if entry["state"] == "offline" and _known_state(runner):
                    entry["known"] = _known_state(runner)
                if runner.get("waiting_turn"):
                    entry["turn"] = True  # beside `hold`, which may name a claim on it
                if holds is not None and entry["state"] == "offline":
                    active = holds.get(runner["name"], {}).get("active", [])
                    entry["held"] = bool(active)
                    if active:
                        claim = max(active, key=lambda c: c["expires_at"])
                        entry.update(hold=claim["id"], held_by=hold_who(claim), until=claim["expires_at"])
            else:
                continue
            out.append(entry)
        pool["effective"] = sum(1 for runner in members if runner["online"] and not runner["paused"])
        pool["out"] = out


def _offline_findings(inputs: Inputs, offline: list[dict], pools: list[dict], holds: dict | None) -> list[dict]:
    """Rostered runners that are offline when nothing planned it. One that nothing holds and nothing
    explains is blocking: capacity is gone and no one has said why or until when. One a live hold names, or
    whose owner reports it drained or between states, is a warning naming the holder or the state."""
    findings = []
    closed = [runner for runner in offline if runner_tiers.held(runner)]
    if closed:
        # Planned by the runner tiers, and ended by them: not capacity someone has to bring back.
        findings.append({"severity": "info", "kind": "tier_held",
                         "title": "Rostered runners are paused while their runner tier is closed",
                         "runners": [runner["name"] for runner in closed],
                         "reasons": {runner["name"]: _pause_text(runner) for runner in closed},
                         "fix": "Nothing to do: the host agent resumes each one when jobs back up (runner_tiers)."})
        offline = [runner for runner in offline if not runner_tiers.held(runner)]
    if not offline:
        return findings
    if holds is None:
        return findings + [{"severity": "warn", "kind": "expected_online",
                 "title": "Rostered runners are offline (the claims ledger was not read: whether a hold covers them is unknown)",
                 "runners": [runner["name"] for runner in offline],
                 "reasons": {runner["name"]: runner["offline_reason"] for runner in offline},
                 "fix": "Start the runner (Start VM), or take it out of the roster."}]
    accounted, reasons, held_by, states = [], {}, {}, {}
    for runner in offline:
        name = runner["name"]
        active = holds[name]["active"]
        state = _known_state(runner)
        if active or state:
            accounted.append(name)
            reasons[name] = "; ".join(
                ([state] if state else [])
                + [f"held by {_hold_text(claim)} until {_when(claim['expires_at'])} ({claim['purpose']})" for claim in active]
                + ([runner["offline_reason"]] if runner["offline_reason"] and not runner.get("paused") else []))
            if active:
                held_by[name] = [{"id": claim["id"], "kind": claim["kind"], "holder": hold_who(claim),
                                  "expires_at": claim["expires_at"]} for claim in active]
            if state:
                states[name] = state
            continue
        in_pools = [pool["name"] for pool in pools if pool.get("requested") and name in pool["runners"]]
        labels = sorted(label for label in runner["labels"] if label != IMPLICIT and not DESCRIPTIVE.match(label))
        since = inputs.offline_since.get(name)
        last = holds[name]["last"]
        parts = [("pools " + ", ".join(in_pools)) if in_pools else ("labels " + ", ".join(labels))]
        parts.append(f"offline at least {_span(inputs.now - since)} (first seen offline {_when(since)})"
                     if since is not None else "offline since a time the collector did not see")
        if runner["offline_reason"]:
            parts.append(runner["offline_reason"])
        parts.append(f"last held by {_hold_text(last)} ({last['purpose']}), {last['state']} {_when(last['ended_at'])}"
                     if last and last.get("ended_at") else "no ended hold in the ledger's history names it")
        findings.append({
            "severity": "blocking", "kind": "offline_unheld",
            "title": f"Rostered runner {name} is offline and no intent or claim holds it ({', '.join(in_pools or labels)})",
            "runners": [name], "reasons": {name: "; ".join(parts)}, "pools": in_pools, "offline_since": since,
            "last_hold": None if last is None else {key: last.get(key) for key in (
                "id", "kind", "purpose", "state", "ended_at", "ended_by")} | {"holder": hold_who(last)},
            "fix": "Start it, or declare an intent that holds it, or take it out of the roster."})
    if accounted:
        finding = {"severity": "warn", "kind": "expected_online",
                   "title": "Rostered runners are offline under a hold or in a state their owner reports",
                   "runners": accounted, "reasons": reasons,
                   "fix": "When the holder's work or the drain is done, start or resume the runner; "
                          "if it is gone for good, take it out of the roster."}
        if held_by:
            finding["holds"] = held_by
        if states:
            finding["states"] = states
        findings.append(finding)
    return findings


def _overcommitted(inputs: Inputs, runners: list[dict], hosts: list[dict]) -> list[dict]:
    """Hosts where the memory bounds of the runners that can take a job, plus the active host claims there,
    add up to more than the host has: a full load can run it out of memory. The bound is the one claims
    admission charges (cifleet/claims.py `_runner_commitment`); a runner without one is listed, not guessed."""
    findings = []
    for host in hosts:
        metrics = host.get("metrics") or {}
        if host.get("cloud") or not metrics.get("mem_total"):
            continue
        mem_total = int(metrics["mem_total"])
        vms = {vm.get("name"): vm for vm in host.get("vms") or []}
        bounded, unbounded, peaks, members = [], [], {}, []
        for runner in runners:
            if runner["alias"] != host["alias"] or runner.get("cloud") or not (runner["online"] or runner.get("agent")):
                continue
            commitment = claims_ledger._runner_commitment(runner, vms, mem_total)
            if commitment["state"] == "paused":
                continue
            peak = (runner.get("usage") or {}).get("mem_peak")
            if type(peak) is int and peak >= 0:
                peaks[runner["name"]] = peak
            if commitment["bounded"]:
                bounded.append((runner["name"], commitment["memory"]))
                members.append(commitment)
            else:
                unbounded.append(runner["name"])
        names = _host_resources(inputs, host["alias"], host.get("host_names") or ())
        held = [claim for claim in inputs.claims or ()
                if claim["kind"] == "host" and claim.get("memory_mib") and names & set(claim["resources"])
                and not claim.get("waits_for")]  # it starts only once its runner's bound is out of the sum
        credits = claims_ledger.slice_credits(members)
        total = (sum(memory for _, memory in bounded) + sum(c["memory"] for c in credits)
                 + sum(claim["memory_mib"] for claim in held) * 2 ** 20)
        if total <= mem_total:
            continue
        def peak_text(name):
            return f" (peak {_gib(peaks[name])} since its unit last started)" if name in peaks else ""

        contributors = ([f"{name}: {_gib(memory)}{peak_text(name)}"
                         for name, memory in sorted(bounded, key=lambda item: -item[1])]
                        + [f"claim {claim['id'][:8]} by {hold_who(claim)}: {_gib(claim['memory_mib'] * 2 ** 20)}"
                           for claim in held]
                        + [f"slice {c['holder']} caps {', '.join(c['members'])} at {_gib(c['cap'])}: "
                           f"-{_gib(-c['memory'])}" for c in credits]
                        + [f"{name}: unbounded{peak_text(name)}" for name in sorted(unbounded)])
        findings.append({
            "severity": "warn", "kind": "host_overcommitted",
            "title": f"{host['name']}: runner memory bounds and claims add up to {_gib(total)} of {_gib(mem_total)}"
                     + (f", and {len(unbounded)} runner(s) have no bound" if unbounded else ""),
            "hosts": [host["name"]], "mem_total": mem_total, "committed": total, "contributors": contributors,
            "unbounded": sorted(unbounded), "peaks": {name: peaks[name] for name in sorted(peaks)},
            "fix": "Lower the runners' memory bounds (MemoryMax, VM size) or move a runner off the host so a full "
                   "load fits; give every runner a bound. A runner's peak is its unit cgroup's memory.peak since "
                   "the unit last started, page cache included: work in that cgroup never needed more, so a bound "
                   "far above a peak taken over normal runs can come down. A job container placed outside the "
                   "unit's cgroup is not in it."})
    return findings


def _drift(inputs: Inputs, runners: list[dict], roster: dict, pools: list[dict], waiting: list[dict],
           activity: dict | None = None, *, holds: dict | None = None, hosts: list[dict] | None = None) -> list[dict]:
    findings: list[dict] = []
    rostered = dict(rostered_runners(roster)) if roster.get("runners") else {}
    runners = [runner for runner in runners if not runner.get("cloud")]  # the overflow scaler owns its runners
    live: dict[str, dict] = {}
    for runner in sorted(runners, key=lambda runner: runner["online"]):
        live[runner["neutral"]] = runner  # a live registration wins over a stale one sharing its name
    # A stale registration a live one shadows; an unrostered name is reported as stale or unrostered instead.
    shadowed = sorted((runner for runner in runners if live[runner["neutral"]] is not runner
                       and runner["neutral"] in rostered), key=lambda runner: runner["name"])

    absent = sorted({label for job in waiting if job["class"] == "unsatisfiable" for label in job.get("missing_labels", [])})
    if absent:
        findings.append({"severity": "blocking", "kind": "unsatisfiable",
                         "title": f"Jobs need {', '.join(absent)}; no registered runner carries it",
                         "jobs": [job["job_id"] for job in waiting if job["class"] == "unsatisfiable"],
                         "roster": sorted(name for name, labels in rostered.items() if set(absent) & labels),
                         "fix": "Register a runner with the label, or change the workflow to a label that exists."})
    for pool in pools:
        if pool["unsatisfiable"]:
            findings.append({"severity": "blocking", "kind": "unsatisfiable_pool",
                             "title": f"Workflows request {pool['name']}; no registered runner can take it",
                             "used_by": pool["used_by"], "next_schedule": pool["next_schedule"],
                             "fix": "Register a runner with these labels, or change the workflows."})
        elif pool["requested"] and pool["registered"] and not pool["online"] + _tier_held(pool):
            findings.append({"severity": "warn", "kind": "pool_offline",
                             "title": f"Pool {pool['name']} has 0 of {pool['registered']} runners online",
                             "runners": pool["runners"], "next_schedule": pool["next_schedule"],
                             "fix": "Start or repair a runner in this pool before its next run."})
    mismatched = []
    for name, labels in sorted(rostered.items()):
        runner = live.get(name)
        if runner is None:
            continue
        actual = set(runner["labels"])
        if actual != labels:
            mismatched.append({"runner": runner["name"], "roster_only": sorted(labels - actual),
                               "live_only": sorted(actual - labels)})
    if mismatched:
        findings.append({"severity": "warn", "kind": "labels", "title": "Registered labels differ from the roster",
                         "runners": mismatched,
                         "fix": "Change the runner registration or the roster so they agree."})
    findings.extend(_offline_findings(inputs, [live[name] for name in rostered if name in live
                                               and not live[name]["online"] and not live[name].get("expected_offline")],
                                      pools, holds))
    if shadowed:
        findings.append({"severity": "warn", "kind": "duplicate_registration",
                         "title": "Registrations that share a runner's name with another registration",
                         "runners": [runner["name"] for runner in shadowed],
                         "reasons": {runner["name"]: f"registration {runner['id']} ({runner['status']}); "
                                     f"registration {live[runner['neutral']]['id']} of "
                                     f"{live[runner['neutral']]['name']} is the one counted" for runner in shadowed},
                         "fix": "Delete the stale registration."})
    missing = sorted(name for name in rostered if name not in live)
    if missing:
        findings.append({"severity": "warn", "kind": "unregistered", "title": "Rostered runners are not registered",
                         "runners": missing, "fix": "Register them, or remove them from the roster."})
    unrostered = [runner for runner in runners if runner["neutral"] not in rostered] if rostered else []
    stale = [runner["name"] for runner in unrostered if not runner["online"]]
    extra = [runner["name"] for runner in unrostered if runner["online"]]
    if stale:
        findings.append({"severity": "warn", "kind": "stale", "title": "Stale registrations (offline, not in the roster)",
                         "runners": stale, "fix": "Delete the registrations."})
    if extra:
        findings.append({"severity": "warn", "kind": "unrostered", "title": "Online runners missing from the roster",
                         "runners": extra, "fix": "Add them to the roster."})
    not_neutral = sorted({runner["host"] for runner in runners if runner["host"] != runner["alias"]})
    if not_neutral:
        findings.append({"severity": "info", "kind": "names",
                         "title": f"{sum(r['host'] != r['alias'] for r in runners)} registrations use real host names",
                         "hosts": not_neutral, "fix": "Keep the configured host aliases aligned with the neutral roster names; preserve existing registrations."})
    versions: dict[str, list[str]] = {}
    for runner in runners:
        versions.setdefault(runner["version"], []).append(runner["name"])
    if len(versions) > 1:
        common = max(versions, key=lambda version: len(versions[version]))
        findings.append({"severity": "info", "kind": "versions", "title": "Runner versions differ",
                         "versions": {version: names for version, names in versions.items() if version != common},
                         "common": common, "fix": "Review the supported target version and roll it out while runners are idle; the majority version is not necessarily newer."})
    unused = [pool for pool in pools if not pool["requested"]]
    if unused:
        findings.append({"severity": "info", "kind": "unused_labels", "title": "Labels no workflow requests",
                         "labels": [pool["name"] for pool in unused], "fix": "Check reserved roles, external consumers and compatibility requirements; document retained labels and remove only confirmed obsolete ones."})
    differing = [f"{runner['name']}: {breach}" for runner in runners
                 for breach in label_contract.breaches(runner["labels"], runner.get("execution"))]
    if differing:
        findings.append({"severity": "warn", "kind": "label_contract",
                         "title": "Runners that execute a label differently from the label matrix",
                         "runners": differing,
                         "fix": "Make the runner's label match docs/RUNNER_LABELS.md (scheme `host`, Docker present), "
                                "or drop the label from that runner; change the matrix only if the promise itself changes."})
    unknown = label_contract.undocumented(label for runner in runners for label in runner["labels"])
    if unknown:
        findings.append({"severity": "info", "kind": "labels_undocumented",
                         "title": "Registered labels with no row in the label matrix", "labels": unknown,
                         "fix": "Add a row to cifleet/label_contract.py saying what the label promises a job, "
                                "and regenerate docs/RUNNER_LABELS.md."})
    findings.extend(_voter_membership(inputs))
    findings.extend(_undersized_catalog_profiles(inputs.catalogs))
    findings.extend(_orphaned_catalog_profiles(inputs.catalogs))
    findings.extend(_label_class_ceilings(inputs, roster))
    findings.extend(_activity_findings(activity))
    findings.extend(_overcommitted(inputs, runners, hosts or []))
    order = {"blocking": 0, "warn": 1, "info": 2}
    findings.sort(key=lambda finding: order[finding["severity"]])
    return findings


def _undersized_catalog_profiles(catalogs: dict[str, dict] | None) -> list[dict]:
    """Catalog profiles a VM cannot run their job's container in.

    A Firecracker guest gives the job container its memory less the guest
    overhead, and the runner refuses a workflow whose ``--memory`` is larger, so
    every attempt sized from such a profile fails at ``docker create`` (2026-12-19:
    `compile` right-sized to 17408 MiB under a 20 GiB container, 84 failures).
    """
    from .catalog import undersized_profiles

    rows = [(repo, row) for repo, record in sorted((catalogs or {}).items()) for row in undersized_profiles(record)]
    if not rows:
        return []
    return [{"severity": "blocking", "kind": "catalog_undersized",
             "title": "Catalog profiles too small for the container their workflow declares",
             "profiles": [f"{repo} {row['job']}: profile {row['profile_mib']} MiB, container --memory "
                          f"{row['declared_mib']} MiB needs at least {row['needed_mib']} MiB" for repo, row in rows],
             "fix": "Raise each profile to the size shown. To right-size a job, shrink the workflow's container "
                    "--memory on the catalog branch first, then lower the profile to it plus 2 GiB."}]


def _label_class_ceilings(inputs: Inputs, roster: dict) -> list[dict]:
    """The roster's `label_classes` against the classes the controller serves.

    plurx's roster check refuses a workflow change whose container outgrows its
    class by the roster's ceiling; the controller refuses the job by its own
    `max_profile`. A roster ceiling above the controller's lets a workflow land
    whose jobs every attempt is refused, so it blocks. One below it only refuses
    changes the controller would run, which is the safe order for a raise:
    ci-fleet config first, then the roster.
    """
    from .firecracker_guest import CONTAINER_OVERHEAD_MIB
    from .scheduler_plane import GIB

    if inputs.label_classes is None:
        return []
    try:
        rows = {row["label"]: row for row in label_classes(roster or {})}
    except ValueError as error:
        return [{"severity": "blocking", "kind": "label_class_roster",
                 "title": "The roster's label classes cannot be read", "error": str(error),
                 "fix": "Correct the [[label_classes]] rows in plurx validation/runner-fleet.toml."}]
    home = (inputs.forge or {}).get("repo")
    blocking, warn = [], []
    for live in inputs.label_classes:
        if home and live.get("repo") != home:
            continue
        label, maximum = live["label"], live["max"]
        served = (maximum["vcpus"], maximum["memory_mib"], maximum["disk_bytes"])
        row = rows.get(label)
        if row is None:
            warn.append(f"{label}: served with max {served[0]} vCPU / {served[1]} MiB / {served[2] // GIB} GiB, "
                        "but the roster has no row, so no workflow change is checked against it")
            continue
        written = (row["max_vcpus"], row["max_memory_mib"], row["max_disk_gib"] * GIB)
        if row["guest_overhead_mib"] < CONTAINER_OVERHEAD_MIB:
            blocking.append(f"{label}: the roster counts {row['guest_overhead_mib']} MiB of guest overhead; "
                            f"the guest keeps {CONTAINER_OVERHEAD_MIB} MiB, so containers it admits are refused")
        elif row["guest_overhead_mib"] != CONTAINER_OVERHEAD_MIB:
            warn.append(f"{label}: the roster counts {row['guest_overhead_mib']} MiB of guest overhead; "
                        f"the guest keeps {CONTAINER_OVERHEAD_MIB} MiB")
        if any(roster_max > live_max for roster_max, live_max in zip(written, served)):
            blocking.append(f"{label}: the roster allows {written[0]} vCPU / {written[1]} MiB / "
                            f"{row['max_disk_gib']} GiB, above the controller's max_profile {served[0]} vCPU / "
                            f"{served[1]} MiB / {served[2] // GIB} GiB, so jobs it admits are refused when queued")
        elif written != served:
            warn.append(f"{label}: the roster allows less than the controller's max_profile; a raise is half done")
    served_labels = {live.get("label") for live in inputs.label_classes if not home or live.get("repo") == home}
    warn.extend(f"{label}: the roster has a row, but the controller does not serve this class"
                for label in sorted(set(rows) - served_labels))
    findings = []
    if blocking:
        findings.append({"severity": "blocking", "kind": "label_class_ceiling",
                         "title": "Roster label classes that admit jobs the controller refuses",
                         "classes": blocking,
                         "fix": "Make each [[label_classes]] row in plurx validation/runner-fleet.toml match the "
                                "class's max_profile in the ci-fleet controller config (raise the config first)."})
    if warn:
        findings.append({"severity": "warn", "kind": "label_class_ceiling",
                         "title": "Label classes the roster does not fully check",
                         "classes": warn,
                         "fix": "Add or update the class's [[label_classes]] row in plurx validation/runner-fleet.toml."})
    return findings


def _orphaned_catalog_profiles(catalogs: dict[str, dict] | None) -> list[dict]:
    """Saved catalog profiles whose job the branch no longer defines (see catalog.orphaned_profiles)."""
    from .catalog import orphaned_profiles

    rows = [f"{repo} {key}" for repo, record in sorted((catalogs or {}).items()) for key in orphaned_profiles(record)]
    if not rows:
        return []
    return [{"severity": "warn", "kind": "catalog_profile_orphaned",
             "title": "Catalog profiles for jobs their workflow no longer defines",
             "profiles": rows,
             "fix": "In Settings › Catalog, give the job's current definition (its new name, id or workflow) "
                    "the profile, then remove the old entry."}]


def _activity_findings(activity: dict | None) -> list[dict]:
    """Activity no CI job and no claim accounts for, and the hosts where it could not be observed."""
    if activity is None:
        return []
    findings = []
    if activity["unattributed"]:
        hosts = sorted({entry["host"] for entry in activity["unattributed"]})
        findings.append({"severity": "warn", "kind": "unclaimed_activity",
                         "title": f"{len(activity['unattributed'])} logins or process groups on {', '.join(hosts)} "
                                  "match no CI job and no claim",
                         "activity": activity["unattributed"],
                         "fix": "Claim the host (or declare an intent on it) before using it, or stop the activity; "
                                "a service that belongs on the host goes in its agent's activity.services."})
    unobserved = [row for row in activity["hosts"] if row["coverage"] not in ("observed", "excluded")]
    if unobserved or activity["ledger"] != "available":
        findings.append({"severity": "info", "kind": "activity_coverage",
                         "title": "Unclaimed activity is not observed everywhere: its absence here is not proof of none",
                         "hosts": unobserved, "ledger": activity["ledger"],
                         "fix": "Upgrade the listed hosts' agents (deploy/install, deploy/fleet-install)"
                                + ("; the claims ledger could not be read, so no activity is attributed to a claim"
                                   if activity["ledger"] != "available" else "") + "."})
    return findings


def _voter_membership(inputs: Inputs) -> list[dict]:
    """Admission keeps heavy work off the roster's voter_hosts (ci-fleet #32). Local Hiqlite
    metrics cannot say which hosts are in the Raft cluster; the operator's declaration can,
    so the roster is held to it. No roster file means no roster drift; a roster without
    voter_hosts protects no host, and is checked as an empty list."""
    if inputs.roster is None:
        return []
    listed = inputs.roster.get("voter_hosts", [])
    rostered = set(listed) if isinstance(listed, list) and all(isinstance(v, str) for v in listed) else set()
    if inputs.raft_members is None:
        return [{"severity": "info", "kind": "voter_membership_undeclared",
                 "title": "The roster's voter hosts are not checked against a declared Raft membership",
                 "voter_hosts": sorted(rostered),
                 "fix": "Set raft_members in the collector config to the hosts in the Raft cluster."}]
    # Tokens sharing an alias are one physical host (docs/INSTALL.md, `hosts`), so membership is by alias.
    aliases = {member: inputs.hosts.get(member, {}).get("alias", member) for member in inputs.raft_members}
    missing = sorted(member for member, alias in aliases.items() if alias not in rostered)
    unexpected = sorted(rostered - set(aliases.values()))
    if not missing and not unexpected:
        return []
    return [{"severity": "blocking", "kind": "voter_membership",
             "title": "The roster's voter hosts differ from the declared Raft membership",
             "raft_members": sorted(aliases), "members_not_in_roster": missing,
             "voter_hosts_not_members": unexpected,
             "fix": "Change voter_hosts in the roster (or raft_members in the collector config) so they name the same hosts; "
                    "until then admission may put heavy work on a Raft member or keep it off a host that is not one."}]

def _hosts(inputs: Inputs, runners: list[dict], voters: set[str]) -> list[dict]:
    hosts: dict[str, dict] = {}
    for runner in runners:
        alias = runner["alias"]
        entry = hosts.setdefault(alias, {"alias": alias, "voter": alias in voters,
                                        "runners": [], "host_names": set()})
        entry["host_names"].add(runner["host"])
        entry["runners"].append(runner["name"])
    for alias, reports in _host_reports(inputs).items():
        agent, report = reports[0]
        entry = hosts.setdefault(alias, {"alias": alias, "voter": alias in voters,
                                        "runners": [], "host_names": set()})
        entry["host_names"].update(row.get("host") or name for name, row in reports)
        entry["reporting_agents"] = [name for name, _ in reports]
        entry["metrics_agent"] = agent
        # A report that arrived after this build read the clock is as fresh as one can be, not a negative
        # age. One stamped further ahead than a build takes is a clock fault and stays negative: unobserved.
        age = inputs.now - int(report.get("received", report.get("ts", inputs.now)))
        entry["agent_age"] = 0 if -LATE_REPORT_SECONDS <= age < 0 else age
        entry["metrics"] = report.get("host_metrics")
        if not report.get("error") and "claim_memory" in report:
            entry["_claim_memory"] = {"source_at": report.get("ts"), "sample": report["claim_memory"]}
        if not report.get("error") and "incus_reservations" in report:
            entry["_incus_reservations"] = {"source_at": report.get("ts"), "samples": report["incus_reservations"]}
        entry["vms"] = report.get("vms", [])
        entry["watchdog"] = report.get("watchdog")
    # A silent agent's report no longer describes the host, but the name it reported is still the
    # host's: without it the host would be renamed to one of its runners' tokens after a minute.
    for host in inputs.agent_hosts.values():
        entry = hosts.get(host_alias(host, inputs.hosts))
        if entry is not None:
            entry["host_names"].add(host)
    for alias, names in inputs.known_host_names.items():
        if alias in hosts:
            hosts[alias]["host_names"].update(names)
    cloud = {runner["alias"] for runner in runners if runner.get("cloud")}
    for alias, entry in hosts.items():
        entry["cloud"] = alias in cloud and not entry.get("reporting_agents")
        entry["host_names"] = sorted(entry["host_names"])
        entry["name"] = host_name(alias, entry["host_names"])
    return sorted(hosts.values(), key=lambda host: host["name"])


def _tier_held(pool: dict) -> int:
    """How many of a pool's runners are out only because their runner tier is closed, or because they wait for
    the VMs on their host to finish (`_pool_capacity`): capacity that returns by itself, so not capacity that
    is missing."""
    return sum(entry.get("hold") == runner_tiers.HOLD or entry.get("turn") is True for entry in pool.get("out") or ())


def _alerts(waiting: list[dict], pools: list[dict], now: int) -> list[dict]:
    alerts = []
    unsatisfiable = [job for job in waiting if job["class"] == "unsatisfiable"]
    if unsatisfiable:
        labels = sorted({label for job in unsatisfiable for label in job.get("missing_labels", [])})
        alerts.append({"severity": "critical", "kind": "unsatisfiable", "count": len(unsatisfiable),
                       "labels": labels, "oldest": max(job["waited"] or 0 for job in unsatisfiable)})
    for pool in pools:
        if pool["unsatisfiable"]:
            alerts.append({"severity": "critical", "kind": "unsatisfiable_pool", "pool": pool["name"],
                           "used_by": pool["used_by"], "next_schedule": pool["next_schedule"]})
        elif pool["requested"] and pool["registered"] and not pool["online"] + _tier_held(pool):
            alerts.append({"severity": "warning", "kind": "pool_offline", "pool": pool["name"],
                           "registered": pool["registered"], "next_schedule": pool["next_schedule"]})
        elif pool["requested"] and pool["registered"] and (pool["online"] + _tier_held(pool)) * 2 < pool["registered"]:
            alerts.append({"severity": "warning", "kind": "pool_degraded", "pool": pool["name"],
                           "online": pool["online"], "registered": pool["registered"]})
    return alerts
