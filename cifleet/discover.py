"""Find this host's runners, so an agent config needs only the collector URL.

What the agent can see for itself, by host type:
  * Incus runner host — the runner watchdog's `/etc/plurx-ci/runner-vms.json`
    names its project and each VM and unit (`kind: incus`); an empty list
    there means the host's runners are retired. Without that file, the VMs of
    the `github-runners` project that Incus places on this host, reported
    without controls (the watchdog that carries them does not list them).
  * Host-mode runner host or Incus runner guest — every `forgejo-runner*.service`
    unit that is not masked (`kind: systemd`), instances of a template
    (`forgejo-runner@<name>.service`) included, the template itself never;
    name and uuid come from the `.runner` file in the unit's WorkingDirectory,
    else the name from the unit and an instance's uuid from its runner config.
  * macOS — the plurx Apple standby controller (`kind: standby`; its config is
    `/usr/local/etc/plurx-apple-standby.json` or the `--config` of a
    `tv.plurx.apple-standby` LaunchDaemon or user LaunchAgent), every
    `org.forgejo.actions.runner.*` LaunchDaemon (`kind: launchd`), and every
    Lima VM a user LaunchAgent autostarts (`kind: lima`). The runners'
    `config.yaml` holds the registration uuid but no name, so the collector
    names them by uuid; the reported name (the label's last part) is a fallback.
    A Lima runner's name lives inside the VM, so it is reported as
    `lima-<vm>` unless `extra_runners` names it.
A guest is a VM (`systemd-detect-virt --vm`) that runs no Incus of its own.
`host` is the `<host>` every `gha-<host>-…` runner here shares, else the
short hostname, so the console's host matches the runners' names.

A probe that fails (as opposed to finding nothing) marks the result
`incomplete`; the agent then keeps the runners it found last time.
Lima runners, and anything discovery gets wrong, go in `extra_runners` (added)
or `runners` (replaces discovery) in the agent config. Python 3.9 compatible.
"""

from __future__ import annotations

import json
from pathlib import Path
import pwd
import plistlib
import re
import shutil
import socket
import subprocess

RUNNER_VMS = Path("/etc/plurx-ci/runner-vms.json")
STANDBY = Path("/usr/local/etc/plurx-apple-standby.json")
LAUNCH_DAEMONS = Path("/Library/LaunchDaemons")
LAUNCHD_PREFIX = "org.forgejo.actions.runner."
STANDBY_LABEL = "tv.plurx.apple-standby"
LIMA_PREFIX = "io.lima-vm.autostart."
USERS = Path("/Users")
UNIT_PREFIX = "forgejo-runner"
PAUSED = "/var/lib/ci-fleet/paused"  # the agent's pause markers (its `paused_dir`)
DEFAULT_PROJECT = "github-runners"
RUNNER_NAME = re.compile(r"^gha-([a-z0-9]+)-")


class ProbeFailed(Exception):
    pass


def short_hostname() -> str:
    return socket.gethostname().split(".")[0]


def ask(execute, *args, empty_ok: bool = False) -> str:
    """A probe's output. A missing tool is "" (nothing to find); a failing one raises
    ProbeFailed unless `empty_ok` and it printed nothing (systemctl's "no match")."""
    try:
        out = execute(*args, check=False)
    except FileNotFoundError:
        return ""
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        raise ProbeFailed(f"{args[0]}: {error}") from error
    if out.startswith("exit "):
        if empty_ok and not out.partition(":")[2].strip():
            return ""
        raise ProbeFailed(f"{' '.join(args[:3])}: {out[:200]}")
    return out


def dot_runner(directory: Path) -> dict:
    """name and uuid from a runner's `.runner` registration file."""
    try:
        data = json.loads((directory / ".runner").read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: data[key] for key in ("name", "uuid") if isinstance(data.get(key), str) and data[key]}


def registration_labels(directory: Path) -> list:
    """The `name:scheme` labels in a runner's `.runner` registration file; empty when unreadable."""
    try:
        data = json.loads((directory / ".runner").read_text())
    except (OSError, ValueError):
        return []
    labels = data.get("labels") if isinstance(data, dict) else None
    return [label for label in labels if isinstance(label, str)][:64] if isinstance(labels, list) else []


def config_yaml_capacity(path: Path) -> int | None:
    """Read the integer runner.capacity from Forgejo's generated YAML."""
    try:
        lines = path.read_text().splitlines()
    except (OSError, UnicodeError):
        return None
    inside = False
    indent = None
    for line in lines:
        content = line.split("#", 1)[0].rstrip()
        if not content:
            continue
        depth = len(content) - len(content.lstrip())
        if depth == 0:
            inside = content == "runner:"
            indent = None
        elif inside:
            if indent is None:
                indent = depth
            if depth == indent:
                match = re.fullmatch(r"capacity:\s*([1-9]\d*)", content.strip())
                if match:
                    return int(match[1])
    return None


def config_yaml_uuid(path: Path) -> str | None:
    """The `uuid:` of the first entry under `server.connections`, without a YAML parser."""
    try:
        lines = path.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    indent = None
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        depth = len(line) - len(line.lstrip())
        if indent is None:
            if re.match(r"^\s*connections:\s*$", line):
                indent = depth
            continue
        if depth <= indent:
            return None  # left the connections block
        match = re.match(r"^\s*uuid:\s*['\"]?([0-9a-fA-F-]{8,})", line)
        if match:
            return match.group(1)
    return None


def flag_value(args, flag: str) -> str | None:
    for index, arg in enumerate(args[:-1]):
        if arg == flag:
            return str(args[index + 1])
    return None


INSTANCE = re.compile(re.escape(UNIT_PREFIX) + r"[^@\s/]*@[^\s/]+\.service")


def paused_instances(paused: Path | None) -> dict:
    """{unit: runner name} of the template instances the pause markers name."""
    found = {}
    for marker in sorted(paused.iterdir()) if paused and paused.is_dir() else []:
        if marker.name.startswith("."):
            continue  # a marker still being written, or left half-way by a crash
        try:
            detail = json.loads(marker.read_text())
        except (OSError, ValueError):
            continue
        unit = detail.get("unit") if isinstance(detail, dict) else None
        if isinstance(unit, str) and INSTANCE.fullmatch(unit):
            found.setdefault(unit, marker.name)
    return found


def template_instances(execute, held: dict) -> list:
    """The instances of the runner templates here. `list-unit-files` names only the template, so they are the
    ones systemd has loaded: running, failed, or wanted by a target. One that nothing wants is unloaded when it
    stops, so the pause marker of a runner the agent stopped names its unit: it stays listed, to be resumed."""
    found = []
    out = ask(execute, "systemctl", "list-units", "--all", "--type=service", "--no-legend", "--plain",
              UNIT_PREFIX + "*@*.service")  # exits 0 when nothing matches, so silence with an error is a failure
    for line in out.splitlines():
        fields = line.split()
        if fields and not fields[0].startswith(UNIT_PREFIX):
            fields = fields[1:]  # an older systemctl marks a failed unit even with --plain
        if len(fields) > 1 and INSTANCE.fullmatch(fields[0]) and fields[1] == "loaded":
            found.append(fields[0])
    return found + [unit for unit in held if unit not in found]


def instance_uuid(execute, unit: str, workdir: str) -> str | None:
    """The registration uuid in the config file a template instance is started with. Not its RUNNER_NAME: that is a
    variable for jobs, which the configs of one template may well share."""
    from .runner_config import exec_config_path  # which imports this module
    path = exec_config_path(ask(execute, "systemctl", "show", "-p", "ExecStart", "--value", unit), workdir)
    try:
        return config_registration(Path(path).read_text()).get("uuid") if path and Path(path).is_absolute() else None
    except (OSError, ValueError):
        return None


def unit_name(unit: str) -> str:
    """What a runner is called when no registration names it."""
    stem = unit[:-len(".service")].replace("@", "-", 1)
    return stem.replace(UNIT_PREFIX + "-", "", 1) if stem != UNIT_PREFIX else short_hostname()


def name_instances_apart(runners: list, held: dict) -> None:
    """Controls and pause markers go by name, so an instance that shares its name with another runner is called
    after its unit: without the `@` when that is enough, else with it. A paused one keeps the name of its marker,
    whatever comes or goes beside it, unless a unit that is no instance has that name."""
    plain = {runner["name"] for runner in runners if "@" not in runner["unit"]}
    held = {unit: name for unit, name in held.items() if name not in plain}
    for runner in runners:
        runner["name"] = held.get(runner["unit"], runner["name"])
    for rename in (unit_name, lambda unit: unit[:-len(".service")]):
        names = [runner["name"] for runner in runners]
        for runner in runners:
            if "@" in runner["unit"] and runner["unit"] not in held and names.count(runner["name"]) > 1:
                runner["name"] = rename(runner["unit"])


def systemd_runners(execute, skip_units=(), paused: Path | None = None) -> list:
    out = ask(execute, "systemctl", "list-unit-files", "--type=service", "--no-legend", "--plain",
              UNIT_PREFIX + "*.service", empty_ok=True)
    units = []
    for line in out.splitlines():
        fields = line.split()
        unit = fields[0] if fields else ""
        state = fields[1] if len(fields) > 1 else ""
        # A file with `@` is a template, which runs nothing itself; its instances are listed below.
        if unit.startswith(UNIT_PREFIX) and unit.endswith(".service") and "@" not in unit and state != "masked":
            units.append(unit)
    runners = []
    held = paused_instances(paused)
    for unit in units + template_instances(execute, held):
        if unit in skip_units:
            continue
        try:
            workdir = ask(execute, "systemctl", "show", "-p", "WorkingDirectory", "--value", unit).strip()
        except ProbeFailed:
            if "@" in unit:
                raise  # else it would answer to another name, away from its pause marker, until the next look
            workdir = ""
        registration = dot_runner(Path(workdir)) if workdir else {}
        if "@" in unit and not registration.get("uuid"):
            registration["uuid"] = instance_uuid(execute, unit, workdir)
        runner = {"name": registration.get("name") or unit_name(unit), "kind": "systemd", "unit": unit}
        if registration.get("uuid"):
            runner["uuid"] = registration["uuid"]
        if workdir and workdir != "/":
            runner["work"] = workdir
        runners.append(runner)
    name_instances_apart(runners, held)
    return runners


def incus_runners(path: Path = RUNNER_VMS) -> tuple:
    """(project, runners, retired units) from the watchdog's VM list."""
    try:
        spec = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise ProbeFailed(f"{path}: {error}") from error
    if not isinstance(spec, dict):
        raise ProbeFailed(f"{path}: not an object")
    runners, retired = [], set()
    for vm in spec.get("runners") or []:
        if not isinstance(vm, dict) or not isinstance(vm.get("vm"), str):
            continue
        runners.append({"name": vm["vm"], "kind": "incus", "vm": vm["vm"],
                        "unit": vm.get("unit") or f"forgejo-runner-{vm['vm']}.service"})
        retired.update(unit for unit in vm.get("retire_units") or [] if isinstance(unit, str))
    return str(spec.get("project") or DEFAULT_PROJECT), runners, retired


REGISTRATION_SCRIPT = r"""
d=$(systemctl show -p WorkingDirectory --value -- "$1")
[ -n "$d" ] || exit 3
if [ -f "$d/.runner" ]; then cat -- "$d/.runner"; exit; fi
c=$(systemctl show -p ExecStart --value -- "$1" | awk '{for (i = 1; i <= NF; i++) {
    if ($i == "-c" || $i == "--config") { print $(i + 1); exit }
    if ($i ~ /^--config=/) { sub(/^--config=/, "", $i); print $i; exit } }}')
case "$c" in /*) ;; ?*) c="$d/$c" ;; *) exit 3 ;; esac
head -c 262144 -- "$c"
"""


def guest_registration(execute, project: str, vm: str, unit: str) -> dict:
    """name and uuid of the forge registration the runner unit inside an Incus VM serves; {} when unreadable.

    The VM list names a runner after its VM, but the unit inside can serve another registration (on host1 the
    listed unit is an alias of the unit that runs gha-worker1-plurx-heavy-01). The uuid ties the host's report to
    the registration the forge shows, as `.runner` does for a host-mode runner.
    """
    # `.runner` when the unit has one; otherwise its config, whose `server.connections` names the registration
    # (a runner started with `runner.file` pointing elsewhere keeps no `.runner`).
    script = REGISTRATION_SCRIPT
    try:
        out = execute("incus", "exec", "--project", project, vm, "--", "sh", "-c", script,
                      "ci-fleet-registration", unit, check=False, timeout=5)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return {}
    if out.startswith("exit "):
        return {}
    try:
        data = json.loads(out)
    except ValueError:
        data = config_registration(out)
    if not isinstance(data, dict) or not isinstance(data.get("uuid"), str) or not UUID_FORM.match(data["uuid"]):
        return {}  # the guest is not trusted to name anything but a well-formed registration uuid
    name = data.get("name")
    return {"uuid": data["uuid"].lower(),
            **({"name": name} if isinstance(name, str) and RUNNER_NAME_FORM.match(name) else {})}


UUID_FORM = re.compile(r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
RUNNER_NAME_FORM = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
UUID = re.compile(r"^\s+uuid:\s*['\"]?([0-9a-fA-F-]{36})['\"]?\s*(?:#.*)?$", re.M)
CONFIG_RUNNER_NAME = re.compile(r"^\s+RUNNER_NAME:\s*['\"]?([A-Za-z0-9][A-Za-z0-9_.-]*)['\"]?\s*(?:#.*)?$", re.M)


def config_registration(text: str) -> dict:
    """The registration a runner config names: the one connection uuid under `server:`, and RUNNER_NAME.
    {} unless exactly one uuid is named, never a guess."""
    server = text.partition("\nserver:")[2]
    uuids = set(UUID.findall(re.split(r"\n(?=\S)", server, maxsplit=1)[0]))
    if len(uuids) != 1:
        return {}
    found = {"uuid": uuids.pop()}
    names = set(CONFIG_RUNNER_NAME.findall(text))
    if len(names) == 1:
        found["name"] = names.pop()
    return found


def cluster_runners(execute, project: str, here: str) -> list:
    """The project's VMs placed on this cluster member (or all, outside a cluster)."""
    runners = []
    for line in ask(execute, "incus", "list", "--project", project, "--format", "csv", "--columns", "ntL").splitlines():
        parts = line.split(",")
        if len(parts) < 2 or parts[1] != "VIRTUAL-MACHINE":
            continue
        location = parts[2] if len(parts) > 2 else ""
        if location in ("", "none", here):
            runners.append({"name": parts[0], "kind": "incus", "vm": parts[0],
                            "unit": f"forgejo-runner-{parts[0]}.service", "watchdog": False})
    return runners


def _plist_runner(plist: Path, standby_config: str | None) -> dict | None:
    try:
        info = plistlib.loads(plist.read_bytes())
    except Exception:  # plistlib raises ExpatError, ValueError, InvalidFileException… on a bad file
        return None
    if not isinstance(info, dict):
        return None
    label = str(info.get("Label") or plist.stem)
    args = info.get("ProgramArguments") or []
    args = [str(arg) for arg in args] if isinstance(args, list) else []
    config = flag_value(args, "--config") or flag_value(args, "-c")
    if config and config == standby_config:
        return None  # the standby controller's own runner, listed already
    flag = "--config" if flag_value(args, "--config") else "-c"  # as its process shows it, which `match` is for
    workdir = info.get("WorkingDirectory")
    registration = dot_runner(Path(workdir)) if isinstance(workdir, str) else {}
    runner = {"name": registration.get("name") or label.rsplit(".", 1)[-1], "kind": "launchd", "domain": "system",
              "label": label, "plist": str(plist),
              "match": f"daemon {flag} {config}" if config else "forgejo-runner daemon"}
    if isinstance(workdir, str) and workdir:
        runner["work"] = workdir
    if config:
        path = Path(workdir or ".") / config
        runner["config"] = str(path)
        capacity = config_yaml_capacity(path)
        if capacity:
            runner["capacity"] = capacity
    uuid = registration.get("uuid") or (config_yaml_uuid(Path(config)) if config else None)
    if uuid:
        runner["uuid"] = uuid
    return runner


def _plist(path: Path) -> dict:
    try:
        info = plistlib.loads(path.read_bytes())
    except Exception:  # plistlib raises ExpatError, ValueError, InvalidFileException… on a bad file
        return {}
    return info if isinstance(info, dict) else {}


def _plist_args(info: dict) -> list:
    args = info.get("ProgramArguments") or []
    return [str(arg) for arg in args] if isinstance(args, list) else []


def standby_configs(standby: Path, daemons: Path, users: Path) -> list:
    """Where a standby controller's JSON config may be: the system path, then
    the `--config` of each standby LaunchDaemon or user LaunchAgent."""
    found = [standby]
    plists = [daemons / f"{STANDBY_LABEL}.plist"]
    plists += sorted(users.glob(f"*/Library/LaunchAgents/{STANDBY_LABEL}.plist")) if users.is_dir() else []
    for plist in plists:
        config = flag_value(_plist_args(_plist(plist)), "--config") if plist.exists() else None
        if config and Path(config) not in found:
            found.append(Path(config))
    return found


def standby_controller(config: Path, daemons: Path, users: Path) -> dict:
    """Retain the actual launchd owner, never a probe command from a report."""
    plists = [daemons / f"{STANDBY_LABEL}.plist"]
    plists += sorted(users.glob(f"*/Library/LaunchAgents/{STANDBY_LABEL}.plist")) if users.is_dir() else []
    for plist in plists:
        info = _plist(plist)
        if info.get("Label") != STANDBY_LABEL or flag_value(_plist_args(info), "--config") != str(config):
            continue
        return {"standby_config": str(config), "controller_plist": str(plist)}
    return {}


def lima_runners(users: Path) -> list:
    """Lima VMs each user's LaunchAgents autostart."""
    runners = []
    for plist in sorted(users.glob(f"*/Library/LaunchAgents/{LIMA_PREFIX}*.plist")) if users.is_dir() else []:
        vm = plist.name[len(LIMA_PREFIX):-len(".plist")]
        args = _plist_args(_plist(plist))
        limactl = args[0] if args and args[0].endswith("limactl") else None
        try:  # the account that owns the LaunchAgent, not the folder name under /Users
            user = pwd.getpwuid(plist.stat().st_uid).pw_name
        except (OSError, KeyError):
            user = plist.parents[2].name
        runner = {"name": f"lima-{vm}", "kind": "lima", "vm": vm, "user": user}
        if limactl:
            runner["limactl"] = limactl
        runners.append(runner)
    return runners


def mac_runners(standby: Path = STANDBY, daemons: Path = LAUNCH_DAEMONS, users: Path = USERS,
                machine: str | None = None) -> list:
    runners = []
    spec = None
    for candidate in standby_configs(standby, daemons, users):
        try:
            spec = json.loads(candidate.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(spec, dict) and (isinstance(spec.get("pause_marker"), str)
                                       or isinstance(spec.get("runner_command"), list)):
            break
        spec = None
    standby_config = None
    if spec:
        command = spec.get("runner_command") if isinstance(spec.get("runner_command"), list) else []
        standby_config = flag_value([str(arg) for arg in command], "--config")
        directory = spec.get("runner_directory")
        registration = dot_runner(Path(directory)) if isinstance(directory, str) else {}
        runner = {"name": registration.get("name") or (machine or short_hostname()) + "-standby", "kind": "standby",
                  "match": "daemon --config " + standby_config if standby_config else "forgejo-runner daemon"}
        runner.update(standby_controller(candidate, daemons, users))
        if isinstance(spec.get("pause_marker"), str):
            runner["pause_marker"] = spec["pause_marker"]
        uuid = registration.get("uuid") or (config_yaml_uuid(Path(standby_config)) if standby_config else None)
        if uuid:
            runner["uuid"] = uuid
        runners.append(runner)
    for plist in sorted(daemons.glob(LAUNCHD_PREFIX + "*.plist")) if daemons.is_dir() else []:
        runner = _plist_runner(plist, standby_config)
        if runner:
            runners.append(runner)
    return runners + lima_runners(users)


def mac_name(execute) -> str:
    """The Mac's LocalHostName (`Build-Laptop`), lowercased: unlike its DHCP
    hostname (`workstation.example.org`) it is unique and survives a network change.
    A failing scutil raises ProbeFailed: the id must not change for one cycle."""
    name = ask(execute, "scutil", "--get", "LocalHostName").strip()
    if not name:
        raise ProbeFailed("scutil printed no LocalHostName")
    return name.lower()


def host_of(runners, hostname: str) -> str:
    names = {match.group(1) for match in (RUNNER_NAME.match(r["name"]) for r in runners) if match}
    return names.pop() if len(names) == 1 else hostname


def discover(execute, is_mac: bool, *, runner_vms: Path = RUNNER_VMS, standby: Path = STANDBY,
             daemons: Path = LAUNCH_DAEMONS, users: Path = USERS, paused: Path | None = None) -> dict:
    """What this host is and which runners it carries."""
    failures = []
    if is_mac:
        try:
            hostname = mac_name(execute)
        except ProbeFailed as error:
            failures.append(f"agent id: {error}")
            hostname = short_hostname()
    else:
        hostname = short_hostname()
    found = {"agent": hostname, "role": "host", "runners": []}
    if is_mac:
        try:
            found["runners"] = mac_runners(standby, daemons, users, hostname)
        except Exception as error:  # never let a bad file stop the agent
            failures.append(f"macOS runners: {error}")
    else:
        try:
            virt = ask(execute, "systemd-detect-virt", "--vm", empty_ok=True).strip()
        except ProbeFailed:
            virt = ""  # bare metal: it prints "none" and exits 1
        has_incus = bool(shutil.which("incus")) or runner_vms.exists()
        if virt and virt != "none" and not has_incus:
            found["role"] = "guest"
        vms, retired = [], set()
        if found["role"] == "host":
            try:
                if runner_vms.exists():
                    project, vms, retired = incus_runners(runner_vms)
                else:
                    project = DEFAULT_PROJECT
                    vms = cluster_runners(execute, project, hostname)
                if vms:
                    found["incus_project"] = project
                for vm in vms:
                    if vm.get("watchdog") is False:
                        continue  # a VM found by cluster placement only: its reservation keeps its own identity
                    # `name` stays the VM's: the watchdog marker, the guarded bindings and `--vm` key on it.
                    registration = guest_registration(execute, project, vm["vm"], vm["unit"])
                    if registration.get("uuid"):
                        vm["uuid"] = registration["uuid"]
                        vm["registration"] = registration.get("name") or ""
            except Exception as error:
                failures.append(f"incus runners: {error}")
        try:
            units = systemd_runners(execute, retired | {vm["unit"] for vm in vms}, paused)
        except Exception as error:
            failures.append(f"systemd runners: {error}")
            units = []
        found["runners"] = vms + units
    found["host"] = host_of(found["runners"], hostname)
    if failures:
        found["incomplete"] = failures
    return found


def runner_key(runner: dict) -> tuple:
    """What a runner is, apart from its name."""
    return (runner.get("kind"), runner.get("vm") or runner.get("unit") or runner.get("label")
            or runner.get("pause_marker"))


def resolve(config: dict, execute, is_mac: bool, previous: dict | None = None, **paths) -> dict:
    """The agent config with discovered values filled in; the config file wins.

    When discovery is `incomplete` and an earlier result exists, the earlier
    runners stand: a failed probe must not make every runner vanish.
    """
    if config.get("discover") is False:
        return dict(config)
    if not is_mac:
        paths.setdefault("paused", Path(config.get("paused_dir", PAUSED)))
    found = discover(execute, is_mac, **paths)
    if found.get("incomplete") and previous and "runners" in previous:
        found["runners"] = previous.get("discovered_runners", previous["runners"])
        for key in ("agent", "host"):
            if previous.get(key):
                found[key] = previous[key]
        if previous.get("incus_project"):
            found["incus_project"] = previous["incus_project"]
    if previous:
        # A stopped VM cannot be asked whose registration it serves: keep the last answer, so the report
        # never falls back to the VM's name and lands on another registration.
        known = {runner_key(runner): runner for runner in previous.get("discovered_runners") or []}
        for runner in found["runners"]:
            before = known.get(runner_key(runner))
            if runner.get("kind") == "incus" and not runner.get("uuid") and before and before.get("uuid"):
                runner["uuid"] = before["uuid"]
                runner["registration"] = before.get("registration", "")
    resolved = dict(found)
    resolved.update({key: value for key, value in config.items() if key != "extra_runners"})
    if "runners" not in config:
        extra = [r for r in config.get("extra_runners") or [] if isinstance(r, dict) and r.get("name")]
        # An extra runner replaces the discovered one it names or describes (a
        # Lima VM discovery can only call `lima-<vm>`, named properly here).
        named = {runner["name"] for runner in extra} | {runner_key(runner) for runner in extra}
        resolved["discovered_runners"] = found["runners"]
        resolved["runners"] = [r for r in found["runners"]
                               if r["name"] not in named and runner_key(r) not in named] + extra
    if "host" not in config and "agent" in config:
        resolved["host"] = config["agent"]
    if not resolved.get("token") and not resolved.get("token_file"):
        resolved["token_file"] = "/usr/local/etc/ci-fleet/agent.token" if is_mac else "/etc/ci-fleet/agent.token"
    return resolved
