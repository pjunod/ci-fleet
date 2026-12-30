"""Keep a guarded-owner host's pinned agent tree and collector URL across upgrades.

A guarded-owner host (docs/OPERATIONS.md, "Durable host reports and execution") runs its
agent from an immutable copy of the code, not from the installer's mutable
/opt/ci-fleet: a systemd drop-in overrides ExecStart with that copy's path, and
its agent config reports to the collector through a private tunnel
(`ci-fleet-owner-tunnel.service`, a loopback URL). `deploy/install agent` calls
this module so an upgrade keeps both:

  * `check` (before anything changes) refuses a --collector that differs from
    the guarded owner's configured one, a replacement config that drops
    `guarded_owner`, a drop-in pin it cannot re-pin, and a guarded owner whose
    owner token, journal, tunnel unit or qualification receipt is missing (the
    agent refuses to start without them, so restarting it would only take the
    host's reports down; see `missing_owner_inputs`).
  * `pin` (after the code is in /opt/ci-fleet) publishes that code as a new
    content-addressed tree `<parent>/ci-fleet-owner-<hash>` and points the
    drop-in's ExecStart at it, keeping the drop-in's previous text beside it.
  * `verify` (after the restart) checks the running agent runs the pinned tree;
    on success the kept text is removed.
  * `rollback` puts the kept text back (the restart or verify failed).
  * `describe` prints the host's guarded-owner state for `fleet-install --check`.

Only a guarded owner's drop-in is re-pinned: a drop-in that overrides ExecStart
on any other host is left as it is. Python 3.9 compatible.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import tempfile
from typing import List, Optional, Tuple

DROPIN_DIR = "/etc/systemd/system/ci-fleet-agent.service.d"
CONFIG = "/etc/ci-fleet/agent.json"
PREFIX = "ci-fleet-owner-"
HASH_LENGTH = 12  # as the trees pinned by hand were named (ci-fleet-owner-61a9f7eea67e)
KEPT = ".before-install"  # not *.conf, so systemd does not read it
TUNNEL_UNIT = "ci-fleet-owner-tunnel.service"
# Where systemd looks for unit files, system manager, most specific first.
UNIT_DIRS = ("/etc/systemd/system", "/run/systemd/system", "/usr/local/lib/systemd/system",
             "/usr/lib/systemd/system", "/lib/systemd/system")


class PinError(Exception):
    """The host's pin cannot be kept safely; nothing was changed."""


def _exec_starts(path: Path) -> List[str]:
    values = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line.startswith("ExecStart="):
            values.append(line[len("ExecStart="):].strip())
    return values


def _agent_word(path: Path, command: str) -> str:
    """The one absolute `.../ci-fleet-agent` word of an ExecStart command we can rewrite."""
    if command.endswith("\\"):
        raise PinError(f"{path}: ExecStart continues on the next line; put it on one line to re-pin it")
    if command[:1] in "@-:+!" or "$" in command or "%" in command:
        raise PinError(f"{path}: ExecStart uses a prefix, variable or specifier; re-pin it by hand")
    try:
        words = shlex.split(command)
    except ValueError as error:
        raise PinError(f"{path}: cannot read ExecStart ({error})")
    agents = [word for word in words if word.endswith("/ci-fleet-agent")]
    if len(agents) != 1 or not os.path.isabs(agents[0]) or command.count(agents[0]) != 1:
        raise PinError(f"{path}: ExecStart does not run one absolute .../ci-fleet-agent")
    return agents[0]


def find_pin(dropin_dir: str) -> Optional[Tuple[Path, str]]:
    """The drop-in that overrides the agent's ExecStart and the tree it runs, or None.

    Raises PinError when more than one drop-in overrides ExecStart, when the
    override is not a single `... <tree>/ci-fleet-agent ...` command, or when
    another line of the drop-in also names that tree.
    """
    directory = Path(dropin_dir)
    if not directory.is_dir():
        return None
    pins = []
    for path in sorted(directory.glob("*.conf")):
        commands = [value for value in _exec_starts(path) if value]
        if commands:
            pins.append((path, commands))
    if not pins:
        return None
    if len(pins) > 1:
        raise PinError("more than one drop-in overrides the agent's ExecStart: "
                       + ", ".join(str(path) for path, _ in pins))
    path, commands = pins[0]
    if len(commands) != 1:
        raise PinError(f"{path} sets ExecStart more than once")
    tree = os.path.dirname(_agent_word(path, commands[0]))
    others = [line for line in path.read_text().splitlines()
              if tree in line and not line.strip().startswith("ExecStart=")]
    if others:
        raise PinError(f"{path}: other lines also name {tree}; re-pin it by hand")
    return path, tree


def tree_hash(root: str) -> str:
    """Content hash of a code tree: every file's path, executable bit and bytes."""
    digest = hashlib.sha256()
    base = Path(root)
    for path in sorted(p for p in base.rglob("*") if "__pycache__" not in p.parts):
        if path.is_symlink():
            raise PinError(f"{path} is a symlink; a pinned tree holds only files")
        if path.is_dir():
            continue
        relative = path.relative_to(base).as_posix()
        digest.update(relative.encode() + b"\0")
        digest.update(b"x" if os.access(path, os.X_OK) else b"-")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:HASH_LENGTH]


def publish_tree(source: str, parent: str) -> str:
    """Copy `source` to `<parent>/ci-fleet-owner-<hash>` once and freeze it.

    An existing tree of that name is reused only when its content still hashes
    to its name; otherwise publishing refuses rather than touch a pinned tree.
    """
    name = PREFIX + tree_hash(source)
    target = Path(parent) / name
    if target.exists():
        if tree_hash(str(target)) != name[len(PREFIX):]:
            raise PinError(f"{target} exists but its content no longer matches its name")
        return str(target)
    staging = Path(tempfile.mkdtemp(prefix=name + ".new.", dir=parent))
    try:
        shutil.copytree(source, staging / "tree", ignore=shutil.ignore_patterns("__pycache__"))
        tree = staging / "tree"
        for path in sorted(tree.rglob("*"), reverse=True):  # files before their directories
            executable = path.is_dir() or os.access(path, os.X_OK)
            os.chmod(path, 0o555 if executable else 0o444)
        if tree_hash(str(tree)) != name[len(PREFIX):]:
            raise PinError(f"{source} changed while it was copied")
        os.rename(tree, target)
        os.chmod(target, 0o555)  # after the move: some systems refuse to move a read-only directory
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return str(target)


def repin_dropin(path: Path, tree: str) -> str:
    """Point the drop-in's ExecStart at `tree`'s agent; return the previous tree.

    Only the agent's path changes (the line is edited as text, so its systemd
    syntax is kept), and the interpreter gains -B: a pinned tree must not grow
    __pycache__. The previous text is kept as `<drop-in>.before-install`.
    """
    text = path.read_text()
    out = []
    previous = None
    for raw in text.splitlines(keepends=True):
        stripped = raw.strip()
        command = stripped[len("ExecStart="):].strip() if stripped.startswith("ExecStart=") else ""
        if command:
            old = _agent_word(path, command)
            previous = os.path.dirname(old)
            new = os.path.join(tree, "ci-fleet-agent")
            words = shlex.split(command)
            index = words.index(old)
            python = [i for i, word in enumerate(words[:index]) if os.path.basename(word).startswith("python")]
            if not python:
                raise PinError(f"{path}: ExecStart runs no python interpreter that -B can keep from writing "
                               "__pycache__ into the pinned tree")
            if "-B" not in words[python[0] + 1:index]:
                command = command.replace(old, "-B " + new)
            else:
                command = command.replace(old, new)
            raw = "ExecStart=" + command + "\n"
        out.append(raw)
    if previous is None:
        raise PinError(f"{path} has no ExecStart to re-pin")
    kept = path.with_name(path.name + KEPT)
    kept.write_text(text)
    os.chmod(kept, 0o644)
    new_path = path.with_name(path.name + ".new")
    new_path.write_text("".join(out))
    os.chmod(new_path, 0o644)
    os.replace(new_path, path)
    return previous


def rollback(dropin_dir: str) -> Optional[str]:
    """Put back the drop-in text `repin_dropin` kept; the restored drop-in, or None."""
    for kept in sorted(Path(dropin_dir).glob("*.conf" + KEPT)):
        target = kept.with_name(kept.name[:-len(KEPT)])
        os.replace(kept, target)
        return str(target)
    return None


def _load(path: str) -> dict:
    try:
        with open(path) as handle:
            value = json.load(handle)
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise PinError(f"{path} is not a JSON object")
    return value


def _loopback_http(url) -> bool:
    """Whether `url` is plain HTTP to a literal loopback address: the owner tunnel's local end."""
    import ipaddress
    import urllib.parse
    try:
        parsed = urllib.parse.urlsplit(url)
        return parsed.scheme == "http" and ipaddress.ip_address(parsed.hostname or "").is_loopback
    except (TypeError, ValueError):
        return False


def missing_owner_inputs(config: dict, unit_dirs=None) -> List[str]:
    """What a guarded owner's agent needs at start and this host lacks, one line each.

    The agent opens its owner token, journal and qualification receipts when it
    starts and refuses to run without them (cifleet/agent_actions.py,
    `reviewed_owner_config`); it fails closed by design. A loopback `collector`
    is the local end of `ci-fleet-owner-tunnel.service`, so that unit must be
    installed too. Only presence is checked here: the agent still validates the
    content. A path that uses a variable (resolved only inside the service) is
    not checked.
    """
    value = config.get("guarded_owner")
    if not isinstance(value, dict):
        return []
    missing = []

    def need(path, what):
        if not isinstance(path, str) or not path:
            missing.append(f"guarded_owner names no {what}")
        elif "$" in path:
            return
        elif not os.path.isfile(path) or os.path.getsize(path) == 0:
            missing.append(f"{what} {path} is missing or empty")

    need(value.get("token_file"), "owner token (guarded_owner.token_file)")
    need(value.get("journal"), "owner journal (guarded_owner.journal; made by ci-fleet-agent --enroll-owner)")
    entries = config.get("recovery_resources")
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict):
            need(entry.get("qualification_file"),
                 f"qualification receipt of resource {entry.get('resource_id', '?')} (qualification_file)")
    if _loopback_http(config.get("collector")):
        dirs = UNIT_DIRS if unit_dirs is None else unit_dirs
        if not any(os.path.isfile(os.path.join(directory, TUNNEL_UNIT)) for directory in dirs):
            missing.append(f"collector {config.get('collector')} is the owner tunnel's local end, but "
                           f"{TUNNEL_UNIT} is not installed (looked in {', '.join(dirs)})")
    return missing


def check(config: str, collector: str, dropin_dir: str, current: str = CONFIG, unit_dirs=None) -> List[str]:
    """Problems that must stop the install before it changes anything.

    `config` is the agent config the install will use (a new one, or the
    host's); `current` is the host's config as it is now.
    """
    problems = []
    incoming, now = _load(config), _load(current)
    if now.get("guarded_owner") and not incoming.get("guarded_owner"):
        problems.append(f"this host is a guarded owner, but {config} has no guarded_owner: "
                        "installing it would drop the owner's enrollment")
    if incoming.get("guarded_owner") and collector and collector != incoming.get("collector"):
        problems.append(
            f"this host is a guarded owner and reports to {incoming.get('collector')!r} "
            f"(its owner tunnel); --collector {collector!r} would replace that. Leave --collector out "
            f"to keep it, or give a reviewed agent config that names the new collector")
    if incoming.get("guarded_owner"):
        try:
            find_pin(dropin_dir)
        except PinError as error:
            problems.append(str(error))
        missing = missing_owner_inputs(incoming, unit_dirs)
        if missing:
            problems.append(
                f"{config} names a guarded owner whose agent would refuse to start, so restarting it would "
                "stop this host's reports:\n  - " + "\n  - ".join(missing) + "\n"
                "  Restore what is missing, or decommission the owner first (docs/OPERATIONS.md, "
                "\"Decommission a guarded owner\")")
    return problems


def running_tree(pid: int) -> Optional[str]:
    try:
        words = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return None
    for word in words:
        text = word.decode(errors="replace")
        if text.endswith("/ci-fleet-agent"):
            return os.path.dirname(text)
    return None


def describe(config_path: str, dropin_dir: str) -> str:
    try:
        config = _load(config_path)
    except OSError:
        return f"owner   unknown: cannot read {config_path} (needs sudo)"
    if not config:
        return "owner   no agent config yet"
    owner = "guarded owner" if config.get("guarded_owner") else "not a guarded owner"
    try:
        found = find_pin(dropin_dir)
    except PinError as error:
        return f"owner   {owner}; collector {config.get('collector')}; PIN PROBLEM: {error}"
    pinned = f"pinned to {found[1]} by {found[0]}" if found else "runs the installed tree"
    missing = missing_owner_inputs(config)
    lacks = ("; MISSING: " + "; ".join(missing)) if missing else ""
    return f"owner   {owner}; collector {config.get('collector')}; {pinned}{lacks}"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("check", "pin", "verify", "rollback", "describe"))
    parser.add_argument("--dropin-dir", default=DROPIN_DIR)
    parser.add_argument("--config", default=CONFIG, help="agent config the install uses (check, pin, describe)")
    parser.add_argument("--current", default=CONFIG, help="the host's agent config as it is now (check)")
    parser.add_argument("--collector", default="", help="the --collector the install was given (check)")
    parser.add_argument("--source", help="installed code to pin (pin)")
    parser.add_argument("--parent", help="directory for pinned trees (pin; default: the source's parent)")
    parser.add_argument("--pid", default="", help="the restarted agent's MainPID (verify)")
    args = parser.parse_args(argv)
    try:
        if args.action == "check":
            problems = check(args.config, args.collector, args.dropin_dir, args.current)
            for problem in problems:
                print(f"install: {problem}", file=sys.stderr)
            return 2 if problems else 0
        if args.action == "describe":
            print(describe(args.config, args.dropin_dir))
            return 0
        if args.action == "rollback":
            restored = rollback(args.dropin_dir)
            if restored:
                print(f"install: put {restored} back as it was before this install", file=sys.stderr)
            return 0 if restored else 1  # 1: nothing was re-pinned, so nothing to restart
        if args.action == "pin" and not _load(args.config).get("guarded_owner"):
            return 0  # not a guarded owner: any drop-in here is someone else's
        found = find_pin(args.dropin_dir)
        if found is None:
            return 0
        dropin, tree = found
        if args.action == "pin":
            source = os.path.realpath(args.source)
            if os.path.realpath(tree) == source:
                return 0  # the drop-in runs the installed tree itself: nothing is pinned
            new = publish_tree(source, args.parent or os.path.dirname(source))
            previous = repin_dropin(dropin, new)
            print(f"install: pinned the agent to {new} in {dropin}"
                  + ("" if previous == new else f" (was {previous}; kept for rollback)"))
            return 0
        kept = dropin.with_name(dropin.name + KEPT)
        if not kept.exists():
            return 0  # this install did not re-pin
        running = running_tree(int(args.pid)) if args.pid.isdigit() and int(args.pid) > 0 else None
        if running != tree:
            print(f"install: the agent runs {running or 'nothing'}, not its pinned tree {tree}", file=sys.stderr)
            return 1
        kept.unlink()
        return 0
    except (OSError, ValueError, PinError) as error:
        print(f"install: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
