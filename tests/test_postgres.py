"""Live PostgreSQL integration. CI runs this against an isolated synthetic PostgreSQL service
(BI_TEST_POSTGRES_URL); locally it starts a private embedded server when `pgserver` is installed.
"""
import datetime as dt
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from bi import sqlguard, superstore
from bi.config import ROOT
from bi.engine import Engine
from bi.semantic import SemanticModel, SemanticQuery, TimeRange
from bi.sources import PostgresSource

logging.getLogger("bi.health").addHandler(logging.NullHandler())  # drift tests log on purpose

_server = None


def postgres_url():
    """The CI service, else an embedded server shared by this module, else None (tests skip)."""
    global _server
    if os.environ.get("BI_TEST_POSTGRES_URL"):
        return os.environ["BI_TEST_POSTGRES_URL"]
    try:
        import pgserver
        import psycopg  # noqa: F401
    except ImportError:
        return None
    if _server is None:
        _server = pgserver.get_server(tempfile.mkdtemp(prefix="bi-pg-"), cleanup_mode="delete")
    return _server.get_uri()


def tearDownModule():
    if _server is not None:
        _server.cleanup()


def requires_postgres(cls):
    return unittest.skipUnless(postgres_url(), "Set BI_TEST_POSTGRES_URL or pip install pgserver psycopg[binary]")(cls)


@requires_postgres
class PostgresChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.url = postgres_url()
        cls.admin = psycopg.connect(cls.url, autocommit=True)
        cls.schema = "qc_" + uuid.uuid4().hex
        cls.admin.execute(f"CREATE SCHEMA {cls.schema}")
        cls.admin.execute(f"CREATE TABLE {cls.schema}.facts(date DATE, team TEXT, revenue NUMERIC(18,2))")
        for row in [("2026-08-01","A",10),("2026-08-01","B",100),("2026-09-01","A",200),("2026-09-01","B",1)]:
            cls.admin.execute(f"INSERT INTO {cls.schema}.facts VALUES (%s,%s,%s)",row)
        cls.source = PostgresSource(cls.url)
        cls.engine = Engine("pg", SemanticModel({"name":"test", "base_table": cls.schema+".facts", "base_alias":"t",
            "metrics":[{"name":"revenue","label":"Revenue","sql":"SUM(t.revenue)","format":"currency","additive":True}],
            "dimensions":[{"name":"team","label":"Team","sql":"t.team"}],
            "time_dimension":{"name":"date","label":"Date","sql":"t.date"}}, cls.source.dialect), cls.source)

    @classmethod
    def tearDownClass(cls):
        cls.source.close()
        cls.admin.execute(f"DROP SCHEMA {cls.schema} CASCADE")
        cls.admin.close()

    def test_statements_have_a_deadline(self):
        (timeout,) = self.source.con.execute("SHOW statement_timeout").fetchone()
        self.assertEqual(timeout, "10s")
        with self.source.snapshot() as con:
            with self.assertRaises(Exception) as caught:
                con.execute("SET LOCAL statement_timeout = 50")
                con.execute("SELECT pg_sleep(1)")
        from bi.engine import timed_out
        self.assertTrue(timed_out(caught.exception))

    def test_values_are_bound_and_unknown_fields_refused(self):
        injected = "A'); DROP TABLE facts;--"
        r = self.engine.query({"metrics": ["revenue"], "dimensions": ["team"],
                               "filters": [{"dimension": "team", "op": "in", "values": [injected, "A"]}]})
        self.assertTrue(r["ok"], r)
        self.assertEqual([row["team"] for row in r["rows"]], ["A"])
        self.assertTrue(all("DROP" not in st["sql"] and "'A'" not in st["sql"] for st in r["sql"]))
        self.assertIn(injected, r["sql"][0]["params"])
        for bad in ({"metrics": ["revenue; DROP TABLE facts"]}, {"metrics": ["revenue"], "dimensions": ["team) OR (1=1"]},
                    {"metrics": ["revenue"], "order_by": "revenue; DELETE FROM facts"}):
            with self.subTest(bad=bad):
                self.assertFalse(self.engine.query(bad)["ok"])
        (count,) = self.admin.execute(f"SELECT COUNT(*) FROM {self.schema}.facts").fetchone()
        self.assertEqual(count, 4)

    def test_numeric_comparison(self):
        r = self.engine.query(SemanticQuery(metrics=["revenue"],dimensions=["team"],limit=1,
            time_range=TimeRange("2026-09-01","2026-10-01"),compare="previous_period"))
        self.assertTrue(r["ok"],r)
        self.assertEqual(r["rows"][0]["revenue__prev"],10)
        self.assertIsInstance(r["rows"][0]["revenue"],float)

    def test_readonly_and_statement_timeout(self):
        self.assertEqual(self.source.con.execute("SHOW default_transaction_read_only").fetchone()[0],"on")
        self.assertEqual(self.source.con.execute("SHOW statement_timeout").fetchone()[0],"10s")

    def test_why_and_date_grains(self):
        r = self.engine.query(SemanticQuery(metrics=["revenue"],explain=True,
            time_range=TimeRange("2026-09-01","2026-10-01")))
        self.assertTrue(r["ok"],r)
        self.assertEqual(sum(x["contribution"] for x in r["drivers"]["team"]),91)
        r = self.engine.query(SemanticQuery(metrics=["revenue"],time_grain="week",
            time_range=TimeRange("2026-01-01","2027-01-01")))
        self.assertTrue(r["ok"],r)


class _Stub:
    """Stands in for the on-prem model: returns whatever SQL the test sets."""
    available, sql_fallback, error = True, True, None
    model_name = "stub"
    sql = None

    def draft_sql(self, question, schema_text, dialect, today=None, failed=None):
        self.schema_text, self.dialect, self.failed = schema_text, dialect, failed
        return self.sql, "Stub draft."  # the same SQL again when asked to correct it


@requires_postgres
class SuperstorePostgresChecks(unittest.TestCase):
    """The Superstore demo on PostgreSQL gives the same answers as on SQLite."""

    @classmethod
    def setUpClass(cls):
        cls.url = postgres_url()
        cls.schema = "qc_store_" + uuid.uuid4().hex[:12]
        superstore.ensure_postgres(cls.url, cls.schema)
        cls.source = PostgresSource(cls.url, search_path=cls.schema)
        cls.source.live = False
        cls.engine = Engine("superstore", SemanticModel.load(ROOT / "semantic" / "superstore.json", cls.source.dialect),
                            cls.source)
        cls.tmp = Path(tempfile.mkdtemp())
        superstore.ensure(cls.tmp / "s.db")
        lite = __import__("bi.sources", fromlist=["SQLiteSource"]).SQLiteSource(cls.tmp / "s.db")
        cls.lite = Engine("lite", SemanticModel.load(ROOT / "semantic" / "superstore.json"), lite)

    @classmethod
    def tearDownClass(cls):
        import psycopg
        cls.source.close()
        cls.lite.source.close()
        with psycopg.connect(cls.url, autocommit=True) as con:
            con.execute(f"DROP SCHEMA {cls.schema} CASCADE")
        shutil.rmtree(cls.tmp)

    def ask(self, engine, question, **kw):
        res = engine.ask(question, today=dt.date(2026, 11, 7), **kw)
        self.assertTrue(res.get("ok"), f"{question}: {res.get('error')}")
        return res

    def test_model_health_on_postgres(self):
        self.assertTrue(self.engine.health["ok"], self.engine.health["findings"])
        self.assertIn("returns", self.engine.health["schema"])
        spec = json.loads((ROOT / "semantic" / "superstore.json").read_text())
        spec["metrics"].insert(0, {"name": "bogus", "label": "Bogus", "sql": "SUM(o.no_such_column)",
                                   "format": "number", "additive": True,
                                   "contract": {"aggregation": "sum", "unit": "count", "nulls": "ignored"}})
        broken = Engine("pg_broken", SemanticModel(spec, self.source.dialect), self.source)
        # One failing probe must not abort the session: every later definition is still checked and passes.
        self.assertEqual(set(broken.health["broken"]["metrics"]), {"bogus"})
        self.assertEqual(broken.health["errors"], 1)
        self.assertIn("Bogus can't be answered", self.ask_raw(broken, "Bogus by region")["error"])
        self.assertTrue(self.ask(broken, "Sales by region in 2021")["ok"])

    def test_drift_while_running_on_postgres(self):
        import psycopg
        e = Engine("pg_drift", SemanticModel.load(ROOT / "semantic" / "superstore.json", self.source.dialect), self.source,
                   self.tmp / "pg_drift" / "query_log.jsonl")  # a data folder, so a baseline is kept
        self.assertTrue(self.ask(e, "Sales by ship mode in 2021")["ok"])
        with psycopg.connect(self.url, autocommit=True) as admin:
            admin.execute(f"CREATE TABLE {self.schema}_seg AS SELECT row_id, segment FROM {self.schema}.orders")
            admin.execute(f"ALTER TABLE {self.schema}.orders RENAME COLUMN ship_mode TO shipping_mode")
            try:
                before = self.ask(self.lite, "Sales by ship mode in 2021")
                res = self.ask(e, "Sales by ship mode in 2021")  # fails, re-checks, follows the rename, retries
                self.assertIn("Read orders.shipping_mode in place of orders.ship_mode", " ".join(res["notes"]))
                self.assertEqual({r["ship_mode"]: round(r["sales"], 2) for r in res["rows"]},
                                 {r["ship_mode"]: round(r["sales"], 2) for r in before["rows"]})
                admin.execute(f"ALTER TABLE {self.schema}.orders DROP COLUMN segment")
                gone = self.ask_raw(e, "Sales by segment and region in 2021")  # can't be followed: left out
                self.assertEqual(gone["partial"], {"left_out": ["segment"]}, gone)
                self.assertTrue(self.ask(e, "Sales by region in 2021")["ok"])
            finally:
                admin.execute(f"ALTER TABLE {self.schema}.orders ADD COLUMN IF NOT EXISTS segment TEXT")
                admin.execute(f"UPDATE {self.schema}.orders o SET segment = s.segment FROM "
                              f"(SELECT row_id, segment FROM {self.schema}_seg) s WHERE o.row_id = s.row_id")
                admin.execute(f"ALTER TABLE {self.schema}.orders RENAME COLUMN shipping_mode TO ship_mode")
            admin.execute(f"DROP TABLE {self.schema}_seg")
        self.source.close()
        report = e.check_health(accept=True)
        self.assertTrue(report["ok"], report["findings"])
        self.assertEqual(e.renames, {})  # the original names are back

    def ask_raw(self, engine, question):
        return engine.ask(question, today=dt.date(2026, 11, 7))

    def test_ranked_top_n_matches_sqlite(self):
        question = "Top 3 sub-categories by profit among customers in the West by segment in 2021"
        pg, lite = self.ask(self.engine, question), self.ask(self.lite, question)
        self.assertEqual(pg["query"]["rank_dimension"], "sub_category")
        self.assertEqual([r["sub_category"] for r in pg["ranked"]["rows"]],
                         [r["sub_category"] for r in lite["ranked"]["rows"]])
        self.assertEqual(len(pg["rows"]), len(lite["rows"]))
        for a, b in zip(pg["rows"], lite["rows"]):
            self.assertEqual((a["sub_category"], a["segment"]), (b["sub_category"], b["segment"]))
            self.assertAlmostEqual(a["profit"], b["profit"], places=4)
        self.assertEqual(pg["answer"], lite["answer"])

    def test_load_is_complete_and_not_repeated(self):
        con = self.source.con
        self.assertEqual(con.execute("SELECT COUNT(*), COUNT(DISTINCT order_id) FROM orders").fetchone(), (9994, 5009))
        self.assertEqual(con.execute("SELECT COUNT(*) FROM returns").fetchone()[0], 296)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM orders WHERE postal_code IS NULL").fetchone()[0], 11)
        built = con.execute("SELECT built_at FROM snapshot").fetchone()[0]
        superstore.ensure_postgres(self.url, self.schema)
        self.source.close()
        self.assertEqual(self.source.con.execute("SELECT built_at FROM snapshot").fetchone()[0], built)

    def test_every_sample_question_matches_sqlite(self):
        for question in self.engine.model.sample_queries:
            with self.subTest(question=question):
                pg, lite = self.ask(self.engine, question), self.ask(self.lite, question)
                self.assertEqual(pg["type"], lite["type"])
                if pg["type"] == "result":
                    self.assertEqual(len(pg["rows"]), len(lite["rows"]))
                    for a, b in zip(pg["rows"], lite["rows"]):
                        for key, value in b.items():
                            if isinstance(value, float):
                                self.assertAlmostEqual(a[key], value, places=6, msg=key)
                            else:
                                self.assertEqual(a[key], value, key)
                else:
                    self.assertAlmostEqual(pg["current"]["value"], lite["current"]["value"], places=6)

    def test_steps_name_postgres_and_source_is_read_only(self):
        res = self.ask(self.engine, "Profit margin by category in 2021")
        self.assertIn("Ran it read-only on PostgreSQL", [s["title"] for s in res["steps"]])
        import psycopg
        with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
            self.source.con.execute("DELETE FROM returns")

    def test_guarded_fallback_on_postgres(self):
        stub = _Stub()
        self.engine.llm, original = stub, self.engine.llm
        try:
            stub.sql = "SELECT ship_mode, AVG(ship_date - order_date) AS avg_days FROM orders GROUP BY ship_mode"
            res = self.ask(self.engine, "What's the average shipping delay?", clarifications={"draft": True})
            self.assertEqual((res["type"], stub.dialect), ("draft", "postgres"))
            self.assertIn("orders: row_id INTEGER", stub.schema_text)
            self.assertEqual(len(res["rows"]), 4)
            for sql, last in [("SELECT * FROM orders o, snapshot s", "Blocked the drafted SQL"),  # caught by EXPLAIN
                              ("SELECT * FROM pg_catalog.pg_user", "Blocked the drafted SQL"),
                              ("SELECT nosuchcolumn FROM orders", "The drafted SQL failed to run")]:
                with self.subTest(sql=sql):
                    stub.sql = sql
                    res = self.engine.ask("What's the average shipping delay?", clarifications={"draft": True})
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["steps"][-1]["title"], last)
            stub.sql = "SELECT order_id FROM orders"
            res = self.ask(self.engine, "x", clarifications={"draft": True})
            self.assertEqual(len(res["rows"]), sqlguard.MAX_ROWS)
            # A failed draft must leave the connection usable.
            self.assertEqual(self.ask(self.engine, "Sales by region in 2021")["type"], "result")
        finally:
            self.engine.llm = original
