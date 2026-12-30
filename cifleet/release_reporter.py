"""The signing Mac's half of the Releases page: what was uploaded, what went in, what waits.

Runs every minute as the user who holds the upload receipts (deploy/tv.plurx.ci-fleet-releases.plist).
It reads the receipts the publishers write, compares them with each app's `main` in a mirror of its
own, and posts the result to the collector. It uploads nothing, builds nothing and reads no signing
material. The collector's answer lists what an operator paused; that is written to one small file the
publishers read, and echoed with the next report so the console knows it was applied.

An app's changes are judged by its publisher's own rule. An app that keeps that rule in its
repository names the function (`rule`), which is read from `main` as the publisher reads it; the
others list the paths their workflow or guard uses.
"""
from __future__ import annotations

import argparse
import errno
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BUILDS = 30        # newest builds reported per app
WAITING = 200      # waiting changes listed per app, newest first; the counts are of all of them
TITLE = re.compile(r"Merge pull request (?:'(?P<title>.*)' )?\(?#(?P<pr>\d+)\)? from ")
SQUASH = re.compile(r"^(?P<title>.*\S)\s+\(#(?P<pr>\d+)\)$")
TESTER_STEP = re.compile(r"^(?P<app>[a-z0-9-]+): (?P<step>\w+) (?P<platform>IOS|TV_OS) \S+ \((?P<build>\d+)\)$")
TESTER_STATE = {"done": "external", "add": "external", "release": "review", "tell": "review", "submit": "review"}
RULE = """
import importlib, json, sys
sys.path.insert(0, sys.argv[1])
rule = getattr(importlib.import_module(sys.argv[2]), sys.argv[3])
json.dump([rule(tuple(paths)) for paths in json.load(sys.stdin)], sys.stdout)
"""


def told(error: Exception) -> str:
    """What the page says of an error. EPERM, not EACCES, is macOS's privacy settings, whatever the file's mode says."""
    if isinstance(error, subprocess.TimeoutExpired):  # its own text is the whole command, which tells a reader nothing
        command = list(error.cmd)
        verb = "the app's own path rule" if command[0] != "git" else "git " + command[3 if command[1] == "--git-dir" else 1]
        return (f"Reading this app's history did not finish in {error.timeout:g} s ({verb}), most likely because the "
                "signing Mac is busy. It is tried again every minute.")
    blocked = getattr(error, "errno", None) == errno.EPERM and sys.platform == "darwin"
    return ("macOS is blocking this background job: allow CI Fleet Releases in System Settings, Privacy & "
            "Security, Files & Folders (docs/OPERATIONS.md). " if blocked else "") + str(error)


def git(repo: Path, *args: str, timeout: int = 60) -> str:
    """git on that bare repository and no other: with `-C`, a damaged one inside another checkout would be passed over."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    done = subprocess.run(["git", *(["--git-dir", str(repo)] if args[0] != "clone" else []), *args], text=True, capture_output=True, timeout=timeout, env=env)
    if done.returncode and os.strerror(errno.EPERM) in done.stderr:  # refused, which says nothing about the mirror
        raise PermissionError(errno.EPERM, f"git {args[0]}: {os.strerror(errno.EPERM)}", str(repo))
    if done.returncode:
        raise RuntimeError(f"git {args[0]} failed: {(done.stderr.strip().splitlines() or ['no message'])[-1]}")
    return done.stdout


def mirror(cache: Path, app: dict) -> tuple[Path, str]:
    """The app's own bare mirror, brought up to `main`: no publisher's clone is touched."""
    repo = cache / f"{app['id']}.git"
    if not repo.is_dir():
        cache.mkdir(parents=True, exist_ok=True)
        partial = Path(tempfile.mkdtemp(prefix=f".{app['id']}-", dir=cache))
        try:
            git(cache, "clone", "-q", "--bare", "--filter=blob:none", "--single-branch", "--branch", "main",
                app["source"], str(partial), timeout=600)
        except Exception:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        partial.rename(repo)
    os.listdir(repo)  # git calls a mirror it may not read "not a repository", which is not the same as damaged
    try:
        git(repo, "fetch", "-q", "--no-tags", "origin", "+refs/heads/main:refs/heads/main", timeout=120)
    except RuntimeError:
        for lock in repo.rglob("*.lock"):  # left by a fetch that was killed: no fetch here takes this long
            if time.time() - lock.stat().st_mtime > 600:
                lock.unlink(missing_ok=True)
        try:
            git(repo, "rev-parse", "-q", "--verify", "refs/heads/main^{tree}")
        except RuntimeError:
            shutil.rmtree(repo)  # this mirror is damaged, not the network: the next run clones it again
        raise
    return repo, git(repo, "rev-parse", "refs/heads/main").strip()


def receipts(app: dict) -> dict[str, list[dict]]:
    """platform -> its accepted uploads, oldest build first."""
    found: dict[str, dict[int, dict]] = {}
    for folder in map(Path, app["receipts"]):
        folder = folder.expanduser()
        try:
            names = os.listdir(folder)  # not glob, which passes over a folder it may not read
        except FileNotFoundError:
            continue  # nothing uploaded yet
        for path in (folder / n for n in names if n.startswith(app["receipt_app"] + "-") and n.endswith(".json")):
            try:
                row = json.loads(path.read_text())
                if row["app"] != app["receipt_app"] or row["outcome"] != "uploaded" or row["platform"] not in app["platforms"] \
                        or not isinstance(row["commit"], str):
                    continue
                build = {"build": int(row["build"]), "version": row["version"], "commit": row["commit"],
                         "at": int(row.get("at") or path.stat().st_mtime)}
            except PermissionError:
                raise
            except (OSError, ValueError, KeyError, TypeError):
                continue  # half-written, or not a receipt
            held = found.setdefault(row["platform"], {}).get(build["build"])
            if held is None or build["at"] < held["at"]:
                found[row["platform"]][build["build"]] = build
    return {platform: [rows[n] for n in sorted(rows)] for platform, rows in found.items()}


def classify(app: dict, repo: Path, head: str, lists: list[list[str]]) -> list[list[str]]:
    """The platforms each list of changed paths selects."""
    rule = app.get("rule")
    if not rule:
        prefixes, ignore = tuple(app["paths"]), re.compile(app["ignore"]) if app.get("ignore") else None
        return [list(app["platforms"]) if any(p.startswith(prefixes) and not (ignore and ignore.search(p)) for p in paths)
                else [] for paths in lists]
    with tempfile.TemporaryDirectory(prefix="release-rule-") as folder:
        for name in rule["files"]:
            target = Path(folder, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(git(repo, "show", f"{head}:{name}"))
        # The publisher's Python, not this one: Apple's, which the job runs with, is older than the rules are written for.
        done = subprocess.run([shutil.which("python3") or sys.executable, "-I", "-c", RULE, folder, rule["module"], rule["function"]],
                              input=json.dumps(lists), text=True, capture_output=True, timeout=30)
        if done.returncode:
            raise RuntimeError("the app's own path rule failed: " + (done.stderr.strip().splitlines() or ["no message"])[-1])
        return json.loads(done.stdout)


def history(repo: Path, since: str | None, head: str) -> list[dict]:
    """main's first-parent commits after `since`, oldest first, with the paths each changed."""
    out = git(repo, "log", "--reverse", "--first-parent", "--diff-merges=first-parent", "--no-renames", "--name-only",
              "-z", "--format=%x01%H%x02%ct%x02%s%x02%b%x02", f"{since}..{head}" if since else head)
    commits = []
    for block in out.split("\x01")[1:]:
        sha, at, subject, body, paths = block.split("\x02", 4)
        merged, squashed = TITLE.match(subject), SQUASH.match(subject)
        # GitHub puts the pull request's title on the merge's first body line; Forgejo quotes it in the subject.
        title = (merged["title"] or (body.strip().splitlines() or [subject])[0]) if merged else \
            squashed["title"] if squashed else subject
        commits.append({"sha": sha, "at": int(at), "title": title.strip(), "pr": int((merged or squashed)["pr"])
                        if merged or squashed else None, "paths": [p.strip("\n") for p in paths.split("\0") if p.strip("\n")]})
    return commits


def describe(app: dict, repo: Path, head: str) -> dict:
    """What the collector shows for one app: latest builds, what went into each, and what waits."""
    uploads = {}
    for platform, rows in receipts(app).items():
        on_main = []
        for row in rows[-(BUILDS + 1):]:
            try:  # an upload from outside main's history says nothing about main; short commits are completed
                row["commit"] = git(repo, "rev-parse", "--verify", "-q", row["commit"] + "^{commit}").strip()
                git(repo, "merge-base", "--is-ancestor", row["commit"], head)
            except RuntimeError:
                continue
            on_main.append(row)
        if on_main:
            uploads[platform] = on_main
    order = {sha: n for n, sha in enumerate(git(repo, "rev-list", "--reverse", "--first-parent", head).split())}
    for platform, rows in uploads.items():
        uploads[platform] = [row for row in rows if row["commit"] in order]
    uploads = {platform: rows for platform, rows in uploads.items() if rows}
    if not uploads:
        return {"head": head, "platforms": {}, "waiting": [], "builds": []}
    start = min((rows[0]["commit"] for rows in uploads.values()), key=order.get)
    commits = history(repo, start, head)
    latest = {platform: rows[-1] for platform, rows in uploads.items()}
    # A change that was undone again leaves nothing to build, so what waits is judged on the net difference,
    # as the publisher judges it; the commits only say what that difference is made of.
    net = [git(repo, "diff", "--no-renames", "--name-only", "-z", row["commit"], head).rstrip("\0").split("\0")
           for row in latest.values()]
    chosen = classify(app, repo, head, [c["paths"] for c in commits] + net)
    pending = {p for p, selected in zip(latest, chosen[len(commits):]) if p in selected}
    changes = [(order[c["sha"]], {k: c[k] for k in ("sha", "at", "title", "pr")}, set(selected))
               for c, selected in zip(commits, chosen) if selected]
    web = app.get("pulls")

    def listed(ranges: dict[str, tuple[int, int]]) -> list[dict]:
        rows = []
        for place, change, selected in changes:
            hit = [p for p, (after, upto) in ranges.items() if p in selected and after < place <= upto]
            if hit:
                rows.append(dict(change, platforms=hit, url=f"{web}/{change['pr']}" if web and change["pr"] else None))
        return rows[::-1]

    builds: dict[int, dict] = {}
    for platform, rows in uploads.items():
        for before, row in zip([None, *rows], rows):
            if before is None and len(rows) > BUILDS:
                continue  # only there to say what the next one is compared with
            build = builds.setdefault(row["build"], {"build": row["build"], "version": row["version"], "at": row["at"],
                                                     "commit": row["commit"], "platforms": {}, "ranges": {}})
            build["at"] = max(build["at"], row["at"])
            build["platforms"][platform] = before["build"] if before else None
            if before:
                build["ranges"][platform] = (order[before["commit"]], order[row["commit"]])
    shown = sorted(builds.values(), key=lambda b: -b["build"])[:BUILDS]
    for build in shown:
        build["changes"] = listed(build.pop("ranges"))
    waiting = listed({p: (order[latest[p]["commit"]], len(order)) for p in latest if p in pending})
    for platform, row in latest.items():
        mine = [change["at"] for change in waiting if platform in change["platforms"]]
        row.update(waiting=len(mine), oldest_at=min(mine, default=None))
    return {"head": head, "platforms": latest, "builds": shown, "waiting": waiting[:WAITING],
            "waiting_count": len(waiting)}


def testers(path: str | None) -> dict:
    """What App Store Connect last said, from the status file of the job that asks it."""
    if not path:
        return {}
    try:
        import datetime
        data = json.loads(Path(path).expanduser().read_text())
        rows = [m for m in map(TESTER_STEP.match, data["steps"]) if m and m["step"] in TESTER_STATE]
        return {"checked": int(datetime.datetime.fromisoformat(data["checked"]).timestamp()),
                "rows": [{"app": m["app"], "platform": "tvos" if m["platform"] == "TV_OS" else "ios",
                          "build": int(m["build"]), "state": TESTER_STATE[m["step"]]} for m in rows],
                "problems": [str(p) for p in data.get("problems", [])]}
    except PermissionError as error:
        return {"problems": [told(error)]}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def read_pauses(path: Path) -> dict:
    try:
        held = json.loads(path.read_text())
        return held if isinstance(held, dict) else {}
    except (OSError, ValueError):
        return {}


def write_pauses(path: Path, wanted: dict) -> bool:
    """True when what the publishers obey changed."""
    if wanted == read_pauses(path) and path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".pauses-", dir=path.parent)
    with os.fdopen(fd, "w") as stream:
        json.dump(wanted, stream, indent=2, sort_keys=True)
    os.replace(name, path)
    return True


def report(config: dict) -> dict:
    def one(app: dict) -> dict:
        try:
            repo, head = mirror(Path(config["cache"]).expanduser(), app)
            return {"id": app["id"], **describe(app, repo, head)}
        except Exception as error:  # noqa: BLE001 - one app's trouble is said on its row, not everybody's
            return {"id": app["id"], "error": told(error)[:300]}

    with ThreadPoolExecutor(3) as pool:  # mostly waiting for each forge
        apps = list(pool.map(one, config["apps"]))
    return {"apps": apps, "testers": testers(config.get("testers")),
            "pauses": read_pauses(Path(config["pauses"]).expanduser())}


def post(config: dict, body: dict) -> dict:
    token = Path(config["token_file"]).expanduser().read_text().strip()
    if not re.fullmatch(r"[!-~]{32,256}", token):  # checked here: http.client would quote it in its error
        raise ValueError("the token file must hold one token of 32 to 256 printable characters")
    request = urllib.request.Request(config["collector"].rstrip("/") + "/api/releases/report", method="POST",
                                     data=json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="ci-fleet-releases", description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--print", action="store_true", help="print the report instead of sending it")
    args = parser.parse_args(argv)
    config = json.loads(args.config.read_text())
    body = report(config)
    if args.print:
        print(json.dumps(body, indent=2))
        return 0
    pauses = Path(config["pauses"]).expanduser()
    for again in (True, False):
        try:
            answer = post(config, body)
        except (OSError, http.client.HTTPException, ValueError) as error:  # refused, cut off, or not an answer
            reason = getattr(error, "reason", None) or error
            blocked = getattr(reason, "errno", None) == errno.EHOSTUNREACH and sys.platform == "darwin"
            print(f"not reported to {config['collector']}: {type(error).__name__}: {error}" + (
                ". macOS may be blocking this background job: allow CI Fleet Releases in System Settings, Privacy & "
                "Security, Local Network (docs/OPERATIONS.md)" if blocked else ""), file=sys.stderr)
            return 1
        if not write_pauses(pauses, answer["pauses"]) or not again:
            break
        body = {**body, "pauses": read_pauses(pauses)}  # confirm the change now, not a run later
    for app in body["apps"]:
        if app.get("error"):
            print(f"{app['id']}: {app['error']}", file=sys.stderr)
    return 0
