"""Local latency baseline for governed questions on the synthetic demos. Not a capacity claim.

    python tests/benchmark.py [runs]

Asks every sample question of both demo datasets `runs` times (default 5), one at a time, through the engine,
and prints p50/p95 latency per dataset plus the machine it ran on. It measures this machine and these fixture sizes
only: no concurrency, no network, no model, no representative infrastructure.
"""
from __future__ import annotations

import datetime as dt
import json
import platform
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bi.config import Settings  # noqa: E402
from bi.registry import build_registry  # noqa: E402

TODAY = dt.date(2026, 11, 7)


def pct(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1)))]


def main(runs: int = 5) -> dict:
    tmp = Path(tempfile.mkdtemp())
    reg = build_registry(Settings(data_dir=tmp, live=False))
    try:
        out = {"machine": platform.platform(), "python": platform.python_version(), "runs": runs, "datasets": {}}
        for name, engine in reg.engines.items():
            questions = engine.model.sample_queries
            rows = engine.source.con.execute(f"SELECT COUNT(*) FROM {engine.model.spec['base_table']}").fetchone()[0]
            engine.source.close()
            times, errors = [], 0
            for _ in range(runs):
                for q in questions:
                    started = time.perf_counter()
                    res = engine.ask(q, today=TODAY)
                    times.append((time.perf_counter() - started) * 1000)
                    errors += not res.get("ok")
                    engine.source.close()
            out["datasets"][name] = {"fact_rows": rows, "questions": len(questions), "requests": len(times),
                                     "not_ok": errors, "p50_ms": round(statistics.median(times), 1),
                                     "p95_ms": round(pct(times, 95), 1), "max_ms": round(max(times), 1)}
        return out
    finally:
        reg.shutdown()
        shutil.rmtree(tmp)


if __name__ == "__main__":
    print(json.dumps(main(int(sys.argv[1]) if len(sys.argv) > 1 else 5), indent=1))
