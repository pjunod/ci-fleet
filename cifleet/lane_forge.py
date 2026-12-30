"""The forge side of batch execution, done with ci-fleet's own lane identity.

Requests label their PR with the requesting session's token; a batch departs
later, when no session's token is at hand, so batch writes use one dedicated
account (`lane.bot_token_file`, docs/OPERATIONS.md "Requested lane", Batches). It
builds and pushes batch branches, opens and closes batch PRs, labels them (and
members it sends solo), cancels their runs and posts batch receipts. It never
merges anything and never touches branch protection.
"""

from __future__ import annotations

import urllib.parse

from . import lane as lane_mod
from .forgejo import ForgejoError
from .lane_batch import CONTEXT
from .lane_git import TreeBuilder


def head_state(forge, repo: str, pr: int, sha: str, config: dict, exclude=()) -> dict:
    """What `lane.readiness` decides from, read live from the forge (never from a cache).

    The lane workflow's runs on `sha`, the commit `refs/pull/<pr>/head` points at,
    and the jobs of the newest requested run on `sha` when it is not cleanly
    finished. Two or three GETs, made only when a request is about to label.
    """
    runs = [run for run in forge.head_runs(repo, sha) if run.get("workflow_id") == config["workflow"]]
    ref_name = f"refs/pull/{pr}/head"
    try:
        rows = forge.get(forge.repo_path(f"/git/{ref_name}", repo)) or []
    except ForgejoError as error:
        if error.status != 404:
            raise
        rows = []
    rows = rows if isinstance(rows, list) else [rows]  # one exact match may come back as an object
    ref = next(((row.get("object") or {}).get("sha") for row in rows
                if isinstance(row, dict) and row.get("ref") == ref_name), None)
    jobs = {}
    requested = max((run for run in runs if lane_mod.is_requested_run(run, repo, pr, sha, config)
                     and run.get("id") not in exclude), key=lambda run: run.get("id") or 0, default=None)
    if requested is not None and requested.get("status") in lane_mod.LIVE_RUN + ("failure",):
        jobs[requested["id"]] = forge.run_jobs(requested["id"], repo)
    return {"ref": ref, "runs": runs, "jobs": jobs}


class BatchForge:
    def __init__(self, forge, token: str, *, git_dir: str, public_url: str, label: str, workflow: str,
                 base_branch: str = "main", builder: TreeBuilder | None = None):
        self.forge = forge
        self.token = token
        self.public_url = public_url.rstrip("/")
        self.label_name = label
        self.workflow = workflow
        self.base_branch = base_branch
        root = forge.base[: -len("/api/v1")] if forge.base.endswith("/api/v1") else forge.base
        self.builder = builder or TreeBuilder(git_dir, root, token)
        self.label_ids: dict[str, int] = {}

    def _call(self, method: str, path: str, body: dict | None = None, *, ok=()):
        try:
            return self.forge._request(method, path, token=self.token, body=body)
        except ForgejoError as error:
            if error.status in ok:
                return None
            raise

    # git
    def build(self, repo: str, members: list[tuple[int, str]], label: str, solo_paths=()) -> dict:
        return self.builder.build(repo, members, label, solo_paths, self.base_branch)

    def push(self, repo: str, sha: str, branch: str) -> None:
        self.builder.push(repo, sha, branch)

    # PRs
    def open_pr(self, repo: str, branch: str, title: str, body: str) -> int:
        """Open the batch PR, or adopt the one an earlier attempt opened (its answer may have been lost)."""
        import json
        try:
            raw = self._call("POST", self.forge.repo_path("/pulls", repo),
                             {"head": branch, "base": self.base_branch, "title": title, "body": body})
            return int(json.loads(raw)["number"])
        except ForgejoError as error:
            if error.status not in (0, 409, 422) and error.status < 500:
                raise
            found = self.open_pr_for(repo, branch)
            if found is None:
                raise
            return found

    def open_pr_for(self, repo: str, branch: str) -> int | None:
        for page in range(1, 6):
            rows = self.forge.get(self.forge.repo_path("/pulls", repo), state="open", page=page, limit=50) or []
            for pull in rows:
                head = pull.get("head") or {}
                if branch in (head.get("ref"), head.get("label")):
                    return int(pull["number"])
            if len(rows) < 50:
                return None
        return None

    def body_lines(self, repo: str, pr: int, prefix: str) -> list[str]:
        """The lines of a PR's description that start with `prefix` (e.g. its Regression-Test lines)."""
        pull = self.forge.get(self.forge.repo_path(f"/pulls/{pr}", repo)) or {}
        return [line.strip() for line in str(pull.get("body") or "").splitlines() if line.strip().startswith(prefix)]

    def close(self, repo: str, pr: int | None, branch: str | None) -> None:
        if pr:
            self._call("PATCH", self.forge.repo_path(f"/pulls/{pr}", repo), {"state": "closed"}, ok=(404, 409, 422))
        if branch and branch.startswith("lane-batch/"):
            self._call("DELETE", self.forge.repo_path("/branches/" + urllib.parse.quote(branch, safe=""), repo),
                       ok=(404, 409, 422))

    def _label_id(self, repo: str) -> int:
        import json
        if repo in self.label_ids:
            return self.label_ids[repo]
        found = None
        for page in range(1, 11):
            rows = json.loads(self._call("GET", self.forge.repo_path("/labels", repo) + f"?page={page}&limit=50") or b"[]")
            found = next((row for row in rows if row.get("name") == self.label_name), None)
            if found or len(rows) < 50:
                break
        if not found:
            raise ForgejoError(404, "/labels", f"{repo} has no {self.label_name!r} label")
        self.label_ids[repo] = found["id"]
        return found["id"]

    def label(self, repo: str, pr: int, head: str, *, adopt: bool = True, exclude=()) -> int:
        """Start the head's lane run; returns the run floor its observation matches above.

        A requested run already going on the head is adopted (the floor sits just
        below it) rather than restarted, unless `adopt` is off: a batch redispatch
        restarts the run it gave up on. Runs in `exclude` (cancelled by `lane leave`)
        are never adopted. A head the forge has not processed yet raises
        lane.HeadNotReady, labelling nothing: the caller retries next poll.
        Otherwise the lane label is added as a fresh label event and the floor is
        the highest lane run id on the head before it.
        """
        config = {"workflow": self.workflow, "label": self.label_name}
        ready = lane_mod.readiness(head_state(self.forge, repo, pr, head, config, exclude), repo, pr, head, config,
                                   exclude=exclude)
        if ready["action"] == "adopt" and adopt:
            return ready["run"]["id"] - 1
        if ready["action"] == "wait":
            raise lane_mod.HeadNotReady(ready["reason"])
        floor = ready["floor"]
        pull = self.forge.get(self.forge.repo_path(f"/pulls/{pr}", repo)) or {}
        names = [label.get("name") for label in pull.get("labels") or [] if isinstance(label, dict)]
        issue = self.forge.repo_path(f"/issues/{pr}/labels", repo)
        for attempt in (1, 2):
            try:
                label_id = self._label_id(repo)
                if self.label_name in names:
                    self._call("DELETE", f"{issue}/{label_id}", ok=(404,))
                self._call("POST", issue, {"labels": [label_id]})
                break
            except ForgejoError as error:
                if attempt == 2 or error.status not in (404, 422):
                    raise
                self.label_ids.pop(repo, None)  # the label was recreated: look it up again
        return floor

    # runs and statuses
    def cancel(self, repo: str, run_id: int) -> None:
        try:
            self.forge.cancel_run(run_id, self.token, repo)
        except ForgejoError as error:
            if error.status not in (404, 409, 422):
                raise

    def status(self, repo: str, sha: str, description: str, url: str) -> None:
        self._call("POST", self.forge.repo_path(f"/statuses/{sha}", repo),
                   {"state": "success", "context": CONTEXT, "description": description, "target_url": url})

    def run_url(self, repo: str, run_index) -> str:
        return f"{self.public_url}/{repo}/actions/runs/{run_index}"
