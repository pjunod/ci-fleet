"""`ci-fleet controller|request`: the fleet controller role and its inbox from any agent session.

    ci-fleet controller status                         # who holds the role, the inbox's counts
    ci-fleet controller take | heartbeat | release [--reason ...]
    ci-fleet controller handover --to-session S [--to-harness codex] [--to-login L] [--to-effort E-...]
    ci-fleet controller inbox [--history 10] [--json]
    ci-fleet controller approve|queue|deny ID --reason "..."
    ci-fleet controller wait [--after SEQ] [--timeout 10m]
    ci-fleet controller revoke --reason "..." --harness human     # a person only

    ci-fleet request preempt CLAIM --summary "..." [--shorten-to 15m] [--ttl 2h]
    ci-fleet request exception --summary "..." [--resource host:host2] [--ttl 2h]
    ci-fleet request ask --summary "..." [--resource ...] [--ttl 2h]
    ci-fleet request show ID [--json] | wait ID [--timeout 10m] | withdraw ID [--reason ...]

A change intent that overlaps active holds is filed by `ci-fleet intent
declare` itself (exit 3, naming the request). The session and harness come
from $CLAUDE_CODE_SESSION_ID or $CODEX_THREAD_ID unless --session and
--harness name them, as for claims.

Exit status. `controller wait`: 0 a pending request newer than --after
arrived (it prints the next --after), 3 the heartbeat is due, 4 this session
does not hold the role, 5 --timeout passed, 2 the collector could not be
asked. `request wait`: 0 approved, 1 denied, 3 still undecided at --timeout,
4 expired or withdrawn, 2 could not ask. Otherwise 0 done, 1 refused, 2 could
not ask.

`--harness human` decides or revokes as a person. The forge token cannot tell
a person from an agent, so the CLI refuses it inside an agent session or
without a terminal; it prevents accidents, not misuse.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import time

from . import claims
from .claims_cli import Client, Unavailable, holder, minutes, role_line, when, who

POLL = 5          # seconds between inbox reads while waiting
RETRIES = 3       # transient collector failures tolerated in a row while waiting


def person(args) -> dict:
    """A decider who says they are a person: refused inside an agent session or without a terminal."""
    if os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or not sys.stdin.isatty():
        raise Unavailable("--harness human is for a person at a terminal, not an agent session; "
                          "an agent decides only while it holds the controller role")
    session = args.session or re.sub(r"[^A-Za-z0-9_.:-]", "-", os.environ.get("USER") or "person")[:64] or "person"
    return {"harness": "human", "session": session}


def decider(args) -> dict:
    return person(args) if args.harness == "human" else holder(args)


def conflict_text(conflict: dict, now: int) -> str:
    return f"{conflict['kind']} {conflict['id'][:8]} held by {who(conflict['holder'])} until {when(conflict['expires_at'], now)}"


def request_lines(item: dict, now: int) -> list[str]:
    what = ", ".join(item["resources"]) or "-"
    detail = item.get("detail") or {}
    if item["kind"] == "preempt":
        what += f" (hold {detail['claim'][:8]}" + (f", shorten to {minutes(detail['shorten_to'])}"
                                                   if detail.get("shorten_to") else ", end it") + ")"
    if item["kind"] == "intent":
        intent = detail["intent"]
        what += f" for {minutes(intent['ttl'])}" + ("" if intent["disruptive"] else " non-disruptive")
    open_ = item["state"] in ("pending", "queued")
    lines = [f"  #{item['seq']} {item['id']}  {item['state']}  {item['kind']}  {what}  from {who(item['requester'])}  "
             + (f"expires {when(item['expires_at'], now)}" if open_
                else "decided " + time.strftime("%H:%M", time.localtime(item["decided_at"] or item["expires_at"])))]
    lines.append(f"      {item['summary']}")
    if item["conflicts"]:
        lines.append(("      conflicts: " if open_ else "      conflicted with: ")
                     + "; ".join(conflict_text(c, now) for c in item["conflicts"][:4])
                     + (f" (+{len(item['conflicts']) - 4})" if len(item["conflicts"]) > 4 else ""))
    elif open_ and item["kind"] == "intent":
        lines.append("      conflicts: none now; it is admitted at the collector's next poll")
    if item.get("reason") and not open_ or item["state"] == "queued":
        by = item.get("decided_by") or {}
        name = by.get("as") if by.get("as") in ("ttl", "policy") else (f"{who(by)} as {by['as']}" if by.get("login") else "")
        lines.append(f"      {item['state']}" + (f" by {name}" if name else "") + f": {item.get('reason') or ''}")
    if item.get("outcome", {}).get("claim") and item["state"] == "approved":
        lines.append(f"      acted on hold {item['outcome']['claim']}")
    return lines


def inbox_text(value: dict) -> str:
    now = value["now"]
    counts = value["inbox"]
    lines = [role_line(value["role"], now),
             f"Inbox: {counts['pending']} pending, {counts['queued']} queued (cursor {counts['latest_seq']})"]
    for item in value["open"]:
        lines += request_lines(item, now)
    if value.get("ended"):
        lines.append(f"Decided (latest {len(value['ended'])}):")
        for item in value["ended"]:
            lines += request_lines(item, now)
    return "\n".join(lines)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="ci-fleet", description=__doc__,
                                   formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = root.add_subparsers(dest="command", required=True)

    def identity(p):
        p.add_argument("--session")
        p.add_argument("--harness", choices=claims.HARNESSES)
        p.add_argument("--effort")
        p.add_argument("--json", action="store_true")

    controller = commands.add_parser("controller").add_subparsers(dest="verb", required=True)
    for verb in ("status", "take", "heartbeat", "release", "revoke", "handover", "inbox", "wait"):
        p = controller.add_parser(verb)
        identity(p)
        if verb in ("release", "revoke", "handover"):
            p.add_argument("--reason", required=verb == "revoke")
        if verb == "handover":
            p.add_argument("--to-session", required=True)
            p.add_argument("--to-harness", choices=claims.HARNESSES)
            p.add_argument("--to-login")
            p.add_argument("--to-effort")
        if verb == "inbox":
            p.add_argument("--history", type=int, default=0)
        if verb == "wait":
            p.add_argument("--after", type=int, default=0)
            p.add_argument("--timeout")
    for verb in ("approve", "queue", "deny"):
        p = controller.add_parser(verb)
        p.add_argument("id")
        p.add_argument("--reason", required=True)
        identity(p)
    request = commands.add_parser("request").add_subparsers(dest="verb", required=True)
    for verb in ("preempt", "exception", "ask"):
        p = request.add_parser(verb)
        if verb == "preempt":
            p.add_argument("claim")
            p.add_argument("--shorten-to")
        else:
            p.add_argument("--resource", action="append")
        p.add_argument("--summary", required=True)
        p.add_argument("--ttl", default="2h", help="how long it waits for a decision")
        identity(p)
    for verb in ("show", "wait", "withdraw"):
        p = request.add_parser(verb)
        p.add_argument("id")
        if verb == "wait":
            p.add_argument("--timeout", required=True)
        if verb == "withdraw":
            p.add_argument("--reason")
        identity(p)
    return root


class Refused(RuntimeError):
    pass


def _read(client, path, sleep):
    """A read while waiting: a refusal ends the wait at once, a transient collector failure is retried."""
    for attempt in range(RETRIES):
        try:
            status, value = client.call(path)
        except Unavailable:
            if attempt == RETRIES - 1:
                raise
            sleep(1)
            continue
        if status == 200:
            return value
        if status < 500:
            raise Refused(value.get("error") or f"HTTP {status}")
        sleep(1)
    raise Unavailable(f"{path} kept failing")


def wait_controller(client, args, out, sleep, clock) -> int:
    me = holder(args)
    deadline = clock() + claims.parse_duration(args.timeout) if args.timeout else None
    while True:
        value = _read(client, "/api/controller/inbox", sleep)
        role = value["role"]
        # The CLI does not know its login; the session and harness name this session.
        if role["state"] != "held" or (role["holder"]["session"], role["holder"]["harness"]) != (me["session"],
                                                                                                 me["harness"]):
            out(role_line(role, value["now"]) + "\nthis session does not hold the controller role")
            return 4
        new = [item for item in value["open"] if item["state"] == "pending" and item["seq"] > args.after]
        if new:
            out(json.dumps(value, indent=2) if args.json else "\n".join(
                [f"{len(new)} new request(s):"] + [line for item in new for line in request_lines(item, value["now"])]
                + [f"next: ci-fleet controller wait --after {max(item['seq'] for item in new)}"]))
            return 0
        due = role["heartbeat_due_at"] - value["now"]
        if due <= 0:
            out(f"heartbeat due: run ci-fleet controller heartbeat (the role lapses in "
                f"{minutes(max(0, role['lapses_at'] - value['now']))})")
            return 3
        if deadline is not None and clock() >= deadline:
            out("nothing new before --timeout")
            return 5
        sleep(min(POLL, due, max(1, deadline - clock()) if deadline is not None else POLL))


def wait_request(client, args, out, sleep, clock) -> int:
    deadline = clock() + claims.parse_duration(args.timeout)
    while True:
        value = _read(client, f"/api/requests/{args.id}", sleep)
        item = value["request"]
        if item["state"] not in ("pending", "queued") or clock() >= deadline:
            break
        sleep(max(1, min(POLL, deadline - clock())))
    out(json.dumps(value, indent=2) if args.json else "\n".join(request_lines(item, value["now"])))
    return {"approved": 0, "denied": 1, "expired": 4, "withdrawn": 4}.get(item["state"], 3)


def outcome(status: int, value: dict) -> str:
    if "request" in value:
        item = value["request"]
        lines = [f"request {item['id']} {item['state']}" + (" (already filed)" if value.get("replayed") else "")]
        return "\n".join(lines + request_lines(item, int(time.time()))[1:])
    if "role" in value:
        line = role_line(value["role"], int(time.time()))
        return line + (f"\nrevoked from {who(value['revoked'])}" if value.get("revoked") else "")
    return f"refused: {value.get('error') or status}"


def main(argv: list[str], load_config, *, client=None, out=print, sleep=time.sleep, clock=time.time) -> int:
    args = parser().parse_args(argv)
    try:
        client = client or Client(load_config())
        if args.command == "controller" and args.verb in ("status", "inbox"):
            path = "/api/controller" if args.verb == "status" else f"/api/controller/inbox?history={args.history}"
            status, value = client.call(path)
            if status != 200:
                raise Unavailable(value.get("error") or f"HTTP {status}")
            out(json.dumps(value, indent=2) if args.json else inbox_text(value) if args.verb == "inbox"
                else role_line(value["role"], value["now"]) + f"\nInbox: {value['inbox']['pending']} pending, "
                f"{value['inbox']['queued']} queued (cursor {value['inbox']['latest_seq']})")
            return 0
        if args.command == "controller" and args.verb == "wait":
            return wait_controller(client, args, out, sleep, clock)
        if args.command == "request" and args.verb == "show":
            status, value = client.call(f"/api/requests/{args.id}")
            if status != 200:
                out(f"refused: {value.get('error') or status}")
                return 1 if status in (400, 404) else 2
            out(json.dumps(value, indent=2) if args.json else "\n".join(request_lines(value["request"], value["now"])))
            return 0
        if args.command == "request" and args.verb == "wait":
            return wait_request(client, args, out, sleep, clock)
        status, value = write(client, args)
        out(json.dumps(value, indent=2) if args.json else outcome(status, value))
        return 0 if status == 200 else 1 if status in (400, 403, 404, 409) else 2
    except Refused as error:  # a wait the collector refuses (no such request): it cannot be asked
        out(f"ci-fleet: {error}")
        return 2
    except claims.ClaimError as error:
        out(f"ci-fleet: {error}")
        return 2
    except Unavailable as error:
        out(f"ci-fleet: {error}")
        return 2


def write(client, args) -> tuple[int, dict]:
    """Send one controller or request write.

    A new request may be recorded although its answer was lost or was a
    5xx: it is sent once more with the same request_id, which replays it.
    """
    path, body = route(args)
    filing = args.command == "request" and args.verb in ("preempt", "exception", "ask")
    try:
        status, value = client.call(path, body)
    except Unavailable:
        if not filing:
            raise
        return client.call(path, body)
    if status >= 500 and filing:
        status, value = client.call(path, body)
    return status, value


def route(args) -> tuple[str, dict]:
    if args.command == "controller":
        if args.verb in ("approve", "queue", "deny"):
            me = decider(args)
            return f"/api/requests/{args.id}/{args.verb}", me | {"reason": args.reason}
        if args.verb == "take":
            return "/api/controller/take", {"holder": holder(args)}
        if args.verb == "revoke":
            if args.harness != "human":
                raise Unavailable("only a person revokes the controller role: add --harness human")
            return "/api/controller/revoke", person(args) | {"reason": args.reason}
        me = decider(args) if args.verb == "handover" else holder(args)
        body = {"session": me["session"]} | ({"reason": args.reason} if getattr(args, "reason", None) else {})
        if args.verb == "handover":
            body["harness"] = me["harness"]
            body["to"] = {"session": args.to_session, "harness": args.to_harness or "other"} | (
                {"login": args.to_login} if args.to_login else {}) | ({"effort": args.to_effort} if args.to_effort else {})
        return f"/api/controller/{args.verb}", body
    if args.verb == "withdraw":
        return f"/api/requests/{args.id}/withdraw", {"session": holder(args)["session"]} | (
            {"reason": args.reason} if args.reason else {})
    body = {"request_id": secrets.token_hex(16), "holder": holder(args), "summary": args.summary,
            "ttl": claims.parse_duration(args.ttl),
            "kind": {"preempt": "preempt", "exception": "exception", "ask": "question"}[args.verb]}
    if args.verb == "preempt":
        body["claim"] = args.claim
        if args.shorten_to:
            body["shorten_to"] = claims.parse_duration(args.shorten_to)
    elif args.resource:
        body["resources"] = args.resource
    return "/api/requests", body
