"""`ci-fleet claim|claims|intent|intents|brief`: the coordination ledger from any agent session.

    ci-fleet brief                                        # hosts, holds, waiting jobs, overflow
    ci-fleet claim request --need mem=32G,cpu=8 --ttl 2h --purpose "plurx release build" [--host host2]
    ci-fleet claim renew ID --ttl 2h | claim release ID [--reason ...] [--force]
    ci-fleet claims [--history 10] [--json]
    ci-fleet intent declare --resource host:host2 --resource runner:60 --ttl 45m --summary "..." [--non-disruptive]
                                                          [--wait 2h]   # how long it may wait for the controller
    ci-fleet intent renew ID --ttl 30m | intent close ID
    ci-fleet intents [--history 10] [--json]

Writes use your forge token ($FORGEJO_TOKEN, else `token_file` in
ci-fleet.fleet.json). The holder is this session: the harness and session
come from $CLAUDE_CODE_SESSION_ID or $CODEX_THREAD_ID unless --harness and
--session name them; --effort ties the hold to an effort ID. Exit status: 0
granted or done, 1 refused, 2 the request could not be made, 3 an intent
that overlaps active holds is waiting in the controller's inbox (it prints the
request; `ci-fleet request wait ID` follows it).
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import time
import urllib.error
import urllib.request

from . import claims
from .lane_cli import NoRedirect


class Unavailable(RuntimeError):
    pass


def token_of(config: dict) -> str:
    token = os.environ.get("FORGEJO_TOKEN", "").strip()
    if not token and config.get("token_file"):
        try:
            with open(os.path.expanduser(os.path.expandvars(config["token_file"]))) as source:
                token = source.read(1025).strip()
        except OSError as error:
            raise Unavailable(f"cannot read token_file ({error.strerror})") from None
    if not token or len(token) > 1024:
        raise Unavailable("set FORGEJO_TOKEN or token_file in ci-fleet.fleet.json to write")
    return token


class Client:
    def __init__(self, config: dict):
        base = os.environ.get("CI_FLEET_URL") or config.get("collector")
        if not base:
            raise Unavailable("name the collector (`collector` in ci-fleet.fleet.json or $CI_FLEET_URL)")
        self.base = base.rstrip("/")
        handlers = [urllib.request.ProxyHandler({}), NoRedirect()]
        if config.get("collector_ca_file"):
            from .transport import client_context
            handlers.append(urllib.request.HTTPSHandler(context=client_context(config["collector_ca_file"])))
        self.opener = urllib.request.build_opener(*handlers).open
        self.config = config

    def call(self, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method="POST" if data else "GET")
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
            request.add_header("Authorization", "token " + token_of(self.config))
        try:
            with self.opener(request, timeout=30) as response:
                return response.status, json.loads(response.read(1024 * 1024) or b"{}")
        except urllib.error.HTTPError as error:
            with error:
                try:
                    return error.code, json.loads(error.read(65536) or b"{}")
                except ValueError:
                    return error.code, {"error": str(error.reason)}
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise Unavailable(f"collector unavailable ({error})") from None


def session_of(session: str | None = None, harness: str | None = None) -> tuple[str | None, str | None]:
    """This session and harness: as named, else from $CLAUDE_CODE_SESSION_ID or $CODEX_THREAD_ID."""
    if not session:
        for variable, name in (("CLAUDE_CODE_SESSION_ID", "claude"), ("CODEX_THREAD_ID", "codex")):
            if os.environ.get(variable):
                return os.environ[variable], harness or name
    return session, harness


def holder(args) -> dict:
    session, harness = session_of(args.session, args.harness)
    if not session:
        raise Unavailable("name this session with --session (no $CLAUDE_CODE_SESSION_ID or $CODEX_THREAD_ID)")
    return {"harness": harness or "other", "session": session} | ({"effort": args.effort} if args.effort else {})


def make(client: Client, collection: str, who: dict, ttl: int, fields: dict) -> tuple[int, dict]:
    """Request a claim or declare an intent (``collection`` claims|intents) for holder ``who``.

    A 5xx or a lost answer may come after the collector recorded the request;
    the same ``request_id`` sent once more replays it rather than making a
    second hold.
    """
    body = {"request_id": secrets.token_hex(16), "holder": who, "ttl": ttl} | fields
    path = f"/api/{collection}"
    try:
        status, value = client.call(path, body)
    except Unavailable:
        return client.call(path, body)
    if status >= 500:
        status, value = client.call(path, body)
    return status, value


def change(client: Client, collection: str, hold: str, verb: str, session: str, fields: dict) -> tuple[int, dict]:
    """Renew, release or close one hold as ``session``."""
    return client.call(f"/api/{collection}/{hold}/{verb}", {"session": session} | fields)


def when(epoch, now) -> str:
    stamp = time.strftime("%H:%M", time.localtime(epoch))
    left = epoch - now
    return f"{stamp} ({left // 60} min left)" if left >= 0 else f"{stamp} ({-left // 60} min ago)"


def hold_line(item: dict, now: int) -> str:
    who = item["holder"]
    held = f"{who['login']}/{who['harness']}/{who['session']}" + (f" [{who['effort']}]" if who.get("effort") else "")
    what = ", ".join(item["resources"])
    need = item.get("need") or {}
    size = f" mem={need['memory_mib'] // 1024}G cpu={need['cpus']}" if item["kind"] == "host" else (
        "" if item["disruptive"] else " non-disruptive")
    state = (f"until {when(item['expires_at'], now)}" if item["state"] == "active"
             else f"{item['state']} {when(item.get('ended_at') or item['expires_at'], now)}"
             + (f" by {item['ended_by']}" if item.get("ended_by") else ""))
    pause = item.get("pause")
    if pause and item["state"] == "active":
        if not pause["started_at"]:
            state = f"NOT STARTED, must start by {when(item['expires_at'], now)}"
        state += f"; pauses {pause['runner']}" + (f": {pause['note']}" if pause.get("note") else "")
    return f"  {item['id']}  {what}{size}  {held}  {state}\n      {item['purpose']}"


def who(item: dict) -> str:
    text = f"{item['login']}/{item['harness']}/{item['session']}"
    return text + (f" [{item['effort']}]" if item.get("effort") else "")


def minutes(seconds: int) -> str:
    return f"{seconds // 60} min" if seconds >= 120 else f"{seconds} s"


def role_line(role: dict, now: int) -> str:
    if role["state"] != "held":
        return ("Controller: vacant; conflicting intents wait in the inbox and claims follow policy "
                "(take it with `ci-fleet controller take`)")
    return (f"Controller: held by {who(role['holder'])} for {minutes(role['held_for'])}; last heartbeat "
            f"{minutes(now - role['heartbeat_at'])} ago, due in {minutes(max(0, role['heartbeat_due_at'] - now))}, "
            f"lapses in {minutes(max(0, role['lapses_at'] - now))}")


def listing(value: dict, kind: str) -> str:
    noun = "claims" if kind == "host" else "intents"
    lines = [f"Active {noun}: {len(value['active'])}"] + [hold_line(item, value["now"]) for item in value["active"]]
    if value["ended"]:
        lines += [f"Ended {noun} (latest {len(value['ended'])}):"] + [hold_line(i, value["now"]) for i in value["ended"]]
    return "\n".join(lines)


def outcome(status: int, value: dict) -> str:
    if value.get("pending") or value.get("request"):
        request = value["request"]
        if not value.get("pending"):
            return f"this request was filed as {request['id']}, which is now {request['state']}"
        lines = [f"pending: {value['reason']}; filed for the controller as request {request['id']}"]
        lines += [f"  in the way: {holder}" for holder in value.get("holders", [])]
        lines.append(f"Follow it: ci-fleet request wait {request['id']} --timeout 30m "
                     + ("(once approved, ci-fleet pauses the runner; then `ci-fleet claims` or `claim wait` shows "
                        "the claim start)" if (request.get("detail") or {}).get("host_claim") else
                        "(it is admitted on approval, or once nothing it overlaps is active)"))
        return "\n".join(lines)
    if value.get("granted") and value.get("replayed") and value["claim"]["state"] != "active":
        claim = value["claim"]
        return f"this request was granted as {claim['id']}, which is now {claim['state']}"
    if value.get("granted") and (value["claim"].get("pause") or {"started_at": 1})["started_at"] is None:
        return ("approved, but it has not started: do not use the host yet\n"
                f"{hold_line(value['claim'], int(time.time()))}\n"
                f"Wait for it: ci-fleet claim wait {value['claim']['id']} --timeout 2h")
    if value.get("granted"):
        claim = value["claim"]
        line = f"granted {claim['id']} on {', '.join(claim['resources'])} until {when(claim['expires_at'], int(time.time()))}"
        if "left_memory_mib" in value:
            line += f"; {value['left_memory_mib'] / 1024:.1f}G left there after it"
        if value.get("replayed"):
            line += " (already granted to this request)"
        if claim["kind"] == "host":
            line += ("\nA claim is admission, not a limit: run the build inside it, e.g. "
                     f"systemd-run --scope -p MemoryMax={claim['need']['memory_mib']}M -- <build>")
        return line
    if value.get("ok"):
        claim = value["claim"]
        return f"{claim['id']} {claim['state']}" + (f" until {when(claim['expires_at'], int(time.time()))}"
                                                    if claim["state"] == "active" else "")
    lines = [f"refused: {value.get('reason') or value.get('error') or status}"]
    lines += [f"  in the way: {holder}" for holder in value.get("holders", [])]
    for host in value.get("hosts", []):
        lines.append(f"  {host['host']}: {host['reason']}")
        lines += [f"    in the way: {holder}" for holder in host.get("holders", [])]
    return "\n".join(lines)


def pool_line(pool: dict, now: int) -> str:
    """`ci-nonvoter-heavy-amd64: 1 of 4 online (worker1 offline, unheld; worker5 paused by operator); 3 waiting`."""
    out = []
    for entry in pool["out"]:
        if entry["state"] == "paused":
            out.append(f"{entry['where']} paused" + (f" by {entry['by']}" if entry.get("by") else "")
                       + (" (" + " ".join(str(entry["reason"]).split())[:200] + ")" if entry.get("reason") else ""))
        elif entry["state"] == "standby":
            out.append(f"{entry['where']} parked standby")
        elif entry.get("known"):
            out.append(f"{entry['where']} offline, {entry['known']}")
        elif "held" not in entry:
            out.append(f"{entry['where']} offline")
        elif entry["held"]:
            left = max(0, entry["until"] - now)
            out.append(f"{entry['where']} offline, held by {entry['held_by']} for {left // 3600}h {left % 3600 // 60:02d}m")
        else:
            out.append(f"{entry['where']} offline, unheld")
    return (f"{pool['name']}: {pool['effective']} of {pool['registered']} online"
            + (f" ({'; '.join(out)})" if out else "") + (f"; {pool['waiting']} waiting" if pool["waiting"] else ""))


def _span(seconds: int) -> str:
    return f"{seconds // 3600}h" if seconds >= 3600 and not seconds % 3600 else \
        f"{seconds // 60}m" if seconds >= 60 else f"{seconds}s"


def tiers_line(tiers: list, label: str = "Tiers") -> str:
    """The Firecracker placement tiers, or the static runners' (`Runner tiers`): which take jobs now, and how
    far each gated one is from its thresholds."""
    parts, before = [], True
    for tier in tiers:
        gate, judged = tier.get("open_when") or {}, []
        if before:  # a tier behind a closed one was not judged on its own queue
            if "waiting" in gate:
                judged.append(f"{tier['waiting']} waiting of {gate['waiting']}")
            if "oldest_wait_seconds" in gate:
                judged.append(f"oldest {_span(tier['oldest_wait_seconds'])} of {_span(gate['oldest_wait_seconds'])}")
        parts.append(f"{tier['name']} {'open' if tier['open'] else 'closed'}"
                     + (f" ({', '.join(judged)})" if judged else ""))
        before = tier["open"]
    return f"{label}: " + "; ".join(parts)


def brief_text(value: dict) -> str:
    now = value["now"]
    lines = [f"Fleet brief ({value['snapshot_age']} s old snapshot)", "Hosts (memory left after CI promises and claims):"]
    for host in value["hosts"]:
        mem_total = host["mem_total"]
        memory = f"{mem_total / 2**30:5.1f}G" if mem_total is not None else "   n/a"
        state = host["blocked"] or f"{host['left_memory'] / 2**30:.1f}G / {host['left_cpus']} CPUs left"
        extra = []
        if host["busy_runners"]:
            extra.append("busy: " + ", ".join(host["busy_runners"]))
        if host["paused_runners"]:
            extra.append("paused: " + ", ".join(host["paused_runners"]))
        if host["claims"]:
            extra.append("claims: " + ", ".join(c[:8] for c in host["claims"]))
        if host["over_claim"]:
            extra.append("uses more than its claims")
        lines.append(f"  {host['host']:<14} {memory}  {state}" +
                     (f"  ({'; '.join(extra)})" if extra else ""))
    if value.get("pools"):
        lines.append("Pools (runners that can take a job now, of those registered):")
        lines += [f"  {pool_line(pool, now)}" for pool in value["pools"]]
    if value.get("runner_tiers"):
        lines.append(tiers_line(value["runner_tiers"]["tiers"], "Runner tiers"))
    lines.append(f"Host claims: {len(value['claims'])}")
    lines += [hold_line(dict(item, state="active"), now) for item in value["claims"]]
    lines.append(f"Change intents: {len(value['intents'])}")
    lines += [hold_line(dict(item, state="active"), now) for item in value["intents"]]
    if "controller" in value:
        counts = value["controller"]["inbox"]
        lines.append(role_line(value["controller"]["role"], now)
                     + f"; inbox {counts['pending']} pending, {counts['queued']} queued"
                     + ("; with the seat vacant only a person can decide the pending ones, and each expires "
                        "unanswered otherwise" if value["controller"]["role"]["state"] != "held" and counts["pending"]
                        else ""))
    lines.append(f"Waiting jobs: {value['waiting_total']}")
    lines += [f"  {job['repo']} {job['job']}: {job['class']}, {job['reason']}" for job in value["waiting"][:15]]
    firecracker = value["firecracker"]
    if firecracker["configured"]:
        charged = ", ".join(firecracker["workers_charged_by_claims"]) or "none"
        waiting = len(firecracker["unacknowledged_claims"])
        lines.append(f"Firecracker: last decision {firecracker['decision'] or 'none'}; workers charged by claims: "
                     f"{charged}" + ("" if firecracker["charges_claims"] else " (the controller does not charge claims yet)")
                     + (f"; {waiting} claim(s) not yet charged by the controller" if waiting else "")
                     + ("; no room for unit-test VMs while claims hold worker hosts"
                        if firecracker["no_capacity_with_claims"] else ""))
        if firecracker.get("tiers"):
            lines.append("  " + tiers_line(firecracker["tiers"]))
        for cordon in firecracker.get("cordoned") or ():
            if cordon["reason"].startswith(claims.RESERVED):
                lines.append(f"  {cordon['worker']} takes no VM: its host is {cordon['reason']}")
                continue
            lines.append(f"  {cordon['worker']} cordoned automatically: {cordon['reason']} (last report "
                         f"{when(cordon['since'], now)}); it returns to service once its agent reports again")
        if firecracker.get("unwatched"):
            lines.append("  no host agent watches worker(s) " + ", ".join(firecracker["unwatched"])
                         + ": a silent host there is not cordoned")
        if firecracker.get("cordons_withheld"):
            lines.append(f"  {firecracker['cordons_withheld']} worker(s) not cordoned: their agents fell silent together "
                         "with most of the fleet's, which points at the collector or network, not the hosts")
    overflow = value["overflow"]
    pools = "; ".join(f"{p['name']} {p['live_vms']}/{p['max_vms']} VMs, {p['waiting']} waiting, {p['held'] or 'launching'}"
                      for p in overflow.get("pools", []))
    lines.append(f"AWS overflow: {overflow.get('state')}" + (" (paused)" if overflow.get("paused") else "")
                 + (f": {pools}" if pools else "") + (f" — {overflow['reason']}" if overflow.get("reason") else ""))
    return "\n".join(lines)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="ci-fleet", description=__doc__,
                                   formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = root.add_subparsers(dest="command", required=True)

    def who(p):
        p.add_argument("--session")
        p.add_argument("--harness", choices=claims.HARNESSES)
        p.add_argument("--effort")
        p.add_argument("--json", action="store_true")

    claim = commands.add_parser("claim").add_subparsers(dest="verb", required=True)
    request = claim.add_parser("request")
    request.add_argument("--need", required=True)
    request.add_argument("--ttl", required=True)
    request.add_argument("--purpose", required=True)
    request.add_argument("--host")
    request.add_argument("--pause", metavar="RUNNER", help="if the host has no room, ask the controller to have this "
                         "runner paused for the claim; it finishes its job, and resumes when the claim ends")
    wait = claim.add_parser("wait", help="wait until a claim that pauses a runner has started")
    wait.add_argument("id")
    wait.add_argument("--timeout", required=True)
    wait.add_argument("--json", action="store_true")
    intent = commands.add_parser("intent").add_subparsers(dest="verb", required=True)
    declare = intent.add_parser("declare")
    declare.add_argument("--resource", action="append", required=True)
    declare.add_argument("--ttl", required=True)
    declare.add_argument("--summary", required=True)
    declare.add_argument("--non-disruptive", action="store_true")
    declare.add_argument("--wait", help="how long it may wait in the controller's inbox if it overlaps holds")
    for group, verbs in ((claim, ("renew", "release")), (intent, ("renew", "close"))):
        for verb in verbs:
            p = group.add_parser(verb)
            p.add_argument("id")
            if verb == "renew":
                p.add_argument("--ttl", required=True)
            else:
                p.add_argument("--reason")
                p.add_argument("--force", action="store_true")
            who(p)
    for p in (request, declare):
        who(p)
    for name in ("claims", "intents"):
        p = commands.add_parser(name)
        p.add_argument("--history", type=int, default=0)
        p.add_argument("--json", action="store_true")
    commands.add_parser("brief").add_argument("--json", action="store_true")
    return root


def wait_claim(client, args, out, sleep, clock) -> int:
    """Exit 0 once the claim (its ID, or the ID of the request that asked for it) has started, 4 when it ended or
    was refused, 3 when --timeout passed first."""
    deadline = clock() + claims.parse_duration(args.timeout)
    wanted = args.id
    while True:
        status, value = client.call("/api/claims?history=100")
        if status != 200:
            raise Unavailable(value.get("error") or f"HTTP {status}")
        row = next((c for c in value["active"] + value["ended"] if c["id"] == wanted), None)
        if row is None:
            status, asked = client.call(f"/api/requests/{wanted}")
            if status != 200:
                raise Unavailable(f"no claim or request {wanted}")
            request = asked["request"]
            if request["outcome"].get("claim"):
                wanted = request["outcome"]["claim"]
                continue
            text, code = f"request {request['id']} is {request['state']}", 3 if request["state"] in ("pending", "queued") else 4
        else:
            started = not row.get("pause") or row["pause"]["started_at"]
            text, code = hold_line(row, value["now"]), 4 if row["state"] != "active" else 0 if started else 3
        if code != 3 or clock() >= deadline:
            out(json.dumps(row or request, indent=2) if args.json else text)
            return code
        sleep(max(1, min(15, deadline - clock())))


def main(argv: list[str], load_config, *, client=None, out=print, sleep=time.sleep, clock=time.time) -> int:
    args = parser().parse_args(argv)
    try:
        client = client or Client(load_config())
        if args.command in ("claims", "intents", "brief"):
            path = "/api/brief" if args.command == "brief" else f"/api/{args.command}?history={args.history}"
            status, value = client.call(path)
            if status != 200:
                raise Unavailable(value.get("error") or f"HTTP {status}")
            out(json.dumps(value, indent=2) if args.json else brief_text(value) if args.command == "brief"
                else listing(value, "host" if args.command == "claims" else "intent"))
            return 0
        collection = "claims" if args.command == "claim" else "intents"
        if args.verb == "wait":
            return wait_claim(client, args, out, sleep, clock)
        if args.verb in ("request", "declare"):
            if args.verb == "request":
                fields = {"purpose": args.purpose, "need": claims.parse_need(args.need)}
                if args.host:
                    fields["host"] = args.host
                if args.pause:
                    fields["pause"] = args.pause
            else:
                fields = {"summary": args.summary, "resources": args.resource, "disruptive": not args.non_disruptive}
                if args.wait:
                    fields["wait"] = claims.parse_duration(args.wait)
            status, value = make(client, collection, holder(args), claims.parse_duration(args.ttl), fields)
        else:
            if args.verb == "renew":
                fields = {"ttl": claims.parse_duration(args.ttl)}
            else:
                fields = {k: v for k, v in (("reason", args.reason), ("force", args.force or None)) if v is not None}
            status, value = change(client, collection, args.id, args.verb, holder(args)["session"], fields)
        out(json.dumps(value, indent=2) if args.json else outcome(status, value))
        if status == 202 or value.get("request"):
            return 3 if value.get("pending") else 1
        return 0 if status == 200 else 1 if status in (403, 404, 409) else 2
    except claims.ClaimError as error:
        out(f"ci-fleet: {error}")
        return 2
    except Unavailable as error:
        out(f"ci-fleet: {error}")
        return 2
