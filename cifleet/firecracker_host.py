"""Run a private one-job guest inside a bounded host service."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

from .firecracker import template_shared_bytes
from .firecracker_egress import host_egress, parse_allowlist
from .firecracker_guest import JobCredentials
from .firecracker_tunnel import ForgeTunnel
from .firecracker_vsock import CONTROL_PORT, VSOCK_NAME, host_relay



def mark_failed_cache(jail_root: Path, jail_base: Path) -> None:
    """Mark the pool disk this jail linked (found by inode) for the pilot to
    set aside at its next admission. Every cache pool's disks are searched:
    cache*.ext4 and docker-cache*.ext4."""
    try:
        linked = (jail_root / "cache.ext4").stat()
        for disk in jail_base.glob("*cache*.ext4"):
            try:
                found = disk.stat()
            except OSError:
                continue
            if (found.st_dev, found.st_ino) == (linked.st_dev, linked.st_ino):
                disk.with_name(disk.name + ".failed").touch()
                break
    except OSError:
        pass

def wait_for_bootstrap(path: Path, process: subprocess.Popen, *, deadline: float) -> socket.socket:
    """Wait for the guest's one-use bootstrap listener without sending secrets."""
    while process.poll() is None and time.monotonic() < deadline:
        control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            control.settimeout(1)
            control.connect(str(path))
            control.sendall(f"CONNECT {CONTROL_PORT}\n".encode())
            with control.makefile("rb") as reader:
                reply = reader.readline(64)
            if reply.startswith(b"OK ") and reply.endswith(b"\n"):
                return control
        except OSError:
            pass
        control.close()
        time.sleep(0.05)
    raise RuntimeError("Firecracker guest did not become ready")


SAMPLE_SECONDS = 0.25


def own_cgroup(proc: Path = Path("/proc/self/cgroup"), root: Path = Path("/sys/fs/cgroup")) -> Path | None:
    """This worker's cgroup v2 directory: the VM unit, which also holds the VMM.

    The jailer is started without cgroup options, so Firecracker stays in this
    cgroup. The root cgroup is refused: its counters are host-wide.
    """
    try:
        for line in proc.read_text().splitlines():
            hierarchy, _, path = line.split(":", 2)
            parts = path.split("/")
            if hierarchy == "0" and path.startswith("/") and path != "/" and ".." not in parts:
                return root / path.lstrip("/")
    except (OSError, ValueError):
        pass
    return None


def _read_int(path: Path) -> int | None:
    try:
        value = path.read_text().strip()
    except (OSError, ValueError):
        return None
    return int(value) if value.isascii() and value.isdigit() else None


def _fields(path: Path) -> dict:
    """``name value`` lines with ASCII integer values."""
    try:
        lines = path.read_text().splitlines()
    except (OSError, ValueError):
        return {}
    fields = {}
    for line in lines:
        name, _, value = line.partition(" ")
        if value.isascii() and value.isdigit():
            fields[name] = int(value)
    return fields


CPU_KEYS = ("usage_usec", "user_usec", "system_usec")


class UsageMeter:
    """What the VM unit used: memory high-water and CPU time.

    ``vm_memory_peak_bytes`` is the unit cgroup's memory: guest RAM (anonymous
    on the host, so it includes the guest's own page cache), plus the VMM,
    this worker and page cache charged to the unit. It is bounded by the
    unit's MemoryMax, the guest size plus the worker margin. The kernel's
    memory.peak is used where present (5.19+), else memory.current is
    sampled. ``vm_memory_anon_peak_bytes`` is the sampled high-water of
    anonymous memory alone: guest RAM touched plus VMM and worker heap,
    without host page cache, the closer figure for a job's need.

    Metering never fails a job: any error leaves the fields out.
    """

    def __init__(self, cgroup: Path | None):
        self.cgroup = cgroup
        self.current = self.anon = None
        self.start_cpu = _fields(cgroup / "cpu.stat") if cgroup else {}

    def sample(self):
        try:
            if self.cgroup is None:
                return
            current = _read_int(self.cgroup / "memory.current")
            if current is not None:
                self.current = max(self.current or 0, current)
            anon = _fields(self.cgroup / "memory.stat").get("anon")
            if anon is not None:
                self.anon = max(self.anon or 0, anon)
        except Exception:  # noqa: BLE001 - telemetry must not fail the job
            pass

    def report(self) -> dict:
        try:
            if self.cgroup is None:
                return {}
            self.sample()
            usage = {}
            peak = _read_int(self.cgroup / "memory.peak")
            if peak is not None or self.current is not None:
                usage["vm_memory_peak_bytes"] = max(peak or 0, self.current or 0)
                usage["vm_memory_peak_source"] = "peak" if peak is not None else "sampled"
            if self.anon is not None:
                usage["vm_memory_anon_peak_bytes"] = self.anon
            end = _fields(self.cgroup / "cpu.stat")
            for key in CPU_KEYS:
                if key in end and key in self.start_cpu:
                    usage["vm_cpu_" + key] = max(0, end[key] - self.start_cpu[key])
            return usage
        except Exception:  # noqa: BLE001 - telemetry must not fail the job
            return {}


BTRFS = ("/usr/bin/btrfs", "/usr/sbin/btrfs", "/bin/btrfs", "/sbin/btrfs")


def disk_usage(disk: Path) -> dict:
    """What the job wrote to its copy-on-write root disk.

    The disk is a reflinked copy of the pinned image, so blocks the guest
    wrote are the file's exclusive extents. ``guest_disk_total_bytes`` is the
    disk's size, the most the job could use. Never fatal.
    """
    try:
        usage = {"guest_disk_total_bytes": disk.stat().st_size}
    except OSError:
        return {}
    tool = next((path for path in BTRFS if os.access(path, os.X_OK)), None)
    if tool is None:
        return usage
    try:
        # Flush guest writes still in host cache, so delayed allocation counts.
        fd = os.open(disk, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        # The unit allows 20 s past the guest runtime; stay well inside it.
        result = subprocess.run([tool, "filesystem", "du", "-s", "--raw", str(disk)], capture_output=True,
                                stdin=subprocess.DEVNULL, text=True, timeout=5, check=False,
                                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
        fields = result.stdout.strip().splitlines()[-1].split()
        if result.returncode == 0 and len(fields) >= 4 and fields[1].isascii() and fields[1].isdigit():
            usage["guest_disk_used_bytes"] = int(fields[1])
    except Exception:  # noqa: BLE001 - telemetry must not fail the job
        pass
    return usage


def scratch_disk_usage(disk: Path) -> dict:
    """Report allocated host blocks for the new, sparse scratch image."""
    try:
        info = disk.stat()
    except OSError:
        return {}
    # Read its allocation without forcing writeback of a potentially large disk
    # at the worker's runtime deadline. Blocks it was given by a template are
    # not the job's, so they are reported apart; a rewrite of one is not seen.
    usage = {"guest_scratch_disk_total_bytes": info.st_size}
    shared = template_shared_bytes(disk.parent.parent)
    if shared is not None:
        usage["guest_scratch_disk_used_bytes"] = max(0, info.st_blocks * 512 - shared)
    if shared:
        usage["guest_scratch_disk_template_bytes"] = shared
    return usage


# Room for the memory figures plus the guest's dockerd warnings.
MAX_USAGE_LINE = 4096
GUEST_USAGE = ("guest_used_peak_bytes", "guest_total_bytes")
DOCKER_LOG_LINES = 8
DOCKER_LOG_CHARS = 240
DOCKER_LOG_BYTES = 3000


def _docker_log(value) -> list[str] | None:
    """The guest's dockerd lines, if they are the bounded printable list it sends."""
    if (isinstance(value, list) and 1 <= len(value) <= DOCKER_LOG_LINES
            and all(type(line) is str and 0 < len(line) <= DOCKER_LOG_CHARS
                    and all(" " <= char <= "~" for char in line) for line in value)
            and len(json.dumps(value)) <= DOCKER_LOG_BYTES):
        return value
    return None


class GuestUsage:
    """The guest's own usage line on the control channel, if it sends one."""

    def __init__(self, control: socket.socket):
        self.control = control
        self.buffer = b""
        self.usage = {}
        self.cache_failed = False
        self.docker_log = None
        self.relay_refused = 0
        self.done = False
        control.setblocking(False)

    def poll(self):
        if self.done:
            return
        try:
            while not self.done:
                chunk = self.control.recv(MAX_USAGE_LINE + 1 - len(self.buffer))
                if not chunk:
                    self.done = True
                    break
                self.buffer += chunk
                if b"\n" in self.buffer or len(self.buffer) > MAX_USAGE_LINE:
                    self._finish()
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            self.done = True

    def _finish(self):
        self.done = True
        line = self.buffer.split(b"\n", 1)[0]
        try:
            value = json.loads(line) if len(line) <= MAX_USAGE_LINE else None
        except (ValueError, RecursionError):
            # A hostile guest may nest deeply enough to exhaust the parser.
            value = None
        if isinstance(value, dict) and value.get("cache_failed") is True:
            self.cache_failed = True
            value = {key: item for key, item in value.items() if key != "cache_failed"}
        if isinstance(value, dict) and "docker_log" in value:
            # Text from inside the VM: kept only in its bounded shape, and
            # never a reason to drop the memory figures beside it.
            self.docker_log = _docker_log(value["docker_log"])
            value = {key: item for key, item in value.items() if key != "docker_log"}
        if isinstance(value, dict) and "relay_refused" in value:
            count = value["relay_refused"]
            if type(count) is int and 0 <= count < 2**50:
                self.relay_refused = count
            value = {key: item for key, item in value.items() if key != "relay_refused"}
        if (isinstance(value, dict) and set(value) == set(GUEST_USAGE)
                and all(type(value[key]) is int and 0 <= value[key] < 2**50 for key in GUEST_USAGE)
                and value["guest_used_peak_bytes"] <= value["guest_total_bytes"]):
            self.usage = value
        try:
            self.control.sendall(b"ok\n")
        except OSError:
            pass


def jailer_command(jail_root: Path, jailer: Path, firecracker: Path, *, uid: int, gid: int) -> list[str]:
    vm_dir = jail_root.parent
    return [str(jailer), "--id", vm_dir.name, "--exec-file", str(firecracker),
            "--uid", str(uid), "--gid", str(gid), "--chroot-base-dir", str(vm_dir.parent.parent),
            "--", "--no-api", "--config-file", "/boot.json"]


def run_guest(jail_root: Path, jailer: Path, firecracker: Path, tunnel: ForgeTunnel,
              credentials: JobCredentials, *, uid: int, gid: int, runtime: float) -> dict:
    """Start and observe the VM. Callers reconcile Forgejo independently."""
    vm_dir = jail_root.parent
    jail_base = vm_dir.parent.parent
    if firecracker.name != "firecracker":
        raise ValueError("Firecracker executable must be named firecracker")
    meter = UsageMeter(own_cgroup())
    boot_started = time.monotonic()
    allowlist = parse_allowlist([entry for entry in os.environ.get("CI_FLEET_EGRESS", "").split(",") if entry])
    with host_relay(jail_root, tunnel, uid=uid, gid=gid) as relay, \
            host_egress(jail_root, allowlist, uid=uid, gid=gid) as refusals:
        with subprocess.Popen(
            jailer_command(jail_root, jailer, firecracker, uid=uid, gid=gid),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as process:
            try:
                with wait_for_bootstrap(jail_root / VSOCK_NAME, process,
                                        deadline=boot_started + min(20, runtime)) as control:
                    ready = time.monotonic()
                    control.settimeout(10)
                    control.sendall(json.dumps(credentials.wire()).encode() + b"\n")
                    # One byte at a time, so a fast guest's usage line stays unread.
                    accepted = b""
                    while not accepted.endswith(b"\n") and len(accepted) < 32:
                        chunk = control.recv(1)
                        if not chunk:
                            break
                        accepted += chunk
                    if accepted != b"accepted\n":
                        raise RuntimeError("guest did not acknowledge the one-job request")
                    guest = GuestUsage(control)
                    deadline = boot_started + runtime
                    while process.poll() is None:
                        guest.poll()
                        meter.sample()
                        left = deadline - time.monotonic()
                        if left <= 0:
                            raise subprocess.TimeoutExpired(str(firecracker), runtime)
                        try:
                            process.wait(timeout=min(SAMPLE_SECONDS, left))
                        except subprocess.TimeoutExpired:
                            pass
                    guest.poll()
                if guest.cache_failed:
                    mark_failed_cache(jail_root, jail_base)
                refused = relay.refused + guest.relay_refused
                return {
                    "boot_to_ready_ms": round((ready - boot_started) * 1000),
                    "total_vm_ms": round((time.monotonic() - boot_started) * 1000),
                    "vmm_exit_code": process.returncode,
                    **meter.report(),
                    **disk_usage(jail_root / "root.ext4"),
                    **scratch_disk_usage(jail_root / "scratch.ext4"),
                    "cache_attached": (jail_root / "cache.ext4").exists(),
                    **({"cache_failed": True} if guest.cache_failed else {}),
                    **guest.usage,
                    **({"docker_log": guest.docker_log} if guest.docker_log else {}),
                    **({"egress_refused": list(refusals)} if refusals else {}),
                    **({"relay_refused": refused} if refused else {}),
                }
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


def worker_arguments():
    parser = argparse.ArgumentParser()
    parser.add_argument("jail_root", type=Path)
    parser.add_argument("jailer", type=Path)
    parser.add_argument("firecracker", type=Path)
    parser.add_argument("tunnel_socket", type=Path)
    parser.add_argument("tunnel_uid", type=int)
    parser.add_argument("uid", type=int)
    parser.add_argument("gid", type=int)
    parser.add_argument("runtime", type=int)
    return parser.parse_args()


def enter_worker(resource: Path):
    """Claim the launch, so a teardown that cancelled it wins over a late start."""
    # The atomic rename supplies durable proof that this particular start
    # entered the worker even when systemd later collects a failed unit.
    (resource / "launch.pending").rename(resource / "launch.entered")
    fd = os.open(resource, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def main():
    args = worker_arguments()
    try:
        enter_worker(args.jail_root.parent)
        raw = sys.stdin.buffer.readline(2049)
        if len(raw) > 2048 or not raw.endswith(b"\n"):
            raise ValueError("invalid one-job credential frame")
        credentials = JobCredentials(**json.loads(raw))
        evidence = run_guest(
            args.jail_root, args.jailer, args.firecracker,
            ForgeTunnel(args.tunnel_socket, args.tunnel_uid), credentials,
            uid=args.uid, gid=args.gid, runtime=args.runtime,
        )
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
        # Boot diagnostics from this credential-bearing service must not dump inputs.
        print("Firecracker one-job worker failed", file=sys.stderr)
        return 2
    print(json.dumps(evidence))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
