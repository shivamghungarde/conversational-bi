"""Questions that need two connected sources ("which people on leave in December were underutilized last month?").

A *link* (semantic/links.json) declares how two semantic models identify the same thing: the key on each side and how
the two spellings compare ("E0012" in a leave tracker is consultant 12 in Delivery). Each side then runs its own
governed, compiled, read-only query, grouped by that key, and the two results are joined here, in the app. Neither
database reaches the other, so any pair of SQLite, file-cache and PostgreSQL sources works the same way.

Only declared shapes are answered: the people who meet a condition on each side, and the share of a team's capacity
lost to leave. Anything else that needs both sources gets a plain refusal, never a guess.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import logging
import operator
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .config import ROOT
from .narrate import _join, fmt
from .parser import _add_months, _month_start, normalize
from .semantic import MAX_LIMIT, STATUSES, QueryError, SemanticModel, SemanticQuery, TimeRange, run

LINKS_FILE = ROOT / "semantic" / "links.json"
OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
PEOPLE = re.compile(r" (who|whom|which|list|people|persons|consultants|employees|staff|names?) ")
SHARE = re.compile(r" (share|percent|percentage|proportion|fraction|%|how much of) ")
STATUS_RANK = {s: i for i, s in enumerate(STATUSES)}  # draft < demo < approved
log = logging.getLogger("bi.links")


def _digits(value):
    """'E0012', 'emp-12' and 12 are all 12. No digits: no key."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    found = re.sub(r"\D", "", str(value or ""))
    return int(found) if found else None


def _exact(value):
    return None if value is None else str(value).strip().casefold() or None


NORMALIZERS = {"digits": _digits, "exact": _exact}


def _plain_name(name) -> str:
    text = unicodedata.normalize("NFKD", str(name or ""))
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).casefold().split())


def find_words(text: str, words) -> list:
    """(position, word) for every whole-word occurrence of each word in already-normalized text."""
    hits = []
    for w in words:
        for m in re.finditer(r"(?<![\w-])" + re.escape(w.lower()) + r"(?![\w-])", text):
            hits.append((m.start(), w))
    return sorted(hits)


class Link:
    """One declared link between two semantic models. Validated when loaded, so a bad declaration never answers."""

    def __init__(self, spec: dict):
        problems = []
        if not isinstance(spec.get("name"), str) or not re.fullmatch(r"[a-z_][a-z0-9_]*", spec["name"]):
            problems.append("name must be a lower-case identifier")
        sides = spec.get("sides") or {}
        if not isinstance(sides, dict) or len(sides) != 2:
            problems.append("a link joins exactly two sides")
            sides = {}
        if (spec.get("key") or {}).get("normalize") not in NORMALIZERS:
            problems.append(f"key.normalize must be one of {', '.join(NORMALIZERS)}")
        for name, s in sides.items():
            key = s.get("key") or {}
            if not (key.get("dimension") or (key.get("name") and key.get("sql"))):
                problems.append(f"side {name}: key needs a dimension, or a name and sql")
            if not (s.get("match") or {}).get("model") and not (s.get("match") or {}).get("dimensions"):
                problems.append(f"side {name}: match needs a model name or the dimensions it must have")
            for k in ("name", "metric"):
                if not isinstance(s.get(k), str):
                    problems.append(f"side {name}: {k} is required")
            if not s.get("words"):
                problems.append(f"side {name}: words are required, so the router can tell the sides apart")
        for cname, c in (spec.get("conditions") or {}).items():
            if c.get("side") not in sides or c.get("op") not in OPS or not isinstance(c.get("value"), (int, float)):
                problems.append(f"condition {cname}: needs a known side, an operator ({' '.join(OPS)}) and a number")
            if not c.get("label") or not c.get("words"):
                problems.append(f"condition {cname}: needs a label and words")
        cap = spec.get("capacity")
        if cap and (cap.get("team_side") not in sides or cap.get("leave_side") not in sides
                    or not cap.get("team_metric") or not cap.get("leave_metric") or not cap.get("rule")):
            problems.append("capacity needs team_side, leave_side, team_metric, leave_metric and rule")
        if problems:
            raise QueryError(f"Link {spec.get('name')!r}: " + "; ".join(problems) + ".")
        self.spec = spec
        self.name = spec["name"]
        self.label = spec.get("label", self.name)
        self.sides = sides
        self.conditions = spec.get("conditions") or {}
        self.capacity = cap
        self.normalize = NORMALIZERS[spec["key"]["normalize"]]
        g = spec.get("governance") or {}
        self.status = g.get("status") if g.get("status") in STATUSES else "draft"
        keep = {k: spec.get(k) for k in ("key", "sides", "conditions", "capacity")}
        self.definitions = hashlib.sha1(json.dumps(keep, sort_keys=True).encode()).hexdigest()[:12]
        self.version = f"{g.get('version') or 'unversioned'}+{self.definitions}"
        self.note = g.get("note")
        self._keyed: dict = {}
        # A word both sides know ("people") can't say which source a question needs.
        a, b = (set(w.lower() for w in s["words"]) for s in sides.values())
        self.words = {n: [w for w in s["words"] if w.lower() not in a & b] for n, s in sides.items()}

    def info(self) -> dict:
        return {"name": self.name, "label": self.label, "version": self.version, "status": self.status,
                "key": self.spec["key"].get("label", "key")}

    def _fits(self, name: str, model: SemanticModel) -> bool:
        side = self.sides[name]
        match = side["match"]
        if match.get("model") and match["model"] != model.name:
            return False
        if not set(match.get("dimensions", [])) <= set(model.dimensions):
            return False
        if not set(match.get("metrics", [])) <= set(model.metrics):
            return False
        needed_metrics = {side["metric"]} | {c["metric"] for c in self.conditions.values() if c["side"] == name}
        needed_dims = {side["name"]} | ({side["key"]["dimension"]} if side["key"].get("dimension") else set())
        return needed_metrics <= set(model.metrics) and needed_dims <= set(model.dimensions)

    def connect(self, engines: list) -> dict | None:
        """Side name -> the connected engine for it, when both sides are connected (each by a different source)."""
        found = {}
        for name in self.sides:
            for e in engines:
                if e not in found.values() and self._fits(name, e.model):
                    found[name] = e
                    break
        if len(found) != 2:
            return None
        cap = self.capacity
        if cap and (cap["team_metric"] not in found[cap["team_side"]].model.metrics
                    or cap["leave_metric"] not in found[cap["leave_side"]].model.metrics):
            return None
        return found

    def keyed(self, side: str, engine) -> tuple:
        """(model, key dimension) for one side. A key the model has no breakdown for is added here, for joins only:
        the rule parser never sees it, and the model's own reviewed definitions don't change."""
        key = self.sides[side]["key"]
        if key.get("dimension"):
            return engine.model, key["dimension"]
        cached = self._keyed.get(side)
        if cached is None or cached[0] is not engine.model:
            spec = copy.deepcopy(engine.model.spec)
            spec["dimensions"].append({"name": key["name"], "label": key.get("label", key["name"]), "sql": key["sql"]})
            cached = (engine.model, SemanticModel(spec, engine.model.dialect))
            self._keyed[side] = cached
        return cached[1], key["name"]


def load_links(path: Path = LINKS_FILE) -> list:
    if not path.exists():
        return []
    links = []
    for spec in json.loads(path.read_text()).get("links", []):
        try:
            links.append(Link(spec))
        except QueryError as exc:  # a broken declaration is left out and reported, never half-used
            log.error("%s", exc)
    return links


@dataclass
class Plan:
    """A question the router found needs both sides of a link."""
    link: Link
    engines: dict                                 # side -> engine
    text: str                                     # the normalized question
    hits: dict                                    # side -> [(position, word)]
    segments: dict = field(default_factory=dict)  # side -> the part of the question about that side

    def __post_init__(self):
        first, second = sorted(self.hits, key=lambda s: self.hits[s][0][0])
        cut = self.hits[second][0][0]
        self.segments = {first: self.text[:cut], second: self.text[cut:]}
        self.order = [first, second]

    @property
    def dataset(self) -> dict:
        es = list(self.engines.values())
        return {"id": f"link:{self.link.name}", "label": " + ".join(e.model.label for e in es), "source": "linked",
                "kind": "linked", "type": "linked", "live": any(e.source.live for e in es), "routed": True}


class Refusal(Exception):
    pass


# ---- answering ---------------------------------------------------------------------------------------------------

def answer(plan: Plan, question: str, today: dt.date) -> dict:
    started = time.perf_counter()
    link, engines = plan.link, plan.engines
    steps = [{"title": "Picked two sources", "detail": f"{_join([e.model.label for e in engines.values()])}, joined on "
              f"{link.spec['key'].get('label', 'a shared key')} (declared in semantic/links.json, version {link.version})"}]
    for e in engines.values():
        e.maybe_check_health()
        e._refresh_values()
    reads = {s: engines[s].rules.parse(plan.segments[s], None, today=today) for s in plan.order}
    steps.append({"title": "Read the question", "detail": "Built-in rules, no language model · "
                  + "; ".join(f"{engines[s].model.label}: \"{plan.segments[s].strip()}\"" for s in plan.order)})
    cap = link.capacity
    try:
        if SHARE.search(plan.text) and cap and find_words(plan.text, ["capacity"]):
            out = _share(plan, reads, today, steps)
        elif PEOPLE.search(plan.text):
            out = _people(plan, reads, today, steps)
        else:
            raise Refusal(_unsupported(plan))
    except Refusal as exc:
        out = {"ok": False, "type": "linked", "error": str(exc), "steps": steps, "samples": SAMPLES}
    except (QueryError, ValueError, TypeError) as exc:
        out = {"ok": False, "type": "linked", "error": str(exc), "steps": steps}
    except Exception:  # a source refused its query: say so plainly, as a single source does
        out = {"ok": False, "type": "linked", "steps": steps,
               "error": "One of the two sources couldn't be read for this. Check each source's health."}
    out.update(question=question, engine="rules", link=link.info(), dataset=plan.dataset, query=None,
               elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
    if out["ok"]:
        out["sources"] = [{"id": e.id, "label": e.model.label, "type": e.source.type_word,
                           "definitions": e._definitions(), "freshness": e.freshness()} for e in engines.values()]
        out["definitions"] = _definitions(link, engines)
        out["freshness"] = {"checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
        out["notes"] = out["notes"] + _governance_notes(link, engines)
        steps.append({"title": "Wrote the answer", "detail": "Plain-English template filled from the joined result; "
                                                            "no language model"})
    engines[plan.order[0]]._log(out, dataset=f"link:{link.name}")
    return out


SAMPLES = ["Which people on leave in December were underutilized last month?",
           "What share of the Granite Cloud Migration team's capacity is lost to leave in January?"]


def _unsupported(plan: Plan) -> str:
    labels = _join([e.model.label for e in plan.engines.values()])
    return (f"This needs both {labels}. Across the two I can answer which people meet a condition in each (\"{SAMPLES[0]}\"), "
            f"or what share of a team's capacity is lost to leave (\"{SAMPLES[1]}\"). Ask one of those, or ask each "
            "source on its own.")


def _definitions(link: Link, engines: dict) -> dict:
    statuses = [link.status] + [e.base_model.status for e in engines.values()]
    return {"version": link.version, "status": min(statuses, key=lambda s: STATUS_RANK[s]),
            "review_pending": any(e.base_model.review_pending for e in engines.values()),
            "sources": {e.id: e._definitions() for e in engines.values()}}


def _governance_notes(link: Link, engines: dict) -> list:
    notes = []
    for e in engines.values():
        for d in e.model.spec.get("default_filters") or []:
            if d.get("dimension") in e.model.dimensions:
                notes.append(f"{e.model.label}: counting {', '.join(map(str, d['values']))} only "
                             f"({e.model.dimensions[d['dimension']]['label']}).")
        if e.base_model.status == "draft":
            notes.append(f"{e.model.label} has draft definitions: review them before business use.")
        elif e.base_model.review_pending:
            notes.append(f"{e.model.label}'s definitions changed since they were last reviewed.")
    if link.note:
        notes.append(f"The link between them: {link.note}")
    return notes


def _last_closed_month(today: dt.date) -> TimeRange:
    start = _add_months(_month_start(today), -1)
    return TimeRange(start.isoformat(), _month_start(today).isoformat(), f"{start:%B %Y}")


def _side_query(plan: Plan, side: str, metrics: list, tr: TimeRange | None, filters: list) -> tuple:
    """Run one side's governed query, grouped by key and name, in its own read-only snapshot. Returns
    ({normalized key: row}, statements, unkeyed row count)."""
    link, engine = plan.link, plan.engines[side]
    model, key = link.keyed(side, engine)
    name = link.sides[side]["name"]
    q = SemanticQuery(metrics=list(metrics), dimensions=[key, name], filters=copy.deepcopy(filters), time_range=tr,
                      limit=MAX_LIMIT)
    engine.apply_defaults(q)  # approved leave only, as on its own; said in the answer's notes
    check = copy.deepcopy(q)
    check.dimensions = [d for d in check.dimensions if d in engine.model.dimensions]
    blocked = engine._needs_review(check)
    if blocked:
        raise Refusal(blocked)
    with engine.source.snapshot() as con:
        res = run(model, con, q)
    if res.get("truncated"):
        raise Refusal(f"{engine.model.label} has more than {MAX_LIMIT:,} people for this, so they can't all be "
                      "joined. Narrow the period or add a filter.")
    rows, unkeyed = {}, 0
    for r in res["rows"]:
        k = link.normalize(r[key])
        if k is None:
            unkeyed += 1
            continue
        prev = rows.get(k)
        if prev:  # two IDs read as one key ("E012" and "E0012"): add what can be added, keep the first name
            for m in metrics:
                if model.metrics[m].get("additive"):
                    prev[m] = (prev[m] or 0) + (r[m] or 0)
            continue
        rows[k] = {"name": r[name], **{m: r[m] for m in metrics}}
    return rows, res["sql"], unkeyed


def _period_of(reads: dict, side: str, other: str):
    tr = reads[side].query.time_range or reads[other].query.time_range
    return _named(tr) if tr else None


def _named(tr: TimeRange) -> TimeRange:
    """A whole calendar month is named ("November 2026", not "Last month"): the answer has two periods."""
    start = dt.date.fromisoformat(tr.start)
    if start.day == 1 and _add_months(start, 1).isoformat() == tr.end:
        return TimeRange(tr.start, tr.end, f"{start:%B %Y}")
    return tr


def _coverage_notes(engines: dict, sides: dict, order: tuple) -> list:
    """One source's data stops inside the period while the other's runs to its end (timesheets to 11 December,
    leave booked to the 31st): say so, since the two figures then cover different days."""
    notes = []
    for s in order:
        cov = getattr(engines[s].rules, "coverage", None)
        tr = sides[s]["tr"]
        if not cov or not cov[1]:
            continue
        last = dt.date.fromisoformat(str(cov[1])[:10])
        if last + dt.timedelta(days=1) < dt.date.fromisoformat(tr.end) and last >= dt.date.fromisoformat(tr.start):
            notes.append(f"{engines[s].model.label} has data only to {last.day} {last:%b %Y}, so its figures cover "
                         f"part of {tr.label}; the other source's cover all of it.")
    return notes


def _open_notes(engine, tr, today) -> list:
    return engine._period_notes(engine._period(tr, today))


def _people(plan: Plan, reads: dict, today: dt.date, steps: list) -> dict:
    link, engines = plan.link, plan.engines
    a, b = plan.order
    sides = {}
    for s, other in ((a, b), (b, a)):
        cond = next((c for c in link.conditions.values() if c["side"] == s
                     and find_words(plan.text, c["words"])), None)
        metric = cond["metric"] if cond else link.sides[s]["metric"]
        tr = _period_of(reads, s, other) or _last_closed_month(today)
        filters = list(reads[s].query.filters)
        rows, sql, unkeyed = _side_query(plan, s, [metric], tr, filters)
        model = engines[s].model
        steps.append({"title": f"Ran it read-only on {engines[s].model.label}",
                      "detail": f"{model.metrics[metric]['label']} by {link.spec['key'].get('label', 'key').lower()}, "
                                f"{tr.label} · {len(rows):,} {'person' if len(rows) == 1 else 'people'} · compiled from the governed definitions"})
        sides[s] = {"cond": cond, "metric": metric, "tr": tr, "rows": rows, "sql": sql, "unkeyed": unkeyed,
                    "model": model, "filters": filters}

    def meets(s, row):
        c = sides[s]["cond"]
        v = row.get(sides[s]["metric"])
        return c is None or (v is not None and OPS[c["op"]](v, c["value"]))

    keys_a = {k for k, r in sides[a]["rows"].items() if meets(a, r)}
    keys_b = {k for k, r in sides[b]["rows"].items() if meets(b, r)}
    matched_a = keys_a & set(sides[b]["rows"])
    joined = sorted(keys_a & keys_b)
    name_side = next(iter(link.sides))  # names are shown as the first declared side writes them
    other_side = b if name_side == a else a
    rows, renamed = [], []
    for k in joined:
        shown, alt = sides[name_side]["rows"][k]["name"], sides[other_side]["rows"][k]["name"]
        if _plain_name(shown) != _plain_name(alt):
            renamed.append(f"{alt} ({engines[other_side].model.label}) is {shown} ({engines[name_side].model.label})")
        row = {"person": shown}
        for s in (a, b):
            row[f"{s}_{sides[s]['metric']}"] = sides[s]["rows"][k][sides[s]["metric"]]
        rows.append(row)
    sort_side = next((s for s in (b, a) if sides[s]["cond"]), b)
    sort_col = f"{sort_side}_{sides[sort_side]['metric']}"
    desc = sides[sort_side]["cond"] is not None and sides[sort_side]["cond"]["op"] in (">", ">=")
    rows.sort(key=lambda r: (r[sort_col] is None, -(r[sort_col] or 0) if desc else (r[sort_col] or 0)))
    steps.append({"title": "Joined the two results in the app",
                  "detail": f"On {link.spec['key'].get('label', 'the key').lower()} "
                            f"({link.spec['key']['normalize']} match) · {len(joined):,} "
                            f"{'person meets' if len(joined) == 1 else 'people meet'} both"})

    columns = [{"name": "person", "label": link.spec["key"].get("label", "Person"), "role": "dimension"}]
    for s in (a, b):
        m = sides[s]["model"].metrics[sides[s]["metric"]]
        columns.append({"name": f"{s}_{sides[s]['metric']}", "label": f"{m['label']} ({sides[s]['tr'].label})",
                        "role": "metric", "format": m.get("format", "number")})

    def phrase(s):
        c, tr = sides[s]["cond"], sides[s]["tr"]
        what = c["label"] if c else sides[s]["model"].metrics[sides[s]["metric"]]["label"].lower()
        return f"{what} in {tr.label}"

    def shown(r):
        values = [f"{fmt(r[c['name']], c['format'])} {c['label'].split(' (')[0].lower()}" for c in columns[1:][::-1]]
        return f"{r['person']} ({', '.join(values)})"

    people = "person" if len(matched_a) == 1 else "people"
    names = _join([shown(r) for r in rows[:5]] + ([f"{len(rows) - 5} more"] if len(rows) > 5 else []))
    if sides[b]["cond"] is None:
        text = (f"{len(rows):,} {'person' if len(rows) == 1 else 'people'} with {phrase(a)}, with their "
                f"{phrase(b)}" + (f": {names}." if rows else "."))
    elif not rows:
        text = f"None of the {len(matched_a):,} {people} with {phrase(a)} had {phrase(b)}."
    elif len(rows) == len(keys_a):
        text = (f"{'The one person' if len(rows) == 1 else f'All {len(rows):,} people'} with {phrase(a)} had "
                f"{phrase(b)}: {names}.")
    else:
        # Counted against everyone with the first condition, not only those the other source has figures for
        everyone = "person" if len(keys_a) == 1 else "people"
        text = f"{len(rows):,} of the {len(keys_a):,} {everyone} with {phrase(a)} had {phrase(b)}: {names}."

    notes = [f"{c['label'][:1].upper()}{c['label'][1:]}: the demo definition in semantic/links.json."
             for c in (sides[a]["cond"], sides[b]["cond"]) if c and c["op"] in ("<", "<=")]
    missing = keys_a - set(sides[b]["rows"])
    if missing:
        notes.append(f"{len(missing):,} {'person' if len(missing) == 1 else 'people'} with {phrase(a)} "
                     f"{'has' if len(missing) == 1 else 'have'} no {engines[b].model.label} figures for "
                     f"{sides[b]['tr'].label}, so {'is' if len(missing) == 1 else 'are'} left out.")
    for s in (a, b):
        if sides[s]["unkeyed"]:
            notes.append(f"{sides[s]['unkeyed']:,} rows in {engines[s].model.label} have no usable "
                         f"{link.spec['key'].get('label', 'key').lower()} and are left out.")
    if renamed:
        notes.append("Same person, different names in the two sources: " + "; ".join(renamed) + ".")
    notes += _coverage_notes(engines, sides, (a, b))
    for s in (a, b):
        notes += _open_notes(engines[s], sides[s]["tr"], today)
    return {"ok": True, "type": "linked", "shape": "people", "answer": text, "columns": columns, "rows": rows,
            "totals": None, "sql": sides[a]["sql"] + sides[b]["sql"], "steps": steps, "notes": notes,
            "periods": {engines[s].id: sides[s]["tr"].__dict__ for s in (a, b)}}


def _working_days(tr: TimeRange) -> int:
    d, end, n = dt.date.fromisoformat(tr.start), dt.date.fromisoformat(tr.end), 0
    while d < end:
        n += d.weekday() < 5
        d += dt.timedelta(days=1)
    return n


def _share(plan: Plan, reads: dict, today: dt.date, steps: list) -> dict:
    link, engines, cap = plan.link, plan.engines, plan.link.capacity
    team_s, leave_s = cap["team_side"], cap["leave_side"]
    tr = _period_of(reads, leave_s, team_s)
    if tr is None:
        raise Refusal("Which period? Name one, like \"in January\".")
    team_engine = engines[team_s]
    coverage = team_engine.rules.coverage
    last_day = (dt.date.fromisoformat(tr.end) - dt.timedelta(days=1)).isoformat()
    ref = tr if coverage and coverage[1] >= last_day else _last_closed_month(today)
    filters = list(reads[team_s].query.filters)
    team, team_sql, team_unkeyed = _side_query(plan, team_s, [cap["team_metric"]], ref, filters)
    if not team:
        raise Refusal(f"{team_engine.model.label} has no team members for this in {ref.label}, so there is no "
                      "capacity to compare with.")
    leave, leave_sql, leave_unkeyed = _side_query(plan, leave_s, [cap["leave_metric"]], tr,
                                                  list(reads[leave_s].query.filters))
    wd = _working_days(tr)
    metric = cap["leave_metric"]
    rows = []
    for k, member in team.items():
        days = (leave.get(k) or {}).get(metric) or 0
        if days:
            rows.append({"person": member["name"], "days": days, "share": days / wd if wd else None})
    rows.sort(key=lambda r: (-r["days"], str(r["person"])))
    lost = sum(r["days"] for r in rows)
    capacity = len(team) * wd
    share = lost / capacity if capacity else None
    team_label = (" and ".join(", ".join(map(str, f.values)) for f in filters if f.op == "in") + " team's") \
        if filters else "consultants'"
    steps.append({"title": f"Ran it read-only on {team_engine.model.label}",
                  "detail": f"Team: {len(team):,} people with timesheets in {ref.label} · compiled from the governed "
                            "definitions"})
    steps.append({"title": f"Ran it read-only on {engines[leave_s].model.label}",
                  "detail": f"Leave days by {link.spec['key'].get('label', 'key').lower()} in {tr.label} · compiled "
                            "from the governed definitions"})
    steps.append({"title": "Joined the two results in the app",
                  "detail": f"{len(rows):,} of {len(team):,} team members have leave · capacity {len(team):,} × "
                            f"{wd} working days"})
    text = (f"Leave takes {fmt(share, 'percent')} of the {team_label} capacity in {tr.label}: "
            f"{lost:,g} of {capacity:,} person-days ({len(team):,} people × {wd} working days).")
    notes = [cap["rule"]]
    if ref is not tr:
        notes.append(f"{team_engine.model.label} has no timesheets for all of {tr.label} yet, so the team is the "
                     f"people with timesheets in {ref.label}, the latest closed month.")
    off_team = [r["name"] for k, r in leave.items() if k not in team and r.get(metric)]
    if off_team and filters:
        notes.append(f"{len(off_team):,} other {'person' if len(off_team) == 1 else 'people'} in "
                     f"{engines[leave_s].model.label} also {'has' if len(off_team) == 1 else 'have'} leave in "
                     f"{tr.label} but no timesheets on this team, so {'is' if len(off_team) == 1 else 'are'} "
                     "left out.")
    for side, n in ((team_s, team_unkeyed), (leave_s, leave_unkeyed)):
        if n:
            notes.append(f"{n:,} rows in {engines[side].model.label} have no usable "
                         f"{link.spec['key'].get('label', 'key').lower()} and are left out.")
    notes += _open_notes(team_engine, ref, today)
    columns = [{"name": "person", "label": link.spec["key"].get("label", "Person"), "role": "dimension"},
               {"name": "days", "label": f"Leave days ({tr.label})", "role": "metric", "format": "number"},
               {"name": "share", "label": "Share of their working days", "role": "metric", "format": "percent"}]
    return {"ok": True, "type": "linked", "shape": "share", "answer": text, "columns": columns, "rows": rows,
            "totals": {"days": lost, "share": share},
            "summary": {"leave_days": lost, "capacity_days": capacity, "share": share, "team_size": len(team),
                        "working_days": wd, "team_period": ref.__dict__, "period": tr.__dict__},
            "sql": team_sql + leave_sql, "steps": steps, "notes": notes}
