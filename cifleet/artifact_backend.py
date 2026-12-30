"""Observe the fixed Forgejo artifact backend and refresh its sanitized evidence."""

from __future__ import annotations

import argparse
import configparser
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import time

from .artifact_evidence import receive_snapshot
from .artifact_storage import BUCKET, PREFIX, REGION

CONTAINER = "forgejo"
MOUNT_SOURCE = Path("/var/lib/forgejo/data")
CONTAINER_CONFIG = PurePosixPath("/data/gitea/conf/app.ini")
HOST_CONFIG = MOUNT_SOURCE / CONTAINER_CONFIG.relative_to("/data")
EVIDENCE = Path("/run/ci-fleet-artifacts/evidence.json")
CONFIG_LIMIT = 1_048_576
WEB_ARGV = (b"/usr/local/bin/gitea", b"web")
WEB_EXE = Path("/app/gitea/gitea")
# The container's start script writes app.ini and then execs the web server in the
# same process, so that write is always a little newer than the process start.
STARTUP_WRITE_NS = 5_000_000_000
ARTIFACT_SECTIONS = ("actions.artifacts", "storage.actions_artifacts")
STORAGE_OPTIONS = (
    "storage", "storage_type", "minio_bucket", "minio_location", "minio_endpoint",
    "minio_base_path", "minio_use_ssl", "minio_insecure_skip_verify",
)


class ObservationError(ValueError):
    """An observation that could not be trusted."""


def docker(*args):
    return subprocess.run(
        ("/usr/bin/docker", "--host", "unix:///run/docker.sock", *args),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=6,
    ).stdout


def verify_environment(assignments, *, running=False):
    custom = str(CONTAINER_CONFIG.parent.parent)
    paths = {
        "forgejo_custom": custom, "gitea_custom": custom,
        "forgejo_work_dir": custom, "gitea_work_dir": custom,
        "forgejo_app_ini": str(CONTAINER_CONFIG), "gitea_app_ini": str(CONTAINER_CONFIG),
    }
    verified = set()
    for assignment in assignments:
        name, _, value = assignment.partition("=")
        name = name.lower()
        if name in paths:
            if value.rstrip("/") != paths[name] or name in verified:
                raise ObservationError("Forgejo config environment differs")
            verified.add(name)
        prefix, separator, option = name.rpartition("__")
        if separator and prefix.startswith(("forgejo__", "gitea__")):
            section = prefix.split("__", 1)[1]
            if option in STORAGE_OPTIONS and (section == "storage" or "artifact" in section):
                raise ObservationError("Forgejo has an artifact storage environment override")
    if running and not {"gitea_custom", "gitea_work_dir"} <= verified:
        raise ObservationError("Forgejo web config defaults could not be verified")


def container_generation(run):
    record, = json.loads(run("inspect", "--type", "container", CONTAINER))
    status = record["State"]
    if (status["Running"] is not True or status.get("Paused") or status.get("Restarting")
            or status.get("Health", {}).get("Status") not in (None, "healthy")):
        raise ObservationError("Forgejo container is not ready")
    mounts = [mount for mount in record["Mounts"] if PurePosixPath(mount["Destination"]) == CONTAINER_CONFIG
              or PurePosixPath(mount["Destination"]) in CONTAINER_CONFIG.parents]
    if (len(mounts) != 1 or mounts[0].get("Type") != "bind" or mounts[0]["Destination"] != "/data"
            or mounts[0]["Source"] != str(MOUNT_SOURCE)):
        raise ObservationError("Forgejo config does not use the expected host bind")
    verify_environment(record["Config"].get("Env") or ())
    return record["Id"], status["StartedAt"]


def process_start_ticks(proc_dir):
    # Linux /proc/PID/stat field 22 follows the parenthesized comm, which may itself contain spaces.
    return int((proc_dir / "stat").read_text().rsplit(") ", 1)[1].split()[19])


def process_started_ns(ticks):
    boot_wall_time = time.time_ns() - time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    return boot_wall_time + ticks * 1_000_000_000 // os.sysconf("SC_CLK_TCK")


def web_process(run, proc_root):
    candidates = []
    for row in run("top", CONTAINER, "-eo", "pid,comm").splitlines()[1:]:
        pid, command = row.split()
        if command in (b"gitea", b"forgejo"):
            candidates.append(proc_root / str(int(pid)))
    web = []
    for process in candidates:
        try:
            ticks = process_start_ticks(process)
            argv = tuple((process / "cmdline").read_bytes().rstrip(b"\0").split(b"\0"))
        except FileNotFoundError:
            continue
        if b"web" not in argv[1:]:
            continue
        if argv != WEB_ARGV or (process / "exe").readlink() != WEB_EXE:
            raise ObservationError("Forgejo web startup shape is unsupported")
        environment = (process / "environ").read_bytes().decode("utf-8", "surrogateescape").split("\0")
        verify_environment(environment, running=True)
        if process_start_ticks(process) != ticks:
            raise ObservationError("Forgejo web process changed during observation")
        web.append((process, ticks))
    if len(web) != 1:
        raise ObservationError("exactly one verified Forgejo web process is required")
    return web[0]


def resolve_backend(raw):
    parser = configparser.ConfigParser(interpolation=None, default_section="__implicit_defaults__")
    # Forgejo permits global keys before the first named section.
    parser.read_string("[__preamble__]\n" + raw.decode("utf-8-sig"))
    sections = {}
    for name in parser.sections():
        lowered = name.lower()
        if lowered in sections:
            raise ObservationError("Forgejo config has ambiguous section names")
        sections[lowered] = {key: parser[name][key] for key in STORAGE_OPTIONS if key in parser[name]}
    if (parser.defaults() or any(sections.get(name) for name in ("default", "__preamble__", "storage.artifacts"))):
        raise ObservationError("Forgejo artifact storage is configured in an unrecognized section")
    specific = {}
    for name in ARTIFACT_SECTIONS:
        for key, value in sections.get(name, {}).items():
            if key in specific and specific[key] != value:
                raise ObservationError("Forgejo artifact storage sections disagree")
            specific[key] = value
    settings = sections.get("storage", {}) | specific
    if settings.get("storage"):
        raise ObservationError("Forgejo artifact storage reference is unsupported")
    backend = settings.get("storage_type", "local")
    if backend == "local":
        return "local"
    if (backend == "minio" and settings.get("minio_bucket") == BUCKET
            and settings.get("minio_location") == REGION
            and settings.get("minio_endpoint") == f"s3.{REGION}.amazonaws.com"
            and specific.get("minio_base_path", PREFIX) == PREFIX
            and settings.get("minio_use_ssl", "").lower() == "true"
            and settings.get("minio_insecure_skip_verify", "false").lower() == "false"):
        return "s3"
    raise ObservationError("Forgejo artifact storage does not match a known backend")


def config_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def observe_backend(run=docker, config_file=HOST_CONFIG, proc_root=Path("/proc")):
    generation = container_generation(run)
    web, ticks = web_process(run, proc_root)
    web_config = web / "root" / CONTAINER_CONFIG.relative_to("/")
    if config_file.resolve(strict=True) != config_file:
        raise ObservationError("Forgejo config path contains a symlink")
    info = config_file.lstat()
    started = process_started_ns(ticks)
    if (not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= CONFIG_LIMIT
            or max(info.st_mtime_ns, info.st_ctime_ns) >= started + STARTUP_WRITE_NS):
        raise ObservationError("Forgejo config is invalid or changed after web start")
    identity = config_identity(info)
    if config_identity(web_config.stat()) != identity:
        raise ObservationError("Forgejo web config inode differs from the host bind")
    fd = os.open(config_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if config_identity(os.fstat(source.fileno())) != identity:
            raise ObservationError("Forgejo config was replaced during observation")
        content = source.read(CONFIG_LIMIT + 1)
    if len(content) != info.st_size:
        raise ObservationError("Forgejo config changed during observation")
    backend = resolve_backend(content)
    if (container_generation(run) != generation or web_process(run, proc_root) != (web, ticks)
            or config_identity(config_file.lstat()) != identity or config_identity(web_config.stat()) != identity):
        raise ObservationError("Forgejo changed during observation")
    return backend


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="observe and print only the backend")
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        parser.exit(1, "Forgejo artifact backend observation requires root.\n")
    try:
        backend = observe_backend()
        if args.check:
            print(backend)
            return
        now = time.time()
        receive_snapshot(EVIDENCE, {"schema_version": 1, "active_backend": backend, "observed_at": now}, now)
    except ObservationError as error:
        parser.exit(1, f"Artifact backend evidence was not refreshed. {error}.\n")
    except (OSError, ValueError, TypeError, KeyError, IndexError, RecursionError,
            configparser.Error, subprocess.SubprocessError):
        parser.exit(1, "Artifact backend evidence was not refreshed. Forgejo read or evidence publication failed.\n")


if __name__ == "__main__":
    main()
