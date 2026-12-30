"""Sealed scratch-disk templates: dockerd's data with one container image already in it.

A heavy job's VM pulls its container image onto a fresh scratch disk, about a
minute of moving and writing the same 7 GB each time. A worker may instead keep
that disk ready and stage a VM's scratch disk as a reflink copy of it.

The owner's configuration names each template: the image by digest, the exact
job disk size it is for and the jobs it serves. Nothing a job says selects one.
A template is only ever read: it is root's, has no write bit, and a VM gets a
copy-on-write copy, never the file or a link to it. ``firecracker_seed`` makes it.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import struct

from .vm_leases import validate_cache_affinity

TEMPLATE_DIRECTORY = ".scratch-templates"
MAX_TEMPLATES = 2
IMAGE = re.compile(r"[a-z0-9.-]+(?::[0-9]{1,5})?/[a-z0-9._/-]+@sha256:([0-9a-f]{64})")
NAME = re.compile(r"([0-9a-f]{64})-([1-9][0-9]*)-[0-9a-f]{16}\.ext4")


@dataclass(frozen=True)
class ScratchTemplate:
    """One configured template. ``disk_bytes`` is the job's whole disk grant, as in its profile."""

    image: str
    disk_bytes: int
    # Jobs it serves, as the controller names them (``cache_affinity``); an
    # entry ending in ``*`` is a prefix. The image takes room on the disk, so
    # a job that does not run it must not get it.
    affinities: tuple

    def __post_init__(self):
        if not isinstance(self.image, str) or not IMAGE.fullmatch(self.image):
            raise ValueError("a scratch template names its image as host/name@sha256:digest")
        if type(self.disk_bytes) is not int or not 1 << 30 <= self.disk_bytes <= 1 << 42:
            raise ValueError("a scratch template needs the exact disk_bytes of the jobs it is for")
        if not isinstance(self.affinities, (list, tuple)) or not self.affinities:
            raise ValueError("a scratch template lists the job affinities it serves")
        object.__setattr__(self, "affinities", tuple(self.affinities))
        for entry in self.affinities:
            if not isinstance(entry, str):
                raise ValueError("a scratch template's affinities are job affinities")
            validate_cache_affinity(entry.removesuffix("*"))

    def serves(self, affinity: str | None) -> bool:
        return affinity is not None and any(
            affinity.startswith(entry[:-1]) if entry.endswith("*") else affinity == entry
            for entry in self.affinities)

    def name(self, scratch_bytes: int, guest_sha256: str) -> str:
        """The file's name: container image, scratch size, and the VM image whose dockerd wrote it."""
        return f"{IMAGE.fullmatch(self.image)[1]}-{scratch_bytes}-{guest_sha256[:16]}.ext4"


def template_directory(jail_base: Path) -> Path:
    """The pool's template directory, proven private to the operator."""
    directory = jail_base / TEMPLATE_DIRECTORY
    metadata = directory.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o077):
        raise ValueError("the scratch template directory must be private to its operator")
    return directory


def check_clean_ext4(fd: int):
    """Refuse a disk whose ext4 superblock does not say it was unmounted cleanly."""
    block = os.pread(fd, 1024, 1024)
    if len(block) != 1024:
        raise ValueError("the scratch template holds no filesystem")
    magic, state = struct.unpack_from("<HH", block, 56)
    incompatible, = struct.unpack_from("<I", block, 96)
    # State 1 is clean with no errors; incompatible flag 4 is a journal to replay.
    if magic != 0xEF53 or state != 1 or incompatible & 4:
        raise ValueError("the scratch template's filesystem is not clean")


def open_template(path: Path, scratch_bytes: int) -> int:
    """A read-only descriptor of a sealed template, or an error.

    The checks are of the opened file, so a path swapped afterwards changes nothing.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        metadata = os.fstat(fd)
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o400 or metadata.st_nlink != 1):
            raise ValueError("a scratch template must be a sealed file of its operator, with one link")
        if metadata.st_size != scratch_bytes:
            raise ValueError("the scratch template has another size")
        check_clean_ext4(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def list_templates(jail_base: Path) -> list[dict]:
    """Every file in the template directory; an unexpected one is shown as not sealed."""
    try:
        directory = template_directory(jail_base)
    except FileNotFoundError:
        return []
    found = []
    for path in sorted(directory.iterdir()):
        row = {"name": path.name, "allocated_bytes": path.lstat().st_blocks * 512, "sealed": False}
        if match := NAME.fullmatch(path.name):
            row |= {"image": f"sha256:{match[1]}", "scratch_bytes": int(match[2])}
            try:
                os.close(open_template(path, int(match[2])))
                row["sealed"] = True
            except (OSError, ValueError):
                pass
        found.append(row)
    return found
