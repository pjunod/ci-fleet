"""A small, read-mostly Forgejo Actions client for one organization's shared runners.

Two facts about Forgejo 16 shape it, both measured on the live forge on
2026-11-01 (docs/OPERATIONS.md, "Sources"):

* `/actions/tasks` and `/actions/runs` ignore `limit` unless `page` is also
  sent, and then return every row ever recorded (25,040 tasks, 11.6 MB, 15 s).
  Every list call here therefore carries `page`, and `get` refuses a list path
  without one, so the collector can never put that load on the forge host.
* No task, job or runner record names the runner that took a job. Line 1 of
  the job's log does: `Runner <uuid> (version:…) received task <id> …`.
  `job_runner` reads only the first few hundred bytes of the log.

What exists at which scope (Forgejo 16.0.3 swagger, checked 2026-11-02):
runners (list, get, delete) and the waiting/running job queue exist for an
organization (`/orgs/{org}/actions/runners[/jobs]`) as well as for a
repository; runs, run jobs, tasks, job logs and cancel exist only per
repository. So the roster and the queue are one org-wide call each, and
everything about a run goes to the run's own repository. When the org calls
are refused (404: the owner is a user, not an org; 403: the token is not an
org owner's) the client falls back to the home repository's view: its runner
list with `visible=true` (repository, owner and global runners) and the
queue of each watched repository, and tries the org again every ORG_RETRY s.
"""

from __future__ import annotations

import http.client
from contextvars import ContextVar
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .effort_links import declared_ids

PAGED = ("/actions/tasks", "/actions/runs", "/actions/runners", "/repos", "/pulls", "/reviews")
PAGE_SIZE = 50
LOG_HEAD_BYTES = 512
RUNNER_LINE = re.compile(r"Runner ([0-9a-f-]{36}) \(version:([^)]*)\) received task (\d+)")
REFUSED = (403, 404)  # an org-scope call this token or this owner cannot make
ORG_RETRY = 600  # seconds on the repository fallback before the org scope is tried again


def same_repository_dispatch_ref(event):
    """The Forgejo dispatch came from a branch, rather than a tag or other ref."""
    return (isinstance(event, dict) and isinstance(event.get("ref"), str)
            and event["ref"].startswith("refs/heads/"))


def scheduled_ref(run) -> str | None:
    """The branch ref a scheduled run was created on, or ``None`` when its record does not show one.

    Its payload is only ``{"action": "schedule"}``, so the ref comes from the record.
    Forgejo registers schedules for the default branch alone (``handleSchedules``), so the
    short ``prettyref`` is a branch. No other event sets ``ScheduleID``.
    """
    name, schedule = run.get("prettyref"), run.get("ScheduleID")
    if run.get("trigger_event") != "schedule" or type(schedule) is not int or schedule <= 0:
        return None
    return f"refs/heads/{name}" if isinstance(name, str) and name else None


def pr_label_event(run, payload):
    """Keep the identity and resulting labels of a ready PR's label event."""
    if run.get("trigger_event") != "pull_request":
        return None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, RecursionError):
            return None
    if not isinstance(payload, dict) or payload.get("action") not in ("labeled", "label_updated"):
        return None
    pull = payload.get("pull_request")
    repository = payload.get("repository")
    number = payload.get("number")
    if (not isinstance(pull, dict) or pull.get("draft") is not False or type(number) is not int
            or number <= 0 or type(pull.get("number")) is not int or pull["number"] != number
            or not isinstance(repository, dict) or repository.get("full_name") != run.get("repo")):
        return None
    head, labels = pull.get("head"), pull.get("labels")
    if (not isinstance(head, dict) or not isinstance(head.get("sha"), str)
            or head["sha"] != run.get("commit_sha") or not isinstance(labels, list)):
        return None
    return {"pr": number,
            "labels": [label["name"] for label in labels if isinstance(label, dict)
                       and isinstance(label.get("name"), str)]}


def runner_row(row: dict) -> dict:
    """One runner registration in the shape every consumer reads.

    Forgejo answers `labels: null` for a registration whose runner has not
    declared its labels yet (registered but never connected, or a stale
    re-registration). That is a real fleet state, not a malformed reply. Labels
    become a list of names, and `labels_state` says which case this is:
    `declared`, `undeclared` (null) or `malformed` (any other shape). Undeclared
    and malformed rows stay visible with no labels, so they satisfy no job, and
    one registration's shape can never break classification for the fleet.
    """
    labels = row.get("labels")
    if labels is None:
        return dict(row, labels=[], labels_state="undeclared")
    names = None
    if isinstance(labels, list):
        names = [label if isinstance(label, str) else label.get("name") if isinstance(label, dict) else None
                 for label in labels]
    if names is None or any(not isinstance(name, str) or not name for name in names):
        return dict(row, labels=[], labels_state="malformed")
    return dict(row, labels=names, labels_state="declared")

RUNNER_JOBS_PATH = re.compile(r"/(?:orgs/[^/]+|repos/[^/]+/[^/]+)/actions/runners/jobs")


class ForgejoError(RuntimeError):
    """Every way a forge call can fail. `status` is the HTTP status, or 0 when no answer
    came back (a timeout, a refused or dropped connection) or the answer was not JSON.
    The collector isolates failures per source by catching this one type, so nothing
    else may escape the client."""

    def __init__(self, status: int, path: str, body: str = ""):
        super().__init__(f"{status} {path}: {body[:200]}")
        self.status = status
        self.body = body


class LogGone(ForgejoError):
    """The forge lists the job but has lost its log (500 "… file does not exist"): asking again never helps."""


def owner_of(repo: str | None) -> str:
    return (repo or "").split("/", 1)[0]


# Used only by optional PR enrichment in the polling thread. Concurrent
# operator requests and the main runner/queue poll retain their own timeout.
REQUEST_DEADLINE = ContextVar("forgejo_request_deadline", default=None)
PR_REQUEST_DEADLINE = REQUEST_DEADLINE


class Forgejo:
    """`repo` is the home repository (roster, fallback scope); `org` defaults to its owner."""

    def __init__(self, base_url: str, repo: str | None, token: str, *, org: str | None = None,
                 timeout: float = 20.0, opener=None, clock=time.monotonic):
        self.base = base_url.rstrip("/") + "/api/v1"
        self.repo = repo or ""
        self.org = org or owner_of(repo)
        if not self.org:
            raise ValueError("give an org, or a repo to derive it from")
        self.token = token
        self.timeout = timeout
        self.opener = opener or urllib.request.urlopen
        self.calls = 0
        self._calls_lock = threading.Lock()  # requests are made from several threads
        self.repo_ids: dict[int, str] = {}  # repository id -> owner/name, from the org listing
        self.clock = clock
        # "repo" while the org call is refused; the org is tried again every ORG_RETRY
        # seconds, so a token that gains org ownership, or a transient 403, heals.
        self.runner_scope = "org"
        self.queue_scope = "org"
        self.refused_at = {"runners": 0.0, "queue": 0.0}
        self.owner_is_org = True  # False once an org endpoint answered 404: the owner is a user

    # -- transport -----------------------------------------------------------
    def _request(self, method: str, path: str, params: dict | None = None, *, token: str | None = None,
                 body: dict | None = None, head: int | None = None):
        if method == "GET" and path.endswith(PAGED) and not (params and "page" in params):
            raise ValueError(f"{path} must be paged: Forgejo ignores limit without page")
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", "token " + (token or self.token))
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        with self._calls_lock:
            self.calls += 1
        try:
            timeout = self.timeout
            deadline = REQUEST_DEADLINE.get()
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Forgejo request deadline expired")
                timeout = min(timeout, remaining)
            with self.opener(request, timeout=timeout) as response:
                if method == "GET" and RUNNER_JOBS_PATH.fullmatch(path) and response.status != 200:
                    raise ForgejoError(response.status, path, "runner queue requires HTTP 200")
                raw = response.read(head) if head else response.read()
        except urllib.error.HTTPError as error:
            try:
                body = error.read(300).decode("utf-8", "replace")
            except (OSError, http.client.HTTPException):  # the error body itself timed out or broke off
                body = ""
            finally:
                try:
                    error.close()
                except (OSError, http.client.HTTPException):
                    pass  # preserve the original HTTP failure if cleanup also fails
            raise ForgejoError(error.code, path, body) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as error:  # TimeoutError is an OSError
            raise ForgejoError(0, path, f"no answer: {error!r}") from None
        return raw

    def get(self, path: str, **params):
        raw = self._request("GET", path, params or None)
        try:
            if RUNNER_JOBS_PATH.fullmatch(path):
                # Forgejo returns JSON null for its nil slice after a successful
                # search. An empty body or a different shape cannot prove absence.
                rows = json.loads(raw)
                if rows is None:
                    return []
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    raise ForgejoError(0, path, "expected a runner queue array")
                return rows
            return json.loads(raw) if raw else None
        except ValueError as error:  # a proxy's HTML page, a truncated reply
            raise ForgejoError(0, path, f"not JSON: {error}") from None

    def repo_path(self, suffix: str, repo: str | None = None) -> str:
        return f"/repos/{repo or self.repo}{suffix}"

    def org_path(self, suffix: str) -> str:
        return f"/orgs/{urllib.parse.quote(self.org)}{suffix}"

    def _pages(self, path: str, key: str | None = None, *, limit_pages: int = 20, **params):
        rows: list = []
        for page in range(1, limit_pages + 1):
            data = self.get(path, page=page, limit=PAGE_SIZE, **params)
            batch = data.get(key, []) if key else data
            rows.extend(batch or [])
            if not batch or len(batch) < PAGE_SIZE:
                break
        return rows

    # -- tagging: every run, job and task says which repository it belongs to --
    def _tag_run(self, run, repo: str | None, *, include_label_event=False):
        if not isinstance(run, dict):
            return run
        owner = run.pop("repository", None)
        payload = run.pop("event_payload", None)
        full = owner.get("full_name") if isinstance(owner, dict) else None
        run["repo"] = full or run.get("repo") or repo
        run.pop("scheduler_dispatch_repo_id", None)
        if (run.get("trigger_event") == "workflow_dispatch" and full == repo
                and isinstance(owner, dict) and type(owner.get("id")) is int
                and all(run.get(key) is False for key in ("need_approval", "is_fork_pull_request", "is_ref_deleted"))
                and isinstance(run.get("commit_sha"), str) and re.fullmatch(r"[0-9a-f]{40}", run["commit_sha"])):
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except (ValueError, RecursionError):
                    payload = None
            if same_repository_dispatch_ref(payload):
                run["scheduler_dispatch_repo_id"] = owner["id"]
        if include_label_event:
            run["pr_label_event"] = pr_label_event(run, payload)
        return run

    def _tag_job(self, job, repo: str | None = None):
        if isinstance(job, dict):
            job["repo"] = repo or job.get("repo") or self.repo_ids.get(job.get("repo_id") or 0)
        return job

    # -- reads ---------------------------------------------------------------
    def version(self) -> str:
        return (self.get("/version") or {}).get("version", "")

    def org_repos(self) -> list[dict] | None:
        """The org's repositories (and their ids), or None when the owner is not an org."""
        try:
            repos = self._pages(self.org_path("/repos"))
        except ForgejoError as error:
            if error.status == 404:
                self.owner_is_org = False
                return None
            raise
        for repo in repos:
            if repo.get("id") and repo.get("full_name"):
                self.repo_ids[int(repo["id"])] = repo["full_name"]
        return repos

    def runners(self, repos: list[str] | None = None) -> list[dict]:
        """Every runner that can take the org's jobs: the org's own and global ones.

        Each carries `scope` (org, user, repo or global) and, for a repository
        runner, `scope_repo`, so a delete goes to the endpoint that owns it.
        """
        if self._try_org("runners"):
            try:
                rows = self._pages(self.org_path("/actions/runners"), visible="true")
            except ForgejoError as error:
                if error.status not in REFUSED or not self.repo:
                    raise
                self._refused("runners")
                self.owner_is_org = error.status != 404
            else:
                self.runner_scope, self.owner_is_org = "org", True
                shared = {row["id"]: self._scope_runner(runner_row(row), "org") for row in rows}
                for repo in repos or []:
                    for row in self._pages(self.repo_path("/actions/runners", repo)):
                        shared[row["id"]] = dict(runner_row(row), scope="repo", scope_repo=repo)
                return list(shared.values())
        visible = {}
        for repo in repos or [self.repo]:
            rows = self._pages(self.repo_path("/actions/runners", repo), visible="true")
            for row in rows:
                runner = self._scope_runner(runner_row(row), "org" if self.owner_is_org else "user")
                if row.get("repo_id"):
                    runner["scope_repo"] = repo
                visible[row["id"]] = runner
        return list(visible.values())

    def _try_org(self, what: str) -> bool:
        scope = self.runner_scope if what == "runners" else self.queue_scope
        return scope == "org" or self.clock() - self.refused_at[what] >= ORG_RETRY

    def _refused(self, what: str) -> None:
        self.refused_at[what] = self.clock()
        if what == "runners":
            self.runner_scope = "repo"
        else:
            self.queue_scope = "repo"

    def _scope_runner(self, runner: dict, owner_scope: str) -> dict:
        if runner.get("repo_id"):
            runner["scope"] = "repo"
            runner["scope_repo"] = self.repo_ids.get(int(runner["repo_id"]), self.repo)
        elif runner.get("owner_id"):
            runner["scope"] = owner_scope
        else:
            runner["scope"] = "global"
        return runner

    def queue(self, repos: list[str] | None = None) -> list[dict]:
        """Waiting and running jobs with their `runs_on` and `repo`. Omits blocked jobs.

        One org-wide call; per watched repository only when the org call is refused.
        """
        if self._try_org("queue"):
            try:
                jobs = self._queue_rows(self.org_path("/actions/runners/jobs"))
            except ForgejoError as error:
                if error.status not in REFUSED:
                    raise
                self._refused("queue")
            else:
                self.queue_scope = "org"
                return jobs
        jobs = []
        for repo in repos or [self.repo]:
            try:
                rows = self._queue_rows(self.repo_path("/actions/runners/jobs", repo), repo)
            except ForgejoError as error:
                if error.status != 404:  # Actions off in that repository: nothing of it can queue
                    raise
                continue
            jobs.extend(rows)
        return jobs

    def _queue_rows(self, path: str, repo: str | None = None) -> list[dict]:
        rows = self.get(path)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ForgejoError(0, path, "expected a complete JSON queue array")
        return [self._tag_job(row, repo) for row in rows]

    def runs(self, status: str, *, repo: str | None = None, pages: int = 2) -> list[dict]:
        rows = self._pages(self.repo_path("/actions/runs", repo), "workflow_runs", limit_pages=pages, status=status)
        return [self._tag_run(run, repo or self.repo) for run in rows]

    def runs_page(self, page: int, limit: int, *, repo: str | None = None) -> list[dict]:
        data = self.get(self.repo_path("/actions/runs", repo), page=page, limit=limit) or {}
        return [self._tag_run(run, repo or self.repo) for run in data.get("workflow_runs", [])]

    def run(self, run_id: int, repo: str | None = None) -> dict:
        return self._tag_run(self.get(self.repo_path(f"/actions/runs/{run_id}", repo)), repo or self.repo)

    def run_jobs(self, run_id: int, repo: str | None = None) -> list[dict]:
        path=self.repo_path(f"/actions/runs/{run_id}/jobs", repo)
        jobs=self.get(path)
        # This endpoint returns the entire run, without pagination. A malformed
        # null/object response is not an authoritative empty job list.
        if not isinstance(jobs,list) or any(not isinstance(job,dict) for job in jobs):
            raise ForgejoError(0,path,"expected a complete JSON job array")
        return [self._tag_job(job, repo or self.repo) for job in jobs]

    def tasks(self, page: int = 1, *, status: str | None = None, repo: str | None = None) -> list[dict]:
        params = {"page": page, "limit": PAGE_SIZE}
        if status:
            params["status"] = status
        data = self.get(self.repo_path("/actions/tasks", repo), **params) or {}
        return [dict(task, repo=repo or self.repo) for task in data.get("workflow_runs", [])]

    def job_runner(self, job_id: int, repo: str | None = None) -> tuple[str, str, int] | None:
        """(runner uuid, runner version, task id) from line 1 of the job log.

        None while the job has not been placed (Forgejo answers 404 "job has not
        been executed yet").
        """
        try:
            raw = self._request("GET", self.repo_path(f"/actions/jobs/{job_id}/logs", repo), head=LOG_HEAD_BYTES)
        except ForgejoError as error:
            if error.status == 404:
                return None
            if error.status == 500 and "does not exist" in error.body:
                raise LogGone(error.status, self.repo_path(f"/actions/jobs/{job_id}/logs", repo), error.body) from None
            raise
        return parse_runner_line(raw.decode("utf-8", "replace"))

    def job_log(self, job_id: int, repo: str | None = None, *, limit: int) -> tuple[str, bool]:
        """(the first `limit` bytes of a finished job's log, whether the log goes on past them).

        LogGone when the forge has no log to give: it lost the file, or the job
        ended without ever being executed.
        """
        path = self.repo_path(f"/actions/jobs/{job_id}/logs", repo)
        try:
            raw = self._request("GET", path, head=limit + 1)  # one more byte says whether there is more
        except ForgejoError as error:
            if error.status == 404 or (error.status == 500 and "does not exist" in error.body):
                raise LogGone(error.status, path, error.body) from None
            raise
        return raw[:limit].decode("utf-8", "replace"), len(raw) > limit

    # -- pull requests ---------------------------------------------------------
    def open_pulls(self, repo: str, *, pages: int = 4) -> list[dict]:
        """A repository's open pull requests, trimmed to what the PR view reads.

        Only explicit Effort declarations are retained from the body.
        """
        rows = self._pages(self.repo_path("/pulls", repo), limit_pages=pages, state="open", sort="recentupdate")
        return [trim_pull(pull, repo) for pull in rows if isinstance(pull, dict)]

    def head_runs(self, repo: str, sha: str) -> list[dict]:
        """Every run on one commit (Forgejo 16 filters runs by `head_sha`), newest first."""
        data = self.get(self.repo_path("/actions/runs", repo), page=1, limit=PAGE_SIZE, head_sha=sha) or {}
        return [self._tag_run(run, repo, include_label_event=True) for run in data.get("workflow_runs", [])]

    def combined_status(self, repo: str, sha: str) -> dict:
        """The commit statuses on `sha` (one per Actions job: `<workflow> / <job> (<event>)`)."""
        data = self.get(self.repo_path(f"/commits/{sha}/status", repo), page=1, limit=PAGE_SIZE) or {}
        return {"state": data.get("state") or "",
                "statuses": [{"context": status.get("context") or "", "status": status.get("status") or "",
                              "description": (status.get("description") or "")[:200]}
                             for status in data.get("statuses") or [] if isinstance(status, dict)]}

    def branch_protections(self, repo: str) -> list[dict]:
        """The repository's branch protection rules, the fields that decide mergeability."""
        rows = self.get(self.repo_path("/branch_protections", repo)) or []
        keep = ("branch_name", "rule_name", "enable_status_check", "status_check_contexts", "required_approvals",
                "block_on_outdated_branch", "block_on_rejected_reviews", "dismiss_stale_approvals",
                "ignore_stale_approvals")
        return [{key: rule.get(key) for key in keep} for rule in rows if isinstance(rule, dict)]

    def approvals(self, repo: str, number: int, *, count_stale: bool = True) -> int:
        """Approving reviews on a PR that count: never a dismissed one; a stale one (made
        before the last push) only when the rule neither dismisses nor ignores stale approvals."""
        rows = self._pages(self.repo_path(f"/pulls/{number}/reviews", repo), limit_pages=2)
        return sum(1 for review in rows if isinstance(review, dict) and review.get("state") == "APPROVED"
                   and not review.get("dismissed") and review.get("official", True)
                   and (count_stale or not review.get("stale")))

    def file(self, path: str, ref: str = "main", repo: str | None = None, *, max_bytes=None) -> str:
        raw = self._request("GET", self.repo_path("/raw/" + urllib.parse.quote(path), repo), {"ref": ref},
                            head=max_bytes + 1 if max_bytes is not None else None)
        if max_bytes is not None and len(raw) > max_bytes:
            raise ValueError(f"Forgejo file exceeds the byte limit: {path}")
        return raw.decode("utf-8")

    def directory(self, path: str, ref: str = "main", repo: str | None = None) -> list[str]:
        entries = self.get(self.repo_path("/contents/" + urllib.parse.quote(path), repo), ref=ref) or []
        return [entry["path"] for entry in entries if entry.get("type") == "file"]

    def head(self, ref: str = "main", repo: str | None = None) -> str:
        branch = self.get(self.repo_path("/branches/" + urllib.parse.quote(ref), repo)) or {}
        return branch.get("commit", {}).get("id", "")

    # -- identity and writes (operator token) ---------------------------------
    def login(self, token: str) -> str:
        return json.loads(self._request("GET", "/user", token=token)).get("login", "")

    def may_write_repo(self, repo: str, token: str) -> bool:
        """The operator's own token may push to (or administer) `repo`."""
        try:
            data = json.loads(self._request("GET", self.repo_path("", repo), token=token))
        except ForgejoError as error:
            if error.status == 404:  # a repository the operator cannot see
                return False
            raise
        permissions = data.get("permissions") or {}
        return bool(permissions.get("push") or permissions.get("admin"))

    def may_administer_org(self, login: str, token: str) -> bool | None:
        """The operator owns or administers the org; None when the owner is not an org.

        Not `can_write`: Forgejo sets that for any team with write to any unit,
        such as a packages-only registry team, which must not drive the runners.
        """
        path = f"/users/{urllib.parse.quote(login)}/orgs/{urllib.parse.quote(self.org)}/permissions"
        try:
            data = json.loads(self._request("GET", path, token=token))
        except ForgejoError as error:
            if error.status == 404:  # a user, or an org this operator cannot see
                return None
            if error.status == 403:
                return False
            raise
        return bool(data.get("is_owner") or data.get("is_admin"))

    def operator(self, token: str) -> tuple[str, bool]:
        """(login, may operate the shared fleet) for an operator's own token.

        Owner or admin of the org, or push to the home repository, which is
        what the check meant before the runners moved.
        """
        login = self.login(token)
        if self.may_administer_org(login, token):
            return login, True
        return login, bool(self.repo) and self.may_write_repo(self.repo, token)

    def dispatch(self, workflow: str, inputs: dict[str, str], token: str, repo: str, ref: str = "main") -> int:
        """Start a `workflow_dispatch` run as the holder of `token`; the new run's id."""
        raw = self._request("POST", self.repo_path(f"/actions/workflows/{urllib.parse.quote(workflow)}/dispatches", repo),
                            token=token, body={"ref": ref, "inputs": inputs, "return_run_info": True})
        try:
            return int(json.loads(raw)["id"])
        except (ValueError, KeyError, TypeError):
            raise ForgejoError(0, workflow, "the forge started a run but did not say which") from None

    def cancel_run(self, run_id: int, token: str, repo: str | None = None) -> None:
        self._request("POST", self.repo_path(f"/actions/runs/{run_id}/cancel", repo), token=token, body={})

    def runner_path(self, runner: dict) -> str:
        """The endpoint that owns a runner registration, from its `scope`."""
        scope = runner.get("scope") or "org"
        runner_id = int(runner["id"])
        if scope == "repo":
            return self.repo_path(f"/actions/runners/{runner_id}", runner.get("scope_repo"))
        if scope == "user":
            return f"/user/actions/runners/{runner_id}"
        if scope == "global":
            return f"/admin/actions/runners/{runner_id}"
        return self.org_path(f"/actions/runners/{runner_id}")

    def delete_runner(self, runner: dict, token: str) -> None:
        self._request("DELETE", self.runner_path(runner), token=token)


def trim_pull(pull: dict, repo: str) -> dict:
    head, base = pull.get("head") or {}, pull.get("base") or {}
    user = pull.get("user") or {}
    result = {
        "repo": repo,
        "number": pull.get("number"),
        "title": str(pull.get("title") or "")[:300],
        "draft": bool(pull.get("draft")),
        "mergeable": pull.get("mergeable"),
        "head_ref": head.get("ref") or "",
        "head_sha": head.get("sha") or "",
        "base_ref": base.get("ref") or "",
        "author": user.get("login") or "",
        "created": pull.get("created_at"),
        "updated": pull.get("updated_at"),
        "html_url": pull.get("html_url") or "",
        "labels": [label.get("name") for label in pull.get("labels") or []
                   if isinstance(label, dict) and isinstance(label.get("name"), str)][:50],
    }
    result["effort_ids"] = declared_ids(pull.get("body"), result["labels"])
    return result


def parse_runner_line(text: str) -> tuple[str, str, int] | None:
    match = RUNNER_LINE.search(text.split("\n", 1)[0])
    if not match:
        return None
    return match.group(1), match.group(2), int(match.group(3))
