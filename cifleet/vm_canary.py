"""Coordinate one exact Forgejo attempt and its Firecracker lease.

Several attempts may hold leases at once. Each executor owns its attempt's
execution lock from before reservation until verified cleanup.
"""

from contextlib import ExitStack
from copy import copy
from dataclasses import dataclass, replace
import sqlite3
import sys
from time import monotonic, time
from typing import Protocol

from .firecracker_guest import JobCredentials
from .forgejo import Forgejo, ForgejoError, REQUEST_DEADLINE
from .vm_jobs import (
    ApprovedJob, QueuedAttempt, confirm_registration, read_waiting_attempt, reclaim_registration,
    UnacknowledgedRegistration, register_ephemeral,
    resolve_registration,
)
from .vm_leases import (
    CapacityUnavailable, HostCapacity, LeaseStore, Reservation, Resources, validate_cache_affinity,
    validate_cache_pool,
)

# Re-observe the candidates when re-reading the attempt took longer than this;
# a worker's offer lasts OFFER_SECONDS (15 s).
REFRESH_AFTER_SECONDS = 5


@dataclass(frozen=True)
class HostTeardown:
    vm_absent: bool
    disk_absent: bool
    relay_absent: bool

    @property
    def complete(self) -> bool:
        return self.vm_absent is True and self.disk_absent is True and self.relay_absent is True


class VMHost(Protocol):
    """Transport to an approved host via its authenticated owner identity."""

    def prepare(self, reservation: Reservation, image_sha256: str, resources: Resources, *,
                cache_affinity: str | None = None, cache_pool: str | None = None) -> None:
        """Recheck local admission and hold capacity before staging.

        ``cache_affinity`` is passed only when set, which placement nearly
        always does; a host may prefer the cache disk that last served it.
        ``cache_pool`` is passed only when the policy names one; the host
        attaches a cache disk only from that pool, and none without it.
        """

    def run(self, reservation: Reservation, credentials: JobCredentials, *, check_cancelled=None) -> dict:
        """Run exactly once with bounded VM lifetime and return timing evidence."""

    def teardown(self, reservation: Reservation) -> HostTeardown:
        """Stop and verify the owned VM, disk and listeners are gone."""


class CancelledTask(RuntimeError):
    """Stop waiting for the owner after exact terminal cancellation proof."""

    def __init__(self, task_id: int):
        super().__init__("Forgejo cancelled the exact running task")
        self.task_id = task_id


class OwnerRouteChanged(RuntimeError):
    """The configuration no longer names the owner that holds a lease."""


def _owning_host(lease: Reservation, hosts: dict[str, VMHost]) -> VMHost:
    host = hosts.get(lease.host)
    if host is None or lease.authority != getattr(host, "authority", None):
        raise OwnerRouteChanged("the lease's owning host authority is unavailable or changed")
    return host


def _reclaim(store: LeaseStore, forge: Forgejo, host: VMHost, lease: Reservation, *,
             repo: str, repo_id: int, registration_attempted: bool, runner_id: int | None,
             runner_uuid: str | None):
    store.reclaim(lease.resource_id)
    teardown = host.teardown(lease)
    if not teardown.complete:
        raise RuntimeError("the owning host has not verified complete VM teardown")
    if registration_attempted:
        if runner_id is None:
            try:
                runner_id, runner_uuid = resolve_registration(forge, repo, repo_id, lease.resource_id)
            except UnacknowledgedRegistration:
                # The POST's reply was lost and Forgejo shows no such runner. Once
                # that request is settled it never will: an ephemeral runner that
                # ran its job is deleted by Forgejo, and one never created stays
                # absent. Without this the lease stays charged for good.
                if not store.registration_settled(lease.resource_id):
                    raise
            else:
                store.record_runner(lease.resource_id, runner_id, runner_uuid)
        if runner_id is not None:
            reclaim_registration(forge, repo, repo_id, lease.resource_id,
                                 expected_id=runner_id, expected_uuid=runner_uuid)
    store.release(lease.resource_id, host=lease.host, vm_absent=teardown.vm_absent,
                  disk_absent=teardown.disk_absent, relay_absent=teardown.relay_absent,
                  registration_absent=True)


def _defer_if_untaken(forge: Forgejo, store: LeaseStore, resource_id: str) -> bool:
    """After a lease is released, let its attempt be placed again if its VM never took it.

    A released lease marks its attempt as served. When the VM ended without
    the job ever being assigned to it (the runner exited, crashed or timed out
    before fetching), Forgejo still holds the exact attempt waiting with no
    task, and nothing would place it again. The runner registration is gone by
    now, so no later fetch by that VM can take the job. Any doubt (a changed
    handle, an unreadable forge) leaves the attempt served, as before.
    """
    try:
        request = store.released_request(resource_id)
        if request is None:
            return False
        current = read_waiting_attempt(forge, ApprovedJob(**request["job"]))
        if current.repo_id != request["repo_id"] or current.handle_sha256 != request["handle_sha256"]:
            return False
        if store.record_untaken_attempt(resource_id):
            return True
        # Every replacement is spent and the job still waits: say so, since the
        # scheduler will not place it again (a rerun creates a new attempt),
        # unless its run had been waiting in a concurrency group (run_groups).
        print(f"ci-fleet: {request['job']['repo']} job {request['job']['job_id']} attempt "
              f"{request['job']['attempt']} still waits after its VMs never took it; untaken "
              "replacements are spent, so it is not placed again", file=sys.stderr)
        return False
    except Exception:  # noqa: BLE001 - no proof the attempt is untaken; it stays served
        return False


def reconcile_canary(forge: Forgejo, store: LeaseStore, hosts: dict[str, VMHost], *, wait=True,
                     failures: list | None = None) -> int:
    """Reclaim leases whose executor has gone away; return how many were released.

    A lease whose attempt lock is held is still executing. With ``wait`` the
    reconciler waits for that executor to finish its own cleanup. Without it,
    such leases are skipped and ``BlockingIOError`` is raised when nothing
    could be reclaimed.

    Every lease is attempted even when another one fails. With ``failures``
    the errors are appended there and the stuck leases keep holding capacity;
    otherwise the first error is raised after the others were tried.

    A host whose connection failed is tried once per pass: each try
    costs a connection timeout, so a dead host's many leases would otherwise
    slow every scheduler tick. Its other leases get the same error.
    """
    reclaimed = busy = 0
    unreachable = {}
    errors = []
    for lease, *_ in store.active_leases():
        identity = store.attempt_identity(lease.resource_id)
        try:
            with store.attempt_execution(*identity, wait=wait):
                current = store.lease(lease.resource_id)
                if current is None:
                    continue
                lease, repo, repo_id, attempted, runner_id, runner_uuid = current
                if lease.host in unreachable:
                    errors.append((lease, unreachable[lease.host]))
                    continue
                _reclaim(store, forge, _owning_host(lease, hosts), lease, repo=repo, repo_id=repo_id,
                         registration_attempted=attempted, runner_id=runner_id, runner_uuid=runner_uuid)
                reclaimed += 1
                # Its executor went away: the job may never have been taken.
                _defer_if_untaken(forge, store, lease.resource_id)
        except BlockingIOError:
            busy += 1
        except OwnerRouteChanged:
            # A missing or replaced owner is a configuration error. Never skip
            # it quietly, and never reclaim through a different owner.
            raise
        except Exception as error:  # Leave this lease charged; try the others.
            errors.append((lease, error))
            if getattr(error, "unreachable", False) is True:
                unreachable[lease.host] = error
    if failures is not None:
        failures.extend(errors)
    elif errors:
        raise errors[0][1]
    if busy and not reclaimed and not errors:
        raise BlockingIOError("every active lease is still owned by its executor")
    return reclaimed


def run_canary(forge: Forgejo, store: LeaseStore, job: ApprovedJob,
               image_sha256: str, resources: Resources,
               candidates: list[HostCapacity], hosts: dict[str, VMHost], *,
               require_success: bool = True, expected_attempt: QueuedAttempt | None = None,
               defer_admission: bool = False, wait: bool = True, on_reserved=None, managed=False,
               max_active: int = 1, trust: dict | None = None) -> dict:
    """Use an explicit reviewed attempt and keep its lease on uncertain cleanup."""
    return start_canary(forge, store, job, image_sha256, resources, candidates, hosts,
                        require_success=require_success, expected_attempt=expected_attempt,
                        defer_admission=defer_admission, wait=wait, on_reserved=on_reserved,
                        managed=managed, max_active=max_active, trust=trust)()


def start_canary(forge: Forgejo, store: LeaseStore, job: ApprovedJob,
                 image_sha256: str, resources: Resources,
                 candidates: list[HostCapacity], hosts: dict[str, VMHost], *,
                 require_success: bool = True, expected_attempt: QueuedAttempt | None = None,
                 defer_admission: bool = False, wait: bool = True, on_reserved=None, managed=False,
                 max_active: int = 1, trust: dict | None = None, group_limit=None, keep_free: int = 0,
                 host_mode: bool = False, watch_cancellation: bool = False, require_turn: bool = False,
                 uncapped_container: bool = False, container_overhead_mib: int | None = None,
                 cache_affinity: str | None = None,
                 cache_pool: str | None = None, refresh=None):
    """Reserve now and return a callable that executes and reclaims the lease.

    The attempt's execution lock is taken before the reservation and released
    by the returned callable, which may run on another thread.

    ``cache_affinity`` is an advisory hint for the owner's cache disk choice.
    It is not part of the reviewed reservation, so a retried attempt may carry
    another one.

    ``cache_pool`` is the pool whose cache disks the lease may mount, from the
    reviewed policy; the owner attaches none without it.

    ``container_overhead_mib`` is the guest memory kept beside the job's container,
    when ``resources`` was made with another margin than the default.

    ``refresh`` re-observes the candidates. It is called when re-reading the
    attempt took longer than ``REFRESH_AFTER_SECONDS``: a worker's offer lasts
    only ``OFFER_SECONDS``, and a stalled Forgejo has taken up to a minute to
    answer, so the candidates observed before the read would have expired.
    """
    validate_cache_affinity(cache_affinity)
    validate_cache_pool(cache_pool)
    stack = ExitStack()
    stack.enter_context(store.attempt_execution(job.repo, job.job_id, job.attempt, wait=wait))
    try:
        started = monotonic()
        approved = read_waiting_attempt(forge, job)
        if expected_attempt is not None and approved != expected_attempt:
            raise RuntimeError("the exact queued attempt changed before placement")
        if refresh is not None and monotonic() - started > REFRESH_AFTER_SECONDS:
            candidates = refresh()
            if not candidates:
                raise CapacityUnavailable("no worker still offers room after a slow Forgejo read")
        lease, created = store.reserve(approved, image_sha256, resources,
                                       [item for item in candidates if item.host in hosts], now=int(time()),
                                       allow_deferral=defer_admission, managed=managed,
                                       max_active=max_active, trust=trust, group_limit=group_limit,
                                       keep_free=keep_free, host_mode=host_mode, require_turn=require_turn,
                                       uncapped_container=uncapped_container,
                                       admission_clock=time if managed else None)
        if not created:
            raise RuntimeError("this attempt already has a reservation or has been reclaimed")
    except BaseException:
        stack.close()
        raise

    def finish() -> dict:
        with stack:
            return _execute(forge, store, job, approved, lease, image_sha256, resources, hosts,
                            require_success=require_success, defer_admission=defer_admission,
                            on_reserved=on_reserved, host_mode=host_mode, watch_cancellation=watch_cancellation,
                            uncapped_container=uncapped_container, container_overhead_mib=container_overhead_mib,
                            cache_affinity=cache_affinity,
                            cache_pool=cache_pool)
    finish.lease = lease
    return finish


def _execute(forge: Forgejo, store: LeaseStore, job: ApprovedJob, approved: QueuedAttempt,
             lease: Reservation, image_sha256: str, resources: Resources,
             hosts: dict[str, VMHost], *, require_success: bool, defer_admission: bool,
             on_reserved, host_mode: bool, watch_cancellation: bool,
             uncapped_container: bool = False, container_overhead_mib: int | None = None,
             cache_affinity: str | None = None,
             cache_pool: str | None = None) -> dict:
    deferred = False
    verified = False
    host = None
    try:
        host = _owning_host(lease, hosts)
        if on_reserved is not None:
            on_reserved(lease)
        try:
            # The keyword is passed only when set. Placement (vm_placement._begin)
            # nearly always sets one, so every host it places on must accept it;
            # a hand-run canary (run_canary) sends none and calls a host as before.
            # So is the cache pool: a hand-run canary names none, and its
            # lease mounts no cache disk.
            hint = {"cache_affinity": cache_affinity} if cache_affinity is not None else {}
            if cache_pool is not None:
                hint["cache_pool"] = cache_pool
            host.prepare(lease, image_sha256, resources, **hint)
        except CapacityUnavailable:
            deferred = defer_admission
            raise
        if read_waiting_attempt(forge, job) != approved:
            raise RuntimeError("Forgejo attempt changed while allocating the VM")
        store.record_registration_intent(lease.resource_id)
        runner_id, credentials = register_ephemeral(forge, approved, lease.resource_id)
        runner_uuid = credentials.uuid
        store.record_runner(lease.resource_id, runner_id, runner_uuid)
        confirm_registration(forge, job.repo, approved.repo_id, lease.resource_id, runner_id, runner_uuid)
        credentials = replace(credentials, host_mode=True) if host_mode else credentials
        credentials = replace(credentials, uncapped_container=True) if uncapped_container else credentials
        if container_overhead_mib is not None:
            credentials = replace(credentials, container_overhead_mib=container_overhead_mib)
        terminal = ("success",) if require_success else ("success", "failure", "cancelled")
        try:
            if watch_cancellation:
                # The optional reader may outlive this SSH wait. Keep its request
                # counters independent from completion and teardown.
                proof_forge = copy(forge)
                timings = host.run(lease, credentials, check_cancelled=lambda deadline: _cancelled_task(
                    proof_forge, approved, runner_uuid, deadline))
            else:
                timings = host.run(lease, credentials)
        except CancelledTask as cancelled:
            if "cancelled" not in terminal:
                raise
            timings, status, task_id = None, "cancelled", cancelled.task_id
        else:
            result = _terminal_task(forge, approved, runner_uuid, terminal)
            if result is None:
                raise RuntimeError("Forgejo did not verify the expected terminal result for the exact attempt")
            status, task_id = result
        verified = True
        if status == "success":
            try:
                store.record_run(lease.resource_id)
            except sqlite3.Error:
                pass  # one run time less to plan with; the job itself is done
        return {
            "resource_id": lease.resource_id, "host": lease.host, "runner_id": runner_id,
            "runner_uuid": runner_uuid, "task_id": task_id, "job_status": status, "timings": timings,
        }
    finally:
        # Use the durable intent and identity. A signal can interrupt between
        # committing the intent and the process updating its local variables.
        current = store.lease(lease.resource_id)
        if current is None:
            raise RuntimeError("the executing lease was released by another process")
        actual, repo, repo_id, attempted, saved_id, saved_uuid = current
        _reclaim(store, forge, host or _owning_host(actual, hosts), actual, repo=repo, repo_id=repo_id,
                 registration_attempted=attempted, runner_id=saved_id, runner_uuid=saved_uuid)
        # Managed placement may place an attempt again when its lease never
        # attempted a runner registration: no VM can have taken the job. A
        # worker that did not answer prepare, or a Forgejo read that failed
        # before registration, is such a case, not only a declined admission;
        # before, that attempt was left served and its job waited for hours.
        # The ledger allows that once per attempt, and again after a wait each
        # time a worker had no room; when it is spent, or the lease did attempt
        # a registration, the attempt may still be replaced
        # once more if Forgejo shows the VM never took it.
        retried = ((deferred or (defer_admission and not attempted and not verified))
                   and store.record_admission_deferral(lease.resource_id, no_room=deferred))
        if not retried and not verified and not deferred:
            # The VM ended without a verified result for its job; if Forgejo
            # never assigned the job, it may be placed once more (by a caller
            # that allows replacements, as managed placement does).
            _defer_if_untaken(forge, store, lease.resource_id)


def _terminal_task(forge, approved, runner_uuid, statuses, *, confirm=False):
    job = approved.job
    path = forge.repo_path(f"/actions/jobs/{job.job_id}", job.repo)
    exact = {"id": job.job_id, "run_id": job.run_id, "attempt": job.attempt,
             "repo_id": approved.repo_id, "handle": approved.handle}

    def terminal_identity():
        row = forge.get(path)
        if (not isinstance(row, dict) or row.get("status") not in statuses
                or any(type(row.get(key)) is not type(value) or row[key] != value for key, value in exact.items())
                or type(row.get("task_id")) is not int or row["task_id"] <= 0):
            return None
        return row["status"], row["task_id"]

    result = terminal_identity()
    if result is None:
        return None
    assignment = forge.job_runner(job.job_id, job.repo)
    if not assignment or (assignment[0], assignment[2]) != (runner_uuid, result[1]):
        return None
    return result if not confirm or terminal_identity() == result else None


def _cancelled_task(forge, approved, runner_uuid, deadline):
    token = REQUEST_DEADLINE.set(deadline)
    try:
        result = _terminal_task(forge, approved, runner_uuid, ("cancelled",), confirm=True)
    except (ForgejoError, RecursionError):
        return None  # An unavailable job, response or log gives no cancellation proof.
    finally:
        REQUEST_DEADLINE.reset(token)
    return result[1] if result is not None else None
