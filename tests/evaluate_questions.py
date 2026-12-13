"""Accuracy on the manager question set (REQ-09): one command, a pass rate, and every failure listed.

    python tests/evaluate_questions.py            # rules only, then with the model if BI_LOCAL_LLM_URL is set
    python tests/evaluate_questions.py --rules    # rules only

Reads docs/evaluation/manager_questions.json. Each case asks a question (or a chain of follow-ups, each building on
the previous answer as the UI does) on freshly built synthetic demo data, and checks the last answer against an
oracle: SQL written by hand against the raw tables, never the semantic model's own SQL. Writes
docs/evaluation/manager_results.csv and manager_run.json.

A case passes only when the answer has the expected kind (result, explain, clarify, not answered) and every figure
matches the oracle to 1e-6 (relative). "Asked a clarifying question" is a pass only where the case expects it.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import platform
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DOCS = ROOT / "docs" / "evaluation"

from bi.config import Settings  # noqa: E402
from bi.registry import build_registry  # noqa: E402


def _close(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)
    return math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-9)


def _placeholders(today: dt.date) -> dict:
    lm_end = today.replace(day=1)
    lm_start = (lm_end - dt.timedelta(days=1)).replace(day=1)
    return {"lm_start": lm_start.isoformat(), "lm_end": lm_end.isoformat()}


def _oracle(db: Path, sql: str, today: dt.date) -> list:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        cur = con.execute(sql.format(**_placeholders(today)))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        con.close()


def _check(case: dict, res: dict, db: Path, today: dt.date) -> str:
    """'' when the answer is right, else what was wrong."""
    kind = case["type"]
    got = res.get("type") if res.get("ok") else "error"
    text = (res.get("answer") or res.get("prompt") or res.get("error") or "")
    if kind == "not_answered":
        return "" if got in ("clarify", "error") else f"answered ({got}) a question the data can't answer: {text[:120]}"
    if got != kind:
        return f"expected {kind}, got {got}: {text[:160]}"
    for phrase in case.get("answer_contains", []):
        if phrase not in text and phrase not in " ".join(o.get("label", "") for o in res.get("options", [])):
            return f"answer lacks “{phrase}”: {text[:160]}"
    if case.get("answer_oracle"):
        value = _oracle(db, case["answer_oracle"], today)[0]
        expected = case["answer_oracle_text"].format(pct=f"{list(value.values())[0] * 100:.1f}%")
        if expected not in text:
            return f"answer lacks “{expected}”: {text[:200]}"
    if not case.get("oracle"):
        return ""
    want = _oracle(db, case["oracle"], today)
    if kind == "explain":
        w = want[0]
        for key in ("current", "previous"):
            if not _close(res[key]["value"], w[key]):
                return f"{key} {res[key]['value']} != oracle {w[key]}"
        return ""
    rows = res.get("rows") or []
    if case.get("values_only"):  # a ranking: the same values in the same order (names can tie)
        metric = list(want[0])[0]
        got_v = [r.get(metric) for r in rows]
        want_v = [r[metric] for r in want]
        if len(got_v) != len(want_v) or not all(_close(a, b) for a, b in zip(got_v, want_v)):
            return f"{metric}: {got_v} != oracle {want_v}"
        return ""
    keys = [c for c in want[0] if not any(isinstance(r[c], (int, float)) and not isinstance(r[c], bool)
                                          for r in want)] if want else []
    index = {tuple(r.get(k) for k in keys): r for r in rows}
    if len(rows) != len(want):
        return f"{len(rows)} rows, oracle has {len(want)}"
    for w in want:
        r = index.get(tuple(w[k] for k in keys))
        if r is None:
            return f"no row for {[w[k] for k in keys]}"
        for col, value in w.items():
            if col in keys:
                continue
            if not _close(r.get(col), value):
                return f"{col} for {[w[k] for k in keys]}: {r.get(col)} != oracle {value}"
    return ""


def run_cases(cases: list, data_dir: Path, today: dt.date) -> list:
    reg = build_registry(Settings(data_dir=data_dir, live=False))
    dbs = {"delivery": data_dir / "demo.db", "superstore": data_dir / "superstore.db"}
    out = []
    try:
        for case in cases:
            engine = reg.engines[case["dataset"]]
            ctx = None
            res = {}
            for question in case["ask"]:
                res = engine.ask(question, ctx, today=today)
                if res.get("ok") and res.get("query"):
                    ctx = res["query"]
            problem = _check(case, res, dbs[case["dataset"]], today)
            out.append({"id": case["id"], "dataset": case["dataset"], "question": " → ".join(case["ask"]),
                        "expected": case["type"], "got": res.get("type") if res.get("ok") else "error",
                        "engine": res.get("engine") or "", "status": "pass" if not problem else "fail",
                        "problem": problem})
    finally:
        reg.shutdown()
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rules", action="store_true", help="rules only, even if a model is configured")
    parser.add_argument("--no-write", action="store_true", help="don't write the results files")
    args = parser.parse_args(argv)
    cases = json.loads((DOCS / "manager_questions.json").read_text())["cases"]
    today = dt.date.today()
    modes = [("rules only", {"BI_LOCAL_LLM_URL": ""})]
    if os.environ.get("BI_LOCAL_LLM_URL") and not args.rules:
        modes.append(("with model", {}))
    summary, all_rows = {}, []
    for name, env in modes:
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        tmp = Path(tempfile.mkdtemp(prefix="bi-eval-"))
        try:
            rows = run_cases(cases, tmp, today)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        passed = sum(r["status"] == "pass" for r in rows)
        summary[name] = {"passed": passed, "total": len(rows), "rate": round(passed / len(rows), 4)}
        print(f"{name}: {passed}/{len(rows)} correct ({passed / len(rows):.0%})")
        for r in rows:
            if r["status"] != "pass":
                print(f"  FAIL {r['id']} {r['question']}\n       {r['problem']}")
        all_rows += [dict(r, mode=name) for r in rows]
    if not args.no_write:
        with open(DOCS / "manager_results.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["mode", "id", "dataset", "question", "expected", "got", "engine", "status",
                                              "problem"])
            w.writeheader()
            w.writerows(all_rows)
        (DOCS / "manager_run.json").write_text(json.dumps({
            "run_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "today": today.isoformat(),
            "python": platform.python_version(), "platform": platform.platform(), "cases": len(cases),
            "model": os.environ.get("BI_LOCAL_LLM_MODEL") or None, "summary": summary,
            "evidence_kind": "synthetic demo data built fresh for the run; oracles are hand-written SQL on raw tables"},
            indent=1) + "\n")
    return 0 if all(s["passed"] == s["total"] for s in summary.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
