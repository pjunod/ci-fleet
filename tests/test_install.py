"""Runner discovery, and the installers' argument handling and SSH transport."""

from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cifleet import agent as agent_module, discover, fleet  # noqa: E402


def fake_systemd(units: dict, virt: str = "none", incus: str = "", loaded: str = "", starts: dict = {}):
    """`execute` answering systemctl, systemd-detect-virt and incus like a real host."""
    calls = []

    def execute(*args, **kwargs):
        calls.append(args)
        if args[0] == "incus":
            return incus
        if args[0] == "systemd-detect-virt":
            return virt if virt != "none" else "exit 1: none"
        if args[:2] == ("systemctl", "list-unit-files"):
            return "".join(f"{unit} enabled enabled\n" for unit in units)
        if args[:2] == ("systemctl", "list-units"):
            return loaded
        if args[:2] == ("systemctl", "show") and "ExecStart" in args:
            return starts.get(args[-1], "") + "\n"
        if args[:2] == ("systemctl", "show"):
            return units[args[-1]] + "\n"
        raise AssertionError(args)
    return execute, calls


class DiscoverLinuxCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_host_mode_units_take_their_name_from_the_runner_file(self):
        work = self.dir / "forgejo-runner-02"
        work.mkdir()
        (work / ".runner").write_text(json.dumps({"name": "gha-buildhost-general-02", "uuid": "x", "token": "t"}))
        execute, _ = fake_systemd({"forgejo-runner-gha-buildhost-general-02.service": str(work),
                                   "forgejo-runner-gha-buildhost-android-01.service": "",
                                   "forgejo-runner@.service": ""})
        found = discover.discover(execute, False, runner_vms=self.dir / "absent.json")
        self.assertEqual((found["role"], found["host"]), ("host", "buildhost"))
        self.assertNotIn("incus_project", found)
        self.assertNotIn("incomplete", found)
        self.assertEqual(found["runners"], [
            {"name": "gha-buildhost-general-02", "kind": "systemd", "unit": "forgejo-runner-gha-buildhost-general-02.service",
             "uuid": "x", "work": str(work)},
            {"name": "gha-buildhost-android-01", "kind": "systemd", "unit": "forgejo-runner-gha-buildhost-android-01.service"}])

    def test_each_template_instance_is_a_runner_and_the_template_is_not(self):
        def unit(name):
            return f"forgejo-runner@{name}.service"
        paths = {}
        for name in ("gha-billy-general-01", "gha-billy-general-02", "gha-billy-general-03"):
            work = self.dir / name
            work.mkdir()
            paths[unit(name)] = str(work)
        uuid = "00000000-0000-4000-8000-000000000001"
        (self.dir / "gha-billy-general-01" / ".runner").write_text(json.dumps({"name": "gha-billy-general-01",
                                                                               "uuid": "x"}))
        (self.dir / "gha-billy-general-02" / "config.yml").write_text(
            f"runner:\n  envs:\n    RUNNER_NAME: a-variable-for-jobs\nserver:\n  connections:\n    a:\n      uuid: {uuid}\n")
        start = ("{ path=/usr/local/bin/forgejo-runner ; argv[]=/usr/local/bin/forgejo-runner daemon "
                 "--config config.yml ; ignore_errors=no }")  # relative to the instance's WorkingDirectory
        execute, _ = fake_systemd({**paths, "forgejo-runner-gha-billy-heavy-01.service": ""}, starts=dict.fromkeys(
            paths, start), loaded=(
            f"{unit('gha-billy-general-01')} loaded active running Forgejo runner\n"
            f"\u25cf {unit('gha-billy-general-02')} loaded failed failed Forgejo runner\n"
            f"{unit('gha-billy-general-08')} masked inactive dead x\n"
            f"{unit('gha-billy-general-09')} not-found inactive dead x\n"))
        real = execute

        def listing(*args, **kwargs):  # list-unit-files names the template, never its instances
            if args[:2] == ("systemctl", "list-unit-files"):
                return "forgejo-runner@.service enabled enabled\nforgejo-runner-gha-billy-heavy-01.service enabled enabled\n"
            return real(*args, **kwargs)
        paused = self.dir / "paused"
        paused.mkdir()
        (paused / "gha-billy-general-03").write_text(json.dumps({"state": "stopped",
                                                                 "unit": unit("gha-billy-general-03")}))
        (paused / "gha-billy-general-01").write_text(json.dumps({"unit": unit("gha-billy-general-01")}))
        (paused / "odd").write_text(json.dumps({"unit": "sshd@x.service"}))
        (paused / "bare").write_text(json.dumps({"unit": "forgejo-runner@.service"}))
        (paused / "torn").write_text("{")
        (paused / ".gone.1.2.new").write_text(json.dumps({"unit": unit("gone")}))
        found = discover.resolve({"collector": "c", "paused_dir": str(paused)}, listing, False,
                                 runner_vms=self.dir / "absent.json")
        self.assertNotIn("incomplete", found)
        self.assertEqual(found["host"], "billy")
        self.assertEqual([(r["name"], r["unit"], r.get("uuid"), r.get("work")) for r in found["runners"]], [
            ("gha-billy-heavy-01", "forgejo-runner-gha-billy-heavy-01.service", None, None),
            ("gha-billy-general-01", unit("gha-billy-general-01"), "x", str(self.dir / "gha-billy-general-01")),
            ("gha-billy-general-02", unit("gha-billy-general-02"), uuid, str(self.dir / "gha-billy-general-02")),
            ("gha-billy-general-03", unit("gha-billy-general-03"), None, str(self.dir / "gha-billy-general-03"))])

    def test_a_failed_instance_listing_keeps_the_last_runners(self):
        execute, _ = fake_systemd({}, loaded="exit 1: Failed to connect to bus")
        previous = {"runners": [{"name": "keep", "kind": "systemd", "unit": "forgejo-runner@keep.service"}]}
        unit = "forgejo-runner@keep.service"
        listed = f"{unit} loaded active running x\n"

        def failing(probe):
            def run(*args, **kwargs):
                if probe in args:
                    raise subprocess.TimeoutExpired(args, 20)
                return listed if "list-units" in args else ""
            return run
        for name, probe in (("bus", execute), ("killed", fake_systemd({}, loaded="exit -9: ")[0]),
                            ("workdir", failing("WorkingDirectory")), ("config", failing("ExecStart"))):
            with self.subTest(name):
                found = discover.resolve({"collector": "c"}, probe, False, previous, paused=self.dir / "none",
                                         runner_vms=self.dir / "absent.json")
                self.assertEqual(len(found["incomplete"]), 1)
                self.assertEqual(found["runners"], previous["runners"])

    def test_instances_never_share_a_name(self):
        """Pause markers go by name: two runners of one name would act on each other's."""
        paths = {}
        for name, registered in (("a", "same"), ("b", "same"), ("c", "own"), ("X", None), ("d", "plain")):
            work = self.dir / name
            work.mkdir()
            paths[f"forgejo-runner@{name}.service"] = str(work)
            if registered:
                (work / ".runner").write_text(json.dumps({"name": registered, "uuid": name}))
        execute, _ = fake_systemd({"forgejo-runner-X.service": "", "forgejo-runner-plain.service": "", **paths},
                                  loaded="".join(f"{unit} loaded active running x\n" for unit in paths))

        def listing(*args, **kwargs):
            if "list-unit-files" in args:
                return "forgejo-runner-X.service disabled\nforgejo-runner-plain.service enabled\n"
            return execute(*args, **kwargs)
        found = discover.systemd_runners(listing)
        self.assertEqual([r["name"] for r in found], ["X", "plain", "a", "b", "own", "forgejo-runner@X", "d"])
        paused = self.dir / "paused"
        paused.mkdir()
        for marker, unit in (("same", "a"), ("before", "c"), ("X", "X")):  # each paused under the name it had then
            (paused / marker).write_text(json.dumps({"unit": f"forgejo-runner@{unit}.service"}))
        found = discover.systemd_runners(listing, paused=paused)
        self.assertEqual([r["name"] for r in found], ["X", "plain", "same", "b", "before", "forgejo-runner@X", "d"])

    def test_incus_host_reads_the_watchdog_vm_list_and_skips_retired_units(self):
        vms = self.dir / "runner-vms.json"
        vms.write_text(json.dumps({"project": "github-runners", "runners": [
            {"vm": "gha-m6-general-01", "unit": "forgejo-runner-gha-m6-general-01.service",
             "retire_units": ["forgejo-runner-gha-m6-general-03.service"]}]}))
        execute, _ = fake_systemd({"forgejo-runner-gha-m6-general-03.service": "/opt/old"})
        found = discover.discover(execute, False, runner_vms=vms)
        self.assertEqual(found["incus_project"], "github-runners")
        self.assertEqual(found["runners"], [{"name": "gha-m6-general-01", "kind": "incus", "vm": "gha-m6-general-01",
                                             "unit": "forgejo-runner-gha-m6-general-01.service"}])

    def test_without_a_vm_list_an_incus_member_reports_the_vms_placed_on_it(self):
        listing = ("gha-host1-general-01,VIRTUAL-MACHINE,here\n"
                   "gha-host2-android-01,VIRTUAL-MACHINE,host2\n"
                   "builder,CONTAINER,here\n")
        execute, calls = fake_systemd({}, incus=listing)
        with unittest.mock.patch.object(discover, "short_hostname", return_value="here"):
            found = discover.discover(execute, False, runner_vms=self.dir / "absent.json")
        self.assertEqual(found["incus_project"], "github-runners")
        self.assertEqual(found["runners"], [{"name": "gha-host1-general-01", "kind": "incus", "vm": "gha-host1-general-01",
                                             "unit": "forgejo-runner-gha-host1-general-01.service", "watchdog": False}])
        self.assertIn(("incus", "list", "--project", "github-runners", "--format", "csv", "--columns", "ntL"), calls)

    def test_an_empty_vm_list_means_retired_runners(self):
        vms = self.dir / "runner-vms.json"
        vms.write_text(json.dumps({"project": "github-runners", "runners": []}))
        execute, calls = fake_systemd({}, incus="gha-host4-general-01,VIRTUAL-MACHINE,\n")
        found = discover.discover(execute, False, runner_vms=vms)
        self.assertEqual(found["runners"], [])
        self.assertNotIn("incus_project", found)
        self.assertFalse([c for c in calls if c[0] == "incus"])

    def test_a_vm_without_incus_is_a_guest_and_a_vm_running_incus_is_a_host(self):
        execute, _ = fake_systemd({"forgejo-runner-gha-m6-general-02.service": "/opt/forgejo-runner"}, virt="kvm")
        found = discover.discover(execute, False, runner_vms=self.dir / "absent.json")
        self.assertEqual(found["role"], "guest")
        self.assertEqual([r["name"] for r in found["runners"]], ["gha-m6-general-02"])
        self.assertNotIn("incus_project", found)
        vms = self.dir / "runner-vms.json"
        vms.write_text(json.dumps({"runners": [{"vm": "gha-x-general-01"}]}))
        self.assertEqual(discover.discover(execute, False, runner_vms=vms)["role"], "host")

    def test_a_failing_probe_is_incomplete_and_keeps_the_last_runners(self):
        def execute(*args, **kwargs):
            if args[0] == "incus":
                return "exit 1: Error: cluster member is blocked"
            return "" if args[1] == "list-units" else "exit 1: " if args[1] == "list-unit-files" else "exit 1: none"
        found = discover.discover(execute, False, runner_vms=self.dir / "absent.json")
        self.assertEqual(found["runners"], [])
        self.assertEqual(len(found["incomplete"]), 1, found)
        previous = {"runners": [{"name": "keep", "kind": "incus", "vm": "keep", "unit": "u"}],
                    "incus_project": "github-runners"}
        resolved = discover.resolve({"collector": "c"}, execute, False, previous, runner_vms=self.dir / "absent.json")
        self.assertEqual([r["name"] for r in resolved["runners"]], ["keep"])
        self.assertEqual(resolved["incus_project"], "github-runners")

    def test_bad_files_never_raise(self):
        vms = self.dir / "runner-vms.json"
        for text in ("[1]", "{not json", json.dumps({"runners": [{"unit": "no-vm"}, "x"]})):
            vms.write_text(text)
            execute, _ = fake_systemd({})
            found = discover.discover(execute, False, runner_vms=vms)
            self.assertEqual(found["runners"], [])

    def test_missing_tools_mean_a_host_with_no_runners(self):
        def execute(*args, **kwargs):
            raise FileNotFoundError(args[0])
        found = discover.discover(execute, False, runner_vms=self.dir / "absent.json")
        self.assertEqual((found["role"], found["runners"]), ("host", []))

    def test_config_wins_and_extra_runners_are_added(self):
        execute, _ = fake_systemd({"forgejo-runner-a.service": ""})
        resolved = discover.resolve({"collector": "http://c:8790", "agent": "worker5",
                                     "extra_runners": [{"name": "arm", "kind": "lima", "vm": "plurx-ci-arm"}]},
                                    execute, False, runner_vms=self.dir / "absent.json")
        self.assertEqual(resolved["agent"], "worker5")
        self.assertEqual(resolved["host"], "worker5")
        self.assertEqual(resolved["token_file"], "/etc/ci-fleet/agent.token")
        self.assertEqual([r["name"] for r in resolved["runners"]], ["a", "arm"])
        self.assertNotIn("extra_runners", resolved)
        explicit = discover.resolve({"collector": "c", "runners": [{"name": "only", "kind": "systemd", "unit": "u"}]},
                                    execute, False, runner_vms=self.dir / "absent.json")
        self.assertEqual([r["name"] for r in explicit["runners"]], ["only"])
        self.assertEqual(discover.resolve({"discover": False, "agent": "x"}, execute, False), {"discover": False, "agent": "x"})


class DiscoverMacCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.dir = Path(self.tmp.name)
        self.daemons = self.dir / "LaunchDaemons"
        self.daemons.mkdir()
        self.users = self.dir / "Users"
        self.users.mkdir()

    @staticmethod
    def scutil(*args, **kwargs):
        if args[:3] == ("scutil", "--get", "LocalHostName"):
            return "Build-Laptop\n"
        raise AssertionError(args)

    def tearDown(self):
        self.tmp.cleanup()

    def yaml(self, name: str, uuid: str) -> Path:
        """A runner config.yaml in the shape forgejo-runner 12 writes: no name, a uuid."""
        path = self.dir / f"{name}.yaml"
        path.write_text(f"log:\n  level: info\nserver:\n  connections:\n    forgejo:\n      url: http://f\n"
                        f"      uuid: {uuid}\n      token: secret\n      labels: [macos]\nrunner:\n  uuid: 99999999\n")
        return path

    def test_standby_and_launchd_primaries(self):
        standby_yaml = self.yaml("standby", "11111111-aaaa")
        standby = self.dir / "standby.json"
        standby.write_text(json.dumps({"pause_marker": "/var/lib/paused",
                                       "runner_command": ["/opt/homebrew/bin/forgejo-runner", "daemon", "--config",
                                                          str(standby_yaml)]}))
        primary_yaml = self.yaml("primary", "22222222-bbbb")
        with primary_yaml.open("a") as config:
            config.write("  capacity: 2\n")
        label = "org.forgejo.actions.runner.plurx.gha-mba-apple-01"
        (self.daemons / f"{label}.plist").write_bytes(plistlib.dumps(
            {"Label": label, "ProgramArguments": ["/opt/homebrew/bin/forgejo-runner", "daemon", "--config",
                                                  str(primary_yaml)]}))
        (self.daemons / "org.forgejo.actions.runner.bare.plist").write_bytes(plistlib.dumps(
            {"Label": "org.forgejo.actions.runner.bare", "ProgramArguments": ["forgejo-runner", "daemon"]}))
        (self.daemons / "org.forgejo.actions.runner.broken.plist").write_text("not a plist")
        (self.daemons / "org.forgejo.actions.runner.truncated.plist").write_text('<?xml version="1.0"?><plist><dict><key>')
        (self.daemons / "org.forgejo.actions.runner.list.plist").write_bytes(plistlib.dumps([1, 2]))
        with unittest.mock.patch.object(discover, "short_hostname", return_value="Build-Mac"):
            found = discover.discover(self.scutil, True, standby=standby, daemons=self.daemons, users=self.users)
        self.assertEqual(found["role"], "host")
        self.assertEqual(found["runners"], [
            {"name": "build-laptop-standby", "kind": "standby", "pause_marker": "/var/lib/paused",
             "match": f"daemon --config {standby_yaml}", "uuid": "11111111-aaaa"},
            {"name": "bare", "kind": "launchd", "domain": "system", "label": "org.forgejo.actions.runner.bare",
             "plist": str(self.daemons / "org.forgejo.actions.runner.bare.plist"), "match": "forgejo-runner daemon"},
            {"name": "gha-mba-apple-01", "kind": "launchd", "domain": "system", "label": label,
             "plist": str(self.daemons / f"{label}.plist"), "match": f"daemon --config {primary_yaml}",
             "config": str(primary_yaml),
             "uuid": "22222222-bbbb", "capacity": 2}])
        self.assertEqual(found["host"], "mba", "the host is the gha-<host>- every runner here shares")
        self.assertEqual(found["agent"], "build-laptop", "LocalHostName, not the DHCP name")
        self.assertEqual(discover.resolve({}, self.scutil, True, standby=standby, daemons=self.daemons,
                                          users=self.users)["token_file"], "/usr/local/etc/ci-fleet/agent.token")


    def test_a_launchd_runner_started_with_the_short_config_flag_is_matched_as_its_process_shows_it(self):
        config = self.yaml("short", "44444444-dddd")
        label = "org.forgejo.actions.runner.plurx.gha-mba-apple-02"
        (self.daemons / f"{label}.plist").write_bytes(plistlib.dumps(
            {"Label": label, "ProgramArguments": ["/opt/homebrew/bin/forgejo-runner", "daemon", "-c", str(config)]}))
        found = discover.discover(self.scutil, True, standby=self.dir / "none.json", daemons=self.daemons,
                                  users=self.users)
        runner = next(r for r in found["runners"] if r.get("label") == label)
        # `ps` shows `daemon -c <path>`: a match on `--config` would find no process, so no usage and no idle proof.
        self.assertEqual((runner["match"], runner["config"]), (f"daemon -c {config}", str(config)))

    def test_a_user_launchagent_standby_and_lima_vms(self):
        """The M3's standby controller and Lima VM run as the user, from LaunchAgents."""
        agents = self.users / "operator" / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        config = self.dir / "apple-standby.json"
        runner_yaml = self.yaml("standby", "33333333-cccc")
        config.write_text(json.dumps({"pause_marker": "/opt/homebrew/var/lib/forgejo-runner/ci-fleet-paused",
                                      "runner_command": ["/opt/homebrew/bin/forgejo-runner", "daemon", "--config",
                                                         str(runner_yaml)]}))
        (agents / "tv.plurx.apple-standby.plist").write_bytes(plistlib.dumps(
            {"Label": "tv.plurx.apple-standby",
             "ProgramArguments": ["/usr/bin/python3", "/Users/operator/.local/bin/plurx-apple-standby",
                                  "--config", str(config)]}))
        (agents / "io.lima-vm.autostart.plurx-ci-arm.plist").write_bytes(plistlib.dumps(
            {"Label": "io.lima-vm.autostart.plurx-ci-arm",
             "ProgramArguments": ["/opt/homebrew/bin/limactl", "start", "plurx-ci-arm", "--foreground"]}))
        (agents / "io.lima-vm.autostart.plurx-ci-arm.plist.bak-20261011").write_text("old")
        found = discover.discover(self.scutil, True, standby=self.dir / "absent.json", daemons=self.daemons,
                                  users=self.users)
        import pwd
        owner = pwd.getpwuid(os.getuid()).pw_name  # the plist's owner, not the folder name
        self.assertEqual(found["runners"], [
            {"name": "build-laptop-standby", "kind": "standby",
             "pause_marker": "/opt/homebrew/var/lib/forgejo-runner/ci-fleet-paused",
             "match": f"daemon --config {runner_yaml}", "uuid": "33333333-cccc",
             "standby_config": str(config), "controller_plist": str(agents / "tv.plurx.apple-standby.plist")},
            {"name": "lima-plurx-ci-arm", "kind": "lima", "vm": "plurx-ci-arm", "user": owner,
             "limactl": "/opt/homebrew/bin/limactl"}])

    def test_extra_runners_name_a_discovered_lima_vm(self):
        agents = self.users / "operator" / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        (agents / "io.lima-vm.autostart.plurx-ci-arm.plist").write_bytes(plistlib.dumps({"Label": "x"}))
        resolved = discover.resolve(
            {"collector": "c", "extra_runners": [{"name": "gha-mbp-linux-arm-01", "kind": "lima",
                                                  "vm": "plurx-ci-arm", "user": "operator"}]},
            self.scutil, True, standby=self.dir / "absent.json", daemons=self.daemons, users=self.users)
        self.assertEqual([r["name"] for r in resolved["runners"]], ["gha-mbp-linux-arm-01"])

    def test_an_old_standby_controller_is_reported_without_controls(self):
        config = self.dir / "old-standby.json"
        config.write_text(json.dumps({"runner_command": ["/opt/homebrew/bin/forgejo-runner", "daemon", "--config",
                                                         str(self.yaml("old", "44444444-dddd"))]}))
        runners = discover.mac_runners(config, self.daemons, self.users, "mbp")
        self.assertEqual([(r["kind"], r.get("uuid"), "pause_marker" in r) for r in runners],
                         [("standby", "44444444-dddd", False)])
        agent = agent_module.Agent({"agent": "mbp", "runners": runners}, execute=lambda *a, **k: "")
        agent.is_mac = False
        report = agent.runner_report(runners[0])
        self.assertEqual((report["paused"], report["controls"]), (False, []))
        result = agent.perform({"action": "drain", "target": runners[0]["name"]})
        self.assertIn("no pause marker", result["result"])

    def test_a_failing_scutil_keeps_the_last_agent_id(self):
        def execute(*args, **kwargs):
            raise subprocess.TimeoutExpired(args, 5)
        previous = {"agent": "build-laptop", "host": "maca", "runners": []}
        resolved = discover.resolve({"collector": "c"}, execute, True, previous, standby=self.dir / "absent.json",
                                    daemons=self.daemons, users=self.users)
        self.assertEqual((resolved["agent"], resolved["host"]), ("build-laptop", "maca"))
        self.assertTrue(resolved["incomplete"])

    def test_a_root_agent_runs_limactl_as_the_vm_owner(self):
        agent = agent_module.Agent({"agent": "a"}, execute=lambda *a, **k: "")
        runner = {"name": "r", "kind": "lima", "vm": "v", "user": "operator", "limactl": "/opt/homebrew/bin/limactl"}
        with unittest.mock.patch.object(agent_module.os, "geteuid", return_value=0):
            self.assertEqual(agent._limactl(runner), ["sudo", "-n", "-H", "-u", "operator", "/opt/homebrew/bin/limactl"])
        with unittest.mock.patch.object(agent_module.os, "geteuid", return_value=501):
            self.assertEqual(agent._limactl(runner), ["/opt/homebrew/bin/limactl"])

    def test_config_yaml_uuid_reads_only_the_connections_block(self):
        plain = self.dir / "plain.yaml"
        plain.write_text("runner:\n  uuid: 33333333-cccc\nserver:\n  connections:\n    forgejo:\n      url: u\n"
                         "cache:\n  uuid: 44444444-dddd\n")
        self.assertIsNone(discover.config_yaml_uuid(plain))
        self.assertEqual(discover.config_yaml_uuid(self.yaml("x", "55555555-eeee")), "55555555-eeee")


class GuestRelayCase(unittest.TestCase):
    def host(self, outputs):
        calls, pushed = [], []

        def execute(*args, **kwargs):
            calls.append(args)
            return outputs.get(args[4], "")
        host = agent_module.Agent({"agent": "m6", "collector": "http://c", "incus_project": "github-runners",
                                   "runners": [{"name": vm, "kind": "incus", "vm": vm, "unit": "u"} for vm in outputs]},
                                  execute=execute)
        host.incus["vms"] = [{"name": vm, "status": "Running"} for vm in outputs] + [
            {"name": "not-a-runner", "status": "Running"}]
        host.push = lambda body: pushed.append(body) or {}
        return host, calls, pushed

    def test_a_guest_writes_its_report_and_the_host_relays_each_new_one_once(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as tmp:
            outbox = Path(tmp) / "run" / "report.json"
            guest = agent_module.Agent({"agent": "gha-m6-general-02", "role": "guest",
                                        "collector": f"file:{outbox}"}, execute=lambda *a, **k: "")
            self.assertEqual(guest.push({"agent": "gha-m6-general-02", "role": "guest", "ts": 100,
                                         "runners": [{"name": "gha-m6-general-02", "kind": "systemd"}],
                                         "tasks": [{"task_id": 7, "usage": {"cpu": 1}}],
                                         "host_metrics": {"cpu_cores": 4}}), {})
            report = outbox.read_text()
        host, calls, pushed = self.host({"gha-m6-general-02": "1000\n995\n" + report})
        with unittest.mock.patch.object(agent_module.time, "time", return_value=5000):
            host.relay_guests()
            host.relay_guests()  # the same file (same mtime) is not sent twice
        self.assertEqual(pushed, [{"agent": "gha-m6-general-02", "host": "gha-m6-general-02", "role": "guest",
                                   "ts": 5000, "results": [], "version": "",
                                   "runners": [{"name": "gha-m6-general-02", "kind": "systemd"}],
                                   "tasks": [{"task_id": 7, "usage": {"cpu": 1}}]}])
        self.assertEqual({c[4] for c in calls}, {"gha-m6-general-02"})

    def test_hostile_or_stale_guest_output_is_dropped_without_raising(self):
        forged = json.dumps({"agent": "m6", "role": "host", "host_metrics": {"cpu_cores": 999}, "ts": [],
                             "runners": [{"kind": "x"}, {"name": "gha-x"}], "tasks": [{"task_id": "7"}]})
        host, _, pushed = self.host({
            "stale": "1000\n900\n{}",                      # written 100 s ago on the guest's clock
            "garbage": "1000\n999\nnot json",
            "array": "1000\n999\n[1]",
            "no-file": "1000\nstat: cannot stat\n",
            "forged": "1000\n999\n" + forged,
        })
        host.relay_guests()
        self.assertEqual(len(pushed), 1)
        self.assertEqual((pushed[0]["agent"], pushed[0]["role"]), ("forged", "guest"))
        self.assertNotIn("host_metrics", pushed[0])
        self.assertEqual(pushed[0]["runners"], [{"name": "gha-x"}])
        self.assertEqual(pushed[0]["tasks"], [])


class UuidNamingCase(unittest.TestCase):
    def test_a_runner_known_by_uuid_takes_the_forge_name_and_nameless_entries_are_skipped(self):
        agents = {"mba": {"agent": "mba", "role": "host", "runners": [
            {"name": "gha-mba-apple-01", "uuid": "u-1", "kind": "launchd", "controls": ["drain"]},
            {"kind": "launchd"}, "junk"]}}
        found = fleet._agent_runners(agents, {"u-1": "gha-maca-apple-01"})
        self.assertEqual(list(found), ["gha-maca-apple-01"])
        self.assertEqual(found["gha-maca-apple-01"]["name"], "gha-maca-apple-01")

    def test_a_mac_agents_host_follows_the_forge_names_of_its_runners(self):
        report = {"agent": "build-laptop", "host": "mba", "runners": [
            {"name": "gha-mba-apple-01", "uuid": "u-1"}, {"name": "lima-plurx-ci-arm"}]}
        self.assertEqual(fleet.report_host(report, {"u-1": "gha-maca-apple-01"}), "maca")
        self.assertIsNone(fleet.report_host({"runners": "junk"}, {}))
        self.assertIsNone(fleet.report_host({"runners": [{"name": "x", "uuid": []}]}, {}))
        m3 = {"runners": [{"name": "build-laptop-3-standby", "uuid": "u-2", "kind": "standby"},
                          {"name": "gha-mbp-linux-arm-01", "kind": "lima"}]}
        self.assertEqual(fleet.report_host(m3, {"u-2": "gha-macb-apple-01"}), "macb",
                         "the Mac's own runner outranks its Lima VM's name")

    def test_the_agent_finds_a_command_target_by_uuid(self):
        agent = agent_module.Agent({"agent": "mba", "runners": [
            {"name": "gha-mba-apple-01", "uuid": "u-1", "kind": "launchd", "label": "l"}]},
            execute=lambda *a, **k: "")
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as tmp:
            agent.paused_dir = Path(tmp)
            result = agent.perform({"id": "c", "action": "nope", "target": "gha-maca-apple-01", "uuid": "u-1"})
        self.assertNotIn("not managed by this agent", result["result"])


def fake_ssh(directory: Path) -> Path:
    """An `ssh` that runs the remote command locally, as a real ssh hands it to the remote shell."""
    bin_dir = directory / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text('#!/bin/bash\nwhile [ "$#" -gt 0 ]; do case $1 in -o|-i) shift 2 ;; -*) shift ;; *) break ;; esac; done\n'
                   'shift\nexec bash -c "$*"\n')
    ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
    return bin_dir


class InstallerCase(unittest.TestCase):
    def test_install_refuses_bad_arguments_before_touching_anything(self):
        for args in ([], ["web"], ["agent", "--forge-token-file", "x"], ["collector", "--guests"],
                     ["agent", "a.json", "b.json"]):
            result = subprocess.run([str(ROOT / "deploy/install")] + args, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, (args, result.stderr))
            self.assertIn("usage", result.stderr)

    def test_fleet_install_check_runs_discovery_on_each_host_and_leaves_nothing(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            env = dict(os.environ, PATH=f"{fake_ssh(Path(tmp))}:{os.environ['PATH']}", HOME=str(home))
            result = subprocess.run([sys.executable, str(ROOT / "deploy/fleet-install"), "--check",
                                     "--collector", "u@127.0.0.1", "--port", "9", "u@host-a"],
                                    capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("== u@127.0.0.1 (collector)", result.stdout)
            self.assertIn("== u@host-a", result.stdout)
            self.assertEqual(result.stdout.count("agent   "), 2, result.stdout)
            self.assertIn("UNREACHABLE http://127.0.0.1:9", result.stdout)
            self.assertEqual(list(home.iterdir()), [], "the scratch checkout is removed")

    def test_fleet_install_bundle_carries_only_runtime_files(self):
        sys.path.insert(0, str(ROOT / "deploy"))
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("fleet_install", str(ROOT / "deploy/fleet-install"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("fleet_install", loader))
        loader.exec_module(module)
        import io
        import tarfile
        names = tarfile.open(fileobj=io.BytesIO(module.bundle())).getnames()
        self.assertIn("deploy/install", names)
        self.assertIn("cifleet/discover.py", names)
        self.assertIn("cifleet/agent_executor.py", names)
        self.assertIn("cifleet/recovery.py", names)
        self.assertIn("cifleet/recovery_cli.py", names)
        self.assertIn("ui/recovery.js", names)
        self.assertIn("cifleet/supervisor.py", names)
        self.assertIn("cifleet/supervisor_cli.py", names)
        self.assertIn("ui/supervisor.js", names)
        self.assertIn("ui/capacity.js", names)
        self.assertIn("ui/overflow.js", names)
        self.assertIn("cifleet/overflow_view.py", names)
        self.assertIn("cifleet/capacity.py", names)
        self.assertIn("cifleet/capacity_cli.py", names)
        self.assertIn("cifleet/action_protocol.py", names)
        self.assertIn("cifleet/action_delivery.py", names)
        self.assertIn("cifleet/agent_actions.py", names)
        self.assertFalse([n for n in names if "__pycache__" in n or n.startswith(("tests", ".git"))])

    def test_fleet_install_writes_an_org_wide_collector_config(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("fleet_install", str(ROOT / "deploy/fleet-install"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("fleet_install", loader))
        loader.exec_module(module)
        host = module.Host("u@127.0.0.1", ["ssh"])

        def config(*flags):
            return module.collector_config(module.build_parser().parse_args(["--collector", "u@x", *flags]), host)
        with self.assertRaisesRegex(SystemExit, "--org"):
            config()
        with self.assertRaisesRegex(SystemExit, "--repo"):
            config("--org", "acme", "--repo", "other/api")
        with self.assertRaisesRegex(SystemExit, "--listen"):
            config("--org", "acme", "host-a")
        self.assertEqual(config("--org", "acme", "--listen", "192.0.2.9", "host-a")["listen"], "192.0.2.9:8790")
        default = config("--org", "acme")
        self.assertEqual(default["listen"], "127.0.0.1:8790")
        self.assertEqual((default["org"], default["repo"], default["repos"]), ("acme", None, "auto"))
        chosen = config("--org", "acme", "--repo", "acme/api", "--watch", "web", "--watch", "other/api")
        self.assertEqual((chosen["org"], chosen["repo"], chosen["repos"]),
                         ("acme", "acme/api", ["acme/web", "other/api"]))


FAKE_SSHD = r'''#!/usr/bin/env python3
"""sshd -t and sshd -T -C for the access tests: the first value of a keyword wins, Include globs in order."""
import glob, os, sys
args = sys.argv[1:]
defaults = {"pubkeyauthentication": "yes", "authorizedkeysfile": ".ssh/authorized_keys .ssh/authorized_keys2",
            "trustedusercakeys": "none", "authorizedprincipalsfile": "none", "authorizedprincipalscommand": "none",
            "strictmodes": "yes"}
def read(path, out):
    for raw in open(path):
        words = raw.split()
        if not words or words[0].startswith("#"):
            continue
        if words[0].lower() == "include":
            for pattern in words[1:]:
                for name in sorted(glob.glob(pattern)):
                    if not (os.environ.get("FAKE_SSHD_IGNORE_FRAGMENT") and "ci-fleet-access" in name):
                        read(name, out)
        elif len(words) < 2:
            sys.exit(path + ": " + words[0] + " needs a value")
        else:
            out.setdefault(words[0].lower(), " ".join(words[1:]))
out = {}
read(args[args.index("-f") + 1], out)
if "-t" in args:
    sys.exit("fake sshd: bad configuration" if os.environ.get("FAKE_SSHD_FAIL_T") else 0)
for key, value in dict(defaults, **out).items():
    print(key, value)
'''


class AccessInstallCase(unittest.TestCase):
    """deploy/ssh/install-access (deploy/install agent --access / --remove-access) in a fake root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.dir = Path(self.tmp.name)
        self.dir.chmod(0o755)  # sshd reads the access files as the user: every directory above must let it through
        etc_ssh = self.dir / "etc" / "ssh"
        (etc_ssh / "sshd_config.d").mkdir(parents=True)
        self.sshd_config = etc_ssh / "sshd_config"
        self.sshd_config.write_text(f"Include {etc_ssh}/sshd_config.d/*\nPubkeyAuthentication yes\n"
                                    "AuthorizedKeysFile .ssh/authorized_keys\n")
        self.fragment = etc_ssh / "sshd_config.d" / "00-ci-fleet-access.conf"
        (self.dir / "etc" / "ci-fleet").mkdir()
        (self.dir / "etc" / "ci-fleet").chmod(0o750)  # the token directory (umask aside): access never opens it up
        self.access = etc_ssh / "ci-fleet"  # the default layout, /etc/ssh/ci-fleet
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        sshd = bin_dir / "sshd"
        sshd.write_text(FAKE_SSHD)
        sshd.chmod(0o755)
        self.reloads = self.dir / "reloads.log"
        self.keys = self.dir / "keys"
        self.keys.mkdir()
        for name in ("ca", "shared", "break-glass", "other"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(self.keys / name)],
                           check=True, capture_output=True)
        self.pub = {name: (self.keys / f"{name}.pub").read_text() for name in ("ca", "shared", "break-glass", "other")}
        ssh_dir = self.dir / "homes" / "alice" / ".ssh"
        ssh_dir.mkdir(parents=True, mode=0o700)
        self.authorized = ssh_dir / "authorized_keys"
        self.original = ("# alice's keys\n" + self.pub["other"] + 'from="10.0.0.0/8" ' + self.pub["shared"]
                         + "\n" + "garbage line\n").encode()
        self.authorized.write_bytes(self.original)
        self.authorized.chmod(0o640)
        self.env = dict(os.environ, CI_FLEET_ACCESS_DIR=str(self.access), CI_FLEET_SSHD=str(sshd),
                        CI_FLEET_SSHD_CONFIG_D=str(etc_ssh / "sshd_config.d"),
                        CI_FLEET_SSH_RELOAD=f"echo reload >> {self.reloads}",
                        CI_FLEET_ACCESS_HOMES=str(self.dir / "homes"))

    def tearDown(self):
        self.tmp.cleanup()

    def run_access(self, action, *, shared="shared.pub", break_glass="break-glass.pub", env=None, users="alice"):
        argv = [sys.executable, str(ROOT / "deploy/ssh/install-access"), action]
        if action != "remove":
            argv += ["--users", users, "--ca", str(self.keys / "ca.pub"), "--shared-key", str(self.keys / shared),
                     "--break-glass", str(self.keys / break_glass)]
        return subprocess.run(argv, capture_output=True, text=True, env=dict(self.env, **(env or {})), timeout=60)

    def reload_count(self):
        return self.reloads.read_text().count("reload") if self.reloads.exists() else 0

    def snapshot(self):
        out = {}
        for path in sorted(self.dir.rglob("*")):
            if path.is_file() and path.parent.name not in ("bin", "keys") and path != self.reloads:
                info = path.stat()
                out[str(path.relative_to(self.dir))] = (path.read_bytes(), stat.S_IMODE(info.st_mode), info.st_mtime_ns)
        return out

    def test_access_install_moves_the_shared_key_and_a_second_run_changes_nothing(self):
        result = self.run_access("apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fragment.read_text(), (
            "# ci-fleet brokered access (docs/OPERATIONS.md). deploy/install agent --access put this here; "
            "--remove-access takes it out.\n"
            f"TrustedUserCAKeys {self.access}/ca.pub\n"
            f"AuthorizedPrincipalsFile {self.access}/users/%u/principals\n"
            f"AuthorizedKeysFile .ssh/authorized_keys {self.access}/users/%u/shared_keys\n"))
        self.assertEqual(json.loads((self.access / "access.json").read_text()), {"schema": 1, "users": ["alice"]})
        self.assertEqual((self.access / "ca.pub").read_text(), self.pub["ca"])
        self.assertEqual((self.access / "break-glass.pub").read_text(), self.pub["break-glass"])
        shared_line = " ".join(self.pub["shared"].split()[:2])
        self.assertEqual((self.access / "users/alice/shared_keys").read_text(),
                         shared_line + " ci-fleet-shared-deploy-key\n", "off mode, in the agent's own format")
        self.assertTrue((self.access / "users/alice/principals").read_text().startswith("#"))
        self.assertEqual(stat.S_IMODE((self.access / "users/alice").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((self.access / "ca.pub").stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE((self.dir / "etc" / "ci-fleet").stat().st_mode), 0o750,
                         "the token directory is not opened up: the access files live under /etc/ssh")
        # The shared line went to the saved file; every other byte stayed; break-glass was added.
        self.assertEqual(self.authorized.read_bytes(), ("# alice's keys\n" + self.pub["other"] + "\ngarbage line\n"
                                                        + self.pub["break-glass"]).encode())
        self.assertEqual(stat.S_IMODE(self.authorized.stat().st_mode), 0o640, "the user's mode is kept")
        saved = self.access / "moved-from-alice.authorized_keys"
        self.assertEqual(saved.read_text(), 'from="10.0.0.0/8" ' + self.pub["shared"])
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(self.reload_count(), 1)
        before = self.snapshot()
        again = self.run_access("apply")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("nothing changed", again.stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.reload_count(), 1, "an unchanged fragment needs no reload")

    def test_a_failing_sshd_t_puts_the_previous_fragment_back_and_leaves_authorized_keys(self):
        self.authorized.write_bytes(self.original + self.pub["break-glass"].encode())
        before = self.authorized.read_bytes()
        self.fragment.write_text("# an older fragment\n")
        result = self.run_access("apply", env={"FAKE_SSHD_FAIL_T": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("sshd -t refused", result.stderr)
        self.assertEqual(self.fragment.read_text(), "# an older fragment\n")
        self.assertEqual(self.authorized.read_bytes(), before)
        self.assertFalse(self.access.exists(), "an access directory made by this run is removed")
        self.assertEqual(self.reload_count(), 0)
        self.assertEqual(sorted(p.name for p in self.fragment.parent.iterdir()), [self.fragment.name])

    def test_a_fragment_sshd_does_not_apply_is_rolled_back(self):
        result = self.run_access("apply", env={"FAKE_SSHD_IGNORE_FRAGMENT": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not show the access fragment in effect", result.stderr)
        self.assertFalse(self.fragment.exists())
        self.assertFalse(self.access.exists())
        self.assertIn(b'from="10.0.0.0/8" ' + self.pub["shared"].encode(), self.authorized.read_bytes(),
                      "the shared key stays where sshd reads it")
        self.assertEqual(self.reload_count(), 0, "verified before any reload")

    def test_remove_access_puts_the_shared_key_back_and_keeps_break_glass(self):
        self.assertEqual(self.run_access("apply").returncode, 0)
        result = self.run_access("remove")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("break-glass key stays", result.stdout)
        self.assertEqual(self.authorized.read_bytes(), ("# alice's keys\n" + self.pub["other"] + "\ngarbage line\n"
                                                        + self.pub["break-glass"] + 'from="10.0.0.0/8" '
                                                        + self.pub["shared"]).encode())
        self.assertFalse(self.fragment.exists())
        self.assertFalse(self.access.exists())
        self.assertEqual(self.reload_count(), 2)
        again = self.run_access("remove")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("nothing to remove", again.stdout)
        self.assertEqual(self.reload_count(), 2)

    def assert_refused_unchanged(self, result, message):
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(message, result.stderr)
        self.assertEqual(self.authorized.read_bytes(), self.original)
        self.assertFalse(self.fragment.exists())
        self.assertFalse(self.access.exists())
        self.assertEqual(self.reload_count(), 0)

    def test_a_break_glass_key_that_is_the_shared_key_is_refused(self):
        self.assert_refused_unchanged(self.run_access("apply", break_glass="shared.pub"),
                                      "the break-glass key is the shared deploy key")

    def test_a_private_key_is_refused(self):
        self.assert_refused_unchanged(self.run_access("apply", shared="shared"), "holds a private key")
        self.assert_refused_unchanged(self.run_access("check", break_glass="other"), "holds a private key")

    def test_sshd_that_already_trusts_a_ca_or_lacks_the_include_is_refused(self):
        self.sshd_config.write_text(self.sshd_config.read_text() + "TrustedUserCAKeys /etc/ssh/other_ca.pub\n")
        self.assert_refused_unchanged(self.run_access("apply"), "already trusts the user CA file /etc/ssh/other_ca.pub")
        self.sshd_config.write_text("PubkeyAuthentication yes\n")
        self.assert_refused_unchanged(self.run_access("apply"), "does not Include")

    def test_install_access_option_rules(self):
        install = str(ROOT / "deploy/install")
        for args in (["agent", "--access"], ["agent", "--access-users", "alice"], ["collector", "--access"],
                     ["agent", "--remove-access", "--guests"], ["agent", "--ssh-ca"], ["collector", "--remove-access"]):
            result = subprocess.run([install] + args, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, (args, result.stderr))
            self.assertIn("usage", result.stderr)
        if os.geteuid() != 0:
            for args in (["agent", "--remove-access"],
                         ["agent", "--access", "--access-users", "alice", "--access-ca", "ca.pub",
                          "--access-shared-key", "s.pub", "--access-break-glass", "b.pub"]):
                result = subprocess.run([install] + args, capture_output=True, text=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("need root", result.stderr)

    def test_fleet_install_carries_only_public_access_files(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("fleet_install", str(ROOT / "deploy/fleet-install"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("fleet_install", loader))
        loader.exec_module(module)
        files = ["--access-ca", str(self.keys / "ca.pub"), "--access-shared-key", str(self.keys / "shared.pub"),
                 "--access-break-glass", str(self.keys / "break-glass.pub")]
        args = module.build_parser().parse_args(["--collector", "u@x", "--access-users", "alice", *files, "h"])
        pre, steps, flags = module.access_steps(args)
        self.assertEqual(len(pre.splitlines()), 3)
        self.assertIn("--access --access-users alice --access-ca", flags)
        self.assertNotIn(b"PRIVATE", b"".join(__import__("base64").b64decode(line) for line in pre.splitlines()))
        private = module.build_parser().parse_args(["--collector", "u@x", "--access-users", "alice", *files[:3],
                                                    str(self.keys / "shared"), "h"])
        with self.assertRaises(SystemExit):
            module.access_steps(private)
        self.assertEqual(module.access_steps(module.build_parser().parse_args(
            ["--collector", "u@x", "--remove-access", "h"])), (b"", "", " --remove-access"))


if __name__ == "__main__":
    unittest.main()
