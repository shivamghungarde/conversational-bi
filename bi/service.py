"""Application use cases. HTTP and the UI do not construct or execute SQL."""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import shutil
import tempfile
import threading
from collections import defaultdict
from pathlib import Path

from . import router
from .registry import Registry, UPLOAD_TYPES, source_step


class BIService:
    def __init__(self, registry: Registry):
        self.registry = registry

    def query(self, body: dict) -> dict:
        engine = self.registry.get(body.get("dataset"))
        engine.maybe_check_health()
        result = engine.query(body["query"])
        result["dataset"] = dict(router.info(engine), routed=False)
        result["steps"] = [source_step(engine, False)] + result.get("steps", [])
        return result

    def upload(self, payload: bytes, filename: str, classification: str) -> dict:
        if classification != "synthetic":
            raise ValueError("Confirm this file contains synthetic data only.")
        name = Path(filename).name
        suffix = Path(name).suffix.lower()
        if suffix not in UPLOAD_TYPES or not payload:
            raise ValueError("Upload a non-empty .csv or .xlsx file containing synthetic data.")
        safe = re.sub(r"[^\w.\- ]", "_", Path(name).stem).strip()[:120] or "upload"
        folder = self.registry.data_dir / "uploads"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = folder / f"{safe}{suffix}"
        stage = Path(tempfile.mkdtemp(prefix=".stage-", dir=folder))
        staged = stage / target.name
        engine = None
        try:
            staged.write_bytes(payload)
            engine = self.registry.add_file(staged, register=False, identity=target)
            engine.source.close()
            marker = staged.with_name(staged.name + ".classification.json")
            marker.write_text(json.dumps({"classification": "synthetic"}))
            with self.registry.lock:
                os.replace(staged, target)
                os.replace(staged.with_name(staged.name + ".semantic.json"), target.with_name(target.name + ".semantic.json"))
                os.replace(marker, target.with_name(target.name + ".classification.json"))
                engine.source.path = target
                self.registry.add(engine)
        except Exception as exc:
            raise ValueError("Could not import file. Check its columns, values and size limits.") from exc
        finally:
            if engine is not None:
                engine.source.close()
            shutil.rmtree(stage, ignore_errors=True)
        return {"ok": True, "dataset": engine.id, "label": engine.model.label}


    # ---- pilot feedback and usage (REQ-13, REQ-14): local files, exported as CSV ----

    _lock = threading.Lock()

    @property
    def feedback_path(self) -> Path:
        return self.registry.data_dir / "feedback.jsonl"

    def feedback(self, body: dict) -> dict:
        entry = dict(body, ts=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
        text = json.dumps(entry, default=str)
        if len(text) > 20_000:
            raise ValueError("Feedback is too long.")
        with self._lock:
            self.registry.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.feedback_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as fh:
                fh.write(text + "\n")
        return {"ok": True}

    def _read_jsonl(self, path: Path) -> list:
        rows = []
        for p in (path.with_suffix(".previous.jsonl"), path):
            if not p.exists():
                continue
            for line in p.read_text(errors="replace").splitlines():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        return rows

    def feedback_csv(self) -> str:
        cols = ["ts", "verdict", "note", "question", "answer", "dataset", "answer_type", "engine", "definitions", "query"]
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(cols)
        for r in self._read_jsonl(self.feedback_path):
            w.writerow([_safe_cell(json.dumps(r.get(c)) if c == "query" and r.get(c) is not None else r.get(c, ""))
                        for c in cols])
        return out.getvalue()

    def usage_csv(self) -> str:
        """Questions per day by outcome, from the local question log: counts only, never question text."""
        days = defaultdict(lambda: defaultdict(int))
        for r in self._read_jsonl(self.registry.log_path):
            day = str(r.get("ts", ""))[:10]
            if not day:
                continue
            d = days[day]
            d["questions"] += 1
            kind = r.get("type")
            d["answered"] += kind in ("result", "explain", "linked") and bool(r.get("ok"))
            d["asked_back"] += kind == "clarify"
            d["declined_or_error"] += not r.get("ok")
            d["unverified_drafts"] += kind == "draft"
            d["read_by_model"] += r.get("engine") in ("local-llm", "local-llm-sql")
        for r in self._read_jsonl(self.feedback_path):
            day = str(r.get("ts", ""))[:10]
            if day:
                days[day][f"marked_{r.get('verdict')}"] += 1
        cols = ["date", "questions", "answered", "asked_back", "declined_or_error", "unverified_drafts", "read_by_model",
                "marked_right", "marked_wrong"]
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(cols)
        for day in sorted(days):
            w.writerow([day] + [int(days[day][c]) for c in cols[1:]])
        return out.getvalue()


def _safe_cell(value) -> str:
    """Spreadsheet-safe text: a cell starting with = + - @ is not run as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if re.match(r"^\s*[=+\-@]", text) else text
