"""Plan a host's room ahead for a waiting CI job that fits no host yet.

Each tick places what fits now, so small jobs refill every piece of memory that
frees and a large job can wait for hours (2026-12-22: 22 GiB builds waited up to
six hours while 4 to 9 GiB VMs kept their only large host full). With
``placement.plan_ahead`` the tick also looks ahead: from the running leases and
how long such jobs take, it picks the host that should have room for the job
soonest and records a plan. Until that job starts, a new lease goes on that host
only if it should not delay it: it leaves enough room, or should end in time.

A plan never stops a running VM. It ends when its job starts or no longer waits,
when its host can no longer be used, or after ``max_seconds``. ``LeaseStore.reserve``
checks it too, because an executor chooses its host again.
"""

from dataclasses import dataclass, field
import json
from math import ceil

DEFAULT_SECONDS = 1800  # a job whose kind has too few finished runs
MIN_RUNS = 5
HISTORY_SECONDS = 14 * 86400

TABLES = ("""CREATE TABLE IF NOT EXISTS vm_room_plans (
    host TEXT PRIMARY KEY, place INTEGER NOT NULL, repo TEXT NOT NULL, job_id INTEGER NOT NULL,
    attempt INTEGER NOT NULL, vcpus INTEGER NOT NULL, memory_mib INTEGER NOT NULL, disk_bytes INTEGER NOT NULL,
    starts INTEGER NOT NULL, until INTEGER NOT NULL)""",
          # Since when a place in the policy order has had a job no host had room for.
          "CREATE TABLE IF NOT EXISTS vm_room_backlog (place INTEGER PRIMARY KEY, since INTEGER NOT NULL)",
          # How long a host may stay planned, whichever jobs its plans were for, and when it last was. From
          # ``until`` it rests; the row goes, and with it the rest, ``rest_seconds`` after it was last planned.
          """CREATE TABLE IF NOT EXISTS vm_room_windows (
    host TEXT PRIMARY KEY, until INTEGER NOT NULL, seen INTEGER NOT NULL)""")
LEASED = """SELECT 1 FROM vm_leases l WHERE l.repo=p.repo AND l.job_id=p.job_id AND l.attempt=p.attempt
    AND l.phase != 'released'"""
RUN_TIMES = """CREATE TABLE IF NOT EXISTS vm_run_times (
    resource_id TEXT PRIMARY KEY, workflow TEXT NOT NULL, label TEXT NOT NULL, memory_mib INTEGER NOT NULL,
    seconds INTEGER NOT NULL, ended INTEGER NOT NULL)"""


@dataclass(frozen=True)
class PlanAhead:
    """``placement.plan_ahead``. Not in the ledger binding: it changes when a job starts, never what may run where."""
    after_seconds: int = 900  # how long a place's jobs find no room before one is planned
    max_seconds: int = 3600  # how long one plan lasts at most, and how far ahead it looks
    max_hosts: int = 1
    rest_seconds: int = 900  # how long a host then goes unplanned, so that small jobs get their turn too

    def __post_init__(self):
        for name, most in (("after_seconds", 86400), ("max_seconds", 14400), ("max_hosts", 16),
                           ("rest_seconds", 86400)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= most:
                raise ValueError(f"placement.plan_ahead.{name} must be an integer from 1 to {most}")


def settings(placement: dict) -> PlanAhead | None:
    value = placement.get("plan_ahead")
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - set(PlanAhead.__dataclass_fields__):
        raise ValueError("placement.plan_ahead takes after_seconds, max_seconds, max_hosts and rest_seconds")
    return PlanAhead(**value)


def _has(db, table: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone() is not None


def record_run(db, resource_id: str, now: int) -> None:
    """Keep how long a verified, successful run took. A cancelled one, or a VM that never took its job, is short
    and would make a long job look as if it ended in time."""
    row = db.execute("""SELECT l.request, r.attempted_at FROM vm_leases l
        JOIN vm_registration_attempts r USING (resource_id) WHERE resource_id=?""", (resource_id,)).fetchone()
    if row is None:
        return
    request = json.loads(row[0])
    db.execute(RUN_TIMES)
    db.execute("DELETE FROM vm_run_times WHERE ended < ?", (now - HISTORY_SECONDS,))
    db.execute("INSERT OR REPLACE INTO vm_run_times VALUES (?,?,?,?,?,?)",
               (resource_id, request["job"]["workflow"], request["job"]["label"],
                request["resources"]["memory_mib"], max(1, now - row[1]), now))


def _estimates(db) -> dict:
    """Three quarters of each kind's finished runs took no longer than this."""
    runs = {}
    if _has(db, "vm_run_times"):
        for workflow, label, memory, seconds in db.execute(
                "SELECT workflow, label, memory_mib, seconds FROM vm_run_times"):
            runs.setdefault((workflow, label, memory), []).append(seconds)
            runs.setdefault((workflow, label), []).append(seconds)
            runs.setdefault(label, []).append(seconds)
    return {kind: sorted(values)[ceil(0.75 * len(values)) - 1] for kind, values in runs.items()
            if len(values) >= MIN_RUNS}


def _add(first, second, sign=1):
    return tuple(a + sign * b for a, b in zip(first, second))


def _fits(need, available) -> bool:
    return all(a <= b for a, b in zip(need, available))


def soonest(need, available, ends, now: int) -> tuple | None:
    """``(leases, end)``: how many leases must end before ``need`` fits, and when; ``None`` for never."""
    if _fits(need, available):
        return 0, now
    for count, (end, amounts) in enumerate(sorted(ends), 1):
        available = _add(available, amounts)
        if _fits(need, available):
            return count, end
    return None


@dataclass
class Room:
    """The plans in force and when each host's leases should end, read once."""
    now: int
    plans: dict = field(default_factory=dict)
    ends: dict = field(default_factory=dict)
    estimates: dict = field(default_factory=dict)

    def seconds(self, workflow, label, memory) -> int:
        for kind in ((workflow, label, memory), (workflow, label), label):
            if kind in self.estimates:
                return self.estimates[kind]
        return DEFAULT_SECONDS

    def admits(self, host: str, job, size, available) -> bool:
        """Whether a lease of ``size`` on ``host``, which now has ``available``, leaves its planned job on time."""
        plan = self.plans.get(host)
        if plan is None or (plan["repo"], plan["job_id"], plan["attempt"]) == (job.repo, job.job_id, job.attempt):
            return True
        ends = self.ends.get(host, [])
        base = soonest(plan["need"], available, ends, self.now)
        if base is None:
            return True  # nothing to protect: the next tick drops this plan
        # Enough room for both means waiting for no lease more. Two leases expected to
        # end together seldom do, so the count decides, not the time.
        beside = soonest(plan["need"], _add(available, size, -1), ends, self.now)
        if beside is not None and beside[0] <= base[0]:
            return True
        # ``starts`` never moves later, so jobs that overrun cannot keep letting others in.
        return self.now + self.seconds(job.workflow, job.label, size[1]) <= min(base[1], plan["starts"])


def _plans(db, now: int) -> dict:
    """The plans in force: not run out, and their job has no lease yet (one it has is charged like any other)."""
    if not _has(db, "vm_room_plans"):
        return {}
    return {host: {"place": place, "repo": repo, "job_id": job_id, "attempt": attempt, "need": tuple(need),
                   "starts": starts, "until": until}
            for host, place, repo, job_id, attempt, *need, starts, until in db.execute(f"""
                SELECT * FROM vm_room_plans p WHERE until > ? AND NOT EXISTS ({LEASED})""", (now,))}


def _ends(db, room: Room) -> None:
    starts = dict(db.execute("SELECT * FROM vm_registration_attempts")) if _has(db, "vm_registration_attempts") else {}
    for resource_id, host, request in db.execute(
            "SELECT resource_id, host, request FROM vm_leases WHERE phase != 'released'"):
        request = json.loads(request)
        size = request["resources"]
        usual = room.seconds(request["job"]["workflow"], request["job"]["label"], size["memory_mib"])
        # One that overran should not take much longer; ``max_seconds`` bounds a wrong guess.
        end = max(starts.get(resource_id, room.now) + usual, room.now + max(60, usual // 4))
        room.ends.setdefault(host, []).append((end, (size["vcpus"], size["memory_mib"], size["disk_bytes"])))


def load(db, now: int, *, planning=False, pending=()) -> Room:
    """The plans in force. Without one there is nothing else to read, unless ``planning``.

    ``pending`` are the ``(host, amounts)`` of launches without a lease, which end like the rest."""
    room = Room(now, _plans(db, now))
    if room.plans or planning:
        room.estimates = _estimates(db)
        _ends(db, room)
        for host, amounts in pending:
            room.ends.setdefault(host, []).append((now + DEFAULT_SECONDS, amounts))
    return room


def clear(db) -> bool:
    """Drop everything planned; whether there was anything, so that a tick without the key writes nothing."""
    tables = [table for table in ("vm_room_plans", "vm_room_backlog", "vm_room_windows")
              if _has(db, table) and db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()]
    for table in tables:
        db.execute(f"DELETE FROM {table}")
    return bool(tables)


def update(db, rules: PlanAhead, blocked: dict, offers: dict, now: int, *, complete: bool, pending=(), launched=(),
           busy=(), gone=()) -> dict:
    """Write this tick's plans and return them by host. Runs inside the caller's write transaction.

    ``blocked`` gives, for each place in the policy order whose jobs found no
    room, their ``(job, need, hosts)``, oldest first; the places come oldest
    job first too. A place may hold several plans, on as many hosts. ``complete`` says the scan reached every place, so a place
    not in it has no such job. ``offers`` is the room each usable host has now,
    ``pending`` the ``(host, need, seconds)`` of launches without a lease yet,
    ``launched`` the ``(job_id, attempt)`` of this tick's launches, and
    ``busy`` the hosts that take no plan. ``gone`` are the ``(job_id, attempt)``
    that left the queue: their plans end even when the scan was not complete.
    """
    for table in TABLES:
        db.execute(table)
    db.executemany("INSERT OR IGNORE INTO vm_room_backlog VALUES (?,?)", [(place, now) for place in blocked])
    since = dict(db.execute("SELECT place, since FROM vm_room_backlog"))
    if complete:
        db.executemany("DELETE FROM vm_room_backlog WHERE place=?", [(place,) for place in since if place not in blocked])
    # A plan has served its job once that job's VM registered on the planned host. A worker can still decline
    # a lease before that, and the job then needs the same room again.
    if _has(db, "vm_registration_attempts"):
        db.execute(f"""UPDATE vm_room_windows SET until=? WHERE host IN (SELECT host FROM vm_room_plans p WHERE EXISTS
            ({LEASED} AND l.host=p.host AND l.resource_id IN (SELECT resource_id FROM vm_registration_attempts)))""", (now,))
    starting = {row[0]: row[1:] for row in db.execute(f"""SELECT * FROM vm_room_plans p WHERE until > ? AND EXISTS
        ({LEASED} AND l.host=p.host)""", (now,))}
    # A plan holds its host between two ticks too, however far apart they are.
    db.execute("""UPDATE vm_room_windows SET seen=min(until, ?)
        WHERE host IN (SELECT host FROM vm_room_plans)""", (now,))
    db.execute("DELETE FROM vm_room_windows WHERE seen <= ?", (now - rules.rest_seconds,))
    windows = dict(db.execute("SELECT host, until FROM vm_room_windows"))
    starting = {host: row for host, row in starting.items() if now < windows.get(host, 0)}
    room = load(db, now, planning=True)
    offers = dict(offers)
    for host, need, seconds in pending:
        if host in offers:
            offers[host] = _add(offers[host], need, -1)
            room.ends.setdefault(host, []).append((now + seconds, need))

    def key(job):
        return job["repo"], job["job_id"], job["attempt"]

    old = {key(plan): (host, plan) for host, plan in room.plans.items()}
    planned_places = {plan["place"] for plan in room.plans.values()}

    def stands(host):
        return host in offers and host not in busy

    # A launched job has no lease until its executor reserves one, so its plan stands until then.
    plans = {host: plan for host, plan in room.plans.items()
             if (plan["job_id"], plan["attempt"]) in launched and stands(host)}
    if not complete:
        # The scan did not reach these jobs: their plans stand while they still can.
        met = {key(job) for jobs in blocked.values() for job, *_ in jobs}
        plans |= {host: plan for host, plan in room.plans.items() if key(plan) not in met and stands(host)
                  and (plan["job_id"], plan["attempt"]) not in gone}

    def times_for(need, hosts):
        """When each of these hosts should have the room, of those that have it in time."""
        found = {host: soonest(need, offers[host], room.ends.get(host, []), now) for host in hosts if stands(host)}
        return {host: ready[1] for host, ready in found.items() if ready and ready[1] <= now + rules.max_seconds}

    ready = {place for place in blocked if place in planned_places or now - since.get(place, now) >= rules.after_seconds}
    usable = {place: {host for job, need, hosts in blocked[place] for host in times_for(need, hosts)} for place in ready}

    def plan_for(place, job, need, hosts):
        """Plan the host that should have room for this job soonest; whether one has it in time."""
        kept_host, kept = old.get(key(job), (None, None))
        # Jobs that few hosts can hold have the first call on those: the others can be planned elsewhere, and
        # still start there whenever it is not planned.
        scarce = {host for other, names in usable.items() if other != place
                  and len(names) < len(usable.get(place, ())) for host in names} - {kept_host}
        times = {host: when for host, when in times_for(need, hosts).items()
                 if host not in plans and host not in starting and host not in scarce
                 and now < windows.get(host, now + 1)}
        if not times:
            return False
        host = kept_host if kept_host in times else min(times, key=lambda name: (times[name], name))
        plans[host] = {"place": place, "repo": job["repo"], "job_id": job["job_id"], "attempt": job["attempt"],
                       "need": tuple(need),
                       "starts": min(kept["starts"], times[host]) if host == kept_host else times[host],
                       # Whatever ends a plan, the next one on that host within ``rest_seconds`` keeps its end.
                       "until": windows.get(host, now + rules.max_seconds)}
        return True

    def spare():
        return len(plans) + len(starting) < rules.max_hosts

    # Plans in force go first: an older job that arrives does not take the room another one has waited for.
    queues = {}
    for place, jobs in blocked.items():
        for job, need, hosts in jobs:
            if key(job) in old and spare():
                plan_for(place, job, need, hosts)
        if place in ready:
            queues[place] = [item for item in jobs if key(item[0]) not in old]
    # Then the place with the fewest plans, so that a long queue of one kind leaves the others theirs, and of
    # those the one with the oldest job. A job that fits nowhere in time leaves its turn to the next one there.
    while spare() and any(queues.values()):
        held = [plan["place"] for plan in plans.values()] + [row[0] for row in starting.values()]
        place = min((place for place, jobs in queues.items() if jobs), key=held.count)
        while queues[place] and not plan_for(place, *queues[place].pop(0)):
            pass
    db.execute("DELETE FROM vm_room_plans")
    db.executemany("INSERT INTO vm_room_plans VALUES (?,?,?,?,?,?,?,?,?,?)", [
        (host, plan["place"], plan["repo"], plan["job_id"], plan["attempt"], *plan["need"], plan["starts"], plan["until"])
        for host, plan in plans.items()] + [(host, *row) for host, row in starting.items()])
    db.executemany("INSERT INTO vm_room_windows VALUES (?,?,?) ON CONFLICT (host) DO UPDATE SET seen=excluded.seen",
                   [(host, plan["until"], now) for host, plan in plans.items()]
                   + [(host, row[-1], now) for host, row in starting.items()])
    return plans
