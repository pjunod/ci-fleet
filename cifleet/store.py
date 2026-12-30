"""Bounded SQLite history: task placement, durations, pool load, usage, audit.

Forgejo keeps no ready time, no placement and no resource usage, so the
collector records them. Every table is bounded by constants below; nothing
here grows per commit without a cap.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import pathlib
import sqlite3
import statistics
import threading
import time

from .operations_store import OperationsStore, check_schema
from .action_delivery import ActionDelivery
from .capacity import CapacityStore
from .devices import DeviceRegistry
from .access import AccessLedger, ensure_schema as ensure_access_schema
from .claims import ClaimsLedger, ensure_schema as ensure_claims_schema
from .controller import Controller, ensure_schema as ensure_controller_schema

TASK_DAYS = 90
POOL_DAYS = 30
FINE_SECONDS = 24 * 3600  # 5 s usage samples kept this long
COARSE_DAYS = 30  # then one row per minute
ROWS_PER_SERIES = FINE_SECONDS // 5 + COARSE_DAYS * 24 * 60  # hard cap per (scope, key)
AUDIT_ROWS = 10_000
# Retention's share of the store lock at a time: agents give up on a report after 5 s.
DOWNSAMPLE_MINUTES = 5
RETENTION_ROWS = 1000
RETENTION_PAUSE = 0.01  # seconds between its transactions
FINISHED = {"success", "failure", "cancelled", "skipped"}
FINISHED_WINDOW = 1800
FINISHED_PAGE_SIZE = 25
FINISHED_MAX_PAGE_SIZE = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  task_id INTEGER PRIMARY KEY, job_id INTEGER, run_id INTEGER, run_index INTEGER,
  workflow TEXT, pr TEXT, name TEXT, runs_on TEXT, status TEXT,
  runner TEXT, runner_uuid TEXT, created INTEGER, started INTEGER, stopped INTEGER, ready INTEGER, repo TEXT);
CREATE INDEX IF NOT EXISTS tasks_name ON tasks(name, stopped);
CREATE INDEX IF NOT EXISTS tasks_stopped ON tasks(stopped);
CREATE TABLE IF NOT EXISTS completed_tasks (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL UNIQUE, stopped INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS completed_order ON completed_tasks(stopped DESC, task_id DESC);
CREATE TABLE IF NOT EXISTS scheduler_placements (
  repo TEXT NOT NULL, repo_id INTEGER NOT NULL, run_id INTEGER NOT NULL, job_id INTEGER NOT NULL,
  attempt INTEGER NOT NULL, host TEXT NOT NULL, updated INTEGER NOT NULL,
  PRIMARY KEY (repo,repo_id,run_id,job_id,attempt)
);
CREATE TABLE IF NOT EXISTS pool_minutes (
  pool TEXT, minute INTEGER, online INTEGER, busy INTEGER, waiting INTEGER, max_wait INTEGER,
  PRIMARY KEY (pool, minute));
CREATE TABLE IF NOT EXISTS host_minutes (
  host TEXT, minute INTEGER, slots INTEGER, busy INTEGER,
  PRIMARY KEY (host, minute));
CREATE TABLE IF NOT EXISTS usage (
  scope TEXT, key TEXT, ts INTEGER, cpu REAL, mem REAL, extra TEXT, minute INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS usage_series ON usage(scope, key, ts);
CREATE INDEX IF NOT EXISTS usage_age ON usage(minute, ts);
CREATE TABLE IF NOT EXISTS audit (
  ts INTEGER, actor TEXT, action TEXT, target TEXT, reason TEXT, result TEXT);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS failures (
  task_id INTEGER PRIMARY KEY, job_id INTEGER, repo TEXT, run_index INTEGER, name TEXT, runner TEXT,
  stopped INTEGER NOT NULL, cause TEXT NOT NULL, side TEXT NOT NULL, step TEXT, line TEXT, classified INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS failures_stopped ON failures(stopped);
CREATE TABLE IF NOT EXISTS repaired_runs (run_id INTEGER PRIMARY KEY, bounded INTEGER, checked INTEGER);
"""
# Task columns in table order; `repo` came last (2026-11-02, org-wide runners), then
# `stop_exact` (2026-11-11), so a database from before either gains it in place.
TASK_COLUMNS = ("task_id", "job_id", "run_id", "run_index", "workflow", "pr", "name", "runs_on", "status",
                "runner", "runner_uuid", "created", "started", "stopped", "ready", "repo", "stop_exact", "repo_id", "attempt")
# Forgejo's task API has no stop time; `updated_at` stands in for one, and the forge
# touches old task rows long after they stopped (nightly at 00:00 UTC on the lab forge,
# measured 2026-11-11: a run that stopped 03:13 had its tasks updated two days later).
# So `stopped` only ever moves earlier, and `stop_exact` marks a stop the collector saw
# happen (the job was running at one poll and finished at the next).
FAILURE_COLUMNS = ("task_id", "job_id", "repo", "run_index", "name", "runner", "stopped",
                   "cause", "side", "step", "line", "classified")
FAILURE_ROWS = 20000  # one read of the ledger; a 90-day window on the lab forge is well under it
DURATION_EXACT_MIN = 5  # a job with this many measured stops is timed from those alone


class Store:
    def __init__(self, path: str, *, operations_limits=None):
        self.path = None if str(path) == ":memory:" else path
        self.clock = time.time  # the wall clock audit rows are stamped from
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        try:
            check_schema(self.db)
            self._initialize(operations_limits)
        except BaseException:
            self.db.close()
            raise

    def _initialize(self, operations_limits):
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        ensure_claims_schema(self.db)
        ensure_controller_schema(self.db)
        ensure_access_schema(self.db)
        columns = [row[1] for row in self.db.execute("PRAGMA table_info(tasks)")]
        if "repo" not in columns:
            self.db.execute("ALTER TABLE tasks ADD COLUMN repo TEXT")
        if "stop_exact" not in columns:
            self.db.execute("ALTER TABLE tasks ADD COLUMN stop_exact INTEGER")
        for column in ("repo_id", "attempt"):
            if column not in columns:
                self.db.execute(f"ALTER TABLE tasks ADD COLUMN {column} INTEGER")
        if "bounded" not in [row[1] for row in self.db.execute("PRAGMA table_info(repaired_runs)")]:
            # #16's table said only "looked at", not whether the run's stop bounded anything:
            # start the repair over (it is idempotent, MIN only lowers).
            self.db.execute("DROP TABLE repaired_runs")
            self.db.execute("CREATE TABLE repaired_runs (run_id INTEGER PRIMARY KEY, bounded INTEGER, checked INTEGER)")
        # After the column exists: a database from before 2026-11-02 has no `repo` until the line above.
        self.db.execute("CREATE INDEX IF NOT EXISTS tasks_pr ON tasks(repo, pr, run_id)")
        self.db.execute(
            "INSERT INTO completed_tasks(task_id, stopped) SELECT t.task_id, t.stopped FROM tasks t "
            "LEFT JOIN completed_tasks c ON c.task_id=t.task_id WHERE c.task_id IS NULL "
            "AND t.stopped IS NOT NULL AND t.status IN ('success','failure','cancelled','skipped') "
            "ORDER BY t.stopped, t.task_id")
        self.db.create_function("finished_search", 7, _finished_search, deterministic=True)
        self.lock = threading.Lock()
        self.operations = OperationsStore(self.db, self.lock, limits=operations_limits)
        self.delivery = ActionDelivery(self.operations, self.path)
        self.capacity = CapacityStore(self.operations)
        self.claims = ClaimsLedger(self.operations)
        self.controller = Controller(self.operations, self.claims)
        self.access = AccessLedger(self.operations)
        self.devices = DeviceRegistry(self.operations)  # push registrations (cifleet/devices.py)
        self.operations_maintenance_error = None

    def close(self) -> None:
        self.delivery.close()
        self.db.close()

    def _x(self, sql: str, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def begin_operations_session(self, boot_id, now=0):
        return self.operations.begin_session(boot_id, now)

    def reconcile_operations(self, envelope, observations=()):
        return self.operations.reconcile(envelope, observations)

    def operations_view(self, limit=50):
        return self.operations.view(limit)

    # -- meta ------------------------------------------------------------------
    def meta(self, key: str, default=None, *, max_bytes: int | None = None):
        if max_bytes is None:
            rows = self._x("SELECT value FROM meta WHERE key=?", (key,))
        else:
            rows = self._x("SELECT value FROM meta WHERE key=? AND length(CAST(value AS BLOB))<=?",
                           (key, max_bytes))
        return json.loads(rows[0][0]) if rows else default

    def set_meta(self, key: str, value, *, clear_key: str | None = None) -> None:
        if clear_key is None:
            self._x("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(value)))
        else:
            self._x("INSERT OR REPLACE INTO meta VALUES (?,?), (?, 'null')",
                    (key, json.dumps(value), clear_key))

    def fence_meta(self, key: str, owner: str) -> None:
        """Write a sticky fence without reading or replacing another owner's fence."""
        with self.lock:
            self.db.execute(
                "INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
                " WHERE meta.value='null'", (key, json.dumps(owner)))

    # -- tasks -----------------------------------------------------------------
    def adopt_repo(self, repo: str) -> int:
        """Give rows recorded before tasks carried a repository to `repo` (they were all its)."""
        with self.lock:
            return self.db.execute("UPDATE tasks SET repo=? WHERE repo IS NULL", (repo,)).rowcount

    def upsert_task(self, task: dict) -> None:
        """Insert or fill a task row; known values are never overwritten by None.

        `stopped` keeps the earliest stop seen (a later one is the forge touching the
        row, not the job stopping), and `stop_exact`, once set, stays set.
        """
        columns = TASK_COLUMNS
        values = [task.get(column) for column in columns]
        if isinstance(values[7], (list, tuple)):
            values[7] = json.dumps(list(values[7]))
        special = {
            "stopped": "stopped=CASE WHEN excluded.stopped IS NULL THEN stopped WHEN stopped IS NULL "
                       "THEN excluded.stopped ELSE MIN(stopped, excluded.stopped) END",
            "stop_exact": "stop_exact=MAX(COALESCE(stop_exact, 0), COALESCE(excluded.stop_exact, 0))",
        }
        updates = ", ".join(special.get(c, f"{c}=COALESCE(excluded.{c}, {c})") for c in columns[1:])
        with self.lock:
            self.db.execute(f"INSERT INTO tasks ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))}) "
                            f"ON CONFLICT(task_id) DO UPDATE SET {updates}", values)
            # First observed completion is a stable paging membership/order.
            # Running rows already exist, so task ids cannot freeze arrivals.
            self.db.execute(
                "INSERT OR IGNORE INTO completed_tasks(task_id, stopped) SELECT task_id, stopped FROM tasks "
                "WHERE task_id=? AND stopped IS NOT NULL AND status IN ('success','failure','cancelled','skipped') "
                "AND NOT EXISTS (SELECT 1 FROM completed_tasks c WHERE c.task_id=tasks.task_id)",
                (task["task_id"],))

    def task(self, task_id: int) -> dict | None:
        rows = self._x("SELECT * FROM tasks WHERE task_id=?", (task_id,))
        return self._task_row(rows[0]) if rows else None

    def _task_row(self, row) -> dict:
        record = dict(zip(TASK_COLUMNS, row))
        record["runs_on"] = json.loads(record["runs_on"]) if record["runs_on"] else []
        return record

    def tasks_since(self, since: int, limit: int = 500) -> list[dict]:
        rows = self._x("SELECT * FROM tasks WHERE stopped >= ? ORDER BY stopped DESC LIMIT ?", (since, limit))
        return [self._task_row(row) for row in rows]

    # -- failure ledger ---------------------------------------------------------
    def unclassified_failures(self, since: int, limit: int, skip=()) -> list[dict]:
        """Failed tasks linked to a job that the ledger has no cause for yet, newest first.

        `skip` holds the task ids whose log is not to be asked for yet, so a log that
        cannot be read does not take a place from one that can.
        """
        skip = list(skip)[:900]
        marks = ",".join("?" * len(skip))
        rows = self._x("SELECT * FROM tasks WHERE status='failure' AND job_id IS NOT NULL AND stopped >= ? "
                       f"AND task_id NOT IN (SELECT task_id FROM failures) AND task_id NOT IN ({marks}) "
                       "ORDER BY stopped DESC, task_id DESC LIMIT ?", (since, *skip, limit))
        return [self._task_row(row) for row in rows]

    def failures_pending(self, since: int, repo: str | None = None) -> int:
        """Failed jobs the ledger will still read: the same rows `unclassified_failures` offers."""
        where, args = "", [since]
        if repo:
            where, args = " AND repo = ?", args + [repo]
        return self._x("SELECT COUNT(*) FROM tasks WHERE status='failure' AND job_id IS NOT NULL AND stopped >= ?"
                       f"{where} AND task_id NOT IN (SELECT task_id FROM failures)", args)[0][0]

    def failures_oldest(self) -> int | None:
        return self._x("SELECT MIN(stopped) FROM failures")[0][0]

    def record_failure(self, row: dict) -> None:
        values = [row.get(column) for column in FAILURE_COLUMNS]
        with self.lock:
            self.db.execute(f"INSERT OR REPLACE INTO failures ({', '.join(FAILURE_COLUMNS)}) "
                            f"VALUES ({', '.join('?' * len(FAILURE_COLUMNS))})", values)

    def failures_since(self, since: int, repo: str | None = None, limit: int = FAILURE_ROWS) -> list[dict]:
        """Ledger rows that stopped at or after `since`, newest first, bounded."""
        where, args = "stopped >= ?", [since]
        if repo:
            where, args = where + " AND repo = ?", args + [repo]
        rows = self._x(f"SELECT {', '.join(FAILURE_COLUMNS)} FROM failures WHERE {where} "
                       "ORDER BY stopped DESC, task_id DESC LIMIT ?", (*args, limit))
        return [dict(zip(FAILURE_COLUMNS, row)) for row in rows]

    def finished_outcomes(self, since: int, until: int, repo: str | None = None) -> tuple[list[tuple], int | None]:
        """((stopped, status, started, ready, stop_exact, repo, name) of every job that finished in
        [since, until], the oldest finish on record).

        A 90-day window is every task there is, so a file store reads it on a connection of its own:
        WAL lets it run beside the poll's writes, and it never holds the store lock."""
        where = "status IN ('success','failure','cancelled','skipped')"
        sql = ("SELECT stopped, status, started, ready, stop_exact, repo, name FROM tasks "
               f"WHERE stopped >= ? AND stopped <= ? AND {where}")
        args = [since, until]
        if repo:
            sql, args = sql + " AND repo = ?", args + [repo]
        oldest = f"SELECT stopped FROM tasks WHERE stopped IS NOT NULL AND {where} ORDER BY stopped LIMIT 1"
        rows, first = self._read_aside((sql, args), (oldest, ()))
        return rows, first[0][0] if first else None

    def waiting_minutes(self, since: int, until: int) -> list[tuple[int, int]]:
        """(minute, jobs waiting over every pool) of each sampled minute in [since, until], read as finished_outcomes is."""
        return self._read_aside(("SELECT minute, SUM(waiting) FROM pool_minutes WHERE minute >= ? AND minute <= ? "
                                 "GROUP BY minute ORDER BY minute", (-(-since // 60), until // 60)))[0]

    def _read_aside(self, *queries) -> list[list[tuple]]:
        """Each (sql, args) read's rows, without the store lock where the store is a file (see finished_outcomes)."""
        if self.path is None:
            return [self._x(sql, args) for sql, args in queries]
        uri = pathlib.Path(self.path).absolute().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
            return [db.execute(sql, args).fetchall() for sql, args in queries]

    def tasks_on_runners(self, names: list[str], statuses: tuple[str, ...], limit: int = 500) -> list[dict]:
        """Tasks with these statuses that ran on these runner registrations, newest first (an overflow VM's
        failed jobs, by its runner name)."""
        names = list(names)[:500]
        if not names or not statuses:
            return []
        marks, states = ",".join("?" * len(names)), ",".join("?" * len(statuses))
        rows = self._x(f"SELECT * FROM tasks WHERE runner IN ({marks}) AND status IN ({states}) "
                       "ORDER BY started DESC LIMIT ?", (*names, *statuses, limit))
        return [self._task_row(row) for row in rows]

    def finished_page(self, now: int, *, limit: int = FINISHED_PAGE_SIZE, cursor: str = "",
                      text: str = "", runner_names: dict | None = None, history: bool = False,
                      host: str = "", host_of=None, canonical_host=None) -> dict:
        """Bounded keyset page of the recent window, frozen against new completions."""
        if type(limit) is not int or not 1 <= limit <= FINISHED_MAX_PAGE_SIZE:
            raise ValueError("limit must be between 1 and 100")
        if not isinstance(text, str) or len(text) > 256:
            raise ValueError("finished filter must be at most 256 characters")
        if host and canonical_host:
            host = canonical_host(host)
        query = " ".join(text.lower().split())
        window = TASK_DAYS * 86400 if history else FINISHED_WINDOW
        query_key = query if not host else query + "\n" + host
        page = _finished_cursor(cursor, query_key, window) if cursor else None
        with self.lock:
            if page is None:
                seq = self.db.execute("SELECT COALESCE(MAX(seq),0) FROM completed_tasks").fetchone()[0]
                page = {"v": 1, "since": max(0, now - window), "until": now,
                        "seq": seq, "after": None, "q": query_key}
            clauses = ["c.seq<=?", "c.stopped>=?", "c.stopped<=?",
                       "t.status IN ('success','failure','cancelled','skipped')"]
            args = [page["seq"], page["since"], page["until"]]
            join = (" LEFT JOIN scheduler_placements p ON p.repo=t.repo AND p.repo_id=t.repo_id "
                    "AND p.run_id=t.run_id AND p.job_id=t.job_id AND p.attempt=t.attempt") if history else ""
            host_column = "p.host" if history else "NULL"
            if host:
                def resolved_host(placement, runner, runner_uuid):
                    name = runner or (runner_names or {}).get(runner_uuid) or ""
                    matched = placement or (host_of(name) if host_of else name)
                    return canonical_host(matched) if canonical_host else matched
                self.db.create_function("finished_host", 3, resolved_host, deterministic=True)
                clauses.append(f"finished_host({host_column},t.runner,t.runner_uuid)=?")
                args.append(host)
            for term in query.split():
                clause = "instr(finished_search(t.repo,t.name,t.pr,t.run_index,t.workflow,t.runner,t.runs_on),?)>0"
                if history:
                    clause = "(" + clause + " OR instr(lower(COALESCE(p.host,'')),?)>0)"
                matches = [uuid for uuid, name in (runner_names or {}).items() if term in name.lower()]
                args.extend([term,term] if history else [term])
                if matches:
                    clause = "(" + clause + " OR (COALESCE(t.runner,'')='' AND t.runner_uuid IN (" + ",".join("?" for _ in matches) + ")))"
                    args.extend(matches)
                clauses.append(clause)
            base = " FROM completed_tasks c JOIN tasks t ON t.task_id=c.task_id" + join + " WHERE " + " AND ".join(clauses)
            total = self.db.execute("SELECT COUNT(*)" + base, args).fetchone()[0]
            offset = 0
            after = page["after"]
            if after is not None:
                offset = self.db.execute("SELECT COUNT(*)" + base + " AND (c.stopped,c.task_id)>=(?,?)",
                                         [*args, *after]).fetchone()[0]
                base += " AND (c.stopped,c.task_id)<(?,?)"
                args.extend(after)
            rows = self.db.execute(f"SELECT t.*,{host_column},c.stopped" + base +
                                   " ORDER BY c.stopped DESC,c.task_id DESC LIMIT ?", [*args, limit + 1]).fetchall()
        visible = rows[:limit]
        next_page = dict(page, after=[visible[-1][-1], visible[-1][0]]) if len(rows) > limit else None
        return {"items": [self._task_row(row[:-2]) | ({"host": row[-2]} if row[-2] else {}) for row in visible], "limit": limit, "total": total,
                "start": offset + 1 if visible else 0, "end": offset + len(visible) if visible else 0,
                "since": page["since"], "until": page["until"], "cursor": _encode_finished_cursor(page),
                "next_cursor": _encode_finished_cursor(next_page) if next_page else None}

    def suspect_runs(self, since: int, limit: int, now: int | None = None) -> list[tuple[str, int]]:
        """(repo, run id) of runs with a task whose recorded stop may be the forge's later
        touch: not measured, over an hour after its start, and not yet bounded by its run.
        A run found unfinished is asked again an hour later; a run that is gone, never."""
        retry = (now if now is not None else since + 30 * 86400) - 3600
        return self._x("SELECT DISTINCT repo, run_id FROM tasks WHERE COALESCE(stop_exact, 0)=0 AND run_id IS NOT NULL "
                       "AND repo IS NOT NULL AND started IS NOT NULL AND stopped >= ? AND stopped - started > 3600 "
                       "AND run_id NOT IN (SELECT run_id FROM repaired_runs WHERE bounded != 0 OR checked > ?) "
                       "ORDER BY run_id DESC LIMIT ?", (since, retry, limit))

    def clamp_run(self, run_id: int, stopped: int | None, now: int = 0, *, gone: bool = False) -> None:
        """No task stops after its run: bound every task of the run by the run's stop.

        Records the outcome: bounded (1: its tasks are duration evidence again), not
        finished yet (0: asked again later), or gone (-1: never evidence, never asked)."""
        with self.lock:
            if stopped:
                self.db.execute("UPDATE tasks SET stopped=MIN(stopped, ?) WHERE run_id=? AND stopped IS NOT NULL",
                                (stopped, run_id))
            self.db.execute("INSERT OR REPLACE INTO repaired_runs(run_id, bounded, checked) VALUES (?, ?, ?)",
                            (run_id, 1 if stopped else -1 if gone else 0, now))

    def pr_runs(self, repo: str, pr: str, limit: int = 12) -> list[dict]:
        """The runs recorded for one PR (`pr` is the run's prettyref, `#1340`), newest first,
        each with its tasks' statuses in job order and its first start and last stop."""
        runs = self._x("SELECT DISTINCT run_id FROM tasks WHERE repo=? AND pr=? ORDER BY run_id DESC LIMIT ?",
                       (repo, pr, limit))
        out = []
        for (run_id,) in runs:
            latest: dict = {}  # a re-run job has a task per attempt: the newest attempt is the job's result
            for row in self._x("SELECT * FROM tasks WHERE run_id=? ORDER BY job_id, task_id", (run_id,)):
                record = self._task_row(row)
                latest[record["job_id"]] = record
            rows = list(latest.values())
            starts = [row["started"] for row in rows if row.get("started")]
            stops = [row["stopped"] for row in rows if row.get("stopped")]
            first = rows[0] if rows else {}
            out.append({"run_id": run_id, "run_index": first.get("run_index"), "workflow": first.get("workflow"),
                        "started": min(starts) if starts else None, "stopped": max(stops) if stops else None,
                        "jobs": [{"name": row["name"], "status": row["status"], "task_id": row["task_id"]}
                                 for row in rows]})
        return out

    def recent_runs_of(self, name: str, limit: int = 10, repo: str | None = None) -> list[dict]:
        """The last successful runs of a job; of that repository's job when `repo` is given."""
        rows = self._x("SELECT * FROM tasks WHERE name=? AND (? IS NULL OR repo=?) AND status='success' "
                       "AND stopped IS NOT NULL ORDER BY stopped DESC LIMIT ?", (name, repo, repo, limit))
        return [self._task_row(row) for row in rows]

    def reopen_live_placement(self, task_id: int) -> None:
        """Reverse a legacy missing-log marker for an observed running task."""
        self._x("UPDATE tasks SET runner_uuid=NULL WHERE task_id=? AND runner_uuid='' AND runner IS NULL",
                (task_id,))

    def unplaced(self, limit: int) -> list[dict]:
        rows = self._x("SELECT * FROM tasks WHERE runner IS NULL AND runner_uuid IS NULL AND job_id IS NOT NULL "
                       "AND status IN ('success','failure','cancelled') "
                       "ORDER BY task_id DESC LIMIT ?", (limit,))
        return [self._task_row(row) for row in rows]

    def durations(self, since: int) -> dict[tuple, dict]:
        """p50/p95 run time per (repository, job name) over successful, really-run tasks.

        Keyed by repository too: two repositories' `build` jobs are different jobs.
        """
        # A stop neither measured nor bounded by its run, over an hour after the start, is
        # most likely the forge's later touch (suspect_runs): it is not evidence until the
        # repair has bounded it, so one night's touches cannot make every job a day long.
        rows = self._x("SELECT repo, name, stopped - started, COALESCE(stop_exact, 0) FROM tasks "
                       "WHERE status='success' AND started IS NOT NULL AND stopped >= ? AND stopped > started "
                       "AND (COALESCE(stop_exact, 0)=1 OR stopped - started <= 3600 "
                       "OR run_id IN (SELECT run_id FROM repaired_runs WHERE bounded=1))", (since,))
        grouped: dict[tuple, list[int]] = {}
        exact: dict[tuple, list[int]] = {}
        for repo, name, seconds, measured in rows:
            grouped.setdefault((repo, name), []).append(seconds)
            if measured:
                exact.setdefault((repo, name), []).append(seconds)
        # Measured stops once there are enough: older rows' stops may be the forge's later touch.
        return {key: _percentiles(exact[key] if len(exact.get(key, ())) >= DURATION_EXACT_MIN else values)
                for key, values in grouped.items()}

    def waits_by_pool(self, since: int, pool_of) -> dict[str, dict]:
        rows = self._x("SELECT runs_on, started - ready FROM tasks WHERE ready IS NOT NULL AND started IS NOT NULL "
                       "AND status != 'skipped' AND started >= ?", (since,))
        grouped: dict[str, list[int]] = {}
        for runs_on, seconds in rows:
            grouped.setdefault(pool_of(json.loads(runs_on or "[]")), []).append(max(0, seconds))
        return {pool: _percentiles(values) for pool, values in grouped.items()}

    # -- pools -----------------------------------------------------------------
    def record_pools(self, minute: int, pools: list[dict]) -> None:
        for pool in pools:
            if not pool.get("requested") and not pool.get("waiting"):
                continue
            self._x("INSERT INTO pool_minutes VALUES (?,?,?,?,?,?) ON CONFLICT(pool, minute) DO UPDATE SET "
                    "online=MIN(online, excluded.online), busy=MAX(busy, excluded.busy), "
                    "waiting=MAX(waiting, excluded.waiting), max_wait=MAX(max_wait, excluded.max_wait)",
                    (pool["name"], minute, pool.get("online_slots", pool["online"]),
                     pool.get("busy_slots", pool["busy"]), pool["waiting"], pool["oldest_wait"]))

    def record_hosts(self, minute: int, runners: list[dict]) -> None:
        """One sample per host: the job slots its usable runners offer and how many are busy.

        A runner counts while it is online and not paused; a host with no usable runner is recorded with no
        slots, so its hours read as offering nothing rather than as idle. Within a minute the worst is kept."""
        hosts: dict[str, list[int]] = {}
        for runner in runners:
            host = runner.get("alias") or runner.get("host")
            if not host:
                continue
            entry = hosts.setdefault(host, [0, 0])
            if runner.get("online") and not runner.get("paused"):
                slots = int(runner.get("capacity") or 1)
                entry[0] += slots
                entry[1] += min(slots, int(runner.get("busy") or 0))
        for host, (slots, busy) in hosts.items():
            self._x("INSERT INTO host_minutes VALUES (?,?,?,?) ON CONFLICT(host, minute) DO UPDATE SET "
                    "slots=MIN(slots, excluded.slots), busy=MAX(busy, excluded.busy)", (host, minute, slots, busy))

    def host_hours(self, since: int) -> dict[str, list[dict]]:
        """Host -> per hour: the share of offered slots busy (None when it offered none), and the minutes
        every slot was busy."""
        rows = self._x("SELECT host, minute / 60 AS hour, AVG(CASE WHEN slots > 0 THEN 1.0 * MIN(busy, slots) / slots END), "
                       "SUM(CASE WHEN slots > 0 AND busy >= slots THEN 1 ELSE 0 END), COUNT(*) FROM host_minutes "
                       "WHERE minute >= ? GROUP BY host, hour ORDER BY hour", (since // 60,))
        out: dict[str, list[dict]] = {}
        for host, hour, busy, full, sampled in rows:
            out.setdefault(host, []).append({"hour": hour * 3600, "busy": None if busy is None else round(busy, 3),
                                             "full_minutes": full, "sampled_minutes": sampled})
        return out

    def pool_hours(self, since: int) -> dict[str, list[dict]]:
        rows = self._x("SELECT pool, minute / 60 AS hour, AVG(CASE WHEN online > 0 THEN 1.0 * busy / online END), "
                       "MAX(max_wait), MAX(waiting) FROM pool_minutes WHERE minute >= ? GROUP BY pool, hour "
                       "ORDER BY hour", (since // 60,))
        out: dict[str, list[dict]] = {}
        for pool, hour, busy, max_wait, waiting in rows:
            out.setdefault(pool, []).append({"hour": hour * 3600, "busy": round(busy or 0, 3),
                                             "max_wait": max_wait or 0, "waiting": waiting or 0})
        return out

    # -- usage samples ---------------------------------------------------------
    def record_usage(self, scope: str, key: str, ts: int, cpu: float | None, mem: float | None, extra=None) -> None:
        self._x("INSERT INTO usage (scope, key, ts, cpu, mem, extra) VALUES (?,?,?,?,?,?)",
                (scope, key, ts, cpu, mem, json.dumps(extra) if extra is not None else None))

    def series(self, scope: str, key: str, since: int = 0) -> list[dict]:
        rows = self._x("SELECT ts, cpu, mem, extra FROM usage WHERE scope=? AND key=? AND ts >= ? ORDER BY ts",
                       (scope, key, since))
        return [{"ts": ts, "cpu": cpu, "mem": mem, **(json.loads(extra) if extra else {})} for ts, cpu, mem, extra in rows]

    # -- audit -----------------------------------------------------------------
    def audit(self, actor: str, action: str, target: str, reason: str, result: str) -> None:
        self._x("INSERT INTO audit VALUES (?,?,?,?,?,?)", (int(self.clock()), actor, action, target, reason, result))

    def audit_log(self, limit: int = 100) -> list[dict]:
        rows = self._x("SELECT * FROM audit ORDER BY ts DESC LIMIT ?", (limit,))
        return [dict(zip(("ts", "actor", "action", "target", "reason", "result"), row)) for row in rows]

    # -- bounds ----------------------------------------------------------------
    def maintain(self, now: int) -> None:
        """Downsample, then enforce every retention bound. Runs hourly."""
        try:
            self.operations.maintain(now)
            self.operations_maintenance_error = None
        except Exception as error:
            # A failed operations component cannot disable legacy retention.
            self.operations_maintenance_error = type(error).__name__
        # Every agent report waits for the store lock, so each step below is a short transaction of its own.
        cutoff = (now - FINE_SECONDS) // 60 * 60  # whole minutes: a minute row is written once
        while self._downsample(cutoff):
            time.sleep(RETENTION_PAUSE)
        old = "FROM usage WHERE minute = 1 AND ts < ?"  # the raw samples this old are minute rows by now
        while self._retain(f"DELETE FROM usage WHERE rowid IN (SELECT rowid {old} LIMIT ?)",
                           (now - COARSE_DAYS * 86400, RETENTION_ROWS)) == RETENTION_ROWS:
            pass
        minute, day = (now - POOL_DAYS * 86400) // 60, now - TASK_DAYS * 86400
        self._retain("DELETE FROM pool_minutes WHERE minute < ?", (minute,))
        self._retain("DELETE FROM host_minutes WHERE minute < ?", (minute,))
        self._retain("DELETE FROM tasks WHERE COALESCE(stopped, created, 0) < ? AND stopped IS NOT NULL", (day,))
        self._retain("DELETE FROM completed_tasks WHERE task_id NOT IN (SELECT task_id FROM tasks)")
        self._retain("DELETE FROM failures WHERE stopped < ?", (day,))
        self._retain("DELETE FROM audit WHERE rowid NOT IN (SELECT rowid FROM audit ORDER BY ts DESC LIMIT ?)",
                     (AUDIT_ROWS,))
        crowded, = self._read_aside(("SELECT scope, key, COUNT(*) FROM usage GROUP BY scope, key HAVING COUNT(*) > ?",
                                     (ROWS_PER_SERIES,)))
        for scope, key, count in crowded:
            for excess in range(count - ROWS_PER_SERIES, 0, -RETENTION_ROWS):
                self._retain("DELETE FROM usage WHERE rowid IN (SELECT rowid FROM usage WHERE scope=? AND key=? "
                             "ORDER BY ts LIMIT ?)", (scope, key, min(excess, RETENTION_ROWS)))

    def _retain(self, sql: str, args=()) -> int:
        """One retention delete, committed by itself, then room for whoever waits for the lock."""
        with self.lock:
            count = self.db.execute(sql, args).rowcount
        time.sleep(RETENTION_PAUSE)
        return count

    def _downsample(self, cutoff: int) -> bool:
        """Turn the oldest few minutes of raw samples before `cutoff` into minute rows; whether there were any.

        Raw samples older than a day become one row per minute, stamped at the minute they cover and marked as a
        minute row. `mem` is memory.current, which counts reclaimable page cache, so the minute row also keeps the
        largest working set and anonymous memory: job sizing reads those."""
        with self.lock:
            db = self.db
            first = db.execute("SELECT MIN(ts) FROM usage WHERE minute = 0").fetchone()[0]
            if first is None or first >= cutoff:
                return False
            end = min(cutoff, (first // 60 + DOWNSAMPLE_MINUTES) * 60)
            # Enter the rollback context only after this transaction starts.
            db.execute("BEGIN")
            with db:
                db.execute(
                    "INSERT INTO usage (scope, key, ts, cpu, mem, extra, minute) SELECT scope, key, (ts / 60) * 60, "
                    "AVG(cpu), MAX(mem), CASE WHEN MAX(json_extract(extra, '$.working_set')) IS NULL "
                    "AND MAX(json_extract(extra, '$.anon')) IS NULL THEN NULL ELSE json_object("
                    "'working_set', MAX(json_extract(extra, '$.working_set')), 'anon', MAX(json_extract(extra, '$.anon'))) "
                    "END, 1 FROM usage INDEXED BY usage_age WHERE ts < ? AND minute = 0 GROUP BY scope, key, ts / 60",
                    (end,))
                db.execute("DELETE FROM usage WHERE ts < ? AND minute = 0", (end,))
        return True


def _finished_search(repo, name, pr, run_index, workflow, runner, runs_on) -> str:
    labels = json.loads(runs_on) if runs_on else []
    index = str(run_index) if run_index is not None else ""
    return " ".join(str(value or "") for value in
                    (repo, name, pr, "#" + index, "run " + index, workflow, runner, *labels)).lower()


def _encode_finished_cursor(page: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()).decode().rstrip("=")


def _finished_cursor(cursor: str, query: str, window=FINISHED_WINDOW) -> dict:
    try:
        if not isinstance(cursor, str) or len(cursor) > 4096 or not cursor:
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        page = json.loads(raw)
        if not isinstance(page, dict) or set(page) != {"v", "since", "until", "seq", "after", "q"}:
            raise ValueError
        if type(page["v"]) is not int or page["v"] != 1 or page["q"] != query:
            raise ValueError
        if any(type(page[key]) is not int or not 0 <= page[key] <= 2**63 - 1 for key in ("since", "until", "seq")):
            raise ValueError
        if page["since"] != max(0, page["until"] - window):
            raise ValueError
        after = page["after"]
        if after is not None and (not isinstance(after, list) or len(after) != 2
                                  or any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in after)
                                  or not page["since"] <= after[0] <= page["until"]):
            raise ValueError
        return page
    except (ValueError, TypeError, UnicodeError, binascii.Error) as error:
        raise ValueError("invalid finished cursor or changed filter; return to newest") from error


def _percentiles(values: list[int]) -> dict:
    ordered = sorted(values)
    if not ordered:
        return {"n": 0}
    p95 = ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]
    return {"n": len(ordered), "p50": int(statistics.median(ordered)), "p95": int(p95)}
