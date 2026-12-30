"""Host claims that pause a runner: the pause, the start of the claim, and the resume.

A claim may name one runner to pause (``--pause RUNNER``) when its host has no
room while that runner can take a job. The controller or a person approves it
once. From then on the collector does the rest, one step per poll:

1. The approved claim is recorded at once, not started, so nobody else is
   given the room the pause frees. Its expiry is the time by which it must have
   started (``claims.START_LIMIT``).
2. The runner is drained. It finishes its job first.
3. Once the runner is seen stopped and the host has the room, the claim starts:
   its TTL counts from here.
4. When the claim ends, however it ends, the runner is resumed.

Nothing here relies on a command having arrived. The drain's marker on the
host names this claim as its actor (``actor``), and every step is decided from
what the runner's owner reports. So a runner is resumed when its marker names
a claim that is no longer active, whatever was lost in between, and a pause
that names anybody else is never touched. See docs/OPERATIONS.md.
"""
from __future__ import annotations

import json
import re
import sys

from . import claims, runner_tiers
from .operations_journal import control_finished

ACTOR = re.compile(r"ci-fleet/claim-([0-9a-f]{12})")  # no forge login holds a slash
KINDS = ("systemd", "launchd", "incus")  # a paused Lima VM keeps its memory; a standby is its controller's
RETRY = 180            # a drain or resume not seen to work is sent again after this, then twice as long each time
RETRY_MAX = 3600
LATE = 600             # a runner still not back this long after its claim ended is a finding


def actor(claim_id: str) -> str:
    return "ci-fleet/claim-" + claim_id[:12]


def ended_claim(runner: dict, active: list[dict]) -> str | None:
    """The claim (12 hex) that paused ``runner`` and is no longer active, or None."""
    match = ACTOR.fullmatch((runner.get("pause") or {}).get("by") or "") if runner.get("paused") else None
    if match is None or any(c["id"].startswith(match[1]) for c in active):
        return None
    return match[1]


def returning(snapshot: dict, active: list[dict]) -> dict:
    """The snapshot with every runner an ended claim still holds paused read as able to take a job: it is about
    to be resumed, so its room is not free for a new claim."""
    names = {r["name"] for r in snapshot.get("runners") or [] if ended_claim(r, active)}
    if not names:
        return snapshot
    return dict(snapshot, runners=[dict(r, paused=False) if r["name"] in names else r for r in snapshot["runners"]])


def _paused_budgets(budgets_of, snapshot: dict, runner: dict) -> dict:
    """Host budgets as they will be once ``runner`` has finished its job and stopped.

    What its job uses now goes with it, except an Incus VM's memory: only the unit inside stops.
    """
    name = runner["name"]
    budgets = budgets_of(dict(snapshot, runners=[dict(r, paused=True, busy=0) if r["name"] == name else r
                                                 for r in snapshot["runners"]]))
    if runner.get("kind") in ("systemd", "launchd"):
        for budget in budgets.values():
            if any(c["holder"] == name for c in budget["commitments"]):
                kept = [dict(c, memory=0, rss=0) if c["kind"] == "runner" and c["holder"] == name else c
                        for c in budget["commitments"] if c["kind"] != "slice_cap"]
                budget["commitments"] = kept + claims.slice_credits(kept)
    return budgets


def plan(collector, snapshot: dict, name: str, host: str | None, now: int) -> dict:
    """What a claim that would pause runner ``name`` is judged by.

    ``{"runner", "uuid", "host", "budgets" (as things stand), "paused" (budgets with the runner stopped, or None),
    "refusal" (why it may not be paused, or None)}``.
    """
    from . import claims_api  # it imports this module
    claims._check(type(name) is str and claims.HOST.fullmatch(name), "invalid runner name")
    found = [r for r in snapshot.get("runners") or [] if r["name"] == name]
    claims._check(found, f"no runner is named {name}", 404)
    runner = found[0]
    where = next((h["name"] for h in snapshot.get("hosts") or [] if (h.get("alias") or h["name"]) == runner.get("alias")),
                 None)
    claims._check(where and not runner.get("cloud"), f"{name} is on no host ci-fleet has a budget for", 409)
    claims._check(host in (None, where), f"{name} is on {where}, not {host}")
    budgets_of = lambda view: claims_api.budgets(collector, now, view)
    result = {"runner": name, "uuid": runner.get("uuid"), "host": where, "budgets": budgets_of(snapshot),
              "paused": None, "refusal": None}
    active = collector.store.claims.view(now)["active"]
    by = (runner.get("pause") or {}).get("by")
    if len(found) > 1 or not runner.get("uuid"):
        result["refusal"] = f"{name} is not one registered runner"
    elif runner.get("paused"):
        result["refusal"] = (f"{name} is already paused by {by or 'someone else'}; this claim would neither free room "
                             "there nor bring it back")
    elif runner.get("kind") not in KINDS:
        result["refusal"] = f"pausing {name} ({runner.get('kind') or 'unknown kind'}) frees no memory ci-fleet can count on"
    else:
        result["refusal"] = claims_api.intent_refusal(snapshot, runner, [c for c in active if c["kind"] == "intent"])
    if result["refusal"] is None:
        try:
            if not collector._owner(snapshot, "drain", name, runner["uuid"]):
                result["refusal"] = f"no reporting agent can pause {name}"
        except PermissionError as error:
            result["refusal"] = str(error)
    if result["refusal"] is None:
        result["paused"] = _paused_budgets(budgets_of, snapshot, runner)
    return result


def _find(snapshot, pause):
    """The claim's runner now: by its registration, so a rename is followed."""
    return next((r for r in snapshot["runners"] if r.get("uuid") == pause["uuid"]), None)


def _due(collector, key, now) -> bool:
    """Whether to send this control (again): at once, then after RETRY, doubling. In memory: after a restart
    the first poll may send it once more, which repeats a drain or resume without effect."""
    sent = collector.pause_sent.get(key)
    return sent is None or sent["at"] is None or now - sent["at"] >= min(RETRY_MAX, RETRY * 2 ** (sent["count"] - 1))


def _send(collector, action, runner, claim_id, reason, now) -> str | None:
    """Queue the control as this claim. The reason it could not be queued, or None."""
    key = (action, claim_id[:12], runner["uuid"])
    if not _due(collector, key, now):
        return None
    sent = collector.pause_sent.setdefault(key, {"count": 0, "at": None, "since": now})
    sent.update(count=min(sent["count"] + 1, 16), at=now)
    answer = collector.control(actor(claim_id), "", {"action": action, "target": runner["name"], "reason": reason})
    return None if answer.get("ok") else str(answer.get("error"))[:200]


def _stopped(runner, seen, since) -> bool:
    return bool(runner["paused"] and not runner.get("draining") and seen
                and control_finished("drain", seen, max(since, (runner.get("pause") or {}).get("at") or 0)))


def _by_others(collector, runner, since) -> str | None:
    """"resume" when the newest control of the runner since ``since`` is somebody else's resume; "drain" when it
    is somebody else's drain so recent that the runner's owner may not show it yet. Else None.

    A drain sent behind theirs would put this claim's name on their marker, and end their pause with the claim.
    """
    from .operations_api import OperationsAPI
    newest = OperationsAPI(collector.store.operations).last_controls({runner["name"]}).get(runner["name"])
    if (not newest or ACTOR.fullmatch(newest.get("actor") or "")
            or newest["state"] in ("refused", "expired_undelivered")):
        return None
    # An older drain's owner has reported since: what it shows of the runner is what stands.
    first = int(collector.clock()) - RETRY if newest["action"] == "drain" else since
    return newest["action"] if newest["created_at"] >= first else None


def reconcile(collector, now: int) -> None:
    """One poll's step for every claim that pauses a runner, and for every runner an ended one still holds.

    Each is taken by itself: one that fails is logged and tried again at the next poll, and stops no other.
    """
    if not collector.fresh():
        return  # what the runners do is not known now
    try:
        snapshot = collector.snapshot
        active = collector.store.claims.view(now)["active"]
        pausing = [c for c in active if c.get("pause")]
        held = [(r, ended) for r in snapshot["runners"] for ended in [ended_claim(r, active)] if ended]
        observed = collector._control_observations(now) if pausing else {}
    except Exception as error:  # noqa: BLE001 - as below
        return _failed("read", error)
    intents, keep = [c for c in active if c["kind"] == "intent"], set()
    for claim in pausing:
        runner = _find(snapshot, claim["pause"])
        if runner is not None:
            keep.add(("drain", claim["id"][:12], runner["uuid"]))
        try:
            collector.store.claims.pause_note(
                claim["id"], _advance(collector, claim, runner, snapshot, observed, intents, now), now)
        except Exception as error:  # noqa: BLE001 - one claim's failure must not keep another's runner paused
            _failed(claim["id"], error)
    for runner, ended in held:
        key = ("resume", ended, runner["uuid"])
        keep.add(key)
        sent = collector.pause_sent.setdefault(key, {"count": 0, "at": None, "since": now})
        try:
            why = _bring_back(collector, runner, ended, snapshot, intents, now)
        except Exception as error:  # noqa: BLE001 - as above; it shows in the finding
            why = f"ci-fleet could not judge or send the resume ({type(error).__name__})"
            _failed(ended, error)
        if why or sent["at"] == now:
            sent["why"] = why
    for key in set(collector.pause_sent) - keep:
        del collector.pause_sent[key]


def _failed(what, error) -> None:
    print(json.dumps({"event": "claim_pause_failed", "claim": what[:12], "error": type(error).__name__,
                      "reason": str(error)[:200]}), file=sys.stderr, flush=True)


def _advance(collector, claim, runner, snapshot, observed, intents, now) -> str | None:
    """Take one claim a step further: drain its runner, or start it. What it waits for or shows, or None."""
    from . import claims_api
    if claim["pause"]["started_at"]:
        up = runner is not None and not runner.get("paused")
        return f"{runner['name']} was resumed by someone while this claim runs" if up else None
    note = None
    if runner is None:
        note = "its runner is no longer registered"
    elif not runner.get("paused"):
        others = _by_others(collector, runner, claim["created_at"])
        if others == "resume":
            return f"{runner['name']} was resumed by someone after this claim was approved; not paused again"
        if others == "drain":
            return f"{runner['name']} is being paused by someone else"
        failed = _send(collector, "drain", runner, claim["id"],
                       f"room for claim {claim['id'][:8]}: {claim['purpose']}; resumes by itself when it ends"[:300], now)
        if failed:
            return f"{runner['name']} could not be paused: {failed}"
        return f"pausing {runner['name']}" + ("; its job finishes first" if runner.get("busy") else "")
    elif (runner.get("pause") or {}).get("hold") and not runner_tiers.held(runner):
        # A tier hold ends only when no claim relies on it (resume_refusal). Any other of the agent's own holds
        # may end at any time, and the runner would take jobs while the claim runs.
        return f"{runner['name']} is held by its own agent for now ({runner['pause']['hold']}); waiting for that to end"
    elif not _stopped(runner, observed.get(runner["uuid"]), claim["created_at"]):
        return f"{runner['name']} takes no new job; waiting for it to finish and stop"
    else:
        refusal = claims_api.intent_refusal(snapshot, runner, intents)
        if refusal:
            return refusal
    budgets = claims_api.budgets(collector, now, snapshot)
    short = collector.store.claims.start(claim["id"], budgets.get(claim["resources"][0][5:]), now)
    return short and (f"{note}; {short}" if note else short)


def _bring_back(collector, runner, ended, snapshot, intents, now) -> str | None:
    """Resume a runner an ended claim holds. Why that waits, or None."""
    from . import claims_api
    if _by_others(collector, runner, 0) == "drain":
        return "someone else is pausing it"
    return (claims_api.intent_refusal(snapshot, runner, intents)
            or claims_api.resume_refusal(collector, snapshot, runner["name"], now)
            or _send(collector, "resume", runner, ended, f"claim {ended[:8]} that paused it has ended", now))


def findings(collector, snapshot: dict, now: int) -> list[dict]:
    """A finding for each runner whose claim ended LATE seconds ago and which is still paused."""
    late = {}
    for (action, ended, uuid), sent in collector.pause_sent.items():
        if action == "resume" and now - sent["since"] >= LATE:
            late[uuid] = (ended, sent)
    result = []
    for runner in snapshot["runners"]:
        if runner.get("uuid") in late and runner.get("paused"):
            ended, sent = late[runner["uuid"]]
            result.append({"severity": "warn", "kind": "claim_pause_left",
                           "title": f"{runner['name']} is still paused after the claim that paused it ended",
                           "runners": [runner["name"]],
                           "reasons": {runner["name"]: f"claim {ended[:8]} ended at least "
                                       f"{(now - sent['since']) // 60} min ago; "
                                       + (sent.get("why") or "the resume was sent and has not been seen to work")},
                           "fix": "ci-fleet keeps trying. Clear what the reason names, or resume the runner by hand."})
    return result
