"""Guarded SQL fallback (on-prem model drafts SQL the semantic model can't express) and the "Show steps" trace.

When the rules can't read a question, the local model reads it into the governed query. When even that can't express
it, the model drafts one guarded SELECT and the answer is marked Unverified (BI_SQL_FALLBACK=0 turns drafting off).

The local model is a fake OpenAI-compatible server on 127.0.0.1, so the real HTTP path is exercised.

Run with:  python3 -m unittest discover -s tests
"""
import datetime as dt
import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from bi import sqlguard
from bi.config import Settings
from bi.registry import build_registry

TODAY = dt.date(2026, 11, 7)
ALLOWED = {"orders", "returns"}
SHIP_DAYS = ("SELECT ship_mode, AVG(julianday(ship_date) - julianday(order_date)) AS avg_days "
             "FROM orders GROUP BY ship_mode ORDER BY avg_days")


class FakeLocalModel(HTTPServer):
    """Answers like an OpenAI-compatible endpoint. `sql` is what the next SQL draft returns (None: refuse; a list:
    one per draft, in order)."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.sql = SHIP_DAYS
        self.semantic = None  # what the governed reading returns (None: "can't express it")
        self.measure = None  # what the draft says the question measures (None: left out)
        self.requests = []

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        if body["response_format"]["json_schema"]["name"] == "sql_draft":
            sql = self.server.sql.pop(0) if isinstance(self.server.sql, list) else self.server.sql
            content = {"answerable": sql is not None, "sql": sql or "", "note": "Average days from order to ship."}
            if self.server.measure is not None:
                content["measure"] = self.server.measure
        elif self.server.semantic is not None and getattr(self.server, "semantic_minimal", False):
            content = dict({"answerable": True, "reason": ""}, **self.server.semantic)  # optional fields left out
        elif self.server.semantic is not None:
            content = dict({"answerable": True, "dimensions": [], "filters": [], "time_range": None,
                            "time_grain": None, "compare": None, "explain": False}, **self.server.semantic)
        else:
            content = {"answerable": False, "reason": "Not covered by the semantic model.", "metrics": [],
                       "dimensions": [], "filters": [], "time_range": None, "time_grain": None, "compare": None,
                       "explain": False}
        payload = json.dumps({"choices": [{"message": {"content": json.dumps(content)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class GuardTests(unittest.TestCase):
    def test_read_only_selects_pass(self):
        for sql in [
            "SELECT region, SUM(sales) FROM orders GROUP BY region",
            "select o.region, count(*) from orders o left join returns r on o.order_id = r.order_id group by 1;",
            "WITH yearly AS (SELECT substr(order_date, 1, 4) AS y, SUM(sales) AS s FROM orders GROUP BY y) "
            "SELECT * FROM yearly",
            "SELECT * FROM orders WHERE product_name = 'Delete; drop -- me'",
            'SELECT "region" FROM "orders"',
        ]:
            with self.subTest(sql=sql):
                self.assertNotIn(";", sqlguard.check(sql, ALLOWED)[-1:])

    def test_anything_else_is_rejected(self):
        for sql, why in [
            ("", "no SQL"), ("DELETE FROM orders", "only SELECT"), ("UPDATE orders SET sales = 0", "only SELECT"),
            ("SELECT 1; DROP TABLE orders", "one statement"), ("SELECT 1 -- hi", "comments"),
            ("SELECT /* x */ 1", "comments"), ("SELECT * INTO backup FROM orders", "INTO"),
            ("WITH x AS (DELETE FROM orders RETURNING *) SELECT * FROM x", "DELETE"),
            ("SELECT pg_sleep(10)", "pg_sleep"), ("SELECT load_extension('x')", "load_extension"),
            ("SELECT * FROM snapshot", "snapshot"), ("SELECT * FROM sqlite_master", "sqlite_master"),
            ("SELECT * FROM main.snapshot", "snapshot"), ("SELECT 'open", "not closed"),
            ("SELECT " + "1 + " * 2000 + "1", "too long"), ("PRAGMA table_info(orders)", "only SELECT"),
            ("SELECT set_config('x', 'y', false)", "SET"),
        ]:
            with self.subTest(sql=sql[:40]):
                with self.assertRaises(sqlguard.Rejected) as caught:
                    sqlguard.check(sql, ALLOWED)
                self.assertIn(why.lower(), str(caught.exception).lower())


class FallbackTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.llm = FakeLocalModel()
        threading.Thread(target=cls.llm.serve_forever, daemon=True).start()
        cls.env = patch.dict("os.environ", {"BI_LOCAL_LLM_URL": cls.llm.url, "BI_LOCAL_LLM_MODEL": "fake",
                                            "BI_SQL_FALLBACK": "1"})
        cls.env.start()
        cls.tmp = Path(tempfile.mkdtemp())
        cls.reg = build_registry(Settings(data_dir=cls.tmp, live=False))
        cls.engine = cls.reg.engines["superstore"]
        cls.raw = sqlite3.connect(cls.tmp / "superstore.db")

    @classmethod
    def tearDownClass(cls):
        cls.raw.close()
        cls.reg.shutdown()
        cls.env.stop()
        cls.llm.shutdown()
        cls.llm.server_close()
        shutil.rmtree(cls.tmp)

    def setUp(self):
        self.llm.sql = SHIP_DAYS
        self.llm.semantic = None
        self.llm.semantic_minimal = False
        self.llm.measure = None
        self.llm.requests.clear()

    def calls(self):
        return [b["response_format"]["json_schema"]["name"] for b in self.llm.requests]

    def ask(self, question, **kw):
        return self.engine.ask(question, today=TODAY, **kw)

    def draft(self, question="What's the average shipping delay?"):
        return self.ask(question, clarifications={"draft": True})


class FallbackTests(FallbackTestCase):
    def test_a_real_choice_is_still_asked_with_the_model_as_an_option(self):
        res = self.ask("How is performance?")  # a vague word with several governed meanings: the user picks
        self.assertEqual(res["type"], "clarify")
        self.assertEqual(self.calls(), [])
        self.assertEqual(res["options"][-1]["clarification"], {"draft": True})
        self.engine.llm.sql_fallback = False
        try:
            res = self.ask("How is performance?")
            self.assertNotIn({"draft": True}, [o["clarification"] for o in res["options"]])
        finally:
            self.engine.llm.sql_fallback = True

    def test_drafted_answer_is_marked_unverified_and_correct(self):
        res = self.draft()
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["type"], res["verified"], res["engine"]), ("draft", False, "local-llm-sql"))
        self.assertTrue(res["label"].startswith("Unverified"))
        expected = dict(self.raw.execute(SHIP_DAYS).fetchall())
        self.assertEqual({r["ship_mode"]: r["avg_days"] for r in res["rows"]}, expected)
        self.assertEqual([c["role"] for c in res["columns"]], ["text", "metric"])
        self.assertIn("Passed the safety check", [s["title"] for s in res["steps"]])
        self.assertEqual(res["sql"], [{"sql": SHIP_DAYS, "params": []}])

    def test_model_sees_schema_and_definitions_but_no_rows(self):
        self.draft()
        (body,) = [b for b in self.llm.requests if b["response_format"]["json_schema"]["name"] == "sql_draft"]
        prompt = json.dumps(body)
        self.assertIn("orders: row_id INTEGER", prompt)
        self.assertIn("Profit margin = SUM(o.profit)", prompt)
        self.assertNotIn("snapshot", prompt)
        for (customer,) in self.raw.execute("SELECT DISTINCT customer_name FROM orders LIMIT 50"):
            self.assertNotIn(customer, prompt)

    def test_what_the_rules_cannot_read_goes_to_the_model(self):
        for question in ("zxqv blorp", "What's the average shipping delay?",
                         "How many customers were unhappy with shipping in 2021?"):  # a word the rules can't apply
            with self.subTest(question=question):
                self.llm.requests.clear()
                res = self.ask(question)
                # Governed reading first; model-written SQL is only offered, never run without the user's choice.
                self.assertEqual(self.calls(), ["semantic_query"])
                self.assertEqual(res["type"], "clarify")
                self.assertEqual([o["clarification"] for o in res["options"]], [{"draft": True}])
                self.llm.requests.clear()
                res = self.ask(question, clarifications={"draft": True})
                self.assertEqual(self.calls(), ["sql_draft"])
                self.assertEqual((res["type"], res["verified"]), ("draft", False))
                self.assertTrue(res["label"].startswith("Unverified"))

    def test_the_models_governed_reading_is_used_when_it_can_express_the_question(self):
        self.llm.semantic = {"metrics": ["sales"], "dimensions": ["region"]}
        res = self.ask("How did the wombats do on sales across regions?")
        self.assertEqual(self.calls(), ["semantic_query"])  # no SQL drafted
        self.assertEqual((res["type"], res["engine"], res["model"]), ("result", "local-llm", "fake"))
        self.assertEqual(res["sql"], self.engine.query({"metrics": ["sales"], "dimensions": ["region"]})["sql"])

    def test_a_model_outage_falls_back_to_the_rules_answer(self):
        with patch.object(type(self.engine.llm), "interpret", side_effect=ConnectionRefusedError("down")):
            res = self.ask("How many customers were unhappy with shipping in 2021?")
        self.assertEqual(res["type"], "clarify")
        self.assertIn("‘unhappy’", res["prompt"])

    def test_draft_discloses_what_its_limits_do_not_prove(self):
        res = self.draft()
        self.assertFalse(res["verified"])
        self.assertTrue(any("don't show that it measures what you asked" in n for n in res["notes"]))

    def test_blocked_and_broken_drafts_never_run(self):
        for sql, last in [("SELECT * FROM snapshot", "Blocked the drafted SQL"),
                          ("DELETE FROM orders", "Blocked the drafted SQL"),
                          ("SELECT * FROM orders o, snapshot s", "Blocked the drafted SQL"),  # caught by SQLite itself
                          ("SELECT nosuchcolumn FROM orders", "The drafted SQL failed to run")]:
            with self.subTest(sql=sql):
                self.llm.sql = sql
                res = self.draft()
                self.assertFalse(res["ok"])
                self.assertEqual(res["steps"][-1]["title"], last)
                self.assertEqual(res["sql"][0]["sql"], sql)
        self.assertEqual(self.raw.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 9994)
        # The connection is reused: the guard must leave it working normally afterwards.
        self.assertEqual(self.ask("Sales by region in 2021")["type"], "result")
        self.assertEqual(self.engine.freshness()["coverage"]["from"], "2018-01-03")

    def drafts(self):
        return [b for b in self.llm.requests if b["response_format"]["json_schema"]["name"] == "sql_draft"]

    def test_a_draft_that_does_not_run_is_corrected_once(self):
        self.llm.sql = ["SELECT ship_mode, nosuchcolumn FROM orders", SHIP_DAYS]
        res = self.draft()
        self.assertEqual((res["type"], res["verified"]), ("draft", False), res)
        self.assertEqual(res["sql"], [{"sql": SHIP_DAYS, "params": []}])
        self.assertIn("Asked the on-prem model to correct its SQL", [s["title"] for s in res["steps"]])
        retry = self.drafts()[1]["messages"][1]["content"]
        self.assertIn("nosuchcolumn FROM orders", retry)
        self.assertIn("no such column", retry)

    def test_a_blocked_draft_is_corrected_once_and_rechecked(self):
        self.llm.sql = ["DELETE FROM orders", SHIP_DAYS]
        self.assertEqual(self.draft()["type"], "draft")
        self.llm.sql = ["DELETE FROM orders", "SELECT * FROM snapshot"]  # the correction is checked like any draft
        res = self.draft()
        self.assertFalse(res["ok"])
        self.assertEqual(res["steps"][-1]["title"], "Blocked the drafted SQL")
        self.assertEqual(self.raw.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 9994)

    def test_only_one_correction(self):
        self.llm.sql = ["SELECT nosuchcolumn FROM orders"] * 3
        res = self.draft()
        self.assertFalse(res["ok"])
        self.assertEqual(len(self.drafts()), 2)

    def test_a_measure_used_as_a_column_is_named_in_the_correction(self):
        self.llm.sql = ["SELECT region, profit_margin FROM orders GROUP BY region", SHIP_DAYS]
        self.draft()
        self.assertIn("Profit margin is not a column: write its expression SUM(o.profit)",
                      self.drafts()[1]["messages"][1]["content"])

    def test_a_slow_model_does_not_use_up_the_drafts_time_limit(self):
        now = [1000.0]
        llm = type(self.engine.llm)
        original = llm.draft_sql

        def slow(*args, **kwargs):
            now[0] += 15  # the model takes longer than the 10 s statement limit to write the query
            return original(*args, **kwargs)

        with patch("bi.sources.time.monotonic", side_effect=lambda: now[0]), patch.object(llm, "draft_sql", slow):
            res = self.draft()
        self.assertEqual(res.get("type"), "draft", res.get("steps"))

    def test_a_measure_the_data_does_not_have_is_refused_not_substituted(self):
        self.llm.measure = "customer satisfaction"  # the model would answer with some other measure in its place
        res = self.draft("What is our customer satisfaction score?")
        self.assertFalse(res["ok"])
        self.assertNotIn("rows", res)
        self.assertIn("nothing that measures satisfaction", res["error"])
        self.assertIn("Never answer with a different measure", json.dumps(self.drafts()[0]))
        self.llm.measure = "average shipping delay"  # measured from the ship and order dates: allowed
        self.assertEqual(self.draft()["type"], "draft")

    def test_follow_ups_the_rules_read_do_not_go_to_the_model(self):
        first = self.ask("Sales by region in 2021")
        self.assertEqual(first["engine"], "rules")
        for question in ("Only for Technology", "What about 2020?", "Compare with the previous year"):
            with self.subTest(question=question):
                self.llm.requests.clear()
                res = self.ask(question, context=first["query"])
                self.assertEqual((res["engine"], self.calls()), ("rules", []))
                self.assertEqual(res["query"]["dimensions"], ["region"])  # the previous breakdown is kept
        self.llm.requests.clear()
        self.ask("and zxqv", context=first["query"])  # a follow-up with words the rules can't place still goes
        self.assertIn("semantic_query", self.calls())

    def test_model_refusal_and_row_cap(self):
        self.llm.sql = None
        res = self.draft()
        self.assertFalse(res["ok"])
        self.assertIn("can't answer", res["steps"][-1]["detail"])
        self.llm.sql = "SELECT order_id, sales FROM orders"
        res = self.draft()
        self.assertEqual(len(res["rows"]), sqlguard.MAX_ROWS)
        self.assertTrue(res["truncated"])

    def test_no_local_model_means_no_draft(self):
        with patch.object(type(self.engine.llm), "available", new=False):
            res = self.draft()
        self.assertFalse(res["ok"])
        self.assertEqual(self.llm.requests, [])


class InterpreterTests(FallbackTestCase):
    """What a small local model is given: bounded output, and the period already worked out by the rules."""

    def test_no_data_values_are_sent_to_the_model(self):
        # NFR-02 / QC-14: questions and field names only. Customer, city and product names stay on this machine.
        self.llm.semantic = {"metrics": ["sales"]}
        self.engine.llm.interpret("wombat sales by customer", today=TODAY)
        sent = json.dumps(self.llm.requests[-1]["messages"])
        values = [v for d, vs in self.engine.dimension_values.items() if d in ("customer", "city", "product", "state")
                  for v in vs[:200] if len(str(v)) > 4]
        self.assertTrue(values)
        self.assertEqual([v for v in values if str(v) in sent], [])

    def test_a_measure_the_data_does_not_have_is_refused_not_swapped(self):
        # QC-10: the model reads "satisfaction" as a governed measure it does have; the reading is refused.
        self.llm.semantic = {"measure": "customer satisfaction", "metrics": ["profit"], "dimensions": ["region"]}
        res = self.ask("How satisfied were wombat customers by region in 2021?")
        self.assertNotIn(res.get("type"), ("result", "explain"), res)
        self.assertIn("satisfaction", res.get("prompt", "") + res.get("error", ""))

    def test_a_value_the_data_does_not_have_is_refused(self):
        # QC-20: an invented filter value is named as unknown, not answered as "no data".
        self.llm.semantic = {"metrics": ["sales"], "filters": [{"dimension": "region", "op": "in", "values": ["Atlantis"]}]}
        res = self.ask("wombat sales for the Atlantis zxqv")
        self.assertFalse(res.get("ok"), res)
        self.assertIn("“Atlantis” isn't a region", res["error"])

    def test_a_model_reading_is_named_in_the_answer(self):
        self.llm.semantic = {"metrics": ["sales"], "dimensions": ["region"]}
        res = self.ask("How did the wombats do on sales across regions?")
        self.assertTrue(res["answer"].startswith("Read by the on-prem model as: "), res["answer"])

    def test_the_rules_period_is_given_to_the_model_and_kept(self):
        self.llm.semantic = {"metrics": ["sales"], "time_range": {"start": "2000-01-01", "end": "2000-02-01",
                                                                  "label": "a wrong guess"}}
        query, _ = self.engine.llm.interpret("wombat sales last quarter", today=TODAY)
        # This sample data ends in 2021, so "last quarter" is the data's last quarter
        self.assertEqual((query.time_range.start, query.time_range.end), ("2021-10-01", "2022-01-01"))
        sent = self.llm.requests[0]["messages"][1]["content"]
        self.assertIn("Period: Oct 2021 to Dec 2021, the latest in the data = 2021-10-01 to 2022-01-01", sent)
        self.assertIn("The data covers 2018-01-03 to 2021-12-30.", sent)
        self.llm.semantic = {"metrics": ["sales"]}
        query, _ = self.engine.llm.interpret("wombat sales", today=TODAY)  # no period named: none invented
        self.assertIsNone(query.time_range)

    def test_all_time_is_no_period_rather_than_one_the_model_makes_up(self):
        self.llm.semantic = {"metrics": ["sales"], "time_range": {"start": "1900-01-01", "end": "2100-01-01",
                                                                  "label": "All time"}}
        query, _ = self.engine.llm.interpret("wombat sales of all time", today=TODAY)
        self.assertIsNone(query.time_range)

    def test_output_is_bounded_and_only_essentials_are_required(self):
        schema = self.engine.llm.schema
        props = schema["properties"]
        for key in ("metrics", "dimensions", "filters"):
            self.assertIn("maxItems", props[key], key)
        self.assertIn("maxItems", props["filters"]["items"]["properties"]["values"])
        self.assertEqual(set(schema["required"]), {"answerable", "reason", "measure", "metrics", "dimensions"})

    def test_a_reading_with_only_the_required_fields_is_accepted(self):
        self.llm.semantic = {"metrics": ["sales"], "dimensions": ["region"]}
        self.llm.semantic_minimal = True
        query, _ = self.engine.llm.interpret("wombat sales by region", today=TODAY)
        self.assertEqual((query.metrics, query.dimensions, query.filters), (["sales"], ["region"], []))


class SwitchedOffTests(FallbackTestCase):
    """Drafting is on by default when a local model is set; BI_SQL_FALLBACK=0 stops every path to a drafted query."""

    def interpreter(self, **env):
        import os
        with patch.dict("os.environ", dict({"BI_LOCAL_LLM_URL": self.llm.url, "BI_LOCAL_LLM_MODEL": "fake"}, **env)):
            if "BI_SQL_FALLBACK" not in env:
                os.environ.pop("BI_SQL_FALLBACK", None)
            from bi.llm import LocalInterpreter
            return LocalInterpreter(self.engine.model, {})

    def setUp(self):
        super().setUp()
        self.saved = self.engine.llm.sql_fallback
        self.engine.llm.sql_fallback = self.interpreter(BI_SQL_FALLBACK="0").sql_fallback
        # The engine rebuilds its interpreter from the environment when its value cache expires (VALUES_TTL), which
        # can happen mid-test on a slow runner: keep the switch off in the environment too, so a rebuild keeps it.
        self.env_off = patch.dict("os.environ", {"BI_SQL_FALLBACK": "0"})
        self.env_off.start()

    def tearDown(self):
        self.env_off.stop()
        self.engine.llm.sql_fallback = self.saved

    def test_on_by_default_and_off_with_zero(self):
        self.assertTrue(self.interpreter().sql_fallback)
        self.assertFalse(self.engine.llm.sql_fallback)

    def test_no_path_reaches_a_draft(self):
        cases = [("zxqv blorp", None), ("What's the average shipping delay?", None),
                 ("What's the average shipping delay?", {"draft": True})]  # an explicit request is refused too
        for question, clarifications in cases:
            with self.subTest(question=question, clarifications=clarifications):
                self.llm.requests.clear()
                res = self.ask(question, clarifications=clarifications)
                self.assertNotEqual(res.get("type"), "draft")
                self.assertNotIn("rows", res)
                self.assertNotIn({"draft": True}, [o["clarification"] for o in res.get("options", [])])
                self.assertNotIn("sql_draft", self.calls())

    def test_http_draft_request_is_refused(self):
        from fastapi.testclient import TestClient
        from bi.server import create_app
        with TestClient(create_app(self.reg.settings, self.reg)) as client:
            res = client.post("/api/ask", json={"question": "What's the average shipping delay?", "dataset": "superstore",
                                                "clarifications": {"draft": True}}).json()
        self.assertFalse(res["ok"])
        self.assertNotIn("rows", res)


class StepTests(FallbackTestCase):
    def test_result_steps(self):
        res = self.reg.ask({"question": "Profit margin by category in 2021", "dataset": "superstore"})
        titles = [s["title"] for s in res["steps"]]
        self.assertEqual(titles, ["Picked a source", "Read the question", "Matched the semantic model", "Compiled SQL",
                                  "Ran it read-only on the SQL database", "Wrote the answer"])
        self.assertIn("no language model", res["steps"][1]["detail"])
        self.assertIn("the source you picked", res["steps"][0]["detail"])

    def test_routed_and_why_steps(self):
        res = self.reg.ask({"question": "Why did return rate change in 2021 vs last year?"})
        self.assertIn("matched to your question automatically", res["steps"][0]["detail"])
        titles = [s["title"] for s in res["steps"]]
        self.assertIn("Compared two periods", titles)
        self.assertIn("Split the change by rate and mix", titles)

    def test_breakdown_edits_have_steps(self):
        res = self.reg.engines["delivery"].query({"metrics": ["revenue"], "dimensions": ["practice"]})
        self.assertEqual(res["steps"][0]["title"], "Matched the semantic model")

    def test_http_draft_clarification(self):
        from fastapi.testclient import TestClient
        from bi.server import create_app
        with TestClient(create_app(self.reg.settings, self.reg)) as client:
            res = client.post("/api/ask", json={"question": "What's the average shipping delay?", "dataset": "superstore",
                                                "clarifications": {"draft": True}}).json()
        self.assertEqual(res["type"], "draft")
        self.assertEqual(res["steps"][0]["title"], "Picked a source")


if __name__ == "__main__":
    unittest.main()
