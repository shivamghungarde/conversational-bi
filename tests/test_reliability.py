"""Failures are bounded, explicit and observable: a query past its deadline stops with an error, a lost database
makes the app not ready, and a local model outage falls back to the rules. No failure returns rows that look
like an answer.

Already covered elsewhere: admission limit (test_architecture), a bad file replacement keeps the last good file
(test_qc), schema drift (test_health), question-log failure (test_health), PostgreSQL statement_timeout
(test_postgres).

Run with:  python3 -m unittest discover -s tests
"""
import datetime as dt
import itertools
import logging
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from bi import data
from bi.config import ROOT, Settings
from bi.engine import Engine
from bi.registry import Registry
from bi.semantic import SemanticModel
from bi.server import create_app
from bi.sources import SQLiteSource

TODAY = dt.date(2026, 11, 7)
MODEL = ROOT / "semantic" / "professional_services.json"
QUERY = {"metrics": ["revenue"], "dimensions": ["practice"]}
logging.getLogger("bi.health").addHandler(logging.NullHandler())


class ReliabilityTests(unittest.TestCase):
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
        dst.execute("PRAGMA journal_mode = DELETE")
        src.close()
        dst.close()
        self.engine = Engine("delivery", SemanticModel.load(MODEL), SQLiteSource(self.db), self.dir / "log.jsonl")
        self.addCleanup(self.engine.source.close)

    def app(self):
        reg = Registry(Settings(data_dir=self.dir, demo=False, live=False))
        reg.add(self.engine)
        return TestClient(create_app(reg.settings, reg))

    def test_a_query_past_its_deadline_stops_with_an_error(self):
        clock = itertools.count(0.0, 100.0)  # each reading is 100 s later: every 10 s deadline passes at once
        with patch("bi.sources.time.monotonic", side_effect=lambda: next(clock)):
            res = self.engine.query(QUERY)
        self.assertFalse(res["ok"])
        self.assertNotIn("rows", res)
        self.assertTrue(res["timed_out"])
        self.assertIn("time limit", res["error"])
        self.assertEqual(self.engine.health["status"], "healthy")  # a timeout is not drift: no re-check ran
        self.assertTrue(self.engine.query(QUERY)["ok"])  # the connection is usable again afterwards

    def test_work_after_a_long_snapshot_gets_its_own_deadline(self):
        now = [0.0]
        with patch("bi.sources.time.monotonic", side_effect=lambda: now[0]):
            source = self.engine.source
            with source.snapshot():
                now[0] = 9.0  # the snapshot used most of its 10 seconds
            now[0] = 15.0  # past the snapshot's deadline, but a new statement should have time of its own
            (count,) = source.con.execute("SELECT COUNT(*) FROM timesheets t JOIN employees e "
                                          "ON t.employee_id = e.employee_id").fetchone()
        self.assertGreater(count, 0)

    def test_a_lost_database_is_explicit_and_not_ready(self):
        with self.app() as client:
            self.assertEqual(client.get("/api/ready").status_code, 200)
            self.engine.source.close()
            self.db.write_bytes(b"not a database")
            self.engine._health_at -= 10_000
            ready = client.get("/api/ready")
            self.assertEqual(ready.status_code, 503)
            self.assertIn(ready.json()["sources"][0]["status"], ("unhealthy", "unknown"))
            res = client.post("/api/query", json={"dataset": "delivery", "query": QUERY}).json()
            self.assertFalse(res["ok"])
            self.assertNotIn("rows", res)
            self.assertEqual(client.get("/api/health").status_code, 200)  # alive, but not ready

    def test_a_local_model_outage_falls_back_to_the_rules(self):
        llm = type(self.engine.llm)
        reading = self.engine.rules.parse("revenue by practice", today=TODAY)
        reading.confidence, reading.ambiguities = 0.2, []
        with patch.object(llm, "available", new=True), \
                patch.object(llm, "interpret", side_effect=ConnectionRefusedError("down")), \
                patch.object(type(self.engine.rules), "parse", return_value=reading):  # survives a parser rebuild
            res = self.engine.ask("revenue by practice", today=TODAY)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["engine"], "rules")
        self.assertIn("ConnectionRefusedError", " ".join(res["notes"]))
        self.assertNotIn("model", res)  # no model is credited with an answer it didn't give


if __name__ == "__main__":
    unittest.main()
