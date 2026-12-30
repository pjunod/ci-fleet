"""The host-mode drain-marker directory: an interface between the agent and the native service owner.

Draining a host-mode runner makes the agent write ``<directory>/<runner>``. The native service owner
(``tools/ci-fleet-native-owner``) refuses admission while the marker exists. It also refuses when the
directory is missing, runs through a symlink, or is not root-owned with no group or other write (its
``secure_dir``). Enrolled registry records hash this path, so it stays where it is (docs/INSTALL.md "State
directories"). Python 3.9, standard library only: the installer runs it on every agent host.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys


def directory(platform: str = sys.platform) -> Path:
    """The path the native owner checks (its ``paused_dir()``)."""
    return Path('/private/var/lib/ci-fleet/paused' if platform == 'darwin' else '/var/lib/ci-fleet/paused')


def problem(path: Path, owner: int = 0, below: Path | None = None) -> str | None:
    """Why the native owner would refuse ``path`` and its parents, or None. Checked from the top down, so the
    highest cause is the one named. ``below`` limits the check to the parts under it (tests)."""
    parts = [p for p in (path, *path.parents) if below is None or below in p.parents]
    for part in reversed(parts):
        try:
            info = part.lstat()
        except FileNotFoundError:
            return f'{part} does not exist'
        if stat.S_ISLNK(info.st_mode):
            return f'{part} is a symlink'
        if not stat.S_ISDIR(info.st_mode):
            return f'{part} is not a directory'
        if info.st_uid != owner:
            return f'{part} is owned by uid {info.st_uid}, not {owner}'
        if info.st_mode & 0o022:
            return f'{part} is writable by group or others'
    return None


def ensure(path: Path, owner: int = 0, collector_unit: Path = Path('/etc/systemd/system/ci-fleetd.service'),
           below: Path | None = None) -> None:
    """Create the missing directories, owned by ``owner`` with mode 0755, but only below an existing directory
    the native owner would accept: then no other user can swap a symlink in while they are made. Nothing is
    made below a symlink (on a collector host /var/lib/ci-fleet links into the collector's private directory),
    and /var/lib/ci-fleet itself is not made where the collector is installed: systemd would move it into the
    collector's private directory and hand everything in it to the collector's dynamic user.
    ``below`` is as for problem() (tests)."""
    existing = next(p for p in (path, *path.parents) if os.path.lexists(p))
    if existing == path or problem(existing, owner, below) is not None:
        return
    missing = [p for p in (path, *path.parents) if existing in p.parents]
    if path.parent in missing and collector_unit.exists():
        return
    for part in reversed(missing):
        part.mkdir(mode=0o755)
        os.chmod(part, 0o755)  # mkdir's mode is filtered by the umask
        if os.geteuid() == 0:
            os.chown(part, owner, owner)


def configured(config: Path) -> Path:
    """The marker directory the agent writes (agent.py: paused_dir, default /var/lib/ci-fleet/paused)."""
    try:
        value = json.loads(config.read_text()).get('paused_dir')
    except (OSError, ValueError, AttributeError):
        value = None
    return Path(value if isinstance(value, str) else '/var/lib/ci-fleet/paused')


def warnings(path: Path, config: Path | None = None) -> list[str]:
    found = []
    try:
        ensure(path)
    except OSError as error:
        found.append(f'could not create {path}: {error}')
    trouble = problem(path)
    if trouble:
        found.append(f'{trouble}; the native service owner refuses admission on this host while that lasts')
    if config is not None and os.path.realpath(configured(config)) != os.path.realpath(path):
        found.append(f'{config} sets paused_dir {configured(config)}, but the native service owner reads only '
                     f'{path}, so a drain there would not stop admission')
    return found


def main(argv: list[str]) -> int:
    config = Path(argv[1]) if len(argv) > 1 else None
    for warning in warnings(directory(), config):
        print(f'install: warning: drain markers: {warning} (docs/INSTALL.md "State directories").', file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
