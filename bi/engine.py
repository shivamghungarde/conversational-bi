"""The agent: question -> interpretation -> (clarify | governed query | driver analysis) -> answer."""
from __future__ import annotations

import copy
import hashlib
import datetime as dt
import json
import re
import logging
import threading
import time
import sqlite3
import os
from functools import wraps
from pathlib import Path

from . import explain, health, narrate, sqlguard
from .llm import LocalInterpreter
from .parser import RuleParser, data_anchor, default_trend_range, _add_months, _month_start, _quarter_start
from .semantic import Filter, QueryError, SemanticModel, SemanticQuery, TimeRange, run

CONFIDENT = 0.5
DRAFT_LABEL = "Unverified: written by the on-prem model, not by the governed definitions"
VALUES_TTL = 60  # seconds before re-reading dimension values from a live database


_LOG_LOCK = threading.Lock()


GENERIC_SOURCE_ERROR = "The data or query could not be read. Check its structure and source schema."
TIMEOUT_ERROR = ("The query ran past its time limit and was stopped, so there is no answer. "
                 "Narrow the period or the breakdown and try again.")
HEALTH_INTERVAL = float(os.environ.get("BI_HEALTH_INTERVAL", "300"))  # seconds between automatic re-checks; 0: off
log = logging.getLogger("bi.health")


def timed_out(exc: BaseException) -> bool:
    """The database stopped the statement at its deadline (SQLite's progress handler, Postgres statement_timeout)."""
    if isinstance(exc, sqlite3.OperationalError) and "interrupted" in str(exc):
        return True
    return type(exc).__name__ == "QueryCanceled"


class SourceFailure(Exception):
    """The database refused a governed query: re-check the model once the snapshot is closed."""

    def __init__(self, q, started: float):
        super().__init__("source failure")
        self.q, self.started = q, started


def _plain_problem(problem: str) -> str:
    """Validation messages are written for the query builder; say what they mean for a question."""
    if "at least one metric" in problem:
        return "no measure in it matches one this data has."
    if "Time range" in problem or "Invalid isoformat" in problem:
        return "the period it implies doesn't make sense."
    return problem[0].lower() + problem[1:] if problem else "it didn't fit the data."


def guarded(snapshot=False):
    def decorate(fn):
        @wraps(fn)
        def wrapped(self, *args, **kwargs):
            try:
                if snapshot:
                    with self.source.snapshot():
                        return fn(self, *args, **kwargs)
                return fn(self, *args, **kwargs)
            except SourceFailure as failure:
                return self._after_failure(failure)
            except (ValueError, TypeError, AttributeError, KeyError, OverflowError, sqlite3.Error) as exc:
                message = str(exc) if isinstance(exc, (QueryError, ValueError)) else GENERIC_SOURCE_ERROR
                return {"ok": False, "error": message, "elapsed_ms": 0}
        return wrapped
    return decorate


class Engine:
    def __init__(self, dataset_id: str, model: SemanticModel, source, log_path: Path | None = None):
        self.id = dataset_id
        self.base_model = model  # as written; self.model may read renamed columns under their new names
        self.model = model
        self.renames: dict = {}
        self._working = None
        self._retry = threading.local()
        self.source = source
        self.log_path = log_path
        self._log_lock = threading.Lock()
        self._values_lock = threading.Lock()
        self._values_key = None
        self.health = None
        # Whether the question log is being written. A failed write never blocks an answer, but it is reported.
        self.audit = {"status": "ok" if log_path else "disabled", "failed_writes": 0, "last_failure": None,
                      "reason": None}
        self._health_lock = threading.Lock()
        self._health_at = 0.0
        self._health_version = None
        self._refresh_values(force=True)
        self.check_health()
        self.source.close()

    # ---- model health ------------------------------------------------------
    def _snapshot_path(self):
        return self.log_path.parent / "health" / f"{self.id}.schema.json" if self.log_path else None

    def _renames_path(self):
        return self.log_path.parent / "health" / f"{self.id}.renames.json" if self.log_path else None

    def _remembered(self) -> dict:
        path = self._renames_path()
        try:
            return json.loads(path.read_text()) if path and path.exists() else {}
        except (OSError, ValueError):
            return {}

    def _remember(self, renames: dict) -> None:
        """Keep learned renames, so they still apply after the new schema becomes the baseline."""
        path = self._renames_path()
        known = self._remembered()
        merged = dict(known)
        for (table, old), new in renames.items():
            merged[f"{table}.{old}"] = [new] + [c for c in known.get(f"{table}.{old}", []) if c != new]
        if path and merged != known:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(merged, indent=1))

    def check_health(self, accept: bool = False) -> dict:
        """Does the model still match the database? Also the baseline for spotting schema changes.
        Never raises: a check that can't run is itself reported."""
        with self._health_lock:
            try:  # taken first: a write during the check is then noticed next time, not missed
                version = self.source.version()
            except Exception:
                version = None
            path = self._snapshot_path()
            active, renames = self.model, self.renames
            try:
                active, report, renames = health.resolve(self.base_model, self.source, health.load_snapshot(path),
                                                         self._remembered())
                self._remember(renames)
                health.save_snapshot(path, report, accept=accept)
            except Exception as exc:  # the check itself failed: the state is unknown, never healthy
                report = health.unknown(health._reason(exc))
            if renames != self.renames:
                self.model, self.renames = active, renames
                self._values_key = None  # re-read breakdown values (and rebuild the parser) under the new names
            self._working = None
            before = {f["message"] for f in (self.health or {}).get("findings", [])}
            for f in report["findings"]:
                if f["message"] not in before:  # log each problem once, not on every re-check
                    (log.error if f["level"] == health.ERROR else log.warning)("%s: %s", self.id, f["message"])
            if self.health and not self.health.get("ok") and report["ok"]:
                log.warning("%s: the semantic model matches the database again", self.id)
            self.health = report
            self._health_at = time.monotonic()
            self._health_version = version
            return report

    def maybe_check_health(self) -> None:
        """Re-check when the data changed or the interval passed, so drift is caught while running. SQLite and
        file sources report every write, so a change that gives wrong numbers without an error (text in a summed
        column, a repeated lookup key) is caught before the next answer; PostgreSQL relies on the interval."""
        try:
            changed = self.source.version() != self._health_version
        except Exception:
            changed = True
        due = HEALTH_INTERVAL > 0 and time.monotonic() - self._health_at >= HEALTH_INTERVAL
        if changed or due:
            self.check_health()
            if not getattr(self.source._local, "in_snapshot", False):
                self.source.close()  # the check may run on a request thread; don't keep its connection

    def health_summary(self) -> dict:
        h = self.health or {}
        out = {k: h.get(k) for k in ("ok", "checked_at", "errors", "warnings", "findings")}
        out["status"] = h.get("status") or health.UNKNOWN
        return out

    def _after_failure(self, failure: SourceFailure) -> dict:
        """A governed query failed in the database: re-check the model. If the check found a way to keep
        answering (a renamed column to follow, a broken breakdown to leave out), try once more; otherwise
        say plainly what needs review."""
        before = (self.renames, json.dumps((self.health or {}).get("broken"), sort_keys=True, default=str))
        self.check_health()
        after = (self.renames, json.dumps((self.health or {}).get("broken"), sort_keys=True, default=str))
        blocked = self._needs_review(failure.q, partial=True)  # broken breakdowns are left out on the retry
        if not blocked and after != before and not getattr(self._retry, "active", False):
            self._retry.active = True
            try:
                return self.query(failure.q, started=failure.started)
            finally:
                self._retry.active = False
        return {"ok": False, "error": blocked or GENERIC_SOURCE_ERROR, "needs_review": bool(blocked),
                "elapsed_ms": _ms(failure.started)}

    def _dropped_breakdowns(self, q: SemanticQuery) -> list:
        """Breakdowns the question asks for that no longer match the database: (name, label)."""
        broken = ((self.health or {}).get("broken") or {}).get("dimensions", {})
        return [(d, self.model.dimensions[d]["label"]) for d in q.dimensions if d in broken]

    def _working_model(self) -> SemanticModel:
        """The model without broken breakdowns, for driver analysis, which tries every breakdown."""
        broken = ((self.health or {}).get("broken") or {}).get("dimensions", {})
        if not any(d in broken for d in self.model.dimensions):
            return self.model
        if self._working is None:
            spec = dict(self.model.spec, dimensions=[d for d in self.model.spec["dimensions"] if d["name"] not in broken])
            self._working = SemanticModel(spec, self.model.dialect)
        return self._working

    def _rename_notes(self, q: SemanticQuery) -> list:
        """One note per renamed column this answer read under its new name."""
        notes = []
        if not self.renames:
            return notes
        used = [self.base_model.metrics[m] for m in q.metrics] + [
            self.base_model.dimensions[d] for d in list(q.dimensions) + [f.dimension for f in q.filters]]
        if q.time_range or q.time_grain or q.compare:
            used.append(self.base_model.time or {})
        refs = {(a, c) for item in used for a, _, c in health.COLUMN_REF.findall(item.get("sql") or "")}
        aliases = health._aliases(self.base_model)
        for (table, old), new in sorted(self.renames.items()):
            if any(aliases.get(a) == table and c == old for a, c in refs):
                notes.append(f"Read {table}.{new} in place of {table}.{old}, which was renamed in the database; "
                             "the semantic model should be updated.")
        return notes

    def _needs_review(self, q: SemanticQuery, partial: bool = False) -> str | None:
        """A plain message when the question uses a definition the last health check found broken.
        With partial=True, broken breakdowns don't block: the answer leaves them out instead."""
        broken = (self.health or {}).get("broken") or {}
        used = [("metrics", m, self.model.metrics[m]["label"]) for m in q.metrics]
        used += [("dimensions", d, self.model.dimensions[d]["label"])
                 for d in ([] if partial else list(q.dimensions)) + [f.dimension for f in q.filters]]
        t = self.model.time
        if t and t.get("name") in broken.get("dimensions", {}) and (q.time_range or q.time_grain or q.compare):
            used.insert(0, ("dimensions", t["name"], "Dates"))
        for group, name, label in used:
            if name in broken.get(group, {}):
                return (f"{label} can't be answered right now: its definition no longer matches the database "
                        f"({broken[group][name]}). The semantic model needs review.")
        return None

    # ---- metadata ----------------------------------------------------------

    def _refresh_values(self, force: bool = False) -> None:
        """Dimension values feed filter detection; re-read them when the data changes."""
        key = (self.source.version(), int(time.time() // VALUES_TTL))
        if not force and key == self._values_key:
            return
        with self._values_lock:
            if not force and key == self._values_key:
                return
            values = {}
            for name, d in self.model.dimensions.items():
                sql = (f"SELECT DISTINCT {d['sql']} "
                       + self.model.from_clause({d["join"]} if d.get("join") else ()) + " LIMIT 2001")
                try:
                    fetched = health._run(self.source.con, sql)
                except Exception:  # a renamed or dropped column: the health check reports it
                    fetched = []
                values[name] = sorted((v for (v,) in fetched[:2000] if v is not None),
                                      key=str)
            self.dimension_values = values
            rules, llm = RuleParser(self.model, values), LocalInterpreter(self.model, values)
            rules.coverage = llm.coverage = self._coverage()
            self.rules, self.llm = rules, llm
            self._values_key = key

    def catalog(self) -> dict:
        self._refresh_values()
        cat = self.model.catalog()
        for d in cat["dimensions"]:
            d["values"] = [str(v) for v in self.dimension_values.get(d["name"], [])][:200]
        cat.update(id=self.id, llm_enabled=self.llm.available, llm_error=self.llm.error, health=self.health_summary(),
                   source=self.source.type_word, freshness=self.freshness(), definitions=self._definitions())
        return cat

    def _coverage(self) -> tuple | None:
        t = self.model.time
        if not t:
            return None
        try:
            lo, hi = health._run(self.source.con, f"SELECT MIN({t['sql']}), MAX({t['sql']}) "
                                                  + self.model.from_clause({t["join"]} if t.get("join") else ()))[0]
        except Exception:
            return None
        return (str(lo)[:10], str(hi)[:10]) if lo and hi else None

    def freshness(self) -> dict:
        """When the data last changed, so every answer can say how current it is."""
        latest, coverage = None, None
        t = self.model.time
        try:
            if t and t.get("freshness_sql"):
                (latest,) = self.source.con.execute(t["freshness_sql"]).fetchone()
            if t:
                sql = (f"SELECT MIN({t['sql']}), MAX({t['sql']}) FROM {self.model.spec['base_table']} "
                       f"{self.model.spec['base_alias']}")
                lo, hi = self.source.con.execute(sql).fetchone()
                coverage = {"from": str(lo)[:10] if lo else None, "to": str(hi)[:10] if hi else None}
        except Exception:
            pass
        loaded_at = getattr(self.source, "loaded_at", None)
        if latest is None and loaded_at:
            latest = loaded_at.isoformat(timespec="seconds")
        return {"checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "latest_update": latest,
                "coverage": coverage, "live": self.source.live, "source": self.source.type_word}

    # ---- entry points ------------------------------------------------------

    @guarded()
    def ask(self, question: str, context: dict | None = None, clarifications: dict | None = None,
            today: dt.date | None = None) -> dict:
        started = time.perf_counter()
        self.maybe_check_health()
        self._refresh_values()
        today = today or dt.date.today()
        ctx = SemanticQuery.from_dict(context) if context else None
        if clarifications and clarifications.get("draft"):
            steps = []
            _step(steps, "Read the question", "You asked the on-prem model to try, since no governed measure fits")
            return self._fallback(question, "The governed definitions don't cover this.", today, started, steps)
        interp = self.rules.parse(question, ctx, today=today, clarifications=clarifications)
        q, engine, notes = interp.query, "rules", list(interp.notes)
        steps = []

        if self.llm.available and self._rules_cannot_answer(interp, clarifications):
            try:
                llm_q, message = self.llm.interpret(question, ctx, today=today)
                if llm_q is None:
                    _step(steps, "Read the question", "The built-in rules and the on-prem language model "
                                                      "couldn't express it with the governed definitions")
                    # Model-written SQL only runs when the user picks it: _not_covered offers that as a button.
                    return self._not_covered(question, message, started, steps)
                problem = self._reading_problem(llm_q)
                if problem and interp.ambiguities:
                    pass  # the rules' question ("which measure?") is more use than the model's unusable reading
                elif problem:
                    _step(steps, "Read the question", f"The on-prem language model's reading didn't fit the "
                                                      f"semantic model ({problem.rstrip('.')})")
                    return self._unanswerable(question, "I couldn't read that as a question about this data: "
                                              + _plain_problem(problem) + " Try naming a measure (like "
                                              + ", ".join(self.model.metrics[m]["label"].lower()
                                                          for m in self.model.featured_metrics[:3])
                                              + ") and a period.", started, steps)
                elif self._unknown_values(llm_q):
                    term, dim = self._unknown_values(llm_q)
                    _step(steps, "Read the question", "The on-prem language model named a value that isn't in the data")
                    return self._unanswerable(question, f"“{term}” isn't a {self.model.dimensions[dim]['label'].lower()}"
                                              " in this data, so I haven't answered.", started, steps)
                else:
                    q, engine, notes = llm_q, "local-llm", []
                    interp.ambiguities = [] if llm_q.metrics else interp.ambiguities
                    # A value the question names exactly ("Granite Cloud Migration") is certain; a reading that
                    # leaves it out answers about everything instead.
                    for f in interp.matched["filters"]:
                        if f["op"] == "in" and not any(x.dimension == f["dimension"] for x in q.filters):
                            q.filters.append(Filter(f["dimension"], f["op"], list(f["values"])))
                            notes.append(f"Kept the filter you named: {self.model.dimensions[f['dimension']]['label']}"
                                         f" = {', '.join(map(str, f['values']))}.")
            except Exception as exc:  # local model down or returned bad JSON: use the rule parser's result
                notes.append(f"The local language model was unavailable ({type(exc).__name__}); "
                             f"used the built-in interpreter.")

        if (interp.confidence == 0 and engine == "rules" and not clarifications and not self._real_choice(interp)
                and not (interp.follow_up and not interp.unread)):  # "compare with the previous month" builds on it
            _step(steps, "Read the question", "The built-in rules couldn't match it to the semantic model")
            return self._not_covered(
                question,
                "I couldn't match that to anything in the data. Try naming a measure (like "
                + ", ".join(self.model.metrics[m]["label"].lower() for m in self.model.featured_metrics[:3])
                + ") and how to slice it.",
                started, steps,
            )
        if engine == "rules":
            _step(steps, "Read the question", f"Built-in rules, no language model · confidence {interp.confidence:.2f}")
        else:
            _step(steps, "Read the question", "On-prem language model (the built-in rules weren't confident); "
                                              "its reading is checked like any other")
        if interp.ambiguities and engine == "rules":
            out = self._clarify(question, interp.ambiguities[0], today, started)
            self._log(out)
            return out

        scope_notes = self.apply_defaults(q, question)
        if q.explain:
            out = self.explain(q, interp.claimed_direction, today, started)
        else:
            out = self.query(q, started=started, defaults=False)
        out.update(question=question, engine=engine, notes=notes + scope_notes + out.get("notes", []),
                   confidence=round(interp.confidence, 2), steps=steps + out.get("steps", []))
        if engine != "rules":
            out["model"] = self.llm.model_name  # which language model read the question
            out["prompt_version"] = self.llm.prompt_version
            if out.get("ok") and out.get("answer"):  # said in the answer itself, not only in the steps
                out["answer"] = f"Read by the on-prem model as: {self._reading(q)}. " + out["answer"]
        self._log(out)
        return out

    @guarded(snapshot=True)
    def query(self, q, started: float | None = None, today: dt.date | None = None, defaults: bool = True) -> dict:
        """Run a structured query directly (custom breakdowns, chip edits). No interpretation step."""
        started = started or time.perf_counter()
        today = today or dt.date.today()
        if isinstance(q, dict):
            q = SemanticQuery.from_dict(q)
        scope_notes = self.apply_defaults(q) if defaults else []
        if q.explain:
            if not q.time_range:
                q.time_range = _last_month(data_anchor(today, self.rules.coverage))
            out = self.explain(q, None, today, started)
            if out.get("ok") and scope_notes:
                out["notes"] = scope_notes + out.get("notes", [])
            return out
        if q.time_grain and not q.time_range:
            q.time_range = default_trend_range(q.time_grain, today, self.rules.coverage)
        if q.compare and not q.time_range:
            q.time_range = TimeRange(dt.date(today.year, 1, 1).isoformat(),
                                     (today + dt.timedelta(days=1)).isoformat(), "Year to date")
        dropped = []
        try:
            q = self.model.validate(q)
            blocked = self._needs_review(q, partial=True)
            if blocked:
                return {"ok": False, "error": blocked, "needs_review": True, "elapsed_ms": _ms(started)}
            dropped = self._dropped_breakdowns(q)
            if dropped:  # answer without the broken breakdowns rather than not at all
                gone = {d for d, _ in dropped}
                q.dimensions = [d for d in q.dimensions if d not in gone]
                q = self.model.validate(q)
            ran = time.perf_counter()
            result = run(self.model, self.source.con, q)
        except (QueryError, ValueError, TypeError) as exc:
            return {"ok": False, "error": str(exc), "elapsed_ms": _ms(started)}
        except Exception as exc:  # the database refused it: a renamed column, a dropped table, a lost connection
            if timed_out(exc):  # stopped at its deadline: not drift, so no re-check or retry
                return {"ok": False, "error": TIMEOUT_ERROR, "timed_out": True, "elapsed_ms": _ms(started)}
            raise SourceFailure(q, started) from exc
        steps = []
        _step(steps, "Matched the semantic model", self._reading(q))
        _step(steps, "Compiled SQL", f"{_plural(len(result['sql']), 'parameterized statement')} from the governed "
                                     "definitions; no model-written SQL")
        _step(steps, f"Ran it read-only on {self._where()}", f"{_plural(len(result['rows']), 'row')} · {_ms(ran)} ms"
                                                             + (" · live data, no cache" if self.source.live else ""))
        freshness = self.freshness()
        answer = narrate.answer(self.model, q, result)
        if dropped:
            labels = [label.lower() for _, label in dropped]
            answer += (f" I couldn't split it by {narrate._join(labels)}: "
                       f"{'that field no longer matches' if len(labels) == 1 else 'those fields no longer match'} "
                       "the database, so the semantic model needs review.")
            _step(steps, "Left out a broken breakdown", f"{narrate._join(labels).capitalize()} no longer matches the "
                                                        "database; answered without it")
        followed = self._rename_notes(q)
        if followed:
            _step(steps, "Followed a renamed column", " ".join(followed))
        coverage = freshness.get("coverage") or {}
        period = self._period(q.time_range, today)
        empty = all(r.get(m) is None for r in result["rows"] for m in q.metrics)  # also "one row of blanks"
        if empty and coverage.get("from"):
            answer += f" The data covers {coverage['from']} to {coverage['to']}."
        elif empty and self.model.time:
            answer += " The source has no data at all right now, so this is not a real zero."
        return {
            "ok": True,
            "type": "result",
            "answer": answer,
            "interpretation": narrate.describe(self.model, q),
            "query": q.to_dict(),
            "columns": [self._column(c) for c in result["columns"]],
            "rows": result["rows"],
            "totals": result["totals"],
            "sql": result["sql"],
            "compare_range": result["compare_range"],
            "truncated": result.get("truncated", False),
            "comparison_policy": result.get("comparison_policy"),
            **({"ranked": result["ranked"]} if result.get("ranked") else {}),
            "suggestions": narrate.suggestions(self.model, q),
            "freshness": freshness,
            "definitions": self._definitions(),
            **({"period": period} if period else {}),
            "steps": steps + [{"title": "Wrote the answer", "detail": "Plain-English template filled from the result; "
                                                                      "no language model"}],
            **({"partial": {"left_out": [d for d, _ in dropped]}} if dropped else {}),
            "notes": scope_notes + followed + (["Only the first groups are displayed; totals include all matching data."] if result.get("truncated") else [])
                     + self._period_notes(period) + self._definition_notes(),
            "elapsed_ms": _ms(started),
        }

    @guarded(snapshot=True)
    def explain(self, q: SemanticQuery, claimed: str | None, today: dt.date, started: float) -> dict:
        try:
            q = self.model.validate(q)
            blocked = self._needs_review(q, partial=True)
            if blocked:
                return {"ok": False, "error": blocked, "needs_review": True, "elapsed_ms": _ms(started)}
            if self._dropped_breakdowns(q):
                gone = {d for d, _ in self._dropped_breakdowns(q)}
                q.dimensions = [d for d in q.dimensions if d not in gone]
            ran = time.perf_counter()
            res = explain.analyse(self._working_model(), self.source.con, q, claimed=claimed, today=today)
        except (QueryError, ValueError, TypeError) as exc:
            return {"ok": False, "error": str(exc), "elapsed_ms": _ms(started)}
        except Exception as exc:
            if timed_out(exc):  # stopped at its deadline: not drift, so no re-check or retry
                return {"ok": False, "error": TIMEOUT_ERROR, "timed_out": True, "elapsed_ms": _ms(started)}
            raise SourceFailure(q, started) from exc
        chips = narrate.describe(self.model, q)
        chips = [c for c in chips if c["kind"] != "compare"] + [{
            "kind": "explain", "label": f"Why: {res['current']['range']['label'] or 'this period'} vs "
                                        f"{res['previous']['range']['label']}", "value": True}]
        dims = [{"name": r["dimension"], "label": r["label"]} for r in res["ranking"]]
        period = self._period(res["current"]["range"], today)
        if period:
            res["period"] = period
        res.update(
            ok=True,
            query=q.to_dict(),
            interpretation=chips,
            dimensions=dims,
            metric_meta={"label": self.model.metrics[q.metrics[0]]["label"],
                         "format": self.model.metrics[q.metrics[0]]["format"]},
            suggestions=[{"label": f"Show {self.model.metrics[q.metrics[0]]['label'].lower()} by "
                                   f"{r['label'].lower()}", "patch": {"explain": False, "dimensions": [r["dimension"]],
                                                                      "compare": q.compare}}
                         for r in res["ranking"][:3]],
            freshness=self.freshness(),
            definitions=self._definitions(),
            notes=self._rename_notes(q) + (
                [f"Left out {narrate._join(sorted(self.model.dimensions[d]['label'].lower() for d in self.model.dimensions if d not in self._working_model().dimensions))}"
                 ": no longer matches the database"] if self._working_model() is not self.model else [])
            + self._period_notes(period) + self._definition_notes(),
            elapsed_ms=_ms(started),
        )
        split = "rate and mix" if res.get("decomposition") == "rate_mix" else "contribution"
        res["steps"] = [
            {"title": "Matched the semantic model", "detail": self._reading(q)},
            {"title": "Compared two periods", "detail": f"{res['current']['range']['label'] or 'This period'} vs "
                                                        f"{res['previous']['range']['label']}"},
            {"title": f"Split the change by {split}", "detail": "Checked " + (", ".join(d["label"] for d in dims) or
                                                                              "no breakdowns")
                                                               + "; each split adds up to the total change"},
            {"title": f"Ran it read-only on {self._where()}",
             "detail": f"{_plural(len(res.get('sql') or []), 'parameterized statement')} · {_ms(ran)} ms"},
            {"title": "Wrote the answer", "detail": "What, how and why from the numbers; no language model"},
        ]
        return res

    # ---- clarifying questions ----------------------------------------------

    def _clarify(self, question: str, amb: dict, today: dt.date, started: float) -> dict:
        kind = amb["kind"]
        tomorrow = (today + dt.timedelta(days=1)).isoformat()
        draft = self._draft_option(question)
        if kind == "message":  # the rules know exactly what is wrong ("29 February 2026 isn't a date")
            return {"ok": True, "type": "clarify", "question": question, "prompt": amb["prompt"],
                    "options": amb.get("options", []), "ambiguity": kind, "elapsed_ms": _ms(started)}
        if kind == "constraint":
            words = (amb["term"] or "").split()
            quoted = ", ".join(f"‘{w}’" for w in words[:6]) + (" and more" if len(words) > 6 else "")
            prompt = (f"I couldn't apply {quoted} to the data, so I haven't answered rather than leave "
                      f"{'it' if len(words) == 1 else 'them'} out. Please rephrase using a known measure, period "
                      "and group.")
            return {"ok": True, "type": "clarify", "question": question, "prompt": prompt,
                    "options": draft, "ambiguity": kind, "elapsed_ms": _ms(started)}
        if kind == "metric":
            opts = [{"label": self.model.metrics[m]["label"], "clarification": {"metric": m},
                     "hint": self.model.metrics[m].get("description", "")} for m in amb["options"]]
            prompt = (f"“{amb['term']}” could mean a few things. Which measure should I use?" if amb["term"]
                      else "Which measure would you like to see?")
            opts += draft
        elif kind == "value":
            opts = [{"label": f"{v} ({self.model.dimensions[d]['label']})",
                     "clarification": {"values": [{"term": amb["term"], "dimension": d, "value": v}]}}
                    for d, v in amb["options"]]
            prompt = (f"“{amb['term'].strip()}” matches more than one thing. Which do you mean?" if len(opts) > 1
                      else f"Did you mean {opts[0]['label']}?")
        elif kind == "time":
            ranges = [
                TimeRange(_month_start(today).isoformat(), tomorrow, "This month"),
                TimeRange(_add_months(_month_start(today), -1).isoformat(), _month_start(today).isoformat(),
                          "Last month"),
                TimeRange((today - dt.timedelta(days=29)).isoformat(), tomorrow, "Last 30 days"),
                TimeRange(_quarter_start(today).isoformat(), tomorrow, "This quarter"),
            ]
            opts = [{"label": r.label, "clarification": {"time": r.__dict__}} for r in ranges]
            prompt = f"What period do you mean by “{amb['term']}”?"
        elif kind == "explain_period":
            last = _last_month(today)
            opts = [
                {"label": f"{last.label} vs the month before",
                 "clarification": {"time": last.__dict__, "compare": "previous_period"}},
                {"label": "This month so far vs same days last month",
                 "clarification": {"time": TimeRange(_month_start(today).isoformat(), tomorrow,
                                                     "Month to date").__dict__, "compare": "previous_period"}},
                {"label": "Last quarter vs the quarter before",
                 "clarification": {"time": TimeRange(_add_months(_quarter_start(today), -3).isoformat(),
                                                     _quarter_start(today).isoformat(), "Last quarter").__dict__,
                                   "compare": "previous_period"}},
                {"label": "This year vs same period last year",
                 "clarification": {"time": TimeRange(dt.date(today.year, 1, 1).isoformat(), tomorrow,
                                                     "Year to date").__dict__, "compare": "previous_year"}},
            ]
            prompt = "Which periods should I compare to explain the change?"
        else:  # dimension
            dims = list(self.model.dimensions)[:5]
            opts = [{"label": self.model.dimensions[d]["label"], "clarification": {"dimension": d}} for d in dims]
            prompt = "Rank by what? Pick a breakdown."
        return {"ok": True, "type": "clarify", "question": question, "prompt": prompt, "options": opts,
                "ambiguity": kind, "elapsed_ms": _ms(started)}

    # ---- helpers -----------------------------------------------------------

    def _column(self, name: str) -> dict:
        base, _, suffix = name.partition("__")
        if name == "period":
            return {"name": name, "label": "Period", "role": "time"}
        if base in self.model.dimensions:
            return {"name": name, "label": self.model.dimensions[base]["label"], "role": "dimension"}
        m = self.model.metrics[base]
        if suffix == "prev":
            return {"name": name, "label": f"{m['label']} (prior)", "role": "metric", "format": m["format"]}
        if suffix == "change":
            return {"name": name, "label": "Change", "role": "change",
                    "format": "pts" if m["format"] == "percent" else "percent"}
        return {"name": name, "label": m["label"], "role": "metric", "format": m["format"]}

    def _reading(self, q: SemanticQuery) -> str:
        parts = [c["label"] for c in narrate.describe(self.model, q)]
        return " · ".join(parts) or "Default measure"

    def _where(self) -> str:
        return "PostgreSQL" if self.source.kind == "postgres" else {"SQL": "the SQL database"}.get(
            self.source.type_word, f"the {self.source.type_word} file")

    def tables(self) -> set:
        """Tables the semantic model already exposes: the only ones drafted SQL may read."""
        names = [self.model.spec["base_table"]] + [j["table"] for j in self.model.joins.values()]
        return {sqlguard._bare(n) for n in names}

    ALL_STATUSES = re.compile(r"\b(?:all|any|every)\s+(?:statuses|status|states|bookings|requests)\b|"
                              r"\bwhatever\s+(?:the\s+)?status\b|\bregardless\s+of\s+status\b")

    def apply_defaults(self, q: SemanticQuery, question: str = "") -> list:
        """The model's default filters (approved leave only), unless the query already filters that field or the
        question asks for every status. "Including pending" adds to the default rather than replacing it.
        Changes `q` in place; returns notes that say what was counted."""
        notes = []
        lowered = (question or "").lower()
        for d in self.model.spec.get("default_filters") or []:
            dim = d.get("dimension")
            if dim not in self.model.dimensions:
                continue
            mine = [f for f in q.filters if f.dimension == dim]
            label = self.model.dimensions[dim]["label"]
            included = [f for f in mine if f.op == "in" and re.search(
                r"\b(?:includ\w*|incl\.?|plus|as well as|and also)\s+(?:the\s+)?(?:"
                + "|".join(re.escape(str(v).lower()) for v in f.values) + r")\b", lowered)]
            if included:
                for f in included:
                    f.values = list(dict.fromkeys(list(d["values"]) + list(f.values)))
                notes.append(f"Counting {', '.join(map(str, included[0].values))} ({label}).")
                continue
            if mine or dim in q.dimensions:  # filtered or broken down by status already: every status is shown
                continue
            if self.ALL_STATUSES.search(lowered):
                notes.append(f"Counting every {label.lower()}, as asked.")
                continue
            q.filters.append(Filter(dim, "in", list(d["values"])))
            notes.append(d.get("note") or f"Counting {', '.join(map(str, d['values']))} only ({label}).")
        return notes

    @staticmethod
    def _rules_cannot_answer(interp, clarifications) -> bool:
        """Hand the question to the language model when the rules can't read it: no confident reading, words
        they couldn't apply, or no measure found. A follow-up the rules read in full stays with them. A real choice the user should make (which of two measures a
        vague word means, which of two values) is still asked, not guessed."""
        if clarifications:
            return False
        if interp.follow_up and not interp.ambiguities and not interp.unread:
            # "Only for directors", "what about last quarter?": short, so the score is low, but every word was
            # applied on top of the previous question. The rules keep its context; a model may not.
            return False
        if interp.confidence < CONFIDENT and not interp.ambiguities:
            return True
        return any(a["kind"] == "constraint" or (a["kind"] == "metric" and not a.get("term"))
                   for a in interp.ambiguities)

    def _unknown_values(self, q: SemanticQuery) -> tuple | None:
        """A filter value a model reading names that the data doesn't have: (value, dimension), or None. Values that
        match apart from letter case are corrected to the data's spelling."""
        for f in q.filters:
            known = {str(v).lower(): v for v in self.dimension_values.get(f.dimension, [])}
            if not known:
                continue
            fixed = []
            for v in f.values:
                hit = known.get(str(v).strip().lower())
                if hit is None:
                    return str(v), f.dimension
                fixed.append(hit)
            f.values = fixed
        return None

    def _reading_problem(self, q: SemanticQuery) -> str | None:
        """Why a model's reading can't run, in the semantic model's words, or None."""
        try:
            self.model.validate(copy.deepcopy(q))
        except (QueryError, ValueError, TypeError) as exc:
            return str(exc) or type(exc).__name__
        return None

    @staticmethod
    def _real_choice(interp) -> bool:
        """A vague word with several governed meanings ("performance"): ask which one, even if nothing else matched."""
        return any((a["kind"] == "metric" and a.get("term")) or a["kind"] == "message" for a in interp.ambiguities)

    def _asks_why(self, question: str) -> bool:
        return self.rules.parse(question).query.explain

    def _draft_option(self, question: str = "") -> list:
        """The explicit opt-in to a drafted query, offered only when BI_SQL_FALLBACK=1 and a local model is set."""
        if not (self.llm.available and self.llm.sql_fallback) or (question and self._asks_why(question)):
            return []
        return [{"label": "Something else: let the on-prem model try",
                 "hint": "It writes a read-only query from the tables; the answer is marked unverified",
                 "clarification": {"draft": True}}]

    def _not_covered(self, question: str, message: str, started: float, steps: list) -> dict:
        """The governed definitions can't answer and the model couldn't read it either (none configured, or it
        failed): refuse, offering the draft as a choice where drafting is switched on."""
        draft = self._draft_option(question)
        if not draft:
            return self._unanswerable(question, message, started, steps)
        out = {"ok": True, "type": "clarify", "question": question, "ambiguity": "unsupported",
               "prompt": message + " The governed definitions don't cover it.", "options": draft,
               "steps": steps, "elapsed_ms": _ms(started)}
        self._log(out)
        return out

    @guarded(snapshot=True)
    def _fallback(self, question: str, message: str, today: dt.date, started: float, steps: list) -> dict:
        """The semantic model can't answer: let the on-prem model draft one guarded, read-only SELECT."""
        if not (self.llm.available and self.llm.sql_fallback):
            return self._unanswerable(question, message, started, steps)
        if self._asks_why(question):  # one query can show a number, not why it changed: that is the driver analysis
            _step(steps, "Kept it off model-written SQL", "A single query can't say why something changed")
            example = self.model.metrics[self.model.featured_metrics[0]]["label"].lower()
            period = self._example_period(today)
            return self._unanswerable(question, f"I can explain a change when the question names a measure and a "
                                                f"period, for example “Why did {example} change in {period}?”",
                                      started, steps)
        allowed = self.tables()
        schema_text = self._schema_for_llm(allowed)
        try:
            sql, note = self.llm.draft_sql(question, schema_text, self.source.dialect.name, today)
        except Exception as exc:  # local model down or returned bad JSON
            _step(steps, "Asked the on-prem model for SQL", f"It was unavailable ({type(exc).__name__})")
            return self._unanswerable(question, message, started, steps)
        if sql is None:
            _step(steps, "Asked the on-prem model for SQL",
                  "It said these tables can't answer the question" + (f": {note}" if note else ""))
            return self._unanswerable(question, f"{message} {note}".strip() if note else message, started, steps)
        _step(steps, "Asked the on-prem model for SQL", "It saw table and column names only, never data rows")
        try:
            try:
                checked, ran, result = self._run_draft(sql, allowed)
            except Exception as exc:  # blocked or didn't run: give the model one chance to correct it
                if timed_out(exc):
                    raise
                error = str(exc) or type(exc).__name__  # goes only to the on-prem model
                missing = error.rsplit(":", 1)[-1].strip().strip('"').lower() if "no such column" in error else ""
                for m in self.model.metrics.values():  # the usual small-model slip: a measure used as a column
                    if missing in (m["name"].lower(), m["label"].lower()):
                        error += f". {m['label']} is not a column: write its expression {m['sql']}"
                try:
                    retry, retry_note = self.llm.draft_sql(question, schema_text, self.source.dialect.name, today,
                                                           failed=(sql, error))
                except Exception:  # the model went away mid-repair: report the first draft's problem
                    retry = None
                if retry is None:
                    raise exc
                _step(steps, "Asked the on-prem model to correct its SQL", "The first draft " + (
                    "was blocked" if isinstance(exc, sqlguard.Rejected) else "didn't run") + f": {error[:120]}")
                sql, note = retry, retry_note or note
                checked, ran, result = self._run_draft(sql, allowed)
        except sqlguard.Rejected as exc:
            _step(steps, "Blocked the drafted SQL", str(exc)[:1].upper() + str(exc)[1:])
            out = self._unanswerable(question, f"{message} The on-prem model drafted a query, but it was blocked "
                                               f"because {exc}.", started, steps)
            out["sql"] = [{"sql": sql[:sqlguard.MAX_LENGTH], "params": []}]
            return out
        except Exception as exc:  # syntax or type errors in the draft: report, never crash
            _step(steps, "The drafted SQL failed to run", type(exc).__name__)
            out = self._unanswerable(question, f"{message} The on-prem model drafted a query, but the database "
                                               "couldn't run it.", started, steps)
            out["sql"] = [{"sql": sql[:sqlguard.MAX_LENGTH], "params": []}]
            return out
        _step(steps, "Passed the safety check", "One read-only SELECT on " + ", ".join(sorted(allowed))
                                                + "; enforced by the database too")
        rows = result["rows"]
        _step(steps, f"Ran it read-only on {self._where()}",
              f"{_plural(len(rows), 'row')} (capped at {sqlguard.MAX_ROWS}) · {_ms(ran)} ms")
        columns = [{"name": c, "label": c.replace("_", " ").capitalize(),
                    "role": "metric" if rows and all(isinstance(r[c], (int, float)) and not isinstance(r[c], bool)
                                                     for r in rows if r[c] is not None)
                    and any(r[c] is not None for r in rows) else "text", "format": "raw"}
                   for c in result["columns"]]
        period = self._draft_period(checked, today)
        found = f"It returned {_plural(len(rows), 'row')}. Check it before relying on it."
        if all(v is None for r in rows for v in r.values()):  # no rows, or a total over nothing
            cover = self.rules.coverage
            found = ("It found no data, so there is no figure to show."
                     + (f" This source has data from {cover[0]} to {cover[1]}." if cover else ""))
        answer = f"The governed definitions don't cover this, so the on-prem model wrote a query. {found}"
        out = {
            "ok": True, "type": "draft", "verified": False, "label": DRAFT_LABEL, "question": question,
            "answer": answer, "note": note, "columns": columns, "rows": rows, "truncated": result["truncated"],
            "sql": [{"sql": checked, "params": []}], "engine": "local-llm-sql", "model": self.llm.model_name,
            "freshness": self.freshness(),
            **({"period": period} if period else {}),
            "notes": ([f"Showing the first {sqlguard.MAX_ROWS} rows."] if result["truncated"] else [])
                     + self._period_notes(period) + [
                "The read-only snapshot, table list, time limit and row cap bound what this query could touch; "
                "they don't show that it measures what you asked."],
            "steps": steps + [{"title": "Wrote the answer", "detail": "Row count only; the model's own description "
                                                                      "is shown separately and is unverified"}],
            "suggestions": [], "elapsed_ms": _ms(started),
        }
        self._log(out)
        return out

    def _example_period(self, today: dt.date) -> str:
        end = data_anchor(today, self.rules.coverage) - dt.timedelta(days=1)
        return f"Q{(end.month - 1) // 3 + 1} {end.year}"

    def _run_draft(self, sql: str, allowed: set) -> tuple:
        checked = sqlguard.check(sql, allowed)
        ran = time.perf_counter()
        return checked, ran, sqlguard.execute(self.source, checked, allowed)

    def _schema_for_llm(self, allowed: set) -> str:
        lines = ["Tables:"]
        for table in sorted(allowed):
            lines.append(f"- {table}: " + ", ".join(f"{c} {t}".strip() for c, t in health.columns_of(self.source, table)))
        lines.append("Governed definitions (the alias before each dot is a table above):")
        alias = {self.model.spec["base_alias"]: sqlguard._bare(self.model.spec["base_table"])}
        alias.update({j["alias"]: sqlguard._bare(j["table"]) for j in self.model.joins.values()})
        lines.append("  aliases: " + ", ".join(f"{a} = {t}" for a, t in alias.items()))
        lines.append("  Each is an SQL expression to copy into the query, not a column:")
        for m in self.model.metrics.values():
            lines.append(f"- {m['label']} = {m['sql']}")
        return "\n".join(lines)

    def _period(self, tr: dict | TimeRange | None, today: dt.date) -> dict | None:
        """Whether an answer includes the open month (governance.period_close = "month"), whose figures can still
        change as late timesheets and corrections arrive. None when the model has no close rule."""
        if self.base_model.period_close != "month":
            return None
        open_from = today.replace(day=1)
        end = (tr.get("end") if isinstance(tr, dict) else getattr(tr, "end", None)) if tr else None
        start = (tr.get("start") if isinstance(tr, dict) else getattr(tr, "start", None)) if tr else None
        open_to = _add_months(open_from, 1).isoformat()
        # Overlaps the open month: ends after it starts, and (a future-only period doesn't) starts before it ends
        includes_open = end is None or (str(end)[:10] > open_from.isoformat()
                                         and (start is None or str(start)[:10] < open_to))
        return {"close": "month", "open_from": open_from.isoformat(), "open_label": f"{open_from:%B %Y}",
                "includes_open": includes_open}

    def _draft_period(self, sql: str, today: dt.date) -> dict | None:
        """A drafted query has no structured period, so read the upper bounds of its date literals. It stays in closed
        months only if it has an upper bound and every one ends before the open month (< 'YYYY-MM-01' counts as
        before). No date, or no upper bound (>= '2026-11-01' alone runs on to today): it may include the open month."""
        period = self._period(None, today)
        if period:
            start = period["open_from"]
            bounds = re.findall(r"(<=|<|>=|>|=|\bBETWEEN|\bAND)?\s*'(\d{4}-\d{2}-\d{2})", sql, re.I)
            upper = [(op.upper(), d) for op, d in bounds if op.upper() in ("<", "<=", "=", "AND")]
            period["includes_open"] = not upper or any(d > start or (d == start and op != "<") for op, d in upper)
        return period

    @staticmethod
    def _period_notes(period: dict | None) -> list:
        if not period or not period["includes_open"]:
            return []
        return [f"Includes {period['open_label']}, which is still open: late timesheets and corrections can change "
                "these figures. Earlier months are closed."]

    def _definitions(self) -> dict:
        """Which definitions produced the numbers: the reviewed model as written, not any renamed columns read."""
        m = self.base_model
        return {"version": m.version, "status": m.status, "review_pending": m.review_pending}

    def _definition_notes(self) -> list:
        m = self.base_model
        if m.status == "draft":
            return ["Draft definitions: review metric aggregation and units before business use."]
        if m.review_pending:
            return ["The metric definitions changed since they were last reviewed; check them before relying on this."]
        return []

    def _unanswerable(self, question: str, message: str, started: float, steps: list | None = None) -> dict:
        out = {"ok": False, "question": question, "error": message, "elapsed_ms": _ms(started),
               "samples": self.model.sample_queries[:4], "steps": steps or []}
        self._log(out)
        return out

    def _log(self, out: dict, dataset: str | None = None) -> None:
        """Append every question to a local JSONL log: the raw material for improving synonyms and evals.
        `dataset` names a joined answer's link instead of this source."""
        if not self.log_path:
            return
        entry = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "dataset": dataset or self.id,
                 "question": out.get("question"), "ok": out.get("ok"), "type": out.get("type"),
                 "engine": out.get("engine"), "confidence": out.get("confidence"), "query": out.get("query"),
                 "ambiguity": out.get("ambiguity"), "error": out.get("error"), "elapsed_ms": out.get("elapsed_ms"),
                 # Enough to reconstruct how an answer was produced without the question text: which model and
                 # instructions read it, which definitions compiled it, and a fingerprint of the SQL that ran.
                 "model": out.get("model"), "prompt_version": out.get("prompt_version"),
                 "definitions": (out.get("definitions") or {}).get("version"),
                 "verified": out.get("verified", out.get("type") in ("result", "explain", "linked")),
                 "sql_sha256": _sql_hash(out.get("sql")), "sql": out.get("sql")}
        try:
            with _LOG_LOCK:
                self.log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if self.log_path.exists() and self.log_path.stat().st_size > 5 * 1024 * 1024:
                    self.log_path.replace(self.log_path.with_suffix(".previous.jsonl"))
                # Query logs are sensitive; full text is opt-in.
                if os.environ.get("BI_LOG_QUESTIONS") != "1":
                    entry.pop("question", None)
                    entry.pop("query", None)
                    entry.pop("error", None)
                    entry.pop("sql", None)  # its hash stays
                fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a") as fh:
                    fh.write(json.dumps(entry, default=str) + "\n")
            if self.audit["status"] == "failing":
                log.warning("%s: the question log is being written again", self.id)
            self.audit["status"] = "ok"
        except OSError as exc:  # never block an answer, but never pretend the log was written either
            if self.audit["status"] != "failing":
                log.error("%s: couldn't write the question log (%s)", self.id, type(exc).__name__)
            self.audit.update(status="failing", failed_writes=self.audit["failed_writes"] + 1,
                              last_failure=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                              reason=type(exc).__name__)



def _last_month(today: dt.date) -> TimeRange:
    start = _add_months(_month_start(today), -1)
    return TimeRange(start.isoformat(), _month_start(today).isoformat(), start.strftime("%B %Y"))


def _step(steps: list, title: str, detail: str = "") -> None:
    steps.append({"title": title, "detail": detail})


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def _sql_hash(statements) -> str | None:
    if not statements:
        return None
    text = json.dumps([{"sql": x.get("sql"), "params": x.get("params")} for x in statements], sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)
