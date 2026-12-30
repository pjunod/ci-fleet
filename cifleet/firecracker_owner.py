"""Authenticated host-side Firecracker admission and retirement."""

from contextlib import closing, contextmanager
from dataclasses import asdict
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from time import monotonic_ns
from urllib.parse import urlsplit

from .firecracker_guest import JobCredentials
from .firecracker_pilot import BOOT_ID, FirecrackerPilot, bounded_lock
from .firecracker_seed import retire_after_reboot
from .vm_jobs import validate_resource_id
from .vm_leases import (
    CapacityUnavailable, Reservation, Resources, validate_cache_affinity, validate_cache_pool,
)


OFFER_SECONDS = 15
MAX_RPC_BYTES = 8192
OWNER_WAIT_SECONDS = 5
MAX_ALLOCATIONS = 32


class FirecrackerOwner:
    """A dedicated physical budget, with a durable fence for each retired ID.

    Several leases may be staged or running at once. The host stops offering
    capacity while any allocation is uncertain: interrupted staging, unproven
    retirement, or one recorded during an earlier host boot.
    """

    def __init__(self, pilot: FirecrackerPilot, slot: str, forge_origin: str):
        base = pilot.jail_base
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", slot):
            raise ValueError("expected a dedicated owner slot identifier")
        if not base.is_dir() or base.stat().st_uid != os.geteuid() or base.stat().st_mode & 0o022:
            raise ValueError("owner pool must be private to its administrator")
        if not base.is_mount():
            raise ValueError("owner slot requires its dedicated mounted filesystem")
        origin = urlsplit(forge_origin)
        if (origin.scheme != "http" or not origin.hostname or origin.username is not None
                or origin.password is not None or origin.path or origin.query or origin.fragment
                or not pilot.tunnel.path.is_absolute()
                or type(pilot.tunnel.owner_uid) is not int or pilot.tunnel.owner_uid < 0):
            raise ValueError("worker Forgejo origin and trusted Unix tunnel identity are required")
        self.pilot = pilot
        self.forge_origin = forge_origin
        self.path = base / ".owner.sqlite"
        self.lock = base / ".owner.lock"
        material = {
            "host": pilot.host, "machine": Path("/etc/machine-id").read_text().strip(),
            "slot": slot, "pool": str(base), "filesystem": os.statvfs(base).f_fsid,
            "forge_origin": forge_origin, "tunnel_path": str(pilot.tunnel.path),
            "tunnel_uid": pilot.tunnel.owner_uid,
        }
        if not material["machine"]:
            raise ValueError("owner machine ID is unavailable")
        self.authority = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()

    @contextmanager
    def _locked(self):
        with bounded_lock(self.lock, OWNER_WAIT_SECONDS):
            with closing(sqlite3.connect(self.path)) as db:
                with db:
                    db.execute("""
                        CREATE TABLE IF NOT EXISTS owner_allocations (
                            resource_id TEXT PRIMARY KEY,
                            phase TEXT NOT NULL CHECK (phase IN
                                ('staging','prepared','running','retiring','retired'))
                        )
                    """)
                    # The first pilot allowed one live allocation per owner.
                    db.execute("DROP INDEX IF EXISTS owner_one_allocation")
                    columns = {row[1] for row in db.execute("PRAGMA table_info(owner_allocations)")}
                    if "boot" not in columns:
                        # Rows from before this column are treated as another boot.
                        db.execute("ALTER TABLE owner_allocations ADD COLUMN boot TEXT")
                yield db

    @staticmethod
    def _uncertain(db, boot: str) -> bool:
        return db.execute("""
            SELECT 1 FROM owner_allocations WHERE phase != 'retired'
                AND (phase IN ('staging', 'retiring') OR boot IS NOT ?)
        """, (boot,)).fetchone() is not None

    def _observed(self, db):
        boot = BOOT_ID.read_text().strip()
        accounted = [row[0] for row in db.execute(
            "SELECT resource_id FROM owner_allocations WHERE phase != 'retired' ORDER BY resource_id")]
        if len(accounted) > MAX_ALLOCATIONS:
            raise RuntimeError("worker holds more allocations than it can report")
        available = Resources(0, 0, 0)
        # A seed VM is no lease of the controller's, so nobody else would retire it.
        retire_after_reboot(self.pilot)
        if not self._uncertain(db, boot):
            available = self.pilot.observe_capacity().available
        return {
            "host": self.pilot.host, "authority": self.authority,
            "boot": boot, "observed_ns": monotonic_ns(),
            "image": self.pilot.image.sha256, "available": asdict(available),
            "forge_origin": self.forge_origin, "accounted": accounted,
            # The pool this owner's cache disks belong to. Its presence tells
            # the controller the owner attaches a disk only to a lease of that
            # pool; an older owner, which sends none, attaches one to any lease.
            "cache_pool": self.pilot.cache_pool,
            "empty": not accounted and self.pilot._occupied() is False,
        }

    def handle(self, request: dict) -> dict:
        action = request.get("action")
        if action == "identity":
            return {"host": self.pilot.host, "authority": self.authority}
        if request.get("authority") != self.authority:
            raise ValueError("worker authority differs from the configured pool")
        try:
            with self._locked() as db:
                if action == "observe":
                    return self._observed(db)
                lease = Reservation(**request["lease"])
                validate_resource_id(lease.resource_id)
                if lease.host != self.pilot.host or lease.authority != self.authority:
                    raise ValueError("lease authority differs from this worker")
                row = db.execute("SELECT phase, boot FROM owner_allocations WHERE resource_id = ?",
                                 (lease.resource_id,)).fetchone()
                if action == "prepare":
                    return self._prepare(db, lease, row, request)
                if action == "run":
                    if row != ("prepared", BOOT_ID.read_text().strip()):
                        raise RuntimeError("worker has no prepared lease for this run")
                    # A busy admission lock raises before the phase changes,
                    # so the controller can safely retry this run request.
                    launch = self.pilot.launch(lease)
                    with db:
                        db.execute("UPDATE owner_allocations SET phase = 'running' WHERE resource_id = ?",
                                   (lease.resource_id,))
                elif action == "retire":
                    return self._retire(db, lease)
                else:
                    raise ValueError("unknown worker operation")
        except BlockingIOError:
            return {"status": "busy"}
        # Run outside the owner lock so other leases can be admitted and retired.
        return self.pilot.execute(launch, JobCredentials(**request["credentials"]))

    def _prepare(self, db, lease, row, request):
        if row is not None:
            raise RuntimeError("worker lease ID has already been used or retired")
        now = monotonic_ns()
        observed = request["observed_ns"]
        boot = BOOT_ID.read_text().strip()
        if (request["boot"] != boot or type(observed) is not int
                or not 0 <= now - observed < OFFER_SECONDS * 10**9
                or self._uncertain(db, boot)):
            return {"status": "deferred"}
        if db.execute("SELECT COUNT(*) FROM owner_allocations WHERE phase != 'retired'").fetchone()[0] \
                >= MAX_ALLOCATIONS:
            return {"status": "deferred"}
        resources = Resources(**request["resources"])
        # An older controller sends no hint. A malformed one is dropped: the
        # hint only picks among free cache disks and never fails a lease.
        try:
            affinity = validate_cache_affinity(request.get("cache_affinity"))
        except ValueError:
            affinity = None
        # The pool the lease's policy may mount. Unlike the hint it is not
        # advisory: a lease is attached only to a disk of its own pool, so a
        # request without one (an older controller, a publish lease) or with
        # an unknown one runs without a cache disk.
        try:
            pool = validate_cache_pool(request.get("cache_pool"))
        except ValueError:
            pool = None
        with db:
            db.execute("INSERT INTO owner_allocations (resource_id, phase, boot) VALUES (?, 'staging', ?)",
                       (lease.resource_id, boot))
        try:
            self.pilot.prepare(lease, request["image"], resources, cache_affinity=affinity, cache_pool=pool)
        except (CapacityUnavailable, BlockingIOError):
            # Admission declined or stayed busy before staging anything; the
            # pilot raises both before it creates host resources. Keep the
            # retired fence so the same ID can never be prepared later, and
            # leave no staging row that would stop every later offer.
            with db:
                db.execute("UPDATE owner_allocations SET phase = 'retired' WHERE resource_id = ?",
                           (lease.resource_id,))
            return {"status": "deferred"}
        with db:
            db.execute("UPDATE owner_allocations SET phase = 'prepared' WHERE resource_id = ?",
                       (lease.resource_id,))
        return {"status": "prepared"}

    def _retire(self, db, lease):
        # Persist the fence even if the initial prepare never arrived. A later
        # duplicate cannot recreate resources after confirmed absence.
        with db:
            db.execute("""
                INSERT INTO owner_allocations (resource_id, phase, boot) VALUES (?, 'retiring', ?)
                ON CONFLICT(resource_id) DO UPDATE SET phase = 'retiring'
            """, (lease.resource_id, BOOT_ID.read_text().strip()))
        result = self.pilot.teardown(lease)
        if result.complete:
            with db:
                db.execute("UPDATE owner_allocations SET phase = 'retired' WHERE resource_id = ?",
                           (lease.resource_id,))
        return asdict(result)
