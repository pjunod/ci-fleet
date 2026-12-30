"""`ci-fleet mcp`: the fleet coordinator as MCP tools, over stdio, for Claude Code, Codex and other harnesses.

    ci-fleet mcp [--session ID --harness claude|codex|human|other]   # the server a harness launches
    ci-fleet mcp config --harness claude|codex                       # print how to register it; edits nothing

Each tool is one call to the collector's HTTP API, through the same client,
token and text as the `ci-fleet` CLI (cifleet/claims_cli.py): the collector
decides every grant and refusal, and this server keeps no state of its own
beyond the identity it sends. The forge token comes from $FORGEJO_TOKEN or
`token_file` in ci-fleet.fleet.json, never from a tool argument. The holder
is this session: --session if the launch names one, else $CLAUDE_CODE_SESSION_ID
or $CODEX_THREAD_ID, else an ID made for this server process, with the harness
taken from the client's name when nothing names it. See docs/OPERATIONS.md, "MCP server".

The protocol is implemented here rather than with an MCP SDK: the server
needs only stdio JSON-RPC and tools, the repository is standard library only,
and the Python SDK would add pydantic, anyio and an HTTP stack to a tool
every agent host runs. It speaks both eras of the specification: 2026-07-28
(no handshake; every request carries its version in `_meta`) and the
`initialize` handshake of 2025-11-25 and earlier.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import sys
import traceback
from pathlib import Path
from typing import Callable

from . import access, access_cli, claims, claims_cli, controller_cli, explain

NAME = "ci-fleet"
VERSION = "1.0.0"
MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_CLIENT = "io.modelcontextprotocol/clientInfo"
META_SERVER = "io.modelcontextprotocol/serverInfo"
MAX_LINE = 1024 * 1024
LIST_TTL_MS = 3_600_000  # the tool set is fixed for the life of the process

INSTRUCTIONS = """\
ci-fleet coordinates agent sessions on the shared CI fleet; ci-fleetd keeps the ledger.
Before using or changing a fleet host: call `brief`. Before running work on a host outside CI: \
`claim_request`, then `access_grant` for SSH to it (not the shared deploy key; also for a granted \
intent's host), and `claim_release` when done. Before restarting, reconfiguring or redeploying \
anything on the fleet: `intent_declare`, and `intent_close` after. A refusal names who holds what \
until when: wait, pick another host, or ask that holder; do not work around it. For a heavy build, \
prefer `ci-fleet compile submit` (a leased VM) over claiming a host."""


class Refusal(Exception):
    """Arguments a tool cannot send: told to the model as a tool error it can correct."""


# -- input schemas ----------------------------------------------------------------

def anchored(pattern: re.Pattern) -> str:
    return f"^(?:{pattern.pattern})$"


ID = {"type": "string", "pattern": "^[0-9a-f]{32}$", "description": "The hold's 32-hex ID, as granted or listed"}
TTL = {"type": "string", "pattern": r"^\d{1,6}[smh]?$",
       "description": f"How long to hold it from now: 45m, 2h, 90s ({claims.MIN_TTL // 60} min to "
                      f"{claims.MAX_TTL // 3600} h; renew before it passes)"}
EFFORT = {"type": "string", "pattern": anchored(claims.EFFORT),
          "description": "Effort registry ID this work belongs to"}
HISTORY = {"type": "integer", "minimum": 0, "maximum": 100, "default": 0,
           "description": "Also list this many recently ended holds"}
REASON = {"type": "string", "minLength": 1, "maxLength": 200, "description": "Why it ends (journaled)"}
FORCE = {"type": "boolean", "default": False,
         "description": "End a hold another session of the same login made, e.g. one whose session is gone. "
                        "Needs a reason; never use it to get past someone else's live work"}


def obj(properties: dict | None = None, required: tuple = ()) -> dict:
    schema = {"type": "object", "properties": properties or {}, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return schema


def check(value, schema: dict, where: str = "arguments") -> None:
    """The subset of JSON Schema these tools use; the collector validates again on its side."""
    kind = schema.get("type")
    types = {"object": dict, "string": str, "array": list, "boolean": bool}
    if kind == "integer":
        if type(value) is not int:
            raise Refusal(f"{where} must be a whole number")
        if not schema.get("minimum", value) <= value <= schema.get("maximum", value):
            raise Refusal(f"{where} must be {schema['minimum']}..{schema['maximum']}")
    elif kind in types and type(value) is not types[kind]:
        raise Refusal(f"{where} must be a{'n' if kind[0] in 'ao' else ''} {kind}")
    if kind == "string":
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value)):
            raise Refusal(f"{where} must be {schema.get('minLength', 0)}-{schema['maxLength']} characters")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise Refusal(f"{where} {value!r} is not valid: {schema.get('description', schema['pattern'])}")
    if "enum" in schema and value not in schema["enum"]:
        raise Refusal(f"{where} is one of {', '.join(map(str, schema['enum']))}")
    if kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            raise Refusal(f"{where} takes {schema.get('minItems', 0)}-{schema['maxItems']} items")
        for index, item in enumerate(value):
            check(item, schema["items"], f"{where}[{index}]")
    if kind == "object":
        properties = schema.get("properties", {})
        unknown = sorted(set(value) - set(properties))
        if unknown:
            raise Refusal(f"unknown argument(s): {', '.join(unknown)}; this tool takes "
                          + (", ".join(properties) or "no arguments"))
        missing = [name for name in schema.get("required", ()) if name not in value]
        if missing:
            raise Refusal(f"missing argument(s): {', '.join(missing)}")
        for name, item in value.items():
            check(item, properties[name], name)


# -- tools --------------------------------------------------------------------------

class Tool:
    def __init__(self, name: str, title: str, description: str, schema: dict,
                 run: Callable[["Server", dict], tuple[str, bool]], *, read_only: bool = False,
                 destructive: bool = False, idempotent: bool = False):
        self.name, self.title, self.description, self.schema, self.run = name, title, description, schema, run
        self.annotations = {"title": title, "readOnlyHint": read_only, "destructiveHint": destructive,
                            "idempotentHint": read_only or idempotent, "openWorldHint": False}

    def listing(self) -> dict:
        return {"name": self.name, "title": self.title, "description": self.description,
                "inputSchema": self.schema, "annotations": self.annotations}


def read(server: "Server", path: str) -> dict:
    status, value = server.client().call(path)
    if status != 200:
        raise claims_cli.Unavailable(value.get("error") or f"HTTP {status}")
    return value


def answer(server: "Server", status: int, value: dict) -> tuple[str, bool]:
    """The CLI's words for a grant, a change, a pending intent or a refusal.

    200 is done and 202 is filed for the controller; anything else is a tool error.
    """
    if status >= 500:
        return server_failure(value), True
    text = claims_cli.outcome(status, value)
    hold = value.get("claim") or {}
    if status == 200 and hold.get("holder"):
        text += f"\nHeld by {claims_cli.who(hold['holder'])}."
    elif value.get("pending"):
        text += (f"\nWith these tools: request_show {value['request']['id']}. "
                 "Change nothing until it is approved.")
    elif status == 403:
        text += acting(server)
    return text, status not in (200, 202)


def server_failure(value: dict) -> str:
    return (f"the collector failed ({value.get('error') or 'server error'}): this may or may not have been "
            "recorded. Check claims, intents or request_show before asking again.")


def acting(server: "Server") -> str:
    return f"\nThis server acts as {server.holder()['harness']}/{server.session}."


def duration(arguments: dict, key: str = "ttl") -> int:
    try:
        return claims.parse_duration(arguments[key])
    except claims.ClaimError as error:
        raise Refusal(str(error)) from None


def ending(arguments: dict) -> dict:
    if arguments.get("force") and not arguments.get("reason"):
        raise Refusal("force needs a reason")
    return {k: v for k, v in (("reason", arguments.get("reason")), ("force", arguments.get("force") or None))
            if v is not None}


def make(server: "Server", collection: str, arguments: dict, fields: dict) -> tuple[str, bool]:
    who = server.holder() | ({"effort": arguments["effort"]} if arguments.get("effort") else {})
    return answer(server, *claims_cli.make(server.client(), collection, who, duration(arguments), fields))


def change(server: "Server", collection: str, verb: str, arguments: dict, fields: dict) -> tuple[str, bool]:
    return answer(server, *claims_cli.change(server.client(), collection, arguments["id"], verb,
                                             server.session, fields))


def claim_request(server: "Server", arguments: dict) -> tuple[str, bool]:
    try:
        need = claims.parse_need(f"mem={arguments['memory']},cpu={arguments.get('cpus', 0)}")
    except claims.ClaimError as error:
        raise Refusal(str(error)) from None
    fields = {"purpose": arguments["purpose"], "need": need} | (
        {"host": arguments["host"]} if arguments.get("host") else {}) | (
        {"pause": arguments["pause"]} if arguments.get("pause") else {})
    return make(server, "claims", arguments, fields)


def intent_declare(server: "Server", arguments: dict) -> tuple[str, bool]:
    fields = {"summary": arguments["summary"], "resources": arguments["resources"],
              "disruptive": arguments.get("disruptive", True)}
    if arguments.get("wait"):
        fields["wait"] = duration(arguments, "wait")
    return make(server, "intents", arguments, fields)


def drift_text(server: "Server", arguments: dict) -> tuple[str, bool]:
    return explain.drift(read(server, "/api/drift?format=json")), False


def activity_text(server: "Server", arguments: dict) -> tuple[str, bool]:
    value = read(server, "/api/activity")
    return explain.activity({"activity": value, "generated": value["generated"]}), False


LEDGER = (
    Tool("brief", "Fleet brief",
         "Read this before compiling on, restarting, changing or logging in to any CI fleet host. Shows each "
         "host's memory and CPUs left after CI promises and claims, busy and paused runners, every active "
         "host claim and change intent with its holder and expiry, waiting CI jobs and why, the Firecracker "
         "scheduler and the AWS overflow pools.",
         obj(), lambda server, a: (claims_cli.brief_text(read(server, "/api/brief")) + acting(server), False),
         read_only=True),
    Tool("claims", "Host claims",
         "List active host claims (who holds room on which host, for what, until when); `history` adds "
         "recently ended ones. Use it to find your own claim IDs or who holds a host.",
         obj({"history": HISTORY}),
         lambda server, a: (claims_cli.listing(read(server, f"/api/claims?history={a.get('history', 0)}"),
                                               "host"), False), read_only=True),
    Tool("intents", "Change intents",
         "List active infrastructure change intents (who is about to change which host, runner, pool, "
         "Firecracker or overflow resource, until when); `history` adds recently ended ones.",
         obj({"history": HISTORY}),
         lambda server, a: (claims_cli.listing(read(server, f"/api/intents?history={a.get('history', 0)}"),
                                               "intent"), False), read_only=True),
    Tool("drift", "Fleet drift",
         "Where the live fleet differs from what it should be: roster drift, runners that differ from their "
         "label contract, and unclaimed activity (logins and heavy processes on a host that no claim or CI "
         "job accounts for), each with its fix.",
         obj(), drift_text, read_only=True),
    Tool("activity", "Host activity",
         "Activity on fleet hosts outside CI: what is unclaimed, what is attributed to which claim or CI job, "
         "whether each host claim is in use or idle, and hosts that cannot be observed.",
         obj(), activity_text, read_only=True),
    Tool("claim_request", "Request a host claim",
         "Ask the coordinator for room on a fleet host before running work there outside CI (a build, a "
         "benchmark, a long test). It grants the fitting host with the most room, or the host you name, or "
         "refuses and names what is in the way. A claim is admission, not a limit: run the work inside the "
         "MemoryMax wrapper the grant prints. Release it when done. For a heavy build, prefer "
         "`ci-fleet compile submit`, which needs no claim.",
         obj({"memory": {"type": "string", "pattern": r"^\d{1,7}[MGTmgt]?[iI]?[bB]?$",
                         "description": "Peak memory the work needs: 32G, 4096M (bare number = GiB)"},
              "cpus": {"type": "integer", "minimum": 0, "maximum": claims.MAX_CPUS, "default": 0,
                       "description": "CPU cores it needs"},
              "ttl": TTL,
              "purpose": {"type": "string", "minLength": 1, "maxLength": 200,
                          "description": "What the work is, for whoever reads the brief"},
              "host": {"type": "string", "pattern": anchored(claims.HOST),
                       "description": "Only this host (its name, alias or a host name); omit to let it choose"},
              "pause": {"type": "string", "pattern": anchored(claims.HOST),
                        "description": "Only when a refusal says draining this runner would free the room: ask the "
                                       "controller to have it paused for this claim. If approved, the runner "
                                       "finishes its job, the claim starts (`claims` shows it), and the runner "
                                       "resumes by itself when the claim ends"},
              "effort": EFFORT}, ("memory", "ttl", "purpose")),
         claim_request),
    Tool("claim_renew", "Renew a host claim",
         "Extend one of this session's host claims to a new TTL from now (up to 72 h after it was made).",
         obj({"id": ID, "ttl": TTL}, ("id", "ttl")),
         lambda server, a: change(server, "claims", "renew", a, {"ttl": duration(a)}), idempotent=True),
    Tool("claim_release", "Release a host claim",
         "Give back a host claim as soon as the work on that host is finished, so others can use the room.",
         obj({"id": ID, "reason": REASON, "force": FORCE}, ("id",)),
         lambda server, a: change(server, "claims", "release", a, ending(a)), destructive=True, idempotent=True),
    Tool("intent_declare", "Declare a change intent",
         "Declare an infrastructure change before making it: restarting or reconfiguring a host, runner, "
         "runner pool, Firecracker worker, the AWS overflow or the forge. If it overlaps another session's "
         "intent, or a host claim on a host this disruptive change names, it is not granted: it is filed in the "
         "controller's inbox as pending, and you wait for its decision. Close it when the change is done.",
         obj({"resources": {"type": "array", "minItems": 1, "maxItems": claims.MAX_INTENT_RESOURCES,
                            "items": {"type": "string", "pattern": anchored(claims.RESOURCE),
                                      "description": "type:name, type one of " + ", ".join(claims.RESOURCE_TYPES)},
                            "description": "What the change touches, e.g. host:host2, runner:gha-host2-01, pool:heavy"},
              "ttl": TTL,
              "summary": {"type": "string", "minLength": 1, "maxLength": 200,
                          "description": "What will change and why"},
              "disruptive": {"type": "boolean", "default": True,
                             "description": "false only if work on these resources keeps running through it"},
              "wait": dict(TTL, description="If it overlaps other holds it is filed for the controller: how long "
                                            "it may wait there (default 12 h)"),
              "effort": EFFORT}, ("resources", "ttl", "summary")),
         intent_declare),
    Tool("intent_renew", "Renew a change intent",
         "Extend one of this session's change intents to a new TTL from now.",
         obj({"id": ID, "ttl": TTL}, ("id", "ttl")),
         lambda server, a: change(server, "intents", "renew", a, {"ttl": duration(a)}), idempotent=True),
    Tool("intent_close", "Close a change intent",
         "Close a change intent once the change is finished (or abandoned).",
         obj({"id": ID, "reason": REASON, "force": FORCE}, ("id",)),
         lambda server, a: change(server, "intents", "close", a, ending(a)), destructive=True, idempotent=True),
)

def as_args(server: "Server", command: str, verb: str, arguments: dict, **fields) -> argparse.Namespace:
    """The controller CLI's arguments for this session, so its routes and bodies are the ones used here."""
    return argparse.Namespace(command=command, verb=verb, session=server.session,
                              harness=server.holder()["harness"], effort=arguments.get("effort"), json=False, **fields)


def controller_write(server: "Server", args: argparse.Namespace) -> tuple[str, bool]:
    status, value = controller_cli.write(server.client(), args)
    if status >= 500:
        return server_failure(value), True
    return controller_cli.outcome(status, value) + (acting(server) if status == 403 else ""), status != 200


def request_file(server: "Server", arguments: dict) -> tuple[str, bool]:
    kind = arguments["kind"]
    if (kind == "preempt") != ("claim" in arguments) or ("shorten_to" in arguments and kind != "preempt"):
        raise Refusal("claim (and optionally shorten_to) go with kind preempt, and only with it")
    if kind == "preempt" and arguments.get("resources"):
        raise Refusal("a preempt request names its claim, not resources")
    duration(arguments | {"ttl": arguments.get("ttl", "2h")})
    if "shorten_to" in arguments:
        duration(arguments, "shorten_to")
    args = as_args(server, "request", {"question": "ask"}.get(kind, kind), arguments, summary=arguments["summary"],
                   ttl=arguments.get("ttl", "2h"), claim=arguments.get("claim"),
                   shorten_to=arguments.get("shorten_to"), resource=arguments.get("resources"))
    return controller_write(server, args)


def decide(verb: str):
    def run(server: "Server", arguments: dict) -> tuple[str, bool]:
        return controller_write(server, as_args(server, "controller", verb, arguments, id=arguments["id"],
                                                reason=arguments["reason"]))
    return run


def role(verb: str):
    def run(server: "Server", arguments: dict) -> tuple[str, bool]:
        return controller_write(server, as_args(server, "controller", verb, arguments,
                                                reason=arguments.get("reason")))
    return run


def request_show(server: "Server", arguments: dict) -> tuple[str, bool]:
    status, value = server.client().call(f"/api/requests/{arguments['id']}")
    if status != 200:
        return f"refused: {value.get('error') or status}", True
    return "\n".join(controller_cli.request_lines(value["request"], value["now"])), False


def request_withdraw(server: "Server", arguments: dict) -> tuple[str, bool]:
    return controller_write(server, as_args(server, "request", "withdraw", arguments, id=arguments["id"],
                                            reason=arguments.get("reason")))


DECISION = obj({"id": ID | {"description": "The request's 32-hex ID, from controller_inbox"},
                "reason": {"type": "string", "minLength": 1, "maxLength": 500,
                           "description": "Why, for the requester and the journal"}}, ("id", "reason"))

CONTROLLER = (
    Tool("request_file", "Ask the fleet controller",
         "File a request in the fleet controller's inbox: `preempt` asks for a host claim to be ended or "
         "shortened (name `claim`, optionally `shorten_to`), `exception` asks for something the rules refuse, "
         "`question` asks anything about the fleet. It waits up to `ttl` for a decision; follow it with "
         "request_show. Change intents that overlap holds are filed by intent_declare itself.",
         obj({"kind": {"type": "string", "enum": ["preempt", "exception", "question"]},
              "summary": {"type": "string", "minLength": 1, "maxLength": 500,
                          "description": "What you need and why, for the controller"},
              "claim": ID | {"description": "preempt: the host claim to end or shorten"},
              "shorten_to": dict(TTL, description="preempt: shorten the claim to this much from now instead of "
                                                  "ending it"),
              "resources": {"type": "array", "maxItems": claims.MAX_INTENT_RESOURCES,
                            "items": {"type": "string", "pattern": anchored(claims.RESOURCE)},
                            "description": "exception or question: what it is about, e.g. host:host2"},
              "ttl": dict(TTL, description="How long it waits for a decision (default 2h)"),
              "effort": EFFORT}, ("kind", "summary")),
         request_file),
    Tool("request_show", "Show a controller request",
         "Where one of the controller's requests stands: pending, queued, approved, denied, expired or "
         "withdrawn, what conflicts with it, and who decided why. Use it to follow your own pending intent or "
         "request.",
         obj({"id": ID | {"description": "The request's 32-hex ID"}}, ("id",)), request_show, read_only=True),
    Tool("request_withdraw", "Withdraw a controller request",
         "Withdraw one of this session's own requests (or pending intents) that is no longer needed.",
         obj({"id": ID, "reason": REASON}, ("id",)), request_withdraw, destructive=True, idempotent=True),
    Tool("controller_inbox", "Controller role and inbox",
         "Who holds the fleet controller role and until when, and its inbox: open requests (pending and "
         "queued) with their conflicts; `history` adds recently decided ones. The controller reads this to work "
         "the inbox.",
         obj({"history": HISTORY}),
         lambda server, a: (controller_cli.inbox_text(read(server, f"/api/controller/inbox?history="
                                                                   f"{a.get('history', 0)}")), False),
         read_only=True),
    Tool("controller_take", "Take the controller role",
         "Take the fleet controller role for this session, only when asked to act as controller. Refused while "
         "another session holds it. Holding it means heartbeating and working the inbox until you release it.",
         obj({"effort": EFFORT}), role("take")),
    Tool("controller_heartbeat", "Controller heartbeat",
         "Keep this session's controller role alive. Call it at least every third of the role's timeout, or "
         "the role lapses and frees itself.",
         obj(), role("heartbeat"), idempotent=True),
    Tool("controller_release", "Release the controller role",
         "Give up the controller role before this session stops or when it no longer works the inbox.",
         obj({"reason": REASON}), role("release"), destructive=True, idempotent=True),
    Tool("request_approve", "Approve a request (controller)",
         "As the live controller, approve a request: a pending intent is admitted, a preempt ends or shortens "
         "its claim. Give a reason.", DECISION, decide("approve")),
    Tool("request_queue", "Queue a request (controller)",
         "As the live controller, defer a request with a reason. A queued intent is admitted by itself once "
         "nothing it overlaps is active; any other kind stays open until you decide it or it expires.",
         DECISION, decide("queue")),
    Tool("request_deny", "Deny a request (controller)",
         "As the live controller, deny a request; the requester sees the reason.", DECISION, decide("deny"),
         destructive=True),
)

def access_command(server: "Server", argv: list[str], *, who: bool = True) -> tuple[str, bool]:
    """Run `ci-fleet access` for this session, so its key handling, bodies and words are the ones used here.

    Every option value goes in as ``--name=value`` and the one positional
    argument is a 32-hex ID, so nothing can be read as another option; the
    schemas have already checked each value.
    """
    if who:
        argv = argv + [f"--session={server.session}", f"--harness={server.holder()['harness']}"]
    lines: list[str] = []
    try:
        code = access_cli.main(argv, server.load_config, client=server.client(), out=lines.append)
    except SystemExit:  # argparse: an argument the schema should have refused
        raise Refusal("the access command did not accept these arguments") from None
    text = "\n".join(lines)
    if code == 2 and who:
        text += ("\nThe outcome is unknown: if the collector failed or did not answer, this may or may not have "
                 "been recorded. Check access_grants once it answers before asking again.")
    elif code == 1 and who:  # a refused grant or revoke: say which session asked
        text += acting(server)
    return text, code != 0


def access_grant(server: "Server", arguments: dict) -> tuple[str, bool]:
    if "ttl" in arguments:
        duration(arguments)
    argv = ["grant", f"--claim={arguments['claim']}"]
    argv += [f"--{name}={arguments[name]}" for name in ("host", "user", "ttl") if arguments.get(name)]
    return access_command(server, argv)


def access_revoke(server: "Server", arguments: dict) -> tuple[str, bool]:
    fields = ending(arguments)
    argv = ["revoke", arguments["id"]] + ([f"--reason={fields['reason']}"] if "reason" in fields else [])
    return access_command(server, argv + (["--force"] if fields.get("force") else []))


ACCESS = (
    Tool("access_grant", "Get brokered SSH access",
         "After a host claim or change intent is granted, get short-lived SSH access to its host: a certificate "
         "for a key pair made on this machine for this session (the private key never leaves it). It answers "
         "with the exact ssh command. A certificate keeps the expiry it was issued with: after renewing the "
         "claim, call this again for a new one. Revoke it when done. Use this instead of the shared deploy key, "
         "which enforcing hosts refuse.",
         obj({"claim": ID | {"description": "The active claim or intent ID this session holds"},
              "host": {"type": "string", "pattern": anchored(access.HOST),
                       "description": "Which host, for an intent that names several"},
              "user": {"type": "string", "pattern": anchored(access.USER),
                       "description": "Login user (default: the collector's access.login_user)"},
              "ttl": dict(TTL, description="Shorter than the claim, e.g. 45m (default: the claim's expiry, "
                                           "capped by the collector's max_grant_seconds)")},
             ("claim",)),
         access_grant),
    Tool("access_grants", "SSH access grants",
         "List active brokered SSH grants (who, which host and user, for which claim, until when, open "
         "connections); `history` adds ended ones.",
         obj({"history": HISTORY}),
         lambda server, a: access_command(server, ["grants", f"--history={a.get('history', 0)}"], who=False),
         read_only=True),
    Tool("access_revoke", "Revoke an SSH access grant",
         "End one of this session's SSH grants once it is no longer needed (the host drops it at its agent's "
         "next report). The live controller may revoke any grant.",
         obj({"id": ID | {"description": "The grant's 32-hex ID"}, "reason": REASON, "force": FORCE}, ("id",)),
         access_revoke, destructive=True, idempotent=True),
    Tool("access_status", "SSH access status and mode",
         "The enforcement mode (off, detect or enforce, fleet-wide and per host) and each host's readiness: what "
         "its agent applied, whether it trusts the coordinator's CA, the break-glass check, and shared-key use. "
         "Read-only: changing the mode is for a person, with the CLI.",
         obj(), lambda server, a: access_command(server, ["status"], who=False), read_only=True),
)

TOOLS = {tool.name: tool for tool in LEDGER + CONTROLLER + ACCESS}


# -- the server ---------------------------------------------------------------------

def harness_of(client_name: str) -> str:
    name = client_name.lower()
    return "claude" if "claude" in name else "codex" if "codex" in name else "other"


class Server:
    def __init__(self, load_config: Callable[[], dict], *, session: str | None = None,
                 harness: str | None = None, client=None):
        self.load_config, self._client = load_config, client
        self.session, self._harness = claims_cli.session_of(session, harness)
        if self.session and not claims.SESSION.fullmatch(self.session):
            print(f"ci-fleet mcp: ignoring a session ID the coordinator would refuse ({self.session!r})",
                  file=sys.stderr)
            self.session = None
        if not self.session:  # nothing names this session: this process is the session's server
            self.session = "mcp-" + secrets.token_hex(8)
        self.client_name = ""

    def client(self):
        return self._client or claims_cli.Client(self.load_config())

    def holder(self) -> dict:
        return {"harness": self._harness or harness_of(self.client_name), "session": self.session}

    # JSON-RPC
    def handle(self, message) -> dict | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return error(None, -32600, "a JSON-RPC 2.0 message object (batches are not supported)")
        if "method" not in message:
            return None  # a response: this server sends no requests, so there is nothing to match
        method, params = message["method"], message.get("params", {})
        if "id" not in message:
            return None  # notifications (initialized, cancelled, ...) need no answer
        ident = message["id"]
        if not isinstance(method, str) or not isinstance(params, dict):
            return error(ident, -32600, "method is a string and params an object")
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        modern = META_VERSION in meta
        if modern:
            if meta[META_VERSION] != MODERN:
                return error(ident, -32022, "Unsupported protocol version",  # older versions: initialize
                             {"supported": [MODERN], "requested": meta[META_VERSION]})
            if not isinstance(meta.get(META_CAPABILITIES), dict):
                return error(ident, -32602, f"_meta needs {META_CAPABILITIES}")
            client = meta.get(META_CLIENT)
            if isinstance(client, dict) and isinstance(client.get("name"), str):
                self.client_name = client["name"]
        try:
            if method == "initialize":
                return reply(ident, self.initialize(params))
            if method == "ping" and not modern:
                return reply(ident, {})
            if method == "server/discover":
                return reply(ident, self.finish({"supportedVersions": [MODERN],
                                                 "capabilities": {"tools": {}}, "instructions": INSTRUCTIONS,
                                                 "ttlMs": LIST_TTL_MS, "cacheScope": "public"}, True))
            if method == "tools/list":
                listing = {"tools": [tool.listing() for tool in TOOLS.values()]}
                if modern:
                    listing |= {"ttlMs": LIST_TTL_MS, "cacheScope": "public"}
                return reply(ident, self.finish(listing, modern))
            if method == "tools/call":
                name = params.get("name")
                tool = TOOLS.get(name) if isinstance(name, str) else None
                if tool is None:
                    return error(ident, -32602, f"Unknown tool: {name}")
                arguments = params.get("arguments") or {}
                return reply(ident, self.finish(self.call(tool, arguments), modern))
        except Exception:  # noqa: BLE001 - one broken request must not end the session's server
            traceback.print_exc(file=sys.stderr)
            return error(ident, -32603, "internal error in the ci-fleet MCP server (details on its stderr)")
        return error(ident, -32601, f"Method not found: {method}")

    def initialize(self, params: dict) -> dict:
        requested = params.get("protocolVersion")
        client = params.get("clientInfo")
        if isinstance(client, dict) and isinstance(client.get("name"), str):
            self.client_name = client["name"]
        return {"protocolVersion": requested if requested in LEGACY else LEGACY[0], "capabilities": {"tools": {}},
                "serverInfo": {"name": NAME, "title": "ci-fleet coordinator", "version": VERSION},
                "instructions": INSTRUCTIONS}

    @staticmethod
    def finish(result: dict, modern: bool) -> dict:
        if modern:
            result |= {"resultType": "complete", "_meta": {META_SERVER: {"name": NAME, "version": VERSION}}}
        return result

    def call(self, tool: Tool, arguments) -> dict:
        try:
            check(arguments, tool.schema)
            text, failed = tool.run(self, arguments)
        except Refusal as refusal:
            text, failed = f"not sent: {refusal}", True
        except claims_cli.Unavailable as unavailable:
            text, failed = (f"ci-fleet: {unavailable}. The coordinator did not answer, so this is not a grant: do "
                            "not use or change fleet hosts until it answers, then check claims, intents or "
                            "request_show in case a write was recorded."), True
        return {"content": [{"type": "text", "text": text}], "isError": failed}

    def serve(self, source, sink) -> None:
        """One JSON-RPC message per line until stdin closes; only MCP messages go to stdout."""
        while True:
            line = source.readline(MAX_LINE + 1)
            if not line:
                return
            if len(line) > MAX_LINE and not line.endswith(b"\n"):
                while (rest := source.readline(MAX_LINE)) and not rest.endswith(b"\n"):
                    pass
                response = error(None, -32600, f"messages are at most {MAX_LINE} bytes")
            elif not line.strip():
                continue
            else:
                try:
                    message = json.loads(line)
                except (ValueError, RecursionError):
                    response = error(None, -32700, "Parse error")
                else:
                    try:
                        response = self.handle(message)
                    except Exception:  # noqa: BLE001 - nothing one message holds may end the server
                        traceback.print_exc(file=sys.stderr)
                        response = error(message.get("id") if isinstance(message, dict) else None, -32603,
                                         "internal error in the ci-fleet MCP server (details on its stderr)")
            if response is not None:
                sink.write(json.dumps(response, separators=(",", ":"), ensure_ascii=False).encode() + b"\n")
                sink.flush()


def reply(ident, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def error(ident, code: int, message: str, data=None) -> dict:
    body = {"code": code, "message": message} | ({"data": data} if data is not None else {})
    return {"jsonrpc": "2.0", "id": ident, "error": body}


# -- registration -------------------------------------------------------------------

def registration(harness: str, script: Path) -> str:
    """How to register this server in ``harness``; printed for the user to run, never applied here."""
    command = [sys.executable, str(script), "mcp"]
    if harness == "claude":
        entry = {"type": "stdio", "command": command[0], "args": command[1:]}
        return "\n".join([
            "# Claude Code: register for every project (user scope); nothing has been changed.",
            "claude mcp add --scope user --transport stdio ci-fleet -- " + shlex.join(command),
            "",
            "# or share it with a project in its .mcp.json:",
            json.dumps({"mcpServers": {"ci-fleet": entry}}, indent=2),
            "",
            "# check: claude mcp get ci-fleet   (or /mcp in a session)",
            "# The token comes from FORGEJO_TOKEN in Claude Code's environment, or token_file in",
            f"# {script.parent / 'ci-fleet.fleet.json'}; do not put it in this configuration.",
        ])
    return "\n".join([
        "# Codex: add to ~/.codex/config.toml (or a trusted project's .codex/config.toml); nothing has been changed.",
        "[mcp_servers.ci-fleet]",
        f"command = {json.dumps(command[0])}",
        f"args = {json.dumps(command[1:])}",
        "# Codex passes MCP servers a filtered environment: forward the token and session by name.",
        'env_vars = ["FORGEJO_TOKEN", "CODEX_THREAD_ID", "CI_FLEET_URL", "CI_FLEET_CLI_CONFIG"]',
        "",
        "# or: codex mcp add ci-fleet -- " + shlex.join(command) + "   (then add env_vars as above)",
        "# check: codex mcp list   (or /mcp in a session)",
        f"# Without FORGEJO_TOKEN, token_file in {script.parent / 'ci-fleet.fleet.json'} is read.",
    ])


def main(argv: list[str], load_config: Callable[[], dict], script: Path) -> int:
    root = argparse.ArgumentParser(prog="ci-fleet mcp", description=__doc__,
                                   formatter_class=argparse.RawDescriptionHelpFormatter)
    root.add_argument("--session", help="the holder session (default: $CLAUDE_CODE_SESSION_ID or $CODEX_THREAD_ID)")
    root.add_argument("--harness", choices=[h for h in claims.HARNESSES if h != "human"],
                      help="an agent harness; a person decides with the CLI, never through this server")
    commands = root.add_subparsers(dest="command")
    config = commands.add_parser("config", help="print how to register this server; edits no settings")
    config.add_argument("--harness", dest="target", choices=("claude", "codex"), required=True)
    args = root.parse_args(argv)
    if args.command == "config":
        print(registration(args.target, script))
        return 0
    if args.session and not claims.SESSION.fullmatch(args.session):
        root.error("--session is letters, digits and _.:- (at most 128)")
    # stdout carries only MCP messages: the protocol keeps its own copy, and fd 1 (what child processes
    # such as ssh-keygen and any stray print inherit) becomes stderr.
    protocol = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    with protocol:
        Server(load_config, session=args.session, harness=args.harness).serve(sys.stdin.buffer, protocol)
    return 0
