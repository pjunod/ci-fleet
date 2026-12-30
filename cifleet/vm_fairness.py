"""Durable, exact queue observations and one-host turns in the scheduler ledger."""
from contextlib import closing
import hashlib
import json

from .scheduler_plane import QUEUE_STATUS_FRESH_SECONDS


def fingerprint(attempt):
    job = attempt.job
    fields = (attempt.repo_id, job.repo, job.workflow, job.label, job.commit,
              job.run_id, job.job_id, job.attempt, attempt.handle_sha256)
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


LEGACY_WAIT_TABLE = """CREATE TABLE IF NOT EXISTS fleet_fair_wait (
    policy INTEGER NOT NULL, attempt TEXT NOT NULL, first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL, job_id INTEGER NOT NULL, attempt_number INTEGER NOT NULL, PRIMARY KEY(policy, attempt))"""
HOST_TABLE = """CREATE TABLE IF NOT EXISTS fleet_fair_host (
    host TEXT PRIMARY KEY, attempt TEXT, issued INTEGER NOT NULL, foreground_due INTEGER NOT NULL,
    job_id INTEGER NOT NULL, attempt_number INTEGER NOT NULL, outcome TEXT NOT NULL)"""


def initialize(db):
    existing = {row[1] for row in db.execute("PRAGMA table_info(fleet_fair_wait)")}
    if existing and not {"banked_seconds", "handle_sha256", "is_current"} <= existing:
        raise RuntimeError("existing FairWait ledger requires the fenced credit-schema upgrade")
    db.execute(LEGACY_WAIT_TABLE)
    db.execute(HOST_TABLE)
    if not existing:
        upgrade_wait_credit(db)


def upgrade_wait_credit(db):
    """Run under the ledger writer fence before starting the new scheduler."""
    db.execute("""CREATE TABLE IF NOT EXISTS fleet_fair_scan (
        policy INTEGER PRIMARY KEY, observed_at INTEGER NOT NULL)""")
    columns = {r[1] for r in db.execute("PRAGMA table_info(fleet_fair_wait)")}
    if "banked_seconds" not in columns:
        db.execute("ALTER TABLE fleet_fair_wait ADD COLUMN banked_seconds INTEGER NOT NULL DEFAULT 0")
    if "handle_sha256" not in columns:
        db.execute("ALTER TABLE fleet_fair_wait ADD COLUMN handle_sha256 TEXT")
    if "is_current" not in columns:
        db.execute("ALTER TABLE fleet_fair_wait ADD COLUMN is_current INTEGER NOT NULL DEFAULT 1")
        db.execute("UPDATE fleet_fair_wait SET is_current=0")


def observations(ledger, index, attempts, now, threshold, *, record, complete=True, inventory=None):
    """Credit consecutive exact reads. Only a fresh positive can authorize a turn."""
    with closing(ledger._connect()) as db, db:
        if record:
            db.execute("BEGIN IMMEDIATE")
            expire(db, now)
        rows = {key: values for key, *values in db.execute("""
            SELECT attempt,first_seen,last_seen,banked_seconds,is_current,job_id,attempt_number,handle_sha256
            FROM fleet_fair_wait WHERE policy=?""", (index,))}
        floor = db.execute("SELECT observed_at FROM fleet_fair_scan WHERE policy=?", (index,)).fetchone()
        last_observation = floor[0] if floor else max((row[1] for row in rows.values()), default=now)
        if record:
            db.execute("INSERT OR REPLACE INTO fleet_fair_scan VALUES (?,?)", (index, max(last_observation, now)))
        if now < last_observation:
            # An older observation cannot replace later evidence or earn a second
            # copy of an interval. Freeze the policy until the clock catches up.
            attempts, complete, inventory = [], False, None
        aged = []
        verified_jobs = set()
        for attempt in attempts:
            key = fingerprint(attempt)
            verified_jobs.add(attempt.job.job_id)
            first, last, bank, current, *_ = rows.pop(key, (now, now, 0, False))
            if not current or now - last > QUEUE_STATUS_FRESH_SECONDS:
                bank += last - first
                first = now
            if record:
                db.execute("""INSERT OR REPLACE INTO fleet_fair_wait
                    (policy,attempt,first_seen,last_seen,job_id,attempt_number,banked_seconds,handle_sha256,is_current)
                    VALUES (?,?,?,?,?,?,?,?,1)""",
                           (index, key, first, now, attempt.job.job_id, attempt.job.attempt, bank, attempt.handle_sha256))
            if not record and (not current or now - last > QUEUE_STATUS_FRESH_SECONDS):
                continue
            earned = bank + (now if record else last) - first
            if earned >= threshold:
                aged.append((now - earned, attempt))
        if record:
            for key, (_, _, _, _, job, number, handle) in rows.items():
                absent = inventory is not None and ((job, number) not in inventory or
                                                     (handle and inventory[job, number] != handle))
                if complete or job in verified_jobs or absent:
                    db.execute("DELETE FROM fleet_fair_wait WHERE policy=? AND attempt=?", (index, key))
                else:
                    db.execute("UPDATE fleet_fair_wait SET is_current=0 WHERE policy=? AND attempt=?", (index, key))
            db.execute("""UPDATE fleet_fair_host SET attempt=NULL,outcome='revoked',foreground_due=1
                WHERE attempt IS NOT NULL AND NOT EXISTS (SELECT 1 FROM fleet_fair_wait w
                WHERE w.attempt=fleet_fair_host.attempt AND w.is_current=1 AND w.first_seen<=fleet_fair_host.issued)""")
        return aged


def available_hosts(ledger, hosts, attempt=None, now=None):
    with closing(ledger._connect()) as db:
        if attempt is not None:
            turns = active_turns(db, now)
            if turns:
                key = fingerprint(attempt)
                return {name: worker for name, worker in hosts.items() if turns.get(name) == key}
        owed = {name for name, in db.execute("SELECT host FROM fleet_fair_host WHERE foreground_due=1 OR attempt IS NOT NULL")}
    return {name: worker for name, worker in hosts.items() if name not in owed}


def expire(db, now):
    db.execute("""UPDATE fleet_fair_host SET attempt=NULL,outcome='expired',foreground_due=1
        WHERE attempt IS NOT NULL AND issued NOT BETWEEN ? AND ?""", (now - QUEUE_STATUS_FRESH_SECONDS, now))


def status(ledger, now):
    """Local plan diagnostics, including expiration before the next writing tick."""
    with closing(ledger._connect()) as db:
        rows = db.execute("SELECT host,job_id,attempt_number,issued,outcome,foreground_due FROM fleet_fair_host ORDER BY host")
        result = []
        for host, job_id, number, issued, outcome, due in rows:
            if outcome == "granted" and not 0 <= now - issued <= QUEUE_STATUS_FRESH_SECONDS:
                outcome, due = "expired", True
            result.append({"host": host, "job_id": job_id, "attempt": number, "issued": issued,
                           "expires": issued + QUEUE_STATUS_FRESH_SECONDS, "outcome": outcome,
                           "foreground_due": bool(due)})
        return result


def waiting_status(ledger, now):
    with closing(ledger._connect()) as db:
        rows = db.execute("""SELECT policy,job_id,attempt_number,first_seen,last_seen,banked_seconds,is_current FROM fleet_fair_wait
                             ORDER BY first_seen-banked_seconds,job_id,policy""")
        return [{"policy": index, "job_id": job, "attempt": number, "last_seen": last,
                 "verified_wait_seconds": bank + last - first if current and 0 <= now-last <= QUEUE_STATUS_FRESH_SECONDS else None}
                for index, job, number, first, last, bank, current in rows]


def revoke(db):
    db.execute("UPDATE fleet_fair_host SET attempt=NULL,outcome='revoked',foreground_due=1 WHERE attempt IS NOT NULL")


def issue(ledger, host, attempt, now, *, policy=None, threshold=None, clock=None, accounted=None):
    """Nominate ``host`` for ``attempt``'s turn.

    An occupied host qualifies only when ``accounted``, the lease IDs its latest
    fresh offer already charged, covers every active lease there: a lease
    reserved after that offer (a foreground job racing the nomination) wins.
    """
    with closing(ledger._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if clock is not None:
            now = int(clock())
        expire(db, now)
        if host is None:
            revoke(db)
            return False
        held = {resource_id for (resource_id,) in db.execute(
            "SELECT resource_id FROM vm_leases WHERE host=? AND phase!='released'", (host,))}
        if held and (accounted is None or not held <= accounted):
            return False
        key = fingerprint(attempt)
        turns = active_turns(db, now)
        if turns:
            return turns.get(host) == key  # Never extend a nomination on a later tick.
        proof = db.execute("""
            SELECT last_seen FROM fleet_fair_wait WHERE policy=? AND attempt=?
            AND is_current=1 AND banked_seconds+last_seen-first_seen>=? AND last_seen BETWEEN ? AND ?
            """, (policy, key, threshold, now - QUEUE_STATUS_FRESH_SECONDS, now)).fetchone()
        if proof is None:
            return False
        return db.execute("""
            INSERT INTO fleet_fair_host VALUES (?,?,?,0,?,?,'granted')
            ON CONFLICT(host) DO UPDATE SET attempt=excluded.attempt,issued=excluded.issued,
                job_id=excluded.job_id,attempt_number=excluded.attempt_number,outcome=excluded.outcome
            WHERE foreground_due=0 AND fleet_fair_host.attempt IS NULL""", (host, key, proof[0], attempt.job.job_id, attempt.job.attempt)).rowcount == 1


def active_turns(db, now):
    return dict(db.execute("""
        SELECT host,attempt FROM fleet_fair_host WHERE foreground_due=0 AND issued BETWEEN ? AND ?
        AND EXISTS (SELECT 1 FROM fleet_fair_wait WHERE fleet_fair_wait.attempt=fleet_fair_host.attempt AND is_current=1)
        """, (now - QUEUE_STATUS_FRESH_SECONDS, now)))


def turn_hosts(ledger, attempt, hosts, now):
    with closing(ledger._connect()) as db:
        turns = active_turns(db, now)
    key = fingerprint(attempt)
    return {name: worker for name, worker in hosts.items() if turns.get(name) == key}
