"""Questions that need two sources: a leave tracker (an uploaded file) joined to the Delivery timesheets (SQLite) on
a declared key (semantic/links.json). Expected figures are worked out here straight from the demo database, not by
the code under test.

Run with:  python3 -m unittest discover -s tests
"""
import csv
import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.pop("BI_LOCAL_LLM_URL", None)  # tests never call a model

from bi import crosssource, data, router
from bi.config import ROOT, Settings
from bi.engine import Engine
from bi.registry import Registry
from bi.semantic import QueryError, SemanticModel
from bi.sources import SQLiteSource

TODAY = dt.date(2026, 12, 4)  # "last month" is November 2026; the tracker runs December 2026 to January 2027
PEOPLE_Q = "Which people on leave in December were underutilized last month?"
SHARE_Q = "What share of the Granite Cloud Migration team's capacity is lost to leave in January?"
HEADER = ["Employee ID", "Employee Name", "Practice", "Current Project", "Leave Type", "Start Date", "End Date",
          "Working Days", "Status"]
NOVEMBER = ("2026-11-01", "2026-12-01")
JANUARY_WORKING_DAYS = 21  # 1 January 2027 is a Friday; no public holidays


def tracker_id(employee_id: int) -> str:
    return f"E{employee_id:04d}"


class CrossSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        db = cls.tmp / "demo.db"
        data.build(db, end=TODAY)
        con = sqlite3.connect(db)
        util = {i: (n, u) for i, n, u in con.execute(
            "SELECT e.employee_id, e.employee_name, SUM(t.billable_hours) * 1.0 / SUM(t.available_hours) "
            "FROM timesheets t JOIN employees e ON e.employee_id = t.employee_id "
            "WHERE t.work_date >= ? AND t.work_date < ? GROUP BY e.employee_id", NOVEMBER)}
        cls.team = {i for (i,) in con.execute(
            "SELECT DISTINCT t.employee_id FROM timesheets t JOIN projects p ON p.project_id = t.project_id "
            "WHERE p.project_name = 'Granite Cloud Migration' AND t.work_date >= ? AND t.work_date < ?", NOVEMBER)}
        con.close()
        others = sorted((u, i) for i, (_, u) in util.items() if i not in cls.team)
        low = [i for u, i in others if 0 < u < 0.7]
        high = [i for u, i in others if u >= 0.8]
        cls.under, cls.renamed, cls.weekend_only, cls.january_only = low[:4]
        cls.busy = high[0]
        cls.g1, cls.g2 = sorted(cls.team)[:2]
        cls.util = util
        name = lambda i: util[i][0]  # noqa: E731
        rows = [
            # December: two underutilized people (one written differently in the tracker), one busy person
            [tracker_id(cls.under), name(cls.under), "Cloud", "Bench", "Annual leave", "2026-12-21", "2026-12-23", 3, "Approved"],
            [tracker_id(cls.renamed), "Someone Else", "Cloud", "Bench", "Sick leave", "2026-12-14", "2026-12-14", 1, "Approved"],
            [tracker_id(cls.busy), name(cls.busy), "ERP", "Driftwood S/4 Rollout", "Annual leave", "2026-12-21", "2026-12-22", 2, "Approved"],
            # A weekend only: a booking, but no leave day
            [tracker_id(cls.weekend_only), name(cls.weekend_only), "Cloud", "Bench", "Training", "2026-12-12", "2026-12-13", 0, "Approved"],
            # Not in Delivery at all
            ["E0999", "Pat Visitor", "Strategy", "Harbor Plan", "Annual leave", "2026-12-21", "2026-12-21", 1, "Approved"],
            # January: two Granite Cloud Migration team members (3 + 2 days) and one person not on the team
            [tracker_id(cls.g1), name(cls.g1), "Cloud", "Granite Cloud Migration", "Annual leave", "2027-01-04", "2027-01-06", 3, "Approved"],
            [tracker_id(cls.g2), name(cls.g2), "Cloud", "Granite Cloud Migration", "Sick leave", "2027-01-11", "2027-01-12", 2, "Approved"],
            [tracker_id(cls.january_only), name(cls.january_only), "Cloud", "Bench", "Annual leave", "2027-01-11", "2027-01-11", 1, "Approved"],
        ]
        path = cls.tmp / "Team Leave Tracker Dec26-Jan27.csv"
        with open(path, "w", newline="") as fh:
            csv.writer(fh).writerows([HEADER] + rows)
        cls.reg = Registry(Settings(data_dir=cls.tmp, live=False))
        cls.delivery = cls.reg.add(Engine("delivery", SemanticModel.load(ROOT / "semantic" / "professional_services.json"),
                                          SQLiteSource(db), cls.reg.log_path))
        cls.tracker = cls.reg.add_file(path)

    @classmethod
    def tearDownClass(cls):
        cls.reg.shutdown()
        shutil.rmtree(cls.tmp)

    def ask(self, question, **body):
        return self.reg.ask(dict(question=question, **body), today=TODAY)

    # ---- the two example questions ---------------------------------------------------------------------------

    def test_people_on_leave_who_were_underutilized(self):
        res = self.ask(PEOPLE_Q)
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["type"], res["shape"], res["engine"]), ("linked", "people", "rules"))
        expected = sorted([self.under, self.renamed], key=lambda i: self.util[i][1])
        self.assertEqual([r["person"] for r in res["rows"]], [self.util[i][0] for i in expected])  # Delivery's names
        for r, i in zip(res["rows"], expected):
            self.assertAlmostEqual(r["delivery_utilization"], self.util[i][1])
        self.assertEqual({r["person"]: r["leave_days"] for r in res["rows"]},
                         {self.util[self.under][0]: 3, self.util[self.renamed][0]: 1})
        self.assertIn("utilization below 70% in November 2026", res["answer"])
        self.assertIn("at least one leave day in December 2026", res["answer"])
        self.assertEqual([c["label"] for c in res["columns"]],
                         ["Consultant", "Leave days (December 2026)", "Utilization (November 2026)"])

    def test_people_left_out_are_said_so(self):
        notes = " ".join(self.ask(PEOPLE_Q)["notes"])
        # E0999 is on leave in December but has no Delivery timesheets
        self.assertIn("1 person with at least one leave day in December 2026 has no Delivery & Revenue figures", notes)
        self.assertIn("Someone Else", notes)  # same ID, different name: shown, and said
        self.assertIn("demo definition in semantic/links.json", notes)

    def test_share_of_team_capacity_lost_to_leave(self):
        res = self.ask(SHARE_Q)
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["type"], res["shape"]), ("linked", "share"))
        s = res["summary"]
        self.assertEqual((s["team_size"], s["working_days"], s["leave_days"]), (len(self.team), JANUARY_WORKING_DAYS, 5))
        self.assertAlmostEqual(s["share"], 5 / (len(self.team) * JANUARY_WORKING_DAYS))
        self.assertEqual(s["period"]["label"], "January 2027")
        self.assertEqual(s["team_period"]["label"], "November 2026")  # Delivery has no January timesheets yet
        self.assertEqual({r["person"]: r["days"] for r in res["rows"]},
                         {self.util[self.g1][0]: 3, self.util[self.g2][0]: 2})
        self.assertIn(f"5 of {len(self.team) * JANUARY_WORKING_DAYS} person-days", res["answer"])
        notes = " ".join(res["notes"])
        self.assertIn("the latest closed month", notes)
        self.assertIn("Capacity = team members × working days", notes)
        self.assertIn("1 other person", notes)  # leave in January, but not on the team
        self.assertIn("counting Approved only", notes)  # QC-06: the tracker's default is said on joined answers too

    # ---- governed and labelled ---------------------------------------------------------------------------------

    def test_answers_name_both_sources_and_the_weaker_status(self):
        res = self.ask(PEOPLE_Q)
        self.assertEqual(res["dataset"]["id"], "link:leave_delivery_people")
        self.assertTrue(res["dataset"]["routed"])
        self.assertEqual({s["id"] for s in res["sources"]}, {"delivery", self.tracker.id})
        self.assertEqual(res["definitions"]["status"], "draft")  # the tracker's model is a draft
        self.assertTrue(res["link"]["version"].startswith("1.0.0+"))
        self.assertTrue(any("draft definitions" in n for n in res["notes"]))
        sql = " ".join(st["sql"] for st in res["sql"])
        self.assertIn("timesheets", sql)
        self.assertIn("_days", sql)  # the tracker's per-day table
        titles = [st["title"] for st in res["steps"]]
        self.assertIn("Joined the two results in the app", titles)
        self.assertIsNone(res["query"])  # nothing for a follow-up to build on yet

    def test_the_question_log_names_the_link(self):
        self.ask(SHARE_Q)
        last = json.loads(self.reg.log_path.read_text().splitlines()[-1])
        self.assertEqual((last["dataset"], last["type"]), ("link:leave_delivery_people", "linked"))

    def test_a_broken_definition_on_either_side_refuses(self):
        with patch.object(Engine, "maybe_check_health"):
            saved = self.delivery.health
            self.delivery.health = {"broken": {"metrics": {"utilization": "column missing"}}}
            try:
                res = self.ask(PEOPLE_Q)
            finally:
                self.delivery.health = saved
        self.assertFalse(res["ok"])
        self.assertIn("Utilization can't be answered right now", res["error"])

    def test_other_two_source_questions_are_refused_not_guessed(self):
        llm = type(self.delivery.llm)
        with patch.object(llm, "available", new=True), \
                patch.object(llm, "_chat", side_effect=AssertionError("the local model was asked")):
            res = self.ask("utilization and leave by month")
        self.assertFalse(res["ok"])
        self.assertEqual(res["type"], "linked")
        self.assertIn("This needs both", res["error"])
        self.assertEqual(res["samples"], crosssource.SAMPLES)

    # ---- routing -----------------------------------------------------------------------------------------------

    def test_the_router_finds_two_source_questions(self):
        engines = list(self.reg.engines.values())
        for q in [PEOPLE_Q, SHARE_Q, "Which consultants with low utilization last month are on leave in January?"]:
            with self.subTest(q=q):
                plan = router.linked(self.reg.links, engines, q)
                self.assertIsNotNone(plan)
                self.assertEqual(set(plan.engines.values()), {self.delivery, self.tracker})
        plan = router.linked(self.reg.links, engines, PEOPLE_Q)
        self.assertEqual(plan.segments[plan.order[0]].strip(), "which people on leave in december were")

    def test_one_source_questions_route_as_before(self):
        engines = list(self.reg.engines.values())
        for q, expected in [("leave days in january", self.tracker), ("who is off on 24 december", self.tracker),
                            ("utilization last month", self.delivery), ("capacity by practice", self.delivery),
                            ("utilization over the last 30 days", self.delivery)]:
            with self.subTest(q=q):
                self.assertIsNone(router.linked(self.reg.links, engines, q))
                engine, clarify = router.route(engines, q, None, None, today=TODAY)
                self.assertIs(engine, expected)

    def test_a_source_the_user_picked_keeps_the_question(self):
        res = self.ask(PEOPLE_Q, dataset="delivery")
        self.assertEqual(res["dataset"]["id"], "delivery")

    def test_no_link_without_both_sources(self):
        self.assertIsNone(router.linked(self.reg.links, [self.delivery], PEOPLE_Q))
        self.assertIsNone(router.linked(self.reg.links, [self.tracker], SHARE_Q))

    def test_the_join_key_leaves_the_delivery_model_alone(self):
        link = self.reg.links[0]
        model, key = link.keyed("delivery", self.delivery)
        self.assertEqual(key, "consultant_id")
        self.assertIn("consultant_id", model.dimensions)
        self.assertNotIn("consultant_id", self.delivery.model.dimensions)  # the parser never reads "5" as a person
        self.assertFalse(self.delivery.model.review_pending)


class LinkDeclarationTests(unittest.TestCase):
    def spec(self, **change):
        spec = json.loads((ROOT / "semantic" / "links.json").read_text())["links"][0]
        spec.update(change)
        return spec

    def test_the_shipped_link_loads(self):
        links = crosssource.load_links()
        self.assertEqual([link.name for link in links], ["leave_delivery_people"])
        self.assertEqual(links[0].status, "demo")

    def test_keys_compare_by_their_digits(self):
        norm = crosssource.NORMALIZERS["digits"]
        self.assertEqual([norm(v) for v in ["E0012", 12, "emp-12", "12"]], [12] * 4)
        self.assertIsNone(norm("unknown"))
        self.assertIsNone(norm(None))

    def test_a_bad_declaration_is_refused(self):
        with self.assertRaises(QueryError):
            crosssource.Link(self.spec(key={"normalize": "fuzzy"}))
        spec = self.spec()
        spec["sides"].pop("leave")
        with self.assertRaises(QueryError):
            crosssource.Link(spec)
        spec = self.spec()
        spec["conditions"]["underutilized"]["op"] = "~"
        with self.assertRaises(QueryError):
            crosssource.Link(spec)

    def test_a_broken_link_is_left_out_of_the_file(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            path = tmp / "links.json"
            path.write_text(json.dumps({"links": [self.spec(name="Bad Name"), self.spec()]}))
            with self.assertLogs("bi.links", level="ERROR"):
                links = crosssource.load_links(path)
            self.assertEqual([link.name for link in links], ["leave_delivery_people"])
            self.assertEqual(crosssource.load_links(tmp / "missing.json"), [])
        finally:
            shutil.rmtree(tmp)

    def test_the_fingerprint_follows_the_definitions(self):
        a = crosssource.Link(self.spec())
        b = crosssource.Link(self.spec(label="Another label"))
        spec = self.spec()
        spec["conditions"]["underutilized"]["value"] = 0.6
        c = crosssource.Link(spec)
        self.assertEqual(a.version, b.version)
        self.assertNotEqual(a.version, c.version)


if __name__ == "__main__":
    unittest.main()
