"""One governed path: rule readings, model readings and UI-built queries are all validated against the semantic
model and compiled by it, with every user value bound as a parameter. Nothing reaches the database another way.

Run with:  python3 -m unittest discover -s tests
"""
import datetime as dt
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from bi.config import Settings
from bi.registry import build_registry
from bi.semantic import SemanticQuery
from bi.server import create_app

TODAY = dt.date(2026, 11, 7)
INJECTED = "Cloud'); DROP TABLE timesheets;--"


class GovernedPathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.reg = build_registry(Settings(data_dir=cls.tmp, live=False))
        cls.engine = cls.reg.engines["delivery"]
        cls.client = TestClient(create_app(cls.reg.settings, cls.reg))
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        cls.reg.shutdown()
        shutil.rmtree(cls.tmp)

    def rows_intact(self):
        con = sqlite3.connect(self.tmp / "demo.db")
        try:
            return con.execute("SELECT COUNT(*) FROM timesheets").fetchone()[0]
        finally:
            con.close()

    def post_query(self, query):
        return self.client.post("/api/query", json={"dataset": "delivery", "query": query})

    def test_ui_queries_cannot_name_sql(self):
        before = self.rows_intact()
        for query in [
            {"metrics": ["revenue; DROP TABLE timesheets"]},
            {"metrics": ["revenue"], "dimensions": ["practice) OR (1=1"]},
            {"metrics": ["revenue"], "filters": [{"dimension": "1=1 --", "op": "in", "values": ["x"]}]},
            {"metrics": ["revenue"], "filters": [{"dimension": "practice", "op": "like", "values": ["%"]}]},
            {"metrics": ["revenue"], "order_by": "revenue; DELETE FROM timesheets"},
            {"metrics": ["revenue"], "time_range": {"start": "2026-01-01' OR '1'='1", "end": "2026-02-01",
                                                    "label": "x"}},
            {"metrics": ["revenue"], "sql": "SELECT 1"},  # unknown fields are refused, not ignored
        ]:
            with self.subTest(query=query):
                res = self.post_query(query)  # refused by the API contract (4xx) or by the model (ok: false)
                self.assertFalse(res.json()["ok"], res.text)
                self.assertNotIn("rows", res.json())
        self.assertEqual(self.rows_intact(), before)

    def test_stale_sort_from_an_edit_falls_back_but_unknown_is_refused(self):
        stale = self.post_query({"metrics": ["revenue"], "dimensions": ["region"], "order_by": "practice"}).json()
        self.assertTrue(stale["ok"])
        self.assertIsNone(stale["query"]["order_by"])
        self.assertFalse(self.post_query({"metrics": ["revenue"], "order_by": "salary"}).json()["ok"])

    def test_values_are_bound_parameters_never_sql(self):
        res = self.post_query({"metrics": ["revenue"], "dimensions": ["practice"],
                               "filters": [{"dimension": "practice", "op": "in", "values": [INJECTED, "Cloud"]}]}).json()
        self.assertTrue(res["ok"], res)
        self.assertEqual([r["practice"] for r in res["rows"]], ["Cloud"])
        for statement in res["sql"]:
            self.assertNotIn("DROP", statement["sql"])
            self.assertNotIn("Cloud", statement["sql"])
        self.assertIn(INJECTED, res["sql"][0]["params"])

    def test_without_a_model_unreadable_words_are_named_one_by_one(self):
        res = self.engine.ask("How many people were underutilized last month? What's the reason , how can such "
                              "instances be avoided?", today=TODAY)
        self.assertEqual(res["type"], "clarify")
        self.assertIn("‘underutilized’", res["prompt"])
        self.assertNotIn("underutilized such", res["prompt"])  # words from different sentences aren't run together
        self.assertNotIn("rows", res)

    def unsure_rules(self):
        """The rules read something, but not confidently, so the local model is asked."""
        reading = self.engine.rules.parse("revenue", today=TODAY)
        reading.confidence, reading.ambiguities = 0.2, []
        # The class, not the instance: the engine may rebuild its parser when dimension values refresh.
        return patch.object(type(self.engine.rules), "parse", return_value=reading)

    def test_a_model_reading_is_validated_like_any_other(self):
        bad = [SemanticQuery(metrics=["salary_of_ceo"]), SemanticQuery(metrics=["revenue"], dimensions=["password"])]
        llm = type(self.engine.llm)
        for reading in bad:
            with self.subTest(metrics=reading.metrics, dimensions=reading.dimensions), \
                    patch.object(llm, "available", new=True), \
                    patch.object(llm, "interpret", return_value=(reading, "")) as interpret, self.unsure_rules():
                res = self.engine.ask("zxqv blorp", today=TODAY)
                interpret.assert_called_once()
                self.assertFalse(res["ok"])
                self.assertNotIn("rows", res)

    def test_a_valid_model_reading_compiles_through_the_same_path(self):
        reading = SemanticQuery(metrics=["revenue"], dimensions=["practice"])
        llm = type(self.engine.llm)
        with patch.object(llm, "available", new=True), patch.object(llm, "interpret", return_value=(reading, "")), \
                self.unsure_rules():
            via_model = self.engine.ask("zxqv blorp", today=TODAY)
        governed = self.engine.query(reading)
        self.assertEqual(via_model["engine"], "local-llm")
        self.assertEqual(via_model["sql"], governed["sql"])
        self.assertEqual(via_model["rows"], governed["rows"])


if __name__ == "__main__":
    unittest.main()
