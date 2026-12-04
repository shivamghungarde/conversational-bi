"""Semantic layer: the governed vocabulary (metrics, dimensions, joins) and the
compiler that turns a structured SemanticQuery into SQL.

The natural-language layer never writes SQL. It only produces a SemanticQuery,
which is validated against the model here. Every identifier in the generated
SQL comes from the model file; every user-supplied value is a bound parameter.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import copy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from decimal import Decimal

GRAINS = ("day", "week", "month", "quarter", "year")
FILTER_OPS = ("in", "not_in")
COMPARES = ("previous_period", "previous_year")
MAX_LIMIT = 1000


class QueryError(ValueError):
    """A SemanticQuery that does not fit the model."""


# ---- governed contracts ----------------------------------------------------------------------------------------
# A model is "draft" (inferred or unreviewed: answers say so), "demo" (complete, checked contracts for synthetic
# data, no business owner) or "approved" (also needs a named owner, approver and date). Nothing is elevated silently:
# a model with no "governance" block, or with the importer's "draft" flag, is a draft.
STATUSES = ("draft", "demo", "approved")
AGGREGATIONS = ("sum", "ratio", "distinct_count", "average")
NULL_RULES = ("ignored",)  # SQL aggregates skip NULLs; a zero denominator gives NULL (shown as "–"), never 0
CALENDAR = {"system": "gregorian", "week": "iso", "fiscal_year_start_month": 1}  # what the compiler implements
# "month": months before the current one are closed and final; the current month is open, so late timesheets and
# corrections can still change figures that include it. Left out: no close rule, nothing is labelled.
PERIOD_CLOSE = (None, "month")
CARDINALITIES = ("many_to_one", "many")
_AGGREGATION_SQL = {"sum": r"^SUM\(", "distinct_count": r"^COUNT\(DISTINCT ", "average": r"^AVG\(",
                    "ratio": r"NULLIF\("}


def contract_problems(spec: dict) -> list:
    """Why a non-draft model's business meaning is not explicit or not consistent with its SQL (empty when it is)."""
    g = spec.get("governance") or {}
    problems = []
    for key in ("version", "grain", "freshness"):
        if not isinstance(g.get(key), str) or not g[key].strip():
            problems.append(f"governance.{key} is required")
    if "owner" not in g:
        problems.append("governance.owner is required (null means unassigned)")
    if g.get("calendar") != CALENDAR:
        problems.append(f"governance.calendar must be {json.dumps(CALENDAR)}, the only calendar the compiler implements")
    if g.get("period_close") not in PERIOD_CLOSE:
        problems.append("governance.period_close must be \"month\" or left out")
    if g.get("status") == "approved" and not (g.get("owner") and g.get("approved_by") and g.get("approved_at")):
        problems.append("an approved model needs owner, approved_by and approved_at")
    if spec.get("time_dimension") and not spec["time_dimension"].get("freshness_sql"):
        problems.append("time_dimension.freshness_sql is required")
    metrics = {m["name"]: m for m in spec.get("metrics", [])}
    for name, m in metrics.items():
        c = m.get("contract") or {}
        agg = c.get("aggregation")
        if agg not in AGGREGATIONS:
            problems.append(f"metric {name}: contract.aggregation must be one of {', '.join(AGGREGATIONS)}")
            continue
        if not isinstance(c.get("unit"), str) or not c["unit"]:
            problems.append(f"metric {name}: contract.unit is required")
        if c.get("nulls") not in NULL_RULES:
            problems.append(f"metric {name}: contract.nulls must be one of {', '.join(NULL_RULES)}")
        sql = " ".join(m.get("sql", "").split())
        if not re.search(_AGGREGATION_SQL[agg], sql, re.I):
            problems.append(f"metric {name}: its SQL doesn't match aggregation '{agg}'")
        if bool(m.get("additive")) != (agg == "sum"):
            problems.append(f"metric {name}: only sums are additive")
        if agg == "ratio":
            den = c.get("denominator")
            if den not in metrics:
                problems.append(f"metric {name}: contract.denominator must name a metric")
            elif m.get("ratio") and m["ratio"].get("denominator") != den:
                problems.append(f"metric {name}: contract.denominator disagrees with its ratio")
        if agg == "distinct_count" and not c.get("counts_once"):
            problems.append(f"metric {name}: contract.counts_once must say what is counted once")
    for name, j in (spec.get("joins") or {}).items():
        if j.get("cardinality") not in CARDINALITIES:
            problems.append(f"join {name}: cardinality must be one of {', '.join(CARDINALITIES)}")
    return problems


def definitions_hash(spec: dict) -> str:
    """A fingerprint of everything that changes a number: metric, dimension, join and time SQL plus contracts.
    Labels, synonyms and sample questions don't count."""
    keep = {
        "base_table": spec.get("base_table"),
        "metrics": sorted([{k: m.get(k) for k in ("name", "sql", "joins", "ratio", "additive", "contract")}
                           for m in spec.get("metrics", [])], key=lambda m: m["name"]),
        "dimensions": sorted([{k: d.get(k) for k in ("name", "sql", "join")} for d in spec.get("dimensions", [])],
                             key=lambda d: d["name"]),
        "joins": spec.get("joins") or {},
        "time": {k: (spec.get("time_dimension") or {}).get(k) for k in ("sql", "freshness_sql")},
    }
    return hashlib.sha1(json.dumps(keep, sort_keys=True).encode()).hexdigest()[:12]


@dataclass
class Filter:
    dimension: str
    op: str = "in"
    values: list = field(default_factory=list)


@dataclass
class TimeRange:
    start: str  # inclusive, YYYY-MM-DD
    end: str    # exclusive, YYYY-MM-DD
    label: str = ""


@dataclass
class SemanticQuery:
    metrics: list = field(default_factory=list)
    dimensions: list = field(default_factory=list)
    filters: list = field(default_factory=list)  # list[Filter]
    time_range: TimeRange | None = None
    time_grain: str | None = None
    compare: str | None = None
    order_by: str | None = None   # a metric or dimension name, or "period"
    order_dir: str = "desc"
    limit: int | None = None
    explain: bool = False         # "why" questions: driver analysis instead of a plain result
    rank_dimension: str | None = None  # with limit and several breakdowns: rank this group, then split each member

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "SemanticQuery":
        if not isinstance(d, dict):
            raise QueryError("Query must be an object.")
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise QueryError("Unknown query fields: " + ", ".join(sorted(unknown)))
        def names(key, maximum):
            values = d.get(key, [])
            if not isinstance(values, list) or len(values) > maximum or any(not isinstance(v, str) for v in values):
                raise QueryError(f"{key} must be a list of at most {maximum} names.")
            return values
        filters = d.get("filters", [])
        if not isinstance(filters, list) or len(filters) > 20:
            raise QueryError("At most 20 filters are allowed.")
        parsed = []
        for f in filters:
            if not isinstance(f, dict) or set(f) - {"dimension", "op", "values"} or not isinstance(f.get("dimension"), str):
                raise QueryError("Each filter needs a dimension and a list of values.")
            values = f.get("values", [])
            if (not isinstance(values, list) or not 1 <= len(values) <= 1000
                    or any(not isinstance(v, (str, int, float)) or isinstance(v, bool) for v in values)):
                raise QueryError("Filter values must contain 1–1000 scalar values.")
            parsed.append(Filter(f["dimension"], f.get("op", "in"), values))
        tr = d.get("time_range")
        if tr is not None:
            if not isinstance(tr, dict) or set(tr) - {"start", "end", "label"} or not all(isinstance(tr.get(k), str) for k in ("start", "end")):
                raise QueryError("time_range needs start and end dates.")
            if not isinstance(tr.get("label", ""), str):
                raise QueryError("Period label must be text.")
            tr = TimeRange(**tr)
        for key in ("time_grain", "compare", "order_by", "order_dir", "rank_dimension"):
            if d.get(key) is not None and not isinstance(d[key], str):
                raise QueryError(f"{key} must be text.")
        if "explain" in d and not isinstance(d["explain"], bool):
            raise QueryError("explain must be true or false.")
        if d.get("limit") is not None and (not isinstance(d["limit"], int) or isinstance(d["limit"], bool)):
            raise QueryError("limit must be an integer.")
        return cls(metrics=names("metrics", 20), dimensions=names("dimensions", 8), filters=parsed,
                   time_range=tr, time_grain=d.get("time_grain"), compare=d.get("compare"),
                   order_by=d.get("order_by"), order_dir=d.get("order_dir") or "desc",
                   limit=d.get("limit"), explain=d.get("explain", False), rank_dimension=d.get("rank_dimension"))


class Dialect:
    """The few SQL fragments that differ between databases."""

    name = "sqlite"
    placeholder = "?"

    def date_param(self) -> str:
        return self.placeholder

    def grain(self, col: str, grain: str) -> str:
        return {
            "day": f"substr({col}, 1, 10)",
            "week": f"strftime('%Y', date({col}, '-3 days', 'weekday 4')) || '-W' || printf('%02d', (CAST(strftime('%j', date({col}, '-3 days', 'weekday 4')) AS INTEGER) - 1) / 7 + 1)",
            "month": f"strftime('%Y-%m', {col})",
            "quarter": f"strftime('%Y', {col}) || '-Q' || ((CAST(strftime('%m', {col}) AS INTEGER) + 2) / 3)",
            "year": f"strftime('%Y', {col})",
        }[grain]


class PostgresDialect(Dialect):
    name = "postgres"
    placeholder = "%s"

    def date_param(self) -> str:
        return "CAST(%s AS DATE)"

    def grain(self, col: str, grain: str) -> str:
        return {
            "day": f"to_char({col}, 'YYYY-MM-DD')",
            "week": f"to_char({col}, 'IYYY-\"W\"IW')",
            "month": f"to_char({col}, 'YYYY-MM')",
            "quarter": f"to_char({col}, 'YYYY-\"Q\"Q')",
            "year": f"to_char({col}, 'YYYY')",
        }[grain]


DIALECTS = {"sqlite": Dialect(), "postgres": PostgresDialect()}


class SemanticModel:
    def __init__(self, spec: dict, dialect: Dialect | None = None):
        for group in ("metrics", "dimensions"):
            names = [x.get("name") for x in spec.get(group, [])]
            if len(names) != len(set(names)) or any(not isinstance(n, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", n) for n in names):
                raise QueryError(f"{group} names must be unique SQL identifiers.")
        if set(x["name"] for x in spec.get("metrics", [])) & set(x["name"] for x in spec.get("dimensions", [])):
            raise QueryError("Metric and dimension names must be distinct.")
        self.spec = spec
        self.name = spec["name"]
        self.label = spec.get("label", self.name)
        self.metrics = {m["name"]: m for m in spec["metrics"]}
        self.dimensions = {d["name"]: d for d in spec["dimensions"]}
        self.joins = spec.get("joins", {})
        self.time = spec.get("time_dimension")  # optional: snapshot files may have no date column
        self.sample_queries = spec.get("sample_queries", [])
        self.ambiguous_terms = spec.get("ambiguous_terms", {})
        self.featured_metrics = spec.get("featured_metrics") or list(self.metrics)[:4]
        self.dialect = dialect or DIALECTS["sqlite"]
        for name in self.joins:
            self._with_requirements({name})
        for m in self.metrics.values():
            if m.get("ratio") and any(n not in self.metrics for n in m["ratio"].values()):
                raise QueryError("Ratio references an unknown metric.")
            if any(j not in self.joins for j in m.get("joins", [])):
                raise QueryError("Metric references an unknown join.")
            if m.get("counts") and m["counts"] not in self.dimensions:
                raise QueryError("Metric counts an unknown dimension.")
        aliases = spec.get("column_aliases", {})
        if not isinstance(aliases, dict) or any(
                not re.fullmatch(r"\w+\.\w+", k) or not isinstance(v, list)
                or not all(isinstance(c, str) and re.fullmatch(r"\w+", c) for c in v) for k, v in aliases.items()):
            raise QueryError('column_aliases must map "table.column" to a list of column names.')
        if any(d.get("join") and d["join"] not in self.joins for d in self.dimensions.values()):
            raise QueryError("Dimension references an unknown join.")
        governance = spec.get("governance") or {}
        status = "draft" if spec.get("draft") or not governance else governance.get("status")
        if status not in STATUSES:
            raise QueryError(f"governance.status must be one of {', '.join(STATUSES)}.")
        if status != "draft":
            problems = contract_problems(spec)
            if problems:
                raise QueryError("The model's contracts are incomplete: " + "; ".join(problems[:5]) + ".")
        self.status = status
        self.definitions = definitions_hash(spec)
        self.version = f"{governance.get('version') or 'unversioned'}+{self.definitions}"
        # Definitions edited since the version was reviewed: answers still run, but the change needs review.
        self.review_pending = status != "draft" and governance.get("reviewed_definitions") != self.definitions
        self.period_close = governance.get("period_close") if governance.get("period_close") in PERIOD_CLOSE else None

    @classmethod
    def load(cls, path: Path, dialect: Dialect | None = None) -> "SemanticModel":
        return cls(json.loads(Path(path).read_text()), dialect)

    def is_percent(self, metric: str) -> bool:
        return self.metrics[metric].get("format") == "percent"

    def catalog(self) -> dict:
        """Public description of the model (safe to send to the browser or a local LLM)."""
        return {
            "name": self.name,
            "label": self.label,
            "description": self.spec.get("description", ""),
            "metrics": [
                {k: m[k] for k in ("name", "label", "format", "description") if k in m}
                for m in self.metrics.values()
            ],
            "dimensions": [{"name": d["name"], "label": d["label"]} for d in self.dimensions.values()],
            "time_dimension": {"name": self.time["name"], "label": self.time["label"]} if self.time else None,
            "grains": list(GRAINS),
        }

    # ---- validation -------------------------------------------------------

    def validate(self, q: SemanticQuery) -> SemanticQuery:
        if not isinstance(q, SemanticQuery):
            raise QueryError("Expected a SemanticQuery.")
        if not q.metrics:
            raise QueryError("Pick at least one metric.")
        for m in q.metrics:
            if m not in self.metrics:
                raise QueryError(f"Unknown metric '{m}'.")
        for d in q.dimensions:
            if d not in self.dimensions:
                raise QueryError(f"Unknown dimension '{d}'.")
        q.metrics = list(dict.fromkeys(q.metrics))
        q.dimensions = list(dict.fromkeys(q.dimensions))
        for f in q.filters:
            if f.dimension not in self.dimensions:
                raise QueryError(f"Unknown filter dimension '{f.dimension}'.")
            if f.op not in FILTER_OPS:
                raise QueryError(f"Unsupported filter operator '{f.op}'.")
            if not f.values:
                raise QueryError(f"Filter on '{f.dimension}' needs at least one value.")
        if not self.time and (q.time_range or q.time_grain or q.compare or q.explain):
            raise QueryError("This source has no date field. Choose a source with dates or remove the period.")
        if q.time_grain is not None and q.time_grain not in GRAINS:
            raise QueryError(f"Unknown time grain '{q.time_grain}'.")
        if q.compare is not None:
            if q.compare not in COMPARES:
                raise QueryError(f"Unknown comparison '{q.compare}'.")
            if q.time_range is None:
                raise QueryError("A comparison needs a time range.")
            if q.time_grain and not q.explain:
                q.compare = None  # trends already show change over time
        if q.time_range:
            for v in (q.time_range.start, q.time_range.end):
                dt.date.fromisoformat(v)
            start, end = dt.date.fromisoformat(q.time_range.start), dt.date.fromisoformat(q.time_range.end)
            if start >= end:
                raise QueryError("Time range start must be before its end.")
            if (end - start).days > 366 * 200:
                raise QueryError("Time range exceeds 200 years.")
        if q.order_dir not in ("asc", "desc"):
            raise QueryError("order_dir must be 'asc' or 'desc'.")
        valid_order = set(q.metrics) | set(q.dimensions) | {"period"}
        if q.order_by is not None and q.order_by not in valid_order:
            # A field the model doesn't have is refused; one it has but this query no longer shows (an edit removed
            # it) falls back to the default order, which the answer states.
            if q.order_by not in set(self.metrics) | set(self.dimensions) | {"period"}:
                raise QueryError(f"Unknown sort field '{q.order_by}'.")
            q.order_by = None
        if q.limit is not None:
            q.limit = max(1, min(int(q.limit), MAX_LIMIT))
        if q.rank_dimension is not None and (q.rank_dimension not in q.dimensions or not q.limit
                                             or len(q.dimensions) < 2 or q.time_grain or q.explain):
            q.rank_dimension = None  # e.g. a breakdown edit removed the ranked group: plain top-N again
        return q

    # ---- compilation ------------------------------------------------------

    def _with_requirements(self, joins: set) -> list:
        """Order joins so a join's prerequisite (e.g. projects before clients) comes first."""
        ordered: list = []
        visiting = set()

        def add(name: str):
            if name not in self.joins or name in visiting:
                raise QueryError("Unknown or cyclic join dependency.")
            if name in ordered:
                return
            visiting.add(name)
            req = self.joins[name].get("requires")
            if req:
                add(req)
            visiting.remove(name)
            ordered.append(name)

        for j in sorted(joins):
            add(j)
        return ordered

    def from_clause(self, joins=()) -> str:
        """FROM the base table plus the named joins and their prerequisites, in order."""
        sql = f"FROM {self.spec['base_table']} {self.spec['base_alias']}"
        for j in self._with_requirements(set(joins)):
            spec = self.joins[j]
            kind = "LEFT JOIN" if spec.get("type") == "left" else "JOIN"
            sql += f"\n{kind} {spec['table']} {spec['alias']} ON {spec['on']}"
        return sql

    def compile(self, q: SemanticQuery, time_range: TimeRange | None = None,
                with_dimensions: bool = True, extra_metrics: tuple = (), apply_limit: bool = True) -> tuple:
        """Return (sql, params, columns). `time_range` overrides q.time_range (for comparisons)."""
        q = self.validate(q)
        tr = time_range or q.time_range
        dims = q.dimensions if with_dimensions else []
        grain = q.time_grain if with_dimensions else None
        metrics = list(dict.fromkeys(list(q.metrics) + list(extra_metrics)))

        select, columns, joins = [], [], set()
        if grain:
            select.append(f'{self.dialect.grain(self.time["sql"], grain)} AS "period"')
            columns.append("period")
        for d in dims:
            dim = self.dimensions[d]
            select.append(f'{dim["sql"]} AS "{d}"')  # quoted: a column may be called "select" or "order"
            columns.append(d)
            if dim.get("join"):
                joins.add(dim["join"])
        group = list(range(1, len(columns) + 1))
        for m in metrics:
            select.append(f'{self.metrics[m]["sql"]} AS "{m}"')
            columns.append(m)
            for j in self.metrics[m].get("joins", []):
                joins.add(j)

        where, params = [], []
        if tr and self.time:
            p = self.dialect.date_param()
            where.append(f"{self.time['sql']} >= {p} AND {self.time['sql']} < {p}")
            params += [tr.start, tr.end]
        for f in q.filters:
            dim = self.dimensions[f.dimension]
            if dim.get("join"):
                joins.add(dim["join"])
            marks = ", ".join(self.dialect.placeholder for _ in f.values)
            where.append(f"{dim['sql']} {'NOT IN' if f.op == 'not_in' else 'IN'} ({marks})")
            params += [str(v) for v in f.values]

        sql = f"SELECT {', '.join(select)}\n" + self.from_clause(joins)
        if where:
            sql += "\nWHERE " + "\n  AND ".join(where)
        if group:
            sql += "\nGROUP BY " + ", ".join(str(g) for g in group)
            if q.order_by:
                order_col, direction = q.order_by, q.order_dir
            elif grain:
                order_col, direction = "period", "asc"
            else:
                order_col, direction = metrics[0], "desc"
            order = f'"{order_col}" {direction.upper()}'
            if grain and order_col != "period":
                order += ', "period" ASC'
            sql += f"\nORDER BY {order}"
            limit = q.limit or (MAX_LIMIT if grain else 100)
            if apply_limit:
                sql += f"\nLIMIT {int(limit)}"
        return sql, params, columns


def shift_range(tr: TimeRange, compare: str) -> TimeRange:
    start, end = dt.date.fromisoformat(tr.start), dt.date.fromisoformat(tr.end)
    if compare == "previous_year":
        def back(d: dt.date) -> dt.date:
            try:
                return d.replace(year=d.year - 1)
            except ValueError:  # Feb 29
                return d.replace(year=d.year - 1, day=28)
        return TimeRange(back(start).isoformat(), back(end).isoformat(), _shift_label(tr.label, "previous_year"))
    # previous_period: same length, immediately before. Calendar-aligned when the range is whole months.
    if start.day == 1 and end.day == 1:
        months = (end.year - start.year) * 12 + end.month - start.month
        y, m = divmod(start.year * 12 + start.month - 1 - months, 12)
        prev_start = dt.date(y, m + 1, 1)
        return TimeRange(prev_start.isoformat(), tr.start, _month_span_label(prev_start, months))
    if start.day == 1 and end.day != 1:
        # A to-date range (e.g. month to date): compare with the same number of days of the previous period.
        days = (end - start).days
        y, m = divmod(start.year * 12 + start.month - 2, 12)
        prev_start = dt.date(y, m + 1, 1)
        if "year" in tr.label.lower():
            prev_start = start.replace(year=start.year - 1)
        elif "quarter" in tr.label.lower():
            y, m = divmod(start.year * 12 + start.month - 4, 12)
            prev_start = dt.date(y, m + 1, 1)
        return TimeRange(prev_start.isoformat(), min(prev_start + dt.timedelta(days=days), start).isoformat(),
                         "same days of the previous period")
    length = end - start
    return TimeRange((start - length).isoformat(), tr.start, "previous period")


def _month_span_label(start: dt.date, months: int) -> str:
    if months == 1:
        return start.strftime("%B %Y")
    if months == 3 and start.month in (1, 4, 7, 10):
        return f"Q{(start.month + 2) // 3} {start.year}"
    if months == 12 and start.month == 1:
        return str(start.year)
    return "previous period"


def _shift_label(label: str, compare: str) -> str:
    return "same period last year"


def change(model: SemanticModel, metric: str, cur: Any, prev: Any):
    """Percent metrics change in points (absolute); everything else changes in percent (relative)."""
    if cur is None or prev is None:
        return None
    if model.is_percent(metric):
        return cur - prev
    if not prev:
        return None
    return (cur - prev) / abs(prev)


def _fetch(con, sql, params, columns) -> list:
    return [dict(zip(columns, [float(v) if isinstance(v, Decimal) else v for v in r])) for r in con.execute(sql, params).fetchall()]


def run_ranked(model: SemanticModel, con, q: SemanticQuery) -> dict:
    """"Top 5 clients ... by grade": rank the clients first, then split only those clients by the other groups."""
    rd = q.rank_dimension
    metric = q.order_by if q.order_by in q.metrics else q.metrics[0]
    top_q = SemanticQuery(metrics=[metric], dimensions=[rd], filters=copy.deepcopy(q.filters), time_range=q.time_range,
                          order_by=metric, order_dir=q.order_dir, limit=q.limit)
    tsql, tp, tcols = model.compile(top_q)
    ranked = _fetch(con, tsql, tp, tcols)[:q.limit]
    values = [r[rd] for r in ranked if r[rd] is not None]
    inner = copy.deepcopy(q)
    inner.rank_dimension, inner.order_by = None, metric
    if values:
        inner.limit = MAX_LIMIT
        inner.filters = [f for f in inner.filters if not (f.dimension == rd and f.op == "in")] + [Filter(rd, "in", values)]
    res = run(model, con, inner)
    position = {v: i for i, v in enumerate(values)}
    desc = q.order_dir != "asc"
    res["rows"].sort(key=lambda r: (r[metric] is None, -(r[metric] or 0) if desc else (r[metric] or 0)))
    res["rows"].sort(key=lambda r: position.get(r[rd], len(position)))
    osql, op, ocols = model.compile(q, with_dimensions=False)  # the whole population, for "share of the total"
    overall = _fetch(con, osql, op, ocols)[0]
    res["sql"] = [{"sql": tsql, "params": tp}] + res["sql"] + [{"sql": osql, "params": op}]
    res["ranked"] = {"dimension": rd, "metric": metric, "rows": ranked, "total": overall.get(metric)}
    return res


def run(model: SemanticModel, con, q: SemanticQuery) -> dict:
    """Execute bounded output with comparisons joined before the display limit."""
    q = model.validate(q)
    if q.rank_dimension:
        return run_ranked(model, con, q)
    sql, params, columns = model.compile(q)
    cap = q.limit or (MAX_LIMIT if q.time_grain else 100)
    grouped = bool(q.dimensions or q.time_grain)
    if grouped:
        sql = sql.rsplit("LIMIT ", 1)[0] + f"LIMIT {cap + 1}"
    statements = [{"sql": sql, "params": params}]
    rows = [dict(zip(columns, [float(v) if isinstance(v, Decimal) else v for v in r])) for r in con.execute(sql, params).fetchall()]
    truncated = grouped and len(rows) > cap
    rows = rows[:cap] if grouped else rows
    totals = dict(rows[0]) if rows and not grouped else None
    if grouped:
        tsql, tp, tc = model.compile(q, with_dimensions=False)
        totals = dict(zip(tc, [float(v) if isinstance(v, Decimal) else v for v in con.execute(tsql, tp).fetchone()]))
        statements.append({"sql": tsql, "params": tp})
    compare_range = None
    if q.compare and q.time_range and not q.time_grain:
        prev = shift_range(q.time_range, q.compare)
        psql, pp, pc = model.compile(q, time_range=prev, apply_limit=False)
        if q.dimensions:
            # Match prior values only for the currently displayed keys. The prior aggregate is never top-N limited.
            keys = " AND ".join(f'(p."{d}" = c."{d}" OR (p."{d}" IS NULL AND c."{d}" IS NULL))' for d in q.dimensions)
            projection = ", ".join(f'p."{x}"' for x in pc)
            psql = f"WITH p AS ({psql}), c AS ({sql}) SELECT {projection} FROM p JOIN c ON {keys}"
            pp = pp + params
        prior = [dict(zip(pc, [float(v) if isinstance(v, Decimal) else v for v in r])) for r in con.execute(psql, pp).fetchall()]
        statements.append({"sql": psql, "params": pp})
        key = lambda r: tuple(r[d] for d in q.dimensions)
        by_key = {key(r): r for r in prior}
        for r in rows:
            p = by_key.get(key(r), {})
            for m in q.metrics:
                r[f"{m}__prev"] = p.get(m)
                r[f"{m}__change"] = change(model, m, r[m], p.get(m))
        for m in q.metrics:
            columns += [f"{m}__prev", f"{m}__change"]
        tsql, tp, tc = model.compile(q, time_range=prev, with_dimensions=False)
        pt = dict(zip(tc, [float(v) if isinstance(v, Decimal) else v for v in con.execute(tsql, tp).fetchone()]))
        statements.append({"sql": tsql, "params": tp})
        if totals is not None:
            for m in q.metrics:
                totals[f"{m}__prev"] = pt.get(m)
                totals[f"{m}__change"] = change(model, m, totals.get(m), pt.get(m))
        compare_range = asdict(prev)
    return {"columns": columns, "rows": rows, "totals": totals, "sql": statements,
            "compare_range": compare_range, "truncated": truncated,
            "comparison_policy": "Current-period ranking; prior values for the same groups." if q.compare else None}
