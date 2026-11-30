"""Spend accounting, and the health field that makes its failure visible.

Both exist because of the same incident: the spend query was changed to a
PostgREST `cents.sum()` aggregate, Supabase disables aggregates on the data API
by default and answered PGRST123, and since this path fails open by design the
only effect was that the monthly ceiling silently stopped being enforced. It took
reading function logs inside their one-hour retention window to find.

A unit test would not have caught that — only the real deployment could. What
these cover is the arithmetic, and the contract that a failed lookup is
reported rather than reported as zero.
"""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import usage
from app.usage import sum_cents  # noqa: E402


class FakeTable:
    """Stands in for httpx.Client: serves rows by limit and offset, and never more
    than `server_cap` at once, the way a max-rows setting does."""

    def __init__(self, rows, server_cap=10**9, fail_at=None):
        self.rows, self.server_cap, self.fail_at = rows, server_cap, fail_at
        self.requests = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def get(self, _url, *, params, headers):
        self.requests.append(params)
        if self.fail_at == len(self.requests):
            return MagicMock(status_code=500, text="down")
        size = min(params["limit"], self.server_cap)
        page = self.rows[params["offset"] : params["offset"] + size]
        return MagicMock(status_code=200, json=lambda: page)


class MonthSpend(unittest.TestCase):
    """Haiku 5.5 rows are so small that a total cut off at some number of rows
    never reaches the budget, so the read has to reach the end or say it didn't."""

    def _spend(self, table):
        with patch("app.usage._config", return_value=("https://db.example", "key")), patch(
            "app.usage.httpx.Client", return_value=table
        ):
            return usage.month_spend_cents()

    def test_every_row_counts_past_the_old_ten_thousand(self):
        table = FakeTable([{"cents": 0.02}] * 25_001)
        self.assertAlmostEqual(self._spend(table), 500.02, places=4)

    def test_a_server_cap_below_the_page_size_is_not_the_end(self):
        table = FakeTable([{"cents": 1}] * 250, server_cap=100)
        self.assertAlmostEqual(self._spend(table), 250)
        self.assertEqual([r["offset"] for r in table.requests], [0, 100, 200, 250])

    def test_pages_are_read_in_one_fixed_order(self):
        table = FakeTable([{"cents": 1}] * 1500)
        self._spend(table)
        self.assertEqual({r["order"] for r in table.requests}, {"created_at.asc,id.asc"})
        self.assertEqual(len({r["created_at"] for r in table.requests}), 1)

    def test_a_quiet_month_is_zero(self):
        self.assertEqual(self._spend(FakeTable([])), 0.0)

    def test_a_later_page_failing_is_untracked_not_a_partial_total(self):
        self.assertIsNone(self._spend(FakeTable([{"cents": 1}] * 1500, fail_at=2)))

    def test_a_later_page_in_the_wrong_shape_is_untracked(self):
        self.assertIsNone(self._spend(FakeTable([{"cents": 1}] * 1000 + [{"cents": "junk"}])))

    def test_the_page_limit_is_untracked_not_a_partial_total(self):
        table = FakeTable([{"cents": 1}] * 5000)
        with patch("app.usage.MAX_PAGES", 2):
            self.assertIsNone(self._spend(table))
        self.assertEqual(len(table.requests), 2)

    def test_the_deadline_is_untracked_not_a_partial_total(self):
        table = FakeTable([{"cents": 1}] * 5000)
        # Start, then one check in time and one past the deadline.
        ticks = iter([0.0, 1.0, usage.READ_DEADLINE + 1])
        with patch("app.usage.time.monotonic", side_effect=lambda: next(ticks)):
            self.assertIsNone(self._spend(table))
        self.assertEqual(len(table.requests), 1)


class SumCents(unittest.TestCase):
    def test_adds_the_rows(self):
        self.assertAlmostEqual(sum_cents([{"cents": 1.5}, {"cents": 2.25}]), 3.75)

    def test_a_quiet_month_is_zero_not_untracked(self):
        # Zero spent and "we could not find out" must stay different answers:
        # one lets a call through against a real ceiling, the other means there
        # is no ceiling being applied at all.
        self.assertEqual(sum_cents([]), 0.0)

    def test_null_and_missing_values_count_as_nothing(self):
        self.assertAlmostEqual(sum_cents([{"cents": None}, {}, {"cents": 2}]), 2.0)

    def test_strings_still_add_up(self):
        # PostgREST returns numeric as a JSON number, but the column is numeric
        # and a driver change returning strings should not zero out the ceiling.
        self.assertAlmostEqual(sum_cents([{"cents": "1.25"}, {"cents": 2}]), 3.25)

    def test_an_unexpected_shape_is_untracked_rather_than_zero(self):
        self.assertIsNone(sum_cents({"cents": 5}))
        self.assertIsNone(sum_cents([{"cents": "not a number"}]))
        self.assertIsNone(sum_cents(None))


class HealthReportsBudgetState(unittest.TestCase):
    """The endpoint has to distinguish 'nothing spent' from 'not enforcing'."""

    def _health(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app).get("/api/health").json()

    def test_a_working_lookup_is_tracked(self):
        with patch("app.usage.month_spend_cents", return_value=4.2):
            body = self._health()
        self.assertTrue(body["budget"]["tracked"])
        self.assertEqual(body["budget"]["spent_cents"], 4.2)
        self.assertIn("limit_cents", body["budget"])

    def test_a_failed_lookup_says_so(self):
        # The whole point: None must not render as 0, which would read as a
        # healthy ceiling with nothing spent against it.
        with patch("app.usage.month_spend_cents", return_value=None):
            body = self._health()
        self.assertFalse(body["budget"]["tracked"])
        self.assertIsNone(body["budget"]["spent_cents"])

    def test_zero_spent_is_still_tracked(self):
        with patch("app.usage.month_spend_cents", return_value=0.0):
            body = self._health()
        self.assertTrue(body["budget"]["tracked"])
        self.assertEqual(body["budget"]["spent_cents"], 0)


if __name__ == "__main__":
    unittest.main()
