"""ci-fleetd: poll the forge, take agent reports, serve the console and API.

One process, standard library only. A poll thread refreshes the forge state
every POLL_SECONDS and rebuilds the snapshot; an HTTP server answers the
console, the CLI, Prometheus and agents from the last snapshot. Controls go to
the tool that owns each resource: the forge (cancel a run in its repository,
delete a stale registration at its scope) or the agent on the runner's host
(drain, resume, start a VM), which in turn drives the runner watchdog or the
Apple standby controller.

The runners belong to an organization and serve several repositories
(docs/INSTALL.md, "Watched repositories"): the roster and the queue are read
org-wide, runs and tasks from each watched repository.
"""

from __future__ import annotations

import argparse
import contextvars
import dataclasses
import gzip
import hashlib
import http.server
import ipaddress
import json
import mimetypes
import os
from collections import Counter
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import stat
import sys
import threading
import time
import traceback
import urllib.parse
from concurrent.futures import Executor, Future, ThreadPoolExecutor, wait as wait_for

from .runner_fleet import IMPLICIT, load_roster, parse_workflow

from . import action_protocol, attention, effort_links, explain, failures, fleet, job_stats, metrics, operations, operations_detectors, prs, scheduler_plane
from . import access, access_api, activity_match, artifact_storage, catalog, claim_pauses, claims, claims_api, controller_api, devices, lane as lane_mod, overflow_view, service_state, journal_view
from . import compile_cli, compile_guard, releases, runner_tiers
from .recovery import Recovery, PICKUP_KIND
from .recovery_contracts import RecoveryRegistry
from .operations_store import OperationsCapacityError, OperationsError
from .operations_journal import ActionConflict, MAX_UNRESOLVED, UNRESOLVED_HIGH
from .operations_api import APIError, OperationsAPI, reconcile as reconcile_action
from .forgejo import (LOG_HEAD_BYTES, PAGE_SIZE, PR_REQUEST_DEADLINE, Forgejo, ForgejoError, LogGone,
                      parse_runner_line)
from .scheduler_plane import JOB_ACTIONS, MAX_BODY as SCHEDULER_MAX_BODY, SchedulerConflict, SchedulerInbox, validate_command
from .store import FAILURE_ROWS, FINISHED, FINISHED_PAGE_SIZE, Store

POLL_SECONDS = fleet.POLL_SECONDS
# Commit-keyed job sizes the controller asked for; each answer is immutable.
JOB_SIZE_CACHE = 512
WAIT_CHECKPOINT_KEY = "queue_wait_checkpoint_v1"
WAIT_CHECKPOINT_FENCE_KEY = "queue_wait_checkpoint_fence_v1"
WAIT_CHECKPOINT_ROWS = 1024
WAIT_CHECKPOINT_BYTES = 384 << 10
WAIT_CHECKPOINT_HEARTBEAT = 30
WAIT_CHECKPOINT_MAX_GAP = 300
DIRECT_USAGE_SECONDS = 60  # a guest agent reports every few seconds; a minute without one ends it
RUNNER_USAGE_STALE = 25  # seconds: an older runner-level reading is not credited to a task
START_SLACK = 5  # seconds of clock difference allowed between a reading and its task's start
TASK_SECONDS = 30
PR_SECONDS = 30  # open PRs, their head runs and commit statuses, per watched repository
PR_SLICE_SECONDS = 1.5  # yield optional enrichment to the next core poll
PR_HEAD_CONFIRM_SECONDS = 0.5  # reserve part of that budget for active lane decisions
PR_SETTLED_SECONDS = 300  # a PR whose head runs are all concluded: its runs and statuses re-read this often
PR_RETRY_SECONDS = 60  # failed repository PR-list requests, independent of healthy repositories
PR_RETRY_MAX = 300
PR_PAGES = 4  # open PRs per repository read: PR_PAGES x PAGE_SIZE, most recently updated first
SOURCE_SECONDS = 600
CATALOG_ACTOR = "ci-fleet collector"  # who a catalog sync that follows the branch head is recorded as
STATS_SECONDS = 60
MAINTAIN_SECONDS = 3600
BACKFILL_DAYS = 90
BACKFILL_EVERY = 3  # polls between backfill steps
BACKFILL_RUNS = 5  # runs per history step
BACKFILL_PLACEMENTS = 3  # job-log placements per step; a step is <= 9 calls every 15 s
REPAIR_RUNS = 3  # runs re-read per backfill step to bound stops recorded before 2026-11-11 (store.suspect_runs)
FAILURE_LOGS = 3  # failed-job logs read and classified per poll: history fills at 36 a minute
# Of a log, from its start. The collector runs under MemoryMax=300M and a log holding one emoji
# costs four bytes a character once decoded, so 8 MiB read is about 40 MiB held for a moment
# (the bytes and the text together).
# The largest log seen on the lab forge was 4.3 MB; a longer one is recorded as not read to its end.
FAILURE_LOG_BYTES = 8 << 20
FAILURE_DAYS = 14  # failed jobs older than this at first start are not read back
FAILURE_RECENT = 100  # newest ledger rows returned beside the per-cause summary
JOB_STATS_SECONDS = 60  # a Jobs › Stats view is served this long before the window is read again
JOB_STATS_VIEWS = 16  # (days, repository, time zone) views kept
FAILURE_SETTLE = 600  # seconds after a job stops before "the forge has no log" is believed: it may not be written yet
FAILURE_RETRY = 60  # seconds before a log that could not be read is asked for again, doubled per miss
FAILURE_RETRY_MAX = 3600
AGENT_STALE = 60
GZIP_MIN_BYTES = 1024  # a JSON body smaller than this is sent as it is
OPERATOR_CACHE = 300
REPOS_RETRY = 60  # a queued job from a repository the org listing did not name: re-list at most this often
RUN_RETRY = 60  # a queued job's run that could not be read is tried again after this long
LOG_RETRY = 60  # a running job whose log could not be read (its placement) is tried again after this long
# The first retry comes sooner: a runner sends the log's first line only with its second report, one
# `report_interval` after it took the job (5 s on the VMs), so a poll can well come before it.
FIRST_LOG_RETRY = 10
ERROR_TTL = 2 * SOURCE_SECONDS  # a repository's error is shown this long unless its source succeeds sooner
BACKFILL_BACKOFF = 60  # seconds, doubled per consecutive history failure of one repository
BACKFILL_BACKOFF_MAX = 6 * 3600
WORKFLOW_DIRS = (".forgejo/workflows", ".github/workflows")  # Forgejo reads the first that exists
AUTO = ("auto", "*")
CONCLUDED_JOBS_SECONDS = 60
# A live run's jobs are read again when its rows in the queue listing change, and at least this
# often. Every poll reads that listing, and a job that is placed, finishes or becomes ready
# changes it; reading every live run at every poll was 877 requests in five minutes (2026-12-22).
LIVE_JOBS_SECONDS = 30
# Once a read at least LIVE_JOBS_SECONDS after the last queue change has seen the run, only a change the
# queue never lists is left to miss: a blocked job that Forgejo skips or cancels later than that, while
# the run's waiting and running jobs all stay as they are.
SETTLED_JOBS_SECONDS = 120
# A finished run's jobs, all finished themselves, change only when the run is run again, which changes its
# record. A run on a PR's head, whose record every PR refresh reads, keeps its jobs this long.
FINISHED_JOBS_SECONDS = 1800
# Run-job reads in flight at once. Each is one forge round trip, about a second while the forge
# shares a busy host; read one after another, a qualification's sixteen live runs alone outlast
# the snapshot's 3 * POLL_SECONDS freshness. The bound keeps the forge's added concurrency small.
RUN_JOBS_WORKERS = 4
AUDIT_RECEIPTS = 200  # audit rows searched for an agent's answer to a pause still standing
COMMAND_TTL = 60  # a control not picked up by its agent in this long is dropped and audited
UI = Path(__file__).resolve().parent.parent / "ui"


def qualify(repo: str, org: str) -> str:
    """`plurx` -> `example/api`; a name with an owner is kept."""
    repo = str(repo).strip().strip("/")
    return repo if "/" in repo else f"{org}/{repo}"


def watched_repos(config: dict, org: str, listing: list[dict] | None) -> list[str]:
    """The repositories whose runs, tasks and workflows are read; the home repository first.

    `repos` in the config is a list of names, or "auto" (the default): every
    repository in the org listing with Actions enabled that is not archived.
    The home repository (`repo`) is always watched.
    """
    wanted = config.get("repos", "auto")
    if wanted is None or (isinstance(wanted, str) and wanted in AUTO):
        names = [repo["full_name"] for repo in listing or []
                 if repo.get("has_actions") and not repo.get("archived") and repo.get("full_name")]
    elif isinstance(wanted, str):
        names = [qualify(wanted, org)]
    else:
        names = [qualify(name, org) for name in wanted]
    home = config.get("repo")
    if home and home not in names:
        names.append(home)
    return sorted(set(names), key=lambda name: (name != home, name))


JOB_START = re.compile(r"(?m)^  ([A-Za-z0-9_-]+):\s*$")
EXPRESSION_RUNS_ON = re.compile(r"(?m)^    runs-on: \$\{\{(.*)\}\}\s*$")
JSON_LITERAL = re.compile(r"'(\[[^'\]]*\])'")


def expression_label_sets(block: str) -> list[tuple[str, ...]]:
    """Self-hosted label sets a `runs-on: ${{ fromJSON(... '["self-hosted", ...]') }}` can pick.

    curator, runner and swarmdeck choose GitHub-hosted or the lab pool this
    way; plurx's parser (runner_fleet.py, kept in step with plurx) reads only
    literal arrays, so the sets these expressions name are read here.
    """
    sets = []
    for expression in EXPRESSION_RUNS_ON.findall(block):
        for literal in JSON_LITERAL.findall(expression):
            try:
                labels = tuple(json.loads(literal))
            except ValueError:
                continue
            if IMPLICIT in labels and all(isinstance(label, str) for label in labels):
                sets.append(labels)
    return sets


def parse_with_expressions(file: str, text: str):
    """runner_fleet.parse_workflow, plus the label sets of jobs whose runs-on is an expression."""
    workflow = parse_workflow(file, text)
    body = re.split(r"(?m)^jobs:\n", text, maxsplit=1)
    if len(body) != 2:
        return workflow
    starts = list(JOB_START.finditer(body[1]))
    blocks = {start.group(1): body[1][start.start():starts[index + 1].start() if index + 1 < len(starts) else None]
              for index, start in enumerate(starts)}
    workflow.jobs = [job if job.label_sets else
                     dataclasses.replace(job, label_sets=tuple(expression_label_sets(blocks.get(job.key, ""))))
                     for job in workflow.jobs]
    return workflow


def load_workflows(forge: Forgejo, ref: str, repo: str | None, dirs=WORKFLOW_DIRS) -> list:
    """A repository's workflows at `ref`: the first of `dirs` that exists, as Forgejo reads them."""
    for folder in dirs:
        try:
            paths = forge.directory(folder, ref, repo)
        except ForgejoError as error:
            if error.status == 404:
                continue
            raise
        files = {path.rsplit("/", 1)[-1]: forge.file(path, ref, repo) for path in paths
                 if path.endswith((".yml", ".yaml"))}
        return [parse_with_expressions(name, text) for name, text in sorted(files.items())]
    return []


def load_sources(forge: Forgejo, ref: str, config: dict, repo: str | None = None) -> tuple[list, dict | None]:
    """The home repository's workflows and runner roster at `ref`, from the forge.

    `workflows_dir` (default: `.forgejo/workflows`, else `.github/workflows`)
    and `roster_path` (default plurx's `validation/runner-fleet.toml`) in the
    config point at another layout. No roster file means no roster drift.
    """
    repo = repo or forge.repo
    dirs = (config["workflows_dir"],) if config.get("workflows_dir") else WORKFLOW_DIRS
    workflows = load_workflows(forge, ref, repo, dirs)
    try:
        roster = load_roster(forge.file(config.get("roster_path", "validation/runner-fleet.toml"), ref, repo))
    except ForgejoError as error:
        if error.status != 404:
            raise
        roster = None
    return workflows, roster


def read_protections(forge: Forgejo, repo: str) -> tuple[list | None, str]:
    """(the repository's branch protection rules or None when unreadable, a problem worth reporting).

    A token that cannot read protection (403) is not a fault: every job then counts as required.
    """
    try:
        return forge.branch_protections(repo), ""
    except ForgejoError as error:
        return None, "" if error.status in (403, 404) else str(error)


def gather_pr(forge: Forgejo, pull: dict, rules: list | None, jobs_of, *, lane_request=None, lane_config=None) -> dict:
    """One open PR with the runs on its head commit, their jobs, its commit statuses and
    (only when its base branch requires them) its approvals. `jobs_of(run)` reads a run's jobs."""
    repo, sha = pull["repo"], pull["head_sha"]
    runs = forge.head_runs(repo, sha) if sha else []
    selected = {run["id"]: run for run in prs.head_runs(runs, sha)}
    if lane_request:
        # A later cheap run of the same workflow can otherwise hide the requested gate's jobs.
        requested = lane_mod.requested_run(lane_request, {"runs": runs}, lane_config)
        if requested:
            selected[requested["id"]] = requested
    jobs = {run_id: jobs_of(run) for run_id, run in selected.items()}
    status = forge.combined_status(repo, sha) if sha else {}
    rule = prs.rule_for(rules, pull["base_ref"])
    approvals = (forge.approvals(repo, pull["number"], count_stale=not (rule.get("dismiss_stale_approvals")
                                                                        or rule.get("ignore_stale_approvals")))
                 if rule and int(rule.get("required_approvals") or 0) else None)
    return dict(pull, runs=runs, jobs=jobs, status=status, approvals=approvals)


class TaskLookup:
    """Dict-like view the snapshot builder reads needs' stop times through."""

    def __init__(self, store: Store):
        self.store = store

    def get(self, task_id, default=None):
        if not task_id:
            return default
        return self.store.task(int(task_id)) or default



def _poll_step(phase, operation, *args):
    """Report slow poll work without including request data or exception text."""
    started_at = int(time.time())
    started = time.monotonic()
    try:
        return operation(*args)
    finally:
        elapsed = time.monotonic() - started
        if elapsed >= 2.0:
            record = {"phase": phase, "start_utc_epoch": started_at,
                      "duration_seconds": round(elapsed, 6)}
            try:
                print(json.dumps(record), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass  # A closed diagnostic stream must not interrupt polling.



def _storage_refusal(route: str, error: Exception) -> str:
    """Log why a coordination write failed; return what its caller is told.

    A capacity error's text is a fixed phrase naming the bound that was reached,
    so the caller sees it. Any other failure's text stays in the service log.
    """
    try:
        print(json.dumps({"event": "coordination_write_refused", "route": route, "error": type(error).__name__,
                          "reason": str(error)[:200]}), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # A closed diagnostic stream must not cost the caller its answer.
    if isinstance(error, OperationsCapacityError):
        return f"coordination storage is full: {error}; list claims before retrying"
    return "coordination storage unavailable; list claims before retrying"


def _jobs_due(cached: tuple | None, run: dict, now: int, unchanged: bool = False) -> bool:
    """Whether a run's jobs are read again: a minute after the last read once it is not live. While it is,
    every poll, unless its caller knows it ``unchanged`` since that read (``Collector._run_jobs``)."""
    if not cached:
        return True
    live = run.get("status") in ("running", "waiting", "blocked")
    if live:
        return not unchanged
    return now - cached[0] >= CONCLUDED_JOBS_SECONDS


def _finished_stamp(run: dict, jobs: list[dict]) -> tuple | None:
    """What a finished run's record shows while its finished jobs stay as they are; None if they still may move."""
    if (run.get("status") not in FINISHED or not run.get("updated") or not jobs
            or any(job.get("status") not in FINISHED for job in jobs)):
        return None
    return tuple(run.get(key) for key in ("status", "created", "started", "stopped", "updated"))


def _queue_marks(queue: list[dict]) -> dict[int, frozenset]:
    """Each run's waiting and running jobs as the queue listing shows them; a change means its jobs moved."""
    rows: dict[int, set] = {}
    for job in queue:
        rows.setdefault(job.get("run_id"), set()).add((job.get("id"), job.get("status"), job.get("task_id"),
                                                       job.get("attempt")))
    return {run_id: frozenset(marks) for run_id, marks in rows.items()}


# Incident kinds reconciled outside the detectors: recovery pickup, scheduler content and the lane's.
OWNED_KINDS = frozenset((PICKUP_KIND, scheduler_plane.CONTENT_KIND, *lane_mod.KINDS))


def detector_budget(limit, previous):
    """Open incidents left for detectors after the other owners' open episodes.

    Every kind in OWNED_KINDS is reconciled outside the detectors but shares
    the same cap; counting them all keeps the combined set from overflowing
    and aborting the whole reduce.
    """
    reserved = sum(i["kind"] in OWNED_KINDS for i in previous)
    return max(0, limit - reserved)

def git_supports_merge_tree() -> bool:
    import re as _re
    import subprocess as _subprocess
    try:
        out = _subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, _subprocess.SubprocessError):
        return False
    found = _re.search(r"(\d+)\.(\d+)", out)
    return bool(found) and (int(found[1]), int(found[2])) >= (2, 38)


COMPILE_GUARD_CANCELS = 5  # the compile guard's cancels per poll (each is a forge read and a write)
COMPILE_GUARD_RETRY = 600  # seconds before the guard tries a failed cancel again

class Collector:
    def __init__(self, config: dict, *, forge: Forgejo | None = None, store: Store | None = None,
                 clock=time.time, pr_list_executor: Executor | None = None, effort_executor: Executor | None = None,
                 jobs_executor: Executor | None = None):
        self.config = config
        self.pr_list_executor = pr_list_executor
        self.jobs_executor = jobs_executor  # run-job reads side by side; without one they run in turn
        self._pr_list_pending = {}
        self._pr_repos_published: set[str] = set()
        retired = config.get("retired_agents", [])
        if not isinstance(retired, list) or len(retired) > 128 or any(
                not isinstance(agent, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", agent)
                for agent in retired):
            raise ValueError("retired_agents must list at most 128 exact agent IDs")
        self.retired_agents = frozenset(retired)
        token = config.get("token") or Path(os.path.expandvars(config["token_file"])).read_text().strip()
        self.home = config.get("repo") or ""  # roster and fallback scope; before 2026-11-02 the only repo
        self.forge = forge or Forgejo(config["forge_url"], self.home, token, org=config.get("org"))
        self.store = store or Store(config.get("db", "/var/lib/ci-fleet/ci-fleet.db"))
        self.compile_cancelled: set[int] = set()  # waiting compiles the guard already cancelled or left alone
        self.compile_retry: dict[int, int] = {}  # run ID -> when the guard may try a failed cancel again
        self.listed_waiting: set[int] = set()
        self.effort = effort_links.EffortLinks(config, self.store, effort_executor)
        self.catalog = catalog.Catalog(self.store.path) if self.store.path else None
        if self.home:
            self.store.adopt_repo(self.home)  # history from before tasks carried their repository
        self.clock = clock
        self.artifact_storage = artifact_storage.ArtifactStorage(config.get("artifact_storage") or {}, self.store, clock)
        self.agent_token = config.get("agent_token") or (
            Path(os.path.expandvars(config["agent_token_file"])).read_text().strip()
            if config.get("agent_token_file") else "")
        # ci-fleet-notifier's own credential (docs/mobile/PLAN.md D6): valid on loopback, for its two routes.
        self.notifier_token = config.get("notifier_token") or (
            Path(os.path.expandvars(config["notifier_token_file"])).read_text().strip()
            if config.get("notifier_token_file") else "")
        if self.notifier_token and (not re.fullmatch(r"[!-~]{32,256}", self.notifier_token)
                                    or self.notifier_token in (token, self.agent_token)):
            raise ValueError("the notifier requires its own credential of 32 to 256 printable characters")
        # The signing Mac's release reporter (docs/OPERATIONS.md): its own credential, valid for its one route.
        self.releases_token = config.get("releases_token") or (
            Path(os.path.expandvars(config["releases_token_file"])).read_text().strip()
            if config.get("releases_token_file") else "")
        if self.releases_token and (not re.fullmatch(r"[!-~]{32,256}", self.releases_token)
                                    or self.releases_token in (token, self.agent_token, self.notifier_token)):
            raise ValueError("the release reporter requires its own credential of 32 to 256 printable characters")
        self.networks = [ipaddress.ip_network(net) for net in config.get("control_networks", ["127.0.0.0/8"])]
        self.worker_hosts = claims_api.worker_hosts(config)
        # Host agent silence that cordons a Firecracker worker counts from no earlier than this (claims_api.agent_cordons).
        self.agent_watch_since = int(clock())
        self.agent_cordon_resumed: dict[str, int] = {}
        self.agent_cordon_lock = threading.Lock()
        self.agent_cordons_withheld = 0
        self.incus_reservations = claims_api.incus_reservations(config)
        self.store.controller.timeout = controller_api.timeout(config)
        self.access_conf = access.settings(config)  # brokered SSH access (docs/OPERATIONS.md)
        self.access_signer = access.Signer(self.access_conf)
        self.hosts = config.get("hosts", {})
        activity_match.excluded_hosts(self.hosts)  # a malformed exclusion stops the start, not a snapshot
        self.reserved_hosts = claims_api.reserved_hosts(config)
        self.priority_branches = claims_api.priority_branches(config)
        self.priority_jobs = claims_api.priority_jobs(config)
        self.raft_members = config.get("raft_members")
        if self.raft_members is not None and (not isinstance(self.raft_members, list) or not self.raft_members
                                              or any(not isinstance(m, str) or not m.strip() or m != m.strip()
                                                     for m in self.raft_members)
                                              or len(set(self.raft_members)) != len(self.raft_members)):
            raise ValueError("raft_members must be a non-empty list of distinct host names")
        # Static runners in service only while jobs back up (cifleet/runner_tiers.py); None without the key.
        self.runner_tiers = runner_tiers.settings(config.get("runner_tiers"), self.hosts)
        self.tier_memory = runner_tiers.Memory()  # in memory: after a restart nothing is held for a whole period
        # (when judged, runner -> {"tier", "reason"} to hold, runner -> what the judgment said of it)
        self.tier_decision: tuple[int, dict, dict] | None = None
        self.tier_view: dict | None = None  # that judgment as the snapshot shows it
        self.lock = threading.Lock()
        self.runners: list[dict] = []
        self.queue: list[dict] = []
        self.runs: dict[int, dict] = {}
        self.run_jobs: dict[int, list[dict]] = {}
        self.repos: list[str] = watched_repos(config, self.forge.org, None)  # until the org is listed
        self.branches: dict[str, str] = {}
        self.workflows: dict[str, list] = {}
        self.needs = fleet.Needs({})
        self.roster: dict | None = None
        self.source_heads: dict[str, str] = {}
        # (repo or org, source) -> (when, why). A source's next success clears its entry;
        # an entry no source revisits (a repository that left the queue) expires after ERROR_TTL.
        self.errors: dict[tuple[str, str], tuple[int, str]] = {}
        self.job_stats_lock = threading.Lock()
        self.job_stats_cache: dict[tuple, dict] = {}  # (days, repo, tz) -> view, oldest computed first
        self.backfill_failures: dict[str, tuple[int, int]] = {}  # repo -> (consecutive failures, last)
        self.run_misses: dict[int, int] = {}  # run id -> when reading it last failed
        self.polled_at = 0  # when the last poll got through the forge: a stop seen since then is exact
        # task id -> when an agent last reported that task's own container; runner-level usage
        # (a VM guest's memory) is then not credited to it too, or the task would hold two series.
        self.direct_task_usage: dict[int, int] = {}
        self.runner_usage_at: dict[int, tuple] = {}  # task id -> (agent stamp, collector time) last credited
        self.log_misses: dict[int, int] = {}  # running task id -> last unavailable log read
        self.first_seen: dict[int, int] = {}
        self.activity_seen: dict[str, int] = {}  # unattributed host activity -> first sighting (cifleet/activity_match.py)
        # (host, item kind) -> start of the current unbroken run of reduces that saw that kind there in full:
        # observed, no gap hiding it, agent reporting. In memory, so a restart starts every run again.
        self.activity_visible_since: dict[tuple[str, str], int] = {}
        self.activity_visible_sampled_at: int | None = None  # when the runs above were last sampled
        self.running_observations: dict[int, tuple[int, int]] = {}  # task id -> first and last running polls
        self.waiting_since: dict[int, int] = {}
        self.complete_queue_received_at: int | None = None
        self._waiting_attempts: dict[int, tuple] = {}
        self._wait_checkpoint_loaded = False
        self._wait_checkpoint_retry_at: int | None = None
        self._wait_restore_seen: dict[int, tuple | None] = {}
        self._wait_restore_present: set[tuple] | None = None
        self._wait_checkpoint: dict | None = None
        # The private checkpoint nonce stays separate from the fixture's recorded ID stream.
        self._wait_fence_owner = secrets.token_bytes(16).hex()
        self._wait_fenced = False
        self._wait_forge = hashlib.sha256(config["forge_url"].rstrip("/").encode()).hexdigest()
        self.idle_since: dict[str, int] = {}
        # Runner -> the first poll this process saw it offline: how long rostered capacity has been gone, at least.
        self.offline_since: dict[str, int] = {}
        # Runner -> a drain this process saw unconfirmed ("draining"), or when it then saw the stop confirmed.
        self.pause_seen: dict[str, str | int] = {}
        self.pause_sent: dict[tuple, dict] = {}  # controls sent for claims that pause a runner (claim_pauses.py)
        self.unresolved_high = False  # logged that few admission slots are left; logged again only after it eased
        self.agents: dict[str, dict] = {}
        self.commands: dict[str, list[dict]] = {}
        self.operators: dict[str, tuple[float, str, bool]] = {}
        self.repo_writers: dict[tuple[str, str], tuple[float, bool]] = {}
        self.durations: dict[str, dict] = {}
        self.pool_stats: dict[str, dict] = {}
        self.snapshot: dict | None = None
        self.host_names: dict[str, list[str]] | None = self.store.meta("host_names")  # see _remember_host_names
        self.forge_ok = False
        self.forge_error = ""
        self._ready_cache = (None, frozenset())  # _ready_plans: what it was computed from, and the answer
        self.overflow_seen = False  # a scaler's status was read since start: one that goes missing is a lost source
        self.operator_tls = None  # the operator_https listener's reloading TLS context (make_server), for /healthz
        self.forge_version = ""
        self.poll_seconds = 0.0
        self.passes = 0
        self.jobs_cache: dict[int, tuple[int, list]] = {}
        self.jobs_marks: dict[int, tuple] = {}  # per run, (its last read, its queue rows before that read, since when)
        self.jobs_finished: dict[int, tuple] = {}  # per finished run, (its jobs_cache entry, its _finished_stamp then)
        self.pulls: list[dict] = []  # open PRs with their head runs, jobs and statuses
        self.protections: dict[str, list | None] = {}  # repo -> branch protection rules; None: unreadable
        self.protections_at: dict[str, int] = {}
        self.pr_runs: set[int] = set()  # run ids the PR view keeps jobs for
        self._pr_refresh = None
        self._pr_refresh_repos = ()
        self.pr_list_backoff: dict[str, tuple[int, int]] = {}  # repo -> (delay, retry_at)
        self.pulls_read: dict[str, int] = {}  # repo -> when its PR list last answered
        self.mergeable_false: dict[tuple, str] = {}  # (repo, number) -> head sha first read as unmergeable
        self.prs_full: list[dict] = []  # the last snapshot's PRs with every field; the snapshot carries prs.slim
        self.failure_retry: dict[int, tuple[int, int, int]] = {}  # task -> (ask again at, misses, stopped)
        self.last = {"tasks": 0, "sources": 0, "stats": 0, "maintain": 0, "minute": 0, "repos": 0, "prs": 0}
        # The requested lane: its own tables in the same database (cifleet/lane.py).
        self.releases = releases.Releases(self.store.db, self.store.lock, config.get("releases"), clock=clock)
        self.lane = lane_mod.Lane(lane_mod.LaneStore(self.store.db, self.store.lock), config.get("lane"), clock=clock)
        self.lane_keys: set[tuple] = set()
        self.lane_error: str | None = None
        # Token hash -> (until, scope): what a caller may read of the dispatcher's operations (handler
        # ``_scheduler_audit_scope``), kept a minute.
        self.scheduler_scopes: dict[str, tuple[float, str | None]] = {}
        self.lane_label_ids: dict[str, int] = {}
        self._attach_batches(config)
        self.pr_repos_loaded: set[str] = set()  # repositories listed in full by the last PR refresh
        acquired_authority = False
        try:
            def load_owner_token(path):
                try:
                    fd = os.open(os.path.expandvars(path), os.O_RDONLY | os.O_NONBLOCK)
                    with os.fdopen(fd, 'rb') as source:
                        info = os.fstat(source.fileno())
                        action_protocol.require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                                                and not info.st_mode & 0o077,
                                                'owner credential must be a private owned regular file')
                        raw = source.read(1025)
                    action_protocol.require(len(raw) <= 1024, 'owner credential file exceeds bound')
                    return raw.decode('ascii').strip()
                except (OSError, UnicodeError):
                    raise action_protocol.ProtocolError('owner credential file is unavailable') from None

            self.scheduler = None
            self.scheduler_token = ""
            self.scheduler_repo = ""
            self.job_sizes, self.job_sizes_lock, self.job_sizes_fetch = {}, threading.Lock(), threading.Lock()
            if "scheduler" in config:
                scheduler = config["scheduler"]
                if not self.store.path or not isinstance(scheduler, dict) or set(scheduler) != {"token_file", "repo"}:
                    raise ValueError("scheduler requires durable collector storage, a private credential and one repository")
                self.scheduler_repo = scheduler["repo"]
                if not isinstance(self.scheduler_repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.scheduler_repo):
                    raise ValueError("scheduler requires an exact repository")
                if self.scheduler_repo != self.home and self.scheduler_repo not in self.repos:
                    raise ValueError("scheduler repository must be in the collector's configured job inventory")
                self.scheduler_token = load_owner_token(scheduler["token_file"])
                if (not re.fullmatch(r"[!-~]{32,256}", self.scheduler_token)
                        or self.scheduler_token in (token, self.agent_token, self.notifier_token)):
                    raise ValueError("scheduler requires its own channel credential")
                self.scheduler = SchedulerInbox(self.store.path)

            self.owner_registry = action_protocol.OwnerRegistry.from_config(
                config.get('guarded_owners', []), load_owner_token, forbidden_tokens=[self.agent_token, self.scheduler_token, self.notifier_token])
            self.recovery_registry=RecoveryRegistry(config.get('recovery_resources',[]),self.owner_registry)
            from .supervisor import Supervisor,bootstrap_policy
            initial_policy=bootstrap_policy(config.get('supervisor',{}),self.recovery_registry,self.store.operations.db)
            if self.store.path is not None:
                if self.store.delivery.lease is not None and self.store.delivery.lease.active:
                    raise ActionConflict('another collector already uses this Store authority')
                self.store.delivery.acquire_authority(int(self.clock()))
                acquired_authority = True
                self.store.delivery.enroll(self.owner_registry, int(self.clock()))
            elif self.owner_registry.owners:
                raise ActionConflict('authenticated owners require durable collector state')
            self.operations_boot_id = secrets.token_hex(16)
            self.operations_generation = self.store.begin_operations_session(self.operations_boot_id, int(self.clock()))
            self.operations_sources = operations.SourceTracker(self.store.operations_view()["sources"],
                                                               generation=self.operations_generation)
            self.operations_sources.retire_agents(self.retired_agents)
            self.operations_sequence = 0
            self.operations_candidates = {}
            self.operations_inflight = set()
            self.operations_control_error = None
            self.operations_error = None
            self._operations_reduce_error = None
            self.operations_envelope = None
            self.recovery=Recovery(self,self.recovery_registry)
            self.supervisor=Supervisor(self,initial_policy)
            self._poll_lock = threading.Lock()
        except BaseException:
            if acquired_authority:
                self.store.delivery.close()
            if store is None:
                self.store.close()
            raise

    # -- polling ---------------------------------------------------------------
    def worker_voter(self, worker: str) -> bool | None:
        """Whether a Firecracker worker shares a host with a declared Raft member (a voter).

        The worker's host is ``coordination.worker_hosts`` (default: its own
        name) and membership is by host alias, as the voter-membership drift
        check compares it. ``None`` when ``raft_members`` is not declared, or
        when the worker's host is unknown (not mapped, and its own name is no
        configured host or member): unknown is never reported as a non-voter.
        Reported in /api/scheduler; placement does not use it yet
        (FIRECRACKER_LABEL_CLASSES.md §6).
        """
        if self.raft_members is None:
            return None
        hosts = self.hosts if isinstance(self.hosts, dict) else {}
        def alias(name):
            entry = hosts.get(name)
            return entry.get("alias", name) if isinstance(entry, dict) else name
        members = {alias(member) for member in self.raft_members}
        host = self.worker_hosts.get(worker)
        if host is None:
            known = {name for name in hosts} | {alias(name) for name in hosts} | members
            if worker not in known:
                return None
            host = worker
        return alias(host) in members

    def poll(self) -> None:
        if not self._poll_lock.acquire(blocking=False):
            raise RuntimeError("the collector poll reducer is already running")
        try:
            self._poll()
        finally:
            self._poll_lock.release()

    def _poll(self) -> None:
        started = self.clock()
        now = int(started)
        applied = False
        pr_budget = PR_SLICE_SECONDS
        self.operations_sources.begin_batch(now, self.run_jobs)
        self._expire_commands(now)
        reports = (pr for pr in self.prs_full
                   if now - self.pulls_read.get(pr["repo"], 0) <= 3 * PR_SECONDS
                   and not any((pr["repo"], source) in self.errors for source in ("pulls", "pr checks")))
        self.effort.tick(now, reports if self.fresh() else ())
        try:
            if not self.forge_version:
                self.forge_version = self.forge.version()
            if now - self.last["sources"] >= SOURCE_SECONDS:
                _poll_step("repos", self._refresh_repos, now)
                heads = _poll_step("sources", self._refresh_sources)
                _poll_step("catalog", self._follow_catalogs, heads)
                self.last["sources"] = now
            try:
                runners = _poll_step("runners", self.forge.runners, self.repos)
                runners_received = int(self.clock())
            except Exception:
                self._operations_note("forge:runners", success=False)
                raise
            try:
                queue = _poll_step("queue", self.forge.queue, self.repos)
                queue_received = int(self.clock())
            except Exception:
                self._operations_note("forge:queue", success=False)
                raise
            if any(not job.get("repo") for job in queue) and now - self.last["repos"] >= REPOS_RETRY:
                _poll_step("repos", self._refresh_repos, now)  # a repository created since the last listing
                for job in queue:
                    job["repo"] = job.get("repo") or self.forge.repo_ids.get(job.get("repo_id") or 0)
            active, running_tasks = _poll_step("active_runs", self._active_runs, queue, now)
            try:
                _poll_step("compile_guard", self._guard_compiles, active, now, queue)
            except Exception as error:  # noqa: BLE001 - the guard failing must not mark the forge down
                self.compile_guard_error = f"compile guard step failed: {error!r}"[:300]
            queue_complete = all(job.get("repo") and job.get("runs_on") for job in queue)
            run_jobs = _poll_step("jobs", self._run_jobs, active, now, queue if queue_complete else None,
                                  queue_received)
            fresh_run_jobs = (job for run_id, jobs in run_jobs.items() if self.jobs_cache.get(run_id, (None,))[0] == now
                              for job in jobs) if not queue_complete else ()
            recovered = self._restore_wait_checkpoint(queue_received, queue_complete, queue, fresh_run_jobs)
            with self.lock:
                self.runners, self.queue = runners, queue
                self.complete_queue_received_at = queue_received if queue_complete else None
                self._operations_note("forge:runners", success=True, now=runners_received,
                                      coverage={"scope": self.forge.runner_scope, "scope_repo": self.home, "complete": True})
                self._operations_note("forge:queue", success=True, now=queue_received,
                                      coverage={"scope": self.forge.queue_scope, "scope_repo": self.home,
                                                "complete": queue_complete})
                applied = True
                for run_id, run in active.items():
                    self.runs[run_id] = run
                self._expire_runs(now, active)
                self.run_jobs = run_jobs
                self._note_waits(queue_received, run_jobs, queue, recovered=recovered)
                self._note_idle(now, runners)
            self._save_wait_checkpoint(queue_received, queue_complete, queue)
            _poll_step("place", self._place_running, queue, running_tasks, active, run_jobs, now)
            _poll_step("link", self._link_tasks, active, run_jobs, now, self.polled_at)
            if now - self.last["tasks"] >= TASK_SECONDS:
                _poll_step("finished", self._ingest_finished, now)
                self.last["tasks"] = now
            if self._pr_refresh is not None or now - self.last["prs"] >= PR_SECONDS:
                if self._pr_refresh is None:
                    self.last["prs"] = now
                pr_started = time.monotonic()
                reserve = PR_HEAD_CONFIRM_SECONDS if self.lane_keys else 0
                try:
                    _poll_step("prs", self._refresh_prs, now, run_jobs, active, pr_budget - reserve)
                except Exception as error:  # noqa: BLE001 - the PR view failing must not mark the forge down
                    self._failed(self.home or self.forge.org, "prs", f"PR refresh failed: {error!r}"[:300])
                finally:
                    pr_budget = max(0, pr_budget - (time.monotonic() - pr_started))
            _poll_step("backfill", self._backfill, now)
            try:
                _poll_step("failures", self._classify_failures, now)
            except Exception as error:  # noqa: BLE001 - the ledger failing must not mark the forge down
                self._failed(self.home or self.forge.org, "failure ledger", f"failure ledger step failed: {error!r}"[:300])
            self.forge_ok, self.forge_error = True, ""
            self.polled_at = now
        except Exception as error:  # noqa: BLE001 - any forge shape change must show, not freeze the console
            self.forge_ok, self.forge_error = False, repr(error)[:300]
        self._operations_note("forge:poll", success=self.forge_ok)
        # This runs even on a failed poll; expiry can degrade, never confirm.
        _poll_step("reduce", self._reduce_operations, applied)
        if now - self.last["stats"] >= STATS_SECONDS:
            _poll_step("stats", self._refresh_stats, now)
            self.last["stats"] = now
        self.poll_seconds = self.clock() - started
        try:
            _poll_step("rebuild", self.rebuild, now)
        except Exception as error:  # noqa: BLE001 - keep the last snapshot, say why it is old
            self.forge_ok, self.forge_error = False, f"snapshot build failed: {error!r}"[:300]
            return
        try:
            with self.lock:
                pulls, loaded = list(self.pulls), set(self.pr_repos_loaded)
            self._observe_lane(pulls, loaded, now, pr_budget)
            self.lane_keys = self._lane_watch()
            self.lane_error = None
        except Exception as error:  # noqa: BLE001 - the lane failing must not stop the fleet view
            self.lane_error = f"lane observation failed: {error!r}"[:300]
        _poll_step("releases settle", self.releases.settle, now)
        if self.forge_ok:  # with the forge down, each read would only hold the poll up
            _poll_step("releases", self.releases.observe, self.forge, now, getattr(self, "fleet_token", ""))
        if now // 60 != self.last["minute"] and self.snapshot:
            self.store.record_pools(now // 60, self.snapshot["pools"])
            self.store.record_hosts(now // 60, self.snapshot["runners"])
            self.last["minute"] = now // 60
        _poll_step("finished controls", self._close_finished_controls, now)
        _poll_step("claims expiry", self.store.claims.expire_due, now)
        _poll_step("controller", self.store.controller.tick, now)
        _poll_step("access expiry", self.store.access.expire_due, now)
        _poll_step("claim pauses", claim_pauses.reconcile, self, now)
        if now - self.last["maintain"] >= MAINTAIN_SECONDS:
            _poll_step("maintain", self.store.maintain, now)
            _poll_step("lane maintain", self.lane.store.maintain, now)
            _poll_step("releases maintain", self.releases.maintain, now)
            self.last["maintain"] = now
            self.operations_error = self._operations_reduce_error or self.operations_control_error or self.store.operations_maintenance_error

    def _operations_note(self, key, *, success, now=None, **kwargs):
        self.operations_sources.note(key, int(self.clock()) if now is None else now,
                                     success=success, **kwargs)

    def _reduce_operations(self, applied):
        try:
            now = int(self.clock())
            with self.lock:
                sources, coverage = self.operations_sources.snapshot(now)
                coverage["retired_agents"] = sorted(self.retired_agents)
                required = {"forge:runners", "forge:queue", "forge:poll"}
                required.update(f"forge:jobs:{run_id}" for run_id in self.run_jobs)
                required.update(f"agent:{name}" for name in self.agents)
                owner_sources = {"owner:" + owner.binding.agent_id for owner in self.owner_registry.owners.values()}
                required.update(owner_sources)
                missing = sorted(required - sources.keys())
                coverage.update(missing_sources=missing[:50], missing_source_count=len(missing))
                coverage["complete"] = (coverage["complete"] and not missing
                    and all(sources.get(key, {}).get("coverage", {}).get("complete", False) for key in owner_sources))
                coverage.update(fleet_batch_applied=applied, watched_repos=list(self.repos),
                                runner_scope=self.forge.runner_scope, queue_scope=self.forge.queue_scope,
                                pr_details="untracked")
                # Detach raw facts and their source versions at the same boundary.
                # No rendering timestamp or GET can turn cached data into evidence.
                facts = {"runners": self.runners, "queue": self.queue,
                         "runs": list(self.runs.values()),
                         "run_jobs": [{"run_id": k, "jobs": v} for k, v in self.run_jobs.items()],
                         "agents": {name: {key: report[key] for key in (
                             "agent", "host", "role", "received", "ts", "runners", "vms", "watchdog")
                             if key in report} for name, report in self.agents.items()},
                         "source_heads": self.source_heads}
                classifier_inputs = self._fleet_inputs_locked(now)
                classified = fleet.observation_inputs(classifier_inputs)
                for job in classified["jobs"]["running"]:
                    job["started_exact"] = bool(classifier_inputs.placements.get(job.get("task_id"), {}).get("started"))
                facts["classified"] = operations.detector_projection(classified)
                view = fleet.activity_of(classifier_inputs, classified)
                facts["activity_ledger"] = view["ledger"]
                visible = set()
                for row in view["hosts"]:
                    source = sources.get(f"agent:{row.get('agent')}", {})
                    if (row["coverage"] == "observed" and source.get("communication_fresh") is True
                            and source.get("status") == "ok"):
                        visible.update((row["host"], kind) for kind in activity_match.KINDS
                                       if kind not in row.get("unseen", ()))
                # Runs are sampled only when a reduce runs: after a longer pause (a slow forge poll, a
                # failing reduce) nothing shows the gap was watched, so every run starts again.
                sampled = self.activity_visible_sampled_at
                runs = self.activity_visible_since if sampled is not None and 0 <= now - sampled <= AGENT_STALE else {}
                self.activity_visible_since = {key: runs.get(key, now) for key in visible}
                self.activity_visible_sampled_at = now
                facts["activity_coverage"] = {
                    row["host"]: {"state": row["coverage"], "truncated": bool(row.get("truncated")),
                                  "visible_since": {kind: since for (host, kind), since
                                                    in sorted(self.activity_visible_since.items()) if host == row["host"]}}
                    for row in view["hosts"]}
                facts["unclaimed_activity"] = [
                    {"key": entry["key"], "host": entry["host"], "agent": entry.get("agent"), "kind": entry["kind"],
                     "name": entry.get("name"), "user": entry.get("user"), "source": entry.get("source"),
                     "unattributed_since": entry["unattributed_since"], "contended": entry["contended"],
                     "access": entry.get("access")}
                    for entry in view["unattributed"]]
                facts["forge_identity"] = hashlib.sha256(self.config["forge_url"].rstrip("/").encode()).hexdigest()
                facts["selectors"] = [{"repo": repo, "labels": p["labels"]} for p in classified["pools"]
                                      if p.get("requested") for repo in p.get("repos", ())]
                facts["ready_since"] = {str(k): v for k, v in self.waiting_since.items()}
                facts["host_bindings"] = {r["uuid"]: r["alias"] for r in classified["runners"]
                                          if r.get("uuid") and r["host"] in self.hosts}
                facts["capacity_proof"] = {}  # Legacy reports never establish ordered capacity/intent.
                facts['guarded_resources']=self.recovery.capture_locked(now)
                from .capacity import constraints_projection
                facts['forge_org']=self.forge.org
                facts['capacity_constraints']=constraints_projection(self.roster,self.home,self.config.get('roster_path','validation/runner-fleet.toml'),self.source_heads.get(self.home))
                self.operations_sequence += 1
                envelope = operations.ObservationEnvelope(
                    f"{self.operations_boot_id}:{self.operations_sequence}", self.operations_boot_id,
                    now, sources, coverage, facts, self.operations_generation, self.operations_sequence)
            previous = self.store.operations.detector_state()
            recovery_previous=[i for i in previous if i['kind']==PICKUP_KIND]
            scheduler_previous=[i for i in previous if i['kind']==scheduler_plane.CONTENT_KIND]
            lane_previous=[i for i in previous if i['kind'] in lane_mod.KINDS]
            detector_previous=[i for i in previous if i['kind'] not in OWNED_KINDS]
            config_error = False
            try:
                config = operations_detectors.DetectorConfig.parse(self.config.get("operations", {}))
                observations, candidates, diagnostics = operations_detectors.derive_observations(
                    envelope, detector_previous, config, self.operations_candidates,
                    max_open=detector_budget(self.store.operations.limits.open_incidents,previous),
                    retired_agents=self.retired_agents)
            except ValueError:
                config_error = True
                observations = [operations.IncidentObservation(i["kind"], i["scope"], i["resource"]["subject"],
                    i["resource"], "unknown", quality="unknown", detector_version=i["detector_version"])
                    for i in previous if i["kind"] in operations_detectors.KINDS]
                candidates, diagnostics = {}, {}
            recovery_observations=self.recovery.incident_observations(envelope,recovery_previous)
            if self.scheduler:
                recovery_observations+=self.scheduler.incident_observations(
                    scheduler_previous,envelope.received_at,envelope.fleet_snapshot.get('forge_identity','unknown'))
            else:
                # Without a scheduler channel nothing can confirm or clear these.
                recovery_observations+=[operations.IncidentObservation(
                    i['kind'],i['scope'],i['resource']['subject'],i['resource'],'retired',
                    detector_version=i['detector_version'],clear_reason='scheduler_unconfigured') for i in scheduler_previous]
            recovery_observations+=self.lane.incident_observations(
                lane_previous,envelope.received_at,envelope.fleet_snapshot.get('forge_identity','unknown'),
                healthy=self.lane_error is None)
            existing={i['fingerprint'] for i in previous}
            remaining=max(0,self.store.operations.limits.open_incidents-len(previous)-sum(o.condition=='present' and o.fingerprint not in existing for o in observations))
            for observation in recovery_observations:
                if observation.fingerprint in existing or observation.condition!='present':observations.append(observation)
                elif remaining:observations.append(observation); remaining-=1
                else:diagnostics['new_incidents_omitted']=diagnostics.get('new_incidents_omitted',0)+1
            envelope = envelope.with_coverage(dict(operations.thaw(envelope.coverage),
                                                   detector_diagnostics=diagnostics))
            self.store.reconcile_operations(envelope, observations)
            self.operations_candidates = candidates
            self.operations_sources.acknowledge_retirement(envelope.coverage.get("retired_sources", ()),
                                                           envelope.source_versions)
            self.operations_envelope = envelope
            self._operations_reduce_error = ("DetectorConfigurationError" if config_error else
                                             "DetectorCapacityIncomplete" if diagnostics.get("new_incidents_omitted") else None)
            self.operations_error = (self._operations_reduce_error or self.operations_control_error
                                     or self.store.operations_maintenance_error)
        except Exception as error:
            # Operations failure must not silently freeze its evidence as healthy,
            # or take down the existing fleet console. M1.3 exposes this component.
            self._operations_reduce_error = type(error).__name__
            self.operations_error = self._operations_reduce_error
        self.recovery.tick()
        self.supervisor.tick()
        if self.operations_envelope is not None:
            with self.lock:self.store.capacity.ingest(self.operations_envelope)

    def _guard_compiles(self, active: dict, now: int, queue: list[dict] = ()) -> None:
        """Cancel waiting compiles beyond the queue bound, for clients that predate it.

        It decides only from runs the forge listed as waiting in this poll, never from cached
        copies, and reads each run again just before cancelling it: a compile that has started
        keeps running. At most COMPILE_GUARD_CANCELS a poll, and a cancel that failed waits
        COMPILE_GUARD_RETRY seconds, so a flood or a broken token cannot stall the poll."""
        if not getattr(self, "fleet_token", ""):
            return
        listed = getattr(self, "listed_waiting", set())
        started = {job.get("run_id") for job in queue if job.get("status") == "running"}
        candidates = [active[run_id] for run_id in listed if run_id in active and run_id not in started]
        self.compile_cancelled &= listed  # forget runs that left the waiting list
        self.compile_retry = {run_id: at for run_id, at in self.compile_retry.items() if run_id in listed}
        errors, attempts = [], 0
        for run, why in compile_guard.excess(candidates, now):
            run_id = run["id"]
            if run_id in self.compile_cancelled or self.compile_retry.get(run_id, 0) > now:
                continue
            if attempts >= COMPILE_GUARD_CANCELS:
                break
            attempts += 1
            repo = run.get("repo") or self.home
            target = f"{repo} run {run_id} ({run.get('title')})"
            try:
                current = self.forge.run(run_id, repo)
                if current.get("status") not in compile_guard.NOT_STARTED:
                    self.compile_cancelled.add(run_id)  # started or finished since the listing: leave it
                    continue
                self.forge.cancel_run(run_id, self.fleet_token, repo)
                result = "cancelled"
            except ForgejoError as error:
                if error.status in (409, 422):  # it finished or started meanwhile
                    self.compile_cancelled.add(run_id)
                    continue
                self.compile_retry[run_id] = now + COMPILE_GUARD_RETRY
                errors.append(f"run {run_id}: {error}")
                self.store.audit("ci-fleet", "cancel_run", target, why, f"failed, retried later: {error}"[:300])
                if not error.status:
                    break  # the forge did not answer: try again next poll rather than wait on each run
                continue
            self.compile_cancelled.add(run_id)
            self.store.audit("ci-fleet", "cancel_run", target, why, result)
        self.compile_guard_error = ("could not cancel " + "; ".join(errors))[:300] if errors else None

    def _active_runs(self, queue: list[dict], now: int) -> tuple[dict, dict]:
        """Active runs (with blocked jobs, which the queue never shows) and running tasks.

        A run is waiting or running only while one of its jobs is, and every
        such job is in the org-wide queue, so only repositories with a job in
        the queue are asked for their runs: a quiet repository costs no call.
        One repository failing is reported against it, not against the poll.
        """
        busy = {job.get("repo") for job in queue}
        running = {job.get("repo") for job in queue if job["status"] == "running"}
        self.listed_waiting = set()  # run IDs the forge listed as waiting in this poll (the compile guard's input)
        active: dict[int, dict] = {}
        tasks: dict[int, dict] = {}
        for repo in self.repos:
            if repo not in busy:
                continue
            try:
                for status in ("running", "waiting"):
                    for run in self.forge.runs(status, repo=repo, pages=1):
                        active[run["id"]] = run
                        if status == "waiting":
                            self.listed_waiting.add(run["id"])
                if repo in running:
                    tasks.update({task["id"]: task for task in self.forge.tasks(1, status="running", repo=repo)})
                self._succeeded(repo, "runs")
                self._operations_note(f"forge:runs:{repo}", success=True,
                                      coverage={"repo": repo, "pages_per_status": 1, "complete": False})
            except ForgejoError as error:
                self._failed(repo, "runs", error)
                self._operations_note(f"forge:runs:{repo}", success=False, coverage={"repo": repo})
        for job in queue:  # a concluded run's leftover job, or a repository nobody watches
            run_id = job["run_id"]
            if run_id in active:
                continue
            if self.runs.get(run_id):
                active[run_id] = self.runs[run_id]
                continue
            repo = job.get("repo")
            if not repo or now - self.run_misses.get(run_id, -RUN_RETRY) < RUN_RETRY:
                continue
            try:
                active[run_id] = self.forge.run(run_id, repo)
                self.run_misses.pop(run_id, None)
                self._succeeded(repo, "queued run")
            except ForgejoError as error:  # e.g. Actions turned off in that repository
                self.run_misses[run_id] = now
                self._failed(repo, "queued run", f"run {run_id}: {error}")
        live = {job["run_id"] for job in queue}
        for run_id in [run_id for run_id in self.run_misses if run_id not in live]:
            del self.run_misses[run_id]
        return active, tasks

    def _run_jobs(self, active: dict, now: int, queue: list[dict] | None = None,
                  queue_received: int | None = None) -> dict[int, list[dict]]:
        """Every active run's jobs, the forge reads of those due made side by side.

        Only the reads run in the workers, each in a copy of this thread's context, so a
        request deadline, if one is ever set around this step, binds them as it would here. Every read ends before any result is
        applied, and results are applied here in run order exactly as one by one: one run's
        failure stays that run's, and anything else a read raises fails the poll as before.

        ``queue`` is the complete queue listing this poll received before reading any run's jobs; without
        one, or for a run with no row in it, every live run is read.
        """
        marks = _queue_marks(queue or [])
        unchanged = set()  # runs whose last read still stands: the queue shows the same rows, and it is recent enough
        for run_id in active:
            read_at, seen, since = self.jobs_marks.get(run_id) or (None, None, 0)
            if marks.get(run_id) and run_id in self.jobs_cache and (read_at, seen) == (self.jobs_cache[run_id][0],
                                                                                       marks[run_id]):
                keep = SETTLED_JOBS_SECONDS if read_at - since >= LIVE_JOBS_SECONDS else LIVE_JOBS_SECONDS
                if 0 <= now - read_at < keep:
                    unchanged.add(run_id)
        due = [(run_id, run.get("repo") or self.home) for run_id, run in active.items()
               if _jobs_due(self.jobs_cache.get(run_id), run, now, run_id in unchanged)]
        reads: dict[int, Future] = {}
        if self.jobs_executor is not None and len(due) > 1:
            reads = {run_id: self.jobs_executor.submit(contextvars.copy_context().run, self.forge.run_jobs, run_id, repo)
                     for run_id, repo in due}
            wait_for(reads.values())
        before = {run_id: self.jobs_cache.get(run_id) for run_id in active}
        jobs = {run_id: self._jobs_of(run_id, run, now, reads.get(run_id), run_id in unchanged, queue_received)
                for run_id, run in active.items()}
        # Marks go only with a read that succeeded: a failed one is tried again at the next poll.
        # Each is (when it was read, the queue rows then, since when the reads show those rows).
        known, self.jobs_marks = self.jobs_marks, {}
        for run_id in active:
            mark = known.get(run_id)
            if self.jobs_cache.get(run_id) is not before[run_id]:
                same = mark is not None and mark[1] == marks.get(run_id)
                mark = (now, marks.get(run_id), mark[2] if same else now)
            self.jobs_marks[run_id] = mark
        return jobs

    def _head_jobs(self, run: dict, now: int) -> list[dict]:
        """The jobs of a run on a PR's head, whose record was just read from the forge.

        A finished run whose record is the same as when its jobs were read, all finished, still has those
        jobs. Only a caller with a new record may use this: `active` can hold a record from before a rerun.
        """
        run_id = run["id"]
        cached = self.jobs_cache.get(run_id)
        kept, stamp = self.jobs_finished.get(run_id) or (None, None)
        if (cached and kept is cached and stamp == _finished_stamp(run, cached[1])
                and 0 <= now - cached[0] < FINISHED_JOBS_SECONDS):
            self._operations_note(f"forge:jobs:{run_id}", success=True, ttl=90,
                                  coverage={"repo": run.get("repo") or self.home, "run_id": run_id, "complete": True,
                                            "cache_revalidated": True})
            return cached[1]
        jobs = self._jobs_of(run_id, run, now)
        read = self.jobs_cache.get(run_id)
        if read is not cached and (stamp := _finished_stamp(run, jobs)):  # read after the record, not before it
            self.jobs_finished[run_id] = (read, stamp)
        return jobs

    def _jobs_of(self, run_id: int, run: dict, now: int, read: Future | None = None,
                 unchanged: bool = False, confirmed: int | None = None) -> list[dict]:
        """A run's jobs: read again when _jobs_due says so.

        A concluded run can still hold a waiting job (a runner would pick it up
        only to skip it), so it stays listed, but its jobs rarely change. ``read``
        is the run's forge read when it was already made, finished, by _run_jobs.
        """
        cached = self.jobs_cache.get(run_id)
        live = run.get("status") in ("running", "waiting", "blocked")
        repo = run.get("repo") or self.home
        if not _jobs_due(cached, run, now, unchanged):
            if live:  # this poll's queue listing shows its jobs as they were read
                self._operations_note(f"forge:jobs:{run_id}", success=True, now=now if confirmed is None else confirmed, ttl=15,
                                      coverage={"repo": repo, "run_id": run_id, "complete": True,
                                                "cache_revalidated": True})
            return cached[1]
        try:
            jobs = read.result() if read is not None else self.forge.run_jobs(run_id, repo)
        except ForgejoError as error:
            self._failed(repo, "run jobs", f"run {run_id}: {error}")
            self._operations_note(f"forge:jobs:{run_id}", success=False, coverage={"repo": repo, "run_id": run_id, "complete": False})
            return cached[1] if cached else []
        self._operations_note(f"forge:jobs:{run_id}", success=True, ttl=15 if live else 90,
                              coverage={"repo": repo, "run_id": run_id, "complete": True})
        self._succeeded(repo, "run jobs")
        self.jobs_cache[run_id] = (now, jobs)
        return jobs

    def _refresh_repos(self, now: int) -> None:
        """Which repositories to watch, and each one's default branch, from the org listing."""
        self.last["repos"] = now
        try:
            listing = self.forge.org_repos()
        except ForgejoError as error:  # keep watching what we watched
            self._failed(self.forge.org, "org listing", error)
            self._operations_note("forge:repositories", success=False, ttl=SOURCE_SECONDS + 30)
            return
        self._operations_note("forge:repositories", success=True, ttl=SOURCE_SECONDS + 30)
        self._succeeded(self.forge.org, "org listing")
        repos = watched_repos(self.config, self.forge.org, listing)
        branches = {repo["full_name"]: repo.get("default_branch") or "main" for repo in listing or []
                    if repo.get("full_name")}
        if self.home:
            branches[self.home] = self.config.get("branch") or branches.get(self.home, "main")
        with self.lock:
            self.repos, self.branches = repos, branches

    def source_branch(self, repo: str) -> str:
        """The branch the collector reads a repository's workflows, roster and catalog from."""
        return self.branches.get(repo) or (self.config.get("branch") if repo == self.home else None) or "main"

    def workflow_dirs(self, repo: str) -> tuple:
        return ((self.config["workflows_dir"],) if repo == self.home and self.config.get("workflows_dir")
                else WORKFLOW_DIRS)

    def _refresh_sources(self) -> dict[str, str]:
        """Each watched repository's workflows (and the home repository's roster), when its branch moved.

        Returns the branch head read for each repository this refresh, whether or not its workflows
        parsed, for the steps that follow the same heads (the job catalog)."""
        workflows = {repo: flows for repo, flows in self.workflows.items() if repo in self.repos}
        heads = {repo: head for repo, head in self.source_heads.items() if repo in self.repos}
        roster, changed = self.roster, len(workflows) != len(self.workflows)
        observed = {}
        for repo in self.repos:
            branch = self.source_branch(repo)
            try:
                head = self.forge.head(branch, repo)
                if head:
                    observed[repo] = head
                if head and head == heads.get(repo):
                    self._operations_note(f"forge:workflows:{repo}", success=True, ttl=SOURCE_SECONDS + 30,
                                          coverage={"repo": repo, "head": head, "cache_revalidated": True})
                    continue
                if repo == self.home:
                    workflows[repo], roster = load_sources(self.forge, head or branch, self.config, repo)
                else:
                    workflows[repo] = load_workflows(self.forge, head or branch, repo)
                heads[repo], changed = head, True
                self._succeeded(repo, "workflows")
                self._operations_note(f"forge:workflows:{repo}", success=True, ttl=SOURCE_SECONDS + 30,
                                      coverage={"repo": repo, "head": head})
            except ForgejoError as error:  # an empty repository has no branch: no workflows either
                if error.status == 404:
                    changed = changed or repo in workflows
                    workflows.pop(repo, None)
                    self._succeeded(repo, "workflows")
                    self._operations_note(f"forge:workflows:{repo}", success=True, ttl=SOURCE_SECONDS + 30,
                                          coverage={"repo": repo, "missing": True})
                else:
                    self._failed(repo, "workflows", error)
                    self._operations_note(f"forge:workflows:{repo}", success=False, ttl=SOURCE_SECONDS + 30)
            except Exception as error:  # noqa: BLE001 - one repository's unreadable workflow is that repository's
                # A parse refusal (ValueError) is most often cifleet/runner_fleet.py behind plurx's
                # validation/runner_fleet.py: a new runner role or selector shape. Keep the last good
                # workflows and roster; the head is not recorded, so the next source refresh retries.
                self._operations_note(f"forge:workflows:{repo}", success=False, ttl=SOURCE_SECONDS + 30)
                self._failed(repo, "workflows", "cannot parse its workflows — is cifleet/runner_fleet.py behind "
                                                f"plurx's validation/runner_fleet.py? ({branch}: {error!r})")
        if changed:
            with self.lock:
                self.workflows = workflows
                self.needs = fleet.Needs(workflows)
                self.roster = roster
                self.source_heads = heads
        return observed

    def _follow_catalogs(self, heads: dict[str, str]) -> None:
        """Keep every repository's job catalog on the branch head the source refresh just read.

        A sync only refreshes the definitions read from the workflows (declared limits, images, which
        jobs exist) and keeps operator profiles, names and image assignments, so following the branch
        needs no operator. Without this the definitions stayed at the last manual Sync from Forgejo:
        on 2026-12-19 example/api's were 15 days old, and the save_job guard and the catalog_undersized
        finding judged profiles against workflows main no longer had. A repository with no catalog yet
        is left alone: its first sync is an operator's choice. A failed sync is shown as the
        repository's "catalog sync" error and retried at the next source refresh, since the stored
        commit still differs from the head.
        """
        if self.catalog is None:
            return
        for repo, head in heads.items():
            branch, commit = self.source_branch(repo), None
            try:
                revision, commit = self.catalog.source(repo, branch)
                if not revision or commit == head:  # an operator's sync may have caught up after a failure
                    self._succeeded(repo, "catalog sync")
                    continue
                definitions = catalog.read_definitions(self.forge, repo, branch, self.workflow_dirs(repo), head=head)
                self.catalog.apply(repo, branch, {"action": "sync", "revision": revision}, CATALOG_ACTOR,
                                   int(self.clock()), definitions=definitions)
                self._succeeded(repo, "catalog sync")
            except catalog.Conflict:
                continue  # an operator saved between the read and the write; the next refresh syncs
            except Exception as error:  # noqa: BLE001 - one repository's catalog is that repository's
                self._failed(repo, "catalog sync", f"catalog stays at {(commit or 'nothing')[:12]}, "
                                                   f"{branch} is at {head[:12]}: {error!r}")

    def _refresh_prs(self, now: int, live_jobs: dict, active: dict, budget: float = PR_SLICE_SECONDS) -> None:
        repos = tuple(self.repos)
        if self._pr_refresh is None or repos != self._pr_refresh_repos:
            self._pr_refresh = self._pr_steps(repos)
            self._pr_refresh_repos = repos
            next(self._pr_refresh)  # park before the first unit of work
        live_shas = {run.get("commit_sha") for run in active.values() if run.get("status") in prs.LIVE}
        deadline = time.monotonic() + budget
        token = PR_REQUEST_DEADLINE.set(deadline)
        try:
            while time.monotonic() < deadline:
                if self._pr_refresh.send((now, live_jobs, active, live_shas)) is False:
                    break
        except StopIteration:
            self._pr_refresh = None
        except Exception:
            self._pr_refresh = None
            raise
        finally:
            PR_REQUEST_DEADLINE.reset(token)

    def _pr_steps(self, repos):
        """Every watched repository's open PRs, the runs on each head commit and their jobs.

        Per PR: one runs call (Forgejo filters by head_sha) and one commit-status
        call — but a PR whose head commit has not moved, has no active run and was
        read under PR_SETTLED_SECONDS ago keeps what was read. A run's jobs come
        from this poll when the run is active, else from the jobs cache. Branch
        protection is re-read every SOURCE_SECONDS; a failed read other than 403/404
        keeps the last good rules. A repository whose PR list fails keeps the PRs it
        last showed for ERROR_TTL; failed PR lists back off per repository from
        60 to 300 seconds without renewing cached evidence. Nothing here can fail
        the poll: any error is the repository's, or that PR's.
        """
        previous: dict[tuple, dict] = {(pull["repo"], pull["number"]): pull for pull in self.pulls}
        now, live_jobs, active, live_shas = yield
        pulls, keep, seen, loaded = [], set(), set(), set()
        self.pr_list_backoff = {repo: value for repo, value in self.pr_list_backoff.items() if repo in self.repos}

        def retain_recent(repo):
            # A skipped request is not a new observation or an extension of freshness.
            if now - self.pulls_read.get(repo, now) < ERROR_TTL:
                old = [pull for key, pull in previous.items() if key[0] == repo]
                pulls.extend(old)
                keep.update(run_id for pull in old for run_id in pull.get("jobs", {}))
                seen.update((repo, pull["number"]) for pull in old)

        # A full list for a busy repository can take longer than the core poll's
        # enrichment slice. Prefetch bounded reads and only consume completed futures.
        for repo, pending in list(self._pr_list_pending.items()):
            if repo not in repos and (pending.cancel() or pending.done()):
                del self._pr_list_pending[repo]
        if self.pr_list_executor is not None:
            for repo in repos:
                if repo not in self._pr_list_pending and now >= self.pr_list_backoff.get(repo, (0, 0))[1]:
                    self._pr_list_pending[repo] = self.pr_list_executor.submit(
                        self.forge.open_pulls, repo, pages=PR_PAGES)

        for repo in repos:
            now, live_jobs, active, live_shas = yield
            delay, retry_at = self.pr_list_backoff.get(repo, (0, 0))
            if now < retry_at:
                retain_recent(repo)
                continue
            pending = self._pr_list_pending.get(repo)
            if pending is not None:
                while not pending.done():
                    now, live_jobs, active, live_shas = yield False
                del self._pr_list_pending[repo]
            try:
                rows = pending.result() if pending is not None else self.forge.open_pulls(repo, pages=PR_PAGES)
            except Exception as error:  # noqa: BLE001 - a timeout or odd reply is this repository's, not the poll's
                if isinstance(error, ForgejoError) and error.status == 404:
                    self.pr_list_backoff.pop(repo, None)
                    self._succeeded(repo, "pulls")
                    loaded.add(repo)
                    continue  # pull requests are off in that repository
                delay = min(max(PR_RETRY_SECONDS, delay * 2), PR_RETRY_MAX)
                self.pr_list_backoff[repo] = (delay, int(self.clock()) + delay)
                self._failed(repo, "pulls", error)
                retain_recent(repo)
                continue
            self.effort.observe(rows)
            self.pr_list_backoff.pop(repo, None)
            self.pulls_read[repo] = now
            loaded.add(repo)
            if len(rows) >= PR_PAGES * PAGE_SIZE:
                self._failed(repo, "pulls", f"over {len(rows)} open PRs; showing the {len(rows)} updated last")
            else:
                self._succeeded(repo, "pulls")
            if rows and (repo not in self.protections or now - self.protections_at.get(repo, 0) >= SOURCE_SECONDS):
                now, live_jobs, active, live_shas = yield
                rules, problem = read_protections(self.forge, repo)
                if problem:  # a transient failure: keep the last good rules, try again next refresh
                    self._failed(repo, "branch protection", problem)
                    self.protections.setdefault(repo, None)
                else:
                    self.protections[repo], self.protections_at[repo] = rules, now
                    self._succeeded(repo, "branch protection")
            broken = False
            for pull in rows:
                now, live_jobs, active, live_shas = yield
                key = (repo, pull["number"])
                seen.add(key)
                pull = dict(pull, conflict=self._conflict(key, pull))
                old = previous.get(key)
                settled = (old and old.get("head_sha") == pull["head_sha"] and pull["head_sha"] not in live_shas
                           and not any((active.get(run["id"]) or {}).get("status") in prs.LIVE
                                       for run in old.get("runs", []))
                           and now - old.get("read_at", 0) < PR_SETTLED_SECONDS
                           and key not in self.lane_keys  # a requested head is read every refresh
                           and all(run.get("status") not in prs.LIVE for run in old.get("runs", [])))
                if settled:
                    pull = dict(pull, **{k: old[k] for k in ("runs", "jobs", "status", "approvals", "read_at")})
                else:
                    try:
                        lane_request = (self.lane.store.latest(repo, pull["number"], pull["head_sha"])
                                        if key in self.lane_keys else None)
                        pull = dict(gather_pr(self.forge, pull, self.protections.get(repo),
                                              lambda run: live_jobs[run["id"]] if run["id"] in live_jobs
                                              else self._head_jobs(run, now),
                                              lane_request=lane_request, lane_config=self.lane.config), read_at=now)
                    except Exception as error:  # noqa: BLE001 - one PR's failure is that PR's
                        broken = True
                        self._failed(repo, "pr checks", f"#{pull['number']}: {error!r}"[:300])
                        pull = dict(pull, **({k: old[k] for k in ("runs", "jobs", "status", "approvals", "read_at")}
                                             if old and old.get("head_sha") == pull["head_sha"] else {"runs": [], "jobs": {}, "status": {}, "approvals": None,
                                                          "read_at": 0}))
                keep.update(pull["jobs"])
                pulls.append(pull)
            if not broken:
                self._succeeded(repo, "pr checks")
        with self.lock:
            self.pulls = pulls
            self._pr_repos_published.intersection_update(repos)
            self._pr_repos_published.update(loaded)
            self.pr_repos_loaded = set(loaded)
            self.pr_runs = keep
            for gone in [key for key in self.mergeable_false if key not in seen]:
                del self.mergeable_false[gone]
            for repo in [r for r in self.protections if r not in self.repos]:
                self.protections.pop(repo, None)
                self.protections_at.pop(repo, None)
            for run_id in [r for r in self.jobs_cache if r not in self.runs and r not in keep]:
                del self.jobs_cache[run_id]
            self.jobs_finished = {r: kept for r, kept in self.jobs_finished.items() if r in self.jobs_cache}

    def _conflict(self, key: tuple, pull: dict):
        """A non-draft PR is in conflict once two reads of the same head commit say unmergeable.

        Forgejo answers mergeable=false while it re-checks after every push to the
        head or the base, and for every WIP: PR; one read is not a conflict.
        """
        if prs.is_draft(pull):
            self.mergeable_false.pop(key, None)
            return None
        if pull.get("mergeable") is False:
            if self.mergeable_false.get(key) == pull["head_sha"]:
                return True
            self.mergeable_false[key] = pull["head_sha"]
            return None
        self.mergeable_false.pop(key, None)
        return False if pull.get("mergeable") else None

    def pr_detail(self, repo: str, number: int) -> dict:
        """One PR as the snapshot shows it, plus every run recorded for it."""
        snapshot = self.snapshot or {}
        pr = next((p for p in self.prs_full if p.get("repo") == repo and p.get("number") == number), None)
        key = effort_links.pr_key(repo, number)
        return {"pr": pr, "effort": (snapshot.get("pr_efforts") or {}).get(key), "history": self.store.pr_runs(repo, f"#{number}"),
                "lane": dict(self.lane.pr_state(repo, number), events=self.lane.store.events(repo=repo, pr=number, limit=50))}

    # -- the requested lane --------------------------------------------------
    def _attach_batches(self, config: dict) -> None:
        """Batch execution needs ci-fleet's own lane identity (`lane.bot_token_file`); without it requests run solo."""
        lane_config = config.get("lane") or {}
        path = lane_config.get("bot_token_file")
        self.lane_bot_error = None
        if not path and os.environ.get("CREDENTIALS_DIRECTORY") \
                and Path(os.environ["CREDENTIALS_DIRECTORY"], "lane.token").is_file():
            path = "$CREDENTIALS_DIRECTORY/lane.token"  # installed by fleet-install --lane-token-file
        # The same identity cancels compiles beyond the queue bound (cifleet.compile_guard).
        self.fleet_token, self.compile_guard_error = "", None
        if path:
            try:
                self.fleet_token = Path(os.path.expandvars(os.path.expanduser(path))).read_text().strip()
            except OSError as error:
                self.compile_guard_error = f"lane bot token unreadable ({error.__class__.__name__})"
        if not self.fleet_token and not self.compile_guard_error:
            self.compile_guard_error = "no ci-fleet forge identity (lane.bot_token_file)"
        if path and not git_supports_merge_tree():
            self.lane_bot_error = "git 2.38 or newer is needed for batch trees (git merge-tree --write-tree): batches do not run"
            path = None
        if path:
            from .lane_forge import BatchForge
            try:
                token = Path(os.path.expandvars(os.path.expanduser(path))).read_text().strip()
            except OSError as error:
                self.lane_bot_error = f"lane bot token unreadable ({error.__class__.__name__}): batches do not run"
                token = ""
            if token:
                git_dir = lane_config.get("git_dir") or str(Path(config.get("db", "/var/lib/ci-fleet/ci-fleet.db"))
                                                            .parent / "lane-git")
                self.lane.attach_batches(BatchForge(
                    self.forge, token, git_dir=git_dir,
                    public_url=self.config.get("forge_public_url", self.config["forge_url"]),
                    label=self.lane.config["label"], workflow=self.lane.config["workflow"]))
        self.lane_keys = self._lane_watch()

    def _lane_watch(self) -> set[tuple]:
        """PRs the refresh reads every time: requested heads and batch PRs in flight."""
        keys = {(r["repo"], r["pr"]) for r in self.lane.store.active()}
        if self.lane.batches is not None:
            keys |= {(n["repo"], n["pr"]) for n in self.lane.batches.in_flight() if n.get("pr")}
        return keys

    def lane_view(self) -> dict:
        now = int(self.clock())
        view = self.lane.overview(now)
        view.update(queue=self.lane.queue(), sessions=self.lane.sessions(now), history=self.lane.history(now),
                    flakes=self.lane.flakes(now), controller_log=self.lane.controller_log(),
                    error=self.lane_error, fresh=self.fresh())
        if self.lane_bot_error:
            view["built"] = dict(view["built"], why=self.lane_bot_error)
        return view

    def _lane_label(self, repo: str, token: str) -> int:
        """The lane label's id in `repo`, made with the caller's token when it does not exist yet."""
        if repo in self.lane_label_ids:
            return self.lane_label_ids[repo]
        name = self.lane.config["label"]
        for page in range(1, 11):
            rows = json.loads(self.forge._request("GET", self.forge.repo_path("/labels", repo),
                                                  {"page": page, "limit": 50}, token=token) or b"[]")
            found = next((row for row in rows if row.get("name") == name), None)
            if found or len(rows) < 50:
                break
        if not found:
            found = json.loads(self.forge._request("POST", self.forge.repo_path("/labels", repo), token=token, body={
                "name": name, "color": "#8d9eff",
                "description": "ci-fleet requested lane: run the heavy lane once for this head"}))
        self.lane_label_ids[repo] = found["id"]
        return found["id"]

    def lane_request(self, token: str, body: dict) -> dict:
        repo, pr, head = body.get("repo") or self.home, body.get("pr"), body.get("head")
        if set(body) - {"repo", "pr", "head", "session", "solo"}:
            raise lane_mod.LaneError(400, "a request has repo, pr, head, session and solo only")
        if not isinstance(body.get("solo", False), bool):
            raise lane_mod.LaneError(400, "solo must be true or false")
        lane_mod.check_request(repo, pr, head, body.get("session"))
        if repo not in self.repos:
            raise lane_mod.LaneError(404, f"{repo} is not a repository this collector watches")
        login, _ = self.operator(token)
        if not self.may_write_repo(token, repo):
            raise lane_mod.LaneError(403, f"{login} may not write to {repo}")
        pull = self.forge.get(self.forge.repo_path(f"/pulls/{pr}", repo))
        # Adopt a requested run already going, wait while the head cannot be labelled, else label
        # (lane.readiness); the request's run is then the first lane run above the floor.
        from .lane_forge import head_state
        ready = lane_mod.readiness(head_state(self.forge, repo, pr, head, self.lane.config),
                                   repo, pr, head, self.lane.config)
        issue = self.forge.repo_path(f"/issues/{pr}/labels", repo)

        def relabel(present: bool) -> None:
            # Removing first makes the add a fresh label event: the lane runs on that event.
            def apply(label):
                if present:
                    self.forge._request("DELETE", f"{issue}/{label}", token=token)
                self.forge._request("POST", issue, token=token, body={"labels": [label]})
            try:
                apply(self._lane_label(repo, token))
            except ForgejoError as error:
                if error.status not in (404, 422):
                    raise
                self.lane_label_ids.pop(repo, None)  # the label was deleted or recreated: look it up again
                apply(self._lane_label(repo, token))

        request, outcome = self.lane.request(actor=login, session=body.get("session"), repo=repo, pr=pr, head=head,
                                             pull=pull, label_ops=relabel, ready=ready, solo=body.get("solo", False))
        if outcome == "waiting":
            # Nothing was labelled or recorded. A refusal, so a client that does not know to ask again
            # never takes it for a started run; `ci-fleet lane request` asks again until it labels.
            raise lane_mod.LaneError(409, request["line"], detail={"outcome": "waiting", "state": "waiting",
                                                                   "reason": request["reason"]})
        self.lane_keys.add((repo, pr))
        return dict(self.lane.pr_state(repo, pr, head), outcome=outcome, started=outcome == "started")

    def _release_operator(self, token: str, app_id) -> str:
        """Who may build, cancel or pause an app: an operator of the fleet who may push to its repository."""
        app = self.releases.by_id.get(app_id)
        if app is None:
            raise releases.ReleaseError(404, "no such app")
        login, can_write = self.operator(token)
        if not can_write or (app["repo"] and not self.may_write_repo(token, app["repo"])):
            raise releases.ReleaseError(403, f"{login} may not release {app['name']}")
        return login

    def release_action(self, action: str, token: str, body: dict) -> dict:
        if action == "request":
            return self.releases.request(
                actor=self._release_operator(token, body.get("app")), body=body,
                refresh=lambda app: self.releases.refresh(self.forge, app),
                start=lambda app, inputs: self.forge.dispatch(app["workflow"], inputs, token, app["repo"]))
        if action == "pause":
            return self.releases.pause(actor=self._release_operator(token, body.get("app")), body=body)
        row = self.releases.one("SELECT app FROM release_requests WHERE id=?", (body.get("id"),)) \
            if isinstance(body.get("id"), int) else None
        if row is None:
            raise releases.ReleaseError(404, "no such request")
        return self.releases.cancel(
            actor=self._release_operator(token, row["app"]), request_id=body["id"], reason=body.get("reason"),
            status=lambda app, run_id: self.forge.run(run_id, app["repo"]).get("status"),
            stop=lambda app, run_id: self.forge.cancel_run(run_id, token, app["repo"]))

    def lane_leave(self, token: str, body: dict) -> dict:
        repo, pr = body.get("repo") or self.home, body.get("pr")
        if isinstance(pr, bool) or not isinstance(pr, int) or pr <= 0 or repo not in self.repos:
            raise lane_mod.LaneError(400, "give a watched repo and a PR number")
        login, _ = self.operator(token)
        if not self.may_write_repo(token, repo):
            raise lane_mod.LaneError(403, f"{login} may not write to {repo}")
        label = self._lane_label(repo, token)

        def unlabel(request: dict) -> None:
            try:
                self.forge._request("DELETE", self.forge.repo_path(f"/issues/{pr}/labels/{label}", repo), token=token)
            except ForgejoError as error:
                if error.status != 404:
                    raise
            # Removing the only label starts and cancels nothing: cancel the request's run itself.
            if request.get("run_id"):
                try:
                    self.forge.cancel_run(request["run_id"], token, repo)
                except ForgejoError as error:
                    if error.status not in (404, 409, 422):
                        raise

        return lane_mod.public(self.lane.leave(actor=login, repo=repo, pr=pr, label_ops=unlabel))

    def _observe_lane(self, pulls: list[dict], loaded: set, now: int, budget: float = PR_HEAD_CONFIRM_SECONDS) -> None:
        # A sliced PR refresh can publish a list fetched before the lane request.
        # Resolve missing or changed PRs with one direct read per PR, within the PR read budget.
        deadline = time.monotonic() + min(budget, PR_HEAD_CONFIRM_SECONDS)
        confirmed = {}

        def direct_pull(repo: str, pr: int) -> dict | None:
            key = (repo, pr)
            if key not in confirmed:
                confirmed[key] = None
                if time.monotonic() >= deadline:
                    return None
                token = PR_REQUEST_DEADLINE.set(deadline)
                try:
                    pull = self.forge.get(self.forge.repo_path(f"/pulls/{pr}", repo))
                except ForgejoError:
                    return None
                finally:
                    PR_REQUEST_DEADLINE.reset(token)
                if isinstance(pull, dict) and pull.get("number") == pr:
                    confirmed[key] = pull
            return confirmed[key]

        def confirm_closed(repo: str, pr: int) -> bool:
            return (direct_pull(repo, pr) or {}).get("state") == "closed"

        def confirm_head(repo: str, pr: int) -> str | None:
            pull = direct_pull(repo, pr)
            head = pull.get("head") if pull and pull.get("state") == "open" else None
            sha = head.get("sha") if isinstance(head, dict) else None
            return sha if isinstance(sha, str) and lane_mod.SHA.fullmatch(sha) else None

        self.lane.observe(pulls, self.snapshot, now, repos=loaded, confirm_closed=confirm_closed,
                          confirm_head=confirm_head)

    def lane_operator(self, token: str, address: str) -> str:
        """Mode and settings changes: an operator of the fleet, from a control network."""
        if not self.allowed_address(address):
            raise lane_mod.LaneError(403, "lane controls are accepted only from the control networks")
        login, can_write = self.operator(token)
        if not can_write:
            raise lane_mod.LaneError(403, f"{login} may not operate the fleet")
        return login

    def _expire_runs(self, now: int, active: dict) -> None:
        # Keep finished runs for two hours so "superseded" can see newer runs.
        for run_id in list(self.runs):
            stopped = fleet.iso_seconds(self.runs[run_id].get("stopped"))
            if run_id not in active and stopped and now - stopped > 7200:
                del self.runs[run_id]
                if run_id not in self.pr_runs:  # still a PR's head run: the PR view reads its jobs
                    self.jobs_cache.pop(run_id, None)

    @staticmethod
    def _wait_identity(job: dict) -> tuple:
        return tuple(job.get(key) for key in ("repo", "repo_id", "run_id", "id", "attempt"))

    @staticmethod
    def _checkpoint_identity(identity: tuple) -> bool:
        repo, *ids = identity
        return (isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repo) is not None
                and all(type(value) is int and 0 < value < 2**63 for value in ids))

    def _restore_wait_checkpoint(self, received: int, complete: bool, queue: list[dict], run_jobs) -> dict:
        if not complete:
            self._fence_wait_checkpoint()
        if self._wait_checkpoint_loaded:
            return {}
        if complete and not queue:
            # An authoritative empty queue supersedes the checkpoint without a read.
            self._finish_wait_restore()
            return {}
        if not self._fence_wait_restore(complete, queue, run_jobs):
            self._finish_wait_restore()
            return {}
        if not complete or (self._wait_checkpoint_retry_at is not None and received < self._wait_checkpoint_retry_at):
            return {}
        try:
            fence = self.store.meta(WAIT_CHECKPOINT_FENCE_KEY)
            checkpoint = (self.store.meta(WAIT_CHECKPOINT_KEY, max_bytes=WAIT_CHECKPOINT_BYTES)
                          if fence is None or fence == self._wait_fence_owner else None)
        except sqlite3.Error:
            self._wait_checkpoint_retry_at = received + WAIT_CHECKPOINT_HEARTBEAT
            self._fence_wait_checkpoint()
            return {}
        except (ValueError, RecursionError):
            checkpoint = None
        seen, present = self._wait_restore_seen, self._wait_restore_present
        self._finish_wait_restore()
        if not isinstance(checkpoint, dict) or checkpoint.get("forge") != self._wait_forge:
            return {}
        at, rows = checkpoint.get("received"), checkpoint.get("rows")
        if (type(at) is not int or not 0 < at <= received or received - at > WAIT_CHECKPOINT_MAX_GAP
                or not isinstance(rows, list) or len(rows) > WAIT_CHECKPOINT_ROWS):
            return {}
        recovered = {}
        job_ids = set()
        for row in rows:
            if not isinstance(row, list) or len(row) != 6:
                return {}
            identity, first = tuple(row[:5]), row[5]
            if (not self._checkpoint_identity(identity) or identity[3] in job_ids
                    or type(first) is not int or not 0 < first <= at):
                return {}
            if identity in present and seen.get(identity[3]) == identity:
                recovered[identity] = first
            job_ids.add(identity[3])
        return recovered

    def _fence_wait_checkpoint(self) -> None:
        if self._wait_fenced:
            return
        try:
            self.store.fence_meta(WAIT_CHECKPOINT_FENCE_KEY, self._wait_fence_owner)
        except sqlite3.Error:
            return
        # An existing fence remains associated with its original process.
        self._wait_fenced = True

    def _fence_wait_restore(self, complete: bool, queue: list[dict], run_jobs) -> bool:
        # Absence is evidence only on a complete queue read. A fresh run-jobs
        # response can still show a blocked or picked-up job in a partial queue.
        observed = {}
        for job in queue:
            identity = self._wait_identity(job)
            job_id = identity[3]
            if type(job_id) is not int or job_id <= 0:
                continue
            observed[job_id] = (identity if job_id not in observed and job["status"] == "waiting"
                                and self._checkpoint_identity(identity) else None)
            if len(observed) > WAIT_CHECKPOINT_ROWS:
                return False
        for job in run_jobs:
            job_id = job.get("id")
            if type(job_id) is int and job_id > 0 and job["status"] in FINISHED | {"blocked", "running"}:
                observed[job_id] = None
                if len(observed) > WAIT_CHECKPOINT_ROWS:
                    return False
        for job_id, identity in observed.items():
            previous = self._wait_restore_seen.setdefault(job_id, identity)
            if previous != identity:
                self._wait_restore_seen[job_id] = None
            if len(self._wait_restore_seen) > WAIT_CHECKPOINT_ROWS:
                return False
        if complete:
            current = {identity for identity in observed.values() if identity is not None}
            if self._wait_restore_present is None:
                self._wait_restore_present = current
            else:
                self._wait_restore_present.intersection_update(current)
        return True

    def _finish_wait_restore(self) -> None:
        self._wait_checkpoint_loaded = True
        self._wait_restore_seen = {}
        self._wait_restore_present = None

    def _save_wait_checkpoint(self, received: int, complete: bool, queue: list[dict]) -> None:
        if not complete or not self._wait_checkpoint_loaded:
            return
        rows = []
        if len(self._waiting_attempts) <= WAIT_CHECKPOINT_ROWS:
            waiting_ids = [job.get("id") for job in queue if job["status"] == "waiting"]
            if len(waiting_ids) == len(set(waiting_ids)):
                rows = [(*identity, self.waiting_since[job_id])
                        for job_id, identity in self._waiting_attempts.items()
                        if self._checkpoint_identity(identity) and 0 < self.waiting_since[job_id] <= received]
                rows.sort()
        previous = self._wait_checkpoint
        if (not self._wait_fenced and previous is not None and previous["rows"] == rows
                and (not rows or 0 <= received - previous["received"] < WAIT_CHECKPOINT_HEARTBEAT)):
            return
        checkpoint = {"forge": self._wait_forge, "received": received, "rows": rows}
        try:
            self.store.set_meta(WAIT_CHECKPOINT_KEY, checkpoint, clear_key=WAIT_CHECKPOINT_FENCE_KEY)
        except sqlite3.Error:
            self._fence_wait_checkpoint()
            return  # Optional replay state cannot interrupt collection.
        self._wait_checkpoint = checkpoint
        self._wait_fenced = False

    def _note_waits(self, now: int, run_jobs: dict, queue: list[dict], *, recovered=None) -> None:
        live = set()
        for jobs in run_jobs.values():
            for job in jobs:
                if job["status"] in ("waiting", "blocked", "running"):
                    live.add(job["id"])
                    self.first_seen.setdefault(job["id"], now)
        for job_id in list(self.first_seen):
            if job_id not in live:
                del self.first_seen[job_id]
        # The queue reports the live attempt even when the run's job list is cached.
        waiting = [job for job in queue if job["status"] == "waiting"]
        ready = {job["id"]: self._wait_identity(job) for job in waiting}
        recovered = recovered if len(ready) == len(waiting) and recovered else {}
        self.waiting_since = {
            job_id: min(self.waiting_since.get(job_id, now) if self._waiting_attempts.get(job_id) == identity else now,
                        recovered.get(identity, now) if self._checkpoint_identity(identity) else now)
            for job_id, identity in ready.items()
        }
        self._waiting_attempts = ready
        self.running_observations = {
            job["task_id"]: (self.running_observations.get(job["task_id"], (now, now))[0], now)
            for job in queue if job["status"] == "running" and job.get("task_id")
        }

    def _note_idle(self, now: int, runners: list[dict]) -> None:
        for runner in runners:
            if runner["status"] == "idle":
                self.idle_since.setdefault(runner["name"], now)
            else:
                self.idle_since.pop(runner["name"], None)
            if runner["status"] == "offline":
                self.offline_since.setdefault(runner["name"], now)
            else:
                self.offline_since.pop(runner["name"], None)
        names = {runner["name"] for runner in runners}
        self.offline_since = {name: since for name, since in self.offline_since.items() if name in names}

    def _place_running(self, queue, running_tasks, active, run_jobs, now: int) -> None:
        """Which runner took each running job, from line 1 of its log (docs/OPERATIONS.md, "Sources").

        A missing log may still appear while its task is running. Retry after
        FIRST_LOG_RETRY, then at LOG_RETRY intervals, and record task timestamps independently of the log.
        """
        uuids = {runner["uuid"]: runner["name"] for runner in self.runners if runner.get("uuid")}
        live = {job.get("task_id") for job in queue if job["status"] == "running"}
        for task_id in [t for t in self.log_misses if t not in live]:
            del self.log_misses[task_id]
        for job in queue:
            task_id = job.get("task_id")
            if job["status"] != "running" or not task_id:
                continue
            known = self.store.task(task_id) or {}
            if known.get("runner_uuid") == "" and not known.get("runner"):
                self.store.reopen_live_placement(task_id)
            repo = job.get("repo")
            placed = None
            if (repo and not (known.get("runner") or known.get("runner_uuid"))
                    and now - self.log_misses.get(task_id, -LOG_RETRY) >= LOG_RETRY):
                try:
                    observed = self.forge.job_runner(job["id"], repo)
                except ForgejoError as error:
                    self._failed(repo, "job log", f"task {task_id}: {error}")
                else:
                    if observed and observed[2] == task_id:
                        placed = observed
                        self._succeeded(repo, "job log")
                if placed:
                    self.log_misses.pop(task_id, None)
                else:
                    self.log_misses[task_id] = (now if task_id in self.log_misses
                                                else now - LOG_RETRY + FIRST_LOG_RETRY)
            run = active.get(job["run_id"], {})
            task = running_tasks.get(task_id, {})
            name = uuids.get(known.get("runner_uuid")) if not known.get("runner") else None
            times = {"created": fleet.iso_seconds(task.get("created_at")),
                     "started": fleet.iso_seconds(task.get("run_started_at"))} if task else {}
            if placed or name or any(value is not None and value != known.get(key) for key, value in times.items()):
                record = self._task_record(job, run, task, placed, uuids, run_jobs.get(job["run_id"], []))
                if name:
                    record["runner"] = name
                self.store.upsert_task(record)

    def _link_tasks(self, active, run_jobs, now: int, previous: int = 0) -> None:
        """Tie every task of an active run to its job, so a job that started and
        finished between two polls is still placed later from its log.

        A job recorded as running that is now finished stopped between the last
        poll and this one: that is the only exact stop time there is (the forge's
        updated_at moves later whenever it touches the row), so it is kept as one —
        but only when the last poll was moments ago. After a restart or an outage
        `now` can be hours after the stop: then the stop stays bounded, not exact.
        """
        fresh = bool(previous) and now - previous <= 3 * POLL_SECONDS
        for run_id, jobs in run_jobs.items():
            run = active.get(run_id, {})
            for job in jobs:
                if job.get("task_id") and job["status"] in FINISHED | {"running"}:
                    record = self._task_record(job, run, {}, None, {}, jobs)
                    if job["status"] in FINISHED:
                        known = self.store.task(job["task_id"])
                        if fresh and known and known.get("status") == "running" and not known.get("stopped"):
                            record.update(stopped=min(now, record["stopped"] or now), stop_exact=1)
                    self.store.upsert_task(record)

    def _task_record(self, job, run, task, placed, uuids, siblings) -> dict:
        record = {
            "repo": job.get("repo") or run.get("repo"),
            "task_id": job.get("task_id"),
            "job_id": job["id"],
            "repo_id": job.get("repo_id") or (run.get("repository") or {}).get("id"),
            "attempt": job.get("attempt"),
            "run_id": job["run_id"],
            "run_index": run.get("index_in_repo"),
            "workflow": run.get("workflow_id"),
            "pr": run.get("prettyref"),
            "name": job["name"],
            "runs_on": job.get("runs_on") or [],
            "status": job["status"],
            "created": fleet.iso_seconds(task.get("created_at")),
            "started": fleet.iso_seconds(task.get("run_started_at")),
            "stopped": self._stop_bound(job, run, task),
            "ready": self._ready(job, run, siblings),
        }
        if placed:
            record["runner_uuid"] = placed[0]
            record["runner"] = uuids.get(placed[0])
        return record

    @staticmethod
    def _stop_bound(job, run, task) -> int | None:
        """The earliest a finished job's stop can be told from: its task's updated_at,
        and its run's stop once the run has concluded (no job stops after its run)."""
        if job["status"] not in FINISHED:
            return None
        bounds = [fleet.iso_seconds(task.get("updated_at"))]
        if run.get("status") in FINISHED:
            bounds.append(fleet.iso_seconds(run.get("stopped")))
        bounds = [value for value in bounds if value]
        return min(bounds) if bounds else None

    def _ready(self, job, run, siblings) -> int | None:
        ready, exact = fleet.ready_time(job, run, siblings, self.needs, TaskLookup(self.store))
        return ready if exact else None

    def _ingest_finished(self, now: int) -> None:
        for repo in self.repos:
            try:
                tasks = self.forge.tasks(1, repo=repo)
            except ForgejoError as error:
                self._failed(repo, "finished tasks", error)
                continue
            self._succeeded(repo, "finished tasks")
            for task in tasks:
                if task.get("status") in FINISHED:
                    self.store.upsert_task(self._task_times(task))

    def _classify_failures(self, now: int) -> None:
        """Name the cause of a few failed jobs from their logs (cifleet/failures.py).

        Only an answer is recorded. A log the forge says it does not have is believed
        once the job has been stopped for FAILURE_SETTLE; before that, and for any
        other read error, the task stays unread and is asked for again later, with a
        doubling wait so it neither holds the newer logs back nor is given up on.
        """
        self.failure_retry = {task: entry for task, entry in self.failure_retry.items()
                              if entry[2] >= now - FAILURE_DAYS * 86400}
        waiting = [task for task, entry in self.failure_retry.items() if entry[0] > now]
        names = {runner["uuid"]: runner["name"] for runner in self.runners if runner.get("uuid")}
        scaler = None  # the overflow scaler's status, read at most once a poll and only when a log names nothing
        for task in self.store.unclassified_failures(now - FAILURE_DAYS * 86400, FAILURE_LOGS, waiting):
            repo = task.get("repo") or self.home
            try:
                log, cut = self.forge.job_log(task["job_id"], repo, limit=FAILURE_LOG_BYTES)
            except ForgejoError as error:
                gone = isinstance(error, LogGone)
                if not gone:
                    self._failed(repo, "failure logs", error)
                if gone and now - task["stopped"] >= FAILURE_SETTLE:
                    found = {"cause": failures.LOG_GONE, "side": failures.UNKNOWN, "step": "", "line": ""}
                else:
                    misses = self.failure_retry.get(task["task_id"], (0, 0, 0))[1] + 1
                    wait = min(FAILURE_RETRY * 2 ** (misses - 1), FAILURE_RETRY_MAX)
                    self.failure_retry[task["task_id"]] = (now + wait, misses, task["stopped"])
                    continue
            else:
                placed = parse_runner_line(log[:LOG_HEAD_BYTES])
                if placed and placed[2] != task["task_id"]:
                    # The forge keeps one log per job; a re-run replaced this attempt's.
                    found = {"cause": failures.LOG_GONE, "side": failures.UNKNOWN, "step": "",
                             "line": f"the job's log is now task {placed[2]}'s (a later attempt)"}
                else:
                    found = failures.classify(log, cut=cut)
                    if found["cause"] == "unclassified" and cut:
                        found["line"] = f"log longer than {FAILURE_LOG_BYTES} bytes: its end was not read"
            runner = task.get("runner") or names.get(task.get("runner_uuid"))
            if found["cause"] in failures.NO_CAUSE_IN_LOG and (runner or "").startswith(overflow_view.NAME_PREFIX):
                if scaler is None:
                    scaler = self.overflow_status(now)
                document = scaler.get("document")
                vm = overflow_view.spot_lost(document, {**task, "runner": runner})
                written = (document or {}).get("generated_at")
                if vm:
                    found = {"cause": failures.SPOT, "side": failures.RUNNER, "step": found["step"],
                             "line": (f"{vm.get('instance_id')}: spot interruption, drain began "
                                      f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(vm['drain_started']))}"
                                      f"; log: {found['line']}")[:failures.LINE_CHARS]}
                elif (type(written) in (int, float) and written < task["stopped"]
                      and now - task["stopped"] < FAILURE_SETTLE):
                    # The scaler's status was written before this job ended, so a drain may not be in it
                    # yet. A row is written once: ask again rather than record `terminated` for good.
                    misses = self.failure_retry.get(task["task_id"], (0, 0, 0))[1]
                    self.failure_retry[task["task_id"]] = (now + FAILURE_RETRY, misses, task["stopped"])
                    continue
            self.failure_retry.pop(task["task_id"], None)
            self.store.record_failure({
                "task_id": task["task_id"], "job_id": task["job_id"], "repo": repo, "run_index": task.get("run_index"),
                "name": task.get("name"), "runner": runner,
                "stopped": task["stopped"], "classified": now, **found})

    def failures_view(self, *, days: int, repo: str | None = None, now: int | None = None) -> dict:
        """The ledger for the console: causes over `days`, the newest rows, and what is not read yet."""
        now = int(self.clock()) if now is None else now
        since = now - days * 86400
        rows = self.store.failures_since(since, repo, FAILURE_ROWS + 1)
        view = failures.summarize(rows[:FAILURE_ROWS], now=now, days=days)
        view["truncated"] = len(rows) > FAILURE_ROWS  # the counts cover the newest FAILURE_ROWS only
        view["recent"] = rows[:FAILURE_RECENT]
        view["pending"] = self.store.failures_pending(max(since, now - FAILURE_DAYS * 86400), repo)
        view["oldest"] = self.store.failures_oldest()  # the ledger holds nothing before this
        return view

    def job_stats_view(self, *, days: int, repo: str | None = None, tz: str = "UTC") -> dict:
        """How jobs finished over `days` (cifleet/job_stats.py), at most JOB_STATS_SECONDS old. One
        reader computes at a time, so open consoles share one read of the window."""
        zone = job_stats.zone(tz)
        key = (days, repo, tz)
        with self.job_stats_lock:
            now = int(self.clock())
            view = self.job_stats_cache.get(key)
            if view is None or not 0 <= now - view["generated"] < JOB_STATS_SECONDS:
                starts = job_stats.bucket_starts(now, days, zone)
                rows, oldest = self.store.finished_outcomes(starts[0], now, repo)
                view = {"generated": now, "days": days, "tz": tz, "oldest": oldest, **job_stats.summarize(rows, starts)}
                # Pool samples do not say whose jobs waited, so one repository's view has no waiting count.
                waiting = None if repo else self.store.waiting_minutes(starts[0], now)
                view["flow"] = job_stats.flow(rows, waiting, starts, now, days, oldest)
                self.job_stats_cache.pop(key, None)
                self.job_stats_cache[key] = view
                while len(self.job_stats_cache) > JOB_STATS_VIEWS:
                    self.job_stats_cache.pop(next(iter(self.job_stats_cache)))
            return view

    def failures_metrics(self) -> dict | None:
        """The last day for /metrics, or None: a ledger read that fails costs its own families only."""
        try:
            return self.failures_view(days=1)
        except Exception:  # noqa: BLE001
            return None

    def _backfill(self, now: int) -> None:
        """History on first start, rate-limited to every BACKFILL_EVERY polls.

        Task timestamps first (so ready times resolve), then runs and their
        jobs (which link each task to its job), then placement from job logs.
        """
        self.passes += 1
        if self.passes % BACKFILL_EVERY:
            return
        uuids = {runner["uuid"]: runner["name"] for runner in self.runners}
        horizon = now - BACKFILL_DAYS * 86400
        # Stops recorded before ci-fleet knew the forge moves updated_at: bound them by their
        # run's stop, a few runs per step, newest first, each run once.
        for repo, run_id in self.store.suspect_runs(now - 30 * 86400, REPAIR_RUNS, now):
            try:
                run = self.forge.run(run_id, repo)
            except ForgejoError as error:
                if error.status != 404:
                    break  # try again next step
                self.store.clamp_run(run_id, None, now, gone=True)  # nothing to bound it by, ever
                continue
            stop = fleet.iso_seconds(run.get("stopped")) if run.get("status") in FINISHED else None
            self.store.clamp_run(run_id, stop, now)  # unfinished (a re-run): asked again in an hour
        # Newest unplaced tasks first, so recent placement never waits on history.
        for task in self.store.unplaced(BACKFILL_PLACEMENTS):
            try:
                placed = self.forge.job_runner(task["job_id"], task.get("repo") or self.home)
            except LogGone:
                placed = None  # the forge lost this log: stop asking, or it blocks every later step
            except ForgejoError as error:
                if error.status != 403:
                    break  # try again next step
                placed = None  # its repository no longer lets us read logs: stop asking
            if placed and placed[2] != task["task_id"]:
                placed = None  # this job's log now belongs to a different attempt
            # The uuid is the placement; the name is resolved from the live
            # runner list now, or when the record is read later.
            self.store.upsert_task({"task_id": task["task_id"], "runner_uuid": placed[0] if placed else "",
                                    "runner": uuids.get(placed[0]) if placed else None})
        # One step for one repository, the home repository first; its history keeps the
        # meta key it had when it was the only one, so an upgrade does not start over.
        # A repository whose history fails is skipped, backing off, so it never
        # starves the others.
        fresh = {"tasks_page": 1, "runs_page": 1, "tasks_done": False, "runs_done": False}
        for repo in self.repos:
            key = "backfill" if repo == self.home else f"backfill:{repo}"
            state = self.store.meta(key, fresh)
            if state["tasks_done"] and state["runs_done"]:
                continue
            failures, last = self.backfill_failures.get(repo, (0, 0))
            if failures and now - last < min(BACKFILL_BACKOFF * 2 ** (failures - 1), BACKFILL_BACKOFF_MAX):
                continue
            try:
                self._backfill_step(repo, state, uuids, horizon, now)
            except ForgejoError as error:
                self.backfill_failures[repo] = (failures + 1, now)
                self._failed(repo, "history", error)
                continue
            self.backfill_failures.pop(repo, None)
            self._succeeded(repo, "history")
            self.store.set_meta(key, state)
            return

    def _backfill_step(self, repo: str, state: dict, uuids: dict, horizon: int, now: int) -> None:
        if not state["tasks_done"]:
            rows = self.forge.tasks(state["tasks_page"], repo=repo)
            for task in rows:
                self.store.upsert_task(self._task_times(task))
            oldest = min((fleet.iso_seconds(task.get("created_at")) or now for task in rows), default=0)
            state["tasks_done"] = not rows or oldest < horizon
            state["tasks_page"] += 1
        elif not state["runs_done"]:
            runs = self.forge.runs_page(state["runs_page"], BACKFILL_RUNS, repo=repo)
            for run in runs:
                jobs = self.forge.run_jobs(run["id"], repo)
                for job in jobs:
                    if job.get("task_id"):
                        self.store.upsert_task(self._task_record(job, run, {}, None, uuids, jobs))
            oldest = min((fleet.iso_seconds(run.get("created")) or now for run in runs), default=0)
            state["runs_done"] = not runs or oldest < horizon
            state["runs_page"] += 1

    # -- per-repository errors -------------------------------------------------
    def _failed(self, repo: str, source: str, error) -> None:
        self.errors[(repo, source)] = (int(self.clock()), f"{source}: {error}"[:300])

    def _succeeded(self, repo: str, source: str) -> None:
        self.errors.pop((repo, source), None)

    def repo_errors(self, now: int) -> dict[str, str]:
        """repo (or org) -> its current errors, newest first; expired entries are dropped."""
        for key in [key for key, (when, _) in self.errors.items() if now - when > ERROR_TTL]:
            del self.errors[key]
        grouped: dict[str, list[tuple[int, str]]] = {}
        for (repo, _), entry in self.errors.items():
            grouped.setdefault(repo, []).append(entry)
        return {repo: "; ".join(text for _, text in sorted(entries, reverse=True)) for repo, entries in grouped.items()}

    def _task_times(self, task: dict) -> dict:
        return {
            "repo": task.get("repo"),
            "task_id": task["id"], "name": task.get("name"), "status": task.get("status"),
            "run_index": task.get("run_number"),
            "pr": task.get("head_branch") if str(task.get("head_branch", "")).startswith("#") else None,
            "created": fleet.iso_seconds(task.get("created_at")),
            "started": fleet.iso_seconds(task.get("run_started_at")),
            "stopped": fleet.iso_seconds(task.get("updated_at")) if task.get("status") in FINISHED else None,
        }

    def _refresh_stats(self, now: int) -> None:
        self.durations = self.store.durations(now - 30 * 86400)
        waits = self.store.waits_by_pool(now - 86400, fleet.pool_name)
        hours = self.store.pool_hours(now - 86400)
        stats = {}
        for pool in set(waits) | set(hours):
            series = hours.get(pool, [])
            busy = [hour["busy"] for hour in series]
            stats[pool] = {
                "wait": waits.get(pool, {"n": 0}),
                "busy_pct": round(100 * sum(busy) / len(busy)) if busy else None,
                "hours": series,
            }
        self.pool_stats = stats

    def _fleet_inputs_locked(self, now):
        agents = {name: report for name, report in self.agents.items()
                  if now - int(report.get("received", 0)) <= AGENT_STALE}
        placements = {}
        for job in self.queue:
            if job["status"] == "running" and job.get("task_id"):
                stored = self.store.task(job["task_id"])
                if stored:
                    placements[job["task_id"]] = {"runner": stored.get("runner"), "runner_uuid":stored.get("runner_uuid"), "started": stored.get("started")}
        public = self.config.get("forge_public_url", self.config["forge_url"]).rstrip("/")
        errors = self.repo_errors(now)
        org_error = errors.pop(self.forge.org, "")  # the org listing's error, keyed by the org's name
        on_demand, scheduler_coverage, stale_scheduler_attempts, scheduler_scans = {}, {}, {}, {}
        scheduler_pending_window = None
        if self.scheduler:
            try:
                on_demand, scheduler_coverage, prior_attempts, scheduler_scans = self.scheduler.queue_projection(self.clock)
                if prior_attempts and self.complete_queue_received_at is not None:
                    latest = {}
                    for job in self.queue:
                        attempt = job.get("attempt")
                        if type(attempt) is int:
                            key = (job.get("repo"), job.get("repo_id"), job.get("run_id"), job.get("id"))
                            latest[key] = max(latest.get(key, 0), attempt)
                    stale_scheduler_attempts = {key: stamp for key, stamp in prior_attempts.items()
                                                if latest.get(key[:-1]) == key[-1]}
                if scheduler_coverage and self.complete_queue_received_at is not None:
                    scheduler_pending_window = (self.complete_queue_received_at, int(self.clock()))
            except sqlite3.Error:
                pass  # A busy scheduler database cannot stop queue reporting.
        inputs = fleet.Inputs(
            now=now, runners=self.runners, queue=self.queue, runs=dict(self.runs), run_jobs=dict(self.run_jobs),
            on_demand=on_demand, scheduler_coverage=scheduler_coverage,
            scheduler_pending_window=scheduler_pending_window, stale_scheduler_attempts=stale_scheduler_attempts,
            scheduler_scans=scheduler_scans,
            workflows=dict(self.workflows), roster=self.roster, hosts=self.hosts, raft_members=self.raft_members, placements=placements,
            tasks=TaskLookup(self.store), agents=agents,
            agent_hosts={name: report.get("host") or name for name, report in self.agents.items()
                         if report.get("role", "host") == "host" and isinstance(report.get("host") or name, str)},
            known_host_names=self._known_host_names(),
            first_seen=dict(self.first_seen),
            waiting_since=dict(self.waiting_since), running_observations=dict(self.running_observations),
            idle_since=dict(self.idle_since), offline_since=dict(self.offline_since), durations=self.durations, pool_stats=self.pool_stats,
            pulls=list(self.pulls), protections=dict(self.protections),
            claims=self._active_claims(now), ended_claims=self._ended_holds(now), activity_seen=dict(self.activity_seen),
            overflow=self.overflow_status(now),  # a small local file; a job only a scaler VM takes is judged by it
            catalogs=self._catalog_views(),
            label_classes=self.scheduler.label_classes(now) if self.scheduler else None,
            **self._access_inputs(now),
            forge={"ok": self.forge_ok, "error": self.forge_error, "version": self.forge_version,
                   "url": public, "org": self.forge.org, "repo": self.home,
                   "repo_url": f"{public}/{self.home or self.forge.org}",
                   # Watched repositories, then any other whose queued job could not be read.
                   "repos": [{"name": repo, "watched": repo in self.repos,
                              "source_head": self.source_heads.get(repo, ""), "error": errors.get(repo, ""),
                              "pulls_error": self.errors.get((repo, "pulls"), (0, ""))[1],
                              "pulls_loaded": repo in self._pr_repos_published}
                             for repo in self.repos + sorted(set(errors) - set(self.repos))],
                   "org_error": org_error,
                   "runner_scope": self.forge.runner_scope, "queue_scope": self.forge.queue_scope,
                   "source_head": self.source_heads.get(self.home, ""), "api_calls": self.forge.calls,
                   "poll_seconds": round(self.poll_seconds, 3)})
        return inputs

    def _catalog_views(self):
        """Each watched repository's job catalog for drift, or None when there is none or it cannot be read.

        A rebuild runs under the collector lock, so a document is loaded again only when its revision moved.
        """
        if self.catalog is None:
            return None
        cache = self.__dict__.setdefault("_catalog_cache", {})
        try:
            views = {}
            for repo in self.repos:
                revision = self.catalog.revision(repo)
                if revision == 0:
                    continue  # never written: no profiles to judge
                if cache.get(repo, (None,))[0] != revision:
                    cache[repo] = (revision, self.catalog.view(repo))
                views[repo] = cache[repo][1]
            return views
        except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
            return None  # an unreadable table or a malformed record: no catalog finding this rebuild

    def _access_inputs(self, now):
        """Brokered access's modes and active grants for the activity view; none when its tables cannot be read
        (then a shared-key login is attributed as any login is)."""
        try:
            modes = self.store.access.modes()
            grants = {g["id"]: g["claim_id"] for g in self.store.access.view(now)["active"]}
        except (sqlite3.Error, OperationsError):
            return {}
        return {"access_modes": {"fleet": modes["fleet"]["mode"],
                                 "hosts": {h: v["override"] for h, v in modes["hosts"].items()}},
                "access_grants": grants}

    def _active_claims(self, now):
        """The ledger's live holds (cifleet/claims.py), or None when it cannot be read: then no activity
        is attributed to a claim and the activity view says the ledger is unavailable."""
        try:
            return claims.active_claims(self.store, now)
        except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
            return None  # an unreadable table or a malformed row: the ledger cannot be trusted this rebuild

    def _ended_holds(self, now):
        """The ledger's recently ended holds (cifleet/claims.py), or None when it cannot be read: drift names
        the last hold an offline runner had from these."""
        try:
            return claims.ended_holds(self.store, now)
        except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
            return None

    def rebuild(self, now: int) -> dict:
        with self.lock:
            inputs = self._fleet_inputs_locked(now)
        snapshot = fleet.build(inputs)
        self.activity_seen = snapshot["activity"].pop("seen")
        open_prs = set()
        for pr in snapshot["prs"]:
            open_prs.add(effort_links.pr_key(pr["repo"], pr["number"]))
            pr.update(self.effort.attribution(pr["repo"], pr["number"]))
        repos = {repo.lower() for repo in self.repos}
        history = sorted((self.effort.rows.keys() | self.effort.declarations.keys()) - open_prs)
        snapshot["pr_efforts"] = {key: self.effort.attribution(repo, int(number)) for key in history
                                  for repo, number in [key.rsplit("#", 1)] if repo in repos}
        snapshot["effort_connection"] = self.effort.status()
        self.prs_full = snapshot["prs"]
        snapshot["prs"] = [prs.slim(pr) for pr in snapshot["prs"]]  # the list's fields; /api/pr has the rest
        finished = self.finished_page(now=now)
        snapshot["finished"] = finished.pop("items")
        snapshot["finished_page"] = finished
        self._pause_facts(snapshot["runners"], now)
        snapshot["drift"] += claim_pauses.findings(self, snapshot, now)
        snapshot["audit"] = self.store.audit_log(20)
        snapshot["compile_guard"] = {"max_waiting": compile_cli.MAX_WAITING,
                                     "max_wait_minutes": compile_cli.MAX_WAIT_MINUTES,
                                     "error": getattr(self, "compile_guard_error", None)}
        snapshot["agents"] = {name: {"host": r.get("host"), "role": r.get("role"), "age": now - int(r.get("received", now))}
                              for name, r in self.agents.items()}
        # Whether a host agent has ever reported from each host, from the durable source tracker: a host
        # without one is not a host whose agent went silent, and after a restart only the tracker knows.
        sources = getattr(self, "operations_sources", None)
        if sources is not None:
            heard = claims_api.agent_last(sources, {name: r.get("host") for name, r in self.agents.items()},
                                          getattr(self, "retired_agents", frozenset()),
                                          claims_api.host_names(snapshot), now)
            for host in snapshot["hosts"]:
                host["agent_known"] = host["name"].lower() in heard
        # The AWS overflow scaler's view, read from its own status file (cifleet.overflow_view): a missing or
        # stale file is shown as unknown, and the snapshot keeps only the marks the Runners and Queue views use.
        snapshot["overflow"] = overflow_view.marks(self.overflow_status(now), snapshot, now)
        self._service_state(snapshot, now)
        self._judge_runner_tiers(snapshot, now)
        self.snapshot = snapshot
        self._remember_host_names(inputs, snapshot)  # after it: access_api reads the names, then the snapshot
        return snapshot

    def _judge_runner_tiers(self, snapshot: dict, now: int) -> None:
        """Decide which runners their tier holds (cifleet/runner_tiers.py), and show it in the snapshot.

        Only from a poll that read the forge and its whole queue just now: any other snapshot keeps the
        last judgment with its time, and the host agents stop acting on one that grows old. So a forge
        or collector fault gives every held runner back rather than holding it on stale counts. The
        decision is dated when it is made, not when its poll began: a slow poll does not age it.
        """
        if self.runner_tiers is None:
            return
        if self.forge_ok and self.polled_at == now and self.complete_queue_received_at is not None:
            decided = int(self.clock())
            self.tier_view, hold = runner_tiers.judge(self.runner_tiers, snapshot, self.tier_memory, decided,
                                                      self._tier_resume_refusals(snapshot, now))
            self.tier_decision = (decided, hold, dict(self.tier_memory.states))
        if self.tier_view is not None:
            snapshot["runner_tiers"] = self.tier_view

    def _tier_resume_refusals(self, snapshot: dict, now: int) -> dict[str, str]:
        """Each runner held for its tier that must stay held now, and why: the check an operator's Resume passes
        (claims_api.resume_refusal), and any disruptive intent that covers it (claims_api.intent_refusal).
        A ledger that cannot be read refuses too."""
        refused, intents = {}, None  # the intents are read once, and only when a runner is held for its tier
        for runner in snapshot["runners"]:
            if runner_tiers.held(runner):
                try:
                    if intents is None:
                        intents = self.store.claims.view(now, kind="intent")["active"]
                    refusal = (claims_api.intent_refusal(snapshot, runner, intents)
                               or claims_api.resume_refusal(self, snapshot, runner["name"], now))
                except Exception as error:  # noqa: BLE001 - an unread ledger is no leave to over-promise a host
                    refusal = f"the claims ledger could not be read ({type(error).__name__})"
                if refusal:
                    refused[runner["name"]] = refusal
        return refused

    def _runner_tier_answer(self, report: dict, now: int) -> dict | None:
        """What a host agent's report is answered with for its runners' tiers: desired state, not commands.

        `runners` says of each runner of this report what the last judgment found: `hold` (with its tier
        and why), `wanted` or `closing`. One the judgment could not speak for (its agent's report had not
        reached a snapshot yet) is left out, and the agent keeps what it last heard of it. `hold` lists
        the held ones again, for an agent that reads only that (version 1). `age` is how old the decision
        is, in seconds, so the agent's clock does not matter. Before the first judgment the answer is
        `pending`: there are runner tiers, and nothing to act on yet. The key itself says this collector
        has runner tiers: an agent that gets none holds nothing for a tier. A runner is named as the
        agent named it.
        """
        if self.runner_tiers is None:
            return None
        decision = self.tier_decision
        if decision is None:
            return {"version": runner_tiers.VERSION, "pending": True}
        decided, hold, states = decision
        by_uuid = {r["uuid"]: r["name"] for r in (self.snapshot or {}).get("runners", []) if r.get("uuid")}
        listed, said = {}, {}
        reported = report.get("runners")
        for runner in reported if isinstance(reported, list) else ():
            if isinstance(runner, dict) and isinstance(runner.get("name"), str):
                uuid = runner.get("uuid")
                known = by_uuid.get(uuid, runner["name"]) if isinstance(uuid, str) else runner["name"]
                if known in states:
                    said[runner["name"]] = states[known]
                if known in hold:
                    listed[runner["name"]] = hold[known]
        return {"version": runner_tiers.VERSION, "at": decided, "age": max(0, now - decided), "hold": listed,
                "runners": said}

    def _report_reply(self, report: dict, now: int, **said) -> dict:
        """The answer to an agent's report. Every one carries the runner tiers' decision, when there are any:
        an answer without it tells the agent this collector holds nothing for a tier."""
        reply = {"commands": [], "poll_seconds": POLL_SECONDS, **said}
        if report.get("role", "host") == "host":
            tiers = self._runner_tier_answer(report, now)
            if tiers is not None:
                reply["runner_tiers"] = tiers
        return reply

    def _known_host_names(self) -> dict[str, list[str]]:
        """The stored names of the hosts this process does not know fully yet: all until the runners are
        read, then those whose agent has not reported. A name the hosts config has moved since is left out."""
        hosts = self.hosts if isinstance(self.hosts, dict) else {}
        heard = {fleet.host_alias(str(report.get("host") or name), hosts) for name, report in self.agents.items()
                 if report.get("role", "host") == "host"} if self.runners else set()
        known = {alias: [name for name in names if fleet.host_alias(name, hosts) == alias]
                 for alias, names in (self.host_names or {}).items() if alias not in heard}
        return {alias: names for alias, names in known.items() if names}

    def _remember_host_names(self, inputs, snapshot: dict) -> None:
        """Keep what hosts are called across a restart: claims and SSH grants are stored under those names.

        worker5 has that name because a runner registered on the forge carries it. Until the first poll has read
        the runners it would be ``workstation``, without its claims, and its agent would be told to end every grant.
        """
        if not inputs.runners:
            return
        hosts = self.hosts if isinstance(self.hosts, dict) else {}
        # A host with one name that no config lists (each job's VM is one) is called that in any case.
        listed = {fleet.host_alias(token, hosts) for token in hosts}
        names = inputs.known_host_names | {
            host["alias"]: host["host_names"] for host in snapshot["hosts"] if not host.get("cloud")
            and (host["alias"] in listed or host["host_names"] != [host["alias"]])}
        if names != self.host_names:
            try:
                self.store.set_meta("host_names", names)
                self.host_names = names
            except sqlite3.Error:
                pass  # written with a later snapshot

    def _service_state(self, snapshot: dict, now: int) -> None:
        """Each host's service state and each runner's start path (cifleet/service_state.py). A source that
        cannot be read leaves the fields it decides None (unknown)."""
        def read(source):
            try:
                return source()
            except (OperationsError, sqlite3.Error, claims.ClaimError, ActionConflict, ValueError, KeyError, TypeError):
                return None
        supervisor = getattr(self, "supervisor", None)  # absent on a test's stand-in collector
        access = self._access_inputs(now).get("access_modes")
        service_state.compose(
            snapshot, holds=read(lambda: self.store.claims.view(now)["active"]),
            inbox=read(lambda: self.store.controller.inbox(now)),
            dispatcher_hosts=read(lambda: self.scheduler.dispatcher_hosts(now)) if self.scheduler else [],
            now=now,
            access_modes=access, coverage=read(supervisor.coverage) if supervisor else None)

    def _pause_facts(self, runners: list[dict], now: int) -> None:
        """Complete each paused runner's ``pause``: the drain the journal holds for it and when the stop was seen.

        ``reason``, ``at`` and ``action_id`` come from the newest drain or resume the journal holds for the
        runner, and only when that is a drain by the login the owner's marker names: a marker written on the
        host itself has no action here, and keeps the reason and time its owner read from the marker
        (the agent's own disk-reserve or tier hold, for one). ``confirmed_at`` is when this process first saw the marker stop
        reading draining after having seen it draining; a stop it did not watch happen has no time.
        ``receipt`` is what the owning agent answered to that drain (where it wrote the marker), from the
        audit log: the journal keeps only a digest of an agent's words.
        """
        paused = {runner["name"]: runner for runner in runners if runner.get("pause")}
        for name in list(self.pause_seen):
            if name not in paused:
                del self.pause_seen[name]
        try:
            controls = OperationsAPI(self.store.operations).last_controls(set(paused)) if paused else {}
        except (OperationsError, sqlite3.Error, ValueError):
            controls = None  # the journal cannot be read: the pause is shown with what the owner says alone
        answers = self.store.audit_log(AUDIT_RECEIPTS) if paused else []
        for name, runner in paused.items():
            if runner["draining"]:
                self.pause_seen[name] = "draining"
            elif self.pause_seen.get(name) == "draining":
                self.pause_seen[name] = now
            seen, pause = self.pause_seen.get(name), runner["pause"]
            action = (controls or {}).get(name)
            if not (action and action["action"] == "drain" and pause["by"] in (None, action.get("actor"))):
                action = None
            # Without a journal action (a marker the host agent wrote itself) the owner's words stand.
            pause.update(reason=((action["target"].get("reason") or None) if action else pause.get("reason")),
                         at=action["created_at"] if action else pause.get("at"),
                         action_id=action["action_id"] if action else None,
                         journal=controls is not None,
                         receipt=self._receipt(answers, name, runner.get("agent"), action) if action else None,
                         confirmed_at=seen if type(seen) is int else None)

    @staticmethod
    def _receipt(answers: list[dict], target: str, agent: str | None, action: dict) -> str | None:
        """The agent's answer to this drain: the newest audit row it wrote for the target since the request
        (accept_report records each result as ``"<agent>: <text>"``)."""
        prefix = f"{agent}: "
        for row in answers:  # newest first
            if (row["action"] == "drain" and row["target"] == target and row["ts"] >= action["created_at"]
                    and agent and row["result"].startswith(prefix)):
                return row["result"][len(prefix):]
        return None

    def overflow_status(self, now: float) -> dict:
        return overflow_view.read_status(overflow_view.status_path(self.config), now)

    def overflow(self, now: float) -> dict:
        status = self.overflow_status(now)
        snapshot = self.snapshot or self.rebuild(int(now))
        tasks, complete = overflow_view.tasks_for(self.store, status.get("document"))
        return overflow_view.view(status, snapshot, overflow_view.rates_from(self.config.get("overflow")), now,
                                  tasks, complete)

    def artifact_storage_view(self):
        now = self.clock()
        status = self.overflow_status(now)
        document = status["document"]
        estimate = None
        if document:
            try:
                month = document.get("month")
                if (not isinstance(month, dict) or not artifact_storage._number(month.get("start"))
                        or not month["start"] or not isinstance(month.get("by_shape"), list)):
                    raise ValueError("overflow month evidence unavailable")
                spend = overflow_view.spend(document, overflow_view.rates_from(self.config.get("overflow")))
                estimate = {key: spend[key] for key in ("month_start", "cost", "uncosted_hours")}
                if not all(artifact_storage._number(estimate[key]) for key in ("cost", "uncosted_hours")):
                    raise ValueError("invalid overflow estimate")
                current = overflow_view.live(status) and status["age"] >= -10
                estimate.update(observed_at=document["generated_at"], freshness="fresh" if current else "stale")
            except (KeyError, ValueError, ArithmeticError, TypeError, AttributeError):
                estimate = None
        return self.artifact_storage.view(estimate)

    def finished_page(self, *, limit=FINISHED_PAGE_SIZE, cursor="", text="", now=None, history=False, host="") -> dict:
        names = {runner["uuid"]: runner["name"] for runner in self.runners if runner.get("uuid")}
        page = self.store.finished_page(int(self.clock()) if now is None else now,
                                       limit=limit, cursor=cursor, text=text, runner_names=names,
                                       history=history, host=host, host_of=fleet.host_of,
                                       canonical_host=lambda name: fleet.host_alias(name, self.hosts))
        for task in page["items"]:
            runner = task.get("runner") or names.get(task.get("runner_uuid"))
            task["runner"] = runner
            if history and not task.get("host") and runner:
                inferred = fleet.host_of(runner)
                if inferred != runner:
                    task["host"] = inferred
        return page

    # -- agents ----------------------------------------------------------------
    def accept_owner_report(self, authenticated, report):
        with self.lock:
            now = int(self.clock())
            response = self.store.delivery.accept_report(authenticated, report, now,offer_validator=self.recovery.validate_command_locked)
            if response['resource_evidence_updated'] or response['resource_evidence_error']:
                self._operations_note('owner:' + authenticated.binding.agent_id, success=response['resource_evidence_updated'], now=now,
                    ttl=15, ordering='collector', coverage={'role':'host','identity':'authenticated_owner',
                    'qualification':'executor_contract_observed' if report.get('executor') else 'report_protocol_only','owner_generation':authenticated.binding.generation,
                    'boot_id':report['boot_id'],'sequence':report['sequence'],'complete':report['complete'] and response['resource_evidence_updated']})
        self.recovery.tick()
        return response

    def claim_owner(self,authenticated,body):
        with self.lock:
            current=self.clock()
            return self.store.delivery.claim(authenticated,body,int(current),validator=self.recovery.validate_command_locked,
                                             now_milliseconds=int(current*1000))

    def accept_report(self, report: dict) -> dict:
        now = int(self.clock())
        agent = str(report.get("agent", ""))[:64]
        if not agent:
            raise ValueError("report has no agent id")
        if agent in self.retired_agents:
            return self._report_reply(report, now, retired=True)
        report["received"] = now
        if report.get("role", "host") == "host" and self.snapshot:
            by_uuid = {r["uuid"]: r["name"] for r in self.snapshot.get("runners", []) if r.get("uuid")}
            try:
                report["host"] = fleet.report_host(report, by_uuid) or report.get("host") or agent
            except (TypeError, AttributeError) as error:  # a malformed report is refused, not a dropped socket
                raise ValueError(f"malformed runners: {error}") from error
        backend = report.pop("artifact_backend", None)
        if backend is not None and report.get("role", "host") == "host":
            self.artifact_storage.accept_backend(report.get("host", agent), backend, now)
        results = report.get("results", [])
        if not isinstance(results, list) or len(results) > 100 or any(not isinstance(r, dict) for r in results):
            raise ValueError("results must contain at most 100 objects")
        with self.lock:
            self.agents[agent] = report
            source_at = report.get("ts")
            self._operations_note(f"agent:{agent}", success=True, ttl=AGENT_STALE, ordering="unknown",
                                  source_at=source_at if type(source_at) is int else None,
                                  coverage={"role": "guest" if report.get("role") == "guest" else "host",
                                            "identity": "shared_token_reported",
                                            # Kept durably: a silent agent's host after a restart (claims_api.agent_heard).
                                            **({"host": report["host"][:128]} if isinstance(report.get("host"), str) else {})})
        for result in results:
            try:
                self.store.operations.journal.result(agent, report.get("role", "host"), result, now)
            except Exception as error:
                self.operations_control_error = type(error).__name__
                return self._report_reply(report, now, journal_error=type(error).__name__)
            self.store.audit(result.get("actor", "agent"), result.get("action", ""), result.get("target", ""),
                             result.get("reason", ""), f"{agent}: {result.get('result', '')}"[:500])
        metrics_ = report.get("host_metrics") or {}
        if metrics_ and report.get("role", "host") == "host":
            used = metrics_.get("cpu_used") or {}
            mem = metrics_.get("mem_used") or {}
            self.store.record_usage("host", report.get("host", agent), now, sum(used.values()), sum(mem.values()),
                                    {"cpu_by": used, "mem_by": mem})
        placements, started = {}, {}
        for job in self.queue:
            if job["status"] == "running" and job.get("task_id"):
                stored = self.store.task(job["task_id"])
                if stored and stored.get("runner") and not stored.get("stopped"):
                    placements[stored["runner"]] = job["task_id"]
                    started[job["task_id"]] = stored.get("started") or 0
        for task in report.get("tasks", []):
            usage = task.get("usage") or {}
            self.store.record_usage("task", str(task["task_id"]), now, usage.get("cpu"), usage.get("rss"), usage)
            if isinstance(task.get("task_id"), int):
                self.direct_task_usage[task["task_id"]] = now
        for task_id, seen in list(self.direct_task_usage.items()):
            if now - seen > DIRECT_USAGE_SECONDS:
                del self.direct_task_usage[task_id]
        for runner in report.get("runners", []):
            task_id = placements.get(runner.get("name"))
            usage = runner.get("usage")
            if not (task_id and usage) or task_id in self.direct_task_usage:
                continue
            at, age = usage.get("at"), usage.get("age")
            if at is not None:
                # A reading taken before this task started, too old, or already recorded
                # belongs to another moment (often the previous job) and is not this task's.
                # Its age is measured on the agent's own clock, so host clock skew cannot drop it.
                if (not isinstance(at, int) or not isinstance(age, (int, float)) or not 0 <= age <= RUNNER_USAGE_STALE
                        or now - age + START_SLACK < started.get(task_id, 0) or self.runner_usage_at.get(task_id, (None,))[0] == at):
                    continue
                self.runner_usage_at[task_id] = (at, now)
            self.store.record_usage("task", str(task_id), now, usage.get("cpu"), usage.get("rss"), usage)
        for task_id in [t for t, (_, seen) in self.runner_usage_at.items() if now - seen > DIRECT_USAGE_SECONDS]:
            del self.runner_usage_at[task_id]
        access_reply = access_api.agent_exchange(self, report, now)
        with self.lock:
            if report.get("role", "host") != "host":
                return {"commands": [], "poll_seconds": POLL_SECONDS}
            pending = self.commands.get(agent, [])
            try:
                live, expired = self.store.operations.journal.offer(agent, pending, now)
            except Exception as error:
                self.operations_control_error = type(error).__name__
                return {"commands": [], "poll_seconds": POLL_SECONDS, "journal_error": type(error).__name__}
            self.commands.pop(agent, None)
            self.operations_control_error = None
        for command in expired:
            self.store.audit(command["actor"], command["action"], command["target"], command["reason"],
                             f"expired: {agent} did not collect it within {COMMAND_TTL} s")
        reply = self._report_reply(report, now, commands=live)
        if access_reply is not None:
            reply["access"] = access_reply
        return reply

    def _control_observations(self, now: int) -> dict:
        """Runner UUID -> what its owner's own report and the forge show of it, for ActionJournal.close_finished.

        Only with a fresh, complete forge reading, and only for a UUID one
        runner and one entry in its owner's current report answer to.
        """
        sources, _ = self.operations_sources.snapshot(now)
        forge = [sources.get(key) or {} for key in ("forge:runners", "forge:queue")]
        if any(s.get("quality") != "fresh" or s["coverage"].get("complete") is not True for s in forge):
            return {}
        with self.lock:
            reports = dict(self.agents)
        runners = (self.snapshot or {}).get("runners") or []
        uuids, names = Counter(r.get("uuid") for r in runners), Counter(r["name"] for r in runners)
        found = {}
        for runner in runners:
            uuid, report = runner.get("uuid"), reports.get(runner.get("agent")) or {}
            if (not uuid or uuids[uuid] != 1 or report.get("role", "host") != "host"
                    or now - int(report.get("received", 0)) > AGENT_STALE):
                continue
            own = [r for r in report.get("runners", []) if r.get("uuid") == uuid
                   or not r.get("uuid") and r.get("name") == runner["name"] and names[runner["name"]] == 1]
            if len(own) != 1:
                continue
            vm = next((v for v in report.get("vms", []) if own[0].get("vm") and v.get("name") == own[0]["vm"]), {})
            draining = own[0].get("draining")
            if own[0].get("kind") in ("systemd", "incus", "lima") and own[0].get("paused") \
                    and not own[0].get("paused_by"):
                draining = draining or None  # an agent that could not read the drain mark: older ones say False
            found[uuid] = {"owner": runner["agent"], "reported_at": report["received"],
                           "forge_at": min(s["received_at"] for s in forge), "kind": own[0].get("kind"),
                           "state": own[0].get("state"), "paused": own[0].get("paused"),
                           "draining": draining, "vm": vm.get("status"), "busy": runner["busy"],
                           "online": runner["online"], "parked": bool(runner.get("expected_offline"))}
        return found

    def _close_finished_controls(self, now: int) -> None:
        """Give back the admission slots of controls seen to be over. A failure keeps the slots and is logged."""
        try:
            journal = self.store.operations.journal
            journal.close_finished(self._control_observations(now), now)
            active = journal.unresolved()
            if active >= UNRESOLVED_HIGH and not self.unresolved_high:
                print(json.dumps({"event": "unresolved_actions_high", "active": active, "limit": MAX_UNRESOLVED}),
                      file=sys.stderr, flush=True)
            self.unresolved_high = active >= UNRESOLVED_HIGH
        except Exception as error:  # noqa: BLE001 - it must not stop the poll; the next one tries again
            print(json.dumps({"event": "finished_controls_failed", "error": type(error).__name__,
                              "reason": str(error)[:200]}), file=sys.stderr, flush=True)

    def _expire_commands(self, now):
        with self.lock:
            pending = [c for commands in self.commands.values() for c in commands]
            try:
                expired = set(self.store.operations.journal.expire(pending, now))
                for owner in list(self.commands):
                    self.commands[owner] = [c for c in self.commands[owner] if c["id"] not in expired]
                    if not self.commands[owner]:
                        del self.commands[owner]
                self.operations_control_error = None
            except Exception as error:
                self.operations_control_error = type(error).__name__

    # -- controls --------------------------------------------------------------
    def operator(self, token: str) -> tuple[str, bool]:
        key = hashlib.sha256(token.encode()).hexdigest()
        cached = self.operators.get(key)
        if cached and self.clock() - cached[0] < OPERATOR_CACHE:
            return cached[1], cached[2]
        try:
            login, can_write = self.forge.operator(token)
        except ForgejoError as error:
            if error.status in (401, 403):  # the forge refused the token itself; no answer at all says nothing
                self._devices_follow(key, False)
            raise
        self.operators[key] = (self.clock(), login, can_write)
        self._devices_follow(key, can_write)
        return login, can_write

    def _devices_follow(self, key: str, confirmed: bool) -> None:
        """Each fresh answer from the forge about a token renews or lapses the push registrations that
        token made (cifleet/devices.py, "A registration lapses")."""
        try:
            self.store.devices.operator_seen(key, confirmed, int(self.clock()))
        except (OperationsError, sqlite3.Error):
            pass  # the operator's own request does not fail on the registry; an unconfirmed device lapses by itself

    def sign_out(self, token: str) -> None:
        """Forget what the forge said about this token, so the next request with it asks the forge again:
        a token deleted there stops working at once instead of when the cache expires."""
        key = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            self.operators.pop(key, None)
            for entry in [entry for entry in self.repo_writers if entry[0] == key]:
                del self.repo_writers[entry]
        # The devices this token registered for push stop being told (cifleet/devices.py).
        try:
            self.store.devices.forget_operator(key)
        except (OperationsError, sqlite3.Error):
            pass  # sign-out is the token's eviction; a registry that cannot be written is said by /api/devices

    def may_write_repo(self, token: str, repo: str) -> bool:
        """The operator may push to `repo` (cancelling its runs needs that), cached like the login."""
        key = (hashlib.sha256(token.encode()).hexdigest(), repo)
        cached = self.repo_writers.get(key)
        if cached and self.clock() - cached[0] < OPERATOR_CACHE:
            return cached[1]
        allowed = self.forge.may_write_repo(repo, token)
        self.repo_writers[key] = (self.clock(), allowed)
        return allowed

    def run_repo(self, run_id: int, asked) -> str:
        """The repository a run belongs to: from the runs the collector holds, else the
        caller's word for it when that is a repository the collector knows."""
        if asked is not None and not isinstance(asked, str):
            raise ValueError("repo must be a repository name")
        with self.lock:
            known = (self.runs.get(run_id) or {}).get("repo")
            if not known:
                known = next((jobs[0].get("repo") for rid, jobs in self.run_jobs.items() if rid == run_id and jobs), None)
            repos = set(self.repos) | set(self.forge.repo_ids.values())
        if known:
            return known
        if asked and asked in repos:
            return asked
        raise ValueError(f"run {run_id} is not a run the collector is watching; say which repository it is in")

    def allowed_address(self, address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(ip in network for network in self.networks)

    def control(self, actor: str, token: str, request: dict) -> dict:
        # Register before intent; no network calls under collector/Store locks.
        ticket = secrets.token_hex(16)
        with self.lock:
            self.operations_inflight.add(ticket)
        try:
            return self._control(actor, token, request)
        finally:
            with self.lock:
                self.operations_inflight.discard(ticket)

    def operations_read(self, path, query=""):
        failure = self.operations_error or self.operations_control_error or self.store.operations_maintenance_error
        if failure and failure not in ("DetectorCapacityIncomplete", "DetectorConfigurationError"):
            raise APIError(503, "operations component unavailable", component="operations")
        try:
            result = OperationsAPI(self.store.operations).get(path, query, int(self.clock()))
            if "incident" in result and "plans" in result:
                result["plans"] = self._incident_plans(result["incident"])
                # A guarded recovery is journalled against its resource, not an incident: the ones made on
                # this incident's resources while it has been open are what was tried for it.
                recorded = {action["action_id"] for action in result["actions"]}
                tried = OperationsAPI(self.store.operations).guarded_actions(
                    {plan["resource_id"] for plan in result["plans"]}, result["incident"]["first_seen_at"])
                result["actions"] += [action for action in tried if action["action_id"] not in recorded]
            if failure:
                result["detector_error"] = failure
            return result
        except (APIError, ValueError):
            raise
        except Exception as error:
            raise APIError(503, "operations storage unavailable", component="operations",
                           code=type(error).__name__[:64]) from error

    def _incident_plans(self, incident: dict) -> list[dict]:
        """The guarded recoveries registered for a runner this incident names as eligible; read each at
        ``/api/recovery/plan?resource_id=``. Empty when none is registered: then nothing here can act on it."""
        eligible = set((incident.get("evidence") or {}).get("eligible") or ())
        return [{"resource_id": contract.resource_id, "operation": contract.operation,
                 "name": contract.mapping["resource"]["name"], "runner_uuid": contract.mapping["runner_uuid"]}
                for contract in self.recovery_registry.resources.values()
                if contract.mapping["runner_uuid"] in eligible]

    def operations_metrics(self):
        try:
            view = self.operations_read("/api/operations")
            return {"available": True, **view}
        except (APIError, ValueError):
            return {"available": False}

    def operations_health(self):
        try:
            view = self.operations_read("/api/operations")
            return {"available": True, "observation_stale": view["observation_stale"],
                    "coverage_complete": view["coverage"].get("complete", False) and not bool(view.get("detector_error")),
                    "pending_journal_events": view["pending_journal_events"],
                    "storage_warning": view["storage"]["warning"]}
        except (APIError, ValueError):
            return {"available": False, "error": "operations unavailable"}

    def attention(self, actor: str | None = None) -> dict:
        """What needs a person now (cifleet/attention.py), from the snapshot, Operations, the controller
        inbox and the journal. A source that cannot be read is reported as unavailable, never as empty."""
        now = int(self.clock())
        snapshot = self.snapshot or self.rebuild(now)
        try:
            operations_view = self.operations_read("/api/operations")
        except (APIError, ValueError):
            operations_view = None
        try:
            inbox = self.store.controller.inbox(now)
        except (OperationsError, sqlite3.Error, claims.ClaimError):
            inbox = None
        try:
            actions = OperationsAPI(self.store.operations).unresolved(attention.CONTROL_TRANSPORTS)
        except (OperationsError, sqlite3.Error, ValueError):
            actions = None
        try:
            holds = self.store.claims.view(now)["active"]
        except (OperationsError, sqlite3.Error, claims.ClaimError):
            holds = None
        try:
            push = self.store.devices.view(now, configured=bool(self.notifier_token))["push"]
        except (OperationsError, sqlite3.Error):
            push = None
        return attention.reduce(now=now, snapshot=snapshot, fresh=self.fresh(), operations=operations_view,
                                inbox=inbox, actions=actions, actor=actor, agent_stale=AGENT_STALE, holds=holds,
                                push=push, ready_plans=self._ready_plans(operations_view), stops=self._stops(now))

    def _stops(self, now: int) -> dict:
        """What the three safety stops' sources say now (cifleet/attention.py ``_stop_items``): the supervisor's
        safety hold and recovery breakers, the overflow scaler's spend stop, the lane batcher's trip. A source
        that is configured but cannot be read is named in ``unavailable``: a stop fails loud, never open."""
        stops, unavailable = {}, []
        supervisor = getattr(self, "supervisor", None)  # absent on a test's stand-in collector
        if supervisor is not None:
            try:
                stops["recovery"] = supervisor.coverage()
            except (OperationsError, sqlite3.Error, ValueError, KeyError, TypeError):
                unavailable.append("supervisor")
        try:
            status = self.overflow_status(now)
        except (OSError, ValueError, TypeError):
            status = {}
        document = status.get("document")
        if document:
            self.overflow_seen = True
            try:
                stops["overflow"] = dict(overflow_view.spend_stop(document), live=overflow_view.live(status))
            except (ValueError, TypeError, KeyError, AttributeError):
                unavailable.append("overflow")
        elif ((getattr(self, "config", None) or {}).get("overflow") or status.get("state") == "invalid"
              or getattr(self, "overflow_seen", False)):
            # A scaler exists: it is configured, its status is there but unreadable, or was there before (a
            # restarting scaler's runtime directory is gone until it writes again).
            unavailable.append("overflow")
        lane = getattr(self, "lane", None)
        if lane is not None:
            state = getattr(lane, "state", None)
            if getattr(self, "lane_error", None):  # its observation failed: the state may be out of date
                unavailable.append("lane")
            if isinstance(state, dict):
                stops["lane"] = {"state": state.get("state"), "trip": state.get("trip"), "since": state.get("since"),
                                 "resume": state.get("resume")}
                try:
                    mode = lane.mode()
                    stops["lane"] |= {"mode": mode.get("mode"), "paused": bool(mode.get("paused"))}
                except (AttributeError, sqlite3.Error):
                    pass  # not known to be off: a trip is still told
                if "tripped" in (state.get("state"), state.get("resume")):
                    # The state's ``since`` restarts on a move to stale and back: the trip began at the newest TRIP.
                    try:
                        row = lane.store.one("SELECT MAX(at) AS at FROM lane_transitions WHERE kind='TRIP'")
                    except sqlite3.Error:
                        row = None
                    if row and row.get("at"):
                        stops["lane"]["since"] = row["at"]
        if unavailable:
            stops["unavailable"] = unavailable
        return stops

    def journal(self, query: str, scheduler_scope=None) -> dict:
        """The unified journal (cifleet/journal_view.py): every history the collector keeps, one row shape.
        ``scheduler_scope`` is what the caller may read of the dispatcher's operations, as /api/scheduler
        decides it: "all", "jobs" or None, or a function returning it, called only when this query could
        show a dispatcher row (deciding it asks the forge)."""
        f = journal_view.parse(query)
        dispatch = journal_view.DispatchFeed(self.scheduler, False) if self.scheduler else None
        if callable(scheduler_scope):
            scheduler_scope = scheduler_scope() if dispatch is not None and dispatch.wanted(f) else None
        failure = self.operations_error or self.operations_control_error or self.store.operations_maintenance_error
        if failure and failure not in ("DetectorCapacityIncomplete", "DetectorConfigurationError"):
            raise APIError(503, "operations component unavailable", component="operations")
        api = OperationsAPI(self.store.operations)
        with self.store.operations._transaction(write=False):
            boundary = api._boundary()
        supervisor = getattr(self, "supervisor", None)
        try:
            coverage = supervisor.coverage() if supervisor else None
        except (OperationsError, sqlite3.Error, ValueError, KeyError, TypeError):
            coverage = None
        names = journal_view.Names.of(self.snapshot, coverage)
        names.observed = self._observed_controls(api)
        pending = boundary["pending_journal_events"]
        journal_state = ({"state": "complete"} if not pending else
                         {"state": "partial", "reason": f"{pending} journal facts await publication"})
        status = {name: dict(journal_state) for name in ("control", "recovery", "coordination", "access", "policy")}
        feeds = [journal_view.ActionFeed(self.store.operations, names),
                 journal_view.EventFeed(self.store.operations, names),
                 journal_view.AuditFeed(self.store, self._journal_floor())]
        lane = getattr(self, "lane", None)
        if lane is not None:
            feeds += [journal_view.LaneFeed(lane.store), journal_view.BatcherFeed(lane.store)]
            status["lane"] = {"state": "complete"}
        else:
            status["lane"] = {"state": "not_configured"}
        feeds.append(journal_view.ReleaseFeed(self.releases))
        status["releases"] = {"state": "complete" if self.releases.apps else "not_configured"}
        overflow = self.overflow_status(self.clock())
        if overflow.get("document") is not None:
            events = overflow["document"].get("events") or []
            feeds.append(journal_view.OverflowFeed(events))
            status["overflow"] = {"state": "partial", "reason": (
                f"the collector holds the scaler's newest {len(events)} ledger events from its status report; "
                "older ones stay in the ledger on the scaler host")}
        elif self.config.get("overflow"):
            status["overflow"] = {"state": "unavailable", "reason": overflow.get("reason") or "no scaler status"}
        else:
            status["overflow"] = {"state": "not_configured"}
        if not self.scheduler:
            status["firecracker"] = {"state": "not_configured"}
        elif scheduler_scope is None:
            status["firecracker"] = {"state": "withheld", "reason": "sign in with scheduler permissions"}
        else:
            dispatch.jobs_only = scheduler_scope == "jobs"
            feeds.append(dispatch)
            status["firecracker"] = ({"state": "complete"} if scheduler_scope == "all" else {
                "state": "partial", "reason": "only job placement operations: host operations need an org administrator"})
        if failure:
            for name in ("control", "recovery", "coordination", "access", "policy"):
                status[name] = {"state": "partial", "reason": f"operations detector error: {failure}"}
        return journal_view.read(f, feeds, status, boundary)

    def _journal_floor(self) -> dict:
        """What the action journal no longer holds (cifleet/journal_view.py ``AuditFeed``): ``oldest``, when
        its oldest retained action was requested (None when it holds none); ``pruned_through``, the newest
        request among the actions it pruned; ``retained``, the runner controls it still holds requested up to
        then, so the audit log's record of those is not shown twice."""
        with self.store.operations._transaction(write=False):
            db = self.store.operations.db
            oldest = db.execute("SELECT MIN(created_at) FROM ops_actions").fetchone()[0]
            pruned = self.store.operations._get("actions_pruned_through", 0) or 0
            marks = ",".join("?" * len(journal_view.JOURNALED_CONTROLS))
            retained = db.execute(
                f"SELECT action,json_extract(target_json,'$.target'),created_at,updated_at FROM ops_actions "
                f"WHERE created_at<=? AND action IN ({marks})",
                (pruned + 5, *sorted(journal_view.JOURNALED_CONTROLS))).fetchall() if pruned else []
        return {"oldest": oldest, "pruned_through": pruned, "retained": retained}

    def _observed_controls(self, api) -> frozenset:
        """The journal actions the snapshot shows done: for each runner (and its VM), the newest drain, resume
        or VM start the journal holds, when the runner is now in the state it asked for."""
        runners = {runner["name"]: runner for runner in (self.snapshot or {}).get("runners") or ()}
        by_target = dict(runners) | {runner["vm"]: runner for runner in runners.values() if runner.get("vm")}
        try:
            newest = api.last_controls(set(by_target), names=("drain", "resume", "start_vm"))
        except (OperationsError, sqlite3.Error, ValueError):
            return frozenset()
        return frozenset(action["action_id"] for target, action in newest.items()
                         if attention._observed(action.get("action"), by_target.get(target)))

    def _ready_plans(self, operations_view: dict | None) -> frozenset:
        """The open incidents a registered guarded recovery could act on now: its plan is eligible.

        A plan is read under the collector lock, and ``/api/attention`` is read by anyone, every few
        seconds, by every client. So the plans are read once for each observation of the fleet (the
        snapshot and the Operations envelope a poll makes) and each set of incidents they could act
        on; every read of attention until the next poll is answered from that. The flag only words
        an attention item: the plan itself is read fresh, and checked again, where it is reviewed
        and started (``/api/recovery/plan``, ``/api/recovery/start``)."""
        wanted = tuple((incident["incident_id"], plan["resource_id"])
                       for incident in (operations_view or {}).get("incidents") or ()
                       for plan in (self._incident_plans(incident) if self.recovery_registry.resources else ()))
        if not wanted:
            return frozenset()
        key = ((self.snapshot or {}).get("generated"), self.operations_sequence, wanted)
        cached = self._ready_cache
        if cached[0] == key:
            return cached[1]
        eligible, ready = {}, set()
        for incident_id, resource_id in wanted:
            if resource_id not in eligible:
                try:
                    eligible[resource_id] = bool(self.recovery.plan(resource_id).get("eligible"))
                except (APIError, ActionConflict, OperationsError, sqlite3.Error, ValueError):
                    eligible[resource_id] = False  # a plan that cannot be read is not ready
            if eligible[resource_id]:
                ready.add(incident_id)
        self._ready_cache = (key, frozenset(ready))
        return self._ready_cache[1]

    def notifier_work(self) -> dict:
        """What ci-fleet-notifier sends from: the push tokens, and each watched action as it stands
        (cifleet/attention.py ``watched``), so the notifier and the apps word an outcome one way."""
        now = int(self.clock())
        work = self.store.devices.work(now)
        snapshot = self.snapshot or self.rebuild(now)
        api = OperationsAPI(self.store.operations)
        seen: dict[str, dict] = {}
        for watch in work["watches"]:
            action_id = watch["action_id"]
            if action_id not in seen:
                seen[action_id] = self._watched(api, action_id, snapshot, now)
            watch["action"] = seen[action_id]
        return work

    @staticmethod
    def _watched(api, action_id, snapshot, now) -> dict:
        try:
            found = api.get("/api/actions/" + action_id, "", now).get("action")
        except APIError as error:
            if error.status != 404:
                raise
            found = None
        return attention.watched(found, snapshot, now)

    def watched(self, action_id: str) -> dict:
        """One action as the lock screen words it now (``GET /api/actions/<id>/watched``): the app follows
        its own Live Activity with this while it is open, in the words the notifier pushes when it is not."""
        now = int(self.clock())
        return {"action_id": action_id} | self._watched(OperationsAPI(self.store.operations), action_id,
                                                        self.snapshot or self.rebuild(now), now)

    def reconcile_action(self,action_id,actor,body):
        try:
            with self.store.operations._transaction(write=False):
                found=self.store.operations.journal._row(action_id)
        except Exception as error:
            raise APIError(503,'reconciliation storage unavailable',code=type(error).__name__[:64]) from error
        if found and found['transport']=='guarded_v2':
            try:return self.recovery.reconcile(action_id,actor,body)
            except ActionConflict as error:raise APIError(409,str(error)) from error
        return self._reconcile_legacy_action(action_id,actor,body)

    def _reconcile_legacy_action(self, action_id, actor, body):
        with self.lock:
            if self.operations_inflight:
                raise APIError(409, "a local control request is in flight; retry after it returns")
            # Queue identity is command ID, read under the same lock as offer/expiry.
            try:
                with self.store.operations._transaction(write=False):
                    action = self.store.operations.journal._row(action_id)
                if action and any(c["id"] == action["command_id"] for values in self.commands.values() for c in values):
                    raise APIError(409, "command remains locally queued; wait for offer or expiry")
                return reconcile_action(self.store.operations, action_id, actor, body, int(self.clock()))
            except (APIError, ValueError):
                raise
            except Exception as error:
                raise APIError(503, "reconciliation storage unavailable", code=type(error).__name__[:64]) from error

    def _control(self, actor: str, token: str, request: dict) -> dict:
        if not isinstance(request, dict):
            return {"ok": False, "error": "control must be an object"}
        if 'protocol_version' in request or request.get('transport') == 'guarded_v2':
            return {"ok": False, "error": "guarded requests cannot use legacy controls"}
        action = request.get("action")
        target, reason = str(request.get("target", ""))[:256], str(request.get("reason", ""))[:300]
        request_key = request.get("request_id")
        if request_key is not None and (not isinstance(request_key, str) or not 1 <= len(request_key) <= 128):
            return {"ok": False, "error": "invalid request id"}
        normalized = {"action": str(action)[:64], "target": target, "reason": reason, "repo": request.get("repo")}
        now = int(self.clock())
        journal = self.store.operations.journal
        try:
            recorded, created = journal.request(actor, normalized, now, self.operations_generation,
                scope=self.config["forge_url"], request_key=request_key)
        except ActionConflict as error:
            return {"ok": False, "error": str(error)}
        except Exception as error:
            self.operations_control_error = type(error).__name__
            return {"ok": False, "error": "control intent could not be journaled"}
        action_id = recorded["action_id"]
        if not created:
            return {"ok": recorded["state"] != "refused", "result": f"already recorded: {recorded['state']}; not replayed",
                    "action_id": action_id, "transport": recorded["transport"], "replayed": True, "state": recorded["state"]}
        snapshot = self.snapshot or self.rebuild(now)
        runners = {runner["name"]: runner for runner in snapshot["runners"]}
        effect_attempted = False
        try:
            if action == "cancel_run":
                run_id = int(target)
                repo = self.run_repo(run_id, request.get("repo"))
                if not self.may_write_repo(token, repo):
                    raise PermissionError(f"{actor} cannot write {repo}, so cannot cancel its runs")
                effect_attempted = True
                self.forge.cancel_run(run_id, token, repo)
                result = "cancelled"
                journal.forge_returned(action_id, int(self.clock()))
            elif action == "delete_runner":
                runner = runners.get(target)
                stale = {name for finding in snapshot["drift"] if finding["kind"] == "stale"
                         for name in finding.get("runners", [])}
                if not runner or runner["online"] or target not in stale or runner.get("agent"):
                    raise PermissionError("only offline, unrostered runners with no agent unit can be deleted")
                registration = next((r for r in self.runners if r["id"] == runner["id"]), dict(runner))
                effect_attempted = True
                self.forge.delete_runner(registration, token)
                result = f"deleted ({registration.get('scope', 'org')} runner)"
                journal.forge_returned(action_id, int(self.clock()))
            elif action in ("drain", "resume", "start_vm"):
                refusal = claims_api.resume_refusal(self, snapshot, target, now) if action == "resume" else None
                if refusal:
                    raise PermissionError(refusal)
                uuid = (runners.get(target) or {}).get("uuid")
                agent = self._owner(snapshot, action, target, uuid)
                if not agent:
                    raise PermissionError(f"no reporting agent can {action} {target}")
                command = {"id": secrets.token_hex(8), "action": action, "target": target,
                           "actor": actor, "reason": reason, "queued": int(self.clock())}
                if uuid:
                    command["uuid"] = uuid
                # A VM start names the VM: the journal also records the one runner in it, which later shows it booted.
                inside = [r["uuid"] for r in snapshot["runners"] if r.get("vm") == target and r.get("agent") == agent
                          and r.get("uuid")] if action == "start_vm" and not uuid else []
                recorded_as = dict(command, uuid=inside[0]) if len(inside) == 1 else command
                with self.lock:
                    self.recovery.guard_legacy(action,agent,command['queued'])
                    journal.queued(action_id, recorded_as, agent, command["queued"])
                    self.commands.setdefault(agent, []).append(command)
                result = f"queued for {agent}"
            else:
                raise ValueError(f"unknown action {action!r}")
        except (PermissionError, ValueError, ForgejoError) as error:
            if effect_attempted:
                try:
                    journal.uncertain(action_id, int(self.clock()))
                except Exception:
                    self.operations_control_error = "JournalWriteError"
                return {"ok": False, "error": "forge request outcome is uncertain; not replayed",
                        "action_id": action_id, "transport": recorded["transport"], "uncertain": True}
            try:
                journal.refused(action_id, int(self.clock()))
            except Exception:
                self.operations_control_error = "JournalWriteError"
            self.store.audit(actor, str(action), target, reason, f"refused: {error}")
            return {"ok": False, "error": str(error), "action_id": action_id, "transport": recorded["transport"]}
        except Exception as error:
            # An effect may have happened. Leave its persisted intent uncertain;
            # neither parsing an error nor retrying this request can replay it.
            self.operations_control_error = type(error).__name__
            return {"ok": False, "error": "control outcome is uncertain; inspect its journal",
                    "action_id": action_id, "transport": recorded["transport"], "uncertain": True}
        self.store.audit(actor, str(action), target, reason, result)
        return {"ok": True, "result": result, "action_id": action_id, "transport": recorded["transport"]}

    def _owner(self, snapshot: dict, action: str, target: str, uuid: str | None = None) -> str | None:
        """The one live host agent that owns this control, or a refusal.

        Only host agents carry controls: an Incus runner's guest agent reports
        usage, while its pause marker and the watchdog live on the host. Two
        claimants, or a silent owner, is refused rather than guessed at.
        """
        now = int(self.clock())
        with self.lock:
            reports = dict(self.agents)
        owners = []
        for name, report in reports.items():
            if report.get("role", "host") != "host":
                continue
            if action == "start_vm":
                supported = any(vm.get("name") == target and "start_vm" in vm.get("controls", [])
                                for vm in report.get("vms", []))
                if supported:
                    owners.append((name, report, supported))
            else:
                matches = [r for r in report.get("runners", [])
                           if r.get("name") == target or (uuid and r.get("uuid") == uuid)]
                if matches:
                    # A launchd runner is drained only by an agent that vouches for its graceful stop.
                    supported = (len(matches) == 1 and action in matches[0].get("controls", [])
                                 and (action != "drain" or matches[0].get("kind") != "launchd"
                                      or matches[0].get("launchd_graceful_stop") is True))
                    owners.append((name, report, supported))
        if len(owners) > 1:
            raise PermissionError(f"{len(owners)} agents claim {target}; fix their configs")
        if not owners:
            return None
        name, report, supported = owners[0]
        if not supported:
            return None
        if now - int(report.get("received", 0)) > AGENT_STALE:
            raise PermissionError(f"agent {name} has not reported for {now - int(report.get('received', 0))} s")
        return name

    def fresh(self) -> bool:
        """The forge answered the last poll and the snapshot is recent."""
        snapshot = self.snapshot
        return bool(self.forge_ok and snapshot and int(self.clock()) - snapshot["generated"] <= 3 * POLL_SECONDS)

    def job_detail(self, task_id: int) -> dict:
        names = {runner["uuid"]: runner["name"] for runner in self.runners}
        task = self.store.task(task_id) or {}
        if task and not task.get("runner"):
            task["runner"] = names.get(task.get("runner_uuid"))
        recent = self.store.recent_runs_of(task.get("name", ""), 10, task.get("repo")) if task else []
        return {"task": task, "recent": recent, "usage": self.store.series("task", str(task_id)),
                "host_usage": self.store.series("host", fleet.host_of(task.get("runner") or ""),
                                                (task.get("started") or 0) - 60) if task.get("runner") else []}


OPERATOR_TRANSPORT = "operator requests are taken over TLS, from this host, or from a private LAN address in control_networks"


def make_handler(collector: Collector):
    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "ci-fleetd"

        def log_message(self, *args):
            pass

        def _send(self, status: int, body, content_type="application/json", *, volatile=()):
            """Send a response. A JSON GET carries a validator (``ETag``; ``If-None-Match`` gets 304) and is
            gzipped for a client that accepts it. ``volatile`` names top-level keys that only date the
            body (a snapshot's ``generated``): they stay out of the validator, which is then weak, and
            travel as ``X-CI-Fleet-<Key>`` headers on 200 and 304 alike, so an unchanged view costs no
            body and the client still learns how old it is."""
            data = body if isinstance(body, bytes) else (
                body.encode() if isinstance(body, str) else json.dumps(body).encode())
            headers, cache = {}, "no-store"
            if self.command == "GET" and status == 200 and content_type == "application/json":
                stable = data
                if volatile and isinstance(body, dict):
                    stable = json.dumps({key: value for key, value in body.items() if key not in volatile}).encode()
                    headers.update({"X-CI-Fleet-" + key.capitalize(): str(body[key])
                                    for key in volatile if body.get(key) is not None})
                tag = ("W/" if volatile else "") + '"' + hashlib.sha256(stable).hexdigest()[:32] + '"'
                headers.update({"ETag": tag, "Vary": "Accept-Encoding", "X-CI-Fleet-Now": str(int(collector.clock()))})
                cache = "no-cache"  # may be kept, must be revalidated
                asked = [item.strip().removeprefix("W/") for item in (self.headers.get("If-None-Match") or "").split(",")]
                if "*" in asked or tag.removeprefix("W/") in asked:
                    status, data = 304, b""
                elif len(data) >= GZIP_MIN_BYTES and any(
                        item.split(";")[0].strip().lower() == "gzip" and not re.search(r";\s*q=0(\.0*)?\s*$", item)
                        for item in (self.headers.get("Accept-Encoding") or "").split(",")):
                    data = gzip.compress(data, compresslevel=5, mtime=0)
                    headers["Content-Encoding"] = "gzip"
            self.send_response(status)
            if status != 304:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def _scheduler_audit_scope(self):
            """Which dispatcher operations this caller may read: "all" for an org administrator, "jobs" (job
            placement only) for a writer of the scheduler repository, None otherwise. A token is read only over
            the operator transport."""
            auth = self.headers.get_all("Authorization", [])
            if not (collector.scheduler and len(auth) == 1 and auth[0].startswith("token ") and self._operator_transport()):
                return None
            token = auth[0][6:]
            # Deciding it asks the forge two or three times; a console polls the journal, so a token's answer
            # is kept a minute (by its hash), as long as a permission change may take to be seen.
            key = hashlib.sha256(token.encode()).hexdigest()
            now = time.monotonic()
            cache = collector.scheduler_scopes
            if key in cache and cache[key][0] > now:
                return cache[key][1]
            scope = None
            try:
                actor = collector.forge.login(token)
                if actor and collector.forge.may_administer_org(actor, token) is True:
                    scope = "all"
                elif actor and collector.forge.may_write_repo(collector.scheduler_repo, token):
                    scope = "jobs"
            except ForgejoError:
                return None  # not an answer: asked again next time
            for old in [k for k, (until, _) in list(cache.items()) if until <= now]:
                cache.pop(old, None)
            if len(cache) < 1024:
                cache[key] = (now + 60, scope)
            return scope

        def _body(self) -> dict:
            length = min(int(self.headers.get("Content-Length") or 0), 2_000_000)
            return json.loads(self.rfile.read(length) or b"{}")

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/api/catalog":
                return self._catalog(url, False)
            if url.path == "/api/scheduler/job-size":
                return self._job_size(url)
            query = dict(urllib.parse.parse_qsl(url.query))
            if url.path == "/api/scheduler":
                if not collector.scheduler:
                    return self._send(200, {"configured": False})
                try:
                    now = int(collector.clock())
                    view = collector.scheduler.view(now)
                    for host in (view["controller"] or {}).get("hosts") or []:
                        if isinstance(host, dict) and isinstance(host.get("name"), str):
                            host["voter"] = collector.worker_voter(host["name"])
                    scope = self._scheduler_audit_scope()
                    if scope:
                        view["audit_access"] = True
                    if scope == "jobs":
                        view["operations"] = [op for op in view["operations"] if op["action"] in JOB_ACTIONS]
                    if not view.get("audit_access"):
                        view["operations"] = []
                        if view["controller"]:
                            view["controller"]["preference"] = None
                            view["controller"]["manual_outcome"] = None
                    return self._send(200, view | {"configured": True, "repo": collector.scheduler_repo})
                except sqlite3.Error:
                    return self._send(503, {"error": "scheduler storage unavailable"})
            if url.path=='/api/capacity' or url.path.startswith('/api/capacity/'):
                try:
                    if len(url.query)>2048:raise ValueError('capacity query exceeds bound')
                    parameters=urllib.parse.parse_qs(url.query,keep_blank_values=True)
                    if any(len(v)!=1 for v in parameters.values()):raise ValueError('capacity parameters must not repeat')
                    parameters={k:v[0] for k,v in parameters.items()};now=int(collector.clock())
                    if url.path=='/api/capacity':
                        action_protocol.fields(parameters,(),('section','after','limit','repo'))
                        limit=parameters.get('limit','25')
                        if not re.fullmatch(r'[1-9][0-9]{0,2}',limit):raise ValueError('capacity limit must be1–100')
                        page=collector.store.capacity.page(now,section=parameters.get('section','selectors'),after=parameters.get('after'),
                            limit=int(limit),repo=parameters.get('repo'),upstream_error=collector.operations_error)
                        if parameters.get('section','selectors')=='selectors' and not parameters.get('after'):
                            # Slot use per host over the last day, sampled each minute from the runners' own state.
                            page['host_hours']=collector.store.host_hours(now-86400)
                        return self._send(200,page)
                    if url.path=='/api/capacity/pool':
                        action_protocol.fields(parameters,('selector_key',))
                        return self._send(200,collector.store.capacity.pool(parameters['selector_key'],now,collector.operations_error))
                    if url.path=='/api/capacity/request':
                        action_protocol.fields(parameters,('actor','request_id'))
                        return self._send(200,collector.store.capacity.request(parameters['actor'],parameters['request_id'],now))
                    match=re.fullmatch(r'/api/capacity/plans/([a-f0-9]{32})',url.path)
                    if match:
                        action_protocol.fields(parameters,(),('version',))
                        version=parameters.get('version')
                        if version is not None and not re.fullmatch(r'[1-9][0-9]{0,18}',version):raise ValueError('invalid plan revision')
                        return self._send(200,collector.store.capacity.plan(match[1],now,int(version) if version is not None else None))
                    return self._send(404,{'error':'unknown capacity metadata route'})
                except APIError as error:return self._send(error.status,error.body)
                except ValueError as error:return self._send(400,{'error':str(error)})
                except Exception:return self._send(503,{'error':'capacity metadata unavailable'})
            if url.path=='/api/supervisor':
                if url.query:return self._send(400,{'error':'supervisor read accepts no query'})
                try:return self._send(200,collector.supervisor.view())
                except Exception:return self._send(503,{'error':'supervisor metadata unavailable'})
            if url.path=='/api/supervisor/change':
                try:
                    if len(url.query)>128:raise ValueError('policy change query exceeds bound')
                    values=urllib.parse.parse_qs(url.query,keep_blank_values=True)
                    action_protocol.fields(values,('change_id',))
                    if len(values['change_id'])!=1:raise ValueError('change identity must not repeat')
                    return self._send(200,collector.supervisor.change(values['change_id'][0]))
                except APIError as error:return self._send(error.status,error.body)
                except ValueError as error:return self._send(400,{'error':str(error)})
                except Exception:return self._send(503,{'error':'policy history unavailable'})
            if url.path.startswith('/api/supervisor/'):
                return self._send(404,{'error':'unknown supervisor read route'})
            if url.path.startswith('/api/recovery/'):
                try:
                    if len(url.query)>2048:raise ValueError('recovery query exceeds bound')
                    values=urllib.parse.parse_qs(url.query,keep_blank_values=True)
                    if any(len(v)!=1 for v in values.values()):raise ValueError('recovery parameters must not repeat')
                    values={k:v[0] for k,v in values.items()}
                    if url.path=='/api/recovery/resources':
                        action_protocol.fields(values,())
                        return self._send(200,collector.recovery.resources())
                    if url.path=='/api/recovery/plan':
                        action_protocol.fields(values,('resource_id',))
                        return self._send(200,collector.recovery.plan(values['resource_id']))
                    if url.path=='/api/recovery/request':
                        action_protocol.fields(values,('actor','resource_id','request_id'))
                        return self._send(200,collector.recovery.request_status(values['actor'],values['resource_id'],values['request_id']))
                    return self._send(404,{'error':'unknown recovery read route'})
                except APIError as error:return self._send(error.status,error.body)
                except ActionConflict as error:return self._send(409,{'error':str(error)})
                except ValueError as error:return self._send(400,{'error':str(error)})
                except Exception:return self._send(503,{'error':'recovery data unavailable'})
            if url.path == "/api/artifact-storage":
                if url.query:
                    return self._send(400, {"error": "Artifact storage accepts no query."})
                try:
                    return self._send(200, collector.artifact_storage_view())
                except (sqlite3.Error, ValueError):
                    return self._send(503, {"error": "Artifact storage data unavailable."})
            if url.path == "/api/overflow":
                return self._send(200, collector.overflow(collector.clock()))
            if url.path in ("/api/claims", "/api/intents", "/api/brief", "/api/claims/preview", "/api/occupancy") or url.path.startswith(controller_api.PREFIXES):
                try:
                    return self._send(*claims_api.get(collector, url.path, url.query, int(collector.clock())))
                except (OperationsError, sqlite3.Error):
                    return self._send(503, {"error": "coordination storage unavailable"})
            if url.path in ("/api/access", "/api/access/grants"):
                try:
                    return self._send(*access_api.get(collector, url.path, url.query, int(collector.clock())))
                except (OperationsError, sqlite3.Error):
                    return self._send(503, {"error": "access storage unavailable"})
            watched = re.fullmatch(r"/api/actions/([0-9a-f]{32})/watched", url.path)
            if watched:
                try:
                    return self._send(200, collector.watched(watched[1]))
                except (APIError, OperationsError, sqlite3.Error, ValueError):
                    return self._send(503, {"error": "operations storage unavailable", "component": "operations"})
            if url.path == "/api/journal" and journal_view.unified(url.query):
                try:
                    return self._send(200, collector.journal(url.query, self._scheduler_audit_scope))
                except APIError as error:
                    return self._send(error.status, error.body)
                except (OperationsError, sqlite3.Error, ValueError):
                    return self._send(503, {"error": "journal storage unavailable", "component": "operations"})
            if url.path in ("/api/operations", "/api/incidents", "/api/journal", "/api/actions") or url.path.startswith(("/api/incidents/", "/api/actions/")):
                try:
                    return self._send(200, collector.operations_read(url.path, url.query))
                except APIError as error:
                    return self._send(error.status, error.body)
                except ValueError:
                    return self._send(503, {"error": "operations data incompatible", "component": "operations"})
            if url.path == "/api/releases":
                return self._send(200, collector.releases.view(), volatile=("generated",))
            if url.path == "/api/devices":
                try:
                    return self._send(200, collector.store.devices.view(
                        int(collector.clock()), configured=bool(collector.notifier_token)))
                except (OperationsError, sqlite3.Error):
                    return self._send(503, {"error": "device registry unavailable"})
            if url.path == "/api/notifier/devices":
                refusal = self._notifier()
                if refusal:
                    return self._send(*refusal)
                try:
                    return self._send(200, collector.notifier_work())
                except (APIError, OperationsError, sqlite3.Error, ValueError):
                    return self._send(503, {"error": "device registry unavailable"})
            if url.path == "/api/attention":
                asked = urllib.parse.parse_qs(url.query, keep_blank_values=True)
                actor = asked.get("actor", [""])
                if set(asked) - {"actor"} or len(actor) != 1 or not re.fullmatch(r"[\w.-]{0,64}", actor[0]):
                    return self._send(400, {"error": "the only parameter is actor, a forge login"})
                return self._send(200, collector.attention(actor[0] or None), volatile=("generated",))
            snapshot = collector.snapshot or collector.rebuild(int(collector.clock()))
            if url.path == "/api/snapshot":
                age = int(collector.clock()) - snapshot["generated"]
                hosts = [{key: value for key, value in host.items() if key not in {"_claim_memory", "_incus_reservations"}}
                         for host in snapshot["hosts"]]
                return self._send(200, dict(snapshot, hosts=hosts, age=age, fresh=collector.fresh()))
            if url.path == "/api/finished":
                try:
                    parameters = urllib.parse.parse_qs(url.query, keep_blank_values=True)
                    if any(len(values) != 1 for values in parameters.values()):
                        raise ValueError("finished parameters must not be repeated")
                    finished_query = {key: values[0] for key, values in parameters.items()}
                    value = finished_query.get("limit", str(FINISHED_PAGE_SIZE))
                    if not re.fullmatch(r"[1-9][0-9]{0,2}", value):
                        raise ValueError("limit must be between 1 and 100")
                    host = finished_query.get("host", "")
                    window = finished_query.get("window", "")
                    if (host and not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", host)) or window not in ("", "history"):
                        raise ValueError("invalid finished host or history window")
                    page = collector.finished_page(limit=int(value), cursor=finished_query.get("cursor", ""),
                                                   text=finished_query.get("q", ""), history=window == "history", host=host)
                    return self._send(200, page)
                except ValueError as error:
                    return self._send(400, {"error": str(error)})
            if url.path == "/api/failures":
                try:
                    parameters = urllib.parse.parse_qs(url.query, keep_blank_values=True)
                    if set(parameters) - {"days", "repo"} or any(len(values) != 1 for values in parameters.values()):
                        raise ValueError("failures accepts days and repo, once each")
                    days = parameters.get("days", ["7"])[0]
                    repo = parameters.get("repo", [""])[0]
                    if not re.fullmatch(r"[1-9][0-9]?", days) or int(days) > 90:
                        raise ValueError("days must be between 1 and 90")
                    if repo and not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repo):
                        raise ValueError("invalid repository")
                    return self._send(200, collector.failures_view(days=int(days), repo=repo or None))
                except ValueError as error:
                    return self._send(400, {"error": str(error)})
            if url.path == "/api/job-stats":
                try:
                    parameters = urllib.parse.parse_qs(url.query, keep_blank_values=True)
                    if set(parameters) - {"days", "repo", "tz"} or any(len(values) != 1 for values in parameters.values()):
                        raise ValueError("job-stats accepts days, repo and tz, once each")
                    days = parameters.get("days", ["7"])[0]
                    repo = parameters.get("repo", [""])[0]
                    if days not in ("1", "7", "30", "90"):
                        raise ValueError("days must be 1, 7, 30 or 90")
                    if repo and not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repo):
                        raise ValueError("invalid repository")
                    return self._send(200, collector.job_stats_view(days=int(days), repo=repo or None,
                                                                    tz=parameters.get("tz", ["UTC"])[0]))
                except ValueError as error:
                    return self._send(400, {"error": str(error)})
                except sqlite3.Error:
                    return self._send(503, {"error": "the job history could not be read"})
            if url.path == "/api/pr":
                repo, number = query.get("repo", ""), query.get("number", "")
                if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"[1-9][0-9]{0,8}", number):
                    return self._send(400, {"error": "repo is owner/name and number is a PR number"})
                return self._send(200, collector.pr_detail(repo, int(number)))
            if url.path == "/api/lane":
                return self._send(200, collector.lane_view())
            if url.path == "/api/lane/pr":
                repo, number = query.get("repo") or collector.home, query.get("number", "")
                head = query.get("head") or None
                if (not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"[1-9][0-9]{0,8}", number)
                        or (head and not re.fullmatch(r"[0-9a-f]{40}", head))):
                    return self._send(400, {"error": "repo is owner/name, number a PR number, head a full SHA"})
                state = collector.lane.pr_state(repo, int(number), head)
                if query.get("text"):
                    return self._send(200, state["line"] + "\n", "text/plain; charset=utf-8")
                return self._send(200, dict(state, events=collector.lane.store.events(repo=repo, pr=int(number), limit=50)))
            if url.path == "/api/prs":
                return self._send(200, explain.prs(snapshot, repo=query.get("repo")) + "\n",
                                  "text/plain; charset=utf-8")
            try:
                if url.path.startswith("/api/job/"):
                    return self._send(200, collector.job_detail(int(url.path.rsplit("/", 1)[-1])))
                if url.path == "/api/why":
                    text = explain.why(snapshot, pr=query.get("pr"), repo=query.get("repo"),
                                       run=int(query["run"]) if query.get("run") else None,
                                       task=int(query["task"]) if query.get("task") else None)
                    return self._send(200, text + "\n", "text/plain; charset=utf-8")
            except ValueError:
                return self._send(400, {"error": "run, task and job ids are numbers"})
            if url.path == "/api/status":
                return self._send(200, explain.status(snapshot) + "\n", "text/plain; charset=utf-8")
            if url.path == "/api/drift":
                if query.get("format") == "json":
                    return self._send(200, {"generated": snapshot["generated"], "drift": snapshot["drift"]})
                return self._send(200, explain.drift(snapshot) + "\n", "text/plain; charset=utf-8")
            if url.path == "/api/activity":
                if query.get("text"):
                    return self._send(200, explain.activity(snapshot) + "\n", "text/plain; charset=utf-8")
                return self._send(200, dict(snapshot["activity"], generated=snapshot["generated"]))
            if url.path == "/api/audit":
                return self._send(200, collector.store.audit_log(200))
            if url.path == "/metrics":
                return self._send(200, metrics.render(snapshot, poll_seconds=collector.poll_seconds,
                                                      api_calls=collector.forge.calls, forge_up=collector.fresh(),
                                                      operations=collector.operations_metrics(),
                                                      lane=dict(collector.lane.metrics(), error=collector.lane_error),
                                                      failures=collector.failures_metrics()),
                                  "text/plain; version=0.0.4")
            if url.path == "/healthz":
                fresh = collector.fresh()
                health = collector.operations_health()
                body = {"forge": collector.forge_ok, "fresh": fresh, "error": collector.forge_error, "operations": health}
                operator_tls = getattr(collector, "operator_tls", None)  # absent on a test's stand-in collector
                if operator_tls is not None:
                    # Which certificate the operator_https listener serves. A renewed pair that did not load is
                    # said here ("stale") while the old one keeps being served; the collector itself is healthy.
                    body["operator_https"] = operator_tls.status()
                return self._send(200 if fresh and health["available"] else 503, body)
            name = "index.html" if url.path in ("/", "") else url.path.lstrip("/")
            path = (UI / name).resolve()
            if UI.resolve() in path.parents and path.is_file():
                kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                return self._send(200, path.read_bytes(), kind)
            return self._send(404, {"error": "not found"})

        def _owner_report(self, url):
            if url.query:
                return self._send(400, {'error':'owner reports accept no query'})
            if not (ipaddress.ip_address(self.client_address[0]).is_loopback or isinstance(self.connection, ssl.SSLSocket)):
                return self._send(403, {'error':'owner reports require TLS or a local encrypted tunnel'})
            headers = self.headers.get_all('Authorization', [])
            if len(headers) != 1 or not headers[0].startswith('Bearer '):
                return self._send(401, {'error':'owner credential required'})
            authenticated = collector.owner_registry.authenticate(headers[0][7:])
            if authenticated is None:
                return self._send(401, {'error':'owner credential rejected'})
            try:
                lengths = self.headers.get_all('Content-Length', [])
                if len(lengths) != 1 or self.headers.get('Transfer-Encoding'):
                    return self._send(400, {'error':'one bounded Content-Length is required'})
                length = int(lengths[0])
                if not 0 <= length <= action_protocol.MAX_REPORT_BYTES:
                    return self._send(413, {'error':'owner report exceeds byte bound'})
                self.connection.settimeout(5)
                body = action_protocol.decoded(self.rfile.read(length))
                result=collector.claim_owner(authenticated,body) if url.path=='/api/owner/claim' else collector.accept_owner_report(authenticated,body)
                return self._send(200,result)
            except (ValueError, RecursionError):
                return self._send(400, {'error':'invalid owner report'})
            except ActionConflict:
                return self._send(409, {'error':'owner report conflicts with durable state'})
            except OperationsError:
                return self._send(503, {'error':'owner report persistence unavailable'})
            except Exception:
                return self._send(503, {'error':'owner report storage unavailable'})

        def _recovery_start(self,url):
            if url.query:return self._send(400,{'error':'guarded mutations accept no query'})
            if not self._operator_transport():return self._send(403,{'error':OPERATOR_TRANSPORT})
            if not collector.allowed_address(self.client_address[0]):return self._send(403,{'error':'controls are not accepted from this address'})
            headers=self.headers.get_all('Authorization',[])
            if len(headers)!=1 or not headers[0].startswith('token '):return self._send(401,{'error':'operator Forgejo token required'})
            token=headers[0][6:].strip()
            if not token:return self._send(401,{'error':'operator Forgejo token required'})
            try:actor,allowed=collector.operator(token)
            except ForgejoError:return self._send(401,{'error':'the forge rejected that token'})
            if not allowed:return self._send(403,{'error':'operator permission required'})
            try:
                lengths=self.headers.get_all('Content-Length',[])
                if len(lengths)!=1 or self.headers.get('Transfer-Encoding'):raise ValueError('one bounded Content-Length required')
                length=int(lengths[0])
                limit=65536 if url.path.startswith('/api/supervisor/') else 32768 if url.path.startswith('/api/capacity/') else 8192
                if not 0<=length<=limit:return self._send(413,{'error':'guarded mutation exceeds byte bound'})
                self.connection.settimeout(5)
                body=action_protocol.decoded(self.rfile.read(length),limit)
                if url.path=='/api/capacity/plans':return self._send(200,collector.store.capacity.create_plan(actor,body,int(collector.clock())))
                capacity_plan=re.fullmatch(r'/api/capacity/plans/([a-f0-9]{32})',url.path)
                if capacity_plan:return self._send(200,collector.store.capacity.update_plan(capacity_plan[1],actor,body,int(collector.clock())))
                if url.path=='/api/supervisor/policy':return self._send(200,collector.supervisor.update(actor,body))
                if url.path=='/api/supervisor/reset':return self._send(200,collector.supervisor.reset(actor,body))
                return self._send(200,collector.recovery.start(actor,body))
            except APIError as error:return self._send(error.status,error.body)
            except ActionConflict as error:return self._send(409,{'error':str(error)})
            except ValueError as error:return self._send(400,{'error':str(error)})
            except Exception:return self._send(503,{'error':'recovery persistence unavailable; inspect request history before another submission'})

        def _lane_post(self, url):
            token = (self.headers.get("Authorization") or "").removeprefix("token ").strip()
            try:
                body = self._body()
                if not isinstance(body, dict):
                    raise lane_mod.LaneError(400, "send a JSON object")
                if url.path == "/api/lane/replay":  # a read: recorded inputs through proposed settings
                    return self._send(200, collector.lane.replay(body.get("settings") or {}))
                if not token:
                    raise lane_mod.LaneError(401, "sign in: send Authorization: token <your forge token>")
                if not self._operator_transport():
                    raise lane_mod.LaneError(403, "tokens are accepted only over TLS, loopback or a control network")
                if url.path == "/api/lane/request":
                    return self._send(200, collector.lane_request(token, body))
                if url.path == "/api/lane/leave":
                    return self._send(200, collector.lane_leave(token, body))
                if url.path == "/api/lane/dissolve":
                    actor = collector.lane_operator(token, self.client_address[0])
                    if collector.lane.batches is None:
                        raise lane_mod.LaneError(409, "batch execution is not configured: no batch is in flight")
                    with collector.lane.write_lock:
                        seats = collector.lane.batches.dissolve_all(int(collector.clock()), actor)
                    return self._send(200, {"seats": seats})
                if url.path == "/api/lane/rearm":
                    actor = collector.lane_operator(token, self.client_address[0])
                    if set(body) - {"reason"}:
                        raise lane_mod.LaneError(400, "rearm takes reason")
                    return self._send(200, collector.lane.rearm(actor, str(body.get("reason") or "")))
                if url.path in ("/api/lane/mode", "/api/lane/settings"):
                    actor = collector.lane_operator(token, self.client_address[0])
                    if url.path == "/api/lane/mode":
                        if set(body) - {"mode", "paused", "reason"}:
                            raise lane_mod.LaneError(400, "mode takes mode, paused and reason")
                        return self._send(200, collector.lane.set_mode(actor, body.get("mode"), paused=body.get("paused"),
                                                                    reason=str(body.get("reason") or "")))
                    return self._send(200, collector.lane.set_settings(actor, body.get("settings") or {}))
                return self._send(404, {"error": "unknown lane route"})
            except lane_mod.LaneError as error:
                return self._send(error.status, dict(error.detail, error=str(error)))
            except ForgejoError as error:
                status = 403 if error.status in (401, 403) else 404 if error.status == 404 else 502
                return self._send(status, {"error": f"the forge refused: {error.status} {error.body[:200]}"})
            except (ValueError, AttributeError, TypeError):
                return self._send(400, {"error": "send a JSON object"})

        def _releases_post(self, url):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            reporting = url.path == "/api/releases/report"
            if length < 0 or length > (releases.REPORT_BYTES if reporting else 8192) or self.headers.get("Transfer-Encoding"):
                return self._send(413, {"error": "the body is too large"})
            try:
                body = self._body()
                if not isinstance(body, dict):
                    raise releases.ReleaseError(400, "send a JSON object")
                auth = self.headers.get("Authorization") or ""
                if reporting:
                    supplied = auth.removeprefix("Bearer ").strip()
                    if not collector.releases_token or not secrets.compare_digest(
                            supplied.encode("utf-8", "replace"), collector.releases_token.encode()):
                        return self._send(401, {"error": "the release reporter's token is required"})
                    return self._send(200, collector.releases.accept(body))
                token = auth.removeprefix("token ").strip()
                if not token:
                    raise releases.ReleaseError(401, "sign in: send Authorization: token <your forge token>")
                if not self._operator_transport():
                    raise releases.ReleaseError(403, OPERATOR_TRANSPORT)
                if not collector.allowed_address(self.client_address[0]):
                    raise releases.ReleaseError(403, "controls are not accepted from this address")
                action = url.path.removeprefix("/api/releases/")
                if action not in ("request", "cancel", "pause"):
                    return self._send(404, {"error": "unknown release route"})
                return self._send(200, collector.release_action(action, token, body))
            except releases.ReleaseError as error:
                return self._send(error.status, dict(error.detail, error=str(error)))
            except ForgejoError as error:
                status = 403 if error.status in (401, 403) else 502
                return self._send(status, {"error": f"the forge refused: {error.status} {error.body[:200]}"})
            except (ValueError, AttributeError, TypeError, KeyError):
                return self._send(400, {"error": "send a JSON object"})

        def _coordination_post(self, url):
            """Claim, intent and lifecycle writes: an operator's Forgejo token over an operator connection."""
            if url.query:
                return self._send(400, {"error": "coordination writes accept no query"})
            if not self._operator_transport() or not collector.allowed_address(self.client_address[0]):
                return self._send(403, {"error": "claims and intents are accepted only over TLS, loopback or a control network"})
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not auth[0].startswith("token ") or not auth[0][6:].strip():
                return self._send(401, {"error": "sign in: send Authorization: token <your forge token>"})
            try:
                actor, allowed = collector.operator(auth[0][6:].strip())
            except ForgejoError:
                return self._send(401, {"error": "the forge rejected that token"})
            if not allowed:
                return self._send(403, {"error": f"{actor} cannot operate the {collector.forge.org} fleet"})
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if len(lengths) != 1 or not lengths[0].isdigit() or self.headers.get("Transfer-Encoding"):
                    raise ValueError("one bounded Content-Length is required")
                if int(lengths[0]) > claims.MAX_BODY:
                    return self._send(413, {"error": "coordination request exceeds its byte bound"})
                self.connection.settimeout(5)
                body = action_protocol.decoded(self.rfile.read(int(lengths[0])), claims.MAX_BODY)
                handler = access_api.post if url.path.startswith("/api/access/") else claims_api.post
                return self._send(*handler(collector, url.path, actor, body, int(collector.clock())))
            except (ValueError, RecursionError) as error:
                return self._send(400, {"error": str(error)})
            except (OperationsError, sqlite3.Error) as error:
                return self._send(503, {"error": _storage_refusal(url.path, error)})

        def _notifier(self):
            """None for ci-fleet-notifier on loopback with its credential, else the refusal."""
            if not collector.notifier_token:
                return 404, {"error": "no notifier is configured on this collector"}
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                return 403, {"error": "the notifier routes are served on loopback only"}
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not auth[0].startswith("Bearer ") or not secrets.compare_digest(
                    auth[0][7:].encode("utf-8", "replace"), collector.notifier_token.encode()):
                return 401, {"error": "notifier credential required"}
            return None

        def _devices_post(self, url):
            """Push registrations (cifleet/devices.py). Registering is an operator's write, with their
            forge token; the rest also take the device's own token, which is good for that device only."""
            now = int(collector.clock())
            registry = collector.store.devices
            if url.query:
                return self._send(400, {"error": "device writes accept no query"})
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if len(lengths) != 1 or not lengths[0].isdigit() or self.headers.get("Transfer-Encoding"):
                    return self._send(400, {"error": "one bounded Content-Length is required"})
                reporting = url.path == "/api/notifier/report"
                refusal = self._notifier() if reporting else None
                if refusal:  # before its larger bound is read: that is the notifier's alone
                    return self._send(*refusal)
                if int(lengths[0]) > (devices.REPORT_MAX_BODY if reporting else devices.MAX_BODY):
                    return self._send(413, {"error": "device request exceeds its byte bound"})
                self.connection.settimeout(5)
                body = json.loads(self.rfile.read(int(lengths[0])) or b"{}")
            except (ValueError, OSError):
                return self._send(400, {"error": "send a JSON object"})
            try:
                if reporting:
                    return self._send(200, registry.report(body, now))
                if not self._operator_transport() or not collector.allowed_address(self.client_address[0]):
                    return self._send(403, {"error": "device registrations are accepted only over TLS, loopback or a control network"})
                auth = self.headers.get_all("Authorization", [])
                kind, _, secret = (auth[0] if len(auth) == 1 else "").partition(" ")
                secret = secret.strip()
                route = re.fullmatch(r"/api/devices(?:/([A-Za-z0-9][A-Za-z0-9-]{7,63})/(push|watch|revoke))?", url.path)
                if not route:
                    return self._send(404, {"error": "not found"})
                device_id, verb = route[1], route[2]
                if kind == "Device" and secret and device_id:
                    if not registry.authenticate(device_id, secret, now):
                        return self._send(401, {"error": "that is not this device's token, or its registration has lapsed; "
                                                         "register the device again"})
                elif kind == "token" and secret and verb != "push":
                    try:
                        login, allowed = collector.operator(secret)
                    except ForgejoError:
                        return self._send(401, {"error": "the forge rejected that token"})
                    if not allowed:
                        return self._send(403, {"error": f"{login} cannot operate the {collector.forge.org} fleet"})
                    if not device_id:
                        return self._send(200, registry.register(login, hashlib.sha256(secret.encode()).hexdigest(), body, now))
                else:
                    return self._send(401, {"error": "sign in: send Authorization: token <your forge token>"
                                            if not device_id else
                                            "send this device's token (Authorization: Device <token>)"
                                            + ("" if verb == "push" else " or an operator's forge token")})
                if verb == "push":
                    return self._send(200, registry.refresh(device_id, body, now))
                if verb == "watch":
                    return self._send(200, registry.watch(device_id, body, now))
                return self._send(200, {"revoked": registry.revoke(device_id), "device_id": device_id})
            except devices.DeviceError as error:
                return self._send(error.status, {"error": str(error)})
            except (OperationsError, sqlite3.Error):
                return self._send(503, {"error": "device registry unavailable"})

        def _artifact_storage_post(self, url, action):
            if url.query:
                return self._send(400, {"error": "Artifact storage controls accept no query."})
            if not self._operator_transport() or not collector.allowed_address(self.client_address[0]):
                return self._send(403, {"error": "Artifact storage controls require an allowed operator connection."})
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not auth[0].startswith("token ") or not auth[0][6:].strip():
                return self._send(401, {"error": "Sign in with your Forgejo token."})
            try:
                actor, allowed = collector.operator(auth[0][6:].strip())
            except ForgejoError:
                return self._send(401, {"error": "The forge rejected that token."})
            if not allowed:
                return self._send(403, {"error": f"{actor} cannot operate the {collector.forge.org} fleet."})
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,9}", lengths[0])
                        or self.headers.get("Transfer-Encoding")):
                    return self._send(400, {"error": "One bounded Content-Length is required."})
                length = int(lengths[0])
                if length > 4096:
                    return self._send(413, {"error": "Artifact storage request exceeds 4 KiB."})
                self.connection.settimeout(5)
                body = action_protocol.decoded(self.rfile.read(length), 4096)
                result = collector.artifact_storage.operate(action, actor, body)
                return self._send(202 if action == "verify" else 200, result)
            except artifact_storage.StorageError as error:
                return self._send(error.status, {"error": str(error)})
            except (ValueError, RecursionError, OSError):
                return self._send(400, {"error": "Invalid artifact storage request."})
            except sqlite3.Error:
                return self._send(503, {"error": "Artifact storage audit or state unavailable. Refresh before retrying."})

        def _operator_transport(self):
            """Whether a forge token may arrive on this connection: over TLS, from this host, or from a private
            LAN address the collector takes controls from. A tailnet address (100.64.0.0/10) is none of these
            over plain HTTP: off the LAN the way in is ``operator_https`` (docs/mobile/ACCESS.md)."""
            address = ipaddress.ip_address(self.client_address[0])
            if address.is_loopback or isinstance(self.connection, ssl.SSLSocket):
                return True
            private_lans = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
            return (any(address in ipaddress.ip_network(net) for net in private_lans)
                    and collector.allowed_address(str(address)))

        def _job_size(self, url):
            """The container size one job declares at one commit, for the controller only.

            The controller sizes a same-repository attempt from its own commit,
            never above the catalog; the collector parses the workflow, as it
            does for the catalog. A commit never changes, so each answer
            (including "none") is cached.
            """
            if not collector.scheduler:
                return self._send(404, {"error": "scheduler channel is not configured"})
            if not (ipaddress.ip_address(self.client_address[0]).is_loopback
                    or isinstance(self.connection, ssl.SSLSocket)):
                return self._send(403, {"error": "controller reads require TLS or loopback"})
            auth = self.headers.get_all("Authorization", [])
            if (len(auth) != 1 or not auth[0].startswith("Bearer ")
                    or not secrets.compare_digest(auth[0][7:].encode(), collector.scheduler_token.encode())):
                return self._send(401, {"error": "scheduler credential required"})
            try:
                if len(url.query) > 1024:
                    raise ValueError("job size query exceeds its bound")
                params = urllib.parse.parse_qs(url.query, keep_blank_values=True)
                if set(params) != {"repo", "commit", "workflow", "job"} or any(len(v) != 1 for v in params.values()):
                    raise ValueError("job size needs one repo, commit, workflow and job")
                repo, commit, workflow, job = (params[key][0] for key in ("repo", "commit", "workflow", "job"))
                if repo != collector.scheduler_repo:
                    return self._send(404, {"error": "repository is not the scheduler's"})
                if not re.fullmatch(r"[0-9a-f]{40}", commit) or not 0 < len(job) <= 200:
                    raise ValueError("job size needs a full commit and a job name")
                key = (repo, commit, workflow, job)
                # One forge read per commit at a time: concurrent misses wait for the first.
                with collector.job_sizes_fetch:
                    with collector.job_sizes_lock:
                        known = collector.job_sizes.get(key)
                    if known is None:
                        try:
                            size, guest = catalog.declared_job(collector.forge, repo, commit, workflow, job)
                        except (ValueError, RecursionError):
                            # Unparseable, oversized or jobless at this commit: that never changes.
                            size = guest = None
                        # "guest" is what a label class judges its ceiling by (catalog.declared_job).
                        known = {"declared": {"vcpus": size[0], "memory_mib": size[1]} if size else None,
                                 "guest": {"vcpus": guest[0], "memory_mib": guest[1]} if guest else None}
                        with collector.job_sizes_lock:
                            if key not in collector.job_sizes:
                                while len(collector.job_sizes) >= JOB_SIZE_CACHE:
                                    collector.job_sizes.pop(next(iter(collector.job_sizes)))
                                collector.job_sizes[key] = known
                return self._send(200, known)
            except catalog.ParserUnavailable as error:
                return self._send(503, {"error": str(error)})
            except ForgejoError as error:
                return self._send(502 if error.status != 404 else 404, {"error": "forge read failed"})
            except (ValueError, OSError):
                return self._send(400, {"error": "job size request is invalid"})

        def _scheduler_post(self, url):
            if not collector.scheduler:
                return self._send(404, {"error": "scheduler channel is not configured"})
            internal = url.path.endswith("/exchange")
            if url.query:
                return self._send(400, {"error": "scheduler operations accept no query"})
            if internal and not (ipaddress.ip_address(self.client_address[0]).is_loopback or isinstance(self.connection, ssl.SSLSocket)):
                return self._send(403, {"error": "controller exchanges require TLS or loopback"})
            if not internal and not self._operator_transport():
                return self._send(403, {"error": "scheduler requests require an operator connection"})
            if not internal and not collector.allowed_address(self.client_address[0]):
                return self._send(403, {"error": "controls are not accepted from this address"})
            auth = self.headers.get_all("Authorization", [])
            prefix = "Bearer " if internal else "token "
            if len(auth) != 1 or not auth[0].startswith(prefix):
                return self._send(401, {"error": "scheduler credential required"})
            token = auth[0][len(prefix):]
            if internal and not secrets.compare_digest(token.encode(), collector.scheduler_token.encode()):
                return self._send(401, {"error": "scheduler credential rejected"})
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if len(lengths) != 1 or not lengths[0].isdigit() or self.headers.get("Transfer-Encoding"):
                    raise ValueError("one bounded Content-Length is required")
                length = int(lengths[0])
                if not 0 < length <= (SCHEDULER_MAX_BODY if internal else 8192):
                    return self._send(413, {"error": "scheduler request exceeds its byte limit"})
                self.connection.settimeout(5)
                data = self.rfile.read(length)
                if len(data) != length:
                    raise ValueError("incomplete scheduler request")
                body = json.loads(data)
                now = int(collector.clock())
                if internal:
                    snapshot = body.get("snapshot", {}) if isinstance(body, dict) else {}
                    if isinstance(snapshot, dict):
                        entries = [snapshot.get(field) for field in ("decision", "lease", "preference", "manual_outcome")]
                        queue_status = snapshot.get("queue_status")
                        if isinstance(queue_status, dict):
                            for field in ("attempts", "coverage"):
                                if isinstance(queue_status.get(field), list):
                                    entries += queue_status[field]
                        if any(isinstance(entry, dict) and entry.get("repo") != collector.scheduler_repo
                               for entry in entries):
                            raise ValueError("scheduler evidence belongs to a different repository")
                    return self._send(200, claims_api.exchange(collector, body, now))
                command = validate_command(body)
                actor = collector.forge.login(token)
                if not actor:
                    return self._send(401, {"error": "Forgejo login unavailable"})
                if command["action"] in JOB_ACTIONS:
                    repo = command["attempt"]["repo"]
                    allowed = repo == collector.scheduler_repo and collector.forge.may_write_repo(repo, token)
                else:
                    allowed = collector.forge.may_administer_org(actor, token) is True
                if not allowed:
                    return self._send(403, {"error": "Forgejo permissions do not allow this scheduler operation"})
                return self._send(200, collector.scheduler.submit(command, actor, now))
            except ForgejoError:
                return self._send(401, {"error": "Forgejo authorization failed"})
            except SchedulerConflict as error:
                return self._send(409, {"error": str(error)})
            except (ValueError, RecursionError) as error:
                return self._send(400, {"error": str(error)})
            except (sqlite3.Error, OSError):
                return self._send(503, {"error": "scheduler request outcome unavailable"})

        def _catalog(self, url, write):
            if not collector.catalog:
                return self._send(503, {"error": "Catalog needs durable collector storage"})
            secure = self._operator_transport()
            try:
                params = urllib.parse.parse_qs(url.query, keep_blank_values=True)
                if set(params) - {"repo"} or len(params.get("repo", [])) > 1:
                    raise ValueError("Choose one watched repository")
                with collector.lock:
                    repos = list(collector.repos)
                    repo = (params.get("repo") or [collector.home or next(iter(repos), "")])[0]
                    branch = collector.source_branch(repo)
                if repo not in repos:
                    return self._send(404, {"error": "Repository is outside the watched catalog"})
                auth = self.headers.get_all("Authorization", [])
                actor = ""
                if secure and collector.allowed_address(self.client_address[0]) and (
                    len(auth) == 1 and auth[0].startswith("token ")
                ):
                    try:
                        token = auth[0][6:]
                        login = collector.forge.login(token)
                        if login and collector.forge.may_write_repo(repo, token):
                            actor = login
                    except ForgejoError:
                        pass
                if not write:
                    view = collector.catalog.view(repo)
                    return self._send(200, view | {"repos": repos, "repo": repo,
                                                    "branch": branch, "editable": bool(actor),
                                                    "edit_transport": secure,
                                                    "edit_address": collector.allowed_address(self.client_address[0])})
                if not actor:
                    return self._send(403, {"error": "Catalog edits require an allowed operator address and Forgejo write access to this repository"})
                length = self.headers.get_all("Content-Length", [])
                if (len(length) != 1 or not length[0].isdigit()
                        or not 0 < int(length[0]) <= 65536 or self.headers.get("Transfer-Encoding")):
                    raise ValueError("One bounded Content-Length is required")
                self.connection.settimeout(5)
                raw = self.rfile.read(int(length[0]))
                if len(raw) != int(length[0]):
                    raise ValueError("Incomplete catalog request")
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError("Expected a catalog operation")
                definitions = None
                if body.get("action") == "sync":
                    definitions = catalog.read_definitions(collector.forge, repo, branch,
                                                           collector.workflow_dirs(repo))
                view = collector.catalog.apply(repo, branch, body, actor, int(collector.clock()),
                                               definitions=definitions)
                return self._send(200, view | {"repos": repos, "repo": repo, "branch": branch, "editable": True})
            except catalog.Conflict as error:
                return self._send(409, {"error": str(error)})
            except (ValueError, RecursionError) as error:
                return self._send(400, {"error": str(error)})
            except catalog.ParserUnavailable as error:
                return self._send(503, {"error": str(error)})
            except ForgejoError:
                return self._send(502, {"error": "Could not read the repository's workflow revision from Forgejo"})
            except (OSError, sqlite3.Error):
                return self._send(503, {"error": "Catalog storage unavailable. Reload before retrying."})

        def do_POST(self):
            url = urllib.parse.urlsplit(self.path)
            operation = re.fullmatch(r"/api/artifact-storage/(verify|pause|resume)", url.path)
            if operation:
                return self._artifact_storage_post(url, operation[1])
            if url.path == "/api/catalog":
                return self._catalog(url, True)
            if url.path in ("/api/scheduler/request", "/api/scheduler/exchange"):
                return self._scheduler_post(url)
            if url.path in ('/api/owner/report','/api/owner/claim'):
                return self._owner_report(url)
            if url.path in ('/api/recovery/start','/api/supervisor/policy','/api/supervisor/reset','/api/capacity/plans') or re.fullmatch(r'/api/capacity/plans/[a-f0-9]{32}',url.path):return self._recovery_start(url)
            if url.path.startswith("/api/releases/"):
                return self._releases_post(url)
            if url.path.startswith("/api/lane/"):
                return self._lane_post(url)
            if url.path == "/api/notifier/report" or url.path == "/api/devices" or url.path.startswith("/api/devices/"):
                return self._devices_post(url)
            if url.path.startswith(("/api/claims", "/api/intents", "/api/access/", *controller_api.PREFIXES)):
                return self._coordination_post(url)
            reconciliation = re.fullmatch(r"/api/actions/([0-9a-f]{32})/reconcile", url.path)
            if url.path.startswith("/api/actions/") and not reconciliation:
                return self._send(400, {"error": "invalid action reconciliation route"})
            try:
                if reconciliation:
                    if url.query:
                        raise ValueError("reconciliation accepts no query")
                    length = int(self.headers.get("Content-Length") or 0)
                    if length < 0 or length > 32768 or self.headers.get("Transfer-Encoding"):
                        return self._send(413, {"error": "reconciliation body limit is 32 KiB"})
                body = self._body()
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"error": "invalid JSON"})
            if url.path in ("/api/agent", "/api/agent/access"):
                supplied = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
                if not collector.agent_token or not secrets.compare_digest(
                        supplied.encode("utf-8", "replace"), collector.agent_token.encode()):
                    return self._send(401, {"error": "agent token required"})
                try:
                    if url.path == "/api/agent/access":  # the host's access sync (docs/OPERATIONS.md): read-only
                        return self._send(200, access_api.agent_read(collector, body, int(collector.clock())))
                    return self._send(200, collector.accept_report(body))
                except ValueError as error:
                    return self._send(400, {"error": str(error)})
            if url.path == "/api/control" or reconciliation:
                if not self._operator_transport():
                    return self._send(403, {"error": OPERATOR_TRANSPORT})
                if not collector.allowed_address(self.client_address[0]):
                    return self._send(403, {"error": "controls are not accepted from this address"})
                token = (self.headers.get("Authorization") or "").removeprefix("token ").strip()
                if not token:
                    return self._send(401, {"error": "sign in with your Forgejo token"})
                try:
                    login, can_write = collector.operator(token)
                except ForgejoError:
                    return self._send(401, {"error": "the forge rejected that token"})
                if not can_write:
                    return self._send(403, {"error": f"{login} cannot operate the {collector.forge.org} fleet: "
                                                     f"it needs to own or administer {collector.forge.org}"
                                                     + (f" or push to {collector.home}" if collector.home else "")})
                if reconciliation:
                    try:
                        return self._send(200, collector.reconcile_action(reconciliation[1], login, body))
                    except APIError as error:
                        return self._send(error.status, error.body)
                    except ValueError:
                        return self._send(409, {"error": "reconciliation evidence exceeds its bound"})
                result = collector.control(login, token, body)
                return self._send(200 if result["ok"] else 409, result)
            if url.path == "/api/whoami":
                if not self._operator_transport():
                    return self._send(403, {"error": OPERATOR_TRANSPORT})
                token = (self.headers.get("Authorization") or "").removeprefix("token ").strip()
                try:
                    login, can_write = collector.operator(token)
                except ForgejoError:
                    return self._send(401, {"error": "the forge rejected that token"})
                return self._send(200, {"login": login, "can_write": can_write, "org": collector.forge.org,
                                        "address": self.client_address[0],
                                        "address_allowed": collector.allowed_address(self.client_address[0])})
            if url.path == "/api/signout":
                # Deliberately not held to _operator_transport: revoking must work from wherever the token was
                # last used. Signing out grants nothing (it only makes the collector forget the token), and a
                # token that did cross plain HTTP is the one most in need of being forgotten.
                token = (self.headers.get("Authorization") or "").removeprefix("token ").strip()
                if not token:
                    return self._send(401, {"error": "send the token to sign out: Authorization: token <your forge token>"})
                collector.sign_out(token)
                return self._send(200, {"signed_out": True})
            return self._send(404, {"error": "not found"})

    return Handler


def make_server(collector,listen,*,tls_config=None,key_group=None,handler=None):
    """``handler`` is the collector's own unless a fixture puts its switches in front of it.

    A listener given its own ``tls_config`` (``operator_https``) reads its certificate and key in place and
    serves a renewed pair without a restart (``transport.ReloadingServerContext``); ``/healthz`` says which
    certificate that is. Its key may be readable by ``key_group``, the one group root hands it to, and by
    no other. The collector's ``tls`` arrives as credentials, which do not change while it runs."""
    from .transport import OPERATOR_KEY_GROUP,ReloadingServerContext,server_context
    if tls_config is None:
        fixed=server_context(collector.config.get('tls'))
        current=None if fixed is None else lambda:fixed
    else:
        collector.operator_tls=reloading=ReloadingServerContext(tls_config,key_group=key_group or OPERATOR_KEY_GROUP)
        current=reloading.current
    class Server(http.server.ThreadingHTTPServer):
        daemon_threads=True
        # Agents, CLIs and the board connect in bursts; older Pythons' default of 5 dropped some of them.
        request_queue_size=128
        def process_request_thread(self,request,address):
            if current is None:return super().process_request_thread(request,address)
            try:
                request.settimeout(5)
                secure=current().wrap_socket(request,server_side=True)
            except (OSError,ValueError):
                self.shutdown_request(request);return
            super().process_request_thread(secure,address)
    host,port=listen.rsplit(':',1)
    return Server((host,int(port)),handler or make_handler(collector))


def run_forever(collector: Collector, listen: str) -> None:
    server=make_server(collector,listen)
    servers = [server]
    operator = collector.config.get("operator_https")
    if operator is not None:
        if (not isinstance(operator, dict) or not {"listen", "tls"} <= set(operator) <= {"listen", "tls", "key_group"}
                or not isinstance(operator["tls"], dict) or not isinstance(operator.get("key_group", ""), str)):
            raise ValueError("operator_https requires a listen address and TLS configuration (and takes key_group)")
        servers.append(make_server(collector, operator["listen"], tls_config=operator["tls"],
                                   key_group=operator.get("key_group")))
    for listener in servers:
        threading.Thread(target=listener.serve_forever, daemon=True).start()
    while True:
        started = time.time()
        try:
            collector.poll()
        except Exception:  # a poll bug must not take the console down
            traceback.print_exc()
        time.sleep(max(0.5, POLL_SECONDS - (time.time() - started)))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ci-fleet collector")
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    default = os.environ.get("CI_FLEET_CONFIG") or (
        f"{credentials}/collector.json" if credentials else "/etc/ci-fleet/collector.json")
    parser.add_argument("--config", default=default)
    args = parser.parse_args(argv)
    config = json.loads(Path(args.config).read_text())
    Path(config.get("db", "/var/lib/ci-fleet/ci-fleet.db")).parent.mkdir(parents=True, exist_ok=True)
    with (ThreadPoolExecutor(max_workers=2, thread_name_prefix="forge-pr-list") as pr_lists,
          ThreadPoolExecutor(max_workers=RUN_JOBS_WORKERS, thread_name_prefix="forge-run-jobs") as run_jobs,
          ThreadPoolExecutor(max_workers=1, thread_name_prefix="effort-link") as effort_executor):
        collector = Collector(config, pr_list_executor=pr_lists, effort_executor=effort_executor,
                              jobs_executor=run_jobs)
        run_forever(collector, config.get("listen", "127.0.0.1:8790"))
    return 0
