"""Jobs › Stats: buckets, counts and timing (cifleet/job_stats.py), the store read behind them, and
GET /api/job-stats."""
import datetime
import http.server
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zoneinfo

from cifleet import job_stats
from cifleet.collector import JOB_STATS_SECONDS, JOB_STATS_VIEWS, Collector, make_handler
from cifleet.store import Store

NEW_YORK = zoneinfo.ZoneInfo("America/New_York")


def at(*parts, tz=NEW_YORK):
    return int(datetime.datetime(*parts, tzinfo=tz).timestamp())


NOW = at(2026, 12, 21, 16, 44, 30)


def task(number, stopped, status="success", **more):
    return {"task_id": number, "job_id": number + 100, "run_id": 1, "name": "unit", "repo": "example/alpha",
            "status": status, "ready": stopped - 90, "started": stopped - 60, "stopped": stopped,
            "stop_exact": 1, **more}


class BucketCase(unittest.TestCase):
    def test_a_day_is_the_last_24_clock_hours(self):
        starts = job_stats.bucket_starts(NOW, 1, NEW_YORK)
        self.assertEqual((len(starts), starts[-1], starts[0]), (24, at(2026, 12, 21, 16), at(2026, 12, 20, 17)))

    def test_longer_windows_are_calendar_days_of_the_readers_zone(self):
        starts = job_stats.bucket_starts(NOW, 7, NEW_YORK)
        self.assertEqual((len(starts), starts[-1], starts[0]), (7, at(2026, 12, 21), at(2026, 12, 15)))
        # 22:00 in New York is already the next day in UTC.
        late = at(2026, 12, 21, 22)
        self.assertEqual(job_stats.bucket_starts(late, 7, zoneinfo.ZoneInfo("UTC"))[-1],
                         at(2026, 12, 22, tz=datetime.timezone.utc))

    def test_days_start_at_midnight_across_a_clock_change(self):
        starts = job_stats.bucket_starts(at(2026, 11, 3, 12), 7, NEW_YORK)  # clocks went back on Nov 1
        self.assertEqual(starts, [at(2026, 10, 28 + d) for d in range(4)] + [at(2026, 11, d) for d in (1, 2, 3)])
        self.assertEqual({b - a for a, b in zip(starts, starts[1:])}, {86400, 90000})

    def test_zones_are_iana_names_only(self):
        self.assertEqual(job_stats.zone("America/New_York").key, "America/New_York")
        env = dict(os.environ, PYTHONTZPATH="")  # a host without a zone database still serves UTC
        subprocess.run([sys.executable, "-c", "from cifleet import job_stats as j; j.bucket_starts(0, 7, j.zone('UTC'))"],
                       check=True, env=env, cwd=pathlib.Path(__file__).resolve().parents[1])
        for bad in ("", "Nowhere/Town", "America", "../UTC", "/etc/passwd", "UTC\0", "x" * 65):
            with self.subTest(zone=bad), self.assertRaises(ValueError):
                job_stats.zone(bad)


class SummaryCase(unittest.TestCase):
    def test_every_row_lands_in_one_bucket_and_the_totals_are_their_sum(self):
        rows = [(100, "success", 80, 70, 1, "a/b", "x"), (199, "failure", 150, 149, 1, "a/b", "x"),
                (200, "cancelled", None, None, 0, "a/b", "y"), (350, "skipped", 0, 0, 0, None, None)]
        view = job_stats.summarize(rows, [100, 200, 300])
        self.assertEqual(view["totals"], {"success": 1, "failure": 1, "cancelled": 1, "skipped": 1})
        self.assertEqual([(b["start"], b["success"], b["failure"], b["cancelled"], b["skipped"]) for b in view["buckets"]],
                         [(100, 1, 1, 0, 0), (200, 0, 0, 1, 0), (300, 0, 0, 0, 1)])

    def test_run_time_covers_measured_successes_and_wait_every_started_job(self):
        rows = [(100, "success", 80, 70, 1, "a/b", "x"),
                (100, "success", 10, 5, 0, "a/b", "x"),  # an estimated stop
                (100, "failure", 50, 60, 1, "a/b", "x"),  # started before its recorded ready time: no wait
                (100, "skipped", 90, 10, 1, "a/b", "x")]  # a skipped job waited for nothing
        view = job_stats.summarize(rows, [0])
        self.assertEqual((view["run"], view["wait"]["n"], view["wait"]["p50"]), ({"n": 1, "p50": 20, "p95": 20}, 3, 5))
        self.assertEqual(view["estimated"], 1)
        self.assertEqual(job_stats.summarize([], [0])["run"], {"n": 0})

    def test_the_worst_jobs_are_per_repository_and_only_those_that_failed(self):
        rows = [(1, "failure", 0, 0, 0, "a/b", "x")] * 2 + [(1, "failure", 0, 0, 0, "a/c", "x")] * 3 + \
               [(1, "success", 0, 0, 0, "a/b", "fine")] * 9
        self.assertEqual([(j["repo"], j["name"], j["failure"]) for j in job_stats.summarize(rows, [0])["jobs"]],
                         [("a/c", "x", 3), ("a/b", "x", 2)])
        many = [(1, "failure", 0, 0, 0, "a/b", str(i)) for i in range(job_stats.TOP_JOBS + 3)]
        self.assertEqual(len(job_stats.summarize(many, [0])["jobs"]), job_stats.TOP_JOBS)


class FlowCase(unittest.TestCase):
    def row(self, stopped, status="success"):
        return (stopped, status, stopped - 60, stopped - 90, 1, "a/b", "x")

    def test_rates_are_per_hour_over_the_time_a_piece_lasted(self):
        starts = [NOW - 5400, NOW - 1800]  # the last bucket is half an hour old
        rows = [self.row(NOW - 5000), self.row(NOW - 4000, "failure"), self.row(NOW - 4000, "skipped"), self.row(NOW)]
        minute = (NOW - 5400) // 60
        got = job_stats.flow(rows, [(minute, 4), (minute + 1, 8), (NOW // 60, 5)], starts, NOW, 1, NOW - 9000)
        self.assertEqual(got, [
            {"start": NOW - 5400, "end": NOW - 1800, "finished": 2.0, "waiting": 6.0, "peak": 8},
            {"start": NOW - 1800, "end": None, "finished": 2.0, "waiting": 5.0, "peak": 5}])

    def test_a_piece_with_too_little_time_or_no_record_has_no_rate(self):
        starts = [NOW - 7500, NOW - 3900, NOW - 300]
        got = job_stats.flow([self.row(NOW - 2100)], None, starts, NOW, 1, NOW - 2100)
        # Records began half an hour before the second piece ended; its rate is over that half hour.
        self.assertEqual([p["finished"] for p in got], [None, 2.0, None])
        self.assertEqual({(p["waiting"], p["peak"]) for p in got}, {(None, None)})
        self.assertEqual([p["finished"] for p in job_stats.flow([], None, starts, NOW, 1, None)], [None] * 3)

    def test_a_week_is_cut_in_three_hour_pieces_that_keep_to_their_day(self):
        now = at(2026, 11, 3, 12)
        starts = job_stats.bucket_starts(now, 7, NEW_YORK)  # Nov 1 has 25 hours
        got = job_stats.flow([], None, starts, now, 7, 0)
        self.assertTrue(set(starts) <= {p["start"] for p in got})
        self.assertEqual(len(got), 5 * 8 + 9 + 5)
        waited = job_stats.flow([], [(at(2026, 11, 2, 5, 59) // 60, 3), (at(2026, 11, 2, 6) // 60, 8)], starts, now, 7, 0)
        self.assertEqual([(p["start"], p["waiting"]) for p in waited if p["waiting"] is not None],
                         [(at(2026, 11, 2, 3), 3.0), (at(2026, 11, 2, 6), 8.0)])
        self.assertEqual([p["end"] for p in got[:-1]], [p["start"] for p in got[1:]])
        month = job_stats.flow([], None, job_stats.bucket_starts(now, 30, NEW_YORK), now, 30, 0)
        self.assertEqual(len(month), 30)


class StoreCase(unittest.TestCase):
    def test_waiting_adds_up_every_pool_of_a_minute(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        pool = {"online": 1, "busy": 1, "requested": True, "oldest_wait": 9}
        store.record_pools(10, [{**pool, "name": "a", "waiting": 3}, {**pool, "name": "b", "waiting": 4}])
        store.record_pools(11, [{**pool, "name": "a", "waiting": 0}])
        store.record_pools(12, [{**pool, "name": "a", "waiting": 1}])
        self.assertEqual(store.waiting_minutes(599, 719), [(10, 7), (11, 0)])

    def check(self, store):
        self.addCleanup(store.close)
        store.upsert_task(task(1, NOW - 500))
        store.upsert_task(task(2, NOW - 50, "failure", repo="example/beta"))
        store.upsert_task(task(3, NOW + 50))  # not finished yet, by the reader's clock
        store.upsert_task({**task(4, NOW - 10, "running"), "stopped": None})
        rows, oldest = store.finished_outcomes(NOW - 100, NOW)
        self.assertEqual((rows, oldest), ([(NOW - 50, "failure", NOW - 110, NOW - 140, 1, "example/beta", "unit")], NOW - 500))
        self.assertEqual(len(store.finished_outcomes(0, NOW)[0]), 2)
        self.assertEqual(len(store.finished_outcomes(0, NOW, "example/alpha")[0]), 1)

    def test_reads_finished_jobs_of_the_window(self):
        self.check(Store(":memory:"))

    def test_a_file_store_is_read_without_its_lock(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = Store(str(pathlib.Path(folder.name) / "a store?#%.sqlite"))
        self.check(store)
        got = []
        reader = threading.Thread(target=lambda: got.append(store.finished_outcomes(0, NOW)), daemon=True)
        with store.lock:
            store.db.execute("BEGIN IMMEDIATE")  # a poll is in the middle of its writes
            reader.start()
            reader.join(10)
            store.db.execute("COMMIT")
            self.assertEqual(len(got), 1, "the read waited for the store lock")
        store.path = str(pathlib.Path(folder.name) / "gone.sqlite")
        with self.assertRaises(sqlite3.OperationalError):
            store.finished_outcomes(0, NOW)
        self.assertFalse(pathlib.Path(store.path).exists(), "a read created a database")


class JobStatsHTTPCase(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store.upsert_task(task(1, NOW - 60))
        self.store.upsert_task(task(2, NOW - 86400, "failure"))
        self.collector = Collector({"forge_url": "http://forge", "repo": "example/alpha", "token": "read"},
                                   store=self.store, clock=lambda: self.now)
        self.collector.rebuild(NOW)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.collector))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}/api/job-stats"

    def get(self, query=""):
        try:
            with urllib.request.urlopen(self.base + query) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.load(error)

    def test_serves_a_window_and_refuses_bad_queries(self):
        status, view = self.get()
        self.assertEqual((status, view["days"], view["tz"], len(view["buckets"])), (200, 7, "UTC", 7))
        self.assertEqual(view["totals"], {"success": 1, "failure": 1, "cancelled": 0, "skipped": 0})
        self.assertEqual((view["jobs"][0]["name"], view["oldest"], view["run"]["p50"]), ("unit", NOW - 86400, 60))
        status, view = self.get("?days=1&tz=America/New_York")
        self.assertEqual((view["buckets"][-1]["start"], view["totals"]["success"]), (at(2026, 12, 21, 16), 1))
        self.assertEqual(self.get("?repo=example/other")[1]["totals"]["success"], 0)
        self.store.record_pools(NOW // 60 - 1, [{"name": "a", "online": 1, "busy": 1, "waiting": 6, "requested": True, "oldest_wait": 9}])
        self.assertEqual(self.get("?days=30")[1]["flow"][-1]["waiting"], 6.0)
        self.assertIsNone(self.get("?days=30&repo=example/alpha")[1]["flow"][-1]["waiting"], "samples do not say whose jobs waited")
        for bad in ("days=0", "days=8", "days=x", "days=1&days=7", "repo=nope", "tz=Mars/Base", "tz=", "limit=5"):
            with self.subTest(query=bad):
                self.assertEqual(self.get("?" + bad)[0], 400)

    def test_a_view_is_kept_for_a_minute_and_the_cache_is_bounded(self):
        self.assertEqual(self.get()[1]["totals"]["success"], 1)
        self.store.upsert_task(task(3, NOW))
        self.now += JOB_STATS_SECONDS - 1
        self.assertEqual(self.get()[1]["totals"]["success"], 1)
        self.assertEqual(self.get("?days=30")[1]["totals"]["success"], 2)  # another window is its own view
        self.now += 1
        self.assertEqual(self.get()[1]["totals"]["success"], 2)
        for number in range(JOB_STATS_VIEWS + 5):
            self.collector.job_stats_view(days=7, repo=f"example/r{number}")
        self.assertEqual(len(self.collector.job_stats_cache), JOB_STATS_VIEWS)

    def test_readers_of_one_window_share_one_read(self):
        reads, entered, release, read = [], threading.Event(), threading.Event(), self.store.finished_outcomes

        def slow(*args):
            reads.append(args)
            entered.set()
            release.wait(10)
            return read(*args)
        self.store.finished_outcomes = slow
        readers = [threading.Thread(target=self.collector.job_stats_view, kwargs={"days": 7}) for _ in range(4)]
        readers[0].start()
        self.assertTrue(entered.wait(10))
        for reader in readers[1:]:
            reader.start()
        for reader in readers[1:]:
            reader.join(0.1)
        release.set()
        for reader in readers:
            reader.join(10)
        self.assertEqual(len(reads), 1)

    def test_a_history_that_cannot_be_read_is_a_503(self):
        def broken(*args):
            raise sqlite3.OperationalError("disk I/O error")
        self.store.finished_outcomes = broken
        status, body = self.get()
        self.assertEqual((status, "disk" in body["error"]), (503, False))


if __name__ == "__main__":
    unittest.main()
