"""Plain-words answers for agent sessions: `ci-fleet why` and `ci-fleet status`."""

from __future__ import annotations

CLASS_WORDS = {
    "blocked": "BLOCKED",
    "held": "HELD (concurrency)",
    "unsatisfiable": "UNSATISFIABLE",
    "offline_only": "OFFLINE ONLY",
    "busy": "BUSY",
    "not_picked_up": "NOT PICKED UP",
    "on_demand": "ON DEMAND",
    "queued": "QUEUED",
}


def duration(seconds) -> str:
    if seconds is None:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def short_repo(repo: str | None) -> str:
    return (repo or "").rsplit("/", 1)[-1]


def job_line(job: dict) -> str:
    where = " ".join(part for part in (short_repo(job.get("repo")), job.get("pr") or "") if part)
    head = f"{job['name']} · {where} run #{job.get('run_index')}"
    if "class" not in job:
        runner = job.get("runner") or "unplaced"
        bound = "≥ " if job.get("elapsed_exact") is False and job.get("elapsed") is not None else ""
        return f"RUNNING  {head} · on {runner} · {bound}{duration(job.get('elapsed'))}" + (
            f" (p50 {duration(job['p50'])})" if job.get("p50") else "")
    bound = "≥ " if job.get("waiting_observed") is not None else "" if job.get("wait_exact", job.get("ready_exact", True)) else "≤ "
    words = [f"{CLASS_WORDS[job['class']]:<15} {head} · waited {bound}{duration(job.get('waited'))}",
             f"  why: {job['reason']}"]
    for note in job.get("notes", []):
        words.append(f"  note: {note}")
    for item in job.get("closest", []):
        words.append(f"  closest: {item['runner']} lacks {', '.join(item['missing'])}")
    for item in job.get("offline", []):
        words.append(f"  offline: {item['runner']} — {item['reason']}")
    for item in job.get("busy", []):
        words.append(f"  busy: {item['runner']} running {item.get('job')}")
    return "\n".join(words)


def same_repo(job_repo: str | None, asked: str) -> bool:
    """`plurx` or `example/api` names the job's repository."""
    return bool(job_repo) and asked.strip("/") in (job_repo, short_repo(job_repo))


def why(snapshot: dict, *, pr: str | None = None, run: int | None = None, task: int | None = None,
        repo: str | None = None) -> str:
    """Jobs matching every filter given. PR and run numbers are per repository, so
    with several repositories watched, `repo` tells PR 12 of one from PR 12 of another."""
    jobs = snapshot["jobs"]
    selected = []
    for job in jobs["waiting"] + jobs["blocked"] + jobs["running"]:
        if repo and not same_repo(job.get("repo"), repo):
            continue
        if pr and (job.get("pr") or "").lstrip("#") != str(pr).lstrip("#"):
            continue
        if run and run not in (job.get("run_index"), job.get("run_id")):
            continue
        if task and job.get("task_id") != task:
            continue
        selected.append(job)
    if not selected:
        return "nothing running, waiting or blocked matches"
    return "\n".join(job_line(job) for job in selected)


def status(snapshot: dict) -> str:
    counts = snapshot["counts"]
    lines = [
        f"runners {counts['online']}/{counts['registered']} online · {counts['busy']} busy · "
        f"jobs {counts['running']} running, {counts['waiting']} waiting, {counts['blocked']} blocked · "
        f"oldest wait {duration(snapshot['oldest_wait'])}",
    ]
    for alert in snapshot["alerts"]:
        if alert["kind"] == "unsatisfiable":
            lines.append(f"CRITICAL {alert['count']} job(s) can never start: no runner carries {', '.join(alert['labels'])}")
        elif alert["kind"] == "unsatisfiable_pool":
            lines.append(f"CRITICAL workflows request pool {alert['pool']}, which no registered runner carries")
        elif alert["kind"] == "pool_offline":
            lines.append(f"WARNING pool {alert['pool']} has 0 of {alert['registered']} runners online")
        elif alert["kind"] == "pool_degraded":
            lines.append(f"WARNING pool {alert['pool']} has {alert['online']} of {alert['registered']} online")
    for job in snapshot["jobs"]["waiting"]:
        lines.append(job_line(job))
    return "\n".join(lines)


def drift(snapshot: dict) -> str:
    if not snapshot["drift"]:
        return "roster and live fleet agree"
    lines = []
    for finding in snapshot["drift"]:
        lines.append(f"{finding['severity'].upper():<8} {finding['title']}")
        reasons = finding.get("reasons") or {}
        for runner in finding.get("runners", []):
            if isinstance(runner, str):
                lines.append(f"  {runner}" + (f": {reasons[runner]}" if reasons.get(runner) else ""))
            else:
                parts = [f"roster only: {', '.join(runner['roster_only'])}" if runner.get("roster_only") else "",
                         f"registered only: {', '.join(runner['live_only'])}" if runner.get("live_only") else ""]
                lines.append(f"  {runner.get('runner')}: " + "; ".join(part for part in parts if part))
        lines.extend(f"  {entry}" for entry in finding.get("contributors", []))
        lines.extend(f"  {entry}" for entry in finding.get("profiles", []))
        for entry in finding.get("activity", []):
            lines.append("  " + activity_line(entry, snapshot["generated"]))
        if finding["kind"] == "activity_coverage":
            lines.extend(f"  {row['host']}: {row['reason']}" for row in finding["hosts"])
            if finding["ledger"] != "available":
                lines.append("  claims ledger: unavailable")
        lines.append(f"  fix: {finding['fix']}")
    return "\n".join(lines)


def size(value) -> str:
    return f"{value / (1 << 30):.1f}G" if value is not None else "?"


def activity_line(entry: dict, now: int) -> str:
    """One activity entry: who, where, how much, since when, and the CI jobs it competes with."""
    who = entry.get("user") or "unknown user"
    what = f"{entry['kind']} {entry.get('name', '')}".strip()
    if entry["kind"] == "session":
        what = (f"{'interactive' if entry.get('interactive') else 'non-interactive'} "
                f"{'login' if entry.get('remote', True) else 'local login'} {who}")
        if entry.get("source"):
            what += f" from {entry['source']}"
        key = (entry.get("access") or {}).get("key")
        if key:
            what += {"shared": " with the shared deploy key, not brokered", "grant": " with a brokered certificate",
                     "break_glass": " with the break-glass key",
                     "certificate": " with another CA's certificate"}.get(key, " with a key that is not the fleet's")
    elif entry.get("user"):
        what += f" ({who})"
    parts = [f"{entry['host']}: {what}"]
    if entry.get("since"):
        parts.append(f"started {duration(now - entry['since'])} ago")
    if entry.get("unattributed_since") is not None:
        parts.append(f"unclaimed {duration(now - entry['unattributed_since'])}")
    parts.append(f"cpu {entry['cpu']:.1f}" if entry.get("cpu") is not None else "cpu ?")
    parts.append(f"mem {size(entry.get('memory'))}")
    if entry.get("command"):
        parts.append(f"`{entry['command']}`")
    for owner in entry.get("attributed_to", []):
        parts.append(f"{owner['kind']} {owner.get('id') or owner.get('job_id')}"
                     + (f" by {owner['holder'].get('login')}" if isinstance(owner.get("holder"), dict) else ""))
    competing = entry.get("competing") or []
    if competing:
        running = [job for job in competing if job["state"] == "running"]
        slowed = sum(1 for job in running if job.get("slowed"))
        waiting = len(competing) - len(running)
        parts.append(f"competes with {len(running)} running" + (f" ({slowed} slowed)" if slowed else "")
                     + (f", {waiting} waiting" if waiting else ""))
    return "; ".join(parts)


def activity(snapshot: dict) -> str:
    """The whole activity view: unattributed, attributed, the claims' use, and coverage."""
    view = snapshot.get("activity") or {}
    now = snapshot["generated"]
    lines = [f"claims ledger: {view.get('ledger', 'unavailable')}"]
    for title, key in (("UNCLAIMED", "unattributed"), ("ATTRIBUTED", "attributed")):
        entries = view.get(key) or []
        lines.append(f"{title} ({len(entries)})")
        lines.extend("  " + activity_line(entry, now) for entry in entries)
    claims = view.get("claims") or []
    lines.append(f"CLAIMS ON HOSTS ({len(claims)})")
    for claim in claims:
        holder = claim.get("holder") if isinstance(claim.get("holder"), dict) else {}
        state = {"in_use": "claimed and in use", "idle": "claimed but idle", "unknown": "claimed, use unknown"}
        lines.append(f"  {claim['host']}: {claim.get('kind')} {claim.get('id')} by {holder.get('login', '?')}: "
                     f"{state.get(claim['state'], claim['state'])}")
    lines.append("COVERAGE")
    lines.extend(f"  {row['host']}: {row['reason']}" for row in view.get("hosts") or [])
    return "\n".join(lines)


PR_WORDS = {
    "failed": "FAILED", "unsatisfiable": "CAN'T RUN", "offline": "OFFLINE", "conflict": "CONFLICT",
    "review": "NEEDS REVIEW", "running": "IN CI", "no_checks": "NO CHECKS", "ready": "MERGEABLE",
    "draft_green": "GREEN, DRAFT", "missing": "MISSING CHECK", "unknown": "UNKNOWN",
}
PR_GROUPS = (("attention", "NEEDS ATTENTION — will not reach mergeable on its own"),
             ("ci", "IN CI — soonest green first"), ("ready", "GREEN"))


def pr_sentence(pr: dict) -> str:
    """Where one PR stands, in one line of words: what is happening or what is stuck."""
    focus = pr.get("focus") or {}
    checks = pr.get("checks") or {}
    name = focus.get("name") or "a required job"
    state = pr.get("state")
    if state == "failed":
        failed = [item["context"] for item in checks.get("required", []) if item["state"] == "failed"]
        if focus.get("status") == "cancelled":
            return f"{name} was cancelled — re-run the run, or push"
        return f"{name if focus else (failed[0] if failed else 'a required check')} failed — the PR needs a fix pushed"
    if state in ("unsatisfiable", "offline"):
        return f"{name} cannot start: {focus.get('reason') or 'no eligible runner'}"
    if state == "conflict":
        return f"conflicts with {pr.get('base_ref') or 'its base'}; nothing more runs until the branch is updated"
    if state == "review":
        approvals = pr.get("approvals") or {}
        return f"checks green; {approvals.get('given') or 0} of {approvals.get('required')} required approvals"
    if state in ("ready", "draft_green") and not checks.get("total"):
        return "no checks required and none ran on this commit" + ("; still a draft (WIP:)" if state == "draft_green" else "")
    if state == "missing":
        names = ", ".join(f"“{c}”" for c in pr.get("missing") or [])
        return f"required {names} never reported: its workflow did not run on this commit"
    every = "the required check" if checks.get("total") == 1 else f"all {checks.get('total')} required checks"
    if state == "ready":
        return f"{every} passed on {pr.get('sha', '')[:7]}; merges cleanly"
    if state == "draft_green":
        return f"{every} passed; still a draft (WIP:)"
    if state == "no_checks":
        return "no runs or statuses on the head commit yet"
    if state == "unknown":
        return f"could not be read: {pr.get('error', '')}"
    if not focus:
        return f"{checks.get('passed', 0)} of {checks.get('total', 0)} required checks passed"
    if focus.get("status") == "running":
        p50 = f" of ~{duration(focus['p50'])}" if focus.get("p50") else ""
        elapsed = (pr.get("generated") or 0) - focus["started"] if focus.get("started") and pr.get("generated") else None
        return f"{name} running on {focus.get('runner') or 'a runner'}" + (
            f" · {duration(elapsed)}{p50}" if elapsed is not None else "")
    if focus.get("status") == "waiting":
        return f"{name} waiting — {CLASS_WORDS.get(focus.get('class'), focus.get('class') or 'queued')}: {focus.get('reason') or ''}".rstrip(": ")
    return f"next: {name}"


def prs(snapshot: dict, *, repo: str | None = None) -> str:
    """`ci-fleet prs`: every open PR, grouped by how far it is from mergeable."""
    pulls = [dict(pr, generated=snapshot.get("generated")) for pr in snapshot.get("prs", [])
             if not repo or same_repo(pr.get("repo"), repo)]
    if not pulls:
        return "No open pull requests" + (f" in {repo}." if repo else " in the watched repositories.")
    attention = sum(pr["group"] == "attention" for pr in pulls)
    lines = [f"{len(pulls)} open PR{'s' if len(pulls) != 1 else ''} · {attention} need{'s' if attention == 1 else ''} attention"]
    for group, title in PR_GROUPS:
        members = [pr for pr in pulls if pr.get("group") == group]
        if not members:
            continue
        lines += ["", title]
        for pr in members:
            checks = pr.get("checks") or {}
            eta = f" ~{duration(pr['eta'])}" if pr.get("eta") is not None else ""
            head = f"{short_repo(pr.get('repo'))} #{pr.get('number')}"
            tags = " · draft" if pr.get("draft") and pr.get("state") != "draft_green" else ""
            lines.append(f"  {head:<16} {PR_WORDS.get(pr.get('state'), pr.get('state', '')).ljust(13)}{eta:<7} "
                         f"{checks.get('passed', 0)}/{checks.get('total', 0)} · {pr.get('summary') or pr_sentence(pr)}{tags}")
            lines.append(f"  {'':<16} {pr.get('title', '')[:90]} · {pr.get('head_ref')} · owner {pr.get('owner')}")
    return "\n".join(lines)


def operations(view: dict) -> str:
    """Read-only committed inbox; uncertainty is visible even with no incidents."""
    lines = [f"operations: {view['total']} open incidents · observation {view.get('observation_id') or 'unavailable'}"]
    if view.get("observation_stale"):
        lines.append("UNKNOWN: committed observation is stale or absent")
    if view.get("detector_error"):
        lines.append("INCOMPLETE: detector error " + view["detector_error"])
    if not view.get("coverage", {}).get("complete", False):
        lines.append("INCOMPLETE: source/detector coverage")
    if view.get("pending_journal_events"):
        lines.append(f"INCOMPLETE: {view['pending_journal_events']} journal facts await publication")
    for item in view["incidents"]:
        lines.append(f"{item['incident_id']} {item['severity']} {item['kind']} · {item['evidence_quality']} · "
                     f"{item['scope'].get('repo', 'fleet')}")
    if view.get("truncated") or view.get("sources_truncated"):
        lines.append("TRUNCATED: use the incident list/API for remaining records")
    if view.get("storage", {}).get("warning"):
        lines.append("WARNING: operations storage at or above 75%")
    return "\n".join(lines)


def journal(view: dict) -> str:
    lines = [f"journal: frozen through sequence {view['frozen_max_seq']} · oldest retained {view['oldest_available_seq']}"]
    if not view.get("journal_complete", False):
        lines.append(f"INCOMPLETE: {view.get('pending_journal_events', 0)} facts await publication")
    for event in view["events"]:
        lines.append(f"{event['seq']} {event['kind']} · action {event.get('action_id') or '—'} · "
                     f"{event.get('source_kind')} · {event.get('actor') or '—'}")
    if view.get("next_cursor"):
        lines.append("TRUNCATED: more history; pass --cursor " + view["next_cursor"])
    return "\n".join(lines)
