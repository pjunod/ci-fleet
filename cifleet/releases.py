"""Mobile releases: what each app's testers have, what is waiting for a build, and building it now.

Three sources, none of them holding a signing key:

- **the signing Mac** (`ci-fleet-releases`, cifleet/release_reporter.py) reports the upload receipts it
  holds and what the git history says went into each build and what no build holds yet, by the same
  path rules its publishers select with. Only it reports; the collector never guesses.
- **the forge** says whether an app's release workflow is waiting, running or failed.
- **an operator** asks for a build. The collector starts the app's own release workflow on `main` with
  that operator's token, so the signing Mac collects the job as it does any other.

A build is *requested* until the signing Mac reports the upload; a finished run alone proves nothing.
"Changes waiting" says what changed, never that it is good to ship. A report older than ``STALE`` is
shown with its age and called not current.

Pausing is a wish kept here. The reporter carries it to the publishers and echoes what it applied, so
a pause reads *requested* until the signing Mac has it.
"""
from __future__ import annotations

import datetime
import json
import re
import threading
import time

from .forgejo import REQUEST_DEADLINE, ForgejoError, LogGone

PLATFORMS = ("ios", "tvos", "android")
PAUSES = ("automatic", "external")
ACTIVE = ("queued", "running", "confirming")
UNFINISHED = ("running", "waiting", "blocked")  # a release run that may still upload
STALE = 300                 # seconds without a report before the signing Mac is called silent
WAIT_LIMIT = 2 * 3600       # a request no runner took in this long is cancelled, not built late
CONFIRM_LIMIT = 15 * 60     # how long after a finished run the upload record may take to arrive
FORGE_SECONDS = 60          # between reads of an app's release runs
BUILDING_SECONDS = 15       # the same while one of its builds is asked for, queued or running
JOBS_DEADLINE = 10          # for reading one build's jobs and logs: the fleet's poll waits for it
STEP_SECONDS = 10           # a finished step shorter than this is not listed
STEPS = 20                  # steps listed per job, newest last
STATUS_SECONDS = 300        # between reads of main's statuses while its commit is unchanged
LOG_BYTES = 4 * 1024 * 1024
REPORT_BYTES = 1024 * 1024
KEEP_REQUESTS = 90 * 86400
LOG_TRIES = 3               # reads of a failed run's log before its reason is left out
RUNS_STALE = 600            # without a read of an app's runs for this long, nobody knows whether one is going
UNANSWERED_LIMIT = 300      # how long to look for the run of a request the forge never answered
APP_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
SHA = re.compile(r"[0-9a-f]{40}")
FAILURE_LINE = re.compile(r"(?i)\b(error|failed|failure|refused|rejected|denied|not found)\b")
NOISE = re.compile(r"(?i)job '.*' failed|job failed|^failed: |exit(ed)? (code|status)|failed=0|warning:|produced no further output|export failed")
# How a release log says what it is doing: an Ansible task, the forge's own checkout, the first line of the
# shell publishers (`Effort build 107 (99ed58f) for: ios`), and Xcode's upload. No other line is shown.
STEP = re.compile(r"TASK \[(?:[\w.-]+ : )?(?P<task>.+)\] \*+$|##\[group\](?P<group>.+)$"
                  r"|(?P<build>\S.* build \d+ \([0-9a-f]{7,40}\) for: [a-z ]+)$|.*\bxcodebuild\[[\d:]+\] Progress \d+%: (?P<upload>.+)$")
# What ends a step without naming the next one.
STEP_END = re.compile(r"##\[endgroup\]$|\*\* [A-Z]+ (?:SUCCEEDED|FAILED) \*\*|PLAY RECAP |.*\bxcodebuild\[[\d:]+\] Progress \d+%: (?:Uploading .* is complete|Upload succeeded)\b")
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
ANSI = re.compile(r"\x1b\[[0-9;]*m|\[[0-9;]+m")  # a bare `[m` is the start of a word, as in `[mobile`
SECRETS = ((re.compile(r"(?<=://)[^/\s@]+@"), "<redacted>@"),
           (re.compile(r"(?i)([\w-]*(?:password|passwd|passphrase|token|secret|api[-_]?key|authorization)[\w-]*[\"']?\s*[=:]\s*)(?:bearer\s+|basic\s+|token\s+)?(?:\"[^\"]*\"|'[^']*'|\S+)"), r"\1<redacted>"),
           (re.compile(r"(?i)(-[\w-]*(?:pass|password|passphrase|token|secret|key)\s+)(?:\"[^\"]*\"|'[^']*'|\S+)"), r"\1<redacted>"),
           (re.compile(r"(?i)\b((?:password|passwd|passphrase)\s+)(?:\"[^\"]*\"|'[^']*'|\S+)"), r"\1<redacted>"),
           (re.compile(r"(?i)\b(bearer\s+)\S+"), r"\1<redacted>"),
           (re.compile(r"[A-Za-z0-9+_=-]{41,}"), "<redacted>"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS release_report (role TEXT PRIMARY KEY CHECK(role='signing'), at INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS release_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT, app TEXT NOT NULL, platforms TEXT NOT NULL, rebuild INTEGER NOT NULL,
  reason TEXT NOT NULL, actor TEXT NOT NULL, session TEXT NOT NULL, head TEXT NOT NULL, requested_at INTEGER NOT NULL,
  state TEXT NOT NULL, state_at INTEGER NOT NULL, run_id INTEGER, started_at INTEGER, finished_at INTEGER, detail TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS release_pauses (
  app TEXT NOT NULL, kind TEXT NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL, at INTEGER NOT NULL,
  PRIMARY KEY(app, kind));
CREATE TABLE IF NOT EXISTS release_failures (
  app TEXT NOT NULL, run_id INTEGER NOT NULL, at INTEGER NOT NULL, line TEXT NOT NULL, PRIMARY KEY(app, run_id));
CREATE TABLE IF NOT EXISTS release_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, kind TEXT NOT NULL, app TEXT NOT NULL,
  actor TEXT NOT NULL, request_id INTEGER, payload TEXT NOT NULL);
"""


class ReleaseError(ValueError):
    def __init__(self, status: int, message: str, **detail):
        super().__init__(message)
        self.status, self.detail = status, detail


def need(condition, message, status=400, **detail):
    if not condition:
        raise ReleaseError(status, message, **detail)


def epoch(value) -> int | None:
    if not value or str(value).startswith("0001"):
        return None
    try:
        return int(datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def parse_apps(conf: dict | None) -> list[dict]:
    """The `releases.apps` list of the collector's configuration, checked."""
    apps, seen = [], set()
    for raw in (conf or {}).get("apps", []):
        app = {"id": raw["id"], "name": raw["name"], "repo": raw.get("repo"), "workflow": raw.get("workflow"),
               "platforms": list(raw["platforms"]), "cadence": raw["cadence"], "schedule": raw.get("schedule"),
               "inputs": list(raw.get("inputs", [])), "pauses": list(raw.get("pauses", [])),
               "blocked": raw.get("blocked", ""), "workflow_name": raw.get("workflow_name") or raw.get("workflow")}
        if not APP_ID.fullmatch(app["id"]) or app["id"] in seen:
            raise ValueError(f"releases.apps: {app['id']!r} is not a new, plain id")
        if not app["platforms"] or set(app["platforms"]) - set(PLATFORMS):
            raise ValueError(f"releases.apps: {app['id']} names a platform other than {', '.join(PLATFORMS)}")
        if set(app["inputs"]) - {"platforms", "rebuild"} or set(app["pauses"]) - set(PAUSES):
            raise ValueError(f"releases.apps: {app['id']} names an unknown input or pause")
        if app["schedule"] and not (0 <= app["schedule"]["minute"] < 60 and 24 % app["schedule"]["hours"] == 0):
            raise ValueError(f"releases.apps: {app['id']} has a schedule cron cannot repeat daily")
        if bool(app["repo"]) != bool(app["workflow"]):
            raise ValueError(f"releases.apps: {app['id']} needs both repo and workflow, or neither")
        seen.add(app["id"])
        apps.append(app)
    return apps


def next_run(schedule: dict | None, now: int) -> int | None:
    """When cron `minute */hours * * *` (UTC) fires next."""
    if not schedule:
        return None
    step, offset = schedule["hours"] * 3600, schedule["minute"] * 60
    return ((now - offset) // step + 1) * step + offset


def failure_line(log: str) -> str:
    """The last line of a release log that says what went wrong, without its stamp or colours."""
    found = ""
    for raw in log.splitlines():
        line = ANSI.sub("", STAMP.sub("", raw)).strip()
        if FAILURE_LINE.search(line) and not NOISE.search(line):
            found = line
    return _public(found, 300)


def _public(line: str, limit: int) -> str:
    """A log line as everyone who can read the console may see it."""
    text = _clean(line)
    for pattern, instead in SECRETS:
        text = pattern.sub(instead, text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def log_steps(log: str) -> list[dict]:
    """The steps a running job's log names, oldest first: each finished one that took a while, and the one it
    is in now, whose `seconds` is None. Nothing is in progress after a line that ends one (STEP_END)."""
    steps: list[dict] = []
    for raw in log.splitlines():
        stamp = STAMP.match(raw)
        at = epoch(stamp.group().strip()) if stamp else None
        if at is None:
            continue
        line = ANSI.sub("", raw[stamp.end():]).strip()
        ends = STEP_END.match(line)
        found = None if ends else STEP.match(line)
        if not found and not ends:
            continue
        name = _public(next(v for v in found.groups() if v).strip(), 160) if found else None
        if steps and steps[-1]["seconds"] is None:
            if steps[-1]["name"] == name:
                continue  # Xcode repeats itself while it waits
            steps[-1]["seconds"] = max(0, at - steps[-1]["at"])
        if name:
            steps.append({"name": name, "at": at, "seconds": None})
    return [step for step in steps if step["seconds"] is None or step["seconds"] >= STEP_SECONDS][-STEPS:]


def _clean(text: str) -> str:
    return "".join(char if char.isprintable() else " " for char in text)


def _text(value, name, limit) -> str:
    need(value is None or isinstance(value, str), f"{name} must be text")
    value = (value or "").strip()
    need(len(value) <= limit and all(char.isprintable() for char in value),
         f"{name} must be printable text of at most {limit} characters")
    return value


def _change(row) -> dict:
    need(isinstance(row, dict) and SHA.fullmatch(str(row.get("sha"))) and isinstance(row.get("title"), str)
         and isinstance(row.get("at"), int) and isinstance(row.get("platforms"), list)
         and not set(row["platforms"]) - set(PLATFORMS), "a change has sha, title, at and platforms")
    pr = row.get("pr")
    need(pr is None or (isinstance(pr, int) and pr > 0), "pr must be a number")
    url = row.get("url")
    need(url is None or (isinstance(url, str) and re.fullmatch(r"https?://[^\s\"'<>]{1,300}", url)), "url must be a web address")
    return {"sha": row["sha"], "pr": pr, "title": row["title"][:300], "at": row["at"],
            "platforms": [p for p in PLATFORMS if p in row["platforms"]], "url": url}


def check_report(body: dict, known: set[str]) -> dict:
    """The signing Mac's report, reduced to the fields this module reads."""
    need(isinstance(body, dict) and isinstance(body.get("apps"), list), "a report has apps")
    apps = {}
    for raw in body["apps"]:
        need(isinstance(raw, dict) and raw.get("id") in known, "a report names only configured apps")
        app = {"error": _clean(str(raw.get("error") or ""))[:300], "head": raw.get("head"), "platforms": {},
               "builds": [], "waiting": []}
        need(app["head"] is None or SHA.fullmatch(str(app["head"])), "head must be a commit")
        need(isinstance(raw.get("platforms", {}), dict) and not set(raw.get("platforms", {})) - set(PLATFORMS),
             "unknown platform")
        for platform, row in raw.get("platforms", {}).items():
            need(isinstance(row, dict) and isinstance(row.get("build"), int) and SHA.fullmatch(str(row.get("commit")))
                 and isinstance(row.get("at"), int), "a platform has version, build, commit and at")
            app["platforms"][platform] = {"version": str(row.get("version", ""))[:32], "build": row["build"],
                                          "commit": row["commit"], "at": row["at"],
                                          # counted by the reporter: the list below is cut, the counts are not
                                          "waiting": row["waiting"] if isinstance(row.get("waiting"), int) else 0,
                                          "oldest_at": row["oldest_at"] if isinstance(row.get("oldest_at"), int) else None}
        app["waiting"] = [_change(row) for row in raw.get("waiting", [])[:200]]
        app["waiting_count"] = max(len(app["waiting"]), raw["waiting_count"] if isinstance(raw.get("waiting_count"), int) else 0)
        for platform, row in app["platforms"].items():
            mine = [change["at"] for change in app["waiting"] if platform in change["platforms"]]
            row["waiting"] = max(row["waiting"], len(mine))
            row["oldest_at"] = min([*mine, *([row["oldest_at"]] if row["oldest_at"] is not None else [])], default=None)
        for row in raw.get("builds", [])[:60]:
            need(isinstance(row, dict) and isinstance(row.get("build"), int) and isinstance(row.get("at"), int)
                 and isinstance(row.get("platforms"), dict) and not set(row["platforms"]) - set(PLATFORMS),
                 "a build has build, at and platforms")
            app["builds"].append({
                "build": row["build"], "version": str(row.get("version", ""))[:32], "at": row["at"],
                "commit": row.get("commit") if SHA.fullmatch(str(row.get("commit"))) else None,
                # platform -> the build before it there, or None for the first one on record
                "platforms": {p: (v if isinstance(v, int) else None) for p, v in row["platforms"].items()},
                "changes": [_change(change) for change in row.get("changes", [])[:100]],
                # of all its changes, listed or not: how many, and the platforms they are of
                "change_count": len(row.get("changes", [])),
                "touched": [p for p in PLATFORMS if any(p in _change(c)["platforms"] for c in row.get("changes", []))]})
        apps[raw["id"]] = app
    testers = body.get("testers") or {}
    need(isinstance(testers, dict), "testers must be an object")
    rows = [{"app": r["app"], "platform": r["platform"], "build": r["build"], "state": r["state"]}
            for r in testers.get("rows", []) if isinstance(r, dict) and r.get("app") in known
            and r.get("platform") in PLATFORMS and isinstance(r.get("build"), int)
            and r.get("state") in ("external", "review", "approved", "submitting")]
    applied = body.get("pauses")
    need(applied is None or isinstance(applied, dict), "pauses must be an object")
    return {"apps": apps, "pauses": {a: [k for k in PAUSES if k in v] for a, v in (applied or {}).items()
                                     if a in known and isinstance(v, list)},
            "testers": {"checked": testers.get("checked") if isinstance(testers.get("checked"), int) else None,
                        "rows": rows, "problems": [str(p)[:300] for p in testers.get("problems", [])[:10]]}}


class Releases:
    """Requests, pauses and the signing Mac's last report, in the collector's database."""

    def __init__(self, db, lock, conf: dict | None, *, clock):
        self.db, self.lock, self.clock = db, lock, clock
        self.apps = parse_apps(conf)
        self.by_id = {app["id"]: app for app in self.apps}
        self.runs: dict[str, list[dict]] = {}       # app -> its newest release runs
        self.runs_at: dict[str, int] = {}           # app -> when its runs were last asked for
        self.runs_read: dict[str, int] = {}         # app -> when they were last answered
        self.jobs: dict[str, dict] = {}             # app -> {"run_id", "jobs"} of the build under way
        self.log_tries: dict[tuple, int] = {}
        self.main: dict[str, dict] = {}             # app -> {"sha", "state", "failing", "at"}
        self.errors: dict[str, str] = {}
        self.request_lock = threading.Lock()        # one request is judged and started at a time
        with self.lock:
            self.db.executescript(SCHEMA)

    # -- storage
    def rows(self, sql, args=()) -> list[dict]:
        with self.lock:
            cursor = self.db.execute(sql, args)
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

    def one(self, sql, args=()) -> dict | None:
        found = self.rows(sql, args)
        return found[0] if found else None

    def execute(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args)

    def event(self, kind, app, actor, request_id=None, **payload):
        self.execute("INSERT INTO release_events(at,kind,app,actor,request_id,payload) VALUES(?,?,?,?,?,?)",
                     (int(self.clock()), kind, app, actor, request_id, json.dumps(payload)))

    def _requests(self, where, args=()) -> list[dict]:
        rows = self.rows(f"SELECT * FROM release_requests WHERE {where}", args)
        for row in rows:
            row["platforms"], row["rebuild"] = json.loads(row["platforms"]), bool(row["rebuild"])
        return rows

    def active(self, app=None) -> list[dict]:
        rows = self._requests(f"state IN ({','.join('?' * len(ACTIVE))}) ORDER BY id", ACTIVE)
        return [row for row in rows if app in (None, row["app"])]

    def _move(self, request, state, detail="", **fields) -> bool:
        """Move a request on from the state it was read in; False when something else moved it first."""
        now = int(self.clock())
        sets = "".join(f",{name}=?" for name in fields)
        moved = self.execute(f"UPDATE release_requests SET state=?,state_at=?,detail=?{sets} WHERE id=? AND state=?",
                             (state, now, detail, *fields.values(), request["id"], request["state"])).rowcount
        if not moved:
            return False
        if state not in ACTIVE:
            self.event(f"build_{state}", request["app"], "ci-fleet", request["id"], platforms=request["platforms"],
                       run_id=request["run_id"], detail=detail)
        return True

    # -- the signing Mac
    def accept(self, body: dict) -> dict:
        """Keep a report; the answer carries the pauses the publishers there should obey."""
        report = check_report(body, set(self.by_id))
        now = int(self.clock())
        before = self.report()[1]["apps"]
        for app_id, app in report["apps"].items():
            if app["error"]:  # one failed read does not make known uploads unknown: keep them, with their age
                app = report["apps"][app_id] = dict(before.get(app_id) or dict(app, read_at=None), error=app["error"])
            else:
                app["read_at"] = now
        self.execute("INSERT INTO release_report(role,at,body) VALUES('signing',?,?) "
                     "ON CONFLICT(role) DO UPDATE SET at=excluded.at, body=excluded.body", (now, json.dumps(report)))
        self.settle(now)
        return {"pauses": self.pauses_wanted()}

    def report(self) -> tuple[int | None, dict]:
        row = self.one("SELECT at,body FROM release_report WHERE role='signing'")
        return (row["at"], json.loads(row["body"])) if row else (None, {"apps": {}, "pauses": {}, "testers": {}})

    def pauses_wanted(self) -> dict[str, list[str]]:
        wanted: dict[str, list[str]] = {}
        for row in self.rows("SELECT app,kind FROM release_pauses ORDER BY app,kind"):
            if row["kind"] in self.by_id.get(row["app"], {}).get("pauses", ()):
                wanted.setdefault(row["app"], []).append(row["kind"])
        return wanted

    def settle(self, now: int) -> None:
        """A finished run is an upload once the signing Mac's records say so, and unconfirmed if they never do."""
        report = self.report()[1]
        # An upload whose record came late is still that request's.
        late = self._requests("state='unconfirmed' AND state_at>?", (now - 86400,))
        for request in [*self.active(), *late]:
            if request["state"] not in ("confirming", "unconfirmed"):
                continue
            have = (report["apps"].get(request["app"]) or {}).get("platforms", {})
            begun = request["started_at"] or request["requested_at"]
            missing = [p for p in request["platforms"] if (have.get(p) or {}).get("at", 0) < begun]
            if request["state"] == "unconfirmed" and (
                    missing or any(have[p]["at"] > request["finished_at"] + 60 for p in request["platforms"])):
                continue  # still nothing, or a later run's upload
            if not missing:
                self._move(request, "uploaded", ", ".join(f"{p} {have[p]['build']}" for p in request["platforms"]))
            elif now - request["finished_at"] > CONFIRM_LIMIT:
                self._move(request, "unconfirmed", "the run finished, but the signing Mac has no upload record for "
                                                   + ", ".join(missing))

    # -- operators
    def request(self, *, actor: str, body: dict, start, refresh=lambda app: None) -> dict:
        """Judge a build request and start it. `refresh(app)` reads the app's runs and main's checks from the
        forge now; `start(app, inputs)` runs the workflow and returns its run id."""
        need(not set(body) - {"app", "platforms", "rebuild", "reason", "session", "wait"},
             "a build request has app, platforms, rebuild, reason, session and wait only")
        app = self.by_id.get(body.get("app"))
        need(app, "no such app", 404)
        need(app["workflow"], app["blocked"] or f"{app['name']} cannot be built from here", 409, code="not_buildable")
        platforms = body.get("platforms")
        need(isinstance(platforms, list) and platforms and all(isinstance(p, str) for p in platforms)
             and not set(platforms) - set(app["platforms"]) and len(set(platforms)) == len(platforms),
             f"platforms must name some of {', '.join(app['platforms'])}")
        platforms = [p for p in app["platforms"] if p in platforms]
        rebuild, wait = body.get("rebuild", False), body.get("wait", False)
        need(isinstance(rebuild, bool) and isinstance(wait, bool), "rebuild and wait are true or false")
        reason, session = _text(body.get("reason"), "reason", 300), _text(body.get("session"), "session", 80)
        need(reason or not rebuild, "building an unchanged app needs a reason")
        need(not rebuild or "rebuild" in app["inputs"], f"{app['name']} cannot be rebuilt unchanged", 409)
        with self.request_lock:
            now = int(self.clock())
            going = self.active(app["id"])
            need(not going, f"a {app['name']} build is already requested", 409, code="already_requested",
                 request=going[0]["id"] if going else None)
            refresh(app)
            busy = next((run for run in self.runs.get(app["id"], []) if run["status"] in UNFINISHED), None)
            need(not busy, f"a {app['name']} release run is already {'running' if busy and busy['status'] == 'running' else 'queued'}",
                 409, code="already_running")
            seen, report = self.report()
            known = report["apps"].get(app["id"]) or {}
            need(rebuild or not known.get("error") or known["platforms"],
                 f"what waits for {app['name']} could not be read: {known.get('error')}", 409, code="unread")
            if rebuild:
                # The forge's answer, not a silent signing Mac's old one.
                head = (self.main.get(app["id"]) or {}).get("sha") or known.get("head")
                same = [p for p in platforms if head and (known.get("platforms", {}).get(p) or {}).get("commit") == head]
                need(not same, f"main has not moved since the last build of {', '.join(same)}, and a build number names a "
                     "commit of main, so the stores would refuse it", 409, code="same_commit", platforms=same)
            else:
                unchanged = [p for p in platforms if p in known.get("platforms", {}) and not known["platforms"][p]["waiting"]]
                need(not unchanged, f"{', '.join(unchanged)} has not changed since its last build", 409,
                     code="unchanged", platforms=unchanged)
            main = self.main.get(app["id"]) or {}
            need(main.get("state") != "failure", "tests on main are failing: " + ", ".join(main.get("failing", [])[:3]),
                 409, code="main_failing")
            need(wait or (seen is not None and now - seen <= STALE), "the signing Mac is not reporting", 409,
                 code="signing_silent", seen_at=seen)
            inputs = {"platforms": " ".join(platforms)} if "platforms" in app["inputs"] else {}
            if rebuild:
                inputs["rebuild"] = "true"
            # Written before the forge is asked: when its answer is lost, the run it may have started is looked
            # for (`_find_run`) instead of being started twice.
            cursor = self.execute(
                "INSERT INTO release_requests(app,platforms,rebuild,reason,actor,session,head,requested_at,state,state_at) "
                "VALUES(?,?,?,?,?,?,?,?,'queued',?)",
                (app["id"], json.dumps(platforms), int(rebuild), reason, actor, session,
                 main.get("sha") or known.get("head") or "", now, now))
            run_id = None
            try:
                run_id = start(app, inputs)
                self.execute("UPDATE release_requests SET run_id=? WHERE id=?", (run_id, cursor.lastrowid))
                self.runs_at.pop(app["id"], None)  # the next poll reads the run, so the page can link to it
            except ForgejoError as error:
                if error.status:  # the forge said no, so nothing was started
                    self.execute("DELETE FROM release_requests WHERE id=?", (cursor.lastrowid,))
                    raise
                self.execute("UPDATE release_requests SET detail=? WHERE id=?",
                             ("the forge did not answer; looking for the run", cursor.lastrowid))
            self.event("build_requested", app["id"], actor, cursor.lastrowid, platforms=platforms, rebuild=rebuild,
                       reason=reason, session=session, run_id=run_id)
            return self._requests("id=?", (cursor.lastrowid,))[0]

    def cancel(self, *, actor: str, request_id, stop, status, reason=None) -> dict:
        """Withdraw a request whose run no runner has taken. `status(app, run_id)` asks the forge now."""
        need(isinstance(request_id, int) and not isinstance(request_id, bool), "id must be a number")
        reason = _text(reason, "reason", 300)
        found = self._requests("id=?", (request_id,))
        need(found, "no such request", 404)
        app, run_id = self.by_id.get(found[0]["app"]), found[0]["run_id"]
        need(app and found[0]["state"] == "queued", "only a build that has not started can be cancelled", 409)
        need(run_id, "the forge has not said which run this is yet; try again in a minute", 409)
        need(status(app, run_id) in ("waiting", "blocked"), "it has started, so it was not cancelled", 409)
        stop(app, run_id)
        self._move(found[0], "cancelled", f"cancelled by {actor}" + (f": {reason}" if reason else ""))
        return self._requests("id=?", (request_id,))[0]

    def pause(self, *, actor: str, body: dict) -> dict:
        need(not set(body) - {"app", "kind", "paused", "reason"}, "a pause has app, kind, paused and reason only")
        app, kind, paused = self.by_id.get(body.get("app")), body.get("kind"), body.get("paused")
        need(app, "no such app", 404)
        need(kind in PAUSES and isinstance(paused, bool), "kind is automatic or external; paused is true or false")
        need(kind in app["pauses"], f"{app['name']} has no {kind} step to pause", 409)
        reason = _text(body.get("reason"), "reason", 300)
        if paused:
            self.execute("INSERT INTO release_pauses(app,kind,actor,reason,at) VALUES(?,?,?,?,?) "
                         "ON CONFLICT(app,kind) DO NOTHING", (app["id"], kind, actor, reason, int(self.clock())))
        else:
            self.execute("DELETE FROM release_pauses WHERE app=? AND kind=?", (app["id"], kind))
        self.event(f"{kind}_{'paused' if paused else 'resumed'}", app["id"], actor, reason=reason)
        return self._pauses(app, self.report()[1])

    # -- the forge
    def observe(self, forge, now: int, fleet_token: str = "") -> None:
        """Read each app's newest release runs and main's checks, and move requests along."""
        for app in self.apps:
            # A forge in trouble is asked no more often than before.
            every = BUILDING_SECONDS if self._build(app) and app["id"] not in self.errors else FORGE_SECONDS
            if not app["workflow"] or now - self.runs_at.get(app["id"], 0) < every:
                continue
            self.runs_at[app["id"]] = now
            errors = []
            for name, step in (("its release runs", lambda: self._read_runs(forge, app, now)),
                               ("why a run failed", lambda: self._read_failures(forge, app, now)),
                               ("its requests", lambda: self._follow_requests(forge, app, now, fleet_token)),
                               ("its build's jobs", lambda: self._read_jobs(forge, app)),
                               ("main's checks", lambda: self._read_main(forge, app, now))):
                try:
                    step()
                except Exception as error:  # noqa: BLE001 - one repository's trouble is that app's, said on its row
                    errors.append(f"could not read {name}: {error}"[:200])
            if errors:
                self.errors[app["id"]] = errors[0]
            else:
                self.errors.pop(app["id"], None)

    def refresh(self, forge, app) -> None:
        """What a request is judged on, read now: a run or a failed check may be newer than the last poll."""
        now = int(self.clock())
        self._read_runs(forge, app, now)
        self._read_main(forge, app, now)

    def _read_runs(self, forge, app, now):
        data = forge.get(forge.repo_path("/actions/runs", app["repo"]), page=1, limit=5, workflow_id=app["workflow"]) or {}
        self.runs[app["id"]] = [
            {"id": run["id"], "number": run.get("index_in_repo"), "status": run.get("status"),
             "event": run.get("event") or run.get("trigger_event") or "", "created": epoch(run.get("created")),
             "started": epoch(run.get("started")), "stopped": epoch(run.get("stopped")), "url": run.get("html_url")}
            for run in data.get("workflow_runs", [])]
        self.runs_read[app["id"]] = now

    def _build(self, app) -> dict | None:
        """The run of the build under way: the requested one, else one somebody or something else started, which
        also comes before a requested one that ended and waits for its record. Its `url` is None until the
        forge has listed it."""
        runs, going = self.runs.get(app["id"], []), self.active(app["id"])
        other = next((run for state in UNFINISHED for run in runs if run["status"] == state), None)
        if going and not (going[0]["state"] == "confirming" and other):
            wanted = going[0]["run_id"]
            return next((run for run in runs if run["id"] == wanted), None) or {
                "id": wanted, "number": None, "status": None, "event": "workflow_dispatch",
                "created": going[0]["requested_at"], "started": going[0]["started_at"], "stopped": None, "url": None}
        return other

    def _read_jobs(self, forge, app):
        """The jobs of the build under way and, from the log the forge serves while one runs, its steps."""
        run = self._build(app)
        if run is None or run["id"] is None:
            self.jobs.pop(app["id"], None)
            return
        limit = REQUEST_DEADLINE.set(time.monotonic() + JOBS_DEADLINE)
        try:
            self._read_run_jobs(forge, app, run)
        finally:
            REQUEST_DEADLINE.reset(limit)

    def _read_run_jobs(self, forge, app, run):
        jobs, trouble = [], None
        for job in forge.run_jobs(run["id"], app["repo"]):
            steps = []
            if job.get("status") == "running":
                try:
                    log, cut = forge.job_log(job["id"], app["repo"], limit=LOG_BYTES)
                    steps = [] if cut else log_steps(log)  # the newest step is at the end that was not read
                except LogGone:
                    pass  # nothing written yet
                except ForgejoError as error:
                    trouble = error  # the jobs and their links are known all the same
            jobs.append({"id": job["id"], "task_id": job.get("task_id") or None, "name": job.get("name") or "",
                         "status": job.get("status"), "url": job.get("html_url"), "steps": steps})
        self.jobs[app["id"]] = {"run_id": run["id"], "jobs": jobs}
        if trouble:
            raise trouble

    def _typical(self, app, builds) -> int | None:
        """How long a build takes: the median of the listed runs that uploaded something. A scheduled run that
        found nothing to build ends in a minute and says nothing about one that does."""
        took = sorted(run["stopped"] - run["started"] for run in self.runs.get(app["id"], [])
                      if run["status"] == "success" and run["started"] and run["stopped"]
                      and any(run["started"] <= build["at"] <= run["stopped"] for build in builds))
        return took[len(took) // 2] if took else None

    def _read_failures(self, forge, app, now):
        """The reason of each failed run, once; again when a run was repeated under the same id."""
        for run in self.runs.get(app["id"], []):
            ended = run["stopped"] or 0
            if run["status"] != "failure" or self.one(
                    "SELECT 1 FROM release_failures WHERE app=? AND run_id=? AND at=?", (app["id"], run["id"], ended)):
                continue
            key = (app["id"], run["id"], ended)
            line = self._why(forge, app["repo"], run["id"])
            if line is None:
                self.log_tries[key] = self.log_tries.get(key, 0) + 1
                if self.log_tries[key] < LOG_TRIES:
                    continue
            self.log_tries.pop(key, None)
            self.execute("INSERT OR REPLACE INTO release_failures(app,run_id,at,line) VALUES(?,?,?,?)",
                         (app["id"], run["id"], ended, line or ""))

    def _read_main(self, forge, app, now):
        sha = forge.head("main", app["repo"])
        held = self.main.get(app["id"])
        if held and held["sha"] == sha and now - held["at"] < STATUS_SECONDS:
            return
        # A status is named `<workflow name> / <job>`. The release's own runs are not a verdict on the
        # code: one failed upload would forbid its retry.
        checks = [s for s in forge.combined_status(app["repo"], sha)["statuses"]
                  if not s["context"].startswith(f"{app['workflow_name']} / ")]
        failing = [s["context"] for s in checks if s["status"] in ("failure", "error")]
        state = ("failure" if failing else "pending" if any(s["status"] == "pending" for s in checks)
                 else "success" if checks else "none")
        self.main[app["id"]] = {"sha": sha, "state": state, "failing": failing, "at": now}

    @staticmethod
    def _why(forge, repo, run_id) -> str | None:
        """What went wrong, "" when the log does not say, None when it could not be read and is worth asking again."""
        try:
            job = next((job for job in forge.run_jobs(run_id, repo) if job.get("status") == "failure"), None)
            return failure_line(forge.job_log(job["id"], repo, limit=LOG_BYTES)[0]) if job else ""
        except LogGone:
            return ""
        except ForgejoError:
            return None

    def _follow_requests(self, forge, app, now, fleet_token):
        listed = {run["id"]: run for run in self.runs[app["id"]]}
        for request in self.active(app["id"]):
            if request["state"] == "confirming":
                continue  # `settle` ends it
            if request["run_id"] is None and not self._find_run(app, request, now):
                continue
            run = listed.get(request["run_id"])
            if run is None:
                try:
                    raw = forge.run(request["run_id"], app["repo"])
                except ForgejoError as error:
                    if error.status != 404:
                        raise
                    self._move(request, "cancelled", "its run was deleted on the forge")
                    continue
                run = {"id": raw["id"], "status": raw.get("status"), "started": epoch(raw.get("started")),
                       "stopped": epoch(raw.get("stopped"))}
            self._follow(forge, app, request, run, now, fleet_token)

    def _find_run(self, app, request, now) -> bool:
        """The run of a request whose start the forge did not answer: a manual run made since, that no request has."""
        for run in reversed(self.runs[app["id"]]):
            if run["event"] == "workflow_dispatch" and (run["created"] or 0) >= request["requested_at"] - 5 and not self.one(
                    "SELECT 1 FROM release_requests WHERE run_id=?", (run["id"],)):
                self.execute("UPDATE release_requests SET run_id=?,detail='' WHERE id=?", (run["id"], request["id"]))
                request["run_id"] = run["id"]
                return True
        # Only a list read just now can say that no run appeared.
        if now - request["requested_at"] > UNANSWERED_LIMIT and self.runs_read.get(app["id"]) == now:
            self._move(request, "failed", "the forge did not answer and no run appeared; nothing was built")
        return False

    def _follow(self, forge, app, request, run, now, fleet_token):
        status = run["status"]
        if status in ("waiting", "blocked"):
            if now - request["requested_at"] > WAIT_LIMIT:
                self._expire(forge, app, request, fleet_token)
        elif status == "running":
            if request["state"] != "running":
                self._move(request, "running", started_at=run.get("started") or now)
        elif status == "success":
            self._move(request, "confirming", started_at=run.get("started") or request["started_at"],
                       finished_at=run.get("stopped") or now)
        elif status == "failure":
            row = self.one("SELECT line FROM release_failures WHERE app=? AND run_id=?", (app["id"], run["id"]))
            self._move(request, "failed", (row or {}).get("line") or "see the run's log")
        elif status in ("cancelled", "skipped"):
            self._move(request, "cancelled", f"the run was {status} on the forge")

    def _expire(self, forge, app, request, fleet_token):
        """End a request nothing took in time. When its run cannot be cancelled the request still ends, saying
        so; the run left in the queue keeps a second one from being started beside it."""
        if forge.run(request["run_id"], app["repo"]).get("status") not in ("waiting", "blocked"):
            return  # taken since the listing: the next read follows it
        try:
            forge.cancel_run(request["run_id"], fleet_token or forge.token, app["repo"])
            said = "nothing was built"
        except ForgejoError as error:
            said = f"its run could not be cancelled and may still build ({error.status or 'no answer'})"
        self._move(request, "expired", f"the signing Mac did not take it within 2 hours; {said}")

    def maintain(self, now: int) -> None:
        self.execute("DELETE FROM release_requests WHERE requested_at<? AND state NOT IN ('queued','running','confirming')",
                     (now - KEEP_REQUESTS,))
        for table in ("release_events", "release_failures"):
            self.execute(f"DELETE FROM {table} WHERE at<?", (now - KEEP_REQUESTS,))

    # -- the view
    def _pauses(self, app, report) -> dict:
        wanted = {row["kind"]: row for row in self.rows("SELECT * FROM release_pauses WHERE app=?", (app["id"],))}
        applied = report.get("pauses", {}).get(app["id"], [])
        out = {}
        for kind in app["pauses"]:
            row = wanted.get(kind)
            state = ("paused" if kind in applied else "pausing") if row else ("resuming" if kind in applied else "on")
            out[kind] = {"state": state, **({"actor": row["actor"], "reason": row["reason"], "at": row["at"]} if row else {})}
        return out

    def view(self) -> dict:
        now = int(self.clock())
        seen, report = self.report()
        online = seen is not None and now - seen <= STALE
        apps = [self._app(app, report, now) for app in self.apps]
        lane = sorted(({"app": app["id"], "name": app["name"], "run_id": run["id"], "url": run["url"],
                        "state": "running" if run["status"] == "running" else "queued",
                        "since": run["started"] or run["created"]}
                       for app in self.apps for run in self.runs.get(app["id"], [])
                       if run["status"] in ("running", "waiting", "blocked")),
                      key=lambda row: (row["state"] != "running", row["since"] or 0))
        states = [{p["state"] for p in app["platforms"]} for app in apps]
        return {"generated": now, "configured": bool(self.apps),
                "signing": {"state": "online" if online else "silent" if seen else "never", "seen_at": seen,
                            "stale_after": STALE, "lane": lane, "wait_limit": WAIT_LIMIT},
                "counts": {"waiting": sum("waiting" in s for s in states),
                           "current": sum(s == {"current"} for s in states),
                           "failed": sum("failed" in s for s in states),
                           "unknown": sum("unknown" in s and not s & {"waiting", "failed"} for s in states)},
                "testers": {"checked": report["testers"].get("checked"), "problems": report["testers"].get("problems", [])},
                "apps": apps}

    def _app(self, app, report, now) -> dict:
        known = report["apps"].get(app["id"]) or {}
        waiting = known.get("waiting", [])
        have = known.get("platforms", {})
        read_at = known.get("read_at")
        fresh = read_at is not None and now - read_at <= STALE
        runs = self.runs.get(app["id"], [])
        going = self.active(app["id"])
        unread = bool(app["workflow"]) and app["id"] in self.runs_read and now - self.runs_read[app["id"]] > RUNS_STALE
        building = None if unread else next((run for run in runs if run["status"] == "running"), None)
        ended = next((run for run in runs if run["status"] in ("success", "failure")), None)
        failure = None
        # Who was left out is known once the records were read after the run ended.
        if ended and ended["status"] == "failure" and ((read_at or 0) >= (ended["stopped"] or 0) or not fresh):
            row = self.one("SELECT line FROM release_failures WHERE app=? AND run_id=?", (app["id"], ended["id"]))
            asked = next(iter(self._requests("app=? AND run_id=?", (app["id"], ended["id"]))), None)
            begun = ended["started"] or ended["created"] or 0
            candidates = asked["platforms"] if asked else app["platforms"]
            failure = {"run_id": ended["id"], "url": ended["url"], "at": ended["stopped"], "line": (row or {}).get("line", ""),
                       # What the run uploaded has a record newer than its start, and an unchanged platform was not in it.
                       "platforms": [p for p in candidates if (have.get(p) or {}).get("at", 0) < begun
                                     and (asked or p not in have or (have[p]["oldest_at"] or now) <= begun)]}
            failure = failure if failure["platforms"] else None
        testers = {(r["app"], r["platform"]): r for r in report["testers"].get("rows", [])}
        platforms = []
        for p in app["platforms"]:
            row = have.get(p)
            # Without a recent read nobody knows that nothing was merged since.
            state = ("failed" if failure and p in failure["platforms"] else "waiting" if row and row["waiting"]
                     else "current" if row and fresh else "unknown")
            tester = testers.get((app["id"], p))
            platforms.append({"id": p, "state": state, "known": bool(row and fresh), "waiting": 0, "oldest_at": None, **(row or {}),
                              "testers": ("play_internal" if row else None) if p == "android" else
                                         None if not row else tester["state"] if tester and tester["build"] == row["build"]
                                         else "not_checked"})
        build = None if unread else self._build(app)
        if build:
            held = self.jobs.get(app["id"]) or {}
            build = {**build, "typical": self._typical(app, known.get("builds", [])),
                     "jobs": held["jobs"] if held and held["run_id"] == build["id"] else []}
        last = self._requests("app=? ORDER BY id DESC LIMIT 1", (app["id"],))
        main = self.main.get(app["id"])
        return {"id": app["id"], "name": app["name"], "repo": app["repo"], "cadence": app["cadence"],
                "buildable": bool(app["workflow"]), "blocked": app["blocked"], "can_rebuild": "rebuild" in app["inputs"],
                "error": known.get("error") or self.errors.get(app["id"], "")
                or ("the forge has not answered for its release runs for 10 minutes" if unread else ""), "platforms": platforms,
                "head": known.get("head"), "read_at": read_at, "waiting": waiting,
                "waiting_count": known.get("waiting_count", 0),
                "oldest_at": min((row["oldest_at"] for row in have.values() if row["oldest_at"] is not None), default=None),
                "builds": known.get("builds", []),
                "next_at": next_run(app["schedule"], now), "pauses": self._pauses(app, report),
                "main": {k: main[k] for k in ("sha", "state", "failing")} if main else None,
                "building": building, "build": build, "request": going[0] if going else None, "last_request": last[0] if last else None,
                "failure": failure}
