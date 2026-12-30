"""Stage a cold Firecracker boot in an owned, offline jail."""

from __future__ import annotations

from dataclasses import dataclass
import array
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import stat
import sys

from .firecracker_template import open_template
from .firecracker_vsock import VSOCK_NAME


# Linux's FICLONE ABI is fixed on the AMD64 hosts supported by the canary.
FICLONE = 0x40049409
# The inode-flags ioctls and btrfs's no-copy-on-write flag (`chattr +C`).
FS_IOC_GETFLAGS = 0x80086601
FS_IOC_SETFLAGS = 0x40086602
FS_NOCOW_FL = 0x00800000
# A filesystem without inode flags or without this one (tmpfs, ext4, FUSE).
_NO_INODE_FLAG = (errno.ENOTTY, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS, errno.EPERM)
# Guest RAM fills with page cache, and the host cannot tell cache from a job's own
# memory. The guest kernel therefore drops file cache nobody touched for a minute
# (DAMON_RECLAIM, never a process's own memory: skip_anon) and reports the freed pages
# through the balloon device below. The watermarks are free memory in thousandths:
# these keep it on at any level of free memory. It goes over at most 256 MiB of
# addresses and uses at most 20 ms of CPU a second.
GUEST_CACHE_TRIM = " ".join(f"damon_reclaim.{name}={value}" for name, value in (
    ("enabled", "Y"), ("skip_anon", "Y"), ("min_age", 60_000_000),
    ("quota_ms", 20), ("quota_sz", 256 * 1024 * 1024), ("quota_reset_interval_ms", 1000),
    ("wmarks_high", 1000), ("wmarks_mid", 999), ("wmarks_low", 0),
))
# Firecracker's x86 guests have RAM up to 3 GiB and the rest from 4 GiB on.
GUEST_LOW_RAM_MIB = 3072
GUEST_HIGH_RAM_START_MIB = 4096


def guest_cache_trim(memory_mib: int) -> str:
    """The trim's boot arguments. Left alone, it watches only the largest piece of
    RAM, and a guest above 3 GiB has two: name the whole span, hole included."""
    if memory_mib <= GUEST_LOW_RAM_MIB:
        return GUEST_CACHE_TRIM
    end = GUEST_HIGH_RAM_START_MIB + memory_mib - GUEST_LOW_RAM_MIB
    return (f"{GUEST_CACHE_TRIM} damon_reclaim.monitor_region_start={1024 * 1024}"
            f" damon_reclaim.monitor_region_end={end * 1024 * 1024}")


@dataclass(frozen=True)
class ImageFile:
    path: Path
    sha256: str

    def __post_init__(self):
        if not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("image files must have a SHA-256 pin")

    def stage(self, target: Path, *, reflink: bool):
        # Pass the opened source to FICLONE. Hash the staged inode before
        # handing it to the jailer, so a replaced pathname cannot change it.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(self.path, flags), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError("image asset must be a regular file")
            with target.open("x+b") as staged:
                if reflink:
                    if sys.platform != "linux":
                        raise ValueError("root disk reflink requires a Linux host")
                    fcntl.ioctl(staged.fileno(), FICLONE, source.fileno())
                else:
                    shutil.copyfileobj(source, staged)
                    staged.flush()
                staged.seek(0)
                if hashlib.file_digest(staged, "sha256").hexdigest() != self.sha256:
                    raise ValueError("staged image does not match the pinned SHA-256")


SCRATCH_MINIMUM = 1 << 30
MKE2FS = "/usr/sbin/mke2fs" if os.path.exists("/usr/sbin/mke2fs") else "/sbin/mke2fs"


def _nocow(fd: int, *, set_it: bool = False) -> bool | None:
    """Whether the file is no-copy-on-write, after setting the flag if asked.

    ``None`` means its filesystem has no such flag. btrfs takes the flag only
    while a file is empty, and then writes the file's blocks in place.
    """
    try:
        flags = array.array("i", [0])
        fcntl.ioctl(fd, FS_IOC_GETFLAGS, flags, True)
        if set_it and not flags[0] & FS_NOCOW_FL:
            fcntl.ioctl(fd, FS_IOC_SETFLAGS, array.array("i", [flags[0] | FS_NOCOW_FL]))
            fcntl.ioctl(fd, FS_IOC_GETFLAGS, flags, True)
    except OSError as error:
        if error.errno in _NO_INODE_FLAG:
            return None
        raise
    return bool(flags[0] & FS_NOCOW_FL)


def ensure_cache_disk(path: Path, size_bytes: int, *, uid: int, gid: int) -> Path:
    """Create the persistent cache disk once; return it.

    A free disk of another size is from an earlier ``cache.gib`` and is made
    again at the configured size: it only holds a cache, and the pool reserves
    only the configured size for it. A disk a VM holds is left alone.

    On a pool that supports it, the disk is no-copy-on-write. Otherwise each
    guest write gives a block a new extent, the old extent stays referenced
    while any block of it is, and the pool loses free space job after job that
    the cache reservation does not count. A free copy-on-write disk is
    replaced for the same reason, but only by a disk that took the flag, so a
    pool that cannot keep it never loses its cache to the attempt.
    """
    try:
        current = path.lstat()
    except FileNotFoundError:
        current = None
    replace_copy_on_write = False
    if current is not None and stat.S_ISREG(current.st_mode) and current.st_nlink == 1:
        if current.st_size != size_bytes:
            path.unlink()
        else:
            existing = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                replace_copy_on_write = _nocow(existing) is False
            finally:
                os.close(existing)
    if replace_copy_on_write or not path.exists():
        partial = path.with_name(path.name + ".new")
        partial.unlink(missing_ok=True)
        with partial.open("x+b") as output:
            took = _nocow(output.fileno(), set_it=True)
            if replace_copy_on_write and not took:
                output.close()
                partial.unlink()
                return _checked_cache(path, uid, gid)
            output.truncate(size_bytes)
        subprocess.run([MKE2FS, "-q", "-F", "-t", "ext4", "-m", "0", "-L", "ci-cache",
                        "-E", "lazy_itable_init=1,lazy_journal_init=1", str(partial)],
                       check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=20, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
        os.chown(partial, uid, gid)
        partial.chmod(0o600)
        os.replace(partial, path)
    return _checked_cache(path, uid, gid)


def _checked_cache(path: Path, uid: int, gid: int) -> Path:
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or (metadata.st_uid, metadata.st_gid) != (uid, gid):
        raise ValueError("the cache disk must be a regular file owned by the jailer identity")
    return path


# Beside a jail's root, out of the guest's reach: how much of the VM's scratch
# disk was the template's when it was staged.
TEMPLATE_RECORD = "scratch-template.json"
GUEST_INIT = "/usr/local/bin/ci-fleet-guest-init"


def clone_disk(source: int, output) -> int:
    """Make the new, empty file ``output`` a reflink copy of ``source``; return the bytes they share.

    btrfs clones only between files that agree on no-copy-on-write. The flag
    keeps its meaning on the copy: a block still shared with the source gets
    new space at its first rewrite, and is written in place from then on.
    """
    if sys.platform != "linux":
        raise ValueError("a scratch template needs a Linux host")
    if _nocow(output.fileno(), set_it=True) != _nocow(source):
        raise ValueError("the scratch template and the new disk differ in copy-on-write")
    fcntl.ioctl(output.fileno(), FICLONE, source)
    before, after = os.fstat(source), os.fstat(output.fileno())
    if after.st_size != before.st_size:
        raise ValueError("the scratch disk is not a whole copy of its template")
    return max(before.st_blocks, after.st_blocks) * 512


def _scratch_from_template(template: Path, scratch: Path, size_bytes: int, record: Path) -> bool:
    """Stage ``scratch`` as a copy of a sealed template, or leave nothing and return ``False``."""
    try:
        source = open_template(template, size_bytes)
        try:
            with scratch.open("x+b") as output:
                shared = clone_disk(source, output)
        finally:
            os.close(source)
        with record.open("x") as output:
            json.dump({"shared_bytes": shared}, output)
        return True
    except (OSError, ValueError):
        # A template only saves time: without one the disk is made as ever.
        scratch.unlink(missing_ok=True)
        record.unlink(missing_ok=True)
        return False


def template_shared_bytes(resource: Path) -> int | None:
    """What a staged VM's scratch disk shared with its template: 0 without one, ``None`` if unknown."""
    try:
        shared = json.loads((resource / TEMPLATE_RECORD).read_text())["shared_bytes"]
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None
    return shared if type(shared) is int and shared >= 0 else None


def stage_cold_boot(jail_base: Path, resource_id: str, kernel: ImageFile, rootfs: ImageFile,
                    *, vcpus: int, memory_mib: int, disk_bytes: int, uid: int, gid: int, vsock: bool = False,
                    cache: Path | None = None, template: Path | None = None, init: str = GUEST_INIT) -> Path:
    """Create the jail under a private operator-owned base on a reflink filesystem.

    Return the jail root. The launcher owns its removal after the VMM is gone.
    The caller must reserve the boot resources, including disk growth, first.
    """
    if not re.fullmatch(r"ci-vm-[0-9a-f]{32}", resource_id):
        raise ValueError("invalid Firecracker resource ID")
    if type(vcpus) is not int or not 1 <= vcpus <= 32:
        raise ValueError("invalid Firecracker vCPU count")
    if type(memory_mib) is not int or memory_mib < 128:
        raise ValueError("at least 128 MiB of guest memory is required")
    if any(type(value) is not int or value <= 0 for value in (uid, gid, disk_bytes)):
        raise ValueError("invalid non-root jailer identity or disk allocation")

    base = jail_base.lstat()
    if (not stat.S_ISDIR(base.st_mode) or base.st_uid != os.geteuid()
            or base.st_mode & 0o022):
        raise ValueError("jail base must be an operator-owned directory without shared writes")

    # The jailer places guests under a path named for its exec-file basename.
    provider = jail_base / "firecracker"
    provider.mkdir(mode=0o700, exist_ok=True)
    provider_stat = provider.lstat()
    if (not stat.S_ISDIR(provider_stat.st_mode) or provider_stat.st_uid != os.geteuid()
            or provider_stat.st_mode & 0o022):
        raise ValueError("invalid Firecracker jail directory")
    resource = provider / resource_id
    resource.mkdir(mode=0o700)
    root = resource / "root"

    try:
        root.mkdir(mode=0o700)
        kernel.stage(root / "vmlinux", reflink=False)
        disk = root / "root.ext4"
        rootfs.stage(disk, reflink=True)
        if disk.stat().st_size > disk_bytes:
            raise ValueError("copy-on-write disk exceeds its reserved size")
        os.chown(disk, uid, gid)
        disk.chmod(0o600)
        # A job's disk budget beyond the image becomes a sparse scratch disk
        # for its build tree and container storage. Small budgets add none.
        scratch_bytes = disk_bytes - disk.stat().st_size
        scratch = None
        if scratch_bytes >= SCRATCH_MINIMUM:
            scratch = root / "scratch.ext4"
            if template is None or not _scratch_from_template(
                    template, scratch, scratch_bytes, resource / TEMPLATE_RECORD):
                with scratch.open("x+b") as output:
                    # Written in place, a rewrite never needs new pool space, so
                    # the blocks it has are blocks it cannot ask for again. This
                    # also turns btrfs checksums off, for a disk that is deleted
                    # with its VM.
                    _nocow(output.fileno(), set_it=True)
                    output.truncate(scratch_bytes)
                # Large-file inode tables keep the guest's lazy init small. The
                # guest kernel is recent (6.18), so host mke2fs defaults mount.
                subprocess.run([MKE2FS, "-q", "-F", "-t", "ext4", "-T", "huge", "-m", "0",
                                "-E", "lazy_itable_init=1,lazy_journal_init=1", str(scratch)],
                               check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=20, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
            os.chown(scratch, uid, gid)
            scratch.chmod(0o600)
        if cache is not None:
            if scratch is None:
                # The guest finds the cache as the third drive.
                raise ValueError("a cache disk needs a scratch disk before it")
            # The persistent cache disk joins this jail as a hard link, so the
            # jail's removal drops only the link and the cache survives.
            os.link(cache, root / "cache.ext4")
        (root / "vmlinux").chmod(0o444)
        config = {
            "boot-source": {
                "kernel_image_path": "/vmlinux",
                # psi=1: the guest kernel builds pressure accounting in but leaves it off,
                # and jobs read memory.pressure to tell waiting for memory from working.
                "boot_args": f"console=ttyS0 reboot=k panic=1 psi=1 {guest_cache_trim(memory_mib)} root=/dev/vda rw",
            },
            "drives": [{
                "drive_id": "rootfs",
                "path_on_host": "/root.ext4",
                "is_root_device": True,
                "is_read_only": False,
            }] + ([{
                "drive_id": "scratch",
                "path_on_host": "/scratch.ext4",
                "is_root_device": False,
                "is_read_only": False,
            }] if scratch is not None else []) + ([{
                "drive_id": "cache",
                "path_on_host": "/cache.ext4",
                "is_root_device": False,
                "is_read_only": False,
                # A persistent disk must honor guest flushes across a host crash.
                "cache_type": "Writeback",
            }] if cache is not None else []),
            "machine-config": {"vcpu_count": vcpus, "mem_size_mib": memory_mib, "smt": False},
            # Never inflated: it takes nothing from the guest. It only lets the guest
            # report memory it freed, which the host then has back until the guest
            # touches it again.
            "balloon": {"amount_mib": 0, "deflate_on_oom": False, "stats_polling_interval_s": 0,
                        "free_page_reporting": True},
        }
        if vsock:
            config["boot-source"]["boot_args"] += f" init={init}"
            config["vsock"] = {"guest_cid": 3, "uds_path": f"/{VSOCK_NAME}"}
        with (root / "boot.json").open("x") as output:
            json.dump(config, output)
        (root / "boot.json").chmod(0o444)
    except BaseException:
        shutil.rmtree(resource)
        raise
    return root
