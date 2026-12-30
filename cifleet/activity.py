"""Activity on a host that no CI job and no fleet service owns (the agent's half).

The host agent reports, beside its resource metrics, the logins on the host and
the process groups using significant CPU or memory outside the runners, their
job containers, Firecracker jobs and ci-fleet's own services. The collector
holds them against the claims ledger and the job placements
(cifleet/activity_match.py); this module only observes.

A process group is the platform's own unit of ownership:
  * Linux: a cgroup. Every systemd service, login session (session-N.scope),
    user manager (user@UID.service) and container scope is one group, and its
    CPU and memory are the kernel's counters for that cgroup. Runner units, the
    non-shared slices that hold them (a runner's Slice= and its jobs'
    --cgroup-parent), CI task containers, ci-vm-* Firecracker units, ci-fleet*
    units and incus.service (the Incus runner VMs' qemu) are CI or fleet.
    Logins come from systemd-logind's session records.
  * macOS: a process tree under launchd, by ancestry from `ps`. The runners'
    trees, Lima runner VMs and anything running from the ci-fleet install are
    CI or fleet; an sshd session's processes are that session.

Command lines are redacted (secret-named options and assignments, URL
credentials, and any argument the receipt secret pattern matches) and
truncated. The report is bounded: at most `max_items` entries, the rest counted.

Python 3.9, standard library only: macOS hosts have only the system python3.
"""

from __future__ import annotations

import os
from pathlib import Path
import pwd
import re
import shlex
import stat
import time

from .action_protocol import SECRET

SCHEMA = 1
DEFAULTS = {"cpu_cores": 0.5, "memory_bytes": 1 << 30, "every": 15, "max_items": 24, "services": [],
            "accounts": []}
# Unix accounts whose forwarding-only logins are the fleet's own services: the guarded owners report to the
# collector through ci-fleet-owner-tunnel.service (docs/INSTALL.md, "Guarded-owner hosts"). A host adds its own in
# activity.accounts. Only a login that runs nothing but sshd, has no terminal and is not heavy is skipped.
FLEET_ACCOUNTS = ("ci-fleet-owner-tunnel",)
# The container runtime's daemons. Their memory is caches and container shims, not anyone's work, so they count
# only when busy on CPU: a build through them (BuildKit in dockerd, buildkitd or nerdctl on containerd) still
# shows, and the collector attributes it to a running host-mode Docker job when there is one.
RUNTIME_UNITS = frozenset({"docker.service", "containerd.service"})
ACCOUNT = re.compile(r"[a-z_][a-z0-9_.-]{0,31}")
# The ci-fleet install this agent runs from: a login or process running only from it is the fleet's own
# (the remote Firecracker owner, cifleet/firecracker_remote.py, logs in over SSH to run it).
FLEET_ROOT = str(Path(__file__).resolve().parents[1]) + "/"
COMMAND_CHARS = 160
NAME_CHARS = 96
MAX_PIDS = 64  # processes read per group to find its start time, user and command
WALK_DEPTH = 6

SECRET_NAME = re.compile(r"(?i)(token|pass|secret|api[-_]?key|(?<![a-z])key(?![a-z])|auth|credential|cookie)")
# Options whose next argument is (or may be) a secret; over-redaction is the safe direction.
VALUE_OPTIONS = frozenset({"-p", "-P", "-u", "-a", "-k", "-K", "--user", "--key"})
GLUED = re.compile(r"-[pPa].+")  # mysql -pPASS, sshpass -pPASS, redis-cli -aPASS
URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")
SECRET_VALUE = re.compile(r"(?i)\b(pass|env|file|fd):\S+")  # openssl -passin pass:..., -pass env:...
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
FIRECRACKER_UNIT = re.compile(r"ci-vm-[0-9a-f]{32}\.service")
FLEET_UNIT = re.compile(r"ci-fleet[\w.@-]*\.(?:service|timer|scope)")
SESSION_SCOPE = re.compile(r"session-([\w-]+)\.scope")
USER_MANAGER = re.compile(r"user@(\d+)\.service")
TASK = re.compile(r"ACTIONS-TASK-\d+")  # a CI job's container (the agent's TASK_CONTAINER)
DOCKER_SCOPE = re.compile(r"docker-([0-9a-f]{64})\.scope")
MAC_SSHD = re.compile(r"^sshd(?:-session)?: (\S+?)(?:@(\S+)| \[\w+\])?$")
SSH_CONNECTION = re.compile(r"(?:^|\s)SSH_CONNECTION=(\S+) \d+ \S+ \d+")
ETIME = re.compile(r"(?:(\d+)-)?(?:(\d+):)?(\d{1,2}):(\d{2})")


def settings(config: dict) -> dict:
    """The agent config's `activity` section over the defaults; a bad value stops the agent at start."""
    value = config.get("activity", {})
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError(f"activity takes only {', '.join(sorted(DEFAULTS))}")
    out = dict(DEFAULTS, **value)
    if (type(out["cpu_cores"]) not in (int, float) or not 0 < out["cpu_cores"] <= 1024
            or type(out["memory_bytes"]) is not int or out["memory_bytes"] <= 0
            or type(out["every"]) is not int or not 5 <= out["every"] <= 60
            or type(out["max_items"]) is not int or not 1 <= out["max_items"] <= 200):
        # every stays well under the collector's staleness bound (activity_match.STALE_SECONDS)
        raise ValueError("activity: cpu_cores > 0, memory_bytes > 0, every 5-60 s, max_items 1-200")
    services = out["services"]
    if not isinstance(services, list) or any(not isinstance(s, str) or not s or len(s) > 128 for s in services):
        raise ValueError("activity.services is a list of unit, container or process name prefixes")
    out["services"] = list(services)
    accounts = out["accounts"]
    if (not isinstance(accounts, list) or any(not isinstance(a, str) or not ACCOUNT.fullmatch(a) for a in accounts)
            or "root" in accounts):
        raise ValueError("activity.accounts is a list of Unix service account names (not root)")
    out["accounts"] = sorted(set(FLEET_ACCOUNTS) | set(accounts))
    return out


def _redact_words(words, depth=0) -> list:
    out, hide = [], False
    for arg in words:
        arg = CONTROL.sub(" ", str(arg))
        if hide:
            out.append("<redacted>")
            hide = False
            continue
        key, equals, _ = arg.partition("=")
        if SECRET.search(arg):
            out.append("<redacted>")  # the whole argument: a header, or a script that carries a credential
        elif depth < 2 and len(arg.split()) > 1:
            # A script in one argument (`bash -c '...'`, a non-interactive `ssh host '...'`): its own words.
            try:
                inner = shlex.split(arg)
            except ValueError:
                inner = arg.split()
            out.append(" ".join(_redact_words(inner, depth + 1)))
        elif equals and SECRET_NAME.search(key):
            out.append(key + "=<redacted>")
        elif arg.startswith("-") and (SECRET_NAME.search(arg) or arg in VALUE_OPTIONS):
            out.append(arg)
            hide = True
        elif GLUED.fullmatch(arg) and not arg.startswith("--"):
            out.append(arg[:2] + "<redacted>")
        else:
            out.append(SECRET_VALUE.sub(r"\1:<redacted>", URL_USERINFO.sub(r"\1<redacted>@", arg)))
    return out


def redact(argv) -> str:
    """A command line safe to report: secret values removed, control characters dropped, truncated.

    Over-redaction is accepted: values of secret-named options and assignments, of -p/-P/-u/-a/-k/-K/--key,
    glued -pVALUE/-aVALUE, pass:/env:/file:/fd: values, URL credentials and anything the receipt secret
    pattern matches, including inside a one-argument shell script."""
    text = " ".join(_redact_words(argv))
    return text if len(text) <= COMMAND_CHARS else text[:COMMAND_CHARS - 1] + "…"


SHELLS = frozenset({"sh", "bash", "dash", "zsh"})
SHELL_SYNTAX = re.compile(r"[;&|<>`$()\n]")  # a -c script that is more than one simple command
SUDO_VALUES = frozenset({"-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t", "-D", "-R"})
SYSTEMD_RUN_VALUES = frozenset({"-p", "--property", "-u", "--unit", "--slice", "-E", "--setenv", "--working-directory",
                                "-M", "--machine", "--uid", "--gid", "--description", "-H", "--host", "--nice"})
FLEET_NAMES = ("ci-fleet", "ci-fleet-agent", "ci-fleetd", "owner-exec")


def program(argv, depth: int = 0):
    """(path, args) of the program a process runs, looking through sudo, systemd-run, a python interpreter's
    script, a shell's script file, and a shell's -c script when that is one simple command; None if unclear."""
    argv = [str(word) for word in argv]
    while argv and depth < 8:
        depth += 1
        name, rest = os.path.basename(argv[0]), argv[1:]
        if name in ("sudo", "systemd-run"):
            values = SUDO_VALUES if name == "sudo" else SYSTEMD_RUN_VALUES
            index = 0
            while index < len(rest) and rest[index].startswith("-"):
                if rest[index] == "--":
                    index += 1
                    break
                index += 2 if rest[index] in values else 1
            argv = rest[index:]
        elif name.startswith("python"):
            index = 0
            while index < len(rest) and rest[index].startswith("-") and rest[index] not in ("-c", "-m", "-"):
                index += 1
            if index >= len(rest) or rest[index] in ("-c", "-m", "-"):
                return None
            argv = rest[index:]
        elif name in SHELLS:
            if rest[:1] == ["-c"]:
                # More words after the script (or a macOS ps line split on spaces) leave it unclear.
                if len(rest) != 2 or SHELL_SYNTAX.search(rest[1]):
                    return None
                try:
                    argv = shlex.split(rest[1])
                except ValueError:
                    return None
            else:
                index = 0
                while index < len(rest) and rest[index].startswith("-"):
                    index += 1
                argv = rest[index:]
        else:
            return argv[0], argv[1:]
    return None


def guarded_path(path: str, lstat=os.lstat, realpath=os.path.realpath) -> bool:
    """Every component of the path, symlinks resolved, is root's and writable by no one else (a sticky
    world-writable /tmp is not), so no other user can replace what it names."""
    try:
        current = realpath(path)
        while True:
            status = lstat(current)
            if stat.S_ISLNK(status.st_mode) or status.st_uid != 0 or status.st_mode & 0o022:
                return False
            parent = os.path.dirname(current)
            if parent == current:
                return True
            current = parent
    except OSError:
        return False


def fleet_program(path: str, lstat=os.lstat, realpath=os.path.realpath) -> str | None:
    """What the program at `path` is, by its file: "tree", a ci-fleet tree's entry point (a guarded
    `ci-fleet` with a guarded `cifleet` package directory beside it: /opt/ci-fleet, a pinned owner tree, a
    Firecracker node's source); "file", any other guarded regular file; None otherwise."""
    try:
        if not stat.S_ISREG(lstat(realpath(path)).st_mode) or not guarded_path(path, lstat, realpath):
            return None
        package = os.path.join(os.path.dirname(realpath(path)), "cifleet")
        tree = (os.path.basename(path) == "ci-fleet" and stat.S_ISDIR(lstat(package).st_mode)
                and guarded_path(package, lstat, realpath))
    except OSError:
        return None
    return "tree" if tree else "file"


def runs_fleet(argv, install: str = FLEET_ROOT, probe=fleet_program) -> bool:
    """The process runs ci-fleet: the program it runs (program()) is a guarded ci-fleet tree's entry point,
    a guarded file of this agent's install, or a node's guarded `owner-exec` run exactly as the Firecracker
    controller's forced command runs it (`firecracker --config <its dir>/owner.json owner`,
    tools/ci-fleet-firecracker-add-node). Only such programs are looked up on disk."""
    found = program(argv)
    if not found or not found[0].startswith("/"):
        return False
    path, args = found
    if os.path.basename(path) not in FLEET_NAMES and not path.startswith(install):
        return False
    kind = probe(path)
    if kind == "tree" or (kind and path.startswith(install)):
        return True
    owner_config = os.path.join(os.path.dirname(path), "owner.json")
    return (kind == "file" and os.path.basename(path) == "owner-exec"
            and args == ["firecracker", "--config", owner_config, "owner"])


def fleet_own(argvs, install: str = FLEET_ROOT, probe=fleet_program) -> bool:
    """Every process of a login (its sshd processes aside) runs ci-fleet (runs_fleet)."""
    work = [argv for argv in argvs if argv and not argv[0].startswith("sshd")]
    return bool(work) and all(runs_fleet(argv, install, probe) for argv in work)


def bounded(items: list, limit: int) -> tuple[list, int]:
    """Logins first (oldest first), then the heaviest groups; the rest are counted, not sent."""
    items.sort(key=lambda item: (item["kind"] != "session", item["kind"] == "session" and (item.get("since") or 0),
                                 -(item.get("cpu") or 0), -(item.get("memory") or 0), item["id"]))
    return items[:limit], max(0, len(items) - limit)


def service_login(item: dict, forward_only: bool, conf: dict) -> bool:
    """A fleet service account's login that runs nothing but sshd, has no terminal, and is not heavy (or not
    yet measured as such: a first scan has no CPU delta, and memory is still read)."""
    return (item.get("user") in conf["accounts"] and forward_only and not item.get("tty")
            and not heavy(item, conf))


def heavy(item: dict, conf: dict) -> bool:
    return (item.get("cpu") or 0) >= conf["cpu_cores"] or (item.get("memory") or 0) >= conf["memory_bytes"]


def user_name(uid) -> str | None:
    if uid is None:
        return None
    try:
        return pwd.getpwuid(int(uid)).pw_name
    except (KeyError, ValueError, OverflowError):
        return str(uid)


def unsupported(reason: str) -> dict:
    return {"schema": SCHEMA, "state": "unsupported", "reason": reason[:200]}


# -- Linux ---------------------------------------------------------------------
def parse_session(text: str) -> dict:
    """One systemd-logind session record (/run/systemd/sessions/<id>)."""
    fields = {}
    for line in text.splitlines():
        key, equals, value = line.partition("=")
        if equals:
            fields[key] = value
    return fields


def parse_pid_stat(text: str) -> dict | None:
    """ppid and starttime (clock ticks after boot) from /proc/<pid>/stat."""
    end = text.rfind(")")
    fields = text[end + 2:].split() if end > 0 else []
    if len(fields) < 20:
        return None
    try:
        return {"comm": text[text.find("(") + 1:end], "ppid": int(fields[1]), "start": int(fields[19])}
    except ValueError:
        return None


class LinuxActivity:
    """Walk the cgroup tree; each unit, scope or container that is not CI or fleet is one group."""

    def __init__(self, reader, root: Path = Path("/sys/fs/cgroup"), proc: Path = Path("/proc"),
                 sessions: Path = Path("/run/systemd/sessions"), wall=time.time, install: str = FLEET_ROOT,
                 probe=fleet_program):
        self.reader = reader  # a CgroupReader of its own: its CPU deltas are per cgroup path
        self.root, self.proc, self.sessions, self.wall, self.install = root, proc, sessions, wall, install
        self.probe = probe

    def observe(self, conf: dict, *, runner_units, containers: list) -> dict:
        if not (self.root / "cgroup.controllers").is_file():
            return unsupported("cgroup v2 is not mounted at " + str(self.root))
        # The runner units themselves are CI. Their slices are not exempt as a whole: a host whose Docker
        # daemon's cgroup parent is the runner's slice (tools/ci-fleet-native-owner) puts every container there,
        # a person's `docker run` included, so containers are judged one by one (task names, or the
        # collector's host-mode inference) wherever they sit.
        units = set(runner_units)
        docker_known = containers is not None
        by_id = {c.get("Id"): c for c in containers or () if isinstance(c, dict) and isinstance(c.get("Id"), str)}
        services = tuple(conf["services"])  # name prefixes of the host's own services
        records, sessions_state = self._sessions()
        items, seen = [], set()
        for group, kind in self._groups(units, by_id, services, docker_known):
            seen.add(group)
            relative = group.relative_to(self.root).as_posix()
            usage = self.reader.read(group) or {}
            item = {"id": relative, "kind": kind, "name": group.name[:NAME_CHARS], "cgroup": relative,
                    "cpu": usage.get("cpu"), "memory": usage.get("working_set", usage.get("rss")),
                    "pids": usage.get("pids")}
            if kind == "session":
                record = records.get(SESSION_SCOPE.fullmatch(group.name).group(1), {})
                if record.get("CLASS", "user") != "user":
                    continue
                session = self._session_item(record, group)
                if session is None:
                    continue  # the fleet's own login (it runs only ci-fleet)
                item.update(session)
                forward_only = item.pop("forward_only")
                if not item["remote"] and not heavy(item, conf):
                    continue  # a console or desktop login is the host's own unless it is heavy
                if service_login(item, forward_only, conf):
                    continue  # a fleet service account's forwarding-only login (a tunnel)
            elif kind == "container":
                item.update(self._container_item(by_id.get(DOCKER_SCOPE.fullmatch(group.name).group(1)
                                                           if DOCKER_SCOPE.fullmatch(group.name) else group.name, {})))
            if kind == "service" and group.name in RUNTIME_UNITS:
                if (item.get("cpu") or 0) < conf["cpu_cores"]:
                    continue  # an idle runtime daemon's memory is not activity
            elif kind != "session" and not heavy(item, conf):
                continue
            if kind not in ("session", "container"):
                item.update(self._leader(group))
            items.append(item)
        for path in [p for p in self.reader.previous if p not in seen]:
            del self.reader.previous[path]  # a scope that ended keeps no delta state
        items, omitted = bounded(items, conf["max_items"])
        return {"schema": SCHEMA, "state": "observed", "platform": "linux", "attribution": "cgroup",
                "at": int(self.wall()), "sessions": sessions_state,
                "containers": "docker" if docker_known else "unreadable",
                "thresholds": {"cpu_cores": conf["cpu_cores"], "memory_bytes": conf["memory_bytes"]},
                "items": items, "omitted": omitted}

    def _groups(self, units, by_id, services, docker_known=True):
        """(cgroup directory, kind) for every group outside CI and fleet ownership."""
        stack = [(self.root, 0)]
        while stack:
            directory, depth = stack.pop()
            try:
                children = sorted(entry for entry in directory.iterdir() if entry.is_dir())
            except OSError:
                continue
            for child in children:
                name = child.name
                if (name in units or (services and name.startswith(services)) or name == "init.scope"
                        or FIRECRACKER_UNIT.fullmatch(name) or FLEET_UNIT.fullmatch(name) or name == "incus.service"):
                    continue
                docker = DOCKER_SCOPE.fullmatch(name) or (directory.name == "docker" and re.fullmatch(r"[0-9a-f]{64}", name))
                if docker:
                    if not docker_known:
                        continue  # the Docker API did not answer: CI containers cannot be told apart (says so)
                    container = by_id.get(name if directory.name == "docker" else docker.group(1), {})
                    names = [n.lstrip("/") for n in container.get("Names") or []]
                    if TASK.search(" ".join(names)) or (services and any(n.startswith(services) for n in names)):
                        continue
                    yield child, "container"
                elif SESSION_SCOPE.fullmatch(name):
                    yield child, "session"
                elif USER_MANAGER.fullmatch(name):
                    yield child, "user"
                elif name.endswith((".service", ".scope")):
                    yield child, "service"
                elif depth < WALK_DEPTH and (name.endswith(".slice") or name == "docker"):
                    stack.append((child, depth + 1))
                elif depth < WALK_DEPTH and self._has_procs(child):
                    yield child, "process"  # a hand-made cgroup outside systemd's naming
                elif depth < WALK_DEPTH:
                    # A plain directory with nothing in it directly: the cgroupfs driver's parents (containerd's
                    # `default/<id>`, a hand-made tree) hold their workloads one level down.
                    stack.append((child, depth + 1))

    def _has_procs(self, group: Path) -> bool:
        try:
            return bool((group / "cgroup.procs").read_text().strip())
        except OSError:
            return False

    def _pids(self, group: Path) -> list[int]:
        pids, stack = [], [group]
        while stack and len(pids) < MAX_PIDS:
            directory = stack.pop()
            try:
                pids.extend(int(p) for p in (directory / "cgroup.procs").read_text().split())
                stack.extend(sorted(entry for entry in directory.iterdir() if entry.is_dir()))
            except (OSError, ValueError):
                continue
        return sorted(pids)[:MAX_PIDS]

    def _boot(self) -> float | None:
        try:
            for line in (self.proc / "stat").read_text().splitlines():
                if line.startswith("btime "):
                    return float(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
        return None

    def _process(self, pid: int) -> dict | None:
        base = self.proc / str(pid)
        try:
            stat = parse_pid_stat((base / "stat").read_text())
            if stat is None:
                return None
            uid = None
            for line in (base / "status").read_text().splitlines():
                if line.startswith("Uid:"):
                    uid = int(line.split()[1])
                    break
            argv = [a.decode(errors="replace") for a in (base / "cmdline").read_bytes().split(b"\x00") if a]
        except (OSError, ValueError, IndexError):
            return None
        return dict(stat, pid=pid, uid=uid, argv=argv)

    def _leader(self, group: Path, skip=(), processes=None) -> dict:
        """The group's earliest start, and the user and command of its first process (lowest pid)."""
        boot, ticks = self._boot(), os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        if processes is None:
            processes = [p for p in (self._process(pid) for pid in self._pids(group)) if p]
        out = {}
        if processes and boot is not None:
            out["since"] = int(boot + min(p["start"] for p in processes) / ticks)
        first = next((p for p in processes if p["argv"] and not p["comm"].startswith(skip)), None) if skip else \
            next((p for p in processes if p["argv"]), None)
        if first:
            out["user"] = user_name(first["uid"])
            out["command"] = redact(first["argv"])
        return out

    def _sessions(self) -> tuple[dict, str]:
        if not self.sessions.is_dir():
            return {}, "unavailable"  # no systemd-logind: logins are seen only by their processes' load
        records = {}
        try:
            for entry in self.sessions.iterdir():
                if entry.is_file() and not entry.name.endswith(".ref"):
                    records[entry.name] = parse_session(entry.read_text(errors="replace"))
        except OSError:
            return records, "partial"
        return records, "logind"

    def _session_item(self, record: dict, group: Path) -> dict | None:
        processes = [p for p in (self._process(pid) for pid in self._pids(group)) if p]
        if fleet_own([p["argv"] for p in processes if not p["comm"].startswith("sshd")], self.install, self.probe):
            return None
        leader = self._leader(group, skip=("sshd",), processes=processes)
        since = record.get("REALTIME", "")
        out = {"user": record.get("USER") or leader.get("user"),
               "service": record.get("SERVICE", "")[:32] or None,
               "source": record.get("REMOTE_HOST", "")[:64] or None,
               "tty": record.get("TTY", "")[:32] or None,
               "interactive": bool(record.get("TTY")),
               "remote": bool(record.get("REMOTE_HOST")) or record.get("SERVICE") == "sshd",
               "since": int(since) // 1_000_000 if since.isdigit() else leader.get("since"),
               # nothing but sshd in the scope: a forwarding-only login (internal; not reported)
               "forward_only": bool(processes) and all(p["comm"].startswith("sshd") for p in processes)}
        if leader.get("command"):
            out["command"] = leader["command"]
        return out

    def _container_item(self, container: dict) -> dict:
        names = [n.lstrip("/") for n in container.get("Names") or []]
        out = {"name": (names[0] if names else "")[:NAME_CHARS] or "container"}
        if isinstance(container.get("Image"), str):
            out["image"] = container["Image"][:NAME_CHARS]
        if isinstance(container.get("Created"), int):
            out["since"] = container["Created"]
        if isinstance(container.get("Command"), str):
            out["command"] = redact(container["Command"].split())
        return out



# -- macOS ---------------------------------------------------------------------
def parse_etime(text: str) -> int | None:
    match = ETIME.fullmatch(text.strip())
    if not match:
        return None
    days, hours, minutes, seconds = (int(v or 0) for v in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def parse_ps(text: str) -> list[dict]:
    """`ps -A -o pid=,ppid=,uid=,%cpu=,rss=,etime=,tty=,command=` rows."""
    rows = []
    for line in text.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 7:
            continue
        try:
            rows.append({"pid": int(parts[0]), "ppid": int(parts[1]), "uid": int(parts[2]),
                         "cpu": float(parts[3]) / 100, "rss": int(parts[4]) * 1024,
                         "age": parse_etime(parts[5]), "tty": parts[6], "command": parts[7] if len(parts) > 7 else ""})
        except ValueError:
            continue
    return rows


class MacActivity:
    """Group processes by ancestry: a tree under launchd, or an sshd session."""

    PS = ("ps", "-A", "-o", "pid=,ppid=,uid=,%cpu=,rss=,etime=,tty=,command=")

    def __init__(self, execute, wall=time.time, own_pid: int | None = None, install: str = FLEET_ROOT,
                 euid: int | None = None, probe=fleet_program):
        self.execute, self.wall, self.probe = execute, wall, probe
        self.own_pid = os.getpid() if own_pid is None else own_pid
        self.install = install
        self.euid = os.geteuid() if euid is None else euid
        self.sources = {}  # session root pid -> source address (read once from its child's SSH_CONNECTION)
        # pid -> start second as first seen: `etime` is whole seconds read at a fractional moment, so a start
        # derived from it wobbles by one; an item's id must not, or its grace would restart every scan.
        self.starts = {}

    def observe(self, conf: dict, *, runners: list) -> dict:
        rows = parse_ps(self.execute(*self.PS))
        now = int(self.wall())
        by_pid = {row["pid"]: row for row in rows}
        children = {}
        for row in rows:
            children.setdefault(row["ppid"], []).append(row["pid"])

        def tree(roots):
            seen, stack = set(), list(roots)
            while stack:
                pid = stack.pop()
                if pid not in seen:
                    seen.add(pid)
                    stack.extend(children.get(pid, []))
            return seen

        roots = {self.own_pid}
        runner_uids = set()
        for runner in runners:
            match = runner.get("match")
            if runner.get("kind") in ("launchd", "standby") and match:
                found = [row for row in rows if match in row["command"]]
                roots.update(row["pid"] for row in found)
                # launchd starts some of a job's work itself (CoreSimulator, simulators), outside the runner's
                # tree but as the runner's user; a runner running as root vouches for nothing this way.
                runner_uids.update(row["uid"] for row in found if row["uid"] != 0)
            elif runner.get("kind") == "lima" and runner.get("vm"):
                roots.update(row["pid"] for row in rows if "limactl" in row["command"]
                             and runner["vm"] in row["command"].split())
        # The fleet's own programs: run from the install (as the executable, or the script python runs), not
        # merely naming it, so `bash -c '/opt/ci-fleet/ci-fleet status; make'` does not hide `make`.
        roots.update(row["pid"] for row in rows if runs_fleet(row["command"].split(), self.install, self.probe))
        exempt = tree(roots)
        services = tuple(conf["services"])
        groups = {}  # root pid -> [pids]
        for row in rows:
            if row["pid"] in exempt or row["pid"] <= 1:
                continue
            session_root = self._session_root(row["pid"], by_pid)
            root = session_root or self._top(row["pid"], by_pid)
            if root in exempt or (session_root is None and by_pid[root]["uid"] in runner_uids):
                continue  # a runner tree's, or launchd-started work of the runner's user
            groups.setdefault(root, []).append(row["pid"])
        for pid, row in by_pid.items():
            if row["age"] is not None:
                start = now - row["age"]
                if abs(self.starts.get(pid, start) - start) > 2:
                    self.starts[pid] = start  # a reused pid: a new process
                self.starts.setdefault(pid, start)
        for pid in [p for p in self.starts if p not in by_pid]:
            del self.starts[pid]
        items = []
        for root, pids in groups.items():
            head = by_pid[root]
            name = Path(head["command"].split()[0]).name if head["command"] else str(root)
            if services and name.startswith(services):
                continue
            members = [by_pid[p] for p in pids]
            age = max((m["age"] for m in members if m["age"] is not None), default=None)
            item = {"id": f"pid:{root}:{self.starts.get(root, 0)}",
                    "cpu": round(sum(m["cpu"] for m in members), 3), "memory": sum(m["rss"] for m in members),
                    "pids": len(members), "since": now - age if age is not None else None}
            session = MAC_SSHD.match(head["command"])
            # Every process under the session's sshd counts, including ones exempt as fleet trees themselves.
            if session and fleet_own([by_pid[p]["command"].split() for p in tree([root]) if p in by_pid
                                      and not MAC_SSHD.match(by_pid[p]["command"])], self.install, self.probe):
                continue  # the fleet's own login
            if session:
                user_row = next((by_pid[p] for p in sorted(pids) if MAC_SSHD.match(by_pid[p]["command"])
                                 and MAC_SSHD.match(by_pid[p]["command"]).group(2)), None)
                tty = MAC_SSHD.match(user_row["command"]).group(2) if user_row else None
                first = next((by_pid[p] for p in sorted(pids) if not MAC_SSHD.match(by_pid[p]["command"])), None)
                item.update(kind="session", name=f"sshd {session.group(1)}"[:NAME_CHARS], service="sshd", remote=True,
                            user=session.group(1), tty=tty if tty and tty != "notty" else None,
                            interactive=bool(tty and tty != "notty"), source=self._source(root, first))
                if first:
                    item["command"] = redact(first["command"].split())
                # The account comes from a process title, which anyone can set; a real login's head is root's sshd.
                if head["uid"] == 0 and service_login(item, first is None, conf):
                    continue  # a fleet service account's forwarding-only login (a tunnel)
            else:
                item.update(kind="process", name=name[:NAME_CHARS], user=user_name(head["uid"]),
                            command=redact(head["command"].split()))
                if not heavy(item, conf):
                    continue
            items.append(item)
        live = set(groups)
        for pid in [p for p in self.sources if p not in live]:
            del self.sources[pid]
        items, omitted = bounded(items, conf["max_items"])
        return {"schema": SCHEMA, "state": "observed", "platform": "darwin", "attribution": "ancestry",
                # Without root, ps may not show another user's sshd title, so logins can be missed.
                "at": now, "sessions": "ps" if self.euid == 0 else "partial", "items": items, "omitted": omitted,
                "thresholds": {"cpu_cores": conf["cpu_cores"], "memory_bytes": conf["memory_bytes"]}}

    @staticmethod
    def _ancestors(pid, by_pid):
        out, guard = [], 0
        while pid in by_pid and by_pid[pid]["ppid"] > 1 and guard < 64:
            guard += 1
            pid = by_pid[pid]["ppid"]
            out.append(pid)
        return [p for p in out if p in by_pid]

    def _session_root(self, pid, by_pid):
        """The outermost sshd process above `pid` (itself included), if it belongs to a session."""
        chain = [pid] + self._ancestors(pid, by_pid)
        sshd = [p for p in chain if MAC_SSHD.match(by_pid[p]["command"])]
        return sshd[-1] if sshd else None

    def _top(self, pid, by_pid):
        chain = [pid] + self._ancestors(pid, by_pid)
        return chain[-1]

    def _source(self, root, first):
        if root in self.sources:
            return self.sources[root]
        source = None
        if first:
            try:
                # The child's environment, read once per session for SSH_CONNECTION only; nothing else is kept.
                text = self.execute("ps", "-E", "-p", str(first["pid"]), "-o", "command=", timeout=5)
                match = SSH_CONNECTION.search(text)
                source = match.group(1)[:64] if match else None
            except Exception:
                source = None
            self.sources[root] = source  # once its shell exists; before that, ask again next scan
        return source
