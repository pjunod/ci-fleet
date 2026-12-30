"""What needs a person now: one reduction of state the collector already holds.

``reduce`` is pure: it takes the fleet snapshot, the Operations view, the
controller inbox and the unresolved control actions, and returns the triage
read model served at ``GET /api/attention``. It does no I/O and decides
nothing the sources have not decided: an incident is one the Operations
reducer opened, a request is one the inbox holds pending, an action is one the
journal still calls potentially active. What it adds is selection, grouping,
order and the sentences every client shows, so the console, the CLI, the
mobile apps and the notifier agree on what "needs you" means.

Text fields are plain sentences. An identifier a client should set in a
monospaced face is wrapped in backticks; there is no other markup.

A source that could not be read is named in ``unavailable`` and its counts are
``None``: an empty list is never a healthy verdict for a source that was not
read.
"""
from __future__ import annotations

from .fleet import pool_name

SCHEMA = 1
JOB_LIMIT = 25

# Waiting classes nothing will clear without a person; the others clear on their own.
NEEDS_PERSON = frozenset({"unsatisfiable", "offline_only", "not_picked_up"})
# Most actionable first: what a person must fix, what clears on its own, what only follows other jobs.
CLASS_DISPLAY = ("unsatisfiable", "offline_only", "not_picked_up", "busy", "on_demand", "queued", "blocked", "held")
CLASS_TONE = {"unsatisfiable": "orange", "offline_only": "orange", "not_picked_up": "orange",
              "busy": "blue", "queued": "blue", "on_demand": "blue", "blocked": "neutral", "held": "neutral"}
CLASS_GLYPH = {"unsatisfiable": "diamond", "offline_only": "diamond", "not_picked_up": "triangle",
               "busy": "ring", "queued": "ring", "on_demand": "ring", "blocked": "pause", "held": "pause"}

# Incident kinds that ask for a person, in the order they are shown. Saturation clears on its
# own and single-host coverage is advice; both stay in Operations and are counted in ``other``.
SELECTOR_KINDS = ("selector_unsatisfiable", "pool_offline", "pickup_unobserved")
RANK = {"selector_unsatisfiable": 0, "pool_offline": 1, "pickup_unobserved": 2,
        # The three safety stops: automation that stopped itself and stays stopped until a person looks.
        "safety_hold": 2.5, "recovery_breaker": 2.5, "spend_stop": 2.5, "lane_trip": 2.5,
        "request": 3, "agent_silent": 4, "unclaimed_activity": 5, "incident": 6, "push": 7, "caveat": 8}
# Seconds an item must have stood before it is worth interrupting someone (``notify``).
HOLD = {"selector_unsatisfiable": 120, "pool_offline": 300, "pickup_unobserved": 300, "request": 0,
        "agent_silent": 120, "unclaimed_activity": 0, "incident": 0,
        "safety_hold": 120, "recovery_breaker": 120, "spend_stop": 0, "lane_trip": 120}
# What ``unavailable`` calls the source an item is read from, by kind; every other kind is Operations'. An item
# missing while its source was not read has not cleared (cifleet/notifier.py).
SOURCE = {"request": "coordination", "safety_hold": "supervisor", "recovery_breaker": "supervisor",
          "spend_stop": "overflow", "lane_trip": "lane"}
TIME_SENSITIVE = frozenset({"selector_unsatisfiable", "pool_offline"})

# Journal transports that carry a control on a runner, VM or run (the rest are coordination records).
CONTROL_TRANSPORTS = ("legacy_volatile", "forge_request", "guarded_v2")
VERB = {"drain": "Drain", "resume": "Resume", "start_vm": "Start VM", "cancel_run": "Cancel run",
        "delete_runner": "Delete runner"}
UNCONFIRMED = {"drain": "not confirmed stopped", "resume": "not confirmed resumed",
               "start_vm": "boot requested, runner not observed online"}
CONFIRMED = {"drain": "Confirmed stopped", "resume": "Confirmed resumed", "start_vm": "Runner online",
             "cancel_run": "Run cancelled", "delete_runner": "Registration deleted"}
# Journal states (cifleet/operations_journal.py) by what a person waiting on the action is told.
WAITING_STATES = ("requested", "queued_volatile", "issued")
OFFERED_STATES = ("offered_unacknowledged", "offered", "received", "claimed")
REPORTED_STATES = ("agent_reported", "owner_reported", "forge_request_returned")


def span(seconds, precise: bool = False) -> str:
    """``14 min``, ``2 min 12 s`` (precise), ``1 h 12 min``: the durations the sentences use."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes, rest = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {rest} s" if precise and rest else f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def short_action(action_id: str) -> str:
    return "a-" + str(action_id)[:6]


def _offline_phrase(reason: str) -> str:
    """A runner's offline reason as the end of a sentence about it."""
    reason = (reason or "").strip()
    if reason.startswith("VM "):
        return "its VM is " + reason[3:]
    if reason == "paused" or reason.startswith("paused by"):
        return "it is " + reason
    return "it is offline: " + reason if reason else "it is offline"


def _eligible(snapshot: dict, labels, repo=None) -> list[dict]:
    wanted = set(labels or ())
    return [runner for runner in snapshot.get("runners") or ()
            if wanted <= set(runner.get("labels") or ())
            and (runner.get("scope") != "repo" or not repo or runner.get("scope_repo") == repo)]


def _names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def why(job: dict, runners: dict[str, dict], now: int, *, ahead: int = 0, overflow: str = "") -> str:
    """One sentence for why a job waits, from its verdict (cifleet.fleet.classify) and the runners it names.

    ``ahead`` is how many jobs on the same pool became ready before it; ``overflow`` is the scaler's
    own sentence for the job when its status is live (cifleet.overflow_view.job_hint)."""
    kind = job.get("class")
    eligible = job.get("eligible") or []
    if kind == "offline_only":
        offline = job.get("offline") or []
        if len(offline) == 1:
            name = offline[0].get("runner")
            reason = (offline[0].get("reason") or "").strip()
            alias = (runners.get(name) or {}).get("alias")
            place = f" ({alias})" if alias and alias != name else ""
            state = "paused" if reason == "paused" or reason.startswith("paused by") else "offline"
            cause = "" if not reason or reason == "paused" else f": {reason[0].upper()}{reason[1:]}"
            return f"Only runner {name}{place} is {state}{cause}."
        return f"All {len(eligible) or len(offline)} eligible runners are offline or paused."
    if kind == "busy":
        usable = [n for n in eligible if (runners.get(n) or {}).get("online") and not (runners.get(n) or {}).get("paused")]
        count = len(usable) or len(eligible)
        text = (f"{usable[0]} is at capacity." if count == 1 and usable
                else f"{_names(usable)} are at capacity." if 1 < len(usable) <= 3
                else f"All {count} usable runners are at capacity.")
        eta = job.get("eta")
        if eta:
            text += (f" Free in about {span(eta - now)} (p50)." if eta > now
                     else " The running job is past its usual time (p50).")
        if ahead:
            text += f" Behind {plural(ahead, 'job')} on the pool."
        if overflow:
            text += " " + overflow[:1].upper() + overflow[1:] + ("" if overflow.endswith(".") else ".")
        return text
    if kind == "blocked":
        reason = job.get("reason") or ""
        if reason.startswith("waiting for "):
            return f"Needs {reason.removeprefix('waiting for ')}. Nothing to do; it follows its needs."
        return reason[:1].upper() + reason[1:] + "."
    if kind == "unsatisfiable":
        missing = job.get("missing_labels") or []
        return ("No registered runner carries " + ", ".join(missing) + "." if missing
                else "No registered runner has all its labels.")
    if kind == "not_picked_up":
        idle = job.get("idle") or []
        return (f"{idle[0]} is idle but has not taken it." if len(idle) == 1
                else f"{len(idle)} eligible runners are idle but have not taken it.")
    reason = (job.get("reason") or "").strip()
    return reason[:1].upper() + reason[1:] + ("" if reason.endswith(".") or not reason else ".")


def _turn(job: dict) -> str | None:
    """The eligible runner that starts by itself once its host's VMs have finished, for a job no runner is
    online for; None without one."""
    if job.get("class") != "offline_only":
        return None
    return next((entry.get("runner") for entry in job.get("offline") or ()
                 if entry.get("turn") is True), None)


def explain(job: dict, same_cause: int = 1) -> tuple[str, str]:
    """What the verdict means and what to do about it: the two sentences the waiting-job screen leads and ends with.

    ``same_cause`` is how many waiting jobs the same offline pool holds, this one included."""
    kind = job.get("class")
    if _turn(job):
        return (f"`{_turn(job)}` starts as soon as the test VMs on its host have finished, and can then take this job.",
                "Nothing to do; it clears on its own.")
    if kind == "offline_only":
        offline = job.get("offline") or []
        reason = (offline[0].get("reason") or "").strip() if len(offline) == 1 else ""
        paused = reason == "paused" or reason.startswith("paused by")
        shared = (f" The same cause holds {same_cause} jobs; the incident tracks all of them." if same_cause > 1 else "")
        if len(offline) == 1:
            name = offline[0].get("runner")
            if paused:
                return (f"An eligible runner exists, but it is paused. Nothing will pick this job up until `{name}` "
                        "is resumed.", "Resume the runner when its maintenance is done." + shared)
            return (f"An eligible runner exists, but it is offline. Nothing will pick this job up until `{name}` is back.",
                    ("Start the VM, or repair the runner." if reason.startswith("VM ") else "Repair the runner.") + shared)
        return ("Every eligible runner is offline or paused. Nothing will pick this job up until one is back.",
                "Bring one of its runners back." + shared)
    if kind == "busy":
        return ("Every usable runner for this job is busy. It starts when one is free.",
                "Nothing to do; it clears on its own.")
    if kind == "blocked":
        return ("It waits for the jobs it needs, and becomes ready when they pass.", "Nothing to do; it follows its needs.")
    if kind == "unsatisfiable":
        return ("No registered runner can take this job. It waits until one carries its labels.",
                "Register a runner with these labels, or change what the job asks for.")
    if kind == "not_picked_up":
        return ("An eligible runner is idle but has not taken this job.",
                "Look at that runner: it is online and is not taking work.")
    reason = (job.get("reason") or "").strip()
    return (reason[:1].upper() + reason[1:] + ("" if reason.endswith(".") or not reason else "."), "")


def _job(job: dict, runners: dict, now: int, *, ahead: int = 0, overflow: str = "", same_cause: int = 1) -> dict:
    kind = job.get("class") or "queued"
    headline, advice = explain(job, same_cause)
    return {"job_id": job.get("job_id"), "run_id": job.get("run_id"), "name": job.get("name"),
            "repo": job.get("repo"), "pr": job.get("pr"), "pool": job.get("pool"),
            "class": kind, "label": kind.replace("_", " "), "tone": CLASS_TONE.get(kind, "neutral"),
            "glyph": CLASS_GLYPH.get(kind, "ring"), "needs_person": kind in NEEDS_PERSON and not _turn(job),
            # The instant it became ready, not a duration: the body then changes only when a fact does.
            "since": job.get("wait_from"),
            "why": why(job, runners, now, ahead=ahead, overflow=overflow),
            "headline": headline, "advice": advice}


def _waiting(snapshot: dict, now: int) -> dict:
    jobs_view = snapshot.get("jobs") or {}
    jobs = list(jobs_view.get("waiting") or ()) + list(jobs_view.get("blocked") or ())
    runners = {runner["name"]: runner for runner in snapshot.get("runners") or ()}
    counts: dict[str, int] = {}
    for job in jobs:
        counts[job.get("class") or "queued"] = counts.get(job.get("class") or "queued", 0) + 1
    rank = lambda kind: CLASS_DISPLAY.index(kind) if kind in CLASS_DISPLAY else len(CLASS_DISPLAY)
    group = lambda kind: 0 if kind in NEEDS_PERSON else 2 if kind in ("blocked", "held") else 1
    order = sorted(counts, key=rank)
    # A busy job's place: the jobs on its pool that became ready before it.
    lines: dict[str, list] = {}
    for job in sorted((j for j in jobs if j.get("class") == "busy"),
                      key=lambda j: (j.get("wait_from") if j.get("wait_from") is not None else now, j.get("job_id") or 0)):
        lines.setdefault(job.get("pool"), []).append(job.get("job_id"))
    held: dict[str, int] = {}
    for job in jobs:
        if job.get("class") == "offline_only":
            held[job.get("pool")] = held.get(job.get("pool"), 0) + 1
    scaler = snapshot.get("overflow") or {}
    hints = (scaler.get("jobs") or {}) if scaler.get("live") else {}

    def row(job):
        line = lines.get(job.get("pool")) or []
        busy = job.get("class") == "busy"
        return _job(job, runners, now, ahead=line.index(job.get("job_id")) if job.get("job_id") in line else 0,
                    overflow=(hints.get(str(job.get("job_id"))) or {}).get("text") or "" if busy else "",
                    same_cause=held.get(job.get("pool"), 1))

    rows = sorted((row(job) for job in jobs),
                  key=lambda row: (group(row["class"]), row["since"] if row["since"] is not None else now,
                                   row["job_id"] or 0))
    return {"total": len(jobs), "needs_person": sum(row["needs_person"] for row in rows),
            "by_class": [{"class": kind, "label": kind.replace("_", " "), "count": counts[kind],
                          "tone": CLASS_TONE.get(kind, "neutral")} for kind in order],
            "jobs": rows[:JOB_LIMIT], "truncated": len(rows) > JOB_LIMIT}


def _item(kind, ident, since, now, *, severity, glyph, tone, title, detail, route, incidents=(), quality="fresh",
          pool=None, job_ids=(), control=None, headline=None, push=None):
    """``pool`` and ``job_ids`` tie a selector item to the waiting jobs it holds; ``control`` is the one
    control its owner offers that would clear it. ``headline`` is the item as a statement of what is
    wrong, for the screen about it alone; the title is its name in a list."""
    since = since if type(since) is int else None
    target = {"route": route, "id": ident}
    title_plain, detail_plain = title.replace("`", ""), detail.replace("`", "")
    # What a notification about the item says (cifleet/notifier.py sends it as it stands): a title, a body
    # and where its buttons lead. A notification only opens a screen; nothing is decided from it.
    push = {"title": title_plain, "body": detail_plain, "category": "incident" if route == "incident" else route,
            "target": target, "why": None} | (push or {})
    return {"push": push, "pool": pool, "job_ids": list(job_ids), "control": control, "headline": headline or title,
            "id": ident, "kind": kind, "severity": severity, "glyph": glyph, "tone": tone, "title": title,
            "detail": detail, "since": since, "quality": quality,
            "notify": since is not None and now - since >= HOLD.get(kind, 0),
            "interruption": "time_sensitive" if kind in TIME_SENSITIVE else "normal",
            "target": target, "incident_ids": list(incidents)}


def _selector_items(incidents: list[dict], snapshot: dict, now: int, ready_plans=frozenset()) -> list[dict]:
    """One item per pool and kind. The reducer opens a selector incident per repository; a person fixes the pool."""
    groups: dict[tuple, list[dict]] = {}
    for incident in incidents:
        labels = tuple((incident.get("resource") or {}).get("labels") or ())
        groups.setdefault((incident["kind"], labels), []).append(incident)
    items = []
    for (kind, labels), members in groups.items():
        members.sort(key=lambda i: (i.get("first_seen_at") or 0, i["incident_id"]))
        jobs, ready, ready_at = set(), [], {}
        for incident in members:
            impact = incident.get("impact") or {}
            jobs.update(tuple(job) for job in impact.get("jobs") or ())
            ready += [at for at in (impact.get("ready_since") or {}).values() if type(at) is int]
            for key, at in (impact.get("ready_since") or {}).items():
                tail = str(key).rsplit(":", 1)[-1]
                if type(at) is int and tail.isdigit():
                    ready_at[int(tail)] = at
        since = members[0].get("first_seen_at")
        oldest = min(ready, default=since)
        waiting = (f"{plural(len(jobs), 'job')} waiting {span(now - oldest)}." if jobs and type(oldest) is int
                   else f"{plural(len(jobs), 'job')} waiting." if jobs else "No job is waiting on it now.")
        pool = pool_name(labels)
        control = None
        job_ids = sorted(job[2] for job in jobs if len(job) == 3)
        if kind == "pool_offline":
            title = f"Offline pool `{pool}`"
            eligible = _eligible(snapshot, labels)
            if len(eligible) == 1:
                runner = eligible[0]
                control = _start_control(runner, snapshot)
                cause = (f" `{runner['name']}` on {runner.get('alias') or runner.get('host')} is the only runner and "
                         f"{_offline_phrase(runner.get('offline_reason'))}.")
                reason = (runner.get("offline_reason") or "").strip()
                brief = (f" {runner['name']} on {runner.get('alias') or runner.get('host')} is "
                         f"{reason[3:] if reason.startswith('VM ') else 'paused' if reason.startswith('paused') else 'offline'}.")
            else:
                cause = brief = f" None of its {len(eligible)} runners is online." if eligible else ""
            if any(incident["incident_id"] in ready_plans for incident in members):
                brief += " A guarded start plan is ready."
            push = {"title": f"Offline pool: {pool}", "body": waiting + brief}
        elif kind == "selector_unsatisfiable":
            title, cause = f"No runner can take `{pool}`", " No registered runner carries these labels."
            push = {"title": f"No runner can take {pool}"}
        else:
            title, cause = f"Jobs not picked up on `{pool}`", " An eligible runner is idle but has not taken them."
            push = {"title": f"Jobs not picked up: {pool}"}
        if job_ids:  # "Why waiting" opens the job that has waited longest
            first = min(job_ids, key=lambda job_id: (ready_at.get(job_id, now), job_id))
            push |= {"category": "incident_waiting", "why": {"route": "job", "id": str(first)}}
        qualities = {incident.get("evidence_quality") for incident in members}
        items.append(_item(kind, members[0]["incident_id"], since, now,
                           severity="blocking" if kind == "selector_unsatisfiable" else "warn",
                           glyph="diamond", tone="orange", title=title, detail=waiting + cause, route="incident",
                           incidents=[incident["incident_id"] for incident in members],
                           pool=pool, job_ids=job_ids, control=control, push=push,
                           headline=f"No runner online for `{pool}`" if kind == "pool_offline" else None,
                           quality="fresh" if qualities == {"fresh"} else "stale" if "stale" in qualities else "unknown"))
    return items


def _start_control(runner: dict, snapshot: dict) -> dict | None:
    """The control that would bring a pool's only runner back, when its owner offers one: start its stopped VM."""
    vm = runner.get("vm")
    for host in snapshot.get("hosts") or ():
        if host.get("alias") != runner.get("alias"):
            continue
        for guest in host.get("vms") or ():
            if vm and guest.get("name") == vm and "start_vm" in (guest.get("controls") or ()):
                return {"action": "start_vm", "target": vm, "runner": runner["name"],
                        "title": f"Start VM {runner['name']}"}
    return None


def _incident_items(operations: dict, snapshot: dict, now: int, ready_plans=frozenset()) -> tuple[list[dict], int]:
    incidents = operations.get("incidents") or []
    items = _selector_items([i for i in incidents if i.get("kind") in SELECTOR_KINDS], snapshot, now, ready_plans)
    other = 0
    agents = snapshot.get("agents") or {}
    for incident in incidents:
        kind, resource, evidence = incident.get("kind"), incident.get("resource") or {}, incident.get("evidence") or {}
        common = dict(incidents=[incident["incident_id"]], quality=incident.get("evidence_quality") or "unknown",
                      route="incident")
        if kind in SELECTOR_KINDS:
            continue
        if kind == "agent_silent":
            agent = resource.get("agent") or resource.get("subject")
            host = (agents.get(agent) or {}).get("host") or agent
            last = evidence.get("last_received_at")
            said = f"Last report {span(now - last, precise=True)} ago." if type(last) is int else "It has not reported."
            items.append(_item(kind, incident["incident_id"], incident.get("first_seen_at"), now, severity="warn",
                               glyph="triangle", tone="orange", title=f"Agent silent on {host}",
                               detail=f"{said} Controls on {host} are refused until it reports.", **common))
        elif kind == "unclaimed_activity" and evidence.get("opened_by") == "contended":
            since = evidence.get("unattributed_since")
            what = resource.get("name") or resource.get("kind") or "activity"
            lasted = f" for {span(now - since)}" if type(since) is int else ""
            items.append(_item(kind, incident["incident_id"], incident.get("first_seen_at"), now, severity="warn",
                               glyph="triangle", tone="orange", title=f"Unclaimed activity on {resource.get('host')}",
                               detail=f"`{what}` matches no CI job and no claim{lasted}, and a CI job on that host "
                                      "is waiting or slowed.", **common))
        elif incident.get("severity") == "blocking":
            items.append(_item("incident", incident["incident_id"], incident.get("first_seen_at"), now,
                               severity="blocking", glyph="diamond", tone="orange",
                               title=str(kind).replace("_", " ").capitalize(),
                               detail=f"Open {span(now - (incident.get('first_seen_at') or now))}. See Operations.",
                               **common))
        else:
            other += 1
    return items, other


def _request_items(inbox: dict, now: int) -> list[dict]:
    """Pending requests. With no live controller only a person can decide one, and nobody else will before it
    expires unanswered, so it is put to the person as theirs: blocking, time-sensitive, with its expiry."""
    items = []
    vacant = (inbox.get("role") or {}).get("state") == "vacant"
    for request in inbox.get("open") or ():
        if request.get("state") != "pending":
            continue  # queued: a decision was made; it admits itself when its conflicts end
        who = (request.get("requester") or {}).get("harness") or "a session"
        resources = ", ".join(f"`{name}`" for name in request.get("resources") or ())
        summary = (request.get("summary") or "").strip().rstrip(".")
        conflicts = len(request.get("conflicts") or ())
        if request.get("kind") == "question":
            detail = f"{who} asks: {summary}."
        else:
            # "kernel update and reboot" reads as a noun after the article; "restart the runner" does not.
            wanted = f" for a {summary[:1].lower()}{summary[1:]}" if request.get("kind") == "intent" and summary else (
                f": {summary}" if summary else "")
            detail = f"{who} wants {resources or 'a change'}{wanted}."
        noun = "hold"
        if conflicts:
            holds = {conflict.get("kind") for conflict in request.get("conflicts")}
            noun = "claim" if holds == {"host"} else "hold"
            detail += f" Conflicts with {plural(conflicts, noun)}."
        subject = "a question" if request.get("kind") == "question" else (
            ("change on " if request.get("kind") == "intent" else "")
            + (", ".join(request.get("resources") or ()) or request.get("kind") or "request"))
        body = f"{who} · {summary or 'no summary'}." + (f" Conflicts with {plural(conflicts, noun)}." if conflicts else "")
        if not vacant:
            items.append(_item("request", request["id"], request.get("created_at"), now, severity="warn",
                               glyph="dashed_ring", tone="violet", title="Request waiting for a decision",
                               detail=detail, route="request",
                               push={"title": f"Request waiting: {subject}", "body": body + " Decide in the app."}))
            continue
        expires = request.get("expires_at")
        left = f" It expires in {span(expires - now)}." if type(expires) is int and expires > now else ""
        detail += f" No session holds the controller seat, so only you can decide it.{left}"
        item = _item("request", request["id"], request.get("created_at"), now, severity="blocking",
                     glyph="dashed_ring", tone="orange", title="Request only you can decide",
                     detail=detail, route="request",
                     push={"title": f"Only you can decide: {subject}",
                           "body": body + " No controller is live." + left + " Decide in the app."})
        items.append(item | {"interruption": "time_sensitive"})
    return items


def _unheard_item(push: dict, requests: list[dict], now: int) -> dict | None:
    """Requests only a person can decide while no device is registered for push: nothing tells the person,
    so the first screen says so. It cannot be pushed, so it never notifies."""
    if (push or {}).get("devices") != 0 or not any(item["severity"] == "blocking" for item in requests):
        return None
    item = _item("push", "push", None, now, severity="warn", glyph="triangle", tone="orange",
                 title="Nobody is told about requests that need you",
                 detail="No device is registered for push, so a request only you can decide shows only here "
                        "until it expires. Register a device for push in the CI Fleet app.",
                 route="notifications")
    return item | {"notify": False}


def _target(action: dict) -> str:
    target = action.get("target")
    if isinstance(target, dict):
        target = target.get("target") or target.get("name") or ""
    return str(target or "")


def _in_flight(actions: list[dict], snapshot: dict, now: int, actor: str | None) -> list[dict]:
    """Controls whose outcome nothing has observed yet: the newest unresolved action per target, unless
    the snapshot already shows what it asked for."""
    runners = {runner["name"]: runner for runner in snapshot.get("runners") or ()}
    running = {job.get("runner"): job for job in (snapshot.get("jobs") or {}).get("running") or ()}
    newest: dict[tuple, dict] = {}
    for action in sorted(actions, key=lambda a: (a.get("created_at") or 0, a.get("action_id") or "")):
        if action.get("transport") in CONTROL_TRANSPORTS and action.get("protection") == "potentially_active":
            newest[(_target(action),)] = action
    rows = []
    for action in newest.values():
        if actor and action.get("actor") != actor:
            continue
        name, target = action.get("action"), _target(action)
        runner = runners.get(target)
        if _observed(name, runner):
            continue
        state = action.get("state")
        ago = f"Requested {span(now - (action.get('created_at') or now))} ago"
        said = f"{ago}, {_unresolved(name, state)}."
        detail = ""
        if runner and name == "drain":
            detail = "Busy at last probe." if runner.get("busy") else "Idle at last probe."
        elif not runner and name in ("drain", "resume"):
            detail = "The runner is not in the current snapshot."
        host = (runner or {}).get("alias")
        job = running.get(target) if runner and runner.get("busy") else None
        rows.append({"activity": _activity(action, host, "in_flight", "Requested · " + _unresolved(name, state, brief=True),
                                           job),
                     # The job the runner is busy with: a drain ends when it does. Instants, so the row
                     # changes only when a fact does.
                     "busy_job": job and {"job_id": job.get("job_id"), "name": job.get("name"),
                                          "started": job.get("started"), "p50": job.get("p50")},
                     "action_id": action["action_id"], "short_id": short_action(action["action_id"]),
                     "action": name, "target": target, "host": host, "actor": action.get("actor"),
                     "title": f"{VERB.get(name, str(name).replace('_', ' ').capitalize())} {target}"
                              + (f" on {host}" if host else ""),
                     "state": state, "state_text": said, "detail": detail, "glyph": "dashed_ring", "tone": "violet",
                     "requested_at": action.get("created_at")})
    rows.sort(key=lambda row: (-(row["requested_at"] or 0), row["action_id"]))
    return rows


def _observed(name, runner) -> bool:
    """The snapshot already shows what the control asked for."""
    return bool(runner) and bool(
        name == "drain" and runner.get("paused") and not runner.get("draining")
        or name == "resume" and not runner.get("paused")
        or name == "start_vm" and runner.get("online"))


def _unresolved(name, state, brief: bool = False) -> str:
    """Where an unresolved control stands, as the end of "Requested 2 min ago, ..."."""
    if state in WAITING_STATES:
        return "waiting for the host agent" if brief else "waiting for the host agent to collect it"
    if state in OFFERED_STATES:
        return "not acknowledged" if brief else "offered to the host agent, not acknowledged"
    if state == "delivery_unknown":
        return "delivery unknown"
    return UNCONFIRMED.get(name, "outcome not observed")


def _activity(action: dict, host, phase: str, state: str, job=None) -> dict:
    """What the lock screen shows of a control in flight (the iOS Live Activity, Android's ongoing
    notification): flat, so it is a push's ``content-state`` as it stands."""
    name, target = action.get("action"), _target(action)
    title = f"{VERB.get(name, str(name).replace('_', ' ').capitalize())} {target}" + (f" · {host}" if host else "")
    return {"title": title, "state": state, "phase": phase, "requested_at": action.get("created_at"),
            "job_name": (job or {}).get("name"), "job_started": (job or {}).get("started"),
            "job_p50": (job or {}).get("p50")}


def watched(action: dict | None, snapshot: dict, now: int) -> dict:
    """A control someone asked to hear the end of ("Tell me when it is confirmed"): whether it is still in
    flight, confirmed, or ended some other way, and the words for each. ``action`` is the journal's row,
    or None when the journal no longer has it.

    ``in_flight`` while the journal calls it potentially active and nothing has observed its outcome;
    ``confirmed`` when the snapshot shows what it asked for or the forge answered; ``ended`` when it was
    refused, never collected, lost, or closed without a confirmation. The last two are final: a
    notification says so once and the Live Activity ends."""
    if action is None:
        gone = {"action": "action", "target": "", "created_at": None}
        return {"phase": "ended", "title": "Action no longer recorded",
                "body": "The collector's journal no longer has this action.",
                "activity": _activity(gone, None, "ended", "No longer recorded") | {"title": "Action"}}
    name, target, state = action.get("action"), _target(action), action.get("state")
    runners = {runner["name"]: runner for runner in snapshot.get("runners") or ()}
    runner = runners.get(target)
    host = (runner or {}).get("alias")
    running = {job.get("runner"): job for job in (snapshot.get("jobs") or {}).get("running") or ()}
    level = (action.get("verification") or {}).get("level")
    evidence = action.get("evidence") or {}
    finished = evidence.get("finished") or {}  # ActionJournal.close_finished
    result_kind = evidence.get("result_kind")  # ActionJournal.result
    if state == "refused":
        phase, word, body = "ended", "Refused", "The collector refused it. Nothing was done."
    elif state == "expired_undelivered":
        phase, word, body = "ended", "Not delivered", "The host agent never collected it. Nothing was done."
    elif state == "delivery_unknown":
        phase, word, body = "ended", "Outcome unknown", "It may have taken effect; the collector cannot say. Look before sending it again."
    elif result_kind == "failed":
        phase, word, body = "ended", "Failed", "The host agent reported that it failed."
    elif result_kind == "held":
        phase, word, body = "ended", "Held", "The host agent held it back: the runner was not started."
    elif (_observed(name, runner) or finished.get("basis") == "observed_state"
          or level in ("service_restored", "pickup_verified")
          or state == "forge_request_returned" and name in ("cancel_run", "delete_runner")):
        phase, word = "confirmed", CONFIRMED.get(name, "Confirmed")
        body = f"{word}, {span(now - (action.get('created_at') or now))} after it was requested."
    elif action.get("protection") == "potentially_active":
        phase, word, body = "in_flight", "Requested · " + _unresolved(name, state, brief=True), ""
    else:
        phase, word, body = "ended", "Closed", "The journal closed it without a confirmation."
    job = running.get(target) if phase == "in_flight" and runner and runner.get("busy") else None
    activity = _activity(action, host, phase, word, job)
    return {"phase": phase, "title": activity["title"], "body": body, "activity": activity}


def _push_item(push: dict, now: int) -> dict:
    """Push is not reaching the devices registered for it (cifleet/devices.py ``health``). It cannot be
    pushed, so it never notifies; it is here so the app says it on the first screen."""
    item = _item("push", "push", push.get("since"), now, severity="warn", glyph="triangle", tone="orange",
                 title="Push is not delivering", detail=push.get("detail") or "", route="notifications")
    return item | {"notify": False}


# Why the fleet safety hold stopped automatic recovery (cifleet/supervisor.py), as the end of a sentence.
HOLD_REASON = {"collector_authority_unavailable": "the collector's delivery authority is unavailable",
               "storage_or_observation_unhealthy": "storage or observation is unhealthy",
               "contradictory_identity": "a runner's identity contradicts its recovery contract",
               "supervisor_evaluation_failed": "the supervisor's evaluation failed",
               "operator_policy_persistence_failed": "a policy change could not be saved"}


def _stop(kind, ident, since, now, *, title, detail, route, quality="fresh", armed=True):
    """A safety stop: automation that stopped itself, pushed once it has stood for its hold time. One whose
    source does not say when it began (the spend stop) is pushed when it is seen, but not on the word of a
    source that has gone stale. ``armed`` is whether the automation was switched on: a stop of something that
    was not running is listed, not pushed. The apps have no screen for a stop, so its notification opens Now,
    which lists it; it goes out as an incident because Android shows a notice without a sound."""
    item = _item(kind, ident, since, now, severity="blocking", glyph="diamond", tone="orange", title=title,
                 detail=detail, route=route, quality=quality, push={"category": "incident"})
    return item | {"notify": armed and (item["notify"] or (item["since"] is None and quality == "fresh"))}


def _stop_items(stops: dict, snapshot: dict, now: int) -> list[dict]:
    """The three safety stops, each worded with its qualified name: the recovery breaker (per runner) and the
    fleet safety hold, the overflow spend stop, and the lane trip. ``stops`` holds what each source said;
    a source that was not read is absent and adds nothing (it is named in ``unavailable``)."""
    items = []
    recovery = stops.get("recovery")
    if recovery:
        guarded = recovery.get("mode") == "guarded"  # in any other mode nothing recovers automatically
        hold = recovery.get("global_hold")
        if hold:
            reason = HOLD_REASON.get(hold.get("reason"), str(hold.get("reason") or "").replace("_", " "))
            items.append(_stop("safety_hold", "safety-hold", hold.get("opened_at"), now,
                               title="Safety hold: automatic recovery stopped",
                               detail=f"Opened because {reason}. Nothing starts automatically until someone clears it "
                                      "in Recovery policy.", route="recovery_policy", armed=guarded))
        by_uuid = {runner.get("uuid"): runner for runner in snapshot.get("runners") or () if runner.get("uuid")}
        for uuid, entry in sorted((recovery.get("runners") or {}).items()):
            breaker = entry.get("breaker")
            if not breaker:
                continue
            name = (by_uuid.get(uuid) or {}).get("name") or entry.get("resource_id")
            reason = str(breaker.get("reason") or "").replace("_", " ")
            items.append(_stop("recovery_breaker", entry.get("resource_id"), breaker.get("opened_at"), now,
                               title=f"Recovery breaker open on `{name}`",
                               detail=(f"Opened: {reason}. " if reason else "")
                                      + "Automatic recovery skips this runner until the breaker is reset.",
                               route="runner", armed=guarded))
    overflow = stops.get("overflow")
    if overflow and overflow.get("stopped"):
        items.append(_stop("spend_stop", "spend-stop", overflow.get("since"), now,
                           title="Spend stop: overflow launches stopped",
                           detail=f"Launches stopped: {overflow.get('cause')}.", route="overflow",
                           quality="fresh" if overflow.get("live") else "stale"))
    lane = stops.get("lane")
    # A trip whose inputs went stale is still a trip: the batcher resumes it once they are fresh again.
    if lane and (lane.get("state") == "tripped" or (lane.get("state") == "stale" and lane.get("resume") == "tripped")):
        trip = str(lane.get("trip") or "").strip().rstrip(".")
        items.append(_stop("lane_trip", "lane-trip", lane.get("since"), now,
                           title="Lane trip: batching stopped",
                           detail=(f"Tripped on {trip}. " if trip else "") + "PRs depart one at a time until it is re-armed.",
                           route="lane", armed=lane.get("mode") != "off" and not lane.get("paused")))
    return items


CAVEATS = {  # Operations caveat -> title, detail: what the Operations view cannot vouch for now
    "observation_stale": ("Observation is stale", "Operations has not committed a fresh observation of the fleet in "
                          "90 s; its incidents may be out of date."),
    "coverage_incomplete": ("Coverage incomplete", "Operations could not observe every source; an empty list is not "
                            "a clean bill of health."),
    "detector_error": ("Detector error", "An Operations detector failed: {error}. Its incidents are not current."),
    "journal_incomplete": ("Journal incomplete", "{count} journal facts await publication; history is not complete "
                           "until they are written."),
    "storage_warning": ("Operations storage at {percent}%", "Operations storage is above 75% of its limit; old "
                        "history is pruned first, then new incidents are refused."),
}


def _caveat_items(operations: dict, now: int) -> list[dict]:
    """What the Operations view says it cannot vouch for, one item each. Never pushed."""
    found = []
    if operations.get("observation_stale"):
        found.append(("observation_stale", {}))
    if "coverage" in operations and not (operations["coverage"] or {}).get("complete", False):
        found.append(("coverage_incomplete", {}))
    if operations.get("detector_error"):
        found.append(("detector_error", {"error": operations["detector_error"]}))
    if operations.get("journal_complete") is False:
        found.append(("journal_incomplete", {"count": operations.get("pending_journal_events") or 0}))
    storage = operations.get("storage") or {}
    if storage.get("warning"):
        limit = storage.get("payload_limit") or 0
        percent = int(100 * (storage.get("logical_bytes") or 0) / limit) if limit else 75
        found.append(("storage_warning", {"percent": percent}))
    items = []
    for caveat, values in found:
        title, detail = CAVEATS[caveat]
        item = _item("caveat", caveat, None, now, severity="info", glyph="triangle", tone="neutral",
                     title=title.format(**values), detail=detail.format(**values), route="operations")
        items.append(item | {"notify": False, "caveat": caveat})
    return items


HOST_STATES = {  # state -> label, glyph, tone, rank (worst first)
    "pool_offline": ("pool offline", "diamond", "orange", 0),
    "drain_requested": ("drain requested", "dashed_ring", "violet", 1),
    "not_observed": ("not observed", "triangle", "orange", 2),
    "runners_offline": ("runners offline", "triangle", "orange", 2),
    "drained": ("drained", "pause", "neutral", 3),
    "online": ("online", "dot", "blue", 3),
    "scaler_owned": ("scaler-owned", "ring", "blue", 4),
}


def _hosts(snapshot: dict, operations: dict | None, inbox: dict | None, holds: list[dict] | None, now: int,
           agent_stale: int) -> list[dict]:
    """One row per host, worst first: the state word every client shows for it and the facts behind the word.

    A host's state is the worst thing true of it: a pool that is offline because of a runner here, a drain not
    confirmed, an agent not reporting, runners offline with nothing waiting on them. ``detail`` lists what is
    behind it, for a client to join with a middle dot."""
    incidents = (operations or {}).get("incidents") or []
    down = {runner["name"] for incident in incidents if incident.get("kind") == "pool_offline"
            for runner in _eligible(snapshot, (incident.get("resource") or {}).get("labels"))
            if not runner.get("online") and not runner.get("paused")}
    silence = {}
    agents = snapshot.get("agents") or {}
    for incident in incidents:
        if incident.get("kind") == "agent_silent":
            agent = (incident.get("resource") or {}).get("agent") or (incident.get("resource") or {}).get("subject")
            last = (incident.get("evidence") or {}).get("last_received_at")
            if type(last) is int:
                silence[(agents.get(agent) or {}).get("host") or agent] = now - last
    scaler = ((snapshot.get("overflow") or {}).get("host") or "").lower()
    rows = []
    for host in snapshot.get("hosts") or ():
        name, alias = host["name"], host.get("alias") or host["name"]
        runners = [runner for runner in snapshot.get("runners") or () if runner.get("alias") == alias]
        age = host.get("agent_age")
        observed = bool(host.get("cloud")) or (age is not None and 0 <= age <= agent_stale)
        offline = [r for r in runners if not r.get("online") and not r.get("paused") and not r.get("waiting_turn")]
        draining = [r for r in runners if r.get("draining")]
        if host.get("cloud"):
            state = "scaler_owned"
        elif any(r["name"] in down for r in runners):
            state = "pool_offline"
        elif draining:
            state = "drain_requested"
        elif not observed:
            state = "not_observed"
        elif offline:
            state = "runners_offline"
        elif runners and all(r.get("paused") for r in runners):
            state = "drained"
        else:
            state = "online"
        detail = []
        if not observed:
            silent = silence.get(name, age)
            # A host no agent ever reported from (the collector's durable record says so) has no silent agent.
            no_agent = silent is None and host.get("agent_known") is False
            detail.append(f"agent silent {span(silent, precise=True)}" if silent is not None
                          else "no agent has reported from this host" if no_agent else "agent has not reported")
        else:
            detail += [f"{r['name']} {r.get('offline_reason') or 'offline'}" for r in offline]
        resource = f"host:{name}"
        claims = None if holds is None else sum(1 for hold in holds if hold.get("kind") == "host"
                                                and resource in (hold.get("resources") or ()))
        changes = None if inbox is None else sum(1 for request in inbox.get("open") or ()
                                                 if request.get("kind") == "intent" and request.get("state") == "pending"
                                                 and resource in (request.get("resources") or ()))
        if claims:
            detail.append(plural(claims, "claim"))
        if changes:
            detail.append(plural(changes, "waiting change"))
        detail += [f"{r['name']} draining" for r in draining]
        busy = sum(1 for r in runners if r.get("busy"))
        if observed and busy:
            detail.append(f"{busy} of {plural(len(runners), 'runner')} busy")
        if not detail:
            detail.append(", ".join(r["name"] for r in runners) if runners else "no runners")
        if scaler and scaler in {str(spelling).lower() for spelling in (name, alias, *(host.get("host_names") or ()))}:
            detail.append("overflow scaler")
        if host.get("voter"):
            detail.append("voter host")
        label, glyph, tone, rank = HOST_STATES[state]
        if state == "not_observed" and no_agent:
            label = "no agent"
        rows.append({"name": name, "alias": alias, "cloud": bool(host.get("cloud")), "state": state, "label": label,
                     "glyph": glyph, "tone": tone, "rank": rank, "observed": observed, "claims": claims,
                     "waiting_changes": changes, "runners": len(runners), "busy_runners": busy if observed else None,
                     "detail": detail})
    rows.sort(key=lambda row: (row["rank"], row["name"]))
    return rows


def reduce(*, now: int, snapshot: dict, fresh: bool, operations: dict | None, inbox: dict | None,
           actions: list[dict] | None, actor: str | None = None, agent_stale: int = 60,
           holds: list[dict] | None = None, push: dict | None = None, ready_plans=frozenset(),
           stops: dict | None = None) -> dict:
    """The attention read model. ``operations`` is the ``/api/operations`` view, ``inbox`` the controller
    inbox, ``actions`` the unresolved journal actions and ``holds`` the ledger's active claims and
    intents; each is ``None`` when it could not be read. ``push`` is whether push is delivering
    (cifleet/devices.py) and ``ready_plans`` the incidents a guarded recovery plan is eligible for now.
    ``stops`` is what the three safety stops' sources said (``recovery``: the supervisor's coverage,
    ``overflow``: the spend stop, ``lane``: the batcher's state); a source not read is absent, and named in
    its ``unavailable`` list (``supervisor``, ``overflow``, ``lane``) so a missing stop never reads as none."""
    unavailable = [name for name, value in (("operations", operations), ("coordination", inbox), ("journal", actions))
                   if value is None] + [name for name in (stops or {}).get("unavailable") or () if isinstance(name, str)]
    incident_items, other = (_incident_items(operations, snapshot, now, frozenset(ready_plans))
                             if operations is not None else ([], None))
    request_items = _request_items(inbox, now) if inbox is not None else []
    notices = ([_push_item(push, now)] if (push or {}).get("state") == "not_delivering"
               else [notice for notice in [_unheard_item(push, request_items, now)] if notice])
    stop_items = _stop_items(stops or {}, snapshot, now)
    caveats = _caveat_items(operations, now) if operations is not None else []
    items = sorted(incident_items + request_items + notices + stop_items + caveats,
                   key=lambda item: (RANK.get(item["kind"], len(RANK)), item["since"] or 0, item["id"]))
    agents = snapshot.get("agents") or {}
    silent = sorted(name for name, agent in agents.items() if (agent.get("age") or 0) > agent_stale)
    waiting = _waiting(snapshot, now)
    return {
        "schema": SCHEMA,
        "generated": snapshot.get("generated"),
        "fresh": bool(fresh),
        # When Operations last committed the evidence its incidents rest on.
        "committed_at": (operations or {}).get("committed_at"),
        "unavailable": unavailable,
        "sources": {"expected": len(agents), "reporting": len(agents) - len(silent), "silent": silent},
        # What each count covers. attention: every item but the caveats (they say what Operations cannot vouch
        # for; they are not a thing to do), the number the apps badge. now: the same, what Now lists for a
        # person: incidents, pending requests, safety stops and the push notice (an own in-flight action is on
        # the in-flight tray); None when Operations or the inbox was not read. coordination: what
        # Coordination lists to act on: pending requests and contended unclaimed activity.
        "counts": {"attention": len(items) - len(caveats),
                   "incidents": len(incident_items) if operations is not None else None,
                   "incidents_other": other,
                   "jobs_waiting": waiting["total"],
                   "requests": len(request_items) if inbox is not None else None,
                   "now": (len(items) - len(caveats) if operations is not None and inbox is not None else None),
                   "jobs": waiting["total"],
                   "prs": (snapshot.get("counts") or {}).get("prs_attention"),
                   "coordination": (len(request_items)
                                    + sum(item["kind"] == "unclaimed_activity" for item in incident_items)
                                    if inbox is not None and operations is not None else None),
                   "safety_stops": len(stop_items), "caveats": len(caveats)},
        "items": items,
        "in_flight": _in_flight(actions or [], snapshot, now, actor),
        "in_flight_scope": "actor" if actor else "all",
        "waiting": waiting,
        "hosts": _hosts(snapshot, operations, inbox, holds, now, agent_stale),
        # Whether notifications reach the registered devices; None from a caller that did not ask.
        "push": push,
    }
