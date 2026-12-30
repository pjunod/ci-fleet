"""The collector's routes for the fleet controller role and its inbox (cifleet/controller.py).

Reads are open, like the other views:

    GET  /api/controller                    the role and the inbox's counts and cursor
    GET  /api/controller/inbox[?history=N]  open requests with live conflicts, and recent decisions
    GET  /api/requests/<id>                 one request as it stands

Writes take an operator's forge token over an operator connection, exactly as
``/api/claims`` does (the collector's ``_coordination_post``):

    POST /api/controller/take | heartbeat | handover | release | revoke
    POST /api/requests                      a preemption, a policy exception or a question
    POST /api/requests/<id>/approve | queue | deny | withdraw

A conflicting intent is filed by ``POST /api/intents`` itself. See docs/OPERATIONS.md.
"""
from __future__ import annotations

import re
import urllib.parse

from . import claim_pauses, claims
from .controller import DEFAULT_TIMEOUT, MAX_OPEN, valid_timeout

PREFIXES = ("/api/controller", "/api/requests")
ROLE_VERBS = ("take", "heartbeat", "handover", "release", "revoke")
REQUEST_ROUTE = re.compile(r"/api/requests(?:/([0-9a-f]{32})(?:/(approve|queue|deny|withdraw))?)?")
ROLE_ROUTE = re.compile(r"/api/controller(?:/(inbox|" + "|".join(ROLE_VERBS) + r"))?")


# How many holds the ledger and open requests the inbox take: "3 holds active of 64".
LIMITS = {"holds": claims.MAX_ACTIVE, "requests": MAX_OPEN}


def timeout(config: dict) -> int:
    """``coordination.controller_timeout``: seconds without a heartbeat before the role frees itself."""
    return valid_timeout((config.get("coordination") or {}).get("controller_timeout", DEFAULT_TIMEOUT))


def summary(collector, now: int) -> dict:
    """The controller part of ``/api/brief``."""
    value = collector.store.controller.role(now)
    return {"role": value["role"], "inbox": value["inbox"], "limits": LIMITS}


def get(collector, path: str, query: str, now: int) -> tuple[int, dict]:
    controller = collector.store.controller
    params = urllib.parse.parse_qs(query, keep_blank_values=True)
    try:
        role, request = ROLE_ROUTE.fullmatch(path), REQUEST_ROUTE.fullmatch(path)
        if role and role[1] in (None, "inbox"):
            if set(params) - ({"history"} if role[1] else set()) or any(len(v) != 1 for v in params.values()):
                raise claims.ClaimError(400, "the only parameter is history" if role[1] else "no parameters")
            if role[1] is None:
                return 200, dict(controller.role(now), limits=LIMITS)
            history = params.get("history", ["0"])[0]
            return 200, controller.inbox(now, int(history) if history.isascii() and history.isdigit() and len(history) <= 3 else -1)
        if request and request[1] and not request[2] and not params:
            return 200, controller.show(request[1], now)
        return 404, {"error": "unknown controller route"}
    except claims.ClaimError as error:
        return error.status, {"error": str(error)}


def post(collector, path: str, actor: str, body: dict, now: int) -> tuple[int, dict]:
    controller = collector.store.controller
    try:
        role, request = ROLE_ROUTE.fullmatch(path), REQUEST_ROUTE.fullmatch(path)
        if role and role[1] in ROLE_VERBS:
            return 200, getattr(controller, role[1])(actor, body, now)
        if request and request[1] is None:
            return 200, controller.file(actor, body, now)
        if request and request[2] == "withdraw":
            return 200, controller.withdraw(request[1], actor, body, now)
        if request and request[2]:
            plan = None
            wanted = request[2] == "approve" and controller.show(request[1], now)["request"]["detail"].get("host_claim")
            if wanted:
                snapshot = collector.snapshot or collector.rebuild(now)
                plan = claim_pauses.plan(collector, snapshot, wanted["pause"], wanted["host"], now)
            return 200, controller.decide(request[1], request[2], actor, body, now, plan)
        return 404, {"error": "unknown controller route"}
    except claims.ClaimError as error:
        return error.status, {"error": str(error)}
