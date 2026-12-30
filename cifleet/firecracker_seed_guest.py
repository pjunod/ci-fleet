"""Fill one scratch disk with one container image, inside a VM that runs no job.

``firecracker_seed`` puts this file in the place of ``firecracker_guest`` on the
seed VM's own disposable root disk. The pinned image's init then boots exactly
as for a job (same dockerd, same flags, same relay) and runs this instead of
taking a job. The disk it leaves becomes a scratch-disk template, so nothing
that names one daemon, and nothing a job could have made, may stay on it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from threading import Thread
import time

from .firecracker_vsock import guest_relay

# The seed drive: a boot script, this run's settings, the guest's answer, then
# this file. ``firecracker_seed`` writes it.
BLOCK = 4096
CONFIG_AT, RESULT_AT, SOURCE_AT = BLOCK, 16 * BLOCK, 17 * BLOCK
SEED_DRIVE = Path("/dev/ci-fleet-seed")
SCRATCH_DRIVE = "/dev/vdb"
SCRATCH = Path("/var/lib/ci-scratch")
DOCKER_ROOT = Path("/var/lib/docker")
DOCKERD_PID = Path("/var/run/docker.pid")
# Registry credentials live here, on the guest's tmpfs, never on the scratch disk.
CLIENT_CONFIG = Path("/run/ci-fleet-seed")
PULL_SECONDS = 600
STOP_SECONDS = 60
# What names one daemon. dockerd makes each again at its next start.
IDENTITY = ("engine-id", "network", "swarm")


def docker(*arguments, timeout: float = 30) -> str:
    result = subprocess.run(["docker", "--config", str(CLIENT_CONFIG), *arguments], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError(f"docker {arguments[0]} failed: {result.stderr.strip()[-600:]}")
    return result.stdout.strip()


def pull(image: str):
    docker("pull", "--quiet", image, timeout=PULL_SECONDS)
    # The runner looks the image up by this same reference before it pulls.
    if image not in json.loads(docker("image", "inspect", "--format", "{{json .RepoDigests}}", image)):
        raise RuntimeError("dockerd does not know the image by its pinned reference")
    if docker("ps", "--all", "--quiet") or docker("volume", "ls", "--quiet"):
        raise RuntimeError("the seed daemon holds a container or a volume")


def _running(pid: int) -> bool:
    try:
        # The state follows the command name, which may itself hold spaces.
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def stop_dockerd():
    pid = int(DOCKERD_PID.read_text())
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + STOP_SECONDS
    while _running(pid):
        if time.monotonic() >= deadline:
            raise RuntimeError("dockerd did not stop")
        time.sleep(0.2)


def clean(root: Path, scratch: Path):
    """Drop what identifies the stopped daemon; refuse a disk that holds anything but images."""
    for name in IDENTITY:
        path = root / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    for path in root.glob("containerd/daemon/*/uuid"):
        path.unlink()
    containers, volumes = root / "containers", root / "volumes"
    if containers.is_dir() and any(containers.iterdir()):
        raise RuntimeError("the seed disk holds a container")
    if volumes.is_dir() and any(path.is_dir() for path in volumes.iterdir()):
        raise RuntimeError("the seed disk holds a volume")
    if {path.name for path in scratch.iterdir()} - {"lost+found", "var"}:
        raise RuntimeError("the seed disk holds more than dockerd's data")


def unmount(path: Path):
    """A clean unmount is also the proof that no process still uses the disk."""
    deadline = time.monotonic() + STOP_SECONDS
    while subprocess.run(["busybox", "umount", str(path)], stdin=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, check=False).returncode:
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{path} stayed in use")
        time.sleep(0.5)


def seed(config: dict, endpoint: tuple[str, int]):
    CLIENT_CONFIG.mkdir(mode=0o700)
    if config.get("auth"):
        (CLIENT_CONFIG / "config.json").write_text(json.dumps(config["auth"]))
    with guest_relay(endpoint) as relay:
        listener = Thread(target=relay.serve_forever, daemon=True)
        listener.start()
        try:
            pull(config["image"])
        finally:
            relay.shutdown()
            listener.join()
    stop_dockerd()
    clean(DOCKER_ROOT, SCRATCH)
    unmount(DOCKER_ROOT)
    unmount(SCRATCH)
    if subprocess.run(["/sbin/e2fsck", "-fn", SCRATCH_DRIVE], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL, check=False).returncode:
        raise RuntimeError("the seeded filesystem did not check clean")


def main() -> int:
    with SEED_DRIVE.open("r+b", buffering=0) as drive:
        drive.seek(CONFIG_AT)
        config = json.loads(drive.read(RESULT_AT - CONFIG_AT).rstrip(b"\n"))
        try:
            seed(config, (sys.argv[1], int(sys.argv[2])))
            answer = {"sealed": config["image"]}
        except Exception as error:  # noqa: BLE001 - the operator's only account of a failed seed
            answer = {"failed": f"{type(error).__name__}: {error}"[:600]}
        drive.seek(RESULT_AT)
        drive.write(json.dumps(answer).encode().ljust(BLOCK, b"\n"))
        os.fsync(drive.fileno())
    return 0 if "sealed" in answer else 1


if __name__ == "__main__":
    raise SystemExit(main())
