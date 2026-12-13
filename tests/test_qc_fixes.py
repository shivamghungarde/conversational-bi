"""Regression tests for the tech-lead QC findings of 13 December 2026 (QC-01 ... QC-26).

Each test names the finding it guards. Figures are checked against SQL written by hand on the raw tables.
Run with:  python3 -m unittest discover -s tests
"""
import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

os.environ.pop("BI_LOCAL_LLM_URL", None)  # rules only

from bi.config import Settings
from bi.parser import BadPeriod, parse_time, two_periods
from bi.registry import build_registry

TODAY = dt.date(2026, 12, 13)


class QCFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.reg = build_registry(Settings(data_dir=cls.tmp, live=False))
        cls.engine = cls.reg.engines["delivery"]
        cls.db = sqlite3.connect(f"file:{cls.tmp / 'demo.db'}?mode=ro", uri=True)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()
        cls.reg.shutdown()
        shutil.rmtree(cls.tmp)

    def ask(self, question, context=None):
        return self.engine.ask(question, context, today=TODAY)

    def sql(self, query, *params):
        return self.db.execute(query, params).fetchone()[0]

    def util(self, start, end):
        return self.sql("SELECT SUM(billable_hours) * 1.0 / SUM(available_hours) FROM timesheets "
                        "WHERE work_date >= ? AND work_date < ?", start, end)

    # ---- QC-01: half-years and fiscal years are read, never dropped ----
    def test_qc01_half_years(self):
        res = self.ask("Revenue in H1 2026")
        self.assertEqual((res["query"]["time_range"]["start"], res["query"]["time_range"]["end"]),
                         ("2026-01-01", "2026-07-01"))
        expected = self.sql("SELECT SUM(revenue) FROM timesheets WHERE work_date >= '2026-01-01' AND work_date < '2026-07-01'")
        self.assertAlmostEqual(res["rows"][0]["revenue"], expected, places=4)
        self.assertIn("H1 2026", res["answer"])
        tr, _ = parse_time("second half of 2025", TODAY)
        self.assertEqual((tr.start, tr.end), ("2025-07-01", "2026-01-01"))
        tr, _ = parse_time("fy25", TODAY)
        self.assertEqual((tr.start, tr.end, tr.label), ("2025-01-01", "2026-01-01", "FY2025"))

    def test_qc01_an_unread_period_word_is_asked_about(self):
        res = self.ask("Revenue in H3 2026")  # not a period: asked about, not answered for 2026
        self.assertEqual(res["type"], "clarify", res)
        self.assertIn("h3", res["prompt"])

    # ---- QC-02: a trend by group states the overall for the period it covers ----
    def test_qc02_trend_overall_names_its_period(self):
        res = self.ask("Show monthly utilization by practice for Q3 2026")
        q3 = self.util("2026-07-01", "2026-10-01")
        self.assertIn(f"Over Q3 2026, overall utilization is {q3 * 100:.1f}%", res["answer"])
        sept = self.util("2026-09-01", "2026-10-01")
        self.assertNotIn(f"In 2026-09, ERP is highest at 80.6% and overall utilization is {q3 * 100:.1f}%", res["answer"])
        self.assertNotAlmostEqual(q3, sept, places=3)

    # ---- QC-03: an invalid date is refused ----
    def test_qc03_invalid_dates_are_refused(self):
        with self.assertRaises(BadPeriod):
            parse_time("on 29 february 2026", TODAY)
        res = self.ask("What was utilization on 29 February 2026?")
        self.assertEqual(res["type"], "clarify")
        self.assertIn("isn't a date", res["prompt"])
        self.assertIn("leap year", res["prompt"])
        tr, _ = parse_time("on 29 february 2028", TODAY)  # a real leap day still works
        self.assertEqual(tr.start, "2028-02-29")

    # ---- QC-04: follow-ups keep and shift context ----
    def chain(self, *questions):
        ctx, res = None, None
        for q in questions:
            res = self.ask(q, ctx)
            if res.get("ok") and res.get("query"):
                ctx = res["query"]
        return res

    def test_qc04_a_new_measure_keeps_filters_and_top_n(self):
        res = self.chain("Top 5 consultants by billable hours in October 2026", "only India", "show revenue instead")
        q = res["query"]
        self.assertEqual((q["metrics"], q["dimensions"], q["limit"]), (["revenue"], ["consultant"], 5))
        self.assertIn({"dimension": "region", "op": "in", "values": ["India"]}, q["filters"])

    def test_qc04_periods_relative_to_the_one_on_screen(self):
        res = self.chain("What was revenue in September 2026?", "and the month before?")
        self.assertEqual(res["query"]["time_range"]["label"], "August 2026")
        res = self.chain("Why did utilization drop in September 2026?", "what happened next month?")
        self.assertEqual(res["current"]["range"]["start"], "2026-10-01")
        self.assertAlmostEqual(res["current"]["value"], self.util("2026-10-01", "2026-11-01"))

    def test_qc04_comparisons_as_follow_ups(self):
        res = self.chain("Show utilization by region for Q3 2026", "how did that compare to last year?")
        self.assertEqual((res["type"], res["query"]["compare"]), ("result", "previous_year"))
        res = self.chain("What was revenue last month?", "how is that compared to the same month last year?")
        self.assertEqual(res["query"]["compare"], "previous_year")

    # ---- QC-05 / QC-17: the How and Why text ----
    def test_qc05_a_flat_month_is_not_called_a_break(self):
        res = self.ask("Why did utilization change in October 2026 for Cloud?")
        self.assertNotIn("break from", res["answer"])
        self.assertIn("hasn't returned", res["answer"])

    def test_qc05_a_recovery_is_called_a_recovery(self):
        res = self.ask("Why did gross margin change in October 2026?")
        self.assertNotIn("break from", res["answer"])
        self.assertIn("back toward that range", res["answer"])
        self.assertIn("Gross profit was up", res["answer"])  # not "were"

    def test_qc05_history_uses_the_comparisons_own_length(self):
        res = self.ask("What happened to revenue in Q3 2026?")
        self.assertIn("quarters", res["answer"])
        self.assertNotIn("5 months", res["answer"])

    def test_qc17_a_driver_bigger_than_the_net_change_says_so(self):
        res = self.ask("Why did revenue fall in September 2026?")
        self.assertIn("more than the whole net change", res["answer"])

    # ---- QC-07: comparison and range wording ----
    def test_qc07_month_vs_month(self):
        for question in ("Utilization in August 2026 vs September 2026", "How did utilization change from August to "
                         "September 2026?", "Compare utilization in August and September 2026"):
            with self.subTest(question=question):
                res = self.ask(question)
                self.assertEqual(res["type"], "result", res)
                self.assertEqual((res["query"]["time_range"]["start"], res["query"]["compare"]),
                                 ("2026-09-01", "previous_period"))
                self.assertAlmostEqual(res["rows"][0]["utilization__prev"], self.util("2026-08-01", "2026-09-01"))

    def test_qc07_ranges(self):
        res = self.ask("Revenue between 1 Aug 2026 and 30 Sep 2026")
        self.assertEqual((res["query"]["time_range"]["start"], res["query"]["time_range"]["end"]),
                         ("2026-08-01", "2026-10-01"))
        found = two_periods(" between 21 and 25 december 2026 ", TODAY)
        self.assertEqual((found["range"].start, found["range"].end), ("2026-12-21", "2026-12-26"))
        found = two_periods(" from december to february 2027 ", TODAY)
        self.assertEqual((found["range"].start, found["range"].end), ("2026-12-01", "2027-03-01"))
        tr, _ = parse_time("week of 23 december 2026", TODAY)
        self.assertEqual((tr.start, tr.end), ("2026-12-21", "2026-12-28"))
        self.assertEqual(parse_time("revenue in sept 2026", TODAY)[0].start, "2026-09-01")

    def test_qc07_a_comparison_the_layer_cannot_run_is_explained(self):
        res = self.ask("Utilization in January 2026 vs September 2026")
        self.assertEqual(res["type"], "clarify")
        self.assertIn("just before it", res["prompt"])

    # ---- QC-08 / QC-12: absent concepts and partial names ----
    def test_qc08_budget_and_forecast_are_declined_plainly(self):
        self.assertIn("no budget data", self.ask("What is the budget variance for Q3?")["prompt"])
        self.assertIn("can't forecast", self.ask("Forecast utilization for next quarter")["prompt"])

    def test_qc12_a_partial_name_is_offered_not_applied(self):
        res = self.ask("Revenue for Juniper in September 2026")
        self.assertEqual(res["type"], "clarify")
        pick = next(o for o in res["options"] if o["label"] == "Juniper Pharma (Client)")
        res = self.engine.ask("Revenue for Juniper in September 2026", clarifications=pick["clarification"], today=TODAY)
        expected = self.sql("SELECT SUM(t.revenue) FROM timesheets t JOIN projects p ON p.project_id = t.project_id "
                            "JOIN clients c ON c.client_id = p.client_id WHERE c.client_name = 'Juniper Pharma' "
                            "AND t.work_date >= '2026-09-01' AND t.work_date < '2026-10-01'")
        self.assertAlmostEqual(res["rows"][0]["revenue"], expected, places=4)

    # ---- QC-19: a status question gets the latest full month ----
    def test_qc19_how_is_it_doing_uses_the_latest_full_month(self):
        res = self.ask("How is utilization doing?")
        self.assertEqual(res["query"]["time_range"]["label"], "November 2026")
        self.assertEqual(res["query"]["compare"], "previous_period")
        self.assertAlmostEqual(res["rows"][0]["utilization"], self.util("2026-11-01", "2026-12-01"))
        self.assertTrue(any("latest full month" in n for n in res["notes"]))
        self.assertIsNone(self.ask("What was utilization across all time?")["query"]["time_range"])

    # ---- QC-23 / QC-24: wording ----
    def test_qc23_one_group_and_groups_with_none(self):
        res = self.ask("Revenue for Cloud by practice in October 2026")
        self.assertTrue(res["answer"].startswith("Revenue was "), res["answer"])
        self.assertNotIn("100% of the total", res["answer"])
        res = self.ask("Which client had the most revenue in 2025?")
        self.assertIn("Bench / internal had none", res["answer"])
        self.assertNotIn("at the bottom with $0.00", res["answer"])

    def test_qc24_a_future_period_has_no_open_month_note(self):
        res = self.ask("What was revenue in December 2027?")
        self.assertFalse(any("still open" in n for n in res["notes"]), res["notes"])


class APITests(unittest.TestCase):
    """QC-13: feedback is kept locally and exported; usage counts export without question text."""

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        from bi.server import create_app
        cls.tmp = Path(tempfile.mkdtemp())
        cls.client = TestClient(create_app(Settings(data_dir=cls.tmp, live=False)))
        cls.client.__enter__()
        cls.headers = {"Origin": "http://testserver"}

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        shutil.rmtree(cls.tmp)

    def test_feedback_and_usage_exports(self):
        ask = self.client.post("/api/ask", json={"question": "What was revenue in September 2026?",
                                                 "dataset": "delivery"}, headers=self.headers).json()
        self.assertTrue(ask["ok"])
        r = self.client.post("/api/feedback", headers=self.headers, json={
            "verdict": "wrong", "note": "=HYPERLINK(1)", "question": "What was revenue in September 2026?",
            "answer": ask["answer"], "dataset": "delivery", "answer_type": "result", "query": ask["query"]})
        self.assertEqual(r.json(), {"ok": True})
        self.assertEqual(self.client.post("/api/feedback", headers=self.headers,
                                          json={"verdict": "maybe"}).status_code, 422)
        csv_text = self.client.get("/api/export/feedback.csv").text
        self.assertIn("wrong", csv_text)
        self.assertIn("'=HYPERLINK(1)", csv_text)  # formula-safe
        usage = self.client.get("/api/export/usage.csv")
        self.assertEqual(usage.headers["content-type"].split(";")[0], "text/csv")
        lines = usage.text.strip().splitlines()
        self.assertTrue(lines[0].startswith("date,questions,answered"))
        self.assertNotIn("September", usage.text)  # counts only, never question text
        today = lines[-1].split(",")
        self.assertGreaterEqual(int(today[1]), 1)
        self.assertEqual(today[-1], "1")  # marked_wrong

    def test_the_log_records_how_an_answer_was_produced(self):
        self.client.post("/api/ask", json={"question": "What was revenue in September 2026?", "dataset": "delivery"},
                         headers=self.headers)
        last = json.loads((self.tmp / "query_log.jsonl").read_text().splitlines()[-1])
        self.assertTrue(last["definitions"].startswith("1.0.0+"))
        self.assertEqual(len(last["sql_sha256"]), 16)
        self.assertNotIn("question", last)
        self.assertNotIn("sql", last)


if __name__ == "__main__":
    unittest.main()
