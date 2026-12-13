"""Run the assessment's scenario catalogue against the code and record what was actually shown.

    python tests/evaluate_scenarios.py

Reads docs/evaluation/scenarios.csv: the 200 stable scenario IDs, each linked to the regression tests that check its
expected behaviour on the synthetic fixtures (or to none). Runs every linked test once and writes:

  docs/evaluation/scenario_results.csv   one row per scenario: status, the tests that ran, failures, the gap left
  docs/evaluation/scenario_run.json      when, where and on what this run happened, plus a summary per gate

Status is never better than the evidence:
  Passed (code-level)         every linked test passed and they cover the scenario as written
  Partially tested            the linked tests passed but leave a stated gap (no live model, no identity, ...)
  Failed                      a linked test failed or errored
  Not Tested                  no linked test, or a linked test was skipped (e.g. no PostgreSQL here)

Code-level synthetic tests are not live-model, real-database, performance, security-penetration or legal validation.
Gates are reported separately and failures are listed by priority; nothing is averaged.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import platform
import subprocess
import sys
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs" / "evaluation"


class _Recorder(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.outcomes = {}

    def _name(self, test):
        return test.id().split("tests.", 1)[-1]

    def addSuccess(self, test):
        super().addSuccess(test)
        self.outcomes.setdefault(self._name(test), "pass")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.outcomes[self._name(test)] = "fail"

    def addError(self, test, err):
        super().addError(test, err)
        self.outcomes[self._name(test)] = "fail"

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.outcomes[self._name(test)] = f"skipped: {reason}"

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self.outcomes[self._name(test)] = "fail"


def run_python_tests(names: list) -> dict:
    sys.path.insert(0, str(ROOT))
    suite = unittest.TestSuite()
    outcomes = {}
    for name in names:
        try:
            suite.addTests(unittest.defaultTestLoader.loadTestsFromName("tests." + name))
        except (AttributeError, ImportError) as exc:
            outcomes[name] = f"fail: not found ({type(exc).__name__})"
    runner = unittest.TextTestRunner(stream=io.StringIO(), resultclass=_Recorder, verbosity=0)
    result = runner.run(suite)
    outcomes.update(result.outcomes)
    for name in names:  # a class-level skip (no PostgreSQL) reports under the class, not the test
        if name not in outcomes:
            cls = name.rsplit(".", 1)[0]
            skipped = [v for k, v in result.outcomes.items() if k.startswith(cls) and v.startswith("skipped")]
            outcomes[name] = skipped[0] if skipped else "fail: did not run"
    return outcomes


def run_ui_tests() -> str:
    try:
        done = subprocess.run(["node", str(ROOT / "tests" / "test_ui.cjs")], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"skipped: node unavailable ({type(exc).__name__})"
    return "pass" if done.returncode == 0 else "fail"


def status_of(results: list, coverage: str) -> str:
    if not results:
        return "Not Tested"
    if any(r.startswith("fail") for r in results):
        return "Failed"
    if any(r.startswith("skipped") for r in results):
        return "Not Tested"
    return "Passed (code-level)" if coverage == "full" else "Partially tested"


def git(*args) -> str:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def main() -> int:
    scenarios = list(csv.DictReader(open(DOCS / "scenarios.csv", newline="")))
    ids = [s["test_id"] for s in scenarios]
    if len(ids) != 200 or len(set(ids)) != 200:
        raise SystemExit("scenarios.csv must hold the 200 stable scenario IDs exactly once")
    linked = sorted({t for s in scenarios for t in s["linked_tests"].split(";") if t})
    outcomes = run_python_tests([t for t in linked if not t.startswith("ui:")])
    for t in linked:
        if t.startswith("ui:"):
            outcomes[t] = run_ui_tests()

    rows = []
    for s in scenarios:
        tests = [t for t in s["linked_tests"].split(";") if t]
        results = [outcomes[t] for t in tests]
        rows.append({"test_id": s["test_id"], "gate": s["gate"], "priority": s["priority"], "severity": s["severity"],
                     "title": s["title"], "status": status_of(results, s["coverage"]), "linked_tests": ";".join(tests),
                     "failed_or_skipped": ";".join(f"{t} ({r})" for t, r in zip(tests, results) if r != "pass"),
                     "gap": s["gap"]})
    with open(DOCS / "scenario_results.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    from bi.semantic import SemanticModel
    # semantic/ also holds links.json (cross-source joins), which is not a semantic model
    definitions = {p.stem: SemanticModel.load(p).version for p in sorted((ROOT / "semantic").glob("*.json"))
                   if "metrics" in json.loads(p.read_text())}
    gates = {}
    for r in rows:
        gates.setdefault(r["gate"], Counter())[r["status"]] += 1
    failures = sorted(([r["priority"], r["severity"], r["test_id"], r["title"]] for r in rows if r["status"] == "Failed"))
    run = {
        "run_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "commit": git("rev-parse", "HEAD"), "uncommitted_changes": bool(git("status", "--porcelain")),
        "python": platform.python_version(), "platform": platform.platform(),
        "definitions": definitions, "data": "synthetic fixtures generated by bi/data.py and bi/superstore.py",
        "evidence_kind": "code-level synthetic regression tests only: no live model, real database, load, "
                         "penetration or legal validation",
        "linked_tests": len(linked), "test_outcomes": dict(sorted(outcomes.items())),
        "by_gate": {g: dict(c) for g, c in sorted(gates.items())},
        "failed_scenarios": failures,
    }
    (DOCS / "scenario_run.json").write_text(json.dumps(run, indent=1) + "\n")
    totals = Counter(r["status"] for r in rows)
    print(", ".join(f"{k}: {v}" for k, v in sorted(totals.items())))
    for g, c in sorted(gates.items()):
        print(f"  {g:13} " + ", ".join(f"{k}: {v}" for k, v in sorted(c.items())))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
