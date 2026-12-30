"""A Firecracker owner reached over an explicitly pinned SSH route."""

from concurrent.futures import Future
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
from threading import Thread
from time import monotonic, sleep, time

from .firecracker_guest import JobCredentials
from .firecracker_owner import OFFER_SECONDS

# How long the controller waits for an owner to stage a lease. Staging verifies
# the SHA-256 of the 4 GiB toolchain image; on a slow worker such as brix1 that
# alone takes ~25 s, and a whole prepare 31-35 s, so a 30 s wait failed every
# lease there. The owner checks the offer's freshness before it stages, so a
# longer wait never admits a stale offer.
PREPARE_TIMEOUT_SECONDS = 90
from .vm_canary import CancelledTask, HostTeardown
from .vm_leases import (
    CACHE_POOLS, CapacityUnavailable, HostCapacity, Reservation, Resources, validate_cache_affinity,
    validate_cache_pool,
)


class OwnerUnavailable(RuntimeError):
    """The worker did not answer. ``unreachable`` says its SSH connection failed or was refused (exit 255)."""

    def __init__(self, message: str = "", *, unreachable: bool = False):
        super().__init__(message)
        self.unreachable = unreachable


RUN_BUSY_RETRIES = 15
CANCELLATION_POLL_SECONDS = 30
CANCELLATION_PROOF_SECONDS = 5
CANCELLATION_RESULT_SECONDS = 0.5


class CancellationCheck:
    """Throttle optional Forgejo reads without ever joining a stalled reader."""

    def __init__(self, check):
        self.check = check
        self.next_check = monotonic() + CANCELLATION_POLL_SECONDS
        self.pending = None
        self.proof_deadline = None

    def _read(self, result, deadline):
        try:
            task_id = self.check(deadline)
        except Exception:  # Optional proof is unavailable, including invalid or deeply nested JSON.
            task_id = None
        result.set_result(task_id)

    def next_wait(self, now, deadline):
        if self.pending is not None and self.pending.done():
            task_id = self.pending.result()
            self.pending = None
            if task_id is not None and now < self.proof_deadline:
                raise CancelledTask(task_id)
        if self.pending is None and now >= self.next_check:
            self.proof_deadline = min(deadline, now + CANCELLATION_PROOF_SECONDS)
            self.next_check = now + CANCELLATION_POLL_SECONDS
            self.pending = Future()
            try:
                Thread(target=self._read, args=(self.pending, self.proof_deadline), daemon=True).start()
            except RuntimeError:
                self.pending = None  # Optional proof cannot interfere with SSH execution.
        if self.pending is None:
            return min(deadline, self.next_check) - now
        if now < self.proof_deadline:
            return min(deadline, self.proof_deadline, now + CANCELLATION_RESULT_SECONDS) - now
        # Until the read exits, do not start another. Its eventual proof is too old.
        return min(deadline - now, CANCELLATION_POLL_SECONDS)


@dataclass(frozen=True)
class OwnerRoute:
    endpoint: str
    known_hosts: Path
    identity_file: Path
    executable: str
    config: str

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+", self.endpoint):
            raise ValueError("worker endpoint must be an explicit SSH user and host")
        if not Path(self.executable).is_absolute() or not Path(self.config).is_absolute():
            raise ValueError("worker commands require absolute executable and configuration paths")
        for path in (self.known_hosts, self.identity_file):
            if not path.is_absolute() or not path.is_file():
                raise ValueError("worker SSH files must be provisioned at absolute paths")
            metadata = path.stat()
            if metadata.st_uid not in (0, os.geteuid()) or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise ValueError("worker SSH files must not allow shared writes")
        if not re.fullmatch(r"[A-Za-z0-9_./ -]+", str(self.known_hosts)):
            raise ValueError("unsupported character in worker known-hosts path")

    def command(self):
        return [
            "ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=4", "-o", "ControlMaster=no",
            "-o", "ClearAllForwardings=yes", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", f'UserKnownHostsFile="{self.known_hosts}"', "-i", str(self.identity_file), self.endpoint,
            shlex.join(["sudo", "-n", "--", self.executable, "firecracker", "--config", self.config, "owner"]),
        ]


class RemoteOwner:
    def __init__(self, host: str, authority: str, image_sha256: str, route: OwnerRoute, forge_origin: str,
                 run_timeout: int = 990):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", host):
            raise ValueError("invalid worker name")
        if any(not re.fullmatch(r"[0-9a-f]{64}", value) for value in (authority, image_sha256)):
            raise ValueError("worker authority and image must be pinned SHA-256 values")
        self.host = host
        self.authority = authority
        self.image_sha256 = image_sha256
        self.route = route
        self.forge_origin = forge_origin
        # A run RPC lasts as long as the job; it must outlive the owner's runtime.
        self.run_timeout = run_timeout
        self._offer = None
        self.empty_verified = False
        self.accounted = None  # the lease IDs the latest fresh offer already charged
        self.tier = 0  # placement tier; set from the controller's reviewed worker_order
        # The image the latest validated offer attested; None until one did.
        self.attested_image = None
        # The cache pool the latest offer reported; None for an older owner.
        self.cache_pool = None

    @property
    def fresh_offer(self):
        return self._offer is not None and monotonic() - self._offer[0] < OFFER_SECONDS

    def _request(self, action, *, timeout=8, check_cancelled=None, **fields):
        payload = json.dumps({"action": action, "authority": self.authority, **fields}) + "\n"
        try:
            if check_cancelled is None:
                response = subprocess.run(self.route.command(), input=payload, text=True, check=False,
                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
            else:
                response = self._wait_for_run(payload, timeout, check_cancelled)
        except (OSError, subprocess.TimeoutExpired):
            raise OwnerUnavailable(f"worker {self.host} did not acknowledge {action}") from None
        if response.returncode == 255:
            raise OwnerUnavailable(f"pinned SSH route for {self.host} is unavailable", unreachable=True)
        if response.returncode or len(response.stdout) > 8192:
            raise RuntimeError(f"worker {self.host} rejected {action}")
        try:
            result = json.loads(response.stdout)
        except ValueError:
            raise RuntimeError(f"worker {self.host} returned invalid evidence") from None
        if not isinstance(result, dict):
            raise RuntimeError(f"worker {self.host} returned inconsistent evidence")
        return result

    def _wait_for_run(self, payload, timeout, cancellation):
        command = self.route.command()
        deadline = monotonic() + timeout
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as process:
            try:
                while (now := monotonic()) < deadline:
                    wait = cancellation.next_wait(now, deadline)
                    try:
                        stdout, _ = process.communicate(input=payload, timeout=wait)
                    except subprocess.TimeoutExpired:
                        payload = None  # communicate already owns the original stdin buffer.
                    else:
                        return subprocess.CompletedProcess(command, process.returncode, stdout)
                raise subprocess.TimeoutExpired(command, timeout)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()

    def observe_capacity(self):
        started = monotonic()
        valid_until = int(time()) + OFFER_SECONDS
        self._offer = None
        self.empty_verified = False
        self.accounted = None
        self.attested_image = None
        self.cache_pool = None
        result = self._request("observe")
        if result == {"status": "busy"} or monotonic() - started >= OFFER_SECONDS:
            return HostCapacity(self.host, valid_until, Resources(0, 0, 0), self.authority, tier=self.tier)
        if (result.get("host") != self.host or result.get("authority") != self.authority
                or result.get("image") != self.image_sha256 or result.get("forge_origin") != self.forge_origin
                or not isinstance(result.get("boot"), str)
                or type(result.get("observed_ns")) is not int):
            raise RuntimeError("worker offer differs from its enrolled authority or image")
        resources = Resources(**result["available"])
        accounted = result.get("accounted")
        if accounted is not None:
            if (not isinstance(accounted, list) or len(accounted) > 32
                    or any(not isinstance(item, str) or not re.fullmatch(r"ci-vm-[0-9a-f]{32}", item)
                           for item in accounted)):
                raise RuntimeError("worker returned an invalid allocation inventory")
            accounted = frozenset(accounted)
        self._offer = (started, result["boot"], result["observed_ns"])
        self.empty_verified = result.get("empty") is True
        self.accounted = accounted
        self.attested_image = result["image"]
        # An older owner reports no pool. It attaches its disk to every lease,
        # so it can take only a lease that may mount the test pool (below).
        pool = result.get("cache_pool")
        self.cache_pool = pool if pool in CACHE_POOLS else None
        return HostCapacity(self.host, valid_until, resources, self.authority, accounted, self.tier)

    def _verify_lease(self, reservation):
        if reservation.authority != self.authority or reservation.host != self.host:
            raise RuntimeError("lease does not belong to this worker")

    def prepare(self, reservation: Reservation, image_sha256: str, resources: Resources, *,
                cache_affinity: str | None = None, cache_pool: str | None = None):
        self._verify_lease(reservation)
        if image_sha256 != self.image_sha256:
            raise ValueError("lease image differs from the worker enrollment")
        validate_cache_affinity(cache_affinity)
        validate_cache_pool(cache_pool)
        if self._offer is None or monotonic() - self._offer[0] >= OFFER_SECONDS:
            raise CapacityUnavailable("worker offer expired before admission")
        _, boot, observed = self._offer
        if cache_pool != "test" and self.cache_pool is None:
            # A lease of no pool (a publish lease) or of the docker pool must
            # never reach an owner that cannot keep its test-pool disk off it.
            raise CapacityUnavailable("worker does not report its cache pool, so it would attach "
                                      "a test-pool disk to this lease")
        # Without a hint the request is exactly the older one. An older owner
        # ignores the field, which only costs it the preference.
        hint = {"cache_affinity": cache_affinity} if cache_affinity is not None else {}
        # Without a pool the owner attaches no cache disk. An older owner
        # ignores the field and attaches its one pool's disk as before.
        if cache_pool is not None:
            hint["cache_pool"] = cache_pool
        result = self._request(
            "prepare", lease=asdict(reservation), image=image_sha256,
            boot=boot, observed_ns=observed, resources=asdict(resources),
            timeout=PREPARE_TIMEOUT_SECONDS, **hint,
        )
        if result in ({"status": "busy"}, {"status": "deferred"}):
            raise CapacityUnavailable("worker declined the lease before registration")
        if result != {"status": "prepared"}:
            raise RuntimeError("worker preparation outcome is unresolved")

    def run(self, reservation: Reservation, credentials: JobCredentials, *, check_cancelled=None):
        self._verify_lease(reservation)
        cancellation = CancellationCheck(check_cancelled) if check_cancelled is not None else None
        # The owner answers busy before it changes the lease's phase, so a
        # retry cannot start a second VM. The timeout covers the guest runtime,
        # unit start and stop margins, and the owner's own lock waits.
        for _ in range(RUN_BUSY_RETRIES):
            result = self._request("run", lease=asdict(reservation), credentials=credentials.wire(),
                                   timeout=self.run_timeout, check_cancelled=cancellation)
            if result != {"status": "busy"}:
                break
            sleep(2)
        else:
            raise RuntimeError(f"worker {self.host} stayed busy before launching the lease")
        if not all(type(result.get(key)) is int for key in (
                "boot_to_ready_ms", "total_vm_ms", "vmm_exit_code")):
            raise RuntimeError("worker did not return an authenticated execution receipt")
        return result

    def teardown(self, reservation: Reservation):
        self._verify_lease(reservation)
        result = self._request("retire", lease=asdict(reservation), timeout=35)
        if result == {"status": "busy"}:
            return HostTeardown(False, False, False)
        return HostTeardown(**result)
