"""Worker tiers for the Firecracker scheduler (``placement.tiers``): what it counts, and what it keeps.

``placement.worker_order`` fills workers strictly in order: a later worker
takes a job as soon as an earlier one cannot fit it. Tiers (``tiers``) group
the workers: a later tier takes new jobs only while enough CI jobs wait for
a VM. With both, the order applies within each tier. A tier that closes only stops receiving new leases; a running
lease is never touched. Like ``worker_order``, tiers stay out of the ledger
binding: they narrow which fitting worker is chosen, never what may run where.

The list's validation and the open-or-closed decision are in ``tiers``. Here
are the scheduler's own parts: which queue rows count, when each was first
seen, and the last judgment, kept for the next snapshot.
"""

from contextlib import closing
import json

from . import tiers
from .vm_placement import policy_name_matches

# How long a tick's judgment is still shown before the next tick has judged.
VIEW_FRESH_SECONDS = 120

# When a tick first saw each waiting job: Forgejo's queue rows carry no time.
WAITS = """CREATE TABLE IF NOT EXISTS fleet_tier_waits (
    repo TEXT NOT NULL, job_id INTEGER NOT NULL, attempt INTEGER NOT NULL, first_seen INTEGER NOT NULL,
    PRIMARY KEY (repo, job_id, attempt))"""
# The last tick's judgment, for the snapshots a tick sends before it has judged. Placement never reads it.
VIEW = """CREATE TABLE IF NOT EXISTS fleet_tier_view (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1), judged INTEGER NOT NULL, view TEXT NOT NULL)"""


def settings(placement: dict) -> tuple | None:
    """The reviewed ``placement.tiers``, first tier first, or ``None`` without the key.

    ``placement.worker_order`` may be given too: it then orders the workers within each tier (``_preference``).
    """
    return tiers.settings(placement.get("tiers"), members="workers", where="placement")


def takes(policy, row) -> bool:
    """Whether a queue row is a job waiting for this policy, by what the row itself says.

    The label, the name and the waiting status, as ``eligible_attempts`` filters
    its candidates before it reads any run. Nothing else is checked, so this
    also takes a job the policy would then refuse.
    """
    return (isinstance(row, dict) and row.get("runs_on") == [policy.label] and row.get("status") == "waiting"
            and type(row.get("id")) is int and type(row.get("attempt")) is int
            and (isinstance(row.get("name"), str) and 1 <= len(row["name"]) <= 256 if policy.is_class
                 else policy_name_matches(policy.job_name, row.get("name"))))


def queues(users: list, jobs: list, now: int) -> list:
    """What each tier is judged on (``tiers.judge``): the jobs of the policies that could use it.

    ``users[index]`` holds the foreground policies that can place on a worker
    of tier ``index``, and ``jobs`` one ``(policy, first_seen)`` for each job
    waiting for a VM. A backlog that cannot run on a tier is not counted for
    it, and a tier no foreground policy can use is judged on an empty queue.
    """
    found = []
    for policies in users:
        ages = [max(0, now - seen) for policy, seen in jobs if policy in policies]
        found.append((len(ages), max(ages, default=0)))
    return found


def _has(db, table: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone() is not None


def first_seen(ledger, waiting: set, now: int, *, record: bool, unread=()) -> dict:
    """When a tick first saw each ``(repo, job_id, attempt)`` in ``waiting``; ``now`` for a new one.

    ``record`` keeps the new ones and forgets every job that waits no longer,
    so a job that leaves the queue and returns starts again. The jobs of the
    repositories in ``unread``, whose queue could not be read, are kept.
    """
    with closing(ledger._connect()) as db, db:
        if record:
            db.execute("BEGIN IMMEDIATE")
            db.execute(WAITS)
        elif not _has(db, "fleet_tier_waits"):
            return {key: now for key in waiting}
        known = {(repo, job_id, attempt): seen for repo, job_id, attempt, seen
                 in db.execute("SELECT repo, job_id, attempt, first_seen FROM fleet_tier_waits")}
        if record:
            db.executemany("DELETE FROM fleet_tier_waits WHERE repo=? AND job_id=? AND attempt=?",
                           sorted(key for key in known.keys() - waiting if key[0] not in unread))
            db.executemany("INSERT INTO fleet_tier_waits VALUES (?,?,?,?)",
                           [(*key, now) for key in sorted(waiting - known.keys())])
    return {key: known.get(key, now) for key in waiting}


def save_view(ledger, view: list, now: int) -> None:
    with closing(ledger._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(VIEW)
        db.execute("INSERT OR REPLACE INTO fleet_tier_view VALUES (1,?,?)", (now, json.dumps(view)))


def last_view(ledger, configured: tuple, now: int) -> list | None:
    """The last tick's judgment of these same tiers, while it is fresh."""
    with closing(ledger._connect()) as db:
        if not _has(db, "fleet_tier_view"):
            return None
        row = db.execute("SELECT judged, view FROM fleet_tier_view").fetchone()
    if row is None or not 0 <= now - row[0] <= VIEW_FRESH_SECONDS:
        return None
    view = json.loads(row[1])
    same = len(view) == len(configured) and all(
        (row["name"], tuple(row["workers"]), row["open_when"]) == (tier.name, tier.members, tier.open_when)
        for row, tier in zip(view, configured))
    return view if same else None
