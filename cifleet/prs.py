"""Open pull requests and how far each is from mergeable (pure).

A PR's checks are the runs on its head commit, the newest one per (workflow,
event). What "mergeable" needs comes from the base branch's protection rule:
its required status contexts (globs over `<workflow> / <job> (<event>)`), its
required approvals, and Forgejo's own conflict check. When the rule is not
readable (the token cannot see branch protection), every job on the head
commit is taken as required, and the PR says so.

Forgejo's `mergeable` is not a conflict flag: it is false while the conflict
check runs, on a check error, on a conflict, and for every work-in-progress
(`WIP:`) PR. So a draft's conflict state is unknown, and the collector calls a
non-draft a conflict only after two reads of the same head commit agree
(`conflict` on the pull; without it, one read decides).

The ETA is the critical path over the required jobs still to finish: a running
job ends at start + p50, a ready job at (when a slot frees, for BUSY) + p50, a
blocked job at the latest end of its needs (not before now) + p50. Unknown p50
→ no ETA. Only required jobs decide the state: a job branch protection does not
require can wait forever without holding the PR.
"""

from __future__ import annotations

import re
from fnmatch import fnmatchcase

DONE = ("success", "failure", "cancelled", "skipped")
FAILED = ("failure", "cancelled")
LIVE = ("running", "waiting", "blocked")
PASSED_STATUS = ("success", "skipped", "warning")
FAILED_STATUS = ("failure", "error")
WIP_PREFIXES = ("wip:", "[wip]")
# Events Forgejo names in an Actions status context: `<workflow> / <job> (<event>)`.
EVENTS = {"pull_request", "pull_request_target", "pull_request_review", "pull_request_review_comment",
          "pull_request_comment", "pull_request_sync", "push", "workflow_dispatch", "schedule", "release",
          "create", "delete", "issues", "issue_comment", "workflow_call", "registry_package"}
NO_RUN_GRACE = 600  # a head commit with no runs or statuses this long after the PR moved: nothing will run
GROUP_ORDER = ("attention", "ci", "ready")
STATE_GROUP = {
    "failed": "attention", "unsatisfiable": "attention", "offline": "attention", "conflict": "attention",
    "review": "attention", "missing": "attention", "unknown": "attention",
    "running": "ci", "no_checks": "ci", "ready": "ready", "draft_green": "ready",
}


def is_draft(pull: dict) -> bool:
    title = str(pull.get("title") or "").lstrip().lower()
    return bool(pull.get("draft")) or title.startswith(WIP_PREFIXES)


def owner(pull: dict) -> str:
    """Who drives the PR: the branch's prefix (`claude/…`, `codex/…`), else its author.

    A PR whose head is a pull ref (`refs/pull/1353/head`: a fork, or a deleted branch) has no prefix."""
    ref = str(pull.get("head_ref") or "")
    return ref.split("/", 1)[0] if "/" in ref and not ref.startswith("refs/") else (pull.get("author") or "")


def conflict_of(pull: dict):
    """True (a conflict), False (merges cleanly) or None (not known: a draft, or still being checked)."""
    if is_draft(pull):
        return None
    if "conflict" in pull:
        return pull["conflict"]
    mergeable = pull.get("mergeable")
    return None if mergeable is None else not mergeable


def branch_glob(pattern: str) -> re.Pattern:
    """A protection rule's branch glob as Forgejo reads it: `*` stops at `/`, `**` does not."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def rule_for(rules: list[dict] | None, branch: str) -> dict | None:
    """The protection rule Forgejo applies to `branch`: an exact name before a glob."""
    if not rules:
        return None
    for rule in rules:
        if (rule.get("rule_name") or rule.get("branch_name")) == branch:
            return rule
    for rule in rules:
        pattern = rule.get("rule_name") or rule.get("branch_name") or ""
        if pattern and branch_glob(pattern).match(branch):
            return rule
    return None


def head_runs(runs: list[dict], sha: str) -> list[dict]:
    """The newest run per (workflow, event) on the head commit, oldest first.

    A workflow triggered by both push and pull_request runs twice on one commit;
    those are two checks, and the older failing one must not hide behind the newer.
    """
    newest: dict[tuple, dict] = {}
    for run in runs:
        if sha and run.get("commit_sha") and run["commit_sha"] != sha:
            continue
        key = (run.get("workflow_id") or "", run.get("event") or "")
        if key not in newest or run["id"] > newest[key]["id"]:
            newest[key] = run
    return sorted(newest.values(), key=lambda run: run["id"])


def _context_job(pattern: str) -> str:
    """`main fast lane / Main promotion gate (pull_request)` -> `Main promotion gate`.

    Only an event in parentheses is stripped: `package (amd64)` is a matrix job's name."""
    tail = pattern.rsplit(" / ", 1)[-1]
    match = re.fullmatch(r"(.*) \(([a-z_]+)\)", tail)
    return match.group(1) if match and match.group(2) in EVENTS else tail


def _status_of(contexts: list[dict], pattern: str) -> str:
    """One required context's state: passed, failed, pending, or expected (no status yet)."""
    states = [status["status"] for status in contexts if fnmatchcase(status.get("context", ""), pattern)]
    if not states:
        return "expected"
    if any(state in FAILED_STATUS for state in states):
        return "failed"
    if all(state in PASSED_STATUS for state in states):
        return "passed"
    return "pending"


def build(pulls: list[dict], protections: dict, *, now: int, needs, tasks, p50, classes: dict,
          running: dict, live_jobs: dict | None = None, live_runs: dict | None = None) -> list[dict]:
    """Every open PR with its checks, stages, ETA, state and a sentence saying where it stands.

    `classes`: job id -> the classifier's waiting/blocked entry. `running`: job id
    -> the snapshot's running entry (runner, started, p50). `live_jobs` / `live_runs`:
    this poll's jobs and records of active runs, which replace the PR refresh's
    (taken up to 30 s earlier) for any head run that is still active.
    """
    from .explain import pr_sentence  # local: explain is the words layer over this module's data
    out = []
    for pull in pulls:
        try:
            pr = _pr(pull, protections, now, needs, tasks, p50, classes, running, live_jobs or {}, live_runs or {})
            pr["summary"] = pr_sentence(dict(pr, generated=now))
        except Exception as error:  # noqa: BLE001 - one odd PR must not take down the snapshot
            pr = dict(_identity(pull), state="unknown", group="attention", error=repr(error)[:200], runs=[],
                      counts={}, checks={}, eta=None, focus=None, draft=is_draft(pull), stages=0,
                      approvals={}, summary=f"could not be read: {error!r}"[:200])
        out.append(pr)
    out.sort(key=sort_key)
    return out


def sort_key(pr: dict):
    """Attention first, then CI soonest-green first, then ready; newest update first within a group."""
    group = GROUP_ORDER.index(pr["group"]) if pr.get("group") in GROUP_ORDER else 0
    eta = pr.get("eta")
    soonest = (eta if eta is not None else 10 ** 9) if pr.get("group") == "ci" else 0
    return (group, soonest, -(pr.get("updated_ts") or 0), pr.get("repo") or "", pr.get("number") or 0)


def slim(pr: dict) -> dict:
    """What the PR list draws: the strip and the headline. /api/pr has the rest."""
    keep_run = ("run_id", "index", "workflow", "event", "status", "started", "stopped", "stages")
    checks = {key: value for key, value in (pr.get("checks") or {}).items() if key != "required"}
    return dict(pr, checks=checks, runs=[
        dict({key: run.get(key) for key in keep_run},
             jobs=[dict({key: job.get(key) for key in ("job_id", "task_id", "name", "status", "stage")},
                        **({"needs": job["needs"]} if job["status"] == "blocked" and job.get("needs") else {}))
                   for job in run.get("jobs", [])])
        for run in pr.get("runs", [])])


def _identity(pull: dict) -> dict:
    from .fleet import iso_seconds  # local: fleet imports this module
    identity = {
        "repo": pull.get("repo"), "number": pull.get("number"), "title": pull.get("title") or "",
        "head_ref": pull.get("head_ref") or "", "base_ref": pull.get("base_ref") or "",
        "sha": pull.get("head_sha") or "", "author": pull.get("author") or "", "owner": owner(pull),
        "updated_ts": iso_seconds(pull.get("updated")), "created_ts": iso_seconds(pull.get("created")),
        "conflict": conflict_of(pull),
    }
    return identity


def _pr(pull, protections, now, needs, tasks, p50, classes, running, live_jobs, live_runs) -> dict:
    identity = _identity(pull)
    draft = is_draft(pull)
    rules = protections.get(pull.get("repo"))
    rule = rule_for(rules, identity["base_ref"])
    patterns = [p for p in (rule or {}).get("status_check_contexts") or [] if p] \
        if rule and rule.get("enable_status_check") else []
    required_names = {_context_job(p) for p in patterns}
    contexts = (pull.get("status") or {}).get("statuses") or []

    runs = []
    all_jobs = []
    for run in head_runs(pull.get("runs") or [], identity["sha"]):
        run = dict(run, **{k: v for k, v in (live_runs.get(run["id"]) or {}).items() if k in ("status", "stopped")})
        jobs = live_jobs.get(run["id"]) or (pull.get("jobs") or {}).get(run["id"]) or []
        entries = _jobs(run, jobs, needs, tasks, p50, classes, running, now)
        for entry in entries:
            entry["required"] = (any(fnmatchcase(entry["name"], name) for name in required_names)
                                 if patterns else True)
        all_jobs.extend(entries)
        runs.append({"run_id": run["id"], "index": run.get("index_in_repo"), "workflow": run.get("workflow_id"),
                     "status": run.get("status"), "event": run.get("event"), "title": run.get("title"),
                     "started": _iso(run.get("started")), "stopped": _iso(run.get("stopped")),
                     "stages": 1 + max((e["stage"] for e in entries), default=0), "jobs": entries})

    if patterns and not any(job["required"] for job in all_jobs):
        for job in all_jobs:  # the contexts name jobs this commit's runs do not: time them all
            job["required"] = True

    # -- required checks --------------------------------------------------------
    no_runs = not all_jobs and not contexts
    if patterns:
        required = [{"context": p, "state": _status_of(contexts, p)} for p in patterns]
        source = "branch protection"
    else:
        required = [{"context": job["name"], "state": _job_check(job["status"])} for job in all_jobs]
        source = "rule unreadable" if rules is None else "no required checks" if rule else "no rule for " + identity["base_ref"]
    passed = sum(item["state"] == "passed" for item in required)
    failed = [item for item in required if item["state"] == "failed"]
    green = bool(required) and passed == len(required)
    settled_empty = (no_runs and rules is not None and not patterns and identity["updated_ts"] is not None
                     and now - identity["updated_ts"] >= NO_RUN_GRACE)
    if settled_empty:  # readable rule, nothing required, and nothing ran: nothing stands in the way
        green = True
    checks = {"source": source, "required": required, "passed": passed, "total": len(required),
              "failed": len(failed), "green": green}

    # -- ETA over what is still to finish -----------------------------------------
    eta, critical, ends = _eta(all_jobs, now)
    for job in all_jobs:
        job["critical"] = job["job_id"] in critical
        job["est_end"] = ends.get(job["job_id"]) if job["status"] not in DONE else None

    # -- approvals -------------------------------------------------------------
    need_approvals = int((rule or {}).get("required_approvals") or 0)
    approvals = pull.get("approvals")

    # -- state -------------------------------------------------------------------
    # A required job is doomed when it failed, or when it has not run (blocked, or
    # skipped) and something it needs failed. A job that passed, or is running
    # (an `if: always()` gate), is judged by its own result.
    by_id = {job["job_id"]: job for job in all_jobs}
    culprit: dict[int, dict | None] = {}

    def failed_upstream(job_id, seen=()):
        if job_id in culprit:
            return culprit[job_id]
        job = by_id.get(job_id)
        found = None
        if job is not None and job_id not in seen:
            if job["status"] in FAILED:
                found = job
            elif job["status"] in ("blocked", "skipped", "waiting"):
                for need in job["needs"]:
                    found = failed_upstream(need, seen + (job_id,))
                    if found:
                        break
        culprit[job_id] = found
        return found

    required_jobs = [job for job in all_jobs if job["required"]]
    doomed = [failed_upstream(job["job_id"]) for job in required_jobs]
    doomed = [job for job in doomed if job]
    waiting_required = {job.get("class") for job in required_jobs if job["status"] == "waiting"}
    live = [job for job in all_jobs if job["status"] not in DONE]
    missing = [item["context"] for item in required if item["state"] == "expected"]
    focus = None
    if failed or doomed:
        state = "failed"
        focus = doomed[0] if doomed else None
    elif "unsatisfiable" in waiting_required:
        state, focus = "unsatisfiable", next(j for j in required_jobs if j.get("class") == "unsatisfiable")
    elif "offline_only" in waiting_required:
        state, focus = "offline", next(j for j in required_jobs if j.get("class") == "offline_only")
    elif identity["conflict"] is True:
        state = "conflict"
    elif green and need_approvals and approvals is not None and approvals < need_approvals:
        state = "review"
    elif green:
        state = "draft_green" if draft else "ready"
    elif no_runs:
        state = "no_checks"
    elif missing and not live:
        state = "missing"  # a required check whose workflow did not run on this commit never reports
    else:
        state = "running"
        focus = (next((j for j in live if j["critical"] and j["status"] in ("running", "waiting")), None)
                 or next((j for j in live if j["status"] in ("running", "waiting")), None)
                 or next((j for j in live if j["critical"]), None))
    counts = {}
    for job in all_jobs:
        counts[job["status"]] = counts.get(job["status"], 0) + 1
    return dict(identity, draft=draft, state=state, group=STATE_GROUP[state], runs=runs, checks=checks,
                counts=counts, jobs_total=len(all_jobs), eta=eta if state == "running" else None,
                focus=_focus(focus), missing=missing if state == "missing" else [],
                approvals={"required": need_approvals, "given": approvals},
                stages=max((run["stages"] for run in runs), default=0))


def _iso(value):
    from .fleet import iso_seconds
    return iso_seconds(value)


def _job_check(status: str) -> str:
    return "passed" if status in ("success", "skipped") else "failed" if status in FAILED else "pending"


def _jobs(run, jobs, needs, tasks, p50, classes, running, now) -> list[dict]:
    deps: dict[int, list[int]] = {}
    for job in jobs:
        found, _ = needs.resolve(run, jobs, job.get("needs") or [], job.get("name"))
        deps[job["id"]] = sorted({need["id"] for group in found.values() for need in group if need["id"] != job["id"]})
    stage: dict[int, int] = {}

    def depth(job_id, seen=()):
        if job_id in stage:
            return stage[job_id]
        if job_id in seen:  # a cycle in malformed data: stop, do not recurse forever
            return 0
        stage[job_id] = 1 + max((depth(n, seen + (job_id,)) for n in deps[job_id]), default=-1)
        return stage[job_id]

    entries = []
    for job in jobs:
        task = tasks.get(job.get("task_id")) if job.get("task_id") else None
        live = running.get(job["id"]) or {}
        verdict = classes.get(job["id"]) or {}
        started = live.get("started") or (task or {}).get("started")
        stopped = (task or {}).get("stopped") if job["status"] in DONE else None
        entries.append({
            "job_id": job["id"], "task_id": job.get("task_id") or None, "name": job["name"],
            "status": job["status"], "stage": depth(job["id"]), "needs": deps[job["id"]],
            "started": started, "stopped": stopped, "ready": verdict.get("ready") or (task or {}).get("ready"),
            "waiting_observed": verdict.get("waiting_observed"), "wait_from": verdict.get("wait_from"),
            "runner": live.get("runner") or (task or {}).get("runner"),
            "p50": live.get("p50") or p50(dict(job, repo=run.get("repo"))),
            "class": verdict.get("class"), "reason": verdict.get("reason"),
            "slot_eta": verdict.get("eta"), "flags": verdict.get("flags") or [],
        })
    return entries


def _eta(jobs: list[dict], now: int) -> tuple[int | None, set[int], dict]:
    """(seconds until every required job has finished, the job ids on the critical path,
    each job's estimated end where one could be worked out)."""
    by_id = {job["job_id"]: job for job in jobs}
    end: dict[int, int | None] = {}

    def finish(job_id, seen=()):
        if job_id in end:
            return end[job_id]
        job = by_id.get(job_id)
        if job is None or job_id in seen:
            return now
        status, p50 = job["status"], job.get("p50")
        if status in DONE:
            value = job.get("stopped") or now
        elif status == "running":
            value = max(now, job["started"] + p50) if job.get("started") and p50 else None
        elif status == "waiting":
            start = max(now, job.get("slot_eta") or now)
            value = start + p50 if p50 else None
        else:  # blocked: after its needs, and not before now
            ends = [finish(n, seen + (job_id,)) for n in job["needs"]]
            value = (max([now] + ends) + p50) if p50 and None not in ends else None
        end[job_id] = value
        return value

    for job in jobs:  # every job's estimate, for the timeline; the ETA reads only the required ones
        finish(job["job_id"])
    required = [job for job in jobs if job.get("required")]
    pending = [job for job in required if job["status"] not in DONE]
    if not pending:
        return (0 if required else None), set(), end
    ends = {job["job_id"]: end[job["job_id"]] for job in pending}
    if None in ends.values():
        return None, set(), end
    last = max(ends, key=lambda job_id: ends[job_id])
    path, cursor = set(), last
    while cursor is not None and cursor not in path:
        path.add(cursor)
        parents = [n for n in by_id[cursor]["needs"] if end.get(n) is not None]
        cursor = max(parents, key=lambda n: end[n]) if parents else None
    return max(0, ends[last] - now), path, end


def _focus(job: dict | None) -> dict | None:
    if not job:
        return None
    keep = ("job_id", "task_id", "name", "status", "runner", "started", "p50", "class", "reason", "slot_eta")
    return {key: job.get(key) for key in keep}
