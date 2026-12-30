"""One-job init payload for the trusted private Firecracker canary image."""

import argparse
from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
from threading import Event, Thread
import time
from uuid import UUID

from .firecracker_vsock import CONTROL_PORT, guest_relay


RUNNER = "/usr/local/bin/forgejo-runner"
# Image features: a heavy image ships dockerd and asks for egress.
DOCKERD = Path("/usr/bin/dockerd")  # init starts it when executable
EGRESS_MARKER = Path("/etc/ci-fleet-egress")
JOB_WORKDIR_PARENT = "/workspace"
SCRATCH = Path("/var/lib/ci-scratch")
CGROUP_ROOT = Path("/sys/fs/cgroup")
TOOL_CACHE = Path("/var/lib/ci-cache/tool-cache")
CACHE_FAILED = Path("/run/ci-cache-failed")
# dockerd's own log; init starts it at --log-level=warn.
DOCKERD_LOG = Path("/run/dockerd.log")
# The runner discards errors that arrive in a docker pull's response stream,
# so the daemon's log is the only place a failed pull explains itself.
DOCKER_LOG_LINES = 8
DOCKER_LOG_CHARS = 240
# The owner's whole reply to the controller is 8 KiB; the log gets this much.
DOCKER_LOG_BYTES = 3000
# Cache paths are keyed by runner name, so every job on this disk uses one.
CACHE_RUNNER_NAME = "ci-fleet-firecracker"
# How often the runner sends a running job's log and state to Forgejo (`runner.report_interval`; its own
# default is 1s). Every interval costs Forgejo one UpdateLog and one UpdateTask, even with nothing new.
# Forgejo calls a runner idle 10 s after its last report, so this stays well below that.
REPORT_INTERVAL = "5s"
DOCKER_DEFAULT_IMAGE = "data.forgejo.org/oci/node:22-bookworm"
MAX_CONTROL = 2048
GUEST_NAME = "ci-guest"  # firecracker-guest-init sets it
GUEST_UID = 65534


# Guest memory kept back from a docker-mode job's container for dockerd and
# the guest kernel; the container gets the rest, as a persistent runner's does.
CONTAINER_OVERHEAD_MIB = 2048
# The least a job may ask the guest to keep beside its container instead. Only
# a floor: this is baked into the guest image, so which margins the fleet uses
# is the controller's to decide.
MIN_CONTAINER_OVERHEAD_MIB = 256
# An uncapped job container is the guest OOM killer's preferred victim.
UNCAPPED_OOM_SCORE_ADJ = "--oom-score-adj=500"


@dataclass(frozen=True)
class JobCredentials:
    uuid: str
    token: str = field(repr=False)
    handle: str = field(repr=False)
    label: str
    # The lease's size, which a docker-mode guest turns into container limits.
    vcpus: int | None = None
    memory_mib: int | None = None
    host_mode: bool = False
    # A docker-mode job container without cgroup limits, for a lane that must
    # prove behaviour with no memory.max. The VM's own size still bounds it.
    uncapped_container: bool = False
    # Guest memory kept beside this job's container, if not CONTAINER_OVERHEAD_MIB.
    container_overhead_mib: int | None = None

    def wire(self) -> dict:
        """The frame sent across a process boundary.

        Unset size fields are left out, so a guest, worker or owner from before
        sized credentials still accepts an unsized job.
        """
        frame = {"uuid": self.uuid, "token": self.token, "handle": self.handle, "label": self.label}
        if self.vcpus is not None:
            frame |= {"vcpus": self.vcpus, "memory_mib": self.memory_mib}
        if self.host_mode:
            frame["host_mode"] = True
        if self.uncapped_container:
            # Left out when unset, so an older guest or owner still accepts
            # every capped job, and refuses an uncapped one instead of capping it.
            frame["uncapped_container"] = True
        if self.container_overhead_mib is not None:
            # Left out when unset, so an older guest or owner still accepts
            # every other job. It refuses this one: with its own, larger margin
            # it would give the container less memory than the job declared.
            frame["container_overhead_mib"] = self.container_overhead_mib
        return frame

    def __post_init__(self):
        if type(self.host_mode) is not bool:
            raise ValueError("invalid host execution mode")
        if type(self.uncapped_container) is not bool or (self.uncapped_container and self.host_mode):
            raise ValueError("invalid uncapped container mode")
        if (self.vcpus is None) != (self.memory_mib is None) or (self.vcpus is not None and not (
                type(self.vcpus) is int and type(self.memory_mib) is int
                and 1 <= self.vcpus <= 32 and 128 <= self.memory_mib <= 1 << 20)):
            raise ValueError("invalid job size")
        # The controller's frame has no size yet: the owner adds it. The guest
        # refuses a margin that still has none (``require_margin_applies``).
        if self.container_overhead_mib is not None and (
                self.host_mode or self.uncapped_container
                or type(self.container_overhead_mib) is not int
                or self.container_overhead_mib < MIN_CONTAINER_OVERHEAD_MIB
                or (self.memory_mib is not None and self.container_overhead_mib >= self.memory_mib)):
            raise ValueError("invalid container memory margin")
        if str(UUID(self.uuid)) != self.uuid:
            raise ValueError("invalid runner UUID")
        if not re.fullmatch(r"[0-9a-f]{40}", self.token):
            raise ValueError("invalid ephemeral runner token")
        if not re.fullmatch(r"[!-~]{1,256}", self.handle):
            raise ValueError("invalid exact-attempt handle")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", self.label):
            raise ValueError("invalid canary label")


MEMINFO = Path("/proc/meminfo")
SAMPLE_SECONDS = 0.5
USAGE_ACK_SECONDS = 2


def guest_memory(meminfo: Path = MEMINFO) -> tuple[int, int] | None:
    """(MemTotal, MemTotal - MemAvailable) in bytes, or ``None``."""
    try:
        fields = {}
        for line in meminfo.read_text().splitlines():
            name, _, rest = line.partition(":")
            value = rest.split()
            if name in ("MemTotal", "MemAvailable") and value and value[0].isdigit():
                fields[name] = int(value[0]) * 1024
        total = fields["MemTotal"]
        return total, max(0, total - fields["MemAvailable"])
    except (OSError, KeyError, ValueError):
        return None


class MemoryWatch:
    """The guest's used-memory high-water while the job runs."""

    def __init__(self, meminfo: Path = MEMINFO):
        self.meminfo = meminfo
        self.total = self.peak = None
        self.stop = Event()
        self.thread = Thread(target=self._run, daemon=True)

    def sample(self):
        reading = guest_memory(self.meminfo)
        if reading is not None:
            self.total = reading[0]
            self.peak = max(self.peak or 0, reading[1])

    def _run(self):
        while not self.stop.is_set():
            self.sample()
            self.stop.wait(SAMPLE_SECONDS)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join()
        self.sample()

    def usage(self) -> dict:
        usage = {} if self.peak is None else {"guest_used_peak_bytes": self.peak, "guest_total_bytes": self.total}
        if CACHE_FAILED.exists():
            usage["cache_failed"] = True
        if lines := docker_log():
            usage["docker_log"] = lines
        return usage


def docker_log(path: Path = DOCKERD_LOG) -> list[str]:
    """The last warnings and errors dockerd logged, shortened to printable ASCII.

    The host shows them with the job's receipt; they are the only record of
    a pull that failed inside the runner.
    """
    try:
        # The job runs as the guest's root and could swap the log for a FIFO
        # or a device, so never block on it and never read more than the tail.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as log:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return []
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - 65536))
            lines = log.read(65536).decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    kept = []
    for line in lines:
        match = re.search(r'level=(warning|error|fatal)\b', line)
        # One failed layer cancels all the others; those echoes would push
        # the line that explains the failure out of the kept tail.
        if not match or "context canceled" in line:
            continue
        line = re.sub(r'^time="[^"]*"\s*', "", line)
        line = "".join(char if " " <= char <= "~" else "?" for char in line)
        kept.append(line[:DOCKER_LOG_CHARS])
    kept = kept[-DOCKER_LOG_LINES:]
    while kept and len(json.dumps(kept)) > DOCKER_LOG_BYTES:
        kept.pop(0)
    return kept


def report_usage(connection, usage: dict):
    """Send the job's usage and wait briefly for the host to take it.

    The acknowledgement keeps the guest from powering off while the line is
    still in flight. An older host has already closed the channel; that is
    fine, and so is any other error.
    """
    try:
        connection.settimeout(USAGE_ACK_SECONDS)
        connection.sendall(json.dumps(usage, sort_keys=True).encode() + b"\n")
        connection.recv(8)
    except OSError:
        pass


def container_options(vcpus: int | None, memory_mib: int | None, *, uncapped: bool = False,
                      overhead_mib: int | None = None) -> str:
    """The job container's limits, set by the runner as on the persistent heavy runners.

    An uncapped job's container gets none, so it runs as the product's default
    install does; the guest's own size bounds it. It is made the guest kernel's
    first OOM victim instead, so a job that fills the guest cannot take down the
    runner, dockerd or the guest agent first. That is not a cgroup limit:
    memory.max stays ``max``.
    """
    if uncapped:
        return UNCAPPED_OOM_SCORE_ADJ
    overhead = CONTAINER_OVERHEAD_MIB if overhead_mib is None else overhead_mib
    if vcpus is None or memory_mib is None or memory_mib <= overhead:
        return ""
    memory = memory_mib - overhead
    return (f"--memory={memory}m --memory-swap={memory}m --cpus={vcpus} "
            f"--cpuset-cpus=0-{vcpus - 1} --pids-limit=4096")


def no_proxy(forge_address: str) -> str:
    """The addresses a guest reaches directly: itself, by any name, and the forge."""
    return f"localhost,127.0.0.1,{GUEST_NAME},127.0.1.1,{forge_address}"


def require_margin_applies(job: JobCredentials):
    """Refuse a margin this guest could only ignore: no size to take it from, or no job container."""
    if job.container_overhead_mib is not None and (job.memory_mib is None or not os.access(DOCKERD, os.X_OK)):
        raise ValueError("a container memory margin needs a sized heavy guest")


def runner_config(forge_address: str, proxy: str | None, options: str = "", *, host_mode: bool = False) -> str:
    """Runner settings for a heavy guest.

    Job containers share the guest's network namespace, so they reach Forgejo
    on its loopback alias and the egress proxy on loopback, and nothing else.

    A job works at `/workspace/<owner>/<repo>`, as on the persistent runners.
    Rust test binaries bake that path in (`env!("CARGO_MANIFEST_DIR")`), and a
    nextest archive built here runs on other runners. The tree is a job volume
    in dockerd's data, so it is still stored on the scratch disk.
    """
    envs = {}
    if proxy:
        envs = {"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
                "NO_PROXY": no_proxy(forge_address), "no_proxy": no_proxy(forge_address)}
    volumes = []
    if TOOL_CACHE.is_dir():
        envs = envs | {"RUNNER_TOOL_CACHE": str(TOOL_CACHE), "RUNNER_NAME": CACHE_RUNNER_NAME}
        options = (options + f" --volume={TOOL_CACHE}:{TOOL_CACHE}").strip()
        volumes = [str(TOOL_CACHE)]
    config = {
        "log": {"level": "info"},
        "runner": {"capacity": 1, "report_interval": REPORT_INTERVAL, "envs": envs},
        "cache": {"enabled": False},
        "container": {"network": "host", "privileged": False, "docker_host": "-",
                      "workdir_parent": JOB_WORKDIR_PARENT, "options": options, "valid_volumes": volumes},
    }
    # In both modes the runner also checks out every action step under this path.
    # Its default is in its home, on the guest's 256 MB /run; a job with many
    # steps filled that. Both of these are on the scratch disk.
    config["host"] = {"workdir_parent": JOB_WORKDIR_PARENT if host_mode else str(SCRATCH / "runner-actions")}
    return json.dumps(config)


def prepare_host_job(job: JobCredentials) -> Path:
    """Put the host runner in its own cgroup and its checkout on scratch."""
    if job.vcpus is None or job.memory_mib is None or job.memory_mib <= CONTAINER_OVERHEAD_MIB:
        raise ValueError("host mode needs a sized heavy guest")
    if not os.access(DOCKERD, os.X_OK) or not SCRATCH.is_mount():
        raise ValueError("host mode needs a heavy image with mounted scratch")
    source = SCRATCH / "work"
    source.mkdir()
    os.chown(source, GUEST_UID, GUEST_UID)
    home = SCRATCH / "home"
    home.mkdir(mode=0o700)
    os.chown(home, GUEST_UID, GUEST_UID)
    workspace = Path(JOB_WORKDIR_PARENT)
    workspace.mkdir(exist_ok=True)
    subprocess.run(["busybox", "mount", "-o", "bind", str(source), str(workspace)],
                   check=True, stdin=subprocess.DEVNULL, timeout=5)

    group = CGROUP_ROOT / "ci-fleet-host-job"
    group.mkdir()
    limits = {
        "memory.max": str((job.memory_mib - CONTAINER_OVERHEAD_MIB) * 2**20),
        "memory.swap.max": "0",
        "cpu.max": f"{job.vcpus * 100000} 100000",
        "cpuset.cpus": f"0-{job.vcpus - 1}",
        "pids.max": "4096",
    }
    for name, value in limits.items():
        (group / name).write_text(value + "\n")
    if (group / "cpuset.cpus.effective").read_text().strip() != ("0" if job.vcpus == 1 else limits["cpuset.cpus"]):
        raise ValueError("host mode cannot apply the lease CPU set")
    # Joining via cgroup.procs puts the runner's parent and all of its threads
    # in the leaf before any subprocess can pick the attempt up. Dockerd was
    # started by init and runs in a separate cgroup.
    (group / "cgroup.procs").write_text(f"{os.getpid()}\n")
    return home


def serve_one(endpoint: tuple[str, int]) -> int:
    proxy = None
    egress_thread = egress = None
    if EGRESS_MARKER.exists():
        from .firecracker_egress import GUEST_PROXY, guest_egress
        egress = guest_egress()
        egress_thread = Thread(target=egress.serve_forever, daemon=True)
        egress_thread.start()
        proxy = f"http://{GUEST_PROXY[0]}:{GUEST_PROXY[1]}"
    try:
        return _serve_one(endpoint, proxy, egress)
    finally:
        if egress is not None:
            egress.shutdown()
            egress_thread.join()


def _serve_one(endpoint: tuple[str, int], proxy: str | None, egress=None) -> int:
    with guest_relay(endpoint) as relay, socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM) as control:
        listener = Thread(target=relay.serve_forever, daemon=True)
        listener.start()
        try:
            control.bind((socket.VMADDR_CID_ANY, CONTROL_PORT))
            control.listen(1)
            control.settimeout(60)
            connection, peer = control.accept()
            control.close()
            if peer[0] != socket.VMADDR_CID_HOST:
                connection.close()
                raise ValueError("bootstrap connection must come from the host")
            connection.settimeout(10)
            data = b""
            while not data.endswith(b"\n") and len(data) <= MAX_CONTROL:
                chunk = connection.recv(MAX_CONTROL + 1 - len(data))
                if not chunk:
                    break
                data += chunk
            if len(data) > MAX_CONTROL or not data.endswith(b"\n"):
                connection.close()
                raise ValueError("invalid bootstrap frame")
            try:
                job = JobCredentials(**json.loads(data))
                require_margin_applies(job)
            except (ValueError, AttributeError, TypeError):
                connection.close()
                raise ValueError("invalid one-job credentials") from None
            host_home = prepare_host_job(job) if job.host_mode else None
            connection.sendall(b"accepted\n")

            # The runner reads its ephemeral token from a guest tmpfs file.
            # Canary jobs are trusted and execute as the same guest identity.
            home = Path("/run/ci-fleet")
            home.mkdir(mode=0o700)
            os.chown(home, GUEST_UID, GUEST_UID)
            token_path = home / "token"
            fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as token:
                token.write(job.token)
                os.fchown(token.fileno(), GUEST_UID, GUEST_UID)
            address, port = endpoint
            environment = {"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin"}
            command = [RUNNER, "one-job", "--url", f"http://{address}:{port}",
                       "--uuid", job.uuid, "--token-url", token_path.as_uri(), "--handle", job.handle]
            identity = {"user": GUEST_UID, "group": GUEST_UID, "extra_groups": []}
            if host_home is not None:
                environment["HOME"] = str(host_home)
                environment["XDG_CACHE_HOME"] = str(host_home / ".cache")
                config = home / "runner.json"
                config.write_text(runner_config(address, proxy, host_mode=True))
                config.chmod(0o644)
                command += ["--config", str(config), "--label", f"{job.label}:host"]
            elif os.access(DOCKERD, os.X_OK):
                # Docker mode: the job's own pinned container runs under the
                # guest's dockerd. The VM is the isolation boundary, and the
                # runner needs the docker socket, so it runs as the guest's root.
                config = home / "runner.json"
                config.write_text(runner_config(address, proxy, container_options(
                    job.vcpus, job.memory_mib, uncapped=job.uncapped_container,
                    overhead_mib=job.container_overhead_mib)))
                command += ["--config", str(config), "--label", f"{job.label}:docker://{DOCKER_DEFAULT_IMAGE}"]
                identity = {}
                os.chown(token_path, 0, 0)
            else:
                # A light image runs on the runner's defaults, except how often it reports.
                config = home / "runner.json"
                config.write_text(json.dumps({"runner": {"report_interval": REPORT_INTERVAL}}))
                config.chmod(0o644)
                command += ["--config", str(config), "--label", f"{job.label}:host"]
            if proxy:
                environment |= {"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy,
                                "NO_PROXY": no_proxy(address)}
            watch = MemoryWatch()
            try:
                with watch:
                    process = subprocess.run(
                        command, cwd=home, env=environment, **identity,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        check=False,
                    )
                return process.returncode
            finally:
                token_path.unlink(missing_ok=True)
                usage = watch.usage()
                # Sent only when it happened: an older host drops the memory
                # figures of a line that holds a name it does not know.
                if refused := relay.refused + (egress.refused if egress else 0):
                    usage["relay_refused"] = refused
                report_usage(connection, usage)
                connection.close()
        finally:
            relay.shutdown()
            listener.join()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("address", type=ipaddress.IPv4Address)
    parser.add_argument("port", type=int)
    args = parser.parse_args()
    return serve_one((str(args.address), args.port))


if __name__ == "__main__":
    raise SystemExit(main())
