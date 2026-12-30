"""A local collector with seeded coordination state, for the console's Coordination surfaces.

    python3 tests/coordination_fixture.py --port 8791 [--legacy] [--scenario renderings|recovery [--live]]
                                          [--tls FOLDER [--tls-port 8792] [--tls-name NAME]]

Serves ui/ and the real API from a real Collector over a fixed fleet: three hosts
(one whose runner reports no memory bound, one whose agent predates activity
reporting), a busy heavy runner, a waiting job, an AWS overflow pool. It seeds,
through the collector's own HTTP routes: host claims (one idle), a running
intent, a conflicting intent waiting in the controller inbox, a question, a
controller holding the role, unclaimed activity, an access grant, the fleet in
detect with one host enforcing. Sign in with any token (login ``operator``); a
token ending in ``-ro`` is read-only.

``--scenario renderings`` serves the state the mobile renderings show instead, on a pinned clock
(tests/renderings_scenario.py): the mobile apps and their screenshots run against it. ``--scenario
recovery`` is that morning with a guarded recovery registered and started (tests/recovery_scenario.py).
With ``--live`` the clock runs and the agents carry out the controls an app sends.

``--tls FOLDER`` also serves HTTPS, as the collector's ``operator_https`` listener does, with a
certificate from a local authority kept in FOLDER (tests/fixture_tls.py says how a simulator or an
emulator is made to trust ``FOLDER/ca.pem``). The plain loopback listener stays.

``--legacy`` answers 404 for every route the live collector (ledger only)
does not serve yet, so each surface can be seen degrading. The console tests
(tests/test_coordination_console.py) use ``Fixture`` to get real API bodies.
"""
from __future__ import annotations

import argparse
import http.server
import json
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [path for path in (str(ROOT), str(ROOT / "tests")) if path not in sys.path]

from cifleet import activity_match, claims  # noqa: E402
from cifleet.collector import Collector, make_handler  # noqa: E402
from cifleet.forgejo import Forgejo  # noqa: E402
import fixture_tls  # noqa: E402

GIB = 2 ** 30
# Routes the live collector (ledger only, before the controller, activity and access) does not serve.
LEGACY_ABSENT = ("/api/controller", "/api/requests", "/api/activity", "/api/access", "/api/claims/preview",
                 "/api/occupancy")
SHARED_FP = "SHA256:" + "s" * 43
ROGG_ACTIVITY = [{"id": "session-41", "kind": "session", "user": "operator", "source": "192.0.2.20",
                  "command": "cargo build --release -p plurxd", "memory": 6 * GIB, "cpu": 3.2, "interactive": True,
                  "remote": True, "access": {"key": "shared"}}]


def _runner(name, alias, cap, **extra):
    return {"name": name, "alias": alias, "online": True, "paused": False, "busy": 0, "labels": [],
            "controls": ["drain"], "usage": {"rss": GIB, "mem_cap": None if cap is None else cap * GIB}} | extra


def _host(name, mem, alias=None):
    return {"name": name, "alias": alias or name, "agent_age": 4, "vms": [],
            "metrics": {"mem_total": mem * GIB, "cpu_cores": 16, "mem_used": {"ci": GIB, "plurx": 0, "other": 2 * GIB}}}


def snapshot(now: int) -> dict:
    runners = [_runner("g-01", "buildhost", 16), _runner("g-02", "buildhost", 12),
               _runner("rogg-heavy", "worker5", 20, busy=1), _runner("worker3-ci", "worker3", None),
               _runner("aws-heavy-1", "aws", None, cloud=True, controls=[])]
    return {"generated": now, "fresh": True, "age": 0, "forge": {"ok": True, "version": "fixture"},
            "counts": {"waiting": 1, "blocked": 0}, "agents": {"buildhost": {}, "workstation": {}, "worker3": {}},
            "hosts": [_host("buildhost", 64), _host("workstation", 30, alias="worker5"), _host("worker3", 32)],
            "runners": runners,
            "pools": [{"name": "ci-heavy", "labels": ["ci-heavy"], "runners": ["rogg-heavy", "aws-heavy-1"]},
                      {"name": "ci-general", "labels": ["ci-general"], "runners": ["g-01", "g-02"]}],
            "jobs": {"running": [{"job_id": 901, "task_id": 9901, "name": "rust unit tests", "repo": "example/api",
                                  "runner": "rogg-heavy", "started": now - 1500, "elapsed": 1500, "p50": 900,
                                  "runs_on": ["ci-heavy"]}],
                     "waiting": [{"job_id": 902, "name": "android build", "repo": "example/api", "class": "busy",
                                  "reason": "all 1 usable eligible runners are busy", "waited": 420,
                                  "runs_on": ["ci-heavy"], "pool": "ci-heavy"}],
                     "blocked": []},
            "finished": [], "prs": [], "drift": [], "activity": {}}


class Fixture:
    """The collector, its HTTP server and a refresh thread keeping the snapshot and activity current."""

    def __init__(self, *, legacy=False, port=0):
        self.legacy = legacy
        self.folder = TemporaryDirectory()
        path = Path(self.folder.name)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path / "ca")], check=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path / "session")], check=True)
        self.session_key = (path / "session.pub").read_text().strip()
        config = {"forge_url": "http://forge:3000", "token": "read", "repo": "example/fleet",
                  "db": str(path / "collector.db"),
                  "access": {"login_user": "operator", "ca_key_file": str(path / "ca")}}
        self.collector = Collector(config, forge=Forgejo("http://forge:3000", "example/fleet", "read"),
                                   clock=lambda: int(time.time()))
        self.collector.operator = Mock(side_effect=lambda token: ("operator", not token.endswith("-ro")))
        self.collector.allowed_address = Mock(return_value=True)
        self.collector.overflow = Mock(return_value={"state": "ok", "reason": "", "paused": False, "pools": [
            {"name": "aws-heavy", "live_vms": 1, "max_vms": 4, "outlook": {"waiting": 2, "old": 1, "held": "covered"}}]})
        self.collector.rebuild = lambda now: self.collector.snapshot
        self.refresh()
        handler = make_handler(self.collector)
        if legacy:
            class Legacy(handler):
                def _absent(self):
                    path = self.path.split("?")[0]
                    if path.startswith(LEGACY_ABSENT):
                        body = b'{"error": "not found"}'
                        self.send_response(404)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return True
                    return False

                def do_GET(self):
                    if not self._absent():
                        super().do_GET()

                def do_POST(self):
                    if not self._absent():
                        super().do_POST()
            handler = Legacy
        self.handler, self.tls_server = handler, None
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.stop_event = Event()
        Thread(target=self.server.serve_forever, daemon=True).start()
        Thread(target=self._refresh_loop, daemon=True).start()

    def refresh(self):
        now = int(time.time())
        snap = snapshot(now)
        try:
            active = claims.active_claims(self.collector.store, now)
        except Exception:  # noqa: BLE001 - a fixture refresh never stops the server
            active = []
        reports = {
            "buildhost": {"agent": "buildhost", "ts": now, "received": now,
                      "activity": {"state": "observed", "at": now, "items": []}},
            "worker5": {"agent": "workstation", "ts": now, "received": now,
                     "activity": {"state": "observed", "at": now, "items": [
                         dict(item, since=now - 1500) for item in ROGG_ACTIVITY]}},
            "worker3": {"agent": "worker3", "ts": now, "received": now},  # an agent from before activity reporting
        }
        modes = self.collector.store.access.modes()
        mode = lambda host: self.collector.store.access.mode_for({"worker5": "workstation"}.get(host, host), modes)
        previous = (self.collector.snapshot or {}).get("activity", {}).get("seen")
        snap["activity"] = activity_match.match(
            reports, active, runners=snap["runners"], running=snap["jobs"]["running"],
            waiting=snap["jobs"]["waiting"], pools=snap["pools"], now=now, previous=previous,
            alias=lambda name: {"workstation": "worker5"}.get(name, name), cloud=frozenset({"aws"}),
            access_mode=mode)
        self.collector.snapshot = snap

    def _refresh_loop(self):
        while not self.stop_event.wait(2):
            self.refresh()

    def call(self, path, payload=None, token="fixture"):
        headers = {"Authorization": "token " + token} if token else {}
        data = None if payload is None else json.dumps(payload).encode()
        try:
            with urlopen(Request(self.base + path, data=data, headers=headers), timeout=10) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def seed(self):
        """Holds, a controller, inbox requests, a grant and access modes, through the collector's own routes."""
        def ok(result, *statuses):
            if result[0] not in (statuses or (200,)):
                raise RuntimeError(f"seeding failed: {result}")
            return result[1]

        codex = {"harness": "codex", "session": "019a7c-codex-thread", "effort": "E-4E7F29B898"}
        claude = {"harness": "claude", "session": "c1d2e3f4-claude-session", "effort": "E-BCB7774B8E"}
        build = ok(self.call("/api/claims", {"request_id": "1" * 32, "holder": codex, "ttl": 7200,
                                             "purpose": "plurx release build", "host": "buildhost",
                                             "need": {"memory_mib": 16 * 1024, "cpus": 8}}))
        ok(self.call("/api/claims", {"request_id": "2" * 32, "holder": claude, "ttl": 3600,
                                     "purpose": "bisect a flaky test", "host": "buildhost",
                                     "need": {"memory_mib": 4 * 1024, "cpus": 2}}))
        now = int(time.time())
        for n, (runner, name, start, length, status) in enumerate([
                ("rogg-heavy", "rust unit tests", 19000, 1100, "success"), ("rogg-heavy", "android build", 12000, 2400, "failure"),
                ("rogg-heavy", "rust unit tests", 6000, 1000, "success"), ("g-01", "lint", 15000, 300, "success"),
                ("g-02", "web tests", 9000, 900, "success"), ("g-01", "lint", 2400, 280, "success"),
                ("worker3-ci", "docs", 8000, 600, "success")]):
            self.collector.store.upsert_task({"task_id": 9000 + n, "job_id": 800 + n, "name": name, "repo": "example/api",
                                              "runner": runner, "status": status, "started": now - start,
                                              "stopped": now - start + length})
        ok(self.call("/api/intents", {"request_id": "3" * 32, "holder": claude, "ttl": 2700,
                                      "summary": "restart runner 60 after the config change",
                                      "resources": ["runner:g-02"], "disruptive": False}))
        if self.legacy:  # the live collector has the ledger only
            self.refresh()
            return
        ok(self.call("/api/controller/take", {"holder": claude}))
        ok(self.call("/api/intents", {"request_id": "4" * 32, "holder": codex, "ttl": 1800, "wait": 7200,
                                      "summary": "kernel update and reboot", "resources": ["host:buildhost"],
                                      "disruptive": True}), 202)
        ok(self.call("/api/requests", {"request_id": "5" * 32, "holder": codex, "kind": "question", "ttl": 3600,
                                       "summary": "may I run the 30 min soak on workstation tonight?"}))
        ok(self.call("/api/access/mode", {"scope": "fleet", "mode": "detect", "reason": "fixture: detect"}))
        ok(self.call("/api/access/mode", {"scope": "buildhost", "mode": "enforce", "reason": "fixture: rollout step 3"}))
        ok(self.call("/api/access/grants", {"request_id": "6" * 32, "holder": codex,
                                            "claim": build["claim"]["id"], "public_key": self.session_key}))
        now = int(time.time())
        self.collector.store.access.ingest("buildhost", {
            "schema": 1, "installed": True, "wanted": "enforce", "applied": "enforce", "generation": 3,
            "applied_at": now - 300, "checks": {"at": now - 600, "break_glass": "verified", "managed": True,
                                                "ca_fingerprints": [], "shared_elsewhere": []},
            "logins": [{"at": now - 3000, "pid": 4100, "user": "operator", "source": "192.0.2.20",
                        "key": "shared", "fingerprint": SHARED_FP}],
            "ended": [], "sessions": []}, now)
        self.refresh()

    def serve_tls(self, folder, *, port=0, names=()):
        """Also serve over HTTPS under the local authority kept in ``folder``. Returns the HTTPS origin."""
        self.tls_server, origin = fixture_tls.listen(self.collector, self.handler, folder, port=port, names=names)
        return origin

    def close(self):
        self.stop_event.set()
        for server in filter(None, (self.server, self.tls_server)):
            server.shutdown()
            server.server_close()
        self.collector.store.close()
        self.folder.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8791)
    parser.add_argument("--legacy", action="store_true", help="404 the routes the live collector lacks")
    parser.add_argument("--scenario", choices=("coordination", "renderings", "recovery"), default="coordination",
                        help="renderings: the mobile renderings' fleet on a pinned clock; recovery: the same "
                             "with the store pool's guarded recovery registered and started")
    parser.add_argument("--live", action="store_true",
                        help="renderings and recovery: run the clock and let the agents carry out controls")
    parser.add_argument("--tls", metavar="FOLDER",
                        help="also serve HTTPS under the local authority kept in FOLDER (made there if absent)")
    parser.add_argument("--tls-port", type=int, help="the HTTPS port (default: --port plus one)")
    parser.add_argument("--tls-name", action="append", default=[], metavar="NAME",
                        help="a further name or address for the certificate, beside this machine's own")
    args = parser.parse_args()
    if args.scenario != "coordination":
        if args.legacy:
            parser.error("--legacy applies to the coordination scenario")
        if args.scenario == "recovery":
            from recovery_scenario import Recovery as Scenario
        else:
            from renderings_scenario import Renderings as Scenario
        fixture = Scenario(port=args.port)
        if args.live:
            fixture.live()
        print(f"{args.scenario} fixture at {fixture.base} (clock "
              f"{'running from' if args.live else 'pinned at'} {fixture.now})", flush=True)
    else:
        fixture = Fixture(legacy=args.legacy, port=args.port)
        fixture.seed()
        print(f"coordination fixture at {fixture.base}/#coordination ({'legacy routes' if args.legacy else 'current main'})",
              flush=True)
    if args.tls:
        origin = fixture.serve_tls(args.tls, port=args.tls_port or args.port + 1, names=args.tls_name)
        print(f"also at {origin}; clients trust {Path(args.tls).resolve() / 'ca.pem'}", flush=True)
    try:
        Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        fixture.close()


if __name__ == "__main__":
    main()
