"""The renderings fixture leaves the process as it found it, and its store is a whole store.

Two fixtures open at once and closed in the order they were opened once left ``cifleet.store`` with the
first one's stand-in clock for the rest of the run, so every later test that ran retention failed.
"""
import secrets
import sys
import time
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [path for path in (str(ROOT), str(ROOT / "tests")) if path not in sys.path]

from cifleet import store as store_module  # noqa: E402
import renderings_scenario  # noqa: E402
from renderings_scenario import NOW, Renderings  # noqa: E402

TOKEN_HEX = secrets.token_hex  # before any fixture of this module is open


class RenderingsFixtureCase(unittest.TestCase):
    def setUp(self):
        self.assertEqual(Renderings.opened, [], "an earlier test left a fixture open")
        self.fixtures = []
        self.addCleanup(lambda: [fixture.close() for fixture in self.fixtures])

    def open(self):
        self.fixtures.append(Renderings())
        return self.fixtures[-1]

    def close(self, fixture):
        self.fixtures.remove(fixture)
        fixture.close()

    def assert_untouched(self):
        self.assertIs(store_module.time, time, "the store module keeps the real time module")
        self.assertIs(secrets.token_hex, TOKEN_HEX)
        self.assertEqual(Renderings.opened, [])

    def test_fixtures_closed_in_the_order_they_were_opened_leave_nothing_replaced(self):
        first, second = self.open(), self.open()
        self.assertIs(store_module.time, time)
        self.close(first)
        self.close(second)
        self.assert_untouched()

    def test_fixtures_closed_newest_first_leave_nothing_replaced(self):
        first, second = self.open(), self.open()
        self.close(second)
        self.close(first)
        self.assert_untouched()

    def test_the_newest_open_fixture_makes_the_ids_and_each_makes_the_same_ones(self):
        first = self.open()
        one = secrets.token_hex(16)
        second = self.open()
        started = second.ids.random.getstate()
        secrets.token_hex(16)
        self.assertNotEqual(second.ids.random.getstate(), started, "the newest fixture made it")
        self.close(second)
        two = secrets.token_hex(16)
        self.assertNotEqual(one, two, "the first fixture carries on from where it was")
        self.close(first)
        again = self.open()
        self.assertEqual(secrets.token_hex(16), one, "a fresh fixture repeats the first")
        self.close(again)
        self.assert_untouched()

    def test_a_fixture_that_fails_while_it_is_built_leaves_nothing_replaced(self):
        with mock.patch.object(renderings_scenario, "Collector", side_effect=RuntimeError("no collector")):
            with self.assertRaisesRegex(RuntimeError, "no collector"):
                Renderings()
        self.assert_untouched()

    def test_a_second_close_does_nothing(self):
        fixture = self.open()
        self.close(fixture)
        fixture.close()
        self.assert_untouched()

    def test_the_fixtures_store_runs_retention_and_stamps_audit_rows_from_the_fixtures_clock(self):
        fixture = self.open()
        store = fixture.collector.store
        store.maintain(fixture.now)
        fixture.now = NOW + 90
        store.audit("sam", "drain", "runner 61", "a test", "queued")
        self.assertEqual(store.audit_log(1)[0]["ts"], NOW + 90)

    def test_a_store_stamps_audit_rows_from_the_wall_clock(self):
        store = store_module.Store(":memory:")
        self.addCleanup(store.close)
        before = int(time.time())
        store.audit("sam", "drain", "runner 61", "a test", "queued")
        self.assertIn(store.audit_log(1)[0]["ts"], range(before, int(time.time()) + 1))


if __name__ == "__main__":
    unittest.main()
