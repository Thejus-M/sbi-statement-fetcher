"""wait_for_rows: rows that arrive late, and SBI's own "Unable to fetch
details" refusal. A stub page, no browser, no waiting.

    .venv/bin/python -m unittest discover -s tests
"""
import unittest
from unittest import mock

from src import transactions as T
from src.guard import FetchError


class StubLocator:
    def __init__(self, page, kind):
        self.page, self.kind = page, kind

    def count(self):
        if self.kind == "rows":
            return self.page.rows_now()
        return 0                                  # no retry button, no tabs

    def inner_text(self):
        return self.page.body_now()


class StubPage:
    """`script` is a list of states, one per body check: "refused", "empty" or "rows"."""

    def __init__(self, script):
        self.script, self.asked, self.waited = list(script), 0, []
        self.state = "empty"

    def _advance(self):
        if self.script:
            self.state = self.script.pop(0)

    def rows_now(self):
        self._advance()
        return 5 if self.state == "rows" else 0

    def body_now(self):
        return "We are unable to fetch details at the moment, please try again." if self.state == "refused" else ""

    def locator(self, selector):
        return StubLocator(self, "rows" if selector == T.ROWS else "other")

    def wait_for_timeout(self, ms):
        self.waited.append(ms)


class WaitForRows(unittest.TestCase):
    def setUp(self):
        for patcher in (mock.patch.object(T.popups, "dismiss"), mock.patch.object(T, "dump", return_value="x.html"),
                        mock.patch.object(T, "_ask_again", side_effect=lambda p: setattr(p, "asked", p.asked + 1))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_rows_that_arrive_late_are_waited_for(self):
        page = StubPage(["empty", "empty", "rows"])
        self.assertEqual(T.wait_for_rows(page, expect_rows=True), 5)

    def test_a_refusal_is_retried_and_the_rows_then_come(self):
        page = StubPage(["refused", "rows"])
        self.assertEqual(T.wait_for_rows(page, expect_rows=True), 5)
        self.assertEqual(page.asked, 1)
        self.assertIn(5000, page.waited)

    def test_a_refusal_every_time_stops_with_sbis_own_error(self):
        page = StubPage(["refused"] * 40)
        with self.assertRaises(FetchError) as caught:
            T.wait_for_rows(page, expect_rows=True)
        self.assertIn("SBI's own server refused", caught.exception.message)
        self.assertEqual(page.asked, len(T.REFUSAL_PAUSES_S))

    def test_no_rows_and_no_error_with_rows_expected_stops(self):
        page = StubPage(["empty"] * 200)
        with mock.patch.object(T.time, "monotonic", side_effect=[0, 0, 1, 2, 100, 101, 102, 103]):
            with self.assertRaises(FetchError):
                T.wait_for_rows(page, expect_rows=True, timeout_s=10)

    def test_no_rows_with_none_expected_is_zero(self):
        page = StubPage(["empty"] * 200)
        with mock.patch.object(T.time, "monotonic", side_effect=[0, 0, 100, 101]):
            self.assertEqual(T.wait_for_rows(page, expect_rows=False, timeout_s=10), 0)


if __name__ == "__main__":
    unittest.main()
