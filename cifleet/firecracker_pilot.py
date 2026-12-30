"""Host-local Firecracker VMs on a dedicated reflink filesystem and budget."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import shutil
import subprocess
import sys
from time import monotonic, sleep, time
from uuid import UUID

from .firecracker import ImageFile, _nocow, ensure_cache_disk, stage_cold_boot, template_shared_bytes
from .firecracker_egress import parse_allowlist
from .firecracker_guest import JobCredentials
from .firecracker_template import MAX_TEMPLATES, ScratchTemplate, template_directory
from .firecracker_tunnel import ForgeTunnel
from .vm_canary import HostTeardown
from .vm_jobs import validate_resource_id
from .vm_leases import (
    CACHE_POOLS, CapacityUnavailable, HostCapacity, Reservation, Resources, validate_cache_affinity,
    validate_cache_pool,
)


MIB = 1024 ** 2
DISK_MARGIN = 64 * MIB
# What a host's own disk must keep free beyond every hole in a sparse pool file
# before the pool's free space counts as real (``_backed``).
HOST_DISK_MARGIN = 20 << 30
# _IOR(0x94, 31, struct btrfs_ioctl_fs_info_args), whose fsid is at byte 16.
BTRFS_IOC_FS_INFO = 0x8400941F
# Cache disks one owner keeps, one per concurrent VM.
MAX_CACHE_DISKS = 8
# The host's own record of which job last used each cache disk, and when,
# kept beside the pool (never read from a guest-written filesystem).
CACHE_AFFINITY_RECORD = ".cache-affinity.json"
# Each pool's disks have their own names, so re-pointing an owner at another
# pool never hands it a disk the other pool's jobs wrote.
CACHE_DISK_NAMES = {"test": "cache.ext4", "docker": "docker-cache.ext4"}
MAX_CACHE_RECORD_BYTES = 64 * 1024
MAX_CACHE_RECORD_TIME = 1 << 40  # seconds; far beyond any wall clock
# Host memory a VM unit may use beyond its guest: the VMM, the worker and the
# host page cache of the VM's disk writes, which is charged to the unit. A
# guest that touches all its RAM (a long build fills its page cache) leaves
# only this for them, and dirty writeback cannot reclaim fast enough to stay
# under a small one, so an owner of heavy guests sets a larger margin.
WORKER_MEMORY_MARGIN_MIB = 256
MAX_WORKER_MEMORY_MARGIN_MIB = 8192
# From this margin up, the unit also gets MemoryHigh this far below MemoryMax:
# at least 512 MiB above the guest's own memory, so a guest that has touched
# all its RAM is not throttled for it, and below MemoryMax, so host page cache
# is reclaimed and its writeback throttled before the kernel kills the VM.
MEMORY_HIGH_MIN_MARGIN_MIB = 1024
MEMORY_HIGH_BELOW_MAX_MIB = 512
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
ADMISSION_WAIT_SECONDS = 10
# Incus is read before the shared lock, then rechecked under it in one call.
INCUS_READ_SECONDS = 6
INCUS_RECHECK_SECONDS = 2
# Slices that hold other units, so nothing in them is a Firecracker reservation.
SHARED_SLICES = frozenset({"-.slice", "system.slice", "user.slice", "machine.slice"})
CGROUP_ROOT = Path("/sys/fs/cgroup")
UNIT_CGROUP = CGROUP_ROOT / "system.slice"
# The VMs' CPU rate credited against the load average: sampled at least this
# far apart, smoothed with the 1-minute load average's own time constant, and
# forgotten when the last sample is older than the window.
VM_CPU_SAMPLE_MIN_SECONDS = 5
VM_CPU_SAMPLE_MAX_SECONDS = 120
VM_CPU_LOAD_SECONDS = 60
# The smoothed credit only approaches a steady VM's share; do not let its
# vanishing remainder round a whole CPU away.
VM_CPU_ROUNDING = 0.05
# An ended VM's remaining share of the load average is dropped below this.
VM_CPU_FORGET = 0.01
VM_CPU_SAMPLE = ".vm-cpu-sample.json"
# How far an owner may grant vCPUs beyond its cores, budget and slice cap.
MAX_VCPU_OVERCOMMIT = 4.0
# How far an owner may grant memory beyond its budget and slice cap
# (``memory_overcommit``). Measured memory still bounds admission.
MAX_MEMORY_OVERCOMMIT = 1.5
# With memory overcommit, a running VM whose grant is at most
# ``memory_discount_max_mib`` is charged by its measured anonymous memory
# times the ratio, but never below this share of its grant...
MEMORY_DISCOUNT_FLOOR = 0.5
# ...and only once it has run this long: a VM that just booted has not
# reached its working set yet.
MEMORY_DISCOUNT_MIN_AGE_SECONDS = 600
# Larger grants are charged whole unless an owner raises the limit: raise it
# only where measurement shows the grant exceeds the job's working set (plurx's
# 22 GiB Rust compiles are sized for a bounds check and peak near 11.3 GiB).
DEFAULT_MEMORY_DISCOUNT_MAX_MIB = 12288
GIB = 1024 ** 3
# Physical-target admission locks used by other owners on the same host. The
# runner watchdog and managed Incus provisioning share the first; the native
# service owner uses the second.
SHARED_ADMISSION_LOCKS = (
    Path("/var/lib/plurx-runner-watchdog/admission.lock"),
    Path("/var/lib/ci-fleet-native-owner/admission.lock"),
)


@contextmanager
def shared_admission_lock(path: Path, seconds: float):
    """Join another owner's physical admission domain with its own file checks."""
    if path not in SHARED_ADMISSION_LOCKS:
        raise ValueError("unknown shared physical admission lock")
    # The watchdog and native owner run as root and own this file; the pilot
    # owner must too, or the ownership check below refuses it.
    directory = path.parent.stat()
    if directory.st_uid != os.geteuid() or directory.st_mode & 0o022:
        raise RuntimeError("shared admission directory must be owned and not group/world writable")
    # O_NONBLOCK keeps a substituted FIFO from blocking the open itself.
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                or info.st_nlink != 1):
            raise RuntimeError("shared admission lock must be a private owned regular file")
        deadline = monotonic() + seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if monotonic() >= deadline:
                    raise
                sleep(0.05)
        yield
    finally:
        os.close(fd)


def _slice_caps(name: str) -> Resources | None:
    """The reserved slice's enforced vCPU and memory caps, or ``None`` if uncapped."""
    # Read the loaded unit caps, which also apply while the slice is inactive
    # and has no cgroup directory yet.
    response = subprocess.run(
        ["systemctl", "show", name, "-p", "LoadState", "-p", "CPUQuotaPerSecUSec", "-p", "MemoryMax"],
        timeout=8, check=False, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    fields = dict(line.split("=", 1) for line in response.stdout.splitlines() if "=" in line)
    # systemd prints CPU time per second, e.g. 2.500000s, 500ms or 2s 500ms.
    per_second_us = _timespan_us(fields.get("CPUQuotaPerSecUSec", ""))
    memory = fields.get("MemoryMax", "")
    if (response.returncode or fields.get("LoadState") != "loaded" or per_second_us is None
            or not memory.isdigit()):
        # Missing, infinite or unparsable caps enforce nothing others charge for.
        return None
    return Resources(per_second_us // 1_000_000, int(memory) // MIB, 0)


_TIMESPAN_UNITS = {"min": 60_000_000, "s": 1_000_000, "ms": 1_000, "us": 1}


def _timespan_us(value: str) -> int | None:
    tokens = value.split()
    if not tokens:
        return None
    total = 0
    for token in tokens:
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(min|s|ms|us)", token)
        if not match:
            return None
        total += round(float(match[1]) * _TIMESPAN_UNITS[match[2]])
    return total


def _unit_fields(name: str, *properties: str) -> dict[str, str]:
    """What systemd says of a unit; raises when it cannot be asked."""
    response = subprocess.run(
        ["systemctl", "show", name, *(word for key in properties for word in ("-p", key))],
        timeout=2, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    return dict(line.split("=", 1) for line in response.stdout.splitlines() if "=" in line)


def runner_has_turn(unit: str) -> bool:
    """Whether the static runner ``unit`` has, or may have, the host's memory now.

    It gives its turn up only while systemd shows it loaded and stopped and
    nothing is left in its slice, where its job containers live too: one that
    outlived the runner still has its memory. A unit that is starting has the
    turn, which includes one held in ``ExecStartPre`` by ``wait_for_turn``.
    Whatever cannot be read counts as having it.
    """
    try:
        shown = _unit_fields(unit, "LoadState", "ActiveState", "Slice")
        if shown.get("LoadState") != "loaded" or shown.get("ActiveState") not in ("inactive", "failed"):
            return True
        # A shared slice always holds something, and could not say whose it is.
        if not shown.get("Slice") or shown["Slice"] in SHARED_SLICES:
            return True
        group = _unit_fields(shown["Slice"], "ControlGroup").get("ControlGroup")
        if group is None:
            return True
        if not group:
            return False  # an inactive slice has no cgroup, so nothing runs in it
        try:
            events = (CGROUP_ROOT / group.lstrip("/") / "cgroup.events").read_text()
        except FileNotFoundError:
            return False
        return "populated 0" not in events.splitlines()
    except (OSError, ValueError, subprocess.SubprocessError):
        return True


class IncusUnavailable(RuntimeError):
    """Local Incus guests could not be accounted for."""


def _mapping(value) -> dict:
    """A JSON object from Incus, or an accounting failure."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise IncusUnavailable("Incus returned an invalid object")
    return value


_MEMORY_UNITS = {"MiB": MIB, "GiB": GIB, "MB": 1000 ** 2, "GB": 1000 ** 3}


def _incus_memory_bytes(value) -> int:
    match = re.fullmatch(r"([1-9][0-9]*)(MiB|GiB|MB|GB)", value) if isinstance(value, str) else None
    if not match:
        raise IncusUnavailable("cannot account for a local Incus memory limit")
    return int(match[1]) * _MEMORY_UNITS[match[2]]


@contextmanager
def bounded_lock(path: Path, seconds: float):
    """Hold an exclusive lock, waiting briefly for short critical sections."""
    with path.open("ab") as lock:
        deadline = monotonic() + seconds
        while True:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if monotonic() >= deadline:
                    raise
                sleep(0.05)
        yield


@dataclass(frozen=True)
class Allocation:
    resource_id: str
    resources: Resources | None
    running: bool
    # Anonymous memory only. Page cache stays reclaimable and is already
    # counted as available by MemAvailable, so it must never be added back.
    anon_bytes: int
    # When it was staged, or booted if running (wall clock); None if unknown.
    staged_at: float | None = None
    # Bytes its scratch disk has allocated in the pool.
    disk_written: int = 0


def _scratch_written(resource: Path) -> int:
    """Bytes a staged VM's scratch disk can never ask the pool for again.

    That is what it has allocated, if it is no-copy-on-write: a rewrite then
    reuses its blocks. A copy-on-write rewrite takes new space while the old
    extent may stay referenced, so such a disk (one staged before the flag was
    set, say) counts as 0. The flag also rules out compression, under which a
    block count is not pool space. The root disk is a reflink that shares the
    image's extents, so it never counts.

    A disk staged from a template counts only beyond what it shared then: a
    shared block needs new space when it is first rewritten, and the block
    count does not say which were. If that size is unknown, it counts as 0.
    """
    shared = template_shared_bytes(resource)
    if shared is None:
        return 0
    try:
        fd = os.open(resource / "root" / "scratch.ext4", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            return max(0, os.fstat(fd).st_blocks * 512 - shared) if _nocow(fd) else 0
        finally:
            os.close(fd)
    except OSError:
        return 0


def _backed(device: Path) -> bool:
    """Whether a pool's device is a loop file whose free space the host's disk can really give.

    True for a fully allocated file, as every slot is made. A discard on the
    pool punches holes in the file and gives that space back to the host; the
    file is still backed while the host has room to fill every hole and keep
    ``HOST_DISK_MARGIN``. A discard moves both figures alike, so it cannot
    change the answer. Any other device may itself be thin (device-mapper,
    say), so it counts as not backed.
    """
    if not device.name.startswith("loop"):
        return False
    path = (device / "loop" / "backing_file").read_text().removesuffix("\n")
    backing = os.stat(path)
    # The block count includes a little metadata; a hole that small is within ``DISK_MARGIN``.
    holes = backing.st_size - backing.st_blocks * 512
    if holes <= 0:
        return True
    host = os.statvfs(path)
    return host.f_bavail * host.f_frsize >= holes + HOST_DISK_MARGIN


def _btrfs_pending_bytes(pool: Path, sysfs: Path = Path("/sys/fs/btrfs")) -> int | None:
    """Data bytes written to a btrfs pool that its free space does not show yet.

    A file's block count includes delayed allocation, but ``statvfs`` counts an
    extent as used only once its transaction updates the block group, which can
    be a whole commit interval later. The space info publishes both stages.

    ``None`` when nothing may be credited: the pool is not btrfs, its space
    info cannot be read, or it is a file its host cannot wholly back
    (``_backed``): that free space is a promise the host may not keep.
    """
    try:
        info = bytearray(1024)
        fd = os.open(pool, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.ioctl(fd, BTRFS_IOC_FS_INFO, info)
        finally:
            os.close(fd)
        pool_info = sysfs / str(UUID(bytes=bytes(info[16:32])))
        devices = list((pool_info / "devices").iterdir())
        if not devices or not all(_backed(device) for device in devices):
            return None
        data = pool_info / "allocation" / "data"
        # An extent moves from the first to the second, so this order can
        # count one twice but never miss it.
        return sum(int((data / name).read_text()) for name in ("bytes_may_use", "bytes_reserved"))
    except (OSError, ValueError):
        return None


def _anon_bytes(unit: str, parent: Path = UNIT_CGROUP) -> int | None:
    """The running unit's anonymous memory, or ``None`` when it is not running."""
    try:
        statistics = (parent / unit / "memory.stat").read_text()
    except OSError:
        return None
    for line in statistics.splitlines():
        name, _, value = line.partition(" ")
        if name == "anon":
            return int(value)
    return 0


def _cpu_usage_usec(unit: str, parent: Path = UNIT_CGROUP) -> int | None:
    """The running unit's total CPU time in microseconds, or ``None``."""
    try:
        statistics = (parent / unit / "cpu.stat").read_text()
    except OSError:
        return None
    for line in statistics.splitlines():
        name, _, value = line.partition(" ")
        if name == "usage_usec" and value.isdigit():
            return int(value)
    return None


# A managed tick never runs a job; its executor and the run RPC are sized from
# the controller's max_runtime_seconds. Each owner slot's own runtime and its
# owner-exec RuntimeMaxSec must stay within that, and within four hours.
MAX_RUNTIME_SECONDS = 4 * 3600


@dataclass(frozen=True)
class FirecrackerPilot:
    """The operator provisions the local image pool, tunnel and Firecracker budget.

    Every staged VM keeps its whole grant charged against both the budget and
    measured host headroom until its directory is removed by verified teardown.
    """

    host: str
    jail_base: Path
    jailer: Path
    firecracker: Path
    kernel: ImageFile
    image: ImageFile
    budget: Resources
    memory_floor_mib: int
    tunnel: ForgeTunnel
    uid: int
    gid: int
    runtime_seconds: int
    # A reserved top-level slice that holds every VM unit, so the kernel
    # enforces the reservation other owners already charge for.
    slice: str | None = None
    # Another owner's physical admission lock on the same host.
    shared_admission_lock: Path | None = None
    # Charge the unused part of running local Incus guests, as the watchdog does.
    incus_project: str | None = None
    incus_member: str | None = None
    # Hosts a guest may reach through the allowlisted egress proxy; none by default.
    egress: tuple = ()
    # The image's guest takes the lease size in its credentials (heavy images).
    guest_sized: bool = False
    # Persistent cache disks in the pool, each attached to one VM at a time:
    # cache.ext4, then cache-2.ext4 ... cache-<cache_count>.ext4 (the docker
    # pool's are docker-cache.ext4 and on). They belong to ``cache_pool``, and
    # only a lease of that pool mounts one.
    cache_disk: Path | None = None
    cache_bytes: int = 0
    cache_count: int = 1
    cache_pool: str = "test"
    # The last of several cache disks may have its own size, kept for the jobs
    # with these affinities: they take it before any other free disk, and every
    # other job takes it only when no other disk is free.
    last_cache_bytes: int | None = None
    last_cache_affinities: tuple = ()
    # Host memory each VM unit may use beyond its guest (WORKER_MEMORY_MARGIN_MIB).
    memory_margin_mib: int = WORKER_MEMORY_MARGIN_MIB
    # Staged grants are charged against this many vCPUs per core (and per
    # budget or slice vCPU); measured host load still bounds admission.
    # 1.0 charges every grant whole against a physical core.
    vcpu_overcommit: float = 1.0
    # Grants may add up to this many times the memory budget and slice cap.
    # Running VMs with grants of at most ``memory_discount_max_mib`` are then
    # charged by measured use (see MEMORY_DISCOUNT_*); others stay whole.
    # 1.0 charges every grant whole, as before.
    memory_overcommit: float = 1.0
    memory_discount_max_mib: int = DEFAULT_MEMORY_DISCOUNT_MAX_MIB
    # A static runner's systemd unit that takes turns with this owner's VMs on
    # a host without room for both: no VM is staged unless it is stopped
    # (``runner_has_turn``), and it starts only after ``wait_for_turn``.
    turn_unit: str | None = None
    # Scratch disks kept ready with a container image (``firecracker_template``).
    # A lease with none, or whose template is missing or unusable, gets an empty disk.
    scratch_templates: tuple = ()

    def __post_init__(self):
        object.__setattr__(self, "scratch_templates", tuple(self.scratch_templates))
        if (len(self.scratch_templates) > MAX_TEMPLATES
                or any(not isinstance(item, ScratchTemplate) for item in self.scratch_templates)):
            raise ValueError(f"an owner keeps at most {MAX_TEMPLATES} scratch templates")
        if self.turn_unit is not None and (not isinstance(self.turn_unit, str)
                                           or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]{0,200}\.service",
                                                               self.turn_unit)):
            raise ValueError("turn_unit is the name of a systemd service")
        if (type(self.vcpu_overcommit) not in (int, float) or not math.isfinite(self.vcpu_overcommit)
                or not 1.0 <= self.vcpu_overcommit <= MAX_VCPU_OVERCOMMIT):
            raise ValueError(f"vcpu_overcommit is a number from 1.0 to {MAX_VCPU_OVERCOMMIT}")
        object.__setattr__(self, "vcpu_overcommit", float(self.vcpu_overcommit))
        if (type(self.memory_overcommit) not in (int, float) or not math.isfinite(self.memory_overcommit)
                or not 1.0 <= self.memory_overcommit <= MAX_MEMORY_OVERCOMMIT):
            raise ValueError(f"memory_overcommit is a number from 1.0 to {MAX_MEMORY_OVERCOMMIT}")
        object.__setattr__(self, "memory_overcommit", float(self.memory_overcommit))
        if self.memory_overcommit > 1.0 and self.slice is None:
            # The slice's MemoryMax is what turns guests outgrowing the host into one stopped VM.
            raise ValueError("memory_overcommit above 1.0 needs a reserved slice")
        if type(self.memory_discount_max_mib) is not int or not 0 <= self.memory_discount_max_mib <= 1 << 20:
            raise ValueError("memory_discount_max_mib is 0 to 1048576 MiB")
        if (type(self.memory_margin_mib) is not int
                or not WORKER_MEMORY_MARGIN_MIB <= self.memory_margin_mib <= MAX_WORKER_MEMORY_MARGIN_MIB):
            raise ValueError(f"memory_margin_mib is {WORKER_MEMORY_MARGIN_MIB} to {MAX_WORKER_MEMORY_MARGIN_MIB} MiB")
        object.__setattr__(self, "egress", tuple(sorted(parse_allowlist(list(self.egress)))))
        if self.cache_pool not in CACHE_POOLS:
            raise ValueError(f"cache_pool is one of {', '.join(CACHE_POOLS)}")
        if self.cache_disk is not None and (self.cache_disk != self.jail_base / CACHE_DISK_NAMES[self.cache_pool]
                                            or type(self.cache_bytes) is not int
                                            or not 1 << 30 <= self.cache_bytes <= 1 << 40):
            raise ValueError("a cache disk lives in the jail pool, is named for its cache pool "
                             "(cache.ext4 or docker-cache.ext4) and is 1 GiB to 1 TiB")
        if (type(self.cache_count) is not int or not 1 <= self.cache_count <= MAX_CACHE_DISKS
                or (self.cache_disk is None and self.cache_count != 1)):
            raise ValueError(f"cache_count is 1 to {MAX_CACHE_DISKS}, with a cache disk")
        object.__setattr__(self, "last_cache_affinities", tuple(self.last_cache_affinities))
        if (self.last_cache_bytes is None) != (not self.last_cache_affinities) or (
                self.last_cache_bytes is not None and (
                    self.cache_count < 2 or type(self.last_cache_bytes) is not int
                    or not 1 << 30 <= self.last_cache_bytes <= 1 << 40)):
            raise ValueError("a last cache disk of its own size is 1 GiB to 1 TiB, names the job affinities "
                             "it is kept for, and needs a cache_count of at least 2")
        for affinity in self.last_cache_affinities:
            if affinity is None:
                raise ValueError("a last cache disk is kept for named job affinities")
            validate_cache_affinity(affinity)
        if self.slice is not None and (not re.fullmatch(r"[A-Za-z0-9_]+\.slice", self.slice)
                                       or self.slice in SHARED_SLICES):
            raise ValueError("expected a reserved top-level slice name")
        if self.shared_admission_lock is not None and self.shared_admission_lock not in SHARED_ADMISSION_LOCKS:
            raise ValueError("unknown shared physical admission lock")
        if (self.incus_project is None) != (self.incus_member is None) or (
                self.incus_project is not None and not all(
                    re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value) for value in (self.incus_project, self.incus_member))):
            raise ValueError("Incus accounting needs both a project and this host's member name")

    @property
    def unit_cgroup(self) -> Path:
        return CGROUP_ROOT / self.slice if self.slice else UNIT_CGROUP

    def _paths(self, reservation: Reservation) -> tuple[Path, str]:
        validate_resource_id(reservation.resource_id)
        if reservation.host != self.host:
            raise ValueError("VM lease belongs to a different host")
        return (self.jail_base / "firecracker" / reservation.resource_id,
                reservation.resource_id + ".service")

    @contextmanager
    def _admission(self, seconds: float = ADMISSION_WAIT_SECONDS, *, shared: bool = True,
                   incus_seconds: float = INCUS_READ_SECONDS):
        """Hold the pilot lock and, for admission, the host's shared physical lock.

        Yields the unused Incus memory in MiB, or ``None`` when not configured.
        The pilot lock is always taken first, so owners that hold only the
        shared lock cannot deadlock with us. Incus is read before the shared
        lock and rechecked under it, so slow Incus calls never starve the
        watchdog. A change in between raises ``BlockingIOError`` (retry).
        Teardown passes ``shared=False``: releasing capacity must never wait
        for another owner.
        """
        with ExitStack() as stack:
            stack.enter_context(bounded_lock(self.jail_base / ".admission.lock", seconds))
            unused = fingerprint = None
            if shared and self.incus_project is not None:
                unused, fingerprint = self._incus_snapshot(monotonic() + incus_seconds)
            if shared and self.shared_admission_lock is not None:
                stack.enter_context(shared_admission_lock(self.shared_admission_lock, seconds))
            if fingerprint is not None and self._incus_guests(
                    monotonic() + min(INCUS_RECHECK_SECONDS, incus_seconds))[1] != fingerprint:
                raise BlockingIOError("local Incus guests changed during admission")
            yield unused

    def _incus(self, arguments, deadline: float):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise IncusUnavailable("Incus accounting ran out of time")
        try:
            output = subprocess.run(["incus", *arguments], check=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, timeout=remaining).stdout
            return json.loads(output)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise IncusUnavailable("Incus did not answer an accounting request") from None

    def _incus_guests(self, deadline: float):
        """This member's guests and a fingerprint of their state and limits."""
        listing = self._incus(["list", "--project", self.incus_project, "--format", "json"], deadline)
        if not isinstance(listing, list) or any(not isinstance(item, dict) for item in listing):
            raise IncusUnavailable("Incus returned an invalid instance list")
        local = [item for item in listing if item.get("location") == self.incus_member]
        if not local:
            # A mistyped member or project would otherwise charge nothing.
            raise IncusUnavailable("the configured Incus project and member match no guests")
        fingerprint = tuple(sorted(
            (str(item.get("name")), str(item.get("status")),
             str(_mapping(item.get("expanded_config")).get("limits.memory"))) for item in local))
        return local, fingerprint

    def _incus_snapshot(self, deadline: float) -> tuple[int, tuple]:
        """The watchdog's rule: running local guests may still grow to their limit."""
        local, fingerprint = self._incus_guests(deadline)
        unused = 0
        for instance in local:
            if instance.get("status") == "Stopped":
                continue
            allocation = _incus_memory_bytes(_mapping(instance.get("expanded_config")).get("limits.memory"))
            used = 0
            if instance.get("status") == "Running":
                name = instance.get("name", "")
                if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,63}", name):
                    raise IncusUnavailable("invalid local Incus instance name")
                state = self._incus(["query", f"/1.0/instances/{name}/state?project={self.incus_project}"],
                                    deadline)
                used = _mapping(_mapping(state).get("memory")).get("usage")
                if type(used) is not int or used < 0:
                    raise IncusUnavailable("cannot account for local Incus memory usage")
            unused += max(0, allocation - used)
        return -(-unused // MIB), fingerprint

    def allocations(self, *, exclude: str | None = None) -> list[Allocation]:
        """Every staged VM directory, including partial ones, with its grant."""
        provider = self.jail_base / "firecracker"
        if not provider.exists():
            return []
        found = []
        for resource in sorted(provider.iterdir()):
            if resource.name == exclude:
                continue
            try:
                allocation_file = resource / "allocation.json"
                resources = Resources(**json.loads(allocation_file.read_text()))
                staged_at = allocation_file.stat().st_mtime
            except (OSError, ValueError, TypeError):
                # A partial or unreadable directory charges the whole budget.
                resources, staged_at = None, None
            try:
                anon = _anon_bytes(resource.name + ".service", self.unit_cgroup)
            except ValueError:
                anon = 0
            if anon is not None and staged_at is not None:
                # Age counts from boot (the unit's cgroup), not from staging.
                try:
                    staged_at = max(staged_at, (self.unit_cgroup / (resource.name + ".service")).stat().st_ctime)
                except OSError:
                    staged_at = None
            found.append(Allocation(resource.name, resources, anon is not None, anon or 0, staged_at,
                                    _scratch_written(resource)))
        return found

    def cache_disks(self) -> tuple[Path, ...]:
        """The pool's cache disks: cache.ext4, then cache-2.ext4 and on."""
        if self.cache_disk is None:
            return ()
        return (self.cache_disk, *(self.cache_disk.with_name(f"{self.cache_disk.stem}-{index}.ext4")
                                   for index in range(2, self.cache_count + 1)))

    def _cache_size(self, disk: Path) -> int:
        """The configured size of one cache disk; only the last may have its own."""
        if self.last_cache_bytes is not None and disk == self.cache_disks()[-1]:
            return self.last_cache_bytes
        return self.cache_bytes

    def _cache_growth(self) -> int:
        """Bytes the sparse cache disks may still allocate, reserved against the pool."""
        growth = 0
        for disk in self.cache_disks():
            try:
                allocated = disk.stat().st_blocks * 512
            except FileNotFoundError:
                allocated = 0
            growth += max(0, self._cache_size(disk) - allocated)
        return growth

    def _cache_record(self) -> dict[str, dict]:
        """Which job last used each cache disk, and when; unreadable means unknown."""
        names = {disk.name for disk in self.cache_disks()}
        try:
            fd = os.open(self.jail_base / CACHE_AFFINITY_RECORD, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as handle:
                data = handle.read(MAX_CACHE_RECORD_BYTES + 1)
            if len(data) > MAX_CACHE_RECORD_BYTES:
                return {}
            items = list(json.loads(data)["disks"].items())
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return {}
        record = {}
        for name, entry in items:
            try:
                affinity = validate_cache_affinity(entry["affinity"])
                at = entry["at"]
                # A comparison, not math.isfinite: a huge JSON integer must not
                # raise under the admission lock. NaN and infinity fail it too.
                if name in names and type(at) in (int, float) and 0 <= at <= MAX_CACHE_RECORD_TIME:
                    record[name] = {"affinity": affinity, "at": at}
            except (ValueError, TypeError, KeyError, OverflowError):
                continue
        return record

    def _save_cache_record(self, record: dict[str, dict]):
        path = self.jail_base / CACHE_AFFINITY_RECORD
        staged = path.with_name(path.name + ".tmp")
        try:
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(json.dumps({"disks": record}, sort_keys=True))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(staged, path)
        except OSError:
            pass  # Only the next choice loses its preference.

    def _forget_cache(self, disk: Path):
        """Drop a disk's record after it did not serve the lease it was chosen for."""
        record = self._cache_record()
        if record.pop(disk.name, None) is not None:
            self._save_cache_record(record)

    def _cache_for_lease(self, affinity: str | None = None):
        """A free, healthy cache disk, else ``None`` (the job runs cold).

        With several disks, concurrent VMs each get one, so a busy owner does
        not run all but one job cold. A free disk that last served the same
        ``affinity`` (the job's identity) is taken first, so a job finds its
        own build cache; otherwise the free disk used least recently, so the
        warmest disks stay with the jobs that filled them. A last disk of its
        own size comes first for the jobs it is kept for and last for all
        others, whatever it served before. A guest that could
        not check or mount its disk leaves ``<disk>.failed``; that disk is then
        set aside and a fresh one is created. The host never parses a
        guest-written filesystem itself. The caller holds the admission lock.
        """
        validate_cache_affinity(affinity)
        record = self._cache_record()
        kept = self.cache_disks()[-1] if self.last_cache_bytes is not None else None

        def preference(item):
            index, disk = item
            entry = record.get(disk.name, {})
            # 0: kept for this job, 1: a common disk, 2: kept for other jobs.
            rank = 1 if disk != kept else 0 if affinity in self.last_cache_affinities else 2
            return (rank, affinity is None or entry.get("affinity") != affinity, entry.get("at", 0), index)

        chosen, changed = None, False
        for _, disk in sorted(enumerate(self.cache_disks()), key=preference):
            try:
                failed = disk.with_name(disk.name + ".failed")
                if failed.exists() and disk.exists() and disk.stat().st_nlink == 1:
                    disk.rename(disk.with_name(f"{disk.name}.bad-{int(time())}"))
                    failed.unlink()
                if disk.exists() and disk.stat().st_nlink != 1:
                    continue  # a VM holds it
                before = disk.stat().st_ino if disk.exists() else None
                cache = ensure_cache_disk(disk, self._cache_size(disk), uid=self.uid, gid=self.gid)
                if cache.stat().st_ino != before:
                    # Set aside, resized or remade: it no longer holds anyone's cache.
                    changed = record.pop(disk.name, None) is not None or changed
                # Each holding VM adds a hard link; a count of one means it is free.
                if cache.stat().st_nlink != 1:
                    continue
                chosen = cache
                record[disk.name] = {"affinity": affinity, "at": time()}
                changed = True
            except (OSError, ValueError, subprocess.SubprocessError):
                # One attempt per admission: a hung mke2fs must not hold the
                # admission lock once per disk. Its contents are now unknown.
                changed = record.pop(disk.name, None) is not None or changed
            break
        if changed:
            self._save_cache_record(record)
        return chosen

    def template_path(self, template: ScratchTemplate) -> Path:
        """Where a configured template's file is, sealed or not. Its size is what staging leaves for scratch."""
        scratch_bytes = template.disk_bytes - self.image.path.stat().st_size
        return template_directory(self.jail_base) / template.name(scratch_bytes, self.image.sha256)

    def _template_for_lease(self, resources: Resources, affinity: str | None) -> Path | None:
        """The template configured for this exact disk size and job; staging still checks the file."""
        for template in self.scratch_templates:
            if template.disk_bytes == resources.disk_bytes and template.serves(affinity):
                try:
                    return self.template_path(template)
                except (OSError, ValueError):
                    return None
        return None

    def _headroom(self, *, exclude: str | None = None, incus_unused_mib: int | None = None) -> Resources:
        if self.incus_project is not None and incus_unused_mib is None:
            raise IncusUnavailable("Incus accounting is configured but was not read")
        with open("/dev/kvm", "r+b"):
            pass
        with open("/proc/meminfo") as memory:
            available = next(int(line.split()[1]) // 1024 for line in memory
                             if line.startswith("MemAvailable:"))
        vcpus = guest_mib = worker_mib = disk_bytes = disk_written = 0
        running_mib = charged_mib = growth_mib = 0
        now = time()
        vm_usage: dict[str, int] = {}
        running_vcpus = 0
        for allocation in self.allocations(exclude=exclude):
            # A partial directory charges the whole (overcommitted) budget: nothing else fits.
            grant = allocation.resources or replace(
                self.budget, memory_mib=math.floor(self.budget.memory_mib * self.memory_overcommit))
            vcpus += grant.vcpus
            guest_mib += grant.memory_mib
            worker_mib += grant.memory_mib + self.memory_margin_mib
            charge, whole = self._memory_charge(allocation, grant, now)
            charged_mib += charge
            growth_mib = max(growth_mib, whole - charge)
            disk_bytes += grant.disk_bytes
            if allocation.resources is not None:
                disk_written += min(allocation.disk_written, grant.disk_bytes)
            if allocation.running:
                # MemAvailable already excludes a running VM's anonymous
                # memory, so add that back once before charging its grant.
                running_mib += min(allocation.anon_bytes // MIB,
                                   grant.memory_mib + self.memory_margin_mib)
                usage = _cpu_usage_usec(allocation.resource_id + ".service", self.unit_cgroup)
                if usage is not None:
                    vm_usage[allocation.resource_id] = usage
                    running_vcpus += grant.vcpus
        # Every staged VM's vCPUs are charged whole, against ``vcpu_overcommit``
        # vCPUs per core. A busy VM's threads are also in the load average, so
        # take back the CPU the VMs were measured using (at most their vCPUs);
        # otherwise busy VMs are charged twice and any other work on the host
        # stops all new admissions.
        cores = len(os.sched_getaffinity(0))
        # A VM that has ended leaves its share in the load average for minutes.
        # That share runs nowhere any more, so it is no load on the host.
        credit, ended = self._vm_cpu_credit(vm_usage, running_vcpus)
        loadavg = max(0.0, os.getloadavg()[0] - ended)
        load = loadavg - credit
        idle_cpus = (math.floor(cores * self.vcpu_overcommit)
                     - math.ceil(max(0.0, load - VM_CPU_ROUNDING)) - vcpus)
        # Measured use still bounds an overcommitted host: the whole load
        # (busy VMs included) plus every staged VM not yet measured, charged
        # whole, must leave the new grant's cores free. Busy VMs therefore
        # stop admission. At 1.0 this is never below the line above.
        idle_cpus = min(idle_cpus, cores - math.ceil(max(0.0, loadavg - VM_CPU_ROUNDING)
                                                     + (vcpus - running_vcpus)))
        # Each staged VM keeps its whole grant and worker margin charged, unless
        # memory overcommit discounts a running one (``_memory_charge``). A
        # discounted VM may still grow to its whole grant, so the largest
        # discount stays free: any one VM can always reach its grant.
        memory = (available + running_mib - charged_mib - growth_mib
                  - self.memory_floor_mib - self.memory_margin_mib)
        if incus_unused_mib is not None:
            memory -= incus_unused_mib
        # Reflinked disks share extents until written, so charge their whole size.
        disk = self._pool_room(disk_written) - disk_bytes
        cpu_budget = math.floor(self.budget.vcpus * self.vcpu_overcommit) - vcpus
        memory_budget = math.floor(self.budget.memory_mib * self.memory_overcommit) - guest_mib
        if self.slice is not None:
            caps = _slice_caps(self.slice)
            if caps is None:
                # An uncapped slice enforces nothing that other owners charge for.
                return Resources(0, 0, 0)
            # The slice's CPUQuota still caps what its VMs use together.
            cpu_budget = min(cpu_budget, math.floor(caps.vcpus * self.vcpu_overcommit) - vcpus)
            # Each unit's MemoryMax is its guest grant plus the worker margin.
            # The slice's MemoryMax still holds every VM together: past it the
            # kernel stops one VM, not the host.
            memory_budget = min(memory_budget, math.floor(caps.memory_mib * self.memory_overcommit)
                                - worker_mib - self.memory_margin_mib)
        return Resources(
            max(0, min(cpu_budget, idle_cpus)),
            max(0, min(memory_budget, memory)),
            max(0, min(self.budget.disk_bytes - disk_bytes, disk)),
        )

    def _pool_room(self, disk_written: int) -> int:
        """The pool's room for whole grants, given what the staged VMs' scratch disks have written."""
        # Free space already excludes what the VMs have written, so add that
        # back once, less what the pool's free space does not show yet. Read
        # free space last: a write in between can then only lower the offer.
        pending = _btrfs_pending_bytes(self.jail_base) if disk_written else 0
        disk_written = max(0, disk_written - pending) if pending is not None else 0
        growth = self._cache_growth()
        storage = os.statvfs(self.jail_base)
        return storage.f_bavail * storage.f_frsize + disk_written - DISK_MARGIN - growth

    def empty_pool_room(self, *, exclude: str) -> int:
        """What the pool could grant with no VM staged, as far as can be proven; ``exclude`` is not added back."""
        with self._admission(shared=False):
            return self._pool_room(sum(
                min(item.disk_written, item.resources.disk_bytes)
                for item in self.allocations(exclude=exclude) if item.resources is not None))

    def _memory_charge(self, allocation: Allocation, grant: Resources, now: float) -> tuple[int, int]:
        """MiB the measured-memory check charges for one staged VM, its worker margin
        included, and what it would charge without the discount.

        Whole grant plus margin, except under ``memory_overcommit`` for a VM
        that is running, has run MEMORY_DISCOUNT_MIN_AGE_SECONDS, and has a
        grant of at most ``memory_discount_max_mib``: then its measured
        anonymous memory times the ratio, at least MEMORY_DISCOUNT_FLOOR of the
        grant and at most the grant, plus the margin.

        Under ``memory_overcommit`` a running VM's margin is charged by what it
        holds beyond its grant, at least WORKER_MEMORY_MARGIN_MIB. The rest of a
        margin is page cache, which MemAvailable already counts as free, so
        charging it whole held it back twice."""
        whole = grant.memory_mib + self.memory_margin_mib
        if self.memory_overcommit <= 1.0 or not allocation.running or allocation.resources is None:
            return whole, whole
        beyond = math.ceil(allocation.anon_bytes / MIB) - grant.memory_mib
        margin = min(self.memory_margin_mib, max(WORKER_MEMORY_MARGIN_MIB, beyond))
        whole = grant.memory_mib + margin
        if (grant.memory_mib > self.memory_discount_max_mib or allocation.staged_at is None
                or now - allocation.staged_at < MEMORY_DISCOUNT_MIN_AGE_SECONDS):
            return whole, whole
        used = math.ceil(allocation.anon_bytes / MIB * self.memory_overcommit)
        share = max(used, math.ceil(grant.memory_mib * MEMORY_DISCOUNT_FLOOR))
        return min(grant.memory_mib, share) + margin, whole

    def _vm_cpu_credit(self, usage: dict[str, int], vcpus: int) -> tuple[float, float]:
        """What VMs put into the load average: the running ones' share, at most
        their ``vcpus``, and what is left of the share of VMs that have ended.

        Each VM unit's cgroup CPU time is sampled in a small file beside the
        pool (the owner runs once per request and keeps no memory of its own).
        The rate between samples is smoothed exactly like the kernel's 1-minute
        load average, so a VM that just went busy is credited only as fast as
        its threads enter the load, and one that went idle stops being
        credited as its load decays. The rate is kept per VM, so the share of
        one that ended goes on decaying as the load average itself does. CPU a
        VM used after its last sample is not known and stays charged. The clock is CLOCK_MONOTONIC within one
        boot. A missing, unreadable, stale or other-boot sample credits
        nothing, which is the previous, stricter charge.
        """
        path = self.jail_base / VM_CPU_SAMPLE
        now = monotonic()
        try:
            boot = BOOT_ID.read_text().strip()
        except OSError:
            boot = ""
        try:
            previous = json.loads(path.read_text())
            at = float(previous["at"])
            before = {str(name): int(value) for name, value in previous["usage"].items()}
            smoothed = {str(name): float(value) for name, value in previous["rates"].items()}
            if (previous.get("boot") != boot or not math.isfinite(at)
                    or not all(math.isfinite(value) and value >= 0 for value in smoothed.values())):
                previous = None
        except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
            previous = None
        rates: dict[str, float] = {}
        if previous is not None and 0 <= now - at < VM_CPU_SAMPLE_MIN_SECONDS:
            # Too close to the last sample to measure: reuse it, keep it. An
            # ended VM's share is known to have gone on decaying meanwhile.
            decay = math.exp(-(now - at) / VM_CPU_LOAD_SECONDS)
            rates = {name: rate if name in usage else rate * decay for name, rate in smoothed.items()}
        else:
            if previous is not None and 0 < now - at <= VM_CPU_SAMPLE_MAX_SECONDS:
                elapsed = now - at
                decay = math.exp(-elapsed / VM_CPU_LOAD_SECONDS)
                for name in smoothed.keys() | usage.keys():
                    used = max(0, usage[name] - before[name]) if name in usage and name in before else 0
                    rate = smoothed.get(name, 0.0) * decay + used / 1_000_000 / elapsed * (1 - decay)
                    if name in usage or rate >= VM_CPU_FORGET:
                        rates[name] = rate
            try:
                staged = path.with_name(path.name + ".tmp")
                staged.write_text(json.dumps({"boot": boot, "at": now, "usage": usage, "rates": rates}))
                os.replace(staged, path)
            except OSError:
                pass
        running = sum(rate for name, rate in rates.items() if name in usage)
        return min(float(vcpus), running), sum(rate for name, rate in rates.items() if name not in usage)

    def _occupied(self) -> bool:
        provider = self.jail_base / "firecracker"
        return provider.exists() and any(provider.iterdir())

    def _runner_has_turn(self) -> bool:
        return self.turn_unit is not None and runner_has_turn(self.turn_unit)

    def wait_for_turn(self, poll: float = 2.0) -> None:
        """Return once no VM is staged or running here: the runner's ``ExecStartPre``.

        systemd shows the runner as starting before this runs, so an admission
        that has not read its state yet stages nothing. One that read it
        earlier did so under the admission lock and has staged its VM by the
        time the lock is free here. Running VMs finish their jobs; nothing
        stops them, and there is no timeout, because starting beside them is
        what the host has no memory for.
        """
        if self.turn_unit is None:
            raise ValueError("this owner takes turns with no runner: turn_unit is not set")
        while True:
            try:
                with bounded_lock(self.jail_base / ".admission.lock", ADMISSION_WAIT_SECONDS):
                    if not self._occupied():
                        return
            except BlockingIOError:
                pass  # another admission or teardown holds it: look again
            sleep(poll)

    def observe_capacity(self) -> HostCapacity:
        started = int(time())
        available = Resources(0, 0, 0)
        try:
            # Stay well inside the owner's 8 s observation RPC timeout:
            # at most 1 s per lock plus 3 s of Incus reads. A turn_unit adds two
            # systemd reads of at most 2 s; a late answer is no offer.
            with self._admission(1, incus_seconds=3) as incus_unused:
                if (self.memory_floor_mib > 0 and not self._runner_has_turn()
                        and all(path.is_file() for path in (
                            self.kernel.path, self.image.path, self.jailer, self.firecracker,
                        ))):
                    available = self._headroom(incus_unused_mib=incus_unused)
        except Exception:  # noqa: BLE001 - any observation failure offers nothing
            available = Resources(0, 0, 0)
        return HostCapacity(self.host, started + 5, available)

    def prepare(self, reservation: Reservation, image_sha256: str, resources: Resources, *,
                cache_affinity: str | None = None, cache_pool: str | None = None):
        """Stage a lease. It mounts a cache disk only if ``cache_pool`` is this
        owner's pool: a lease of another pool, or of none (a publish lease), runs
        without one."""
        _, unit = self._paths(reservation)
        if not resources.fits(self.budget) or image_sha256 != self.image.sha256:
            raise ValueError("host budget or toolchain image does not match the lease")
        validate_cache_affinity(cache_affinity)
        validate_cache_pool(cache_pool)
        if not 1 <= self.runtime_seconds <= MAX_RUNTIME_SECONDS or self.memory_floor_mib <= 0:
            raise ValueError("invalid local pilot limits")
        resource, _ = self._paths(reservation)
        # Only admission itself reads Incus; an unaccountable host defers.
        try:
            # Acquisition and Incus reads take at most 3 s + 3 s + 2 s, below
            # teardown's 10 s wait; a turn_unit's two systemd reads can add 4 s
            # when systemd barely answers. Staging the reflinked image also runs under
            # the lock; a teardown that times out reports incomplete cleanup
            # and the controller retries it.
            with self._admission(3, incus_seconds=3) as incus_unused:
                if resource.exists() or not self._unit_absent(unit):
                    raise CapacityUnavailable("this Firecracker lease already has host resources")
                if self._runner_has_turn():
                    # Read under the admission lock, which wait_for_turn takes too: read
                    # before it, the runner could start between the read and the staging.
                    # Not checked again at launch: the runner waits for a VM that is staged.
                    raise CapacityUnavailable("the host's static runner has its turn")
                if not resources.fits(self._headroom(incus_unused_mib=incus_unused)):
                    raise CapacityUnavailable("local host headroom no longer fits this Firecracker lease")
                cache = self._cache_for_lease(cache_affinity) if cache_pool == self.cache_pool else None
                template = self._template_for_lease(resources, cache_affinity)
                stage = lambda cache: stage_cold_boot(  # noqa: E731
                    self.jail_base, reservation.resource_id, self.kernel, self.image,
                    vcpus=resources.vcpus, memory_mib=resources.memory_mib, disk_bytes=resources.disk_bytes,
                    uid=self.uid, gid=self.gid, vsock=True, cache=cache, template=template)
                try:
                    root = stage(cache)
                except OSError:
                    if cache is None:
                        raise
                    # The cache is an optimisation; never fail the job for it,
                    # and never claim the unused disk holds this job's cache.
                    self._forget_cache(cache)
                    root = stage(None)
                with (root.parent / "allocation.json").open("x") as allocation:
                    json.dump(asdict(resources), allocation)
        except IncusUnavailable:
            raise CapacityUnavailable("local Incus guests could not be accounted for") from None

    def run(self, reservation: Reservation, credentials: JobCredentials) -> dict:
        return self.execute(self.launch(reservation), credentials)

    def launch(self, reservation: Reservation):
        """Recheck admission and durably record the launch.

        Admission is held only for this step, so other VMs can be admitted and
        retired while this one runs. Raises ``BlockingIOError`` before any
        change when admission stays busy.
        """
        # Busy here is retried by the controller before the phase changes.
        with self._admission(3, incus_seconds=3) as incus_unused:
            return self._launch(reservation, incus_unused)

    def execute(self, launch, credentials: JobCredentials) -> dict:
        return self._run(*launch, credentials)

    def _launch(self, reservation: Reservation, incus_unused_mib: int | None = None):
        resource, unit = self._paths(reservation)
        resources = Resources(**json.loads((resource / "allocation.json").read_text()))
        # Other VMs stay charged; this lease's own grant is what must still fit.
        if not resources.fits(self._headroom(exclude=reservation.resource_id,
                                             incus_unused_mib=incus_unused_mib)):
            raise RuntimeError("host CPU, memory or disk headroom changed before boot")
        pending = resource / "launch.pending"
        with pending.open("x") as marker:
            marker.write(BOOT_ID.read_text())
            marker.flush()
            os.fsync(marker.fileno())
        fd = os.open(resource, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return resource, unit, resources

    def _memory_properties(self, guest_mib: int) -> tuple:
        """The VM unit's memory limits: MemoryMax, and MemoryHigh for a large margin."""
        properties = ("--property", f"MemoryMax={guest_mib + self.memory_margin_mib}M")
        if self.memory_margin_mib >= MEMORY_HIGH_MIN_MARGIN_MIB:
            properties += ("--property", f"MemoryHigh={guest_mib + self.memory_margin_mib - MEMORY_HIGH_BELOW_MAX_MIB}M")
        return properties

    def _unit_command(self, resource: Path, unit: str, resources: Resources, module: str, runtime: int) -> list:
        """The bounded transient unit that runs one VM's worker ``module``."""
        return [
            "systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--unit", unit,
            *(("--slice", self.slice) if self.slice else ()),
            "--property", f"RuntimeMaxSec={runtime + 20}",
            "--property", f"CPUQuota={resources.vcpus * 100}%",
            *self._memory_properties(resources.memory_mib),
            "--property", "MemorySwapMax=0", "--property", f"TasksMax={128 + 4 * resources.vcpus}",
            "--property", "KillMode=control-group", "--property", "TimeoutStopSec=5",
            *(("--setenv", "CI_FLEET_EGRESS=" + ",".join(self.egress)) if self.egress else ()),
            "--working-directory", str(Path(__file__).resolve().parent.parent),
            sys.executable, "-B", "-m", module,
            str(resource / "root"), str(self.jailer), str(self.firecracker),
            str(self.tunnel.path), str(self.tunnel.owner_uid),
            str(self.uid), str(self.gid), str(runtime),
        ]

    def _run(self, resource: Path, unit: str, resources: Resources, credentials: JobCredentials) -> dict:
        if credentials.host_mode and not self.guest_sized:
            raise ValueError("the owner must provide the lease grant for host mode")
        timeout = self.runtime_seconds + 20
        command = self._unit_command(resource, unit, resources, "cifleet.firecracker_host", self.runtime_seconds)
        try:
            sized = (replace(credentials, vcpus=resources.vcpus, memory_mib=resources.memory_mib)
                     if self.guest_sized else credentials)
            response = subprocess.run(command, input=json.dumps(sized.wire()) + "\n",
                                      text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                      check=False, timeout=timeout + 15)
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("Firecracker unit start outcome is unresolved") from None

        # A successful --wait proves the launch request was processed. On a
        # lost response, teardown cancels the marker or stops the unit.
        if response.returncode != 0:
            raise RuntimeError("Firecracker systemd worker failed or did not acknowledge launch")
        report = json.loads(response.stdout)
        if not isinstance(report, dict) or not all(type(report.get(key)) is int for key in (
                "boot_to_ready_ms", "total_vm_ms", "vmm_exit_code")):
            raise RuntimeError("Firecracker worker did not return timing evidence")
        return report

    def teardown(self, reservation: Reservation) -> HostTeardown:
        # Teardown only releases capacity, so it never waits for another owner.
        with self._admission(shared=False):
            return self._teardown(reservation)

    def _stopped(self, unit: str) -> bool:
        if not self._unit_absent(unit):
            subprocess.run(["systemctl", "stop", unit], timeout=15, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return self._unit_absent(unit)

    def _teardown(self, reservation: Reservation) -> HostTeardown:
        resource, unit = self._paths(reservation)
        if not self._stopped(unit):
            return HostTeardown(False, False, False)
        # A start request may still be in flight. The worker enters only by
        # renaming launch.pending inside its unit, so claiming the marker first
        # guarantees no VM can boot from this directory afterwards.
        try:
            (resource / "launch.pending").rename(resource / "launch.cancelled")
        except FileNotFoundError:
            pass
        # A worker that entered before the claim runs inside the unit.
        if not self._stopped(unit):
            return HostTeardown(False, False, False)
        if resource.exists():
            shutil.rmtree(resource)
        absent = not resource.exists()
        return HostTeardown(True, absent, absent)

    @staticmethod
    def _unit_absent(unit: str) -> bool:
        response = subprocess.run(
            ["systemctl", "show", unit, "-p", "LoadState", "-p", "ActiveState"],
            timeout=8, check=False, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        fields = set(response.stdout.splitlines())
        return {"LoadState=not-found", "ActiveState=inactive"} <= fields
