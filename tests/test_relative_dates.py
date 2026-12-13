"""Relative dates on data that stopped years ago, "the last few months", and "why" follow-ups.

Superstore ends in December 2021: counted from today, "last 3 months" or "November" found nothing, and the question
went to a model-written query that couldn't explain anything.

Run with:  python3 -m unittest discover -s tests
"""
import datetime as dt
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.pop("BI_LOCAL_LLM_URL", None)  # tests never call a model

from bi.config import Settings
from bi.parser import data_anchor, default_trend_range, parse_time
from bi.registry import build_registry

TODAY = dt.date(2026, 12, 8)
STALE = ("2018-01-03", "2021-12-30")
LIVE = ("2025-01-01", "2026-12-08")


class DateTests(unittest.TestCase):
    def test_looking_back_counts_from_the_end_of_stale_data(self):
        for text, start, end in [("last 3 months", "2021-10-01", "2022-01-01"),
                                 ("the last few months", "2021-10-01", "2022-01-01"),
                                 ("past couple of months", "2021-11-01", "2022-01-01"),
                                 ("last month", "2021-12-01", "2022-01-01")]:
            with self.subTest(text=text):
                found = parse_time(text, TODAY, STALE)[0]
                self.assertEqual((found.start, found.end), (start, end))
                self.assertIn("latest in the data", found.label)

    def test_current_data_still_counts_from_today(self):
        found = parse_time("last 3 months", TODAY, LIVE)[0]
        self.assertEqual((found.start, found.end, found.label), ("2026-09-01", "2026-12-01", "Last 3 full months"))
        self.assertEqual(parse_time("this month", TODAY, STALE)[0].start, "2026-12-01")  # "this" means now

    def test_a_month_without_a_year_is_found_in_old_data(self):
        self.assertEqual(parse_time("in november", TODAY, STALE)[0].label, "November 2021")

    def test_anchor_and_default_trend(self):
        self.assertEqual(data_anchor(TODAY, STALE), dt.date(2022, 1, 1))
        self.assertEqual(data_anchor(TODAY, ("2020-01-01", "2021-06-10")), dt.date(2021, 6, 11))
        self.assertEqual(data_anchor(TODAY, LIVE), TODAY)
        self.assertEqual(default_trend_range("month", TODAY, STALE).start, "2021-01-01")
        self.assertEqual(default_trend_range("month", TODAY, LIVE).label, "Last 12 months")


class SuperstoreFollowUpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.reg = build_registry(Settings(data_dir=cls.tmp, live=False))
        cls.engine = cls.reg.engines["superstore"]

    @classmethod
    def tearDownClass(cls):
        cls.reg.shutdown()
        shutil.rmtree(cls.tmp)

    def after_the_trend(self, question, year="2021"):
        first = self.engine.ask(f"Monthly sales trend in {year}", today=TODAY)
        return self.engine.ask(question, first["query"], today=TODAY)

    def test_the_reason_for_an_increase_in_the_last_few_months(self):
        res = self.after_the_trend("What was the reason for increase in sales in the last few months")
        self.assertEqual((res["type"], res["engine"]), ("explain", "rules"), res)
        self.assertIn("Q4 2021", res["answer"])
        self.assertTrue(any("previous question" in n for n in res["notes"]))

    def test_a_few_months_means_the_end_of_what_was_shown(self):
        res = self.after_the_trend("What about the last few months?", year="2019")
        tr = res["query"]["time_range"]
        self.assertEqual((tr["start"], tr["end"]), ("2019-10-01", "2020-01-01"))

    def model(self, **answers):
        """A local model that can't express the question, with `draft_sql` as given."""
        llm = type(self.engine.llm)
        return (patch.object(llm, "available", new=True), patch.object(llm, "sql_fallback", new=True, create=True),
                patch.object(llm, "interpret", return_value=(None, "Not covered.")),
                patch.object(llm, "draft_sql", **answers))

    def test_why_questions_never_get_model_written_sql(self):
        available, fallback, interpret, draft = self.model(side_effect=AssertionError("drafted SQL for a why"))
        with available, fallback, interpret, draft as drafted:
            for clarifications in (None, {"draft": True}):
                res = self.engine.ask("why did the zxqv blorp happen", clarifications=clarifications, today=TODAY)
                self.assertNotEqual(res.get("type"), "draft")
                self.assertNotIn("let the on-prem model try", str(res.get("options")))
        drafted.assert_not_called()

    def test_a_draft_that_finds_nothing_says_so(self):
        sql = "SELECT SUM(o.sales) AS Sales FROM orders o WHERE o.order_date >= '2026-09-09'"
        available, fallback, interpret, draft = self.model(return_value=(sql, "Total sales."))
        with available, fallback, interpret, draft:
            res = self.engine.ask("zxqv blorp", clarifications={"draft": True}, today=TODAY)
        self.assertEqual(res["type"], "draft", res)
        self.assertIn("found no data", res["answer"])
        self.assertIn("2021-12-30", res["answer"])


if __name__ == "__main__":
    unittest.main()
