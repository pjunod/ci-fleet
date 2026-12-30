"""Workers added to a running Firecracker fleet without a new ledger.

Configured ``workers`` stay part of the pinned Scheduler binding. A worker an
operator adds later lives here instead: its pinned SSH route and the owner
authority it proved over that route, in the controller ledger. It joins the
Scheduler as an unenrolled candidate, so it takes no job until it is
enrolled, enabled and resumed like any other host.

An added worker may also declare the one image it serves, in
``image_sha256``. The Scheduler counts it as serving that image only while
the owner's own offer attests the same image; a worker without the field
serves the fleet image, as before.
"""

from __future__ import annotations

from contextlib import closing
import json
import re
from time import time

from . import ledger_connection

ROUTE_FIELDS = ("host", "authority", "endpoint", "known_hosts", "identity_file", "executable", "config")
# Optional: the image an added worker declares it serves.
IMAGE_FIELD = "image_sha256"
# A fleet's workers, pinned and added. Placement, the scheduler inventory and
# policy ``hosts`` lists all share this bound.
MAX_WORKERS = 16
NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
AUTHORITY = re.compile(r"[0-9a-f]{64}")


def validate_row(row) -> dict:
    """A worker route with exactly the configured worker fields, and optionally its image."""
    if not isinstance(row, dict) or set(row) - {IMAGE_FIELD} != set(ROUTE_FIELDS):
        raise ValueError(f"a worker needs exactly {', '.join(ROUTE_FIELDS)}, and may add {IMAGE_FIELD}")
    if any(not isinstance(row[key], str) for key in row):
        raise ValueError("worker fields must be strings")
    if IMAGE_FIELD in row and not AUTHORITY.fullmatch(row[IMAGE_FIELD]):
        raise ValueError("a worker image is a pinned SHA-256 value")
    if not NAME.fullmatch(row["host"]):
        raise ValueError("invalid worker name")
    if not AUTHORITY.fullmatch(row["authority"]):
        raise ValueError("a worker authority is a SHA-256 value")
    return dict(row)


class WorkerRegistry:
    def __init__(self, ledger_path):
        self.path = ledger_path

    def _connect(self):
        return ledger_connection.connect(self.path)

    @staticmethod
    def rows_in(db) -> list[dict]:
        """Added workers, read inside ``db``; none before the first add."""
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='fleet_workers'").fetchone() is None:
            return []
        return [json.loads(route) for (route,) in db.execute("SELECT route FROM fleet_workers ORDER BY host")]

    def rows(self) -> list[dict]:
        with closing(self._connect()) as db:
            return self.rows_in(db)

    def add(self, row: dict, configured: list[dict], proved: dict) -> dict:
        """Record a worker whose owner proved ``row``'s authority over its route."""
        row = validate_row(row)
        if proved != {"host": row["host"], "authority": row["authority"]}:
            raise ValueError("the owner reached over this route proved a different identity")
        configured_names = {item["host"] for item in configured}
        configured_authorities = {item["authority"] for item in configured}
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS fleet_workers (
                    host TEXT PRIMARY KEY, route TEXT NOT NULL, added_at INTEGER NOT NULL
                )
            """)
            existing = self.rows_in(db)
            same = next((item for item in existing if item["host"] == row["host"]), None)
            if same is not None:
                if same != row:
                    raise ValueError("this worker is already registered with a different route")
                return same
            if row["host"] in configured_names:
                raise ValueError("this worker is already part of the pinned configuration")
            if row["authority"] in configured_authorities | {item["authority"] for item in existing}:
                raise ValueError("another worker already uses this owner authority")
            if len(configured) + len(existing) >= MAX_WORKERS:
                raise ValueError(f"a fleet has at most {MAX_WORKERS} workers")
            db.execute("INSERT INTO fleet_workers VALUES (?,?,?)", (row["host"], json.dumps(row, sort_keys=True),
                                                                    int(time())))
        return row

    @staticmethod
    def remove_in(db, host: str) -> bool:
        """Forget ``host`` inside the caller's transaction."""
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='fleet_workers'").fetchone() is None:
            return False
        return db.execute("DELETE FROM fleet_workers WHERE host = ?", (host,)).rowcount == 1
