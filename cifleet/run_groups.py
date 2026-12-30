"""Whether Forgejo would hand out a waiting job yet: its run's concurrency group.

A workflow whose top-level ``concurrency:`` names a ``group`` with
``cancel-in-progress: false`` queues its runs. Forgejo 17 enforces that only
when a runner asks for work (``getConcurrencyCondition``, models/actions/task.go):
a run gets nothing while another run of its repository and group is running, or
is unfinished with a lower index. Until then its jobs look like any other in
the API: ``waiting``, with no task, listed in the runner queue. No endpoint
shows the group either, so a VM started for one registers, asks and gets nothing.

This applies Forgejo's own rule to what the API does show: the workflow file at
the run's commit, and that workflow's unfinished runs. It holds a job only on
positive evidence. A group it cannot evaluate, one shared by two workflow files
and a failed read all leave placement as it was, within the untaken limit.
"""

from datetime import datetime
import json
import re
import sys
from time import time

from .catalog import HEAD_WORKFLOW_BYTES, WORKFLOW_DIRS
from .forgejo import PAGE_SIZE, ForgejoError, scheduled_ref
from .runner_fleet import _plain_value

# How long a check of a run's group stands, whether it must wait or may run (an older run can be rerun).
RECHECK_SECONDS = 30
# Forgejo's PendingStatuses: any of them on an older run holds the group.
UNFINISHED = ("waiting", "running", "blocked", "unknown")
MAX_PAGES = 4
# When a workflow has more unfinished runs than MAX_PAGES holds, one scan lists this many single refs.
MAX_REF_LISTINGS = 4


def workflow_group(text: str) -> tuple[str | None, bool]:
    """``(group as written, whether its runs queue)`` of a workflow's top-level ``concurrency:``.

    Forgejo queues runs only when ``cancel-in-progress`` is written as false.
    Shapes this does not read (a flow mapping, a folded value) give no group.
    """
    head = re.search(r"(?m)^concurrency:(.*)\n?((?:[ \t]+.*\n?|[ \t]*#.*\n?|[ \t]*\n)*)", text)
    if head is None:
        return None, False
    inline = head[1].strip()
    if inline and not inline.startswith("#"):
        return _plain_value(inline), False
    values = {}
    for key, value in re.findall(r"(?m)^[ ]+(group|cancel-in-progress):[ ]*(.*)$", head[2]):
        values[key] = _plain_value(value)
    group = values.get("group") or None
    return group, group is not None and (values.get("cancel-in-progress") or "").lower() == "false"


def _payload(run) -> dict:
    payload = run.get("event_payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, RecursionError):
            payload = None
    return payload if isinstance(payload, dict) else {}


def _ref(run) -> str | None:
    """The run's full ref, which the API shows only through its event (a schedule's: ``scheduled_ref``)."""
    pretty = run.get("prettyref")
    if run.get("trigger_event") == "pull_request":
        match = re.fullmatch(r"#([0-9]+)", pretty) if isinstance(pretty, str) else None
        return f"refs/pull/{match[1]}/head" if match else None
    if run.get("trigger_event") == "schedule":
        return scheduled_ref(run)
    ref = _payload(run).get("ref")
    return ref if isinstance(ref, str) and ref.startswith("refs/") else None


def evaluate(group: str, run: dict, repo: str) -> str | None:
    """The run's group, folded to lower case as Forgejo does, or ``None`` when an expression is not known here."""
    known = {"github.repository": lambda: repo, "github.sha": lambda: run.get("commit_sha"),
             "github.workflow": lambda: run.get("workflow_id"), "github.ref": lambda: _ref(run)}
    unknown = []

    def fill(match):
        value = known.get(match[1], lambda: None)()
        if not isinstance(value, str):
            unknown.append(match[1])
            return ""
        return value

    name = re.sub(r"\$\{\{\s*(.*?)\s*\}\}", fill, group)
    return None if unknown or not name else name.lower()


def _time(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


class RunGroups:
    """One placement scan's checks of one repository's runs."""

    def __init__(self, forge, store, repo: str):
        self.forge, self.store, self.repo = forge, store, repo
        # Listings of unfinished runs, by (workflow, ref or None): each serves every run of this scan.
        self._listings = {}
        self._warned = False

    def _group(self, run) -> tuple[str | None, bool]:
        """``workflow_group`` at the run's own commit; read from Forgejo once per commit."""
        commit, workflow = run.get("commit_sha"), run.get("workflow_id")
        if not isinstance(commit, str) or not isinstance(workflow, str):
            return None, False
        known = self.store.workflow_group(self.repo, commit, workflow)
        if known is not None:
            return known
        group = None, False
        for folder in WORKFLOW_DIRS:
            try:
                group = workflow_group(self.forge.file(f"{folder}/{workflow}", commit, self.repo,
                                                       max_bytes=HEAD_WORKFLOW_BYTES))
                break
            except ForgejoError as error:
                if error.status != 404:
                    raise
            except ValueError:
                break  # too large or not text, at this commit for good
        self.store.record_workflow_group(self.repo, commit, workflow, *group)
        return group

    def _shares(self, other, run, group: str, name: str) -> bool:
        """Whether ``other`` is in ``run``'s group, by its own commit's workflow."""
        if evaluate(group, other, self.repo) != name:
            return False  # spares reading the workflow of most other branches
        theirs = self._group(other)[0]
        return theirs is not None and evaluate(theirs, other, self.repo) == name

    def _page(self, workflow: str, page: int, **params) -> tuple[list, int]:
        """One page of a workflow's runs, newest first, and how many pages there are."""
        answer = self.forge.get(self.forge.repo_path("/actions/runs", self.repo), page=page, limit=PAGE_SIZE,
                                workflow_id=workflow, **params)
        rows = answer.get("workflow_runs") if isinstance(answer, dict) else None
        rows = [] if rows is None else rows
        total = answer.get("total_count") if isinstance(answer, dict) else None
        if type(total) is not int or not isinstance(rows, list) or any(
                not isinstance(row, dict) or type(row.get("index_in_repo")) is not int for row in rows):
            if not self._warned:
                self._warned = True
                print(f"ci-fleet: {self.repo} answered an unusable run listing for {workflow}; its concurrency "
                      "groups are not checked this scan", file=sys.stderr)
            raise ValueError("invalid run listing")
        return rows, -(-total // PAGE_SIZE)

    def _listing(self, workflow: str, ref: str | None, read):
        """``read()`` once a scan; a failure is not asked again for this scan's other jobs."""
        key = workflow, ref
        if key not in self._listings:
            try:
                self._listings[key] = read()
            except (ForgejoError, ValueError) as error:
                self._listings[key] = error
        if isinstance(self._listings[key], Exception):
            raise self._listings[key]
        return self._listings[key]

    def _read_unfinished(self, workflow: str) -> tuple[list, int | None]:
        """The workflow's unfinished runs and, when they are too many to read, the newest
        index up to which every older one was read (``None``: all were read).

        The last page is always among those read: it holds the oldest runs, whose turn is next.
        """
        rows, pages = self._page(workflow, 1, status=UNFINISHED)
        rows = list(rows)
        for page in range(2, min(pages, MAX_PAGES - 1) + 1):
            rows += self._page(workflow, page, status=UNFINISHED)[0]
        if pages < MAX_PAGES:
            return rows, None
        oldest, now_pages = self._page(workflow, pages, status=UNFINISHED)
        if now_pages > pages or not oldest:
            return rows + oldest, 0  # the listing moved: the oldest runs were not read
        return rows + oldest, max(row["index_in_repo"] for row in oldest) if pages > MAX_PAGES else None

    def _ref_listings(self) -> int:
        return sum(ref is not None for _, ref in self._listings)

    def _holder(self, run, group, name) -> tuple[dict | None, bool]:
        """``(the run Forgejo makes ``run`` wait for, whether that is settled)``.

        No holder is settled only when every older run was read. When there are too
        many, a group named after its ref needs only that ref's runs, one more page.
        """
        workflow = run["workflow_id"]

        def among(rows):
            return next((row for row in rows if row.get("id") != run["id"]
                         and (row.get("status") == "running" or row["index_in_repo"] < run["index_in_repo"])
                         and self._shares(row, run, group, name)), None)

        rows, read_to = self._listing(workflow, None, lambda: self._read_unfinished(workflow))
        holder = among(rows)
        if holder is not None or read_to is None or run["index_in_repo"] <= read_to:
            return holder, True
        ref = _ref(run) if re.search(r"\$\{\{\s*github\.ref\s*\}\}", group) else None
        if ref is None or ((workflow, ref) not in self._listings and self._ref_listings() >= MAX_REF_LISTINGS):
            return None, False
        rows, pages = self._listing(workflow, ref, lambda: self._page(workflow, 1, status=UNFINISHED, ref=ref))
        holder = among(rows)
        return holder, holder is not None or pages <= 1

    def _waited(self, run, group, name) -> bool:
        """Whether an earlier run of the group finished only after this one was created, so it had to wait.

        It looks at the ``PAGE_SIZE`` runs of the workflow just before this one, wherever they are in the listing.
        """
        created, index, workflow = _time(run.get("created")), run["index_in_repo"], run["workflow_id"]
        rows, last = self._page(workflow, 1)
        low, high = 1, last  # the last page that starts no older than this run
        while low < high and rows and rows[-1]["index_in_repo"] >= index:
            middle = (low + high + 1) // 2
            found = self._page(workflow, middle)[0]
            if found and found[0]["index_in_repo"] >= index:
                low, rows = middle, found
            else:
                high = middle - 1
        if low < last:
            rows = rows + self._page(workflow, low + 1)[0]
        for row in [row for row in rows if row["index_in_repo"] < index][:PAGE_SIZE]:
            # The times first: they spare reading the workflow of every run that ended before.
            end = _time(row.get("stopped"))
            if created and end and end > created and self._shares(row, run, group, name):
                return True
        return False

    def due(self, job_id: int, attempt: int) -> bool:
        """Whether the attempt may be looked at now: it was not just found waiting in its group."""
        wait = self.store.group_wait(self.repo, job_id, attempt)
        return wait is None or wait[0] != "waiting" or wait[1] <= int(time())

    def admits(self, run: dict, job_id: int, attempt: int, *, spent: bool) -> bool:
        """Whether a VM for this attempt could be given its job now.

        ``spent`` says its untaken replacements are used up. It is then
        admitted only if its run had to wait in its group: those VMs could not
        have been given the job, so it gets one new budget, once. Otherwise a
        VM or registration fault used them, and it stays stopped.

        A job with no known holder whose older runs could not all be read is
        placed, within the untaken limit, and noted (``group_early``). If its
        VMs are spent, it waits until its turn is proven and then counts as
        one that had to wait.
        """
        now = int(time())
        wait = self.store.group_wait(self.repo, job_id, attempt)
        free = wait is not None and wait[0] != "waiting" and wait[1] > now
        if not spent and (free or (self.store.group_early(self.repo, job_id, attempt) or 0) > now):
            return True
        try:
            group, queues = self._group(run) if type(run.get("index_in_repo")) is int else (None, False)
            name = evaluate(group, run, self.repo) if queues else None
            if name is not None and not free:
                holder, settled = self._holder(run, group, name)
                if holder is not None:
                    if spent:
                        self.store.record_group_early(self.repo, job_id, attempt, now)
                    if self.store.record_group_wait(self.repo, job_id, attempt, "waiting", now + RECHECK_SECONDS):
                        print(f"ci-fleet: {self.repo} run {run['id']} waits behind run {holder['id']} in concurrency "
                              f"group {name}; job {job_id} gets no VM until its turn", file=sys.stderr)
                    return False
                if not settled and spent:
                    # Past this scan's bound it is due at the next one, while those looked at now wait.
                    later = 0 if self._ref_listings() >= MAX_REF_LISTINGS else RECHECK_SECONDS
                    self.store.record_group_wait(self.repo, job_id, attempt, "waiting", now + later)
                    return False
                if not settled:
                    self.store.record_group_early(self.repo, job_id, attempt, now + RECHECK_SECONDS)
                    return True
                self.store.record_group_wait(self.repo, job_id, attempt, "free", now + RECHECK_SECONDS)
            if not spent:
                return True
            if name is None or not (self.store.group_early(self.repo, job_id, attempt) is not None
                                    or self._waited(run, group, name)):
                self.store.record_group_wait(self.repo, job_id, attempt, "stopped", now)
                return False
        except (ForgejoError, ValueError):
            if spent:
                # No proof either way: ask again, but not every tick.
                self.store.record_group_wait(self.repo, job_id, attempt, "waiting", now + RECHECK_SECONDS)
            return not spent
        if not self.store.renew_untaken(self.repo, job_id, attempt, now=now):
            return False
        print(f"ci-fleet: {self.repo} job {job_id} attempt {attempt} waited in its concurrency group {name} while "
              "its VMs were not given it; its untaken replacements start again", file=sys.stderr)
        return True
