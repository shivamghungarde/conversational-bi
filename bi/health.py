"""Model health check: does the semantic model still match the database behind it?

All checks are read-only:
  1. Every metric, breakdown, join, time field and freshness query still runs (on zero rows).
  2. Every join to a lookup table still finds at most one row per key. If a key repeats, the join
     multiplies rows and silently inflates totals. A join declared "cardinality": "many" is skipped.
  3. Columns added up by SUM/AVG still hold numbers. SQLite (and CSV/Excel caches) would otherwise add
     up text as 0 without an error. PostgreSQL refuses such SQL, so step 1 already catches it there.
  0. The base table can be read and has at least one row (an emptied table is unhealthy, not "no results").
  4. Each table's columns are compared with the last accepted snapshot, so renamed, dropped or
     retyped columns show up as "the model needs review" before someone asks a question.
     New columns are reported once and accepted; removed or retyped ones repeat until accepted with
     `python -m bi.health --accept` (after the model has been reviewed).

Renamed columns are followed instead of breaking questions: a column the model uses that has gone is
mapped to its new name when the model declares it ("column_aliases": {"clients.industry": ["sector"]}),
when an earlier check learned it, or when exactly one new column in the same table has the same type and
holds the same values (compared as hashes of sampled values, never the values themselves). Every answer
that relies on a rename says so, until the model is updated.

The engine re-runs the check before the next answer whenever a SQLite database or file source has been written
to (about 15 ms on the demo), every BI_HEALTH_INTERVAL seconds (default 300; PostgreSQL relies on this), and
straight after the database refuses a governed query.

Runs when each source connects, from GET /api/model/health, and from the command line
(exit code 1 when anything is broken), e.g. nightly or in CI:

    python -m bi.health                     # every connected source
    python -m bi.health delivery            # one source
    python -m bi.health --accept delivery   # after reviewing a schema change: make it the new baseline
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path

ERROR, WARNING = "error", "warning"
HEALTHY, DEGRADED, UNHEALTHY, UNKNOWN = "healthy", "degraded", "unhealthy", "unknown"
NUMERIC_SAMPLE = 5000
FINGERPRINT_ROWS, FINGERPRINT_VALUES = 2000, 200  # rows sampled per table, distinct values kept per column
RENAME_OVERLAP = 0.9  # share of a missing column's sampled values a new column must hold to count as the same column
NUMERIC_ARG = re.compile(r"\b(?:SUM|AVG)\s*\(([^()]*)\)", re.I)
COLUMN_REF = re.compile(r'\b(\w+)\.("?)(\w+)\2')


def _run(con, sql: str):
    """Run one probe; on PostgreSQL inside a savepoint so a failure can't spoil the session."""
    if hasattr(con, "transaction"):
        with con.transaction():
            return con.execute(sql).fetchall()
    return con.execute(sql).fetchall()


def _reason(exc: Exception) -> str:
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    return text[:200]


class _Unreachable:
    """Stands in for a connection that couldn't be opened, so the base-table step reports it."""

    def __init__(self, exc):
        self.exc = exc

    def execute(self, *_):
        raise self.exc


def columns_of(source, table: str) -> list:
    """(name, type) pairs, read from the database itself."""
    from .sources import PostgresSource, Source
    reader = PostgresSource.columns if source.kind == "postgres" else Source.columns  # files keep a list there
    return [list(c) for c in reader(source, table)]


def _join_keys(spec: dict) -> list:
    """Columns of the joined table used in its ON condition: together they must identify one row."""
    alias = re.escape(spec["alias"])
    return list(dict.fromkeys(re.findall(rf"\b{alias}\.(\w+)", spec["on"])))


def check(model, source, previous: dict | None = None, renamed: dict | None = None) -> dict:
    """Return a report: ok, findings (level, kind, item, message), the broken item names and a schema snapshot.
    `previous` is a loaded snapshot; `renamed` maps (table, old column) -> new column already being followed."""
    renamed = renamed or {}
    previous_columns = (previous or {}).get("columns") or {}
    findings, broken = [], {"metrics": {}, "dimensions": {}, "joins": {}}
    try:
        con = source.con
    except Exception as exc:
        con = _Unreachable(exc)

    def probe(kind: str, name: str, select: str, joins=()) -> bool:
        try:
            _run(con, f"SELECT {select} {model.from_clause(joins)} WHERE 1 = 0")
            return True
        except Exception as exc:
            reason = _reason(exc)
            findings.append({"level": ERROR, "kind": kind, "item": name,
                             "message": f"{kind.capitalize()} '{name}' no longer runs: {reason}"})
            broken[kind + "s"][name] = reason
            return False

    # 0. The base table: if it can't be read, nothing can, so say that once instead of once per definition.
    base = model.spec["base_table"]
    try:
        _run(con, f"SELECT 1 {model.from_clause()} WHERE 1 = 0")
    except Exception as exc:
        reason = f"the database can't be read ({_reason(exc)})"
        findings.append({"level": ERROR, "kind": "source", "item": base,
                         "message": f"Couldn't read the base table {base}: {_reason(exc)}. Check the connection, "
                                    "permissions and table name."})
        broken["metrics"] = {name: reason for name in model.metrics}
        return {"ok": False, "status": UNHEALTHY, "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "errors": 1, "warnings": 0, "findings": findings, "broken": broken, "schema": {}, "fingerprints": {}}

    # 0b. An empty base table answers every question with blanks that look like real results: say so instead.
    try:
        if not _run(con, f"SELECT 1 {model.from_clause()} LIMIT 1"):
            findings.append({"level": ERROR, "kind": "source", "item": base,
                             "message": f"The base table {base} is empty, so there is no data to answer from. "
                                        "Check the load that fills it."})
    except Exception:
        pass  # a read problem shows up in the probes below

    # 1. Every definition still runs.
    for name in model.joins:
        probe("join", name, "1", {name})
    for name, m in model.metrics.items():
        probe("metric", name, m["sql"], m.get("joins", []))
    for name, d in model.dimensions.items():
        probe("dimension", name, d["sql"], {d["join"]} if d.get("join") else ())
    if model.time:
        probe("dimension", model.time.get("name", "time"), model.time["sql"])
        if model.time.get("freshness_sql"):
            try:
                _run(con, model.time["freshness_sql"])
            except Exception as exc:
                findings.append({"level": WARNING, "kind": "freshness", "item": "freshness_sql",
                                 "message": f"The 'last refreshed' query fails: {_reason(exc)}"})

    # 2. Lookup joins still match one row per key.
    for name, spec in model.joins.items():
        if name in broken["joins"] or spec.get("cardinality") == "many":
            continue
        keys = _join_keys(spec)
        if not keys:
            continue
        cols = ", ".join(keys)
        try:
            dupes = _run(con, f"SELECT {cols}, COUNT(*) FROM {spec['table']} GROUP BY {cols} "
                              f"HAVING COUNT(*) > 1 ORDER BY COUNT(*) DESC LIMIT 3")
            (count,) = _run(con, f"SELECT COUNT(*) FROM (SELECT 1 FROM {spec['table']} GROUP BY {cols} "
                                 f"HAVING COUNT(*) > 1) d")[0]
        except Exception as exc:
            findings.append({"level": WARNING, "kind": "join", "item": name,
                             "message": f"Couldn't check that join '{name}' is one row per key: {_reason(exc)}"})
            continue
        if count:
            example = ", ".join("/".join(str(v) for v in row[:-1]) + f" ({row[-1]} rows)" for row in dupes)
            findings.append({"level": ERROR, "kind": "join", "item": name,
                             "message": f"Join '{name}' would multiply rows and inflate totals: {count} "
                                        f"{'key appears' if count == 1 else 'keys appear'} more than once in "
                                        f"{spec['table']} on {cols} (e.g. {example}). Fix the data, or declare "
                                        f'"cardinality": "many" and use distinct-count metrics.'})
            broken["joins"][name] = "repeated keys"

    # 3. Columns that metrics add up still hold numbers (SQLite stores any value in any column).
    if source.kind != "postgres":
        aliases = {model.spec["base_alias"]: model.spec["base_table"], **{j["alias"]: j["table"] for j in model.joins.values()}}
        seen = {}
        for name, m in model.metrics.items():
            if name in broken["metrics"]:
                continue
            for inner in NUMERIC_ARG.findall(m["sql"]):
                if re.search(r"\bcase\b", inner, re.I):
                    continue  # CASE picks the value itself; its conditions may test text columns
                for alias, _, col in COLUMN_REF.findall(inner):
                    if alias not in aliases:
                        continue
                    key = (aliases[alias], col)
                    if key not in seen:
                        try:
                            seen[key] = _run(con, f'SELECT COUNT(*), MIN(v) FROM (SELECT "{col}" AS v FROM '
                                                  f'{aliases[alias]} LIMIT {NUMERIC_SAMPLE}) s '
                                                  "WHERE typeof(v) NOT IN ('integer', 'real', 'null')")[0]
                        except Exception:
                            seen[key] = (0, None)
                    bad, example = seen[key]
                    if bad and name not in broken["metrics"]:
                        reason = f"{key[0]}.{col} holds text such as {str(example)[:40]!r}"
                        findings.append({"level": ERROR, "kind": "metric", "item": name,
                                         "message": f"Metric '{name}' would add up text as zero: {reason} "
                                                    f"({bad} of the first {NUMERIC_SAMPLE} rows)."})
                        broken["metrics"][name] = reason

    # 4. Columns compared with the last accepted snapshot.
    tables = [model.spec["base_table"]] + [j["table"] for j in model.joins.values()]
    schema = {}
    for table in dict.fromkeys(tables):
        try:
            schema[table] = columns_of(source, table)
            if not schema[table]:
                del schema[table]
                raise LookupError("the table doesn't exist")
        except Exception as exc:
            findings.append({"level": WARNING, "kind": "schema", "item": table,
                             "message": f"Couldn't read the columns of {table}: {_reason(exc)}"})
    fingerprints = {table: _fingerprints(con, table) for table in schema}
    for table in sorted(set(previous_columns) - set(schema)):
        if table in tables:
            continue  # couldn't be read: reported above
        findings.append({"level": WARNING, "kind": "schema", "item": table, "change": "removed",
                         "message": f"{table} is no longer used by the semantic model."})
    for table, cols in schema.items():
        before = {c[0]: c[1] for c in previous_columns.get(table, [])}
        if not before:
            continue
        now = {c[0]: c[1] for c in cols}
        followed = {old: new for (t, old), new in renamed.items() if t == table}
        for col in sorted(set(before) - set(now) - set(followed)):
            findings.append({"level": WARNING, "kind": "schema", "item": f"{table}.{col}", "change": "removed",
                             "message": f"Column {table}.{col} was removed or renamed since the last accepted check."})
        for col in sorted(c for c in set(before) & set(now) if before[c] != now[c]):
            findings.append({"level": WARNING, "kind": "schema", "item": f"{table}.{col}", "change": "retyped",
                             "message": f"Column {table}.{col} changed type from {before[col] or 'untyped'} to "
                                        f"{now[col] or 'untyped'}; check the definitions that use it."})
        added = sorted(set(now) - set(before) - set(followed.values()))
        if added:
            findings.append({"level": WARNING, "kind": "schema", "item": table, "change": "added",
                             "message": f"{table} has new columns ({', '.join(added)}); they stay unused until "
                                        "the semantic model defines them."})

    # A metric or breakdown that needs a broken join is broken too.
    for name, m in model.metrics.items():
        bad = next((j for j in m.get("joins", []) if j in broken["joins"]), None)
        if bad and name not in broken["metrics"]:
            broken["metrics"][name] = f"it uses join '{bad}'"
    for name, d in model.dimensions.items():
        if d.get("join") in broken["joins"] and name not in broken["dimensions"]:
            broken["dimensions"][name] = f"it uses join '{d['join']}'"

    errors = sum(f["level"] == ERROR for f in findings)
    status = UNHEALTHY if errors else DEGRADED if findings else HEALTHY
    return {"ok": errors == 0, "status": status, "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "errors": errors, "warnings": len(findings) - errors, "findings": findings,
            "broken": broken, "schema": schema, "fingerprints": fingerprints}


def unknown(reason: str) -> dict:
    """The check itself couldn't run: say so, never report it as healthy."""
    return {"ok": False, "status": UNKNOWN, "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "errors": 1, "warnings": 0, "broken": {}, "schema": {}, "fingerprints": {},
            "findings": [{"level": ERROR, "kind": "check", "item": "health",
                          "message": f"The model health check couldn't run, so the model's state is unknown: {reason}"}]}


def _fingerprints(con, table: str) -> dict:
    """Hashed samples of each column's values (never the values themselves), to recognise a renamed column."""
    try:
        cur = con.execute(f"SELECT * FROM {table} LIMIT {FINGERPRINT_ROWS}")
        names = [d[0] for d in cur.description]
        rows = cur.fetchall()
    except Exception:
        return {}
    out = {}
    for i, name in enumerate(names):
        seen = []
        for row in rows:
            v = row[i]
            if v is None:
                continue
            digest = hashlib.sha1(str(v).encode("utf-8", "replace")).hexdigest()[:12]
            if digest not in seen:
                seen.append(digest)
                if len(seen) >= FINGERPRINT_VALUES:
                    break
        out[name] = seen
    return out


# ---- following renamed columns -------------------------------------------------------------------------------

def _aliases(model) -> dict:
    """alias -> table for the base table and every join."""
    return {model.spec["base_alias"]: model.spec["base_table"], **{j["alias"]: j["table"] for j in model.joins.values()}}


def _expressions(spec: dict):
    """(container, key) for every SQL expression in a model spec that names columns as alias.column."""
    for m in spec.get("metrics", []):
        yield m, "sql"
    for d in spec.get("dimensions", []):
        yield d, "sql"
    for j in spec.get("joins", {}).values():
        yield j, "on"
    if spec.get("time_dimension"):
        yield spec["time_dimension"], "sql"


def referenced_columns(model) -> set:
    """(table, column) pairs the model's definitions use."""
    aliases = _aliases(model)
    refs = set()
    for holder, key in _expressions(model.spec):
        for alias, _, col in COLUMN_REF.findall(holder.get(key) or ""):
            if alias in aliases:
                refs.add((aliases[alias], col))
    return refs


def rename_columns(model, renames: dict):
    """A copy of the model whose SQL reads each (table, old) column under its new name."""
    import copy
    from .semantic import SemanticModel
    spec = copy.deepcopy(model.spec)
    by_table = {}
    for (table, old), new in renames.items():
        by_table.setdefault(table, {})[old] = new
    aliases = {a: t for a, t in _aliases(model).items() if t in by_table}
    for holder, key in _expressions(spec):
        text = holder.get(key) or ""
        for alias, table in aliases.items():
            for old, new in by_table[table].items():
                text = re.sub(rf'\b{re.escape(alias)}\.("?){re.escape(old)}\1(?!\w)', rf"{alias}.\g<1>{new}\g<1>", text)
        holder[key] = text
    t = spec.get("time_dimension") or {}
    if t.get("freshness_sql"):  # plain SQL: rename bare columns only when it reads that table
        for table, cols in by_table.items():
            if re.search(rf"\bFROM\s+{re.escape(table)}\b", t["freshness_sql"], re.I):
                for old, new in cols.items():
                    t["freshness_sql"] = re.sub(rf"\b{re.escape(old)}\b", new, t["freshness_sql"])
    return SemanticModel(spec, model.dialect)


def find_renames(model, report: dict, previous: dict | None, remembered: dict) -> tuple:
    """Columns the model uses that are gone, and the column each one most likely became.
    Returns ({(table, old): new}, {(table, old): how}, [findings for renames that couldn't be decided])."""
    schema = {t: {c[0]: c[1] for c in cols} for t, cols in report.get("schema", {}).items()}
    before_cols = (previous or {}).get("columns") or {}
    before_fp = (previous or {}).get("fingerprints") or {}
    declared = model.spec.get("column_aliases") or {}
    renames, how, unsure = {}, {}, []
    for table, col in sorted(referenced_columns(model)):
        now = schema.get(table)
        if not now or col in now:
            continue
        options = [c for c in list(declared.get(f"{table}.{col}", [])) + list(remembered.get(f"{table}.{col}", []))
                   if c in now]
        if options:
            renames[(table, col)] = options[0]
            how[(table, col)] = "declared in the model" if options[0] in declared.get(f"{table}.{col}", []) \
                else "remembered from an earlier check"
            continue
        old_type = {c[0]: c[1] for c in before_cols.get(table, [])}.get(col)
        old_fp = set((before_fp.get(table) or {}).get(col) or [])
        if old_type is None or not old_fp:
            continue  # no baseline for this column: nothing to compare with
        added = set(now) - {c[0] for c in before_cols.get(table, [])} - set(renames.get(k) for k in renames)
        current_fp = report.get("fingerprints", {}).get(table, {})
        matches = [c for c in sorted(added)
                   if (not old_type or not now[c] or now[c] == old_type)
                   and len(old_fp & set(current_fp.get(c) or [])) >= RENAME_OVERLAP * len(old_fp)]
        if len(matches) == 1:
            renames[(table, col)] = matches[0]
            how[(table, col)] = "detected from matching values"
        elif matches:
            unsure.append({"level": WARNING, "kind": "schema", "item": f"{table}.{col}", "change": "removed",
                           "message": f"Column {table}.{col} is gone and {', '.join(matches)} could each be its new "
                                      f"name. Add the right one to the model's column_aliases."})
    return renames, how, unsure


def resolve(model, source, previous: dict | None = None, remembered: dict | None = None) -> tuple:
    """Check the model; if columns it uses were renamed, follow the renames and check again.
    Returns (model to answer with, report, {(table, old): new})."""
    report = check(model, source, previous)
    renames, how, unsure = find_renames(model, report, previous, remembered or {})
    if not renames:
        report["findings"] += unsure
        report["warnings"] += len(unsure)
        return model, _restate(report, model), {}
    healed = rename_columns(model, renames)
    report = check(healed, source, previous, renamed=renames)
    notes = [{"level": WARNING, "kind": "schema", "item": f"{t}.{old}", "change": "renamed",
              "message": f"Column {t}.{old} is now {t}.{new} ({how[(t, old)]}). Questions keep working; update "
                         f"the semantic model to the new name."} for (t, old), new in sorted(renames.items())]
    report["findings"] = notes + unsure + report["findings"]
    report["warnings"] += len(notes) + len(unsure)
    return healed, _restate(report, model), renames


def _restate(report: dict, model) -> dict:
    """Add what the check of the database can't see (definitions changed since review), then restate the status:
    warnings added after the check turn a healthy model into a degraded one."""
    if getattr(model, "review_pending", False):
        report["findings"].insert(0, {
            "level": WARNING, "kind": "review", "item": "definitions",
            "message": f"The metric definitions changed since version {model.spec['governance'].get('version')} was "
                       f"reviewed (now {model.definitions}). Review them, then set governance.reviewed_definitions."})
        report["warnings"] += 1
    if report["status"] == HEALTHY and report["warnings"]:
        report["status"] = DEGRADED
    return report


def load_snapshot(path: Path | None) -> dict | None:
    """{"columns": {table: [[name, type], ...]}, "fingerprints": {table: {column: [hash, ...]}}}"""
    try:
        data = json.loads(path.read_text()) if path and path.exists() else None
    except (OSError, ValueError):
        return None
    if data is None:
        return None
    if "columns" not in data:  # the first format stored only the columns
        return {"columns": data, "fingerprints": {}}
    return data


def needs_acceptance(report: dict) -> list:
    """Schema changes that could change what a definition means: removed or retyped columns."""
    return [f for f in report["findings"] if f.get("change") in ("removed", "retyped")]


def save_snapshot(path: Path | None, report: dict, accept: bool = False) -> bool:
    """Make this schema the baseline when nothing is broken. New columns are accepted automatically (reported
    once); removed or retyped ones only with accept=True, so they keep being reported until reviewed."""
    if not path or not report["ok"] or not report.get("schema") or (needs_acceptance(report) and not accept):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 2, "columns": report["schema"],
                               "fingerprints": report.get("fingerprints") or {}}))
    tmp.replace(path)  # never leave a half-written baseline behind
    return True


def main(argv: list | None = None) -> int:
    from dataclasses import replace
    from .config import Settings
    from .registry import build_registry
    import logging
    logging.getLogger("bi.health").addHandler(logging.NullHandler())  # this command prints the findings itself
    args = list(sys.argv[1:] if argv is None else argv)
    accept = "--accept" in args
    args = [a for a in args if a != "--accept"]
    reg = build_registry(replace(Settings.from_env(), live=False))  # check only: no live feed
    try:
        engines = [reg.engines[a] for a in args] if args else list(reg.engines.values())
        failed = False
        for engine in engines:
            report = engine.check_health(accept=accept)
            if accept:
                print(f"{engine.id}: " + ("schema accepted as the new baseline" if report["ok"]
                                          else "not accepted: fix the errors below first"))
            failed |= not report["ok"]
            status = {HEALTHY: "OK", DEGRADED: "REVIEW", UNHEALTHY: "BROKEN", UNKNOWN: "UNKNOWN"}[report["status"]]
            count = lambda n, word: f"{n} {word}{'' if n == 1 else 's'}"
            print(f"{engine.id} ({engine.model.label}): {status} · {count(report['errors'], 'error')}, "
                  f"{count(report['warnings'], 'warning')}")
            for f in report["findings"]:
                print(f"  {f['level'].upper():7} {f['message']}")
        return 1 if failed else 0
    finally:
        reg.shutdown()


if __name__ == "__main__":
    sys.exit(main())
