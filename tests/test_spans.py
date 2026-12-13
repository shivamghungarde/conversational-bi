"""Files of bookings with a start and an end date (a leave tracker): each booking is counted on every working day it
covers, the draft model gets words people use for it, and dates are read against the data's own coverage.

Run with:  python3 -m unittest discover -s tests
"""
import csv
import datetime as dt
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.pop("BI_LOCAL_LLM_URL", None)  # tests never call a model

from bi import autosemantic, router
from bi.config import Settings
from bi.parser import parse_time
from bi.registry import Registry, build_registry
from bi.semantic import SemanticQuery, TimeRange
from bi.sources import find_span, span_days

TODAY = dt.date(2026, 12, 4)
HEADER = ["Employee ID", "Employee Name", "Practice", "Current Project", "Leave Type", "Start Date", "End Date",
          "Working Days", "Status", "Billable Project", "Backfill Arranged"]
ROWS = [
    # Across the month end: 3 working days in December (29-31), 3 in January (1, 4, 5; 2-3 is a weekend)
    ["E01", "Asha Rao", "Cloud", "Granite Migration", "Annual leave", "2026-12-29", "2027-01-05", 6, "Approved", "Yes", "No"],
    # Overlaps Asha's own booking on 4 January: still one day off for her that day
    ["E01", "Asha Rao", "Cloud", "Granite Migration", "Annual leave", "2027-01-04", "2027-01-04", 1, "Pending", "Yes", "No"],
    ["E02", "Ben Ode", "Strategy", "Harbor Plan", "Sick leave", "2027-01-11", "2027-01-12", 2, "Approved", "No", "Yes"],
    ["E03", "Chen Li", "Cloud", "Harbor Plan", "Annual leave", "2026-12-24", "2026-12-24", 1, "Approved", "No", "Yes"],
    # A weekend only: no working days, still one booking
    ["E04", "Dana Fox", "Strategy", "Kite Rollout", "Training", "2027-01-09", "2027-01-10", 0, "Approved", "Yes", "No"],
]


def _own(filters: list) -> list:
    """The filters a question asked for, without the model's default (approved bookings only, QC-06)."""
    return [f for f in filters if f != {"dimension": "status", "op": "in", "values": ["Approved"]}]


def write_tracker(folder: Path) -> Path:
    path = folder / "Team Leave Tracker Dec26-Jan27.csv"
    with open(path, "w", newline="") as fh:
        csv.writer(fh).writerows([HEADER] + ROWS)
    return path


class SpanTests(unittest.TestCase):
    def test_a_start_and_end_pair_is_found(self):
        cols = [{"name": n, "type": t} for n, t in [("leave_start", "date"), ("leave_end", "date"), ("x", "text")]]
        span = find_span(cols, [["2027-01-04", "2027-01-05", "a"]])
        self.assertEqual((span["start"], span["end"], span["subject"]), ("leave_start", "leave_end", "leave"))
        unrelated = [{"name": "order_date", "type": "date"}, {"name": "ship_date", "type": "date"}]
        self.assertIsNone(find_span(unrelated, [["2027-01-04", "2027-01-05"]]))

    def test_mostly_backwards_pairs_are_not_spans(self):
        cols = [{"name": "start_date", "type": "date"}, {"name": "end_date", "type": "date"}]
        self.assertIsNone(find_span(cols, [["2027-01-05", "2027-01-04"]] * 3))

    def test_days_are_working_days_and_shares_add_up(self):
        days = span_days("2026-12-31", "2027-01-05")  # Thu .. Tue
        self.assertEqual([d for d, *_ in days], ["2026-12-31", "2027-01-01", "2027-01-04", "2027-01-05"])
        self.assertAlmostEqual(sum(s for *_, s in days), 1.0)
        self.assertEqual(span_days("2027-01-09", "2027-01-10"), [("2027-01-09", 0, 1.0)])  # a weekend: kept once
        self.assertEqual(len(span_days("2027-01-05", "2027-01-04")), 1)  # backwards: its start day only


class TrackerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.reg = Registry(Settings(data_dir=cls.tmp, live=False))
        cls.engine = cls.reg.add_file(write_tracker(cls.tmp))
        cls.model = cls.engine.model

    @classmethod
    def tearDownClass(cls):
        cls.reg.shutdown()
        shutil.rmtree(cls.tmp)

    def ask(self, question):
        res = self.engine.ask(question, today=TODAY)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("type"), "result", res)
        return res

    def test_a_booking_counts_in_every_month_it_covers(self):
        res = self.ask("leave days by month")
        self.assertEqual({r["period"]: r["days"] for r in res["rows"]}, {"2026-12": 4, "2027-01": 5})

    def test_a_person_off_twice_on_one_day_is_one_day_off(self):
        self.assertEqual(self.ask("total leave days")["rows"][0]["days"], 9)
        self.assertEqual(self.ask("leave bookings for all statuses")["rows"][0]["row_count"], 5)

    def test_approved_bookings_are_counted_unless_asked_otherwise(self):
        # QC-06: a Pending booking is not leave yet. The default is said in the answer, and can be widened.
        res = self.ask("leave bookings")
        self.assertEqual(res["rows"][0]["row_count"], 4)
        self.assertIn({"dimension": "status", "op": "in", "values": ["Approved"]}, res["query"]["filters"])
        self.assertTrue(any(n.startswith("Counting Approved only") for n in res["notes"]))
        self.assertEqual(self.ask("leave bookings for all statuses")["rows"][0]["row_count"], 5)
        self.assertEqual(self.ask("leave bookings including pending")["rows"][0]["row_count"], 5)
        self.assertEqual(self.ask("pending leave bookings")["rows"][0]["row_count"], 1)
        by_status = self.ask("leave bookings by status")
        self.assertEqual({r["status"]: r["row_count"] for r in by_status["rows"]}, {"Approved": 4, "Pending": 1})

    def test_per_booking_numbers_are_spread_not_repeated(self):
        res = self.ask("total working days for all statuses")
        self.assertAlmostEqual(res["rows"][0]["working_days"], 10)  # the column's own total, not one per day

    def test_vocabulary(self):
        spec = self.model.spec
        days = self.model.metrics["days"]
        self.assertEqual(days["label"], "Leave days")
        self.assertIn("off", days["synonyms"])
        dims = self.model.dimensions
        self.assertIn("projects", dims["current_project"]["synonyms"])
        self.assertNotIn("project", dims["billable_project"]["synonyms"])  # a Yes/No flag
        self.assertIn("people", self.model.metrics["distinct_employee_id"]["synonyms"])
        self.assertEqual(self.model.metrics["distinct_employee_id"]["counts"], "employee_name")
        self.assertTrue(spec["base_table"].endswith('_days"'))

    def test_who_lists_names(self):
        res = self.ask("who is off on 24 december")
        self.assertEqual(res["query"]["dimensions"], ["employee_name"])
        self.assertEqual([r["employee_name"] for r in res["rows"]], ["Chen Li"])
        self.assertEqual(res["query"]["time_range"]["label"], "24 December 2026")

    def test_a_value_name_beats_a_grain_word_and_a_measure_word(self):
        res = self.ask("who is on annual leave in january")
        q = res["query"]
        self.assertEqual(_own(q["filters"]), [{"dimension": "leave_type", "op": "in", "values": ["Annual leave"]}])
        self.assertIsNone(q["time_grain"])  # "annual" is part of the leave type
        self.assertEqual(q["time_range"]["label"], "January 2027")  # the January in the data
        self.assertEqual({r["employee_name"]: r["days"] for r in res["rows"]}, {"Asha Rao": 3})
        q = self.ask("how many annual leave bookings are pending")["query"]
        self.assertEqual(q["metrics"], ["row_count"])

    def test_a_shared_value_is_settled_by_the_breakdown_named_next_to_it(self):
        res = self.ask("leave days with no backfill arranged")  # Billable Project is also "No"
        self.assertEqual(_own(res["query"]["filters"]), [{"dimension": "backfill_arranged", "op": "in", "values": ["No"]}])
        self.assertEqual(res["query"]["dimensions"], [])
        self.assertIn("for Backfill Arranged = No", res["answer"])  # not "for No"
        self.assertEqual(res["rows"][0]["days"], 6)  # Asha's six days (her second booking repeats one); Dana: a weekend

    def test_a_month_on_its_own_continues_the_conversation(self):
        first = self.ask("annual leave days by project in december")
        res = self.engine.ask("What about January?", first["query"], today=TODAY)
        self.assertEqual(res["engine"], "rules")
        self.assertEqual(res["query"]["time_range"]["label"], "January 2027")
        self.assertEqual(res["query"]["filters"], first["query"]["filters"])

    def test_filler_words_are_not_constraints(self):
        self.assertEqual(self.ask("How many leave days are booked in January?")["rows"], [{"days": 5}])

    def test_people_and_projects(self):
        self.assertEqual(self.ask("how many people are on leave in january")["rows"][0]["distinct_employee_id"], 3)
        res = self.ask("leave days by project")
        self.assertEqual(res["query"]["dimensions"], ["current_project"])


class DateTests(unittest.TestCase):
    COVER = ("2026-12-01", "2027-03-26")

    def label(self, text, coverage=COVER):
        return parse_time(text, TODAY, coverage)[0].label

    def test_months_and_quarters_without_a_year_land_in_the_data(self):
        self.assertEqual(self.label("in january"), "January 2027")
        self.assertEqual(self.label("q1"), "Q1 2027")
        self.assertEqual(self.label("in december"), "December 2026")
        self.assertEqual(self.label("in january", None), "January 2026")  # no coverage: the latest January
        self.assertEqual(self.label("in january", ("2024-01-01", "2026-11-30")), "January 2026")

    def test_days_and_periods_ahead(self):
        self.assertEqual(self.label("on 5 jan"), "5 January 2027")
        self.assertEqual(self.label("december 24th"), "24 December 2026")
        self.assertEqual(self.label("next month"), "January 2027")
        self.assertEqual(parse_time("next 2 weeks", TODAY)[0].end, "2026-12-18")
        self.assertEqual(self.label("last 30 days"), "Last 30 days")  # not "30 ..." read as a date
        self.assertEqual(parse_time("march 2027", TODAY)[0].label, "March 2027")


class ModelReadingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.reg = Registry(Settings(data_dir=cls.tmp, live=False))
        cls.engine = cls.reg.add_file(write_tracker(cls.tmp))

    @classmethod
    def tearDownClass(cls):
        cls.reg.shutdown()
        shutil.rmtree(cls.tmp)

    def run_with(self, reading: dict, question: str) -> dict:
        """What the engine does with this reading from the local model."""
        llm = type(self.engine.llm)  # the class: the engine may rebuild its interpreter when values refresh
        with patch.object(llm, "available", new=True), \
                patch.object(llm, "_chat", return_value=dict({"answerable": True, "reason": ""}, **reading)):
            return self.engine.ask(question, today=TODAY)

    def test_a_period_the_question_never_mentions_is_dropped(self):
        res = self.run_with({"metrics": ["days"], "dimensions": ["leave_type"],
                             "time_range": {"start": TODAY.isoformat(), "end": "2026-12-05", "label": "Today"}},
                            "zxqv leave split by kind of leave")
        self.assertEqual(res["engine"], "local-llm", res)
        self.assertIsNone(res["query"]["time_range"])

    def test_a_value_the_question_names_is_kept(self):
        res = self.run_with({"metrics": ["days"], "dimensions": []}, "share of Harbor Plan capacity zxqv")
        self.assertEqual(res["engine"], "local-llm", res)
        self.assertEqual(_own(res["query"]["filters"]), [{"dimension": "current_project", "op": "in", "values": ["Harbor Plan"]}])
        self.assertTrue(any("Kept the filter" in n for n in res["notes"]))

    def test_an_unusable_reading_is_refused_in_plain_words(self):
        # Nothing read by the rules either: their own "couldn't match" answer, not the validator's message
        res = self.run_with({"metrics": [], "dimensions": []}, "zxqv blorp")
        self.assertNotIn("Pick at least one metric", str(res))
        self.assertNotIn("rows", res)
        # The rules read the measure, the model's period is impossible: a plain refusal
        res = self.run_with({"metrics": ["days"], "dimensions": [],
                             "time_range": {"start": "2027-02-01", "end": "2027-01-01", "label": "x"}},
                            "leave days zxqv before the holidays")
        self.assertNotIn("must be before its end", str(res))
        self.assertNotIn("rows", res)
        # When nothing else explains it, the validator's reason is put in plain words
        from bi.engine import _plain_problem
        bad = SemanticQuery(metrics=["days"], time_range=TimeRange("2027-02-01", "2027-01-01", "x"))
        problem = self.engine._reading_problem(bad)
        self.assertEqual(_plain_problem(problem), "the period it implies doesn't make sense.")
        self.assertEqual(_plain_problem(self.engine._reading_problem(SemanticQuery(metrics=[]))),
                         "no measure in it matches one this data has.")
        self.assertIsNone(self.engine._reading_problem(SemanticQuery(metrics=["days"])))


class RoutingTests(unittest.TestCase):
    def test_leave_questions_go_to_the_tracker(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            reg = build_registry(Settings(data_dir=tmp, live=False))
            tracker = reg.add_file(write_tracker(tmp))
            for q in ["leave days in january", "who is off on 24 december", "how many bookings are pending"]:
                with self.subTest(q=q):
                    engine, clarify = router.route(list(reg.engines.values()), q, None, None, today=TODAY)
                    self.assertIsNone(clarify)
                    self.assertEqual(engine.id, tracker.id)
            reg.shutdown()
        finally:
            shutil.rmtree(tmp)


class InferTests(unittest.TestCase):
    def test_subject_from_the_file_name(self):
        self.assertEqual(autosemantic.subject_of("Team Leave Tracker Dec26-Mar27"), "leave")
        self.assertEqual(autosemantic.subject_of("Project Assignments 2027"), "project")
        self.assertIsNone(autosemantic.subject_of("Data Export 2027"))

    def test_a_plain_file_keeps_its_old_draft(self):
        cols = [{"name": "order_date", "label": "Order Date", "type": "date", "distinct": 10},
                {"name": "sales", "label": "Sales", "type": "number", "distinct": 10}]
        spec = autosemantic.infer("orders", cols, "Orders", 10)
        self.assertEqual(spec["base_table"], '"orders"')
        self.assertEqual(spec["time_dimension"]["name"], "order_date")
        self.assertEqual(next(m for m in spec["metrics"] if m["name"] == "sales")["sql"], 'SUM(t."sales")')


if __name__ == "__main__":
    unittest.main()
