"""A conversation, read by the built-in rules alone: follow-ups keep what came before, and questions about the
people inside a group ("the 5 directors with the lowest utilization", "which of them") rank those people.

Run with:  python3 -m unittest discover -s tests
"""
import datetime as dt
import os
import shutil
import tempfile
import unittest
from pathlib import Path

os.environ.pop("BI_LOCAL_LLM_URL", None)  # the rules alone

from bi import data
from bi.engine import Engine
from bi.semantic import SemanticModel
from bi.sources import SQLiteSource

ROOT = Path(__file__).resolve().parent.parent
TODAY = dt.date(2026, 12, 4)
LAST_MONTH = {"start": "2026-11-01", "end": "2026-12-01", "label": "Last month"}


class DemoConversation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        data.build(cls.tmp / "demo.db", end=TODAY)
        cls.engine = Engine("delivery", SemanticModel.load(ROOT / "semantic" / "professional_services.json"),
                            SQLiteSource(cls.tmp / "demo.db"))

    @classmethod
    def tearDownClass(cls):
        cls.engine.source.close()
        shutil.rmtree(cls.tmp)

    def ask(self, question, context=None):
        res = self.engine.ask(question, context=context, today=TODAY)
        self.assertTrue(res["ok"], res)
        return res


class ConversationTests(DemoConversation):
    def test_a_conversation_keeps_its_context(self):
        res = self.ask("What was utilization by practice last month?")
        res = self.ask("Only for directors", res["query"])
        q = res["query"]
        self.assertEqual((q["dimensions"], q["time_range"]["label"]), (["practice"], "Last month"))
        self.assertEqual(q["filters"], [{"dimension": "grade", "op": "in", "values": ["Director"]}])
        res = self.ask("Compare with the previous month", q)
        self.assertEqual((res["query"]["compare"], res["query"]["filters"][0]["values"]), ("previous_period", ["Director"]))
        res = self.ask("Which of them had the lowest utilization?", res["query"])
        self.assertEqual(res["query"]["dimensions"], ["practice"])  # "them" are the practices on screen
        self.assertEqual((res["query"]["order_by"], res["query"]["order_dir"]), ("utilization", "asc"))

    def test_which_of_them_ranks_the_people_in_a_filtered_group(self):
        directors = {"metrics": ["utilization"], "time_range": LAST_MONTH,
                     "filters": [{"dimension": "grade", "op": "in", "values": ["Director"]}]}
        res = self.ask("Which of them had the lowest utilization?", directors)
        self.assertEqual(res["query"]["dimensions"], ["consultant"])
        values = [r["utilization"] for r in res["rows"]]
        self.assertEqual(values, sorted(values))
        self.assertEqual(len(res["rows"]), 11)  # the 11 directors, each once

    def test_the_n_people_in_a_group(self):
        res = self.ask("Show the 5 directors with the lowest utilization last month")
        q = res["query"]
        self.assertEqual((q["dimensions"], q["limit"], q["order_dir"]), (["consultant"], 5, "asc"))
        self.assertEqual(q["filters"], [{"dimension": "grade", "op": "in", "values": ["Director"]}])
        self.assertEqual(len(res["rows"]), 5)
        everyone = self.engine.query({"metrics": ["utilization"], "dimensions": ["consultant"], "time_range": LAST_MONTH,
                                      "filters": q["filters"], "order_by": "utilization", "order_dir": "asc"},
                                     today=TODAY)
        self.assertEqual(res["rows"], everyone["rows"][:5])

    def test_a_period_switch_keeps_the_top_n(self):
        res = self.ask("Top 5 clients by revenue this month")
        res = self.ask("What about last quarter?", res["query"])
        self.assertEqual((res["query"]["limit"], res["query"]["time_range"]["label"]), (5, "Last quarter"))
        self.assertEqual(len(res["rows"]), 5)

    def test_who_means_the_people_when_there_is_one_kind(self):
        res = self.ask("Who had the lowest utilization last month?")
        self.assertEqual((res["query"]["dimensions"], res["query"]["order_dir"]), (["consultant"], "asc"))


class PeriodTests(DemoConversation):
    """A question that names no period keeps the one being discussed, and says so; "all time" widens it."""

    def setUp(self):
        self.last_month = self.ask("What was utilization by practice last month?")["query"]

    def same_period_note(self, res):
        return [n for n in res["notes"] if n.startswith("Same period as your previous question")]

    def test_a_new_question_without_a_period_keeps_the_conversations(self):
        res = self.ask("Show the 5 directors with the lowest utilization", self.last_month)
        self.assertEqual(res["query"]["time_range"]["label"], "Last month")
        (note,) = self.same_period_note(res)
        self.assertIn("Last month", note)
        self.assertIn("all time", note)
        fresh = self.ask("Show the 5 directors with the lowest utilization last month")
        self.assertEqual(res["rows"], fresh["rows"])

    def test_all_time_widens_it(self):
        for question in ("Show the 5 directors with the lowest utilization of all time", "Only for directors, all time"):
            with self.subTest(question=question):
                res = self.ask(question, self.last_month)
                self.assertIsNone(res["query"]["time_range"])
                self.assertEqual(self.same_period_note(res), [])

    def test_same_but_all_time_keeps_everything_else(self):
        top5 = self.ask("Show the 5 directors with the lowest utilization", self.last_month)
        res = self.ask("Same, but all time", top5["query"])
        self.assertIsNone(res["query"]["time_range"])
        self.assertEqual((res["query"]["limit"], res["query"]["dimensions"]), (5, ["consultant"]))
        res = self.engine.ask("Why did revenue drop?", context=res["query"], today=TODAY)  # all time has no "before"
        self.assertEqual(res["type"], "clarify")

    def test_a_named_period_or_a_trend_is_not_overridden(self):
        res = self.ask("Revenue by client this year", self.last_month)
        self.assertEqual(res["query"]["time_range"]["label"], "This year")
        res = self.ask("Monthly revenue trend", self.last_month)  # a trend picks its own span
        self.assertNotEqual(res["query"]["time_range"]["label"], "Last month")
        self.assertEqual(self.same_period_note(res), [])

    def test_why_uses_the_period_being_discussed_instead_of_asking(self):
        res = self.ask("Why did revenue drop?", self.last_month)
        self.assertEqual(res["type"], "explain")
        self.assertEqual(res["query"]["time_range"]["label"], "Last month")

    def test_without_a_conversation_nothing_is_carried(self):
        res = self.ask("Show the 5 directors with the lowest utilization")
        self.assertIsNone(res["query"]["time_range"])


if __name__ == "__main__":
    unittest.main()
