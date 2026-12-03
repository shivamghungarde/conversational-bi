"""Long multi-table questions: "among" scoping and "top N <group> ... by <other groups>" ranking.

Answers are checked against plain SQL written by hand over the delivery demo's four tables.

Run with:  python3 -m unittest discover -s tests
"""
import datetime as dt
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from bi.config import Settings
from bi.registry import build_registry
from bi.server import create_app

TODAY = dt.date(2026, 11, 7)
LONG = "Top 5 clients by revenue among consultants in India, broken down by grade and billing type"
FROM = ("FROM timesheets t JOIN employees e ON t.employee_id = e.employee_id "
        "LEFT JOIN projects p ON t.project_id = p.project_id LEFT JOIN clients c ON p.client_id = c.client_id")
CLIENT = "COALESCE(c.client_name, 'Bench / internal')"
BILLING = "COALESCE(p.billing_type, 'Non-billable')"


class RankedTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.reg = build_registry(Settings(data_dir=cls.tmp, live=False))
        cls.engine = cls.reg.engines["delivery"]
        cls.raw = sqlite3.connect(cls.tmp / "demo.db")

    @classmethod
    def tearDownClass(cls):
        cls.raw.close()
        cls.reg.shutdown()
        shutil.rmtree(cls.tmp)

    def parse(self, question):
        return self.engine.rules.parse(question, today=TODAY)

    def ask(self, question, **kw):
        res = self.engine.ask(question, today=TODAY, **kw)
        self.assertTrue(res.get("ok"), f"{question}: {res.get('error')}")
        return res


class AmongTests(RankedTestCase):
    def test_among_scopes_who_is_counted(self):
        i = self.parse(LONG)
        self.assertEqual(i.ambiguities, [])
        self.assertNotIn("consultant", i.query.dimensions)  # "among consultants" is not a fourth breakdown
        self.assertEqual(i.query.dimensions, ["client", "billing_type", "grade"])
        self.assertEqual([f.values for f in i.query.filters], [["India"]])

    def test_among_alone_is_still_a_breakdown(self):
        for question in ("Revenue among regions last quarter", "Utilization amongst the practices last month"):
            with self.subTest(question=question):
                i = self.parse(question)
                self.assertEqual(i.ambiguities, [])
                self.assertEqual(len(i.query.dimensions), 1)


class AnswerOrderTests(RankedTestCase):
    Q = "Among senior consultants and managers in Europe last quarter, show headcount, revenue and gross margin " \
        "by industry and billing type"

    def test_metrics_keep_the_order_asked(self):
        for question, expected in [(self.Q, ["headcount", "revenue", "gross_margin"]),
                                   ("gross margin and revenue by practice", ["gross_margin", "revenue"]),
                                   ("revenue and gross margin by practice", ["revenue", "gross_margin"])]:
            with self.subTest(question=question):
                self.assertEqual(self.parse(question).query.metrics, expected)

    def test_people_listed_with_a_measure_are_counted(self):
        for question, metrics, dims in [
            ("Revenue and consultants by practice last quarter", ["revenue", "headcount"], ["practice"]),
            ("Consultants by region", ["headcount"], ["region"]),
            ("Top 5 consultants by revenue last quarter", ["revenue"], ["consultant"]),
            ("Utilization by consultant last month", ["utilization"], ["consultant"]),
        ]:
            with self.subTest(question=question):
                q = self.parse(question).query
                self.assertEqual((q.metrics, q.dimensions), (metrics, dims))

    def test_people_in_several_rows_are_counted_once_and_said_so(self):
        res = self.ask(self.Q)
        total, row_sum = res["totals"]["headcount"], sum(r["headcount"] for r in res["rows"])
        people = self.raw.execute("SELECT COUNT(DISTINCT t.employee_id) FROM timesheets t JOIN employees e "
                                  "ON t.employee_id = e.employee_id WHERE e.region = 'Europe' AND e.grade IN "
                                  "('Senior Consultant', 'Manager') AND t.work_date >= ? AND t.work_date < ?",
                                  (res["query"]["time_range"]["start"], res["query"]["time_range"]["end"])).fetchone()[0]
        self.assertEqual(total, people)
        self.assertGreater(row_sum, total)  # someone works across groups: adding rows would overcount
        self.assertIn("leads with a headcount of", res["answer"])
        self.assertIn(f"Overall, headcount was {total}, revenue was", res["answer"])
        self.assertIn(f"The rows add up to {row_sum} because some appear in more than one row", res["answer"])


class RankParsingTests(RankedTestCase):
    def test_ranked_group_comes_from_the_words_after_top_n(self):
        i = self.parse("Top 5 clients by revenue in India by grade and billing type last quarter")
        self.assertEqual((i.query.rank_dimension, i.query.limit), ("client", 5))
        self.assertEqual(i.query.dimensions[0], "client")
        i = self.parse("Top 3 practices by utilization by region last quarter")
        self.assertEqual(i.query.rank_dimension, "practice")

    def test_single_group_or_no_group_stays_a_plain_top_n(self):
        for question in ("Top 5 clients by revenue last quarter", "Top 5 by revenue by client and region last quarter"):
            with self.subTest(question=question):
                self.assertIsNone(self.parse(question).query.rank_dimension)


class RankedResultTests(RankedTestCase):
    def test_top_clients_then_split_matches_plain_sql(self):
        res = self.ask(LONG)
        expected_top = [r[0] for r in self.raw.execute(
            f"SELECT {CLIENT}, SUM(t.revenue) {FROM} WHERE e.region = 'India' GROUP BY 1 ORDER BY 2 DESC LIMIT 5")]
        self.assertEqual([r["client"] for r in res["ranked"]["rows"]], expected_top)
        # Every row belongs to one of those clients, grouped in rank order.
        order = [r["client"] for r in res["rows"]]
        self.assertEqual(list(dict.fromkeys(order)), expected_top)
        # Each split matches plain SQL, and nothing is left out.
        marks = ",".join("?" * len(expected_top))
        oracle = {(c, b, g): v for c, b, g, v in self.raw.execute(
            f"SELECT {CLIENT}, {BILLING}, e.grade, SUM(t.revenue) {FROM} WHERE e.region = 'India' "
            f"AND {CLIENT} IN ({marks}) GROUP BY 1, 2, 3", expected_top)}
        got = {(r["client"], r["billing_type"], r["grade"]): r["revenue"] for r in res["rows"]}
        self.assertEqual(set(got), set(oracle))
        for key, value in oracle.items():
            self.assertAlmostEqual(got[key], value, places=6, msg=key)
        self.assertFalse(res["truncated"])

    def test_answer_names_clients_and_shares(self):
        res = self.ask(LONG)
        top = res["ranked"]["rows"]
        self.assertTrue(res["answer"].startswith(f"Top 5 clients by revenue for India"))
        self.assertIn(f"{top[0]['client']} leads", res["answer"])
        self.assertNotIn(" / ", res["answer"])  # no "Time & Materials / Client / Grade" combinations
        total = self.raw.execute(f"SELECT SUM(t.revenue) {FROM} WHERE e.region = 'India'").fetchone()[0]
        share = round(sum(r["revenue"] for r in top) / total * 100)
        self.assertIn(f"Together they account for {share}% of revenue", res["answer"])
        self.assertIn("Top 5 clients", [c["label"] for c in res["interpretation"]])
        self.assertEqual(len(res["sql"]), 4)  # rank, split, split total, population total
        self.assertEqual(res["steps"][2]["title"], "Compiled SQL")

    def test_ratio_and_bottom_n(self):
        res = self.ask("Bottom 2 practices by utilization by region last quarter")
        rows = res["ranked"]["rows"]
        self.assertLessEqual(rows[0]["utilization"], rows[1]["utilization"])
        self.assertNotIn("% of the total", res["answer"])  # shares of a ratio mean nothing

    def test_comparison_keeps_the_ranking(self):
        res = self.ask("Top 3 clients by revenue by region last quarter vs last year")
        self.assertEqual(list(dict.fromkeys(r["client"] for r in res["rows"])),
                         [r["client"] for r in res["ranked"]["rows"]])
        self.assertIn("revenue__prev", res["rows"][0])

    def test_comparison_is_in_the_answer(self):
        res = self.ask("Top 3 industries by revenue among managers and directors in India and APAC, "
                       "broken down by billing type and grade, this year vs last year")
        prev = sum(r["revenue__prev"] or 0 for r in res["rows"])
        self.assertAlmostEqual(res["totals"]["revenue__prev"], prev, places=4)
        change = res["totals"]["revenue__change"]
        self.assertIn(f"Against the same period last year, together they're {'up' if change > 0 else 'down'} "
                      f"{abs(change) * 100:.1f}%", res["answer"])
        self.assertIn("moved most", res["answer"])
        ratio = self.ask("Top 3 practices by utilization by region last quarter vs last year")["answer"]
        self.assertRegex(ratio, r"together they're (up|down) [\d.]+ pts|flat")  # points, never "moved most"
        self.assertNotIn("moved most", ratio)

    def test_edits_that_drop_the_ranked_group_fall_back_to_plain_top_n(self):
        q = self.ask(LONG)["query"]
        edited = dict(q, dimensions=["grade"])
        res = self.engine.query(edited)
        self.assertTrue(res["ok"], res)
        self.assertIsNone(res["query"]["rank_dimension"])
        self.assertNotIn("ranked", res)
        self.assertEqual(len(res["rows"]), min(5, len(res["rows"])))

    def test_http_round_trip(self):
        q = self.ask(LONG)["query"]
        with TestClient(create_app(self.reg.settings, self.reg)) as client:
            res = client.post("/api/query", json={"dataset": "delivery", "query": q}).json()
            self.assertEqual(res["query"]["rank_dimension"], "client")
            bad = client.post("/api/query", json={"dataset": "delivery", "query": dict(q, rank_dimension=7)})
            self.assertEqual(bad.status_code, 422)


if __name__ == "__main__":
    unittest.main()
