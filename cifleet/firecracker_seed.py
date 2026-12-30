"""Make, list and remove a worker's scratch-disk templates (``firecracker_template``).

A template is filled in a VM of its own that runs no job. It boots the pinned
guest image unchanged, from a disposable copy, with a small seed drive in the
cache disk's place. That drive starts the image's own init with
``firecracker_seed_guest`` standing in for the job agent. The host then seals a
fresh copy of the disk the VM left, and removes the VM.
"""

from __future__ import annotations

import array
from contextlib import contextmanager
from dataclasses import asdict
import errno
import fcntl
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

from . import firecracker_pilot
from .firecracker import clone_disk, stage_cold_boot
from .firecracker_host import enter_worker, jailer_command, worker_arguments
from .firecracker_pilot import FirecrackerPilot, bounded_lock
from .firecracker_seed_guest import BLOCK, CONFIG_AT, RESULT_AT, SOURCE_AT
from .firecracker_template import (
    MAX_TEMPLATES, NAME, TEMPLATE_DIRECTORY, ScratchTemplate, check_clean_ext4, list_templates, template_directory,
)
from .firecracker_tunnel import ForgeTunnel
from .firecracker_vsock import host_relay
from .vm_jobs import validate_resource_id
from .vm_leases import CapacityUnavailable, Reservation, Resources

SEED_SECONDS = 900
SEED_VCPUS = 4
SEED_MEMORY_MIB = 8192
# How long the pool's other work may hold the admission lock before the seed VM is left to a later run.
BUSY_SECONDS = 180
COLLECT_SECONDS = 10
COMMIT_SECONDS = 120
# _IOR(0x94, 24, __u64) starts a btrfs commit and names it; _IOW(0x94, 22, __u64) waits for that one.
BTRFS_IOC_START_SYNC = 0x80089418
BTRFS_IOC_WAIT_SYNC = 0x40089416
SEED_LOCK = ".template-seed.lock"
# Names the seed VM before it is staged, so a later run can remove what an interrupted one left.
SEED_RECORD = ".template-seed.json"
SEED_DRIVE = ".template-seed.drive"
# The kernel hands the words after init= to it. The drive starts with this script.
SEED_INIT = "/usr/local/bin/busybox sh /dev/vdc"
SEED_SCRIPT = f"""{{
set -eu
export PATH=/usr/local/bin:/usr/bin:/bin
# Out of the init's sight, which would take a third drive for the cache disk.
mv /dev/vdc /dev/ci-fleet-seed
rm -rf /opt/ci-fleet/cifleet/__pycache__
dd if=/dev/ci-fleet-seed of=/opt/ci-fleet/cifleet/firecracker_guest.py bs={BLOCK} skip={SOURCE_AT // BLOCK} 2>/dev/null
exec /usr/local/bin/ci-fleet-guest-init
}}
"""


def seed_drive(image: str, auth: dict | None) -> bytes:
    """The seed drive's contents. Newlines pad each part: shell, JSON and Python all ignore them."""
    config = json.dumps({"image": image, "auth": auth}).encode()
    if len(config) > RESULT_AT - CONFIG_AT:
        raise ValueError("the registry credentials are too large")
    source = Path(__file__).with_name("firecracker_seed_guest.py").read_bytes()
    parts = ((SEED_SCRIPT.encode(), CONFIG_AT), (config, RESULT_AT - CONFIG_AT), (b"", SOURCE_AT - RESULT_AT),
             (source, -(-len(source) // BLOCK) * BLOCK))
    return b"".join(part.ljust(size, b"\n") for part, size in parts)


def _open_left(path: Path, uid: int) -> int:
    """Open a disk the ended seed VM left. Its jail belongs to the VM's user, so nothing there is assumed."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    metadata = os.fstat(fd)
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != uid or metadata.st_nlink != 1:
        os.close(fd)
        raise ValueError("the seed VM left an unexpected file")
    return fd


def seed_answer(root: Path, uid: int) -> dict:
    fd = _open_left(root / "cache.ext4", uid)
    try:
        answer = json.loads(os.pread(fd, BLOCK, RESULT_AT).strip(b"\n\0") or b"{}")
    except (ValueError, RecursionError):
        answer = {}
    finally:
        os.close(fd)
    return answer if isinstance(answer, dict) else {}


def seal(root: Path, target: Path, scratch_bytes: int, uid: int):
    """Keep the seeded disk as a new root-owned read-only file.

    It is a reflink copy in a private directory, not the VM's own file, so no
    descriptor or link from the VM's side ever leads to the template.
    """
    source = _open_left(root / "scratch.ext4", uid)
    staged = target.with_name(target.name + ".new")
    try:
        if os.fstat(source).st_size != scratch_bytes:
            raise ValueError("the seeded disk has another size")
        with staged.open("x+b") as output:
            clone_disk(source, output)
            check_clean_ext4(output.fileno())
            os.fchmod(output.fileno(), 0o400)
            os.fsync(output.fileno())
        os.replace(staged, target)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    finally:
        os.close(source)
    # Commit, so the pool's free space shows the template before the seed VM's
    # charge ends. Until then an offer could count its blocks as free.
    try:
        _fsync_directory(target.parent)
        commit_pool(target)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def commit_pool(path: Path):
    """Commit the btrfs transaction that holds what was just written, and wait for it.

    Unlike ``sync -f`` this does not write back the disks of the pool's running
    VMs. Another filesystem has no such call and shows used space at once.
    """
    failure = []

    def commit():
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                transaction = array.array("Q", [0])
                fcntl.ioctl(fd, BTRFS_IOC_START_SYNC, transaction)
                fcntl.ioctl(fd, BTRFS_IOC_WAIT_SYNC, transaction)
            finally:
                os.close(fd)
        except OSError as error:
            if error.errno != errno.ENOTTY:
                failure.append(error)

    # The wait has no timeout of its own, so a thread of ours bounds it.
    waiter = Thread(target=commit, daemon=True)
    waiter.start()
    waiter.join(COMMIT_SECONDS)
    if waiter.is_alive():
        raise RuntimeError(f"the pool did not commit within {COMMIT_SECONDS} s")
    if failure:
        raise failure[0]


class Interrupted(RuntimeError):
    """A signal asked the seed to stop; the VM is removed on the way out."""


@contextmanager
def _on_signals(handler):
    """Use ``handler`` for the signals that would end this process; one already ignored (nohup) stays so."""
    before = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    changed = [number for number, old in before.items() if old is not signal.SIG_IGN]
    try:
        for number in changed:
            signal.signal(number, handler)
        yield
    finally:
        for number in changed:
            signal.signal(number, before[number])


def _interrupt(number, _frame):
    for other in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(other, signal.SIG_IGN)  # the removal that follows is not interrupted again
    raise Interrupted(f"stopped by {signal.Signals(number).name}")


def _when_free(action):
    """Run ``action``, again while other work keeps the admission lock from it, for up to ``BUSY_SECONDS``."""
    deadline = monotonic() + BUSY_SECONDS
    while True:
        try:
            return action()
        except BlockingIOError:
            if monotonic() >= deadline:
                raise
            sleep(0.2)


def _fsync_directory(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _record(pilot: FirecrackerPilot, resource_id: str):
    """Durably name the seed VM before anything of it exists. Never replaces a record."""
    record = pilot.jail_base / SEED_RECORD
    staged = record.with_name(record.name + ".new")
    staged.unlink(missing_ok=True)
    with staged.open("x") as output:
        json.dump({"resource_id": resource_id, "boot": firecracker_pilot.BOOT_ID.read_text().strip()}, output)
        output.flush()
        os.fsync(output.fileno())
    os.link(staged, record)
    staged.unlink()
    _fsync_directory(pilot.jail_base)


def _leftover(pilot: FirecrackerPilot) -> dict | None:
    """The recorded seed VM, if a seed did not finish removing it."""
    record = pilot.jail_base / SEED_RECORD
    try:
        left = json.loads(record.read_text())
        validate_resource_id(left["resource_id"])
        return left
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError):
        raise RuntimeError(
            f"{record} does not name the seed VM it was written for, and that VM may still hold its room. Look for "
            f"one with: grep -l 'sh /dev/vdc' {pilot.jail_base}/firecracker/*/root/boot.json. If there is one, write "
            '{"resource_id": "ci-vm-..."} with its name into the record; if not, delete the record. '
            "Then run template-seed again") from None


def _forget(pilot: FirecrackerPilot):
    # A seed killed while it staged may have left the drive, which can hold registry credentials.
    (pilot.jail_base / SEED_DRIVE).unlink(missing_ok=True)
    (pilot.jail_base / SEED_RECORD).unlink(missing_ok=True)


def _retire(pilot: FirecrackerPilot, resource_id: str):
    """Remove the seed VM; if that cannot be done now, say what is left and what clears it."""
    lease = Reservation(resource_id, pilot.host, "reclaiming")
    with _on_signals(signal.SIG_IGN):
        try:
            complete, reason = _when_free(lambda: pilot.teardown(lease)).complete, "its removal could not be proven"
        except BlockingIOError:
            complete, reason = False, "the pool's admission lock stayed busy"
        except (OSError, subprocess.SubprocessError) as error:
            complete, reason = False, type(error).__name__
        if not complete:
            raise RuntimeError(f"the seed VM {resource_id} is left and keeps its room ({reason}); "
                               "clear it with: ci-fleet firecracker --config OWNER.json template-seed")
        _forget(pilot)


def retire_after_reboot(pilot: FirecrackerPilot):
    """Remove a seed VM of an earlier host boot, for the owner to call before it offers.

    No unit of that boot can still run and no seed holds the lock, so only its
    files are left. Anything less certain is for ``template-seed``: the VM then
    stays charged, which costs room but no safety.
    """
    if not (pilot.jail_base / SEED_RECORD).exists():
        return
    try:
        with bounded_lock(pilot.jail_base / SEED_LOCK, 0):
            left = _leftover(pilot)
            if left is None or left.get("boot") in (None, firecracker_pilot.BOOT_ID.read_text().strip()):
                return
            with pilot._admission(1, shared=False):
                if pilot._teardown(Reservation(left["resource_id"], pilot.host, "reclaiming")).complete:
                    _forget(pilot)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass


@contextmanager
def _exclusive(pilot: FirecrackerPilot):
    """Be the only seed or removal on this pool, with an interrupted seed's VM removed first."""
    try:
        with _on_signals(_interrupt), bounded_lock(pilot.jail_base / SEED_LOCK, 0):
            try:
                if (left := _leftover(pilot)) is not None:
                    _retire(pilot, left["resource_id"])
                yield
            except Interrupted:
                # The signal may have come between a seed's end and its removal,
                # so the record decides. Further signals are ignored by now.
                if (left := _leftover(pilot)) is not None:
                    _retire(pilot, left["resource_id"])
                raise
    except BlockingIOError:
        raise RuntimeError("another template command, or an admission, is in progress") from None
    except subprocess.SubprocessError as error:
        raise RuntimeError(f"seeding failed: {type(error).__name__}") from None


def _stage(pilot: FirecrackerPilot, lease: Reservation, resources: Resources, image: str, auth: dict | None):
    """Stage the seed VM as any lease is staged: under admission, its whole grant charged until teardown."""
    drive = pilot.jail_base / SEED_DRIVE
    drive.unlink(missing_ok=True)
    try:
        with os.fdopen(os.open(drive, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as output:
            output.write(seed_drive(image, auth))
            os.fchown(output.fileno(), pilot.uid, pilot.gid)
        with pilot._admission() as incus_unused:
            if pilot._runner_has_turn():
                raise CapacityUnavailable("the host's static runner has its turn")
            if not resources.fits(pilot._headroom(incus_unused_mib=incus_unused)):
                raise CapacityUnavailable("the host has no room for the seed VM now; try again when it is quieter")
            root = stage_cold_boot(
                pilot.jail_base, lease.resource_id, pilot.kernel, pilot.image, vcpus=resources.vcpus,
                memory_mib=resources.memory_mib, disk_bytes=resources.disk_bytes, uid=pilot.uid, gid=pilot.gid,
                vsock=True, cache=drive, init=SEED_INIT)
            with (root.parent / "allocation.json").open("x") as allocation:
                json.dump(asdict(resources), allocation)
    finally:
        # The jail holds the only link now, and goes with the VM.
        drive.unlink(missing_ok=True)


def _seed_one(pilot: FirecrackerPilot, template: ScratchTemplate, target: Path, auth: dict | None):
    lease = Reservation("ci-vm-" + uuid4().hex, pilot.host, "reserved")
    resources = Resources(min(SEED_VCPUS, pilot.budget.vcpus), min(SEED_MEMORY_MIB, pilot.budget.memory_mib),
                          template.disk_bytes)
    _record(pilot, lease.resource_id)
    try:
        _stage(pilot, lease, resources, template.image, auth)
        _fill(pilot, lease, template, target)
    except BaseException as error:
        try:
            _retire(pilot, lease.resource_id)
        except Interrupted:
            raise  # before the removal began; ``_exclusive`` does it
        except RuntimeError as left:
            raise RuntimeError(f"{error or type(error).__name__}; {left}") from error
        raise
    _retire(pilot, lease.resource_id)


def _fill(pilot: FirecrackerPilot, lease: Reservation, template: ScratchTemplate, target: Path):
    """Run the staged seed VM and seal what it made, if the pool still has room for the jobs it is for."""
    resource, unit, resources = pilot.launch(lease)
    command = pilot._unit_command(resource, unit, resources, "cifleet.firecracker_seed", SEED_SECONDS)
    ended = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=False, timeout=SEED_SECONDS + 35).returncode
    # systemd may collect the ended unit a moment after it has answered.
    deadline = monotonic() + COLLECT_SECONDS
    while not pilot._unit_absent(unit):
        if monotonic() >= deadline:
            raise RuntimeError("the seed VM's unit did not end")
        sleep(0.2)
    answer = seed_answer(resource / "root", pilot.uid)
    if ended or answer.get("sealed") != template.image:
        reason = str(answer.get("failed") or "the guest stopped without an answer")[:600]
        raise RuntimeError("seeding failed: " + "".join(c if " " <= c <= "~" else "?" for c in reason))
    try:
        # ``target`` did not exist before, so whatever stops this, a file there is one that was not fully checked.
        seal(resource / "root", target, int(NAME.fullmatch(target.name)[2]), pilot.uid)
        room = _when_free(lambda: pilot.empty_pool_room(exclude=lease.resource_id))
        if room < template.disk_bytes:
            raise RuntimeError(f"with this template the pool would hold {room} bytes for jobs when empty, fewer than "
                               f"the {template.disk_bytes} of the jobs it is for; it was removed. Grow the pool")
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def seed_templates(pilot: FirecrackerPilot, forge_origin: str, read_auth=lambda: None) -> list[dict]:
    """Seed each configured template that is not there yet; return what the pool now holds."""
    with _exclusive(pilot):
        if not pilot.scratch_templates:
            raise ValueError("this worker configures no scratch_templates")
        for template in pilot.scratch_templates:
            if not template.image.startswith(forge_origin.removeprefix("http://") + "/"):
                # The seed VM has the Forgejo relay and no other way out.
                raise ValueError("a scratch template's image must come from this worker's Forgejo registry")
        auth = read_auth()
        (pilot.jail_base / TEMPLATE_DIRECTORY).mkdir(mode=0o700, exist_ok=True)
        directory = template_directory(pilot.jail_base)
        for partial in directory.glob("*.new"):
            partial.unlink()
        for template in pilot.scratch_templates:
            target = pilot.template_path(template)
            if target.exists():
                continue
            if len(list(directory.iterdir())) >= MAX_TEMPLATES:
                raise ValueError(f"the pool already holds {MAX_TEMPLATES} templates; remove one first")
            _seed_one(pilot, template, target, auth)
    return templates(pilot)


def templates(pilot: FirecrackerPilot) -> list[dict]:
    """The pool's templates, and whether the configuration still uses each."""
    wanted = set()
    for template in pilot.scratch_templates:
        try:
            wanted.add(pilot.template_path(template).name)
        except FileNotFoundError:
            pass
    return [row | {"configured": row["name"] in wanted} for row in list_templates(pilot.jail_base)]


def remove_template(pilot: FirecrackerPilot, name: str):
    """Delete one template. VMs staged from it keep their own copies of its blocks."""
    with _exclusive(pilot):
        if not NAME.fullmatch(name):
            raise ValueError("name a template as template-list shows it")
        with pilot._admission(shared=False):
            (template_directory(pilot.jail_base) / name).unlink()


def main() -> int:
    """The seed VM's worker, inside its bounded unit: the relay, the VM and nothing to say to it."""
    args = worker_arguments()
    try:
        enter_worker(args.jail_root.parent)
        with (host_relay(args.jail_root, ForgeTunnel(args.tunnel_socket, args.tunnel_uid), uid=args.uid, gid=args.gid),
              subprocess.Popen(jailer_command(args.jail_root, args.jailer, args.firecracker, uid=args.uid, gid=args.gid),
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL) as process):
            try:
                return process.wait(timeout=args.runtime)
            finally:
                if process.poll() is None:
                    process.kill()
    except (OSError, ValueError, subprocess.SubprocessError):
        print("Firecracker seed worker failed", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
