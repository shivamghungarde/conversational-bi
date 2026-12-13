"""REQ-09 gate: every case in docs/evaluation/manager_questions.json is answered correctly by the rules.

The cases are checked against hand-written SQL on freshly built synthetic data (see tests/evaluate_questions.py,
which also reports the pass rate with a model when one is configured).
"""
import datetime as dt
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

os.environ.pop("BI_LOCAL_LLM_URL", None)

from tests.evaluate_questions import DOCS, run_cases  # noqa: E402


class ManagerQuestionTests(unittest.TestCase):
    def test_every_manager_question_is_answered_correctly(self):
        cases = json.loads((DOCS / "manager_questions.json").read_text())["cases"]
        tmp = Path(tempfile.mkdtemp())
        try:
            rows = run_cases(cases, tmp, dt.date.today())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        failures = [f"{r['id']} {r['question']}: {r['problem']}" for r in rows if r["status"] != "pass"]
        self.assertEqual(failures, [])
        self.assertGreaterEqual(len(rows), 30)


if __name__ == "__main__":
    unittest.main()
