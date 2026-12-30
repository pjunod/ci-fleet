"""Read a manually selected Forgejo job attempt for a one-job VM."""

from dataclasses import dataclass, field
import hashlib
import json
import re

from .firecracker_guest import JobCredentials
from .forgejo import Forgejo, ForgejoError


@dataclass(frozen=True)
class ApprovedJob:
    repo: str
    run_id: int
    job_id: int
    attempt: int
    workflow: str
    commit: str
    label: str

    def __post_init__(self):
        segment = r"[A-Za-z0-9_-][A-Za-z0-9_.-]*"
        if not re.fullmatch(f"{segment}/{segment}", self.repo):
            raise ValueError("expected a Forgejo owner/repository")
        if any(type(value) is not int or value <= 0
               for value in (self.run_id, self.job_id, self.attempt)):
            raise ValueError("run, job and attempt must be positive integers")
        if not re.fullmatch(r"[0-9a-f]{40}", self.commit):
            raise ValueError("expected the reviewed full commit SHA")
        if not self.workflow or not re.fullmatch(r"[a-zA-Z0-9_.-]+", self.label):
            raise ValueError("expected the reviewed workflow and a single runner label")


@dataclass(frozen=True)
class QueuedAttempt:
    job: ApprovedJob
    handle: str = field(repr=False)
    repo_id: int
    # The queued job's Forgejo name, which sizes a class attempt from its
    # catalog entry. Not part of the attempt's identity: a re-read compares equal.
    job_name: str | None = field(default=None, compare=False)

    @property
    def handle_sha256(self) -> str:
        return hashlib.sha256(self.handle.encode()).hexdigest()


def read_waiting_attempt(forge: Forgejo, job: ApprovedJob) -> QueuedAttempt:
    """Re-read before pickup so changed attempts and approvals fail closed."""
    run = forge.run(job.run_id, job.repo)
    if (not isinstance(run, dict) or run.get("repo") != job.repo
            or type(run.get("id")) is not int or run["id"] != job.run_id
            or run.get("commit_sha") != job.commit or run.get("workflow_id") != job.workflow
            or run.get("need_approval") is not False or run.get("is_fork_pull_request") is not False):
        raise ValueError("workflow run differs from the reviewed non-fork run")

    path = forge.repo_path(f"/actions/jobs/{job.job_id}", job.repo)
    current = forge.get(path)
    if (not isinstance(current, dict)
            or any(type(current.get(key)) is not int or current[key] != value
                   for key, value in (("id", job.job_id), ("run_id", job.run_id),
                                      ("attempt", job.attempt), ("task_id", 0)))
            or current.get("status") != "waiting" or current.get("runs_on") != [job.label]):
        raise ValueError("reviewed job attempt is no longer waiting on the canary label")

    if type(current.get("repo_id")) is not int or current["repo_id"] <= 0:
        raise ValueError("Forgejo did not provide the job's repository ID")

    handle = current.get("handle")
    if not isinstance(handle, str) or not re.fullmatch(r"[!-~]{1,256}", handle):
        raise ValueError("Forgejo did not provide a usable exact-attempt handle")

    # This endpoint contains the schedulable queue. A job record alone may
    # survive cancellation or cease to be eligible between the two reads.
    queue = forge.get(forge.repo_path("/actions/runners/jobs", job.repo), labels=job.label)
    if not isinstance(queue, list) or any(not isinstance(row, dict) for row in queue):
        raise ValueError("repository runner queue is unavailable or empty")
    matches = [row for row in queue if row.get("id") == job.job_id or row.get("handle") == handle]
    fields = ("id", "run_id", "attempt", "handle", "runs_on", "status", "task_id", "repo_id")
    if len(matches) != 1 or any(
        key not in matches[0] or type(matches[0][key]) is not type(current.get(key))
        or matches[0][key] != current[key] for key in fields
    ):
        raise ValueError("queue does not contain one matching exact attempt")
    return QueuedAttempt(job, handle, current["repo_id"])


def validate_resource_id(value: str):
    if not re.fullmatch(r"ci-vm-[0-9a-f]{32}", value):
        raise ValueError("invalid runner resource ID")


def register_ephemeral(forge: Forgejo, attempt: QueuedAttempt,
                       resource_id: str) -> tuple[int, JobCredentials]:
    """Create one scoped registration. Reconcile by resource ID after uncertainty."""
    validate_resource_id(resource_id)
    path = forge.repo_path("/actions/runners", attempt.job.repo)
    try:
        reply = json.loads(forge._request(
            "POST", path, body={"name": resource_id, "ephemeral": True},
        ))
        runner_id = reply["id"]
        if type(runner_id) is not int or runner_id <= 0:
            raise ValueError("invalid runner registration ID")
        credentials = JobCredentials(reply["uuid"], reply["token"], attempt.handle, attempt.job.label)
    except (ForgejoError, ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError("ephemeral registration outcome must be reconciled") from None
    return runner_id, credentials


def _owned_runners(forge: Forgejo, repo: str, repo_id: int, resource_id: str) -> list[dict]:
    repository = forge.get(forge.repo_path("", repo))
    if (not isinstance(repository, dict) or type(repository.get("id")) is not int
            or repository["id"] != repo_id or repository.get("full_name") != repo):
        raise RuntimeError("Forgejo repository identity differs from the lease")
    path = forge.repo_path("/actions/runners", repo)
    matches = []
    for page in range(1, 21):
        rows = forge.get(path, page=page, limit=50, visible="false")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise RuntimeError("repository runner inventory is unavailable")
        matches.extend(row for row in rows if row.get("name") == resource_id)
        if len(rows) < 50:
            break
    else:
        raise RuntimeError("repository runner inventory exceeded its bounded read")
    if len(matches) > 1 or any(
        type(row.get("id")) is not int or row["id"] <= 0
        or type(row.get("repo_id")) is not int or row["repo_id"] != repo_id
        or row.get("ephemeral") is not True for row in matches
    ):
        raise RuntimeError("runner ownership is ambiguous")
    return matches


def confirm_registration(forge: Forgejo, repo: str, repo_id: int, resource_id: str,
                         runner_id: int, runner_uuid: str):
    validate_resource_id(resource_id)
    rows = _owned_runners(forge, repo, repo_id, resource_id)
    if not rows or (rows[0]["id"], rows[0].get("uuid")) != (runner_id, runner_uuid):
        raise RuntimeError("Forgejo did not confirm the repository-scoped ephemeral identity")


class UnacknowledgedRegistration(RuntimeError):
    """A registration POST was sent, and Forgejo shows no runner of that name."""


def resolve_registration(forge: Forgejo, repo: str, repo_id: int,
                         resource_id: str) -> tuple[int, str]:
    """Look up an already attempted registration without repeating the POST."""
    validate_resource_id(resource_id)
    rows = _owned_runners(forge, repo, repo_id, resource_id)
    if not rows:
        raise UnacknowledgedRegistration("an unacknowledged registration can still appear")
    if not isinstance(rows[0].get("uuid"), str):
        # A listed runner is present: never let a settled window release past it.
        raise RuntimeError("an owned runner has no usable identity")
    return rows[0]["id"], rows[0]["uuid"]


def reclaim_registration(forge: Forgejo, repo: str, repo_id: int, resource_id: str,
                         *, expected_id: int, expected_uuid: str):
    """Remove only an observed owned runner after the VM can no longer fetch."""
    validate_resource_id(resource_id)
    matches = _owned_runners(forge, repo, repo_id, resource_id)
    if not matches:
        _require_absent_id(forge, repo, expected_id)
        return
    row = matches[0]
    if (row["id"], row.get("uuid")) != (expected_id, expected_uuid):
        raise RuntimeError("runner identity differs from the reservation")
    runner = dict(row, scope="repo", scope_repo=repo)
    try:
        forge.delete_runner(runner, forge.token)
    except ForgejoError as error:
        if error.status != 404:
            raise
    _require_absent_id(forge, repo, row["id"])
    if _owned_runners(forge, repo, repo_id, resource_id):
        raise RuntimeError("runner registration remains present")


def _require_absent_id(forge: Forgejo, repo: str, runner_id: int):
    path = forge.repo_path(f"/actions/runners/{runner_id}", repo)
    try:
        forge.get(path)
    except ForgejoError as error:
        if error.status == 404:
            return
        raise
    raise RuntimeError("owned runner ID remains present")
