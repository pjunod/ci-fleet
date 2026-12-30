"""ci-fleet-agent: report a runner host's resources; carry out its controls.

Runs on every runner host (Linux or macOS) and inside every Incus runner
guest. It never decides placement — the forge records that — it measures what
the placed work costs: per-runner and per-task cgroup CPU, memory, swap, pids
and OOM kills against their caps, the host's load by owner (CI, plurx
production, everything else), disks, and the janitor and watchdog receipts.

Controls are executed by the tool that already owns the resource:
  * an Incus runner VM: the runner watchdog (pause marker, `--vm`), which keeps
    its memory-headroom check and restart backoff;
  * a host-mode systemd runner: a pause marker, then `systemctl stop`, at once when
    the runner's own graceful stop outlasts any job it can hold, else once idle;
    its `config.yml` `runner.shutdown_timeout` is reconciled to the unit's
    TimeoutStopSec, applied only while the runner is stopped (a drain, then resume);
  * the runner unit inside a Lima VM: a pause marker, then `systemctl stop` in the guest once the
    runner is seen idle, as inside an Incus VM. The VM itself is never stopped or started;
  * a launchd runner: resume always; drain only where launchd lets the runner finish its job, which
    is when its plist's ExitTimeOut outlasts the runner's shutdown_timeout (Agent._launchd_stop_fault).
    Then a pause marker, and `launchctl disable` and `bootout` once the runner has no child process;
  * the standby (backup) Apple runner: the standby controller's pause marker.

Python 3.9 compatible: macOS runner hosts have only the system python3.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import http.client
import json
import os
from pathlib import Path
import platform
import plistlib
import pwd
import re
import shlex
import shutil
import socket
import subprocess
import stat
import sys
import threading
import tempfile
import time
import urllib.request

from . import access_agent, activity, runner_config
from .probe_budget import ProbeBudget
from .claim_timing import ClaimTiming
from .discover import UNIT_PREFIX, config_yaml_uuid, dot_runner, flag_value, registration_labels, resolve

VERSION = "1"
INTERVAL = 5
DU_SECONDS = 3600
DU_TIMEOUT = 300
DU_BACKOFF = 24 * 3600  # a tree too big to measure in DU_TIMEOUT is retried a day later
INCUS_SECONDS = 30
LIMA_SECONDS = INTERVAL - 1  # a `limactl list` is shared by the report and the holds of one cycle
GUEST_KINDS = ("incus", "lima")  # a runner unit inside a VM, driven through a command prefix (Agent._guest)
RELAY_STALE = 30  # a guest report older than this (on the guest's clock) is not forwarded
RELAY_BYTES = 1_000_000
RELAY_TIMEOUT = 4
GUEST_MEMORY_FRESH = 25  # seconds; the relay reads guests in turn, each within RELAY_TIMEOUT, every INTERVAL
DISCOVER_RETRY = 30  # after a failed probe
EXECUTION_EVERY = 300  # seconds between reads of a runner's label configuration
EXECUTION_RETRY = 30  # a failed read is tried again sooner
EXECUTION_BYTES = 256 << 10  # a config.yml larger than this is not a runner config
DOCKER_SOCKET = Path("/var/run/docker.sock")
GUEST_OUTBOX = "/run/ci-fleet/report.json"
GUEST_MARK = "--ci-fleet-relay--"
DISCOVER_SECONDS = 300  # a runner added or removed on the host shows up within five minutes
STANDBY_PROBE_SECONDS = 20
RECONCILE_SECONDS = 60
STOP_MARGIN = 60  # the runner gives up this long before systemd would SIGKILL it
INFINITE_GRACE = 24 * 3600  # a unit with no stop timeout still gets a bounded runner grace
DRAIN_BOUND = 6 * 3600  # an agent drain that never goes idle is given back after this
DRAIN_RETRY = 12 * 3600
MIN_GRACE = 300  # a shutdown_timeout shorter than this is not a graceful stop
SETUP_SECONDS = 900  # a job logged this recently and never seen at work may still pull its image or its actions
BOOT_WINDOW = 900  # a unit that came up this soon after the boot came up with it
BOOT_JITTER = 5  # the kernel's boot time can read a second or two apart as the clock is adjusted
IDLE_CONFIRM = 1  # seconds until a runner seen without work is looked at again: a job is quiet between two steps
JOURNAL_LINES = 10000  # the newest journal lines read for it; a job older than them counts as unattributed
SEEN_TASKS = 5000  # job containers remembered as seen
JOURNAL_SINCE = "-2d"  # how far back a job is looked up in the journals when its container's age is not known
SELF_ACTOR = "ci-fleet-agent"
SELF_REASON = "reconcile runner shutdown_timeout"
# The free space a job needs on the runner's work filesystem: plurx's cargo-cache `disk-gb` default, which
# `scripts/ci-require-disk` enforces, and the runner janitor's REQUIRED_GB. A runner below it is taken out
# of service until the space returns (Agent.hold_disk_reserves).
DISK_RESERVE_GB = 25
DISK_HOLD = "disk_reserve"  # the `hold` of the agent's own pause marker for a runner short of disk
DISK_URGENT = 2  # seconds between idle probes of a host-mode runner that is short of disk and still working
DISK_MIN_HOLD = 300  # seconds a disk pause lasts at least, so runners on a disk a neighbour fills do not cycle
DISK_GUEST_EVERY = 30  # seconds between free-space reads inside an Incus guest while it has room
# A runner on a host whose runner tier is closed is kept out of service while idle (Agent.hold_tiers). The
# collector decides which (cifleet/runner_tiers.py) and says so in its answer to every report.
TIER_HOLD = "tier"  # the `hold` of the agent's own pause marker for it
# Seconds the collector's decision is acted on (runner_tiers.FRESH_SECONDS, which says why 90). Slow collector
# polls, lost reports or a collector restart start no held runner; a collector that stays away gets every one
# of them back after a minute and a half.
TIER_FRESH = 90
TIER_STATES = ("hold", "wanted", "closing")  # what the collector says of a runner (runner_tiers.HELD, ...)
TIER_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
# The agent's own holds, each through the one pause marker: the persisted sets it keeps its runners in, the
# state a runner it would pause reports until it is, and its words for the audit.
HOLDS = {
    DISK_HOLD: {"held": "disk_held", "overrides": "disk_overrides", "out": "short", "for": "for disk",
                "while": "short of disk", "still": "still short", "until": "until the space is back",
                "back": "the space is back"},
    TIER_HOLD: {"held": "tier_held", "overrides": "tier_overrides", "out": "waiting", "for": "for its tier",
                "while": "its tier is closed", "still": "its tier is still closed",
                "until": "until the collector has wanted it once", "back": "its tier no longer holds it"},
}
ACTIVE_STATES = ("active", "activating", "reloading", "refreshing")
# A unit whose ExecStart is forgejo-runner itself, so that a stop signals the runner and not a wrapper.
RUNNER_EXEC = re.compile(r"\bpath=\S*/forgejo-runner(?:-v?\d+(?:\.\d+)*(?:-linux-\w+)?)?\s")
RUNNER_DAEMON = re.compile(r"argv\[\]=\S+\s(?:[^;]*\s)?daemon(?=\s)")
# Every service unit file of a guest with its ExecStart, to find the one that runs the runner (Agent._guest_unit).
# From the unit files, not the loaded units: a stopped unit is still the runner's.
UNIT_PROBE = """
list=$(systemctl list-unit-files --type=service --no-legend --plain) || exit 2
units=$(printf '%s\\n' "$list" | awk '$2 != "masked" && $1 !~ /@\\.service$/ { print $1 }')
[ -n "$units" ] || exit 0
systemctl show -p Id -p ExecStart -- $units"""
# A job container needs a Docker to run in: a guest without one has none to ask about.
GUEST_UNIT = re.compile(r"[A-Za-z0-9_.:@\\][A-Za-z0-9_.:@\\-]{0,250}")  # a unit name a marker may carry
HAS_DOCKER = 'command -v docker >/dev/null 2>&1 || [ -S /var/run/docker.sock ]'
BOOTOUT_WAIT = 24 * 3600  # seconds a `launchctl bootout` is left to return: it waits for the runner's last job
BOOTOUT_RETRY = 60  # seconds before a bootout that returned with the job still loaded is issued again
TASK_CONTAINER = re.compile(r"ACTIONS-TASK-(\d+)")
# forgejo-runner's own log line for a job it accepted. It logs no line when the job ends.
TASK_ACCEPTED = re.compile(r'time="[^"]*" level=info msg="task (\d+) repo is ')
# What a host-mode runner is doing: its child processes, one per line, and every job container on the
# host, whichever runner started it, as `task <name> <state> <when it was made>`. A query that fails says so: it is not idle.
WORK_PROBE = """
p=$(systemctl show -p MainPID --value -- "$1") || echo unreadable
if [ "${p:-0}" -gt 0 ]; then pgrep -lP "$p"; [ $? -le 1 ] || echo unreadable; fi
if [ -S "$2" ]; then
  docker ps -a --filter name=ACTIONS-TASK- --filter status=created --filter status=running \
    --filter status=restarting --filter status=paused --format 'task {{.Names}} {{.State}} {{.CreatedAt}}' || echo unreadable
fi
true"""
CGROUP = Path("/sys/fs/cgroup")


def run(*args, timeout=20, check=True) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode and check:
        raise RuntimeError(f"{args[0]} failed ({result.returncode}): {result.stderr.strip()[:200]}")
    if result.returncode:  # the watchdog prints its receipt and exits 1 when it refused: keep the receipt
        return f"exit {result.returncode}: {(result.stdout or result.stderr).strip()}"
    return result.stdout


# -- parsers (pure, tested) ----------------------------------------------------
def container_made(text: str) -> float | None:
    """When a container was made, from `docker ps`: `2026-12-19 21:56:34 -0500 EST`; None for anything else."""
    try:
        return datetime.datetime.strptime(" ".join(text.split()[:3]), "%Y-%m-%d %H:%M:%S %z").timestamp()
    except ValueError:
        return None


def parse_proc_stat(text: str) -> tuple[int, int]:
    """(busy, total) jiffies from the aggregate cpu line."""
    fields = [int(value) for value in text.splitlines()[0].split()[1:]]
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
    total = sum(fields[:8])
    return total - idle, total


def parse_meminfo(text: str) -> dict:
    values = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            values[name] = int(parts[0]) * 1024
    return values


def parse_flat_keyed(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("-").isdigit():
            out[parts[0]] = int(parts[1])
    return out


def parse_cpu_max(text: str) -> float | None:
    quota, _, period = text.strip().partition(" ")
    if quota == "max" or not period:
        return None
    return int(quota) / int(period)


def parse_vm_stat(text: str) -> tuple[int, dict]:
    size = int(re.search(r"page size of (\d+) bytes", text).group(1))
    pages = {}
    for line in text.splitlines()[1:]:
        name, _, value = line.partition(":")
        value = value.strip().rstrip(".")
        if value.isdigit():
            pages[name.strip()] = int(value)
    return size, pages


def parse_swapusage(text: str) -> tuple[int, int]:
    def bytes_of(label):
        match = re.search(label + r" = ([\d.]+)([KMG])", text)
        if not match:
            return 0
        return int(float(match.group(1)) * {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30}[match.group(2)])
    return bytes_of("total"), bytes_of("used")


def task_id_of(container_names) -> int | None:
    for name in container_names:
        match = TASK_CONTAINER.search(name)
        if match:
            return int(match.group(1))
    return None


# -- Linux cgroups -------------------------------------------------------------
class CgroupReader:
    """Delta-based CPU per cgroup; static reads for memory, pids and caps."""

    def __init__(self, root: Path = CGROUP, clock=time.monotonic):
        self.root = root
        self.clock = clock
        self.previous = {}

    def read(self, path: Path, *, production=False) -> dict | None:
        if not path.is_dir():
            return None

        def text(name):
            try:
                return (path / name).read_text()
            except OSError:
                return ""

        stat = parse_flat_keyed(text("cpu.stat"))
        now = self.clock()
        usage = stat.get("usage_usec", 0)
        periods, throttled = stat.get("nr_periods", 0), stat.get("nr_throttled", 0)
        before = self.previous.get(path)
        self.previous[path] = (now, usage, periods, throttled)
        cores = throttled_pct = None
        if before and now > before[0]:
            cores = round((usage - before[1]) / 1e6 / (now - before[0]), 3)
            dperiods = periods - before[2]
            throttled_pct = round(100 * (throttled - before[3]) / dperiods, 1) if dperiods > 0 else 0.0

        def number(name):
            value = text(name).strip()
            return int(value) if value.isdigit() else None

        events = parse_flat_keyed(text("memory.events"))
        current = number("memory.current")
        stat = parse_flat_keyed(text("memory.stat"))
        # memory.current counts page cache, which the kernel reclaims under a cap, so a job
        # that streams files reads as "at its cap". Size from the working set (current minus
        # inactive file pages, the kubelet convention; it still holds active file pages and
        # shmem) and from anon, the strictly non-cache floor.
        working_set = (max(0, current - stat.get("inactive_file", 0))
                       if current is not None and "inactive_file" in stat else None)
        usage = {
            "cpu": cores,
            "cpu_cap": parse_cpu_max(text("cpu.max")),
            "throttled_pct": throttled_pct,
            "rss": current,
            "working_set": working_set,
            "anon": stat.get("anon"),
            "mem_cap": number("memory.max"),
            # The most the group has held since it was created (the unit's last start), page cache
            # included, so an upper bound on what its jobs needed. Absent before Linux 5.19.
            "mem_peak": number("memory.peak"),
            "swap": number("memory.swap.current"),
            "pids": number("pids.current"),
            "pids_cap": number("pids.max"),
            "oom_kills": events.get("oom_kill", 0),
        }
        if production:
            usage["claim_memory"] = self.production_memory(path, current, stat)
        return usage

    def confirm_production_memory(self, path: Path) -> dict | None:
        # Only re-read memory. A confirmation cannot reset the CPU delta sampler.
        try:
            current = (path / "memory.current").read_text().strip()
            stat = parse_flat_keyed((path / "memory.stat").read_text())
        except OSError:
            return None
        return self.production_memory(path, int(current) if current.isdecimal() else None, stat)

    def production_memory(self, path: Path, current: int | None, stat: dict) -> dict | None:
        """Bound reclaimable bytes and resident anonymous overlap for one production cgroup."""
        counters = ("anon", "file", "shmem", "swapcached", "active_anon", "inactive_anon",
                    "active_file", "inactive_file", "file_dirty", "file_writeback")
        if current is None or any(key not in stat or not 0 <= stat[key] <= current for key in counters):
            return None
        anon, file, shmem, swapcached, active_anon, inactive_anon, active_file, inactive_file, dirty, writeback = (
            stat[key] for key in counters)
        anon_lru = active_anon + inactive_anon
        file_lru = active_file + inactive_file
        if (anon + file > current or anon_lru + file_lru > current or shmem > file
                or max(dirty, writeback) > file or anon_lru > anon + shmem + swapcached):
            return None
        if path == self.root or not path.is_relative_to(self.root):
            return None
        low = minimum = 0
        try:
            # Descendants and protected ancestors can change the effective protection.
            if any(child.is_dir() for child in path.iterdir()):
                return None
            for group in (path, *path.parents):
                if group == self.root:
                    break
                if any((group / name).read_text().strip() != "max" for name in ("memory.max", "memory.high")):
                    return None
                protected = [(group / name).read_text().strip() for name in ("memory.low", "memory.min")]
                if any(not value.isdecimal() for value in protected):
                    return None
                if group == path:
                    low, minimum = (int(value) for value in protected)
                elif any(int(value) for value in protected):
                    return None
        except OSError:
            return None
        # MemAvailable counts the file LRUs, which can include MADV_FREE anon. Only
        # anon demonstrated on the anon LRUs can overlap the host's physical-use floor.
        anon_overlap = max(0, anon_lru - shmem - swapcached)
        possible_lazyfree = anon - anon_overlap
        if file_lru > file - shmem + possible_lazyfree:
            return None
        clean_inactive = max(0, inactive_file - possible_lazyfree - dirty - writeback)
        charged = min(current, max(current - clean_inactive, anon, low, minimum))
        return {"current": current, "charged": charged, "anon_overlap": anon_overlap}


def qemu_rss(vm: str, proc: Path = Path("/proc")) -> int | None:
    """Resident memory of the qemu process running Incus VM `vm`, in bytes."""
    needle = b"-name\x00" + vm.encode()
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes()
            if b"qemu" not in cmdline.split(b"\x00", 1)[0] or needle not in cmdline:
                continue
            fields = (entry / "statm").read_text().split()
            return int(fields[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            continue
    return None


def docker_containers(strict: bool = False) -> list[dict]:
    """Running containers via the Docker socket (no docker CLI needed).

    No socket is no containers. A daemon that does not answer is no containers too, unless `strict`,
    when it raises: activity observation must not mistake an unreadable list for an empty one."""
    sock = "/var/run/docker.sock"
    if not os.path.exists(sock):
        return []

    class Conn(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(5)
            self.sock.connect(sock)

    conn = Conn("docker")
    try:
        conn.request("GET", "/containers/json")
        listing = json.loads(conn.getresponse().read())
        if not isinstance(listing, list):
            raise ValueError("the Docker API answered with something other than a container list")
        return listing
    except (OSError, ValueError, http.client.HTTPException):
        if strict:
            raise
        return []
    finally:
        conn.close()


def runner_capacity(runner: dict) -> int | None:
    try:
        return int(runner.get("capacity") or 1)
    except (TypeError, ValueError):
        return None


def find_cgroup(root: Path, leaf: str) -> Path:
    """The cgroup of a systemd unit or scope named `leaf` in whichever slice holds it.

    Units and job containers can be bound to a capped CI slice (Slice=, --cgroup-parent), so
    system.slice is only the default. systemd nests `a-b.slice` under `a.slice`, and so on;
    three levels covers every CI slice layout in use."""
    default = root / "system.slice" / leaf
    if default.is_dir():
        return default
    for pattern in (f"*.slice/{leaf}", f"*.slice/*.slice/{leaf}", f"*.slice/*.slice/*.slice/{leaf}"):
        for candidate in sorted(root.glob(pattern)):
            if candidate.is_dir():
                return candidate
    return default


def slice_cap(root: Path, group: Path) -> dict | None:
    """The tightest memory-capped slice above a runner's cgroup, or None.

    Several runner units can sit under one capped slice (Slice=, or a job container's
    --cgroup-parent), so the kernel bounds them together at the slice's memory.max however
    large each unit's own bound is. Claims admission charges a slice's members no more than
    that cap. Only slices are considered, and only below the cgroup root."""
    best = None
    parent = group.parent
    while parent != root and parent.is_relative_to(root):
        if parent.name.endswith(".slice"):
            try:
                memory = (parent / "memory.max").read_text().strip()
            except OSError:
                memory = ""
            if memory.isdigit() and (best is None or int(memory) < best["mem_cap"]):
                try:
                    cpu = parse_cpu_max((parent / "cpu.max").read_text())
                except (OSError, ValueError):
                    cpu = None
                best = {"path": str(parent.relative_to(root)), "mem_cap": int(memory), "cpu_cap": cpu}
        parent = parent.parent
    return best


def container_cgroup(root: Path, container_id: str) -> Path:
    legacy = root / "docker" / container_id  # Docker's cgroupfs driver
    return legacy if legacy.is_dir() else find_cgroup(root, f"docker-{container_id}.scope")


# -- the agent -----------------------------------------------------------------
def janitor_states(config: dict) -> dict:
    """Receipt overrides are scoped to a registration, never to its host."""
    states = config.get("janitor_states", {})
    if not isinstance(states, dict):
        raise ValueError("janitor_states must be an object keyed by runner UUID or name")
    for identity, path in states.items():
        if not isinstance(identity, str) or not identity or identity != identity.strip():
            raise ValueError("janitor_states keys must be nonempty runner UUID or name strings")
        validate_janitor_path(path, "janitor_states")
    return states


class NotGraceful(RuntimeError):
    """The agent's own pause was about to stop a runner whose stop, read again just then, could cut a job."""


class RunnerBusy(Exception):
    """A runner's lock is held by a control; a background pass skips the runner this time."""


def write_marker(path: Path, detail: dict) -> None:
    """Replace a pause marker in one step, so a reader in another thread or process never sees half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.new")
    staged.write_text(json.dumps(detail) + "\n")
    os.replace(staged, path)


def clean_text(text: str, limit: int = 200) -> str:
    """One line of words for a report: control characters (a newline in a marker's reason) become spaces."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", text)[:limit]


def _reserve_gb(value, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} must be a whole number of gigabytes, 0 or more")
    return value


def disk_reserves(config: dict) -> tuple[int, dict]:
    """The default job disk reserve (GB) and the per-runner table, validated.

    `disk_reserve_gb` is the default for every host-mode runner (DISK_RESERVE_GB when unset).
    `disk_reserves` is keyed by runner UUID or name; a value is a number of GB, or an object with
    `gb` and/or `path` (the filesystem to measure, when it is not the runner's work directory).
    0 GB means the runner has no reserve and is never paused for disk.
    """
    default = _reserve_gb(config.get("disk_reserve_gb", DISK_RESERVE_GB), "disk_reserve_gb")
    table = config.get("disk_reserves", {})
    if not isinstance(table, dict):
        raise ValueError("disk_reserves must be an object keyed by runner UUID or name")
    for identity, entry in table.items():
        if not isinstance(identity, str) or not identity or identity != identity.strip():
            raise ValueError("disk_reserves keys must be nonempty runner UUID or name strings")
        if isinstance(entry, dict):
            if not entry or set(entry) - {"gb", "path"}:
                raise ValueError("a disk_reserves object holds only `gb` and `path`")
            if "gb" in entry:
                _reserve_gb(entry["gb"], "disk_reserves gb")
            path = entry.get("path", "/")
            if not isinstance(path, str) or "\x00" in path or not Path(path).is_absolute():
                raise ValueError("a disk_reserves path must be an absolute path")
        else:
            _reserve_gb(entry, "disk_reserves")
    return default, table


def validate_janitor_path(path, field: str) -> str:
    if not isinstance(path, str) or not path.strip() or "\x00" in path or not Path(path).is_absolute():
        raise ValueError(f"{field} receipt paths must be absolute nonempty strings")
    return path


class Agent:
    def __init__(self, config: dict, *, execute=run, root: Path = CGROUP, rediscover=None):
        janitor_states(config)
        disk_reserves(config)
        activity.settings(config)
        self.config = config
        self.rediscover = rediscover
        self.discovered_at = time.monotonic()
        self.relayed = {}
        self.relay_errors = {}
        self.guest_memory = {}  # vm -> {"used", "total", "at"}: the guest's own MemTotal - MemAvailable
        self.execute = execute
        self.root = root
        self.cgroups = CgroupReader(root)
        self.cpu_before = None
        self.results = []
        self.sizes = {}
        self.du_skip = {}
        self.incus = {"at": float("-inf"), "vms": []}
        self.is_mac = platform.system() == "Darwin"
        # Drain markers are an interface: the native service owner checks this directory too.
        self.paused_dir = Path(config.get("paused_dir", "/var/lib/ci-fleet/paused"))
        # The agent's own state: on Linux the directory its unit declares (StateDirectory=ci-fleet-agent), never
        # /var/lib/ci-fleet, which on a collector host belongs to the collector's dynamic user. A foreground run
        # uses the same directory as the service. On macOS (launchd) it stays beside the drain markers.
        self.state_dir = Path(config.get("state_dir") or (self.paused_dir.parent if self.is_mac
                                                          else "/var/lib/ci-fleet-agent"))
        self.watchdog_paused = Path(config.get("watchdog_paused_dir", "/var/lib/plurx-runner-watchdog/paused"))
        self.standby_probes = {}
        self.mac_rows = None
        self.lock = threading.RLock()
        self.state_lock = threading.RLock()
        self.runner_locks = {}  # VM -> lock for its marker and guest unit (_exclusive)  # reconcile.json: saved from the report loop and the disk loop
        self.lima = {}  # limactl command -> {"at", "rows", "error"}: its last `list --json` (_lima_list)
        self.guest_units = {}  # Lima VM -> the runner unit found in it (_guest_unit)
        self.guest_unit_misses = {}  # Lima VM -> (monotonic time, why no unit was found): asked again later
        self.launchd_grace = {}  # launchd runner name -> (monotonic time, (graceful, why not)) (_launchd_graceful)
        self.bootouts = {}  # launchd runner name -> (the thread waiting on its `launchctl bootout`, when issued)
        self.boot_checks = {}  # Lima runner name -> when its guest was last asked for its boot time
        self.proc = Path("/proc")
        self.restart_pending = {}
        self.audited = {}
        self.backoff = {}  # runner name -> when a given-up reconfiguration may be tried again (persisted)
        self.restarted = {}  # runner name -> the stale-library set it was last restarted for (persisted)
        self.service_stale = {}  # docker/containerd: replaced libraries, reported only
        self.state_loaded = False
        self.shutdown = {}  # runner name -> the last shutdown-policy reconciliation
        self.disk = {}  # runner name -> the last disk reserve reading (hold_disk_reserves)
        # Runners whose disk pause a person resumed while the disk was still short (persisted): not paused for
        # disk again until the agent has seen the space back above the reserve.
        self.disk_overrides = set()
        self.disk_held = set()  # runners the agent has paused for disk (persisted): its marker going is a person's act
        self.tier = {}  # runner name -> what the agent last did about its runner tier (hold_tiers)
        # Runners whose tier pause a person ended while the tier was closed (persisted): not paused for their
        # tier again until the collector has wanted them once.
        self.tier_overrides = set()
        self.tier_held = set()  # runners the agent has paused for their tier (persisted)
        # What the collector last said of each runner's tier: runner -> (monotonic time that was decided,
        # {"state": hold | wanted | closing, "tier", "reason"}). Acted on while it is TIER_FRESH.
        self.tier_said = {}
        self.tier_off = False  # the collector's last answer had no runner tiers at all
        self.tier_started = time.monotonic()
        self.turn_since = {}  # runner -> when it began to wait for the host's VMs, over any restarts of its unit
        self.unit_ids = {}  # unit name -> its Id (_unit_id)
        self.owners = {}  # (job container, when it was made) -> the units that logged its task (_busy)
        self.seen_tasks = {}  # task id -> True once its container was seen, oldest first (_in_setup)
        self.worked_at = {}  # host-mode runner name -> when it was last seen with a child process
        self.open_drains = set()  # draining host-mode runners still taking jobs: probed often (disk_loop)
        self.disk_paths = {}  # runner name -> (monotonic time read, {"roots": job directories, "grace": seconds})
        self.disk_reads = {}  # (Incus runner name, path) -> (monotonic time, (free, total) bytes in the guest)
        self.executions = {}  # runner name -> (monotonic time read, label backends or None)
        self.reconciled_at = float("-inf")
        self.probe_budget = ProbeBudget()
        self.linux_activity = activity.LinuxActivity(CgroupReader(root), root=root)
        self.mac_activity = activity.MacActivity(execute)
        self.activity_last = None  # (monotonic time, observation): a scan runs every activity.every seconds
        # Brokered SSH access (cifleet/access_agent.py): a host agent applies the collector's mode and grants.
        self.access = (access_agent.HostAccess(config, state_dir=self.state_dir)
                       if config.get("role", "host") == "host" else None)
        self.guarded = None
        if config.get('guarded_owner') is not None:
            from .agent_actions import HostActions
            self.guarded = HostActions(config)

    # -- collection ----------------------------------------------------------
    def report(self) -> dict:
        results, self.results = self.results, []
        body = {"agent": self.config["agent"], "host": self.config.get("host", self.config["agent"]),
                "role": self.config.get("role", "host"), "version": VERSION, "ts": int(time.time()),
                "results": results}
        try:
            if self.is_mac:
                body["host_metrics"] = self.mac_metrics()
            else:
                metrics, tasks, claim_memory = self.linux_metrics()
                body["host_metrics"], body["tasks"] = metrics, tasks
                if claim_memory is not None:
                    body["claim_memory"] = claim_memory
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            body["error"] = str(error)[:300]
        if self.service_stale and isinstance(body.get("host_metrics"), dict):
            body["host_metrics"]["restart_pending"] = dict(self.service_stale)
        body["runners"] = [self.runner_report(runner) for runner in self.config.get("runners", [])]
        if body["role"] == "host":
            body["activity"] = self.observe_activity()
            if self.access is not None:
                body["activity"] = self.access.annotate(body["activity"])  # which key each login used
        if self.access is not None:
            self.access.note_host(body["host"])  # the access sync asks under the same name
            body["access"] = self.access.report()
        if self.config.get("incus_project"):
            body["vms"] = self.incus_vms()
            # Do not renew the observation clock when reporting a cached listing.
            if body["role"] == "host" and not self.incus.get("error") and self.incus.get("reservations"):
                body["incus_reservations"] = self.incus["reservations"]
        state = self._json(self.config.get("watchdog_state", "/var/lib/plurx-runner-watchdog/state.json"))
        if state:
            body["watchdog"] = state.get("last_run")
        # Only the Forgejo host runs the observer that writes this (deploy/artifact-storage).
        evidence = self._json(self.config.get("artifact_backend", "/run/ci-fleet-artifacts/evidence.json"))
        if body["role"] == "host" and isinstance(evidence, dict):
            body["artifact_backend"] = {key: evidence.get(key) for key in ("active_backend", "observed_at")}
        return body

    def observe_activity(self) -> dict:
        """Logins and heavy process groups that no runner, job or fleet service owns (cifleet/activity.py)."""
        conf = activity.settings(self.config)
        now = time.monotonic()
        if self.activity_last and 0 <= now - self.activity_last[0] < conf["every"]:
            return self.activity_last[1]
        # plurx production is the host's own service, already its own owner in host_metrics.
        conf["services"] = conf["services"] + list(self.config.get("plurx_containers", ["plurxd", "plurx-"]))
        runners = self.config.get("runners", [])
        try:
            if self.is_mac:
                observed = self.mac_activity.observe(conf, runners=runners)
            elif platform.system() == "Linux":
                units = [r["unit"] for r in runners if r.get("kind") == "systemd" and r.get("unit")]
                try:
                    containers = docker_containers(strict=True)
                except (OSError, ValueError, http.client.HTTPException):
                    containers = None  # reported as `containers: unreadable`, never as no containers
                observed = self.linux_activity.observe(conf, runner_units=units, containers=containers)
            else:
                observed = activity.unsupported(f"no activity observation on {platform.system()}")
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            observed = {"schema": activity.SCHEMA, "state": "failed", "reason": f"{type(error).__name__}: {error}"[:200]}
        self.activity_last = (now, observed)
        return observed

    def _json(self, path):
        try:
            return json.loads(Path(path).read_text())
        except (OSError, ValueError):
            return None

    def linux_metrics(self):
        busy, total = parse_proc_stat((self.proc / "stat").read_text())
        cores = os.cpu_count() or 1
        host_cores = None
        if self.cpu_before and total > self.cpu_before[1]:
            host_cores = round(cores * (busy - self.cpu_before[0]) / (total - self.cpu_before[1]), 3)
        self.cpu_before = (busy, total)
        host = self.config.get("role", "host") == "host"
        production_unreadable = False
        try:
            containers = docker_containers(strict=host)
        except (OSError, ValueError, http.client.HTTPException):
            containers = []
            production_unreadable = True
        mem = parse_meminfo((self.proc / "meminfo").read_text())
        ci_cpu = ci_mem = plurx_cpu = plurx_mem = 0.0
        tasks = []
        production_groups, other_groups = [], []
        plurx_prefixes = tuple(self.config.get("plurx_containers", ["plurxd", "plurx-"]))
        for container in containers:
            names = [name.lstrip("/") for name in container.get("Names", [])]
            task_id = task_id_of(names)
            self._saw_task(task_id)
            production = not task_id and any(name.startswith(plurx_prefixes) for name in names)
            group = container_cgroup(self.root, container["Id"])
            usage = self.cgroups.read(group, production=production and host) or {}
            if production and host:
                production_unreadable |= usage.get("rss") is None
                production_groups.append((group, usage.get("claim_memory")))
            else:
                other_groups.append(group)
            if task_id:
                tasks.append({"task_id": task_id, "container": names[0] if names else "", "usage": usage})
                ci_cpu += usage.get("cpu") or 0
                ci_mem += usage.get("rss") or 0
            elif production:
                plurx_cpu += usage.get("cpu") or 0
                plurx_mem += usage.get("rss") or 0
        for runner in self.config.get("runners", []):
            if runner.get("kind") == "systemd":
                group = find_cgroup(self.root, runner["unit"])
                other_groups.append(group)
                usage = self.cgroups.read(group) or {}
                ci_cpu += usage.get("cpu") or 0
                ci_mem += usage.get("rss") or 0
        for vm in self.incus["vms"]:
            # Every Incus VM's qemu sits in incus.service's cgroup, so a VM's
            # CPU comes from Incus's own counter (incus_vms), not a cgroup.
            # A VM costs the host its qemu process's RSS, not what the guest uses.
            ci_mem += vm.get("host_rss") or vm.get("memory_bytes") or 0
            ci_cpu += vm.get("cpu") or 0
        claim_memory = None
        if production_unreadable:
            claim_memory = {"production_unreadable": True}
        elif production_groups:
            claim_memory = self.linux_claim_memory(mem, production_groups, other_groups)
        used_mem = mem.get("MemTotal", 0) - mem.get("MemAvailable", 0)
        metrics = {
            "cpu_cores": cores,
            "cpu_busy": host_cores,
            "cpu_used": {"ci": round(ci_cpu, 3), "plurx": round(plurx_cpu, 3),
                         "other": round(max(0.0, (host_cores or 0) - ci_cpu - plurx_cpu), 3)},
            "mem_total": mem.get("MemTotal", 0),
            "mem_used": {"ci": int(ci_mem), "plurx": int(plurx_mem),
                         "other": int(max(0, used_mem - ci_mem - plurx_mem))},
            "swap_total": mem.get("SwapTotal", 0),
            "swap_used": mem.get("SwapTotal", 0) - mem.get("SwapFree", 0),
            "disks": self.disks(),
            "gpus": self.gpus(),
        }
        return metrics, tasks, claim_memory

    def linux_claim_memory(self, mem, production_groups, other_groups):
        total, available = mem.get("MemTotal"), mem.get("MemAvailable")
        if total is None or available is None or not 0 <= available <= total or not total:
            return None
        sample = {"total": total, "available": available}
        try:
            end = parse_meminfo((self.proc / "meminfo").read_text())
        except (OSError, ValueError):
            return sample
        end_available = end.get("MemAvailable")
        if end.get("MemTotal") != total or end_available is None or not 0 <= end_available <= total:
            return sample
        # Keep the larger measured physical use and confirm production across
        # the second reading before subtracting any anonymous overlap.
        sample["available"] = min(available, end_available)
        seen = set(other_groups)
        proofs = []
        for group, proof in production_groups:
            # memory.current includes descendants. An overlapping cgroup cannot give
            # independent reclaimable memory or overlap with physical use.
            if proof is None or any(group == other or group in other.parents or other in group.parents
                                    for other in seen):
                return sample
            if proof != self.cgroups.confirm_production_memory(group):
                return sample
            seen.add(group)
            proofs.append(proof)
        sample["production"] = {key: sum(proof[key] for proof in proofs)
                                for key in ("current", "charged", "anon_overlap")}
        return sample

    def mac_metrics(self) -> dict:
        cores = int(self.execute("sysctl", "-n", "hw.ncpu").strip())
        total = int(self.execute("sysctl", "-n", "hw.memsize").strip())
        size, pages = parse_vm_stat(self.execute("vm_stat"))
        free = sum(pages.get(name, 0) for name in ("Pages free", "Pages inactive", "Pages speculative")) * size
        swap_total, swap_used = parse_swapusage(self.execute("sysctl", "-n", "vm.swapusage"))
        ci_cpu = ci_mem = plurx_cpu = plurx_mem = all_cpu = 0.0
        for runner, procs in self._mac_trees().items():
            for _, cpu, rss in procs:
                ci_cpu += cpu
                ci_mem += rss
        for line in self.execute("ps", "-A", "-o", "%cpu=,rss=,comm=").splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3:
                all_cpu += float(parts[0]) / 100
                if "plurxd" in parts[2]:
                    plurx_cpu += float(parts[0]) / 100
                    plurx_mem += int(parts[1]) * 1024
        used = total - free
        return {
            "cpu_cores": cores, "cpu_busy": round(all_cpu, 3),
            "cpu_used": {"ci": round(ci_cpu, 3), "plurx": round(plurx_cpu, 3),
                         "other": round(max(0.0, all_cpu - ci_cpu - plurx_cpu), 3)},
            "mem_total": total,
            "mem_used": {"ci": int(ci_mem), "plurx": int(plurx_mem), "other": int(max(0, used - ci_mem - plurx_mem))},
            "swap_total": swap_total, "swap_used": swap_used, "disks": self.disks(), "gpus": [],
        }

    def _mac_trees(self, roots: dict | None = None) -> dict:
        """Each launchd/standby runner's process tree: [(pid, cores, rss bytes)]. `roots`, when given, is
        filled with each runner's own processes (those its `match` names) from the same listing."""
        rows = []
        for line in self.execute("ps", "-A", "-o", "pid=,ppid=,%cpu=,rss=,command=").splitlines():
            parts = line.split(None, 4)
            if len(parts) == 5:
                rows.append((int(parts[0]), int(parts[1]), float(parts[2]) / 100, int(parts[3]) * 1024, parts[4]))
        self.mac_rows = rows
        children = {}
        for pid, ppid, *_ in rows:
            children.setdefault(ppid, []).append(pid)
        by_pid = {row[0]: row for row in rows}
        trees = {}
        for runner in self.config.get("runners", []):
            match = runner.get("match")
            if runner.get("kind") not in ("launchd", "standby") or not match:
                continue
            own = [row[0] for row in rows if match in row[4]]
            if roots is not None:
                roots[runner["name"]] = set(own)
            seen, stack = set(), list(own)
            while stack:
                pid = stack.pop()
                if pid not in seen:
                    seen.add(pid)
                    stack.extend(children.get(pid, []))
            trees[runner["name"]] = [(pid, by_pid[pid][2], by_pid[pid][3]) for pid in seen if pid in by_pid]
        return trees

    def standby_readiness(self, runner: dict, paused: bool) -> dict | None:
        """Prove a parked standby through its live, locally owned controller."""
        if paused or not self.is_mac or not runner.get("uuid") or self.mac_rows is None:
            return None
        try:
            plist = Path(runner["controller_plist"])
            config_path = Path(runner["standby_config"])
            plist_stat = plist.lstat()
            try:
                info = plistlib.loads(plist.read_bytes())
            except Exception:
                return None
            if not isinstance(info, dict):
                return None
            args = info.get("ProgramArguments")
            if (info.get("Label") != "tv.plurx.apple-standby" or not isinstance(args, list)
                    or len(args) not in (3, 4) or any(not isinstance(arg, str) or not arg
                    or "\x00" in arg or "\n" in arg for arg in args)
                    or args[-2:] != ["--config", str(config_path)]):
                return None
            script = Path(args[-3])
            if script.name != "plurx-apple-standby":
                return None
            if plist.parent.name == "LaunchAgents":
                owner = plist_stat.st_uid
                domain = f"gui/{owner}"
            elif plist.parent.name == "LaunchDaemons" and plist_stat.st_uid == 0:
                owner = pwd.getpwnam(info["UserName"]).pw_uid if info.get("UserName") else 0
                domain = "system"
            else:
                return None
            files = [plist, config_path, script]
            if len(args) == 4:
                files.append(Path(args[0]))
            identities = []
            for path in files:
                status = path.lstat()
                if (not path.is_absolute() or not stat.S_ISREG(status.st_mode)
                        or status.st_uid not in (0, owner) or status.st_mode & 0o022):
                    return None
                identities.append((status.st_dev, status.st_ino, status.st_mtime_ns,
                                   status.st_size, status.st_uid, status.st_mode))
            config = json.loads(config_path.read_text())
            if (not isinstance(config, dict) or not isinstance(config.get("pause_marker"), str)
                    or config["pause_marker"] != runner.get("pause_marker")
                    or Path(config["pause_marker"]).exists()):
                return None
            expected = config.get("probe_expected_stdout")
            timeout = config.get("probe_timeout_seconds")
            command = config.get("runner_command")
            if (not isinstance(expected, str) or not expected or len(expected.encode()) > 4096
                    or type(timeout) is not int or not 1 <= timeout <= 20
                    or not isinstance(command, list) or not command
                    or any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in command)
                    or len(command) < 2 or command[1] != "daemon"
                    or not Path(command[0]).name.startswith("forgejo-runner")):
                return None
            runner_config = flag_value(command, "--config") or flag_value(command, "-c")
            directory = config.get("runner_directory")
            if (not runner_config or not Path(runner_config).is_absolute()
                    or not isinstance(directory, str) or not Path(directory).is_absolute()):
                return None
            identity = dot_runner(Path(directory)).get("uuid") or config_yaml_uuid(Path(runner_config))
            if identity != runner["uuid"] or any("forgejo-runner" in row[4] and "daemon" in row[4]
                                              and runner_config in row[4] for row in self.mac_rows):
                return None
            service = f"{domain}/tv.plurx.apple-standby"
            loaded = self.execute("launchctl", "print", service, timeout=5)
            pid = re.search(r"(?m)^\s*pid = ([1-9][0-9]*)\s*$", loaded)
            arguments = re.search(r"(?ms)^\s*arguments = \{\n(.*?)^\s*\}", loaded)
            path = re.search(r"(?m)^\s*path = (.+)$", loaded)
            if (not pid or not arguments or not path or path[1].strip() != str(plist)
                    or not re.search(r"(?m)^\s*state = running\s*$", loaded)
                    or [line.strip() for line in arguments[1].splitlines() if line.strip()] != args):
                return None
            pid = int(pid[1])
            process = next((row for row in self.mac_rows if row[0] == pid), None)
            if not process or shlex.split(process[4])[-3:] != args[-3:]:
                return None
            elapsed = self.execute("ps", "-p", str(pid), "-o", "etime=", timeout=5).strip()
            match = re.fullmatch(r"(?:(\d+)-)?(?:(\d+):)?(\d{1,2}):(\d{2})", elapsed)
            if not match:
                return None
            days, hours, minutes, seconds = (int(value or 0) for value in match.groups())
            # etime is rounded down: use the earliest possible start, without
            # assuming timezone or accepting an ambiguous post-start edit.
            earliest_start = time.time() - (days * 86400 + hours * 3600 + minutes * 60 + seconds) - 1
            if any(identity[2] / 1e9 > earliest_start for identity in identities):
                return None
            key = (pid, tuple(identities))
            cached = self.standby_probes.get(runner["uuid"])
            now = time.monotonic()
            if cached and cached["key"] == key and 0 <= now - cached["at"] < STANDBY_PROBE_SECONDS:
                return cached["proof"]
            proof = None
            try:
                if self.execute(*args, "--probe", timeout=timeout + 2) == "primary available\n":
                    proof = {"checked": int(time.time()), "controller_pid": pid,
                             "controller_running": True, "primary_healthy": True, "daemon_absent": True}
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                pass  # Do not expose argv, probe output or private config in reports.
            self.standby_probes[runner["uuid"]] = {"key": key, "at": time.monotonic(), "proof": proof}
            return proof
        except (KeyError, ValueError, TypeError, OSError, RuntimeError, subprocess.TimeoutExpired):
            return None

    def _limactl(self, runner: dict) -> list:
        """limactl for the VM's owner: a root agent runs it as that user, since
        Lima keeps its VMs under the user's ~/.lima."""
        limactl = runner.get("limactl") or shutil.which("limactl") or "/opt/homebrew/bin/limactl"
        user = runner.get("user")
        if user and os.geteuid() == 0:
            return ["sudo", "-n", "-H", "-u", user, limactl]  # -H: Lima lives in the user's ~/.lima
        return [limactl]

    def _lima_list(self, runner: dict, fresh: bool = False) -> dict:
        """{"at", "rows", "error"}: `limactl list --json` for this runner's VM owner, at most LIMA_SECONDS old.

        One listing serves the report and the holds of a cycle. A listing that failed has no rows and says why:
        it names no VM as running, and none as stopped."""
        command = tuple(self._limactl(runner))
        cached = self.lima.get(command)
        now = time.monotonic()
        if cached and not fresh and 0 <= now - cached["at"] < LIMA_SECONDS:
            return cached
        try:
            rows = [json.loads(line) for line in self.execute(*command, "list", "--json").splitlines()
                    if line.strip()]
            if any(not isinstance(row, dict) for row in rows):
                raise ValueError("invalid Lima listing")
            found = {"at": now, "rows": rows, "error": ""}
        except (RuntimeError, ValueError, subprocess.TimeoutExpired, OSError) as failure:
            found = {"at": now, "rows": [], "error": str(failure)[:120] or type(failure).__name__}
        self.lima[command] = found
        return found

    def _lima_vm(self, runner: dict, fresh: bool = False):
        """(the VM's row in a successful listing or None, why the listing failed or "")."""
        listing = self._lima_list(runner, fresh)
        return next((row for row in listing["rows"] if row.get("name") == runner["vm"]), None), listing["error"]

    def _guest_unit(self, runner: dict) -> tuple:
        """(the runner unit inside this Lima VM, "") or (None, why it is not known).

        The config's `unit` when it names one. Otherwise the one service unit file of the guest whose ExecStart
        is a forgejo-runner binary run as `daemon`: its name does not follow from the runner's. Found once and
        kept; while the VM is down, or none or several units fit, it is asked again every EXECUTION_RETRY
        seconds, and the reason says which."""
        if runner.get("unit"):
            return runner["unit"], ""
        vm = runner["vm"]
        if vm in self.guest_units:
            return self.guest_units[vm], ""
        row, error = self._lima_vm(runner)
        if error:
            return None, f"limactl could not list its VM ({error})"
        if not row or row.get("status") != "Running":
            return None, f"its Lima VM {vm} is not running, so its runner unit cannot be looked up"
        missed = self.guest_unit_misses.get(vm)
        now = time.monotonic()
        if missed and 0 <= now - missed[0] < EXECUTION_RETRY:
            return None, missed[1]
        try:
            out = self.execute(*self._guest(runner), "sh", "-c", UNIT_PROBE, "ci-fleet-units", timeout=10)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as failure:
            why = f"the guest of Lima VM {vm} could not be asked for its runner unit ({failure})"[:200]
            self.guest_unit_misses[vm] = (now, why)
            return None, why
        units = set()
        for block in out.split("\n\n"):
            props = dict(line.partition("=")[::2] for line in block.splitlines())
            start = props.get("ExecStart", "")
            if props.get("Id") and RUNNER_EXEC.search(start) and RUNNER_DAEMON.search(start):
                units.add(props["Id"])  # an alias shows its unit's own Id: one unit, listed once
        if len(units) == 1:
            self.guest_units[vm] = units.pop()
            self.guest_unit_misses.pop(vm, None)
            return self.guest_units[vm], ""
        hint = "name it as `unit` in the agent config"
        why = (f"no service in Lima VM {vm} runs `forgejo-runner daemon`; {hint}" if not units else
               f"{len(units)} services in Lima VM {vm} run `forgejo-runner daemon` ({', '.join(sorted(units))}); "
               f"{hint}")[:300]
        self.guest_unit_misses[vm] = (now, why)
        return None, why

    def disks(self) -> list[dict]:
        out = []
        fraction = float(self.config.get("reserve_fraction", 0.2))
        for path in self.config.get("disks", ["/"]):
            try:
                usage = shutil.disk_usage(path)
            except OSError:
                continue
            reserve = min(max(int(usage.total * fraction), 10 << 30), usage.total // 4)
            out.append({"path": path, "total": usage.total, "used": usage.used, "free": usage.free,
                        "reserve": int(self.config.get("reserve_bytes", reserve))})
        return out

    def gpus(self) -> list[dict]:
        if not shutil.which("nvidia-smi"):
            return []
        try:
            text = self.execute("nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total",
                                "--format=csv,noheader,nounits", timeout=5)
        except (RuntimeError, subprocess.TimeoutExpired):
            return []
        gpus = []
        for line in text.splitlines():
            name, util, used, total = (part.strip() for part in line.split(","))
            gpus.append({"name": name, "util": int(util), "mem_used": int(used) << 20, "mem_total": int(total) << 20})
        return gpus

    def incus_vms(self) -> list[dict]:
        if time.monotonic() - self.incus["at"] < INCUS_SECONDS:
            return self.incus["vms"]
        project = self.config["incus_project"]
        incus_runners = [r for r in self.config.get("runners", []) if r.get("kind") == "incus"]
        managed = {r["vm"]: r for r in incus_runners}
        previous = {vm["name"]: vm for vm in self.incus["vms"]}
        now = time.monotonic()
        vms, reservations = [], []
        try:
            listing = json.loads(self.execute("incus", "list", "--project", project, "--format", "json"))
            if not isinstance(listing, list) or any(
                not isinstance(row, dict) or not isinstance(row.get("name"), str)
                or not isinstance(row.get("status"), str)
                or not isinstance(row.get("expanded_config", {}), dict) for row in listing
            ):
                raise ValueError("invalid Incus instance listing")
        except (RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            # Keep the last listing; a failed `incus list` is not every VM vanishing.
            self.incus["error"] = str(error)[:200]
            return self.incus["vms"]
        sampled_at = int(time.time())
        for instance in listing:
            if instance["name"] not in managed:
                continue
            state = instance.get("state") or {}
            paused = (self.watchdog_paused / instance["name"]).exists() or Path(
                self.config.get('watchdog_maintenance','/var/lib/plurx-runner-watchdog/maintenance.json')).exists()
            # The controls go through the runner watchdog; a VM it does not list
            # (found only by cluster placement, cifleet/discover.py) gets none.
            watched = managed[instance["name"]].get("watchdog", True)
            controls = ["start_vm"] if instance["status"] == "Stopped" and not paused and watched else []
            cpu_ns = (state.get("cpu") or {}).get("usage")
            before = previous.get(instance["name"], {})
            cores = None
            if cpu_ns is not None and before.get("cpu_ns") is not None and now > before.get("at", now):
                cores = round(max(0, cpu_ns - before["cpu_ns"]) / 1e9 / (now - before["at"]), 3)
            rss = qemu_rss(instance["name"]) if instance["status"] == "Running" else 0
            vms.append({"name": instance["name"], "status": instance["status"], "cpu_ns": cpu_ns, "at": now,
                        "cpu": cores, "host_rss": rss,
                        "memory_limit": instance.get("expanded_config", {}).get("limits.memory"),
                        "memory_bytes": (state.get("memory") or {}).get("usage"),
                        "autostart": instance.get("expanded_config", {}).get("boot.autostart") != "false",
                        "paused": paused, "controls": controls})
            runner = managed[instance["name"]]
            if runner.get("watchdog") is False and sum(
                other["vm"] == runner["vm"] or other["name"] == runner["name"] for other in incus_runners
            ) == 1:
                expanded = instance.get("expanded_config", {})
                reservations.append({
                    "runner": runner["name"], "runner_uuid": runner.get("uuid"),
                    "project": project, "vm": instance["name"],
                    "location": instance.get("location"), "uuid": expanded.get("volatile.uuid"),
                    "type": instance.get("type"), "sampled_at": sampled_at,
                    "memory_limit": expanded.get("limits.memory"), "cpu_limit": expanded.get("limits.cpu"),
                    "status": instance["status"], "host_rss": rss,
                })
        self.incus = {"at": time.monotonic(), "vms": vms, "reservations": reservations, "error": ""}
        return vms

    def runner_report(self, runner: dict) -> dict:
        kind = runner.get("kind", "systemd")
        report = {"name": runner["name"], "kind": kind, "capacity": runner.get("capacity", 1), "controls": []}
        if runner.get("uuid"):
            report["uuid"] = runner["uuid"]
        if kind == "systemd":
            try:
                state = self.execute("systemctl", "show", runner["unit"], "-p", "ActiveState", "--value").strip()
            except (RuntimeError, subprocess.TimeoutExpired):
                state = "unknown"
            own = self._own_marker(runner)
            paused = (self.paused_dir / runner["name"]).exists() and not own
            report["draining"] = self._draining(runner) and not own
            if own:  # the agent's own reconfiguration, never shown as a pause
                report["reconfiguring"] = True
            if self.restart_pending.get(runner["name"]):
                report["restart_pending"] = self.restart_pending[runner["name"]]
            if report["draining"] and (self._read_marker(runner) or {}).get("stop_issued"):
                report["intake_closed"] = True  # told to stop: it finishes its job and takes no other
            group = find_cgroup(self.root, runner["unit"])
            self._note_children(runner, group)
            usage = self.cgroups.read(group)
            if usage is not None:
                capped = slice_cap(self.root, group)
                if capped:
                    usage["slice"] = capped
            report.update(state=state, paused=paused, usage=usage)
            report["controls"] = ["resume"] if paused else ["drain"]
            if runner["name"] in self.shutdown:
                report["shutdown"] = self.shutdown[runner["name"]]
            if state != "active" and not paused:
                report["offline_reason"] = f"unit {state}" + (" (agent reconfiguring it)" if own else "")
            since = self._waiting_turn(runner["unit"]) if state == "activating" and not paused else None
            if paused or state in ("active", "inactive", "failed"):
                self.turn_since.pop(runner["name"], None)
            if since is not None:
                # From the first wait, not this start's: a wait that systemd cuts short and starts again
                # (Restart=, a TimeoutStartSec) would otherwise look new for ever.
                since = self.turn_since[runner["name"]] = min(since, self.turn_since.get(runner["name"], since))
                report["waiting_turn"] = since
                report["offline_reason"] = "waiting for the host's VMs to finish, then it starts"
        elif kind == "incus":
            vm = next((v for v in self.incus["vms"] if v["name"] == runner["vm"]), None)
            paused = (self.watchdog_paused / runner["vm"]).exists()
            report["vm"] = runner["vm"]
            report["paused"] = paused
            report["draining"] = self._draining(runner)
            if vm is None:
                report["offline_reason"] = "VM not found"
            elif vm["status"] != "Running":
                report["offline_reason"] = f"VM {vm['status'].lower()}" + self._deferred(runner["vm"])
            report["controls"] = ["resume"] if paused else (["drain"] if vm and vm["status"] == "Running" else [])
            if not runner.get("watchdog", True):
                report["controls"] = []
            guest = self.guest_memory.get(runner["vm"])
            if vm and vm["status"] == "Running" and guest and time.time() - guest["at"] <= GUEST_MEMORY_FRESH:
                # The collector credits a runner's usage to the task placed on it. Incus's own
                # state figure counts the guest's page cache, so it is kept only as a reference.
                report["usage"] = {"cpu": vm.get("cpu"), "rss": guest["used"], "working_set": guest["used"],
                                   "mem_cap": guest["total"] or None, "guest_used_bytes": guest["used"],
                                   "guest_total_bytes": guest["total"], "host_state_bytes": vm.get("memory_bytes"),
                                   "at": int(guest["at"]), "age": round(time.time() - guest["at"], 1),
                                   "source": "incus_guest"}
        elif kind == "launchd":
            held = self._marker_path(runner).exists()
            paused = False
            if self.lock.acquire(blocking=False):
                try:
                    disabled = self._launchd_disabled(runner)
                    held = self._marker_path(runner).exists() or disabled
                    paused = disabled and self._launchd_unloaded(runner)
                finally:
                    self.lock.release()
            report["paused"] = paused
            report["launchd_intake_closed"] = paused
            report["draining"] = held and not paused
            # Drain is offered only where a stop lets the runner finish its job. The collector passes a launchd
            # drain on only with this word: an agent from before it offered one that could cut a job.
            graceful = not held and self._launchd_graceful(runner)[0]
            if graceful:
                report["launchd_graceful_stop"] = True
            report["controls"] = ["resume"] if held else (["drain"] if graceful else [])
        elif kind == "standby":
            # A standby controller from before plurx 9b3593054 has no pause marker:
            # it is reported, but offers no Drain or Resume until it is reinstalled.
            paused = bool(runner.get("pause_marker")) and Path(runner["pause_marker"]).exists()
            report["paused"] = paused
            report["controls"] = (["resume"] if paused else ["drain"]) if runner.get("pause_marker") else []
        elif kind == "lima":
            vm, error = self._lima_vm(runner)
            # The runner unit inside the VM is paused through the agent's marker, as a host-mode unit is. The VM
            # itself has no control: nothing here stops or starts it.
            paused = self._marker_path(runner).exists()
            report["paused"] = paused
            report["draining"] = self._draining(runner)
            report["controls"] = ["resume"] if paused else (
                ["drain"] if vm and vm.get("status") == "Running" and self._guest_unit(runner)[0] else [])
            if error:
                report["offline_reason"] = f"limactl failed: {error}"
            elif not vm or vm.get("status") != "Running":
                report["offline_reason"] = f"Lima VM {(vm or {}).get('status', 'missing').lower()}"
            if vm and type(vm.get("memory")) is int and vm["memory"] > 0:
                # The VM's configured size is a hypervisor ceiling on every job it runs: the runner's bound,
                # reported whether or not the VM is up (a stopped VM's runner can come back). It is a
                # configuration fact, kept apart from `usage`, which holds measurements only.
                report["vm_bound"] = {"memory_bytes": vm["memory"],
                                      "cpus": vm["cpus"] if type(vm.get("cpus")) is int and vm["cpus"] > 0 else None}
        if self.is_mac and kind in ("launchd", "standby"):
            procs = self._mac_trees().get(runner["name"], [])
            report["usage"] = {"cpu": round(sum(p[1] for p in procs), 3), "rss": sum(p[2] for p in procs),
                               "pids": len(procs)}
            if kind == "standby":
                report["standby_ready"] = self.standby_readiness(runner, bool(report.get("paused")))
        if runner["name"] in self.disk:
            # The disk hold's last reading, whatever kind it measured (host systemd units, Incus guests).
            report["disk_reserve"] = dict(self.disk[runner["name"]])
        if runner["name"] in self.tier:
            report["tier_hold"] = dict(self.tier[runner["name"]])
        report["hygiene"] = self.hygiene(runner)
        execution = self._execution(runner)
        if execution:
            report["execution"] = execution
        if report.get("paused"):
            report["paused_by"] = self._paused_by(runner)
            # A marker written on the host (the agent's own disk or tier hold) has no journal action, so the
            # marker is the only place its reason and time are kept.
            detail = self._read_marker(runner) or {}
            if self._hold_of(detail):
                report["paused_hold"] = detail["hold"]
            if isinstance(detail.get("reason"), str) and detail["reason"].strip():
                report["paused_reason"] = clean_text(detail["reason"])
            if type(detail.get("at")) is int:
                report["paused_at"] = detail["at"]
        if self.config.get("role", "host") != "host":
            # A guest reports usage only; the host agent owns pause and controls.
            for key in ("controls", "paused", "draining", "paused_by", "paused_reason", "paused_at", "paused_hold",
                        "disk_reserve", "tier_hold"):
                report.pop(key, None)
        return report

    def _execution(self, runner: dict) -> dict | None:
        """How this runner executes each of its labels (docs/RUNNER_LABELS.md), read from its own files.

        Facts only: the collector compares them with the label matrix. Re-read every EXECUTION_EVERY
        seconds, since a runner's configuration changes only when someone reinstalls it.
        """
        kind = runner.get("kind", "systemd")
        if kind not in ("systemd", "launchd"):
            return None  # a VM's runner is reported by the agent inside the guest
        cached = self.executions.get(runner["name"])
        now = time.monotonic()
        if cached and now - cached[0] < (EXECUTION_EVERY if cached[1] else EXECUTION_RETRY):
            return cached[1]
        work, path = runner.get("work"), runner.get("config")
        found = None
        try:
            named = bool(path)
            if kind == "systemd":
                props = dict(line.partition("=")[::2] for line in self.execute(
                    "systemctl", "show", runner["unit"], "-p", "ExecStart", "-p", "WorkingDirectory").splitlines())
                work = work or props.get("WorkingDirectory")
                start = props.get("ExecStart", "")
                path = runner_config.exec_config_path(start, props.get("WorkingDirectory", ""))
                named = bool(path) or bool(re.search(r"\s(-c|--config)[\s=]", start.partition("daemon")[2]))
            text = None
            readable = not named  # a runner started without a config file uses its registration alone
            if path and Path(path).is_absolute() and Path(path).is_file() and Path(path).stat().st_size <= EXECUTION_BYTES:
                text, readable = Path(path).read_text(errors="replace"), True
            if readable:  # a config that is named but cannot be read is not replaced by a guess
                found = runner_config.execution(text, registration_labels(Path(work)) if work else [])
            if found is not None and not self.is_mac:
                found["docker"] = DOCKER_SOCKET.is_socket()
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            found = None
        self.executions[runner["name"]] = (now, found)
        return found

    def _paused_by(self, runner: dict) -> str | None:
        marker = self._marker_path(runner)
        try:
            return json.loads(marker.read_text()).get("actor") if marker else None
        except (OSError, ValueError):
            return None

    def _draining(self, runner: dict) -> bool | None:
        """None: there is a pause marker, but it does not say whether the drain is over."""
        detail = self._read_marker(runner)
        if detail is None:
            return False
        if detail.get("state") not in ("draining", "stopped"):
            return None
        return detail.get("state") == "draining" or self._unverified_guest_stop(runner, detail)

    @staticmethod
    def _unverified_guest_stop(runner: dict, detail: dict) -> bool:
        # Older agents recorded the stop request itself as completion.
        return (runner.get("kind") in GUEST_KINDS and detail.get("state") == "stopped"
                and detail.get("guest_stop_verified") is not True)

    def _deferred(self, vm: str) -> str:
        state = self._json(self.config.get("watchdog_state", "/var/lib/plurx-runner-watchdog/state.json")) or {}
        for entry in (state.get("last_run") or {}).get("deferred", []):
            if entry.startswith(vm + ":"):
                return " — watchdog: " + entry.split(":", 1)[1].strip()
        return ""

    def _launchd_disabled(self, runner) -> bool:
        return self._launchd_flag(runner) is True

    def _launchd_flag(self, runner):
        """Whether launchd has the runner's job disabled; None when launchd cannot be asked."""
        try:
            text = self.execute("launchctl", "print-disabled", runner.get("domain", "system"))
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return None
        return re.search(r'"%s" => (true|disabled)' % re.escape(runner["label"]), text) is not None

    def _launchd_unloaded(self, runner: dict) -> bool:
        label = runner["label"]
        service = f"{runner.get('domain', 'system')}/{label}"
        try:
            result = self.execute("launchctl", "print", service, check=False)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return False
        return result.startswith(f'exit 113: Bad request.\nCould not find service "{label}" in domain ')

    def hygiene(self, runner: dict) -> dict:
        out = {}
        for key in ("work", "cache"):
            path = runner.get(key)
            if path:
                out[key + "_bytes"] = self.sizes.get(path)
        default = "/var/db/plurx-ci-janitor/last-run.json" if self.is_mac else "/var/lib/plurx-ci-janitor/last-run.json"
        states = janitor_states(self.config)
        uuid, name = runner.get("uuid"), runner.get("name")
        if "janitor_state" in runner:
            path = validate_janitor_path(runner["janitor_state"], "runner.janitor_state")
        elif isinstance(uuid, str) and uuid in states:
            path = states[uuid]
        elif isinstance(name, str) and name in states:
            path = states[name]
        else:
            path = self.config.get("janitor_state", default)
        out["janitor_path"] = path
        try:
            janitor = json.loads(Path(path).read_text())
            if isinstance(janitor, dict):
                out["janitor"] = janitor
            else:
                out["janitor_error"] = "invalid receipt"
        except FileNotFoundError:
            out["janitor_error"] = "missing receipt"
        except OSError:
            out["janitor_error"] = "unreadable receipt"
        except (ValueError, UnicodeError):
            out["janitor_error"] = "invalid receipt"
        return out

    def measure_sizes(self) -> None:
        """`du` the runners' work and cache directories, off the report loop."""
        while True:
            deferred = False
            for runner in self.config.get("runners", []):
                for key in ("work", "cache"):
                    path = runner.get(key)
                    if not path:
                        continue
                    if time.time() < self.du_skip.get(path, 0):
                        continue
                    with self.probe_budget.optional() as admitted:
                        if not admitted:
                            deferred = True
                            continue
                        try:
                            self.sizes[path] = int(self.execute("du", "-sk", path, timeout=DU_TIMEOUT).split()[0]) * 1024
                        except subprocess.TimeoutExpired:
                            self.sizes[path] = None
                            self.du_skip[path] = time.time() + DU_BACKOFF
                        except (RuntimeError, ValueError, IndexError):
                            self.sizes[path] = None
            time.sleep(INTERVAL if deferred else DU_SECONDS)

    # -- controls --------------------------------------------------------------
    def perform(self, command: dict) -> dict:
        action, target = command.get("action"), command.get("target")
        if 'protocol_version' in command or command.get('transport') == 'guarded_v2':
            return {'id':command.get('id'),'action':action,'target':target,
                    'result':'failed: v2 commands require the durable owner executor'}
        if self.config.get("role", "host") != "host":
            return {"id": command.get("id"), "action": action, "target": target, "actor": command.get("actor"),
                    "result": "failed: a guest agent carries out no controls"}
        uuid = command.get("uuid")
        runner = next((r for r in self.config.get("runners", []) if r["name"] == target or r.get("vm") == target
                       or (uuid and r.get("uuid") == uuid)), None)
        result = {"id": command.get("id"), "action": action, "target": target,
                  "actor": command.get("actor"), "reason": command.get("reason")}
        try:
            if runner is None:
                raise ValueError("not managed by this agent")
            with self._intent_guard(runner,action):
                with (self._exclusive(runner, wait=True)
                      if runner.get("kind", "systemd") in ("systemd", "launchd", *GUEST_KINDS)
                      else contextlib.nullcontext()):
                    result["result"] = self._perform(action, runner, command)
        except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            result["result"] = f"failed: {error}"[:300]
        return result

    def _intent_guard(self,runner,action):
        if getattr(self.guarded,'contract_version',2)==3:
            return self.guarded.native_resource_intent(runner['name'],action)
        if self.guarded is not None and runner.get('kind') == 'incus':
            return self.guarded.journal.resource_intent(runner['vm'],action)
        return contextlib.nullcontext()

    def _marker(self, path: Path, command: dict, state: str = "draining", **unit) -> None:
        write_marker(path, {"actor": command.get("actor"), "reason": command.get("reason"),
                            "at": int(time.time()), "state": state, **unit})

    @staticmethod
    def _marker_unit(runner: dict) -> dict:
        """A template instance that is down, after a reboot say, may be known by its marker alone (discover).
        A Lima runner's marker names the guest unit that is stopped, under a key discovery does not read: the
        unit is found by a look into the guest, which may not find it again (_lima_unit)."""
        if runner.get("kind") == "lima":
            return {"guest_unit": runner["unit"]} if runner.get("unit") else {}
        return {"unit": runner["unit"]} if runner.get("kind", "systemd") == "systemd" and runner.get("unit") else {}

    def _lima_unit(self, runner: dict, detail) -> tuple:
        """(the guest unit to act on, "") or (None, why): the one the runner's pause marker names when it names
        one, so what a pause stopped can be started again after an agent restart even where a new look into the
        guest finds no unit or several; else the config's or the one found (_guest_unit)."""
        recorded = detail.get("guest_unit") if isinstance(detail, dict) else None
        if isinstance(recorded, str) and GUEST_UNIT.fullmatch(recorded):
            return recorded, ""
        return self._guest_unit(runner)

    def _marker_path(self, runner: dict) -> Path | None:
        kind = runner.get("kind", "systemd")
        if kind == "incus":
            return self.watchdog_paused / runner["vm"]
        if kind in ("systemd", "launchd", "lima"):
            return self.paused_dir / runner["name"]
        if kind == "standby":
            return Path(runner["pause_marker"]) if runner.get("pause_marker") else None
        return None

    def _perform(self, action: str, runner: dict, command: dict) -> str:
        """Drain marks first, then stops without cutting a job (see progress_drains).

        The marker keeps the watchdog from restarting the runner. Only a stop makes
        forgejo-runner close its intake, and a stop cancels a job that outlasts the
        runner's shutdown_timeout. So a host-mode runner is stopped at once when that
        covers any job it can hold (_stop_cuts), and it finishes its job on the way
        out; any other runner is stopped once it has no job.
        """
        kind = runner.get("kind", "systemd")
        watchdog = self.config.get("watchdog", "/usr/local/sbin/plurx-runner-watchdog")
        marker = self._marker_path(runner)
        if action == "drain" and kind == "launchd":
            graceful, why = self._launchd_graceful(runner, fresh=True)
            if not graceful:  # a stop would cut a job taken meanwhile: launchd kills what does not exit in time
                raise ValueError(f"launchd runner owner cannot verify that intake has stopped: {why}")
        if kind == "lima" and action in ("drain", "resume"):
            row, error = self._lima_vm(runner, fresh=True)
            if error:
                raise RuntimeError(f"limactl could not list its VM ({error})")
            if not row or row.get("status") != "Running":
                if action == "drain":
                    raise ValueError("cannot drain: its Lima VM is not running, so its runner takes no job")
                if row is None or row.get("status") != "Stopped":
                    # Broken, missing or a status this agent does not know: its runner may be up or down. The
                    # marker stays, and Resume with it, until Lima says which.
                    said = f"reported as {clean_text(str(row.get('status')), 40)}" if row else "missing from the listing"
                    raise ValueError(f"cannot resume: its Lima VM is {said}, neither running nor stopped, so "
                                     "nothing was started and the pause marker stays")
                # The drain stopped only the runner unit, which starts with its VM: with the VM down the marker
                # is all there is to undo. The VM is not started here.
                marker.unlink(missing_ok=True)
                return "resumed: its Lima VM is not running; the runner unit starts with the VM"
            unit, why = self._lima_unit(runner, self._read_marker(runner) if action == "resume" else None)
            if unit is None:
                raise ValueError(f"cannot {action}: {why}")
            runner = dict(runner, unit=unit)
        if action == "drain" and kind in ("systemd", "launchd", *GUEST_KINDS):
            self._marker(marker, command, **self._marker_unit(runner))
            self.progress_drains()
            now = self._read_marker(runner) or {}
            if now.get("error"):
                return f"draining: marker written at {marker}; not stopped yet, retried: {now['error']}"[:300]
            if now.get("open"):
                return (f"draining: marker written at {marker}; the runner stops once it is seen idle and can take "
                        f"another job until then: {now['open']}")[:300]
            closed = " and takes no more" if kind in ("systemd", "launchd") and now.get("stop_issued") else ""
            return f"draining: marker written at {marker}; the runner stops once its current job is done{closed}"
        if action == "resume" and kind in ("systemd", "launchd", *GUEST_KINDS):
            if kind == "lima":
                # As for an Incus runner whose VM is up: the unit inside is started, and the marker goes only then.
                guest = self._guest(runner)
                checked = self._start_conditions(guest, runner["unit"])
                if checked.startswith("held:"):
                    return checked
                self.execute(*guest, "systemctl", "start", "--no-block", runner["unit"])
                marker.unlink(missing_ok=True)
                return checked
            if kind == "incus":
                # Resume undoes what the drain did. A drain stops only the runner unit inside
                # the VM, so a running VM gets its unit started the same way. The watchdog
                # is for a stopped VM (boot headroom, backoff); it skips any VM with
                # boot.autostart=false as maintenance, which would leave a drained runner off.
                # The marker goes only once the unit is started: a failed query or start
                # keeps the runner drained, so Resume stays offered for a retry.
                project = self.config["incus_project"]
                instance = json.loads(self.execute(
                    "incus", "query", f"/1.0/instances/{runner['vm']}?project={project}"))
                if not isinstance(instance, dict):
                    raise ValueError("incus returned no instance object")
                if instance.get("status") == "Running":
                    guest = ("incus", "exec", "--project", project, runner["vm"], "--")
                    checked = self._start_conditions(guest, runner["unit"])
                    if checked.startswith("held:"):
                        return checked
                    self.execute(*guest, "systemctl", "start", "--no-block", runner["unit"])
                    marker.unlink(missing_ok=True)
                    return checked
                marker.unlink(missing_ok=True)  # the watchdog defers a VM that still has one
                receipt = self.execute(watchdog, "--vm", runner["vm"], timeout=180, check=False).strip()
                # A stopped guest cannot evaluate its unit's conditions: systemd applies them at boot.
                return ("boot requested; the runner unit's start conditions apply when the VM boots: "
                        + receipt[-220:])
            if kind == "systemd":
                checked = self._start_conditions((), runner["unit"])
                if checked.startswith("held:"):
                    return checked
                marker.unlink(missing_ok=True)
                self.execute("systemctl", "start", "--no-block", runner["unit"])
                return checked
            detail = self._read_marker(runner) or {}
            if detail.get("state") == "draining" and detail.get("stop_issued") and not self._launchd_unloaded(runner):
                # A bootout under way would unload it again after a start now. The marker becomes this person's
                # and says what is owed: the drain starts the runner as soon as launchd has let go of it
                # (_progress_launchd_drain). It is no longer the agent's hold, so a closed tier reads it as that
                # person's override (_hold_tier) and does not pause the runner again.
                kept = {key: value for key, value in detail.items() if key not in ("hold", "tier", "path", "error")}
                write_marker(marker, dict(kept, actor=command.get("actor"), reason=command.get("reason"),
                                          resume_pending=True))
                return ("resuming: it was told to stop and is finishing its job; it is started again as soon as "
                        "launchd has unloaded it")
            marker.unlink(missing_ok=True)
            self._launchd_start(runner)
            return "resumed"
        if kind == "incus" and action == "start_vm":
            return self.execute(watchdog, "--vm", runner["vm"], timeout=180, check=False).strip()[-300:]
        if kind == "standby" and marker is None:
            raise ValueError("this standby controller has no pause marker; reinstall it from plurx "
                             "deploy/apple-runner/install")
        if kind == "standby" and action == "drain":
            self._marker(marker, command, state="stopped", **self._marker_unit(runner))
            return "draining: the standby controller drains the backup and stops offering it"
        if kind == "standby" and action == "resume":
            marker.unlink(missing_ok=True)
            return "resumed: the standby controller offers the backup again during an outage"
        raise ValueError(f"{action} is not available for a {kind} runner")

    def _launchd_start(self, runner: dict) -> None:
        service = f"{runner.get('domain', 'system')}/{runner['label']}"
        self.execute("launchctl", "enable", service)
        try:
            self.execute("launchctl", "bootstrap", runner.get("domain", "system"), runner["plist"])
        except (RuntimeError, KeyError):
            pass  # already loaded
        self.execute("launchctl", "kickstart", service)

    def _start_conditions(self, prefix: tuple, unit: str) -> str:
        """The Resume receipt for a `systemctl start --no-block` of this unit, decided before it.

        A start whose Condition or Assert is unmet is skipped by systemd, and a `--no-block` start
        returns before that happens, so `is-active` straight after it proves nothing either way.
        `systemd-analyze condition --unit` evaluates the unit's own conditions now, without
        starting it. An unmet one is an operator hold (a disk hold, an exclusive-heavy path):
        Resume does not start the unit and keeps the drain marker, so the runner stays drained.
        systemd tests conditions only on the way from inactive to active, so a unit that is still
        up (a drain of a busy runner, cancelled) is not checked: its Resume cancels the drain.
        A check that cannot run (an older systemd) does not block the start; the receipt then
        says the start was only requested. The check reads the unit files on disk, so an edit not
        yet reloaded into systemd can differ from what systemd itself would test.
        """
        state = self.execute(*prefix, "systemctl", "show", unit, "-p", "ActiveState", "--value",
                             check=False).strip()
        if state in ("active", "activating", "reloading", "refreshing"):
            return f"resumed: {unit} is still {state}; the drain is cancelled"
        out = self.execute(*prefix, "env", "SYSTEMD_LOG_LEVEL=info", "systemd-analyze", "condition",
                           f"--unit={unit}", check=False)
        if not out.startswith("exit ") and state == "deactivating":
            return (f"resumed: start queued for {unit}; it is still stopping and starts again once its current "
                    "job is done")
        if not out.startswith("exit "):
            return f"resumed: start queued for {unit}; its start conditions are met"
        failed = [found.group(1) for found in (re.search(r": ((?:Condition|Assert)\w+=.*) failed\.$", line)
                                               for line in out.splitlines()) if found]
        # A failed triggering (`=|`) condition blocks nothing while another one of its group passes.
        unmet = [entry for entry in failed if "=|" not in entry] or failed
        if unmet or re.search(r"(?:^|: )(?:Conditions|Asserts) failed\.$", out, re.M):
            named = f"unmet {', '.join(unmet)}" if unmet else "its start conditions are unmet"
            return (f"held: {unit} not started, {named}; the runner stays drained: "
                    "clear that hold, then Resume")[:300]
        return (f"resumed: start requested for {unit}; its start conditions could not be checked "
                f"({out.strip()[:120]}), so systemd may still skip it")

    def _busy(self, runner: dict) -> bool:
        """Whether a host-mode runner has a job of its own: a child process, or a job container it started.

        Runners on one host share its Docker, and a container's name carries only its task, so the task is
        looked up in the runners' journals. A container is another runner's only when that runner logged the
        task and this one did not; one that nobody logged counts as this runner's. One that was
        made before this runner's process and never started is a leftover, not a job.
        """
        if runner.get("kind", "systemd") != "systemd":
            return False
        lines = self.execute("sh", "-c", WORK_PROBE, "ci-fleet-work", runner["unit"],
                             str(DOCKER_SOCKET)).split("\n")
        containers = [line for line in lines if line.startswith("task ")]
        if any(re.fullmatch(r"\d+(?: (?!git$).*)?", line) for line in lines):  # git may fetch what the job needs first
            self.worked_at[runner["name"]] = time.time()
        if any(line.strip() for line in lines if not line.startswith("task ")):
            return True
        if not containers:
            self.owners = {}
            return False
        # A container's owner never changes, and a drain asks every 2 s: the journal is read for a new one only,
        # from a day before the oldest of them was made, since a job makes some of its containers late.
        unit = self._unit_id(runner["unit"])
        made = {}  # (container name, when it was made as Docker writes it) -> (its state, when)
        for line in containers:
            name, state, when = (line[5:].split(" ", 2) + ["", ""])[:3]
            made[name, when] = state, container_made(when)
        known = self.owners
        owners = {key: known[key] for key in made if key in known}
        new = [key for key in made if key not in owners]
        if new:
            times = [made[key][1] for key in new]
            accepted = self._accepted_tasks(self._host_units(),
                                            JOURNAL_SINCE if None in times else f"@{int(min(times)) - 86400}")
            for key in new:
                logged = {other for other, tasks in accepted.items() if task_id_of(key[:1]) in tasks}
                if logged:
                    owners[key] = logged
        self.owners = owners
        ours = [key for key in made if unit in owners.get(key, (unit,))]
        started = self._started(unit) if any(made[key][0] == "created" for key in ours) else None
        for key in ours:
            state, when = made[key]
            # Never started, and made before this runner's process: left by an earlier one, whose jobs ended with it.
            if state != "created" or when is None or started is None or when + 1 >= started:
                self._saw_task(task_id_of(key[:1]))
                return True
        return False

    def _waiting_turn(self, unit: str) -> int | None:
        """Since when the unit's start has been held by `ci-fleet firecracker wait-turn` (its ExecStartPre, while the
        host's VMs finish); None when it is starting for any other reason or that cannot be read."""
        try:
            lines = self.execute("systemctl", "show", unit, "--timestamp=us+utc", "-p", "SubState",
                                 "-p", "ExecStartPre", "-p", "InactiveExitTimestamp").splitlines()
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return None
        props = dict(line.partition("=")[::2] for line in lines)
        since = runner_config.parse_systemd_utc(props.get("InactiveExitTimestamp", ""))
        # One ExecStartPre line for each command, of which any may be the wait.
        waits = any(line.startswith("ExecStartPre=") and " wait-turn " in line for line in lines)
        if props.get("SubState") != "start-pre" or not waits or since is None:
            return None
        return int(since)

    def _started(self, unit: str) -> float | None:
        """When the unit's process started; None when that cannot be read. The earlier of what the clock said then
        and what it says now of that moment, as the clock may have been set since."""
        try:
            props = dict(line.partition("=")[::2] for line in self.execute(
                "systemctl", "show", unit, "--timestamp=us+utc", "-p", "ExecMainStartTimestamp",
                "-p", "ExecMainStartTimestampMonotonic").splitlines())
            wall = runner_config.parse_systemd_utc(props.get("ExecMainStartTimestamp", ""))
            up = int(props.get("ExecMainStartTimestampMonotonic", ""))
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            return None
        return min(wall, time.time() - (time.monotonic() - up / 1e6)) if wall is not None and up > 0 else None

    def _host_units(self) -> list:
        """Every runner unit of the host, also one this agent does not manage: its containers are not ours either.
        By name, since `journalctl --unit` with a pattern reads the whole journal, which takes minutes."""
        listed = [field for line in self.execute("systemctl", "list-units", "--all", "--type=service", "--no-legend",
                                                 "--plain", UNIT_PREFIX + "*").splitlines()
                  for field in line.split()[:2] if field.startswith(UNIT_PREFIX)]
        return listed + [self._unit_id(r["unit"]) for r in self.config.get("runners", [])
                         if r.get("kind", "systemd") == "systemd" and self._service(r["unit"]) not in listed]

    def _saw_task(self, task: int | None) -> None:
        if task is not None and task not in self.seen_tasks:
            self.seen_tasks[task] = True
            while len(self.seen_tasks) > SEEN_TASKS:
                self.seen_tasks.pop(next(iter(self.seen_tasks)), None)

    def _note_children(self, runner: dict, group: Path) -> None:
        """Remember that the runner has a child process now, from its cgroup: every report, without a command."""
        mains = set()
        try:
            for pid in (group / "cgroup.procs").read_text().split():
                try:
                    head, _, tail = (self.proc / pid / "stat").read_text().rpartition(")")
                except OSError:
                    continue  # it ended meanwhile
                name = head.partition("(")[2]
                if tail.split()[1] in mains and name != "git":
                    self.worked_at[runner["name"]] = time.time()
                    return
                if name.startswith("forgejo-runner"):
                    mains.add(pid)
        except (OSError, IndexError):
            pass

    def _in_setup(self, runner: dict) -> bool:
        """Whether the runner accepted a job that has not shown any work yet: it logs a job before it pulls the
        job's image or actions, which can take minutes without a container or a child process. A job whose work
        was seen since (by a report, every few seconds, or a probe) and is gone has ended. A child process is
        not tied to a task, so for a runner of capacity above 1 it can stand for another of its jobs."""
        now, worked = time.time(), self.worked_at.get(runner["name"], 0)
        unit = self._unit_id(runner["unit"])
        accepted = self._accepted_tasks([unit], f"-{SETUP_SECONDS}s").get(unit, {})
        return any(now - at < SETUP_SECONDS and task not in self.seen_tasks and worked <= at
                   for task, at in accepted.items())

    def _has_job(self, runner: dict) -> bool:
        """Whether a host-mode runner has a job, at work or in setup."""
        return self._busy(runner) or self._in_setup(runner)

    @staticmethod
    def _service(unit: str) -> str:
        return unit if unit.endswith(".service") else unit + ".service"

    def _unit_id(self, unit: str) -> str:
        """The name the journal knows a unit by: its own, when `unit` is an alias of it."""
        if unit not in self.unit_ids:
            found = self.execute("systemctl", "show", unit, "-p", "Id", "--value").strip()
            self.unit_ids[unit] = found if found.endswith(".service") else self._service(unit)
        return self.unit_ids[unit]

    def _accepted_tasks(self, units: list, since: str = JOURNAL_SINCE) -> dict:
        """{unit: {task id: when it was accepted}} from these runners' journals. Read after the containers are
        listed: a runner logs a task before it creates the task's container."""
        out = self.execute("journalctl", "-q", "--no-pager", "-o", "json", "--output-fields=MESSAGE,_SYSTEMD_UNIT",
                           f"--since={since}", f"--lines={JOURNAL_LINES}",
                           "--reverse",  # so that the lines kept are the newest: with --since, older ones keep the oldest
                           *(f"_SYSTEMD_UNIT={unit}" for unit in units))  # its own lines, not systemd's about it
        accepted: dict = {}
        for line in out.splitlines():
            try:
                entry = json.loads(line)
                found = TASK_ACCEPTED.match(entry["MESSAGE"])
                if found:
                    accepted.setdefault(entry["_SYSTEMD_UNIT"], {})[int(found.group(1))] = \
                        int(entry["__REALTIME_TIMESTAMP"]) / 1e6
            except (ValueError, KeyError, TypeError):
                continue  # not a runner's text line (MESSAGE is a list when it is not text)
        return accepted

    def _stop_cuts(self, runner: dict) -> str | None:
        """Why stopping this host-mode runner now could cut a job; None when it cannot.

        A stop cuts nothing when all of this holds: SIGTERM reaches the runner alone, which stops fetching at
        once and waits for its jobs, and both the shutdown_timeout it was started with and systemd's stop
        timeout outlast the longest job it runs (`runner.timeout`). Only then may a busy runner be stopped.
        """
        try:
            props = dict(line.partition("=")[::2] for line in self.execute(
                "systemctl", "show", runner["unit"], "--timestamp=us+utc", "-p", "ActiveState", "-p", "KillMode",
                "-p", "KillSignal", "-p", "ExecStop", "-p", "TimeoutStopUSec", "-p", "ExecStart",
                "-p", "WorkingDirectory", "-p", "ExecMainStartTimestamp").splitlines())
            path = runner_config.exec_config_path(props.get("ExecStart", ""), props.get("WorkingDirectory", ""))
            if not path or not Path(path).is_absolute():
                return "its config file cannot be found from the unit"
            with open(path, newline="") as handle:
                # ctime too: a file put in place with its old mtime (cp -p, mv) is new to this runner all the same.
                changed = max(when for entry in (os.fstat(handle.fileno()), os.lstat(path))
                              for when in (entry.st_mtime, entry.st_ctime))
                text = handle.read(EXECUTION_BYTES)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            return f"its unit or config cannot be read ({error})"[:160]
        started = runner_config.parse_systemd_utc(props.get("ExecMainStartTimestamp", ""))
        if started is None or changed >= started:
            return "its config may have changed since it started"
        shown = runner_config.shutdown_timeout(text)
        grace = runner_config.parse_go_duration(shown or "0")
        limit = runner_config.job_limit(text)
        if props.get("ActiveState") != "active":
            return f"its unit is {props.get('ActiveState') or 'unknown'}"
        missed = self._stop_misses(props)
        if missed:
            return missed
        if grace is None or limit is None or grace < limit:
            longest = "unknown" if limit is None else runner_config.format_go_duration(int(limit))
            return f"its shutdown_timeout ({shown or 'unset'}) is shorter than its job limit ({longest})"
        return self._stop_too_short(props, grace)

    @staticmethod
    def _stop_misses(props: dict) -> str | None:
        """Why a stop of this unit (its `systemctl show` properties) would not reach the runner alone."""
        if not RUNNER_EXEC.search(props.get("ExecStart", "")):
            return "its unit does not start forgejo-runner itself, so a stop may not reach it"
        if props.get("KillMode") != "mixed" or props.get("KillSignal") != "15" or props.get("ExecStop"):
            return "its unit's stop does not signal the runner alone (KillMode=mixed, SIGTERM, no ExecStop)"
        return None

    @staticmethod
    def _stop_too_short(props: dict, grace: float) -> str | None:
        """Why systemd would kill the runner before the `grace` seconds its shutdown_timeout gives its job."""
        stop = props.get("TimeoutStopUSec", "")
        if stop != "infinity" and (runner_config.parse_systemd_timespan(stop) or 0) <= grace:
            return f"its unit's TimeoutStopSec ({stop or 'unknown'}) does not outlast its shutdown_timeout"
        return None

    def _progress_guest_drain(self, runner: dict, *, observe_only: bool, marker: Path | None = None,
                              detail: dict | None = None) -> bool:
        """Queue a stop if idle. Report completion only after a fresh guest proof.

        A Lima runner (`marker` and `detail` given) is asked first, in its guest and just before the stop,
        whether that stop is graceful for the process that runs (_lima_graceful). Where it is not, the agent's
        own pause stops nothing (NotGraceful); an operator's drain stops the runner all the same, since it was
        just seen idle, and its marker says while it waits that the runner can take another job until then
        (`open`), as a host-mode drain does (_stop_drain)."""
        guest = self._guest(runner)
        lima = runner["kind"] == "lima"
        asked = lima and marker is not None and detail is not None and not observe_only
        hold = self._hold_of(detail)

        def still_open() -> None:
            graceful, why = self._lima_graceful(runner) if asked and not hold else (True, "")
            if not graceful and detail.get("open") != why:
                detail["open"] = why
                write_marker(marker, detail)
                self.results.append({"action": "drain", "target": runner["name"], "actor": detail.get("actor"),
                                     "result": f"still taking jobs until it is seen idle: {why}"[:300]})
        unit = runner["unit"]
        output = self.execute(*guest, "systemctl", "show", "--all", "-p", "LoadState",
                              "-p", "ActiveState", "-p", "MainPID", "-p", "Job", "--", unit)
        props = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        state, pid = props.get("ActiveState"), props.get("MainPID", "")
        # A queued stop can still look active. A queued start can look inactive.
        # PID1's Job property prevents either from being mistaken for settled state.
        if props.get("LoadState") != "loaded" or props.get("Job") not in ("", "0"):
            return False
        stopped = state == "inactive" and pid == "0"
        if not stopped and (observe_only or state != "active" or not re.fullmatch(r"[1-9][0-9]*", pid)):
            return False

        # A successful empty query is required: a Docker error is not idle,
        # and a container can survive its runner's stop.
        listing = ("docker", "ps", "-aq", "--filter", "name=ACTIONS-TASK-",
                   "--filter", "status=created", "--filter", "status=running",
                   "--filter", "status=restarting", "--filter", "status=paused")
        if lima and not self._runner_facts(runner).get("containers", True):
            # Every label runs on the guest itself, which may have no Docker in it: listed only where there is
            # one. With a container label, or labels that are not known, a listing that cannot be made is not idle.
            listing = ("sh", "-c", f'if {HAS_DOCKER}; then exec "$@"; fi', "ci-fleet-tasks", *listing)

        def at_work() -> bool:
            if self.execute(*guest, *listing).strip():
                return True
            # pgrep exits 1 when there are no children. Keep all other errors fatal.
            return not stopped and bool(self.execute(
                *guest, "sh", "-c", 'rc=0; pgrep -P "$1" || rc=$?; [ "$rc" -le 1 ]',
                "ci-fleet-runner-children", pid).strip())

        if at_work():
            still_open()
            return False
        if stopped:
            return True
        cuts = ""
        if asked:
            graceful, cuts = self._lima_graceful(runner, fresh=True)
            if not graceful and hold:
                raise NotGraceful(cuts)
            if at_work():  # the read took a moment: a job taken meanwhile is not stopped under
                still_open()
                return False
            if detail.pop("open", None) is not None:
                write_marker(marker, detail)
        self.execute(*guest, "systemctl", "stop", "--no-block", unit)
        if cuts:
            # Probe and stop are two steps, and this stop does not let a job fetched in between finish.
            try:
                present = self._working(dict(runner, unit=unit))
            except (RuntimeError, subprocess.TimeoutExpired):
                present = False
            if present:
                self.results.append({"action": "drain", "target": runner["name"], "actor": detail.get("actor"),
                                     "result": "a task was present when the runner was stopped; it may have been "
                                               f"cancelled: {cuts}"[:300]})
        return False

    def progress_drains(self) -> None:
        """Stop each draining runner as soon as that cuts no job; record the stop for audit."""
        for runner in self.config.get("runners", []):
            self.open_drains.discard(runner["name"])  # _progress_drain adds it back while it stays open
            marker = self._marker_path(runner)
            if not marker or not marker.exists():
                continue
            detail = self._read_marker(runner) or {}
            if runner.get("kind") == "lima":
                if detail.get("state") not in ("draining", "stopped"):
                    continue
                unit, _ = self._lima_unit(runner, detail)
                if unit is None:
                    continue  # nothing can be stopped or seen stopped until its unit is known (its VM is down)
                runner = dict(runner, unit=unit)
            if detail.get("state") == "stopped" and runner.get("kind") in ("systemd", "lima"):
                try:
                    self._drain_after_boot(runner, detail)
                except RunnerBusy:
                    continue
                detail = self._read_marker(runner) or {}
            if detail.get("state") != "draining" and not self._unverified_guest_stop(runner, detail):
                continue  # nothing to progress: no intent is admitted for it (_progress_drain checks again)
            # A host-mode unit's marker is also read and written by operator controls and by the
            # shutdown reconciliation, so each runner's probe, stop and marker write is one step.
            # The agent's own disk or tier hold is admitted as its own intent, never as an operator drain.
            # A VM runner's marker is also written by those holds on their own thread: the same lock, as is a
            # launchd runner's.
            hold = self._hold_of(detail)
            try:
                with self._intent_guard(runner, hold or 'drain'):
                    with (self._exclusive(runner)
                          if runner.get("kind", "systemd") in ("systemd", "launchd", *GUEST_KINDS)
                          else contextlib.nullcontext()):
                        self._progress_drain(runner)
            except RunnerBusy:
                continue  # a control holds this VM (the watchdog can take minutes): next cycle
            except RuntimeError as error:  # HostConflict: guarded work unresolved; retried next cycle
                (self.tier if hold == TIER_HOLD else self.disk).setdefault(
                    runner["name"], {})["deferred"] = f"{type(error).__name__}: {error}"[:200]

    def _drain_after_boot(self, runner: dict, detail: dict) -> None:
        """Drain a paused host-mode runner again when its host booted since: an enabled unit starts with it.
        The same for the runner unit in a Lima VM, which nothing but its own guest starts: the VM's boot counts.

        Once per boot, and only a unit that started with the host: one started by hand later is left alone. The agent's own pauses are looked after
        where they are made (_own_release, _reconcile_shutdown)."""
        if self._own(detail) or self._hold_of(detail) or type(detail.get("at")) is not int:
            return
        guest = runner.get("kind") in GUEST_KINDS
        if guest:
            asked, now = self.boot_checks.get(runner["name"]), time.monotonic()
            if (not self._vm_running(runner) or self._unverified_guest_stop(runner, detail)
                    or asked is not None and 0 <= now - asked < DISK_GUEST_EVERY):
                return  # no guest to ask, a stop that is not over yet, or asked a moment ago
            self.boot_checks[runner["name"]] = now
        boot = self._boot_time(runner)
        known = detail["boot"] if type(detail.get("boot")) is int else detail["at"]
        if boot is None or boot <= known + BOOT_JITTER:
            return
        with self._exclusive(runner):
            current = self._read_marker(runner)
            try:
                if current != detail or self._unit_state(runner) not in ACTIVE_STATES:
                    return
                up = self.execute(*(self._guest(runner) if guest else ()), "systemctl", "show", runner["unit"],
                                  "-p", "ActiveEnterTimestampMonotonic", "--value").strip()
            except (RuntimeError, subprocess.TimeoutExpired):
                return
            if not up.isdigit() or int(up) > BOOT_WINDOW * 1e6:
                write_marker(self._marker_path(runner), dict(current, boot=boot))
                return
            current.pop("stop_issued", None)
            write_marker(self._marker_path(runner), dict(current, state="draining", boot=boot))
        self.results.append({"action": "drain", "target": runner["name"], "actor": detail.get("actor"),
                             "reason": detail.get("reason"), "result": "its unit started at boot while paused: drained again"})

    def _progress_drain(self, runner: dict) -> None:
        marker = self._marker_path(runner)
        # A launchd runner is unloaded only where that lets it finish its job (_progress_launchd_drain): a
        # pending marker from an older agent never triggers an unload anywhere else.
        if runner.get("kind") not in ("systemd", "launchd", *GUEST_KINDS) or not marker or not marker.exists():
            return
        detail = self._read_marker(runner) or {}
        observe_only = self._unverified_guest_stop(runner, detail)
        if detail.get("state") != "draining" and not observe_only:
            return
        try:
            if runner["kind"] in GUEST_KINDS:
                if not observe_only and self._hold_of(detail) and not self._hold_stands(runner, detail["hold"]):
                    return  # the space came back with the job that used it, or its tier opened: released there
                try:
                    if not self._progress_guest_drain(runner, observe_only=observe_only, marker=marker,
                                                      detail=detail):
                        return
                except NotGraceful as fault:
                    # The agent's own pause of a unit that is up and was never told to stop: given back, not held
                    # as a marker over a runner in service. _own_pause looks at it again with what was read.
                    self._disk_mark(HOLDS[self._hold_of(detail)]["held"], runner["name"], False)
                    marker.unlink(missing_ok=True)
                    self.results.append({"action": "resume", "target": runner["name"], "actor": SELF_ACTOR,
                                         "result": f"released: not stopped, since a stop could cut a job: {fault}"[:300]})
                    return
                detail["guest_stop_verified"] = True
                detail.pop("error", None)
            elif runner["kind"] == "launchd":
                if not self._progress_launchd_drain(runner, marker, detail):
                    return
            else:
                state = self._unit_state(runner)
                if state == "deactivating":
                    # Stopping: it takes no more jobs and is finishing the one it has. A Resume or a restart meanwhile
                    # left a start queued behind that stop: a stop takes its place, and signals nothing again.
                    if not (detail.get("stop_issued") or self._own(detail) or self._hold_of(detail)):
                        self._issue_stop(runner, marker, detail)
                    return
                down = state in ("inactive", "failed")
                if down and not detail.get("stop_issued"):  # not our stop, and nothing left that one could cut
                    if self._hold_of(detail):
                        return  # someone else stopped it: _own_release leaves it to them
                    self._issue_stop(runner, marker, detail)  # a queued start does not bring it back
                if not down:
                    # Up after a stop: that stop was lost, or something started the unit. The drain still stands.
                    detail.pop("stop_issued", None)
                    if not self._stop_drain(runner, marker, detail):
                        return
                    try:
                        state = self._unit_state(runner)
                    except (RuntimeError, subprocess.TimeoutExpired):
                        return  # the stop is queued all the same
                    if state not in ("inactive", "failed"):
                        return  # finishing its job: looked at again on the next pass
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            message = f"stop failed: {error}"[:300]
            if runner["kind"] == "systemd" and not self._hold_of(detail):
                self.open_drains.add(runner["name"])
            if detail.get("error") != message or "stop_issued" in detail:  # audit a failure once, retry quietly
                detail["error"] = message
                detail.pop("stop_issued", None)  # no stop happened
                write_marker(marker, detail)
                self.results.append({"action": "drain", "target": runner["name"], "actor": detail.get("actor"),
                                     "result": message})
            return
        detail["state"] = "stopped"
        detail.pop("error", None)
        write_marker(marker, detail)
        self.results.append({"action": "drain", "target": runner["name"], "actor": detail.get("actor"),
                             "reason": detail.get("reason"), "result": "idle: runner stopped"})

    def _issue_stop(self, runner: dict, marker: Path, detail: dict, stop: tuple | None = None) -> None:
        detail.pop("open", None)
        detail.pop("error", None)
        detail.update(self._marker_unit(runner))  # a marker from before the agent recorded it
        detail["stop_issued"] = int(time.time())  # written first, so a stop is known as ours if the agent dies here
        write_marker(marker, detail)
        self.execute(*(stop or ("systemctl", "stop", "--no-block", runner["unit"])))

    def _stop_drain(self, runner: dict, marker: Path, detail: dict) -> bool:
        """Stop a draining host-mode runner if that cuts no job of its own; whether the stop was issued.

        forgejo-runner closes its intake only when it is told to stop, and only it knows for certain whether
        it holds a job: it logs no end of a job, and a job being set up has no container or process yet. So a
        runner whose graceful stop outlasts any job is stopped at once, busy or not. Any other is stopped when
        it is seen without a job. The agent's own holds always wait for that: the job's end may free the space,
        and a closed tier never needs a runner out before its job is done.
        """
        cuts = self._stop_cuts(runner)
        disk = self._hold_of(detail)
        if cuts or disk:
            busy = self._has_job(runner)
            if not busy:
                time.sleep(IDLE_CONFIRM)
                busy = self._has_job(runner)
            if busy:
                if not disk:
                    self.open_drains.add(runner["name"])
                    if not self._own(detail) and detail.get("open") != cuts:
                        detail["open"] = cuts
                        write_marker(marker, detail)
                        self.results.append({"action": "drain", "target": runner["name"], "actor": detail.get("actor"),
                                             "result": f"still taking jobs until it is seen idle: {cuts}"[:300]})
                return False
            if disk and not self._hold_stands(runner, disk):
                return False  # the space came back with the job that used it, or its tier opened: released there
        self._issue_stop(runner, marker, detail)
        if cuts or disk:
            # The idle probe and the stop are two steps, and a job the runner fetched in between is cut once its
            # shutdown_timeout ends (at once while that is 0). Probe again so such a job is attributable.
            try:
                if self._busy(runner):
                    self.results.append({"action": "drain", "target": runner["name"], "actor": detail.get("actor"),
                                         "result": "a task was present when the runner was stopped; it may have been cancelled"})
            except (RuntimeError, subprocess.TimeoutExpired):
                pass
        return True

    # -- job disk reserve ----------------------------------------------------------
    def _guest(self, runner: dict) -> tuple:
        """The command prefix that runs a command as root inside this runner's VM (GUEST_KINDS)."""
        if runner.get("kind") == "lima":
            return (*self._limactl(runner), "shell", runner["vm"], "sudo", "-n")
        return ("incus", "exec", "--project", self.config["incus_project"], runner["vm"], "--")

    def _vm_running(self, runner: dict) -> bool:
        if runner.get("kind") == "lima":
            row, error = self._lima_vm(runner)
            return not error and bool(row) and row.get("status") == "Running"
        vm = next((v for v in self.incus["vms"] if v["name"] == runner["vm"]), None)
        return bool(vm) and vm["status"] == "Running"

    def _vm_stopped(self, runner: dict) -> bool:
        """Whether a fresh, successful listing (Incus's, or Lima's) names this VM as not running. An agent that
        has not listed yet (just restarted), a failed or stale listing, or a VM missing from it are not known to
        be stopped. Lima's listing has to say `Stopped`: any other status but `Running` (`Broken`, a word this
        agent does not know) says nothing of the runner inside, so nothing is removed or started on it."""
        if runner.get("kind") == "lima":
            row, error = self._lima_vm(runner)  # at most LIMA_SECONDS old, or it failed
            return not error and bool(row) and row.get("status") == "Stopped"  # Broken, or a new word: not known
        if self.incus.get("error") or time.monotonic() - self.incus["at"] > 3 * INCUS_SECONDS:
            return False
        vm = next((v for v in self.incus["vms"] if v["name"] == runner["vm"]), None)
        return bool(vm) and vm["status"] != "Running"

    @contextlib.contextmanager
    def _exclusive(self, runner: dict, wait: bool | None = None):
        """The lock for a runner's marker and unit: the agent lock for host-mode units and launchd runners, one
        per VM for Incus and Lima runners, whose controls can wait minutes on the watchdog or on a guest. A
        background pass does not wait on a VM's lock (wait None): it raises RunnerBusy and the runner is looked
        at again on the next pass."""
        kind = runner.get("kind", "systemd")
        if kind in GUEST_KINDS:
            lock = self.runner_locks.setdefault(runner["vm"] if kind == "incus" else "lima:" + runner["vm"],
                                                threading.RLock())
        else:
            lock = self.lock
        if not lock.acquire(blocking=wait if wait is not None else kind not in GUEST_KINDS):
            raise RunnerBusy(runner["name"])
        try:
            yield
        finally:
            lock.release()

    def _disk_runners(self) -> list:
        """The runners the agent holds for disk: host-mode units, and Incus VMs whose runner unit it drains."""
        return [runner for runner in list(self.config.get("runners", [])) if self._disk_kind(runner)]

    def _disk_kind(self, runner: dict) -> bool:
        kind = runner.get("kind", "systemd")
        return kind == "systemd" or (kind == "incus" and runner.get("watchdog", True)
                                     and bool(self.config.get("incus_project")))

    def _tier_runners(self) -> list:
        """The runners the agent holds for a closed tier: the disk reserve's on Linux, and on any host the runner
        unit inside a Lima VM and a launchd runner. The disk reserve itself covers none of those two."""
        drained = [] if self.is_mac else self._disk_runners()
        return drained + [runner for runner in list(self.config.get("runners", []))
                          if runner.get("kind") in ("lima", "launchd")]

    def _job_roots(self, runner: dict) -> list:
        return self._runner_facts(runner)["roots"]

    def _lima_graceful(self, runner: dict, fresh: bool = False) -> tuple:
        """(whether stopping the runner unit in this Lima VM lets the runner finish a job, why not).

        Its shutdown_timeout is at least MIN_GRACE, its unit lets it use that time, and the process that runs
        read that config: config and unit files are older than the unit's start. `fresh` reads the guest now,
        as every stop does; otherwise the facts are at most EXECUTION_EVERY old."""
        known = self._runner_facts(runner, fresh)
        grace = known.get("grace")
        if known.get("unread"):
            return False, known["unread"]
        if grace is None or grace < MIN_GRACE:
            return False, f"its shutdown_timeout ({known.get('shown') or 'unset'}) is shorter than {MIN_GRACE} s"
        if known.get("stop_fault"):
            return False, known["stop_fault"]
        return True, ""

    def _runner_facts(self, runner: dict, fresh: bool = False) -> dict:
        """Where this runner's jobs keep their workspaces (RUNNER_WORKSPACE, which ci-require-disk measures), by
        how its labels run: a `host` label under `host.workdir_parent` (forgejo-runner's default is the runner
        user's ~/.cache/act), a container label in Docker's root directory. Without a readable label set, the
        configured workdir_parent or the unit's work directory. Paths inside the guest for a VM runner.
        Also its configured shutdown_timeout in seconds ("grace"; None when unread), as written ("shown"), and
        why a stop of the unit would not let the runner use it ("stop_fault"; None when it would). Re-read every
        EXECUTION_EVERY seconds; a failed read keeps what was known, and is not retried sooner.

        For a Lima runner, whose guest nothing reconciles, the stop fault is about the process that runs: its
        config, unit file and drop-ins must be older than the unit's ExecMainStartTimestamp, or the runner may
        still hold an older shutdown_timeout. "containers" says whether any label runs in a container, or the
        labels are not known: then only a container listing shows the runner idle. `fresh` (Lima only) reads the
        guest now, and a read that fails then is no fact at all ("unread" says so), never the cached one. Nor is
        a Lima read that fails with nothing known kept: it is made again the next time it is asked for."""
        cached = self.disk_paths.get(runner["name"])
        now = time.monotonic()
        if cached and not fresh and now - cached[0] < EXECUTION_EVERY:
            return cached[1]
        guest = runner.get("kind") in GUEST_KINDS  # its unit and files are read inside the VM
        lima = runner.get("kind") == "lima"
        unread = {"roots": [], "grace": None, "containers": True,
                  "unread": "its unit and config could not be read in the guest"
                            + (" just before the stop" if fresh else "")}
        if guest and not self._vm_running(runner):
            if fresh:
                self.disk_paths.pop(runner["name"], None)
                return unread
            return cached[1] if cached else {"roots": [], "grace": None}
        prefix = self._guest(runner) if guest else ()
        running = ("--timestamp=us+utc", "-p", "ExecMainStartTimestamp", "-p", "FragmentPath",
                   "-p", "DropInPaths") if lima else ()
        try:
            props = dict(line.partition("=")[::2] for line in self.execute(
                *prefix, "systemctl", "show", runner["unit"], "-p", "ExecStart", "-p", "WorkingDirectory",
                "-p", "User", "-p", "KillMode", "-p", "KillSignal", "-p", "ExecStop", "-p", "TimeoutStopUSec",
                *running, timeout=10).splitlines())
            work = props.get("WorkingDirectory", "")
            work = work if work not in ("", "/") else (None if guest else runner.get("work"))
            path = runner_config.exec_config_path(props.get("ExecStart", ""), props.get("WorkingDirectory", ""))
            text = None
            if path and Path(path).is_absolute():
                if guest:
                    text = self.execute(*prefix, "head", "-c", str(EXECUTION_BYTES), "--", path, check=False,
                                        timeout=10)
                    text = None if text.startswith("exit ") else text
                elif Path(path).is_file() and Path(path).stat().st_size <= EXECUTION_BYTES:
                    text = Path(path).read_text(errors="replace")
            parent = runner_config.host_workdir_parent(text) if text else None
            registered = []  # labels kept only in `.runner`, as the execution report reads them
            if props.get("WorkingDirectory", "") not in ("", "/"):
                if guest:
                    raw = self.execute(*prefix, "head", "-c", str(EXECUTION_BYTES), "--",
                                       props["WorkingDirectory"].rstrip("/") + "/.runner", check=False, timeout=10)
                    try:
                        data = json.loads(raw) if not raw.startswith("exit ") else {}
                    except ValueError:
                        data = {}
                    listed = data.get("labels") if isinstance(data, dict) else None
                    registered = [l for l in listed if isinstance(l, str)][:64] if isinstance(listed, list) else []
                else:
                    registered = registration_labels(Path(props["WorkingDirectory"]))
            labels = (runner_config.execution(text, registered) or {}).get("labels") \
                if (text or registered) else None
            schemes = set(labels.values()) if labels else set()
            roots = []
            if "host" in schemes:
                roots.append(parent or self._home_act(prefix, props.get("User") or "root") or work)
            if schemes - {"host"}:
                docker = self.execute(*prefix, "docker", "info", "-f", "{{.DockerRootDir}}", check=False,
                                      timeout=10).strip()
                roots.append(docker if docker.startswith("/") else "/var/lib/docker")
            if not schemes:
                roots.append(parent or work)
            shown = runner_config.shutdown_timeout(text) if text else None
            grace = runner_config.parse_go_duration(shown or "") if text else None
            found = {"roots": sorted({root for root in roots if root}), "grace": grace, "shown": shown,
                     "stop_fault": self._stop_misses(props) or self._stop_too_short(props, grace or 0)}
            if lima:
                found["containers"] = schemes != {"host"}
                if text and not found["stop_fault"]:
                    files = [path] + [entry for entry in (props.get("FragmentPath", ""),
                                                          *props.get("DropInPaths", "").split())
                                      if entry.startswith("/")]
                    # mtime and ctime, as for a host-mode unit (_stop_cuts): whole seconds, so one is added.
                    changed = max(int(when) for when in self.execute(
                        *prefix, "stat", "-c", "%Y %Z", "--", *files, timeout=10).split())
                    started = runner_config.parse_systemd_utc(props.get("ExecMainStartTimestamp", ""))
                    if started is None or changed + 1 >= started:
                        found["stop_fault"] = ("its config or unit files may have changed since the runner started: "
                                               "restart the unit so they apply")
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            if fresh or (lima and not cached):
                self.disk_paths.pop(runner["name"], None)
                return unread
            found = cached[1] if cached else {
                "roots": [] if guest else [runner["work"]] if runner.get("work") else [], "grace": None}
        self.disk_paths[runner["name"]] = (now, found)
        return found

    def _home_act(self, prefix: tuple, user: str) -> str | None:
        if prefix:
            entry = self.execute(*prefix, "getent", "passwd", user, check=False).strip()
            fields = entry.split(":") if not entry.startswith("exit ") else []
            home = fields[5] if len(fields) >= 7 else ""
        else:
            try:
                home = pwd.getpwnam(user).pw_dir
            except KeyError:
                home = ""
        return home.rstrip("/") + "/.cache/act" if home.startswith("/") else None

    def _disk_reserve(self, runner: dict) -> dict | None:
        """{"gb", "paths"} for this runner, or None when it has no reserve (0 GB) or no filesystem to measure."""
        default, table = disk_reserves(self.config)
        entry = table[runner["uuid"]] if runner.get("uuid") in table else table.get(runner["name"])
        gb, path = default, None
        if isinstance(entry, dict):
            gb, path = entry.get("gb", gb), entry.get("path")
        elif entry is not None:
            gb = entry
        if not gb:
            return None
        paths = [path] if path else self._job_roots(runner)
        return {"gb": gb, "paths": paths} if paths else None

    def _space(self, path: str, runner: dict) -> tuple | None:
        """(free, total) bytes of the filesystem holding `path` (its nearest existing ancestor: a job root not
        made yet, or removed, is on its parent's filesystem), free as `df -P` reports it available, which is
        what ci-require-disk reads. An Incus runner's path is read inside its guest, at most every
        DISK_GUEST_EVERY seconds (every report interval while it is not ok), never while the VM is down."""
        if runner.get("kind") != "incus":
            probe = Path(path)
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            try:
                usage = shutil.disk_usage(probe)
            except OSError:
                return None
            return usage.free, usage.total
        if not self._vm_running(runner):
            return None
        key = (runner["name"], path)
        last = self.disk_reads.get(key)
        now = time.monotonic()
        settled = (self.disk.get(runner["name"]) or {}).get("state") == "ok"
        if last and now - last[0] < (DISK_GUEST_EVERY if settled else INTERVAL):
            return last[1]
        try:
            out = self.execute(*self._guest(runner), "sh", "-c",
                               'p=$1; while [ ! -e "$p" ]; do p=$(dirname -- "$p"); done; df -Pk -- "$p"',
                               "ci-fleet-df", path, check=False, timeout=10)
            lines = out.splitlines() if not out.startswith("exit ") else []
            fields = lines[1].split() if len(lines) == 2 else []
            space = (int(fields[3]) * 1024, int(fields[1]) * 1024) if len(fields) >= 4 else None
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            space = None
        self.disk_reads[key] = (now, space)
        return space

    def _measure(self, runner: dict, reserve: dict) -> dict | None:
        """The tightest of the runner's job filesystems: {"path", "free", "total"}; None when none could be read."""
        readings = []
        for path in reserve["paths"]:
            space = self._space(path, runner)
            if space is not None:
                readings.append({"path": path, "free": space[0], "total": space[1]})
        return min(readings, key=lambda reading: reading["free"]) if readings else None

    @staticmethod
    def _disk_own(detail) -> bool:
        return isinstance(detail, dict) and detail.get("actor") == SELF_ACTOR and detail.get("hold") == DISK_HOLD

    @staticmethod
    def _hold_of(detail):
        """Which of the agent's own holds a marker is (disk_reserve, tier); None for anyone else's marker."""
        hold = detail.get("hold") if isinstance(detail, dict) and detail.get("actor") == SELF_ACTOR else None
        return hold if isinstance(hold, str) and hold in HOLDS else None

    def _hold_stands(self, runner: dict, hold: str) -> bool:
        """Whether the cause of the agent's own hold is there now. Asked again before every stop."""
        if hold == TIER_HOLD:
            return self._tier_wish(runner) is not None
        return self._disk_short(runner) is True

    def _disk_short(self, runner: dict) -> bool | None:
        """Whether the runner's job filesystem is below its reserve now; None when that cannot be told."""
        reserve = self._disk_reserve(runner)
        reading = self._measure(runner, reserve) if reserve else None
        return None if reading is None else reading["free"] < reserve["gb"] << 30

    def _unit_state(self, runner: dict) -> str:
        """The runner unit's ActiveState (inside the guest for a VM runner; "vm stopped" when it is not up). For
        a launchd runner, what launchd says of its job (_launchd_state)."""
        if runner.get("kind") == "launchd":
            return self._launchd_state(runner)
        if runner.get("kind") in GUEST_KINDS:
            if not self._vm_running(runner):
                return "vm stopped"
            return self.execute(*self._guest(runner), "systemctl", "show", runner["unit"], "-p", "ActiveState",
                                "--value").strip()
        return self.execute("systemctl", "show", runner["unit"], "-p", "ActiveState", "--value").strip()

    def _boot_time(self, runner: dict) -> int | None:
        """When the machine that runs the unit last booted (the guest, for a VM runner)."""
        try:
            if runner.get("kind") in GUEST_KINDS:
                text = self.execute(*self._guest(runner), "cat", "/proc/stat", check=False)
            else:
                text = (self.proc / "stat").read_text()
            found = re.search(r"^btime (\d+)$", text, re.M)
            return int(found.group(1)) if found else None
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            return None

    def _working(self, runner: dict) -> bool:
        """Whether the runner has a job: a task container or a runner child process. A guest that cannot
        answer counts as working, never as idle, and so does a launchd runner whose processes cannot be seen."""
        if runner.get("kind") == "launchd":
            return self._launchd_working(runner)
        if runner.get("kind") not in GUEST_KINDS:
            return self._has_job(runner)
        tasks = 'docker ps -q --filter name=ACTIONS-TASK- || exit 2; '
        if runner["kind"] == "lima" and not self._runner_facts(runner).get("containers", True):
            # Only `host` labels: the guest may have no Docker in it. Any other label, or labels that are not
            # known, and a container listing that cannot be made is a runner at work.
            tasks = f'if {HAS_DOCKER}; then {tasks}fi; '
        try:
            out = self.execute(*self._guest(runner), "sh", "-c",
                               tasks +
                               'p=$(systemctl show -p MainPID --value -- "$1"); '
                               'if [ "$p" -gt 0 ]; then pgrep -P "$p"; [ $? -le 1 ] || exit 2; fi',
                               "ci-fleet-idle", runner["unit"], check=False, timeout=10)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return True
        return out.startswith("exit ") or bool(out.strip())

    def _disk_mark(self, attr: str, name: str, on: bool) -> None:
        """Add or remove `name` in a persisted set (disk_held, disk_overrides, tier_held, tier_overrides)."""
        with self.state_lock:
            found = getattr(self, attr)
            if (name in found) == on:
                return
            (found.add if on else found.discard)(name)
        self._save_state()

    def _urgent(self, name: str) -> bool:
        """Whether a runner is looked at every DISK_URGENT seconds: one that is to stop between two jobs. A
        launchd runner that was told to stop only waits for launchd to unload it, which the normal cycle sees."""
        return any(entry.get("kind") in ("systemd", "launchd") and (
            (entry.get("state") == "draining" and entry.get("waiting") != "unload")
            or (entry.get("state") in ("short", "waiting") and entry.get("waiting") == "idle"))
            for entry in (self.disk.get(name) or {}, self.tier.get(name) or {}))

    def disk_loop(self) -> None:
        """Run hold_disk_reserves, then hold_tiers, on their own clock, every report interval; in between, every
        DISK_URGENT seconds, only for a host-mode runner that is to be paused and still working, or that drains
        but still takes jobs (_stop_drain), so its stop lands between two jobs."""
        while True:
            self.hold_disk_reserves()
            self.hold_tiers()
            deadline = time.monotonic() + INTERVAL
            while time.monotonic() < deadline:
                urgent = [name for name in {*self.disk, *self.tier} if self._urgent(name)]
                time.sleep(DISK_URGENT if urgent or self.open_drains else max(0.0, deadline - time.monotonic()))
                if urgent:
                    self.hold_disk_reserves(only=set(urgent))
                    self.hold_tiers(only=set(urgent))
                if self.open_drains:
                    try:
                        self.progress_drains()
                    except Exception as error:  # noqa: BLE001 - this thread also holds the disk reserves
                        print(f"ci-fleet-agent: drain: {type(error).__name__}: {error}", flush=True)

    def hold_disk_reserves(self, only: set | None = None) -> None:
        """Keep each runner out of service while its job filesystem is below the job disk reserve.

        A job that starts below the reserve cannot succeed: plurx's `ci-require-disk` refuses it within a
        minute and deletes nothing, by design, so a short runner that stays online fails every job it is
        handed until the host's janitor frees space. The host agent pauses it through the ordinary drain, with
        its own marker (actor ci-fleet-agent, hold disk_reserve, the reason in words): the pause directory for
        a host-mode runner, the watchdog's marker for an Incus VM runner, whose job filesystem it measures in
        the guest. The marker is written only when the runner is idle, and the stop follows in the same locked
        step, after the drain's own idle probe, so a running job is never stopped (a build dips below the
        reserve on its own; ci-require-disk checks only at the start of a job). A host-mode runner is stopped
        only once its shutdown_timeout is reconciled, so a job taken between probe and stop gets a graceful
        stop. Once the space is back, and the pause is at least DISK_MIN_HOLD old (runners sharing a disk with
        a busy neighbour would otherwise cycle), the agent starts the unit and removes its marker. A reserve
        the filesystem can never meet (more than half of it, the janitor's own limit) is reported, not held.

        It never fights anyone else: a marker it did not write (an operator's or the controller's drain,
        the shutdown reconciliation) is left alone, and a unit stopped by hand is not touched or started.
        When its own marker disappears or is replaced (a Resume, a Drain, a hand start or `rm`), that is a
        person's call: the agent does not pause the runner for disk again until it has seen the space above
        the reserve. A unit that came back because its machine rebooted is paused again once idle. A reading
        that cannot be taken changes nothing. On a guarded host the change is admitted as its own intent
        (`disk_reserve`), never as an operator drain, and waits while guarded work is unresolved.
        """
        if self.is_mac or self.config.get("role", "host") != "host":
            return
        self._load_state()
        for runner in self._disk_runners():
            if only is not None and runner["name"] not in only:
                continue
            try:
                self._hold_disk_reserve(runner)
            except RunnerBusy:
                continue  # a control holds this VM: looked at again on the next pass
            except Exception as error:  # noqa: BLE001 - one runner's failure never stops the others or the report
                entry = self.disk.setdefault(runner["name"], {})
                entry["state"] = "error"
                entry["error"] = f"{type(error).__name__}: {error}"[:200]

    def _hold_disk_reserve(self, runner: dict) -> None:
        name = runner["name"]
        with self._exclusive(runner):  # never read a marker while a control or the drain rewrites it
            detail = self._read_marker(runner)
        mine = self._disk_own(detail)
        if mine and runner.get("kind") == "incus" and self._vm_stopped(runner):
            self._release_stopped_vm(runner, DISK_HOLD)
            self.disk[name] = {"kind": "incus", "state": "vm stopped", "at": int(time.time())}
            return
        reserve = self._disk_reserve(runner)
        if reserve is None and mine:  # the reserve was removed while the agent held the runner: give it back
            reserve = {"gb": 0, "paths": [detail.get("path") or runner.get("work") or "/"]}
        reading = self._measure(runner, reserve) if reserve else None
        short = reading is not None and reading["free"] < reserve["gb"] << 30
        if name in self.disk_held and not mine:
            # Our marker was removed or replaced by someone else: their decision stands until the space is back.
            self._disk_mark("disk_held", name, False)
            if short or reading is None:
                self._disk_mark("disk_overrides", name, True)
                self.results.append({"action": "resume", "target": name, "actor": SELF_ACTOR,
                                     "result": "disk reserve overridden: the agent's pause was ended by someone "
                                               "else; not paused for disk again until the space is back"})
        if reserve is None:
            self.disk.pop(name, None)
            self._disk_mark("disk_overrides", name, False)
            return
        status = {"kind": runner.get("kind", "systemd"), "reserve": reserve["gb"] << 30, "at": int(time.time())}
        self.disk[name] = status
        if reading is None:
            status.update(state="unmeasured", path=reserve["paths"][0], free=None)
            return
        status.update(path=reading["path"], free=reading["free"], total=reading["total"])
        if not short:
            self._disk_mark("disk_overrides", name, False)
        if detail is not None and not mine:
            status["state"] = "short" if short else "ok"  # someone else's pause: theirs to end
            return
        if short and reserve["gb"] << 31 > reading["total"]:
            # More than half the filesystem: the janitor keeps its own floor and stops short of it, so a pause
            # would never end. A person decides (a bigger disk, or a smaller reserve for this runner).
            status["state"] = "unsatisfiable"
            short = False
            if not mine:
                return
        if detail is None:
            self._disk_pause(runner, reserve, reading, short, status)
            return
        self._disk_release(runner, reserve, reading, short, detail, status)

    @staticmethod
    def _disk_reason(reading: dict, reserve: dict) -> str:
        return (f"disk reserve: {reading['free'] >> 30}G free at {reading['path']}, need {reserve['gb']}G; "
                "resumes by itself once the space is back")

    def _disk_pause(self, runner: dict, reserve: dict, reading: dict, short: bool, status: dict) -> None:
        if not short:
            status.setdefault("state", "ok")
            return
        status["state"] = "short"
        self._own_pause(runner, DISK_HOLD, self._disk_reason(reading, reserve), status, path=reading["path"])

    def _disk_release(self, runner: dict, reserve: dict, reading: dict, short: bool, detail: dict,
                      status: dict) -> None:
        self._own_release(runner, DISK_HOLD, detail, status, needed=short, successor=self._disk_to_tier,
                          reason=f"disk reserve: {reading['free'] >> 30}G free at {reading['path']}, "
                                 f"need {reserve['gb']}G")

    def _disk_to_tier(self, runner: dict, current: dict) -> bool:
        """The space is back but the runner's tier is closed: the marker becomes the tier's, not a start."""
        wish = self._tier_wish(runner)
        if not wish or runner["name"] in self.tier_overrides:
            return False
        self._hand_over(runner, current, TIER_HOLD, self._tier_reason(wish), tier=wish["tier"])
        return True

    def _tier_to_disk(self, runner: dict, current: dict) -> bool:
        """Its tier opened but the runner is short of job disk: the marker becomes the disk reserve's, not a start.
        Only where the disk reserve would pause it itself: not after a person's override, not for a reserve the
        filesystem can never meet."""
        if not self._disk_kind(runner):
            return False  # the disk reserve holds no runner of this kind
        reserve = self._disk_reserve(runner)
        reading = self._measure(runner, reserve) if reserve else None
        if (reading is None or reading["free"] >= reserve["gb"] << 30 or reserve["gb"] << 31 > reading["total"]
                or runner["name"] in self.disk_overrides):
            return False
        self._hand_over(runner, current, DISK_HOLD, self._disk_reason(reading, reserve), path=reading["path"])
        return True

    def _hand_over(self, runner: dict, current: dict, hold: str, reason: str, **facts) -> None:
        """Keep a runner the agent stopped out of service for its other hold. The one marker changes hands, so the
        unit is not started in between, and the pause keeps the time it began."""
        name, was = runner["name"], current["hold"]
        kept = {key: value for key, value in current.items() if key not in ("path", "tier")}
        self._disk_mark(HOLDS[was]["held"], name, False)
        write_marker(self._marker_path(runner), dict(kept, hold=hold, reason=reason, **facts))
        self._disk_mark(HOLDS[hold]["held"], name, True)
        self.results.append({"action": "drain", "target": name, "actor": SELF_ACTOR, "reason": reason,
                             "result": f"still paused: {HOLDS[was]['back']}, but {HOLDS[hold]['while']}"})

    def _release_stopped_vm(self, runner: dict, hold: str) -> None:
        """Give up the agent's own marker on a VM that stopped. The watchdog does not boot an Incus VM that has a
        marker: holding it would keep it down for good, and a stopped VM takes no jobs anyway. Let it boot; once
        it runs, it is looked at and paused again. A Lima VM is started by its owner, and its runner unit with
        it: the marker would then say paused of a runner that is up. The agent boots neither."""
        back = ("its runner unit starts with the VM" if runner.get("kind") == "lima" else "the watchdog boots it")
        with self._intent_guard(runner, hold), self._exclusive(runner):
            if self._hold_of(self._read_marker(runner)) == hold and self._vm_stopped(runner):
                self._disk_mark(HOLDS[hold]["held"], runner["name"], False)
                self._marker_path(runner).unlink(missing_ok=True)
                self.results.append({"action": "resume", "target": runner["name"], "actor": SELF_ACTOR,
                                     "result": f"released: its VM stopped while paused {HOLDS[hold]['for']}; "
                                               f"{back}, and it is paused again if {HOLDS[hold]['still']}"})

    def _own_pause(self, runner: dict, hold: str, reason: str, status: dict, **facts) -> None:
        """Take a runner out of service with the agent's own marker for `hold` (disk_reserve, tier): the guards
        both holds share. Not after a person's override, not a unit someone stopped, only where the stop is
        graceful, only while the runner has no job; then, in one locked step, only if no marker appeared, the
        cause still stands and the unit is still up. `status["waiting"]` says what it waits for otherwise."""
        name = runner["name"]
        if name in getattr(self, HOLDS[hold]["overrides"]):
            status["waiting"] = "override"  # a person resumed it while it was held
            return
        if self._unit_state(runner) not in ACTIVE_STATES:
            status["waiting"] = "stopped"  # stopped by someone: nothing to take out of service
            return
        kind, why = runner.get("kind", "systemd"), ""
        if kind == "systemd":
            graceful = (self.shutdown.get(name) or {}).get("state") == "ok"
        elif kind == "launchd":  # launchd kills what has not exited in its ExitTimeOut: only where that is enough
            graceful, why = self._launchd_graceful(runner, fresh=True)
        elif kind == "lima":
            # Nothing but the unit's own stop ends this runner, so the unit has to let it use its grace. Read
            # again in the guest just before the stop (_progress_guest_drain).
            graceful, why = self._lima_graceful(runner)
        else:  # the guest's runner config, which the agent does not reconcile: read it
            grace = self._runner_facts(runner)["grace"]
            graceful = grace is not None and grace >= MIN_GRACE
        if not graceful:
            # forgejo-runner cancels its job on a stop unless shutdown_timeout lets it finish: until it does, a job
            # taken between the idle probe and the stop would be cut. Never paused, then; a person decides.
            status["waiting"] = "graceful stop"
            if why:
                status["reason"] = clean_text(why)
            return
        if self._working(runner):
            status["waiting"] = "idle"  # its job runs on
            return
        with self._intent_guard(runner, hold), self._exclusive(runner):
            if self._read_marker(runner) is not None or not self._hold_stands(runner, hold) \
                    or self._unit_state(runner) not in ACTIVE_STATES:
                return  # a control got there first, the cause is gone, or someone stopped it
            marker = self._marker_path(runner)
            write_marker(marker, {"actor": SELF_ACTOR, "reason": reason, "hold": hold, **facts,
                                  "at": int(time.time()), "boot": self._boot_time(runner), "state": "draining",
                                  **self._marker_unit(runner)})
            self._disk_mark(HOLDS[hold]["held"], name, True)  # after the write: a failed write is no hold to lose
            self.results.append({"action": "drain", "target": name, "actor": SELF_ACTOR, "reason": reason,
                                 "result": f"paused: marker written at {marker}"})
            self._progress_drain(runner)  # probes idle again and stops it, or leaves it draining
        status.pop("waiting", None)
        self._set_held(runner, status)

    def _held_state(self, runner: dict) -> str:
        detail = self._read_marker(runner) or {}
        return "paused" if detail.get("state") == "stopped" and not self._draining(runner) else "draining"

    def _set_held(self, runner: dict, status: dict) -> None:
        """Say in `status` where the agent's own pause stands: `paused`, or `draining`, which for a launchd
        runner already told to stop is `waiting: unload`."""
        if runner.get("kind") == "lima" and self._read_marker(runner) is None:
            # Given back as it was about to be stopped: read again just then, its stop was not graceful
            # (_progress_drain). In service, and not paused until that reads otherwise.
            status.setdefault("state", "waiting")
            status["waiting"] = "graceful stop"
            why = self._lima_graceful(runner)[1]
            if why:
                status["reason"] = clean_text(why)
            return
        status["state"] = self._held_state(runner)
        if runner.get("kind") == "launchd" and status["state"] == "draining" \
                and (self._read_marker(runner) or {}).get("stop_issued"):
            status["waiting"] = "unload"

    def _own_release(self, runner: dict, hold: str, detail: dict, status: dict, *, needed: bool, reason: str,
                     wait: bool = True, successor=None) -> None:
        """Look after the agent's own pause for `hold`: finish its drain while it is still `needed`, else give
        the runner back, starting only what the agent stopped.

        A runner someone started or stopped meanwhile is theirs (an override while the hold is still needed); a
        unit its machine's reboot started is drained again. With `wait`, a runner that was stopped stays so until
        the pause is DISK_MIN_HOLD old. `successor(runner, marker)` may keep a stopped runner out for the agent's
        other hold instead of starting it. `reason` is the audit's word for why the runner is given back.
        """
        name, words = runner["name"], HOLDS[hold]
        held, overrides = words["held"], words["overrides"]
        self._disk_mark(held, name, True)  # e.g. a marker from before a restart that lost the state file
        unit_state = self._unit_state(runner)
        if runner.get("kind") == "lima" and unit_state == "vm stopped":
            # Not `Stopped` (released before this), yet not running: Broken, missing, or Lima could not say. The
            # runner inside may be up or down, so the marker stays and nothing is started until Lima can say.
            raise RuntimeError(f"its Lima VM {runner['vm']} is neither running nor known to be stopped; "
                               "its pause is kept as it is")
        stopped = detail.get("state") == "stopped" and not self._draining(runner)
        systemd = runner.get("kind", "systemd") == "systemd"
        launchd = runner.get("kind") == "launchd"  # a disabled job stays out over a reboot: none to drain again
        # A launchd job the agent saw unloaded and that launchd has again was loaded by a person, whether they
        # enabled it first or forced it (`launchctl load -F`, which leaves it disabled): theirs, never booted out.
        forced = launchd and stopped and unit_state == "disabled"
        if stopped and (unit_state in ACTIVE_STATES or forced):
            boot = self._boot_time(runner)
            booted = boot is not None and boot != detail.get("boot") and boot > detail.get("at", boot)
            with self._intent_guard(runner, hold), self._exclusive(runner):
                current = self._read_marker(runner)
                if self._hold_of(current) != hold:
                    return
                if booted and needed:
                    # The machine rebooted and started the enabled unit: nobody resumed it. Drain it again.
                    rearmed = dict(current, state="draining", boot=boot, guest_stop_verified=False)
                    rearmed.pop("stop_issued", None)
                    write_marker(self._marker_path(runner), rearmed)
                    self.results.append({"action": "drain", "target": name, "actor": SELF_ACTOR,
                                         "reason": current.get("reason"),
                                         "result": f"the unit started at boot while {words['while']}: "
                                                   "paused again once idle"})
                    status["state"] = "draining"
                    return
                # Started by hand after the agent stopped it: a person's call, while the hold is still needed.
                if forced:  # the agent's own disable goes with its marker, so the job they loaded outlasts a reboot
                    self.execute("launchctl", "enable", f"{runner.get('domain', 'system')}/{runner['label']}")
                self._disk_mark(held, name, False)
                self._marker_path(runner).unlink(missing_ok=True)
            if needed:
                self._disk_mark(overrides, name, True)
            status.update(state=words["out"] if needed else "ok", **({"waiting": "override"} if needed else {}))
            self.results.append({"action": "resume", "target": name, "actor": SELF_ACTOR,
                                 "result": f"released: {runner.get('unit') or runner.get('label')} was started "
                                           f"while paused {words['for']}"
                                           + (f"; not paused {words['for']} again {words['until']}" if needed else "")})
            return
        unloading = False  # a launchd runner the agent told to stop: _progress_drain sees when it is out
        if (systemd or launchd) and not stopped and unit_state not in ACTIVE_STATES:
            with self._intent_guard(runner, hold), self._exclusive(runner):
                current = self._read_marker(runner)
                if self._hold_of(current) != hold or current.get("state") == "stopped":
                    return
                unloading = launchd and bool(current.get("stop_issued"))
                if current.get("stop_issued") and not launchd:
                    # The agent's own stop, whose marker update was lost (a full disk, a restart): finish it.
                    write_marker(self._marker_path(runner), dict(current, state="stopped"))
                    status["state"] = "paused"
                    return
                if not unloading:
                    # The agent's drain was still waiting for idle when someone stopped the unit: theirs, left
                    # stopped.
                    self._disk_mark(held, name, False)
                    self._marker_path(runner).unlink(missing_ok=True)
            if not unloading:
                status.update(state=words["out"] if needed else "ok", **({"waiting": "stopped"} if needed else {}))
                return
        if needed:
            if not stopped and (unloading or not self._working(runner)):
                with self._intent_guard(runner, hold), self._exclusive(runner):
                    if self._hold_of(self._read_marker(runner)) == hold:
                        self._progress_drain(runner)  # the job that held it ended: stop it now
            self._set_held(runner, status)
            return
        if stopped and wait and time.time() - detail.get("at", 0) < DISK_MIN_HOLD:
            status.update(state="paused", waiting="minimum hold")
            return
        prefix = self._guest(runner) if runner.get("kind") in GUEST_KINDS else ()
        with self._intent_guard(runner, hold), self._exclusive(runner):
            current = self._read_marker(runner)
            if self._hold_of(current) != hold:
                return  # a control replaced or removed it meanwhile; the next pass sees that
            if not systemd:  # the report loop may have stopped it since the read above, which only this shows
                unit_state = self._unit_state(runner)
            issued = (systemd or launchd) and (current.get("state") == "stopped" or bool(current.get("stop_issued")))
            if current.get("state") == "draining" and not self._unverified_guest_stop(runner, current) \
                    and unit_state in ACTIVE_STATES and not issued:
                result = f"resumed: {words['back']}; the runner was never stopped"
            else:
                if successor is not None and successor(runner, current):
                    status["state"] = "ok"  # this hold is over; the other one keeps the runner out
                    return
                if launchd:
                    if unit_state != "inactive" and current.get("state") == "draining" and current.get("stop_issued"):
                        # Still loaded: it finishes the job it took as it was told to stop. Loading it again now
                        # would be undone by that bootout, so it is started once launchd has let go of it.
                        self._launchd_bootout(runner, f"{runner.get('domain', 'system')}/{runner['label']}")
                        status.update(state="draining", waiting="unload")
                        return
                    if unit_state != "inactive":
                        # Seen unloaded, and loaded again since the look above: a person's start, which the next
                        # pass records. Only a drain whose stop is still under way is ever booted out.
                        status["state"] = "waiting"
                        return
                    self._launchd_start(runner)
                    result = f"resumed: {runner['label']} is enabled and started again"
                else:
                    result = self._start_conditions(prefix, runner["unit"])
                    if result.startswith("held:"):
                        status.update(state="paused", held=result)
                        return
                    if issued or unit_state not in ACTIVE_STATES:
                        self.execute(*prefix, "systemctl", "start", "--no-block", runner["unit"])
            # Forget the hold before the marker goes, so its absence is never read as someone else's resume;
            # the start comes first, so a failed start keeps the marker and is retried.
            self._disk_mark(held, name, False)
            self._marker_path(runner).unlink(missing_ok=True)
        status["state"] = "ok"
        self.results.append({"action": "resume", "target": name, "actor": SELF_ACTOR, "reason": reason,
                             "result": result})

    # -- runner tiers ----------------------------------------------------------------
    def receive_tiers(self, answer) -> None:
        """Keep what the collector says of each runner's tier, from its answer to a report (cifleet/runner_tiers.py).

        Desired state, not a command: `runners` says of each runner of this host whether its tier holds it now
        (`hold`, with the tier and why), wants it (`wanted`) or is about to hold it (`closing`), and `age` how
        many seconds ago that was decided, counted on from here on this host's own clock. A runner the answer
        leaves out, and every runner of a `pending` answer (a collector that has not judged yet), keeps what was
        last heard of it, which grows old. A version 1 answer lists only the runners to `hold`: every other
        runner is wanted. An answer without runner tiers (an older collector, or one with none), or one this
        agent cannot read, is no decision at all.
        """
        if isinstance(answer, dict) and answer.get("pending") is True:
            return
        hold = answer.get("hold") if isinstance(answer, dict) else None
        said = answer.get("runners") if isinstance(answer, dict) else None
        age = answer.get("age") if isinstance(answer, dict) else None
        if (not isinstance(hold, dict) or isinstance(age, bool) or not isinstance(age, (int, float))
                or not 0 <= age <= 86400 or not isinstance(said, (dict, type(None)))):
            self.tier_said, self.tier_off = {}, True
            return
        if said is None:  # version 1
            said = {runner["name"]: {"state": "wanted"} for runner in self.config.get("runners", [])}
            said.update({name: dict(entry, state="hold") for name, entry in hold.items() if isinstance(entry, dict)})
        made, heard = time.monotonic() - age, dict(self.tier_said)
        for name, entry in said.items():
            if not isinstance(name, str) or not isinstance(entry, dict) or entry.get("state") not in TIER_STATES:
                continue
            tier, reason = entry.get("tier"), entry.get("reason")
            tier = tier if isinstance(tier, str) and TIER_NAME.fullmatch(tier) else None
            if entry["state"] == "hold" and tier is None:
                continue  # a hold this agent cannot name holds nothing
            heard[name] = (made, {"state": entry["state"], "tier": tier,
                                  "reason": clean_text(reason, 300) if isinstance(reason, str) else ""})
        self.tier_said, self.tier_off = heard, False

    def _tier_state(self, name: str):
        """What the collector says of this runner's tier now; None when that is older than TIER_FRESH or was
        never said."""
        heard = self.tier_said.get(name)
        if heard is None or time.monotonic() - heard[0] > TIER_FRESH:
            return None
        return heard[1]

    def _tier_wish(self, runner: dict):
        """{"tier", "reason"} while the collector holds this runner for its tier, on a fresh decision."""
        said = self._tier_state(runner["name"])
        return said if said and said["state"] == "hold" else None

    @staticmethod
    def _tier_reason(wish: dict) -> str:
        return (f"tier {wish['tier']} closed" + (f": {wish['reason']}" if wish["reason"] else "")
                + "; resumes by itself when jobs back up")

    def _tier_unsupported(self, runner: dict) -> str:
        """Why the agent pauses no runner of this kind for its tier: it pauses only what it can drain and see idle."""
        kind = runner.get("kind", "systemd")
        if self.is_mac and kind == "systemd":
            return "this agent drains no host-mode unit on macOS"
        return {"standby": "the standby controller owns the backup's drain, and the agent cannot see it idle",
                "incus": "this agent does not drain the runner's VM",
                }.get(kind, f"there is no drain for a {kind} runner")

    def hold_tiers(self, only: set | None = None) -> None:
        """Keep each runner the collector holds for its runner tier out of service, and give back every other.

        The collector decides which runners a closed tier holds (cifleet/runner_tiers.py) and answers every
        report with them. The agent pauses such a runner the way it pauses one short of disk, with the same
        guards (_own_pause): its own marker (actor ci-fleet-agent, hold tier, the reason in words), only while
        the runner is idle, only where the stop is graceful, never over anyone's marker, never a unit someone
        stopped. The kinds (_tier_runners) are the disk reserve's, host-mode units and Incus VMs whose runner
        unit it drains, and two the disk reserve does not cover: the runner unit inside a Lima VM, which is
        stopped in the guest like an Incus runner's while the VM stays up, and a launchd runner, which is
        disabled and booted out. Any other kind the collector lists (the Apple standby, whose controller owns
        its drain) is reported `unsupported` and left alone, and so is a Lima runner whose unit cannot be told.

        A stop is graceful for a Lima runner when its guest's shutdown_timeout is at least MIN_GRACE and its
        unit lets it use that time (TimeoutStopSec longer than it, a stop that signals the runner alone); for a
        launchd runner when its plist's ExitTimeOut is longer than its shutdown_timeout and it has only `host`
        labels (_launchd_stop_fault).
        Otherwise the runner stays in service as `waiting: graceful stop`, with the reason.

        It resumes a runner as soon as a fresh decision says it is not held: a job is waiting, so there is no
        minimum pause. One short of job disk then stays out for the disk reserve instead (_tier_to_disk), as
        one whose space returns while its tier is closed stays out for the tier (_disk_to_tier): one marker,
        whose `hold` names the reason that keeps the runner out now. A runner the disk reserve holds is not
        held for its tier as well.

        Fail open: what the collector said of a runner is acted on for TIER_FRESH seconds. Without that (the
        collector is unreachable, answers without runner tiers, or stopped judging) the runner is not paused,
        and one held for a tier is given back, once its pause is DISK_MIN_HOLD old. This release asks nobody:
        the claims ledger is the collector's. Only a process that has just started waits, for at most
        TIER_FRESH, to hear of a runner for the first time before it does that.

        When its own marker goes or is replaced, or the unit is started by hand, that is a person's call: the
        runner is not paused for its tier again until the collector has said `wanted` of it once. On a guarded
        host the change is admitted as its own intent (`tier`), as the disk reserve's is.
        """
        if self.config.get("role", "host") != "host":
            return
        self._load_state()
        starting = not self.tier_off and time.monotonic() - self.tier_started <= TIER_FRESH
        drained = {runner["name"] for runner in self._tier_runners()}
        for runner in list(self.config.get("runners", [])):
            name = runner["name"]
            if only is not None and name not in only:
                continue
            said = self._tier_state(name)
            if name not in drained:
                if said and said["state"] == "hold":
                    self.tier[name] = {"kind": runner.get("kind", "systemd"), "tier": said["tier"],
                                       "state": "unsupported", "reason": self._tier_unsupported(runner),
                                       "at": int(time.time())}
                else:
                    self.tier.pop(name, None)
                continue
            if said is None and starting and name not in self.tier_said:
                continue  # what the markers say may still be what the collector wants
            try:
                self._hold_tier(runner, said)
            except RunnerBusy:
                continue  # a control holds this VM: looked at again on the next pass
            except Exception as error:  # noqa: BLE001 - one runner's failure never stops the others or the report
                entry = self.tier.setdefault(name, {})
                entry["state"] = "error"
                entry["error"] = f"{type(error).__name__}: {error}"[:200]

    def _hold_tier(self, runner: dict, said) -> None:
        """`said` is what the collector says of the runner now (_tier_state), None without a fresh word."""
        name, kind = runner["name"], runner.get("kind", "systemd")
        with self._exclusive(runner):  # never read a marker while a control or the drain rewrites it
            detail = self._read_marker(runner)
        mine = self._hold_of(detail) == TIER_HOLD
        wish = said if said and said["state"] == "hold" else None
        if mine and kind in GUEST_KINDS and self._vm_stopped(runner):
            self._release_stopped_vm(runner, TIER_HOLD)
            self.tier[name] = {"kind": kind, "state": "vm stopped", "at": int(time.time())}
            return
        if name in self.tier_held and not mine:
            # Our marker was removed or replaced by someone else: their decision stands while the tier is closed.
            self._disk_mark("tier_held", name, False)
            if wish and self._hold_of(detail) is None:  # not the disk reserve taking the marker over
                self._disk_mark("tier_overrides", name, True)
                self.results.append({"action": "resume", "target": name, "actor": SELF_ACTOR,
                                     "result": "tier hold overridden: the agent's pause was ended by someone else; "
                                               "not paused for its tier again until the collector has wanted it once"})
        if said and said["state"] == "wanted":
            # Only its own word ends the override: a runner a restarted collector has not judged yet, or one
            # whose closing time runs again, was not wanted.
            self._disk_mark("tier_overrides", name, False)
        if kind == "lima" and (mine or (wish and detail is None)):
            unit, why = self._lima_unit(runner, detail if mine else None)
            if unit is None and mine:
                raise RuntimeError(why)  # its own pause cannot be looked after until the unit is known again
            if unit is None:
                self.tier[name] = {"kind": kind, "tier": wish["tier"], "state": "unsupported",
                                   "reason": clean_text(why, 300), "at": int(time.time())}
                return
            runner = dict(runner, unit=unit)
        if not mine and not wish:
            if said is not None:
                self.tier[name] = {"kind": kind, "state": "ok", "at": int(time.time())}
            elif name in self.tier_said:  # the collector spoke of it, and that grew old: nothing is held on it
                self.tier[name] = {"kind": kind, "state": "stale decision", "at": int(time.time())}
            else:
                self.tier.pop(name, None)
            return
        status = {"kind": kind, "tier": (wish or detail).get("tier"), "at": int(time.time())}
        if said is None:
            status["decision"] = "stale"
        self.tier[name] = status
        if mine:
            why = f"tier {detail.get('tier')}: " + ("the collector wants the runner in service" if said is not None
                                                    else "no fresh decision from the collector")
            self._own_release(runner, TIER_HOLD, detail, status, needed=bool(wish), reason=why,
                              wait=said is None, successor=self._tier_to_disk)
        elif detail is not None:
            # An operator's or the controller's drain, the disk reserve, a reconfiguration: theirs to end.
            status.update(state="waiting", waiting="another pause")
        else:
            status["state"] = "waiting"
            self._own_pause(runner, TIER_HOLD, self._tier_reason(wish), status, tier=wish["tier"])
        if status.get("waiting") == "override":
            status["state"] = "override"  # a person resumed it while its tier was closed
            del status["waiting"]

    # -- launchd runners ---------------------------------------------------------------
    def _launchd_state(self, runner: dict) -> str:
        """What launchd says of the runner's job: `active` while it is loaded and enabled, `disabled` while it is
        loaded and disabled (a bootout under way, or someone's `launchctl disable`), `inactive` once it is not
        loaded. Raises when launchd cannot be asked: its state is never guessed."""
        domain, label = runner.get("domain", "system"), runner["label"]
        listed = self.execute("launchctl", "print-disabled", domain)
        disabled = re.search(r'"%s" => (true|disabled)' % re.escape(label), listed) is not None
        shown = self.execute("launchctl", "print", f"{domain}/{label}", check=False)
        if not shown.startswith("exit "):
            return "disabled" if disabled else "active"
        if shown.startswith(f'exit 113: Bad request.\nCould not find service "{label}" in domain '):
            return "inactive"
        raise RuntimeError(f"launchctl print {domain}/{label}: {clean_text(shown, 120)}")

    def _launchd_working(self, runner: dict) -> bool:
        """Whether a launchd runner has a job: its jobs are child processes of the runner. Idle only when the
        runner's own process is seen and has no descendant; a listing that fails or does not show it is not idle."""
        roots = {}
        try:
            tree = self._mac_trees(roots).get(runner["name"])
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            return True
        own = roots.get(runner["name"])
        return not tree or not own or any(pid not in own for pid, _, _ in tree)

    def _launchd_started(self, runner: dict) -> float | None:
        """When the runner's process started (the oldest, were there several); None when that cannot be read."""
        match, ages = runner.get("match"), []
        if not match:
            return None
        try:
            listed = self.execute("ps", "-A", "-o", "etime=,command=")
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return None
        for line in listed.splitlines():
            parts = line.split(None, 1)
            found = re.fullmatch(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)", parts[0]) if len(parts) == 2 else None
            if found and match in parts[1]:
                days, hours, minutes, seconds = (int(part or 0) for part in found.groups())
                ages.append(((days * 24 + hours) * 60 + minutes) * 60 + seconds)
        return time.time() - max(ages) if ages else None

    def _launchd_stop_fault(self, runner: dict) -> str | None:
        """Why unloading this launchd runner could cut a job; None when it cannot.

        `launchctl bootout` sends SIGTERM and kills the job ExitTimeOut seconds later: 5 where the plist names
        none, as `launchctl print` shows of such a job (`exit timeout = 5`). On SIGTERM forgejo-runner stops
        fetching and gives its job `shutdown_timeout` to end. So a stop is graceful only when the plist carries
        an ExitTimeOut longer than that shutdown_timeout (0 is launchd's word for no limit), read from the `-c`
        config of its ProgramArguments, and the shutdown_timeout is at least MIN_GRACE. Both files must be
        older than the runner's process, which read its config when it started; and where launchd shows the
        exit timeout it loaded the job with, that must be the plist's.
        The plist belongs to whoever installed the runner: it is read here, never written.

        The runner is seen idle by its processes alone (_launchd_working), which shows a job only where it
        runs on the host. So every label must be a `host` label: a job in a container has no process under
        the runner, and one could be cut while the runner looked idle.
        """
        try:
            plist = Path(runner["plist"])
            info = plistlib.loads(plist.read_bytes())
        except Exception:  # noqa: BLE001 - plistlib raises many things for a bad file; none is a graceful stop
            return "its plist cannot be read"
        limit = info.get("ExitTimeOut") if isinstance(info, dict) else None
        if type(limit) is not int or limit < 0:
            return ("its plist has no ExitTimeOut, so launchd kills the runner 5 s after it is told to stop, "
                    "with any job it took meanwhile")
        args = info.get("ProgramArguments")
        args = [str(arg) for arg in args] if isinstance(args, list) else []
        named = flag_value(args, "--config") or flag_value(args, "-c")
        workdir = info.get("WorkingDirectory")
        config = Path(workdir if isinstance(workdir, str) and workdir else "/") / named if named else None
        try:
            if config is None or not config.is_absolute() or config.stat().st_size > EXECUTION_BYTES:
                return "its runner config cannot be found from its plist"
            text = config.read_text(errors="replace")
            changed = max(when for path in (plist, config) for entry in (path.stat(), path.lstat())
                          for when in (entry.st_mtime, entry.st_ctime))
        except OSError as error:
            return f"its runner config cannot be read ({error})"[:160]
        shown = runner_config.shutdown_timeout(text)
        grace = runner_config.parse_go_duration(shown or "0")
        if grace is None or grace < MIN_GRACE:
            return f"its shutdown_timeout ({shown or 'unset'}) is shorter than {MIN_GRACE} s"
        if limit and limit <= grace:
            return f"its plist's ExitTimeOut ({limit} s) does not outlast its shutdown_timeout ({shown})"
        work = runner.get("work") or (workdir if isinstance(workdir, str) else "")
        labels = (runner_config.execution(text, registration_labels(Path(work)) if work else []) or {}).get("labels")
        if not labels:
            return "its labels cannot be read, so whether its jobs run where the agent sees them is not known"
        hidden = sorted(f"{name}:{scheme}" for name, scheme in labels.items() if scheme != "host")
        if hidden:
            return (f"its label {', '.join(hidden)[:80]} does not run on the host: such a job is no process of the "
                    "runner, so the agent cannot see when the runner is idle")
        started = self._launchd_started(runner)
        if started is None:
            return "its process cannot be seen, so whether it runs with this plist and config is not known"
        if changed >= started - 2:
            return "its plist or config changed since the runner started: reload the job so both apply"
        try:
            loaded = self.execute("launchctl", "print", f"{runner.get('domain', 'system')}/{runner['label']}",
                                  check=False)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            return f"launchd could not be asked about its job ({error})"[:160]
        found = re.search(r"^\s*exit timeout = (\d+)\s*$", loaded, re.M)
        if found and int(found.group(1)) != limit:
            return (f"launchd loaded its job with an exit timeout of {found.group(1)} s, not the plist's {limit} s: "
                    "reload the job")
        return None

    def _launchd_graceful(self, runner: dict, fresh: bool = False) -> tuple:
        """(whether unloading the runner lets it finish a job, why not). The report reuses an answer for
        EXECUTION_RETRY seconds; every stop asks again (`fresh`)."""
        cached = self.launchd_grace.get(runner["name"])
        now = time.monotonic()
        if cached and not fresh and 0 <= now - cached[0] < EXECUTION_RETRY:
            return cached[1]
        fault = self._launchd_stop_fault(runner)
        self.launchd_grace[runner["name"]] = (now, (fault is None, fault or ""))
        return fault is None, fault or ""

    def _progress_launchd_drain(self, runner: dict, marker: Path, detail: dict) -> bool:
        """Unload a draining launchd runner once it is idle; whether it is out. Under the agent lock.

        launchd restarts a KeepAlive job that exits, so the stop is `launchctl disable` (which also keeps it
        out over a reboot) and `bootout`. The bootout returns only when the runner has exited, up to its
        ExitTimeOut later, so it is issued on a thread of its own and never waited for here: the runner reads
        as draining until launchd no longer has the job, and only then as stopped.
        """
        service = f"{runner.get('domain', 'system')}/{runner['label']}"
        if detail.get("stop_issued"):
            if not self._launchd_unloaded(runner):
                self._launchd_bootout(runner, service)  # again if the last one is gone (an agent restart, a failure)
                return False
            if not detail.get("resume_pending"):
                return True
            # A person resumed it while it was still unloading (_perform): it is out now, so it is started.
            self._launchd_start(runner)
            marker.unlink(missing_ok=True)
            self.results.append({"action": "resume", "target": runner["name"], "actor": detail.get("actor"),
                                 "reason": detail.get("reason"),
                                 "result": f"resumed: {runner['label']} had unloaded and is enabled and started again"})
            return False
        hold = self._hold_of(detail)
        graceful, why = self._launchd_graceful(runner, fresh=True)
        if not graceful:
            if not hold and detail.get("open") != why:  # an operator's drain: say once why it does not stop
                detail["open"] = why
                write_marker(marker, detail)
                self.results.append({"action": "drain", "target": runner["name"], "actor": detail.get("actor"),
                                     "result": f"not stopped, and still taking jobs: {why}"[:300]})
            return False
        if self._launchd_working(runner):
            return False
        time.sleep(IDLE_CONFIRM)
        if self._launchd_working(runner):
            return False
        if hold and not self._hold_stands(runner, hold):
            return False  # its tier opened meanwhile: released there
        self.launchd_grace.pop(runner["name"], None)
        try:
            self._issue_stop(runner, marker, detail, stop=("launchctl", "disable", service))
        except (RuntimeError, subprocess.TimeoutExpired):
            if not self._disable_landed(runner, service):
                raise  # launchd has the job enabled: no stop happened (_progress_drain says so and retries)
        self._launchd_bootout(runner, service)
        return False

    def _disable_landed(self, runner: dict, service: str) -> bool:
        """After a `launchctl disable` that failed or timed out: whether the job may be disabled all the same.

        The command can fail after launchd took it. Disabled, the pause goes on as issued: the marker keeps
        `stop_issued`, so the job is never left disabled with nothing that says who did it. When launchd cannot
        say, the job is enabled again and that is read back; only a job read as enabled counts as not stopped.
        """
        flag = self._launchd_flag(runner)
        if flag is None:
            try:
                self.execute("launchctl", "enable", service)
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                pass
            flag = self._launchd_flag(runner)
        return flag is not False

    def _launchd_bootout(self, runner: dict, service: str) -> None:
        """Tell launchd to unload the runner, without waiting for it: one bootout at a time for each runner, and
        one that returned while the job is still loaded is issued again only after BOOTOUT_RETRY seconds."""
        thread, issued = self.bootouts.get(runner["name"]) or (None, None)
        now = time.monotonic()
        if thread is not None and (thread.is_alive() or 0 <= now - issued < BOOTOUT_RETRY):
            return

        def unload():
            try:
                said = self.execute("launchctl", "bootout", service, timeout=BOOTOUT_WAIT, check=False)
            except Exception as error:  # noqa: BLE001 - the next pass sees the job still loaded and asks again
                said = f"{type(error).__name__}: {error}"
            if said.startswith(("exit ", "TimeoutExpired", "RuntimeError", "OSError")):
                print(f"ci-fleet-agent: bootout {service}: {clean_text(said)}", flush=True)

        thread = threading.Thread(target=unload, name=f"bootout-{runner['name']}", daemon=True)
        self.bootouts[runner["name"]] = (thread, now)
        thread.start()

    # -- shutdown policy ---------------------------------------------------------
    def reconcile_runners(self) -> None:
        """Make each host-mode runner's `runner.shutdown_timeout` fit its unit's TimeoutStopSec.

        forgejo-runner cancels its job on SIGTERM when shutdown_timeout is 0,
        whatever the unit's TimeoutStopSec says. The file is read only at
        start-up, so an active runner is drained through the ordinary pause
        marker (progress_drains stops it once idle), edited while stopped, then
        started again. The same cycle restarts a runner still mapping
        libraries a package upgrade replaced (needrestart is told to leave
        runners alone). Invariant: an agent-owned marker never outlives the
        need for it, so a runner is never left stopped (_release_own_drain).
        """
        self.reconciled_at = time.monotonic()
        if self.is_mac:
            return
        host = self.config.get("role", "host") == "host"
        self._load_state()
        if host:
            self._observe_services()
        for runner in self.config.get("runners", []):
            if runner.get("kind", "systemd") != "systemd":
                continue
            try:
                if host:
                    self._reconcile_shutdown(runner)
                else:  # a guest reports what is stale but changes nothing: the host agent owns the controls
                    self._observe_restart(runner)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                self.shutdown[runner["name"]] = {"state": f"error: {error}"[:200]}

    def _state_path(self) -> Path:
        return self.state_dir / "reconcile.json"

    def _load_state(self) -> None:
        with self.state_lock:
            self._load_state_locked()

    def _load_state_locked(self) -> None:
        if self.state_loaded:
            return
        self.state_loaded = True
        try:
            data = json.loads(self._state_path().read_text())
            self.backoff = {k: float(v) for k, v in (data.get("backoff") or {}).items()}
            self.restarted = {k: list(v) for k, v in (data.get("restarted") or {}).items()}
            self.disk_overrides = {str(name) for name in (data.get("disk_overrides") or [])}
            self.disk_held = {str(name) for name in (data.get("disk_held") or [])}
            self.tier_overrides = {str(name) for name in (data.get("tier_overrides") or [])}
            self.tier_held = {str(name) for name in (data.get("tier_held") or [])}
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _save_state(self) -> None:
        # The report loop and the disk loop (disk reserves, runner tiers) both save: one writer at a time, from copies.
        with self.state_lock:
            path = self._state_path()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + ".new")
                tmp.write_text(json.dumps({"backoff": dict(self.backoff), "restarted": dict(self.restarted),
                                           "disk_overrides": sorted(set(self.disk_overrides)),
                                           "disk_held": sorted(set(self.disk_held)),
                                           "tier_overrides": sorted(set(self.tier_overrides)),
                                           "tier_held": sorted(set(self.tier_held))}))
                os.replace(tmp, path)
            except OSError:
                pass

    def _main_pid(self, unit: str) -> str:
        return self.execute("systemctl", "show", unit, "-p", "MainPID", "--value").strip()

    def _observe_restart(self, runner: dict) -> None:
        pid = self._main_pid(runner["unit"])
        self.restart_pending[runner["name"]] = self._stale_libraries(pid) if pid.isdigit() and int(pid) > 0 else []

    def _observe_services(self) -> None:
        """Docker and containerd are never restarted by package maintenance (every task container would die):
        say so when they are on replaced libraries. Reported only; restarting them is the operator's call."""
        for unit in ("docker.service", "containerd.service"):
            try:
                pid = self._main_pid(unit)
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                continue
            stale = self._stale_libraries(pid) if pid.isdigit() and int(pid) > 0 else []
            if stale:
                self.service_stale[unit] = stale
            else:
                self.service_stale.pop(unit, None)

    def reconcile_pending(self) -> bool:
        return any(entry.get("state", "").startswith(("drift", "restart")) for entry in self.shutdown.values())

    def _audit(self, runner: dict, text: str) -> None:
        self.results.append({"action": "reconcile", "target": runner["name"], "actor": SELF_ACTOR,
                             "reason": SELF_REASON, "result": text[:300]})

    def _read_marker(self, runner: dict):
        """None when there is no marker; {} when there is one this code cannot read."""
        marker = self._marker_path(runner)
        if marker is None or not marker.exists():
            return None
        try:
            detail = json.loads(marker.read_text())
        except (OSError, ValueError):
            return {}
        return detail if isinstance(detail, dict) else {}

    @staticmethod
    def _own(detail) -> bool:
        return isinstance(detail, dict) and detail.get("actor") == SELF_ACTOR and detail.get("reason") == SELF_REASON

    def _own_marker(self, runner: dict) -> bool:
        return self._own(self._read_marker(runner))

    def _release_own_drain(self, runner: dict) -> None:
        """Give our drain back: start the unit if it was (or is being) stopped, then drop the marker.

        A `stopped` marker always issues the start (a no-op on a running unit, queued behind a stop in
        flight), and the start comes first, so a failed start leaves the marker and is retried.
        """
        detail = self._read_marker(runner)
        if not self._own(detail):
            return
        state = self.execute("systemctl", "show", runner["unit"], "-p", "ActiveState", "--value").strip()
        stopped = detail.get("state") == "stopped" or bool(detail.get("stop_issued"))
        if stopped or state in ("inactive", "failed"):
            self.execute("systemctl", "start", "--no-block", runner["unit"])
        self._marker_path(runner).unlink(missing_ok=True)
        if stopped:
            self._audit(runner, "resumed the runner")

    def _stale_libraries(self, pid: str) -> list:
        """Replaced (deleted) libraries or executable the process still has mapped."""
        found = set()
        try:
            exe = os.readlink(str(self.proc / pid / "exe"))
            if exe.endswith(" (deleted)"):
                found.add(os.path.basename(exe[:-len(" (deleted)")]))
        except OSError:
            pass
        try:
            for line in (self.proc / pid / "maps").read_text().splitlines():
                path = line.rstrip()
                name = path[:-len("(deleted)")].rstrip() if path.endswith("(deleted)") else ""
                if name and re.search(r"/[^/]*\.so(\.[\w.]+)?$", name):
                    found.add(os.path.basename(name))
        except OSError:
            pass
        return sorted(found)[:5]

    def _shutdown_plan(self, runner: dict, props: dict, status: dict):
        """None when nothing is needed, else what to apply. Raises when the file cannot be edited.

        All validation happens here, before any marker is placed.
        """
        timeout = runner_config.parse_systemd_timespan(props.get("TimeoutStopUSec", ""))
        path = runner_config.exec_config_path(props.get("ExecStart", ""), props.get("WorkingDirectory", ""))
        pid = props.get("MainPID", "0")
        reported = self._stale_libraries(pid) if pid.isdigit() and int(pid) > 0 else []
        self.restart_pending[runner["name"]] = reported
        if not reported and pid.isdigit() and int(pid) > 0:  # a stopped runner maps nothing, which proves nothing
            if self.restarted.pop(runner["name"], None) is not None:
                self._save_state()
        # A set this runner was already restarted for is reported but not cycled again: a library
        # that is unlinked as soon as it is mapped would otherwise restart the runner for ever.
        # While our own drain for that restart is still under way, it stands.
        own = self._read_marker(runner)
        waiting = self._own(own) and own.get("state") == "draining"
        stale = [] if reported == self.restarted.get(runner["name"]) and not waiting else reported
        if not path:
            raise ValueError("cannot resolve the config file from the unit's ExecStart")
        real = os.path.realpath(path)
        status["config"] = real
        want = None
        if timeout is None:  # infinity: any positive value is a bounded stop
            want = runner_config.format_go_duration(INFINITE_GRACE)
        else:
            want = runner_config.format_go_duration(max(timeout - (STOP_MARGIN if timeout > 2 * STOP_MARGIN else 0), 1))
        status["expected"] = want
        with open(real, newline="") as handle:
            text = handle.read()
        have = runner_config.shutdown_timeout(text)
        status["configured"] = have
        seconds = runner_config.parse_go_duration(have or "")
        limit = runner_config.parse_go_duration(want)
        # A value that covers any job lets a drain stop a busy runner at once (_stop_cuts): when the unit's stop
        # timeout leaves room for that, anything shorter is drift too.
        job = runner_config.job_limit(text)
        least = job if job is not None and job <= limit else min(MIN_GRACE, limit)
        fine = seconds is not None and seconds >= least and (timeout is None or seconds <= limit)
        new_text = None
        if not fine:
            new_text = runner_config.with_shutdown_timeout(text, want)  # ValueError: layout not editable
            if not os.access(os.path.dirname(real), os.W_OK):
                raise OSError(f"{os.path.dirname(real)} is not writable")
        if fine and not stale:
            status["state"] = "ok"
            self.audited.pop(runner["name"], None)
            return None
        return {"path": real, "text": text, "new_text": new_text, "want": want, "stale": stale, "reported": reported,
                "shown": have if have is not None else "unset"}

    def _reconcile_shutdown(self, runner: dict) -> None:
        name, unit = runner["name"], runner["unit"]
        native_guard=self._intent_guard(runner,'reconcile') if getattr(self.guarded,'contract_version',2)==3 else contextlib.nullcontext()
        with native_guard,self.lock:
            props = dict(line.partition("=")[::2] for line in self.execute(
                "systemctl", "show", unit, "-p", "TimeoutStopUSec", "-p", "ExecStart", "-p", "WorkingDirectory",
                "-p", "ActiveState", "-p", "MainPID").splitlines())
            status: dict = {}
            self.shutdown[name] = status
            detail = self._read_marker(runner)
            if self._own(detail) and detail.get("stop_issued") and props.get("ActiveState") == "deactivating":
                # Told to stop and finishing its job. Our marker stays until it has, so no other runner of this
                # host is taken out of service meanwhile.
                status["state"] = "restart: finishing its job first"
                return
            try:
                plan = self._shutdown_plan(runner, props, status)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                status["state"] = f"error: {error}"[:200]
                plan = None
            if plan is None:
                self._release_own_drain(runner)  # every exit without work to do gives our drain back
                return
            key = (plan["shown"], plan["want"], tuple(plan["stale"]))
            if self.audited.get(name) != key:
                self.audited[name] = key
                if plan["new_text"] is not None:
                    self._audit(runner, f"drift: runner.shutdown_timeout is {plan['shown']} in {plan['path']}, "
                                        f"wanted {plan['want']} (unit TimeoutStopSec less a margin)")
                if plan["stale"]:
                    self._audit(runner, "restart pending: still mapping replaced " + ", ".join(plan["stale"]))
            what = "drift" if plan["new_text"] is not None else "restart"
            detail = self._read_marker(runner)
            active = props.get("ActiveState") not in ("inactive", "failed")
            now = time.time()
            if detail is None:
                if self.backoff.get(name, 0) > now:
                    status.update(state=f"{what}: gave up draining; retrying later", retry_at=int(self.backoff[name]))
                elif not active:
                    self._apply_shutdown(runner, plan)  # stopped by hand: nothing to interrupt
                    status["state"] = "ok" if plan["new_text"] is not None else status.get("state", "")
                elif any(self._own_marker(other) for other in self.config["runners"]
                         if other is not runner and other.get("kind", "systemd") == "systemd"):
                    status["state"] = f"{what}: waiting its turn (one runner per host is reconfigured at a time)"
                else:
                    self._marker(self._marker_path(runner), {"actor": SELF_ACTOR, "reason": SELF_REASON},
                                 **self._marker_unit(runner))
                    if plan["stale"]:
                        self.restarted[name] = plan["reported"]  # restarted once for this set, never again
                        self._save_state()
                    self.progress_drains()
                    status["state"] = f"{what}: reconfiguring once idle"
                return
            own = self._own(detail)
            if own and detail.get("state") == "draining" and not detail.get("stop_issued") \
                    and now - detail.get("at", now) > DRAIN_BOUND:
                self._release_own_drain(runner)  # only a drain still waiting for idle is given up
                self.restarted.pop(name, None)  # not restarted after all: due again at the retry
                retry = now + DRAIN_RETRY
                self.backoff[name] = retry
                self._save_state()
                self._audit(runner, f"gave up: not idle within {DRAIN_BOUND // 3600}h; retrying after "
                                    + time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(retry)))
                status.update(state=f"{what}: gave up draining; retrying later", retry_at=int(retry))
                return
            if own and detail.get("state") == "stopped" and props.get("ActiveState") == "active":
                self._release_own_drain(runner)  # started by someone else (or the stop never queued)
                return
            if detail.get("state") == "stopped" and not active:
                try:
                    self._apply_shutdown(runner, plan)
                except (OSError, ValueError) as error:
                    status["state"] = f"error: {error}"[:200]
                if own:
                    self._release_own_drain(runner)
                return
            status["state"] = f"{what}: reconfiguring once idle" if own else f"{what}: waiting for the runner to stop"

    def _apply_shutdown(self, runner: dict, plan: dict) -> None:
        """Atomically replace the config (same mode and owner) with the edited text; no-op for a restart-only plan."""
        if plan["new_text"] is None:
            return
        target = plan["path"]
        info = os.stat(target)
        fd, staged = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".config.", suffix=".ci-fleet")  # O_EXCL, 0600
        try:
            with os.fdopen(fd, "w", newline="") as out:
                out.write(plan["new_text"])
                out.flush()
                os.fchmod(out.fileno(), stat.S_IMODE(info.st_mode))
                try:
                    os.fchown(out.fileno(), info.st_uid, info.st_gid)
                except PermissionError:
                    pass
                os.fsync(out.fileno())
            os.replace(staged, target)
        finally:
            if os.path.exists(staged):
                os.unlink(staged)
        self.shutdown[runner["name"]].update(configured=plan["want"], state="ok", applied=True)
        self._audit(runner, f"applied: runner.shutdown_timeout {plan['shown']} -> {plan['want']} in {target} "
                            "while the runner was stopped")

    # -- loop --------------------------------------------------------------------
    def push(self, body: dict) -> dict:
        target = self.config["collector"]
        if target.startswith("file:"):
            # An Incus runner guest: its egress ACL reaches only the forge, so it
            # leaves its report for the host agent to relay (relay_guests).
            path = Path(target[len("file:"):])
            path.parent.mkdir(parents=True, exist_ok=True)
            partial = path.with_suffix(".partial")
            partial.write_text(json.dumps(body))
            partial.replace(path)
            return {}
        token = self.config.get("token") or Path(self.config["token_file"]).read_text().strip()
        request = urllib.request.Request(self.config["collector"].rstrip("/") + "/api/agent",
                                         data=json.dumps(body).encode(), method="POST")
        request.add_header("Authorization", "Bearer " + token)
        request.add_header("Content-Type", "application/json")
        options={}
        if self.config.get('collector_ca_file'):
            from .transport import client_context
            options['context']=client_context(self.config['collector_ca_file'])
        with urllib.request.urlopen(request, timeout=10, **options) as response:
            return json.loads(response.read() or b"{}")

    def _owned_watchdog_state(self):
        native=getattr(self.guarded,'contract_version',2)==3
        default='/var/lib/ci-fleet-native-owner/state.json' if native else '/var/lib/plurx-runner-watchdog/state.json'
        path=Path(self.config.get('watchdog_state',default))
        try:
            fd=os.open(str(path),os.O_RDONLY | os.O_NONBLOCK | getattr(os,'O_NOFOLLOW',0))
            with os.fdopen(fd,'rb') as source:
                info=os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode & 0o022:return None
                maximum=4*1024*1024 if native else 262144
                raw=source.read(maximum+1)
            if len(raw)>maximum:return None
            value=json.loads(raw)
            return value if isinstance(value,dict) else None
        except (OSError,ValueError):return None

    def _recover_owner_results(self,state):
        from . import action_protocol as wire
        from .agent_executor import owner_result
        for command,phase in self.guarded.journal.pending():
            if phase not in ('held','executing') or 'owner_code_hash' not in command:continue
            record=state.get('guarded',{}).get(command['resource']['name'],{})
            if 'physical_host_id' in command:
                # Native owners retain earlier terminal records by command even when
                # the per-resource slot has advanced or holds an uncertain submission.
                record=state.get('commands',{}).get(command['command_id'],record)
            if not isinstance(record,dict):continue
            if (record.get('phase')!='terminal' or record.get('command_id')!=command['command_id']
                    or record.get('command_hash')!=wire.digest(command)):
                continue
            try:
                result=owner_result(record['receipt'],command,command['owner_code_hash'],wire.physical_member(command))
                self.guarded.journal.record_result(command['command_id'],result)
            except (ValueError,KeyError):continue

    def _owner_service(self,contract,resource):
        mapping=contract.mapping
        result={'resource_id':contract.resource_id,'contract_hash':contract.revision,'resource_uuid':resource['uuid'],
                'service_unit':mapping['service_unit'],'runner_uuid':mapping['runner_uuid'],'service_state':'not_running',
                'registration_matches':False,'capacity':None,'backoff_until':0,'owner_record':None}
        if resource['state']!='running':return result
        # The guest prints only registration UUID, slot count and service state;
        # registration credentials/configuration never cross the guest boundary.
        probe=r"""import json, os, re, signal, stat, subprocess, sys
def deadline(*_):raise TimeoutError('guest probe deadline')
signal.signal(signal.SIGALRM,deadline)
signal.setitimer(signal.ITIMER_REAL,1.5)
def bounded_file(path,maximum):
 fd=os.open(path,os.O_RDONLY|os.O_NONBLOCK|getattr(os,'O_NOFOLLOW',0))
 with os.fdopen(fd,'rb') as source:
  if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):raise ValueError('not regular')
  raw=source.read(maximum+1)
 if len(raw)>maximum:raise ValueError('oversized')
 return raw
def configured_uuid(raw,expected):
 # Only the literal connection layout is supported; never guess at YAML aliases.
 names=set();uuids=[];fields={};roots=set();runner_keys=set();root_key=None;server=False;connections=False;seen_server=False;seen_connections=False;connection=None
 for line in raw.decode().splitlines():
  if '\t' in line:raise ValueError('unsupported indentation')
  text=line.split('#',1)[0].rstrip()
  if not text.strip():continue
  depth=len(text)-len(text.lstrip());value=text.strip()
  if depth==0:
   root=re.fullmatch(r'([A-Za-z_][A-Za-z0-9_-]*):',value)
   if not root or root[1] in roots:raise ValueError('unsupported or duplicate root')
   root_key=root[1];roots.add(root_key)
   server=value=='server:';connections=False;connection=None
   if re.match(r'server\s*:',value) and not server:raise ValueError('unsupported server structure')
   if server:
    if seen_server:raise ValueError('duplicate server')
    seen_server=True
   continue
  if root_key=='runner' and depth==2:
   key=re.fullmatch(r'([a-z_]+):\s*(.*)',value)
   if not key or key[1] in runner_keys:raise ValueError('ambiguous runner option')
   runner_keys.add(key[1])
   if key[1]=='capacity' and not re.fullmatch('[1-9][0-9]*',key[2]):raise ValueError('unsupported capacity')
  if not server:continue
  if depth==2:
   connections=value=='connections:';connection=None
   if value.startswith('connections:') and not connections:raise ValueError('unsupported connections')
   if connections:
    if seen_connections:raise ValueError('duplicate connections')
    seen_connections=True
   elif not re.fullmatch(r'[a-z_]+:\s*[^*&{\[|>].*',value):raise ValueError('unsupported server option')
   continue
  if not connections:raise ValueError('unsupported server nesting')
  if depth==4:
   match=re.fullmatch(r'([A-Za-z0-9_.-]+):',value)
   if not match or match[1] in names:raise ValueError('ambiguous connection')
   connection=match[1];names.add(connection);fields[connection]=set()
   if len(names)>32:raise ValueError('connection bound')
  elif depth==6 and connection:
   match=re.fullmatch(r'([a-z_]+):\s*(.*)',value)
   if not match or match[1] in fields[connection]:raise ValueError('ambiguous connection field')
   key,scalar=match.groups();fields[connection].add(key)
   if not scalar or scalar[0] in '*&{[|>':raise ValueError('unsupported connection value')
   if key=='uuid':
    if len(scalar)>=2 and scalar[0] in '\"\x27' and scalar[-1]==scalar[0]:scalar=scalar[1:-1]
    if not re.fullmatch('[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}',scalar):raise ValueError('unsupported uuid')
    if scalar in uuids:raise ValueError('duplicate uuid')
    uuids.append(scalar)
  else:raise ValueError('unsupported connection nesting')
 if not names or any('uuid' not in fields[name] for name in names):raise ValueError('literal registration missing')
 return expected if expected in uuids else None
out={'uuid':None,'capacity':None,'state':'unknown'}
try:
 raw=bounded_file(sys.argv[1],16384)
 if len(raw)<=16384:
  try:candidate=json.loads(raw).get('uuid')
  except ValueError:
   if sys.argv[1]!=sys.argv[2] or len(sys.argv)!=5:raise
   candidate=configured_uuid(raw,sys.argv[4])
  if isinstance(candidate,str) and re.fullmatch('[0-9a-f-]{36}',candidate):out['uuid']=candidate
 raw=raw if sys.argv[1]==sys.argv[2] else bounded_file(sys.argv[2],65536)
 if len(raw)<=65536:
  inside=False; indent=None
  for line in raw.decode().splitlines():
   text=line.split('#',1)[0].rstrip()
   if not text:continue
   depth=len(text)-len(text.lstrip())
   if depth==0:inside=text=='runner:'; indent=None
   elif inside:
    if indent is None:indent=depth
    match=re.fullmatch(r'capacity:\s*([1-9][0-9]*)',text.strip()) if depth==indent else None
    if match and int(match[1])<=128:out['capacity']=int(match[1])
 active=subprocess.run(['systemctl','show',sys.argv[3],'-p','ActiveState','--value'],capture_output=True,text=True,timeout=1).stdout.strip()
 out['state']=active if active in ('active','inactive') else 'unknown'
except Exception:pass
print(json.dumps(out))"""
        try:
            budget=getattr(self,'probe_budget',None)
            with (budget.owner_probe() if budget is not None else contextlib.nullcontext(True)) as admitted:
                # Outside the reserving worker, a live admission defers this probe:
                # report unknown instead of competing for the owner's capped CPU.
                if not admitted:raise RuntimeError('guest probe deferred by owner admission')
                raw=self.execute('incus','exec','--project',self.config['incus_project'],resource['name'],'--','python3','-c',probe,
                                 mapping['registration_file'],mapping['runner_config_file'],mapping['service_unit'],mapping['runner_uuid'],timeout=2)
            if len(raw.encode())>2048:raise ValueError('guest observation exceeds bound')
            value=json.loads(raw)
            result.update(service_state=value.get('state') if value.get('state') in ('active','inactive') else 'unknown',
                          registration_matches=value.get('uuid')==mapping['runner_uuid'],
                          capacity=value.get('capacity') if type(value.get('capacity')) is int and 0<value['capacity']<=128 else None)
        except (OSError,RuntimeError,ValueError,TypeError,subprocess.TimeoutExpired):result['service_state']='unknown'
        return result

    def _native_capture(self,fresh_proof):
        from . import action_protocol as wire
        from .agent_executor import PinnedWatchdog, MAX_OWNER_BYTES
        guarded=self.guarded
        state=self._owned_watchdog_state()
        if state is not None:self._recover_owner_results(state)
        contracts=guarded.registry.resources
        hashes={c.mapping['watchdog_sha256'] for c in contracts.values()}
        wire.require(len(hashes)==1,'native host requires one reviewed owner digest')
        approved=hashes.pop()
        with PinnedWatchdog(self.config['native_owner'],approved,guarded.member,contract_version=3) as owner:
            description=owner.describe(reuse=not fresh_proof)
            wire.require(all(c.mapping['operation'] in description['operations'] for c in contracts.values()),
                         'native operation unavailable')
            code,raw=owner.invoke(['--observe-owner'],timeout=5)
        wire.require(code==0,'native observation failed')
        value=wire.decoded(raw,MAX_OWNER_BYTES)
        wire.fields(value,('complete','revision','resources','services','executor'))
        wire.require(type(value['executor']) is dict,'invalid native executor')
        executor=wire.executor_evidence(value['executor'],guarded.binding)
        wire.require(executor['owner_contract_version']==3 and executor['watchdog_sha256']==approved
                     and executor['services']==value['services'],'native executor differs from observed owner')
        wire.integer(value['revision'],'native registry revision',minimum=0)
        wire.require(type(value['complete']) is bool and type(value['resources']) is list
                     and len(value['resources'])==len(contracts)==len(executor['services']),'native resource coverage differs')
        resources={}
        for row in value['resources']:
            wire.fields(row,('uuid','generation','name','operation','runtime_kind','state','paused','intent_version'))
            identity=wire.resource({k:row[k] for k in ('uuid','generation','name')})
            wire.require(guarded.binding.permits(identity) and row['uuid'] not in resources and
                         row['state'] in ('running','stopped','unknown') and type(row['paused']) is bool and
                         wire.integer(row['intent_version'],'native revision',minimum=0)==value['revision'],'invalid native observation')
            resources[row['uuid']]=dict(row,intent_version=guarded.journal.get('intent_version'))
        for service in executor['services']:
            contract=contracts[service['resource_id']]
            m=contract.mapping
            row=resources[service['resource_uuid']]
            wire.require(all(row[k]==v for k,v in m['resource'].items())
                         and row['operation']==service['operation']==m['operation']
                         and row['runtime_kind']==service['runtime_kind']==m['service_runtime']['kind']
                         and service['runner_uuid']==m['runner_uuid'] and service['contract_hash']==contract.revision,
                         'native observation differs from reviewed mapping')
            if row['runtime_kind']=='systemd':
                unit=m['service_runtime']['selector']['unit']
                for runner in self.config.get('runners',[]):
                    if runner.get('kind','systemd')=='systemd' and runner.get('unit')==unit:
                        marker=self._marker_path(runner)
                        if marker is not None:
                            try:marker.lstat()
                            except FileNotFoundError:continue
                            row['paused']=True
        complete=value['complete'] and len(resources)==len(guarded.binding.resources)
        return list(resources.values()),complete,executor

    def _capture_owner_locked(self,*,fresh_proof=True):
        from . import action_protocol as wire
        resources=[]; complete=False; executor=None; started=time.monotonic()
        try:
            if getattr(self.guarded,'contract_version',2)==3:
                capture=self._native_capture(fresh_proof)
                return capture if time.monotonic()-started<=10 else ([],False,None)
            listing=json.loads(self.execute('incus','list','--project',self.config['incus_project'],'--format','json'))
            managed={r['vm'] for r in self.config.get('runners',[]) if r.get('kind')=='incus' and r.get('watchdog',True)}
            for instance in listing:
                config=instance.get('expanded_config') or {}
                identity={'uuid':config.get('volatile.uuid'),'generation':config.get('volatile.uuid.generation')}
                if not self.guarded.binding.permits(identity) or instance.get('name') not in managed or instance.get('location')!=self.guarded.member:continue
                resources.append(dict(identity,name=instance['name'],state={'Stopped':'stopped','Running':'running'}.get(instance.get('status'),'unknown'),
                    paused=(self.watchdog_paused/instance['name']).exists() or config.get('boot.autostart')=='false' or Path(
                        self.config.get('watchdog_maintenance','/var/lib/plurx-runner-watchdog/maintenance.json')).exists(),
                    intent_version=self.guarded.journal.get('intent_version')))
            complete=len(resources)==len(self.guarded.binding.resources)
            state=self._owned_watchdog_state() if getattr(self.guarded,'registry',None) or self.guarded.journal.pending() else None
            if state is not None:self._recover_owner_results(state)
            contracts=getattr(getattr(self.guarded,'registry',None),'resources',{})
            if contracts and state is not None:
                from .agent_executor import PinnedWatchdog
                hashes={c.mapping['watchdog_sha256'] for c in contracts.values()}
                if len(hashes)!=1:raise ValueError('one owner cannot advertise two installed code hashes')
                approved=next(iter(hashes))
                with PinnedWatchdog(self.config.get('watchdog','/usr/local/sbin/plurx-runner-watchdog'),approved,self.guarded.member) as owner:
                    owner.describe(reuse=not fresh_proof)
                services=[]; now=int(time.time())
                for contract in contracts.values():
                    resource=next((r for r in resources if r['uuid']==contract.mapping['resource']['uuid']),None)
                    if resource is None:continue
                    service=self._owner_service(contract,resource)
                    history=state.get('attempts',{}).get(resource['name'],[])
                    if not isinstance(history,list) or any(type(t) is not int or t<0 for t in history):raise ValueError('owner restart history is unavailable')
                    recent=[t for t in history if now-t<3600]
                    service['backoff_until']=max((recent[-1]+600 if recent else 0),(recent[0]+3600 if len(recent)>=3 else 0))
                    services.append(service)
                executor=wire.executor_evidence({'watchdog_sha256':approved,'owner_contract_version':2,'identity_admission':1,
                    'durable_inflight':True,'code_hash_guard':True,'services':services},self.guarded.binding)
            if time.monotonic()-started>10:resources=[]; complete=False; executor=None
        except (OSError,RuntimeError,ValueError,KeyError,TypeError,subprocess.TimeoutExpired):
            executor=None
            if time.monotonic()-started>10:resources=[]; complete=False
        return resources,complete,executor

    def owner_report(self):
        from .agent_actions import IntentBusy
        mutex=getattr(self.guarded,'report_mutex',contextlib.nullcontext())
        with mutex:
            try:
                with self.guarded.journal.intent_exclusion(blocking=False):
                    with self.probe_budget.owner_probe() as admitted:
                        if admitted:resources,complete,executor=self._capture_owner_locked(fresh_proof=False)
                        else:resources,complete,executor=[],False,None
            except IntentBusy:resources,complete,executor=[],False,None
            if executor is None:response=self.guarded.push(resources,complete)
            else:response=self.guarded.push(resources,complete,executor=executor)
        self._kick_recovery()
        return response

    def _claim_timing_dir(self):
        """Diagnostic stage timing lives beside the private owner journal; None disables it."""
        configured=self.config.get('owner_claim_timing_dir')
        if configured:return Path(configured)
        journal=getattr(getattr(self,'guarded',None),'journal',None);path=getattr(journal,'path',None)
        return None if path is None else Path(str(path)).parent/'claim-timing'

    def _kick_recovery(self):
        if not getattr(getattr(self.guarded,'registry',None),'resources',{}):return
        if not self.guarded.worker_mutex.locked():threading.Thread(target=self._recovery_worker,daemon=True).start()

    def _recovery_worker(self):
        from .agent_executor import PinnedWatchdog
        guarded=self.guarded
        if not guarded.worker_mutex.acquire(blocking=False):return
        try:
            for command,state in guarded.journal.pending():
                if state!='received':continue
                try:timing=ClaimTiming(self._claim_timing_dir(),command.get('command_id'))
                except Exception:timing=ClaimTiming.disabled()  # diagnostics never block admission
                timing.mark('quiesce_requested')
                try:
                    with self.probe_budget.quiesce() as probe_reservation:
                        timing.mark('probes_quiesced')
                        with guarded.journal.intent_exclusion():
                            probe_reservation.check()
                            guarded.validate_command(command)
                            from . import action_protocol as wire
                            version=getattr(guarded,'contract_version',2)
                            path=self.config['native_owner'] if version==3 else self.config.get('watchdog','/usr/local/sbin/plurx-runner-watchdog')
                            with PinnedWatchdog(path,command['owner_code_hash'],wire.physical_member(command),contract_version=version) as owner:
                                with owner.prepare(command) as prepared:
                                    timing.mark('owner_prepared')
                                    with guarded.report_mutex:
                                        timing.mark('report_mutex_held')
                                        resources,complete,executor=self._capture_owner_locked(fresh_proof=True)
                                        timing.mark('owner_captured')
                                        if executor is None or not complete:raise RuntimeError('qualified owner observation unavailable')
                                        guarded.push(resources,complete,executor=executor)
                                        request=guarded.journal.prepare_claim(command['command_id'],guarded.last_sent)
                                        probe_reservation.check()
                                        began=time.monotonic(); timing.mark('claim_request',at=began,counters=False); grant=guarded.claim(request)
                                        timing.mark('claim_granted',counters=False)
                                        deadline=guarded.journal.record_claim(command['command_id'],request,grant,began,time.monotonic())
                                        timing.mark('claim_recorded',counters=False);timing.note(deadline_monotonic=deadline)
                                        probe_reservation.authorize_until(deadline)
                                        guarded.journal.mark_executing(command['command_id'],time.monotonic())
                                        timing.mark('executing_recorded',counters=False)
                                    result=prepared.execute(command,deadline)
                                timing.mark('owner_returned',counters=False)
                                guarded.journal.record_result(command['command_id'],result)
                                timing.note_outcome(result)
                except Exception as error:
                    try:guarded.journal.hold(command['command_id'],'owner_execution_or_claim_uncertain')
                    except Exception:pass  # durable executing remains protected if storage failed
                    timing.mark('held');timing.note(error=type(error).__name__)
                finally:timing.write()
        finally:guarded.worker_mutex.release()

    def owner_loop(self):
        while True:
            started=time.monotonic()
            try:self.owner_report()
            except Exception as error:print(f'ci-fleet-agent: owner report: {type(error).__name__}',flush=True)
            time.sleep(max(1,INTERVAL-(time.monotonic()-started)))

    def relay_guests(self) -> None:
        """Forward each running runner guest's latest report to the collector.

        The guests run untrusted CI, so what they wrote is data: read at most
        RELAY_BYTES, keep only the fields a guest report carries, and name it
        after the VM it came from. Freshness is judged on the guest's own clock
        (its `date` against its file's mtime), so clock skew cannot stall it.
        """
        managed = {r["vm"]: r for r in self.config.get("runners", []) if r.get("kind") == "incus"}
        project = self.config.get("incus_project")
        for vm in list(self.incus["vms"]):
            name = vm.get("name")
            if name not in managed or vm.get("status") != "Running":
                self.guest_memory.pop(name, None)
                continue
            # A capacity-1 VM runs one job at a time, so its guest's own memory use is that job
            # plus the guest baseline. A paused or maintained VM is left alone.
            measure = runner_capacity(managed[name]) == 1 and not vm.get("paused")
            if not measure:
                self.guest_memory.pop(name, None)
            mark = ""
            try:
                memory = 'grep -E "^(MemTotal|MemAvailable):" /proc/meminfo; ' if measure else ''
                out = self.execute("incus", "exec", "--project", project, name, "--", "sh", "-c",
                                   f'{memory}echo {GUEST_MARK}; date +%s; stat -c %Y {GUEST_OUTBOX}; '
                                   f'head -c {RELAY_BYTES} {GUEST_OUTBOX}; true',  # a guest with no outbox still exits 0
                                   timeout=RELAY_TIMEOUT, check=False)
                head, mark, rest = out.partition(GUEST_MARK + "\n")
                out = rest if mark else out  # no mark: nothing precedes the relay output
                head = head if mark else ""
                if measure:
                    self.record_guest_memory(name, head if mark else "")
                now, mtime, text = (out.split("\n", 2) + ["", ""])[:3]
                if not (now.strip().isdigit() and mtime.strip().isdigit()):
                    continue
                written = int(mtime)
                if int(now) - written > RELAY_STALE or written == self.relayed.get(name):
                    continue
                body = guest_report(json.loads(text), name)
            except Exception as error:  # one bad guest never stops the agent or the other guests
                if measure and not mark:
                    self.guest_memory.pop(name, None)  # the guest was not read this time
                if self.relay_errors.get(name) != str(error)[:200]:
                    self.relay_errors[name] = str(error)[:200]
                    print(f"ci-fleet-agent: relaying {name}: {error}", flush=True)
                continue
            try:
                self.push(body)
                self.relayed[name] = written
                self.relay_errors.pop(name, None)
            except (OSError, ValueError) as error:
                print(f"ci-fleet-agent: relaying {name}: {error}", flush=True)

    def record_guest_memory(self, vm: str, text: str) -> None:
        try:
            info = parse_meminfo(text) if text else {}
        except ValueError:
            info = {}
        total, available = info.get("MemTotal"), info.get("MemAvailable")
        if total and available is not None and 0 <= available <= total:
            self.guest_memory[vm] = {"used": total - available, "total": total, "at": time.time()}
        else:
            self.guest_memory.pop(vm, None)  # never carry an old reading forward

    def relay_loop(self) -> None:
        while True:
            started = time.time()
            with self.probe_budget.optional() as admitted:
                if admitted and self.config.get("incus_project"):
                    self.relay_guests()
            time.sleep(max(1.0, INTERVAL - (time.time() - started)))

    def access_loop(self) -> None:
        while True:
            self.access.read_logins()
            time.sleep(access_agent.LOGINS_EVERY)

    def loop(self) -> None:
        threading.Thread(target=self.measure_sizes, daemon=True).start()
        # Guests are relayed on their own thread, so a wedged VM never delays this host's report.
        threading.Thread(target=self.relay_loop, daemon=True).start()
        if self.access is not None:
            threading.Thread(target=self.access_loop, daemon=True).start()
        if self.guarded is not None:threading.Thread(target=self.owner_loop,daemon=True).start()
        threading.Thread(target=self.disk_loop, daemon=True).start()
        while True:
            started = time.time()
            if self.access is not None:
                # Every cycle, ahead of every probe: a failing probe or an unreachable collector never stops expired
                # grants being pruned and their connections ended. (apply never raises.)
                self.access.apply()
            with self.probe_budget.optional() as admitted:
                if admitted:
                    try:
                        if self.rediscover and time.monotonic() - self.discovered_at >= (
                                DISCOVER_RETRY if self.config.get("incomplete") else DISCOVER_SECONDS):
                            self.discovered_at = time.monotonic()
                            self.config = self.rediscover(self.config)
                        if self.config.get("incus_project"):
                            self.incus_vms()
                        if self.reconcile_pending() or time.monotonic() - self.reconciled_at >= RECONCILE_SECONDS:
                            self.reconcile_runners()
                        self.progress_drains()
                        since = self.access.stamp() if self.access is not None else None
                        reply = self.push(self.report())
                        self.receive_tiers(reply.get("runner_tiers"))
                        if self.access is not None:
                            self.access.delivered()
                            # Dropped if the access sync stored a list meanwhile: this reply may be the older.
                            if self.access.receive(reply.get("access"), since):
                                self.access.apply()  # a mode change or grant takes effect in this cycle
                        for command in reply.get("commands", []):
                            # Resume and Start VM can take minutes; the report loop keeps going.
                            threading.Thread(target=lambda c=command: self.results.append(self.perform(c)),
                                             daemon=True).start()
                    except Exception as error:  # the agent outlives any one bad cycle
                        print(f"ci-fleet-agent: {type(error).__name__}: {error}", flush=True)
            time.sleep(max(1.0, INTERVAL - (time.time() - started)))


def guest_report(body, vm: str) -> dict:
    """A guest's report rebuilt from the fields a guest may set."""
    if not isinstance(body, dict):
        raise ValueError("not a JSON object")
    report = {"agent": vm, "host": vm, "role": "guest", "ts": int(time.time()), "results": [],
              "version": str(body.get("version", ""))[:16]}
    if isinstance(body.get("error"), str):
        report["error"] = body["error"][:300]
    runners = body.get("runners") if isinstance(body.get("runners"), list) else []
    report["runners"] = [r for r in runners[:16] if isinstance(r, dict) and isinstance(r.get("name"), str)
                         and r["name"]]
    tasks = body.get("tasks") if isinstance(body.get("tasks"), list) else []
    report["tasks"] = [t for t in tasks[:16] if isinstance(t, dict) and isinstance(t.get("task_id"), int)]
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ci-fleet host agent")
    parser.add_argument("--config", default=os.environ.get("CI_FLEET_AGENT_CONFIG", "/etc/ci-fleet/agent.json"))
    parser.add_argument("--once", action="store_true", help="print one report and exit")
    parser.add_argument("--enroll-owner", action="store_true", help="explicitly initialize a new private guarded owner journal and exit")
    parser.add_argument("--access-off", action="store_true",
                        help="recovery: hold this host's brokered access at off (the shared key is accepted) until "
                             "--access-follow, whatever the collector says (docs/OPERATIONS.md)")
    parser.add_argument("--access-follow", action="store_true", help="remove --access-off; follow the collector again")
    parser.add_argument("--access-sync", action="store_true",
                        help="ask the collector once for this host's brokered access and apply it, without the agent "
                             "(ci-fleet-access-sync.timer; docs/OPERATIONS.md)")
    parser.add_argument("--discover", action="store_true",
                        help="print the configuration after discovery (role, runners) and exit")
    args = parser.parse_args(argv)
    path = Path(args.config)
    try:
        raw = json.loads(path.read_text()) if path.exists() or not args.discover else {}
    except (OSError, ValueError) as error:
        print(f"ci-fleet-agent: cannot read {path}: {error}", file=sys.stderr)
        return 2
    if not isinstance(raw, dict) or (not args.discover and not raw.get("collector")):
        print(f"ci-fleet-agent: {path} needs \"collector\" (a URL, or file:<path> inside an Incus guest)",
              file=sys.stderr)
        return 2
    try:
        janitor_states(raw)
        activity.settings(raw)
    except ValueError as error:
        print(f"ci-fleet-agent: invalid configuration: {error}", file=sys.stderr)
        return 2
    is_mac = platform.system() == "Darwin"

    def rediscover(previous=None):
        return resolve(raw, run, is_mac, previous)

    if args.discover:
        print(json.dumps(rediscover(), indent=2))
        return 0
    state_dir = Path(raw.get("state_dir") or (Path(raw.get("paused_dir", "/var/lib/ci-fleet/paused")).parent
                                              if is_mac else "/var/lib/ci-fleet-agent"))
    def complete_host(found):
        return None if found.get("incomplete") else found.get("host")

    if args.access_sync:
        # Before the agent is built: a stopped agent or a broken guarded owner must not stop access.
        if not raw.get("token") and not raw.get("token_file"):
            raw = dict(raw, token_file="/usr/local/etc/ci-fleet/agent.token" if is_mac else "/etc/ci-fleet/agent.token")
        code, message = access_agent.sync_once(access_agent.HostAccess(raw, state_dir=state_dir, sync=True), raw,
                                               discover_host=lambda: complete_host(rediscover()))
        print(message, file=sys.stderr if code else sys.stdout)
        return code
    if args.access_off or args.access_follow:
        access = access_agent.HostAccess(raw, state_dir=state_dir)
        if access.manifest() is None:
            print(f"ci-fleet-agent: brokered access is not installed in {access.dir}", file=sys.stderr)
            return 2
        access.local_off(args.access_off)
        state = access.report()
        print(f"ci-fleet-agent: access applied {state['applied']}" + (f" ({state['held']})" if state["held"] else "")
              + (f"; error: {state['error']}" if state["error"] else ""))
        return 1 if state["error"] else 0
    if args.enroll_owner:
        from .agent_actions import HostJournal, HostConflict, reviewed_owner_config
        from .action_protocol import OwnerBinding
        value=raw.get('guarded_owner')
        if raw.get('role')!='host' or not isinstance(value,dict) or not value:
            parser.error('--enroll-owner requires explicit host owner configuration')
        entries=raw.get('recovery_resources')
        native=('physical_host_id' in value or raw.get('native_owner') is not None or
                isinstance(entries,list) and any(isinstance(e,dict) and 'service_runtime' in e for e in entries))
        if native:
            try:
                binding=reviewed_owner_config(raw)[0]
            except (HostConflict,OSError,ValueError,KeyError,TypeError) as error:
                parser.error(f'invalid native owner enrollment: {error}')
        else:
            if not raw.get('incus_project'):
                parser.error('--enroll-owner requires explicit host owner configuration')
            binding=OwnerBinding.parse(value['binding'])
        HostJournal.enroll(value['journal'],binding,value['authority_id'])
        return 0
    agent = Agent(rediscover(), rediscover=rediscover if "runners" not in raw else None)
    if args.once:
        agent.report()
        time.sleep(1)
        print(json.dumps(agent.report(), indent=2))
        return 0
    agent.loop()
    return 0
