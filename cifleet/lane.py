"""The requested lane: one heavy unit-lane run per PR head, asked for once.

A push to a PR runs only the cheap gate. When a session's PR is ready it asks
ci-fleet for the lane (`ci-fleet lane request --pr N --head SHA`); ci-fleet
adds the repository's lane label with the caller's own token, and the lane's
label event runs the heavy jobs once for that head (plurx
docs/ci/REQUESTED-LANE.md). Before any label, `readiness` reads the head as
the forge has it: a requested run already going is adopted, never restarted,
and a head the forge has not processed yet (its `refs/pull/N/head`, which a
label event runs) waits. The collector's PR refresh already reads every
open PR's head runs, jobs and statuses, so this module observes requests from
that data and never calls the forge on a poll.

A controller decides on every poll whether batching pays (Off/Auto/On). While
it is engaged and a batch forge identity is configured, requests queue and
cifleet/lane_batch.py runs them several at a time; otherwise every request
runs solo, and while Off a shadow simulator replays each request's real
outcome through the split-in-half batch Auto would have formed, so the numbers
behind the mode stay measured (proposals/batch-lane/, "Rollout").

Everything is a pure function of stored rows and the inputs passed in, except
`LaneStore`, which owns the lane's tables in the collector's database.
"""

from __future__ import annotations

import itertools
import json
import re
import sqlite3
import statistics
import threading
from dataclasses import dataclass

SHA = re.compile(r"[0-9a-f]{40}")
SESSION = re.compile(r"[A-Za-z0-9_.:@/-]{1,80}")
REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")

# queued: waiting for a batch; boarded: a seat in a batch in flight (cifleet/lane_batch.py).
ACTIVE = ("requested", "running", "queued", "boarded")
TERMINAL = ("passed", "failed", "stale", "lost", "left", "closed", "conflicts")
WASTED = ("stale", "left", "closed")
# What `ci-fleet lane wait` exits with. 0 and 1 follow the usual pass/fail meaning.
EXIT = {"passed": 0, "failed": 1, "stale": 11, "conflicts": 12, "lost": 13, "left": 14, "closed": 14}
MODES = ("off", "auto", "on")
RUN_FINISHED = ("success", "failure", "cancelled", "skipped")
GATE_FINAL = ("success", "failure", "cancelled", "skipped")
GATE_GRACE = 300  # seconds a finished run may wait for its gate job to read final

DEFAULTS = {
    "label": "lane",
    "workflow": "main-fast-lane.yml",
    "gate_job": "Main promotion gate",
    "heavy_job": "fast policy and contract preflight",
    # Pools whose jobs the heavy lane waits on: by default every pool a job of these workflows uses.
    "pool_workflows": ["rust-units.yml", "main-fast-lane.yml"],
    # A PR touching these changes how the lane judges, so it never shares a batch (cifleet/lane_batch.py).
    "solo_paths": [".github/", "validation/", "scripts/land", "scripts/paperwork"],
}

SETTINGS = {
    # name: (default, low, high)
    "min_requests_per_hour": (4, 1, 100),
    "engage_wait_factor": (2.0, 0.5, 20.0),
    "engage_checks": (3, 1, 30),
    "disengage_wait_factor": (0.5, 0.0, 5.0),
    "disengage_minutes": (10, 1, 240),
    "min_dwell_minutes": (30, 0, 720),
    "stale_minutes": (3, 1, 60),
    "size_cap": (4, 2, 8),
    "p_window": (30, 5, 200),
    # p̂ and the flake rate rest only on outcomes this recent: a fixed outage ages out
    # instead of holding a trip until enough new outcomes displace it.
    "evidence_hours": (24, 1, 336),
    "size_p_cap": (0.08, 0.0, 1.0),
    "size_p_4": (0.15, 0.0, 1.0),
    "size_p_2": (0.22, 0.0, 1.0),
    "trip_p": (0.25, 0.0, 1.0),
    "trip_flake": (0.10, 0.0, 1.0),
    "rearm_minutes": (30, 1, 1440),
    "ledger_flakes": (2, 1, 50),
    "reserved_slots": (1, 0, 8),
    "borrow_slots": (True, None, None),
    "use_overflow": (False, None, None),
    "redispatches": (1, 0, 3),
    "shadow": (True, None, None),
    "lane_p50_default_minutes": (25, 1, 600),
    "min_outcomes": (5, 1, 100),
    "no_run_minutes": (10, 2, 240),
    "max_queue_minutes": (30, 5, 720),  # a request queued this long for a batch runs solo instead
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS lane_requests (
    id INTEGER PRIMARY KEY, repo TEXT NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL, base TEXT,
    actor TEXT, session TEXT, requested_at INTEGER NOT NULL, state TEXT NOT NULL, state_at INTEGER NOT NULL,
    run_id INTEGER, run_index INTEGER, started_at INTEGER, finished_at INTEGER, failed_jobs TEXT,
    attempt INTEGER NOT NULL DEFAULT 1, reason TEXT, duplicates INTEGER NOT NULL DEFAULT 0,
    title TEXT, shadow_batch INTEGER, run_floor INTEGER, landed_at INTEGER);
CREATE INDEX IF NOT EXISTS lane_requests_pr ON lane_requests(repo, pr, head);
CREATE INDEX IF NOT EXISTS lane_requests_state ON lane_requests(state);
CREATE TABLE IF NOT EXISTS lane_runs (
    run_id INTEGER PRIMARY KEY, repo TEXT, pr INTEGER, head TEXT, request_id INTEGER,
    started_at INTEGER, finished_at INTEGER, conclusion TEXT);
CREATE TABLE IF NOT EXISTS lane_events (
    seq INTEGER PRIMARY KEY, at INTEGER NOT NULL, kind TEXT NOT NULL, repo TEXT, pr INTEGER, head TEXT,
    request_id INTEGER, actor TEXT, session TEXT, payload TEXT);
CREATE INDEX IF NOT EXISTS lane_events_pr ON lane_events(repo, pr);
CREATE INDEX IF NOT EXISTS lane_events_at ON lane_events(at, seq);
CREATE TABLE IF NOT EXISTS lane_config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lane_samples (minute INTEGER PRIMARY KEY, inputs TEXT NOT NULL, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lane_transitions (
    seq INTEGER PRIMARY KEY, at INTEGER NOT NULL, kind TEXT NOT NULL, reason TEXT, signals TEXT, actor TEXT);
CREATE INDEX IF NOT EXISTS lane_transitions_at ON lane_transitions(at, seq);
CREATE TABLE IF NOT EXISTS lane_shadow (
    id INTEGER PRIMARY KEY, formed INTEGER NOT NULL, departed INTEGER, members TEXT NOT NULL,
    settled INTEGER, runs INTEGER, solo INTEGER, outcome TEXT, tree TEXT, wall INTEGER);
"""

# Columns added after the first deploy; older databases gain them on start.
MIGRATIONS = (("lane_requests", "batch_id INTEGER"), ("lane_requests", "priority INTEGER NOT NULL DEFAULT 0"),
              ("lane_requests", "labelled_at INTEGER"), ("lane_requests", "batch_pass INTEGER"),
              ("lane_requests", "unverified_since INTEGER"), ("lane_runs", "batch_node INTEGER"),
              ("lane_requests", "deferred_at INTEGER"), ("lane_requests", "head_ref TEXT"),
              ("lane_requests", "place_run INTEGER"), ("lane_requests", "place_since INTEGER"),
              ("lane_requests", "place_carries INTEGER NOT NULL DEFAULT 0"))
# A completed failed workflow records its failed job list (possibly empty).
# An evidence gap has a non-retrying failed request but no measured workflow verdict.
_VERDICT_SQL = "(state='passed' OR (state='failed' AND failed_jobs IS NOT NULL))"
_ACTIVE_SQL = "(" + ",".join(f"'{state}'" for state in ("requested", "running", "queued", "boarded")) + ")"

# A PR's place in the job queue: the run (`place_run`) its jobs count from. A request that
# replaces one no verdict ended takes the place over (`kept_place`), within these limits.
PLACE_GAP = 3600       # seconds from the end of one request to the next
PLACE_LIFE = 24 * 3600  # seconds a place lasts from its first run's label
PLACE_CARRIES = 3      # requests in a row that may take it over
MAX_PLACES = 16        # places sent to the Scheduler (scheduler_plane.PLACE_LIMIT)

KEEP = {"events": 30 * 86400, "samples": 8 * 86400, "requests": 60 * 86400, "transitions": 60 * 86400}
MAX_EVENTS = 50_000


class LaneError(ValueError):
    """A request ci-fleet refuses, with the sentence to show the caller (and `detail` fields for a client)."""

    def __init__(self, status: int, message: str, detail: dict | None = None):
        super().__init__(message)
        self.status = status
        self.detail = detail or {}


class HeadNotReady(Exception):
    """The head cannot be labelled yet (`readiness` says why); asking again later may succeed."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# -- settings ------------------------------------------------------------------------


def parse_settings(values: dict | None, base: dict | None = None) -> dict:
    """Validated settings; unknown names and out-of-range values are refused, not clamped."""
    if values is not None and not isinstance(values, dict):
        raise LaneError(400, "settings must be an object")
    out = {name: spec[0] for name, spec in SETTINGS.items()}
    out.update(base or {})
    for name, value in (values or {}).items():
        if name not in SETTINGS:
            raise LaneError(400, f"unknown setting {name!r}")
        default, low, high = SETTINGS[name]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise LaneError(400, f"{name} must be true or false")
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise LaneError(400, f"{name} must be a number")
            if isinstance(default, int) and value != int(value):
                raise LaneError(400, f"{name} must be a whole number")
            if not low <= value <= high:
                raise LaneError(400, f"{name} must be between {low} and {high}")
            value = int(value) if isinstance(default, int) else float(value)
        out[name] = value
    if not out["size_p_cap"] <= out["size_p_4"] <= out["size_p_2"] <= out["trip_p"]:
        raise LaneError(400, "size thresholds must rise: cap ≤ 4 ≤ 2 ≤ trip")
    return out


def size_for(p_hat: float | None, settings: dict) -> int:
    """The largest batch the measured failure rate pays for; 1 means requests run solo."""
    if p_hat is None:
        return 1
    if p_hat <= settings["size_p_cap"]:
        return settings["size_cap"]
    if p_hat <= settings["size_p_4"]:
        return min(4, settings["size_cap"])
    if p_hat <= settings["size_p_2"]:
        return 2
    return 1


# -- batch cost: split in half, every single PR verified alone ------------------------


def split_runs(bad: tuple, known_red: bool = False) -> int:
    """Runs a red-split batch spends, given which members fail.

    The batch runs (unless already known red). A red batch splits in half; the
    first half runs; a green first half makes the second half red by
    elimination, so that half is not run itself, only its halves. A single PR is
    always run alone before it is called FAILED. Members are assumed not to
    interact (an interaction shows as a red root with green halves).
    """
    n = len(bad)
    if n == 1:
        return 1
    runs = 0
    if not known_red:
        runs += 1
        if not any(bad):
            return runs
    left, right = bad[: n // 2], bad[n // 2:]
    runs += 1  # the first half, run directly
    left_red = any(left)
    if len(left) > 1 and left_red:
        runs += split_runs(left, True)
    if not left_red:
        return runs + split_runs(right, True)
    return runs + split_runs(right, False)


def expected_runs_per_pr(n: int, p: float) -> float:
    """Expected runs per PR for a batch of n with independent failure probability p."""
    total = 0.0
    for outcome in itertools.product((False, True), repeat=n):
        weight = 1.0
        for bad in outcome:
            weight *= p if bad else 1 - p
        total += weight * split_runs(outcome)
    return total / n


def split_tree(members: list[dict]) -> dict:
    """The split tree a batch of known outcomes would have run, for the console."""

    def node(group, known_red, label):
        bad = tuple(m["red"] for m in group)
        entry = {"label": label, "prs": [m["pr"] for m in group], "red": any(bad), "run": True, "children": []}
        if len(group) == 1:
            return entry
        if known_red:
            entry["run"] = False
        elif not any(bad):
            return entry
        left, right = group[: len(group) // 2], group[len(group) // 2:]
        left_node = node(left, False, label + "A" if label != "root" else "A")
        entry["children"].append(left_node)
        entry["children"].append(node(right, not left_node["red"], label + "B" if label != "root" else "B"))
        return entry

    return node(members, False, "root")


def tree_runs(tree: dict) -> int:
    return int(tree["run"]) + sum(tree_runs(child) for child in tree["children"])


def tree_depth(tree: dict) -> int:
    """Sequential rounds, with sibling halves running side by side."""
    return int(tree["run"]) + max((tree_depth(child) for child in tree["children"]), default=0)


# -- the controller (pure) -------------------------------------------------------------


@dataclass(frozen=True)
class Inputs:
    now: int
    demand: int                 # lane requests in the last hour (exist in every mode)
    queue_wait: int | None      # seconds a new heavy job would wait, from pool slots
    lane_p50: int               # seconds, median requested-run wall time over 7 days
    p_hat: float | None         # failure share of the last p_window finished requests within evidence_hours
    outcomes: int               # how many finished requests p_hat rests on
    flake_rate: float | None    # share of passes that came after a failure of the same head
    suspect_main: str | None    # a job failing across several PRs at once
    input_age: int              # seconds since the collector's snapshot

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def evaluate(previous: dict | None, inputs: Inputs, settings: dict, mode: str) -> dict:
    """What batching would do now, and why; a pure function of its arguments.

    States: idle, engaged, tripped, stale. Off still evaluates (shadow). On is
    engaged unless tripped or stale. A trip re-arms once its cause has been
    clear for rearm_minutes; every transition after the first waits
    min_dwell_minutes, so the state cannot flap.
    """
    prev = dict(previous or {"state": "idle", "since": inputs.now, "streak": 0, "quiet_since": None,
                             "clear_since": None, "trip": None})
    now = inputs.now
    state = prev["state"]
    dwell_ok = now - prev.get("since", now) >= settings["min_dwell_minutes"] * 60
    p50 = max(60, inputs.lane_p50)
    wait = inputs.queue_wait
    size = size_for(inputs.p_hat if inputs.outcomes >= settings["min_outcomes"] else None, settings)

    trip = None
    if inputs.suspect_main:
        trip = f"suspect main: {inputs.suspect_main}"
    elif inputs.outcomes >= settings["min_outcomes"] and inputs.p_hat is not None and inputs.p_hat >= settings["trip_p"]:
        trip = f"p̂ {inputs.p_hat:.2f} ≥ {settings['trip_p']:.2f}"
    elif inputs.flake_rate is not None and inputs.flake_rate >= settings["trip_flake"]:
        trip = f"flake rate {inputs.flake_rate:.0%} ≥ {settings['trip_flake']:.0%}"

    def moved(new_state, reason, **extra):
        return dict(prev, state=new_state, since=now, reason=reason, **extra)

    out = dict(prev)
    if inputs.input_age > settings["stale_minutes"] * 60:
        out = moved("stale", f"collector data {inputs.input_age // 60} min old", resume=state) if state != "stale" else prev
    elif state == "stale":
        out = moved(prev.get("resume") or "idle", "collector data fresh again")
    elif state == "tripped":
        # Too few outcomes to trust p̂ is not a clear verdict while any of them failed:
        # a trip ends on enough good outcomes, or once its failures age out.
        thin = inputs.outcomes < settings["min_outcomes"] and bool(inputs.p_hat)
        if trip or thin:
            out = dict(prev, trip=trip or prev.get("trip"), clear_since=None)
        else:
            clear_since = prev.get("clear_since") or now
            out = dict(prev, clear_since=clear_since)
            if now - clear_since >= settings["rearm_minutes"] * 60:
                out = moved("idle", f"re-armed: {prev.get('trip')} clear for {settings['rearm_minutes']} min",
                            trip=None, clear_since=None, streak=0, quiet_since=None)
    elif trip:
        out = moved("tripped", trip, trip=trip, clear_since=None, streak=0)
    elif mode == "on":
        if state != "engaged":
            out = moved("engaged", "mode On", streak=0, quiet_since=None)
    else:
        busy = (inputs.demand >= settings["min_requests_per_hour"] and wait is not None
                and wait > settings["engage_wait_factor"] * p50 and size > 1)
        quiet = (inputs.demand <= 1 and wait is not None and wait < settings["disengage_wait_factor"] * p50)
        if state == "idle":
            streak = prev.get("streak", 0) + 1 if busy else 0
            out = dict(prev, streak=streak)
            if streak >= settings["engage_checks"] and (dwell_ok or prev.get("reason") is None):
                out = moved("engaged", f"{inputs.demand} requests/h, queue wait {wait // 60} min > "
                                       f"{settings['engage_wait_factor'] * p50 / 60:.0f} min", streak=0, quiet_since=None)
        elif state == "engaged":
            if size <= 1:
                out = moved("idle", "batches would hold one PR at the measured failure rate", streak=0, quiet_since=None)
            elif quiet:
                quiet_since = prev.get("quiet_since") or now
                out = dict(prev, quiet_since=quiet_since)
                if now - quiet_since >= settings["disengage_minutes"] * 60 and dwell_ok:
                    out = moved("idle", f"queue drained: {inputs.demand} requests/h, wait {wait // 60} min",
                                streak=0, quiet_since=None)
            else:
                out = dict(prev, quiet_since=None)
    out["size"] = size if out["state"] == "engaged" else 1
    out["explanation"] = explain(out, inputs, settings, mode)
    return out


def explain(state: dict, inputs: Inputs, settings: dict, mode: str) -> str:
    """The one line the console and CLI show for the controller's state."""
    p50 = max(60, inputs.lane_p50)
    wait = "unknown" if inputs.queue_wait is None else f"{inputs.queue_wait // 60} min"
    threshold = settings["engage_wait_factor"] * p50 / 60
    p = "p̂ —" if inputs.p_hat is None or inputs.outcomes < settings["min_outcomes"] else f"p̂ {inputs.p_hat:.2f}"
    prefix = {"off": "Off (shadow)", "auto": "Auto", "on": "On"}[mode]
    s = state["state"]
    if s == "stale":
        return f"{prefix}: INPUTS STALE · collector data {inputs.input_age // 60} min old · nothing departs; requests run solo"
    if s == "tripped":
        return (f"{prefix}: TRIPPED · {state.get('trip')} · re-arms when clear for {settings['rearm_minutes']} min"
                f" (evidence older than {settings['evidence_hours']} h stops counting) · requests run solo"
                " · cause fixed? `ci-fleet lane batching rearm --reason …`")
    if s == "engaged":
        return (f"{prefix}: ENGAGED · {inputs.demand} requests in the last hour · queue wait {wait} "
                f"(engage > {threshold:.0f} min = {settings['engage_wait_factor']} × p50 {p50 // 60} min) · {p} → size {state['size']}")
    need = []
    if inputs.demand < settings["min_requests_per_hour"]:
        need.append(f"{inputs.demand} requests/h (needs ≥ {settings['min_requests_per_hour']})")
    if inputs.queue_wait is None or inputs.queue_wait <= threshold * 60:
        need.append(f"queue wait {wait} (needs > {threshold:.0f} min)")
    if inputs.outcomes < settings["min_outcomes"]:
        need.append(f"{inputs.outcomes} finished requests (p̂ needs {settings['min_outcomes']})")
    elif size_for(inputs.p_hat, settings) <= 1:
        need.append(f"{p} too high for batches")
    return f"{prefix}: not engaged · " + (" · ".join(need) if need else f"waiting for {settings['engage_checks']} checks in a row") + " · solo is as fast"


# -- observation (pure over one PR's collector record) --------------------------------


def observe(request: dict, pull: dict | None, config: dict, now: int | None = None,
            no_run_seconds: int = 600, *, batch=False) -> dict | None:
    """The request's new state from the PR as the collector last read it, or None if unchanged.

    `pull` is the collector's record (head_sha, mergeable, runs on the head,
    jobs per run) or None when the PR is no longer in its open list (the caller
    confirms that before acting on "closed"). A request that has seen no lane
    run for `no_run_seconds` is LOST, naming the likely cause, so it cannot
    wait forever and a new request may label again.
    """
    state = request["state"]
    if state in TERMINAL:
        return None
    if pull is None:
        return {"state": "closed", "reason": "the PR is no longer open"}
    if pull.get("head_sha") != request["head"]:
        return {"state": "stale", "reason": f"head moved to {str(pull.get('head_sha'))[:10]}"}
    if state in ("queued", "boarded"):
        return None  # no run of its own: the batch settles it (cifleet/lane_batch.py)
    run = requested_run(request, pull, config, batch=batch)
    if run is None:
        since = request.get("labelled_at") or request["requested_at"]
        if not batch and request.get("run_id") and now is not None:
            first_miss = request.get("unverified_since")
            if first_miss is None:
                return {"state": state, "unverified_since": now}
            if now - first_miss >= no_run_seconds:
                return {"state": "failed", "reason":
                        f"could not verify the requested label event for recorded run {request['run_id']}"}
            return None
        if state == "requested" and now is not None and now - since >= no_run_seconds:
            return {"state": "lost", "reason": f"no lane run started within {no_run_seconds // 60} min of the label: "
                                               "is the PR based on a main with the requested lane (Forgejo reads the "
                                               "workflow from the PR head), and is the label still on it?"}
        return None
    change = _observe_run(request, pull, run, config, now, batch)
    if request.get("unverified_since") is not None:
        return dict(change or {"state": state}, unverified_since=None)
    return change


def _observe_run(request, pull, run, config, now, batch):
    state = request["state"]
    jobs = (pull.get("jobs") or {}).get(run["id"]) or []
    gate = next((job for job in jobs if job.get("name") == config["gate_job"]), None)
    update = {"run_id": run["id"], "run_index": run.get("index_in_repo")}
    started = iso(run.get("started"))
    if started:
        update["started_at"] = started
    if gate and gate.get("status") == "success":
        return dict(update, state="passed", finished_at=iso(run.get("stopped")) or iso(gate.get("stopped")),
                    reason="Main promotion gate green on this head")
    status = run.get("status")
    stopped = iso(run.get("stopped"))
    if (status in RUN_FINISHED and gate is not None and gate.get("status") not in GATE_FINAL
            and now is not None and stopped is not None and now - stopped < GATE_GRACE):
        # The run's record can be fresher than its jobs' (jobs come from a cache the
        # collector refreshes separately): give the gate GATE_GRACE to reach its
        # verdict, then classify whatever the jobs say.
        if state == "requested" or request.get("run_id") != run["id"]:
            return dict(update, state="running", reason="lane run finished; waiting for its gate job")
        return None
    if status in RUN_FINISHED:
        finished = iso(run.get("stopped"))
        failed = sorted({job.get("name") for job in jobs if job.get("status") == "failure" and job.get("name")})
        if status == "failure":
            return dict(update, state="failed", finished_at=finished, failed_jobs=failed,
                        reason="failed: " + (", ".join(failed) if failed else "see the run"))
        if status == "cancelled":
            return dict(update, state="lost", finished_at=finished,
                        reason="the run was cancelled on an unchanged head (runner loss or another label event)")
        if not batch:
            return dict(update, state="failed", finished_at=finished,
                        reason="the requested run ended without a successful promotion gate; inspect its scope and gate")
        return dict(update, state="lost", finished_at=finished,
                    reason="the run ended without the heavy lane (was the label removed?)")
    if state == "requested" or request.get("run_id") != run["id"]:
        return dict(update, state="running", reason="lane running")
    return None


def is_requested_run(run, repo, pr, head, config):
    event = run.get("pr_label_event")
    return (run.get("workflow_id") == config["workflow"] and run.get("repo") == repo
            and run.get("commit_sha") == head and isinstance(event, dict)
            and event["pr"] == pr
            and config["label"] in event["labels"])


def requested_run(request: dict, pull: dict, config: dict, *, batch=False) -> dict | None:
    """The newest run of the lane workflow on the head that started after the request.

    Run ids only grow, so the request stores the highest lane run id on the
    head when it labelled (`run_floor`); match a newer verified label event or the
    specifically adopted run. Batch nodes retain their own floor matching, with no
    clock comparison between the forge and the collector.
    """
    floor = request.get("run_floor")
    runs = [run for run in pull.get("runs") or [] if run.get("workflow_id") == config["workflow"]
            and ((run.get("id") or 0) > (floor if floor is not None else -1)
                 or (not batch and run.get("id") == request.get("run_id")))
            and (batch or is_requested_run(run, request["repo"], request["pr"], request["head"], config))]
    if floor is None:  # a request recorded without a floor: fall back to the forge's clock
        runs = [run for run in runs if (iso(run.get("created")) or 0) >= request["requested_at"] - 30]
    return max(runs, key=lambda run: run.get("id") or 0, default=None)


LIVE_RUN = ("running", "waiting", "blocked")
JOB_FINISHED = ("success", "failure", "cancelled", "skipped")


def readiness(head: dict, repo: str, pr: int, sha: str, config: dict, exclude=()) -> dict:
    """What a request for `sha` may do now: adopt a lane run, wait, or label.

    `head` is what the forge says right now: `ref`, the commit `refs/pull/<pr>/head`
    points at (None when unread); `runs`, the lane workflow's runs on `sha`; and
    `jobs`, the jobs of the newest requested run when it is not cleanly finished.

    - adopt: a requested run (a label event of this PR carrying the label, on this
      head) is live and no job of it has failed, even if its jobs still wait for
      a runner. Relabelling would cancel it (one concurrency group per PR) and
      queue the same jobs again, no sooner.
    - wait: that run has a failed job while other jobs of it are running. Its
      verdict is known, and the running jobs become receipts the rerun adopts;
      a label now would cancel them, so the rerun waits for them to finish. Jobs
      only queued or blocked have nothing to lose, so they do not hold it.
    - wait: Forgejo runs a PR event on `refs/pull/<pr>/head`, not on the branch.
      Until the forge has moved that ref to `sha` (and, shortly after, started
      the push's own run on it, whose `synchronize` would otherwise cancel a label
      run started in between), a label runs or is cancelled by the PR's previous
      commit and never answers for `sha` (plurx docs/ci/REQUESTED-LANE.md).
    - label: nothing is going on `sha` and the forge has processed it.

    The two forge waits are checked before adopting: a label run on `sha` that
    started before them is cancelled by the push's own run. Runs in `exclude`
    (ones `lane leave` just cancelled, which can still read live) are never
    adopted or waited for.

    Returns {action, reason, floor (the highest lane run id on `sha`), run}.
    """
    runs = [run for run in head.get("runs") or [] if run.get("workflow_id") == config["workflow"]]
    floor = max((run.get("id") or 0 for run in runs), default=0)
    # Checked first: a run with the label on `sha` that started before the forge moved the
    # ref or before the push's own run is cancelled by that push run, so it is never adopted.
    if head.get("ref") != sha:
        at = str(head.get("ref") or "missing")[:10]
        return {"action": "wait", "floor": floor, "run": None,
                "reason": f"the forge has not moved refs/pull/{pr}/head to {sha[:10]} yet (it is at {at}), so a label "
                          "now would run that commit. It moves seconds after a push; if it stays, the forge is not "
                          "processing PR pushes"}
    # The push's own run: a PR event that is not a label event (a label run would not count).
    if not any(run.get("trigger_event") == "pull_request" and run.get("pr_label_event") is None for run in runs):
        return {"action": "wait", "floor": floor, "run": None,
                "reason": f"the forge has not started this push's own {config['workflow']} run on {sha[:10]} yet, and "
                          "that run would cancel a label run started before it (a PR whose base branch has no such "
                          "workflow never gets one)"}
    requested = max((run for run in runs if is_requested_run(run, repo, pr, sha, config)
                     and run.get("id") not in exclude),
                    key=lambda run: run.get("id") or 0, default=None)
    if requested is not None:
        jobs = (head.get("jobs") or {}).get(requested["id"]) or []
        running = [job for job in jobs if job.get("status") == "running"]
        failed = sorted({job.get("name") for job in jobs if job.get("status") == "failure" and job.get("name")})
        number = requested.get("index_in_repo") or requested["id"]
        if failed and running:
            named = ", ".join(failed[:3]) + (f" and {len(failed) - 3} more" if len(failed) > 3 else "")
            return {"action": "wait", "floor": floor, "run": requested,
                    "reason": f"run {number} on this head failed {named} while {len(running)} of its jobs "
                              "still run: their passes become receipts the rerun adopts, so the rerun is labelled "
                              f"when they finish (cancel run {number} in the forge to rerun at once)"}
        if requested.get("status") in LIVE_RUN and not failed:
            return {"action": "adopt", "floor": floor, "run": requested,
                    "reason": f"requested run {number} is already going on this head"}
    return {"action": "label", "floor": floor, "run": None, "reason": ""}


def iso(value) -> int | None:
    from .fleet import iso_seconds
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    try:
        return iso_seconds(value) if isinstance(value, str) else None
    except ValueError:
        return None


def has_label(pull: dict, label: str) -> bool:
    return label in (pull.get("labels") or [])


def heavy_run(run: dict, jobs: list[dict], config: dict) -> bool:
    """A finished lane run that ran the heavy jobs: its gate or preflight ran to a verdict.

    A push-event run's gate is blocked while it runs and skipped at the end, so
    only a concluded success or failure counts; runs still going are not counted.
    """
    if run.get("status") not in RUN_FINISHED:
        return False
    names = (config["gate_job"], config["heavy_job"])
    return any(job.get("name") in names and job.get("status") in ("success", "failure") for job in jobs)


def queue_wait(pools: list[dict], p50: int, workflows: list[str]) -> int | None:
    """Seconds a new heavy job would wait for a slot in the lane's busiest pool.

    Finite at saturation: the jobs ahead drain at one p50 per slot.
    """
    waits = []
    for pool in pools:
        if not any(any(name in used for name in workflows) for used in pool.get("used_by") or []):
            continue
        slots = pool.get("online_slots") or 0
        if slots <= 0:
            continue
        ahead = max(0, (pool.get("waiting") or 0) - (pool.get("free") or 0))
        if (pool.get("free") or 0) > (pool.get("waiting") or 0):
            waits.append(0)
        else:
            waits.append(int((ahead / slots + 0.5) * p50))
    return max(waits) if waits else None


# -- storage -----------------------------------------------------------------------------


class LaneStore:
    """The lane's tables in the collector's database.

    Given the collector store's connection and lock, the lane shares them (one
    connection per database); given a path, it opens and owns its own.
    """

    def __init__(self, db, lock=None):
        self.owned = isinstance(db, str)
        self.db = sqlite3.connect(db, check_same_thread=False, isolation_level=None) if self.owned else db
        self.lock = lock or threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        """Add the columns this database lacks, with their first values, all or none of them."""
        missing = [(table, column) for table, column in MIGRATIONS if column.split()[0] not in {
            row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}]
        if not missing:
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for table, column in missing:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
            if ("lane_requests", "place_run INTEGER") in missing:
                # A request from before places counts from its own run (a batch's run is not its own).
                self.db.execute("UPDATE lane_requests SET place_run=run_id, "
                                "place_since=COALESCE(labelled_at, requested_at) "
                                "WHERE run_id IS NOT NULL AND batch_pass IS NULL")
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def close(self) -> None:
        if self.owned:
            self.db.close()

    def rows(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            cursor = self.db.execute(sql, args)
            names = [d[0] for d in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

    def one(self, sql: str, args=()) -> dict | None:
        found = self.rows(sql, args)
        return found[0] if found else None

    def execute(self, sql: str, args=()):
        with self.lock:
            return self.db.execute(sql, args)

    # config
    def config(self, key: str, default=None):
        row = self.one("SELECT value FROM lane_config WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set_config(self, key: str, value) -> None:
        self.execute("INSERT INTO lane_config(key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    # events
    def event(self, at: int, kind: str, *, request: dict | None = None, actor: str | None = None,
              session: str | None = None, payload: dict | None = None, repo=None, pr=None, head=None) -> None:
        req = request or {}
        self.execute("INSERT INTO lane_events(at, kind, repo, pr, head, request_id, actor, session, payload) "
                     "VALUES (?,?,?,?,?,?,?,?,?)",
                     (at, kind, req.get("repo", repo), req.get("pr", pr), req.get("head", head), req.get("id"),
                      actor if actor is not None else req.get("actor"),
                      session if session is not None else req.get("session"), json.dumps(payload or {})))

    def events(self, *, repo=None, pr=None, limit=200, kinds=None) -> list[dict]:
        sql, args = "SELECT * FROM lane_events", []
        where = []
        if repo is not None:
            where.append("repo=?"); args.append(repo)
        if pr is not None:
            where.append("pr=?"); args.append(pr)
        if kinds:
            where.append("kind IN (%s)" % ",".join("?" * len(kinds))); args.extend(kinds)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY seq DESC LIMIT ?"
        args.append(limit)
        rows = self.rows(sql, args)
        for row in rows:
            row["payload"] = json.loads(row["payload"] or "{}")
        return rows

    # requests
    def request(self, request_id: int) -> dict | None:
        return _decode(self.one("SELECT * FROM lane_requests WHERE id=?", (request_id,)))

    def latest(self, repo: str, pr: int, head: str | None = None) -> dict | None:
        if head:
            return _decode(self.one("SELECT * FROM lane_requests WHERE repo=? AND pr=? AND head=? "
                                    "ORDER BY id DESC LIMIT 1", (repo, pr, head)))
        return _decode(self.one("SELECT * FROM lane_requests WHERE repo=? AND pr=? ORDER BY id DESC LIMIT 1",
                                (repo, pr)))

    def active(self) -> list[dict]:
        return [_decode(r) for r in self.rows(f"SELECT * FROM lane_requests WHERE state IN {_ACTIVE_SQL} ORDER BY id")]

    def since(self, since: int) -> list[dict]:
        return [_decode(r) for r in self.rows("SELECT * FROM lane_requests WHERE requested_at>=? ORDER BY id",
                                              (since,))]

    def finished(self, limit: int, since: int = 0, started_since: int = 0) -> list[dict]:
        """The newest `limit` passed or failed requests that finished at or after `since`
        and whose run started at or after `started_since`."""
        return [_decode(r) for r in self.rows(
            f"SELECT * FROM lane_requests WHERE {_VERDICT_SQL} AND state_at>=? "
            "AND COALESCE(started_at, state_at)>=? ORDER BY state_at DESC LIMIT ?", (since, started_since, limit))]

    def insert(self, row: dict) -> dict:
        columns = list(row)
        cursor = self.execute(f"INSERT INTO lane_requests({','.join(columns)}) VALUES ({','.join('?' * len(columns))})",
                              [json.dumps(v) if isinstance(v, list) else v for v in row.values()])
        return self.request(cursor.lastrowid)

    def update(self, request_id: int, values: dict) -> None:
        if not values:
            return
        sets = ",".join(f"{k}=?" for k in values)
        self.execute(f"UPDATE lane_requests SET {sets} WHERE id=?",
                     [json.dumps(v) if isinstance(v, list) else v for v in values.values()] + [request_id])

    # runs
    def note_run(self, run: dict, *, repo, pr, head, request_id, started, finished, conclusion,
                 batch_node: int | None = None) -> bool:
        """Record a heavy lane run once; True the first time it is seen."""
        with self.lock:
            cursor = self.db.execute(
                "INSERT INTO lane_runs(run_id, repo, pr, head, request_id, started_at, finished_at, conclusion, batch_node) "
                "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET finished_at=excluded.finished_at, "
                "conclusion=excluded.conclusion, request_id=COALESCE(lane_runs.request_id, excluded.request_id), "
                "batch_node=COALESCE(lane_runs.batch_node, excluded.batch_node)",
                (run["id"], repo, pr, head, request_id, started, finished, conclusion, batch_node))
            return cursor.rowcount == 1 and self.db.total_changes > 0

    def runs_since(self, since: int) -> list[dict]:
        return self.rows("SELECT * FROM lane_runs WHERE COALESCE(started_at, finished_at, 0)>=?", (since,))

    # samples, transitions, shadow
    def sample(self, minute: int, inputs: dict, state: dict) -> None:
        self.execute("INSERT OR REPLACE INTO lane_samples(minute, inputs, state) VALUES (?,?,?)",
                     (minute, json.dumps(inputs), json.dumps(state)))

    def samples(self, since_minute: int) -> list[dict]:
        rows = self.rows("SELECT * FROM lane_samples WHERE minute>=? ORDER BY minute", (since_minute,))
        return [dict(minute=r["minute"], inputs=json.loads(r["inputs"]), state=json.loads(r["state"])) for r in rows]

    def transition(self, at: int, kind: str, reason: str, signals: dict, actor: str | None = None) -> None:
        self.execute("INSERT INTO lane_transitions(at, kind, reason, signals, actor) VALUES (?,?,?,?,?)",
                     (at, kind, reason, json.dumps(signals), actor))

    def transitions(self, limit=100) -> list[dict]:
        rows = self.rows("SELECT * FROM lane_transitions ORDER BY seq DESC LIMIT ?", (limit,))
        for row in rows:
            row["signals"] = json.loads(row["signals"] or "{}")
        return rows

    def shadow_batches(self, limit=50, *, open_only=False) -> list[dict]:
        sql = "SELECT * FROM lane_shadow" + (" WHERE settled IS NULL" if open_only else "") + " ORDER BY id DESC LIMIT ?"
        rows = self.rows(sql, (limit,))
        for row in rows:
            row["members"] = json.loads(row["members"])
            row["tree"] = json.loads(row["tree"]) if row["tree"] else None
        return rows

    def maintain(self, now: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM lane_events WHERE at<?", (now - KEEP["events"],))
            self.db.execute("DELETE FROM lane_events WHERE seq <= (SELECT MAX(seq) FROM lane_events) - ?", (MAX_EVENTS,))
            self.db.execute("DELETE FROM lane_samples WHERE minute<?", ((now - KEEP["samples"]) // 60,))
            self.db.execute(f"DELETE FROM lane_requests WHERE requested_at<? AND state NOT IN {_ACTIVE_SQL}",
                            (now - KEEP["requests"],))
            self.db.execute("DELETE FROM lane_runs WHERE COALESCE(finished_at, started_at, 0)<?",
                            (now - KEEP["requests"],))
            self.db.execute("DELETE FROM lane_transitions WHERE at<?", (now - KEEP["transitions"],))
            self.db.execute("DELETE FROM lane_shadow WHERE formed<?", (now - KEEP["requests"],))


def kept_place(last: dict | None, now: int) -> dict:
    """The place a PR's new request takes over from its last one, as columns; {} for a place of its own.

    A place outlives a request that ended with no verdict: STALE, CONFLICTS, LOST,
    or FAILED on an evidence gap (no `failed_jobs`). A last request that is still
    active is for an older head (the same head would be a duplicate): the push
    ended it just now, and the next poll will say STALE. A verdict, a withdrawal
    or a closed PR ends the place.
    """
    if not last or last.get("place_run") is None:
        return {}
    if last["state"] in ACTIVE:
        ended = now
    elif last["state"] in ("stale", "conflicts", "lost") or (last["state"] == "failed" and last["failed_jobs"] is None):
        ended = last["state_at"]
    else:
        return {}
    if (now - ended > PLACE_GAP or now - last["place_since"] >= PLACE_LIFE
            or last["place_carries"] >= PLACE_CARRIES):
        return {}
    return {"place_run": last["place_run"], "place_since": last["place_since"],
            "place_carries": last["place_carries"] + 1}


def _decode(row: dict | None) -> dict | None:
    if row and isinstance(row.get("failed_jobs"), str):
        try:
            row["failed_jobs"] = json.loads(row["failed_jobs"])
        except ValueError:
            row["failed_jobs"] = []
    return row


# -- the engine ------------------------------------------------------------------------


class Lane:
    """Requests, observation, the shadow controller and the console's read models."""

    def __init__(self, store: LaneStore, config: dict | None = None, *, clock):
        self.store = store
        self.config = dict(DEFAULTS, **(config or {}))
        self.clock = clock
        self.state = store.config("controller") or None
        self.inputs: Inputs | None = None
        self.write_lock = threading.Lock()  # one request or leave at a time: check, label and record together
        self.control_lock = threading.Lock()  # one controller evaluation or operator re-arm at a time
        self.recorded_runs: set[int] = set()  # finished heavy runs already in lane_runs
        self.sampled_minute: int | None = None
        self.batches = None  # cifleet/lane_batch.Batches once a batch forge identity is configured

    def attach_batches(self, actions) -> None:
        from .lane_batch import Batches
        self.batches = Batches(self, actions)

    # settings and mode
    def settings(self) -> dict:
        return parse_settings(self.store.config("settings") or {})

    def mode(self) -> dict:
        return self.store.config("mode") or {"mode": "off", "paused": False, "by": None, "at": None}

    def set_mode(self, actor: str, mode: str | None = None, *, paused: bool | None = None,
                 reason: str = "") -> dict:
        now = int(self.clock())
        current = self.mode()
        if mode is not None and mode not in MODES:
            raise LaneError(400, f"mode must be one of {', '.join(MODES)}")
        new = dict(current, by=actor, at=now)
        if mode is not None:
            new["mode"] = mode
        if paused is not None:
            if not isinstance(paused, bool):
                raise LaneError(400, "paused must be true or false")
            new["paused"] = paused
        self.store.set_config("mode", new)
        kind = "mode_changed" if mode is not None and mode != current["mode"] else "pause_changed"
        what = f"{current['mode']}→{new['mode']}" if kind == "mode_changed" else ("paused" if new["paused"] else "resumed")
        self.store.event(now, kind, actor=actor, payload={"from": current, "to": new, "reason": reason[:300]})
        self.store.transition(now, "MODE" if kind == "mode_changed" else "PAUSE", what + (f" · {reason[:120]}" if reason else ""),
                              {}, actor)
        return new

    def set_settings(self, actor: str, values: dict) -> dict:
        now = int(self.clock())
        current = self.settings()
        new = parse_settings(values, current)
        changed = {k: [current[k], new[k]] for k in new if new[k] != current[k]}
        self.store.set_config("settings", {k: new[k] for k in new if new[k] != SETTINGS[k][0]})
        if changed:
            self.store.event(now, "settings_changed", actor=actor, payload={"changed": changed})
            self.store.transition(now, "SETTINGS", ", ".join(f"{k} {a}→{b}" for k, (a, b) in changed.items())[:300],
                                  {}, actor)
        return new

    # requests
    def request(self, *, actor: str, session: str | None, repo: str, pr: int, head: str, pull: dict,
                label_ops, now: int | None = None, ready: dict | None = None,
                solo: bool = False) -> tuple[dict, str]:
        """Record and start a request; (request, outcome). `label_ops(relabel)` adds the label.

        outcome: "started" (the label was added), "adopted" (a lane run already going
        on the head is the request's run), "queued" (it waits for a batch),
        "duplicate" (nothing changed) or "waiting" (nothing changed and nothing is
        recorded: the head cannot be labelled yet; the answer says why, and asking
        again later may start it).

        `pull` is the forge's live PR; `ready` is `readiness()` of the head as the
        forge has it now (None: label, with no floor). A request for a head that
        already passed, or one queued or running, is answered with that request
        and changes nothing (counted as a duplicate). A requested run already
        going on the head is adopted, never restarted, whether or not the label
        is still on the PR. Anything else adds the label once the head is ready.
        """
        with self.write_lock:
            return self._request(actor=actor, session=session, repo=repo, pr=pr, head=head, pull=pull,
                                 label_ops=label_ops, now=now, ready=ready, solo=solo)

    def _deferred(self, now: int, repo: str, pr: int, head: str, actor: str, session: str | None, reason: str) -> None:
        """Journal why a request waits, once per change of reason (a caller asks again every poll)."""
        last = self.store.events(repo=repo, pr=pr, limit=1)
        if last and last[0]["kind"] == "deferred" and last[0]["head"] == head \
                and last[0]["payload"].get("reason") == reason[:400]:
            return
        self.store.event(now, "deferred", repo=repo, pr=pr, head=head, actor=actor, session=session,
                         payload={"reason": reason[:400]})

    def _request(self, *, actor, session, repo, pr, head, pull, label_ops, now, ready, solo=False):
        now = int(now if now is not None else self.clock())
        check_request(repo, pr, head, session)
        if pull.get("state") not in (None, "open") or pull.get("merged"):
            raise LaneError(409, f"#{pr} is not open")
        live_head = (pull.get("head") or {}).get("sha")
        if live_head != head:
            raise LaneError(409, f"#{pr}'s head is {str(live_head)[:12]}, not {head[:12]}: request the current head")
        if pull.get("draft") or str(pull.get("title") or "").lower().startswith(("wip:", "[wip]")):
            raise LaneError(409, f"#{pr} is a draft: mark it ready first")
        previous = self.store.latest(repo, pr, head)
        no_run = self.settings()["no_run_minutes"] * 60
        if previous and previous["state"] == "requested" and previous.get("run_id") is None \
                and now - (previous.get("labelled_at") or previous["requested_at"]) >= no_run:
            self.store.update(previous["id"], {"state": "lost", "state_at": now,
                                               "reason": "no lane run started; requested again"})
            self.store.event(now, "lost", request=previous, payload={"reason": "no run; requested again"})
            previous = self.store.request(previous["id"])
        # A head that passed on a batch receipt may ask again: if land could not verify that
        # receipt, its own solo run is the way out (a solo pass is final).
        rerun_solo = bool(solo and previous and previous["state"] == "passed" and previous.get("batch_pass"))
        if previous and previous["state"] in ACTIVE + ("passed",) and not rerun_solo:
            backfill = {} if previous.get("head_ref") else {"head_ref": head_ref(pull)}
            self.store.update(previous["id"], {"duplicates": previous["duplicates"] + 1, **backfill})
            self.store.event(now, "duplicate_request", request=previous, actor=actor, session=session)
            return self.store.request(previous["id"]), "duplicate"
        labels = [label.get("name") for label in pull.get("labels") or [] if isinstance(label, dict)]
        ready = ready or {"action": "label", "floor": None, "run": None, "reason": ""}
        if ready.get("run") and self.store.one(
                "SELECT 1 FROM lane_requests WHERE repo=? AND pr=? AND head=? AND state='left' AND run_id=?",
                (repo, pr, head, ready["run"]["id"])):
            # `lane leave` cancelled that run; it can still read live for a few seconds. Never adopt
            # or wait for it: it ends without a verdict.
            ready = dict(ready, action="label", run=None, reason="")
        adopted = ready["action"] == "adopt"
        running = ready["run"]["id"] if adopted else None
        last = self.store.latest(repo, pr)
        # PRs whose last attempt ended STALE, CONFLICTS or FAILED go to the front of the batch queue.
        priority = 1 if last and last["state"] in ("stale", "conflicts", "failed") else 0
        place = kept_place(last, now)
        if running and not place:
            place = {"place_run": running, "place_since": now}
        # A PR whose last attempt failed runs alone next time (it would turn its batch red again).
        # A queued request labels nothing now; the batch side asks `readiness` when it labels.
        queued = (not adopted and not solo and self.batches is not None and self.batches.live()
                  and not (last and last["state"] == "failed"))
        if not adopted and not queued:
            if ready["action"] == "wait":
                self._deferred(now, repo, pr, head, actor, session, ready["reason"])
                return {"state": "waiting", "repo": repo, "pr": pr, "head": head, "reason": ready["reason"],
                        "line": f"lane: WAITING · #{pr} head {head[:10]} · {ready['reason']}"}, "waiting"
            label_ops(self.config["label"] in labels)
        attempts = self.store.one("SELECT COUNT(*) AS n FROM lane_requests WHERE repo=? AND pr=?", (repo, pr))["n"]
        row = self.store.insert({
            "repo": repo, "pr": pr, "head": head, "base": (pull.get("base") or {}).get("sha"),
            "head_ref": head_ref(pull),
            "actor": actor, "session": session, "requested_at": now, "state": "queued" if queued else "requested",
            "state_at": now, "attempt": attempts + 1, "priority": priority,
            "reason": ("queued for a batch" if queued else f"adopted: {ready['reason']}" if adopted
                       else "label added; waiting for the lane run to start"),
            "title": str(pull.get("title") or "")[:300], "run_floor": None if queued else ready["floor"],
            "run_id": running,
            "labelled_at": None if queued else now, **place,
        })
        self.store.event(now, "requested", request=row, payload={"attempt": row["attempt"], "base": row["base"],
                                                                 "adopted_run": running, "queued": queued,
                                                                 **({"place_run": row["place_run"]}
                                                                    if row["place_carries"] else {})})
        return row, "adopted" if adopted else "queued" if queued else "started"

    def leave(self, *, actor: str, repo: str, pr: int, label_ops) -> dict:
        """Withdraw a request; `label_ops(request)` removes the label and cancels its run."""
        with self.write_lock:
            now = int(self.clock())
            current = self.store.latest(repo, pr)
            if not current or current["state"] not in ACTIVE:
                raise LaneError(409, f"#{pr} has no queued or running lane request")
            label_ops(current)
            return self._left(current, actor, now)

    def _left(self, current: dict, actor: str, now: int) -> dict:
        self.store.update(current["id"], {"state": "left", "state_at": now, "reason": f"left by {actor}"})
        self.store.event(now, "left", request=current, actor=actor)
        return self.store.request(current["id"])

    # observation
    def observe(self, pulls: list[dict], snapshot: dict | None, now: int | None = None, *,
                repos: set | None = None, confirm_closed=None, confirm_head=None) -> None:
        """Advance requests from the collector's PR records, note heavy runs, run the controller.

        `repos`: the repositories whose PR list the refresh that produced `pulls`
        read in full; a request in any other repository has no evidence either
        way and is left as it is. `confirm_closed(repo, pr)` re-reads a PR that is
        missing from its list (a list cap, a retained list) before it is closed.
        `confirm_head(repo, pr)` verifies a head when the list disagrees or omits an open PR.
        """
        now = int(now if now is not None else self.clock())
        by_key = {(pull.get("repo"), pull.get("number")): pull for pull in pulls}
        verified_heads = {}
        watched = set(repos) if repos is not None else {pull.get("repo") for pull in pulls}
        for request in self.store.active():
            if request["repo"] not in watched:
                continue  # the repository's PR list was not read this time: no evidence either way
            key = (request["repo"], request["pr"])
            pull = by_key.get(key)
            if not request.get("head_ref") and pull and pull.get("head_ref") \
                    and pull.get("head_sha") == request["head"]:
                # A request from before head_ref was recorded learns its branch from the PR record.
                self.store.update(request["id"], {"head_ref": str(pull["head_ref"])[:255]})
                request = self.store.request(request["id"])
            change = observe(request, pull, self.config, now, self.settings()["no_run_minutes"] * 60)
            missing_unconfirmed = (change and change["state"] == "closed"
                                   and confirm_closed and not confirm_closed(*key))
            if confirm_head and (missing_unconfirmed or (change and change["state"] == "stale")):
                head = confirm_head(*key)
                verified_heads[key] = head
                if not head or head == request["head"]:
                    continue
                change = {"state": "stale", "reason": f"head moved to {head[:10]}"}
            elif missing_unconfirmed:
                continue
            if change:
                values = {k: v for k, v in change.items() if k in (
                    "state", "run_id", "run_index", "started_at", "finished_at", "failed_jobs", "reason", "unverified_since")}
                if change["state"] != request["state"]:
                    values["state_at"] = now
                with self.write_lock:
                    current = self.store.request(request["id"])
                    if current is None or current["state"] != request["state"]:
                        continue
                    if values.get("run_id"):
                        values.update(self._place_of_run(current, values["run_id"], pull, now))
                    self.store.update(request["id"], values)
                    if change["state"] != request["state"]:
                        self.store.event(now, change["state"], request=request,
                                         payload={k: v for k, v in change.items() if k != "state"})
                        if change["state"] == "passed":
                            self._note_flake(request, now)
        self._note_landed(by_key, watched, now, confirm_closed)
        self._control(snapshot, now)
        if self.batches is not None:
            # Requests, leaves and dissolves see a batch whole. Forge and git calls run under
            # this lock; a request waits for a batch build (seconds, longer on the first fetch).
            with self.write_lock:
                self.batches.step(by_key, watched, now, confirm_closed, verified_heads)
        self._note_runs(pulls)  # after the batch step, so a batch run is attributed to its node
        if self.batches is None or self.mode()["mode"] == "off":
            self._shadow(now)  # what batching would have done, while it does not run

    def _note_landed(self, by_key: dict, watched: set, now: int, confirm_closed) -> None:
        """A PR whose passed head left the open list landed (or was closed after passing)."""
        rows = self.store.rows("SELECT * FROM lane_requests WHERE state='passed' AND landed_at IS NULL AND state_at>=?",
                               (now - 7 * 86400,))
        for row in rows:
            if row["repo"] not in watched or (row["repo"], row["pr"]) in by_key:
                continue
            if confirm_closed and not confirm_closed(row["repo"], row["pr"]):
                continue
            self.store.update(row["id"], {"landed_at": now})
            self.store.event(now, "landed", request=row)

    def _note_flake(self, request: dict, now: int) -> None:
        earlier = self.store.one("SELECT * FROM lane_requests WHERE repo=? AND pr=? AND head=? AND state='failed' "
                                 "AND failed_jobs IS NOT NULL AND id<? ORDER BY id DESC LIMIT 1", (request["repo"], request["pr"], request["head"],
                                                                         request["id"]))
        if earlier:
            failed = _decode(earlier).get("failed_jobs") or []
            self.store.event(now, "flake", request=request, payload={"jobs": failed, "failed_request": earlier["id"]})

    def _note_runs(self, pulls: list[dict]) -> None:
        for pull in pulls:
            for run in pull.get("runs") or []:
                if run.get("workflow_id") != self.config["workflow"] or run.get("id") in self.recorded_runs:
                    continue
                jobs = (pull.get("jobs") or {}).get(run.get("id")) or []
                if not jobs or not heavy_run(run, jobs, self.config):
                    continue
                self.recorded_runs.add(run["id"])
                # A batch run is the batch's (its members share it); any other run is its request's.
                node = self.store.one("SELECT id FROM lane_batches WHERE run_id=?", (run["id"],)) \
                    if self.batches is not None else None
                request = None if node else self.store.one("SELECT id FROM lane_requests WHERE run_id=?", (run["id"],))
                self.store.note_run(run, repo=pull.get("repo"), pr=pull.get("number"), head=pull.get("head_sha"),
                                    request_id=request["id"] if request else None, batch_node=node["id"] if node else None,
                                    started=iso(run.get("started")) or iso(run.get("created")),
                                    finished=iso(run.get("stopped")), conclusion=run.get("status"))

    def _place_of_run(self, request: dict, run_id: int, pull: dict, now: int) -> dict:
        """The place columns that change now that the request's run is seen to be `run_id`; {} for none.

        Its first run starts a place, unless the request took one over. A newer run
        on the same head (the label added again on the forge) takes the place over
        as a new request would: one more carry, within the same limits, and none
        after a verdict.
        """
        replaced = request["run_id"]
        if replaced is None:
            return {} if request["place_run"] is not None else {
                "place_run": run_id, "place_since": request.get("labelled_at") or now}
        if run_id <= replaced:
            return {}
        run = next((run for run in pull.get("runs") or [] if run.get("id") == replaced), {})
        jobs = (pull.get("jobs") or {}).get(replaced) or []
        failed = sorted({job.get("name") for job in jobs if job.get("status") == "failure" and job.get("name")})
        green = any(job.get("name") == self.config["gate_job"] and job.get("status") == "success" for job in jobs)
        self.store.event(now, "run_replaced", request=request, payload={
            "run_id": replaced, "by": run_id, "status": run.get("status"), "failed_jobs": failed})
        verdict = green or run.get("status") == "failure"
        return (not verdict and kept_place(request, now)) or {
            "place_run": run_id, "place_since": now, "place_carries": 0}

    def places(self, now: int) -> dict[int, int]:
        """{run_id: place_run} of the unfinished runs whose jobs count from an earlier run of their PR.

        At most MAX_PLACES, oldest places first. A seat in a batch has no run of
        its own, so a batch run never has a place.
        """
        rows = self.store.rows("SELECT run_id, place_run FROM lane_requests WHERE state IN ('requested','running') "
                               "AND place_run>0 AND place_run<run_id AND place_since>? "
                               "ORDER BY place_run, run_id LIMIT ?", (now - PLACE_LIFE, MAX_PLACES))
        return {row["run_id"]: row["place_run"] for row in rows}

    # inputs and controller
    def lane_p50(self, now: int, settings: dict) -> int:
        rows = self.store.rows(f"SELECT started_at, finished_at FROM lane_requests WHERE {_VERDICT_SQL} "
                               "AND started_at IS NOT NULL AND finished_at>started_at AND finished_at>=?",
                               (now - 7 * 86400,))
        durations = [r["finished_at"] - r["started_at"] for r in rows]
        return int(statistics.median(durations)) if durations else settings["lane_p50_default_minutes"] * 60

    def gather_inputs(self, snapshot: dict | None, now: int, settings: dict) -> Inputs:
        p50 = self.lane_p50(now, settings)
        demand = self.store.one("SELECT COUNT(*) AS n FROM lane_requests WHERE requested_at>=?", (now - 3600,))["n"]
        # Evidence is never older than evidence_hours (the flake rate keeps its 7 days)
        # and starts after an operator's re-arm: they judged what came before fixed, so a
        # run that started before it does not count even if it finishes after.
        floor = self.evidence_floor() + 1
        finished = self.store.finished(settings["p_window"], now - settings["evidence_hours"] * 3600, floor)
        p_hat = (sum(r["state"] == "failed" for r in finished) / len(finished)) if finished else None
        week = self.store.rows("SELECT kind FROM lane_events WHERE at>=? AND kind IN ('passed','flake')",
                               (max(now - 7 * 86400, floor),))
        passes = sum(r["kind"] == "passed" for r in week)
        flakes = sum(r["kind"] == "flake" for r in week)
        flake_rate = (flakes / passes) if passes >= settings["min_outcomes"] else None
        suspect = suspect_main(self.store.rows(
            "SELECT pr, failed_jobs, state_at FROM lane_requests WHERE state='failed' AND state_at>=? "
            "AND COALESCE(started_at, state_at)>=?", (now - 7200, floor)),
            self.store.one("SELECT COUNT(*) AS n FROM lane_requests WHERE state='passed' AND state_at>=? "
                           "AND COALESCE(started_at, state_at)>=?", (now - 7200, floor))["n"])
        batch_suspect = self.store.config("batch_suspect")
        if not suspect and batch_suspect and batch_suspect["at"] >= max(now - 7200, floor) and not self.store.one(
                "SELECT 1 FROM lane_requests WHERE state='passed' AND batch_pass IS NULL AND state_at>?",
                (batch_suspect["at"],)):
            # Both halves of a batch failed the same job; clear once a solo run passes, or after 2 h.
            suspect = f"both halves of b-{batch_suspect['batch']} fail {', '.join(batch_suspect['jobs'])}"
        pools = (snapshot or {}).get("pools") or []
        wait = queue_wait(pools, p50, self.config["pool_workflows"])
        generated = (snapshot or {}).get("generated") or 0
        return Inputs(now=now, demand=demand, queue_wait=wait, lane_p50=p50, p_hat=p_hat, outcomes=len(finished),
                      flake_rate=flake_rate, suspect_main=suspect,
                      input_age=max(0, now - generated) if generated else 10 ** 6)

    def _control(self, snapshot: dict | None, now: int) -> None:
        with self.control_lock:
            self._evaluate(snapshot, now)

    def evidence_floor(self) -> int:
        """Outcomes at or before this time no longer count: the last operator re-arm."""
        return int((self.store.config("evidence_floor") or {}).get("at") or 0)

    def rearm(self, actor: str, reason: str) -> dict:
        """An operator ends a trip whose cause they fixed; journalled with who and why.

        Every outcome up to now stops counting toward p̂, the flake rate and suspect
        main, so the old evidence cannot trip the controller again; new failures
        trip it as usual once min_outcomes of them collect.
        """
        reason = " ".join(str(reason or "").split())[:300]
        if not reason:
            raise LaneError(400, "re-arm needs a reason: what fixed the cause of the trip")
        with self.control_lock:
            now = int(self.clock())
            previous = self.state or {}
            if previous.get("state") != "tripped":
                if previous.get("state") == "stale" and previous.get("resume") == "tripped":
                    raise LaneError(409, "collector inputs are stale: re-arm once they are fresh again")
                raise LaneError(409, f"batching is {previous.get('state') or 'idle'}, not tripped: nothing to re-arm")
            trip = previous.get("trip")
            self.store.set_config("evidence_floor", {"at": now, "by": actor, "reason": reason})
            line = f"re-armed by {actor}: {reason}"
            state = dict(previous, state="idle", since=now, reason=line, trip=None, clear_since=None, streak=0,
                         quiet_since=None, size=1,
                         explanation=f"{line} · outcomes before now no longer count toward p̂ or the flake rate")
            self.state = state
            self.store.set_config("controller", state)
            self.store.transition(now, "RE-ARM", f"{line} (was {trip})"[:300],
                                  signals_of(self.inputs) if self.inputs else {}, actor)
            self.store.event(now, "rearmed", actor=actor, payload={"trip": trip, "reason": reason})
            return {"state": "idle", "trip": trip, "by": actor, "at": now, "reason": reason}

    def _evaluate(self, snapshot: dict | None, now: int) -> None:
        settings = self.settings()
        mode = self.mode()["mode"]
        inputs = self.gather_inputs(snapshot, now, settings)
        previous = self.state
        state = evaluate(previous, inputs, settings, mode)
        self.inputs = inputs
        if previous is None or state["state"] != previous.get("state"):
            kind = {"engaged": "ENGAGE", "idle": "DISENGAGE" if previous and previous.get("state") == "engaged"
                    else "RE-ARM" if previous and previous.get("state") == "tripped" else "IDLE",
                    "tripped": "TRIP", "stale": "STALE"}[state["state"]]
            self.store.transition(now, kind, state.get("reason") or "", signals_of(inputs))
            self.store.event(now, "transition", payload={"to": state["state"], "reason": state.get("reason")})
        elif previous and state.get("size") != previous.get("size") and state["state"] == "engaged":
            self.store.transition(now, f"SIZE {previous.get('size')}→{state['size']}", "p̂ moved", signals_of(inputs))
        changed = state != self.state
        self.state = state
        if changed:
            self.store.set_config("controller", state)
        if now // 60 != self.sampled_minute:
            self.sampled_minute = now // 60
            self.store.sample(now // 60, inputs.to_dict(), {k: state.get(k) for k in ("state", "size", "explanation")})

    # shadow batching
    def _shadow(self, now: int) -> None:
        """Form the batches Auto would have departed, and settle them on the real outcomes."""
        settings = self.settings()
        engaged = (self.state or {}).get("state") == "engaged" and not self.mode().get("paused")
        if engaged and settings["shadow"]:
            p50 = self.inputs.lane_p50 if self.inputs else settings["lane_p50_default_minutes"] * 60
            open_batches = self.store.shadow_batches(5, open_only=True)
            busy_until = max((b["departed"] + p50 * max(1, b.get("wall") or 1) for b in open_batches
                              if b["departed"]), default=0)
            waiting = self.store.rows("SELECT * FROM lane_requests WHERE shadow_batch IS NULL AND state IN "
                                      "('requested','running') AND requested_at>=? ORDER BY id", (now - 2 * 3600,))
            size = max(1, (self.state or {}).get("size") or 1)
            if len(waiting) >= 2 and now >= busy_until:
                members = waiting[:size]
                cursor = self.store.execute("INSERT INTO lane_shadow(formed, departed, members) VALUES (?,?,?)",
                                            (now, now, json.dumps([m["id"] for m in members])))
                for member in members:
                    self.store.update(member["id"], {"shadow_batch": cursor.lastrowid})
                self.store.event(now, "shadow_departed", payload={"batch": cursor.lastrowid,
                                                                  "prs": [m["pr"] for m in members]})
        for batch in self.store.shadow_batches(20, open_only=True):
            requests = [self.store.request(i) for i in batch["members"]]
            if any(r is None or r["state"] in ACTIVE for r in requests):
                continue
            # A seat whose head moved, left or closed rides in the root run only: nobody
            # verifies a stale head alone, so it never adds a split or a single-PR run.
            members = [{"pr": r["pr"], "red": r["state"] == "failed", "state": r["state"], "id": r["id"]}
                       for r in requests if r["state"] not in WASTED]
            tree = split_tree(members) if members else {"label": "root", "prs": [], "red": False, "run": True,
                                                        "children": []}
            tree["wasted"] = [r["pr"] for r in requests if r["state"] in WASTED]
            runs = tree_runs(tree)
            solo = sum(r["state"] in ("passed", "failed", "lost") for r in requests)
            outcome = {"passed": sum(r["state"] == "passed" for r in requests),
                       "failed": sum(r["state"] == "failed" for r in requests),
                       "wasted": sum(r["state"] in WASTED for r in requests),
                       "lost": sum(r["state"] == "lost" for r in requests)}
            self.store.execute("UPDATE lane_shadow SET settled=?, runs=?, solo=?, outcome=?, tree=?, wall=? WHERE id=?",
                               (now, runs, solo, json.dumps(outcome), json.dumps(tree), tree_depth(tree), batch["id"]))
            self.store.event(now, "shadow_settled", payload={"batch": batch["id"], "runs": runs, "solo": solo})

    # incidents for the operations inbox
    def incident_observations(self, previous: list[dict], now: int, forge_identity: str = "unknown",
                              healthy: bool = True) -> list:
        """Lane conditions worth an operator's attention; none of them blocks the lane.

        Before the first observation, or while observation fails, the open
        incidents are reported unknown, never cleared.
        """
        from .operations import IncidentObservation

        out = {}
        inputs = self.inputs
        if inputs is None or not healthy:
            return [IncidentObservation(old["kind"], old["scope"], old["resource"]["subject"], old["resource"], "unknown",
                                        quality="unknown", severity=old.get("severity", "info"), detector_version="lane-1")
                    for old in previous]

        def present(kind, subject, severity, evidence):
            observation = IncidentObservation(kind, {"forge": forge_identity}, subject,
                                              {"subject": subject, "owning_tool": "lane"}, "present",
                                              severity=severity, detector_version="lane-1", evidence=evidence)
            out[observation.fingerprint] = observation

        if inputs and inputs.suspect_main:
            present(SUSPECT_MAIN_KIND, "main", "warn", {"meaning": inputs.suspect_main,
                                                        "effect": "batching tripped; requests run solo"})
        settings = self.settings()
        flakes = {}
        for event in self.store.events(kinds=("flake",), limit=500):
            if event["at"] >= now - 30 * 86400:
                for job in event["payload"].get("jobs") or ["(unknown job)"]:
                    flakes[job] = flakes.get(job, 0) + 1
        for job, count in flakes.items():
            if count >= settings["ledger_flakes"]:
                present(FLAKE_KIND, job[:200], "info", {"flakes_30d": count,
                                                        "meaning": f"{job} failed then passed on the same head {count}× in 30 days"})
        for session, stale in self.churn(now).items():
            present(CHURN_KIND, session[:200], "info", {"stale_seats_24h": stale,
                                                        "meaning": f"session {session}: {stale} heads went stale after a request in 24 h"})
        result = list(out.values())
        for old in previous:
            if old["fingerprint"] not in out:
                result.append(IncidentObservation(old["kind"], old["scope"], old["resource"]["subject"], old["resource"],
                                                  "absent", severity=old.get("severity", "info"), detector_version="lane-1",
                                                  clear_reason="lane_condition_cleared"))
        return result

    def churn(self, now: int, threshold: int = 3) -> dict:
        rows = self.store.rows("SELECT session, COUNT(*) AS n FROM lane_requests WHERE state='stale' AND state_at>=? "
                               "AND session IS NOT NULL GROUP BY session", (now - 86400,))
        return {r["session"]: r["n"] for r in rows if r["n"] >= threshold}

    # read models ------------------------------------------------------------------
    def pr_state(self, repo: str, pr: int, head: str | None = None) -> dict:
        """What `why --pr` and `lane wait` say about one PR."""
        request = self.store.latest(repo, pr, head) if head else self.store.latest(repo, pr)
        deferred = self.deferred(repo, pr, head)
        if deferred and (request is None or request["state"] not in ACTIVE + ("passed",)
                         or request["head"] != deferred["head"]) \
                and deferred["at"] >= (request or {}).get("state_at", 0):
            # Asked for after its last request settled, and not labelled yet: say why.
            reason = deferred["payload"].get("reason") or ""
            return {"state": "waiting", "repo": repo, "pr": pr, "head": deferred["head"], "reason": reason,
                    "since": deferred["at"], "exit": None,
                    "line": f"lane: WAITING · #{pr} head {deferred['head'][:10]} · {reason}"}
        if request is None:
            return {"state": "none", "repo": repo, "pr": pr,
                    "line": f"lane: #{pr} has no lane request; `ci-fleet lane request --pr {pr} --head SHA` when it is ready"}
        return dict(public(request), line=pr_line(request), exit=EXIT.get(request["state"]))

    def deferred(self, repo: str, pr: int, head: str | None) -> dict | None:
        """The newest `deferred` event for this head (any head when None): why a request was last not labelled."""
        sql, args = "SELECT * FROM lane_events WHERE repo=? AND pr=? AND kind='deferred'", [repo, pr]
        if head:
            sql, args = sql + " AND head=?", args + [head]
        row = self.store.one(sql + " ORDER BY seq DESC LIMIT 1", args)
        if row:
            row["payload"] = json.loads(row["payload"] or "{}")
        return row

    def overview(self, now: int | None = None) -> dict:
        now = int(now if now is not None else self.clock())
        settings = self.settings()
        mode = self.mode()
        state = self.state or {"state": "idle", "explanation": "no evaluation yet"}
        inputs = self.inputs.to_dict() if self.inputs else None
        return {
            "schema_version": 1, "now": now, "mode": mode, "controller": state, "inputs": inputs,
            "settings": settings, "kpis": self.kpis(now), "rearm": self.store.config("evidence_floor"),
            "active": [public(r) for r in self.store.active()],
            "shadow_open": self.store.shadow_batches(5, open_only=True),
            "last24h": self.hourly(now),
            "config": {k: self.config[k] for k in ("label", "workflow", "gate_job")},
            "built": {"batch_execution": self.batches is not None,
                      "why": None if self.batches is not None else
                      "no batch forge identity is configured (lane.bot_token_file): requests run solo"},
            "batches": self.batches.recent(10) if self.batches is not None else [],
            "batch_counts": self.batches.counts(now - 86400) if self.batches is not None else {},
        }

    def kpis(self, now: int) -> dict:
        week = now - 7 * 86400
        runs = self.store.runs_since(week)
        landed = self.store.one("SELECT COUNT(DISTINCT repo || '#' || pr) AS n FROM lane_requests "
                                "WHERE landed_at>=?", (week,))["n"]
        passed_prs = self.store.one("SELECT COUNT(DISTINCT repo || '#' || pr) AS n FROM lane_requests "
                                    "WHERE state='passed' AND state_at>=?", (week,))["n"]
        settled = [b for b in self.store.shadow_batches(500) if b["settled"] and b["settled"] >= now - 86400]
        shadow_runs = sum(b["runs"] or 0 for b in settled)
        shadow_solo = sum(b["solo"] or 0 for b in settled)
        requests = self.store.since(now - 86400)
        wasted = sum(r["state"] in WASTED for r in requests)
        verdicts = [r for r in self.store.since(week) if r["finished_at"]
                    and (r["state"] == "passed" or (r["state"] == "failed" and r["failed_jobs"] is not None))]
        waits = sorted(r["finished_at"] - r["requested_at"] for r in verdicts)
        return {
            "heavy_runs": len(runs),
            "unrequested_runs": sum(r["request_id"] is None and r.get("batch_node") is None for r in runs),
            "batch_runs": sum(r.get("batch_node") is not None for r in runs),
            "passed_prs": passed_prs, "landed_prs": landed,
            # Runs in the window over PRs that landed in it: the number before the requested lane was about 4.3.
            "runs_per_merged_pr": round(len(runs) / landed, 2) if landed else None,
            "runs_per_passed_pr": round(len(runs) / passed_prs, 2) if passed_prs else None,
            "shadow_runs": shadow_runs, "shadow_solo": shadow_solo,
            "shadow_runs_per_verdict": round(shadow_runs / shadow_solo, 2) if shadow_solo else None,
            "shadow_saved": shadow_solo - shadow_runs,
            "verdict_p90": waits[int(len(waits) * 0.9)] if waits else None,
            "wasted_24h": wasted, "requests_24h": len(requests),
            "wasted_share": round(wasted / len(requests), 3) if requests else None,
            "needs_you": 0,
        }

    def hourly(self, now: int) -> list[dict]:
        """Per hour for 24 h: requests, whether batching was engaged, shadow runs saved."""
        start = (now // 3600 - 23) * 3600
        hours = [{"hour": start + i * 3600, "requests": 0, "engaged": 0, "saved": 0} for i in range(24)]
        for r in self.store.since(start):
            hours[min(23, (r["requested_at"] - start) // 3600)]["requests"] += 1
        for sample in self.store.samples(start // 60):
            if sample["state"].get("state") == "engaged":
                hours[min(23, (sample["minute"] * 60 - start) // 3600)]["engaged"] += 1
        for batch in self.store.shadow_batches(500):
            if batch["settled"] and batch["settled"] >= start:
                hours[min(23, (batch["settled"] - start) // 3600)]["saved"] += (batch["solo"] or 0) - (batch["runs"] or 0)
        return hours

    def queue(self) -> list[dict]:
        rows = []
        for r in self.store.active():
            attempts = self.store.one("SELECT COUNT(*) AS n FROM lane_requests WHERE repo=? AND pr=?",
                                      (r["repo"], r["pr"]))["n"]
            rows.append(dict(public(r), attempts=attempts))
        return rows

    def sessions(self, now: int) -> list[dict]:
        week = now - 7 * 86400
        out = {}
        for r in self.store.since(week):
            key = r["session"] or r["actor"] or "unknown"
            row = out.setdefault(key, {"session": key, "actor": r["actor"], "prs": set(), "requests": 0, "stale": 0,
                                       "duplicates": 0, "passed": set(), "runs": 0})
            row["prs"].add((r["repo"], r["pr"]))
            row["requests"] += 1
            row["stale"] += r["state"] == "stale"
            row["duplicates"] += r["duplicates"]
            if r["state"] == "passed":
                row["passed"].add((r["repo"], r["pr"]))
            row["runs"] += r["run_id"] is not None
        rows = []
        for row in out.values():
            prs = len(row["prs"])
            rows.append({"session": row["session"], "actor": row["actor"], "prs": prs, "requests": row["requests"],
                         "attempts_per_pr": round(row["requests"] / prs, 2) if prs else None,
                         "stale": row["stale"], "duplicates": row["duplicates"],
                         "runs_per_passed_pr": round(row["runs"] / len(row["passed"]), 2) if row["passed"] else None})
        rows.sort(key=lambda r: (-(r["stale"] + r["duplicates"]), -r["requests"]))
        return rows

    def history(self, now: int) -> dict:
        days = []
        for i in range(7):
            start = (now // 86400 - 6 + i) * 86400
            end = start + 86400
            runs = [r for r in self.store.runs_since(start) if (r["started_at"] or 0) < end]
            verdicts = self.store.rows(f"SELECT state FROM lane_requests WHERE {_VERDICT_SQL} "
                                       "AND state_at>=? AND state_at<?", (start, end))
            batches = [b for b in self.store.shadow_batches(500) if b["settled"] and start <= b["settled"] < end]
            engaged = self.store.one("SELECT COUNT(*) AS n FROM lane_samples WHERE minute>=? AND minute<? AND "
                                     "json_extract(state,'$.state')='engaged'", (start // 60, end // 60))["n"]
            days.append({"day": start, "runs": len(runs), "verdicts": len(verdicts),
                         "passed": sum(v["state"] == "passed" for v in verdicts),
                         "shadow_runs": sum(b["runs"] or 0 for b in batches),
                         "shadow_solo": sum(b["solo"] or 0 for b in batches), "engaged_minutes": engaged})
        return {"days": days, "batches": self.store.shadow_batches(50)}

    def flakes(self, now: int) -> list[dict]:
        settings = self.settings()
        ledger = {}
        for event in self.store.events(kinds=("flake",), limit=2000):
            if event["at"] < now - 30 * 86400:
                continue
            for job in event["payload"].get("jobs") or ["(unknown job)"]:
                entry = ledger.setdefault(job, {"job": job, "count": 0, "last": 0, "prs": set()})
                entry["count"] += 1
                entry["last"] = max(entry["last"], event["at"])
                entry["prs"].add(event["pr"])
        rows = [dict(e, prs=sorted(e["prs"]), eligible=e["count"] >= settings["ledger_flakes"]) for e in ledger.values()]
        rows.sort(key=lambda e: (-e["count"], -e["last"]))
        return rows

    def controller_log(self, limit=100) -> list[dict]:
        return self.store.transitions(limit)

    def replay(self, values: dict, now: int | None = None) -> dict:
        """The last 7 days' recorded inputs through the controller with `values` instead."""
        now = int(now if now is not None else self.clock())
        settings = parse_settings(values, self.settings())
        mode = self.mode()["mode"]
        samples = self.store.samples((now - 7 * 86400) // 60)
        # Operator re-arms are replayed as they happened. Samples hold p̂ as it was
        # measured, so a different evidence_hours does not change the replay.
        rearms = sorted(t["at"] for t in self.store.transitions(1000) if t["kind"] == "RE-ARM" and t["actor"])
        state, engages, trips, engaged_minutes, last = None, 0, 0, 0, None
        for sample in samples:
            inputs = Inputs(**{k: sample["inputs"].get(k) for k in Inputs.__dataclass_fields__})
            while rearms and rearms[0] <= inputs.now:
                at = rearms.pop(0)
                if state and state["state"] == "tripped":
                    state = dict(state, state="idle", since=at, trip=None, clear_since=None, streak=0, quiet_since=None)
            state = evaluate(state, inputs, settings, "auto" if mode == "off" else mode)
            if state["state"] != last:
                engages += state["state"] == "engaged"
                trips += state["state"] == "tripped"
                last = state["state"]
            engaged_minutes += state["state"] == "engaged"
        p = samples[-1]["inputs"].get("p_hat") if samples else None
        size = size_for(p, settings)
        p = p or 0.0
        requests = self.store.since(now - 7 * 86400)
        engaged_share = engaged_minutes / max(1, len(samples))
        boarded = int(len(requests) * engaged_share)
        runs = round(boarded * (expected_runs_per_pr(size, p) if size > 1 else 1.0) + (len(requests) - boarded))
        return {"samples": len(samples), "engages": engages, "trips": trips, "engaged_minutes": engaged_minutes,
                "requests": len(requests), "predicted_runs": runs, "size": size,
                "runs_per_verdict": round(runs / len(requests), 2) if requests else None}

    def metrics(self, now: int | None = None) -> dict:
        now = int(now if now is not None else self.clock())
        kpis = self.kpis(now)
        state = self.state or {}
        mode = self.mode()
        inputs = self.inputs
        counts = {}
        for row in self.store.rows("SELECT kind, COUNT(*) AS n FROM lane_events GROUP BY kind"):
            counts[row["kind"]] = row["n"]
        transitions = {}
        for row in self.store.rows("SELECT kind, COUNT(*) AS n FROM lane_transitions GROUP BY kind"):
            kind = row["kind"].split(" ")[0]
            transitions[kind] = transitions.get(kind, 0) + row["n"]
        runs = {}
        for row in self.store.rows("SELECT conclusion, request_id IS NOT NULL AS requested, COUNT(*) AS n "
                                   "FROM lane_runs GROUP BY conclusion, requested"):
            runs[(row["conclusion"] or "running", "requested" if row["requested"] else "unrequested")] = row["n"]
        attempts = [r["n"] for r in self.store.rows("SELECT COUNT(*) AS n FROM lane_requests WHERE requested_at>=? "
                                                    "GROUP BY repo, pr", (now - 7 * 86400,))]
        wasted = {r["state"]: r["n"] for r in self.store.rows(
            "SELECT state, COUNT(*) AS n FROM lane_requests WHERE state IN ('stale','left','closed') AND "
            "requested_at>=? GROUP BY state", (now - 7 * 86400,))}
        return {"kpis": kpis, "mode": mode["mode"], "paused": mode.get("paused"), "state": state.get("state", "idle"),
                "size": state.get("size") or 1, "inputs": inputs.to_dict() if inputs else {},
                "events": counts, "transitions": transitions, "runs": runs, "attempts": attempts,
                "wasted": wasted, "batches": self.batches.counts(now - 86400) if self.batches is not None else {}}


SUSPECT_MAIN_KIND = "lane_suspect_main"
FLAKE_KIND = "lane_flake"
CHURN_KIND = "lane_churn"
KINDS = (SUSPECT_MAIN_KIND, FLAKE_KIND, CHURN_KIND)


def suspect_main(failed: list[dict], passed: int) -> str | None:
    """A job failing on three or more different PRs within two hours while none passed."""
    if passed:
        return None
    prs_by_job: dict[str, set] = {}
    for row in failed:
        jobs = row["failed_jobs"]
        if isinstance(jobs, str):
            try:
                jobs = json.loads(jobs)
            except ValueError:
                jobs = []
        for job in jobs or []:
            prs_by_job.setdefault(job, set()).add(row["pr"])
    worst = max(prs_by_job.items(), key=lambda item: len(item[1]), default=None)
    if worst and len(worst[1]) >= 3:
        return f"{worst[0]} failed on {len(worst[1])} PRs in 2 h and nothing passed"
    return None


def signals_of(inputs: Inputs) -> dict:
    return {"demand": inputs.demand, "queue_wait": inputs.queue_wait, "lane_p50": inputs.lane_p50,
            "p_hat": None if inputs.p_hat is None else round(inputs.p_hat, 3), "outcomes": inputs.outcomes,
            "flake_rate": None if inputs.flake_rate is None else round(inputs.flake_rate, 3),
            "suspect_main": inputs.suspect_main, "input_age": inputs.input_age}


def public(request: dict) -> dict:
    keep = ("id", "repo", "pr", "head", "base", "actor", "session", "requested_at", "state", "state_at", "run_id",
            "run_index", "started_at", "finished_at", "failed_jobs", "attempt", "reason", "duplicates", "title",
            "shadow_batch", "batch_id", "priority", "batch_pass", "head_ref")
    return {k: request.get(k) for k in keep}


def head_ref(pull: dict) -> str | None:
    """The live forge PR's head branch, as a lane request records it."""
    return str((pull.get("head") or {}).get("ref") or "")[:255] or None


def promotion(head_ref) -> bool:
    """Whether a head branch is an effort promotion: `effort/<project>` or
    `integration/<project>-into-main`, classified as plurx's `scripts/land`
    does (validation/landing.py `promotion_branch`). Its land also needs the
    ci.yml exact-tree qualification receipt, which the lane does not run."""
    ref = str(head_ref or "")
    return ((ref.startswith("effort/") and len(ref) > len("effort/"))
            or (ref.startswith("integration/") and ref.endswith("-into-main")
                and len(ref) > len("integration/-into-main")))


def passed_line(request: dict, run: str, head: str) -> str:
    land = f"scripts/land {request['pr']} --head {request['head']}"
    if promotion(request.get("head_ref")):
        return (f"PASSED{run} · head {head} · lane green, but an effort promotion also needs its ci.yml "
                f"qualification receipt: dispatch ci.yml for this head and main, then {land} "
                f"--qualification-run <run> (plurx docs/ci/REQUESTED-LANE.md, Effort promotions)")
    return f"PASSED{run} · head {head} · merge it ({land})"


def pr_line(request: dict) -> str:
    state = request["state"]
    head = request["head"][:10]
    run = f" · run {request['run_index'] or request['run_id']}" if request.get("run_id") else ""
    words = {
        "requested": f"QUEUED · head {head} · waiting for the lane run to start",
        "queued": f"QUEUED_BATCH · head {head} · " + (
            request.get("reason") if request.get("reason") not in (None, "", "queued for a batch")
            else "waiting for a batch to depart"),
        "boarded": f"BOARDED · head {head} · {request.get('reason') or ''}",
        "conflicts": f"CONFLICTS · head {head} · {request.get('reason') or ''}",
        "running": f"RUNNING_SOLO{run} · head {head}",
        "passed": passed_line(request, run, head),
        "failed": f"FAILED{run} · head {head} · {request.get('reason') or ''} · fix, then request again "
                  f"(passed tests and crates are adopted, only the rest reruns)",
        "stale": f"STALE · head {head} moved after the request · request the new head",
        "lost": f"LOST{run} · {request.get('reason') or ''} · request again",
        "left": "LEFT · the request was withdrawn",
        "closed": "CLOSED · the PR is no longer open",
    }
    return "lane: " + words.get(state, state.upper())


def check_request(repo: str, pr, head: str, session) -> None:
    if not isinstance(repo, str) or not REPO.fullmatch(repo):
        raise LaneError(400, "repo must be owner/name")
    if isinstance(pr, bool) or not isinstance(pr, int) or pr <= 0:
        raise LaneError(400, "pr must be a PR number")
    if not isinstance(head, str) or not SHA.fullmatch(head):
        raise LaneError(400, "head must be the full 40-character head SHA")
    if session is not None and (not isinstance(session, str) or not SESSION.fullmatch(session)):
        raise LaneError(400, "session must be a short identifier (letters, digits and _.:@/-)")
