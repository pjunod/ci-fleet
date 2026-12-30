"""Placement of allowlisted Forgejo jobs on enrolled Firecracker owners."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_for
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import hashlib
import json
import re
import sqlite3
import sys
from urllib.parse import quote
from time import monotonic, time

from .firecracker_registry import MAX_WORKERS
from .firecracker_remote import OFFER_SECONDS, OwnerUnavailable
from .forgejo import REQUEST_DEADLINE, ForgejoError, same_repository_dispatch_ref, scheduled_ref
from .run_groups import RunGroups
from .scheduler_plane import CLASS_LABEL, EXPRESSION, NoProfile, Oversize
from .vm_canary import reconcile_canary, start_canary
from .vm_content import (
    STALE_SECONDS, VERSION, ContentCache, check_content, content_hash, decision_status, normalize_content,
)
from .vm_jobs import ApprovedJob, QueuedAttempt
from .vm_leases import (
    MAX_ACTIVE_LEASES, CapacityUnavailable, HostCapacity, LeaseStore, Resources, cache_affinity_hint,
    CACHE_POOLS, capacity_rank, validate_cache_affinity, validate_cache_pool,
)


MAX_QUEUE = 500
# One scan reads at most this many runs, for at most this long. The runs it
# leaves unread are deferred to the next tick (oldest first again), never an
# error that would stall every job of the policy.
MAX_RUN_LOOKUPS = 40
MAX_SCAN_SECONDS = 20
SCAN_CURSOR_SECONDS = 300  # how long a scan cursor may offer newer jobs before the scan starts oldest first again
MAX_ADMIT_SECONDS = 600
# One controller places at most this many policies. Each one costs a queue read
# per tick; Brix2's fleet runs 18 (ledger 19), ticking in a few seconds of 30.
MAX_POLICIES = 24

# A filled-in expression in a policy's job name: one matrix value, such as a
# shard number or a platform. No whitespace or parentheses, so a template
# cannot also take a sibling job ("shard docs (lint)"); a " (…)" suffix is
# taken only when it repeats the filled values (policy_name_matches).
FILLED_VALUE = r"[^\s()]{1,64}"


def policy_name_matches(template: str, name) -> bool:
    """Whether a queued job's name is a policy's job name.

    A name without expressions matches only itself. A name with them, such as
    `Rust units shard ${{ matrix.shard }}`, matches the name Forgejo queues
    with each expression filled by one matrix value. A matrix Forgejo expands
    only after its `needs` finish (one read from a job output) is queued with
    the values repeated as a suffix, `Rust units shard 3 (3)`; that suffix is
    accepted only when it is exactly the values the name was filled with, so a
    sibling variant (`Rust units shard 3 (amd64)`) still does not match.
    """
    if not isinstance(name, str) or not isinstance(template, str):
        return False
    if "${{" not in template:
        return name == template
    pattern = f"({FILLED_VALUE})".join(re.escape(part) for part in EXPRESSION.split(template))
    found = re.fullmatch(pattern + r"(?: \(([^()]+)\))?", name)
    if found is None:
        return False
    *values, suffix = found.groups()
    return suffix is None or suffix == ", ".join(values)


# A worker (owner slot) name, as firecracker_registry accepts it.
WORKER_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")


# The trigger events a class policy may accept from the repository's own refs.
CLASS_EVENTS = ("pull_request", "push", "schedule", "workflow_dispatch")
# A class's ``refs`` pattern: an exact branch or tag ref, or a prefix ending in ``*``.
REF_PATTERN = re.compile(r"refs/(heads|tags)/[!-)+-~]{0,240}\*?")


class _Unset:
    """A class policy must state its cache pool; a job policy without one takes "test"."""
    def __repr__(self):
        return "<unset>"


CACHE_POOL_UNSET = _Unset()


@dataclass(frozen=True)
class PlacementPolicy:
    """Reviewed placement for one workflow job, or for a label class.

    Either ``commit`` pins one exact commit, or ``content`` (with a
    ``content_version``) trusts any ``main`` run whose reviewed files have
    exactly the reviewed bytes. A content policy pass ``commit=None``.

    A class policy (``scope="class"``) trusts the repository's own refs the
    way a same-repository policy does, but for every job queued with exactly
    its one ``label``, from any workflow: it names no workflow, job or event,
    only the ``events`` it accepts and, optionally, the ``refs`` it accepts
    them on. Each attempt is sized from its own catalog entry. ``ref`` stays
    the catalog branch those entries are read from.
    """
    repo: str
    repo_id: int
    workflow: str = ""
    commit: str | None = None
    ref: str = ""
    event: str = ""
    job_name: str = ""
    label: str = ""
    content: tuple | dict | None = None
    content_version: str | None = None
    # Trust any run of this repository's own branches (never a fork), as the
    # persistent runners do, for jobs that test a pull request's own code.
    same_repository: bool = False
    # The workflow file whose catalog entry sizes the job; a reusable
    # workflow's jobs run under their caller's workflow.
    catalog_workflow: str | None = None
    # At most this many of this policy's attempts hold a lease at once, within
    # the fleet's own limit. ``None`` leaves only the fleet limit.
    max_leases: int | None = None
    # A background policy places only on hosts where no earlier policy's job
    # is waiting for capacity, so its work never takes room a CI job needs.
    background: bool = False
    # Run workloads that omit a job container directly inside the guest.
    host_mode: bool = False
    # Run this job's container with no cgroup limits (no --memory, --cpus or
    # --pids-limit), for a lane that must prove behaviour without memory.max.
    # The VM's own size still bounds it.
    uncapped_container: bool = False

    # A contended background policy may take one compatible host after this
    # much observed eligible queue time. Unset preserves strict foreground priority.
    fair_wait_seconds: int | None = None
    # The only workers (owner slot names) this policy may place on, among those
    # serving its image. ``None`` allows every worker serving the image. It
    # keeps a job off a slot that shares a production host (a voter), which
    # the image alone cannot express when that slot serves the same image.
    hosts: tuple | None = None
    # Foreground policies that give one ``order_group`` share the place of the
    # first of them in the policy order: among them the attempt queued first is
    # placed first, whichever policy it belongs to. Not to be confused with
    # ``group``, the leases ``max_leases`` counts.
    order_group: str | None = None
    # "job" places one reviewed workflow job; "class" places every job of the
    # repository queued with exactly ``label`` (see the class docstring).
    scope: str = "job"
    # A class's accepted trigger events (from CLASS_EVENTS).
    events: tuple | None = None
    # A class's accepted refs (REF_PATTERN). ``None`` accepts any branch of the
    # repository and no tag; a schedule always runs on the default branch.
    refs: tuple | None = None
    # The cache pool whose disks this policy's leases may mount (CACHE_POOLS),
    # or ``None`` for no cache disk. The owner attaches a lease only to a disk
    # of this pool. A job policy defaults to "test", the behaviour of every
    # policy before pools; a class must name its pool (or none) explicitly.
    cache_pool: str | None = CACHE_POOL_UNSET
    # ``False`` leases this policy's jobs no cache disk, whatever ``cache_pool``
    # is: for a job that never reads the disk and would only keep it from one
    # that does. It can take a disk away but never give one, so no ledger pins it.
    use_cache_disk: bool = True

    def __post_init__(self):
        if self.scope not in ("job", "class"):
            raise ValueError('scope is "job" or "class"')
        if self.cache_pool is CACHE_POOL_UNSET:
            if self.scope == "class":
                # A light class takes no disk and a heavy one the test pool;
                # a forgotten field must not silently pick for it.
                raise ValueError('a class policy names its cache_pool: "test", "docker" or null')
            object.__setattr__(self, "cache_pool", "test")
        validate_cache_pool(self.cache_pool)
        if type(self.use_cache_disk) is not bool:
            raise ValueError("use_cache_disk is true or false")
        if self.cache_pool == "docker" and not self.host_mode:
            # The Docker-class pool is written by jobs that are root in the
            # guest; a container-mode job must never mount it.
            raise ValueError("the docker cache pool is for host-mode policies")
        if self.scope == "class":
            self._check_class()
        elif self.events is not None or self.refs is not None:
            raise ValueError("events and refs belong to a class policy")
        if self.hosts is not None:
            if (not isinstance(self.hosts, (list, tuple)) or not 1 <= len(self.hosts) <= MAX_WORKERS
                    or any(not isinstance(name, str) or not WORKER_NAME.fullmatch(name) for name in self.hosts)
                    or len(set(self.hosts)) != len(self.hosts)):
                raise ValueError(f"hosts lists one to {MAX_WORKERS} distinct worker names")
            object.__setattr__(self, "hosts", tuple(self.hosts))
        if self.order_group is not None:
            if not isinstance(self.order_group, str) or not WORKER_NAME.fullmatch(self.order_group):
                raise ValueError("order_group is a name of 1 to 64 letters, digits, dots, dashes or underscores")
            if self.background:
                # Background work comes after every foreground policy and yields to it.
                raise ValueError("a background policy has no order_group")
        if self.fair_wait_seconds is not None and (
                not self.background or type(self.fair_wait_seconds) is not int or self.fair_wait_seconds < 1):
            raise ValueError("fair_wait_seconds requires a background policy and a positive integer")
        if self.max_leases is not None and (type(self.max_leases) is not int
                                            or not 1 <= self.max_leases <= MAX_ACTIVE_LEASES):
            raise ValueError(f"a policy lease limit must be an integer from 1 to {MAX_ACTIVE_LEASES}")
        if self.background is not False and self.background is not True:
            raise ValueError("background is a boolean")
        if isinstance(self.job_name, str) and "${{" in self.job_name:
            if not any(part.strip() for part in EXPRESSION.split(self.job_name)):
                # A name of expressions alone would take every job with the label.
                raise ValueError("a templated job name needs literal text")
            literals = EXPRESSION.split(self.job_name)
            if len(literals) > 3 or any(not part for part in literals[1:-1]):
                # Matching is a regex over a queued (PR-controlled) name: more
                # or adjacent expressions would let it backtrack for minutes.
                raise ValueError("a templated job name has at most two expressions, with text between them")
            if self.background:
                # Queue coverage is keyed by the exact queued name.
                raise ValueError("a background policy needs an exact job name")
        if type(self.host_mode) is not bool:
            raise ValueError("host_mode is a boolean")
        if type(self.uncapped_container) is not bool:
            raise ValueError("uncapped_container is a boolean")
        if self.uncapped_container and self.host_mode:
            raise ValueError("uncapped_container applies to a job container, not host mode")
        if self.scope == "class":
            # Host mode is allowed: the one-job VM, destroyed afterwards, is
            # the boundary for the repository's own code (FIRECRACKER_LABEL_CLASSES.md §5).
            return
        if self.host_mode and self.same_repository:
            raise ValueError("host mode needs pinned workflow content or an exact commit")
        if self.same_repository is not False and self.same_repository is not True:
            raise ValueError("same_repository is a boolean")
        if self.catalog_workflow is not None and not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}\.ya?ml",
                                                                 self.catalog_workflow):
            raise ValueError("invalid catalog workflow")
        if self.same_repository:
            if self.commit is not None or self.content is not None or self.content_version is not None:
                raise ValueError("a same-repository policy pins neither a commit nor a content set")
            if self.event not in ("pull_request", "push", "workflow_dispatch"):
                raise ValueError("a same-repository policy accepts pull_request, push or workflow_dispatch")
            ApprovedJob(self.repo, 1, 1, 1, self.workflow, "0" * 40, self.label)
            if type(self.repo_id) is not int or self.repo_id <= 0:
                raise ValueError("automatic placement requires a positive repository ID")
            if not re.fullmatch(r"refs/heads/[!-~]{1,240}", self.ref) or not self.job_name:
                raise ValueError("placement requires a reviewed ref (the catalog branch) and job name")
            return
        if self.content is None:
            if self.content_version is not None:
                raise ValueError("a content version needs a content set")
            ApprovedJob(self.repo, 1, 1, 1, self.workflow, self.commit, self.label)
        else:
            if self.commit is not None:
                raise ValueError("a placement policy pins either a commit or a content set, not both")
            if self.event != "workflow_dispatch":
                raise ValueError("content policies accept only workflow_dispatch attempts")
            if not isinstance(self.content_version, str) or not VERSION.fullmatch(self.content_version):
                raise ValueError("a content policy needs a reviewed content version")
            content = (self.content if isinstance(self.content, tuple)
                       else normalize_content(self.content, self.workflow))
            object.__setattr__(self, "content", normalize_content(dict(content), self.workflow))
            ApprovedJob(self.repo, 1, 1, 1, self.workflow, "0" * 40, self.label)
        if type(self.repo_id) is not int or self.repo_id <= 0:
            raise ValueError("automatic placement requires a positive repository ID")
        if (self.event not in ("push", "workflow_dispatch")
                or not re.fullmatch(r"refs/heads/[!-~]{1,240}", self.ref) or not self.job_name):
            raise ValueError("placement requires a reviewed event, ref and job name")

    def _check_class(self):
        if self.same_repository is not True:
            raise ValueError("a class policy trusts the repository's own refs: same_repository must be true")
        if (self.workflow or self.job_name or self.event or self.commit is not None
                or self.content is not None or self.content_version is not None or self.catalog_workflow is not None):
            raise ValueError("a class policy names no workflow, job, event, commit or content")
        if self.background is not False or self.fair_wait_seconds is not None:
            # Background coverage and fairness are keyed by one exact job.
            raise ValueError("a class policy is never a background policy")
        if (not isinstance(self.events, (list, tuple)) or not self.events
                or any(event not in CLASS_EVENTS for event in self.events)
                or len(set(self.events)) != len(self.events)):
            raise ValueError(f"a class policy accepts one or more distinct events of {', '.join(CLASS_EVENTS)}")
        object.__setattr__(self, "events", tuple(sorted(self.events)))
        if self.refs is not None:
            if (not isinstance(self.refs, (list, tuple)) or not 1 <= len(self.refs) <= 16
                    or any(not isinstance(ref, str) or not REF_PATTERN.fullmatch(ref) for ref in self.refs)
                    or len(set(self.refs)) != len(self.refs)):
                raise ValueError("a class's refs list one to 16 distinct refs/heads/ or refs/tags/ "
                                 "refs, each exact or a prefix ending in *")
            object.__setattr__(self, "refs", tuple(self.refs))
        if not isinstance(self.label, str) or not CLASS_LABEL.fullmatch(self.label):
            raise ValueError("a class policy needs its one runner label")
        if type(self.repo_id) is not int or self.repo_id <= 0:
            raise ValueError("automatic placement requires a positive repository ID")
        ApprovedJob(self.repo, 1, 1, 1, "class", "0" * 40, self.label)
        if not isinstance(self.ref, str) or not re.fullmatch(r"refs/heads/[!-~]{1,240}", self.ref):
            raise ValueError("a class policy needs the catalog branch its jobs are sized from (ref)")

    @property
    def lease_pool(self) -> str | None:
        """The cache pool this policy's leases ask for, ``None`` for no disk."""
        return self.cache_pool if self.use_cache_disk else None

    @property
    def is_class(self) -> bool:
        return self.scope == "class"

    def accepts_ref(self, ref) -> bool:
        """Whether a class accepts code from this ref (a branch, or a tag its ``refs`` name)."""
        if not isinstance(ref, str) or not re.fullmatch(r"refs/(heads|tags)/[!-~]{1,240}", ref):
            return False
        if self.refs is None:
            return ref.startswith("refs/heads/")
        return any(ref.startswith(pattern[:-1]) if pattern.endswith("*") else ref == pattern
                   for pattern in self.refs)

    @property
    def group(self) -> tuple:
        """The leases this policy's own limit counts: its repository, workflow and label.

        A class has no workflow: its group is its repository and label, so its
        limit counts its leases whichever workflow each one came from.
        """
        return (self.repo, self.label) if self.is_class else (self.repo, self.workflow, self.label)

    @property
    def allows_queue_coverage(self) -> bool:
        """The collector can reproduce this policy's dispatch provenance."""
        return self.background and self.same_repository and self.event == "workflow_dispatch"

    @property
    def group_limit(self):
        return (self.group, self.max_leases) if self.max_leases is not None else None

    @property
    def trust(self) -> dict | None:
        """The reviewed content map, as reported to the collector and bound to leases."""
        if self.content is None:
            return None
        return {"version": self.content_version, "hash": content_hash(self.content),
                "content": dict(self.content)}


# How long one tick may reuse a Forgejo read while it plans. Reads repeat because
# several policies share a label and every launch resumes the scan.
TICK_READ_SECONDS = 20
# How long one tick may reuse a run's record. What makes its jobs eligible is fixed when the run
# is created, except its approval and its branch: a record that waits for approval, or whose ref
# is deleted, is never kept this long. Longer than a tick takes while Forgejo is saturated, which
# is when reading every record again costs the most.
RUN_READ_SECONDS = 120
QUEUE_PATH = re.compile(r"/repos/[^/]+/[^/]+/actions/runners/jobs")
RUN_PATH = re.compile(r"/repos/[^/]+/[^/]+/actions/runs/[1-9][0-9]*")
# An offer this close to its end is asked for again, not reused.
OFFER_MARGIN_SECONDS = 2


class TickReads:
    """The forge client one tick plans with: a successful ``get`` is reused briefly.

    Only previews use it. An executor reads the job, its run and its branch
    again with its own client before it reserves, so a stale answer here can
    cost a launch that is refused, never a wrong admission.

    One queue listing answers every label. Forgejo loads and converts the whole
    queue whatever ``labels`` asks for, and only then filters it, so a query
    per policy label costs it that many full listings.
    """

    def __init__(self, forge):
        self._forge, self._reads, self._runs = forge, {}, {}

    def __getattr__(self, name):
        return getattr(self._forge, name)

    def get(self, path, **params):
        if set(params) == {"labels"} and "," not in params["labels"] and QUEUE_PATH.fullmatch(path):
            queue = self.get(path)
            return [row for row in queue if _runs_on(row, params["labels"])] if isinstance(queue, list) else queue
        if not params and RUN_PATH.fullmatch(path):
            return self.run_record(path)
        return self._read(path, **params)

    def run_record(self, path, *, fresh=False):
        """A run's record. ``fresh`` reuses only one whose eligibility cannot change (``RUN_READ_SECONDS``)."""
        known = self._runs.get(path)
        if known is not None and monotonic() - known[0] < RUN_READ_SECONDS:
            return known[1]
        started = monotonic()
        run = self._forge.get(path) if fresh else self._read(path)
        if isinstance(run, dict) and run.get("need_approval") is False and run.get("is_ref_deleted") is False:
            self._runs[path] = started, run
        return run

    def sharing_runs(self):
        """A client that reads everything anew except the run records this tick already has.

        For the scans that report on the queue as it is now: the queue listing,
        branches and contents they decide from are never reused.
        """
        return _RunSharing(self)

    def _read(self, path, **params):
        key = path, tuple(sorted(params.items()))
        known = self._reads.get(key)
        if known is not None and monotonic() - known[0] < TICK_READ_SECONDS:
            return known[1]
        started = monotonic()
        answer = self._forge.get(path, **params)
        self._reads[key] = started, answer
        return answer


def _runs_on(row, label: str) -> bool:
    """Whether Forgejo's ``labels=label`` filter would list this queue row. A malformed row stays for the reader to refuse."""
    if not isinstance(row, dict):
        return True
    labels = row.get("runs_on")
    return isinstance(labels, list) and bool(labels) and all(item == label for item in labels)


class _RunSharing:
    """``TickReads.sharing_runs``."""

    def __init__(self, reads: TickReads):
        self._reads = reads

    def __getattr__(self, name):
        return getattr(self._reads, name)

    def get(self, path, **params):
        if not params and RUN_PATH.fullmatch(path):
            return self._reads.run_record(path, fresh=True)
        return self._reads._forge.get(path, **params)


class TickPlan:
    """The attempts one Scheduler tick launched executors for, so it can place several.

    An executor reserves its attempt on its own, a moment after its launch.
    Until it does, the tick counts each planned attempt against the lease
    limits and its host's offer as ``reserve`` would, and never plans it
    again. Once the attempt holds a lease, the ledger counts it instead.
    The executor still reserves under the ledger's own lock, so this only
    keeps a tick from launching executors that admission would refuse.
    """

    def __init__(self):
        self.entries = []
        self.passed = set()  # (job_id, attempt) whose room is planned: the next job of its policy has its turn
        self.held = set()  # policies with a job that no room is planned for, which holds back those behind it
        self.queued = {}  # scan scope -> every (job_id, attempt) its label's queue held at its last scan
        self.partial = False  # whether a scan left jobs unread, which may still wait for the room planned for them
        self.offers = {}  # host -> (offer, the leases held there before it was asked for)
        self.silent = {}  # host -> until when an owner that did not answer is not asked again

    def note_offer(self, owner, capacity, held=frozenset()):
        """Keep one worker's offer for this tick's later policies, while it is valid.

        ``held`` is the leases the ledger had there before the owner was asked.
        A busy owner's empty answer and an offer without its lease inventory
        are not kept. A worker that did not answer is left out for as long as
        an offer would last, so it cannot hold up every policy in turn.
        """
        self.offers.pop(owner.host, None)
        if capacity is None:
            self.silent[owner.host] = int(time()) + OFFER_SECONDS
        elif capacity.accounted is not None and getattr(owner, "fresh_offer", False) is True:
            self.offers[capacity.host] = capacity, frozenset(held)

    def observe(self, hosts: dict, store: LeaseStore) -> list:
        """Each worker's offer, asking only those without a reusable one.

        Reuse cannot overbook: ``headroom`` charges every lease reserved since
        the offer, planned attempts are charged on top, and each executor takes
        a new offer before it reserves. An offer is asked for again once a
        lease it charged is released, since only the owner can credit that room.
        """
        fresh = {}
        for _ in range(2):  # again for an offer that ran out while a slow owner was asked
            held, now = store.active_by_host(), int(time())
            ask = {name: owner for name, owner in hosts.items()
                   if name not in fresh and now >= self.silent.get(name, 0) and not (
                       name in self.offers and now + OFFER_MARGIN_SECONDS < self.offers[name][0].valid_until
                       and self.offers[name][1] <= held.get(name, set()))}
            if not ask:
                break
            with ThreadPoolExecutor(max_workers=len(ask)) as workers:
                answers = dict(zip(ask, workers.map(_observe_owner, ask.values())))
            for name, capacity in answers.items():
                self.note_offer(ask[name], capacity, held.get(name, set()))
            fresh |= answers
        return [fresh[name] if name in fresh else self.offers[name][0] if name in self.offers else None
                for name in hosts]

    def add(self, job: dict, host: str, size: Resources, group: tuple):
        self.entries.append(({key: job[key] for key in ("run_id", "job_id", "attempt")}, host, size, tuple(group)))

    def has(self, job: dict) -> bool:
        return any(all(entry[key] == job.get(key) for key in entry) for entry, *_ in self.entries)

    @property
    def attempts(self) -> set:
        """``(job_id, attempt)`` of every planned attempt, which placement skips."""
        return {(entry["job_id"], entry["attempt"]) for entry, *_ in self.entries}

    def pending(self, store: LeaseStore) -> list:
        """Planned attempts that hold no lease yet: ``(host, size, group)``."""
        return [(host, size, group) for entry, host, size, group in self.entries
                if not store.attempt_active(entry["run_id"], entry["job_id"], entry["attempt"])]


class _UnverifiedAttempt(RuntimeError):
    """The candidate's own response could not establish its eligibility."""


def _tag_peels_to(forge, policy, ref: str, tag_object, commit: str, *, strict=False) -> bool:
    """Whether the repository's tag at ``ref`` is still the tag object ``tag_object`` and peels to ``commit``."""
    if not isinstance(tag_object, str) or not re.fullmatch(r"[0-9a-f]{40}", tag_object):
        return False
    name = ref.removeprefix("refs/tags/")
    try:
        found = forge.get(forge.repo_path(f"/tags/{quote(name, safe='')}", policy.repo))
    except ForgejoError:
        if strict:
            raise _UnverifiedAttempt("could not read the pushed tag") from None
        return False
    peeled = found.get("commit") if isinstance(found, dict) else None
    return (isinstance(found, dict) and found.get("name") == name and found.get("id") == tag_object
            and isinstance(peeled, dict) and peeled.get("sha") == commit)


def _same_repository_run(forge, policy, event: dict, commit: str, branches: dict, *, strict=False,
                         kind=None, default_branch=None) -> bool:
    """Whether this run is code from one of the repository's own branches.

    A pull request's head must be this repository, at a branch that exists in
    it (an AGit-style request has no such branch). A push must be to a branch
    at the run's own commit, and a dispatch must be at a branch.

    ``kind`` is the run's trigger event (a class accepts several; a job policy
    has its one ``event``). A class also accepts a tag its ``refs`` name, for
    a push or a dispatch, and a schedule on the repository's default branch
    (``default_branch``, from the repository itself), always within its ``refs``.
    A schedule's ``event`` carries the ref its record shows (``_eligible_job``).
    """
    kind = kind or policy.event
    if kind == "pull_request":
        request = event.get("pull_request")
        head = request.get("head") if isinstance(request, dict) else None
        repo = head.get("repo") if isinstance(head, dict) else None
        name = head.get("ref") if isinstance(head, dict) else None
        if isinstance(repo, dict) and ((type(repo.get("id")) is int and repo["id"] != policy.repo_id)
                                       or repo.get("fork") is True):
            return False
        if strict and (not isinstance(repo, dict) or type(repo.get("id")) is not int
                       or type(repo.get("fork")) is not bool or not isinstance(name, str) or not name):
            raise _UnverifiedAttempt("incomplete pull request head")
        if (not isinstance(repo, dict) or type(repo.get("id")) is not int or repo["id"] != policy.repo_id
                or repo.get("fork") is not False or not isinstance(name, str)
                or not re.fullmatch(r"[!-~]{1,240}", name) or name.startswith("refs/")):
            return False
        if policy.is_class and not policy.accepts_ref("refs/heads/" + name):
            return False
        if name not in branches:
            try:
                found = forge.get(forge.repo_path(f"/branches/{quote(name, safe='')}", policy.repo))
            except ForgejoError as error:
                # Forgejo's GetBranch 404 carries the Git error for that exact
                # name. An access-masked or truncated 404 cannot prove absence.
                try:
                    detail = json.loads(error.body) if error.status == 404 else None
                except ValueError:
                    detail = None
                missing = isinstance(detail, dict) and detail.get("errors") == [f"branch does not exist [name: {name}]"]
                branches[name] = False if missing else None
                if strict and not missing:
                    raise _UnverifiedAttempt("could not verify fairness branch") from None
                return False
            except Exception:  # noqa: BLE001 - an unknown branch is simply not trusted
                found = None
            branches[name] = True if isinstance(found, dict) and found.get("name") == name else None
        if strict and branches[name] is None:
            raise _UnverifiedAttempt("could not verify fairness branch")
        return branches[name] is True
    if not policy.is_class:
        return same_repository_dispatch_ref(event) and (kind != "push" or event.get("after") == commit)
    ref = event.get("ref")
    if not policy.accepts_ref(ref):
        return False
    if kind == "push":
        if event.get("after") == commit:
            return True
        # An annotated tag's push carries the tag object; its run, the commit it peels to.
        return ref.startswith("refs/tags/") and _tag_peels_to(forge, policy, ref, event.get("after"), commit,
                                                              strict=strict)
    if kind == "schedule":
        # Forgejo runs a schedule from the default branch's registered workflows.
        return (isinstance(default_branch, str) and bool(default_branch)
                and ref == "refs/heads/" + default_branch)
    return kind == "workflow_dispatch"


def select_attempt(forge, store: LeaseStore, policy: PlacementPolicy, *, exact=None, excluded=None,
                   rejections: list | None = None, stale_seconds: int = STALE_SECONDS,
                   skip=None, scan: dict | None = None, places: dict | None = None) -> QueuedAttempt | None:
    """The oldest eligible attempt, or ``None``.

    Under a content policy an attempt whose reviewed files differ at its own
    commit is skipped and appended to ``rejections`` with the paths that
    differ, so the caller can report it instead of silently waiting.
    """
    return next(eligible_attempts(forge, store, policy, exact=exact, excluded=excluded,
                                  rejections=rejections, stale_seconds=stale_seconds, skip=skip, scan=scan,
                                  places=places), None)


def _scan_scope(policy) -> str:
    """The key of one policy's scan cursor."""
    return hashlib.sha256(json.dumps([policy.repo, policy.scope, policy.workflow, policy.job_name, policy.label,
                                      policy.event, list(policy.events or ())]).encode()).hexdigest()[:32]


def queue_order(jobs: list, places: dict, passed=()) -> list:
    """``jobs`` (``id`` and ``run_id`` each) in the order they are placed: by job ID, which grows with time.

    ``places`` (``{run_id: place_run}``) names runs that replaced an earlier run
    of the same pull request. Such a run's jobs go before the jobs of every run
    created after ``place_run``, and among themselves by place. The other jobs
    keep their order by job ID, which is not always the order of their runs:
    Forgejo adds some jobs to a run after it created younger runs.

    An attempt in ``passed`` (``(id, attempt)``) goes by its job ID, whatever its run's place.
    """
    placed, rest = [], []
    for job in sorted(jobs, key=lambda job: job["id"]):
        by_id = (places.get(job["run_id"], job["run_id"]) == job["run_id"]
                 or bool(passed) and (job["id"], job["attempt"]) in passed)
        (rest if by_id else placed).append(job)
    placed.sort(key=lambda job: places[job["run_id"]])
    ordered = []
    for job in rest:
        while placed and (places[placed[0]["run_id"]], placed[0]["id"]) < (job["run_id"], job["id"]):
            ordered.append(placed.pop(0))
        ordered.append(job)
    return ordered + placed


def eligible_attempts(forge, store: LeaseStore, policy: PlacementPolicy, *, exact=None, excluded=None,
                      rejections: list | None = None, stale_seconds: int = STALE_SECONDS, require_complete=False, inventory=None,
                      skip=None, scan: dict | None = None, places: dict | None = None,
                      refusals: dict | None = None):
    """Yield trusted waiting attempts in the same order used for admission.

    ``skip`` holds ``(job_id, attempt)`` pairs this tick already planned.
    ``scan`` (a dict, for an admission scan) resumes where the last deferred
    scan stopped, and gets ``deferred`` set when this one stops at its budget.
    ``places`` only changes the order (``queue_order``); a background policy and
    a complete scan ignore it.

    An attempt whose run still waits in its concurrency group is not yielded
    (``run_groups``), except by a complete scan without an ``inventory``.

    ``refusals`` gets ``{(job_id, attempt): (queue row, reason)}`` of the
    ineligible ones it read (``report_refusals``).
    """
    require_complete = require_complete or inventory is not None
    repository = forge.get(forge.repo_path("", policy.repo))
    if (not isinstance(repository, dict) or type(repository.get("id")) is not int
            or repository["id"] != policy.repo_id or repository.get("full_name") != policy.repo):
        raise RuntimeError("Forgejo placement repository differs from policy")
    queue = forge.get(forge.repo_path("/actions/runners/jobs", policy.repo), labels=policy.label)
    if queue is None and not require_complete:
        return None
    if (not isinstance(queue, list) or len(queue) > MAX_QUEUE
            or any(not isinstance(job, dict) for job in queue)):
        raise RuntimeError("placement queue is invalid or exceeded its bounded scan")
    if scan is not None:
        scan["queued"] = set()  # every attempt this label's queue lists, read or not

    runs = {}
    branches = {}
    content_verdicts = {}
    # A complete queue report still lists a job that waits in its run's
    # concurrency group; no VM, and no fairness turn, is spent on one.
    groups = RunGroups(forge, store, policy.repo) if inventory is not None or not require_complete else None
    deadline = REQUEST_DEADLINE.get() if inventory is not None else None
    candidates = []
    identities = set()
    for job in queue:
        labels = job.get("runs_on")
        if require_complete and (not isinstance(labels, list)
                                 or any(not isinstance(label, str) for label in labels)
                                 or not isinstance(job.get("name"), str)
                                 or job.get("status") not in ("waiting", "running")):
            raise RuntimeError("incomplete placement queue row")
        # A policy's job name may keep the workflow's expressions, such as
        # `Rust units shard ${{ matrix.shard }}`: one policy then serves every
        # matrix variant Forgejo queues under it (policy_name_matches).
        # A class takes every job queued with exactly its label, whatever its
        # name; it needs the name only to find the job's catalog entry.
        if (labels != [policy.label] or job.get("status") != "waiting"
                or not (policy_name_matches(policy.job_name, job.get("name")) if not policy.is_class
                        else isinstance(job.get("name"), str) and 1 <= len(job["name"]) <= 256)):
            continue
        if (type(job.get("repo_id")) is not int or job["repo_id"] != policy.repo_id
                or type(job.get("task_id")) is not int or job["task_id"] != 0
                or any(type(job.get(key)) is not int or job[key] <= 0
                       for key in ("id", "run_id", "attempt"))
                or not isinstance(job.get("handle"), str)
                or not re.fullmatch(r"[!-~]{1,256}", job["handle"])):
            raise RuntimeError("a matching queued job has invalid placement identity")
        fields = {key: job[value] for key, value in (
            ("job_id", "id"), ("run_id", "run_id"), ("attempt", "attempt"), ("repo_id", "repo_id")
        )}
        if scan is not None:
            scan["queued"].add((job["id"], job["attempt"]))
        if exact is not None and any(exact[key] != value for key, value in fields.items()):
            continue
        if excluded is not None and all(excluded[key] == value for key, value in fields.items()):
            continue
        if skip and (job["id"], job["attempt"]) in skip:
            continue
        identity = job["id"], job["attempt"]
        if identity in identities:
            raise RuntimeError("queue contains a duplicate placement attempt")
        identities.add(identity)
        candidates.append(job)

    if inventory is not None:
        # Only publish negative authority after validating the entire raw queue.
        inventory["waiting"] = {(job["id"], job["attempt"]): sha256(job["handle"].encode()).hexdigest()
                                for job in candidates}

    default_branch = repository.get("default_branch")
    scan_ends = None
    if places is None or require_complete or policy.background:
        places = {}
    # An admission scan (``scan`` given, never a complete one) resumes after the
    # job where its last deferred scan stopped and wraps to the older jobs, so
    # runs already settled (ineligible, or a class's catalog misses) cannot use
    # the budget every tick and starve the jobs behind them.
    scope = _scan_scope(policy) if scan is not None and not require_complete else None
    after = store.scan_cursor(scope) if scope is not None else None
    if type(after) is not int:
        after = None
    # The caller stops at the job it is offered, so a scan from the cursor wraps
    # only when no newer job is eligible. A cursor that has offered jobs for this
    # long, moving or not, gives the older ones, eligible since, their turn.
    offers_since = store.scan_offers_since(scope) if after is not None else None
    if offers_since is not None and int(time()) - offers_since >= SCAN_CURSOR_SECONDS:
        store.record_scan_cursor(scope, None)
        after = offers_since = None
    if after is not None:
        scan["resumed"] = True  # until it wraps, the older jobs are unread
    newer = [job for job in candidates if after is None or job["id"] > after]
    older = [job for job in candidates if after is not None and job["id"] <= after]
    # Attempts read for their place and passed over since the cursor last wrapped.
    # They go by job ID until it wraps again, so reading them costs the scans behind
    # it once, not every tick. This only orders: the cursor still reaches them.
    passed = store.scan_passed(scope) if places and after is not None else set()

    def defer(unread):
        # The rest wait for the next tick, whose scan starts with the oldest of them.
        if scan is not None:
            scan["deferred"] = True
            if scope is not None:
                store.record_scan_cursor(scope, min(unread)[0] - 1, passed & identities)

    first = None
    for side in (newer, older):
        if not side:
            continue
        if after is not None and side is older:
            # This scan has wrapped: the next one starts oldest first again.
            store.record_scan_cursor(scope, None)
            after, passed = None, set()
            scan.pop("resumed", None)
        # The cursor goes by job ID alone, so a run's place never moves its jobs
        # past it. The scan always reads the lowest job ID it starts from, even
        # over budget: runs with a place, read before it, could otherwise use
        # the whole budget every tick and hold the cursor where it is.
        unread = {(job["id"], job["attempt"]) for job in side}
        first = min(unread) if first is None else first
        for job in queue_order(side, places, passed):
            identity = job["id"], job["attempt"]
            now = monotonic()
            scan_ends = now + MAX_SCAN_SECONDS if scan_ends is None else scan_ends
            if deadline is not None and now >= deadline:
                raise TimeoutError("fairness candidate scan deadline reached")
            spent = False
            skipped = store.seen_attempt(policy.repo, job["id"], job["attempt"], allow_deferral=True)
            if groups is not None:
                due = groups.due(*identity)
                spent = skipped and due and store.untaken_spent(policy.repo, *identity)
                skipped = not due or (skipped and not spent)
            if skipped:
                unread.discard(identity)
                if inventory is not None:
                    inventory["waiting"].pop(identity)
                continue
            run_id = job["run_id"]
            if run_id not in runs:
                if len(runs) >= MAX_RUN_LOOKUPS or now >= scan_ends:
                    # A scan that must be complete cannot claim the unread runs: a
                    # fairness inventory keeps them as unknown, a coverage scan fails.
                    if inventory is not None:
                        inventory["uncertain"] = True
                        return
                    if require_complete:
                        raise RuntimeError("placement reached its bounded workflow lookup limit")
                    if first not in unread:
                        defer(unread)
                        return
                    if identity != first:
                        continue
                try:
                    runs[run_id] = forge.get(forge.repo_path(f"/actions/runs/{run_id}", policy.repo))
                except ForgejoError:
                    if inventory is None:
                        raise
                    runs[run_id] = None  # cache the failed read within this scan's lookup budget
            unread.discard(identity)
            refused = []
            try:
                attempt = _eligible_job(forge, store, policy, job, runs[run_id], branches, content_verdicts, rejections,
                                        stale_seconds, require_complete, default_branch, refused)
            except _UnverifiedAttempt:
                if inventory is None:
                    raise
                inventory["uncertain"] = True
                continue
            if refusals is not None:
                refusals.pop(identity, None)  # an earlier scan's, when this one accepts it
                if refused:
                    refusals[identity] = job, refused[0]
            if (attempt is not None and groups is not None
                    and not groups.admits(runs[run_id], *identity, spent=spent)):
                attempt = None  # Forgejo would not give a VM this job yet
            if attempt is not None:
                if after is not None and offers_since is None:
                    offers_since = int(time())
                    store.note_scan_offer(scope, offers_since)
                yield attempt
            elif inventory is not None:
                # This candidate was conclusively rejected even if another one is unread.
                inventory["waiting"].pop(identity)
            if job["run_id"] in places:
                passed.add(identity)
        if unread:
            defer(unread)
            return
    if after is not None:
        # The whole queue was read: the next scan is oldest first again.
        store.record_scan_cursor(scope, None)
        scan.pop("resumed", None)


def _eligible_job(forge, store, policy, job, run, branches, content_verdicts, rejections, stale_seconds,
                  require_complete, default_branch=None, refused: list | None = None):
    """The job's attempt, or ``None`` with the reason appended to ``refused``.

    Content that differs is not given there: ``rejections`` reports it.
    """
    def refuse(reason):
        if refused is not None:
            refused.append(reason)

    run_id = job["run_id"]
    # A class accepts any of its events from any workflow of the repository;
    # a job policy accepts its one event of its one workflow.
    kind = run.get("trigger_event") if isinstance(run, dict) else None
    if policy.is_class:
        event_ok = kind in policy.events
        workflow = run.get("workflow_id") if isinstance(run, dict) else None
        workflow_ok = isinstance(workflow, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}\.ya?ml", workflow)
    else:
        event_ok = kind == policy.event
        workflow = policy.workflow
        workflow_ok = isinstance(run, dict) and run.get("workflow_id") == policy.workflow
    if require_complete and (not isinstance(run, dict) or type(run.get("id")) is not int
                             or run["id"] != run_id):
        raise _UnverifiedAttempt("placement could not read an exact queued run")
    if require_complete and (not isinstance(run.get("repository"), dict)
                             or not isinstance(run["repository"].get("full_name"), str)
                             or type(run["repository"].get("id")) is not int
                             or run["repository"]["id"] != policy.repo_id
                             or run["repository"]["full_name"] != policy.repo
                             or not isinstance(run.get("commit_sha"), str)
                             or not re.fullmatch(r"[0-9a-f]{40}", run["commit_sha"])
                             or any(type(run.get(flag)) is not bool for flag in
                                    ("need_approval", "is_fork_pull_request", "is_ref_deleted"))
                             or any(not isinstance(run.get(key), str) for key in
                                    ("trigger_event", "workflow_id"))):
        raise _UnverifiedAttempt("incomplete placement run provenance")
    if (not isinstance(run, dict) or type(run.get("id")) is not int or run["id"] != run_id
            or not isinstance(run.get("commit_sha"), str) or not re.fullmatch(r"[0-9a-f]{40}", run["commit_sha"])):
        return refuse("its run's record is incomplete")
    if policy.content is None and not policy.same_repository and run["commit_sha"] != policy.commit:
        return refuse(f"its commit {run['commit_sha'][:12]} is not the reviewed one")
    if not event_ok:
        return refuse(f"its run's event {str(kind)[:64]!r} is not accepted")
    if not workflow_ok:
        return refuse(f"its workflow {str(run.get('workflow_id'))[:128]!r} is not accepted")
    if run.get("need_approval") is not False:
        return refuse("its run waits for approval")
    if run.get("is_fork_pull_request") is not False:
        return refuse("its run is a fork's pull request")
    if run.get("is_ref_deleted") is not False:
        return refuse("its run's ref is deleted")
    repository = run.get("repository")
    if (not isinstance(repository, dict) or repository.get("full_name") != policy.repo
            or type(repository.get("id")) is not int or repository["id"] != policy.repo_id):
        return refuse("its run belongs to another repository")
    event = run.get("event_payload")
    if isinstance(event, str):
        try:
            event = json.loads(event)
        except ValueError:
            event = None
    if not isinstance(event, dict):
        if require_complete:
            raise _UnverifiedAttempt("incomplete placement run event")
        return refuse("its run's event payload is not readable")
    if kind == "schedule":
        # No payload names a schedule's ref; the run's record does. A payload that did would have to agree.
        ref = scheduled_ref(run)
        if ref is None and require_complete:
            raise _UnverifiedAttempt("incomplete placement schedule")
        if ref is None or event.get("ref", ref) != ref:
            return refuse("its run's record does not show the schedule and branch it came from")
        if run.get("event") != "push":
            # Forgejo registers schedules from the pushed commit, except after a change of the default
            # branch, of the Actions setting or a push by a workflow's own token. It then looks the
            # branch up by its bare name, which a tag of that name would win.
            return refuse("its schedule was not registered from a person's push, so its commit is not proven to be "
                          "the default branch's; cancel the run, and the next push registers the schedule again")
        event = event | {"ref": ref}
    if require_complete and kind != "pull_request":
        if not isinstance(event.get("ref"), str) or not event["ref"]:
            raise _UnverifiedAttempt("missing event ref")
        if kind == "push" and (not isinstance(event.get("after"), str)
                               or not re.fullmatch(r"[0-9a-f]{40}", event["after"])):
            raise _UnverifiedAttempt("missing push commit")
    if policy.same_repository:
        # Any branch of this repository: forks, unapproved and deleted-ref
        # runs were already refused above. A push must be at the run's own
        # commit (_same_repository_run), there being no pinned one.
        if not _same_repository_run(forge, policy, event, run["commit_sha"], branches, strict=require_complete,
                                    kind=kind, default_branch=default_branch):
            return refuse(_untrusted_ref(kind, event))
    else:
        if event.get("ref") != policy.ref:
            return refuse(f"its ref {str(event.get('ref'))[:128]!r} is not the reviewed one")
        if policy.event == "workflow_dispatch" and event.get("inputs") not in (None, {}):
            return refuse("its dispatch has inputs")
        if policy.event == "push" and event.get("after") != policy.commit:
            return refuse("its push is not at the reviewed commit")
    commit = run["commit_sha"]
    if policy.content is not None:
        now = int(time())
        # The policy fixes the repository and content map for this scan. Keep
        # even an unavailable verdict until the next scan, without persisting it.
        if commit not in content_verdicts:
            content_verdicts[commit] = check_content(forge, policy.repo, commit, policy.content,
                                                     ContentCache(store.path), now=now)
        verdict = content_verdicts[commit]
        if require_complete and verdict.unavailable:
            raise _UnverifiedAttempt("could not verify placement content")
        if not verdict.trusted:
            if rejections is not None:
                rejections.append({
                    "status": decision_status(verdict, now, stale_seconds),
                    "job": asdict(ApprovedJob(policy.repo, run_id, job["id"], job["attempt"],
                                              policy.workflow, commit, policy.label)),
                    "paths": list(verdict.paths)})
            return None
    # A class's lease records the run's own workflow, so the ledger and the
    # receipt say which job ran; the class's group still counts it.
    approved = ApprovedJob(policy.repo, run_id, job["id"], job["attempt"], workflow,
                           commit, policy.label)
    return QueuedAttempt(approved, job["handle"], policy.repo_id, job_name=job["name"])


def _untrusted_ref(kind, event: dict) -> str:
    """Why ``_same_repository_run`` refused a run, naming the ref it looked at."""
    if kind == "pull_request":
        request = event.get("pull_request")
        head = request.get("head") if isinstance(request, dict) else None
        name = head.get("ref") if isinstance(head, dict) else None
        return f"its pull request's head {str(name)[:128]!r} is not a readable, accepted branch of this repository"
    ref = f"its ref {str(event.get('ref'))[:128]!r}"
    if kind == "schedule":
        return f"{ref} is not the default branch, or not accepted"
    return f"{ref} is not accepted" + (", or not at the run's commit" if kind == "push" else "")


def report_refusals(store: LeaseStore, policies: list, refusals: dict) -> None:
    """Log each waiting job that every policy it could belong to refused, once per job and reason.

    ``refusals`` is one tick's ``{policy index: eligible_attempts' refusals}``. A job whose
    scan stopped before it under one of those policies is left for a later tick.
    """
    jobs = {identity: row for found in refusals.values() for identity, (row, _) in found.items()}
    for identity, row in sorted(jobs.items()):
        for label in {policies[index].label for index, found in refusals.items() if identity in found}:
            matching = [index for index, policy in enumerate(policies) if policy.label == label
                        and (policy.is_class or policy_name_matches(policy.job_name, row["name"]))]
            if any(identity not in refusals.get(index, ()) for index in matching):
                continue
            repo = policies[matching[0]].repo
            reason = "; ".join(dict.fromkeys(refusals[index][identity][1] for index in matching))
            try:
                new = store.record_refusal(repo, row["id"], reason)
            except sqlite3.Error as error:
                # Only a report: it never stops a tick. The rest would each wait
                # as long for the same locked ledger, so they are left for a later one.
                print(f"ci-fleet: refused jobs not reported this tick: {error}", file=sys.stderr)
                return
            if new:
                print(f"ci-fleet: {repo} run {row['run_id']} job {row['id']} {row['name'][:128]!r} waits on {label} "
                      f"but is not eligible for a VM: {reason}", file=sys.stderr)


def placement_pass(forge, store: LeaseStore, policy: PlacementPolicy, profile: Resources,
                   pilot, *, dispatch: bool = False) -> dict:
    return place_on_hosts(forge, store, policy, profile, {pilot.host: pilot}, pilot.image.sha256,
                          dispatch=dispatch)


def pool_capable(owner, cache_pool) -> bool:
    """Whether ``owner`` can take a lease of ``cache_pool``.

    A test-pool lease fits any owner. An owner whose offer reports no pool
    (an older owner) attaches its disk to every lease, so a lease of no pool
    or of the docker pool skips it here, before a reservation, rather than
    being reserved there and refused at prepare every tick. A local pilot,
    which reports no offer field, has its own ``cache_pool``.
    """
    return cache_pool == "test" or getattr(owner, "cache_pool", None) in CACHE_POOLS


def _observe_owner(owner):
    try:
        capacity = owner.observe_capacity()
    except OwnerUnavailable:
        return None
    if (not isinstance(capacity, HostCapacity) or capacity.host != owner.host
            or capacity.authority != getattr(owner, "authority", None)):
        raise RuntimeError("placement capacity differs from the owning host")
    return capacity


def _pending(stuck):
    return [{"resource_id": lease.resource_id, "host": lease.host, "error": type(error).__name__}
            for lease, error in stuck]


def _reconcile_active(forge, store: LeaseStore, hosts: dict, max_active: int, dispatch: bool,
                      stuck: list | None = None, planned: int = 0):
    """Return a terminal report while active leases leave no room, else ``None``.

    Leases whose cleanup failed this time are appended to ``stuck``.
    ``planned`` counts a tick's launched attempts that hold no lease yet.
    """
    active = store.active_leases()
    if not dispatch and len(active) + planned >= max_active:
        return {"status": "active_reservation"}
    if not active:
        return None
    if not dispatch:
        return None
    if any(lease.authority is None for lease, *_ in active) and any(
            getattr(host, "authority", None) is not None for host in hosts.values()):
        raise RuntimeError("reconcile the legacy lease with its original local authority")
    failures = []
    try:
        reclaimed = reconcile_canary(forge, store, hosts, wait=False, failures=failures)
    except BlockingIOError:
        reclaimed = 0
    if stuck is not None:
        stuck.extend(failures)
    if reclaimed:
        return {"status": "reconciled"}
    if len(store.active_leases()) >= max_active:
        report = {"status": "active_reservation"}
        if failures:
            report["cleanup_pending"] = _pending(failures)
        return report
    # A lease whose cleanup cannot finish yet keeps counting against the limit
    # and its host's offer, but does not stop admission on other hosts.
    return None


def _begin(forge, store: LeaseStore, policy: PlacementPolicy, profile: Resources,
           hosts: dict, image_sha256: str, *, dispatch: bool, preference, record, managed, max_active,
           stuck: list | None = None, exact=None, require_turn=False, sizer=None, cache_affinity=None,
           planned: TickPlan | None = None, size_attempt=None, misses: list | None = None,
           head: dict | None = None, places: dict | None = None, refusals: dict | None = None,
           container_margin_mib: int | None = None):
    """Select, observe and (when dispatching) reserve one attempt.

    A class policy sizes each attempt on its own: ``size_attempt(attempt)``
    returns its ``AttemptSize`` from the catalog entry of the attempt's own
    workflow and job, refusing one that needs more than the class's
    ``max_profile`` (``profile`` is that ceiling here). A job with no catalog
    entry, or an oversized one, is skipped and appended to ``misses`` by name,
    so the next eligible job still places.

    ``planned`` (a tick's plan, never with ``dispatch``) is what this tick
    already launched: those attempts are skipped, and they and the ledger's
    leases are charged as ``reserve`` would charge them.

    ``head`` (one policy's dict for one tick, never with ``dispatch``) keeps the
    attempt this preview selected and its size. While that attempt is neither
    planned nor in the ledger, the next preview only checks its room again and reads nothing.

    ``places`` orders the attempts of runs that replaced an earlier one
    (``queue_order``); it makes none of them eligible.

    ``sizer`` (the collector channel) lets a same-repository attempt run at the
    smaller size its own commit declares; see ``attempt_profile``.

    ``cache_affinity`` (the repository and the catalog job the attempt was sized
    from, without the branch) asks the owner for the cache disk that last
    served the same job; without one, the job's repository, workflow and the
    policy's job name stand in. Either way no branch is part of it, so branch
    and pull-request builds share main's warm disk. A dispatched lease always
    carries one unless that identity is unusable.

    Return ``(report, None)`` for a terminal decision or ``(report, finish)``
    where ``finish`` executes the reserved lease and returns its receipt.
    """
    if not 1 <= len(hosts) <= MAX_WORKERS or len({getattr(host, "authority", id(host))
                                       for host in hosts.values()}) != len(hosts):
        raise ValueError(f"placement needs one to {MAX_WORKERS} distinct enrolled owners")
    if type(max_active) is not int or not 1 <= max_active <= MAX_ACTIVE_LEASES:
        raise ValueError(f"the lease limit must be between 1 and {MAX_ACTIVE_LEASES}")
    if policy.host_mode and not managed:
        raise ValueError("host mode needs managed catalog placement")
    validate_cache_affinity(cache_affinity)
    if planned is not None and dispatch:
        raise ValueError("a tick's plan only previews placements")
    if head is not None and dispatch:
        raise ValueError("a kept attempt only previews placements")
    pending = planned.pending(store) if planned is not None else []
    skip = planned.attempts | planned.passed if planned is not None else None
    # An executor that a managed tick launched places its own attempt only. Every tick reclaims lost leases,
    # and it knows every worker; ``hosts`` here lacks a cordoned one, whose lost leases must not stop this job.
    launched = managed and exact is not None
    busy = _reconcile_active(forge, store, hosts, max_active, dispatch and not launched, stuck,
                             planned=len(pending))
    if busy is not None:
        return busy, None
    # The reservation checks both again atomically; here they only spare a lookup.
    if policy.max_leases is not None and (
            store.group_active(policy.group) + sum(group == policy.group for _, _, group in pending)
            >= policy.max_leases):
        return {"status": "active_reservation", "policy_limit": policy.max_leases}, None
    if policy.background and len(store.active_leases()) + len(pending) >= max_active - 1:
        # The fleet's last slot is kept for CI.
        return {"status": "active_reservation", "kept_for_ci": 1}, None
    if not all(profile.amounts):
        raise ValueError("automatic placement requires a positive resource profile")
    if policy.is_class and size_attempt is None:
        raise ValueError("a class policy sizes each attempt from the catalog")
    catalog = profile
    missed = []

    def sized(attempt):
        """``(profile, sized_by, cache affinity)`` for one attempt, or ``None`` when it cannot be sized:
        a catalog miss, or a commit whose container the catalog size cannot hold."""
        try:
            if not policy.is_class:
                return (*attempt_profile(sizer, policy, attempt.job, catalog, margin_mib=container_margin_mib),
                        cache_affinity)
            size = size_attempt(attempt)
            resources, sized_by = attempt_profile(sizer, policy, attempt.job, size.resources,
                                                  workflow=size.workflow, job_name=attempt.job_name,
                                                  margin_mib=container_margin_mib)
        except NoProfile as error:
            missed.append(_miss(attempt, error))
            return None
        return resources, size.sized_by if sized_by == "catalog" else sized_by, size.affinity

    rejections = []
    sizing = None
    scan = {}

    def first_sized(**selection):
        """The oldest eligible attempt that sizes, and its sizing. A job the catalog
        lacks or cannot hold waits, named in ``misses``, and the jobs behind it still place."""
        for candidate in eligible_attempts(forge, store, policy, skip=skip, places=places, refusals=refusals,
                                           **selection):
            found = sized(candidate)
            if found is not None:
                return candidate, found
        return None, None

    if preference or exact:
        attempt = select_attempt(forge, store, policy, exact=preference or exact, rejections=rejections, skip=skip)
        sizing = sized(attempt) if attempt is not None else None
    elif (head and (head["attempt"].job.job_id, head["attempt"].job.attempt) not in (skip or ())
          # An earlier tick's executor may have reserved it since it was read.
          and not store.seen_attempt(policy.repo, head["attempt"].job.job_id, head["attempt"].job.attempt,
                                     allow_deferral=True)):
        attempt, sizing = head["attempt"], head["sizing"]
    else:
        attempt, sizing = first_sized(rejections=rejections, scan=scan)
        if planned is not None and (scan.get("deferred") or scan.get("resumed")):
            planned.partial = True
        if planned is not None and "queued" in scan:
            planned.queued[_scan_scope(policy)] = scan["queued"]
        if head is not None:
            head.clear()
            if attempt is not None:
                head.update(attempt=attempt, sizing=sizing)
    if misses is not None:
        misses.extend(missed)
    if attempt is None and preference:
        return {"status": "preferred_ineligible", "job": preference, "host": preference["host"]}, None
    if attempt is None and rejections:
        # The oldest attempt that reviewed content refused stays queued, visibly.
        return rejections[0], None
    if attempt is None and missed:
        return {"status": "no_profile", "reason": missed[0]["reason"], "catalog_misses": len(missed)}, None
    if attempt is None and scan.get("deferred"):
        # Unread runs remain past this scan's budget: the next tick reads them first.
        return {"status": "scan_deferred"}, None
    if attempt is None:
        return {"status": "no_eligible_job"}, None
    if sizing is None and preference:
        # A host request for an attempt that cannot be sized (the catalog lacks it, or cannot hold its
        # container) ends here, named in ``misses``, instead of holding its policy's other jobs every tick.
        return {"status": "preferred_ineligible", "job": preference, "host": preference["host"],
                "reason": missed[0]["reason"] if missed else "unknown"}, None
    if sizing is None:
        # An exact attempt (an executor's) the catalog cannot size.
        return {"status": "no_profile", "reason": missed[0]["reason"] if missed else "unknown"}, None
    job = attempt.job
    profile, sized_by, affinity = sizing
    if planned is None:
        with ThreadPoolExecutor(max_workers=len(hosts)) as workers:
            observations = list(workers.map(_observe_owner, hosts.values()))
    else:
        observations = planned.observe(hosts, store)
        # Plan only what admission would keep: each offer less the leases it
        # has not charged, its claims and this tick's launched attempts.
        observations = [capacity if capacity is None else replace(capacity, available=_less(
            store.headroom(capacity), [size for host, size, _ in pending if host == capacity.host]))
            for capacity in observations]
    now = int(time())
    held = store.active_by_host() if require_turn else None
    room = store.room(now, [(host, size.amounts) for host, size, _ in pending]) if managed else None

    def usable(size):
        fitting = [capacity for capacity in observations if capacity is not None
                   and now < capacity.valid_until and size.fits(capacity.available)
                   and pool_capable(hosts[capacity.host], policy.lease_pool)
                   # Room planned for a waiting job takes only leases that should not delay it.
                   and (room is None or room.admits(capacity.host, job, size.amounts, capacity.available.amounts))]
        if require_turn:
            fitting = [capacity for capacity in fitting
                       if hosts[capacity.host].fresh_offer
                       and _offer_covers(hosts[capacity.host], capacity, held.get(capacity.host, set()))]
        return fitting

    capacities = usable(profile)
    if preference:
        preferred = [capacity for capacity in capacities if capacity.host == preference["host"]]
        if preferred:
            capacities = preferred
        else:
            unavailable = {"status": "preferred_unavailable", "job": asdict(job), "host": preference["host"],
                           "sized_by": sized_by, "size": asdict(profile)}
            if record is not None:
                record(unavailable)
            # An executor runs exactly one attempt; it never falls back to another job.
            before = len(missed)
            if not capacities or exact is not None:
                attempt, sizing = None, None
            elif policy.is_class:
                attempt, sizing = first_sized(excluded=preference)
            else:
                attempt = select_attempt(forge, store, policy, excluded=preference, skip=skip, places=places)
                sizing = sized(attempt) if attempt is not None else None
            if misses is not None:
                misses.extend(missed[before:])
            if sizing is None:
                return unavailable, None
            job = attempt.job
            preference = None
            profile, sized_by, affinity = sizing
            capacities = usable(profile)
    if not capacities:
        return {"status": "no_capacity", "job": asdict(job), "sized_by": sized_by, "size": asdict(profile)}, None

    def refresh():
        # A slow Forgejo re-read outlasted the offers: observe the workers again.
        nonlocal observations, now, held
        with ThreadPoolExecutor(max_workers=len(hosts)) as workers:
            observations = list(workers.map(_observe_owner, hosts.values()))
        now = int(time())
        held = store.active_by_host() if require_turn else None
        fresh = usable(profile)
        return [capacity for capacity in fresh if capacity.host == preference["host"]] if preference else fresh

    if not dispatch:
        selected = min(capacities, key=lambda host: capacity_rank(host, background=policy.background))
        return {"status": "would_dispatch", "job": asdict(job), "host": selected.host,
                "available": asdict(selected.available), "sized_by": sized_by, "size": asdict(profile)}, None
    try:
        finish = start_canary(
            forge, store, job, image_sha256, profile, capacities, hosts,
            require_success=False, expected_attempt=attempt, defer_admission=True, wait=False,
            on_reserved=(lambda lease: record({"status": "reserving", "job": asdict(job), "host": lease.host}))
            if record is not None else None, managed=managed, max_active=max_active, trust=policy.trust,
            group_limit=policy.group_limit, keep_free=1 if policy.background else 0, host_mode=policy.host_mode,
            uncapped_container=policy.uncapped_container,
            container_overhead_mib=container_margin_mib if sized_by == SMALL_MARGIN else None,
            watch_cancellation=managed and exact is not None, require_turn=require_turn,
            cache_pool=policy.lease_pool,
            cache_affinity=affinity or cache_affinity_hint(job.repo, job.workflow, policy.job_name or attempt.job_name),
            refresh=refresh)
    except BlockingIOError:
        return {"status": "active_reservation"}, None
    except CapacityUnavailable:
        return ({"status": "preferred_unavailable", "job": asdict(job), "host": preference["host"]}
                if preference else {"status": "no_capacity", "job": asdict(job)}), None
    return {"status": "started", "job": asdict(job), "host": finish.lease.host, "sized_by": sized_by,
            "size": asdict(profile)}, finish


def _less(available: Resources, sizes) -> Resources:
    vcpus, memory, disk = available.amounts
    for size in sizes:
        vcpus, memory, disk = vcpus - size.vcpus, memory - size.memory_mib, disk - size.disk_bytes
    return Resources(max(0, vcpus), max(0, memory), max(0, disk))


@dataclass(frozen=True)
class AttemptSize:
    """What a class attempt's own catalog entry sizes it at.

    ``workflow`` is the workflow file that entry belongs to (a reusable
    workflow's, for a job it runs), which its own commit's declared size is
    then read from; ``affinity`` names that job for its warm cache disk.
    """
    resources: Resources
    sized_by: str
    workflow: str
    affinity: str | None = None


# How many catalog misses one tick reports to the collector.
MAX_CATALOG_MISSES = 16


def _miss(attempt, error: NoProfile) -> dict:
    """A job the catalog cannot size, whose commit's container its catalog size cannot hold, or (a class job)
    that needs more than its class's maximum, by name, as /api/scheduler shows it. ``kind`` is ``oversize``
    for the last, with what the job ``needed`` and the class ``maximum``."""
    job = attempt.job
    miss = {"repo": job.repo, "repo_id": attempt.repo_id, "run_id": job.run_id, "job_id": job.job_id,
            "attempt": job.attempt, "workflow": job.workflow[:128], "job_name": (attempt.job_name or "")[:256],
            "label": job.label, "reason": str(error)[:300], "kind": "unsized"}
    if isinstance(error, Oversize):
        miss.update(kind="oversize", needed=asdict(error.needed), maximum=asdict(error.maximum))
    return miss


# The source of a size made with an image's own margin. The guest must be told that margin.
SMALL_MARGIN = "head:small-margin"
# A larger container keeps the default margin: the guest kernel's own share grows with the
# guest, and beside a 20 GiB container that is full, 1 GiB would leave next to nothing.
SMALL_MARGIN_MAX_MIB = 8192


def container_margins(placement) -> dict:
    """``placement.container_margins``: ``{image SHA-256: MiB}`` kept beside a job's container on that image.

    Every owner that serves the image must accept ``container_overhead_mib`` in a job's frame, or it refuses the
    job. Not in the ledger binding: it changes how large a VM is, never what may run where.
    """
    from .firecracker_guest import CONTAINER_OVERHEAD_MIB, MIN_CONTAINER_OVERHEAD_MIB
    margins = placement.get("container_margins", {})
    if not isinstance(margins, dict) or any(
            not re.fullmatch(r"[0-9a-f]{64}", image) or type(margin) is not int
            or not MIN_CONTAINER_OVERHEAD_MIB <= margin < CONTAINER_OVERHEAD_MIB
            for image, margin in margins.items()):
        raise ValueError(f"placement.container_margins maps an image's SHA-256 to {MIN_CONTAINER_OVERHEAD_MIB} "
                         f"to {CONTAINER_OVERHEAD_MIB - 1} MiB")
    return margins


def attempt_profile(sizer, policy: PlacementPolicy, job, profile: Resources, *, workflow=None,
                    job_name=None, margin_mib: int | None = None) -> tuple[Resources, str]:
    """The size one attempt runs at, and which source set it.

    The catalog sizes a job from its saved profile, which follows the workflow on
    ``main``, so a change that shrinks a job's container would otherwise run its
    own CI in a VM sized for the old container. A same-repository attempt is
    therefore sized by the container its own workflow declares at the attempt's
    exact commit (``sizer``, the collector channel, reads it), but never above the
    catalog in any dimension: a branch can shrink its VM, never enlarge it. Disk
    stays the catalog's. An uncapped container is bounded by the VM alone, so it
    keeps the catalog size. Any failure keeps the catalog size and says why.

    A commit whose container needs more memory than the catalog size holds
    (its ``--memory`` plus the guest overhead) raises ``NoProfile``: the guest
    would cap the container below what the workflow asks, and the runner then
    refuses the job at ``docker create``. The attempt waits, named, until the
    larger size lands in the catalog, instead of booting a VM that cannot run it.

    ``margin_mib`` is the guest memory kept beside the container when the image
    takes another amount than the default (``container_margins``). The container
    itself keeps exactly what its commit declares. Such a size's source is
    ``SMALL_MARGIN``, and the caller must send the guest the same margin.

    A class attempt passes its own catalog entry's ``workflow`` and its queued
    ``job_name``; a job policy reads its own.
    """
    if sizer is None or not policy.same_repository or policy.uncapped_container or policy.host_mode:
        return profile, "catalog"
    from .firecracker_guest import CONTAINER_OVERHEAD_MIB
    try:
        declared = sizer.declared_size(policy.repo, job.commit,
                                       workflow or policy.catalog_workflow or policy.workflow,
                                       job_name or policy.job_name)
    except (OSError, ValueError):
        return profile, "catalog:unavailable"
    if declared is None:
        return profile, "catalog:undeclared"
    vcpus, container_mib = declared
    if container_mib + CONTAINER_OVERHEAD_MIB > profile.memory_mib:
        raise NoProfile(
            f"commit {job.commit[:12]} declares a {container_mib} MiB container (--memory), more than the "
            f"{profile.memory_mib - CONTAINER_OVERHEAD_MIB} MiB its {profile.memory_mib} MiB catalog size gives a "
            f"container, so the runner would refuse it at docker create; land the larger container on the "
            f"catalog branch and raise the catalog profile first")
    small = margin_mib is not None and container_mib <= SMALL_MARGIN_MAX_MIB
    margin = margin_mib if small else CONTAINER_OVERHEAD_MIB
    sized = Resources(min(profile.vcpus, vcpus), container_mib + margin,
                      profile.disk_bytes)
    if small:
        return sized, SMALL_MARGIN
    return (sized, "head") if sized != profile else (profile, "catalog")


def _offer_covers(owner, capacity, held: set) -> bool:
    """Whether a turn may rely on this fresh offer: it already charges every lease
    this controller holds there, or, with none held, the owner is verified empty."""
    if held:
        return capacity.accounted is not None and held <= capacity.accounted
    return owner.empty_verified is True


def place_on_hosts(forge, store: LeaseStore, policy: PlacementPolicy, profile: Resources,
                   hosts: dict, image_sha256: str, *, dispatch: bool = False, preference=None, record=None,
                   managed=False, max_active: int = 1, exact=None, require_turn=False, sizer=None,
                   cache_affinity=None, planned: TickPlan | None = None, size_attempt=None,
                   misses: list | None = None, head: dict | None = None, places: dict | None = None,
                   refusals: dict | None = None, container_margin_mib: int | None = None) -> dict:
    """Make one placement decision and, when dispatching, run that attempt to completion.

    ``exact`` limits the decision to one attempt (``repo_id``, ``run_id``,
    ``job_id``, ``attempt``), for an executor that a managed tick launched.
    ``size_attempt`` and ``misses`` size a class policy's attempts, and ``head``
    keeps a previewed attempt for the next preview (``_begin``). ``places``
    reorders a foreground policy's attempts (``queue_order``). ``refusals``
    gets the ineligible attempts it read (``eligible_attempts``).
    ``container_margin_mib`` is the image's entry in ``container_margins``.
    """
    report, finish = _begin(forge, store, policy, profile, hosts, image_sha256, dispatch=dispatch,
                            preference=preference, record=record, managed=managed, max_active=max_active,
                            exact=exact, require_turn=require_turn, sizer=sizer,
                            cache_affinity=cache_affinity, planned=planned, size_attempt=size_attempt,
                            misses=misses, head=head, places=places, refusals=refusals,
                            container_margin_mib=container_margin_mib)
    if finish is None:
        return report
    try:
        receipt = finish()
    except CapacityUnavailable:
        return ({"status": "preferred_unavailable", "job": report["job"], "host": preference["host"]}
                if preference else {"status": "no_capacity", "job": report["job"]})
    return {"status": "completed", "job": report["job"], "receipt": receipt}


def dispatch_concurrently(forge, store: LeaseStore, policy: PlacementPolicy, profile: Resources,
                          owners, image_sha256: str, *, max_active: int, admit_seconds: int = MAX_ADMIT_SECONDS,
                          poll_seconds: float = 5.0, clock=monotonic) -> dict:
    """Keep up to ``max_active`` exact attempts running until admission closes.

    ``owners`` returns a fresh mapping of enrolled owners for each admission,
    so concurrent executors never share an owner offer. Attempts are taken
    oldest first. New admissions stop after ``admit_seconds``; the call then
    waits for every started lease to finish its own verified cleanup.
    """
    if type(max_active) is not int or not 2 <= max_active <= MAX_ACTIVE_LEASES:
        raise ValueError(f"concurrent dispatch needs a lease limit from 2 to {MAX_ACTIVE_LEASES}")
    if type(admit_seconds) is not int or not 0 < admit_seconds <= MAX_ADMIT_SECONDS:
        raise ValueError(f"the admission window must be 1 to {MAX_ADMIT_SECONDS} seconds")
    deadline = clock() + admit_seconds
    running = {}
    completed, failed, decisions = [], [], []
    cleanup_pending = {}
    error = None
    with ThreadPoolExecutor(max_workers=max_active) as pool:
        while True:
            for future in [item for item in running if item.done()]:
                job = running.pop(future)
                try:
                    receipt = future.result()
                except CapacityUnavailable:
                    decisions.append({"status": "no_capacity", "job": job})
                except Exception as failure:  # The lease kept its own cleanup state.
                    failed.append({"job": job, "error": type(failure).__name__})
                else:
                    completed.append({"job": job, "receipt": receipt})
            if error is None and clock() < deadline and len(running) < max_active:
                stuck = []
                try:
                    report, finish = _begin(forge, store, policy, profile, owners(), image_sha256,
                                            dispatch=True, preference=None, record=None, managed=False,
                                            max_active=max_active, stuck=stuck)
                except Exception as failure:
                    # Stop admitting, but let started leases finish and clean up.
                    error = failure
                    continue
                finally:
                    for item in _pending(stuck):
                        cleanup_pending[item["resource_id"]] = item
                if finish is not None:
                    running[pool.submit(finish)] = report["job"]
                    continue
                if report["status"] == "reconciled":
                    continue
                if not decisions or decisions[-1] != report:
                    decisions.append(report)
            if not running:
                break
            wait_for(list(running), timeout=poll_seconds, return_when=FIRST_COMPLETED)
    if error is not None:
        raise error
    # Leases released later in the window are no longer pending.
    still = {lease.resource_id for lease, *_ in store.active_leases()}
    return {"status": "concurrent", "completed": completed, "failed": failed, "decisions": decisions,
            "cleanup_pending": [item for key, item in cleanup_pending.items() if key in still]}
