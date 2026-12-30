"""`ci-fleet compile`: run a RAM-heavy build in a leased CI VM instead of on a shared host.

    ci-fleet compile submit [--source DIR] (--preset NAME | --command CMD) [--artifact PATH ...]
                            [--wait] [--out DIR] [--timeout MIN]
    ci-fleet compile submit [--source DIR] --units 'CRATE ...' [--units-filter FILTERSET]
                            [--units-scope targeted|workspace] [--wait] ...
    ci-fleet compile wait --run ID [--timeout MIN]        # exit 0 success, 1 failure, 3 timeout
    ci-fleet compile fetch --run ID --out DIR             # the job log and every artifact
    ci-fleet compile prune [--older-than-days N]          # delete old snapshot refs

`submit` snapshots the source checkout as it is on disk (tracked and untracked
files, never ignored ones), with HEAD as its parent, without touching your
index or working tree. It pushes the snapshot to a hidden ref,
`refs/compile/<id>`, in the repository (not a branch, so no push workflow runs
and the branch list stays clean), and dispatches the repository's compile
workflow on main with that ref.

Unit tests go through `--units`, never `--command`: only a development check
has cargo-nextest, so `submit` refuses a command that runs it.

`--units` is a development check of Rust unit tests instead of a command: the
job runs the named unit crates' tests (narrowed by a nextest filterset with
`--units-filter`) with the requested lane's harness. The Plurx compile
workflow defaults to building the named packages and their dependencies.
Use `--units-scope workspace` to match the requested lane's workspace feature
selection and publish receipts it can adopt. Snapshot the tree you will push:
the lane verifies the inputs from that snapshot and can adopt passes while its
ref exists (`prune` removes refs after 3 days by default).

The ci-fleet scheduler places the job as a
background policy: in a memory-bounded VM, and only on a host where no CI job
is waiting, so compiles start only when CI leaves room.

`submit` refuses a new compile while 4 others (MAX_WAITING) are still waiting
to start (exit 5, before anything is pushed): CI has no room for them, and
another would only queue behind them. Sessions that submit at the same moment
can all pass that check, so after dispatching, a submit that finds 4 earlier
compiles still waiting withdraws its own run (exit 5 too). Build locally if
your host has room, or wait for a compile to start or finish; do not resubmit
in a loop. A compile
nobody can still be waiting for is cancelled: `submit --wait` cancels its own
run when it times out or is interrupted, and a compile still not started after
6 hours (MAX_WAIT_MINUTES, the longest `--timeout` allowed) is cancelled by
the next `submit`.
The collector applies the same bound to runs that older copies of this
command dispatch (cifleet.compile_guard).

Uses your own forge token ($FORGEJO_TOKEN, else `token_file` in
ci-fleet.fleet.json), `forge_url` and `repo` from the same file. Exit codes:
0 success, 1 the build failed or was cancelled, 2 error (never a build
verdict), 3 timeout, 4 the build passed but `--wait --out` could not download
the artifacts it asked for, or got none (rerun `fetch`), 5 refused because
the compile queue is full (nothing was pushed or dispatched), 130 interrupted
(the run was cancelled).
"""

from __future__ import annotations

import argparse
import calendar
from datetime import datetime
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile

from .forgejo import Forgejo, ForgejoError

WORKFLOW = "compile.yml"
REF_PREFIX = "refs/compile/"
POLL = 20
FINISHED = {"success": 0, "failure": 1, "cancelled": 1, "skipped": 1}
MAX_LOG_BYTES = 32 << 20
MAX_ARTIFACT_BYTES = 4 << 30
# Compiles start where CI leaves room, or on a turn each earns by waiting the policy's
# ``fair_wait_seconds``. On a full fleet every start is such a turn, so this many places per
# ``fair_wait_seconds`` bounds how often a compile goes ahead of waiting CI: raise both together
# (4 places with 7200 s allow the same 2 an hour as 2 places with 3600 s). With 2, every place
# went to whoever submitted in the seconds after a start, and one session was refused for 10 h.
MAX_WAITING = 4
# The longest a submitter may wait. A compile that has not started by then has no waiter left.
MAX_WAIT_MINUTES = 360
NOT_STARTED = ("waiting", "blocked")
WAITING_PAGES = 20
ID = re.compile(r"(\d{8}T\d{6}Z)-[0-9a-f]{7}-[0-9a-f]{6}")
# Plain relative paths: each part starts with a letter, digit or underscore (never `-` or `.`), no globs.
ARTIFACT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
SHA = re.compile(r"[0-9a-f]{40}")
UNIT_CRATES = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}(?: [a-z0-9][a-z0-9_-]{0,63}){0,39}")
UNIT_SCOPES = ("targeted", "workspace")

# Named builds, so sessions run the same command for the same purpose.
PRESETS = {
    "plurxd-release": ("cargo build --locked --release -p plurxd", ["target/release/plurxd"]),
    "plurxd-tests": ("cargo test --locked -p plurxd --no-run", []),
    "plurxd-bin-tests": ("cargo test --locked -p plurxd --bins", []),
    "workspace-check": ("cargo check --locked --workspace --all-targets", []),
    "workspace-clippy": ("cargo clippy --locked --workspace --all-targets -- -D warnings", []),
}


class SameOrigin(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within the forge's own origin, so the token never leaves it."""

    def redirect_request(self, request, fp, code, message, headers, url):
        old, new = urllib.parse.urlsplit(request.full_url), urllib.parse.urlsplit(url)
        if (old.scheme, old.netloc) != (new.scheme, new.netloc):
            return None
        return super().redirect_request(request, fp, code, message, headers, url)


class CompileError(Exception):
    """Exit 2: the request could not be made or followed; never a build verdict."""


class QueueFull(CompileError):
    """Exit 5: enough compiles already wait to start; nothing was pushed or dispatched."""


def token_of(config: dict) -> str:
    token = os.environ.get("FORGEJO_TOKEN", "").strip()
    if not token and config.get("token_file"):
        token = Path(os.path.expanduser(os.path.expandvars(config["token_file"]))).read_text().strip()
    if not token:
        raise CompileError("set FORGEJO_TOKEN or token_file in ci-fleet.fleet.json")
    return token


class Git:
    """Git in the source checkout, with the forge token only in the environment."""

    def __init__(self, source: Path, forge_url: str, repo: str, token: str, run=subprocess.run):
        self.source = source
        self.remote = f"{forge_url.rstrip('/')}/{repo}.git"
        self.token = token
        self.run = run

    # Inherited settings that would point git at another repository, index or tracer.
    SCRUBBED = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                "GIT_TRACE", "GIT_TRACE_CURL", "GIT_TRACE_PACKET", "GIT_CURL_VERBOSE", "GIT_CONFIG_COUNT")

    def __call__(self, *args: str, env: dict | None = None, auth: bool = False) -> str:
        base = {key: value for key, value in os.environ.items()
                if key not in self.SCRUBBED and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
        extra = dict(env or {})
        extra.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
        if auth:
            extra.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                         GIT_CONFIG_VALUE_0="Authorization: token " + self.token)
        out = self.run(["git", "-C", str(self.source), *args], env=base | extra,
                       capture_output=True, text=True, timeout=1800)
        if out.returncode != 0:
            detail = (out.stderr or "").strip()[-300:].replace(self.token, "<token>") if self.token else ""
            raise CompileError(f"git {args[0]} failed ({out.returncode}): {detail}")
        return out.stdout.strip()

    def snapshot(self, message: str) -> str:
        """A commit of the working tree as it is on disk, parented on HEAD; the real index is untouched."""
        index = Path(self("rev-parse", "--absolute-git-dir")) / f"ci-fleet-compile.{os.getpid()}.{secrets.token_hex(4)}.index"
        real = Path(self("rev-parse", "--git-path", "index"))
        real = real if real.is_absolute() else self.source / real
        try:
            head = self("rev-parse", "-q", "--verify", "HEAD^{commit}")
        except CompileError:
            raise CompileError("the source checkout has no commits yet") from None
        try:
            # Starting from a copy of the index keeps its stat cache, so only changed files are hashed.
            # Without one, git starts a new index itself.
            if real.is_file():
                index.write_bytes(real.read_bytes())
            env = {"GIT_INDEX_FILE": str(index)}
            self("add", "-A", env=env)
            tree = self("write-tree", env=env)
        finally:
            index.unlink(missing_ok=True)
        commit = self("commit-tree", tree, "-p", head, "-m", message, env={
            "GIT_AUTHOR_NAME": "ci-fleet compile", "GIT_AUTHOR_EMAIL": "ci-fleet-compile@ci-fleet.invalid",
            "GIT_COMMITTER_NAME": "ci-fleet compile", "GIT_COMMITTER_EMAIL": "ci-fleet-compile@ci-fleet.invalid"})
        if not SHA.fullmatch(commit):
            raise CompileError("git commit-tree gave no commit")
        return commit

    def push(self, commit: str, ref: str):
        self("push", "-q", "--no-verify", self.remote, f"{commit}:{ref}", auth=True)

    def delete(self, refs: list[str]):
        if refs:
            self("push", "-q", "--no-verify", self.remote, *[":" + ref for ref in refs], auth=True)

    def remote_refs(self) -> list[str]:
        out = self("ls-remote", "--refs", self.remote, REF_PREFIX + "*", auth=True)
        return [line.split("\t", 1)[1] for line in out.splitlines() if "\t" in line]


# A run of cargo-nextest (`cargo nextest ...`, `cargo-nextest nextest ...`), not a mention of it.
NEXTEST = re.compile(r"(?<![\w-])cargo(?:\s+|-nextest\s+)nextest\b")


def new_id(commit: str, now: float) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now)) + f"-{commit[:7]}-{secrets.token_hex(3)}"


def submit(forge: Forgejo, git: Git, repo: str, command: str, artifacts: list[str], *, now: float,
           sleep=time.sleep, units: str = "", units_filter: str = "", units_scope: str | None = None) -> dict:
    units = " ".join(units.split())
    if units_scope is not None:
        if not units:
            raise CompileError("--units-scope requires --units")
        if units_scope not in UNIT_SCOPES:
            raise CompileError("--units-scope must be targeted or workspace")
    if units:
        if command or artifacts:
            raise CompileError("a development check (--units) runs no command and keeps no artifacts")
        if not UNIT_CRATES.fullmatch(units):
            raise CompileError("--units names unit crates separated by spaces, at most 40")
        if len(units_filter) > 2000 or "\n" in units_filter:
            raise CompileError("--units-filter is one line of at most 2000 characters")
    elif units_filter:
        raise CompileError("--units-filter narrows --units")
    elif not command.strip() or len(command) > 2000 or "\n" in command:
        raise CompileError("the command is one line of at most 2000 characters")
    elif NEXTEST.search(command):
        # The compile workflow installs cargo-nextest only for development checks, so a
        # nextest command would wait for a VM and then fail with "no such command".
        raise CompileError("a command cannot run cargo-nextest; run unit tests with --units 'CRATE ...' "
                           "(the lane's harness), and builds or clippy with --command")
    for path in artifacts:
        if not ARTIFACT.fullmatch(path) or ".." in PurePosixPath(path).parts:
            raise CompileError(f"artifact paths are relative paths inside the checkout: {path!r}")
    commit = git.snapshot("ci-fleet compile snapshot")
    compile_id = new_id(commit, now)
    ref = REF_PREFIX + compile_id
    git.push(commit, ref)
    if units:
        details = {"units": units, "units_filter": units_filter}
        # Older workflows do not define this input. Let the workflow choose its default.
        if units_scope is not None:
            details["units_scope"] = units_scope
    else:
        details = {"command": command}
    inputs = {"id": compile_id, "source": ref, "commit": commit, **details}
    if not units:
        inputs["artifacts"] = " ".join(artifacts)
    try:
        raw = forge._request("POST", forge.repo_path(f"/actions/workflows/{WORKFLOW}/dispatches", repo),
                             body={"ref": "main", "inputs": inputs, "return_run_info": True})
    except ForgejoError as error:
        if error.status:
            git.delete([ref])  # refused: nothing will build it
        # With no answer the run may exist; the ref stays for it, and `prune` removes it later.
        raise CompileError(f"dispatch failed: {error}") from None
    try:
        run = json.loads(raw) if raw else None
    except ValueError:
        run = None
    if not isinstance(run, dict) or type(run.get("id")) is not int:
        run = find_run(forge, repo, compile_id, sleep=sleep)
    return {"id": compile_id, "ref": ref, "commit": commit, "run_id": run["id"],
            **details,
            "url": f"{forge.base.removesuffix('/api/v1')}/{repo}/actions/runs/{run.get('index_in_repo') or run.get('run_number') or run['id']}"}


def _created(run: dict) -> float | None:
    """When the run was created, in epoch seconds; None if the forge gave no zoned time."""
    stamp = run.get("created") or run.get("created_at")
    if not isinstance(stamp, str):
        return None
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    # A time without a zone cannot be aged safely: guessing wrong would cancel a live waiter's run.
    return when.timestamp() if when.tzinfo is not None else None


def waiting_compiles(forge: Forgejo, repo: str) -> list[dict]:
    """Compile runs that have not started: waiting or blocked."""
    seen: dict[int, dict] = {}
    for status in NOT_STARTED:
        # Every waiting run in the repository comes back, CI included; read far enough that a
        # CI backlog cannot hide compiles behind it (newest first, 50 a page).
        for run in forge.runs(status, repo=repo, pages=WAITING_PAGES):
            title = run.get("title") if isinstance(run, dict) else None
            if (isinstance(title, str) and ID.fullmatch(title.removeprefix("Compile "))
                    and title.startswith("Compile ") and type(run.get("id")) is int):
                seen[run["id"]] = run
    return list(seen.values())


def admit(forge: Forgejo, repo: str, *, now: float, say=lambda text: print(text, file=sys.stderr)) -> list[int]:
    """Cancel compiles nobody can still wait for, then refuse if the queue is still full.

    Returns the runs it cancelled. Raises QueueFull before anything is pushed."""
    runs = waiting_compiles(forge, repo)
    cancelled = []
    for run in runs:
        created = _created(run)
        if created is not None and now - created > MAX_WAIT_MINUTES * 60:
            try:
                forge.cancel_run(run["id"], forge.token, repo)
            except ForgejoError as error:
                say(f"ci-fleet compile: could not cancel stale run {run['id']}: {error}")
                continue
            cancelled.append(run["id"])
            say(f"ci-fleet compile: cancelled run {run['id']} ({run.get('title')}): "
                f"not started after {MAX_WAIT_MINUTES // 60} h, so nobody is waiting for it")
    waiting = [run for run in runs if run["id"] not in cancelled]
    if len(waiting) >= MAX_WAITING:
        ages = [now - created for run in waiting if (created := _created(run)) is not None]
        oldest = f", the oldest for {int(max(ages) // 60)} min" if ages else ""
        raise QueueFull(
            f"{len(waiting)} compiles are already waiting to start{oldest}: CI has no room for them, "
            "so this one would only queue behind them. Nothing was pushed. Build locally if your host "
            "has room, or wait for a compile to start or finish (`ci-fleet compile wait --run ID`) and "
            "submit then; do not resubmit in a loop.")
    return cancelled


def cancel(forge: Forgejo, repo: str, run_id: int, why: str, *, say=lambda text: print(text, file=sys.stderr)) -> None:
    """Cancel a run this submitter is abandoning, so it does not wait in the queue for nobody."""
    try:
        forge.cancel_run(run_id, forge.token, repo)
        say(f"ci-fleet compile: cancelled run {run_id}: {why}")
    except (ForgejoError, OSError) as error:
        say(f"ci-fleet compile: could not cancel run {run_id} ({error}); cancel it in the forge")
    except (KeyboardInterrupt, _Interrupted):
        say(f"ci-fleet compile: interrupted again while cancelling run {run_id}; cancel it in the forge")


def queued_ahead(forge: Forgejo, repo: str, run_id: int) -> list[dict]:
    """Compiles dispatched before this one that are still waiting to start.

    `admit` checks before dispatch, so sessions that submit at the same moment can all pass it.
    Run IDs order the dispatches: each submitter that finds MAX_WAITING older compiles still
    waiting withdraws its own, so the earliest keep their places and the queue stays bounded."""
    return [run for run in waiting_compiles(forge, repo) if run["id"] < run_id]


class _Interrupted(Exception):
    pass


def _raise_interrupted(signum, frame):
    raise _Interrupted()


def _trap_signals() -> dict:
    """Turn SIGTERM and SIGHUP into _Interrupted where they would otherwise just kill us.

    A signal that is ignored (nohup) or already handled keeps its disposition."""
    trapped = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) == signal.SIG_DFL:
            trapped[sig] = signal.signal(sig, _raise_interrupted)
    return trapped


def _restore(trapped: dict) -> None:
    while trapped:
        sig, handler = trapped.popitem()
        signal.signal(sig, handler)


def find_run(forge: Forgejo, repo: str, compile_id: str, *, sleep=time.sleep, tries: int = 6) -> dict:
    """The dispatched run, by its run name, when the forge did not return it."""
    title = f"Compile {compile_id}"
    for attempt in range(tries):
        listing = forge.get(forge.repo_path("/actions/runs", repo), page=1, limit=50)
        runs = listing.get("workflow_runs", []) if isinstance(listing, dict) else listing or []
        for run in runs:
            if isinstance(run, dict) and run.get("title") == title and type(run.get("id")) is int:
                return run
        if attempt + 1 < tries:
            sleep(5)
    raise CompileError(f"dispatched, but the run named {title!r} was not found; its ref stays for `prune`")


def wait(forge: Forgejo, repo: str, run_id: int, *, timeout: float, clock=time.monotonic, sleep=time.sleep,
         say=lambda text: print(text, file=sys.stderr)) -> int:
    deadline = clock() + timeout
    last = None
    while True:
        try:
            run = forge.run(run_id, repo)
        except ForgejoError as error:
            if error.status and error.status < 500:
                raise CompileError(f"run {run_id}: {error}") from None
            run = None  # the forge is restarting: keep waiting
        status = run.get("status") if isinstance(run, dict) else None
        if status in FINISHED:
            say(f"run {run_id}: {status}")
            return FINISHED[status]
        if status != last and status is not None:
            say(f"run {run_id}: {status}")
            last = status
        if clock() >= deadline:
            say(f"run {run_id}: still {last or 'unknown'} at the timeout")
            return 3
        sleep(POLL)


def _safe_extract(archive: zipfile.ZipFile, out: Path, *, budget: int) -> int:
    total = 0
    root = out.resolve()
    for member in archive.infolist():
        target = (out / member.filename).resolve()
        if target != root and root not in target.parents:
            raise CompileError(f"artifact member escapes the output directory: {member.filename!r}")
        total += member.file_size
        if total > budget:
            raise CompileError("artifacts exceed their size limit")
        if member.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(member) as source, open(target, "wb") as sink:
            while chunk := source.read(1 << 20):
                sink.write(chunk)
        mode = (member.external_attr >> 16) & 0o777
        if mode:
            os.chmod(target, mode & 0o755)
    return total


def fetch(forge: Forgejo, repo: str, run_id: int, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    jobs = forge.run_jobs(run_id, repo)
    logs = []
    for job in jobs:
        if type(job.get("id")) is not int:
            continue
        try:
            text, cut = forge.job_log(job["id"], repo, limit=MAX_LOG_BYTES)
        except ForgejoError:
            continue
        name = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(job.get("name") or job["id"]))[:80]
        path = out / f"{name}.log"
        path.write_text(text + ("\n[log cut at 32 MiB]\n" if cut else ""))
        logs.append(str(path))
    listing = forge.get(forge.repo_path(f"/actions/runs/{run_id}/artifacts", repo)) or []
    # Forgejo answers with a bare list; GitHub's API wraps it in {"artifacts": [...]}.
    if isinstance(listing, dict):
        listing = listing.get("artifacts", [])
    artifacts = []
    budget = MAX_ARTIFACT_BYTES
    for artifact in listing if isinstance(listing, list) else []:
        if not isinstance(artifact, dict):
            continue
        if type(artifact.get("id")) is not int or artifact.get("expired"):
            continue
        raw = forge._request("GET", forge.repo_path(f"/actions/artifacts/{artifact['id']}/zip", repo))
        name = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(artifact.get("name") or artifact["id"]))[:80]
        if not name.strip("."):
            name = f"artifact-{artifact['id']}"  # never `.` or `..`
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            budget -= _safe_extract(archive, out / name, budget=budget)
        artifacts.append(str(out / name))
    return {"logs": logs, "artifacts": artifacts}


def prune(git: Git, *, older_than_days: float, now: float) -> list[str]:
    """Delete snapshot refs older than the given age; refs of another shape are left alone."""
    stale = []
    for ref in git.remote_refs():
        match = ID.fullmatch(ref.removeprefix(REF_PREFIX))
        if not match:
            continue
        made = calendar.timegm(time.strptime(match.group(1), "%Y%m%dT%H%M%SZ"))
        if now - made > older_than_days * 86400:
            stale.append(ref)
    git.delete(stale)
    return stale


def main(argv: list[str], load_config) -> int:
    parser = argparse.ArgumentParser(prog="ci-fleet compile", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("submit")
    sub.add_argument("--source", type=Path, default=Path.cwd())
    what = sub.add_mutually_exclusive_group(required=True)
    what.add_argument("--preset", choices=sorted(PRESETS))
    what.add_argument("--command", dest="build")
    what.add_argument("--units", help="a development check: unit crates whose tests run, space-separated")
    sub.add_argument("--units-filter", default="", help="with --units: a nextest filterset of the tests to run")
    sub.add_argument("--units-scope", choices=UNIT_SCOPES,
                     help="with --units: workspace matches lane features for reusable test receipts")
    sub.add_argument("--artifact", action="append", default=[], help="a path to keep, relative to the checkout")
    sub.add_argument("--wait", action="store_true")
    sub.add_argument("--out", type=Path, help="with --wait: fetch the log and artifacts here")
    sub.add_argument("--timeout", type=float, default=MAX_WAIT_MINUTES,
                     help=f"minutes to wait, at most {MAX_WAIT_MINUTES} (the default); the run is cancelled if it is not done by then")
    waiting = commands.add_parser("wait")
    waiting.add_argument("--run", type=int, required=True)
    waiting.add_argument("--timeout", type=float, default=MAX_WAIT_MINUTES)
    getting = commands.add_parser("fetch")
    getting.add_argument("--run", type=int, required=True)
    getting.add_argument("--out", type=Path, required=True)
    pruning = commands.add_parser("prune")
    pruning.add_argument("--source", type=Path, default=Path.cwd())
    pruning.add_argument("--older-than-days", type=float, default=3)
    args = parser.parse_args(argv)
    config = load_config()
    try:
        repo = config.get("repo")
        if not repo:
            raise CompileError("specify repo (owner/name) in ci-fleet.fleet.json")
        forge_url = config.get("forge_url")
        if not forge_url:
            raise CompileError("name the forge (`forge_url` in ci-fleet.fleet.json)")
        token = token_of(config)
        # The token must never follow a download to another host.
        forge = Forgejo(forge_url, repo, token, timeout=60,
                        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}), SameOrigin()).open)
        if args.command == "submit":
            if not 0 < args.timeout <= MAX_WAIT_MINUTES:
                raise CompileError(f"--timeout is between 0 and {MAX_WAIT_MINUTES} minutes")
            admit(forge, repo, now=time.time())
            if args.units:
                command, artifacts = "", []
            else:
                command, artifacts = PRESETS[args.preset] if args.preset else (args.build, [])
            git = Git(args.source.resolve(), forge_url, repo, token)
            wanted = artifacts + args.artifact
            trapped = _trap_signals()
            try:
                try:
                    receipt = submit(forge, git, repo, command, wanted, now=time.time(), units=args.units or "",
                                     units_filter=args.units_filter, units_scope=args.units_scope)
                except (KeyboardInterrupt, _Interrupted):
                    # No run ID yet, so nothing known to cancel; a pushed ref stays for `prune`.
                    print("ci-fleet compile: interrupted while submitting", file=sys.stderr)
                    return 130
                print(json.dumps(receipt, sort_keys=True))
                run_id = receipt["run_id"]
                try:
                    ahead = queued_ahead(forge, repo, run_id)
                except (ForgejoError, OSError):
                    ahead = []  # cannot tell: keep the run rather than drop a request on a forge hiccup
                if len(ahead) >= MAX_WAITING:
                    cancel(forge, repo, run_id, f"{len(ahead)} compiles submitted just before it are still waiting")
                    raise QueueFull(f"{len(ahead)} compiles submitted just before this one are still waiting to "
                                    "start, so it was withdrawn. Build locally if your host has room, or submit "
                                    "again after one starts; do not resubmit in a loop.")
                if not args.wait:
                    return 0
                # This submitter is the run's only waiter: if it stops waiting, nobody will collect it.
                try:
                    verdict = wait(forge, repo, run_id, timeout=args.timeout * 60)
                except (KeyboardInterrupt, _Interrupted):
                    _restore(trapped)
                    cancel(forge, repo, run_id, "the submitter was interrupted")
                    return 130
                except (CompileError, ForgejoError, OSError):
                    _restore(trapped)
                    cancel(forge, repo, run_id, "the submitter could not follow it")
                    raise
            finally:
                _restore(trapped)
            if verdict == 3:
                cancel(forge, repo, receipt["run_id"], f"not done within --timeout {args.timeout:g} min")
            if args.out and verdict != 3:
                try:
                    fetched = fetch(forge, repo, receipt["run_id"], args.out)
                except (CompileError, ForgejoError, OSError, zipfile.BadZipFile) as error:
                    # A failed build keeps its verdict; a passed one whose binaries did not come
                    # back is not a success. `fetch` can retry the download.
                    print(f"ci-fleet compile: fetch failed ({error}); rerun `fetch --run {receipt['run_id']}`",
                          file=sys.stderr)
                    return 4 if verdict == 0 and wanted else verdict
                print(json.dumps(fetched, sort_keys=True))
                if verdict == 0 and wanted and not fetched["artifacts"]:
                    print("ci-fleet compile: the build passed but no artifact came back; "
                          f"rerun `fetch --run {receipt['run_id']}`", file=sys.stderr)
                    return 4
            return verdict
        if args.command == "wait":
            if not 0 < args.timeout <= MAX_WAIT_MINUTES:
                raise CompileError(f"--timeout is between 0 and {MAX_WAIT_MINUTES} minutes")
            return wait(forge, repo, args.run, timeout=args.timeout * 60)
        if args.command == "fetch":
            print(json.dumps(fetch(forge, repo, args.run, args.out), sort_keys=True))
            return 0
        git = Git(args.source.resolve(), forge_url, repo, token)
        print(json.dumps({"deleted": prune(git, older_than_days=args.older_than_days, now=time.time())}))
        return 0
    except QueueFull as error:
        print(f"ci-fleet compile: {error}", file=sys.stderr)
        return 5
    except (CompileError, ForgejoError, OSError, zipfile.BadZipFile) as error:
        print(f"ci-fleet compile: {error}", file=sys.stderr)
        return 2
