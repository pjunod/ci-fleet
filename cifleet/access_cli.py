"""`ci-fleet access`: brokered SSH access to fleet hosts, and its enforcement mode (docs/OPERATIONS.md).

    ci-fleet access grant --claim ID [--host H] [--ttl 2h] [--dir D | --key K.pub]   # 0 granted, 1 refused, 2 could not ask
    ci-fleet access grants [--history 10] [--json]
    ci-fleet access revoke GRANT [--reason ...] [--force | --human]
    ci-fleet access status [--json]                     # readiness per host; advisory only
    ci-fleet access mode [--json]                       # show
    ci-fleet access mode off|detect|enforce --reason "..."
    ci-fleet access mode --host host2 follow|off|detect|enforce --reason "..."
    ci-fleet access verify-break-glass --key ~/.ssh/break_glass NAME=user@address ...

`grant` makes a fresh ed25519 key pair for this session (in --dir, default
~/.local/state/ci-fleet/access/<session>) unless --key names a public key, sends
only the public half, and writes the certificate beside it. The private key never
leaves this machine. Writes use your forge token ($FORGEJO_TOKEN, else
`token_file` in ci-fleet.fleet.json); the session comes from
$CLAUDE_CODE_SESSION_ID or $CODEX_THREAD_ID unless --session names it.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time

from . import access, claims
from .claims_cli import Client, Unavailable, holder, when

VERIFY_TIMEOUT = 300  # per host: long enough to type the key's passphrase
TARGET = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]{0,63})=([A-Za-z0-9_.-]{1,32}@[A-Za-z0-9_.:\[\]-]{1,128})")


def session_key(directory: Path) -> Path:
    """This session's own key pair: made once, private half 0600 in a 0700 directory."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    private = directory / "id_ed25519"
    public = private.with_name("id_ed25519.pub")
    if not private.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "ci-fleet session key", "-f",
                        str(private)], check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=30)
    elif not public.exists():  # the public half is derived from the private one
        line = subprocess.run(["ssh-keygen", "-y", "-f", str(private)], check=True, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30).stdout.strip()
        public.write_text(line + " ci-fleet session key\n")
    return public


def grant_line(value: dict, now: int) -> str:
    g = value["grant"]
    who = g["holder"]
    state = (f"until {when(g['expires_at'], now)}" if g["state"] == "active"
             else f"{g['state']} {when(g.get('ended_at') or g['expires_at'], now)}"
             + (f" by {g['ended_by']}" if g.get("ended_by") else ""))
    opened = f", {value['open_connections']} open" if "open_connections" in value else ""
    used = f", used {g['uses']}x" if g.get("uses") else ""
    return (f"  {g['id']}  {g['user']}@{g['host']}  claim {g['claim_id'][:8]}  "
            f"{who.get('login')}/{who.get('harness')}/{who.get('session')}  issued {when(g['issued_at'], now)}  "
            f"{state}{used}{opened}")


def grants_text(value: dict) -> str:
    now = value["now"]
    lines = [f"Active grants: {len(value['active'])}"]
    lines += [grant_line({"grant": g, "open_connections": g.get("open_connections", 0)}, now) for g in value["active"]]
    if value["ended"]:
        lines += [f"Ended grants (latest {len(value['ended'])}):"] + [grant_line({"grant": g}, now)
                                                                      for g in value["ended"]]
    lines.append("Break-glass: the user's own key in ~/.ssh/authorized_keys on every host, under every mode; "
                 "every use is journaled (ci-fleet journal).")
    return "\n".join(lines)


def ago(epoch, now) -> str:
    return "never" if epoch is None else f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(epoch))} ({(now - epoch) // 60} min ago)"


def modes_text(value: dict) -> str:
    fleet = value["fleet"]
    lines = [f"Fleet mode: {fleet['mode']}" + (f" (set by {fleet['set_by']} {ago(fleet['set_at'], int(time.time()))}: "
                                                f"{fleet['reason']})" if fleet.get("set_by") else " (default)")]
    lines += [f"  {MODE_WORDS[m]}" for m in access.MODES]
    for host, entry in sorted((value["overrides"] if "overrides" in value else value.get("hosts") or {}).items()):
        lines.append(f"  {host}: {entry['override']} (set by {entry['set_by']}: {entry['reason']})")
    return "\n".join(lines)


MODE_WORDS = {
    "off": "off: hosts accept the shared deploy key as before; brokered access works for those who ask.",
    "detect": "detect: as off, and every shared-key login is reported as unclaimed activity.",
    "enforce": "enforce: hosts refuse the shared key; brokered certificates and the break-glass key still work.",
}


def status_text(value: dict) -> str:
    now = value["now"]
    ca = value["ca"]
    lines = [modes_text(value),
             f"Coordinator CA: {ca['fingerprint'] or 'unavailable'}"
             + ("" if ca["signing"] == "available" else f" (no grants can be issued: {ca['signing']})"),
             "Hosts:"]
    for row in value["hosts"]:
        lines.append(f"  {row['host']}: wants {row['mode']['wanted']}" +
                     (f" (override {row['mode']['override']})" if row["mode"]["override"] != "follow" else ""))
        if row.get("agent") != "reporting":
            lines += [f"    ! {p}" for p in row["problems"]]
            continue
        lines.append(f"    applied {row['applied']} {ago(row['applied_at'], now)}"
                     + ("" if row["current"] else " (not the latest change)")
                     + (f"; held: {row['held']}" if row.get("held") else "")
                     + (f"; error: {row['error']}" if row.get("error") else ""))
        lines.append(f"    trusts the CA: {'yes' if row['ca_trusted'] else 'no'}; break-glass {row['break_glass']} "
                     f"({ago(row['break_glass_checked_at'], now)})"
                     + (f"; login test {'passed' if row['break_glass_login_check']['ok'] else 'FAILED'} "
                        f"{ago(row['break_glass_login_check']['at'], now)}" if row.get("break_glass_login_check")
                        else "; no login test recorded"))
        lines.append(f"    shared key used directly by {row['shared_key_sessions_24h']} sessions in 24 h"
                     + (f" (from {', '.join(row['shared_key_sources_24h'])})" if row["shared_key_sources_24h"] else "")
                     + f"; other keys {row['other_key_sessions_24h']}; grants {row['grants']}; open logins "
                       f"{row['open_sessions']}")
        lines += [f"    ! {p}" for p in row["problems"]]
    lines.append(value["collector_down"])
    lines.append(value["advisory"])
    return "\n".join(lines)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="ci-fleet access", description=__doc__,
                                   formatter_class=argparse.RawDescriptionHelpFormatter)
    verbs = root.add_subparsers(dest="verb", required=True)

    def who(p):
        p.add_argument("--session")
        p.add_argument("--harness", choices=claims.HARNESSES)
        p.add_argument("--effort")
        p.add_argument("--json", action="store_true")

    grant = verbs.add_parser("grant")
    grant.add_argument("--claim", required=True, help="the claim or intent ID this session holds")
    grant.add_argument("--host", help="for an intent naming several hosts")
    grant.add_argument("--user", help="the login user (default: the collector's access.login_user)")
    grant.add_argument("--ttl", help="shorter than the claim, e.g. 45m")
    source = grant.add_mutually_exclusive_group()
    source.add_argument("--dir", help="where this session's key pair lives (made if missing)")
    source.add_argument("--key", help="an existing public key file to certify")
    who(grant)
    grants = verbs.add_parser("grants")
    grants.add_argument("--history", type=int, default=0)
    grants.add_argument("--json", action="store_true")
    revoke = verbs.add_parser("revoke")
    revoke.add_argument("id")
    revoke.add_argument("--reason")
    kind = revoke.add_mutually_exclusive_group()
    kind.add_argument("--force", action="store_true", help="another session of your login (needs --reason)")
    kind.add_argument("--human", action="store_true", help="as a human operator (needs --reason)")
    who(revoke)
    verbs.add_parser("status").add_argument("--json", action="store_true")
    mode = verbs.add_parser("mode")
    mode.add_argument("mode", nargs="?", choices=access.MODES + ("follow",))
    mode.add_argument("--host", help="set this host's override: follow, off, detect or enforce")
    mode.add_argument("--reason")
    mode.add_argument("--json", action="store_true")
    verify = verbs.add_parser("verify-break-glass")
    verify.add_argument("--key", required=True, help="the break-glass private key file (passed to ssh -i)")
    verify.add_argument("targets", nargs="+", metavar="NAME=user@address")
    verify.add_argument("--json", action="store_true")
    return root


def _read(client, path):
    status, value = client.call(path)
    if status != 200:
        raise Unavailable(value.get("error") or f"HTTP {status}")
    return value


def main(argv: list[str], load_config, *, client=None, out=print, run=subprocess.run) -> int:
    args = parser().parse_args(argv)
    try:
        client = client or Client(load_config())
        if args.verb == "status":
            value = _read(client, "/api/access")
            out(json.dumps(value, indent=2) if args.json else status_text(value))
            return 0
        if args.verb == "grants":
            value = _read(client, f"/api/access/grants?history={args.history}")
            out(json.dumps(value, indent=2) if args.json else grants_text(value))
            return 0
        if args.verb == "mode" and args.mode is None:
            value = _read(client, "/api/access")
            out(json.dumps({k: value[k] for k in ("fleet", "overrides", "generation")}, indent=2) if args.json
                else modes_text(value))
            return 0
        if args.verb == "mode":
            if not args.reason:
                raise Unavailable("say why with --reason; every mode change is journaled with who and why")
            if args.mode == "follow" and not args.host:
                raise Unavailable("follow is a host override: name the host with --host")
            body = {"scope": args.host or "fleet", "mode": args.mode, "reason": args.reason}
            status, value = client.call("/api/access/mode", body)
            if status == 200:
                change = value["changed"]
                out(json.dumps(value, indent=2) if args.json else
                    f"{change['scope']}: {change['from']} -> {change['to']} (generation {value['generation']}); "
                    "hosts apply it at their next report. `ci-fleet access status` shows what each applied."
                    + ("".join(f"\n  {host} keeps its own override, {override}: set it with --host {host} follow"
                               for host, override in value["overridden"].items()) if change["scope"] == "fleet" else ""))
                return 0
            out(f"refused: {value.get('error') or status}")
            return 1 if status in (400, 403, 404, 409) else 2
        if args.verb == "verify-break-glass":
            return verify_break_glass(args, client, out, run)
        if args.verb == "revoke":
            body = {"session": holder(args)["session"]}
            if args.reason:
                body["reason"] = args.reason
            if args.force:
                body["force"] = True
            if args.human:
                body["harness"] = "human"
            status, value = client.call(f"/api/access/grants/{args.id}/revoke", body)
            out(json.dumps(value, indent=2) if args.json else
                f"{args.id} revoked (as {value['as']}); its host drops the principal at the agent's next report"
                if status == 200 else f"refused: {value.get('error') or status}")
            return 0 if status == 200 else 1 if status in (403, 404, 409) else 2
        return grant_main(args, client, out)
    except (claims.ClaimError, access.AccessError) as error:
        out(f"ci-fleet: {error}")
        return 2
    except Unavailable as error:
        out(f"ci-fleet: {error}")
        return 2
    except (OSError, subprocess.SubprocessError) as error:
        out(f"ci-fleet: {error}")
        return 2


def grant_main(args, client, out) -> int:
    who = holder(args)
    if args.key:
        public = Path(args.key)
    else:
        base = Path(args.dir) if args.dir else Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") \
            / "ci-fleet" / "access" / re.sub(r"[^A-Za-z0-9_.-]", "_", who["session"])[:100]
        public = session_key(base)
    line = public.read_text().strip()
    access.parse_public_key(line)  # refuse a private key or a malformed one before anything is sent
    body = {"request_id": secrets.token_hex(16), "holder": who, "claim": args.claim, "public_key": line}
    for name in ("host", "user"):
        if getattr(args, name):
            body[name] = getattr(args, name)
    if args.ttl:
        body["ttl"] = claims.parse_duration(args.ttl)
    status, value = client.call("/api/access/grants", body)
    if status >= 500 and status != 503:  # the grant may have been recorded: the same request_id replays it
        status, value = client.call("/api/access/grants", body)
    if status != 200:
        out(f"refused: {value.get('error') or status}")
        return 1 if status in (400, 403, 404, 409) else 2
    grant = value["grant"]
    if value.get("certificate"):  # one file per grant, so a second grant never replaces the first's
        stem = public.name[:-4] if public.name.endswith(".pub") else public.name
        cert = public.with_name(f"{stem}-{grant['id']}-cert.pub")
        cert.write_text(value["certificate"] + "\n")
        private = public.with_name(public.name[:-4]) if public.name.endswith(".pub") else public
        # The host's name, never a placeholder: a script that failed to read an address out of one ran
        # `ssh user@`, which connects to this machine.
        command = (f"ssh -i {private} -o IdentitiesOnly=yes -o CertificateFile={cert} {value['user']}@{value['host']}"
                   f"\n  ({value['host']} is its fleet name; if it does not resolve here, use the host's address)")
    else:
        command = "(the certificate was returned when this request was first granted)"
    if args.json:
        out(json.dumps(value, indent=2))
    else:
        out(f"granted {grant['id']}: {grant['user']}@{grant['host']} until {when(grant['expires_at'], int(time.time()))}"
            f"\n  {command}\nThe grant ends with its claim; revoke it sooner with `ci-fleet access revoke {grant['id']}`."
            + (f"\nWarning: {value['warning']}" if value.get("warning") else ""))
    return 0


def verify_break_glass(args, client, out, run) -> int:
    """Log in to each host with the break-glass key and record the outcome (journaled)."""
    results = []
    for target in args.targets:
        match = TARGET.fullmatch(target)
        if not match:
            raise Unavailable(f"{target!r}: give NAME=user@address")
        name, address = match.groups()
        # Not BatchMode: a break-glass key should carry a passphrase, and ssh asks for it on the terminal (or
        # takes it from ssh-agent). Only the key is tried: no password, no keyboard-interactive, no other key.
        # A host key ssh does not already know fails the test rather than asking to be trusted.
        try:
            done = run(["ssh", "-F", "/dev/null", "-i", args.key, "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=10",
                        "-o", "StrictHostKeyChecking=yes", "-o", "PasswordAuthentication=no",
                        "-o", "KbdInteractiveAuthentication=no", "-o", "PreferredAuthentications=publickey",
                        address, "true"],
                       capture_output=True, text=True, timeout=VERIFY_TIMEOUT, stdin=subprocess.DEVNULL, check=False)
            ok = done.returncode == 0
            detail = "login succeeded" if ok else ((done.stderr or "").strip().splitlines() or ["failed"])[-1]
        except subprocess.TimeoutExpired:
            ok, detail = False, f"no login within {VERIFY_TIMEOUT} s (a passphrase prompt left unanswered?)"
        results.append({"host": name, "ok": ok, "detail": detail[:200]})
        out(f"  {name}: {'ok' if ok else 'FAILED'} ({detail[:200]})")
    status, value = client.call("/api/access/break-glass", {"results": results})
    if status != 200:
        out(f"not recorded: {value.get('error') or status}")
        return 2
    return 0 if all(r["ok"] for r in results) else 1
