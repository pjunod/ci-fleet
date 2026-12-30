"""Keep what each scheduler tick saw and decided, so that placement can be replayed and tuned from real days.

One compressed row per tick, in its own file beside the lease ledger: a slow or
full history never holds the ledger's lock. Each row has the waiting jobs, each
worker's offer, the leases, the plans, the jobs that found no room, and what the
tick launched. Finished runs' times stay in the ledger's ``vm_run_times``.
"""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import zlib

KEEP_SECONDS = 30 * 86400
PRUNE_EVERY = 100  # ticks
VERSION = 1


def path_for(ledger_path) -> Path:
    return Path(ledger_path).with_name("tick-history.sqlite")


def _connect(path, *, write=False):
    db = sqlite3.connect(path if write else f"file:{path}?mode=ro", timeout=1, uri=not write)
    if write:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
    return db


def append(path, at: int, row: dict) -> None:
    body = zlib.compress(json.dumps(dict(row, v=VERSION), separators=(",", ":"), sort_keys=True).encode())
    with closing(_connect(path, write=True)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS ticks (id INTEGER PRIMARY KEY, at INTEGER NOT NULL, body BLOB NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS ticks_at ON ticks (at)")
        added = db.execute("INSERT INTO ticks (at, body) VALUES (?,?)", (at, body)).lastrowid
        if added % PRUNE_EVERY == 0:
            db.execute("DELETE FROM ticks WHERE at < ?", (at - KEEP_SECONDS,))


def read(path, since: int = 0, until: int = 1 << 62):
    """Yield ``(at, row)``, oldest first."""
    with closing(_connect(path)) as db:
        for at, body in db.execute("SELECT at, body FROM ticks WHERE at >= ? AND at < ? ORDER BY id", (since, until)):
            yield at, json.loads(zlib.decompress(body))


def _launch(item: dict) -> dict:
    size = item.get("size") or {key: value for key, value in (item.get("profile") or {}).items() if key != "catalog"}
    return {**{key: item["job"].get(key) for key in ("run_id", "job_id", "attempt", "label", "workflow")},
            "host": item.get("host"), "status": item["status"], "size": size or None, "policy": item.get("policy")}


def snapshot(report: dict, planned=None, blocked=None, **seen) -> dict:
    """One tick's row. ``blocked`` is ``{place: {key: (job, size, hosts)}}``, as the scan keeps it.

    A tick that ended before it placed anything has no ``planned``. ``queued`` holds only the queues this tick
    read, by scan scope: a scope that is missing was not read, which is not the same as an empty one.
    """
    launched = report.get("launched") or (
        [report] if report["status"] in ("launched", "already_launched", "launch_failed") else [])
    row = {"status": report["status"], "launched": [_launch(item) for item in launched], **seen}
    if planned is not None:
        row |= {
            "offers": {host: {"available": list(offer.available.amounts), "valid_until": offer.valid_until,
                              "accounted": sorted(offer.accounted or ())}
                       for host, (offer, _) in planned.offers.items()},
            "queued": {scope: sorted(jobs) for scope, jobs in planned.queued.items()},
            "blocked": [{"place": place, "job_id": job["job_id"], "attempt": job["attempt"], "label": job.get("label"),
                         "workflow": job.get("workflow"), "size": list(size.amounts), "hosts": sorted(hosts)}
                        for place, members in (blocked or {}).items() for job, size, hosts in members.values()],
            "partial": bool(planned.partial)}
    return row
