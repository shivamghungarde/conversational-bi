"""Closed months stay put; the open month is labelled.

The demo's live feed (late timesheets, then small corrections) only reaches the open month, and only a fixed number of
corrections per run, so an answer about a closed month gives the same figures every time it is asked. Answers that
include the open month say so (governance.period_close = "month").

Run with:  python3 -m unittest discover -s tests
"""
import datetime as dt
import hashlib
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

os.environ.pop("BI_LOCAL_LLM_URL", None)  # tests never call a model

from bi import data
from bi.engine import Engine
from bi.semantic import SemanticModel, contract_problems
from bi.sources import SQLiteSource

ROOT = Path(__file__).resolve().parent.parent
MODEL = ROOT / "semantic" / "professional_services.json"
TODAY = dt.date(2026, 12, 2)  # two working days into December: the last week reaches back into November
OPEN = "2026-12-01"


def closed_rows(db) -> str:
    con = sqlite3.connect(db)
    try:
        rows = con.execute("SELECT entry_id, billable_hours, nonbillable_hours, revenue, submitted_at FROM timesheets "
                           "WHERE work_date < ? ORDER BY entry_id", (OPEN,)).fetchall()
    finally:
        con.close()
    return hashlib.sha256(repr(rows).encode()).hexdigest()


class FeedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.base = cls.tmp / "base.db"
        data.build(cls.base, end=TODAY)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def setUp(self):
        self.db = self.tmp / f"{self._testMethodName}.db"
        shutil.copy(self.base, self.db)

    def test_late_timesheets_are_only_in_the_open_month(self):
        con = sqlite3.connect(self.db)
        (first, count) = con.execute("SELECT MIN(work_date), COUNT(*) FROM timesheet_backlog").fetchone()
        con.close()
        self.assertGreater(count, 0)
        self.assertGreaterEqual(first, OPEN)

    def test_the_feed_never_changes_a_closed_month(self):
        before = closed_rows(self.db)
        feeder = data.LiveFeeder(self.db, batch=500, today=lambda: TODAY)
        corrected = 0
        for _ in range(60):  # empties the backlog, then corrects
            con = sqlite3.connect(self.db)
            backlog = con.execute("SELECT COUNT(*) FROM timesheet_backlog").fetchone()[0]
            con.close()
            moved = feeder.step()
            corrected += moved if backlog == 0 else 0
        self.assertGreater(corrected, 0)  # the open month did change
        self.assertEqual(closed_rows(self.db), before)

    def test_corrections_stop_after_a_fixed_number(self):
        feeder = data.LiveFeeder(self.db, batch=500, max_corrections=3, today=lambda: TODAY)
        for _ in range(40):
            feeder.step()
        self.assertEqual(feeder.corrections_left, 0)  # three made, then no more
        self.assertEqual(feeder.step(), 0)


class LabelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        data.build(cls.tmp / "demo.db", end=TODAY)
        cls.engine = Engine("delivery", SemanticModel.load(MODEL), SQLiteSource(cls.tmp / "demo.db"))

    @classmethod
    def tearDownClass(cls):
        cls.engine.source.close()
        shutil.rmtree(cls.tmp)

    def query(self, **q):
        return self.engine.query(dict({"metrics": ["utilization"]}, **q), today=TODAY)

    def open_note(self, res):
        return [n for n in res["notes"] if "still open" in n]

    def test_a_closed_month_is_not_labelled(self):
        res = self.query(time_range={"start": "2026-11-01", "end": OPEN, "label": "Last month"})
        self.assertFalse(res["period"]["includes_open"])
        self.assertEqual(self.open_note(res), [])

    def test_the_open_month_is_labelled(self):
        for tr in ({"start": OPEN, "end": "2026-12-03", "label": "This month"},
                   {"start": "2026-01-01", "end": "2026-12-03", "label": "This year"}, None):
            with self.subTest(time_range=tr):
                res = self.query(time_range=tr) if tr else self.query()
                self.assertTrue(res["period"]["includes_open"])
                (note,) = self.open_note(res)
                self.assertIn("December 2026", note)

    def test_why_questions_are_labelled_by_the_period_explained(self):
        res = self.query(explain=True, time_range={"start": "2026-11-01", "end": OPEN, "label": "Last month"})
        self.assertFalse(res["period"]["includes_open"])
        res = self.query(explain=True, time_range={"start": OPEN, "end": "2026-12-03", "label": "This month"})
        self.assertTrue(self.open_note(res))

    def test_drafted_queries_are_read_by_their_upper_date_bound(self):
        for sql, includes_open in [
            ("SELECT 1 FROM t WHERE d >= '2026-11-01' AND d < '2026-12-01'", False),
            ("SELECT 1 FROM t WHERE d BETWEEN '2026-11-01' AND '2026-11-30'", False),
            ("SELECT 1 FROM t WHERE d >= '2026-11-01'", True),  # no upper bound: runs on to today
            ("SELECT 1 FROM t WHERE d <= '2026-12-01'", True),
            ("SELECT 1 FROM t WHERE d BETWEEN '2026-11-01' AND '2026-12-03'", True),
            ("SELECT 1 FROM t", True),  # no dates at all
        ]:
            with self.subTest(sql=sql):
                self.assertEqual(self.engine._draft_period(sql, TODAY)["includes_open"], includes_open)

    def test_models_without_a_close_rule_are_not_labelled(self):
        self.assertIsNone(SemanticModel.load(ROOT / "semantic" / "superstore.json").period_close)  # a static sample
        saved, self.engine.base_model.period_close = self.engine.base_model.period_close, None
        try:
            self.assertIsNone(self.engine._period(None, TODAY))
            self.assertEqual(self.open_note(self.query()), [])
        finally:
            self.engine.base_model.period_close = saved

    def test_only_month_is_a_valid_close_rule(self):
        import json
        spec = json.loads(MODEL.read_text())
        self.assertEqual(contract_problems(spec), [])
        spec["governance"]["period_close"] = "week"
        self.assertTrue(any("period_close" in p for p in contract_problems(spec)))


if __name__ == "__main__":
    unittest.main()
