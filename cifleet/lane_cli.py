"""`ci-fleet lane`: ask for the heavy lane once, wait for its verdict, and steer batching.

    ci-fleet lane request --pr N --head SHA [--session ID] [--solo]  # run the heavy lane once for this head
    ci-fleet lane wait --pr N --head SHA [--timeout MIN]     # block; the exit code is the verdict
    ci-fleet lane rerun-failed --pr N --head SHA             # request again after a failure
    ci-fleet lane leave --pr N                               # withdraw a queued or running request
    ci-fleet lane why --pr N                                 # one line: where this PR's request stands
    ci-fleet lane status                                     # the controller, queue and headline numbers
    ci-fleet lane batching off|auto|on [--after-current] [--reason TEXT]
    ci-fleet lane batching pause|resume
    ci-fleet lane batching dissolve [--reason TEXT]          # stop batches in flight; members run solo
    ci-fleet lane batching rearm --reason TEXT               # end a trip whose cause is fixed; earlier
                                                             # outcomes stop counting toward p̂ and flakes

`request` labels only a head the forge has processed and never restarts a
requested run already going on it (that run is adopted). Until it can label it
answers WAITING with the reason (the forge has not moved refs/pull/N/head to the
head yet, or a failed run on the head still has jobs running whose passes the
rerun will adopt) and asks again every 30 s, up to --timeout (default 30 min
for request, 240 for wait; 0 asks once). It exits 0 once started, adopted,
queued or a duplicate, 3 if still waiting at the timeout, 2 on an error.

While batching is engaged a request may queue (QUEUED_BATCH), ride in a batch
(BOARDED) and pass on the batch's receipt; `wait` is the same either way.
Exit codes of `wait` (and `why` with --head): 0 PASSED, 1 FAILED, 11 STALE,
12 CONFLICTS (rebase after the named PR lands), 13 LOST (after one automatic re-request), 14 LEFT/CLOSED, 2 error (never a
verdict: the collector or the request failed), 3 timeout. `wait` rides out a
collector restart: unreachable or 5xx answers are retried until the timeout,
and it asks again for a head that is WAITING, so a `request` that gave up or
died is finished by `wait`.
Requests use your own forge token ($FORGEJO_TOKEN, else `token_file` in
ci-fleet.fleet.json); ci-fleet adds the lane label with it. Mode changes need
an operator's token from a control network.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .lane import EXIT

POLL = 30


class CLIError(Exception):
    """The collector refused or could not be reached; never a lane verdict (exit 2)."""

    def __init__(self, message: str, *, transient: bool, detail: dict | None = None):
        super().__init__(message)
        self.transient = transient
        self.detail = detail or {}  # the collector's answer, e.g. {"outcome": "waiting", "error": line}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the token is never sent anywhere the collector redirects to


def token_of(config: dict) -> str:
    token = os.environ.get("FORGEJO_TOKEN", "").strip()
    if not token and config.get("token_file"):
        token = Path(os.path.expanduser(os.path.expandvars(config["token_file"]))).read_text().strip()
    if not token:
        sys.exit("ci-fleet lane: set FORGEJO_TOKEN or token_file in ci-fleet.fleet.json")
    return token


class Client:
    def __init__(self, config: dict, opener=None):
        base = os.environ.get("CI_FLEET_URL") or config.get("collector")
        if not base:
            sys.exit("ci-fleet lane: name the collector (`collector` in ci-fleet.fleet.json or $CI_FLEET_URL)")
        self.base = base.rstrip("/")
        self.options = {}
        if config.get("collector_ca_file"):
            from .transport import client_context
            self.options["context"] = client_context(config["collector_ca_file"])
        handlers = [urllib.request.ProxyHandler({}), NoRedirect()]
        if "context" in self.options:
            handlers.append(urllib.request.HTTPSHandler(context=self.options.pop("context")))
        self.opener = opener or urllib.request.build_opener(*handlers).open
        self.config = config

    def call(self, method: str, path: str, body: dict | None = None, token: str | None = None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", "token " + token)
        try:
            with self.opener(request, timeout=30, **self.options) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            with error:
                try:
                    detail = json.loads(error.read(4000) or b"{}")
                    detail = detail if isinstance(detail, dict) else {}
                except ValueError:
                    detail = {}
            message = detail.get("error") or error.reason
            raise CLIError(f"ci-fleet lane: {message} (HTTP {error.code})", transient=error.code >= 500,
                           detail=detail) from None
        except (urllib.error.URLError, OSError) as error:
            raise CLIError(f"ci-fleet lane: collector unavailable ({error})", transient=True) from None
        return json.loads(raw) if raw else None


def main(argv: list[str], load_config, *, client=None, sleep=time.sleep, out=print) -> int:
    try:
        return run(argv, load_config, client=client, sleep=sleep, out=out)
    except CLIError as error:
        out(str(error))
        return 2


def run(argv: list[str], load_config, *, client=None, sleep=time.sleep, out=print) -> int:
    parser = argparse.ArgumentParser(prog="ci-fleet lane", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("request", "wait", "rerun-failed", "leave", "why", "status", "batching"))
    parser.add_argument("value", nargs="?", help="batching: off, auto, on, pause, resume, dissolve or rearm")
    parser.add_argument("--repo", help="owner/name (default: the collector's home repository)")
    parser.add_argument("--pr", type=int)
    parser.add_argument("--head")
    parser.add_argument("--session", default=os.environ.get("CI_FLEET_SESSION") or os.environ.get("CLAUDE_CODE_SESSION_ID"),
                        help="who is asking (default $CI_FLEET_SESSION or the harness session id)")
    parser.add_argument("--timeout", type=float, default=None,
                        help="minutes before giving up (exit 3): request 30 while it waits to label, wait 240")
    parser.add_argument("--after-current", action="store_true", help="batching off: let in-flight batches finish")
    parser.add_argument("--reason", default="")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--solo", action="store_true", help="request: run alone, never in a batch; also re-runs a "
                        "head that passed on a batch receipt land could not verify")
    args = parser.parse_args(argv)
    config = load_config()
    client = client or Client(config)
    repo = args.repo

    def need(*names):
        missing = [name for name in names if getattr(args, name) in (None, "")]
        if missing:
            parser.error(f"{args.command} needs " + ", ".join("--" + name for name in missing))

    def session():
        value = args.session
        return value[:80] if value else None

    timeout = args.timeout if args.timeout is not None else 240 if args.command == "wait" else 30
    deadline = time.monotonic() + timeout * 60

    def ask():
        """One request: the collector's answer, or {"outcome": "waiting", "line": why} while it cannot label."""
        body = {"pr": args.pr, "head": args.head, "session": session()}
        if args.solo:
            body["solo"] = True
        if repo:
            body["repo"] = repo
        try:
            return client.call("POST", "/api/lane/request", body, token_of(config))
        except CLIError as error:
            if error.detail.get("outcome") != "waiting":
                raise
            return dict(error.detail, line=error.detail.get("error") or str(error))

    def again() -> str | None:
        """`wait`'s own request: its outcome, or None when the collector could not be reached."""
        try:
            return ask().get("outcome") or "started"
        except CLIError as error:
            if not error.transient:
                raise
            out(f"{error}; retrying")
            return None

    def request():
        """Ask until the head is labelled (or adopted, queued, a duplicate) or the deadline passes."""
        last = None
        while True:
            try:
                result = ask()
            except CLIError as error:
                if not error.transient or time.monotonic() >= deadline:
                    raise
                out(f"{error}; retrying")
                sleep(POLL)
                continue
            if result.get("outcome") != "waiting":
                return result
            if result["line"] != last:
                out(result["line"])
                last = result["line"]
            if time.monotonic() >= deadline:
                return result
            sleep(POLL)

    def state(head=None):
        query = {"number": args.pr}
        if repo:
            query["repo"] = repo
        if head:
            query["head"] = head
        return client.call("GET", "/api/lane/pr?" + urllib.parse.urlencode(query))

    if args.command in ("request", "rerun-failed"):
        need("pr", "head")
        result = request()
        if result.get("outcome") == "waiting":
            out(f"lane: still waiting after {timeout:g} min; nothing was labelled. `ci-fleet lane wait --pr {args.pr} "
                f"--head {args.head}` asks again until it can")
            return 3
        note = {"started": "",
                "adopted": "  (a requested lane run was already going on this head: that run is this request's; "
                           "nothing was relabelled)",
                "duplicate": "  (already requested for this head: nothing new started)",
                "queued": "  (batching is engaged: this head waits for a batch; `ci-fleet lane wait` as usual)"}
        outcome = result.get("outcome") or ("started" if result.get("started") else "duplicate")
        out(json.dumps(result, indent=2) if args.json else result["line"] + note.get(outcome, ""))
        return 0
    if args.command == "leave":
        need("pr")
        body = {"pr": args.pr, **({"repo": repo} if repo else {})}
        result = client.call("POST", "/api/lane/leave", body, token_of(config))
        out(f"lane: left #{result['pr']} (head {result['head'][:10]})")
        return 0
    if args.command == "why":
        need("pr")
        result = state(args.head)
        out(json.dumps(result, indent=2) if args.json else result["line"])
        return result.get("exit") if args.head and result.get("exit") is not None else 0
    if args.command == "wait":
        need("pr", "head")
        rerequested = False
        last = None
        while True:
            try:
                result = state(args.head)
            except CLIError as error:
                if not error.transient or time.monotonic() >= deadline:
                    raise
                out(f"{error}; retrying")
                sleep(POLL)
                continue
            if result["line"] != last:
                out(result["line"])
                last = result["line"]
            current = result.get("state")
            if current == "none":
                out("lane: nothing requested for this head; run `ci-fleet lane request` first")
                return 2
            if current == "lost" and not rerequested:
                out("lane: the run was lost; requesting once more")
                outcome = again()
                rerequested = outcome is not None
                if outcome not in (None, "waiting"):
                    continue
            elif current == "waiting":
                # Asked for but not labelled yet (the head was not ready): ask again; it labels once it can.
                if again() not in (None, "waiting"):
                    continue
            elif current in EXIT:
                return EXIT[current]
            if time.monotonic() >= deadline:
                out(f"lane: still {current} after {timeout:g} min; `ci-fleet lane why --pr {args.pr}` to look again")
                return 3
            sleep(POLL)
    if args.command == "status":
        view = client.call("GET", "/api/lane")
        if args.json:
            out(json.dumps(view, indent=2))
            return 0
        out(status_text(view))
        return 0
    # batching
    if args.value not in ("off", "auto", "on", "pause", "resume", "dissolve", "rearm"):
        parser.error("batching needs off, auto, on, pause, resume, dissolve or rearm")
    if args.value == "rearm":
        if not args.reason.strip():
            parser.error("rearm needs --reason: what fixed the cause of the trip")
        result = client.call("POST", "/api/lane/rearm", {"reason": args.reason}, token_of(config))
        out(f"lane: re-armed (was {result.get('trip')}) by {result.get('by')}; "
            "outcomes before now no longer count toward p̂ or the flake rate")
        return 0
    if args.value == "dissolve":
        result = client.call("POST", "/api/lane/dissolve", {"reason": args.reason}, token_of(config))
        out(f"lane: dissolved; {result['seats']} seat(s) now run solo")
        return 0
    body = {"reason": args.reason}
    if args.value in ("pause", "resume"):
        body["paused"] = args.value == "pause"
    else:
        body["mode"] = args.value
        if args.value == "off" and args.after_current:
            body["paused"] = True
    result = client.call("POST", "/api/lane/mode", body, token_of(config))
    out(f"batching {result['mode']}{' · paused' if result.get('paused') else ''} (set by {result.get('by')})")
    return 0


def status_text(view: dict) -> str:
    mode, controller, kpis = view["mode"], view["controller"], view["kpis"]
    inputs = view.get("inputs") or {}
    lines = [f"batching {mode['mode']}{' · paused' if mode.get('paused') else ''} · {controller.get('state', 'idle').upper()}",
             "  " + (controller.get("explanation") or "")]
    if not view.get("built", {}).get("batch_execution"):
        lines.append("  shadow only: " + (view.get("built", {}).get("why") or "requests run solo"))
    if inputs:
        wait = inputs.get("queue_wait")
        p_hat = inputs.get("p_hat")
        lines.append(f"  {inputs.get('demand', 0)} req/h · queue wait {'?' if wait is None else str(wait // 60) + 'm'} · "
                     f"lane p50 {inputs.get('lane_p50', 0) // 60}m · p̂ {'—' if p_hat is None else f'{p_hat:.2f}'}")
    active = view.get("active") or []
    running = [f"#{r['pr']}" for r in active if r["state"] == "running"]
    requested = [f"#{r['pr']}" for r in active if r["state"] == "requested"]
    queued = [f"#{r['pr']}" for r in active if r["state"] == "queued"]
    boarded = [f"#{r['pr']}" for r in active if r["state"] == "boarded"]
    lines.append(f"  running    {' '.join(running) or '—'}")
    lines.append(f"  requested  {' '.join(requested) or '—'}")
    if queued or boarded:
        lines.append(f"  queued     {' '.join(queued) or '—'}")
        lines.append(f"  boarded    {' '.join(boarded) or '—'}")
    rate = kpis.get("runs_per_merged_pr")
    lines.append(f"  7d         {'—' if rate is None else rate} heavy runs/passed PR ({kpis.get('heavy_runs', 0)} runs, "
                 f"{kpis.get('unrequested_runs', 0)} not requested)")
    if kpis.get("shadow_solo"):
        lines.append(f"  shadow 24h {kpis['shadow_runs']} runs for {kpis['shadow_solo']} verdicts "
                     f"({kpis['shadow_runs_per_verdict']} per verdict)")
    return "\n".join(lines)
