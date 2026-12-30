"""Each host's service state in one object, composed from the sources that hold it.

Taking something out of service has two verbs: *cordon* (accept no new work;
what runs continues) and *drain* (cordon, then stop the unit once idle). They
apply at three scopes, and each scope's state already lives in its own
source; this module only reads them together:

* the host (jobs and holds): the coordination ledger. A cordon is a
  disruptive change intent on ``host:<name>`` whose purpose starts
  "Cordon:" (the console's Maintenance convention); a waiting one sits in the
  controller inbox; any other disruptive intent is a change in progress.
* each runner: the snapshot's ``paused``/``draining`` from its agent.
* the host's Firecracker slots: the dispatcher's host inventory
  (``/api/scheduler`` ``controller.hosts``).

Two separate axes ride along, labelled as such: a runner's automatic recovery
(on, paused, not covered) from the recovery registry and the supervisor
policy, and the host's access mode (off, detect, enforce) from brokered access.

``compose`` is pure. A source that was not read is ``None`` and the fields it
decides are ``None`` (unknown), never a healthy default.
"""
from __future__ import annotations

import re

from .access import effective

CORDON = re.compile(r"^cordon:", re.I)
HOST_STATES = ("in_service", "cordon_queued", "cordoned", "draining", "change_in_progress")
RUNNER_STATES = ("in_service", "drain_requested", "drained")
RECOVERY = ("on", "paused", "not_covered")
FIRECRACKER = ("admitting", "cordoned", "draining", "not_enrolled")
ACCESS = ("off", "detect", "enforce")


def runner_state(runner: dict) -> str:
    if runner.get("draining"):
        return "drain_requested"
    if runner.get("paused"):
        return "drained"
    return "in_service"


def recovery_state(runner: dict, coverage: dict | None) -> str | None:
    """``on`` when guarded recovery covers the runner and the supervisor may act on it now; ``paused`` when it
    is covered but automation is off for it (mode, not in the policy's allowlist, a safety hold or an open
    recovery breaker); ``not_covered`` when no recovery contract names it. None when coverage was not read."""
    if coverage is None:
        return None
    entry = (coverage.get("runners") or {}).get(runner.get("uuid") or "")
    if entry is None:
        return "not_covered"
    automatic = (coverage.get("mode") == "guarded" and entry.get("in_policy") and not entry.get("breaker")
                 and not coverage.get("global_hold"))
    return "on" if automatic else "paused"


def start_path(runner: dict, coverage: dict | None) -> str | None:
    """Which start a stopped runner takes: ``guarded`` (``POST /api/recovery/start``) when a recovery contract
    covers it, whatever its automation state, so the weaker path is never picked silently; else ``plain``
    (``POST /api/control`` ``start_vm``). None when coverage was not read."""
    if coverage is None:
        return None
    return "guarded" if (runner.get("uuid") or "") in (coverage.get("runners") or {}) else "plain"


def _intent_text(item: dict) -> str:
    intent = (item.get("detail") or {}).get("intent") or {}
    return str(intent.get("summary") or item.get("summary") or item.get("purpose") or "")


def host_state(host: str, runners: list[dict], holds: list[dict] | None, inbox: dict | None) -> str | None:
    if holds is None:
        return None
    resource = f"host:{host}"
    disruptive = [h for h in holds if h.get("kind") == "intent" and h.get("disruptive")
                  and resource in (h.get("resources") or ())]
    cordons = [h for h in disruptive if CORDON.match(str(h.get("purpose") or ""))]
    if len(cordons) < len(disruptive):
        return "change_in_progress"
    if cordons:
        return "draining" if any(r.get("draining") for r in runners) else "cordoned"
    if inbox is None:
        return None
    for request in inbox.get("open") or ():
        intent = (request.get("detail") or {}).get("intent") or {}
        resources = intent.get("resources") or request.get("resources") or ()
        if (request.get("kind") == "intent" and request.get("state") in ("pending", "queued")
                and resource in resources and CORDON.match(_intent_text(request))):
            return "cordon_queued"
    return "in_service"


def firecracker_state(names, dispatcher_hosts: list[dict] | None, now: int | None = None) -> str | None:
    """None (unknown) when the dispatcher's snapshot was not read or is stale (``dispatcher_hosts`` None), or
    when its entry for this host has passed its ``valid_until``: an old admission is never shown as current."""
    if dispatcher_hosts is None:
        return None
    entry = next((h for h in dispatcher_hosts if h.get("name") in names), None)
    if entry is None or not entry.get("enrolled"):
        return "not_enrolled"
    if entry.get("cordon"):
        return "cordoned"  # the controller's own refusal, current while its snapshot is
    until = entry.get("valid_until")
    if now is not None and (type(until) is not int or until <= now):
        return None
    if entry.get("drain") in ("draining", "drained"):
        return "draining"
    return "admitting" if entry.get("enabled") else "cordoned"


def access_mode(name: str, modes: dict | None) -> str | None:
    if modes is None:
        return None
    return effective(modes.get("fleet") or "off", (modes.get("hosts") or {}).get(name) or "follow")


def compose(snapshot: dict, *, holds: list[dict] | None, inbox: dict | None, dispatcher_hosts: list[dict] | None,
            access_modes: dict | None, coverage: dict | None, now: int | None = None) -> None:
    """Set ``service`` on every snapshot host and ``start_path``/``recovery`` on every runner, in place."""
    runners = snapshot.get("runners") or []
    for runner in runners:
        runner["start_path"] = start_path(runner, coverage)
        runner["recovery"] = recovery_state(runner, coverage)
    for host in snapshot.get("hosts") or ():
        name, alias = host["name"], host.get("alias") or host["name"]
        own = [r for r in runners if r.get("alias") == alias]
        names = {name, alias, *(host.get("host_names") or ())}
        host["service"] = {
            "host": host_state(name, own, holds, inbox),
            "runners": [{"id": r["name"], "state": runner_state(r), "recovery": r["recovery"]} for r in own],
            "firecracker": firecracker_state(names, dispatcher_hosts, now),
            # A scaler-owned cloud VM runs no access agent: brokered access does not govern it.
            "access_mode": None if host.get("cloud") else access_mode(name, access_modes),
        }
