"""Model health check: the semantic model is checked against the database whenever a source connects.

Each test changes a copy of the delivery demo database the way a real database drifts (a renamed column,
a duplicated lookup row, new or retyped columns) and checks what the agent does about it.

Run with:  python3 -m unittest discover -s tests
"""
import csv
import datetime as dt
import logging
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from bi import data, health
from bi.config import ROOT, Settings
from bi.engine import Engine
from bi.registry import Registry, build_registry
from bi.semantic import SemanticModel
from bi.server import create_app
from bi.sources import SQLiteSource

TODAY = dt.date(2026, 11, 7)
logging.getLogger("bi.health").addHandler(logging.NullHandler())  # tests check the log with assertLogs
MODEL = ROOT / "semantic" / "professional_services.json"


DUPLICATE_CLIENT = ("CREATE TABLE c2 AS SELECT * FROM clients",  # copying drops the primary key, as an ETL might
                    "INSERT INTO c2 SELECT * FROM clients WHERE client_id = (SELECT MIN(client_id) FROM clients)",
                    "DROP TABLE clients", "ALTER TABLE c2 RENAME TO clients")


class HealthTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp())
        data.ensure(cls.base / "demo.db")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=self.base))
        self.db = self.dir / "demo.db"
        src, dst = sqlite3.connect(self.base / "demo.db"), sqlite3.connect(self.db)
        src.backup(dst)
        dst.execute("PRAGMA journal_mode = DELETE")  # a plain file the read-only source can open
        src.close()
        dst.close()
        self.log = self.dir / "query_log.jsonl"
        self.engines = []

    def tearDown(self):
        for e in self.engines:
            e.source.close()

    def engine(self, spec_changes=None):
        model = SemanticModel.load(MODEL)
        for change in spec_changes or []:
            change(model.spec, model)
        e = Engine("delivery", model, SQLiteSource(self.db), self.log)
        self.engines.append(e)
        return e

    def alter(self, *statements):
        con = sqlite3.connect(self.db)
        for s in statements:
            con.execute(s)
        con.commit()
        con.close()

    def messages(self, e, level=None):
        return [f["message"] for f in e.health["findings"] if level is None or f["level"] == level]


class HealthyModelTests(HealthTestCase):
    def test_demo_models_are_healthy_and_saved_as_baseline(self):
        e = self.engine()
        self.assertTrue(e.health["ok"], e.health["findings"])
        self.assertEqual(e.health["findings"], [])
        snapshot = health.load_snapshot(self.dir / "health" / "delivery.schema.json")
        self.assertEqual(set(snapshot["columns"]), {"timesheets", "employees", "projects", "clients"})
        self.assertIn(["client_name", "TEXT"], snapshot["columns"]["clients"])
        # Values are kept only as short hashes, never as data.
        names = {n for (n,) in sqlite3.connect(self.db).execute("SELECT client_name FROM clients")}
        self.assertFalse(names & set(snapshot["fingerprints"]["clients"]["client_name"]))
        self.assertTrue(all(len(h) == 12 for h in snapshot["fingerprints"]["clients"]["client_name"]))

    def test_command_line_and_api(self):
        with patch.dict("os.environ", {"BI_DATA_DIR": str(self.dir / "cli")}):
            self.assertEqual(health.main([]), 0)
        reg = build_registry(Settings(data_dir=self.dir / "api", live=False))
        try:
            with TestClient(create_app(reg.settings, reg)) as client:
                res = client.get("/api/model/health", params={"dataset": "superstore", "refresh": True}).json()
                self.assertEqual((res["ok"], res["errors"], res["dataset"]), (True, 0, "superstore"))
                self.assertTrue(client.get("/api/model", params={"dataset": "delivery"}).json()["health"]["ok"])
        finally:
            reg.shutdown()


class DriftTests(HealthTestCase):
    def revenue_by(self, sql_expr, start, end):
        raw = sqlite3.connect(self.db)
        rows = dict(raw.execute(
            f"SELECT {sql_expr}, SUM(t.revenue) FROM timesheets t LEFT JOIN projects p ON t.project_id = p.project_id "
            "LEFT JOIN clients c ON p.client_id = c.client_id WHERE t.work_date >= ? AND t.work_date < ? GROUP BY 1",
            (start, end)).fetchall())
        raw.close()
        return rows

    def test_renamed_column_is_followed(self):
        self.engine()  # healthy baseline
        self.alter("ALTER TABLE clients RENAME COLUMN industry TO sector")
        e = self.engine()
        self.assertTrue(e.health["ok"], e.health["findings"])
        (note,) = [m for m in self.messages(e) if "is now" in m]
        self.assertIn("clients.industry is now clients.sector (detected from matching values)", note)
        self.assertFalse(any("removed or renamed" in m or "new columns" in m for m in self.messages(e)))
        res = e.ask("Revenue by industry last quarter", today=TODAY)
        self.assertTrue(res["ok"], res)
        tr = res["query"]["time_range"]
        expected = self.revenue_by("COALESCE(c.sector, 'Internal')", tr["start"], tr["end"])
        self.assertEqual({r["industry"]: round(r["revenue"], 4) for r in res["rows"]},
                         {k: round(v, 4) for k, v in expected.items()})
        self.assertIn("Read clients.sector in place of clients.industry", " ".join(res["notes"]))
        self.assertIn("Followed a renamed column", [st["title"] for st in res["steps"]])
        self.assertIn("Healthcare", e.dimension_values["industry"])  # filters by industry value work again
        self.assertTrue(e.ask("Revenue for Healthcare last quarter", today=TODAY)["ok"])
        self.assertNotIn("Read clients.sector", " ".join(e.ask("Revenue by practice last quarter", today=TODAY)["notes"]))
        # Remembered: it still works after a restart, when the new schema is already the baseline.
        again = self.engine()
        self.assertTrue(again.ask("Revenue by industry last quarter", today=TODAY)["ok"])
        self.assertIn("remembered from an earlier check", " ".join(self.messages(again)))

    def test_rename_declared_in_the_model_needs_no_baseline(self):
        self.alter("ALTER TABLE clients RENAME COLUMN industry TO sector")
        e = self.engine([lambda spec, m: spec.__setitem__("column_aliases", {"clients.industry": ["sector"]})])
        self.assertTrue(e.ask("Revenue by industry last quarter", today=TODAY)["ok"])
        self.assertIn("declared in the model", " ".join(self.messages(e)))

    def test_unsure_renames_are_not_guessed(self):
        self.engine()
        self.alter("ALTER TABLE clients RENAME COLUMN industry TO sector",
                   "ALTER TABLE clients ADD COLUMN sector_copy TEXT", "UPDATE clients SET sector_copy = sector")
        e = self.engine()
        self.assertIn("industry", e.health["broken"]["dimensions"])
        self.assertTrue(any("sector, sector_copy could each be its new name" in m for m in self.messages(e)))
        self.alter("ALTER TABLE clients DROP COLUMN sector_copy", "UPDATE clients SET sector = upper(sector)")
        self.assertIn("industry", e.check_health()["broken"]["dimensions"])  # different values: not the same column

    def test_broken_breakdown_is_left_out_not_blocking(self):
        self.alter("ALTER TABLE clients RENAME COLUMN industry TO sector")
        e = self.engine()  # no baseline: the rename can't be recognised
        self.assertIn("industry", e.health["broken"]["dimensions"])
        res = e.ask("Revenue by industry and practice last quarter", today=TODAY)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["query"]["dimensions"], ["practice"])
        self.assertEqual(res["partial"], {"left_out": ["industry"]})
        self.assertIn("I couldn't split it by industry: that field no longer matches the database", res["answer"])
        tr = res["query"]["time_range"]
        self.assertAlmostEqual(res["totals"]["revenue"],
                               sum(self.revenue_by("1", tr["start"], tr["end"]).values()), places=4)
        alone = e.ask("Revenue by industry last quarter", today=TODAY)
        self.assertTrue(alone["ok"])
        self.assertEqual(alone["query"]["dimensions"], [])
        # A filter on a broken field still blocks: answering for everyone instead would be a different number.
        filtered = e.query({"metrics": ["revenue"], "filters": [{"dimension": "industry", "values": ["Healthcare"]}]})
        self.assertTrue(filtered["needs_review"])
        why = e.ask("Why did revenue change last month?", today=TODAY)
        self.assertEqual(why["type"], "explain", why)
        self.assertNotIn("industry", [d["name"] for d in why["dimensions"]])
        self.assertIn("Left out industry", " ".join(why["notes"]))

    def test_duplicated_lookup_key_blocks_inflated_answers(self):
        self.alter(*DUPLICATE_CLIENT)
        e = self.engine()
        self.assertFalse(e.health["ok"])
        (msg,) = [m for m in self.messages(e, health.ERROR)]
        self.assertIn("Join 'clients' would multiply rows and inflate totals: 1 key appears more than once", msg)
        self.assertEqual(set(e.health["broken"]["dimensions"]), {"client", "industry"})
        # The split by client would count that client's revenue twice, so it is left out.
        res = e.ask("Revenue by client last quarter", today=TODAY)
        self.assertEqual(res["partial"], {"left_out": ["client"]})
        # Questions that never touch the clients table are still answered, and correctly.
        ok = e.ask("Revenue by practice last quarter", today=TODAY)
        self.assertTrue(ok["ok"])
        raw = sqlite3.connect(self.db)
        start, end = ok["query"]["time_range"]["start"], ok["query"]["time_range"]["end"]
        (total,) = raw.execute("SELECT SUM(revenue) FROM timesheets WHERE work_date >= ? AND work_date < ?",
                               (start, end)).fetchone()
        raw.close()
        self.assertAlmostEqual(ok["totals"]["revenue"], total, places=4)

    def test_declared_one_to_many_join_is_not_flagged(self):
        self.alter(*DUPLICATE_CLIENT)
        e = self.engine([lambda spec, m: m.joins["clients"].__setitem__("cardinality", "many")])
        self.assertTrue(e.health["ok"], e.health["findings"])

    def test_retyped_and_added_columns_are_warnings(self):
        self.engine()
        self.alter("ALTER TABLE employees ADD COLUMN cost_centre TEXT",
                   "CREATE TABLE p2 AS SELECT project_id, project_name, client_id, CAST(billing_type AS BLOB) "
                   "AS billing_type FROM projects", "DROP TABLE projects", "ALTER TABLE p2 RENAME TO projects")
        e = self.engine()
        self.assertTrue(e.health["ok"])  # nothing is broken yet, but someone should look
        warnings = self.messages(e, health.WARNING)
        self.assertTrue(any("employees has new columns (cost_centre)" in m for m in warnings), warnings)
        self.assertTrue(any("projects.billing_type changed type from TEXT" in m for m in warnings), warnings)
        self.assertTrue(e.ask("Revenue by billing type last quarter", today=TODAY)["ok"])

    def test_unreachable_database_is_one_clear_error(self):
        e = self.engine()
        self.db.unlink()
        e.source.close()
        report = e.check_health()
        self.assertEqual(report["errors"], 1)
        self.assertIn("Couldn't read the base table timesheets", report["findings"][0]["message"])
        self.assertFalse(e.ask("Revenue by practice last quarter", today=TODAY)["ok"])

    def test_broken_metric_and_missing_table(self):
        self.alter("ALTER TABLE timesheets RENAME COLUMN cost TO direct_cost")
        e = self.engine()
        self.assertEqual(set(e.health["broken"]["metrics"]), {"cost", "gross_profit", "gross_margin"})
        self.assertIn("Gross margin can't be answered", e.ask("Gross margin by practice last quarter", today=TODAY)["error"])
        self.alter("DROP TABLE clients")
        e = self.engine()
        self.assertIn("clients", e.health["broken"]["joins"])
        self.assertTrue(e.ask("Utilization by region last month", today=TODAY)["ok"])


class RunningDriftTests(HealthTestCase):
    """The database changes while the app is running."""

    def test_rename_while_running_is_followed_on_the_same_question(self):
        e = self.engine()
        before = e.ask("Revenue by industry last quarter", today=TODAY)
        self.alter("ALTER TABLE clients RENAME COLUMN industry TO sector")
        with self.assertLogs("bi.health", "WARNING") as logged:
            res = e.ask("Revenue by industry last quarter", today=TODAY)  # fails, re-checks, follows, retries
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["rows"], before["rows"])
        self.assertTrue(any("is now clients.sector" in line for line in logged.output))
        self.assertTrue(e.query({"metrics": ["revenue"], "dimensions": ["industry"]})["ok"])

    def test_query_failure_that_cant_be_followed_says_why(self):
        e = self.engine()
        self.alter("ALTER TABLE clients DROP COLUMN industry")
        with self.assertLogs("bi.health", "ERROR"):
            res = e.query({"metrics": ["revenue"], "filters": [{"dimension": "industry", "values": ["Retail"]}]})
        self.assertTrue(res["needs_review"], res)
        self.assertIn("Industry can't be answered right now", res["error"])
        partial = e.ask("Revenue by industry last quarter", today=TODAY)
        self.assertEqual(partial["partial"], {"left_out": ["industry"]})

    def test_a_write_to_the_database_is_noticed_at_once_and_so_is_recovery(self):
        e = self.engine()
        reg = Registry(Settings(data_dir=self.dir, demo=False, live=False))
        reg.add(e)
        self.alter("ALTER TABLE employees DROP COLUMN practice")
        self.assertFalse(reg.listing()[0]["health"]["ok"])  # no waiting for the interval
        self.alter("ALTER TABLE employees ADD COLUMN practice TEXT", "UPDATE employees SET practice = 'Cloud'")
        with self.assertLogs("bi.health", "WARNING") as logged:
            self.assertTrue(reg.listing()[0]["health"]["ok"])
        self.assertTrue(any("matches the database again" in line for line in logged.output))
        self.assertTrue(e.ask("Utilization by practice last month", today=TODAY)["ok"])

    def test_without_a_change_signal_the_interval_still_applies(self):
        e = self.engine()
        e.source.version = lambda: 0  # as PostgreSQL: no cheap way to see a write
        e.check_health()
        reg = Registry(Settings(data_dir=self.dir, demo=False, live=False))
        reg.add(e)
        self.alter("ALTER TABLE employees DROP COLUMN practice")
        self.assertTrue(reg.listing()[0]["health"]["ok"])  # not due yet
        e._health_at -= 10_000  # the interval passed
        self.assertFalse(reg.listing()[0]["health"]["ok"])

    def test_wrong_numbers_without_an_error_are_caught_before_the_next_answer(self):
        e = self.engine()
        q = {"metrics": ["revenue"], "dimensions": ["industry"]}
        self.assertTrue(e.query(q)["ok"])
        e.source.close()
        self.alter("UPDATE timesheets SET revenue = '$' || revenue")  # SQLite would add these up as 0
        e.maybe_check_health()
        res = e.query(q)
        self.assertFalse(res["ok"])
        self.assertNotIn("rows", res)
        self.assertIn("holds text", res["error"])

    def test_a_repeated_lookup_key_is_caught_before_the_next_answer(self):
        e = self.engine()
        self.alter("CREATE TABLE c2 AS SELECT * FROM clients", "INSERT INTO c2 SELECT * FROM clients WHERE client_id = 1",
                   "DROP TABLE clients", "ALTER TABLE c2 RENAME TO clients")
        e.maybe_check_health()
        res = e.query({"metrics": ["revenue"], "dimensions": ["industry"]})
        self.assertEqual(res.get("partial"), {"left_out": ["industry"]})  # not a doubled total

    def test_an_empty_base_table_is_unhealthy_and_says_so(self):
        e = self.engine()
        self.alter("DELETE FROM timesheets")
        e.maybe_check_health()
        self.assertEqual(e.health_summary()["status"], "unhealthy")
        self.assertTrue(any("is empty" in f["message"] for f in e.health["findings"]))
        res = e.query({"metrics": ["revenue"]})
        self.assertIn("no data at all", res["answer"])

    def test_file_source_change_triggers_recheck(self):
        e = self.engine()
        calls = []
        real = e.check_health
        e.check_health = lambda **kw: calls.append(1) or real(**kw)
        e.maybe_check_health()
        self.assertEqual(calls, [])  # nothing changed, nothing due
        e.source.version = lambda: "changed"
        e.maybe_check_health()
        self.assertEqual(calls, [1])

    def test_text_in_a_summed_column_is_caught(self):
        self.alter("UPDATE timesheets SET revenue = 'n/a' WHERE entry_id IN (SELECT entry_id FROM timesheets LIMIT 3)")
        e = self.engine()
        self.assertFalse(e.health["ok"])
        broken = set(e.health["broken"]["metrics"])
        self.assertTrue({"revenue", "bill_rate", "gross_profit", "gross_margin"} <= broken, broken)
        self.assertNotIn("utilization", broken)
        self.assertTrue(any("would add up text as zero" in m and "'n/a'" in m for m in self.messages(e)))
        self.assertTrue(e.ask("Revenue by practice last quarter", today=TODAY)["needs_review"])
        self.assertTrue(e.ask("Utilization by practice last quarter", today=TODAY)["ok"])

    def test_broken_date_field_blocks_dated_questions(self):
        self.alter("DROP INDEX idx_ts_date", "ALTER TABLE timesheets DROP COLUMN work_date")
        e = self.engine()
        res = e.ask("Revenue by practice last quarter", today=TODAY)
        self.assertIn("Dates can't be answered right now", res["error"])
        self.assertTrue(e.query({"metrics": ["revenue"], "dimensions": ["practice"]})["ok"])  # no dates needed

    def test_schema_changes_need_acceptance_except_new_columns(self):
        e = self.engine()
        self.alter("ALTER TABLE employees ADD COLUMN cost_centre TEXT")
        self.assertEqual(e.check_health()["warnings"], 1)
        self.assertEqual(e.check_health()["warnings"], 0)  # a new column is reported once, then accepted
        self.alter("ALTER TABLE employees DROP COLUMN cost_centre")
        self.assertEqual(e.check_health()["warnings"], 1)
        self.assertEqual(e.check_health()["warnings"], 1)  # a removed column keeps being reported...
        e.check_health(accept=True)  # ...until someone reviews it
        self.assertEqual(e.check_health()["warnings"], 0)

    def test_broken_model_is_never_accepted(self):
        self.engine()
        self.alter("ALTER TABLE clients DROP COLUMN industry")
        e = self.engine()
        e.check_health(accept=True)
        snapshot = health.load_snapshot(self.dir / "health" / "delivery.schema.json")
        self.assertIn(["industry", "TEXT"], snapshot["columns"]["clients"])

    def test_renamed_measure_column_is_followed(self):
        self.engine()
        self.alter("ALTER TABLE timesheets RENAME COLUMN cost TO direct_cost")
        e = self.engine()
        self.assertEqual(e.health["broken"]["metrics"], {})
        res = e.ask("Gross margin by practice last quarter", today=TODAY)
        self.assertTrue(res["ok"], res)
        self.assertIn("Read timesheets.direct_cost in place of timesheets.cost", " ".join(res["notes"]))

    def test_old_baseline_format_still_loads(self):
        path = self.dir / "health" / "delivery.schema.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"clients": [["client_id", "INTEGER"]]}')
        self.assertEqual(health.load_snapshot(path), {"columns": {"clients": [["client_id", "INTEGER"]]}, "fingerprints": {}})


class ImportedModelTests(unittest.TestCase):
    def test_imported_count_metrics_say_what_they_count(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            path = tmp / "orders.csv"
            with path.open("w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["order_date", "region", "customer_id", "sales"])
                for i in range(300):
                    w.writerow([f"2026-0{1 + i % 9}-1{i % 9}", ["East", "West"][i % 2], f"C{i % 40}", 10 + i])
            reg = Registry(Settings(data_dir=tmp, demo=False, live=False))
            e = reg.add_file(path)
            counted = e.model.metrics["distinct_customer_id"]
            self.assertEqual(counted["counts"], "customer_id")
            self.assertTrue(e.health["ok"], e.health["findings"])
            reg.shutdown()
        finally:
            shutil.rmtree(tmp)



class HealthStateTests(HealthTestCase):
    """A check that couldn't run, or a log that isn't being written, must never look like success."""

    def app(self, *engines):
        reg = Registry(Settings(data_dir=self.dir, demo=False, live=False))
        for e in engines:
            reg.add(e)
        return TestClient(create_app(reg.settings, reg))

    def test_states(self):
        e = self.engine()
        self.assertEqual((e.health["status"], e.health_summary()["status"]), ("healthy", "healthy"))
        self.alter("ALTER TABLE employees ADD COLUMN badge TEXT")
        self.assertEqual(e.check_health()["status"], "degraded")  # usable, but someone should look
        self.alter("ALTER TABLE employees DROP COLUMN practice")
        self.assertEqual(e.check_health()["status"], "unhealthy")

    def test_a_check_that_could_not_run_is_unknown_not_healthy(self):
        e = self.engine()
        with patch.object(health, "resolve", side_effect=RuntimeError("boom")), \
                self.assertLogs("bi.health", "ERROR") as logged:
            report = e.check_health()
        self.assertEqual((report["ok"], report["status"]), (False, "unknown"))
        self.assertGreater(report["errors"], 0)
        self.assertTrue(any("state is unknown" in line for line in logged.output))
        with self.app(e) as client:
            res = client.get("/api/model/health", params={"dataset": "delivery"}).json()
            self.assertEqual((res["ok"], res["status"]), (False, "unknown"))
            ready = client.get("/api/ready")
            self.assertEqual(ready.status_code, 503)
            self.assertFalse(ready.json()["ready"])
            self.assertEqual(client.get("/api/health").status_code, 200)  # liveness: the process still answers

    def test_readiness_follows_model_health(self):
        e = self.engine()
        with self.app(e) as client:
            res = client.get("/api/ready")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["sources"][0]["status"], "healthy")
            self.alter("ALTER TABLE employees ADD COLUMN badge TEXT")
            e._health_at -= 10_000
            self.assertEqual(client.get("/api/ready").status_code, 200)  # degraded still serves
            self.alter("ALTER TABLE employees DROP COLUMN practice")
            e._health_at -= 10_000
            res = client.get("/api/ready")
            self.assertEqual(res.status_code, 503)
            self.assertEqual(res.json()["sources"][0]["status"], "unhealthy")

    def test_a_log_that_is_not_written_is_reported(self):
        e = self.engine()
        e.ask("Revenue by practice last quarter", today=TODAY)
        self.assertEqual(e.audit["status"], "ok")
        blocker = self.dir / "not-a-folder"
        blocker.write_text("")
        good, e.log_path = e.log_path, blocker / "query_log.jsonl"  # the log's folder can't be created
        with self.assertLogs("bi.health", "ERROR"):
            res = e.ask("Revenue by practice last quarter", today=TODAY)
        self.assertTrue(res["ok"])  # the answer still comes back
        self.assertEqual((e.audit["status"], e.audit["failed_writes"]), ("failing", 1))
        with self.app(e) as client:
            ready = client.get("/api/ready")
            self.assertEqual(ready.status_code, 503)
            self.assertEqual(ready.json()["sources"][0]["audit"]["status"], "failing")
            self.assertEqual(client.get("/api/model/health").json()["audit"]["status"], "failing")
        e.log_path = good
        with self.assertLogs("bi.health", "WARNING") as logged:
            e.ask("Revenue by practice last quarter", today=TODAY)
        self.assertEqual(e.audit["status"], "ok")
        self.assertTrue(any("written again" in line for line in logged.output))

    def test_no_log_configured_is_disabled_not_ok(self):
        e = Engine("delivery", SemanticModel.load(MODEL), SQLiteSource(self.db), None)
        self.engines.append(e)
        self.assertEqual(e.audit["status"], "disabled")


if __name__ == "__main__":
    unittest.main()
