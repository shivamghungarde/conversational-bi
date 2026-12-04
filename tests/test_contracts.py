"""Governed metric contracts: every metric the demo answers with has explicit, checked semantics, and its numbers
match SQL written by hand (an independent oracle), whatever the engine's own SQL looks like.

Run with:  python3 -m unittest discover -s tests
"""
import copy
import datetime as dt
import json
import logging
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from bi import autosemantic, data, health
from bi.config import ROOT, Settings
from bi.engine import Engine
from bi.registry import build_registry
from bi.semantic import CALENDAR, QueryError, SemanticModel, contract_problems
from bi.sources import SQLiteSource

TODAY = dt.date(2026, 11, 7)
MODELS = {"delivery": ROOT / "semantic" / "professional_services.json",
          "superstore": ROOT / "semantic" / "superstore.json"}
logging.getLogger("bi.health").addHandler(logging.NullHandler())

# Each metric, written again by hand from its contract (not copied from the model's SQL).
DELIVERY_FROM = "FROM timesheets t"
DELIVERY_ORACLE = {
    "revenue": "SUM(t.revenue)", "cost": "SUM(t.cost)", "gross_profit": "SUM(t.revenue) - SUM(t.cost)",
    "billable_hours": "SUM(t.billable_hours)", "available_hours": "SUM(t.available_hours)",
    "nonbillable_hours": "SUM(t.nonbillable_hours)", "headcount": "COUNT(DISTINCT t.employee_id)",
    "utilization": "SUM(t.billable_hours) / SUM(t.available_hours)",
    "bill_rate": "SUM(t.revenue) / SUM(t.billable_hours)",
    "gross_margin": "(SUM(t.revenue) - SUM(t.cost)) / SUM(t.revenue)",
}
STORE_FROM = "FROM orders o LEFT JOIN (SELECT DISTINCT order_id FROM returns) r ON o.order_id = r.order_id"
STORE_ORACLE = {
    "sales": "SUM(o.sales)", "profit": "SUM(o.profit)", "quantity": "SUM(o.quantity)",
    "profit_margin": "SUM(o.profit) / SUM(o.sales)", "orders": "COUNT(DISTINCT o.order_id)",
    "customers": "COUNT(DISTINCT o.customer_id)", "avg_order_value": "SUM(o.sales) / COUNT(DISTINCT o.order_id)",
    "avg_discount": "AVG(o.discount)",
    "returned_orders": "COUNT(DISTINCT CASE WHEN r.order_id IS NOT NULL THEN o.order_id END)",
    "return_rate": "1.0 * COUNT(DISTINCT CASE WHEN r.order_id IS NOT NULL THEN o.order_id END) "
                   "/ COUNT(DISTINCT o.order_id)",
    "returned_sales": "SUM(CASE WHEN r.order_id IS NOT NULL THEN o.sales ELSE 0 END)",
}


def spec(name="delivery"):
    return json.loads(MODELS[name].read_text())


class ContractValidationTests(unittest.TestCase):
    def test_shipped_models_have_complete_reviewed_contracts(self):
        for name in MODELS:
            with self.subTest(model=name):
                s = spec(name)
                self.assertEqual(contract_problems(s), [])
                m = SemanticModel(s)
                self.assertEqual((m.status, m.review_pending), ("demo", False))
                self.assertIsNone(s["governance"]["owner"])  # not invented: unassigned until someone owns it
                self.assertTrue(m.version.startswith("1.0.0+"))
                for metric in m.metrics.values():
                    self.assertIn(metric["contract"]["aggregation"], ("sum", "ratio", "distinct_count", "average"))
                for join in m.joins.values():
                    self.assertEqual(join["cardinality"], "many_to_one")

    def test_oracles_cover_every_shipped_metric(self):
        self.assertEqual(set(DELIVERY_ORACLE), {m["name"] for m in spec("delivery")["metrics"]})
        self.assertEqual(set(STORE_ORACLE), {m["name"] for m in spec("superstore")["metrics"]})

    def test_incomplete_or_inconsistent_contracts_fail_to_load(self):
        def metric(s, name):
            return next(m for m in s["metrics"] if m["name"] == name)

        cases = {
            "missing contract": lambda s: metric(s, "revenue").pop("contract"),
            "sum called a ratio": lambda s: metric(s, "revenue")["contract"].update(aggregation="ratio",
                                                                                     denominator="cost"),
            "ratio without denominator": lambda s: metric(s, "utilization")["contract"].pop("denominator"),
            "denominator disagrees": lambda s: metric(s, "utilization")["contract"].update(denominator="revenue"),
            "ratio marked additive": lambda s: metric(s, "utilization").update(additive=True),
            "no unit": lambda s: metric(s, "cost")["contract"].pop("unit"),
            "unknown null rule": lambda s: metric(s, "cost")["contract"].update(nulls="zero"),
            "distinct count says nothing": lambda s: metric(s, "headcount")["contract"].pop("counts_once"),
            "unsupported calendar": lambda s: s["governance"].update(calendar=dict(CALENDAR, fiscal_year_start_month=4)),
            "join cardinality missing": lambda s: s["joins"]["clients"].pop("cardinality"),
            "approved without approver": lambda s: s["governance"].update(status="approved"),
            "unknown status": lambda s: s["governance"].update(status="final"),
            "no grain": lambda s: s["governance"].pop("grain"),
        }
        for why, change in cases.items():
            with self.subTest(why):
                s = spec()
                change(s)
                with self.assertRaises(QueryError):
                    SemanticModel(s)

    def test_inferred_models_stay_drafts(self):
        columns = [{"name": "region", "label": "Region", "type": "text", "distinct": 1},
                   {"name": "amount", "label": "Amount", "type": "number", "distinct": 1},
                   {"name": "day", "label": "Day", "type": "date", "distinct": 1}]
        inferred = autosemantic.infer("sheet", columns, "Sheet", 1)
        self.assertEqual(SemanticModel(inferred).status, "draft")
        unflagged = dict(inferred)
        unflagged.pop("draft")  # deleting the flag doesn't make it reviewed
        self.assertEqual(SemanticModel(unflagged).status, "draft")
        flagged = dict(spec(), draft=True)  # a draft flag wins over a governance block
        self.assertEqual(SemanticModel(flagged).status, "draft")

    def test_definitions_hash_ignores_wording_but_not_meaning(self):
        base = SemanticModel(spec()).definitions
        s = spec()
        s["metrics"][0]["label"] = "Usage"
        s["metrics"][0]["synonyms"] = ["usage"]
        self.assertEqual(SemanticModel(s).definitions, base)
        s["metrics"][0]["sql"] = "SUM(t.billable_hours) * 1.0 / NULLIF(SUM(t.available_hours) + 1, 0)"
        changed = SemanticModel(s)
        self.assertNotEqual(changed.definitions, base)
        self.assertTrue(changed.review_pending)


class EngineContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        data.ensure(cls.tmp / "demo.db")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def engine(self, s, db=None):
        e = Engine("delivery", SemanticModel(s), SQLiteSource(db or self.tmp / "demo.db"))
        self.addCleanup(e.source.close)
        return e

    def test_answers_say_which_definitions_they_used(self):
        e = self.engine(spec())
        res = e.ask("Revenue by practice last quarter", today=TODAY)
        self.assertEqual(res["definitions"], {"version": e.model.version, "status": "demo", "review_pending": False})
        self.assertEqual(e.catalog()["definitions"]["status"], "demo")
        self.assertFalse(any("definitions" in n for n in res["notes"]))

    def test_changed_definitions_need_review(self):
        s = spec()
        next(m for m in s["metrics"] if m["name"] == "revenue")["sql"] = "SUM(t.revenue - t.cost)"
        e = self.engine(s)
        self.assertEqual(e.health["status"], "degraded")
        (finding,) = [f for f in e.health["findings"] if f["kind"] == "review"]
        self.assertIn("changed since version 1.0.0", finding["message"])
        res = e.ask("Revenue by practice last quarter", today=TODAY)
        self.assertTrue(res["definitions"]["review_pending"])
        self.assertIn("changed since they were last reviewed", " ".join(res["notes"]))
        explained = e.ask("Why did revenue change last quarter vs last year?", today=TODAY)
        self.assertIn("changed since they were last reviewed", " ".join(explained["notes"]))

    def test_drafts_are_labelled_in_answers(self):
        res = self.engine(dict(spec(), draft=True)).ask("Revenue by practice last quarter", today=TODAY)
        self.assertEqual(res["definitions"]["status"], "draft")
        self.assertIn("Draft definitions", " ".join(res["notes"]))

    def test_zero_denominator_is_blank_not_zero_or_an_error(self):
        db = self.tmp / "zero.db"
        src, dst = sqlite3.connect(self.tmp / "demo.db"), sqlite3.connect(db)
        src.backup(dst)
        dst.execute("PRAGMA journal_mode = DELETE")
        dst.execute("UPDATE timesheets SET available_hours = 0, billable_hours = 0, revenue = 0 WHERE employee_id IN "
                    "(SELECT employee_id FROM employees WHERE practice = 'Strategy')")
        dst.commit()
        src.close()
        dst.close()
        res = self.engine(spec(), db).ask("Utilization and bill rate by practice last quarter", today=TODAY)
        self.assertTrue(res["ok"], res)
        strategy = next(r for r in res["rows"] if r["practice"] == "Strategy")
        self.assertIsNone(strategy["utilization"])
        self.assertIsNone(strategy["bill_rate"])
        self.assertTrue(all(r["utilization"] for r in res["rows"] if r["practice"] != "Strategy"))


class OracleTests(unittest.TestCase):
    """Totals, groups and period boundaries against hand-written SQL."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.reg = build_registry(Settings(data_dir=cls.tmp, live=False))
        cls.raw = {"delivery": sqlite3.connect(cls.tmp / "demo.db"),
                   "superstore": sqlite3.connect(cls.tmp / "superstore.db")}

    @classmethod
    def tearDownClass(cls):
        for con in cls.raw.values():
            con.close()
        cls.reg.shutdown()
        shutil.rmtree(cls.tmp)

    def oracle(self, dataset, expr, where="", params=(), group=None):
        frm, date = (DELIVERY_FROM, "t.work_date") if dataset == "delivery" else (STORE_FROM, "o.order_date")
        expr = expr.replace("SUM(", "TOTAL(")  # SQLite's TOTAL is SUM as a float, so divisions aren't integer
        sql = (f"SELECT {group + ', ' if group else ''}{expr} {frm} WHERE {date} >= ? AND {date} < ? {where}"
               + (f" GROUP BY {group}" if group else ""))
        rows = self.raw[dataset].execute(sql, params).fetchall()
        return {r[0]: r[1] for r in rows} if group else rows[0][0]

    def run_query(self, dataset, metrics, start, end, dimensions=()):
        res = self.reg.engines[dataset].query({"metrics": metrics, "dimensions": list(dimensions),
                                               "time_range": {"start": start, "end": end, "label": "test"}})
        self.assertTrue(res["ok"], res)
        return res

    def assertClose(self, got, want, msg):
        if want is None:
            self.assertIsNone(got, msg)
        else:
            self.assertAlmostEqual(got, want, delta=max(1e-9, abs(want) * 1e-9), msg=msg)

    def test_every_metric_total_matches_the_oracle(self):
        for dataset, oracles, period in [("delivery", DELIVERY_ORACLE, ("2026-07-01", "2026-10-01")),
                                         ("superstore", STORE_ORACLE, ("2021-01-01", "2022-01-01"))]:
            res = self.run_query(dataset, list(oracles), *period)
            for name, expr in oracles.items():
                with self.subTest(dataset=dataset, metric=name):
                    self.assertClose(res["totals"][name], self.oracle(dataset, expr, params=period), name)

    def test_groups_match_and_ratios_are_not_averaged(self):
        period = ("2026-07-01", "2026-10-01")
        res = self.run_query("delivery", ["revenue", "utilization", "headcount"], *period, dimensions=["practice"])
        join = "AND t.employee_id IN (SELECT employee_id FROM employees WHERE practice = ?)"
        for row in res["rows"]:
            for metric in ("revenue", "utilization", "headcount"):
                want = self.oracle("delivery", DELIVERY_ORACLE[metric], join, period + (row["practice"],))
                self.assertClose(row[metric], want, f"{metric} {row['practice']}")
        self.assertClose(sum(r["revenue"] for r in res["rows"]), res["totals"]["revenue"], "additive rows add up")
        mean = sum(r["utilization"] for r in res["rows"]) / len(res["rows"])
        self.assertNotAlmostEqual(res["totals"]["utilization"], mean, places=6)  # weighted, not a mean of rows

    def test_left_join_keeps_unassigned_rows(self):
        period = ("2026-07-01", "2026-10-01")
        res = self.run_query("delivery", ["available_hours"], *period, dimensions=["client"])
        self.assertIn("Bench / internal", [r["client"] for r in res["rows"]])
        self.assertClose(sum(r["available_hours"] for r in res["rows"]),
                         self.oracle("delivery", "SUM(t.available_hours)", params=period), "nothing dropped")

    def test_period_boundaries_are_start_inclusive_end_exclusive(self):
        con = self.raw["delivery"]
        day = con.execute("SELECT MIN(work_date) FROM timesheets WHERE work_date >= '2026-10-01'").fetchone()[0]
        nxt = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
        one_day = self.run_query("delivery", ["available_hours"], day, nxt)["totals"]["available_hours"]
        self.assertClose(one_day, con.execute("SELECT 1.0 * SUM(available_hours) FROM timesheets WHERE work_date = ?",
                                              (day,)).fetchone()[0], "a one-day range is exactly that day")
        months = [self.run_query("delivery", ["revenue"], a, b)["totals"]["revenue"]
                  for a, b in [("2026-07-01", "2026-08-01"), ("2026-08-01", "2026-09-01"), ("2026-09-01", "2026-10-01")]]
        quarter = self.run_query("delivery", ["revenue"], "2026-07-01", "2026-10-01")["totals"]["revenue"]
        self.assertClose(sum(months), quarter, "adjacent months neither overlap nor leave gaps")

    def test_change_split_matches_the_oracle(self):
        e = self.reg.engines["delivery"]
        res = e.ask("Why did revenue change last quarter vs last year?", today=TODAY)
        self.assertEqual(res["type"], "explain", res)
        cur = (res["current"]["range"]["start"], res["current"]["range"]["end"])
        prev = (res["previous"]["range"]["start"], res["previous"]["range"]["end"])
        change = self.oracle("delivery", "SUM(t.revenue)", params=cur) - self.oracle("delivery", "SUM(t.revenue)",
                                                                                      params=prev)
        self.assertClose(res["current"]["value"] - res["previous"]["value"], change, "total change")
        for dim, members in res["drivers"].items():
            self.assertAlmostEqual(sum(m["contribution"] for m in members), change, places=4, msg=dim)


class HealthReviewTests(unittest.TestCase):
    def test_cli_status_shows_review(self):
        s = copy.deepcopy(spec())
        s["metrics"][0]["sql"] += " * 1"
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        data.ensure(tmp / "demo.db")
        model = SemanticModel(s)
        source = SQLiteSource(tmp / "demo.db")
        self.addCleanup(source.close)
        _, report, _ = health.resolve(model, source)
        self.assertEqual(report["status"], "degraded")
        self.assertEqual(report["findings"][0]["kind"], "review")


if __name__ == "__main__":
    unittest.main()
