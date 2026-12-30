"""The fleet state the mobile renderings show (docs/mobile/renderings), on a real collector.

    python3 tests/coordination_fixture.py --scenario renderings [--port 8791]

The names are neutral, so they differ from the ones in the approved renderings
and docs/mobile/FIELDS.md.

Nothing here writes a snapshot, an incident or a journal row by hand. The
scenario feeds a real ``Collector`` the raw facts a forge poll and the host
agents would give it, moves a clock through the morning, and lets the
collector's own classifier, Operations reducer, ledger, controller and journal
produce what the screens read:

- pool ``ci-nonvoter-store`` offline: ``store-01`` on rack1 is its only runner
  and its VM is stopped; three jobs wait on it (two repositories);
- the ws1 agent has been silent for 2 min 12 s;
- codex has a disruptive change intent on ``host:host2`` pending, in conflict
  with claude's claim ``c-81d2`` there; a question from claude is queued;
- the operator asked to drain ``runner 60`` on host2 two minutes ago; its agent
  wrote the marker and the runner is still busy; ``g-03`` was drained earlier
  and is confirmed stopped;
- seven jobs wait: three offline only, three busy, one blocked.

``--live`` lets the morning go on from there: the clock runs, the agents report every five
seconds and carry out the controls they are sent (a drain writes its marker and an idle runner
then stops; a resume removes it; a stopped VM boots), so a control made from an app reaches its
journal states. The served fixture also takes two switches of its own, which are not collector
routes: ``POST /fixture/fault {"drop_replies": 1}`` performs the next write and drops the
connection before answering it, ``{"address_allowed": false}`` refuses controls from every
address, as a collector does for one outside ``control_networks``, and ``{"silent": ["host2"]}``
stops those hosts' agents reporting, so that after a minute the collector refuses their controls.

The clock ends pinned at ``NOW`` (2026-11-28 14:18:00 UTC), four seconds after
the last poll, so every read is the same on every run: IDs come from a seeded
generator, and the two IDs the renderings print (``a-52c9b7``, ``c-81d2``) are
given their prefixes. ``tools/mobile-contract`` records the collector's
answers as the contract fixtures in ``mobile/contract/fixtures``.
"""
from __future__ import annotations

import http.server
import io
import json
import random
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [path for path in (str(ROOT), str(ROOT / "tests")) if path not in sys.path]

from cifleet import overflow  # noqa: E402
from cifleet.collector import Collector, make_handler  # noqa: E402
from cifleet.forgejo import ForgejoError  # noqa: E402
from cifleet.runner_fleet import parse_workflow  # noqa: E402
from cifleet.store import Store  # noqa: E402
import fixture_tls  # noqa: E402
from operations_scenarios import NoNetworkForge, ingest  # noqa: E402
import releases_scenario  # noqa: E402

NOW = int(datetime(2026, 11, 28, 14, 18, tzinfo=timezone.utc).timestamp())
GIB = 2 ** 30
API, WEBSITE = "acme/api", "acme/website"
STORE = ["ci-nonvoter-store"]  # a dedicated role is asked for alone (cifleet/runner_fleet.py)
HEAVY = ["ci-nonvoter-heavy-amd64"]
COMPILE = ["ci-nonvoter-compile-amd64"]
GENERAL = ["self-hosted", "general", "incus"]
HIGH_CPU = ["self-hosted", "high-cpu"]
AWS = "gha-cloud-overflow-heavy-1"
ROGG = "gha-ws1-highcpu"  # the forge name carries its host, as the fleet's own runner names do

# name, host, labels, kind, VM
RUNNERS = [("g-01", "host1", GENERAL, "incus", "api-general-01"), ("g-02", "host1", GENERAL, "incus", "api-general-02"),
           ("runner 60", "host2", HEAVY, "incus", "api-heavy-60"), ("runner 61", "host2", COMPILE, "incus", "api-compile-61"),
           ("g-03", "host2", GENERAL, "incus", "api-general-03"), ("runner 74", "host3", HEAVY, "incus", "api-heavy-74"),
           ("store-01", "rack1", STORE, "incus", "api-store-01"), (ROGG, "ws1", HIGH_CPU, "systemd", None),
           (AWS, "aws", HEAVY, None, None)]
HOSTS = {"host1": (64, 16, 45), "host2": (64, 16, 50), "host3": (32, 8, 17), "rack1": (128, 32, 43), "ws1": (30, 16, 6)}
WORKFLOW = """name: CI
on: [pull_request]
jobs:
  rust-unit:
    name: rust-unit
    runs-on: [self-hosted, general, incus]
  web-tests:
    name: web-tests
    runs-on: [self-hosted, general, incus]
  android-assemble:
    name: android-assemble
    runs-on: [self-hosted, general, incus]
  compile:
    name: compile
    runs-on: [ci-nonvoter-compile-amd64]
  release-compile:
    name: release-compile
    runs-on: [ci-nonvoter-heavy-amd64]
  heavy-test:
    name: heavy-test
    runs-on: [ci-nonvoter-heavy-amd64]
  perf:
    name: perf
    runs-on: [self-hosted, high-cpu]
  store-migrate:
    name: store-migrate
    runs-on: [ci-nonvoter-store]
  store-integration:
    name: store-integration
    runs-on: [ci-nonvoter-store]
  merge-gate:
    name: merge-gate
    needs: [store-integration]
    runs-on: [self-hosted, general, incus]
"""
CODEX = {"harness": "codex", "session": "41b0e7d2-codex-thread", "effort": "E-4E7F29B898"}
CLAUDE = {"harness": "claude", "session": "7f3a91c2-claude-session", "effort": "E-BCB7774B8E"}
ASKER = {"harness": "claude", "session": "22e0c4a9-claude-session", "effort": "E-BCB7774B8E"}
HUMAN = {"harness": "human", "session": "console-5d0e9a1c"}


class Ids:
    """``secrets.token_hex`` from a seeded generator; ``prefix`` starts the IDs made while it is set."""

    def __init__(self):
        self.random, self.prefix = random.Random(20261128), ""

    def token_hex(self, nbytes=32):
        value = f"{self.random.getrandbits(nbytes * 8):0{nbytes * 2}x}"
        return (self.prefix + value)[:nbytes * 2] if self.prefix else value


class Renderings:
    """The seeded collector, its HTTP server, and its IDs and audit times kept repeatable.

    ``secrets.token_hex`` is the one thing replaced outside the fixture's own objects. Several fixtures may
    be open at once and close in any order: the newest open one makes the IDs, and the real generator
    returns when the last one closes."""

    opened: list[Renderings] = []  # the fixtures not yet closed, oldest first
    token_hex = None  # the real ``secrets.token_hex`` while any fixture is open

    @staticmethod
    def _token_hex(nbytes=32):
        return Renderings.opened[-1].ids.token_hex(nbytes)

    def __init__(self, *, port=0):
        self.now = NOW - 7800
        self.ids = Ids()
        self.folder = TemporaryDirectory()
        self.store = self.collector = self.server = self.tls_server = None
        self.ticking, self.tick_lock = Event(), Lock()
        if not Renderings.opened:
            Renderings.token_hex, secrets.token_hex = secrets.token_hex, Renderings._token_hex
        Renderings.opened.append(self)
        try:
            self._build(port)
            self._play()
        except BaseException:
            self.close()
            raise

    def _build(self, port):
        self.store = store = Store(str(Path(self.folder.name) / "collector.db"))
        store.clock = lambda: self.now  # the audit log stamps rows from the wall clock, not the collector's
        forge = NoNetworkForge()
        forge.org = "acme"
        hosts = {name: {"alias": host} for name, host, *_ in RUNNERS if name not in (AWS, ROGG)}
        self.collector = c = Collector(
            {"forge_url": "http://forge:3000", "token": "read", "repo": API,
             "db": str(Path(self.folder.name) / "collector.db"), "hosts": hosts,
             "overflow": {"status": str(Path(self.folder.name) / "overflow-status.json")},
             "repos": [API, WEBSITE], "releases": releases_scenario.CONFIG}, forge=forge, store=store, clock=lambda: self.now)
        c.operator = mock.Mock(side_effect=lambda token: ("sam", not token.endswith("-ro")))
        c.allowed_address = mock.Mock(return_value=True)
        # The two forge calls a control makes: may this token write the repository, and cancel the run.
        forge.may_write_repo = lambda repo, token: not token.endswith("-ro")
        forge.cancel_run = self._cancel_run
        forge.repo_ids = {}
        c.repos = [API, WEBSITE]
        c.workflows = {repo: [parse_workflow("ci.yml", WORKFLOW)] for repo in c.repos}
        c.forge_ok, c.forge_version = True, "fixture"
        c.roster = {"runners": [], "voter_hosts": ["host1"]}
        c.durations = {name: {"p50": p50, "p95": p50 * 2, "n": 40} for name, p50 in (
            ("heavy-test", 1020), ("rust-unit", 480), ("web-tests", 600), ("release-compile", 900))}
        self.status = {name: "idle" for name, *_ in RUNNERS}
        self.paused: dict[str, dict] = {}  # runner -> {"draining": bool, "by": login}
        self.stopped_vms: set[str] = set()
        self.watchdog: dict[str, dict] = {}  # host -> its watchdog's last run, as its state file has it
        self.results: dict[str, list[dict]] = {}
        self.tasks = 9000
        self.faults = {"drop_replies": 0, "silent": [], "forge_fails": False}
        self.handler = _faulty(make_handler(c), self)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), self.handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        Thread(target=self.server.serve_forever, daemon=True).start()

    # -- what a forge poll and the agents would say ---------------------------------------------
    def _forge(self):
        c = self.collector
        c.runners = [{"id": index + 60, "uuid": f"uuid-{name.replace(' ', '-')}", "name": name,
                      "labels": sorted({"self-hosted", *labels}), "scope": "org", "status": self.status[name], "version": "v6.3.1"}
                     for index, (name, _, labels, *_) in enumerate(RUNNERS)]
        c.polled_at = self.now

    def _report(self, host, *, role="host", agent=None):
        """One agent report, as cifleet/agent.py builds it from the host's VMs and pause markers."""
        total, cores, used = HOSTS[host]
        report = {"agent": agent or host, "role": role, "host": host, "ts": self.now, "runners": [], "vms": [],
                  "tasks": [], "results": self.results.pop(agent or host, [])}
        if role != "host":
            return self.collector.accept_report(report)
        if host in self.watchdog:
            report["watchdog"] = self.watchdog[host]
        report["host_metrics"] = {"mem_total": total * GIB, "cpu_cores": cores,
                                  "mem_used": {"ci": (12 if host == "host2" else used - 2) * GIB,
                                               "plurx": 0, "other": (6 if host == "host2" else 2) * GIB}}
        for name, at, _, kind, vm in RUNNERS:
            if at != host:
                continue
            pause = self.paused.get(name)
            running = vm not in self.stopped_vms
            entry = {"name": name, "uuid": f"uuid-{name.replace(' ', '-')}", "kind": kind, "capacity": 1,
                     "paused": bool(pause), "draining": bool(pause and pause["draining"]),
                     "controls": ["resume"] if pause else ["drain"] if running else [],
                     "usage": {"rss": 2 * GIB, "mem_cap": 4 * GIB}}
            if pause:
                entry["paused_by"] = pause["by"]
            if vm:
                entry["vm"] = vm
                report["vms"].append({"name": vm, "status": "Running" if running else "Stopped",
                                      "controls": [] if running else ["start_vm"]})
                if not running:
                    entry["offline_reason"] = "VM stopped"
            report["runners"].append(entry)
        return self.collector.accept_report(report)

    def _poll(self, *, silent=("ws1",), carry_out=False):
        """Agents report, then the forge poll is reduced: the snapshot and the Operations evidence. With
        ``carry_out`` each agent does what its report was handed and answers for it on its next one."""
        self._forge()
        for host in HOSTS:
            if host not in silent:
                commands = self._report(host)["commands"]
                if carry_out:
                    self.results[host] = [self._carry_out(command) for command in commands]
        if "host2" not in silent:
            self._report("host2", role="guest", agent="api-heavy-60")
        self.collector.rebuild(self.now)
        ingest(self.collector, self.now)
        # The poll's per-minute sample of each host's slots (Collector.poll).
        self.collector.store.record_hosts(self.now // 60, self.collector.snapshot["runners"])

    def _run(self, run_id, repo, index, pr, title):
        self.collector.runs[run_id] = {
            "id": run_id, "repo": repo, "index_in_repo": index, "workflow_id": "ci.yml", "event": "pull_request",
            "trigger_event": "pull_request", "prettyref": f"#{pr}", "status": "running", "title": title,
            "created": datetime.fromtimestamp(self.now, timezone.utc).isoformat()}
        self.collector.run_jobs.setdefault(run_id, [])

    def _job(self, job_id, run_id, name, labels, *, status="waiting", needs=(), runner=None, started=None):
        c = self.collector
        job = {"id": job_id, "run_id": run_id, "name": name, "repo": c.runs[run_id]["repo"], "runs_on": labels,
               "needs": list(needs), "task_id": 0, "status": status}
        c.run_jobs[run_id].append(job)
        if status == "blocked":
            c.first_seen[job_id] = self.now
            return
        c.queue.append(job)
        if status == "waiting":
            c.first_seen[job_id] = c.waiting_since[job_id] = self.now
            return
        self.tasks += 1
        job["task_id"] = self.tasks
        c.store.upsert_task({"task_id": self.tasks, "job_id": job_id, "run_id": run_id, "name": name, "repo": job["repo"],
                             "runner": runner, "runner_uuid": f"uuid-{runner.replace(' ', '-')}", "status": "running",
                             "started": started or self.now})
        self.status[runner] = "active"

    def call(self, path, payload=None, token="fixture"):
        headers = {"Authorization": "token " + token} if token else {}
        data = None if payload is None else json.dumps(payload).encode()
        try:
            with urlopen(Request(self.base + path, data=data, headers=headers), timeout=10) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def _ok(self, path, payload, *statuses, prefix=""):
        self.ids.prefix = prefix
        try:
            status, body = self.call(path, payload)
        finally:
            self.ids.prefix = ""
        if status not in (statuses or (200,)):
            raise RuntimeError(f"seeding {path} failed: {status} {body}")
        return body

    def _control(self, action, target, reason, *, prefix=""):
        """A control from the console, collected by the owning agent on its next report and answered on the one after."""
        runner = next(row for row in RUNNERS if row[0] == target)
        sent = self._ok("/api/control", {"action": action, "target": target, "reason": reason,
                                         "request_id": self.ids.token_hex(16)}, prefix=prefix)
        self.now += 4
        self.results[runner[1]] = [self._carry_out(command) for command in self._report(runner[1])["commands"]]
        self.now += 5
        self._report(runner[1])
        return sent["action_id"]

    def _cancel_run(self, run_id, token, repo=None):
        """What the forge does with a cancel: the run ends and its jobs leave the queue. With the
        ``forge_fails`` switch the request dies on the way, so nobody knows whether the forge took it."""
        if self.faults["forge_fails"]:
            raise ForgejoError(0, f"/actions/runs/{run_id}/cancel", "connection reset")
        c = self.collector
        for job in c.run_jobs.get(run_id, []):
            if job["status"] == "running":
                runner = c.store.task(job["task_id"])["runner"]
                self.status[runner] = "idle"
            job["status"] = "cancelled"
        c.queue[:] = [job for job in c.queue if job["run_id"] != run_id]
        if run_id in c.runs:
            c.runs[run_id]["status"] = "cancelled"

    def _carry_out(self, command):
        """What the owning host agent does with a control, and its receipt in the agent's words (cifleet/agent.py)."""
        action, target = command["action"], command["target"]
        if action == "start_vm":
            self.stopped_vms.discard(target)
            host = next(row[1] for row in RUNNERS if row[4] == target)
            self.watchdog[host] = {"finished": self.now, "host": host, "recovered": [target], "errors": [], "deferred": []}
            return dict(command, result=f"{target}: VM start requested")
        vm = next(row[4] for row in RUNNERS if row[0] == target)
        if action == "drain":
            self.paused[target] = {"draining": True, "by": command.get("actor") or "sam"}
            marker = f"/var/lib/plurx-runner-watchdog/paused/{vm}"
            return dict(command, result=f"draining: marker written at {marker}; the runner stops once "
                                        "its current job is done")
        stopped = not self.paused.pop(target)["draining"]
        if stopped:
            self.status[target] = "idle"
        unit = "forgejo-runner.service"
        return dict(command, result=f"resumed: start queued for {unit}; its start conditions are met" if stopped
                    else f"resumed: {unit} is still active; the drain is cancelled")

    def serve_tls(self, folder, *, port=0, names=()):
        """Also serve over HTTPS, as the collector's ``operator_https`` listener does, under the local
        authority kept in ``folder`` (tests/fixture_tls.py). Returns the HTTPS origin."""
        self.tls_server, origin = fixture_tls.listen(self.collector, self.handler, folder, port=port, names=names)
        return origin

    # -- the morning going on (--live) ---------------------------------------------------------
    def live(self, *, interval=5.0):
        """Run the clock from ``NOW`` and keep the agents reporting, until ``close``."""
        started = time.monotonic()

        def run():
            while not self.ticking.wait(interval):
                self.tick(NOW + int(time.monotonic() - started))

        Thread(target=run, daemon=True).start()

    def tick(self, now):
        """One five seconds of the fleet: what was asked is carried out, then every agent but ws1's reports
        and the forge is polled. A drained runner with no job stops; a booted VM's runner comes online."""
        with self.tick_lock:
            self.now = now
            for name, pause in self.paused.items():
                # Its marker is read as draining on one report before the unit is seen stopped on the next.
                if pause["draining"] and pause.pop("read", False) and self.status[name] != "active":
                    pause["draining"], self.status[name] = False, "offline"
                elif pause["draining"]:
                    pause["read"] = True
            for name, _, _, _, vm in RUNNERS:
                if vm and vm not in self.stopped_vms and self.status[name] == "offline" and name not in self.paused:
                    self.status[name] = "idle"
            lease = self.collector.store.controller.role(now)["role"]
            if lease.get("holder") and now - int(lease.get("heartbeat_at") or now) >= 300:
                self.call("/api/controller/heartbeat", {"session": CLAUDE["session"]})
            self._poll(silent=("ws1", *self.faults["silent"]), carry_out=True)

    # -- the morning ---------------------------------------------------------------------------
    def _play(self):
        c, request = self.collector, lambda n: f"{n:032x}"
        at = lambda seconds_ago: setattr(self, "now", NOW - seconds_ago)
        self._poll(silent=())
        self._ok("/api/controller/take", {"holder": CLAUDE})
        beats = [7200, 6600, 6000, 5400, 4800, 4200, 3600, 3000, 2400, 1800, 1200, 600, 240]

        def until(seconds_ago):
            while beats and beats[0] > seconds_ago:
                at(beats.pop(0))
                self._ok("/api/controller/heartbeat", {"session": CLAUDE["session"]})
            at(seconds_ago)

        until(2880)  # 08:30 claude claims host2 for a release build, for two hours
        self._poll(silent=())
        self._ok("/api/claims", {"request_id": request(1), "holder": CLAUDE, "ttl": 7200, "purpose": "release build",
                                 "host": "host2", "need": {"memory_mib": 32 * 1024, "cpus": 8}}, prefix="81d2")
        until(2289)  # 08:40 the operator drains g-03 before the kernel update; idle, it stops at once
        self._poll(silent=())
        self._control("drain", "g-03", "kernel update")
        self._poll(silent=())  # the marker reads draining
        self.paused["g-03"]["draining"] = False
        self.status["g-03"] = "offline"
        self.now += 5
        self._poll(silent=())  # and then stopped: the collector saw the drain confirmed
        until(1860)  # 08:47 a question for the controller, which queues it
        asked = self._ok("/api/requests", {"request_id": request(2), "holder": ASKER, "kind": "question", "ttl": 7200,
                                           "summary": "May the release build keep host2 past 11:00?"})
        self._ok(f"/api/requests/{asked['request']['id']}/queue",
                 {"session": CLAUDE["session"], "harness": "claude", "reason": "decide once the kernel update is scheduled"})
        until(1620)  # 08:51 the work now running starts; runner 61 goes idle
        c.idle_since["runner 61"] = self.now
        for run, index, pr, title in ((8841, 8841, 1340, "store: migrate the segment index"),
                                      (8847, 8847, 1347, "store: compact on open"),
                                      (8849, 8849, 1349, "android: assemble with the new toolchain"),
                                      (8851, 8851, 1351, "release: 0.42"), (8852, 8852, 1352, "dv: table helpers"),
                                      (8855, 8855, 1355, "fold: prove the landing")):
            self._run(run, API, index, pr, title)
        self._run(3312, WEBSITE, 412, 212, "website: store client")
        self._job(71, 8851, "web-tests", GENERAL, status="running", runner="g-02", started=NOW - 420)
        self._job(72, 8847, "heavy-test", HEAVY, status="running", runner="runner 74", started=NOW - 660)
        self._job(73, 8841, "heavy-test", HEAVY, status="running", runner=AWS, started=NOW - 300)
        self._job(74, 8852, "heavy-test", HEAVY, status="running", runner="runner 60", started=NOW - 660)
        self._job(75, 8849, "rust-unit", GENERAL, status="running", runner="g-01", started=NOW - 300)
        self._poll(silent=())
        until(900)  # 09:03 the store VM stops; rack1's agent says so and the forge sees its runner offline
        self.stopped_vms.add("api-store-01")
        self.status["store-01"] = "offline"
        # rack1's watchdog declines to boot it again: the VM's full allocation would leave too little host memory.
        self.watchdog["rack1"] = {"finished": self.now, "host": "rack1", "recovered": [], "errors": [],
                                 "deferred": ["api-store-01: insufficient host memory"]}
        self._poll(silent=())
        until(850)  # 09:03:50 the first job that only store-01 can take
        self._job(81, 8841, "store-integration", STORE)
        self._job(82, 8841, "merge-gate", GENERAL, status="blocked", needs=["store-integration"])
        self._poll(silent=())
        until(843)  # the offline pool is confirmed on the next poll and opens as an incident
        self._poll(silent=())
        until(670)
        self._job(83, 8855, "heavy-test", HEAVY)
        until(560)
        self._job(84, 8847, "store-migrate", STORE)
        self._poll(silent=())
        until(553)
        self._poll(silent=())
        until(420)  # 09:11 codex wants host2 for a kernel update; claude's claim is in the way
        self._ok("/api/intents", {"request_id": request(3), "holder": CODEX, "ttl": 2700, "wait": 43200,
                                  "summary": "kernel update and reboot", "resources": ["host:host2"],
                                  "disruptive": True}, 202, prefix="3f9c12ab")
        until(380)
        self._job(85, 3312, "store-integration", STORE)
        self._poll(silent=())
        until(373)
        self._poll(silent=())
        until(250)
        self._job(86, 8851, "release-compile", HEAVY)
        until(160)  # 09:15:20 the operator drains runner 60 for the same update; it is mid-job
        self._poll(silent=())
        self._control("drain", "runner 60", "kernel update", prefix="52c9b7")
        at(132)  # ws1's last report
        self._poll(silent=())
        until(130)
        self._job(87, 8849, "android-assemble", GENERAL)
        at(68)  # a poll without ws1: silent for more than a minute, and its runner has left the forge
        self.status[ROGG] = "offline"
        self._poll()
        at(7)  # the last reports, and the poll that follows them
        for host in ("host1", "host2", "host3", "rack1"):
            self._report(host)
        at(4)
        self._forge()
        self._pulls()
        self._scaler()
        self._report("host2", role="guest", agent="api-heavy-60")
        self.collector.rebuild(self.now)
        ingest(self.collector, self.now)
        releases_scenario.seed(c, self.now)
        at(0)

    def _pulls(self):
        """The open pull requests behind the runs, as a forge PR refresh would have loaded them."""
        c = self.collector
        stamp = lambda seconds_ago: datetime.fromtimestamp(NOW - seconds_ago, timezone.utc).isoformat()
        c.pulls = [{"repo": run["repo"], "number": int(run["prettyref"][1:]), "title": run["title"], "draft": False,
                    "mergeable": True, "head_ref": "claude/" + run["title"].split(":")[0], "head_sha": f"{run['id']:040x}",
                    "base_ref": "main", "author": "sam", "created": stamp(7200), "updated": stamp(1620),
                    "runs": [dict(run, commit_sha=f"{run['id']:040x}")],
                    "jobs": {run["id"]: [dict(job) for job in c.run_jobs.get(run["id"], [])]}, "status": {},
                    "approvals": None}
                   for run in c.runs.values()]
        if c.pulls:
            c.pulls[0]["effort_ids"] = ["E-0123456789"]
            c.effort.observe(c.pulls)
        c._pr_repos_published = set(c.repos)
        c.protections = {repo: [] for repo in c.repos}  # no branch rule: the checks are the head run's jobs

    def _scaler(self):
        """The overflow scaler's status file, as it writes it each tick from its own ledger: the heavy pool
        with two of four VMs, one running a job and one idle for six minutes. It runs on host3."""
        config = overflow.Config(launch_template_id="lt-0fixture", images=("runner@sha256:" + "a" * 64,),
                                 mirror="192.0.2.10:5000", repo=API, max_vms=4)
        ledger = overflow.Ledger(str(Path(self.folder.name) / "overflow.db"))
        try:
            for index, idle in ((1, None), (2, NOW - 360)):
                iid = f"heavy-{index}"
                ledger.add(instance_id=iid, name=overflow.NAME_PREFIX + iid, type_="r7a.xlarge", spot=False,
                           now=NOW - 1500, pool="heavy", zone="us-east-1a")
                ledger.update(iid, phase="ready", runner_id=67 + index, idle_since=idle, prepared=NOW - 1380)
            vms = ledger.open_vms()
            inputs = overflow.Inputs(
                now=self.now, vms=vms, known={vm["instance_id"] for vm in vms}, closed=set(),
                fleet={vm["instance_id"]: {"id": vm["instance_id"], "state": "running", "zone": "us-east-1a"} for vm in vms},
                spot={}, runners={68: {"id": 68, "status": "active"}, 69: {"id": 69, "status": "idle"}}, waiting={},
                vm_state={"heavy-1": (True, True), "heavy-2": (True, False)}, month_hours=7.5,
                last_launch={"heavy": NOW - 1500})
            document = overflow.status_document(config, ledger, self.now, inputs)
        finally:
            ledger.close()
        document["host"] = "host3"  # the scaler names its own host; here that is not the machine running the test
        Path(self.collector.config["overflow"]["status"]).write_text(json.dumps(document))

    def close(self):
        """Close what was built, which is less than everything when building failed. A second close does nothing."""
        if self not in Renderings.opened:
            return
        self.ticking.set()
        with self.tick_lock:
            pass
        for server in filter(None, (self.server, self.tls_server)):
            server.shutdown()
            server.server_close()
        if self.store:
            self.store.close()
        Renderings.opened.remove(self)
        if not Renderings.opened:
            secrets.token_hex = Renderings.token_hex
        self.folder.cleanup()


def _faulty(handler, scenario):
    """The collector's handler with the fixture's switches in front of it."""
    writes = ("/api/control", "/api/requests/", "/api/claims", "/api/intents", "/api/recovery/start")

    class Faulty(handler):
        def do_POST(self):
            path = self.path.split("?")[0]
            if path == "/fixture/fault":
                asked = self._body()
                if "drop_replies" in asked:
                    scenario.faults["drop_replies"] = int(asked["drop_replies"])
                if "forge_fails" in asked:
                    scenario.faults["forge_fails"] = bool(asked["forge_fails"])
                if "silent" in asked:
                    scenario.faults["silent"] = [host for host in asked["silent"] if host in HOSTS]
                if "address_allowed" in asked:
                    scenario.collector.allowed_address.return_value = bool(asked["address_allowed"])
                return self._send(200, dict(scenario.faults, address_allowed=scenario.collector.allowed_address.return_value))
            if scenario.faults["drop_replies"] > 0 and path.startswith(writes):
                scenario.faults["drop_replies"] -= 1
                reply, self.wfile = self.wfile, io.BytesIO()  # the write is carried out; its answer never leaves
                try:
                    super().do_POST()
                finally:
                    self.wfile = reply
                self.close_connection = True
                return None
            return super().do_POST()

    return Faulty
